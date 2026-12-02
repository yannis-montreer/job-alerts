import time

import pytest

from jobalerts import dashboard, totp
from test_dashboard import BASE, H, REMOTE, client, env_file, remote  # noqa: F401

RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # "12345678901234567890", the RFC 6238 test key


def test_codes_match_the_rfc_and_are_not_reused():
    assert totp.code_at(RFC_SECRET, 59 // 30) == "287082"  # RFC 6238 SHA-1, 8 digits 94287082
    assert totp.code_at(RFC_SECRET, 1111111109 // 30) == "081804"
    step = totp.verify(RFC_SECRET, "287 082", now=59)
    assert step == 1
    assert totp.verify(RFC_SECRET, "287082", last_step=1, now=59) is None  # used once only
    assert totp.verify(RFC_SECRET, "287082", now=59 + 30) == 1  # the phone's clock a bit late
    assert totp.verify(RFC_SECRET, "287082", now=59 + 90) is None
    assert totp.verify(RFC_SECRET, "12345", now=59) is None and totp.verify("", "287082") is None
    assert "secret=" in totp.uri(totp.new_secret(), "my-pc.ts.net") and "<svg" in totp.qr_svg("otpauth://x")


def test_recovery_codes_work_once():
    codes, stored = totp.new_recovery_codes()
    assert len(codes) == 8 and codes[0] not in stored
    left = totp.use_recovery(stored, codes[3].upper().replace("-", " "))
    assert left is not None and totp.recovery_left(left) == 7
    assert totp.use_recovery(left, codes[3]) is None and totp.use_recovery(left, "nope") is None


@pytest.fixture
def admin_phone(remote, monkeypatch):
    monkeypatch.setattr(dashboard, "_totp", {"last_step": -1, "pending": None, "pending_at": 0.0})
    alerts = []
    monkeypatch.setattr(dashboard, "alert_owner", alerts.append)
    remote.post("/api/remote", base_url=BASE, headers=H, json={"host": "my-pc.tail1234.ts.net", "password": "correct horse"})
    remote.alerts = alerts
    return remote


def _turn_on(c):
    r = c.post("/api/2fa/start", base_url=BASE, headers=H, json={}).get_json()
    secret = r["secret"].replace(" ", "")
    assert "<svg" in r["qr"] and r["link"].startswith("otpauth://totp/")
    assert c.post("/api/2fa/confirm", base_url=BASE, headers=H, json={"code": "000000"}).status_code == 400
    assert not dashboard.totp_secret()  # nothing saved before a right code
    r = c.post("/api/2fa/confirm", base_url=BASE, headers=H, json={"code": totp.code_at(secret, int(time.time() // 30))})
    assert r.status_code == 200 and r.get_json()["totp"] and len(r.get_json()["recovery_codes"]) == 8
    return secret, r.get_json()["recovery_codes"]


def _now_code(secret, offset=0):
    return totp.code_at(secret, int(time.time() // 30) + offset)


def test_admin_login_needs_the_code_once_on(admin_phone):
    c = admin_phone
    assert c.post("/login", base_url=REMOTE, data={"password": "correct horse"}).status_code == 302
    assert c.get("/api/settings", base_url=REMOTE, headers=H).status_code == 200
    secret, codes = _turn_on(c)
    assert "authenticator app is now required" in c.alerts[-1]
    assert c.get("/api/settings", base_url=REMOTE, headers=H).status_code == 401  # old phone sessions end
    r = c.post("/login", base_url=REMOTE, data={"password": "correct horse"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/login")
    assert c.get("/api/settings", base_url=REMOTE, headers=H).status_code == 401  # password alone: not in
    assert b'name="code"' in c.get("/login", base_url=REMOTE).data
    assert c.post("/login", base_url=REMOTE, data={"code": "123456" if _now_code(secret) != "123456" else "654321"}).status_code == 401
    assert c.post("/login", base_url=REMOTE, data={"code": _now_code(secret, -1)}).status_code == 401  # older than the code used in setup
    assert c.post("/login", base_url=REMOTE, data={"code": _now_code(secret, 1)}).status_code == 302  # next code (clock ahead)
    assert c.get("/api/settings", base_url=REMOTE, headers=H).status_code == 200
    # the same code cannot be used again (someone looking over the shoulder)
    c.get("/logout", base_url=REMOTE)
    c.post("/login", base_url=REMOTE, data={"password": "correct horse"})
    assert c.post("/login", base_url=REMOTE, data={"code": _now_code(secret, 1)}).status_code == 401


def test_code_step_alone_or_late_is_refused(admin_phone, monkeypatch):
    c = admin_phone
    secret, _ = _turn_on(c)
    assert b"log in again" in c.post("/login", base_url=REMOTE, data={"code": _now_code(secret)}).data
    c.post("/login", base_url=REMOTE, data={"password": "correct horse"})
    real = time.time
    monkeypatch.setattr(dashboard.time, "time", lambda: real() + dashboard.CODE_STEP_S + 5)
    assert c.post("/login", base_url=REMOTE, data={"code": _now_code(secret)}).status_code == 401
    monkeypatch.setattr(dashboard.time, "time", real)
    assert c.get("/api/settings", base_url=REMOTE, headers=H).status_code == 401


def test_five_wrong_codes_pause_and_alert(admin_phone):
    c = admin_phone
    secret, _ = _turn_on(c)
    c.post("/login", base_url=REMOTE, data={"password": "correct horse"})
    assert "right admin password" in c.alerts[-1] and "waiting for the authenticator code" in c.alerts[-1]
    wrong = "111111" if _now_code(secret) != "111111" else "222222"
    c.post("/login", base_url=REMOTE, data={"code": wrong})
    assert "wrong authenticator code" in c.alerts[-1] and "(1 of 5)" in c.alerts[-1]
    for _ in range(4):
        c.post("/login", base_url=REMOTE, data={"code": wrong})
    assert "5 wrong authenticator codes" in c.alerts[-1]
    assert c.post("/login", base_url=REMOTE, data={"code": _now_code(secret)}).status_code == 429


def test_recovery_code_logs_in_once_and_is_reported(admin_phone):
    c = admin_phone
    _, codes = _turn_on(c)
    c.post("/login", base_url=REMOTE, data={"password": "correct horse"})
    assert c.post("/login", base_url=REMOTE, data={"code": codes[0]}).status_code == 302
    assert "RECOVERY CODE (7 left)" in c.alerts[-1]
    c.get("/logout", base_url=REMOTE)
    c.post("/login", base_url=REMOTE, data={"password": "correct horse"})
    assert c.post("/login", base_url=REMOTE, data={"code": codes[0]}).status_code == 401


def test_turning_off_needs_a_code_on_the_phone_not_here(admin_phone):
    c = admin_phone
    secret, codes = _turn_on(c)
    c.post("/login", base_url=REMOTE, data={"password": "correct horse"})
    c.post("/login", base_url=REMOTE, data={"code": codes[1]})
    assert c.post("/api/2fa/disable", base_url=REMOTE, headers=H, json={"code": ""}).status_code == 400
    assert c.post("/api/2fa/recovery", base_url=REMOTE, headers=H, json={"code": codes[2]}).status_code == 200
    r = c.post("/api/2fa/disable", base_url=REMOTE, headers=H, json={"code": _now_code(secret, 1)})
    assert r.status_code == 200 and not r.get_json()["totp"] and "turned OFF" in c.alerts[-1]
    assert c.get("/api/settings", base_url=REMOTE, headers=H).status_code == 200  # this phone stays logged in
    _turn_on(c)
    assert c.post("/api/2fa/disable", base_url=BASE, headers=H, json={}).status_code == 200  # on the computer: no code


def test_users_cannot_touch_the_authenticator(admin_phone):
    from test_dashboard import two_alerts  # noqa: F401
    assert ("POST", "/api/2fa/start") not in dashboard.USER_ROUTES


def test_codes_never_reach_the_activity_log(admin_phone):
    from jobalerts import logs
    _, codes = _turn_on(admin_phone)
    raw = logs.path("activity").read_text(encoding="utf-8")
    assert "Authenticator turned on" in raw and codes[0] not in raw and '"code": "(changed)"' in raw
