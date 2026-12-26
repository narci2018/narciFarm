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
from narci import adb, db, human_input, mail_client, registrar, risk_control, web_registrar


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


# ========== 6. 通配符域名别名、文件去重与 PC 浏览器 www.tiktok.com 注册 ==========

def test_wildcard_alias_file_dedupe_and_otp_precision(isolated_db, monkeypatch):
    # 1) 验证已注册邮箱持久化文件写入与去重加载
    fpath = db.append_registered_email("taken.user@tk168.example.com", platform="tiktok", username="u1", target="web:1")
    assert fpath.is_file()
    assert "taken.user@tk168.example.com" in db.load_registered_emails()
    entries = db.list_registered_email_entries()
    assert any(e["email"] == "taken.user@tk168.example.com" for e in entries)

    # 2) 生成 *@tk168.example.com 规则邮箱且跳过已注册地址
    cfg = {"id": 1, "email": "catchall@example.com", "alias_pattern": "*@tk168.example.com"}
    gen = registrar.generate_alias_email(cfg, used_emails={"taken.user@tk168.example.com"})
    assert gen.endswith("@tk168.example.com")
    assert "*" not in gen
    assert gen.lower() != "taken.user@tk168.example.com"

    # 3) OTP 防误提取（拒绝通知邮件中的杂项数字与 @username332816）
    assert mail_client.extract_otp_code(
        "481374 是你的 6 位验证码",
        "你好nova332816，你的 6 位验证码是： 481374",
    ) == "481374"
    assert mail_client.extract_otp_code(
        "Itati Lopez posted: Clocked in",
        "flashback, you recently engaged with them. Ref 048583",
    ) is None
    assert mail_client.extract_otp_code(
        "Alerta de seguridad: Número de teléfono eliminado",
        "¡Hola! Hemos detectado que se ha eliminado tu número de tu cuenta @nova332816.",
    ) is None

    # 4) Catch-all 收件箱按 To 精确过滤发往指定通配符别名的验证码
    msg_other = EmailMessage()
    msg_other["Subject"] = "999111 is your 6-digit code"
    msg_other["From"] = "TikTok <register@account.tiktok.com>"
    msg_other["To"] = "someone.else@tk168.example.com"
    msg_other["Delivered-To"] = "catchall@example.com"
    msg_other.set_content("Your 6-digit code is: 999111")

    msg_mine = EmailMessage()
    msg_mine["Subject"] = "612945 是你的 6 位验证码"
    msg_mine["From"] = "TikTok <register@account.tiktok.com>"
    msg_mine["To"] = "alex.clark.ab123@tk168.example.com"
    msg_mine["Delivered-To"] = "catchall@example.com"
    msg_mine.set_content("你的 6 位验证码是：612945")

    raw_map = {"201": msg_other.as_bytes(), "202": msg_mine.as_bytes()}

    class FakeCatchAllImap:
        def select(self, box, readonly=True):
            return "OK", [b"2"]

        def uid(self, cmd, *args):
            if cmd == "SEARCH":
                return "OK", [b"201 202"]
            if cmd == "FETCH":
                return "OK", [(b"1 (RFC822)", raw_map[str(args[0])])]
            return "NO", []

        def close(self):
            pass

        def logout(self):
            pass

    monkeypatch.setattr(mail_client, "connect_imap", lambda c, timeout=15.0: (FakeCatchAllImap(), "imap_plain"))
    hit = mail_client._scan_once_for_otp(
        {"email": "catchall@example.com", "password": "pw"},
        target_email="alex.clark.ab123@tk168.example.com",
        existing_uids=set(),
    )
    assert hit is not None
    assert hit["code"] == "612945"
    assert hit["uid"] == "202"


def test_web_registration_cdp_captcha_pause_and_resume_to_file(isolated_db, monkeypatch):
    mc = db.create_mail_config(
        "catchall@example.com",
        "pw",
        imap_host="mail.example.com",
        security="plain",
        alias_pattern="*@tk168.example.com",
    )

    assert web_registrar.classify_web_snapshot({"captcha_dom": True})["stage"] == "captcha"
    assert web_registrar.classify_web_snapshot({"text": "Drag the slider to verify"})["stage"] == "captcha"
    assert web_registrar.classify_web_snapshot({"has_email_input": True, "has_password_input": True})["stage"] == "signup_form"

    snaps = [
        {
            "url": web_registrar.SIGNUP_EMAIL_URL, "text": "注册 你的生日是哪天",
            "captcha_dom": False, "has_email_input": True, "email_val": "",
            "has_password_input": True, "pwd_val_len": 0, "has_otp_input": True,
            "otp_val": "", "has_username_input": False, "send_btn_disabled": False,
            "send_btn_text": "发送验证码", "has_profile_avatar": False,
        },
        {
            "url": web_registrar.SIGNUP_EMAIL_URL, "text": "注册 发送验证码",
            "captcha_dom": False, "has_email_input": True, "email_val": "x@tk168.example.com",
            "has_password_input": True, "pwd_val_len": 14, "has_otp_input": True,
            "otp_val": "", "has_username_input": False, "send_btn_disabled": False,
            "send_btn_text": "发送验证码", "has_profile_avatar": False,
        },
        # 点击发送验证码后弹出网页滑块验证
        {
            "url": web_registrar.SIGNUP_EMAIL_URL, "text": "拖动滑块完成安全验证",
            "captcha_dom": True, "has_email_input": True, "email_val": "x@tk168.example.com",
            "has_password_input": True, "pwd_val_len": 14, "has_otp_input": True,
            "otp_val": "", "has_username_input": False, "send_btn_disabled": True,
            "send_btn_text": "发送验证码", "has_profile_avatar": False,
        },
    ]
    snap_idx = {"i": 0}
    web_actions = []

    class FakeCDP:
        def __init__(self):
            self.closed = False

        async def bring_to_front(self):
            web_actions.append("bring_to_front")

        async def capture_screenshot(self, tid, tag):
            return f"/captures/reg_web_{tid}_{tag}.png"

        async def close(self):
            self.closed = True
            web_actions.append("close")

    fake_cdp = FakeCDP()

    async def fake_launch(url=web_registrar.SIGNUP_EMAIL_URL, headless=False):
        web_actions.append(("launch", url))
        return fake_cdp

    async def fake_inspect(cdp):
        idx = snap_idx["i"]
        if idx < len(snaps) - 1:
            snap_idx["i"] += 1
        return snaps[min(idx, len(snaps) - 1)]

    monkeypatch.setattr(web_registrar, "launch_browser_session", fake_launch)
    monkeypatch.setattr(web_registrar, "wait_page_ready", lambda cdp, timeout=20.0: asyncio.sleep(0))
    monkeypatch.setattr(web_registrar, "inspect_web_snapshot", fake_inspect)
    monkeypatch.setattr(web_registrar, "_select_web_birthday", lambda cdp, b: asyncio.sleep(0, result=True))

    async def fake_fill(cdp, sel, val):
        web_actions.append(("fill", val))
        return True

    async def fake_click(cdp, sel):
        web_actions.append(("click", sel))
        return True

    monkeypatch.setattr(web_registrar, "_fill_web_input", fake_fill)
    monkeypatch.setattr(web_registrar, "_click_web_element", fake_click)
    monkeypatch.setattr(human_input, "human_sleep", lambda sec, stop_event=None: asyncio.sleep(0))
    monkeypatch.setattr(mail_client, "async_snapshot_uids", lambda cfg: asyncio.sleep(0, result={"10"}))

    async def run_web():
        res = await registrar.reg_manager.start_registration(
            [],
            target="web",
            web_count=1,
            mail_config_id=mc["id"],
            mode="plus_alias",
            headless=True,
        )
        assert len(res["started"]) == 1
        tid = res["started"][0]["id"]
        reg_email = res["started"][0]["email"]
        assert reg_email.endswith("@tk168.example.com")
        assert res["started"][0]["serial"].startswith("web:")

        for _ in range(40):
            row = db.get_reg_task(tid)
            if row["status"] == "paused_captcha":
                break
            await asyncio.sleep(0.02)

        paused = db.get_reg_task(tid)
        assert paused["status"] == "paused_captcha"
        assert fake_cdp.closed is False  # 暂停期间保持浏览器打开，绝不关闭
        acts_before = len(web_actions)

        # 仍在网页滑块阶段点继续 -> 拒绝继续
        still = await registrar.reg_manager.resume_after_captcha(tid)
        assert still["ok"] is False
        assert still["reason"] == "still_captcha"
        assert len([a for a in web_actions[acts_before:] if isinstance(a, tuple)]) == 0

        # 人工过验证后进入收码回填 -> 用户名 -> 登录成功
        snaps.clear()
        snap_idx["i"] = 0
        snaps.extend([
            {
                "url": web_registrar.SIGNUP_EMAIL_URL, "text": "注册 55s",
                "captcha_dom": False, "has_email_input": True, "email_val": reg_email,
                "has_password_input": True, "pwd_val_len": 14, "has_otp_input": True,
                "otp_val": "", "has_username_input": False, "send_btn_disabled": True,
                "send_btn_text": "55s", "has_profile_avatar": False,
            },
            {
                "url": web_registrar.SIGNUP_EMAIL_URL, "text": "注册 55s",
                "captcha_dom": False, "has_email_input": True, "email_val": reg_email,
                "has_password_input": True, "pwd_val_len": 14, "has_otp_input": True,
                "otp_val": "", "has_username_input": False, "send_btn_disabled": True,
                "send_btn_text": "55s", "has_profile_avatar": False,
            },
            {
                "url": web_registrar.SIGNUP_EMAIL_URL, "text": "注册 55s",
                "captcha_dom": False, "has_email_input": True, "email_val": reg_email,
                "has_password_input": True, "pwd_val_len": 14, "has_otp_input": True,
                "otp_val": "", "has_username_input": False, "send_btn_disabled": True,
                "send_btn_text": "55s", "has_profile_avatar": False,
            },
            {
                "url": web_registrar.SIGNUP_EMAIL_URL, "text": "注册 52s",
                "captcha_dom": False, "has_email_input": True, "email_val": reg_email,
                "has_password_input": True, "pwd_val_len": 14, "has_otp_input": True,
                "otp_val": "", "has_username_input": False, "send_btn_disabled": True,
                "send_btn_text": "52s", "has_profile_avatar": False,
            },
            {
                "url": "https://www.tiktok.com/foryou", "text": "For You",
                "captcha_dom": False, "has_email_input": False, "email_val": "",
                "has_password_input": False, "pwd_val_len": 0, "has_otp_input": False,
                "otp_val": "", "has_username_input": False, "send_btn_disabled": True,
                "send_btn_text": "", "has_profile_avatar": True,
            },
        ])

        monkeypatch.setattr(
            mail_client,
            "poll_verification_code",
            lambda *a, **kw: asyncio.sleep(0, result={"code": "773311", "protocol": "imap_plain", "uid": "11"}),
        )

        ok_res = await registrar.reg_manager.resume_after_captcha(tid)
        assert ok_res["ok"] is True

        for _ in range(50):
            row = db.get_reg_task(tid)
            if row["status"] == "success":
                break
            await asyncio.sleep(0.02)

        done = db.get_reg_task(tid)
        assert done["status"] == "success"
        assert done["otp_code"] == "773311"
        assert fake_cdp.closed is True
        assert reg_email.lower() in db.load_registered_emails()
        assert db.get_account(int(done["account_id"]))["username"] == reg_email

    asyncio.run(run_web())


def test_reg_api_web_mode_and_registered_archive(isolated_db, monkeypatch):
    async def fake_web_worker(task_id, stop_ev, resume_mode=False, headless=False):
        db.update_reg_task(task_id, status="waiting_otp", detail="mock web")
        await stop_ev.wait()

    monkeypatch.setattr(registrar.reg_manager, "_run_web_worker", fake_web_worker)

    with TestClient(nm.app) as tc:
        r_login = tc.post("/api/login", json={"username": "admin", "password": "admin"})
        headers = {"Authorization": "Bearer " + r_login.json()["token"]}

        r_mail = tc.post("/api/reg/mail_accounts", headers=headers, json={
            "label": "通配收码邮箱",
            "email": "catch@example.com",
            "password": "SecretPassword1",
            "imap_host": "mail.example.com",
            "alias_pattern": "*@tk168.example.com",
        })
        assert r_mail.status_code == 200
        mid = r_mail.json()["item"]["id"]
        assert r_mail.json()["item"]["alias_pattern"] == "*@tk168.example.com"

        r_start = tc.post("/api/reg/start", headers=headers, json={
            "target": "web",
            "web_count": 2,
            "mode": "plus_alias",
            "mail_config_id": mid,
        })
        assert r_start.status_code == 200
        started = r_start.json()["started"]
        assert len(started) == 2
        assert started[0]["email"] != started[1]["email"]
        assert all(s["email"].endswith("@tk168.example.com") for s in started)

        for s in started:
            tc.delete(f"/api/reg/tasks/{s['id']}", headers=headers)

        db.append_registered_email("archived.one@tk168.example.com", platform="tiktok", username="u_arch")
        r_arch = tc.get("/api/reg/registered_emails", headers=headers)
        assert r_arch.status_code == 200
        assert r_arch.json()["count"] >= 1
        assert any(it["email"] == "archived.one@tk168.example.com" for it in r_arch.json()["items"])
        tc.delete(f"/api/reg/mail_accounts/{mid}", headers=headers)


def test_pre_reg_auto_logout_and_first_launch_onboarding(isolated_db, monkeypatch):
    # 1) 状态机识别：首次启动与已登录退出流程各界面
    assert registrar.detect_screen_stage([
        {"text": "服务条款"}, {"text": "隐私政策"}, {"text": "同意并继续"},
    ])["stage"] == "first_launch_terms"
    assert registrar.detect_screen_stage([{"text": "选择你的兴趣"}, {"text": "跳过"}])["stage"] == "interests_skip"
    assert registrar.detect_screen_stage([{"text": "向上滑动观看更多视频"}])["stage"] == "swipe_tutorial"
    assert registrar.detect_screen_stage([
        {"text": "@user9151487905001"}, {"text": "完善主页"}, {"text": "粉丝"}, {"desc": "主页菜单"},
    ])["stage"] == "logged_in"
    assert registrar.detect_screen_stage([
        {"text": "余额"}, {"text": "你的二维码"}, {"text": "动态中心"}, {"text": "设置与隐私"},
    ])["stage"] == "profile_menu"
    assert registrar.detect_screen_stage([
        {"text": "设置与隐私"}, {"text": "分享主页"}, {"text": "动态中心"}, {"text": "通知"},
    ])["stage"] == "settings_logout"
    assert registrar.detect_screen_stage([
        {"text": "设置与隐私"}, {"text": "退出登录"},
    ])["stage"] == "settings_logout"
    assert registrar.detect_screen_stage([
        {"text": "确定要退出登录吗？"}, {"text": "退出登录"}, {"text": "取消"},
    ])["stage"] == "logout_confirm"

    # 2) 实流校验：已登录账号先自动退出 -> 首次引导 -> 进入登录/注册页 -> 正常走完新账号注册
    mc = db.create_mail_config("catch@example.com", "pw", imap_host="mail.example.com", security="plain", alias_pattern="*@tk168.example.com")
    screens = [
        # 已登录账号主页 -> 绝不误判为注册成功，而是点「主页菜单」
        [{"text": "完善主页"}, {"text": "粉丝"}, {"desc": "主页菜单", "center": (1006, 131)}],
        [{"text": "余额"}, {"text": "你的二维码"}, {"text": "动态中心"}, {"text": "设置与隐私", "center": (621, 1100)}],
        [{"text": "设置与隐私"}, {"text": "分享主页"}, {"text": "动态中心"}, {"text": "隐私中心"}],
        [{"text": "设置与隐私"}, {"text": "退出登录", "center": (232, 1865)}],
        [{"text": "确定要退出登录吗？"}, {"text": "退出登录", "center": (540, 1867)}, {"text": "取消"}],
        # 退出后进入首次引导页或信息流 -> 切换主页 -> 注册
        [{"text": "服务条款"}, {"text": "隐私政策"}, {"text": "同意并继续", "center": (540, 1800)}],
        [{"text": "向上滑动观看", "center": (540, 1000)}],
        [{"text": "首页"}, {"desc": "主页", "id": "com.zhiliaoapp.musically:id/n19", "center": (972, 2029)}],
        [{"text": "登录现有账号"}, {"text": "登录", "id": "com.zhiliaoapp.musically:id/ch6", "center": (540, 1098)}],
        [{"text": "注册或登录"}, {"text": "创建账号", "id": "com.zhiliaoapp.musically:id/eh9", "center": (540, 1836)}, {"text": "登录现有账号"}],
        [{"text": "输入电子邮件地址"}, {"class": "android.widget.EditText", "center": (540, 521)}, {"text": "继续", "id": "com.zhiliaoapp.musically:id/eug", "center": (540, 1939)}],
        [{"text": "输入电子邮件地址"}, {"class": "android.widget.EditText", "text": "x@tk168.example.com", "center": (540, 521)}, {"text": "继续", "id": "com.zhiliaoapp.musically:id/eug", "center": (540, 1939)}],
        [{"text": "查看你的邮箱"}, {"text": "重新发送验证码"}],
        [{"text": "查看你的邮箱"}, {"class": "android.widget.EditText", "center": (540, 594)}],
        [{"text": "查看你的邮箱"}, {"class": "android.widget.EditText", "center": (540, 594)}],
        [{"text": "选择密码"}, {"class": "android.widget.EditText", "center": (466, 511)}, {"text": "下一步", "center": (540, 997)}],
        [{"text": "选择密码"}, {"class": "android.widget.EditText", "text": "pwd", "center": (466, 511)}, {"text": "下一步", "center": (540, 997)}],
        [{"text": "选择用户名"}, {"class": "android.widget.EditText", "center": (466, 626)}, {"text": "下一步", "center": (540, 845)}],
        [{"text": "选择用户名"}, {"class": "android.widget.EditText", "text": "uname", "center": (466, 626)}, {"text": "下一步", "center": (540, 845)}],
        [{"text": "完善主页"}, {"text": "粉丝"}, {"desc": "主页菜单", "center": (1006, 131)}],
    ]
    idx = {"i": 0}
    actions = []

    async def fake_dump(serial, timeout=12):
        cur = idx["i"]
        if cur < len(screens) - 1:
            idx["i"] += 1
        return screens[cur]

    monkeypatch.setattr(adb, "list_devices", lambda: asyncio.sleep(0, result=[{"serial": "192.168.11.60:5555", "state": "device"}]))
    monkeypatch.setattr(adb, "ensure_awake", lambda s: asyncio.sleep(0))
    monkeypatch.setattr(adb, "get_screen_size", lambda s: asyncio.sleep(0, result=(1080, 2220)))
    monkeypatch.setattr(adb, "launch_app", lambda s, p: asyncio.sleep(0))
    monkeypatch.setattr(adb, "dump_hierarchy", fake_dump)
    monkeypatch.setattr(adb, "input_swipe", lambda s, x1, y1, x2, y2, duration_ms=280: asyncio.sleep(0, result=actions.append(("swipe", y1, y2))))
    monkeypatch.setattr(adb, "input_text_unicode", lambda s, t: asyncio.sleep(0, result=actions.append(("text", t))))
    monkeypatch.setattr(adb, "screenshot_bytes", lambda s, timeout=15: asyncio.sleep(0, result=b"\x89PNG\r\n\x1a\n"))
    monkeypatch.setattr(human_input, "human_tap", lambda s, x, y, size, bounds=None: asyncio.sleep(0, result=actions.append(("tap", x, y))))
    monkeypatch.setattr(human_input, "human_tap_pct", lambda s, xp, yp, size: asyncio.sleep(0))
    monkeypatch.setattr(human_input, "human_sleep", lambda sec, stop_event=None: asyncio.sleep(0))
    monkeypatch.setattr(mail_client, "async_snapshot_uids", lambda cfg: asyncio.sleep(0, result={"1"}))
    monkeypatch.setattr(mail_client, "poll_verification_code", lambda *a, **kw: asyncio.sleep(0, result={"code": "558899", "protocol": "imap_plain", "uid": "2"}))

    async def run_flow():
        res = await registrar.reg_manager.start_registration(
            ["192.168.11.60:5555"],
            mail_config_id=mc["id"],
            mode="plus_alias",
        )
        tid = res["started"][0]["id"]
        for _ in range(60):
            row = db.get_reg_task(tid)
            if row["status"] == "success":
                break
            await asyncio.sleep(0.02)
        done = db.get_reg_task(tid)
        assert done["status"] == "success"
        assert done["otp_code"] == "558899"
        # 确认过程中执行了退出登录与滚动/引导滑动
        assert ("tap", 1006, 131) in actions
        assert ("tap", 621, 1100) in actions
        assert ("tap", 232, 1865) in actions
        assert ("tap", 540, 1867) in actions
        assert any(a[0] == "swipe" for a in actions)

    asyncio.run(run_flow())


def test_sm_n950u1_method_chooser_dob_year_picker_and_email_tab(isolated_db, monkeypatch):
    # 1) 阶段识别：覆盖「使用手机号码或电子邮箱」「你的生日是哪天」「手机 / 电子邮件」双 Tab
    assert registrar.detect_screen_stage([
        {"text": "注册 TikTok"},
        {"id": "com.zhiliaoapp.musically:id/eb0", "desc": "使用手机号码或电子邮箱", "text": "使用手机号码或电子邮箱"},
        {"id": "com.zhiliaoapp.musically:id/eb0", "text": "使用 Google 账号继续"},
    ])["stage"] == "method_chooser"

    assert registrar.detect_screen_stage([
        {"text": "你的生日是哪天？"},
        {"id": "com.zhiliaoapp.musically:id/year_picker", "desc": "年份选择器"},
    ])["stage"] == "dob_picker"

    # 切入后默认停在「手机」Tab，必须识别为 email_entry 并切至「电子邮件」Tab
    assert registrar.detect_screen_stage([
        {"text": "注册"},
        {"text": "手机", "desc": "手机"},
        {"text": "电子邮件", "desc": "电子邮件"},
        {"class": "android.widget.EditText", "text": "手机号码"},
        {"id": "com.zhiliaoapp.musically:id/eug", "text": "继续"},
    ])["stage"] == "email_entry"

    mc = db.create_mail_config("catch@example.com", "pw", imap_host="mail.example.com", security="plain", alias_pattern="*@tk168.example.com")

    # 1b) 登录弹窗底部的「继续即表示你同意我们的服务条款...隐私政策」绝不能误判为首次启动条款页
    assert registrar.detect_screen_stage([
        {"text": "登录 TikTok"},
        {"text": "使用手机号码/电子邮箱/用户名登录"},
        {"text": "使用 Facebook"},
        {"text": "使用 Google"},
        {"text": "继续即表示你同意我们的服务条款并确认已阅读我们的隐私政策，了解我们如何收集、使用及分享你的数据。"},
        {"text": "还没有账号？注册"},
    ])["stage"] == "login_sheet"

    # 2) 动态模拟 year_picker 向下滑动逐步减小年份至成年区间，再点「继续」切 Tab 填入邮箱
    dob_years = ["生日", "2020年12月26日", "2011年12月26日", "1996年12月26日"]
    dob_idx = {"i": 0}
    step_state = {"stage": "method_chooser"}
    actions = []

    def _cur_dob_nodes():
        return [
            {"text": "你的生日是哪天？"},
            {"id": "com.zhiliaoapp.musically:id/k5o", "class": "android.widget.EditText", "text": dob_years[dob_idx["i"]]},
            {"id": "com.zhiliaoapp.musically:id/year_picker", "class": "android.widget.SeekBar", "desc": "年份选择器", "bounds": "[173,1334][383,1691]", "center": (278, 1512)},
            {"id": "com.zhiliaoapp.musically:id/nox", "class": "android.widget.SeekBar", "desc": "月份选择器", "bounds": "[435,1334][645,1691]", "center": (540, 1512)},
            {"id": "com.zhiliaoapp.musically:id/abr", "class": "android.widget.Button", "text": "继续", "bounds": "[84,1754][996,1870]", "center": (540, 1812)},
        ]

    async def fake_dump(serial, timeout=12):
        st = step_state["stage"]
        if st == "method_chooser":
            return [
                {"text": "注册 TikTok"},
                {"id": "com.zhiliaoapp.musically:id/eb0", "desc": "使用手机号码或电子邮箱", "text": "使用手机号码或电子邮箱", "bounds": "[63,504][1017,630]", "center": (540, 567)},
                {"id": "com.zhiliaoapp.musically:id/eb0", "desc": "使用 Google 账号继续", "text": "使用 Google 账号继续", "bounds": "[63,794][1017,920]", "center": (540, 857)},
            ]
        if st == "dob_picker":
            return _cur_dob_nodes()
        if st == "phone_tab":
            return [
                {"text": "注册"},
                {"text": "手机", "desc": "手机", "center": (310, 253)},
                {"text": "电子邮件", "desc": "电子邮件", "bounds": "[540,200][1001,305]", "center": (771, 253)},
                {"class": "android.widget.EditText", "text": "手机号码", "center": (640, 432)},
                {"id": "com.zhiliaoapp.musically:id/eug", "text": "继续", "center": (540, 1116)},
            ]
        if st == "email_tab":
            return [
                {"text": "注册"},
                {"text": "手机", "desc": "手机", "center": (310, 253)},
                {"text": "电子邮件", "desc": "电子邮件", "center": (771, 253)},
                {"class": "android.widget.EditText", "text": "电子邮件地址", "bounds": "[121,406][959,458]", "center": (540, 432)},
                {"id": "com.zhiliaoapp.musically:id/eug", "text": "继续", "bounds": "[84,942][996,1079]", "center": (540, 1010)},
            ]
        if st == "otp_entry":
            return [{"text": "查看你的邮箱"}, {"text": "重新发送验证码"}]
        if st == "password_entry":
            return [{"text": "选择密码"}, {"class": "android.widget.EditText", "center": (466, 511)}, {"text": "下一步", "center": (540, 997)}]
        if st == "username_entry":
            return [{"text": "选择用户名"}, {"class": "android.widget.EditText", "center": (466, 626)}, {"text": "下一步", "center": (540, 845)}]
        return [{"text": "完善主页"}, {"text": "粉丝"}, {"desc": "主页菜单", "center": (1006, 131)}]

    async def fake_tap(s, x, y, size, bounds=None):
        actions.append(("tap", x, y))
        if (x, y) == (540, 567) and step_state["stage"] == "method_chooser":
            step_state["stage"] = "dob_picker"
        elif (x, y) == (540, 1812) and step_state["stage"] == "dob_picker":
            step_state["stage"] = "phone_tab"
        elif (x, y) == (771, 253) and step_state["stage"] == "phone_tab":
            step_state["stage"] = "email_tab"
        elif (x, y) == (540, 1010) and step_state["stage"] == "email_tab":
            step_state["stage"] = "otp_entry"
        elif (x, y) == (540, 997) and step_state["stage"] == "password_entry":
            step_state["stage"] = "username_entry"
        elif (x, y) == (540, 845) and step_state["stage"] == "username_entry":
            step_state["stage"] = "done"

    async def fake_swipe(s, x1, y1, x2, y2, duration_ms=280):
        actions.append(("swipe", x1, y1, y2))
        if step_state["stage"] == "dob_picker" and 173 <= x1 <= 383 and y2 > y1:
            if dob_idx["i"] < len(dob_years) - 1:
                dob_idx["i"] += 1

    async def fake_text(s, txt):
        actions.append(("text", txt))
        if step_state["stage"] == "otp_entry":
            step_state["stage"] = "password_entry"

    monkeypatch.setattr(adb, "list_devices", lambda: asyncio.sleep(0, result=[{"serial": "192.168.11.60:5555", "state": "device"}]))
    monkeypatch.setattr(adb, "ensure_awake", lambda s: asyncio.sleep(0))
    monkeypatch.setattr(adb, "get_screen_size", lambda s: asyncio.sleep(0, result=(1080, 2094)))
    monkeypatch.setattr(adb, "launch_app", lambda s, p: asyncio.sleep(0))
    monkeypatch.setattr(adb, "dump_hierarchy", fake_dump)
    monkeypatch.setattr(adb, "input_swipe", fake_swipe)
    monkeypatch.setattr(adb, "input_text_unicode", fake_text)
    monkeypatch.setattr(adb, "screenshot_bytes", lambda s, timeout=15: asyncio.sleep(0, result=b"\x89PNG\r\n\x1a\n"))
    monkeypatch.setattr(human_input, "human_tap", fake_tap)
    monkeypatch.setattr(human_input, "human_tap_pct", lambda s, xp, yp, size: asyncio.sleep(0))
    monkeypatch.setattr(human_input, "human_sleep", lambda sec, stop_event=None: asyncio.sleep(0))
    monkeypatch.setattr(mail_client, "async_snapshot_uids", lambda cfg: asyncio.sleep(0, result={"1"}))
    monkeypatch.setattr(mail_client, "poll_verification_code", lambda *a, **kw: asyncio.sleep(0, result={"code": "334455", "protocol": "imap_plain", "uid": "2"}))

    async def run_flow():
        res = await registrar.reg_manager.start_registration(
            ["192.168.11.60:5555"],
            mail_config_id=mc["id"],
            mode="plus_alias",
        )
        tid = res["started"][0]["id"]
        for _ in range(60):
            row = db.get_reg_task(tid)
            if row["status"] == "success":
                break
            await asyncio.sleep(0.02)
        done = db.get_reg_task(tid)
        assert done["status"] == "success"
        # 确认精确命中了邮箱按钮、左侧年份向下滑动、继续、电子邮件 Tab
        assert ("tap", 540, 567) in actions
        assert ("tap", 540, 857) not in actions
        year_swipes = [a for a in actions if a[0] == "swipe" and 173 <= a[1] <= 383]
        assert len(year_swipes) == 3
        assert all(s[3] > s[2] for s in year_swipes)  # y2 > y1 (向下滑减小年份)
        assert ("tap", 540, 1812) in actions
        assert ("tap", 771, 253) in actions
        assert ("tap", 540, 1010) in actions

    asyncio.run(run_flow())

    # 3) 「条款更新」弹窗（「同意条款 / 暂时不要」）必须被自动安全点掉，不能停留在 unknown
    popup_taps = []
    monkeypatch.setattr(human_input, "human_tap", lambda s, x, y, size, bounds=None: asyncio.sleep(0, result=popup_taps.append((x, y))))
    hit = asyncio.run(
        registrar._dismiss_safe_popups(
            "192.168.11.60:5555",
            [
                {"text": "条款更新"},
                {"text": "同意条款", "bounds": "[540,1248][1012,1373]", "center": (776, 1310)},
                {"text": "暂时不要", "bounds": "[67,1248][539,1373]", "center": (303, 1310)},
            ],
            (1080, 2094),
        )
    )
    assert hit == "同意条款"
    assert popup_taps == [(776, 1310)]

    # 4) 冷启动黑屏加载（连续 7 帧无文本节点）不能在 20 秒内误判为 unknown_screen；加载完毕后自动点「同意并继续」与游客年龄页「想获得更多精彩功能？注册」
    cold_screens = (
        [[{"class": "android.widget.FrameLayout", "text": "", "desc": ""}]] * 7
        + [
            [{"text": "点击【同意并继续】即表示同意我们的服务条款并确认已阅读我们的隐私政策。"}, {"text": "同意并继续", "center": (539, 1223)}],
            [{"text": "你的出生日期是哪天？"}, {"id": "com.zhiliaoapp.musically:id/mvo", "text": "想获得更多精彩功能？注册", "center": (540, 2027)}],
            [{"text": "欢迎回来"}, {"id": "com.zhiliaoapp.musically:id/mlh", "text": "还没有账号？注册", "center": (540, 2015)}],
            [{"text": "完善主页"}, {"text": "粉丝"}, {"desc": "主页菜单", "center": (1006, 131)}],
        ]
    )
    # 简测：验证冷启动等待后不会在 unknown_screen 中断，能够继续推进到 agree 与 mvo
    cold_idx = {"i": 0}
    cold_taps = []

    async def fake_cold_dump(serial, timeout=12):
        cur = cold_idx["i"]
        if cur < len(cold_screens) - 1:
            cold_idx["i"] += 1
        return cold_screens[cur]

    monkeypatch.setattr(adb, "dump_hierarchy", fake_cold_dump)
    monkeypatch.setattr(human_input, "human_tap", lambda s, x, y, size, bounds=None: asyncio.sleep(0, result=cold_taps.append((x, y))))

    async def run_cold():
        res = await registrar.reg_manager.start_registration(
            ["192.168.11.60:5555"],
            mail_config_id=mc["id"],
            mode="plus_alias",
        )
        tid = res["started"][0]["id"]
        await asyncio.sleep(0.25)
        await registrar.reg_manager.stop_task(tid)
        assert (539, 1223) in cold_taps
        assert (540, 2027) in cold_taps
        assert (540, 2015) in cold_taps

    asyncio.run(run_cold())

    # 5) 出生年份若意外冲到 1900（<1988），必须反向向上回调至 1988-2002 再点继续；若已在目标区间则不再重复滑动
    overshoot_years = ["1900年9月26日", "1945年9月26日", "1995年9月26日"]
    ov_idx = {"i": 0}
    ov_actions = []

    def _ov_nodes():
        return [
            {"text": "你的生日是哪天？"},
            {"id": "com.zhiliaoapp.musically:id/k5o", "class": "android.widget.EditText", "text": overshoot_years[ov_idx["i"]]},
            {"id": "com.zhiliaoapp.musically:id/year_picker", "class": "android.widget.SeekBar", "desc": "年份选择器", "bounds": "[173,1334][383,1691]", "center": (278, 1512)},
            {"id": "com.zhiliaoapp.musically:id/abr", "class": "android.widget.Button", "text": "继续", "bounds": "[84,1754][996,1870]", "center": (540, 1812)},
        ]

    async def fake_ov_swipe(s, x1, y1, x2, y2, duration_ms=280):
        ov_actions.append(("swipe", x1, y1, y2, duration_ms))
        if 173 <= x1 <= 383 and y2 < y1 and ov_idx["i"] < len(overshoot_years) - 1:
            ov_idx["i"] += 1

    monkeypatch.setattr(adb, "dump_hierarchy", lambda s, timeout=12: asyncio.sleep(0, result=_ov_nodes()))
    monkeypatch.setattr(adb, "input_swipe", fake_ov_swipe)
    monkeypatch.setattr(human_input, "human_tap", lambda s, x, y, size, bounds=None: asyncio.sleep(0, result=ov_actions.append(("tap", x, y))))

    ok_ov = asyncio.run(registrar.reg_manager._step_dob("192.168.11.60:5555", _ov_nodes(), (1080, 2094)))
    assert ok_ov is True
    up_swipes = [a for a in ov_actions if a[0] == "swipe"]
    assert len(up_swipes) == 2
    assert all(s[3] < s[2] for s in up_swipes)  # y2 < y1 反向向上回调
    assert ("tap", 540, 1812) in ov_actions

    # 已在 1995 年时不应再滑动
    ov_actions.clear()
    ok_stay = asyncio.run(registrar.reg_manager._step_dob("192.168.11.60:5555", _ov_nodes(), (1080, 2094)))
    assert ok_stay is True
    assert not any(a[0] == "swipe" for a in ov_actions)
    assert ("tap", 540, 1812) in ov_actions

    # 6) 当 uiautomator 因视频播放/动画无法 idle 返回空树（且不再读到旧 XML 缓存）时，通过 dumpsys 识别主信息流并切向个人主页
    async def fake_run_ok_feed(args, device=None, timeout=25):
        return b""

    async def fake_shell_feed(serial, cmd, timeout=20):
        if "cat " in cmd:
            return 1, ""
        if "dumpsys activity top" in cmd:
            return 0, (
                "ACTIVITY com.zhiliaoapp.musically/com.ss.android.ugc.aweme.splash.SplashActivity\n"
                "  com.ss.android.ugc.aweme.ug.guide.SwipeUpGuideStrengthenLayout{1 V.E...... 0,0-1080,2094 #7f0b7697 app:id/vuz}\n"
            )
        return 0, ""

    monkeypatch.setattr(adb, "_run_ok", fake_run_ok_feed)
    monkeypatch.setattr(adb, "shell", fake_shell_feed)
    assert asyncio.run(adb._dump_xml("192.168.11.60:5555")) is None
    assert asyncio.run(registrar._detect_feed_via_dumpsys("192.168.11.60:5555")) == "swipe_tutorial"
