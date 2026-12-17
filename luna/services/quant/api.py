"""Luna-facing quant API (Appendix A). Exactly four things plus /health.

  GET  /health
  GET  /quant/status
  GET  /quant/explain/{record_id}
  POST /quant/research   {kind: 'dcf'|'signal', ticker?, hypothesis_id?}
  POST /quant/halt       {reason}   header X-Luna-Token == ENV.luna_halt_token

There is no buy, sell, resume, or set-limit route here, on purpose. Those
live in risk_api.py, bound to loopback, for the human.

This app runs in the Trader process and never constructs a Broker. The book
comes from GET /risk/account on the Risk Officer; /quant/halt forwards to
POST /risk/halt so the Officer flattens. If the Officer is down, halt still
writes the shared HALT flag (no flatten) and says so: the flag alone stops
every execute() and review().
"""
from __future__ import annotations

import secrets

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

from luna.core.config import DEFAULT_UNIVERSE, ENV
from luna.core.limits import LimitsError, load_limits
from luna.core.logging import Health, get_logger
from luna.core.store import Store

from . import regime as regime_mod
from . import risk, risk_client, signals
from .common import load_prices, new_id, now_iso, paths, read_record, to_jsonable, write_record

log = get_logger("quant.api")

app = FastAPI(title="Luna Quant", version="0.1")


class ResearchReq(BaseModel):
    kind: str
    ticker: str | None = None
    hypothesis_id: str | None = None


class HaltReq(BaseModel):
    reason: str


def _limits():
    try:
        return load_limits(paths().limits_file, strict=True), None
    except LimitsError as e:
        return None, str(e)


def _store() -> Store:
    return Store(root=paths().store)


def _latest_proposal() -> dict | None:
    files = sorted(paths().records.glob("proposal_*.json"), key=lambda p: p.stat().st_mtime)
    if not files:
        return None
    return read_record(files[-1].stem.split("_", 1)[1])


@app.get("/health")
def health():
    h = Health("quant", path=paths().health / "quant.json").read()
    return {"service": "quant", "last_run": h.get("last_run"), "last_success": h.get("last_success"),
            "error": h.get("error"), "heartbeat": h.get("heartbeat")}


@app.get("/quant/status")
def status():
    limits, err = _limits()
    out = {"equity": None, "cash": None, "positions": [], "pnl_day": None, "pnl_total": None, "drawdown": None,
           "regime": None, "open_orders": [], "halted": risk.is_halted(), "last_data_ts": None,
           "limits_version": getattr(limits, "version", None), "limits_error": err, "ts": now_iso()}
    if limits is not None:
        try:
            acct = risk_client.get_account()
            out.update({"equity": acct.get("equity"), "cash": acct.get("cash"), "positions": acct.get("positions") or [],
                        "open_orders": acct.get("open_orders") or []})
            st = risk.load_state()
            if st.get("day_start_equity") and acct.get("equity") is not None:
                out["pnl_day"] = round(acct["equity"] - st["day_start_equity"], 2)
            if st.get("high_water_mark") and acct.get("equity"):
                out["drawdown"] = round(acct["equity"] / st["high_water_mark"] - 1, 6)
            hwm0 = st.get("starting_equity")
            if hwm0:
                out["pnl_total"] = round(acct["equity"] - hwm0, 2)
        except Exception as e:  # noqa: BLE001  (RiskOfficerUnavailable included: status still answers)
            out["broker_error"] = str(e)
    try:
        df = _store().query("SELECT max(as_of) AS d, max(known_at) AS k FROM prices")
        out["last_data_ts"] = {"as_of": str(df["d"].iloc[0]), "known_at": str(df["k"].iloc[0])}
    except Exception:  # noqa: BLE001
        pass
    last = _latest_proposal()
    if last:
        out["regime"] = (last.get("regime") or {}).get("regime")
        out["last_proposal"] = {"id": last["id"], "ts": last["ts"], "status": last.get("status")}
    out["halt"] = risk.halt_info()
    return to_jsonable(out)


@app.get("/quant/explain/{record_id}")
def explain(record_id: str):
    rec = read_record(record_id)
    if rec is None:
        raise HTTPException(404, "no such record")
    return rec


@app.post("/quant/research")
def research(req: ResearchReq):
    """Tier 1: runs a valuation or a signal snapshot and writes a record. Never trades."""
    rid = new_id()
    kind = req.kind.lower()
    if kind == "dcf":
        if not req.ticker:
            raise HTTPException(400, "ticker required for kind=dcf")
        t = req.ticker.upper()
        views, src = signals.views_from_valuation([t])
        v = views.get(t)
        if not v:
            summary = f"No valuation available for {t} (source: {src})."
            numbers, assumptions = {}, {}
        else:
            summary = (f"{t}: price {v.get('price')}, intrinsic {v.get('intrinsic')}, implied annual return "
                       f"{v.get('implied_return')}, confidence {v.get('confidence')}"
                       + (", EXCLUDED by accounting screen" if v.get("exclude") else "") + f". Source: {src}.")
            numbers = {k: v.get(k) for k in ("price", "intrinsic", "implied_return", "confidence")}
            assumptions = {"exclude": v.get("exclude"), "as_of": v.get("as_of"), "error": v.get("error")}
    elif kind == "signal":
        store = _store()
        universe = [req.ticker.upper()] + [t for t in DEFAULT_UNIVERSE if t != req.ticker.upper()] if req.ticker else DEFAULT_UNIVERSE
        prices = load_prices(store, tickers=universe)
        reg = regime_mod.classify(store, prices) if not prices.empty else {"regime": None, "inputs": {}}
        numbers = {"regime_inputs": reg.get("inputs", {})}
        assumptions = {"regime_rules": "see regime.py docstring"}
        if not prices.empty:
            try:
                eq = signals.equilibrium_returns(prices)
                numbers["equilibrium_returns"] = {t: round(float(v), 4) for t, v in eq["prior"].items()}
                assumptions["market_caps_available"] = eq["market_caps_available"]
            except ValueError as e:
                assumptions["error"] = str(e)
        summary = f"Regime {reg.get('regime')}; {len(prices.columns) if not prices.empty else 0} names priced."
        if req.hypothesis_id:
            from . import registry
            h = registry.get(req.hypothesis_id)
            numbers["hypothesis"] = h
            summary += f" Hypothesis {req.hypothesis_id}: {h['status'] if h else 'not found'}."
    else:
        raise HTTPException(400, "kind must be 'dcf' or 'signal'")
    rec = to_jsonable({"id": rid, "kind": "research", "ts": now_iso(), "request": req.model_dump(),
                       "summary": summary, "numbers": numbers, "assumptions": assumptions})
    write_record(rec)
    return {"summary": summary, "numbers": rec["numbers"], "assumptions": rec["assumptions"], "record_id": rid}


@app.post("/quant/halt")
def halt(req: HaltReq, x_luna_token: str | None = Header(default=None)):
    """Luna's one money-adjacent power. Token is scope=halt only; it cannot resume."""
    expected = ENV.luna_halt_token
    if not x_luna_token or not expected or not secrets.compare_digest(x_luna_token, expected):
        raise HTTPException(401, "missing or invalid X-Luna-Token")
    reason = f"luna: {req.reason}"
    try:
        return risk_client.halt(reason)
    except risk_client.RiskOfficerUnavailable as e:
        # The Officer is down, so nobody can flatten. The flag alone stops all execution;
        # write it here (shared disk) rather than report failure and leave trading enabled.
        log.error(f"halt: risk officer unavailable, flagging without flatten: {e}")
        info = risk.halt(reason, broker=None, flatten=False)
        return {"halted": True, "flattened_positions": [], "ts": info["ts"],
                "flatten_error": f"not flattened: {e}"}
