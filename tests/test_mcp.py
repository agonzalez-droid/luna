"""The MCP face, driven in-process: JSON-RPC lines into server.handle_line, no subprocess."""
import json

from luna.core import audit
from luna.tools import agent, server


def rpc(method, params=None, mid=1):
    out = server.handle_line(json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}))
    return json.loads(out)


def test_handshake_and_list(monkeypatch):
    monkeypatch.setenv("LUNA_MCP_CLIENT", "claude-code")
    init = rpc("initialize", {"protocolVersion": "2025-06-18", "clientInfo": {"name": "claude-code"}})
    assert init["result"]["serverInfo"]["name"] == "luna" and init["result"]["protocolVersion"] == "2025-06-18"
    assert "tools" in init["result"]["capabilities"]
    # Notifications get no reply and do not break the loop.
    assert server.handle_line(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})) is None
    assert rpc("ping")["result"] == {}

    tools = rpc("tools/list")["result"]["tools"]
    names = {t["name"] for t in tools}
    assert "luna_whoami" in names and "quant_halt" in names       # the kill switch stays
    assert not names & set(agent.SCHEDULED_ONLY)                   # scheduled jobs do not
    assert names - {"luna_whoami"} == {t["name"] for t in agent.tool_specs()}
    for t in tools:
        assert t["description"], t["name"]
        assert t["inputSchema"]["type"] == "object"
        for prop in t["inputSchema"]["properties"].values():
            assert prop["type"] in ("string", "integer", "number", "boolean", "array")
    halt = next(t for t in tools if t["name"] == "quant_halt")
    assert halt["inputSchema"]["required"] == ["reason"] and halt["description"].startswith("HALT")


def test_call_is_audited_with_client_actor(monkeypatch):
    monkeypatch.setenv("LUNA_MCP_CLIENT", "test-client")
    r = rpc("tools/call", {"name": "luna_whoami", "arguments": {}}, mid=7)
    assert r["id"] == 7 and r["result"]["isError"] is False
    body = json.loads(r["result"]["content"][0]["text"])
    assert body["luna"].startswith("Luna ") and body["client"] == "test-client" and body["tools"] > 50
    row = next(x for x in audit.recent(5) if x["action"] == "luna_whoami")
    assert row["actor"] == "mcp:test-client" and row["outcome"] == "ok"

    r = rpc("tools/call", {"name": "calc", "arguments": {"expression": "2+2"}})
    assert r["result"]["isError"] is False and "4" in r["result"]["content"][0]["text"]


def test_scheduled_only_is_refused(monkeypatch):
    monkeypatch.delenv("LUNA_MCP_CLIENT", raising=False)
    r = rpc("tools/call", {"name": "run_queue", "arguments": {}})
    assert r["result"]["isError"] is True and "schedule" in r["result"]["content"][0]["text"]
    row = next(x for x in audit.recent(5) if x["action"] == "run_queue")
    assert row["actor"] == "mcp:claude-code" and row["outcome"].startswith("refused")


def test_errors_are_text_and_the_loop_survives(monkeypatch):
    # Unknown tool, bad arguments, unknown method, broken JSON, a tool that raises: all answers, no exceptions.
    r = rpc("tools/call", {"name": "no_such_tool"})
    assert r["result"]["isError"] and "unknown tool" in r["result"]["content"][0]["text"]
    r = rpc("tools/call", {"name": "calc", "arguments": {"nope": 1}})
    assert r["result"]["isError"] and "bad arguments" in r["result"]["content"][0]["text"]
    assert rpc("tools/call", {})["error"]["code"] == -32602
    assert rpc("resources/subscribe")["error"]["code"] == -32601
    assert json.loads(server.handle_line("{not json"))["error"]["code"] == -32700
    assert json.loads(server.handle_line("[1,2]"))["error"]["code"] == -32600

    def boom(**kw):
        raise RuntimeError("kaboom")
    monkeypatch.setitem(server.SKILLS, "calc", boom)
    r = rpc("tools/call", {"name": "calc", "arguments": {}})
    assert r["result"]["isError"] and "RuntimeError: kaboom" in r["result"]["content"][0]["text"]
    row = next(x for x in audit.recent(5) if x["action"] == "calc")
    assert "kaboom" in row["outcome"]
    # And the server still answers afterwards.
    assert rpc("ping")["result"] == {}


def test_stdio_loop_end_to_end():
    import io
    lines = [json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
             json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
             "", "garbage",
             json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "luna_whoami"}})]
    out = io.StringIO()
    server.serve_stdio(stdin=io.StringIO("\n".join(lines) + "\n"), stdout=out)
    replies = [json.loads(l) for l in out.getvalue().splitlines()]
    assert [r.get("id") for r in replies] == [1, None, 2]
    assert replies[1]["error"]["code"] == -32700 and replies[2]["result"]["isError"] is False


def test_official_package_face_uses_the_same_gate():
    import asyncio
    srv = server.build_mcp()
    tools = asyncio.run(srv.list_tools())
    names = {t.name for t in tools}
    assert "luna_whoami" in names and "quant_halt" in names and not names & set(agent.SCHEDULED_ONLY)
    halt = next(t for t in tools if t.name == "quant_halt")
    assert halt.description.startswith("HALT") and halt.input_schema["properties"]["reason"]["type"] == "string"
    res = asyncio.run(srv.call_tool("luna_whoami", {}))
    assert "Luna " in res.content[0].text
