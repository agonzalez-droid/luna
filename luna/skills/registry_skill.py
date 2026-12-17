"""Hypothesis registry skill (Tier 1).

Writes straight to the SQLite file at PATHS.registry_db so it works whether or
not the quant service's own registry module is loaded. The quant side reads the
same table; the schema below is the contract.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import date, timedelta

from ..core.audit import Gate
from ..core.config import PATHS
from ._common import utc_iso

COLS = ["id", "created", "name", "claim", "horizon_days", "test_stat_min", "oos_start", "oos_end",
        "decision_rule", "status", "result_json", "notes"]


def _conn() -> sqlite3.Connection:
    con = sqlite3.connect(PATHS.registry_db)
    con.execute("""CREATE TABLE IF NOT EXISTS hypotheses (
        id INTEGER PRIMARY KEY, created TEXT, name TEXT, claim TEXT, horizon_days INTEGER,
        test_stat_min REAL, oos_start TEXT, oos_end TEXT, decision_rule TEXT,
        status TEXT, result_json TEXT, notes TEXT)""")
    return con


def log_hypothesis(name: str, claim: str, horizon_days: int, test_stat_min: float = 2.0,
                   decision_rule: str = "") -> dict:
    """Pre-register a hypothesis: what it predicts, over what horizon, the minimum test statistic, and the decision rule. Status starts 'registered'. Tier 1, logged."""
    oos_start = date.today().isoformat()
    oos_end = (date.today() + timedelta(days=int(horizon_days))).isoformat()
    rule = decision_rule or f"pass if t-stat >= {test_stat_min} out of sample; else graveyard"
    with closing(_conn()) as con, con:
        cur = con.execute(
            "INSERT INTO hypotheses (created,name,claim,horizon_days,test_stat_min,oos_start,oos_end,"
            "decision_rule,status,result_json,notes) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (utc_iso(), name, claim, int(horizon_days), float(test_stat_min), oos_start, oos_end,
             rule, "registered", None, ""))
        hid = cur.lastrowid
    Gate().check(1, "log_hypothesis", {"id": hid, "name": name})
    return {"id": hid, "name": name, "status": "registered", "oos_start": oos_start, "oos_end": oos_end}


def list_hypotheses(status: str | None = None) -> list[dict]:
    """List registered hypotheses, optionally filtered by status (registered, testing, passed, failed)."""
    if not PATHS.registry_db.exists():
        return []
    with closing(_conn()) as con, con:
        if status:
            rows = con.execute("SELECT * FROM hypotheses WHERE status=? ORDER BY id DESC", (status,)).fetchall()
        else:
            rows = con.execute("SELECT * FROM hypotheses ORDER BY id DESC").fetchall()
    out = []
    for r in rows:
        d = dict(zip(COLS, r))
        if d.get("result_json"):
            try:
                d["result"] = json.loads(d["result_json"])
            except json.JSONDecodeError:
                pass
        out.append(d)
    return out


def counts_by_status() -> dict[str, int]:
    """Registry counts by status."""
    if not PATHS.registry_db.exists():
        return {}
    with closing(_conn()) as con, con:
        rows = con.execute("SELECT status, count(*) FROM hypotheses GROUP BY status").fetchall()
    return {s or "unknown": n for s, n in rows}
