"""Quant service entry point: the Trader process. Never holds a broker.

  python -m luna.services.quant.run propose   [--method hrp] [--no-llm]
  python -m luna.services.quant.run review    [--id PROPOSAL_ID]      (latest if omitted)
  python -m luna.services.quant.run cycle     propose (here) -> review + execute (Risk Officer process)
  python -m luna.services.quant.run monitor   asks the Risk Officer for one monitor pass
  python -m luna.services.quant.run reconcile asks the Risk Officer for the EOD reconcile
  python -m luna.services.quant.run backtest  --start 2022-01-01 --end 2024-12-31 [--hypothesis-id ID]
  python -m luna.services.quant.run resume    [--force]  human-only: clears HALT
  python -m luna.services.quant.run registry  list | promote ID | retire ID | register ...
  python -m luna.services.quant.run serve     [--no-risk]  Luna-facing API + Trader schedule

Two processes (blueprint 6.2, 9):
  Trader        this module + api.py. Reads the Store and the registry, writes
                proposals, reads the book through GET /risk/account. No Broker,
                no keys. broker.get_broker() refuses here (LUNA_ROLE != risk).
  Risk Officer  python -m luna.services.quant.risk_api, 127.0.0.1:PORTS.risk.
                The only process that constructs a Broker. Reviews, executes,
                monitors, reconciles, halts.

`cycle` is: propose on this side, then POST /risk/review_and_execute. If the
Risk Officer is not running, cycle fails with that message. It never falls
back to executing in-process.

`--inprocess` (dev/test only): one process plays both roles with the in-process
account adapter and executes locally. It sets LUNA_ROLE=risk for itself and
logs a loud warning. Never use it with limits.mode=live.

`serve` runs the Luna-facing API on PORTS.quant plus the 08:35 cycle schedule
and a heartbeat, and spawns the Risk Officer as a separate child process
unless --no-risk (the supervisor in scripts/start_all.* runs it as its own
`risk` process and passes --no-risk).
"""
from __future__ import annotations

import argparse
import atexit
import json
import os
import signal
import subprocess
import sys
import threading

from luna.core import config as cfg
from luna.core.config import SCHEDULE, TZ_LOCAL
from luna.core.limits import LimitsError, load_limits
from luna.core.logging import Health, get_logger
from luna.core.store import Store

from . import backtest as backtest_mod
from . import registry, risk, risk_client, trader
from .common import now_iso, paths, read_record, to_jsonable

log = get_logger("quant")
INPROCESS_BANNER = ("INPROCESS MODE: Trader and Risk Officer in ONE process with the in-process account adapter. "
                    "Dev/test only. Orders execute locally in this process.")


def _health(name: str) -> Health:
    return Health(name, path=paths().health / f"{name}.json")


def _ctx():
    """Store + limits. No broker: this is the Trader process."""
    store = Store(root=paths().store)
    limits = load_limits(paths().limits_file, strict=True)
    return store, limits


def _inprocess(args) -> bool:
    return bool(getattr(args, "inprocess", False))


def _inprocess_broker(store, limits):
    """Dev/test only: become the risk role for this process and build the broker here."""
    from .broker import RISK_ROLE, get_broker
    if str(getattr(limits, "mode", "")).lower() == "live":
        raise SystemExit("--inprocess refused: limits.mode=live. Run the Risk Officer as its own process.")
    log.warning(INPROCESS_BANNER)
    os.environ["LUNA_ROLE"] = RISK_ROLE
    return get_broker(limits, store=store)


def _account_view(args, store, limits):
    """Production: the Risk Officer answers. --inprocess: wrap a local broker's two read methods."""
    if _inprocess(args):
        return trader.InProcessAccountView(_inprocess_broker(store, limits)), True
    return trader.RemoteAccountView(), False


def _require_risk_officer() -> None:
    if not risk_client.is_up():
        raise SystemExit(f"{risk_client.NOT_RUNNING} at {risk_client.base_url()}. "
                         "Start it: python -m luna.services.quant.risk_api  (or use --inprocess for dev/test)")


def _latest_proposal_id() -> str | None:
    files = sorted(paths().records.glob("proposal_*.json"), key=lambda p: p.stat().st_mtime)
    return files[-1].stem.split("_", 1)[1] if files else None


# ------------------------------------------------------------------ commands

def cmd_propose(args) -> dict:
    h = _health("quant")
    try:
        store, limits = _ctx()
        account, _ = _account_view(args, store, limits)
        rec = trader.propose(store, limits, account, universe=args.universe, method=args.method, use_llm=not args.no_llm)
        h.ok(last_proposal=rec["id"], regime=rec["regime"]["regime"], n_orders=len(rec["orders"]))
        return rec
    except Exception as e:  # noqa: BLE001
        h.fail(str(e))
        raise


def cmd_review(args) -> dict:
    rid = getattr(args, "id", None) or _latest_proposal_id()
    if not rid:
        raise SystemExit("no proposal to review")
    if _inprocess(args):
        prop = read_record(rid)
        if prop is None:
            raise SystemExit(f"no record {rid}")
        try:
            store, limits = _ctx()
        except LimitsError:
            from .risk_api import _UnavailableBroker
            return risk.review(prop, _UnavailableBroker(), None)
        return risk.review(prop, _inprocess_broker(store, limits), limits)
    _require_risk_officer()
    return risk_client.review(rid)


def cmd_cycle(args) -> dict:
    """propose (Trader) -> review + execute (Risk Officer). Fails if the Officer is not running."""
    hq = _health("quant")
    out = {"ts": now_iso(), "mode": "inprocess" if _inprocess(args) else "two-process"}
    try:
        store, limits = _ctx()
    except LimitsError as e:
        hq.fail(str(e))
        out["error"] = str(e)
        return out
    if not _inprocess(args):
        _require_risk_officer()   # before proposing: a proposal nobody will review is noise in the records
    try:
        account, local = _account_view(args, store, limits)
        prop = trader.propose(store, limits, account, universe=args.universe, method=args.method, use_llm=not args.no_llm)
        out["proposal_id"] = prop["id"]
        hq.ok(last_proposal=prop["id"], regime=prop["regime"]["regime"], n_orders=len(prop["orders"]))
    except Exception as e:  # noqa: BLE001
        hq.fail(str(e)); out["error"] = f"propose: {e}"
        return out

    if local:
        # --inprocess: the same process plays Risk Officer. Clearly a dev path.
        hr = _health("risk_officer")
        try:
            broker = _inprocess_broker(store, limits)
            dec = risk.review(prop, broker, limits)
            ex = risk.execute(dec, broker)
            out.update({"decision": dec["decision"], "rules_fired": dec["rules_fired"], "submitted": len(ex["submitted"]),
                        "errors": ex["errors"], "skipped": ex["skipped"]})
            hr.ok(last_decision=dec["decision"], rules=dec["rules_fired"], halted=risk.is_halted())
        except Exception as e:  # noqa: BLE001
            hr.fail(str(e)); out["error"] = f"review/execute: {e}"
        return out

    try:
        res = risk_client.review_and_execute(prop["id"])
    except risk_client.RiskOfficerUnavailable as e:
        hq.fail(str(e))
        raise SystemExit(f"cycle: proposal {prop['id']} written but NOT executed. {e}")
    ex = res.get("execution") or {}
    out.update({"decision": res.get("decision"), "rules_fired": res.get("rules_fired"),
                "submitted": len(ex.get("submitted") or []), "errors": ex.get("errors"), "skipped": ex.get("skipped"),
                "halted": res.get("halted")})
    return out


def cmd_monitor(args) -> dict:
    if _inprocess(args):
        try:
            store, limits = _ctx()
        except LimitsError:
            return risk.monitor(None, None)  # monitor() halts on unusable limits
        return risk.monitor(_inprocess_broker(store, limits), limits, store=store)
    _require_risk_officer()
    return risk_client.monitor()


def cmd_reconcile(args) -> dict:
    if _inprocess(args):
        store, limits = _ctx()
        return risk.reconcile(_inprocess_broker(store, limits))
    _require_risk_officer()
    return risk_client.reconcile()


def cmd_backtest(args) -> dict:
    store, limits = _ctx()
    rec = backtest_mod.run(store, limits, args.start, args.end, universe=args.universe, method=args.method,
                           hypothesis_id=getattr(args, "hypothesis_id", None),
                           assume_price_vintage=bool(getattr(args, "assume_price_vintage", False)))
    return {"id": rec["id"], "metrics": rec["metrics"], "benchmark": {k: v for k, v in rec["benchmark"].items() if k != "curve"},
            "notes": rec["notes"], "point_in_time": rec["point_in_time"]}


def cmd_resume(args) -> dict:
    """Human at the terminal. The HALT file is shared on disk, so this needs no broker."""
    try:
        return risk.resume(force=bool(getattr(args, "force", False)))
    except risk.ResumeRefused as e:
        raise SystemExit(f"resume refused: {e}")


def cmd_registry(args) -> dict | list:
    sub = args.registry_cmd
    if sub == "list":
        return registry.list_(args.status)
    if sub == "promote":
        return registry.promote(args.id, args.note or "cli")
    if sub == "retire":
        return registry.retire(args.id, args.note or "cli")
    if sub == "register":
        hid = registry.register(args.name, args.claim, args.horizon_days, args.test_stat_min, args.oos_start,
                                args.oos_end, args.decision_rule, args.note or "")
        return registry.get(hid)
    raise SystemExit("registry: list | promote | retire | register")


# --------------------------------------------------------------------- serve

def spawn_risk_officer() -> subprocess.Popen:
    """The Risk Officer as its own OS process. Its env gets LUNA_ROLE=risk from its own main()."""
    cmd = [sys.executable, "-m", "luna.services.quant.risk_api"]
    log.info(f"spawning risk officer: {' '.join(cmd)}")
    return subprocess.Popen(cmd)


def cmd_serve(args) -> None:
    import uvicorn
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.triggers.cron import CronTrigger

    from .api import app as quant_app

    risk_proc = None if args.no_risk else spawn_risk_officer()

    def _stop_child(*_):
        # Whatever ends this process (Ctrl-C, SIGTERM from the supervisor, uvicorn exit),
        # the Officer goes with it. An orphaned Officer would keep executing on a dead Trader's schedule.
        if risk_proc is not None and risk_proc.poll() is None:
            risk_proc.terminate()
            try:
                risk_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                risk_proc.kill()

    atexit.register(_stop_child)
    for sig in (signal.SIGTERM, signal.SIGINT):
        prev = signal.getsignal(sig)

        def _handler(signum, frame, prev=prev):
            _stop_child()
            if callable(prev):
                prev(signum, frame)
            else:
                raise SystemExit(128 + signum)
        signal.signal(sig, _handler)

    ns = argparse.Namespace(universe=None, method=args.method, no_llm=args.no_llm, id=None, inprocess=False)
    sched = BackgroundScheduler(timezone=TZ_LOCAL)
    th, tm = map(int, SCHEDULE.trader_run.split(":"))

    def _scheduled_cycle():
        try:
            log.info(f"cycle: {cmd_cycle(ns)}")
        except SystemExit as e:   # the Officer is down: say so in the log and the health file, do not execute
            log.error(str(e))

    sched.add_job(_scheduled_cycle, CronTrigger(day_of_week="mon-fri", hour=th, minute=tm), id="cycle")
    sched.add_job(lambda: _health("quant").heartbeat(), "interval", minutes=30, id="heartbeat")
    sched.start()
    _health("quant").ok(serving=True)

    def _watch_child():
        if risk_proc is None:
            return
        rc = risk_proc.wait()
        log.error(f"risk officer process exited rc={rc}; the next cycle will refuse to execute")
        _health("risk_officer").fail(f"risk officer process exited rc={rc}")

    threading.Thread(target=_watch_child, daemon=True).start()
    log.info(f"quant api on {args.bind}:{cfg.PORTS.quant}; risk officer "
             f"{'spawned as child' if risk_proc else 'expected externally'} on 127.0.0.1:{cfg.PORTS.risk}")
    try:
        uvicorn.run(quant_app, host=args.bind, port=cfg.PORTS.quant, log_level="info")
    finally:
        sched.shutdown(wait=False)
        _stop_child()


# ----------------------------------------------------------------------- main

def main(argv=None):
    p = argparse.ArgumentParser(prog="luna.services.quant.run")
    p.add_argument("--method", default="hrp", choices=["hrp", "max_sortino", "min_vol"])
    p.add_argument("--no-llm", action="store_true", help="deterministic rationale only")
    p.add_argument("--universe", nargs="*", default=None)
    p.add_argument("--inprocess", action="store_true",
                   help="DEV/TEST ONLY: play Trader and Risk Officer in this one process; executes locally")
    sp = p.add_subparsers(dest="cmd", required=True)
    sp.add_parser("propose")
    r = sp.add_parser("review"); r.add_argument("--id")
    sp.add_parser("cycle"); sp.add_parser("monitor"); sp.add_parser("reconcile")
    rs = sp.add_parser("resume"); rs.add_argument("--force", action="store_true",
                                                  help="override a HALT whose until-date has not passed (logged tier 3)")
    b = sp.add_parser("backtest"); b.add_argument("--start", required=True); b.add_argument("--end", required=True)
    b.add_argument("--hypothesis-id", dest="hypothesis_id")
    b.add_argument("--assume-price-vintage", dest="assume_price_vintage", action="store_true",
                   help="treat daily bars as known the next session (in-sample; cannot record a registry result)")
    s = sp.add_parser("serve"); s.add_argument("--bind", default=cfg.ENV.bind_host)
    s.add_argument("--no-risk", action="store_true", help="do not spawn the Risk Officer (a supervisor runs it)")
    g = sp.add_parser("registry"); gs = g.add_subparsers(dest="registry_cmd", required=True)
    gl = gs.add_parser("list"); gl.add_argument("--status")
    for name in ("promote", "retire"):
        x = gs.add_parser(name); x.add_argument("id"); x.add_argument("--note")
    rg = gs.add_parser("register")
    for a in ("name", "claim", "oos_start", "oos_end", "decision_rule"):
        rg.add_argument(a)
    rg.add_argument("--horizon-days", dest="horizon_days", type=int, default=21)
    rg.add_argument("--test-stat-min", dest="test_stat_min", type=float, default=0.5)
    rg.add_argument("--note")
    args = p.parse_args(argv)

    fn = {"propose": cmd_propose, "review": cmd_review, "cycle": cmd_cycle, "monitor": cmd_monitor,
          "backtest": cmd_backtest, "resume": cmd_resume, "registry": cmd_registry, "reconcile": cmd_reconcile,
          "serve": cmd_serve}[args.cmd]
    out = fn(args)
    if out is not None:
        json.dump(to_jsonable(out), sys.stdout, indent=2)
        print()


if __name__ == "__main__":
    main()
