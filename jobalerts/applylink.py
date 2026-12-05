"""Apply on the employer's own site rather than through a middleman platform.

Some apply links go through a platform that asks for your email and CV and only then sends you
to the employer's real application page (e.g. The Hub). So:
- every offer (except Finn's, whose ad is read in full) and every kit gets a second link: a web
  search for the job on the employer's own site;
- after a Keep (never before), when the apply link is on a middleman site, or a LinkedIn or Finn ad
  has no link to the employer's site, one AI call with web search looks for the same job on the
  employer's careers page. Its link is added only when the page shows the same job; otherwise the
  original link and the search link stay.
The easy-apply link (LinkedIn, Finn, NAV's arbeidsplassen) is always kept next to it.
linkedin.com and finn.no pages are never fetched by the lookup.
"""
import logging
import os
from urllib.parse import quote_plus, urlparse

from . import config

log = logging.getLogger(__name__)

KEY = "MIDDLEMAN_SITES"
DEFAULT_MIDDLEMEN = ("thehub.io", "getro.com", "jobs.startuplab.no", "glassdoor.com", "indeed.com",
                     "karrierestart.no", "jobbsafari.no", "simplyhired.com", "talent.com", "jooble.org")
EASY_APPLY = ("linkedin.com", "finn.no", "arbeidsplassen.nav.no", "nav.no")
LOOKUP_TIMEOUT_S = 240

SCHEMA = {
    "type": "object",
    "properties": {
        "found": {"type": "boolean"},
        "url": {"type": "string"},
        "page_title": {"type": "string"},
        "note": {"type": "string"},
    },
    "required": ["found", "url", "page_title", "note"],
}

PROMPT = """Find this job ad on the employer's OWN website (its careers page, or its own applicant
tracking system such as Teamtailor, Workday, Greenhouse, Lever, Jobylon, ReachMee, Webcruiter,
Jobbnorge, Varbi or Recman, hosted for that employer).

Job title: {title}
Employer: {employer}
Place: {place}
Current link (a job board or middleman platform, not the employer's own site): {link}

Rules:
- Use web search, then open the page you find to check it.
- found=true only if the page is the employer's own posting of THE SAME job (same or translated title,
  same employer) and it is still open. Give that page's address in url and its title in page_title.
- Never give a job board, a recruiting platform or an aggregator ({middlemen}), LinkedIn or Finn.
- Never open linkedin.com or finn.no pages.
- If not sure, found=false and url="". Say in note, in one short sentence, what you found.
"""


def host(url: str) -> str:
    try:
        h = (urlparse(url or "").hostname or "").lower()
    except ValueError:
        return ""
    return h[4:] if h.startswith("www.") else h


def _on(h: str, domains) -> bool:
    return any(h == d or h.endswith("." + d) for d in domains)


def middlemen() -> tuple[str, ...]:
    raw = os.getenv(KEY, "").strip()
    if not raw:
        return DEFAULT_MIDDLEMEN
    sites = []
    for part in raw.replace("\n", ",").split(","):
        h = host(part.strip() if "//" in part else "https://" + part.strip())
        if h:
            sites.append(h)
    return tuple(sites)


def apply_link(ad) -> str:
    return ad["application_url"] or ad["url"] or ""


def is_middleman(url: str) -> bool:
    h = host(url)
    return bool(h) and not _on(h, EASY_APPLY) and _on(h, middlemen())


def company_link(ad) -> str:
    """The apply link when it already leads to the employer's site (not an easy-apply platform,
    not a middleman), else ""."""
    try:
        url = ad["application_url"] or ""
    except (KeyError, IndexError):
        url = ""
    h = host(url)
    return url if h and not _on(h, EASY_APPLY) and not _on(h, middlemen()) else ""


def needs_lookup(ad) -> bool:
    """After a Keep (never before): look for the employer's own page when the link goes through a
    middleman, or when a LinkedIn or Finn ad has no link to the employer's site."""
    link = apply_link(ad)
    return is_middleman(link) or (_on(host(link), ("linkedin.com", "finn.no")) and not company_link(ad))


def search_url(ad) -> str:
    """A web search for the job on the employer's site (nothing is fetched by the tool)."""
    q = " ".join(x for x in (ad["employer"] or "", "careers", f'"{ad["title"]}"' if ad["title"] else "") if x)
    return "https://www.google.com/search?q=" + quote_plus(q)


def acceptable(url: str) -> bool:
    """A link found by the AI: a real web page, not a middleman, not an easy-apply platform."""
    try:
        p = urlparse(url or "")
    except ValueError:
        return False
    h = host(url)
    return p.scheme in ("http", "https") and bool(h) and "." in h and not _on(h, EASY_APPLY) \
        and not _on(h, middlemen()) and not _on(h, ("google.com", "bing.com", "duckduckgo.com"))


def find_direct(ad) -> dict | None:
    """One AI call with web search. Returns {"url", "page_title", "note"} when the employer's own
    posting was found, {"url": "", "note": ...} when not, None when the lookup could not run."""
    if config.AI_PROVIDER != "claude" or not ad["employer"] or not ad["title"]:
        return None
    from . import triage
    prompt = PROMPT.format(title=ad["title"], employer=ad["employer"], place=ad["municipal"] or "",
                           link=apply_link(ad), middlemen=", ".join(middlemen()))
    r = triage.claude_json(prompt, SCHEMA, web=True, timeout=LOOKUP_TIMEOUT_S, purpose="company site")
    url = (r.get("url") or "").strip()
    if r.get("found") and acceptable(url):
        log.info("Employer's own page found for %s: %s", ad["title"], host(url))
        return dict(url=url, page_title=(r.get("page_title") or "")[:200], note=(r.get("note") or "")[:300])
    log.info("Employer's own page not found for %s: %s", ad["title"], (r.get("note") or "")[:200])
    return dict(url="", page_title="", note=(r.get("note") or "")[:300])
