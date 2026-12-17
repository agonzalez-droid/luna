"""Personal knowledge base over PATHS.knowledge: .md, .txt, .pdf.

Pure Python + SQLite. Chunks of ~800 chars, a term index, BM25 scoring. No
embeddings dependency: the corpus is one person's notes, and lexical search
over it is good enough until it is not. Re-index is incremental on mtime.
"""
from __future__ import annotations

import math
import re
import sqlite3
from contextlib import closing
from collections import Counter
from pathlib import Path

from ..core.config import PATHS
from ..core.llm import ask

CHUNK = 800
_TOKEN = re.compile(r"[a-z0-9][a-z0-9'-]+")
_STOP = set("the a an and or of to in on for is are was were be been it this that with as by at from "
            "not but which who what when where how into than then there their they them we you your i".split())


def _db() -> sqlite3.Connection:
    con = sqlite3.connect(PATHS.data / "kb.sqlite")
    con.executescript("""
        CREATE TABLE IF NOT EXISTS docs (id INTEGER PRIMARY KEY, path TEXT UNIQUE, name TEXT, mtime REAL, nchunks INT);
        CREATE TABLE IF NOT EXISTS chunks (id INTEGER PRIMARY KEY, doc_id INT, idx INT, text TEXT, ntok INT);
        CREATE TABLE IF NOT EXISTS terms (term TEXT, chunk_id INT, tf INT);
        CREATE INDEX IF NOT EXISTS terms_term ON terms(term);
        CREATE INDEX IF NOT EXISTS chunks_doc ON chunks(doc_id);
    """)
    return con


def tokens(text: str) -> list[str]:
    return [t for t in _TOKEN.findall(text.lower()) if t not in _STOP]


def _read(path: Path) -> tuple[str, str]:
    """Returns (text, note). PDFs need pypdf; without it the file is skipped with a note."""
    if path.suffix.lower() == ".pdf":
        try:
            from pypdf import PdfReader  # optional
        except ImportError:
            return "", f"skipped {path.name}: pypdf not installed"
        try:
            return "\n".join((p.extract_text() or "") for p in PdfReader(str(path)).pages), ""
        except Exception as e:  # noqa: BLE001
            return "", f"skipped {path.name}: {e}"
    return path.read_text(errors="ignore"), ""


def chunk_text(text: str, size: int = CHUNK) -> list[str]:
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    out, buf = [], ""
    for p in paras:
        if len(buf) + len(p) + 1 > size and buf:
            out.append(buf)
            buf = ""
        while len(p) > size:          # a single long paragraph gets hard-split
            out.append(p[:size])
            p = p[size:]
        buf = (buf + "\n" + p).strip()
    if buf:
        out.append(buf)
    return out


def index() -> dict:
    """Index or re-index every .md/.txt/.pdf under the knowledge folder. Incremental on mtime. Returns counts and notes."""
    root = PATHS.knowledge
    root.mkdir(parents=True, exist_ok=True)
    added = unchanged = 0
    notes: list[str] = []
    seen = set()
    with closing(_db()) as con, con:
        for p in sorted(root.rglob("*")):
            if p.suffix.lower() not in (".md", ".txt", ".pdf") or not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()   # one id on every OS
            seen.add(rel)
            mtime = p.stat().st_mtime
            row = con.execute("SELECT id, mtime FROM docs WHERE path=?", (rel,)).fetchone()
            if row and abs(row[1] - mtime) < 1e-6:
                unchanged += 1
                continue
            text, note = _read(p)
            if note:
                notes.append(note)
                continue
            if row:
                _drop_doc(con, row[0])
            chunks = chunk_text(text)
            cur = con.execute("INSERT INTO docs (path, name, mtime, nchunks) VALUES (?,?,?,?)",
                              (rel, p.stem, mtime, len(chunks)))
            doc_id = cur.lastrowid
            for i, c in enumerate(chunks):
                toks = tokens(c)
                cid = con.execute("INSERT INTO chunks (doc_id, idx, text, ntok) VALUES (?,?,?,?)",
                                  (doc_id, i, c, len(toks))).lastrowid
                con.executemany("INSERT INTO terms VALUES (?,?,?)", [(t, cid, n) for t, n in Counter(toks).items()])
            added += 1
        # drop docs whose file disappeared
        for (doc_id, rel) in con.execute("SELECT id, path FROM docs").fetchall():
            if rel not in seen:
                _drop_doc(con, doc_id)
    return {"indexed": added, "unchanged": unchanged, "notes": notes, "docs": doc_count()}


def _drop_doc(con: sqlite3.Connection, doc_id: int) -> None:
    con.execute("DELETE FROM terms WHERE chunk_id IN (SELECT id FROM chunks WHERE doc_id=?)", (doc_id,))
    con.execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))
    con.execute("DELETE FROM docs WHERE id=?", (doc_id,))


def doc_count() -> int:
    if not (PATHS.data / "kb.sqlite").exists():
        return 0
    with closing(_db()) as con, con:
        return con.execute("SELECT count(*) FROM docs").fetchone()[0]


def search(query: str, k: int = 5) -> list[dict]:
    """BM25 search over the knowledge base. Returns [{doc, chunk, score}] best first."""
    q = tokens(query)
    if not q or not (PATHS.data / "kb.sqlite").exists():
        return []
    k1, b = 1.5, 0.75
    with closing(_db()) as con, con:
        n_chunks, avg = con.execute("SELECT count(*), coalesce(avg(ntok),1) FROM chunks").fetchone()
        if not n_chunks:
            return []
        scores: dict[int, float] = {}
        for term in set(q):
            rows = con.execute("SELECT t.chunk_id, t.tf, c.ntok FROM terms t JOIN chunks c ON c.id=t.chunk_id "
                               "WHERE t.term=?", (term,)).fetchall()
            if not rows:
                continue
            idf = math.log((n_chunks - len(rows) + 0.5) / (len(rows) + 0.5) + 1)
            for cid, tf, ntok in rows:
                denom = tf + k1 * (1 - b + b * ntok / avg)
                scores[cid] = scores.get(cid, 0.0) + idf * tf * (k1 + 1) / denom
        top = sorted(scores.items(), key=lambda x: -x[1])[:k]
        out = []
        for cid, sc in top:
            text, name = con.execute("SELECT c.text, d.path FROM chunks c JOIN docs d ON d.id=c.doc_id WHERE c.id=?",
                                     (cid,)).fetchone()
            out.append({"doc": name, "chunk": text, "score": round(sc, 3)})
    return out


def ask_kb(question: str, k: int = 5) -> dict:
    """Answer a question from your own notes: BM25 search, then the light model with the hits as context. Returns {answer, sources, route}."""
    hits = search(question, k=k)
    if not hits:
        return {"answer": "Nothing in the knowledge base matches. Run index() or add notes.", "sources": [], "route": "none"}
    ctx = "\n\n".join(f"[{h['doc']}]\n{h['chunk']}" for h in hits)
    r = ask(f"Context from my notes:\n{ctx}\n\nQuestion: {question}\nAnswer from the context. "
            "If it is not there, say so. Short sentences.", tier="light")
    return {"answer": r["text"], "sources": sorted({h["doc"] for h in hits}), "route": r["route"]}
