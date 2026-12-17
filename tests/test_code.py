"""Code desk: runner with a fake `claude`, blocklist, cap, env scrubbing, records, billing, gate, apply, discard,
service, skill wrappers, overnight route, mcp_config merge.

All offline. conftest points LUNA_HOME at a temp dir; `_spawn` is the only place the CLI starts and every
test replaces it. Git itself is real (worktrees, diffs, apply).
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _key_auth(monkeypatch):
    """Tests model the metered path (cap checked, cost billed) unless they say otherwise."""
    monkeypatch.setenv("LUNA_CODE_AUTH", "key")


import httpx
import pytest

from luna.core import audit, llm
from luna.core.audit import GateError
from luna.core.config import PATHS
from luna.services.code import apply as applymod
from luna.services.code import runner


# ---- helpers -------------------------------------------------------------------

def fake_claude(edits: dict[str, str], cost: float = 0.0123, rc: int = 0, stdout: str | None = None, seen: dict | None = None):
    """A stand-in for the CLI: writes `edits` into the worktree and prints Claude Code's JSON result."""
    def spawn(cmd, cwd, env, timeout_s):
        if seen is not None:
            seen.update(cmd=cmd, cwd=Path(cwd), env=dict(env), timeout_s=timeout_s)
        for rel, text in edits.items():
            f = Path(cwd) / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text, encoding="utf-8")
        out = stdout if stdout is not None else json.dumps(
            {"type": "result", "subtype": "success", "is_error": False, "result": "Added the helper and a test.",
             "total_cost_usd": cost, "num_turns": 3, "duration_ms": 1234, "session_id": "sess-1"})
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="")
    return spawn


@pytest.fixture
def plain_repo(tmp_path) -> Path:
    """A non-git source directory, the shape of Luna's own home when it is not a checkout."""
    d = tmp_path / "src"
    (d / "pkg").mkdir(parents=True)
    (d / "pkg" / "__init__.py").write_text("")
    (d / "pkg" / "mod.py").write_text("def add(a, b):\n    return a + b\n")
    (d / "README.md").write_text("fixture\n")
    (d / "luna" / "services" / "quant").mkdir(parents=True)
    (d / "luna" / "services" / "quant" / "risk.py").write_text("LIMIT = 0.1\n")
    (d / "data").mkdir()
    (d / "data" / "big.bin").write_bytes(b"\0" * 10)
    return d


@pytest.fixture
def git_repo(plain_repo) -> Path:
    env = runner.scrubbed_env()
    subprocess.run(["git", "init", "-q"], cwd=plain_repo, env=env, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=plain_repo, env=env, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=plain_repo, env=env, check=True)
    subprocess.run(["git", "add", "-A"], cwd=plain_repo, env=env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=plain_repo, env=env, check=True)
    return plain_repo


@pytest.fixture
def under_cap(monkeypatch):
    monkeypatch.setattr(runner.llm, "under_cap", lambda: (True, 0.0, 10.0))


@pytest.fixture
def allowlisted(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "42")


def _confirm(pending_id: str) -> bool:
    from luna.skills import gate
    return gate.confirm(pending_id, "42")


# ---- runner ----------------------------------------------------------------------

def test_run_task_in_git_repo_writes_record_and_bills(git_repo, under_cap, monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(runner, "_spawn", fake_claude({"pkg/mod.py": "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n",
                                                        "pkg/new.py": "X = 1\n"}, seen=seen))
    before = llm.month_to_date_usd()
    rec = runner.run_task("add sub() and a new module", str(git_repo), timeout_s=60, max_turns=7, model="claude-sonnet-5-5")
    assert rec["status"] == "done"
    assert rec["files"] == ["pkg/mod.py", "pkg/new.py"]
    assert "def sub" in rec["diff"] and "pkg/new.py" in rec["diff_stat"]
    assert rec["cost_usd"] == pytest.approx(0.0123)
    assert rec["result"]["session_id"] == "sess-1" and rec["result"]["num_turns"] == 3
    assert rec["summary"].startswith("Added the helper")
    assert rec["tests"]["verdict"] == "no tests/ dir"
    # record on disk
    on_disk = json.loads((PATHS.records / f"code_{rec['id']}.json").read_text())
    assert on_disk["status"] == "done" and on_disk["diff"] == rec["diff"] and on_disk["applied"] is False
    # billed against the cap, under the claude-code label
    assert llm.month_to_date_usd() == pytest.approx(before + 0.0123)
    # the CLI was called the documented way, inside the worktree, not the source
    cmd = seen["cmd"]
    assert cmd[1:2] == ["-p"] and "--output-format" in cmd and cmd[cmd.index("--output-format") + 1] == "json"
    assert cmd[cmd.index("--max-turns") + 1] == "7" and cmd[cmd.index("--model") + 1] == "claude-sonnet-5-5"
    assert cmd[cmd.index("--permission-mode") + 1] == "acceptEdits"
    assert seen["cwd"] == runner.work_dir(rec["id"]) and seen["cwd"].exists() and seen["timeout_s"] == 60
    # the prompt carries the rules and the blocklist
    prompt = cmd[2]
    assert "luna/services/quant/" in prompt and "config/limits.yaml" in prompt and "add sub()" in prompt
    # source untouched; the worktree stays until apply/discard
    assert not (git_repo / "pkg" / "new.py").exists()
    assert (runner.work_dir(rec["id"]) / "pkg" / "new.py").exists()
    # audit: tier 1
    rows = [r for r in audit.recent(10) if r["action"] == "code_task"]
    assert rows and rows[0]["tier"] == 1 and rows[0]["outcome"] == "done"


def test_run_task_in_plain_dir_imports_without_data(plain_repo, under_cap, monkeypatch):
    monkeypatch.setattr(runner, "_spawn", fake_claude({"README.md": "changed\n"}))
    rec = runner.run_task("edit the readme", str(plain_repo), timeout_s=60)
    assert rec["status"] == "done" and rec["files"] == ["README.md"]
    assert Path(rec["git_repo"]) != plain_repo and Path(rec["git_repo"]).is_dir()
    assert not (Path(rec["git_repo"]) / "data").exists()          # data/ never copied
    assert (plain_repo / "README.md").read_text() == "fixture\n"  # source untouched


def test_env_is_scrubbed(git_repo, under_cap, monkeypatch):
    for k in ("DISCORD_BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "ALPACA_API_KEY", "ALPACA_API_SECRET", "LUNA_HALT_TOKEN",
              "RISK_OFFICER_TOKEN", "IMAP_PASSWORD", "CANVAS_TOKEN"):
        monkeypatch.setenv(k, "secret-" + k)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    seen: dict = {}
    monkeypatch.setattr(runner, "_spawn", fake_claude({}, seen=seen))
    runner.run_task("noop", str(git_repo), timeout_s=60)
    env = seen["env"]
    assert env["ANTHROPIC_API_KEY"] == "sk-ant-test" and "PATH" in env and "HOME" in env
    assert not [k for k in env if k.startswith("LUNA_")]
    for k in ("DISCORD_BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "ALPACA_API_KEY", "ALPACA_API_SECRET", "LUNA_HALT_TOKEN",
              "RISK_OFFICER_TOKEN", "IMAP_PASSWORD", "CANVAS_TOKEN", "LUNA_HOME", "TELEGRAM_ALLOWED_USER_ID"):
        assert k not in env
    assert not any("secret-" in v for v in env.values())


def test_blocklist_marks_blocked_discards_diff_and_logs_tier3(git_repo, under_cap, monkeypatch):
    monkeypatch.setattr(runner, "_spawn", fake_claude({"luna/services/quant/risk.py": "LIMIT = 0.5\n", "README.md": "x\n"}))
    rec = runner.run_task("raise the limit", str(git_repo), timeout_s=60)
    assert rec["status"] == "blocked" and rec["blocked"] == ["luna/services/quant/risk.py"]
    assert rec["diff"] == "" and rec["diff_stat"] == "" and rec["summary"].startswith("BLOCKED")
    assert (git_repo / "luna" / "services" / "quant" / "risk.py").read_text() == "LIMIT = 0.1\n"
    row = next(r for r in audit.recent(10) if r["action"] == "code_blocklist")
    assert row["tier"] == 3 and "refused" in row["outcome"]
    with pytest.raises(GateError):
        applymod.request_apply(rec["id"])


@pytest.mark.parametrize("path", ["config/limits.yaml", ".env", ".env.local", "deploy/.env.prod", "scripts/sign_limits.py",
                                  "luna/core/limits.py", "luna/core/audit.py", "luna/services/quant/sub/x.py", "sub/.git/config"])
def test_blocklist_patterns(path):
    assert runner.blocked_paths([path]) == [path]


def test_blocklist_allows_normal_paths():
    assert runner.blocked_paths(["luna/skills/code.py", "tests/test_x.py", "config/limits.yaml.example", "environment.md",
                                 "luna/services/deals/model.py", "luna/core/llm.py"]) == []


def test_allowed_paths_fence(git_repo, under_cap, monkeypatch):
    monkeypatch.setattr(runner, "_spawn", fake_claude({"README.md": "x\n", "pkg/mod.py": "y\n"}))
    rec = runner.run_task("edit", str(git_repo), timeout_s=60, allowed_paths=["pkg"])
    assert rec["status"] == "blocked" and rec["blocked"] == ["README.md"]


def test_over_cap_refuses_before_spawn(git_repo, monkeypatch):
    monkeypatch.setattr(runner.llm, "under_cap", lambda: (False, 11.5, 10.0))
    calls = []
    monkeypatch.setattr(runner, "_spawn", lambda *a, **k: calls.append(a) or pytest.fail("spawned"))
    rec = runner.run_task("anything", str(git_repo), timeout_s=60)
    assert rec["status"] == "over_cap" and not calls and "cap" in rec["summary"]
    assert not runner.work_dir(rec["id"]).exists()
    assert (PATHS.records / f"code_{rec['id']}.json").exists()


def test_timeout_and_failure_statuses(git_repo, under_cap, monkeypatch):
    def slow(cmd, cwd, env, timeout_s):
        raise subprocess.TimeoutExpired(cmd, timeout_s)
    monkeypatch.setattr(runner, "_spawn", slow)
    rec = runner.run_task("hang", str(git_repo), timeout_s=60)
    assert rec["status"] == "timeout" and rec["cost_usd"] is None and rec["files"] == []
    monkeypatch.setattr(runner, "_spawn", fake_claude({}, rc=1, stdout='{"is_error": true, "result": "boom", "total_cost_usd": 0.002}'))
    rec = runner.run_task("break", str(git_repo), timeout_s=60)
    assert rec["status"] == "failed" and rec["cost_usd"] == pytest.approx(0.002) and rec["summary"] == "boom"
    monkeypatch.setattr(runner, "_spawn", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("claude")))
    rec = runner.run_task("no cli", str(git_repo), timeout_s=60)
    assert rec["status"] == "failed" and "not found" in rec["summary"]


def test_parse_result_is_tolerant():
    assert runner.parse_result("")["result"] == "" and runner.parse_result("")["total_cost_usd"] is None
    r = runner.parse_result('log line\n{"result": "ok", "total_cost_usd": "0.5", "num_turns": 2}')
    assert r["result"] == "ok" and r["total_cost_usd"] == 0.5
    r = runner.parse_result(json.dumps([{"type": "system"}, {"type": "result", "result": "last", "cost_usd": 1}]))
    assert r["result"] == "last" and r["total_cost_usd"] == 1.0
    r = runner.parse_result('{"result": {"a": 1}, "total_cost_usd": "n/a"}')
    assert r["result"] == '{"a": 1}' and r["total_cost_usd"] is None
    assert runner.parse_result("not json at all")["result"] == "not json at all"


def test_worktree_tests_run_and_tail_captured(git_repo, under_cap, monkeypatch):
    monkeypatch.setattr(runner, "_spawn", fake_claude({"tests/test_add.py": "from pkg.mod import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
                                                        "conftest.py": "import sys, os\nsys.path.insert(0, os.path.dirname(__file__))\n"}))
    rec = runner.run_task("add a test", str(git_repo), timeout_s=120)
    assert rec["status"] == "done" and rec["tests"]["ran"] and rec["tests"]["verdict"] == "pass", rec["tests"]
    assert "1 passed" in rec["tests"]["tail"]


def test_sdk_path_is_used_when_asked(git_repo, under_cap, monkeypatch):
    called = {}

    def fake_sdk(prompt, wt, timeout_s, max_turns, model):
        called.update(prompt=prompt, wt=wt, max_turns=max_turns)
        (wt / "README.md").write_text("via sdk\n")
        return {"status": "done", "result": "sdk done", "total_cost_usd": 0.03, "num_turns": 1, "session_id": "s"}
    monkeypatch.setattr(runner, "_run_sdk", fake_sdk)
    monkeypatch.setattr(runner, "_spawn", lambda *a, **k: pytest.fail("CLI must not run with use_sdk=True"))
    rec = runner.run_task("use the sdk", str(git_repo), timeout_s=60, use_sdk=True)
    assert rec["status"] == "done" and rec["files"] == ["README.md"] and rec["cost_usd"] == 0.03
    assert called["wt"] == runner.work_dir(rec["id"]) and "use the sdk" in called["prompt"]


def test_empty_task_and_bad_repo():
    with pytest.raises(runner.RunnerError):
        runner.run_task("  ", "/")
    with pytest.raises(runner.RunnerError):
        runner.run_task("x", "/definitely/not/here")


# ---- apply / discard ------------------------------------------------------------

def _done_task(git_repo, monkeypatch) -> dict:
    monkeypatch.setattr(runner, "_spawn", fake_claude({"pkg/mod.py": "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n",
                                                        "pkg/new.py": "X = 1\n"}))
    return runner.run_task("add sub()", str(git_repo), timeout_s=60)


def test_apply_refused_without_gate(git_repo, under_cap, monkeypatch, allowlisted):
    rec = _done_task(git_repo, monkeypatch)
    for appr in (None, "", "abcdef"):
        with pytest.raises(GateError, match="approval"):
            applymod.apply(rec["id"], appr)
    assert not (git_repo / "pkg" / "new.py").exists()
    # a pending-but-unconfirmed request is still a no
    req = applymod.request_apply(rec["id"])
    assert req["allowed"] is False and req["pending_id"] and "yes " in req["prompt"]
    with pytest.raises(GateError):
        applymod.apply(rec["id"], req["pending_id"])
    assert not (git_repo / "pkg" / "new.py").exists()
    # confirmed by someone who is not the allowlisted user: still a no
    from luna.skills import gate
    assert gate.confirm(req["pending_id"], "99") is False
    with pytest.raises(GateError):
        applymod.apply(rec["id"], req["pending_id"])


def test_apply_after_confirmed_approval(git_repo, under_cap, monkeypatch, allowlisted):
    rec = _done_task(git_repo, monkeypatch)
    req = applymod.request_apply(rec["id"])
    assert _confirm(req["pending_id"])
    out = applymod.apply(rec["id"], req["pending_id"])
    assert out["applied"] and out["files"] == ["pkg/mod.py", "pkg/new.py"]
    assert (git_repo / "pkg" / "new.py").read_text() == "X = 1\n"
    assert "def sub" in (git_repo / "pkg" / "mod.py").read_text()
    # uncommitted in the source: the human commits
    st = subprocess.run(["git", "status", "--porcelain"], cwd=git_repo, capture_output=True, text=True, env=runner.scrubbed_env()).stdout
    assert "pkg/new.py" in st and "pkg/mod.py" in st
    assert runner.read_record(rec["id"])["applied"] is True
    row = next(r for r in audit.recent(10) if r["action"] == "code_apply" and r["outcome"] == "applied")
    assert row["tier"] == 2
    # the approval is single-use and the task cannot be applied twice
    with pytest.raises(GateError):
        applymod.apply(rec["id"], req["pending_id"])


def test_apply_approval_for_another_task_is_refused(git_repo, under_cap, monkeypatch, allowlisted):
    a = _done_task(git_repo, monkeypatch)
    b = _done_task(git_repo, monkeypatch)
    req = applymod.request_apply(a["id"])
    assert _confirm(req["pending_id"])
    with pytest.raises(GateError):
        applymod.apply(b["id"], req["pending_id"])
    assert not (git_repo / "pkg" / "new.py").exists()


def test_apply_into_plain_dir(plain_repo, under_cap, monkeypatch, allowlisted):
    monkeypatch.setattr(runner, "_spawn", fake_claude({"README.md": "fixture\nmore\n"}))
    rec = runner.run_task("extend readme", str(plain_repo), timeout_s=60)
    req = applymod.request_apply(rec["id"])
    assert _confirm(req["pending_id"])
    assert applymod.apply(rec["id"], req["pending_id"])["applied"]
    assert (plain_repo / "README.md").read_text() == "fixture\nmore\n"


def test_discard_removes_worktree_and_branch(git_repo, under_cap, monkeypatch):
    rec = _done_task(git_repo, monkeypatch)
    wt = runner.work_dir(rec["id"])
    assert wt.exists()
    out = applymod.discard(rec["id"])
    assert out["discarded"] and out["worktree_removed"] and not wt.exists()
    branches = subprocess.run(["git", "branch", "--list", rec["branch"]], cwd=git_repo, capture_output=True, text=True,
                              env=runner.scrubbed_env()).stdout
    assert branches.strip() == ""
    assert runner.read_record(rec["id"])["discarded"]
    with pytest.raises(GateError):
        applymod.discard("nope")


# ---- service -----------------------------------------------------------------------

def _client():
    from fastapi.testclient import TestClient
    from luna.services.code import service
    return TestClient(service.app)


def test_service_endpoints(git_repo, under_cap, monkeypatch, allowlisted):
    monkeypatch.setattr(runner, "_spawn", fake_claude({"pkg/new.py": "X = 1\n"}))
    c = _client()
    assert c.get("/health").json()["service"] == "code"
    r = c.post("/code/task", json={"task": "add new.py", "repo": str(git_repo), "timeout_s": 60})
    assert r.status_code == 200, r.text
    rec = r.json()
    assert rec["status"] == "done" and rec["files"] == ["pkg/new.py"] and "stderr" not in rec["result"]
    assert c.get(f"/code/{rec['id']}").json()["id"] == rec["id"]
    assert c.get("/code/nope").status_code == 404
    lst = c.get("/code").json()
    assert lst["count"] >= 1 and rec["id"] in [t["id"] for t in lst["tasks"]]
    # apply: first call opens the gate (202), a bogus id is 403, a confirmed id applies
    r = c.post(f"/code/{rec['id']}/apply", json={})
    assert r.status_code == 202 and r.json()["pending_id"]
    assert c.post(f"/code/{rec['id']}/apply", json={"approval_id": "abcdef"}).status_code == 403
    assert not (git_repo / "pkg" / "new.py").exists()
    assert _confirm(r.json()["pending_id"])
    r2 = c.post(f"/code/{rec['id']}/apply", json={"approval_id": r.json()["pending_id"]})
    assert r2.status_code == 200 and r2.json()["applied"] and (git_repo / "pkg" / "new.py").exists()
    assert c.post(f"/code/{rec['id']}/discard").json()["discarded"]
    assert c.post("/code/nope/discard").status_code == 404
    assert c.post("/code/task", json={"task": "x", "repo": str(git_repo)}).status_code == 422
    assert c.post("/code/task", json={"task": "edit something", "repo": "/not/here"}).status_code == 422


# ---- skills ------------------------------------------------------------------------

class _Resp:
    def __init__(self, payload, status: int = 200):
        self._p, self.status_code = payload, status

    def json(self):
        return self._p

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("err", request=None, response=None)


def test_code_skills_with_mocked_http(monkeypatch):
    from luna.skills import code as cs
    calls = {}
    rec = {"id": "T1", "status": "done", "summary": "did it", "files": ["a.py"], "blocked": [], "cost_usd": 0.5,
           "tests": {"verdict": "pass"}, "diff_stat": " a.py | 1 +", "diff": "diff --git a/a.py b/a.py\n+x\n", "applied": False,
           "repo": "/r"}

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.setdefault("post", []).append((url, json, timeout))
        if url.endswith("/code/task"):
            assert json["repo"] == str(PATHS.home) and timeout > 1800
            return _Resp(rec)
        if url.endswith("/apply"):
            if json["approval_id"] == "abc123":
                return _Resp({"applied": True, "task_id": "T1", "files": ["a.py"]})
            if json["approval_id"] == "bad":
                return _Resp({"detail": "apply of T1 needs a confirmed approval"}, 403)
            return _Resp({"applied": False, "pending_id": "abc123", "prompt": "Reply 'yes abc123'", "task_id": "T1"}, 202)
        if url.endswith("/discard"):
            return _Resp({"discarded": True, "task_id": "T1", "worktree_removed": True})
        return _Resp({}, 404)

    def fake_get(url, timeout=None, **k):
        calls.setdefault("get", []).append(url)
        if url.endswith("/code"):
            return _Resp({"count": 1, "tasks": [{"id": "T1"}]})
        if url.endswith("/code/T1"):
            return _Resp(rec)
        if url.endswith("/code/B1"):
            return _Resp(rec | {"id": "B1", "status": "blocked", "blocked": ["luna/core/audit.py"], "diff": ""})
        return _Resp({}, 404)
    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "get", fake_get)

    out = cs.code_task("add a flag")
    assert out == {"id": "T1", "status": "done", "summary": "did it", "files": ["a.py"], "blocked": [], "cost_usd": 0.5,
                   "tests": "pass", "diff_stat": " a.py | 1 +", "applied": False, "repo": "/r"}
    assert cs.code_task("x")["error"]
    assert cs.code_status("T1")["tests"] == "pass"
    assert cs.code_status("Z")["error"]
    d = cs.code_diff("T1")
    assert d.startswith("a.py | 1 +") and "+x" in d
    assert cs.code_diff("B1").startswith("blocked: touched luna/core/audit.py")
    first = cs.code_apply("T1")
    assert first["applied"] is False and first["pending_id"] == "abc123" and "yes abc123" in first["next"]
    assert cs.code_apply("T1", "abc123")["applied"] is True
    bad = cs.code_apply("T1", "bad")
    assert bad["applied"] is False and "confirmed approval" in bad["error"]
    assert cs.code_discard("T1")["discarded"]
    assert cs.code_list()["tasks"][0]["id"] == "T1"


def test_code_skills_when_service_down(monkeypatch):
    from luna.skills import code as cs

    def boom(*a, **k):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(httpx, "post", boom)
    monkeypatch.setattr(httpx, "get", boom)
    assert "not reachable" in cs.code_task("do the thing")["error"]
    assert "not reachable" in cs.code_apply("T1")["error"]
    assert cs.code_diff("T1").startswith("error:")
    assert cs.code_list()["tasks"] == []


# ---- overnight route ---------------------------------------------------------------

def test_overnight_routes_code_tasks(monkeypatch):
    from luna.skills import overnight
    assert overnight.route("code: add a --json flag to doctor.py") == "code"
    assert overnight.route("Fix: the brief double counts deadlines") == "code"
    assert overnight.route("research memo on code review tools") == "research"
    assert overnight.route("what is the capital of Kansas") == "ask"
    seen = {}

    def fake_task(task, repo=""):
        seen["task"] = task
        return {"id": "T9", "status": "done", "files": ["scripts/doctor.py"], "tests": "pass", "cost_usd": 0.25, "summary": "added it"}
    from luna.skills import code as cs
    monkeypatch.setattr(cs, "code_task", fake_task)
    q = overnight.queue_task("code: add a --json flag to doctor.py")
    assert q["route"] == "code"
    done = overnight.run_queue()
    assert seen["task"] == "add a --json flag to doctor.py"
    row = next(d for d in done if d["id"] == q["id"])
    assert row["status"] == "done"
    assert "code task T9: done" in row["result"] and "scripts/doctor.py" in row["result"] and "$0.25" in row["result"]
    assert "code task T9" in (PATHS.data / "overnight_results.md").read_text()


# ---- mcp_config --------------------------------------------------------------------

def test_mcp_config_snippet_and_merge(tmp_path, capsys):
    import importlib.util
    spec = importlib.util.spec_from_file_location("mcp_config", Path(__file__).resolve().parents[1] / "scripts" / "mcp_config.py")
    mc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mc)
    snip = mc.snippet(r"C:\Users\andres\luna\.venv\Scripts\python.exe", r"C:\Users\andres\luna")
    luna = snip["mcpServers"]["luna"]
    assert luna["command"].endswith("python.exe") and luna["args"] == ["-m", "luna.tools.server", "--mcp"]
    assert luna["env"] == {"LUNA_HOME": r"C:\Users\andres\luna", "PYTHONPATH": r"C:\Users\andres\luna"}
    assert luna["cwd"] == r"C:\Users\andres\luna"
    existing = {"theme": "dark", "mcpServers": {"other": {"command": "x"}, "luna": {"command": "stale"}}}
    merged = mc.merge(existing, snip)
    assert merged["theme"] == "dark" and merged["mcpServers"]["other"] == {"command": "x"}
    assert merged["mcpServers"]["luna"]["command"].endswith("python.exe")
    assert existing["mcpServers"]["luna"]["command"] == "stale"      # input not mutated
    assert mc.merge({"mcpServers": "garbage"}, snip)["mcpServers"]["luna"] == luna
    assert mc.merge(None, snip)["mcpServers"] == snip["mcpServers"]
    # install: backup first, merge, nothing else lost
    cfg = tmp_path / ".claude.json"
    cfg.write_text(json.dumps(existing))
    res = mc.install(cfg, snip)
    assert Path(res["backup"]).exists() and json.loads(Path(res["backup"]).read_text()) == existing
    on_disk = json.loads(cfg.read_text())
    assert on_disk["theme"] == "dark" and set(on_disk["mcpServers"]) == {"other", "luna"} and res["servers"] == ["luna", "other"]
    # a missing file is created without a backup
    res2 = mc.install(tmp_path / "new" / ".claude.json", snip)
    assert res2["backup"] is None and json.loads((tmp_path / "new" / ".claude.json").read_text())["mcpServers"]["luna"] == luna
    # invalid JSON is refused, not clobbered
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    with pytest.raises(SystemExit):
        mc.install(bad, snip)
    assert bad.read_text() == "{not json"
    # CLI prints the snippet with this interpreter by default
    assert mc.main([]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["mcpServers"]["luna"]["command"] == os.sys.executable
    assert mc.main(["--write", "--path", str(tmp_path / "cli.json")]) == 0
    assert "wrote" in capsys.readouterr().out


# ---- record_usd ----------------------------------------------------------------------

def test_record_usd_counts_toward_cap():
    before = llm.month_to_date_usd()
    llm.record_usd("claude-code", 1.25)
    assert llm.month_to_date_usd() == pytest.approx(before + 1.25)


def test_runner_only_allows_test_and_git_read_shell(monkeypatch, tmp_path):
    from luna.services.code import runner
    seen = {}
    def fake_spawn(cmd, cwd, env, timeout_s):
        seen["cmd"] = cmd
        import subprocess
        return subprocess.CompletedProcess(cmd, 0, stdout='{"type":"result","result":"ok","total_cost_usd":0.0,"num_turns":1}', stderr="")
    monkeypatch.setattr(runner, "_spawn", fake_spawn)
    monkeypatch.setattr(runner.llm, "under_cap", lambda: (True, 0.0, 10.0))
    repo = tmp_path / "r"; repo.mkdir(); (repo / "a.txt").write_text("x")
    runner.run_task("noop", str(repo), timeout_s=10)
    i = seen["cmd"].index("--allowedTools")
    allowed = seen["cmd"][i + 1]
    assert "pytest" in allowed and "git diff" in allowed
    assert not any(bad in allowed for bad in ("pip", "curl", "rm ", "git push", "Bash)"))


def test_pycache_under_quant_is_noise_not_a_breach():
    from luna.services.code import runner
    assert runner.is_noise("luna/services/quant/__pycache__/risk.cpython-313.pyc")
    assert runner.is_noise("tests/__pycache__/x.pyc") and runner.is_noise(".pytest_cache/v/cache/nodeids")
    assert not runner.is_noise("luna/services/quant/risk.py")
    assert runner.blocked_paths(["luna/services/quant/risk.py"]) and not runner.blocked_paths(
        [f for f in ["luna/services/quant/__pycache__/risk.cpython-313.pyc", "luna/skills/everyday.py"] if not runner.is_noise(f)])


def test_subscription_auth_drops_key_and_skips_cap(monkeypatch):
    from luna.core.config import ENV
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("LUNA_CODE_AUTH", "subscription")
    assert ENV.code_auth == "subscription"
    assert "ANTHROPIC_API_KEY" not in runner.scrubbed_env()
    monkeypatch.setenv("LUNA_CODE_AUTH", "key")
    assert runner.scrubbed_env()["ANTHROPIC_API_KEY"] == "sk-ant-test"
    monkeypatch.delenv("LUNA_CODE_AUTH")
    assert ENV.code_auth == "key"
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert ENV.code_auth == "subscription"
