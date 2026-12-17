#!/usr/bin/env python3
"""Pre-register the starting hypotheses (Blueprint 8.6) in the registry.

    python scripts/seed_registry.py

Idempotent: a hypothesis whose name is already in the registry is skipped.
Also seeds the graveyard with social_sentiment_direction, which the blueprint
rules out before any test (it predicts volatility, not direction).
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from luna.core.config import PATHS  # noqa: E402
from luna.skills import registry_skill  # noqa: E402
from luna.skills._common import utc_iso  # noqa: E402

TEST_STAT_MIN = 2.0

# name, claim, horizon_days, decision_rule
HYPOTHESES: list[tuple[str, str, int, str]] = [
    ("core",
     "The Black-Litterman fundamentals sleeve beats SPY after costs over a 90-day out-of-sample window.",
     90, "pass if Sharpe > 0.5 and max drawdown < 20% out of sample after costs; else revise before any capital"),
    ("momentum_12_1",
     "Stocks in the top decile of 12-month return skipping the last month outperform the bottom decile over the next month.",
     30, "pass if long-short t-stat >= 2.0 out of sample; else graveyard"),
    ("reversal_1m",
     "Last month's worst performers beat last month's best performers over the following month.",
     30, "pass if long-short t-stat >= 2.0 out of sample; else graveyard"),
    ("value_ey",
     "High earnings-yield names outperform low earnings-yield names over the next quarter.",
     90, "pass if long-short t-stat >= 2.0 out of sample; else graveyard"),
    ("quality_gp_assets",
     "High gross-profit-to-assets names outperform low ones over the next quarter.",
     90, "pass if long-short t-stat >= 2.0 out of sample; else graveyard"),
    ("low_vol",
     "The lowest-volatility quintile earns a higher Sharpe than the highest-volatility quintile over the next quarter.",
     90, "pass if Sharpe spread t-stat >= 2.0 out of sample; else graveyard"),
    ("earnings_drift",
     "Names with a positive earnings surprise keep outperforming for 60 days after the announcement.",
     60, "pass if post-announcement abnormal return t-stat >= 2.0 out of sample; else graveyard"),
    ("insider_cluster",
     "Three or more insider open-market buys within 30 days predict positive abnormal returns over the next quarter.",
     90, "pass if event-study abnormal return t-stat >= 2.0 out of sample; else graveyard"),
    ("risk_factor_change_10k",
     "A large year-over-year change in the 10-K risk-factor section predicts underperformance over the next quarter.",
     90, "pass if sorted-portfolio t-stat >= 2.0 out of sample; else graveyard"),
    ("regime_gate_reduces_dd",
     "Cutting exposure when the regime gate reads risk-off reduces max drawdown without cutting return by more than a third.",
     180, "pass if max drawdown falls by >= 5 points and CAGR falls by < 1/3 vs the ungated book; else remove the gate"),
]

GRAVEYARD = [
    ("social_sentiment_direction",
     "Social-media sentiment predicts next-day return direction.",
     5, "predicts volatility not direction; blueprint 8.6"),
]


def _existing_names() -> set[str]:
    return {h["name"] for h in registry_skill.list_hypotheses()}


def _write_graveyard(name: str, claim: str, horizon_days: int, note: str) -> None:
    # log_hypothesis has no status argument, and this entry must never show as 'registered'.
    with sqlite3.connect(PATHS.registry_db) as con:
        con.execute(
            "INSERT INTO hypotheses (created,name,claim,horizon_days,test_stat_min,oos_start,oos_end,"
            "decision_rule,status,result_json,notes) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (utc_iso(), name, claim, int(horizon_days), TEST_STAT_MIN, None, None,
             "not tested: ruled out by design", "graveyard", None, note))


def seed() -> dict:
    registry_skill._conn().close()      # make sure the table exists before we read names
    have = _existing_names()
    added, skipped = [], []
    for name, claim, horizon, rule in HYPOTHESES:
        if name in have:
            skipped.append(name)
            continue
        registry_skill.log_hypothesis(name, claim, horizon, TEST_STAT_MIN, rule)
        added.append(name)
    for name, claim, horizon, note in GRAVEYARD:
        if name in have:
            skipped.append(name)
            continue
        _write_graveyard(name, claim, horizon, note)
        added.append(name)
    return {"added": added, "skipped": skipped, "counts": registry_skill.counts_by_status()}


def main() -> int:
    r = seed()
    print(f"added {len(r['added'])}: {', '.join(r['added']) or '-'}")
    print(f"skipped {len(r['skipped'])} already registered")
    print(f"registry: {r['counts']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
