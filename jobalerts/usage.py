"""Tokens used by each AI call, per profile and purpose, for the dashboard's AI page.

Claude's `claude -p --output-format json` reports the tokens of each call: input, cache write,
cache read and output, plus the cost the same call would have at API prices. With a Pro or Max
subscription nothing is billed per call, but this cost is a fair way to compare calls and models,
and it follows what counts against the subscription's usage limits.
"""
import logging
from datetime import datetime, timedelta, timezone

from . import db, profiles

log = logging.getLogger(__name__)

PURPOSES = ("sorting", "kit", "company site", "cv", "profile draft", "other")


def record(data: dict, purpose: str, seconds: float = 0.0):
    """Store one call's usage (the JSON of claude -p). Never raises: counting must not break a run."""
    try:
        u = data.get("usage") or {}
        model = ",".join((data.get("modelUsage") or {}).keys())[:80]
        try:
            pid = profiles.current().id
        except Exception:
            pid = ""
        con = db.connect()
        try:
            con.execute(
                "INSERT INTO ai_usage(at, profile_id, purpose, model, input_tokens, cache_write, cache_read, "
                "output_tokens, cost_usd, seconds) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (db.now_iso(), pid, purpose or "other", model, int(u.get("input_tokens") or 0),
                 int(u.get("cache_creation_input_tokens") or 0), int(u.get("cache_read_input_tokens") or 0),
                 int(u.get("output_tokens") or 0), float(data.get("total_cost_usd") or 0), round(seconds, 1)))
            con.commit()
        finally:
            con.close()
    except Exception as e:
        log.warning("AI usage not recorded: %s", str(e)[:200])


def summary(con, days: int = 7) -> dict:
    """Totals per day and profile, and per profile and purpose, over the last `days` days."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    names = {p.id: p.name or p.id for p in profiles.all_profiles()}
    cols = ("SUM(input_tokens + cache_write + cache_read) AS tokens_in, SUM(output_tokens) AS tokens_out, "
            "SUM(cost_usd) AS cost, COUNT(*) AS calls")

    def rows(sql):
        out = []
        for r in con.execute(sql, (since,)).fetchall():
            d = dict(r)
            d["profile"] = names.get(d.get("profile_id"), d.get("profile_id") or "-")
            d["cost"] = round(d["cost"] or 0, 2)
            out.append(d)
        return out

    return dict(
        days=days,
        by_day=rows(f"SELECT substr(at, 1, 10) AS day, profile_id, {cols} FROM ai_usage WHERE at >= ? "
                    "GROUP BY 1, 2 ORDER BY 1 DESC, 2"),
        by_purpose=rows(f"SELECT profile_id, purpose, {cols} FROM ai_usage WHERE at >= ? "
                        "GROUP BY 1, 2 ORDER BY 1, cost DESC"),
    )
