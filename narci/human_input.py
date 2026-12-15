"""拟人化行为输入引擎：高斯抖动点击、变速随机滑动、长尾停留分布与可中断等待。

跨端兼容 Android ADB / 免 ADB 伴侣 APK / iOS WDA（均通过 adb 控制面抽象调用）。
"""
from __future__ import annotations

import asyncio
import contextlib
import random
from typing import Optional

from . import adb


def _clamp(val: int, lo: int, hi: int) -> int:
    if hi < lo:
        return lo
    return max(lo, min(hi, val))


def jitter_point(
    x: int,
    y: int,
    width: int,
    height: int,
    radius_pct: float = 0.015,
    bounds: Optional[tuple[int, int, int, int]] = None,
) -> tuple[int, int]:
    """在目标坐标周边施加高斯微偏移，严格限制在控件中心安全区与屏幕边界内。"""
    w = max(int(width or 0), 100)
    h = max(int(height or 0), 100)

    if bounds and len(bounds) == 4:
        bx1, by1, bx2, by2 = map(int, bounds)
        bw = max(bx2 - bx1, 2)
        bh = max(by2 - by1, 2)
        # 取控件中心 60% 安全区，避免误点边框
        margin_x = max(1, int(bw * 0.2))
        margin_y = max(1, int(bh * 0.2))
        safe_x1 = bx1 + margin_x if bw > 6 else bx1
        safe_x2 = bx2 - margin_x if bw > 6 else bx2
        safe_y1 = by1 + margin_y if bh > 6 else by1
        safe_y2 = by2 - margin_y if bh > 6 else by2
        sigma_x = max(1.0, (safe_x2 - safe_x1) / 3.0)
        sigma_y = max(1.0, (safe_y2 - safe_y1) / 3.0)
        tx = int(round(random.gauss(x, sigma_x)))
        ty = int(round(random.gauss(y, sigma_y)))
        tx = _clamp(tx, safe_x1, safe_x2)
        ty = _clamp(ty, safe_y1, safe_y2)
    else:
        radius = max(2.0, min(w, h) * max(0.0, float(radius_pct)))
        sigma = max(1.0, radius / 2.5)
        dx = random.gauss(0.0, sigma)
        dy = random.gauss(0.0, sigma)
        dx = max(-radius, min(radius, dx))
        dy = max(-radius, min(radius, dy))
        tx = int(round(x + dx))
        ty = int(round(y + dy))

    return _clamp(tx, 4, max(4, w - 4)), _clamp(ty, 4, max(4, h - 4))


def sample_watch_seconds(stage_cfg: Optional[dict] = None) -> float:
    """长尾混合停留时长模型（跳过段 ~30% / 常规段 ~55% / 深度停留段 ~15%）。"""
    cfg = stage_cfg or {}
    skip_lo = float(cfg.get("skip_min", 2.5))
    skip_hi = max(skip_lo, float(cfg.get("skip_max", 5.5)))
    norm_lo = float(cfg.get("normal_min", 8.0))
    norm_hi = max(norm_lo, float(cfg.get("normal_max", 22.0)))
    deep_lo = float(cfg.get("deep_min", 25.0))
    deep_hi = max(deep_lo, float(cfg.get("deep_max", 48.0)))

    r = random.random()
    if r < 0.30:
        sec = random.uniform(skip_lo, skip_hi)
    elif r < 0.85:
        sec = random.uniform(norm_lo, norm_hi)
    else:
        sec = random.uniform(deep_lo, deep_hi)
    return round(sec, 2)


async def human_tap(
    serial: str,
    x: int,
    y: int,
    size: tuple[int, int],
    bounds: Optional[tuple[int, int, int, int]] = None,
    radius_pct: float = 0.015,
) -> tuple[int, int]:
    """唤醒守卫 + 高斯安全区点击，返回实际落点 (tx, ty)。"""
    with contextlib.suppress(Exception):
        await adb.ensure_awake(serial)
    w, h = size if size and size[0] > 0 and size[1] > 0 else (1080, 1920)
    tx, ty = jitter_point(x, y, w, h, radius_pct=radius_pct, bounds=bounds)
    await adb.input_tap(serial, tx, ty)
    return tx, ty


async def human_double_tap(
    serial: str,
    x: int,
    y: int,
    size: tuple[int, int],
    radius_pct: float = 0.02,
) -> tuple[int, int]:
    """拟人化双击（视频双击点赞，间隔 70~130ms，微偏移 2~6px）。"""
    with contextlib.suppress(Exception):
        await adb.ensure_awake(serial)
    w, h = size if size and size[0] > 0 and size[1] > 0 else (1080, 1920)
    tx1, ty1 = jitter_point(x, y, w, h, radius_pct=radius_pct)
    await adb.input_tap(serial, tx1, ty1)
    await asyncio.sleep(random.uniform(0.07, 0.13))
    dx = random.choice([-1, 1]) * random.randint(2, 6)
    dy = random.choice([-1, 1]) * random.randint(2, 6)
    tx2 = _clamp(tx1 + dx, 4, max(4, w - 4))
    ty2 = _clamp(ty1 + dy, 4, max(4, h - 4))
    await adb.input_tap(serial, tx2, ty2)
    return tx2, ty2


async def human_tap_pct(
    serial: str,
    x_pct: float,
    y_pct: float,
    size: tuple[int, int],
    radius_pct: float = 0.015,
) -> tuple[int, int]:
    """基于屏幕归一化比例的拟人化点击。"""
    w, h = size if size and size[0] > 0 and size[1] > 0 else (1080, 1920)
    x = int(round(float(x_pct) * w))
    y = int(round(float(y_pct) * h))
    return await human_tap(serial, x, y, (w, h), radius_pct=radius_pct)


async def human_swipe_feed(
    serial: str,
    size: tuple[int, int],
    direction: str = "up",
    feed_area: Optional[dict] = None,
) -> dict:
    """模拟真人刷信息流滑动：随机起终点 + 轻微横向弧度偏移 + 变速耗时。"""
    with contextlib.suppress(Exception):
        await adb.ensure_awake(serial)
    w, h = size if size and size[0] > 0 and size[1] > 0 else (1080, 1920)
    area = feed_area or {}
    x1_lo = float(area.get("x1_min", 0.40))
    x1_hi = float(area.get("x1_max", 0.65))
    y_bot_lo = float(area.get("y1_min", 0.72))
    y_bot_hi = float(area.get("y1_max", 0.85))
    y_top_lo = float(area.get("y2_min", 0.18))
    y_top_hi = float(area.get("y2_max", 0.32))

    x1_pct = random.uniform(x1_lo, x1_hi)
    drift = random.uniform(-0.06, 0.06)
    x2_pct = max(0.15, min(0.85, x1_pct + drift))

    if direction == "down":
        # 回看上一条：从上往下滑
        y1_pct = random.uniform(y_top_lo, y_top_hi)
        y2_pct = random.uniform(y_bot_lo, y_bot_hi)
    else:
        y1_pct = random.uniform(y_bot_lo, y_bot_hi)
        y2_pct = random.uniform(y_top_lo, y_top_hi)

    x1 = _clamp(int(round(x1_pct * w)), 4, max(4, w - 4))
    y1 = _clamp(int(round(y1_pct * h)), 4, max(4, h - 4))
    x2 = _clamp(int(round(x2_pct * w)), 4, max(4, w - 4))
    y2 = _clamp(int(round(y2_pct * h)), 4, max(4, h - 4))
    duration_ms = random.randint(190, 460)
    await adb.input_swipe(serial, x1, y1, x2, y2, duration_ms)
    return {
        "from": (x1, y1),
        "to": (x2, y2),
        "duration_ms": duration_ms,
        "direction": direction,
    }


async def human_sleep(
    seconds: float,
    jitter_ratio: float = 0.2,
    stop_event: Optional[asyncio.Event] = None,
) -> float:
    """带随机抖动且支持 stop_event 立即中断的等待，返回实际等待秒数。"""
    base = max(0.0, float(seconds))
    if base <= 0.0:
        return 0.0
    ratio = max(0.0, min(0.8, float(jitter_ratio)))
    lo = base * (1.0 - ratio)
    hi = base * (1.0 + ratio)
    actual = max(0.05, random.uniform(lo, hi))
    if stop_event is None:
        await asyncio.sleep(actual)
        return round(actual, 3)
    if stop_event.is_set():
        return 0.0
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=actual)
    except asyncio.TimeoutError:
        pass
    return round(max(0.0, loop.time() - t0), 3)
