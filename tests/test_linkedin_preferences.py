import json

import pytest
from conftest import add_ad

from jobalerts import config, linkedin, preferences, telegram, triage

# Usual plain-text layout of a LinkedIn job alert (synthetic sample).
ALERT = """Your job alert for business developer in Oslo, Norway
3 new jobs match your preferences.

Business Developer
Acme Software AS
Oslo, Oslo, Norway
Actively recruiting
View job: https://www.linkedin.com/comm/jobs/view/4012345678/?trackingId=abc%3D%3D&refId=x

---------------------------------------------------------

Sales Development Representative
Fjord Tech
Bærum, Akershus, Norway (Hybrid)
Easy Apply
View job: https://www.linkedin.com/comm/jobs/view/4087654321/?trackingId=def

---------------------------------------------------------

Account Executive
Nordic SaaS
Norway (Remote)
2 connections work here
View job: https://www.linkedin.com/jobs/view/4011112222/

See all jobs: https://www.linkedin.com/comm/jobs/search/?keywords=business
Unsubscribe: https://www.linkedin.com/comm/psettings/email-unsubscribe
"""


def test_parse_linkedin_alert():
    ads = linkedin.parse_alert_text(ALERT)
    assert [a["id"] for a in ads] == ["4012345678", "4087654321", "4011112222"]
    assert ads[0] == dict(id="4012345678", title="Business Developer", company="Acme Software AS",
                          location="Oslo, Oslo, Norway")
    assert ads[1]["title"] == "Sales Development Representative" and ads[1]["company"] == "Fjord Tech"
    assert ads[2]["company"] == "Nordic SaaS"


@pytest.mark.parametrize("raw, clean, kept", [
    ("Oslo, Oslo, Norway", "Oslo, Oslo", True),
    ("Bærum, Akershus, Norway (Hybrid)", "Bærum, Akershus", True),
    ("Norway (Remote)", "", True),          # country-wide: unknown, kept
    ("Bergen, Vestland, Norway", "Bergen, Vestland", False),
])
def test_linkedin_location(raw, clean, kept):
    assert linkedin.clean_location(raw) == clean
    assert linkedin.in_target(clean) is kept


def test_linkedin_fetch_new_ads(con, monkeypatch):
    monkeypatch.setattr(config, "SOURCE_LINKEDIN", True)
    monkeypatch.setattr(linkedin.mail, "credentials", lambda: ("a@b.c", "pw"))
    monkeypatch.setattr(linkedin.mail, "alert_messages", lambda sender, box, since: [("Your job alert", ALERT)])
    new, stats = linkedin.fetch_new_ads(con)
    assert stats["new"] == 3 and {a["source"] for a in new} == {"linkedin"}
    row = con.execute("SELECT * FROM ads WHERE uuid='linkedin:4012345678'").fetchone()
    assert row["url"] == "https://www.linkedin.com/jobs/view/4012345678/"
    assert row["description"] == linkedin.LIMITED_INFO
    assert linkedin.fetch_new_ads(con)[1]["seen"] == 3  # never added twice


def test_linkedin_off_by_default(con, monkeypatch):
    monkeypatch.setattr(linkedin.mail, "alert_messages", lambda *a: pytest.fail("should not read mail"))
    assert config.SOURCE_LINKEDIN is False
    assert linkedin.fetch_new_ads(con) == ([], {})


def test_linkedin_limited_preview_in_telegram():
    ad = dict(title="t", employer="e", municipal="OSLO", score=4, norwegian_required=0, source="linkedin",
              summary="s", url="https://www.linkedin.com/jobs/view/1/", description=linkedin.LIMITED_INFO)
    assert "LinkedIn: limited preview" in telegram.format_offer(ad)


def test_preferences_clean_and_prompt():
    data = preferences.save({
        "target_roles": [{"name": " Barista ", "level": "also"}, {"name": "barista", "level": "main"},
                         {"name": "Business Developer", "level": "weird"}, {"name": ""}],
        "exclude": ["Call center", "call center", "  "],
    })
    assert data["target_roles"] == [{"name": "Barista", "level": "also"}, {"name": "Business Developer", "level": "main"}]
    assert data["exclude"] == ["Call center"]
    assert json.loads(preferences.PATH.read_text(encoding="utf-8")) == data
    section = preferences.prompt_section()
    assert "Main target roles" in section and "Business Developer" in section
    assert "Also acceptable roles" in section and "Barista" in section and "score 3 at most" in section
    assert "Always reject (relevant = false): Call center" in section


def test_no_preferences_no_prompt_section():
    assert preferences.load() == preferences.empty()
    assert preferences.prompt_section() == ""


def test_preferences_reach_the_sorting_prompt(con, tmp_path, monkeypatch):
    profile = tmp_path / "profile.md"
    profile.write_text("Profile text", encoding="utf-8")
    monkeypatch.setattr(config, "PROFILE_PATH", profile)
    preferences.save({"target_roles": [{"name": "Barista", "level": "also"}], "exclude": []})
    add_ad(con, "x")
    prompt = triage.build_prompt(con, con.execute("SELECT * FROM ads").fetchall())
    assert prompt.index("# PROFILE") < prompt.index("# PREFERENCES") < prompt.index("# PAST DECISIONS")
    assert "Barista" in prompt


# ---------- LinkedIn ad pages (only with LinkedIn's written permission) ----------

LI_PAGE = ('<html><script type="application/ld+json">{"@context": "http://schema.org", "@type": "JobPosting", '
           '"title": "Kokk", "description": "&lt;p&gt;Vi søker en kokk til kantinen vår i Oslo, 100 % fast stilling.&lt;/p&gt;"}'
           '</script></html>')


class LiSession:
    def __init__(self, answers):
        self.headers, self.calls, self.answers = {}, [], answers

    def get(self, url, timeout, allow_redirects):
        self.calls.append((url, allow_redirects))
        status, page = self.answers.get(url.rstrip("/").rsplit("/", 1)[-1], (200, "<html>authwall</html>"))
        return type("R", (), {"status_code": status, "text": page})()


@pytest.fixture
def li_on(monkeypatch):
    monkeypatch.setattr(config, "LINKEDIN_FETCH_PAGES", True)
    monkeypatch.setattr(config, "LINKEDIN_CONTACT_EMAIL", "me@example.org")
    sleeps = []
    monkeypatch.setattr(linkedin.time, "sleep", sleeps.append)
    return sleeps


def _li_ads(con, ids, **kw):
    for i in ids:
        add_ad(con, f"linkedin:{i}", source="linkedin", url=f"https://www.linkedin.com/jobs/view/{i}/",
               description=linkedin.LIMITED_INFO, **kw)


def test_linkedin_pages_off_by_default(con, monkeypatch):
    monkeypatch.delenv("LINKEDIN_FETCH_PAGES", raising=False)
    monkeypatch.delenv("LINKEDIN_APIFY", raising=False)
    assert config._env_bool("LINKEDIN_FETCH_PAGES", False) is False
    assert config._env_bool("LINKEDIN_APIFY", False) is False
    monkeypatch.setattr(config, "LINKEDIN_FETCH_PAGES", False)
    monkeypatch.setattr(config, "LINKEDIN_APIFY", False)
    assert linkedin.fetch_pages(con) is None and linkedin.apify_batch(con) is None


# ---------- LinkedIn searches through Apify ----------

SEARCH = "https://www.linkedin.com/jobs/search/?keywords=%22brand%20manager%22&geoId=90010130&f_TPR=r604800&start=25"


def test_search_url_check_and_last_day():
    assert linkedin.valid_search_url(SEARCH)
    assert not linkedin.valid_search_url("https://www.linkedin.com/in/someone/")
    assert not linkedin.valid_search_url("https://evil.example/jobs/search/?x")
    url = linkedin.last_day(SEARCH)
    assert "f_TPR=r86400" in url and "r604800" not in url and "start=" not in url and "geoId=90010130" in url


@pytest.fixture
def apify(monkeypatch, con):
    from jobalerts import profiles
    monkeypatch.setattr(config, "LINKEDIN_APIFY", True)
    monkeypatch.setattr(config, "APIFY_TOKEN", "apify_api_test")
    monkeypatch.setattr(config, "LINKEDIN_APIFY_MAX_PER_MONTH", 100_000)
    calls = []

    def post(url, timeout, headers, json):
        calls.append(dict(url=url, headers=headers, body=json))
        n = json["limitPerSource"]
        items = [dict(id=str(5000 + i), link=f"https://www.linkedin.com/jobs/view/{5000 + i}/", title=f"Brand Manager {i}",
                      companyName="Nordic Goods", location="Oslo, Oslo, Norway", descriptionText=f"Full text of ad {i}. " * 5,
                      jobPosterName="Some Person",
                      applyUrl=("https://careers.nordicgoods.example/jobs/1" if i == 1 else
                                f"https://www.linkedin.com/jobs/view/{5000 + i}/apply")) for i in range(n + 3)]  # the actor returns more than asked
        items.append(dict(id="7777", title="Far away", companyName="X", location="Bergen, Vestland, Norway", descriptionText="t"))
        return type("R", (), {"status_code": 201, "text": "", "json": lambda self: items})()
    monkeypatch.setattr(linkedin.requests, "post", post)
    people = [profiles.Profile(id="p1", municipalities=["OSLO"], linkedin_search=SEARCH),
              profiles.Profile(id="p2", municipalities=["OSLO"], linkedin_search=SEARCH.replace("brand", "sales")),
              profiles.Profile(id="p3", municipalities=["OSLO"])]  # no search: not read
    return calls, people


def test_apify_batch_once_a_day_capped_and_token_in_header(con, apify):
    calls, people = apify
    # an ad already known from an alert email gets its full text
    add_ad(con, "linkedin:5000", source="linkedin", description=linkedin.LIMITED_INFO, profile="p1")
    stats = linkedin.apify_batch(con, today="2026-12-04", profile_list=people)
    assert len(calls) == 2  # p3 has no search
    assert [c["body"]["limitPerSource"] for c in calls] == [50, 50]  # 100 a day, shared
    assert all("token" not in c["url"] and c["headers"]["Authorization"] == "Bearer apify_api_test" for c in calls)
    assert all("f_TPR=r86400" in c["body"]["urls"][0] and c["body"]["autoConvertToAiSearch"] is False for c in calls)
    assert stats["ads_today"] == 100  # extra items ignored
    desc = con.execute("SELECT description FROM ads WHERE uuid='linkedin:5000'").fetchone()[0]
    assert desc.startswith("Full text of ad 0")
    links = dict(con.execute("SELECT uuid, application_url FROM ads WHERE uuid IN ('linkedin:5000', 'linkedin:5001')").fetchall())
    assert links == {"linkedin:5000": None, "linkedin:5001": "https://careers.nordicgoods.example/jobs/1"}  # only off-LinkedIn links
    assert con.execute("SELECT count(*) FROM ads WHERE uuid='linkedin:7777'").fetchone()[0] == 0  # out of area
    cols = [r[1] for r in con.execute("PRAGMA table_info(ads)")]
    assert not any("Some Person" in str(v) for r in con.execute("SELECT * FROM ads") for v in r)  # no poster names
    assert linkedin.apify_batch(con, today="2026-12-04", profile_list=people) == dict(batch="already done today")
    assert len(calls) == 2 and cols


def test_apify_batch_respects_a_small_test_limit(con, apify):
    calls, people = apify
    stats = linkedin.apify_batch(con, today="2026-12-05", profile_list=people[:1], limit=5)
    assert calls[0]["body"]["limitPerSource"] == 5 and stats["ads_today"] == 5


def test_apify_monthly_budget_spread_over_the_days_left(con, apify, monkeypatch):
    calls, people = apify
    monkeypatch.setattr(config, "LINKEDIN_APIFY_MAX_PER_MONTH", 2000)
    assert linkedin.apify_day_cap(con, "2026-12-01") == 64  # 2000 // 31
    linkedin.apify_batch(con, today="2026-12-01", profile_list=people[:1])
    assert calls[0]["body"]["limitPerSource"] == 64
    assert linkedin.apify_month_used(con, "2026-12") == 64
    linkedin.db.set_meta(con, "linkedin_apify_month", "2026-12 1990")
    assert linkedin.apify_day_cap(con, "2026-12-30") == 5  # 10 left for 2 days
    linkedin.db.set_meta(con, "linkedin_apify_month", "2026-12 2000")
    assert linkedin.apify_batch(con, today="2026-12-31", profile_list=people[:1])["runs"] == 0  # budget spent
    assert linkedin.apify_day_cap(con, "2027-01-01") == 64  # a new month starts again


def test_linkedin_pages_read_once_a_day_slowly_and_identified(con, monkeypatch, li_on):
    _li_ads(con, ["1", "2"])
    add_ad(con, "linkedin:3", source="linkedin", description=linkedin.LIMITED_INFO, triaged_at="2026-12-01")  # sorted already
    session = LiSession({"1": (200, LI_PAGE)})
    monkeypatch.setattr(linkedin.requests, "Session", lambda: session)
    stats = linkedin.fetch_pages(con, today="2026-12-04")
    assert stats["fetched"] == 1 and stats["failed"] == 1 and stats["pages_today"] == 2
    # only the ad pages of the alert emails, not sorted yet; no redirects followed
    assert sorted(u for u, _ in session.calls) == ["https://www.linkedin.com/jobs/view/1/", "https://www.linkedin.com/jobs/view/2/"]
    assert all(r is False for _, r in session.calls)
    assert li_on == [config.LINKEDIN_DELAY_S] and config.LINKEDIN_DELAY_S >= 5
    assert "me@example.org" in session.headers["User-Agent"]
    rows = {r["uuid"]: r["description"] for r in con.execute("SELECT uuid, description FROM ads")}
    assert rows["linkedin:1"].startswith("Vi søker en kokk")
    assert rows["linkedin:2"] == linkedin.LIMITED_INFO
    # one batch a day: a second run the same day reads nothing
    assert linkedin.fetch_pages(con, today="2026-12-04") == dict(batch="already done today")
    assert len(session.calls) == 2


def test_linkedin_pages_hard_cap_and_minimum_delay(con, monkeypatch, li_on):
    monkeypatch.setattr(config, "LINKEDIN_MAX_PAGES_PER_DAY", 500)  # never above 100
    _li_ads(con, [str(i) for i in range(1, 106)])
    session = LiSession({})
    monkeypatch.setattr(linkedin.requests, "Session", lambda: session)
    stats = linkedin.fetch_pages(con, delay=1, today="2026-12-04")
    assert len(session.calls) == 100 and stats["skipped"] == 5 and stats["pages_today"] == 100
    assert set(li_on) == {5}  # a shorter delay is raised to 5 s


def test_linkedin_refusal_stops_the_batch(con, monkeypatch, li_on):
    _li_ads(con, ["1", "2", "3"])
    session = LiSession({"3": (999, ""), "2": (999, ""), "1": (999, "")})
    monkeypatch.setattr(linkedin.requests, "Session", lambda: session)
    stats = linkedin.fetch_pages(con, today="2026-12-04")
    assert len(session.calls) == 1 and stats["blocked"] == 999 and stats["skipped"] == 2


def test_linkedin_pages_need_a_contact_email(con, monkeypatch, li_on):
    monkeypatch.setattr(config, "LINKEDIN_CONTACT_EMAIL", "")
    monkeypatch.setattr(config, "FINN_CONTACT_EMAIL", "")
    _li_ads(con, ["1"])
    with pytest.raises(RuntimeError, match="LINKEDIN_CONTACT_EMAIL"):
        linkedin.fetch_pages(con, today="2026-12-04")


def test_linkedin_purge(con):
    add_ad(con, "linkedin:9", source="linkedin", description="Full text")
    add_ad(con, "nav-9", description="NAV text")
    assert linkedin.purge(con) == 1
    rows = {r["uuid"]: r["description"] for r in con.execute("SELECT uuid, description FROM ads")}
    assert rows == {"linkedin:9": linkedin.LIMITED_INFO, "nav-9": "NAV text"}


def test_linkedin_ads_get_the_company_site_or_a_lookup():
    from jobalerts import applylink
    ad = dict(url="https://www.linkedin.com/jobs/view/1/", application_url=None, employer="Pexip", title="AM")
    assert applylink.company_link(ad) == "" and applylink.needs_lookup(ad)
    assert "google.com" in telegram.format_offer(dict(ad, municipal="OSLO", score=4, norwegian_required=0,
                                                       source="linkedin", summary="s", description="Full text"))
    ad["application_url"] = "https://careers.pexip.example/jobs/am"
    assert applylink.company_link(ad) == ad["application_url"] and not applylink.needs_lookup(ad)
    text = telegram.format_offer(dict(ad, municipal="OSLO", score=4, norwegian_required=0, source="linkedin",
                                      summary="s", description="Full text"))
    assert "careers.pexip.example" in text and "google.com" not in text
    finn_ad = dict(url="https://www.finn.no/job/1", application_url=None, employer="X", title="Y")
    assert applylink.needs_lookup(finn_ad)  # Finn: looked up after a Keep too
    text = telegram.format_offer(dict(finn_ad, municipal="OSLO", score=4, norwegian_required=0, source="finn",
                                      summary="s", description="Full text"))
    assert "google.com" not in text and "finn.no/job/1" in text  # no search link on a Finn alert
    nav_ad = dict(url="https://arbeidsplassen.nav.no/stillinger/stilling/1", application_url=None, employer="X", title="Y")
    assert not applylink.needs_lookup(nav_ad)


def test_linkedin_emails_are_split_by_their_subject(con, monkeypatch):
    """Two profiles read the same inbox; each takes only its own LinkedIn alert, by subject."""
    from jobalerts import profiles
    monkeypatch.setattr(config, "SOURCE_LINKEDIN", True)
    monkeypatch.setattr(linkedin.mail, "credentials", lambda: ("a@b.c", "pw"))
    data = profiles.load()
    data["profiles"][0].linkedin_subject = "business  developer"  # case and spaces do not matter
    data["profiles"].append(profiles.Profile(id="p2", name="Anna", linkedin_subject='"brand Manager"'))
    profiles.save(data)
    monkeypatch.setattr(linkedin.mail, "alert_messages", lambda sender, box, since: [
        ('Your job alert for "business Developer" OR SDR\n in Greater Oslo Region', ALERT),
        ('Your job alert for "head of data"', ALERT)])
    _, stats = linkedin.fetch_new_ads(con)
    owners = {r["profile_id"] for r in con.execute("SELECT * FROM matches")}
    assert owners == {"p1"} and (stats["emails"], stats["other_alerts"]) == (1, 1)
    assert profiles.get("p2").wants_linkedin_email('alert for "brand Manager" OR "head Of Brand"')
    assert profiles.Profile(id="p9").wants_linkedin_email("anything")  # no filter: every alert
