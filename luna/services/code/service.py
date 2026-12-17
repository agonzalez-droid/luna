"""Code desk service: Claude Code runs in isolated worktrees, the human applies the diff (port 8108).

    python -m luna.services.code.service --serve
    python -m luna.services.code.service task "add a --json flag to scripts/doctor.py" [--repo PATH]
    python -m luna.services.code.service list

POST /code/task runs synchronously up to `timeout_s` (default 30 min). v1 on
purpose: the caller (skill, overnight queue) waits; a queue with polling comes
when a task that long is actually needed. The skill wrapper uses a long timeout.

Endpoints: POST /code/task {task, repo?, model?, max_turns?, timeout_s?}, GET /code/{id},
GET /code (last 20), POST /code/{id}/apply {approval_id?} (Tier 2: without a confirmed
approval it opens one and returns 202), POST /code/{id}/discard, GET /health.
"""
from __future__ import annotations

import argparse
import json
import sys

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from luna.core import ENV, GateError, PORTS, Health, get_logger

from . import apply as applymod
from . import runner

SERVICE = "code"
log = get_logger(SERVICE)
health = Health(SERVICE)


class TaskRequest(BaseModel):
    task: str = Field(min_length=3, max_length=20_000)
    repo: str = ""
    model: str | None = None
    max_turns: int = Field(default=40, ge=1, le=200)
    timeout_s: int = Field(default=1800, ge=30, le=7200)
    use_sdk: bool = False


class ApplyRequest(BaseModel):
    approval_id: str = ""


app = FastAPI(title="Luna code desk", version="0.1")


@app.get("/health")
def get_health() -> dict:
    return {"service": SERVICE, "ok": True, "records": len(list(runner.records_dir().glob("code_*.json"))),
            "claude_bin": runner.claude_bin(), "blocklist": list(runner.BLOCKLIST)}


@app.post("/code/task")
def post_task(req: TaskRequest) -> dict:
    try:
        rec = runner.run_task(req.task, req.repo, timeout_s=req.timeout_s, max_turns=req.max_turns,
                              model=req.model, use_sdk=req.use_sdk)
    except runner.RunnerError as e:
        raise HTTPException(422, str(e)) from e
    return _public(rec)


@app.get("/code")
def list_tasks() -> dict:
    rows = runner.list_records(20)
    return {"count": len(rows), "tasks": rows}


@app.get("/code/{task_id}")
def get_task(task_id: str) -> dict:
    rec = runner.read_record(task_id)
    if rec is None:
        raise HTTPException(404, f"no code task {task_id}")
    return _public(rec)


@app.post("/code/{task_id}/apply")
def post_apply(task_id: str, req: ApplyRequest | None = None):
    """Tier 2. With a confirmed approval_id: apply. Without: open the gate request (202) and say how to confirm."""
    req = req or ApplyRequest()
    try:
        if req.approval_id:
            return applymod.apply(task_id, req.approval_id)
        pending = applymod.request_apply(task_id)
    except GateError as e:
        raise HTTPException(403, str(e)) from e
    return JSONResponse(status_code=202, content={"applied": False, "pending_id": pending["pending_id"],
                                                  "prompt": pending["prompt"], "task_id": task_id})


@app.post("/code/{task_id}/discard")
def post_discard(task_id: str) -> dict:
    try:
        return applymod.discard(task_id)
    except GateError as e:
        raise HTTPException(404, str(e)) from e


def _public(rec: dict) -> dict:
    """The record minus the stderr noise. The diff stays: code_diff reads it."""
    out = dict(rec)
    res = dict(out.get("result") or {})
    res.pop("stderr", None)
    out["result"] = res
    return out


def _cli(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="luna.services.code.service")
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("task")
    t.add_argument("text")
    t.add_argument("--repo", default="")
    t.add_argument("--model", default=None)
    t.add_argument("--max-turns", type=int, default=40)
    t.add_argument("--timeout", type=int, default=1800)
    sub.add_parser("list")
    ns = ap.parse_args(argv)
    if ns.cmd == "list":
        print(json.dumps(runner.list_records(20), indent=2, default=str))
        return 0
    rec = runner.run_task(ns.text, ns.repo, timeout_s=ns.timeout, max_turns=ns.max_turns, model=ns.model)
    print(json.dumps(runner.summary(rec) | {"diff_stat": rec.get("diff_stat")}, indent=2, default=str))
    return 0


def main(argv: list[str]) -> int:
    if "--serve" in argv:
        import uvicorn
        health.ok(started=True)
        health.start_heartbeat(10)
        uvicorn.run(app, host=ENV.bind_host, port=PORTS.code, log_level="warning")
        return 0
    return _cli(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
