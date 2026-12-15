"""自动化养号系统全链路测试：DB CRUD / 拟人手势 / 平台Profile / LLM评论与回退 / 三端执行 / 风控熔断 / API。"""
import asyncio
import datetime
import json
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import narci.main as nm
from narci import adb, db, human_input, risk_control, warmup, warmup_profiles


@pytest.fixture()
def isolated_db(tmp_path):
    """隔离数据库并在退出时清理由 test 产生的 risk/warmup 状态。"""
    old_conn = db._conn
    old_busy = warmup.warmup_manager._busy_checker
    db._conn = None
    db.connect(tmp_path / "warmup_test.db")
    risk_control._risk_state.clear()
    warmup.warmup_manager.set_busy_checker(None)
    yield
    asyncio.run(warmup.warmup_manager.stop_all())
    warmup.warmup_manager.set_busy_checker(old_busy)
    risk_control._risk_state.clear()
    if db._conn:
        db._conn.close()
    db._conn = old_conn
    if db._conn is None:
        db.connect()


# ========== 1. DB Schema & CRUD ==========

def test_db_warmup_crud_and_stats(isolated_db):
    plan = db.create_warmup_plan(
        name="抖音养号测试",
        platform="douyin",
        target_json=json.dumps({"mode": "serials", "serials": ["DEV1"]}),
        active_windows_json=json.dumps(warmup_profiles.default_active_windows()),
        stages_json=json.dumps(warmup_profiles.default_stages()),
    )
    assert plan["id"] > 0
    assert plan["platform"] == "douyin"
    assert len(db.list_warmup_plans()) == 1

    db.update_warmup_plan(plan["id"], name="抖音更新名", enabled=0)
    got = db.get_warmup_plan(plan["id"])
    assert got["name"] == "抖音更新名"
    assert got["enabled"] == 0

    st = db.upsert_warmup_device_state(plan["id"], "DEV1", stage="cold_start", status="running", current_action="浏览中")
    assert st["status"] == "running"
    db.upsert_warmup_device_state(plan["id"], "DEV1", status="paused_risk", risk_count=1)
    assert db.get_warmup_device_state(plan["id"], "DEV1")["risk_count"] == 1

    today = time.strftime("%Y-%m-%d")
    cnt = db.inc_warmup_daily_counter(
        plan["id"], "DEV1", today,
        watch_sec=120.5, feed_views=10, like_count=3, favorite_count=1,
        follow_count=1, comment_count=1, profile_visit_count=2, comment_read_count=4,
    )
    assert cnt["feed_views"] == 10
    assert cnt["like_count"] == 3
    assert cnt["watch_sec"] == pytest.approx(120.5)

    stats = db.warmup_daily_stats(plan_id=plan["id"], days=7)
    assert len(stats) == 1
    assert stats[0]["feed_views"] == 10
    assert stats[0]["comment_count"] == 1

    db.add_warmup_log(plan["id"], "DEV1", 1, "like", "ok", "视频点赞")
    logs = db.list_warmup_logs(plan_id=plan["id"], serial="DEV1")
    assert len(logs) == 1
    assert logs[0]["action"] == "like"

    db.delete_warmup_plan(plan["id"])
    assert db.get_warmup_plan(plan["id"]) is None
    assert db.list_warmup_device_states(plan_id=plan["id"]) == []


# ========== 2. 拟人手势引擎 ==========

def test_human_input_jitter_and_sample():
    for _ in range(50):
        tx, ty = human_input.jitter_point(500, 800, 1080, 1920, bounds=(400, 700, 600, 900))
        # 安全区为 center 60%: [440..560] x [740..860]
        assert 440 <= tx <= 560
        assert 740 <= ty <= 860

    for _ in range(30):
        tx, ty = human_input.jitter_point(2, 2, 100, 100)
        assert 4 <= tx <= 96
        assert 4 <= ty <= 96

    samples = [human_input.sample_watch_seconds({"skip_min": 2, "skip_max": 4, "normal_min": 8, "normal_max": 12, "deep_min": 20, "deep_max": 30}) for _ in range(100)]
    assert all(2.0 <= s <= 30.0 for s in samples)


def test_human_swipe_and_interruptible_sleep(monkeypatch):
    swipes = []

    async def fake_ensure_awake(serial):
        return None

    async def fake_swipe(serial, x1, y1, x2, y2, duration_ms=300):
        swipes.append((serial, x1, y1, x2, y2, duration_ms))

    monkeypatch.setattr(adb, "ensure_awake", fake_ensure_awake)
    monkeypatch.setattr(adb, "input_swipe", fake_swipe)

    async def _run():
        res_up = await human_input.human_swipe_feed("DEV1", (1080, 1920), direction="up")
        res_dn = await human_input.human_swipe_feed("DEV1", (1080, 1920), direction="down")
        assert res_up["from"][1] > res_up["to"][1]
        assert res_dn["from"][1] < res_dn["to"][1]
        assert 190 <= res_up["duration_ms"] <= 460

        ev = asyncio.Event()
        asyncio.get_running_loop().call_later(0.05, ev.set)
        elapsed = await human_input.human_sleep(5.0, jitter_ratio=0.0, stop_event=ev)
        assert elapsed < 0.5

    asyncio.run(_run())
    assert len(swipes) == 2


# ========== 3. 平台 Profile & 分阶段默认参数 ==========

def test_warmup_profiles_and_merge():
    profs = warmup_profiles.list_profiles()
    assert [p["id"] for p in profs] == ["douyin", "tiktok", "custom"]

    dy = warmup_profiles.get_profile("douyin")
    assert dy["android_package"] == "com.ss.android.ugc.aweme"
    assert dy["ios_bundle_id"] == "com.ss.iphone.ugc.Aweme"

    tk = warmup_profiles.get_profile("tiktok")
    assert tk["android_package"] == "com.zhiliaoapp.musically"
    assert "com.ss.android.ugc.trill" in tk["android_alt_packages"]

    custom = warmup_profiles.get_profile("custom", {"android_package": "com.example.app", "actions": {"like": {"android_pct": [0.88, 0.50]}}})
    assert custom["android_package"] == "com.example.app"
    assert custom["actions"]["like"]["android_pct"] == [0.88, 0.50]

    stages = warmup_profiles.default_stages()
    assert len(stages) == 3
    assert stages[0]["comment_enabled"] is False
    assert stages[1]["comment_enabled"] is True


# ========== 4. 评论生成（模板 + LLM 接口 + 失败回退） ==========

def test_spin_and_llm_comment_with_fallback():
    for _ in range(10):
        s = warmup.spin_template("{很棒|不错}的{kw}分享", keyword="露营")
        assert "露营" in s
        assert "{" not in s and "}" not in s

    # 未启用 LLM -> 直接走模板
    plan_tpl = {
        "platform": "douyin",
        "comments_json": json.dumps(["{真不错|太棒了} {kw}"]),
        "llm_config_json": json.dumps({"enabled": False}),
    }
    txt, src = asyncio.run(warmup.generate_comment(plan_tpl, keyword="烘焙"))
    assert src == "template"
    assert "烘焙" in txt

    # 启用 LLM -> 走 OpenAI 兼容接口
    plan_llm = {
        "platform": "douyin",
        "comments_json": json.dumps(["回退评论"]),
        "llm_config_json": json.dumps({
            "enabled": True,
            "base_url": "https://api.example.com/v1",
            "api_key": "sk-test",
            "model": "gpt-4o-mini",
        }),
    }

    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = {"choices": [{"message": {"content": "“画面太治愈了，细节满满！”"}}]}
    fake_client = AsyncMock()
    fake_client.post = AsyncMock(return_value=fake_resp)
    fake_client.__aenter__ = AsyncMock(return_value=fake_client)
    fake_client.__aexit__ = AsyncMock(return_value=None)

    with patch("narci.warmup.httpx.AsyncClient", return_value=fake_client):
        txt2, src2 = asyncio.run(warmup.generate_comment(plan_llm, keyword="露营"))
        assert src2 == "llm"
        assert txt2 == "画面太治愈了，细节满满！"

        res_test = asyncio.run(warmup.test_llm_config({"base_url": "https://api.example.com/v1", "api_key": "sk-test", "model": "gpt-4o-mini"}))
        assert res_test["ok"] is True
        assert res_test["sample"] == "画面太治愈了，细节满满！"

    # LLM 返回 500 -> 自动平滑回退模板池，不抛异常
    err_resp = MagicMock()
    err_resp.status_code = 500
    err_resp.text = "server error"
    fake_client.post = AsyncMock(return_value=err_resp)
    with patch("narci.warmup.httpx.AsyncClient", return_value=fake_client):
        txt3, src3 = asyncio.run(warmup.generate_comment(plan_llm, keyword="露营"))
        assert src3 == "template"
        assert txt3 == "回退评论"


# ========== 5. 三端（Android ADB / 伴侣 APK / iOS WDA）执行与全部互动 ==========

@pytest.mark.parametrize("serial,expected_pkg", [
    ("ADB_123", "com.ss.android.ugc.aweme"),
    ("apk:mate60", "com.ss.android.ugc.aweme"),
    ("ios:000081010018", "com.ss.iphone.ugc.Aweme"),
])
def test_warmup_session_cross_platform_all_interactions(isolated_db, monkeypatch, serial, expected_pkg):
    stages = [{
        "key": "steady",
        "name": "全互动测试",
        "day_start": 1,
        "day_end": 99,
        "daily_watch_min": 5,
        "session_min": 5,
        "max_views": 3,
        "max_searches": 1,
        "like_rate": 1.0,
        "max_likes": 2,
        "favorite_rate": 1.0,
        "max_favorites": 2,
        "follow_rate": 1.0,
        "max_follows": 2,
        "profile_visit_rate": 1.0,
        "max_profile_visits": 2,
        "comment_read_rate": 1.0,
        "max_comment_reads": 2,
        "comment_enabled": True,
        "comment_rate": 1.0,
        "max_comments": 2,
        "skip_min": 0.05,
        "skip_max": 0.05,
        "normal_min": 0.05,
        "normal_max": 0.05,
        "deep_min": 0.05,
        "deep_max": 0.05,
    }]
    plan = db.create_warmup_plan(
        name=f"跨端测试_{serial}",
        platform="douyin",
        enabled=0,
        target_json=json.dumps({"mode": "serials", "serials": [serial]}),
        stages_json=json.dumps(stages),
        keywords_json=json.dumps(["美食"]),
        comments_json=json.dumps(["拍得真好"]),
    )

    launched, stopped, taps, typed = [], [], [], []

    async def fast_sleep(sec, jitter_ratio=0.2, stop_event=None):
        return 10.0  # 模拟实际观看了 10 秒以快速测试计数

    monkeypatch.setattr(human_input, "human_sleep", fast_sleep)
    monkeypatch.setattr(adb, "list_devices", AsyncMock(return_value=[{"serial": serial, "state": "device"}]))
    monkeypatch.setattr(adb, "ensure_awake", AsyncMock(return_value=None))
    monkeypatch.setattr(adb, "get_screen_size", AsyncMock(return_value=(390, 844) if serial.startswith("ios:") else (1080, 1920)))
    monkeypatch.setattr(adb, "read_battery_health", AsyncMock(return_value={"level": 80, "temp_c": 32.0}))
    monkeypatch.setattr(adb, "launch_app", AsyncMock(side_effect=lambda s, p: launched.append((s, p))))
    monkeypatch.setattr(adb, "stop_app", AsyncMock(side_effect=lambda s, p: stopped.append((s, p))))
    monkeypatch.setattr(adb, "input_tap", AsyncMock(side_effect=lambda s, x, y: taps.append((s, x, y))))
    monkeypatch.setattr(adb, "input_swipe", AsyncMock(return_value=None))
    monkeypatch.setattr(adb, "input_keyevent", AsyncMock(return_value=None))
    monkeypatch.setattr(adb, "input_text_unicode", AsyncMock(side_effect=lambda s, txt: typed.append(txt) or True))
    monkeypatch.setattr(adb, "dump_hierarchy", AsyncMock(return_value=[]))

    async def _run():
        res = await warmup.warmup_manager.start_plan(plan["id"], immediate=True)
        assert serial in res["started"]
        task = warmup.warmup_manager._tasks.get((plan["id"], serial))
        if task:
            await asyncio.wait_for(task, timeout=5.0)

    asyncio.run(_run())

    assert db.get_warmup_plan(plan["id"])["enabled"] == 1
    assert launched == [(serial, expected_pkg)]
    assert stopped == [(serial, expected_pkg)]
    assert len(taps) > 5
    cnt = db.get_warmup_daily_counter(plan["id"], serial)
    assert cnt["feed_views"] == 3
    assert cnt["like_count"] >= 1
    assert cnt["favorite_count"] >= 1
    assert cnt["profile_visit_count"] >= 1
    assert cnt["follow_count"] >= 1
    assert cnt["comment_read_count"] >= 1
    assert cnt["comment_count"] >= 1
    assert db.get_warmup_device_state(plan["id"], serial)["status"] == "done_today"


# ========== 6. 风控熔断 + 人工接管恢复 + 保护守卫 ==========

def test_risk_circuit_breaker_and_manual_takeover(isolated_db, monkeypatch):
    plan = db.create_warmup_plan(
        name="风控熔断测试",
        platform="tiktok",
        target_json=json.dumps({"mode": "serials", "serials": ["RISK_DEV"]}),
        stages_json=json.dumps(warmup_profiles.default_stages()),
    )

    monkeypatch.setattr(adb, "list_devices", AsyncMock(return_value=[{"serial": "RISK_DEV", "state": "device"}]))
    monkeypatch.setattr(adb, "ensure_awake", AsyncMock(return_value=None))
    monkeypatch.setattr(adb, "get_screen_size", AsyncMock(return_value=(1080, 1920)))
    monkeypatch.setattr(adb, "read_battery_health", AsyncMock(return_value={"level": 90, "temp_c": 30.0}))
    monkeypatch.setattr(adb, "launch_app", AsyncMock(return_value=None))
    monkeypatch.setattr(adb, "screenshot_bytes", AsyncMock(return_value=b"\x89PNG\r\n\x1a\nFAKE"))
    monkeypatch.setattr(
        adb, "dump_hierarchy",
        AsyncMock(return_value=[{"text": "Verify to continue", "desc": "", "center": [500, 500]}]),
    )
    monkeypatch.setattr(human_input, "human_sleep", AsyncMock(return_value=0.1))
    tapped = []
    monkeypatch.setattr(adb, "input_tap", AsyncMock(side_effect=lambda s, x, y: tapped.append((x, y))))
    webhook_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(risk_control, "notify_risk_webhook", webhook_mock)

    async def _run():
        await warmup.warmup_manager.start_plan(plan["id"], immediate=True)
        t = warmup.warmup_manager._tasks.get((plan["id"], "RISK_DEV"))
        if t:
            await asyncio.wait_for(t, timeout=5.0)

    asyncio.run(_run())

    # 绝不尝试点击验证码界面，立即熔断
    assert tapped == []
    assert risk_control.is_at_risk("RISK_DEV") is True
    assert risk_control.get_risk_state("RISK_DEV")["require_manual"] is True
    st = db.get_warmup_device_state(plan["id"], "RISK_DEV")
    assert st["status"] == "paused_risk"
    assert "Verify to continue" in st["last_error"]
    assert st["last_risk_screenshot"].endswith(".png")
    assert Path(st["last_risk_screenshot"]).exists()
    Path(st["last_risk_screenshot"]).unlink(missing_ok=True)
    assert webhook_mock.await_count == 1

    # 即使再次 start_plan，也必须跳过风控设备，直到人工接管恢复
    res2 = asyncio.run(warmup.warmup_manager.start_plan(plan["id"], immediate=True))
    assert res2["started"] == []
    assert res2["skipped"] == [{"serial": "RISK_DEV", "reason": "paused_risk"}]

    # 模拟人工接管后解除并恢复（此处让 dump_hierarchy 恢复正常）
    monkeypatch.setattr(adb, "dump_hierarchy", AsyncMock(return_value=[]))
    monkeypatch.setattr(adb, "input_swipe", AsyncMock(return_value=None))
    monkeypatch.setattr(adb, "input_keyevent", AsyncMock(return_value=None))
    monkeypatch.setattr(adb, "input_text_unicode", AsyncMock(return_value=True))
    monkeypatch.setattr(adb, "stop_app", AsyncMock(return_value=None))

    async def _resume():
        await warmup.warmup_manager.resume_device(plan["id"], "RISK_DEV", clear_risk=True)
        t = warmup.warmup_manager._tasks.get((plan["id"], "RISK_DEV"))
        if t:
            t.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t

    asyncio.run(_resume())
    assert risk_control.is_at_risk("RISK_DEV") is False


def test_busy_and_battery_guards_and_risk_persistence(isolated_db, monkeypatch):
    # 验证风控持久化与重启恢复
    risk_control.set_risk("DEV_PERSIST", reason="操作过于频繁", screenshot="/tmp/a.png", require_manual=True)
    risk_control._risk_state.clear()
    loaded = risk_control.load_persisted_risk_states()
    assert loaded == 1
    assert risk_control.is_at_risk("DEV_PERSIST") is True
    risk_control.clear_risk("DEV_PERSIST")

    # 验证投屏占线让步
    plan = db.create_warmup_plan(
        name="守卫测试",
        platform="douyin",
        target_json=json.dumps({"mode": "serials", "serials": ["BUSY_DEV", "HOT_DEV"]}),
        stagger_min_sec=0,
        stagger_max_sec=0,
        temp_max=40.0,
    )
    warmup.warmup_manager.set_busy_checker(lambda s: "实时投屏中" if s == "BUSY_DEV" else None)
    monkeypatch.setattr(adb, "list_devices", AsyncMock(return_value=[
        {"serial": "BUSY_DEV", "state": "device"},
        {"serial": "HOT_DEV", "state": "device"},
    ]))
    monkeypatch.setattr(adb, "read_battery_health", AsyncMock(return_value={"level": 50, "temp_c": 44.5}))
    launch_mock = AsyncMock()
    monkeypatch.setattr(adb, "launch_app", launch_mock)

    async def _run():
        await warmup.warmup_manager.start_plan(plan["id"], immediate=True)
        for s in ("BUSY_DEV", "HOT_DEV"):
            t = warmup.warmup_manager._tasks.get((plan["id"], s))
            if t:
                await asyncio.wait_for(t, timeout=5.0)

    try:
        asyncio.run(_run())
    finally:
        warmup.warmup_manager.set_busy_checker(None)

    assert launch_mock.await_count == 0
    assert "设备忙" in db.get_warmup_device_state(plan["id"], "BUSY_DEV")["current_action"]
    assert "温度过高" in db.get_warmup_device_state(plan["id"], "HOT_DEV")["current_action"]


# ========== 7. REST API 集成测试 ==========

def test_warmup_rest_api_lifecycle(monkeypatch):
    with TestClient(nm.app) as tc:
        r_login = tc.post("/api/login", json={"username": "admin", "password": "admin"})
        assert r_login.status_code == 200
        headers = {"Authorization": "Bearer " + r_login.json()["token"]}

        r_prof = tc.get("/api/warmup/profiles", headers=headers)
        assert r_prof.status_code == 200
        assert [p["id"] for p in r_prof.json()] == ["douyin", "tiktok", "custom"]

        r_defs = tc.get("/api/warmup/defaults?platform=tiktok", headers=headers)
        assert r_defs.status_code == 200
        assert r_defs.json()["platform"] == "tiktok"

        r_create = tc.post("/api/warmup/plans", headers=headers, json={
            "name": "API测试养号",
            "platform": "douyin",
            "target": {"mode": "serials", "serials": ["API_DEV"]},
            "llm_config": {"enabled": False, "api_key": "sk-secret-keep-private"},
        })
        assert r_create.status_code == 200
        pid = r_create.json()["plan"]["id"]

        r_status = tc.get("/api/warmup/status", headers=headers)
        assert r_status.status_code == 200
        assert any(p["id"] == pid for p in r_status.json()["plans"])

        # 导出应自动脱敏 api_key
        r_exp = tc.get(f"/api/warmup/plans/{pid}/export", headers=headers)
        assert r_exp.status_code == 200
        assert r_exp.json()["llm_config"]["api_key"] == ""

        # 导入方案
        r_imp = tc.post("/api/warmup/plans/import", headers=headers, json={**r_exp.json(), "name": "导入测试方案"})
        assert r_imp.status_code == 200
        pid2 = r_imp.json()["plan"]["id"]

        r_pause = tc.post(f"/api/warmup/plans/{pid}/pause", headers=headers, json={})
        assert r_pause.status_code == 200

        r_reset = tc.post("/api/warmup/devices/API_DEV/reset_stage", headers=headers, json={"plan_id": pid, "day_index": 5})
        assert r_reset.status_code == 200
        assert r_reset.json()["state"]["stage"] == "growing"

        assert tc.get(f"/api/warmup/logs?plan_id={pid}", headers=headers).status_code == 200
        assert tc.get(f"/api/warmup/stats?plan_id={pid}", headers=headers).status_code == 200

        # 清理创建的测试方案
        assert tc.delete(f"/api/warmup/plans/{pid}", headers=headers).status_code == 200
        assert tc.delete(f"/api/warmup/plans/{pid2}", headers=headers).status_code == 200

        # 预设模板列表与一键套用接口
        r_pre = tc.get("/api/warmup/presets", headers=headers)
        assert r_pre.status_code == 200
        assert len(r_pre.json()) == 9

        r_apply = tc.post("/api/warmup/presets/douyin_newbie_cold/apply", headers=headers, json={})
        assert r_apply.status_code == 200
        pid3 = r_apply.json()["plan"]["id"]
        assert r_apply.json()["plan"]["enabled"] == 0
        assert tc.delete(f"/api/warmup/plans/{pid3}", headers=headers).status_code == 200

        r_404 = tc.post("/api/warmup/presets/nonexistent_tpl/apply", headers=headers, json={})
        assert r_404.status_code == 404


def test_warmup_presets_and_idempotent_seeding(isolated_db):
    presets = warmup_profiles.list_preset_templates()
    assert len(presets) == 9
    assert {p["platform"] for p in presets} == {"douyin", "tiktok", "custom"}

    dy_prof = warmup_profiles.get_profile("douyin")
    assert "com.ss.android.ugc.live" in dy_prof["android_alt_packages"]
    assert "com.ss.android.yumme.video" in dy_prof["android_alt_packages"]

    for pid, pkg in (
        ("custom_xhs_template", "com.xingin.xhs"),
        ("custom_douyin_huoshan", "com.ss.android.ugc.live"),
        ("custom_douyin_jingxuan", "com.ss.android.yumme.video"),
        ("custom_kuaishou", "com.smile.gifmaker"),
    ):
        tpl = warmup_profiles.get_preset_template(pid)
        assert tpl is not None
        assert tpl["profile_override"]["android_package"] == pkg

    assert warmup_profiles.get_preset_template("custom_kuaishou")["profile_override"]["actions"]["like"]["android_pct"]

    seeded = warmup.ensure_default_presets()
    assert len(seeded) == 9
    assert all(p["enabled"] == 0 for p in seeded)

    # 删除其中一个后再次调用 ensure_default_presets 也不会重复补回或污染用户改动
    db.delete_warmup_plan(seeded[0]["id"])
    assert warmup.ensure_default_presets() == []
    assert len(db.list_warmup_plans()) == 8

    # 模拟从旧版 6 模板数据库升级：仅增量补充新增的 3 个模板（火山版/抖音精选/快手）
    for p in db.list_warmup_plans():
        db.delete_warmup_plan(p["id"])
    db.set_setting("warmup_seeded_preset_ids", "")
    db.set_setting("warmup_presets_seeded", "1")
    upgraded = warmup.ensure_default_presets()
    assert len(upgraded) == 3
    assert {p["name"] for p in upgraded} == {
        "抖音火山版 · 自动养号模板",
        "抖音精选 · 自动养号模板",
        "快手 · 自动养号模板",
    }
    assert warmup.ensure_default_presets() == []

    # 通过预设克隆创建同名方案会自动重命名不冲突
    dup = warmup.create_plan_from_preset("custom_kuaishou")
    assert "#2" in dup["name"]


def test_adb_launch_app_resolution_and_missing_pkg(monkeypatch):
    calls = []

    async def fake_resolve(serial, pkg):
        if pkg == "com.zhiliaoapp.musically":
            return "com.zhiliaoapp.musically/com.ss.android.ugc.aweme.splash.SplashActivity"
        raise adb.AdbError(f"未找到启动 Activity: {pkg}")

    async def fake_run_ok(args, timeout=20, device=None):
        calls.append(("run_ok", device, args))
        return b"Starting: Intent"

    async def fake_shell(serial, cmd, timeout=20):
        calls.append(("shell", serial, cmd))
        return 1, ""

    monkeypatch.setattr(adb, "resolve_launch_activity", fake_resolve)
    monkeypatch.setattr(adb, "_run_ok", fake_run_ok)
    monkeypatch.setattr(adb, "shell", fake_shell)

    # 1) 正常解析主 Activity 并精确 am start -n 启动
    asyncio.run(adb.launch_app("192.168.11.43:5555", "com.zhiliaoapp.musically"))
    assert calls[-1][0] == "run_ok"
    assert "com.zhiliaoapp.musically/com.ss.android.ugc.aweme.splash.SplashActivity" in " ".join(calls[-1][2])

    # 2) 显式 component 直接 am start -n
    asyncio.run(adb.launch_app("192.168.11.43:5555", "com.xingin.xhs/.index.v2.IndexActivityV2"))
    assert "com.xingin.xhs/.index.v2.IndexActivityV2" in " ".join(calls[-1][2])

    # 3) 未安装的应用报错"设备未安装应用"，绝不再以裸包名调 am start -n
    calls.clear()
    with pytest.raises(adb.AdbError, match="设备未安装应用"):
        asyncio.run(adb.launch_app("192.168.11.43:5555", "com.ss.android.ugc.aweme"))
    assert not any(c[0] == "run_ok" for c in calls)


