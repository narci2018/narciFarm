"""adb 异步控制面：设备发现 / shell / 输入注入 / 文件 / 端口转发 / 截屏。

控制面与投屏面解耦：所有批量操作、场景步骤都走 adb，无需投屏在线。
"""
import asyncio
import contextlib
import ipaddress
import re
import shlex
import socket
import subprocess
import sys
import time
import weakref
import xml.etree.ElementTree as ET
from typing import Optional

from .config import ADB_PATH
from .events import bus
from .ios_bridge import IosBridgeError, ios_hub
from .mobile_agent import MobileAgentError, mobile_hub

# 无控制台 exe 中 spawn 控制台子进程(adb)会弹出黑窗，必须加 CREATE_NO_WINDOW
CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


class AdbError(Exception):
    pass


async def _call_mobile(coro):
    try:
        return await coro
    except MobileAgentError as e:
        raise AdbError(str(e)) from e


async def _call_ios(coro):
    try:
        return await coro
    except IosBridgeError as e:
        raise AdbError(str(e)) from e


async def _run(args: list[str], timeout: float = 20, device: Optional[str] = None,
               input_data: Optional[bytes] = None) -> tuple[int, bytes, bytes]:
    cmd = [ADB_PATH]
    if device:
        cmd += ["-s", device]
    cmd += args
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.PIPE if input_data is not None else asyncio.subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
        )
    except FileNotFoundError:
        raise AdbError(f"找不到 adb: {ADB_PATH}（可用环境变量 NARCI_ADB 指定路径）")
    try:
        out, err = await asyncio.wait_for(proc.communicate(input=input_data), timeout)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        raise AdbError(f"adb 命令超时({timeout}s): {' '.join(args[:4])}...")
    return proc.returncode or 0, out, err


_INJECT_DENIED_MARKS = ("INJECT_EVENTS", "SecurityException")
_ADB_DAEMON_ERR_MARKS = (
    "cannot connect to daemon",
    "failed to start daemon",
    "could not read ok from adb server",
    "protocol fault",
    "daemon still not running",
)
_daemon_locks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_last_daemon_restart_at: float = 0.0


def _get_daemon_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _daemon_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _daemon_locks[loop] = lock
    return lock


async def ensure_server(force_restart: bool = False) -> bool:
    """串行预热或重启 5037 端口 ADB 守护进程，防止并发拉起或死锁报错。"""
    global _last_daemon_restart_at
    async with _get_daemon_lock():
        if force_restart and time.time() - _last_daemon_restart_at >= 2.0:
            with contextlib.suppress(AdbError):
                await _run(["kill-server"], timeout=8)
            await asyncio.sleep(0.4)
            _last_daemon_restart_at = time.time()
        rc, _out, _err = await _run(["start-server"], timeout=15)
        return rc == 0


def _friendly_adb_error(args: list[str], err_text: str) -> str:
    if any(m in err_text for m in _INJECT_DENIED_MARKS) and any(
            a in " ".join(args) for a in ("input", "keyevent")):
        return ("设备拒绝了输入注入（厂商安全限制）。"
                "小米/红米: 开发者选项 → 开启「USB 调试（安全设置）」后重插 USB；"
                "vivo: 「USB 模拟点击」；OPPO 类似。开启后 narciFarm 两条注入路径均会生效。")
    return err_text


def _decode_bytes(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("gb18030", "replace")


async def _run_ok(args: list[str], timeout: float = 20, device: Optional[str] = None) -> bytes:
    rc, out, err = await _run(args, timeout, device)
    if rc != 0:
        combined = (_decode_bytes(err) + " " + _decode_bytes(out)).lower()
        if args and args[0] not in ("kill-server", "start-server") and any(m in combined for m in _ADB_DAEMON_ERR_MARKS):
            bus.warn("检测到 ADB 服务(5037)异常，正在自动重启 adb server 并重试...")
            with contextlib.suppress(Exception):
                await ensure_server(force_restart=True)
            rc, out, err = await _run(args, timeout, device)
    if rc != 0:
        err_text = _decode_bytes(err).strip()[:300]
        if rc != 0 and not err_text:
            raise AdbError(f"adb {' '.join(args[:3])} 失败(rc={rc})（无错误输出）")
        raise AdbError(f"adb {' '.join(args[:3])} 失败(rc={rc}): {_friendly_adb_error(args, err_text)}")
    return out


def server_available() -> bool:
    import os
    return os.path.exists(ADB_PATH)


# ---------- 设备发现 ----------

_LINE_RE = re.compile(r"^(\S+)\s+(device|offline|unauthorized|recovery|sideload)\b\s*(.*)$")


def parse_devices_list(text: str) -> list[dict]:
    devices = []
    for line in text.splitlines():
        line = line.strip()
        m = _LINE_RE.match(line)
        if not m:
            continue
        serial, state, props = m.group(1), m.group(2), m.group(3)
        info = {"serial": serial, "state": state, "model": "", "product": "", "device": "", "transport_id": ""}
        for kv in props.split():
            if ":" in kv:
                k, _, v = kv.partition(":")
                if k in info:
                    info[k] = v
        if info["model"]:
            info["model"] = info["model"].replace("_", " ")
        devices.append(info)
    return devices


async def list_devices() -> list[dict]:
    mobile_devs = mobile_hub.list_devices()
    ios_devs = ios_hub.list_devices()
    try:
        out = await _run_ok(["devices", "-l"], timeout=10)
        adb_devs = parse_devices_list(_decode_bytes(out))
    except AdbError:
        if mobile_devs or ios_devs:
            return mobile_devs + ios_devs
        raise
    return adb_devs + mobile_devs + ios_devs


async def connect(serial: str) -> str:
    out = await _run_ok(["connect", serial], timeout=10)
    return _decode_bytes(out).strip()


async def disconnect(serial: str) -> str:
    rc, out, _ = await _run(["disconnect", serial], timeout=10)
    return _decode_bytes(out).strip() or f"rc={rc}"


def get_local_ipv4s() -> set[str]:
    """返回本机自身所有 IPv4 地址（含回环与各网卡 IP），用于扫描排重。"""
    ips: set[str] = {"127.0.0.1"}
    for probe_host in ("223.5.5.5", "8.8.8.8"):
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect((probe_host, 80))
            ip = s.getsockname()[0]
            if ip:
                ips.add(ip)
                break
        except OSError:
            pass
        finally:
            if s is not None:
                with contextlib.suppress(OSError):
                    s.close()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            if info[4][0]:
                ips.add(info[4][0])
    except OSError:
        pass
    return ips


def detect_local_cidrs(max_cidrs: int = 6) -> list[str]:
    """自动探测本机处于激活状态的局域网 IPv4 /24 网段（主路由网卡优先）。"""
    candidates: list[str] = []

    # 1) 非阻塞 UDP connect 探测默认出口网卡 IP（不实际发包）
    for probe_host in ("223.5.5.5", "8.8.8.8"):
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect((probe_host, 80))
            ip = s.getsockname()[0]
            if ip:
                candidates.append(ip)
                break
        except OSError:
            pass
        finally:
            if s is not None:
                with contextlib.suppress(OSError):
                    s.close()

    # 2) 枚举主机所有 IPv4 地址，补充双网卡/Wi-Fi/有线场景
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = info[4][0]
            if addr:
                candidates.append(addr)
    except OSError:
        pass

    primary = candidates[0] if candidates else None
    seen: list[str] = []
    seen_set: set[str] = set()

    def _sort_key(ip_str: str) -> tuple[int, int, str]:
        try:
            obj = ipaddress.ip_address(ip_str)
        except ValueError:
            return (9, 9, ip_str)
        if ip_str == primary:
            return (0, 0, ip_str)
        if ip_str.startswith("192.168."):
            return (1, 0, ip_str)
        if isinstance(obj, ipaddress.IPv4Address) and obj.is_private:
            return (2, 0, ip_str)
        return (3, 0, ip_str)

    for ip_str in sorted(set(candidates), key=_sort_key):
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if not isinstance(ip_obj, ipaddress.IPv4Address):
            continue
        if ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_unspecified:
            continue
        if not ip_obj.is_private:
            continue
        cidr = str(ipaddress.ip_network(f"{ip_str}/24", strict=False))
        if cidr not in seen_set:
            seen_set.add(cidr)
            seen.append(cidr)
            if len(seen) >= max_cidrs:
                break

    return seen or ["192.168.1.0/24"]


_MDNS_ENDPOINT_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3}:\d{2,5})\b")


async def discover_mdns_targets(timeout: float = 3.0) -> list[str]:
    """查询 `adb mdns services`，发现已开启 mDNS（含 Android 无线调试）的目标地址。"""
    targets: list[str] = []
    seen: set[str] = set()
    try:
        rc, out, _ = await _run(["mdns", "services"], timeout=timeout)
    except AdbError:
        return targets
    if rc != 0:
        return targets
    for line in out.decode("utf-8", "replace").splitlines():
        if "_adb" not in line:
            continue
        m = _MDNS_ENDPOINT_RE.search(line)
        if not m:
            continue
        ep = m.group(1)
        ip_part = ep.partition(":")[0]
        try:
            ip_obj = ipaddress.ip_address(ip_part)
        except ValueError:
            continue
        if ip_obj.is_loopback or ip_obj.is_link_local:
            continue
        if ep not in seen:
            seen.add(ep)
            targets.append(ep)
    return targets


_INET_IPV4_RE = re.compile(r"\binet\s+(\d{1,3}(?:\.\d{1,3}){3})(?:/\d+)?\b")
_ROUTE_SRC_RE = re.compile(r"\bsrc\s+(\d{1,3}(?:\.\d{1,3}){3})\b")


def _extract_valid_lan_ip(text: str, pattern: re.Pattern) -> Optional[str]:
    for m in pattern.finditer(text):
        ip_str = m.group(1)
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if isinstance(ip_obj, ipaddress.IPv4Address) and not ip_obj.is_loopback and not ip_obj.is_link_local:
            return ip_str
    return None


async def get_device_wlan_ip(serial: str) -> Optional[str]:
    """查询已连接设备的 Wi-Fi IPv4 地址（优先 wlan0，回退 ip route）。"""
    for cmd in (
        ["shell", "ip", "-o", "-4", "addr", "show", "wlan0"],
        ["shell", "ip", "route"],
        ["shell", "ip", "-o", "-4", "addr", "show"],
    ):
        try:
            rc, out, _ = await _run(cmd, device=serial, timeout=8)
        except AdbError:
            continue
        if rc != 0:
            continue
        text = out.decode("utf-8", "replace")
        pat = _ROUTE_SRC_RE if cmd[1:] == ["ip", "route"] else _INET_IPV4_RE
        ip = _extract_valid_lan_ip(text, pat)
        if ip:
            return ip
    return None


async def enable_tcpip(serial: str, port: int = 5555) -> str:
    """对已连接设备开启 TCP/IP ADB 监听（通常用于 USB 设备转无线调试）。"""
    out = await _run_ok(["tcpip", str(int(port))], device=serial, timeout=10)
    return _decode_bytes(out).strip()


async def usb_to_wifi(serial: str, port: int = 5555) -> dict:
    """将 USB 已连接设备转为无线 ADB：自动探测 Wi-Fi IP -> tcpip -> adb connect。"""
    port = max(1, min(65535, int(port)))
    ip = await get_device_wlan_ip(serial)
    if not ip:
        raise AdbError("未检测到设备 Wi-Fi IP，请确认手机已连接 Wi-Fi")
    tcpip_out = await enable_tcpip(serial, port=port)
    wifi_serial = f"{ip}:{port}"
    connect_out = ""
    ok = False
    for delay in (1.2, 1.0):
        await asyncio.sleep(delay)
        try:
            connect_out = await connect(wifi_serial)
        except AdbError as e:
            connect_out = str(e)
        if "connected" in connect_out.lower():
            ok = True
            break
    bus.info(f"USB 转 Wi-Fi {serial} -> {wifi_serial}: {connect_out or tcpip_out}")
    return {
        "ok": ok,
        "serial": serial,
        "wifi_serial": wifi_serial,
        "ip": ip,
        "port": port,
        "tcpip_out": tcpip_out,
        "connect_out": connect_out,
    }


async def pair(host_port: str, code: str) -> str:
    """Android 11+ 无线调试配对（adb pair <ip>:<pair_port> <code>）。"""
    target = host_port.strip()
    pairing_code = code.strip()
    if not target or ":" not in target:
        raise AdbError("配对地址格式应为 IP:配对端口")
    if not pairing_code:
        raise AdbError("请输入 6 位配对码")
    rc, out, err = await _run(["pair", target, pairing_code], timeout=20)
    text = _decode_bytes(out + err).strip()
    if rc != 0 and "successfully paired" not in text.lower():
        raise AdbError(text or f"adb pair 失败 (rc={rc})")
    return text


def _expand_cidr_hosts(cidr_spec: str, max_hosts_per_net: int = 1024) -> list[str]:
    hosts: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[\s,;]+", cidr_spec.strip()):
        if not part:
            continue
        net = ipaddress.ip_network(part, strict=False)
        if net.num_addresses > max_hosts_per_net:
            net = ipaddress.ip_network(f"{net.network_address}/24", strict=False)
        net_hosts = [str(net.network_address)] if net.num_addresses == 1 else [str(h) for h in net.hosts()]
        for h in net_hosts[:max_hosts_per_net]:
            if h not in seen:
                seen.add(h)
                hosts.append(h)
    return hosts


async def scan_lan(
    cidr: Optional[str] = None,
    port: int = 5555,
    include_mdns: bool = True,
) -> list[str]:
    """扫描局域网开启 adb over TCP 的设备并尝试连接。

    当 cidr 为空或 "auto" 时，自动检测本机所有激活私有局域网 /24 网段，
    并附带检测 `adb mdns services` 中的无线调试端点。
    """
    is_auto = not cidr or str(cidr).strip().lower() == "auto"
    target_cidr = ",".join(detect_local_cidrs()) if is_auto else str(cidr).strip()
    local_ips = get_local_ipv4s()
    hosts = [h for h in _expand_cidr_hosts(target_cidr) if not (is_auto and h in local_ips)]
    bus.info(f"扫描局域网 ADB ({target_cidr}, port={port}, {len(hosts)} hosts)")

    sem = asyncio.Semaphore(128)

    async def probe(ip: str) -> Optional[str]:
        try:
            async with sem:
                fut = asyncio.open_connection(ip, port)
                _reader, writer = await asyncio.wait_for(fut, timeout=0.35)
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
            return ip
        except Exception:
            return None

    results = await asyncio.gather(*(probe(ip) for ip in hosts))
    found_ips = [ip for ip in results if ip]
    found: list[str] = []
    seen_found: set[str] = set()

    for ip in found_ips:
        ep = f"{ip}:{port}"
        with contextlib.suppress(AdbError):
            await connect(ep)
        label = ip if port == 5555 else ep
        if label not in seen_found:
            seen_found.add(label)
            found.append(label)

    if include_mdns:
        for ep in await discover_mdns_targets():
            ip_part, _, p_part = ep.partition(":")
            if ip_part in local_ips:
                continue
            label = ip_part if p_part == str(port) and port == 5555 else ep
            if label in seen_found:
                continue
            with contextlib.suppress(AdbError):
                out = await connect(ep)
                if "connected" in out.lower():
                    seen_found.add(label)
                    found.append(label)

    return found


# ---------- 基本信息 ----------

_WM_RE = re.compile(r"(?:Physical|Override) size:\s*(\d+)x(\d+)")


async def get_screen_size(serial: str) -> tuple[int, int]:
    if mobile_hub.is_mobile(serial):
        return await _call_mobile(mobile_hub.get_screen_size(serial))
    if ios_hub.is_ios(serial):
        return await _call_ios(ios_hub.get_screen_size(serial))
    out = await _run_ok(["shell", "wm", "size"], device=serial, timeout=10)
    text = out.decode("utf-8", "replace")
    sizes = _WM_RE.findall(text)
    if not sizes:
        return 0, 0
    # Override size 优先（用户可改分辨率），否则用 Physical
    w, h = sizes[-1] if "Override" in text else sizes[0]
    return int(w), int(h)


async def get_build_info(serial: str) -> dict:
    if mobile_hub.is_mobile(serial):
        return await _call_mobile(mobile_hub.get_build_info(serial))
    if ios_hub.is_ios(serial):
        return await _call_ios(ios_hub.get_build_info(serial))
    rc, out, _ = await _run(
        ["shell", "getprop", "ro.build.version.release", "&", "getprop", "ro.build.version.sdk",
         "&", "getprop", "ro.product.model"],
        device=serial, timeout=10,
    )
    # 有些 shell 不支持 & 串接，退化为逐条执行
    if rc != 0 or not out.strip():
        parts = []
        for prop in ("ro.build.version.release", "ro.build.version.sdk", "ro.product.model"):
            o = await _run_ok(["shell", "getprop", prop], device=serial, timeout=8)
            parts.append(o.decode("utf-8", "replace").strip())
        release, sdk, model = (parts + ["", "0", ""])[:3]
    else:
        lines = [x.strip() for x in out.decode("utf-8", "replace").splitlines() if x.strip()]
        release = lines[0] if lines else ""
        sdk = lines[1] if len(lines) > 1 else "0"
        model = " ".join(lines[2:]) if len(lines) > 2 else ""
    return {"android_version": release, "sdk": int(sdk) if sdk.isdigit() else 0, "model": model}


async def get_battery(serial: str) -> dict:
    if mobile_hub.is_mobile(serial):
        return await _call_mobile(mobile_hub.get_battery(serial))
    if ios_hub.is_ios(serial):
        return await _call_ios(ios_hub.get_battery(serial))
    out = await _run_ok(["shell", "dumpsys", "battery"], device=serial, timeout=10)
    text = out.decode("utf-8", "replace")
    level = re.search(r"level:\s*(\d+)", text)
    status = re.search(r"status:\s*(\d+)", text)
    return {"level": int(level.group(1)) if level else -1, "status": int(status.group(1)) if status else -1}


# ---------- shell / 输入 ----------

async def shell(serial: str, cmd: str, timeout: float = 20) -> tuple[int, str]:
    rc, out, err = await _run(["shell", cmd], timeout=timeout, device=serial)
    text = out.decode("utf-8", "replace")
    if rc != 0 and not text:
        text = err.decode("utf-8", "replace")
    return rc, text


def _escape_input_text(s: str) -> str:
    r"""adb `input text` 的参数会经过设备端 sh 解析，需双重转义。

    空格用 %s 表示；双引号内反斜杠、双引号、美元符、反引号需转义；换行不支持（需 keyevent 66）。
    """
    s = s.replace("\r", " ").replace("\n", " ")
    s = s.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    s = s.replace(" ", "%s")
    return f'input text "{s}"'


async def input_tap(serial: str, x: int, y: int) -> None:
    if mobile_hub.is_mobile(serial):
        await _call_mobile(mobile_hub.input_tap(serial, x, y))
        return
    if ios_hub.is_ios(serial):
        await _call_ios(ios_hub.input_tap(serial, x, y))
        return
    await _run_ok(["shell", f"input tap {int(x)} {int(y)}"], device=serial, timeout=15)


async def input_swipe(serial: str, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> None:
    if mobile_hub.is_mobile(serial):
        await _call_mobile(mobile_hub.input_swipe(serial, x1, y1, x2, y2, duration_ms))
        return
    if ios_hub.is_ios(serial):
        await _call_ios(ios_hub.input_swipe(serial, x1, y1, x2, y2, duration_ms))
        return
    await _run_ok(
        ["shell", f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(duration_ms)}"],
        device=serial, timeout=20,
    )


async def input_text(serial: str, text: str) -> None:
    if mobile_hub.is_mobile(serial):
        await _call_mobile(mobile_hub.input_text(serial, text))
        return
    if ios_hub.is_ios(serial):
        await _call_ios(ios_hub.input_text(serial, text))
        return
    await _run_ok(["shell", _escape_input_text(text)], device=serial, timeout=20)


async def input_keyevent(serial: str, keycode: int) -> None:
    if mobile_hub.is_mobile(serial):
        await _call_mobile(mobile_hub.input_keyevent(serial, keycode))
        return
    if ios_hub.is_ios(serial):
        await _call_ios(ios_hub.input_keyevent(serial, keycode))
        return
    await _run_ok(["shell", f"input keyevent {int(keycode)}"], device=serial, timeout=15)


KEYCODES = {
    "back": 4, "home": 3, "menu": 82, "power": 26, "volume_up": 24, "volume_down": 25,
    "mute": 164, "enter": 66, "delete": 67, "tab": 61, "recents": 187, "wake": 224, "sleep": 223,
}


async def launch_app(serial: str, package: str) -> None:
    if mobile_hub.is_mobile(serial):
        await _call_mobile(mobile_hub.launch_app(serial, package))
        return
    if ios_hub.is_ios(serial):
        await _call_ios(ios_hub.launch_app(serial, package))
        return
    pkg = str(package or "").strip()
    if not pkg:
        raise AdbError("应用包名不能为空")
    if "/" in pkg:
        await _run_ok(["shell", f"am start -n {shlex.quote(pkg)}"], device=serial, timeout=20)
        return
    # 1. 优先解析主 LAUNCHER Activity 并通过 am start -n 精确启动（比 monkey 更稳且不依赖事件注入权限）
    with contextlib.suppress(AdbError):
        comp = await resolve_launch_activity(serial, pkg)
        if comp:
            await _run_ok(["shell", f"am start -n {shlex.quote(comp)}"], device=serial, timeout=20)
            return
    # 2. 检查包是否确实已安装，避免对未安装应用执行 am start -n <bare_pkg> 触发 Bad component name
    rc_p, out_p = await shell(serial, f"pm path {shlex.quote(pkg)}", timeout=10)
    if rc_p != 0 or not out_p.strip():
        raise AdbError(f"设备未安装应用 {pkg}（请确认该设备已安装目标 App，或切换对应平台方案）")
    # 3. 兜底使用 monkey 启动 LAUNCHER
    rc, out = await shell(serial, f"monkey -p {shlex.quote(pkg)} -c android.intent.category.LAUNCHER 1", timeout=25)
    if rc != 0 or "No activities found" in out or "monkey aborted" in out.lower():
        raise AdbError(f"启动应用失败 {pkg}: {(out or '').strip()[:200]}")


async def stop_app(serial: str, package: str) -> None:
    if mobile_hub.is_mobile(serial):
        await _call_mobile(mobile_hub.input_keyevent(serial, 3))
        return
    if ios_hub.is_ios(serial):
        await _call_ios(ios_hub.stop_app(serial, package))
        return
    await _run_ok(["shell", f"am force-stop {shlex.quote(package)}"], device=serial, timeout=15)


async def input_text_unicode(serial: str, text: str) -> bool:
    """跨端输入任意文本（含中文）：伴侣 APK / iOS WDA 直传；ADB 优先走 scrcpy 剪贴板或 ADBKeyboard。"""
    if not text:
        return True
    if mobile_hub.is_mobile(serial):
        await _call_mobile(mobile_hub.input_text(serial, text))
        return True
    if ios_hub.is_ios(serial):
        await _call_ios(ios_hub.input_text(serial, text))
        return True
    if text.isascii():
        # 对于包含 ! & # * ( ) 等 shell 敏感符号的 ASCII 密码/邮箱，用单引号安全传递，避免被 Android ash 截断
        if any(ch in text for ch in "!&#*()+?=<>;|'~"):
            await _run_ok(
                ["shell", f"input text {shlex.quote(text.replace(' ', '%s'))}"],
                device=serial,
                timeout=20,
            )
            return True
        await input_text(serial, text)
        return True
    # 1) 若当前存在活跃 scrcpy 会话，利用 scrcpy SetClipboard + paste 注入中文
    try:
        from .scrcpy_client import hub as _scrcpy_hub
        from .scrcpy_protocol import encode_set_clipboard
        client = _scrcpy_hub.get(serial)
        if client is not None and getattr(client, "running", False):
            await client.send_control(encode_set_clipboard(text, paste=True))
            return True
    except Exception:
        pass
    # 2) 尝试 ADBKeyboard 广播通道
    try:
        rc, out = await shell(serial, f"am broadcast -a ADB_INPUT_TEXT --es msg {shlex.quote(text)}", timeout=10)
        if rc == 0 and "result=-1" in out:
            return True
    except Exception:
        pass
    bus.warn(f"[{serial}] 设备未启用中文输入通道（非 ASCII 文本跳过，建议开启伴侣 APK / 投屏剪贴板或安装 ADBKeyboard）")
    return False


async def read_battery_health(serial: str) -> dict:
    """读取设备电量与电池温度（°C），不可用时返回 -1 / -1.0。"""
    if mobile_hub.is_mobile(serial):
        sess = mobile_hub.get(serial)
        lvl = int(sess.battery) if (sess and sess.battery is not None) else -1
        return {"level": lvl, "temp_c": -1.0}
    if ios_hub.is_ios(serial):
        return {"level": -1, "temp_c": -1.0}
    try:
        rc, out = await shell(serial, "dumpsys battery", timeout=8)
        if rc != 0 and not out:
            return {"level": -1, "temp_c": -1.0}
        m_lvl = re.search(r"level:\s*(\d+)", out)
        m_tmp = re.search(r"temperature:\s*(\d+)", out)
        level = int(m_lvl.group(1)) if m_lvl else -1
        temp_c = round(int(m_tmp.group(1)) / 10.0, 1) if m_tmp else -1.0
        return {"level": level, "temp_c": temp_c}
    except Exception:
        return {"level": -1, "temp_c": -1.0}


async def stay_awake(serial: str, on: bool) -> None:
    await _run_ok(["shell", f"svc power stayon {'true' if on else 'false'}"], device=serial, timeout=10)


# ---------- 屏幕唤醒（真机复现：熄屏时 input 注入 rc=0 但完全不生效） ----------

_wakefulness_re = re.compile(r"mWakefulness=(\w+)")
_awake_cache: dict[str, tuple[float, bool]] = {}
AWAKE_CHECK_TTL = 3.0  # 交互延迟权衡：3 秒内不重复探测


async def screen_awake(serial: str) -> Optional[bool]:
    """屏幕是否可交互（mWakefulness=Awake）。检测失败返回 None，由调用方放行。"""
    async def probe(args: list[str]) -> Optional[bool]:
        out = await _run_ok(args, device=serial, timeout=8)
        m = _wakefulness_re.search(out.decode("utf-8", "replace"))
        return (m.group(1) == "Awake") if m else None

    try:
        got = await probe(["shell", "dumpsys power | grep -m1 mWakefulness="])
        if got is not None:
            return got
    except AdbError:
        pass
    # 部分设备 shell 里没有 grep 或无该字段：退化为拉全量 dumpsys 本地解析
    try:
        return await probe(["shell", "dumpsys power"])
    except AdbError:
        return None


async def wake_up(serial: str) -> None:
    """KEYCODE_WAKEUP(224)：只唤醒，不会像 POWER(26) 那样有把屏幕按灭的风险。"""
    await input_keyevent(serial, 224)


async def ensure_awake(serial: str) -> Optional[str]:
    """注入前置守卫：熄屏时 input tap/keyevent 会“成功”但设备毫无反应。

    检测到熄屏先发唤醒键，并返回给界面展示的说明；探测/唤醒的任何异常都
    吞掉——检测本身绝不能拦下用户本来要执行的注入。
    """
    if mobile_hub.is_mobile(serial):
        return await mobile_hub.ensure_awake(serial)
    if ios_hub.is_ios(serial):
        return await ios_hub.ensure_awake(serial)
    now = time.time()
    hit = _awake_cache.get(serial)
    awake = hit[1] if (hit and now - hit[0] < AWAKE_CHECK_TTL) else None
    if awake is None:
        awake = await screen_awake(serial)
        if awake is None:  # 探测不到（设备忙/不支持）：按原样放行
            return None
        _awake_cache[serial] = (now, awake)
    if awake:
        return None
    try:
        await wake_up(serial)
    except AdbError:
        return None
    _awake_cache[serial] = (time.time(), True)
    bus.warn(f"[{serial}] 设备熄屏，注入不会生效 → 已自动发送唤醒键（锁屏需手动解锁）")
    return "设备熄屏已自动唤醒；若停在锁屏请手动解锁后重新操作"


# ---------- 文件 ----------

async def push(serial: str, local: str, remote: str, timeout: float = 300) -> None:
    await _run_ok(["push", local, remote], device=serial, timeout=timeout)


async def install(serial: str, apk_path: str, extra_args: Optional[list[str]] = None,
                  timeout: float = 600) -> str:
    out = await _run_ok(["install", "-r", *(extra_args or []), apk_path], device=serial, timeout=timeout)
    return out.decode("utf-8", "replace").strip()


async def install_multiple(serial: str, apk_paths: list[str], extra_args: Optional[list[str]] = None,
                           timeout: float = 600) -> str:
    paths = [str(p) for p in (apk_paths or []) if str(p).strip()]
    if not paths:
        raise AdbError("未提供任何可安装的 APK 文件")
    if len(paths) == 1:
        return await install(serial, paths[0], extra_args=extra_args, timeout=timeout)
    out = await _run_ok(["install-multiple", "-r", *(extra_args or []), *paths], device=serial, timeout=timeout)
    return out.decode("utf-8", "replace").strip()


async def pull(serial: str, remote: str, local: str, timeout: float = 300) -> None:
    await _run_ok(["pull", remote, local], device=serial, timeout=timeout)


async def get_package_paths(serial: str, package: str, timeout: float = 15) -> list[str]:
    out = await _run_ok(["shell", f"pm path {shlex.quote(package)}"], device=serial, timeout=timeout)
    return [
        line.strip()[8:]
        for line in out.decode("utf-8", "replace").splitlines()
        if line.strip().startswith("package:")
    ]


async def screenshot_bytes(serial: str, timeout: float = 20) -> bytes:
    """exec-out screencap -p 返回原始 PNG 字节。"""
    if mobile_hub.is_mobile(serial):
        return await _call_mobile(mobile_hub.screenshot_bytes(serial, timeout=timeout))
    if ios_hub.is_ios(serial):
        return await _call_ios(ios_hub.screenshot_bytes(serial, timeout=timeout))
    return await _run_ok(["exec-out", "screencap", "-p"], device=serial, timeout=timeout)


# ---------- 端口转发（scrcpy 隧道用） ----------

async def add_forward(serial: str, local_port: int, remote_abstract: str) -> None:
    await _run_ok(["forward", f"tcp:{local_port}", f"localabstract:{remote_abstract}"],
                  device=serial, timeout=10)


async def remove_forward(serial: str, local_port: int) -> None:
    with contextlib.suppress(AdbError):
        await _run(["forward", "--remove", f"tcp:{local_port}"], device=serial, timeout=10)


# ---------- UI 元素（uiautomator dump） ----------

_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


def _parse_bounds(s: str) -> Optional[tuple[int, int]]:
    m = _BOUNDS_RE.search(s or "")
    if not m:
        return None
    x1, y1, x2, y2 = map(int, m.groups())
    return (x1 + x2) // 2, (y1 + y2) // 2


def _find_node(root: ET.Element, text: str) -> Optional[ET.Element]:
    for node in root.iter("node"):
        if node.get("text", "") == text or node.get("content-desc", "") == text:
            return node
    for node in root.iter("node"):
        t = node.get("text", "") + " " + node.get("content-desc", "")
        if text in t:
            return node
    return None


async def tap_text(serial: str, text: str, timeout: float = 25) -> tuple[int, int]:
    """通过 uiautomator dump 找到包含指定文本的节点并点击其中心。"""
    center = await find_text(serial, text, timeout=timeout)
    if center is None:
        raise AdbError(f"未找到文本节点: {text}")
    await input_tap(serial, center[0], center[1])
    return center


async def find_text(serial: str, text: str, timeout: float = 25) -> Optional[tuple[int, int]]:
    """查找包含指定文本的控件中心坐标（先精确匹配 text/content-desc，再模糊包含）。"""
    await _run_ok(["shell", f"rm -f {_UIDUMP_REMOTE} && uiautomator dump {_UIDUMP_REMOTE}"],
                  device=serial, timeout=timeout)
    rc, xml_text = await shell(serial, f"cat {_UIDUMP_REMOTE} 2>/dev/null", timeout=15)
    if rc != 0 or not xml_text.strip():
        return None
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    node = _find_node(root, text)
    if node is None:
        return None
    return _parse_bounds(node.get("bounds", ""))


# ---------- 元素选择器（控件树 / 多维定位） ----------

# 支持的定位维度: text / id / desc / class / package / xpath
SELECTOR_KINDS = ("text", "id", "desc", "class", "package", "xpath")

_UIDUMP_REMOTE = "/data/local/tmp/narci_uidump.xml"


def _node_attrs(node: ET.Element) -> dict:
    return {
        "text": node.get("text", "") or "",
        "resource_id": node.get("resource-id", "") or "",
        "class": node.get("class", "") or "",
        "package": node.get("package", "") or "",
        "content_desc": node.get("content-desc", "") or "",
    }


def _node_to_dict(node: ET.Element, depth: int = 0) -> dict:
    attrs = _node_attrs(node)
    bounds = node.get("bounds", "") or ""
    return {
        **attrs,
        "id": attrs["resource_id"],
        "desc": attrs["content_desc"],
        "bounds": bounds,
        "depth": depth,
        "center": _parse_bounds(bounds),
        "clickable": node.get("clickable") == "true",
        "enabled": node.get("enabled") == "true",
        "checked": node.get("checked") == "true",
        "selected": node.get("selected") == "true",
        "focused": node.get("focused") == "true",
        "focusable": node.get("focusable") == "true",
        "scrollable": node.get("scrollable") == "true",
        "long_clickable": node.get("long-clickable") == "true",
        "password": node.get("password") == "true",
    }


async def _dump_xml(serial: str, timeout: float = 25) -> Optional[ET.Element]:
    """执行 uiautomator dump 并返回解析后的 XML 根节点（失败返回 None）。"""
    if mobile_hub.is_mobile(serial):
        xml_text = await _call_mobile(mobile_hub.dump_xml(serial, timeout=timeout))
    elif ios_hub.is_ios(serial):
        xml_text = await _call_ios(ios_hub.dump_hierarchy_xml(serial))
    else:
        await _run_ok(["shell", f"rm -f {_UIDUMP_REMOTE} && uiautomator dump {_UIDUMP_REMOTE}"],
                      device=serial, timeout=timeout)
        rc_cat, xml_text = await shell(serial, f"cat {_UIDUMP_REMOTE} 2>/dev/null", timeout=15)
        if rc_cat != 0 or not xml_text.strip():
            return None
    try:
        return ET.fromstring(xml_text)
    except ET.ParseError:
        return None


def _walk_nodes(node: ET.Element, depth: int, out: list) -> None:
    """按 XML 嵌套深度优先展开为扁平列表（保留层级，供前端还原树形）。"""
    for child in list(node):
        if child.tag != "node":
            continue
        out.append(_node_to_dict(child, depth))
        _walk_nodes(child, depth + 1, out)


async def dump_hierarchy(serial: str, timeout: float = 25) -> list[dict]:
    """返回当前界面的控件树（扁平节点列表，含属性、中心坐标与层级深度）。"""
    root = await _dump_xml(serial, timeout=timeout)
    if root is None:
        return []
    out: list[dict] = []
    _walk_nodes(root, 0, out)
    return out


async def find_elements(serial: str, kind: str, value: str, contains: bool = False,
                       timeout: float = 25) -> list[dict]:
    """按维度查找控件。kind ∈ SELECTOR_KINDS；contains 为模糊包含匹配。"""
    if kind not in SELECTOR_KINDS:
        raise AdbError(f"不支持的定位维度: {kind}（可选 {', '.join(SELECTOR_KINDS)}）")
    root = await _dump_xml(serial, timeout=timeout)
    if root is None:
        return []
    out: list[dict] = []
    if kind == "xpath":
        try:
            for node in root.findall(value):
                out.append(_node_to_dict(node))
        except ET.XPathError:
            raise AdbError(f"XPath 表达式无效: {value}")
        return out
    # 定位维度 -> XML 属性名
    attr_key = {"text": "text", "id": "resource-id", "desc": "content-desc",
                "class": "class", "package": "package"}.get(kind)
    if attr_key is None:
        raise AdbError(f"不支持的定位维度: {kind}")
    for node in root.iter("node"):
        attr = node.get(attr_key, "") or ""
        if (value in attr) if contains else (attr == value):
            out.append(_node_to_dict(node))
    return out


async def find_element(serial: str, kind: str, value: str, contains: bool = False,
                      index: int = 0, timeout: float = 25) -> Optional[dict]:
    """查找第 index 个匹配控件（默认第 0 个），返回节点信息或 None。"""
    els = await find_elements(serial, kind, value, contains=contains, timeout=timeout)
    if not els or index < 0 or index >= len(els):
        return None
    return els[index]


def _bounds_rect(bounds: str) -> Optional[tuple[int, int, int, int]]:
    """把 "[x1,y1][x2,y2]" 解析为矩形元组。"""
    m = _BOUNDS_RE.search(bounds or "")
    if not m:
        return None
    return tuple(int(v) for v in m.groups())


def selector_from_element(el: dict) -> Optional[dict]:
    """把控件节点转成选择器：优先 resource-id，其次 content-desc，再 text，最后 class。

    用于把坐标点击升级为控件定位（录制场景时保证跨分辨率可回放）。
    """
    rid = (el.get("id") or "").strip()
    if rid:
        return {"kind": "id", "value": rid, "contains": False, "index": 0}
    desc = (el.get("desc") or "").strip()
    if desc:
        return {"kind": "desc", "value": desc, "contains": False, "index": 0}
    text = (el.get("text") or "").strip()
    if text:
        return {"kind": "text", "value": text, "contains": False, "index": 0}
    cls = (el.get("class") or "").strip()
    if cls:
        return {"kind": "class", "value": cls, "contains": False, "index": 0}
    return None


async def find_element_at(serial: str, x: int, y: int, timeout: float = 25) -> Optional[dict]:
    """返回包含给定像素坐标的最小控件节点（命中测试）。无命中返回 None。"""
    nodes = await dump_hierarchy(serial, timeout=timeout)
    cands: list[tuple[int, dict]] = []
    for n in nodes:
        rect = _bounds_rect(n.get("bounds", ""))
        if not rect:
            continue
        x1, y1, x2, y2 = rect
        if x1 <= x <= x2 and y1 <= y <= y2:
            cands.append(((x2 - x1) * (y2 - y1), n))
    if not cands:
        return None
    cands.sort(key=lambda t: t[0])
    return cands[0][1]


async def tap_element(serial: str, kind: str, value: str, contains: bool = False,
                     index: int = 0, timeout: float = 25) -> dict:
    """按选择器点击控件中心。"""
    el = await find_element(serial, kind, value, contains=contains, index=index, timeout=timeout)
    if el is None or el["center"] is None:
        raise AdbError(f"未找到控件: {kind}={value}")
    await input_tap(serial, el["center"][0], el["center"][1])
    return el


def parse_selector(spec: dict) -> tuple[str, str, bool, int]:
    """把步骤里的选择器字典规整为 (kind, value, contains, index)。"""
    if not isinstance(spec, dict):
        raise AdbError("selector 必须是对象")
    kind = str(spec.get("kind", "text")).strip()
    value = str(spec.get("value", spec.get("text", ""))).strip()
    if not value:
        raise AdbError("selector 缺少 value")
    contains = bool(spec.get("contains", spec.get("fuzzy", False)))
    index = int(spec.get("index", 0) or 0)
    return kind, value, contains, index


# ---------- 网络代理（弱网模拟） ----------

async def set_global_proxy(serial: str, host: str, port: int) -> None:
    """把设备全局 HTTP 代理指向本机代理（用于弱网模拟）。"""
    await _run_ok(["shell", f"settings put global http_proxy {host}:{port}"],
                  device=serial, timeout=15)


async def clear_global_proxy(serial: str) -> None:
    """清除设备全局 HTTP 代理。"""
    await _run_ok(["shell", "settings put global http_proxy :0"], device=serial, timeout=15)


async def get_global_proxy(serial: str) -> str:
    """读取设备当前全局代理设置。"""
    rc, out = await shell(serial, "settings get global http_proxy", timeout=15)
    return (out or "").strip()


# ---------- 设备快捷操作 ----------

async def reboot_device(serial: str, wait: bool = False) -> None:
    """重启设备。wait=True 时阻塞直到设备重新上线（用于场景里重启后继续）。"""
    with contextlib.suppress(AdbError):
        await _run(["reboot"], device=serial, timeout=15)
    if wait:
        for _ in range(60):
            await asyncio.sleep(3)
            try:
                await _run_ok(["shell", "echo ok"], device=serial, timeout=10)
                return
            except AdbError:
                continue


async def power_off(serial: str) -> None:
    """关机。"""
    with contextlib.suppress(AdbError):
        await _run(["shell", "reboot -p"], device=serial, timeout=15)


async def set_airplane_mode(serial: str, on: bool) -> None:
    """开关飞行模式（部分厂商机型需要 root 或不同指令，失败时抛 AdbError）。"""
    state = "1" if on else "0"
    await _run_ok(["shell", f"settings put global airplane_mode_on {state}"],
                  device=serial, timeout=15)
    # 广播通知系统状态已变更
    with contextlib.suppress(AdbError):
        await _run_ok(["shell", "am broadcast -a android.intent.action.AIRPLANE_MODE --ez state "
                                + ("true" if on else "false") + " >/dev/null"],
                      device=serial, timeout=15)


async def kill_process(serial: str, package: str) -> bool:
    """强制结束指定应用进程。返回是否成功。"""
    try:
        await _run_ok(["shell", f"am force-stop {shlex.quote(package)}"], device=serial, timeout=20)
        return True
    except AdbError:
        return False


async def clear_app_data(serial: str, package: str) -> bool:
    """清除应用数据（等价于用户点「清除数据」）。"""
    try:
        out = await _run_ok(["shell", f"pm clear {shlex.quote(package)}"], device=serial, timeout=30)
        return b"Success" in out or b"success" in out
    except AdbError:
        return False


async def lock_device(serial: str) -> None:
    """锁定屏幕。"""
    if ios_hub.is_ios(serial):
        await _call_ios(ios_hub.lock_device(serial))
        return
    await _run_ok(["shell", "input keyevent 26"], device=serial, timeout=15)


async def unlock_device(serial: str) -> bool:
    """唤醒并尝试滑动解锁（仅限无密码锁屏）。"""
    if ios_hub.is_ios(serial):
        return await _call_ios(ios_hub.unlock_device(serial))
    await wake_up(serial)
    await input_keyevent(serial, 82)
    return True


async def locate_device(serial: str) -> None:
    """物理找机：唤醒 + 最大亮度 + 亮屏，便于在机架上定位。"""
    await wake_up(serial)
    await _run_ok(["shell", "settings put system screen_brightness 255"], device=serial, timeout=15)
    await _run_ok(["shell", "settings put system screen_brightness_mode 0"], device=serial, timeout=15)
    with contextlib.suppress(AdbError):
        await _run_ok(["shell", "input keyevent 82"], device=serial, timeout=15)


async def read_metrics(serial: str) -> dict:
    """采集设备性能指标：电量/温度/内存/CPU。单个字段失败时省略而非报错。

    用于场景运行期间的采样与报告，不涉及账号或平台数据。
    """
    out: dict = {}
    # 电池电量与温度
    with contextlib.suppress(Exception):
        rc, txt = await shell(serial, "dumpsys battery", timeout=10)
        m = re.search(r"level:\s*(\d+)", txt)
        if m:
            out["battery_pct"] = int(m.group(1))
        m = re.search(r"temperature:\s*(\d+)", txt)
        if m:
            out["battery_temp_c"] = round(int(m.group(1)) / 10.0, 1)
    # 内存
    with contextlib.suppress(Exception):
        rc, txt = await shell(serial, "cat /proc/meminfo", timeout=10)
        total = avail = None
        m = re.search(r"MemTotal:\s*(\d+)", txt)
        if m:
            total = int(m.group(1))
        m = re.search(r"MemAvailable:\s*(\d+)", txt)
        if m:
            avail = int(m.group(1))
        if total:
            out["mem_total_mb"] = round(total / 1024, 1)
            if avail is not None:
                out["mem_avail_mb"] = round(avail / 1024, 1)
                out["mem_used_pct"] = round((total - avail) / total * 100, 1)
    # CPU 使用率（top 汇总行）
    with contextlib.suppress(Exception):
        rc, txt = await shell(serial, "top -n 1 -b 2>/dev/null | head -20", timeout=15)
        m = re.search(r"(\d+)%idle", txt)
        if m:
            out["cpu_used_pct"] = round(100.0 - float(m.group(1)), 1)
    return out


async def list_apps(serial: str) -> list[str]:
    """列出第三方应用包名（pm list packages -3）。"""
    if mobile_hub.is_mobile(serial):
        return await _call_mobile(mobile_hub.list_apps(serial))
    if ios_hub.is_ios(serial):
        return await _call_ios(ios_hub.list_apps(serial))
    out = await _run_ok(["shell", "pm", "list", "packages", "-3"], device=serial, timeout=30)
    return sorted(line.strip()[8:] for line in out.decode("utf-8", "replace").splitlines()
                  if line.strip().startswith("package:"))


async def uninstall_app(serial: str, package: str) -> str:
    out = await _run_ok(["shell", f"pm uninstall {shlex.quote(package)}"], device=serial, timeout=60)
    return out.decode("utf-8", "replace").strip()


async def start_activity(serial: str, component: str) -> None:
    """直接拉起 Activity，component 形如 com.pkg/.MainActivity 或 com.pkg/com.pkg.MainActivity。"""
    await _run_ok(["shell", f"am start -n {shlex.quote(component)}"], device=serial, timeout=20)


async def get_current_focus(serial: str) -> str:
    out = await _run_ok(["shell", "dumpsys", "window", "|", "grep", "-E", "mCurrentFocus"],
                        device=serial, timeout=10)
    return out.decode("utf-8", "replace").strip()

# ---------- 开发工具: 文件管理 / 日志 / 性能 / 启动耗时 ----------

_LS_RE = re.compile(r"^([dl-])([rwxstST-]{9,10})\s+\d+\s+(\S+)\s+(\S+)\s+(\d+)\s+"
                    r"([\w\-: ]+\d{2}:\d{2})\s+(.+)$")


async def list_dir(serial: str, path: str) -> list[dict]:
    """列出设备目录(解析 ls -la)。/sdcard 等符号链接目录自动补 / 列出内容。"""
    out_path = path.rstrip("/") + "/"
    rc, out = await shell(serial, f"ls -la {shlex.quote(out_path)}", timeout=15)
    entries = []
    for line in out.splitlines():
        line = line.strip()
        if not line or line.startswith("total"):
            continue
        m = _LS_RE.match(line)
        if not m:
            continue
        ftype, perms, _uid, _gid, size, mtime, name = m.groups()
        if name in (".", ".."):
            continue
        entries.append({
            "name": name, "dir": ftype == "d", "size": int(size),
            "mtime": mtime.replace(" ", "T"), "perms": perms, "link": ftype == "l",
        })
    entries.sort(key=lambda e: (not e["dir"], e["name"].lower()))
    return entries


async def pull_file(serial: str, remote: str, local: str, timeout: float = 120) -> None:
    await _run_ok(["pull", remote, local], device=serial, timeout=timeout)


async def mkdir(serial: str, path: str) -> None:
    await _run_ok(["shell", f"mkdir -p {shlex.quote(path)}"], device=serial, timeout=15)


async def remove_path(serial: str, path: str) -> None:
    await _run_ok(["shell", f"rm -rf {shlex.quote(path)}"], device=serial, timeout=30)


async def resolve_launch_activity(serial: str, package: str) -> str:
    """返回应用的主 Activity 组件名(com.pkg/.MainActivity)。"""
    rc, out = await shell(serial, f"cmd package resolve-activity --brief {shlex.quote(package)}", timeout=20)
    lines = [l.strip() for l in out.splitlines() if l.strip()]
    for l in reversed(lines):
        if "/" in l and "." in l:
            return l
    raise AdbError(f"未找到启动 Activity: {package}")


async def startup_time(serial: str, package: str, cold: bool = True) -> dict:
    """测量应用启动耗时(am start -W 的 TotalTime/WaitTime)。"""
    if cold:
        with contextlib.suppress(AdbError):
            await stop_app(serial, package)
        await asyncio.sleep(0.5)
    comp = await resolve_launch_activity(serial, package)
    rc, out = await shell(serial, f"am start -W -n {shlex.quote(comp)}", timeout=40)
    total = re.search(r"TotalTime:\s*(\d+)", out)
    wait = re.search(r"WaitTime:\s*(\d+)", out)
    relaunch = re.search(r"thisTime:\s*(\d+)", out)
    return {
        "package": package, "component": comp, "cold": cold,
        "total_ms": int(total.group(1)) if total else -1,
        "wait_ms": int(wait.group(1)) if wait else -1,
        "this_ms": int(relaunch.group(1)) if relaunch else -1,
    }


async def get_metrics(serial: str) -> dict:
    """设备性能指标: CPU/内存/电池/温度。"""
    _, cpu_out = await shell(serial, "dumpsys cpuinfo", timeout=15)
    cpu_total = None
    m = re.search(r"(\d+(?:\.\d+)?)%\s*TOTAL", cpu_out)
    if m:
        cpu_total = float(m.group(1))
    _, mem_out = await shell(serial, "cat /proc/meminfo", timeout=15)
    mem_total = mem_free = None
    for line in mem_out.splitlines():
        if line.startswith("MemTotal:"):
            mem_total = int(re.search(r"(\d+)", line).group(1))
        elif line.startswith("MemAvailable:"):
            mem_free = int(re.search(r"(\d+)", line).group(1))
            break
    _, bat_out = await shell(serial, "dumpsys battery", timeout=15)
    battery = {}
    for key in ("level", "temperature", "status", "health"):
        mm = re.search(rf"{key}:\s*(\S+)", bat_out)
        if mm:
            battery[key] = mm.group(1)
    return {"cpu_total_pct": cpu_total, "mem_total_kb": mem_total, "mem_free_kb": mem_free,
            "battery": battery}

async def reverse_forward(serial: str, device_port: int, host_port: int) -> None:
    """adb reverse: 设备上的 device_port 映射到 PC 的 host_port(设备可访问 PC 服务)。"""
    await _run_ok(["reverse", f"tcp:{device_port}", f"tcp:{host_port}"], device=serial, timeout=15)


async def remove_reverse_forward(serial: str, device_port: int) -> None:
    with contextlib.suppress(Exception):
        await _run(["reverse", "--remove", f"tcp:{device_port}"], device=serial, timeout=10)
