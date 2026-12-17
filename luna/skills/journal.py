"""Project journals: one append-only markdown file per project under PATHS.journals.

Entries are '## YYYY-MM-DD HH:MM' headings followed by text. That is the whole
format, so anything can read it.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from pathlib import Path

from ..core.audit import Gate
from ..core.config import PATHS
from ..core.logging import read_all_health
from ._common import age_seconds, human_age, now_local, slugify

_HEAD = re.compile(r"^## (\d{4}-\d{2}-\d{2})(?: (\d{2}:\d{2}))?\s*$", re.M)


def _path(project: str) -> Path:
    PATHS.journals.mkdir(parents=True, exist_ok=True)
    return PATHS.journals / f"{slugify(project)}.md"


def write_journal(project: str, text: str) -> str:
    """Append a dated entry to a project's journal. Tier 1, logged. Returns the file path."""
    p = _path(project)
    if not p.exists():
        p.write_text(f"# {project}\n\n")
    with p.open("a") as f:
        f.write(f"## {now_local().strftime('%Y-%m-%d %H:%M')}\n{text.strip()}\n\n")
    Gate().check(1, "write_journal", {"project": project, "chars": len(text)})
    return str(p)


def read_journal(project: str, days: int = 7) -> str:
    """Return journal entries for a project from the last N days (empty string if none)."""
    p = _path(project)
    if not p.exists():
        return ""
    text = p.read_text()
    cutoff = date.today() - timedelta(days=days)
    heads = list(_HEAD.finditer(text))
    parts = []
    for i, m in enumerate(heads):
        d = date.fromisoformat(m.group(1))
        if d >= cutoff:
            end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
            parts.append(text[m.start():end].rstrip())
    return "\n\n".join(parts)


def projects() -> list[str]:
    return sorted(p.stem for p in PATHS.journals.glob("*.md"))


def last_journal_date() -> str | None:
    """Most recent entry date across all journals."""
    latest = None
    for p in PATHS.journals.glob("*.md"):
        for m in _HEAD.finditer(p.read_text()):
            latest = max(latest or m.group(1), m.group(1))
    return latest


def _records_today() -> list[str]:
    start = datetime.combine(date.today(), datetime.min.time()).timestamp()
    return sorted(p.name for p in PATHS.records.glob("*.json") if p.stat().st_mtime >= start)


def nightly_journal(summaries: dict[str, str] | None = None) -> dict[str, str]:
    """Nightly: write one entry per project from health files, today's glass-box records, and any summaries passed in. Returns {project: entry}."""
    summaries = dict(summaries or {})
    entries: dict[str, list[str]] = {}
    for h in read_all_health():
        name = h.get("service", "unknown")
        age = human_age(age_seconds(h.get("last_success")))
        line = f"health: error '{str(h['error'])[:80]}'" if h.get("error") else f"health: ok, last success {age} ago"
        entries.setdefault(name, []).append(line)
    recs = _records_today()
    if recs:
        entries.setdefault("quant", []).append(f"records today ({len(recs)}): " + ", ".join(recs[:10]))
    for project, text in summaries.items():
        entries.setdefault(project, []).append(text.strip())
    if not entries:
        entries["luna"] = ["quiet day: no health files, no records, nothing passed in"]
    out = {}
    for project, lines in entries.items():
        body = "\n".join(f"- {l}" for l in lines)
        write_journal(project, body)
        out[project] = body
    return out
