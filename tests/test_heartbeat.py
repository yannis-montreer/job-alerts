"""Heartbeat to the outside monitor."""
import threading

import pytest

from jobalerts import config, heartbeat


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    return tmp_path / ".env"


def test_pings_only_a_valid_address(env, monkeypatch):
    calls = []

    class R:
        ok = True
    monkeypatch.setattr(heartbeat.requests, "get", lambda u, **k: calls.append(u) or R())
    assert heartbeat.ping() is False and calls == []  # nothing set
    env.write_text("HEARTBEAT_URL=https://hc-ping.com/abc-123\n", encoding="utf-8")
    assert heartbeat.ping() is True and calls == ["https://hc-ping.com/abc-123"]
    assert not heartbeat.valid("http://hc-ping.com/x") and not heartbeat.valid("hc-ping.com/x")


def test_the_loop_pings_until_stopped(env, monkeypatch):
    env.write_text("HEARTBEAT_URL=https://hc-ping.com/abc\n", encoding="utf-8")
    stop, n = threading.Event(), []

    def fake_ping(u=None):
        n.append(1)
        if len(n) == 3:
            stop.set()
        return True
    monkeypatch.setattr(heartbeat, "ping", fake_ping)
    heartbeat.loop(stop, sleep_s=0)
    assert len(n) == 3


def test_a_network_error_never_logs_the_address(env, monkeypatch, caplog):
    env.write_text("HEARTBEAT_URL=https://hc-ping.com/secret-uuid\n", encoding="utf-8")

    def boom(u, **k):
        raise heartbeat.requests.ConnectionError("https://hc-ping.com/secret-uuid unreachable")
    monkeypatch.setattr(heartbeat.requests, "get", boom)
    assert heartbeat.ping() is False and "secret-uuid" not in caplog.text


def test_dashboard_saves_tests_and_turns_off(tmp_path, monkeypatch):
    from jobalerts import dashboard
    envf = tmp_path / ".env"
    envf.write_text("", encoding="utf-8")
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(dashboard, "ENV_PATH", envf)
    monkeypatch.setattr(dashboard, "PORT", 8765)
    monkeypatch.setattr(dashboard, "TOKEN", "t0k")
    monkeypatch.setattr(heartbeat, "ping", lambda u=None: True)
    c, base, H = dashboard.app.test_client(), "http://127.0.0.1:8765", {"X-Token": "t0k"}
    assert c.post("/api/heartbeat", base_url=base, headers=H, json={"url": "nope"}).status_code == 400
    assert c.post("/api/heartbeat", base_url=base, headers=H, json={"url": "https://hc-ping.com/abc"}).get_json()["set"]
    assert c.get("/api/heartbeat", base_url=base, headers=H).get_json() == {"ok": True, "set": True}
    c.post("/api/heartbeat", base_url=base, headers=H, json={"clear": True})
    assert heartbeat.url() == ""
