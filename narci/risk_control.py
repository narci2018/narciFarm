"""风控感知模块：在分发/养号/场景执行过程中监控风控信号。

功能：
- 全局风控状态跟踪（每个设备独立，支持持久化与人工接管解锁）
- 风控事件记录与告警
- 自动暂停受影响的设备/任务
- Webhook 通知（企业微信 / 钉钉 / 飞书 / 通用）
"""
import contextlib
import json
import time
from typing import Optional

import httpx

from . import db
from .events import bus


# 风控状态缓存
_risk_state: dict[str, dict] = {}  # serial -> {risk, since, reason, screenshot, cooldown_sec, require_manual}


def _persist_risk_states() -> None:
    """将活跃风控状态持久化到 settings 表，避免服务重启后丢失人工锁定。"""
    with contextlib.suppress(Exception):
        active = {k: v for k, v in _risk_state.items() if v.get("risk")}
        db.set_setting("risk_states_json", json.dumps(active, ensure_ascii=False))


def load_persisted_risk_states() -> int:
    """从数据库恢复持久化的风控状态，返回加载条目数。"""
    try:
        raw = db.get_setting("risk_states_json", "")
        if not raw:
            return 0
        data = json.loads(raw)
        if not isinstance(data, dict):
            return 0
        count = 0
        for serial, st in data.items():
            if isinstance(st, dict) and st.get("risk"):
                _risk_state[serial] = {
                    "risk": True,
                    "since": float(st.get("since") or time.time()),
                    "reason": str(st.get("reason") or ""),
                    "screenshot": str(st.get("screenshot") or ""),
                    "cooldown_sec": int(st.get("cooldown_sec") or 1800),
                    "require_manual": bool(st.get("require_manual", False)),
                }
                count += 1
        return count
    except Exception:
        return 0


def is_at_risk(serial: str) -> bool:
    """检查设备是否处于风控状态。require_manual=True 时不自动过期，需人工解除。"""
    state = _risk_state.get(serial)
    if not state:
        return False
    if not state.get("risk", False):
        return False
    if not state.get("require_manual", False):
        cooldown = int(state.get("cooldown_sec") or 1800)
        if state.get("since") and time.time() - state["since"] > cooldown:
            clear_risk(serial)
            return False
    return True


def set_risk(
    serial: str,
    reason: str = "",
    screenshot: str = "",
    cooldown_sec: int = 1800,
    require_manual: bool = False,
) -> None:
    """标记设备进入风控状态并写入告警表。"""
    _risk_state[serial] = {
        "risk": True,
        "since": time.time(),
        "reason": reason,
        "screenshot": screenshot,
        "cooldown_sec": int(cooldown_sec),
        "require_manual": bool(require_manual),
    }
    bus.warn(f"风控标记: [{serial}] 原因: {reason}")
    try:
        db.create_alert(serial, "warn", "risk", f"风控检测: {reason}")
    except Exception:
        pass
    _persist_risk_states()


def clear_risk(serial: str) -> None:
    """解除设备风控状态。"""
    if serial in _risk_state:
        _risk_state[serial] = {
            "risk": False,
            "since": 0,
            "reason": "",
            "screenshot": "",
            "cooldown_sec": 1800,
            "require_manual": False,
        }
        bus.info(f"风控解除: [{serial}]")
        _persist_risk_states()


def get_risk_state(serial: str) -> dict:
    """获取设备风控状态详情。"""
    return _risk_state.get(
        serial,
        {
            "risk": False,
            "since": 0,
            "reason": "",
            "screenshot": "",
            "cooldown_sec": 1800,
            "require_manual": False,
        },
    )


def get_all_risk_states() -> dict[str, dict]:
    """获取所有设备的风控状态。"""
    return dict(_risk_state)


def record_risk_event(serial: str, event_type: str, details: dict) -> None:
    """记录风控事件（用于后续分析）。"""
    event = {
        "serial": serial,
        "type": event_type,
        "details": details,
        "ts": time.time(),
    }
    bus.info(f"风控事件: {event}")


async def notify_risk_webhook(serial: str, reason: str, screenshot: str = "") -> bool:
    """通过系统配置的 Webhook 推送风控熔断告警（企业微信/钉钉/飞书/通用）。"""
    try:
        cfg = db.get_webhook()
    except Exception:
        return False
    if not cfg or not cfg.get("enabled") or not cfg.get("url"):
        return False
    url = str(cfg["url"]).strip()
    message = f"[narciFarm 风控告警]\n设备: {serial}\n原因: {reason}"
    if screenshot:
        message += f"\n截图取证: {screenshot}"
    low = url.lower()
    if "qyapi.weixin" in low or "weixin" in low or "dingtalk" in low:
        payload = {"msgtype": "text", "text": {"content": message}}
    elif "feishu" in low or "larksuite" in low:
        payload = {"msgtype": "text", "content": {"text": message}}
    else:
        payload = {"text": message, "serial": serial, "reason": reason, "screenshot": screenshot}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(url, json=payload)
            return resp.status_code < 400
    except Exception as e:
        bus.warn(f"风控 Webhook 发送失败 [{serial}]: {type(e).__name__}: {e}")
        return False
