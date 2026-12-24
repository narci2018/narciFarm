"""scrcpy 客户端：负责推 server、建隧道、解析视频流、发送注入消息。

每个在线设备的投屏会话对应一个 ScrcpyClient 实例，由 StreamHub 管理引用计数。
"""
import asyncio
from contextlib import suppress
from collections import deque
import random
import socket
import struct
import time
from typing import Awaitable, Callable, Optional

from . import adb
from .config import (MAX_FPS, MAX_SIZE, REMOTE_JAR_PATH, SERVER_JAR,
                     SERVER_VERSION, VIDEO_BITRATE)
from .events import bus
from .scrcpy_protocol import (DEVICE_META_LEN, PacketHeader,
                              parse_device_message, parse_packet_header)

_open_server_jars: set[str] = set()  # 已推送过 jar 的设备 serial
_push_tasks: dict[str, asyncio.Task] = {}  # 进行中的推送任务（防止预推送与打开投屏并发推同一文件）


def _jar_push_task(serial: str) -> asyncio.Task:
    """获取该设备的 jar 推送任务: 已校验→立即完成占位; 进行中→复用同一任务(防竞态)。"""
    if serial in _open_server_jars:
        async def _noop():
            return None
        return asyncio.create_task(_noop())
    t = _push_tasks.get(serial)
    if t is not None and not t.done():
        return t

    async def _do() -> None:
        try:
            expected_size = SERVER_JAR.stat().st_size if SERVER_JAR.exists() else 0
            if expected_size > 0:
                with suppress(Exception):
                    rc, out = await adb.shell(serial, f"wc -c < {REMOTE_JAR_PATH} 2>/dev/null || echo 0", timeout=6)
                    if rc == 0 and out.strip().isdigit() and int(out.strip()) == expected_size:
                        _open_server_jars.add(serial)
                        return
            tmp_remote = f"{REMOTE_JAR_PATH}.tmp"
            await adb.push(serial, str(SERVER_JAR), tmp_remote, timeout=60)
            rc, out = await adb.shell(
                serial,
                f"chmod 444 {tmp_remote} 2>/dev/null; mv -f {tmp_remote} {REMOTE_JAR_PATH}",
                timeout=8,
            )
            if rc != 0:
                raise ScrcpyClientError(f"部署 scrcpy-server 失败(rc={rc}): {out.strip()}")
            _open_server_jars.add(serial)
        finally:
            cur = asyncio.current_task()
            if cur is not None and _push_tasks.get(serial) is cur:
                _push_tasks.pop(serial, None)

    t = asyncio.create_task(_do())
    _push_tasks[serial] = t
    return t


async def ensure_jar_pushed(serial: str) -> None:
    """预推送 scrcpy-server（发现设备时后台调用），打开投屏即省去一次 push。"""
    try:
        await _jar_push_task(serial)
    except Exception as e:
        bus.warn(f"[{serial}] 预推送 scrcpy-server 失败: {e}")


class ScrcpyClientError(Exception):
    pass


async def _free_port() -> int:
    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


async def _connect_with_retry(port: int, *, expect_dummy: bool,
                              attempts: int = 25, delay: float = 0.4,
                              proc: Optional[asyncio.subprocess.Process] = None) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """连接 adb forward 端口。设备端 server 未就绪时 adb 会立即断开，需重试；进程提前退出时立即失败。

    expect_dummy: tunnel_forward 模式下 server 会在第一个 socket 上先写一个 0x00。
    """
    last_err: Optional[Exception] = None
    for _ in range(attempts):
        if proc is not None and proc.returncode is not None:
            raise ScrcpyClientError(f"scrcpy server 已提前退出(rc={proc.returncode})")
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            sock = writer.get_extra_info("socket")
            if sock is not None:
                with suppress(OSError):
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if expect_dummy:
                dummy = await asyncio.wait_for(reader.readexactly(1), timeout=3)
                if dummy != b"\x00":
                    raise ScrcpyClientError(f"握手字节异常: {dummy!r}")
            return reader, writer
        except (ConnectionError, OSError, asyncio.TimeoutError, asyncio.IncompleteReadError) as e:
            last_err = e
            if proc is not None and proc.returncode is not None:
                raise ScrcpyClientError(f"scrcpy server 已提前退出(rc={proc.returncode})") from e
            await asyncio.sleep(delay)
    raise ScrcpyClientError(f"连接 scrcpy 隧道失败(127.0.0.1:{port}): {last_err}")


class ScrcpyClient:
    """单设备 scrcpy 会话。回调（若设置）:

    on_session(width, height) / on_config(payload) / on_frame(pts, key_frame, payload)
    on_closed(reason)
    """

    def __init__(self, serial: str, *, max_size: int = MAX_SIZE,
                 video_bit_rate: int = VIDEO_BITRATE, max_fps: int = MAX_FPS,
                 control: bool = True, i_frame_interval: int = 2) -> None:
        self.serial = serial
        self.max_size = max_size
        self.video_bit_rate = video_bit_rate
        self.max_fps = max_fps
        self.control_enabled = control
        self.i_frame_interval = max(1, int(i_frame_interval))

        self.device_name = ""
        self.width = 0
        self.height = 0
        self.frames = 0
        self.started_at = 0.0

        self.on_session: Optional[Callable[[int, int], Awaitable[None]]] = None
        self.on_config: Optional[Callable[[bytes], Awaitable[None]]] = None
        self.on_frame: Optional[Callable[[int, bool, bytes], Awaitable[None]]] = None
        self.on_closed: Optional[Callable[[str], Awaitable[None]]] = None

        self._proc: Optional[asyncio.subprocess.Process] = None
        self._video: Optional[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = None
        self._control: Optional[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = None
        self._port = 0
        self._scid = 0
        self._tasks: list[asyncio.Task] = []
        self._send_lock = asyncio.Lock()
        self._closing = False
        self._close_reason = ""
        # 标记 scrcpy server 是否已完全就绪（视频流开始发送数据）或已停止
        self._ready = asyncio.Event()
        self._stopped = asyncio.Event()

    @property
    def running(self) -> bool:
        return self._video is not None and not self._closing

    # ---------- 生命周期 ----------

    def _build_server_args(self, *, compact: bool = False) -> str:
        # 三星 Android 9 (如 SM-N9500/U/U1) 等机型 libstagefright ACodec::configureCodec
        # 会将 /proc/self/cmdline 拷入约 256B 的栈缓冲区，参数过长会触发 SIGBUS/SIGSEGV。
        # 因此仅传非默认参数，保持整条命令行精简在安全长度以内；compact 模式进一步省略可选编解码项。
        ctrl_arg = "" if self.control_enabled else " control=false"
        codec_opt = "" if compact else f" video_codec_options=i-frame-interval:int={self.i_frame_interval}"
        return (
            f"CLASSPATH={REMOTE_JAR_PATH} app_process / com.genymobile.scrcpy.Server {SERVER_VERSION} "
            f"tunnel_forward=true audio=false{ctrl_arg} "
            f"scid={self._scid:x} log_level=warn "
            f"max_size={self.max_size} video_bit_rate={self.video_bit_rate} max_fps={self.max_fps}"
            f"{codec_opt} cleanup=false power_on=false"
        )

    async def start(self) -> None:
        if self.running:
            return
        if not SERVER_JAR.exists():
            raise ScrcpyClientError(f"缺少 scrcpy-server: {SERVER_JAR}，请先运行 scripts/fetch_scrcpy_server.py")

        try:
            await self._start_once(compact=False)
        except ScrcpyClientError as first_err:
            msg = str(first_err)
            if any(k in msg for k in ("退出", "SIGBUS", "SIGSEGV", "Bus error", "Segmentation", "中断", "异常")):
                bus.warn(f"[{self.serial}] 标准参数启动失败({msg})，自动切换极简兼容参数重试...")
                self._reset_for_retry()
                await self._start_once(compact=True)
            else:
                raise

    def _reset_for_retry(self) -> None:
        self._proc = None
        self._video = None
        self._control = None
        self._port = 0
        self._tasks.clear()
        self._closing = False
        self._close_reason = ""
        self._ready.clear()
        self._stopped.clear()

    async def _start_once(self, *, compact: bool = False) -> None:
        # 分阶段计时（定位"投屏加载慢"瓶颈；日志与网页日志页同步输出）
        t0 = time.monotonic()
        marks: dict[str, float] = {}

        async def _mark(name: str) -> None:
            marks[name] = time.monotonic() - t0

        self._scid = random.getrandbits(31)
        self._port = await _free_port()
        socket_name = f"scrcpy_{self._scid:08x}"

        if self.serial not in _open_server_jars:
            await _jar_push_task(self.serial)  # 与后台预推送共用同一任务，防并发推同一文件
            await _mark("jar推送")
        else:
            await _mark("jar已缓存")

        await adb.add_forward(self.serial, self._port, socket_name)
        await _mark("端口转发")

        server_args = self._build_server_args(compact=compact)
        self._proc = await asyncio.create_subprocess_exec(
            adb.ADB_PATH, "-s", self.serial, "shell", server_args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            creationflags=adb.CREATE_NO_WINDOW,
        )
        self._tasks.append(asyncio.create_task(self._pump_server_logs()))
        await _mark("server进程启动")

        try:
            self._video = await _connect_with_retry(self._port, expect_dummy=True, attempts=12, proc=self._proc)
            if self.control_enabled:
                # server 在 accept 视频 socket 后才 accept 控制 socket，紧随其后连接即可
                self._control = await _connect_with_retry(self._port, expect_dummy=False, attempts=8, proc=self._proc)
            await _mark("隧道连接")
            meta = await asyncio.wait_for(self._video[0].readexactly(DEVICE_META_LEN), timeout=5)
            self.device_name = meta.rstrip(b"\x00").decode("utf-8", "replace")
            codec = await asyncio.wait_for(self._video[0].readexactly(4), timeout=5)
            if codec != b"h264" and codec != b"\x68\x32\x36\x34":
                bus.warn(f"[{self.serial}] 视频编码非 h264: {codec!r}")
        except Exception:
            await self.stop("启动失败")
            raise

        self.started_at = time.time()
        self._tasks.append(asyncio.create_task(self._read_video_loop()))
        if self._control:
            self._tasks.append(asyncio.create_task(self._read_control_loop()))
        await _mark("读流就绪")

        # 等待 scrcpy server 完全就绪或提前退出（消除崩溃时白等 8 秒并返回死会话的卡死问题）
        ready_task = asyncio.create_task(self._ready.wait())
        stopped_task = asyncio.create_task(self._stopped.wait())
        try:
            done, pending = await asyncio.wait(
                {ready_task, stopped_task},
                timeout=8.0,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
        except Exception:
            ready_task.cancel()
            stopped_task.cancel()
        await _mark("首帧/配置到达")

        if self._stopped.is_set() or self._closing or not self.running:
            reason = self._close_reason or "scrcpy server 未输出视频流即退出"
            await self.stop(reason)
            raise ScrcpyClientError(reason)

        if not self._ready.is_set():
            bus.warn(f"[{self.serial}] scrcpy server 就绪超时（8 秒），但继续提供服务")

        total = time.monotonic() - t0
        breakdown = " ".join(f"{k}={v * 1000:.0f}ms" for k, v in marks.items())
        bus.info(f"[{self.serial}] 投屏启动耗时: {breakdown} | 总计={total * 1000:.0f}ms "
                  f"(scid={self._scid:08x}, name={self.device_name!r})")
        # 自动唤醒: 熄屏时投屏画面是黑内容, 唤醒后用户可看到锁屏并解锁(后台执行不阻塞)
        asyncio.create_task(adb.input_keyevent(self.serial, 224))

    async def stop(self, reason: str = "手动停止") -> None:
        if self._closing:
            return
        self._closing = True
        if not self._close_reason:
            self._close_reason = reason
        self._stopped.set()
        for pair in (self._video, self._control):
            if pair:
                try:
                    pair[1].close()
                except Exception:
                    pass
        self._video = self._control = None
        if self._proc and self._proc.returncode is None:
            try:
                self._proc.kill()
            except ProcessLookupError:
                pass
        for t in self._tasks:
            t.cancel()
        if self._port:
            await adb.remove_forward(self.serial, self._port)
        self._tasks.clear()
        bus.info(f"[{self.serial}] 投屏会话关闭: {reason}")
        if self.on_closed:
            # on_closed 无锁且带身份守卫, 同步调用即可(不会与 acquire 死锁)
            try:
                await self.on_closed(reason)
            except Exception:
                pass

    async def _pump_server_logs(self) -> None:
        assert self._proc and self._proc.stdout
        try:
            while True:
                line = await self._proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if not text:
                    continue
                low = text.lower()
                if any(k in low for k in ("error", "exception", "could not inject", "denied", "security")):
                    bus.error(f"[{self.serial}][server] {text}  ← 若为注入被拒，多为厂商安全限制(如MIUI「USB调试(安全设置)」)")
                else:
                    bus.warn(f"[{self.serial}][server] {text}")
            rc = await self._proc.wait()
            if rc not in (0, -15, 130) and not self._closing:
                bus.error(f"[{self.serial}] scrcpy server 退出 rc={rc}")
                if self.on_closed and not self._closing:
                    await self.on_closed(f"server 退出 rc={rc}")
        except asyncio.CancelledError:
            pass

    # ---------- 视频流 ----------

    async def _read_video_loop(self) -> None:
        assert self._video
        reader = self._video[0]
        try:
            while True:
                header = await reader.readexactly(12)
                pkt: PacketHeader = parse_packet_header(header)
                if pkt.kind == "session":
                    self.width, self.height = pkt.width, pkt.height
                    if self.on_session:
                        await self.on_session(pkt.width, pkt.height)
                elif pkt.kind == "config":
                    payload = await reader.readexactly(pkt.size)
                    if self.on_config:
                        await self.on_config(payload)
                    # scrcpy server 已发送视频配置（SPS/PPS），表示服务端已完全就绪
                    self._ready.set()
                else:
                    payload = await reader.readexactly(pkt.size)
                    self.frames += 1
                    if self.on_frame:
                        await self.on_frame(pkt.pts, pkt.key_frame, payload)
                    # 第一帧到达也表示服务器已完全就绪
                    if self.frames == 1:
                        self._ready.set()
        except asyncio.CancelledError:
            raise
        except asyncio.IncompleteReadError:
            if not self._closing:
                await self.stop("视频流中断")
        except Exception as e:
            if not self._closing:
                await self.stop(f"视频流异常: {e}")

    # ---------- 控制通道（设备回传读取） ----------

    async def _read_control_loop(self) -> None:
        assert self._control
        reader = self._control[0]
        try:
            while True:
                msg_type = (await reader.readexactly(1))[0]
                if msg_type == 0:      # 剪贴板
                    (n,) = struct.unpack(">I", await reader.readexactly(4))
                    text = (await reader.readexactly(n)).decode("utf-8", "replace")
                    bus.info(f"[{self.serial}] 设备剪贴板: {text[:80]!r}")
                elif msg_type == 1:    # ACK
                    await reader.readexactly(8)
                elif msg_type == 2:    # UHID 输出
                    await reader.readexactly(2)
                    (n,) = struct.unpack(">H", await reader.readexactly(2))
                    await reader.readexactly(n)
                else:
                    bus.warn(f"[{self.serial}] 未知设备消息类型 {msg_type}")
        except asyncio.IncompleteReadError:
            if not self._closing:
                await self.stop("控制通道中断")
        except asyncio.CancelledError:
            pass

    # ---------- 发送 ----------

    async def send_control(self, payload: bytes) -> None:
        if not self._control:
            raise ScrcpyClientError("控制通道未启用")
        async with self._send_lock:
            self._control[1].write(payload)
            await self._control[1].drain()

    def fps(self) -> float:
        if not self.started_at:
            return 0.0
        elapsed = time.time() - self.started_at
        return self.frames / elapsed if elapsed > 0 else 0.0


class StreamHub:
    """多设备投屏会话管理（引用计数 + 观看者扇出，支持同一设备多窗口观看）。"""

    def __init__(self) -> None:
        self._clients: dict[str, ScrcpyClient] = {}
        self._refs: dict[str, int] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._subscribers: dict[str, set] = {}
        self._replay: dict[str, deque] = {}  # 无订阅者期间的关键项(配置/会话), 订阅时补发

    def _lock(self, serial: str) -> asyncio.Lock:
        if serial not in self._locks:
            self._locks[serial] = asyncio.Lock()
        return self._locks[serial]

    def get(self, serial: str) -> Optional[ScrcpyClient]:
        return self._clients.get(serial)

    def refs(self, serial: str) -> int:
        return self._refs.get(serial, 0)

    def subscribe(self, serial: str) -> asyncio.Queue:
        """注册观看者; 补发启动早期(订阅建立前)到达的关键项(配置包/会话包),
        否则首个观看者会丢失 SPS/PPS 配置导致黑屏。"""
        q: asyncio.Queue = asyncio.Queue(maxsize=60)
        self._subscribers.setdefault(serial, set()).add(q)
        for item in self._replay.pop(serial, ()):
            try:
                q.put_nowait(item)
            except asyncio.QueueFull:
                pass
        # 复用已有会话: 补发该客户端最近一次配置, 否则新观看者永远无法初始化解码器
        cur = self._clients.get(serial)
        cfg = getattr(cur, "_last_config", None)
        if cfg is not None:
            with suppress(asyncio.QueueFull):
                q.put_nowait(("bin", bytes([3]) + cfg))
        return q

    def unsubscribe(self, serial: str, q: asyncio.Queue) -> None:
        self._subscribers.get(serial, set()).discard(q)

    async def acquire(self, serial: str, **kwargs) -> ScrcpyClient:
        async with self._lock(serial):
            client = self._clients.get(serial)
            # 复用已有 client（无论 running 与否，尝试恢复连接）
            if client:
                if client.running:
                    self._refs[serial] += 1
                    return client
                # client 存在但未 running（如断线后重连），尝试 restart
                try:
                    await client.stop("恢复中")
                except Exception:
                    pass
                client = None
            client = ScrcpyClient(serial, **kwargs)

            def _fanout(item: tuple) -> None:
                qs = list(self._subscribers.get(serial, ()))
                if not qs:
                    # 订阅尚未建立(客户端刚启动): 缓存关键项, 订阅时补发
                    self._replay.setdefault(serial, deque(maxlen=6)).append(item)
                for q in qs:
                    if q.full():
                        # 队列满: 丢最旧帧再补最新帧（尽量保留 SPS/PPS 配置包 0x03，保证延迟有界）
                        evicted = None
                        with suppress(asyncio.QueueEmpty):
                            evicted = q.get_nowait()
                        if (
                            evicted is not None
                            and evicted[0] == "bin"
                            and len(evicted[1]) > 0
                            and evicted[1][0] == 3
                        ):
                            with suppress(asyncio.QueueEmpty):
                                q.get_nowait()
                            with suppress(asyncio.QueueFull):
                                q.put_nowait(evicted)
                    with suppress(asyncio.QueueFull):
                        q.put_nowait(item)

            async def _on_session(w: int, h: int) -> None:
                _fanout(("json", {"type": "session", "width": w, "height": h}))

            async def _on_config(payload: bytes) -> None:
                client._last_config = payload  # 复用会话时新观看者也能拿到配置
                _fanout(("bin", b"\x03" + payload))

            async def _on_frame(pts: int, key_frame: bool, payload: bytes) -> None:
                _fanout(("bin", b"\x01" + struct.pack(">BQ", 1 if key_frame else 0, pts) + payload))

            client.on_session = _on_session
            client.on_config = _on_config
            client.on_frame = _on_frame

            async def _closed(reason: str) -> None:
                # 无锁 + 身份守卫: 只清理"还是自己"的会话, 绝不误伤已建立的新会话
                if self._clients.get(serial) is client:
                    self._clients.pop(serial, None)
                    self._refs.pop(serial, None)
                    self._replay.pop(serial, None)
                    for q in list(self._subscribers.pop(serial, ())):
                        try:
                            q.put_nowait(("json", {"type": "error", "msg": f"投屏会话结束: {reason}"}))
                        except asyncio.QueueFull:
                            pass

            client.on_closed = _closed
            await client.start()
            self._clients[serial] = client
            self._refs[serial] = 1
            return client

    async def release(self, serial: str) -> None:
        async with self._lock(serial):
            n = self._refs.get(serial, 1) - 1
            if n <= 0:
                client = self._clients.pop(serial, None)
                self._refs.pop(serial, None)
            else:
                self._refs[serial] = n
                client = None
        # 锁外调用 stop: stop 内部的 on_closed 不再持锁, 避免与 acquire 死锁
        if client is not None:
            await client.stop("无观看者")

    async def stop_all(self) -> None:
        for serial in list(self._clients):
            client = self._clients.get(serial)
            if client:
                await client.stop("服务关闭")
        self._clients.clear()
        self._refs.clear()
        self._subscribers.clear()


hub = StreamHub()
