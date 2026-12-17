"""Backups of data/ (blueprint §6.1 "Sunday: backup to external drive or cloud bucket"; §15 Self-maintenance).

Local first: a tar.gz of PATHS.data, minus logs/ and *.bak and the backup
directory itself, into LUNA_BACKUP_DIR (default data/backups/) named
luna_data_YYYYmmdd_HHMM.tgz. Retention is 7 daily + 4 weekly: the newest
archive of each of the last 7 calendar days, plus the newest archive of each
of the last 4 ISO weeks; everything else is pruned. Each archive is verified
by listing it before anything older is removed.

Off-box is optional and never assumed: if LUNA_BACKUP_RCLONE_REMOTE is set
(e.g. "gdrive:luna-backups") and `rclone` is on PATH, the new archive is
copied there with `rclone copy` (10 min timeout). Otherwise the result says
"local only" so the brief can nag.

`restore_check` lists and validates an archive. It never extracts: restoring
is a human action (Tier 3 by analogy: it overwrites the records).

## Integration
- Tool functions: `backup_status` (Tier 0: age, size, count, stale flag), `run_backup` (Tier 1, audit-logged),
  `restore_check` (Tier 0: lists and validates an archive, does not restore).
- Scheduler: nightly 03:30 local: `s.add_job(_job("backup", backup.run_backup), CronTrigger(hour=3, minute=30), name="backup")`.
  Blueprint §10 puts the backup on Sunday 07:00; nightly is cheaper than losing a week of records.
- Brief / watchdog line: `backup_status()["note"]` ("no backup in 48h" when stale).
- TOOL_GROUPS: "backup": (("backup", "back up", "archive", "restore"), ("backup_status", "restore_check")).
- CLI: `python scripts/backup.py [--dest DIR] [--status] [--check ARCHIVE]`.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tarfile
import time
from datetime import date, datetime
from pathlib import Path

from ..core.audit import log as audit_log
from ..core.config import PATHS
from ..core.logging import get_logger
from ._common import human_age

log = get_logger("backup")

NAME_RE = re.compile(r"^luna_data_(\d{8})_(\d{4})\.tgz$")
KEEP_DAILY = 7
KEEP_WEEKLY = 4
STALE_S = 48 * 3600
RCLONE_TIMEOUT_S = 600
EXCLUDE_DIRS = ("logs", "redteam_sandbox")   # logs rotate on their own; the sandbox is throwaway


def backup_dir(dest: str = "") -> Path:
    d = Path(dest or os.environ.get("LUNA_BACKUP_DIR") or (PATHS.data / "backups"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def _archives(d: Path) -> list[Path]:
    """Backup archives in `d`, newest first by name (the name is the timestamp)."""
    return sorted((p for p in d.glob("luna_data_*.tgz") if NAME_RE.match(p.name)), key=lambda p: p.name, reverse=True)


def _stamp(p: Path) -> date:
    m = NAME_RE.match(p.name)
    return datetime.strptime(m.group(1), "%Y%m%d").date()


def _excluder(root: Path, dest: Path):
    """tarfile filter: drop logs/, *.bak, and the backup directory itself (it may live under data/)."""
    dest_rel = None
    try:
        dest_rel = dest.resolve().relative_to(root.resolve())
    except ValueError:
        pass

    def keep(ti: tarfile.TarInfo):
        rel = Path(ti.name)
        parts = rel.parts[1:]   # parts[0] is the arcname "data"
        if parts and parts[0] in EXCLUDE_DIRS:
            return None
        if rel.name.endswith(".bak"):
            return None
        if dest_rel is not None and parts[:len(dest_rel.parts)] == dest_rel.parts:
            return None
        return ti
    return keep


def plan_prune(archives: list[Path], today: date | None = None) -> tuple[list[Path], list[Path]]:
    """(keep, prune). Newest per day for the 7 most recent days with an archive, plus newest per
    ISO week for the 4 most recent weeks with one. Pure, so it is testable without a filesystem."""
    by_day: dict[date, Path] = {}
    by_week: dict[tuple[int, int], Path] = {}
    for p in sorted(archives, key=lambda p: p.name, reverse=True):   # newest first: first seen wins
        d = _stamp(p)
        by_day.setdefault(d, p)
        by_week.setdefault(d.isocalendar()[:2], p)
    daily = [by_day[d] for d in sorted(by_day, reverse=True)[:KEEP_DAILY]]
    weekly = [by_week[w] for w in sorted(by_week, reverse=True)[:KEEP_WEEKLY]]
    keep = {p for p in daily + weekly}
    return sorted(keep, key=lambda p: p.name, reverse=True), [p for p in archives if p not in keep]


def verify_archive(path: Path) -> dict:
    """Open and walk the whole archive. {ok, members, bytes, error}."""
    try:
        with tarfile.open(path, "r:gz") as t:
            n, total = 0, 0
            for m in t:
                n += 1
                total += m.size
                if m.isfile():
                    f = t.extractfile(m)
                    if f is not None:
                        while f.read(1 << 20):   # read through: a truncated gzip raises here, not at restore time
                            pass
        return {"ok": True, "members": n, "bytes": total, "error": ""}
    except (tarfile.TarError, OSError, EOFError) as e:
        return {"ok": False, "members": 0, "bytes": 0, "error": f"{type(e).__name__}: {e}"}


def run_backup(dest: str = "") -> dict:
    """Back up data/ (minus logs and *.bak) to a dated tar.gz in LUNA_BACKUP_DIR (default data/backups), verify it, prune to 7 daily + 4 weekly, rclone off-box if configured. Tier 1, logged."""
    d = backup_dir(dest)
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    path = d / f"luna_data_{stamp}.tgz"
    if path.exists():   # two runs in one minute: the second replaces the first, atomically below
        path.unlink()
    tmp = d / f"luna_data_{stamp}.tgz.part"
    t0 = time.time()
    with tarfile.open(tmp, "w:gz") as t:
        t.add(PATHS.data, arcname="data", filter=_excluder(PATHS.data, d))
    tmp.replace(path)
    check = verify_archive(path)
    out = {"archive": str(path), "bytes": path.stat().st_size, "members": check["members"], "verified": check["ok"],
           "seconds": round(time.time() - t0, 1), "pruned": [], "kept": 0, "offbox": "local only"}
    if not check["ok"]:
        out["error"] = check["error"]
        audit_log("luna", 1, "run_backup", {"archive": path.name}, outcome=f"verify failed: {check['error']}")
        return out
    keep, prune = plan_prune(_archives(d))
    for p in prune:
        try:
            p.unlink()
            out["pruned"].append(p.name)
        except OSError as e:
            log.warning(f"could not prune {p.name}: {e}")
    out["kept"] = len(keep)
    out["offbox"] = _offbox_copy(path)
    audit_log("luna", 1, "run_backup", {"archive": path.name, "bytes": out["bytes"], "pruned": len(out["pruned"]),
                                        "offbox": out["offbox"]})
    return out


def _offbox_copy(path: Path) -> str:
    remote = os.environ.get("LUNA_BACKUP_RCLONE_REMOTE", "").strip()
    if not remote:
        return "local only"
    rclone = shutil.which("rclone")
    if not rclone:
        return f"local only (LUNA_BACKUP_RCLONE_REMOTE={remote} set but rclone not on PATH)"
    try:
        r = subprocess.run([rclone, "copy", str(path), remote], capture_output=True, text=True, timeout=RCLONE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return f"rclone copy to {remote} timed out after {RCLONE_TIMEOUT_S}s"
    if r.returncode != 0:
        return f"rclone copy to {remote} failed: {(r.stderr or r.stdout).strip()[:200]}"
    return f"copied to {remote}"


def backup_status(dest: str = "") -> dict:
    """Last backup age, size and count in the backup directory; flags 'no backup in 48h'."""
    d = backup_dir(dest)
    arcs = _archives(d)
    if not arcs:
        return {"dir": str(d), "count": 0, "last": None, "age": "never", "bytes": 0, "stale": True,
                "note": "no backup yet; run_backup has never completed here"}
    last = arcs[0]
    age_s = time.time() - last.stat().st_mtime
    stale = age_s > STALE_S
    return {"dir": str(d), "count": len(arcs), "last": last.name, "age": human_age(age_s), "age_seconds": int(age_s),
            "bytes": last.stat().st_size, "stale": stale,
            "note": f"no backup in 48h (last {human_age(age_s)} ago)" if stale else f"last backup {human_age(age_s)} ago, {len(arcs)} on disk"}


def restore_check(archive: str, dest: str = "") -> dict:
    """List and validate a backup archive (members, total bytes, top-level dirs). Does NOT restore anything."""
    # Only archives inside the backup directory: this tool is reachable from chat, and "list any tar
    # on the disk" is not a feature. A bare file name or a path inside that directory both work.
    base = backup_dir(dest).resolve()
    p = (Path(archive) if Path(archive).is_absolute() else base / archive).resolve()
    if base not in p.parents:
        return {"ok": False, "archive": archive, "error": "archive must be inside the backup directory"}
    if not p.exists():
        return {"ok": False, "archive": str(p), "error": "no such archive"}
    check = verify_archive(p)
    tops: dict[str, int] = {}
    members: list[str] = []
    if check["ok"]:
        with tarfile.open(p, "r:gz") as t:
            for m in t:
                members.append(m.name)
                parts = Path(m.name).parts
                if len(parts) >= 2:
                    tops[parts[1]] = tops.get(parts[1], 0) + 1
    return {"ok": check["ok"], "archive": str(p), "members": check["members"], "bytes": check["bytes"],
            "top_level": tops, "sample": members[:20], "error": check["error"],
            "note": "listing only; restore by hand: tar -xzf <archive> -C <LUNA_HOME> after stopping Luna"}
