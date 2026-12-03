"""Cold start: NAV fetched again for one profile's area, the alert-email ads already received,
sorted in batches with the usual sorting, marked as sent, and one summary message."""
import re

import pytest

from conftest import add_ad
from jobalerts import coldstart, dashboard, db, nav, profiles, telegram, triage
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
    add_ad(con, "finn:1", profile=None, title="Sales rep", source="finn")
    add_ad(con, "finn:2", profile=None, title="Barista", source="finn")
    con.execute("UPDATE ads SET municipal='OSLO' WHERE uuid='finn:1'")
    con.execute("UPDATE ads SET municipal='BERGEN' WHERE uuid='finn:2'")
    con.commit()
    return profiles.get("p1")


def test_gather_fetches_nav_again_for_the_profiles_area(con, cold):
    db.set_meta(con, "nav_last_success", "2026-11-30T06:30:00+00:00")  # before the ads' date (1 Dec)
    r = coldstart.gather(con, cold, 14, coldstart.SOURCES)
    # n2 (Drammen) is outside p1's area, n3 was closed later, finn:2 is in Bergen
    assert sorted(r["todo"]) == ["finn:1", "n1", "n4", "seen1"]
    assert sorted(FakeFeed.opened) == ["n1", "n4"]  # seen1 was stored: not opened again
    assert r["estimate"] == dict(ads=4, calls=1, minutes=2)
    # counting hands nothing to the profile: its daily run is unchanged if nobody sorts
    assert not con.execute("SELECT 1 FROM matches WHERE profile_id='p1'").fetchone()
    # a new ad newer than the last daily NAV read goes to the other profiles of its area too
    assert con.execute("SELECT 1 FROM matches WHERE profile_id='p2' AND uuid='n1'").fetchone()
    assert sorted(coldstart.gather(con, cold, 14, ["email", "nav"])["todo"]) == sorted(r["todo"])  # nothing sorted yet


def test_an_old_ad_is_not_pushed_to_the_other_profiles(con, cold):
    db.set_meta(con, "nav_last_success", "2026-12-02T06:30:00+00:00")  # after the ads' date (1 Dec)
    coldstart.gather(con, cold, 14, coldstart.SOURCES)
    assert not con.execute("SELECT 1 FROM matches WHERE profile_id='p2'").fetchone()


def test_already_sorted_ads_are_not_sorted_again(con, cold):
    db.add_match(con, "p1", "seen1")
    con.execute("UPDATE matches SET triaged_at='2026-11-30', score=5, relevant=1, sent_at='2026-11-30' WHERE uuid='seen1'")
    con.commit()
    r = coldstart.gather(con, cold, 14, coldstart.SOURCES)
    assert "seen1" not in r["todo"] and r["already_sorted"] == 1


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
    todo = coldstart.gather(con, cold, 14, coldstart.SOURCES)["todo"]
    results = coldstart.sort(con, cold, todo, 4, extra="Only sales roles")
    assert len(prompts) == 2 and all("Only sales roles" in p for p in prompts)
    assert {(a["title"], a["score"]) for a in results[:2]} == {("Sales lead", 5), ("Sales rep", 5)}  # best first
    assert {a["score"] for a in results} == {5, 4}
    # every ad sorted here is marked sent: the daily run will not send it again
    with profiles.use(cold):
        assert telegram.pending_ads(con) == ([], [])
    coldstart.send_summary(cold, results, len(todo), 14)
    assert len(sent) == 1 and "Cold start: 4 interesting ad(s)" in sent[0] and "among 4 sorted" in sent[0]
    sent.clear()
    coldstart.send_summary(cold, [], 4, 14)
    assert "no interesting ad among the 4 sorted" in sent[0]


def test_the_page_counts_then_sorts_and_is_for_the_admin(client, monkeypatch, two):  # noqa: F811
    launched, running = [], []
    monkeypatch.setattr(dashboard, "_cold_launch", lambda phase: launched.append(phase) or running.append(phase))
    monkeypatch.setattr(dashboard, "_cold_running", lambda: bool(running))
    monkeypatch.setattr(profiles, "issue", lambda p: "")
    bad = client.post("/api/coldstart/count", base_url=BASE, headers=H, json={"days": 9, "min_score": 4, "sources": ["nav"]})
    assert bad.status_code == 400
    assert client.post("/api/coldstart/start", base_url=BASE, headers=H, json={}).status_code == 400  # count first
    r = client.post("/api/coldstart/count", base_url=BASE, headers=H,
                    json={"days": 14, "min_score": 4, "sources": ["nav", "email", "x"], "extra": "no shifts"})
    assert r.status_code == 200 and launched == ["gather"]
    assert client.post("/api/coldstart/count", base_url=BASE, headers=H,
                       json={"days": 14, "min_score": 4, "sources": ["nav"]}).status_code == 400  # one at a time
    running.clear()
    assert coldstart.load()["params"] == dict(days=14, min_score=4, sources=["nav", "email"], extra="no shifts")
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
