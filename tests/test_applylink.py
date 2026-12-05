import pytest

from conftest import add_ad
from jobalerts import applylink, kit, telegram, triage
from test_kit import KIT, decide, sent  # noqa: F401

REAL_CLAUDE_JSON = triage.claude_json  # before the tests replace it


def test_middlemen_and_easy_apply(monkeypatch):
    assert applylink.is_middleman("https://thehub.io/jobs/123")
    assert applylink.is_middleman("https://www.glassdoor.com/job/1")
    assert not applylink.is_middleman("https://www.linkedin.com/jobs/view/1/")
    assert not applylink.is_middleman("https://www.finn.no/job/123")
    assert not applylink.is_middleman("https://acme.teamtailor.com/jobs/1")
    assert not applylink.is_middleman("")
    monkeypatch.setenv("MIDDLEMAN_SITES", "https://www.Example-Board.com/x, other.no\nthird.io")
    assert applylink.middlemen() == ("example-board.com", "other.no", "third.io")
    assert applylink.is_middleman("https://jobs.other.no/1") and not applylink.is_middleman("https://thehub.io/1")


def test_found_links_are_checked():
    assert applylink.acceptable("https://acme.no/careers/account-executive")
    for bad in ("javascript:alert(1)", "https://thehub.io/jobs/1", "https://no.linkedin.com/jobs/1",
                "https://www.google.com/search?q=x", "acme.no/careers", "https://localhost/x"):
        assert not applylink.acceptable(bad), bad


def test_offer_has_a_company_site_search_link(con):
    add_ad(con, "a", relevant=1, score=5, summary="Good")
    ad = con.execute(telegram.MATCH_SELECT + " WHERE m.uuid='a'").fetchone()
    text = telegram.format_offer(ad)
    assert "google.com/search?q=Acme+AS+careers+%22Account+Executive%22" in text
    assert "Find it on the company" in text


def test_web_lookup_never_opens_linkedin_or_finn(monkeypatch, tmp_path):
    seen = {}

    class Done(Exception):
        pass

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        raise Done
    monkeypatch.setattr(triage, "claude_json", REAL_CLAUDE_JSON)
    exe = tmp_path / "claude.exe"
    exe.write_bytes(b"")
    monkeypatch.setattr(triage, "CLAUDE_EXE", exe)
    monkeypatch.setattr(triage.config, "ROOT", tmp_path)
    monkeypatch.setattr(triage.subprocess, "run", fake_run)
    from jobalerts import claude_auth
    monkeypatch.setattr(claude_auth, "cli_env", lambda: {})
    with pytest.raises(Done):
        triage.claude_json("x", applylink.SCHEMA, web=True, timeout=5)
    cmd = seen["cmd"]
    assert cmd[cmd.index("--tools") + 1] == "WebSearch,WebFetch"
    blocked = cmd[cmd.index("--disallowedTools") + 1]
    assert "WebFetch(domain:linkedin.com)" in blocked and "WebFetch(domain:finn.no)" in blocked


def test_kit_uses_the_employers_page_when_found(con, sent, monkeypatch):
    prompts, lookups = [], []
    monkeypatch.setattr(triage, "ai_json", lambda prompt, schema, **k: prompts.append(prompt) or dict(KIT))
    monkeypatch.setattr(applylink, "find_direct", lambda ad: lookups.append(ad["uuid"]) or
                        dict(url="https://acme.no/careers/ae", page_title="Account Executive", note="ok"))
    add_ad(con, "hub", application_url="https://thehub.io/jobs/1")
    add_ad(con, "own", application_url="https://acme.no/apply")
    decide(con, "hub", "keep", 1)
    decide(con, "own", "keep", 2)
    assert kit.send_kits(con) == 2
    assert lookups == ["hub"]  # only the middleman link is looked up
    assert "Application link: https://acme.no/careers/ae" in prompts[0]
    first = sent[0][1]["text"]
    assert "https://acme.no/careers/ae" in first and "Acme AS's own site" in first and "https://thehub.io/jobs/1" in first
    other = sent[2][1]["text"]
    assert "https://acme.no/apply" in other and "google.com/search" in other


def test_failed_lookup_never_blocks_the_kit(con, sent, monkeypatch):
    monkeypatch.setattr(triage, "ai_json", lambda prompt, schema, **k: dict(KIT))

    def down(ad):
        raise RuntimeError("timeout")
    monkeypatch.setattr(applylink, "find_direct", down)
    add_ad(con, "hub", application_url="https://thehub.io/jobs/1")
    decide(con, "hub", "keep", 1)
    assert kit.send_kits(con) == 1
    text = sent[0][1]["text"]
    assert "https://thehub.io/jobs/1" in text and "google.com/search" in text


def test_lookup_result_is_validated(monkeypatch):
    ad = dict(title="Account Executive", employer="Acme AS", municipal="OSLO",
              application_url="https://thehub.io/jobs/1", url="")
    monkeypatch.setattr(triage, "claude_json", lambda *a, **k: dict(found=True, url="https://glassdoor.com/x", page_title="", note="board"))
    assert applylink.find_direct(ad)["url"] == ""
    monkeypatch.setattr(triage, "claude_json", lambda *a, **k: dict(found=True, url="https://acme.no/jobs/ae", page_title="AE", note=""))
    assert applylink.find_direct(ad)["url"] == "https://acme.no/jobs/ae"
