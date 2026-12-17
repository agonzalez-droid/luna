"""Evals as Luna tools: run the offline suites, or read the latest result.

`eval_run` writes a record (Tier 1, Luna's own files); `eval_status` is read-only and safe by voice.
The scheduler runs `eval_run` nightly before the 02:00 queue so a regression is in the morning brief,
not discovered when something misroutes.
"""
from __future__ import annotations

from .. import eval as offline


def eval_run() -> dict:
    """Run Luna's offline evaluation suites (safety guard, tool routing, voice gate, delegate planner) and record the result with the delta against the previous run. Returns {id, pass, total, rate, regressions, path}."""
    rec = offline.run()
    d = rec.get("delta") or {}
    return {"id": rec["id"], "pass": rec["pass"], "total": rec["total"], "rate": rec["rate"],
            "suites": {k: f"{v['pass']}/{v['n']}" for k, v in rec["suites"].items()},
            "regressions": d.get("regressions", []), "improvements": len(d.get("improvements", [])),
            "previous": d.get("previous"), "path": rec.get("path")}


def eval_status() -> dict:
    """Latest offline eval result: pass rate per suite, failures, and regressions against the run before it. Read-only."""
    rec = offline.latest_record()
    if not rec:
        return {"note": "no eval record yet; run eval_run or `python -m luna.eval`"}
    d = rec.get("delta") or {}
    return {"id": rec["id"], "at": rec["at"], "pass": rec["pass"], "total": rec["total"], "rate": rec["rate"],
            "suites": {k: f"{v['pass']}/{v['n']}" for k, v in rec["suites"].items()},
            "failures": [{"suite": k, "q": c["q"], "expected": c["expected"], "got": c["got"]}
                         for k, v in rec["suites"].items() for c in v.get("failures", [])][:10],
            "regressions": d.get("regressions", []), "previous": d.get("previous")}


def eval_line() -> str:
    """One line for the brief: '96/96 offline evals, no regressions' or the failures."""
    rec = offline.latest_record()
    if not rec:
        return ""
    d = rec.get("delta") or {}
    regs = d.get("regressions") or []
    fails = sum(len(v.get("failures", [])) for v in rec["suites"].values())
    if not fails and not regs:
        return f"Evals: {rec['pass']}/{rec['total']} pass, no regressions."
    return f"Evals: {rec['pass']}/{rec['total']} pass; {fails} failing, {len(regs)} regressed since {d.get('previous')}."
