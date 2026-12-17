"""Shared helpers for the quant service.

Path convention (read this before touching any other quant module):
every module reads `cfg.PATHS` *at call time* through `paths()` instead of
binding `PATHS` at import. That is what lets tests and the Red Team swap the
whole path set for a sandbox (`monkeypatch.setattr(cfg, "PATHS", ...)` or the
`sandbox_paths()` context manager below) without touching the real HALT file,
risk state, or mock-broker ledger.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import secrets
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from luna.core import audit, config as cfg
from luna.core.config import Paths


# ---------------------------------------------------------------- paths / ids

def paths() -> Paths:
    """The live Paths object. Always call this; never cache the result."""
    return cfg.PATHS


def paths_under(home: Path) -> Paths:
    """A full Paths set rooted at `home` (tests, Red Team sandbox)."""
    home = Path(home)
    p = Paths(
        home=home,
        data=home / "data",
        store=home / "data" / "store",
        logs=home / "data" / "logs",
        journals=home / "data" / "journals",
        knowledge=home / "data" / "knowledge",
        research=home / "data" / "research",
        health=home / "data" / "health",
        records=home / "data" / "records",
        config=home / "config",
        limits_file=home / "config" / "limits.yaml",
        registry_db=home / "data" / "registry.sqlite",
        audit_db=home / "data" / "audit.sqlite",
    )
    return p.ensure()


@contextlib.contextmanager
def sandbox_paths(home: Path):
    """Temporarily point every quant module at a sandbox. Restores on exit."""
    old = cfg.PATHS
    cfg.PATHS = paths_under(home)
    try:
        yield cfg.PATHS
    finally:
        cfg.PATHS = old


def new_id(prefix: str = "") -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    return f"{prefix}{ts}_{secrets.token_hex(3)}"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def today_str(today: date | str | None = None) -> str:
    if today is None:
        return datetime.now(cfg.TZ_LOCAL).date().isoformat()
    if isinstance(today, str):
        return today[:10]
    return today.isoformat()


# --------------------------------------------------------------------- audit

def audit_log(actor: str, tier: int, action: str, detail: dict | str = "", outcome: str = "ok") -> None:
    """Same row as core.audit.log, but into the *current* PATHS.audit_db.

    core.audit.log binds the real audit db at import time. The Red Team and the
    tests run inside a sandbox path set and must not write 'halt' rows into
    Andres's real audit trail, so we open the connection through paths().
    """
    with audit._conn(paths().audit_db) as con:
        con.execute("INSERT INTO audit (ts, actor, tier, action, detail, outcome) VALUES (?,?,?,?,?,?)",
                    (now_iso(), actor, tier, action,
                     json.dumps(detail, default=_json_default) if not isinstance(detail, str) else detail, outcome))


# ------------------------------------------------------------------- records

def write_record(record: dict, kind: str | None = None) -> Path:
    """Glass-box record -> PATHS.records/{kind}_{id}.json. Returns the path."""
    kind = kind or record.get("kind", "record")
    rid = record["id"]
    path = paths().records / f"{kind}_{rid}.json"
    path.write_text(json.dumps(record, indent=2, default=_json_default))
    return path


def read_record(record_id: str) -> dict | None:
    """Find a record by id regardless of kind prefix. Ids are filename-safe only."""
    if not record_id or any(c in record_id for c in "/\\.."):
        return None
    for p in paths().records.glob(f"*_{record_id}.json"):
        return json.loads(p.read_text())
    p = paths().records / f"{record_id}.json"
    if p.exists():
        return json.loads(p.read_text())
    return None


def _json_default(o):
    if isinstance(o, (np.floating, np.integer)):
        return o.item()
    if isinstance(o, (pd.Timestamp, datetime, date)):
        return o.isoformat()
    if isinstance(o, (np.ndarray, pd.Series)):
        return o.tolist()
    if isinstance(o, Path):
        return str(o)
    return str(o)


def to_jsonable(obj):
    """Round-trip through the json encoder so records contain only plain types."""
    return json.loads(json.dumps(obj, default=_json_default))


# --------------------------------------------------------------------- prices

def load_prices(store, *, start=None, end=None, known_before=None, tickers=None,
                field: str = "close") -> pd.DataFrame:
    """Wide frame (index=as_of date, columns=ticker) of one price field.

    `known_before` is the point-in-time guard: only rows whose known_at is at or
    before that timestamp are visible. `end` additionally drops as_of dates
    after it (belt and braces: a row with as_of > known_before should not exist,
    but a collector bug must not become look-ahead in a backtest).
    """
    df = store.latest("prices", ["ticker"], known_before=_ts_str(known_before) if known_before else None)
    if df.empty:
        return pd.DataFrame()
    df["as_of"] = pd.to_datetime(df["as_of"])
    if tickers:
        df = df[df["ticker"].isin(list(tickers))]
    if start is not None:
        df = df[df["as_of"] >= pd.Timestamp(start)]
    if end is not None:
        df = df[df["as_of"] <= pd.Timestamp(end)]
    if df.empty:
        return pd.DataFrame()
    wide = df.pivot_table(index="as_of", columns="ticker", values=field, aggfunc="last").sort_index()
    wide.columns.name = None
    return wide.astype(float)


def _ts_str(x) -> str:
    return pd.Timestamp(x).strftime("%Y-%m-%d %H:%M:%S")


def latest_prices(prices: pd.DataFrame) -> dict[str, float]:
    """Last non-NaN close per ticker from a wide frame."""
    out = {}
    for t in prices.columns:
        s = prices[t].dropna()
        if len(s):
            out[t] = float(s.iloc[-1])
    return out


def latest_as_of(prices: pd.DataFrame) -> dict[str, str]:
    """Date of the last non-NaN close per ticker (for per-symbol staleness)."""
    out = {}
    for t in prices.columns:
        s = prices[t].dropna()
        if len(s):
            out[t] = pd.Timestamp(s.index[-1]).date().isoformat()
    return out


def frame_hash(df: pd.DataFrame, tail: int = 60) -> str:
    """sha256 of the tail of a frame: the 'data snapshot hash' of Section 8.8."""
    if df is None or len(df) == 0:
        return hashlib.sha256(b"empty").hexdigest()
    t = df.tail(tail).round(6)
    payload = t.to_csv(index=True).encode()
    return hashlib.sha256(payload).hexdigest()


def business_days_between(earlier, later) -> int:
    """Whole business days from `earlier` to `later` (0 if same day or later <= earlier)."""
    a = np.datetime64(pd.Timestamp(earlier).date())
    b = np.datetime64(pd.Timestamp(later).date())
    if b <= a:
        return 0
    return int(np.busday_count(a, b))


def monthly_rebalance_dates(start, end) -> list[pd.Timestamp]:
    """First business day of each month in [start, end]."""
    s, e = pd.Timestamp(start), pd.Timestamp(end)
    dates = pd.date_range(s.normalize(), e.normalize(), freq="BMS")
    out = [d for d in dates if s <= d <= e]
    if not out or out[0] > s:
        # include the start date itself if it is a business day inside the window
        if s.weekday() < 5:
            out = [s.normalize()] + out
    return out
