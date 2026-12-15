"""自动化养号引擎：分阶段成长策略、拟人化交互、错峰调度、风控熔断与 LLM 评论生成。

严格遵守安全边界：
- 检测到验证码 / 安全验证 / 限流 / 异常提示时，绝不尝试自动破解或绕过；
  立即暂停当前设备养号任务、截图取证、写入告警并发送 Webhook，等待人工在实时投屏中接管。
- 设备被用户实时投屏或场景引擎占用时，自动让步不抢焦点。
- 支持 Android ADB（USB/Wi-Fi）、免 ADB 伴侣 APK（apk:）及 iOS WDA/DeviceKit（ios:）。
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import random
import re
import time
from typing import Any, Callable, Optional

import httpx

from . import adb, db, human_input, risk_control, scenario, warmup_profiles
from .config import CAPTURES_DIR
from .events import bus
from .ios_bridge import ios_hub
from .mobile_agent import mobile_hub


class RiskTriggered(Exception):
    """检测到平台风控信号，需立即中止当前会话并交由人工处理。"""

    def __init__(self, reason: str, details: Optional[list[dict]] = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.details = details or []


def _parse_json(raw: Any, default: Any) -> Any:
    if isinstance(raw, type(default)):
        return raw
    if not raw:
        return default
    try:
        val = json.loads(raw)
        return val if isinstance(val, type(default)) else default
    except Exception:
        return default


def spin_template(text: str, keyword: str = "") -> str:
    """解析 {选项A|选项B|选项C} 随机变体语法及 {kw} 关键词占位符。"""
    s = str(text or "").strip()
    if not s:
        return ""
    if "{kw}" in s:
        s = s.replace("{kw}", keyword or "这个内容")
    # 由内向外替换所有 {a|b} 分组
    pattern = re.compile(r"\{([^{}]*\|[^{}]*)\}")
    for _ in range(5):
        if not pattern.search(s):
            break
        s = pattern.sub(lambda m: random.choice(m.group(1).split("|")), s)
    return re.sub(r"\s+", " ", s).strip()


def _clean_llm_comment(raw: str) -> str:
    txt = str(raw or "").strip()
    if "\n" in txt:
        txt = next((line.strip() for line in txt.splitlines() if line.strip()), txt)
    txt = re.sub(r"^[\-\*\d\.\)\s]+", "", txt)
    txt = txt.strip(" \"'“”‘’`「」")
    if len(txt) > 45:
        txt = txt[:45].rstrip("，,、 ")
    return txt


async def _call_openai_compatible(llm_cfg: dict, keyword: str = "", context_text: str = "") -> str:
    base_url = str(llm_cfg.get("base_url") or "").strip().rstrip("/")
    api_key = str(llm_cfg.get("api_key") or "").strip()
    model = str(llm_cfg.get("model") or "").strip()
    if not base_url or not api_key or not model:
        raise ValueError("LLM 配置缺少 base_url / api_key / model")

    url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    system_prompt = str(
        llm_cfg.get("system_prompt")
        or warmup_profiles.default_llm_config()["system_prompt"]
    )
    user_parts = []
    if keyword:
        user_parts.append(f"内容主题关键词：{keyword}")
    if context_text:
        user_parts.append(f"画面参考文字：{context_text[:200]}")
    if not user_parts:
        user_parts.append("主题：日常短视频分享")
    user_parts.append("请直接输出一条简短自然的真实评论：")

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": "\n".join(user_parts)},
        ],
        "temperature": float(llm_cfg.get("temperature", 0.85) or 0.85),
        "max_tokens": int(llm_cfg.get("max_tokens", 80) or 80),
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    timeout = max(3.0, min(60.0, float(llm_cfg.get("timeout_sec", 12) or 12)))
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(url, json=payload, headers=headers)
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("LLM 返回缺少 choices")
    msg = choices[0].get("message") or {}
    content = _clean_llm_comment(msg.get("content") or choices[0].get("text") or "")
    if not content:
        raise RuntimeError("LLM 返回空评论内容")
    return content


async def generate_comment(
    plan: dict,
    keyword: str = "",
    context_text: str = "",
) -> tuple[str, str]:
    """生成养号评论，优先调用已启用的 LLM 接口，失败或未启用时自动回退模板语料池。"""
    llm_cfg = _parse_json(plan.get("llm_config_json") or plan.get("llm_config"), {})
    if llm_cfg.get("enabled") and llm_cfg.get("api_key") and llm_cfg.get("base_url"):
        try:
            text = await _call_openai_compatible(llm_cfg, keyword=keyword, context_text=context_text)
            if text:
                return text, "llm"
        except Exception as e:
            bus.warn(f"养号 LLM 生成评论失败，已回退模板池: {type(e).__name__}: {e}")

    pool = _parse_json(plan.get("comments_json") or plan.get("comments"), [])
    if not pool:
        pool = warmup_profiles.default_comments(str(plan.get("platform") or "douyin"))
    chosen = random.choice(pool)
    return spin_template(chosen, keyword=keyword), "template"


async def test_llm_config(llm_cfg: dict, keyword: str = "生活分享") -> dict:
    """前端一键测试 OpenAI 兼容 LLM 评论接口连通性与响应耗时。"""
    t0 = time.time()
    try:
        sample = await _call_openai_compatible(llm_cfg or {}, keyword=keyword)
        return {
            "ok": True,
            "sample": sample,
            "latency_ms": int((time.time() - t0) * 1000),
            "error": "",
        }
    except Exception as e:
        return {
            "ok": False,
            "sample": "",
            "latency_ms": int((time.time() - t0) * 1000),
            "error": f"{type(e).__name__}: {e}",
        }


def _match_node(node: dict, selector: dict) -> bool:
    kind = str(selector.get("kind") or "text").strip()
    val = str(selector.get("value") or "").strip()
    if not val:
        return False
    contains = bool(selector.get("contains", False))
    field_map = {
        "text": node.get("text") or "",
        "desc": node.get("desc") or node.get("content_desc") or "",
        "id": node.get("id") or node.get("resource_id") or "",
        "class": node.get("class") or "",
        "package": node.get("package") or "",
    }
    target = str(field_map.get(kind, ""))
    return (val in target) if contains else (target == val)


async def locate_and_tap(
    serial: str,
    action_spec: Optional[dict],
    size: tuple[int, int],
    nodes_cache: Optional[list[dict]] = None,
) -> bool:
    """多级回退点击：控件树选择器 -> 图像模板匹配 -> 归一化坐标兜底。"""
    if not action_spec:
        return False
    selectors = action_spec.get("selectors") or []
    if selectors:
        nodes = nodes_cache
        if nodes is None:
            with contextlib.suppress(Exception):
                nodes = await adb.dump_hierarchy(serial, timeout=12)
        if nodes:
            for sel in selectors:
                hit = next((n for n in nodes if _match_node(n, sel) and n.get("center")), None)
                if hit:
                    cx, cy = hit["center"]
                    rect = adb._bounds_rect(hit.get("bounds", ""))
                    await human_input.human_tap(serial, cx, cy, size, bounds=rect)
                    return True

    templates = action_spec.get("templates") or []
    if templates:
        from . import vision
        for tpl_name in templates:
            try:
                path = vision.resolve_template(str(tpl_name))
                res = await vision.match_on_device(serial, path, float(action_spec.get("threshold", 0.78)))
                if res is not None:
                    await human_input.human_tap(serial, res[0], res[1], size)
                    return True
            except Exception:
                continue

    pct = action_spec.get("ios_pct") if ios_hub.is_ios(serial) else action_spec.get("android_pct")
    if not pct:
        pct = action_spec.get("pct")
    if isinstance(pct, (list, tuple)) and len(pct) == 2:
        await human_input.human_tap_pct(serial, float(pct[0]), float(pct[1]), size)
        return True
    return False


async def dismiss_popups(serial: str, profile: dict, size: tuple[int, int]) -> Optional[str]:
    """清理常见开屏/升级/青少年模式弹窗，避免阻塞主循环。"""
    keywords = profile.get("dismiss_popups") or []
    if not keywords:
        return None
    try:
        nodes = await adb.dump_hierarchy(serial, timeout=10)
    except Exception:
        return None
    if not nodes:
        return None
    for kw in keywords:
        kw_s = str(kw).strip()
        if not kw_s:
            continue
        for n in nodes:
            if not n.get("center"):
                continue
            txt = str(n.get("text") or "").strip()
            desc = str(n.get("desc") or n.get("content_desc") or "").strip()
            if (txt == kw_s or desc == kw_s) or (
                (kw_s in txt and len(txt) <= 22) or (kw_s in desc and len(desc) <= 22)
            ):
                cx, cy = n["center"]
                rect = adb._bounds_rect(n.get("bounds", ""))
                await human_input.human_tap(serial, cx, cy, size, bounds=rect)
                return kw_s
    return None


async def check_risk(serial: str, profile: dict) -> Optional[dict]:
    """检测屏幕风控信号（验证码/安全验证/限流/封禁）。绝不自动尝试破解或点击滑块。"""
    keywords = [str(k).strip() for k in (profile.get("risk_keywords") or []) if str(k).strip()]
    matches: list[dict] = []
    if keywords:
        try:
            nodes = await adb.dump_hierarchy(serial, timeout=10)
        except Exception:
            nodes = []
        for n in nodes or []:
            combined = f"{n.get('text') or ''} {n.get('desc') or n.get('content_desc') or ''}".strip()
            if not combined:
                continue
            for kw in keywords:
                if kw.lower() in combined.lower():
                    matches.append({"type": "ui", "keyword": kw, "text": combined[:80]})
                    break
            if matches:
                break

    risk_images = profile.get("risk_images") or []
    if not matches and risk_images:
        from . import vision
        for img_name in risk_images:
            try:
                path = vision.resolve_template(str(img_name))
                res = await vision.match_on_device(serial, path, 0.8)
                if res is not None:
                    matches.append({"type": "image", "template": str(img_name), "score": round(res[2], 3)})
                    break
            except Exception:
                continue

    if not matches:
        return None
    reason = ", ".join(m.get("keyword") or m.get("template") or "risk" for m in matches)
    return {"reason": reason, "matches": matches}


def _device_os_kind(serial: str) -> str:
    if ios_hub.is_ios(serial):
        return "ios"
    if mobile_hub.is_mobile(serial):
        return "apk"
    return "android"


def _parse_hhmm(s: str) -> Optional[int]:
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(s or ""))
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if hh < 0 or hh > 23 or mm < 0 or mm > 59:
        return None
    return hh * 60 + mm


def _cooldown_stage(day_index: int) -> dict[str, Any]:
    return {
        "key": "cooldown",
        "name": f"风控冷却 (Day {day_index})",
        "day_start": 1,
        "day_end": 999,
        "daily_watch_min": 15,
        "session_min": 8,
        "max_views": 20,
        "max_searches": 0,
        "like_rate": 0.0,
        "max_likes": 0,
        "favorite_rate": 0.0,
        "max_favorites": 0,
        "follow_rate": 0.0,
        "max_follows": 0,
        "profile_visit_rate": 0.0,
        "max_profile_visits": 0,
        "comment_read_rate": 0.0,
        "max_comment_reads": 0,
        "comment_enabled": False,
        "comment_rate": 0.0,
        "max_comments": 0,
    }


class WarmupManager:
    """多设备自动化养号调度与状态机控制器。"""

    def __init__(self) -> None:
        self._tasks: dict[tuple[int, str], asyncio.Task] = {}
        self._stop_events: dict[tuple[int, str], asyncio.Event] = {}
        self._busy_checker: Optional[Callable[[str], Optional[str]]] = None

    def set_busy_checker(self, fn: Optional[Callable[[str], Optional[str]]]) -> None:
        self._busy_checker = fn

    def is_running(self, plan_id: int, serial: str) -> bool:
        t = self._tasks.get((int(plan_id), serial))
        return bool(t and not t.done())

    def in_active_window(self, plan: dict, now_dt: Optional[datetime.datetime] = None) -> bool:
        windows = _parse_json(plan.get("active_windows_json") or plan.get("active_windows"), [])
        if not windows:
            return True
        dt = now_dt or datetime.datetime.now()
        cur = dt.hour * 60 + dt.minute
        for win in windows:
            if not isinstance(win, dict):
                continue
            s = _parse_hhmm(win.get("start", ""))
            e = _parse_hhmm(win.get("end", ""))
            if s is None or e is None:
                continue
            if s <= e:
                if s <= cur <= e:
                    return True
            else:
                # 跨午夜时段（如 22:00 - 02:00）
                if cur >= s or cur <= e:
                    return True
        return False

    def resolve_stage(
        self,
        plan: dict,
        state: Optional[dict],
        today: Optional[datetime.date] = None,
    ) -> tuple[int, dict[str, Any]]:
        ref_today = today or datetime.date.today()
        start_str = (state or {}).get("start_date") or ref_today.strftime("%Y-%m-%d")
        try:
            start_d = datetime.date.fromisoformat(str(start_str)[:10])
        except ValueError:
            start_d = ref_today
        day_index = max(1, (ref_today - start_d).days + 1)

        if (state or {}).get("stage") == "cooldown":
            return day_index, _cooldown_stage(day_index)

        stages = _parse_json(plan.get("stages_json") or plan.get("stages"), [])
        if not stages:
            stages = warmup_profiles.default_stages()
        chosen = stages[-1]
        for st in stages:
            d1 = int(st.get("day_start", 1) or 1)
            d2 = int(st.get("day_end", 999) or 999)
            if d1 <= day_index <= d2:
                chosen = st
                break
        return day_index, dict(chosen)

    async def resolve_targets(self, plan: dict) -> list[str]:
        target = _parse_json(plan.get("target_json") or plan.get("target"), {})
        mode = str(target.get("mode") or "").strip().lower()
        serials: list[str] = []
        if mode == "all":
            devs = await adb.list_devices()
            serials = [d["serial"] for d in devs if d.get("state") == "device"]
        elif mode == "group" or (not mode and target.get("group_id")):
            gid = int(target.get("group_id") or 0)
            for g in db.list_groups():
                if int(g["id"]) == gid:
                    serials = list(g.get("members") or [])
                    break
        else:
            serials = [str(s).strip() for s in (target.get("serials") or []) if str(s).strip()]
        return list(dict.fromkeys(serials))

    def _quota_reached(self, counter: dict, stage_cfg: dict) -> bool:
        watch_limit = max(60.0, float(stage_cfg.get("daily_watch_min", 20) or 20) * 60.0)
        max_views = max(1, int(stage_cfg.get("max_views", 35) or 35))
        return (
            float(counter.get("watch_sec") or 0) >= watch_limit
            or int(counter.get("feed_views") or 0) >= max_views
        )

    def _spawn_device(self, plan: dict, serial: str, delay_sec: float) -> bool:
        key = (int(plan["id"]), serial)
        if self.is_running(plan["id"], serial):
            return False
        stop_ev = asyncio.Event()
        self._stop_events[key] = stop_ev
        task = asyncio.create_task(self._run_device_session(plan, serial, stop_ev, delay_sec))
        self._tasks[key] = task
        return True

    async def start_plan(
        self,
        plan_id: int,
        immediate: bool = True,
        serials: Optional[list[str]] = None,
    ) -> dict:
        plan = db.get_warmup_plan(int(plan_id))
        if not plan:
            raise ValueError(f"养号方案不存在: id={plan_id}")
        if not plan.get("enabled"):
            plan = db.update_warmup_plan(int(plan_id), enabled=1) or plan
        target_serials = serials if serials is not None else await self.resolve_targets(plan)
        if not target_serials:
            return {"started": [], "skipped": [], "reason": "目标设备列表为空"}

        online = {d["serial"] for d in await adb.list_devices() if d.get("state") == "device"}
        stagger_lo = max(0, int(plan.get("stagger_min_sec") or 0))
        stagger_hi = max(stagger_lo, int(plan.get("stagger_max_sec") or stagger_lo))
        today = time.strftime("%Y-%m-%d")

        started: list[str] = []
        skipped: list[dict] = []
        for idx, serial in enumerate(target_serials):
            if serial not in online:
                skipped.append({"serial": serial, "reason": "offline"})
                continue
            st = db.get_warmup_device_state(plan_id, serial)
            if (st and st.get("status") == "paused_risk") or risk_control.is_at_risk(serial):
                skipped.append({"serial": serial, "reason": "paused_risk"})
                continue
            if self.is_running(plan_id, serial):
                skipped.append({"serial": serial, "reason": "already_running"})
                continue
            _, stage_cfg = self.resolve_stage(plan, st)
            cnt = db.get_warmup_daily_counter(plan_id, serial, today)
            if self._quota_reached(cnt, stage_cfg):
                db.upsert_warmup_device_state(plan_id, serial, status="done_today", current_action="今日配额已完成")
                skipped.append({"serial": serial, "reason": "done_today"})
                continue

            delay = 0.0 if (immediate and (idx == 0 or stagger_hi <= 0)) else (
                random.uniform(1.0, min(8.0, float(stagger_hi))) if immediate
                else random.uniform(float(stagger_lo), float(stagger_hi))
            )
            db.upsert_warmup_device_state(
                plan_id, serial,
                stage=str(stage_cfg.get("key") or "cold_start"),
                status="running",
                next_session_at=time.time() + delay,
                current_action=f"错峰等待 {int(round(delay))}s" if delay >= 1.5 else "准备启动",
                last_error="",
            )
            if self._spawn_device(plan, serial, delay):
                started.append(serial)
        return {"started": started, "skipped": skipped}

    async def pause_plan(self, plan_id: int) -> int:
        plan_id = int(plan_id)
        db.update_warmup_plan(plan_id, enabled=0)
        count = 0
        for (pid, serial), ev in list(self._stop_events.items()):
            if pid == plan_id:
                ev.set()
                db.upsert_warmup_device_state(pid, serial, status="paused_manual", current_action="已手动暂停")
                count += 1
        return count

    async def stop_plan(self, plan_id: int) -> int:
        plan_id = int(plan_id)
        count = 0
        for (pid, serial), ev in list(self._stop_events.items()):
            if pid == plan_id:
                ev.set()
                count += 1
        tasks = [t for (pid, _), t in self._tasks.items() if pid == plan_id and not t.done()]
        if tasks:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=5.0)
        for st in db.list_warmup_device_states(plan_id=plan_id):
            if st["status"] == "running":
                db.upsert_warmup_device_state(plan_id, st["serial"], status="idle", current_action="已停止")
        return count

    async def stop_all(self) -> int:
        count = 0
        for ev in list(self._stop_events.values()):
            ev.set()
            count += 1
        tasks = [t for t in self._tasks.values() if not t.done()]
        if tasks:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=5.0)
        self._tasks.clear()
        self._stop_events.clear()
        return count

    async def pause_device(self, plan_id: int, serial: str) -> dict:
        key = (int(plan_id), serial)
        ev = self._stop_events.get(key)
        if ev:
            ev.set()
        return db.upsert_warmup_device_state(
            int(plan_id), serial, status="paused_manual", current_action="已手动暂停"
        )

    async def resume_device(self, plan_id: int, serial: str, clear_risk: bool = True) -> dict:
        if clear_risk:
            risk_control.clear_risk(serial)
        st = db.upsert_warmup_device_state(
            int(plan_id), serial,
            status="idle",
            next_session_at=0,
            current_action="已解除告警，等待调度",
            last_error="",
        )
        plan = db.get_warmup_plan(int(plan_id))
        if plan:
            db.add_warmup_log(
                int(plan_id), serial, self.resolve_stage(plan, st)[0],
                "manual_resume", "ok", "人工接管解除告警并恢复",
            )
            await self.start_plan(int(plan_id), immediate=True, serials=[serial])
        return db.get_warmup_device_state(int(plan_id), serial) or st

    def reset_device_stage(self, plan_id: int, serial: str, day_index: int = 1) -> dict:
        day_index = max(1, int(day_index or 1))
        start_d = (datetime.date.today() - datetime.timedelta(days=day_index - 1)).strftime("%Y-%m-%d")
        plan = db.get_warmup_plan(int(plan_id))
        tmp_state = {"start_date": start_d, "stage": "cold_start"}
        _, stage_cfg = self.resolve_stage(plan or {}, tmp_state)
        risk_control.clear_risk(serial)
        return db.upsert_warmup_device_state(
            int(plan_id), serial,
            start_date=start_d,
            stage=str(stage_cfg.get("key") or "cold_start"),
            risk_count=0,
            status="idle",
            current_action=f"已调整为 Day {day_index}",
        )

    async def tick(self) -> None:
        """由 scheduler_loop 每 15s 调用一次，自动在时间窗内唤醒到期设备。"""
        plans = db.list_warmup_plans()
        if not plans:
            return
        now = time.time()
        today = time.strftime("%Y-%m-%d")
        try:
            online = {d["serial"] for d in await adb.list_devices() if d.get("state") == "device"}
        except Exception:
            return

        for plan in plans:
            pid = int(plan["id"])
            if not plan.get("enabled"):
                continue
            if not self.in_active_window(plan):
                continue
            serials = await self.resolve_targets(plan)
            if not serials:
                continue
            stagger_lo = max(0, int(plan.get("stagger_min_sec") or 0))
            stagger_hi = max(stagger_lo, int(plan.get("stagger_max_sec") or stagger_lo))
            for serial in serials:
                if serial not in online or self.is_running(pid, serial):
                    continue
                if risk_control.is_at_risk(serial):
                    continue
                st = db.get_warmup_device_state(pid, serial)
                if st and st.get("status") in ("paused_risk", "paused_manual"):
                    continue
                day_index, stage_cfg = self.resolve_stage(plan, st)
                cnt = db.get_warmup_daily_counter(pid, serial, today)
                if self._quota_reached(cnt, stage_cfg):
                    if not st or st.get("status") != "done_today":
                        db.upsert_warmup_device_state(
                            pid, serial, stage=stage_cfg.get("key", "cold_start"),
                            status="done_today", current_action="今日配额已达标",
                        )
                    continue
                if st and st.get("next_session_at", 0) > now:
                    continue
                delay = random.uniform(float(stagger_lo), float(stagger_hi))
                db.upsert_warmup_device_state(
                    pid, serial,
                    stage=str(stage_cfg.get("key") or "cold_start"),
                    status="running",
                    next_session_at=now + delay,
                    current_action=f"Day {day_index} 错峰排队 ({int(round(delay))}s)",
                )
                self._spawn_device(plan, serial, delay)

    async def _handle_risk(
        self,
        plan_id: int,
        serial: str,
        day_index: int,
        reason: str,
    ) -> None:
        shot_path = ""
        with contextlib.suppress(Exception):
            data = await adb.screenshot_bytes(serial, timeout=15)
            risk_dir = CAPTURES_DIR / "risk"
            risk_dir.mkdir(parents=True, exist_ok=True)
            safe_s = re.sub(r"[^A-Za-z0-9._-]", "_", serial)
            fpath = risk_dir / f"warmup_risk_{safe_s}_{int(time.time() * 1000)}.png"
            fpath.write_bytes(data)
            shot_path = str(fpath)

        st = db.get_warmup_device_state(plan_id, serial) or {}
        risk_count = int(st.get("risk_count") or 0) + 1
        next_stage = "cooldown" if risk_count >= 2 else st.get("stage", "cold_start")

        risk_control.set_risk(serial, reason=reason, screenshot=shot_path, require_manual=True)
        db.inc_warmup_daily_counter(plan_id, serial, risk_hits=1)
        db.upsert_warmup_device_state(
            plan_id, serial,
            stage=next_stage,
            status="paused_risk",
            risk_count=risk_count,
            last_error=reason,
            last_risk_screenshot=shot_path,
            current_action="触发风控熔断，等待人工接管",
        )
        db.add_warmup_log(
            plan_id, serial, day_index, "risk_pause", "warn",
            f"检测到风控信号({reason})，已安全暂停", screenshot_path=shot_path,
        )
        bus.warn(f"[养号风控熔断] {serial} (Day {day_index}): {reason} —— 请通过实时投屏人工处理后点击恢复")
        asyncio.create_task(risk_control.notify_risk_webhook(serial, reason, shot_path))

    async def _launch_profile_app(self, serial: str, profile: dict) -> None:
        if ios_hub.is_ios(serial):
            bundle = str(profile.get("ios_bundle_id") or "").strip()
            if not bundle:
                raise RuntimeError("未配置 iOS Bundle ID")
            await adb.launch_app(serial, bundle)
            return
        pkgs = [str(profile.get("android_package") or "").strip()] + [
            str(p).strip() for p in (profile.get("android_alt_packages") or []) if str(p).strip()
        ]
        pkgs = [p for p in pkgs if p]
        if not pkgs:
            raise RuntimeError("未配置 Android 应用包名")
        last_err: Optional[Exception] = None
        for pkg in pkgs:
            try:
                await adb.launch_app(serial, pkg)
                return
            except Exception as e:
                last_err = e
        if last_err:
            raise last_err

    async def _stop_profile_app(self, serial: str, profile: dict) -> None:
        pkg = str(profile.get("ios_bundle_id") if ios_hub.is_ios(serial) else profile.get("android_package") or "").strip()
        if not pkg:
            return
        with contextlib.suppress(Exception):
            await adb.stop_app(serial, pkg)

    async def _run_custom_scenario(
        self,
        plan: dict,
        serial: str,
        scenario_id: int,
        day_index: int,
        stage_cfg: dict,
        stop_ev: asyncio.Event,
    ) -> None:
        pid = int(plan["id"])
        sc = db.get_scenario(int(scenario_id))
        if not sc:
            raise RuntimeError(f"自定义绑定场景不存在: id={scenario_id}")
        steps = _parse_json(sc.get("steps"), [])
        if not steps:
            raise RuntimeError(f"场景[{sc['name']}]步骤为空")
        run_id = await scenario.start_run(
            steps, 1, [serial], scenario_name=f"[养号] {sc['name']}"
        )
        t0 = time.time()
        db.upsert_warmup_device_state(pid, serial, current_action=f"执行自定义场景: {sc['name']}")
        db.add_warmup_log(pid, serial, day_index, "custom_scenario", "ok", f"启动场景 {sc['name']}")
        while not stop_ev.is_set():
            rec = scenario.get_run(run_id)
            dev_st = (rec or {}).get("devices", {}).get(serial, {})
            if dev_st.get("status") in ("done", "error", "aborted"):
                break
            await human_input.human_sleep(1.5, jitter_ratio=0.1, stop_event=stop_ev)
        if stop_ev.is_set():
            await scenario.abort_run(run_id)
        elapsed = round(max(1.0, time.time() - t0), 1)
        db.inc_warmup_daily_counter(pid, serial, watch_sec=elapsed, feed_views=1)
        db.upsert_warmup_device_state(
            pid, serial, status="sleeping",
            next_session_at=time.time() + random.uniform(1200, 3600),
            current_action="自定义场景已完成",
        )

    async def _run_device_session(
        self,
        plan: dict,
        serial: str,
        stop_ev: asyncio.Event,
        delay_sec: float,
    ) -> None:
        pid = int(plan["id"])
        key = (pid, serial)
        today = time.strftime("%Y-%m-%d")
        st = db.get_warmup_device_state(pid, serial)
        day_index, stage_cfg = self.resolve_stage(plan, st)
        override = _parse_json(plan.get("profile_override_json") or plan.get("profile_override"), {})
        profile = warmup_profiles.get_profile(str(plan.get("platform") or "douyin"), override)

        try:
            # 1) 错峰等待（可被立即中断）
            if delay_sec > 0.2:
                await human_input.human_sleep(delay_sec, jitter_ratio=0.05, stop_event=stop_ev)
            if stop_ev.is_set():
                return

            # 2) 前置风控 & 投屏抢占让步 & 电池温度守卫
            if risk_control.is_at_risk(serial):
                db.upsert_warmup_device_state(pid, serial, status="paused_risk", current_action="风控锁定中")
                return
            if self._busy_checker:
                busy_reason = self._busy_checker(serial)
                if busy_reason:
                    db.upsert_warmup_device_state(
                        pid, serial, status="sleeping",
                        next_session_at=time.time() + 180,
                        current_action=f"设备忙({busy_reason})，自动让步 3 分钟",
                    )
                    return

            bat_min = int(plan.get("battery_min") or 15)
            temp_max = float(plan.get("temp_max") or 43.0)
            health = await adb.read_battery_health(serial)
            if health["level"] >= 0 and health["level"] < bat_min:
                db.upsert_warmup_device_state(
                    pid, serial, status="sleeping",
                    next_session_at=time.time() + 900,
                    current_action=f"电量过低({health['level']}% < {bat_min}%)，休眠 15 分钟",
                )
                return
            if health["temp_c"] >= 0 and health["temp_c"] > temp_max:
                db.upsert_warmup_device_state(
                    pid, serial, status="sleeping",
                    next_session_at=time.time() + 900,
                    current_action=f"温度过高({health['temp_c']}°C > {temp_max}°C)，冷却 15 分钟",
                )
                return

            with contextlib.suppress(Exception):
                await adb.ensure_awake(serial)
            size = await adb.get_screen_size(serial)
            if not size or size[0] <= 0 or size[1] <= 0:
                size = (390, 844) if ios_hub.is_ios(serial) else (1080, 1920)

            # 3) 若 custom 平台绑定了自定义场景脚本，直接委托场景引擎运行
            custom_sc_id = int(override.get("custom_scenario_id") or profile.get("custom_scenario_id") or 0)
            if str(plan.get("platform")) == "custom" and custom_sc_id > 0:
                await self._run_custom_scenario(plan, serial, custom_sc_id, day_index, stage_cfg, stop_ev)
                return

            # 4) 启动目标 App
            db.upsert_warmup_device_state(pid, serial, status="running", current_action=f"启动 {profile['name']}")
            await self._launch_profile_app(serial, profile)
            db.add_warmup_log(pid, serial, day_index, "launch_app", "ok", f"启动 {profile['name']}")
            await human_input.human_sleep(3.5, jitter_ratio=0.2, stop_event=stop_ev)
            if stop_ev.is_set():
                return

            # 5) 清理开屏/升级/青少年弹窗 + 初次风控扫描
            dismissed = await dismiss_popups(serial, profile, size)
            if dismissed:
                db.add_warmup_log(pid, serial, day_index, "popup_dismiss", "ok", f"关闭弹窗: {dismissed}")
                await human_input.human_sleep(1.0, stop_event=stop_ev)

            risk = await check_risk(serial, profile)
            if risk:
                raise RiskTriggered(risk["reason"], risk["matches"])

            actions = profile.get("actions") or {}
            keywords = _parse_json(plan.get("keywords_json") or plan.get("keywords"), [])
            if not keywords:
                keywords = warmup_profiles.default_keywords(str(plan.get("platform") or "douyin"))
            active_kw = random.choice(keywords) if keywords else ""

            # 6) 垂直兴趣搜索（受每日 max_searches 限制）
            cnt = db.get_warmup_daily_counter(pid, serial, today)
            max_searches = int(stage_cfg.get("max_searches", 2) or 0)
            if active_kw and int(cnt.get("search_count") or 0) < max_searches and random.random() < 0.7:
                try:
                    db.upsert_warmup_device_state(pid, serial, current_action=f"关键词搜索: {active_kw}")
                    if await locate_and_tap(serial, actions.get("search_entry"), size):
                        await human_input.human_sleep(1.4, stop_event=stop_ev)
                        await locate_and_tap(serial, actions.get("search_input"), size)
                        await human_input.human_sleep(0.7, stop_event=stop_ev)
                        typed = await adb.input_text_unicode(serial, active_kw)
                        if typed:
                            await human_input.human_sleep(0.6, stop_event=stop_ev)
                            if not await locate_and_tap(serial, actions.get("search_submit"), size):
                                await adb.input_keyevent(serial, 66)
                            await human_input.human_sleep(2.5, stop_event=stop_ev)
                            await locate_and_tap(serial, actions.get("search_result"), size)
                            db.inc_warmup_daily_counter(pid, serial, today, search_count=1)
                            db.add_warmup_log(pid, serial, day_index, "search", "ok", f"搜索关键词: {active_kw}")
                            await human_input.human_sleep(2.0, stop_event=stop_ev)
                except Exception as e:
                    bus.warn(f"[{serial}] 养号搜索阶段异常，继续浏览信息流: {e}")

            # 7) 信息流拟人巡航主循环（受每日上限 + 单次会话时长控制）
            session_limit_sec = max(60.0, float(stage_cfg.get("session_min", 15) or 15) * 60.0)
            session_start = time.time()
            view_idx = 0

            while not stop_ev.is_set():
                if self._busy_checker and self._busy_checker(serial):
                    db.upsert_warmup_device_state(
                        pid, serial, status="sleeping",
                        next_session_at=time.time() + 180,
                        current_action="检测到投屏或场景接入，自动让步",
                    )
                    break

                cnt = db.get_warmup_daily_counter(pid, serial, today)
                if self._quota_reached(cnt, stage_cfg):
                    break
                if time.time() - session_start >= session_limit_sec:
                    break

                view_idx += 1
                watch_target = human_input.sample_watch_seconds(stage_cfg)
                db.upsert_warmup_device_state(
                    pid, serial,
                    current_action=f"Day {day_index} 浏览第 {int(cnt.get('feed_views') or 0) + 1} 条 ({int(watch_target)}s)",
                )
                elapsed = await human_input.human_sleep(watch_target, jitter_ratio=0.1, stop_event=stop_ev)
                if stop_ev.is_set():
                    break
                db.inc_warmup_daily_counter(pid, serial, today, watch_sec=round(elapsed, 2), feed_views=1)
                cnt = db.get_warmup_daily_counter(pid, serial, today)

                # --- 互动行为 1：点赞 ---
                if (
                    int(cnt.get("like_count") or 0) < int(stage_cfg.get("max_likes", 0) or 0)
                    and random.random() < float(stage_cfg.get("like_rate", 0) or 0)
                ):
                    if random.random() < 0.6:
                        cx = int(round(size[0] * random.uniform(0.42, 0.58)))
                        cy = int(round(size[1] * random.uniform(0.38, 0.56)))
                        await human_input.human_double_tap(serial, cx, cy, size)
                        ok_like = True
                    else:
                        ok_like = await locate_and_tap(serial, actions.get("like"), size)
                    if ok_like:
                        db.inc_warmup_daily_counter(pid, serial, today, like_count=1)
                        db.add_warmup_log(pid, serial, day_index, "like", "ok", "视频点赞")
                        await human_input.human_sleep(0.8, stop_event=stop_ev)

                # --- 互动行为 2：收藏 ---
                if (
                    not stop_ev.is_set()
                    and int(cnt.get("favorite_count") or 0) < int(stage_cfg.get("max_favorites", 0) or 0)
                    and random.random() < float(stage_cfg.get("favorite_rate", 0) or 0)
                ):
                    if await locate_and_tap(serial, actions.get("favorite"), size):
                        db.inc_warmup_daily_counter(pid, serial, today, favorite_count=1)
                        db.add_warmup_log(pid, serial, day_index, "favorite", "ok", "收藏内容")
                        await human_input.human_sleep(0.8, stop_event=stop_ev)

                # --- 互动行为 3：看评论区 + 按需发布评论（模板 / LLM）---
                if (
                    not stop_ev.is_set()
                    and int(cnt.get("comment_read_count") or 0) < int(stage_cfg.get("max_comment_reads", 0) or 0)
                    and random.random() < float(stage_cfg.get("comment_read_rate", 0) or 0)
                ):
                    if await locate_and_tap(serial, actions.get("comment_open"), size):
                        db.inc_warmup_daily_counter(pid, serial, today, comment_read_count=1)
                        await human_input.human_sleep(random.uniform(2.5, 5.5), stop_event=stop_ev)
                        await human_input.human_swipe_feed(serial, size, direction="up", feed_area={"y1_min": 0.72, "y1_max": 0.84, "y2_min": 0.42, "y2_max": 0.56})
                        await human_input.human_sleep(random.uniform(1.5, 3.5), stop_event=stop_ev)

                        cnt_now = db.get_warmup_daily_counter(pid, serial, today)
                        if (
                            not stop_ev.is_set()
                            and bool(stage_cfg.get("comment_enabled", False))
                            and int(cnt_now.get("comment_count") or 0) < int(stage_cfg.get("max_comments", 0) or 0)
                            and random.random() < float(stage_cfg.get("comment_rate", 0) or 0)
                        ):
                            comment_txt, src = await generate_comment(plan, keyword=active_kw)
                            if comment_txt and await locate_and_tap(serial, actions.get("comment_input"), size):
                                await human_input.human_sleep(0.8, stop_event=stop_ev)
                                if await adb.input_text_unicode(serial, comment_txt):
                                    await human_input.human_sleep(0.7, stop_event=stop_ev)
                                    if await locate_and_tap(serial, actions.get("comment_send"), size):
                                        db.inc_warmup_daily_counter(pid, serial, today, comment_count=1)
                                        db.add_warmup_log(pid, serial, day_index, "comment_post", "ok", f"[{src}] {comment_txt}")
                                        await human_input.human_sleep(1.0, stop_event=stop_ev)

                        # 关闭评论抽屉回到视频流
                        if not await locate_and_tap(serial, actions.get("comment_close"), size):
                            await adb.input_keyevent(serial, 4)
                        await human_input.human_sleep(0.8, stop_event=stop_ev)

                # --- 互动行为 4：访问作者主页 + 关注 ---
                followed_in_profile = False
                if (
                    not stop_ev.is_set()
                    and int(cnt.get("profile_visit_count") or 0) < int(stage_cfg.get("max_profile_visits", 0) or 0)
                    and random.random() < float(stage_cfg.get("profile_visit_rate", 0) or 0)
                ):
                    if await locate_and_tap(serial, actions.get("author_profile"), size):
                        db.inc_warmup_daily_counter(pid, serial, today, profile_visit_count=1)
                        db.add_warmup_log(pid, serial, day_index, "profile_visit", "ok", "访问作者主页")
                        await human_input.human_sleep(random.uniform(3.5, 7.5), stop_event=stop_ev)
                        cnt_now = db.get_warmup_daily_counter(pid, serial, today)
                        if (
                            not stop_ev.is_set()
                            and int(cnt_now.get("follow_count") or 0) < int(stage_cfg.get("max_follows", 0) or 0)
                            and random.random() < float(stage_cfg.get("follow_rate", 0) or 0)
                        ):
                            if await locate_and_tap(serial, actions.get("follow"), size):
                                db.inc_warmup_daily_counter(pid, serial, today, follow_count=1)
                                db.add_warmup_log(pid, serial, day_index, "follow", "ok", "主页关注作者")
                                followed_in_profile = True
                                await human_input.human_sleep(0.8, stop_event=stop_ev)
                        if not await locate_and_tap(serial, actions.get("back_feed"), size):
                            await adb.input_keyevent(serial, 4)
                        await human_input.human_sleep(1.0, stop_event=stop_ev)

                if (
                    not stop_ev.is_set()
                    and not followed_in_profile
                    and int(cnt.get("follow_count") or 0) < int(stage_cfg.get("max_follows", 0) or 0)
                    and random.random() < float(stage_cfg.get("follow_rate", 0) or 0) * 0.5
                ):
                    if await locate_and_tap(serial, actions.get("follow"), size):
                        db.inc_warmup_daily_counter(pid, serial, today, follow_count=1)
                        db.add_warmup_log(pid, serial, day_index, "follow", "ok", "信息流关注作者")
                        await human_input.human_sleep(0.8, stop_event=stop_ev)

                # --- 周期性风控检测 & 弹窗清理（每 5 条）---
                if view_idx % 5 == 0 and not stop_ev.is_set():
                    risk = await check_risk(serial, profile)
                    if risk:
                        raise RiskTriggered(risk["reason"], risk["matches"])
                    await dismiss_popups(serial, profile, size)

                # --- 周期性电池/温度保护（每 10 条）---
                if view_idx % 10 == 0 and not stop_ev.is_set():
                    h = await adb.read_battery_health(serial)
                    if (h["level"] >= 0 and h["level"] < bat_min) or (h["temp_c"] >= 0 and h["temp_c"] > temp_max):
                        db.add_warmup_log(pid, serial, day_index, "health_pause", "warn", f"电量={h['level']}% 温度={h['temp_c']}°C 触发休眠")
                        break

                if stop_ev.is_set():
                    break

                # --- 拟人滑动：约 6% 概率回看上一条 ---
                direction = "down" if (view_idx > 2 and random.random() < 0.06) else "up"
                await human_input.human_swipe_feed(serial, size, direction=direction, feed_area=profile.get("feed_area"))

            # 会话正常结束，清理退出状态
            await self._stop_profile_app(serial, profile)
            cnt_end = db.get_warmup_daily_counter(pid, serial, today)
            if stop_ev.is_set():
                cur_st = db.get_warmup_device_state(pid, serial)
                if not cur_st or cur_st.get("status") == "running":
                    db.upsert_warmup_device_state(pid, serial, status="idle", current_action="已停止")
            elif self._quota_reached(cnt_end, stage_cfg):
                db.upsert_warmup_device_state(pid, serial, status="done_today", current_action="今日配额已完成")
                db.add_warmup_log(pid, serial, day_index, "session_done", "ok", f"今日养号完成 (浏览 {cnt_end.get('feed_views', 0)} 条)")
            else:
                gap = random.uniform(1800, 4800)
                db.upsert_warmup_device_state(
                    pid, serial,
                    status="sleeping",
                    next_session_at=time.time() + gap,
                    current_action=f"分段休眠，约 {int(gap // 60)} 分钟后续跑",
                )
                db.add_warmup_log(pid, serial, day_index, "session_sleep", "ok", f"阶段休眠 (累计 {int(cnt_end.get('watch_sec', 0))}s)")

        except RiskTriggered as r:
            await self._handle_risk(pid, serial, day_index, r.reason)
        except asyncio.CancelledError:
            db.upsert_warmup_device_state(pid, serial, status="idle", current_action="任务已取消")
            raise
        except Exception as e:
            err_msg = f"{type(e).__name__}: {e}"
            missing_app = "设备未安装应用" in str(e)
            db.upsert_warmup_device_state(
                pid, serial,
                status="paused_manual" if missing_app else "sleeping",
                next_session_at=0 if missing_app else time.time() + 300,
                last_error=err_msg,
                current_action=f"未安装 {profile['name']}，请切换对应平台方案" if missing_app else "运行异常，5 分钟后自动重试",
            )
            db.add_warmup_log(pid, serial, day_index, "error", "error", err_msg)
            bus.warn(f"[养号异常] {serial}: {err_msg}")
        finally:
            self._tasks.pop(key, None)
            self._stop_events.pop(key, None)

    async def get_status_snapshot(self) -> dict:
        """汇总全部养号方案、设备运行档案与今日计数指标，供控制台实时渲染。"""
        plans_raw = db.list_warmup_plans()
        today = time.strftime("%Y-%m-%d")
        try:
            devs = await adb.list_devices()
            online_map = {d["serial"]: d for d in devs if d.get("state") == "device"}
        except Exception:
            online_map = {}

        all_states = db.list_warmup_device_states()
        counters_today = {(c["plan_id"], c["serial"]): c for c in db.list_warmup_daily_counters(day=today)}
        risk_states = risk_control.get_all_risk_states()

        plans_out = []
        for p in plans_raw:
            pid = int(p["id"])
            p_states = [s for s in all_states if int(s["plan_id"]) == pid]
            plans_out.append({
                "id": pid,
                "name": p["name"],
                "platform": p["platform"],
                "enabled": bool(p["enabled"]),
                "in_window": self.in_active_window(p),
                "target": _parse_json(p.get("target_json"), {}),
                "active_windows": _parse_json(p.get("active_windows_json"), []),
                "stagger_min_sec": int(p.get("stagger_min_sec") or 15),
                "stagger_max_sec": int(p.get("stagger_max_sec") or 120),
                "keywords": _parse_json(p.get("keywords_json"), []),
                "comments": _parse_json(p.get("comments_json"), []),
                "stages": _parse_json(p.get("stages_json"), []),
                "llm_config": _parse_json(p.get("llm_config_json"), {}),
                "profile_override": _parse_json(p.get("profile_override_json"), {}),
                "battery_min": int(p.get("battery_min") or 15),
                "temp_max": float(p.get("temp_max") or 43.0),
                "running_count": sum(1 for s in p_states if self.is_running(pid, s["serial"])),
                "device_count": len(p_states),
                "updated_at": p.get("updated_at") or "",
            })

        plan_map = {p["id"]: p for p in plans_raw}
        devices_out = []
        running_total = 0
        risk_total = 0
        watch_sec_total = 0.0
        interactions_total = 0

        for st in all_states:
            pid = int(st["plan_id"])
            serial = st["serial"]
            plan_row = plan_map.get(pid)
            day_idx, stage_cfg = self.resolve_stage(plan_row or {}, st)
            cnt = counters_today.get((pid, serial)) or db.get_warmup_daily_counter(pid, serial, today)
            running = self.is_running(pid, serial)
            at_risk = st.get("status") == "paused_risk" or risk_control.is_at_risk(serial)
            if running:
                running_total += 1
            if at_risk:
                risk_total += 1
            watch_sec_total += float(cnt.get("watch_sec") or 0)
            interactions_total += (
                int(cnt.get("like_count") or 0)
                + int(cnt.get("favorite_count") or 0)
                + int(cnt.get("follow_count") or 0)
                + int(cnt.get("comment_count") or 0)
            )
            r_info = risk_states.get(serial) or {}
            devices_out.append({
                "plan_id": pid,
                "plan_name": (plan_row or {}).get("name", f"#{pid}"),
                "platform": (plan_row or {}).get("platform", "douyin"),
                "serial": serial,
                "os_kind": _device_os_kind(serial),
                "online": serial in online_map,
                "running": running,
                "day_index": day_idx,
                "stage": st.get("stage") or stage_cfg.get("key", "cold_start"),
                "stage_name": stage_cfg.get("name", ""),
                "status": "paused_risk" if at_risk else ("running" if running else st.get("status", "idle")),
                "current_action": st.get("current_action") or "",
                "next_session_at": st.get("next_session_at") or 0,
                "risk_count": int(st.get("risk_count") or 0),
                "last_error": st.get("last_error") or r_info.get("reason") or "",
                "last_risk_screenshot": st.get("last_risk_screenshot") or r_info.get("screenshot") or "",
                "counter": cnt,
                "quota": {
                    "watch_sec": int(stage_cfg.get("daily_watch_min", 20) or 20) * 60,
                    "feed_views": int(stage_cfg.get("max_views", 35) or 35),
                    "likes": int(stage_cfg.get("max_likes", 5) or 5),
                    "favorites": int(stage_cfg.get("max_favorites", 2) or 2),
                    "follows": int(stage_cfg.get("max_follows", 0) or 0),
                    "comments": int(stage_cfg.get("max_comments", 0) or 0),
                },
            })

        return {
            "kpi": {
                "running_devices": running_total,
                "watch_minutes": round(watch_sec_total / 60.0, 1),
                "interactions": interactions_total,
                "risk_pending": risk_total,
            },
            "plans": plans_out,
            "devices": devices_out,
        }


warmup_manager = WarmupManager()


def _preset_to_db_kwargs(preset: dict, overrides: Optional[dict] = None) -> dict:
    ov = overrides or {}
    name = str(ov.get("name") or preset["name"]).strip()
    target = ov.get("target") if isinstance(ov.get("target"), dict) else {"mode": "all", "serials": [], "group_id": 0}
    enabled = int(bool(ov.get("enabled", False)))
    return {
        "name": name,
        "platform": str(preset.get("platform") or "douyin"),
        "enabled": enabled,
        "target_json": json.dumps(target, ensure_ascii=False),
        "active_windows_json": json.dumps(preset.get("active_windows") or warmup_profiles.default_active_windows(), ensure_ascii=False),
        "stagger_min_sec": int(ov.get("stagger_min_sec", preset.get("stagger_min_sec", 15))),
        "stagger_max_sec": int(ov.get("stagger_max_sec", preset.get("stagger_max_sec", 120))),
        "keywords_json": json.dumps(ov.get("keywords") or preset.get("keywords") or [], ensure_ascii=False),
        "comments_json": json.dumps(ov.get("comments") or preset.get("comments") or [], ensure_ascii=False),
        "stages_json": json.dumps(ov.get("stages") or preset.get("stages") or warmup_profiles.default_stages(), ensure_ascii=False),
        "llm_config_json": json.dumps(ov.get("llm_config") or preset.get("llm_config") or warmup_profiles.default_llm_config(), ensure_ascii=False),
        "profile_override_json": json.dumps(ov.get("profile_override") or preset.get("profile_override") or {}, ensure_ascii=False),
        "battery_min": int(ov.get("battery_min", preset.get("battery_min", 15))),
        "temp_max": float(ov.get("temp_max", preset.get("temp_max", 43.0))),
    }


_LEGACY_PRESET_IDS = [
    "douyin_newbie_cold",
    "douyin_vertical_ecommerce",
    "douyin_daily_keepalive",
    "tiktok_us_cold",
    "tiktok_niche_growth",
    "custom_xhs_template",
]


def ensure_default_presets(force: bool = False) -> list[dict]:
    """初始化与增量补齐常用养号模板方案（默认不开启自动调度，避免未确认直接开跑）。"""
    presets = warmup_profiles.list_preset_templates()
    raw_ids = db.get_setting("warmup_seeded_preset_ids", "")
    seeded_ids: list[str] = []
    if raw_ids:
        with contextlib.suppress(Exception):
            parsed = json.loads(raw_ids)
            if isinstance(parsed, list):
                seeded_ids = [str(x) for x in parsed]

    if not force and not seeded_ids and db.get_setting("warmup_presets_seeded", "") == "1":
        # 兼容已初始化过前 6 个模板的旧库：仅补齐后续新增模板，不重建用户可能已删除的旧模板
        seeded_ids = list(_LEGACY_PRESET_IDS)

    seeded_set = set(seeded_ids)
    existing_names = {p["name"] for p in db.list_warmup_plans()}
    created: list[dict] = []

    for preset in presets:
        pid = preset["id"]
        if not force and pid in seeded_set:
            continue
        if not force and preset["name"] in existing_names:
            seeded_set.add(pid)
            continue
        created.append(db.create_warmup_plan(**_preset_to_db_kwargs(preset)))
        existing_names.add(preset["name"])
        seeded_set.add(pid)

    all_ids = [p["id"] for p in presets if p["id"] in seeded_set]
    db.set_setting("warmup_seeded_preset_ids", json.dumps(all_ids, ensure_ascii=False))
    db.set_setting("warmup_presets_seeded", "1")
    return created


def create_plan_from_preset(preset_id: str, overrides: Optional[dict] = None) -> dict:
    """根据预设模板 ID 创建一条可编辑运行的养号方案，重名自动附加后缀。"""
    preset = warmup_profiles.get_preset_template(preset_id)
    if not preset:
        raise ValueError(f"养号预设模板不存在: {preset_id}")
    kwargs = _preset_to_db_kwargs(preset, overrides=overrides)
    existing_names = {p["name"] for p in db.list_warmup_plans()}
    if not (overrides or {}).get("name") and kwargs["name"] in existing_names:
        base_name = kwargs["name"]
        idx = 2
        while f"{base_name} #{idx}" in existing_names:
            idx += 1
        kwargs["name"] = f"{base_name} #{idx}"
    return db.create_warmup_plan(**kwargs)
