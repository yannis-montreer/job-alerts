"""Authenticator-app codes (TOTP, RFC 6238) for the admin's remote login.

Google Authenticator, Microsoft Authenticator, 1Password, Bitwarden... all work: 6 digits,
a new one every 30 seconds, SHA-1. The secret lives in .env (DASHBOARD_TOTP_SECRET); the
recovery codes are stored only as hashes (DASHBOARD_TOTP_RECOVERY) and shown once.
"""
import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

STEP = 30
DIGITS = 6
WINDOW = 1  # also accept the code just before and just after (phone clock a bit off)
RECOVERY_COUNT = 8


def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _key(secret: str) -> bytes:
    s = secret.strip().replace(" ", "").upper()
    return base64.b32decode(s + "=" * (-len(s) % 8))


def code_at(secret: str, step: int) -> str:
    digest = hmac.new(_key(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10 ** DIGITS).zfill(DIGITS)


def verify(secret: str, code: str, last_step: int = -1, now: float | None = None) -> int | None:
    """The time step the code belongs to, or None. A step at or before last_step is refused,
    so a code seen by someone else cannot be used again."""
    code = "".join(ch for ch in str(code or "") if ch.isdigit())
    if not secret or len(code) != DIGITS:
        return None
    current = int((time.time() if now is None else now) // STEP)
    for step in range(current - WINDOW, current + WINDOW + 1):
        if step > last_step and hmac.compare_digest(code_at(secret, step), code):
            return step
    return None


def uri(secret: str, account: str, issuer: str = "Job Alerts") -> str:
    return (f"otpauth://totp/{quote(issuer)}:{quote(account)}?secret={secret}&issuer={quote(issuer)}"
            f"&algorithm=SHA1&digits={DIGITS}&period={STEP}")


def qr_svg(text: str) -> str:
    import segno
    return segno.make(text, error="m").svg_inline(scale=5, dark="#000", light="#fff")


def pretty(secret: str) -> str:
    return " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))


# --- recovery codes: one-time, for a lost phone -----------------------------------------------

def _norm(code: str) -> str:
    return "".join(ch for ch in str(code or "").lower() if ch.isalnum())


def _hash(code: str) -> str:
    return hashlib.sha256(("job-alerts-recovery:" + _norm(code)).encode()).hexdigest()[:32]


def new_recovery_codes() -> tuple[list[str], str]:
    """(codes to show once, value to store)."""
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    codes = ["-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(3)) for _ in range(RECOVERY_COUNT)]
    return codes, ",".join(_hash(c) for c in codes)


def use_recovery(stored: str, code: str) -> str | None:
    """The stored value without this code when it is valid (each code works once), else None."""
    if len(_norm(code)) != 12:
        return None
    hashes = [h for h in (stored or "").split(",") if h]
    h = _hash(code)
    for i, known in enumerate(hashes):
        if hmac.compare_digest(known, h):
            return ",".join(hashes[:i] + hashes[i + 1:])
    return None


def recovery_left(stored: str) -> int:
    return len([h for h in (stored or "").split(",") if h])
