"""Reading list: fetch an article or file, summarize, file it into the knowledge base.

Each item becomes PATHS.knowledge/reading/<date>_<slug>.md with front matter
(source, date, why it mattered) so knowledge.index() picks it up.
"""
from __future__ import annotations

import html
import re
from pathlib import Path

import httpx

from ..core.audit import Gate
from ..core.config import PATHS
from ..core.llm import ask
from . import knowledge
from ._common import slugify, today

MAX_CHARS = 12000


def _strip_html(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|nav|footer|header).*?</\1>", " ", raw)
    title = re.search(r"(?is)<title>(.*?)</title>", raw)
    text = re.sub(r"(?s)<[^>]+>", " ", raw)
    text = html.unescape(re.sub(r"[ \t]+", " ", text))
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    return (title.group(1).strip() if title else "", text)


def _fetch(url_or_path: str) -> tuple[str, str, str]:
    """Returns (title, text, error)."""
    if re.match(r"https?://", url_or_path):
        try:
            r = httpx.get(url_or_path, timeout=15, follow_redirects=True,
                          headers={"User-Agent": "Luna reading list (personal)"})
            r.raise_for_status()
        except Exception as e:  # noqa: BLE001
            return "", "", f"fetch failed: {e}"
        title, text = _strip_html(r.text)
        return title or url_or_path, text, ""
    p = Path(url_or_path).expanduser()
    if not p.exists():
        return "", "", f"no such file: {p}"
    if p.suffix.lower() == ".pdf":
        text, note = knowledge._read(p)
        return p.stem, text, note
    return p.stem, p.read_text(errors="ignore"), ""


def add_reading(url_or_path: str, note: str = "") -> dict:
    """Fetch a URL or local file, summarize it with the light model, and file it into knowledge/reading/ with a one-line 'why it mattered'. Returns {path, summary, why}."""
    title, text, err = _fetch(url_or_path)
    if err:
        return {"error": err}
    body = text[:MAX_CHARS]
    r = ask(f"Summarize this in 5-8 short sentences. Then one line starting 'WHY: ' on why it matters "
            f"for a finance student building a quant system and a personal AI.\n\nTitle: {title}\n\n{body}",
            tier="light")
    out = r["text"]
    m = re.search(r"WHY:\s*(.+)", out) if r["route"] != "stub" else None
    why = m.group(1).strip() if m else (note or "not stated")
    # No model: keep the opening of the text rather than a prompt echo.
    summary = out[:m.start()].strip() if m else (body[:600] if r["route"] == "stub" else out.strip())
    folder = PATHS.knowledge / "reading"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{today().isoformat()}_{slugify(title)}.md"
    path.write_text(
        f"---\nsource: {url_or_path}\ndate: {today().isoformat()}\nwhy: {why}\n"
        f"note: {note}\nroute: {r['route']}\n---\n\n# {title}\n\n{summary}\n\n"
        f"## Excerpt\n\n{body[:2000]}\n")
    Gate().check(1, "add_reading", {"source": url_or_path, "path": str(path)})
    try:
        knowledge.index()
    except Exception:  # noqa: BLE001  — indexing is a convenience, not the point
        pass
    return {"path": str(path), "summary": summary, "why": why, "route": r["route"]}
