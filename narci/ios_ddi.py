"""纯 Python iOS 17/18+ 个性化开发者磁盘镜像 (Personalized DDI) 签名与挂载器。

当 Windows 缺少 Apple Root CA 导致 go-ios 访问 https://gs.apple.com/TSS/controller?action=2
报 ``x509: certificate signed by unknown authority`` 时，本模块使用内置 ``assets/apple_roots.pem``
向 Apple TSS 申请个性化 ApImg4Ticket 并通过 usbmuxd / mobile_image_mounter 完成挂载。
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import plistlib
import re
import socket
import ssl
import struct
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any, Optional

import httpx

from .config import BASE_DIR

TSS_URL = "https://gs.apple.com/TSS/controller?action=2"


def default_ca_bundle() -> Path:
    return BASE_DIR / "assets" / "apple_roots.pem"


def find_restore_dir(base_dir: Path) -> Optional[Path]:
    """定位包含 BuildManifest.plist 的 Restore 目录（优先最新修改目录）。"""
    if (base_dir / "BuildManifest.plist").is_file():
        return base_dir
    if not base_dir.is_dir():
        return None
    cands = [p.parent for p in base_dir.rglob("BuildManifest.plist") if p.is_file()]
    if not cands:
        return None
    cands.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return cands[0]


def _lockdown_dirs() -> list[Path]:
    if sys.platform == "win32":
        pd = Path(os.environ.get("ALLUSERSPROFILE") or os.environ.get("ProgramData") or r"C:\ProgramData")
        return [pd / "Apple" / "Lockdown"]
    if sys.platform == "darwin":
        return [Path("/var/db/lockdown")]
    return [Path("/var/lib/lockdown")]


def find_pairing_records(udid: str) -> list[dict[str, Any]]:
    """从本机 Apple Lockdown 目录读取匹配该设备的所有配对记录（按修改时间从新到旧排序）。"""
    clean = str(udid or "").strip()
    variants = [clean]
    if re.fullmatch(r"[0-9A-Fa-f]{24}", clean):
        variants.append(f"{clean[:8]}-{clean[8:]}")
    elif re.fullmatch(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}", clean):
        variants.append(f"{clean[:8]}{clean[9:]}")

    target_hex = re.sub(r"-", "", clean).lower()
    seen_paths: set[str] = set()
    cand_paths: list[Path] = []
    for d in _lockdown_dirs():
        if not d.is_dir():
            continue
        for name in variants:
            cand = d / f"{name}.plist"
            if cand.is_file():
                rp = str(cand.resolve())
                if rp not in seen_paths:
                    seen_paths.add(rp)
                    cand_paths.append(cand)
        for cand in d.glob("*.plist"):
            if re.sub(r"-", "", cand.stem).lower() == target_hex:
                rp = str(cand.resolve())
                if rp not in seen_paths:
                    seen_paths.add(rp)
                    cand_paths.append(cand)

    cand_paths.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    records: list[dict[str, Any]] = []
    for p in cand_paths:
        with contextlib.suppress(Exception):
            with p.open("rb") as f:
                data = plistlib.load(f)
            if isinstance(data, dict) and data.get("HostCertificate"):
                records.append(data)
    return records


def find_pairing_record(udid: str) -> dict[str, Any]:
    """从本机 Apple Lockdown 目录读取最新配对记录。"""
    records = find_pairing_records(udid)
    if records:
        return records[0]
    raise RuntimeError(f"未找到设备 {str(udid or '').strip()} 的配对记录（请先信任配对）")


def _open_usbmuxd_socket(timeout: float = 15.0) -> socket.socket:
    env_addr = (os.environ.get("USBMUXD_SOCKET_ADDRESS") or "").strip()
    sock: Optional[socket.socket] = None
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
        raise RuntimeError("当前平台不支持 usbmuxd socket")
    sock.settimeout(timeout)
    return sock


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise RuntimeError(f"socket 连接提前关闭（期望 {n} 字节，仅收到 {len(buf)} 字节）")
        buf.extend(chunk)
    return bytes(buf)


def _usbmuxd_connect(device_id: int, port: int, timeout: float = 15.0) -> socket.socket:
    sock = _open_usbmuxd_socket(timeout=timeout)
    try:
        body = plistlib.dumps({
            "MessageType": "Connect",
            "DeviceID": int(device_id),
            "PortNumber": socket.htons(int(port)),
            "ClientVersionString": "narciFarm",
            "ProgName": "narciFarm",
        })
        sock.sendall(struct.pack("<IIII", 16 + len(body), 1, 8, 1) + body)
        hdr = _recv_exact(sock, 16)
        total_len, _ver, _msg, _tag = struct.unpack("<IIII", hdr)
        payload = _recv_exact(sock, max(0, total_len - 16))
        resp = plistlib.loads(payload)
        num = resp.get("Number") if isinstance(resp, dict) else None
        if num != 0:
            raise RuntimeError(f"usbmuxd Connect 端口 {port} 失败: {resp}")
        return sock
    except Exception:
        with contextlib.suppress(Exception):
            sock.close()
        raise


def _plist_send(sock: socket.socket, obj: dict[str, Any]) -> None:
    body = plistlib.dumps(obj, fmt=plistlib.FMT_XML)
    sock.sendall(struct.pack(">I", len(body)) + body)


def _plist_recv(sock: socket.socket) -> dict[str, Any]:
    raw_len = _recv_exact(sock, 4)
    (length,) = struct.unpack(">I", raw_len)
    if length <= 0 or length > 16 * 1024 * 1024:
        raise RuntimeError(f"无效 plist 帧长度: {length}")
    data = plistlib.loads(_recv_exact(sock, length))
    if not isinstance(data, dict):
        raise RuntimeError(f"期望 plist dict，收到: {type(data).__name__}")
    return data


def _wrap_device_tls(sock: socket.socket, pair_record: dict[str, Any]) -> ssl.SSLSocket:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    # OpenSSL 3.x 默认拒绝 Apple Lockdown 使用的 SHA-1 HostCertificate，必须放宽 @SECLEVEL=0
    ctx.set_ciphers("ALL:@SECLEVEL=0")

    cert_bytes = pair_record["HostCertificate"]
    key_bytes = pair_record["HostPrivateKey"]
    cert_path = ""
    key_path = ""
    try:
        with tempfile.NamedTemporaryFile("wb", suffix=".pem", delete=False) as cf:
            cf.write(cert_bytes)
            cert_path = cf.name
        with tempfile.NamedTemporaryFile("wb", suffix=".pem", delete=False) as kf:
            kf.write(key_bytes)
            key_path = kf.name
        ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
    finally:
        for p in (cert_path, key_path):
            if p:
                with contextlib.suppress(OSError):
                    os.unlink(p)

    return ctx.wrap_socket(sock, server_side=False)


def _open_lockdown_session(
    device_id: int,
    pair_records: list[dict[str, Any]],
    timeout: float = 10.0,
) -> tuple[socket.socket, dict[str, Any], str, dict[str, Any]]:
    """依次尝试最新配对记录建立 lockdownd 会话并升级 TLS。"""
    last_err: Optional[Exception] = None
    for rec in pair_records:
        lock_sock: socket.socket = _usbmuxd_connect(device_id, 62078, timeout=timeout)
        try:
            _plist_send(lock_sock, {
                "Request": "StartSession",
                "HostID": rec["HostID"],
                "SystemBUID": rec["SystemBUID"],
            })
            sess_resp = _plist_recv(lock_sock)
            if sess_resp.get("Error"):
                raise RuntimeError(f"lockdownd StartSession 失败: {sess_resp.get('Error')}")
            session_id = str(sess_resp.get("SessionID") or "")
            if sess_resp.get("EnableSessionSSL"):
                lock_sock = _wrap_device_tls(lock_sock, rec)
            return lock_sock, sess_resp, session_id, rec
        except Exception as e:
            last_err = e
            with contextlib.suppress(Exception):
                lock_sock.close()
    raise RuntimeError(str(last_err or "lockdownd StartSession 失败"))


def read_device_info_sync(udid: str, device_id: int, timeout: float = 6.0) -> dict[str, Any]:
    """直连 usbmuxd + lockdownd GetValue 读取设备信息（约 100ms，不触发 instruments 服务）。"""
    records = find_pairing_records(udid)
    if not records:
        raise RuntimeError(f"InvalidHostID: 未找到设备 {str(udid or '').strip()} 的配对记录")
    lock_sock, _sess_resp, session_id, _rec = _open_lockdown_session(device_id, records, timeout=timeout)
    try:
        _plist_send(lock_sock, {"Request": "GetValue"})
        val_resp = _plist_recv(lock_sock)
        if val_resp.get("Error"):
            raise RuntimeError(f"lockdownd GetValue 失败: {val_resp.get('Error')}")
        val = val_resp.get("Value")
        if not isinstance(val, dict):
            raise RuntimeError(f"lockdownd GetValue 返回空设备信息: {val_resp}")
        return val
    finally:
        if session_id:
            with contextlib.suppress(Exception):
                _plist_send(lock_sock, {"Request": "StopSession", "SessionID": session_id})
        with contextlib.suppress(Exception):
            lock_sock.close()


def _connect_image_mounter(device_id: int, pair_record: Any) -> tuple[socket.socket, int]:
    """经 lockdownd 握手并启动 com.apple.mobile.mobile_image_mounter 服务。"""
    records = pair_record if isinstance(pair_record, list) else [pair_record]
    lock_sock, _sess_resp, session_id, matched_rec = _open_lockdown_session(device_id, records, timeout=15.0)
    try:
        _plist_send(lock_sock, {"Request": "GetValue", "Key": "UniqueChipID"})
        val_resp = _plist_recv(lock_sock)
        ecid = int(val_resp.get("Value") or 0)
        if not ecid:
            raise RuntimeError(f"未能读取设备 ECID: {val_resp}")

        _plist_send(lock_sock, {
            "Request": "StartService",
            "Service": "com.apple.mobile.mobile_image_mounter",
        })
        svc_resp = _plist_recv(lock_sock)
        if svc_resp.get("Error") or not svc_resp.get("Port"):
            raise RuntimeError(f"启动 mobile_image_mounter 失败: {svc_resp}")
        svc_port = int(svc_resp["Port"])
        enable_svc_ssl = bool(svc_resp.get("EnableServiceSSL", False))
    finally:
        if session_id:
            with contextlib.suppress(Exception):
                _plist_send(lock_sock, {"Request": "StopSession", "SessionID": session_id})
        with contextlib.suppress(Exception):
            lock_sock.close()

    svc_sock: socket.socket = _usbmuxd_connect(device_id, svc_port, timeout=60.0)
    try:
        if enable_svc_ssl:
            svc_sock = _wrap_device_tls(svc_sock, matched_rec)
        return svc_sock, ecid
    except Exception:
        with contextlib.suppress(Exception):
            svc_sock.close()
        raise


def _hex_to_int(val: Any) -> int:
    if isinstance(val, int):
        return val
    return int(str(val or "0").strip(), 0)


def _find_identity(manifest: dict[str, Any], board_id: int, chip_id: int) -> dict[str, Any]:
    for ident in manifest.get("BuildIdentities") or []:
        if not isinstance(ident, dict):
            continue
        if _hex_to_int(ident.get("ApBoardID")) == board_id and _hex_to_int(ident.get("ApChipID")) == chip_id:
            return ident
    raise RuntimeError(f"BuildManifest.plist 中未找到匹配芯片的镜像项 (BoardId={board_id}, ChipID={chip_id})")


def apply_restore_request_rules(entry: dict[str, Any], tss_params: dict[str, Any], rules: list[dict[str, Any]]) -> None:
    """按 RestoreRequestRules 计算并填充 TSS manifest 条目的 EPRO / ESEC 标志。"""
    cond_map = {
        "ApRawProductionMode": "ApProductionMode",
        "ApCurrentProductionMode": "ApProductionMode",
        "ApRawSecurityMode": "ApSecurityMode",
        "ApRequiresImage4": "ApSupportsImg4",
        "ApDemotionPolicyOverride": "DemotionPolicy",
        "ApInRomDFU": "ApInRomDFU",
    }
    for rule in rules or []:
        if not isinstance(rule, dict):
            continue
        conds = rule.get("Conditions") or {}
        actions = rule.get("Actions") or {}
        matched = True
        for k, want in conds.items():
            param_key = cond_map.get(k)
            if not param_key or param_key not in tss_params or tss_params[param_key] != want:
                matched = False
                break
        if not matched:
            continue
        for k, v in actions.items():
            # 255 为 Apple 清单中的“保持原样”哨兵值
            if isinstance(v, int) and not isinstance(v, bool) and v == 255:
                continue
            entry[k] = v


def parse_tss_response(raw_text: str) -> bytes:
    """解析 Apple TSS controller 响应并返回 ApImg4Ticket 字节流。"""
    status: Optional[int] = None
    message = ""
    req_str = ""
    for part in str(raw_text or "").split("&"):
        k, _, v = part.partition("=")
        if k == "STATUS":
            status = int(v)
        elif k == "MESSAGE":
            message = v
        elif k == "REQUEST_STRING":
            req_str = v

    if status is None:
        raise RuntimeError(f"Apple TSS 响应格式异常: {raw_text[:200]}")
    if status != 0:
        raise RuntimeError(f"Apple TSS 拒绝签发签名 (STATUS={status}): {message}")
    ticket = plistlib.loads(req_str.encode("utf-8"))
    if not isinstance(ticket, dict) or not isinstance(ticket.get("ApImg4Ticket"), (bytes, bytearray)):
        raise RuntimeError("Apple TSS 响应中缺少 ApImg4Ticket")
    return bytes(ticket["ApImg4Ticket"])


def request_tss_signature(
    identity: dict[str, Any],
    identifiers: dict[str, Any],
    nonce: bytes,
    ecid: int,
    ca_bundle: Optional[Path] = None,
) -> bytes:
    """使用 Apple 官方根证书校验 HTTPS，向 gs.apple.com/TSS 申请 Personalized DDI 签名票据。"""
    manifest_map = identity.get("Manifest") or {}
    loadable = manifest_map.get("LoadableTrustCache") or {}
    rules = ((loadable.get("Info") or {}).get("RestoreRequestRules")) or []

    params: dict[str, Any] = {
        "@ApImg4Ticket": True,
        "@BBTicket": True,
        "@HostPlatformInfo": "mac",
        "@VersionInfo": "libauthinstall-1104.0.9",
        "@UUID": str(uuid.uuid4()),
        "ApBoardID": int(identifiers["BoardId"]),
        "ApChipID": int(identifiers["ChipID"]),
        "ApECID": int(ecid),
        "ApNonce": bytes(nonce),
        "ApProductionMode": True,
        "ApSecurityDomain": int(identifiers["SecurityDomain"]),
        "ApSecurityMode": True,
        "SepNonce": b"\x00" * 20,
        "UID_MODE": False,
    }
    tss_params = {
        "ApProductionMode": True,
        "ApSecurityMode": True,
        "ApSupportsImg4": True,
    }

    for key, entry in manifest_map.items():
        if not isinstance(entry, dict) or not entry.get("Trusted"):
            continue
        ep: dict[str, Any] = {
            "Digest": entry["Digest"],
            "Trusted": True,
        }
        if entry.get("EPRO") is not None:
            ep["EPRO"] = bool(entry["EPRO"])
        if entry.get("ESEC") is not None:
            ep["ESEC"] = bool(entry["ESEC"])
        apply_restore_request_rules(ep, tss_params, rules)
        if key in ("PersonalizedDMG", "PersonalizedDmg"):
            ep["Name"] = entry.get("Name") or "DeveloperDiskImage"
        params[key] = ep

    for k, v in identifiers.items():
        if str(k).startswith("Ap,"):
            params[k] = v

    payload = plistlib.dumps(params, fmt=plistlib.FMT_XML)
    ca = ca_bundle or default_ca_bundle()
    verify_ctx: Any = True
    if ca.is_file():
        verify_ctx = ssl.create_default_context(cafile=str(ca))

    with httpx.Client(verify=verify_ctx, timeout=60.0) as client:
        resp = client.post(TSS_URL, content=payload, headers={"Content-Type": "text/xml; charset=utf-8"})
        if resp.status_code != 200:
            raise RuntimeError(f"Apple TSS HTTP {resp.status_code}: {resp.text[:200]}")
        return parse_tss_response(resp.text)


def _sha384_file(path: Path) -> bytes:
    h = hashlib.sha384()
    with path.open("rb") as f:
        while True:
            chunk = f.read(256 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.digest()


def mount_personalized_ddi_sync(
    udid: str,
    ddi_base_or_restore: Path,
    device_id: int,
    ca_bundle: Optional[Path] = None,
) -> dict[str, Any]:
    """同步完成 Personalized DDI 查询/TSS 签发/上传并挂载到真机。"""
    restore_dir = find_restore_dir(Path(ddi_base_or_restore))
    if restore_dir is None:
        raise RuntimeError(f"在 {ddi_base_or_restore} 下未找到 BuildManifest.plist")

    pair_records = find_pairing_records(udid)
    if not pair_records:
        raise RuntimeError(f"未找到设备 {udid} 的配对记录（请先信任配对）")
    with (restore_dir / "BuildManifest.plist").open("rb") as f:
        manifest = plistlib.load(f)

    svc_sock, ecid = _connect_image_mounter(device_id, pair_records)
    try:
        # 1. 若手机已挂载个性化镜像直接返回成功
        _plist_send(svc_sock, {"Command": "LookupImage", "ImageType": "Personalized"})
        lookup_resp = _plist_recv(svc_sock)
        if lookup_resp.get("ImageSignature"):
            return {"ok": True, "already_mounted": True, "message": "开发者镜像 (DDI) 已挂载就绪"}

        # 2. 查询设备硬件标识并匹配镜像 DMG 与 TrustCache
        _plist_send(svc_sock, {
            "Command": "QueryPersonalizationIdentifiers",
            "PersonalizedImageType": "DeveloperDiskImage",
        })
        id_resp = _plist_recv(svc_sock)
        identifiers = id_resp.get("PersonalizationIdentifiers")
        if not isinstance(identifiers, dict):
            raise RuntimeError(f"QueryPersonalizationIdentifiers 失败: {id_resp}")

        identity = _find_identity(manifest, int(identifiers["BoardId"]), int(identifiers["ChipID"]))
        manifest_map = identity.get("Manifest") or {}
        dmg_entry = manifest_map.get("PersonalizedDMG") or manifest_map.get("PersonalizedDmg") or {}
        tc_entry = manifest_map.get("LoadableTrustCache") or {}
        dmg_rel = str((dmg_entry.get("Info") or {}).get("Path") or "")
        tc_rel = str((tc_entry.get("Info") or {}).get("Path") or "")
        dmg_path = restore_dir / dmg_rel
        tc_path = restore_dir / tc_rel
        if not dmg_path.is_file() or not tc_path.is_file():
            raise RuntimeError(f"DDI 镜像文件不完整: {dmg_path} / {tc_path}")

        # 3. 尝试复用设备端已缓存的个性化签名清单；未命中时关闭重连后再向 Apple TSS 申请
        digest = _sha384_file(dmg_path)
        _plist_send(svc_sock, {
            "Command": "QueryPersonalizationManifest",
            "PersonalizedImageType": "DeveloperDiskImage",
            "ImageType": "DeveloperDiskImage",
            "ImageSignature": digest,
        })
        man_resp = _plist_recv(svc_sock)
        signature = man_resp.get("ImageSignature")
        if not isinstance(signature, (bytes, bytearray)):
            with contextlib.suppress(Exception):
                svc_sock.close()
            svc_sock, ecid = _connect_image_mounter(device_id, pair_records)
            _plist_send(svc_sock, {
                "Command": "QueryNonce",
                "HostProcessName": "CoreDeviceService",
                "PersonalizedImageType": "DeveloperDiskImage",
            })
            nonce_resp = _plist_recv(svc_sock)
            nonce = nonce_resp.get("PersonalizationNonce")
            if not isinstance(nonce, (bytes, bytearray)):
                raise RuntimeError(f"QueryNonce 失败: {nonce_resp}")
            signature = request_tss_signature(identity, identifiers, bytes(nonce), ecid, ca_bundle=ca_bundle)

        # 4. 流式上传 DMG 并挂载
        img_size = dmg_path.stat().st_size
        _plist_send(svc_sock, {
            "Command": "ReceiveBytes",
            "ImageSignature": bytes(signature),
            "ImageSize": int(img_size),
            "ImageType": "Personalized",
        })
        ack = _plist_recv(svc_sock)
        if ack.get("Error") or ack.get("Status") != "ReceiveBytesAck":
            err_code = str(ack.get("Error") or ack)
            if "devicelocked" in err_code.lower():
                raise RuntimeError("DeviceLocked: 手机处于锁屏状态，请先解锁 iPhone 屏幕后重试")
            raise RuntimeError(f"ReceiveBytes 被设备拒绝: {ack}")

        with dmg_path.open("rb") as f:
            while True:
                buf = f.read(65536)
                if not buf:
                    break
                svc_sock.sendall(buf)

        up_resp = _plist_recv(svc_sock)
        if up_resp.get("Error") or up_resp.get("Status") != "Complete":
            raise RuntimeError(f"上传 DDI 失败: {up_resp}")

        trust_cache = tc_path.read_bytes()
        _plist_send(svc_sock, {
            "Command": "MountImage",
            "ImageSignature": bytes(signature),
            "ImageType": "Personalized",
            "ImageTrustCache": trust_cache,
        })
        mount_resp = _plist_recv(svc_sock)
        if mount_resp.get("Error") or mount_resp.get("Status") != "Complete":
            detail = mount_resp.get("DetailedError") or mount_resp.get("Error") or mount_resp
            raise RuntimeError(f"MountImage 失败: {detail}")

        with contextlib.suppress(Exception):
            _plist_send(svc_sock, {"Command": "Hangup"})
        return {"ok": True, "message": "开发者镜像 (DDI) 已挂载就绪 (内置 Apple TSS 通道)"}
    finally:
        with contextlib.suppress(Exception):
            svc_sock.close()
