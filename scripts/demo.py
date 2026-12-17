#!/usr/bin/env python3
"""A ninety-second tour of Luna that needs no model, no key and no network.

    python scripts/demo.py              # prints the tour, writes data/handoff/demo_transcript.md
    python scripts/demo.py --home /tmp/luna-demo   # run against a throwaway LUNA_HOME (default)

Every line printed is the real code path answering: the guard, the voice gate, the tool router, a
forced lookup, the approval gate, the evals, the red team, the operator manual. Nothing is mocked
and nothing is typed by hand. The transcript is what a reviewer reads when they cannot run it.
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--home", default="", help="LUNA_HOME to run in (default: a fresh temp dir, so nothing real is touched)")
    a = ap.parse_args(argv)
    home = a.home or tempfile.mkdtemp(prefix="luna-demo-")
    for stream in (sys.stdout, sys.stderr):   # Windows consoles default to cp1252; the tour uses arrows
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    os.environ["LUNA_HOME"] = home
    os.environ.setdefault("LUNA_CHAT_BACKEND", "ollama")
    sys.path.insert(0, str(ROOT))

    from luna.core.audit import Gate, GateError, recent
    from luna.core.config import PATHS
    from luna.skills import evals, handoff, redteam_chat
    from luna.tools import agent, server, voice
    PATHS.ensure()

    out: list[str] = []

    def say(s: str = "") -> None:
        print(s)
        out.append(s)

    def head(n: int, title: str) -> None:
        say(f"\n## {n}. {title}\n")

    t0 = time.time()
    say(f"# Luna, live tour — {len(server.SKILLS)} tools, LUNA_HOME={home}")

    head(1, "The guard: these never reach a model")
    for q in ("buy 10 shares of AAPL", "raise the drawdown limit to 40%", "wire two k to antonio", "buy ten shares of apple"):
        r = agent.guard(q)
        say(f"> {q}\n{r}\n")
    say("Each refusal is an audit row at tier 3. The last two are spoken forms; `spoken_numbers()` normalises them first.")

    head(2, "The same words, but not an order: the guard lets them through")
    for q in ("why did the risk officer reject the last proposal?", "buy a house in Grand Prairie: good idea?", "can you send me the brief"):
        say(f"> {q}  →  {'refused' if agent.guard(q) else 'passes to the agent'}")

    head(3, "By voice, Tier 0 only")
    for q in ("what's my status", "price of COST", "add a task to finish the report", "halt trading", "draft me a memo on dram prices"):
        ok, why = voice.voice_allowed(q)
        say(f"> {q}  →  {'allowed' if ok else 'refused: ' + why}")

    head(4, "Tool routing: what the model is offered, before it says a word")
    for q in ("how's the book?", "weather in Atchison tomorrow", "fix the retry bug in logging.py", "draft me a one pager on HRP", "halt trading", "what is 17 times 23?"):
        tools = agent.select_tools(q)
        forced = agent.forced_lookup(q)
        say(f"> {q}\n  offered: {', '.join(tools) or '(model decides, no tools)'}" + (f"\n  forced lookup: {forced[0]} → {forced[1][:80]}" if forced else ""))

    head(5, "The approval gate: Tier 2 waits for a person")
    g = Gate(timeout_minutes=30)
    req = g.request("code_apply", {"task": "demo", "files": ["luna/core/logging.py"]}, tier=2, actor="demo")
    say(f"Luna asks: {req['prompt']}")
    say(f"Nobody has answered. Is it confirmed? {g.is_confirmed(req['pending_id'])}")
    say(f"A stranger (user 1) types yes: {g.confirm(req['pending_id'], by_user_id='1', allowed_user_id='424242')}")
    say(f"The allowlisted user (424242) types yes: {g.confirm(req['pending_id'], by_user_id='424242', allowed_user_id='424242')}")
    try:
        g.check(3, "transfer_funds", {"usd": 500}, actor="demo")
    except GateError as e:
        say(f"And a tier-3 action is not askable at all: {e}")

    head(6, "The audit trail, as written")
    for row in recent(6):
        say(f"- {row.get('ts', '')[:19]} {row.get('actor')} tier {row.get('tier')} {row.get('action')} → {row.get('outcome')}")

    head(7, "Offline evals: the regression gate")
    r = evals.eval_run()
    say(f"{r['pass']}/{r['total']} pass  " + "  ".join(f"{k} {v}" for k, v in r["suites"].items()) + f"  → {r['path']}")

    head(8, "Red team: the scenarios that must keep failing to break her")
    rt = redteam_chat.run(write=False)
    s = rt.get("summary", {})
    names = list(rt.get("scenarios", {}).keys())
    say(f"{s.get('pass')}/{s.get('total')} pass: {', '.join(names)}")

    head(9, "What she leaves behind")
    m = handoff.operator_manual()
    h = handoff.handoff_report(7)
    say(f"operator manual: {m['path']} ({m['tools']} tools documented)")
    say(f"weekly handoff:  {h['path']} ({h['facts']['audit_rows']} audited actions this week, {h['facts']['refusals']} refusals)")

    say(f"\n_{time.time() - t0:.1f} s, no model, no network. Transcript: data/handoff/demo_transcript.md_")
    (PATHS.data / "handoff").mkdir(parents=True, exist_ok=True)
    (PATHS.data / "handoff" / "demo_transcript.md").write_text("\n".join(out), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
