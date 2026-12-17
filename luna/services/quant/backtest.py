"""Walk-forward backtest. Monthly rebalance, point-in-time everything.

The one rule: on rebalance date D the strategy sees only rows whose
known_at <= D 08:35 America/Chicago (the Trader's real run time). Prices,
FRED series, and valuation views all go through that filter. Fills happen at
D's close with 5 bps slippage, which the strategy did not know when it
decided. Marking to market afterwards uses realised closes, which is fine:
that is accounting, not decision-making.

Views: the loader is called as `loader(universe, known_before=...)` if its
signature accepts `known_before`; otherwise views are *not used* and the
record says `views: "equilibrium_only"`. We do not feed a backtest today's
valuations and call it history.

Outputs: equity curve, CAGR, Sharpe (rf = 0), max drawdown, annualised
turnover, and the same for buy-and-hold SPY. Written to
PATHS.records/backtest_{ts}.json. Optionally records a registry result.
"""
from __future__ import annotations

import inspect
import math

import numpy as np
import pandas as pd

from luna.core.config import BENCHMARK, DEFAULT_UNIVERSE, TZ_LOCAL
from luna.core.logging import get_logger

from . import regime as regime_mod
from . import registry, signals
from .broker import MockBroker
from .common import load_prices, monthly_rebalance_dates, new_id, now_iso, to_jsonable, write_record
from .optimizer import rebalance_orders, optimize
from .trader import LOOKBACK_DAYS

log = get_logger("backtest")
TRADING_DAYS = 252


def decision_time_utc(day) -> pd.Timestamp:
    """08:35 America/Chicago on `day`, as naive UTC (the Store's known_at convention)."""
    d = pd.Timestamp(day).normalize()
    local = pd.Timestamp(year=d.year, month=d.month, day=d.day, hour=8, minute=35, tz=TZ_LOCAL)
    return local.tz_convert("UTC").tz_localize(None)


def _metrics(curve: pd.Series) -> dict:
    curve = curve.dropna()
    if len(curve) < 2 or curve.iloc[0] <= 0:
        return {"cagr": None, "sharpe": None, "max_drawdown": None, "vol": None, "final_equity": None}
    rets = curve.pct_change().dropna()
    years = max(len(curve) / TRADING_DAYS, 1e-9)
    cagr = float(curve.iloc[-1] / curve.iloc[0]) ** (1 / years) - 1
    vol = float(rets.std(ddof=1) * math.sqrt(TRADING_DAYS)) if len(rets) > 1 else 0.0
    sharpe = float(rets.mean() / rets.std(ddof=1) * math.sqrt(TRADING_DAYS)) if len(rets) > 1 and rets.std(ddof=1) > 0 else 0.0
    dd = float((curve / curve.cummax() - 1).min())
    return {"cagr": cagr, "sharpe": sharpe, "max_drawdown": dd, "vol": vol, "final_equity": float(curve.iloc[-1])}


def _loader_supports_pit(loader) -> bool:
    try:
        return "known_before" in inspect.signature(loader).parameters
    except (TypeError, ValueError):
        return False


def _call_loader(loader, store, universe, kb) -> dict:
    """Loaders may return views or (views, source); may or may not take a store."""
    kw = {"known_before": kb}
    try:
        if "store" in inspect.signature(loader).parameters:
            kw["store"] = store
    except (TypeError, ValueError):
        pass
    out = loader(universe, **kw)
    if isinstance(out, tuple):
        out = out[0]
    return out or {}


def run(store, limits, start, end, universe: list[str] | None = None, method: str = "hrp", *,
        benchmark: str = BENCHMARK, starting_cash: float = 10_000.0, slippage_bps: float = 5.0,
        views_loader=signals.views_from_valuation, market_caps: dict | None = None, sectors: dict | None = None,
        hypothesis_id: str | None = None, write: bool = True, assume_price_vintage: bool = False) -> dict:
    """`assume_price_vintage=True` treats a daily bar as known the next session instead of at its
    download time. That is the standard assumption for exchange prices (a close does not get revised),
    and it is the only way to backtest dates before the collector existed. Macro series and valuation
    views stay strict. The record is labelled in-sample and can never record a registry result: a
    hypothesis passes on the strict rule or not at all."""
    universe = list(universe or DEFAULT_UNIVERSE)
    start, end = pd.Timestamp(start), pd.Timestamp(end)
    rid = new_id()
    notes: list[str] = []
    if assume_price_vintage:
        notes.append("ASSUMED price vintage: daily bars treated as known the next session. In-sample; "
                     "not admissible for a registry result.")
        if hypothesis_id:
            notes.append(f"hypothesis {hypothesis_id} ignored: assumed-vintage runs cannot record results")
            hypothesis_id = None

    # Realised tape, used only for marking and for the benchmark.
    tape = load_prices(store, start=start, end=end, tickers=universe + [benchmark])
    if tape.empty:
        raise ValueError("no prices in the window")
    days = [d for d in tape.index if start <= d <= end]
    rebal = monthly_rebalance_dates(start, end)
    rebal_days = []
    for r in rebal:
        nxt = [d for d in days if d >= r]
        if nxt and nxt[0] not in rebal_days:
            rebal_days.append(nxt[0])

    use_views = views_loader is not None and _loader_supports_pit(views_loader)
    if views_loader is not None and not use_views:
        notes.append("views loader has no known_before parameter: equilibrium returns only")

    broker = MockBroker(prices={}, starting_cash=starting_cash, path=None, persist=False, slippage_bps=slippage_bps)
    curve, rebalances = {}, []
    prev_w: dict[str, float] = {}
    turnover_total = 0.0

    for day in days:
        close_today = {t: float(v) for t, v in tape.loc[day].items() if pd.notna(v)}
        if day in rebal_days:
            kb = decision_time_utc(day)
            pit = load_prices(store, start=day - pd.Timedelta(days=LOOKBACK_DAYS), end=day - pd.Timedelta(days=1),
                              known_before=None if assume_price_vintage else kb, tickers=universe)
            entry = {"date": day.date().isoformat(), "known_before": kb.isoformat(), "orders": 0, "turnover": 0.0}
            if pit.empty or len(pit) < signals.MIN_HISTORY:
                entry["skipped"] = "insufficient point-in-time history"
                rebalances.append(entry)
            else:
                assert pit.index.max() < day, "look-ahead: point-in-time frame contains the rebalance day"
                reg = regime_mod.classify(store, pit, known_before=kb, as_of=day - pd.Timedelta(days=1))
                entry["regime"] = reg["regime"]
                if reg["regime"] == "stress":
                    entry["skipped"] = "regime stress: hold"
                    rebalances.append(entry)
                else:
                    views = _call_loader(views_loader, store, universe, kb) if use_views else {}
                    try:
                        built = signals.build_mu_sigma(pit, views, market_caps=market_caps)
                        rets = signals.daily_returns(pit[list(built["mu"].index)])
                        weights = optimize(built["mu"], built["Sigma"], limits, method=method, returns_df=rets, sectors=sectors)
                    except ValueError as e:
                        entry["skipped"] = f"optimizer: {e}"
                        rebalances.append(entry)
                        weights = None
                    if weights is not None:
                        broker.set_prices(close_today)
                        acct = broker.get_account()
                        orders = rebalance_orders(weights, broker.get_positions(), acct["equity"], close_today)
                        for o in orders:  # sells are already first
                            broker.submit_order(o["symbol"], o["qty"], o["side"])
                        names = set(weights) | set(prev_w)
                        turnover = sum(abs(weights.get(t, 0) - prev_w.get(t, 0)) for t in names)
                        turnover_total += turnover
                        prev_w = dict(weights)
                        entry.update({"orders": len(orders), "turnover": round(turnover, 4), "weights": weights,
                                      "n_views": built["settings"]["n_views"]})
                        rebalances.append(entry)
        broker.set_prices(close_today)
        try:
            curve[day] = broker.get_account()["equity"]
        except Exception:  # noqa: BLE001 — a held name with no close today: carry the last equity
            curve[day] = curve[list(curve)[-1]] if curve else starting_cash

    eq = pd.Series(curve).sort_index()
    years = max(len(eq) / TRADING_DAYS, 1e-9)
    metrics = _metrics(eq)
    metrics["turnover_annual"] = turnover_total / years
    metrics["n_rebalances"] = sum(1 for r in rebalances if "skipped" not in r)
    if metrics["n_rebalances"] == 0 and rebalances:
        notes.append("every rebalance skipped: no price rows were *known* before these dates. "
                     "The store only knows what the collector has pulled since it started running; "
                     "a backtest over earlier dates needs vintages (known_at) from before them. "
                     "Let the collector run nightly, or load a dated vintage into the store.")
    metrics["n_skipped"] = sum(1 for r in rebalances if "skipped" in r)

    bench = {"ticker": benchmark}
    if benchmark in tape.columns:
        b = tape[benchmark].dropna()
        b = b[(b.index >= eq.index.min()) & (b.index <= eq.index.max())]
        if len(b) > 1:
            bcurve = starting_cash * b / b.iloc[0]
            bench.update(_metrics(bcurve))
            common = eq.index.intersection(bcurve.index)
            bench["excess_cagr"] = (metrics["cagr"] or 0) - (bench["cagr"] or 0)
            bench["curve"] = {d.date().isoformat(): float(v) for d, v in bcurve.loc[common].items()}
    else:
        notes.append(f"benchmark {benchmark} not in store")

    rec = {"id": rid, "kind": "backtest", "ts": now_iso(), "start": start.date().isoformat(), "end": end.date().isoformat(),
           "universe": universe, "method": method, "starting_cash": starting_cash, "slippage_bps": slippage_bps,
           "point_in_time": {"rule": ("ASSUMED: daily bars known next session; macro and views strict"
                                      if assume_price_vintage else "known_at <= rebalance day 08:35 America/Chicago"),
                             "views": "point_in_time" if use_views else "equilibrium_only",
                             "in_sample": bool(assume_price_vintage)},
           "limits_sha256": limits.sha256, "metrics": metrics, "benchmark": bench, "rebalances": rebalances,
           "equity_curve": {d.date().isoformat(): float(v) for d, v in eq.items()}, "notes": notes}
    if hypothesis_id:
        h = registry.get(hypothesis_id)
        if h is None:
            notes.append(f"hypothesis {hypothesis_id} not found")
        else:
            passed = (metrics["sharpe"] is not None and metrics["sharpe"] >= float(h["test_stat_min"])
                      and metrics["max_drawdown"] is not None and metrics["max_drawdown"] > -limits.frac["max_drawdown"])
            registry.record_result(hypothesis_id, {"backtest_id": rid, **{k: metrics[k] for k in ("cagr", "sharpe", "max_drawdown")}}, passed)
            rec["hypothesis"] = {"id": hypothesis_id, "passed": passed, "test_stat_min": h["test_stat_min"]}
    rec = to_jsonable(rec)
    if write:
        write_record(rec)
    log.info(f"backtest {rid}: sharpe={metrics['sharpe']} maxdd={metrics['max_drawdown']} rebalances={metrics['n_rebalances']}")
    return rec
