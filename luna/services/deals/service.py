"""Deal screener service (Blueprint 6.4 follow-on): flip and rental math, glass-box records.

Read-only on the world (Tier 0), writes its own records (Tier 1, audit-logged).
Each screen writes `deal_<id>.json` to PATHS.records with the inputs, every
assumption, the outputs, the verdict and the rule that decided it, plus a
sensitivity grid. If Property Intel (luna.services.property) is up, parcels
from the pipeline on the same street are attached as `comps`; when it is not,
`comps` is `[]` and `comps_note` says why. Nothing is made up to fill the gap.

    python -m luna.services.deals.service --serve
    python -m luna.services.deals.service flip --purchase 180000 --rehab 35000 --arv 290000
    python -m luna.services.deals.service rental --purchase 180000 --rent 1900 --rehab 10000
"""
from __future__ import annotations

import argparse
import json
import re
import secrets
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from luna.core import ENV, PORTS, Health, audit_log, get_logger
from luna.core import config as cfg

from . import model

SERVICE = "deals"
log = get_logger(SERVICE)
health = Health(SERVICE)
COMPS_TIMEOUT = 2.0
COMPS_LIMIT = 5
_STOP = {"st", "street", "ave", "avenue", "rd", "road", "dr", "drive", "ln", "lane", "ct", "court", "blvd", "n", "s", "e", "w",
         "north", "south", "east", "west", "tx", "texas"}


def records_dir() -> Path:
    """Read PATHS at call time so tests and sandboxes can repoint it."""
    p = cfg.PATHS.records
    p.mkdir(parents=True, exist_ok=True)
    return p


def new_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "_" + secrets.token_hex(3)


def _street_key(address: str) -> str:
    """'1234 N Main St, Fort Worth TX' -> 'main'. The street name is the only comp key the pipeline offers."""
    toks = [t for t in re.sub(r"[^a-z0-9 ]", " ", address.lower()).split() if not t.isdigit() and t not in _STOP]
    return toks[0] if toks else ""


def _property_url(path: str) -> str:
    return f"http://127.0.0.1:{PORTS.property}{path}"


def fetch_comps(address: str, parcel_id: str = "") -> dict:
    """Ask Property Intel for parcels on the same street (and the subject parcel, if an id is given).

    These are pipeline rows, not verified sales: the pipeline has no sale-comp query, so the note says
    exactly what was matched. Any failure degrades to comps=[] with the reason.
    """
    out: dict = {"comps": [], "subject_parcel": None, "comps_note": ""}
    if parcel_id and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", parcel_id):
        out["comps_note"] = "parcel id ignored: letters, digits, - and _ only. "
        parcel_id = ""
    if parcel_id:
        try:
            r = httpx.get(_property_url(f"/property/explain/{parcel_id}"), timeout=COMPS_TIMEOUT)
            if r.status_code == 200 and r.json().get("available"):
                out["subject_parcel"] = r.json()
            else:
                out["comps_note"] = f"parcel {parcel_id} not found in Property Intel. "
        except Exception as e:  # noqa: BLE001
            out["comps_note"] = f"Property Intel not reachable for parcel lookup ({type(e).__name__}). "
    key = _street_key(address or "")
    if not key:
        out["comps_note"] += "no address given; no comps looked up."
        return out
    try:
        r = httpx.get(_property_url("/property/search"), params={"min_signals": 0, "limit": 500}, timeout=COMPS_TIMEOUT)
        r.raise_for_status()
        data = r.json()
    except Exception as e:  # noqa: BLE001
        out["comps_note"] += f"Property Intel not reachable ({type(e).__name__}); comps: none."
        return out
    if not data.get("available"):
        out["comps_note"] += "Property Intel has no database loaded; comps: none."
        return out
    rows = data.get("rows") or []
    addr_cols = [c for c in (rows[0].keys() if rows else []) if "addr" in c.lower() or "situs" in c.lower()]
    hits = []
    for row in rows:
        text = " ".join(str(row.get(c) or "") for c in addr_cols)
        if key and key == _street_key(text):
            hits.append({k: v for k, v in row.items() if v is not None})
        if len(hits) >= COMPS_LIMIT:
            break
    out["comps"] = hits
    out["comps_note"] = (f"{len(hits)} pipeline parcel(s) on '{key}'; these are distress-pipeline rows, not verified sales"
                         if hits else f"no pipeline parcels on '{key}'; comps: none.")
    return out


class ScreenRequest(BaseModel):
    kind: str = Field(pattern="^(flip|rental)$")
    address: str = ""
    parcel_id: str = ""
    inputs: dict = Field(default_factory=dict)


def run_screen(kind: str, inputs: dict, address: str = "", parcel_id: str = "") -> dict:
    """Run the model, attach comps, write the record, audit-log it (Tier 1). Returns the record."""
    fn = model.flip_analysis if kind == "flip" else model.rental_analysis
    try:
        res = fn(**inputs)
        sens = model.sensitivity(kind, inputs)
    except (TypeError, ValueError, AttributeError) as e:   # AttributeError: finance given as a number or string
        raise HTTPException(422, f"bad inputs for {kind}: {e}") from e
    rec = {
        "id": new_id(), "kind": kind, "address": address, "parcel_id": parcel_id,
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "inputs": res["inputs"], "assumptions": res["assumptions"], "outputs": res["outputs"],
        "verdict": res["verdict"], "rule": res["rule"], "sensitivity": sens,
        **fetch_comps(address, parcel_id),
    }
    path = records_dir() / f"deal_{rec['id']}.json"
    path.write_text(json.dumps(rec, indent=2, default=str))
    audit_log("deals", 1, "deal_screen", {"id": rec["id"], "kind": kind, "verdict": rec["verdict"], "address": address})
    health.ok(last_deal=rec["id"], verdict=rec["verdict"])
    return rec


def read_record(deal_id: str) -> dict | None:
    if not re.fullmatch(r"[A-Za-z0-9_]+", deal_id):
        return None
    p = records_dir() / f"deal_{deal_id}.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except json.JSONDecodeError:
        return None


def _summary(rec: dict) -> dict:
    o = rec.get("outputs", {})
    headline = o.get("profit") if rec.get("kind") == "flip" else o.get("cash_flow")
    return {"id": rec.get("id"), "kind": rec.get("kind"), "address": rec.get("address"), "created": rec.get("created"),
            "verdict": rec.get("verdict"), "rule": rec.get("rule"), "headline": headline,
            "comps": len(rec.get("comps") or [])}


def list_records(n: int = 20) -> list[dict]:
    files = sorted(records_dir().glob("deal_*.json"), key=lambda p: p.name, reverse=True)[:n]
    out = []
    for p in files:
        try:
            out.append(_summary(json.loads(p.read_text())))
        except (OSError, json.JSONDecodeError):
            continue
    return out


app = FastAPI(title="Luna deal screener", version="0.1")


@app.get("/health")
def get_health() -> dict:
    return {"service": SERVICE, "ok": True, "records": len(list(records_dir().glob("deal_*.json"))), "read_only": True}


@app.post("/deals/screen")
def screen(req: ScreenRequest) -> dict:
    return run_screen(req.kind, req.inputs, req.address, req.parcel_id)


@app.get("/deals")
def deals() -> dict:
    rows = list_records(20)
    return {"count": len(rows), "deals": rows}


@app.get("/deals/{deal_id}")
def get_deal(deal_id: str) -> dict:
    rec = read_record(deal_id)
    if rec is None:
        raise HTTPException(404, f"no deal {deal_id}")
    return rec


def _cli(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="luna.services.deals.service")
    sub = ap.add_subparsers(dest="kind", required=True)
    f = sub.add_parser("flip")
    f.add_argument("--purchase", type=float, required=True)
    f.add_argument("--rehab", type=float, required=True)
    f.add_argument("--arv", type=float, required=True)
    f.add_argument("--hold-months", type=float, default=6)
    f.add_argument("--address", default="")
    r = sub.add_parser("rental")
    r.add_argument("--purchase", type=float, required=True)
    r.add_argument("--rent", type=float, required=True)
    r.add_argument("--rehab", type=float, default=0)
    r.add_argument("--address", default="")
    ns = ap.parse_args(argv)
    inputs = {k: v for k, v in vars(ns).items() if k not in ("kind", "address") and v is not None}
    rec = run_screen(ns.kind, inputs, ns.address)
    print(json.dumps({k: rec[k] for k in ("id", "verdict", "rule", "outputs", "assumptions", "comps_note")}, indent=2, default=str))
    return 0


def main(argv: list[str]) -> int:
    if "--serve" in argv:
        import uvicorn
        health.ok(started=True)
        health.start_heartbeat(10)
        uvicorn.run(app, host=ENV.bind_host, port=PORTS.deals, log_level="warning")
        return 0
    return _cli(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
