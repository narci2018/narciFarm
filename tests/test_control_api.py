"""统一注入入口 /api/input 回归测试（v0.3.0 重构后 PC 操作手机的唯一链路）。"""
import pytest
from fastapi.testclient import TestClient

import narci.main as nm


@pytest.fixture()
def api(monkeypatch):
    called = []

    async def fake_input_action(serial, action, params):
        called.append((serial, action, params))
        if serial == "BROKEN01":
            raise nm.adb.AdbError("设备拒绝了输入注入（厂商安全限制）")

    monkeypatch.setattr(nm, "_input_action", fake_input_action)
    with TestClient(nm.app) as tc:
        r = tc.post("/api/login", json={"username": "admin", "password": "admin"})
        assert r.status_code == 200, f"测试登录失败: {r.text}"
        headers = {"Authorization": "Bearer " + r.json()["token"]}
        yield tc, called, headers


def test_input_multi_success(api):
    tc, called, headers = api
    r = tc.post("/api/input", json={"serials": ["DEV01", "DEV02"],
                                    "action": "tap", "params": {"x_pct": 0.5, "y_pct": 0.5}}, headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert set(body["results"]) == {"DEV01", "DEV02"}
    assert ("DEV01", "tap", {"x_pct": 0.5, "y_pct": 0.5}) in called
    assert ("DEV02", "tap", {"x_pct": 0.5, "y_pct": 0.5}) in called


def test_input_multi_partial_failure(api):
    tc, called, headers = api
    r = tc.post("/api/input", json={"serials": ["DEV01", "BROKEN01"],
                                    "action": "key", "params": {"keycode": "home"}}, headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert body["results"]["DEV01"]["ok"] is True
    assert "厂商安全限制" in body["results"]["BROKEN01"]["error"]


def test_input_multi_rejects_unknown_action(api):
    tc, _, headers = api
    r = tc.post("/api/input", json={"serials": ["DEV01"], "action": "hack", "params": {}}, headers=headers)
    assert r.status_code == 400


def test_input_multi_surfaces_wake_note(api, monkeypatch):
    """设备熄屏被自动唤醒时，说明必须回给前端（否则用户以为点击没反应）。"""
    tc, _, headers = api

    async def fake_note(serial, action, params):
        return "设备熄屏已自动唤醒；若停在锁屏请手动解锁后重新操作"

    monkeypatch.setattr(nm, "_input_action", fake_note)
    r = tc.post("/api/input", json={"serials": ["DEV01"],
                                    "action": "tap", "params": {"x_pct": 0.5, "y_pct": 0.5}}, headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert "熄屏" in body["results"]["DEV01"]["note"]


def test_input_multi_requires_targets(api):
    headers = api[2]
    tc, called, headers = api
    r = tc.post("/api/input", json={"serials": [], "action": "tap", "params": {}}, headers=headers)
    assert r.status_code == 400
    assert called == []


def test_ws_reports_unexpected_acquire_error():
    """投屏连接的任何异常都必须回错误帧+日志，不能静默断开（旧版零日志无法排障）。"""
    class BoomHub:
        serial = "FAKE001"

        async def acquire(self, serial, **kwargs):
            raise RuntimeError("boom-acquire")

        def subscribe(self, serial):
            import asyncio
            return asyncio.Queue()

        def unsubscribe(self, serial, q):
            pass

        def refs(self, serial):
            return 1

        async def release(self, serial):
            pass

        async def stop_all(self):
            pass

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(nm, "hub", BoomHub())
    try:
        with TestClient(nm.app) as tc:
            lr = tc.post("/api/login", json={"username": "admin", "password": "admin"})
            token = lr.json()["token"]
            with tc.websocket_connect(f"/ws/mirror/FAKE001?control=1&token={token}") as ws:
                msg = ws.receive_json()
                assert msg["type"] == "error"
                assert "boom-acquire" in msg["msg"]
    finally:
        monkeypatch.undo()


def test_ws_rejects_injection_actions(api):
    """重构后 WS 不再承载注入: tap 必须收到引导性错误帧而非静默丢弃。"""
    tc, _, headers = api

    class FakeClient:
        serial = "FAKE001"
        control_enabled = True
        running = True
        width = 1080
        height = 2400
        device_name = "t"

        def fps(self):
            return 0.0

    class FakeHub:
        async def acquire(self, serial, **kwargs):
            return FakeClient()

        def subscribe(self, serial):
            import asyncio
            return asyncio.Queue()

        def unsubscribe(self, serial, q):
            pass

        def refs(self, serial):
            return 1

        async def release(self, serial):
            pass

        async def stop_all(self):
            pass

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(nm, "hub", FakeHub())
    try:
        with TestClient(nm.app) as tc:
            with tc.websocket_connect(f"/ws/mirror/FAKE001?control=1&token={headers['Authorization'].split(' ')[1]}") as ws:
                ws.receive_json()  # session
                ws.receive_json()  # device
                ws.send_json({"action": "tap", "nx": 0.5, "ny": 0.5})
                msg = ws.receive_json()
                assert msg["type"] == "error"
                assert "/api/input" in msg["msg"]
    finally:
        monkeypatch.undo()


def test_ws_mirror_uses_wifi_adb_presets_and_accepts_quality_action(api):
    """Wi-Fi ADB 设备应采用更低码率+短关键帧间隔以消除卡顿，且 quality 指令不报错断流。"""
    tc, _, headers = api
    recorded = []

    class FakeClient:
        serial = "FAKE"
        control_enabled = True
        running = True
        width = 800
        height = 1778
        device_name = "wifi-phone"
        frames = 12

        def fps(self):
            return 25.0

    class RecordingHub:
        async def acquire(self, serial, **kwargs):
            recorded.append((serial, kwargs))
            return FakeClient()

        def subscribe(self, serial):
            import asyncio
            return asyncio.Queue()

        def unsubscribe(self, serial, q):
            pass

        def refs(self, serial):
            return 1

        async def release(self, serial):
            pass

        async def stop_all(self):
            pass

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(nm, "hub", RecordingHub())
    token = headers["Authorization"].split(" ")[1]
    try:
        with TestClient(nm.app) as client:
            with client.websocket_connect(f"/ws/mirror/192.168.11.43:5555?control=1&quality=medium&token={token}") as ws:
                ws.receive_json()  # session
                ws.receive_json()  # device
                ws.send_json({"action": "quality", "quality": "low"})
                ws.send_json({"action": "stats"})
                msg = ws.receive_json()
                assert msg["type"] == "stats"
                assert msg["frames"] == 12

            with client.websocket_connect(f"/ws/mirror/USB12345?control=1&quality=medium&token={token}") as ws:
                ws.receive_json()  # session
                ws.receive_json()  # device

        assert recorded[0][0] == "192.168.11.43:5555"
        assert recorded[0][1] == {"control": True, "max_size": 800, "video_bit_rate": 1500000, "max_fps": 25, "i_frame_interval": 2}
        assert recorded[1][0] == "USB12345"
        assert recorded[1][1] == {"control": True, "max_size": 960, "video_bit_rate": 4000000, "max_fps": 30, "i_frame_interval": 2}
    finally:
        monkeypatch.undo()


def test_jar_push_task_actually_awaits_push_and_atomic_mv(monkeypatch, tmp_path):
    """回归测试: _jar_push_task 必须真正等待 adb.push + 原子部署完成再返回，防止 Wi-Fi 下 app_process 读到半截 jar 报 rc=134。"""
    import asyncio
    from narci import adb, scrcpy_client as sc

    serial = "WIFI_TEST_1:5555"
    fake_jar = tmp_path / "scrcpy-server.jar"
    fake_jar.write_bytes(b"J" * 1234)

    monkeypatch.setattr(sc, "SERVER_JAR", fake_jar)
    sc._open_server_jars.discard(serial)
    sc._push_tasks.pop(serial, None)

    state = {"pushed": False, "remote_size": 0, "push_calls": 0, "shell_cmds": []}

    async def fake_shell(s, cmd, timeout=20):
        state["shell_cmds"].append(cmd)
        if "wc -c" in cmd:
            return 0, str(state["remote_size"])
        if "mv -f" in cmd:
            state["remote_size"] = 1234
            return 0, ""
        return 0, ""

    async def fake_push(s, local, remote, timeout=60):
        assert remote.endswith(".tmp")
        state["push_calls"] += 1
        await asyncio.sleep(0.05)
        state["pushed"] = True

    monkeypatch.setattr(adb, "shell", fake_shell)
    monkeypatch.setattr(adb, "push", fake_push)

    async def run_check():
        await sc._jar_push_task(serial)
        assert state["pushed"] is True
        assert state["push_calls"] == 1
        assert serial in sc._open_server_jars

        # 模拟重启后进程缓存清空但手机侧文件大小已一致 -> 跳过 adb.push
        sc._open_server_jars.discard(serial)
        await sc._jar_push_task(serial)
        assert state["push_calls"] == 1
        assert serial in sc._open_server_jars

    try:
        asyncio.run(run_check())
    finally:
        sc._open_server_jars.discard(serial)
        sc._push_tasks.pop(serial, None)


def test_scrcpy_server_args_compact_for_samsung_android9():
    """回归测试: app_process 命令行必须精简在 230B 内，防止三星 Android 9 ACodec::configureCodec 栈溢出 SIGBUS。"""
    from narci import scrcpy_client as sc

    client = sc.ScrcpyClient("192.168.11.60:5555", max_size=1080, video_bit_rate=3000000, max_fps=30, control=True)
    client._scid = 0x1234ABCD
    args = client._build_server_args(compact=False).split("app_process ", 1)[1]
    assert len(args) < 230
    assert "send_dummy_byte=true" not in args
    assert "send_device_meta=true" not in args

    compact_args = client._build_server_args(compact=True).split("app_process ", 1)[1]
    assert len(compact_args) < 190
    assert "video_codec_options" not in compact_args


def test_scrcpy_start_retries_compact_and_fails_fast(monkeypatch):
    """回归测试: server 提前退出时 _start_once 不得干等 8s 并返回死会话，应触发极简重试并快速抛错。"""
    import asyncio
    from narci import scrcpy_client as sc

    client = sc.ScrcpyClient("192.168.11.50:5555")
    attempts = []

    async def fake_start_once(*, compact=False):
        attempts.append(compact)
        client._stopped.set()
        client._close_reason = "视频流中断"
        raise sc.ScrcpyClientError("视频流中断")

    monkeypatch.setattr(client, "_start_once", fake_start_once)

    async def run_check():
        with pytest.raises(sc.ScrcpyClientError, match="视频流中断"):
            await client.start()

    asyncio.run(run_check())
    assert attempts == [False, True]



