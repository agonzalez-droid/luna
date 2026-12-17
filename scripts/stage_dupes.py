#!/usr/bin/env python3
"""Move byte-identical '(1)'-style duplicate downloads into Downloads/_to_delete. Writes a manifest. Never deletes."""
import hashlib, re, shutil, sys, json
from pathlib import Path
dl = Path(sys.argv[1]); stage = dl / "_to_delete"; stage.mkdir(exist_ok=True)
pat = re.compile(r"^(.*?)\s*\((\d+)\)(\.[A-Za-z0-9]+)$")
def sha(p):
    h = hashlib.sha1()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""): h.update(b)
    return h.hexdigest()
moved, kept, total = [], [], 0
for p in dl.rglob("*"):
    if not p.is_file() or "_to_delete" in p.parts or "_files" in p.parent.name: continue
    m = pat.match(p.name)
    if not m: continue
    orig = p.with_name(m.group(1) + m.group(3))
    if not orig.exists() or orig.stat().st_size != p.stat().st_size:
        kept.append(str(p)); continue
    try:
        if sha(orig) != sha(p):
            kept.append(str(p)); continue
    except OSError as e:  # OneDrive cloud-only placeholder: not on disk, costs no space
        kept.append(f"{p} (not local: {e.__class__.__name__})"); continue
    dest = stage / p.relative_to(dl)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(p), str(dest))
    moved.append({"file": str(p.relative_to(dl)), "identical_to": str(orig.relative_to(dl)), "mb": round(dest.stat().st_size/1048576, 2)})
(stage / "MANIFEST.json").write_text(json.dumps({"moved": moved, "not_identical_kept": kept}, indent=2))
print(json.dumps({"moved": len(moved), "mb": round(sum(m["mb"] for m in moved), 1), "kept_not_identical": len(kept)}))
