"""Nightly backup of everything personal, as one zip per night in BACKUP_DIR (default D:\\job-alerts-backups).

What is in it: the database (a consistent copy, made while the tool runs), the profiles and their
texts, CVs and application documents, users, preferences and .env (settings and secrets: the
zip is NOT encrypted, keep the drive somewhere safe). Not in it: logs, the browser cache used for
PDFs, the old pre-profiles database, the Python environment and the code (it is on GitHub).

Only files named job-alerts-YYYY-MM-DD.zip in that folder are ever deleted (the oldest, beyond
KEEP). The always-on dashboard makes one backup a day after 03:00, or as soon as it is up
after that. A failure (drive missing, full...) is sent to the admin's Telegram, once a day.
"""
import logging
import re
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import date, datetime
from pathlib import Path

from . import config

log = logging.getLogger(__name__)

KEY = "BACKUP_DIR"
DEFAULT_DIR = r"D:\job-alerts-backups"
KEEP = 7
HOUR = 3  # backups start after 03:00
NAME = re.compile(r"^job-alerts-(\d{4}-\d{2}-\d{2})\.zip$")
ROOT_FILES = (".env", "profiles.json", "users.json", "preferences.json", "profile.md")
SKIP_IN_DATA = ("pdf-browser", "jobs.before-profiles.db", "run.lock", "jobs.db", "jobs.db-journal", "jobs.db-wal", "jobs.db-shm")

RESTORE = """Job alerts backup ({when})

To restore on this computer or a new one:
1. Get the code from its GitHub repository and set it up as in its README.
2. Stop the always-on dashboard (Task Scheduler: end JobAlerts-Dashboard).
3. Unzip this file into the project folder, replacing the files with the same names.
4. Start the dashboard again (Task Scheduler: run JobAlerts-Dashboard).

Contents: data/jobs.db (database), data/applications (CVs and letters sent), profiles/ (profile texts,
CVs, preferences), profiles.json, users.json, preferences.json, profile.md, cv files, .env (settings
and secrets: Telegram tokens, Gmail app password, Claude token).
"""


def folder() -> Path:
    from dotenv import dotenv_values
    env = config.ROOT / ".env"
    value = ((dotenv_values(env).get(KEY) if env.exists() else "") or "").strip()
    return Path(value or DEFAULT_DIR)


def _files(root: Path):
    """(path on disk, name in the zip) for everything personal, except the live database."""
    for name in ROOT_FILES:
        p = root / name
        if p.is_file():
            yield p, name
    for p in sorted(root.glob("cv*")):
        if p.is_file():
            yield p, p.name
    for top in ("profiles", "data"):
        base = root / top
        if not base.exists():
            continue
        for p in sorted(base.rglob("*")):
            rel = p.relative_to(root)
            if p.is_file() and not (top == "data" and rel.parts[1] in SKIP_IN_DATA):
                yield p, rel.as_posix()


def make(dest: Path | None = None, root: Path | None = None, keep: int = KEEP, today: date | None = None) -> dict:
    """Write today's zip (replacing an earlier one of the same day) and delete the oldest beyond `keep`."""
    root = root or config.ROOT
    dest = dest or folder()
    today = today or date.today()
    if not dest.anchor or not Path(dest.anchor).exists():
        raise RuntimeError(f"Drive {dest.anchor or dest} not found: is the USB stick plugged in?")
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / f"job-alerts-{today.isoformat()}.zip"
    tmp_zip = dest / (target.name + ".part")
    with tempfile.TemporaryDirectory() as tmp:
        db_copy = Path(tmp) / "jobs.db"
        live = root / "data" / "jobs.db"
        if live.exists():  # a consistent copy, even while the dashboard writes to it
            src, dst = sqlite3.connect(live, timeout=30), sqlite3.connect(db_copy)
            try:
                src.backup(dst)
            finally:
                src.close()
                dst.close()
        try:
            with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("RESTORE.txt", RESTORE.format(when=datetime.now().strftime("%Y-%m-%d %H:%M")))
                if db_copy.exists():
                    z.write(db_copy, "data/jobs.db")
                for p, arc in _files(root):
                    z.write(p, arc)
            tmp_zip.replace(target)
        except OSError as e:
            tmp_zip.unlink(missing_ok=True)
            free = shutil.disk_usage(dest).free // (1024 * 1024)
            raise RuntimeError(f"Backup not written to {dest} ({free} MB free): {e}") from None
    removed = []
    zips = sorted((p for p in dest.iterdir() if NAME.match(p.name)), key=lambda p: p.name, reverse=True)
    for old in zips[keep:]:
        old.unlink()
        removed.append(old.name)
    with zipfile.ZipFile(target) as z:
        count = len(z.namelist())
    return dict(file=str(target), size=target.stat().st_size, files=count, removed=removed)


def check(path: Path) -> dict:
    """Open a backup and check it: every file readable, the database sound."""
    with zipfile.ZipFile(path) as z:
        bad = z.testzip()
        if bad:
            raise RuntimeError(f"Damaged file in the backup: {bad}")
        names = z.namelist()
        result = dict(files=len(names), database="missing")
        if "data/jobs.db" in names:
            with tempfile.TemporaryDirectory() as tmp:
                z.extract("data/jobs.db", tmp)
                con = sqlite3.connect(Path(tmp) / "data" / "jobs.db")
                try:
                    ok = con.execute("PRAGMA integrity_check").fetchone()[0]
                    ads = con.execute("SELECT COUNT(*) FROM ads").fetchone()[0]
                finally:
                    con.close()
                result["database"] = f"{ok}, {ads} ads"
        return result


def state() -> dict:
    """For the dashboard: where backups go, and which are there."""
    dest = folder()
    found = []
    try:
        if dest.exists():
            found = sorted(((p.name, p.stat().st_size) for p in dest.iterdir() if NAME.match(p.name)), reverse=True)
    except OSError:
        pass
    return dict(folder=str(dest), drive_ok=bool(dest.anchor) and Path(dest.anchor).exists(), keep=KEEP,
                backups=[dict(name=n, size=s) for n, s in found])


def due(con, now: datetime | None = None) -> bool:
    from . import db
    now = now or datetime.now()
    return now.hour >= HOUR and db.get_meta(con, "backup_last_ok") != now.date().isoformat()


def run(con, who: str = "system") -> dict:
    """Make the backup, record it, and tell the admin (once a day) when it fails."""
    from . import db, logs
    try:
        r = make()
    except Exception as e:
        log.error("Backup failed: %s", e)
        logs.audit("Backup", who=who, result=f"failed: {str(e)[:200]}")
        _alert_once(con, str(e))
        raise
    db.set_meta(con, "backup_last_ok", date.today().isoformat())
    db.set_meta(con, "backup_last", datetime.now().isoformat(timespec="seconds"))
    log.info("Backup written: %s (%d files, %d KB)", r["file"], r["files"], r["size"] // 1024)
    logs.audit("Backup", who=who, file=r["file"], size_kb=r["size"] // 1024, removed=r["removed"], result="ok")
    return r


def _alert_once(con, error: str):
    from . import claude_auth, db, profiles, telegram
    key = f"backup_alert:{date.today().isoformat()}"
    if db.get_meta(con, key):
        return
    bots = profiles.admin_bots()
    if not bots:
        return
    try:
        link = claude_auth.link().rsplit("#", 1)[0] + "#logs"
        telegram.send_text(f"⚠️ Tonight's backup failed: {error[:300]}\nIt is tried again every 30 minutes. Details: {link}", bot=bots[0])
        db.set_meta(con, key, datetime.now().isoformat(timespec="seconds"))
    except Exception as e:
        log.error("Backup alert not sent: %s", str(e)[:200])
