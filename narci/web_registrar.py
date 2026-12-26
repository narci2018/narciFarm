"""PC 浏览器 (www.tiktok.com) CDP 自动注册与 Human-in-the-loop 人机验证接管模块.

使用系统已安装的 Chrome / Edge + 原生 WebSocket CDP（无需下载 Playwright 浏览器或驱动）：
1. 自动打开 https://www.tiktok.com/signup/phone-or-email/email ，填写成年出生日期、随机别名邮箱与强密码。
2. 点击发送验证码后，自动轮询 IMAP 收取验证码并填入提交，接着完成随机用户名与引导流程。
3. 一旦检测到滑块 / 拼图 / 图形安全验证（CAPTCHA），立即停止一切点击与输入并保留当前可见浏览器窗口，
   截图存档并通知用户直接在浏览器窗口手动过验证；用户点「已过验证，继续」后先校验页面是否确已跳转，
   确认通过再继续剩余步骤；若失败或过期则仅提示用户，不盲目重试。
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import shutil
import socket
import subprocess
import tempfile
import time
from typing import Any, Optional

import httpx
import websockets

from .config import CAPTURES_DIR
from .events import bus

log = logging.getLogger("narci.web_registrar")

SIGNUP_EMAIL_URL = "https://www.tiktok.com/signup/phone-or-email/email"

WEB_CAPTCHA_KEYWORDS: tuple[str, ...] = (
    "拖动滑块",
    "向右拖动",
    "滑动拼图",
    "完成拼图",
    "选择两个相同",
    "选择两张",
    "安全验证",
    "人机验证",
    "验证以继续",
    "验证您的身份",
    "请完成验证",
    "verify to continue",
    "drag the slider",
    "complete the puzzle",
    "select two objects",
    "security verification",
    "slide to verify",
    "press & hold",
    "captcha",
)

WEB_EXPIRED_KEYWORDS: tuple[str, ...] = (
    "访问过于频繁",
    "尝试次数过多",
    "验证码已过期",
    "验证已过期",
    "maximum number of attempts",
    "too many attempts",
    "verification expired",
    "code expired",
    "something went wrong",
)


def find_browser_executable() -> Optional[str]:
    """查找本机 Chrome / Edge 可执行文件路径."""
    candidates = [
        shutil.which("chrome"),
        shutil.which("chrome.exe"),
        shutil.which("msedge"),
        shutil.which("msedge.exe"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class CDPSession:
    """轻量异步 Chrome DevTools Protocol 客户端（基于 websockets）."""

    def __init__(
        self,
        ws_url: str,
        proc: Optional[subprocess.Popen] = None,
        profile_dir: str = "",
    ) -> None:
        self.ws_url = ws_url
        self.proc = proc
        self.profile_dir = profile_dir
        self._ws: Any = None
        self._seq = 0
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        if self._ws is None:
            self._ws = await websockets.connect(self.ws_url, max_size=16_000_000)

    async def call(self, method: str, params: Optional[dict[str, Any]] = None, timeout: float = 15.0) -> dict[str, Any]:
        async with self._lock:
            await self.connect()
            self._seq += 1
            cid = self._seq
            payload = {"id": cid, "method": method, "params": params or {}}
            await self._ws.send(json.dumps(payload))
            deadline = time.monotonic() + timeout
            while True:
                rem = max(0.2, deadline - time.monotonic())
                raw = await asyncio.wait_for(self._ws.recv(), timeout=rem)
                msg = json.loads(raw)
                if msg.get("id") == cid:
                    if "error" in msg:
                        raise RuntimeError(f"CDP {method} 失败: {msg['error']}")
                    return msg.get("result") or {}

    async def eval_js(self, expr: str, timeout: float = 15.0) -> Any:
        res = await self.call(
            "Runtime.evaluate",
            {
                "expression": expr,
                "awaitPromise": True,
                "returnByValue": True,
            },
            timeout=timeout,
        )
        exc = res.get("exceptionDetails")
        if exc:
            raise RuntimeError(f"JS 异常: {exc.get('text') or exc}")
        val_obj = res.get("result") or {}
        return val_obj.get("value")

    async def bring_to_front(self) -> None:
        with contextlib.suppress(Exception):
            await self.call("Page.bringToFront")

    async def capture_screenshot(self, task_id: int, tag: str) -> str:
        try:
            res = await self.call("Page.captureScreenshot", {"format": "png"})
            b64 = res.get("data") or ""
            if not b64:
                return ""
            os.makedirs(CAPTURES_DIR, exist_ok=True)
            fname = f"reg_web_{task_id}_{tag}_{int(time.time())}.png"
            path = os.path.join(CAPTURES_DIR, fname)
            with open(path, "wb") as f:
                f.write(base64.b64decode(b64))
            return f"/captures/{fname}"
        except Exception as exc:
            log.debug("Web 截图失败: %s", exc)
            return ""

    async def click_point(self, x: float, y: float) -> None:
        await self.call(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1},
        )
        await asyncio.sleep(0.05)
        await self.call(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1},
        )

    async def insert_text(self, text: str) -> None:
        await self.call("Input.insertText", {"text": text})

    async def clear_focused_input(self) -> None:
        # Ctrl+A 后 Backspace 清空 React 受控输入框
        await self.call(
            "Input.dispatchKeyEvent",
            {"type": "keyDown", "modifiers": 2, "windowsVirtualKeyCode": 65, "code": "KeyA", "key": "a"},
        )
        await self.call(
            "Input.dispatchKeyEvent",
            {"type": "keyUp", "modifiers": 2, "windowsVirtualKeyCode": 65, "code": "KeyA", "key": "a"},
        )
        await self.call(
            "Input.dispatchKeyEvent",
            {"type": "keyDown", "windowsVirtualKeyCode": 8, "code": "Backspace", "key": "Backspace"},
        )
        await self.call(
            "Input.dispatchKeyEvent",
            {"type": "keyUp", "windowsVirtualKeyCode": 8, "code": "Backspace", "key": "Backspace"},
        )

    async def close(self) -> None:
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
            self._ws = None
        if self.proc is not None:
            with contextlib.suppress(Exception):
                if self.proc.poll() is None:
                    self.proc.terminate()
                    try:
                        await asyncio.to_thread(self.proc.wait, 4)
                    except Exception:
                        self.proc.kill()
            self.proc = None
        if self.profile_dir:
            with contextlib.suppress(Exception):
                shutil.rmtree(self.profile_dir, ignore_errors=True)
            self.profile_dir = ""


async def launch_browser_session(
    url: str = SIGNUP_EMAIL_URL,
    *,
    headless: bool = False,
) -> CDPSession:
    """启动独立浏览器实例（含隔离 user-data-dir）并返回就绪的 CDPSession."""
    exe = find_browser_executable()
    if not exe:
        raise RuntimeError("未在本机找到 Google Chrome 或 Microsoft Edge，无法启动 PC 浏览器注册")

    port = _pick_free_port()
    prof_dir = tempfile.mkdtemp(prefix="narcifarm_webreg_")
    args = [
        exe,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={prof_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-blink-features=AutomationControlled",
        "--window-size=1180,860",
    ]
    if headless:
        args.append("--headless=new")
    args.append(url)

    proc = subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    ws_url = ""
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            for _ in range(45):
                if proc.poll() is not None:
                    raise RuntimeError(f"浏览器启动后提前退出 (rc={proc.returncode})")
                try:
                    r = await client.get(f"http://127.0.0.1:{port}/json/list")
                    if r.status_code == 200:
                        pages = [p for p in r.json() if p.get("type") == "page" and p.get("webSocketDebuggerUrl")]
                        if pages:
                            ws_url = pages[0]["webSocketDebuggerUrl"]
                            break
                except Exception:
                    pass
                await asyncio.sleep(0.35)
        if not ws_url:
            raise RuntimeError("等待 Chrome CDP 调试端口就绪超时")
        sess = CDPSession(ws_url, proc=proc, profile_dir=prof_dir)
        await sess.connect()
        await sess.call("Page.enable")
        await sess.call("Runtime.enable")
        return sess
    except Exception:
        with contextlib.suppress(Exception):
            if proc.poll() is None:
                proc.terminate()
        with contextlib.suppress(Exception):
            shutil.rmtree(prof_dir, ignore_errors=True)
        raise


def classify_web_snapshot(snap: dict[str, Any]) -> dict[str, Any]:
    """纯函数：根据浏览器 DOM 快照识别 www.tiktok.com 当前状态（优先判断人机验证）."""
    if not snap:
        return {"stage": "unknown"}

    url = str(snap.get("url") or "").lower()
    text = str(snap.get("text") or "")
    low_text = text.lower()

    if snap.get("captcha_dom"):
        return {"stage": "captcha", "keyword": "网页图形/滑块验证弹窗"}
    for kw in WEB_CAPTCHA_KEYWORDS:
        if kw.lower() in low_text:
            return {"stage": "captcha", "keyword": kw}

    for kw in WEB_EXPIRED_KEYWORDS:
        if kw.lower() in low_text:
            return {"stage": "blocked_or_expired", "keyword": kw}

    if snap.get("has_username_input") or any(
        k in low_text for k in ("创建用户名", "设置用户名", "选择用户名", "create username", "set username")
    ):
        return {"stage": "username_form"}

    if snap.get("has_email_input") and snap.get("has_password_input"):
        return {"stage": "signup_form"}

    if snap.get("has_otp_input") and not snap.get("has_email_input"):
        return {"stage": "otp_only"}

    if (
        url
        and "/signup" not in url
        and "/login" not in url
        and (snap.get("has_profile_avatar") or "tiktok.com" in url)
    ):
        return {"stage": "logged_in"}

    return {"stage": "unknown"}


async def inspect_web_snapshot(cdp: CDPSession) -> dict[str, Any]:
    """采集浏览器实时 DOM 关键特征快照."""
    js = r"""(() => {
      const isVis = (el) => {
        if (!el) return false;
        const st = getComputedStyle(el);
        if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false;
        const r = el.getBoundingClientRect();
        return r.width > 5 && r.height > 5;
      };
      const captchaSel = '#captcha_container, .captcha_verify_container, [id*="tiktok-verify"], [class*="captcha-verify"], iframe[src*="captcha"], iframe[src*="verify"], #captcha-verify-image';
      const captchaEls = Array.from(document.querySelectorAll(captchaSel)).filter(isVis);
      const emailEl = document.querySelector('input[name="email"], input[placeholder*="电子邮箱"], input[placeholder*="邮箱"], input[placeholder*="Email"]');
      const pwdEl = document.querySelector('input[type="password"], input[placeholder*="密码"], input[placeholder*="Password"]');
      const otpEl = document.querySelector('input[placeholder*="验证码"], input[placeholder*="6 位"], input[placeholder*="6-digit"], input[placeholder*="Enter code"], input[data-e2e="code-input"]');
      const unameEl = document.querySelector('input[name="newContainer"], input[placeholder*="用户名"], input[placeholder*="Username"], input[placeholder*="username"], [data-e2e="new-username"] input');
      const sendBtn = document.querySelector('button[data-e2e="send-code-button"]');
      const profileEl = document.querySelector('[data-e2e="profile-icon"], [data-e2e="top-user-avatar"], [data-e2e="nav-profile"]');
      return {
        url: location.href,
        title: document.title,
        text: (document.body ? document.body.innerText : '').slice(0, 2500),
        captcha_dom: captchaEls.length > 0,
        has_email_input: isVis(emailEl),
        email_val: emailEl ? (emailEl.value || '') : '',
        has_password_input: isVis(pwdEl),
        pwd_val_len: pwdEl ? (pwdEl.value || '').length : 0,
        has_otp_input: isVis(otpEl),
        otp_val: otpEl ? (otpEl.value || '') : '',
        has_username_input: isVis(unameEl),
        send_btn_disabled: sendBtn ? !!sendBtn.disabled : true,
        send_btn_text: sendBtn ? (sendBtn.innerText || '').trim() : '',
        has_profile_avatar: isVis(profileEl),
      };
    })()"""
    return (await cdp.eval_js(js)) or {}


async def _fill_web_input(cdp: CDPSession, css_selector: str, value: str) -> bool:
    """定位网页输入框居中点击并用 CDP Input.insertText 写入（兼容 React 受控组件）."""
    rect = await cdp.eval_js(
        f"""(() => {{
          const el = document.querySelector({json.dumps(css_selector)});
          if (!el) return null;
          el.scrollIntoView({{block: 'center'}});
          const r = el.getBoundingClientRect();
          if (r.width < 2 || r.height < 2) return null;
          el.focus();
          return {{x: r.left + r.width / 2, y: r.top + r.height / 2, cur: el.value || ''}};
        }})()"""
    )
    if not rect:
        return False
    await cdp.click_point(float(rect["x"]), float(rect["y"]))
    await asyncio.sleep(0.12)
    if rect.get("cur"):
        await cdp.clear_focused_input()
        await asyncio.sleep(0.08)
    await cdp.insert_text(value)
    await asyncio.sleep(0.15)
    return True


async def _click_web_element(cdp: CDPSession, css_selector: str) -> bool:
    rect = await cdp.eval_js(
        f"""(() => {{
          const el = document.querySelector({json.dumps(css_selector)});
          if (!el) return null;
          el.scrollIntoView({{block: 'center'}});
          const r = el.getBoundingClientRect();
          if (r.width < 2 || r.height < 2) return null;
          return {{x: r.left + r.width / 2, y: r.top + r.height / 2, disabled: !!el.disabled}};
        }})()"""
    )
    if not rect or rect.get("disabled"):
        return False
    await cdp.click_point(float(rect["x"]), float(rect["y"]))
    return True


async def _select_web_birthday(cdp: CDPSession, birthday: str) -> bool:
    """在 www.tiktok.com 选择成年出生日期 (YYYY-MM-DD)."""
    try:
        y_str, m_str, d_str = birthday.split("-")
        year_target, month_idx, day_target = int(y_str), int(m_str), int(d_str)
    except Exception:
        year_target, month_idx, day_target = 1996, 6, 15

    # 检查三个 select-container（月、日、年）
    containers = await cdp.eval_js(
        """(() => {
          const box = document.querySelectorAll('[data-e2e="select-container"]');
          return Array.from(box).map((el, idx) => ({
            idx,
            aria: el.getAttribute('aria-label') || '',
            text: (el.innerText || '').trim(),
            rect: el.getBoundingClientRect().toJSON ? el.getBoundingClientRect().toJSON() : {
              left: el.getBoundingClientRect().left, top: el.getBoundingClientRect().top,
              width: el.getBoundingClientRect().width, height: el.getBoundingClientRect().height
            }
          }));
        })()"""
    ) or []
    if len(containers) < 3:
        return False

    for c in containers:
        aria = c.get("aria", "").lower()
        cur_txt = c.get("text", "")
        r = c["rect"]
        cx, cy = float(r["left"]) + float(r["width"]) / 2, float(r["top"]) + float(r["height"]) / 2

        # 已选过的不再重选
        if ("月" in aria or "month" in aria) and cur_txt not in ("月", "Month", ""):
            continue
        if ("天" in aria or "日" in aria or "day" in aria) and cur_txt not in ("日", "Day", ""):
            continue
        if ("年" in aria or "year" in aria) and cur_txt not in ("年", "Year", ""):
            continue

        await cdp.click_point(cx, cy)
        await asyncio.sleep(0.25)

        if "月" in aria or "month" in aria:
            opt_rect = await cdp.eval_js(
                f"""(() => {{
                  const lists = document.querySelectorAll('[data-e2e="select-list"]');
                  const list = lists[{c['idx']}];
                  if (!list) return null;
                  const items = Array.from(list.children);
                  const target = items[{max(0, min(11, month_idx - 1))}];
                  if (!target) return null;
                  list.scrollTop = Math.max(0, target.offsetTop - list.clientHeight / 2);
                  const rr = target.getBoundingClientRect();
                  return {{x: rr.left + rr.width / 2, y: rr.top + rr.height / 2, w: rr.width, h: rr.height}};
                }})()"""
            )
        elif "天" in aria or "日" in aria or "day" in aria:
            opt_rect = await cdp.eval_js(
                f"""(() => {{
                  const lists = document.querySelectorAll('[data-e2e="select-list"]');
                  const list = lists[{c['idx']}];
                  if (!list) return null;
                  const target = Array.from(list.children).find(el => (el.innerText || '').trim() === {json.dumps(str(day_target))});
                  if (!target) return null;
                  list.scrollTop = Math.max(0, target.offsetTop - list.clientHeight / 2);
                  const rr = target.getBoundingClientRect();
                  return {{x: rr.left + rr.width / 2, y: rr.top + rr.height / 2, w: rr.width, h: rr.height}};
                }})()"""
            )
        else:
            opt_rect = await cdp.eval_js(
                f"""(() => {{
                  const lists = document.querySelectorAll('[data-e2e="select-list"]');
                  const list = lists[{c['idx']}];
                  if (!list) return null;
                  const target = Array.from(list.children).find(el => (el.innerText || '').trim() === {json.dumps(str(year_target))});
                  if (!target) return null;
                  list.scrollTop = Math.max(0, target.offsetTop - list.clientHeight / 2);
                  const rr = target.getBoundingClientRect();
                  return {{x: rr.left + rr.width / 2, y: rr.top + rr.height / 2, w: rr.width, h: rr.height}};
                }})()"""
            )
        if opt_rect and float(opt_rect.get("w") or 0) > 0:
            await cdp.click_point(float(opt_rect["x"]), float(opt_rect["y"]))
            await asyncio.sleep(0.25)
    return True


async def wait_page_ready(cdp: CDPSession, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            snap = await inspect_web_snapshot(cdp)
            if snap.get("has_email_input") or snap.get("captcha_dom") or snap.get("has_username_input"):
                return
        except Exception:
            pass
        await asyncio.sleep(0.6)
