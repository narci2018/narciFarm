"""iOS 设备群控桥接 (WebDriverAgent / DeviceKit-iOS / MJPEG Mirror) 端到端测试。"""
import asyncio
import base64
import json

import httpx
import pytest
from fastapi.testclient import TestClient

import narci.main as nm
from narci import adb, ios_bridge
from narci.ios_bridge import IosSession, _wda_xml_to_narci, ios_hub


SAMPLE_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)

# 最小合法 JPEG SOI..EOI 帧负载
SAMPLE_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"

SAMPLE_WDA_XML = """<?xml version="1.0" encoding="UTF-8"?>
<XCUIElementTypeApplication type="XCUIElementTypeApplication" name="Settings" label="设置" enabled="true" visible="true" x="0" y="0" width="390" height="844">
  <XCUIElementTypeButton type="XCUIElementTypeButton" name="wifi_btn" label="无线局域网" enabled="true" visible="true" accessible="true" x="16" y="120" width="358" height="44" />
  <XCUIElementTypeTextField type="XCUIElementTypeTextField" name="search_box" label="搜索" value="" enabled="true" visible="true" focused="true" x="16" y="60" width="358" height="36" />
</XCUIElementTypeApplication>"""


@pytest.fixture()
def api():
    with TestClient(nm.app) as tc:
        r = tc.post("/api/login", json={"username": "admin", "password": "admin"})
        assert r.status_code == 200
        headers = {"Authorization": "Bearer " + r.json()["token"]}
        yield tc, headers


def test_wda_xml_normalization():
    xml_out = _wda_xml_to_narci(SAMPLE_WDA_XML)
    assert "<hierarchy" in xml_out
    assert 'text="无线局域网"' in xml_out
    assert 'resource-id="wifi_btn"' in xml_out
    assert 'bounds="[16,120][374,164]"' in xml_out
    assert 'class="XCUIElementTypeTextField"' in xml_out


def test_wda_connect_control_hierarchy_apps_and_mjpeg_mirror(api, monkeypatch):
    tc, headers = api

    async def empty_adb_run(args, timeout=20, device=None, input_data=None):
        if args == ["devices", "-l"]:
            return 0, b"List of devices attached\n", b""
        return 0, b"", b""

    monkeypatch.setattr(adb, "_run", empty_adb_run)

    state = {
        "session_id": "wda-sess-1",
        "invalidate_next_action": False,
        "locked": False,
        "requests": [],
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        state["requests"].append((method, path, body))

        if path == "/status":
            return httpx.Response(200, json={
                "value": {
                    "state": "success",
                    "sessionId": state["session_id"],
                    "os": {"name": "iOS", "version": "17.4"},
                    "device": {"name": "iPhone 15 Pro", "udid": "00008130-001122334455"},
                }
            })

        if path == "/session" and method == "POST":
            state["session_id"] = "wda-sess-2"
            return httpx.Response(200, json={"sessionId": state["session_id"], "value": {"sessionId": state["session_id"]}})

        if path.startswith("/session/") and state["invalidate_next_action"] and path.endswith("/actions"):
            state["invalidate_next_action"] = False
            return httpx.Response(404, json={"value": {"error": "invalid session id"}})

        if path.endswith("/window/size"):
            return httpx.Response(200, json={"value": {"width": 390, "height": 844}})
        if path.endswith("/wda/screen"):
            return httpx.Response(200, json={"value": {"scale": 3}})
        if path.endswith("/wda/batteryInfo"):
            return httpx.Response(200, json={"value": {"level": 0.87, "state": 2}})
        if path == "/wda/locked":
            return httpx.Response(200, json={"value": state["locked"]})
        if path == "/wda/lock":
            state["locked"] = True
            return httpx.Response(200, json={"value": None})
        if path == "/wda/unlock":
            state["locked"] = False
            return httpx.Response(200, json={"value": None})
        if path == "/screenshot":
            return httpx.Response(200, json={"value": base64.b64encode(SAMPLE_PNG).decode("ascii")})
        if path == "/source":
            return httpx.Response(200, json={"value": SAMPLE_WDA_XML})
        if path.endswith("/wda/apps/list"):
            return httpx.Response(200, json={"value": [
                {"bundleId": "com.apple.mobilesafari"},
                {"bundleId": "com.tencent.xin"},
            ]})
        if path.endswith(("/actions", "/wda/keys", "/wda/pressButton", "/wda/apps/launch", "/wda/apps/terminate", "/appium/settings")) or path == "/wda/homescreen":
            return httpx.Response(200, json={"value": None})
        if str(request.url).endswith(":9100") or str(request.url).endswith(":9100/"):
            boundary = b"--BoundaryString\r\nContent-Type: image/jpeg\r\n\r\n" + SAMPLE_JPEG + b"\r\n"
            return httpx.Response(200, content=boundary * 3, headers={"Content-Type": "multipart/x-mixed-replace; boundary=BoundaryString"})
        return httpx.Response(404, json={"error": f"unhandled {method} {path}"})

    transport = httpx.MockTransport(_handler)
    RealAsyncClient = httpx.AsyncClient
    orig_init = IosSession.__init__

    def patched_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self._client = RealAsyncClient(base_url=self.base_url, transport=transport, timeout=15.0)

    monkeypatch.setattr(IosSession, "__init__", patched_init)
    monkeypatch.setattr("narci.ios_bridge.httpx.AsyncClient", lambda **kw: RealAsyncClient(transport=transport, **kw))

    try:
        conn = tc.post("/api/ios/connect", json={"url": "http://192.168.11.66:8100", "protocol": "auto"}, headers=headers)
        assert conn.status_code == 200 and conn.json()["ok"] is True
        dev = conn.json()["device"]
        serial = dev["serial"]
        assert serial.startswith("ios:")
        assert dev["protocol"] == "wda"
        assert dev["model"] == "iPhone 15 Pro"
        assert dev["width"] == 390 and dev["height"] == 844

        # 1. 设备列表可见
        devs = tc.get("/api/devices", headers=headers).json()
        matched = [d for d in devs if d["serial"] == serial]
        assert len(matched) == 1
        assert matched[0]["state"] == "device"
        assert matched[0]["model"] == "iPhone 15 Pro"
        assert matched[0]["width"] == 390 and matched[0]["height"] == 844

        # 2. 会话失效自动重建测试 + tap/swipe/text/key
        sess = ios_hub.get(serial)
        assert sess is not None
        state["invalidate_next_action"] = True
        for body in [
            {"action": "tap", "params": {"x": 120, "y": 240}},
            {"action": "swipe", "params": {"x": 50, "y": 600, "x2": 50, "y2": 200, "duration_ms": 250}},
            {"action": "text", "params": {"text": "你好iOS"}},
            {"action": "key", "params": {"key": "home"}},
            {"action": "key", "params": {"key": "back"}},
            {"action": "key", "params": {"key": "recents"}},
        ]:
            r = tc.post(f"/api/devices/{serial}/input", json=body, headers=headers)
            assert r.status_code == 200 and r.json()["ok"] is True
        assert sess.session_id == "wda-sess-2"

        # 3. 截图、控件树与元素定位、应用管理
        png_r = tc.get(f"/api/devices/{serial}/screenshot.png", headers=headers)
        assert png_r.status_code == 200 and png_r.content == SAMPLE_PNG

        hier_r = tc.get(f"/api/devices/{serial}/hierarchy", headers=headers)
        assert hier_r.status_code == 200 and hier_r.json()["count"] >= 2

        el_r = tc.get(f"/api/devices/{serial}/elements?kind=text&value=无线局域网", headers=headers)
        assert el_r.status_code == 200 and len(el_r.json()["elements"]) == 1

        apps_r = tc.get(f"/api/devices/{serial}/apps", headers=headers)
        assert apps_r.status_code == 200 and "com.apple.mobilesafari" in apps_r.json()["apps"]

        launch_r = tc.post(f"/api/devices/{serial}/apps/com.apple.mobilesafari/launch", headers=headers)
        assert launch_r.status_code == 200 and launch_r.json()["ok"] is True

        # 4. /ws/mirror/ios:... 实时 MJPEG (0x04 + JPEG) 推流与 stats 查询
        auth_token = headers["Authorization"].split()[1]
        with tc.websocket_connect(f"/ws/mirror/{serial}?token={auth_token}&quality=medium") as mws:
            got_jpeg = False
            for _ in range(8):
                frame = mws.receive()
                b = frame.get("bytes")
                if b and b[0] == 0x04:
                    assert b[1:3] == b"\xff\xd8"
                    assert b[-2:] == b"\xff\xd9"
                    got_jpeg = True
                    break
            assert got_jpeg is True

            mws.send_json({"action": "stats"})
            got_stats = False
            for _ in range(8):
                frame = mws.receive()
                if frame.get("text") and '"stats"' in frame["text"]:
                    got_stats = True
                    break
            assert got_stats is True

        # 5. 状态查询与断开移除
        st = tc.get("/api/ios/status", headers=headers).json()
        assert any(d["serial"] == serial for d in st["devices"])

        disc = tc.post("/api/ios/disconnect", json={"serial": serial}, headers=headers)
        assert disc.status_code == 200 and disc.json()["ok"] is True
        assert ios_hub.get(serial) is None
    finally:
        # Disconnect cleanly while still inside AnyIO portal / patched event context
        for s in list(ios_hub.sessions()):
            tc.post("/api/ios/disconnect", json={"serial": s.serial}, headers=headers)


def test_devicekit_ios_auto_detect_and_rpc(api, monkeypatch):
    tc, headers = api
    rpc_calls: list[str] = []

    def _dk_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/status":
            return httpx.Response(404, text="not wda")
        if path == "/health":
            return httpx.Response(200, json={"status": "ok", "device": "iPhone 16"})
        if path == "/rpc":
            body = json.loads(request.content.decode("utf-8"))
            method = body["method"]
            rpc_calls.append(method)
            rid = body["id"]
            if method == "device.info":
                return httpx.Response(200, json={
                    "jsonrpc": "2.0", "id": rid,
                    "result": {"name": "iPhone 16", "osVersion": "18.2", "udid": "DK-001", "width": 393, "height": 852, "scale": 3},
                })
            if method == "device.screenshot":
                return httpx.Response(200, json={
                    "jsonrpc": "2.0", "id": rid,
                    "result": {"data": base64.b64encode(SAMPLE_PNG).decode("ascii")},
                })
            if method == "device.ui.hierarchy":
                return httpx.Response(200, json={
                    "jsonrpc": "2.0", "id": rid,
                    "result": {"type": "XCUIElementTypeApplication", "label": "App", "children": [
                        {"type": "XCUIElementTypeButton", "label": "Confirm", "identifier": "ok_btn", "frame": {"x": 20, "y": 40, "width": 100, "height": 40}}
                    ]},
                })
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": rid, "result": {"ok": True}})
        return httpx.Response(404, text="missing")

    transport = httpx.MockTransport(_dk_handler)
    orig_init = IosSession.__init__

    def patched_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self._client = httpx.AsyncClient(base_url=self.base_url, transport=transport, timeout=15.0)

    monkeypatch.setattr(IosSession, "__init__", patched_init)

    try:
        conn = tc.post("/api/ios/connect", json={"url": "http://127.0.0.1:12004", "protocol": "auto"}, headers=headers)
        assert conn.status_code == 200
        dev = conn.json()["device"]
        serial = dev["serial"]
        assert dev["protocol"] == "devicekit"
        assert dev["width"] == 393 and dev["height"] == 852

        r1 = tc.post(f"/api/devices/{serial}/input", json={"action": "tap", "params": {"x": 50, "y": 80}}, headers=headers)
        r2 = tc.post(f"/api/devices/{serial}/input", json={"action": "text", "params": {"text": "devicekit"}}, headers=headers)
        assert r1.status_code == 200 and r2.status_code == 200
        hier = tc.get(f"/api/devices/{serial}/hierarchy", headers=headers)
        assert hier.status_code == 200 and hier.json()["count"] >= 2
        assert {"device.info", "device.io.tap", "device.io.type", "device.ui.hierarchy"}.issubset(set(rpc_calls))
    finally:
        for s in list(ios_hub.sessions()):
            tc.post("/api/ios/disconnect", json={"serial": s.serial}, headers=headers)
        assert not ios_hub.sessions()


def test_ios_persistence_and_delete_device(api, monkeypatch):
    tc, headers = api

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/status":
            return httpx.Response(200, json={
                "value": {
                    "state": "success",
                    "sessionId": "persist-1",
                    "os": {"name": "iOS", "version": "18.0"},
                    "device": {"name": "iPad mini"},
                }
            })
        if path.endswith("/window/size"):
            return httpx.Response(200, json={"value": {"width": 744, "height": 1133}})
        if path.endswith("/wda/screen"):
            return httpx.Response(200, json={"value": {"scale": 2}})
        return httpx.Response(404, text="nf")

    transport = httpx.MockTransport(_handler)
    RealAsyncClient = httpx.AsyncClient
    orig_init = IosSession.__init__

    def patched_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self._client = RealAsyncClient(base_url=self.base_url, transport=transport, timeout=15.0)

    monkeypatch.setattr(IosSession, "__init__", patched_init)

    try:
        conn = tc.post("/api/ios/connect", json={"url": "http://192.168.11.77:8100", "protocol": "wda"}, headers=headers)
        assert conn.status_code == 200
        serial = conn.json()["device"]["serial"]
        assert serial.startswith("ios:")

        # 验证已写入持久化配置，且清空内存后可恢复
        saved = nm.db.get_setting("ios_devices_json", "")
        assert "192.168.11.77:8100" in saved
        asyncio.run(ios_hub.close_all())
        assert ios_hub.get(serial) is None
        restored = asyncio.run(ios_hub.load_persisted())
        assert restored == 1 and ios_hub.get(serial) is not None

        # 通过统一 /api/devices/{serial} 删除应联动销毁 iOS 会话与持久化记录
        del_r = tc.delete(f"/api/devices/{serial}", headers=headers)
        assert del_r.status_code == 200 and del_r.json()["ok"] is True
        assert ios_hub.get(serial) is None
        assert "192.168.11.77:8100" not in nm.db.get_setting("ios_devices_json", "")
    finally:
        for s in list(ios_hub.sessions()):
            tc.post("/api/ios/disconnect", json={"serial": s.serial}, headers=headers)


def test_ios_scan_lan_auto_and_invalid_cidr(api, monkeypatch):
    tc, headers = api
    monkeypatch.setattr(adb, "detect_local_cidrs", lambda: ["192.0.2.0/29"])
    monkeypatch.setattr(adb, "get_local_ipv4s", lambda: {"127.0.0.1", "192.0.2.1"})

    async def _fake_scan_lan(hosts, timeout=1.0):
        assert len(hosts) > 0
        return []

    monkeypatch.setattr(ios_hub, "scan_lan", _fake_scan_lan)

    r_auto = tc.post("/api/ios/scan_lan", json={"cidr": "auto"}, headers=headers)
    assert r_auto.status_code == 200 and r_auto.json()["ok"] is True
    assert r_auto.json()["scanned"] > 0

    r_bad = tc.post("/api/ios/scan_lan", json={"cidr": "not-a-cidr"}, headers=headers)
    assert r_bad.status_code == 400


def test_discover_unpaired_usb_and_pair_endpoint(api, monkeypatch):
    tc, headers = api
    from narci import ios_bridge

    monkeypatch.setattr(ios_bridge, "detect_toolchains", lambda: {
        "go_ios": "ios.exe",
        "tidevice": False,
        "pymobiledevice3": False,
        "libimobiledevice": False,
    })

    pair_calls = {"count": 0}

    async def _fake_cli(cmd, timeout=8.0):
        sub = cmd[1] if len(cmd) > 1 else ""
        if sub == "list":
            return 0, '{"deviceList":["00008101001869990283001E"]}\n', ""
        if sub == "info":
            return 1, "", '{"level":"ERROR","err":"ReadPair failed"}'
        if sub == "pair":
            pair_calls["count"] += 1
            if pair_calls["count"] == 1:
                return 1, "", "PairingDialogResponsePending"
            return 0, "Paired", ""
        return 1, "", "unknown"

    monkeypatch.setattr(ios_bridge, "_run_cli", _fake_cli)
    monkeypatch.setattr(ios_bridge, "_usbmuxd_list_devices_sync", lambda timeout=2.5: [])
    monkeypatch.setattr(ios_bridge, "_find_tool_binary", lambda names: "ios.exe" if "ios" in names[0] else None)

    r_usb = tc.get("/api/ios/usb", headers=headers)
    assert r_usb.status_code == 200
    devs = r_usb.json()["devices"]
    assert len(devs) == 1
    assert devs[0]["udid"] == "00008101001869990283001E"
    assert devs[0]["paired"] is False

    r_p1 = tc.post("/api/ios/usb_pair", json={"udid": "00008101001869990283001E"}, headers=headers)
    assert r_p1.status_code == 200 and r_p1.json()["ok"] is False
    assert "信任此电脑" in r_p1.json()["message"]

    r_p2 = tc.post("/api/ios/usb_pair", json={"udid": "00008101001869990283001E"}, headers=headers)
    assert r_p2.status_code == 200 and r_p2.json()["ok"] is True


def test_repackage_wda_zip_to_ipa(tmp_path):
    import io
    import zipfile
    from narci.ios_bridge import _repackage_wda_zip_to_ipa

    src_buf = io.BytesIO()
    with zipfile.ZipFile(src_buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("WebDriverAgentRunner-Runner.app/Info.plist", b"<plist/>")
        z.writestr("WebDriverAgentRunner-Runner.app/WebDriverAgentRunner-Runner", b"\xcf\xfa\xed\xfe")

    dest_ipa = tmp_path / "WebDriverAgentRunner.ipa"
    cnt = _repackage_wda_zip_to_ipa(src_buf.getvalue(), dest_ipa)
    assert cnt == 2 and dest_ipa.is_file()
    with zipfile.ZipFile(dest_ipa) as out_z:
        names = set(out_z.namelist())
        assert "Payload/WebDriverAgentRunner-Runner.app/Info.plist" in names
        assert "Payload/WebDriverAgentRunner-Runner.app/WebDriverAgentRunner-Runner" in names


def test_prepare_ios18_device_and_builtin_signer_endpoints(api, monkeypatch, tmp_path):
    tc, headers = api
    from narci import ios_bridge

    fake_ipa = tmp_path / "WebDriverAgentRunner.ipa"
    fake_ipa.write_bytes(b"PK\x03\x04dummy")
    monkeypatch.setattr(ios_bridge, "_find_tool_binary", lambda names: names[0])
    monkeypatch.setattr(ios_bridge, "_find_ios_asset", lambda fn: str(fake_ipa))

    async def _fake_cli(cmd, timeout=8.0):
        sub = cmd[1] if len(cmd) > 1 else ""
        if sub == "info":
            return 0, '{"DeviceName":"iPhone 16","ProductType":"iPhone17,1","ProductVersion":"18.7.8"}', ""
        if sub == "tunnel" and len(cmd) > 2 and cmd[2] == "ls":
            return 0, "{}", ""
        if sub == "image":
            return 0, "mounted ok", ""
        if sub == "devmode":
            return 0, '{"DeveloperModeEnabled":true}', ""
        return 0, "", ""

    monkeypatch.setattr(ios_bridge, "_run_cli", _fake_cli)
    monkeypatch.setattr(ios_bridge, "_usbmuxd_list_devices_sync", lambda timeout=2.5: [])

    r_prep = tc.post("/api/ios/prepare_device", json={"udid": "UDID-IOS18"}, headers=headers)
    assert r_prep.status_code == 200
    pj = r_prep.json()
    assert pj["ok"] is True and pj["ios_version"] == "18.7.8" and pj["devmode_enabled"] is True

    # 模拟 Apple ID 登录 -> 2FA -> 签名安装 WDA
    logged_in = {"email": None}

    class _FakeStdin:
        def __init__(self, q):
            self._q = q
            self.written: list[str] = []

        def write(self, data: bytes) -> None:
            self.written.append(data.decode("utf-8"))
            self._q.put_nowait("prompt_done")

        async def drain(self) -> None:
            return None

    class _FakeStdout:
        def __init__(self, chunks: list[bytes], gate: asyncio.Queue = None):
            self._chunks = list(chunks)
            self._gate = gate

        async def read(self, _n: int = -1) -> bytes:
            if not self._chunks and self._gate is not None:
                await self._gate.get()
                return b""
            if not self._chunks:
                return b""
            return self._chunks.pop(0)

    class _FakeProc:
        def __init__(self, chunks: list[bytes], rc: int = 0, email_on_finish: str = ""):
            self._q = asyncio.Queue()
            self.stdin = _FakeStdin(self._q)
            self.stdout = _FakeStdout(chunks, self._q if chunks and b"code" in b"".join(chunks).lower() else None)
            self.returncode = None
            self._final_rc = rc
            self._email_on_finish = email_on_finish

        async def wait(self) -> int:
            self.returncode = self._final_rc
            if self._email_on_finish and self._final_rc == 0:
                logged_in["email"] = self._email_on_finish
            return self._final_rc

        async def communicate(self):
            rem = b"".join(self.stdout._chunks)
            self.stdout._chunks.clear()
            self.returncode = self._final_rc
            return rem, b""

        def kill(self) -> None:
            self.returncode = -9

    sign_cmds: list[tuple] = []

    async def _fake_exec(*args, **kwargs):
        sub = args[1] if len(args) > 1 else ""
        if sub == "account" and len(args) > 2:
            act = args[2]
            if act == "list":
                if logged_in["email"]:
                    txt = f"[Apple] Dev {logged_in['email']} (selected)\n".encode("utf-8")
                else:
                    txt = b"No accounts found.\n"
                return _FakeProc([txt], 0)
            if act == "login":
                email = args[4]
                return _FakeProc([
                    b"Enter password: ",
                    b"Enter the code sent to your device, or type 'sms': ",
                ], 0, email_on_finish=email)
            if act == "logout":
                logged_in["email"] = None
                return _FakeProc([b"Logged out.\n"], 0)
        if sub == "sign":
            sign_cmds.append(args)
            return _FakeProc([b"Signing...\nInstallation complete!\n"], 0)
        return _FakeProc([b""], 0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    # Mock usbmuxd 响应：验证优先将数字 DeviceID "2" 传给 plumesign，空列表时回退带连字符标准 UDID
    mux_devices = [
        {"DeviceID": 2, "Properties": {"ConnectionType": "USB", "DeviceID": 2, "SerialNumber": "00008101001869990283001E"}},
    ]
    monkeypatch.setattr(ios_bridge, "_usbmuxd_list_devices_sync", lambda timeout=2.5: list(mux_devices))

    a0 = tc.get("/api/ios/apple_accounts", headers=headers).json()
    assert a0["selected"] is None

    l1 = tc.post("/api/ios/apple_login", json={"email": "test@icloud.com", "password": "secret"}, headers=headers)
    assert l1.status_code == 200 and l1.json()["status"] == "need_2fa"
    assert l1.json()["can_sms"] is True
    lid = l1.json()["login_id"]

    l2 = tc.post("/api/ios/apple_login_2fa", json={"login_id": lid, "code": "123456"}, headers=headers)
    assert l2.status_code == 200 and l2.json()["status"] == "logged_in"

    a1 = tc.get("/api/ios/apple_accounts", headers=headers).json()
    assert a1["selected"] == "test@icloud.com"

    # 1) usbmuxd 在线时，传入 plumesign 的 --udid 应为数字 DeviceID "2"，响应 udid 为标准带连字符格式
    s1 = tc.post("/api/ios/sign_install_wda", json={"udid": "00008101001869990283001E"}, headers=headers)
    assert s1.status_code == 200 and s1.json()["ok"] is True
    assert s1.json()["udid"] == "00008101-001869990283001E"
    assert s1.json()["device_id"] == "2"
    assert sign_cmds and "--udid" in sign_cmds[-1]
    uid_idx = sign_cmds[-1].index("--udid")
    assert sign_cmds[-1][uid_idx + 1] == "2"

    # 2) usbmuxd 返回空时，回退传入带连字符的标准 UDID "00008101-001869990283001E"
    mux_devices.clear()
    s2 = tc.post("/api/ios/sign_install_wda", json={"udid": "00008101001869990283001E"}, headers=headers)
    assert s2.status_code == 200 and s2.json()["ok"] is True
    uid_idx2 = sign_cmds[-1].index("--udid")
    assert sign_cmds[-1][uid_idx2 + 1] == "00008101-001869990283001E"

    lo = tc.post("/api/ios/apple_logout", headers=headers)
    assert lo.status_code == 200 and lo.json()["ok"] is True


def test_ios_udid_format_helpers():
    # 24 位现代 Apple UDID 双向归一化
    assert ios_bridge._format_apple_udid("00008101001869990283001E") == "00008101-001869990283001E"
    assert ios_bridge._format_go_ios_udid("00008101-001869990283001E") == "00008101001869990283001E"
    # 已经是标准格式保持幂等
    assert ios_bridge._format_apple_udid("00008101-001869990283001E") == "00008101-001869990283001E"
    assert ios_bridge._format_go_ios_udid("00008101001869990283001E") == "00008101001869990283001E"
    # 40 位传统 SHA1 UDID 保持原样不变
    legacy = "4e8d3b9e2a1f7c6b0d5a4e3f2a1b0c9d8e7f6a5b"
    assert ios_bridge._format_apple_udid(legacy) == legacy
    assert ios_bridge._format_go_ios_udid(legacy) == legacy


def test_resolve_usbmuxd_device_id_prefers_usb(monkeypatch):
    fake_entries = [
        {"DeviceID": 9, "Properties": {"ConnectionType": "Network", "DeviceID": 9, "SerialNumber": "00008101001869990283001E"}},
        {"DeviceID": 2, "Properties": {"ConnectionType": "USB", "DeviceID": 2, "SerialNumber": "00008101001869990283001E"}},
    ]
    monkeypatch.setattr(ios_bridge, "_usbmuxd_list_devices_sync", lambda timeout=2.5: fake_entries)
    assert asyncio.run(ios_bridge._resolve_usbmuxd_device_id("00008101001869990283001E")) == "2"
    assert asyncio.run(ios_bridge._resolve_usbmuxd_device_id("00008101-001869990283001E")) == "2"
    assert asyncio.run(ios_bridge._resolve_usbmuxd_device_id("999999990000000000000000")) is None


def test_ios_ddi_restore_rules_and_tss_parse():
    import plistlib
    from narci.ios_ddi import apply_restore_request_rules, parse_tss_response

    entry = {"Digest": b"abc", "Trusted": True}
    tss_params = {"ApProductionMode": True, "ApSecurityMode": True, "ApSupportsImg4": True}
    rules = [
        {
            "Conditions": {"ApRawProductionMode": True, "ApRawSecurityMode": True},
            "Actions": {"EPRO": True, "ESEC": True, "SkipMe": 255},
        },
        {
            "Conditions": {"ApRawProductionMode": False},
            "Actions": {"EPRO": False},
        },
    ]
    apply_restore_request_rules(entry, tss_params, rules)
    assert entry["EPRO"] is True
    assert entry["ESEC"] is True
    assert "SkipMe" not in entry

    ticket_xml = plistlib.dumps({"ApImg4Ticket": b"\x30\x82\x01\x00"}, fmt=plistlib.FMT_XML).decode("utf-8")
    raw_ok = f"STATUS=0&MESSAGE=SUCCESS&REQUEST_STRING={ticket_xml}"
    assert parse_tss_response(raw_ok) == b"\x30\x82\x01\x00"

    with pytest.raises(RuntimeError, match="STATUS=94"):
        parse_tss_response("STATUS=94&MESSAGE=This device isn't eligible&REQUEST_STRING=")


def test_ensure_ddi_mounted_falls_back_on_windows_x509(tmp_path, monkeypatch):
    ddi_dir = tmp_path / "ddi"
    restore_dir = ddi_dir / "ddi-17E5179g" / "Restore"
    restore_dir.mkdir(parents=True)
    (restore_dir / "BuildManifest.plist").write_text("<plist/>", encoding="utf-8")

    monkeypatch.setattr(ios_bridge, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ios_bridge, "_find_tool_binary", lambda names: "ios.exe")
    monkeypatch.setattr(
        ios_bridge,
        "_usbmuxd_list_devices_sync",
        lambda timeout=2.5: [{"DeviceID": 2, "Properties": {"ConnectionType": "USB", "DeviceID": 2, "SerialNumber": "00008101001869990283001E"}}],
    )

    async def _fake_cli(cmd, timeout=8.0):
        if len(cmd) >= 3 and cmd[1] == "image" and cmd[2] == "list":
            return 0, '{"level":"INFO","msg":"none"}', ""
        if len(cmd) >= 3 and cmd[1] == "image" and cmd[2] == "auto":
            # 故意包含 personalized 字样，验证不再被错误当成已挂载成功
            return 1, "", 'err="MountImage: personalized image x509: certificate signed by unknown authority"'
        return 0, "", ""

    monkeypatch.setattr(ios_bridge, "_run_cli", _fake_cli)

    fallback_calls = []

    def _fake_mount(udid, rdir, dev_id, ca_bundle=None):
        fallback_calls.append((udid, rdir, dev_id))
        return {"ok": True, "message": "开发者镜像 (DDI) 已挂载就绪 (内置 Apple TSS 通道)"}

    monkeypatch.setattr(ios_bridge, "mount_personalized_ddi_sync", _fake_mount)

    res = asyncio.run(ios_hub.ensure_ddi_mounted("00008101001869990283001E"))
    assert res["ok"] is True
    assert len(fallback_calls) == 1
    assert fallback_calls[0][1] == restore_dir
    assert fallback_calls[0][2] == 2


def test_wda_two_pass_xctest_signing_and_error_hints(tmp_path, monkeypatch, api):
    import zipfile

    tc, headers = api
    ipa_path = tmp_path / "WebDriverAgentRunner.ipa"
    with zipfile.ZipFile(ipa_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Payload/WebDriverAgentRunner-Runner.app/Info.plist", b"<plist>ORIG_OUTER</plist>")
        zf.writestr("Payload/WebDriverAgentRunner-Runner.app/WebDriverAgentRunner-Runner", b"RUNNER_BIN")
        zf.writestr("Payload/WebDriverAgentRunner-Runner.app/PlugIns/WebDriverAgentRunner.xctest/WebDriverAgentRunner", b"XCTEST_RAW")
        zf.writestr("Payload/WebDriverAgentRunner-Runner.app/PlugIns/WebDriverAgentRunner.xctest/Info.plist", b"<plist>XCTEST_INFO</plist>")
        zf.writestr(
            "Payload/WebDriverAgentRunner-Runner.app/PlugIns/WebDriverAgentRunner.xctest/Frameworks/WebDriverAgentLib.framework/WebDriverAgentLib",
            b"WDALIB_BIN",
        )
        zf.writestr("Payload/WebDriverAgentRunner-Runner.app/PlugIns/WebDriverAgentRunner.xctest.dSYM/Contents/Info.plist", b"DSYM")

    monkeypatch.setattr(ios_bridge, "_find_tool_binary", lambda names: "plumesign.exe" if "plumesign" in names[0] else None)
    monkeypatch.setattr(ios_bridge, "_find_ios_asset", lambda fn: str(ipa_path))
    monkeypatch.setattr(
        ios_bridge,
        "_usbmuxd_list_devices_sync",
        lambda timeout=2.5: [{"DeviceID": 2, "Properties": {"ConnectionType": "USB", "DeviceID": 2, "SerialNumber": "00008101001869990283001E"}}],
    )

    pass_records = []

    class _Proc:
        def __init__(self, out: bytes, rc: int = 0):
            self._out = out
            self.returncode = rc

        async def communicate(self):
            return self._out, b""

        def kill(self):
            self.returncode = -9

    async def _fake_exec(*args, **kwargs):
        sub = args[1] if len(args) > 1 else ""
        if sub == "account" and len(args) > 2 and args[2] == "list":
            return _Proc(b"[Apple] Dev test@icloud.com (selected)\n", 0)
        if sub == "sign":
            p_idx = args.index("-p")
            in_ipa = args[p_idx + 1]
            with zipfile.ZipFile(in_ipa, "r") as zf:
                names = set(zf.namelist())
                outer_plist = zf.read("Payload/WebDriverAgentRunner-Runner.app/Info.plist")
                xctest_bin = zf.read(
                    "Payload/WebDriverAgentRunner-Runner.app/PlugIns/WebDriverAgentRunner.framework/WebDriverAgentRunner"
                    if "Payload/WebDriverAgentRunner-Runner.app/PlugIns/WebDriverAgentRunner.framework/WebDriverAgentRunner" in names
                    else "Payload/WebDriverAgentRunner-Runner.app/PlugIns/WebDriverAgentRunner.xctest/WebDriverAgentRunner"
                )
            pass_records.append((list(args), names, outer_plist, xctest_bin))

            if "-o" in args and "--register-and-install" not in args:
                out_ipa = args[args.index("-o") + 1]
                # 验证 Pass 1：.xctest 重命名为 .framework，Frameworks 提升到外层，.dSYM 已过滤
                assert "Payload/WebDriverAgentRunner-Runner.app/PlugIns/WebDriverAgentRunner.framework/WebDriverAgentRunner" in names
                assert "Payload/WebDriverAgentRunner-Runner.app/Frameworks/WebDriverAgentLib.framework/WebDriverAgentLib" in names
                assert not any(".dSYM" in n for n in names)
                assert not any(".xctest/" in n for n in names)
                with zipfile.ZipFile(out_ipa, "w", zipfile.ZIP_DEFLATED) as outz:
                    with zipfile.ZipFile(in_ipa, "r") as inz:
                        for item in inz.infolist():
                            content = inz.read(item.filename)
                            if item.filename == "Payload/WebDriverAgentRunner-Runner.app/Info.plist":
                                content = b"<plist>TEAM_MODIFIED_IN_PASS1</plist>"
                            elif item.filename.endswith("PlugIns/WebDriverAgentRunner.framework/WebDriverAgentRunner"):
                                content = b"XCTEST_SIGNED_P1"
                            outz.writestr(item.filename, content)
                    outz.writestr(
                        "Payload/WebDriverAgentRunner-Runner.app/PlugIns/WebDriverAgentRunner.framework/_CodeSignature/CodeResources",
                        b"<plist>CR_P1</plist>",
                    )
                return _Proc(b"Signed stage1\n", 0)

            # 验证 Pass 2：还原 .xctest/ 含已签名二进制和 _CodeSignature，保留原始外层 Info.plist，无残留 .framework 或 .dSYM
            assert "Payload/WebDriverAgentRunner-Runner.app/PlugIns/WebDriverAgentRunner.xctest/WebDriverAgentRunner" in names
            assert "Payload/WebDriverAgentRunner-Runner.app/PlugIns/WebDriverAgentRunner.xctest/_CodeSignature/CodeResources" in names
            assert "Payload/WebDriverAgentRunner-Runner.app/Frameworks/WebDriverAgentLib.framework/WebDriverAgentLib" in names
            assert not any("PlugIns/WebDriverAgentRunner.framework" in n for n in names)
            assert not any(".dSYM" in n for n in names)
            assert outer_plist == b"<plist>ORIG_OUTER</plist>"
            assert xctest_bin == b"XCTEST_SIGNED_P1"
            return _Proc(b"Installation complete!\n", 0)
        return _Proc(b"", 0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    r = tc.post("/api/ios/sign_install_wda", json={"udid": "00008101001869990283001E"}, headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["xctest_signed"] is True
    assert body["device_id"] == "2"
    assert len(pass_records) == 2

    # 验证 runwda 错误识别：即使日志前文带 go-ios/testmanagerd，Error code: 103 也不再误报 DDI
    err_msg = ios_hub._format_runwda_exit_error(
        '{"level":"INFO","msg":"Killing test runner","module":"go-ios/testmanagerd","pid":50675}\n'
        '{"level":"ERROR","msg":"Failed running WDA","error":"Failed to load the test bundle (Error code: 103, Domain: com.apple.XCTestErrorDomain)"}'
    )
    assert ".xctest" in err_msg and "一键签名并安装 WDA" in err_msg
    assert "DDI" not in err_msg


def test_fast_lockdown_info_and_timeout_error_hints(monkeypatch):
    # 1) 测试 _run_cli 超时返回非空报错信息并 kill 进程
    class _HangingProc:
        def __init__(self):
            self.returncode = None
            self.killed = False

        async def communicate(self):
            await asyncio.sleep(5)
            return b"", b""

        def kill(self):
            self.killed = True
            self.returncode = -9

        async def wait(self):
            return self.returncode

    async def _hang_exec(*_a, **_kw):
        return _HangingProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _hang_exec)
    rc, _out, err = asyncio.run(ios_bridge._run_cli(["ios.exe", "info"], timeout=0.05))
    assert rc == -1 and "超时" in err

    # 2) 测试直连 lockdownd 读取设备信息优先于超时的 go-ios info
    monkeypatch.setattr(ios_bridge, "_find_tool_binary", lambda names: "ios.exe" if "ios" in names[0] else None)
    monkeypatch.setattr(
        ios_bridge,
        "_usbmuxd_list_devices_sync",
        lambda timeout=2.5: [{"DeviceID": 3, "Properties": {"ConnectionType": "USB", "DeviceID": 3, "SerialNumber": "00008101001869990283001E"}}],
    )
    monkeypatch.setattr(
        ios_bridge,
        "read_device_info_sync",
        lambda udid, dev_id, timeout=6.0: {
            "DeviceName": "测试iPhone",
            "ProductType": "iPhone13,2",
            "ProductVersion": "18.7.8",
            "UniqueDeviceID": "00008101-001869990283001E",
        },
    )
    devs = asyncio.run(ios_bridge.discover_usb_devices())
    assert len(devs) == 1
    assert devs[0]["paired"] is True
    assert devs[0]["name"] == "测试iPhone"
    assert devs[0]["ios_version"] == "18.7.8"

    # 3) 当 lockdownd 与 go-ios 均报非配对超时错误时，不再误报“尚未信任配对”
    async def _timeout_cli(*_a, **_kw):
        return -1, "", "命令超时 (12s)"

    monkeypatch.setattr(ios_bridge, "_run_cli", _timeout_cli)
    monkeypatch.setattr(
        ios_bridge,
        "read_device_info_sync",
        lambda udid, dev_id, timeout=6.0: (_ for _ in ()).throw(RuntimeError("socket timeout")),
    )
    with pytest.raises(ios_bridge.IosBridgeError, match="读取 iPhone 设备信息失败"):
        asyncio.run(ios_hub.prepare_ios_device("00008101001869990283001E"))


def test_sign_install_wda_error35_device_already_exists_fallback(tmp_path, monkeypatch, api):
    import zipfile

    tc, headers = api
    ipa_path = tmp_path / "WebDriverAgentRunner.ipa"
    with zipfile.ZipFile(ipa_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Payload/WebDriverAgentRunner-Runner.app/Info.plist", b"<plist>OUTER</plist>")
        zf.writestr("Payload/WebDriverAgentRunner-Runner.app/WebDriverAgentRunner-Runner", b"RUNNER_BIN")
        zf.writestr("Payload/WebDriverAgentRunner-Runner.app/PlugIns/WebDriverAgentRunner.xctest/WebDriverAgentRunner", b"XCTEST_RAW")
        zf.writestr("Payload/WebDriverAgentRunner-Runner.app/PlugIns/WebDriverAgentRunner.xctest/Info.plist", b"<plist>XCT</plist>")

    monkeypatch.setattr(ios_bridge, "_find_tool_binary", lambda names: "plumesign.exe" if "plumesign" in names[0] else None)
    monkeypatch.setattr(ios_bridge, "_find_ios_asset", lambda fn: str(ipa_path))
    monkeypatch.setattr(
        ios_bridge,
        "_usbmuxd_list_devices_sync",
        lambda timeout=2.5: [{"DeviceID": 2, "Properties": {"ConnectionType": "USB", "DeviceID": 2, "SerialNumber": "00008101001869990283001E"}}],
    )

    device_install_calls: list[list[str]] = []

    class _Proc:
        def __init__(self, out: bytes, rc: int = 0):
            self._out = out
            self.returncode = rc

        async def communicate(self):
            return self._out, b""

        def kill(self):
            self.returncode = -9

    async def _fake_exec(*args, **kwargs):
        sub = args[1] if len(args) > 1 else ""
        if sub == "account" and len(args) > 2 and args[2] == "list":
            return _Proc(b"[Apple] Dev test@icloud.com (selected)\n", 0)
        if sub == "sign":
            in_ipa = args[args.index("-p") + 1]
            if "--register-and-install" in args:
                # 模拟上游 Error 35：设备已存在于 Apple Team
                return _Proc(
                    b"Error: Developer API error 35 (HTTP Some(200)): A device with number '00008101-001869990283001E' already exists on this team.",
                    1,
                )
            out_ipa = args[args.index("-o") + 1]
            with zipfile.ZipFile(out_ipa, "w", zipfile.ZIP_DEFLATED) as outz:
                with zipfile.ZipFile(in_ipa, "r") as inz:
                    for item in inz.infolist():
                        outz.writestr(item.filename, inz.read(item.filename))
                if out_ipa.endswith("stage1_signed.ipa"):
                    outz.writestr(
                        "Payload/WebDriverAgentRunner-Runner.app/PlugIns/WebDriverAgentRunner.framework/_CodeSignature/CodeResources",
                        b"<plist>CR_P1</plist>",
                    )
                else:
                    outz.writestr(
                        "Payload/WebDriverAgentRunner-Runner.app/_CodeSignature/CodeResources",
                        b"<plist>CR_FINAL</plist>",
                    )
            return _Proc(b"Signed ok\n", 0)
        if sub == "device":
            device_install_calls.append(list(args))
            inst_ipa = args[args.index("-i") + 1]
            with zipfile.ZipFile(inst_ipa, "r") as zf:
                names = set(zf.namelist())
                assert "Payload/WebDriverAgentRunner-Runner.app/PlugIns/WebDriverAgentRunner.xctest/_CodeSignature/CodeResources" in names
                assert "Payload/WebDriverAgentRunner-Runner.app/_CodeSignature/CodeResources" in names
            return _Proc(b"Installed ok\n", 0)
        return _Proc(b"", 0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    r = tc.post("/api/ios/sign_install_wda", json={"udid": "00008101001869990283001E"}, headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["xctest_signed"] is True
    assert body["device_id"] == "2"
    assert len(device_install_calls) == 1
    assert "-u" in device_install_calls[0] and device_install_calls[0][device_install_calls[0].index("-u") + 1] == "2"


def test_ios_stream_stability_quality_and_screenshot_cache(api, monkeypatch):
    tc, headers = api
    counts = {"window_size": 0, "screenshot": 0}
    settings_log: list[dict] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        body = json.loads(request.content.decode("utf-8")) if request.content else None

        if path == "/status":
            return httpx.Response(200, json={
                "value": {"state": "success", "sessionId": "wda-q-1", "os": {"name": "iOS", "version": "18.7"}, "device": {"name": "iPhone 12"}}
            })
        if path.endswith("/window/size"):
            counts["window_size"] += 1
            return httpx.Response(200, json={"value": {"width": 390, "height": 844}})
        if path.endswith("/wda/screen"):
            return httpx.Response(200, json={"value": {"scale": 3}})
        if path.endswith("/appium/settings") and method == "POST":
            settings_log.append((body or {}).get("settings") or {})
            return httpx.Response(200, json={"value": None})
        if path == "/screenshot":
            counts["screenshot"] += 1
            return httpx.Response(200, json={"value": base64.b64encode(SAMPLE_PNG).decode("ascii")})
        if path.endswith("/actions"):
            return httpx.Response(200, json={"value": None})
        if str(request.url).endswith(":9100") or str(request.url).endswith(":9100/"):
            import io as _io
            from PIL import Image as _Image
            buf = _io.BytesIO()
            _Image.new("RGB", (2, 2), (255, 0, 0)).save(buf, format="JPEG")
            boundary = b"--BoundaryString\r\nContent-Type: image/jpeg\r\n\r\n" + buf.getvalue() + b"\r\n"
            return httpx.Response(200, content=boundary * 4, headers={"Content-Type": "multipart/x-mixed-replace; boundary=BoundaryString"})
        return httpx.Response(404, json={"error": f"unhandled {path}"})

    transport = httpx.MockTransport(_handler)
    RealAsyncClient = httpx.AsyncClient
    orig_init = IosSession.__init__

    def patched_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self._client = RealAsyncClient(base_url=self.base_url, transport=transport, timeout=15.0)

    monkeypatch.setattr(IosSession, "__init__", patched_init)
    monkeypatch.setattr("narci.ios_bridge.httpx.AsyncClient", lambda **kw: RealAsyncClient(transport=transport, **kw))

    try:
        conn = tc.post("/api/ios/connect", json={"url": "http://192.168.11.88:8100", "protocol": "wda"}, headers=headers)
        assert conn.status_code == 200
        serial = conn.json()["device"]["serial"]
        sess = ios_hub.get(serial)
        assert sess is not None
        assert counts["window_size"] == 1

        # 清空服务端尺寸缓存再发点击，验证 iOS 直接复用 sess.width/height 而不再次请求 /window/size
        nm._wm_size_cache.pop(serial, None)
        tap_r = tc.post(f"/api/devices/{serial}/input", json={"action": "tap", "params": {"x_pct": 0.5, "y_pct": 0.5}}, headers=headers)
        assert tap_r.status_code == 200
        assert counts["window_size"] == 1

        # 打开投屏流 -> 发送实时清晰度切换 action="quality" -> 校验直接用 MJPEG 帧返回 screenshot.png（不打 /screenshot）
        auth_token = headers["Authorization"].split()[1]
        with tc.websocket_connect(f"/ws/mirror/{serial}?token={auth_token}&quality=medium") as mws:
            got_frame = False
            for _ in range(8):
                frame = mws.receive()
                if frame.get("bytes") and frame["bytes"][0] == 0x04:
                    got_frame = True
                    break
            assert got_frame is True

            assert any(
                s.get("mjpegScalingFactor") == 100
                and s.get("mjpegServerScreenshotQuality", 0) >= 75
                and s.get("waitForIdleTimeout") == 0
                and s.get("defaultActiveApplication") == "com.apple.springboard"
                for s in settings_log
            )

            mws.send_json({"action": "quality", "quality": "high"})
            mws.send_json({"action": "stats"})
            for _ in range(8):
                frame = mws.receive()
                if frame.get("text") and '"stats"' in frame["text"]:
                    break
            assert any(s.get("mjpegServerScreenshotQuality") == 85 and s.get("mjpegScalingFactor") == 100 for s in settings_log)

            png_r = tc.get(f"/api/devices/{serial}/screenshot.png", headers=headers)
            assert png_r.status_code == 200 and png_r.content.startswith(b"\x89PNG")
            assert counts["screenshot"] == 0
    finally:
        for s in list(ios_hub.sessions()):
            tc.post("/api/ios/disconnect", json={"serial": s.serial}, headers=headers)


def test_ios_overview_screenshot_prefers_mjpeg_and_no_double_timeout_on_tap(api, monkeypatch):
    tc, headers = api
    counts = {"screenshot": 0, "mjpeg": 0, "actions": 0, "tap0": 0}
    mode = {"tap_timeout": False, "actions_404": False}

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/status":
            return httpx.Response(200, json={
                "value": {"state": "success", "sessionId": "wda-res-1", "os": {"name": "iOS", "version": "18.7"}, "device": {"name": "iPhone 12"}}
            })
        if path == "/session" and request.method == "POST":
            return httpx.Response(200, json={"sessionId": "wda-res-2", "value": {"sessionId": "wda-res-2"}})
        if path.endswith("/appium/settings"):
            return httpx.Response(200, json={"value": None})
        if path.endswith("/window/size"):
            return httpx.Response(200, json={"value": {"width": 390, "height": 844}})
        if path.endswith("/wda/screen"):
            return httpx.Response(200, json={"value": {"scale": 3}})
        if path == "/screenshot":
            counts["screenshot"] += 1
            return httpx.Response(500, json={"value": {"error": "unable to capture screen"}})
        if path.endswith("/actions"):
            counts["actions"] += 1
            if mode["tap_timeout"]:
                raise httpx.ReadTimeout("timed out", request=request)
            if mode["actions_404"]:
                return httpx.Response(404, json={"value": {"error": "unknown command"}})
            return httpx.Response(200, json={"value": None})
        if path.endswith("/wda/tap/0"):
            counts["tap0"] += 1
            return httpx.Response(200, json={"value": None})
        if str(request.url).endswith(":9100") or str(request.url).endswith(":9100/"):
            counts["mjpeg"] += 1
            import io as _io
            from PIL import Image as _Image
            buf = _io.BytesIO()
            _Image.new("RGB", (4, 4), (0, 200, 100)).save(buf, format="JPEG")
            boundary = b"--BoundaryString\r\nContent-Type: image/jpeg\r\n\r\n" + buf.getvalue() + b"\r\n"
            return httpx.Response(200, content=boundary, headers={"Content-Type": "multipart/x-mixed-replace; boundary=BoundaryString"})
        return httpx.Response(404, json={"error": f"unhandled {path}"})

    transport = httpx.MockTransport(_handler)
    RealAsyncClient = httpx.AsyncClient
    orig_init = IosSession.__init__

    def patched_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self._client = RealAsyncClient(base_url=self.base_url, transport=transport, timeout=15.0)

    monkeypatch.setattr(IosSession, "__init__", patched_init)
    monkeypatch.setattr("narci.ios_bridge.httpx.AsyncClient", lambda **kw: RealAsyncClient(transport=transport, **kw))

    try:
        conn = tc.post("/api/ios/connect", json={"url": "http://192.168.11.99:8100", "protocol": "wda"}, headers=headers)
        assert conn.status_code == 200
        serial = conn.json()["device"]["serial"]

        # 1. 未开启实时投屏时，总览 screenshot.png 也从 :9100 MJPEG 抓帧，绝不触发 WDA /screenshot
        png_r = tc.get(f"/api/devices/{serial}/screenshot.png", headers=headers)
        assert png_r.status_code == 200 and png_r.content.startswith(b"\x89PNG")
        assert counts["mjpeg"] == 1
        assert counts["screenshot"] == 0

        # 2. /actions ReadTimeout 时不再二次死等 /wda/tap/0
        mode["tap_timeout"] = True
        tap_fail = tc.post(f"/api/devices/{serial}/input", json={"action": "tap", "params": {"x_pct": 0.5, "y_pct": 0.5}}, headers=headers)
        assert tap_fail.status_code == 200 and tap_fail.json()["ok"] is False
        assert counts["actions"] == 1
        assert counts["tap0"] == 0

        # 3. 当 /actions 明确返回 404 unknown command 时才回退 /wda/tap/0 并记住不再打 /actions
        mode["tap_timeout"] = False
        mode["actions_404"] = True
        tap_ok1 = tc.post(f"/api/devices/{serial}/input", json={"action": "tap", "params": {"x_pct": 0.5, "y_pct": 0.5}}, headers=headers)
        assert tap_ok1.status_code == 200 and tap_ok1.json()["ok"] is True
        assert counts["tap0"] == 1
        assert counts["actions"] == 2
        tap_ok2 = tc.post(f"/api/devices/{serial}/input", json={"action": "tap", "params": {"x_pct": 0.5, "y_pct": 0.5}}, headers=headers)
        assert tap_ok2.status_code == 200 and tap_ok2.json()["ok"] is True
        assert counts["actions"] == 2
        assert counts["tap0"] == 2

        # 4. 当托管 runwda 子进程意外退出时给出明确提示
        class _DeadProc:
            returncode = 1

            def poll(self):
                return 1

        sess = ios_hub.get(serial)
        assert sess is not None
        sess._wda_proc = _DeadProc()
        dead_r = tc.post(f"/api/devices/{serial}/input", json={"action": "tap", "params": {"x_pct": 0.5, "y_pct": 0.5}}, headers=headers)
        assert dead_r.status_code == 200 and dead_r.json()["ok"] is False
        assert "WDA 运行进程已退出" in dead_r.json()["error"]
    finally:
        for s in list(ios_hub.sessions()):
            tc.post("/api/ios/disconnect", json={"serial": s.serial}, headers=headers)
