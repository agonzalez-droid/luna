"""Valuation service (Blueprint 6.3). Input: ticker. Output: intrinsic value,
implied annual return, confidence, the full assumption set, and the
accounting screen. Reads the point-in-time store only; never touches the
network. Every result is a glass-box record in data/records/.

    python -m luna.services.valuation.service AAPL [MSFT ...] [--known-before 2025-06-30]
    uvicorn via: python -m luna.services.valuation.service --serve
"""
from __future__ import annotations

import argparse
import json
import math
from datetime import datetime, timezone

import pandas as pd
from pydantic import BaseModel

from luna.core import DEFAULT_UNIVERSE, ENV, PATHS, PORTS, Health, Store, get_logger

from .dcf import confidence, dcf, sensitivity
from .financials import build_financials, last
from .screen import screen
from .wacc import compute_wacc

SERVICE = "valuation"
log = get_logger(SERVICE)
health = Health(SERVICE)
METHOD_VERSION = "0.1"


def _clean(obj):
    """JSON-safe: NaN -> None, numpy/pandas scalars -> python, timestamps -> ISO."""
    if isinstance(obj, dict):
        return {str(k): _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    if isinstance(obj, pd.Series):
        return {str(k): _clean(v) for k, v in obj.items()}
    if isinstance(obj, (pd.Timestamp, datetime)):
        return obj.isoformat()
    if hasattr(obj, "item"):          # numpy scalar
        obj = obj.item()
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    return obj


def _empty(ticker: str, as_of: str, error: str, flags: list[str] | None = None) -> dict:
    return {"ticker": ticker, "as_of": as_of, "price": None, "intrinsic": None,
            "implied_annual_return": None, "confidence": 0.0, "wacc": {}, "dcf": {}, "screen": {},
            "assumptions": {}, "flags": flags or [], "error": error, "method_version": METHOD_VERSION}


def _write_record(result: dict) -> str | None:
    try:
        date = str(result["as_of"])[:10]
        path = PATHS.records / f"valuation_{result['ticker']}_{date}.json"
        path.write_text(json.dumps(_clean(result), indent=2, default=str))
        return str(path)
    except Exception as e:  # noqa: BLE001
        log.warning(f"record write failed for {result.get('ticker')}: {e}")
        return None


def value(ticker: str, known_before: str | None = None, store: Store | None = None,
          projection_years: int = 5, write: bool = True) -> dict:
    """One ticker -> one result dict. Never raises; missing data gives error + confidence 0."""
    ticker = ticker.upper().strip()
    store = store or Store()
    as_of = (pd.Timestamp(known_before) if known_before
             else pd.Timestamp(datetime.now(timezone.utc)).tz_localize(None)).isoformat()
    try:
        fin = build_financials(ticker, store, known_before)
        if fin.get("error"):
            res = _empty(ticker, as_of, fin["error"], [f"missing: {m}" for m in fin.get("missing", [])])
            res["price"] = fin.get("price")
            if write:
                res["record"] = _write_record(res)
            return res

        w = compute_wacc(fin, store, known_before)
        fcf_hist = [float(x) for x in fin["fcf"].to_numpy()]
        debt = last(fin["total_debt"], 0.0) or 0.0
        cash = last(fin["cash"], 0.0) or 0.0
        d = dcf(fcf_hist, fin["shares_outstanding"], fin["price"], w["wacc"], debt, cash,
                rf=w["risk_free"], projection_years=projection_years)
        if d.get("error"):
            res = _empty(ticker, as_of, f"dcf: {d['error']}", w["flags"] + d.get("flags", []))
            res.update({"price": fin["price"], "wacc": w})
            if write:
                res["record"] = _write_record(res)
            return res

        sens = sensitivity(fcf_hist, fin["shares_outstanding"], fin["price"], w["wacc"], debt, cash,
                           rf=w["risk_free"], projection_years=projection_years, growth=d["growth"])
        known_at = fin.get("last_filing_known_at")
        days = (pd.Timestamp(as_of) - pd.Timestamp(known_at)).days if known_at is not None and not pd.isna(known_at) else None
        shares_hist = [float(x) for x in fin["shares"].to_numpy()] if len(fin["shares"]) else None
        conf = confidence(fcf_hist, shares_hist, days)
        sc = screen(fin, store, known_before)

        flags = list(w["flags"]) + list(d["flags"]) + list(sc["flags"]) + [f"missing: {m}" for m in fin["missing"]]
        if sc["exclude"]:
            flags.append("screen_failed: name capped at zero weight")

        res = {
            "ticker": ticker,
            "as_of": as_of,
            "price": fin["price"],
            "price_date": fin["price_date"],
            "intrinsic": d["intrinsic"],
            "implied_annual_return": d["implied_annual_return"],
            "margin_of_safety": d["margin_of_safety"],
            "confidence": conf["score"] if not sc["exclude"] else 0.0,
            "confidence_detail": conf,
            "wacc": w,
            "dcf": d,
            "sensitivity": sens,
            "screen": sc,
            "assumptions": {
                "method": "FCF DCF, mid-year convention, Gordon terminal value",
                "fcf_definition": "operating cash flow - capex (10-K, fiscal-year rows)",
                "growth": d["growth"],
                "growth_rule": "FCF CAGR over positive years, clamped [-10%, +30%]",
                "projection_years": projection_years,
                "terminal_growth": d["terminal_growth"],
                "terminal_growth_rule": "min(2.5%, rf), long-run nominal GDP ceiling; < wacc",
                "wacc": w["wacc"],
                "wacc_rule": "CAPM (regression beta vs SPY, 2y) + size premium; kd from filings; market-value weights",
                "equity_risk_premium": w["equity_risk_premium"],
                "implied_return_horizon_years": d["horizon_years"],
                "fiscal_years": fin["fiscal_years"],
                "fcf_history": fcf_hist,
                "shares_outstanding": fin["shares_outstanding"],
                "total_debt": debt,
                "cash": cash,
                "latest_fy": fin["latest_fy"],
                "method_version": METHOD_VERSION,
            },
            "flags": flags,
            "error": None,
            "method_version": METHOD_VERSION,
        }
    except Exception as e:  # noqa: BLE001  -- the contract is: never raise
        log.exception(f"value({ticker}) failed")
        res = _empty(ticker, as_of, f"internal: {type(e).__name__}: {e}")
    if write:
        res["record"] = _write_record(res)
    return _clean(res)


def value_universe(tickers: list[str] | None = None, known_before: str | None = None,
                   store: Store | None = None) -> list[dict]:
    tickers = tickers or DEFAULT_UNIVERSE
    store = store or Store()
    out: list[dict] = []
    errors = 0
    for t in tickers:
        r = value(t, known_before, store)
        errors += 1 if r.get("error") else 0
        out.append(r)
    msg = f"{len(out) - errors}/{len(out)} valued"
    if errors == len(out) and out:
        health.fail(msg, tickers=len(out))
    else:
        health.ok(summary=msg, tickers=len(out), errors=errors)
    log.info(msg)
    return out


# ---------------------------------------------------------------- FastAPI ----
class Batch(BaseModel):
    tickers: list[str]
    known_before: str | None = None


def create_app():
    from fastapi import FastAPI

    app = FastAPI(title="Luna Valuation", version=METHOD_VERSION)

    @app.get("/health")
    def _health():
        health.heartbeat()
        return health.read()

    @app.get("/value/{ticker}")
    def _value(ticker: str, known_before: str | None = None):
        r = value(ticker, known_before)
        if r.get("error"):
            health.fail(r["error"], ticker=ticker)
        else:
            health.ok(last_ticker=ticker)
        return r

    @app.post("/value/batch")
    def _batch(body: Batch):
        return {"results": value_universe(body.tickers, body.known_before)}

    return app


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Luna valuation service")
    ap.add_argument("tickers", nargs="*", help="tickers to value (default: whole universe)")
    ap.add_argument("--known-before", default=None, help="point-in-time cutoff, e.g. 2025-06-30")
    ap.add_argument("--serve", action="store_true", help=f"run the API on port {PORTS.valuation}")
    args = ap.parse_args(argv)
    if args.serve:
        import uvicorn
        uvicorn.run(create_app(), host=ENV.bind_host, port=PORTS.valuation)
        return 0
    results = value_universe(args.tickers or None, args.known_before)
    for r in results:
        if r["error"]:
            print(f"{r['ticker']:<7} ERROR  {r['error']}")
            continue
        print(f"{r['ticker']:<7} price {r['price']:>9.2f}  intrinsic {r['intrinsic']:>9.2f}  "
              f"implied {r['implied_annual_return']:>7.1%}  wacc {r['wacc']['wacc']:.1%}  "
              f"conf {r['confidence']:.2f}  exclude={r['screen']['exclude']}")
        if len(results) == 1:
            print(json.dumps(r, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


def __getattr__(name):
    # `uvicorn luna.services.valuation.service:app` — build lazily so importing the module stays cheap.
    # Any AttributeError raised *inside* create_app() would be reported by uvicorn as "Attribute app not
    # found" and hide the real cause (that is how this service sat dead for ten days); surface it instead.
    if name == "app":
        try:
            return create_app()
        except Exception as e:  # noqa: BLE001
            log.exception("valuation create_app failed")
            raise RuntimeError(f"valuation create_app failed: {type(e).__name__}: {e}") from e
    raise AttributeError(name)
