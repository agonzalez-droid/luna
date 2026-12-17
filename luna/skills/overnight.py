"""Overnight queue: leave tasks before bed, read results in the morning brief.

Routing is keyword rules, not a model. Results append to
PATHS.data/overnight_results.md, which the brief counts.
"""
from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from datetime import datetime

from ..core.config import PATHS
from ..core.llm import ask
from ._common import utc_iso


def _db() -> sqlite3.Connection:
    con = sqlite3.connect(PATHS.data / "overnight.sqlite")
    con.execute("""CREATE TABLE IF NOT EXISTS tasks (
        id INTEGER PRIMARY KEY, text TEXT, created TEXT, status TEXT, route TEXT, result TEXT, finished TEXT)""")
    return con


def route(text: str) -> str:
    """Which skill handles this task: code | research | flashcards | reading | ask."""
    t = text.lower()
    if re.match(r"\s*(code|fix)\s*:", t):
        return "code"
    if re.search(r"\bflash\s?cards?\b|\bquiz\b", t):
        return "flashcards"
    if re.search(r"\b(research|memo)\b", t):
        return "research"
    if re.search(r"https?://", t) or re.search(r"\b(summari[sz]e|read)\b.*\.(pdf|md|txt)\b", t):
        return "reading"
    return "ask"


def queue_task(text: str) -> dict:
    """Queue a task for the overnight run (research/memo, flashcards, summarize a URL, a plain question, or 'code: ...' / 'fix: ...' for Claude Code)."""
    with closing(_db()) as con, con:
        tid = con.execute("INSERT INTO tasks (text, created, status, route) VALUES (?,?,?,?)",
                          (text, utc_iso(), "pending", route(text))).lastrowid
    return {"id": tid, "route": route(text), "text": text}


def pending_tasks() -> list[dict]:
    """Tasks waiting for the overnight run."""
    if not (PATHS.data / "overnight.sqlite").exists():
        return []
    with closing(_db()) as con, con:
        rows = con.execute("SELECT id, text, created, route FROM tasks WHERE status='pending' ORDER BY id").fetchall()
    return [dict(zip(["id", "text", "created", "route"], r)) for r in rows]


def _run_one(text: str, kind: str) -> str:
    if kind == "code":
        from .code import code_task
        r = code_task(re.sub(r"(?is)^\s*(code|fix)\s*:\s*", "", text))
        if r.get("error"):
            return f"code task failed: {r['error']}"
        files = ", ".join(r.get("files") or []) or "none"
        cost = r.get("cost_usd")
        return (f"code task {r.get('id')}: {r.get('status')}\nfiles: {files}\ntests: {r.get('tests')}\n"
                f"cost: {'$%.2f' % cost if isinstance(cost, (int, float)) else 'unknown'}\n"
                f"{(r.get('summary') or '')[:1200]}\nreview: code_diff {r.get('id')}; apply: code_apply {r.get('id')}")
    if kind == "research":
        from .research import research_memo
        r = research_memo(re.sub(r"(?i)\b(write|a|an|the|research|memo|on|about)\b", " ", text).strip() or text)
        return f"memo saved: {r['path']}\n\n{r['text'][:1500]}"
    if kind == "flashcards":
        from .study import make_flashcards
        topic = re.sub(r"(?i)\b(make|create|\d+|flash\s?cards?|quiz|on|about|from|for|me)\b", " ", text).strip()
        cards = make_flashcards(topic or text)
        return f"{len(cards)} cards made on '{topic or text}'" if cards else f"no material found for '{topic or text}'"
    if kind == "reading":
        from .reading import add_reading
        m = re.search(r"https?://\S+|\S+\.(?:pdf|md|txt)\b", text)
        r = add_reading(m.group(0)) if m else {"error": "no URL or file in task"}
        return r.get("error") or f"filed: {r['path']}\nWHY: {r['why']}"
    r = ask(text, tier="light")
    return f"({r['route']}) {r['text'][:1500]}"


def run_queue() -> list[dict]:
    """Run every pending task, append results to overnight_results.md, return [{id, route, result}]."""
    done = []
    for t in pending_tasks():
        try:
            result = _run_one(t["text"], t["route"])
            status = "done"
        except Exception as e:  # noqa: BLE001  — one bad task must not stop the night
            result, status = f"failed: {type(e).__name__}: {e}", "failed"
        with closing(_db()) as con, con:
            con.execute("UPDATE tasks SET status=?, result=?, finished=? WHERE id=?", (status, result, utc_iso(), t["id"]))
        with (PATHS.data / "overnight_results.md").open("a") as f:
            f.write(f"## {datetime.now().strftime('%Y-%m-%d %H:%M')} · #{t['id']} [{t['route']}] {t['text']}\n{result}\n\n")
        done.append({"id": t["id"], "route": t["route"], "status": status, "result": result})
    return done
