"""LLM routing with a cost cap.

`ask(prompt, tier="light"|"heavy")`:
  light  → local Ollama model (free). Used for routing, summaries, the brief.
  heavy  → Claude API, only if the month-to-date spend is under the cap in the
           limits file; otherwise falls back to light and says so.

No key? Everything runs light. No Ollama? Returns a deterministic stub so the
pipeline never blocks on a model being absent.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import httpx

from .config import ENV, PATHS
from .limits import load_limits
from .logging import get_logger

log = get_logger("llm")

# Per-million-token list prices (input, output), used only to track spend against the cap.
# Unknown models are charged at the Sonnet rate so the cap errs on the safe side.
PRICES: dict[str, tuple[float, float]] = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-opus-5-5": (5.0, 25.0),
}
_DEFAULT_PRICE = (2.0, 10.0)


def _spend_db() -> sqlite3.Connection:
    con = sqlite3.connect(PATHS.data / "llm_spend.sqlite")
    con.execute("CREATE TABLE IF NOT EXISTS spend (ts TEXT, model TEXT, tokens_in INT, tokens_out INT, usd REAL)")
    return con


def month_to_date_usd() -> float:
    ym = datetime.now(timezone.utc).strftime("%Y-%m")
    with closing(_spend_db()) as con, con:
        row = con.execute("SELECT coalesce(sum(usd),0) FROM spend WHERE substr(ts,1,7)=?", (ym,)).fetchone()
    return float(row[0])


def _record(model: str, tin: int, tout: int, cache_read: int = 0) -> None:
    pin, pout = PRICES.get(model, _DEFAULT_PRICE)
    usd = tin / 1e6 * pin + tout / 1e6 * pout + cache_read / 1e6 * pin * 0.1   # cache reads bill at 10% of input
    with closing(_spend_db()) as con, con:
        con.execute("INSERT INTO spend VALUES (?,?,?,?,?)",
                    (datetime.now(timezone.utc).isoformat(timespec="seconds"), model, tin, tout, usd))


def record_usd(model: str, usd: float, tokens_in: int = 0, tokens_out: int = 0) -> None:
    """Bill a spend already priced in dollars (Claude Code reports `total_cost_usd` itself).
    Same table as `_record`, so `month_to_date_usd` and the cap see it."""
    with closing(_spend_db()) as con, con:
        con.execute("INSERT INTO spend VALUES (?,?,?,?,?)",
                    (datetime.now(timezone.utc).isoformat(timespec="seconds"), model, int(tokens_in), int(tokens_out),
                     float(usd)))


MIN_FREE_GB_FOR_MODEL = 2.0


def disk_free_gb(path=None) -> float:
    import shutil
    try:
        return shutil.disk_usage(str(path or PATHS.home)).free / 1e9
    except Exception:  # noqa: BLE001
        return 999.0


def _ollama(prompt: str, system: str) -> str | None:
    # Loading a 5 GB model with no pagefile headroom hard-crashes Windows. Refuse rather than risk it.
    free = disk_free_gb()
    if free < MIN_FREE_GB_FOR_MODEL:
        log.warning(f"refusing to call the local model: only {free:.1f} GB free on disk (need {MIN_FREE_GB_FOR_MODEL})")
        return None
    try:
        r = httpx.post(f"{ENV.ollama_url}/api/generate",
                       json={"model": ENV.ollama_model, "prompt": prompt, "system": system, "stream": False,
                             "options": {"num_ctx": ENV.ollama_num_ctx}, "keep_alive": "10m"},
                       timeout=120)
        r.raise_for_status()
        return r.json().get("response", "").strip()
    except Exception as e:  # noqa: BLE001
        log.warning(f"ollama unavailable: {e}")
        return None


def _claude(prompt: str, system: str, model: str | None = None, max_tokens: int = 1500) -> str | None:
    if not ENV.anthropic_key:
        return None
    try:
        import anthropic  # lazy; optional dependency
        client = anthropic.Anthropic(api_key=ENV.anthropic_key)
        model = model or ENV.claude_heavy_model
        msg = client.messages.create(model=model, max_tokens=max_tokens, system=system,
                                     messages=[{"role": "user", "content": prompt}])
        _record(model, msg.usage.input_tokens, msg.usage.output_tokens)
        return msg.content[0].text
    except Exception as e:  # noqa: BLE001
        log.warning(f"claude call failed: {e}")
        return None


def cap_usd() -> float:
    try:
        return float(load_limits(strict=False).api_cost_cap_usd_month)
    except Exception:  # noqa: BLE001
        return 10.0


def under_cap() -> tuple[bool, float, float]:
    """(ok, month_to_date, cap). One place every Claude call checks before spending."""
    cap = cap_usd()
    mtd = month_to_date_usd()
    return mtd < cap, mtd, cap


def ask(prompt: str, *, system: str = "You are Luna, a concise personal assistant.", tier: str = "light") -> dict:
    """Returns {'text', 'route', 'note'}. Never raises; never blocks the pipeline."""
    try:
        cap = load_limits(strict=False).api_cost_cap_usd_month
    except Exception:  # noqa: BLE001
        cap = 10.0
    note = ""
    if tier in ("heavy", "review"):
        # "review" is the cheap Claude model (Haiku): good enough to check a draft against rules,
        # a tenth of the price of writing one. Same cap, same fallbacks.
        mtd = month_to_date_usd()
        if mtd < cap:
            out = _claude(prompt, system, model=ENV.claude_chat_model if tier == "review" else None,
                          max_tokens=800 if tier == "review" else 1500)
            if out is not None:
                return {"text": out, "route": "claude", "note": f"mtd ${mtd:.2f} of ${cap:.0f}"}
            note = "claude unavailable; "
        else:
            note = f"API cap reached (${mtd:.2f}/${cap:.0f}); "
    out = _ollama(prompt, system)
    if out is not None:
        return {"text": out, "route": "ollama", "note": note + "routed local"}
    # Deterministic stub so tests and dry runs still produce output.
    stub = "[no model available] " + prompt[:300].replace("\n", " ")
    return {"text": stub, "route": "stub", "note": note + "no local model either; install Ollama (SETUP.md step 6)"}


def ask_json(prompt: str, **kw) -> dict:
    r = ask(prompt + "\nRespond with JSON only.", **kw)
    try:
        s = r["text"]
        s = s[s.index("{"): s.rindex("}") + 1]
        return json.loads(s)
    except Exception:  # noqa: BLE001
        return {"_raw": r["text"], "_route": r["route"]}
