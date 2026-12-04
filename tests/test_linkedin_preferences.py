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
    monkeypatch.setattr(linkedin.mail, "alert_texts", lambda sender, box, since: [ALERT])
    new, stats = linkedin.fetch_new_ads(con)
    assert stats["new"] == 3 and {a["source"] for a in new} == {"linkedin"}
    row = con.execute("SELECT * FROM ads WHERE uuid='linkedin:4012345678'").fetchone()
    assert row["url"] == "https://www.linkedin.com/jobs/view/4012345678/"
    assert row["description"] == linkedin.LIMITED_INFO
    assert linkedin.fetch_new_ads(con)[1]["seen"] == 3  # never added twice


def test_linkedin_off_by_default(con, monkeypatch):
    monkeypatch.setattr(linkedin.mail, "alert_texts", lambda *a: pytest.fail("should not read mail"))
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


def test_linkedin_pages_off_by_default(con):
    assert config.LINKEDIN_FETCH_PAGES is False
    assert linkedin.fetch_pages(con) is None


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
