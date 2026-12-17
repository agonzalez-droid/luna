"""Research memo: one page, Andres's voice, filed to PATHS.research.

Sources gathered: the knowledge base, the valuation service if a ticker shows
up in the question, and quant status. The heavy model writes; the memo records
which sources were actually reachable so a missing one is visible, not hidden.
"""
from __future__ import annotations

import json
import re

from ..core.config import PATHS
from ..core.llm import ask
from . import knowledge
from ._common import http_get, slugify, today

SYSTEM = ("You write research memos for Andres, a finance student who builds his own quant system. "
          "Voice: short sentences. No hedging. No buzzwords. No corporate filler. Plain as Times New Roman. "
          "Say what is known, what is not, and what you would do. One page at most. "
          "Headings: Question, What we know, What we don't, Call. Never invent numbers; cite the source block.")

_NOT_TICKERS = {"A", "I", "AI", "US", "USA", "GDP", "CEO", "CFO", "SEC", "FED", "IRA", "ETF", "DCF", "PE",
                "EPS", "ROE", "ROIC", "WACC", "EV", "OK", "THE", "AND", "OR", "VS", "Q", "IPO", "LLM", "API"}


def find_ticker(question: str) -> str | None:
    """First uppercase 1-5 letter token that is not a common acronym. $AAPL and BRK-B also count."""
    for tok in re.findall(r"\$?\b[A-Z]{1,5}(?:[.-][A-Z])?\b", question):
        t = tok.lstrip("$")
        if t not in _NOT_TICKERS and (tok.startswith("$") or len(t) >= 2):
            return t
    return None


def research_memo(question: str) -> dict:
    """Write a one-page research memo on a question: pulls your notes, a valuation if a ticker is named, and quant status; saved to data/research/. Returns {path, text, sources}."""
    sources: dict[str, object] = {}
    hits = knowledge.search(question, k=5)
    sources["knowledge_base"] = [f"[{h['doc']}] {h['chunk'][:600]}" for h in hits] or "no matching notes"
    ticker = find_ticker(question)
    if ticker:
        val, err = http_get("valuation", f"/value/{ticker}", timeout=20)
        sources[f"valuation_{ticker}"] = val if val is not None else err
    q, err = http_get("quant", "/quant/status")
    sources["quant_status"] = {k: q.get(k) for k in ("equity", "drawdown", "regime", "halted")} if q else err

    prompt = (f"Question: {question}\n\nSource block (JSON):\n{json.dumps(sources, default=str)[:9000]}\n\n"
              "Write the memo.")
    r = ask(prompt, system=SYSTEM, tier="heavy")
    PATHS.research.mkdir(parents=True, exist_ok=True)
    path = PATHS.research / f"memo_{slugify(question)}_{today().isoformat()}.md"
    path.write_text(f"# Memo: {question}\n\n_{today().isoformat()} · model route: {r['route']} {r['note']}_\n\n"
                    f"{r['text']}\n\n---\nSources used: {', '.join(sources)}\n")
    return {"path": str(path), "text": r["text"], "route": r["route"], "sources": list(sources)}
