"""Weight optimisation under the limits file, and the order math.

Methods (ported from agonzalez-droid/portfolio-optimizer and trimmed):
  hrp          Hierarchical Risk Parity on daily returns (pypfopt.HRPOpt). Default:
               it needs no expected returns, so a bad mu cannot wreck it.
  max_sortino  SLSQP on daily returns with multiple restarts (reference app).
  min_vol      EfficientFrontier.min_volatility on (mu, Sigma).

Constraints are applied *after* the raw optimisation, in one place, so every
method gets the same treatment:
  single-name cap   limits.single_name_pct of equity
  sector cap        limits.sector_pct of equity, only if a sectors map is given
  min cash          weights sum to (1 - min_cash_pct)
If the caps cannot absorb the full budget (e.g. 5 names at 10% each cannot
reach 95%), the remainder stays in cash. Cash is always the safe residual.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import scipy.cluster.hierarchy as sch
from pypfopt import EfficientFrontier
from scipy.optimize import minimize
from scipy.spatial.distance import squareform

from luna.core.logging import get_logger

log = get_logger("quant.optimizer")

METHODS = ("hrp", "max_sortino", "min_vol")
TRADING_DAYS = 252
# The Trader targets this much *under* the hard single-name cap so slippage and a
# day's drift do not put a fresh position over the line the Risk Officer enforces.
CAP_BUFFER = 0.005


# --------------------------------------------------------------- raw methods

def _hrp(returns_df: pd.DataFrame, linkage_method: str = "single") -> dict:
    """Hierarchical Risk Parity (Lopez de Prado 2016), written out in full.

    pypfopt.HRPOpt wraps the same three steps but its 1.6.0 release reaches
    into a private scipy attribute that scipy 1.18 removed, so we own the
    forty lines instead of pinning scipy for one call.
      1. tree clustering on the correlation distance
      2. quasi-diagonalisation (leaf order of the dendrogram)
      3. recursive bisection, splitting risk by inverse cluster variance
    """
    r = returns_df.dropna()
    cov = r.cov()
    corr = r.corr().clip(-1, 1)
    dist = np.sqrt(0.5 * (1 - corr)).fillna(0.0).to_numpy(copy=True)  # pandas 3: .values is read-only
    np.fill_diagonal(dist, 0.0)
    condensed = squareform(dist, checks=False)
    link = sch.linkage(condensed, method=linkage_method)
    order = sch.leaves_list(sch.optimal_leaf_ordering(link, condensed))
    tickers = [cov.index[i] for i in order]

    def cluster_var(items):
        sub = cov.loc[items, items].values
        ivp = 1.0 / np.diag(sub)
        ivp /= ivp.sum()
        return float(ivp @ sub @ ivp)

    w = pd.Series(1.0, index=tickers)
    clusters = [tickers]
    while clusters:
        clusters = [c[j:k] for c in clusters for j, k in ((0, len(c) // 2), (len(c) // 2, len(c))) if len(c) > 1]
        for i in range(0, len(clusters), 2):
            left, right = clusters[i], clusters[i + 1]
            v_l, v_r = cluster_var(left), cluster_var(right)
            alpha = 1 - v_l / (v_l + v_r) if (v_l + v_r) > 0 else 0.5
            w[left] *= alpha
            w[right] *= 1 - alpha
    w = w / w.sum()
    return {t: float(v) for t, v in w.items()}


def _max_sortino(returns_df: pd.DataFrame, rf: float = 0.0, max_w: float = 1.0) -> dict:
    r = returns_df.dropna()
    tickers = list(r.columns)
    n = len(tickers)
    vals = r.values
    daily_rf = rf / TRADING_DAYS

    def neg_sortino(w):
        port = vals @ w
        ann_ret = port.mean() * TRADING_DAYS
        dd = port[port < daily_rf]
        if len(dd) < 5:
            return 10.0
        dstd = np.sqrt((dd ** 2).mean() * TRADING_DAYS)
        return -(ann_ret - rf) / (dstd + 1e-9)

    bounds = [(0.0, max_w)] * n
    cons = [{"type": "eq", "fun": lambda w: w.sum() - 1}]
    best, best_val = None, np.inf
    rng = np.random.default_rng(42)  # fixed seed: the same inputs must give the same proposal
    for _ in range(8):
        x0 = rng.dirichlet(np.ones(n))
        x0 = np.clip(x0, 0, max_w); x0 /= x0.sum()
        res = minimize(neg_sortino, x0, method="SLSQP", bounds=bounds, constraints=cons,
                       options={"maxiter": 500, "ftol": 1e-9})
        if res.success and res.fun < best_val:
            best_val, best = res.fun, res.x
    if best is None:
        best = np.full(n, 1 / n)
    w = np.clip(best, 0, None)
    w = w / w.sum() if w.sum() > 0 else np.full(n, 1 / n)
    return dict(zip(tickers, map(float, w)))


def _min_vol(mu: pd.Series, Sigma: pd.DataFrame, max_w: float = 1.0) -> dict:
    ef = EfficientFrontier(mu, Sigma, weight_bounds=(0.0, max_w))
    ef.min_volatility()
    return {t: float(w) for t, w in ef.clean_weights().items()}


# ---------------------------------------------------------------- constraints

def apply_constraints(weights: dict, *, single_name: float, min_cash: float,
                      sector_cap: float | None = None, sectors: dict | None = None,
                      max_iter: int = 100) -> dict:
    """Clip to caps, redistribute to uncapped names, scale to the investable budget.

    Water-filling: repeatedly clip names (and sectors) at their caps and hand
    the excess to names that still have room. Converges because the capped set
    only grows. Whatever cannot be placed stays in cash.
    """
    budget = max(0.0, 1.0 - min_cash)
    w = pd.Series({t: max(float(v), 0.0) for t, v in weights.items()})
    w = w[w.index.notna()]
    if w.empty or w.sum() <= 0 or budget <= 0:
        return {}
    w = w / w.sum() * budget
    n = len(w)
    # Feasibility: n names at the cap is the most the book can hold.
    if n * single_name < budget:
        budget = n * single_name
        w = w / w.sum() * budget

    capped = pd.Series(False, index=w.index)
    for _ in range(max_iter):
        changed = False
        over = w > single_name + 1e-12
        if over.any():
            capped |= over
            w[over] = single_name
            changed = True
        if sectors and sector_cap is not None:
            sec = pd.Series({t: sectors.get(t, "unknown") for t in w.index})
            for s, grp in w.groupby(sec):
                tot = grp.sum()
                if tot > sector_cap + 1e-12:
                    w[grp.index] = grp * (sector_cap / tot)
                    capped[grp.index] = True
                    changed = True
        deficit = budget - w.sum()
        free = ~capped
        if deficit > 1e-12 and free.any() and w[free].sum() > 0:
            w[free] += deficit * w[free] / w[free].sum()
            changed = True
        elif deficit > 1e-12 and free.any():
            w[free] += deficit / free.sum()
            changed = True
        if not changed:
            break
    # Final hard clip: never trust the loop over the cap itself.
    w = w.clip(upper=single_name)
    out = {t: round(float(v), 6) for t, v in w.items() if v > 1e-6}
    return out


# -------------------------------------------------------------------- public

def optimize(mu: pd.Series | None, Sigma: pd.DataFrame | None, limits, method: str = "hrp",
             returns_df: pd.DataFrame | None = None, sectors: dict | None = None) -> dict:
    """-> weights dict summing to (1 - min_cash) (or less if caps bind). Raises on bad input."""
    if method not in METHODS:
        raise ValueError(f"method must be one of {METHODS}")
    fr = limits.frac
    cap = max(fr["single_name"] - CAP_BUFFER, 0.001)
    if method == "hrp":
        if returns_df is None:
            raise ValueError("hrp needs returns_df")
        raw = _hrp(returns_df)
    elif method == "max_sortino":
        if returns_df is None:
            raise ValueError("max_sortino needs returns_df")
        raw = _max_sortino(returns_df, max_w=min(1.0, cap * 1.5))
    else:
        if mu is None or Sigma is None:
            raise ValueError("min_vol needs mu and Sigma")
        raw = _min_vol(mu, Sigma, max_w=min(1.0, cap * 1.5))
    return apply_constraints(raw, single_name=cap, min_cash=fr["min_cash"],
                             sector_cap=fr["sector"] if sectors else None, sectors=sectors)


def rebalance_orders(target_weights: dict, positions: list[dict] | dict, equity: float,
                     prices: dict, min_trade_usd: float = 5.0, qty_decimals: int = 4) -> list[dict]:
    """Target weights -> market orders. Sells first so cash is there for the buys.

    `positions` may be the broker list [{symbol, qty, ...}] or a {symbol: qty} dict.
    Symbols without a price get no order (never guess a price); the Trader
    lists them as skipped. Fractional quantities are fine (Alpaca supports them).
    """
    held = {p["symbol"]: float(p["qty"]) for p in positions} if isinstance(positions, list) \
        else {k: float(v) for k, v in positions.items()}
    symbols = sorted(set(target_weights) | set(held))
    orders = []
    for s in symbols:
        px = prices.get(s)
        tw = float(target_weights.get(s, 0.0))
        if px is None or not np.isfinite(px) or px <= 0:
            continue  # no price -> no order; the Trader reports the symbol as skipped
        target_val = tw * equity
        cur_val = held.get(s, 0.0) * px
        diff = target_val - cur_val
        if abs(diff) < min_trade_usd:
            continue
        qty = round(abs(diff) / px, qty_decimals)
        if diff < 0:
            qty = min(qty, round(held.get(s, 0.0), qty_decimals))  # never sell more than held
            if tw == 0:
                qty = round(held.get(s, 0.0), qty_decimals)       # full exit: no dust left behind
        if qty <= 0:
            continue
        orders.append({"symbol": s, "side": "buy" if diff > 0 else "sell", "qty": qty,
                       "est_value": round(qty * px, 2), "price_ref": px,
                       "target_weight": tw, "current_weight": round(cur_val / equity, 6) if equity else 0.0})
    orders.sort(key=lambda o: 0 if o["side"] == "sell" else 1)
    return orders
