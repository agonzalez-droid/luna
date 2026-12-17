#!/usr/bin/env python3
"""Condense Andres's coursework into a clean training/knowledge corpus.

Reads docx/pdf/pptx/xlsx/txt/md under the given roots, extracts text, drops
near-duplicates (by content hash and by normalised-text similarity), and writes:
  data/knowledge/corpus/<course-or-topic>/<slug>.md      one clean markdown per source
  data/knowledge/corpus/_index.jsonl                     one line per doc: path, source, sha, words, course
  data/knowledge/corpus/_corpus.jsonl                    chunked {text, source, course} lines, ready for fine-tuning/RAG
Originals are never modified or deleted.
"""
import hashlib, json, re, sys, zipfile
from pathlib import Path
from datetime import datetime

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "knowledge" / "corpus"
SKIP_DIRS = {"node_modules", ".git", "__pycache__", ".venv"}
EXTS = {".docx", ".pdf", ".pptx", ".xlsx", ".txt", ".md", ".csv"}
MIN_WORDS = 40

COURSE_HINTS = [
    (r"(?i)\b(FINC|finance|valuation|dcf|wacc|portfolio|capm|bond|stock)", "finance"),
    (r"(?i)\b(ACCT|accounting|managerial|ledger|journal entr|balance sheet)", "accounting"),
    (r"(?i)\b(ECON|macro|micro|econom)", "economics"),
    (r"(?i)\b(MKTG|marketing)", "marketing"),
    (r"(?i)\b(MGMT|management|strategy|business concept|leadership)", "management"),
    (r"(?i)\b(STAT|statistic|regression|probab)", "statistics"),
    (r"(?i)\b(tarrant|dallas|property|parcel|foreclos|propstream|deed)", "property-intel"),
    (r"(?i)\b(thompson|fellow|currency of caring)", "thompson-fellows"),
    (r"(?i)\b(resume|cover letter|linkedin|internship)", "career"),
]

def course_for(path: Path, text: str) -> str:
    probe = f"{path.as_posix()} {text[:2000]}"
    for pat, name in COURSE_HINTS:
        if re.search(pat, probe):
            return name
    return "misc"

def slug(s: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-").lower()
    return s[:80] or "doc"

def read_docx(p):
    import docx
    d = docx.Document(str(p))
    parts = [para.text for para in d.paragraphs]
    for t in d.tables:
        for row in t.rows:
            parts.append(" | ".join(c.text.strip() for c in row.cells))
    return "\n".join(parts)

def read_pdf(p):
    import subprocess
    try:
        return subprocess.run(["pdftotext", "-layout", str(p), "-"], capture_output=True, text=True, timeout=120).stdout
    except Exception:
        from pypdf import PdfReader
        return "\n".join((pg.extract_text() or "") for pg in PdfReader(str(p)).pages)

def read_pptx(p):
    from pptx import Presentation
    out = []
    for i, s in enumerate(Presentation(str(p)).slides, 1):
        out.append(f"## Slide {i}")
        for sh in s.shapes:
            if sh.has_text_frame:
                out.append(sh.text_frame.text)
    return "\n".join(out)

def read_xlsx(p):
    import openpyxl
    wb = openpyxl.load_workbook(str(p), read_only=True, data_only=True)
    out = []
    for ws in wb.worksheets[:10]:
        out.append(f"## Sheet {ws.title}")
        for n, row in enumerate(ws.iter_rows(values_only=True)):
            if n > 400: break
            cells = ["" if v is None else str(v) for v in row]
            if any(cells): out.append(" | ".join(cells))
    return "\n".join(out)

READERS = {".docx": read_docx, ".pdf": read_pdf, ".pptx": read_pptx, ".xlsx": read_xlsx,
           ".txt": lambda p: p.read_text(errors="ignore"), ".md": lambda p: p.read_text(errors="ignore"),
           ".csv": lambda p: p.read_text(errors="ignore")[:200000]}

def normalise(t: str) -> str:
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()

def shingles(t: str, k=8):
    w = re.findall(r"\w+", t.lower())
    return {hash(" ".join(w[i:i+k])) for i in range(0, max(1, len(w)-k), 3)}

def main(roots):
    OUT.mkdir(parents=True, exist_ok=True)
    seen_sha, seen_shingles, index, chunks = set(), [], [], []
    stats = {"scanned": 0, "kept": 0, "dupes": 0, "tiny": 0, "failed": 0}
    reasons, fail_samples = {}, []
    files = []
    for r in roots:
        for p in Path(r).rglob("*"):
            if p.is_file() and p.suffix.lower() in EXTS and not (SKIP_DIRS & set(p.parts)) and "_files" not in p.parent.name:
                files.append(p)
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for p in files:
        stats["scanned"] += 1
        try:
            text = normalise(READERS[p.suffix.lower()](p))
        except Exception as e:
            stats["failed"] += 1
            reasons[type(e).__name__] = reasons.get(type(e).__name__, 0) + 1
            if len(fail_samples) < 8: fail_samples.append(f"{p.name}: {type(e).__name__}: {str(e)[:120]}")
            continue
        words = len(text.split())
        if words < MIN_WORDS:
            stats["tiny"] += 1; continue
        sha = hashlib.sha1(text.encode()).hexdigest()
        if sha in seen_sha:
            stats["dupes"] += 1; continue
        sh = shingles(text)
        if any(len(sh & s2) / max(1, min(len(sh), len(s2))) > 0.85 for s2 in seen_shingles):
            stats["dupes"] += 1; continue
        seen_sha.add(sha); seen_shingles.append(sh)
        course = course_for(p, text)
        d = OUT / course; d.mkdir(exist_ok=True)
        name = slug(p.stem)
        target = d / f"{name}.md"
        k = 2
        while target.exists() and hashlib.sha1(target.read_text(errors='ignore').encode()).hexdigest() != sha:
            target = d / f"{name}-{k}.md"; k += 1
        header = f"---\nsource: {p}\ncourse: {course}\nmodified: {datetime.fromtimestamp(p.stat().st_mtime).date()}\nwords: {words}\n---\n\n# {p.stem}\n\n"
        target.write_text(header + text, encoding="utf-8")
        index.append({"path": str(target.relative_to(ROOT)), "source": str(p), "sha": sha, "words": words, "course": course})
        # chunks for training/RAG
        paras, buf = [x for x in text.split("\n\n") if x.strip()], ""
        for para in paras:
            if len(buf) + len(para) > 1500 and buf:
                chunks.append({"text": buf.strip(), "source": p.name, "course": course}); buf = ""
            buf += para + "\n\n"
        if buf.strip(): chunks.append({"text": buf.strip(), "source": p.name, "course": course})
        stats["kept"] += 1
    (OUT / "_index.jsonl").write_text("\n".join(json.dumps(x) for x in index), encoding="utf-8")
    (OUT / "_corpus.jsonl").write_text("\n".join(json.dumps(x) for x in chunks), encoding="utf-8")
    by_course = {}
    for x in index: by_course[x["course"]] = by_course.get(x["course"], 0) + 1
    stats.update({"fail_reasons": reasons, "fail_samples": fail_samples, "chunks": len(chunks), "by_course": by_course, "total_words": sum(x["words"] for x in index)})
    (OUT / "_stats.json").write_text(json.dumps(stats, indent=2))
    print(json.dumps(stats, indent=2))
    return 0

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:] or [str(Path.home() / "Downloads")]))
