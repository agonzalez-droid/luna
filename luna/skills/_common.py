"""Shared helpers for skills: service HTTP calls that fail fast, small file readers.

Skills never import a service module. They talk to services over HTTP on the
ports in core.config.PORTS, with short timeouts, and say in one line when a
service is down. That keeps the Jarvis layer deletable without trading noticing.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import yaml

from ..core.config import PORTS, TZ_LOCAL

TIMEOUT = 3.0


def service_url(name: str) -> str:
    return f"http://127.0.0.1:{getattr(PORTS, name)}"


def http_get(service: str, path: str, timeout: float = TIMEOUT) -> tuple[dict | list | None, str]:
    """Returns (json, '') or (None, 'service X not reachable')."""
    try:
        r = httpx.get(service_url(service) + path, timeout=timeout)
        r.raise_for_status()
        return r.json(), ""
    except Exception as e:  # noqa: BLE001
        return None, f"service {service} not reachable ({type(e).__name__})"


def http_post(service: str, path: str, body: dict | None = None, headers: dict | None = None,
              timeout: float = TIMEOUT) -> tuple[dict | list | None, str]:
    try:
        r = httpx.post(service_url(service) + path, json=body or {}, headers=headers or {}, timeout=timeout)
        r.raise_for_status()
        return r.json(), ""
    except Exception as e:  # noqa: BLE001
        return None, f"service {service} not reachable ({type(e).__name__})"


def now_local() -> datetime:
    return datetime.now(TZ_LOCAL)


def today() -> date:
    return now_local().date()


def utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def age_seconds(iso) -> float | None:
    """Seconds since a timestamp given as ISO text, a datetime/date, or an epoch number. None if unreadable."""
    if iso is None or iso == "":
        return None
    try:
        if isinstance(iso, (int, float)):
            dt = datetime.fromtimestamp(float(iso), tz=timezone.utc)
        elif isinstance(iso, datetime):
            dt = iso
        elif isinstance(iso, date):
            dt = datetime(iso.year, iso.month, iso.day)
        else:
            dt = datetime.fromisoformat(str(iso).strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds()
    except (ValueError, TypeError, OverflowError):
        return None


def human_age(seconds: float | None) -> str:
    if seconds is None:
        return "never"
    if seconds < 90:
        return f"{int(seconds)}s"
    if seconds < 5400:
        return f"{int(seconds // 60)}m"
    if seconds < 172800:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


def read_yaml_list(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        data = yaml.safe_load(path.read_text()) or []
    except yaml.YAMLError:
        return []
    return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def slugify(text: str, n: int = 40) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:n] or "untitled"


def to_date(v) -> date | None:
    """Best-effort: date, datetime, 'YYYY-MM-DD', 'YYYY-MM-DDTHH:MM'."""
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v.strip()[:19]).date()
        except ValueError:
            return None
    return None
