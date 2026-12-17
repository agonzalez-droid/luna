"""Delegate: Luna plans a task, hands it to the right worker, reviews the result against
`config/calibration.md`, and only then answers.

Workers
-------
  write     Claude Sonnet (tier "heavy") drafts; Claude Haiku (tier "review") grades the draft
            against the calibration rules; one redraft if it fails. Local Qwen when offline.
  code      the Code desk (luna/skills/code.py): Claude Code in a sandbox worktree, tests,
            blocklist, gate. No review loop here; the tests and the gate are the review.
  lookup    not a model at all: the task is a question Luna's own tools answer (quotes,
            weather, calendar). Returned to the chat agent to run as a normal turn.

The record `data/records/delegate_<id>.json` keeps the plan, every draft, the review verdict
and the final text, so a bad answer can be traced to the step that produced it.

Calibration lives in `config/calibration.md`. It is prose; nothing in it can unlock a tool or
a tier, so Andres can edit it freely. A missing file falls back to the copy in the repo, then
to DEFAULT_CALIBRATION, so the skill never runs without rules.
"""
from __future__ import annotations

import json
import re
import uuid
from pathlib import Path

from ..core.config import PATHS, REPO_ROOT
from ..core.llm import ask, ask_json
from ._common import now_local

MAX_REDRAFTS = 1

DEFAULT_CALIBRATION = """## Voice
- Short sentences. No hedging, no filler. Numbers only from the sources.
## Review: a draft fails if it
- invents a figure, hedges where sources are clear, uses filler, or answers a different question.
## Escalation
- Money, limits and messages to other people are not Luna's to do.
"""

_CODE_WORDS = ("fix the", "fix a bug", "bug in", "implement", "refactor", "write a test", "add a test",
               "the diff", "pull request", "claude code", "code:", "fix:", "function", "unit test", "traceback")
_WRITE_WORDS = ("memo", "draft", "write", "summar", "analy", "explain", "compare", "outline", "letter",
                "email", "essay", "report", "plan", "review this", "rewrite", "proofread", "brief me on")
_LOOKUP_WORDS = ("price of", "weather", "what time", "due", "on my calendar", "how many days", "convert",
                 "stock price", "quote for")


def calibration_text() -> str:
    for p in (PATHS.config / "calibration.md", REPO_ROOT / "config" / "calibration.md"):
        try:
            t = Path(p).read_text(encoding="utf-8").strip()
            if t:
                return t
        except OSError:
            continue
    return DEFAULT_CALIBRATION


def classify(task: str) -> str:
    """'code' | 'write' | 'lookup'. Keyword first, so the common cases cost nothing and are
    predictable; a model only breaks ties for long, mixed requests."""
    t = task.lower()
    if any(w in t for w in _CODE_WORDS):
        return "code"
    if any(w in t for w in _LOOKUP_WORDS) and not any(w in t for w in _WRITE_WORDS):
        return "lookup"
    if any(w in t for w in _WRITE_WORDS):
        return "write"
    return "write" if len(t.split()) > 12 else "lookup"


def _draft(task: str, rules: str, issues: list[str] | None = None, prior: str = "") -> dict:
    system = ("You are the writing desk for Luna, Andres's assistant. Follow these rules exactly:\n\n" + rules)
    prompt = f"Task: {task}\n"
    if prior:
        prompt += ("\nYour previous draft failed review for these reasons:\n- " + "\n- ".join(issues or [])
                   + f"\n\nPrevious draft:\n{prior}\n\nWrite a corrected draft. Output only the draft.")
    else:
        prompt += "\nOutput only the finished text. No preamble."
    return ask(prompt, system=system, tier="heavy")


def _review(task: str, draft: str, rules: str) -> dict:
    """{'pass': bool, 'issues': [...], 'route': str}. A reviewer that cannot run passes the draft
    with a note rather than blocking the answer: the record shows it was unreviewed."""
    system = ("You review drafts for Luna. Judge only against the rules below. Be strict and specific. "
              "Respond with JSON: {\"pass\": true|false, \"issues\": [\"...\"]}\n\n" + rules)
    prompt = f"Task that was asked:\n{task}\n\nDraft to review:\n{draft}"
    r = ask_json(prompt, system=system, tier="review")
    if "_raw" in r:
        return {"pass": True, "issues": ["reviewer unavailable; draft unreviewed"], "route": r.get("_route", "?")}
    issues = [str(i) for i in r.get("issues", [])][:8]
    return {"pass": bool(r.get("pass", False)) or not issues, "issues": issues, "route": "model"}


def _record(rec: dict) -> Path:
    PATHS.records.mkdir(parents=True, exist_ok=True)
    p = PATHS.records / f"delegate_{rec['id']}.json"
    p.write_text(json.dumps(rec, indent=2, default=str), encoding="utf-8")
    return p


def delegate(task: str, kind: str = "auto") -> dict:
    """Delegate a task: Luna plans it, sends it to the right worker (Claude for writing/analysis, the Code desk for code), reviews the result against config/calibration.md, and returns the final text. kind: auto|write|code|lookup. Returns {id, kind, final, review, route, path}."""
    task = (task or "").strip()
    if not task:
        return {"error": "empty task"}
    kind = kind if kind in ("write", "code", "lookup") else classify(task)
    rec: dict = {"id": uuid.uuid4().hex[:8], "task": task, "kind": kind, "at": now_local().isoformat(),
                 "drafts": [], "reviews": []}

    if kind == "lookup":
        rec["final"] = ""
        rec["note"] = "answer with Luna's own tools in a normal turn"
        return {"id": rec["id"], "kind": kind, "final": "", "review": None, "route": "tools",
                "path": str(_record(rec)), "note": rec["note"]}

    if kind == "code":
        from . import code  # lazy: the Code desk is optional on a box without Claude Code
        res = code.code_task(task)
        rec["code"] = res
        rec["final"] = res.get("summary") or json.dumps(res)[:800]
        return {"id": rec["id"], "kind": kind, "final": rec["final"], "review": res.get("tests"),
                "route": "code_desk", "path": str(_record(rec)), "code": res}

    rules = calibration_text()
    d = _draft(task, rules)
    rec["drafts"].append({"text": d["text"], "route": d["route"], "note": d["note"]})
    rv = _review(task, d["text"], rules)
    rec["reviews"].append(rv)
    n = 0
    while not rv["pass"] and n < MAX_REDRAFTS:
        n += 1
        d = _draft(task, rules, issues=rv["issues"], prior=d["text"])
        rec["drafts"].append({"text": d["text"], "route": d["route"], "note": d["note"]})
        rv = _review(task, d["text"], rules)
        rec["reviews"].append(rv)
    rec["final"] = d["text"]
    rec["passed"] = rv["pass"]
    path = _record(rec)
    out = {"id": rec["id"], "kind": kind, "final": d["text"], "review": rv, "route": d["route"],
           "redrafts": n, "path": str(path)}
    if not rv["pass"]:
        out["note"] = "returned after the last redraft still failed review; issues listed"
    return out


def delegate_status(task_id: str) -> dict:
    """Read back a delegated task's record: plan, drafts, review verdicts, final. Returns the record or {error}."""
    tid = re.sub(r"[^0-9a-f]", "", (task_id or "").lower())[:8]
    p = PATHS.records / f"delegate_{tid}.json"
    if not tid or not p.exists():
        return {"error": f"no delegate record {task_id!r}"}
    return json.loads(p.read_text(encoding="utf-8"))


def delegate_list(limit: int = 10) -> list[dict]:
    """Most recent delegated tasks: id, kind, task, passed, when."""
    out = []
    for p in sorted(PATHS.records.glob("delegate_*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:limit]:
        try:
            r = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        out.append({k: r.get(k) for k in ("id", "kind", "task", "passed", "at")})
    return out
