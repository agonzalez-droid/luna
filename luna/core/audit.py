"""Audit log and the approval gate.

Tiers (Section 5 of the blueprint):
  0 read            — no gate
  1 internal write  — logged
  2 external effect — typed confirmation from the allowlisted user
  3 money / limits  — Luna cannot initiate; only the human, out of band

The gate is transport-agnostic: `request()` records a pending action and
returns its id; `confirm()` is called by the channel (Telegram, CLI) once a
typed "yes <id>" arrives from the allowlisted user. Anything else is a "no".
"""
from __future__ import annotations

import json
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import PATHS


class GateError(RuntimeError):
    pass


def _conn(path: Path = PATHS.audit_db) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.execute("""CREATE TABLE IF NOT EXISTS audit (
        id INTEGER PRIMARY KEY, ts TEXT, actor TEXT, tier INTEGER,
        action TEXT, detail TEXT, outcome TEXT)""")
    con.execute("""CREATE TABLE IF NOT EXISTS pending (
        id TEXT PRIMARY KEY, created TEXT, expires TEXT, tier INTEGER,
        action TEXT, detail TEXT, status TEXT)""")
    return con


def log(actor: str, tier: int, action: str, detail: dict | str = "", outcome: str = "ok") -> None:
    con = _conn()
    try:
        con.execute("INSERT INTO audit (ts, actor, tier, action, detail, outcome) VALUES (?,?,?,?,?,?)",
                    (datetime.now(timezone.utc).isoformat(timespec="seconds"), actor, tier, action,
                     json.dumps(detail, default=str) if not isinstance(detail, str) else detail, outcome))
        con.commit()
    finally:
        con.close()


def recent(n: int = 20) -> list[dict]:
    con = _conn()
    try:
        rows = con.execute("SELECT ts, actor, tier, action, detail, outcome FROM audit ORDER BY id DESC LIMIT ?", (n,)).fetchall()
    finally:
        con.close()
    return [dict(zip(["ts", "actor", "tier", "action", "detail", "outcome"], r)) for r in rows]


class Gate:
    """Approval gate. One instance, used by every skill and service."""

    def __init__(self, timeout_minutes: int = 30):
        self.timeout = timedelta(minutes=timeout_minutes)

    def check(self, tier: int, action: str, detail: dict | None = None, actor: str = "luna") -> dict:
        """Returns {'allowed': True} for tier 0/1, a pending request for tier 2, refusal for tier 3."""
        detail = detail or {}
        if tier <= 1:
            log(actor, tier, action, detail)
            return {"allowed": True, "tier": tier}
        if tier >= 3:
            log(actor, tier, action, detail, outcome="refused: tier 3 is human-only")
            raise GateError(f"'{action}' is a tier-3 action. Luna cannot initiate it. "
                            "Do it yourself through the Risk Officer's local interface.")
        return self.request(action, detail, tier=tier, actor=actor)

    def request(self, action: str, detail: dict, tier: int = 2, actor: str = "luna") -> dict:
        rid = secrets.token_hex(3)
        now = datetime.now(timezone.utc)
        con = _conn()
        try:
            con.execute("INSERT INTO pending VALUES (?,?,?,?,?,?,?)",
                        (rid, now.isoformat(timespec="seconds"), (now + self.timeout).isoformat(timespec="seconds"),
                         tier, action, json.dumps(detail, default=str), "pending"))
            con.commit()
        finally:
            con.close()
        log(actor, tier, action, detail, outcome=f"pending:{rid}")
        return {"allowed": False, "pending_id": rid, "tier": tier, "action": action, "detail": detail,
                "prompt": f"About to: {action}. Details: {json.dumps(detail, default=str)}. "
                          f"Reply 'yes {rid}' within {int(self.timeout.total_seconds()//60)} minutes to confirm."}

    def confirm(self, rid: str, by_user_id: str, allowed_user_id: str) -> bool:
        """Only the allowlisted user can confirm. Expired or unknown ids are a no."""
        if not allowed_user_id or by_user_id != allowed_user_id:
            log("gate", 2, f"confirm {rid}", {"by": by_user_id}, outcome="refused: not allowlisted")
            return False
        outcome = None
        con = _conn()
        try:
            row = con.execute("SELECT expires, status, action FROM pending WHERE id=?", (rid,)).fetchone()
            if not row:
                return False
            expires, status, action = row
            if status != "pending" or datetime.fromisoformat(expires) < datetime.now(timezone.utc):
                con.execute("UPDATE pending SET status='expired' WHERE id=?", (rid,))
                outcome = "expired"
            else:
                con.execute("UPDATE pending SET status='confirmed' WHERE id=?", (rid,))
                outcome = "confirmed"
            con.commit()
        finally:
            con.close()
        # Log only after our own transaction is closed: sqlite is single-writer.
        log("gate" if outcome == "expired" else by_user_id, 2, action, {"id": rid}, outcome=outcome)
        return outcome == "confirmed"

    def is_confirmed(self, rid: str) -> bool:
        con = _conn()
        try:
            row = con.execute("SELECT status FROM pending WHERE id=?", (rid,)).fetchone()
        finally:
            con.close()
        return bool(row and row[0] == "confirmed")
