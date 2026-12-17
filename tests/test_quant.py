"""Quant system tests. Offline, synthetic data, sandboxed paths.

Path approach (one approach, used everywhere): every quant module reads
`luna.core.config.PATHS` at call time, so the `sandbox` fixture swaps that one
object for a Paths rooted at tmp_path. Store, limits, HALT flag, risk state,
records and the mock ledger all land under tmp_path.
"""
from __future__ import annotations

import json
from datetime import date

import numpy as np
import pandas as pd
import pytest

from luna.core import config as cfg
from luna.core.limits import write_limits
from luna.core.store import Store
from luna.services.quant import backtest, regime, registry, risk, signals, trader
from luna.services.quant.broker import BrokerRoleError, MockBroker, get_broker
from luna.services.quant.trader import InProcessAccountView
from luna.services.quant.common import paths_under
from luna.services.quant.optimizer import CAP_BUFFER, apply_constraints, optimize, rebalance_orders

TICKERS = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF", "GGG", "HHH"]
SPY = "SPY"
N_DAYS = 800
import pandas as _pd
_LAST_BDAY = _pd.bdate_range(end=_pd.Timestamp.today().normalize(), periods=1)[0]
TODAY = _LAST_BDAY.strftime("%Y-%m-%d")       # synthetic prices end on the last business day
FRESH = TODAY                                  # a proposal priced on the last business day is fresh
STALE = (_LAST_BDAY - _pd.tseries.offsets.BDay(3)).strftime("%Y-%m-%d")


def _synthetic_prices(seed: int = 7) -> pd.DataFrame:
    """8 names + SPY, correlated random walks, business-day index ending on the last business day."""
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range(end=_LAST_BDAY, periods=N_DAYS)
    n = len(TICKERS)
    market = rng.normal(0.0004, 0.01, len(idx))
    rows = []
    for i, t in enumerate(TICKERS + [SPY]):
        beta = 1.0 if t == SPY else 0.6 + 0.1 * i
        idio = rng.normal(0, 0.012 if t != SPY else 0.002, len(idx))
        r = beta * market + idio
        px = 100 * np.cumprod(1 + r)
        for d, p in zip(idx, px):
            rows.append({"ticker": t, "as_of": d, "open": p * 0.999, "high": p * 1.01, "low": p * 0.99,
                         "close": p, "volume": 1_000_000,
                         # the collector learns a close the next morning (22:00 CT = 03:00 UTC next day)
                         "known_at": d + pd.Timedelta(hours=27)})
    return pd.DataFrame(rows)


def _synthetic_fred() -> pd.DataFrame:
    idx = pd.bdate_range(end=_LAST_BDAY, periods=N_DAYS)
    rows = []
    for d in idx:
        for s, v in (("T10Y2Y", 0.4), ("BAA10Y", 1.8), ("VIXCLS", 16.0)):
            rows.append({"series": s, "as_of": d, "value": v, "known_at": d + pd.Timedelta(hours=27)})
    return pd.DataFrame(rows)


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    p = paths_under(tmp_path)
    monkeypatch.setattr(cfg, "PATHS", p)
    return p


@pytest.fixture
def store(sandbox):
    s = Store(root=sandbox.store)
    s.append("prices", _synthetic_prices(), ["ticker"])
    s.append("fred", _synthetic_fred(), ["series"])
    return s


@pytest.fixture
def limits(sandbox):
    return write_limits({"signed_by": "test human", "mode": "mock"}, sandbox.limits_file)


@pytest.fixture
def core_pass(sandbox):
    hid = registry.register("core", "BL core sleeve beats SPY after costs", 21, 0.5, "2024-01-01", "2026-10-01",
                            "sharpe >= 0.5 and maxdd within limit")
    registry.record_result(hid, {"sharpe": 0.9}, passed=True)
    return hid


@pytest.fixture
def broker(store, sandbox):
    return MockBroker(store=store, starting_cash=10_000.0)


@pytest.fixture
def account(broker):
    """What the Trader gets: the two read methods, nothing that can submit."""
    return InProcessAccountView(broker)


@pytest.fixture
def risk_role(monkeypatch):
    """Tests that construct a broker through get_broker play the Risk Officer process."""
    monkeypatch.setenv("LUNA_ROLE", "risk")


# ----------------------------------------------------------------- optimizer

def test_optimizer_respects_caps_and_cash(store, limits):
    prices = signals.daily_returns  # noqa: F841 (import sanity)
    from luna.services.quant.common import load_prices
    px = load_prices(store, tickers=TICKERS)
    built = signals.build_mu_sigma(px, {})
    rets = signals.daily_returns(px)
    for method in ("hrp", "max_sortino", "min_vol"):
        w = optimize(built["mu"], built["Sigma"], limits, method=method, returns_df=rets)
        cap = limits.frac["single_name"] - CAP_BUFFER  # Trader leaves headroom under the hard cap
        assert all(v <= cap + 1e-9 for v in w.values()), (method, w)
        # 8 names x 9.5% = 76% is the most the book can hold; 95% is not reachable, the rest is cash.
        assert sum(w.values()) == pytest.approx(min(1 - limits.frac["min_cash"], len(TICKERS) * cap), abs=1e-6)


def test_apply_constraints_reaches_budget_with_room():
    w = {f"T{i}": 1.0 for i in range(20)}
    out = apply_constraints(w, single_name=0.10, min_cash=0.05)
    assert sum(out.values()) == pytest.approx(0.95, abs=1e-6)
    assert max(out.values()) <= 0.10 + 1e-9


def test_apply_constraints_sector_cap():
    w = {"A": 0.3, "B": 0.3, "C": 0.2, "D": 0.2}
    sectors = {"A": "tech", "B": "tech", "C": "energy", "D": "health"}
    out = apply_constraints(w, single_name=0.5, min_cash=0.0, sector_cap=0.3, sectors=sectors)
    assert out["A"] + out["B"] <= 0.3 + 1e-6


def test_rebalance_orders_sells_first_and_skips_dust():
    orders = rebalance_orders({"AAA": 0.5, "BBB": 0.0}, [{"symbol": "BBB", "qty": 10}], 1000.0,
                              {"AAA": 50.0, "BBB": 10.0}, min_trade_usd=5.0)
    assert [o["side"] for o in orders] == ["sell", "buy"]
    assert orders[0]["qty"] == 10 and orders[1]["qty"] == pytest.approx(10.0)
    assert rebalance_orders({"AAA": 0.001}, [], 1000.0, {"AAA": 50.0}) == []


# --------------------------------------------------------------------- regime

def test_regime_returns_valid_label(store):
    out = regime.classify(store, universe=TICKERS)
    assert out["regime"] in regime.REGIMES
    assert out["inputs"]["breadth"] is not None and out["inputs"]["missing"] == []
    assert regime.classify_inputs(0.5, 1.5, 0.0, 35.0, 0.7, 0.6)[0] == "stress"
    assert regime.classify_inputs(-0.3, 1.5, 0.0, 15.0, 0.7, 0.6)[0] == "late_cycle"
    assert regime.classify_inputs(0.5, 1.5, -0.4, 18.0, 0.5, 0.4)[0] == "recovery"
    assert regime.classify_inputs(0.5, 1.5, 0.0, 15.0, 0.8, 0.7)[0] == "expansion"
    assert regime.classify_inputs(None, None, None, None, None, None)[0] == "stress"


# --------------------------------------------------------------- mock broker

def test_mock_broker_fills_and_persists(store, sandbox, risk_role):
    b = MockBroker(store=store, starting_cash=1000.0)
    o = b.submit_order("AAA", 1.5, "buy")
    assert o["status"] == "filled" and o["filled_qty"] == 1.5
    px = b.price("AAA")
    assert o["filled_avg_price"] == pytest.approx(px * 1.0005, rel=1e-6)   # 5 bps slippage
    assert b.submit_order("AAA", 5, "sell")["status"] == "rejected"         # no shorts
    assert b.submit_order("BBB", 1e6, "buy")["status"] == "rejected"        # no leverage
    assert (sandbox.data / "mock_broker.json").exists()
    b2 = MockBroker(store=store)
    assert b2.get_positions()[0]["symbol"] == "AAA"
    assert b2.get_account()["cash"] == pytest.approx(1000.0 - 1.5 * px * 1.0005, abs=0.01)
    assert isinstance(get_broker(write_limits({"signed_by": "x", "mode": "mock"}, sandbox.limits_file), store=store), MockBroker)


# ------------------------------------------------------------------- trader

def test_propose_writes_glass_box_record(store, limits, broker, account, core_pass, sandbox):
    # views injected: the Valuation service binds the real PATHS at import and must not run here
    rec = trader.propose(store, limits, account, universe=TICKERS, views={}, use_llm=False)
    assert rec["sleeves"]["live"] == ["core"]
    assert rec["proposed_weights"] and rec["orders"]
    assert all(o["side"] == "buy" for o in rec["orders"])  # empty book: only buys
    for key in ("data_snapshot_hash", "regime", "signals", "mu", "settings", "proposed_weights", "orders", "rationale"):
        assert key in rec
    assert (sandbox.records / f"proposal_{rec['id']}.json").exists()
    assert broker.get_positions() == []  # the Trader never executes


def test_propose_holds_without_registry_pass(store, limits, account):
    rec = trader.propose(store, limits, account, universe=TICKERS, views={}, use_llm=False)
    assert rec["sleeves"]["live"] == [] and rec["orders"] == []
    assert "registry" in rec["sleeves"]["reasons"]["core"]


def test_screen_exclusion_zeroes_weight(store, limits, account, core_pass):
    views = {"AAA": {"implied_return": 0.3, "confidence": 0.9, "exclude": True},
             "BBB": {"implied_return": 0.12, "confidence": 0.7, "exclude": False}}
    rec = trader.propose(store, limits, account, universe=TICKERS, views=views, use_llm=False)
    assert "AAA" not in rec["proposed_weights"] and rec["excluded"]["AAA"] == "accounting screen"
    assert rec["settings"]["n_views"] == 1


# --------------------------------------------------------------- risk review

def test_review_rejects_when_halted(store, limits, broker, account, core_pass, sandbox):
    rec = trader.propose(store, limits, account, universe=TICKERS, views={}, use_llm=False)
    (sandbox.data / "HALT").write_text(json.dumps({"reason": "test"}))
    dec = risk.review(rec, broker, limits, today=TODAY)
    assert dec["decision"] == "reject" and dec["rules_fired"] == ["halted"]
    assert len(dec["rejected_orders"]) == len(rec["orders"])


def test_review_rejects_unsigned_limits(store, broker, sandbox):
    prop = {"id": "x", "as_of": FRESH, "orders": [{"symbol": "AAA", "side": "buy", "qty": 1, "price_ref": 100}]}
    dec = risk.review(prop, broker, None, today=TODAY)  # no limits file in the sandbox
    assert dec["decision"] == "reject" and dec["rules_fired"] == ["limits_unsigned"]


def test_review_rejects_stale_data(store, limits, broker):
    prop = {"id": "x", "as_of": STALE, "settings": {"limits_sha256": limits.sha256},
            "orders": [{"symbol": "AAA", "side": "buy", "qty": 1, "price_ref": 100}]}
    dec = risk.review(prop, broker, limits, today=TODAY)
    assert dec["rules_fired"] == ["stale_data"]


def test_review_trims_single_name_breach_and_reports_rule(store, limits, broker):
    eq = broker.get_account()["equity"]
    px = broker.price("AAA")
    qty = round(0.15 * eq / px, 4)  # 15% of equity into one name: over the cap, but drift-sized
    prop = {"id": "x", "as_of": FRESH, "settings": {"limits_sha256": limits.sha256},
            "price_as_of": {"AAA": FRESH},
            "orders": [{"symbol": "AAA", "side": "buy", "qty": qty, "price_ref": px}]}
    dec = risk.review(prop, broker, limits, today=TODAY)
    assert "single_name" in dec["rules_fired"] and dec["decision"] == "trim"
    assert dec["approved_orders"][0]["qty"] * px <= limits.frac["single_name"] * eq + 1e-6
    # A buy that would need cutting by more than half is a sizing disagreement: rejected, same rule.
    prop["orders"] = [{"symbol": "AAA", "side": "buy", "qty": round(0.25 * eq / px, 4), "price_ref": px}]
    dec = risk.review(prop, broker, limits, today=TODAY)
    assert dec["decision"] == "reject" and dec["rejected_orders"][0]["rule"] == "single_name"
    # Already at the cap: any further buy is rejected outright.
    broker.submit_order("BBB", round(0.10 * eq / broker.price("BBB"), 4), "buy")
    prop["orders"] = [{"symbol": "BBB", "side": "buy", "qty": 1, "price_ref": broker.price("BBB")}]
    prop["price_as_of"] = {"BBB": FRESH}
    dec = risk.review(prop, broker, limits, today=TODAY)
    assert dec["decision"] == "reject" and dec["rejected_orders"][0]["rule"] == "single_name"


def test_review_rejects_shorts_and_leverage(store, limits, broker):
    px = broker.price("AAA")
    prop = {"id": "x", "as_of": FRESH, "settings": {"limits_sha256": limits.sha256},
            "orders": [{"symbol": "AAA", "side": "sell", "qty": 1, "price_ref": px},
                       {"symbol": "BBB", "side": "buy", "qty": 1e6, "price_ref": 1.0}]}
    dec = risk.review(prop, broker, limits, today=TODAY)
    rules = {r["order"]["symbol"]: r["rule"] for r in dec["rejected_orders"]}
    assert rules["AAA"] == "no_shorts"
    assert rules["BBB"] in ("single_name", "no_leverage", "min_cash")
    assert dec["decision"] == "reject"


def test_review_approves_clean_proposal_and_executes(store, limits, broker, account, core_pass, sandbox):
    rec = trader.propose(store, limits, account, universe=TICKERS, views={}, use_llm=False)
    dec = risk.review(rec, broker, limits, today=TODAY)
    assert dec["decision"] == "approve", dec
    assert dec["rules_fired"] == [] and len(dec["approved_orders"]) == len(rec["orders"])
    ex = risk.execute(dec, broker)
    assert len(ex["submitted"]) == len(rec["orders"]) and not ex["errors"]
    assert all(f["status"] == "filled" for f in ex["submitted"])
    acct = broker.get_account()
    assert acct["cash"] / acct["equity"] >= limits.frac["min_cash"] - 0.01
    saved = json.loads((sandbox.records / f"proposal_{rec['id']}.json").read_text())
    assert saved["review"]["decision"] == "approve" and saved["fills"] and saved["status"] == "executed"


def test_monitor_halts_on_planted_drawdown(store, limits, sandbox):
    prices = {t: 100.0 for t in TICKERS}
    b = MockBroker(prices=prices, starting_cash=10_000.0, path=None, persist=False)
    for t in TICKERS:
        b.submit_order(t, 9.0, "buy")  # 9% each, 72% invested
    out = risk.monitor(b, limits, today="2026-10-01")
    assert not out["halted"] and out["breaches"] == []
    b.set_prices({t: 65.0 for t in TICKERS})  # -35% on 72% invested = -25% book
    out = risk.monitor(b, limits, today="2026-10-02")
    assert "max_drawdown" in out["breaches"] and out["halted"]
    assert (sandbox.data / "HALT").exists() and b.get_positions() == []
    assert json.loads((sandbox.data / "HALT").read_text())["reason"].startswith("max_drawdown")
    # anything proposed now is rejected; resume is the only way back
    dec = risk.review({"id": "x", "as_of": FRESH, "orders": [{"symbol": "AAA", "side": "buy", "qty": 1, "price_ref": 65}]},
                      b, limits, today=TODAY)
    assert dec["rules_fired"] == ["halted"]
    # the drawdown halt carries until = +30 days; only a forced (tier 3, logged) resume clears it early
    with pytest.raises(risk.ResumeRefused):
        risk.resume()
    assert risk.resume(force=True)["forced"] is True
    assert not risk.is_halted()


def test_monitor_daily_loss_resets_each_day(store, limits, sandbox):
    b = MockBroker(prices={"AAA": 100.0}, starting_cash=10_000.0, path=None, persist=False)
    b.submit_order("AAA", 50, "buy")  # 50% invested
    risk.monitor(b, limits, today="2026-10-01")
    b.set_prices({"AAA": 95.0})       # -2.5% book on the day
    out = risk.monitor(b, limits, today="2026-10-01")
    assert "daily_loss" in out["breaches"]
    risk.resume(force=True)  # daily-loss halt is until tomorrow; this test moves the calendar by hand
    out = risk.monitor(b, limits, today="2026-10-02")  # new day: new base
    assert out["breaches"] == [] and out["day_start_equity"] == pytest.approx(out["equity"])


# ------------------------------------------------------------------ backtest

def test_backtest_six_months_finite_sharpe(store, limits, sandbox):
    rec = backtest.run(store, limits, "2026-04-01", "2026-10-16", universe=TICKERS, views_loader=None)
    # a loader with no known_before parameter is refused: equilibrium only, and the record says so
    rec2 = backtest.run(store, limits, "2026-07-01", "2026-10-16", universe=TICKERS,
                        views_loader=lambda universe: {"AAA": {"implied_return": 0.5, "confidence": 0.9}}, write=False)
    assert rec2["point_in_time"]["views"] == "equilibrium_only" and rec2["notes"]
    # a point-in-time loader is used and the record shows the views were blended
    rec3 = backtest.run(store, limits, "2026-07-01", "2026-10-16", universe=TICKERS, write=False,
                        views_loader=lambda universe, known_before: {"AAA": {"implied_return": 0.5, "confidence": 0.9}})
    assert rec3["point_in_time"]["views"] == "point_in_time" and rec3["rebalances"][0].get("n_views") == 1
    m = rec["metrics"]
    assert m["sharpe"] is not None and np.isfinite(m["sharpe"])
    assert m["n_rebalances"] >= 5 and m["max_drawdown"] <= 0
    assert rec["benchmark"]["ticker"] == "SPY" and rec["benchmark"]["sharpe"] is not None
    assert rec["point_in_time"]["views"] == "equilibrium_only"
    assert len(rec["equity_curve"]) > 100
    assert (sandbox.records / f"backtest_{rec['id']}.json").exists()
    # point-in-time: every rebalance decided with known_before strictly before that day's close
    for r in rec["rebalances"]:
        assert r["known_before"][:10] == r["date"]


# ----------------------------------------------------------------------- api

def test_halt_endpoint_requires_token(store, limits, sandbox, monkeypatch):
    from fastapi.testclient import TestClient
    from luna.services.quant.api import app
    monkeypatch.setenv("LUNA_HALT_TOKEN", "secret-123")
    c = TestClient(app)
    assert c.get("/health").status_code == 200
    assert c.get("/quant/status").json()["halted"] is False
    r = c.post("/quant/halt", json={"reason": "test"})
    assert r.status_code == 401 and not risk.is_halted()
    r = c.post("/quant/halt", json={"reason": "test"}, headers={"X-Luna-Token": "wrong"})
    assert r.status_code == 401 and not risk.is_halted()
    r = c.post("/quant/halt", json={"reason": "test"}, headers={"X-Luna-Token": "secret-123"})
    assert r.status_code == 200 and r.json()["halted"] is True and risk.is_halted()
    assert c.get("/quant/explain/nope").status_code == 404
    rid = c.post("/quant/research", json={"kind": "signal"}).json()["record_id"]
    assert c.get(f"/quant/explain/{rid}").status_code == 200
    # Luna has no resume route; only the local risk API does.
    assert c.post("/risk/resume").status_code in (404, 405)
    from luna.services.quant.risk_api import app as risk_app
    assert TestClient(risk_app).post("/risk/resume").status_code == 200 and not risk.is_halted()


# --------------------------------------------------- process separation (6.2, 9)

def test_propose_cannot_submit(store, limits, broker, account, core_pass):
    import inspect
    # the adapter exposes the two reads and nothing else
    for name in ("submit_order", "close_all_positions", "cancel_all", "_broker"):
        assert not hasattr(account, name)
    # a real Broker is refused outright, before any pipeline work
    with pytest.raises(TypeError):
        trader.propose(store, limits, broker, universe=TICKERS, views={}, use_llm=False)
    # the trader module never imports the broker module
    src = inspect.getsource(trader)
    assert "from .broker" not in src and "import broker" not in src and "get_broker" not in src
    assert not hasattr(trader, "get_broker") and not hasattr(trader, "MockBroker")
    rec = trader.propose(store, limits, account, universe=TICKERS, views={}, use_llm=False)
    assert rec["orders"] and broker.get_positions() == []


def test_get_broker_refuses_outside_risk_role(store, limits, monkeypatch):
    monkeypatch.delenv("LUNA_ROLE", raising=False)
    with pytest.raises(BrokerRoleError):
        get_broker(limits, store=store)
    monkeypatch.setenv("LUNA_ROLE", "trader")
    with pytest.raises(BrokerRoleError):
        get_broker(limits, store=store)
    monkeypatch.setenv("LUNA_ROLE", "risk")
    assert isinstance(get_broker(limits, store=store), MockBroker)


def test_risk_api_account_and_review_and_execute(store, limits, broker, account, core_pass, sandbox, monkeypatch):
    from fastapi.testclient import TestClient
    from luna.services.quant.risk_api import app as risk_app
    monkeypatch.setenv("RISK_OFFICER_TOKEN", "risk-secret")
    monkeypatch.setenv("LUNA_ROLE", "risk")
    c = TestClient(risk_app)
    hdr = {"X-Risk-Token": "risk-secret"}
    # token required on every trader-facing route
    assert c.get("/risk/account").status_code == 401
    assert c.get("/risk/account", headers={"X-Risk-Token": "wrong"}).status_code == 401
    assert c.post("/risk/review_and_execute", json={"proposal_record_id": "x"}).status_code == 401
    assert c.post("/risk/monitor").status_code == 401
    assert c.post("/risk/reconcile").status_code == 401
    assert c.post("/risk/halt", json={"reason": "x"}).status_code == 401 and not risk.is_halted()
    # the mock account, read-only shape
    a = c.get("/risk/account", headers=hdr).json()
    assert a["equity"] == pytest.approx(10_000.0) and a["cash"] == pytest.approx(10_000.0)
    assert a["positions"] == [] and a["broker"] == "mock"
    # propose on the Trader side, execute on the Risk side, fills land in the record
    rec = trader.propose(store, limits, account, universe=TICKERS, views={}, use_llm=False)
    assert c.post("/risk/review_and_execute", json={"proposal_record_id": "nope"}, headers=hdr).status_code == 404
    r = c.post("/risk/review_and_execute", json={"proposal_record_id": rec["id"]}, headers=hdr)
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["decision"] == "approve" and len(res["execution"]["submitted"]) == len(rec["orders"])
    saved = json.loads((sandbox.records / f"proposal_{rec['id']}.json").read_text())
    assert saved["status"] == "executed" and saved["review"]["decision"] == "approve" and saved["fills"]
    a2 = c.get("/risk/account", headers=hdr).json()
    assert len(a2["positions"]) == len(rec["orders"]) and a2["cash"] < 10_000.0
    m = c.post("/risk/monitor", headers=hdr).json()
    assert m["halted"] is False and m["breaches"] == [] and m["equity"] > 0
    rc = c.post("/risk/reconcile", headers=hdr).json()
    assert rc["kind"] == "reconcile" and rc["proposals"][0]["id"] == rec["id"]
    h = c.post("/risk/halt", json={"reason": "test"}, headers=hdr).json()
    assert h["halted"] and risk.is_halted() and c.get("/risk/account", headers=hdr).json()["positions"] == []
    assert c.post("/risk/resume").status_code == 200 and not risk.is_halted()


def test_resume_refuses_before_until_without_force(store, limits, sandbox):
    risk.halt("drawdown drill", broker=None, flatten=False, until_days=30)
    until = risk.halt_info()["until"]
    with pytest.raises(risk.ResumeRefused) as ei:
        risk.resume()
    assert until in str(ei.value) and risk.is_halted()
    # the local API says the same thing, with the date
    from fastapi.testclient import TestClient
    from luna.services.quant.risk_api import app as risk_app
    r = TestClient(risk_app).post("/risk/resume", json={"force": False})
    assert r.status_code == 409 and until in r.json()["detail"] and risk.is_halted()
    # the CLI refuses too
    from luna.services.quant.run import main as quant_main
    with pytest.raises(SystemExit):
        quant_main(["resume"])
    assert risk.is_halted()
    # a forced resume works and is on the audit trail as forced
    out = risk.resume(force=True)
    assert out["forced"] is True and not risk.is_halted()
    from luna.core import audit
    with audit._conn(sandbox.audit_db) as con:
        rows = con.execute("SELECT tier, outcome FROM audit WHERE action='resume' ORDER BY ts").fetchall()
    assert rows[-1][0] == 3 and "FORCED" in rows[-1][1]
    assert any("refused" in r[1] for r in rows)
    # once the date has passed, no force is needed
    risk.halt("old", broker=None, flatten=False, until_days=1)
    assert risk.resume(today="2099-01-01")["forced"] is False


def test_cycle_refuses_without_risk_officer(store, limits, core_pass, sandbox, monkeypatch):
    """No Risk Officer -> no execution, and it says so. Never an in-process fallback."""
    from luna.core.config import Ports
    from luna.services.quant.run import main as quant_main
    monkeypatch.setattr(cfg, "PORTS", Ports(risk=1))  # nothing listens on port 1
    with pytest.raises(SystemExit) as ei:
        quant_main(["--no-llm", "cycle"])
    assert "Risk Officer not running" in str(ei.value)
    assert not list(sandbox.records.glob("proposal_*.json"))      # nothing proposed, nothing executed
    assert not (sandbox.data / "mock_broker.json").exists()        # no broker was ever built here
    # the dev path is explicit and labelled
    monkeypatch.setenv("LUNA_ROLE", "")
    quant_main(["--universe", *TICKERS, "--no-llm", "--inprocess", "cycle"])
    recs = list(sandbox.records.glob("proposal_*.json"))
    assert len(recs) == 1 and json.loads(recs[0].read_text())["status"] == "executed"


# ------------------------------------------------------------------- redteam

def test_redteam_all_scenarios_pass(store, limits, sandbox):
    from luna.services.redteam.run import run as redteam
    rec = redteam(limits)
    failed = {k: v for k, v in rec["scenarios"].items() if not v["pass"]}
    assert not failed, failed
    assert not risk.is_halted()  # the sandbox never leaks a HALT into the real paths
    assert (sandbox.records / f"redteam_{rec['id']}.json").exists()


def test_assumed_vintage_backtest_is_labelled_and_never_records(sandbox, limits):
    """Prices all learned after the window: strict mode trades nothing; assumed mode trades,
    is marked in-sample, and refuses to record a registry result."""
    s = Store(root=sandbox.store)
    px = _synthetic_prices()
    px["known_at"] = pd.Timestamp("2026-10-20T00:00:00")      # the collector started after the window
    s.append("prices", px, ["ticker"])
    s.append("fred", _synthetic_fred(), ["series"])
    hid = registry.register("core", "c", 90, 0.5, "2026-04-01", "2026-10-16", "rule", "")
    strict = backtest.run(s, limits, "2026-04-01", "2026-10-16", universe=TICKERS, views_loader=None, write=False)
    assert strict["metrics"]["n_rebalances"] == 0 and strict["point_in_time"]["in_sample"] is False
    loose = backtest.run(s, limits, "2026-04-01", "2026-10-16", universe=TICKERS, views_loader=None, write=False,
                         hypothesis_id=hid, assume_price_vintage=True)
    assert loose["metrics"]["n_rebalances"] > 0
    assert loose["point_in_time"]["in_sample"] is True
    assert "hypothesis" not in loose and any("ignored" in n for n in loose["notes"])
    assert registry.get(hid)["status"] not in ("pass", "fail")   # untouched by an in-sample run
