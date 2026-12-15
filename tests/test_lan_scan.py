"""局域网自动检测、无线 ADB 扫描与直连接口测试。"""
import asyncio
import socket

import pytest
from fastapi.testclient import TestClient

import narci.main as nm
from narci import adb


@pytest.fixture()
def api():
    with TestClient(nm.app) as tc:
        r = tc.post("/api/login", json={"username": "admin", "password": "admin"})
        assert r.status_code == 200
        headers = {"Authorization": "Bearer " + r.json()["token"]}
        yield tc, headers


def test_detect_local_cidrs_filters_and_prioritizes(monkeypatch):
    class FakeSocket:
        def __init__(self, *_a, **_kw):
            pass

        def connect(self, _addr):
            return None

        def getsockname(self):
            return ("192.168.11.42", 54321)

        def close(self):
            return None

    monkeypatch.setattr(adb.socket, "socket", FakeSocket)
    monkeypatch.setattr(
        adb.socket,
        "getaddrinfo",
        lambda *_a, **_kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("169.254.10.20", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("8.8.4.4", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("172.19.64.1", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.168.0.15", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.168.11.42", 0)),
        ],
    )

    cidrs = adb.detect_local_cidrs()
    assert cidrs[0] == "192.168.11.0/24"
    assert "192.168.0.0/24" in cidrs
    assert "172.19.64.0/24" in cidrs
    assert all(not c.startswith("127.") and not c.startswith("169.254.") and not c.startswith("8.8.") for c in cidrs)


def test_detect_local_cidrs_offline_fallback(monkeypatch):
    class OfflineSocket:
        def __init__(self, *_a, **_kw):
            pass

        def connect(self, _addr):
            raise OSError("network unreachable")

        def close(self):
            return None

    monkeypatch.setattr(adb.socket, "socket", OfflineSocket)
    monkeypatch.setattr(adb.socket, "getaddrinfo", lambda *_a, **_kw: [])
    assert adb.detect_local_cidrs() == ["192.168.1.0/24"]


def test_discover_mdns_targets_parses_endpoints(monkeypatch):
    async def fake_run(args, timeout=20, device=None, input_data=None):
        assert args == ["mdns", "services"]
        out = (
            "List of discovered mdns services\n"
            "adb-ABC-123\t_adb-tls-connect._tcp.\t192.168.11.88:39421\n"
            "adb-XYZ\t_adb._tcp.\t192.168.11.99:5555\n"
            "adb-local\t_adb._tcp.\t127.0.0.1:5555\n"
            "printer\t_ipp._tcp.\t192.168.11.2:631\n"
        ).encode("utf-8")
        return 0, out, b""

    monkeypatch.setattr(adb, "_run", fake_run)
    targets = asyncio.run(adb.discover_mdns_targets())
    assert targets == ["192.168.11.88:39421", "192.168.11.99:5555"]


def test_scan_lan_auto_and_mdns(monkeypatch):
    monkeypatch.setattr(adb, "detect_local_cidrs", lambda: ["192.168.11.0/30"])

    class DummyWriter:
        def close(self):
            return None

        async def wait_closed(self):
            return None

    async def fake_open(ip, port):
        if ip == "192.168.11.2" and port == 5555:
            return None, DummyWriter()
        raise ConnectionRefusedError()

    connected = []

    async def fake_connect(serial):
        connected.append(serial)
        return f"connected to {serial}"

    async def fake_mdns():
        return ["192.168.11.77:41234"]

    monkeypatch.setattr(adb.asyncio, "open_connection", fake_open)
    monkeypatch.setattr(adb, "connect", fake_connect)
    monkeypatch.setattr(adb, "discover_mdns_targets", fake_mdns)

    found = asyncio.run(adb.scan_lan())
    assert found == ["192.168.11.2", "192.168.11.77:41234"]
    assert connected == ["192.168.11.2:5555", "192.168.11.77:41234"]


def test_api_scan_lan_auto_connect_and_tcpip(api, monkeypatch):
    tc, headers = api
    monkeypatch.setattr(adb, "detect_local_cidrs", lambda: ["192.168.11.0/24"])

    scan_calls = []

    async def fake_scan_lan(cidr=None, port=5555, include_mdns=True):
        scan_calls.append((cidr, port, include_mdns))
        return ["192.168.11.105"]

    async def fake_refresh():
        return 1

    async def fake_connect(serial):
        return f"connected to {serial}"

    async def fake_tcpip(serial, port=5555):
        return f"restarting in TCP mode port: {port}"

    monkeypatch.setattr(adb, "scan_lan", fake_scan_lan)
    monkeypatch.setattr(nm, "refresh_devices", fake_refresh)
    monkeypatch.setattr(adb, "connect", fake_connect)
    monkeypatch.setattr(adb, "enable_tcpip", fake_tcpip)

    r_info = tc.get("/api/devices/lan_info", headers=headers)
    assert r_info.status_code == 200
    assert r_info.json()["cidrs"] == ["192.168.11.0/24"]

    r_auto = tc.post("/api/devices/scan_lan", json={}, headers=headers)
    assert r_auto.status_code == 200
    data = r_auto.json()
    assert data["found"] == ["192.168.11.105"]
    assert data["cidrs"] == ["192.168.11.0/24"]
    assert scan_calls[-1] == ("192.168.11.0/24", 5555, True)

    r_conn = tc.post("/api/devices/connect", json={"host": "192.168.11.108", "port": 5555}, headers=headers)
    assert r_conn.status_code == 200
    assert r_conn.json()["ok"] is True
    assert r_conn.json()["serial"] == "192.168.11.108:5555"

    r_tcp = tc.post("/api/devices/USB123/tcpip", json={"port": 5555}, headers=headers)
    assert r_tcp.status_code == 200
    assert r_tcp.json()["ok"] is True


def test_get_device_wlan_ip_and_usb_to_wifi(monkeypatch):
    async def noop_sleep(_secs):
        return None

    async def fake_run(args, timeout=20, device=None, input_data=None):
        assert device == "USB99"
        if args == ["shell", "ip", "-o", "-4", "addr", "show", "wlan0"]:
            return 0, b"25: wlan0    inet 192.168.11.88/24 brd 192.168.11.255 scope global wlan0", b""
        return 1, b"", b""

    async def fake_tcpip(serial, port=5555):
        assert serial == "USB99"
        return f"restarting in TCP mode port: {port}"

    async def fake_connect(ep):
        return f"connected to {ep}"

    monkeypatch.setattr(adb.asyncio, "sleep", noop_sleep)
    monkeypatch.setattr(adb, "_run", fake_run)
    monkeypatch.setattr(adb, "enable_tcpip", fake_tcpip)
    monkeypatch.setattr(adb, "connect", fake_connect)

    ip = asyncio.run(adb.get_device_wlan_ip("USB99"))
    assert ip == "192.168.11.88"

    res = asyncio.run(adb.usb_to_wifi("USB99", port=5555))
    assert res["ok"] is True
    assert res["wifi_serial"] == "192.168.11.88:5555"

    # Missing Wi-Fi IP raises AdbError
    async def fake_run_empty(*_a, **_kw):
        return 0, b"1: lo inet 127.0.0.1/8", b""

    monkeypatch.setattr(adb, "_run", fake_run_empty)
    with pytest.raises(adb.AdbError):
        asyncio.run(adb.usb_to_wifi("USB99"))


def test_adb_pair_success_and_error(monkeypatch):
    async def fake_run_ok(args, timeout=20, device=None, input_data=None):
        assert args == ["pair", "192.168.11.88:37123", "482910"]
        return 0, b"Successfully paired to 192.168.11.88:37123 [guid=adb-xxx]", b""

    monkeypatch.setattr(adb, "_run", fake_run_ok)
    out = asyncio.run(adb.pair("192.168.11.88:37123", "482910"))
    assert "Successfully paired" in out

    async def fake_run_fail(*_a, **_kw):
        return 1, b"", b"Failed: Wrong password"

    monkeypatch.setattr(adb, "_run", fake_run_fail)
    with pytest.raises(adb.AdbError):
        asyncio.run(adb.pair("192.168.11.88:37123", "000000"))


def test_api_lan_settings_usb_to_wifi_and_pair(api, monkeypatch):
    tc, headers = api
    from narci import db

    async def noop_sleep(_secs):
        return None

    monkeypatch.setattr(adb.asyncio, "sleep", noop_sleep)
    monkeypatch.setattr(nm.asyncio, "sleep", noop_sleep)

    async def fake_refresh():
        return 1

    monkeypatch.setattr(nm, "refresh_devices", fake_refresh)

    r_set = tc.put("/api/devices/lan_settings", json={"auto_usb_wifi": True}, headers=headers)
    assert r_set.status_code == 200
    assert r_set.json()["auto_usb_wifi"] is True
    assert db.get_setting("auto_usb_wifi") == "1"

    r_info = tc.get("/api/devices/lan_info", headers=headers)
    assert r_info.json()["auto_usb_wifi"] is True

    tc.put("/api/devices/lan_settings", json={"auto_usb_wifi": False}, headers=headers)

    async def fake_usb_to_wifi(serial, port=5555):
        return {
            "ok": True,
            "serial": serial,
            "wifi_serial": f"192.168.11.77:{port}",
            "ip": "192.168.11.77",
            "port": port,
            "tcpip_out": "restarting",
            "connect_out": f"connected to 192.168.11.77:{port}",
        }

    monkeypatch.setattr(adb, "usb_to_wifi", fake_usb_to_wifi)
    r_u2w = tc.post("/api/devices/USB123/usb_to_wifi", json={"port": 5555}, headers=headers)
    assert r_u2w.status_code == 200
    assert r_u2w.json()["wifi_serial"] == "192.168.11.77:5555"

    async def fake_pair(addr, code):
        return f"Successfully paired to {addr} [guid=abc]"

    async def fake_mdns():
        return ["192.168.11.88:41999"]

    async def fake_connect(ep):
        return f"connected to {ep}"

    monkeypatch.setattr(adb, "pair", fake_pair)
    monkeypatch.setattr(adb, "discover_mdns_targets", fake_mdns)
    monkeypatch.setattr(adb, "connect", fake_connect)

    r_pair = tc.post(
        "/api/devices/pair",
        json={"host": "192.168.11.88", "pair_port": 37123, "code": "482910"},
        headers=headers,
    )
    assert r_pair.status_code == 200
    assert r_pair.json()["ok"] is True
    assert r_pair.json()["connected"] == "192.168.11.88:41999"


def test_refresh_devices_auto_usb_wifi_skips_active_mirror(api, monkeypatch):
    _tc, _headers = api
    from narci import db

    db.set_setting("auto_usb_wifi", "1")
    nm._usb_wifi_tried_at.clear()
    nm._usb_wifi_map.clear()

    async def fake_list():
        return [
            {"serial": "USB_IDLE", "state": "device", "model": "Redmi", "product": "", "device": "", "transport_id": ""},
            {"serial": "USB_BUSY", "state": "device", "model": "Redmi", "product": "", "device": "", "transport_id": ""},
        ]

    async def fake_info(_s):
        return {"model": "Redmi", "android_version": "14", "sdk": "34"}

    async def fake_size(_s):
        return 1080, 2400

    async def fake_jar(_s):
        return None

    triggered = []

    async def fake_usb_to_wifi(serial, port=5555):
        triggered.append((serial, port))
        return {"ok": False, "serial": serial, "wifi_serial": ""}

    monkeypatch.setattr(adb, "list_devices", fake_list)
    monkeypatch.setattr(adb, "get_build_info", fake_info)
    monkeypatch.setattr(adb, "get_screen_size", fake_size)
    monkeypatch.setattr(nm, "ensure_jar_pushed", fake_jar)
    monkeypatch.setattr(adb, "usb_to_wifi", fake_usb_to_wifi)
    monkeypatch.setattr(nm.hub, "get", lambda s: object() if s == "USB_BUSY" else None)

    async def run_once():
        await nm.refresh_devices()
        await asyncio.sleep(0.02)

    asyncio.run(run_once())
    db.set_setting("auto_usb_wifi", "0")
    assert triggered == [("USB_IDLE", 5555)]


def test_decode_bytes_and_scan_skips_local_ips(monkeypatch):
    assert adb._decode_bytes("设备已连接".encode("utf-8")) == "设备已连接"
    assert adb._decode_bytes("由于目标计算机积极拒绝，无法连接".encode("gb18030")) == "由于目标计算机积极拒绝，无法连接"

    monkeypatch.setattr(adb, "detect_local_cidrs", lambda: ["192.168.11.0/30"])
    monkeypatch.setattr(adb, "get_local_ipv4s", lambda: {"127.0.0.1", "192.168.11.1"})
    probed = []

    async def fake_open(ip, port):
        probed.append(ip)
        raise ConnectionRefusedError()

    async def fake_mdns():
        return ["192.168.11.1:5555", "192.168.11.2:41234"]

    async def fake_connect(ep):
        return f"connected to {ep}"

    monkeypatch.setattr(adb.asyncio, "open_connection", fake_open)
    monkeypatch.setattr(adb, "discover_mdns_targets", fake_mdns)
    monkeypatch.setattr(adb, "connect", fake_connect)

    found = asyncio.run(adb.scan_lan())
    assert "192.168.11.1" not in probed
    assert found == ["192.168.11.2:41234"]


def test_delete_and_prune_offline_and_local_ghosts(api, monkeypatch):
    tc, headers = api
    from narci import db

    disconnected = []

    async def fake_disconnect(serial):
        disconnected.append(serial)
        return f"disconnected {serial}"

    async def fake_list():
        return [
            {"serial": "emulator-5554", "state": "device", "model": "SM", "product": "", "device": "", "transport_id": ""},
            {"serial": "192.168.11.42:5555", "state": "device", "model": "SM", "product": "", "device": "", "transport_id": ""},
            {"serial": "192.168.11.43:5555", "state": "device", "model": "Redmi", "product": "", "device": "", "transport_id": ""},
        ]

    monkeypatch.setattr(adb, "disconnect", fake_disconnect)
    monkeypatch.setattr(adb, "list_devices", fake_list)
    monkeypatch.setattr(adb, "get_local_ipv4s", lambda: {"127.0.0.1", "192.168.11.42"})

    for s in ("127.0.0.1:64370", "HYUONZDMW8CQ9TON", "emulator-5554", "192.168.11.42:5555", "192.168.11.43:5555"):
        db.upsert_device(s)

    r_del = tc.delete("/api/devices/127.0.0.1:64370", headers=headers)
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] is True
    assert db.get_device("127.0.0.1:64370") is None
    assert "127.0.0.1:64370" in disconnected

    r_prune = tc.post("/api/devices/prune_offline", json={"include_local_ghosts": True}, headers=headers)
    assert r_prune.status_code == 200
    removed = set(r_prune.json()["removed"])
    assert {"HYUONZDMW8CQ9TON", "192.168.11.42:5555"}.issubset(removed)
    assert db.get_device("HYUONZDMW8CQ9TON") is None
    assert db.get_device("192.168.11.42:5555") is None
    assert db.get_device("emulator-5554") is not None
    assert db.get_device("192.168.11.43:5555") is not None


def test_refresh_devices_auto_cleans_usb_shadow_and_stale_offline(api, monkeypatch):
    _tc, _headers = api
    from narci import db

    nm._usb_wifi_map.clear()
    nm._usb_wifi_map["USB_OLD"] = "192.168.11.43:5555"
    db.upsert_device("USB_OLD")
    db.upsert_device("192.168.11.43:5555")
    db.upsert_device("STALE_DEV")
    db.execute("UPDATE devices SET last_seen='2020-01-01 00:00:00' WHERE serial='STALE_DEV'", ())
    db.set_setting("auto_prune_offline", "1")

    async def fake_list():
        return [
            {"serial": "192.168.11.43:5555", "state": "device", "model": "Redmi", "product": "", "device": "", "transport_id": ""},
        ]

    async def fake_info(_s):
        return {"model": "Redmi", "android_version": "14", "sdk": "34"}

    async def fake_size(_s):
        return 1080, 2400

    async def fake_jar(_s):
        return None

    async def fake_disconnect(s):
        return f"disconnected {s}"

    monkeypatch.setattr(adb, "list_devices", fake_list)
    monkeypatch.setattr(adb, "get_build_info", fake_info)
    monkeypatch.setattr(adb, "get_screen_size", fake_size)
    monkeypatch.setattr(nm, "ensure_jar_pushed", fake_jar)
    monkeypatch.setattr(adb, "disconnect", fake_disconnect)

    asyncio.run(nm.refresh_devices())
    db.set_setting("auto_prune_offline", "0")

    assert db.get_device("USB_OLD") is None
    assert db.get_device("STALE_DEV") is None
    assert db.get_device("192.168.11.43:5555") is not None


def test_usb_wifi_history_persistence_and_prune_survival(api, monkeypatch):
    tc, headers = api
    nm.db.upsert_device("USB_HIST_1", model="RedmiK50")

    async def fake_usb_to_wifi(serial: str, port: int = 5555):
        return {
            "ok": True,
            "serial": serial,
            "wifi_serial": f"192.168.11.43:{port}",
            "ip": "192.168.11.43",
            "port": port,
            "tcpip_out": f"restarting in TCP mode port: {port}",
            "connect_out": f"connected to 192.168.11.43:{port}",
        }

    async def fake_list():
        return []

    monkeypatch.setattr(adb, "usb_to_wifi", fake_usb_to_wifi)
    monkeypatch.setattr(adb, "list_devices", fake_list)

    r_conv = tc.post("/api/devices/USB_HIST_1/usb_to_wifi", json={"port": 5555}, headers=headers)
    assert r_conv.status_code == 200 and r_conv.json()["ok"] is True

    r_info = tc.get("/api/devices/lan_info", headers=headers)
    assert r_info.status_code == 200
    hist_items = r_info.json()["usb_wifi_history"]
    assert any(h["usb_serial"] == "USB_HIST_1" and h["wifi_serial"] == "192.168.11.43:5555" and h["model"] == "RedmiK50" for h in hist_items)

    # 清理离线设备后，usb_wifi_history 仍完整保留
    r_prune = tc.post("/api/devices/prune_offline", json={}, headers=headers)
    assert r_prune.status_code == 200
    assert nm.db.get_device("USB_HIST_1") is None

    r_hist = tc.get("/api/devices/usb_wifi_history", headers=headers)
    assert r_hist.status_code == 200
    assert any(h["usb_serial"] == "USB_HIST_1" and h["wifi_serial"] == "192.168.11.43:5555" for h in r_hist.json()["items"])

    r_del = tc.delete("/api/devices/usb_wifi_history/USB_HIST_1", headers=headers)
    assert r_del.status_code == 200 and r_del.json()["deleted"] is True
    r_hist2 = tc.get("/api/devices/usb_wifi_history", headers=headers)
    assert all(h["usb_serial"] != "USB_HIST_1" for h in r_hist2.json()["items"])


def test_adb_run_ok_auto_restarts_daemon_on_5037_error(monkeypatch):
    monkeypatch.setattr(adb, "_last_daemon_restart_at", 0.0)
    calls = []
    first_devices = {"done": False}

    async def fake_run(args, timeout=20, device=None, input_data=None):
        calls.append(list(args))
        if args == ["devices", "-l"] and not first_devices["done"]:
            first_devices["done"] = True
            err = b"* daemon not running; starting now at tcp:5037\ncould not read ok from ADB Server\n* failed to start daemon\n"
            return 1, b"", err
        if args == ["devices", "-l"]:
            return 0, b"List of devices attached\n", b""
        if args in (["kill-server"], ["start-server"]):
            return 0, b"", b""
        return 0, b"", b""

    monkeypatch.setattr(adb, "_run", fake_run)
    out = asyncio.run(adb._run_ok(["devices", "-l"], timeout=10))
    assert b"List of devices attached" in out
    assert calls == [["devices", "-l"], ["kill-server"], ["start-server"], ["devices", "-l"]]



