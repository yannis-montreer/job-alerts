import pytest
from conftest import add_ad

from jobalerts import config, db, finn, telegram, texts, triage


def test_texts_have_same_keys():
    assert set(texts.TEXTS["en"]) == set(texts.TEXTS["fr"])


def test_keyboard_marks_choice():
    kb = telegram.keyboard("abc", "reject")["inline_keyboard"][0]
    assert [b["text"] for b in kb] == ["Keep", "✔ Reject"]
    assert [b["callback_data"] for b in kb] == ["k:p1:abc", "r:p1:abc"]


def test_format_offer_escapes_html():
    ad = dict(title="Sales <Lead> & co", employer="A&B", municipal="OSLO", score=4,
              norwegian_required=1, source="finn", summary="Line 1\nLine 2",
              url='https://example.org/?a=1&b="x"', description=finn.LIMITED_INFO)
    text = telegram.format_offer(ad)
    assert "<b>Sales &lt;Lead&gt; &amp; co</b>" in text
    assert "A&amp;B · Oslo · 4/5" in text
    assert "Norwegian required" in text and "Finn: limited preview" in text
    assert 'href="https://example.org/?a=1&amp;b=&quot;x&quot;"' in text
    ad["description"] = "Full ad text fetched with permission."
    assert "limited preview" not in telegram.format_offer(ad)


def _sorted_ad(con, uuid, score, norwegian=0):
    add_ad(con, uuid, title=f"Job {uuid}", triaged_at="x", relevant=1, score=score,
           norwegian_required=norwegian, summary="s")


def test_send_offers_messages_digest_and_norwegian(con, monkeypatch):
    for uuid, score, no in (("a", 5, 0), ("b", 4, 0), ("c", 3, 0), ("d", 3, 1), ("e", 2, 0), ("f", 4, 1)):
        _sorted_ad(con, uuid, score, no)
    sent = []

    def fake_api(method, **params):
        sent.append(params)
        return {"message_id": len(sent)}

    monkeypatch.setattr(telegram, "api", fake_api)
    monkeypatch.setattr(config, "NORWEGIAN_REQUIRED", "reject")
    assert telegram.send_offers(con) == 3  # a, b as messages + c in the digest
    assert [("reply_markup" in p) for p in sent] == [True, True, False]
    digest = sent[2]["text"]
    assert "Also possible today (1)" in digest and "Job c" in digest
    assert "Job d" not in digest and "Job f" not in "".join(p["text"] for p in sent)
    unsent = {r["uuid"] for r in con.execute("SELECT uuid FROM matches WHERE sent_at IS NULL")}
    assert unsent == {"d", "e", "f"}  # Norwegian-required and score 2 are never sent
    # nothing is sent twice
    sent.clear()
    assert telegram.send_offers(con) == 0 and not sent


def test_send_offers_flag_mode_keeps_norwegian(con, monkeypatch):
    _sorted_ad(con, "n", 4, 1)
    sent = []
    monkeypatch.setattr(telegram, "api", lambda method, **p: sent.append(p) or {"message_id": 1})
    assert telegram.send_offers(con) == 1
    assert "Norwegian required" in sent[0]["text"]


def test_send_offers_copies_to_the_copy_bot_without_buttons(con, monkeypatch):
    from jobalerts import profiles
    for uuid, score in (("a", 5), ("c", 3)):
        _sorted_ad(con, uuid, score)
    main = profiles.Bot(id="b3", name="Main", chat_id="3")
    admin = profiles.Bot(id="b1", name="Admin", chat_id="1")
    p = profiles.Profile(id="p1", name="Sales", bot="b3", copy_bot="b1")
    monkeypatch.setattr(profiles, "current", lambda: p)
    monkeypatch.setattr(profiles, "bot_of", lambda _p: main)
    monkeypatch.setattr(profiles, "get_bot", lambda bid: {"b1": admin, "b3": main}.get(bid))
    sent = []

    def fake_api(method, bot=None, **params):
        if bot.id == "b1" and len(sent) == 1:
            sent.append((bot.id, params))
            raise RuntimeError("copy bot down")  # a failed copy never stops the real sends
        sent.append((bot.id, params))
        return {"message_id": len(sent)}

    monkeypatch.setattr(telegram, "api", fake_api)
    assert telegram.send_offers(con) == 2
    assert [b for b, _ in sent] == ["b3", "b1", "b3", "b1"]
    copies = [prm for b, prm in sent if b == "b1"]
    assert all("reply_markup" not in c and c["text"].startswith("📋 Copy of Sales") for c in copies)
    assert "Job c" in copies[1]["text"]
    assert con.execute("SELECT count(*) FROM messages WHERE bot_id='b1'").fetchone()[0] == 0  # copies are not tracked


def test_collect_updates_stores_clicks_and_replies(con, monkeypatch):
    add_ad(con, "u1")
    con.execute("INSERT INTO messages(bot_id, message_id, profile_id, uuid, sent_at) VALUES('b1', 7, 'p1', 'u1', 'x')")
    con.commit()
    owner = {"id": 42}
    batches = [[
        {"update_id": 100, "callback_query": {"from": owner, "data": "r:u1",
                                              "message": {"message_id": 7, "chat": owner}}},
        {"update_id": 101, "message": {"from": owner, "chat": owner, "text": "Too junior",
                                       "reply_to_message": {"message_id": 7}}},
        {"update_id": 102, "callback_query": {"from": {"id": 666}, "data": "k:u1",  # stranger
                                              "message": {"message_id": 7, "chat": {"id": 666}}}},
    ], []]
    edits = []

    def fake_api(method, **params):
        if method == "getUpdates":
            return batches.pop(0)
        if method == "editMessageReplyMarkup":
            edits.append((method, params["message_id"], params["reply_markup"]))
        return {}

    monkeypatch.setattr(telegram, "api", fake_api)
    stats = telegram.collect_updates(con)
    assert stats == dict(updates=3, decisions=1, notes=1, ignored=1)
    row = con.execute("SELECT decision, reason FROM decisions WHERE uuid='u1'").fetchone()
    assert (row["decision"], row["reason"]) == ("reject", "Too junior")
    assert db.get_meta(con, "tg_offset:b1") == "103"
    assert edits and edits[0][2]["inline_keyboard"][0][1]["text"] == "✔ Reject"


def test_build_prompt_and_examples(con, tmp_path, monkeypatch):
    profile = tmp_path / "profile.md"
    profile.write_text("# Profile\nB2B sales, Oslo.", encoding="utf-8")
    monkeypatch.setattr(config, "PROFILE_PATH", profile)
    add_ad(con, "old", title="Telemarketer")
    con.execute("INSERT INTO decisions(uuid, decision, reason, decided_at) VALUES('old','reject','call center','x')")
    add_ad(con, "new", description="Great B2B role " + "x" * 5000)
    con.commit()
    ads = con.execute("SELECT * FROM ads WHERE uuid='new'").fetchall()
    prompt = triage.build_prompt(con, ads)
    assert "You help Alex sort job ads" in prompt
    assert "exactly 2 lines in English" in prompt
    assert "B2B sales, Oslo." in prompt
    assert "- Telemarketer (Acme AS) | reason: call center" in prompt
    assert "## Ad id=1" in prompt
    assert "x" * triage.MAX_DESC_CHARS not in prompt  # description truncated to MAX_DESC_CHARS
    assert triage.SHORTENED in prompt  # and the AI is told so


def test_triage_stores_results_and_retries_missing(con, tmp_path, monkeypatch):
    profile = tmp_path / "profile.md"
    profile.write_text("profile", encoding="utf-8")
    monkeypatch.setattr(config, "PROFILE_PATH", profile)
    add_ad(con, "a")
    add_ad(con, "b")
    monkeypatch.setattr(triage, "call_ai", lambda prompt: [
        dict(id=1, relevant=True, score=9, summary="Good.\nVery.", norwegian_required=False, reason="fit"),
    ])
    assert triage.triage(con) == 1
    a = con.execute("SELECT * FROM matches WHERE uuid='a'").fetchone()
    assert (a["relevant"], a["score"], a["summary"]) == (1, 5, "Good.\nVery.")  # score clamped to 5
    b = con.execute("SELECT triaged_at FROM matches WHERE uuid='b'").fetchone()
    assert b["triaged_at"] is None  # no result: retried at the next run


# ---------- Gemini ----------

class FakeResponse:
    def __init__(self, status, data):
        self.status_code, self._data = status, data
        self.ok = 200 <= status < 300
        self.text = str(data)

    def json(self):
        return self._data


RESULTS = {"results": [dict(id=1, relevant=True, score=4, summary="a\nb", norwegian_required=False, reason="ok")]}


def _gemini_answer(text):
    return {"candidates": [{"content": {"parts": [{"text": text}]}}]}


def test_call_ai_dispatches_on_provider(monkeypatch):
    monkeypatch.setattr(triage, "call_claude", lambda p, *a: "claude")
    monkeypatch.setattr(triage, "call_gemini", lambda p: "gemini")
    monkeypatch.setattr(config, "AI_PROVIDER", "gemini")
    assert triage.call_ai("x") == "gemini"
    monkeypatch.setattr(config, "AI_PROVIDER", "claude")
    assert triage.call_ai("x") == "claude"


def test_call_gemini_sends_key_in_header_and_schema(monkeypatch):
    monkeypatch.setattr(config, "GEMINI_API_KEY", "k-123")
    monkeypatch.setattr(config, "GEMINI_MODEL", "gemini-flash-latest")
    calls = []

    def fake_post(url, headers, json, timeout):
        calls.append((url, headers, json))
        return FakeResponse(200, _gemini_answer('```json\n' + __import__("json").dumps(RESULTS) + '\n```'))

    monkeypatch.setattr(triage.requests, "post", fake_post)
    assert triage.call_gemini("prompt") == RESULTS["results"]
    url, headers, body = calls[0]
    assert url.endswith("/models/gemini-flash-latest:generateContent") and "k-123" not in url
    assert headers["x-goog-api-key"] == "k-123"
    assert body["generationConfig"]["responseFormat"]["text"]["schema"] == triage.SCHEMA
    assert body["contents"][0]["parts"][0]["text"] == "prompt"


def test_call_gemini_falls_back_to_older_fields(monkeypatch):
    monkeypatch.setattr(config, "GEMINI_API_KEY", "k")
    bodies = []

    def fake_post(url, headers, json, timeout):
        bodies.append(json["generationConfig"])
        if "responseFormat" in json["generationConfig"]:
            return FakeResponse(400, {"error": {"message": 'Unknown name "responseFormat"'}})
        return FakeResponse(200, _gemini_answer(__import__("json").dumps(RESULTS)))

    monkeypatch.setattr(triage.requests, "post", fake_post)
    assert triage.call_gemini("p") == RESULTS["results"]
    assert bodies[1] == {"responseMimeType": "application/json", "responseJsonSchema": triage.SCHEMA}


def test_call_gemini_errors_are_clear(monkeypatch):
    monkeypatch.setattr(config, "GEMINI_API_KEY", "k")
    monkeypatch.setattr(triage.requests, "post", lambda *a, **kw: FakeResponse(
        400, {"error": {"message": "API key not valid. Please pass a valid API key."}}))
    with pytest.raises(RuntimeError, match="refused the API key"):
        triage.call_gemini("p")
    monkeypatch.setattr(triage.requests, "post", lambda *a, **kw: FakeResponse(
        200, {"promptFeedback": {"blockReason": "SAFETY"}}))
    with pytest.raises(RuntimeError, match="no answer .SAFETY"):
        triage.call_gemini("p")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY missing"):
        triage.call_gemini("p")


def test_check_gemini(monkeypatch):
    monkeypatch.setattr(config, "GEMINI_API_KEY", "k")
    monkeypatch.setattr(triage.requests, "get", lambda url, headers, timeout: FakeResponse(
        200, {"name": "models/gemini-flash-latest", "displayName": "Gemini Flash Latest"}))
    assert triage.check_gemini()["name"] == "Gemini Flash Latest"


def _owner_message(update_id, owner={"id": 42}):
    return {"update_id": update_id, "message": {"from": owner, "chat": owner, "text": "/start"}}


def test_new_bot_token_starts_from_its_first_update(con, monkeypatch):
    """A bot given a new token (a new Telegram bot) has lower update numbers: no endless loop."""
    bot = telegram.profiles.get_bot("b1")
    monkeypatch.setattr(telegram, "_bot", lambda b=None: bot)
    db.set_meta(con, "tg_bot:b1", "111")
    db.set_meta(con, "tg_offset:b1", "649055234")
    monkeypatch.setenv(bot.token_env, "222:new-token")
    calls = []

    def fake_api(method, **params):
        if method == "getUpdates":
            calls.append(params.get("offset"))
            # Like Telegram: nothing at or after the offset is confirmed, so the update comes back.
            return [_owner_message(5)] if (params.get("offset") or 0) <= 5 else []
        return {}

    monkeypatch.setattr(telegram, "api", fake_api)
    stats = telegram.collect_updates(con, bot=bot)
    assert stats["updates"] == 1 and calls == [None, 6]
    assert db.get_meta(con, "tg_offset:b1") == "6" and db.get_meta(con, "tg_bot:b1") == "222"


def test_update_below_the_offset_does_not_loop(con, monkeypatch):
    bot = telegram.profiles.get_bot("b1")
    monkeypatch.setattr(telegram, "_bot", lambda b=None: bot)
    db.set_meta(con, "tg_bot:b1", (bot.token or "").split(":")[0])
    db.set_meta(con, "tg_offset:b1", "1000")
    calls = []

    def fake_api(method, **params):
        if method == "getUpdates":
            calls.append(params.get("offset"))
            return [_owner_message(5)] if params.get("offset") in (None, 1000) or params["offset"] <= 5 else []
        return {}

    monkeypatch.setattr(telegram, "api", fake_api)
    telegram.collect_updates(con, bot=bot)
    assert calls == [1000, 6]
