"""DCF math. Pure functions, no I/O, no store. Ported from dcf-valuation-tool's
run_dcf with three upgrades: mid-year convention, explicit bridge from
enterprise to equity value, and an implied annual return.

Conventions
  growth        CAGR of FCF across the positive years of history, clamped to
                [-10%, +30%]. One positive year -> 5%; none -> 3% on |FCF|.
  discounting   mid-year: year-t cash flow discounted (t - 0.5) years.
  terminal      Gordon growth on FCF_{N+1}; g defaults to min(2.5%, rf), a
                long-run nominal GDP ceiling, and must stay below wacc. The
                terminal value is discounted (N - 0.5) years so it is
                consistent with the mid-year flows feeding it.
  equity value  EV - total debt + cash.
  implied return (intrinsic / price)^(1/horizon) - 1, horizon 3 years: the
                annual return if price converges to value over three years.
"""
from __future__ import annotations

import math

import numpy as np

GROWTH_BOUNDS = (-0.10, 0.30)
TERMINAL_GROWTH_CAP = 0.025
DEFAULT_YEARS = 5
DEFAULT_HORIZON = 3
MIN_SPREAD = 0.01   # wacc - g floor when g has to be pulled down


def growth_from_history(fcf_history: list[float]) -> tuple[float, float, str | None]:
    """Returns (growth, base_fcf, flag)."""
    vals = [float(f) for f in fcf_history if f is not None and np.isfinite(f)]
    positive = [f for f in vals if f > 0]
    if len(positive) >= 2:
        n = len(positive) - 1
        cagr = (positive[-1] / positive[0]) ** (1 / n) - 1
        g = float(np.clip(cagr, *GROWTH_BOUNDS))
        flag = None if g == cagr else f"growth_clamped: raw CAGR {cagr:.3f} -> {g:.3f}"
        return g, positive[-1], flag
    if len(positive) == 1:
        return 0.05, positive[0], "growth_fallback: one positive FCF year; using 5%"
    nonzero = [abs(f) for f in vals if f != 0]
    base = nonzero[-1] if nonzero else 0.0
    return 0.03, base, "growth_fallback: no positive FCF; projecting |FCF| at 3%"


def terminal_growth_default(rf: float) -> float:
    return min(TERMINAL_GROWTH_CAP, rf)


def dcf(fcf_history: list[float], shares: float, price: float | None, wacc: float,
        total_debt: float = 0.0, cash: float = 0.0, *, rf: float = 0.04,
        projection_years: int = DEFAULT_YEARS, terminal_growth: float | None = None,
        growth: float | None = None, horizon_years: int = DEFAULT_HORIZON) -> dict:
    """Intrinsic value per share and every intermediate. Returns error key instead of raising."""
    flags: list[str] = []
    if shares is None or shares <= 0:
        return {"error": "shares outstanding missing or zero", "flags": flags}
    if wacc is None or not np.isfinite(wacc) or wacc <= MIN_SPREAD:
        return {"error": f"wacc {wacc} too low to discount", "flags": flags}

    if growth is None:
        growth, base_fcf, f = growth_from_history(fcf_history)
        if f:
            flags.append(f)
    else:
        positive = [float(x) for x in fcf_history if x is not None and x > 0]
        base_fcf = positive[-1] if positive else (abs(float(fcf_history[-1])) if fcf_history else 0.0)
    if base_fcf <= 0:
        return {"error": "no usable base free cash flow", "flags": flags}

    g = terminal_growth_default(rf) if terminal_growth is None else float(terminal_growth)
    if g >= wacc - MIN_SPREAD:
        new_g = wacc - MIN_SPREAD
        flags.append(f"terminal_growth_clamped: {g:.3f} >= wacc {wacc:.3f}; using {new_g:.3f}")
        g = new_g

    n = int(projection_years)
    projected = [base_fcf * (1 + growth) ** t for t in range(1, n + 1)]
    factors = [(1 + wacc) ** (t - 0.5) for t in range(1, n + 1)]
    discounted = [cf / df for cf, df in zip(projected, factors)]
    pv_fcf = sum(discounted)

    terminal_fcf = projected[-1] * (1 + g)
    terminal_value = terminal_fcf / (wacc - g)
    pv_terminal = terminal_value / factors[-1]

    ev = pv_fcf + pv_terminal
    equity = ev - (total_debt or 0.0) + (cash or 0.0)
    intrinsic = equity / shares

    implied = None
    margin = None
    if price is not None and price > 0:
        margin = (intrinsic - price) / price
        implied = (intrinsic / price) ** (1 / horizon_years) - 1 if intrinsic > 0 else -1.0

    return {
        "error": None,
        "growth": float(growth),
        "base_fcf": float(base_fcf),
        "projection_years": n,
        "terminal_growth": float(g),
        "projected_fcf": [float(x) for x in projected],
        "discount_factors": [float(x) for x in factors],
        "discounted_fcf": [float(x) for x in discounted],
        "pv_fcf": float(pv_fcf),
        "terminal_value": float(terminal_value),
        "pv_terminal": float(pv_terminal),
        "terminal_share_of_ev": float(pv_terminal / ev) if ev else None,
        "enterprise_value": float(ev),
        "total_debt": float(total_debt or 0.0),
        "cash": float(cash or 0.0),
        "equity_value": float(equity),
        "intrinsic": float(intrinsic),
        "price": float(price) if price is not None else None,
        "margin_of_safety": float(margin) if margin is not None else None,
        "implied_annual_return": float(implied) if implied is not None else None,
        "horizon_years": horizon_years,
        "flags": flags,
    }


def sensitivity(fcf_history: list[float], shares: float, price: float | None, wacc: float,
                total_debt: float = 0.0, cash: float = 0.0, *, rf: float = 0.04,
                projection_years: int = DEFAULT_YEARS, growth: float | None = None) -> dict:
    """Intrinsic per share over wacc +/- 3 pts (1 pt steps) and g in 1-4% (0.5 pt steps).
    Cells where g is not safely below wacc are None."""
    waccs = [round(wacc + d, 4) for d in np.arange(-0.03, 0.0301, 0.01)]
    gs = [round(x, 4) for x in np.arange(0.01, 0.0401, 0.005)]
    grid: list[list[float | None]] = []
    for w in waccs:
        row: list[float | None] = []
        for g in gs:
            if w <= MIN_SPREAD or g >= w - MIN_SPREAD:
                row.append(None)
                continue
            r = dcf(fcf_history, shares, price, w, total_debt, cash, rf=rf,
                    projection_years=projection_years, terminal_growth=g, growth=growth)
            row.append(None if r.get("error") else round(r["intrinsic"], 2))
        grid.append(row)
    return {"wacc": waccs, "terminal_growth": gs, "intrinsic": grid}


def confidence(fcf_history: list[float], shares_history: list[float] | None,
               days_since_filing: float | None, min_years: int = 5) -> dict:
    """0-1 score; the weighted mean of four sub-scores, each 0-1.
      stability  1 - CV(FCF); zero if mean FCF <= 0          weight 0.35
      years      n / min_years, capped at 1                   weight 0.25
      drift      1 at <=3%/yr mean |share change|, 0 at 15%   weight 0.20
      recency    1 at <120 days since last filing, 0 at 365   weight 0.20
    """
    vals = np.array([f for f in fcf_history if f is not None and np.isfinite(f)], dtype=float)
    n = len(vals)
    if n >= 2 and vals.mean() > 0:
        cv = vals.std(ddof=1) / vals.mean()
        stability = float(np.clip(1 - cv, 0, 1))
    else:
        stability = 0.0
    years = float(min(n / min_years, 1.0))

    if shares_history is not None and len(shares_history) >= 2:
        sh = np.array(shares_history, dtype=float)
        sh = sh[np.isfinite(sh) & (sh > 0)]
        if len(sh) >= 2:
            chg = np.abs(np.diff(sh) / sh[:-1]).mean()
            drift = float(np.clip((0.15 - chg) / (0.15 - 0.03), 0, 1))
        else:
            drift = 0.5
    else:
        drift = 0.5   # unknown: neither rewarded nor fully penalised

    if days_since_filing is None or not math.isfinite(days_since_filing):
        recency = 0.0
    else:
        recency = float(np.clip((365 - days_since_filing) / (365 - 120), 0, 1))

    score = 0.35 * stability + 0.25 * years + 0.20 * drift + 0.20 * recency
    return {"score": float(round(score, 4)), "fcf_stability": stability, "years": years,
            "share_drift": drift, "filing_recency": recency, "n_years": n,
            "days_since_filing": days_since_filing}
