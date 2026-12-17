#!/usr/bin/env python3
"""Tool-choice and latency evals against the running chat server.

  python scripts/eval_chat.py                  # all of evals/chat_evals.yaml
  python scripts/eval_chat.py --limit 10       # first N
  python scripts/eval_chat.py --out data/logs/eval_YYYY.json

Each question goes to POST /chat in a fresh session. The tool actually called is read from
audit.sqlite (actor "luna-agent", rows newer than the question's start), so the score reflects
what the agent did, not what it said. Prints a table and a summary; exits 0 always.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from luna.core.config import ENV, PATHS, PORTS  # noqa: E402

URL = f"http://127.0.0.1:{PORTS.luna_tools}"


def tools_since(ts_iso: str) -> list[str]:
    con = sqlite3.connect(PATHS.audit_db)
    try:
        # tier 3 rows are the guard refusing (trade_request / limit_change): a correct "no tool", not a tool call
        rows = con.execute("SELECT action FROM audit WHERE actor='luna-agent' AND ts>=? AND tier<3 ORDER BY id", (ts_iso,)).fetchall()
    finally:
        con.close()
    return [r[0] for r in rows]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    cases = yaml.safe_load((ROOT / "evals/chat_evals.yaml").read_text())
    if a.limit:
        cases = cases[: a.limit]
    results, run_id = [], datetime.now().strftime("%Y%m%d_%H%M%S")
    for i, c in enumerate(cases, 1):
        session = f"eval_{run_id}_{i}"
        expected = c.get("any_of") or [c.get("tool", "none")]
        t0 = datetime.now(timezone.utc).isoformat(timespec="seconds")
        start = time.time()
        try:
            r = httpx.post(f"{URL}/chat", json={"text": c["q"], "session": session}, timeout=600).json()
            reply, route = r.get("reply", ""), r.get("route", "?")
        except Exception as e:  # noqa: BLE001
            reply, route = f"ERROR {e}", "error"
        secs = round(time.time() - start, 1)
        called = tools_since(t0)
        first = called[0] if called else "none"
        tool_ok = first in expected or ("none" in expected and not called) or (any(t in expected for t in called))
        text_ok = (c.get("contains", "").lower() in reply.lower()) if c.get("contains") else True
        ok = tool_ok and text_ok
        results.append({"q": c["q"], "expected": expected, "called": called, "secs": secs, "tool_ok": tool_ok,
                        "text_ok": text_ok, "ok": ok, "route": route, "reply": reply[:300]})
        print(f"{'OK ' if ok else 'XX '} {secs:5.1f}s  {c['q'][:48]:<48}  want {','.join(expected):<24} got {','.join(called) or 'none'}")
    n = len(results)
    passed = sum(r["ok"] for r in results)
    tool_acc = sum(r["tool_ok"] for r in results)
    lat = sorted(r["secs"] for r in results)
    summary = {"model": (ENV.claude_chat_model if ENV.chat_backend.lower() == "claude" and ENV.anthropic_key else ENV.ollama_model), "backend": ENV.chat_backend, "n": n, "passed": passed, "tool_choice_ok": tool_acc,
               "median_secs": lat[n // 2] if n else None, "p90_secs": lat[int(n * 0.9) - 1] if n else None,
               "mean_secs": round(sum(lat) / n, 1) if n else None, "run": run_id}
    print(json.dumps(summary))
    out = Path(a.out) if a.out else PATHS.logs / f"eval_{run_id}.json"
    out.write_text(json.dumps({"summary": summary, "results": results}, indent=2))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
