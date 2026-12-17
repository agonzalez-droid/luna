"""Follow-up tracker: who you owe or are waiting on, nudged after N days of silence."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date, timedelta

from ..core.config import PATHS
from ._common import utc_iso

_COLS = ["id", "person", "about", "created", "nudge_after_days", "due", "resolved"]


def _db() -> sqlite3.Connection:
    con = sqlite3.connect(PATHS.data / "followups.sqlite")
    con.execute("""CREATE TABLE IF NOT EXISTS followups (
        id INTEGER PRIMARY KEY, person TEXT, about TEXT, created TEXT,
        nudge_after_days INT, due TEXT, resolved TEXT)""")
    return con


def add_followup(person: str, about: str, nudge_after_days: int = 5) -> dict:
    """Track a promised email or call. Luna nudges after nudge_after_days of silence."""
    due = (date.today() + timedelta(days=int(nudge_after_days))).isoformat()
    with closing(_db()) as con, con:
        fid = con.execute("INSERT INTO followups (person, about, created, nudge_after_days, due) VALUES (?,?,?,?,?)",
                          (person, about, utc_iso(), int(nudge_after_days), due)).lastrowid
    return {"id": fid, "person": person, "about": about, "due": due}


def due_followups() -> list[dict]:
    """Unresolved follow-ups whose nudge date has arrived."""
    if not (PATHS.data / "followups.sqlite").exists():
        return []
    with closing(_db()) as con, con:
        rows = con.execute("SELECT * FROM followups WHERE resolved IS NULL AND due <= ? ORDER BY due",
                           (date.today().isoformat(),)).fetchall()
    return [dict(zip(_COLS, r)) for r in rows]


def open_followups() -> list[dict]:
    if not (PATHS.data / "followups.sqlite").exists():
        return []
    with closing(_db()) as con, con:
        rows = con.execute("SELECT * FROM followups WHERE resolved IS NULL ORDER BY due").fetchall()
    return [dict(zip(_COLS, r)) for r in rows]


def resolve(id: int) -> bool:
    """Mark a follow-up done."""
    with closing(_db()) as con, con:
        n = con.execute("UPDATE followups SET resolved=? WHERE id=? AND resolved IS NULL", (utc_iso(), int(id))).rowcount
    return n > 0
