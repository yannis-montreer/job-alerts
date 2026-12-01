import io
import json
import logging
import zipfile
from datetime import date, timedelta

import pytest

from jobalerts import config, logs


def _activity(day=None):
    p = logs.path("activity", day)
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


def test_daily_files_split_old_files_and_cleanup(tmp_path):
    ago = lambda n: (date.today() - timedelta(days=n)).isoformat()  # noqa: E731
    d1, d2, d3 = ago(5), ago(4), ago(3)
    d = config.LOG_DIR
    d.mkdir(parents=True)
    (d / "jobalerts.log.1").write_text(f"{d1} 07:00:00,1 INFO root: old\n", encoding="utf-8")
    (d / "jobalerts.log").write_text(
        f"{d2} 07:00:00,1 ERROR root: boom\nTraceback (most recent call last):\n  x\n"
        f"{d3} 07:00:00,1 INFO root: fine\n", encoding="utf-8")
    (d / "dashboard.log").write_text(f"{d3} 08:00 dashboard service on http://127.0.0.1:8787/\n", encoding="utf-8")
    logs.path("runs", d3).write_text(f"{d3} 09:00:00,1 INFO root: newer\n", encoding="utf-8")
    logs.split_old_files()
    assert not (d / "jobalerts.log").exists() and not (d / "jobalerts.log.1").exists()
    assert "old" in logs.path("runs", d1).read_text(encoding="utf-8")
    assert "Traceback" in logs.path("runs", d2).read_text(encoding="utf-8")  # with its line
    assert logs.path("runs", d3).read_text(encoding="utf-8").splitlines()[-1].endswith("newer")  # order kept
    assert logs.path("dashboard", d3).exists()
    old = (date.today() - timedelta(days=91)).isoformat()
    logs.path("boot", old).write_text("x", encoding="utf-8")
    assert logs.cleanup() == 1 and not logs.path("boot", old).exists()
    assert logs.cleanup(keep_days=10_000) == 0 and logs.path("runs", d1).exists()
    logs.path("runs", date.today().isoformat()).write_text(f"{d3} 09:00:00,1 INFO root: today\n", encoding="utf-8")
    assert logs.cleanup() == 0


def test_handler_reader_and_activity():
    logging.getLogger("t").addHandler(h := logs.DailyFileHandler("runs"))
    try:
        logging.getLogger("t").error("Telegram listener (bot b2): reset")
        logging.getLogger("t").warning("just a warning")
    finally:
        logging.getLogger("t").removeHandler(h)
    today = date.today().isoformat()
    all_ = logs.read("runs", today)["entries"]
    assert len(all_) == 2 and "warning" in all_[0]  # newest first
    assert [e for e in logs.read("runs", today, errors_only=True)["entries"]] == [all_[1]]
    assert logs.read("runs", today, query="B2")["entries"] == [all_[1]]
    logs.audit("Bot changed", who="admin", changes={"name": "x"}, files=[], note="")
    logs.audit("Login", who="kari", result="refused (401)")
    act = logs.read("activity", today)["entries"]
    assert [e["action"] for e in act] == ["Login", "Bot changed"] and "files" not in act[1]
    assert [e["who"] for e in logs.read("activity", today, errors_only=True)["entries"]] == ["kari"]
    assert logs.days() == [today]
    with pytest.raises(ValueError):
        logs.read("runs", "../x")


def test_repeated_error_alert_once_per_burst():
    sent = []
    t = [0.0]
    h = logs.RepeatAlert(lambda *a: sent.append(a), threshold=3, window_s=60, clock=lambda: t[0])
    h._send = lambda count, message, key: sent.append((count, message))  # no thread in the test
    rec = lambda msg: logging.LogRecord("jobalerts.listener", logging.ERROR, "", 0, msg, None, None)  # noqa: E731
    for i in range(2):
        h.emit(rec(f"Telegram listener (bot b2): reset {i}"))
    t[0] = 100  # the first two are too old now
    for i in range(2):
        h.emit(rec(f"Telegram listener (bot b2): reset {i}"))
    assert sent == []
    h.emit(rec("Telegram listener (bot b2): reset 9"))
    assert len(sent) == 1 and sent[0][0] == 3
    h.emit(rec("Something else entirely"))
    assert len(sent) == 1


def test_admin_alert_at_most_once_a_day(con, monkeypatch):
    from jobalerts import profiles, telegram
    bot = profiles.Bot(id="b1", chat_id="42", token_env="X")
    monkeypatch.setattr(profiles, "admin_bots", lambda: [bot])
    texts = []
    monkeypatch.setattr(telegram, "api", lambda method, bot=None, **p: texts.append(p["text"]))
    logs.notify_admin(5, 30, "Telegram listener (bot b2): bot123:SECRET reset", "k")
    logs.notify_admin(5, 30, "Telegram listener (bot b2): reset", "k")
    assert len(texts) == 1 and "5 times in 30 minutes" in texts[0] and "#logs" in texts[0]
    logs.notify_admin(5, 30, "other", "k2")
    assert len(texts) == 2


# --- the dashboard's activity log and Logs page ----------------------------------------------------

from test_dashboard import BASE, H, REMOTE, client, env_file, remote, two_alerts  # noqa: E402,F401


def test_dashboard_changes_are_logged_without_secrets(client):
    client.post("/api/settings", base_url=BASE, headers=H, json={"PROFILE_NAME": "Alex", "GEMINI_API_KEY": "sk-secret-value"})
    client.post("/api/bots/delete", base_url=BASE, headers=H, json={"id": "b9"})  # refused: unknown bot
    act = _activity()
    raw = logs.path("activity").read_text(encoding="utf-8")
    assert "sk-secret-value" not in raw
    saved = next(e for e in act if e["action"] == "Settings saved")
    assert saved["who"] == "admin" and saved["source"] == "this computer" and saved["result"] == "ok"
    assert saved["changes"] == {"PROFILE_NAME": "Alex", "GEMINI_API_KEY": "(changed)"}
    refused = next(e for e in act if e["action"] == "Bot removed")
    assert refused["result"].startswith("refused (400)") and "Unknown bot" in refused["result"]


def test_user_actions_and_logins_are_logged(two_alerts):
    c = two_alerts  # created user "kari" and logged in as her
    c.post("/api/remote", base_url=REMOTE, headers=H, json={})  # admin only: refused
    c.post("/login", base_url=REMOTE, data={"username": "kari", "password": "wrong password"})
    act = _activity()
    assert any(e["action"] == "Login" and e["who"] == "kari" and e["result"] == "ok" for e in act)
    assert any(e["action"] == "Login" and e["who"] == "kari" and e["result"].startswith("refused (401)") for e in act)
    denied = [e for e in act if e["action"] == "Phone access changed"]
    assert denied and denied[-1]["who"] == "kari" and "refused (403)" in denied[-1]["result"]
    assert "kari password 1" not in logs.path("activity").read_text(encoding="utf-8")
    created = next(e for e in act if e["action"] == "User created")
    assert created["changes"]["password"] == "(changed)"


def test_logs_page_is_the_admins(two_alerts):
    c = two_alerts
    today = date.today().isoformat()
    assert c.get("/api/logs/days", base_url=REMOTE, headers=H).status_code == 403
    assert c.get(f"/api/logs?kind=activity&day={today}", base_url=REMOTE, headers=H).status_code == 403
    assert today in c.get("/api/logs/days", base_url=BASE, headers=H).get_json()["days"]
    r = c.get(f"/api/logs?kind=activity&day={today}&q=kari", base_url=BASE, headers=H).get_json()
    assert r["entries"] and all("kari" in json.dumps(e).lower() for e in r["entries"])
    assert c.get("/api/logs?kind=nope&day=x", base_url=BASE, headers=H).status_code == 400
    z = c.get("/api/logs/download?days=7", base_url=BASE, headers=H)
    assert z.status_code == 200
    assert f"activity-{today}.jsonl" in zipfile.ZipFile(io.BytesIO(z.data)).namelist()
