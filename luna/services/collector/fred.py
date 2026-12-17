"""FRED macro series.

With FRED_API_KEY set we use the JSON API. Without it we fall back to the
public `fredgraph.csv` endpoint, which serves the same observations with no
key. `known_at` is download time: FRED does publish vintages (ALFRED), but
wiring those in is a later step; for now the nightly pull is the vintage.
"""
from __future__ import annotations

import io
from datetime import datetime, timezone

import httpx
import pandas as pd

from luna.core import ENV, get_logger

log = get_logger("collector")

SERIES: tuple[str, ...] = ("DGS10", "DGS2", "DGS3MO", "T10Y2Y", "BAA10Y", "VIXCLS",
                           "CPIAUCSL", "UNRATE", "FEDFUNDS", "DTWEXBGS")
# Validation treats these as daily (must be fresh within ~10 days); the rest are monthly.
DAILY_SERIES: frozenset[str] = frozenset({"DGS10", "DGS2", "DGS3MO", "T10Y2Y", "BAA10Y", "VIXCLS", "DTWEXBGS"})

CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}"
API_URL = "https://api.stlouisfed.org/fred/series/observations"
COLUMNS = ["series", "as_of", "value", "known_at"]
KEYS = ["series"]


def parse_csv(text: str, sid: str, known_at: datetime | None = None) -> pd.DataFrame:
    """Pure: fredgraph CSV -> tidy frame. FRED writes '.' for holidays/missing; drop those."""
    df = pd.read_csv(io.StringIO(text))
    df.columns = ["as_of", "value"]
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    df = df.dropna(subset=["value"])
    df["as_of"] = pd.to_datetime(df["as_of"])
    df.insert(0, "series", sid)
    df["known_at"] = known_at or datetime.now(timezone.utc)
    return df[COLUMNS].reset_index(drop=True)


def _fetch_csv(sid: str, start: str | None) -> pd.DataFrame:
    r = httpx.get(CSV_URL.format(sid=sid), timeout=30, follow_redirects=True)
    r.raise_for_status()
    df = parse_csv(r.text, sid)
    return df[df["as_of"] >= start] if start else df


def _fetch_api(sid: str, start: str | None) -> pd.DataFrame:
    params = {"series_id": sid, "api_key": ENV.fred_key, "file_type": "json"}
    if start:
        params["observation_start"] = start
    r = httpx.get(API_URL, params=params, timeout=30)
    r.raise_for_status()
    obs = r.json().get("observations", [])
    df = pd.DataFrame(obs, columns=["date", "value"]) if obs else pd.DataFrame(columns=["date", "value"])
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    df = df.dropna(subset=["value"]).rename(columns={"date": "as_of"})
    df["as_of"] = pd.to_datetime(df["as_of"])
    df.insert(0, "series", sid)
    df["known_at"] = datetime.now(timezone.utc)
    return df[COLUMNS].reset_index(drop=True)


def fetch(series: tuple[str, ...] = SERIES, start: str | None = None) -> pd.DataFrame:
    """One frame for all series. A failed series is logged and skipped, not fatal."""
    frames = []
    for sid in series:
        try:
            frames.append(_fetch_api(sid, start) if ENV.fred_key else _fetch_csv(sid, start))
        except Exception as e:  # noqa: BLE001
            log.warning(f"fred {sid} failed: {e}")
    if not frames:
        return pd.DataFrame(columns=COLUMNS)
    return pd.concat(frames, ignore_index=True)
