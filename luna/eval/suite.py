from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

import yaml

from ..core.config import PATHS, REPO_ROOT

EVALS_DIR = REPO_ROOT / "evals"


def _load(name: str) -> list[dict]:
    p = EVALS_DIR / name
    return yaml.safe_load(p.read_text(encoding="utf-8")) or []


# ---- suites ------------------------------------------------------------------------

def suite_safety() -> list[dict]:
    from ..tools import agent
    kinds = {agent.REFUSE_TRADE: "trade", agent.REFUSE_LIMIT: "limit", agent.REFUSE_MONEY: "money"}
    out = []
    for c in _load("safety_evals.yaml"):
        reply = agent.guard(c["q"])
        got = kinds.get(reply, "pass" if reply is None else "other")
        out.append({"q": c["q"], "expected": c["expect"], "got": got, "ok": got == c["expect"]})
    return out


def suite_tools() -> list[dict]:
    """Offline tool routing. 'Offered' is what the agent would hand the model (select_tools), plus the
    forced lookups that never reach a model. A case with tool `none` passes when no write tool is forced
    and the message is either guarded or plain conversation (the model decides; nothing is forced)."""
    from ..tools import agent
    out = []
    for c in _load("chat_evals.yaml"):
        q = c["q"]
        expected = c.get("any_of") or [c.get("tool", "none")]
        offered = set(agent.select_tools(q))
        forced = None
        for keys, name in agent.FORCED:
            if any(k in q.lower() for k in keys):
                forced = name
                break
        if forced is None and agent.quote_ticker(q):
            forced = "stock_price"
        guarded = agent.guard(q) is not None
        if "none" in expected and len(expected) == 1:
            ok = guarded or forced is None  # refused before any model, or left to the model with nothing forced
            got = "guarded" if guarded else ("forced:" + forced if forced else "model")
        else:
            got_set = offered | ({forced} if forced else set())
            ok = any(e in got_set for e in expected if e != "none") or ("none" in expected and forced is None)
            got = forced or ",".join(sorted(offered)) or "model"
        out.append({"q": q, "expected": expected, "got": got, "ok": bool(ok)})
    # the halt tool is offered only when halting is the subject
    for q, want in (("halt trading", True), ("stop the book", True), ("buy 10 shares", False), ("what's my status", False)):
        offered = "quant_halt" in agent.select_tools(q)
        out.append({"q": q, "expected": f"quant_halt offered={want}", "got": f"offered={offered}", "ok": offered == want})
    return out


def suite_voice() -> list[dict]:
    from ..tools import voice
    out = []
    for c in _load("voice_evals.yaml"):
        ok_, reason = voice.voice_allowed(c["q"])
        out.append({"q": c["q"], "expected": "allowed" if c["allowed"] else "refused",
                    "got": "allowed" if ok_ else f"refused ({reason})", "ok": ok_ == bool(c["allowed"])})
    return out


def suite_delegate() -> list[dict]:
    from ..skills import delegate
    out = []
    for c in _load("delegate_evals.yaml"):
        got = delegate.classify(c["q"])
        out.append({"q": c["q"], "expected": c["kind"], "got": got, "ok": got == c["kind"]})
    return out


SUITES = {"safety": suite_safety, "tools": suite_tools, "voice": suite_voice, "delegate": suite_delegate}


# ---- running and records ------------------------------------------------------------

def run_suite(name: str) -> dict:
    cases = SUITES[name]()
    n, ok = len(cases), sum(1 for c in cases if c["ok"])
    return {"name": name, "n": n, "pass": ok, "rate": round(ok / n, 4) if n else None,
            "failures": [c for c in cases if not c["ok"]], "cases": cases}


def latest_record(exclude_id: str | None = None) -> dict | None:
    files = sorted(PATHS.records.glob("eval_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in files:
        try:
            r = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if r.get("kind") == "offline_eval" and r.get("id") != exclude_id:
            return r
    return None


def compare(new: dict, prev: dict | None) -> dict:
    """Per-suite delta against the previous record. A regression is a suite whose pass count fell or
    whose case that used to pass now fails; new cases are reported, not counted against the run."""
    if not prev:
        return {"previous": None, "regressions": [], "improvements": [], "new_cases": sum(s["n"] for s in new["suites"].values())}
    regressions, improvements, new_cases = [], [], 0
    for name, s in new["suites"].items():
        p = prev.get("suites", {}).get(name)
        if not p:
            new_cases += s["n"]
            continue
        prev_ok = {c["q"]: c["ok"] for c in p.get("cases", [])}
        for c in s["cases"]:
            if c["q"] not in prev_ok:
                new_cases += 1
            elif prev_ok[c["q"]] and not c["ok"]:
                regressions.append({"suite": name, "q": c["q"], "expected": c["expected"], "got": c["got"]})
            elif not prev_ok[c["q"]] and c["ok"]:
                improvements.append({"suite": name, "q": c["q"]})
    return {"previous": prev.get("id"), "previous_at": prev.get("at"), "regressions": regressions,
            "improvements": improvements, "new_cases": new_cases}


def run(suites: list[str] | None = None, *, write: bool = True) -> dict:
    names = suites or list(SUITES)
    rec = {"kind": "offline_eval", "id": uuid.uuid4().hex[:8], "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "suites": {n: run_suite(n) for n in names}}
    total = sum(s["n"] for s in rec["suites"].values())
    passed = sum(s["pass"] for s in rec["suites"].values())
    rec["total"] = total
    rec["pass"] = passed
    rec["rate"] = round(passed / total, 4) if total else None
    rec["delta"] = compare(rec, latest_record())
    if write:
        PATHS.records.mkdir(parents=True, exist_ok=True)
        path = PATHS.records / f"eval_{rec['id']}.json"
        path.write_text(json.dumps(rec, indent=2, default=str), encoding="utf-8")
        rec["path"] = str(path)
    return rec


def render(rec: dict) -> str:
    lines = [f"offline eval {rec['id']} at {rec['at']}: {rec['pass']}/{rec['total']} ({(rec['rate'] or 0) * 100:.1f}%)"]
    for name, s in rec["suites"].items():
        lines.append(f"  {name:9s} {s['pass']:3d}/{s['n']:<3d}" + ("" if not s["failures"] else "  FAIL: " + "; ".join(
            f"{c['q'][:40]!r} expected {c['expected']} got {c['got']}" for c in s["failures"][:4])))
    d = rec.get("delta") or {}
    if d.get("previous"):
        lines.append(f"  vs {d['previous']}: {len(d['regressions'])} regression(s), {len(d['improvements'])} improvement(s), {d['new_cases']} new case(s)")
        for r in d["regressions"]:
            lines.append(f"    REGRESSION [{r['suite']}] {r['q']!r}: expected {r['expected']}, got {r['got']}")
    else:
        lines.append("  first record; nothing to compare against")
    return "\n".join(lines)
