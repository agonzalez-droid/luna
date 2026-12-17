"""Study mode: flashcards from the knowledge base, SM-2 lite spaced repetition.

Cards live in PATHS.data/flashcards.sqlite. Grades are 0-5 like SM-2; anything
under 3 resets the interval. Deterministic fallback when no model is around:
question = first sentence of a chunk, answer = the rest.
"""
from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from datetime import date, timedelta

from ..core.config import PATHS
from ..core.llm import ask_json
from . import knowledge
from ._common import read_yaml_list, to_date, today, utc_iso

EXAM_WORDS = ("exam", "midterm", "final", "quiz", "test")


def _db() -> sqlite3.Connection:
    con = sqlite3.connect(PATHS.data / "flashcards.sqlite")
    con.execute("""CREATE TABLE IF NOT EXISTS cards (
        id INTEGER PRIMARY KEY, q TEXT, a TEXT, source TEXT, created TEXT,
        ef REAL DEFAULT 2.5, interval INT DEFAULT 0, reps INT DEFAULT 0, due TEXT, last_grade INT)""")
    return con


def _fallback_cards(hits: list[dict], n: int) -> list[dict]:
    cards = []
    for h in hits:
        text = " ".join(h["chunk"].split())
        m = re.match(r"(.+?[.!?])\s+(.+)", text)
        q, a = (m.group(1), m.group(2)) if m else (text[:120], text[120:] or text)
        cards.append({"q": f"Explain: {q}", "a": a[:400], "source": h["doc"]})
        if len(cards) >= n:
            break
    return cards


def make_flashcards(doc_name_or_query: str, n: int = 10) -> list[dict]:
    """Make up to n Q/A flashcards from knowledge-base material matching a doc name or query, store them, return them."""
    hits = knowledge.search(doc_name_or_query, k=max(n, 5))
    if not hits:
        return []
    ctx = "\n\n".join(h["chunk"] for h in hits)[:6000]
    r = ask_json(f"Write {n} short flashcards from this material. Each card: a precise question and a "
                 f"one-to-three sentence answer. JSON: {{\"cards\": [{{\"q\": ..., \"a\": ...}}]}}\n\n{ctx}",
                 tier="light")
    cards = [c for c in r.get("cards", []) if isinstance(c, dict) and c.get("q") and c.get("a")][:n]
    for c in cards:
        c["source"] = hits[0]["doc"]
    if not cards:
        cards = _fallback_cards(hits, n)
    today = date.today().isoformat()
    with closing(_db()) as con, con:
        for c in cards:
            c["id"] = con.execute("INSERT INTO cards (q,a,source,created,due) VALUES (?,?,?,?,?)",
                                  (c["q"], c["a"], c["source"], utc_iso(), today)).lastrowid
    return cards


def schedule_review(card_id: int, grade: int) -> dict:
    """Grade a card 0-5 (SM-2 lite) and schedule its next review. Returns the updated card."""
    grade = max(0, min(5, int(grade)))
    with closing(_db()) as con, con:
        row = con.execute("SELECT ef, interval, reps FROM cards WHERE id=?", (card_id,)).fetchone()
        if not row:
            return {"error": f"no card {card_id}"}
        ef, interval, reps = row
        if grade < 3:
            reps, interval = 0, 1
        else:
            reps += 1
            interval = 1 if reps == 1 else 6 if reps == 2 else round(interval * ef)
        ef = max(1.3, ef + 0.1 - (5 - grade) * (0.08 + (5 - grade) * 0.02))
        due = (date.today() + timedelta(days=interval)).isoformat()
        con.execute("UPDATE cards SET ef=?, interval=?, reps=?, due=?, last_grade=? WHERE id=?",
                    (ef, interval, reps, due, grade, card_id))
    return {"id": card_id, "ef": round(ef, 2), "interval": interval, "reps": reps, "due": due}


def due_cards(limit: int = 20) -> list[dict]:
    """Cards due today or earlier, oldest first."""
    if not (PATHS.data / "flashcards.sqlite").exists():
        return []
    with closing(_db()) as con, con:
        rows = con.execute("SELECT id, q, a, source, due FROM cards WHERE due <= ? ORDER BY due, id LIMIT ?",
                           (date.today().isoformat(), limit)).fetchall()
    return [dict(zip(["id", "q", "a", "source", "due"], r)) for r in rows]


def exam_countdown(days: int = 45) -> dict:
    """Exams, midterms, finals and quizzes from deadlines.yaml (and Canvas, when cached) in the next N days, with days left and how many cards are due. Pure read."""
    t = today()
    horizon = t + timedelta(days=int(days))
    found: dict[tuple[str, str], dict] = {}
    for d in read_yaml_list(PATHS.data / "deadlines.yaml"):
        due, title = to_date(d.get("due")), str(d.get("title", "") or "")
        if due and t <= due <= horizon and any(w in title.lower() for w in EXAM_WORDS):
            found[(title, due.isoformat())] = {"title": title, "course": str(d.get("course", "") or ""), "due": due.isoformat(),
                                               "days_left": (due - t).days, "source": "deadlines.yaml"}
    # Canvas assignments are cached by the canvas skill when a token exists; an exam named there counts too.
    cache = PATHS.data / "canvas" / "due_latest.json"
    if cache.exists():
        try:
            import json
            for a in json.loads(cache.read_text(encoding="utf-8")) or []:
                title = str(a.get("title", "") or "")
                due = to_date((a.get("due_iso") or "")[:10])
                if due and t <= due <= horizon and any(w in title.lower() for w in EXAM_WORDS):
                    found.setdefault((title, due.isoformat()), {"title": title, "course": str(a.get("course", "") or ""),
                                                                 "due": due.isoformat(), "days_left": (due - t).days, "source": "canvas"})
        except Exception:  # noqa: BLE001
            pass
    exams = sorted(found.values(), key=lambda e: e["due"])
    due_now = len(due_cards(limit=500))
    for e in exams:
        # A study plan the size of the gap: with cards due and few days, say so plainly.
        e["note"] = ("today" if e["days_left"] == 0 else f"{e['days_left']} day(s)") + (f"; {due_now} cards due" if due_now else "")
    return {"days": int(days), "count": len(exams), "exams": exams, "cards_due": due_now,
            "note": "" if exams else f"no exams, midterms, finals or quizzes in deadlines.yaml within {int(days)} days"}
