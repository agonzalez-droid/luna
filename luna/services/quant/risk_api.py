"""The Risk Officer process. Loopback only. The only process that constructs a Broker.

  python -m luna.services.quant.risk_api        bind 127.0.0.1:PORTS.risk, run the monitor loop

Routes the Trader process calls (header X-Risk-Token == RISK_OFFICER_TOKEN):
  GET  /risk/account                      equity, cash, positions: read-only view for the Trader
  POST /risk/review                       {proposal_record_id}  review only; appends decision to the record
  POST /risk/review_and_execute           {proposal_record_id}  review, execute approved orders, append
                                          decision + fills to the record, return the decision
  POST /risk/monitor                      one monitor pass (halts on breach)
  POST /risk/reconcile                    EOD fills vs proposals
  POST /risk/halt                         {reason}  flatten + HALT (the Luna-facing /quant/halt forwards here)

Human-only routes (loopback, no token: the human is at a terminal on this box):
  GET  /risk/state                        halt flag + risk state + limits summary
  GET  /risk/health
  POST /risk/resume                       {force?}  clear HALT; refused before `until` unless force
  POST /risk/sleeve                       {sleeve, action, hypothesis_id}  admit / retire a sleeve

Every request must come from 127.0.0.1; anything else is 403 even if the
socket were somehow exposed. Never put this behind a reverse proxy or a
tunnel. If you need it from another machine, you do not: ssh in and curl
localhost.

The scheduler in main() runs monitor every 5 minutes 08:30-15:05 CT weekdays,
reconcile at SCHEDULE.eod_reconcile, and a heartbeat every 30 minutes. The
Trader's own schedule (the 08:35 cycle) lives in run.py serve; that process
never holds a broker.
"""
from __future__ import annotations

import os
import secrets
from datetime import datetime

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel

from luna.core import config as cfg
from luna.core.config import ENV, SCHEDULE, TZ_LOCAL
from luna.core.limits import LimitsError, load_limits, write_limits
from luna.core.logging import Health, get_logger
from luna.core.store import Store

from . import registry, risk
from .broker import RISK_ROLE, get_broker
from .common import audit_log, paths, read_record

log = get_logger("risk_api")
app = FastAPI(title="Luna Risk Officer (local)", version="0.2")

LOOPBACK = {"127.0.0.1", "::1", "localhost", "testclient"}


# ------------------------------------------------------------------ guards

def _loopback_only(request: Request) -> None:
    host = request.client.host if request.client else None
    if host not in LOOPBACK:
        raise HTTPException(403, "risk api is loopback only")


def _token(request: Request, x_risk_token: str | None = Header(default=None)) -> None:
    _loopback_only(request)
    expected = ENV.risk_officer_token
    if not x_risk_token or not expected or not secrets.compare_digest(x_risk_token, expected):
        raise HTTPException(401, "missing or invalid X-Risk-Token")


# --------------------------------------------------------------------- ctx

class _UnavailableBroker:
    """Stands in when the limits are unusable: review() then rejects with limits_unsigned."""

    name = "unavailable"

    def get_account(self): raise RuntimeError("no broker: limits unusable")
    def get_positions(self): raise RuntimeError("no broker: limits unusable")


def _ctx():
    """(store, limits | None, broker | None, error | None). Broker is built here and nowhere else."""
    store = Store(root=paths().store)
    try:
        limits = load_limits(paths().limits_file, strict=True)
    except LimitsError as e:
        return store, None, None, str(e)
    try:
        broker = get_broker(limits, store=store)
    except Exception as e:  # noqa: BLE001
        return store, limits, None, str(e)
    return store, limits, broker, None


def _health() -> Health:
    return Health("risk_officer", path=paths().health / "risk_officer.json")


# ------------------------------------------------------------------- models

class SleeveReq(BaseModel):
    sleeve: str
    action: str  # admit | retire
    hypothesis_id: str | None = None


class ProposalReq(BaseModel):
    proposal_record_id: str


class HaltReq(BaseModel):
    reason: str


class ResumeReq(BaseModel):
    force: bool = False


# ------------------------------------------------------------ trader-facing

@app.get("/risk/health")
def health(request: Request):
    _loopback_only(request)
    h = _health().read()
    return {"service": "risk_officer", "halted": risk.is_halted(), "last_run": h.get("last_run"),
            "last_success": h.get("last_success"), "error": h.get("error"), "heartbeat": h.get("heartbeat")}


@app.get("/risk/account", dependencies=[Depends(_token)])
def account():
    _, _, broker, err = _ctx()
    if broker is None:
        raise HTTPException(503, f"broker unavailable: {err}")
    try:
        return risk.account_view(broker)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(503, f"broker unreadable: {e}")


def _load_proposal(rid: str) -> dict:
    prop = read_record(rid)
    if prop is None or prop.get("kind") != "proposal":
        raise HTTPException(404, f"no proposal record {rid}")
    return prop


@app.post("/risk/review", dependencies=[Depends(_token)])
def review(req: ProposalReq):
    prop = _load_proposal(req.proposal_record_id)
    _, limits, broker, err = _ctx()
    return risk.review(prop, broker or _UnavailableBroker(), limits)


@app.post("/risk/review_and_execute", dependencies=[Depends(_token)])
def review_and_execute(req: ProposalReq):
    prop = _load_proposal(req.proposal_record_id)
    _, limits, broker, err = _ctx()
    h = _health()
    try:
        dec = risk.review(prop, broker or _UnavailableBroker(), limits)
        if broker is None:
            ex = {"proposal_id": prop["id"], "submitted": [], "errors": [], "skipped": f"no broker: {err}"}
        else:
            ex = risk.execute(dec, broker)
        h.ok(last_decision=dec["decision"], rules=dec["rules_fired"], halted=risk.is_halted())
    except Exception as e:  # noqa: BLE001
        h.fail(str(e))
        raise HTTPException(500, f"review/execute failed: {e}")
    return {"proposal_id": prop["id"], "decision": dec["decision"], "rules_fired": dec["rules_fired"],
            "approved_orders": dec["approved_orders"], "rejected_orders": dec["rejected_orders"],
            "trimmed_orders": dec["trimmed_orders"], "notes": dec["notes"],
            "execution": {"submitted": ex["submitted"], "errors": ex["errors"], "skipped": ex["skipped"]},
            "halted": risk.is_halted(), "ts": dec["ts"]}


def run_monitor() -> dict:
    store, limits, broker, err = _ctx()
    if limits is None:
        return risk.monitor(None, None)          # monitor() halts on unusable limits, without flattening
    if broker is None:
        return risk.monitor(_UnavailableBroker(), limits, store=store)
    return risk.monitor(broker, limits, store=store)


@app.post("/risk/monitor", dependencies=[Depends(_token)])
def monitor():
    return run_monitor()


def run_reconcile() -> dict:
    _, _, broker, err = _ctx()
    return risk.reconcile(broker if broker is not None else _UnavailableBroker())


@app.post("/risk/reconcile", dependencies=[Depends(_token)])
def reconcile():
    return run_reconcile()


@app.post("/risk/halt", dependencies=[Depends(_token)])
def halt(req: HaltReq):
    """Flatten and HALT. Luna's /quant/halt forwards here after checking her own token."""
    _, _, broker, err = _ctx()
    if broker is None:
        log.error(f"halt: broker unavailable, flagging without flatten: {err}")
    info = risk.halt(req.reason, broker)
    return {"halted": True, "flattened_positions": info.get("flattened_positions", []), "ts": info["ts"],
            "flatten_error": info.get("flatten_error") or (None if broker is not None else f"no broker: {err}")}


# -------------------------------------------------------------- human-only

@app.get("/risk/state")
def state(request: Request):
    _loopback_only(request)
    out = risk.state()
    try:
        lim = load_limits(paths().limits_file, strict=True)
        out["limits"] = {"version": lim.version, "sha256": lim.sha256, "mode": lim.mode, "live_sleeves": lim.live_sleeves}
    except LimitsError as e:
        out["limits_error"] = str(e)
    return out


@app.post("/risk/resume")
def resume(request: Request, req: ResumeReq | None = None):
    _loopback_only(request)
    try:
        return risk.resume(force=bool(req and req.force))
    except risk.ResumeRefused as e:
        raise HTTPException(409, str(e))


# No /risk/limits endpoint, deliberately. The limits file is written only by
# scripts/sign_limits.py, run by the human at a terminal. A network route that
# rewrites it, even on loopback, is one bug away from an agent calling it.


@app.post("/risk/sleeve")
def sleeve(request: Request, req: SleeveReq):
    """Admit requires a registry pass. Both actions rewrite live_sleeves in the signed limits file."""
    _loopback_only(request)
    try:
        lim = load_limits(paths().limits_file, strict=True)
    except LimitsError as e:
        raise HTTPException(409, str(e))
    live = list(lim.live_sleeves)
    if req.action == "admit":
        h = registry.get(req.hypothesis_id) if req.hypothesis_id else None
        if not h or h["status"] != "pass" or h["name"] != req.sleeve:
            raise HTTPException(400, "admit needs a hypothesis_id with status 'pass' whose name is the sleeve")
        if req.sleeve not in live:
            live.append(req.sleeve)
    elif req.action == "retire":
        live = [s for s in live if s != req.sleeve]
    else:
        raise HTTPException(400, "action must be admit or retire")
    new = write_limits({**lim.raw, "live_sleeves": live}, paths().limits_file)
    audit_log("human", 3, f"sleeve_{req.action}", {"sleeve": req.sleeve, "hypothesis": req.hypothesis_id}, outcome="ok")
    return {"ok": True, "live_sleeves": live, "sha256": new.sha256}


# -------------------------------------------------------------------- main

def _in_market_window(now: datetime) -> bool:
    t = now.time()
    return now.weekday() < 5 and (8, 30) <= (t.hour, t.minute) <= (15, 5)


def main(argv=None) -> None:
    """Standalone Risk Officer: sets LUNA_ROLE=risk, binds loopback, runs the monitor loop."""
    import argparse

    import uvicorn
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.triggers.cron import CronTrigger

    ap = argparse.ArgumentParser(prog="luna.services.quant.risk_api")
    ap.add_argument("--port", type=int, default=cfg.PORTS.risk)
    ap.add_argument("--no-schedule", action="store_true", help="API only; no monitor/reconcile loop")
    args = ap.parse_args(argv)

    os.environ["LUNA_ROLE"] = RISK_ROLE   # the one place this is set in production
    if ENV.risk_officer_token == "dev-risk-token":
        log.warning("RISK_OFFICER_TOKEN is the dev default; set it in .env before paper/live")

    sched = None
    if not args.no_schedule:
        eh, em = map(int, SCHEDULE.eod_reconcile.split(":"))
        sched = BackgroundScheduler(timezone=TZ_LOCAL)
        sched.add_job(lambda: run_monitor() if _in_market_window(datetime.now(TZ_LOCAL)) else None,
                      CronTrigger(day_of_week="mon-fri", hour="8-15", minute="*/5"), id="monitor")
        sched.add_job(run_reconcile, CronTrigger(day_of_week="mon-fri", hour=eh, minute=em), id="eod")
        sched.add_job(lambda: _health().heartbeat(), "interval", minutes=30, id="heartbeat")
        sched.start()
    _health().ok(serving=True, halted=risk.is_halted())
    log.info(f"risk officer api on 127.0.0.1:{args.port} (loopback only)")
    try:
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    finally:
        if sched is not None:
            sched.shutdown(wait=False)


if __name__ == "__main__":
    main()
