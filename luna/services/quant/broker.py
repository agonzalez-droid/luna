"""Broker adapters.

Three implementations behind one interface:

  MockBroker    in-memory ledger, fills instantly at the latest known close
                with 5 bps slippage, persists to PATHS.data/mock_broker.json.
                Used for tests, the Red Team, and the backtest simulator.
  AlpacaBroker  httpx against Alpaca's REST API. Paper by default; live only
                when limits.mode == 'live' AND ALPACA_PAPER=false. Written to
                the documented v2 contract but untested without keys.
  Broker        the abstract contract both satisfy.

Only the Risk Officer instantiates a broker (Section 9). The Trader gets
prices from the Store and its account snapshot from the Risk Officer's
loopback API, never from here.

Process guard: `get_broker()` refuses unless the environment says
LUNA_ROLE=risk. The Risk Officer entrypoint (`python -m
luna.services.quant.risk_api`) sets that; `run.py --inprocess` sets it for
dev/test runs and says so loudly; tests set it with monkeypatch. Any other
process that calls get_broker gets BrokerRoleError, so a bug in the Trader,
the Luna-facing API, or a skill cannot quietly grow a path to the keys.
AlpacaBroker reads ALPACA_API_KEY / ALPACA_API_SECRET only in its
constructor, which only get_broker reaches.
"""
from __future__ import annotations

import json
from abc import ABC, abstractmethod
from pathlib import Path

import httpx

from luna.core.config import ENV
from luna.core.logging import get_logger

from .common import new_id, now_iso, paths

log = get_logger("broker")

SLIPPAGE_BPS = 5.0
QTY_DECIMALS = 4  # Alpaca accepts up to 9; 4 keeps the ledger readable.


class BrokerError(RuntimeError):
    pass


class BrokerRoleError(BrokerError):
    """get_broker() called outside the Risk Officer process."""


class Broker(ABC):
    name: str = "abstract"

    @abstractmethod
    def get_account(self) -> dict:
        """-> {equity, cash, buying_power}"""

    @abstractmethod
    def get_positions(self) -> list[dict]:
        """-> [{symbol, qty, avg_price, market_value}]"""

    @abstractmethod
    def submit_order(self, symbol: str, qty: float, side: str, type: str = "market") -> dict:
        """-> order dict with at least {id, symbol, qty, side, status}"""

    @abstractmethod
    def cancel_all(self) -> list[dict]: ...

    @abstractmethod
    def get_orders(self, status: str = "open") -> list[dict]: ...

    @abstractmethod
    def close_all_positions(self) -> list[dict]: ...


# ------------------------------------------------------------------ MockBroker

class MockBroker(Broker):
    """Deterministic broker for tests and simulation.

    Prices come from `prices` (dict symbol->close) if given, else from the
    Store's latest close. `set_prices()` moves the tape forward in a backtest.
    `path=None` disables persistence (backtests, Red Team).
    """

    name = "mock"

    def __init__(self, prices: dict[str, float] | None = None, store=None, *,
                 starting_cash: float = 10_000.0, path: Path | None = None,
                 slippage_bps: float = SLIPPAGE_BPS, persist: bool = True):
        self._prices = dict(prices or {})
        self._store = store
        self.slippage = slippage_bps / 1e4
        self.path = path if path is not None else (paths().data / "mock_broker.json" if persist else None)
        self.cash = float(starting_cash)
        self.positions: dict[str, dict] = {}   # symbol -> {qty, avg_price}
        self.orders: list[dict] = []
        self.fail_next: Exception | None = None  # Red Team hook: raise on next call
        if self.path and self.path.exists():
            self._load()

    # -- persistence
    def _load(self) -> None:
        try:
            d = json.loads(self.path.read_text())
            self.cash = float(d.get("cash", self.cash))
            self.positions = d.get("positions", {})
            self.orders = d.get("orders", [])
        except (json.JSONDecodeError, OSError) as e:
            log.warning(f"mock broker state unreadable, starting fresh: {e}")

    def _save(self) -> None:
        if not self.path:
            return
        self.path.write_text(json.dumps(
            {"cash": self.cash, "positions": self.positions, "orders": self.orders[-500:],
             "updated": now_iso()}, indent=2))

    def reset(self, starting_cash: float = 10_000.0) -> None:
        self.cash, self.positions, self.orders = float(starting_cash), {}, []
        self._save()

    # -- prices
    def set_prices(self, prices: dict[str, float]) -> None:
        self._prices.update({k: float(v) for k, v in prices.items() if v is not None})

    def price(self, symbol: str) -> float:
        if symbol in self._prices:
            return float(self._prices[symbol])
        if self._store is not None:
            df = self._store.query(
                f"SELECT close FROM prices WHERE ticker = '{symbol}' ORDER BY as_of DESC, known_at DESC LIMIT 1")
            if len(df):
                px = float(df["close"].iloc[0])
                self._prices[symbol] = px
                return px
        raise BrokerError(f"no price for {symbol}")

    def _maybe_fail(self) -> None:
        if self.fail_next is not None:
            exc, self.fail_next = self.fail_next, None
            raise exc

    # -- Broker interface
    def get_account(self) -> dict:
        self._maybe_fail()
        mv = sum(p["qty"] * self.price(s) for s, p in self.positions.items())
        equity = self.cash + mv
        # Cash account: buying power is cash. No margin, ever (Roth rule).
        return {"equity": round(equity, 2), "cash": round(self.cash, 2),
                "buying_power": round(self.cash, 2), "market_value": round(mv, 2)}

    def get_positions(self) -> list[dict]:
        self._maybe_fail()
        out = []
        for s, p in sorted(self.positions.items()):
            if p["qty"] <= 0:
                continue
            px = self.price(s)
            out.append({"symbol": s, "qty": round(p["qty"], QTY_DECIMALS), "avg_price": round(p["avg_price"], 4),
                        "market_value": round(p["qty"] * px, 2), "price": px})
        return out

    def submit_order(self, symbol: str, qty: float, side: str, type: str = "market") -> dict:
        self._maybe_fail()
        qty = round(float(qty), QTY_DECIMALS)
        side = side.lower()
        order = {"id": new_id("mock_"), "symbol": symbol, "qty": qty, "side": side, "type": type,
                 "submitted_at": now_iso(), "status": "rejected", "filled_qty": 0.0, "filled_avg_price": None,
                 "reason": None}
        if side not in ("buy", "sell") or qty <= 0:
            order["reason"] = "bad side or qty"
            self.orders.append(order); self._save()
            return order
        try:
            px = self.price(symbol)
        except BrokerError as e:
            order["reason"] = str(e)
            self.orders.append(order); self._save()
            return order
        fill = px * (1 + self.slippage) if side == "buy" else px * (1 - self.slippage)
        if side == "buy":
            cost = fill * qty
            if cost > self.cash + 1e-6:
                # Cash account: never let a buy create negative cash.
                order["reason"] = f"insufficient cash: need {cost:.2f}, have {self.cash:.2f}"
                self.orders.append(order); self._save()
                return order
            pos = self.positions.setdefault(symbol, {"qty": 0.0, "avg_price": 0.0})
            new_qty = pos["qty"] + qty
            pos["avg_price"] = (pos["avg_price"] * pos["qty"] + fill * qty) / new_qty
            pos["qty"] = new_qty
            self.cash -= cost
        else:
            pos = self.positions.get(symbol)
            held = pos["qty"] if pos else 0.0
            if qty > held + 1e-9:
                # No shorts. Reject rather than clamp so the Risk Officer sees it.
                order["reason"] = f"no shorts: selling {qty} but hold {held}"
                self.orders.append(order); self._save()
                return order
            pos["qty"] = held - qty
            self.cash += fill * qty
            if pos["qty"] <= 1e-9:
                del self.positions[symbol]
        order.update({"status": "filled", "filled_qty": qty, "filled_avg_price": round(fill, 4),
                      "filled_at": now_iso()})
        self.orders.append(order)
        self._save()
        return order

    def cancel_all(self) -> list[dict]:
        return []  # mock fills instantly; nothing is ever open

    def get_orders(self, status: str = "open") -> list[dict]:
        self._maybe_fail()
        if status == "open":
            return []
        if status == "all":
            return list(self.orders)
        return [o for o in self.orders if o["status"] == status]

    def close_all_positions(self) -> list[dict]:
        self._maybe_fail()
        out = []
        for s, p in list(self.positions.items()):
            if p["qty"] > 0:
                out.append(self.submit_order(s, p["qty"], "sell"))
        return out


# ---------------------------------------------------------------- AlpacaBroker

PAPER_URL = "https://paper-api.alpaca.markets"
LIVE_URL = "https://api.alpaca.markets"


class AlpacaBroker(Broker):
    """Alpaca Trading API v2 over httpx.

    Untested without keys: the request shapes follow the published docs.
    Fractional orders must be market + time_in_force 'day', which is all we
    ever send. Anything else (limit orders, extended hours) is out of scope.
    """

    name = "alpaca"

    def __init__(self, paper: bool = True, key: str | None = None, secret: str | None = None,
                 timeout: float = 20.0):
        self.base = PAPER_URL if paper else LIVE_URL
        self.paper = paper
        k = key if key is not None else ENV.alpaca_key
        s = secret if secret is not None else ENV.alpaca_secret
        if not k or not s:
            raise BrokerError("ALPACA_API_KEY / ALPACA_API_SECRET not set")
        self._client = httpx.Client(base_url=self.base, timeout=timeout, headers={
            "APCA-API-KEY-ID": k, "APCA-API-SECRET-KEY": s, "accept": "application/json"})

    def _req(self, method: str, path: str, **kw):
        try:
            r = self._client.request(method, path, **kw)
        except httpx.HTTPError as e:
            raise BrokerError(f"alpaca {method} {path}: {e}") from e
        if r.status_code >= 400:
            raise BrokerError(f"alpaca {method} {path} -> {r.status_code}: {r.text[:300]}")
        if r.status_code == 204 or not r.content:
            return None
        return r.json()

    def get_account(self) -> dict:
        a = self._req("GET", "/v2/account")
        return {"equity": float(a["equity"]), "cash": float(a["cash"]),
                "buying_power": float(a.get("buying_power", a["cash"])),
                "status": a.get("status"), "pattern_day_trader": a.get("pattern_day_trader")}

    def get_positions(self) -> list[dict]:
        rows = self._req("GET", "/v2/positions") or []
        return [{"symbol": p["symbol"], "qty": float(p["qty"]), "avg_price": float(p["avg_entry_price"]),
                 "market_value": float(p["market_value"]), "price": float(p.get("current_price") or 0)}
                for p in rows]

    def submit_order(self, symbol: str, qty: float, side: str, type: str = "market") -> dict:
        body = {"symbol": symbol, "qty": str(round(float(qty), QTY_DECIMALS)), "side": side.lower(),
                "type": type, "time_in_force": "day"}
        o = self._req("POST", "/v2/orders", json=body)
        return self._norm(o)

    def cancel_all(self) -> list[dict]:
        return self._req("DELETE", "/v2/orders") or []

    def get_orders(self, status: str = "open") -> list[dict]:
        rows = self._req("GET", "/v2/orders", params={"status": status, "limit": 200}) or []
        return [self._norm(o) for o in rows]

    def close_all_positions(self) -> list[dict]:
        rows = self._req("DELETE", "/v2/positions", params={"cancel_orders": "true"}) or []
        return rows

    @staticmethod
    def _norm(o: dict) -> dict:
        return {"id": o.get("id"), "symbol": o.get("symbol"), "qty": float(o.get("qty") or 0),
                "side": o.get("side"), "type": o.get("type"), "status": o.get("status"),
                "filled_qty": float(o.get("filled_qty") or 0),
                "filled_avg_price": float(o["filled_avg_price"]) if o.get("filled_avg_price") else None,
                "submitted_at": o.get("submitted_at"), "filled_at": o.get("filled_at")}


# --------------------------------------------------------------------- factory

RISK_ROLE = "risk"


def assert_risk_role() -> None:
    """Raise unless this process is the Risk Officer (LUNA_ROLE=risk)."""
    role = ENV.luna_role
    if role != RISK_ROLE:
        raise BrokerRoleError(
            f"get_broker refused: LUNA_ROLE={role!r}, need {RISK_ROLE!r}. Only the Risk Officer process "
            "constructs a broker (python -m luna.services.quant.risk_api). The Trader reads the account "
            "through GET /risk/account.")


def get_broker(limits, store=None, **kw) -> Broker:
    """mode 'mock' -> MockBroker; 'paper'/'live' -> AlpacaBroker. Risk Officer process only.

    Live keys are used only when the signed limits say mode == 'live' AND the
    environment says ALPACA_PAPER=false. Either alone keeps us on paper.
    """
    assert_risk_role()
    mode = str(getattr(limits, "mode", "paper")).lower()
    if mode == "mock":
        return MockBroker(store=store, **kw)
    paper = not (mode == "live" and not ENV.alpaca_paper)
    if not paper:
        log.warning("LIVE broker selected: limits.mode=live and ALPACA_PAPER=false")
    return AlpacaBroker(paper=paper, **kw)
