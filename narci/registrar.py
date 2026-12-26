"""TikTok 自动化邮箱注册与 Human-in-the-loop 人机验证接管引擎.

严格遵循人机协同规则：
1. 自动化页面导航、生日设置、邮箱填写、IMAP 自动取码与回填、随机强密码及用户名设置。
2. 一旦检测到滑块、拼图、图形验证或风控拦截关键词，立即暂停自动化，
   绝不尝试识别、计算、拖动或绕过 CAPTCHA；保存截屏并通知用户通过投屏窗口手动完成。
3. 用户完成人工验证并触发继续后，先检查屏幕状态是否确已跳转，再恢复后续步骤；
   若仍停留在验证或验证已过期/失败，直接通知用户，不做无效重试循环。
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import random
import re
import secrets
import string
import time
from typing import Any, Optional

from . import adb, db, human_input, mail_client, risk_control, warmup, web_registrar
from .config import CAPTURES_DIR
from .events import bus
from .ios_bridge import ios_hub

log = logging.getLogger("narci.registrar")
os.makedirs(CAPTURES_DIR, exist_ok=True)

TIKTOK_ANDROID_PKG = "com.zhiliaoapp.musically"
TIKTOK_IOS_BUNDLE = "com.zhiliaoapp.musically"

CAPTCHA_KEYWORDS: tuple[str, ...] = (
    "安全验证",
    "拖动滑块",
    "向右拖动",
    "滑动拼图",
    "请完成验证",
    "验证以继续",
    "验证后继续",
    "验证您的身份",
    "选择两个相同",
    "选择两张",
    "点击相同",
    "图形验证",
    "人机验证",
    "滑块验证",
    "拼图验证",
    "verify to continue",
    "drag the slider",
    "complete the puzzle",
    "select two objects",
    "security verification",
    "slide to verify",
    "press & hold",
    "captcha",
    "suspicious activity",
)

EXPIRED_OR_BLOCKED_KEYWORDS: tuple[str, ...] = (
    "访问过于频繁",
    "操作过于频繁",
    "操作太频繁",
    "尝试次数过多",
    "验证已过期",
    "验证码已过期",
    "maximum number of attempts",
    "too many attempts",
    "verification expired",
    "code expired",
)

SAFE_POPUP_DISMISS: tuple[str, ...] = (
    "同意并继续",
    "Agree and continue",
    "同意条款",
    "Agree to terms",
    "接受并继续",
    "Accept and continue",
    "全部接受",
    "Accept all",
    "允许",
    "Allow",
    "仅在使用中允许",
    "While using the app",
    "始终允许",
    "暂不更新",
    "暂不",
    "暂不启用",
    "暂时不要",
    "以后再说",
    "Not now",
    "Not right now",
    "不允许",
    "Don't allow",
    "知道了",
    "Got it",
)


def generate_strong_password(length: int = 14) -> str:
    """生成符合 TikTok 要求的随机强密码（包含大小写字母、数字与特殊字符）."""
    target_len = max(12, min(20, int(length or 14)))
    upper = "ABCDEFGHJKLMNPQRSTUVWXYZ"
    lower = "abcdefghijkmnpqrstuvwxyz"
    digits = "23456789"
    special = "!@#$%&*"
    all_chars = upper + lower + digits + special

    chars = [
        secrets.choice(upper),
        secrets.choice(lower),
        secrets.choice(digits),
        secrets.choice(special),
    ]
    chars.extend(secrets.choice(all_chars) for _ in range(target_len - len(chars)))
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def generate_adult_dob(min_year: int = 1992, max_year: int = 2001) -> str:
    """生成成年人出生日期 YYYY-MM-DD."""
    year = random.randint(min_year, max_year)
    month = random.randint(1, 12)
    day = random.randint(1, 28)
    return f"{year:04d}-{month:02d}-{day:02d}"


def generate_username(prefix: str = "tk") -> str:
    """生成规范的 TikTok 用户名."""
    clean = re.sub(r"[^a-zA-Z0-9_]", "", (prefix or "tk").lower())[:8] or "tk"
    if not clean[0].isalpha():
        clean = "u" + clean
    suffix = "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(6))
    return f"{clean}_{suffix}"


def derive_plus_alias(email_addr: str, tag: str = "") -> str:
    """为单邮箱生成 +别名地址（如 user+reg01@domain.com），用于同一收件箱分流."""
    addr = (email_addr or "").strip()
    if "@" not in addr:
        return addr
    local, domain = addr.split("@", 1)
    base_local = local.split("+", 1)[0]
    alias = re.sub(r"[^a-zA-Z0-9._-]", "", tag) or "".join(
        secrets.choice(string.ascii_lowercase + string.digits) for _ in range(5)
    )
    return f"{base_local}+{alias}@{domain}"


_FIRST_NAMES = (
    "alex", "emma", "liam", "olivia", "noah", "ava", "ethan", "mia",
    "lucas", "chloe", "mason", "zoe", "logan", "lily", "jacob", "grace",
    "owen", "nora", "caleb", "ruby", "dylan", "hana", "leo", "claire",
)
_LAST_NAMES = (
    "clark", "miller", "walker", "wright", "turner", "baker", "adams", "nelson",
    "carter", "parker", "evans", "collins", "cooper", "reed", "bailey", "brooks",
)


def generate_alias_email(
    mail_cfg: dict[str, Any],
    *,
    alias_pattern_override: str = "",
    used_emails: Optional[set[str]] = None,
) -> str:
    """按通配符规则（如 *@tk168.toceansoft.com）或 +别名生成不重复的合法注册邮箱."""
    used = set(db.load_registered_emails())
    if used_emails:
        used.update(e.strip().lower() for e in used_emails if e)

    rule = (alias_pattern_override or mail_cfg.get("alias_pattern") or "").strip()
    base_email = str(mail_cfg.get("email") or "").strip()

    if rule:
        if "@" in rule:
            prefix_tpl, domain = rule.split("@", 1)
        else:
            prefix_tpl, domain = "*", rule
        domain = domain.strip().lstrip("@")
        clean_tpl = re.sub(r"[^a-zA-Z0-9._-]", "", prefix_tpl.replace("*", ""))
        for _ in range(80):
            rand_tag = "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(5))
            if clean_tpl:
                prefix = f"{clean_tpl}.{rand_tag}"
            else:
                fn = secrets.choice(_FIRST_NAMES)
                ln = secrets.choice(_LAST_NAMES)
                prefix = f"{fn}.{ln}.{rand_tag}"
            cand = f"{prefix}@{domain}"
            if cand.lower() not in used:
                return cand
        raise ValueError(f"无法从规则 {rule} 生成未使用的新邮箱地址")

    for _ in range(80):
        cand = derive_plus_alias(base_email)
        if cand.lower() not in used:
            return cand
    raise ValueError("无法为该邮箱生成未使用的新 +别名地址")


def _node_text(node: dict[str, Any]) -> str:
    return f"{node.get('text') or ''} {node.get('desc') or node.get('content_desc') or ''}".strip()


def match_keywords_in_nodes(
    nodes: list[dict[str, Any]],
    keywords: tuple[str, ...],
) -> Optional[dict[str, str]]:
    """检查控件树节点中是否命中任意关键词（纯只读检测，绝不触发点击）."""
    for n in nodes or []:
        combined = _node_text(n)
        if not combined:
            continue
        low = combined.lower()
        for kw in keywords:
            if kw.lower() in low:
                return {"keyword": kw, "text": combined[:100]}
    return None


def detect_screen_stage(nodes: list[dict[str, Any]]) -> dict[str, Any]:
    """根据当前控件树识别 TikTok 所处的注册阶段（含风控优先判断）."""
    if not nodes:
        return {"stage": "unknown", "reason": "empty_hierarchy"}

    captcha_hit = match_keywords_in_nodes(nodes, CAPTCHA_KEYWORDS)
    if captcha_hit:
        return {"stage": "captcha", **captcha_hit}

    expired_hit = match_keywords_in_nodes(nodes, EXPIRED_OR_BLOCKED_KEYWORDS)
    if expired_hit:
        return {"stage": "blocked_or_expired", **expired_hit}

    texts = [_node_text(n).lower() for n in nodes if _node_text(n)]
    blob = "\n".join(texts)

    # 1) 邮箱验证码输入页
    otp_cues = (
        "查看你的邮箱",
        "check your email",
        "重新发送验证码",
        "的验证码",
        "输入验证码",
        "位验证码",
        "6 位代码",
        "6位数验证码",
        "6位验证码",
        "enter 6-digit code",
        "enter code",
        "resend code",
        "重新发送",
        "已将验证码发送",
        "验证码已发送",
        "输入发送至",
        "code was sent",
    )
    if any(c in blob for c in otp_cues):
        return {"stage": "otp_entry"}

    # 2) 设置/选择密码页（「选择密码」「创建密码」「8-20 个字符」等）
    pwd_cues = (
        "选择密码",
        "创建密码",
        "设置密码",
        "输入密码",
        "密码必须包含",
        "choose password",
        "create password",
        "enter password",
        "set password",
        "8-20 个字符",
        "8 至 20 个字符",
        "8 to 20 characters",
        "8-20 characters",
        "特殊字符",
    )
    if any(c in blob for c in pwd_cues):
        return {"stage": "password_entry"}

    # 3) 选择/创建用户名 / 昵称 / 兴趣与权限引导页
    uname_cues = (
        "选择用户名",
        "选择你账号的用户名",
        "创建用户名",
        "设置用户名",
        "创建昵称",
        "choose username",
        "choose your username",
        "pick a username",
        "enter username",
        "create a username",
        "create username",
        "add your name",
        "what's your nickname",
    )
    if any(c in blob for c in uname_cues):
        return {"stage": "username_entry"}

    interest_cues = (
        "选择你的兴趣",
        "选择你感兴趣的内容",
        "选择兴趣",
        "告诉我们你的兴趣",
        "choose your interests",
        "pick your interests",
    )
    if any(c in blob for c in interest_cues):
        return {"stage": "interests_skip"}

    if any(c in blob for c in ("向上滑动", "上滑观看", "swipe up", "开始观看", "start watching")):
        return {"stage": "swipe_tutorial"}

    onboarding_cues = ("同步通讯录", "查找好友", "允许通讯录", "sync contacts", "find your friends")
    if any(c in blob for c in onboarding_cues):
        return {"stage": "onboarding_skip"}

    # 3b) 首次启动条款与隐私协议页（绝不误伤登录/注册弹窗底部的「继续即表示你同意我们的服务条款...隐私政策」免责声明）
    if (
        ("服务条款" in blob or "terms of service" in blob)
        and ("隐私政策" in blob or "privacy policy" in blob)
        and (
            "同意并继续" in blob
            or "agree and continue" in blob
            or "全部接受" in blob
            or "accept all" in blob
        )
        and "注册 tiktok" not in blob
        and "sign up for tiktok" not in blob
        and "登录 tiktok" not in blob
        and "log in to tiktok" not in blob
        and "还没有账号" not in blob
        and "don't have an account" not in blob
        and "使用 facebook" not in blob
        and "使用 google" not in blob
        and "选择用户名" not in blob
    ):
        return {"stage": "first_launch_terms"}

    # 3c) 自动退出已有账号弹窗/设置页（必须在 profile_menu 与 logged_in 前识别）
    if ("确定要退出登录吗" in blob or "are you sure you want to log out" in blob) and (
        "退出登录" in blob or "log out" in blob
    ):
        return {"stage": "logout_confirm"}

    if ("设置与隐私" in blob or "settings and privacy" in blob) and (
        "你的二维码" in blob or "余额" in blob or "your qr code" in blob or "balance" in blob
    ):
        return {"stage": "profile_menu"}

    if ("设置与隐私" in blob or "settings and privacy" in blob) and "主页菜单" not in blob:
        return {"stage": "settings_logout"}

    # 4) 欢迎回来 / 添加账号 / 登录底栏弹窗（「欢迎回来」+「还没有账号？注册」）
    login_sheet_cues = (
        "欢迎回来",
        "welcome back",
        "添加其它账号",
        "添加其他账号",
        "add another account",
        "还没有账号",
        "don't have an account",
    )
    if any(c in blob for c in login_sheet_cues) and ("注册 tiktok" not in blob and "sign up for tiktok" not in blob):
        return {"stage": "login_sheet"}

    # 4b) 「注册或登录」底栏弹窗（「创建账号」+「登录现有账号」，必须在 login_landing 前匹配！）
    if any(c in blob for c in ("注册或登录", "创建账号", "create account", "sign up or log in")):
        return {"stage": "create_account_sheet"}

    # 5) 注册/登录方式选择页（「注册 TikTok / 使用手机号码或电子邮箱 / 使用电子邮箱」）
    method_cues = (
        "使用手机号码或电子邮箱",
        "使用手机或电子邮件",
        "使用电子邮件",
        "使用电子邮箱",
        "use email",
        "使用手机或邮箱",
        "使用手机号或邮箱",
        "use phone or email",
        "注册 tiktok",
        "sign up for tiktok",
        "log in to tiktok",
    )
    if any(c in blob for c in method_cues):
        return {"stage": "method_chooser"}

    # 6) 生日选择页
    dob_cues = (
        "你的生日是哪天",
        "你的生日是什么时候",
        "你的生日",
        "出生日期",
        "when's your birthday",
        "what's your birthday",
    )
    if any(c in blob for c in dob_cues):
        return {"stage": "dob_picker"}

    # 7) 邮箱输入页（「输入电子邮件地址」或带「手机 / 电子邮件」切换 Tab）
    email_page_cues = (
        "输入电子邮件地址",
        "电子邮件地址",
        "输入电子邮箱",
        "电子邮箱地址",
        "输入手机号",
        "email address",
        "phone number",
        "发送验证码",
        "send code",
    )
    has_tab_pair = (
        ("电子邮件" in blob or "电子邮箱" in blob or "邮箱" in blob or "email" in blob)
        and ("手机" in blob or "phone" in blob)
    )
    if any(c in blob for c in email_page_cues) or has_tab_pair:
        return {"stage": "email_entry"}

    # 7) 个人主页未登录态（「登录现有账号」/ 红色「登录」按钮）
    if ("登录现有账号" in blob) or ("log in or sign up" in blob):
        return {"stage": "login_landing"}

    # 8) 已登录主页态特征
    logged_cues = (
        "编辑资料",
        "edit profile",
        "完善主页",
        "添加个人简介",
        "分享主页",
        "share profile",
        "粉丝",
        "followers",
        "获赞",
        "likes",
        "主页菜单",
    )
    if (
        any(c in blob for c in logged_cues)
        and "登录现有账号" not in blob
        and "log in or sign up" not in blob
        and "还没有账号" not in blob
        and "注册或登录" not in blob
        and "欢迎回来" not in blob
    ):
        return {"stage": "logged_in"}

    # 9) 底部导航存在（可先点右下角「主页 / Profile」）
    if any(c in blob for c in ("主页", "profile", "首页", "home", "收件箱", "inbox")):
        return {"stage": "main_shell"}

    return {"stage": "unknown"}


async def _dump_nodes(serial: str) -> list[dict[str, Any]]:
    try:
        return await adb.dump_hierarchy(serial, timeout=12)
    except Exception:
        return []


async def _detect_feed_via_dumpsys(serial: str) -> Optional[str]:
    """视频流或动态引导页动画会导致 uiautomator 报 could not get idle state，此时通过 dumpsys 判定主信息流/上滑引导."""
    if ios_hub.is_ios(serial):
        return None
    with contextlib.suppress(Exception):
        res = await adb.shell(serial, "dumpsys activity top", timeout=8)
        if not isinstance(res, tuple) or len(res) < 2:
            return None
        rc, top_out = res
        if rc != 0 or not top_out:
            return None
        idx = top_out.rfind(f"ACTIVITY {TIKTOK_ANDROID_PKG}")
        if idx < 0:
            return None
        block = top_out[idx:]
        if "SwipeUpGuideStrengthenLayout" in block and "V.E" in block:
            return "swipe_tutorial"
        if any(tok in block for tok in ("VideoViewCellRootView", "FragmentTabHost", "app:id/n25", "app:id/n19")):
            return "main_shell"
    return None


async def _capture_screen(serial: str, task_id: int, tag: str) -> str:
    try:
        raw = await adb.screenshot_bytes(serial, timeout=15)
        if raw:
            fname = f"reg_{task_id}_{tag}_{int(time.time())}.png"
            path = os.path.join(CAPTURES_DIR, fname)
            with open(path, "wb") as f:
                f.write(raw)
            return f"/captures/{fname}"
    except Exception as exc:
        log.debug("截屏保存失败 %s: %s", serial, exc)
    return ""


def _parse_selector(sel: Any) -> dict[str, Any]:
    if isinstance(sel, dict):
        return sel
    raw = str(sel or "").strip()
    if "~=" in raw:
        kind, val = raw.split("~=", 1)
        return {"kind": kind.strip(), "value": val.strip(), "contains": True}
    if "=" in raw:
        kind, val = raw.split("=", 1)
        return {"kind": kind.strip(), "value": val.strip(), "contains": False}
    return {"kind": "text", "value": raw, "contains": False}


async def _tap_first_matching(
    serial: str,
    nodes: list[dict[str, Any]],
    selectors: list[Any],
    size: tuple[int, int],
) -> bool:
    if not nodes:
        return False
    parsed = [_parse_selector(s) for s in selectors]
    return await warmup.locate_and_tap(
        serial,
        {"selectors": parsed},
        size,
        nodes_cache=nodes,
    )


async def _tap_or_fallback(
    serial: str,
    nodes: list[dict[str, Any]],
    selectors: list[str],
    size: tuple[int, int],
    *,
    android_pct: Optional[tuple[float, float]] = None,
    ios_pct: Optional[tuple[float, float]] = None,
) -> bool:
    if await _tap_first_matching(serial, nodes, selectors, size):
        return True
    pct = ios_pct if ios_hub.is_ios(serial) else android_pct
    if pct:
        await human_input.human_tap_pct(serial, float(pct[0]), float(pct[1]), size)
        return True
    return False


async def _type_into_input(
    serial: str,
    nodes: list[dict[str, Any]],
    selectors: list[Any],
    text: str,
    size: tuple[int, int],
    *,
    fallback_pct: tuple[float, float] = (0.45, 0.36),
    stop_event: Optional[asyncio.Event] = None,
    clear_existing: bool = True,
) -> bool:
    tapped = await _tap_or_fallback(
        serial,
        nodes,
        selectors,
        size,
        android_pct=fallback_pct,
        ios_pct=fallback_pct,
    )
    if not tapped:
        return False
    await human_input.human_sleep(0.4, stop_event=stop_event)
    if clear_existing and not ios_hub.is_ios(serial):
        placeholders = {"", "用户名", "密码", "电子邮件地址", "手机号码", "username", "password", "email", "email address", "phone number"}
        has_clear_btn = any(
            (n.get("desc") or n.get("content_desc") or "") in ("清除文字", "Clear", "Clear text")
            for n in (nodes or [])
        )
        has_prefilled = any(
            "edittext" in str(n.get("class") or "").lower()
            and str(n.get("text") or "").strip().lower() not in placeholders
            for n in (nodes or [])
        )
        if has_clear_btn or has_prefilled:
            live_nodes = await _dump_nodes(serial)
            if await _tap_first_matching(serial, live_nodes, ["desc=清除文字", "desc~=Clear"], size):
                await human_input.human_sleep(0.3, stop_event=stop_event)
                await _tap_or_fallback(
                    serial,
                    live_nodes,
                    selectors,
                    size,
                    android_pct=fallback_pct,
                    ios_pct=fallback_pct,
                )
                await human_input.human_sleep(0.25, stop_event=stop_event)
    await adb.input_text_unicode(serial, text)
    await human_input.human_sleep(0.4, stop_event=stop_event)
    return True


async def _dismiss_safe_popups(serial: str, nodes: list[dict[str, Any]], size: tuple[int, int]) -> Optional[str]:
    for kw in SAFE_POPUP_DISMISS:
        for n in nodes or []:
            if not n.get("center"):
                continue
            txt = str(n.get("text") or "").strip()
            desc = str(n.get("desc") or n.get("content_desc") or "").strip()
            if txt == kw or desc == kw:
                cx, cy = n["center"]
                rect = adb._bounds_rect(n.get("bounds", ""))
                await human_input.human_tap(serial, cx, cy, size, bounds=rect)
                return kw
    return None


class RegManager:
    """TikTok 账号自动注册任务调度与 Human-in-the-loop 状态机."""

    def __init__(self) -> None:
        self._tasks: dict[int, asyncio.Task] = {}
        self._stop_events: dict[int, asyncio.Event] = {}
        self._mail_baselines: dict[int, set[str]] = {}
        self._web_sessions: dict[int, web_registrar.CDPSession] = {}
        self._lock = asyncio.Lock()

    def is_task_running(self, task_id: int) -> bool:
        t = self._tasks.get(int(task_id))
        return t is not None and not t.done()

    def active_serials(self) -> set[str]:
        active: set[str] = set()
        for tid, task in list(self._tasks.items()):
            if task and not task.done():
                row = db.get_reg_task(tid)
                if row:
                    active.add(row["serial"])
        return active

    def is_device_busy(self, serial: str) -> bool:
        return serial in self.active_serials()

    async def stop_task(self, task_id: int, status: str = "stopped", detail: str = "任务已手动停止") -> Optional[dict]:
        tid = int(task_id)
        ev = self._stop_events.get(tid)
        if ev is not None:
            ev.set()
        t = self._tasks.get(tid)
        if t and not t.done():
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(t, timeout=3.0)
        cdp = self._web_sessions.pop(tid, None)
        if cdp is not None:
            with contextlib.suppress(Exception):
                await cdp.close()
        row = db.get_reg_task(tid)
        if row and row.get("status") not in ("success", "failed"):
            return db.update_reg_task(tid, status=status, detail=detail, finished_at=time.time())
        return row

    async def stop_all(self) -> None:
        for tid in list(set(self._tasks.keys()) | set(self._web_sessions.keys())):
            await self.stop_task(tid, status="stopped", detail="服务关闭，任务终止")

    async def focus_web_task(self, task_id: int) -> dict[str, Any]:
        """前置并刷新正在等待人工处理/验证的 PC 浏览器窗口."""
        tid = int(task_id)
        row = db.get_reg_task(tid)
        if not row:
            raise ValueError(f"注册任务不存在: id={tid}")
        cdp = self._web_sessions.get(tid)
        if cdp is None:
            raise ValueError("该任务的浏览器会话已关闭或不是 PC 浏览器任务")
        await cdp.bring_to_front()
        shot = await cdp.capture_screenshot(tid, "focus")
        if shot:
            row = db.update_reg_task(tid, screenshot_path=shot) or row
        return {"ok": True, "task": row}

    async def start_registration(
        self,
        serials: list[str],
        *,
        platform: str = "tiktok",
        mail_config_id: Optional[int] = None,
        mode: str = "single",
        target: str = "mobile",
        web_count: int = 1,
        alias_pattern: str = "",
        custom_password: str = "",
        custom_username: str = "",
        birthday: str = "",
        headless: bool = False,
    ) -> dict[str, Any]:
        """为选定设备或 PC 浏览器批量启动 TikTok 邮箱自动注册任务."""
        clean_target = (target or "mobile").strip().lower()
        if clean_target not in ("mobile", "web"):
            clean_target = "mobile"

        if clean_target == "web":
            cnt = max(1, min(5, int(web_count or 1)))
            stamp = int(time.time()) % 100000
            target_list = [f"web:tiktok.com#{stamp}_{i + 1}" for i in range(cnt)]
            online = set(target_list)
        else:
            if not serials:
                return {"started": [], "skipped": [], "reason": "未选择目标设备"}
            target_list = list(serials)
            online = {d["serial"] for d in await adb.list_devices() if d.get("state") == "device"}

        busy = self.active_serials()
        started: list[dict] = []
        skipped: list[dict] = []

        clean_mode = (mode or "single").strip().lower()
        if clean_mode not in ("single", "pool", "plus_alias"):
            clean_mode = "single"

        used_mail_ids: set[int] = set()
        used_emails_batch: set[str] = set(db.load_registered_emails())
        alias_override = (alias_pattern or "").strip()

        for serial in target_list:
            if serial not in online:
                skipped.append({"serial": serial, "reason": "offline"})
                continue
            if serial in busy:
                skipped.append({"serial": serial, "reason": "already_registering"})
                continue

            # 解析本次任务使用的邮箱配置
            mail_cfg: Optional[dict] = None
            if clean_mode == "pool" and mail_config_id is None:
                candidates = [
                    m for m in db.list_mail_configs(status="available")
                    if int(m["id"]) not in used_mail_ids
                ]
                if candidates:
                    candidates.sort(key=lambda m: (int(m.get("used_count") or 0), int(m["id"])))
                    mail_cfg = candidates[0]
                    used_mail_ids.add(int(mail_cfg["id"]))
            else:
                mail_cfg = db.pick_mail_config(mail_config_id)

            if not mail_cfg:
                skipped.append({"serial": serial, "reason": "no_available_mailbox"})
                continue

            effective_rule = alias_override or str(mail_cfg.get("alias_pattern") or "").strip()
            if clean_mode == "plus_alias" or effective_rule:
                reg_email = generate_alias_email(
                    mail_cfg,
                    alias_pattern_override=effective_rule,
                    used_emails=used_emails_batch,
                )
            else:
                reg_email = str(mail_cfg["email"]).strip()
                if reg_email.lower() in used_emails_batch:
                    skipped.append({"serial": serial, "reason": "email_already_registered"})
                    continue

            used_emails_batch.add(reg_email.lower())
            pwd = (custom_password or "").strip() or generate_strong_password()
            dob = (birthday or "").strip() or generate_adult_dob()
            uname = (custom_username or "").strip() or generate_username(reg_email.split("@", 1)[0])

            task_row = db.create_reg_task(
                serial=serial,
                email=reg_email,
                platform=platform,
                mail_config_id=int(mail_cfg["id"]),
                password=pwd,
                username=uname,
                birthday=dob,
                mode=clean_mode,
                status="running",
                step="init",
                detail="初始化注册任务与收件箱快照",
            )
            self._spawn_worker(int(task_row["id"]), resume_mode=False, headless=headless)
            started.append(task_row)
            busy.add(serial)

        return {"started": started, "skipped": skipped}

    def _spawn_worker(self, task_id: int, resume_mode: bool = False, headless: bool = False) -> None:
        ev = asyncio.Event()
        self._stop_events[task_id] = ev
        row = db.get_reg_task(int(task_id))
        if row and str(row.get("serial") or "").startswith("web:"):
            t = asyncio.create_task(
                self._run_web_worker(task_id, ev, resume_mode=resume_mode, headless=headless)
            )
        else:
            t = asyncio.create_task(self._run_worker(task_id, ev, resume_mode=resume_mode))
        self._tasks[task_id] = t

    async def resume_after_captcha(self, task_id: int) -> dict[str, Any]:
        """人工完成 CAPTCHA/滑块验证后校验页面状态并继续剩余自动化流程."""
        tid = int(task_id)
        row = db.get_reg_task(tid)
        if not row:
            raise ValueError(f"注册任务不存在: id={tid}")
        if self.is_task_running(tid):
            raise ValueError("该注册任务已在运行中")
        if row.get("status") not in ("paused_captcha", "paused_manual"):
            raise ValueError(f"当前状态 ({row.get('status')}) 不需要人工接管恢复")

        serial = row["serial"]
        if str(serial).startswith("web:"):
            cdp = self._web_sessions.get(tid)
            if cdp is None:
                raise ValueError("该 PC 浏览器会话已关闭，无法原窗口恢复，请重新发起注册")
            snap = await web_registrar.inspect_web_snapshot(cdp)
            stage_info = web_registrar.classify_web_snapshot(snap)
            stage = stage_info.get("stage", "unknown")

            if stage == "captcha":
                await cdp.bring_to_front()
                shot = await cdp.capture_screenshot(tid, "still_captcha")
                updated = db.update_reg_task(
                    tid,
                    status="paused_captcha",
                    step="captcha",
                    detail=f"网页仍停留在人机验证（{stage_info.get('keyword', '验证')}），请先在 Chrome 窗口完成验证再点击继续",
                    screenshot_path=shot or row.get("screenshot_path", ""),
                )
                bus.warn(f"[自动注册#{tid}] {serial} 网页仍处于人机验证，未继续执行")
                return {"ok": False, "reason": "still_captcha", "task": updated}

            if stage == "blocked_or_expired":
                shot = await cdp.capture_screenshot(tid, "expired")
                updated = db.update_reg_task(
                    tid,
                    status="paused_manual",
                    step="expired",
                    detail=f"验证已过期或受限（{stage_info.get('keyword', '')}），请手动处理后再试",
                    screenshot_path=shot or row.get("screenshot_path", ""),
                )
                return {"ok": False, "reason": "expired_or_blocked", "task": updated}

            updated = db.update_reg_task(
                tid,
                status="running",
                step=f"resume_{stage}",
                detail=f"确认网页验证已通过（当前阶段: {stage}），继续自动执行",
            )
            self._spawn_worker(tid, resume_mode=True)
            return {"ok": True, "stage": stage, "task": updated}

        nodes = await _dump_nodes(serial)
        stage_info = detect_screen_stage(nodes)
        stage = stage_info.get("stage", "unknown")

        if stage == "captcha":
            shot = await _capture_screen(serial, tid, "still_captcha")
            updated = db.update_reg_task(
                tid,
                status="paused_captcha",
                step="captcha",
                detail=f"页面仍停留在人机验证（{stage_info.get('keyword', '验证')}），请先在投屏中完成验证并确认页面已跳转后再点继续",
                screenshot_path=shot or row.get("screenshot_path", ""),
            )
            bus.warn(f"[自动注册#{tid}] {serial} 仍处于人机验证界面，未继续执行")
            return {"ok": False, "reason": "still_captcha", "task": updated}

        if stage == "blocked_or_expired":
            shot = await _capture_screen(serial, tid, "expired")
            updated = db.update_reg_task(
                tid,
                status="paused_manual",
                step="expired",
                detail=f"验证已过期或受限（{stage_info.get('keyword', '')}），请手动处理后重试，避免自动重复触发",
                screenshot_path=shot or row.get("screenshot_path", ""),
            )
            bus.warn(f"[自动注册#{tid}] {serial} 验证失败或过期: {stage_info.get('keyword', '')}")
            return {"ok": False, "reason": "expired_or_blocked", "task": updated}

        updated = db.update_reg_task(
            tid,
            status="running",
            step=f"resume_{stage}",
            detail=f"确认人机验证已通过（当前阶段: {stage}），继续剩余自动流程",
        )
        bus.info(f"[自动注册#{tid}] {serial} 人工验证已通过，恢复执行 (stage={stage})")
        self._spawn_worker(tid, resume_mode=True)
        return {"ok": True, "stage": stage, "task": updated}

    async def _pause_for_captcha(
        self,
        task_id: int,
        serial: str,
        keyword: str,
    ) -> None:
        shot = await _capture_screen(serial, task_id, "captcha")
        detail = f"检测到人机验证（{keyword}），已严格暂停自动点击。请打开投屏手动过验证，完成后点击「已过验证，继续」"
        db.update_reg_task(
            task_id,
            status="paused_captcha",
            step="captcha",
            detail=detail,
            screenshot_path=shot,
        )
        bus.warn(f"[自动注册#{task_id}] {serial} 触发人机验证暂停: {keyword}")
        with contextlib.suppress(Exception):
            await risk_control.notify_risk_webhook(serial, f"注册人机验证暂停: {keyword}", shot)

    async def _pause_for_manual(
        self,
        task_id: int,
        serial: str,
        reason: str,
        step: str = "manual",
    ) -> None:
        shot = await _capture_screen(serial, task_id, step)
        db.update_reg_task(
            task_id,
            status="paused_manual",
            step=step,
            detail=reason,
            screenshot_path=shot,
        )
        bus.warn(f"[自动注册#{task_id}] {serial} 转人工处理: {reason}")

    async def _complete_registration(
        self,
        row: dict[str, Any],
        *,
        web_cdp: Optional[web_registrar.CDPSession] = None,
    ) -> dict[str, Any]:
        tid = int(row["id"])
        serial = row["serial"]
        email_addr = row["email"]
        uname = row.get("username") or email_addr.split("@", 1)[0]
        if web_cdp is not None:
            shot = await web_cdp.capture_screenshot(tid, "done")
        else:
            shot = await _capture_screen(serial, tid, "done")

        reg_file = db.append_registered_email(
            email_addr,
            platform=str(row.get("platform") or "tiktok"),
            username=uname,
            target=serial,
        )

        account = db.create_account(
            platform="TikTok",
            name=uname,
            username=email_addr,
            api_token="",
            api_base="",
        )
        db.bind_account(int(account["id"]), serial)

        mail_id = row.get("mail_config_id")
        if mail_id is not None:
            mc = db.get_mail_config(int(mail_id))
            if mc:
                fields: dict[str, Any] = {"used_count": int(mc.get("used_count") or 0) + 1}
                if row.get("mode") == "pool":
                    fields["status"] = "used"
                db.update_mail_config(int(mail_id), **fields)

        if web_cdp is not None:
            self._web_sessions.pop(tid, None)
            with contextlib.suppress(Exception):
                await web_cdp.close()

        done_row = db.update_reg_task(
            tid,
            status="success",
            step="completed",
            detail=f"注册成功并已入库（账号 #{account['id']}，邮箱已存档至 {reg_file.name}）",
            account_id=int(account["id"]),
            screenshot_path=shot or row.get("screenshot_path", ""),
            finished_at=time.time(),
        )
        bus.info(f"[自动注册#{tid}] {serial} 注册完成: {email_addr} (account_id={account['id']})")
        return done_row

    async def _step_dob(
        self,
        serial: str,
        nodes: list[dict[str, Any]],
        size: tuple[int, int],
        *,
        stop_event: Optional[asyncio.Event] = None,
    ) -> bool:
        """滑动调整成年出生年份并点击继续（避免误滑进入未成年区间）."""
        def _find_wheel(ns: list[dict[str, Any]], selectors: list[str]) -> Optional[dict[str, Any]]:
            parsed = [_parse_selector(s) for s in selectors]
            for sel in parsed:
                for n in ns or []:
                    if warmup._match_node(n, sel) and adb._bounds_rect(n.get("bounds", "")):
                        return n
            return None

        def _read_year(ns: list[dict[str, Any]]) -> Optional[int]:
            for n in ns or []:
                nid = str(n.get("id") or "")
                cls = str(n.get("class") or "").lower()
                if nid == f"{TIKTOK_ANDROID_PKG}:id/k5o" or "edittext" in cls:
                    m = re.search(r"(?:^|\D)(19\d\d|20\d\d)(?=\D|$)", str(n.get("text") or ""))
                    if m:
                        return int(m.group(1))
            return None

        year_node = _find_wheel(
            nodes,
            [
                f"id={TIKTOK_ANDROID_PKG}:id/year_picker",
                "desc=年份选择器",
                "desc~=年份",
                "desc~=Year",
            ],
        )
        if year_node:
            rect = adb._bounds_rect(year_node.get("bounds", ""))
            assert rect is not None
            x1, y1_box, x2, y2_box = rect
            cx = (x1 + x2) // 2
            pad = max(24, int((y2_box - y1_box) * 0.12))
            top_y = y1_box + pad
            bot_y = max(top_y + 40, y2_box - pad)
        else:
            cx = int(size[0] * 0.26)
            top_y = int(size[1] * 0.64)
            bot_y = int(size[1] * 0.79)

        # 实机验证（TikTok Android SeekBar）：
        # 1) 向下滑（top_y -> bot_y）使年份减小，过快（240ms）可能惯性冲到 1900；接近目标时用慢拖（500ms）防过冲。
        # 2) 支持双向闭环修正：若已在 1988-2002 区间内则直接点继续（若正在转圈提交则先等待），若低于 1988（如冲到 1900）自动向上回调。
        cur_year = _read_year(nodes)
        abr_btn = next((n for n in (nodes or []) if str(n.get("id") or "") == f"{TIKTOK_ANDROID_PKG}:id/abr"), None)
        if abr_btn and not str(abr_btn.get("text") or "").strip() and cur_year is not None and 1988 <= cur_year <= 2002:
            await human_input.human_sleep(1.8, stop_event=stop_event)
            return True

        down_decreases = True
        nodes_after: list[dict[str, Any]] = []
        max_swipes = 24
        untracked_swipes = 0

        if cur_year is None or not (1988 <= cur_year <= 2002):
            for _ in range(max_swipes):
                if stop_event is not None and stop_event.is_set():
                    return False
                if cur_year is not None and cur_year < 1988:
                    swipe_down = not down_decreases
                else:
                    swipe_down = down_decreases
                dur_ms = 320 if (cur_year is None or abs(cur_year - 1995) > 25) else 500
                sy1, sy2 = (top_y, bot_y) if swipe_down else (bot_y, top_y)
                await adb.input_swipe(serial, cx, sy1, cx, sy2, duration_ms=dur_ms)
                await human_input.human_sleep(0.35, stop_event=stop_event)

                nodes_after = await _dump_nodes(serial)
                if match_keywords_in_nodes(nodes_after, CAPTCHA_KEYWORDS):
                    return False

                next_year = _read_year(nodes_after)
                if next_year is not None:
                    if cur_year is not None and next_year != cur_year:
                        down_decreases = (next_year < cur_year) if swipe_down else (next_year > cur_year)
                    cur_year = next_year
                    if 1988 <= cur_year <= 2002:
                        break
                else:
                    untracked_swipes += 1
                    if untracked_swipes >= 4:
                        break

            month_node = _find_wheel(
                nodes_after or nodes,
                [f"id={TIKTOK_ANDROID_PKG}:id/nox", "desc=月份选择器", "desc~=月份"],
            )
            if month_node:
                m_rect = adb._bounds_rect(month_node.get("bounds", ""))
                if m_rect:
                    mx = (m_rect[0] + m_rect[2]) // 2
                    mpad = max(20, int((m_rect[3] - m_rect[1]) * 0.15))
                    await adb.input_swipe(serial, mx, m_rect[1] + mpad, mx, max(m_rect[1] + mpad + 30, m_rect[3] - mpad), duration_ms=420)
                    await human_input.human_sleep(0.25, stop_event=stop_event)

        return await _tap_or_fallback(
            serial,
            nodes_after or nodes,
            [
                f"id={TIKTOK_ANDROID_PKG}:id/abr",
                f"id={TIKTOK_ANDROID_PKG}:id/i2o",
                f"id={TIKTOK_ANDROID_PKG}:id/eug",
                f"id={TIKTOK_ANDROID_PKG}:id/ms0",
                "text=继续",
                "text=Continue",
                "text=下一步",
                "text=Next",
            ],
            size,
            android_pct=(0.50, 0.87),
            ios_pct=(0.50, 0.56),
        )

    async def _run_worker(
        self,
        task_id: int,
        stop_ev: asyncio.Event,
        *,
        resume_mode: bool = False,
    ) -> None:
        try:
            row = db.get_reg_task(task_id)
            if not row:
                return
            serial = row["serial"]
            mail_cfg = db.get_mail_config(int(row["mail_config_id"])) if row.get("mail_config_id") else None
            if not mail_cfg:
                db.update_reg_task(task_id, status="failed", step="init", detail="关联邮箱配置已删除", finished_at=time.time())
                return

            if task_id not in self._mail_baselines:
                try:
                    self._mail_baselines[task_id] = await mail_client.async_snapshot_uids(mail_cfg)
                except Exception as exc:
                    db.update_reg_task(
                        task_id,
                        status="failed",
                        step="mail_check",
                        detail=f"邮箱 IMAP 快照失败: {exc}",
                        finished_at=time.time(),
                    )
                    return

            await adb.ensure_awake(serial)
            size = await adb.get_screen_size(serial)

            if not resume_mode:
                db.update_reg_task(task_id, step="launch_app", detail="正在启动 TikTok 客户端")
                pkg = TIKTOK_IOS_BUNDLE if ios_hub.is_ios(serial) else TIKTOK_ANDROID_PKG
                await adb.launch_app(serial, pkg)
                await human_input.human_sleep(2.5, stop_event=stop_ev)

            otp_done = bool(row.get("otp_code"))
            email_submitted = False
            pwd_attempts = 0
            uname_submitted = False
            uname_attempts = 0
            logout_scrolls = 0
            unknown_streak = 0
            progressed_before = str(row.get("step") or "") in (
                "otp_entry", "fill_otp", "password_entry", "username_entry", "interests_skip", "onboarding_skip"
            )

            for _step_idx in range(52):
                if stop_ev.is_set():
                    return

                nodes = await _dump_nodes(serial)
                stage_info = detect_screen_stage(nodes)
                stage = stage_info.get("stage", "unknown")
                if stage == "unknown" and not nodes:
                    fallback_stage = await _detect_feed_via_dumpsys(serial)
                    if fallback_stage:
                        stage = fallback_stage
                        stage_info = {"stage": fallback_stage, "via": "dumpsys"}
                reg_progressed = progressed_before or email_submitted or otp_done or (pwd_attempts > 0) or (uname_attempts > 0)

                # 任何时刻命中 CAPTCHA / 安全验证：严格立即暂停，禁止任何点击
                if stage == "captcha":
                    await self._pause_for_captcha(task_id, serial, str(stage_info.get("keyword") or "安全验证"))
                    return

                if stage == "blocked_or_expired":
                    await self._pause_for_manual(
                        task_id,
                        serial,
                        f"页面提示验证过期或频率受限（{stage_info.get('keyword', '')}），请手动处理",
                        step="blocked",
                    )
                    return

                # 尝试关闭无害系统权限/协议弹窗
                if await _dismiss_safe_popups(serial, nodes, size):
                    await human_input.human_sleep(1.2, stop_event=stop_ev)
                    continue

                if stage == "first_launch_terms":
                    unknown_streak = 0
                    db.update_reg_task(task_id, step="first_launch", detail="首次启动：自动同意条款并继续")
                    await _tap_or_fallback(
                        serial,
                        nodes,
                        ["text=同意并继续", "text=Agree and continue", "text=继续", "text=Continue"],
                        size,
                        android_pct=(0.50, 0.85),
                        ios_pct=(0.50, 0.85),
                    )
                    await human_input.human_sleep(1.6, stop_event=stop_ev)
                    continue

                if stage == "swipe_tutorial":
                    unknown_streak = 0
                    db.update_reg_task(task_id, step="first_launch_swipe", detail="首次启动：自动完成引导滑动")
                    tapped_skip = await _tap_first_matching(
                        serial,
                        nodes,
                        ["text=开始观看", "text=Start watching", "text=跳过", "text=Skip"],
                        size,
                    )
                    if not tapped_skip:
                        await adb.input_swipe(serial, int(size[0] * 0.5), int(size[1] * 0.72), int(size[0] * 0.5), int(size[1] * 0.28), duration_ms=280)
                    await human_input.human_sleep(1.5, stop_event=stop_ev)
                    continue

                if stage == "profile_menu":
                    unknown_streak = 0
                    db.update_reg_task(task_id, step="profile_menu", detail="自动打开「设置与隐私」以退出旧账号")
                    await _tap_or_fallback(
                        serial,
                        nodes,
                        ["text=设置与隐私", "desc=设置与隐私", "text=Settings and privacy", "desc=Settings and privacy"],
                        size,
                        android_pct=(0.55, 0.52),
                        ios_pct=(0.55, 0.52),
                    )
                    await human_input.human_sleep(1.5, stop_event=stop_ev)
                    continue

                if stage == "settings_logout":
                    unknown_streak = 0
                    db.update_reg_task(task_id, step="settings_logout", detail="查找并点击「退出登录」")
                    hit_logout = await _tap_first_matching(
                        serial,
                        nodes,
                        ["text=退出登录", "desc=退出登录", "text=Log out", "desc=Log out"],
                        size,
                    )
                    if not hit_logout and logout_scrolls < 8:
                        logout_scrolls += 1
                        await adb.input_swipe(serial, int(size[0] * 0.5), int(size[1] * 0.78), int(size[0] * 0.5), int(size[1] * 0.24), duration_ms=280)
                    elif not hit_logout:
                        await self._pause_for_manual(
                            task_id,
                            serial,
                            "已到达「设置与隐私」底部但未找到「退出登录」按钮，请查看投屏协助退出后点击继续",
                            step="logout_not_found",
                        )
                        return
                    await human_input.human_sleep(1.2, stop_event=stop_ev)
                    continue

                if stage == "logout_confirm":
                    unknown_streak = 0
                    db.update_reg_task(task_id, step="logout_confirm", detail="确认退出当前已登录账号")
                    await _tap_or_fallback(
                        serial,
                        nodes,
                        ["text=退出登录", "desc=退出登录", "text=Log out", "desc=Log out"],
                        size,
                        android_pct=(0.50, 0.89),
                        ios_pct=(0.50, 0.89),
                    )
                    logout_scrolls = 0
                    await human_input.human_sleep(2.5, stop_event=stop_ev)
                    continue

                if stage == "logged_in":
                    if not reg_progressed:
                        unknown_streak = 0
                        db.update_reg_task(task_id, step="logout_existing", detail="检测到当前已登录其他账号，正在自动退出后再开始注册")
                        await _tap_or_fallback(
                            serial,
                            nodes,
                            [
                                "desc=主页菜单",
                                "desc=菜单",
                                "desc=Menu",
                                "desc=Profile menu",
                                f"id={TIKTOK_ANDROID_PKG}:id/txc",
                            ],
                            size,
                            android_pct=(0.93, 0.06),
                            ios_pct=(0.93, 0.06),
                        )
                        await human_input.human_sleep(1.4, stop_event=stop_ev)
                        continue
                    row = db.get_reg_task(task_id) or row
                    await self._complete_registration(row)
                    return

                if stage == "main_shell":
                    unknown_streak = 0
                    db.update_reg_task(task_id, step="open_profile", detail="切换到个人主页标签页")
                    await _tap_or_fallback(
                        serial,
                        nodes,
                        [
                            f"id={TIKTOK_ANDROID_PKG}:id/n19",
                            "text=主页",
                            "desc=主页",
                            "text=Profile",
                            "desc=Profile",
                            "text=Me",
                        ],
                        size,
                        android_pct=(0.90, 0.96),
                        ios_pct=(0.90, 0.94),
                    )
                    await human_input.human_sleep(1.5, stop_event=stop_ev)
                    continue

                if stage == "login_landing":
                    unknown_streak = 0
                    db.update_reg_task(task_id, step="open_signup", detail="点击登录/注册入口")
                    # 先找「注册 / Sign up」，若只有主按钮「登录」则先点它拉起账号面板
                    tapped = await _tap_first_matching(
                        serial,
                        nodes,
                        [
                            "text=注册",
                            "text=Sign up",
                            "text~=Sign up",
                            f"id={TIKTOK_ANDROID_PKG}:id/ch6",
                            f"id={TIKTOK_ANDROID_PKG}:id/j22",
                            "text=登录",
                            "text=Log in",
                        ],
                        size,
                    )
                    if not tapped:
                        await human_input.human_tap_pct(serial, 0.50, 0.53, size)
                    await human_input.human_sleep(1.5, stop_event=stop_ev)
                    continue

                if stage == "create_account_sheet":
                    unknown_streak = 0
                    db.update_reg_task(task_id, step="open_create_account", detail="点击「注册或登录」弹窗中的「创建账号」")
                    await _tap_or_fallback(
                        serial,
                        nodes,
                        [
                            f"id={TIKTOK_ANDROID_PKG}:id/eh9",
                            "text=创建账号",
                            "text=Create account",
                            "text~=Create account",
                        ],
                        size,
                        android_pct=(0.50, 0.83),
                        ios_pct=(0.50, 0.83),
                    )
                    await human_input.human_sleep(1.8, stop_event=stop_ev)
                    continue

                if stage == "login_sheet":
                    unknown_streak = 0
                    db.update_reg_task(task_id, step="open_signup_sheet", detail="在欢迎页点击底部「还没有账号？注册」")
                    await _tap_or_fallback(
                        serial,
                        nodes,
                        [
                            f"id={TIKTOK_ANDROID_PKG}:id/mlh",
                            "text=还没有账号？注册",
                            "text~=还没有账号",
                            "text~=Sign up",
                            "desc~=Sign up",
                        ],
                        size,
                        android_pct=(0.50, 0.96),
                        ios_pct=(0.50, 0.93),
                    )
                    await human_input.human_sleep(1.5, stop_event=stop_ev)
                    continue

                if stage == "method_chooser":
                    unknown_streak = 0
                    db.update_reg_task(task_id, step="choose_email_method", detail="选择使用电子邮箱注册")
                    # 若当前面板标题为「登录 TikTok」且有底部「注册」链接，优先切到注册面板
                    blob_low = "\n".join(_node_text(n).lower() for n in nodes)
                    if ("log in to tiktok" in blob_low or "登录 tiktok" in blob_low) and (
                        "还没有账号" in blob_low or "don't have an account" in blob_low
                    ):
                        await _tap_first_matching(
                            serial,
                            nodes,
                            [f"id={TIKTOK_ANDROID_PKG}:id/mlh", "text~=还没有账号", "text=注册", "text=Sign up"],
                            size,
                        )
                        await human_input.human_sleep(1.2, stop_event=stop_ev)
                        nodes = await _dump_nodes(serial)
                        if match_keywords_in_nodes(nodes, CAPTCHA_KEYWORDS):
                            continue
                    await _tap_or_fallback(
                        serial,
                        nodes,
                        [
                            "desc=使用手机号码或电子邮箱",
                            "text=使用手机号码或电子邮箱",
                            "text~=使用手机号码或电子邮箱",
                            "desc=使用电子邮箱",
                            "text=使用电子邮箱",
                            "desc~=使用电子邮箱",
                            "text~=使用电子邮箱",
                            "desc~=电子邮箱",
                            "text~=电子邮箱",
                            "desc~=电子邮件",
                            "text~=电子邮件",
                            "desc~=邮箱",
                            "text~=邮箱",
                            "desc~=Use phone or email",
                            "text~=Use phone or email",
                            "desc~=Use email",
                            "text~=Use email",
                            "text=使用手机或邮箱",
                            "text=使用手机号或邮箱",
                            "text=Use phone or email",
                            "text~=phone or email",
                            "desc~=email",
                            "text~=email",
                        ],
                        size,
                        android_pct=(0.50, 0.27),
                        ios_pct=(0.50, 0.54),
                    )
                    await human_input.human_sleep(1.5, stop_event=stop_ev)
                    continue

                if stage == "dob_picker":
                    unknown_streak = 0
                    # 首次冷启动可能会先弹出游客年龄门槛页，底部带「想获得更多精彩功能？注册」，直接点击进入注册弹窗
                    if not email_submitted and await _tap_first_matching(
                        serial,
                        nodes,
                        [
                            f"id={TIKTOK_ANDROID_PKG}:id/mvo",
                            "text=想获得更多精彩功能？注册",
                            "text~=想获得更多精彩功能",
                        ],
                        size,
                    ):
                        db.update_reg_task(task_id, step="open_signup_from_dob", detail="跳过游客年龄页，直接点击底部「注册」")
                        await human_input.human_sleep(1.5, stop_event=stop_ev)
                        continue
                    db.update_reg_task(task_id, step="dob_picker", detail=f"设置成年出生日期 ({row.get('birthday', '')}) 并继续")
                    await self._step_dob(serial, nodes, size, stop_event=stop_ev)
                    await human_input.human_sleep(2.8, stop_event=stop_ev)
                    continue

                if stage == "email_entry":
                    unknown_streak = 0
                    db.update_reg_task(task_id, step="email_entry", detail=f"填写注册邮箱 {row['email']}")
                    # 若当前页面存在「手机 / 电子邮件」双 Tab，先点选「电子邮件 / 电子邮箱 / Email」Tab
                    blob_low = "\n".join(_node_text(n).lower() for n in nodes)
                    if ("手机" in blob_low or "phone" in blob_low) and (
                        "电子邮件" in blob_low or "电子邮箱" in blob_low or "邮箱" in blob_low or "email" in blob_low
                    ):
                        await _tap_first_matching(
                            serial,
                            nodes,
                            [
                                "text=电子邮件",
                                "desc=电子邮件",
                                "text=电子邮箱",
                                "desc=电子邮箱",
                                "text=邮箱",
                                "text=Email",
                                "desc=Email",
                            ],
                            size,
                        )
                        await human_input.human_sleep(0.8, stop_event=stop_ev)
                        nodes = await _dump_nodes(serial)
                        if match_keywords_in_nodes(nodes, CAPTCHA_KEYWORDS):
                            continue

                    if not email_submitted:
                        await _type_into_input(
                            serial,
                            nodes,
                            [
                                "class=android.widget.EditText",
                                "text~=电子邮件",
                                "text~=电子邮箱",
                                "text~=邮箱",
                                "text~=Email",
                                "class=XCUIElementTypeTextField",
                            ],
                            row["email"],
                            size,
                            fallback_pct=(0.50, 0.25),
                            stop_event=stop_ev,
                        )
                        email_submitted = True
                        await human_input.human_sleep(0.6, stop_event=stop_ev)
                        nodes = await _dump_nodes(serial)
                        if match_keywords_in_nodes(nodes, CAPTCHA_KEYWORDS):
                            continue

                    await _tap_or_fallback(
                        serial,
                        nodes,
                        [
                            f"id={TIKTOK_ANDROID_PKG}:id/eug",
                            "text=继续",
                            "text=Continue",
                            "text=下一步",
                            "text=Next",
                            "text=发送验证码",
                            "text=Send code",
                        ],
                        size,
                        android_pct=(0.50, 0.92),
                        ios_pct=(0.50, 0.50),
                    )
                    await human_input.human_sleep(2.2, stop_event=stop_ev)
                    continue

                if stage == "otp_entry":
                    unknown_streak = 0
                    if otp_done:
                        await human_input.human_sleep(1.5, stop_event=stop_ev)
                        continue

                    db.update_reg_task(
                        task_id,
                        status="waiting_otp",
                        step="waiting_otp",
                        detail=f"等待邮箱 {row['email']} 接收 TikTok 验证码（最多 120s）",
                    )
                    baseline = self._mail_baselines.get(task_id)
                    last_inbox_cnt: dict[str, int] = {"n": len(baseline or ())}

                    def _on_otp_progress(st: dict[str, Any]) -> None:
                        last_inbox_cnt["n"] = int(st.get("inbox_count") or 0)
                        db.update_reg_task(
                            task_id,
                            status="waiting_otp",
                            step="waiting_otp",
                            detail=(
                                f"正在轮询 {row['email']} ({st.get('elapsed_sec', 0)}/{st.get('timeout_sec', 120)}s)："
                                f"收件箱共 {last_inbox_cnt['n']} 封，新增 {st.get('new_count', 0)} 封"
                            ),
                        )

                    hit = await mail_client.poll_verification_code(
                        mail_cfg,
                        target_email=row["email"],
                        after_ts=float(row.get("started_at") or 0),
                        existing_uids=baseline,
                        timeout_sec=120.0,
                        poll_interval=3.0,
                        stop_event=stop_ev,
                        on_progress=_on_otp_progress,
                    )
                    if stop_ev.is_set():
                        return
                    if not hit or not hit.get("code"):
                        await self._pause_for_manual(
                            task_id,
                            serial,
                            (
                                f"120 秒内未在 {row['email']} 收到 TikTok 验证码邮件"
                                f"（收件箱仍为 {last_inbox_cnt['n']} 封，邮局暂未收到新邮件）。"
                                f"请检查邮局是否延迟/退信（该邮箱当前无垃圾箱目录），或手动填入验证码后点击继续"
                            ),
                            step="otp_timeout",
                        )
                        return

                    code = str(hit["code"])
                    db.update_reg_task(
                        task_id,
                        status="running",
                        step="fill_otp",
                        otp_code=code,
                        detail=f"已提取验证码 {code}（{hit.get('protocol', 'imap')}），自动回填",
                    )
                    nodes = await _dump_nodes(serial)
                    if match_keywords_in_nodes(nodes, CAPTCHA_KEYWORDS):
                        await self._pause_for_captcha(task_id, serial, "验证码页面前触发安全验证")
                        return

                    await _type_into_input(
                        serial,
                        nodes,
                        [
                            "class=android.widget.EditText",
                            "text~=验证码",
                            "text~=code",
                            "class=XCUIElementTypeTextField",
                        ],
                        code,
                        size,
                        fallback_pct=(0.45, 0.34),
                        stop_event=stop_ev,
                    )
                    otp_done = True
                    await human_input.human_sleep(1.0, stop_event=stop_ev)
                    nodes_after = await _dump_nodes(serial)
                    if not match_keywords_in_nodes(nodes_after, CAPTCHA_KEYWORDS):
                        await _tap_first_matching(
                            serial,
                            nodes_after,
                            ["text=下一步", "text=Next", "text=继续", "text=Continue"],
                            size,
                        )
                    await human_input.human_sleep(2.0, stop_event=stop_ev)
                    continue

                if stage == "password_entry":
                    unknown_streak = 0
                    if pwd_attempts < 2:
                        pwd_attempts += 1
                        db.update_reg_task(
                            task_id,
                            step="password_entry",
                            detail=f"自动填写高强度登录密码（第 {pwd_attempts} 次）",
                        )
                        await _type_into_input(
                            serial,
                            nodes,
                            [
                                f"id={TIKTOK_ANDROID_PKG}:id/k5o",
                                "class=android.widget.EditText",
                                "text~=密码",
                                "text~=Password",
                                "class=XCUIElementTypeSecureTextField",
                            ],
                            row["password"],
                            size,
                            fallback_pct=(0.45, 0.25),
                            stop_event=stop_ev,
                            clear_existing=True,
                        )
                        await human_input.human_sleep(0.6, stop_event=stop_ev)
                        nodes = await _dump_nodes(serial)
                        if match_keywords_in_nodes(nodes, CAPTCHA_KEYWORDS):
                            continue
                        await _tap_or_fallback(
                            serial,
                            nodes,
                            [
                                f"id={TIKTOK_ANDROID_PKG}:id/i2q",
                                f"id={TIKTOK_ANDROID_PKG}:id/ms0",
                                "text=下一步",
                                "text=Next",
                                "text=继续",
                                "text=Continue",
                                "text=确认",
                                "text=Confirm",
                            ],
                            size,
                            android_pct=(0.50, 0.45),
                            ios_pct=(0.50, 0.48),
                        )
                        await human_input.human_sleep(2.0, stop_event=stop_ev)
                        continue
                    await self._pause_for_manual(
                        task_id,
                        serial,
                        "密码提交未跳转，请查看投屏提示（如账号受限/风控）后手动处理",
                        step="password_failed",
                    )
                    return

                if stage == "username_entry":
                    unknown_streak = 0
                    if uname_attempts < 3:
                        if uname_attempts == 0 and not uname_submitted:
                            target_uname = row.get("username") or generate_username(row["email"].split("@", 1)[0])
                        else:
                            # 若用户名已被占用或格式校验未通过，自动更换随机用户名并同步到任务记录
                            target_uname = generate_username(row["email"].split("@", 1)[0])
                            db.update_reg_task(task_id, username=target_uname)
                            row["username"] = target_uname
                        uname_attempts += 1
                        db.update_reg_task(
                            task_id,
                            step="username_entry",
                            detail=f"自动填写随机用户名 {target_uname}（第 {uname_attempts} 次）",
                        )
                        # 若输入框旁存在「清除文字」图标，先点清除再输入
                        if await _tap_first_matching(serial, nodes, ["desc=清除文字", "desc~=Clear"], size):
                            await human_input.human_sleep(0.4, stop_event=stop_ev)
                            nodes = await _dump_nodes(serial)
                            if match_keywords_in_nodes(nodes, CAPTCHA_KEYWORDS):
                                continue
                        await _type_into_input(
                            serial,
                            nodes,
                            [
                                f"id={TIKTOK_ANDROID_PKG}:id/k5o",
                                "class=android.widget.EditText",
                                "text~=用户名",
                                "text~=昵称",
                                "text~=username",
                                "text~=nickname",
                                "class=XCUIElementTypeTextField",
                            ],
                            target_uname,
                            size,
                            fallback_pct=(0.45, 0.30),
                            stop_event=stop_ev,
                        )
                        uname_submitted = True
                        await human_input.human_sleep(0.6, stop_event=stop_ev)
                        nodes = await _dump_nodes(serial)
                        if match_keywords_in_nodes(nodes, CAPTCHA_KEYWORDS):
                            continue
                        await _tap_or_fallback(
                            serial,
                            nodes,
                            [
                                f"id={TIKTOK_ANDROID_PKG}:id/i2o",
                                f"id={TIKTOK_ANDROID_PKG}:id/ms0",
                                "text=下一步",
                                "text=Next",
                                "text=继续",
                                "text=Continue",
                                "text=确认",
                                "text=Confirm",
                                "text=注册",
                                "text=Sign up",
                                "text=跳过",
                                "text=Skip",
                            ],
                            size,
                            android_pct=(0.50, 0.40),
                            ios_pct=(0.50, 0.48),
                        )
                        await human_input.human_sleep(2.2, stop_event=stop_ev)
                        continue
                    await self._pause_for_manual(
                        task_id,
                        serial,
                        "连续尝试 3 个随机用户名均未能通过，请检查投屏提示（如账号已限流/验证）后手动处理",
                        step="username_failed",
                    )
                    return

                if stage == "interests_skip":
                    unknown_streak = 0
                    db.update_reg_task(task_id, step="interests_skip", detail="跳过兴趣偏好引导页")
                    await _tap_first_matching(
                        serial,
                        nodes,
                        ["text=跳过", "text=Skip", "text=下一步", "text=Next", "text=继续", "text=Continue"],
                        size,
                    )
                    await human_input.human_sleep(1.8, stop_event=stop_ev)
                    continue

                if stage == "onboarding_skip":
                    unknown_streak = 0
                    db.update_reg_task(task_id, step="onboarding_skip", detail="自动跳过通讯录/权限引导")
                    await _tap_first_matching(
                        serial,
                        nodes,
                        ["text=跳过", "text=Skip", "text=不允许", "text=Don't allow", "text=暂不", "text=Not now"],
                        size,
                    )
                    await human_input.human_sleep(1.5, stop_event=stop_ev)
                    continue

                # unknown 状态：区分“刚装完 App 黑屏冷启动/过渡页（无文本控件）”与“已渲染出的未知业务页”
                unknown_streak += 1
                if pwd_attempts > 0 and uname_submitted and unknown_streak >= 2:
                    row = db.get_reg_task(task_id) or row
                    await self._complete_registration(row)
                    return
                is_loading_splash = not any(
                    str(n.get("text") or n.get("desc") or n.get("content_desc") or "").strip()
                    for n in (nodes or [])
                )
                max_unknown = 16 if is_loading_splash else 5
                if is_loading_splash and unknown_streak < max_unknown:
                    db.update_reg_task(task_id, step="launch_wait", detail=f"正在等待 TikTok 冷启动加载完成（{unknown_streak}/{max_unknown}）")
                if unknown_streak >= max_unknown:
                    await self._pause_for_manual(
                        task_id,
                        serial,
                        "未能自动识别当前 TikTok 注册页面，请查看投屏协助推进后点击继续",
                        step="unknown_screen",
                    )
                    return
                await human_input.human_sleep(1.8 if is_loading_splash else 1.5, stop_event=stop_ev)

            await self._pause_for_manual(
                task_id,
                serial,
                "注册步骤超过上限，已暂停并交由人工确认当前进度",
                step="max_steps",
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("注册任务 #%s 异常", task_id)
            shot = ""
            row = db.get_reg_task(task_id)
            if row:
                shot = await _capture_screen(row["serial"], task_id, "error")
            db.update_reg_task(
                task_id,
                status="failed",
                step="error",
                detail=f"执行异常: {exc}",
                screenshot_path=shot,
                finished_at=time.time(),
            )
        finally:
            self._tasks.pop(task_id, None)
            self._stop_events.pop(task_id, None)

    async def _pause_web_captcha(
        self,
        task_id: int,
        serial: str,
        cdp: web_registrar.CDPSession,
        keyword: str,
    ) -> None:
        await cdp.bring_to_front()
        shot = await cdp.capture_screenshot(task_id, "captcha")
        detail = f"网页触发人机验证（{keyword}），已严格暂停并保留 Chrome 窗口。请在浏览器中手动过验证后点「已过验证，继续」"
        db.update_reg_task(
            task_id,
            status="paused_captcha",
            step="captcha",
            detail=detail,
            screenshot_path=shot,
        )
        bus.warn(f"[自动注册#{task_id}] {serial} 网页触发人机验证暂停: {keyword}")
        with contextlib.suppress(Exception):
            await risk_control.notify_risk_webhook(serial, f"网页注册人机验证暂停: {keyword}", shot)

    async def _run_web_worker(
        self,
        task_id: int,
        stop_ev: asyncio.Event,
        *,
        resume_mode: bool = False,
        headless: bool = False,
    ) -> None:
        cdp: Optional[web_registrar.CDPSession] = None
        keep_session_open = False
        try:
            row = db.get_reg_task(task_id)
            if not row:
                return
            serial = row["serial"]
            mail_cfg = db.get_mail_config(int(row["mail_config_id"])) if row.get("mail_config_id") else None
            if not mail_cfg:
                db.update_reg_task(task_id, status="failed", step="init", detail="关联邮箱配置已删除", finished_at=time.time())
                return

            if task_id not in self._mail_baselines:
                try:
                    self._mail_baselines[task_id] = await mail_client.async_snapshot_uids(mail_cfg)
                except Exception as exc:
                    db.update_reg_task(
                        task_id,
                        status="failed",
                        step="mail_check",
                        detail=f"收信邮箱快照失败: {exc}",
                        finished_at=time.time(),
                    )
                    return

            cdp = self._web_sessions.get(task_id)
            if cdp is None:
                db.update_reg_task(task_id, step="launch_browser", detail="正在打开 Chrome 访问 www.tiktok.com 注册页")
                cdp = await web_registrar.launch_browser_session(web_registrar.SIGNUP_EMAIL_URL, headless=headless)
                self._web_sessions[task_id] = cdp
                await web_registrar.wait_page_ready(cdp, timeout=25.0)
            elif not resume_mode:
                await cdp.bring_to_front()

            code_sent = bool(row.get("otp_code"))
            otp_filled = bool(row.get("otp_code"))
            uname_attempts = 0
            unknown_streak = 0

            for _ in range(25):
                if stop_ev.is_set():
                    return
                snap = await web_registrar.inspect_web_snapshot(cdp)
                stage_info = web_registrar.classify_web_snapshot(snap)
                stage = stage_info.get("stage", "unknown")

                if stage == "captcha":
                    keep_session_open = True
                    await self._pause_web_captcha(task_id, serial, cdp, str(stage_info.get("keyword") or "安全验证"))
                    return

                if stage == "blocked_or_expired":
                    keep_session_open = True
                    shot = await cdp.capture_screenshot(task_id, "expired")
                    db.update_reg_task(
                        task_id,
                        status="paused_manual",
                        step="blocked",
                        detail=f"网页提示受限或验证过期（{stage_info.get('keyword', '')}），请查看 Chrome 窗口手动处理",
                        screenshot_path=shot,
                    )
                    return

                if stage == "logged_in":
                    row = db.get_reg_task(task_id) or row
                    await self._complete_registration(row, web_cdp=cdp)
                    return

                if stage == "username_form":
                    unknown_streak = 0
                    if uname_attempts < 3:
                        if uname_attempts == 0:
                            target_uname = row.get("username") or generate_username(row["email"].split("@", 1)[0])
                        else:
                            target_uname = generate_username(row["email"].split("@", 1)[0])
                            db.update_reg_task(task_id, username=target_uname)
                            row["username"] = target_uname
                        uname_attempts += 1
                        db.update_reg_task(task_id, step="username_entry", detail=f"网页设置随机用户名 {target_uname}")
                        await web_registrar._fill_web_input(
                            cdp,
                            'input[name="newContainer"], input[placeholder*="用户名"], input[placeholder*="username"], [data-e2e="new-username"] input',
                            target_uname,
                        )
                        await asyncio.sleep(0.5)
                        if not await web_registrar._click_web_element(cdp, 'button[type="submit"], button[data-e2e="signup-btn"]'):
                            await cdp.eval_js(
                                """(() => {
                                  const btns = Array.from(document.querySelectorAll('button'));
                                  const hit = btns.find(b => !b.disabled && /注册|Sign up|下一步|Next|跳过|Skip/i.test(b.innerText || ''));
                                  if (hit) hit.click();
                                })()"""
                            )
                        await human_input.human_sleep(2.5, stop_event=stop_ev)
                        continue
                    keep_session_open = True
                    shot = await cdp.capture_screenshot(task_id, "username_failed")
                    db.update_reg_task(
                        task_id,
                        status="paused_manual",
                        step="username_failed",
                        detail="网页用户名尝试 3 次未跳转，请在 Chrome 窗口确认状态后点击继续",
                        screenshot_path=shot,
                    )
                    return

                if stage in ("signup_form", "otp_only"):
                    unknown_streak = 0
                    if stage == "signup_form":
                        db.update_reg_task(task_id, step="web_fill_form", detail=f"自动填写生日、{row['email']} 与强密码")
                        await web_registrar._select_web_birthday(cdp, row.get("birthday") or generate_adult_dob())
                        if snap.get("email_val") != row["email"]:
                            await web_registrar._fill_web_input(
                                cdp,
                                'input[name="email"], input[placeholder*="电子邮箱"], input[placeholder*="邮箱"], input[placeholder*="Email"]',
                                row["email"],
                            )
                        if int(snap.get("pwd_val_len") or 0) < len(row["password"]):
                            await web_registrar._fill_web_input(
                                cdp,
                                'input[type="password"], input[placeholder*="密码"], input[placeholder*="Password"]',
                                row["password"],
                            )
                        await asyncio.sleep(0.4)
                        snap = await web_registrar.inspect_web_snapshot(cdp)
                        if web_registrar.classify_web_snapshot(snap).get("stage") == "captcha":
                            continue

                        send_txt = str(snap.get("send_btn_text") or "").lower()
                        is_counting_down = ("s" in send_txt and any(ch.isdigit() for ch in send_txt)) or ("重新发送" in send_txt) or ("resend" in send_txt)
                        if not code_sent and not is_counting_down and not snap.get("send_btn_disabled"):
                            db.update_reg_task(task_id, step="send_code", detail=f"点击发送验证码至 {row['email']}")
                            await web_registrar._click_web_element(cdp, 'button[data-e2e="send-code-button"]')
                            code_sent = True
                            await human_input.human_sleep(2.5, stop_event=stop_ev)
                            continue
                        if is_counting_down:
                            code_sent = True

                    if code_sent and not otp_filled:
                        db.update_reg_task(
                            task_id,
                            status="waiting_otp",
                            step="waiting_otp",
                            detail=f"正在从 {mail_cfg['email']} 轮询发往 {row['email']} 的验证码（最多 120s）",
                        )
                        baseline = self._mail_baselines.get(task_id)
                        last_inbox = {"n": len(baseline or ())}

                        def _on_web_otp_prog(st: dict[str, Any]) -> None:
                            last_inbox["n"] = int(st.get("inbox_count") or 0)
                            db.update_reg_task(
                                task_id,
                                status="waiting_otp",
                                step="waiting_otp",
                                detail=(
                                    f"轮询 {mail_cfg['email']} 中 ({st.get('elapsed_sec', 0)}/{st.get('timeout_sec', 120)}s)："
                                    f"匹配收件人 {row['email']}，收件箱共 {last_inbox['n']} 封"
                                ),
                            )

                        hit = await mail_client.poll_verification_code(
                            mail_cfg,
                            target_email=row["email"],
                            after_ts=float(row.get("started_at") or 0),
                            existing_uids=baseline,
                            timeout_sec=120.0,
                            poll_interval=3.0,
                            stop_event=stop_ev,
                            on_progress=_on_web_otp_prog,
                        )
                        if stop_ev.is_set():
                            return
                        if not hit or not hit.get("code"):
                            keep_session_open = True
                            shot = await cdp.capture_screenshot(task_id, "otp_timeout")
                            db.update_reg_task(
                                task_id,
                                status="paused_manual",
                                step="otp_timeout",
                                detail=f"120s 内未收到发往 {row['email']} 的验证码（{mail_cfg['email']} 共 {last_inbox['n']} 封），请手动处理后点击继续",
                                screenshot_path=shot,
                            )
                            return

                        code = str(hit["code"])
                        db.update_reg_task(
                            task_id,
                            status="running",
                            step="fill_otp",
                            otp_code=code,
                            detail=f"已提取验证码 {code}（收件人匹配 {row['email']}），自动回填并提交",
                        )
                        snap_now = await web_registrar.inspect_web_snapshot(cdp)
                        if web_registrar.classify_web_snapshot(snap_now).get("stage") == "captcha":
                            continue

                        await web_registrar._fill_web_input(
                            cdp,
                            'input[placeholder*="验证码"], input[placeholder*="6 位"], input[placeholder*="6-digit"], input[placeholder*="Enter code"], input[data-e2e="code-input"]',
                            code,
                        )
                        otp_filled = True
                        await asyncio.sleep(0.5)
                        await web_registrar._click_web_element(cdp, 'button[type="submit"]')
                        await human_input.human_sleep(3.0, stop_event=stop_ev)
                        continue

                    # 验证码已填完，尝试提交下一步
                    await web_registrar._click_web_element(cdp, 'button[type="submit"]')
                    await human_input.human_sleep(2.5, stop_event=stop_ev)
                    continue

                unknown_streak += 1
                if otp_filled and unknown_streak >= 3:
                    row = db.get_reg_task(task_id) or row
                    await self._complete_registration(row, web_cdp=cdp)
                    return
                if unknown_streak >= 6:
                    keep_session_open = True
                    shot = await cdp.capture_screenshot(task_id, "unknown")
                    db.update_reg_task(
                        task_id,
                        status="paused_manual",
                        step="unknown_screen",
                        detail="未能自动识别当前网页进度，请查看 Chrome 窗口确认后点击继续",
                        screenshot_path=shot,
                    )
                    return
                await human_input.human_sleep(1.5, stop_event=stop_ev)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("网页注册任务 #%s 异常", task_id)
            shot = ""
            if cdp is not None:
                shot = await cdp.capture_screenshot(task_id, "error")
            db.update_reg_task(
                task_id,
                status="failed",
                step="error",
                detail=f"网页注册异常: {exc}",
                screenshot_path=shot,
                finished_at=time.time(),
            )
        finally:
            self._tasks.pop(task_id, None)
            self._stop_events.pop(task_id, None)
            if not keep_session_open:
                sess = self._web_sessions.pop(task_id, None)
                if sess is not None:
                    with contextlib.suppress(Exception):
                        await sess.close()


reg_manager = RegManager()
