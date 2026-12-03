"""Cold start: for one profile, look again at every job still open over the last days, sort them
with the AI, and send ONE summary message of the interesting ones.

Useful for a new profile (or a new area). Started by the admin from the dashboard, in two steps:
1. gather: NAV is read again from its feed, back `days` days, for this profile's area (a fresh
   fetch, whatever is already stored). Finn and LinkedIn cannot be searched (their terms): only the
   ads that already came through their alert emails are used.
2. sort: the same sorting as every morning (profile text, preferences, past decisions), in batches,
   plus an optional extra instruction for this run only. The ads sorted here are marked as sent,
   so the daily run does not send them again; the summary lists those with score >= min_score.

    python -m jobalerts.coldstart gather|sort   (parameters and progress in data/coldstart.json)
"""
import argparse
import json
import logging
import os
import sys
import traceback
from datetime import datetime, timedelta, timezone

from . import config, db, logs, mail, nav, profiles, telegram, triage
from .texts import t

log = logging.getLogger(__name__)

BATCH = 40  # ads per AI call
SECONDS_PER_BATCH = 120  # for the estimate shown before sorting
MAX_ADS = 1500
DAYS = (7, 14, 30)
SOURCES = ("nav", "email")


def state_path():
    return config.ROOT / "data" / "coldstart.json"


def load() -> dict:
    try:
        return json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save(state: dict):
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def update(**changes) -> dict:
    state = load()
    state.update(changes)
    save(state)
    return state


# ---------- 1. gather ----------

def _nav(con, p, since: datetime, progress) -> list[str]:
    """Every NAV ad still open in the profile's area, changed since `since` (fresh from the feed)."""
    feed = nav.Feed()
    latest = {}  # the feed is a change log: keep each ad's last entry
    for n, item in enumerate(feed.items_since(since), 1):
        entry = item.get("_feed_entry") or {}
        latest[entry.get("uuid") or item["id"]] = item
        if n % 500 == 0:
            progress(f"NAV: {n} changes read")
    munis = p.target_municipalities
    others = [x for x in profiles.all_profiles() if x.id != p.id]
    last = db.get_meta(con, "nav_last_success")
    daily_since = datetime.fromisoformat(last) if last else datetime.now(timezone.utc)
    found, checked = [], 0
    for uuid, item in latest.items():
        entry = item.get("_feed_entry") or {}
        if entry.get("status") != "ACTIVE" or not nav.is_target_location(entry, munis):
            continue
        muni = (entry.get("municipal") or "").strip().upper()
        if db.is_seen(con, uuid) and muni in munis:
            found.append(uuid)
            continue
        ad = feed.detail(item["url"])
        checked += 1
        if checked % 25 == 0:
            progress(f"NAV: {checked} ads opened, {len(found)} in the area")
        if ad is None or not nav.detail_in_target(ad, munis, p.target_counties):
            continue
        modified = item.get("date_modified") or entry.get("sistEndret")
        if db.insert_ad(con, nav.make_record(uuid, entry, ad, modified)) and modified                 and _aware(datetime.fromisoformat(modified)) >= daily_since:
            # newer than the last daily NAV read: the next one would have handed it to the other
            # profiles of its area, but will now see it as known, so hand it to them here
            for o in others:
                if nav.detail_in_target(ad, o.target_municipalities, o.target_counties):
                    db.add_match(con, o.id, uuid)
        found.append(uuid)
    return found


def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _emails(con, p, since: datetime) -> list[str]:
    """Finn / LinkedIn ads already received through alert emails, in the profile's area."""
    rows = con.execute("SELECT uuid, municipal FROM ads WHERE source IN ('finn', 'linkedin') AND first_seen >= ?",
                       (since.isoformat(timespec="seconds"),)).fetchall()
    return [r["uuid"] for r in rows if mail.in_target(r["municipal"] or "", p)]


def gather(con, p, days: int, sources, progress=lambda text: None) -> dict:
    """The candidate ads not sorted yet for this profile. Nothing is handed to the profile here:
    counting without sorting changes nothing for its daily run."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    found = []
    if "nav" in sources and config.SOURCE_NAV:
        progress("NAV: reading the feed")
        found += _nav(con, p, since, progress)
    if "email" in sources:
        found += _emails(con, p, since)
    found = list(dict.fromkeys(found))
    sorted_before = {r["uuid"] for r in con.execute(
        "SELECT uuid FROM matches WHERE profile_id=? AND triaged_at IS NOT NULL", (p.id,))}
    newest = {r["uuid"]: r["first_seen"] for r in con.execute(
        "SELECT uuid, first_seen FROM ads WHERE uuid IN (%s)" % ",".join("?" * len(found)), found)} if found else {}
    todo = sorted((u for u in found if u not in sorted_before), key=lambda u: newest.get(u, ""), reverse=True)[:MAX_ADS]
    already = len(found) - len([u for u in found if u not in sorted_before])
    batches = -(-len(todo) // BATCH)
    return dict(found=len(set(found)), already_sorted=already, todo=todo,
                estimate=dict(ads=len(todo), calls=batches, minutes=round(batches * SECONDS_PER_BATCH / 60)))


# ---------- 2. sort, then one summary ----------

def sort(con, p, todo, min_score: int, extra: str = "", progress=lambda done, total: None) -> list[dict]:
    """Sort in batches; each sorted ad is marked as sent (the summary replaces the daily messages)."""
    for uuid in todo:  # handed to the profile now (not when the same job came from another source)
        db.add_match(con, p.id, uuid)
    todo = [r["uuid"] for r in con.execute(
        "SELECT uuid FROM matches WHERE profile_id=? AND triaged_at IS NULL AND uuid IN (%s)" % ",".join("?" * len(todo)),
        (p.id, *todo))] if todo else []
    total, done = len(todo), 0
    with profiles.use(p):
        for i in range(0, total, BATCH):
            uuids = todo[i:i + BATCH]
            ads = con.execute("SELECT * FROM ads WHERE uuid IN (%s) ORDER BY first_seen" % ",".join("?" * len(uuids)),
                              uuids).fetchall()
            prompt = triage.build_prompt(con, ads)
            if extra.strip():
                prompt += ("\n\n# EXTRA INSTRUCTION FOR THIS SEARCH (from the user)\n" + extra.strip()[:1000])
            triage.save_results(con, p, ads, triage.call_ai(prompt))
            con.executemany("UPDATE matches SET sent_at=? WHERE profile_id=? AND uuid=? AND triaged_at IS NOT NULL "
                            "AND sent_at IS NULL", [(db.now_iso(), p.id, u) for u in uuids])
            con.commit()
            done += len(uuids)
            progress(done, total)
    return recap(con, p, todo, min_score)


def recap(con, p, uuids, min_score: int) -> list[dict]:
    if not uuids:
        return []
    sql = (telegram.MATCH_SELECT + " WHERE m.profile_id=? AND m.relevant=1 AND m.score>=? AND m.uuid IN (%s)"
           % ",".join("?" * len(uuids)))
    if p.norwegian == "reject":
        sql += " AND NOT coalesce(m.norwegian_required, 0)"
    rows = con.execute(sql + " ORDER BY m.score DESC, a.first_seen DESC", (p.id, min_score, *uuids)).fetchall()
    return [dict(uuid=r["uuid"], title=r["title"], employer=r["employer"], municipal=r["municipal"], url=r["url"],
                 score=r["score"], summary=r["summary"], norwegian_required=r["norwegian_required"], source=r["source"])
            for r in rows]


def send_summary(p, results: list[dict], sorted_n: int, days: int):
    """One message to the profile's bot (split only past Telegram's size limit)."""
    with profiles.use(p):
        bot = profiles.bot_of(p)
        if not results:
            telegram.send_text(t("coldstart_none", n=sorted_n, days=days), bot=bot)
            return
        chunk = [t("coldstart_title", n=len(results), total=sorted_n, days=days)]
        for ad in results:
            line = telegram.format_digest_line(ad)
            if len("\n".join(chunk + [line])) > 3900:
                telegram.api("sendMessage", bot=bot, chat_id=telegram.chat_id(bot), text="\n".join(chunk),
                             parse_mode="HTML", link_preview_options={"is_disabled": True})
                chunk = []
            chunk.append(line)
        telegram.api("sendMessage", bot=bot, chat_id=telegram.chat_id(bot), text="\n".join(chunk),
                     parse_mode="HTML", link_preview_options={"is_disabled": True})


# ---------- the background process started by the dashboard ----------

def _profile(state) -> profiles.Profile:
    p = profiles.get(state.get("profile", ""))
    if not p:
        raise RuntimeError(f"Unknown profile: {state.get('profile')}")
    return p


def run_phase(phase: str) -> int:
    from .run import RunLock, scrub  # one run at a time, never at the same time as a daily run
    state = load()
    params = state.get("params") or {}
    try:
        p = _profile(state)
        con = db.connect()
        with RunLock():
            if phase == "gather":
                update(status="gathering", step="starting", pid=os.getpid())
                r = gather(con, p, int(params["days"]), params.get("sources") or SOURCES,
                           progress=lambda text: update(step=text))
                update(status="ready", step="", **r)
            else:
                todo = state.get("todo") or []
                update(status="sorting", pid=os.getpid(), progress=dict(done=0, total=len(todo)))
                results = sort(con, p, todo, int(params["min_score"]), params.get("extra", ""),
                               progress=lambda done, total: update(progress=dict(done=done, total=total)))
                send_summary(p, results, len(todo), int(params["days"]))
                update(status="done", results=results, finished=datetime.now().strftime("%Y-%m-%d %H:%M"))
                logs.audit("Cold start finished", who="system", profile=p.name or p.id,
                           result=f"{len(results)} interesting of {len(todo)} sorted")
        return 0
    except Exception as e:
        log.error("Cold start failed:\n%s", scrub(traceback.format_exc()))
        update(status="failed", error=scrub(str(e))[:400])
        return 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("phase", choices=("gather", "sort"))
    args = ap.parse_args(argv)
    logs.setup("runs", False)
    logging.info("=== cold start: %s ===", args.phase)
    return run_phase(args.phase)


if __name__ == "__main__":
    sys.exit(main())
