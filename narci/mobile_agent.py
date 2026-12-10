"""免开发者模式伴侣 APK 控制与推流中心（Reverse WebSocket Bridge）。

手机安装并启动 `narciFarmAgent` APK 后，无需开启开发者模式或 USB 调试，
仅通过系统无障碍服务（与可选录屏权限）主动连接至中心 `/ws/mobile-agent`，
将触控/按键/输入/截图/控件树/应用列表/H.264 投屏统一接入 narciFarm。
"""
import asyncio
import base64
import contextlib
import secrets
import time
import uuid
from collections import deque
from typing import Any, Optional

from fastapi import WebSocket

from . import db
from .events import bus

PREFIX = "apk:"

QUALITY_PRESETS = {
    "high": {"max_size": 1600, "bitrate": 6_000_000, "fps": 30},
    "medium": {"max_size": 1280, "bitrate": 3_500_000, "fps": 30},
    "low": {"max_size": 720, "bitrate": 1_500_000, "fps": 24},
}


class MobileAgentError(RuntimeError):
    """伴侣 APK 通信或执行失败异常（由 adb 适配层转换为 AdbError）。"""


def is_mobile(serial: str) -> bool:
    return str(serial or "").startswith(PREFIX)


def normalize_serial(raw_id: str) -> str:
    clean = str(raw_id or "").strip() or uuid.uuid4().hex[:12]
    return clean if clean.startswith(PREFIX) else f"{PREFIX}{clean}"


def get_token() -> str:
    tok = db.get_setting("mobile_agent_token", "").strip()
    if not tok:
        tok = secrets.token_hex(4).upper()
        db.set_setting("mobile_agent_token", tok)
    return tok


def rotate_token() -> str:
    tok = secrets.token_hex(4).upper()
    db.set_setting("mobile_agent_token", tok)
    bus.info("伴侣 APK 配对密钥已重置")
    return tok


class MobileSession:
    """单台在线伴侣 APK 设备的 WebSocket 会话（双向 RPC + 投屏帧扇出）。"""

    def __init__(self, serial: str, ws: WebSocket, hello: dict) -> None:
        self.serial = serial
        self.ws = ws
        self.connected_at = time.time()
        self.last_seen = self.connected_at
        self.model = str(hello.get("model") or "Android APK").strip()
        self.brand = str(hello.get("brand") or "").strip()
        self.android_version = str(hello.get("android_version") or "").strip()
        self.sdk = int(hello.get("sdk") or 0)
        self.width = int(hello.get("width") or 0)
        self.height = int(hello.get("height") or 0)
        self.battery = int(hello.get("battery") if hello.get("battery") is not None else -1)
        self.accessibility = bool(hello.get("accessibility", False))
        self.projection = bool(hello.get("projection", False))

        self._pending: dict[str, asyncio.Future] = {}
        self._subscribers: set[asyncio.Queue] = set()
        self._send_lock = asyncio.Lock()
        self.codec_config: Optional[bytes] = None
        self._frame_times: deque[float] = deque(maxlen=120)
        self._stream_active = False
        self.stream_width: int = 0
        self.stream_height: int = 0
        self._last_snap_bytes: Optional[bytes] = None
        self._last_snap_at: float = 0.0
        self.closed = False

    def update_meta(self, data: dict) -> None:
        self.last_seen = time.time()
        if data.get("model"):
            self.model = str(data["model"]).strip()
        if data.get("brand"):
            self.brand = str(data["brand"]).strip()
        if data.get("android_version"):
            self.android_version = str(data["android_version"]).strip()
        if data.get("sdk"):
            self.sdk = int(data["sdk"])
        if data.get("width"):
            self.width = int(data["width"])
        if data.get("height"):
            self.height = int(data["height"])
        if "battery" in data and data["battery"] is not None:
            self.battery = int(data["battery"])
        if "accessibility" in data:
            self.accessibility = bool(data["accessibility"])
        if "projection" in data:
            self.projection = bool(data["projection"])

    def to_dict(self) -> dict[str, Any]:
        return {
            "serial": self.serial,
            "model": self.model,
            "brand": self.brand,
            "android_version": self.android_version,
            "sdk": self.sdk,
            "width": self.width,
            "height": self.height,
            "battery": self.battery,
            "accessibility": self.accessibility,
            "projection": self.projection,
            "connected_at": self.connected_at,
            "last_seen": self.last_seen,
        }

    def fps(self) -> float:
        now = time.time()
        recent = [t for t in self._frame_times if now - t <= 2.0]
        return len(recent) / 2.0

    async def send_json(self, payload: dict) -> None:
        async with self._send_lock:
            await self.ws.send_json(payload)

    async def call(self, action: str, params: Optional[dict] = None, timeout: float = 15.0) -> dict:
        if self.closed:
            raise MobileAgentError(f"[{self.serial}] 伴侣 APK 会话已断开")
        req_id = uuid.uuid4().hex[:12]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[req_id] = fut
        try:
            await self.send_json({
                "type": "cmd",
                "id": req_id,
                "action": action,
                "params": params or {},
            })
            res = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            raise MobileAgentError(f"[{self.serial}] 伴侣 APK 指令超时 ({action})")
        except MobileAgentError:
            raise
        except Exception as e:
            raise MobileAgentError(f"[{self.serial}] 发送指令失败 ({action}): {e}")
        finally:
            self._pending.pop(req_id, None)

        if not res.get("ok", True):
            raise MobileAgentError(str(res.get("error") or f"伴侣 APK 执行失败: {action}"))
        data = res.get("data")
        return data if isinstance(data, dict) else {"value": data}

    def resolve(self, msg: dict) -> None:
        req_id = str(msg.get("id") or "")
        fut = self._pending.get(req_id)
        if fut and not fut.done():
            fut.set_result(msg)

    def _fanout(self, frame: tuple[str, Any], *, is_key: bool = False, is_config: bool = False) -> None:
        for q in list(self._subscribers):
            if is_config:
                if q.full():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        q.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    q.put_nowait(frame)
                continue

            if is_key:
                # 新关键帧抵达时若积压 >=3 帧，清空旧视频帧跳回 LIVE，并保留最后一份 config (0x03)
                if q.qsize() >= 3:
                    saved_cfg = None
                    while not q.empty():
                        try:
                            item = q.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                        if (
                            isinstance(item, tuple)
                            and len(item) == 2
                            and item[0] == "bytes"
                            and isinstance(item[1], (bytes, bytearray))
                            and len(item[1]) > 0
                            and item[1][0] == 0x03
                        ):
                            saved_cfg = item
                    if saved_cfg is not None:
                        with contextlib.suppress(asyncio.QueueFull):
                            q.put_nowait(saved_cfg)
                    elif self.codec_config is not None:
                        with contextlib.suppress(asyncio.QueueFull):
                            q.put_nowait(("bytes", self.codec_config))
                if q.full():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        q.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    q.put_nowait(frame)
            else:
                # 队列满时不顶掉队头关键帧，而是直接丢弃新 P 帧，等待下一个关键帧恢复
                if not q.full():
                    with contextlib.suppress(asyncio.QueueFull):
                        q.put_nowait(frame)

    def _fanout_audio(self, frame: tuple[str, Any]) -> None:
        for q in list(self._subscribers):
            if q.qsize() < 10:
                with contextlib.suppress(asyncio.QueueFull):
                    q.put_nowait(frame)

    def on_binary(self, data: bytes) -> None:
        if not data:
            return
        self.last_seen = time.time()
        ftype = data[0]
        if ftype == 0x03:
            self.codec_config = data
            self._fanout(("bytes", data), is_config=True)
        elif ftype == 0x01:
            self._frame_times.append(self.last_seen)
            is_key = len(data) >= 2 and data[1] == 1
            self._fanout(("bytes", data), is_key=is_key)
        elif ftype == 0x02:
            self._fanout_audio(("bytes", data))

    async def subscribe(self, quality: str = "medium") -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=15)
        self._subscribers.add(q)
        if self.codec_config is not None:
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(("bytes", self.codec_config))
        if not self._stream_active:
            preset = QUALITY_PRESETS.get(quality, QUALITY_PRESETS["medium"])
            res = await self.call("start_stream", preset, timeout=10.0)
            if res.get("width") and res.get("height"):
                self.stream_width = int(res["width"])
                self.stream_height = int(res["height"])
                if self.width <= 0 or self.height <= 0:
                    self.width = self.stream_width
                    self.height = self.stream_height
            self._stream_active = True
        return q

    async def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)
        if not self._subscribers and self._stream_active:
            self._stream_active = False
            self.codec_config = None
            if not self.closed:
                with contextlib.suppress(Exception):
                    await self.call("stop_stream", {}, timeout=4.0)

    def fail_all(self, reason: str = "连接已关闭") -> None:
        self.closed = True
        self._stream_active = False
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(MobileAgentError(reason))
        self._pending.clear()
        self._subscribers.clear()


class MobileHub:
    """所有在线伴侣 APK 设备的全局注册中心。"""

    def __init__(self) -> None:
        self._sessions: dict[str, MobileSession] = {}

    @staticmethod
    def is_mobile(serial: str) -> bool:
        return is_mobile(serial)

    @staticmethod
    def get_token() -> str:
        return get_token()

    @staticmethod
    def rotate_token() -> str:
        return rotate_token()

    def register(self, ws: WebSocket, hello: dict) -> MobileSession:
        raw_id = hello.get("device_id") or hello.get("serial") or ""
        serial = normalize_serial(str(raw_id))
        old = self._sessions.get(serial)
        if old is not None and old.ws is not ws:
            old.fail_all("设备从新连接重新上线")
            with contextlib.suppress(Exception):
                asyncio.create_task(old.ws.close())
        sess = MobileSession(serial, ws, hello)
        self._sessions[serial] = sess
        bus.info(
            f"伴侣 APK 设备上线: {serial} ({sess.model}, "
            f"无障碍={'已开' if sess.accessibility else '未开'}, "
            f"录屏={'已授权' if sess.projection else '未授权'})"
        )
        return sess

    def unregister(self, serial: str, session: Optional[MobileSession] = None) -> None:
        cur = self._sessions.get(serial)
        if cur is None:
            return
        if session is not None and cur is not session:
            return
        cur.fail_all("伴侣 APK 连接断开")
        self._sessions.pop(serial, None)
        bus.info(f"伴侣 APK 设备离线: {serial}")

    def get(self, serial: str) -> Optional[MobileSession]:
        sess = self._sessions.get(serial)
        return sess if sess and not sess.closed else None

    def require(self, serial: str) -> MobileSession:
        sess = self.get(serial)
        if sess is None:
            raise MobileAgentError(f"[{serial}] 伴侣 APK 设备不在线，请在手机端打开 narciFarmAgent 并连接")
        return sess

    def sessions(self) -> list[MobileSession]:
        return [s for s in self._sessions.values() if not s.closed]

    def list_devices(self) -> list[dict]:
        return [
            {
                "serial": s.serial,
                "state": "device",
                "model": s.model,
                "product": "apk-agent",
                "device": s.brand or "android",
                "transport_id": "apk",
            }
            for s in self.sessions()
        ]

    async def get_screen_size(self, serial: str) -> tuple[int, int]:
        s = self.require(serial)
        if s.width > 0 and s.height > 0:
            return s.width, s.height
        data = await s.call("info", {}, timeout=8.0)
        s.update_meta(data)
        return s.width, s.height

    async def get_build_info(self, serial: str) -> dict:
        s = self.require(serial)
        return {"android_version": s.android_version, "sdk": s.sdk, "model": s.model}

    async def get_battery(self, serial: str) -> dict:
        s = self.require(serial)
        with contextlib.suppress(MobileAgentError):
            data = await s.call("battery", {}, timeout=6.0)
            s.update_meta(data)
            return {
                "level": int(data.get("level", s.battery)),
                "status": int(data.get("status", -1)),
            }
        return {"level": s.battery, "status": -1}

    async def ensure_awake(self, serial: str) -> Optional[str]:
        s = self.require(serial)
        with contextlib.suppress(MobileAgentError):
            data = await s.call("awake", {}, timeout=5.0)
            if data.get("woken"):
                return "设备熄屏已自动唤醒；若停在锁屏请手动解锁后重新操作"
        return None

    async def input_tap(self, serial: str, x: int, y: int) -> None:
        await self.require(serial).call("tap", {"x": int(x), "y": int(y)}, timeout=10.0)

    async def input_swipe(self, serial: str, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> None:
        await self.require(serial).call(
            "swipe",
            {"x1": int(x1), "y1": int(y1), "x2": int(x2), "y2": int(y2), "duration_ms": int(duration_ms)},
            timeout=max(10.0, duration_ms / 1000.0 + 5.0),
        )

    async def input_text(self, serial: str, text: str) -> None:
        await self.require(serial).call("text", {"text": str(text)}, timeout=10.0)

    async def input_keyevent(self, serial: str, keycode: int) -> None:
        await self.require(serial).call("key", {"keycode": int(keycode)}, timeout=10.0)

    async def screenshot_bytes(self, serial: str, timeout: float = 20.0) -> bytes:
        sess = self.require(serial)
        # 实时投屏推流中，若后台总览轮询拉快照，直接返回 15 秒内缓存避免大 PNG 阻塞视频 WebSocket
        if (
            sess._stream_active
            and sess._last_snap_bytes is not None
            and (time.time() - sess._last_snap_at) < 15.0
        ):
            return sess._last_snap_bytes
        data = await sess.call("screenshot", {}, timeout=timeout)
        b64 = data.get("png_b64") or ""
        if not b64:
            raise MobileAgentError(f"[{serial}] 伴侣 APK 未返回截图数据（需 Android 11+ 无障碍或开启录屏权限）")
        try:
            raw = base64.b64decode(b64)
        except Exception as e:
            raise MobileAgentError(f"[{serial}] 解码截图失败: {e}")
        sess._last_snap_bytes = raw
        sess._last_snap_at = time.time()
        return raw

    async def dump_xml(self, serial: str, timeout: float = 20.0) -> str:
        data = await self.require(serial).call("hierarchy", {}, timeout=timeout)
        xml_str = str(data.get("xml") or "")
        if not xml_str:
            raise MobileAgentError(f"[{serial}] 伴侣 APK 未返回控件树（请确认已开启无障碍服务）")
        return xml_str

    async def list_apps(self, serial: str) -> list[str]:
        data = await self.require(serial).call("apps", {}, timeout=15.0)
        pkgs = data.get("packages") or []
        return sorted({str(p) for p in pkgs if p})

    async def launch_app(self, serial: str, package: str) -> None:
        await self.require(serial).call("launch", {"package": str(package)}, timeout=10.0)


mobile_hub = MobileHub()
