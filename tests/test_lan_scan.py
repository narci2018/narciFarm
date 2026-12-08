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
