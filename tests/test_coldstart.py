"""Cold start, one platform at a time: NAV fetched again for one profile's area, or finn.no's
search (cards pre-sorted, promising ads read in full), sorted with the usual sorting, marked as
sent, and one summary message."""
import re

import pytest

from conftest import add_ad
from jobalerts import coldstart, config, dashboard, db, finn, nav, profiles, telegram, triage
from test_dashboard import BASE, H, client, env_file  # noqa: F401
from test_profiles import two  # noqa: F401


def item(uuid, status="ACTIVE", muni="OSLO"):
    return {"id": uuid, "url": f"/api/v1/feedentry/{uuid}", "date_modified": "2026-12-01T10:00:00",
            "_feed_entry": {"uuid": uuid, "status": status, "municipal": muni, "title": uuid}}


DETAILS = {
    "n1": dict(title="Key account manager", employer={"name": "Acme"}, description="<p>B2B sales</p>",
               workLocations=[{"municipal": "OSLO", "county": "OSLO"}]),
    "n2": dict(title="Barista", employer={"name": "Kaffe"}, description="<p>coffee</p>",
               workLocations=[{"municipal": "DRAMMEN", "county": "BUSKERUD"}]),
    "n4": dict(title="Sales lead", employer={"name": "Beta"}, description="<p>sales</p>",
               workLocations=[{"municipal": "", "county": "OSLO"}]),
}


class FakeFeed:
    opened = []

    def items_since(self, since):
        yield from [item("n1"), item("n2", muni="DRAMMEN"), item("n3"), item("n3", status="INACTIVE"),
                    item("n4", muni="?"), item("seen1")]

    def detail(self, url):
        uuid = url.rsplit("/", 1)[1]
        FakeFeed.opened.append(uuid)
        return DETAILS.get(uuid)


@pytest.fixture
def cold(con, two, monkeypatch):  # noqa: F811
    FakeFeed.opened = []
    monkeypatch.setattr(nav, "Feed", FakeFeed)
    add_ad(con, "seen1", profile=None, title="Account executive")  # stored already, in Oslo: no new request for it
    con.execute("UPDATE ads SET municipal='OSLO' WHERE uuid='seen1'")
    con.commit()
    return profiles.get("p1")


def test_gather_fetches_nav_again_for_the_profiles_area(con, cold):
    db.set_meta(con, "nav_last_success", "2026-11-30T06:30:00+00:00")  # before the ads' date (1 Dec)
    r = coldstart.gather(con, cold, 14, "nav")
    # n2 (Drammen) is outside p1's area, n3 was closed later
    assert sorted(r["todo"]) == ["n1", "n4", "seen1"]
    assert sorted(FakeFeed.opened) == ["n1", "n4"]  # seen1 was stored: not opened again
    assert r["estimate"] == dict(ads=3, calls=1, minutes=2, pages=0)
    # counting hands nothing to the profile: its daily run is unchanged if nobody sorts
    assert not con.execute("SELECT 1 FROM matches WHERE profile_id='p1'").fetchone()
    # a new ad newer than the last daily NAV read goes to the other profiles of its area too
    assert con.execute("SELECT 1 FROM matches WHERE profile_id='p2' AND uuid='n1'").fetchone()
    assert sorted(coldstart.gather(con, cold, 14, "nav")["todo"]) == sorted(r["todo"])  # nothing sorted yet


def test_an_old_ad_is_not_pushed_to_the_other_profiles(con, cold):
    db.set_meta(con, "nav_last_success", "2026-12-02T06:30:00+00:00")  # after the ads' date (1 Dec)
    coldstart.gather(con, cold, 14, "nav")
    assert not con.execute("SELECT 1 FROM matches WHERE profile_id='p2'").fetchone()


def test_already_sorted_ads_are_not_sorted_again(con, cold):
    db.add_match(con, "p1", "seen1")
    con.execute("UPDATE matches SET triaged_at='2026-11-30', score=5, relevant=1, sent_at='2026-11-30' WHERE uuid='seen1'")
    con.commit()
    r = coldstart.gather(con, cold, 14, "nav")
    assert "seen1" not in r["todo"] and r["already_sorted"] == 1


def test_the_summary_covers_the_whole_period_not_only_what_was_sorted_now(con, cold):
    db.add_match(con, "p1", "seen1")
    con.execute("UPDATE matches SET triaged_at='2026-11-30', score=5, relevant=1, sent_at='2026-11-30' WHERE uuid='seen1'")
    con.commit()
    r = coldstart.gather(con, cold, 14, "nav")
    assert "seen1" in r["found_ids"]
    results = coldstart.recap(con, cold, r["found_ids"], 3, new=r["todo"])
    assert [(a["uuid"], a["new"]) for a in results] == [("seen1", False)]  # sorted and sent before: listed, not 🆕


def fake_ai(prompts):
    def call(prompt):
        prompts.append(prompt)
        ads = re.findall(r"## Ad id=(\d+)\nTitle: (.*)", prompt)
        return [dict(id=int(i), relevant="ales" in title or "ccount" in title, score=5 if "Sales" in title else 4 if "ccount" in title else 2,
                     summary=f"About {title}.", norwegian_required=False, reason="") for i, title in ads]
    return call


def test_sort_in_batches_marks_sent_and_sends_one_summary(con, cold, monkeypatch):
    prompts, sent = [], []
    monkeypatch.setattr(coldstart, "BATCH", 2)
    monkeypatch.setattr(triage, "call_ai", fake_ai(prompts))
    monkeypatch.setattr(telegram, "api", lambda method, **k: sent.append(k["text"]) or {"message_id": 1})
    todo = coldstart.gather(con, cold, 14, "nav")["todo"]
    results = coldstart.sort(con, cold, todo, 4, extra="Only sales roles")
    assert len(prompts) == 2 and all("Only sales roles" in p for p in prompts)
    assert results[0]["title"] == "Sales lead" and [a["score"] for a in results] == [5, 4, 4]  # best first
    # every ad sorted here is marked sent: the daily run will not send it again
    with profiles.use(cold):
        assert telegram.pending_ads(con) == ([], [])
    coldstart.send_summary(cold, results, len(todo), 14, "nav")
    assert len(sent) == 1 and "Cold start NAV: 3 interesting ad(s)" in sent[0] and "sorted now (3 of 3)" in sent[0] and sent[0].count("🆕") == 4
    sent.clear()
    coldstart.send_summary(cold, [], 3, 14, "finn")
    assert "Cold start Finn: no interesting ad still open from the last 14 days (3 sorted now)" in sent[0]


CARDS = [dict(code="101", title="Sales rep", employer="Acme", location="Oslo - Ullern", teaser="B2B software sales",
              published="2026-12-02T10:00:00.000Z", sponsored=False),
         dict(code="102", title="Account manager", employer="Beta", location="Bergen", teaser="",
              published="2026-12-02T09:00:00.000Z", sponsored=False),
         dict(code="103", title="Barista", employer="Kaffe", location="Oslo", teaser="Coffee",
              published="2026-12-01T09:00:00.000Z", sponsored=False)]


def test_finn_needs_the_permission_setting(con, cold, monkeypatch):
    monkeypatch.setattr(config, "FINN_FETCH_PAGES", False)
    monkeypatch.setattr(finn, "search", lambda *a, **k: pytest.fail("finn.no must not be searched"))
    with pytest.raises(RuntimeError, match="permission"):
        coldstart.gather(con, cold, 14, "finn")


def test_finn_cards_are_pre_sorted_and_only_the_promising_ones_read_in_full(con, cold, monkeypatch):
    monkeypatch.setattr(config, "FINN_FETCH_PAGES", True)
    monkeypatch.setattr(finn, "search", lambda since, progress=None: CARDS)
    r = coldstart.gather(con, cold, 14, "finn")
    assert r["todo"] == ["finn:101", "finn:103"]  # Bergen is outside p1's area
    assert r["teasers"] == {"finn:101": "B2B software sales", "finn:103": "Coffee"}
    assert r["estimate"]["pages"] == 1 and r["estimate"]["calls"] == 2
    row = con.execute("SELECT * FROM ads WHERE uuid='finn:101'").fetchone()
    assert row["description"] == finn.LIMITED_INFO and row["url"] == "https://www.finn.no/101"  # the teaser is never stored
    prompts, read = [], []
    monkeypatch.setattr(triage, "call_ai", fake_ai(prompts))

    def fetch(con_, ads, delay=None, limit=None, progress=None):
        assert delay == config.FINN_SEARCH_DELAY_S
        for ad in ads:
            read.append(ad["uuid"])
            ad["description"] = "Full ad: Sales rep selling B2B software."
            con_.execute("UPDATE ads SET description=? WHERE uuid=?", (ad["description"], ad["uuid"]))
        return {}
    monkeypatch.setattr(finn, "fetch_descriptions", fetch)
    results = coldstart.sort(con, cold, r["todo"], 4, teasers=r["teasers"])
    assert read == ["finn:101"]  # the barista card scored 2: its page is never downloaded
    assert len(prompts) == 2 and "Short text shown in the search: B2B software sales" in prompts[0]
    assert "Full ad: Sales rep" in prompts[1] and "Barista" not in prompts[1]
    assert [(a["uuid"], a["score"]) for a in results] == [("finn:101", 5)]
    assert con.execute("SELECT COUNT(*) FROM matches WHERE profile_id='p1' AND sent_at IS NOT NULL").fetchone()[0] == 2


def test_the_page_counts_then_sorts_and_is_for_the_admin(client, monkeypatch, two):  # noqa: F811
    launched, running = [], []
    monkeypatch.setattr(dashboard, "_cold_launch", lambda phase: launched.append(phase) or running.append(phase))
    monkeypatch.setattr(dashboard, "_cold_running", lambda: bool(running))
    monkeypatch.setattr(profiles, "issue", lambda p: "")
    bad = client.post("/api/coldstart/count", base_url=BASE, headers=H, json={"days": 9, "min_score": 4, "platform": "nav"})
    assert bad.status_code == 400
    monkeypatch.setenv("FINN_FETCH_PAGES", "false")
    r = client.post("/api/coldstart/count", base_url=BASE, headers=H, json={"days": 14, "min_score": 4, "platform": "finn"})
    assert r.status_code == 400 and "permission" in r.get_json()["error"]
    assert client.post("/api/coldstart/count", base_url=BASE, headers=H,
                       json={"days": 14, "min_score": 4, "platform": "linkedin"}).status_code == 400
    assert client.post("/api/coldstart/start", base_url=BASE, headers=H, json={}).status_code == 400  # count first
    r = client.post("/api/coldstart/count", base_url=BASE, headers=H,
                    json={"days": 14, "min_score": 4, "platform": "nav", "extra": "no shifts"})
    assert r.status_code == 200 and launched == ["gather"]
    assert client.post("/api/coldstart/count", base_url=BASE, headers=H,
                       json={"days": 14, "min_score": 4, "platform": "nav"}).status_code == 400  # one at a time
    running.clear()
    assert coldstart.load()["params"] == dict(days=14, min_score=4, platform="nav", extra="no shifts")
    coldstart.update(status="ready", todo=["a", "b"], estimate=dict(ads=2, calls=1, minutes=2), found=2, already_sorted=0)
    r = client.post("/api/coldstart/start", base_url=BASE, headers=H, json={"extra": "sales only"})
    assert r.status_code == 200 and launched == ["gather", "sort"] and coldstart.load()["params"]["extra"] == "sales only"
    assert r.get_json()["status"] == "sorting"
    assert not any(path.startswith("/api/coldstart") for _, path in dashboard.USER_ROUTES)  # admin only


def test_an_ended_process_is_not_shown_as_running(client, monkeypatch):
    monkeypatch.setattr(dashboard, "_cold_running", lambda: False)
    coldstart.save(dict(status="sorting", profile="p1"))
    s = client.get("/api/coldstart", base_url=BASE, headers=H).get_json()
    assert s["status"] == "failed" and "stopped unexpectedly" in s["error"]


def test_a_finn_search_page_is_read_and_stops_at_the_period(monkeypatch):
    def card(code, when, sponsored=False):
        badge = '<w-badge variant="sponsored">Betalt plassering</w-badge>' if sponsored else ""
        return (f'<article class="job-card" id="{code}"><a class="job-card-link h4" href="https://www.finn.no/job/ad/{code}">'
                f'Selger &amp; r\u00e5dgiver</a><div><strong>Acme AS</strong></div><h3 class="h4">Kort tekst</h3>'
                f'<ul><li class="min-w-0"><span class="block truncate">Oslo</span></li>'
                f'<li><time dateTime="{when}">i dag</time></li></ul>{badge}</article>')
    pages = {1: card("1", "2026-12-03T08:00:00.000Z") + card("9", "2026-10-01T08:00:00.000Z", sponsored=True)
             + card("2", "2026-12-02T08:00:00.000Z"),
             2: card("3", "2026-12-01T08:00:00.000Z") + card("4", "2026-11-01T08:00:00.000Z"),
             3: card("5", "2026-10-30T08:00:00.000Z")}
    asked = []

    class Resp:
        def __init__(self, text, status=200):
            self.text, self.encoding, self.status_code = text, None, status

        def raise_for_status(self):
            pass

    class Session:
        headers = {}

        def get(self, url, params=None, timeout=None):
            asked.append((params["location"], params["page"]))
            if params["location"] == "B":
                return Resp("", 404)  # Finn's page limit
            return Resp(pages.get(params["page"], ""))
    monkeypatch.setattr(finn, "_session", Session)
    monkeypatch.setattr(finn.time, "sleep", lambda s: None)
    from datetime import datetime, timezone
    cards = finn.search(datetime(2026, 11, 20, tzinfo=timezone.utc), locations={"OSLO": "A", "X": "B"}, delay=1)
    assert [c["code"] for c in cards] == ["1", "2", "3"]  # the old sponsored card does not stop the walk
    assert asked == [("A", 1), ("A", 2), ("B", 1)]  # stops at the period, then the next county
    assert cards[0]["title"] == "Selger & rådgiver" and cards[0]["employer"] == "Acme AS" and cards[0]["teaser"] == "Kort tekst"


def test_search_and_sort_sorts_right_away_when_short_and_keeps_a_history(con, cold, monkeypatch):
    prompts, sent = [], []
    monkeypatch.setattr(triage, "call_ai", fake_ai(prompts))
    monkeypatch.setattr(telegram, "api", lambda method, **k: sent.append(k["text"]) or {"message_id": 1})
    coldstart.save(dict(status="gathering", profile="p1", auto=True, params=dict(days=14, min_score=4, platform="nav", extra="")))
    assert coldstart.run_phase("gather") == 0
    s = coldstart.load()
    assert s["status"] == "done" and len(sent) == 1  # counted, sorted and sent in one go
    h = coldstart.history()
    assert h[0]["profile"] == "p1" and h[0]["sorted"] == len(s["todo"]) and h[0]["results"] == s["results"]


def test_search_and_sort_asks_first_when_long(con, cold, monkeypatch):
    monkeypatch.setattr(coldstart, "AUTO_MAX_MINUTES", 0)
    monkeypatch.setattr(coldstart, "SECONDS_PER_BATCH", 600)
    coldstart.save(dict(status="gathering", profile="p1", auto=True, params=dict(days=14, min_score=4, platform="nav", extra="")))
    assert coldstart.run_phase("gather") == 0
    assert coldstart.load()["status"] == "ready" and coldstart.history() == []


def test_nothing_new_still_sends_the_summary_of_the_period(client, monkeypatch, two):  # noqa: F811
    launched = []
    monkeypatch.setattr(dashboard, "_cold_launch", lambda phase: launched.append(phase))
    monkeypatch.setattr(dashboard, "_cold_running", lambda: False)
    coldstart.save(dict(status="ready", profile="p1", todo=[], found_ids=["a"], params=dict(days=14, min_score=3, platform="nav")))
    assert client.post("/api/coldstart/start", base_url=BASE, headers=H, json={}).status_code == 200 and launched == ["sort"]
