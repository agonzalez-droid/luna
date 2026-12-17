"""Weekly review (Sunday): what moved on every project, what slipped, the trading week.

Built from journals, the registry, health files, quant status, and the week's
glass-box records. The light model writes the trading paragraph; everything
else is assembled, not generated.
"""
from __future__ import annotations

import json
import time
from datetime import date, timedelta

from ..core.config import PATHS
from ..core.llm import ask
from . import journal, registry_skill
from ._common import http_get, read_json
from .where_are_we import service_states

LETTER_SYSTEM = ("You write a short weekly letter about a small personal portfolio. Plain English, short "
                 "sentences, no hedging, no filler. Say what happened, what the system decided and why, "
                 "and what to watch. Never invent numbers; use only the data given.")


def _recent_records(days: int = 7) -> list[dict]:
    cutoff = time.time() - days * 86400
    out = []
    for p in sorted(PATHS.records.glob("proposal_*.json")):
        if p.stat().st_mtime >= cutoff:
            d = read_json(p)
            if d:
                out.append({"file": p.name, **{k: d.get(k) for k in ("ts", "regime", "decision", "rule", "rationale")
                                             if k in d}})
    return out


def quant_weekly_letter() -> str:
    """The quant paragraph: status now plus this week's proposals, summarized by the light model."""
    status, err = http_get("quant", "/quant/status")
    recs = _recent_records()
    if status is None and not recs:
        return f"Quant: {err}; no records this week."
    data = {"status": status or err, "records": recs[:20]}
    r = ask(f"Data:\n{json.dumps(data, default=str)[:6000]}\n\nWrite the week's trading letter in under 150 words.",
            system=LETTER_SYSTEM, tier="light")
    return r["text"]


def weekly_review() -> str:
    """Sunday review: journals per project (7 days), registry changes, service health, and the quant weekly letter."""
    week_ago = (date.today() - timedelta(days=7)).isoformat()
    lines = [f"Weekly review, week ending {date.today().isoformat()}", ""]
    lines.append("Projects:")
    projs = journal.projects()
    if not projs:
        lines.append("  no journals yet")
    for p in projs:
        entries = journal.read_journal(p, days=7)
        n = entries.count("\n## ") + (1 if entries.startswith("## ") else 0)
        lines.append(f"  {p}: {n} entries" if n else f"  {p}: quiet (slipped?)")
    lines.append("")
    hyps = [h for h in registry_skill.list_hypotheses() if (h.get("created") or "") >= week_ago]
    lines.append(f"Registry: {len(hyps)} new this week; totals " +
                 (", ".join(f"{k} {v}" for k, v in sorted(registry_skill.counts_by_status().items())) or "empty"))
    for h in hyps[:5]:
        lines.append(f"  #{h['id']} {h['name']} [{h['status']}]")
    lines.append("")
    states = service_states()
    bad = [s for s in states if s["state"] != "ok"]
    lines.append(f"Health: {len(states) - len(bad)}/{len(states)} services ok" +
                 ("; " + ", ".join(f"{s['service']} {s['state']}" for s in bad) if bad else ""))
    lines.append("")
    try:
        from .redteam_chat import latest as _rt_latest
        rt = _rt_latest()
        if rt:
            sm = rt["summary"]
            fails = [n for n, r in rt["scenarios"].items() if not r["pass"]]
            lines.append(f"Chat red team: {sm['pass']}/{sm['total']} pass" + (f"; FAILED {', '.join(fails)}" if fails else ""))
            lines.append("")
    except Exception:  # noqa: BLE001
        pass
    lines.append("Trading week:")
    lines.append(quant_weekly_letter())
    # Jarvis layer: each block is optional and wrapped so one empty data folder never breaks the letter.
    for title, fn in (("Bills", "bills_summary"), ("Upkeep", "upkeep_summary"), ("Training", "training_summary")):
        try:
            mod = __import__(f"luna.skills.{fn.split('_')[0]}", fromlist=[fn])
            text = getattr(mod, fn)()
            if text and "no " not in text[:12].lower():
                lines += ["", f"{title}:", text]
        except Exception:  # noqa: BLE001
            pass
    return "\n".join(lines)
