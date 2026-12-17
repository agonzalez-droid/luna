"""Skills and tools tests. Offline: no services, no network, no model.

Isolation approach (one, consistent): tests/conftest.py sets LUNA_HOME to a
fresh temp dir before any `luna` import, so core.config.PATHS and every
default-argument path in core (audit db, logs) already point there. This file
then copies fixtures into PATHS.data / PATHS.knowledge per test. Do not
monkeypatch PATHS; the audit module would not see it.

Services are "offline" simply because nothing listens on 8101-8103; httpx
fails fast with ConnectError and every skill degrades to its one-line note.
The LLM falls through to core.llm's deterministic stub for the same reason.
"""
from __future__ import annotations

import os
import shutil
from datetime import date, timedelta
from pathlib import Path

import pytest

from luna.core.config import PATHS
from luna.skills import brief, gate, journal, knowledge, overnight, registry_skill, where_are_we

FIX = Path(__file__).parent / "fixtures"


def _install_fixtures():
    """Fixtures carry __TODAY__/__PLUS<n>__ placeholders so the 7-day window is always exercised."""
    t = date.today()
    ics = FIX.joinpath("calendar.ics").read_text()
    ics = ics.replace("__TODAY__", t.strftime("%Y%m%d")).replace("__PLUS3__", (t + timedelta(3)).strftime("%Y%m%d"))
    (PATHS.data / "calendar.ics").write_text(ics)
    dl = FIX.joinpath("deadlines.yaml").read_text()
    dl = dl.replace("__PLUS2__", (t + timedelta(2)).isoformat()).replace("__PLUS30__", (t + timedelta(30)).isoformat())
    (PATHS.data / "deadlines.yaml").write_text(dl)
    shutil.copy(FIX / "tasks.yaml", PATHS.data / "tasks.yaml")
    for f in (FIX / "knowledge").glob("*.md"):
        shutil.copy(f, PATHS.knowledge / f.name)


@pytest.fixture(autouse=True)
def luna_home():
    assert Path(os.environ["LUNA_HOME"]) == PATHS.home, "conftest must set LUNA_HOME before luna is imported"
    PATHS.ensure()
    _install_fixtures()
    yield
    for p in ("kb.sqlite", "overnight.sqlite", "overnight_results.md", "HALT"):
        (PATHS.data / p).unlink(missing_ok=True)


def test_daily_brief_offline_has_four_sections():
    out = brief.daily_brief()
    assert isinstance(out, str) and len(out.splitlines()) <= 25
    assert "quant offline" in out                      # (a) portfolio
    assert "Calendar:" in out and "Business Valuation class" in out and "DUE Valuation problem set 4" in out
    assert "Old event" not in out and "FRE tax project" not in out  # outside the 7-day window
    assert "Collector:" in out                         # (c) health
    assert "Tasks:" in out and "Sign the limits file" in out and "Already done" not in out
    assert "LLM spend MTD" in out
    (PATHS.data / "HALT").write_text("test")
    assert "HALT file present" in brief.daily_brief()


def test_tasks_order_by_priority():
    out = brief.daily_brief()
    i1 = out.index("Sign the limits file")
    i2 = out.index("Email Joe Thomas")
    i3 = out.index("Finish ECON 2301")
    assert i1 < i2 < i3 and "Clean the garage" not in out


def test_knowledge_index_and_search():
    r = knowledge.index()
    assert r["indexed"] >= 2 and knowledge.doc_count() >= 2
    hits = knowledge.search("zebra-quartz-lantern secret phrase", k=3)
    assert hits and hits[0]["doc"].endswith("dcf_notes.md") and "zebra-quartz-lantern" in hits[0]["chunk"]
    hits = knowledge.search("VIX credit spreads regimes")
    assert hits[0]["doc"].endswith("regime_gate.md")
    assert knowledge.index()["unchanged"] >= 2        # incremental: nothing re-indexed
    ans = knowledge.ask_kb("what bounds terminal growth?")
    assert ans["sources"] and "dcf_notes.md" in ans["sources"][0]


def test_hypothesis_roundtrip():
    h = registry_skill.log_hypothesis("mom12-1", "12-1 momentum predicts 1m returns", 180, decision_rule="t>=2")
    rows = registry_skill.list_hypotheses()
    assert any(r["id"] == h["id"] and r["claim"].startswith("12-1") and r["status"] == "registered" for r in rows)
    assert registry_skill.list_hypotheses(status="passed") == [] or all(
        r["status"] == "passed" for r in registry_skill.list_hypotheses(status="passed"))
    assert registry_skill.counts_by_status().get("registered", 0) >= 1


def test_gate_confirm_wrong_then_right_user(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "424242")
    req = gate.request_approval("send email", {"to": "joe@example.com"})
    rid = req["pending_id"]
    assert any(p["id"] == rid for p in gate.pending())
    assert gate.confirm(rid, "999") is False
    assert gate.is_confirmed(rid) is False
    assert gate.confirm(rid, "424242") is True
    assert gate.is_confirmed(rid) is True
    assert gate.confirm(rid, "424242") is False       # second confirm of a used id is a no


def test_journal_append_and_read():
    journal.write_journal("quant", "regime classifier sketched")
    journal.write_journal("quant", "limits file drafted")
    text = journal.read_journal("quant", days=7)
    assert text.count("## ") == 2 and "limits file drafted" in text
    assert journal.read_journal("nope") == ""
    assert journal.last_journal_date() == date.today().isoformat()
    out = journal.nightly_journal({"school": "problem set 4 done"})
    assert "school" in out and "problem set 4 done" in journal.read_journal("school", days=1)


def test_overnight_routes_flashcards():
    knowledge.index()
    assert overnight.route("make 5 flashcards on the regime gate") == "flashcards"
    assert overnight.route("write a research memo on AAPL") == "research"
    assert overnight.route("summarize https://example.com/x") == "reading"
    assert overnight.route("what is a size premium") == "ask"
    t = overnight.queue_task("flashcards on the regime gate")
    assert t["route"] == "flashcards" and [p["id"] for p in overnight.pending_tasks()] == [t["id"]]
    done = overnight.run_queue()
    assert done[0]["status"] == "done" and "cards made" in done[0]["result"]
    assert overnight.pending_tasks() == []
    assert "[flashcards]" in (PATHS.data / "overnight_results.md").read_text()
    assert "Overnight:" in brief.daily_brief()


def test_where_are_we_offline():
    out = where_are_we.where_are_we()
    assert "Quant: service quant not reachable" in out
    assert "Pending approvals:" in out and "Registry:" in out and "Knowledge base:" in out


def test_tool_server_lists_skills():
    from fastapi.testclient import TestClient
    from luna.tools import server
    c = TestClient(server.build_app())
    names = {t["name"] for t in c.get("/tools").json()}
    assert {"daily_brief", "where_are_we", "log_hypothesis", "kb_search", "quant_halt", "gate_confirm"} <= names
    assert not any(n in names for n in ("buy", "sell", "set_limits", "trade"))
    r = c.post("/tools/list_hypotheses", json={"args": {}})
    assert r.status_code == 200 and isinstance(r.json()["result"], list)
    assert c.post("/tools/nope", json={"args": {}}).status_code == 404
    assert c.get("/health").json()["ok"] is True
    # quant passthrough degrades, never raises
    assert "error" in c.post("/tools/quant_status", json={"args": {}}).json()["result"]


def test_mcp_server_builds():
    import asyncio
    from luna.tools import server
    srv = server.build_mcp()
    tools = asyncio.run(srv.list_tools())
    assert {t.name for t in tools} >= {"daily_brief", "quant_halt"}


def test_telegram_ignores_non_allowlisted(monkeypatch):
    from luna.tools import telegram
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "424242")
    bad = {"update_id": 1, "message": {"text": "/status", "from": {"id": 1}, "chat": {"id": 1}}}
    assert telegram.handle_update(bad) is None
    good = {"update_id": 2, "message": {"text": "/pending", "from": {"id": 424242}, "chat": {"id": 424242}}}
    assert telegram.handle_update(good) is not None
    assert "Logged to quant" in telegram.handle_command("/journal quant hello from tg", "424242")
    assert "Usage" in telegram.handle_command("/hyp onlyname", "424242")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "")
    assert telegram.handle_update(good) is None       # empty allowlist answers no one


def test_watchdog_alerts_once_per_change(tmp_path, monkeypatch):
    from luna.skills import maintenance as m
    monkeypatch.setattr(m, "_STATE", tmp_path / "wd.json")
    calls = iter([["discord (2.0h)"], ["discord (2.5h)"], [], []])
    monkeypatch.setattr(m, "watchdog", lambda: next(calls))
    assert m.watchdog_alert().startswith("Watchdog: missed")
    assert m.watchdog_alert() == ""                      # same set, under 6h: quiet
    assert m.watchdog_alert() == "Watchdog: all clear."
    assert m.watchdog_alert() == ""


def test_watchdog_carries_backup_and_redteam_conditions(tmp_path, monkeypatch):
    from luna.skills import maintenance as m
    monkeypatch.setattr(m, "_STATE", tmp_path / "wd.json")
    monkeypatch.setattr(m, "watchdog", lambda: [])
    conds = iter([["backup_stale"], ["backup_stale"], ["backup_stale", "redteam_chat_fail"], []])
    monkeypatch.setattr(m, "_ops_conditions", lambda: next(conds))
    assert m.watchdog_alert() == "Watchdog: backup is more than 48 h old"
    assert m.watchdog_alert() == ""
    out = m.watchdog_alert()
    assert "48 h" in out and "red team" in out
    assert m.watchdog_alert() == "Watchdog: all clear."


def test_brief_explains_why_core_sleeve_is_not_live():
    from luna.core.config import PATHS
    from luna.skills import brief
    if PATHS.registry_db.exists():
        PATHS.registry_db.unlink()
    assert brief._sleeve_line() is None or "no hypothesis" in brief._sleeve_line()
    import sqlite3
    con = sqlite3.connect(PATHS.registry_db)
    con.execute("""CREATE TABLE IF NOT EXISTS hypotheses (id INTEGER PRIMARY KEY, created TEXT, name TEXT, claim TEXT,
                   horizon_days INTEGER, test_stat_min REAL, oos_start TEXT, oos_end TEXT, decision_rule TEXT,
                   status TEXT, result_json TEXT, notes TEXT)""")
    con.execute("DELETE FROM hypotheses")
    con.execute("INSERT INTO hypotheses (name, status, oos_end) VALUES ('core', 'registered', '2099-01-01')")
    con.commit(); con.close()
    line = brief._sleeve_line()
    assert line.startswith("Core sleeve: not live") and "days" in line
    con = sqlite3.connect(PATHS.registry_db)
    con.execute("UPDATE hypotheses SET status='pass'"); con.commit(); con.close()
    assert brief._sleeve_line() is None


def test_exam_countdown_reads_deadlines_and_ignores_homework():
    from datetime import date, timedelta
    import yaml
    from luna.core.config import PATHS
    from luna.skills import study
    t = date.today()
    (PATHS.data).mkdir(parents=True, exist_ok=True)
    (PATHS.data / "deadlines.yaml").write_text(yaml.safe_dump([
        {"title": "FINC 410 midterm", "due": (t + timedelta(days=9)).isoformat(), "course": "FINC 410"},
        {"title": "HW 6", "due": (t + timedelta(days=2)).isoformat()},
        {"title": "Final exam", "due": (t + timedelta(days=80)).isoformat()},
    ]))
    r = study.exam_countdown(45)
    assert r["count"] == 1 and r["exams"][0]["days_left"] == 9 and "9 day" in r["exams"][0]["note"]
    assert study.exam_countdown(100)["count"] == 2
    (PATHS.data / "deadlines.yaml").unlink()
    assert study.exam_countdown()["count"] == 0 and "no exams" in study.exam_countdown()["note"]
