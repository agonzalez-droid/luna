"""Expected-return construction: Black-Litterman prior blended with valuation views.

  prior      pi = delta * Sigma * w_mkt            (equilibrium / reverse optimisation)
  views      absolute: ticker -> implied annual return from the Valuation service
  omega      view uncertainty from the valuation confidence score
             omega_i = tau * sigma_i^2 * (1 - c) / c     (c in [0.05, 0.99])
             low confidence -> big omega -> the view barely moves the prior
  posterior  pypfopt.BlackLittermanModel(...).bl_returns()

Sigma is Ledoit-Wolf shrunk, annualised from daily returns. Market caps: if
none are supplied the prior uses equal weights and says so in the record
(`market_caps_available: False`). Any ticker whose accounting screen says
`exclude` is dropped before anything is computed (Section 6.3: a failed screen
caps the name at zero weight).

The LLM is nowhere in this file. It reads and writes; it does not pick.
"""
from __future__ import annotations

import glob
import inspect
import json
import os

import numpy as np
import pandas as pd
from pypfopt import BlackLittermanModel, risk_models

from luna.core.logging import get_logger

from .common import paths

log = get_logger("quant.signals")

TRADING_DAYS = 252
MIN_HISTORY = 60  # sessions; below this the covariance is noise


# ----------------------------------------------------------------- covariance

def daily_returns(prices: pd.DataFrame) -> pd.DataFrame:
    r = prices.sort_index().pct_change(fill_method=None)
    return r.dropna(how="all")


def covariance(prices: pd.DataFrame) -> pd.DataFrame:
    """Annualised Ledoit-Wolf covariance; falls back to sample cov on tiny samples."""
    rets = daily_returns(prices).dropna()
    if len(rets) < MIN_HISTORY:
        raise ValueError(f"need >= {MIN_HISTORY} complete sessions, have {len(rets)}")
    try:
        S = risk_models.CovarianceShrinkage(rets, returns_data=True, frequency=TRADING_DAYS).ledoit_wolf()
    except Exception as e:  # noqa: BLE001
        log.warning(f"ledoit_wolf failed ({e}); using sample covariance")
        S = risk_models.sample_cov(rets, returns_data=True, frequency=TRADING_DAYS)
    return risk_models.fix_nonpositive_semidefinite(S, fix_method="spectral")


# ---------------------------------------------------------------------- prior

def market_weights(tickers: list[str], market_caps: dict | None) -> tuple[pd.Series, bool]:
    """Cap weights if we have caps for every ticker, else equal weights (flagged)."""
    if market_caps and all(market_caps.get(t) for t in tickers):
        caps = pd.Series({t: float(market_caps[t]) for t in tickers})
        return caps / caps.sum(), True
    return pd.Series(1.0 / len(tickers), index=tickers), False


def equilibrium_returns(prices_df: pd.DataFrame, market_caps: dict | None = None,
                        risk_aversion: float = 2.5) -> dict:
    """-> {prior: Series, Sigma: DataFrame, w_mkt: Series, market_caps_available: bool}"""
    prices_df = prices_df.dropna(axis=1, how="all")
    Sigma = covariance(prices_df)
    tickers = list(Sigma.columns)
    w_mkt, have_caps = market_weights(tickers, market_caps)
    pi = risk_aversion * Sigma.values @ w_mkt.reindex(tickers).values
    return {"prior": pd.Series(pi, index=tickers), "Sigma": Sigma, "w_mkt": w_mkt,
            "market_caps_available": have_caps, "risk_aversion": risk_aversion}


# ------------------------------------------------------------------ posterior

def omega_from_confidence(Sigma: pd.DataFrame, views: dict, confidences: dict, tau: float) -> np.ndarray:
    tickers = list(views.keys())
    diag = []
    for t in tickers:
        c = float(confidences.get(t, 0.5))
        c = min(max(c, 0.05), 0.99)
        var = float(Sigma.loc[t, t])
        diag.append(tau * var * (1 - c) / c)
    return np.diag(diag)


def bl_posterior(prior: pd.Series, Sigma: pd.DataFrame, views: dict[str, float],
                 confidences: dict[str, float], tau: float = 0.05) -> dict:
    """-> {mu: Series, omega_diag: dict, views_used: dict}. No views -> prior unchanged."""
    views = {t: float(v) for t, v in views.items() if t in prior.index and v is not None and np.isfinite(v)}
    if not views:
        return {"mu": prior.copy(), "omega_diag": {}, "views_used": {}}
    omega = omega_from_confidence(Sigma, views, confidences, tau)
    bl = BlackLittermanModel(Sigma, pi=prior, absolute_views=views, omega=omega, tau=tau)
    mu = bl.bl_returns()
    return {"mu": mu.reindex(prior.index), "omega_diag": {t: float(omega[i, i]) for i, t in enumerate(views)},
            "views_used": views}


# ---------------------------------------------------------------------- views

def _normalise_view(v: dict) -> dict:
    scr = v.get("screen") or {}
    return {"ticker": v.get("ticker"), "price": v.get("price"), "intrinsic": v.get("intrinsic"),
            "implied_return": v.get("implied_annual_return"), "confidence": v.get("confidence"),
            "exclude": bool(scr.get("exclude", False)), "error": v.get("error"),
            "as_of": v.get("as_of") or v.get("ts") or v.get("known_at")}


def _naive(ts: pd.Timestamp) -> pd.Timestamp:
    return ts.tz_convert(None) if ts.tzinfo is not None else ts


def views_from_file(universe: list[str], known_before=None) -> dict[str, dict]:
    """Read PATHS.records/valuation_*.json. Latest record per ticker wins.

    Each file may hold one result dict or a list of them. If a result carries
    a timestamp (`as_of`/`ts`/`known_at`) and `known_before` is given, later
    results are ignored so a backtest never sees a future valuation.
    """
    out: dict[str, dict] = {}
    files = sorted(glob.glob(os.path.join(str(paths().records), "valuation_*.json")), key=os.path.getmtime)
    kb = pd.Timestamp(known_before) if known_before is not None else None
    for f in files:
        try:
            data = json.loads(open(f).read())
        except (OSError, json.JSONDecodeError):
            continue
        items = data if isinstance(data, list) else data.get("results", [data]) if isinstance(data, dict) else []
        for item in items:
            if not isinstance(item, dict) or item.get("ticker") not in universe:
                continue
            v = _normalise_view(item)
            if kb is not None:
                if v["as_of"] is None:
                    continue  # undated views are unusable point-in-time
                try:
                    if _naive(pd.Timestamp(v["as_of"])) > _naive(kb):
                        continue
                except (ValueError, TypeError):
                    continue
            v["source"] = "file"
            out[v["ticker"]] = v
    return out


def views_from_valuation(universe: list[str], known_before=None, store=None) -> tuple[dict[str, dict], str]:
    """Try the Valuation service in-process; fall back to files. -> (views, source).

    `store` is passed through when the service accepts it, so a sandboxed or
    point-in-time Store is the one it reads. `known_before` is only forwarded
    if the service accepts it; otherwise we use dated files rather than feed a
    backtest today's valuations.
    """
    try:
        from luna.services.valuation.service import value_universe  # lazy: may not exist yet
    except Exception:  # noqa: BLE001
        return views_from_file(universe, known_before), "file"
    try:
        params = inspect.signature(value_universe).parameters
        kw = {}
        if store is not None and "store" in params:
            kw["store"] = store
        if known_before is not None:
            if "known_before" not in params:
                return views_from_file(universe, known_before), "file(no-pit-service)"
            kw["known_before"] = str(pd.Timestamp(known_before))
        results = value_universe(universe, **kw)
        items = results.values() if isinstance(results, dict) else results
        out = {}
        for item in items:
            if isinstance(item, dict) and item.get("ticker") in universe:
                v = _normalise_view(item)
                v["source"] = "service"
                out[v["ticker"]] = v
        return out, "service"
    except Exception as e:  # noqa: BLE001
        log.warning(f"valuation service failed ({e}); using files")
        return views_from_file(universe, known_before), "file(service-error)"


# ------------------------------------------------------------- full pipeline

def build_mu_sigma(prices: pd.DataFrame, views: dict[str, dict] | None, *, market_caps: dict | None = None,
                   risk_aversion: float = 2.5, tau: float = 0.05) -> dict:
    """Prices + views -> {mu, Sigma, signals, excluded, settings}.

    `signals` is the per-name block of the glass-box record: price, view,
    confidence, prior, posterior, and why a name was excluded.
    """
    views = views or {}
    excluded = {}
    keep = []
    for t in prices.columns:
        v = views.get(t)
        if v and v.get("exclude"):
            excluded[t] = "accounting screen"
        elif prices[t].dropna().shape[0] < MIN_HISTORY:
            excluded[t] = "insufficient history"
        else:
            keep.append(t)
    if len(keep) < 2:
        raise ValueError(f"fewer than 2 investable names after exclusions: {excluded}")
    px = prices[keep]
    eq = equilibrium_returns(px, market_caps, risk_aversion)
    tickers = list(eq["Sigma"].columns)
    abs_views = {t: views[t]["implied_return"] for t in tickers
                 if t in views and views[t].get("implied_return") is not None and not views[t].get("error")}
    conf = {t: views[t].get("confidence") or 0.5 for t in abs_views}
    post = bl_posterior(eq["prior"], eq["Sigma"], abs_views, conf, tau)
    mu = post["mu"]
    signals = {}
    for t in tickers:
        v = views.get(t, {})
        signals[t] = {"price": float(px[t].dropna().iloc[-1]), "price_as_of": px[t].dropna().index[-1].date().isoformat(),
                      "implied_return": v.get("implied_return"), "confidence": v.get("confidence"),
                      "intrinsic": v.get("intrinsic"), "view_source": v.get("source"),
                      "prior": float(eq["prior"][t]), "posterior": float(mu[t]),
                      "omega": post["omega_diag"].get(t), "w_mkt": float(eq["w_mkt"][t])}
    for t, why in excluded.items():
        signals[t] = {"excluded": why}
    return {"mu": mu, "Sigma": eq["Sigma"], "signals": signals, "excluded": excluded,
            "settings": {"risk_aversion": risk_aversion, "tau": tau, "market_caps_available": eq["market_caps_available"],
                         "n_views": len(abs_views), "covariance": "ledoit_wolf"}}
