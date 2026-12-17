"""Property Intel skills (Tier 0): status, search, explain over the DFW pipeline.

Thin HTTP wrappers around luna.services.property. Read-only. There is no
outreach skill here; contacting an owner or agent is Tier 2 (blueprint 6.4)
and is not built yet.
"""
from __future__ import annotations

from ._common import http_get


def property_status() -> dict:
    """Property Intel status: parcel count, recognised distress-signal columns, parcels with 3+ signals, outcome column counts. Read-only."""
    data, err = http_get("property", "/property/status")
    return data if data is not None else {"available": False, "error": err}


def property_search(min_signals: int = 3, limit: int = 10) -> dict:
    """Parcels with at least min_signals stacked distress signals, most-stacked first. Returns rows with a signal_count and the list of signals that fired."""
    data, err = http_get("property", f"/property/search?min_signals={int(min_signals)}&limit={int(limit)}", timeout=10)
    return data if data is not None else {"available": False, "error": err, "rows": []}


def property_explain(parcel_id: str) -> dict:
    """Everything the pipeline knows about one parcel: every non-null field and which signals fired."""
    data, err = http_get("property", f"/property/explain/{parcel_id}")
    return data if data is not None else {"available": False, "error": err}
