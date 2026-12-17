"""Derived WACC. Nothing here is typed in by hand.

Cost of equity (CAPM with a size premium):
    ke = rf + beta * ERP + size_premium
  beta   OLS slope of the stock's daily returns on SPY's, last 2 years (>= 200 obs);
         fallback 1.0, flagged.
  rf     latest 10-year Treasury (FRED DGS10); fallback 4.0%, flagged.
  ERP    5.0%, constant. Sits inside the 4.5-5.5% range of long-run historical
         US equity premia (Damodaran's implied ERP and Ibbotson/Duff & Phelps
         historical series both bracket it). Revisit yearly, not per ticker.
  size   by market cap: > $10B 0; $2-10B +1.0%; < $2B +2.0%. A simplified
         Duff & Phelps size decile ladder.

Cost of debt:
    kd = interest expense / average total debt, clamped to [2%, 12%];
         fallback rf + 2% (a BBB-ish spread), flagged.
Tax rate:
    t  = tax expense / pretax income, clamped to [0%, 35%]; fallback 21%
         (US statutory), flagged.
Weights:
    E = market value of equity (price x shares); D = book total debt.
    wacc = E/(D+E) ke + D/(D+E) kd (1 - t)
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from luna.core import BENCHMARK, Store

from .financials import last, latest_fred, load_close

ERP = 0.05
RF_FALLBACK = 0.04
BETA_FALLBACK = 1.0
TAX_FALLBACK = 0.21
KD_BOUNDS = (0.02, 0.12)
TAX_BOUNDS = (0.0, 0.35)
BETA_WINDOW_DAYS = 504   # ~2 trading years
BETA_MIN_OBS = 200
SIZE_PREMIUM = [(10e9, 0.0), (2e9, 0.01), (0.0, 0.02)]  # (market cap floor, premium)


def regression_beta(stock_close: pd.Series, market_close: pd.Series,
                    window: int = BETA_WINDOW_DAYS, min_obs: int = BETA_MIN_OBS) -> tuple[float | None, int]:
    """OLS beta on aligned daily returns. Returns (beta, n_obs); beta None if too few points."""
    if stock_close is None or market_close is None or stock_close.empty or market_close.empty:
        return None, 0
    rs = stock_close.pct_change()
    rm = market_close.pct_change()
    both = pd.concat([rs.rename("s"), rm.rename("m")], axis=1, join="inner").dropna().tail(window)
    n = len(both)
    if n < min_obs:
        return None, n
    m = both["m"].to_numpy(dtype=float)
    s = both["s"].to_numpy(dtype=float)
    var_m = np.var(m, ddof=1)
    if var_m <= 0:
        return None, n
    beta = float(np.cov(s, m, ddof=1)[0, 1] / var_m)
    return beta, n


def size_premium(market_cap: float | None) -> float:
    if market_cap is None or not np.isfinite(market_cap):
        return SIZE_PREMIUM[-1][1]
    for floor, prem in SIZE_PREMIUM:
        if market_cap > floor:
            return prem
    return SIZE_PREMIUM[-1][1]


def cost_of_debt(interest_expense: pd.Series | None, total_debt: pd.Series | None, rf: float) -> tuple[float, str | None]:
    """Interest / average debt over the latest two years. Returns (kd, flag)."""
    ie = last(interest_expense)
    if ie is None or total_debt is None or len(total_debt) == 0:
        return rf + 0.02, "cost_of_debt_fallback: no interest expense or debt series; using rf + 2%"
    tail = total_debt.tail(2)
    avg_debt = float(tail.mean())
    if not np.isfinite(avg_debt) or avg_debt <= 0:
        return rf + 0.02, "cost_of_debt_fallback: zero or missing debt; using rf + 2%"
    raw = abs(ie) / avg_debt
    kd = float(np.clip(raw, *KD_BOUNDS))
    flag = None if kd == raw else f"cost_of_debt_clamped: raw {raw:.3f} -> {kd:.3f}"
    return kd, flag


def tax_rate(tax_expense: pd.Series | None, pretax_income: pd.Series | None) -> tuple[float, str | None]:
    tx, pt = last(tax_expense), last(pretax_income)
    if tx is None or pt is None or pt <= 0:
        return TAX_FALLBACK, "tax_rate_fallback: missing or non-positive pretax income; using 21%"
    raw = tx / pt
    t = float(np.clip(raw, *TAX_BOUNDS))
    flag = None if t == raw else f"tax_rate_clamped: raw {raw:.3f} -> {t:.3f}"
    return t, flag


def compute_wacc(fin: dict, store: Store, known_before: str | None = None) -> dict:
    """Every component plus `flags` listing each fallback or clamp used. Never raises."""
    flags: list[str] = []

    rf_pct = latest_fred("DGS10", store, known_before)
    if rf_pct is None or not np.isfinite(rf_pct):
        rf = RF_FALLBACK
        flags.append("rf_fallback: DGS10 not in store; using 4.0%")
    else:
        rf = rf_pct / 100.0

    market_close = load_close(BENCHMARK, store, known_before)
    beta, n_obs = regression_beta(fin.get("close", pd.Series(dtype=float)), market_close)
    if beta is None or not np.isfinite(beta):
        beta = BETA_FALLBACK
        flags.append(f"beta_fallback: {n_obs} overlapping obs with {BENCHMARK} (need {BETA_MIN_OBS}); using 1.0")

    mcap = fin.get("market_cap")
    sp = size_premium(mcap)
    if mcap is None:
        flags.append("size_premium_fallback: market cap unknown; using small-cap premium 2.0%")

    ke = rf + beta * ERP + sp

    kd, f = cost_of_debt(fin.get("interest_expense"), fin.get("total_debt"), rf)
    if f:
        flags.append(f)
    t, f = tax_rate(fin.get("tax_expense"), fin.get("pretax_income"))
    if f:
        flags.append(f)

    debt = last(fin.get("total_debt"), 0.0) or 0.0
    equity = mcap if mcap is not None and mcap > 0 else None
    if equity is None:
        # Without a market cap we cannot weight; equity-only WACC is the honest answer.
        w_e, w_d = 1.0, 0.0
        flags.append("weights_fallback: no market cap; 100% equity weight")
    else:
        total = equity + max(debt, 0.0)
        w_e, w_d = equity / total, max(debt, 0.0) / total

    wacc = w_e * ke + w_d * kd * (1 - t)
    return {
        "wacc": float(wacc),
        "cost_of_equity": float(ke),
        "cost_of_debt": float(kd),
        "after_tax_cost_of_debt": float(kd * (1 - t)),
        "tax_rate": float(t),
        "risk_free": float(rf),
        "beta": float(beta),
        "beta_obs": int(n_obs),
        "equity_risk_premium": ERP,
        "size_premium": float(sp),
        "market_cap": float(mcap) if mcap is not None else None,
        "book_debt": float(debt),
        "weight_equity": float(w_e),
        "weight_debt": float(w_d),
        "flags": flags,
    }
