from datetime import datetime, timedelta, timezone

import pytest

from jobalerts import db, finn, nav

ALERT = """Nye treff for søket ditt

Business Developer
Acme AS, Oslo
Flere detaljer: https://www.finn.no/123456789?utm_source=agent

Key Account Manager
Fjord Tech, Nes i Ådal
Flere detaljer: https://www.finn.no/job/ad/987654321

Selger
Uten Komma AS
Flere detaljer: https://www.finn.no/555
"""


def test_parse_alert_text():
    ads = finn.parse_alert_text(ALERT)
    assert [a["code"] for a in ads] == ["123456789", "987654321", "555"]
    assert ads[0] == dict(code="123456789", title="Business Developer", employer="Acme AS", location="Oslo")
    assert ads[1]["location"] == "Nes i Ådal"
    assert ads[2]["employer"] == "Uten Komma AS" and ads[2]["location"] == ""


@pytest.mark.parametrize("loc, expected", [
    ("Oslo", True), ("Lørenskog", True), ("Ås", True), ("", True),
    ("Oslo sentrum", True), ("Nes på Romerike", True), ("Akershus", True), ("Bærum, Oslo", True),
    ("Nes i Ådal", False), ("Mo i Rana", False), ("Bergen", False),
    ("Lierstranda", False), ("Osloveien", False), ("Ås i Trøndelag", False),
])
def test_finn_in_target(loc, expected):
    assert finn.in_target(loc) is expected


PAGE = """<html><head>
<script type="application/ld+json">{"@type": "BreadcrumbList"}</script>
<script type="application/ld+json">
{"@context": "https://schema.org", "@graph": [{"@type": "Organization"},
 {"@type": "JobPosting", "title": "Business Developer",
  "description": "<p>We are looking for a <b>Business Developer</b> to grow B2B sales in Oslo.</p><ul><li>English required</li></ul>"}]}
</script></head><body>...</body></html>"""


def test_finn_disabled_by_default():
    assert finn.config.FINN_FETCH_PAGES is False


def test_extract_description_from_json_ld():
    text = finn.extract_description(PAGE)
    assert text.startswith("We are looking for a Business Developer to grow B2B sales in Oslo.")
    assert "- English required" in text
    assert finn.extract_description("<html>no structured data</html>") is None


def test_extract_description_finn_wrapper():
    # Real Finn pages wrap the JobPosting in a "script:ld+json" key.
    page = ('<script type="application/ld+json">{"script:ld+json": {"@context": "https://schema.org", '
            '"@type": "JobPosting", "description": "<p>Selge B2B-løsninger til bedriftskunder i hele Østlandet.</p>"}}</script>')
    assert finn.extract_description(page) == "Selge B2B-løsninger til bedriftskunder i hele Østlandet."


class FakeSession:
    def __init__(self):
        self.headers, self.urls = {}, []

    def get(self, url, timeout):
        self.urls.append(url)
        page = PAGE if url.endswith("/1") else "<html>nothing</html>"
        return type("R", (), {"text": page, "raise_for_status": lambda self: None})()


def test_fetch_descriptions_is_slow_capped_and_identified(con, monkeypatch):
    from conftest import add_ad
    session, sleeps = FakeSession(), []
    monkeypatch.setattr(finn.requests, "Session", lambda: session)
    monkeypatch.setattr(finn.time, "sleep", sleeps.append)
    monkeypatch.setattr(finn.config, "FINN_CONTACT_EMAIL", "me@example.org")
    monkeypatch.setattr(finn.config, "FINN_MAX_PAGES_PER_RUN", 2)
    ads = []
    for code in ("1", "2", "3"):
        ads.append(add_ad(con, f"finn:{code}", url=f"https://www.finn.no/{code}", source="finn",
                          description=finn.LIMITED_INFO))
    stats = finn.fetch_descriptions(con, ads)
    assert stats == dict(fetched=1, failed=1, skipped=1)
    # final address directly (no redirect), one request per ad; cap: third not fetched
    assert session.urls == ["https://www.finn.no/job/ad/1", "https://www.finn.no/job/ad/2"]
    assert sleeps == [finn.config.FINN_DELAY_S] and finn.config.FINN_DELAY_S >= 5
    assert "me@example.org" in session.headers["User-Agent"]
    rows = {r["uuid"]: r["description"] for r in con.execute("SELECT uuid, description FROM ads")}
    assert rows["finn:1"].startswith("We are looking for")
    assert rows["finn:2"] == rows["finn:3"] == finn.LIMITED_INFO  # failures keep the preview


def test_fetch_requires_contact_email(monkeypatch):
    monkeypatch.setattr(finn.config, "FINN_CONTACT_EMAIL", "")
    with pytest.raises(RuntimeError, match="FINN_CONTACT_EMAIL"):
        finn.user_agent()


def test_purge_deletes_finn_content_only(con):
    from conftest import add_ad
    add_ad(con, "finn:9", source="finn", description="Full text")
    add_ad(con, "nav-9", description="NAV text")
    con.execute("UPDATE ads SET summary_fr='summary'")
    con.commit()
    assert finn.purge(con) == 1
    rows = {r["uuid"]: (r["description"], r["summary_fr"]) for r in con.execute("SELECT * FROM ads")}
    assert rows["finn:9"] == (finn.LIMITED_INFO, None)
    assert rows["nav-9"] == ("NAV text", "summary")


def test_html_to_text():
    html = "<p>Hello&nbsp;<b>world</b></p><ul><li>one</li><li>two</li></ul>"
    assert nav.html_to_text(html) == "Hello\xa0world\n- one\n- two"


def test_nav_location_filters():
    munis, counties = {"OSLO", "ASKER"}, {"OSLO", "AKERSHUS"}
    assert nav.is_target_location({"municipal": "OSLO"}, munis)
    assert nav.is_target_location({"municipal": "?"}, munis)  # unknown: decided from the detail
    assert not nav.is_target_location({"municipal": "BERGEN"}, munis)
    assert nav.detail_in_target({"workLocations": [{"municipal": "Bergen", "county": "Akershus"}]}, munis, counties)
    assert not nav.detail_in_target({"workLocations": [{"municipal": "Bergen", "county": "Vestland"}]}, munis, counties)


def test_compute_since_window(con):
    now = datetime.now(timezone.utc)
    since = nav.compute_since(con)
    assert timedelta(hours=23.9) < now - since < timedelta(hours=24.1)
    # missed runs: go back to the last success (minus 1 h), capped at 7 days
    db.set_meta(con, "nav_last_success", (now - timedelta(days=2)).isoformat())
    assert timedelta(hours=48.9) < now - nav.compute_since(con) < timedelta(hours=49.1)
    db.set_meta(con, "nav_last_success", (now - timedelta(days=30)).isoformat())
    assert now - nav.compute_since(con) < timedelta(days=7, minutes=1)


# --- The same job on several sites --------------------------------------------------------------

from conftest import add_ad  # noqa: E402

def test_dup_key_ignores_case_punctuation_and_spaces():
    assert db.dup_key("Account  Executive!", "Acme AS") == db.dup_key("account executive", "ACME, AS")
    assert db.dup_key("Account Executive", "") is None


def test_same_job_from_another_source_is_handed_once(con):
    add_ad(con, "nav-1", title="Selger", employer="Acme AS", source="nav")
    add_ad(con, "finn:1", title="SELGER", employer="Acme as", source="finn")
    got = [r["uuid"] for r in con.execute("SELECT uuid FROM matches WHERE profile_id='p1'")]
    assert got == ["nav-1"]
    assert db.duplicate_of(con, "p1", "finn:1") == "nav-1"


def test_duplicate_is_per_profile_and_cross_source_only(con):
    add_ad(con, "nav-1", title="Selger", employer="Acme AS", source="nav")
    add_ad(con, "nav-2", title="Selger", employer="Acme AS", source="nav")  # two posts on NAV: two jobs
    add_ad(con, "finn:1", profile="p2", title="Selger", employer="Acme AS", source="finn")  # other profile
    rows = {(r["profile_id"], r["uuid"]) for r in con.execute("SELECT profile_id, uuid FROM matches")}
    assert rows == {("p1", "nav-1"), ("p1", "nav-2"), ("p2", "finn:1")}


def test_old_duplicate_is_handed_again(con):
    add_ad(con, "nav-1", title="Selger", employer="Acme AS", source="nav")
    con.execute("UPDATE ads SET first_seen='2020-01-01T00:00:00+00:00' WHERE uuid='nav-1'")
    add_ad(con, "finn:1", title="Selger", employer="Acme AS", source="finn")
    assert db.duplicate_of(con, "p1", "finn:1") is None


def test_existing_match_is_kept_when_seen_again(con):
    add_ad(con, "finn:1", title="Selger", employer="Acme AS", source="finn")
    add_ad(con, "nav-1", title="Selger", employer="Acme AS", source="nav")
    assert db.add_match(con, "p1", "finn:1") is False  # already there: not removed, not doubled
    assert [r["uuid"] for r in con.execute("SELECT uuid FROM matches")] == ["finn:1"]
