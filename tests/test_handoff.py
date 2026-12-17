"""Handoff documents: generated from live registries, every tool and job present, nothing invented."""
from luna.skills import handoff
from luna.tools import agent, server, voice


def test_operator_manual_covers_every_tool_and_job():
    md = handoff.build_operator_manual()
    for name in server.SKILLS:
        assert f"`{name}`" in md, name
    for proc in ("tools", "risk", "code", "scheduler", "remote", "voice"):
        assert f"| `{proc}` |" in md
    for job in ("daily_brief", "offline_evals", "redteam_chat", "weekly_handoff", "backup"):
        assert job in md
    assert "Luna cannot trade" in md and "LUNA_REMOTE_TOKEN" in md and "When something is red" in md


def test_operator_manual_writes(tmp_path):
    r = handoff.operator_manual()
    assert r["tools"] == len(server.SKILLS) and handoff.HANDOFF_DIR.joinpath("OPERATOR_MANUAL.md").exists()


def test_handoff_report_from_empty_and_with_activity():
    from luna.core import audit_log
    md, facts = handoff.build_handoff(7)
    assert "# Luna handoff" in md and facts["days"] == 7
    audit_log("luna-agent", 0, "where_are_we", {}, outcome="ok")
    audit_log("luna-agent", 3, "trade_request", {"text": "buy"}, outcome="refused: no trade path")
    r = handoff.handoff_report(7)
    assert r["facts"]["audit_rows"] >= 2 and r["facts"]["refusals"] >= 1
    assert "trade_request" in r["text"] and "`where_are_we`" in r["text"]
    assert handoff.handoff_report(400)["facts"]["days"] == 90


def test_wired():
    assert {"operator_manual", "handoff_report"} <= set(server.SKILLS)
    assert "handoff_report" in agent.select_tools("what did you do this week")
    assert "operator_manual" not in voice.READ_ONLY_TOOLS
    assert voice.voice_allowed("write the operator manual")[0] is False
