"""免开发者模式伴侣 APK (MobileHub / Reverse WebSocket Bridge) 端到端测试。"""
import asyncio
import base64
import time

import pytest
from fastapi.testclient import TestClient

import narci.main as nm
from narci import adb
from narci.mobile_agent import mobile_hub


SAMPLE_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)

SAMPLE_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<hierarchy rotation="0">
  <node index="0" text="立即连接" resource-id="io.narcifarm.agent:id/btn_connect"
        class="android.widget.Button" package="io.narcifarm.agent"
        content-desc="" checkable="false" checked="false" clickable="true"
        enabled="true" focusable="true" focused="false" scrollable="false"
        long-clickable="false" password="false" selected="false"
        bounds="[100,200][500,320]" />
</hierarchy>"""


@pytest.fixture()
def api():
    with TestClient(nm.app) as tc:
        r = tc.post("/api/login", json={"username": "admin", "password": "admin"})
        assert r.status_code == 200
        headers = {"Authorization": "Bearer " + r.json()["token"]}
        yield tc, headers


def _wait_until(pred, timeout: float = 3.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return
        time.sleep(0.01)
    raise AssertionError("condition timed out")


def test_mobile_connect_info_and_rotate_token(api):
    tc, headers = api
    r1 = tc.get("/api/mobile/connect_info", headers=headers)
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["token"]
    assert d1["ws_path"] == "/ws/mobile-agent"
    assert isinstance(d1["urls"], list) and len(d1["urls"]) >= 1
    assert "android-agent.yml" in d1["apk_release_url"]

    r2 = tc.post("/api/mobile/rotate_token", headers=headers)
    assert r2.status_code == 200
    new_tok = r2.json()["token"]
    assert new_tok and new_tok != d1["token"]
    assert mobile_hub.get_token() == new_tok


def test_mobile_agent_rejects_bad_token(api):
    tc, _headers = api
    with tc.websocket_connect("/ws/mobile-agent?token=WRONG_TOKEN") as ws:
        err = ws.receive_json()
        assert err["type"] == "error"
        with pytest.raises(Exception) as exc_info:
            ws.receive_json()
        assert getattr(exc_info.value, "code", None) == 4401


def test_mobile_agent_ws_hello_ping_and_unregister(api):
    tc, _headers = api
    token = mobile_hub.get_token()
    serial = "apk:mi_ws_01"

    with tc.websocket_connect(f"/ws/mobile-agent?token={token}") as ws:
        ws.send_json({
            "type": "hello",
            "device_id": "mi_ws_01",
            "model": "Xiaomi 14",
            "brand": "Xiaomi",
            "android_version": "14",
            "sdk": 34,
            "width": 1080,
            "height": 2400,
            "battery": 88,
            "accessibility": True,
            "projection": True,
        })
        ack = ws.receive_json()
        assert ack["type"] == "welcome"
        assert ack["serial"] == serial

        sess = mobile_hub.get(serial)
        assert sess is not None
        assert sess.model == "Xiaomi 14"
        assert sess.battery == 88

        ws.send_json({"type": "ping", "battery": 85})
        pong = ws.receive_json()
        assert pong["type"] == "pong"
        assert sess.battery == 85

    _wait_until(lambda: mobile_hub.get(serial) is None)


def test_mobile_agent_rpc_and_mirror(api, monkeypatch):
    tc, headers = api

    async def empty_adb_run(args, timeout=20, device=None, input_data=None):
        if args == ["devices", "-l"]:
            return 0, b"List of devices attached\n", b""
        return 0, b"", b""

    monkeypatch.setattr(adb, "_run", empty_adb_run)

    recorded_cmds: list[dict] = []
    sess_holder: list = []

    class FakeAgentWS:
        async def send_json(self, msg: dict) -> None:
            action = msg["action"]
            params = msg.get("params", {})
            recorded_cmds.append({"action": action, "params": params})
            sess = sess_holder[0]
            req_id = msg["id"]

            if action == "start_stream":
                sess.resolve({"type": "resp", "id": req_id, "ok": True, "data": {"width": 720, "height": 1600}})
                loop = asyncio.get_running_loop()
                loop.call_soon(sess.on_binary, b"\x03\x00\x00\x00\x01\x67\x42\x00\x1f")
                loop.call_soon(sess.on_binary, b"\x01\x01\x00\x00\x00\x00\x00\x00\x00\x01\x00\x00\x00\x01\x65\x88")
                loop.call_soon(sess.on_binary, b"\x02\x00\x00\x5d\xc0\x01\x01\x00\x02\x00")
            elif action == "screenshot":
                sess.resolve({
                    "type": "resp",
                    "id": req_id,
                    "ok": True,
                    "data": {"png_b64": base64.b64encode(SAMPLE_PNG).decode("ascii")},
                })
            elif action == "hierarchy":
                sess.resolve({"type": "resp", "id": req_id, "ok": True, "data": {"xml": SAMPLE_XML}})
            elif action == "apps":
                sess.resolve({
                    "type": "resp",
                    "id": req_id,
                    "ok": True,
                    "data": {"packages": ["io.narcifarm.agent", "com.android.settings"]},
                })
            else:
                sess.resolve({"type": "resp", "id": req_id, "ok": True, "data": {}})

        async def close(self) -> None:
            return None

    def _recv_binary(mws):
        for _ in range(10):
            frame = mws.receive()
            if frame.get("bytes") is not None:
                return frame["bytes"]
        raise AssertionError("did not receive binary mirror frame")

    fake_ws = FakeAgentWS()
    sess = mobile_hub.register(fake_ws, {
        "type": "hello",
        "device_id": "xiaomi_test_01",
        "model": "Xiaomi 14",
        "brand": "Xiaomi",
        "android_version": "14",
        "sdk": 34,
        "width": 1080,
        "height": 2400,
        "battery": 88,
        "accessibility": True,
        "projection": True,
    })
    sess_holder.append(sess)
    serial = sess.serial
    nm.db.upsert_device(
        serial,
        model=sess.model,
        android_version=sess.android_version,
        sdk=sess.sdk,
        width=sess.width,
        height=sess.height,
    )

    try:
        # 1. GET /api/devices 包含免 ADB 的 apk: 设备
        devs = tc.get("/api/devices", headers=headers)
        assert devs.status_code == 200
        matched = [d for d in devs.json() if d["serial"] == serial]
        assert len(matched) == 1
        assert matched[0]["state"] == "device"
        assert matched[0]["model"] == "Xiaomi 14"
        assert matched[0]["width"] == 1080 and matched[0]["height"] == 2400

        # 2. 输入动作 RPC (tap / swipe / text / key)
        for body in [
            {"action": "tap", "params": {"x": 200, "y": 400}},
            {"action": "swipe", "params": {"x": 100, "y": 800, "x2": 100, "y2": 200, "duration_ms": 250}},
            {"action": "text", "params": {"text": "hello-apk"}},
            {"action": "key", "params": {"key": "home"}},
        ]:
            resp = tc.post(f"/api/devices/{serial}/input", json=body, headers=headers)
            assert resp.status_code == 200 and resp.json()["ok"] is True

        # 3. 截图 / 控件树 / 元素 / 应用管理
        png_resp = tc.get(f"/api/devices/{serial}/screenshot.png", headers=headers)
        assert png_resp.status_code == 200
        assert png_resp.content == SAMPLE_PNG

        hier_resp = tc.get(f"/api/devices/{serial}/hierarchy", headers=headers)
        assert hier_resp.status_code == 200
        assert hier_resp.json()["count"] >= 1
        assert "io.narcifarm.agent:id/btn_connect" in hier_resp.text

        elem_resp = tc.get(f"/api/devices/{serial}/elements?kind=text&value=立即连接", headers=headers)
        assert elem_resp.status_code == 200
        elems = elem_resp.json()["elements"]
        assert len(elems) == 1 and elems[0]["text"] == "立即连接"

        apps_resp = tc.get(f"/api/devices/{serial}/apps", headers=headers)
        assert apps_resp.status_code == 200
        assert "io.narcifarm.agent" in apps_resp.json()["apps"]

        launch_resp = tc.post(f"/api/devices/{serial}/apps/com.android.settings/launch", headers=headers)
        assert launch_resp.status_code == 200 and launch_resp.json()["ok"] is True

        actions_seen = [c["action"] for c in recorded_cmds]
        assert {"tap", "swipe", "text", "key", "screenshot", "hierarchy", "apps", "launch"}.issubset(set(actions_seen))

        # 4. /ws/mirror/apk:... 二进制 H.264 视频帧 + PCM 音频帧扇出
        auth_token = headers["Authorization"].split()[1]
        with tc.websocket_connect(f"/ws/mirror/{serial}?token={auth_token}&quality=medium") as mws:
            pkt1 = _recv_binary(mws)
            pkt2 = _recv_binary(mws)
            pkt3 = _recv_binary(mws)
            assert pkt1[0] == 0x03
            assert pkt2[0] == 0x01
            assert pkt3[0] == 0x02

            # 后加入的观战端也能收到缓存的 codec config (0x03)
            with tc.websocket_connect(f"/ws/mirror/{serial}?token={auth_token}&quality=medium") as mws2:
                replay_cfg = _recv_binary(mws2)
                assert replay_cfg == pkt1
    finally:
        mobile_hub.unregister(serial, sess)
        assert mobile_hub.get(serial) is None


def test_mobile_session_send_lock_concurrent_writes():
    async def _run():
        in_flight = 0
        overlap = False
        sent: list[dict] = []
        sess_holder: list = []

        class GuardWS:
            async def send_json(self, msg: dict) -> None:
                nonlocal in_flight, overlap
                in_flight += 1
                if in_flight > 1:
                    overlap = True
                try:
                    await asyncio.sleep(0.01)
                    sent.append(msg)
                    if msg.get("type") == "cmd":
                        sess_holder[0].resolve({"type": "resp", "id": msg["id"], "ok": True, "data": {}})
                finally:
                    in_flight -= 1

            async def close(self) -> None:
                return None

        sess = mobile_hub.register(GuardWS(), {"type": "hello", "device_id": "lock_test_01"})
        sess_holder.append(sess)
        try:
            await asyncio.gather(
                sess.send_json({"type": "pong", "ts": 1}),
                sess.call("tap", {"x": 10, "y": 20}),
                sess.send_json({"type": "pong", "ts": 2}),
            )
            assert overlap is False
            assert len(sent) == 3
        finally:
            mobile_hub.unregister(sess.serial, sess)

    asyncio.run(_run())


def test_mobile_mirror_stats_and_failed_command_do_not_drop_stream(api, monkeypatch):
    tc, headers = api
    sess_holder: list = []

    class FakeAgentWS:
        async def send_json(self, msg: dict) -> None:
            action = msg["action"]
            sess = sess_holder[0]
            req_id = msg["id"]
            if action == "start_stream":
                sess.resolve({"type": "resp", "id": req_id, "ok": True, "data": {"width": 720, "height": 1600}})
                loop = asyncio.get_running_loop()
                loop.call_soon(sess.on_binary, b"\x03\x00\x00\x00\x01\x67\x42\x00\x1f")
            elif action == "text":
                sess.resolve({"type": "resp", "id": req_id, "ok": False, "error": "未找到可输入文本框"})
            else:
                sess.resolve({"type": "resp", "id": req_id, "ok": True, "data": {}})

        async def close(self) -> None:
            return None

    sess = mobile_hub.register(FakeAgentWS(), {
        "type": "hello",
        "device_id": "mirror_resilient_01",
        "model": "Xiaomi 14",
        "width": 1080,
        "height": 2400,
        "accessibility": True,
        "projection": True,
    })
    sess_holder.append(sess)
    serial = sess.serial
    try:
        auth_token = headers["Authorization"].split()[1]
        with tc.websocket_connect(f"/ws/mirror/{serial}?token={auth_token}&quality=medium") as mws:
            first_msgs = [mws.receive(), mws.receive(), mws.receive()]
            assert any(m.get("bytes") and m["bytes"][0] == 0x03 for m in first_msgs)

            # A failed text/clipboard action and stats query must NOT tear down the mirror WS
            mws.send_json({"action": "set_clipboard", "text": "测试", "paste": True})
            mws.send_json({"action": "stats"})
            stats_msg = None
            for _ in range(5):
                pkt = mws.receive()
                if pkt.get("text") and '"stats"' in pkt["text"]:
                    stats_msg = pkt["text"]
                    break
            assert stats_msg is not None

            # Subsequent binary frame pushed through subscriber queue arrives intact
            q = next(iter(sess._subscribers))
            q.put_nowait(("bytes", b"\x01\x01\x00\x00\x00\x00\x00\x00\x00\x02\x65\x88"))
            nxt = mws.receive()
            assert nxt.get("bytes") is not None and nxt["bytes"][0] == 0x01
    finally:
        mobile_hub.unregister(serial, sess)
