"""邮箱客户端与验证码提取模块 (支持 IMAP SSL / STARTTLS / 明文 143 与 POP3 兜底).

针对类似自建 Dovecot / Postfix 服务器可能未配置或损坏 TLS 证书的情况，
`security="auto"` 会按 `SSL(993) -> STARTTLS(143) -> 明文 IMAP(143)` 自动探测可用协议，
避免因 `SSLError: [ASN1: NOT_ENOUGH_DATA]` 导致无法收信。
"""
from __future__ import annotations

import asyncio
import email
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime
import html
import imaplib
import logging
import poplib
import re
import ssl
import time
from typing import Any, Optional

log = logging.getLogger("narci.mail")

DEFAULT_SENDER_KEYWORDS = (
    "tiktok",
    "bytedance",
    "musically",
    "verify",
    "verification",
    "security",
    "no-reply",
    "noreply",
    "验证码",
    "安全验证",
)


class MailClientError(RuntimeError):
    """邮箱连接、认证或拉取邮件异常."""


def _decode_header_str(raw: Optional[str]) -> str:
    if not raw:
        return ""
    try:
        return str(make_header(decode_header(raw))).strip()
    except Exception:
        return str(raw).strip()


def _decode_bytes(payload: Optional[bytes], charset: Optional[str]) -> str:
    if not payload:
        return ""
    candidates = [c for c in (charset, "utf-8", "gb18030", "gbk", "latin-1") if c]
    for enc in candidates:
        try:
            return payload.decode(enc)
        except Exception:
            continue
    return payload.decode("utf-8", errors="replace")


def _strip_html(raw_html: str) -> str:
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw_html)
    text = re.sub(r"(?is)<br\s*/?>", "\n", text)
    text = re.sub(r"(?is)</(p|div|li|tr|h[1-6])>", "\n", text)
    text = re.sub(r"(?is)<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_email_body(msg: email.message.Message) -> str:
    """从 MIME 邮件提取可读纯文本正文."""
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            ctype = (part.get_content_type() or "").lower()
            disp = (part.get("Content-Disposition") or "").lower()
            if "attachment" in disp:
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            decoded = _decode_bytes(payload, part.get_content_charset())
            if ctype == "text/plain":
                plain_parts.append(decoded)
            elif ctype == "text/html":
                html_parts.append(_strip_html(decoded))
    else:
        payload = msg.get_payload(decode=True)
        if isinstance(payload, bytes):
            decoded = _decode_bytes(payload, msg.get_content_charset())
        else:
            decoded = str(msg.get_payload() or "")
        if (msg.get_content_type() or "").lower() == "text/html":
            html_parts.append(_strip_html(decoded))
        else:
            plain_parts.append(decoded)

    combined = "\n".join(p.strip() for p in plain_parts if p.strip())
    if not combined:
        combined = "\n".join(h.strip() for h in html_parts if h.strip())
    return combined.strip()


def extract_otp_code(
    subject: str,
    body: str,
    min_len: int = 4,
    max_len: int = 8,
) -> Optional[str]:
    """从邮件标题/正文中精准提取数字验证码，优先匹配 6 位数字与关键词邻近的数字."""
    text = f"{subject or ''}\n{body or ''}"
    if not text.strip():
        return None

    # 清除 URL、CSS 颜色值及 @用户名 句柄（如 @nova332816）中的干扰数字
    cleaned = re.sub(r"https?://\S+", " ", text)
    cleaned = re.sub(r"#[0-9a-fA-F]{6}\b", " ", cleaned)
    cleaned = re.sub(r"@[A-Za-z0-9_.-]+", " ", cleaned)

    # 1) 关键词后紧跟验证码: "verification code: 123456" / "验证码：123456"
    kw_after = re.compile(
        rf"(?is)(?:验证码|校验码|动态码|确认码|verification\s*code|security\s*code|one[-\s]*time\s*code|passcode|otp|6[-\s]*digit\s*code|6\s*位验证码|code\s*(?:is|:|：))"
        rf"[^\d\n]{{0,32}}?(\d{{{min_len},{max_len}}})\b"
    )
    matches = [m.group(1) for m in kw_after.finditer(cleaned)]
    for length_pref in (6, 4, 5, 8, 7):
        for cand in matches:
            if len(cand) == length_pref:
                return cand
    if matches:
        return matches[0]

    # 2) 数字后紧跟提示词: "123456 is your verification code" / "481374 是你的 6 位验证码"
    kw_before = re.compile(
        rf"(?is)\b(\d{{{min_len},{max_len}}})\b[^\n]{{0,24}}?(?:is\s+your\s+(?:tiktok\s+)?(?:6[-\s]*digit|verification|security|login|sign[- ]?up)?\s*code|为您的|是你的|是您的|验证码)"
    )
    matches_b = [m.group(1) for m in kw_before.finditer(cleaned)]
    for length_pref in (6, 4, 5, 8, 7):
        for cand in matches_b:
            if len(cand) == length_pref:
                return cand
    if matches_b:
        return matches_b[0]

    # 3) 邮件中带有明确验证码语义时（排除普通动态通知中的杂项 6 位数字），兜底匹配独立 6 位数字
    has_ctx = bool(
        re.search(r"(?is)(verification|verify|passcode|otp|6[-\s]*digit|验证码|校验码|动态码|确认码)", cleaned)
    )
    if has_ctx and min_len <= 6 <= max_len:
        six_digits = re.findall(r"(?<!\d)(\d{6})(?!\d)", cleaned)
        for cand in six_digits:
            if not re.match(r"^(?:19|20)\d{2}(?:0[1-9]|1[0-2])$", cand):
                return cand
    return None


def _resolve_imap_host(cfg: dict[str, Any]) -> str:
    host = str(cfg.get("imap_host") or "").strip()
    if host:
        return host
    addr = str(cfg.get("email") or "").strip()
    if "@" in addr:
        return f"mail.{addr.split('@', 1)[1]}"
    return ""


def _build_imap_attempts(cfg: dict[str, Any]) -> list[tuple[str, str, int]]:
    host = _resolve_imap_host(cfg)
    if not host:
        raise MailClientError("未配置 IMAP 服务器地址，也无法从邮箱域名推断")

    port = int(cfg.get("imap_port") or 0)
    sec = str(cfg.get("security") or "auto").strip().lower()

    if sec == "ssl":
        return [("ssl", host, port or 993)]
    if sec == "starttls":
        return [("starttls", host, port or 143)]
    if sec == "plain":
        return [("plain", host, port or 143)]

    # auto 模式：按给定端口或标准端口优先安全连接，证书/TLS异常时回退到 143 明文
    if port == 993:
        return [("ssl", host, 993), ("starttls", host, 143), ("plain", host, 143)]
    if port == 143:
        return [("starttls", host, 143), ("plain", host, 143), ("ssl", host, 993)]
    if port > 0:
        return [("ssl", host, port), ("starttls", host, port), ("plain", host, port)]
    return [("ssl", host, 993), ("starttls", host, 143), ("plain", host, 143)]


def _safe_ssl_context() -> ssl.SSLContext:
    """构造兼容性 SSL 上下文：优先系统证书库，若 Windows 证书存储损坏则回退到 certifi 或宽松 TLS."""
    try:
        return ssl.create_default_context()
    except ssl.SSLError:
        try:
            import certifi  # type: ignore
            return ssl.create_default_context(cafile=certifi.where())
        except Exception:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            return ctx


def _try_one_imap(
    mode: str,
    host: str,
    port: int,
    username: str,
    password: str,
    timeout: float,
) -> tuple[imaplib.IMAP4, str]:
    client: Optional[imaplib.IMAP4] = None
    try:
        if mode == "ssl":
            ctx = _safe_ssl_context()
            try:
                client = imaplib.IMAP4_SSL(host, port, ssl_context=ctx, timeout=timeout)
            except TypeError:
                client = imaplib.IMAP4_SSL(host, port, timeout=timeout)
            proto = "imap_ssl"
        elif mode == "starttls":
            client = imaplib.IMAP4(host, port, timeout=timeout)
            ctx = _safe_ssl_context()
            client.starttls(ssl_context=ctx)
            proto = "imap_starttls"
        else:
            client = imaplib.IMAP4(host, port, timeout=timeout)
            proto = "imap_plain"

        typ, _ = client.login(username, password)
        if typ != "OK":
            raise MailClientError(f"IMAP login 返回 {typ}")
        return client, proto
    except Exception:
        if client is not None:
            try:
                client.shutdown()
            except Exception:
                pass
        raise


def connect_imap(cfg: dict[str, Any], timeout: float = 15.0) -> tuple[imaplib.IMAP4, str]:
    """按配置或 auto 探测链建立已认证的 IMAP 连接."""
    username = str(cfg.get("username") or cfg.get("email") or "").strip()
    password = str(cfg.get("password") or "")
    if not username or not password:
        raise MailClientError("邮箱账号或密码为空")

    attempts = _build_imap_attempts(cfg)
    errors: list[str] = []
    for mode, host, port in attempts:
        try:
            return _try_one_imap(mode, host, port, username, password, timeout)
        except Exception as exc:
            err_msg = str(exc).replace("\n", " ").strip()
            errors.append(f"{mode}:{host}:{port} -> {err_msg}")
            # 明确的密码错误且未提示 LOGINDISABLED，可直接终止避免重复撞库
            low = err_msg.lower()
            if "authenticationfailed" in low and "logindisabled" not in low:
                break

    raise MailClientError("IMAP 连接/认证失败: " + " | ".join(errors))


def _connect_pop3(cfg: dict[str, Any], timeout: float = 15.0) -> tuple[poplib.POP3, str]:
    host = str(cfg.get("pop3_host") or _resolve_imap_host(cfg)).strip()
    username = str(cfg.get("username") or cfg.get("email") or "").strip()
    password = str(cfg.get("password") or "")
    pop3_port = int(cfg.get("pop3_port") or 110)
    if not host or not username or not password:
        raise MailClientError("POP3 参数不完整")
    pop = poplib.POP3(host, pop3_port, timeout=timeout)
    try:
        pop.user(username)
        pop.pass_(password)
        return pop, "pop3_plain"
    except Exception:
        try:
            pop.quit()
        except Exception:
            pass
        raise


def _close_imap(client: Optional[imaplib.IMAP4]) -> None:
    if client is None:
        return
    try:
        client.close()
    except Exception:
        pass
    try:
        client.logout()
    except Exception:
        pass


def test_mail_connection(cfg: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    """同步检测邮箱连通性、可用协议及收件箱邮件数量."""
    t0 = time.monotonic()
    sec = str(cfg.get("security") or "auto").strip().lower()
    client: Optional[imaplib.IMAP4] = None
    try:
        client, proto = connect_imap(cfg, timeout=timeout)
        typ, data = client.select("INBOX", readonly=True)
        if typ != "OK":
            raise MailClientError(f"SELECT INBOX 失败: {typ}")
        count = int(data[0]) if data and data[0] else 0
        return {
            "ok": True,
            "protocol": proto,
            "inbox_count": count,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "error": "",
        }
    except Exception as imap_exc:
        if sec in ("auto", "pop3"):
            try:
                pop, proto = _connect_pop3(cfg, timeout=timeout)
                try:
                    count, _ = pop.stat()
                finally:
                    pop.quit()
                return {
                    "ok": True,
                    "protocol": proto,
                    "inbox_count": int(count),
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "error": "",
                    "note": f"IMAP 不可用，已回退到 POP3 ({imap_exc})",
                }
            except Exception as pop_exc:
                return {
                    "ok": False,
                    "protocol": "",
                    "inbox_count": 0,
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "error": f"{imap_exc} | POP3: {pop_exc}",
                }
        return {
            "ok": False,
            "protocol": "",
            "inbox_count": 0,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "error": str(imap_exc),
        }
    finally:
        _close_imap(client)


def snapshot_uids(cfg: dict[str, Any], timeout: float = 15.0) -> set[str]:
    """记录当前 INBOX 已有邮件的 UID 集合，避免将历史邮件误认为新验证码."""
    client: Optional[imaplib.IMAP4] = None
    try:
        client, _ = connect_imap(cfg, timeout=timeout)
        typ, _ = client.select("INBOX", readonly=True)
        if typ != "OK":
            return set()
        typ, data = client.uid("SEARCH", None, "ALL")
        if typ != "OK" or not data or not data[0]:
            return set()
        raw_ids = data[0].decode("ascii", errors="ignore").split()
        return set(raw_ids)
    except Exception as exc:
        log.debug("snapshot_uids failed: %s", exc)
        return set()
    finally:
        _close_imap(client)


def _msg_timestamp(msg: email.message.Message) -> float:
    date_hdr = msg.get("Date")
    if not date_hdr:
        return 0.0
    try:
        dt = parsedate_to_datetime(date_hdr)
        return dt.timestamp()
    except Exception:
        return 0.0


def _recipient_matches(msg: email.message.Message, target_email: str) -> bool:
    if not target_email:
        return True
    needle = target_email.strip().lower()
    headers = [
        _decode_header_str(msg.get("Delivered-To")),
        _decode_header_str(msg.get("X-Original-To")),
        _decode_header_str(msg.get("To")),
        _decode_header_str(msg.get("Cc")),
    ]
    joined = " ".join(headers).lower()
    return needle in joined


def _scan_once_for_otp(
    cfg: dict[str, Any],
    *,
    target_email: str = "",
    after_ts: float = 0.0,
    existing_uids: Optional[set[str]] = None,
    sender_keywords: tuple[str, ...] = DEFAULT_SENDER_KEYWORDS,
    timeout: float = 15.0,
    progress_out: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    client: Optional[imaplib.IMAP4] = None
    try:
        client, proto = connect_imap(cfg, timeout=timeout)
        typ, _ = client.select("INBOX", readonly=True)
        if typ != "OK":
            return None
        typ, data = client.uid("SEARCH", None, "ALL")
        if typ != "OK" or not data or not data[0]:
            if progress_out is not None:
                progress_out.update({"protocol": proto, "inbox_count": 0, "new_count": 0})
            return None
        all_uids = data[0].decode("ascii", errors="ignore").split()
        if existing_uids is not None:
            candidate_uids = [u for u in all_uids if u not in existing_uids]
        else:
            candidate_uids = all_uids[-15:]

        if progress_out is not None:
            progress_out.update({
                "protocol": proto,
                "inbox_count": len(all_uids),
                "new_count": len(candidate_uids),
            })

        # 最新邮件优先检查
        mailbox_email = str(cfg.get("email") or "").strip().lower()
        target_clean = (target_email or "").strip().lower()
        # 当使用 +别名 或 通配符域名别名（注册地址 != 收件箱本身）时，严格按 To/Delivered-To 匹配防串号
        filter_by_recipient = bool(target_clean) and (
            "+" in target_clean or (mailbox_email and target_clean != mailbox_email)
        )
        for uid in reversed(candidate_uids[-20:]):
            typ, fetched = client.uid("FETCH", uid, "(RFC822)")
            if typ != "OK" or not fetched:
                continue
            raw_bytes: Optional[bytes] = None
            for item in fetched:
                if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
                    raw_bytes = bytes(item[1])
                    break
            if not raw_bytes:
                continue
            msg = email.message_from_bytes(raw_bytes)
            msg_ts = _msg_timestamp(msg)
            # 若已传入启动前 UID 快照，则所有新增 UID 均视为任务启动后新邮件，避免邮局与本机时差导致误过滤
            if existing_uids is None and after_ts and msg_ts and msg_ts < (after_ts - 90.0):
                continue

            if filter_by_recipient and not _recipient_matches(msg, target_clean):
                continue

            subject = _decode_header_str(msg.get("Subject"))
            sender = _decode_header_str(msg.get("From"))
            recipient = _decode_header_str(msg.get("Delivered-To") or msg.get("To"))
            body = extract_email_body(msg)

            haystack = f"{sender}\n{subject}\n{body}".lower()
            if sender_keywords and not any(kw in haystack for kw in sender_keywords):
                continue

            code = extract_otp_code(subject, body)
            if code:
                return {
                    "code": code,
                    "uid": uid,
                    "protocol": proto,
                    "subject": subject,
                    "from": sender,
                    "to": recipient,
                    "ts": msg_ts,
                }
        return None
    finally:
        _close_imap(client)


async def async_test_mail_connection(cfg: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    return await asyncio.to_thread(test_mail_connection, cfg, timeout)


async def async_snapshot_uids(cfg: dict[str, Any], timeout: float = 15.0) -> set[str]:
    return await asyncio.to_thread(snapshot_uids, cfg, timeout)


async def poll_verification_code(
    cfg: dict[str, Any],
    *,
    target_email: str = "",
    after_ts: float = 0.0,
    existing_uids: Optional[set[str]] = None,
    timeout_sec: float = 120.0,
    poll_interval: float = 3.0,
    sender_keywords: tuple[str, ...] = DEFAULT_SENDER_KEYWORDS,
    stop_event: Optional[asyncio.Event] = None,
    on_progress: Optional[Any] = None,
) -> Optional[dict[str, Any]]:
    """异步轮询邮箱直至提取到目标验证码或超时/停止."""
    start_t = time.monotonic()
    deadline = start_t + max(5.0, float(timeout_sec))
    last_report = 0.0
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return None
        stats: dict[str, Any] = {}
        try:
            hit = await asyncio.to_thread(
                _scan_once_for_otp,
                cfg,
                target_email=target_email,
                after_ts=after_ts,
                existing_uids=existing_uids,
                sender_keywords=sender_keywords,
                progress_out=stats,
            )
            if hit:
                return hit
            now_t = time.monotonic()
            if on_progress is not None and (now_t - last_report >= 9.0 or last_report == 0.0):
                last_report = now_t
                stats["elapsed_sec"] = int(now_t - start_t)
                stats["timeout_sec"] = int(timeout_sec)
                try:
                    on_progress(stats)
                except Exception:
                    pass
        except Exception as exc:
            log.warning("poll_verification_code 轮询异常: %s", exc)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        wait_sec = min(float(poll_interval), remaining)
        if stop_event is not None:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=wait_sec)
                return None
            except asyncio.TimeoutError:
                pass
        else:
            await asyncio.sleep(wait_sec)
    return None
