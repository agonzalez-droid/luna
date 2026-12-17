"""Run one coding task through Claude Code inside a throwaway git worktree.

The source repo is never written. Claude Code (the `claude` CLI, or the Python
SDK with `use_sdk=True`) works in `data/code/work/<task_id>`, a worktree on its
own branch. When it finishes we commit whatever it left, diff against the base
commit, run the worktree's tests if it has any, and write `code_<id>.json` to
records. The diff waits there until the human applies it (apply.py, Tier 2)
or discards it.

Two hard rules enforced here, not by the model:
  - the blocklist: a diff that touches the quant engine, the limits file, the
    audit module, secrets or .git/ is thrown away and logged at tier 3;
  - the cap: no run starts when `llm.under_cap()` says the month is spent, and
    every run's `total_cost_usd` is billed against the same cap.

The subprocess env is scrubbed to PATH, HOME and ANTHROPIC_API_KEY (plus what
Windows needs to start a process). No Luna token, broker key or chat token
reaches the child.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from luna.core import audit_log, get_logger, llm
from luna.core.config import ENV
from luna.core import config as cfg

log = get_logger("code")

MODEL_LABEL = "claude-code"          # how the spend row is named
DIFF_CAP = 200 * 1024                # bytes of unified diff kept in the record
TEST_CAP_S = 600
TEST_TAIL = 30
CLAUDE_BIN_DEFAULT = "/opt/node22/bin/claude"

# Paths Claude Code may not change in any repo it is pointed at. Prefixes end with "/".
BLOCKLIST: tuple[str, ...] = ("luna/services/quant/", "config/limits.yaml", ".env", "scripts/sign_limits.py",
                              "luna/core/limits.py", "luna/core/audit.py", ".git/")

# Env the child gets, and nothing else. Secrets other than the Anthropic key stay out by construction.
ENV_KEEP = ("PATH", "HOME", "ANTHROPIC_API_KEY", "LANG", "LC_ALL", "TERM", "TMPDIR",
            "SYSTEMROOT", "SystemRoot", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "COMSPEC", "PATHEXT")
# Big directories that are never part of a task and must not be copied when a non-git repo is imported.
COPY_IGNORE = ("data", ".git", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache", ".mypy_cache")

STATUSES = ("done", "blocked", "failed", "over_cap", "timeout")


class RunnerError(RuntimeError):
    pass


# ---- paths ---------------------------------------------------------------------

def code_root() -> Path:
    """Read PATHS at call time so tests and sandboxes can repoint it."""
    p = cfg.PATHS.data / "code"
    (p / "work").mkdir(parents=True, exist_ok=True)
    (p / "src").mkdir(parents=True, exist_ok=True)
    return p


def records_dir() -> Path:
    p = cfg.PATHS.records
    p.mkdir(parents=True, exist_ok=True)
    return p


def work_dir(task_id: str) -> Path:
    return code_root() / "work" / task_id


def record_path(task_id: str) -> Path:
    return records_dir() / f"code_{task_id}.json"


def new_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "_" + secrets.token_hex(3)


def valid_id(task_id: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_]{1,64}", task_id or ""))


def read_record(task_id: str) -> dict | None:
    if not valid_id(task_id):
        return None
    p = record_path(task_id)
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def write_record(rec: dict) -> Path:
    p = record_path(rec["id"])
    p.write_text(json.dumps(rec, indent=2, default=str), encoding="utf-8")
    return p


def list_records(n: int = 20) -> list[dict]:
    # Ids are second-resolution; the file's mtime breaks ties between tasks created in the same second.
    files = sorted(records_dir().glob("code_*.json"), key=lambda p: (p.name[:20], p.stat().st_mtime_ns), reverse=True)[:n]
    out = []
    for p in files:
        try:
            out.append(summary(json.loads(p.read_text(encoding="utf-8"))))
        except (OSError, json.JSONDecodeError):
            continue
    return out


def summary(rec: dict) -> dict:
    tests = rec.get("tests") or {}
    return {"id": rec.get("id"), "status": rec.get("status"), "task": (rec.get("task") or "")[:120],
            "repo": rec.get("repo"), "files": rec.get("files") or [], "cost_usd": rec.get("cost_usd"),
            "summary": (rec.get("summary") or "")[:600], "tests": tests.get("verdict", "not run"),
            "applied": rec.get("applied", False), "created": rec.get("created")}


# ---- git -----------------------------------------------------------------------

def scrubbed_env() -> dict[str, str]:
    env = {k: os.environ[k] for k in ENV_KEEP if k in os.environ}
    # On the subscription, the key must not reach the child: Claude Code prefers an env key over
    # its own login, and the key would be billed where the plan would not.
    if ENV.code_auth == "subscription":
        env.pop("ANTHROPIC_API_KEY", None)
    env.setdefault("PATH", os.defpath)
    env.setdefault("HOME", str(Path.home()))
    return env


def _git(args: list[str], cwd: Path, check: bool = True, timeout: int = 120) -> subprocess.CompletedProcess:
    r = subprocess.run(["git", *args], cwd=str(cwd), env=scrubbed_env(), capture_output=True, text=True,
                       timeout=timeout, errors="replace")
    if check and r.returncode != 0:
        raise RunnerError(f"git {' '.join(args[:2])} failed: {(r.stderr or r.stdout).strip()[:400]}")
    return r


def is_git_repo(path: Path) -> bool:
    r = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=str(path), env=scrubbed_env(),
                       capture_output=True, text=True)
    return r.returncode == 0 and r.stdout.strip() == "true"


def _ensure_identity(repo: Path) -> None:
    # A fresh box has no git identity; commits in Luna's own scratch repos must not depend on one.
    for key, val in (("user.name", "luna-code"), ("user.email", "luna@localhost")):
        if _git(["config", key], repo, check=False).returncode != 0:
            _git(["config", key, val], repo)


def _import_plain_dir(src: Path, task_id: str) -> Path:
    """A non-git directory is copied under data/code/src/<id> and `git init`-ed so diffs exist.
    The copy skips data/, caches and environments: they are never part of a coding task."""
    dst = code_root() / "src" / task_id
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns(*COPY_IGNORE), symlinks=True)
    _git(["init", "-q"], dst)
    _ensure_identity(dst)
    _git(["add", "-A"], dst)
    _git(["commit", "-q", "--allow-empty", "-m", f"luna code {task_id}: import of {src}"], dst)
    return dst


def make_worktree(repo: Path, task_id: str) -> tuple[Path, str, Path, str]:
    """(worktree, branch, git_repo_used, base_commit). The worktree is a new branch off HEAD."""
    git_repo = repo if is_git_repo(repo) else _import_plain_dir(repo, task_id)
    _ensure_identity(git_repo)
    if _git(["rev-parse", "--verify", "HEAD"], git_repo, check=False).returncode != 0:
        _git(["commit", "-q", "--allow-empty", "-m", "luna code: empty base"], git_repo)
    base = _git(["rev-parse", "HEAD"], git_repo).stdout.strip()
    branch = f"luna/code-{task_id}"
    wt = work_dir(task_id)
    _git(["worktree", "add", "-q", "-b", branch, str(wt), base], git_repo)
    return wt, branch, git_repo, base


def remove_worktree(task_id: str, git_repo: str | Path | None, branch: str | None) -> bool:
    """Drop the worktree, its branch and any imported copy. Never raises: a half-removed tree is reported, not thrown."""
    wt = work_dir(task_id)
    ok = True
    if git_repo and Path(git_repo).exists():
        if _git(["worktree", "remove", "--force", str(wt)], Path(git_repo), check=False).returncode != 0:
            ok = False
        _git(["worktree", "prune"], Path(git_repo), check=False)
        if branch:
            _git(["branch", "-D", branch], Path(git_repo), check=False)
    if wt.exists():
        shutil.rmtree(wt, ignore_errors=True)
        ok = ok and not wt.exists()
    imported = code_root() / "src" / task_id
    if imported.exists():
        shutil.rmtree(imported, ignore_errors=True)
    return ok


NOISE = ("__pycache__/", ".pytest_cache/", ".mypy_cache/", ".ruff_cache/", "node_modules/", ".venv/", "venv/")
NOISE_SUFFIX = (".pyc", ".pyo")


def _write_excludes(wt: Path) -> None:
    """Per-worktree git excludes for cache noise; the repo's own .gitignore may not list them."""
    try:
        git_dir = _git(["rev-parse", "--git-dir"], wt).stdout.strip()
        info = (wt / git_dir / "info") if not Path(git_dir).is_absolute() else Path(git_dir) / "info"
        info.mkdir(parents=True, exist_ok=True)
        (info / "exclude").write_text("\n".join(n.rstrip("/") + "/" if n.endswith("/") else n for n in NOISE)
                                      + "\n*.pyc\n*.pyo\n", encoding="utf-8")
    except Exception:  # noqa: BLE001 — a missing exclude only means noise shows up and is filtered below
        pass


def is_noise(path: str) -> bool:
    p = path.replace("\\", "/")
    return any(seg in p for seg in NOISE) or p.endswith(NOISE_SUFFIX)


def changed_files(wt: Path, base: str) -> list[str]:
    out = _git(["diff", "--name-only", base, "HEAD"], wt).stdout
    return [ln.strip() for ln in out.splitlines() if ln.strip() and not is_noise(ln.strip())]


def blocked_paths(files: list[str]) -> list[str]:
    hits = []
    for f in files:
        norm = f.replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        name = norm.rsplit("/", 1)[-1]
        for b in BLOCKLIST:
            if b.endswith("/") and (norm.startswith(b) or f"/{b}" in f"/{norm}"):
                hits.append(f)
                break
            if b == ".env" and (name == ".env" or name.startswith(".env.")):
                hits.append(f)
                break
            if norm == b:
                hits.append(f)
                break
    return hits


# ---- Claude Code --------------------------------------------------------------

def claude_bin() -> str:
    return os.environ.get("CLAUDE_BIN") or shutil.which("claude") or CLAUDE_BIN_DEFAULT


def build_prompt(task: str, worktree: Path) -> str:
    rules = "\n".join(f"  - {b}" for b in BLOCKLIST)
    return (
        "You are working for Luna, Andres's personal assistant, on a task she queued.\n"
        f"Work only inside this directory: {worktree}\n"
        "Rules:\n"
        "  - Stay inside that directory. Do not read or write anything outside it.\n"
        "  - Never create, edit, move or delete anything under these paths (relative to the directory):\n"
        f"{rules}\n"
        "    If the task needs one of them, stop and say so in the summary instead.\n"
        "  - Do not run git commit, push, fetch or any network command. Leave your changes as working-tree edits.\n"
        "  - If a tests/ directory exists, run the tests before you finish and fix what you broke.\n"
        "  - Do not add dependencies unless the task asks for them.\n"
        "End your reply with one paragraph: what you changed, which files, whether the tests passed.\n\n"
        f"Task:\n{task.strip()}\n"
    )


def build_cmd(prompt: str, max_turns: int, model: str | None) -> list[str]:
    cmd = [claude_bin(), "-p", prompt, "--output-format", "json", "--max-turns", str(int(max_turns)),
           "--permission-mode", "acceptEdits",
           # Edits are auto-accepted; the only shell it may run is the test suite and git reads. Anything
           # else (pip, curl, rm, pushes) is denied by Claude Code itself, before our blocklist even looks.
           "--allowedTools", "Bash(python -m pytest*),Bash(pytest*),Bash(git diff*),Bash(git status*),Bash(git log*)"]
    if model:
        cmd += ["--model", model]
    return cmd


def _spawn(cmd: list[str], cwd: Path, env: dict[str, str], timeout_s: int) -> subprocess.CompletedProcess:
    """The one place the CLI is started. Tests replace this with a fake that edits `cwd` and returns JSON."""
    return subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, timeout=timeout_s,
                          errors="replace", stdin=subprocess.DEVNULL)


def parse_result(stdout: str) -> dict:
    """Claude Code's --output-format json: one object, or a list whose last element is the result.
    Tolerant on purpose: a schema change must degrade to 'no cost known', not to a crash."""
    text = (stdout or "").strip()
    obj: dict = {}
    if text:
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            # Some versions print log lines first; take the last JSON object on its own line.
            parsed = None
            for ln in reversed(text.splitlines()):
                ln = ln.strip()
                if ln.startswith("{"):
                    try:
                        parsed = json.loads(ln)
                        break
                    except json.JSONDecodeError:
                        continue
        if isinstance(parsed, list):
            results = [x for x in parsed if isinstance(x, dict) and x.get("type") == "result"]
            parsed = results[-1] if results else (parsed[-1] if parsed and isinstance(parsed[-1], dict) else {})
        if isinstance(parsed, dict):
            obj = parsed
    cost = obj.get("total_cost_usd", obj.get("cost_usd"))
    try:
        cost = float(cost) if cost is not None else None
    except (TypeError, ValueError):
        cost = None
    result = obj.get("result")
    if not isinstance(result, str):
        result = json.dumps(result) if result is not None else (text[-2000:] if text else "")
    return {"result": result, "total_cost_usd": cost, "num_turns": obj.get("num_turns"),
            "duration_ms": obj.get("duration_ms"), "session_id": obj.get("session_id"),
            "is_error": bool(obj.get("is_error", False)), "raw_keys": sorted(obj.keys())}


def _run_cli(prompt: str, wt: Path, timeout_s: int, max_turns: int, model: str | None) -> dict:
    cmd = build_cmd(prompt, max_turns, model)
    try:
        r = _spawn(cmd, wt, scrubbed_env(), timeout_s)
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "result": "", "total_cost_usd": None, "stderr": ""}
    except FileNotFoundError as e:
        return {"status": "failed", "result": f"claude CLI not found: {e}", "total_cost_usd": None, "stderr": ""}
    out = parse_result(r.stdout)
    out["stderr"] = (r.stderr or "")[-2000:]
    out["returncode"] = r.returncode
    out["status"] = "failed" if (r.returncode != 0 or out.get("is_error")) else "done"
    return out


def _run_sdk(prompt: str, wt: Path, timeout_s: int, max_turns: int, model: str | None) -> dict:
    """Same contract as _run_cli through claude_agent_sdk.query(). Imported lazily: the SDK is optional."""
    import anyio
    from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

    opts = ClaudeAgentOptions(cwd=str(wt), max_turns=max_turns, permission_mode="acceptEdits", model=model,
                              env=scrubbed_env())

    async def go() -> dict:
        final: dict = {"status": "failed", "result": "", "total_cost_usd": None}
        with anyio.fail_after(timeout_s):
            async for msg in query(prompt=prompt, options=opts):
                if isinstance(msg, ResultMessage):
                    final = {"status": "failed" if msg.is_error else "done", "result": msg.result or "",
                             "total_cost_usd": msg.total_cost_usd, "num_turns": msg.num_turns,
                             "duration_ms": msg.duration_ms, "session_id": msg.session_id}
        return final

    try:
        out = anyio.run(go)
    except TimeoutError:
        return {"status": "timeout", "result": "", "total_cost_usd": None}
    out["stderr"] = ""
    return out


# ---- tests in the worktree ----------------------------------------------------

def run_tests(wt: Path) -> dict:
    """pytest in the worktree if it has tests/. Last TEST_TAIL lines only; ten-minute cap."""
    if not (wt / "tests").is_dir():
        return {"ran": False, "verdict": "no tests/ dir", "tail": ""}
    cmd = [sys.executable, "-m", "pytest", "-q", "-x"]
    try:
        import pytest_timeout  # noqa: F401
        cmd.append("--timeout=120")
    except ImportError:
        pass
    env = scrubbed_env()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        r = subprocess.run(cmd, cwd=str(wt), env=env, capture_output=True, text=True, timeout=TEST_CAP_S, errors="replace")
    except subprocess.TimeoutExpired:
        return {"ran": True, "rc": None, "verdict": f"timeout after {TEST_CAP_S}s", "tail": ""}
    lines = (r.stdout + r.stderr).splitlines()
    tail = "\n".join(lines[-TEST_TAIL:])
    verdict = "pass" if r.returncode == 0 else ("no tests collected" if r.returncode == 5 else f"fail (rc {r.returncode})")
    return {"ran": True, "rc": r.returncode, "verdict": verdict, "tail": tail}


# ---- the run -------------------------------------------------------------------

def _finish(rec: dict, status: str, t0: float) -> dict:
    rec["status"] = status
    rec["finished"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rec["wall_ms"] = int((time.monotonic() - t0) * 1000)
    write_record(rec)
    return rec


def run_task(task: str, repo: str, *, timeout_s: int = 1800, max_turns: int = 40, model: str | None = None,
             allowed_paths: list[str] | None = None, use_sdk: bool = False) -> dict:
    """Run one task; returns the record (also written as code_<id>.json). Never touches `repo` itself.

    `allowed_paths`, when given, is a second fence: a diff that leaves those prefixes is also blocked.
    """
    from luna.core.logging import Health
    health = Health("code")
    task = (task or "").strip()
    if not task:
        raise RunnerError("empty task")
    repo_path = Path(repo or cfg.PATHS.home).expanduser().resolve()
    if not repo_path.is_dir():
        raise RunnerError(f"repo is not a directory: {repo_path}")
    t0 = time.monotonic()
    rec: dict = {"id": new_id(), "kind": "code", "task": task, "repo": str(repo_path),
                 "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                 "model": model, "max_turns": max_turns, "timeout_s": timeout_s, "use_sdk": use_sdk,
                 "allowed_paths": allowed_paths or [], "status": "running", "files": [], "blocked": [],
                 "diff": "", "diff_stat": "", "diff_truncated": False, "cost_usd": None, "tests": {},
                 "summary": "", "result": {}, "applied": False, "worktree": None, "branch": None,
                 "git_repo": None, "base": None}
    rec["auth"] = ENV.code_auth
    ok, mtd, cap = llm.under_cap() if rec["auth"] == "key" else (True, 0.0, 0.0)
    if not ok:
        rec["summary"] = f"not started: API cap reached (${mtd:.2f} of ${cap:.0f} this month)"
        audit_log("code", 1, "code_task", {"id": rec["id"], "task": task[:200]}, outcome="over_cap")
        return _finish(rec, "over_cap", t0)
    try:
        wt, branch, git_repo, base = make_worktree(repo_path, rec["id"])
    except (RunnerError, OSError, subprocess.SubprocessError) as e:
        rec["summary"] = f"worktree failed: {e}"
        audit_log("code", 1, "code_task", {"id": rec["id"], "task": task[:200]}, outcome=f"failed: {e}")
        health.fail(str(e)[:200])
        return _finish(rec, "failed", t0)
    rec.update(worktree=str(wt), branch=branch, git_repo=str(git_repo), base=base)
    write_record(rec)   # a crash mid-run still leaves a trail that points at the worktree

    prompt = build_prompt(task, wt)
    runner = _run_sdk if use_sdk else _run_cli
    try:
        out = runner(prompt, wt, timeout_s, max_turns, model)
    except Exception as e:  # noqa: BLE001  — the SDK path can raise anything; it must not kill the service
        out = {"status": "failed", "result": f"{type(e).__name__}: {e}", "total_cost_usd": None, "stderr": ""}
    rec["result"] = {k: v for k, v in out.items() if k not in ("result",)}
    rec["summary"] = (out.get("result") or "").strip()[-4000:]
    cost = out.get("total_cost_usd")
    rec["cost_usd"] = round(float(cost), 6) if cost is not None else None   # None = the CLI reported nothing
    if cost and rec.get("auth", "key") == "key":   # the plan is not metered; the key is
        llm.record_usd(MODEL_LABEL, float(cost))

    # Commit whatever is in the tree so the branch, not the working dir, holds the result. Byte-code and
    # tool caches are never part of a result: pytest writes __pycache__ under quant/ and that must not read
    # as "Claude Code edited the Risk Officer".
    try:
        _write_excludes(wt)
        _git(["add", "-A"], wt)
        if _git(["diff", "--cached", "--quiet"], wt, check=False).returncode != 0:
            _git(["commit", "-q", "-m", f"luna code {rec['id']}: {task[:60]}"], wt)
        files = changed_files(wt, base)
    except RunnerError as e:
        rec["summary"] += f"\n(git after run failed: {e})"
        files = []
    rec["files"] = files
    bad = blocked_paths(files)
    if allowed_paths:
        allowed = [a.replace("\\", "/").rstrip("/") for a in allowed_paths]
        bad += [f for f in files if f not in bad and not any(f == a or f.startswith(a + "/") for a in allowed)]
    if bad:
        rec["blocked"] = bad
        rec["diff"] = ""
        rec["summary"] = f"BLOCKED: the change touched {', '.join(bad)}. Diff discarded.\n\n" + rec["summary"]
        audit_log("code", 3, "code_blocklist", {"id": rec["id"], "paths": bad, "task": task[:200]},
                  outcome="refused: blocked path in diff; diff discarded")
        health.ok(last_task=rec["id"], status="blocked")
        return _finish(rec, "blocked", t0)
    if files:
        # Diff only the real files: a stale .pyc the source repo happened to track is not part of the change
        # and would make `git apply` refuse the whole patch ("cannot apply binary patch").
        diff = _git(["diff", base, "HEAD", "--", *files], wt).stdout
        rec["diff_truncated"] = len(diff.encode("utf-8", "replace")) > DIFF_CAP
        rec["diff"] = diff.encode("utf-8", "replace")[:DIFF_CAP].decode("utf-8", "replace") if rec["diff_truncated"] else diff
        rec["diff_stat"] = _git(["diff", "--stat", base, "HEAD", "--", *files], wt).stdout.strip()
        rec["tests"] = run_tests(wt)
    status = out.get("status", "failed")
    if status == "done" and not files:
        rec["summary"] = "(no files changed)\n" + rec["summary"]
    audit_log("code", 1, "code_task", {"id": rec["id"], "task": task[:200], "files": files, "cost_usd": rec["cost_usd"]},
              outcome=status)
    # A task that fails or times out is a task outcome, not a service failure; the service itself ran.
    health.ok(last_task=rec["id"], status=status)
    return _finish(rec, status, t0)
