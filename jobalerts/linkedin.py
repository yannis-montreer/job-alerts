"""LinkedIn via its job alert emails, read from Gmail over IMAP (SOURCE_LINKEDIN=true).

Only the alert emails received in your own mailbox are read. By default no linkedin.com page is
downloaded: LinkedIn's terms forbid automated access without express permission. Only title,
company, location and link are known, so these ads are sorted on that and arrive with a
"limited preview" note.

With LINKEDIN_FETCH_PAGES=true (only if LinkedIn gave YOU written permission), the public page of
each ad from the alert emails that is in a profile's area and not sorted yet is read once, before
sorting: one batch a day (the first daily run), at most LINKEDIN_MAX_PAGES_PER_DAY pages a day,
at least 5 seconds apart, with a User-Agent that names the tool and a contact email. No search,
no member profile, no login. Only the description is kept, on this computer.

With LINKEDIN_APIFY=true and APIFY_TOKEN (only if LinkedIn gave YOU written permission to use the
Apify actor as your processor): once a day, each profile's LinkedIn job search (its alert's search
URL, restricted to the last 24 hours) is read by the Apify actor curious_coder/linkedin-jobs-scraper,
at most LINKEDIN_APIFY_MAX_PER_DAY ads a day in all, and LINKEDIN_APIFY_MAX_PER_MONTH a month
(spread over the days left). Only title, company, place, link and
description are kept (no poster names or profiles). Ads already known from an alert email get
their description; the others are added. Then the usual sorting.

Delete the stored LinkedIn descriptions when the job search ends:  python -m jobalerts.linkedin --purge

The parser follows the usual plain-text layout of LinkedIn job alerts: for each job, a few lines
(title, company, location, sometimes badges) and a link to linkedin.com/.../jobs/view/<id>.
"""
import logging
import re
import sys
import time
from datetime import date
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

from . import config, db, mail, profiles
from .mail import in_target

log = logging.getLogger(__name__)

ALERT_SENDER = "jobalerts-noreply@linkedin.com"
LIMITED_INFO = (
    "(LinkedIn ad: the description is not available. Only the title, company and location are "
    "known, from the alert email.)"
)
JOB_RE = re.compile(r"linkedin\.com/(?:comm/)?jobs/view/(\d+)")
NOISE_RE = re.compile(
    r"https?://|^view job|^see all jobs|apply|applicant|connection|alumni|recruiting|promoted|"
    r"^[-=_*·•\s]+$|^\d+\s+(?:new\s+)?jobs?\b|job alert|^unsubscribe|^manage", re.I)
COUNTRY_RE = re.compile(r",?\s*(?:Norway|Norge|Noreg)\s*$", re.I)


def parse_alert_text(text: str) -> list[dict]:
    """Extract (id, title, company, location) for each job of a LinkedIn alert email."""
    lines = [l.strip() for l in text.splitlines()]
    ads, seen, block = [], set(), []
    for line in lines:
        m = JOB_RE.search(line)
        if not m:
            if line and not NOISE_RE.search(line):
                block.append(line)
            elif line and re.match(r"^[-=_]{5,}$", line):
                block = []  # separator between jobs
            continue
        job_id = m.group(1)
        if job_id not in seen and len(block) >= 2:
            if len(block) >= 3:
                title, company, location = block[-3], block[-2], block[-1]
            else:
                title, company, location = block[-2], block[-1], ""
            seen.add(job_id)
            ads.append(dict(id=job_id, title=title, company=company, location=location))
        block = []
    return ads


def clean_location(location: str) -> str:
    """"Oslo, Oslo, Norway" -> "Oslo, Oslo"; "Norway" alone (remote) -> "" (unknown, kept)."""
    loc = re.sub(r"\s*\((?:hybrid|on-site|remote|hybrid work)\)\s*$", "", location or "", flags=re.I)
    return COUNTRY_RE.sub("", loc).strip(" ,")


def check_connection(days: int = 14, profile=None) -> dict:
    p = profile or profiles.current()
    box = p.linkedin_mailbox
    found = mail.alert_messages(ALERT_SENDER, box, mail.days_ago(days))
    group = [x for x in profiles.all_profiles() if x.linkedin_mailbox == box] or [p]
    texts = [text for subject, text in found if p in profiles.alert_readers(group, subject, "linkedin")]
    ads = [ad for text in texts for ad in parse_alert_text(text)]
    return dict(mailbox=box, days=days, emails=len(texts), other=len(found) - len(texts), ads=len(ads),
                in_area=sum(in_target(clean_location(ad["location"]), p) for ad in ads), subject=p.linkedin_subject)


def fetch_new_ads(con, profile_list=None):
    """Same as Finn: each profile's LinkedIn mailbox, ads handed to the profiles in whose area they are."""
    if not config.SOURCE_LINKEDIN:
        return [], {}
    if not mail.credentials():
        log.info("LinkedIn: GMAIL_ADDRESS / GMAIL_APP_PASSWORD not set, source skipped")
        return [], {}
    stats = dict(emails=0, other_alerts=0, ads=0, out_of_area=0, seen=0, new=0)
    new_ads = []
    for box, group in mail.by_mailbox(profile_list or profiles.all_profiles(), "linkedin_mailbox").items():
        key = f"linkedin_last_success:{box}"
        done = []  # emails whose ads are all saved: these may go to the Trash
        for message in mail.alert_messages(ALERT_SENDER, box, mail.since_for(con, key, "linkedin_last_success")):
            subject, text = message
            readers = profiles.alert_readers(group, subject, "linkedin")  # whose alert this is
            if not readers:  # someone else's LinkedIn alert: never moved
                stats["other_alerts"] += 1
                continue
            stats["emails"] += 1
            done.append(getattr(message, "uid", ""))
            for ad in parse_alert_text(text):
                stats["ads"] += 1
                uuid = f"linkedin:{ad['id']}"
                location = clean_location(ad["location"])
                wanted = [p for p in readers if in_target(location, p)]
                if db.is_seen(con, uuid):
                    stats["seen"] += 1
                    for p in wanted:
                        db.add_match(con, p.id, uuid)
                    continue
                if not wanted:
                    stats["out_of_area"] += 1
                    continue
                record = dict(
                    uuid=uuid, date_modified=None, title=ad["title"], employer=ad["company"],
                    municipal=location.upper() or None,
                    url=f"https://www.linkedin.com/jobs/view/{ad['id']}/", application_url=None,
                    description=LIMITED_INFO, source="linkedin",
                )
                if db.insert_ad(con, record):
                    stats["new"] += 1
                    new_ads.append(record)
                for p in wanted:
                    db.add_match(con, p.id, uuid)
        db.set_meta(con, key, db.now_iso())
        if config.LINKEDIN_TRASH_READ:
            stats["trashed"] = stats.get("trashed", 0) + mail.trash_read(
                con, box, done, "LinkedIn")
    log.info("LinkedIn: %s", stats)
    return new_ads, stats


# ---------- ad pages (only with LinkedIn's written permission, LINKEDIN_FETCH_PAGES=true) ----------

MIN_DELAY_S = 5
BLOCKED = (403, 429, 999)  # LinkedIn says no: stop the batch at once


def user_agent() -> str:
    email = config.LINKEDIN_CONTACT_EMAIL or config.FINN_CONTACT_EMAIL
    if not email:
        raise RuntimeError("LINKEDIN_CONTACT_EMAIL is required to read LinkedIn pages (a contact in the User-Agent)")
    return f"job-alerts/1.0 (personal job search tool; contact: {email})"


def page_url(ad) -> str:
    return f"https://www.linkedin.com/jobs/view/{ad['uuid'].removeprefix('linkedin:')}/"


def extract_description(page_html: str) -> str | None:
    """The ad text of a public LinkedIn job page: its schema.org JobPosting, else the description block."""
    from . import finn
    from .nav import html_to_text
    text = finn.extract_description(page_html)
    if text and re.search(r"</?[a-z][^>]*>", text, re.I):  # LinkedIn escapes the HTML inside its JSON-LD
        text = html_to_text(text).strip()
    if text:
        return text
    m = re.search(r'<div[^>]*class="[^"]*show-more-less-html__markup[^"]*"[^>]*>(.*?)</div>\s*(?:<button|</section>|</div>)',
                  page_html, flags=re.S)
    text = html_to_text(m.group(1)).strip() if m else ""
    return text if len(text) > 50 else None


def pending(con) -> list[dict]:
    """LinkedIn ads from the alert emails, still without their text, that some profile has not sorted yet."""
    rows = con.execute(
        "SELECT * FROM ads a WHERE a.source='linkedin' AND a.description=? AND EXISTS "
        "(SELECT 1 FROM matches m WHERE m.uuid=a.uuid AND m.triaged_at IS NULL) ORDER BY a.first_seen DESC",
        (LIMITED_INFO,)).fetchall()
    return [dict(r) for r in rows]


def pages_used(con, day: str) -> int:
    used_day, _, n = (db.get_meta(con, "linkedin_pages_day") or "").partition(" ")
    return int(n) if used_day == day and n.isdigit() else 0


def fetch_pages(con, delay: float | None = None, today: str | None = None) -> dict | None:
    """Read the pages of the pending ads: one batch a day, capped, slow, identified."""
    if not config.LINKEDIN_FETCH_PAGES:
        return None
    day = today or date.today().isoformat()
    if db.get_meta(con, "linkedin_batch_day") == day:
        return dict(batch="already done today")
    ads = pending(con)
    if not ads:
        return dict(batch="nothing to read")
    agent = user_agent()
    db.set_meta(con, "linkedin_batch_day", day)  # one batch a day, even if this one stops half-way
    delay = max(MIN_DELAY_S, config.LINKEDIN_DELAY_S if delay is None else delay)
    cap = min(config.LINKEDIN_MAX_PAGES_PER_DAY, 100)
    session = requests.Session()
    session.headers.update({"User-Agent": agent, "Accept-Language": "en;q=0.9,nb;q=0.8"})
    stats = dict(fetched=0, failed=0, skipped=0)
    used = pages_used(con, day)
    for i, ad in enumerate(ads):
        if used >= cap:
            stats["skipped"] = len(ads) - i
            break
        if i:
            time.sleep(delay)
        used += 1
        db.set_meta(con, "linkedin_pages_day", f"{day} {used}")  # counted before asking
        try:
            r = session.get(page_url(ad), timeout=30, allow_redirects=False)  # a redirect would be a 2nd page
        except requests.RequestException as e:
            log.warning("LinkedIn page %s: %s", page_url(ad), e)
            stats["failed"] += 1
            continue
        if r.status_code in BLOCKED:
            log.warning("LinkedIn answered %s: batch stopped", r.status_code)
            stats["blocked"] = r.status_code
            stats["skipped"] = len(ads) - i - 1
            break
        text = extract_description(r.text) if r.status_code == 200 else None
        if not text:
            stats["failed"] += 1
            continue
        con.execute("UPDATE ads SET description=? WHERE uuid=?", (text, ad["uuid"]))
        con.commit()
        stats["fetched"] += 1
    stats["pages_today"] = used
    log.info("LinkedIn pages: %s", stats)
    return stats


# ---------- LinkedIn search through Apify (only with LinkedIn's written permission) ----------

APIFY_URL = "https://api.apify.com/v2/acts/{actor}/run-sync-get-dataset-items"
SEARCH_RE = re.compile(r"^https://(?:www\.|[a-z]{2}\.)?linkedin\.com/jobs/search/?(?:\?.*)?$")


def valid_search_url(url: str) -> bool:
    return bool(SEARCH_RE.match((url or "").strip()))


def last_day(url: str) -> str:
    """The same search, limited to the ads posted in the last 24 hours (LinkedIn's f_TPR filter)."""
    parts = urlsplit(url.strip())
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in ("f_TPR", "start", "currentJobId")]
    query.append(("f_TPR", "r86400"))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def apify_used(con, day: str) -> int:
    used_day, _, n = (db.get_meta(con, "linkedin_apify_day") or "").partition(" ")
    return int(n) if used_day == day and n.isdigit() else 0


def apify_month_used(con, month: str) -> int:
    used_month, _, n = (db.get_meta(con, "linkedin_apify_month") or "").partition(" ")
    return int(n) if used_month == month and n.isdigit() else 0


def apify_day_cap(con, day: str) -> int:
    """Today's ads: at most 100, and the month's budget left shared by the days left."""
    import calendar
    d = date.fromisoformat(day)
    days_left = calendar.monthrange(d.year, d.month)[1] - d.day + 1
    month_left = max(0, config.LINKEDIN_APIFY_MAX_PER_MONTH - apify_month_used(con, day[:7]))
    return min(config.LINKEDIN_APIFY_MAX_PER_DAY, 100, month_left // days_left)


def _job_id(item: dict) -> str:
    m = JOB_RE.search(str(item.get("link") or item.get("url") or ""))
    jid = str(item.get("id") or "").strip()
    return jid if jid.isdigit() else (m.group(1) if m else "")


def _description(item: dict) -> str:
    from .nav import html_to_text
    text = str(item.get("descriptionText") or "").strip()
    if not text and item.get("descriptionHtml"):
        text = html_to_text(str(item["descriptionHtml"])).strip()
    return text


def _apply_url(item: dict) -> str | None:
    """The ad's "Apply" link when it leads off LinkedIn (the employer's site), else None."""
    url = str(item.get("applyUrl") or "").strip()
    if not url.startswith(("https://", "http://")) or "linkedin.com" in url.split("/")[2].lower():
        return None
    return url[:1000]


def apify_search(search_url: str, limit: int, timeout: int = 290) -> list[dict]:
    """One run of the actor on one search URL; its dataset items."""
    r = requests.post(APIFY_URL.format(actor=config.APIFY_ACTOR), timeout=timeout,
                      headers={"Authorization": f"Bearer {config.APIFY_TOKEN}"},  # never in the URL
                      json={"urls": [search_url], "limitPerSource": limit, "scrapeCompany": False,
                            # keep the search as written: the actor would turn filters into extra keywords
                            "autoConvertToAiSearch": False})
    if r.status_code >= 400:
        raise RuntimeError(f"Apify answered {r.status_code}: {r.text[:200]}")
    items = r.json()
    return items if isinstance(items, list) else []


def apify_batch(con, today: str | None = None, profile_list=None, limit: int | None = None) -> dict | None:
    """Once a day: each profile's LinkedIn search (last 24 h) through Apify, 100 ads a day at most."""
    if not (config.LINKEDIN_APIFY and config.APIFY_TOKEN):
        return None
    day = today or date.today().isoformat()
    if db.get_meta(con, "linkedin_apify_batch") == day:
        return dict(batch="already done today")
    searching = [p for p in (profile_list or profiles.all_profiles()) if valid_search_url(p.linkedin_search)]
    if not searching:
        return dict(batch="no profile has a LinkedIn search URL")
    db.set_meta(con, "linkedin_apify_batch", day)  # one batch a day, even if this one stops half-way
    cap = apify_day_cap(con, day)
    stats = dict(runs=0, ads=0, new=0, completed=0, out_of_area=0, errors=0)
    for i, p in enumerate(searching):
        left = cap - apify_used(con, day)
        share = left // (len(searching) - i)  # the rest of today's ads, shared by the profiles left
        if limit is not None:
            share = min(share, limit)
        if share <= 0:
            break
        try:
            items = apify_search(last_day(p.linkedin_search), share)
        except Exception as e:
            log.warning("Apify (%s): %s", p.name or p.id, str(e)[:300])
            stats["errors"] += 1
            continue
        stats["runs"] += 1
        items = items[:share]  # never more than asked, whatever the actor returns
        db.set_meta(con, "linkedin_apify_day", f"{day} {apify_used(con, day) + len(items)}")
        db.set_meta(con, "linkedin_apify_month", f"{day[:7]} {apify_month_used(con, day[:7]) + len(items)}")
        for item in items:
            job_id, text = _job_id(item), _description(item)
            if not job_id:
                continue
            stats["ads"] += 1
            uuid = f"linkedin:{job_id}"
            location = clean_location(str(item.get("location") or ""))
            if not in_target(location, p):
                stats["out_of_area"] += 1
                continue
            row = con.execute("SELECT description FROM ads WHERE uuid=?", (uuid,)).fetchone()
            if row is None:
                record = dict(uuid=uuid, date_modified=None, title=str(item.get("title") or "")[:300],
                              employer=str(item.get("companyName") or "")[:200], municipal=location.upper() or None,
                              url=f"https://www.linkedin.com/jobs/view/{job_id}/", application_url=_apply_url(item),
                              description=text or LIMITED_INFO, source="linkedin")
                if db.insert_ad(con, record):
                    stats["new"] += 1
            else:
                if text and row["description"] in (None, "", LIMITED_INFO):
                    con.execute("UPDATE ads SET description=? WHERE uuid=?", (text, uuid))
                    stats["completed"] += 1
                if _apply_url(item):
                    con.execute("UPDATE ads SET application_url=coalesce(application_url, ?) WHERE uuid=?",
                                (_apply_url(item), uuid))
                con.commit()
            db.add_match(con, p.id, uuid)
    stats["ads_today"] = apify_used(con, day)
    log.info("LinkedIn through Apify: %s", stats)
    return stats


def purge(con) -> int:
    """Delete stored LinkedIn descriptions and summaries (to do when the job search ends)."""
    cur = con.execute(
        "UPDATE ads SET description=?, summary_fr=NULL WHERE source='linkedin' "
        "AND (description IS NOT ? OR summary_fr IS NOT NULL)", (LIMITED_INFO, LIMITED_INFO))
    con.execute("UPDATE matches SET summary=NULL WHERE uuid LIKE 'linkedin:%' AND summary IS NOT NULL")
    con.commit()
    return cur.rowcount


def main() -> int:
    if "--purge" in sys.argv:
        n = purge(db.connect())
        print(f"LinkedIn: descriptions and summaries deleted for {n} ad(s).")
        return 0
    print("Usage: python -m jobalerts.linkedin --purge")
    return 1


if __name__ == "__main__":
    sys.exit(main())
