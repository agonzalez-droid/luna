"""Apply or discard a finished code task.

Applying writes to the source repo, so it is Tier 2 and goes through
`core.audit.Gate`, the same gate every other Tier 2 action uses:

  1. `request_apply(task_id)`  -> Gate.check(2, "code_apply", ...) opens a pending request
                                 and returns its id and the "reply 'yes <id>'" prompt.
  2. The human types `yes <id>` on Telegram; the channel calls Gate.confirm.
  3. `apply(task_id, approval_id)` verifies that exact request is confirmed, unexpired,
     for this task and unused, marks it used, then runs `git apply --3way` in the source.
     Anything else raises GateError and nothing is written.

The patch is applied to the working tree only: no commit, no push. The human
reviews `git diff` in the source repo and commits it himself. Discard (Tier 1)
removes the worktree, its branch and any imported copy.
"""
from __future__ import annotations

import json
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from luna.core import Gate, GateError, audit_log, get_logger
from luna.core import audit

from . import runner

log = get_logger("code")
ACTION = "code_apply"
_gate = Gate()


def _load(task_id: str) -> dict:
    rec = runner.read_record(task_id)
    if rec is None:
        raise GateError(f"no code task {task_id}")
    return rec


def request_apply(task_id: str) -> dict:
    """Open the Tier 2 request. Returns the gate's pending dict ({allowed: False, pending_id, prompt, ...})."""
    rec = _load(task_id)
    if rec.get("status") != "done":
        raise GateError(f"task {task_id} is '{rec.get('status')}', not done; nothing to apply")
    if rec.get("applied"):
        raise GateError(f"task {task_id} was already applied")
    if not rec.get("diff"):
        raise GateError(f"task {task_id} changed nothing; nothing to apply")
    detail = {"task_id": task_id, "repo": rec.get("repo"), "files": rec.get("files"), "cost_usd": rec.get("cost_usd"),
              "tests": (rec.get("tests") or {}).get("verdict")}
    return _gate.check(2, ACTION, detail, actor="luna")


def _approval(approval_id: str, task_id: str) -> dict | None:
    """The pending row for `approval_id` if it is confirmed, unexpired, for ACTION and for this task; else None."""
    if not approval_id or not runner.valid_id(approval_id):
        return None
    con = audit._conn()
    try:
        row = con.execute("SELECT id, expires, action, detail, status FROM pending WHERE id=?", (approval_id,)).fetchone()
    finally:
        con.close()
    if not row:
        return None
    rid, expires, action, detail, status = row
    if status != "confirmed" or action != ACTION:
        return None
    try:
        d = json.loads(detail or "{}")
    except json.JSONDecodeError:
        return None
    if d.get("task_id") != task_id:
        return None
    # A confirmation must be used promptly: an approval older than the gate's own window is stale.
    if datetime.fromisoformat(expires) + _gate.timeout < datetime.now(timezone.utc):
        return None
    return {"id": rid, "detail": d}


def _consume(approval_id: str) -> None:
    con = audit._conn()
    try:
        con.execute("UPDATE pending SET status='used' WHERE id=? AND status='confirmed'", (approval_id,))
        con.commit()
    finally:
        con.close()


def _git_apply(source: Path, diff: str) -> subprocess.CompletedProcess:
    with tempfile.NamedTemporaryFile("w", suffix=".patch", delete=False, encoding="utf-8") as f:
        f.write(diff if diff.endswith("\n") else diff + "\n")
        patch = f.name
    try:
        args = ["apply", "--3way", patch] if runner.is_git_repo(source) else ["apply", patch]
        r = subprocess.run(["git", *args], cwd=str(source), env=runner.scrubbed_env(), capture_output=True,
                           text=True, timeout=120, errors="replace")
        if r.returncode != 0 and args[1] == "--3way":
            # --3way needs a clean index for the touched files; fall back to a plain apply before giving up.
            r = subprocess.run(["git", "apply", patch], cwd=str(source), env=runner.scrubbed_env(),
                               capture_output=True, text=True, timeout=120, errors="replace")
        return r
    finally:
        Path(patch).unlink(missing_ok=True)


def apply(task_id: str, approval_id: str | None = None) -> dict:
    """Tier 2. Raises GateError unless `approval_id` is a confirmed gate request for this task.
    On success the source working tree holds the patch (uncommitted) and the record says `applied`."""
    rec = _load(task_id)
    if rec.get("status") != "done" or not rec.get("diff"):
        raise GateError(f"task {task_id} is '{rec.get('status')}' with {'a' if rec.get('diff') else 'no'} diff; nothing to apply")
    if rec.get("applied"):
        raise GateError(f"task {task_id} was already applied")
    if rec.get("blocked"):
        raise GateError(f"task {task_id} touched blocked paths; it cannot be applied")
    appr = _approval(approval_id or "", task_id)
    if appr is None:
        audit_log("code", 2, ACTION, {"task_id": task_id, "approval_id": approval_id},
                  outcome="refused: no confirmed approval")
        raise GateError(f"apply of {task_id} needs a confirmed approval: ask code_apply first, then reply 'yes <id>'")
    if rec.get("diff_truncated"):
        raise GateError(f"task {task_id}: the stored diff was truncated at {runner.DIFF_CAP} bytes; apply it by hand from {rec.get('worktree')}")
    source = Path(rec["repo"])
    if not source.is_dir():
        raise GateError(f"source repo is gone: {source}")
    _consume(appr["id"])
    r = _git_apply(source, rec["diff"])
    ok = r.returncode == 0
    rec["applied"] = ok
    rec["apply"] = {"approval_id": appr["id"], "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "rc": r.returncode, "stderr": (r.stderr or "")[-1500:]}
    runner.write_record(rec)
    audit_log("luna", 2, ACTION, {"task_id": task_id, "approval_id": appr["id"], "files": rec.get("files")},
              outcome="applied" if ok else f"git apply failed: {(r.stderr or '')[:200]}")
    if not ok:
        raise GateError(f"git apply failed in {source}: {(r.stderr or r.stdout).strip()[:400]}")
    return {"applied": True, "task_id": task_id, "repo": str(source), "files": rec.get("files"),
            "note": "patch is in the working tree, uncommitted; review with git diff and commit yourself"}


def discard(task_id: str) -> dict:
    """Tier 1: remove the worktree, branch and imported copy. The record stays, marked discarded."""
    rec = _load(task_id)
    ok = runner.remove_worktree(task_id, rec.get("git_repo"), rec.get("branch"))
    rec["discarded"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rec["worktree_removed"] = ok
    runner.write_record(rec)
    audit_log("code", 1, "code_discard", {"task_id": task_id}, outcome="ok" if ok else "partial")
    return {"discarded": True, "task_id": task_id, "worktree_removed": ok}
