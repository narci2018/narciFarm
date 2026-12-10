"""iOS 设备群控桥接 (WebDriverAgent / DeviceKit-iOS / MJPEG Mirror) 端到端测试。"""
import asyncio
import base64
import json

import httpx
import pytest
from fastapi.testclient import TestClient

import narci.main as nm
from narci import adb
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
