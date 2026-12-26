"""narciFarm 主应用：REST API + WebSocket（投屏桥接 / 事件流）+ 后台循环。"""
import asyncio
import base64
import json
import os
import re
import threading
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from . import (adb, app_hub, auth as _auth, db, devicepolicy, distribution,
               mail_client, netlimit as _netlimit_mod, plugins,
               registrar, reports, risk_control, scenario, scheduler,
               vision, warmup, warmup_profiles)
from .config import (CAPTURES_DIR, DATA_DIR, DEVICE_REFRESH_INTERVAL, HOST,
                     MAX_FPS, MAX_SIZE, PORT, PUBLISH_TEMPLATES_DIR,
                     SNAPSHOT_INTERVAL, STATIC_DIR, UPLOADS_DIR, VIDEO_BITRATE)
from .events import bus
from .ios_bridge import (
    detect_toolchains,
    discover_usb_devices,
    download_wda_ipa,
    install_go_ios,
    install_plumesign,
    ios_hub,
    ios_signer,
    pair_usb_device,
)
from .mobile_agent import mobile_hub
from .scrcpy_client import ScrcpyClient, ScrcpyClientError, ensure_jar_pushed, hub
from .scrcpy_protocol import encode_set_clipboard, encode_set_display_power

_START_TIME = time.time()
_wm_size_cache: dict[str, tuple[float, tuple[int, int]]] = {}
_info_fetch_at: dict[str, float] = {}
_wifi_retry_at: dict[str, float] = {}
_usb_wifi_tried_at: dict[str, float] = {}
_usb_wifi_map: dict[str, str] = {}
_background: list[asyncio.Task] = []


async def _screen_size(serial: str, ttl: float = 60) -> tuple[int, int]:
    cached = _wm_size_cache.get(serial)
    if cached and time.time() - cached[0] < ttl:
        return cached[1]
    size = await adb.get_screen_size(serial)
    _wm_size_cache[serial] = (time.time(), size)
    return size


async def _scale_xy(serial: str, step: dict) -> tuple[int, int]:
    size = await _screen_size(serial)
    w, h = size or (0, 0)
    x = int(round(float(step["x_pct"]) * w)) if "x_pct" in step else int(float(step.get("x", 0)))
    y = int(round(float(step["y_pct"]) * h)) if "y_pct" in step else int(float(step.get("y", 0)))
    return x, y


async def _input_action(serial: str, action: str, params: dict) -> Optional[str]:
    """执行单台设备的输入动作。

    先经 ensure_awake 守卫（熄屏时注入会 rc=0 但无效，需先唤醒）；
    power 键本身是亮/熄屏开关，例外跳过守卫（否则熄屏时按 power 会先被唤醒、再亮屏，语义错误）。
    返回附加说明（如“设备熄屏已自动唤醒”），正常情况下为 None。
    """
    note = None if action == "key" and str(params.get("keycode", params.get("key", ""))) == "power" \
        else await adb.ensure_awake(serial)
    if action == "tap":
        x, y = await _scale_xy(serial, params)
        await adb.input_tap(serial, x, y)
    elif action == "swipe":
        x1, y1 = await _scale_xy(serial, params)
        p2 = {"x_pct": params.get("x2_pct"), "y_pct": params.get("y2_pct"), "x": params.get("x2"), "y": params.get("y2")}
        x2, y2 = await _scale_xy(serial, {k: v for k, v in p2.items() if v is not None} or {"x": x1, "y": y1})
        await adb.input_swipe(serial, x1, y1, x2, y2, int(params.get("duration_ms", 300)))
    elif action == "text":
        await adb.input_text(serial, str(params.get("text", "")))
    elif action == "key":
        name = str(params.get("keycode", params.get("key", "")))
        code = adb.KEYCODES.get(name)
        if code is None:
            code = int(name)
        await adb.input_keyevent(serial, code)
    else:
        raise ValueError(f"未知输入动作: {action}")
    return note


# ---------- 后台：设备发现循环 ----------

async def _discovery_loop() -> None:
    while True:
        try:
            await refresh_devices()
        except asyncio.CancelledError:
            return
        except Exception as e:
            bus.error(f"设备发现异常: {type(e).__name__}: {e}")
        await asyncio.sleep(DEVICE_REFRESH_INTERVAL)


async def refresh_devices() -> int:
    devices = await adb.list_devices()
    online = {d["serial"]: d for d in devices if d["state"] == "device"}
    for d in devices:
        serial = d["serial"]
        row = db.get_device(serial)
        if row is None:
            db.upsert_device(serial, model=d["model"])
            row = db.get_device(serial)
            bus.info(f"发现新设备: {serial} ({d['model']})")
        else:
            db.touch_device(serial)
        if d["state"] == "device":
            if not mobile_hub.is_mobile(serial) and not ios_hub.is_ios(serial):
                asyncio.create_task(ensure_jar_pushed(serial))  # 预推送(幂等)，打开投屏即免 push
            if time.time() - _info_fetch_at.get(serial, 0) > 300:
                try:
                    info = await adb.get_build_info(serial)
                    w, h = await adb.get_screen_size(serial)
                    db.update_device(serial, model=info["model"] or d["model"],
                                     android_version=info["android_version"],
                                     sdk=info["sdk"], width=w, height=h)
                    _wm_size_cache[serial] = (time.time(), (w, h))
                    _info_fetch_at[serial] = time.time()
                except Exception as e:
                    bus.warn(f"读取设备信息失败 {serial}: {e}")
                    _info_fetch_at[serial] = time.time() - 240
    # 自动将新接入的 USB 设备转为 Wi-Fi (tcpip 5555)，仅在用户开启设置且无活跃投屏时触发
    now = time.time()
    if db.get_setting("auto_usb_wifi", "0") == "1":
        for serial in list(online.keys()):
            if ":" in serial:
                continue
            mapped = _usb_wifi_map.get(serial)
            if mapped and mapped in online:
                continue
            if hub.get(serial) is not None:
                continue
            if now - _usb_wifi_tried_at.get(serial, 0) < 120:
                continue
            _usb_wifi_tried_at[serial] = now
            asyncio.create_task(_auto_usb_to_wifi(serial))
    # WiFi 设备自动重连: 注册表里的无线设备(序列号含 ":")掉线时每 60s 尝试一次
    for row in db.list_devices(include_disabled=False):
        serial = row["serial"]
        if ":" not in serial or serial in online or mobile_hub.is_mobile(serial) or ios_hub.is_ios(serial):
            continue
        if now - _wifi_retry_at.get(serial, 0) < 60:
            continue
        _wifi_retry_at[serial] = now
        try:
            out = await adb.connect(serial)
            bus.info(f"WiFi 重连 {serial}: {out}")
        except Exception as e:
            bus.warn(f"WiFi 重连失败 {serial}: {e}")
    # 自动清理已被 Wi-Fi 接管的未插线 USB 影子记录
    for usb_s, wifi_s in list(_usb_wifi_map.items()):
        if wifi_s in online and usb_s not in online and db.get_device(usb_s):
            if await _remove_device(usb_s):
                bus.info(f"已自动清理已转 Wi-Fi 的旧 USB 记录: {usb_s}")
    # 若开启了“自动清理长期离线设备”，移除离线超过 5 分钟的无用条目
    if db.get_setting("auto_prune_offline", "0") == "1":
        for row in list(db.list_devices(include_disabled=True)):
            s = row["serial"]
            if s in online:
                continue
            ls = row.get("last_seen") or ""
            try:
                age = now - time.mktime(time.strptime(str(ls), "%Y-%m-%d %H:%M:%S"))
            except (ValueError, TypeError):
                age = 999999
            if age > 300:
                if await _remove_device(s):
                    bus.info(f"已自动清理离线设备: {s}")
    return len(online)


async def _remove_device(serial: str) -> bool:
    if mobile_hub.is_mobile(serial):
        sess = mobile_hub.get(serial)
        if sess is not None:
            mobile_hub.unregister(serial, sess)
            with suppress(Exception):
                await sess.ws.close()
    if ios_hub.is_ios(serial):
        await ios_hub.remove(serial)
    client = hub.get(serial)
    if client is not None:
        with suppress(Exception):
            await client.stop("设备已移除")
    if ":" in serial and not mobile_hub.is_mobile(serial) and not ios_hub.is_ios(serial):
        with suppress(Exception):
            await adb.disconnect(serial)
    for cache in (_wm_size_cache, _info_fetch_at, _wifi_retry_at, _usb_wifi_tried_at, _usb_wifi_map):
        cache.pop(serial, None)
    return db.delete_device(serial)


def _record_usb_wifi_history(usb_serial: str, wifi_serial: str, port: int = 5555) -> None:
    if not usb_serial or not wifi_serial:
        return
    _usb_wifi_map[usb_serial] = wifi_serial
    dev = db.get_device(usb_serial)
    model = str((dev or {}).get("model") or "")
    db.upsert_usb_wifi_history(usb_serial, wifi_serial, model=model, port=port)


async def _auto_usb_to_wifi(serial: str) -> None:
    try:
        res = await adb.usb_to_wifi(serial, port=5555)
        if res.get("wifi_serial"):
            _record_usb_wifi_history(serial, res["wifi_serial"], port=int(res.get("port") or 5555))
        if res.get("ok"):
            with suppress(Exception):
                await refresh_devices()
    except Exception as e:
        bus.warn(f"USB 自动转 Wi-Fi 跳过 {serial}: {e}")


# ---------- FastAPI ----------

@asynccontextmanager
async def lifespan(app: FastAPI):
    db.connect()
    _usb_wifi_map.clear()
    for rec in db.list_usb_wifi_history():
        if rec.get("usb_serial") and rec.get("wifi_serial"):
            _usb_wifi_map[rec["usb_serial"]] = rec["wifi_serial"]
    risk_control.load_persisted_risk_states()
    warmup.warmup_manager.set_busy_checker(_is_device_busy_for_warmup)
    if os.environ.get("NARCI_TEST_MODE"):
        bus.info("测试模式: 跳过后台循环")
    else:
        with suppress(Exception):
            seeded = warmup.ensure_default_presets()
            if seeded:
                bus.info(f"已初始化 {len(seeded)} 个常用养号模板方案（默认暂停，按需启动）")
        if adb.server_available():
            with suppress(Exception):
                await adb.ensure_server(force_restart=False)
        with suppress(Exception):
            await ios_hub.load_persisted()
        _background.append(asyncio.create_task(_discovery_loop()))
        _background.append(asyncio.create_task(scheduler.scheduler_loop()))
        _background.append(asyncio.create_task(_health_loop()))
        from .collector import collection_loop
        _background.append(asyncio.create_task(collection_loop()))
    if not db.list_users():
        ph, salt = _auth.hash_password("admin")
        db.create_user("admin", ph, salt, "admin")
        bus.warn("已创建默认管理员: admin / admin —— 请尽快登录修改密码")
    loaded = plugins.load_all()
    if loaded:
        bus.info(f"已加载步骤插件: {', '.join(loaded)}")
    bus.info(f"narciFarm 已启动: http://{HOST}:{PORT}")
    yield
    bus.info("lifespan 关闭: 停止后台任务与投屏会话")
    for t in _background:
        t.cancel()
    await registrar.reg_manager.stop_all()
    await warmup.warmup_manager.stop_all()
    await hub.stop_all()
    await ios_hub.close_all()
    await ios_signer.close_all()
    bus.info("lifespan 关闭完成")


def _is_device_busy_for_warmup(serial: str) -> Optional[str]:
    """检测设备是否正被实时投屏或场景引擎占用，避免自动养号抢夺人工焦点。"""
    c = hub.get(serial)
    if c is not None and getattr(c, "_subscribers", None):
        return "实时投屏中"
    ms = mobile_hub.get(serial)
    if ms is not None and getattr(ms, "_subscribers", None):
        return "伴侣投屏中"
    isess = ios_hub.get(serial)
    if isess is not None and getattr(isess, "_subscribers", None):
        return "iOS投屏中"
    for run in scenario.list_runs():
        if run.get("status") == "running":
            dev = (run.get("devices") or {}).get(serial)
            if dev and dev.get("status") == "running":
                return "场景运行中"
    return None


__version__ = "0.10.0"
app = FastAPI(title="narciFarm", version=__version__, lifespan=lifespan)


def _targets_body(body: dict) -> list[str]:
    serials = body.get("targets") or []
    if body.get("group_id"):
        for g in db.list_groups():
            if g["id"] == body["group_id"]:
                serials = g["members"]
                break
    if not serials:
        raise HTTPException(400, "未指定目标设备")
    return list(dict.fromkeys(serials))


# ---------- 设备 ----------

@app.get("/api/settings")
async def api_settings():
    # getattr 防御: 防止 config 常量缺失/半接线提交导致 500（CI 冒烟测试曾因此失败）
    from . import config as _cfg
    from .config import ADB_PATH, SERVER_JAR, SERVER_VERSION
    return {
        "adb": ADB_PATH, "adb_ok": adb.server_available(),
        "server_jar": str(SERVER_JAR), "server_jar_ok": SERVER_JAR.exists(),
        "scrcpy_version": SERVER_VERSION,
        "max_size": MAX_SIZE, "bitrate": VIDEO_BITRATE, "fps": MAX_FPS,
        "snapshot_interval": SNAPSHOT_INTERVAL,
        "posthog_key": getattr(_cfg, "POSTHOG_KEY", ""),
        "posthog_host": getattr(_cfg, "POSTHOG_HOST", ""),
    }


@app.get("/api/version")
async def api_version():
    return {"version": __version__ or "0.1.0"}


@app.post("/api/diag")
async def api_diag(request: Request):
    """浏览器侧诊断上报（点击/页面错误/UA），写入服务日志，用于定位“点了没反应”类问题。"""
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        data = {}
    ua = str(data.get("ua", ""))[:160]
    path = str(data.get("path", ""))[:40]
    payload = data.get("payload") or {}
    bus.warn(f"[前端诊断] {path} {json.dumps(payload, ensure_ascii=False)[:300]} | UA={ua}")
    return {"ok": True}


@app.get("/api/devices")
async def api_devices(refresh: bool = False, request: Request = None):
    if refresh:
        await refresh_devices()
    adb_list = {d["serial"]: d for d in await adb.list_devices()}
    rows = db.list_devices()
    out = []
    for row in rows:
        d = adb_list.get(row["serial"])
        out.append({**row, "state": d["state"] if d else "absent", "present": d is not None})
    # adb 里出现但注册表没有的（等待下一轮发现补齐，也立即补上）
    known = {r["serial"] for r in rows}
    for serial, d in adb_list.items():
        if serial not in known:
            db.upsert_device(serial, model=d["model"])
            out.append({**(db.get_device(serial) or {"serial": serial}), "state": d["state"], "present": True})
    # 附加远程设备(分布式 Agent)
    remote = {d["serial"]: d for d in db.list_remote_devices()}
    agents = {a["agent_id"]: a for a in db.list_agents()}
    out_serials = {d["serial"] for d in out}
    for serial, rd in remote.items():
        if serial in out_serials:
            continue
        ag = agents.get(rd["agent_id"], {})
        out.append({"serial": serial, "model": rd["model"], "android_version": rd["android_version"],
                    "sdk": rd["sdk"], "width": rd["width"], "height": rd["height"],
                    "state": "remote" if ag.get("last_seen", 0) and (time.time() - ag["last_seen"]) < 45 else "offline",
                    "present": True, "group_id": None, "notes": "", "last_seen": "",
                    "agent_id": rd["agent_id"], "agent_name": ag.get("name", rd["agent_id"])})
    # 非管理员: 只返回自己分区的设备
    user = getattr(request.state, "user", None)
    if user and user.get("role") != "admin":
        mine = set()
        for pid in db.user_partitions(user["id"]):
            mine.update(db.partition_devices(pid))
        out = [d for d in out if d["serial"] in mine]
    # 附加预约状态
    for d in out:
        b = db.active_booking(d["serial"])
        d["booked"] = bool(b)
        d["booked_by_me"] = bool(b and b["user_id"] == user["id"]) if user else False
    return out


@app.get("/api/mobile/connect_info")
async def api_mobile_connect_info(request: Request):
    port = request.url.port or PORT
    raw_ips = [
        ip for ip in adb.get_local_ipv4s()
        if not ip.startswith("127.") and not ip.startswith("169.254.")
    ]
    # 主路由 192.168.* 优先，其次 10.* / 172.*
    raw_ips.sort(key=lambda ip: (0 if ip.startswith("192.168.") else 1, ip))
    urls = [f"http://{ip}:{port}" for ip in raw_ips] or [f"http://127.0.0.1:{port}"]
    return {
        "token": mobile_hub.get_token(),
        "urls": urls,
        "ws_path": "/ws/mobile-agent",
        "connected": [s.to_dict() for s in mobile_hub.sessions()],
        "apk_release_url": "https://github.com/narci2018/narciFarm/actions/workflows/android-agent.yml",
    }


@app.post("/api/mobile/rotate_token")
async def api_mobile_rotate_token():
    return {"ok": True, "token": mobile_hub.rotate_token()}


@app.get("/api/ios/status")
async def api_ios_status():
    return {
        "toolchains": detect_toolchains(),
        "devices": [s.to_dict() for s in ios_hub.sessions()],
    }


@app.get("/api/ios/usb")
async def api_ios_usb():
    devs = await discover_usb_devices()
    return {"toolchains": detect_toolchains(), "devices": devs}


@app.post("/api/ios/usb_pair")
async def api_ios_usb_pair(body: dict = None):
    body = body or {}
    udid = str(body.get("udid") or "").strip()
    if not udid:
        raise HTTPException(400, "缺少 iOS 设备 UDID")
    try:
        return await pair_usb_device(udid)
    except Exception as e:
        raise HTTPException(502, str(e))


@app.post("/api/ios/usb_attach")
async def api_ios_usb_attach(body: dict = None):
    body = body or {}
    udid = str(body.get("udid") or "").strip()
    if not udid:
        raise HTTPException(400, "缺少 iOS 设备 UDID")
    start_wda = bool(body.get("start_wda", False))
    try:
        sess = await ios_hub.attach_usb(udid, start_wda=start_wda)
    except Exception as e:
        raise HTTPException(502, str(e))
    return {"ok": True, "device": sess.to_dict()}


@app.post("/api/ios/connect")
async def api_ios_connect(body: dict = None):
    body = body or {}
    base_url = str(body.get("url") or body.get("base_url") or "").strip()
    if not base_url:
        raise HTTPException(400, "缺少 WDA / DeviceKit 服务地址")
    protocol = str(body.get("protocol") or "auto").strip().lower()
    if protocol not in ("auto", "wda", "devicekit"):
        protocol = "auto"
    mjpeg_url = str(body.get("mjpeg_url") or "").strip()
    serial = str(body.get("serial") or "").strip()
    try:
        sess = await ios_hub.connect(
            base_url,
            protocol=protocol,
            mjpeg_url=mjpeg_url,
            serial=serial,
            persist=True,
        )
    except Exception as e:
        raise HTTPException(502, str(e))
    return {"ok": True, "device": sess.to_dict()}


@app.post("/api/ios/disconnect")
async def api_ios_disconnect(body: dict = None):
    body = body or {}
    serial = str(body.get("serial") or "").strip()
    if not serial:
        raise HTTPException(400, "缺少设备序列号")
    removed = await ios_hub.remove(serial)
    if removed:
        db.delete_device(serial)
    return {"ok": removed, "serial": serial}


@app.post("/api/ios/install_go_ios")
async def api_ios_install_go_ios():
    try:
        return await install_go_ios()
    except Exception as e:
        raise HTTPException(502, str(e))


@app.post("/api/ios/wda_download")
async def api_ios_wda_download():
    try:
        return await download_wda_ipa()
    except Exception as e:
        raise HTTPException(502, str(e))


@app.post("/api/ios/install_plumesign")
async def api_ios_install_plumesign():
    try:
        return await install_plumesign()
    except Exception as e:
        raise HTTPException(502, str(e))


@app.post("/api/ios/prepare_device")
async def api_ios_prepare_device(body: dict = None):
    body = body or {}
    udid = str(body.get("udid") or "").strip()
    if not udid:
        raise HTTPException(400, "缺少 iOS 设备 UDID")
    try:
        return await ios_hub.prepare_ios_device(udid)
    except Exception as e:
        raise HTTPException(502, str(e))


@app.get("/api/ios/apple_accounts")
async def api_ios_apple_accounts():
    try:
        return await ios_signer.list_accounts()
    except Exception as e:
        raise HTTPException(502, str(e))


@app.post("/api/ios/apple_login")
async def api_ios_apple_login(body: dict = None):
    body = body or {}
    email = str(body.get("email") or "").strip()
    password = str(body.get("password") or "")
    try:
        return await ios_signer.start_login(email, password)
    except Exception as e:
        raise HTTPException(400, str(e))


@app.post("/api/ios/apple_login_2fa")
async def api_ios_apple_login_2fa(body: dict = None):
    body = body or {}
    login_id = str(body.get("login_id") or "").strip()
    code = str(body.get("code") or "").strip()
    try:
        return await ios_signer.submit_2fa(login_id, code)
    except Exception as e:
        raise HTTPException(400, str(e))


@app.post("/api/ios/apple_logout")
async def api_ios_apple_logout():
    try:
        return await ios_signer.logout()
    except Exception as e:
        raise HTTPException(502, str(e))


@app.post("/api/ios/sign_install_wda")
async def api_ios_sign_install_wda(body: dict = None):
    body = body or {}
    udid = str(body.get("udid") or "").strip()
    if not udid:
        raise HTTPException(400, "请先选择已插 USB 的 iPhone")
    ipa_path = str(body.get("ipa_path") or "").strip()
    custom_bid = str(body.get("custom_bundle_id") or "").strip()
    try:
        return await ios_signer.sign_and_install_wda(udid, ipa_path=ipa_path, custom_bundle_id=custom_bid)
    except Exception as e:
        raise HTTPException(502, str(e))


@app.post("/api/ios/scan_lan")
async def api_ios_scan_lan(body: dict = None):
    body = body or {}
    raw_cidr = str(body.get("cidr") or "auto").strip()
    is_auto = not raw_cidr or raw_cidr.lower() == "auto"
    cidr_spec = ",".join(adb.detect_local_cidrs()) if is_auto else raw_cidr
    if not cidr_spec:
        return {"ok": True, "scanned": 0, "found": []}
    local_ips = adb.get_local_ipv4s()
    try:
        hosts = adb._expand_cidr_hosts(cidr_spec, max_hosts_per_net=512)
    except ValueError as e:
        raise HTTPException(400, f"网段格式无效: {e}")
    hosts = [h for h in hosts if h not in local_ips]
    if not hosts:
        return {"ok": True, "scanned": 0, "found": []}
    found = await ios_hub.scan_lan(hosts, timeout=float(body.get("timeout", 1.0) or 1.0))
    return {"ok": True, "scanned": len(hosts), "found": found}


@app.websocket("/ws/mobile-agent")
async def ws_mobile_agent(ws: WebSocket):
    await ws.accept()
    token = ws.query_params.get("token", "").strip()
    if not token or token != mobile_hub.get_token():
        with suppress(Exception):
            await ws.send_json({"type": "error", "msg": "配对密钥无效"})
            await ws.close(code=4401)
        return

    sess = None
    try:
        raw_hello = await asyncio.wait_for(ws.receive_text(), timeout=10.0)
        hello = json.loads(raw_hello)
        if not isinstance(hello, dict):
            raise ValueError("hello 必须为 JSON 对象")
        sess = mobile_hub.register(ws, hello)
        db.upsert_device(
            sess.serial,
            model=sess.model,
            android_version=sess.android_version,
            sdk=sess.sdk,
            width=sess.width,
            height=sess.height,
        )
        await sess.send_json({"type": "welcome", "serial": sess.serial})

        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            bdata = msg.get("bytes")
            if bdata:
                sess.on_binary(bdata)
                continue
            tdata = msg.get("text")
            if not tdata:
                continue
            with suppress(json.JSONDecodeError):
                payload = json.loads(tdata)
                mtype = payload.get("type")
                if mtype == "resp":
                    sess.resolve(payload)
                elif mtype == "ping":
                    sess.update_meta(payload)
                    await sess.send_json({"type": "pong", "ts": time.time()})
    except WebSocketDisconnect:
        pass
    except Exception as e:
        bus.warn(f"伴侣 APK WebSocket 断开: {type(e).__name__}: {e}")
    finally:
        if sess is not None:
            mobile_hub.unregister(sess.serial, sess)


@app.get("/api/devices/lan_info")
async def api_lan_info():
    return {
        "cidrs": adb.detect_local_cidrs(),
        "auto_usb_wifi": db.get_setting("auto_usb_wifi", "0") == "1",
        "auto_prune_offline": db.get_setting("auto_prune_offline", "0") == "1",
        "usb_wifi_history": db.list_usb_wifi_history(),
    }


@app.get("/api/devices/usb_wifi_history")
async def api_usb_wifi_history():
    return {"items": db.list_usb_wifi_history()}


@app.delete("/api/devices/usb_wifi_history/{usb_serial}")
async def api_delete_usb_wifi_history(usb_serial: str):
    deleted = db.delete_usb_wifi_history(usb_serial)
    _usb_wifi_map.pop(usb_serial, None)
    return {"ok": True, "deleted": deleted}


@app.put("/api/devices/lan_settings")
async def api_lan_settings(body: dict = None):
    body = body or {}
    if "auto_usb_wifi" in body:
        on = bool(body["auto_usb_wifi"])
        db.set_setting("auto_usb_wifi", "1" if on else "0")
        bus.info(f"USB 自动转 Wi-Fi 设置已更新: {'开启' if on else '关闭'}")
        if on:
            with suppress(Exception):
                await refresh_devices()
    if "auto_prune_offline" in body:
        on_prune = bool(body["auto_prune_offline"])
        db.set_setting("auto_prune_offline", "1" if on_prune else "0")
        bus.info(f"自动清理离线设备设置已更新: {'开启' if on_prune else '关闭'}")
    return {
        "ok": True,
        "auto_usb_wifi": db.get_setting("auto_usb_wifi", "0") == "1",
        "auto_prune_offline": db.get_setting("auto_prune_offline", "0") == "1",
    }


@app.post("/api/devices/scan_lan")
async def api_scan_lan(body: dict = None):
    body = body or {}
    raw_cidr = body.get("cidr")
    port = max(1, min(65535, int(body.get("port", 5555))))
    if not raw_cidr or str(raw_cidr).strip().lower() == "auto":
        cidrs = adb.detect_local_cidrs()
    else:
        cidrs = [c.strip() for c in re.split(r"[\s,;]+", str(raw_cidr)) if c.strip()]
    include_mdns = bool(body.get("mdns", True))
    try:
        found = await adb.scan_lan(",".join(cidrs), port=port, include_mdns=include_mdns)
    except ValueError as e:
        raise HTTPException(400, f"网段格式无效: {e}")
    if found:
        with suppress(Exception):
            await refresh_devices()
    return {"found": found, "cidrs": cidrs, "port": port}


@app.post("/api/devices/connect")
async def api_connect_device(body: dict = None):
    body = body or {}
    serial = str(body.get("serial") or "").strip()
    if not serial:
        host = str(body.get("host") or "").strip()
        port = max(1, min(65535, int(body.get("port", 5555))))
        if host:
            serial = host if ":" in host else f"{host}:{port}"
    if not serial:
        raise HTTPException(400, "请输入设备 IP:端口")
    out = await adb.connect(serial)
    ok = "connected" in out.lower()
    if ok:
        db.touch_usb_wifi_history_by_wifi(serial)
        with suppress(Exception):
            await refresh_devices()
    return {"ok": ok, "serial": serial, "out": out}


@app.post("/api/devices/pair")
async def api_pair_device(body: dict = None):
    body = body or {}
    addr = str(body.get("addr") or "").strip()
    host = str(body.get("host") or "").strip()
    pair_port = body.get("pair_port") or body.get("port")
    if not addr:
        if host and ":" in host:
            addr = host
        elif host and pair_port:
            addr = f"{host}:{max(1, min(65535, int(pair_port)))}"
    code = str(body.get("code") or "").strip()
    if not addr or ":" not in addr:
        raise HTTPException(400, "请输入配对 IP 和端口（如 192.168.11.88:37123）")
    if not code:
        raise HTTPException(400, "请输入 6 位无线调试配对码")
    try:
        pair_out = await adb.pair(addr, code)
    except adb.AdbError as e:
        raise HTTPException(400, str(e))

    paired = "successfully paired" in pair_out.lower()
    connected_ep = ""
    connect_out = ""
    ip_only = addr.partition(":")[0]

    if paired:
        connect_addr = str(body.get("connect_addr") or "").strip()
        connect_port = body.get("connect_port")
        if not connect_addr and connect_port:
            connect_addr = f"{ip_only}:{max(1, min(65535, int(connect_port)))}"
        if not connect_addr:
            await asyncio.sleep(0.5)
            for ep in await adb.discover_mdns_targets():
                if ep.startswith(ip_only + ":") and ep != addr:
                    connect_addr = ep
                    break
        if connect_addr:
            try:
                connect_out = await adb.connect(connect_addr)
                if "connected" in connect_out.lower():
                    connected_ep = connect_addr
            except adb.AdbError as e:
                connect_out = str(e)
        with suppress(Exception):
            await refresh_devices()

    return {
        "ok": paired,
        "addr": addr,
        "pair_out": pair_out,
        "connected": connected_ep,
        "connect_out": connect_out,
    }


@app.post("/api/devices/{serial}/tcpip")
async def api_device_tcpip(serial: str, body: dict = None):
    body = body or {}
    port = max(1, min(65535, int(body.get("port", 5555))))
    out = await adb.enable_tcpip(serial, port=port)
    return {"ok": True, "port": port, "out": out}


@app.post("/api/devices/{serial}/usb_to_wifi")
async def api_device_usb_to_wifi(serial: str, body: dict = None):
    body = body or {}
    port = max(1, min(65535, int(body.get("port", 5555))))
    try:
        res = await adb.usb_to_wifi(serial, port=port)
    except adb.AdbError as e:
        raise HTTPException(400, str(e))
    if res.get("wifi_serial"):
        _record_usb_wifi_history(serial, res["wifi_serial"], port=int(res.get("port") or port))
    if res.get("ok"):
        with suppress(Exception):
            await refresh_devices()
    return res


@app.post("/api/devices/refresh")
async def api_refresh():
    n = await refresh_devices()
    return {"online": n}


@app.post("/api/devices/prune_offline")
async def api_prune_offline(body: dict = None):
    body = body or {}
    include_local_ghosts = bool(body.get("include_local_ghosts", True))
    adb_list = await adb.list_devices()
    online = {d["serial"] for d in adb_list if d["state"] == "device"}
    has_emulator = any(s.startswith("emulator-") for s in online)
    local_ips = adb.get_local_ipv4s()
    removed: list[str] = []
    for row in list(db.list_devices(include_disabled=True)):
        s = row["serial"]
        ip_part = s.partition(":")[0] if ":" in s else ""
        is_local_ghost = include_local_ghosts and has_emulator and bool(ip_part) and ip_part in local_ips
        if s not in online or is_local_ghost:
            if await _remove_device(s):
                removed.append(s)
    if removed:
        bus.info(f"已手动清理 {len(removed)} 台离线/无效设备: {', '.join(removed)}")
    return {"ok": True, "removed": removed, "count": len(removed)}


@app.put("/api/devices/{serial}")
async def api_update_device(serial: str, body: dict):
    db.update_device(serial, **{k: v for k, v in body.items() if k in ("notes", "disabled", "group_id")})
    return db.get_device(serial)


@app.delete("/api/devices/{serial}")
async def api_delete_device(serial: str):
    deleted = await _remove_device(serial)
    bus.info(f"移除设备记录 {serial}: {'成功' if deleted else '未找到'}")
    return {"ok": True, "serial": serial, "deleted": deleted}


@app.get("/api/devices/{serial}/stream_stats")
async def api_stream_stats(serial: str):
    client = hub.get(serial)
    if not client:
        return {"active": False}
    return {"active": True, "fps": round(client.fps(), 1), "frames": client.frames,
            "width": client.width, "height": client.height,
            "dropped_clients": len(hub._subscribers.get(serial, ()))}


# ---------- 应用管理 ----------

@app.get("/api/devices/{serial}/apps")
async def api_apps(serial: str):
    if db.agent_of(serial):
        r = await _proxy_to_agent(serial, "apps", {})
        return {"apps": r.get("apps", [])}
    apps = await adb.list_apps(serial)
    return {"apps": apps}


@app.post("/api/devices/{serial}/apps/{package}/launch")
async def api_app_launch(serial: str, package: str):
    await adb.launch_app(serial, package)
    return {"ok": True}


@app.post("/api/devices/{serial}/apps/{package}/stop")
async def api_app_stop(serial: str, package: str):
    await adb.stop_app(serial, package)
    return {"ok": True}


@app.post("/api/devices/{serial}/apps/{package}/uninstall")
async def api_app_uninstall(serial: str, package: str):
    out = await adb.uninstall_app(serial, package)
    return {"ok": True, "out": out}


@app.post("/api/devices/{serial}/disable")
async def api_disable_device(serial: str, body: dict):
    db.update_device(serial, disabled=1 if body.get("disabled") else 0)
    return {"ok": True}


@app.get("/api/devices/{serial}/info")
async def api_device_info(serial: str):
    info = await adb.get_build_info(serial)
    battery = await adb.get_battery(serial)
    size = await _screen_size(serial, ttl=10)
    focus = ""
    with suppress(Exception):
        focus = await adb.get_current_focus(serial)
    return {**info, "battery": battery, "size": size, "focus": focus}


@app.post("/api/devices/{serial}/shell")
async def api_shell(serial: str, body: dict):
    cmd = str(body.get("cmd", "")).strip()
    if not cmd:
        raise HTTPException(400, "命令为空")
    if db.agent_of(serial):
        r = await _proxy_to_agent(serial, "shell", {"cmd": cmd, "timeout": body.get("timeout", 20)})
        return {"rc": r.get("rc", -1), "out": r.get("out", "")}
    timeout = float(body.get("timeout", 20))
    rc, out = await adb.shell(serial, cmd, timeout=timeout)
    return {"rc": rc, "out": out}


@app.post("/api/input")
async def api_input_multi(body: dict):
    """统一交互注入入口（重构后 PC 操作手机的唯一链路）。

    body: {serials: [...], action: tap|swipe|text|key, params: {...}}
    全部走 adb 控制面（与批量操作/群发同一条已被验证的路径），逐台执行并记录日志。
    """
    serials = body.get("serials") or []
    action = body.get("action")
    params = body.get("params", {})
    if not serials:
        raise HTTPException(400, "未指定目标设备")
    if action not in ("tap", "swipe", "text", "key"):
        raise HTTPException(400, f"不支持的操作: {action}")

    async def one(serial: str) -> dict:
        try:
            note = await _input_action(serial, action, params)
            bus.info(f"[{serial}] 注入[adb] {action} {json.dumps(params, ensure_ascii=False)[:100]}")
            return {"ok": True, **({"note": note} if note else {})}
        except adb.AdbError as e:
            bus.error(f"[{serial}] 注入失败: {e}")
            return {"ok": False, "error": str(e)}
        except Exception as e:  # noqa: BLE001
            bus.error(f"[{serial}] 注入异常: {type(e).__name__}: {e}")
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    pairs = await asyncio.gather(*(one(s) for s in serials))
    results = dict(zip(serials, pairs))
    return {"ok": all(r["ok"] for r in results.values()), "results": results}


@app.post("/api/devices/{serial}/input")
async def api_input(serial: str, body: dict, request: Request):
    _booking_guard(serial, request.state.user)
    if db.agent_of(serial):
        r = await _proxy_to_agent(serial, "input", {"action": body.get("action"), "params": body.get("params", {})})
        db.add_usage_counter(request.state.user["id"], serial, control=1)
        return {"ok": r.get("ok", False), **({"error": r["error"]} if r.get("error") else {})}
    db.add_usage_counter(request.state.user["id"], serial, control=1)
    try:
        note = await _input_action(serial, body["action"], body.get("params", {}))
    except adb.AdbError as e:
        bus.error(f"[{serial}] 注入失败: {e}")
        return {"ok": False, "error": str(e)}
    bus.info(f"[{serial}] 注入[adb] {body['action']} {json.dumps(body.get('params', {}), ensure_ascii=False)[:100]}")
    return {"ok": True, **({"note": note} if note else {})}


@app.post("/api/broadcast")
async def api_broadcast(body: dict, request: Request):
    _booking_guard_multi(body.get("targets", []), request.state.user)
    targets = _targets_body(body)
    action = body.get("action", "tap")
    params = body.get("params", {})

    local, remote = _split_local_remote(targets)

    async def one(serial: str):
        try:
            note = await _input_action(serial, action, params)
            return serial, None, note
        except Exception as e:
            return serial, str(e), None

    async def one_remote(serial: str):
        try:
            r = await _proxy_to_agent(serial, "input", {"action": action, "params": params})
            return serial, (r.get("error") if not r.get("ok") else None), None
        except Exception as e:
            return serial, str(e), None

    results = await asyncio.gather(*(one(x) for x in local), *(one_remote(x) for x in remote))
    failed = {s: err for s, err, _ in results if err}
    notes = {s: n for s, _, n in results if n}
    return {"ok": not failed, "sent": len(targets) - len(failed), "failed": failed, "notes": notes}


@app.post("/api/devices/{serial}/screenshot")
async def api_screenshot_save(serial: str):
    if db.agent_of(serial):
        r = await _proxy_to_agent(serial, "screenshot", {})
        if r.get("ok") and r.get("image_base64"):
            data = base64.b64decode(r["image_base64"])
        else:
            raise HTTPException(502, r.get("error", "Agent 截图失败"))
    else:
        data = await adb.screenshot_bytes(serial)
    name = f"{serial}_{time.strftime('%Y%m%d_%H%M%S')}.png"
    path = CAPTURES_DIR / name
    path.write_bytes(data)
    return {"file": name, "url": f"/captures/{name}"}


@app.get("/api/devices/{serial}/screenshot.png")
async def api_screenshot_live(serial: str):
    data = await adb.screenshot_bytes(serial)
    return Response(content=data, media_type="image/png")


@app.post("/api/devices/{serial}/install")
async def api_install(serial: str, apk: UploadFile = File(...), args: str = Form("")):
    extra = [a for a in args.split() if a]
    dest = UPLOADS_DIR / Path(str(apk.filename or "app.apk")).name
    with open(dest, "wb") as f:
        while chunk := await apk.read(1 << 20):
            f.write(chunk)
    try:
        out = await app_hub.install_package_file(serial, dest, extra_args=extra)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"out": out}


@app.post("/api/devices/{serial}/push")
async def api_push(serial: str, file: UploadFile = File(...), remote: str = Form(...)):
    dest = UPLOADS_DIR / file.filename
    with open(dest, "wb") as f:
        while chunk := await file.read(1 << 20):
            f.write(chunk)
    await adb.push(serial, str(dest), remote)
    return {"ok": True}


@app.post("/api/devices/{serial}/stay_awake")
async def api_stay_awake(serial: str, body: dict):
    await adb.stay_awake(serial, bool(body.get("on", True)))
    return {"ok": True}


# ---------- 分组 ----------

@app.get("/api/groups")
async def api_groups():
    return db.list_groups()


@app.post("/api/groups")
async def api_create_group(body: dict):
    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "分组名为空")
    return db.create_group(name)


@app.delete("/api/groups/{group_id}")
async def api_delete_group(group_id: int):
    db.delete_group(group_id)
    return {"ok": True}


@app.post("/api/groups/{group_id}/members")
async def api_set_members(group_id: int, body: dict):
    db.set_group_members(group_id, body.get("serials", []))
    return {"ok": True}


# ---------- 场景 ----------

@app.get("/api/scenarios")
async def api_scenarios():
    return db.list_scenarios()


@app.post("/api/scenarios")
async def api_create_scenario(body: dict):
    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "场景名为空")
    steps = body.get("steps", [])
    try:
        scenario.validate_steps(steps)
    except scenario.ScenarioError as e:
        raise HTTPException(400, str(e))
    repeat = int(body.get("repeat_count", 1))
    if db.query_one("SELECT id FROM scenarios WHERE name=?", (name,)):
        raise HTTPException(400, f"场景已存在: {name}")
    return db.create_scenario(name, json.dumps(steps, ensure_ascii=False), repeat)


@app.put("/api/scenarios/{scenario_id}")
async def api_update_scenario(scenario_id: int, body: dict):
    if not db.get_scenario(scenario_id):
        raise HTTPException(404, "场景不存在")
    steps = body.get("steps")
    if steps is not None:
        try:
            scenario.validate_steps(steps)
        except scenario.ScenarioError as e:
            raise HTTPException(400, str(e))
    db.update_scenario(scenario_id,
                       name=body.get("name"),
                       steps=json.dumps(steps, ensure_ascii=False) if steps is not None else None,
                       repeat_count=body.get("repeat_count"))
    return db.get_scenario(scenario_id)


@app.delete("/api/scenarios/{scenario_id}")
async def api_delete_scenario(scenario_id: int):
    db.delete_scenario(scenario_id)
    return {"ok": True}


@app.post("/api/scenarios/{scenario_id}/run")
async def api_run_scenario(scenario_id: int, body: dict):
    sc = db.get_scenario(scenario_id)
    if not sc:
        raise HTTPException(404, "场景不存在")
    targets = _targets_body(body)
    online = {d["serial"] for d in await adb.list_devices() if d["state"] == "device"}
    targets = [s for s in targets if s in online]
    if not targets:
        raise HTTPException(400, "目标设备均不在线")
    steps = json.loads(sc["steps"])
    repeat = int(body.get("repeat_count") or sc.get("repeat_count") or 1)
    local, remote = _split_local_remote(targets)
    if remote:
        r = await _proxy_to_agent(remote[0], "scenario_run",
                                  {"steps": steps, "repeat_count": repeat, "vars": body.get("vars") or {},
                                   "targets": remote})
        if not r.get("ok"):
            raise HTTPException(502, r.get("error", "Agent 场景执行失败"))
        return {"run_id": r.get("run_id"), "targets": targets, "remote": True}
    run_id = await scenario.start_run(
        steps, repeat, local, body.get("vars"), scenario_name=sc["name"],
        collect_metrics=bool(body.get("collect_metrics")),
        metrics_interval=float(body.get("metrics_interval", 2.0)))
    return {"run_id": run_id, "targets": targets}


@app.get("/api/runs")
async def api_runs():
    await scenario.cleanup_finished()
    return scenario.list_runs()


@app.post("/api/runs/{run_id}/abort")
async def api_abort_run(run_id: str):
    ok = await scenario.abort_run(run_id)
    if not ok:
        raise HTTPException(404, "运行不存在或已结束")
    return {"ok": True}


# ---------- 测试报告 ----------

@app.get("/api/reports")
async def api_reports(_=Depends(_auth.require_user)):
    return reports.list_reports()


@app.get("/api/reports/{report_id}.html")
async def api_report_html(report_id: str, _=Depends(_auth.require_user)):
    from fastapi.responses import HTMLResponse
    rep = reports.load_report(report_id)
    if rep is None:
        raise HTTPException(404, "报告不存在")
    return HTMLResponse(reports.render_html(rep))


@app.get("/api/reports/{report_id}.xml")
async def api_report_junit(report_id: str, _=Depends(_auth.require_user)):
    from fastapi.responses import Response
    rep = reports.load_report(report_id)
    if rep is None:
        raise HTTPException(404, "报告不存在")
    return Response(reports.render_junit(rep), media_type="application/xml")


@app.get("/api/reports/{report_id}")
async def api_report(report_id: str, _=Depends(_auth.require_user)):
    rep = reports.load_report(report_id)
    if rep is None:
        raise HTTPException(404, "报告不存在")
    return rep


@app.delete("/api/reports/{report_id}")
async def api_delete_report(report_id: str, _=Depends(_auth.require_admin)):
    if not reports.delete_report(report_id):
        raise HTTPException(404, "报告不存在")
    return {"ok": True}


@app.post("/api/devices/{serial}/resolve-at")
async def api_resolve_at(serial: str, body: dict, _=Depends(_auth.require_user)):
    """把归一化坐标解析为控件选择器（录制时把坐标点击升级为控件定位）。"""
    x_pct = float(body.get("x_pct", 0) or 0)
    y_pct = float(body.get("y_pct", 0) or 0)
    size = await adb.get_screen_size(serial)
    w, h = size or (0, 0)
    x = int(round(x_pct * w))
    y = int(round(y_pct * h))
    el = await adb.find_element_at(serial, x, y)
    if el is None:
        return {"found": False, "x": x, "y": y, "size": [w, h]}
    sel = adb.selector_from_element(el)
    return {
        "found": sel is not None,
        "selector": sel,
        "center": el.get("center"),
        "x": x, "y": y, "size": [w, h],
        "element": {"text": el.get("text", ""), "id": el.get("id", ""),
                    "desc": el.get("desc", ""), "class": el.get("class", "")},
    }


# ---------- 批量快捷操作 ----------

# 批量操作：action -> (是否需参数, 参数名, 单设备执行函数)
_BATCH_ACTIONS = {
    "reboot":     (False, None, None),
    "power_off":  (False, None, None),
    "lock":       (False, None, None),
    "unlock":     (False, None, None),
    "locate":     (False, None, None),
    "airplane_on":  (False, None, None),
    "airplane_off": (False, None, None),
    "kill_app":   (True, "package", None),
    "clear_data": (True, "package", None),
    "stay_awake": (False, None, None),
}


async def _run_batch_action(serial: str, action: str, params: dict) -> dict:
    if action == "reboot":
        await adb.reboot_device(serial)
    elif action == "power_off":
        await adb.power_off(serial)
    elif action == "lock":
        await adb.lock_device(serial)
    elif action == "unlock":
        await adb.unlock_device(serial)
    elif action == "locate":
        await adb.locate_device(serial)
    elif action == "airplane_on":
        await adb.set_airplane_mode(serial, True)
    elif action == "airplane_off":
        await adb.set_airplane_mode(serial, False)
    elif action == "kill_app":
        return {"killed": await adb.kill_process(serial, params["package"])}
    elif action == "clear_data":
        return {"cleared": await adb.clear_app_data(serial, params["package"])}
    elif action == "stay_awake":
        await adb.stay_awake(serial)
    else:
        raise HTTPException(400, f"未知批量操作: {action}")
    return {"ok": True}


@app.post("/api/batch/action")
async def api_batch_action(body: dict, _=Depends(_auth.require_user)):
    """对多台设备执行快捷操作（重启/飞行模式/找机/清数据等）。"""
    targets = _targets_body(body)
    action = str(body.get("action", "")).strip()
    if action not in _BATCH_ACTIONS:
        raise HTTPException(400, f"未知批量操作: {action}")
    need_param, param_name, _ = _BATCH_ACTIONS[action]
    params = {}
    if need_param:
        params[param_name] = str(body.get(param_name, "")).strip()
        if not params[param_name]:
            raise HTTPException(400, f"缺少参数: {param_name}")
    online = {d["serial"] for d in await adb.list_devices() if d["state"] == "device"}
    targets = [t for t in targets if t in online]
    if not targets:
        raise HTTPException(400, "目标设备均不在线")
    results = {}
    for serial in targets:
        try:
            results[serial] = {"ok": True, **(await _run_batch_action(serial, action, params))}
        except HTTPException:
            raise
        except Exception as e:
            results[serial] = {"ok": False, "error": str(e)}
    return {"action": action, "targets": targets, "results": results}


@app.get("/api/batch/actions")
async def api_batch_actions(_=Depends(_auth.require_user)):
    """可用的批量操作清单（供前端渲染按钮）。"""
    return [{"action": a, "needs_param": n, "param": p}
            for a, (n, p, _) in _BATCH_ACTIONS.items()]


# ---------- 设备托管（Device Owner / MDM 层） ----------

@app.get("/api/devices/{serial}/policy")
async def api_device_policy(serial: str, _=Depends(_auth.require_user)):
    """设备托管状态（是否有 Device Owner、锁定的应用、相机/恢复出厂/截屏限制）。"""
    return await devicepolicy.policy_status(serial)


@app.get("/api/policy/commands")
async def api_policy_commands(_=Depends(_auth.require_user)):
    """支持的设备托管策略命令。"""
    return {"commands": list(devicepolicy.POLICY_COMMANDS),
            "action": devicepolicy.POLICY_ACTION}


@app.post("/api/devices/{serial}/ca-cert")
async def api_install_ca_cert(serial: str, file: UploadFile = File(...),
                             _=Depends(_auth.require_admin)):
    """上传并安装 CA 证书：先推到设备，再让 DPC 安装（Device Owner 才有效）。"""
    from .config import UPLOADS_DIR
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    data = await file.read()
    if not data:
        raise HTTPException(400, "证书文件为空")
    name = file.filename or "ca.crt"
    if not name.lower().endswith((".crt", ".pem", ".cer", ".der")):
        raise HTTPException(400, "仅支持 .crt/.pem/.cer/.der")
    saved = UPLOADS_DIR / f"{serial}_{name}"
    saved.write_bytes(data)
    remote = f"/data/local/tmp/{serial}_{name}"
    try:
        await devicepolicy.push_ca_cert(serial, str(saved), remote)
    except adb.AdbError as e:
        raise HTTPException(400, f"推送证书失败: {e}")
    result = await devicepolicy.send_policy_command(
        serial, "install_ca_cert", {"path": remote, "alias": name})
    return {"ok": True, "path": remote, "alias": name, "owner": result.get("owner")}


@app.post("/api/devices/{serial}/policy/provision")
async def api_policy_provision(serial: str, body: dict, _=Depends(_auth.require_admin)):
    """把指定 DPC 设为 Device Owner（设备需未配置账号且未设置过 DO）。"""
    component = str(body.get("component", "")).strip()
    if not component:
        raise HTTPException(400, "缺少 component")
    try:
        return await devicepolicy.set_device_owner(serial, component)
    except adb.AdbError as e:
        raise HTTPException(400, str(e))


@app.post("/api/devices/{serial}/policy/deprovision")
async def api_policy_deprovision(serial: str, body: dict, _=Depends(_auth.require_admin)):
    """移除 Device Owner。"""
    component = str(body.get("component", "")).strip()
    if not component:
        raise HTTPException(400, "缺少 component")
    try:
        return await devicepolicy.remove_device_owner(serial, component)
    except adb.AdbError as e:
        raise HTTPException(400, str(e))


@app.post("/api/devices/{serial}/policy/command")
async def api_policy_command(serial: str, body: dict, _=Depends(_auth.require_admin)):
    """下发设备托管策略命令（需设备已设置 Device Owner）。"""
    command = str(body.get("command", "")).strip()
    if not command:
        raise HTTPException(400, "缺少 command")
    try:
        return await devicepolicy.send_policy_command(
            serial, command, body.get("params") or {})
    except adb.AdbError as e:
        raise HTTPException(400, str(e))


# ---------- 弱网模拟 ----------

_netlimit = {
    "proxy": None,
    "targets": [],
    "rate_kbps": 0.0,
    "latency_ms": 0,
    "loss_pct": 0.0,
    "host": "",
    "port": 0,
}


def _local_ip() -> str:
    """探测本机在设备所在局域网的 IP（供设备回连代理）。"""
    import socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        sock.close()


async def _netlimit_start(targets: list, body: dict) -> dict:
    from .netlimit import ThrottleProxy
    rate = max(1.0, float(body.get("rate_kbps", 500)))
    latency = max(0, int(body.get("latency_ms", 0) or 0))
    loss = max(0.0, min(95.0, float(body.get("loss_pct", 0) or 0)))
    host = str(body.get("host") or _local_ip())

    if _netlimit["proxy"] is None:
        _netlimit["proxy"] = ThrottleProxy(rate_kbps=rate, latency_ms=latency,
                                           loss_pct=loss, host="0.0.0.0")
        await _netlimit["proxy"].start()
    _netlimit.update(targets=targets, rate_kbps=rate, latency_ms=latency,
                     loss_pct=loss, host=host, port=_netlimit["proxy"].port)

    online = {d["serial"] for d in await adb.list_devices() if d["state"] == "device"}
    applied = []
    for serial in targets:
        if serial not in online:
            continue
        try:
            await adb.set_global_proxy(serial, host, _netlimit["proxy"].port)
            applied.append(serial)
        except adb.AdbError as e:
            bus.warn(f"弱网模拟设置代理失败 {serial}: {e}")
    _netlimit["targets"] = applied
    return {
        "ok": True, "applied": applied, "skipped": [t for t in targets if t not in applied],
        "proxy": f"{host}:{_netlimit['proxy'].port}",
        "rate_kbps": rate, "latency_ms": latency, "loss_pct": loss,
    }


async def _netlimit_stop(targets: list) -> dict:
    cleared = []
    for serial in targets:
        with suppress(adb.AdbError):
            await adb.clear_global_proxy(serial)
            cleared.append(serial)
    remaining = [t for t in _netlimit["targets"] if t not in cleared]
    if not remaining and _netlimit["proxy"] is not None:
        _netlimit["proxy"].stop()
        _netlimit["proxy"] = None
        _netlimit.update(targets=[], rate_kbps=0.0, latency_ms=0, loss_pct=0.0,
                         host="", port=0)
    else:
        _netlimit["targets"] = remaining
    return {"ok": True, "cleared": cleared}


@app.get("/api/netlimit/status")
async def api_netlimit_status(_=Depends(_auth.require_user)):
    return dict(_netlimit, running=_netlimit["proxy"] is not None)


@app.post("/api/netlimit/start")
async def api_netlimit_start(body: dict, _=Depends(_auth.require_user)):
    targets = _targets_body(body)
    return await _netlimit_start(targets, body)


@app.post("/api/netlimit/stop")
async def api_netlimit_stop(body: dict, _=Depends(_auth.require_user)):
    targets = _targets_body(body)
    return await _netlimit_stop(targets)


# ---------- 控件树 / 元素定位 ----------

@app.get("/api/plugins")
async def api_plugins(_=Depends(_auth.require_user)):
    """已注册的步骤插件（内置步骤不在此列）。"""
    from .plugins import REGISTRY
    builtin = {
        "tap", "swipe", "text", "key", "back", "home", "launch", "stop_app", "shell", "wait",
        "screenshot", "tap_text", "loop", "wait_text", "assert_text", "rand_wait", "start_activity",
        "tap_image", "wait_image", "assert_image", "find_image", "ocr_tap", "ocr_get", "ocr_find",
        "tap_el", "wait_el", "assert_el", "swipe_el", "assert_value",
    }
    return {
        "builtin": sorted(builtin),
        "plugins": [p for p in REGISTRY.list() if p["name"] not in builtin],
        "plugin_dir": str(plugins.plugin_dir()),
    }


@app.get("/api/devices/{serial}/hierarchy")
async def api_hierarchy(serial: str, _=Depends(_auth.require_user)):
    nodes = await adb.dump_hierarchy(serial)
    return {"serial": serial, "nodes": nodes, "count": len(nodes)}


@app.get("/api/devices/{serial}/elements")
async def api_find_elements(serial: str, kind: str = "text", value: str = "",
                           contains: bool = False, _=Depends(_auth.require_user)):
    try:
        els = await adb.find_elements(serial, kind, value, contains=contains)
    except adb.AdbError as e:
        raise HTTPException(400, str(e))
    return {"serial": serial, "kind": kind, "value": value, "count": len(els), "elements": els}


@app.post("/api/devices/{serial}/ocr")
async def api_device_ocr(serial: str, body: dict, _=Depends(_auth.require_user)):
    """在设备上做 OCR，返回带边界框/置信度的识别结果。"""
    target = body.get("target")
    region = body.get("region")
    if isinstance(region, (list, tuple)) and len(region) == 4:
        region = tuple(int(v) for v in region)
    else:
        region = None
    results = await vision.ocr_find_on_device(serial, target=target, region=region)
    return {"serial": serial, "count": len(results), "matches": results}


@app.post("/api/devices/{serial}/match-image")
async def api_match_image(serial: str, body: dict, _=Depends(_auth.require_user)):
    """在设备上做多结果/多尺度模板匹配（用于阈值与尺度调优）。"""
    path = vision.resolve_template(str(body["image"]))
    res = await vision.match_all_on_device(
        serial, path,
        float(body.get("threshold", 0.8)),
        max_results=int(body.get("max_results", 1)),
        region=body.get("region"),
        scales=body.get("scales"),
    )
    return {"serial": serial, "count": len(res), "matches": res}


# ---------- 调度 ----------

@app.get("/api/schedules")
async def api_schedules():
    return db.list_schedules()


@app.post("/api/schedules")
async def api_create_schedule(body: dict):
    name = str(body.get("name", "")).strip() or "未命名调度"
    kind = body.get("kind", "interval")
    value = str(body.get("value", "3600"))
    nxt = scheduler.next_run_for(kind, value)
    return db.create_schedule(name, int(body["scenario_id"]),
                              json.dumps(body.get("target", {}), ensure_ascii=False),
                              kind, value, nxt)


@app.put("/api/schedules/{schedule_id}")
async def api_update_schedule(schedule_id: int, body: dict):
    if not db.get_schedule(schedule_id):
        raise HTTPException(404, "调度不存在")
    fields = {k: body[k] for k in ("name", "kind", "value", "enabled") if k in body}
    if "scenario_id" in body:
        fields["scenario_id"] = int(body["scenario_id"])
    if "target" in body:
        fields["target"] = json.dumps(body["target"], ensure_ascii=False)
    if "kind" in fields or "value" in fields:
        cur = db.get_schedule(schedule_id)
        kind = fields.get("kind", cur["kind"])
        value = str(fields.get("value", cur["value"]))
        fields["next_run"] = scheduler.next_run_for(kind, value)
    db.update_schedule(schedule_id, **fields)
    return db.get_schedule(schedule_id)


@app.delete("/api/schedules/{schedule_id}")
async def api_delete_schedule(schedule_id: int):
    db.delete_schedule(schedule_id)
    return {"ok": True}


# ---------- 截图库 ----------

@app.get("/api/captures")
async def api_captures():
    files = sorted(CAPTURES_DIR.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
    return [{"file": p.name, "url": f"/captures/{p.name}", "size": p.stat().st_size} for p in files[:200]]


# ---------- WebSocket：事件流 ----------

@app.websocket("/ws/events")
async def ws_events(ws: WebSocket):
    await ws.accept()
    q = await bus.subscribe()
    try:
        for ev in bus.recent(100):
            await ws.send_json(ev)
        while True:
            ev = await q.get()
            await ws.send_json(ev)
    except WebSocketDisconnect:
        pass
    finally:
        bus.unsubscribe(q)


# ---------- WebSocket：投屏桥接 ----------

@app.websocket("/ws/mirror/{serial}")
async def ws_mirror(ws: WebSocket, serial: str):
    await ws.accept()
    user = _auth.user_from_token(ws.query_params.get("token"))
    if not user:
        await ws.send_json({"type": "error", "msg": "未登录"})
        await ws.close()
        return
    usage_id = db.start_usage_session(user["id"], user["username"], serial)
    # 远程设备: 中继到所属 Agent 的投屏 WS
    if db.agent_of(serial):
        try:
            await _proxy_mirror(ws, serial, db.agent_of(serial), ws.query_params.get("quality", "medium"))
        finally:
            db.end_usage_session(usage_id)
        return
    # 免开发者模式伴侣 APK 设备: 订阅反向 WS 推送的 H.264 视频流
    if mobile_hub.is_mobile(serial):
        sess = mobile_hub.get(serial)
        if sess is None:
            await ws.send_json({"type": "error", "msg": "伴侣 APK 设备未在线"})
            await ws.close()
            db.end_usage_session(usage_id)
            return
        quality = ws.query_params.get("quality", "medium")
        try:
            queue = await sess.subscribe(quality)
        except Exception as e:
            bus.error(f"[{serial}] 伴侣 APK 投屏启动失败: {e}")
            with suppress(Exception):
                await ws.send_json({"type": "error", "msg": str(e)})
            await ws.close()
            db.end_usage_session(usage_id)
            return
        send_lock = asyncio.Lock()
        if sess.width:
            await ws.send_json({"type": "session", "width": sess.width, "height": sess.height})
        await ws.send_json({"type": "device", "name": sess.model, "fps": round(sess.fps(), 1)})
        writer_task = asyncio.create_task(_mirror_writer(ws, queue, send_lock))
        try:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                text = msg.get("text")
                if not text:
                    continue
                with suppress(json.JSONDecodeError):
                    data = json.loads(text)
                    act = data.get("action")
                    if act == "stats":
                        async with send_lock:
                            await ws.send_json({
                                "type": "stats",
                                "fps": round(sess.fps(), 1),
                                "frames": 0,
                                "width": sess.width,
                                "height": sess.height,
                            })
                    elif act in ("tap", "swipe", "text", "key"):
                        try:
                            _booking_guard(serial, user)
                            await _input_action(serial, act, data)
                        except Exception as e:  # noqa: BLE001
                            bus.error(f"[{serial}] 处理投屏指令 {act} 失败: {e}")
                    elif act == "set_clipboard" and data.get("paste") and data.get("text"):
                        try:
                            _booking_guard(serial, user)
                            await _input_action(serial, "text", {"text": str(data["text"])})
                        except Exception as e:  # noqa: BLE001
                            bus.error(f"[{serial}] 处理投屏指令 {act} 失败: {e}")
        except WebSocketDisconnect:
            pass
        finally:
            db.end_usage_session(usage_id)
            await sess.unsubscribe(queue)
            writer_task.cancel()
        return
    # iOS 设备 (WDA / DeviceKit-iOS): 订阅独立 MJPEG / 截图转换帧 (0x04)
    if ios_hub.is_ios(serial):
        sess = ios_hub.get(serial)
        if sess is None:
            await ws.send_json({"type": "error", "msg": "iOS 设备未在线"})
            await ws.close()
            db.end_usage_session(usage_id)
            return
        quality = ws.query_params.get("quality", "medium")
        try:
            queue = await sess.subscribe(quality)
        except Exception as e:
            bus.error(f"[{serial}] iOS 投屏启动失败: {e}")
            with suppress(Exception):
                await ws.send_json({"type": "error", "msg": str(e)})
            await ws.close()
            db.end_usage_session(usage_id)
            return
        send_lock = asyncio.Lock()
        if sess.width:
            await ws.send_json({"type": "session", "width": sess.width, "height": sess.height})
        await ws.send_json({"type": "device", "name": sess.model, "fps": round(sess.fps(), 1)})
        writer_task = asyncio.create_task(_mirror_writer(ws, queue, send_lock))
        try:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                text = msg.get("text")
                if not text:
                    continue
                with suppress(json.JSONDecodeError):
                    data = json.loads(text)
                    act = data.get("action")
                    if act == "stats":
                        async with send_lock:
                            await ws.send_json({
                                "type": "stats",
                                "fps": round(sess.fps(), 1),
                                "frames": 0,
                                "width": sess.width,
                                "height": sess.height,
                            })
                    elif act == "quality":
                        q = str(data.get("quality") or "medium")
                        with suppress(Exception):
                            await sess.set_stream_quality(q)
                    elif act in ("tap", "swipe", "text", "key"):
                        try:
                            _booking_guard(serial, user)
                            await _input_action(serial, act, data)
                        except Exception as e:  # noqa: BLE001
                            bus.error(f"[{serial}] 处理 iOS 投屏指令 {act} 失败: {e}")
                    elif act == "set_clipboard" and data.get("paste") and data.get("text"):
                        try:
                            _booking_guard(serial, user)
                            await _input_action(serial, "text", {"text": str(data["text"])})
                        except Exception as e:  # noqa: BLE001
                            bus.error(f"[{serial}] 处理 iOS 投屏指令 {act} 失败: {e}")
        except WebSocketDisconnect:
            pass
        finally:
            db.end_usage_session(usage_id)
            await sess.unsubscribe(queue)
            writer_task.cancel()
        return
    control = ws.query_params.get("control", "1") != "0"
    quality = ws.query_params.get("quality", "medium")
    presets = {
        "high": {"max_size": 1280, "video_bit_rate": 8000000, "max_fps": 30, "i_frame_interval": 2},
        "medium": {"max_size": 960, "video_bit_rate": 4000000, "max_fps": 30, "i_frame_interval": 2},
        "low": {"max_size": 640, "video_bit_rate": 2000000, "max_fps": 24, "i_frame_interval": 2},
    }
    wifi_presets = {
        "high": {"max_size": 1080, "video_bit_rate": 3000000, "max_fps": 30, "i_frame_interval": 2},
        "medium": {"max_size": 800, "video_bit_rate": 1500000, "max_fps": 25, "i_frame_interval": 2},
        "low": {"max_size": 640, "video_bit_rate": 800000, "max_fps": 20, "i_frame_interval": 1},
    }
    is_wifi_adb = ":" in serial
    active_presets = wifi_presets if is_wifi_adb else presets
    try:
        client = await hub.acquire(serial, control=control, **active_presets.get(quality, active_presets["medium"]))
    except Exception as e:  # noqa: BLE001 - 任何连接失败都必须可见：写日志 + 回前端错误帧
        bus.error(f"[{serial}] 投屏连接失败: {type(e).__name__}: {e}")
        with suppress(Exception):
            await ws.send_json({"type": "error", "msg": str(e)})
        await ws.close()
        return

    queue = hub.subscribe(serial)
    send_lock = asyncio.Lock()
    if client.width:
        await ws.send_json({"type": "session", "width": client.width, "height": client.height})
    await ws.send_json({"type": "device", "name": client.device_name,
                        "fps": round(client.fps(), 1)})
    writer_task = asyncio.create_task(_mirror_writer(ws, queue, send_lock))
    bus.info(f"[{serial}] 投屏连接打开 (control={control}, 观看者={hub.refs(serial)})")

    try:
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            # ASGI 文本帧: type 恒为 "websocket.receive"，负载在 "text" 键
            text = msg.get("text")
            if text is None:
                continue
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                bus.warn(f"[{serial}] 非法 WS 指令(非JSON): {text[:100]!r}")
                continue
            try:
                _booking_guard(serial, user)
                await _handle_ws_command(ws, client, data, send_lock)
            except HTTPException as e:
                bus.warn(f"[{serial}] 预约守卫拦截: {e.detail}")
                with suppress(Exception):
                    async with send_lock:
                        await ws.send_json({"type": "error", "msg": e.detail})
            except Exception as e:  # noqa: BLE001 - 注入失败必须呈现给前端而非断流
                bus.error(f"[{serial}] 处理指令 {data.get('action')} 失败: {type(e).__name__}: {e}")
                with suppress(Exception):
                    async with send_lock:
                        await ws.send_json({"type": "error", "msg": f"注入失败: {e}"})
    except WebSocketDisconnect:
        pass
    except Exception as e:  # noqa: BLE001 - 接收循环异常也不能无声吞掉
        bus.error(f"[{serial}] 投屏 WS 异常: {type(e).__name__}: {e}")
        with suppress(Exception):
            async with send_lock:
                await ws.send_json({"type": "error", "msg": f"投屏通道异常: {e}"})
    finally:
        db.end_usage_session(usage_id)
        hub.unsubscribe(serial, queue)
        writer_task.cancel()
        bus.info(f"[{serial}] 投屏连接关闭")
        await hub.release(serial)


async def _mirror_writer(ws: WebSocket, queue: asyncio.Queue, send_lock: Optional[asyncio.Lock] = None) -> None:
    """向单个观看者推帧；推送失败必须收尾关连接（否则画面静默冻结）。"""
    try:
        while True:
            kind, data = await queue.get()
            if send_lock is not None:
                async with send_lock:
                    if kind == "json":
                        await ws.send_json(data)
                    else:
                        await ws.send_bytes(data)
            else:
                if kind == "json":
                    await ws.send_json(data)
                else:
                    await ws.send_bytes(data)
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        bus.error(f"投屏推送中断: {type(e).__name__}: {e}（关闭连接以触发前端重连/降级）")
        with suppress(Exception):
            await ws.close()


async def _handle_ws_command(
    ws: WebSocket, client: ScrcpyClient, data: dict, send_lock: Optional[asyncio.Lock] = None
) -> None:
    """WS 仅承载视频与少量辅助命令。交互注入统一走 HTTP /api/input（与批量同路，可靠且全量留痕）。

    保留: stats(前端帧率显示) / set_clipboard(走 scrcpy 控制通道)。
    """
    action = data.get("action")

    if action == "stats":
        payload = {"type": "stats", "fps": round(client.fps(), 1),
                   "frames": client.frames, "width": client.width, "height": client.height}
        if send_lock is not None:
            async with send_lock:
                await ws.send_json(payload)
        else:
            await ws.send_json(payload)
        return

    if action == "quality":
        return

    if action == "screen_power":
        # 息屏/亮屏(scrcpy 控制通道 SET_DISPLAY_POWER)
        if client.control_enabled and client.running:
            await client.send_control(encode_set_display_power(bool(data.get("on", True))))
            bus.info(f"[{client.serial}] 注入[scrcpy] screen_power on={bool(data.get('on', True))}")
        return

    if action == "set_clipboard":
        if client.control_enabled and client.running:
            await client.send_control(encode_set_clipboard(str(data.get("text", "")), paste=bool(data.get("paste"))))
            bus.info(f"[{client.serial}] 注入[scrcpy] set_clipboard {str(data.get('text', ''))[:40]!r}")
        return

    # 其余动作一律拒绝, 引导走 HTTP 统一入口
    bus.warn(f"[{client.serial}] WS 收到不支持的操作 {action}（请走 /api/input）")
    with suppress(Exception):
        err_payload = {"type": "error", "msg": f"操作 {action} 应走 HTTP /api/input（前端版本过旧请刷新页面）"}
        if send_lock is not None:
            async with send_lock:
                await ws.send_json(err_payload)
        else:
            await ws.send_json(err_payload)


_shutdown_watchdog_started = False


def start_shutdown_watchdog(grace: float = 10.0) -> None:
    """优雅停机的兜底：超时未退出则强制结束进程，保证关闭请求必然生效。"""
    global _shutdown_watchdog_started
    if _shutdown_watchdog_started:
        return
    _shutdown_watchdog_started = True

    def _kill() -> None:
        bus.error(f"优雅停机超过 {grace:.0f}s 未完成，强制退出进程")
        os._exit(0)

    t = threading.Timer(grace, _kill)
    t.daemon = True
    t.start()


@app.post("/api/shutdown")
async def api_shutdown():
    """优雅停机（先经 lifespan 停掉投屏会话与后台任务）。

    仅在通过 main.py 入口（exe / python main.py）启动时可用；
    `python -m uvicorn` 模块方式启动时拿不到 Server 对象，提示用户用 Ctrl+C。
    """
    server = getattr(app.state, "server", None)
    if server is None:
        raise HTTPException(400, "当前启动方式不支持远程关闭：请在控制台按 Ctrl+C 或直接关闭窗口")
    server.should_exit = True
    start_shutdown_watchdog()
    bus.info("收到关闭请求，服务即将退出")
    return {"ok": True}


# ---------- 静态资源 ----------

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
app.mount("/captures", StaticFiles(directory=CAPTURES_DIR), name="captures")




# ---------- 开发工具: ADB 隧道 / logcat / 文件 / 性能 / 启动耗时 ----------



@app.get("/api/devices/{serial}/logcat")
async def api_logcat(serial: str, lines: int = 300, level: str = "V", filter: str = ""):
    args = ["logcat", "-d", "-t", str(min(max(lines, 10), 2000)), f"*:{level}"]
    if db.agent_of(serial):
        r = await _proxy_to_agent(serial, "logcat", {"lines": lines, "level": level})
        return {"lines": r.get("lines", [])}
    if filter:
        args.append(filter)
    rc, out = await adb.shell(serial, " ".join(args), timeout=20)
    return {"lines": out.splitlines()[-min(max(lines, 10), 2000):]}


@app.get("/api/devices/{serial}/files")
async def api_list_files(serial: str, path: str = "/sdcard"):
    if db.agent_of(serial):
        r = await _proxy_to_agent(serial, "files", {"path": path})
        return {"path": path, "entries": r.get("entries", [])}
    return {"path": path, "entries": await adb.list_dir(serial, path)}


@app.post("/api/devices/{serial}/files/upload")
async def api_upload(serial: str, path: str = Form("/sdcard"), file: UploadFile = File(...)):
    dest = path.rstrip("/") + "/" + file.filename
    tmp = UPLOADS_DIR / file.filename
    with open(tmp, "wb") as f:
        while chunk := await file.read(1 << 20):
            f.write(chunk)
    await adb.push(serial, str(tmp), dest)
    return {"ok": True, "path": dest}


@app.get("/api/devices/{serial}/files/download")
async def api_download(serial: str, path: str):
    import tempfile
    tmp = Path(tempfile.mkdtemp()) / Path(path).name
    await adb.pull_file(serial, path, str(tmp))
    return FileResponse(str(tmp), filename=Path(path).name)


@app.post("/api/devices/{serial}/files/mkdir")
async def api_mkdir(serial: str, body: dict):
    await adb.mkdir(serial, body.get("path", "/sdcard/NewFolder"))
    return {"ok": True}


@app.delete("/api/devices/{serial}/files")
async def api_delete_file(serial: str, path: str = ""):
    if not path:
        raise HTTPException(400, "缺少路径")
    await adb.remove_path(serial, path)
    return {"ok": True}


@app.get("/api/devices/{serial}/metrics")
async def api_metrics(serial: str):
    known = {d["serial"] for d in await adb.list_devices()}
    if serial not in known:
        raise HTTPException(404, "设备不存在或未连接")
    if db.agent_of(serial):
        r = await _proxy_to_agent(serial, "metrics", {})
        return {k: v for k, v in r.items() if k != "ok"}
    # read_metrics 覆盖电量/温度/内存/CPU；get_metrics 提供网络与帧率等补充字段
    m = await adb.read_metrics(serial)
    with suppress(Exception):
        extra = await adb.get_metrics(serial)
        for k, v in (extra or {}).items():
            m.setdefault(k, v)
    client = hub.get(serial)
    if client:
        m["fps"] = round(client.fps(), 1)
        m["streaming"] = True
    return m


@app.post("/api/devices/{serial}/startup_time")
async def api_startup_time(serial: str, body: dict):
    if db.agent_of(serial):
        r = await _proxy_to_agent(serial, "startup_time", {"package": body.get("package", ""), "cold": bool(body.get("cold", True))})
        return {k: v for k, v in r.items() if k != "ok"}
    return await adb.startup_time(serial, body.get("package", ""), cold=bool(body.get("cold", True)))




# ---------- 图像模板管理 ----------

@app.get("/api/templates")
async def api_templates():
    from . import vision
    return {"templates": vision.list_templates(), "ocr_available": vision.ocr_available()}


@app.post("/api/templates/upload")
async def api_template_upload(file: UploadFile = File(...)):
    from . import vision
    data = await file.read()
    p = vision.save_template(file.filename, data)
    return {"ok": True, "name": p.name}


@app.delete("/api/templates/{name}")
async def api_template_delete(name: str):
    from . import vision
    return {"ok": vision.delete_template(name)}


@app.get("/api/templates/{name}/preview")
async def api_template_preview(name: str):
    from . import vision
    p = vision.TEMPLATES_DIR / name
    if not p.exists():
        raise HTTPException(404, "模板不存在")
    return FileResponse(str(p))




# ---------- 团队平台: 认证 / 用户 / 分区 / 预约 ----------

from fastapi.responses import JSONResponse



@app.middleware("http")
async def auth_middleware(request, call_next):
    """保护 /api/*(登录除外); 用户注入 request.state.user。"""
    path = request.url.path
    if path.startswith("/api/") and path not in ("/api/login", "/api/version", "/api/agents/heartbeat"):
        user = _auth.user_from_token(_auth.extract_token(request))
        # 截图端点经 <img> 加载无法带 Header, 允许 ?token= 传参
        if not user and "/screenshot.png" in path:
            user = _auth.user_from_token(request.query_params.get("token"))
        if not user:
            return JSONResponse({"detail": "未登录或会话已过期"}, status_code=401)
        request.state.user = user
    return await call_next(request)


@app.post("/api/login")
async def api_login(body: dict):
    username = str(body.get("username", "")).strip()
    password = str(body.get("password", ""))
    user = db.get_user_by_name(username)
    if not user or not _auth.verify_password(password, user["password_hash"], user["salt"]):
        raise HTTPException(401, "用户名或密码错误")
    token = _auth.create_session(user["id"])
    bus.info(f"用户登录: {username} ({user['role']})")
    return {"token": token, "user": {"id": user["id"], "username": username, "role": user["role"]}}


@app.post("/api/logout")
async def api_logout(request: Request):
    token = _auth.extract_token(request)
    if token:
        _auth.destroy_session(token)
    return {"ok": True}


@app.get("/api/me")
async def api_me(request: Request):
    user = request.state.user
    return {"user": user, "partitions": db.user_partitions(user["id"])}


@app.get("/api/users")
async def api_users(_=Depends(_auth.require_admin)):
    return db.list_users()


@app.post("/api/users")
async def api_create_user(body: dict, _=Depends(_auth.require_admin)):
    username = str(body.get("username", "")).strip()
    password = str(body.get("password", ""))
    role = str(body.get("role", "user"))
    if not username or not password:
        raise HTTPException(400, "用户名和密码不能为空")
    if role not in ("admin", "user"):
        raise HTTPException(400, "角色必须是 admin 或 user")
    if db.get_user_by_name(username):
        raise HTTPException(400, f"用户已存在: {username}")
    ph, salt = _auth.hash_password(password)
    return db.create_user(username, ph, salt, role)


@app.delete("/api/users/{user_id}")
async def api_delete_user(user_id: int, _=Depends(_auth.require_admin)):
    if user_id == 1:
        raise HTTPException(400, "不能删除首个管理员")
    db.delete_user(user_id)
    return {"ok": True}


# ---------- 分区 ----------

@app.get("/api/partitions")
async def api_partitions(request: Request):
    parts = db.list_partitions()
    if request.state.user.get("role") != "admin":
        mine = set(db.user_partitions(request.state.user["id"]))
        parts = [p for p in parts if p["id"] in mine]
    return parts


@app.post("/api/partitions")
async def api_create_partition(body: dict, _=Depends(_auth.require_admin)):
    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "分区名不能为空")
    return db.create_partition(name, str(body.get("description", "")))


@app.delete("/api/partitions/{partition_id}")
async def api_delete_partition(partition_id: int, _=Depends(_auth.require_admin)):
    db.delete_partition(partition_id)
    return {"ok": True}


@app.post("/api/partitions/{partition_id}/members")
async def api_set_members(partition_id: int, body: dict, _=Depends(_auth.require_admin)):
    db.set_partition_members(partition_id, [int(x) for x in body.get("user_ids", [])])
    return {"ok": True}


@app.post("/api/partitions/{partition_id}/devices")
async def api_set_devices(partition_id: int, body: dict, _=Depends(_auth.require_admin)):
    db.set_partition_devices(partition_id, [str(x) for x in body.get("serials", [])])
    return {"ok": True}


# ---------- 预约 ----------

@app.get("/api/bookings")
async def api_bookings(request: Request):
    user = request.state.user
    if user.get("role") == "admin":
        return db.list_bookings()
    return db.list_bookings(user["id"])


@app.post("/api/bookings")
async def api_create_booking(body: dict, request: Request):
    user = request.state.user
    serial = str(body.get("serial", ""))
    start_ts = float(body.get("start_ts", 0))
    end_ts = float(body.get("end_ts", 0))
    if end_ts <= start_ts:
        raise HTTPException(400, "结束时间必须晚于开始时间")
    # 分区校验: 只能预约自己分区内的设备
    if user.get("role") != "admin":
        mine = set()
        for pid in db.user_partitions(user["id"]):
            mine.update(db.partition_devices(pid))
        if serial not in mine:
            raise HTTPException(403, "该设备不在你的分区内")
    # 冲突校验: 同设备时间重叠
    now = time.time()
    for b in db.list_bookings():
        if b["serial"] == serial and not (b["end_ts"] <= start_ts or b["start_ts"] >= end_ts):
            raise HTTPException(409, f"时间冲突: {serial} 已被 {b.get('username', '?')} 预约")
    return db.create_booking(user["id"], serial, start_ts, end_ts, str(body.get("note", "")))


@app.delete("/api/bookings/{booking_id}")
async def api_delete_booking(booking_id: int, request: Request):
    user = request.state.user
    db.delete_booking(booking_id, None if user.get("role") == "admin" else user["id"])
    return {"ok": True}


def _booking_guard_multi(serials: list, user: dict) -> None:
    for serial in dict.fromkeys(serials):
        _booking_guard(serial, user)


def _booking_guard(serial: str, user: dict) -> None:
    """预约占用强制: 他人有效预约期间禁止控制。"""
    if user.get("role") == "admin":
        return
    b = db.active_booking(serial)
    if b and b["user_id"] != user["id"]:
        raise HTTPException(409, f"设备已被 {b.get('username', '?')} 预约占用")




# ---------- 分布式: Agent 注册 / 设备合并 / 控制代理 ----------

import httpx


@app.post("/api/agents/heartbeat")
async def api_agent_heartbeat(body: dict):
    agent_id = str(body.get("agent_id", "")).strip()
    if not agent_id:
        raise HTTPException(400, "缺少 agent_id")
    from .config import AGENT_SECRET
    if AGENT_SECRET and str(body.get("secret", "")) != AGENT_SECRET:
        bus.warn(f"Agent 注册密钥错误: {agent_id}")
        raise HTTPException(401, "Agent 密钥错误")
    db.upsert_agent(agent_id, str(body.get("name", agent_id)),
                    str(body.get("url", "")), str(body.get("secret", "")))
    db.upsert_remote_devices(agent_id, body.get("devices", []))
    return {"ok": True}


@app.get("/api/agents")
async def api_agents(_=Depends(_auth.require_admin)):
    agents = db.list_agents()
    for a in agents:
        a["device_count"] = len([d for d in db.list_remote_devices() if d["agent_id"] == a["agent_id"]])
        a["online"] = (time.time() - a.get("last_seen", 0)) < 45
    return agents


@app.delete("/api/agents/{agent_id}")
async def api_delete_agent(agent_id: str, _=Depends(_auth.require_admin)):
    db.delete_agent(agent_id)
    return {"ok": True}


async def _proxy_to_agent(serial: str, cmd: str, params: dict) -> dict:
    """把控制命令转发给设备所属的 Agent。"""
    agent = db.agent_of(serial)
    if not agent:
        raise HTTPException(404, "设备不在线或未注册")
    from .config import AGENT_SECRET
    url = agent["url"].rstrip("/")
    headers = {"X-Narci-Secret": AGENT_SECRET} if AGENT_SECRET else {}
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(f"{url}/agent/command", json={"cmd": cmd, "params": {**params, "serial": serial}},
                               headers=headers)
        return r.json()


def _split_local_remote(serials: list[str]) -> tuple[list, list]:
    remote = {d["serial"] for d in db.list_remote_devices()}
    return [s for s in serials if s not in remote], [s for s in serials if s in remote]


async def _proxy_mirror(ws: WebSocket, serial: str, agent: dict, quality: str) -> None:
    """远程投屏: 浏览器 ← 中心 ← Agent WS 中继。"""
    import websockets
    from .config import AGENT_SECRET
    raw = agent["url"].rstrip("/")
    ws_url = ("wss://" + raw[len("https://"):]) if raw.startswith("https://") else              ("ws://" + raw[len("http://"):]) if raw.startswith("http://") else raw
    url = ws_url + f"/agent/mirror/{serial}"
    if AGENT_SECRET:
        url += f"?secret={AGENT_SECRET}"
    try:
        import websockets
        async with websockets.connect(url) as agent_ws:
            async def _to_browser():
                async for msg in agent_ws:
                    if isinstance(msg, str):
                        await ws.send_text(msg)
                    else:
                        await ws.send_bytes(msg)

            async def _to_agent():
                while True:
                    msg = await ws.receive()
                    if msg["type"] == "websocket.disconnect":
                        break
                    if msg.get("text"):
                        await agent_ws.send(msg["text"])

            await asyncio.gather(_to_browser(), _to_agent())
    except Exception as e:
        with suppress(Exception):
            await ws.send_json({"type": "error", "msg": f"远程投屏失败: {e}"})
        with suppress(Exception):
            await ws.close()




@app.get("/api/usage/summary")
async def api_usage_summary(_=Depends(_auth.require_user)):
    return db.usage_summary()


@app.get("/api/usage/recent")
async def api_usage_recent(limit: int = 30, _=Depends(_auth.require_user)):
    return {"events": db.recent_usage(limit)}




@app.get("/api/usage/export.csv")
async def api_usage_export_csv(_=Depends(_auth.require_user)):
    """使用统计导出 CSV(设备明细 + 用户明细)。"""
    import csv
    import io
    s = db.usage_summary()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["类型", "名称", "会话数", "使用时长(秒)", "操作次数", "最近使用", "主要使用人"])
    for d in s["per_device"]:
        last = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(d["last_used"])) if d["last_used"] else ""
        w.writerow(["设备", d["serial"], d["sessions"], d["total_sec"], d["control_count"], last, d["top_user"]])
    for u in s["per_user"]:
        w.writerow(["用户", u["username"], "", u["total_sec"], "", "", ""])
    w.writerow([])
    w.writerow(["总览", "总会话", s["total_sessions"], "总时长(秒)", s["total_sec"],
                "今日会话", s["today_sessions"], "今日时长(秒)", s["today_sec"]])
    data = buf.getvalue().encode("utf-8-sig")  # BOM 便于 Excel 识别中文
    return Response(content=data, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="narciFarm_usage.csv"'})


@app.get("/api/usage/print")
async def api_usage_print(_=Depends(_auth.require_user)):
    """打印友好的报表数据(前端渲染后 window.print() 导出 PDF)。"""
    s = db.usage_summary()
    return {"summary": s, "generated_at": time.strftime("%Y-%m-%d %H:%M:%S")}




@app.get("/api/devices/{serial}/direct_token")
async def api_direct_token(serial: str, _=Depends(_auth.require_user)):
    """远程设备直连令牌: 中心用共享密钥签发短期 token(HMAC), 前端凭它直连 Agent,
    长期密钥不下发到浏览器。token 60 秒有效。"""
    agent = db.agent_of(serial)
    if not agent:
        raise HTTPException(404, "非远程设备")
    from .config import AGENT_SECRET
    if not AGENT_SECRET:
        raise HTTPException(400, "未配置 NARCI_AGENT_SECRET, 无法直连")
    import hashlib
    import hmac
    exp = int(time.time()) + 60
    token = hmac.new(AGENT_SECRET.encode(), f"{serial}:{exp}".encode(), hashlib.sha256).hexdigest()[:24]
    return {"token": f"{token}:{exp}", "agent_url": agent["url"]}




# ---------- 监控告警 ----------

HEALTH_SILENCE_SEC = 1800  # 同设备同类型告警静默 30 分钟

RULE_KINDS = {
    "offline": "设备离线",
    "battery_low": "电量过低",
    "battery_temp_high": "电池温度过高",
    "storage_low": "存储空间不足",
    "memory_low": "内存不足",
    "unauthorized": "未授权",
}


async def _check_device_health(serial: str) -> dict:
    """采集单设备健康指标。"""
    import re as _re
    info = {}
    try:
        bat = (await adb.shell(serial, "dumpsys battery", timeout=15))[1]
        lvl = _re.search(r"level:\s*(\d+)", bat)
        tmp = _re.search(r"temperature:\s*(\d+)", bat)
        st = _re.search(r"status:\s*(\d+)", bat)
        info["battery_level"] = int(lvl.group(1)) if lvl else -1
        info["battery_temp"] = int(tmp.group(1)) / 10.0 if tmp else -1.0  # 0.1°C -> °C
        info["charging"] = st.group(1) if st else "0"
    except Exception:
        pass
    try:
        df = (await adb.shell(serial, "df /data", timeout=15))[1]
        parts = df.splitlines()[-1].split() if df else []
        if len(parts) >= 4:
            # 列: [设备, 1K块, 已用, 可用, 使用率, 挂载点]
            info["storage_total_mb"] = int(parts[1]) // 1024
            info["storage_free_mb"] = int(parts[3]) // 1024
    except Exception:
        pass
    try:
        mem = (await adb.shell(serial, "cat /proc/meminfo", timeout=15))[1]
        mt = _re.search(r"MemTotal:\s*(\d+)", mem)
        mf = _re.search(r"MemAvailable:\s*(\d+)", mem)
        if mt:
            info["mem_total_mb"] = int(mt.group(1)) // 1024
        if mf:
            info["mem_free_mb"] = int(mf.group(1)) // 1024
    except Exception:
        pass
    return info


async def _dispatch_webhook(message: str) -> None:
    cfg = db.get_webhook()
    if not cfg.get("enabled") or not cfg.get("url"):
        return
    url = cfg["url"]
    low = url.lower()
    if "qyapi.weixin" in low or "weixin" in low:      # 企业微信
        payload = {"msgtype": "text", "text": {"content": message}}
    elif "dingtalk" in low:                             # 钉钉
        payload = {"msgtype": "text", "text": {"content": message}}
    elif "feishu" in low or "larksuite" in low:         # 飞书
        payload = {"msgtype": "text", "content": {"text": message}}
    else:                                               # 通用
        payload = {"text": message}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(url, json=payload)
    except Exception as e:
        bus.warn(f"Webhook 发送失败: {type(e).__name__}: {e}")


async def _evaluate_rules(serial: str, health: dict, state: str) -> None:
    now = time.time()
    for rule in db.list_alert_rules():
        if not rule["enabled"]:
            continue
        kind = rule["kind"]
        threshold = int(rule.get("threshold") or 0)
        triggered = False
        level = "warn"
        msg = ""
        if kind == "offline" and state != "device":
            triggered, level = True, "critical"
            msg = f"设备离线 ({serial})"
        elif kind == "unauthorized" and state == "unauthorized":
            triggered, level = True, "critical"
            msg = f"设备未授权 ({serial})"
        elif kind == "battery_low" and 0 <= health.get("battery_level", -1) < (threshold or 20):
            triggered = True
            msg = f"电量过低 {health['battery_level']}% < {threshold or 20}% ({serial})"
        elif kind == "battery_temp_high" and health.get("battery_temp", -1) > (threshold or 45):
            triggered = True
            msg = f"电池温度过高 {health['battery_temp']}°C > {threshold or 45}°C ({serial})"
        elif kind == "storage_low" and 0 <= health.get("storage_free_mb", -1) < (threshold or 1024):
            triggered = True
            msg = f"存储不足 剩余 {health['storage_free_mb']}MB < {threshold or 1024}MB ({serial})"
        elif kind == "memory_low" and 0 <= health.get("mem_free_mb", -1) < (threshold or 512):
            triggered = True
            msg = f"内存不足 可用 {health['mem_free_mb']}MB < {threshold or 512}MB ({serial})"
        if not triggered:
            continue
        # 静默: 同设备同类型 30 分钟内不重复告警
        if db.recent_alerts_for(serial, kind, now - HEALTH_SILENCE_SEC):
            continue
        db.create_alert(serial, level, kind, msg)
        bus.warn(f"告警[{level}] {msg}")
        asyncio.create_task(_dispatch_webhook(f"[narciFarm] {msg}"))


async def _health_loop() -> None:
    bus.info("健康监控已启动")
    while True:
        try:
            devices = await adb.list_devices()
            for d in devices:
                serial = d["serial"]
                if d["state"] != "device":
                    await _evaluate_rules(serial, {}, d["state"])
                    continue
                health = await _check_device_health(serial)
                db_cache_health(serial, health)
                await _evaluate_rules(serial, health, d["state"])
        except Exception as e:
            bus.error(f"健康检查异常: {type(e).__name__}: {e}")
        await asyncio.sleep(30)


def db_cache_health(serial: str, health: dict) -> None:
    _health_cache[serial] = (time.time(), health)


_health_cache: dict[str, tuple[float, dict]] = {}


@app.get("/api/health")
async def api_health(_=Depends(_auth.require_user)):
    out = []
    for d in db.list_devices(include_disabled=False):
        cached = _health_cache.get(d["serial"])
        out.append({"serial": d["serial"], "model": d["model"], "health": cached[1] if cached else None,
                    "checked_at": cached[0] if cached else 0})
    return out


@app.get("/api/alert-rules")
async def api_alert_rules(_=Depends(_auth.require_admin)):
    return db.list_alert_rules()


@app.post("/api/alert-rules")
async def api_create_alert_rule(body: dict, _=Depends(_auth.require_admin)):
    name = str(body.get("name", "")).strip()
    kind = str(body.get("kind", ""))
    if not name or kind not in RULE_KINDS:
        raise HTTPException(400, f"非法规则: {kind}")
    return db.create_alert_rule(name, kind, int(body.get("threshold", 0)))


@app.delete("/api/alert-rules/{rule_id}")
async def api_delete_alert_rule(rule_id: int, _=Depends(_auth.require_admin)):
    db.delete_alert_rule(rule_id)
    return {"ok": True}


@app.get("/api/alerts")
async def api_alerts(limit: int = 100, acked: bool = False, _=Depends(_auth.require_user)):
    return db.list_alerts(limit, acked or None)


@app.post("/api/alerts/{alert_id}/ack")
async def api_ack_alert(alert_id: int, _=Depends(_auth.require_user)):
    db.ack_alert(alert_id)
    return {"ok": True}


@app.get("/api/webhook")
async def api_get_webhook(_=Depends(_auth.require_admin)):
    return db.get_webhook()


@app.put("/api/webhook")
async def api_set_webhook(body: dict, _=Depends(_auth.require_admin)):
    db.set_webhook(str(body.get("url", "")), bool(body.get("enabled")))
    return {"ok": True}


@app.post("/api/webhook/test")
async def api_test_webhook(_=Depends(_auth.require_admin)):
    await _dispatch_webhook("narciFarm Webhook 测试消息")
    return {"ok": True}




# ---------- 运营: 账号 / 内容 / 分发 / 指标 / 设备标签 / 反向转发 ----------

@app.get("/api/accounts")
async def api_accounts(_=Depends(_auth.require_user)):
    accounts = db.list_accounts()
    for a in accounts:
        a["devices"] = db.query("SELECT serial FROM account_bindings WHERE account_id=?", (a["id"],))
        a["devices"] = [d["serial"] for d in a["devices"]]
    return accounts


@app.post("/api/accounts")
async def api_create_account(body: dict, _=Depends(_auth.require_admin)):
    platform = str(body.get("platform", "")).strip()
    name = str(body.get("name", "")).strip()
    if not platform or not name:
        raise HTTPException(400, "平台和名称不能为空")
    return db.create_account(platform, name, str(body.get("username", "")),
                              str(body.get("api_token", "")), str(body.get("api_base", "")))


@app.delete("/api/accounts/{account_id}")
async def api_delete_account(account_id: int, _=Depends(_auth.require_admin)):
    db.delete_account(account_id)
    return {"ok": True}


@app.post("/api/accounts/{account_id}/bind")
async def api_bind_account(account_id: int, body: dict, _=Depends(_auth.require_user)):
    db.bind_account(account_id, str(body.get("serial", "")))
    return {"ok": True}


@app.get("/api/contents")
async def api_contents(_=Depends(_auth.require_user)):
    return db.list_contents()


@app.post("/api/contents")
async def api_create_content(body: dict, _=Depends(_auth.require_user)):
    title = str(body.get("title", "")).strip()
    if not title:
        raise HTTPException(400, "标题不能为空")
    return db.create_content(title, str(body.get("type", "text")),
                              str(body.get("text", "")), str(body.get("media_path", "")))


@app.delete("/api/contents/{content_id}")
async def api_delete_content(content_id: int, _=Depends(_auth.require_user)):
    db.delete_content(content_id)
    return {"ok": True}


@app.post("/api/contents/upload")
async def api_upload_content(file: UploadFile = File(...)):
    data = await file.read()
    if not file.filename.lower().endswith((".png", ".jpg", ".jpeg", ".mp4", ".mov", ".webm")):
        raise HTTPException(400, "仅支持图片/视频")
    dest = UPLOADS_DIR / file.filename
    with open(dest, "wb") as f:
        f.write(data)
    return {"ok": True, "path": str(dest)}


@app.get("/api/distribution-tasks")
async def api_distribution_tasks(_=Depends(_auth.require_user)):
    return db.list_distribution_tasks()


@app.post("/api/distribution-tasks")
async def api_create_distribution_task(body: dict, _=Depends(_auth.require_user)):
    content_id = int(body.get("content_id", 0))
    account_id = int(body.get("account_id", 0))
    scheduled_at = float(body.get("scheduled_at", 0))
    if not content_id or not account_id or not scheduled_at:
        raise HTTPException(400, "内容、账号、时间不能为空")
    return db.create_distribution_task(content_id, account_id, scheduled_at)


@app.delete("/api/distribution-tasks/{task_id}")
async def api_delete_distribution_task(task_id: int, _=Depends(_auth.require_user)):
    db.execute("DELETE FROM distribution_tasks WHERE id=?", (task_id,))
    return {"ok": True}


@app.put("/api/accounts/{account_id}")
async def api_update_account(account_id: int, body: dict, _=Depends(_auth.require_admin)):
    fields = {k: str(v).strip() for k, v in body.items()
              if k in ("platform", "name", "username", "api_token", "api_base", "avatar_url", "status")
              and str(v).strip()}
    if not fields:
        raise HTTPException(400, "没有可更新的字段")
    db.update_account(account_id, **fields)
    return {"ok": True}


@app.put("/api/contents/{content_id}")
async def api_update_content(content_id: int, body: dict, _=Depends(_auth.require_user)):
    fields = {}
    for k in ("title", "type", "text", "media_path", "status"):
        if k in body:
            fields[k] = str(body[k]).strip() if k != "text" else str(body[k])
    if not fields:
        raise HTTPException(400, "没有可更新的字段")
    db.update_content(content_id, **fields)
    return {"ok": True}


@app.post("/api/distribution-tasks/batch")
async def api_batch_distribution(body: dict, _=Depends(_auth.require_user)):
    """批量分发：一条内容 → 多个账号，支持错峰间隔。"""
    content_id = int(body.get("content_id", 0))
    account_ids = [int(x) for x in body.get("account_ids", []) if x]
    scheduled_at = float(body.get("scheduled_at", time.time()))
    interval_minutes = float(body.get("interval_minutes", 0))
    max_retries = int(body.get("max_retries", 3))
    if not content_id or not account_ids:
        raise HTTPException(400, "内容和账号列表不能为空")
    tasks = db.create_distribution_tasks_batch(
        content_id, account_ids, scheduled_at, interval_minutes, max_retries)
    # 更新内容状态为待发
    db.update_content(content_id, status="pending")
    return {"ok": True, "count": len(tasks), "tasks": tasks}


@app.post("/api/distribution-tasks/publish-now")
async def api_publish_now(body: dict, _=Depends(_auth.require_user)):
    """立即发布（不走调度器）。"""
    content_id = int(body.get("content_id", 0))
    account_ids = [int(x) for x in body.get("account_ids", []) if x]
    if not content_id or not account_ids:
        raise HTTPException(400, "内容和账号列表不能为空")
    results = await distribution.publish_now(content_id, account_ids)
    return {"ok": True, "results": results}


@app.post("/api/distribution-tasks/{task_id}/cancel")
async def api_cancel_task(task_id: int, _=Depends(_auth.require_user)):
    db.cancel_distribution_task(task_id)
    return {"ok": True}


@app.post("/api/distribution-tasks/{task_id}/retry")
async def api_retry_task(task_id: int, _=Depends(_auth.require_user)):
    db.retry_distribution_task(task_id)
    return {"ok": True}


@app.get("/api/metrics/summary")
async def api_metrics_summary(_=Depends(_auth.require_user)):
    return db.metrics_summary()


@app.post("/api/metrics/ingest")
async def api_metrics_ingest(body: dict):
    """指标采集(可由外部系统推送)。"""
    account_id = int(body.get("account_id", 0))
    if not account_id:
        raise HTTPException(400, "缺少 account_id")
    db.record_metric(account_id, float(body.get("ts", time.time())),
                      int(body.get("followers", 0)), int(body.get("following", 0)),
                      int(body.get("likes", 0)), int(body.get("comments", 0)), int(body.get("views", 0)))
    return {"ok": True}


@app.post("/api/accounts/{account_id}/metrics")
async def api_record_metric(account_id: int, body: dict, _=Depends(_auth.require_user)):
    db.record_metric(account_id, float(body.get("ts", time.time())),
                     int(body.get("followers", 0)), int(body.get("following", 0)),
                     int(body.get("likes", 0)), int(body.get("comments", 0)), int(body.get("views", 0)))
    return {"ok": True}


@app.get("/api/device-tags")
async def api_all_device_tags(_=Depends(_auth.require_user)):
    """所有设备的标签汇总: {serial: {key: value}}。"""
    return db.list_device_tags()


@app.get("/api/devices/{serial}/tags")
async def api_get_device_tags(serial: str, _=Depends(_auth.require_user)):
    return db.get_device_tags(serial)


@app.put("/api/devices/{serial}/tags")
async def api_set_device_tags(serial: str, body: dict, _=Depends(_auth.require_user)):
    for k, v in (body.get("tags") or {}).items():
        db.set_device_tag(serial, k, str(v))
    return {"ok": True}


@app.post("/api/devices/{serial}/reverse")
async def api_reverse_forward(serial: str, body: dict, _=Depends(_auth.require_user)):
    """反向端口转发: 设备 device_port -> PC host_port。"""
    device_port = int(body.get("device_port", 0))
    host_port = int(body.get("host_port", 0))
    if not device_port or not host_port:
        raise HTTPException(400, "端口不能为空")
    await adb.reverse_forward(serial, device_port, host_port)
    return {"ok": True, "device_port": device_port, "host_port": host_port}


@app.delete("/api/devices/{serial}/reverse")
async def api_remove_reverse_forward(serial: str, body: dict, _=Depends(_auth.require_user)):
    device_port = int(body.get("device_port", 0))
    if device_port:
        await adb.remove_reverse_forward(serial, device_port)
    return {"ok": True}


# ---------- 阶段二: 数据看板 / 分发分析 / 互动管理 / 模板 ----------

@app.get("/api/metrics/range")
async def api_metrics_range(account_id: int, start: float, end: float,
                            granularity: str = "day",
                            _=Depends(_auth.require_user)):
    """按时间范围查询指标趋势。"""
    return db.metrics_range(account_id, start, end, granularity)


@app.get("/api/distribution/analytics")
async def api_distribution_analytics(days: int = 30,
                                     _=Depends(_auth.require_user)):
    """分发统计：成功率、平台维度、时段分析。"""
    return db.distribution_analytics(days)


# --- 互动消息 ---

@app.get("/api/interactions")
async def api_list_interactions(account_id: int = 0, status: str = "",
                                kind: str = "", limit: int = 100,
                                _=Depends(_auth.require_user)):
    return db.list_interactions(account_id, status, kind, limit)


@app.get("/api/interactions/unread-count")
async def api_unread_count(account_id: int = 0,
                           _=Depends(_auth.require_user)):
    return {"count": db.count_unread_interactions(account_id)}


@app.post("/api/interactions")
async def api_create_interaction(body: dict, _=Depends(_auth.require_user)):
    account_id = int(body.get("account_id", 0))
    if not account_id:
        raise HTTPException(400, "账号不能为空")
    return db.create_interaction(
        account_id, str(body.get("platform", "")),
        str(body.get("kind", "comment")), str(body.get("content", "")),
        str(body.get("author_name", "")), str(body.get("author_id", "")),
        str(body.get("post_title", "")), str(body.get("post_id", "")))


@app.post("/api/interactions/{msg_id}/auto-reply")
async def api_auto_reply(msg_id: int, _=Depends(_auth.require_user)):
    """对指定消息尝试自动回复（匹配规则引擎）。"""
    msg = db.query_one("SELECT * FROM interaction_messages WHERE id=?", (msg_id,))
    if not msg or msg["replied"]:
        return {"ok": False, "error": "消息不存在或已回复"}
    rules = db.get_reply_rules_for_account(msg["account_id"], msg["kind"])
    import json as _json
    matched = None
    for rule in rules:
        if rule["match_type"] == "keyword":
            try:
                kws = _json.loads(rule["keywords"]) if rule["keywords"] else []
            except _json.JSONDecodeError:
                kws = []
            if any(kw in msg["content"] for kw in kws if kw):
                matched = rule
                break
        elif rule["match_type"] == "all":
            matched = rule
            break
    if matched:
        db.mark_interaction_replied(msg_id, matched["reply_text"])
        return {"ok": True, "matched_rule": matched["name"],
                "reply_text": matched["reply_text"]}
    return {"ok": False, "error": "无匹配规则"}


@app.post("/api/interactions/{msg_id}/reply")
async def api_reply_interaction(msg_id: int, body: dict,
                                _=Depends(_auth.require_user)):
    reply_text = str(body.get("reply_text", ""))
    if not reply_text:
        raise HTTPException(400, "回复内容不能为空")
    db.mark_interaction_replied(msg_id, reply_text)
    return {"ok": True}


@app.post("/api/interactions/{msg_id}/read")
async def api_read_interaction(msg_id: int, _=Depends(_auth.require_user)):
    db.mark_interaction_read(msg_id)
    return {"ok": True}


# --- 自动回复规则 ---

@app.get("/api/reply-rules")
async def api_list_reply_rules(account_id: int = 0,
                               _=Depends(_auth.require_user)):
    return db.list_reply_rules(account_id)


@app.post("/api/reply-rules")
async def api_create_reply_rule(body: dict, _=Depends(_auth.require_user)):
    name = str(body.get("name", "")).strip()
    reply_text = str(body.get("reply_text", "")).strip()
    if not name or not reply_text:
        raise HTTPException(400, "名称和回复内容不能为空")
    return db.create_reply_rule(
        name, reply_text,
        int(body.get("account_id", 0)),
        str(body.get("platform", "")),
        str(body.get("kind", "comment")),
        str(body.get("match_type", "keyword")),
        str(body.get("keywords", "[]")),
        int(body.get("priority", 0)))


@app.put("/api/reply-rules/{rule_id}")
async def api_update_reply_rule(rule_id: int, body: dict,
                                _=Depends(_auth.require_user)):
    fields = {}
    for k in ("name", "account_id", "platform", "kind", "match_type",
              "keywords", "reply_text", "priority", "enabled"):
        if k in body:
            fields[k] = body[k]
    if not fields:
        raise HTTPException(400, "没有可更新的字段")
    db.update_reply_rule(rule_id, **fields)
    return {"ok": True}


@app.delete("/api/reply-rules/{rule_id}")
async def api_delete_reply_rule(rule_id: int, _=Depends(_auth.require_user)):
    db.delete_reply_rule(rule_id)
    return {"ok": True}


# --- 内容模板 ---

@app.get("/api/content-templates")
async def api_list_templates(platform: str = "",
                             _=Depends(_auth.require_user)):
    return db.list_content_templates(platform)


@app.post("/api/content-templates")
async def api_create_template(body: dict, _=Depends(_auth.require_user)):
    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "模板名称不能为空")
    return db.create_content_template(
        name, str(body.get("platform", "")),
        str(body.get("title_template", "")),
        str(body.get("text_template", "")),
        str(body.get("variables", "{}")))


@app.get("/api/content-templates/{template_id}")
async def api_get_template(template_id: int,
                           _=Depends(_auth.require_user)):
    t = db.get_content_template(template_id)
    if not t:
        raise HTTPException(404, "模板不存在")
    return t


@app.put("/api/content-templates/{template_id}")
async def api_update_template(template_id: int, body: dict,
                              _=Depends(_auth.require_user)):
    fields = {}
    for k in ("name", "platform", "title_template", "text_template", "variables"):
        if k in body:
            fields[k] = body[k]
    if not fields:
        raise HTTPException(400, "没有可更新的字段")
    db.update_content_template(template_id, **fields)
    return {"ok": True}


@app.delete("/api/content-templates/{template_id}")
async def api_delete_template(template_id: int,
                              _=Depends(_auth.require_user)):
    db.delete_content_template(template_id)
    return {"ok": True}


@app.post("/api/content-templates/{template_id}/render")
async def api_render_template(template_id: int, body: dict,
                              _=Depends(_auth.require_user)):
    """用给定变量渲染模板，返回标题和正文。"""
    t = db.get_content_template(template_id)
    if not t:
        raise HTTPException(404, "模板不存在")
    variables = body.get("variables", {})
    title = db.render_template(t.get("title_template", ""), variables)
    text = db.render_template(t.get("text_template", ""), variables)
    return {"ok": True, "title": title, "text": text}


# ---------- 阶段三: 发布场景模板 / 风控 / 分发-场景闭环 ----------

def _publish_templates_dir() -> Path:
    """发布模板目录：优先用户可写目录（可自定义/扩充），回退内置资源目录。"""
    user_dir = DATA_DIR / "publish_templates"
    if user_dir.is_dir():
        return user_dir
    return PUBLISH_TEMPLATES_DIR


@app.get("/api/publish-templates")
async def api_list_publish_templates(platform: str = "",
                                     _=Depends(_auth.require_user)):
    """列出预置发布场景模板。"""
    import json as _json
    tpl_dir = _publish_templates_dir()
    if not tpl_dir.is_dir():
        return []
    results = []
    for f in sorted(tpl_dir.glob("*.json")):
        try:
            data = _json.loads(f.read_text(encoding="utf-8"))
            if platform and data.get("platform", "") != platform:
                continue
            data["file"] = f.name
            results.append(data)
        except Exception:
            continue
    return results


@app.get("/api/publish-templates/{filename}")
async def api_get_publish_template(filename: str,
                                   _=Depends(_auth.require_user)):
    """获取单个发布场景模板。"""
    import json as _json
    path = _publish_templates_dir() / filename
    if not path.is_file() or not path.name.endswith(".json"):
        raise HTTPException(404, "模板不存在")
    return _json.loads(path.read_text(encoding="utf-8"))


@app.post("/api/publish-templates/create-scenario")
async def api_create_scenario_from_template(body: dict,
                                            _=Depends(_auth.require_user)):
    """从发布模板创建场景，可直接用于调度。"""
    import json as _json
    filename = str(body.get("filename", ""))
    name = str(body.get("name", "")).strip()
    if not filename:
        raise HTTPException(400, "模板文件名不能为空")
    path = _publish_templates_dir() / filename
    if not path.is_file():
        raise HTTPException(404, "模板不存在")
    tpl = _json.loads(path.read_text(encoding="utf-8"))
    scenario_name = name or f"[自动] {tpl.get('name', filename)}"
    steps_json = _json.dumps(tpl.get("steps", []))
    sc = db.create_scenario(scenario_name, steps_json)
    return {"ok": True, "scenario_id": sc["id"], "name": scenario_name,
            "steps_count": len(tpl.get("steps", []))}


# --- 风控状态 ---

@app.get("/api/risk/status")
async def api_risk_status(_=Depends(_auth.require_user)):
    """所有设备的风控状态。"""
    from . import risk_control
    return risk_control.get_all_risk_states()


@app.get("/api/risk/status/{serial}")
async def api_risk_status_device(serial: str,
                                 _=Depends(_auth.require_user)):
    """单设备风控状态。"""
    from . import risk_control
    return risk_control.get_risk_state(serial)


@app.post("/api/risk/clear/{serial}")
async def api_risk_clear(serial: str, _=Depends(_auth.require_user)):
    """手动解除设备风控状态。"""
    from . import risk_control
    risk_control.clear_risk(serial)
    return {"ok": True}


# --- 分发-场景闭环 ---

@app.post("/api/distribution-tasks/{task_id}/link-scenario")
async def api_link_scenario(task_id: int, body: dict,
                            _=Depends(_auth.require_user)):
    """为分发任务关联场景（执行发布流程）。"""
    scenario_id = int(body.get("scenario_id", 0))
    if not scenario_id:
        raise HTTPException(400, "场景 ID 不能为空")
    sc = db.get_scenario(scenario_id)
    if not sc:
        raise HTTPException(404, "场景不存在")
    db.execute("UPDATE distribution_tasks SET scenario_id=? WHERE id=?",
               (scenario_id, task_id))
    return {"ok": True}


# ---------- 阶段四: 竞品采集 / A-B测试 / 情感分析 / 多机协作 ----------

# --- 竞品采集源 ---

@app.get("/api/competitor-sources")
async def api_list_competitor_sources(_=Depends(_auth.require_user)):
    return db.list_competitor_sources()


@app.post("/api/competitor-sources")
async def api_create_competitor_source(body: dict, _=Depends(_auth.require_user)):
    name = str(body.get("name", "")).strip()
    url = str(body.get("url", "")).strip()
    if not name or not url:
        raise HTTPException(400, "名称和 URL 不能为空")
    return db.create_competitor_source(
        name, url, str(body.get("platform", "")),
        str(body.get("source_type", "rss")),
        str(body.get("api_key", "")),
        str(body.get("config", "{}")),
        float(body.get("collect_interval", 3600)),
    )


@app.put("/api/competitor-sources/{source_id}")
async def api_update_competitor_source(source_id: int, body: dict,
                                       _=Depends(_auth.require_user)):
    fields = {}
    for k in ("name", "url", "platform", "source_type", "api_key",
              "config", "collect_interval", "enabled"):
        if k in body:
            fields[k] = body[k]
    if not fields:
        raise HTTPException(400, "没有可更新的字段")
    db.update_competitor_source(source_id, **fields)
    return {"ok": True}


@app.delete("/api/competitor-sources/{source_id}")
async def api_delete_competitor_source(source_id: int,
                                       _=Depends(_auth.require_user)):
    db.delete_competitor_source(source_id)
    return {"ok": True}


@app.post("/api/competitor-sources/{source_id}/collect")
async def api_collect_source(source_id: int, _=Depends(_auth.require_user)):
    """手动触发单个采集源立即采集。"""
    from . import collector
    source = db.get_competitor_source(source_id)
    if not source:
        raise HTTPException(404, "采集源不存在")
    items = await collector.collect_source(source)
    return {"ok": True, "new_items": len(items)}


@app.post("/api/competitor-collect/run")
async def api_run_collection_cycle(_=Depends(_auth.require_user)):
    """手动触发一轮完整采集。"""
    from . import collector
    total = await collector.run_collection_cycle()
    return {"ok": True, "new_items": total}


# --- 竞品内容 ---

@app.get("/api/competitor-contents")
async def api_list_competitor_contents(source_id: int = 0, platform: str = "",
                                       status: str = "", limit: int = 100,
                                       _=Depends(_auth.require_user)):
    return db.list_competitor_contents(source_id, platform, status, limit)


@app.put("/api/competitor-contents/{content_id}")
async def api_update_competitor_content(content_id: int, body: dict,
                                        _=Depends(_auth.require_user)):
    fields = {}
    for k in ("title", "content", "status", "tags", "metrics"):
        if k in body:
            fields[k] = body[k]
    db.update_competitor_content(content_id, **fields)
    return {"ok": True}


@app.delete("/api/competitor-contents/{content_id}")
async def api_delete_competitor_content(content_id: int,
                                        _=Depends(_auth.require_user)):
    db.delete_competitor_content(content_id)
    return {"ok": True}


@app.post("/api/competitor-contents/{content_id}/promote")
async def api_promote_competitor_content(content_id: int,
                                         _=Depends(_auth.require_user)):
    """将竞品内容转为自有内容。"""
    result = db.promote_competitor_content(content_id)
    if not result:
        raise HTTPException(404, "内容不存在")
    return {"ok": True, "content": result}


# --- A/B 测试 ---

@app.get("/api/ab-tests")
async def api_list_ab_tests(_=Depends(_auth.require_user)):
    return db.list_ab_tests()


@app.post("/api/ab-tests")
async def api_create_ab_test(body: dict, _=Depends(_auth.require_user)):
    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "测试名称不能为空")
    return db.create_ab_test(name, int(body.get("content_id", 0)))


@app.get("/api/ab-tests/{test_id}")
async def api_get_ab_test(test_id: int, _=Depends(_auth.require_user)):
    t = db.get_ab_test(test_id)
    if not t:
        raise HTTPException(404, "测试不存在")
    return t


@app.put("/api/ab-tests/{test_id}")
async def api_update_ab_test(test_id: int, body: dict,
                             _=Depends(_auth.require_user)):
    fields = {}
    for k in ("name", "status", "winner_variant_id"):
        if k in body:
            fields[k] = body[k]
    db.update_ab_test(test_id, **fields)
    return {"ok": True}


@app.delete("/api/ab-tests/{test_id}")
async def api_delete_ab_test(test_id: int, _=Depends(_auth.require_user)):
    db.delete_ab_test(test_id)
    return {"ok": True}


@app.post("/api/ab-tests/{test_id}/variants")
async def api_create_ab_variant(test_id: int, body: dict,
                                _=Depends(_auth.require_user)):
    test = db.get_ab_test(test_id)
    if not test:
        raise HTTPException(404, "测试不存在")
    variant_key = str(body.get("variant_key", "")).strip()
    title = str(body.get("title", "")).strip()
    if not variant_key or not title:
        raise HTTPException(400, "variant_key 和 title 不能为空")
    return db.create_ab_variant(
        test_id, variant_key, title,
        str(body.get("text", "")), str(body.get("media_path", "")),
        int(body.get("account_id", 0)),
    )


@app.put("/api/ab-variants/{variant_id}")
async def api_update_ab_variant(variant_id: int, body: dict,
                                _=Depends(_auth.require_user)):
    fields = {}
    for k in ("variant_key", "title", "text", "media_path",
              "account_id", "task_id", "status", "views", "likes",
              "comments", "shares", "followers_gained"):
        if k in body:
            fields[k] = body[k]
    db.update_ab_variant(variant_id, **fields)
    return {"ok": True}


@app.post("/api/ab-tests/{test_id}/launch")
async def api_launch_ab_test(test_id: int, body: dict,
                             _=Depends(_auth.require_user)):
    """启动 A/B 测试：为每个变体创建分发任务。"""
    import json as _json
    test = db.get_ab_test(test_id)
    if not test:
        raise HTTPException(404, "测试不存在")
    variants = test.get("variants", [])
    if not variants:
        raise HTTPException(400, "测试没有变体")

    scheduled_at = float(body.get("scheduled_at", time.time()))
    results = []
    for v in variants:
        # 为每个变体创建独立的内容和分发任务
        content = db.create_content(
            title=f"[A/B] {v['title']}",
            type="text",
            text=v.get("text", ""),
            media_path=v.get("media_path", ""),
        )
        task = db.create_distribution_task(
            content_id=content["id"],
            account_id=v["account_id"],
            scheduled_at=scheduled_at,
        )
        if task:
            db.update_ab_variant(v["id"], task_id=task["id"], status="pending")
            results.append({"variant_id": v["id"], "task_id": task["id"],
                            "content_id": content["id"]})

    db.update_ab_test(test_id, status="running", started_at=time.time())
    return {"ok": True, "launched": len(results), "results": results}


@app.get("/api/ab-tests/{test_id}/analytics")
async def api_ab_test_analytics(test_id: int, _=Depends(_auth.require_user)):
    """获取 A/B 测试效果分析。"""
    return db.ab_test_analytics(test_id)


@app.post("/api/ab-tests/{test_id}/conclude")
async def api_conclude_ab_test(test_id: int, body: dict,
                               _=Depends(_auth.require_user)):
    """结束 A/B 测试并标记获胜变体。"""
    winner_id = int(body.get("winner_variant_id", 0))
    analytics = db.ab_test_analytics(test_id)
    if not analytics:
        raise HTTPException(404, "测试不存在")

    # 如果未指定获胜者，自动选择互动分数最高的
    if not winner_id and analytics.get("ranked"):
        winner_id = analytics["ranked"][0]["id"]

    db.update_ab_test(test_id, status="concluded",
                      winner_variant_id=winner_id,
                      ended_at=time.time())
    winner = next((v for v in analytics["variants"] if v["id"] == winner_id), None)
    return {"ok": True, "winner": winner}


# --- 情感分析 ---

@app.get("/api/sentiment/summary")
async def api_sentiment_summary(account_id: int = 0,
                                _=Depends(_auth.require_user)):
    """获取情感分析汇总。"""
    return db.sentiment_summary(account_id)


@app.get("/api/interactions/by-sentiment")
async def api_interactions_by_sentiment(account_id: int = 0,
                                        sentiment: str = "",
                                        limit: int = 100,
                                        _=Depends(_auth.require_user)):
    """按情感标签筛选互动消息。"""
    return db.list_interactions_with_sentiment(account_id, sentiment, limit)


@app.post("/api/interactions/analyze-sentiment")
async def api_analyze_sentiment(body: dict, _=Depends(_auth.require_user)):
    """批量分析互动消息的情感倾向。"""
    from . import sentiment as _sentiment
    result = _sentiment.batch_analyze_interactions(
        int(body.get("account_id", 0)),
        int(body.get("limit", 100)),
    )
    return {"ok": True, **result}


@app.post("/api/interactions/{msg_id}/analyze")
async def api_analyze_single_sentiment(msg_id: int,
                                       _=Depends(_auth.require_user)):
    """分析单条互动消息的情感。"""
    from . import sentiment as _sentiment
    msg = db.query_one("SELECT * FROM interaction_messages WHERE id=?", (msg_id,))
    if not msg:
        raise HTTPException(404, "消息不存在")
    result = _sentiment.process_interaction(msg)
    return {"ok": True, **result}


# --- 多机协作 ---

@app.get("/api/relay-flows")
async def api_list_relay_flows(_=Depends(_auth.require_user)):
    return db.list_relay_flows()


@app.post("/api/relay-flows")
async def api_create_relay_flow(body: dict, _=Depends(_auth.require_user)):
    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "流水线名称不能为空")
    import json as _json
    steps = body.get("steps", [])
    device_order = body.get("device_order", [])
    return db.create_relay_flow(
        name, _json.dumps(steps, ensure_ascii=False),
        _json.dumps(device_order, ensure_ascii=False),
        str(body.get("description", "")),
    )


@app.get("/api/relay-flows/{flow_id}")
async def api_get_relay_flow(flow_id: int, _=Depends(_auth.require_user)):
    flow = db.get_relay_flow(flow_id)
    if not flow:
        raise HTTPException(404, "流水线不存在")
    return flow


@app.put("/api/relay-flows/{flow_id}")
async def api_update_relay_flow(flow_id: int, body: dict,
                                _=Depends(_auth.require_user)):
    import json as _json
    fields = {}
    for k in ("name", "description"):
        if k in body:
            fields[k] = body[k]
    if "steps" in body:
        fields["steps"] = _json.dumps(body["steps"], ensure_ascii=False)
    if "device_order" in body:
        fields["device_order"] = _json.dumps(body["device_order"], ensure_ascii=False)
    db.update_relay_flow(flow_id, **fields)
    return {"ok": True}


@app.delete("/api/relay-flows/{flow_id}")
async def api_delete_relay_flow(flow_id: int, _=Depends(_auth.require_user)):
    db.delete_relay_flow(flow_id)
    return {"ok": True}


@app.post("/api/relay-flows/{flow_id}/run")
async def api_run_relay_flow(flow_id: int, body: dict,
                             _=Depends(_auth.require_user)):
    """启动多机协作流水线。"""
    import json as _json
    flow = db.get_relay_flow(flow_id)
    if not flow:
        raise HTTPException(404, "流水线不存在")

    try:
        steps = _json.loads(flow["steps"]) if flow["steps"] else []
        device_order = _json.loads(flow["device_order"]) if flow["device_order"] else []
    except (json.JSONDecodeError, TypeError):
        raise HTTPException(400, "流水线配置格式错误")
    if not steps:
        raise HTTPException(400, "流水线步骤为空，请先配置步骤")
    if not device_order:
        raise HTTPException(400, "设备顺序列表为空")

    # 检查设备在线
    online = {d["serial"] for d in await adb.list_devices() if d["state"] == "device"}
    available = [s for s in device_order if s in online]
    if not available:
        raise HTTPException(400, "所有目标设备均不在线")

    db.update_relay_flow(flow_id, status="running", current_device_idx=0)

    # 构建接力场景：按设备顺序执行，每段用 relay 步骤切换设备
    relay_steps = []
    for i, serial in enumerate(available):
        if i == 0:
            # 第一台设备直接执行主步骤
            relay_steps.extend(steps)
        else:
            # 后续设备通过 relay 步骤接管
            prev_serial = available[i - 1]
            relay_steps.append({
                "type": "relay",
                "target_serial": serial,
                "steps": steps,
                "wait_complete": True,
                "on_fail": "abort",
            })

    run_id = await scenario.start_run(
        relay_steps, 1, available[:1],  # 从第一台设备开始
        body.get("vars") or {},
        scenario_name=f"[接力] {flow['name']}",
    )
    db.update_relay_flow(flow_id, run_id=run_id)
    bus.info(f"接力流水线[{flow['name']}] 启动 run={run_id[:8]} 设备={available}")
    return {"ok": True, "run_id": run_id, "devices": available}


# ---------- 自动化养号 (Warmup) ----------

def _serialize_warmup_payload(body: dict, existing: Optional[dict] = None) -> dict:
    platform = str(body.get("platform") or (existing or {}).get("platform") or "douyin").strip().lower()
    if platform not in ("douyin", "tiktok", "custom"):
        platform = "custom"
    fields: dict = {}
    if "name" in body or existing is None:
        name = str(body.get("name") or "").strip()
        if not name and existing is None:
            raise HTTPException(400, "养号方案名称不能为空")
        if name:
            fields["name"] = name
    fields["platform"] = platform
    if "enabled" in body:
        fields["enabled"] = 1 if body["enabled"] else 0
    elif existing is None:
        fields["enabled"] = 1
    if "stagger_min_sec" in body:
        fields["stagger_min_sec"] = max(0, int(body["stagger_min_sec"] or 0))
    if "stagger_max_sec" in body:
        fields["stagger_max_sec"] = max(fields.get("stagger_min_sec", 0), int(body["stagger_max_sec"] or 0))
    if "battery_min" in body:
        fields["battery_min"] = max(5, min(90, int(body["battery_min"] or 15)))
    if "temp_max" in body:
        fields["temp_max"] = max(30.0, min(60.0, float(body["temp_max"] or 43.0)))

    def _dump_field(val, default_val):
        if isinstance(val, str):
            return val
        return json.dumps(val if val is not None else default_val, ensure_ascii=False)

    if "target" in body or existing is None:
        fields["target_json"] = _dump_field(body.get("target"), {"mode": "all", "serials": [], "group_id": 0})
    if "active_windows" in body or existing is None:
        fields["active_windows_json"] = _dump_field(body.get("active_windows"), warmup_profiles.default_active_windows())
    if "keywords" in body or existing is None:
        fields["keywords_json"] = _dump_field(body.get("keywords"), warmup_profiles.default_keywords(platform))
    if "comments" in body or existing is None:
        fields["comments_json"] = _dump_field(body.get("comments"), warmup_profiles.default_comments(platform))
    if "stages" in body or existing is None:
        fields["stages_json"] = _dump_field(body.get("stages"), warmup_profiles.default_stages())
    if "llm_config" in body or existing is None:
        fields["llm_config_json"] = _dump_field(body.get("llm_config"), warmup_profiles.default_llm_config())
    if "profile_override" in body or existing is None:
        fields["profile_override_json"] = _dump_field(body.get("profile_override"), {})
    return fields


@app.get("/api/warmup/profiles")
async def api_warmup_profiles(_=Depends(_auth.require_user)):
    return warmup_profiles.list_profiles()


@app.get("/api/warmup/presets")
async def api_warmup_presets(_=Depends(_auth.require_user)):
    return warmup_profiles.list_preset_templates()


@app.post("/api/warmup/presets/{preset_id}/apply")
async def api_apply_warmup_preset(preset_id: str, body: dict = None, _=Depends(_auth.require_user)):
    try:
        plan = warmup.create_plan_from_preset(preset_id, overrides=body or {})
        bus.info(f"已套用养号模板[{preset_id}] 创建方案: {plan['name']}")
        return {"ok": True, "plan": plan}
    except ValueError as e:
        raise HTTPException(404, str(e))


@app.get("/api/warmup/defaults")
async def api_warmup_defaults(platform: str = "douyin", _=Depends(_auth.require_user)):
    plat = (platform or "douyin").strip().lower()
    return {
        "platform": plat,
        "active_windows": warmup_profiles.default_active_windows(),
        "keywords": warmup_profiles.default_keywords(plat),
        "comments": warmup_profiles.default_comments(plat),
        "stages": warmup_profiles.default_stages(),
        "llm_config": warmup_profiles.default_llm_config(),
        "profile": warmup_profiles.get_profile(plat),
    }


@app.get("/api/warmup/status")
async def api_warmup_status(_=Depends(_auth.require_user)):
    return await warmup.warmup_manager.get_status_snapshot()


@app.get("/api/warmup/plans")
async def api_warmup_plans(_=Depends(_auth.require_user)):
    snap = await warmup.warmup_manager.get_status_snapshot()
    return snap["plans"]


@app.post("/api/warmup/plans")
async def api_create_warmup_plan(body: dict, _=Depends(_auth.require_user)):
    fields = _serialize_warmup_payload(body or {})
    plan = db.create_warmup_plan(**fields)
    bus.info(f"已创建养号方案: {plan['name']} ({plan['platform']})")
    return {"ok": True, "plan": plan}


@app.put("/api/warmup/plans/{plan_id}")
async def api_update_warmup_plan(plan_id: int, body: dict, _=Depends(_auth.require_user)):
    existing = db.get_warmup_plan(plan_id)
    if not existing:
        raise HTTPException(404, "养号方案不存在")
    fields = _serialize_warmup_payload(body or {}, existing=existing)
    updated = db.update_warmup_plan(plan_id, **fields)
    return {"ok": True, "plan": updated}


@app.delete("/api/warmup/plans/{plan_id}")
async def api_delete_warmup_plan(plan_id: int, _=Depends(_auth.require_user)):
    existing = db.get_warmup_plan(plan_id)
    if not existing:
        raise HTTPException(404, "养号方案不存在")
    await warmup.warmup_manager.stop_plan(plan_id)
    db.delete_warmup_plan(plan_id)
    return {"ok": True}


@app.post("/api/warmup/plans/{plan_id}/start")
async def api_start_warmup_plan(plan_id: int, body: dict = None, _=Depends(_auth.require_user)):
    body = body or {}
    immediate = bool(body.get("immediate", True))
    serials = body.get("serials")
    try:
        res = await warmup.warmup_manager.start_plan(plan_id, immediate=immediate, serials=serials)
        return {"ok": True, **res}
    except ValueError as e:
        raise HTTPException(404, str(e))


@app.post("/api/warmup/plans/{plan_id}/pause")
async def api_pause_warmup_plan(plan_id: int, _=Depends(_auth.require_user)):
    if not db.get_warmup_plan(plan_id):
        raise HTTPException(404, "养号方案不存在")
    stopped = await warmup.warmup_manager.pause_plan(plan_id)
    return {"ok": True, "stopped": stopped}


@app.post("/api/warmup/plans/{plan_id}/stop")
async def api_stop_warmup_plan(plan_id: int, _=Depends(_auth.require_user)):
    if not db.get_warmup_plan(plan_id):
        raise HTTPException(404, "养号方案不存在")
    stopped = await warmup.warmup_manager.stop_plan(plan_id)
    return {"ok": True, "stopped": stopped}


@app.post("/api/warmup/stop_all")
async def api_warmup_stop_all(_=Depends(_auth.require_user)):
    stopped = await warmup.warmup_manager.stop_all()
    bus.warn(f"养号全局急停已触发，停止任务数={stopped}")
    return {"ok": True, "stopped": stopped}


@app.post("/api/warmup/devices/{serial}/resume")
async def api_warmup_resume_device(serial: str, body: dict = None, _=Depends(_auth.require_user)):
    body = body or {}
    plan_id = int(body.get("plan_id") or 0)
    clear_risk = bool(body.get("clear_risk", True))
    if not plan_id:
        states = db.list_warmup_device_states(serial=serial)
        if not states:
            raise HTTPException(404, "未找到该设备的养号记录")
        plan_id = int(states[0]["plan_id"])
    st = await warmup.warmup_manager.resume_device(plan_id, serial, clear_risk=clear_risk)
    return {"ok": True, "state": st}


@app.post("/api/warmup/devices/{serial}/pause")
async def api_warmup_pause_device(serial: str, body: dict = None, _=Depends(_auth.require_user)):
    body = body or {}
    plan_id = int(body.get("plan_id") or 0)
    if not plan_id:
        states = db.list_warmup_device_states(serial=serial)
        if not states:
            raise HTTPException(404, "未找到该设备的养号记录")
        plan_id = int(states[0]["plan_id"])
    st = await warmup.warmup_manager.pause_device(plan_id, serial)
    return {"ok": True, "state": st}


@app.post("/api/warmup/devices/{serial}/reset_stage")
async def api_warmup_reset_device_stage(serial: str, body: dict = None, _=Depends(_auth.require_user)):
    body = body or {}
    plan_id = int(body.get("plan_id") or 0)
    day_index = max(1, int(body.get("day_index", 1) or 1))
    if not plan_id:
        states = db.list_warmup_device_states(serial=serial)
        if not states:
            raise HTTPException(404, "未找到该设备的养号记录")
        plan_id = int(states[0]["plan_id"])
    st = warmup.warmup_manager.reset_device_stage(plan_id, serial, day_index=day_index)
    return {"ok": True, "state": st}


@app.get("/api/warmup/logs")
async def api_warmup_logs(
    plan_id: Optional[int] = None,
    serial: Optional[str] = None,
    limit: int = 100,
    _=Depends(_auth.require_user),
):
    return db.list_warmup_logs(plan_id=plan_id, serial=serial or None, limit=limit)


@app.get("/api/warmup/stats")
async def api_warmup_stats(
    plan_id: Optional[int] = None,
    days: int = 7,
    _=Depends(_auth.require_user),
):
    return db.warmup_daily_stats(plan_id=plan_id, days=days)


@app.post("/api/warmup/llm/test")
async def api_warmup_llm_test(body: dict, _=Depends(_auth.require_user)):
    body = body or {}
    llm_cfg = body.get("llm_config") if isinstance(body.get("llm_config"), dict) else body
    keyword = str(body.get("keyword") or "生活分享")
    return await warmup.test_llm_config(llm_cfg, keyword=keyword)


@app.get("/api/warmup/plans/{plan_id}/export")
async def api_export_warmup_plan(plan_id: int, _=Depends(_auth.require_user)):
    plan = db.get_warmup_plan(plan_id)
    if not plan:
        raise HTTPException(404, "养号方案不存在")
    llm_cfg = json.loads(plan.get("llm_config_json") or "{}")
    if isinstance(llm_cfg, dict) and llm_cfg.get("api_key"):
        llm_cfg["api_key"] = ""  # 导出脱敏，不泄露密钥
    return {
        "name": plan["name"],
        "platform": plan["platform"],
        "enabled": bool(plan["enabled"]),
        "target": json.loads(plan.get("target_json") or "{}"),
        "active_windows": json.loads(plan.get("active_windows_json") or "[]"),
        "stagger_min_sec": plan["stagger_min_sec"],
        "stagger_max_sec": plan["stagger_max_sec"],
        "keywords": json.loads(plan.get("keywords_json") or "[]"),
        "comments": json.loads(plan.get("comments_json") or "[]"),
        "stages": json.loads(plan.get("stages_json") or "[]"),
        "llm_config": llm_cfg,
        "profile_override": json.loads(plan.get("profile_override_json") or "{}"),
        "battery_min": plan["battery_min"],
        "temp_max": plan["temp_max"],
    }


@app.post("/api/warmup/plans/import")
async def api_import_warmup_plan(body: dict, _=Depends(_auth.require_user)):
    data = dict(body or {})
    if not data.get("name"):
        data["name"] = f"导入养号方案 {time.strftime('%m%d-%H%M')}"
    fields = _serialize_warmup_payload(data)
    plan = db.create_warmup_plan(**fields)
    return {"ok": True, "plan": plan}


# ── 自动注册 & 邮箱池 REST API ─────────────────────────────────────────

def _mask_mail_row(row: Optional[dict]) -> Optional[dict]:
    if not row:
        return None
    out = dict(row)
    has_pwd = bool(out.get("password"))
    out["password_set"] = has_pwd
    out["password"] = "******" if has_pwd else ""
    return out


@app.get("/api/reg/mail_accounts")
async def api_list_mail_accounts(status: Optional[str] = None, _=Depends(_auth.require_user)):
    rows = db.list_mail_configs(status=status)
    return {"items": [_mask_mail_row(r) for r in rows]}


@app.post("/api/reg/mail_accounts")
async def api_save_mail_account(body: dict, _=Depends(_auth.require_user)):
    data = dict(body or {})
    mail_id = data.get("id")
    email_addr = str(data.get("email") or "").strip()
    if not email_addr or "@" not in email_addr:
        raise HTTPException(400, "请填写有效的邮箱地址")

    if mail_id:
        existing = db.get_mail_config(int(mail_id))
        if not existing:
            raise HTTPException(404, "邮箱配置不存在")
        update_fields = {
            "label": str(data.get("label") or "").strip(),
            "email": email_addr,
            "username": str(data.get("username") or email_addr).strip(),
            "imap_host": str(data.get("imap_host") or "").strip(),
            "imap_port": int(data.get("imap_port") or 0),
            "security": str(data.get("security") or "auto").strip().lower(),
            "alias_pattern": str(data.get("alias_pattern") or "").strip(),
            "pop3_host": str(data.get("pop3_host") or "").strip(),
            "pop3_port": int(data.get("pop3_port") or 110),
            "status": str(data.get("status") or existing.get("status") or "available").strip(),
        }
        raw_pwd = str(data.get("password") or "")
        if raw_pwd and raw_pwd != "******":
            update_fields["password"] = raw_pwd
        row = db.update_mail_config(int(mail_id), **update_fields)
    else:
        raw_pwd = str(data.get("password") or "")
        if not raw_pwd:
            raise HTTPException(400, "首次添加邮箱必须填写密码/授权码")
        row = db.create_mail_config(
            email_addr,
            raw_pwd,
            label=str(data.get("label") or "").strip(),
            username=str(data.get("username") or email_addr).strip(),
            imap_host=str(data.get("imap_host") or "").strip(),
            imap_port=int(data.get("imap_port") or 0),
            security=str(data.get("security") or "auto").strip().lower(),
            alias_pattern=str(data.get("alias_pattern") or "").strip(),
            pop3_host=str(data.get("pop3_host") or "").strip(),
            pop3_port=int(data.get("pop3_port") or 110),
            status=str(data.get("status") or "available").strip(),
        )
    return {"ok": True, "item": _mask_mail_row(row)}


@app.delete("/api/reg/mail_accounts/{mail_id}")
async def api_delete_mail_account(mail_id: int, _=Depends(_auth.require_user)):
    if not db.get_mail_config(int(mail_id)):
        raise HTTPException(404, "邮箱配置不存在")
    db.delete_mail_config(int(mail_id))
    return {"ok": True}


@app.post("/api/reg/mail/test")
async def api_test_mail_account(body: dict, _=Depends(_auth.require_user)):
    data = dict(body or {})
    mail_id = data.get("id")
    saved = db.get_mail_config(int(mail_id)) if mail_id else None
    if mail_id and not saved:
        raise HTTPException(404, "邮箱配置不存在")

    cfg = dict(saved or {})
    for key in ("email", "username", "imap_host", "security", "pop3_host"):
        if key in data and data.get(key) not in (None, ""):
            cfg[key] = str(data[key]).strip()
    if data.get("imap_port") not in (None, ""):
        cfg["imap_port"] = int(data["imap_port"])
    if data.get("pop3_port") not in (None, ""):
        cfg["pop3_port"] = int(data["pop3_port"])
    raw_pwd = str(data.get("password") or "")
    if raw_pwd and raw_pwd != "******":
        cfg["password"] = raw_pwd

    res = await mail_client.async_test_mail_connection(cfg)
    if saved:
        db.update_mail_config(
            int(saved["id"]),
            last_protocol=str(res.get("protocol") or ""),
            last_tested_at=time.time(),
            last_error=str(res.get("error") or ""),
        )
    return res


@app.get("/api/reg/tasks")
async def api_list_reg_tasks(
    serial: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 100,
    _=Depends(_auth.require_user),
):
    rows = db.list_reg_tasks(serial=serial, status=status, limit=limit)
    for r in rows:
        r["live_running"] = registrar.reg_manager.is_task_running(int(r["id"]))
    return {"items": rows}


@app.post("/api/reg/start")
async def api_start_reg_tasks(body: dict, _=Depends(_auth.require_user)):
    data = dict(body or {})
    target = str(data.get("target") or "mobile").strip().lower()
    serials = [str(s).strip() for s in (data.get("serials") or []) if str(s).strip()]
    if target != "web" and not serials:
        raise HTTPException(400, "手机端注册请先在左侧勾选至少一台在线设备（或切换为 PC 浏览器模式）")
    mail_id = data.get("mail_config_id")
    res = await registrar.reg_manager.start_registration(
        serials,
        platform=str(data.get("platform") or "tiktok").strip().lower(),
        mail_config_id=int(mail_id) if mail_id not in (None, "") else None,
        mode=str(data.get("mode") or "single").strip().lower(),
        target=target,
        web_count=int(data.get("web_count") or 1),
        alias_pattern=str(data.get("alias_pattern") or ""),
        custom_password=str(data.get("custom_password") or ""),
        custom_username=str(data.get("custom_username") or ""),
        birthday=str(data.get("birthday") or ""),
    )
    return {"ok": True, **res}


@app.post("/api/reg/tasks/{task_id}/focus")
async def api_focus_reg_task(task_id: int, _=Depends(_auth.require_user)):
    try:
        return await registrar.reg_manager.focus_web_task(task_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/reg/registered_emails")
async def api_list_registered_emails(_=Depends(_auth.require_user)):
    fpath = db.registered_emails_file()
    items = db.list_registered_email_entries()
    return {
        "file_path": str(fpath),
        "count": len(db.load_registered_emails()),
        "items": items[:100],
    }


@app.post("/api/reg/tasks/{task_id}/resume")
async def api_resume_reg_task(task_id: int, _=Depends(_auth.require_user)):
    try:
        return await registrar.reg_manager.resume_after_captcha(task_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/reg/tasks/{task_id}/stop")
async def api_stop_reg_task(task_id: int, _=Depends(_auth.require_user)):
    row = await registrar.reg_manager.stop_task(task_id)
    if not row:
        raise HTTPException(404, "注册任务不存在")
    return {"ok": True, "task": row}


@app.delete("/api/reg/tasks/{task_id}")
async def api_delete_reg_task(task_id: int, _=Depends(_auth.require_user)):
    if not db.get_reg_task(int(task_id)):
        raise HTTPException(404, "注册任务不存在")
    await registrar.reg_manager.stop_task(task_id)
    db.delete_reg_task(int(task_id))
    return {"ok": True}


@app.get("/api/apk_repo")
async def api_apk_repo_list(_=Depends(_auth.require_user)):
    return {
        "items": app_hub.list_repo_items(),
        "presets": app_hub.PRESET_CATALOG,
        "repo_dir": str(app_hub.repo_dir()),
    }


@app.post("/api/apk_repo/upload")
async def api_apk_repo_upload(
    apk: UploadFile = File(...),
    name: str = Form(""),
    package: str = Form(""),
    _=Depends(_auth.require_user),
):
    fname = Path(str(apk.filename or "upload.apk")).name
    dest = UPLOADS_DIR / fname
    with open(dest, "wb") as f:
        while chunk := await apk.read(1 << 20):
            f.write(chunk)
    try:
        item = app_hub.register_package_in_repo(
            dest,
            filename=fname,
            name=name,
            package=package,
            source="upload",
            move_src=True,
        )
    except ValueError as e:
        with suppress(OSError):
            dest.unlink()
        raise HTTPException(400, str(e))
    return {"ok": True, "item": item}


@app.post("/api/apk_repo/download")
async def api_apk_repo_download(body: dict = None, _=Depends(_auth.require_user)):
    body = body or {}
    preset_id = str(body.get("preset_id") or "").strip()
    url = str(body.get("url") or "").strip()
    try:
        if preset_id:
            item = await app_hub.download_preset_to_repo(preset_id)
        elif url:
            item = await app_hub.download_url_to_repo(
                url,
                name=str(body.get("name") or "").strip(),
                package=str(body.get("package") or "").strip(),
            )
        else:
            raise ValueError("请提供 preset_id 或下载直链 url")
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"下载或校验安装包失败: {e}")
    return {"ok": True, "item": item}


@app.post("/api/apk_repo/pull_from_device")
async def api_apk_repo_pull_from_device(body: dict = None, _=Depends(_auth.require_user)):
    body = body or {}
    serial = str(body.get("serial") or "").strip()
    package = str(body.get("package") or "").strip()
    name = str(body.get("name") or "").strip()
    if not serial or not package:
        raise HTTPException(400, "请选择源设备并填写目标应用包名")
    try:
        item = await app_hub.pull_package_from_device(serial, package, name=name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except adb.AdbError as e:
        raise HTTPException(502, f"提取设备应用失败: {e}")
    return {"ok": True, "item": item}


@app.post("/api/apk_repo/{item_id}/install")
async def api_apk_repo_install(item_id: str, body: dict = None, _=Depends(_auth.require_user)):
    body = body or {}
    serials = body.get("serials") or []
    extra = [str(x).strip() for x in (body.get("extra_args") or []) if str(x).strip()]
    try:
        res = await app_hub.batch_install_repo_item(item_id, serials, extra_args=extra or None)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return res


@app.delete("/api/apk_repo/{item_id}")
async def api_apk_repo_delete(item_id: str, _=Depends(_auth.require_user)):
    if str(item_id).startswith("bundled:"):
        raise HTTPException(400, "内置离线安装包不可删除")
    if not app_hub.delete_repo_item(item_id):
        raise HTTPException(404, "软件库条目不存在")
    return {"ok": True}


@app.get("/metrics")
async def api_metrics():
    """Prometheus 指标(text/plain)。"""
    rows = db.list_devices()
    online = sum(1 for r in rows if r["last_seen"] and (time.time() - _last_seen_ts(r)) < 15)
    active_streams = len(hub._clients)
    lines = [
        "# HELP narcifarm_devices_total 注册设备总数",
        "# TYPE narcifarm_devices_total gauge",
        f"narcifarm_devices_total {len(rows)}",
        "# HELP narcifarm_devices_online 当前在线设备数",
        "# TYPE narcifarm_devices_online gauge",
        f"narcifarm_devices_online {online}",
        "# HELP narcifarm_streams_active 活跃投屏会话数",
        "# TYPE narcifarm_streams_active gauge",
        f"narcifarm_streams_active {active_streams}",
        "# HELP narcifarm_uptime_seconds 服务运行时长(秒)",
        "# TYPE narcifarm_uptime_seconds counter",
        f"narcifarm_uptime_seconds {int(time.time() - _START_TIME)}",
    ]
    return Response(chr(10).join(lines) + chr(10), media_type="text/plain; version=0.0.4")


def _last_seen_ts(row: dict) -> float:
    try:
        return time.mktime(time.strptime(row["last_seen"], "%Y-%m-%d %H:%M:%S"))
    except Exception:
        return 0.0


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "narci.main:app",
        host=HOST,
        port=PORT,
        log_level="warning",
        ws_ping_interval=None,
        ws_ping_timeout=None,
    )
