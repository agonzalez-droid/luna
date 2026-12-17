"""Post-pull checks. Returns {ok, issues}; never raises.

Checks are deliberately cheap and blunt: a backtest that quietly runs on a
60-day hole or a stale close is worse than a nightly health failure.
"""
from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd

from luna.core import load_limits

from .fred import DAILY_SERIES

MAX_GAP_BDAYS = 5
GAP_WINDOW_DAYS = 60
FRED_DAILY_MAX_AGE_DAYS = 10


def _last_session(today: date) -> np.datetime64:
    # Weekend/holiday-insensitive: roll back to the most recent weekday.
    return np.busday_offset(np.datetime64(today, "D"), 0, roll="backward")


def check_prices(prices: pd.DataFrame | None, today: date | None = None,
                 stale_sessions: int | None = None) -> list[str]:
    issues: list[str] = []
    if prices is None or prices.empty:
        return ["prices: no rows"]
    today = today or date.today()
    if stale_sessions is None:
        stale_sessions = int(load_limits(strict=False).stale_data_sessions)

    df = prices[["ticker", "as_of", "close"]].copy()
    df["as_of"] = pd.to_datetime(df["as_of"]).dt.normalize()

    dup = df.duplicated(subset=["ticker", "as_of"])
    if dup.any():
        issues.append(f"prices: {int(dup.sum())} duplicate (ticker, as_of) rows")

    bad = df["close"].isna() | (df["close"] <= 0)
    if bad.any():
        names = sorted(df.loc[bad, "ticker"].unique())
        issues.append(f"prices: close <= 0 or missing for {', '.join(names)}")

    # Staleness: newest bar must be within `stale_sessions` sessions of the last session.
    threshold = np.busday_offset(_last_session(today), -stale_sessions, roll="backward")
    newest = df.groupby("ticker")["as_of"].max()
    stale = newest[newest.values.astype("datetime64[D]") < threshold]
    for t, d in stale.items():
        issues.append(f"prices: {t} stale, latest as_of {d.date()} (< {threshold})")

    # Gaps: within the last 60 days, consecutive bars more than 5 business days apart.
    window_start = pd.Timestamp(today) - pd.Timedelta(days=GAP_WINDOW_DAYS)
    recent = df[df["as_of"] >= window_start].drop_duplicates(subset=["ticker", "as_of"])
    for t, g in recent.groupby("ticker"):
        days = np.sort(g["as_of"].values.astype("datetime64[D]"))
        if len(days) < 2:
            continue
        gaps = np.busday_count(days[:-1], days[1:])
        worst = int(gaps.max())
        if worst > MAX_GAP_BDAYS:
            i = int(gaps.argmax())
            issues.append(f"prices: {t} gap of {worst} business days between {days[i]} and {days[i + 1]}")
    return issues


def check_splits(prices: pd.DataFrame | None, actions: pd.DataFrame | None = None) -> tuple[list[str], list[str]]:
    """(issues, notes). A close that halves/doubles overnight is a possible split or a bad bar.

    With no corporate-actions table it is an issue: bars are raw, so a 4:1 split looks like
    a 75% crash to the Trader. With a matching split in `actions` (same ticker, ex-date within
    one session of the jump, ratio within SPLIT_RATIO_TOL of the observed one) it is a note.
    """
    issues: list[str] = []
    notes: list[str] = []
    if prices is None or prices.empty:
        return issues, notes
    df = prices[["ticker", "as_of", "close"]].copy()
    df["as_of"] = pd.to_datetime(df["as_of"]).dt.normalize()
    df = df[df["close"] > 0].drop_duplicates(subset=["ticker", "as_of"]).sort_values(["ticker", "as_of"])
    known = _split_table(actions)
    for t, g in df.groupby("ticker"):
        prev_close = g["close"].shift(1)
        jump = g["close"] / prev_close
        big = jump[(jump <= SPLIT_DOWN) | (jump >= SPLIT_UP)]
        for idx, observed in big.items():
            day = g.loc[idx, "as_of"]
            text = f"{t} close x{observed:.3f} overnight into {day.date()}"
            match = _matching_split(known, t, day, observed)
            if match is None:
                issues.append(f"prices: possible split, {text}; no corporate action on file")
            else:
                notes.append(f"prices: {text} matches {match}")
    return issues, notes


SPLIT_DOWN = 0.55        # close/prev_close at or below this: a 2:1 split or worse (or a crash)
SPLIT_UP = 1.8           # at or above this: a reverse split (or a bad print)
SPLIT_RATIO_TOL = 0.15   # |observed * ratio - 1| within this counts as "the split explains it"
SPLIT_EX_DATE_SLOP = 1   # business days between the jump and the recorded ex-date


def _split_table(actions: pd.DataFrame | None) -> pd.DataFrame:
    if actions is None or actions.empty or "action" not in actions.columns:
        return pd.DataFrame(columns=["ticker", "as_of", "action", "ratio"])
    s = actions[actions["action"].isin(("forward_split", "reverse_split"))].copy()
    s = s.dropna(subset=["ratio"])
    s["as_of"] = pd.to_datetime(s["as_of"]).dt.normalize()
    return s[["ticker", "as_of", "action", "ratio"]]


def _matching_split(known: pd.DataFrame, ticker: str, day: pd.Timestamp, observed: float) -> str | None:
    cand = known[known["ticker"] == ticker]
    for _, row in cand.iterrows():
        slop = abs(int(np.busday_count(row["as_of"].to_datetime64().astype("datetime64[D]"),
                                       day.to_datetime64().astype("datetime64[D]"))))
        if slop > SPLIT_EX_DATE_SLOP:
            continue
        # A 4:1 forward split (ratio 4) makes close/prev ~ 0.25, so observed * ratio ~ 1.
        if abs(observed * float(row["ratio"]) - 1.0) <= SPLIT_RATIO_TOL:
            return f"{row['action']} {float(row['ratio']):g} ex {row['as_of'].date()}"
    return None


def check_fred(fred: pd.DataFrame | None, today: date | None = None) -> list[str]:
    if fred is None or fred.empty:
        return ["fred: no rows"]
    today = today or date.today()
    df = fred[["series", "as_of"]].copy()
    df["as_of"] = pd.to_datetime(df["as_of"]).dt.normalize()
    newest = df.groupby("series")["as_of"].max()
    cutoff = pd.Timestamp(today) - pd.Timedelta(days=FRED_DAILY_MAX_AGE_DAYS)
    return [f"fred: {s} daily series stale, latest {d.date()}"
            for s, d in newest.items() if s in DAILY_SERIES and d < cutoff]


def validate(prices: pd.DataFrame | None = None, fred: pd.DataFrame | None = None, *,
             today: date | None = None, stale_sessions: int | None = None,
             actions: pd.DataFrame | None = None) -> dict:
    """{ok, issues, notes}. Pass None for a dataset this run did not pull; it is then not checked.

    `actions` is the corporate_actions table (any revision view). With it, a split-shaped
    jump that the table explains is a note, not a failure. Notes never flip `ok`.
    """
    issues: list[str] = []
    notes: list[str] = []
    if prices is not None:
        issues += check_prices(prices, today, stale_sessions)
        split_issues, split_notes = check_splits(prices, actions)
        issues += split_issues
        notes += split_notes
    if fred is not None:
        issues += check_fred(fred, today)
    return {"ok": not issues, "issues": issues, "notes": notes}
