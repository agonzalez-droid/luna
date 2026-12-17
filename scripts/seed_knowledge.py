#!/usr/bin/env python3
"""Seed Luna's knowledge base with study material and three notes about herself.

    python scripts/seed_knowledge.py [--studydesk ~/Projects/StudyDesk]

1. Copies ~/Projects/StudyDesk/*.md and *.docx into data/knowledge/studydesk/.
   .docx is converted to Markdown with pandoc if installed, else python-docx
   if importable, else copied as-is (the indexer skips .docx and says so).
2. Writes data/knowledge/luna/ with a condensed blueprint, SETUP.md and
   docs/STATUS.md so "what are you / how do I set you up" questions resolve
   from Luna's own notes.
3. Runs knowledge.index().

Idempotent: unchanged sources are not rewritten, so the index stays incremental.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from luna.core.config import PATHS  # noqa: E402
from luna.skills import knowledge  # noqa: E402

DEFAULT_STUDYDESK = Path.home() / "Projects" / "StudyDesk"

BLUEPRINT_CONDENSED = """# Luna, condensed (from docs/BLUEPRINT.md sections 1, 2, 5)

## What Luna is
Luna is Andres's personal operating system: one assistant that runs a set of
independent services. She runs on his own hardware, talks through Telegram
today and voice later, and operates each service with as little human input
as the risk of the action allows.

The first and most important service is a quantitative investing system that
will eventually run a real-money Roth IRA at Alpaca. Other services plug into
the same frame: valuation, property intelligence (the DFW pipeline), red team,
class and study support.

## Design principles
- Luna orchestrates; services do the work. Luna holds no business logic and no money.
- One-way permissions on anything with money. Luna can read, explain, and halt.
  She cannot trade, move funds, or loosen a limit. Those need a human-signed config change.
- Glass box. Every consequential action writes a record: inputs, logic, result, plain-English reason.
- Ladders, not switches. Autonomy, capital, and write access expand in rungs, each earned.
- Boring reliability over clever features. Plumbing first; a nightly job that runs for a year beats any model.
- Pre-register, then test. No signal goes live without a written hypothesis and an out-of-sample test.
  Failures go to the graveyard so they are never retested by accident.

## Calibration decisions (October 19, 2026)
- Host: Windows laptop under WSL2 first; cloud or always-on box later. Migration is a config change.
- Account: Roth IRA. No margin, no leverage, no day trading. Options limited to covered calls and cash-secured puts.
- Broker: Alpaca, paper then live.
- Drawdown limit: 20% default. Can be lowered anytime; raised only by a signed change.
- School data (Telemet, investment-club vendor): research and backtesting only. Production uses free official sources.
- Build method: Claude Code on the laptop; Andres supervises and runs. About 10 hours a week.
- Daily brief: portfolio status and alerts, calendar and deadlines, collector health, top three tasks. 06:45 CT weekdays.

## System overview: four layers
1. Front-ends: Telegram bot, Raspberry Pi voice unit, laptop CLI. Thin clients only.
2. Luna core: conversation, memory, skills, tool routing, the approval gate.
3. Services: Data Collector, Quant (Trader + Risk Officer), Valuation, Property Intel, Red Team.
   Independent processes with their own APIs, credentials, and schedules.
4. Data: point-in-time store (parquet + DuckDB), logs, registry, journals. Nightly backup.

Each layer only talks to the one directly below it. Front-ends never touch
services. Services never talk to each other except through the data layer.
Luna is the only thing that knows about all of them.

## The approval gate
Every action that spends money, sends a message outside the system, changes a
limit, or deletes data passes through one piece of code. It:
1. States exactly what is about to happen, in one sentence, with the numbers.
2. States what the system recommends and why, in one line.
3. Waits for an explicit typed confirmation from the allowlisted user. Spoken "yes" does not count.
4. Logs the request, the confirmation, the timestamp, and the outcome.
5. Times out and treats silence as "no".

## Action tiers
- Tier 0, read: status, explain, search, research memo. No gate.
- Tier 1, internal write: log a hypothesis, update a journal, start a backtest. No gate, logged.
- Tier 2, external effect: send an email, post a listing inquiry, start a paper-trading run. Gate with typed confirmation.
- Tier 3, money or limits: live trade, fund transfer, change a risk limit, add a sleeve.
  Luna cannot initiate these. Only the human can, through a signed config change. Luna may only halt.

## Non-negotiable rules (CLAUDE.md)
Luna cannot trade; her only money-adjacent tool is quant_halt. The Risk
Officer holds the broker keys. The limits file is read-only to code and is
signed by scripts/sign_limits.py; a hash mismatch halts. Every stored row has
as_of and known_at. Never fabricate data. No scraping in production.
"""


def _convert_docx(src: Path, dst_md: Path) -> str:
    """Returns a note: '' on success, otherwise what happened."""
    if shutil.which("pandoc"):
        try:
            subprocess.run(["pandoc", str(src), "-t", "gfm", "-o", str(dst_md)], check=True,
                           capture_output=True, timeout=120)
            return ""
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            note = f"pandoc failed on {src.name}: {e}"
    else:
        note = ""
    try:
        import docx  # python-docx, optional
        d = docx.Document(str(src))
        parts = [p.text for p in d.paragraphs]
        for t in d.tables:
            for row in t.rows:
                parts.append(" | ".join(c.text.strip() for c in row.cells))
        dst_md.write_text("\n\n".join(p for p in parts if p.strip()), encoding="utf-8")
        return ""
    except ImportError:
        pass
    except Exception as e:  # noqa: BLE001
        return f"python-docx failed on {src.name}: {e}"
    # last resort: copy the .docx; the indexer skips it and the note says why
    shutil.copy2(src, dst_md.with_suffix(".docx"))
    return (note + "; " if note else "") + f"copied {src.name} as-is (no pandoc, no python-docx): not indexed"


def _newer(src: Path, dst: Path) -> bool:
    return not dst.exists() or src.stat().st_mtime > dst.stat().st_mtime + 1e-6


def seed_studydesk(studydesk: Path) -> dict:
    out = {"source": str(studydesk), "copied": 0, "unchanged": 0, "notes": []}
    if not studydesk.is_dir():
        out["notes"].append(f"{studydesk} not found; nothing copied")
        return out
    dest = PATHS.knowledge / "studydesk"
    dest.mkdir(parents=True, exist_ok=True)
    for src in sorted(list(studydesk.glob("*.md")) + list(studydesk.glob("*.docx"))):
        if src.name.startswith("~$"):      # Word lock files
            continue
        target = dest / (src.stem + ".md")
        # a .docx may have landed as .md (converted) or .docx (copied as-is); either counts as done
        existing = [target] + ([target.with_suffix(".docx")] if src.suffix.lower() == ".docx" else [])
        if any(not _newer(src, t) for t in existing):
            out["unchanged"] += 1
            continue
        if src.suffix.lower() == ".md":
            shutil.copy2(src, target)
        else:
            note = _convert_docx(src, target)
            if note:
                out["notes"].append(note)
        out["copied"] += 1
    return out


def _write_if_changed(path: Path, text: str) -> bool:
    if path.exists() and path.read_text(encoding="utf-8", errors="ignore") == text:
        return False
    path.write_text(text, encoding="utf-8")
    return True


def seed_luna_docs() -> dict:
    dest = PATHS.knowledge / "luna"
    dest.mkdir(parents=True, exist_ok=True)
    written = []
    if _write_if_changed(dest / "luna-blueprint-condensed.md", BLUEPRINT_CONDENSED):
        written.append("luna-blueprint-condensed.md")
    for src, name in ((ROOT / "SETUP.md", "SETUP.md"), (ROOT / "docs" / "STATUS.md", "STATUS.md")):
        if src.exists():
            if _write_if_changed(dest / name, src.read_text(encoding="utf-8", errors="ignore")):
                written.append(name)
        else:
            written.append(f"(missing source {src.name})")
    return {"dir": str(dest), "written": written}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--studydesk", type=Path, default=DEFAULT_STUDYDESK)
    args = ap.parse_args(argv)
    PATHS.knowledge.mkdir(parents=True, exist_ok=True)
    sd = seed_studydesk(args.studydesk.expanduser())
    docs = seed_luna_docs()
    idx = knowledge.index()
    print(f"StudyDesk: {sd['copied']} copied, {sd['unchanged']} unchanged from {sd['source']}")
    for n in sd["notes"]:
        print(f"  note: {n}")
    print(f"Luna docs: {', '.join(docs['written']) or 'unchanged'} in {docs['dir']}")
    print(f"Index: {idx['indexed']} indexed, {idx['unchanged']} unchanged, {idx['docs']} docs total")
    for n in idx.get("notes", []):
        print(f"  note: {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
