"""Deal screener skills: screen a flip or rental, explain a record, list recent, write a memo.

Thin HTTP wrappers around luna.services.deals (Tier 0 reads; the service's own
record write is Tier 1 and audit-logged there). The memo is rendered from the
glass-box record by a template and, when a model is present, polished by
llm.ask(tier="heavy"); the stub route keeps the template. Nothing here contacts
a seller, agent or lender: that is Tier 2 and is not built.

## Integration
- Tool functions: `deal_screen`, `deal_explain`, `deal_list`, `deal_memo`.
- scripts/start_all.py PROCS: `"deals": [PY, "-m", "luna.services.deals.service", "--serve"]` (port 8106).
- luna/tools/agent.py TOOL_GROUPS suggestion:
  `"deals": (("deal", "flip", "rental", "arv", "mao", "cap rate", "cash flow", "rehab", "screen this", "70% rule", "dscr"),
             ("deal_screen", "deal_explain", "deal_list", "deal_memo"))`
- Dashboard line: `health/deals.json` -> last_deal, verdict.
- No scheduler jobs.
"""
from __future__ import annotations

import json

from ..core import llm
from ..core.config import PATHS
from ._common import http_get, http_post


def deal_screen(kind: str, purchase: float, arv: float = 0, rent: float = 0, rehab: float = 0, address: str = "") -> dict:
    """Screen a real-estate deal. kind='flip' needs purchase, arv, rehab; kind='rental' needs purchase, rent. Returns verdict, the rule that decided it, outputs, assumptions and the record id."""
    kind = (kind or "").strip().lower()
    if kind not in ("flip", "rental"):
        return {"error": "kind must be 'flip' or 'rental'"}
    inputs: dict = {"purchase": float(purchase), "rehab": float(rehab)}
    if kind == "flip":
        if not arv:
            return {"error": "a flip needs arv (after-repair value)"}
        inputs["arv"] = float(arv)
    else:
        if not rent:
            return {"error": "a rental needs rent (monthly)"}
        inputs["rent"] = float(rent)
    data, err = http_post("deals", "/deals/screen", {"kind": kind, "address": address, "inputs": inputs}, timeout=10)
    if data is None:
        return {"error": err}
    return {k: data.get(k) for k in ("id", "kind", "address", "verdict", "rule", "outputs", "assumptions", "comps", "comps_note")}


def deal_explain(deal_id: str) -> dict:
    """Everything in one deal record: inputs, every assumption and its source, outputs, verdict, rule, sensitivity grid, comps."""
    data, err = http_get("deals", f"/deals/{deal_id}")
    if data is not None:
        return data
    rec = _read_local(deal_id)
    return rec if rec is not None else {"error": err}


def deal_list() -> dict:
    """The last 20 screened deals: id, kind, address, verdict, rule, headline number (profit or annual cash flow)."""
    data, err = http_get("deals", "/deals")
    return data if data is not None else {"error": err, "deals": []}


def _read_local(deal_id: str) -> dict | None:
    """Records are plain JSON under PATHS.records, so a memo still renders when the service is down."""
    if not deal_id.replace("_", "").isalnum():
        return None
    p = PATHS.records / f"deal_{deal_id}.json"
    try:
        return json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def _money(x) -> str:
    return "n/a" if x is None else f"${x:,.0f}"


def _pct(x) -> str:
    return "n/a" if x is None else f"{x:.1%}"


def render_memo(rec: dict) -> str:
    """Deterministic memo in Luna's voice. Lead with the verdict and the number that drove it."""
    o = rec.get("outputs", {})
    i = rec.get("inputs", {})
    where = rec.get("address") or "no address"
    lines = [f"Deal {rec.get('id')}: {where} ({rec.get('kind')})",
             f"Verdict: {str(rec.get('verdict', '')).upper()}. {rec.get('rule', '')}."]
    if rec.get("kind") == "flip":
        lines.append(f"ARV {_money(i.get('arv'))}. Purchase {_money(i.get('purchase'))}. Rehab {_money(i.get('rehab'))}. "
                     f"MAO {_money(o.get('mao'))}.")
        lines.append(f"All-in {_money(o.get('all_in'))}. Profit {_money(o.get('profit'))}. "
                     f"ROI {_pct(o.get('roi'))}, {_pct(o.get('roi_annualized'))} annualized over {i.get('hold_months')} months.")
        fin = i.get("finance")
        lines.append("Financed: " + (f"{fin['ltv']:.0%} LTV at {fin['rate']:.1%}, {fin['points']*100:.1f} points." if fin else "all cash."))
    else:
        lines.append(f"Purchase {_money(i.get('purchase'))}. Rent {_money(i.get('rent'))}/mo. Rehab {_money(i.get('rehab'))}.")
        lines.append(f"NOI {_money(o.get('noi'))}. Cap rate {_pct(o.get('cap_rate'))}. "
                     f"Cash flow {_money(o.get('cash_flow'))}/yr. Cash-on-cash {_pct(o.get('cash_on_cash'))}."
                     + (f" DSCR {o['dscr']:.2f}." if o.get("dscr") is not None else ""))
        lines.append(f"1% rule: {'yes' if o.get('one_pct_rule') else 'no'} (needs {_money(o.get('one_pct_rent'))}/mo). "
                     f"Break-even rent {_money(o.get('break_even_rent'))}/mo.")
    sens = rec.get("sensitivity") or {}
    if sens.get("cells"):
        w = sens["worst"]
        key = "profit" if rec.get("kind") == "flip" else "cash_flow"
        moves = ", ".join(f"{k} {v:+.0%}" for k, v in w["deltas"].items())
        lines.append(f"Worst case on the grid ({moves}): {key.replace('_', ' ')} {_money(w.get(key))}, {w['verdict']}. "
                     f"{sens['fails']} of {len(sens['cells'])} cells fail.")
    comps = rec.get("comps") or []
    lines.append(f"Comps: {len(comps)} from Property Intel." if comps else f"Comps: none. {rec.get('comps_note', '')}".rstrip())
    defaults = [a for a in rec.get("assumptions", []) if a.get("source") == "default" and a.get("value") is not None]
    if defaults:
        lines.append("Defaulted, not given: " + "; ".join(
            f"{a['name']} {a['value']:,.4g}" if isinstance(a["value"], (int, float)) and not isinstance(a["value"], bool)
            else f"{a['name']} {a['value']}" for a in defaults) + ".")
    return "\n".join(lines)


def deal_memo(deal_id: str) -> str:
    """A short plain-text memo on one screened deal: verdict first, then the number that drove it, costs, sensitivity, comps and defaulted assumptions."""
    rec = deal_explain(deal_id)
    if "error" in rec and "id" not in rec:
        return f"No deal {deal_id}: {rec['error']}"
    memo = render_memo(rec)
    polished = llm.ask(
        "Tighten this deal memo. Keep every number and the verdict. Short sentences. No hedging, no filler. "
        "Plain text, no headings, no more than 10 lines.\n\n" + memo,
        system="You are Luna. You write like a sharp analyst, not a chatbot.", tier="heavy")
    text = (polished.get("text") or "").strip()
    # The stub echoes the prompt; a model that drops the verdict or the id is not an improvement either.
    if polished.get("route") == "stub" or str(rec.get("verdict", "")).upper() not in text.upper() or len(text) < 40:
        return memo
    return text
