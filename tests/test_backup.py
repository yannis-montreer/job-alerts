import sqlite3
import zipfile
from datetime import date, datetime, timedelta

import pytest

from jobalerts import backup, db


@pytest.fixture
def project(tmp_path):
    """A fake project folder with personal files, a database and things that must stay out."""
    root = tmp_path / "project"
    (root / "data" / "applications" / "p1").mkdir(parents=True)
    (root / "data" / "pdf-browser").mkdir()
    (root / "profiles" / "p2").mkdir(parents=True)
    (root / "logs").mkdir()
    (root / ".env").write_text("TELEGRAM_BOT_TOKEN=1:x\n", encoding="utf-8")
    (root / "profiles.json").write_text("{}", encoding="utf-8")
    (root / "cv_original.pdf").write_bytes(b"%PDF")
    (root / "profiles" / "p2" / "profile.md").write_text("# Kari", encoding="utf-8")
    (root / "data" / "applications" / "p1" / "letter.pdf").write_bytes(b"%PDF")
    (root / "data" / "pdf-browser" / "cache.bin").write_bytes(b"x" * 100)
    (root / "logs" / "jobalerts-2026-01-01.log").write_text("x", encoding="utf-8")
    con = sqlite3.connect(root / "data" / "jobs.db")
    con.execute("CREATE TABLE ads (uuid TEXT)")
    con.execute("INSERT INTO ads VALUES ('a1')")
    con.commit()
    return root, con  # the database stays open, like the running dashboard


def test_backup_contains_the_personal_files_only_and_is_sound(project, tmp_path):
    root, con = project
    dest = tmp_path / "stick" / "job-alerts-backups"
    r = backup.make(dest=dest, root=root, today=date(2026, 12, 2))
    assert r["file"].endswith("job-alerts-2026-12-02.zip") and r["removed"] == []
    names = set(zipfile.ZipFile(r["file"]).namelist())
    assert {"RESTORE.txt", ".env", "profiles.json", "cv_original.pdf", "profiles/p2/profile.md",
            "data/applications/p1/letter.pdf", "data/jobs.db"} <= names
    assert not any(n.startswith(("logs/", "data/pdf-browser")) for n in names)
    assert backup.check(r["file"]) == {"files": len(names), "database": "ok, 1 ads"}
    con.close()


def test_only_the_last_nights_are_kept_and_nothing_else_is_touched(project, tmp_path):
    root, con = project
    dest = tmp_path / "stick" / "job-alerts-backups"
    dest.mkdir(parents=True)
    (dest / "my-photos.zip").write_bytes(b"keep me")
    start = date(2026, 12, 1)
    for i in range(9):
        r = backup.make(dest=dest, root=root, keep=7, today=start + timedelta(days=i))
    kept = sorted(p.name for p in dest.iterdir())
    assert kept[-1] == "my-photos.zip" and len(kept) == 8
    assert kept[0] == "job-alerts-2026-12-03.zip" and r["removed"] == ["job-alerts-2026-12-02.zip"]
    con.close()


def test_missing_drive_is_a_clear_error(project):
    root, con = project
    with pytest.raises(RuntimeError, match="not found"):
        backup.make(dest=backup.Path("Q:/job-alerts-backups"), root=root)
    con.close()


def test_due_once_a_day_after_three(con):
    assert not backup.due(con, datetime(2026, 12, 2, 2, 59))
    assert backup.due(con, datetime(2026, 12, 2, 3, 0))
    db.set_meta(con, "backup_last_ok", "2026-12-02")
    assert not backup.due(con, datetime(2026, 12, 2, 23, 0))
    assert backup.due(con, datetime(2026, 12, 3, 3, 5))


def test_failure_alerts_the_admin_once_a_day(con, monkeypatch):
    from jobalerts import profiles, telegram
    monkeypatch.setattr(backup, "make", lambda: (_ for _ in ()).throw(RuntimeError("Drive D:\\ not found")))
    monkeypatch.setattr(profiles, "admin_bots", lambda: [profiles.Bot(id="b1", chat_id="1", token_env="X")])
    sent = []
    monkeypatch.setattr(telegram, "send_text", lambda text, bot=None: sent.append(text))
    for _ in range(2):
        with pytest.raises(RuntimeError):
            backup.run(con)
    assert len(sent) == 1 and "backup failed" in sent[0] and "not found" in sent[0]
    assert db.get_meta(con, "backup_last_ok") is None
