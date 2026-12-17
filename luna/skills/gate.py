"""Thin wrappers around core.audit.Gate for tools and channels.

The gate itself lives in core so services use the same code. These wrappers
add the allowlisted-user lookup and a pending list.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from ..core import audit
from ..core.audit import Gate
from ..core.config import ENV

_gate = Gate()


def request_approval(action: str, detail: dict | None = None) -> dict:
    """Open a Tier 2 approval request. Returns {pending_id, prompt}. Nothing happens until the allowlisted user replies 'yes <id>' within the timeout."""
    return _gate.request(action, detail or {}, tier=2, actor="luna")


def confirm(pending_id: str, by_user_id: str) -> bool:
    """Confirm a pending request. Only the allowlisted Telegram user id counts; expired or unknown ids are a no."""
    return _gate.confirm(pending_id, str(by_user_id), ENV.telegram_user_id)


def is_confirmed(pending_id: str) -> bool:
    return _gate.is_confirmed(pending_id)


def pending() -> list[dict]:
    """Open approval requests that have not expired."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with audit._conn() as con:
        rows = con.execute("SELECT id, created, expires, tier, action, detail FROM pending "
                           "WHERE status='pending' AND expires > ? ORDER BY created", (now,)).fetchall()
    out = []
    for r in rows:
        d = dict(zip(["id", "created", "expires", "tier", "action", "detail"], r))
        try:
            d["detail"] = json.loads(d["detail"])
        except (TypeError, json.JSONDecodeError):
            pass
        out.append(d)
    return out
