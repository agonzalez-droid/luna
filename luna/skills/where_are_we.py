"""'Where are we': the 30-second state of everything, one command."""
from __future__ import annotations

from ..core.logging import read_all_health
from . import gate, journal, knowledge, registry_skill
from ._common import age_seconds, http_get, human_age


def service_states() -> list[dict]:
    """[{service, state, age}] with state ok | stale | error | silent."""
    out = []
    for h in read_all_health():
        age = age_seconds(h.get("heartbeat"))
        if h.get("error"):
            state = "error"
        elif age is None:
            state = "silent"
        elif age > 3600:
            state = "stale"
        else:
            state = "ok"
        out.append({"service": h.get("service", "?"), "state": state, "age": human_age(age),
                    "error": h.get("error")})
    return out


def where_are_we() -> str:
    """30-second state of everything: service health with age, quant one-liner, pending approvals, registry counts, last journal date, knowledge-base size."""
    lines = ["Where we are:"]
    states = service_states()
    if states:
        for s in states:
            err = f" — {str(s['error'])[:50]}" if s["error"] else ""
            lines.append(f"  {s['service']}: {s['state']} ({s['age']}){err}")
    else:
        lines.append("  no services have reported yet")
    q, err = http_get("quant", "/quant/status")
    if q:
        eq = q.get("equity")
        eq_s = f"${eq:,.0f}" if isinstance(eq, (int, float)) else "n/a"
        lines.append(f"Quant: {eq_s}, dd {q.get('drawdown', 'n/a')}, regime {q.get('regime', '?')}, "
                     f"{'HALTED' if q.get('halted') else 'running'}")
    else:
        lines.append(f"Quant: {err}")
    try:
        lines.append(f"Pending approvals: {len(gate.pending())}")
    except Exception as e:  # noqa: BLE001
        lines.append(f"Pending approvals: unknown ({type(e).__name__})")
    counts = registry_skill.counts_by_status()
    lines.append("Registry: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "empty"))
    lines.append(f"Last journal: {journal.last_journal_date() or 'never'}")
    lines.append(f"Knowledge base: {knowledge.doc_count()} docs")
    lines += _desk_lines()
    return "\n".join(lines)


def _desk_lines() -> list[str]:
    """One line for the Jarvis desks that have data; silent otherwise. Wrapped: a desk bug never hides the
    service table above it."""
    out: list[str] = []
    try:
        from .backup import backup_status
        b = backup_status()
        if b.get("count"):
            out.append(f"Backup: {b['note']}")
    except Exception:  # noqa: BLE001
        pass
    try:
        from .redteam_chat import latest
        rt = latest()
        if rt:
            out.append(f"Chat red team: {rt['summary']['pass']}/{rt['summary']['total']} ({rt['ts'][:10]})")
    except Exception:  # noqa: BLE001
        pass
    try:
        from .deals import deal_list
        d = deal_list()
        n = len(d.get("deals") or [])
        if n:
            out.append(f"Deals screened: {n}")
    except Exception:  # noqa: BLE001
        pass
    return out
