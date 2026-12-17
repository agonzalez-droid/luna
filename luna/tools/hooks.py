"""Claude Code → Luna: the hook endpoint and the notify test.

Claude Code runs shell hooks on events (PreToolUse, PostToolUse, Stop, SessionStart, ...). The
tiny client `scripts/claude_hooks.py <event>` forwards each event's JSON to `POST /hooks/claude`
here. Luna then:

  - audit-logs every event at tier 0 (actor "claude-code", action "hook:<event>", session id);
  - on Stop, appends "Claude Code session <id> ended: <summary>" to the "code" project journal;
  - on PreToolUse for Write/Edit/MultiEdit/NotebookEdit under a protected path
    (luna/services/quant/, config/limits.yaml, .env) answers {"decision": "block", "reason": ...}
    so Claude Code refuses the edit; the attempt is logged at tier 3;
  - on PostToolUse that touched a protected path, logs tier 3 (too late to block) and says so.

Why these paths: the quant service and the signed limits are the money boundary (CLAUDE.md), and
.env holds the keys. A coding agent inside the repo gets everything else. The block is a second
fence, not the only one: limits.yaml is hash-checked and .env is gitignored regardless.

`GET /notify/test` pushes "Luna test" through every configured channel (Telegram, Discord, ntfy)
and reports which delivered. Nothing here sends anything else; the hook endpoint only writes
Luna's own files.

## Integration
- Mount on the HTTP face in `luna/tools/server.build_app()`: `from . import hooks` then
  `app.include_router(hooks.router)`. No other wiring; the router has no state.
- Install the client side once: `python scripts/claude_hooks.py --install` (merges into
  `~/.claude/settings.json` with a backup; `--print` shows the config).
- `data/journals/code.md` is where Stop entries land; `brief`/`weekly_review` pick it up like any journal.
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath

from fastapi import APIRouter, Body

from ..core.audit import log as audit_log
from ..core.logging import get_logger
from ..skills import journal
from . import notify

log = get_logger("hooks")
router = APIRouter()

ACTOR = "claude-code"
EDIT_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
# Matched against the forward-slash path with a leading "/" so "luna/services/quant/x.py" and
# "C:\repo\luna\services\quant\x.py" both hit, and "myluna/services/quant" does not.
_PROTECTED = (
    (re.compile(r"/luna/services/quant/"), "luna/services/quant/ is the trading boundary; edit it by hand"),
    (re.compile(r"/config/limits\.yaml$"), "config/limits.yaml is signed; only scripts/sign_limits.py run by Andres writes it"),
    (re.compile(r"/\.env(\.(?!example$)[^/]*)?$"), ".env holds keys; Luna's tools never write it"),
)


def protected_reason(path: str | None) -> str | None:
    """Why this path is off-limits to a coding agent, or None. Accepts relative, absolute, or Windows paths."""
    if not path or not isinstance(path, str):
        return None
    norm = "/" + str(PurePosixPath(path.replace("\\", "/"))).lstrip("/")
    for rx, reason in _PROTECTED:
        if rx.search(norm):
            return reason
    return None


def _file_path(payload: dict) -> str | None:
    ti = payload.get("tool_input")
    if isinstance(ti, dict):
        for k in ("file_path", "path", "notebook_path"):
            if isinstance(ti.get(k), str):
                return ti[k]
    return None


def _summary(payload: dict) -> str:
    for k in ("summary", "last_assistant_message", "message", "reason"):
        v = payload.get(k)
        if isinstance(v, str) and v.strip():
            v = " ".join(v.split())
            return v if len(v) <= 300 else v[:297] + "..."
    return "no summary in the hook payload"


def handle_event(payload: dict) -> dict:
    """The hook logic without HTTP, so the CLI and tests can call it directly."""
    event = str(payload.get("hook_event_name") or payload.get("event") or "unknown")
    session = str(payload.get("session_id") or "unknown")
    tool = payload.get("tool_name")
    path = _file_path(payload)
    detail = {"session_id": session, "tool": tool, "file_path": path}
    audit_log(ACTOR, 0, f"hook:{event}", detail)
    out: dict = {"ok": True, "event": event, "session_id": session}

    if event == "Stop":
        line = f"Claude Code session {session} ended: {_summary(payload)}"
        try:
            out["journal"] = journal.write_journal("code", line)
        except Exception as e:  # noqa: BLE001
            log.warning(f"journal write failed: {e}")
            out["journal_error"] = f"{type(e).__name__}: {e}"
        return out

    if event in ("PreToolUse", "PostToolUse") and tool in EDIT_TOOLS:
        reason = protected_reason(path)
        if reason:
            if event == "PreToolUse":
                audit_log(ACTOR, 3, f"hook:{event}:{tool}", detail, outcome="refused: protected path")
                out.update({"decision": "block", "reason": reason,
                            "hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                   "permissionDecision": "deny",
                                                   "permissionDecisionReason": reason}})
            else:
                # The write already happened. Log it loud; the brief and the audit log carry it.
                audit_log(ACTOR, 3, f"hook:{event}:{tool}", detail, outcome="protected path was edited")
                log.warning(f"Claude Code edited a protected path: {path}")
                out.update({"flagged": True, "reason": reason})
    return out


@router.post("/hooks/claude")
def claude_hook(payload: dict = Body(default={})):
    try:
        return handle_event(payload if isinstance(payload, dict) else {})
    except Exception as e:  # noqa: BLE001
        log.exception("hook handling failed")
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


@router.get("/notify/test")
def notify_test():
    """Push "Luna test" through every configured channel and say which delivered."""
    results = notify.send("Luna test", title="Luna test")
    return {"configured": sorted(results), "delivered": sorted(k for k, v in results.items() if v),
            "failed": sorted(k for k, v in results.items() if not v), "ok": bool(results) and all(results.values())}
