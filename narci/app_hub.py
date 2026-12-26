"""免账号应用分发中心 & Split APK / XAPK / APKM 群发安装引擎.

整合能力：
1. 本地软件库缓存（data/apk_repo）：一次上传 / 下载 / 提取，反复向多台设备群发安装；
2. 全格式支持：单体 .apk 以及 .xapk / .apkm / .apks / .zip 分包合集自动解包 + ABI 筛选 + adb install-multiple；
3. 免账号开源软件源：动态解析 Aurora Store（免登录 Google Play 匿名下载器）、Neo Store、F-Droid、Obtainium；
4. 同网设备提取：直接从已安装目标 App（如 TikTok）的在线手机通过 pm path + adb pull 提取单包/分包入库并群发给新手机。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import ssl
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Any, Optional

from . import adb, config
from .events import bus

_MANIFEST_LOCK = threading.Lock()
_SUPPORTED_EXTS = {".apk", ".xapk", ".apkm", ".apks", ".zip"}

# 预设免账号开源/独立安装工具清单
PRESET_CATALOG: list[dict[str, Any]] = [
    {
        "id": "aurora_store",
        "name": "Aurora Store",
        "package": "com.aurora.store",
        "category": "免账号商店",
        "summary": "免登录 Google Play 匿名客户端：推装到手机后，可在投屏内匿名搜装 TikTok / Instagram / Facebook 等海外正版应用并自动处理分包。",
        "homepage": "https://auroraoss.com/",
        "recommended": True,
    },
    {
        "id": "neo_store",
        "name": "Neo Store (F-Droid)",
        "package": "com.machiav3lli.fdroid",
        "category": "开源商店",
        "summary": "现代化免账号 F-Droid 开源应用商店客户端（支持多镜像加速，安装开源工具、输入法、代理/调试辅助等）。",
        "homepage": "https://github.com/NeoApplications/Neo-Store",
        "recommended": True,
    },
    {
        "id": "fdroid_official",
        "name": "F-Droid 官方版",
        "package": "org.fdroid.fdroid",
        "category": "开源商店",
        "summary": "F-Droid 官方经典客户端，纯自由开源软件库，无需注册登录。",
        "homepage": "https://f-droid.org/",
        "recommended": False,
    },
    {
        "id": "obtainium",
        "name": "Obtainium",
        "package": "dev.imranr.obtainium.fdroid",
        "category": "直链追踪器",
        "summary": "直接追踪 GitHub / GitLab / APKMirror 发布页自动下载更新 APK，适合免商店维护工具集。",
        "homepage": "https://github.com/ImranR98/Obtainium",
        "recommended": False,
    },
]

_ABI_TOKENS: dict[str, tuple[str, ...]] = {
    "arm64-v8a": ("arm64_v8a", "arm64-v8a", "arm64"),
    "armeabi-v7a": ("armeabi_v7a", "armeabi-v7a", "armeabi"),
    "x86_64": ("x86_64",),
    "x86": ("x86",),
}


def repo_dir() -> Path:
    d = Path(config.APK_REPO_DIR)
    d.mkdir(parents=True, exist_ok=True)
    return d


def manifest_path() -> Path:
    return repo_dir() / "manifest.json"


def _safe_ssl_context() -> ssl.SSLContext:
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass
    try:
        return ssl.create_default_context()
    except Exception:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx


def _read_manifest_unlocked() -> list[dict[str, Any]]:
    mp = manifest_path()
    if not mp.exists():
        return []
    try:
        raw = json.loads(mp.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return [x for x in raw if isinstance(x, dict)]
    except Exception:
        pass
    return []


def _write_manifest_unlocked(items: list[dict[str, Any]]) -> None:
    mp = manifest_path()
    tmp = mp.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(mp)


def bundled_apks_dir() -> Optional[Path]:
    raw = getattr(config, "BUNDLED_APKS_DIR", None)
    if not raw:
        return None
    d = Path(raw)
    return d if d.is_dir() else None


def list_bundled_items() -> list[dict[str, Any]]:
    bd = bundled_apks_dir()
    if not bd:
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(bd.iterdir()):
        if not p.is_file() or p.suffix.lower() not in _SUPPORTED_EXTS:
            continue
        sidecar: dict[str, Any] = {}
        sc_path = Path(f"{p}.json")
        if sc_path.is_file():
            with contextlib.suppress(Exception):
                raw = json.loads(sc_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    sidecar = raw
        ext = p.suffix.lower().lstrip(".")
        split_cnt = 1
        with contextlib.suppress(Exception):
            meta = inspect_package_file(p)
            ext = meta.get("format") or ext
            split_cnt = int(meta.get("split_count") or 1)
            if not sidecar.get("package") and meta.get("package"):
                sidecar["package"] = meta["package"]
            if not sidecar.get("version") and meta.get("version"):
                sidecar["version"] = meta["version"]
            if not sidecar.get("name") and meta.get("name"):
                sidecar["name"] = meta["name"]
        out.append({
            "id": f"bundled:{p.name}",
            "name": str(sidecar.get("name") or p.stem),
            "package": str(sidecar.get("package") or ""),
            "version": str(sidecar.get("version") or ""),
            "summary": str(sidecar.get("summary") or "随软件内置的离线安装包，无需网络或登录商店即可直接安装到选中设备。"),
            "format": ext,
            "split_count": split_cnt,
            "filename": p.name,
            "size_bytes": int(p.stat().st_size),
            "source": "内置离线包",
            "preset_id": str(sidecar.get("preset_id") or ""),
            "bundled": True,
            "created_at": float(p.stat().st_mtime),
        })
    return out


def list_repo_items() -> list[dict[str, Any]]:
    rd = repo_dir()
    bundled = list_bundled_items()
    with _MANIFEST_LOCK:
        items = _read_manifest_unlocked()
        cleaned: list[dict[str, Any]] = []
        changed = False
        for it in items:
            fname = str(it.get("filename") or "")
            fpath = rd / fname if fname else None
            if not fname or not fpath or not fpath.is_file():
                changed = True
                continue
            it["size_bytes"] = int(fpath.stat().st_size)
            cleaned.append(it)
        if changed:
            _write_manifest_unlocked(cleaned)
        user_items = sorted(cleaned, key=lambda x: float(x.get("created_at") or 0), reverse=True)
        return bundled + user_items


def get_repo_item(item_id: str) -> Optional[dict[str, Any]]:
    for it in list_repo_items():
        if str(it.get("id")) == str(item_id):
            return it
    return None


def _resolve_item_file(item: dict[str, Any]) -> Path:
    if item.get("bundled"):
        bd = bundled_apks_dir()
        if bd:
            return bd / str(item["filename"])
    return repo_dir() / str(item["filename"])


def delete_repo_item(item_id: str) -> bool:
    if str(item_id).startswith("bundled:"):
        return False
    rd = repo_dir()
    with _MANIFEST_LOCK:
        items = _read_manifest_unlocked()
        kept: list[dict[str, Any]] = []
        deleted = False
        for it in items:
            if str(it.get("id")) == str(item_id):
                deleted = True
                fname = str(it.get("filename") or "")
                if fname:
                    with contextlib.suppress(OSError):
                        (rd / fname).unlink()
            else:
                kept.append(it)
        if deleted:
            _write_manifest_unlocked(kept)
        return deleted


def _sanitize_filename(name: str, default_ext: str = ".apk") -> str:
    base = Path(str(name or "").strip()).name or f"app_{int(time.time())}{default_ext}"
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", base).strip(" .")
    ext = Path(base).suffix.lower()
    if ext not in _SUPPORTED_EXTS:
        base = f"{base}{default_ext}"
    return base


def _validate_zip_file(path: Path) -> None:
    if not path.is_file() or path.stat().st_size < 64:
        raise ValueError("文件不存在或体积过小，不是有效的 Android 安装包")
    with open(path, "rb") as f:
        head = f.read(4)
    if head[:2] != b"PK":
        raise ValueError("文件格式无效（非 ZIP/APK 二进制流，可能下载到了网页错误页）")
    if not zipfile.is_zipfile(path):
        raise ValueError("安装包归档已损坏，无法打开 ZIP 结构")


def inspect_package_file(path: Path) -> dict[str, Any]:
    """解析 .apk / .xapk / .apkm / .apks 基础元信息，不依赖外部 aapt."""
    _validate_zip_file(path)
    ext = path.suffix.lower().lstrip(".")
    info: dict[str, Any] = {
        "format": ext or "apk",
        "package": "",
        "version": "",
        "name": path.stem,
        "split_count": 1,
    }
    with zipfile.ZipFile(path, "r") as zf:
        names = zf.namelist()
        if ext == "apk" and "AndroidManifest.xml" in names:
            return info

        apk_members = [
            n for n in names
            if n.lower().endswith(".apk") and not n.startswith("__MACOSX/")
        ]
        info["split_count"] = max(1, len(apk_members))
        if ext in ("zip", "apks", "xapk", "apkm"):
            if "manifest.json" in names:
                with contextlib.suppress(Exception):
                    meta = json.loads(zf.read("manifest.json").decode("utf-8", "replace"))
                    info["package"] = str(meta.get("package_name") or "")
                    info["version"] = str(meta.get("version_name") or meta.get("version_code") or "")
                    if meta.get("name"):
                        info["name"] = str(meta["name"])
                    if ext == "zip":
                        info["format"] = "xapk"
            if "info.json" in names and not info["package"]:
                with contextlib.suppress(Exception):
                    meta = json.loads(zf.read("info.json").decode("utf-8", "replace"))
                    info["package"] = str(meta.get("pname") or meta.get("package") or "")
                    info["version"] = str(meta.get("release_version") or meta.get("vername") or "")
                    if meta.get("app_name"):
                        info["name"] = str(meta["app_name"])
                    if ext == "zip":
                        info["format"] = "apkm"
            if ext == "zip" and len(apk_members) > 1:
                info["format"] = "apks"
            elif ext == "zip" and len(apk_members) == 1:
                info["format"] = "apk"
    return info


def register_package_in_repo(
    src_path: Path,
    *,
    filename: Optional[str] = None,
    name: str = "",
    package: str = "",
    version: str = "",
    source: str = "upload",
    preset_id: str = "",
    move_src: bool = False,
) -> dict[str, Any]:
    """校验安装包并登记到 data/apk_repo/manifest.json."""
    meta = inspect_package_file(src_path)
    clean_name = _sanitize_filename(filename or src_path.name, default_ext=f".{meta['format']}")
    rd = repo_dir()
    dst_name = clean_name
    dst_path = rd / dst_name
    if dst_path.exists():
        stem = Path(clean_name).stem
        suf = Path(clean_name).suffix
        dst_name = f"{stem}_{int(time.time()) % 100000}{suf}"
        dst_path = rd / dst_name

    if move_src:
        shutil.move(str(src_path), str(dst_path))
    else:
        shutil.copy2(str(src_path), str(dst_path))

    item_id = uuid.uuid4().hex[:10]
    display_name = (name or "").strip() or meta.get("name") or Path(clean_name).stem
    item: dict[str, Any] = {
        "id": item_id,
        "name": display_name,
        "package": (package or meta.get("package") or "").strip(),
        "version": (version or meta.get("version") or "").strip(),
        "format": meta["format"],
        "split_count": int(meta.get("split_count") or 1),
        "filename": dst_name,
        "size_bytes": int(dst_path.stat().st_size),
        "source": source,
        "preset_id": preset_id,
        "created_at": time.time(),
    }
    with _MANIFEST_LOCK:
        items = _read_manifest_unlocked()
        if preset_id:
            # 更新预设缓存时替换旧的同 preset_id 记录，避免重复堆积
            kept: list[dict[str, Any]] = []
            for old in items:
                if str(old.get("preset_id") or "") == preset_id:
                    old_f = rd / str(old.get("filename") or "")
                    if old_f.is_file() and old_f != dst_path:
                        with contextlib.suppress(OSError):
                            old_f.unlink()
                else:
                    kept.append(old)
            items = kept
        items.append(item)
        _write_manifest_unlocked(items)
    return item


def _detect_member_abi(member_name: str) -> Optional[str]:
    low = member_name.lower()
    for abi, tokens in _ABI_TOKENS.items():
        if any(tok in low for tok in tokens):
            return abi
    return None


def select_split_apk_members(
    apk_members: list[str],
    device_abilist: Optional[list[str]] = None,
) -> list[str]:
    """从 .xapk / .apkm / .apks 解压的 APK 列表中按设备 ABI 筛选待安装列表."""
    if len(apk_members) <= 1:
        return list(apk_members)

    preferred_order = [a.strip().lower() for a in (device_abilist or []) if a.strip()]
    if not preferred_order:
        preferred_order = ["arm64-v8a", "armeabi-v7a", "x86_64", "x86"]

    abi_buckets: dict[str, list[str]] = {}
    neutral: list[str] = []
    for name in apk_members:
        abi = _detect_member_abi(name)
        if abi:
            abi_buckets.setdefault(abi, []).append(name)
        else:
            neutral.append(name)

    chosen_abi_files: list[str] = []
    if abi_buckets:
        for abi in preferred_order:
            if abi in abi_buckets:
                chosen_abi_files = abi_buckets[abi]
                break
        if not chosen_abi_files:
            # 没有任何优先匹配时，取第一个可用 ABI 分包以免重复冲突
            first_key = next(iter(abi_buckets))
            chosen_abi_files = abi_buckets[first_key]

    selected = neutral + chosen_abi_files
    # 确保 base.apk 排在第一位
    selected.sort(key=lambda n: (0 if Path(n).name.lower() == "base.apk" else 1, n.lower()))
    return selected


def diagnose_install_error(err_text: str) -> str:
    """将生硬的 ADB 安装异常转译为中文可操作排查提示."""
    raw = str(err_text or "").strip()
    up = raw.upper()
    if "INSTALL_FAILED_USER_RESTRICTED" in up or "USER_RESTRICTED" in up:
        return "手机拦截了 ADB 安装（常见于小米/红米/OPPO）：请在手机「开发者选项」中开启「USB 安装」或暂时关闭安装确认弹窗后重试。"
    if "INSTALL_FAILED_NO_MATCHING_ABIS" in up:
        return "安装包 CPU 架构与当前手机不匹配（如仅含 x86 包装到 ARM 手机）；请下载 arm64-v8a 或 Universal 全架构版本。"
    if "INSTALL_FAILED_VERSION_DOWNGRADE" in up:
        return "手机已安装更高版本应用，默认禁止降级覆盖；如需降级安装请先卸载原版本（或使用 -d 参数）。"
    if "INSTALL_FAILED_UPDATE_INCOMPATIBLE" in up:
        return "签名冲突：手机已有不同签名的同包名应用（如官方版与修改版冲突），请先卸载原有应用后再安装。"
    if "INSTALL_FAILED_INSUFFICIENT_STORAGE" in up:
        return "手机存储空间不足，无法完成安装，请先清理空间。"
    return raw


async def _get_device_abilist(serial: str) -> list[str]:
    try:
        rc, out = await adb.shell(serial, "getprop ro.product.cpu.abilist", timeout=8)
        if rc == 0 and out.strip():
            return [x.strip().lower() for x in out.strip().split(",") if x.strip()]
    except Exception:
        pass
    return []


async def install_package_file(
    serial: str,
    pkg_path: Path,
    extra_args: Optional[list[str]] = None,
) -> str:
    """安装本地 .apk 或 .xapk / .apkm / .apks / .zip 到指定设备."""
    _validate_zip_file(pkg_path)
    ext = pkg_path.suffix.lower()
    if ext == ".apk":
        try:
            return await adb.install(serial, str(pkg_path), extra_args=extra_args)
        except Exception as exc:
            raise adb.AdbError(diagnose_install_error(str(exc))) from exc

    abilist = await _get_device_abilist(serial)
    with tempfile.TemporaryDirectory(prefix="narci_apk_") as tmpdir:
        tmp_root = Path(tmpdir).resolve()
        extracted_rel: list[str] = []
        with zipfile.ZipFile(pkg_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                member = info.filename.replace("\\", "/")
                if member.startswith("__MACOSX/") or not member.lower().endswith(".apk"):
                    continue
                # 防 Zip-Slip 路径穿越
                parts = [p for p in member.split("/") if p not in ("", ".")]
                if not parts or any(p == ".." for p in parts):
                    continue
                rel = "/".join(parts)
                target = (tmp_root / rel).resolve()
                if tmp_root != target and tmp_root not in target.parents:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src_f, open(target, "wb") as dst_f:
                    shutil.copyfileobj(src_f, dst_f)
                extracted_rel.append(rel)

        selected_rel = select_split_apk_members(extracted_rel, abilist)
        if not selected_rel:
            raise ValueError(f"压缩包 {pkg_path.name} 内未找到任何 .apk 安装包")
        local_apks = [str(tmp_root / rel) for rel in selected_rel]
        try:
            out = await adb.install_multiple(serial, local_apks, extra_args=extra_args)
            return f"{out or 'Success'} (splits={len(local_apks)})"
        except Exception as exc:
            raise adb.AdbError(diagnose_install_error(str(exc))) from exc


def _http_get_json(url: str, timeout: float = 15.0) -> Any:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "narciFarm/0.10 (+https://github.com/narci2018/narciFarm)"},
    )
    with urllib.request.urlopen(req, timeout=timeout, context=_safe_ssl_context()) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def resolve_preset_download(preset_id: str) -> dict[str, str]:
    """动态解析预设免账号商店最新直链 URL 与版本."""
    pid = str(preset_id or "").strip().lower()
    if pid == "aurora_store":
        proj = _http_get_json("https://gitlab.com/api/v4/projects/AuroraOSS%2FAuroraStore")
        project_id = proj["id"]
        rels = _http_get_json("https://gitlab.com/api/v4/projects/AuroraOSS%2FAuroraStore/releases?per_page=1")
        if not rels:
            raise RuntimeError("Aurora Store GitLab 发布列表为空")
        rel = rels[0]
        tag = str(rel.get("tag_name") or "latest")
        desc = str(rel.get("description") or "")
        matches = re.findall(r"\((/uploads/[a-f0-9]+/(AuroraStore-[^)\s]+\.apk))\)", desc)
        # 优先标准版 AuroraStore-x.y.z.apk（排除 hw/preload 等特殊定制包）
        chosen = None
        for up_path, fname in matches:
            if "-hw-" not in fname and "-preload-" not in fname:
                chosen = (up_path, fname)
                break
        if not chosen and matches:
            chosen = matches[0]
        if not chosen:
            raise RuntimeError("未能在 Aurora Store 发布说明中找到 APK 下载附件")
        return {
            "name": "Aurora Store",
            "package": "com.aurora.store",
            "version": tag,
            "filename": chosen[1],
            "url": f"https://gitlab.com/-/project/{project_id}{chosen[0]}",
        }

    if pid == "neo_store":
        rel = _http_get_json("https://api.github.com/repos/NeoApplications/Neo-Store/releases/latest")
        tag = str(rel.get("tag_name") or "latest")
        for asset in rel.get("assets") or []:
            aname = str(asset.get("name") or "")
            if aname.lower().endswith(".apk") and asset.get("browser_download_url"):
                return {
                    "name": "Neo Store (F-Droid)",
                    "package": "com.machiav3lli.fdroid",
                    "version": tag,
                    "filename": aname,
                    "url": str(asset["browser_download_url"]),
                }
        raise RuntimeError("未能在 Neo Store 最新 Release 中找到 .apk 资产")

    if pid == "fdroid_official":
        rels = _http_get_json("https://gitlab.com/api/v4/projects/fdroid%2Ffdroidclient/releases?per_page=1")
        if not rels:
            raise RuntimeError("F-Droid GitLab 发布列表为空")
        rel = rels[0]
        tag = str(rel.get("tag_name") or "latest")
        for link in (rel.get("assets") or {}).get("links") or []:
            lname = str(link.get("name") or "")
            lurl = str(link.get("direct_asset_url") or link.get("url") or "")
            if lname.lower().endswith(".apk") and "debug" not in lname.lower() and lurl:
                return {
                    "name": "F-Droid 官方版",
                    "package": "org.fdroid.fdroid",
                    "version": tag,
                    "filename": lname,
                    "url": lurl,
                }
        # 备选：根据发布号走清华 TUNA F-Droid 镜像
        for link in (rel.get("assets") or {}).get("links") or []:
            lname = str(link.get("name") or "")
            if lname.lower().endswith(".apk.asc"):
                apk_name = lname[:-4]
                return {
                    "name": "F-Droid 官方版",
                    "package": "org.fdroid.fdroid",
                    "version": tag,
                    "filename": apk_name,
                    "url": f"https://mirrors.tuna.tsinghua.edu.cn/fdroid/repo/{apk_name}",
                }
        raise RuntimeError("未能在 F-Droid 发布中找到 APK 下载链接")

    if pid == "obtainium":
        rel = _http_get_json("https://api.github.com/repos/ImranR98/Obtainium/releases/latest")
        tag = str(rel.get("tag_name") or "latest")
        assets = rel.get("assets") or []
        for pref in ("arm64-v8a-fdroid-release.apk", "arm64-v8a-release.apk", ".apk"):
            for asset in assets:
                aname = str(asset.get("name") or "")
                if aname.lower().endswith(".apk") and pref in aname.lower() and asset.get("browser_download_url"):
                    return {
                        "name": "Obtainium",
                        "package": "dev.imranr.obtainium.fdroid",
                        "version": tag,
                        "filename": aname,
                        "url": str(asset["browser_download_url"]),
                    }
        raise RuntimeError("未能在 Obtainium Release 中找到 .apk 资产")

    raise ValueError(f"未知的预设应用 ID: {preset_id}")


def _download_file_sync(url: str, dest: Path, timeout: float = 120.0, max_bytes: int = 512 * 1024 * 1024) -> int:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("仅支持 http / https 直链下载")
    ua = "F-Droid" if "fdroid" in parsed.netloc.lower() or "/fdroid/" in parsed.path.lower() else "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
    req = urllib.request.Request(url, headers={"User-Agent": ua})
    total = 0
    with urllib.request.urlopen(req, timeout=timeout, context=_safe_ssl_context()) as resp:
        with open(dest, "wb") as f:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"文件超过限制大小 ({max_bytes // (1024 * 1024)} MB)")
                f.write(chunk)
    return total


async def download_url_to_repo(
    url: str,
    *,
    name: str = "",
    package: str = "",
    version: str = "",
    preset_id: str = "",
    filename_hint: str = "",
) -> dict[str, Any]:
    clean_url = str(url or "").strip()
    if not clean_url:
        raise ValueError("下载链接不能为空")
    parsed = urllib.parse.urlparse(clean_url)
    guessed_name = filename_hint or Path(urllib.parse.unquote(parsed.path)).name or f"download_{int(time.time())}.apk"
    guessed_name = _sanitize_filename(guessed_name)

    with tempfile.TemporaryDirectory(prefix="narci_dl_") as tmpdir:
        tmp_file = Path(tmpdir) / guessed_name
        await asyncio.to_thread(_download_file_sync, clean_url, tmp_file)
        item = await asyncio.to_thread(
            register_package_in_repo,
            tmp_file,
            filename=guessed_name,
            name=name,
            package=package,
            version=version,
            source=f"preset:{preset_id}" if preset_id else f"url:{parsed.netloc}",
            preset_id=preset_id,
            move_src=True,
        )
    bus.info(f"[软件库] 已拉取并缓存 {item['name']} ({item['filename']}, {item['size_bytes'] / 1048576:.1f} MB)")
    return item


async def download_preset_to_repo(preset_id: str) -> dict[str, Any]:
    resolved = await asyncio.to_thread(resolve_preset_download, preset_id)
    return await download_url_to_repo(
        resolved["url"],
        name=resolved.get("name", ""),
        package=resolved.get("package", ""),
        version=resolved.get("version", ""),
        preset_id=preset_id,
        filename_hint=resolved.get("filename", ""),
    )


async def pull_package_from_device(serial: str, package: str, name: str = "") -> dict[str, Any]:
    """从已安装目标应用的在线设备通过 pm path + adb pull 提取安装包到软件库."""
    pkg = str(package or "").strip()
    if not pkg:
        raise ValueError("包名不能为空")
    paths = await adb.get_package_paths(serial, pkg)
    if not paths:
        raise ValueError(f"设备 {serial} 未安装应用 {pkg}")

    with tempfile.TemporaryDirectory(prefix="narci_pull_") as tmpdir:
        tmp_root = Path(tmpdir)
        pulled_files: list[Path] = []
        for idx, remote_path in enumerate(paths):
            fname = Path(remote_path).name or (f"base_{idx}.apk" if idx else "base.apk")
            if fname in [p.name for p in pulled_files]:
                fname = f"{idx}_{fname}"
            local_p = tmp_root / fname
            await adb.pull(serial, remote_path, str(local_p))
            if local_p.is_file() and local_p.stat().st_size > 0:
                pulled_files.append(local_p)

        if not pulled_files:
            raise RuntimeError(f"从 {serial} 拉取 {pkg} 安装包失败")

        if len(pulled_files) == 1:
            src_pkg = pulled_files[0]
            out_filename = f"{pkg}.apk"
        else:
            bundle = tmp_root / f"{pkg}.apks"
            with zipfile.ZipFile(bundle, "w", compression=zipfile.ZIP_STORED) as zf:
                zf.writestr(
                    "info.json",
                    json.dumps({"pname": pkg, "app_name": name or pkg, "source_device": serial}, ensure_ascii=False),
                )
                for p in pulled_files:
                    zf.write(p, arcname=p.name)
            src_pkg = bundle
            out_filename = f"{pkg}.apks"

        item = await asyncio.to_thread(
            register_package_in_repo,
            src_pkg,
            filename=out_filename,
            name=name or pkg,
            package=pkg,
            source=f"device:{serial}",
            move_src=True,
        )
    bus.info(f"[软件库] 已从设备 {serial} 提取 {pkg} ({item['format']}, {item['split_count']} splits)")
    return item


async def batch_install_repo_item(
    item_id: str,
    serials: list[str],
    extra_args: Optional[list[str]] = None,
) -> dict[str, Any]:
    item = get_repo_item(item_id)
    if not item:
        raise ValueError(f"软件库中不存在条目: {item_id}")
    pkg_file = _resolve_item_file(item)
    if not pkg_file.is_file():
        raise ValueError(f"安装包文件已丢失: {item['filename']}")

    targets = [str(s).strip() for s in (serials or []) if str(s).strip()]
    if not targets:
        raise ValueError("请先勾选至少一台设备")

    sem = asyncio.Semaphore(4)

    async def _one(serial: str) -> dict[str, Any]:
        async with sem:
            try:
                out = await install_package_file(serial, pkg_file, extra_args=extra_args)
                return {"serial": serial, "ok": True, "out": out or "Success"}
            except Exception as exc:
                return {"serial": serial, "ok": False, "error": diagnose_install_error(str(exc))}

    results = await asyncio.gather(*(_one(s) for s in targets))
    ok_cnt = sum(1 for r in results if r["ok"])
    return {
        "ok": ok_cnt == len(targets),
        "item": item,
        "installed": ok_cnt,
        "total": len(targets),
        "results": results,
    }
