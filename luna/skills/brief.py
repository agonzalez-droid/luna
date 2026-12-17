"""Daily brief: portfolio, calendar and deadlines, collector health, top tasks.

Fixed format (blueprint 1.2). Plain text, Telegram-friendly, under 25 lines.
Works with every service offline: each section degrades to one honest line.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from pathlib import Path

from ..core.config import PATHS
from ..core.llm import month_to_date_usd
from ..core.logging import read_all_health
from ._common import age_seconds, http_get, human_age, read_yaml_list, to_date, today

_PRIORITY = {"high": 1, "med": 2, "medium": 2, "low": 3}


def _quant_section() -> list[str]:
    lines = []
    s, err = http_get("quant", "/quant/status")
    if s is None:
        lines.append("Portfolio: quant offline")
    else:
        eq, pnl, dd = s.get("equity"), s.get("pnl_day"), s.get("drawdown")
        eq_s = f"${eq:,.0f}" if isinstance(eq, (int, float)) else "n/a"
        pnl_s = f"{pnl:+,.0f}" if isinstance(pnl, (int, float)) else "n/a"
        dd_s = f"{dd:.1%}" if isinstance(dd, (int, float)) else "n/a"
        lines.append(f"Portfolio: {eq_s}  day {pnl_s}  dd {dd_s}  regime {s.get('regime', '?')}")
        alerts = []
        if s.get("halted"):
            alerts.append("HALTED")
        if isinstance(dd, (int, float)) and dd >= 0.15:
            alerts.append(f"drawdown {dd:.0%} near limit")
        age = age_seconds(s.get("last_data_ts"))
        if age is not None and age > 2 * 86400:
            alerts.append(f"data {human_age(age)} old")
        if s.get("open_orders"):
            alerts.append(f"{len(s['open_orders'])} open orders")
        if alerts:
            lines.append("Alerts: " + "; ".join(alerts))
    if (PATHS.data / "HALT").exists():
        lines.append("HALT file present: trading is stopped until you remove it.")
    sleeve = _sleeve_line()
    if sleeve:
        lines.append(sleeve)
    return lines


def _sleeve_line() -> str | None:
    """Why the book is empty, in one line. Reads the hypothesis registry (a SQLite file, no service needed).

    Every proposal is rejected until a 'core' hypothesis passes, and the pre-registered one is judged
    at the end of its out-of-sample window. Without this line the daily reject looks like a bug."""
    try:
        import sqlite3
        from contextlib import closing
        db = PATHS.registry_db
        if not db.exists():
            return None
        with closing(sqlite3.connect(db)) as con:
            rows = con.execute("SELECT status, oos_end FROM hypotheses WHERE name='core' ORDER BY id DESC").fetchall()
    except Exception:  # noqa: BLE001
        return None
    if not rows:
        return "Core sleeve: no hypothesis registered"
    if any(r[0] == "pass" for r in rows):
        return None   # live; the portfolio line already says what it holds
    status, oos_end = rows[0]
    end = to_date(oos_end)
    if status in ("registered", "pending") and end:
        left = (end - today()).days
        when = f"{left} days" if left > 0 else "now (run the backtest with --hypothesis-id)"
        return f"Core sleeve: not live, hypothesis under evaluation; OOS window closes in {when}"
    return f"Core sleeve: not live (hypothesis {status})"


def parse_ics(text: str) -> list[tuple[date, str]]:
    """Minimal VEVENT parser: DTSTART + SUMMARY. No recurrence, no external lib."""
    out = []
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, flags=re.S):
        dt = re.search(r"^DTSTART[^:]*:(\d{8})", block, flags=re.M)
        summ = re.search(r"^SUMMARY[^:]*:(.*)$", block, flags=re.M)
        if dt:
            d = datetime.strptime(dt.group(1), "%Y%m%d").date()
            out.append((d, (summ.group(1).strip() if summ else "(no title)")))
    return out


def _calendar_section(days: int = 7) -> list[str]:
    t = today()
    horizon = t + timedelta(days=days)
    items: list[tuple[date, str]] = []
    ics = PATHS.data / "calendar.ics"
    if ics.exists():
        items += parse_ics(ics.read_text(errors="ignore"))
    for d in read_yaml_list(PATHS.data / "deadlines.yaml"):
        due = to_date(d.get("due"))
        if due:
            items.append((due, f"DUE {d.get('title', '?')}"))
    items = sorted((d, s) for d, s in items if t <= d <= horizon)
    if not items:
        return ["Calendar: nothing in the next 7 days"]
    lines = ["Calendar:"]
    for d, s in items[:6]:
        tag = "today" if d == t else d.strftime("%a %d")
        lines.append(f"  {tag}: {s}")
    return lines


def _collector_line() -> str:
    for h in read_all_health():
        if h.get("service") == "collector":
            age = human_age(age_seconds(h.get("last_success")))
            if h.get("error"):
                return f"Collector: ERROR {str(h['error'])[:60]} (last good {age} ago)"
            extra = f", {h['rows']} rows" if "rows" in h else ""
            return f"Collector: ok, last success {age} ago{extra}"
    return "Collector: no health file yet"


def _tasks_section() -> list[str]:
    tasks = [t for t in read_yaml_list(PATHS.data / "tasks.yaml") if not t.get("done")]

    def prio(t):
        p = t.get("priority", 99)
        return _PRIORITY.get(str(p).lower(), p if isinstance(p, (int, float)) else 99)

    tasks.sort(key=prio)
    if not tasks:
        return ["Tasks: none open"]
    return ["Tasks:"] + [f"  {i}. {t.get('title', '?')}" for i, t in enumerate(tasks[:3], 1)]


def _overnight_line() -> str | None:
    p: Path = PATHS.data / "overnight_results.md"
    if not p.exists() or (datetime.now().timestamp() - p.stat().st_mtime) > 86400:
        return None
    n = p.read_text().count("\n## ")
    return f"Overnight: {n} result(s) in overnight_results.md"


def _jarvis_lines() -> list[str]:
    """One line each from the Jarvis-layer skills, only when there is something to say.
    Each is wrapped: a skill with no data or a bug must never cost Andres his brief."""
    out: list[str] = []

    def one(fn):
        try:
            r = fn()
            if r:
                out.append(r)
        except Exception:  # noqa: BLE001
            pass

    def email_line():
        import json
        p = PATHS.data / "email" / "triage_latest.json"
        if not p.exists():
            return None
        t = json.loads(p.read_text(encoding="utf-8"))
        c = t.get("counts") or {}
        if not t.get("fetched"):
            return None
        top = ", ".join(m.get("from_name") or m.get("from", "?") for m in t.get("needs_reply", [])[:3])
        return f"Email: {c.get('needs_reply', 0)} need a reply" + (f" ({top})" if top else "") + f", {c.get('fyi', 0)} fyi"

    def plan_line():
        from .calendar import day_plan
        d = day_plan("today")
        flags = len(d.get("collisions", [])) + len(d.get("travel_flags", []))
        if not d.get("events") and not flags:
            return None
        s = f"Today: {len(d.get('events', []))} event(s)"
        if d.get("collisions"):
            s += f", {len(d['collisions'])} collision(s)"
        if d.get("travel_flags"):
            s += f", {len(d['travel_flags'])} tight travel gap(s)"
        return s

    def renew_line():
        from .bills import renewals
        r = renewals(7)
        items = r.get("upcoming") or []
        if not items:
            return None
        first = items[0]
        return f"Renewals (7d): {len(items)}; next {first.get('merchant', '?')} ~${float(first.get('amount', 0) or 0):,.0f} {first.get('expected', first.get('next_expected', ''))}"

    def upkeep_line():
        from .upkeep import due_upkeep
        r = due_upkeep(30)
        items = r.get("items") or []
        if not items:
            return None
        f = items[0]
        return f"Upkeep due: {len(items)}; first {f.get('vehicle') or f.get('scope', '')} {f.get('task', '?')}".replace("  ", " ")

    def backup_line():
        from .backup import backup_status
        b = backup_status()
        return f"Backup: {b['note']}" if b.get("stale") else None

    def eval_line():
        from .evals import eval_line as el
        line = el()
        return line if line and "no regressions" not in line else None   # only speak up when something failed

    for fn in (email_line, plan_line, renew_line, upkeep_line, backup_line, eval_line):
        one(fn)
    return out


def daily_brief() -> str:
    """Morning brief: portfolio status and alerts, calendar and deadlines for 7 days, collector health, top 3 tasks, LLM spend. Plain text under 25 lines."""
    lines = [f"Luna brief, {today().strftime('%a %b %d')}"]
    lines += _quant_section()
    lines += _calendar_section()
    lines.append(_collector_line())
    lines += _tasks_section()
    lines += _jarvis_lines()
    on = _overnight_line()
    if on:
        lines.append(on)
    try:
        lines.append(f"LLM spend MTD: ${month_to_date_usd():.2f}")
    except Exception:  # noqa: BLE001
        lines.append("LLM spend MTD: unknown")
    return "\n".join(lines[:25])
