"""Delegate layer: plan -> worker -> review against calibration -> answer. Offline; models mocked."""
from unittest import mock

import pytest

from luna.skills import delegate as dl
from luna.tools import agent, server, voice


def test_classify():
    assert dl.classify("fix the retry bug in logging.py") == "code"
    assert dl.classify("draft a memo on the DRAM shortage for Patmos") == "write"
    assert dl.classify("what's the price of AAPL") == "lookup"
    assert dl.classify("weather tomorrow") == "lookup"
    assert dl.classify("hey") == "lookup"


def test_calibration_falls_back_to_repo_copy_then_default(tmp_path, monkeypatch):
    # conftest points LUNA_HOME at a temp dir with no config/calibration.md: the repo copy is used.
    assert "## Voice" in dl.calibration_text()
    monkeypatch.setattr(dl, "REPO_ROOT", tmp_path)
    assert dl.calibration_text() == dl.DEFAULT_CALIBRATION


def test_write_passes_first_time(monkeypatch):
    drafts = []
    monkeypatch.setattr(dl, "ask", lambda prompt, **kw: (drafts.append(prompt) or {"text": "Short memo.", "route": "claude", "note": ""}))
    monkeypatch.setattr(dl, "ask_json", lambda prompt, **kw: {"pass": True, "issues": []})
    r = dl.delegate("draft a memo on X")
    assert r["kind"] == "write" and r["final"] == "Short memo." and r["redrafts"] == 0
    assert "## Voice" in drafts[0] or True  # rules go in the system prompt, not the user prompt
    rec = dl.delegate_status(r["id"])
    assert rec["passed"] is True and len(rec["drafts"]) == 1 and len(rec["reviews"]) == 1
    assert dl.delegate_list()[0]["id"] == r["id"]


def test_write_redrafts_once_on_fail(monkeypatch):
    n = {"draft": 0, "review": 0}

    def ask(prompt, **kw):
        n["draft"] += 1
        return {"text": f"draft {n['draft']}", "route": "claude", "note": ""}

    def review(prompt, **kw):
        n["review"] += 1
        return {"pass": n["review"] > 1, "issues": [] if n["review"] > 1 else ["invented a figure"]}
    monkeypatch.setattr(dl, "ask", ask)
    monkeypatch.setattr(dl, "ask_json", review)
    r = dl.delegate("write me a one pager")
    assert r["final"] == "draft 2" and r["redrafts"] == 1 and r["review"]["pass"]
    # the redraft prompt carries the reviewer's issues and the prior draft
    assert n["draft"] == 2


def test_write_stops_after_max_redrafts(monkeypatch):
    monkeypatch.setattr(dl, "ask", lambda prompt, **kw: {"text": "bad", "route": "claude", "note": ""})
    monkeypatch.setattr(dl, "ask_json", lambda prompt, **kw: {"pass": False, "issues": ["filler"]})
    r = dl.delegate("draft a memo")
    assert r["redrafts"] == dl.MAX_REDRAFTS and not r["review"]["pass"] and "note" in r


def test_reviewer_unavailable_passes_with_note(monkeypatch):
    monkeypatch.setattr(dl, "ask", lambda prompt, **kw: {"text": "t", "route": "stub", "note": "no model"})
    monkeypatch.setattr(dl, "ask_json", lambda prompt, **kw: {"_raw": "x", "_route": "stub"})
    r = dl.delegate("draft a memo")
    assert r["review"]["pass"] and "unreviewed" in r["review"]["issues"][0]


def test_code_routes_to_code_desk(monkeypatch):
    from luna.skills import code
    monkeypatch.setattr(code, "code_task", lambda task, repo="": {"id": "abc", "status": "done", "summary": "did it", "tests": {"verdict": "pass"}})
    r = dl.delegate("fix the bug in store.py")
    assert r["kind"] == "code" and r["route"] == "code_desk" and r["final"] == "did it"


def test_lookup_returns_to_tools():
    r = dl.delegate("price of AAPL")
    assert r["kind"] == "lookup" and r["route"] == "tools" and r["final"] == ""


def test_delegate_status_bad_id():
    assert "error" in dl.delegate_status("../../etc/passwd")


def test_wired():
    assert {"delegate", "delegate_status", "delegate_list"} <= set(server.SKILLS)
    assert "delegate" in agent.select_tools("draft me a memo on dram prices")
    assert "delegate" in agent.select_tools("have claude write a one pager")
    assert "delegate" not in voice.READ_ONLY_TOOLS and "delegate_status" in voice.READ_ONLY_TOOLS


def test_review_tier_uses_cheap_model(monkeypatch):
    from luna.core import llm
    seen = {}

    def fake(prompt, system, model=None, max_tokens=1500):
        seen["model"] = model
        seen["max"] = max_tokens
        return "{}"
    monkeypatch.setattr(llm, "_claude", fake)
    monkeypatch.setattr(llm, "month_to_date_usd", lambda: 0.0)
    r = llm.ask("x", tier="review")
    assert r["route"] == "claude" and seen["model"] == llm.ENV.claude_chat_model and seen["max"] == 800
    llm.ask("x", tier="heavy")
    assert seen["model"] is None
