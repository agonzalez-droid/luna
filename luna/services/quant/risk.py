"""The Risk Officer. Disposes; holds the broker; cannot originate strategy.

Three verbs:
  review(proposal, broker, limits)  -> decision {approve | trim | reject} per order, with the rule
  execute(decision, broker)         -> submits approved orders, appends fills to the record
  monitor(broker, limits)           -> watches the live book; halts on breach
  reconcile(broker)                 -> EOD: fills vs proposals, written as a record
plus halt(reason) / resume(force=False), and is_halted().

Process boundary: everything here that takes a `broker` runs inside the Risk
Officer process (risk_api.py). The Trader never imports a Broker; it reaches
these verbs over the loopback API.

Everything here errs toward "no": an unreadable limits file, a broker error,
a stale price, or an order the Officer cannot size all mean the order does
not go. Rules fire in this order and the first book-level failure rejects
every order in the proposal:

  halted            PATHS.data/HALT exists
  limits_unsigned   limits file missing, tampered, or unsigned (load_limits strict)
  limits_mismatch   proposal was built against a different limits hash
  stale_data        latest price older than limits.stale_data_sessions business days
  broker_error      account or positions unreadable
  daily_loss        equity vs today's opening equity  <= -daily_loss_pct
  max_drawdown      equity vs high-water mark         <= -max_drawdown_pct

then per order:
  bad_order         unknown side, non-positive qty, no reference price
  stale_data        that symbol's own last price is too old
  no_shorts         selling more than held
  single_name       post-trade position > single_name_pct of equity   (buy is trimmed)
                    any buy trimmed by more than half is rejected instead: that is a
                    sizing disagreement with the Trader, not drift
  sector            post-trade sector > sector_pct (only if the proposal names sectors)
  no_leverage       cumulative buys exceed cash + approved sell proceeds
  min_cash          buy would take cash below min_cash_pct             (buy is trimmed)

A HALT written with `until_days` (drawdown breach: limits.halt_days_after_drawdown_breach,
daily loss: 1) carries an `until` date. resume() refuses before that date unless
the human passes force=True; a forced resume is logged tier 3 with the date it
overrode. The 30-day rule is a rule, not a suggestion.

Risk state (day-start equity, high-water mark) lives in PATHS.data/risk_state.json.
Day-start equity resets on the first call of each calendar day (America/Chicago).

monitor() halts on daily_loss and max_drawdown (the two book-level breaches
a rebalance cannot fix) and after three consecutive broker failures. A
single-name or cash drift is a *warning*: it is corrected by the next
proposal, and flattening a Roth over a 10.4% position would cost more than
it saves. That is a judgement call and it is written down here on purpose.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from luna.core.config import TZ_LOCAL
from luna.core.limits import Limits, LimitsError, load_limits
from luna.core.logging import Health, get_logger

from .common import audit_log, business_days_between, now_iso, paths, read_record, to_jsonable, today_str, write_record

log = get_logger("risk_officer")
ACTOR = "risk_officer"
MIN_TRADE_USD = 5.0
MAX_TRIM_FRACTION = 0.5   # a buy cut by more than this is rejected, not trimmed
WARN_TOLERANCE = 0.005    # monitor() warns on single-name drift beyond cap + this
BROKER_FAILURES_BEFORE_HALT = 3


# ------------------------------------------------------------------ halt flag

def _halt_file():
    return paths().data / "HALT"


def is_halted() -> bool:
    return _halt_file().exists()


def halt_info() -> dict | None:
    p = _halt_file()
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except (json.JSONDecodeError, OSError):
        return {"reason": p.read_text(errors="replace")[:200], "ts": None}


def halt(reason: str, broker=None, *, flatten: bool = True, until_days: int | None = None) -> dict:
    """Flatten (if a broker is given) and write the HALT flag. Tier 3, logged."""
    flattened, err = [], None
    if broker is not None and flatten:
        try:
            flattened = broker.close_all_positions()
        except Exception as e:  # noqa: BLE001
            err = f"close_all_positions failed: {e}"
            log.error(err)
    info = {"reason": reason, "ts": now_iso(), "flattened_positions": to_jsonable(flattened),
            "flatten_error": err, "flattened": flatten and broker is not None,
            "until": (datetime.now(TZ_LOCAL) + timedelta(days=until_days)).date().isoformat() if until_days else None}
    _halt_file().write_text(json.dumps(info, indent=2))
    audit_log(ACTOR, 3, "halt", info, outcome="halted")
    _health().fail(f"HALTED: {reason}", halted=True)
    log.error(f"HALT: {reason}")
    return info


class ResumeRefused(RuntimeError):
    """HALT carries an `until` date that has not passed and force was not given."""


def resume(*, force: bool = False, today: str | None = None) -> dict:
    """Human-only (CLI / local risk API). Clears HALT and re-bases the risk state.

    Refuses while the HALT's `until` date is in the future unless `force` is
    set. The high-water mark is dropped so the next monitor() call re-seeds it
    from current equity. Otherwise a drawdown halt would re-fire the moment
    trading resumed. The human pressing resume is accepting the new base.
    """
    info = halt_info()
    until = (info or {}).get("until")
    forced = False
    if until and until > today_str(today):
        if not force:
            audit_log("human", 3, "resume", {"previous_halt": info, "until": until}, outcome=f"refused: halted until {until}")
            raise ResumeRefused(f"HALT is in force until {until} ({info.get('reason')}). "
                                "Pass --force to override; the override is logged.")
        forced = True
    p = _halt_file()
    if p.exists():
        p.unlink()
    st = load_state()
    st.pop("high_water_mark", None)
    st.pop("day_start_equity", None)
    st.pop("day", None)
    st["broker_failures"] = 0
    save_state(st)
    audit_log("human", 3, "resume", {"previous_halt": info, "forced": forced, "until": until},
              outcome="resumed (FORCED before until date)" if forced else "resumed")
    if forced:
        log.warning(f"resume FORCED by human before halt until-date {until}")
    _health().ok(halted=False)
    return {"resumed": True, "forced": forced, "previous_halt": info, "ts": now_iso()}


def _health() -> Health:
    return Health("risk_officer", path=paths().health / "risk_officer.json")


# ----------------------------------------------------------------- risk state

def _state_file():
    return paths().data / "risk_state.json"


def load_state() -> dict:
    p = _state_file()
    if p.exists():
        try:
            return json.loads(p.read_text())
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def save_state(st: dict) -> None:
    st["updated"] = now_iso()
    _state_file().write_text(json.dumps(st, indent=2, default=str))


def update_state(equity: float, today: str | None = None) -> dict:
    """Roll day-start equity on a new calendar day; ratchet the high-water mark."""
    st = load_state()
    st.setdefault("starting_equity", float(equity))  # first equity ever seen; pnl_total base
    day = today_str(today)
    if st.get("day") != day or st.get("day_start_equity") is None:
        st["day"] = day
        st["day_start_equity"] = float(equity)
    st["high_water_mark"] = max(float(st.get("high_water_mark") or 0.0), float(equity))
    st["last_equity"] = float(equity)
    st["broker_failures"] = 0
    save_state(st)
    return st


def _book_metrics(equity: float, st: dict) -> dict:
    hwm = float(st.get("high_water_mark") or equity) or 1.0
    ds = float(st.get("day_start_equity") or equity) or 1.0
    return {"drawdown": equity / hwm - 1.0, "daily_pnl_pct": equity / ds - 1.0,
            "high_water_mark": hwm, "day_start_equity": ds}


# --------------------------------------------------------------------- review

def _load_limits_or_none(limits) -> tuple[Limits | None, str | None]:
    if limits is None:
        try:
            limits = load_limits(paths().limits_file, strict=True)
        except LimitsError as e:
            return None, str(e)
    if not limits.is_signed:
        return None, "limits file is not signed"
    return limits, None


def review(proposal: dict, broker, limits: Limits | None = None, *, today: str | None = None) -> dict:
    """Check a proposal against the limits and the live book. Never executes."""
    orders = list(proposal.get("orders") or [])
    dec: dict = {"proposal_id": proposal.get("id"), "ts": now_iso(), "decision": "reject",
                 "approved_orders": [], "rejected_orders": [], "trimmed_orders": [], "rules_fired": [],
                 "notes": [], "equity": None, "cash": None}

    def reject_all(rule: str, note: str) -> dict:
        dec["rules_fired"].append(rule)
        dec["notes"].append(note)
        dec["rejected_orders"] = [{"order": o, "rule": rule} for o in orders]
        dec["approved_orders"] = []
        dec["decision"] = "reject"
        return _finish(proposal, dec)

    # Book-level gates, in order.
    if is_halted():
        return reject_all("halted", f"HALT flag present: {(halt_info() or {}).get('reason')}")

    limits, why = _load_limits_or_none(limits)
    if limits is None:
        return reject_all("limits_unsigned", why)
    fr = limits.frac
    stale_sessions = int(limits.stale_data_sessions)

    prop_sha = (proposal.get("settings") or {}).get("limits_sha256")
    if prop_sha and prop_sha != limits.sha256:
        return reject_all("limits_mismatch", "proposal was built against a different limits file")

    today = today_str(today)
    as_of = proposal.get("as_of")
    if not as_of:
        return reject_all("stale_data", "proposal has no price date")
    age = business_days_between(as_of, today)
    if age > stale_sessions:
        return reject_all("stale_data", f"latest price {as_of} is {age} sessions old (limit {stale_sessions})")

    try:
        acct = broker.get_account()
        positions = broker.get_positions()
    except Exception as e:  # noqa: BLE001
        return reject_all("broker_error", f"broker unreadable: {e}")
    equity = float(acct.get("equity") or 0.0)
    cash = float(acct.get("cash") or 0.0)
    dec["equity"], dec["cash"] = equity, cash
    if equity <= 0:
        return reject_all("broker_error", "equity is zero or negative")

    st = update_state(equity, today)
    m = _book_metrics(equity, st)
    dec.update({k: m[k] for k in ("drawdown", "daily_pnl_pct")})
    if m["daily_pnl_pct"] <= -fr["daily_loss"]:
        return reject_all("daily_loss", f"day P&L {m['daily_pnl_pct']:.2%} breaches -{fr['daily_loss']:.0%}")
    if m["drawdown"] <= -fr["max_drawdown"]:
        return reject_all("max_drawdown", f"drawdown {m['drawdown']:.2%} breaches -{fr['max_drawdown']:.0%}")

    # Per-order checks. Sells first so their proceeds can fund buys.
    held = {p["symbol"]: float(p["qty"]) for p in positions}
    px_live = {p["symbol"]: float(p.get("price") or (p["market_value"] / p["qty"] if p["qty"] else 0)) for p in positions}
    sig = proposal.get("signals") or {}
    price_as_of = proposal.get("price_as_of") or {}
    sectors = proposal.get("sectors") or {}
    sector_cap = fr["sector"] if sectors else None
    cap_usd = fr["single_name"] * equity
    min_cash_usd = fr["min_cash"] * equity

    book_val = {s: held[s] * px_live.get(s, 0.0) for s in held}
    cash_avail = cash
    rules = set()
    ordered = sorted(orders, key=lambda o: 0 if o.get("side") == "sell" else 1)
    for o in ordered:
        sym, side, qty = o.get("symbol"), str(o.get("side", "")).lower(), float(o.get("qty") or 0)
        px = o.get("price_ref") or (sig.get(sym) or {}).get("price") or px_live.get(sym)
        if side not in ("buy", "sell") or qty <= 0 or not px or px <= 0:
            _rej(dec, o, "bad_order", rules); continue
        sym_as_of = price_as_of.get(sym) or (sig.get(sym) or {}).get("price_as_of")
        if sym_as_of and business_days_between(sym_as_of, today) > stale_sessions:
            _rej(dec, o, "stale_data", rules); continue

        if side == "sell":
            if qty > held.get(sym, 0.0) + 1e-9:
                _rej(dec, o, "no_shorts", rules); continue
            proceeds = qty * px
            cash_avail += proceeds
            book_val[sym] = book_val.get(sym, 0.0) - proceeds
            held[sym] = held.get(sym, 0.0) - qty
            dec["approved_orders"].append({**o, "qty": qty, "est_value": round(proceeds, 2)})
            continue

        # buy
        orig_qty = qty
        trim_rules = []
        room_name = cap_usd - book_val.get(sym, 0.0)
        if qty * px > room_name + 1e-9:
            qty = max(0.0, room_name / px); trim_rules.append("single_name")
        if sector_cap is not None:
            sec = sectors.get(sym)
            if sec is not None:
                sec_val = sum(v for s, v in book_val.items() if sectors.get(s) == sec)
                room_sec = sector_cap * equity - sec_val
                if qty * px > room_sec + 1e-9:
                    qty = max(0.0, room_sec / px); trim_rules.append("sector")
        if qty * px > cash_avail + 1e-9:
            qty = max(0.0, cash_avail / px); trim_rules.append("no_leverage")
        if qty * px > cash_avail - min_cash_usd + 1e-9:
            qty = max(0.0, (cash_avail - min_cash_usd) / px); trim_rules.append("min_cash")
        qty = round(qty, 4)
        if qty * px < MIN_TRADE_USD or qty < orig_qty * (1 - MAX_TRIM_FRACTION):
            # Trimmed to nothing, or by more than half: the Trader sized this against a
            # different book than the one we see. That is not drift, it is a disagreement,
            # and disagreements are rejected with the binding rule (the last one that cut).
            _rej(dec, o, trim_rules[-1] if trim_rules else "bad_order", rules); continue
        cost = qty * px
        cash_avail -= cost
        book_val[sym] = book_val.get(sym, 0.0) + cost
        held[sym] = held.get(sym, 0.0) + qty
        approved = {**o, "qty": qty, "est_value": round(cost, 2)}
        if qty < orig_qty - 1e-9:
            approved["trimmed_from"] = orig_qty
            approved["trim_rules"] = trim_rules
            dec["trimmed_orders"].append({"order": o, "qty": qty, "rules": trim_rules})
            rules.update(trim_rules)
        dec["approved_orders"].append(approved)

    dec["rules_fired"].extend(sorted(rules))
    if not dec["approved_orders"]:
        dec["decision"] = "reject" if orders else "approve"   # nothing to do is fine
        if not orders:
            dec["notes"].append("no orders proposed")
    elif dec["rejected_orders"] or dec["trimmed_orders"]:
        dec["decision"] = "trim"
    else:
        dec["decision"] = "approve"
    dec["approved_weights"] = {s: round(v / equity, 6) for s, v in book_val.items() if v > 0}
    dec["cash_after"] = round(cash_avail, 2)
    return _finish(proposal, dec)


def _rej(dec: dict, order: dict, rule: str, rules: set) -> None:
    dec["rejected_orders"].append({"order": order, "rule": rule})
    rules.add(rule)


def _finish(proposal: dict, dec: dict) -> dict:
    dec = to_jsonable(dec)
    rid = proposal.get("id")
    rec = read_record(rid) if rid else None
    if rec is not None:
        rec["review"] = dec
        rec["status"] = f"reviewed:{dec['decision']}"
        write_record(rec)
    audit_log(ACTOR, 1, "review", {"proposal": rid, "decision": dec["decision"], "rules": dec["rules_fired"]})
    log.info(f"review {rid}: {dec['decision']} rules={dec['rules_fired']}")
    return dec


# -------------------------------------------------------------------- execute

def execute(decision: dict, broker) -> dict:
    """Submit approved orders. Re-checks HALT right before sending. Appends fills to the record."""
    out = {"proposal_id": decision.get("proposal_id"), "ts": now_iso(), "submitted": [], "errors": [], "skipped": None}
    if is_halted():
        out["skipped"] = "halted"
        return out
    if decision.get("decision") == "reject" or not decision.get("approved_orders"):
        out["skipped"] = "nothing approved"
        return out
    for o in decision["approved_orders"]:
        try:
            res = broker.submit_order(o["symbol"], o["qty"], o["side"])
            out["submitted"].append(res)
        except Exception as e:  # noqa: BLE001
            out["errors"].append({"order": o, "error": str(e)})
            log.error(f"submit failed {o}: {e}")
    rid = decision.get("proposal_id")
    rec = read_record(rid) if rid else None
    if rec is not None:
        rec["fills"] = to_jsonable(out["submitted"])
        rec["execution_errors"] = out["errors"]
        rec["status"] = "executed" if not out["errors"] else "executed:partial"
        write_record(rec)
    audit_log(ACTOR, 2, "execute", {"proposal": rid, "n": len(out["submitted"]), "errors": len(out["errors"])},
              outcome="auto: within signed limits")
    return out


# -------------------------------------------------------------------- monitor

def monitor(broker, limits: Limits | None = None, *, today: str | None = None, store=None) -> dict:
    """Check the live book. Halts on daily_loss / max_drawdown. Returns what it saw."""
    out: dict = {"ts": now_iso(), "halted": is_halted(), "breaches": [], "warnings": []}
    h = _health()
    if out["halted"]:
        out["halt"] = halt_info()
        h.heartbeat()
        return out

    limits, why = _load_limits_or_none(limits)
    if limits is None:
        # Unsigned limits: stop trading, but do not dump the book over a config error.
        out["halt"] = halt(f"limits unusable: {why}", broker=None, flatten=False)
        out["halted"] = True
        return out
    fr = limits.frac

    try:
        acct = broker.get_account()
        positions = broker.get_positions()
    except Exception as e:  # noqa: BLE001
        st = load_state()
        st["broker_failures"] = int(st.get("broker_failures") or 0) + 1
        save_state(st)
        out["error"] = f"broker unreadable: {e}"
        out["broker_failures"] = st["broker_failures"]
        h.fail(out["error"])
        if st["broker_failures"] >= BROKER_FAILURES_BEFORE_HALT:
            out["halt"] = halt(f"broker unreachable {st['broker_failures']}x: {e}", broker=None, flatten=False)
            out["halted"] = True
        return out

    equity = float(acct.get("equity") or 0.0)
    cash = float(acct.get("cash") or 0.0)
    st = update_state(equity, today)
    m = _book_metrics(equity, st)
    out.update({"equity": equity, "cash": cash, **m})

    if m["drawdown"] <= -fr["max_drawdown"]:
        out["breaches"].append("max_drawdown")
        out["halt"] = halt(f"max_drawdown: {m['drawdown']:.2%} vs -{fr['max_drawdown']:.0%}", broker,
                           until_days=int(limits.halt_days_after_drawdown_breach))
        out["halted"] = True
    elif m["daily_pnl_pct"] <= -fr["daily_loss"]:
        out["breaches"].append("daily_loss")
        out["halt"] = halt(f"daily_loss: {m['daily_pnl_pct']:.2%} vs -{fr['daily_loss']:.0%}", broker, until_days=1)
        out["halted"] = True

    if equity > 0:
        for p in positions:
            w = float(p.get("market_value") or 0) / equity
            if w > fr["single_name"] + WARN_TOLERANCE:
                out["warnings"].append(f"single_name {p['symbol']} {w:.1%} > {fr['single_name']:.0%}")
        if cash / equity < fr["min_cash"] - WARN_TOLERANCE:
            out["warnings"].append(f"min_cash {cash / equity:.1%} < {fr['min_cash']:.0%}")
    if store is not None:
        try:
            df = store.query("SELECT max(as_of) AS d FROM prices")
            last = df["d"].iloc[0]
            if last is not None and business_days_between(last, today_str(today)) > int(limits.stale_data_sessions):
                out["warnings"].append(f"stale_data last price {str(last)[:10]}")
        except Exception as e:  # noqa: BLE001
            out["warnings"].append(f"stale_data check failed: {e}")

    if out["halted"]:
        h.fail(f"HALTED: {out['halt']['reason']}", halted=True, equity=equity)
    else:
        h.ok(halted=False, equity=equity, drawdown=m["drawdown"], daily_pnl_pct=m["daily_pnl_pct"],
             warnings=out["warnings"])
    return out


# ------------------------------------------------------------------ reconcile

def reconcile(broker) -> dict:
    """EOD: fills vs proposals for today, plus the broker's filled orders. Writes a record."""
    today = datetime.now(TZ_LOCAL).date().isoformat()
    out = {"id": today.replace("-", ""), "kind": "reconcile", "ts": now_iso(), "date": today, "proposals": []}
    try:
        broker_fills = broker.get_orders("filled") if hasattr(broker, "get_orders") else []
        out["broker_filled_orders"] = to_jsonable(broker_fills)
        out["account"] = broker.get_account()
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)
    utc_today = datetime.now(timezone.utc).date().isoformat()
    for p in paths().records.glob("proposal_*.json"):
        rec = json.loads(p.read_text())
        if rec.get("ts", "")[:10] != utc_today:
            continue
        approved = (rec.get("review") or {}).get("approved_orders", [])
        fills = rec.get("fills", [])
        out["proposals"].append({"id": rec["id"], "status": rec.get("status"), "approved": len(approved),
                                 "filled": sum(1 for f in fills if f.get("status") == "filled"),
                                 "unfilled": [f for f in fills if f.get("status") != "filled"]})
    write_record(out)
    _health().ok(last_reconcile=today)
    return out


def account_view(broker) -> dict:
    """What GET /risk/account returns to the Trader: equity, cash, positions. Nothing writable."""
    acct = broker.get_account()
    try:
        open_orders = to_jsonable(broker.get_orders("open"))
    except Exception:  # noqa: BLE001  (not every adapter has it; the Trader does not need it)
        open_orders = []
    return {"equity": acct.get("equity"), "cash": acct.get("cash"), "positions": to_jsonable(broker.get_positions()),
            "open_orders": open_orders, "broker": getattr(broker, "name", None), "ts": now_iso()}


def state() -> dict:
    """What the local risk API returns: state file + halt flag."""
    return {"halted": is_halted(), "halt": halt_info(), "state": load_state(), "ts": now_iso()}
