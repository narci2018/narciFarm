"""TikTok 自动化注册、IMAP 降级收信与 Human-in-the-loop 人机验证接管测试."""
import asyncio
import email
from email.message import EmailMessage
import imaplib
import ssl
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import narci.main as nm
from narci import adb, db, human_input, mail_client, registrar, risk_control


@pytest.fixture()
def isolated_db(tmp_path):
    old_conn = db._conn
    db._conn = None
    db.connect(tmp_path / "reg_test.db")
    risk_control._risk_state.clear()
    yield
    asyncio.run(registrar.reg_manager.stop_all())
    risk_control._risk_state.clear()
    if db._conn:
        db._conn.close()
    db._conn = old_conn
    if db._conn is None:
        db.connect()


# ========== 1. DB CRUD ==========

def test_db_mail_and_reg_task_crud(isolated_db):
    m1 = db.create_mail_config(
        "user1@example.com",
        "secret123",
        label="测试1号",
        imap_host="mail.example.com",
        security="auto",
    )
    m2 = db.create_mail_config(
        "user2@example.com",
        "secret456",
        label="测试2号",
        security="plain",
    )
    assert m1["id"] > 0
    assert m2["security"] == "plain"
    assert len(db.list_mail_configs()) == 2

    picked = db.pick_mail_config(prefer_unused=True)
    assert picked["id"] == m1["id"]
    db.update_mail_config(m1["id"], used_count=2, last_protocol="imap_plain")
    picked2 = db.pick_mail_config(prefer_unused=True)
    assert picked2["id"] == m2["id"]

    t = db.create_reg_task(
        "192.168.11.50:5555",
        "user1@example.com",
        mail_config_id=m1["id"],
        password="Strong!Password9",
        username="tk_test01",
        birthday="1997-06-15",
        mode="single",
    )
    assert t["status"] == "queued"
    db.update_reg_task(t["id"], status="paused_captcha", detail="滑块暂停")
    assert db.get_reg_task(t["id"])["status"] == "paused_captcha"
    assert len(db.list_reg_tasks(status="paused_captcha")) == 1

    db.delete_reg_task(t["id"])
    assert db.get_reg_task(t["id"]) is None
    db.delete_mail_config(m2["id"])
    assert len(db.list_mail_configs()) == 1


# ========== 2. Mail Client & OTP 提取 ==========

def test_extract_otp_code_variants():
    assert mail_client.extract_otp_code(
        "TikTok verification",
        "Your verification code is 492817. Do not share it. Year 2026.",
    ) == "492817"
    assert mail_client.extract_otp_code(
        "【TikTok】验证码：839201",
        "<html><body><div style='color:#123456'>您的验证码是 <b>839201</b></div><a href='https://tiktok.com/999888'>link</a></body></html>",
    ) == "839201"
    assert mail_client.extract_otp_code(
        "104920 is your verification code",
        "Hi from TikTok",
    ) == "104920"
    assert mail_client.extract_otp_code("Newsletter", "Spring sale #654321 in 2026") is None


def test_imap_auto_fallback_from_ssl_error_to_plain_143(monkeypatch):
    attempts = []

    class FakeSSLFail:
        def __init__(self, host, port, timeout=15):
            attempts.append(("ssl", host, port))
            raise ssl.SSLError("[ASN1: NOT_ENOUGH_DATA] not enough data")

    class FakePlainOrStarttls:
        def __init__(self, host, port, timeout=15):
            self.host = host
            self.port = port
            self.closed = False
            attempts.append(("plain_connect", host, port))

        def starttls(self, ssl_context=None):
            attempts.append(("starttls", self.host, self.port))
            raise ssl.SSLError("[ASN1: NOT_ENOUGH_DATA] not enough data")

        def login(self, user, pwd):
            attempts.append(("login", user, pwd))
            return "OK", [b"Logged in"]

        def shutdown(self):
            self.closed = True

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeSSLFail)
    monkeypatch.setattr(imaplib, "IMAP4", FakePlainOrStarttls)

    client, proto = mail_client.connect_imap({
        "email": "acc@example.com",
        "password": "pw",
        "imap_host": "mail.example.com",
        "security": "auto",
    })
    assert proto == "imap_plain"
    assert isinstance(client, FakePlainOrStarttls)
    assert ("ssl", "mail.example.com", 993) in attempts
    assert ("starttls", "mail.example.com", 143) in attempts


def test_scan_once_for_otp_respects_existing_uids_and_plus_alias(monkeypatch):
    msg_old = EmailMessage()
    msg_old["Subject"] = "TikTok code"
    msg_old["From"] = "no-reply@account.tiktok.com"
    msg_old["To"] = "acc+old@example.com"
    msg_old.set_content("Your verification code is 111111")

    msg_other = EmailMessage()
    msg_other["Subject"] = "TikTok code"
    msg_other["From"] = "no-reply@account.tiktok.com"
    msg_other["Delivered-To"] = "acc+other@example.com"
    msg_other.set_content("Your verification code is 222222")

    msg_target = EmailMessage()
    msg_target["Subject"] = "TikTok 验证码"
    msg_target["From"] = "no-reply@account.tiktok.com"
    msg_target["Delivered-To"] = "acc+target@example.com"
    msg_target.set_content("您的验证码：654987")

    raw_map = {
        "10": msg_old.as_bytes(),
        "11": msg_other.as_bytes(),
        "12": msg_target.as_bytes(),
    }

    class FakeImap:
        def select(self, box, readonly=True):
            return "OK", [b"3"]

        def uid(self, cmd, *args):
            if cmd == "SEARCH":
                return "OK", [b"10 11 12"]
            if cmd == "FETCH":
                uid = str(args[0])
                return "OK", [(b"1 (RFC822)", raw_map[uid])]
            return "NO", []

        def close(self):
            pass

        def logout(self):
            pass

    monkeypatch.setattr(mail_client, "connect_imap", lambda cfg, timeout=15.0: (FakeImap(), "imap_plain"))

    hit = mail_client._scan_once_for_otp(
        {"email": "acc@example.com", "password": "pw"},
        target_email="acc+target@example.com",
        existing_uids={"10"},
    )
    assert hit is not None
    assert hit["code"] == "654987"
    assert hit["uid"] == "12"


# ========== 3. Registrar 生成器与状态机识别 ==========

def test_registrar_generators_and_screen_detection():
    for _ in range(10):
        pwd = registrar.generate_strong_password(14)
        assert len(pwd) == 14
        assert any(c.isupper() for c in pwd)
        assert any(c.islower() for c in pwd)
        assert any(c.isdigit() for c in pwd)
        assert any(c in "!@#$%&*" for c in pwd)

    dob = registrar.generate_adult_dob()
    y, m, d = map(int, dob.split("-"))
    assert 1992 <= y <= 2001 and 1 <= m <= 12 and 1 <= d <= 28

    alias = registrar.derive_plus_alias("tshkj@example.com", "dev01")
    assert alias == "tshkj+dev01@example.com"

    assert registrar.detect_screen_stage([{"text": "登录现有账号"}])["stage"] == "login_landing"
    assert registrar.detect_screen_stage([{"text": "注册或登录"}, {"text": "创建账号"}, {"text": "登录现有账号"}])["stage"] == "create_account_sheet"
    assert registrar.detect_screen_stage([{"text": "欢迎回来"}, {"text": "还没有账号？注册"}])["stage"] == "login_sheet"
    assert registrar.detect_screen_stage([{"text": "注册 TikTok"}, {"text": "使用电子邮箱"}])["stage"] == "method_chooser"
    assert registrar.detect_screen_stage([{"text": "使用手机或邮箱"}])["stage"] == "method_chooser"
    assert registrar.detect_screen_stage([{"text": "你的生日是什么时候"}])["stage"] == "dob_picker"
    assert registrar.detect_screen_stage([{"text": "输入电子邮件地址"}, {"text": "继续"}])["stage"] == "email_entry"
    assert registrar.detect_screen_stage([{"text": "手机"}, {"text": "电子邮箱"}])["stage"] == "email_entry"
    assert registrar.detect_screen_stage([{"text": "拖动滑块完成拼图"}])["stage"] == "captcha"
    assert registrar.detect_screen_stage([{"text": "Drag the slider"}])["stage"] == "captcha"
    assert registrar.detect_screen_stage([{"text": "Verify to continue"}])["stage"] == "captcha"
    assert registrar.detect_screen_stage([{"text": "查看你的邮箱"}, {"text": "重新发送验证码"}])["stage"] == "otp_entry"
    assert registrar.detect_screen_stage([{"text": "输入 6 位验证码"}])["stage"] == "otp_entry"
    assert registrar.detect_screen_stage([{"text": "选择密码"}, {"text": "8-20 个字符"}, {"text": "下一步"}])["stage"] == "password_entry"
    assert registrar.detect_screen_stage([{"text": "创建密码"}])["stage"] == "password_entry"
    assert registrar.detect_screen_stage([{"text": "选择用户名"}, {"text": "下一步"}])["stage"] == "username_entry"
    assert registrar.detect_screen_stage([{"text": "编辑资料"}])["stage"] == "logged_in"


# ========== 4. Human-in-the-loop CAPTCHA 暂停与校验恢复 ==========

def test_registration_pauses_on_captcha_and_resumes_only_after_clear(isolated_db, monkeypatch):
    mc = db.create_mail_config("pool1@example.com", "pw1", imap_host="mail.example.com", security="plain")

    # 屏幕序列（按实机 TikTok 序列）：个人主页 -> 欢迎回来底栏(还没有账号？注册) -> 注册 TikTok(使用电子邮箱) -> 输入电子邮件地址 -> CAPTCHA
    screens = [
        [{"text": "登录现有账号", "center": (540, 800)}, {"text": "登录", "id": "com.zhiliaoapp.musically:id/ch6", "center": (540, 1098)}],
        [{"text": "欢迎回来", "center": (540, 1132)}, {"text": "添加其它账号", "center": (540, 1566)}, {"text": "还没有账号？注册", "id": "com.zhiliaoapp.musically:id/mlh", "center": (540, 2015)}],
        [{"text": "注册 TikTok", "center": (540, 438)}, {"desc": "使用电子邮箱", "id": "com.zhiliaoapp.musically:id/eb0", "center": (540, 1132)}, {"text": "已有账号？登录", "center": (540, 2015)}],
        [{"text": "输入电子邮件地址", "center": (540, 345)}, {"class": "android.widget.EditText", "text": "电子邮件地址", "center": (540, 521)}, {"text": "继续", "id": "com.zhiliaoapp.musically:id/eug", "center": (540, 1939)}],
        [{"text": "输入电子邮件地址", "center": (540, 345)}, {"class": "android.widget.EditText", "text": "pool1@example.com", "center": (540, 521)}, {"text": "继续", "id": "com.zhiliaoapp.musically:id/eug", "center": (540, 1939)}],
        # 触发 CAPTCHA！
        [{"text": "拖动滑块完成安全验证", "center": (540, 900)}],
    ]
    screen_idx = {"i": 0}
    actions = []

    async def fake_list_devices():
        return [{"serial": "192.168.11.50:5555", "state": "device"}]

    async def fake_dump(serial, timeout=12):
        i = min(screen_idx["i"], len(screens) - 1)
        screen_idx["i"] += 1
        return screens[i]

    async def fake_tap(serial, x, y, size, bounds=None):
        actions.append(("tap", serial, x, y))

    async def fake_tap_pct(serial, xp, yp, size):
        actions.append(("tap_pct", serial, xp, yp))

    async def fake_swipe(serial, x1, y1, x2, y2, duration_ms=260):
        actions.append(("swipe", serial, x1, y1, x2, y2))

    async def fake_input(serial, txt):
        actions.append(("text", serial, txt))

    async def fake_sleep(sec, stop_event=None):
        return None

    async def fake_shot(serial, timeout=15):
        return b"\x89PNG\r\n\x1a\nFAKE"

    monkeypatch.setattr(adb, "list_devices", fake_list_devices)
    monkeypatch.setattr(adb, "ensure_awake", lambda s: asyncio.sleep(0))
    monkeypatch.setattr(adb, "get_screen_size", lambda s: asyncio.sleep(0, result=(1080, 1920)))
    monkeypatch.setattr(adb, "launch_app", lambda s, p: asyncio.sleep(0))
    monkeypatch.setattr(adb, "dump_hierarchy", fake_dump)
    monkeypatch.setattr(adb, "input_swipe", fake_swipe)
    monkeypatch.setattr(adb, "input_text_unicode", fake_input)
    monkeypatch.setattr(adb, "screenshot_bytes", fake_shot)
    monkeypatch.setattr(human_input, "human_tap", fake_tap)
    monkeypatch.setattr(human_input, "human_tap_pct", fake_tap_pct)
    monkeypatch.setattr(human_input, "human_sleep", fake_sleep)
    monkeypatch.setattr(mail_client, "async_snapshot_uids", lambda cfg: asyncio.sleep(0, result={"1"}))

    async def run_scenario():
        res = await registrar.reg_manager.start_registration(
            ["192.168.11.50:5555"],
            mail_config_id=mc["id"],
            mode="single",
        )
        tid = res["started"][0]["id"]
        # 等待 worker 跑到 captcha 暂停
        for _ in range(40):
            row = db.get_reg_task(tid)
            if row["status"] == "paused_captcha":
                break
            await asyncio.sleep(0.02)

        paused = db.get_reg_task(tid)
        assert paused["status"] == "paused_captcha"
        assert paused["screenshot_path"].startswith("/captures/")
        actions_at_pause = len(actions)

        # 仍在 CAPTCHA 界面时点击继续：绝不放行、不产生点击
        still = await registrar.reg_manager.resume_after_captcha(tid)
        assert still["ok"] is False
        assert still["reason"] == "still_captcha"
        assert db.get_reg_task(tid)["status"] == "paused_captcha"
        assert len(actions) == actions_at_pause

        # 人工过验证后页面进入 OTP -> Password -> Username -> Logged-in
        screens.extend([
            [{"text": "输入 6 位验证码", "center": (540, 300)}],
            [{"text": "输入 6 位验证码", "center": (540, 300)}, {"class": "android.widget.EditText", "center": (500, 600)}],
            [{"text": "输入 6 位验证码", "center": (540, 300)}, {"class": "android.widget.EditText", "center": (500, 600)}],
            [{"text": "下一步", "center": (540, 900)}],
            [{"text": "创建密码", "center": (540, 300)}, {"class": "android.widget.EditText", "center": (500, 600)}, {"text": "下一步", "center": (540, 900)}],
            [{"text": "创建密码", "center": (540, 300)}, {"class": "android.widget.EditText", "center": (500, 600)}, {"text": "下一步", "center": (540, 900)}],
            [{"text": "创建用户名", "center": (540, 300)}, {"class": "android.widget.EditText", "center": (500, 600)}, {"text": "确认", "center": (540, 900)}],
            [{"text": "创建用户名", "center": (540, 300)}, {"class": "android.widget.EditText", "center": (500, 600)}, {"text": "确认", "center": (540, 900)}],
            [{"text": "编辑资料", "center": (540, 500)}, {"text": "粉丝", "center": (300, 400)}],
        ])

        async def fake_poll(*args, **kwargs):
            return {"code": "482915", "protocol": "imap_plain", "uid": "2"}

        monkeypatch.setattr(mail_client, "poll_verification_code", fake_poll)

        ok_res = await registrar.reg_manager.resume_after_captcha(tid)
        assert ok_res["ok"] is True

        for _ in range(50):
            row = db.get_reg_task(tid)
            if row["status"] == "success":
                break
            await asyncio.sleep(0.02)

        done = db.get_reg_task(tid)
        assert done["status"] == "success"
        assert done["otp_code"] == "482915"
        assert done["account_id"] is not None
        acc = db.get_account(int(done["account_id"]))
        assert acc["username"] == "pool1@example.com"
        assert acc["platform"] == "TikTok"
        devs = db.account_devices(int(done["account_id"]))
        assert "192.168.11.50:5555" in devs

    asyncio.run(run_scenario())


# ========== 5. REST API 生命周期与密码脱敏 ==========

def test_reg_rest_api_and_password_masking(isolated_db, monkeypatch):
    async def fake_test_mail(cfg, timeout=15.0):
        return {
            "ok": True,
            "protocol": "imap_plain",
            "inbox_count": 42,
            "latency_ms": 18,
            "error": "",
        }

    async def fake_list_devices():
        return [{"serial": "DEV_API_1", "state": "device"}]

    async def fake_long_worker(task_id, stop_ev, resume_mode=False):
        db.update_reg_task(task_id, status="waiting_otp", detail="mock waiting")
        await stop_ev.wait()

    monkeypatch.setattr(mail_client, "async_test_mail_connection", fake_test_mail)
    monkeypatch.setattr(adb, "list_devices", fake_list_devices)
    monkeypatch.setattr(registrar.reg_manager, "_run_worker", fake_long_worker)

    with TestClient(nm.app) as tc:
        r_login = tc.post("/api/login", json={"username": "admin", "password": "admin"})
        assert r_login.status_code == 200
        headers = {"Authorization": "Bearer " + r_login.json()["token"]}

        # 创建邮箱配置并确认返回脱敏密码
        r_save = tc.post("/api/reg/mail_accounts", headers=headers, json={
            "label": "API测试邮箱",
            "email": "api@example.com",
            "password": "MyRealSecretPassword!",
            "imap_host": "mail.example.com",
            "security": "auto",
        })
        assert r_save.status_code == 200
        item = r_save.json()["item"]
        assert item["password"] == "******"
        assert item["password_set"] is True
        mid = item["id"]

        r_list = tc.get("/api/reg/mail_accounts", headers=headers)
        assert r_list.status_code == 200
        assert all(x["password"] == "******" for x in r_list.json()["items"])

        r_test = tc.post("/api/reg/mail/test", headers=headers, json={"id": mid})
        assert r_test.status_code == 200
        assert r_test.json()["ok"] is True
        assert r_test.json()["protocol"] == "imap_plain"

        # 启动注册任务
        r_start = tc.post("/api/reg/start", headers=headers, json={
            "serials": ["DEV_API_1"],
            "platform": "tiktok",
            "mail_config_id": mid,
            "mode": "plus_alias",
        })
        assert r_start.status_code == 200
        assert len(r_start.json()["started"]) == 1
        tid = r_start.json()["started"][0]["id"]
        assert "+" in r_start.json()["started"][0]["email"]
        assert len(r_start.json()["started"][0]["password"]) >= 12

        r_tasks = tc.get("/api/reg/tasks", headers=headers)
        assert r_tasks.status_code == 200
        assert any(t["id"] == tid for t in r_tasks.json()["items"])

        r_stop = tc.post(f"/api/reg/tasks/{tid}/stop", headers=headers, json={})
        assert r_stop.status_code == 200
        assert r_stop.json()["task"]["status"] == "stopped"

        assert tc.delete(f"/api/reg/tasks/{tid}", headers=headers).status_code == 200
        assert tc.delete(f"/api/reg/mail_accounts/{mid}", headers=headers).status_code == 200
