"""The Trader. Proposes; never executes; never sees broker keys.

`propose()` runs the whole pipeline once and writes a glass-box record
(Section 8.8) to PATHS.records/proposal_{id}.json whether or not anything
will be executed. The Risk Officer (risk.py) is the only reader that matters.

Sleeve rule, as built (Section 8.5 says each sleeve is live only in regimes
where it backtested positive; until the registry says otherwise we hard-code):
  core   live when  'core' in limits.live_sleeves
                AND registry has a hypothesis named 'core' with status 'pass'
                AND regime != 'stress'
  A sleeve that is not live is *held*, not liquidated: the proposal carries no
  orders for it and says why. Flattening is the Risk Officer's job and only on
  a breach. Whipsawing the book on a regime flip is a cost, not a safeguard.

The Trader sizes orders to the real book, but it never holds a Broker. It
reads the account through an `AccountView`: either `RemoteAccountView`
(GET /risk/account on the Risk Officer's loopback API, the production path)
or `InProcessAccountView` (wraps a Broker's two read methods, for tests and
`run.py --inprocess`). `propose()` refuses anything that exposes
`submit_order`, so a Broker cannot be handed in by mistake. broker.py is
never imported here.
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable

import pandas as pd

from luna.core import llm
from luna.core.config import DEFAULT_UNIVERSE
from luna.core.logging import get_logger

from . import regime as regime_mod
from . import registry, signals
from .common import frame_hash, latest_as_of, latest_prices, load_prices, new_id, now_iso, to_jsonable, write_record
from .optimizer import optimize, rebalance_orders

log = get_logger("trader")

LOOKBACK_DAYS = 3 * 365
SLEEVES = ("core",)
FORBIDDEN_ON_ACCOUNT_VIEW = ("submit_order", "close_all_positions", "cancel_all")


@runtime_checkable
class AccountView(Protocol):
    """Read-only view of the book. Exactly what the Trader needs and nothing else."""

    def get_account(self) -> dict: ...          # {equity, cash}
    def get_positions(self) -> list[dict]: ...  # [{symbol, qty, ...}]


class InProcessAccountView:
    """Wraps a Broker but exposes only its two read methods. Tests, backtests, --inprocess."""

    __slots__ = ("_get_account", "_get_positions")

    def __init__(self, broker):
        # Bind the two methods and drop the reference: nothing here can submit.
        self._get_account = broker.get_account
        self._get_positions = broker.get_positions

    def get_account(self) -> dict:
        return self._get_account()

    def get_positions(self) -> list[dict]:
        return self._get_positions()


class RemoteAccountView:
    """Production: the Risk Officer process answers GET /risk/account over loopback."""

    def __init__(self):
        self._snap: dict | None = None

    def _fetch(self) -> dict:
        from . import risk_client  # local import: keeps the trader importable without httpx in play
        self._snap = risk_client.get_account()
        return self._snap

    def get_account(self) -> dict:
        snap = self._fetch()
        return {"equity": snap.get("equity"), "cash": snap.get("cash")}

    def get_positions(self) -> list[dict]:
        snap = self._snap or self._fetch()
        return list(snap.get("positions") or [])


def _check_account_view(account) -> None:
    for name in FORBIDDEN_ON_ACCOUNT_VIEW:
        if hasattr(account, name):
            raise TypeError(f"propose() takes an AccountView, not a Broker (has {name}). "
                            "Wrap it: InProcessAccountView(broker).")
    if not isinstance(account, AccountView):
        raise TypeError("propose() needs an AccountView with get_account() and get_positions()")


def decide_sleeves(limits, regime: str) -> dict:
    """-> {live: [...], reasons: {sleeve: why}}"""
    live, reasons = [], {}
    for s in SLEEVES:
        if s not in list(limits.live_sleeves):
            reasons[s] = "not in limits.live_sleeves"
        elif not registry.sleeve_is_live(s):
            reasons[s] = "no registry hypothesis with status 'pass'"
        elif regime == "stress":
            reasons[s] = "regime is stress: new positions are not opened; book is held"
        else:
            live.append(s)
            reasons[s] = "live"
    return {"live": live, "reasons": reasons}


def _rationale(record: dict, use_llm: bool) -> tuple[str, str]:
    """3-5 sentences. The model writes; the numbers are already decided."""
    fallback = _deterministic_rationale(record)
    if not use_llm:
        return fallback, "deterministic"
    top = sorted(record["proposed_weights"].items(), key=lambda kv: -kv[1])[:5]
    prompt = (
        "Write a 3-5 sentence plain-English rationale for this portfolio proposal. Do not recommend "
        "anything new; explain what was decided and why. Short sentences. No hedging, no filler.\n"
        f"Regime: {record['regime']['regime']} ({'; '.join(record['regime'].get('reasons', []))}).\n"
        f"Live sleeves: {record['sleeves']['live'] or 'none'} ({record['sleeves']['reasons']}).\n"
        f"Method: {record['settings']['method']}; views used: {record['settings'].get('n_views', 0)}; "
        f"market caps available: {record['settings'].get('market_caps_available')}.\n"
        f"Top weights: {top}. Orders: {len(record['orders'])} "
        f"(buys ${sum(o['est_value'] for o in record['orders'] if o['side']=='buy'):.0f}, "
        f"sells ${sum(o['est_value'] for o in record['orders'] if o['side']=='sell'):.0f}).\n"
        f"Excluded: {record.get('excluded') or 'none'}."
    )
    try:
        r = llm.ask(prompt, system="You write the rationale record for a quant system. Facts only.", tier="light")
        if r.get("route") == "stub" or not r.get("text"):
            return fallback, "deterministic"
        return r["text"].strip(), r["route"]
    except Exception as e:  # noqa: BLE001
        log.warning(f"rationale llm failed: {e}")
        return fallback, "deterministic"


def _deterministic_rationale(rec: dict) -> str:
    reg = rec["regime"]["regime"]
    live = rec["sleeves"]["live"]
    if not live:
        why = "; ".join(f"{k}: {v}" for k, v in rec["sleeves"]["reasons"].items())
        return (f"Regime is {reg}. No sleeve is live ({why}). The book is held as is; no orders are proposed.")
    w = rec["proposed_weights"]
    top = ", ".join(f"{t} {v:.1%}" for t, v in sorted(w.items(), key=lambda kv: -kv[1])[:5])
    n_buy = sum(1 for o in rec["orders"] if o["side"] == "buy")
    n_sell = sum(1 for o in rec["orders"] if o["side"] == "sell")
    cash = 1 - sum(w.values())
    return (f"Regime is {reg}; the core sleeve is live. Weights come from {rec['settings']['method']} on "
            f"{len(w)} names with Black-Litterman expected returns "
            f"({rec['settings'].get('n_views', 0)} valuation views blended into the "
            f"{'cap-weighted' if rec['settings'].get('market_caps_available') else 'equal-weighted'} prior). "
            f"Largest positions: {top}. Cash target {cash:.1%}. "
            f"{n_buy} buys and {n_sell} sells bring the book to target; anything under $5 is left alone.")


def propose(store, limits, account: AccountView, universe: list[str] | None = None, method: str = "hrp", *,
            known_before=None, as_of=None, views: dict | None = None, market_caps: dict | None = None,
            sectors: dict | None = None, use_llm: bool = True, write: bool = True,
            min_trade_usd: float = 5.0) -> dict:
    """Run the pipeline once and return the glass-box record. Does NOT execute.

    `account` is an AccountView (never a Broker). `known_before`/`as_of` make
    the same code path usable by the backtest with a point-in-time view of the
    Store. `views` may be injected (backtest, tests); otherwise they come from
    the Valuation service or valuation_*.json files.
    """
    _check_account_view(account)
    universe = list(universe or DEFAULT_UNIVERSE)
    rid = new_id()
    ts = now_iso()
    end = pd.Timestamp(as_of) if as_of is not None else None
    start = (end or pd.Timestamp.now()) - pd.Timedelta(days=LOOKBACK_DAYS)
    prices = load_prices(store, start=start, end=end, known_before=known_before, tickers=universe)
    rec: dict = {"id": rid, "kind": "proposal", "ts": ts, "status": "proposed", "universe": universe,
                 "settings": {"method": method, "limits_version": limits.version, "limits_sha256": limits.sha256,
                              "known_before": str(known_before) if known_before else None, "min_trade_usd": min_trade_usd}}
    if prices.empty:
        rec.update({"error": "no prices in store", "regime": {"regime": "stress", "reasons": ["no data"]},
                    "sleeves": {"live": [], "reasons": {s: "no data" for s in SLEEVES}}, "signals": {}, "mu": {},
                    "proposed_weights": {}, "orders": [], "data_snapshot_hash": frame_hash(prices), "as_of": None})
        rec["rationale"], rec["rationale_route"] = _deterministic_rationale(rec), "deterministic"
        if write:
            write_record(rec)
        return rec

    rec["data_snapshot_hash"] = frame_hash(prices)
    rec["as_of"] = prices.index[-1].date().isoformat()
    rec["price_as_of"] = latest_as_of(prices)

    # 1. regime
    reg = regime_mod.classify(store, prices, known_before=known_before, as_of=end)
    rec["regime"] = reg

    # 2. sleeves
    sleeves = decide_sleeves(limits, reg["regime"])
    rec["sleeves"] = sleeves

    # 3. account snapshot (read-only, via the Risk Officer or the in-process adapter)
    try:
        acct = account.get_account()
        positions = account.get_positions()
    except Exception as e:  # noqa: BLE001
        acct, positions = {"equity": 0.0, "cash": 0.0, "error": str(e)}, []
        rec["broker_error"] = str(e)
    rec["account"] = {"equity": acct.get("equity"), "cash": acct.get("cash"),
                      "positions": {p["symbol"]: p["qty"] for p in positions}}

    px_now = latest_prices(prices)
    rec["excluded"] = {}
    if not sleeves["live"] or rec.get("broker_error"):
        # Hold. No orders. The reasons are already in the record.
        rec.update({"signals": {t: {"price": px_now.get(t), "price_as_of": rec["price_as_of"].get(t)} for t in prices.columns},
                    "mu": {}, "proposed_weights": {}, "orders": []})
        rec["rationale"], rec["rationale_route"] = _rationale(rec, use_llm)
        if write:
            write_record(rec)
        return rec

    # 4. views -> mu, Sigma
    if views is None:
        views, src = signals.views_from_valuation(universe, known_before, store=store)
        rec["settings"]["views_source"] = src
    else:
        rec["settings"]["views_source"] = "injected"
    built = signals.build_mu_sigma(prices, views, market_caps=market_caps)
    rec["signals"] = built["signals"]
    rec["excluded"] = built["excluded"]
    rec["mu"] = {t: float(v) for t, v in built["mu"].items()}
    rec["settings"].update(built["settings"])

    # 5. optimise
    rets = signals.daily_returns(prices[list(built["mu"].index)])
    weights = optimize(built["mu"], built["Sigma"], limits, method=method, returns_df=rets, sectors=sectors)
    rec["proposed_weights"] = weights
    rec["sectors"] = {t: sectors[t] for t in weights if sectors and t in sectors} if sectors else None

    # 6. orders sized to the real book
    equity = float(acct.get("equity") or 0.0)
    orders = rebalance_orders(weights, positions, equity, px_now, min_trade_usd=min_trade_usd)
    rec["orders"] = orders
    rec["skipped_no_price"] = sorted(t for t in set(weights) | set(rec["account"]["positions"]) if t not in px_now)

    rec["rationale"], rec["rationale_route"] = _rationale(rec, use_llm)
    rec = to_jsonable(rec)
    if write:
        write_record(rec)
    log.info(f"proposal {rid}: regime={reg['regime']} live={sleeves['live']} orders={len(orders)}")
    return rec
