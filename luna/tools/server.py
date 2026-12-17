"""Luna's tool server: one registry of skills, two faces.

  python -m luna.tools.server --mcp    stdio MCP server (Claude Code, OpenClaw, any MCP client); --raw = Luna's own loop
  python -m luna.tools.server --http   FastAPI on PORTS.luna_tools: GET /tools, POST /tools/{name}, GET /health

There is deliberately NO buy, sell, or set-limit tool here. Luna can read,
explain, research, and halt (blueprint 6.2, 9). If this process, the Telegram
bot, or Luna's model is ever compromised, the worst outcome is a halted book
and leaked reports, never a drained account. Do not add one.

## Integration
- Claude Code mounts the MCP face with, in `~/.claude/settings.json` (or `claude mcp add`):
  `{"mcpServers": {"luna": {"command": "python", "args": ["-m", "luna.tools.server", "--mcp"],
  "cwd": "<repo>", "env": {"LUNA_MCP_CLIENT": "claude-code"}}}}`. `LUNA_MCP_CLIENT` is the audit actor
  suffix (`mcp:<client>`); it belongs in the client config, not `.env`.
- `luna_whoami` lives in `MCP_EXTRA`, not SKILLS: chat and voice never need it. The MCP surface is
  `agent.tool_specs()` (so `agent.SCHEDULED_ONLY` is hidden) plus MCP_EXTRA.
- The hooks router (`luna/tools/hooks.py`) is mounted on the HTTP face by the integrator:
  `app.include_router(hooks.router)` inside `build_app()`.
"""
from __future__ import annotations

import inspect
import json
import sys
from typing import Callable

from ..core.audit import log as audit_log
from ..core.config import ENV, PORTS
from ..core.logging import get_logger
from ..skills import brief, canvas, everyday, followups, gate, journal, knowledge, maintenance, overnight, personal, reading
from ..skills import property, registry_skill, research, study, weekly, where_are_we
from ..skills import backup, bills, calendar, code, deals, delegate, email, evals, handoff, model_doc, redteam_chat, training, upkeep
from ..skills._common import http_get, http_post

log = get_logger("luna_tools")


# ---- passthrough tools to the quant service (read + halt only) ----------------

def quant_status() -> dict:
    """Quant status: equity, cash, positions, P&L, drawdown, regime, open orders, halted flag, last data timestamp."""
    data, err = http_get("quant", "/quant/status")
    return data if data is not None else {"error": err}


def quant_explain(record_id: str) -> dict:
    """The glass-box record for one proposal or trade: inputs, signals, weights, the Risk Officer's decision and rule, rationale."""
    data, err = http_get("quant", f"/quant/explain/{record_id}")
    return data if data is not None else {"error": err}


def quant_research(kind: str, ticker: str = "") -> dict:
    """Ask the quant service to run a research job: kind is 'dcf' or 'signal', ticker optional. Returns a summary and record id."""
    body = {"kind": kind}
    if ticker:
        body["ticker"] = ticker
    data, err = http_post("quant", "/quant/research", body, timeout=60)
    return data if data is not None else {"error": err}


def quant_halt(reason: str) -> dict:
    """HALT: tell the Risk Officer to flatten the book and stop trading. Luna's only money-adjacent power. Logged. Resume is human-only."""
    data, err = http_post("quant", "/quant/halt", {"reason": reason},
                          headers={"X-Luna-Token": ENV.luna_halt_token}, timeout=10)
    audit_log("luna", 2, "quant_halt", {"reason": reason}, outcome="sent" if data is not None else err)
    return data if data is not None else {"error": err, "note": "quant unreachable; if it is running, halt from its local interface"}


# ---- registry -----------------------------------------------------------------

SKILLS: dict[str, Callable] = {f.__name__: f for f in [
    brief.daily_brief, where_are_we.where_are_we,
    journal.write_journal, journal.read_journal, journal.nightly_journal,
    registry_skill.log_hypothesis, registry_skill.list_hypotheses,
    knowledge.index, knowledge.search, knowledge.ask_kb,
    study.make_flashcards, study.schedule_review, study.due_cards, study.exam_countdown,
    reading.add_reading, research.research_memo,
    followups.add_followup, followups.due_followups, followups.resolve,
    maintenance.self_maintenance, maintenance.watchdog,
    overnight.queue_task, overnight.run_queue, overnight.pending_tasks,
    weekly.weekly_review,
    gate.request_approval, gate.confirm, gate.pending,
    quant_status, quant_explain, quant_research, quant_halt,
    property.property_status, property.property_search, property.property_explain,
    everyday.web_search, everyday.fetch_page, everyday.wikipedia, everyday.news, everyday.weather,
    everyday.stock_price, everyday.calc, everyday.convert, everyday.days_until,
    personal.remember, personal.recall, personal.forget,
    personal.add_task, personal.list_tasks, personal.done_task, personal.add_deadline,
    personal.remind_me, personal.list_reminders,
    canvas.canvas_courses, canvas.canvas_due, canvas.canvas_grades, canvas.canvas_missing,
    # 2026-10-29 build-out: the Jarvis layer. Read first; writes are Tier 1 to Luna's own files.
    email.email_triage, email.email_draft, email.email_senders, email.email_followups,
    calendar.day_plan, calendar.week_ahead, calendar.add_event, calendar.deadlines_add, calendar.syllabus_deadlines,
    bills.import_statements, bills.recurring, bills.renewals, bills.price_creep, bills.missing_charges, bills.bills_summary,
    upkeep.log_mileage, upkeep.due_upkeep, upkeep.warranties_expiring, upkeep.mark_done, upkeep.upkeep_summary,
    training.log_workout, training.log_meal, training.training_week, training.training_summary,
    deals.deal_screen, deals.deal_explain, deals.deal_list, deals.deal_memo,
    model_doc.model_doc_summary, model_doc.write_model_doc,
    backup.backup_status, backup.run_backup, backup.restore_check,
    redteam_chat.redteam_chat_run,
    code.code_task, code.code_status, code.code_diff, code.code_apply, code.code_discard, code.code_list,
    delegate.delegate, delegate.delegate_status, delegate.delegate_list,
    evals.eval_run, evals.eval_status,
    handoff.operator_manual, handoff.handoff_report,
]}
# knowledge.index would collide with nothing, but 'index' and 'search' are vague names on an MCP surface.
SKILLS["kb_index"] = SKILLS.pop("index")
SKILLS["kb_search"] = SKILLS.pop("search")
SKILLS["gate_request"] = SKILLS.pop("request_approval")
SKILLS["gate_confirm"] = SKILLS.pop("confirm")
SKILLS["gate_pending"] = SKILLS.pop("pending")


def describe() -> list[dict]:
    out = []
    for name, f in SKILLS.items():
        params = {p.name: (None if p.default is inspect.Parameter.empty else p.default)
                  for p in inspect.signature(f).parameters.values()}
        out.append({"name": name, "description": (f.__doc__ or "").strip(), "params": params})
    return out


def call(name: str, args: dict | None = None):
    if name not in SKILLS:
        raise KeyError(name)
    return SKILLS[name](**(args or {}))


# ---- MCP face -----------------------------------------------------------------
# Claude Code (and OpenClaw) mount Luna over stdio. The surface is agent.tool_specs(): the chat-safe
# tools with JSON-schema arguments, minus agent.SCHEDULED_ONLY. quant_halt stays exposed on purpose:
# it is the kill switch, and a client that can see Luna should be able to pull it. Every call is
# audit-logged as actor "mcp:<client>" so the trail says which client asked. Errors come back as
# text with isError=true; nothing an MCP client sends can take the stdio loop down.

MCP_PROTOCOL = "2025-06-18"


def mcp_client() -> str:
    """Who is on the other end of the pipe. Set by the client's MCP config (env LUNA_MCP_CLIENT), not .env."""
    return ENV.get("LUNA_MCP_CLIENT", "claude-code") or "claude-code"


def luna_whoami() -> dict:
    """Prove the connection: Luna's name, version, which MCP client this is, how many tools are exposed, and a one-line service status."""
    from .. import __version__
    from ..skills._common import utc_iso
    try:
        from ..skills.where_are_we import service_states
        states = service_states()
        bad = [s["service"] for s in states if s["state"] in ("error", "stale")]
        status = (f"{len(states)} services reporting, attention: {', '.join(bad)}" if bad
                  else f"{len(states)} services reporting, all ok" if states else "no services have reported yet")
    except Exception as e:  # noqa: BLE001
        status = f"status unavailable ({type(e).__name__})"
    return {"luna": f"Luna {__version__}", "version": __version__, "client": mcp_client(),
            "tools": len(mcp_tool_specs()), "status": status, "time": utc_iso()}


# Tools that exist only on the MCP surface. Not in SKILLS: chat and voice do not need them.
MCP_EXTRA: dict[str, Callable] = {"luna_whoami": luna_whoami}


def _scheduled_only() -> set[str]:
    from .agent import SCHEDULED_ONLY   # lazy: agent imports server
    return set(SCHEDULED_ONLY)


def mcp_tool_specs() -> list[dict]:
    """MCP tool list: docstring as description, JSON-schema args (agent.tool_specs), SCHEDULED_ONLY left out."""
    from .agent import tool_specs
    specs = [{"name": t["name"], "description": t["description"], "inputSchema": t["input_schema"]}
             for t in tool_specs()]
    for name, f in MCP_EXTRA.items():
        specs.append({"name": name, "description": (f.__doc__ or "").strip(),
                      "inputSchema": {"type": "object", "properties": {}}})
    return specs


def mcp_call(name: str, args: dict | None = None, *, allowed: frozenset[str] | None = None,
             client: str | None = None) -> tuple[str, bool]:
    """Run one tool for an MCP client. Returns (text, is_error); audit-logs every attempt; never raises.
    `allowed` narrows the surface (the remote face passes the Tier 0 set); `client` names the actor."""
    from .agent import _coerce
    args = args or {}
    actor = f"mcp:{client or mcp_client()}"
    tier = 2 if name == "quant_halt" else 0
    if allowed is not None and name not in allowed:
        audit_log(actor, 3, name, args, outcome="refused: not exposed on this transport")
        return f"error: {name} is not available here (read-only surface)", True
    if name in MCP_EXTRA:
        try:
            out = MCP_EXTRA[name](**args)
            audit_log(actor, 0, name, args, outcome="ok")
            return json.dumps(out, default=str), False
        except Exception as e:  # noqa: BLE001
            audit_log(actor, 0, name, args, outcome=f"{type(e).__name__}: {e}")
            return f"error: {type(e).__name__}: {e}", True
    if name in _scheduled_only():
        audit_log(actor, tier, name, args, outcome="refused: scheduled-only, not an MCP tool")
        return f"error: {name} runs on Luna's schedule only; it is not exposed over MCP", True
    if name not in SKILLS:
        audit_log(actor, tier, name, args, outcome="refused: unknown tool")
        return f"error: unknown tool {name}", True
    if not isinstance(args, dict):
        audit_log(actor, tier, name, {"args": args}, outcome="refused: arguments must be an object")
        return "error: arguments must be a JSON object", True
    try:
        result = call(name, _coerce(name, args))
        audit_log(actor, tier, name, args, outcome="ok")
        return (result if isinstance(result, str) else json.dumps(result, default=str)), False
    except TypeError as e:
        audit_log(actor, tier, name, args, outcome=f"bad arguments: {e}")
        return f"error: bad arguments for {name}: {e}", True
    except Exception as e:  # noqa: BLE001
        log.exception(f"mcp tool {name} failed")
        audit_log(actor, tier, name, args, outcome=f"{type(e).__name__}: {e}")
        return f"error: {type(e).__name__}: {e}", True


def _rpc_error(mid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def handle_message(msg, *, allowed: frozenset[str] | None = None, client: str | None = None) -> dict | None:
    """One JSON-RPC message in, one response out (None for notifications). Tolerant of the handshake
    Claude Code sends: initialize, notifications/initialized, tools/list, tools/call, ping. Never raises."""
    if not isinstance(msg, dict):
        return _rpc_error(None, -32600, "request must be a JSON object")
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if not isinstance(params, dict):
        params = {}
    try:
        if not isinstance(method, str):
            return None if mid is None else _rpc_error(mid, -32600, "missing method")
        if method.startswith("notifications/"):
            return None
        if method == "initialize":
            from .. import __version__
            result = {"protocolVersion": params.get("protocolVersion") or MCP_PROTOCOL,
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "luna", "version": __version__}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            specs = mcp_tool_specs()
            result = {"tools": [t for t in specs if allowed is None or t["name"] in allowed]}
        elif method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or not name:
                return _rpc_error(mid, -32602, "tools/call needs a tool name")
            text, is_err = mcp_call(name, params.get("arguments") or {}, allowed=allowed, client=client)
            result = {"content": [{"type": "text", "text": text}], "isError": is_err}
        elif method in ("resources/list", "prompts/list"):
            result = {method.split("/")[0]: []}     # a client that probes these gets an honest empty list
        else:
            return _rpc_error(mid, -32601, f"method not found: {method}")
    except Exception as e:  # noqa: BLE001
        log.exception(f"mcp {method} failed")
        return _rpc_error(mid, -32603, f"{type(e).__name__}: {e}")
    if mid is None:
        return None     # a request without an id is a notification; nothing to answer
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def handle_line(line: str) -> str | None:
    """One stdio line in, one JSON line out (or None). A parse error answers with -32700, it never raises."""
    line = line.strip()
    if not line:
        return None
    try:
        msg = json.loads(line)
    except ValueError as e:
        return json.dumps(_rpc_error(None, -32700, f"parse error: {e}"))
    out = handle_message(msg)
    return None if out is None else json.dumps(out, default=str)


def serve_stdio(stdin=None, stdout=None) -> None:
    """The hand-rolled stdio loop: newline-delimited JSON-RPC, one response per request, logs to stderr only."""
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    log.info(f"luna mcp stdio up for client {mcp_client()!r}, {len(mcp_tool_specs())} tools")
    for line in stdin:
        try:
            out = handle_line(line)
        except Exception as e:  # noqa: BLE001, belt and braces: handle_line already catches
            out = json.dumps(_rpc_error(None, -32603, f"{type(e).__name__}: {e}"))
        if out is not None:
            stdout.write(out + "\n")
            stdout.flush()


def build_mcp():
    """The official `mcp` package server with the same hardened surface: every tool goes through mcp_call,
    so the audit trail, the SCHEDULED_ONLY refusal and the errors-as-text rule are identical on both transports."""
    import functools
    try:
        from mcp.server.fastmcp import FastMCP as Server   # mcp 1.x
    except ImportError:
        from mcp.server.mcpserver import MCPServer as Server  # mcp 2.x
    from .. import __version__
    srv = Server("luna", version=__version__)
    exposed = {s["name"] for s in mcp_tool_specs()}

    def _wrap(name: str, f: Callable) -> Callable:
        @functools.wraps(f)     # keeps f's signature so the package derives the same arg schema
        def run(*args, **kwargs):
            bound = inspect.signature(f).bind_partial(*args, **kwargs).arguments
            text, is_err = mcp_call(name, dict(bound))
            if is_err:
                raise RuntimeError(text)   # the package renders a raised error as isError text, not a crash
            return text
        return run

    for name, f in {**SKILLS, **MCP_EXTRA}.items():
        if name in exposed:
            srv.tool(name=name, description=(f.__doc__ or "").strip(), structured_output=False)(_wrap(name, f))
    return srv


# ---- HTTP face ----------------------------------------------------------------

def build_app():
    from fastapi import Body, FastAPI, HTTPException
    from fastapi.encoders import jsonable_encoder

    app = FastAPI(title="Luna tools", version="0.1")
    from . import hooks
    app.include_router(hooks.router)   # /hooks/claude (Claude Code hooks) and /notify/test

    @app.get("/health")
    def health():
        return {"service": "luna_tools", "tools": len(SKILLS), "ok": True}

    @app.get("/tools")
    def tools():
        return describe()

    @app.get("/health/all")
    def health_all():
        """Every service's health file in one call, plus the ops conditions the watchdog tracks.
        For systemd/uptime checks on the mini PC and for the dashboard: `ok` is false when any
        service is in error or stale, or a backup/red-team condition is open."""
        from ..skills.maintenance import _ops_conditions
        from ..skills.where_are_we import service_states
        states = service_states()
        ops = _ops_conditions()
        bad = [s["service"] for s in states if s["state"] in ("error", "stale")]
        return {"ok": not bad and not ops, "services": states, "attention": bad, "conditions": ops}

    @app.post("/tools/{name}")
    def run(name: str, args: dict = Body(default={}, embed=True)):
        if name not in SKILLS:
            raise HTTPException(404, f"no tool {name}")
        try:
            return {"result": jsonable_encoder(call(name, args))}
        except TypeError as e:
            raise HTTPException(400, str(e)) from e
        except Exception as e:  # noqa: BLE001
            log.exception(f"tool {name} failed")
            raise HTTPException(500, f"{type(e).__name__}: {e}") from e

    # The local chat page (GET /) and its endpoints. Same process, same tools, no keys.
    try:
        from .chat_page import mount
        mount(app)
    except Exception as e:  # noqa: BLE001
        log.warning(f"chat page not mounted: {e}")
    return app


def main(argv: list[str]) -> None:
    if "--mcp" in argv:
        # The official package by default; `--raw` (or no package) uses Luna's own JSON-RPC loop.
        # Same tools, same audit trail either way: both transports call mcp_call.
        if "--raw" in argv or ENV.get("LUNA_MCP_TRANSPORT") == "raw":
            serve_stdio()
            return
        try:
            srv = build_mcp()
        except ImportError:
            log.warning("mcp package not installed; using Luna's own stdio loop")
            serve_stdio()
            return
        srv.run("stdio")
    elif "--http" in argv:
        import uvicorn
        uvicorn.run(build_app(), host=ENV.bind_host, port=PORTS.luna_tools, log_level="info")
    else:
        print(__doc__)
        for t in describe():
            print(f"  {t['name']}: {t['description'][:90]}")


if __name__ == "__main__":
    main(sys.argv[1:])
