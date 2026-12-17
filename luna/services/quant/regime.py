"""Rules-based regime classifier (Section 8.5).

Inputs (all point-in-time via the Store):
  curve    T10Y2Y   10y-2y Treasury spread, percentage points
  credit   BAA10Y   Moody's Baa minus 10y Treasury, percentage points
  vix      VIXCLS   CBOE VIX close
  breadth           fraction of the universe trading above its 200-day MA

Rule table (first match wins):

  stress      vix >= 30
              or credit >= 3.0
              or (breadth < 0.30 and vix >= 22)
  late_cycle  curve < 0 (inverted)
              or (credit rose > 0.50 over the last 63 sessions and breadth < 0.50)
  recovery    breadth < 0.60 and breadth improving vs 20 sessions ago
              and credit narrowing (fell >= 0.25 over 63 sessions) or vix falling below 25
  expansion   everything else

Missing-input policy: a missing FRED series is reported in `inputs.missing`
and its clauses are skipped (treated as not firing). If every macro series is
missing the call falls back to breadth alone: < 0.30 stress; < 0.55 recovery
if improving else late_cycle; otherwise expansion. Breadth is never optional:
with no prices at all the regime is 'stress' because trading blind is the
one thing this gate exists to prevent.

The thresholds are deliberately round. They are a starting point to be
replaced only through the hypothesis registry, not tuned by hand.
"""
from __future__ import annotations

import pandas as pd

from .common import load_prices

REGIMES = ("expansion", "late_cycle", "stress", "recovery")
SERIES = {"curve": "T10Y2Y", "credit": "BAA10Y", "vix": "VIXCLS"}


def _fred_series(store, series: str, known_before=None) -> pd.Series:
    """Latest known value per as_of for one FRED series, as a float Series indexed by date."""
    try:
        df = store.latest("fred", ["series"], known_before=known_before)
    except Exception:  # noqa: BLE001 — no fred dataset yet
        return pd.Series(dtype=float)
    if df.empty or "series" not in df.columns:
        return pd.Series(dtype=float)
    df = df[df["series"] == series].dropna(subset=["value"])
    if df.empty:
        return pd.Series(dtype=float)
    s = pd.Series(df["value"].astype(float).values, index=pd.to_datetime(df["as_of"])).sort_index()
    return s[~s.index.duplicated(keep="last")]


def _last(s: pd.Series, end=None) -> float | None:
    if end is not None and len(s):
        s = s[s.index <= pd.Timestamp(end)]
    return float(s.iloc[-1]) if len(s) else None


def _change(s: pd.Series, sessions: int, end=None) -> float | None:
    if end is not None and len(s):
        s = s[s.index <= pd.Timestamp(end)]
    if len(s) <= sessions:
        return None
    return float(s.iloc[-1] - s.iloc[-1 - sessions])


def breadth_from_prices(prices: pd.DataFrame, window: int = 200) -> tuple[float | None, float | None]:
    """(breadth now, breadth 20 sessions ago). None when there is not enough history."""
    if prices is None or prices.empty or len(prices) < window + 21:
        return None, None
    ma = prices.rolling(window, min_periods=window).mean()
    above = (prices > ma)
    valid = ma.notna() & prices.notna()
    now = above.iloc[-1][valid.iloc[-1]]
    prev = above.iloc[-21][valid.iloc[-21]]
    b_now = float(now.mean()) if len(now) else None
    b_prev = float(prev.mean()) if len(prev) else None
    return b_now, b_prev


def classify_inputs(curve, credit, credit_chg, vix, breadth, breadth_prev) -> tuple[str, list[str]]:
    """Pure rule evaluation. Returns (regime, reasons). See module docstring."""
    reasons: list[str] = []
    have_macro = any(v is not None for v in (curve, credit, vix))

    if breadth is None:
        return "stress", ["no breadth: insufficient price history (trading blind is not allowed)"]

    if not have_macro:
        improving = breadth_prev is not None and breadth > breadth_prev
        if breadth < 0.30:
            return "stress", ["breadth-only: breadth < 0.30"]
        if breadth < 0.55:
            return ("recovery", ["breadth-only: breadth < 0.55 and improving"]) if improving \
                else ("late_cycle", ["breadth-only: breadth < 0.55 and not improving"])
        return "expansion", ["breadth-only: breadth >= 0.55"]

    # stress
    if vix is not None and vix >= 30:
        reasons.append(f"vix {vix:.1f} >= 30")
    if credit is not None and credit >= 3.0:
        reasons.append(f"credit spread {credit:.2f} >= 3.0")
    if breadth < 0.30 and vix is not None and vix >= 22:
        reasons.append(f"breadth {breadth:.2f} < 0.30 with vix {vix:.1f} >= 22")
    if reasons:
        return "stress", reasons

    # late cycle
    if curve is not None and curve < 0:
        reasons.append(f"curve inverted ({curve:.2f})")
    if credit_chg is not None and credit_chg > 0.50 and breadth < 0.50:
        reasons.append(f"credit widening +{credit_chg:.2f} over 63 sessions with breadth {breadth:.2f} < 0.50")
    if reasons:
        return "late_cycle", reasons

    # recovery
    improving = breadth_prev is not None and breadth > breadth_prev
    narrowing = credit_chg is not None and credit_chg <= -0.25
    vix_ok = vix is not None and vix < 25
    if breadth < 0.60 and improving and (narrowing or vix_ok):
        return "recovery", [f"breadth {breadth:.2f} < 0.60 and improving; "
                            + ("credit narrowing" if narrowing else f"vix {vix:.1f} < 25")]

    return "expansion", ["no stress, late-cycle, or recovery rule fired"]


def classify(store, prices: pd.DataFrame | None = None, *, universe=None, known_before=None, as_of=None) -> dict:
    """-> {regime, inputs{...}, reasons[], as_of}.

    `known_before` is the point-in-time guard for backtests. `prices` may be
    passed in to avoid a second Store read when the Trader already has them.
    """
    if prices is None:
        prices = load_prices(store, known_before=known_before, end=as_of, tickers=universe)
    series = {k: _fred_series(store, v, known_before) for k, v in SERIES.items()}
    curve = _last(series["curve"], as_of)
    credit = _last(series["credit"], as_of)
    credit_chg = _change(series["credit"], 63, as_of)
    vix = _last(series["vix"], as_of)
    breadth, breadth_prev = breadth_from_prices(prices)
    missing = [SERIES[k] for k in ("curve", "credit", "vix") if _last(series[k], as_of) is None]

    regime, reasons = classify_inputs(curve, credit, credit_chg, vix, breadth, breadth_prev)
    last_px = prices.index[-1].date().isoformat() if prices is not None and len(prices) else None
    return {
        "regime": regime,
        "inputs": {"t10y2y": curve, "baa10y": credit, "baa10y_chg_63": credit_chg, "vixcls": vix,
                   "breadth": breadth, "breadth_prev_20": breadth_prev, "missing": missing},
        "reasons": reasons,
        "as_of": last_px,
    }
