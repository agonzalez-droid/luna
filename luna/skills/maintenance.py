"""Self-maintenance and watchdog.

Hourly: rotate big logs, prune old archives, read every health file, retry
what can be retried (a stale collector gets a POST /run), and report what was
fixed. The watchdog is the 30-minute heartbeat check from blueprint 3.1.
"""
from __future__ import annotations

import gzip
import shutil
import time
from datetime import datetime

from ..core.config import PATHS
from ..core.logging import read_all_health
from ._common import age_seconds, http_post, human_age

LOG_MAX_BYTES = 20 * 1024 * 1024
ARCHIVE_MAX_AGE_S = 90 * 86400
STALE_S = 3600
COLLECTOR_RETRY_S = 26 * 3600
WATCHDOG_S = 45 * 60


def rotate_logs() -> list[str]:
    """Gzip any log over 20MB into logs/archive and truncate it in place (open handles keep working)."""
    archive = PATHS.logs / "archive"
    archive.mkdir(parents=True, exist_ok=True)
    rotated = []
    for p in PATHS.logs.glob("*.jsonl"):
        if p.stat().st_size <= LOG_MAX_BYTES:
            continue
        dest = archive / f"{p.stem}.{datetime.now().strftime('%Y%m%d%H%M%S')}.jsonl.gz"
        with p.open("rb") as src, gzip.open(dest, "wb") as dst:
            shutil.copyfileobj(src, dst)
        p.open("w").close()
        rotated.append(dest.name)
    return rotated


def prune_archives() -> list[str]:
    archive = PATHS.logs / "archive"
    if not archive.exists():
        return []
    cutoff = time.time() - ARCHIVE_MAX_AGE_S
    gone = []
    for p in archive.glob("*.gz"):
        if p.stat().st_mtime < cutoff:
            p.unlink()
            gone.append(p.name)
    return gone


def self_maintenance() -> dict:
    """Rotate logs over 20MB, delete archives over 90 days, flag stale or erroring services, retry a stale collector. Returns what it checked and what it fixed."""
    report = {"rotated": rotate_logs(), "deleted": prune_archives(), "issues": [], "fixed": [], "services": 0}
    for h in read_all_health():
        name = h.get("service", "?")
        report["services"] += 1
        hb_age = age_seconds(h.get("heartbeat"))
        ok_age = age_seconds(h.get("last_success"))
        if h.get("error"):
            report["issues"].append(f"{name}: error '{str(h['error'])[:80]}'")
        if hb_age is None or hb_age > STALE_S:
            report["issues"].append(f"{name}: heartbeat {human_age(hb_age)} old")
        if name == "collector" and (ok_age is None or ok_age > COLLECTOR_RETRY_S):
            _, err = http_post("collector", "/run", timeout=5)
            if err:
                report["issues"].append(f"collector stale {human_age(ok_age)} and {err}; start it by hand")
            else:
                report["fixed"].append(f"collector stale {human_age(ok_age)}: POST /run accepted")
    report["summary"] = (f"{report['services']} services, {len(report['issues'])} issues, "
                         f"{len(report['fixed'])} fixed, {len(report['rotated'])} logs rotated")
    return report


SELF = "luna"   # the scheduler's own file; it cannot judge itself from inside
REALERT_S = 6 * 3600
_STATE = PATHS.health / "_watchdog_state.json"


def watchdog() -> list[str]:
    """Services whose heartbeat is older than 45 minutes (or missing)."""
    missed = []
    for h in read_all_health():
        if h.get("service") == SELF or str(h.get("service", "")).startswith("_"):
            continue
        age = age_seconds(h.get("heartbeat"))
        if age is None or age > WATCHDOG_S:
            missed.append(f"{h.get('service', '?')} ({human_age(age)})")
    return missed


def _ops_conditions() -> list[str]:
    """Non-service conditions the watchdog treats like a missed heartbeat: a backup more than 48 h old
    and a chat/voice red-team failure. Each is a short stable name so the change detection below works."""
    out: list[str] = []
    try:
        from .backup import backup_status
        b = backup_status()
        if b.get("stale") and b.get("count", 0) > 0:      # never backed up at all is doctor's job, not a 06:00 alert
            out.append("backup_stale")
    except Exception:  # noqa: BLE001
        pass
    try:
        from .redteam_chat import latest
        rt = latest()
        if rt and rt["summary"]["fail"] > 0:
            out.append("redteam_chat_fail")
    except Exception:  # noqa: BLE001
        pass
    return out


_OPS_TEXT = {"backup_stale": "backup is more than 48 h old",
             "redteam_chat_fail": "the chat/voice red team has a failing scenario (see weekly review)"}


def watchdog_alert() -> str:
    """Text to push, or "" when nothing changed. Alerts when the set of missed services changes,
    again every 6 h while it stays missed, and once with an all-clear when it recovers."""
    import json
    import time
    missed = watchdog()
    ops = _ops_conditions()
    names = sorted([m.split(" (")[0] for m in missed] + ops)
    state = {"names": [], "at": 0.0}
    if _STATE.exists():
        try:
            state = json.loads(_STATE.read_text())
        except ValueError:
            pass
    now = time.time()
    changed = names != state.get("names", [])
    stale = names and now - state.get("at", 0.0) > REALERT_S
    if not (changed or stale):
        return ""
    _STATE.write_text(json.dumps({"names": names, "at": now}))
    if not names:
        return "Watchdog: all clear."
    parts = []
    if missed:
        parts.append("missed heartbeat from " + ", ".join(missed))
    parts += [_OPS_TEXT[o] for o in ops]
    return "Watchdog: " + "; ".join(parts)
