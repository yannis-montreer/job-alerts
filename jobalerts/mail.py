"""Shared Gmail (IMAP) reading for the alert-email sources (Finn, LinkedIn), and the area filter
for their free-text locations. Mail is read read-only: nothing is marked as read. Only when
FINN_TRASH_READ / LINKEDIN_TRASH_READ is on are the alert emails that were read, and whose ads are
saved, moved to Gmail's Trash (kept 30 days there): nothing else is ever changed."""
import imaplib
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.header import decode_header, make_header

from . import db, profiles

log = logging.getLogger(__name__)

IMAP_HOST = "imap.gmail.com"
DEFAULT_LOOKBACK_DAYS = 3
MAX_LOOKBACK_DAYS = 14


def credentials():
    addr, pwd = os.getenv("GMAIL_ADDRESS", "").strip(), os.getenv("GMAIL_APP_PASSWORD", "").strip()
    return (addr, pwd) if addr and pwd else None


def since_for(con, meta_key: str, fallback_key: str | None = None) -> str:
    """IMAP date to search from: a few days back, or back to the last success after missed runs."""
    days = DEFAULT_LOOKBACK_DAYS
    last = db.get_meta(con, meta_key) or (db.get_meta(con, fallback_key) if fallback_key else None)
    if last:
        days = (datetime.now(timezone.utc) - datetime.fromisoformat(last)).days + 2
    return (datetime.now(timezone.utc) - timedelta(days=min(days, MAX_LOOKBACK_DAYS))).strftime("%d-%b-%Y")


def days_ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%d-%b-%Y")


def text_of(msg) -> str:
    for part in msg.walk():
        if part.get_content_type() == "text/plain":
            return part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
    return ""


def subject_of(msg) -> str:
    try:
        return str(make_header(decode_header(msg.get("Subject", ""))))
    except Exception:
        return str(msg.get("Subject", ""))


class Mail(tuple):
    """(subject, body) of one email, plus .uid ("<uidvalidity>:<uid>") to move it to the Trash later."""
    uid = ""


class MailText(str):
    """A plain-text body, plus .uid."""
    uid = ""


def _open(box: str, readonly: bool = True):
    creds = credentials()
    if not creds:
        raise RuntimeError("GMAIL_ADDRESS and GMAIL_APP_PASSWORD must both be set")
    m = imaplib.IMAP4_SSL(IMAP_HOST)
    try:
        m.login(*creds)
    except imaplib.IMAP4.error:
        _close(m)
        raise RuntimeError("Gmail refused the login: check the address and the app password") from None
    typ, _ = m.select(f'"{box}"', readonly=readonly)
    if typ != "OK":
        _close(m)
        raise RuntimeError(f"Gmail label not found: {box}")
    validity = (m.response("UIDVALIDITY")[1] or [b""])[0]
    return m, (validity or b"").decode()


def _close(m):
    try:
        m.logout()
    except Exception:
        pass


def alert_texts(sender: str, box: str, since: str) -> list[str]:
    """Plain-text bodies of the emails from `sender` since `since`, read-only."""
    out = []
    for mail in alert_messages(sender, box, since):
        t = MailText(mail[1])
        t.uid = getattr(mail, "uid", "")
        out.append(t)
    return out


def alert_messages(sender: str, box: str, since: str) -> list[tuple[str, str]]:
    """(subject, plain-text body) of the emails from `sender` since `since`, read-only."""
    m, validity = _open(box)
    try:
        typ, data = m.uid("SEARCH", None, f'(FROM "{sender}" SINCE "{since}")')
        texts = []
        for uid in (data[0] or b"").split():
            typ, msgdata = m.uid("FETCH", uid, "(BODY.PEEK[])")
            raw = next((x[1] for x in msgdata if isinstance(x, tuple)), None)
            if raw is None:
                continue
            msg = message_from_bytes(raw)
            item = Mail((subject_of(msg), text_of(msg)))
            item.uid = f"{validity}:{uid.decode()}"
            texts.append(item)
        return texts
    finally:
        _close(m)


def _capabilities(m) -> set:
    """What the server can do, asked after login (the list given before login is shorter)."""
    try:
        typ, data = m.capability()
        return set((data[0] or b"").decode().upper().split()) if typ == "OK" else set(m.capabilities)
    except Exception:
        return set(m.capabilities)


def trash_folder(m) -> str:
    """Gmail's Trash, whatever the account's language ([Gmail]/Trash, [Gmail]/Corbeille...)."""
    typ, lines = m.list()
    for line in lines or []:
        text = line.decode(errors="replace") if isinstance(line, bytes) else str(line)
        found = re.match(r'\((?P<flags>[^)]*)\) "[^"]*" (?P<name>.+)$', text)
        if found and "\\trash" in found["flags"].lower():
            return found["name"].strip()
    raise RuntimeError("Gmail's Trash folder not found")


def trash(box: str, uids) -> int:
    """Move these emails (uids from alert_messages, read in this same box) to Gmail's Trash.
    Emails from an older read of the box (other uidvalidity) are left alone. Returns how many moved."""
    uids = [u for u in dict.fromkeys(uids) if u]
    if not uids:
        return 0
    m, validity = _open(box, readonly=False)
    try:
        mine = [u.split(":", 1)[1] for u in uids if u.split(":", 1)[0] == validity]
        if not mine:
            return 0
        target = trash_folder(m)
        which = ",".join(mine)
        if "MOVE" in _capabilities(m):
            typ, _ = m.uid("MOVE", which, target)
        else:
            typ, _ = m.uid("COPY", which, target)
            if typ == "OK":
                m.uid("STORE", which, "+FLAGS", "(\\Deleted)")
                m.expunge()
        if typ != "OK":
            raise RuntimeError(f"Gmail did not move the emails to the Trash ({typ})")
        return len(mine)
    finally:
        _close(m)


def trash_read(con, box: str, uids, source: str) -> int:
    """After a read whose ads are saved: move those emails to the Trash. Never fails the run
    (the emails then just stay where they are, and are tried again at the next read)."""
    try:
        con.commit()
        n = trash(box, uids)
        if n:
            log.info("%s: %d alert email(s) moved to Gmail's Trash (%s)", source, n, box)
        return n
    except Exception as e:
        log.warning("%s: alert emails not moved to the Trash: %s", source, str(e)[:200])
        return 0


def by_mailbox(profile_list, attr: str) -> dict:
    """{mailbox: [profiles reading it]} for the given mailbox attribute (finn_mailbox...)."""
    out = {}
    for p in profile_list:
        out.setdefault(getattr(p, attr), []).append(p)
    return out


# ---------- area filter for free-text locations ----------

def _place_matches(part: str, name: str) -> bool:
    """`part` is the place `name` itself, or `name` followed by a qualifier ("Oslo sentrum",
    "Nes på Romerike"). Not "<name> i <somewhere>": that is another place with the same
    first word (e.g. "Nes i Ådal" in Buskerud is not Nes in Akershus)."""
    if part == name:
        return True
    if not part.startswith(name + " "):
        return False
    return not part[len(name) + 1:].startswith("I ")


def in_target(location: str, profile=None) -> bool:
    """Unknown location: keep it (the user decides). Otherwise one of its parts must be a
    target municipality or county of the profile (default: the current one)."""
    if not location:
        return True
    p = profile or profiles.current()
    names = p.target_municipalities | p.target_counties
    parts = [p.strip() for p in re.split(r"[,/;]| OG ", location.upper()) if p.strip()]
    return any(_place_matches(p, n) for p in parts for n in names)
