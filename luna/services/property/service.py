"""Property Intel service (Blueprint 6.4): the existing DFW pipeline, wrapped read-only.

The pipeline itself lives outside this repo (Projects/tarrant-backtest on the
laptop: a SQLite `backtest.db` with one row per parcel, stacked distress
signals, and outcome columns). Nothing here writes to it, and nothing here
knows its exact schema: the table and the signal columns are discovered at
request time from sqlite_master / PRAGMA table_info, so a renamed column in
the pipeline degrades the answer instead of crashing the service.

Luna gets three verbs: status, search, explain. Outreach to owners or agents
is Tier 2 and is not built here, on purpose.

    python -m luna.services.property.service --serve     # FastAPI on PORTS.property
    PROPERTY_DB=/path/to/backtest.db                      # default ~/Projects/tarrant-backtest/backtest.db
"""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query

from luna.core import ENV, PORTS, Health, get_logger

SERVICE = "property"
log = get_logger(SERVICE)
health = Health(SERVICE)

DEFAULT_DB = Path.home() / "Projects" / "tarrant-backtest" / "backtest.db"
OUTCOME_HINTS = ("sold_conventional", "foreclosed", "outcome")


def db_path() -> Path:
    """Read the env var per call so a running service follows a changed .env on restart, and tests can repoint it."""
    return Path(os.environ.get("PROPERTY_DB", "") or DEFAULT_DB).expanduser()


def _q(ident: str) -> str:
    """Quote an identifier discovered from the database. Never interpolate user input through this."""
    return '"' + ident.replace('"', '""') + '"'


def _connect(path: Path) -> sqlite3.Connection:
    # mode=ro at the driver level: the pipeline's DB cannot be changed from here even by a bug.
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _tables(con: sqlite3.Connection) -> list[str]:
    rows = con.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%'").fetchall()
    return [r[0] for r in rows]


def _spine_table(con: sqlite3.Connection) -> str | None:
    names = _tables(con)
    for hint in ("spine", "parcel"):
        hits = [n for n in names if hint in n.lower()]
        if hits:
            return sorted(hits, key=len)[0]
    return names[0] if names else None


def _columns(con: sqlite3.Connection, table: str) -> list[tuple[str, str]]:
    return [(r[1], (r[2] or "").upper()) for r in con.execute(f"PRAGMA table_info({_q(table)})").fetchall()]


def _is_intlike(decl: str) -> bool:
    return decl == "" or "INT" in decl or "BOOL" in decl


# tarrant-backtest stores each distress signal as the date it was observed (tax_delinquent_date,
# pre_foreclosure_date, ...): non-null means "fired". Outcome dates (sold_*, foreclosed_*) are results,
# not signals, and stay out.
DATE_SIGNAL_HINTS = ("delinquen", "foreclosure", "violation", "probate", "vacant", "lien", "distress", "bankrupt", "divorce", "tax_sale")


def _signal_columns(cols: list[tuple[str, str]]) -> list[str]:
    out = []
    for name, decl in cols:
        n = name.lower()
        if any(h in n for h in OUTCOME_HINTS) or n.startswith("sold"):
            continue
        if _is_intlike(decl) and (n.startswith("sig_") or "signal" in n or "flag" in n):
            out.append(name)
        elif n.endswith("_date") and any(h in n for h in DATE_SIGNAL_HINTS):
            out.append(name)
    return out


def _fired(col: str, decl: str) -> str:
    """SQL 0/1 for whether a signal column fired, whatever its storage type."""
    if decl == "TEXT" or col.lower().endswith("_date"):
        return f"(CASE WHEN {_q(col)} IS NOT NULL AND {_q(col)} <> '' THEN 1 ELSE 0 END)"
    return f"COALESCE({_q(col)}, 0)"


def _id_column(cols: list[tuple[str, str]]) -> str | None:
    names = [c for c, _ in cols]
    lower = {c.lower(): c for c in names}
    for cand in ("parcel_id", "parcelid", "account", "account_num", "id"):
        if cand in lower:
            return lower[cand]
    for c in names:
        if "parcel" in c.lower() and "id" in c.lower():
            return c
    return names[0] if names else None


class _Schema:
    """What we learned about the DB on this request. Cheap to rebuild; never cached across requests."""

    def __init__(self, con: sqlite3.Connection):
        self.table = _spine_table(con)
        self.cols = _columns(con, self.table) if self.table else []
        self.signals = _signal_columns(self.cols)
        self.id_col = _id_column(self.cols)
        self.outcomes = [c for c, _ in self.cols if any(h in c.lower() for h in OUTCOME_HINTS)]

    def fired(self, col: str) -> str:
        decl = dict(self.cols).get(col, "")
        return _fired(col, decl)

    def count_expr(self) -> str:
        if not self.signals:
            return "0"
        return " + ".join(self.fired(c) for c in self.signals)


def _open() -> tuple[sqlite3.Connection | None, dict | None]:
    """(connection, None) when the DB is usable, else (None, the unavailable payload)."""
    path = db_path()
    if not path.exists():
        return None, {"available": False, "db": str(path),
                      "note": "backtest.db not found. Set PROPERTY_DB in .env to the tarrant-backtest SQLite file."}
    try:
        con = _connect(path)
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1")
        return con, None
    except sqlite3.Error as e:
        return None, {"available": False, "db": str(path), "note": f"could not open: {e}"}


app = FastAPI(title="Luna property intel", version="0.1")


@app.get("/health")
def get_health() -> dict:
    path = db_path()
    return {"service": SERVICE, "ok": True, "db_present": path.exists(), "read_only": True}


@app.get("/property/status")
def status() -> dict:
    con, err = _open()
    if err:
        health.fail(err["note"])
        return err
    try:
        with con:
            s = _Schema(con)
            if not s.table:
                out = {"available": False, "db": str(db_path()), "note": "database has no tables"}
                health.fail(out["note"])
                return out
            total = con.execute(f"SELECT count(*) FROM {_q(s.table)}").fetchone()[0]
            tables = {t: con.execute(f"SELECT count(*) FROM {_q(t)}").fetchone()[0] for t in _tables(con)}
            per_signal = {}
            for c in s.signals:
                per_signal[c] = con.execute(f"SELECT count(*) FROM {_q(s.table)} WHERE {s.fired(c)} = 1").fetchone()[0]
            with_3 = con.execute(f"SELECT count(*) FROM {_q(s.table)} WHERE ({s.count_expr()}) >= 3").fetchone()[0]
            outcomes = {}
            for c in s.outcomes:
                try:
                    outcomes[c] = con.execute(f"SELECT count(*) FROM {_q(s.table)} WHERE COALESCE({_q(c)},0) <> 0").fetchone()[0]
                except sqlite3.Error:
                    outcomes[c] = None
        out = {"available": True, "db": str(db_path()), "table": s.table, "id_column": s.id_col,
               "parcels": total, "signal_columns": s.signals, "parcels_per_signal": per_signal,
               "parcels_with_3plus_signals": with_3, "outcome_columns": outcomes, "tables": tables,
               "note": "" if s.signals else "no signal columns recognised (looked for sig_*/*signal*/*flag* integer columns and *_date distress columns)"}
        health.ok(parcels=total, signals=len(s.signals))
        return out
    finally:
        con.close()


@app.get("/property/search")
def search(min_signals: int = Query(3, ge=0), limit: int = Query(20, ge=1, le=500)) -> dict:
    """Parcels with at least `min_signals` stacked distress signals, most-stacked first."""
    con, err = _open()
    if err:
        return {**err, "rows": []}
    try:
        with con:
            s = _Schema(con)
            if not s.table:
                return {"available": False, "note": "database has no tables", "rows": []}
            sql = (f"SELECT *, ({s.count_expr()}) AS signal_count FROM {_q(s.table)} "
                   f"WHERE ({s.count_expr()}) >= ? ORDER BY signal_count DESC LIMIT ?")
            rows = [dict(r) for r in con.execute(sql, (int(min_signals), int(limit))).fetchall()]
        for r in rows:
            r["signals"] = [c for c in s.signals if r.get(c)]
        return {"available": True, "table": s.table, "id_column": s.id_col, "min_signals": min_signals,
                "signal_columns": s.signals, "count": len(rows), "rows": rows}
    finally:
        con.close()


@app.get("/property/explain/{parcel_id}")
def explain(parcel_id: str) -> dict:
    """One parcel, every non-null field, plus which signals fired. Read-only."""
    con, err = _open()
    if err:
        return err
    try:
        with con:
            s = _Schema(con)
            if not s.table or not s.id_col:
                return {"available": False, "note": "no parcel table or id column found"}
            row = con.execute(f"SELECT * FROM {_q(s.table)} WHERE CAST({_q(s.id_col)} AS TEXT) = ? LIMIT 1",
                              (str(parcel_id),)).fetchone()
        if row is None:
            raise HTTPException(404, f"no parcel {parcel_id} in {s.table}.{s.id_col}")
        d = {k: v for k, v in dict(row).items() if v is not None}
        fired = [c for c in s.signals if d.get(c)]
        return {"available": True, "table": s.table, "id_column": s.id_col, "parcel_id": parcel_id,
                "signal_count": len(fired), "signals": fired, "fields": d}
    finally:
        con.close()


def main(argv: list[str]) -> None:
    if "--serve" in argv:
        import uvicorn
        health.ok(started=True)
        health.start_heartbeat(10)
        uvicorn.run(app, host=ENV.bind_host, port=PORTS.property, log_level="warning")
    else:
        import json
        print(json.dumps(status(), indent=2, default=str))


if __name__ == "__main__":
    main(sys.argv[1:])
