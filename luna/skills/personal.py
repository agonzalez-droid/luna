"""Personal state Luna keeps for Andres: facts, to-dos, deadlines, reminders.

Everything is a small human-editable file under data/ so he can fix it by hand:
  facts.yaml        remember / recall / forget    -> also injected into every chat turn (see agent.turn_context)
  tasks.yaml        add_task / list_tasks / done_task  (same file the morning brief reads)
  deadlines.yaml    add_deadline                   (same file the brief's calendar section reads)
  reminders.yaml    remind_me                      -> the scheduler pushes each one at its time
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

import yaml

from ..core.config import PATHS, TZ_LOCAL
from ._common import read_yaml_list

FACTS = PATHS.data / "facts.yaml"
TASKS = PATHS.data / "tasks.yaml"
DEADLINES = PATHS.data / "deadlines.yaml"
REMINDERS = PATHS.data / "reminders.yaml"


def _write(path, items: list[dict]) -> None:
    path.write_text(yaml.safe_dump(items, sort_keys=False, allow_unicode=True))


def _now() -> datetime:
    return datetime.now(TZ_LOCAL)


# ---- facts ------------------------------------------------------------------------

def remember(fact: str) -> dict:
    """Store a durable fact about Andres or his world ("my advisor is Dr. King"). Say it back in his words."""
    items = read_yaml_list(FACTS)
    fact = fact.strip().rstrip(".")
    if any(i.get("fact", "").lower() == fact.lower() for i in items):
        return {"stored": False, "reason": "already known", "fact": fact}
    items.append({"fact": fact, "added": _now().date().isoformat()})
    _write(FACTS, items)
    return {"stored": True, "fact": fact, "count": len(items)}


def recall(query: str = "") -> list[dict]:
    """Facts Luna has been told to remember, optionally filtered by a word. Empty query returns all."""
    items = read_yaml_list(FACTS)
    q = query.strip().lower()
    return [i for i in items if not q or q in i.get("fact", "").lower()]


def forget(query: str) -> dict:
    """Delete remembered facts containing the words given."""
    items = read_yaml_list(FACTS)
    q = query.strip().lower()
    keep = [i for i in items if q not in i.get("fact", "").lower()]
    _write(FACTS, keep)
    return {"removed": len(items) - len(keep)}


def facts_block(limit_chars: int = 1200) -> str:
    """Compact one-line list for the chat context. Newest last; trimmed to a budget."""
    items = read_yaml_list(FACTS)
    if not items:
        return ""
    lines = [f"- {i.get('fact')}" for i in items]
    text = "\n".join(lines)
    while len(text) > limit_chars and len(lines) > 1:
        lines.pop(0)
        text = "\n".join(lines)
    return "Known facts:\n" + text


# ---- tasks ------------------------------------------------------------------------

def add_task(title: str, priority: int = 2, due: str = "") -> dict:
    """Add a to-do. priority 1 (top) to 3; due optional YYYY-MM-DD. Shows in the morning brief."""
    items = read_yaml_list(TASKS)
    t = {"title": title.strip(), "priority": max(1, min(int(priority), 3)), "done": False}
    if due:
        t["due"] = due
    items.append(t)
    _write(TASKS, items)
    return {"added": t, "open": sum(1 for i in items if not i.get("done"))}


def list_tasks(include_done: bool = False) -> list[dict]:
    """Open to-dos, top priority first."""
    items = read_yaml_list(TASKS)
    out = [dict(i, n=n + 1) for n, i in enumerate(items) if include_done or not i.get("done")]
    return sorted(out, key=lambda i: (i.get("priority", 2), i.get("due", "9999")))


def done_task(title: str) -> dict:
    """Mark a to-do done by (part of) its title."""
    items = read_yaml_list(TASKS)
    q = title.strip().lower()
    hit = next((i for i in items if not i.get("done") and q in i.get("title", "").lower()), None)
    if not hit:
        return {"done": False, "reason": f"no open task matching '{title}'"}
    hit["done"] = True
    hit["done_on"] = _now().date().isoformat()
    _write(TASKS, items)
    return {"done": True, "title": hit["title"]}


# ---- deadlines ----------------------------------------------------------------------

def add_deadline(title: str, due: str) -> dict:
    """Add a deadline (YYYY-MM-DD or YYYY-MM-DD HH:MM). The brief shows the next 7 days."""
    items = read_yaml_list(DEADLINES)
    items.append({"title": title.strip(), "due": due.strip()})
    _write(DEADLINES, items)
    return {"added": items[-1], "count": len(items)}


# ---- reminders ----------------------------------------------------------------------

_REL = re.compile(r"^\s*in\s+(\d+)\s*(m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days)\s*$", re.I)


def _parse_when(when: str) -> datetime | None:
    s = when.strip().lower()
    m = _REL.match(s)
    if m:
        n, u = int(m.group(1)), m.group(2)[0]
        return _now() + timedelta(minutes=n if u == "m" else n * 60 if u == "h" else n * 1440)
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            d = datetime.strptime(when.strip(), fmt)
            if fmt == "%Y-%m-%d":
                d = d.replace(hour=9)
            return d.replace(tzinfo=TZ_LOCAL)
        except ValueError:
            continue
    tm = re.match(r"^(?:today\s+|tomorrow\s+)?(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$", s)
    if tm:
        h, mi, ap = int(tm.group(1)), int(tm.group(2) or 0), tm.group(3)
        if ap == "pm" and h < 12:
            h += 12
        if ap == "am" and h == 12:
            h = 0
        d = _now().replace(hour=h, minute=mi, second=0, microsecond=0)
        if s.startswith("tomorrow") or d <= _now():
            d += timedelta(days=1)
        return d
    return None


def remind_me(text: str, when: str) -> dict:
    """Push a reminder to Andres at a time. when: 'in 20 min', 'in 2 hours', 'tomorrow 8am', '2026-11-03 09:00'."""
    at = _parse_when(when)
    if at is None:
        return {"error": f"can't read time '{when}'; try 'in 30 min', 'tomorrow 8am', or 2026-11-03 09:00"}
    items = read_yaml_list(REMINDERS)
    items.append({"text": text.strip(), "at": at.isoformat(timespec="minutes"), "sent": False})
    _write(REMINDERS, items)
    return {"set": True, "text": text.strip(), "at": at.strftime("%a %Y-%m-%d %H:%M")}


def list_reminders() -> list[dict]:
    """Reminders not yet sent, soonest first."""
    items = [i for i in read_yaml_list(REMINDERS) if not i.get("sent")]
    return sorted(items, key=lambda i: i.get("at", ""))


def due_reminders(send) -> int:
    """Scheduler hook: push every reminder whose time has come. Returns how many went out."""
    items = read_yaml_list(REMINDERS)
    n, now = 0, _now()
    for i in items:
        if i.get("sent"):
            continue
        try:
            at = datetime.fromisoformat(i["at"])
        except (KeyError, ValueError):
            i["sent"] = True
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=TZ_LOCAL)
        if at <= now:
            send(f"Reminder: {i.get('text')}")
            i["sent"] = True
            i["sent_at"] = now.isoformat(timespec="minutes")
            n += 1
    if n:
        _write(REMINDERS, [i for i in items if not i.get("sent")] + [i for i in items if i.get("sent")][-50:])
    return n
