"""免账号应用分发中心 & Split APK / XAPK / 设备提取克隆测试."""
import asyncio
import io
import json
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import narci.main as nm
from narci import adb, app_hub, config, db


@pytest.fixture()
def isolated_repo(tmp_path, monkeypatch):
    old_conn = db._conn
    db._conn = None
    db.connect(tmp_path / "hub_test.db")
    repo = tmp_path / "apk_repo"
    bundled = tmp_path / "bundled_apks"
    uploads = tmp_path / "uploads"
    repo.mkdir(parents=True, exist_ok=True)
    bundled.mkdir(parents=True, exist_ok=True)
    uploads.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "APK_REPO_DIR", repo)
    monkeypatch.setattr(config, "BUNDLED_APKS_DIR", bundled)
    monkeypatch.setattr(nm, "UPLOADS_DIR", uploads)
    yield repo
    if db._conn:
        db._conn.close()
    db._conn = old_conn
    if db._conn is None:
        db.connect()


def _make_apk_bytes(pkg_tag: str = "dummy") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("AndroidManifest.xml", f"<manifest package='{pkg_tag}'/>")
        zf.writestr("classes.dex", b"dex\n035\x00" + b"0" * 64)
    return buf.getvalue()


def _make_xapk_bytes() -> bytes:
    buf = io.BytesIO()
    inner_apk = _make_apk_bytes("com.zhiliaoapp.musically")
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", json.dumps({
            "package_name": "com.zhiliaoapp.musically",
            "version_name": "37.8.1",
            "name": "TikTok",
        }))
        zf.writestr("base.apk", inner_apk)
        zf.writestr("config.arm64_v8a.apk", inner_apk)
        zf.writestr("config.armeabi_v7a.apk", inner_apk)
        zf.writestr("config.xxhdpi.apk", inner_apk)
        zf.writestr("../evil_escape.apk", inner_apk)
    return buf.getvalue()


def test_split_apk_abi_filtering_and_error_diagnosis():
    selected = app_hub.select_split_apk_members(
        ["config.xxhdpi.apk", "config.x86.apk", "config.arm64_v8a.apk", "config.armeabi_v7a.apk", "base.apk"],
        ["arm64-v8a", "armeabi-v7a"],
    )
    assert selected[0] == "base.apk"
    assert "config.arm64_v8a.apk" in selected
    assert "config.xxhdpi.apk" in selected
    assert "config.armeabi_v7a.apk" not in selected
    assert "config.x86.apk" not in selected

    assert "USB 安装" in app_hub.diagnose_install_error("Failure [INSTALL_FAILED_USER_RESTRICTED: Install canceled by user]")
    assert "CPU 架构" in app_hub.diagnose_install_error("INSTALL_FAILED_NO_MATCHING_ABIS")


def test_install_xapk_unpack_and_zip_slip_guard(isolated_repo, monkeypatch, tmp_path):
    xapk = tmp_path / "tiktok_37.8.1.xapk"
    xapk.write_bytes(_make_xapk_bytes())

    meta = app_hub.inspect_package_file(xapk)
    assert meta["format"] == "xapk"
    assert meta["package"] == "com.zhiliaoapp.musically"
    assert meta["version"] == "37.8.1"
    assert meta["name"] == "TikTok"

    captured = {}

    async def fake_shell(serial, cmd, timeout=8):
        return 0, "arm64-v8a,armeabi-v7a"

    async def fake_install_multiple(serial, apk_paths, extra_args=None, timeout=600):
        captured["serial"] = serial
        captured["names"] = [Path(p).name for p in apk_paths]
        return "Success"

    monkeypatch.setattr(adb, "shell", fake_shell)
    monkeypatch.setattr(adb, "install_multiple", fake_install_multiple)

    out = asyncio.run(app_hub.install_package_file("192.168.11.43:33755", xapk))
    assert "Success" in out
    assert captured["serial"] == "192.168.11.43:33755"
    assert captured["names"][0] == "base.apk"
    assert "config.arm64_v8a.apk" in captured["names"]
    assert "config.armeabi_v7a.apk" not in captured["names"]
    assert "evil_escape.apk" not in captured["names"]


def test_pull_from_device_single_and_split_bundle(isolated_repo, monkeypatch):
    apk_bytes = _make_apk_bytes("com.zhiliaoapp.musically")

    async def fake_paths(serial, pkg):
        if serial == "dev_single":
            return ["/data/app/tk/base.apk"]
        return ["/data/app/tk/base.apk", "/data/app/tk/split_config.arm64_v8a.apk"]

    async def fake_pull(serial, remote, local):
        Path(local).write_bytes(apk_bytes)

    monkeypatch.setattr(adb, "get_package_paths", fake_paths)
    monkeypatch.setattr(adb, "pull", fake_pull)

    it1 = asyncio.run(app_hub.pull_package_from_device("dev_single", "com.zhiliaoapp.musically", name="TikTok"))
    assert it1["format"] == "apk"
    assert it1["split_count"] == 1
    assert (isolated_repo / it1["filename"]).is_file()

    it2 = asyncio.run(app_hub.pull_package_from_device("dev_split", "com.zhiliaoapp.musically", name="TikTok Split"))
    assert it2["format"] == "apks"
    assert it2["split_count"] == 2
    assert (isolated_repo / it2["filename"]).is_file()


def test_app_hub_api_end_to_end(isolated_repo, monkeypatch, tmp_path):
    apk_bytes = _make_apk_bytes("com.aurora.store")
    xapk_bytes = _make_xapk_bytes()

    monkeypatch.setattr(
        app_hub,
        "resolve_preset_download",
        lambda pid: {
            "name": "Aurora Store",
            "package": "com.aurora.store",
            "version": "4.8.6",
            "filename": "AuroraStore-4.8.6.apk",
            "url": "https://example.com/AuroraStore-4.8.6.apk",
        },
    )

    def fake_dl(url, dest, timeout=120.0, max_bytes=512 * 1024 * 1024):
        dest.write_bytes(apk_bytes)
        return len(apk_bytes)

    monkeypatch.setattr(app_hub, "_download_file_sync", fake_dl)

    installed_calls = []

    async def fake_shell(serial, cmd, timeout=8):
        return 0, "arm64-v8a"

    async def fake_install(serial, apk_path, extra_args=None, timeout=600):
        installed_calls.append((serial, Path(apk_path).name))
        if serial == "bad_miui":
            raise adb.AdbError("INSTALL_FAILED_USER_RESTRICTED")
        return "Success"

    async def fake_install_multi(serial, apk_paths, extra_args=None, timeout=600):
        installed_calls.append((serial, [Path(p).name for p in apk_paths]))
        return "Success"

    monkeypatch.setattr(adb, "shell", fake_shell)
    monkeypatch.setattr(adb, "install", fake_install)
    monkeypatch.setattr(adb, "install_multiple", fake_install_multi)

    with TestClient(nm.app) as tc:
        r_login = tc.post("/api/login", json={"username": "admin", "password": "admin"})
        headers = {"Authorization": "Bearer " + r_login.json()["token"]}

        # 1) 查询列表 + 预设目录
        r_list = tc.get("/api/apk_repo", headers=headers)
        assert r_list.status_code == 200
        assert any(p["id"] == "aurora_store" for p in r_list.json()["presets"])

        # 2) 拉取预设 Aurora Store
        r_dl = tc.post("/api/apk_repo/download", headers=headers, json={"preset_id": "aurora_store"})
        assert r_dl.status_code == 200
        aurora_id = r_dl.json()["item"]["id"]

        # 3) 批量群装到两台设备（一台成功，一台小米拦截输出中文引导）
        r_bi = tc.post(f"/api/apk_repo/{aurora_id}/install", headers=headers, json={
            "serials": ["192.168.11.60:5555", "bad_miui"],
        })
        assert r_bi.status_code == 200
        body = r_bi.json()
        assert body["installed"] == 1
        assert body["total"] == 2
        bad_row = next(r for r in body["results"] if r["serial"] == "bad_miui")
        assert "USB 安装" in bad_row["error"]

        # 4) 上传 .xapk 并验证无效 HTML 被拒绝
        r_bad = tc.post(
            "/api/apk_repo/upload",
            headers=headers,
            files={"apk": ("broken.apk", b"<html>404</html>", "application/octet-stream")},
        )
        assert r_bad.status_code == 400

        r_up = tc.post(
            "/api/apk_repo/upload",
            headers=headers,
            files={"apk": ("TikTok.xapk", xapk_bytes, "application/octet-stream")},
        )
        assert r_up.status_code == 200
        xapk_id = r_up.json()["item"]["id"]
        assert r_up.json()["item"]["format"] == "xapk"

        # 5) 批量安装 .xapk + 旧版 /install 端点也支持 .xapk
        r_bi2 = tc.post(f"/api/apk_repo/{xapk_id}/install", headers=headers, json={"serials": ["192.168.11.43:33755"]})
        assert r_bi2.status_code == 200
        assert r_bi2.json()["installed"] == 1

        r_legacy = tc.post(
            "/api/devices/192.168.11.59:5555/install",
            headers=headers,
            files={"apk": ("TikTok.xapk", xapk_bytes, "application/octet-stream")},
        )
        assert r_legacy.status_code == 200
        assert "splits=3" in r_legacy.json()["out"]

        # 6) 删除条目
        r_del = tc.delete(f"/api/apk_repo/{xapk_id}", headers=headers)
        assert r_del.status_code == 200

        # 7) 内置离线包自动发现、允许一键安装、且不可被 DELETE 误删
        bundled_dir = config.BUNDLED_APKS_DIR
        b_apk = bundled_dir / "TikTok_44.3.1_arm64.apk"
        b_apk.write_bytes(_make_apk_bytes("com.zhiliaoapp.musically"))
        (bundled_dir / "TikTok_44.3.1_arm64.apk.json").write_text(
            json.dumps({
                "name": "TikTok (离线内置版)",
                "package": "com.zhiliaoapp.musically",
                "version": "44.3.1",
            }),
            encoding="utf-8",
        )
        r_list2 = tc.get("/api/apk_repo", headers=headers)
        assert r_list2.status_code == 200
        bundled_item = next(it for it in r_list2.json()["items"] if it.get("bundled"))
        assert bundled_item["id"] == "bundled:TikTok_44.3.1_arm64.apk"
        assert bundled_item["package"] == "com.zhiliaoapp.musically"
        r_bi_b = tc.post(f"/api/apk_repo/{bundled_item['id']}/install", headers=headers, json={"serials": ["192.168.11.60:5555"]})
        assert r_bi_b.status_code == 200
        assert r_bi_b.json()["installed"] == 1
        assert tc.delete(f"/api/apk_repo/{bundled_item['id']}", headers=headers).status_code == 400
