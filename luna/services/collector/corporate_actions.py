"""Corporate actions: splits and cash dividends from Alpaca, stored point-in-time.

Source: Alpaca market data, GET /v1beta1/corporate-actions (free with the brokerage
account). No key -> nothing is fetched and the caller gets an empty frame plus a note.
There is deliberately no fallback source: a split table from an unofficial feed would
let a bad ratio silently rewrite three years of prices.

Assumed response shape (checked against Alpaca's docs and forum examples; the parser is
tolerant of missing optional fields and of the singular/plural list names):

    {"corporate_actions": {
        "forward_splits":  [{"symbol": "NVDA", "new_rate": 10, "old_rate": 1,
                             "ex_date": "2024-06-10", "record_date": "...", "payable_date": "...",
                             "process_date": "2024-06-10"}],
        "reverse_splits":  [{"symbol": "X", "new_rate": 1, "old_rate": 3, "ex_date": "...", ...}],
        "cash_dividends":  [{"symbol": "AAPL", "rate": 0.25, "ex_date": "2024-05-10",
                             "record_date": "...", "payable_date": "...", "special": false, "foreign": false}]},
     "next_page_token": null}

The fixture `tests/fixtures/collector/corporate_actions.json` is that shape. If Alpaca
renames a field the parser drops the row and counts it rather than guessing.

Point-in-time: `as_of` is the ex-date (the first session the price reflects the action),
`known_at` is download time. A split announced weeks ahead is still stamped with the
download time because that is when *this store* learned it; the backtest's `known_before`
guard then hides it until that day. That is conservative in the right direction.

Why dividends are NOT folded into prices: the store keeps raw exchange prices (prices.py,
`adjustment=raw`), and a dividend-adjusted series changes every historical close each
time a new dividend is paid, which breaks the point-in-time rule (a close for 2023 would
"know" about a 2026 dividend). Splits are different: a split is a unit change, not a
return, so back-adjusting by the ratio keeps the series comparable without importing
future information about returns. Total-return math belongs in the backtest, which can
add `amount` on the ex-date from this dataset.

## Integration
- Dataset: `corporate_actions` (KEYS = ticker, action); columns in COLUMNS.
- `_pull_corporate_actions(universe, store, counts, issues)` is shaped like run.py's other
  `_pull_*` helpers. The integrator adds it to `run_full` after `_pull_prices`, then passes
  `actions=store.latest(DATASET, KEYS)` into `validate(...)` so split-shaped moves become
  notes. `validate()` now also returns `notes`; run.py may surface them in the result.
- `adjust_prices(prices_df, actions_df)` is for `luna.services.quant.common.load_prices`
  (or the backtest) to call before building the tape. Not wired here.
- No tools, no scheduler jobs, no dashboard lines.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import httpx
import pandas as pd

from luna.core import ENV, get_logger

from .prices import _alpaca_symbol, _store_symbol, have_alpaca

log = get_logger("collector")

ALPACA_CA_URL = "https://data.alpaca.markets/v1beta1/corporate-actions"
DATASET = "corporate_actions"
COLUMNS = ["ticker", "as_of", "action", "ratio", "amount", "record_date", "payable_date",
           "process_date", "known_at"]
KEYS = ["ticker", "action"]
SPLIT_ACTIONS = ("forward_split", "reverse_split")
_LIST_NAMES = {
    "forward_splits": "forward_split", "forward_split": "forward_split",
    "reverse_splits": "reverse_split", "reverse_split": "reverse_split",
    "cash_dividends": "cash_dividend", "cash_dividend": "cash_dividend",
}


def _empty() -> pd.DataFrame:
    return pd.DataFrame(columns=COLUMNS)


def _date(v) -> pd.Timestamp | None:
    if v in (None, ""):
        return None
    try:
        return pd.Timestamp(v).normalize()
    except (ValueError, TypeError):
        return None


def parse_alpaca(payload: dict, known_at: datetime | None = None) -> pd.DataFrame:
    """Pure: one page of /v1beta1/corporate-actions -> tidy frame (one row per action).

    Rows without a symbol or ex_date, or splits whose rates do not parse, are dropped and
    logged; they are never guessed.
    """
    body = payload.get("corporate_actions")
    if not isinstance(body, dict):
        body = {k: v for k, v in payload.items() if k in _LIST_NAMES}   # tolerate an unwrapped page
    rows, dropped = [], 0
    for list_name, action in _LIST_NAMES.items():
        for item in body.get(list_name) or []:
            if not isinstance(item, dict):
                dropped += 1
                continue
            sym, ex = item.get("symbol"), _date(item.get("ex_date"))
            if not sym or ex is None:
                dropped += 1
                continue
            ratio = amount = None
            if action in SPLIT_ACTIONS:
                try:
                    new, old = float(item["new_rate"]), float(item["old_rate"])
                    ratio = new / old
                except (KeyError, TypeError, ValueError, ZeroDivisionError):
                    dropped += 1
                    continue
                if ratio <= 0:
                    dropped += 1
                    continue
            else:
                try:
                    amount = float(item["rate"])
                except (KeyError, TypeError, ValueError):
                    dropped += 1
                    continue
            rows.append({
                "ticker": _store_symbol(sym), "as_of": ex, "action": action,
                "ratio": ratio, "amount": amount,
                "record_date": _date(item.get("record_date")),
                "payable_date": _date(item.get("payable_date")),
                "process_date": _date(item.get("process_date")),
            })
    if dropped:
        log.warning(f"corporate actions: dropped {dropped} malformed row(s)")
    if not rows:
        return _empty()
    df = pd.DataFrame(rows)
    df["known_at"] = known_at or datetime.now(timezone.utc)
    return df[COLUMNS].reset_index(drop=True)


def fetch(tickers: list[str], start: date | None = None, end: date | None = None) -> tuple[pd.DataFrame, str]:
    """(frame, note). Empty frame and a note when there is no Alpaca key. Never falls back."""
    if not have_alpaca():
        return _empty(), "corporate_actions: skipped, no Alpaca key (no fallback source by design)"
    end = end or date.today()
    start = start or (end - timedelta(days=400))
    headers = {"APCA-API-KEY-ID": ENV.alpaca_key, "APCA-API-SECRET-KEY": ENV.alpaca_secret}
    params: dict = {"symbols": ",".join(_alpaca_symbol(t) for t in tickers),
                    "types": "forward_split,reverse_split,cash_dividend",
                    "start": start.isoformat(), "end": end.isoformat(), "limit": 1000}
    frames, token = [], None
    while True:
        if token:
            params["page_token"] = token
        r = httpx.get(ALPACA_CA_URL, headers=headers, params=params, timeout=60)
        r.raise_for_status()
        payload = r.json()
        frames.append(parse_alpaca(payload))
        token = payload.get("next_page_token")
        if not token:
            break
    frames = [f for f in frames if not f.empty]
    df = pd.concat(frames, ignore_index=True) if frames else _empty()
    return df, f"corporate_actions: {len(df)} row(s) from alpaca"


def _pull_corporate_actions(universe: list[str], store, counts: dict, issues: list[str]) -> pd.DataFrame:
    """Shaped like run.py's `_pull_*` helpers; the integrator calls it from run_full. See ## Integration."""
    try:
        df, note = fetch(universe)
    except Exception as e:  # noqa: BLE001 — a missing split table is a warning, not a halt
        log.warning(f"corporate actions failed: {e}")
        issues.append(f"corporate_actions: fetch failed ({type(e).__name__})")
        counts[DATASET] = 0
        return _empty()
    counts[DATASET] = store.append(DATASET, df, KEYS) if not df.empty else 0
    if df.empty:
        log.info(note)
    return df


# ------------------------------------------------------------------ adjust

def splits_only(actions: pd.DataFrame | None) -> pd.DataFrame:
    """Rows that change the share count (forward/reverse splits), ex-date normalised."""
    if actions is None or actions.empty or "action" not in actions.columns:
        return pd.DataFrame(columns=["ticker", "as_of", "ratio"])
    s = actions[actions["action"].isin(SPLIT_ACTIONS)][["ticker", "as_of", "ratio"]].copy()
    s = s.dropna(subset=["ratio"])
    s["as_of"] = pd.to_datetime(s["as_of"]).dt.normalize()
    return s.reset_index(drop=True)


def adjust_prices(prices_df: pd.DataFrame, actions_df: pd.DataFrame | None) -> pd.DataFrame:
    """Split-adjusted copy of a tidy prices frame (ticker, as_of, open, high, low, close, volume).

    For every split with ex-date E and ratio r (new/old shares), bars strictly before E are
    divided by r (prices) and multiplied by r (volume), so the series is continuous in
    today's share units. Multiple splits compound. Dividends are untouched (see module doc).
    Input is never modified. Rows on or after the ex-date are already in post-split units.
    """
    out = prices_df.copy()
    splits = splits_only(actions_df)
    if out.empty or splits.empty:
        return out
    as_of = pd.to_datetime(out["as_of"]).dt.normalize()
    factor = pd.Series(1.0, index=out.index)
    for ticker, ex, ratio in splits.itertuples(index=False):
        mask = (out["ticker"] == ticker) & (as_of < ex)
        if mask.any():
            factor[mask] *= float(ratio)
    price_cols = [c for c in ("open", "high", "low", "close") if c in out.columns]
    for c in price_cols:
        out[c] = pd.to_numeric(out[c], errors="coerce") / factor
    if "volume" in out.columns:
        out["volume"] = pd.to_numeric(out["volume"], errors="coerce") * factor
    return out
