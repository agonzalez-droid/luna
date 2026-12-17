"""Hypothesis registry (Section 8.6).

Pre-register, then test. A sleeve or signal is live only when its hypothesis
row says status == 'pass'. Failures go to the graveyard with their result so
nobody retests them by accident.

Status lifecycle:  pending -> pass | fail ;  pass -> graveyard (retire)
`record_result` is what the backtest calls. `promote`/`retire` are the human
overrides (Tier 3: a new sleeve needs a registry pass *and* sign-off).
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .common import new_id, now_iso, paths

STATUSES = ("pending", "pass", "fail", "graveyard")


def _conn(db: Path | None = None) -> sqlite3.Connection:
    con = sqlite3.connect(db or paths().registry_db)
    con.execute("""CREATE TABLE IF NOT EXISTS hypotheses (
        id TEXT PRIMARY KEY, created TEXT, name TEXT, claim TEXT, horizon_days INTEGER,
        test_stat_min REAL, oos_start TEXT, oos_end TEXT, decision_rule TEXT,
        status TEXT, result_json TEXT, notes TEXT)""")
    return con


def _row(r) -> dict:
    d = dict(zip(["id", "created", "name", "claim", "horizon_days", "test_stat_min", "oos_start",
                  "oos_end", "decision_rule", "status", "result_json", "notes"], r))
    d["result"] = json.loads(d.pop("result_json")) if d.get("result_json") else None
    return d


def register(name: str, claim: str, horizon_days: int, test_stat_min: float, oos_start: str,
             oos_end: str, decision_rule: str, notes: str = "", *, db: Path | None = None) -> str:
    """Create a pending hypothesis. Returns its id."""
    hid = new_id("h_")
    with closing(_conn(db)) as con, con:
        con.execute("INSERT INTO hypotheses VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (hid, now_iso(), name, claim, int(horizon_days), float(test_stat_min), oos_start, oos_end,
                     decision_rule, "pending", None, notes))
    return hid


def get(hid: str, *, db: Path | None = None) -> dict | None:
    with closing(_conn(db)) as con, con:
        r = con.execute("SELECT * FROM hypotheses WHERE id=?", (hid,)).fetchone()
    return _row(r) if r else None


def list_(status: str | None = None, *, name: str | None = None, db: Path | None = None) -> list[dict]:
    sql, args = "SELECT * FROM hypotheses", []
    where = []
    if status:
        where.append("status=?"); args.append(status)
    if name:
        where.append("name=?"); args.append(name)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created DESC"
    with closing(_conn(db)) as con, con:
        rows = con.execute(sql, args).fetchall()
    return [_row(r) for r in rows]


def record_result(hid: str, stats: dict, passed: bool, *, db: Path | None = None) -> dict:
    """Attach an out-of-sample result. A failed test is final: it goes to the graveyard."""
    h = get(hid, db=db)
    if h is None:
        raise KeyError(f"no hypothesis '{hid}'. Ids look like h_YYYYMMDDTHHMMSS_xxxxxx; run `registry list`.")
    if h["status"] == "graveyard":
        raise ValueError(f"{hid} is in the graveyard; it is not retested")
    status = "pass" if passed else "fail"
    with closing(_conn(db)) as con, con:
        con.execute("UPDATE hypotheses SET status=?, result_json=? WHERE id=?",
                    (status, json.dumps({**stats, "recorded": now_iso()}, default=str), hid))
    return get(hid, db=db)


def promote(hid: str, note: str = "", *, db: Path | None = None) -> dict:
    """Human override to 'pass'. Logged in notes so the override is visible."""
    return _set_status(hid, "pass", f"promoted: {note}", db)


def retire(hid: str, note: str = "", *, db: Path | None = None) -> dict:
    """Send to the graveyard. Permanent."""
    return _set_status(hid, "graveyard", f"retired: {note}", db)


def fail(hid: str, note: str = "", *, db: Path | None = None) -> dict:
    return _set_status(hid, "fail", f"failed: {note}", db)


def _set_status(hid: str, status: str, note: str, db) -> dict:
    h = get(hid, db=db)
    if h is None:
        raise KeyError(f"no hypothesis '{hid}'. Ids look like h_YYYYMMDDTHHMMSS_xxxxxx; run `registry list`.")
    notes = (h.get("notes") or "")
    notes = (notes + "\n" if notes else "") + f"{now_iso()} {note}".rstrip()
    with closing(_conn(db)) as con, con:
        con.execute("UPDATE hypotheses SET status=?, notes=? WHERE id=?", (status, notes, hid))
    return get(hid, db=db)


def sleeve_is_live(sleeve: str, *, db: Path | None = None) -> bool:
    """A sleeve is live only if some hypothesis with its name has status 'pass'."""
    return any(h["status"] == "pass" for h in list_(name=sleeve, db=db))


def live_sleeves(candidates: list[str], *, db: Path | None = None) -> list[str]:
    return [s for s in candidates if sleeve_is_live(s, db=db)]
