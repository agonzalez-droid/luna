"""Structured JSON logging + per-service health files + heartbeat.

Every service calls `get_logger(name)` and `Health(name)`. The watchdog and
the daily brief read the health directory; nothing else needs to know how
services report.
"""
from __future__ import annotations

import json
import os
import threading
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from .config import PATHS


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "level": record.levelname,
            "service": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        extra = getattr(record, "extra", None)
        if extra:
            payload.update(extra)
        return json.dumps(payload, default=str)


def get_logger(name: str) -> logging.Logger:
    log = logging.getLogger(name)
    if log.handlers:
        return log
    log.setLevel(logging.INFO)
    fh = logging.FileHandler(PATHS.logs / f"{name}.jsonl")
    fh.setFormatter(_JsonFormatter())
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
    log.addHandler(fh)
    log.addHandler(sh)
    log.propagate = False
    return log


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Health:
    """One JSON file per service. `ok()` and `fail()` are the only two verbs."""

    def __init__(self, service: str, path: Path | None = None):
        self.service = service
        self.path = path or (PATHS.health / f"{service}.json")

    def _read(self) -> dict:
        # A concurrent os.replace makes read_text raise PermissionError on Windows for a few ms; retry, then
        # treat the file as unreadable rather than crash a heartbeat.
        for attempt in range(6):
            if not self.path.exists():
                break
            try:
                return json.loads(self.path.read_text())
            except json.JSONDecodeError:
                break
            except PermissionError:
                time.sleep(0.02 * (attempt + 1))
            except OSError:
                break
        return {"service": self.service}

    def _write(self, d: dict) -> None:
        d["service"] = self.service
        d["heartbeat"] = _now()
        # Atomic: the watchdog reads these files from another process; a half-written file reads as "never".
        # Several processes share one service file (scheduler, chat server, bots all heartbeat "luna"),
        # so the temp name carries the pid and the replace is retried: on Windows a reader holding the
        # file for a few ms makes os.replace fail with WinError 5/32 instead of waiting.
        tmp = self.path.with_name(f"{self.path.stem}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(d, indent=2, default=str))
        for attempt in range(10):
            try:
                os.replace(tmp, self.path)
                return
            except (PermissionError, FileExistsError):
                time.sleep(0.02 * (attempt + 1))
        try:
            tmp.unlink()
        except OSError:
            pass

    def heartbeat(self) -> None:
        self._write(self._read())

    def start_heartbeat(self, minutes: float = 10) -> None:
        """Daemon thread that heartbeats on an interval. For long-lived processes that otherwise only
        report when something happens (a chat bot, a query-only API)."""
        import threading

        def loop():
            while True:
                time.sleep(minutes * 60)
                try:
                    self.heartbeat()
                except Exception:  # noqa: BLE001
                    pass
        threading.Thread(target=loop, name=f"heartbeat-{self.service}", daemon=True).start()

    def ok(self, **info) -> None:
        d = self._read()
        d.update({"last_run": _now(), "last_success": _now(), "error": None, **info})
        self._write(d)

    def fail(self, error: str, **info) -> None:
        d = self._read()
        d.update({"last_run": _now(), "error": error, **info})
        self._write(d)

    def read(self) -> dict:
        return self._read()


def read_all_health() -> list[dict]:
    out = []
    for p in sorted(PATHS.health.glob("*.json")):
        try:
            out.append(json.loads(p.read_text()))
        except json.JSONDecodeError:
            out.append({"service": p.stem, "error": "unreadable health file"})
    return out


def stale(health: dict, max_age_s: int = 3600) -> bool:
    hb = health.get("heartbeat")
    if not hb:
        return True
    age = time.time() - datetime.fromisoformat(hb).timestamp()
    return age > max_age_s
