"""Heartbeat to an outside monitor (e.g. Healthchecks.io): "this computer is up".

The always-on dashboard calls HEARTBEAT_URL (in .env) every 5 minutes. When the calls stop
(power cut, frozen computer, no internet, dashboard not running, Windows waiting for a login),
the monitor alerts the admin, and again when they resume. Only an empty request is sent: no
personal data.
"""
import logging
import re
import time

import requests
from dotenv import dotenv_values

from . import config

log = logging.getLogger(__name__)

KEY = "HEARTBEAT_URL"
EVERY_S = 5 * 60
URL = re.compile(r"https://[^\s/?#]+/\S+")


def url() -> str:
    """Read from .env each time: a new address works without a restart."""
    path = config.ROOT / ".env"
    return ((dotenv_values(path).get(KEY) if path.exists() else "") or "").strip()


def valid(u: str) -> bool:
    return bool(URL.fullmatch(u or ""))


def ping(u: str | None = None) -> bool:
    u = url() if u is None else u
    if not valid(u):
        return False
    try:
        r = requests.get(u, timeout=10, headers={"User-Agent": "job-alerts heartbeat"})
        return r.ok
    except requests.RequestException as e:
        log.warning("Heartbeat failed: %s", type(e).__name__)  # never the address: it is a secret
        return False


def loop(stop, sleep_s: int = EVERY_S):
    """Ping now, then every 5 minutes, until `stop` is set (a threading.Event)."""
    while not stop.is_set():
        if url():
            ping()
        stop.wait(sleep_s)


def run_forever():  # python -m jobalerts.heartbeat (testing without the dashboard)
    import threading
    logging.basicConfig(level=logging.INFO)
    loop(threading.Event())
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    run_forever()
