"""Remote MCP face: off by default, bearer token, Tier 0 only, rate limit."""
import json

import pytest

from luna.tools import remote, server, voice


def test_off_without_flag(monkeypatch):
    monkeypatch.delenv("LUNA_REMOTE", raising=False)
    with pytest.raises(remote.RemoteConfigError):
        remote.check_config()
    assert remote.main() == 0     # exits quietly, never listens


def test_short_token_refused(monkeypatch):
    monkeypatch.setenv("LUNA_REMOTE", "1")
    monkeypatch.setenv("LUNA_REMOTE_TOKEN", "short")
    with pytest.raises(remote.RemoteConfigError):
        remote.check_config()


def test_token_compare():
    t = remote.mint_token()
    assert len(t) >= remote.MIN_TOKEN_LEN
    assert remote.token_ok(f"Bearer {t}", t) and remote.token_ok(f"bearer {t} ", t)
    assert not remote.token_ok(t, t) and not remote.token_ok(None, t) and not remote.token_ok("Bearer x", t)


def test_rate_limit():
    remote._calls.clear()
    assert all(remote.rate_ok(now=100.0) for _ in range(remote.RATE_PER_MIN))
    assert not remote.rate_ok(now=100.0)
    assert remote.rate_ok(now=170.0)
    remote._calls.clear()


def test_handle_message_narrowed():
    allowed = remote.allowed_tools()
    out = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, allowed=allowed, client="remote")
    names = {t["name"] for t in out["result"]["tools"]}
    assert names <= allowed and "quant_halt" not in names and "code_apply" not in names and "where_are_we" in names
    out = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                 "params": {"name": "quant_halt", "arguments": {}}}, allowed=allowed, client="remote")
    assert out["result"]["isError"] and "not available here" in out["result"]["content"][0]["text"]
    out = server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                 "params": {"name": "calc", "arguments": {"expression": "6*7"}}}, allowed=allowed, client="remote")
    assert not out["result"]["isError"] and "42" in out["result"]["content"][0]["text"]


def test_http_face(monkeypatch):
    from fastapi.testclient import TestClient
    tok = remote.mint_token()
    monkeypatch.setenv("LUNA_REMOTE", "1")
    monkeypatch.setenv("LUNA_REMOTE_TOKEN", tok)
    remote._calls.clear()
    c = TestClient(remote.build_app())
    assert c.get("/health").json()["ok"]
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert c.post("/mcp", json=body).status_code == 401
    assert c.post("/mcp", json=body, headers={"Authorization": "Bearer nope"}).status_code == 401
    r = c.post("/mcp", json=body, headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200 and {t["name"] for t in r.json()["result"]["tools"]} <= voice.READ_ONLY_TOOLS
    r = c.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 202
    assert c.get("/mcp").status_code == 405
    assert c.get("/docs").status_code == 404


def test_supervisor_adds_remote_only_with_flag():
    from luna.supervisor import build_procs
    assert "remote" not in build_procs({}, py="py")
    assert build_procs({"LUNA_REMOTE": "1"}, py="py")["remote"] == ["py", "-m", "luna.tools.remote"]
