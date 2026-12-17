"""The limits file: read-only to every agent, changed only by the human.

Integrity: the file carries a sha256 of its own content (minus the signature
line). Any agent loading it verifies the hash. A tampered or unsigned file
puts the system into HALT, not into "defaults".
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import yaml

from .config import PATHS

DEFAULT_LIMITS = {
    "version": 1,
    "signed_by": "",
    "max_drawdown_pct": 20.0,
    "daily_loss_pct": 2.0,
    "single_name_pct": 10.0,
    "sector_pct": 30.0,
    "min_cash_pct": 5.0,
    "leverage_allowed": False,
    "options_allowed": False,
    "stale_data_sessions": 1,
    "live_sleeves": ["core"],
    "mode": "paper",            # paper | live | mock
    "account_type": "roth_ira",
    "api_cost_cap_usd_month": 10.0,
    "halt_days_after_drawdown_breach": 30,
}


class LimitsError(RuntimeError):
    pass


@dataclass(frozen=True)
class Limits:
    raw: dict
    sha256: str

    def __getattr__(self, item):
        try:
            return self.raw[item]
        except KeyError as e:
            raise AttributeError(item) from e

    @property
    def is_signed(self) -> bool:
        return bool(self.raw.get("signed_by"))

    @property
    def frac(self):
        """Percent limits as fractions for the math layer."""
        r = self.raw
        return {
            "max_drawdown": r["max_drawdown_pct"] / 100,
            "daily_loss": r["daily_loss_pct"] / 100,
            "single_name": r["single_name_pct"] / 100,
            "sector": r["sector_pct"] / 100,
            "min_cash": r["min_cash_pct"] / 100,
        }


def _content_hash(text: str) -> str:
    body = "\n".join(l for l in text.splitlines() if not l.startswith("sha256:"))
    return hashlib.sha256(body.encode()).hexdigest()


def write_limits(values: dict, path: Path = PATHS.limits_file) -> Limits:
    """Human-only. Writes the file with an embedded content hash."""
    merged = {**DEFAULT_LIMITS, **values}
    text = yaml.safe_dump(merged, sort_keys=False)
    digest = _content_hash(text)
    path.write_text(text + f"sha256: {digest}\n")
    return Limits(raw=merged, sha256=digest)


def load_limits(path: Path = PATHS.limits_file, *, strict: bool = True) -> Limits:
    if not path.exists():
        if strict:
            raise LimitsError("limits file missing; refusing to run. See SETUP.md step 5.")
        return Limits(raw=dict(DEFAULT_LIMITS), sha256="")
    text = path.read_text()
    data = yaml.safe_load(text) or {}
    declared = str(data.pop("sha256", ""))
    actual = _content_hash(text)
    if declared != actual:
        raise LimitsError("limits file hash mismatch: file was edited without re-signing.")
    merged = {**DEFAULT_LIMITS, **data}
    # Account-type hard rules override anything typed.
    if merged.get("account_type") == "roth_ira":
        merged["leverage_allowed"] = False
    return Limits(raw=merged, sha256=actual)
