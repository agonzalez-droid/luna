"""The Jarvis layer is wired in: every tool registered, write tools gated by voice, brief and weekly
survive empty data folders, scheduler builds, supervisor table has the new services."""
import inspect
import os

import pytest

from luna.skills import brief, weekly
from luna.tools import agent, scheduler, server, voice


NEW_TOOLS = {
    "email_triage", "email_draft", "email_senders", "email_followups",
    "day_plan", "week_ahead", "add_event", "deadlines_add", "syllabus_deadlines",
    "import_statements", "recurring", "renewals", "price_creep", "missing_charges", "bills_summary",
    "log_mileage", "due_upkeep", "warranties_expiring", "mark_done", "upkeep_summary",
    "log_workout", "log_meal", "training_week", "training_summary",
    "deal_screen", "deal_explain", "deal_list", "deal_memo",
    "model_doc_summary", "write_model_doc", "backup_status", "run_backup", "restore_check",
    "code_task", "code_status", "code_diff", "code_apply", "code_discard", "code_list",
}


def test_every_new_tool_is_registered_with_a_docstring():
    assert NEW_TOOLS <= set(server.SKILLS)
    for n in NEW_TOOLS:
        assert (server.SKILLS[n].__doc__ or "").strip(), f"{n} has no docstring (that is the tool description)"
    assert not any(n in server.SKILLS for n in ("buy", "sell", "set_limits", "trade", "send_email"))


def test_chat_exposes_reads_and_hides_batch_jobs():
    names = {t["name"] for t in agent.tool_specs()}
    assert {"email_triage", "day_plan", "renewals", "due_upkeep", "log_workout", "deal_screen", "backup_status"} <= names
    assert not {"run_backup", "write_model_doc", "import_statements"} & names


def test_voice_gate_blocks_every_new_write_tool():
    writes = set(voice.write_tools())
    assert {"add_event", "deadlines_add", "log_mileage", "mark_done", "log_workout", "log_meal", "email_draft", "email_followups",
            "deal_screen", "run_backup", "write_model_doc", "code_task", "code_apply"} <= writes
    for phrase in ("log my workout: bench 3x5 185", "add an event tomorrow at 9", "log mileage 112000 on the pilot",
                   "draft a reply to the professor", "screen this flip deal"):
        ok, _ = voice.voice_allowed(phrase)
        assert not ok, phrase
    for phrase in ("what's on my calendar today", "any renewals this week", "how was training this week",
                   "what's the backup status"):
        ok, _ = voice.voice_allowed(phrase)
        assert ok, phrase


def test_tool_groups_reach_every_new_tool():
    reachable = set(agent.CORE_TOOLS)
    for _, names in agent.TOOL_GROUPS.values():
        reachable |= set(names)
    chat = NEW_TOOLS - set(agent.SCHEDULED_ONLY)
    assert chat <= reachable, chat - reachable
    assert "deal_screen" in agent.select_tools("screen this flip: 180k purchase, 35k rehab, 290k arv")
    assert "renewals" in agent.select_tools("any subscriptions renewing soon?")
    assert "log_workout" in agent.select_tools("bench 3x5 185 today")


def test_brief_and_weekly_survive_empty_data():
    b = brief.daily_brief()
    assert b.startswith("Luna brief") and len(b.splitlines()) <= 25
    w = weekly.weekly_review()
    assert "Trading week" in w


def test_scheduler_has_jarvis_jobs():
    names = {j.name for j in scheduler.build().get_jobs()}
    assert {"email_triage", "email_followups", "syllabus_deadlines", "bills_import", "upkeep_due", "backup", "model_doc", "redteam_chat"} <= names


def test_supervisor_table_has_new_services(monkeypatch):
    from luna import supervisor
    procs = supervisor.build_procs({**os.environ, "LUNA_VOICE": "1", "DISCORD_BOT_TOKEN": "x"})
    assert {"deals", "code", "voice", "discord", "risk", "quant", "collector", "scheduler"} <= set(procs)
    procs = supervisor.build_procs({k: v for k, v in os.environ.items() if k not in ("LUNA_VOICE", "DISCORD_BOT_TOKEN")})
    assert "voice" not in procs and "deals" in procs


def test_health_all_endpoint():
    from fastapi.testclient import TestClient
    from luna.core.logging import Health
    from luna.tools import server
    Health("collector").ok()
    Health("quant").fail("boom")
    c = TestClient(server.build_app() if hasattr(server, "build_app") else server.create_app())
    r = c.get("/health/all").json()
    assert r["ok"] is False and "quant" in r["attention"] and any(s["service"] == "collector" for s in r["services"])
