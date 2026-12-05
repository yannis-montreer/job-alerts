"""Local setup and status dashboard.

  python -m jobalerts.dashboard            opens http://127.0.0.1:8765 in your browser
                                           (or a free port if 8765 is taken)
  python -m jobalerts.dashboard --port N   prefer another port

  python -m jobalerts.dashboard --service  always-on mode (scheduled task at logon): fixed port
                                           DASHBOARD_PORT (default 8787), no window, no browser

It only listens on 127.0.0.1 (this computer). Every API call must carry a random token that
is generated at start and embedded in the page, and the Host header is checked, so other
websites open in your browser cannot use it.

Phone access: `tailscale serve` forwards https://<your-pc>.<tailnet>.ts.net:<port> to it. That
host name must be set as DASHBOARD_REMOTE_HOST, and requests that come through it need a
login with the dashboard password (a session cookie, 30 days). The same host can also be put on
Tailscale Funnel (public, e.g. port 10000): then the password is the only lock, so it must be
long; every remote login and every lock-out is reported on Telegram, and the always-on mode is
served by waitress rather than Flask's development server.
"""
import argparse
import base64
import hashlib
import html as htmllib
import importlib
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import dotenv_values, load_dotenv
from flask import Flask, abort, g, jsonify, redirect, request, send_file, session
from werkzeug.security import check_password_hash, generate_password_hash

from . import coldstart, config, cvdocs, db, finn, linkedin, listener, logs, preferences, profiles, telegram, texts, totp, triage, users

ROOT = config.ROOT
ENV_PATH = ROOT / ".env"
ENV_EXAMPLE = ROOT / ".env.example"
PROFILE_EXAMPLE = ROOT / "profile.example.md"
PAGE = Path(__file__).with_name("dashboard.html")
PAGE_FR = Path(__file__).with_name("dashboard_fr.json")
PYTHONW = ROOT / ".venv" / "Scripts" / "pythonw.exe"
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
DEFAULT_PORT = 8765
SERVICE_PORT = 8787  # always-on mode; DASHBOARD_PORT in .env overrides it
STATIC = Path(__file__).with_name("static")
MIN_PASSWORD = 12  # the dashboard may be public (Tailscale Funnel)
PUBLIC_PATHS = {"/login", "/manifest.webmanifest", "/sw.js", "/icon-192.png", "/icon-512.png", "/apple-touch-icon.png"}
TAILSCALE = [shutil.which("tailscale") or r"C:\Program Files\Tailscale\tailscale.exe"]

SECRET_KEYS = {"TELEGRAM_BOT_TOKEN", "GMAIL_APP_PASSWORD", "NAV_TOKEN", "GEMINI_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "APIFY_TOKEN"}
PLAIN_KEYS = {"CANDIDATE_NAME", "LANGUAGE", "TELEGRAM_CHAT_ID", "GMAIL_ADDRESS", "GMAIL_FINN_LABEL",
              "TARGET_MUNICIPALITIES", "TARGET_COUNTIES", "AI_PROVIDER", "GEMINI_MODEL",
              "FINN_FETCH_PAGES", "FINN_CONTACT_EMAIL", "LINKEDIN_FETCH_PAGES", "LINKEDIN_CONTACT_EMAIL", "LINKEDIN_APIFY",
              "NORWEGIAN_REQUIRED", "MESSAGE_MIN_SCORE", "DIGEST_MIN_SCORE",
              "SOURCE_NAV", "SOURCE_FINN", "SOURCE_LINKEDIN", "GMAIL_LINKEDIN_LABEL", "DASHBOARD_LANGUAGE",
              "FINN_TRASH_READ", "LINKEDIN_TRASH_READ",
              "MIDDLEMAN_SITES"}
# Settings of the selected profile (profiles.json) or of its bot, not of .env.
PROFILE_KEYS = {"CANDIDATE_NAME", "LANGUAGE", "MESSAGE_MIN_SCORE", "DIGEST_MIN_SCORE", "NORWEGIAN_REQUIRED",
                "GMAIL_FINN_LABEL", "FINN_SUBJECT", "GMAIL_LINKEDIN_LABEL", "LINKEDIN_SUBJECT", "LINKEDIN_SEARCH", "TELEGRAM_CHAT_ID", "PROFILE_NAME", "BOT", "BOT_NAME", "COPY_BOT"}
BOOL_KEYS = {"FINN_FETCH_PAGES", "LINKEDIN_FETCH_PAGES", "LINKEDIN_APIFY", "SOURCE_NAV", "SOURCE_FINN", "SOURCE_LINKEDIN", "FINN_TRASH_READ", "LINKEDIN_TRASH_READ"}
AREA_GROUPS = {
    "Oslo": ["OSLO"],
    "Akershus": sorted(config.AKERSHUS),
    "Nearby": sorted(config.NEARBY),
}
DEFAULT_MUNICIPALITIES = {"OSLO"} | config.AKERSHUS | config.NEARBY
DEFAULT_COUNTIES = {"OSLO", "AKERSHUS"}

app = Flask(__name__)
app.config.update(MAX_CONTENT_LENGTH=12 * 1024 * 1024, SESSION_COOKIE_NAME="jobalerts_session", SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SAMESITE="Lax", PERMANENT_SESSION_LIFETIME=timedelta(days=30))
TOKEN = secrets.token_urlsafe(24)
_login_failures: dict[str, list[float]] = {}  # username -> times of wrong passwords
_totp = {"last_step": -1, "pending": None, "pending_at": 0.0}  # last code used; secret being set up
CODE_STEP_S = 300  # after the password, the authenticator code must come within 5 minutes
LOGIN_ALERTS_KEY = "DASHBOARD_LOGIN_ALERTS"  # "all" (default): every attempt; "success": logins and repeated failures only
FAIL_ALERTS_MAX = 10  # failed-attempt alerts per 10 minutes, then one "muted" notice (an attack must not flood Telegram)
_fail_alerts: dict = {"times": [], "muted": False, "paused": {}}
PORT = DEFAULT_PORT
_run = {"proc": None, "mode": None, "started": None}


# ---------- security: local, or your Tailscale address with a password; token required ----------

def service_port() -> int:
    raw = os.getenv("DASHBOARD_PORT", "").strip()
    return int(raw) if raw.isdigit() else SERVICE_PORT


def _setting(key: str) -> str:
    """Read from .env each time: another dashboard window may have changed it."""
    return (env_values().get(key) or os.getenv(key, "")).strip()


def remote_host() -> str:
    return _setting("DASHBOARD_REMOTE_HOST").lower()


def is_local() -> bool:
    return request.host in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")


def is_remote() -> bool:
    host = remote_host()
    return bool(host) and request.host.lower().split(":")[0] == host


def password_hash() -> str:
    raw = _setting("DASHBOARD_PASSWORD_HASH")
    try:
        return base64.urlsafe_b64decode(raw.encode()).decode() if raw else ""
    except ValueError:
        return ""


def _fingerprint(h: str) -> str:  # changing the password logs every phone out
    return hashlib.sha256(h.encode()).hexdigest()[:24]


def totp_secret() -> str:
    return _setting("DASHBOARD_TOTP_SECRET")


def _admin_fingerprint(h: str) -> str:
    """Turning the authenticator on or off also logs the admin's phones out."""
    secret = totp_secret()
    return _fingerprint(h + "|totp:" + secret) if secret else _fingerprint(h)


def account() -> dict | None:
    """Who uses the dashboard: the admin (on this computer, or with the admin password) or a user
    (users.json), or None when a remote visitor is not logged in. Changing a password logs out
    the sessions made with the old one."""
    if is_local():
        return dict(role="admin", id=users.ADMIN, username=users.ADMIN)
    auth = str(session.get("auth", ""))
    uid = session.get("uid") or users.ADMIN  # sessions from before users existed are the admin's
    if uid == users.ADMIN:
        h = password_hash()
        if h and secrets.compare_digest(auth, _admin_fingerprint(h)):
            return dict(role="admin", id=uid, username=users.ADMIN)
        return None
    u = users.get(uid)
    if u and u.password_hash and secrets.compare_digest(auth, _fingerprint(u.password_hash)):
        return dict(role="user", id=u.id, username=u.username, profiles=u.profile_ids(), language=u.language,
                    must_change=u.must_change)
    return None


def logged_in() -> bool:
    return account() is not None


def is_user() -> bool:
    a = getattr(g, "account", None)
    return bool(a) and a["role"] == "user"


# What a user (not the admin) may call; everything else is the admin's. A user works only on the
# profiles the admin assigned to them.
USER_ROUTES = {
    ("GET", "/"), ("GET", "/logout"), ("GET", "/api/account"), ("POST", "/api/account"),
    ("GET", "/api/settings"), ("POST", "/api/settings"), ("POST", "/api/bots"), ("GET", "/api/status"),
    ("POST", "/api/telegram/detect"), ("POST", "/api/telegram/test"), ("POST", "/api/language"),
    ("GET", "/api/cv"), ("POST", "/api/cv/upload"), ("POST", "/api/cv/facts"), ("POST", "/api/cv/layout"),
    ("POST", "/api/cv/layout/reset"), ("GET", "/api/cv/preview"), ("GET", "/api/cv/original"),
    ("GET", "/api/applications/file"), ("GET", "/api/preferences"), ("POST", "/api/preferences"),
    ("GET", "/api/feedback"), ("GET", "/api/profile"), ("POST", "/api/profile"),
    ("GET", "/api/schedule"), ("POST", "/api/schedule"), ("POST", "/api/run"), ("GET", "/api/run"),
    ("GET", "/api/history"),
}
MUST_CHANGE_ROUTES = {("GET", "/"), ("GET", "/logout"), ("GET", "/api/account"), ("POST", "/api/account")}
NO_PROFILE_ROUTES = {("GET", "/"), ("GET", "/logout"), ("GET", "/api/account"), ("POST", "/api/account"),
                     ("GET", "/api/settings")}


def _deny(message: str):
    if request.path.startswith("/api/"):
        return jsonify(ok=False, error=message), 403
    abort(403)


def ensure_secret_key():
    if not app.secret_key:
        key = os.getenv("DASHBOARD_SECRET", "").strip()
        if not key:
            key = secrets.token_urlsafe(32)
            write_env({"DASHBOARD_SECRET": key})
        app.secret_key = key


@app.before_request
def _guard():
    local, remote = is_local(), is_remote()
    if not (local or remote):
        abort(403)  # blocks DNS-rebinding tricks from other websites
    if remote:
        ensure_secret_key()
    g.account = account()
    if remote and request.path not in PUBLIC_PATHS and g.account is None:
        if request.path.startswith("/api/"):
            abort(401)
        return redirect("/login")
    if request.path.startswith("/api/") and request.headers.get("X-Token") != TOKEN:
        abort(403)
    # The profile picked in the page (each request works on it).
    pid = request.headers.get("X-Profile", "")
    if is_user() and request.path not in PUBLIC_PATHS:
        key = (request.method, request.path)
        if key not in USER_ROUTES:
            return _deny("Only the admin can do this")
        if g.account.get("must_change") and key not in MUST_CHANGE_ROUTES:
            return _deny("Choose your own password first (My account)")
        own = g.account["profiles"]
        pid = pid or (own[0] if own else "")
        if pid and pid not in own:
            return _deny("This profile is not yours")
        if not pid and key not in NO_PROFILE_ROUTES:
            return _deny("No alert is assigned to you yet: ask the admin")
    profiles._local.profile = profiles.get(pid) if pid else None


@app.teardown_request
def _profile_done(exc=None):
    profiles._local.profile = None


@app.after_request
def _audit(resp):
    """Every change made on the dashboard goes to the activity log: who, from where, what (never a
    secret's value), and whether it was refused."""
    try:
        if request.method != "POST" or not (request.path.startswith("/api/") or request.path == "/login"):
            return resp
        if request.path == "/login":
            who = request.form.get("username", "").strip().lower()[:30] or users.ADMIN
            changes = {}
        else:
            acc = getattr(g, "account", None) or {}
            who = acc.get("username") or "?"
            changes = _audit_summary(request.get_json(silent=True) or {})
        files = [f.filename for f in request.files.values() if f.filename]
        if resp.status_code < 400:
            result = "ok"
        else:
            err = ""
            if resp.is_json:
                err = str((resp.get_json(silent=True) or {}).get("error", ""))[:200]
            result = f"refused ({resp.status_code})" + (f": {err}" if err else "")
        profile = request.headers.get("X-Profile", "")
        if profile:
            p = profiles.get(profile)
            profile = f"{p.name or p.id} ({p.id})" if p else profile
        logs.audit(AUDIT_LABELS.get(request.path, request.path), who=who,
                   source="this computer" if is_local() else _client(), profile=profile,
                   changes=changes, files=files, note=getattr(g, "audit_note", ""), result=result)
    except Exception as e:  # the log must never break the page
        print(f"activity log failed: {type(e).__name__}")
    return resp


AUDIT_LABELS = {
    "/login": "Login", "/api/coldstart/count": "Cold start: ads counted", "/api/coldstart/start": "Cold start: sorting started",
    "/api/coldstart/stop": "Cold start stopped", "/api/schedule/mailread": "Early email read changed", "/api/settings": "Settings saved", "/api/profile": "Profile text saved",
    "/api/preferences": "Preferences saved", "/api/schedule": "Schedule changed", "/api/run": "Run started from the dashboard",
    "/api/profiles": "Profile created", "/api/profiles/delete": "Profile deleted", "/api/bots": "Bot added (by a user)",
    "/api/bots/add": "Bot added", "/api/bots/update": "Bot changed", "/api/bots/assign": "Bot alerts changed",
    "/api/bots/delete": "Bot removed", "/api/bots/check": "Bot token checked", "/api/bots/detect": "Bot chat detection",
    "/api/bots/test": "Bot test message", "/api/telegram/test": "Telegram test message",
    "/api/telegram/detect": "Telegram chat detection", "/api/users": "User created", "/api/users/update": "User changed",
    "/api/users/delete": "User deleted", "/api/account": "Own password changed", "/api/language": "Language changed",
    "/api/2fa/start": "Authenticator setup started", "/api/2fa/confirm": "Authenticator turned on",
    "/api/2fa/disable": "Authenticator turned off", "/api/2fa/recovery": "Recovery codes renewed",
    "/api/remote": "Phone access changed", "/api/heartbeat": "Down alert changed", "/api/claude/token": "Claude token changed",
    "/api/cv/upload": "CV uploaded", "/api/profile/draft": "Profile text drafted from the CV", "/api/cv/facts": "CV facts saved", "/api/cv/layout": "CV layout saved",
    "/api/cv/layout/reset": "CV layout reset", "/api/gmail/test": "Gmail test",
}
_SECRET_FIELD = re.compile(r"token|password|secret|key|hash|code|^current$|^new$|^url$", re.I)


def _audit_summary(body: dict) -> dict:
    """What was sent, readable and short; secret fields only say that they changed."""
    out = {}
    for k, v in body.items():
        if k == "clear" and isinstance(v, list):
            out["cleared"] = ", ".join(map(str, v))[:200]
        elif _SECRET_FIELD.search(k):
            out[k] = "(changed)" if str(v or "").strip() else "(unchanged)"
        elif isinstance(v, (dict, list)):
            text = json.dumps(v, ensure_ascii=False)
            out[k] = text if len(text) <= 200 else text[:200] + "…"
        else:
            text = str(v)
            out[k] = text if len(text) <= 120 else text[:120] + "…"
    return out


@app.after_request
def _headers(resp):
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'"
    if is_remote():
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    return resp


def notice_bots() -> list:
    """The admin's bots that can receive security notices (the first one is used)."""
    return profiles.admin_bots()


def alert_owner(text: str):
    """A short security notice on Telegram (first bot), in the background; never fails."""
    def send():
        try:
            bots = notice_bots()
            if bots:
                telegram.api("sendMessage", bot=bots[0], chat_id=bots[0].chat_id, text=text)
        except Exception:
            pass
    threading.Thread(target=send, daemon=True).start()


def login_alerts() -> str:
    return "success" if _setting(LOGIN_ALERTS_KEY).lower() == "success" else "all"


def _device() -> str:
    """A short description of the browser that tried, from its User-Agent (no outside lookup)."""
    ua = request.headers.get("User-Agent", "")
    for key, label in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows"),
                       ("Macintosh", "Mac"), ("Linux", "Linux"), ("curl", "curl (a script)"), ("python", "Python (a script)")):
        if key.lower() in ua.lower():
            return label
    return "".join(ch for ch in ua[:40] if ch.isprintable()) or "no browser name"


def _where() -> str:
    return f"from {_client()}, {_device()}, {datetime.now():%d.%m %H:%M:%S}"


def alert_attempt(text: str):
    """A failed login attempt on Telegram, when every attempt is notified; at most FAIL_ALERTS_MAX
    per 10 minutes, then one notice that the rest are muted (they still go to the activity log)."""
    if login_alerts() != "all":
        return
    now = time.time()
    a = _fail_alerts
    a["times"] = [t for t in a["times"] if now - t < 600]
    if not a["times"]:
        a["muted"] = False
    if len(a["times"]) >= FAIL_ALERTS_MAX:
        if not a["muted"]:
            a["muted"] = True
            alert_owner(f"🚨 Dashboard: more than {FAIL_ALERTS_MAX} failed logins in 10 minutes: probably an attack. "
                        "The next ones are not sent here for 10 minutes (they are in Logs → Activity). "
                        "Logins are paused after 5 wrong tries per name. To shut the door now, turn the public access off.")
        return
    a["times"].append(now)
    alert_owner(text)


def _client() -> str:
    """Where a remote request comes from, as told by Tailscale (Funnel/Serve set this header)."""
    return (request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            or request.headers.get("Tailscale-User-Login", "") or "unknown")


class UserError(Exception):
    pass


@app.errorhandler(UserError)
def _user_error(e):
    return jsonify(ok=False, error=str(e)), 400


@app.errorhandler(Exception)
def _any_error(e):
    if hasattr(e, "code") and isinstance(getattr(e, "code"), int):  # HTTP errors (403...)
        return jsonify(ok=False, error=str(e)), e.code
    return jsonify(ok=False, error=f"{type(e).__name__}: {telegram_safe(str(e))}"), 500


def telegram_safe(text: str) -> str:
    return listener.safe(text)


# ---------- .env ----------

def _quote(value: str) -> str:
    if "\n" in value or "\r" in value:
        raise UserError("Values must fit on one line")
    if value == "" or re.fullmatch(r"[A-Za-z0-9_.:@,/+\-]+", value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def write_env(updates: dict):
    """Set keys in .env, keeping every other line and comment."""
    if not ENV_PATH.exists():
        shutil.copyfile(ENV_EXAMPLE, ENV_PATH) if ENV_EXAMPLE.exists() else ENV_PATH.write_text("", encoding="utf-8")
    lines = ENV_PATH.read_text(encoding="utf-8").splitlines()
    done = set()
    for i, line in enumerate(lines):
        m = re.match(r"\s*([A-Z_][A-Z0-9_]*)\s*=", line)
        if m and m.group(1) in updates and m.group(1) not in done:
            lines[i] = f"{m.group(1)}={_quote(updates[m.group(1)])}"
            done.add(m.group(1))
    lines += [f"{k}={_quote(v)}" for k, v in updates.items() if k not in done]
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    reload_settings()


def reload_settings():
    load_dotenv(ENV_PATH, override=True)
    importlib.reload(config)  # same module object: every importer sees the new values


def env_values() -> dict:
    return {k: (v or "") for k, v in dotenv_values(ENV_PATH).items()} if ENV_PATH.exists() else {}


def _flag(env: dict, key: str, default: bool) -> bool:
    raw = (env.get(key) or "").strip().lower()
    return default if not raw else raw in ("1", "true", "yes", "on")


def _split(raw: str) -> set[str]:
    return {x.strip().upper() for x in (raw or "").split(",") if x.strip()}


# ---------- checks ----------

def claude_status() -> dict:
    from . import claude_auth
    return claude_auth.status(triage.CLAUDE_EXE)


def powershell(command: str, timeout: int = 60) -> str:
    full = "[Console]::OutputEncoding = [Text.Encoding]::UTF8; $ErrorActionPreference = 'Stop'; " + command
    # Bypass for this process only: the tool's own .ps1 scripts are not signed.
    proc = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", full],
                          capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    if proc.returncode != 0:
        raise UserError((proc.stderr or proc.stdout).strip()[:400] or "PowerShell failed")
    return proc.stdout


def _ps_str(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def list_tasks() -> list[dict]:
    """Scheduled tasks that run jobalerts from this folder, whatever their name."""
    out = powershell(
        "$root = " + _ps_str(str(ROOT)) + "; "
        "$list = @(Get-ScheduledTask | Where-Object { @($_.Actions | Where-Object { "
        "$_.Arguments -like '*jobalerts.run*' -and $_.WorkingDirectory -eq $root }).Count -gt 0 } | ForEach-Object { "
        "$i = Get-ScheduledTaskInfo -TaskName $_.TaskName -TaskPath $_.TaskPath; $t = $_.Triggers | Select-Object -First 1; "
        "[pscustomobject]@{ name = $_.TaskName; path = $_.TaskPath; args = $_.Actions[0].Arguments; state = [string]$_.State; "
        "start = $(if ($t) { ([datetime]$t.StartBoundary).ToString('HH:mm') } else { '' }); "
        "every = $(if ($t -and $t.Repetition.Interval) { [string]$t.Repetition.Interval } else { '' }); "
        "next = $(if ($i.NextRunTime) { $i.NextRunTime.ToString('yyyy-MM-dd HH:mm') } else { '' }); "
        "last = $(if ($i.LastRunTime -and $i.LastRunTime.Year -gt 2000) { $i.LastRunTime.ToString('yyyy-MM-dd HH:mm') } else { '' }); "
        "result = $i.LastTaskResult } }); ConvertTo-Json -InputObject $list -Compress"
    )
    data = json.loads(out or "[]")
    for t in data:
        args = t.get("args") or ""
        m = re.search(r"--profile\s+(\S+)", args)
        t["profile"] = m.group(1) if m else None
        t["kind"] = ("catch-up" if "--collect-only" in args else "email read" if "--mail-only" in args
                     else "profile" if m else "full run")
    return data


# ---------- schedule: one task per profile (its message time), plus the shared backup click check ----------

TASK_PREFIX = "JobAlerts"
HHMM = re.compile(r"([01]\d|2[0-3]):[0-5]\d")


def schedule_task(name: str, arguments: str = "", at: str = "07:30", every_minutes: int = 0,
                  for_hours: float = 0, limit_minutes: int = 30, remove: bool = False) -> str:
    script = ROOT / "schedule_task.ps1"
    cmd = f"& {_ps_str(str(script))} -Name {_ps_str(name)}"
    if remove:
        return powershell(cmd + " -Remove", timeout=60)
    cmd += (f" -Arguments {_ps_str(arguments)} -At {_ps_str(at)} -EveryMinutes {int(every_minutes)}"
            f" -ForHours {float(for_hours)} -LimitMinutes {int(limit_minutes)}")
    return powershell(cmd, timeout=60)


def effective_time(p, legacy_start: str = "") -> str:
    return p.send_time or legacy_start or "07:30"


def schedule_state(tasks=None) -> dict:
    tasks = list_tasks() if tasks is None else tasks
    legacy = [t for t in tasks if t["kind"] == "full run"]
    by_profile = {t["profile"]: t for t in tasks if t["kind"] == "profile"}
    catchup = next((t for t in tasks if t["kind"] == "catch-up"), None)
    early = next((t for t in tasks if t["kind"] == "email read"), None)
    rows = []
    for p in profiles.all_profiles():
        task = by_profile.get(p.id) or (legacy[0] if legacy else None)
        rows.append(dict(id=p.id, name=p.name or p.id, time=effective_time(p, legacy[0]["start"] if legacy else ""),
                         scheduled=bool(task), next=(task or {}).get("next", ""), last=(task or {}).get("last", ""),
                         result=(task or {}).get("result")))
    return dict(profiles=rows, catchup=catchup and {k: catchup[k] for k in ("start", "every", "next", "last", "result")},
                mailread=early and {k: early[k] for k in ("start", "next", "last", "result")},
                dashboard=service_running())


def ensure_profile_tasks():
    """One task per profile at its message time; the old all-profiles morning task is removed."""
    tasks = list_tasks()
    legacy = [t for t in tasks if t["kind"] == "full run"]
    legacy_start = legacy[0]["start"] if legacy else ""
    data = profiles.load()
    for p in data["profiles"]:
        p.send_time = effective_time(p, legacy_start)
    profiles.save(data)
    by_profile = {t["profile"]: t for t in tasks if t["kind"] == "profile"}
    for p in data["profiles"]:
        task = by_profile.get(p.id)
        if not task or task["start"] != p.send_time:
            if task and task["name"] != f"{TASK_PREFIX}-{p.id}":
                schedule_task(task["name"], remove=True)
            schedule_task(f"{TASK_PREFIX}-{p.id}", f"-m jobalerts.run --profile {p.id}", p.send_time)
    ids = {p.id for p in data["profiles"]}
    for t in tasks:
        if t["kind"] == "full run" or (t["kind"] == "profile" and t["profile"] not in ids):
            schedule_task(t["name"], remove=True)


def log_tail(n: int = 60) -> list[str]:
    lines = logs.tail("runs", 2000)
    return [telegram_safe(line) for line in lines[-n:]]


def last_runs() -> list[str]:
    return [line for line in log_tail(400) if "===" in line or "failed" in line or "échoué" in line][-6:]


def db_stats() -> dict:
    """Numbers for the selected profile."""
    pid = profiles.current().id
    con = db.connect()
    q = lambda sql: con.execute(sql, {"p": pid}).fetchone()[0]  # noqa: E731
    last = "d.id=(SELECT MAX(id) FROM decisions WHERE uuid=d.uuid AND profile_id=:p)"
    try:
        return dict(
            ads=q("SELECT count(*) FROM matches WHERE profile_id=:p"),
            sorted=q("SELECT count(*) FROM matches WHERE profile_id=:p AND triaged_at IS NOT NULL"),
            relevant=q("SELECT count(*) FROM matches WHERE profile_id=:p AND relevant=1"),
            sent=q("SELECT count(*) FROM matches WHERE profile_id=:p AND sent_at IS NOT NULL"),
            kept=q(f"SELECT count(DISTINCT uuid) FROM decisions d WHERE profile_id=:p AND decision='keep' AND {last}"),
            rejected=q(f"SELECT count(DISTINCT uuid) FROM decisions d WHERE profile_id=:p AND decision='reject' AND {last}"),
            last_nav=db.get_meta(con, "nav_last_success"),
        )
    finally:
        con.close()


def profile_issue(p) -> str:
    return profiles.issue(p)


def profile_state() -> dict:
    p = profiles.current().profile_path
    if not p.exists():
        return dict(exists=False, is_template=True)
    text = p.read_text(encoding="utf-8")
    tmpl = PROFILE_EXAMPLE.read_text(encoding="utf-8") if PROFILE_EXAMPLE.exists() else ""
    return dict(exists=True, is_template=text.strip() == tmpl.strip(), chars=len(text))


# ---------- API ----------

@app.get("/")
def page():
    html = PAGE.read_text(encoding="utf-8")
    ui = env_values().get("DASHBOARD_LANGUAGE", "").strip().lower()
    if is_user() and g.account.get("language"):
        ui = g.account["language"]
    me = json.dumps(dict(role=g.account["role"], username=g.account["username"],
                         must_change=bool(g.account.get("must_change"))) if g.account else {})
    fr = json.dumps(json.loads(PAGE_FR.read_text(encoding="utf-8")), ensure_ascii=False).replace("</", "<\\/")
    html = html.replace("{{TOKEN}}", TOKEN).replace("{{UI_LANG}}", ui if ui in ("en", "fr") else "en").replace("{{FR}}", fr)
    html = html.replace("{{REMOTE}}", "true" if is_remote() else "false").replace("{{ME}}", me.replace("</", "<\\/"))
    return html, 200, {"Content-Type": "text/html; charset=utf-8"}


USER_VALUE_KEYS = ("CANDIDATE_NAME", "LANGUAGE", "MESSAGE_MIN_SCORE", "DIGEST_MIN_SCORE", "NORWEGIAN_REQUIRED",
                   "TELEGRAM_CHAT_ID", "PROFILE_NAME", "BOT", "BOT_NAME")
USER_SETTING_KEYS = {"CANDIDATE_NAME", "LANGUAGE", "MESSAGE_MIN_SCORE", "DIGEST_MIN_SCORE", "NORWEGIAN_REQUIRED", "area"}


@app.get("/api/settings")
def get_settings():
    if is_user() and not g.account["profiles"]:
        return jsonify(ok=True, me=dict(role="user", username=g.account["username"]), values={}, secrets_set={},
                       area=None, env_exists=True, profile="", profiles=[], bots=[])
    env = env_values()
    munis = _split(env.get("TARGET_MUNICIPALITIES")) or DEFAULT_MUNICIPALITIES
    counties = _split(env.get("TARGET_COUNTIES")) or DEFAULT_COUNTIES
    known = {m for g in AREA_GROUPS.values() for m in g}
    p = profiles.current()
    bot = profiles.get_bot(p.bot)
    munis, counties = p.target_municipalities, p.target_counties
    values = {k: env.get(k, "") for k in PLAIN_KEYS}
    values.update(CANDIDATE_NAME=p.candidate, LANGUAGE=p.language, MESSAGE_MIN_SCORE=str(p.message_min),
                  DIGEST_MIN_SCORE=str(p.digest_min), NORWEGIAN_REQUIRED=p.norwegian,
                  GMAIL_FINN_LABEL=p.finn_label, FINN_SUBJECT=p.finn_subject, GMAIL_LINKEDIN_LABEL=p.linkedin_label,
                  LINKEDIN_SEARCH=p.linkedin_search, LINKEDIN_SUBJECT=p.linkedin_subject,
                  TELEGRAM_CHAT_ID=bot.chat_id if bot else "", PROFILE_NAME=p.name, BOT=p.bot, COPY_BOT=p.copy_bot,
                  BOT_NAME=bot.name if bot else "")
    secrets_set = {k: bool(env.get(k)) for k in SECRET_KEYS}
    secrets_set["TELEGRAM_BOT_TOKEN"] = bool(bot and bot.token)
    if is_user():  # only this user's profiles and own bot, no machine settings
        own = set(g.account["profiles"])
        bot = _my_bot()
        values.update(TELEGRAM_CHAT_ID=bot.chat_id if bot else "", BOT=bot.id if bot else "",
                      BOT_NAME=bot.name if bot else "")
        return jsonify(
            ok=True, me=dict(role="user", username=g.account["username"]),
            values={k: values[k] for k in USER_VALUE_KEYS},
            secrets_set={"TELEGRAM_BOT_TOKEN": bool(bot and bot.token)},
            admin_bot=_admin_bot_for_user(),
            area=dict(groups=AREA_GROUPS, selected=sorted(munis & known), extra=sorted(munis - known),
                      counties=sorted(counties)),
            env_exists=True, profile=p.id,
            profiles=[dict(id=x.id, name=x.name or x.id, issue=profile_issue(x)) for x in profiles.all_profiles() if x.id in own],
            bots=[bot.public()] if bot else [],
        )
    return jsonify(
        me=dict(role="admin", username=users.ADMIN),
        ok=True,
        values=values,
        secrets_set=secrets_set,
        area=dict(groups=AREA_GROUPS, selected=sorted(munis & known), extra=sorted(munis - known),
                  counties=sorted(counties)),
        env_exists=ENV_PATH.exists(),
        profile=p.id,
        profiles=[dict(id=x.id, name=x.name or x.id, issue=profile_issue(x)) for x in profiles.all_profiles()],
        bots=[dict(b.public(), handle=bot_handle(b)) for b in profiles.all_bots()],
    )


def _user_settings(body: dict) -> dict:
    """What a user may change: their profile's settings, and a bot that is not set up yet
    (token, chat, name). Unchanged values of other fields are ignored; changed ones refused."""
    p = profiles.current()
    bot = _my_bot()  # the admin's bot counts as none: the user adds their own (+ New bot)
    ready = bool(bot and bot.token and str(bot.chat_id).strip())
    current = dict(PROFILE_NAME=p.name, BOT=bot.id if bot else "", BOT_NAME=bot.name if bot else "",
                   TELEGRAM_CHAT_ID=str(bot.chat_id).strip() if bot else "")
    locked = "This bot is already set up: only the admin can change it"
    out = {}
    for k, v in body.items():
        value = str(v or "").strip() if k != "area" else v
        if k in USER_SETTING_KEYS:
            out[k] = v
        elif k == "TELEGRAM_BOT_TOKEN":
            if value:
                if bot is None:
                    raise UserError("Add a bot to this profile first (+ New bot)")
                if bot.token:
                    raise UserError(locked)
                out[k] = value
        elif k in ("TELEGRAM_CHAT_ID", "BOT_NAME") and value != current[k]:
            if bot is None:
                raise UserError("Add a bot to this profile first (+ New bot)")
            if (k == "TELEGRAM_CHAT_ID" and current[k]) or ready:
                raise UserError(locked)
            out[k] = value
        elif k in current and value == current[k]:
            continue
        else:
            raise UserError("Only the admin can change this setting")
    return out


@app.post("/api/settings")
def save_settings():
    body = request.get_json(force=True) or {}
    if is_user():
        body = _user_settings(body)
    updates = {}
    for k in (PLAIN_KEYS | PROFILE_KEYS) - {"TARGET_MUNICIPALITIES", "TARGET_COUNTIES"}:
        if k in body:
            updates[k] = str(body[k]).strip()
    for k in ("LANGUAGE", "DASHBOARD_LANGUAGE"):
        if k in updates and updates[k] not in ("en", "fr"):
            raise UserError("Language must be en or fr")
    if "AI_PROVIDER" in updates and updates["AI_PROVIDER"] not in ("claude", "gemini"):
        raise UserError("AI must be claude or gemini")
    if updates.get("GEMINI_MODEL") and not re.fullmatch(r"[a-z0-9][a-z0-9.\-]{1,60}", updates["GEMINI_MODEL"]):
        raise UserError("Gemini model id looks wrong (e.g. gemini-flash-latest)")
    if "NORWEGIAN_REQUIRED" in updates and updates["NORWEGIAN_REQUIRED"] not in ("flag", "reject"):
        raise UserError("Norwegian-required ads: flag or reject")
    for k in ("MESSAGE_MIN_SCORE", "DIGEST_MIN_SCORE"):
        if k in updates and updates[k] not in ("1", "2", "3", "4", "5"):
            raise UserError("Scores go from 1 to 5")
    if "MESSAGE_MIN_SCORE" in updates and "DIGEST_MIN_SCORE" in updates \
            and int(updates["DIGEST_MIN_SCORE"]) > int(updates["MESSAGE_MIN_SCORE"]):
        raise UserError("The digest minimum must not be above the message minimum")
    for k in BOOL_KEYS & set(updates):
        updates[k] = "true" if updates[k].lower() in ("1", "true", "yes", "on") else "false"
    if updates.get("FINN_CONTACT_EMAIL") and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", updates["FINN_CONTACT_EMAIL"]):
        raise UserError("The Finn contact email looks wrong")
    if updates.get("FINN_FETCH_PAGES") == "true":
        email = updates.get("FINN_CONTACT_EMAIL", env_values().get("FINN_CONTACT_EMAIL", ""))
        if not email:
            raise UserError("Fetching Finn pages needs a contact email (Finn asks for it in the User-Agent)")
    if "LINKEDIN_SEARCH" in updates:
        updates["LINKEDIN_SEARCH"] = updates["LINKEDIN_SEARCH"].strip()
        if updates["LINKEDIN_SEARCH"] and not linkedin.valid_search_url(updates["LINKEDIN_SEARCH"]):
            raise UserError("Paste the address of a LinkedIn job search (https://www.linkedin.com/jobs/search/?...)")
    if updates.get("LINKEDIN_APIFY") == "true" and not (updates.get("APIFY_TOKEN") or env_values().get("APIFY_TOKEN")):
        raise UserError("LinkedIn through Apify needs your Apify API token")
    if updates.get("LINKEDIN_CONTACT_EMAIL") and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", updates["LINKEDIN_CONTACT_EMAIL"]):
        raise UserError("The LinkedIn contact email looks wrong")
    if updates.get("LINKEDIN_FETCH_PAGES") == "true":
        env = env_values()
        if not (updates.get("LINKEDIN_CONTACT_EMAIL", env.get("LINKEDIN_CONTACT_EMAIL", "")) or env.get("FINN_CONTACT_EMAIL")):
            raise UserError("Reading LinkedIn pages needs a contact email (sent in the User-Agent)")
    if updates.get("TELEGRAM_CHAT_ID") and not re.fullmatch(r"-?\d+", updates["TELEGRAM_CHAT_ID"]):
        raise UserError("The chat id is a number (use 'Detect' in the Telegram section)")
    for k in SECRET_KEYS:  # empty field = keep the current value; "clear" list = remove it
        if str(body.get(k) or "").strip():
            updates[k] = str(body[k]).strip()
    for k in body.get("clear") or []:
        if k in SECRET_KEYS:
            updates[k] = ""
    if "CLAUDE_CODE_OAUTH_TOKEN" in updates:  # a yearly token from `claude setup-token`: its date, for the reminders
        tok = updates["CLAUDE_CODE_OAUTH_TOKEN"]
        if tok and (len(tok) < 20 or re.search(r"\s", tok)):
            raise UserError("This does not look like a Claude token: copy the whole line that starts with sk-ant-")
        updates["CLAUDE_TOKEN_CREATED"] = datetime.now().date().isoformat() if tok else ""
    area = None
    if "area" in body:
        munis = {m.strip().upper() for m in body["area"].get("municipalities") or [] if m.strip()}
        munis |= _split(body["area"].get("extra", ""))
        counties = {c.strip().upper() for c in body["area"].get("counties") or [] if c.strip()}
        if not munis:
            raise UserError("Pick at least one municipality")
        # both empty = the default area; chosen municipalities with no county = those municipalities only
        area = (([], []) if munis == DEFAULT_MUNICIPALITIES and counties == DEFAULT_COUNTIES
                else (sorted(munis), sorted(counties)))
    saved = save_profile_settings({k: updates.pop(k) for k in list(updates) if k in PROFILE_KEYS},
                                  updates.pop("TELEGRAM_BOT_TOKEN", None), area)
    if updates:
        write_env(updates)
    return jsonify(ok=True, saved=sorted(updates) + saved)


def save_profile_settings(changes: dict, token: str | None, area) -> list:
    """Save the selected profile's settings (and its bot's) in profiles.json, and the bot token in .env."""
    if not changes and token is None and area is None:
        return []
    data = profiles.load()  # without profiles.json: the profile from .env, saved from now on
    pid = profiles.current().id
    p = next(x for x in data["profiles"] if x.id == pid)
    if "BOT" in changes:
        if changes["BOT"] and not any(b.id == changes["BOT"] for b in data["bots"]):
            raise UserError("Unknown bot")
        p.bot = changes.pop("BOT")
    if "COPY_BOT" in changes:
        if changes["COPY_BOT"] and not any(b.id == changes["COPY_BOT"] for b in data["bots"]):
            raise UserError("Unknown bot")
        p.copy_bot = changes.pop("COPY_BOT")
    if "PROFILE_NAME" in changes:
        name = changes.pop("PROFILE_NAME")[:40]
        if not name:
            raise UserError("The profile needs a name")
        if any(x.name.lower() == name.lower() and x.id != p.id for x in data["profiles"]):
            raise UserError("Another profile already has this name")
        p.name = name
    fields = dict(CANDIDATE_NAME="candidate", LANGUAGE="language", NORWEGIAN_REQUIRED="norwegian",
                  GMAIL_FINN_LABEL="finn_label", FINN_SUBJECT="finn_subject", GMAIL_LINKEDIN_LABEL="linkedin_label",
                  LINKEDIN_SEARCH="linkedin_search", LINKEDIN_SUBJECT="linkedin_subject")
    for key, attr in fields.items():
        if key in changes:
            setattr(p, attr, changes.pop(key))
    for key, attr in (("MESSAGE_MIN_SCORE", "message_min"), ("DIGEST_MIN_SCORE", "digest_min")):
        if key in changes:
            setattr(p, attr, int(changes.pop(key)))
    if p.digest_min > p.message_min:
        raise UserError("The digest minimum must not be above the message minimum")
    if area is not None:
        p.municipalities, p.counties = area
    bot = next((b for b in data["bots"] if b.id == p.bot), None)
    if "BOT_NAME" in changes or "TELEGRAM_CHAT_ID" in changes or token is not None:
        if bot is None:
            raise UserError("Choose or create a bot for this profile first")
        if "BOT_NAME" in changes:
            bot.name = changes.pop("BOT_NAME")[:40]
        if "TELEGRAM_CHAT_ID" in changes:
            bot.chat_id = changes.pop("TELEGRAM_CHAT_ID")
    profiles.save(data)
    if token is not None:
        write_env({bot.token_env: token})
    return ["profile"]


@app.post("/api/profiles")
def create_profile():
    """A new profile (another candidate or alert), with default settings and no bot yet."""
    name = str((request.get_json(force=True) or {}).get("name", "")).strip()[:40]
    if not name:
        raise UserError("The profile needs a name")
    data = profiles.load()
    if any(x.name.lower() == name.lower() for x in data["profiles"]):
        raise UserError("Another profile already has this name")
    p = profiles.Profile(id=profiles.next_id("p", data["profiles"]), name=name, candidate=name, bot="",
                         language=data["profiles"][0].language)
    data["profiles"].append(p)
    profiles.save(data)
    _sync_tasks_if_per_profile()
    return jsonify(ok=True, id=p.id)


def _sync_tasks_if_per_profile():
    """When profiles already have their own tasks, a new or deleted profile gets / loses its own."""
    try:
        if any(t["kind"] == "profile" for t in list_tasks()):
            ensure_profile_tasks()
    except Exception as e:  # the profile change is saved anyway; the Schedule page can retry
        print(f"schedule update failed: {str(e)[:200]}")


@app.post("/api/profiles/delete")
def delete_profile():
    """Remove a profile from the list. Its files and history stay on disk."""
    pid = str((request.get_json(force=True) or {}).get("id", ""))
    data = profiles.load()
    if len(data["profiles"]) < 2:
        raise UserError("The last profile cannot be deleted")
    if not any(x.id == pid for x in data["profiles"]):
        raise UserError("Unknown profile")
    data["profiles"] = [x for x in data["profiles"] if x.id != pid]
    profiles.save(data)
    _sync_tasks_if_per_profile()
    return jsonify(ok=True)


@app.post("/api/bots")
def create_bot():
    """A new bot entry for the selected profile; its token goes to .env (BOT_<ID>_TOKEN)."""
    name = str((request.get_json(force=True) or {}).get("name", "")).strip()[:40]
    if is_user() and _my_bot():
        raise UserError("This profile already has your bot: only the admin can change it")
    data = profiles.load()
    bot = profiles.Bot(id=profiles.next_id("b", data["bots"]), name=name,
                       owner=g.account["id"] if is_user() else "")
    bot.token_env = f"BOT_{bot.id.upper()}_TOKEN"
    data["bots"].append(bot)
    pid = profiles.current().id
    next(x for x in data["profiles"] if x.id == pid).bot = bot.id
    profiles.save(data)
    return jsonify(ok=True, id=bot.id)


def _bot():
    return profiles.get_bot(profiles.current().bot)


def _my_bot():
    """The profile's bot as this viewer may see it: a user sees only a bot of their own,
    never one the admin runs (their ads may still come through it)."""
    bot = _bot()
    if is_user() and bot and bot.owner != g.account["id"]:
        return None
    return bot


def _admin_bot_for_user() -> bool:
    return bool(is_user() and _bot() and _my_bot() is None)


def _listener_active() -> bool:
    try:
        con = db.connect()
        try:
            return bool(_bot()) and listener.active(con, _bot().id)
        finally:
            con.close()
    except Exception:
        return False


@app.get("/api/status")
def status():
    env = env_values()
    try:
        tasks = list_tasks()
        tasks_error = None
    except Exception as e:
        tasks, tasks_error = [], str(e)[:300]
    running = _run["proc"] is not None and _run["proc"].poll() is None
    provider = (env.get("AI_PROVIDER") or "claude").lower()
    if is_user():  # this user's profile only: nothing about the machine, the AI or other people
        return jsonify(
            ok=True,
            telegram=dict(token=bool(_my_bot() and _my_bot().token), chat_id=bool(_my_bot() and str(_my_bot().chat_id).strip()),
                          listener=bool(_my_bot()) and _listener_active(), admin_bot=_admin_bot_for_user()),
            profile=profile_state(), name=bool(profiles.current().candidate),
            current=dict(id=profiles.current().id, name=profiles.current().name or profiles.current().id,
                         issue=profile_issue(profiles.current())),
            tasks=[], tasks_error=tasks_error,
            schedule=_for_viewer(schedule_state(tasks)) if not tasks_error else None,
            db=db_stats(), last_runs=[], run=dict(running=running, mode=_run["mode"], started=_run["started"]),
        )
    return jsonify(
        ok=True,
        ai=dict(provider=provider, gemini_key=bool(env.get("GEMINI_API_KEY")),
                gemini_model=env.get("GEMINI_MODEL") or "gemini-flash-latest"),
        claude=claude_status(),
        telegram=dict(token=bool(_bot() and _bot().token), chat_id=bool(_bot() and str(_bot().chat_id).strip()),
                      listener=_listener_active()),
        gmail=dict(configured=bool(env.get("GMAIL_ADDRESS") and env.get("GMAIL_APP_PASSWORD"))),
        sources=dict(nav=_flag(env, "SOURCE_NAV", True), finn=_flag(env, "SOURCE_FINN", True),
                     linkedin=_flag(env, "SOURCE_LINKEDIN", False)),
        profile=profile_state(),
        name=bool(profiles.current().candidate),
        current=dict(id=profiles.current().id, name=profiles.current().name or profiles.current().id,
                     issue=profile_issue(profiles.current())),
        tasks=tasks, tasks_error=tasks_error,
        schedule=schedule_state(tasks) if not tasks_error else None,
        db=db_stats(), last_runs=last_runs(),
        run=dict(running=running, mode=_run["mode"], started=_run["started"]),
        remote=remote_state(),
    )


def _week_stats(con, pid: str) -> dict:
    since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    q = lambda sql: con.execute(sql, {"p": pid, "s": since}).fetchone()[0]  # noqa: E731
    return dict(
        sent=q("SELECT count(*) FROM matches WHERE profile_id=:p AND sent_at>=:s"),
        kept=q("SELECT count(DISTINCT uuid) FROM decisions WHERE profile_id=:p AND decision='keep' AND decided_at>=:s"),
        rejected=q("SELECT count(DISTINCT uuid) FROM decisions WHERE profile_id=:p AND decision='reject' AND decided_at>=:s"),
        last_sent=q("SELECT max(sent_at) FROM matches WHERE profile_id=:p") or "",
    )


@app.get("/api/overview")
def overview():
    """Admin: one line per profile (what is set up, what is missing, this week) and the machine."""
    try:
        tasks, tasks_error = list_tasks(), None
    except Exception as e:
        tasks, tasks_error = [], str(e)[:300]
    sched = {r["id"]: r for r in schedule_state(tasks)["profiles"]} if not tasks_error else {}
    env = env_values()
    finn_on = _flag(env, "SOURCE_FINN", True)
    linkedin_on = _flag(env, "SOURCE_LINKEDIN", False)
    cold = {}
    for h in coldstart.history():
        cold.setdefault(h.get("profile"), h)
    all_p = profiles.all_profiles()
    con = db.connect()
    rows = []
    try:
        for p in all_p:
            bot = profiles.get_bot(p.bot)
            with profiles.use(p):
                prof = profile_state()
                cv = cvdocs.state(p)
            try:
                week = _week_stats(con, p.id)
            except Exception:
                week = dict(sent=0, kept=0, rejected=0, last_sent="")
            c = cold.get(p.id)
            rows.append(dict(
                id=p.id, name=p.name or p.id, candidate=p.candidate, issue=profiles.issue(p),
                bot=dict(id=bot.id, name=bot.name or bot.id, ready=bool(bot.token and str(bot.chat_id).strip())) if bot else None,
                profile_text=prof, cv=dict(uploaded=cv.get("uploaded"), facts=cv.get("facts")),
                finn=dict(on=finn_on, subject=p.finn_subject, mode=profiles.alert_mode(p, "finn", all_p),
                          shared=finn_on and profiles.alert_mode(p, "finn", all_p) == "all" and len(all_p) > 1),
                linkedin=dict(on=linkedin_on, subject=p.linkedin_subject, mode=profiles.alert_mode(p, "linkedin", all_p),
                              shared=linkedin_on and profiles.alert_mode(p, "linkedin", all_p) == "all" and len(all_p) > 1),
                area=dict(municipalities=len(p.municipalities), counties=p.counties),
                schedule=sched.get(p.id), week=week,
                cold=dict(finished=c["finished"], n=len(c.get("results") or []),
                          platform=(c.get("params") or {}).get("platform", "")) if c else None))
    finally:
        con.close()
    return jsonify(ok=True, profiles=rows, tasks_error=tasks_error)


PROFILE_DRAFT_PROMPT = """You write the search profile that an AI reads every morning to sort job ads for {name}.
Write it in {language}, in Markdown, with these sections: a title, the source, then Profile, Experience,
Target roles, Sectors (if useful), Strengths, Languages, Place, Default rejection criteria.
Use ONLY facts from the CV below: never invent experience, dates, degrees or certificates.
Mark with (?) every choice the CV does not settle (acceptable roles, rejections, hours...): they are
defaults the candidate will confirm. Keep it short and concrete, like the example.
{notes}
# EXAMPLE OF THE FORMAT (another person, do not copy its facts)
{example}

# CV OF {name}
{cv}
"""


@app.post("/api/profile/draft")
def profile_draft():
    """Admin: a first profile text written by the AI from the profile's CV. Returned, not saved."""
    p = profiles.current()
    cv_text = cvdocs.folder(p) / "cv_text.txt"
    if not cv_text.exists():
        raise UserError("Upload the CV of this profile first")
    body = request.get_json(force=True) or {}
    language = "French" if str(body.get("language", "")).lower() == "fr" else "English"
    notes = str(body.get("notes", "")).strip()[:1000]
    example = PROFILE_EXAMPLE.read_text(encoding="utf-8") if PROFILE_EXAMPLE.exists() else ""
    reload_settings()
    r = triage.ai_json(PROFILE_DRAFT_PROMPT.format(
        name=p.candidate or p.name, language=language, example=example[:6000],
        cv=cv_text.read_text(encoding="utf-8")[:12000],
        notes=f"What the admin wants for this profile: {notes}" if notes else ""),
        {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}, purpose="profile draft")
    return jsonify(ok=True, text=str(r.get("text", "")).strip() + "\n")


@app.post("/api/telegram/detect")
def telegram_detect():
    reload_settings()
    if is_user() and not _my_bot():
        raise UserError("Add your bot first (+ New bot)")
    return jsonify(ok=True, **_detect_chats(None))


def _detect_chats(bot) -> dict:
    """Who wrote to the bot. Without an offset, getUpdates consumes nothing: every click is still read."""
    me = telegram.api("getMe", bot=bot)
    chats = {}
    for u in telegram.api("getUpdates", bot=bot, timeout=0, allowed_updates=["message", "callback_query"]):
        m = u.get("message") or {}
        if m.get("chat"):
            chats[m["chat"]["id"]] = dict(id=m["chat"]["id"], type=m["chat"].get("type"),
                                          name=" ".join(filter(None, [m["from"].get("first_name"), m["from"].get("last_name")])),
                                          username=m["from"].get("username"))
    return dict(bot=me.get("username"), chats=list(chats.values()))


@app.post("/api/telegram/test")
def telegram_test():
    reload_settings()
    if is_user() and not _my_bot():
        raise UserError("Add your bot first (+ New bot)")
    telegram.send_text("✅ Job alerts: test message from the dashboard. Telegram works.")
    return jsonify(ok=True)


@app.post("/api/language")
def set_language():
    """Dashboard and/or Telegram language. A new Telegram language is confirmed in Telegram."""
    body = request.get_json(force=True) or {}
    updates = {}
    for key, field in (("LANGUAGE", "alerts"), ("DASHBOARD_LANGUAGE", "dashboard")):
        if field in body:
            value = str(body[field]).strip().lower()
            if value not in ("en", "fr"):
                raise UserError("Language must be en or fr")
            updates[key] = value
    if not updates:
        raise UserError("Nothing to change")
    if is_user() and "DASHBOARD_LANGUAGE" in updates:  # each user has their own dashboard language
        users.update(g.account["id"], language=updates.pop("DASHBOARD_LANGUAGE"))
    if "LANGUAGE" in updates:
        save_profile_settings({"LANGUAGE": updates.pop("LANGUAGE")}, None, None)
        profiles._local.profile = profiles.get(profiles.current().id)  # reload: new language
        updates["_alerts"] = "1"
    if updates.keys() - {"_alerts"}:
        write_env({k: v for k, v in updates.items() if k != "_alerts"})
    sent, error = None, None
    if "_alerts" in updates:
        try:
            telegram.send_text(texts.t("language_set"))
            sent = True
        except Exception as e:  # the language is saved anyway
            sent, error = False, telegram_safe(str(e))
    return jsonify(ok=True, telegram_sent=sent, telegram_error=error)


# ---------- phone access (Tailscale) ----------

LOGIN_TEXTS = {
    "en": dict(title="Job Alerts: log in", user="Username", label="Password", button="Log in",
               wrong="Wrong password.", wait="Too many attempts: wait 10 minutes.",
               unset="No password is set yet: on the computer, open the dashboard, page Phone access.",
               code_title="Authenticator code", code_label="6-digit code from your authenticator app",
               code_hint="Lost your phone? Type one of your recovery codes instead.", code_button="Confirm",
               code_wrong="Wrong code.", expired="Too slow: log in again.", restart="Start again"),
    "fr": dict(title="Alertes emploi : connexion", user="Nom d'utilisateur", label="Mot de passe", button="Se connecter",
               wrong="Mot de passe incorrect.", wait="Trop d'essais : attends 10 minutes.",
               unset="Aucun mot de passe n'est défini : sur l'ordinateur, ouvre le tableau de bord, page Accès mobile.",
               code_title="Code de l'authentificateur", code_label="Code à 6 chiffres de ton appli d'authentification",
               code_hint="Téléphone perdu ? Tape plutôt un de tes codes de secours.", code_button="Valider",
               code_wrong="Code incorrect.", expired="Trop lent : reconnecte-toi.", restart="Recommencer"),
}
CODE_FORM = """<form method="post" action="/login"><h1>%(title)s</h1>
<label for="code">%(label)s</label><input id="code" name="code" type="text" inputmode="numeric" autocomplete="one-time-code" autocapitalize="none" spellcheck="false" maxlength="20" autofocus required>
<small style="display:block;margin-top:8px;opacity:.75">%(hint)s</small>
<button type="submit">%(button)s</button>%(note)s<a href="/logout" style="display:block;margin-top:14px;text-align:center;color:inherit">%(restart)s</a></form></body></html>"""
LOGIN_PAGE = """<!doctype html><html lang="%(lang)s"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>%(title)s</title>
<link rel="manifest" href="/manifest.webmanifest"><meta name="theme-color" content="#2f6b5e">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<style>:root{--bg:#f7f9f8;--panel:#fff;--text:#2b3632;--line:#e3e8e6;--accent:#2f6b5e;--bad:#c2412d}
@media (prefers-color-scheme: dark){:root{--bg:#161b19;--panel:#1d2421;--text:#e5ebe8;--line:#323c38;--accent:#6cc2a4;--bad:#f08a7a}}
body{margin:0;background:var(--bg);color:var(--text);font:16px/1.5 "DM Sans",system-ui,sans-serif;display:flex;min-height:100vh;align-items:center;justify-content:center}
form{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:24px;width:min(360px,calc(100vw - 32px));box-sizing:border-box}
h1{font-size:20px;margin:0 0 16px} label{display:block;font-weight:600;margin-bottom:6px}
input{width:100%%;box-sizing:border-box;padding:10px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--text);font:inherit}
button{margin-top:14px;width:100%%;padding:10px;border:0;border-radius:8px;background:var(--accent);color:var(--panel);font:inherit;font-weight:600}
p{color:var(--bad);margin:12px 0 0}</style></head><body>
<form method="post" action="/login"><h1>%(title)s</h1>
<label for="un">%(user)s</label><input id="un" name="username" type="text" autocomplete="username" autocapitalize="none" spellcheck="false" autofocus required>
<label for="pw" style="margin-top:12px">%(label)s</label><input id="pw" name="password" type="password" autocomplete="current-password" required>
<button type="submit">%(button)s</button>%(note)s</form></body></html>"""


def _login_texts() -> tuple[str, dict]:
    ui = (env_values().get("DASHBOARD_LANGUAGE") or "en").lower()
    ui = ui if ui in LOGIN_TEXTS else "en"
    return ui, LOGIN_TEXTS[ui]


def _login_page(error: str = "", status: int = 200):
    ui, tx = _login_texts()
    note = tx["unset"] if not password_hash() else error
    e = htmllib.escape
    page = LOGIN_PAGE % dict(lang=ui, title=e(tx["title"]), user=e(tx["user"]), label=e(tx["label"]), button=e(tx["button"]),
                             note=f"<p>{e(note)}</p>" if note else "")
    return page, status, {"Content-Type": "text/html; charset=utf-8"}


def _code_page(error: str = "", status: int = 200):
    ui, tx = _login_texts()
    e = htmllib.escape
    head = LOGIN_PAGE.split("<form", 1)[0] % dict(lang=ui, title=e(tx["code_title"]))
    page = head + CODE_FORM % dict(title=e(tx["code_title"]), label=e(tx["code_label"]), hint=e(tx["code_hint"]),
                                   button=e(tx["code_button"]), restart=e(tx["restart"]),
                                   note=f"<p>{e(error)}</p>" if error else "")
    return page, status, {"Content-Type": "text/html; charset=utf-8"}


def _admin_logged_in(how: str = ""):
    session.clear()
    session.permanent = True
    session["uid"] = users.ADMIN
    session["auth"] = _admin_fingerprint(password_hash())
    alert_owner(f"🔐 Dashboard: admin logged in{how} {_where()}. "
                "Not expected? Change that password, or turn the public access off.")
    return redirect("/")


def _check_code(code: str) -> str:
    """"code" or "recovery" when the authenticator code (or an unused recovery code) is right, else ""."""
    step = totp.verify(totp_secret(), code, _totp["last_step"])
    if step is not None:
        _totp["last_step"] = step
        return "code"
    left = totp.use_recovery(_setting("DASHBOARD_TOTP_RECOVERY"), code)
    if left is not None:
        write_env({"DASHBOARD_TOTP_RECOVERY": left})
        return "recovery"
    return ""


def _login_code(tx: dict, fails: list, now: float):
    """Second step of the admin login: the authenticator code."""
    if not session.get("pending_admin") or now - float(session.get("pending_at", 0)) > CODE_STEP_S \
            or session.get("pending_fp") != _fingerprint(password_hash()):
        session.clear()
        return _login_page(tx["expired"], 401)
    how = _check_code(request.form.get("code", ""))
    if how:
        fails.clear()
        if how == "recovery":
            left = totp.recovery_left(_setting("DASHBOARD_TOTP_RECOVERY"))
            return _admin_logged_in(f" WITH A RECOVERY CODE ({left} left)")
        return _admin_logged_in()
    fails.append(now)
    if len(fails) < 5:
        alert_attempt(f"❌ Dashboard: wrong authenticator code for the admin {_where()} ({len(fails)} of 5). "
                      "The password was right: if this is not you, change it.")
    if len(fails) == 5:
        alert_owner(f"⚠️ Dashboard: 5 wrong authenticator codes for the admin in 10 minutes (last from {_client()}). "
                    "The password was right: change it. Logins for the admin are paused for 10 minutes.")
    time.sleep(1)
    return _code_page(tx["code_wrong"], 401)


@app.route("/login", methods=["GET", "POST"])
def login():
    if not is_remote():
        return redirect("/")
    if request.method == "GET":
        return _code_page() if session.get("pending_admin") else _login_page()
    _, tx = _login_texts()
    now = time.time()
    code_step = "code" in request.form
    name = users.ADMIN if code_step else (request.form.get("username", "").strip().lower()[:30] or users.ADMIN)
    for k in list(_login_failures):
        _login_failures[k] = [x for x in _login_failures[k] if now - x < 600]
    fails = _login_failures.setdefault(name, [])
    if len(fails) >= 5 or sum(map(len, _login_failures.values())) >= 20:
        paused = _fail_alerts["paused"]
        key = name if len(fails) >= 5 else "*"
        if now - paused.get(key, 0) > 600:  # once per pause: someone keeps trying while logins are paused
            paused[key] = now
            alert_attempt(f"⛔ Dashboard: login tried while paused ({_shown_name(name)}) {_where()}.")
        return (_code_page if code_step else _login_page)(tx["wait"], 429)
    if code_step:
        return _login_code(tx, fails, now)
    password = request.form.get("password", "")
    if name == users.ADMIN:
        uid, h = users.ADMIN, password_hash()
        ok = bool(h) and check_password_hash(h, password)
    else:
        u = users.by_username(name)
        uid, h = (u.id, u.password_hash) if u else ("", "")
        ok = bool(u) and u.check(password)
        if not u:
            check_password_hash(generate_password_hash("x"), password)  # same delay as a real check
    if ok and uid == users.ADMIN and totp_secret():
        if login_alerts() == "all":
            alert_owner(f"🔑 Dashboard: right admin password {_where()}; waiting for the authenticator code.")
        session.clear()  # not logged in yet: the authenticator code comes next
        session["pending_admin"], session["pending_at"], session["pending_fp"] = True, now, _fingerprint(h)
        return redirect("/login")
    if ok:
        fails.clear()
        session.clear()
        session.permanent = True
        session["uid"] = uid
        session["auth"] = _admin_fingerprint(h) if uid == users.ADMIN else _fingerprint(h)
        alert_owner(f"🔐 Dashboard: {name} logged in {_where()}. "
                    "Not expected? Change that password, or turn the public access off.")
        return redirect("/")
    fails.append(now)
    if len(fails) < 5:
        alert_attempt(f"❌ Dashboard: wrong password for {_shown_name(name)} {_where()} ({len(fails)} of 5).")
    if len(fails) == 5:
        alert_owner(f"⚠️ Dashboard: 5 wrong passwords for {_shown_name(name)} in 10 minutes (last from {_client()}). "
                    "Logins for this name are paused for 10 minutes.")
    time.sleep(1)
    return _login_page(tx["wrong"] if password_hash() else "", 401)


def _shown_name(name: str) -> str:
    """A known account's name; an unknown one is not repeated (it may be a password typed in the wrong box)."""
    if name == users.ADMIN or users.by_username(name):
        return f'"{name}"'
    return "an unknown name"


@app.get("/logout")
def logout():
    session.clear()
    return redirect("/login" if is_remote() else "/")


def tailscale_name() -> str:
    """This computer's Tailscale name (e.g. my-pc.tail1234.ts.net), or "" without Tailscale."""
    try:
        out = subprocess.run(TAILSCALE + ["status", "--json"], capture_output=True, text=True, timeout=10,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        return (json.loads(out).get("Self", {}).get("DNSName") or "").rstrip(".").lower()
    except Exception:
        return ""


def service_running() -> bool:
    if PORT == service_port():
        return True
    try:
        with socket.create_connection(("127.0.0.1", service_port()), timeout=1):
            return True
    except OSError:
        return False


def remote_state() -> dict:
    host = remote_host()
    return dict(host=host, password_set=bool(password_hash()), port=service_port(), service=service_running(),
                url=f"https://{host}:{service_port()}/" if host else "",
                totp=bool(totp_secret()), recovery_left=totp.recovery_left(_setting("DASHBOARD_TOTP_RECOVERY")),
                login_alerts=login_alerts())


def _keep_this_device():
    """After turning the authenticator on or off from the phone, this phone stays logged in."""
    if is_remote() and session.get("uid", users.ADMIN) == users.ADMIN:
        session["auth"] = _admin_fingerprint(password_hash())


@app.post("/api/2fa/start")
def totp_start():
    """A new secret to scan; saved only once a code from the app is confirmed."""
    if totp_secret():
        raise UserError("The authenticator is already on. Turn it off first to set up a new phone.")
    secret = totp.new_secret()
    _totp["pending"], _totp["pending_at"] = secret, time.time()
    link = totp.uri(secret, remote_host() or "admin")
    return jsonify(ok=True, qr=totp.qr_svg(link), secret=totp.pretty(secret), link=link)


@app.post("/api/2fa/confirm")
def totp_confirm():
    body = request.get_json(force=True) or {}
    secret = _totp["pending"]
    if not secret or time.time() - _totp["pending_at"] > 1800:
        raise UserError("Start again: click Set up the authenticator")
    step = totp.verify(secret, str(body.get("code", "")))
    if step is None:
        time.sleep(1)
        raise UserError("Wrong code. Check the phone's clock, and type the code shown right now.")
    codes, stored = totp.new_recovery_codes()
    write_env({"DASHBOARD_TOTP_SECRET": secret, "DASHBOARD_TOTP_RECOVERY": stored})
    _totp.update(pending=None, last_step=step)
    _keep_this_device()
    alert_owner(f"🔐 Dashboard: the authenticator app is now required for the admin login (from {_client()}).")
    return jsonify(ok=True, recovery_codes=codes, **remote_state())


def _require_code(body: dict):
    """On the phone, changing the authenticator needs a current code (or a recovery code)."""
    if is_local():
        return
    if not _check_code(str(body.get("code", ""))):
        time.sleep(1)
        raise UserError("Wrong code: type the code from your authenticator app")


@app.post("/api/2fa/disable")
def totp_disable():
    body = request.get_json(force=True) or {}
    if not totp_secret():
        raise UserError("The authenticator is not on")
    _require_code(body)
    write_env({"DASHBOARD_TOTP_SECRET": "", "DASHBOARD_TOTP_RECOVERY": ""})
    _totp["last_step"] = -1
    _keep_this_device()
    alert_owner(f"⚠️ Dashboard: the authenticator app was turned OFF for the admin login (from {_client()}).")
    return jsonify(ok=True, **remote_state())


@app.post("/api/2fa/recovery")
def totp_recovery():
    body = request.get_json(force=True) or {}
    if not totp_secret():
        raise UserError("The authenticator is not on")
    _require_code(body)
    codes, stored = totp.new_recovery_codes()
    write_env({"DASHBOARD_TOTP_RECOVERY": stored})
    return jsonify(ok=True, recovery_codes=codes, **remote_state())


@app.get("/api/remote")
def get_remote():
    return jsonify(ok=True, suggested_host=tailscale_name(), **remote_state())


@app.post("/api/remote")
def save_remote():
    body = request.get_json(force=True) or {}
    updates = {}
    if "host" in body:
        host = str(body["host"]).strip().lower().removeprefix("https://").split("/")[0].split(":")[0]
        if host in ("127.0.0.1", "localhost"):
            raise UserError("Use the Tailscale address, not this computer's local address")
        if host and not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", host):
            raise UserError("The Tailscale address looks wrong (e.g. my-pc.tail1234.ts.net)")
        updates["DASHBOARD_REMOTE_HOST"] = host
    if body.get("password"):
        pw = str(body["password"])
        if len(pw) < MIN_PASSWORD:
            raise UserError("The password needs at least 12 characters")
        updates["DASHBOARD_PASSWORD_HASH"] = base64.urlsafe_b64encode(generate_password_hash(pw).encode()).decode()
    if "login_alerts" in body:
        mode = str(body["login_alerts"])
        if mode not in ("all", "success"):
            raise UserError("Unknown choice for login notifications")
        if mode != login_alerts():
            updates[LOGIN_ALERTS_KEY] = mode
            where = "this computer" if is_local() else _client()
            alert_owner("🔔 Dashboard: every login attempt, right or wrong, is now notified here." if mode == "all" else
                        f"🔕 Dashboard: failed logins are no longer notified one by one (changed from {where}). "
                        "Successful logins and 5 wrong tries in a row still are.")
        elif len(body) == 1:
            return jsonify(ok=True, **remote_state())
    if not updates:
        raise UserError("Nothing to save")
    write_env(updates)
    return jsonify(ok=True, **remote_state())


@app.post("/api/remote/service")
def start_service():
    """Create (or update) the always-on dashboard task and start it."""
    if not PYTHONW.exists():
        raise UserError(f"Virtual environment not found: {PYTHONW}")
    script = ROOT / "setup_dashboard_task.ps1"
    out = powershell(f"& {_ps_str(str(script))} -Prefix {_ps_str(TASK_PREFIX)}", timeout=60)
    return jsonify(ok=True, output=out.strip(), **remote_state())


@app.post("/api/remote/serve")
def tailscale_serve():
    """Share the always-on dashboard on this computer's Tailscale address (Serve: private to the tailnet)."""
    port = service_port()
    try:
        proc = subprocess.run(TAILSCALE + ["serve", "--bg", f"--https={port}", f"http://127.0.0.1:{port}"],
                              capture_output=True, text=True, timeout=30,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError:
        raise UserError("Tailscale is not installed on this computer") from None
    if proc.returncode != 0:
        raise UserError(f"tailscale serve failed: {(proc.stdout + proc.stderr).strip()[:400]}")
    host = remote_host() or tailscale_name()
    if host and not remote_host():
        write_env({"DASHBOARD_REMOTE_HOST": host})
    return jsonify(ok=True, output=proc.stdout.strip()[:400], **remote_state())


# ---------- installable app (PWA) ----------

@app.get("/manifest.webmanifest")
def manifest():
    data = dict(name="Job Alerts", short_name="Job Alerts", start_url="/", scope="/", display="standalone",
                background_color="#161b19", theme_color="#2f6b5e",
                icons=[{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                       {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"}])
    return json.dumps(data), 200, {"Content-Type": "application/manifest+json"}


@app.get("/sw.js")
def service_worker():
    # Installable app, no offline copy: every page is always fetched from the computer.
    js = ("self.addEventListener('install', () => self.skipWaiting());\n"
          "self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));\n"
          "self.addEventListener('fetch', e => e.respondWith(fetch(e.request)));\n")
    return js, 200, {"Content-Type": "text/javascript; charset=utf-8"}


@app.get("/icon-192.png")
@app.get("/icon-512.png")
@app.get("/apple-touch-icon.png")
def icon():
    name = "icon-512.png" if request.path == "/icon-512.png" else "icon-192.png"
    return send_file(STATIC / name, mimetype="image/png")


# ---------- CV and application documents ----------

@app.get("/api/cv")
def cv_state():
    return jsonify(ok=True, **cvdocs.state())


@app.post("/api/cv/upload")
def cv_upload():
    """Store the selected profile's CV, then read its facts (one AI call, about a minute)."""
    f = request.files.get("file")
    if f is None or not f.filename:
        raise UserError("Choose a PDF or Word file first")
    try:
        info = cvdocs.save_upload(f.filename, f.read())
    except ValueError as e:
        raise UserError(str(e)) from None
    cvdocs.build_facts()
    return jsonify(ok=True, photo=info["photo"], **cvdocs.state())


@app.post("/api/cv/facts")
def cv_facts():
    if cvdocs.original() is None:
        raise UserError("Upload a CV first")
    cvdocs.build_facts()
    return jsonify(ok=True, **cvdocs.state())


@app.post("/api/cv/layout")
def cv_layout():
    """The AI looks at the uploaded PDF and writes a layout copying it (a few minutes)."""
    try:
        cvdocs.build_template()
    except ValueError as e:
        raise UserError(str(e)) from None
    return jsonify(ok=True, **cvdocs.state())


@app.post("/api/cv/layout/reset")
def cv_layout_reset():
    cvdocs.reset_template()
    return jsonify(ok=True, **cvdocs.state())


@app.get("/api/cv/preview")
def cv_preview():
    try:
        pdf = cvdocs.preview()
    except ValueError as e:
        raise UserError(str(e)) from None
    return send_file(pdf, mimetype="application/pdf", as_attachment=True, download_name="CV preview.pdf")


@app.get("/api/cv/original")
def cv_original():
    src = cvdocs.original()
    if src is None:
        raise UserError("No CV uploaded")
    return send_file(src, as_attachment=True, download_name=cvdocs.state()["filename"] or src.name)


@app.get("/api/applications/file")
def application_file():
    """A PDF made for a kept ad (adapted CV or cover letter), for the selected profile."""
    uuid, name = request.args.get("uuid", ""), request.args.get("name", "")
    match = [p for p in cvdocs.documents(uuid=uuid) if p.name == name]
    if not match:
        raise UserError("Document not found")
    return send_file(match[0], mimetype="application/pdf", as_attachment=True, download_name=match[0].name)


@app.post("/api/gmail/test")
def gmail_test():
    reload_settings()
    return jsonify(ok=True, result=finn.check_connection())


@app.get("/api/preferences")
def get_preferences():
    return jsonify(ok=True, preferences=preferences.load(), levels=list(preferences.LEVELS))


@app.post("/api/preferences")
def save_preferences():
    data = preferences.save((request.get_json(force=True) or {}).get("preferences") or {})
    return jsonify(ok=True, preferences=data, prompt=preferences.prompt_section(data))


@app.get("/api/feedback")
def feedback():
    """Every ad the user clicked or replied to, newest first (the examples the AI learns from)."""
    con = db.connect()
    rows = con.execute(
        "SELECT a.title, a.employer, a.url, a.source, "
        "(SELECT decision FROM decisions WHERE uuid=a.uuid AND profile_id=:p ORDER BY id DESC LIMIT 1) AS decision, "
        "(SELECT group_concat(text, ' / ') FROM notes WHERE uuid=a.uuid AND profile_id=:p) AS notes "
        "FROM ads a LEFT JOIN matches m ON m.uuid=a.uuid AND m.profile_id=:p "
        "WHERE EXISTS (SELECT 1 FROM decisions WHERE uuid=a.uuid AND profile_id=:p) "
        "OR EXISTS (SELECT 1 FROM notes WHERE uuid=a.uuid AND profile_id=:p) ORDER BY m.sent_at DESC",
        {"p": profiles.current().id},
    ).fetchall()
    con.close()
    return jsonify(ok=True, rows=[dict(r) for r in rows])


@app.post("/api/linkedin/test")
def linkedin_test():
    reload_settings()
    return jsonify(ok=True, result=linkedin.check_connection())


@app.post("/api/linkedin/purge")
def linkedin_purge():
    from . import db
    con = db.connect()
    try:
        return jsonify(ok=True, count=linkedin.purge(con))
    finally:
        con.close()


@app.post("/api/finn/purge")
def finn_purge():
    from . import db
    con = db.connect()
    try:
        return jsonify(ok=True, count=finn.purge(con))
    finally:
        con.close()


@app.post("/api/gemini/test")
def gemini_test():
    reload_settings()
    return jsonify(ok=True, result=triage.check_gemini())


@app.get("/api/profile")
def get_profile():
    p = profiles.current().profile_path
    if p.exists():
        return jsonify(ok=True, text=p.read_text(encoding="utf-8"), from_template=False)
    tmpl = PROFILE_EXAMPLE.read_text(encoding="utf-8") if PROFILE_EXAMPLE.exists() else ""
    return jsonify(ok=True, text=tmpl, from_template=True)


@app.post("/api/profile")
def save_profile():
    text = (request.get_json(force=True) or {}).get("text", "")
    if len(text.strip()) < 50:
        raise UserError("The profile looks empty: describe your experience and target roles")
    path = profiles.current().profile_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.replace("\r\n", "\n"), encoding="utf-8")
    return jsonify(ok=True)


@app.post("/api/claude/login")
def claude_login():
    exe = triage.CLAUDE_EXE
    if exe.exists():
        cmd = f"& {_ps_str(str(exe))} auth login"
    else:  # official installer, then login
        cmd = ("irm https://claude.ai/install.ps1 | iex; "
               f"& {_ps_str(str(exe))} auth login")
    subprocess.Popen(["powershell", "-NoExit", "-Command", cmd], creationflags=subprocess.CREATE_NEW_CONSOLE)
    return jsonify(ok=True)


def _for_viewer(state: dict) -> dict:
    """A user sees only their own profiles' times, nothing about the background tasks."""
    if is_user():
        own = set(g.account["profiles"])
        state = dict(state, profiles=[r for r in state["profiles"] if r["id"] in own], catchup=None)
    return state


@app.get("/api/ai-usage")
def ai_usage():
    from . import usage
    con = db.connect()
    try:
        return jsonify(ok=True, **usage.summary(con))
    finally:
        con.close()


@app.get("/api/heartbeat")
def heartbeat_state():
    from . import heartbeat
    return jsonify(ok=True, set=bool(heartbeat.url()))


@app.post("/api/heartbeat")
def heartbeat_save():
    """The outside monitor's ping address (secret, like a token): saved, then pinged once."""
    from . import heartbeat
    body = request.get_json(force=True) or {}
    if body.get("clear"):
        write_env({heartbeat.KEY: ""})
        return jsonify(ok=True, set=False)
    u = str(body.get("url", "")).strip()
    if u:
        if not heartbeat.valid(u):
            raise UserError("The ping address looks wrong (e.g. https://hc-ping.com/…)")
        write_env({heartbeat.KEY: u})
    if not heartbeat.url():
        raise UserError("Paste the ping address first")
    if not heartbeat.ping():
        raise UserError("Saved, but the monitor did not answer: check the address")
    return jsonify(ok=True, set=True)


@app.post("/api/claude/token")
def claude_token():
    """Opens a window running `claude setup-token`: a browser login, then a yearly token to copy."""
    exe = triage.CLAUDE_EXE
    if not exe.exists():
        raise UserError("Claude Code is not installed: click Log in first")
    cmd = (f"& {_ps_str(str(exe))} setup-token; "
           "Write-Host ''; Write-Host 'Copy the whole token above (it starts with sk-ant-), paste it in the dashboard, AI page, then close this window.'")
    subprocess.Popen(["powershell", "-NoExit", "-Command", cmd], creationflags=subprocess.CREATE_NEW_CONSOLE)
    return jsonify(ok=True)


@app.get("/api/schedule")
def get_schedule():
    return jsonify(ok=True, **_for_viewer(schedule_state()))


@app.post("/api/schedule")
def save_schedule():
    """The selected profile's message time."""
    at = str((request.get_json(force=True) or {}).get("time", "")).strip()
    if not HHMM.fullmatch(at):
        raise UserError("Time must be HH:MM")
    if not PYTHONW.exists():
        raise UserError(f"Virtual environment not found: {PYTHONW}")
    data = profiles.load()
    pid = profiles.current().id
    next(x for x in data["profiles"] if x.id == pid).send_time = at
    profiles.save(data)
    ensure_profile_tasks()
    return jsonify(ok=True, **_for_viewer(schedule_state()))


@app.post("/api/schedule/catchup")
def save_catchup():
    """The backup click check, shared by every profile (when the always-on dashboard is not running)."""
    body = request.get_json(force=True) or {}
    start = str(body.get("start", "07:40")).strip()
    if not HHMM.fullmatch(start):
        raise UserError("Time must be HH:MM")
    hours = float(body.get("hours", 2.85))
    if not 0.25 <= hours <= 23:
        raise UserError("The click check window must be between 0.25 and 23 hours")
    name = f"{TASK_PREFIX}-CatchUp"
    for t in list_tasks():
        if t["kind"] == "catch-up" and t["name"] != name:
            schedule_task(t["name"], remove=True)
    schedule_task(name, "-m jobalerts.run --collect-only", start, every_minutes=10, for_hours=hours, limit_minutes=5)
    return jsonify(ok=True, **schedule_state())


# ---------- cold start (admin): every job still open for one profile, sorted, one summary ----------

_cold = {"proc": None}


def _cold_running() -> bool:
    p = _cold["proc"]
    return p is not None and p.poll() is None


def _cold_launch(phase: str):
    args = [str(PYTHONW if PYTHONW.exists() else sys.executable), "-m", "jobalerts.coldstart", phase]
    _cold["proc"] = subprocess.Popen(args, cwd=str(ROOT))


def cold_state() -> dict:
    s = coldstart.load()
    running = _cold_running()
    if not running and s.get("status") in ("gathering", "sorting"):  # the process ended without saying so
        s = coldstart.update(status="failed", error=s.get("error") or "The cold start stopped unexpectedly (see Logs, Runs).")
    p = profiles.get(s.get("profile", ""))
    out = {k: s.get(k) for k in ("status", "params", "step", "found", "already_sorted", "estimate", "progress",
                                 "results", "error", "finished", "started", "auto")}
    bot = profiles.get_bot(p.bot) if p else None
    return dict(out, running=running, profile=s.get("profile"), profile_name=(p.name or p.id) if p else "",
                bot_name=(bot.name or bot.id) if bot else "", history=coldstart.history()[:10],
                auto_max_minutes=coldstart.AUTO_MAX_MINUTES)


@app.get("/api/coldstart")
def get_coldstart():
    return jsonify(ok=True, **cold_state())


@app.post("/api/coldstart/count")
def coldstart_count():
    """Step 1: fetch and count the candidate ads for the selected profile (nothing is sorted yet)."""
    body = request.get_json(force=True) or {}
    if _cold_running():
        raise UserError("A cold start is already running")
    days = int(body.get("days", 14))
    min_score = int(body.get("min_score", 4))
    platform = str(body.get("platform", ""))
    if days not in coldstart.DAYS or not 1 <= min_score <= 5 or platform not in coldstart.PLATFORMS:
        raise UserError("Choose a period, a minimum score and a platform")
    if platform == "finn" and not (_setting("FINN_FETCH_PAGES").lower() in ("1", "true", "yes", "on")
                                   and _setting("FINN_CONTACT_EMAIL")):
        raise UserError("Finn search needs the Finn permission setting on, with a contact email (Sources, Finn)")
    p = profiles.current()
    if profiles.issue(p):
        raise UserError(f"This profile is not ready: {profiles.issue(p)}")
    coldstart.save(dict(status="gathering", step="starting", profile=p.id, started=datetime.now().strftime("%Y-%m-%d %H:%M"),
                        params=dict(days=days, min_score=min_score, platform=platform,
                                    extra=str(body.get("extra", ""))[:1000]),
                        auto=bool(body.get("auto"))))
    _cold_launch("gather")
    return jsonify(ok=True, **cold_state())


@app.post("/api/coldstart/start")
def coldstart_start():
    """Step 2, after the estimate: sort the counted ads and send the summary."""
    if _cold_running():
        raise UserError("A cold start is already running")
    s = coldstart.load()
    if s.get("status") != "ready":
        raise UserError("Count the ads first")
    if not s.get("todo") and not s.get("found_ids"):
        raise UserError("Nothing to sort")
    body = request.get_json(force=True) or {}
    if "extra" in body:
        coldstart.update(params=dict(s["params"], extra=str(body["extra"])[:1000]))
    _cold_launch("sort")
    coldstart.update(status="sorting", progress=dict(done=0, total=len(s["todo"])))
    return jsonify(ok=True, **cold_state())


@app.post("/api/coldstart/stop")
def coldstart_stop():
    if _cold_running():
        _cold["proc"].kill()
        _cold["proc"].wait(timeout=10)
    s = coldstart.load()
    if s.get("status") in ("gathering", "sorting", "ready"):
        coldstart.update(status="stopped", error="")
    return jsonify(ok=True, **cold_state())


@app.post("/api/schedule/mailread")
def save_mailread():
    """The early email read, shared by every profile: {"start": "06:00"} or {"off": true}."""
    body = request.get_json(force=True) or {}
    name = f"{TASK_PREFIX}-EmailRead"
    old = [t for t in list_tasks() if t["kind"] == "email read"]
    if body.get("off"):
        for t in old:
            schedule_task(t["name"], remove=True)
        return jsonify(ok=True, **schedule_state())
    start = str(body.get("start", "06:00")).strip()
    if not HHMM.fullmatch(start):
        raise UserError("Time must be HH:MM")
    if not PYTHONW.exists():
        raise UserError(f"Virtual environment not found: {PYTHONW}")
    for t in old:
        if t["name"] != name:
            schedule_task(t["name"], remove=True)
    schedule_task(name, "-m jobalerts.run --mail-only", start, limit_minutes=15)
    return jsonify(ok=True, **schedule_state())


@app.post("/api/tasks/remove")
def remove_task():
    name = str((request.get_json(force=True) or {}).get("name", ""))
    match = [t for t in list_tasks() if t["name"] == name]
    if not match:
        raise UserError("Only tasks of this tool, in this folder, can be removed here")
    powershell(f"Unregister-ScheduledTask -TaskName {_ps_str(name)} -TaskPath {_ps_str(match[0]['path'])} -Confirm:$false")
    return jsonify(ok=True)


@app.post("/api/run")
def start_run():
    mode = (request.get_json(force=True) or {}).get("mode", "full")
    if _run["proc"] is not None and _run["proc"].poll() is None:
        raise UserError("A run is already in progress")
    args = [str(PYTHONW if PYTHONW.exists() else sys.executable), "-m", "jobalerts.run"]
    if is_user():  # a user runs only their own profile
        if mode != "full":
            raise UserError("Only the admin can do this")
        args += ["--profile", profiles.current().id]
    if mode == "collect":
        args.append("--collect-only")
    _run.update(proc=subprocess.Popen(args, cwd=str(ROOT)), mode=mode,
                started=datetime.now().strftime("%H:%M:%S"))
    return jsonify(ok=True)


@app.get("/api/run")
def run_state():
    p = _run["proc"]
    running = p is not None and p.poll() is None
    return jsonify(ok=True, running=running, mode=_run["mode"], started=_run["started"],
                   exit_code=None if (p is None or running) else p.returncode,
                   log=[] if is_user() else log_tail(40))  # the log is about everyone


# ---------- accounts ----------

@app.get("/api/account")
def get_account():
    a = g.account or {}
    return jsonify(ok=True, role=a.get("role"), username=a.get("username"), must_change=bool(a.get("must_change")))


@app.post("/api/account")
def change_my_password():
    """A user changes their own password (the admin's is on the Phone access page)."""
    if not is_user():
        raise UserError("The admin password is changed on the Phone access page")
    body = request.get_json(force=True) or {}
    u = users.get(g.account["id"])
    if not u.check(str(body.get("current", ""))):
        raise UserError("The current password is wrong")
    try:
        u = users.update(u.id, password=str(body.get("new", "")), by_admin=False)
    except ValueError as e:
        raise UserError(str(e)) from None
    session["auth"] = _fingerprint(u.password_hash)  # stay logged in here; other devices are logged out
    return jsonify(ok=True)


# ---------- Bots, managed one by one (admin) ----------
# A token is only ever pasted into a new bot, or into "Replace token" of one chosen bot, after the
# admin has confirmed which Telegram bot (@handle) replaces which.

TOKEN_FORMAT = re.compile(r"\d{5,}:[\w-]{30,}")
_handles: dict = {}  # token -> Telegram username, so pages don't ask Telegram every time


def bot_handle(bot) -> str:
    tok = bot.token if bot else ""
    if not tok:
        return ""
    if tok not in _handles:
        try:
            _handles[tok] = telegram.api("getMe", _timeout=5, bot=bot).get("username") or ""
        except Exception:
            return ""  # not cached: asked again next time
    return _handles[tok]


def _token_check(token: str, except_bot: str = "") -> dict:
    """Ask Telegram which bot this token belongs to; refuse a bot that is already in the list."""
    token = (token or "").strip()
    if not TOKEN_FORMAT.fullmatch(token):
        raise UserError("This does not look like a bot token (BotFather gives e.g. 123456789:AAH…)")
    number = token.split(":")[0]
    for b in profiles.all_bots():
        if b.id != except_bot and b.token and b.token.split(":")[0] == number:
            raise UserError(f"This Telegram bot is already in the list: {b.name or b.id}")
    try:
        r = requests.post(telegram.API.format(token=token, method="getMe"), timeout=10).json()
    except (requests.RequestException, ValueError):
        raise UserError("Could not reach Telegram: try again") from None
    if not r.get("ok"):
        raise UserError("Telegram refused this token: copy it again from BotFather")
    return dict(handle=r["result"].get("username") or "")


def _admin_bot_by_id(bot_id: str):
    data = profiles.load()
    bot = next((b for b in data["bots"] if b.id == bot_id), None)
    if bot is None:
        raise UserError("Unknown bot")
    return data, bot


@app.post("/api/bots/check")
def bots_check():
    body = request.get_json(force=True) or {}
    return jsonify(ok=True, **_token_check(str(body.get("token", "")), str(body.get("id", ""))))


@app.post("/api/bots/add")
def bots_add():
    """A new bot with its token: never touches another bot."""
    body = request.get_json(force=True) or {}
    name = str(body.get("name", "")).strip()[:40]
    if not name:
        raise UserError("Give the bot a name (for you, e.g. Anna's alerts)")
    token = str(body.get("token", "")).strip()
    found = _token_check(token)
    data = profiles.load()
    bot = profiles.Bot(id=profiles.next_id("b", data["bots"]), name=name)
    bot.token_env = f"BOT_{bot.id.upper()}_TOKEN"
    data["bots"].append(bot)
    write_env({bot.token_env: token})
    profiles.save(data)
    _handles[token] = found["handle"]
    g.audit_note = f"{name}: @{found['handle']} ({bot.id})"
    return jsonify(ok=True, id=bot.id, handle=found["handle"])


@app.post("/api/bots/update")
def bots_update():
    """Rename a bot, link its chat, or replace its token (the page asks for confirmation first)."""
    body = request.get_json(force=True) or {}
    data, bot = _admin_bot_by_id(str(body.get("id", "")))
    if "name" in body:
        name = str(body["name"]).strip()[:40]
        if not name:
            raise UserError("Give the bot a name (for you, e.g. Anna's alerts)")
        bot.name = name
    if "chat_id" in body:
        chat = str(body["chat_id"]).strip()
        if chat and not re.fullmatch(r"-?\d+", chat):
            raise UserError("The chat id is a number (use 'Detect')")
        bot.chat_id = chat
    token = str(body.get("token", "")).strip()
    if token:
        old = bot_handle(bot)
        new = _token_check(token, except_bot=bot.id)["handle"]
        write_env({bot.token_env: token})
        g.audit_note = f"{bot.name or bot.id}: token replaced, @{old or '?'} → @{new}"
    elif "name" in body or "chat_id" in body:
        g.audit_note = f"{bot.name or bot.id} (@{bot_handle(bot) or '?'})"
    profiles.save(data)
    return jsonify(ok=True)


@app.post("/api/bots/assign")
def bots_assign():
    """Which profiles this bot sends to (a profile has one main bot: ticking it here moves it), and
    which profiles it gets a copy of (without buttons)."""
    body = request.get_json(force=True) or {}
    data, bot = _admin_bot_by_id(str(body.get("id", "")))
    wanted = {str(x) for x in body.get("profiles") or []}
    copies = None if body.get("copies") is None else {str(x) for x in body.get("copies") or []} - wanted
    if (wanted | (copies or set())) - {p.id for p in data["profiles"]}:
        raise UserError("Unknown profile")
    if not bot.admin_owned:  # a user's bot only sends that user's alerts
        owner = users.get(bot.owner)
        if (wanted | (copies or set())) - set(owner.profile_ids() if owner else []):
            raise UserError("A user's bot can only send that user's alerts")
    for p in data["profiles"]:
        if p.id in wanted:
            p.bot = bot.id
            if p.copy_bot == bot.id:
                p.copy_bot = ""
        elif p.bot == bot.id:
            p.bot = ""
        if copies is not None:
            if p.id in copies:
                p.copy_bot = bot.id
            elif p.copy_bot == bot.id:
                p.copy_bot = ""
    profiles.save(data)
    return jsonify(ok=True)


@app.post("/api/bots/delete")
def bots_delete():
    """Remove a bot from the list (its profiles are left without a bot). Telegram keeps the bot itself."""
    data, bot = _admin_bot_by_id(str((request.get_json(force=True) or {}).get("id", "")))
    g.audit_note = f"{bot.name or bot.id} (@{bot_handle(bot) or '?'})"
    for p in data["profiles"]:
        if p.bot == bot.id:
            p.bot = ""
    data["bots"] = [b for b in data["bots"] if b.id != bot.id]
    profiles.save(data)
    if bot.token_env and bot.token_env != "TELEGRAM_BOT_TOKEN":
        write_env({bot.token_env: ""})
    return jsonify(ok=True)


@app.post("/api/bots/detect")
def bots_detect():
    _, bot = _admin_bot_by_id(str((request.get_json(force=True) or {}).get("id", "")))
    return jsonify(ok=True, **_detect_chats(bot))


@app.post("/api/bots/test")
def bots_test():
    _, bot = _admin_bot_by_id(str((request.get_json(force=True) or {}).get("id", "")))
    if not bot.token:
        raise UserError("This bot has no token")
    if not str(bot.chat_id).strip():
        raise UserError("Link the chat first (Detect)")
    telegram.send_text("✅ Job alerts: test message from the dashboard. Telegram works.", bot=bot)
    return jsonify(ok=True)


@app.get("/api/backup")
def backup_state():
    from . import backup
    con = db.connect()
    try:
        last = db.get_meta(con, "backup_last")
    finally:
        con.close()
    return jsonify(ok=True, last=last, **backup.state())


@app.post("/api/backup")
def backup_now():
    """Back up now (the nightly one runs by itself); optionally a new folder first."""
    from . import backup
    body = request.get_json(force=True) or {}
    if "folder" in body:
        f = str(body["folder"]).strip()
        if f and not re.fullmatch(r"[A-Za-z]:\\[^<>\"|?*]*", f):
            raise UserError("Give a folder such as D:\\job-alerts-backups")
        write_env({backup.KEY: f})
        g.audit_note = f"folder: {f or backup.DEFAULT_DIR}"
    if body.get("run", True) is False:
        return jsonify(ok=True)
    con = db.connect()
    try:
        r = backup.run(con, who=(getattr(g, "account", None) or {}).get("username", "admin"))
    except Exception as e:
        raise UserError(str(e)[:300]) from None
    finally:
        con.close()
    return jsonify(ok=True, **r)


@app.get("/api/logs/days")
def logs_days():
    return jsonify(ok=True, days=logs.days(), keep=logs.KEEP_DAYS)


@app.get("/api/logs")
def logs_read():
    try:
        r = logs.read(request.args.get("kind", "activity"), request.args.get("day", ""),
                      request.args.get("errors") == "1", request.args.get("q", ""))
    except ValueError as e:
        raise UserError(str(e)) from None
    if request.args.get("kind") != "activity":
        r["entries"] = [telegram_safe(e) for e in r["entries"]]
    return jsonify(ok=True, **r)


@app.get("/api/logs/download")
def logs_download():
    """A zip of the day files of the last N days (all kinds), to look at or send for help."""
    import io
    import zipfile
    n = max(1, min(int(request.args.get("days", "7") or 7), logs.KEEP_DAYS))
    wanted = set(logs.days()[:n])
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(config.LOG_DIR.iterdir()) if config.LOG_DIR.exists() else []:
            m = logs.FILE.match(p.name)
            if m and m.group(2) in wanted:
                z.writestr(p.name, telegram_safe(p.read_text(encoding="utf-8", errors="replace")))
    buf.seek(0)
    return send_file(buf, mimetype="application/zip", as_attachment=True,
                     download_name=f"job-alerts-logs-{datetime.now():%Y-%m-%d}.zip")


@app.get("/api/bots/overview")
def bots_overview():
    """Every Telegram bot: who owns it, its state, its profiles and the users of those profiles."""
    all_users = users.load()
    names = {u.id: u.username for u in all_users}
    notices = (notice_bots() or [None])[0]
    con = db.connect()
    try:
        rows = []
        for b in profiles.all_bots():
            used_by = profiles.profiles_of(b)
            ids = {p.id for p in used_by}
            rows.append(dict(
                id=b.id, name=b.name or b.id, handle=bot_handle(b), chat_id=str(b.chat_id).strip(),
                owner="admin" if b.admin_owned else names.get(b.owner, b.owner),
                admin=b.admin_owned, token=bool(b.token), chat=bool(str(b.chat_id).strip()),
                listening=listener.active(con, b.id), notices=bool(notices and notices.id == b.id),
                profiles=[dict(id=p.id, name=p.name or p.id) for p in used_by],
                copies=[dict(id=p.id, name=p.name or p.id) for p in profiles.all_profiles() if p.copy_bot == b.id],
                users=sorted({u.username for u in all_users if ids & set(u.profile_ids())}),
                owner_profiles=[] if b.admin_owned else (users.get(b.owner).profile_ids() if users.get(b.owner) else []),
            ))
    finally:
        con.close()
    no_bot = [dict(id=p.id, name=p.name or p.id) for p in profiles.all_profiles() if not profiles.get_bot(p.bot)]
    return jsonify(ok=True, bots=rows, no_bot=no_bot)


@app.get("/api/users")
def list_users():
    return jsonify(ok=True, users=[u.public() for u in users.load()],
                   profiles=[dict(id=p.id, name=p.name or p.id) for p in profiles.all_profiles()])


@app.post("/api/users")
def create_user():
    body = request.get_json(force=True) or {}
    try:
        u = users.create(str(body.get("username", "")), str(body.get("password", "")), body.get("profiles") or [])
    except ValueError as e:
        raise UserError(str(e)) from None
    return jsonify(ok=True, user=u.public())


@app.post("/api/users/update")
def update_user():
    body = request.get_json(force=True) or {}
    try:
        u = users.update(str(body.get("id", "")), profile_ids=body.get("profiles"),
                         password=str(body["password"]) if body.get("password") else None)
    except ValueError as e:
        raise UserError(str(e)) from None
    return jsonify(ok=True, user=u.public())


@app.post("/api/users/delete")
def delete_user():
    try:
        users.delete(str((request.get_json(force=True) or {}).get("id", "")))
    except ValueError as e:
        raise UserError(str(e)) from None
    return jsonify(ok=True)


@app.get("/api/history")
def history():
    con = db.connect()
    rows = con.execute(
        "SELECT a.uuid, a.title, a.employer, a.municipal, m.score, m.summary, a.source, a.url, m.sent_at, m.norwegian_required, "
        "(SELECT decision FROM decisions WHERE uuid=a.uuid AND profile_id=:p ORDER BY id DESC LIMIT 1) AS decision, "
        "(SELECT group_concat(text, ' / ') FROM notes WHERE uuid=a.uuid AND profile_id=:p) AS notes "
        "FROM matches m JOIN ads a ON a.uuid=m.uuid WHERE m.profile_id=:p AND m.sent_at IS NOT NULL "
        "ORDER BY m.sent_at DESC LIMIT 100",
        {"p": profiles.current().id},
    ).fetchall()
    con.close()
    out = []
    for r in rows:
        d = dict(r)
        d["docs"] = [p.name for p in cvdocs.documents(uuid=r["uuid"])]
        out.append(d)
    return jsonify(ok=True, rows=out)


def _free_port(preferred: int) -> int:
    """The preferred port if nothing uses it, otherwise any free port."""
    for port in (preferred, 0):
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", port))
            return s.getsockname()[1]
        except OSError:
            continue
        finally:
            s.close()
    raise RuntimeError("No free local port found")


def _is_dashboard(port: int) -> bool:
    try:
        import requests
        r = requests.get(f"http://127.0.0.1:{port}/manifest.webmanifest", timeout=2)
        return r.ok and "Job Alerts" in r.text
    except Exception:
        return False


def main(argv=None) -> int:
    global PORT
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--service", action="store_true", help="always-on mode: fixed port, no window, no browser")
    args = ap.parse_args(argv)
    if args.service:
        config.LOG_DIR.mkdir(parents=True, exist_ok=True)
        logs.split_old_files()  # the old single files become day files (once)
        sys.stdout = sys.stderr = logs.DailyStream("dashboard")  # logs/dashboard-<day>.log
        PORT = service_port()
        if _free_port(PORT) != PORT:
            print(f"{datetime.now():%Y-%m-%d %H:%M} port {PORT} already in use: not starting")
            return 1
        print(f"{datetime.now():%Y-%m-%d %H:%M} dashboard service on http://127.0.0.1:{PORT}/")
        import logging
        logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                            format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        logging.getLogger("werkzeug").setLevel(logging.WARNING)  # no line per request
        logging.getLogger().addHandler(logs.RepeatAlert(logs.notify_admin))  # same error again and again
        logs.audit("Dashboard started", who="system")
        listener.Listener().start()  # Telegram taps, acknowledged within seconds
    else:
        if not args.no_browser and _is_dashboard(service_port()):  # the always-on dashboard is running
            webbrowser.open(f"http://127.0.0.1:{service_port()}/")
            print("The always-on dashboard is already running: opened it in your browser.")
            return 0
        PORT = _free_port(args.port)
        url = f"http://127.0.0.1:{PORT}/"
        print(f"Job alerts dashboard: {url}\nKeep this window open while you use it; close it to stop.")
        if not args.no_browser:
            threading.Timer(1.0, webbrowser.open, (url,)).start()
    ensure_secret_key()  # Flask opens the session before any request handler runs
    if args.service:
        try:
            from waitress import serve  # sturdier than Flask's development server when public
            serve(app, host="127.0.0.1", port=PORT, threads=8, ident="")
            return 0
        except ImportError:
            print("waitress not installed: using Flask's server (pip install -r requirements.txt)")
    app.run(host="127.0.0.1", port=PORT, debug=False, use_reloader=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
