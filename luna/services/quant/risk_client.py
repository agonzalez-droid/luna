"""Trader-side client for the Risk Officer's loopback API.

This is the only way the Trader process (run.py, api.py, trader.py) touches
the book. It can read the account and ask the Officer to review-and-execute,
monitor, reconcile, or halt. It cannot submit an order: there is no such
route, and this process never constructs a Broker (broker.get_broker refuses
without LUNA_ROLE=risk).

Every call presents X-Risk-Token (ENV.risk_officer_token). That token is a
local guard against other processes on the box, not a broker credential:
the Officer only ever does what the signed limits already allow.
"""
from __future__ import annotations

import httpx

from luna.core import config as cfg
from luna.core.config import ENV

TIMEOUT = 15.0
NOT_RUNNING = "Risk Officer not running"


class RiskOfficerUnavailable(RuntimeError):
    """The loopback API did not answer. Nothing was executed."""


def base_url() -> str:
    return f"http://127.0.0.1:{cfg.PORTS.risk}"


def _headers() -> dict:
    return {"X-Risk-Token": ENV.risk_officer_token}


def _call(method: str, path: str, body: dict | None = None, timeout: float = TIMEOUT) -> dict:
    try:
        with httpx.Client(base_url=base_url(), timeout=timeout) as c:
            r = c.request(method, path, json=body, headers=_headers())
    except httpx.HTTPError as e:
        raise RiskOfficerUnavailable(
            f"{NOT_RUNNING} at {base_url()} ({e.__class__.__name__}). "
            "Start it: python -m luna.services.quant.risk_api") from e
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = r.text[:300]
        raise RiskOfficerUnavailable(f"risk api {method} {path} -> {r.status_code}: {detail}")
    return r.json()


def is_up(timeout: float = 2.0) -> bool:
    try:
        with httpx.Client(base_url=base_url(), timeout=timeout) as c:
            return c.get("/risk/health").status_code == 200
    except httpx.HTTPError:
        return False


def get_account() -> dict:
    """-> {equity, cash, positions: [{symbol, qty, ...}], ts}"""
    return _call("GET", "/risk/account")


def review(proposal_record_id: str) -> dict:
    return _call("POST", "/risk/review", {"proposal_record_id": proposal_record_id})


def review_and_execute(proposal_record_id: str) -> dict:
    return _call("POST", "/risk/review_and_execute", {"proposal_record_id": proposal_record_id}, timeout=120.0)


def monitor() -> dict:
    return _call("POST", "/risk/monitor", {}, timeout=60.0)


def reconcile() -> dict:
    return _call("POST", "/risk/reconcile", {}, timeout=60.0)


def halt(reason: str) -> dict:
    return _call("POST", "/risk/halt", {"reason": reason}, timeout=60.0)
