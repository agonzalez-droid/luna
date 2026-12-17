"""Code desk skills: hand a coding task to Claude Code, read the result, apply it with approval.

Thin HTTP wrappers around luna.services.code (port 8108). `code_task` is Tier 1:
Claude Code works in a worktree under data/code/, the source repo is untouched
and the run is billed against the monthly API cap. `code_apply` is Tier 2:
the first call opens a gate request; the human replies "yes <id>" on Telegram;
the second call, with that id, applies the patch to the source working tree
(uncommitted; nothing is ever pushed). Diffs that touch the quant engine, the
limits file, the audit module or secrets are discarded by the service and
reported as `blocked`; they cannot be applied.

## Integration
- Tool functions: `code_task`, `code_status`, `code_diff`, `code_apply`, `code_discard`, `code_list`.
- luna/tools/server.py SKILLS list: `code.code_task, code.code_status, code.code_diff, code.code_apply,
  code.code_discard, code.code_list` (import `code` from `..skills`; the name does not collide with stdlib `code`
  inside the package).
- luna/tools/agent.py TOOL_GROUPS:
  `"code": (("code", "fix the", "implement", "refactor", "write a test", "claude code", "pull request"),
            ("code_task", "code_status", "code_diff", "code_apply", "code_discard", "code_list"))`
- SCHEDULED_ONLY: none.
- luna/tools/voice.py READ_ONLY_TOOLS: `code_status`, `code_diff`, `code_list` only. `code_task` spends money and
  `code_apply` writes a repo; both stay text-only.
- luna/supervisor.py PROCS: `"code": [PY, "-m", "luna.services.code.service", "--serve"]` (port 8108).
- Overnight queue: a task starting with `code:` or `fix:` routes to `code_task` (luna/skills/overnight.py).
- Dashboard line: `health/code.json` -> last_task, status.
- scripts/mcp_config.py registers Luna's tools as an MCP server for Claude Code (`--write` installs it).
"""
from __future__ import annotations

import httpx

from ..core.config import PATHS
from ._common import http_get, http_post, service_url

TASK_TIMEOUT_S = 1800          # the service runs synchronously; the HTTP call waits with it
DIFF_CHARS = 60_000


def _pick(data: dict) -> dict:
    tests = data.get("tests") or {}
    return {"id": data.get("id"), "status": data.get("status"), "summary": data.get("summary"),
            "files": data.get("files") or [], "blocked": data.get("blocked") or [], "cost_usd": data.get("cost_usd"),
            "tests": tests.get("verdict", "not run"), "diff_stat": data.get("diff_stat"), "applied": data.get("applied", False),
            "repo": data.get("repo")}


def code_task(task: str, repo: str = "") -> dict:
    """Hand a coding task to Claude Code in an isolated worktree (default repo: Luna's own). Returns id, status (done|blocked|failed|over_cap|timeout), summary, files changed, test verdict and cost. Nothing is applied: review with code_diff, then code_apply."""
    task = (task or "").strip()
    if len(task) < 3:
        return {"error": "say what to build or fix"}
    body = {"task": task, "repo": repo or str(PATHS.home), "timeout_s": TASK_TIMEOUT_S}
    data, err = http_post("code", "/code/task", body, timeout=TASK_TIMEOUT_S + 30)
    if data is None:
        return {"error": err}
    return _pick(data)


def code_status(task_id: str) -> dict:
    """Status of one code task: state, summary, files changed, test verdict, cost, whether it was applied."""
    data, err = http_get("code", f"/code/{task_id}", timeout=10)
    return _pick(data) if data is not None else {"error": err}


def code_diff(task_id: str) -> str:
    """The unified diff a code task produced (capped), with its stat line first. Empty for blocked tasks: that diff was discarded."""
    data, err = http_get("code", f"/code/{task_id}", timeout=10)
    if data is None:
        return f"error: {err}"
    if data.get("status") == "blocked":
        return f"blocked: touched {', '.join(data.get('blocked') or [])}; diff discarded"
    diff = data.get("diff") or ""
    if not diff:
        return f"{data.get('id')}: no diff (status {data.get('status')})"
    head = (data.get("diff_stat") or "").strip()
    note = "\n[diff truncated]" if data.get("diff_truncated") or len(diff) > DIFF_CHARS else ""
    return f"{head}\n\n{diff[:DIFF_CHARS]}{note}".strip()


def code_apply(task_id: str, approval_id: str = "") -> dict:
    """Apply a finished code task to its source repo (Tier 2). First call without approval_id: opens a gate request and returns the id; the human confirms with 'yes <id>' on Telegram. Second call with that approval_id: applies the patch to the working tree, uncommitted. Never pushes."""
    body = {"approval_id": approval_id or ""}
    # Not _common.http_post: a 403 here carries the gate's reason, and that reason is the answer.
    try:
        r = httpx.post(service_url("code") + f"/code/{task_id}/apply", json=body, timeout=60)
        data = r.json()
    except Exception as e:  # noqa: BLE001
        return {"error": f"service code not reachable ({type(e).__name__})", "note": "nothing was applied"}
    if r.status_code >= 400:
        return {"applied": False, "error": data.get("detail") if isinstance(data, dict) else str(data), "note": "nothing was applied"}
    if not data.get("applied") and data.get("pending_id"):
        return {"applied": False, "pending_id": data["pending_id"], "prompt": data["prompt"],
                "next": f"reply 'yes {data['pending_id']}' then call code_apply('{task_id}', '{data['pending_id']}')"}
    return data


def code_discard(task_id: str) -> dict:
    """Throw a code task's worktree away (Tier 1). The record stays for the audit trail."""
    data, err = http_post("code", f"/code/{task_id}/discard", {}, timeout=30)
    return data if data is not None else {"error": err}


def code_list() -> dict:
    """The last 20 code tasks: id, status, task, files, cost, test verdict, applied."""
    data, err = http_get("code", "/code", timeout=10)
    return data if data is not None else {"error": err, "tasks": []}
