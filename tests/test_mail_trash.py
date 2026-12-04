"""Alert emails moved to Gmail's Trash once read (only when turned on), and the early email read."""
from email.message import EmailMessage
from pathlib import Path

import pytest

from jobalerts import config, dashboard, db, finn, linkedin, mail, run
from test_profiles import ALERT_A, ALERT_B, two  # noqa: F401
from test_dashboard import BASE, H, client, env_file  # noqa: F401


def _raw(subject: str, body: str) -> bytes:
    m = EmailMessage()
    m["From"], m["Subject"] = finn.ALERT_SENDER, subject
    m.set_content(body)
    return bytes(m)


class FakeGmail:
    """Just enough IMAP: UID SEARCH / FETCH / MOVE, the folder list, and what was changed."""
    def __init__(self, boxes: dict, trash_name: str = "[Gmail]/Trash", validity: str = "7"):
        self.boxes = {b: dict(enumerate(msgs, start=1)) for b, msgs in boxes.items()}
        self.trash_name, self.validity = trash_name, validity
        self.trashed, self.writable_opens = [], 0
        self.capabilities = ("IMAP4REV1", "MOVE")

    def __call__(self, host):  # stands in for imaplib.IMAP4_SSL
        self.box = None
        return self

    def login(self, *a):
        return "OK", [b""]

    def select(self, box, readonly=True):
        self.box = box.strip('"')
        if self.box not in self.boxes:
            return "NO", [b""]
        self.writable_opens += not readonly
        return "OK", [str(len(self.boxes[self.box])).encode()]

    def response(self, name):
        return name, [self.validity.encode()]

    def uid(self, cmd, *args):
        msgs = self.boxes[self.box]
        if cmd == "SEARCH":
            return "OK", [" ".join(str(u) for u in msgs).encode()]
        if cmd == "FETCH":
            return "OK", [(b"1 (UID x BODY[] {n}", msgs[int(args[0])]), b")"]
        if cmd == "MOVE":
            for u in args[0].split(","):
                self.trashed.append((self.box, int(u), args[1]))
                msgs.pop(int(u))
            return "OK", [b""]
        raise AssertionError(cmd)

    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\All \\HasNoChildren) "/" "[Gmail]/All Mail"',
                      f'(\\HasNoChildren \\Trash) "/" "{self.trash_name}"'.encode()]

    def capability(self):
        return "OK", [" ".join(self.capabilities).encode()]

    def logout(self):
        return "BYE", [b""]


@pytest.fixture
def gmail(monkeypatch, two):  # noqa: F811
    g = FakeGmail({"INBOX": [_raw("Nye annonser: x", ALERT_A), _raw("Nye annonser: x", ALERT_A)],
                   "finn-anna": [_raw("Nye annonser: y", ALERT_B)]}, trash_name="[Gmail]/Corbeille")
    monkeypatch.setattr(mail.imaplib, "IMAP4_SSL", g)
    return g


def test_emails_are_left_alone_by_default(con, gmail):
    finn.fetch_new_ads(con)
    assert gmail.trashed == [] and gmail.writable_opens == 0
    assert {r["uuid"] for r in con.execute("SELECT uuid FROM ads")} == {"finn:111", "finn:222"}


def test_read_emails_go_to_the_trash_once_their_ads_are_saved(con, gmail, monkeypatch):
    monkeypatch.setattr(config, "FINN_TRASH_READ", True)
    _, stats = finn.fetch_new_ads(con)
    assert stats["trashed"] == 3
    assert sorted(gmail.trashed) == [("INBOX", 1, '"[Gmail]/Corbeille"'), ("INBOX", 2, '"[Gmail]/Corbeille"'),
                                     ("finn-anna", 1, '"[Gmail]/Corbeille"')]  # the Trash, in the account's language
    assert {r["uuid"] for r in con.execute("SELECT uuid FROM ads")} == {"finn:111", "finn:222"}
    assert finn.fetch_new_ads(con)[1]["emails"] == 0  # gone from the mailbox


def test_someone_elses_finn_alert_is_never_moved(con, monkeypatch, two):  # noqa: F811
    g = FakeGmail({"INBOX": [_raw("Nye annonser: Alex", ALERT_A), _raw("Nye annonser: a friend's search", ALERT_A)],
                   "finn-anna": []})
    monkeypatch.setattr(mail.imaplib, "IMAP4_SSL", g)
    data = dashboard.profiles.load()
    data["profiles"][0].finn_subject = "Nye annonser: Alex"
    dashboard.profiles.save(data)
    monkeypatch.setattr(config, "FINN_TRASH_READ", True)
    finn.fetch_new_ads(con)
    assert g.trashed == [("INBOX", 1, '"[Gmail]/Trash"')]


def test_a_failed_move_never_fails_the_read(con, gmail, monkeypatch):
    monkeypatch.setattr(config, "FINN_TRASH_READ", True)
    monkeypatch.setattr(gmail, "list", lambda: ("OK", [b'(\\HasNoChildren) "/" "INBOX"']))  # no Trash found
    _, stats = finn.fetch_new_ads(con)
    assert stats["trashed"] == 0 and stats["new"] == 2 and gmail.trashed == []


def test_emails_from_an_older_read_are_not_moved(gmail):
    found = mail.alert_messages(finn.ALERT_SENDER, "INBOX", "01-Jan-2026")
    assert [m.uid for m in found] == ["7:1", "7:2"] and found[0][0] == "Nye annonser: x"
    gmail.validity = "8"  # Gmail renumbered the mailbox: these numbers may now be other emails
    assert mail.trash("INBOX", [m.uid for m in found]) == 0 and gmail.trashed == []


def test_linkedin_emails_go_to_the_trash_when_on(con, monkeypatch):
    from test_linkedin_preferences import ALERT
    g = FakeGmail({"INBOX": [_raw("Jobs for you", ALERT)]})
    monkeypatch.setattr(mail.imaplib, "IMAP4_SSL", g)
    monkeypatch.setattr(mail, "credentials", lambda: ("a@b", "pw"))
    monkeypatch.setattr(config, "SOURCE_LINKEDIN", True)
    monkeypatch.setattr(config, "LINKEDIN_TRASH_READ", True)
    _, stats = linkedin.fetch_new_ads(con)
    assert stats["new"] == 3 and stats["trashed"] == 1 and g.trashed == [("INBOX", 1, '"[Gmail]/Trash"')]


def test_the_early_read_only_saves_ads(con, monkeypatch):
    called = []
    monkeypatch.setattr(run.db, "connect", lambda: con)
    monkeypatch.setattr(run.finn, "fetch_new_ads", lambda c: called.append("finn"))
    monkeypatch.setattr(run.linkedin, "fetch_new_ads", lambda c: (_ for _ in ()).throw(RuntimeError("Gmail down")))
    monkeypatch.setattr(run, "run_profile", lambda *a: pytest.fail("no sorting at the early read"))
    monkeypatch.setattr(run.telegram, "send_text", lambda *a, **k: pytest.fail("no message at the early read"))
    assert run.mail_only() == 1 and called == ["finn"]  # LinkedIn failing does not stop Finn


def test_the_early_read_task(client, monkeypatch, tmp_path):
    made = []
    tasks = [{"name": "JobAlerts-EmailRead", "path": "\\", "args": "-m jobalerts.run --mail-only", "start": "06:00",
              "every": "", "next": "2026-12-04 06:00", "last": "", "result": 0,
              "kind": "email read", "profile": None}]
    monkeypatch.setattr(dashboard, "schedule_task", lambda name, *a, **k: made.append((name, a, k)))
    monkeypatch.setattr(dashboard, "PYTHONW", Path(__file__))
    monkeypatch.setattr(dashboard, "list_tasks", lambda: tasks)
    r = client.post("/api/schedule/mailread", base_url=BASE, headers=H, json={"start": "06:00"})
    assert r.status_code == 200 and r.get_json()["mailread"]["start"] == "06:00"
    assert made == [("JobAlerts-EmailRead", ("-m jobalerts.run --mail-only", "06:00"), {"limit_minutes": 15})]
    assert client.post("/api/schedule/mailread", base_url=BASE, headers=H, json={"start": "6am"}).status_code == 400
    made.clear()
    client.post("/api/schedule/mailread", base_url=BASE, headers=H, json={"off": True})
    assert made == [("JobAlerts-EmailRead", (), {"remove": True})]


def test_the_early_read_task_is_not_taken_for_an_old_morning_run(monkeypatch):
    monkeypatch.setattr(dashboard, "powershell", lambda cmd, timeout=60: (
        '[{"name": "JobAlerts-EmailRead", "args": "-m jobalerts.run --mail-only"}]'))
    from conftest import REAL_LIST_TASKS
    assert [t["kind"] for t in REAL_LIST_TASKS()] == ["email read"]  # never removed as a "full run"


def test_a_known_card_only_ad_is_read_in_full_when_an_alert_brings_it(con, gmail, monkeypatch):
    """Found earlier by a cold-start search (card only), then in an alert email: its page is read."""
    db.insert_ad(con, dict(uuid="finn:111", date_modified=None, title="T", employer="E", municipal="OSLO",
                           url="https://www.finn.no/111", application_url=None, description=finn.LIMITED_INFO,
                           source="finn"))
    read = []
    monkeypatch.setattr(config, "FINN_FETCH_PAGES", True)
    monkeypatch.setattr(finn, "fetch_descriptions", lambda con, ads: read.extend(a["uuid"] for a in ads) or {})
    finn.fetch_new_ads(con)
    assert sorted(read) == ["finn:111", "finn:222"]
