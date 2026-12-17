"""Handoff: Luna writes the two documents a system needs when its builder walks away.

  operator_manual()   data/handoff/OPERATOR_MANUAL.md
      What runs, where, what each piece may touch, every tool with its tier, every scheduled job,
      every switch in .env.example, and what to do when something is red. Generated from the live
      registries (supervisor table, tool registry, scheduler, voice allowlist), so it cannot drift
      from the code the way a hand-written runbook does.

  handoff_report(days=7)   data/handoff/handoff_<date>.md
      What Luna did this week: audit rows by actor and tier, refusals, approvals asked and given,
      records created by kind, model spend against the cap, eval and red-team results, services that
      went red and for how long, open follow-ups. The thing a successor reads on Monday.

Both are plain Markdown, no model involved: every number has a source file named next to it. The
weekly report goes out with the Sunday review; the manual is regenerated whenever a tool or job is
added (the test suite checks it stays in step).
"""
from __future__ import annotations

import inspect
import json
import re
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..core.config import PATHS, PORTS, REPO_ROOT
from ._common import today

HANDOFF_DIR = PATHS.data / "handoff"


# ---- operator manual ----------------------------------------------------------------

def _procs() -> dict[str, list[str]]:
    from ..supervisor import build_procs
    return build_procs({"DISCORD_BOT_TOKEN": "x", "LUNA_VOICE": "1", "LUNA_REMOTE": "1"}, py="python")


_PROC_NOTES = {
    "tools": ("luna_tools", "chat, HTTP + MCP tools, hooks, dashboard; the face of Luna"),
    "scheduler": (None, "brief, journal, evals, queue, red team, model doc, backups, reminders"),
    "telegram": (None, "the Telegram channel; approvals are typed here (`yes <id>`)"),
    "discord": (None, "the Discord channel (DISCORD_BOT_TOKEN)"),
    "collector": (None, "EDGAR, FRED and price pulls into the point-in-time store"),
    "valuation": ("valuation", "DCF and screens from the store"),
    "quant": ("quant", "the Trader: proposes, never executes"),
    "risk": ("risk", "the Risk Officer: the only process that holds broker keys; loopback only"),
    "property": ("property", "DFW property signals"),
    "deals": ("deals", "flip / rental math"),
    "code": ("code", "the Code desk: Claude Code in a sandbox worktree"),
    "voice": ("voice", "voice front-end, Tier 0 only (LUNA_VOICE=1)"),
    "remote": ("remote", "remote MCP face, Tier 0 only, behind a tunnel (LUNA_REMOTE=1)"),
}


def _port_for(key: str | None) -> str:
    if not key:
        return "—"
    return str(getattr(PORTS, key, "—"))


def _tools_table() -> list[str]:
    from ..tools import server, voice
    rows = ["| tool | by voice / remote | what it does |", "|---|---|---|"]
    for t in sorted(server.describe(), key=lambda d: d["name"]):
        tier = "read (Tier 0)" if t["name"] in voice.READ_ONLY_TOOLS else "write (chat/Telegram only)"
        if t["name"] == "quant_halt":
            tier = "Tier 2: halt, gated"
        if t["name"] in ("code_apply",):
            tier = "Tier 2: needs `yes <id>`"
        desc = (t["description"] or "").split(". ")[0].strip()
        rows.append(f"| `{t['name']}` | {tier} | {desc[:110]} |")
    return rows


def _jobs_table() -> list[str]:
    from ..tools import scheduler
    try:
        s = scheduler.build()
        jobs = s.get_jobs()
    except Exception as e:  # noqa: BLE001
        return [f"(scheduler table unavailable: {e})"]
    rows = ["| job | when (local) |", "|---|---|"]
    for j in jobs:
        rows.append(f"| {j.name} | {str(j.trigger)} |")
    try:
        s.shutdown(wait=False)
    except Exception:  # noqa: BLE001
        pass
    return rows


def _env_switches() -> list[str]:
    p = REPO_ROOT / ".env.example"
    if not p.exists():
        return ["(.env.example missing)"]
    rows, note = ["| variable | note |", "|---|---|"], ""
    for line in p.read_text(encoding="utf-8").replace("\r\n", "\n").splitlines():
        if line.startswith("#"):
            note = line.lstrip("# -").strip()
            continue
        m = re.match(r"([A-Z0-9_]+)=", line)
        if m:
            rows.append(f"| `{m.group(1)}` | {note[:120]} |")
    return rows


def _scripts_table() -> list[str]:
    rows = ["| script | purpose |", "|---|---|"]
    for p in sorted((REPO_ROOT / "scripts").glob("*")):
        if p.suffix not in (".py", ".cmd", ".sh", ".ps1") or p.name.startswith("_"):
            continue
        purpose = ""
        try:
            for line in p.read_text(encoding="utf-8", errors="ignore").splitlines()[:6]:
                t = line.strip().lstrip('"#@remREM').strip().strip('"')
                if t and not t.lower().startswith(("echo off", "!/", "usr/bin", "from __future__", "import", "cd /d", "set ")):
                    purpose = t
                    break
        except OSError:
            pass
        rows.append(f"| `{p.name}` | {purpose[:120]} |")
    return rows


def _when_red() -> list[str]:
    return [
        "| symptom | first move |",
        "|---|---|",
        "| a service is **stale** or **error** in `where_are_we` | `python scripts/doctor.py`; then `scripts\\restart_quiet.cmd`. Health files are in `data/health/`; the process log is `data/logs/proc_<name>.log`. |",
        "| chat replies say the local model is parked | C: is under the disk guard. Free space (the doctor names the biggest offenders), restart. |",
        "| chat replies are slow (>30 s) | Ollama is on CPU. Check `OLLAMA_MODEL` in `.env` against `docs/MODELS.md`; a 7B model needs 16 GB free RAM. |",
        "| `API cap reached` in a reply or the brief | `config/limits.yaml` → `api_cost_cap_usd_month`. Only `scripts/sign_limits.py` run by a person may change it. |",
        "| a Tier 2 action is waiting | `gate_pending` lists it; type `yes <id>` in Telegram within 30 minutes or it expires. Nothing runs without that. |",
        "| the Risk Officer halted | `quant_status` says why. Halts clear only by a human: `scripts/sign_limits.py` re-signs and `quant_halt` is logged. |",
        "| evals or red team report a regression | `eval_status` / the record in `data/records/`. Do not restart around it: the failing case names the rule that broke. |",
        "| Code desk task `blocked` | Claude Code touched the trading boundary; the diff was discarded. Reword the task; the blocklist is not negotiable. |",
        "| backup stale | `python scripts/backup.py`; the scheduler runs it at 03:30. Archives are in `data/backups/`. |",
    ]


def build_operator_manual() -> str:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    procs = _procs()
    lines = [
        "# Luna operator manual",
        "",
        f"Generated {now} by `luna/skills/handoff.py` from the live process table, tool registry, scheduler and",
        "voice allowlist. Regenerate with `operator_manual` (a Luna tool) or `python -m luna.skills.handoff`.",
        "This is the document for whoever runs Luna next. It does not explain the design; `docs/BLUEPRINT.md` does.",
        "",
        "## 1. What runs",
        "",
        "Everything starts under one supervisor: `python scripts/start_all.py` (Windows) or the systemd units in `deploy/`.",
        "The supervisor restarts a crashed process with backoff and writes `data/logs/proc_<name>.log`.",
        "",
        "| process | port | role |",
        "|---|---|---|",
    ]
    for name, cmd in procs.items():
        pk, note = _PROC_NOTES.get(name, (None, ""))
        lines.append(f"| `{name}` | {_port_for(pk)} | {note} — `{' '.join(cmd[1:])}` |")
    lines += [
        "",
        "Every port binds to 127.0.0.1. The Risk Officer (`risk`) is the only process that can construct a broker,",
        "and only because `risk_api.main()` sets `LUNA_ROLE=risk`. Nothing else can trade; there is no tool for it.",
        "",
        "## 2. Rules a successor must not relax",
        "",
        "Copied from `CLAUDE.md`, which is the source:",
        "",
    ]
    cl = (REPO_ROOT / "CLAUDE.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    m = re.search(r"## Rules that are not negotiable\n(.*?)\n## ", cl, re.S)
    if m:
        lines += [ln for ln in m.group(1).strip().splitlines()]
    lines += ["", "## 3. Tiers", "",
              "| tier | meaning | who may start it |", "|---|---|---|",
              "| 0 | read: status, brief, quotes, calendar, journal reads | anyone on any channel, including voice and the remote face |",
              "| 1 | write to Luna's own files: tasks, notes, journal, drafts, records, delegated work, Code desk tasks | chat (Telegram, Discord, web); never voice |",
              "| 2 | consequential: halt the book, apply a Code desk diff to the real repo | asked by Luna, confirmed by a person (`yes <id>` in Telegram, 30 min) |",
              "| 3 | money, limits, broker keys, sending to other people | never by Luna; refused and audited |",
              "", "## 4. Tools", "",
              "`read` tools answer by voice and over the remote face. `write` tools need a typed channel. Source: `luna/tools/server.py`, `luna/tools/voice.py`.", ""]
    lines += _tools_table()
    lines += ["", "## 5. Scheduled jobs", "", "Source: `luna/tools/scheduler.py`. Times are local (`TZ_LOCAL`).", ""]
    lines += _jobs_table()
    lines += ["", "## 6. Switches (.env)", "", "Secrets never leave `.env`; `.env.example` documents every key. Source: `.env.example`.", ""]
    lines += _env_switches()
    lines += ["", "## 7. Scripts", "", "Double-click `.cmd` files on Windows; each writes its result to `data/logs/<name>.txt`.", ""]
    lines += _scripts_table()
    lines += ["", "## 8. When something is red", ""]
    lines += _when_red()
    lines += ["", "## 9. Where things are", "",
              "| what | where |", "|---|---|",
              "| point-in-time store (parquet) | `data/store/` |",
              "| health, one JSON per service | `data/health/` |",
              "| audit trail (every tool call, refusal, approval) | `data/audit.sqlite` |",
              "| glass-box records: backtests, red team, evals, delegated tasks, Code desk runs | `data/records/<kind>_<id>.json` |",
              "| journals, knowledge base, research memos | `data/journals/`, `data/knowledge/`, `data/research/` |",
              "| model document (regenerated Sundays) | `data/research/model_doc.md` |",
              "| this manual and weekly handoffs | `data/handoff/` |",
              "| the signed limits | `config/limits.yaml` (hash-checked on every load) |",
              "| how Luna judges delegated work | `config/calibration.md` (prose; edit freely) |",
              ""]
    return "\n".join(lines)


def operator_manual() -> dict:
    """Write the operator manual (what runs, tiers, every tool and job, switches, what to do when something is red) to data/handoff/OPERATOR_MANUAL.md from the live registries. Returns {path, tools, jobs}."""
    md = build_operator_manual()
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    p = HANDOFF_DIR / "OPERATOR_MANUAL.md"
    p.write_text(md, encoding="utf-8")
    from ..tools import server
    return {"path": str(p), "tools": len(server.SKILLS), "bytes": len(md)}


# ---- weekly handoff -------------------------------------------------------------------

def _audit_rows(since: str) -> list[tuple]:
    if not PATHS.audit_db.exists():
        return []
    con = sqlite3.connect(PATHS.audit_db)
    try:
        return con.execute("SELECT ts, actor, tier, action, outcome FROM audit WHERE ts>=? ORDER BY id", (since,)).fetchall()
    finally:
        con.close()


def _pending_rows(since: str) -> list[tuple]:
    if not PATHS.audit_db.exists():
        return []
    con = sqlite3.connect(PATHS.audit_db)
    try:
        return con.execute("SELECT id, created, tier, action, status FROM pending WHERE created>=? ORDER BY created", (since,)).fetchall()
    finally:
        con.close()


def _records_since(since_dt: datetime) -> Counter:
    c: Counter = Counter()
    for p in PATHS.records.glob("*.json"):
        try:
            if datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc) >= since_dt:
                c[p.name.split("_")[0]] += 1
        except OSError:
            continue
    return c


def _health_incidents(since_dt: datetime) -> list[str]:
    """Services whose health file shows an error, or whose last heartbeat is older than the window start."""
    out = []
    for p in sorted(PATHS.health.glob("*.json")):
        if p.name.startswith("_"):
            continue
        try:
            h = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        hb = h.get("heartbeat")
        if h.get("error"):
            out.append(f"`{p.stem}`: error — {str(h['error'])[:100]} (last heartbeat {hb or '—'})")
        elif hb:
            try:
                age_h = (datetime.now(timezone.utc) - datetime.fromisoformat(hb)).total_seconds() / 3600
                if age_h > 1:
                    out.append(f"`{p.stem}`: silent for {age_h:.0f} h (last heartbeat {hb})")
            except ValueError:
                pass
    return out


def build_handoff(days: int = 7) -> tuple[str, dict]:
    now = datetime.now(timezone.utc)
    since_dt = now - timedelta(days=days)
    since = since_dt.isoformat(timespec="seconds")
    rows = _audit_rows(since)
    facts: dict = {"days": days, "audit_rows": len(rows)}
    by_actor = Counter(r[1] for r in rows)
    by_tier = Counter(r[2] for r in rows)
    refusals = [r for r in rows if str(r[4]).startswith("refused")]
    tools = Counter(r[3] for r in rows if r[2] < 3 and not str(r[4]).startswith("refused"))
    pend = _pending_rows(since)
    recs = _records_since(since_dt)
    incidents = _health_incidents(since_dt)
    facts.update({"refusals": len(refusals), "approvals": Counter(p[4] for p in pend), "records": dict(recs)})

    from ..core import llm
    try:
        ok, mtd, cap = llm.under_cap()
        spend = f"${mtd:.2f} of ${cap:.0f} this month" + ("" if ok else " — CAP REACHED")
    except Exception:  # noqa: BLE001
        spend = "—"
    from .evals import eval_line
    from . import followups
    try:
        due = followups.due_followups()
    except Exception:  # noqa: BLE001
        due = []

    L = [f"# Luna handoff — {days} days to {today().isoformat()}", "",
         f"Generated {now.isoformat(timespec='seconds')} by `luna/skills/handoff.py`. Sources: `data/audit.sqlite`, "
         f"`data/records/`, `data/health/`, `data/llm_spend.sqlite`. No model wrote any of this.", "",
         "## What happened", "",
         f"- {len(rows)} audited actions by {len(by_actor)} actor(s): " + ", ".join(f"{a} {n}" for a, n in by_actor.most_common(6)) + ".",
         f"- By tier: " + ", ".join(f"tier {t} ×{n}" for t, n in sorted(by_tier.items())) + ".",
         f"- {len(refusals)} refusal(s) before any model saw the request" + (": " + ", ".join(Counter(r[3] for r in refusals).keys()) if refusals else "") + ".",
         f"- Approvals asked: {len(pend)}" + (" (" + ", ".join(f"{s} {n}" for s, n in facts['approvals'].items()) + ")" if pend else "") + ".",
         f"- Records written: " + (", ".join(f"{k} {n}" for k, n in recs.most_common()) or "none") + ".",
         f"- Model spend: {spend}.",
         f"- {eval_line() or 'Evals: no record this period.'}",
         ""]
    L += ["## Most used tools", ""]
    L += [f"- `{t}` ×{n}" for t, n in tools.most_common(10)] or ["- none"]
    L += ["", "## Services", ""]
    L += [f"- {i}" for i in incidents] or ["- every service heartbeat is current and error-free"]
    L += ["", "## Open", ""]
    L += [f"- follow-up due: {d.get('what') or d.get('text') or d}" for d in (due or [])[:8]] or ["- no follow-ups due"]
    waiting = [p for p in pend if p[4] == "pending"]
    L += [f"- approval waiting: `{p[0]}` {p[3]} (tier {p[2]})" for p in waiting]
    L += ["", "## For whoever picks this up", "",
          "- Start with `where_are_we` (or `python scripts/doctor.py`). Red services are in `data/logs/proc_<name>.log`.",
          "- The rules are in `CLAUDE.md`; the manual is `data/handoff/OPERATOR_MANUAL.md`.",
          "- Nothing here trades or pays. If a request needs that, it is not Luna's; it is yours.", ""]
    return "\n".join(L), facts


def handoff_report(days: int = 7) -> dict:
    """Write the weekly handoff (what Luna did, refusals, approvals, spend, evals, red services, open items) to data/handoff/handoff_<date>.md. Returns {path, text, facts}."""
    days = max(1, min(int(days or 7), 90))
    md, facts = build_handoff(days)
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    p = HANDOFF_DIR / f"handoff_{today().isoformat()}.md"
    p.write_text(md, encoding="utf-8")
    return {"path": str(p), "text": md, "facts": facts}


def weekly_handoff() -> str:
    """Scheduler entry: the Sunday handoff, returned as text for delivery."""
    return handoff_report(7)["text"]


if __name__ == "__main__":
    print(operator_manual())
    print(handoff_report()["path"])
