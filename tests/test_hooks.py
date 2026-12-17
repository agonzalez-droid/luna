"""Claude Code hooks: the router (TestClient), the path fence, and the settings.json installer."""
import importlib.util
import json
import sys
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from luna.core import audit
from luna.core.config import PATHS
from luna.tools import hooks, notify

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(hooks.router)
    return TestClient(app)


def _load_cli():
    spec = importlib.util.spec_from_file_location("claude_hooks", ROOT / "scripts" / "claude_hooks.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_protected_paths():
    assert hooks.protected_reason("luna/services/quant/trader.py")
    assert hooks.protected_reason("/home/a/luna/luna/services/quant/sub/x.py")
    assert hooks.protected_reason(r"C:\Users\a\luna\config\limits.yaml")
    assert hooks.protected_reason(".env") and hooks.protected_reason("/repo/.env.local")
    assert hooks.protected_reason(".env.example") is None
    assert hooks.protected_reason("luna/services/quantx/a.py") is None
    assert hooks.protected_reason("myluna/services/quant/a.py") is None
    assert hooks.protected_reason("luna/skills/code.py") is None
    assert hooks.protected_reason(None) is None


def test_pre_tool_use_blocks_and_audits(client):
    r = client.post("/hooks/claude", json={"hook_event_name": "PreToolUse", "session_id": "s1", "tool_name": "Edit",
                                           "tool_input": {"file_path": "luna/services/quant/risk.py", "old_string": "a"}})
    j = r.json()
    assert r.status_code == 200 and j["decision"] == "block" and "trading boundary" in j["reason"]
    assert j["hookSpecificOutput"]["permissionDecision"] == "deny"
    rows = audit.recent(5)
    assert any(x["action"] == "hook:PreToolUse" and x["tier"] == 0 for x in rows)
    blocked = next(x for x in rows if x["action"] == "hook:PreToolUse:Edit")
    assert blocked["tier"] == 3 and blocked["actor"] == "claude-code" and "s1" in blocked["detail"]

    # An ordinary file passes with no decision.
    j = client.post("/hooks/claude", json={"hook_event_name": "PreToolUse", "session_id": "s1", "tool_name": "Write",
                                           "tool_input": {"file_path": "luna/skills/brief.py"}}).json()
    assert j["ok"] and "decision" not in j


def test_post_tool_use_only_flags(client):
    j = client.post("/hooks/claude", json={"hook_event_name": "PostToolUse", "session_id": "s2", "tool_name": "Write",
                                           "tool_input": {"file_path": "/x/config/limits.yaml"}}).json()
    assert j["flagged"] and "decision" not in j
    row = next(x for x in audit.recent(5) if x["action"] == "hook:PostToolUse:Write")
    assert row["tier"] == 3 and "edited" in row["outcome"]


def test_stop_writes_code_journal(client):
    j = client.post("/hooks/claude", json={"hook_event_name": "Stop", "session_id": "abc123",
                                           "last_assistant_message": "Built the hooks  router.\nTests green."}).json()
    assert j["ok"] and j["journal"].endswith("code.md")
    text = (PATHS.journals / "code.md").read_text()
    assert "Claude Code session abc123 ended: Built the hooks router. Tests green." in text
    j = client.post("/hooks/claude", json={"hook_event_name": "Stop", "session_id": "abc124"}).json()
    assert "no summary" in (PATHS.journals / "code.md").read_text()
    assert any(x["action"] == "hook:Stop" and x["tier"] == 0 for x in audit.recent(5))


def test_unknown_and_malformed_payloads_never_500(client):
    assert client.post("/hooks/claude", json={"hook_event_name": "SessionStart"}).json()["event"] == "SessionStart"
    assert client.post("/hooks/claude", json={}).json()["event"] == "unknown"
    assert client.post("/hooks/claude", json={"hook_event_name": "PreToolUse", "tool_name": "Edit",
                                              "tool_input": "not a dict"}).json()["ok"]


def test_notify_test_endpoint(client, monkeypatch):
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("NTFY_TOPIC", "luna-abc")
    seen = []

    def fake(url, content=None, headers=None, json=None, timeout=None):
        seen.append((url, content, headers))
        return httpx.Response(200, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", fake)
    j = client.get("/notify/test").json()
    assert j == {"configured": ["ntfy"], "delivered": ["ntfy"], "failed": [], "ok": True}
    assert seen[0][0] == "https://ntfy.sh/luna-abc" and seen[0][1] == b"Luna test" and seen[0][2]["Title"] == "Luna test"

    monkeypatch.delenv("NTFY_TOPIC")
    assert client.get("/notify/test").json()["ok"] is False


def test_installer_merges_idempotently_with_backup(tmp_path):
    cli = _load_cli()
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"theme": "dark", "hooks": {"PreToolUse": [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo hi"}]}]}}))
    msg = cli.install(settings, script_path="/repo/scripts/claude_hooks.py")
    assert msg.startswith("installed")
    data = json.loads(settings.read_text())
    assert data["theme"] == "dark"                                   # untouched
    pre = data["hooks"]["PreToolUse"]
    assert pre[0]["hooks"][0]["command"] == "echo hi"                # the user's own hook kept
    assert pre[1]["matcher"] == "Write|Edit" and "claude_hooks.py\" PreToolUse" in pre[1]["hooks"][0]["command"]
    assert "claude_hooks.py\" Stop" in data["hooks"]["Stop"][0]["hooks"][0]["command"]
    baks = list(tmp_path.glob("settings.json.bak-*"))
    assert len(baks) == 1 and json.loads(baks[0].read_text())["hooks"]["PreToolUse"] == [pre[0]]

    # Second run: nothing changes, no second backup.
    assert cli.install(settings, script_path="/repo/scripts/claude_hooks.py").startswith("already installed")
    assert json.loads(settings.read_text()) == data and len(list(tmp_path.glob("settings.json.bak-*"))) == 1

    # Fresh file (no settings.json yet) and a broken one.
    fresh = tmp_path / "new" / "settings.json"
    assert cli.install(fresh).startswith("installed") and set(json.loads(fresh.read_text())["hooks"]) == {"PreToolUse", "Stop"}
    bad = tmp_path / "bad.json"
    bad.write_text("{oops")
    assert cli.install(bad).startswith("refusing")
    assert "PreToolUse" in cli.hook_config()["hooks"] and sys.executable in cli.hook_config()["hooks"]["Stop"][0]["hooks"][0]["command"]


def test_cli_forwards_and_prints_only_decisions(monkeypatch, capsys):
    cli = _load_cli()
    sent = []
    monkeypatch.setattr(cli, "forward", lambda ev, p, url=None: sent.append((ev, p)) or {"ok": True, "decision": "block", "reason": "r"})
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO('{"session_id": "s", "tool_name": "Edit"}'))
    assert cli.main(["PreToolUse"]) == 0
    assert sent == [("PreToolUse", {"session_id": "s", "tool_name": "Edit"})]
    assert json.loads(capsys.readouterr().out)["decision"] == "block"
    # Luna down: silent, exit 0.
    monkeypatch.setattr(cli, "forward", lambda ev, p, url=None: None)
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO("not json"))
    assert cli.main(["Stop"]) == 0 and capsys.readouterr().out == ""
    # The real forward against a closed port returns None quickly, no exception.
    assert cli.forward("Stop", {}, url="http://127.0.0.1:1/hooks/claude") is None
