"""iOS 设备群控桥接模块（WebDriverAgent / DeviceKit-iOS / USB 隧道 & LAN 扫描）。

参考与整合开源方案架构:
- `shamanec/GADS` & `AppiumTestDistribution/appium-device-farm`: 跨平台 WDA 控制 + 独立 MJPEG 推流扇出
- `tomaserben/phone-farm` & `annayal-consumerxai/prod-FARM-IOS-Core`: WDA 会话自动守护与逻辑点坐标对齐
- `Derrors/iphone-control` & `phoneuse-official/phoneuse`: USB/Wi-Fi 发现与工具链探测（go-ios / pymobiledevice3 / tidevice / iproxy）
- `mobile-next/devicekit-ios`: JSON-RPC 2.0 (`/rpc` + `/mjpeg` + `/health`)
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import io
import json
import os
import plistlib
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
import zipfile
import xml.etree.ElementTree as ET
from collections import deque
from pathlib import Path
from typing import Any, Optional

import httpx
from PIL import Image

from . import db
from .config import BASE_DIR, DATA_DIR, WRITABLE_DIR
from .events import bus
from .ios_ddi import find_restore_dir, mount_personalized_ddi_sync, read_device_info_sync

PREFIX = "ios:"

QUALITY_PRESETS = {
    "high": {"fps": 30, "quality": 85, "scale": 100},
    "medium": {"fps": 30, "quality": 75, "scale": 100},
    "low": {"fps": 20, "quality": 50, "scale": 65},
}


class IosBridgeError(RuntimeError):
    """iOS 桥接通信或控制执行失败异常（由 adb 适配层转换为 AdbError）。"""


def is_ios(serial: str) -> bool:
    return str(serial or "").startswith(PREFIX)


def normalize_serial(raw_id: str) -> str:
    clean = str(raw_id or "").strip()
    if clean.startswith(PREFIX):
        return clean
    if not clean:
        clean = "device"
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", clean)
    return f"{PREFIX}{safe}"


def _format_apple_udid(udid: str) -> str:
    """将现代 24 位无连字符 UDID 归一化为 Apple/usbmuxd 标准 XXXXXXXX-XXXXXXXXXXXXXXXX 格式。"""
    clean = str(udid or "").strip()
    if re.fullmatch(r"[0-9A-Fa-f]{24}", clean):
        return f"{clean[:8]}-{clean[8:]}"
    return clean


def _format_go_ios_udid(udid: str) -> str:
    """将带连字符的 25 位现代 Apple UDID 转为 go-ios 要求的 24 位无连字符格式。"""
    clean = str(udid or "").strip()
    if re.fullmatch(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}", clean):
        return f"{clean[:8]}{clean[9:]}"
    return clean


async def _resolve_apple_udid(udid: str) -> str:
    """优先从 lockdownd / go-ios info 读取权威 UniqueDeviceID（含连字符），不可用时按格式推断。"""
    fallback = _format_apple_udid(udid)
    info, _ = await _read_usb_device_info(udid)
    if isinstance(info, dict) and info.get("UniqueDeviceID"):
        return str(info["UniqueDeviceID"]).strip()
    return fallback


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    """从阻塞 socket 精确读取 n 字节，遇到提前断开返回已读片段。"""
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def _usbmuxd_list_devices_sync(timeout: float = 2.5) -> list[dict[str, Any]]:
    """查询本机 Apple Mobile Device Service (usbmuxd) 返回当前连接设备及数字 DeviceID。"""
    env_addr = (os.environ.get("USBMUXD_SOCKET_ADDRESS") or "").strip()
    sock: Optional[socket.socket] = None
    try:
        if env_addr:
            if ":" in env_addr and not env_addr.startswith("/"):
                host, _, port_s = env_addr.rpartition(":")
                sock = socket.create_connection((host or "127.0.0.1", int(port_s)), timeout=timeout)
            elif hasattr(socket, "AF_UNIX"):
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(timeout)
                sock.connect(env_addr)
        elif sys.platform == "win32":
            sock = socket.create_connection(("127.0.0.1", 27015), timeout=timeout)
        elif hasattr(socket, "AF_UNIX"):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect("/var/run/usbmuxd")
        if sock is None:
            return []
        sock.settimeout(timeout)
        body = plistlib.dumps({
            "MessageType": "ListDevices",
            "ClientVersionString": "narciFarm",
            "ProgName": "narciFarm",
        })
        sock.sendall(struct.pack("<IIII", 16 + len(body), 1, 8, 1) + body)
        hdr = _recv_exact(sock, 16)
        if len(hdr) < 16:
            return []
        total_len, _ver, _msg, _tag = struct.unpack("<IIII", hdr)
        if total_len <= 16 or total_len > 4 * 1024 * 1024:
            return []
        payload = _recv_exact(sock, total_len - 16)
        if len(payload) < total_len - 16:
            return []
        parsed = plistlib.loads(payload)
        items = parsed.get("DeviceList", []) if isinstance(parsed, dict) else []
        return [x for x in items if isinstance(x, dict)]
    except Exception:
        return []
    finally:
        if sock is not None:
            with contextlib.suppress(Exception):
                sock.close()


async def _resolve_usbmuxd_device_id(udid: str) -> Optional[str]:
    """根据 UDID 从 usbmuxd 映射数字 DeviceID（优先 USB 连接），供 plumesign v2.7.x --udid 使用。"""
    target = re.sub(r"-", "", str(udid or "").strip()).lower()
    if not target:
        return None
    items = await asyncio.to_thread(_usbmuxd_list_devices_sync)
    usb_match: Optional[str] = None
    fallback_match: Optional[str] = None
    for item in items:
        props = item.get("Properties") if isinstance(item.get("Properties"), dict) else item
        serial = re.sub(r"-", "", str(props.get("SerialNumber") or item.get("SerialNumber") or "").strip()).lower()
        if serial != target:
            continue
        dev_id = props.get("DeviceID") if props.get("DeviceID") is not None else item.get("DeviceID")
        if dev_id is None:
            continue
        conn_type = str(props.get("ConnectionType") or "").strip().lower()
        if conn_type == "usb":
            usb_match = str(dev_id)
            break
        if fallback_match is None:
            fallback_match = str(dev_id)
    return usb_match or fallback_match


def _default_mjpeg_url(base_url: str, protocol: str) -> str:
    parsed = urllib.parse.urlsplit(base_url)
    host = parsed.hostname or "127.0.0.1"
    scheme = parsed.scheme or "http"
    if protocol == "devicekit":
        return f"{base_url.rstrip('/')}/mjpeg"
    return f"{scheme}://{host}:9100"


def _escape_xml(s: str) -> str:
    return (
        str(s or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
        .replace("\n", " ")
        .replace("\r", " ")
    )


def _wda_xml_to_narci(raw_xml: str) -> str:
    """将 WDA /source (XCUIElementType*) XML 转换为 narciFarm 统一 Android 风格层级 XML。"""
    text = (raw_xml or "").strip()
    if not text:
        return ""
    if "<hierarchy" in text and "<node" in text:
        return text
    try:
        src_root = ET.fromstring(text)
    except ET.ParseError:
        return ""

    out_lines = ["<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>", '<hierarchy rotation="0">']

    def _visit(el: ET.Element, idx: int) -> None:
        tag = el.tag.split("}")[-1]
        cls = el.get("type") or tag or "XCUIElement"
        label = el.get("label") or ""
        name = el.get("name") or ""
        val = el.get("value") or ""
        node_text = label or val or name
        enabled = str(el.get("enabled", "true")).lower() in ("1", "true", "yes")
        visible = str(el.get("visible", "true")).lower() in ("1", "true", "yes")
        accessible = str(el.get("accessible", "false")).lower() in ("1", "true", "yes")
        focused = str(el.get("focused", el.get("hasKeyboardFocus", "false"))).lower() in ("1", "true", "yes")
        clickable = (
            "Button" in cls
            or "Cell" in cls
            or "Link" in cls
            or "Switch" in cls
            or "Tab" in cls
            or "TextField" in cls
            or "SearchField" in cls
            or accessible
        )
        scrollable = "ScrollView" in cls or "Table" in cls or "CollectionView" in cls or "WebView" in cls

        try:
            x = int(round(float(el.get("x", 0))))
            y = int(round(float(el.get("y", 0))))
            w = int(round(float(el.get("width", 0))))
            h = int(round(float(el.get("height", 0))))
        except (TypeError, ValueError):
            x = y = w = h = 0
        bounds = f"[{x},{y}][{x + max(0, w)},{y + max(0, h)}]"

        attrs = (
            f'index="{idx}" text="{_escape_xml(node_text)}" '
            f'resource-id="{_escape_xml(name)}" class="{_escape_xml(cls)}" '
            f'package="ios" content-desc="{_escape_xml(label or name)}" '
            f'clickable="{str(clickable).lower()}" enabled="{str(enabled and visible).lower()}" '
            f'checked="false" selected="false" focused="{str(focused).lower()}" '
            f'focusable="{str(clickable or focused).lower()}" scrollable="{str(scrollable).lower()}" '
            f'long-clickable="false" password="{str("Secure" in cls).lower()}" bounds="{bounds}"'
        )
        children = list(el)
        if not children:
            out_lines.append(f"  <node {attrs} />")
        else:
            out_lines.append(f"  <node {attrs}>")
            for ci, child in enumerate(children):
                _visit(child, ci)
            out_lines.append("  </node>")

    _visit(src_root, 0)
    out_lines.append("</hierarchy>")
    return "\n".join(out_lines)


def _devicekit_node_to_xml(node: Any) -> str:
    """将 DeviceKit-iOS device.ui.hierarchy JSON 树转换为标准 XML。"""
    if isinstance(node, str):
        return _wda_xml_to_narci(node)
    if not isinstance(node, dict):
        return ""
    out_lines = ["<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>", '<hierarchy rotation="0">']

    def _visit(d: dict, idx: int) -> None:
        cls = str(d.get("type") or d.get("role") or d.get("class") or "XCUIElement")
        label = str(d.get("label") or d.get("title") or "")
        ident = str(d.get("identifier") or d.get("name") or "")
        val = str(d.get("value") or "")
        node_text = label or val or ident
        enabled = bool(d.get("enabled", True))
        frame = d.get("frame") if isinstance(d.get("frame"), dict) else d
        try:
            x = int(round(float(frame.get("x", 0))))
            y = int(round(float(frame.get("y", 0))))
            w = int(round(float(frame.get("width", 0))))
            h = int(round(float(frame.get("height", 0))))
        except (TypeError, ValueError):
            x = y = w = h = 0
        bounds = f"[{x},{y}][{x + max(0, w)},{y + max(0, h)}]"
        clickable = bool(d.get("clickable", "Button" in cls or "Field" in cls or "Cell" in cls or "Link" in cls))
        scrollable = bool(d.get("scrollable", "Scroll" in cls or "Table" in cls or "Collection" in cls))
        attrs = (
            f'index="{idx}" text="{_escape_xml(node_text)}" '
            f'resource-id="{_escape_xml(ident)}" class="{_escape_xml(cls)}" '
            f'package="ios" content-desc="{_escape_xml(label or ident)}" '
            f'clickable="{str(clickable).lower()}" enabled="{str(enabled).lower()}" '
            f'checked="false" selected="false" focused="{str(bool(d.get("focused", False))).lower()}" '
            f'focusable="{str(clickable).lower()}" scrollable="{str(scrollable).lower()}" '
            f'long-clickable="false" password="{str("Secure" in cls).lower()}" bounds="{bounds}"'
        )
        children = d.get("children") or []
        if not children:
            out_lines.append(f"  <node {attrs} />")
        else:
            out_lines.append(f"  <node {attrs}>")
            for ci, ch in enumerate(children):
                if isinstance(ch, dict):
                    _visit(ch, ci)
            out_lines.append("  </node>")

    _visit(node, 0)
    out_lines.append("</hierarchy>")
    return "\n".join(out_lines)


def _encode_png_to_jpeg(png_bytes: bytes, quality: int = 50, scale: int = 75) -> bytes:
    with Image.open(io.BytesIO(png_bytes)) as img:
        rgb = img.convert("RGB")
        if 10 < scale < 100:
            nw = max(160, int(rgb.width * scale / 100))
            nh = max(160, int(rgb.height * scale / 100))
            rgb = rgb.resize((nw, nh), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=max(15, min(95, quality)))
        return buf.getvalue()


def _jpeg_to_png(jpeg_bytes: bytes) -> bytes:
    with Image.open(io.BytesIO(jpeg_bytes)) as img:
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="PNG")
        return buf.getvalue()


def _find_tool_binary(names: tuple[str, ...]) -> Optional[str]:
    search_dirs = [
        WRITABLE_DIR / "tools" / "ios",
        BASE_DIR / "tools" / "ios",
        BASE_DIR / "build_stage" / "ios",
    ]
    for d in search_dirs:
        if d.is_dir():
            for name in names:
                cand = d / name
                if cand.exists():
                    return str(cand)
    for name in names:
        hit = shutil.which(name)
        if hit:
            return hit
    return None


def _python_module_exists(mod: str) -> bool:
    import importlib.util
    return importlib.util.find_spec(mod) is not None


async def install_go_ios() -> dict[str, Any]:
    """一键下载官方 go-ios 到 WRITABLE_DIR/tools/ios（免用户手动配置环境变量）。"""
    if sys.platform == "win32":
        asset_name, bin_name = "go-ios-win.zip", "ios.exe"
    elif sys.platform == "darwin":
        asset_name, bin_name = "go-ios-mac.zip", "ios"
    else:
        asset_name, bin_name = "go-ios-linux.zip", "ios"

    target_dir = WRITABLE_DIR / "tools" / "ios"
    target_dir.mkdir(parents=True, exist_ok=True)
    target_bin = target_dir / bin_name

    dl_url = f"https://github.com/danielpaulus/go-ios/releases/download/v1.3.2/{asset_name}"
    version = "v1.3.2"
    async with httpx.AsyncClient(follow_redirects=True, timeout=60.0) as client:
        with contextlib.suppress(Exception):
            rel = await client.get(
                "https://api.github.com/repos/danielpaulus/go-ios/releases/latest",
                headers={"User-Agent": "narciFarm"},
                timeout=8.0,
            )
            if rel.status_code == 200:
                rdata = rel.json()
                version = str(rdata.get("tag_name") or version)
                for a in rdata.get("assets") or []:
                    if a.get("name") == asset_name and a.get("browser_download_url"):
                        dl_url = str(a["browser_download_url"])
                        break

        resp = await client.get(dl_url, headers={"User-Agent": "narciFarm"})
        if resp.status_code >= 400:
            raise IosBridgeError(f"下载 go-ios 失败 (HTTP {resp.status_code}): {dl_url}")
        zip_bytes = resp.content

    extracted = False
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for member in zf.infolist():
            fname = Path(member.filename).name
            if not member.is_dir() and fname == bin_name:
                target_bin.write_bytes(zf.read(member.filename))
                extracted = True
                break
    if not extracted:
        raise IosBridgeError(f"下载压缩包中未找到 {bin_name}")
    if sys.platform != "win32":
        target_bin.chmod(target_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    bus.info(f"go-ios ({version}) 已安装到 {target_bin}")
    return {"ok": True, "path": str(target_bin), "version": version}


def _find_ios_asset(filename: str) -> Optional[str]:
    for d in (
        WRITABLE_DIR / "tools" / "ios",
        BASE_DIR / "tools" / "ios",
        BASE_DIR / "build_stage" / "ios",
        WRITABLE_DIR,
    ):
        cand = d / filename
        if cand.is_file():
            return str(cand)
    return None


def _is_dsym_entry(arcname: str) -> bool:
    return any(part.lower().endswith(".dsym") for part in arcname.split("/")[:-1])


def _write_zip_entry(dst: zipfile.ZipFile, arcname: str, data: bytes, src_info: zipfile.ZipInfo) -> None:
    zi = zipfile.ZipInfo(arcname, date_time=src_info.date_time)
    zi.compress_type = zipfile.ZIP_DEFLATED
    zi.external_attr = src_info.external_attr
    dst.writestr(zi, data)


def _find_xctest_prefixes(ipa_path: str) -> list[str]:
    """查找 IPA 内 PlugIns/*.xctest/ 路径前缀（过滤 .dSYM）。"""
    prefixes: set[str] = set()
    try:
        with zipfile.ZipFile(ipa_path, "r") as zf:
            for name in zf.namelist():
                m = re.match(r"^(Payload/[^/]+\.app/PlugIns/([^/]+\.xctest)/)", name)
                if m and not _is_dsym_entry(name):
                    prefixes.add(m.group(1))
    except (OSError, zipfile.BadZipFile):
        return []
    return sorted(prefixes)


def _xctest_to_framework_prefix(prefix: str) -> str:
    return f"{prefix[:-len('.xctest/')]}.framework/"


def _xctest_hoist_target(arcname: str, prefix: str) -> str:
    """将 .xctest/Frameworks/... 提升到外层 .app/Frameworks/...，避免二签重签嵌套库破坏 CodeResources。"""
    app_prefix = prefix.split("PlugIns/", 1)[0]
    fw_sub = f"{prefix}Frameworks/"
    if arcname.startswith(fw_sub):
        return f"{app_prefix}Frameworks/{arcname[len(fw_sub):]}"
    if arcname.startswith(prefix):
        return f"{_xctest_to_framework_prefix(prefix)}{arcname[len(prefix):]}"
    return arcname


def _build_xctest_pass1_ipa(src_ipa: str, dst_ipa: Path, xctest_prefixes: list[str]) -> None:
    """第 1 阶段 IPA：剥离 .dSYM、提升嵌套 Frameworks，并将 .xctest 重命名为 .framework 以触发 plumesign 签名。"""
    dst_ipa.parent.mkdir(parents=True, exist_ok=True)
    written: set[str] = set()
    with zipfile.ZipFile(src_ipa, "r") as src, zipfile.ZipFile(dst_ipa, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            if info.is_dir():
                continue
            name = info.filename.lstrip("/")
            if _is_dsym_entry(name):
                continue
            out_name = name
            for px in xctest_prefixes:
                if name.startswith(px):
                    out_name = _xctest_hoist_target(name, px)
                    break
            if out_name in written:
                continue
            written.add(out_name)
            _write_zip_entry(dst, out_name, src.read(info.filename), info)


def _build_xctest_pass2_ipa(orig_ipa: str, pass1_signed_ipa: str, dst_ipa: Path, xctest_prefixes: list[str]) -> None:
    """第 2 阶段 IPA：保留原始外层 Info.plist、注入第 1 阶段已签名的 .xctest（还原后缀）与提升的 Frameworks。"""
    dst_ipa.parent.mkdir(parents=True, exist_ok=True)
    written: set[str] = set()
    fw_map = {_xctest_to_framework_prefix(px): px for px in xctest_prefixes}
    with (
        zipfile.ZipFile(orig_ipa, "r") as orig,
        zipfile.ZipFile(pass1_signed_ipa, "r") as signed,
        zipfile.ZipFile(dst_ipa, "w", zipfile.ZIP_DEFLATED) as dst,
    ):
        # 1) 写入第 1 阶段已签名的 .framework 内容，还原回 PlugIns/*.xctest/
        for info in signed.infolist():
            if info.is_dir():
                continue
            name = info.filename.lstrip("/")
            if _is_dsym_entry(name):
                continue
            for fw_px, xct_px in fw_map.items():
                if name.startswith(fw_px):
                    out_name = f"{xct_px}{name[len(fw_px):]}"
                    if out_name not in written:
                        written.add(out_name)
                        _write_zip_entry(dst, out_name, signed.read(info.filename), info)
                    break

        # 2) 写入原始 IPA 中的外层 .app 资源、Info.plist 以及从 .xctest/Frameworks 提升上来的库
        for info in orig.infolist():
            if info.is_dir():
                continue
            name = info.filename.lstrip("/")
            if _is_dsym_entry(name):
                continue
            out_name = name
            skip = False
            for px in xctest_prefixes:
                if name.startswith(px):
                    fw_sub = f"{px}Frameworks/"
                    if name.startswith(fw_sub):
                        app_prefix = px.split("PlugIns/", 1)[0]
                        out_name = f"{app_prefix}Frameworks/{name[len(fw_sub):]}"
                    else:
                        skip = True
                    break
            if skip or out_name in written:
                continue
            written.add(out_name)
            _write_zip_entry(dst, out_name, orig.read(info.filename), info)


def _repackage_wda_zip_to_ipa(zip_bytes: bytes, dest_ipa: Path) -> int:
    """将 Appium 官方 WebDriverAgentRunner-Runner.zip 封装为标准 Payload/.../*.ipa（过滤 .dSYM 调试符号）。"""
    dest_ipa.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as src, zipfile.ZipFile(dest_ipa, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            if info.is_dir():
                continue
            name = info.filename.lstrip("/")
            arcname = name if name.startswith("Payload/") else f"Payload/{name}"
            if _is_dsym_entry(arcname):
                continue
            _write_zip_entry(dst, arcname, src.read(info.filename), info)
            count += 1
    if count == 0:
        raise IosBridgeError("WebDriverAgentRunner 压缩包内无有效文件")
    return count


async def download_wda_ipa() -> dict[str, Any]:
    """下载 Appium 官方 WebDriverAgentRunner 并自动生成标准 .ipa。"""
    target_ipa = WRITABLE_DIR / "tools" / "ios" / "WebDriverAgentRunner.ipa"
    dl_url = "https://github.com/appium/WebDriverAgent/releases/download/v16.15.3/WebDriverAgentRunner-Runner.zip"
    version = "v16.15.3"
    async with httpx.AsyncClient(follow_redirects=True, timeout=90.0) as client:
        with contextlib.suppress(Exception):
            rel = await client.get(
                "https://api.github.com/repos/appium/WebDriverAgent/releases/latest",
                headers={"User-Agent": "narciFarm"},
                timeout=8.0,
            )
            if rel.status_code == 200:
                rdata = rel.json()
                version = str(rdata.get("tag_name") or version)
                for a in rdata.get("assets") or []:
                    if a.get("name") == "WebDriverAgentRunner-Runner.zip" and a.get("browser_download_url"):
                        dl_url = str(a["browser_download_url"])
                        break
        resp = await client.get(dl_url, headers={"User-Agent": "narciFarm"})
        if resp.status_code >= 400:
            raise IosBridgeError(f"下载 WebDriverAgent 失败 (HTTP {resp.status_code}): {dl_url}")
        entries = _repackage_wda_zip_to_ipa(resp.content, target_ipa)
    bus.info(f"WebDriverAgentRunner.ipa ({version}, {entries} 文件) 已准备就绪: {target_ipa}")
    return {"ok": True, "path": str(target_ipa), "version": version, "size": target_ipa.stat().st_size}


async def install_plumesign() -> dict[str, Any]:
    """一键下载开源免费签名工具 plumesign（来自 claration/Impactor）。"""
    if sys.platform == "win32":
        asset_name, bin_name = "plumesign-windows-x86_64.exe", "plumesign.exe"
    else:
        asset_name, bin_name = "plumesign-linux-x86_64", "plumesign"
    target_bin = WRITABLE_DIR / "tools" / "ios" / bin_name
    target_bin.parent.mkdir(parents=True, exist_ok=True)
    dl_url = f"https://github.com/claration/impactor/releases/download/v2.7.3/{asset_name}"
    version = "v2.7.3"
    async with httpx.AsyncClient(follow_redirects=True, timeout=90.0) as client:
        with contextlib.suppress(Exception):
            rel = await client.get(
                "https://api.github.com/repos/claration/Impactor/releases/latest",
                headers={"User-Agent": "narciFarm"},
                timeout=8.0,
            )
            if rel.status_code == 200:
                rdata = rel.json()
                version = str(rdata.get("tag_name") or version)
                for a in rdata.get("assets") or []:
                    if a.get("name") == asset_name and a.get("browser_download_url"):
                        dl_url = str(a["browser_download_url"])
                        break
        resp = await client.get(dl_url, headers={"User-Agent": "narciFarm"})
        if resp.status_code >= 400:
            raise IosBridgeError(f"下载 plumesign 失败 (HTTP {resp.status_code}): {dl_url}")
        target_bin.write_bytes(resp.content)
    if sys.platform != "win32":
        target_bin.chmod(target_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    bus.info(f"plumesign ({version}) 已安装到 {target_bin}")
    return {"ok": True, "path": str(target_bin), "version": version}


def _is_tunnel_port_open() -> bool:
    for port in (60105, 28100):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.15)
            try:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    return True
            except OSError:
                continue
    return False


def detect_toolchains() -> dict[str, Any]:
    """探测本机可用的 iOS USB 通信、免费签名、WDA IPA 与隧道工具状态。"""
    go_ios = _find_tool_binary(("ios.exe", "ios"))
    plumesign = _find_tool_binary(("plumesign.exe", "plumesign"))
    wda_ipa = _find_ios_asset("WebDriverAgentRunner.ipa")
    idevice_id = _find_tool_binary(("idevice_id.exe", "idevice_id"))
    ideviceinfo = _find_tool_binary(("ideviceinfo.exe", "ideviceinfo"))
    iproxy = _find_tool_binary(("iproxy.exe", "iproxy"))
    pymobiledevice3 = _python_module_exists("pymobiledevice3") or bool(_find_tool_binary(("pymobiledevice3.exe", "pymobiledevice3")))
    tidevice = _python_module_exists("tidevice") or bool(_find_tool_binary(("tidevice.exe", "tidevice")))
    tunnel_proc_alive = ios_hub._tunnel_proc is not None and ios_hub._tunnel_proc.poll() is None
    return {
        "go_ios": go_ios,
        "plumesign": plumesign,
        "wda_ipa": wda_ipa,
        "tunnel_running": tunnel_proc_alive or _is_tunnel_port_open(),
        "pymobiledevice3": pymobiledevice3,
        "tidevice": tidevice,
        "libimobiledevice": bool(idevice_id and iproxy),
        "idevice_id": idevice_id,
        "ideviceinfo": ideviceinfo,
        "iproxy": iproxy,
    }


def _find_free_port(start: int, used: set[int]) -> int:
    port = start
    while port < 65000:
        if port not in used:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                try:
                    s.bind(("127.0.0.1", port))
                    return port
                except OSError:
                    pass
        port += 1
    raise IosBridgeError(f"无法分配空闲本地转发端口 (起始 {start})")


def _parse_json_lines(text: str) -> Any:
    """从可能混有日志行的 stdout 文本中提取最后一个合法 JSON 对象或数组。"""
    raw = (text or "").strip()
    if not raw:
        return None
    with contextlib.suppress(json.JSONDecodeError):
        return json.loads(raw)
    for line in reversed(raw.splitlines()):
        s = line.strip()
        if s.startswith("{") or s.startswith("["):
            with contextlib.suppress(json.JSONDecodeError):
                return json.loads(s)
    return None


async def _run_cli(cmd: list[str], timeout: float = 8.0) -> tuple[int, str, str]:
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc: Any = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **kwargs,
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return proc.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
    except asyncio.TimeoutError:
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(Exception):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=1.5)
        return -1, "", f"命令超时 ({timeout:.0f}s)"
    except Exception as e:
        return -1, "", str(e)


async def _read_usb_device_info(udid: str) -> tuple[Optional[dict[str, Any]], str]:
    """优先直连 usbmuxd + lockdownd GetValue 读取设备信息 (~100ms)，失败再回退 go-ios info。"""
    lock_err = ""
    mux_id = await _resolve_usbmuxd_device_id(udid)
    if mux_id:
        try:
            info = await asyncio.to_thread(read_device_info_sync, udid, int(mux_id), 6.0)
            if isinstance(info, dict) and info:
                return info, ""
        except Exception as e:
            lock_err = str(e)

    go_ios = _find_tool_binary(("ios.exe", "ios"))
    if go_ios:
        go_udid = _format_go_ios_udid(udid)
        irc, iout, ierr = await _run_cli([go_ios, "info", f"--udid={go_udid}"], timeout=12.0)
        parsed = _parse_json_lines(iout) if irc == 0 else None
        if isinstance(parsed, dict):
            return parsed, ""
        go_err = (ierr or iout or f"rc={irc}").strip()
        return None, f"{lock_err}; {go_err}".strip("; ") if lock_err else go_err

    return None, lock_err or "未检测到可用 iOS 工具链"


def _is_unpaired_hint(err_hint: str) -> bool:
    low = str(err_hint or "").lower()
    return any(
        k in low
        for k in (
            "invalidhostid",
            "passwordprotected",
            "userdeniedpairing",
            "pairingdialogresponsepending",
            "untrusted",
            "not paired",
            "配对记录",
            "信任配对",
            "pair",
        )
    )


def _raise_usb_info_error(err_hint: str) -> None:
    if not err_hint or _is_unpaired_hint(err_hint):
        raise IosBridgeError("该 iPhone 尚未信任配对，请先解锁手机点「触发信任配对」并在手机屏幕点「信任」")
    raise IosBridgeError(f"读取 iPhone 设备信息失败: {err_hint[:240]}")


async def discover_usb_devices() -> list[dict[str, Any]]:
    """通过可用工具链探测通过 USB 连接的物理 iOS 设备（即使未信任配对也会保留）。"""
    tc = detect_toolchains()
    devices: dict[str, dict[str, Any]] = {}

    seen_hex: set[str] = set()
    udids: list[str] = []

    def _add_udid(raw_u: str) -> None:
        u = _format_go_ios_udid(raw_u)
        hx = re.sub(r"-", "", u).lower()
        if u and hx and hx not in seen_hex:
            seen_hex.add(hx)
            udids.append(u)

    # 优先从本机 usbmuxd 秒级读取已连接的物理 USB 设备
    mux_items = await asyncio.to_thread(_usbmuxd_list_devices_sync, 2.0)
    for item in mux_items:
        props = item.get("Properties") if isinstance(item.get("Properties"), dict) else item
        conn_type = str(props.get("ConnectionType") or "").strip().lower()
        serial = str(props.get("SerialNumber") or item.get("SerialNumber") or "").strip()
        if serial and (not conn_type or conn_type == "usb"):
            _add_udid(serial)

    if tc["go_ios"]:
        rc, out, _ = await _run_cli([tc["go_ios"], "list"], timeout=10.0)
        parsed = _parse_json_lines(out) if rc == 0 else None
        raw_list = parsed.get("deviceList", parsed) if isinstance(parsed, dict) else parsed
        if isinstance(raw_list, list):
            for item in raw_list:
                if isinstance(item, str) and item.strip():
                    _add_udid(item.strip())
                elif isinstance(item, dict):
                    u = str(item.get("Udid") or item.get("udid") or "").strip()
                    if u:
                        _add_udid(u)
        elif rc == 0 and out.strip():
            for line in out.splitlines():
                u = line.strip()
                if u and re.match(r"^[0-9A-Fa-f-]{16,45}$", u):
                    _add_udid(u)

    for udid in udids:
        info, err_hint = await _read_usb_device_info(udid)
        if isinstance(info, dict):
            devices[udid] = {
                "udid": udid,
                "name": str(info.get("DeviceName") or info.get("ProductType") or "iPhone"),
                "model": str(info.get("ProductType") or "iPhone"),
                "ios_version": str(info.get("ProductVersion") or ""),
                "paired": True,
                "source": "go-ios" if tc["go_ios"] else "usbmuxd",
            }
        else:
            devices[udid] = {
                "udid": udid,
                "name": "待信任配对 iPhone" if _is_unpaired_hint(err_hint) or not err_hint else "USB iPhone（读取超时/繁忙）",
                "model": "iPhone",
                "ios_version": "",
                "paired": False,
                "pair_error": err_hint[:200],
                "source": "go-ios" if tc["go_ios"] else "usbmuxd",
            }

    if not devices and tc["tidevice"]:
        cmd = [sys.executable, "-m", "tidevice", "list", "--json"] if _python_module_exists("tidevice") else ["tidevice", "list", "--json"]
        rc, out, _ = await _run_cli(cmd)
        if rc == 0 and out.strip():
            with contextlib.suppress(json.JSONDecodeError):
                items = json.loads(out)
                if isinstance(items, list):
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        udid = str(item.get("udid") or "").strip()
                        if udid:
                            devices[udid] = {
                                "udid": udid,
                                "name": str(item.get("name") or item.get("market_name") or "iPhone"),
                                "model": str(item.get("market_name") or item.get("product_type") or "iPhone"),
                                "ios_version": str(item.get("product_version") or ""),
                                "paired": True,
                                "source": "tidevice",
                            }

    if not devices and tc["pymobiledevice3"]:
        cmd = [sys.executable, "-m", "pymobiledevice3", "usbmux", "list"] if _python_module_exists("pymobiledevice3") else ["pymobiledevice3", "usbmux", "list"]
        rc, out, _ = await _run_cli(cmd)
        if rc == 0 and out.strip():
            with contextlib.suppress(json.JSONDecodeError):
                items = json.loads(out)
                if isinstance(items, list):
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        udid = str(item.get("Identifier") or item.get("UniqueDeviceID") or "").strip()
                        if udid:
                            devices[udid] = {
                                "udid": udid,
                                "name": str(item.get("DeviceName") or "iPhone"),
                                "model": str(item.get("ProductType") or "iPhone"),
                                "ios_version": str(item.get("ProductVersion") or ""),
                                "paired": True,
                                "source": "pymobiledevice3",
                            }

    if not devices and tc["idevice_id"]:
        rc, out, _ = await _run_cli([tc["idevice_id"], "-l"])
        if rc == 0:
            for line in out.splitlines():
                udid = line.strip()
                if not udid:
                    continue
                devices[udid] = {
                    "udid": udid,
                    "name": "iPhone",
                    "model": "iPhone",
                    "ios_version": "",
                    "paired": True,
                    "source": "libimobiledevice",
                }

    return list(devices.values())


async def pair_usb_device(udid: str) -> dict[str, Any]:
    """向 USB 连接的 iPhone 触发“信任此电脑”配对弹窗并校验配对结果。"""
    tc = detect_toolchains()
    go_udid = _format_go_ios_udid(udid)
    apple_udid = _format_apple_udid(udid)
    if tc["go_ios"]:
        cmd = [tc["go_ios"], "pair", f"--udid={go_udid}"]
    elif tc["tidevice"]:
        base = [sys.executable, "-m", "tidevice"] if _python_module_exists("tidevice") else ["tidevice"]
        cmd = base + ["-u", apple_udid, "pair"]
    elif tc["pymobiledevice3"]:
        base = [sys.executable, "-m", "pymobiledevice3"] if _python_module_exists("pymobiledevice3") else ["pymobiledevice3"]
        cmd = base + ["lockdown", "pair", "--udid", apple_udid]
    elif tc["idevice_id"]:
        idevicepair = _find_tool_binary(("idevicepair.exe", "idevicepair"))
        if not idevicepair:
            raise IosBridgeError("未找到配对命令工具 (go-ios / tidevice / pymobiledevice3 / idevicepair)")
        cmd = [idevicepair, "-u", apple_udid, "pair"]
    else:
        raise IosBridgeError("未检测到可用 iOS 工具链")

    rc, out, err = await _run_cli(cmd, timeout=20.0)
    combined = f"{out}\n{err}".strip()
    if rc == 0:
        bus.info(f"iOS USB 信任配对成功: {udid}")
        return {"ok": True, "udid": udid, "message": "信任配对成功，设备信息已可读取"}

    low = combined.lower()
    if "passwordprotected" in low or "passcode" in low:
        msg = "手机处于锁屏/密码保护状态：请先解锁 iPhone，再点一次「触发信任配对」并在手机屏幕点「信任」"
    elif "pairingdialogresponsepending" in low or "userdeniedpairing" in low or "invalidhostid" in low:
        msg = "请在已解锁的 iPhone 屏幕上点击「信任此电脑」并输入锁屏密码后，再点击一次「触发信任配对」或刷新"
    else:
        msg = f"配对未完成 ({rc}): {combined[:220]}"
    return {"ok": False, "udid": udid, "message": msg}


def _is_wda_unsupported_error(err: Exception) -> bool:
    """仅当 WDA 明确不支持 /actions 接口时返回 True；超时或传输断连不触发二次阻塞回退。"""
    msg = str(err).lower()
    if any(k in msg for k in ("readtimeout", "connecttimeout", "pooltimeout", "readerror", "connecterror", "remoteprotocolerror", "已断开", "进程已退出")):
        return False
    return any(k in msg for k in (" 400 ", " 404 ", " 405 ", " 501 ", "unknown command", "unimplemented", "unsupported"))


class IosSession:
    """单台在线 iOS 设备的会话封装（支持 WDA 与 DeviceKit-iOS 双协议 + MJPEG 扇出）。"""

    def __init__(
        self,
        serial: str,
        base_url: str,
        *,
        protocol: str = "wda",
        mjpeg_url: str = "",
        udid: str = "",
        model: str = "iPhone",
        ios_version: str = "",
        width: int = 390,
        height: int = 844,
        scale: int = 3,
        bundle_id: str = "",
    ) -> None:
        self.serial = normalize_serial(serial)
        self.base_url = base_url.rstrip("/")
        self.protocol = protocol  # "wda" | "devicekit"
        self.mjpeg_url = (mjpeg_url or _default_mjpeg_url(self.base_url, self.protocol)).rstrip("/")
        self.udid = udid
        self.model = model or "iPhone"
        self.ios_version = ios_version
        self.width = int(width or 390)
        self.height = int(height or 844)
        self.scale = int(scale or 3)
        self.bundle_id = bundle_id

        self.connected_at = time.time()
        self.last_seen = self.connected_at
        self.session_id: Optional[str] = None
        self._session_lock = asyncio.Lock()
        self._cmd_lock = asyncio.Lock()
        self._snap_lock = asyncio.Lock()
        self._rpc_id = 0

        self._client = httpx.AsyncClient(base_url=self.base_url, timeout=15.0, trust_env=False)
        self._subscribers: set[asyncio.Queue] = set()
        self._stream_task: Optional[asyncio.Task] = None
        self._stream_quality = "medium"
        self._frame_times: deque[float] = deque(maxlen=120)
        self._last_jpeg_bytes: Optional[bytes] = None
        self._last_jpeg_at: float = 0.0
        self._last_snap_bytes: Optional[bytes] = None
        self._last_snap_at: float = 0.0
        self._managed_procs: list[subprocess.Popen] = []
        self._allocated_ports: set[int] = set()
        self._temp_log_paths: list[str] = []
        self._wda_proc: Optional[subprocess.Popen] = None
        self._wda_actions_unsupported: bool = False
        self.closed = False

    def meta_record(self) -> dict[str, Any]:
        return {
            "serial": self.serial,
            "base_url": self.base_url,
            "protocol": self.protocol,
            "mjpeg_url": self.mjpeg_url,
            "udid": self.udid,
            "model": self.model,
            "ios_version": self.ios_version,
            "width": self.width,
            "height": self.height,
            "scale": self.scale,
        }

    def to_dict(self) -> dict[str, Any]:
        d = self.meta_record()
        d.update({
            "connected_at": self.connected_at,
            "last_seen": self.last_seen,
            "session_id": self.session_id,
            "streaming": self._stream_task is not None and not self._stream_task.done(),
        })
        return d

    def fps(self) -> float:
        now = time.time()
        recent = [t for t in self._frame_times if now - t <= 2.0]
        return len(recent) / 2.0

    # ---------- 底层 HTTP / WDA / DeviceKit RPC ----------

    async def _reset_http_client(self) -> None:
        old = self._client
        if isinstance(getattr(old, "_transport", None), httpx.MockTransport):
            return
        self._client = httpx.AsyncClient(base_url=self.base_url, timeout=15.0, trust_env=False)
        with contextlib.suppress(Exception):
            await old.aclose()

    async def _http(self, method: str, path: str, json_body: Optional[dict] = None,
                    timeout: float = 15.0) -> dict[str, Any]:
        if self.closed:
            raise IosBridgeError(f"[{self.serial}] iOS 会话已断开")
        if self._wda_proc is not None and self._wda_proc.poll() is not None:
            raise IosBridgeError(
                f"[{self.serial}] WDA 运行进程已退出(code={self._wda_proc.returncode})，请在「iOS 群控接入」重新接入"
            )
        try:
            resp = await self._client.request(method, path, json=json_body, timeout=timeout)
        except httpx.HTTPError as e:
            detail = str(e).strip() or type(e).__name__
            if isinstance(e, httpx.TransportError):
                await self._reset_http_client()
            raise IosBridgeError(f"[{self.serial}] iOS 请求失败 ({method} {path}): {detail}") from e
        self.last_seen = time.time()
        if resp.status_code >= 400:
            raise IosBridgeError(f"[{self.serial}] iOS 服务返回 {resp.status_code} ({path}): {resp.text[:240]}")
        try:
            data = resp.json()
            return data if isinstance(data, dict) else {"value": data}
        except ValueError:
            return {"raw": resp.text}

    async def _rpc(self, method: str, params: Optional[dict] = None, timeout: float = 15.0) -> Any:
        self._rpc_id += 1
        body = {"jsonrpc": "2.0", "method": method, "params": params or {}, "id": self._rpc_id}
        data = await self._http("POST", "/rpc", json_body=body, timeout=timeout)
        if isinstance(data.get("error"), dict):
            err = data["error"]
            raise IosBridgeError(f"[{self.serial}] DeviceKit RPC 失败 ({method}): {err.get('message', err)}")
        return data.get("result")

    def _wda_settings_payload(self, quality: Optional[str] = None) -> dict[str, Any]:
        q = quality or self._stream_quality
        preset = QUALITY_PRESETS.get(q, QUALITY_PRESETS["medium"])
        return {
            "settings": {
                "mjpegServerFramerate": preset["fps"],
                "mjpegServerScreenshotQuality": preset["quality"],
                "mjpegScalingFactor": preset["scale"],
                "waitForIdleTimeout": 0,
                "animationCoolOffTimeout": 0,
                # 绕过抖音等高刷视频/直播 App 阻塞 AXServer 导致 /window/size 与 /actions 死锁
                "defaultActiveApplication": "com.apple.springboard",
            }
        }

    async def _ensure_wda_session(self, force_new: bool = False) -> str:
        async with self._session_lock:
            if self.session_id and not force_new:
                return self.session_id
            payload = {
                "capabilities": {
                    "alwaysMatch": {
                        "shouldWaitForQuiescence": False,
                        "waitForIdleTimeout": 0,
                        "animationCoolOffTimeout": 0,
                    },
                    "firstMatch": [{}],
                }
            }
            data = await self._http("POST", "/session", json_body=payload, timeout=15.0)
            sid = data.get("sessionId")
            val = data.get("value")
            if not sid and isinstance(val, dict):
                sid = val.get("sessionId")
            if not sid:
                raise IosBridgeError(f"[{self.serial}] 创建 WDA 会话未返回 sessionId")
            self.session_id = str(sid)
            with contextlib.suppress(Exception):
                await self._http("POST", f"/session/{self.session_id}/appium/settings", json_body=self._wda_settings_payload(), timeout=5.0)
            return self.session_id

    async def _wda_session_req(self, method: str, suffix: str, json_body: Optional[dict] = None,
                               timeout: float = 15.0) -> dict[str, Any]:
        for attempt in range(2):
            sid = await self._ensure_wda_session(force_new=(attempt == 1))
            path = f"/session/{sid}{suffix}"
            try:
                return await self._http(method, path, json_body=json_body, timeout=timeout)
            except IosBridgeError as e:
                msg = str(e).lower()
                if (
                    attempt == 0
                    and ("invalid session" in msg or "session does not exist" in msg or (" 404 " in msg and "unknown command" not in msg and "unimplemented" not in msg))
                ):
                    self.session_id = None
                    continue
                raise
        raise IosBridgeError(f"[{self.serial}] WDA 会话重试后仍失败")

    # ---------- 初始化探测 ----------

    async def probe(self) -> dict[str, Any]:
        if self.protocol == "devicekit":
            return await self._probe_devicekit()
        try:
            return await self._probe_wda()
        except IosBridgeError as wda_err:
            if self.protocol == "auto":
                with contextlib.suppress(IosBridgeError):
                    return await self._probe_devicekit()
            raise wda_err

    async def _probe_wda(self) -> dict[str, Any]:
        status = await self._http("GET", "/status", timeout=6.0)
        self.protocol = "wda"
        val = status.get("value") if isinstance(status.get("value"), dict) else status
        os_info = val.get("os") if isinstance(val.get("os"), dict) else {}
        dev_info = val.get("device") if isinstance(val.get("device"), dict) else {}
        sid = val.get("sessionId") or status.get("sessionId")
        if sid:
            self.session_id = str(sid)
            await self._push_wda_stream_settings(self._stream_quality)
        self.ios_version = str(os_info.get("version") or val.get("osVersion") or self.ios_version or "")
        self.model = str(dev_info.get("name") or os_info.get("name") or val.get("model") or self.model or "iPhone")
        self.udid = str(dev_info.get("udid") or val.get("udid") or self.udid or "")

        if not self.mjpeg_url:
            self.mjpeg_url = _default_mjpeg_url(self.base_url, "wda")

        # 读取逻辑坐标尺寸 (point)，用于对齐 narciFarm 的百分比坐标映射
        with contextlib.suppress(Exception):
            await self.refresh_screen_info(force=True)
        return self.to_dict()

    async def _probe_devicekit(self) -> dict[str, Any]:
        health = await self._http("GET", "/health", timeout=6.0)
        self.protocol = "devicekit"
        self.mjpeg_url = _default_mjpeg_url(self.base_url, "devicekit")
        info = await self._rpc("device.info", {}, timeout=8.0)
        if isinstance(info, dict):
            self.model = str(info.get("name") or info.get("model") or health.get("device") or self.model or "iPhone")
            self.ios_version = str(info.get("osVersion") or info.get("systemVersion") or self.ios_version or "")
            self.udid = str(info.get("udid") or self.udid or "")
            w = int(info.get("width") or info.get("screenWidth") or 0)
            h = int(info.get("height") or info.get("screenHeight") or 0)
            if w > 0 and h > 0:
                self.width, self.height = w, h
            if info.get("scale"):
                self.scale = int(info["scale"])
        return self.to_dict()

    async def refresh_screen_info(self, force: bool = False) -> tuple[int, int]:
        # 已有探测尺寸且非强制刷新时直接返回缓存，避免每 60s 的 window/size RPC 在视频播放时阻塞触控注入
        if not force and self.width > 0 and self.height > 0:
            return self.width, self.height

        if self.protocol == "devicekit":
            try:
                info = await self._rpc("device.info", {}, timeout=8.0)
                if isinstance(info, dict):
                    w = int(info.get("width") or info.get("screenWidth") or self.width or 390)
                    h = int(info.get("height") or info.get("screenHeight") or self.height or 844)
                    self.width, self.height = w, h
            except IosBridgeError:
                if self.width > 0 and self.height > 0:
                    return self.width, self.height
                raise
            return self.width, self.height

        try:
            sz = await self._wda_session_req("GET", "/window/size", timeout=8.0)
            v = sz.get("value") if isinstance(sz.get("value"), dict) else sz
            w = int(v.get("width") or 0)
            h = int(v.get("height") or 0)
            if w > 0 and h > 0:
                self.width, self.height = w, h
            with contextlib.suppress(Exception):
                scr = await self._wda_session_req("GET", "/wda/screen", timeout=6.0)
                sv = scr.get("value") if isinstance(scr.get("value"), dict) else scr
                if sv.get("scale"):
                    self.scale = int(sv["scale"])
        except IosBridgeError:
            if self.width > 0 and self.height > 0:
                return self.width, self.height
            raise
        return self.width, self.height

    # ---------- 设备信息 / 电量 / 唤醒 / 锁屏 ----------

    async def get_build_info(self) -> dict[str, Any]:
        return {
            "android_version": f"iOS {self.ios_version}".strip() if self.ios_version else "iOS",
            "sdk": 0,
            "model": self.model,
        }

    async def get_battery(self) -> dict[str, Any]:
        if self.protocol == "devicekit":
            try:
                info = await self._rpc("device.info", {}, timeout=6.0)
                lvl = int(info.get("batteryLevel", -1)) if isinstance(info, dict) else -1
                return {"level": lvl, "status": 0}
            except Exception:
                return {"level": -1, "status": 0}
        try:
            r = await self._wda_session_req("GET", "/wda/batteryInfo", timeout=6.0)
            val = r.get("value") if isinstance(r.get("value"), dict) else r
            raw_lvl = float(val.get("level", -1))
            pct = int(round(raw_lvl * 100)) if 0.0 <= raw_lvl <= 1.0 else int(round(raw_lvl))
            return {"level": max(-1, min(100, pct)), "status": int(val.get("state", 0) or 0)}
        except Exception:
            return {"level": -1, "status": 0}

    async def ensure_awake(self) -> Optional[str]:
        if self.protocol != "wda":
            return None
        try:
            r = await self._http("GET", "/wda/locked", timeout=4.0)
            if r.get("value") is True:
                await self._http("POST", "/wda/unlock", json_body={}, timeout=6.0)
                return f"[{self.serial}] iOS 锁屏已尝试唤醒"
        except Exception:
            pass
        return None

    async def lock_device(self) -> None:
        if self.protocol == "devicekit":
            await self._rpc("device.io.button", {"button": "lock"})
            return
        await self._http("POST", "/wda/lock", json_body={})

    async def unlock_device(self) -> bool:
        if self.protocol == "devicekit":
            await self._rpc("device.io.button", {"button": "home"})
            return True
        await self._http("POST", "/wda/unlock", json_body={})
        return True

    # ---------- 触控 / 按键 / 输入 ----------

    async def input_tap(self, x: int, y: int) -> None:
        async with self._cmd_lock:
            px, py = int(x), int(y)
            if self.protocol == "devicekit":
                await self._rpc("device.io.tap", {"x": px, "y": py})
                return
            if not self._wda_actions_unsupported:
                try:
                    await self._wda_session_req("POST", "/actions", json_body={
                        "actions": [{
                            "type": "pointer",
                            "id": "finger1",
                            "parameters": {"pointerType": "touch"},
                            "actions": [
                                {"type": "pointerMove", "duration": 0, "x": px, "y": py},
                                {"type": "pointerDown", "button": 0},
                                {"type": "pause", "duration": 60},
                                {"type": "pointerUp", "button": 0},
                            ],
                        }]
                    }, timeout=8.0)
                    return
                except IosBridgeError as e:
                    if not _is_wda_unsupported_error(e):
                        raise
                    self._wda_actions_unsupported = True
            await self._wda_session_req("POST", "/wda/tap/0", json_body={"x": px, "y": py}, timeout=8.0)

    async def input_swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> None:
        async with self._cmd_lock:
            sx, sy, ex, ey = int(x1), int(y1), int(x2), int(y2)
            dur = max(60, min(5000, int(duration_ms or 300)))
            if self.protocol == "devicekit":
                await self._rpc("device.io.swipe", {
                    "x1": sx, "y1": sy, "x2": ex, "y2": ey, "duration": dur,
                })
                return
            swipe_timeout = max(8.0, dur / 1000.0 + 4.0)
            if not self._wda_actions_unsupported:
                try:
                    await self._wda_session_req("POST", "/actions", json_body={
                        "actions": [{
                            "type": "pointer",
                            "id": "finger1",
                            "parameters": {"pointerType": "touch"},
                            "actions": [
                                {"type": "pointerMove", "duration": 0, "x": sx, "y": sy},
                                {"type": "pointerDown", "button": 0},
                                {"type": "pointerMove", "duration": dur, "x": ex, "y": ey},
                                {"type": "pointerUp", "button": 0},
                            ],
                        }]
                    }, timeout=swipe_timeout)
                    return
                except IosBridgeError as e:
                    if not _is_wda_unsupported_error(e):
                        raise
                    self._wda_actions_unsupported = True
            await self._wda_session_req("POST", "/wda/dragfromtoforduration", json_body={
                "fromX": sx, "fromY": sy, "toX": ex, "toY": ey, "duration": round(dur / 1000.0, 2),
            }, timeout=swipe_timeout)

    async def input_text(self, text: str) -> None:
        if not text:
            return
        async with self._cmd_lock:
            if self.protocol == "devicekit":
                await self._rpc("device.io.type", {"text": text})
                return
            try:
                await self._wda_session_req("POST", "/wda/keys", json_body={"value": list(text)})
            except IosBridgeError as e:
                # 若 WDA keys 对特殊字符失败，写入系统剪贴板供粘贴兜底
                b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
                await self._wda_session_req("POST", "/wda/setPasteboard", json_body={
                    "content": b64, "contentType": "plaintext",
                })
                bus.warn(f"[{self.serial}] WDA keys 失败({e})，已写入 iOS 剪贴板待粘贴")

    async def input_keyevent(self, keycode: int) -> None:
        code = int(keycode)
        if self.protocol == "devicekit":
            btn_map = {3: "home", 24: "volumeUp", 25: "volumeDown", 26: "lock"}
            if code in btn_map:
                async with self._cmd_lock:
                    await self._rpc("device.io.button", {"button": btn_map[code]})
                return
            if code == 66:
                await self.input_text("\n")
                return
            if code == 67:
                await self.input_text("\b")
                return
            if code == 61:
                await self.input_text("\t")
                return
            if code == 4:
                await self.input_swipe(4, max(120, self.height // 2), int(self.width * 0.78), max(120, self.height // 2), 260)
                return
            if code == 187:
                await self.input_swipe(self.width // 2, max(100, self.height - 6), self.width // 2, int(self.height * 0.55), 320)
                return
            raise IosBridgeError(f"[{self.serial}] DeviceKit 暂不支持按键 {code}")

        if code == 3:
            async with self._cmd_lock:
                try:
                    await self._http("POST", "/wda/homescreen", json_body={})
                except IosBridgeError:
                    await self._wda_session_req("POST", "/wda/pressButton", json_body={"name": "home"})
        elif code in (24, 25):
            name = "volumeUp" if code == 24 else "volumeDown"
            async with self._cmd_lock:
                await self._wda_session_req("POST", "/wda/pressButton", json_body={"name": name})
        elif code == 26:
            await self.lock_device()
        elif code == 224:
            await self.unlock_device()
        elif code == 66:
            await self.input_text("\n")
        elif code == 67:
            await self.input_text("\b")
        elif code == 61:
            await self.input_text("\t")
        elif code == 4:
            # iOS 无物理 Back 键：从左边缘向右滑动模拟返回
            await self.input_swipe(4, max(120, self.height // 2), int(self.width * 0.78), max(120, self.height // 2), 260)
        elif code == 187:
            # iOS 全面屏底部上滑停顿打开多任务切换器
            await self.input_swipe(self.width // 2, max(100, self.height - 6), self.width // 2, int(self.height * 0.55), 320)
        else:
            raise IosBridgeError(f"[{self.serial}] iOS 暂不支持 Android 按键码 {code}")

    # ---------- 应用管理 / 截图 / 控件树 ----------

    async def launch_app(self, bundle_id: str) -> None:
        async with self._cmd_lock:
            if self.protocol == "devicekit":
                await self._rpc("device.app.launch", {"bundleId": bundle_id})
                return
            await self._wda_session_req("POST", "/wda/apps/launch", json_body={"bundleId": bundle_id})

    async def stop_app(self, bundle_id: str) -> None:
        async with self._cmd_lock:
            if self.protocol == "devicekit":
                await self._rpc("device.app.terminate", {"bundleId": bundle_id})
                return
            await self._wda_session_req("POST", "/wda/apps/terminate", json_body={"bundleId": bundle_id})

    async def list_apps(self) -> list[str]:
        if self.protocol == "devicekit":
            try:
                res = await self._rpc("device.app.list", {}, timeout=10.0)
                if isinstance(res, list):
                    return sorted(str(x.get("bundleId") if isinstance(x, dict) else x) for x in res if x)
            except Exception:
                return []
            return []
        try:
            r = await self._wda_session_req("GET", "/wda/apps/list", timeout=10.0)
            val = r.get("value")
            if isinstance(val, list):
                out = []
                for item in val:
                    if isinstance(item, dict) and item.get("bundleId"):
                        out.append(str(item["bundleId"]))
                    elif isinstance(item, str) and item:
                        out.append(item)
                return sorted(set(out))
        except Exception:
            pass
        return []

    async def _grab_mjpeg_frame(self, timeout: float = 3.5) -> Optional[bytes]:
        """从 MJPEG 端口瞬时抓取一帧 JPEG，避免总览刷新或脚本截图触发 WDA /screenshot 20s 死锁。"""
        if not self.mjpeg_url or self.closed:
            return None

        async def _read_one() -> Optional[bytes]:
            t = max(1.0, float(timeout))
            async with httpx.AsyncClient(timeout=httpx.Timeout(min(t, 4.0), read=t), trust_env=False) as client:
                async with client.stream("GET", self.mjpeg_url) as resp:
                    if resp.status_code >= 400:
                        return None
                    buf = bytearray()
                    async for chunk in resp.aiter_bytes(chunk_size=16384):
                        if self.closed:
                            return None
                        buf.extend(chunk)
                        soi = buf.find(b"\xff\xd8")
                        if soi < 0:
                            if len(buf) > 65536:
                                del buf[:-4]
                            continue
                        if soi > 0:
                            del buf[:soi]
                        eoi = buf.find(b"\xff\xd9", 2)
                        if eoi >= 0:
                            return bytes(buf[:eoi + 2])
            return None

        try:
            return await asyncio.wait_for(_read_one(), timeout=max(1.2, float(timeout)))
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise
        except Exception:
            return None

    async def screenshot_bytes(self, timeout: float = 15.0, use_stream_cache: bool = True) -> bytes:
        now = time.time()
        if use_stream_cache and self._last_jpeg_bytes and now - self._last_jpeg_at < 3.0:
            if self._last_snap_bytes and self._last_snap_at >= self._last_jpeg_at:
                return self._last_snap_bytes
            with contextlib.suppress(Exception):
                png = _jpeg_to_png(self._last_jpeg_bytes)
                self._last_snap_bytes, self._last_snap_at = png, time.time()
                return png

        async with self._snap_lock:
            now2 = time.time()
            if use_stream_cache and self._last_snap_bytes and now2 - self._last_snap_at < 1.5:
                return self._last_snap_bytes
            if use_stream_cache and self._last_jpeg_bytes and now2 - self._last_jpeg_at < 3.0:
                with contextlib.suppress(Exception):
                    png = _jpeg_to_png(self._last_jpeg_bytes)
                    self._last_snap_bytes, self._last_snap_at = png, time.time()
                    return png

            # 非实时投屏阶段（如总览定时缩略图）优先从 MJPEG :9100 抓 1 帧，完全绕开 WDA /screenshot 阻塞
            if use_stream_cache and self.mjpeg_url:
                jpeg = await self._grab_mjpeg_frame(timeout=min(float(timeout), 3.5))
                if jpeg:
                    with contextlib.suppress(Exception):
                        png = _jpeg_to_png(jpeg)
                        ts = time.time()
                        self._last_jpeg_bytes, self._last_jpeg_at = jpeg, ts
                        self._last_snap_bytes, self._last_snap_at = png, ts
                        return png

            if self.protocol == "devicekit":
                res = await self._rpc("device.screenshot", {"format": "png"}, timeout=timeout)
                b64 = res.get("data") if isinstance(res, dict) else str(res or "")
                raw = base64.b64decode(b64)
                self._last_snap_bytes, self._last_snap_at = raw, time.time()
                return raw

            http_timeout = min(float(timeout), 8.0) if use_stream_cache else float(timeout)
            try:
                r = await self._http("GET", "/screenshot", timeout=http_timeout)
                b64 = str(r.get("value") or "")
                if not b64:
                    r = await self._wda_session_req("GET", "/screenshot", timeout=http_timeout)
                    b64 = str(r.get("value") or "")
            except IosBridgeError:
                if use_stream_cache and self._last_snap_bytes and (time.time() - self._last_snap_at < 30.0):
                    return self._last_snap_bytes
                raise
            if not b64:
                raise IosBridgeError(f"[{self.serial}] iOS 截图返回空数据")
            raw = base64.b64decode(b64)
            self._last_snap_bytes, self._last_snap_at = raw, time.time()
            return raw

    async def dump_hierarchy_xml(self) -> str:
        if self.protocol == "devicekit":
            res = await self._rpc("device.ui.hierarchy", {}, timeout=15.0)
            return _devicekit_node_to_xml(res)
        r = await self._http("GET", "/source", timeout=15.0)
        raw = str(r.get("value") or r.get("raw") or "")
        if not raw:
            r = await self._wda_session_req("GET", "/source", timeout=15.0)
            raw = str(r.get("value") or r.get("raw") or "")
        return _wda_xml_to_narci(raw)

    # ---------- 实时投屏 (MJPEG 扇出 + 截图降级兜底，二进制帧头 0x04) ----------

    def _fanout_jpeg(self, jpeg_bytes: bytes) -> None:
        if not jpeg_bytes:
            return
        now = time.time()
        self._last_jpeg_bytes = jpeg_bytes
        self._last_jpeg_at = now
        self._frame_times.append(now)
        pkt = ("bytes", b"\x04" + jpeg_bytes)
        for q in list(self._subscribers):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(pkt)

    async def _push_wda_stream_settings(self, quality: str) -> None:
        if self.protocol != "wda":
            return
        with contextlib.suppress(Exception):
            await self._wda_session_req("POST", "/appium/settings", json_body=self._wda_settings_payload(quality), timeout=5.0)

    async def set_stream_quality(self, quality: str) -> None:
        self._stream_quality = quality if quality in QUALITY_PRESETS else "medium"
        await self._push_wda_stream_settings(self._stream_quality)

    async def _stream_mjpeg_once(self) -> bool:
        """从 WDA:9100 或 DeviceKit:/mjpeg 读取 MJPEG 流并提取每帧 JPEG。"""
        if not self.mjpeg_url:
            return False
        got_frame = False
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=None), trust_env=False) as client:
            async with client.stream("GET", self.mjpeg_url) as resp:
                if resp.status_code >= 400:
                    return False
                buf = bytearray()
                async for chunk in resp.aiter_bytes(chunk_size=16384):
                    if self.closed or not self._subscribers:
                        return got_frame
                    buf.extend(chunk)
                    while True:
                        soi = buf.find(b"\xff\xd8")
                        if soi < 0:
                            if len(buf) > 65536:
                                del buf[:-4]
                            break
                        if soi > 0:
                            del buf[:soi]
                        eoi = buf.find(b"\xff\xd9", 2)
                        if eoi < 0:
                            break
                        frame = bytes(buf[:eoi + 2])
                        del buf[:eoi + 2]
                        got_frame = True
                        self._fanout_jpeg(frame)
        return got_frame

    async def _stream_loop(self) -> None:
        await self._push_wda_stream_settings(self._stream_quality)
        mjpeg_failures = 0
        while not self.closed and self._subscribers:
            preset = QUALITY_PRESETS.get(self._stream_quality, QUALITY_PRESETS["medium"])
            if self.mjpeg_url:
                try:
                    ok = await self._stream_mjpeg_once()
                    if ok:
                        mjpeg_failures = 0
                        await asyncio.sleep(0.1)
                        continue
                    mjpeg_failures += 1
                except asyncio.CancelledError:
                    raise
                except Exception:
                    mjpeg_failures += 1
                # MJPEG 偶发断连时仅间隔重试 /screenshot 兜底一帧，并保持重连 :9100，避免死磕 /screenshot 阻塞 WDA
                if mjpeg_failures % 4 != 3:
                    await asyncio.sleep(min(1.5, 0.25 * mjpeg_failures))
                    continue
            # 兜底: 无 MJPEG 端口或连续重连失败时抓取单帧 /screenshot 并编码 JPEG 推送 0x04
            try:
                png = await self.screenshot_bytes(timeout=5.0, use_stream_cache=False)
                jpeg = _encode_png_to_jpeg(png, quality=preset["quality"], scale=preset["scale"])
                self._fanout_jpeg(jpeg)
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(0.5)
                continue
            await asyncio.sleep(max(0.08, 1.0 / max(4, min(12, preset["fps"] // 2))))

    async def subscribe(self, quality: str = "medium") -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=3)
        self._subscribers.add(q)
        self._stream_quality = quality if quality in QUALITY_PRESETS else "medium"
        if self._stream_task is None or self._stream_task.done():
            self._stream_task = asyncio.create_task(self._stream_loop())
        else:
            await self._push_wda_stream_settings(self._stream_quality)
        return q

    async def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)
        if not self._subscribers and self._stream_task is not None:
            self._stream_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._stream_task
            self._stream_task = None

    def attach_managed_process(self, proc: subprocess.Popen, ports: set[int], log_paths: Optional[list[str]] = None) -> None:
        self._managed_procs.append(proc)
        self._allocated_ports.update(ports)
        if log_paths:
            self._temp_log_paths.extend(log_paths)

    async def close(self) -> None:
        self.closed = True
        if self._stream_task is not None:
            self._stream_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._stream_task
            self._stream_task = None
        self._subscribers.clear()
        for proc in self._managed_procs:
            with contextlib.suppress(Exception):
                proc.terminate()
        self._managed_procs.clear()
        self._allocated_ports.clear()
        for lp in self._temp_log_paths:
            with contextlib.suppress(OSError):
                os.unlink(lp)
        self._temp_log_paths.clear()
        with contextlib.suppress(Exception):
            await self._client.aclose()


class IosHub:
    """所有已连接 iOS 设备的全局管理中心。"""

    def __init__(self) -> None:
        self._sessions: dict[str, IosSession] = {}
        self._tunnel_proc: Optional[subprocess.Popen] = None
        self._tunnel_lock = asyncio.Lock()

    @staticmethod
    def is_ios(serial: str) -> bool:
        return is_ios(serial)

    def get(self, serial: str) -> Optional[IosSession]:
        sess = self._sessions.get(serial)
        return sess if sess and not sess.closed else None

    def require(self, serial: str) -> IosSession:
        sess = self.get(serial)
        if sess is None:
            raise IosBridgeError(f"[{serial}] iOS 设备不在线，请先在「iOS 群控接入」面板连接 WDA / DeviceKit")
        return sess

    def sessions(self) -> list[IosSession]:
        return [s for s in self._sessions.values() if not s.closed]

    def used_ports(self) -> set[int]:
        out: set[int] = set()
        for s in self.sessions():
            out.update(s._allocated_ports)
        return out

    def list_devices(self) -> list[dict[str, Any]]:
        return [
            {
                "serial": s.serial,
                "state": "device",
                "model": s.model,
                "product": s.protocol,
                "device": "iphone",
                "transport_id": "ios",
            }
            for s in self.sessions()
        ]

    def save_registry(self) -> None:
        records = [s.meta_record() for s in self.sessions() if not s.udid]
        db.set_setting("ios_devices_json", json.dumps(records, ensure_ascii=False))

    async def load_persisted(self) -> int:
        raw = db.get_setting("ios_devices_json", "").strip()
        if not raw:
            return 0
        try:
            items = json.loads(raw)
        except json.JSONDecodeError:
            return 0
        if not isinstance(items, list):
            return 0
        restored = 0
        for item in items:
            if not isinstance(item, dict) or not item.get("base_url"):
                continue
            try:
                await self.connect(
                    str(item["base_url"]),
                    protocol=str(item.get("protocol") or "auto"),
                    mjpeg_url=str(item.get("mjpeg_url") or ""),
                    serial=str(item.get("serial") or ""),
                    persist=False,
                )
                restored += 1
            except Exception as e:
                bus.warn(f"恢复持久化 iOS 设备失败 ({item.get('base_url')}): {e}")
        return restored

    async def connect(
        self,
        base_url: str,
        *,
        protocol: str = "auto",
        mjpeg_url: str = "",
        serial: str = "",
        udid: str = "",
        model: str = "",
        persist: bool = True,
    ) -> IosSession:
        url = base_url.strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            url = f"http://{url}"

        tmp_id = serial.strip()
        if not tmp_id:
            if udid:
                tmp_id = f"{PREFIX}{udid[:12]}"
            else:
                h = hashlib.sha1(url.encode("utf-8")).hexdigest()[:8]
                parsed = urllib.parse.urlsplit(url)
                host_part = re.sub(r"[^A-Za-z0-9._-]", "_", parsed.netloc or h)
                tmp_id = f"{PREFIX}{host_part}"
        tmp_id = normalize_serial(tmp_id)

        sess = IosSession(
            serial=tmp_id,
            base_url=url,
            protocol=protocol or "auto",
            mjpeg_url=mjpeg_url.strip(),
            udid=udid.strip(),
            model=model.strip() or "iPhone",
        )
        try:
            await sess.probe()
        except Exception:
            await sess.close()
            raise

        # 若探测到了稳定 UDID 且外部未指定 serial，可归一化 serial（保持同 UDID 幂等）
        if not serial and sess.udid:
            sess.serial = normalize_serial(f"{PREFIX}{sess.udid[:16]}")

        old = self._sessions.get(sess.serial)
        if old is not None:
            await old.close()
        self._sessions[sess.serial] = sess
        db.upsert_device(
            sess.serial,
            model=sess.model,
            android_version=f"iOS {sess.ios_version}".strip() if sess.ios_version else "iOS",
            sdk=0,
            width=sess.width,
            height=sess.height,
        )
        if persist and not sess.udid:
            self.save_registry()
        bus.info(f"iOS 设备接入: {sess.serial} ({sess.model}, 协议={sess.protocol}, {sess.width}x{sess.height})")
        return sess

    @staticmethod
    def _parse_major_ios(ver: str) -> int:
        m = re.match(r"^\s*(\d+)", str(ver or ""))
        return int(m.group(1)) if m else 0

    async def ensure_ios17_tunnel(self) -> dict[str, Any]:
        """为 iOS 17/18+ 设备自动启动 go-ios userspace 隧道（供挂载 DDI 与拉起 WDA）。"""
        go_ios = _find_tool_binary(("ios.exe", "ios"))
        if not go_ios:
            raise IosBridgeError("未找到 go-ios，请先点击「一键下载 go-ios」")
        async with self._tunnel_lock:
            rc, _out, _err = await _run_cli([go_ios, "tunnel", "ls"], timeout=2.5)
            if rc == 0 or _is_tunnel_port_open():
                return {"ok": True, "already_running": True}
            if self._tunnel_proc is not None and self._tunnel_proc.poll() is None:
                return {"ok": True, "already_running": True}

            kwargs: dict[str, Any] = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self._tunnel_proc = subprocess.Popen([go_ios, "tunnel", "start", "--userspace"], **kwargs)
            for _ in range(12):
                await asyncio.sleep(0.5)
                rc2, _, _ = await _run_cli([go_ios, "tunnel", "ls"], timeout=2.0)
                if rc2 == 0 or _is_tunnel_port_open():
                    bus.info("go-ios iOS 17/18+ userspace 隧道已就绪")
                    return {"ok": True, "started": True}
            if self._tunnel_proc.poll() is not None:
                raise IosBridgeError("go-ios tunnel start 退出，请检查驱动/权限（或以管理员权限运行 narciFarm）")
            return {"ok": True, "started": True}

    async def ensure_ddi_mounted(self, udid: str) -> dict[str, Any]:
        """自动下载并挂载与当前 iOS 版本匹配的 Developer Disk Image (DDI)。"""
        go_ios = _find_tool_binary(("ios.exe", "ios"))
        if not go_ios:
            raise IosBridgeError("未找到 go-ios")
        go_udid = _format_go_ios_udid(udid)

        # 快速检查是否已挂载 DDI
        lrc, lout, lerr = await _run_cli([go_ios, "image", "list", f"--udid={go_udid}"], timeout=5.0)
        list_comb = f"{lout}\n{lerr}".strip()
        if lrc == 0 and list_comb and not re.search(r'"msg"\s*:\s*"none"|\bnone\b', list_comb, re.IGNORECASE):
            return {"ok": True, "already_mounted": True, "message": "开发者镜像 (DDI) 已挂载就绪"}

        ddi_dir = DATA_DIR / "ddi"
        ddi_dir.mkdir(parents=True, exist_ok=True)
        rc, out, err = await _run_cli(
            [go_ios, "image", "auto", f"--basedir={ddi_dir}", f"--udid={go_udid}"],
            timeout=240.0,
        )
        combined = f"{out}\n{err}".strip()
        if rc == 0 or "already mounted" in combined.lower():
            return {"ok": True, "message": "开发者镜像 (DDI) 已挂载就绪"}

        # Windows 缺少 Apple Root CA 时，go-ios 对 gs.apple.com 校验会失败；若本地已下载 DDI 目录则走内置 Python TSS+挂载兜底
        restore_dir = find_restore_dir(ddi_dir)
        if restore_dir is not None:
            mux_id = await _resolve_usbmuxd_device_id(udid)
            if mux_id:
                try:
                    res = await asyncio.to_thread(mount_personalized_ddi_sync, udid, restore_dir, int(mux_id))
                    bus.info(f"iPhone ({go_udid}) 开发者镜像 DDI 已通过内置 Apple TSS 通道挂载完成")
                    return res
                except Exception as fallback_err:
                    msg = str(fallback_err)
                    if "devicelocked" in msg.lower():
                        raise IosBridgeError("挂载开发者镜像 (DDI) 失败：手机当前处于锁屏状态，请先解锁 iPhone 屏幕后重试") from fallback_err
                    raise IosBridgeError(
                        f"挂载开发者镜像 (DDI) 失败: go-ios={combined[-240:]}; 内置通道={msg}"
                    ) from fallback_err
        raise IosBridgeError(f"挂载开发者镜像 (DDI) 失败: {combined[-360:]}")

    async def prepare_ios_device(self, udid: str) -> dict[str, Any]:
        """一键准备 iOS 设备运行环境：校验配对 -> 启动 iOS17/18 隧道 -> 挂载 DDI -> 检查开发者模式。"""
        go_ios = _find_tool_binary(("ios.exe", "ios"))
        if not go_ios:
            raise IosBridgeError("未找到 go-ios")
        go_udid = _format_go_ios_udid(udid)
        info, err_hint = await _read_usb_device_info(udid)
        if not isinstance(info, dict):
            _raise_usb_info_error(err_hint)
        ios_ver = str(info.get("ProductVersion") or "")
        major = self._parse_major_ios(ios_ver)

        tunnel_res: dict[str, Any] = {"ok": True, "skipped": major < 17}
        if major >= 17:
            tunnel_res = await self.ensure_ios17_tunnel()
        ddi_res = await self.ensure_ddi_mounted(go_udid)

        devmode_enabled: Optional[bool] = None
        drc, dout, _ = await _run_cli([go_ios, "devmode", "get", f"--udid={go_udid}"], timeout=5.0)
        djson = _parse_json_lines(dout) if drc == 0 else None
        if isinstance(djson, dict):
            if "DeveloperModeEnabled" in djson:
                devmode_enabled = bool(djson["DeveloperModeEnabled"])
            elif "enabled" in djson:
                devmode_enabled = bool(djson["enabled"])

        tip = "环境已准备完成（隧道与开发者镜像均已就绪）"
        if devmode_enabled is False:
            tip += "；注意手机尚未开启「开发者模式」，请在手机 设置 -> 隐私与安全性 -> 开发者模式 中开启并重启"
        return {
            "ok": True,
            "udid": udid,
            "ios_version": ios_ver,
            "tunnel": tunnel_res,
            "ddi": ddi_res,
            "devmode_enabled": devmode_enabled,
            "message": tip,
        }

    @staticmethod
    def _format_runwda_exit_error(log_text: str) -> str:
        tail = log_text.strip()[-600:]
        low = log_text.lower()
        if "error code: 103" in low or "failed to load the test bundle" in low:
            hint = "WDA 测试包 (.xctest) 签名不完整或失效，请重新点击下方「一键签名并安装 WDA」重签安装后再试。"
        elif "untrusted" in low or "not verified" in low or "code signature" in low or ("profile" in low and "trust" in low):
            hint = "签名证书尚未在手机上受信任：请打开手机「设置 -> 通用 -> VPN与设备管理」点击开发者证书并点「信任」，然后重试。"
        elif "developer mode" in low:
            hint = "手机尚未开启「开发者模式」：请打开「设置 -> 隐私与安全性 -> 开发者模式」开启并重启后重试。"
        elif "not available in rsd" in low or "developer disk image" in low:
            hint = "开发者镜像 (DDI) 未正确挂载或状态失效，请重插 USB 线或先点「准备隧道/镜像」后重试。"
        else:
            hint = "WDA 进程启动后提前退出，请确认已在手机信任签名证书并开启「开发者模式」。"
        return f"{hint}\n{tail}" if tail else hint

    async def attach_usb(self, udid: str, start_wda: bool = False) -> IosSession:
        tc = detect_toolchains()
        used = self.used_ports()
        wda_port = _find_free_port(8100, used)
        used.add(wda_port)
        mjpeg_port = _find_free_port(9100, used)
        used.add(mjpeg_port)

        procs: list[subprocess.Popen] = []
        wda_proc: Optional[subprocess.Popen] = None
        wda_log_path: Optional[str] = None
        kwargs: dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        try:
            go_udid = _format_go_ios_udid(udid)
            apple_udid = _format_apple_udid(udid)
            if tc["go_ios"]:
                info, err_hint = await _read_usb_device_info(udid)
                if not isinstance(info, dict):
                    _raise_usb_info_error(err_hint)
                ios_major = self._parse_major_ios(str(info.get("ProductVersion") or ""))
                if start_wda:
                    if ios_major >= 17:
                        await self.ensure_ios17_tunnel()
                    await self.ensure_ddi_mounted(go_udid)
                    arc, aout, _ = await _run_cli([tc["go_ios"], "apps", f"--udid={go_udid}"], timeout=8.0)
                    wda_bid = ""
                    if arc == 0 and aout:
                        parsed_apps = _parse_json_lines(aout)
                        if isinstance(parsed_apps, list):
                            for a in parsed_apps:
                                bid = str((a.get("CFBundleIdentifier") or a.get("bundleId") or "") if isinstance(a, dict) else a)
                                if "webdriveragentrunner" in bid.lower() or bid.lower().endswith(".wda.runner"):
                                    wda_bid = bid
                                    break
                        if not wda_bid:
                            m = re.search(r"([A-Za-z0-9_.-]*WebDriverAgentRunner[A-Za-z0-9_.-]*)", aout, re.IGNORECASE)
                            if m:
                                wda_bid = m.group(1)
                    if not wda_bid:
                        raise IosBridgeError("手机尚未安装已签名的 WebDriverAgentRunner App，请先在下方登录 Apple ID 点「一键签名并安装 WDA」")

                    with tempfile.NamedTemporaryFile("wb", prefix="narci_wda_", suffix=".log", delete=False) as tf:
                        wda_log_path = tf.name
                    wda_log_f = open(wda_log_path, "wb")
                    wda_kwargs: dict[str, Any] = {"stdout": wda_log_f, "stderr": subprocess.STDOUT}
                    if os.name == "nt":
                        wda_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    try:
                        wda_proc = subprocess.Popen([
                            tc["go_ios"], "runwda", f"--udid={go_udid}",
                            f"--bundleid={wda_bid}",
                            f"--testrunnerbundleid={wda_bid}",
                            "--xctestconfig=WebDriverAgentRunner.xctest",
                        ], **wda_kwargs)
                    finally:
                        wda_log_f.close()
                    procs.append(wda_proc)
                procs.append(subprocess.Popen([tc["go_ios"], "forward", f"--udid={go_udid}", str(wda_port), "8100"], **kwargs))
                procs.append(subprocess.Popen([tc["go_ios"], "forward", f"--udid={go_udid}", str(mjpeg_port), "9100"], **kwargs))
            elif tc["tidevice"]:
                base_cmd = [sys.executable, "-m", "tidevice"] if _python_module_exists("tidevice") else ["tidevice"]
                if start_wda:
                    procs.append(subprocess.Popen(base_cmd + ["-u", apple_udid, "wdaproxy", "-p", str(wda_port)], **kwargs))
                else:
                    procs.append(subprocess.Popen(base_cmd + ["-u", apple_udid, "relay", str(wda_port), "8100"], **kwargs))
                procs.append(subprocess.Popen(base_cmd + ["-u", apple_udid, "relay", str(mjpeg_port), "9100"], **kwargs))
            elif tc["pymobiledevice3"]:
                base_cmd = [sys.executable, "-m", "pymobiledevice3"] if _python_module_exists("pymobiledevice3") else ["pymobiledevice3"]
                procs.append(subprocess.Popen(base_cmd + ["usbmux", "forward", "--serial", apple_udid, str(wda_port), "8100"], **kwargs))
                procs.append(subprocess.Popen(base_cmd + ["usbmux", "forward", "--serial", apple_udid, str(mjpeg_port), "9100"], **kwargs))
            elif tc["iproxy"]:
                procs.append(subprocess.Popen([tc["iproxy"], "-u", apple_udid, str(wda_port), "8100"], **kwargs))
                procs.append(subprocess.Popen([tc["iproxy"], "-u", apple_udid, str(mjpeg_port), "9100"], **kwargs))
            else:
                raise IosBridgeError("未检测到 go-ios / tidevice / pymobiledevice3 / iproxy 工具，无法建立 USB 转发")

            # 等待转发及 WDA 就绪
            deadline = time.time() + (25.0 if start_wda else 5.0)
            last_err: Optional[Exception] = None
            while time.time() < deadline:
                await asyncio.sleep(0.6)
                if wda_proc is not None and wda_proc.poll() is not None:
                    log_txt = ""
                    if wda_log_path and Path(wda_log_path).is_file():
                        log_txt = Path(wda_log_path).read_text("utf-8", errors="replace")
                    raise IosBridgeError(self._format_runwda_exit_error(log_txt))
                try:
                    sess = await self.connect(
                        f"http://127.0.0.1:{wda_port}",
                        protocol="wda",
                        mjpeg_url=f"http://127.0.0.1:{mjpeg_port}",
                        udid=udid,
                        persist=False,
                    )
                    log_paths = [wda_log_path] if wda_log_path else []
                    sess._wda_proc = wda_proc
                    for p in procs:
                        sess.attach_managed_process(p, {wda_port, mjpeg_port}, log_paths=log_paths)
                        log_paths = []
                    return sess
                except Exception as e:
                    last_err = e
            extra_log = ""
            if wda_log_path and Path(wda_log_path).is_file():
                tail = Path(wda_log_path).read_text("utf-8", errors="replace").strip()[-400:]
                if tail:
                    extra_log = f"\nWDA 日志: {tail}"
            raise IosBridgeError(f"USB 转发已建立 (:{wda_port}/:{mjpeg_port}) 但 WDA 未就绪: {last_err}{extra_log}")
        except Exception:
            for p in procs:
                with contextlib.suppress(Exception):
                    p.terminate()
            if wda_log_path:
                with contextlib.suppress(OSError):
                    os.unlink(wda_log_path)
            raise

    async def scan_lan(self, hosts: list[str], timeout: float = 1.0) -> list[dict[str, Any]]:
        """并发扫描局域网内的 WDA (:8100) 与 DeviceKit (:12004) 节点并自动接入。"""
        sem = asyncio.Semaphore(128)
        found: list[dict[str, Any]] = []

        async def _tcp_open(ip: str, port: int) -> bool:
            try:
                _r, w = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout=0.35)
                w.close()
                with contextlib.suppress(Exception):
                    await w.wait_closed()
                return True
            except Exception:
                return False

        async def _probe_host(client: httpx.AsyncClient, ip: str) -> None:
            async with sem:
                for port, proto in ((8100, "wda"), (12004, "devicekit")):
                    if not await _tcp_open(ip, port):
                        continue
                    url = f"http://{ip}:{port}"
                    path = "/status" if proto == "wda" else "/health"
                    try:
                        r = await client.get(f"{url}{path}", timeout=timeout)
                        if r.status_code == 200:
                            sess = await self.connect(url, protocol=proto, persist=True)
                            found.append(sess.to_dict())
                    except Exception:
                        continue

        async with httpx.AsyncClient(trust_env=False) as client:
            await asyncio.gather(*[_probe_host(client, h) for h in hosts])
        return found

    async def remove(self, serial: str) -> bool:
        sess = self._sessions.pop(serial, None)
        if sess is None:
            return False
        await sess.close()
        self.save_registry()
        bus.info(f"iOS 设备已断开移除: {serial}")
        return True

    async def close_all(self) -> None:
        for s in list(self._sessions.values()):
            await s.close()
        self._sessions.clear()
        if self._tunnel_proc is not None:
            with contextlib.suppress(Exception):
                self._tunnel_proc.terminate()
            self._tunnel_proc = None

    # ---------- 对外适配接口（对齐 MobileHub / adb.py） ----------

    async def get_screen_size(self, serial: str) -> tuple[int, int]:
        return await self.require(serial).refresh_screen_info()

    async def get_build_info(self, serial: str) -> dict[str, Any]:
        return await self.require(serial).get_build_info()

    async def get_battery(self, serial: str) -> dict[str, Any]:
        return await self.require(serial).get_battery()

    async def ensure_awake(self, serial: str) -> Optional[str]:
        return await self.require(serial).ensure_awake()

    async def input_tap(self, serial: str, x: int, y: int) -> None:
        await self.require(serial).input_tap(x, y)

    async def input_swipe(self, serial: str, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> None:
        await self.require(serial).input_swipe(x1, y1, x2, y2, duration_ms)

    async def input_text(self, serial: str, text: str) -> None:
        await self.require(serial).input_text(text)

    async def input_keyevent(self, serial: str, keycode: int) -> None:
        await self.require(serial).input_keyevent(keycode)

    async def launch_app(self, serial: str, bundle_id: str) -> None:
        await self.require(serial).launch_app(bundle_id)

    async def stop_app(self, serial: str, bundle_id: str) -> None:
        await self.require(serial).stop_app(bundle_id)

    async def list_apps(self, serial: str) -> list[str]:
        return await self.require(serial).list_apps()

    async def screenshot_bytes(self, serial: str, timeout: float = 15.0) -> bytes:
        return await self.require(serial).screenshot_bytes(timeout=timeout)

    async def dump_hierarchy_xml(self, serial: str) -> str:
        return await self.require(serial).dump_hierarchy_xml()

    async def lock_device(self, serial: str) -> None:
        await self.require(serial).lock_device()

    async def unlock_device(self, serial: str) -> bool:
        return await self.require(serial).unlock_device()


ios_hub = IosHub()


class _PendingAppleLogin:
    def __init__(self, proc: Any, email: str) -> None:
        self.proc = proc
        self.email = email
        self.created_at = time.time()


class IosSignerManager:
    """内置免费 Apple ID 签名与 IPA 侧载管理器（基于 plumesign / claration-Impactor）。"""

    def __init__(self) -> None:
        self._pending: dict[str, _PendingAppleLogin] = {}

    @staticmethod
    def _plume_env() -> dict[str, str]:
        env = dict(os.environ)
        env["RUST_LOG"] = "info"
        return env

    @staticmethod
    async def _read_until_prompt(proc: Any, prompts: tuple[str, ...], timeout: float = 30.0) -> tuple[str, str, Optional[int]]:
        """按字节流非阻塞读取 plumesign 输出，匹配提示语（支持无换行 prompt）或等待进程结束。"""
        buf = ""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if proc.returncode is not None:
                rem = await proc.stdout.read()
                if rem:
                    buf += rem.decode("utf-8", "replace")
                return "exited", buf, proc.returncode
            try:
                chunk = await asyncio.wait_for(proc.stdout.read(512), timeout=0.4)
            except asyncio.TimeoutError:
                if proc.returncode is not None:
                    return "exited", buf, proc.returncode
                continue
            if not chunk:
                rc = await proc.wait()
                return "exited", buf, rc
            buf += chunk.decode("utf-8", "replace")
            low = buf.lower()
            for p in prompts:
                if p in low:
                    return p, buf, None
        return "timeout", buf, proc.returncode

    def _cleanup_expired(self) -> None:
        now = time.time()
        for k, entry in list(self._pending.items()):
            if now - entry.created_at > 300 or entry.proc.returncode is not None:
                if entry.proc.returncode is None:
                    with contextlib.suppress(Exception):
                        entry.proc.kill()
                self._pending.pop(k, None)

    async def list_accounts(self) -> dict[str, Any]:
        plume = _find_tool_binary(("plumesign.exe", "plumesign"))
        if not plume:
            return {"available": False, "accounts": [], "selected": None}
        kwargs: dict[str, Any] = {"env": self._plume_env()}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = await asyncio.create_subprocess_exec(
            plume, "account", "list",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, **kwargs,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=10.0)
        txt = out.decode("utf-8", "replace")
        accounts: list[dict[str, Any]] = []
        selected: Optional[str] = None
        for line in txt.splitlines():
            m = re.search(r"\[(.*?)\]\s+(.*?)\s+(\S+@\S+)(\s+\(selected\))?", line)
            if m:
                email = m.group(3).strip()
                is_sel = bool(m.group(4))
                accounts.append({"name": f"{m.group(1)} {m.group(2)}".strip(), "email": email, "selected": is_sel})
                if is_sel:
                    selected = email
        return {"available": True, "accounts": accounts, "selected": selected, "raw": txt.strip()}

    async def start_login(self, email: str, password: str) -> dict[str, Any]:
        self._cleanup_expired()
        plume = _find_tool_binary(("plumesign.exe", "plumesign"))
        if not plume:
            raise IosBridgeError("未找到签名工具 plumesign.exe，请先点击下载")
        clean_email = email.strip()
        if not clean_email or not password:
            raise IosBridgeError("请输入 Apple ID 邮箱和密码")

        kwargs: dict[str, Any] = {"env": self._plume_env()}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = await asyncio.create_subprocess_exec(
            plume, "account", "login", "-u", clean_email,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            **kwargs,
        )

        # 不把密码放在命令行参数中，等待密码输入提示后再通过 stdin 传入
        state, buf, rc = await self._read_until_prompt(
            proc,
            ("enter password:", "enter the code", "enter 2fa code"),
            timeout=15.0,
        )
        if state == "enter password:":
            proc.stdin.write((password + "\n").encode("utf-8"))
            await proc.stdin.drain()
            state, buf2, rc = await self._read_until_prompt(
                proc,
                ("enter the code", "enter 2fa code"),
                timeout=30.0,
            )
            buf += buf2

        if state in ("enter the code", "enter 2fa code"):
            login_id = uuid.uuid4().hex[:12]
            self._pending[login_id] = _PendingAppleLogin(proc, clean_email)
            can_sms = "type 'sms'" in buf.lower()
            return {
                "ok": True,
                "status": "need_2fa",
                "login_id": login_id,
                "can_sms": can_sms,
                "message": "请在已登录苹果设备上查看 6 位双重验证码，填入下方提交" + ("（也可点「改用短信验证」）" if can_sms else ""),
            }

        if state == "exited" and rc == 0:
            bus.info(f"Apple ID 登录成功: {clean_email}")
            return {"ok": True, "status": "logged_in", "email": clean_email, "message": f"Apple ID 登录成功: {clean_email}"}

        with contextlib.suppress(Exception):
            proc.kill()
        return {"ok": False, "status": "error", "message": f"Apple ID 登录失败: {buf.strip()[-260:]}"}

    async def submit_2fa(self, login_id: str, code: str) -> dict[str, Any]:
        entry = self._pending.get(login_id)
        if entry is None or entry.proc.returncode is not None:
            self._pending.pop(login_id, None)
            raise IosBridgeError("验证码会话已过期或已结束，请重新点击登录")

        val = code.strip()
        if not val:
            raise IosBridgeError("请输入 6 位验证码")
        entry.proc.stdin.write((val + "\n").encode("utf-8"))
        await entry.proc.stdin.drain()

        if val.lower() == "sms":
            state, buf, rc = await self._read_until_prompt(
                entry.proc,
                ("enter the code sent via sms", "enter 2fa code", "enter the code"),
                timeout=20.0,
            )
            if state != "exited" and state != "timeout":
                return {"ok": True, "status": "need_2fa", "login_id": login_id, "message": "已发送短信验证码，请输入收到的 6 位短信验证码"}
            self._pending.pop(login_id, None)
            return {"ok": False, "status": "error", "message": f"短信请求异常: {buf.strip()[-240:]}"}

        state, buf, rc = await self._read_until_prompt(entry.proc, (), timeout=30.0)
        self._pending.pop(login_id, None)
        if state == "exited" and rc == 0:
            bus.info(f"Apple ID 双重验证登录成功: {entry.email}")
            return {"ok": True, "status": "logged_in", "email": entry.email, "message": f"Apple ID 登录成功: {entry.email}"}
        with contextlib.suppress(Exception):
            entry.proc.kill()
        return {"ok": False, "status": "error", "message": f"验证码校验或登录失败: {buf.strip()[-260:]}"}

    async def logout(self) -> dict[str, Any]:
        plume = _find_tool_binary(("plumesign.exe", "plumesign"))
        if not plume:
            return {"ok": True, "message": "未安装签名工具"}
        kwargs: dict[str, Any] = {"env": self._plume_env()}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = await asyncio.create_subprocess_exec(
            plume, "account", "logout",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, **kwargs,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=10.0)
        return {"ok": (proc.returncode == 0), "message": out.decode("utf-8", "replace").strip() or "已退出当前 Apple ID"}

    @staticmethod
    def _format_plumesign_error(txt: str) -> str:
        raw_tail = txt.strip()[-800:]
        low = txt.lower()
        if "maximum number of installed" in low or ("max" in low and "apps" in low):
            return f"免费 Apple ID 同一设备最多同时侧载 3 个应用，请先删除手机上其他自签应用后重试。\n{raw_tail}"
        if "device id" in low and "not found" in low:
            return f"未检测到匹配的 USB iPhone（请确认数据线已连接、已解锁手机并完成「信任此电脑」配对后重试）。\n{raw_tail}"
        if "developer mode" in low:
            return f"请先在手机「设置 -> 隐私与安全性 -> 开发者模式」开启开发者模式并重启手机后重试。\n{raw_tail}"
        if "no account selected" in low or "login" in low:
            return f"Apple ID 会话失效，请重新登录 Apple ID。\n{raw_tail}"
        return f"签名安装失败: {raw_tail}"

    async def _run_plume_cmd(self, cmd: list[str], timeout: float = 180.0) -> tuple[int, str]:
        kwargs: dict[str, Any] = {"env": self._plume_env()}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            **kwargs,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError as e:
            with contextlib.suppress(Exception):
                proc.kill()
            raise IosBridgeError("签名与安装超时（超过 180 秒），请检查网络与 USB 连接") from e
        return (proc.returncode if proc.returncode is not None else -1), out.decode("utf-8", "replace")

    async def sign_and_install_wda(self, udid: str, ipa_path: str = "", custom_bundle_id: str = "") -> dict[str, Any]:
        plume = _find_tool_binary(("plumesign.exe", "plumesign"))
        if not plume:
            raise IosBridgeError("未找到 plumesign.exe，请先点击下载")
        ipa = ipa_path.strip() or _find_ios_asset("WebDriverAgentRunner.ipa") or ""
        if not ipa or not Path(ipa).is_file():
            dl = await download_wda_ipa()
            ipa = str(dl["path"])

        accts = await self.list_accounts()
        if not accts.get("selected"):
            raise IosBridgeError("请先在下方登录 Apple ID（免费个人账号即可），再执行签名安装")

        apple_udid = await _resolve_apple_udid(udid)
        mux_id = await _resolve_usbmuxd_device_id(udid)
        candidates: list[str] = []
        for cand in ([mux_id, apple_udid] if mux_id else [apple_udid]):
            if cand and cand not in candidates:
                candidates.append(cand)

        xctest_prefixes = _find_xctest_prefixes(ipa)
        stage_dir_obj: Optional[tempfile.TemporaryDirectory] = None
        try:
            install_ipa = ipa
            if xctest_prefixes:
                stage_dir_obj = tempfile.TemporaryDirectory(prefix="narci_wda_sign_")
                stage_root = Path(stage_dir_obj.name)
                stage1_ipa = stage_root / "stage1.ipa"
                stage1_signed = stage_root / "stage1_signed.ipa"
                stage2_ipa = stage_root / "stage2.ipa"
                _build_xctest_pass1_ipa(ipa, stage1_ipa, xctest_prefixes)

                p1_cmd = [
                    plume, "sign",
                    "-p", str(stage1_ipa),
                    "--apple-id",
                    "-o", str(stage1_signed),
                ]
                if custom_bundle_id.strip():
                    p1_cmd += ["--custom-identifier", custom_bundle_id.strip()]
                rc1, txt1 = await self._run_plume_cmd(p1_cmd, timeout=180.0)
                if rc1 != 0 or not stage1_signed.is_file():
                    raise IosBridgeError(self._format_plumesign_error(txt1))
                _build_xctest_pass2_ipa(ipa, str(stage1_signed), stage2_ipa, xctest_prefixes)
                install_ipa = str(stage2_ipa)

            def _ok_result(dev_id: str) -> dict[str, Any]:
                bus.info(f"WDA 免费签名安装成功 -> iPhone ({apple_udid}, id={dev_id})")
                return {
                    "ok": True,
                    "udid": apple_udid,
                    "device_id": dev_id,
                    "ipa": ipa,
                    "xctest_signed": bool(xctest_prefixes),
                    "message": "WDA 已签名并安装到手机（含 .xctest 测试包）！请打开手机「设置 -> 通用 -> VPN与设备管理」信任证书，确认「开发者模式」已开启，即可点「USB 转发并接入」。",
                }

            last_txt = ""
            for idx, cand_udid in enumerate(candidates):
                cmd = [
                    plume, "sign",
                    "-p", install_ipa,
                    "--apple-id",
                    "--register-and-install",
                    "--udid", cand_udid,
                ]
                if custom_bundle_id.strip():
                    cmd += ["--custom-identifier", custom_bundle_id.strip()]

                rc, last_txt = await self._run_plume_cmd(cmd, timeout=180.0)
                if rc == 0:
                    return _ok_result(cand_udid)

                low_cand = last_txt.lower()
                # plumesign v2.7.3 on Windows 比对设备 UDID 时因连字符差异可能误判未注册并触发 Error 35：改为离线出包再通过 plumesign device 安装
                if "already exists on this team" in low_cand or "developer api error 35" in low_cand:
                    if stage_dir_obj is None:
                        stage_dir_obj = tempfile.TemporaryDirectory(prefix="narci_wda_sign_")
                    signed_out = Path(stage_dir_obj.name) / "final_signed.ipa"
                    s_cmd = [
                        plume, "sign",
                        "-p", install_ipa,
                        "--apple-id",
                        "-o", str(signed_out),
                    ]
                    if custom_bundle_id.strip():
                        s_cmd += ["--custom-identifier", custom_bundle_id.strip()]
                    rc_s, txt_s = await self._run_plume_cmd(s_cmd, timeout=180.0)
                    if rc_s != 0 or not signed_out.is_file():
                        last_txt = txt_s
                        break
                    rc_i, txt_i = await self._run_plume_cmd(
                        [plume, "device", "-u", cand_udid, "-i", str(signed_out)],
                        timeout=180.0,
                    )
                    if rc_i == 0:
                        return _ok_result(cand_udid)
                    last_txt = txt_i
                    break

                if "device id" in low_cand and "not found" in low_cand and idx + 1 < len(candidates):
                    continue
                break

            raise IosBridgeError(self._format_plumesign_error(last_txt))
        finally:
            if stage_dir_obj is not None:
                stage_dir_obj.cleanup()

    async def close_all(self) -> None:
        for entry in list(self._pending.values()):
            with contextlib.suppress(Exception):
                entry.proc.kill()
        self._pending.clear()


ios_signer = IosSignerManager()
