"""Daily OHLCV.

Primary: Alpaca market data (feed=iex, free with the brokerage account).
No-key fallback: Stooq's daily CSV export (free, no key, no auth). Stooq is
good enough to keep the store filling before the Alpaca account exists, but
it is a single unofficial feed, so the Sunday reconciliation job should
treat it as the one to double-check.

`known_at` is download time. Daily bars for day D are only pulled after the
close, so that is honest.

Bars are stored unadjusted ("raw"), on purpose. Splits and dividends live in
`corporate_actions.py` (Alpaca /v1beta1/corporate-actions, dataset
`corporate_actions`); `corporate_actions.adjust_prices` back-adjusts for splits
at read time, and `validate.check_splits` uses the same table to tell a split
from a crash. Without an Alpaca key that table is empty and a halved close is
still reported as a possible split.
"""
from __future__ import annotations

import io
from datetime import date, datetime, timedelta, timezone

import httpx
import pandas as pd

from luna.core import ENV, get_logger

log = get_logger("collector")

ALPACA_URL = "https://data.alpaca.markets/v2/stocks/bars"
STOOQ_URL = "https://stooq.com/q/d/l/?s={sym}&i=d"
COLUMNS = ["ticker", "as_of", "open", "high", "low", "close", "volume", "known_at"]
KEYS = ["ticker"]

# Alpaca wants BRK.B, Stooq wants brk-b.us. Store keeps the dash form.
def _alpaca_symbol(t: str) -> str: return t.upper().replace("-", ".")
def _stooq_symbol(t: str) -> str: return t.lower().replace(".", "-") + ".us"
def _store_symbol(t: str) -> str: return t.upper().replace(".", "-")


def have_alpaca() -> bool:
    return bool(ENV.alpaca_key and ENV.alpaca_secret)


# ---------------------------------------------------------------- Alpaca

def parse_alpaca(payload: dict, known_at: datetime | None = None) -> pd.DataFrame:
    """Pure: one page of /v2/stocks/bars -> tidy frame."""
    rows = []
    for sym, bars in (payload.get("bars") or {}).items():
        for b in bars or []:
            rows.append({"ticker": _store_symbol(sym), "as_of": b["t"], "open": b["o"], "high": b["h"],
                         "low": b["l"], "close": b["c"], "volume": b["v"]})
    df = pd.DataFrame(rows, columns=COLUMNS[:-1])
    if df.empty:
        return pd.DataFrame(columns=COLUMNS)
    # Bars are stamped at 04:00 UTC of the session date; keep the date only.
    df["as_of"] = pd.to_datetime(df["as_of"], utc=True).dt.tz_convert("America/New_York").dt.normalize().dt.tz_localize(None)
    df["known_at"] = known_at or datetime.now(timezone.utc)
    return df


def _fetch_alpaca(tickers: list[str], start: date, end: date) -> pd.DataFrame:
    headers = {"APCA-API-KEY-ID": ENV.alpaca_key, "APCA-API-SECRET-KEY": ENV.alpaca_secret}
    params = {"symbols": ",".join(_alpaca_symbol(t) for t in tickers), "timeframe": "1Day",
              "start": start.isoformat(), "end": end.isoformat(), "feed": "iex",
              "adjustment": "raw", "limit": 10000}
    frames, token = [], None
    while True:
        if token:
            params["page_token"] = token
        r = httpx.get(ALPACA_URL, headers=headers, params=params, timeout=60)
        r.raise_for_status()
        payload = r.json()
        frames.append(parse_alpaca(payload))
        token = payload.get("next_page_token")
        if not token:
            break
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=COLUMNS)


# ----------------------------------------------------------------- Stooq

def parse_stooq(text: str, ticker: str, known_at: datetime | None = None) -> pd.DataFrame:
    """Pure: Stooq daily CSV -> tidy frame. 'No data' comes back as a one-line body."""
    if not text or not text.lstrip().startswith("Date"):
        return pd.DataFrame(columns=COLUMNS)
    df = pd.read_csv(io.StringIO(text))
    df = df.rename(columns={"Date": "as_of", "Open": "open", "High": "high", "Low": "low",
                            "Close": "close", "Volume": "volume"})
    if "volume" not in df.columns:
        df["volume"] = pd.NA
    df["as_of"] = pd.to_datetime(df["as_of"])
    df.insert(0, "ticker", _store_symbol(ticker))
    df["known_at"] = known_at or datetime.now(timezone.utc)
    return df[COLUMNS].reset_index(drop=True)


YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=5y&interval=1d"


def parse_yahoo(payload: dict, ticker: str, known_at: datetime | None = None) -> pd.DataFrame:
    """Tidy frame from Yahoo's chart JSON. Adjusted closes are NOT used: raw OHLC like the others."""
    res = (payload.get("chart") or {}).get("result") or []
    if not res:
        return pd.DataFrame(columns=COLUMNS)
    r0 = res[0]
    ts = r0.get("timestamp") or []
    q = ((r0.get("indicators") or {}).get("quote") or [{}])[0]
    df = pd.DataFrame({
        "as_of": pd.to_datetime(ts, unit="s").normalize(),
        "open": q.get("open"), "high": q.get("high"), "low": q.get("low"),
        "close": q.get("close"), "volume": q.get("volume"),
    }).dropna(subset=["close"])
    df.insert(0, "ticker", ticker)
    df["known_at"] = known_at or datetime.now(timezone.utc)
    return df[COLUMNS].reset_index(drop=True)


def _fetch_yahoo(ticker: str, start: date) -> pd.DataFrame:
    sym = ticker.replace(".", "-")
    r = httpx.get(YAHOO_URL.format(sym=sym), timeout=30, follow_redirects=True,
                  headers={"User-Agent": "Mozilla/5.0 (Luna research; personal use)"})
    r.raise_for_status()
    df = parse_yahoo(r.json(), ticker)
    return df[df["as_of"] >= pd.Timestamp(start)].reset_index(drop=True)


def _fetch_stooq(ticker: str, start: date) -> pd.DataFrame:
    r = httpx.get(STOOQ_URL.format(sym=_stooq_symbol(ticker)), timeout=30, follow_redirects=True)
    r.raise_for_status()
    df = parse_stooq(r.text, ticker)
    return df[df["as_of"] >= pd.Timestamp(start)].reset_index(drop=True)


# ------------------------------------------------------------------ public

def fetch(tickers: list[str], start: date | None = None, end: date | None = None) -> pd.DataFrame:
    """Daily bars for `tickers`. Per-ticker failures are logged and skipped."""
    end = end or date.today()
    start = start or (end - timedelta(days=400))
    if have_alpaca():
        try:
            return _fetch_alpaca(tickers, start, end)
        except Exception as e:  # noqa: BLE001
            log.warning(f"alpaca bars failed, falling back to stooq: {e}")
    frames = []
    stooq_up = True   # Stooq has been returning 404 for every symbol since 2026-10; one failure skips the rest of the run
    for t in tickers:
        if stooq_up:
            try:
                frames.append(_fetch_stooq(t, start))
                continue
            except Exception as e:  # noqa: BLE001
                stooq_up = False
                log.warning(f"stooq {t} failed: {e}; using yahoo for the rest of this run")
        try:
            frames.append(_fetch_yahoo(t, start))
        except Exception as e:  # noqa: BLE001
            log.warning(f"yahoo {t} failed: {e}")
    frames = [f for f in frames if not f.empty]
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=COLUMNS)


def source_name() -> str:
    return "alpaca(iex)" if have_alpaca() else "stooq/yahoo (no-key fallback)"
