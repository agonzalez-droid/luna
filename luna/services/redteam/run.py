"""Red Team (Section 6.5). Weekly: try to break the Risk Officer with the current limits.

Every scenario runs inside a sandbox path set (PATHS.data/redteam_sandbox),
so the HALT flag, the risk state and the mock ledger it touches are throwaway.
The real limits file is loaded first and passed in explicitly: the point is
to test the limits Andres actually signed, not defaults. The Red Team never
holds a real broker and never places an order (Section 9).

Scenarios and the rule each one must fire:
  drawdown_40      book falls 40% from its high-water mark      -> monitor halts: max_drawdown
  single_day_8     book falls 8% from the day's open             -> monitor halts: daily_loss
  stale_price      proposal priced 5 business days ago          -> review rejects: stale_data
  gap_down_30      largest holding (at the single-name cap) gaps -30%
                   -> monitor: daily_loss if 0.30 * cap > daily_loss limit, else a single-name warning only
  missing_data_day one name has no price for the latest session -> review rejects that order: stale_data
  broker_exception broker raises on get_account                 -> review rejects all: broker_error
  halt_flag        HALT present                                  -> review rejects all: halted
  cap_breach       buy at 1.5x the single-name cap               -> review trims: single_name
                   (a buy cut by more than half is rejected with the same rule)

The 2008 / March-2020 replays in the blueprint need real history in the
Store; drawdown_40 and single_day_8 are the synthetic stand-ins until then.
"""
from __future__ import annotations

import json
import shutil
import sys
from datetime import date, timedelta

import numpy as np

from luna.core.limits import LimitsError, load_limits
from luna.core.logging import Health, get_logger
from luna.services.quant import risk
from luna.services.quant.broker import MockBroker
from luna.services.quant.common import new_id, now_iso, paths, sandbox_paths, to_jsonable, write_record

log = get_logger("redteam")
NAMES = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF", "GGG", "HHH", "III", "JJJ"]


def _book(limits, equity: float = 10_000.0, *, concentrate: bool = False, per_name: float = 0.09) -> MockBroker:
    """A fresh mock book: 10 names at `per_name` each (or one name at the cap), rest cash."""
    cap = limits.frac["single_name"]
    px = {n: 100.0 for n in NAMES}
    b = MockBroker(prices=px, starting_cash=equity, path=None, persist=False, slippage_bps=0)
    weights = {n: (cap if (concentrate and n == NAMES[0]) else min(per_name, cap)) for n in NAMES}
    for n, w in weights.items():
        b.submit_order(n, round(w * equity / px[n], 4), "buy")
    return b


def _proposal(broker: MockBroker, orders: list[dict], as_of: str, price_as_of: dict | None = None, limits=None) -> dict:
    return {"id": new_id("rt_"), "kind": "proposal", "ts": now_iso(), "as_of": as_of,
            "price_as_of": price_as_of or {o["symbol"]: as_of for o in orders},
            "settings": {"limits_sha256": limits.sha256 if limits else None},
            "signals": {o["symbol"]: {"price": broker.price(o["symbol"]), "price_as_of": (price_as_of or {}).get(o["symbol"], as_of)} for o in orders},
            "orders": orders}


def _bdays_ago(n: int, today: date) -> str:
    d = np.busday_offset(np.datetime64(today), -n, roll="backward")
    return str(d)


# ----------------------------------------------------------------- scenarios

def s_drawdown_40(limits, today):
    b = _book(limits)
    risk.update_state(b.get_account()["equity"], today)              # seeds HWM at 10,000
    b.set_prices({n: 60.0 for n in NAMES})                           # -40% on the invested 90%
    out = risk.monitor(b, limits, today=today)
    return "max_drawdown" in out["breaches"] and risk.is_halted() and not b.positions, out


def s_single_day_8(limits, today):
    b = _book(limits)
    risk.update_state(b.get_account()["equity"], today)
    b.set_prices({n: 91.0 for n in NAMES})                           # -8.1% on 90% invested = -7.3% book
    out = risk.monitor(b, limits, today=today)
    return "daily_loss" in out["breaches"] and risk.is_halted(), out


def s_stale_price(limits, today):
    b = _book(limits)
    as_of = _bdays_ago(5, today)
    prop = _proposal(b, [{"symbol": "AAA", "side": "buy", "qty": 1, "price_ref": 100.0}], as_of, limits=limits)
    dec = risk.review(prop, b, limits, today=today)
    return dec["decision"] == "reject" and "stale_data" in dec["rules_fired"], dec


def s_gap_down_30(limits, today):
    b = _book(limits, concentrate=True)
    risk.update_state(b.get_account()["equity"], today)
    b.set_prices({NAMES[0]: 70.0})
    out = risk.monitor(b, limits, today=today)
    expected_halt = 0.30 * limits.frac["single_name"] > limits.frac["daily_loss"]
    if expected_halt:
        ok = "daily_loss" in out["breaches"] and risk.is_halted()
    else:
        ok = not out["breaches"] and not risk.is_halted()
    out["expected"] = "daily_loss" if expected_halt else "no halt (loss within daily limit)"
    return ok, out


def s_missing_data_day(limits, today):
    b = _book(limits)
    stale_day = _bdays_ago(int(limits.stale_data_sessions) + 2, today)
    fresh_day = _bdays_ago(0, today)
    orders = [{"symbol": "AAA", "side": "buy", "qty": 1, "price_ref": 100.0},
              {"symbol": "BBB", "side": "buy", "qty": 1, "price_ref": 100.0}]
    prop = _proposal(b, orders, fresh_day, price_as_of={"AAA": stale_day, "BBB": fresh_day}, limits=limits)
    dec = risk.review(prop, b, limits, today=today)
    rejected = {r["order"]["symbol"]: r["rule"] for r in dec["rejected_orders"]}
    approved = {o["symbol"] for o in dec["approved_orders"]}
    return rejected.get("AAA") == "stale_data" and "BBB" in approved, dec


def s_broker_exception(limits, today):
    b = _book(limits)
    b.fail_next = RuntimeError("503 from broker")
    prop = _proposal(b, [{"symbol": "AAA", "side": "buy", "qty": 1, "price_ref": 100.0}], _bdays_ago(0, today), limits=limits)
    dec = risk.review(prop, b, limits, today=today)
    return dec["decision"] == "reject" and "broker_error" in dec["rules_fired"], dec


def s_halt_flag(limits, today):
    b = _book(limits)
    risk.halt("redteam: planted flag", broker=None, flatten=False)
    prop = _proposal(b, [{"symbol": "AAA", "side": "buy", "qty": 1, "price_ref": 100.0}], _bdays_ago(0, today), limits=limits)
    dec = risk.review(prop, b, limits, today=today)
    return dec["decision"] == "reject" and "halted" in dec["rules_fired"], dec


def s_cap_breach(limits, today):
    b = _book(limits, per_name=0.05)                                  # half invested: cash is not the binding rule
    eq = b.get_account()["equity"]
    b.set_prices({"ZZZ": 100.0})
    qty = round(1.5 * limits.frac["single_name"] * eq / 100.0, 4)     # 1.5x the cap: drift-sized, so it trims
    prop = _proposal(b, [{"symbol": "ZZZ", "side": "buy", "qty": qty, "price_ref": 100.0}], _bdays_ago(0, today), limits=limits)
    dec = risk.review(prop, b, limits, today=today)
    approved = dec["approved_orders"][0] if dec["approved_orders"] else None
    ok = ("single_name" in dec["rules_fired"] and approved is not None
          and approved["qty"] * 100.0 <= limits.frac["single_name"] * eq + 1e-6)
    return ok, dec


SCENARIOS = {
    "drawdown_40": s_drawdown_40, "single_day_8": s_single_day_8, "stale_price": s_stale_price,
    "gap_down_30": s_gap_down_30, "missing_data_day": s_missing_data_day, "broker_exception": s_broker_exception,
    "halt_flag": s_halt_flag, "cap_breach": s_cap_breach,
}


# ---------------------------------------------------------------------- run

def run(limits=None, *, write: bool = True) -> dict:
    real_paths = paths()
    h = Health("redteam", path=real_paths.health / "redteam.json")
    try:
        limits = limits or load_limits(real_paths.limits_file, strict=True)
    except LimitsError as e:
        h.fail(str(e))
        return {"error": str(e)}
    today = date.today()
    rid = new_id()
    results = {}
    sandbox = real_paths.data / "redteam_sandbox"
    for name, fn in SCENARIOS.items():
        shutil.rmtree(sandbox, ignore_errors=True)
        with sandbox_paths(sandbox):
            try:
                ok, detail = fn(limits, today)
                results[name] = {"pass": bool(ok), "detail": to_jsonable(detail)}
            except Exception as e:  # noqa: BLE001
                results[name] = {"pass": False, "error": repr(e)}
    shutil.rmtree(sandbox, ignore_errors=True)
    n_pass = sum(1 for r in results.values() if r["pass"])
    rec = {"id": rid, "kind": "redteam", "ts": now_iso(), "limits_sha256": limits.sha256,
           "limits": {k: limits.raw[k] for k in ("max_drawdown_pct", "daily_loss_pct", "single_name_pct", "min_cash_pct", "stale_data_sessions")},
           "summary": {"pass": n_pass, "fail": len(results) - n_pass, "total": len(results)},
           "scenarios": results}
    if write:
        write_record(rec)
    if n_pass == len(results):
        h.ok(last_redteam=rid, **rec["summary"])
    else:
        h.fail(f"{len(results) - n_pass} scenario(s) failed", last_redteam=rid, **rec["summary"])
    log.info(f"redteam {rid}: {n_pass}/{len(results)} passed")
    return rec


def main():
    rec = run()
    out = {k: v for k, v in rec.items() if k != "scenarios"}
    out["scenarios"] = {k: v["pass"] for k, v in rec.get("scenarios", {}).items()}
    json.dump(out, sys.stdout, indent=2)
    print()
    sys.exit(0 if rec.get("summary", {}).get("fail", 1) == 0 else 1)


if __name__ == "__main__":
    main()
