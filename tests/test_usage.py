"""AI usage: each claude call leaves out the computer's own Claude setup and stores its tokens per profile."""
import json
import subprocess

from jobalerts import profiles, triage, usage

REAL_CLAUDE_JSON = triage.claude_json  # before the tests replace it

OUT = {"is_error": False, "structured_output": {"results": []}, "total_cost_usd": 0.42,
       "usage": {"input_tokens": 10, "cache_creation_input_tokens": 3000, "cache_read_input_tokens": 500,
                 "output_tokens": 800},
       "modelUsage": {"claude-sonnet-5-5": {}}}


def test_a_claude_call_skips_mcp_and_settings_and_records_its_tokens(con, tmp_path, monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, json.dumps(OUT), "")
    exe = tmp_path / "claude.exe"
    exe.write_bytes(b"")
    monkeypatch.setattr(triage, "CLAUDE_EXE", exe)
    monkeypatch.setattr(triage.config, "ROOT", tmp_path)
    monkeypatch.setattr(triage.subprocess, "run", fake_run)
    p = profiles.all_profiles()[0]
    with profiles.use(p):
        REAL_CLAUDE_JSON("prompt", {"type": "object"}, purpose="kit")
    cmd = seen["cmd"]
    assert "--strict-mcp-config" in cmd and cmd[cmd.index("--setting-sources") + 1] == ""
    s = usage.summary(con)
    assert s["by_purpose"] == [dict(profile_id=p.id, purpose="kit", tokens_in=3510, tokens_out=800, cost=0.42,
                                    calls=1, profile=p.name or p.id)]
    assert s["by_day"][0]["tokens_in"] == 3510


def test_counting_never_breaks_a_call(monkeypatch):
    monkeypatch.setattr(usage.db, "connect", lambda: (_ for _ in ()).throw(OSError("disk")))
    usage.record(OUT, "sorting")  # no exception
