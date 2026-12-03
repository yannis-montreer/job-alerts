"""Cold start: for one profile, look again at every job still open over the last days, sort them
with the AI, and send ONE summary message of the interesting ones.

Useful for a new profile (or a new area). Started by the admin from the dashboard, one platform at
a time, in two steps:
1. gather (count):
   - NAV: read again from its feed, back `days` days, for this profile's area (whatever is stored);
   - Finn: finn.no's job search, newest first, back `days` days, about one request a second
     (Finn's permission: personal use, no reselling; needs FINN_FETCH_PAGES and a contact email).
     Only the cards are read: title, employer, place, a one-line teaser.
   LinkedIn cannot be searched (its terms).
2. sort: the same sorting as every morning (profile text, preferences, past decisions), plus an
   optional extra instruction for this run only. Finn cards are first pre-sorted on their card;
   only the promising ones (score >= PROMISING) have their full page downloaded and are sorted
   again on it. The ads sorted here are marked as sent, so the daily run does not send them
   again; the summary lists those with score >= min_score.

    python -m jobalerts.coldstart gather|sort   (parameters and progress in data/coldstart.json)
"""
import argparse
import json
import logging
import os
import sys
import traceback
from datetime import datetime, timedelta, timezone

from . import config, db, finn, logs, mail, nav, profiles, telegram, triage
from .texts import t

log = logging.getLogger(__name__)

BATCH = 40  # ads per AI call
PREVIEW_BATCH = 100  # Finn cards per AI call (short: title, employer, place, teaser)
PROMISING = 3  # a Finn card with this score or more has its full page read and is sorted again
PROMISING_SHARE = 0.3  # for the estimate only
SECONDS_PER_BATCH = 120  # for the estimate shown before sorting
MAX_ADS = 2500
AUTO_MAX_MINUTES = 15  # "search and sort": sorts right after counting when it takes at most this long
HISTORY_KEEP = 20
DAYS = (7, 14, 30)
PLATFORMS = ("nav", "finn")
NAMES = {"nav": "NAV", "finn": "Finn"}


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


def history_path():
    return state_path().with_name("coldstart_history.json")


def history() -> list[dict]:
    """The last finished cold starts, newest first."""
    try:
        return json.loads(history_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def add_history(entry: dict):
    rows = [entry] + history()
    path = history_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows[:HISTORY_KEEP], ensure_ascii=False, indent=1), encoding="utf-8")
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
        new = db.insert_ad(con, nav.make_record(uuid, entry, ad, modified))
        if new and modified and _aware(datetime.fromisoformat(modified)) >= daily_since:
            # newer than the last daily NAV read: the next one would have handed it to the other
            # profiles of its area, but will now see it as known, so hand it to them here
            for o in others:
                if nav.detail_in_target(ad, o.target_municipalities, o.target_counties):
                    db.add_match(con, o.id, uuid)
        found.append(uuid)
    return found


def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _finn(con, p, since: datetime, progress) -> tuple[list[str], dict]:
    """Every Finn ad published since `since` in the profile's area, from finn.no's search (cards
    only). Returns the ads and their one-line teasers."""
    if not config.FINN_FETCH_PAGES:
        raise RuntimeError("Finn search needs the Finn permission setting on (Sources, Finn)")
    found, teasers = [], {}
    for c in finn.search(since, progress=progress):
        if not mail.in_target(c["location"], p):
            continue
        uuid = f"finn:{c['code']}"
        db.insert_ad(con, dict(uuid=uuid, date_modified=c["published"] or None, title=c["title"],
                               employer=c["employer"], municipal=c["location"].upper() or None,
                               url=f"https://www.finn.no/{c['code']}", application_url=None,
                               description=finn.LIMITED_INFO, source="finn"))
        found.append(uuid)
        if c["teaser"]:
            teasers[uuid] = c["teaser"][:300]
    return found, teasers


def estimate(con, platform: str, todo: list[str]) -> dict:
    if platform != "finn":
        calls = -(-len(todo) // BATCH)
        return dict(ads=len(todo), calls=calls, minutes=round(calls * SECONDS_PER_BATCH / 60), pages=0)
    have = {r["uuid"] for r in con.execute(
        "SELECT uuid FROM ads WHERE uuid IN (%s) AND description IS NOT ?" % ",".join("?" * len(todo)),
        (*todo, finn.LIMITED_INFO))} if todo else set()
    cards = len(todo) - len(have)
    pages = round(cards * PROMISING_SHARE)
    calls = -(-cards // PREVIEW_BATCH) + -(-(pages + len(have)) // BATCH)
    minutes = round((calls * SECONDS_PER_BATCH + pages * (config.FINN_SEARCH_DELAY_S + 1)) / 60)
    return dict(ads=len(todo), calls=calls, minutes=minutes, pages=pages)


def gather(con, p, days: int, platform: str, progress=lambda text: None) -> dict:
    """The candidate ads not sorted yet for this profile, from one platform. Nothing is handed to
    the profile here: counting without sorting changes nothing for its daily run."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    teasers = {}
    if platform == "nav":
        progress("NAV: reading the feed")
        found = _nav(con, p, since, progress)
    elif platform == "finn":
        progress("Finn: searching")
        found, teasers = _finn(con, p, since, progress)
    else:
        raise ValueError(f"Unknown platform: {platform}")
    found = list(dict.fromkeys(found))
    sorted_before = {r["uuid"] for r in con.execute(
        "SELECT uuid FROM matches WHERE profile_id=? AND triaged_at IS NOT NULL", (p.id,))}
    newest = {r["uuid"]: r["first_seen"] for r in con.execute(
        "SELECT uuid, first_seen FROM ads WHERE uuid IN (%s)" % ",".join("?" * len(found)), found)} if found else {}
    todo = sorted((u for u in found if u not in sorted_before), key=lambda u: newest.get(u, ""), reverse=True)[:MAX_ADS]
    already = len(found) - len([u for u in found if u not in sorted_before])
    return dict(found=len(found), already_sorted=already, todo=todo, found_ids=found,
                estimate=estimate(con, platform, todo),
                teasers={u: teasers[u] for u in todo if u in teasers})


# ---------- 2. sort, then one summary ----------

def _rows(con, uuids):
    if not uuids:
        return []
    return con.execute("SELECT * FROM ads WHERE uuid IN (%s) ORDER BY first_seen" % ",".join("?" * len(uuids)),
                       list(uuids)).fetchall()


def _untriaged(con, p, uuids) -> list[str]:
    if not uuids:
        return []
    return [r["uuid"] for r in con.execute(
        "SELECT uuid FROM matches WHERE profile_id=? AND triaged_at IS NULL AND uuid IN (%s)" % ",".join("?" * len(uuids)),
        (p.id, *uuids))]


def _sort_batches(con, p, ads, size, extra, step, progress):
    for i in range(0, len(ads), size):
        batch = ads[i:i + size]
        prompt = triage.build_prompt(con, batch)
        if extra.strip():
            prompt += "\n\n# EXTRA INSTRUCTION FOR THIS SEARCH (from the user)\n" + extra.strip()[:1000]
        triage.save_results(con, p, batch, triage.call_ai(prompt))
        progress(min(i + size, len(ads)), len(ads), step)


def sort(con, p, todo, min_score: int, extra: str = "", teasers: dict | None = None,
         progress=lambda done, total, step="": None) -> list[dict]:
    """Sort; each sorted ad is marked as sent (the summary replaces the daily messages).
    Finn ads known only by their card are pre-sorted on it; the promising ones are read in full
    and sorted again."""
    for uuid in todo:  # handed to the profile now (not when the same job came from another source)
        db.add_match(con, p.id, uuid)
    todo = _untriaged(con, p, todo)
    teasers = teasers or {}
    with profiles.use(p):
        cards = [dict(r) for r in _rows(con, todo) if r["source"] == "finn" and not finn.has_description(r)]
        if cards:
            for ad in cards:  # what the search page showed, for the pre-sort only (never stored)
                if teasers.get(ad["uuid"]):
                    ad["description"] = f"{finn.LIMITED_INFO}\nShort text shown in the search: {teasers[ad['uuid']]}"
            _sort_batches(con, p, cards, PREVIEW_BATCH, extra, "pre-sorting the Finn cards", progress)
            con.commit()
            scores = {r["uuid"]: r["score"] for r in con.execute(
                "SELECT uuid, score FROM matches WHERE profile_id=? AND uuid IN (%s)" % ",".join("?" * len(cards)),
                (p.id, *[a["uuid"] for a in cards]))}
            promising = [dict(uuid=a["uuid"], description=None) for a in cards if (scores.get(a["uuid"]) or 0) >= PROMISING]
            if promising:
                finn.fetch_descriptions(con, promising, delay=config.FINN_SEARCH_DELAY_S, limit=len(promising),
                                        progress=lambda done, total: progress(done, total, "reading the promising Finn ads"))
                read = [a["uuid"] for a in promising if a["description"]]
                con.executemany("UPDATE matches SET triaged_at=NULL WHERE profile_id=? AND uuid=?", [(p.id, u) for u in read])
                con.commit()
        rest = _rows(con, _untriaged(con, p, todo))
        _sort_batches(con, p, rest, BATCH, extra, "sorting", progress)
        con.executemany("UPDATE matches SET sent_at=? WHERE profile_id=? AND uuid=? AND triaged_at IS NOT NULL "
                        "AND sent_at IS NULL", [(db.now_iso(), p.id, u) for u in todo])
        con.commit()
    return recap(con, p, todo, min_score, new=todo)


def recap(con, p, uuids, min_score: int, new=()) -> list[dict]:
    """The interesting ads among uuids; new = the ones this cold start sorted (the others were
    sorted, and sent, before)."""
    new = set(new)
    if not uuids:
        return []
    sql = (telegram.MATCH_SELECT + " WHERE m.profile_id=? AND m.relevant=1 AND m.score>=? AND m.uuid IN (%s)"
           % ",".join("?" * len(uuids)))
    if p.norwegian == "reject":
        sql += " AND NOT coalesce(m.norwegian_required, 0)"
    rows = con.execute(sql + " ORDER BY m.score DESC, a.first_seen DESC", (p.id, min_score, *uuids)).fetchall()
    return [dict(uuid=r["uuid"], title=r["title"], employer=r["employer"], municipal=r["municipal"], url=r["url"],
                 score=r["score"], summary=r["summary"], norwegian_required=r["norwegian_required"], source=r["source"],
                 new=r["uuid"] in new)
            for r in rows]


def send_summary(p, results: list[dict], sorted_n: int, days: int, platform: str = "nav"):
    """One message to the profile's bot (split only past Telegram's size limit)."""
    with profiles.use(p):
        bot = profiles.bot_of(p)
        if not results:
            telegram.send_text(t("coldstart_none", n=sorted_n, days=days, source=NAMES.get(platform, platform)), bot=bot)
            return
        chunk = [t("coldstart_title", n=len(results), total=sorted_n, days=days, source=NAMES.get(platform, platform),
                   new=sum(1 for ad in results if ad.get("new")))]
        for ad in results:
            line = telegram.format_digest_line(ad)
            if ad.get("new"):
                line = line.replace("• ", "• 🆕 ", 1)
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


def _sort_phase(con, p, state):
    params = state.get("params") or {}
    todo = state.get("todo") or []
    update(status="sorting", pid=os.getpid(), progress=dict(done=0, total=len(todo)))
    sort(con, p, todo, int(params["min_score"]), params.get("extra", ""), state.get("teasers"),
         progress=lambda done, total, step="": update(progress=dict(done=done, total=total, step=step)))
    # the whole period, not only what was sorted now: the rest was sorted (and sent) before
    results = recap(con, p, state.get("found_ids") or todo, int(params["min_score"]), new=todo)
    send_summary(p, results, len(todo), int(params["days"]), params.get("platform", "nav"))
    finished = datetime.now().strftime("%Y-%m-%d %H:%M")
    update(status="done", results=results, finished=finished)
    add_history(dict(profile=p.id, profile_name=p.name or p.id, bot=getattr(profiles.get_bot(p.bot), "name", ""),
                     finished=finished, params=params, found=state.get("found"), sorted=len(todo), results=results))
    logs.audit("Cold start finished", who="system", profile=p.name or p.id,
               result=f"{len(results)} interesting in the period, {len(todo)} sorted now")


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
                r = gather(con, p, int(params["days"]), params.get("platform", "nav"),
                           progress=lambda text: update(step=text))
                state = update(status="ready", step="", **r)
                if state.get("auto") and r["estimate"]["minutes"] <= AUTO_MAX_MINUTES:
                    _sort_phase(con, p, state)  # short enough: no need to ask
            else:
                _sort_phase(con, p, state)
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
