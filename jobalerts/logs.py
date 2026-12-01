"""Logs: one file per day and per kind, kept 90 days; the activity log; repeated-error alerts.

Kinds (files in logs/):
  runs       jobalerts-YYYY-MM-DD.log   the daily runs (sources, sorting, sending)
  dashboard  dashboard-YYYY-MM-DD.log   the always-on dashboard: Telegram listener, kits, errors
  boot       boot-YYYY-MM-DD.log        restart notices
  activity   activity-YYYY-MM-DD.jsonl  who did what: dashboard changes, logins, Telegram clicks, runs

Every process appends to the day's file (opened for each write), so several processes can share
a file and nothing has to be renamed at midnight. Secrets never go into the activity log: only
the fact that they changed.
"""
import collections
import hashlib
import json
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta

from . import config

log = logging.getLogger(__name__)

KINDS = {"activity": "activity", "runs": "jobalerts", "dashboard": "dashboard", "boot": "boot"}
KEEP_DAYS = 90
FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
DAY = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T]\d{2}:\d{2}")
FILE = re.compile(r"^(activity|jobalerts|dashboard|boot)-(\d{4}-\d{2}-\d{2})\.(log|jsonl)$")
ERROR = re.compile(r" (ERROR|CRITICAL) |^Traceback|\bTraceback \(most recent")
_write_lock = threading.Lock()


def path(kind: str, day: str | None = None):
    base = KINDS[kind]
    ext = "jsonl" if kind == "activity" else "log"
    return config.LOG_DIR / f"{base}-{day or date.today().isoformat()}.{ext}"


def _append(kind: str, text: str):
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    with _write_lock, open(path(kind), "a", encoding="utf-8") as f:
        f.write(text)


class DailyFileHandler(logging.Handler):
    """A logging handler writing to the day's file of one kind."""

    def __init__(self, kind: str):
        super().__init__()
        self.kind = kind
        self.setFormatter(logging.Formatter(FORMAT))

    def emit(self, record):
        try:
            _append(self.kind, self.format(record) + "\n")
        except Exception:
            self.handleError(record)


class DailyStream:
    """A file-like stream (for sys.stdout / sys.stderr of the always-on dashboard)."""

    def __init__(self, kind: str):
        self.kind = kind

    def write(self, s):
        if s:
            try:
                _append(self.kind, s)
            except OSError:
                pass
        return len(s or "")

    def flush(self):
        pass

    def isatty(self):
        return False


def setup(kind: str, console: bool = False, level=logging.INFO):
    """Root logging to the day's file of this kind (old single files are split by day first)."""
    split_old_files()
    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()
    root.addHandler(DailyFileHandler(kind))
    if console:
        sh = logging.StreamHandler()
        sh.setFormatter(logging.Formatter(FORMAT))
        root.addHandler(sh)


# ---------- old single files (jobalerts.log, dashboard.log, boot.log): split by day once ----------

def _entries(text: str, fallback_day: str):
    """(day, entry) pairs: an entry starts with a dated line; following lines (tracebacks) belong to it."""
    day, current = fallback_day, []
    for line in text.splitlines(keepends=True):
        m = DAY.match(line)
        if m and current:
            yield day, "".join(current)
            current = []
        if m:
            day = m.group(1)
        current.append(line)
    if current:
        yield day, "".join(current)


def split_old_files():
    """Move the content of the old undated files into the dated ones (older lines first)."""
    for kind in ("runs", "dashboard", "boot"):
        base = KINDS[kind]
        olds = [config.LOG_DIR / f"{base}.log.{i}" for i in range(9, 0, -1)] + [config.LOG_DIR / f"{base}.log"]
        olds = [p for p in olds if p.exists()]
        if not olds:
            continue
        try:
            by_day = collections.defaultdict(list)
            for p in olds:
                fallback = datetime.fromtimestamp(p.stat().st_mtime).date().isoformat()
                for day, entry in _entries(p.read_text(encoding="utf-8", errors="replace"), fallback):
                    by_day[day].append(entry)
            for day, entries in by_day.items():
                target = path(kind, day)
                existing = target.read_text(encoding="utf-8") if target.exists() else ""
                target.write_text("".join(entries) + existing, encoding="utf-8")
            for p in olds:
                p.unlink()
        except OSError as e:  # e.g. still open in another process: done next time
            log.info("Old %s log not split yet: %s", base, e)


def cleanup(keep_days: int = KEEP_DAYS) -> int:
    """Delete the day files older than `keep_days`. Returns how many."""
    if not config.LOG_DIR.exists():
        return 0
    limit = (date.today() - timedelta(days=keep_days)).isoformat()
    n = 0
    for p in config.LOG_DIR.iterdir():
        m = FILE.match(p.name)
        if m and m.group(2) < limit:
            try:
                p.unlink()
                n += 1
            except OSError:
                pass
    return n


# ---------- activity: who did what ----------

def audit(action: str, who: str = "", **details):
    """One line in today's activity log. Never fails the caller."""
    try:
        entry = {"ts": datetime.now().isoformat(timespec="seconds"), "who": who or "system", "action": action}
        entry.update({k: v for k, v in details.items() if v not in (None, "", [], {})})
        _append("activity", json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        log.warning("Activity not logged: %s", e)


# ---------- reading (the Logs page) ----------

def days() -> list[str]:
    found = set()
    if config.LOG_DIR.exists():
        for p in config.LOG_DIR.iterdir():
            m = FILE.match(p.name)
            if m:
                found.add(m.group(2))
    return sorted(found, reverse=True)


def read(kind: str, day: str, errors_only: bool = False, query: str = "", limit: int = 3000) -> dict:
    """Entries of one kind and day, newest first. Activity entries are dicts, others are text."""
    if kind not in KINDS or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day or ""):
        raise ValueError("Unknown log or day")
    p = path(kind, day)
    text = p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""
    q = (query or "").strip().lower()
    out = []
    if kind == "activity":
        for line in text.splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if errors_only and not str(e.get("result", "")).startswith(("refused", "failed")):
                continue
            if q and q not in line.lower():
                continue
            out.append(e)
    else:
        for _, entry in _entries(text, day):
            if errors_only and not ERROR.search(entry):
                continue
            if q and q not in entry.lower():
                continue
            out.append(entry.rstrip("\n"))
    out.reverse()
    return dict(entries=out[:limit], truncated=len(out) > limit)


def tail(kind: str, n: int = 60) -> list[str]:
    """The last lines of today's file (yesterday's too when today's is short)."""
    lines = []
    for d in (date.today() - timedelta(days=1), date.today()):
        p = path(kind, d.isoformat())
        if p.exists():
            with p.open("rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 64_000))
                lines += f.read().decode("utf-8", "replace").splitlines()
    return lines[-n:]


# ---------- the same error again and again: tell the admin once a day ----------

class RepeatAlert(logging.Handler):
    """Counts ERROR records; when the same one happens `threshold` times within `window_s`, calls
    `notify(count, minutes, message, key)` in a thread. Telegram sending is in `notify`."""

    def __init__(self, notify, threshold: int = 5, window_s: int = 1800, clock=time.monotonic):
        super().__init__(level=logging.ERROR)
        self.notify, self.threshold, self.window_s, self.clock = notify, threshold, window_s, clock
        self.seen = collections.defaultdict(collections.deque)
        self._busy = threading.local()

    @staticmethod
    def signature(record) -> str:
        msg = record.getMessage().splitlines()[0] if record.getMessage() else ""
        msg = re.sub(r"0x[0-9a-f]+|\d+", "#", msg)  # numbers and ids vary between occurrences
        return f"{record.name}: {msg[:160]}"

    def emit(self, record):
        if getattr(self._busy, "on", False) or record.name == __name__:
            return  # never about our own alert
        key = self.signature(record)
        now = self.clock()
        q = self.seen[key]
        q.append(now)
        while q and now - q[0] > self.window_s:
            q.popleft()
        if len(q) >= self.threshold:
            count = len(q)
            q.clear()
            message = record.getMessage()[:400]
            threading.Thread(target=self._send, args=(count, message, key), daemon=True).start()

    def _send(self, count, message, key):
        self._busy.on = True
        try:
            self.notify(count, self.window_s // 60, message, key)
        except Exception as e:
            log.warning("Repeated-error alert not sent: %s", type(e).__name__)
        finally:
            self._busy.on = False


def notify_admin(count: int, minutes: int, message: str, key: str):
    """Telegram to the admin, at most once a day for the same error."""
    from . import claude_auth, db, listener, profiles, telegram
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
    con = db.connect()
    try:
        meta = f"error_alert:{digest}"
        today = date.today().isoformat()
        if db.get_meta(con, meta) == today:
            return
        bots = profiles.admin_bots()
        if not bots:
            return
        db.set_meta(con, meta, today)
    finally:
        con.close()
    logs_link = claude_auth.link().rsplit("#", 1)[0] + "#logs"
    text = (f"⚠️ The same error happened {count} times in {minutes} minutes:\n{listener.safe(message)}\n\n"
            f"Details on the Logs page: {logs_link}\n(Next alert for this error: tomorrow at the earliest.)")
    telegram.api("sendMessage", bot=bots[0], chat_id=bots[0].chat_id, text=text)
    audit("Repeated error: admin alerted", who="system", error=listener.safe(message)[:200], count=count)
