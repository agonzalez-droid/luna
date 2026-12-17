"""Collector entry point: one-shot CLI, or a scheduled service with /health.

    python -m luna.services.collector.run --once [--premarket] [--tickers AAPL,MSFT]
    python -m luna.services.collector.run --serve

Health is written on every run. A validation failure is reported as a *fail*,
not an ok-with-warnings: the Trader halts on a failed collector, and a store
with known holes should halt it.
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta

import pandas as pd

from luna.core import BENCHMARK, DEFAULT_UNIVERSE, ENV, PORTS, SCHEDULE, TZ_LOCAL, Health, Store, get_logger

from . import corporate_actions, edgar, fred, prices
from .validate import validate

log = get_logger("collector")

DS_PRICES = "prices"
DS_FRED = "fred"
DS_FACTS = "edgar_facts"
DS_FILINGS = "edgar_filings"

FULL_UNIVERSE: list[str] = DEFAULT_UNIVERSE + [BENCHMARK]


HISTORY_DAYS = 3 * 365 + 45   # the Trader looks back 3 years (trader.LOOKBACK_DAYS) and the regime gate needs ~200 sessions of warm-up


def _price_starts(universe: list[str], store: Store) -> dict[date, list[str]]:
    """Start date per ticker, grouped so one request covers every ticker with the same start.

    A ticker the store already holds gets a 10-day overlap past its own newest bar (the store
    drops what it already knows). A ticker new to the universe gets the full history; using the
    universe-wide max(as_of) here is what left 18 of 21 names with ten days of bars.
    """
    full = date.today() - timedelta(days=HISTORY_DAYS)
    known: dict[str, date] = {}
    if DS_PRICES in store.datasets():
        span = store.query(f"SELECT ticker, min(as_of) lo, max(as_of) hi FROM {DS_PRICES} GROUP BY ticker")
        for t, lo, h in zip(span["ticker"], span["lo"], span["hi"]):
            # A ticker whose history starts well after the window began is thin (added late, or a
            # source that only served a few weeks): pull the whole window again, the store dedupes.
            if pd.notna(h) and pd.notna(lo) and pd.Timestamp(lo).date() <= full + timedelta(days=30):
                known[t] = (pd.Timestamp(h) - timedelta(days=10)).date()
    groups: dict[date, list[str]] = {}
    for t in universe:
        groups.setdefault(known.get(t, full), []).append(t)
    return groups


def _pull_prices(universe: list[str], store: Store, counts: dict, issues: list[str]) -> pd.DataFrame:
    frames = [prices.fetch(ts, start=start) for start, ts in _price_starts(universe, store).items()]
    frames = [f for f in frames if not f.empty]
    df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=prices.COLUMNS)
    counts[DS_PRICES] = store.append(DS_PRICES, df, prices.KEYS)
    missing = sorted(set(universe) - set(df["ticker"].unique()))
    if missing:
        issues.append(f"prices: no bars returned for {', '.join(missing)} ({prices.source_name()})")
    return df


def _pull_fred(store: Store, counts: dict) -> pd.DataFrame:
    df = fred.fetch()
    counts[DS_FRED] = store.append(DS_FRED, df, fred.KEYS)
    return df


def _pull_edgar(universe: list[str], store: Store, counts: dict, issues: list[str]) -> None:
    facts_n = filings_n = 0
    for t in universe:
        if t == BENCHMARK:
            continue  # an ETF has no XBRL financials worth storing
        try:
            cik = edgar.ticker_to_cik(t)
            facts_n += store.append(DS_FACTS, edgar.company_facts(cik, t), edgar.FACT_KEYS)
            filings_n += store.append(DS_FILINGS, edgar.recent_filings(cik, t), edgar.FILING_KEYS)
        except Exception as e:  # noqa: BLE001
            log.warning(f"edgar {t} failed: {e}")
            issues.append(f"edgar: {t} failed ({type(e).__name__})")
    counts[DS_FACTS], counts[DS_FILINGS] = facts_n, filings_n


def _finish(health: Health, counts: dict, issues: list[str], mode: str) -> dict:
    rows = int(sum(counts.values()))
    result = {"ok": not issues, "mode": mode, "rows": rows, "rows_by_dataset": counts,
              "issues": issues, "price_source": prices.source_name()}
    if issues:
        health.fail(f"{len(issues)} issue(s); first: {issues[0]}", **result)
        log.warning(f"{mode}: {len(issues)} issue(s)", extra={"extra": result})
    else:
        health.ok(**result)
        log.info(f"{mode}: ok, {rows} rows", extra={"extra": result})
    return result


def run_premarket(universe: list[str] | None = None, store: Store | None = None,
                  health: Health | None = None) -> dict:
    """Prices + macro only. Fast enough to run before the open."""
    universe = universe or FULL_UNIVERSE
    store, health = store or Store(), health or Health("collector")
    counts: dict[str, int] = {}
    issues: list[str] = []
    try:
        px = _pull_prices(universe, store, counts, issues)
        fr = _pull_fred(store, counts)
        issues += validate(px, fr)["issues"]
    except Exception as e:  # noqa: BLE001
        log.exception("premarket run crashed")
        issues.append(f"crash: {type(e).__name__}: {e}")
    return _finish(health, counts, issues, "premarket")


def run_full(universe: list[str] | None = None, store: Store | None = None,
             health: Health | None = None) -> dict:
    """Nightly: prices, macro, EDGAR facts and filings, then validate."""
    universe = universe or FULL_UNIVERSE
    store, health = store or Store(), health or Health("collector")
    counts: dict[str, int] = {}
    issues: list[str] = []
    try:
        px = _pull_prices(universe, store, counts, issues)
        fr = _pull_fred(store, counts)
        _pull_edgar(universe, store, counts, issues)
        # Splits/dividends from Alpaca when keys exist; without them the frame is empty and a
        # halving close stays an issue (the validator cannot tell a split from a crash).
        ca = corporate_actions._pull_corporate_actions(universe, store, counts, issues)
        issues += validate(px, fr, actions=ca if ca is not None and not ca.empty else None)["issues"]
    except Exception as e:  # noqa: BLE001
        log.exception("full run crashed")
        issues.append(f"crash: {type(e).__name__}: {e}")
    return _finish(health, counts, issues, "full")


# ------------------------------------------------------------------- serve

def build_app():
    from fastapi import FastAPI

    app = FastAPI(title="luna-collector")

    @app.get("/health")
    def health() -> dict:
        return Health("collector").read()

    @app.get("/summary")
    def summary() -> dict:
        return {k: {kk: str(vv) for kk, vv in v.items()} for k, v in Store().summary().items()}

    return app


def _hhmm(s: str) -> tuple[int, int]:
    h, m = s.split(":")
    return int(h), int(m)


def serve(universe: list[str] | None = None) -> None:
    import uvicorn
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.triggers.cron import CronTrigger

    health = Health("collector")
    sched = BackgroundScheduler(timezone=TZ_LOCAL)
    ph, pm = _hhmm(SCHEDULE.premarket_refresh)
    fh, fm = _hhmm(SCHEDULE.collector_full)
    sched.add_job(run_premarket, CronTrigger(day_of_week="mon-fri", hour=ph, minute=pm, timezone=TZ_LOCAL),
                  kwargs={"universe": universe}, id="premarket", misfire_grace_time=3600)
    sched.add_job(run_full, CronTrigger(hour=fh, minute=fm, timezone=TZ_LOCAL),
                  kwargs={"universe": universe}, id="full", misfire_grace_time=3600)
    sched.add_job(health.heartbeat, "interval", minutes=30, id="heartbeat")
    sched.start()
    health.heartbeat()
    log.info(f"collector serving on :{PORTS.collector}; premarket {SCHEDULE.premarket_refresh}, "
             f"full {SCHEDULE.collector_full} ({TZ_LOCAL.key})")
    try:
        uvicorn.run(build_app(), host=ENV.bind_host, port=PORTS.collector, log_level="warning")
    finally:
        sched.shutdown(wait=False)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="luna.services.collector.run")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true", help="run one pull and exit")
    mode.add_argument("--serve", action="store_true", help="run the scheduler + /health API")
    ap.add_argument("--premarket", action="store_true", help="with --once: prices + FRED only")
    ap.add_argument("--tickers", help="comma-separated override of the universe")
    args = ap.parse_args(argv)
    universe = [t.strip().upper() for t in args.tickers.split(",") if t.strip()] if args.tickers else None

    if args.serve:
        serve(universe)
        return 0
    result = run_premarket(universe) if args.premarket else run_full(universe)
    print(f"{result['mode']}: ok={result['ok']} rows={result['rows']} by={result['rows_by_dataset']}")
    for issue in result["issues"]:
        print(f"  - {issue}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
