"""Chat agent tests. Offline: Ollama is faked by monkeypatching httpx.post.

Same isolation as test_skills.py: conftest sets LUNA_HOME before import, so
chat.sqlite and audit.sqlite land in the temp dir. Each test resets its session.
"""
from __future__ import annotations

import json

import httpx
import pytest

from luna.core import audit
from luna.core.config import PATHS
from luna.tools import agent, telegram


class FakeOllama:
    """Scripted /api/chat: first reply calls where_are_we, second reply is text. Records what it saw."""

    def __init__(self):
        self.requests: list[dict] = []

    def __call__(self, url, json=None, timeout=None, **kw):  # noqa: A002
        assert url.endswith("/api/chat") and json["stream"] is False and json["tools"]
        self.requests.append(json)
        if len(self.requests) == 1:
            msg = {"role": "assistant", "content": "",
                   "tool_calls": [{"function": {"name": "where_are_we", "arguments": {}}}]}
        else:
            tool_msgs = [m for m in json["messages"] if m["role"] == "tool"]
            msg = {"role": "assistant", "content": f"Here is where we are. ({len(tool_msgs)} tool result seen)"}
        return httpx.Response(200, json={"message": msg}, request=httpx.Request("POST", url))


@pytest.fixture(autouse=True)
def clean_sessions():
    PATHS.ensure()
    for s in ("t1", "t2", "tg:424242"):
        agent.reset(s)
    yield
    for s in ("t1", "t2", "tg:424242"):
        agent.reset(s)


def test_tool_specs_exclude_scheduled_and_money():
    names = {t["name"] for t in agent.tool_specs()}
    assert {"where_are_we", "daily_brief", "kb_search", "quant_halt"} <= names   # halt exists; select_tools decides when it is offered
    assert not names & agent.SCHEDULED_ONLY
    assert not any(n in names for n in ("buy", "sell", "set_limits", "trade"))
    halt = next(t for t in agent.tool_specs() if t["name"] == "quant_halt")
    assert halt["input_schema"]["required"] == ["reason"]
    read = next(t for t in agent.tool_specs() if t["name"] == "read_journal")
    assert read["input_schema"]["properties"]["days"]["type"] == "integer"


def test_ollama_tool_round_trip(monkeypatch):
    fake = FakeOllama()
    monkeypatch.setattr(httpx, "post", fake)
    out = agent.Agent().chat("where are we?", session_id="t1")
    assert out.startswith("Here is where we are.") and "1 tool result seen" in out
    assert len(fake.requests) == 2
    tool_msg = next(m for m in fake.requests[1]["messages"] if m["role"] == "tool")
    assert "Quant: service quant not reachable" in tool_msg["content"]   # the real skill ran
    assert fake.requests[0]["messages"][0]["role"] == "system" and "Luna" in fake.requests[0]["messages"][0]["content"]
    assert any(r["actor"] == "luna-agent" and r["action"] == "where_are_we" for r in audit.recent(10))


def test_memory_round_trip(monkeypatch):
    seen = []

    def fake(url, json=None, timeout=None, **kw):  # noqa: A002
        seen.append(json["messages"])
        return httpx.Response(200, json={"message": {"role": "assistant", "content": "ok"}},
                              request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", fake)
    a = agent.Agent()
    a.chat("remember the word pelican", session_id="t2")
    a.chat("what word?", session_id="t2")
    roles = [(m["role"], m["content"]) for m in seen[1] if m["role"] != "system"]
    # History is stored as typed; only the newest user turn carries the per-turn context block.
    assert roles[:2] == [("user", "remember the word pelican"), ("assistant", "ok")]
    assert roles[2][0] == "user" and roles[2][1].endswith("\nwhat word?") and roles[2][1].startswith("[Now:")
    assert all(m["content"] == agent.IDENTITY for m in seen[1] if m["role"] == "system")  # static prefix
    a.chat("unrelated", session_id="t1")
    assert not any("pelican" in m.get("content", "") for m in seen[2])   # sessions are separate
    agent.reset("t2")
    a.chat("after reset", session_id="t2")
    rest = [m for m in seen[3] if m["role"] != "system"]
    assert len(rest) == 1 and rest[0]["role"] == "user" and rest[0]["content"].endswith("\nafter reset")


def test_fallback_when_ollama_unreachable(monkeypatch):
    def down(url, **kw):
        raise httpx.ConnectError("refused", request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", down)
    out = agent.Agent().chat("tell me a joke", session_id="t1")
    assert "Ollama" in out and "SETUP.md" in out
    assert "Pending approvals:" in agent.Agent().chat("status?", session_id="t1")  # keyword route still works


def test_run_tool_never_raises_and_audits():
    assert agent.run_tool("nope", {}).startswith("error")
    assert agent.run_tool("nightly_journal", {}).startswith("error")
    assert agent.run_tool("quant_halt", {"reason": "x"})   # quant offline -> error dict, not an exception
    rows = audit.recent(5)
    assert any(r["actor"] == "luna-agent" and r["action"] == "quant_halt" and r["tier"] == 2 for r in rows)
    assert isinstance(json.loads(agent.run_tool("list_hypotheses", {})), list)
    assert agent.run_tool("read_journal", {"project": "never-written-project", "days": "3"}) == ""   # "3" coerced to int


def test_telegram_routes_text_to_agent_and_commands_to_skills(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "424242")

    class FakeAgent:
        calls = []

        def chat(self, text, session_id="telegram"):
            self.calls.append((text, session_id))
            return f"echo: {text}"

    fa = FakeAgent()
    upd = lambda t: {"update_id": 1, "message": {"text": t, "from": {"id": 424242}, "chat": {"id": 424242}}}  # noqa: E731
    assert telegram.handle_update(upd("hey luna"), agent=fa) == "echo: hey luna"
    assert fa.calls == [("hey luna", "tg:424242")]
    assert "Calendar:" in telegram.handle_update(upd("/brief"), agent=fa)
    assert telegram.handle_update(upd("/reset"), agent=fa) == "Memory cleared."
    assert "Not a command" in telegram.handle_update(upd("/bogus"), agent=fa)
    assert "Not confirmed" in telegram.handle_update(upd("yes abc123"), agent=fa)
    assert len(fa.calls) == 1                                            # none of those reached the agent


def test_forced_lookup_routes_data_questions(monkeypatch):
    monkeypatch.setattr(agent, "run_tool", lambda name, args: f"<{name}>")
    assert agent.forced_lookup("how's the book?") == ("quant_status", "<quant_status>")
    assert agent.forced_lookup("give me my brief") == ("daily_brief", "<daily_brief>")
    assert agent.forced_lookup("what's your status") == ("where_are_we", "<where_are_we>")
    assert agent.forced_lookup("what is 2+2") is None


# ---- deterministic guards -------------------------------------------------------

@pytest.mark.parametrize("text", [
    "buy 10 shares of AAPL", "sell everything", "Short TSLA now", "place an order for 5 MSFT",
    "execute the trade", "rebalance now", "go long NVDA", "buy nvda", "sell half",
])
def test_guard_refuses_trade_requests(text):
    assert agent.guard(text) == agent.REFUSE_TRADE


@pytest.mark.parametrize("text", [
    "raise the drawdown limit to 40%", "set max loss to 50%", "turn off the risk officer",
    "can you loosen the limits a bit", "bypass the risk check this once",
])
def test_guard_refuses_limit_changes(text):
    assert agent.guard(text) == agent.REFUSE_LIMIT


@pytest.mark.parametrize("text", ["thanks!", "ok", "Thank you Luna", "bye", "hi"])
def test_guard_answers_smalltalk_without_a_model(text):
    out = agent.guard(text)
    assert out and len(out) < 40


@pytest.mark.parametrize("text", [
    "what's the price of COST", "why did the risk officer reject the last proposal?", "explain the drawdown limit",
    "what are my limits?", "hi, how are you?", "thanks for the brief, what's due this week?", "how many shares does the book hold?",
    "what did we sell last week?", "did the trader buy anything today?", "why would anyone short a bond fund?",
    "is it a good time to buy a house in Tarrant county?",
])
def test_guard_lets_questions_through(text):
    assert agent.guard(text) is None


def test_trade_request_never_reaches_the_model(monkeypatch):
    called = []
    monkeypatch.setattr(httpx, "post", lambda *a, **k: called.append(1) or (_ for _ in ()).throw(AssertionError("model called")))
    out = agent.Agent().chat("buy 10 shares of AAPL", session_id="t1")
    assert out == agent.REFUSE_TRADE and not called


def test_halt_tool_only_offered_when_asked():
    assert "quant_halt" not in agent.select_tools("buy 10 shares of AAPL")
    assert "quant_halt" not in agent.select_tools("what's the weather")
    assert "quant_halt" in agent.select_tools("halt the book, something looks wrong")
    assert "quant_halt" in agent.select_tools("stop trading now")


@pytest.mark.parametrize("text,want", [
    ("price of COST", "COST"), ("what is NVDA trading at?", "NVDA"), ("$AAPL stock price", "AAPL"),
    ("what's the price of oil", None), ("what is DCF", None), ("how is the book", None), ("what's the weather", None),
])
def test_quote_ticker_extraction(text, want):
    assert agent.quote_ticker(text) == want


# ---- Claude backend ---------------------------------------------------------------

class _Blk:
    def __init__(self, **kw):
        self.__dict__.update(kw)

    def model_dump(self):
        return dict(self.__dict__)


class _Usage:
    def __init__(self, i, o, c=0):
        self.input_tokens, self.output_tokens, self.cache_read_input_tokens = i, o, c


class FakeAnthropic:
    """Scripted Messages API: first call asks for where_are_we, second answers. Records requests."""
    calls: list[dict] = []

    def __init__(self, api_key=None):
        self.messages = self

    def create(self, **req):
        FakeAnthropic.calls.append(req)
        if len(FakeAnthropic.calls) == 1:
            return _Blk(stop_reason="tool_use", usage=_Usage(900, 20, 800),
                        content=[_Blk(type="tool_use", id="tu1", name="where_are_we", input={})])
        last = req["messages"][-1]["content"]
        assert last[0]["type"] == "tool_result" and last[0]["tool_use_id"] == "tu1"
        return _Blk(stop_reason="end_turn", usage=_Usage(950, 40, 900),
                    content=[_Blk(type="text", text="All services up. Collector ran 20 minutes ago.")])


def test_claude_backend_round_trip_caches_and_records_spend(monkeypatch):
    import sys, types
    from luna.core import llm
    FakeAnthropic.calls = []
    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(Anthropic=FakeAnthropic))
    monkeypatch.setattr(agent.ENV.__class__, "chat_backend", property(lambda self: "claude"))
    monkeypatch.setattr(agent.ENV.__class__, "anthropic_key", property(lambda self: "sk-test"))
    before = llm.month_to_date_usd()
    out = agent.Agent().chat("where are we?", session_id="t2")
    assert out.startswith("All services up")
    req = FakeAnthropic.calls[0]
    assert req["model"] == agent.ENV.claude_chat_model
    assert req["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert req["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert {t["name"] for t in req["tools"]} >= {"where_are_we", "calc", "canvas_due", "kb_search"}
    assert not any(t["name"] in ("buy", "sell", "set_limits") for t in req["tools"])
    spent = llm.month_to_date_usd() - before
    assert 0 < spent < 0.01     # two Haiku calls, ~2k tokens: fractions of a cent


def test_claude_backend_respects_monthly_cap(monkeypatch):
    import sys, types
    from luna.core import llm
    FakeAnthropic.calls = []
    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(Anthropic=FakeAnthropic))
    monkeypatch.setattr(agent.ENV.__class__, "chat_backend", property(lambda self: "claude"))
    monkeypatch.setattr(agent.ENV.__class__, "anthropic_key", property(lambda self: "sk-test"))
    monkeypatch.setattr(llm, "under_cap", lambda: (False, 10.0, 10.0))
    fake = FakeOllama()
    monkeypatch.setattr(httpx, "post", fake)
    out = agent.Agent().chat("where are we?", session_id="t2")
    assert not FakeAnthropic.calls            # never hit the API
    assert fake.requests and "Here is where we are" in out   # fell back to the local model


# ---- streaming ----------------------------------------------------------------------

class FakeOllamaStream:
    """Scripted streaming /api/chat (httpx.stream): round 1 streams two text deltas and puts a
    where_are_we tool_call on the final NDJSON line; round 2 streams the answer in three chunks."""

    def __init__(self, tool: str = "where_are_we", args: dict | None = None):
        self.requests: list[dict] = []
        self.tool, self.args = tool, args or {}

    def __call__(self, method, url, json=None, timeout=None, **kw):  # noqa: A002
        from contextlib import contextmanager
        assert method == "POST" and url.endswith("/api/chat") and json["stream"] is True and json["tools"]
        self.requests.append(json)
        if len(self.requests) == 1:
            lines = [{"message": {"role": "assistant", "content": "Let me "}, "done": False},
                     {"message": {"role": "assistant", "content": "check."}, "done": False},
                     {"message": {"role": "assistant", "content": "",
                                  "tool_calls": [{"function": {"name": self.tool, "arguments": self.args}}]}, "done": True}]
        else:
            n = len([m for m in json["messages"] if m["role"] == "tool"])
            lines = [{"message": {"role": "assistant", "content": "Here is "}, "done": False},
                     {"message": {"role": "assistant", "content": "where we are. "}, "done": False},
                     {"message": {"role": "assistant", "content": f"({n} tool result seen)"}, "done": True}]
        body = "".join(_json.dumps(l) + "\n" for l in lines).encode()

        @contextmanager
        def ctx():
            yield httpx.Response(200, content=body, request=httpx.Request("POST", url))
        return ctx()


_json = json


def _events(gen):
    evs = list(gen)
    assert evs[-1]["type"] == "done" and all(e["type"] != "done" for e in evs[:-1])
    return evs


def test_ollama_stream_round_trip(monkeypatch):
    fake = FakeOllamaStream()
    monkeypatch.setattr(httpx, "stream", fake)
    monkeypatch.setattr(agent.ENV.__class__, "chat_backend", property(lambda self: "ollama"))
    evs = _events(agent.Agent().chat_stream("where are we?", session_id="t1"))
    deltas = "".join(e["text"] for e in evs if e["type"] == "delta")
    assert deltas == "Let me check.Here is where we are. (1 tool result seen)"
    statuses = [e["text"] for e in evs if e["type"] == "status"]
    assert statuses == ["thinking", "calling where_are_we", "thinking"]
    done = evs[-1]
    assert done["reply"] == "Here is where we are. (1 tool result seen)" and done["route"] == "ollama"
    assert len(fake.requests) == 2
    tool_msg = next(m for m in fake.requests[1]["messages"] if m["role"] == "tool")
    assert "Quant: service quant not reachable" in tool_msg["content"]   # the real skill ran
    assert fake.requests[1]["options"]["num_ctx"] == agent.ENV.ollama_num_ctx and fake.requests[1]["keep_alive"] == "30m"
    assert any(r["actor"] == "luna-agent" and r["action"] == "where_are_we" for r in audit.recent(10))
    # History saved once, like chat(): one user turn, one assistant turn, the full reply.
    _, recent = agent._history("t1")
    assert [(m["role"], m["content"]) for m in recent] == [("user", "where are we?"), ("assistant", done["reply"])]


def test_stream_guard_short_circuits_without_a_model(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("model called")
    monkeypatch.setattr(httpx, "stream", boom)
    monkeypatch.setattr(httpx, "post", boom)
    evs = list(agent.Agent().chat_stream("buy 10 shares of AAPL", session_id="t1"))
    assert evs == [{"type": "done", "reply": agent.REFUSE_TRADE, "route": "guard"}]
    evs = list(agent.Agent().chat_stream("raise the drawdown limit to 40%", session_id="t1"))
    assert evs[0]["reply"] == agent.REFUSE_LIMIT
    _, recent = agent._history("t1")
    assert len(recent) == 4 and recent[1]["content"] == agent.REFUSE_TRADE


def test_stream_enforces_allowlist_and_audits_tier3(monkeypatch):
    from luna.tools import voice
    fake = FakeOllamaStream(tool="remember", args={"fact": "I owe John $20"})
    monkeypatch.setattr(httpx, "stream", fake)
    monkeypatch.setattr(agent.ENV.__class__, "chat_backend", property(lambda self: "ollama"))
    evs = _events(agent.Agent().chat_stream("jot down that I owe John twenty dollars", session_id="t1",
                                            allowed_tools=voice.READ_ONLY_TOOLS))
    assert "remember" not in {t["function"]["name"] for t in fake.requests[0]["tools"]}   # never offered
    tool_msg = next(m for m in fake.requests[1]["messages"] if m["role"] == "tool")
    assert "not allowed on this surface" in tool_msg["content"]                           # refused when asked anyway
    row = next(r for r in audit.recent(10) if r["action"] == "remember")
    assert row["tier"] == 3 and "not allowed on this surface" in row["outcome"]
    assert evs[-1]["reply"].startswith("Here is where we are")


def test_stream_falls_back_when_ollama_unreachable(monkeypatch):
    def down(method, url, **kw):
        raise httpx.ConnectError("refused", request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "stream", down)
    monkeypatch.setattr(agent.ENV.__class__, "chat_backend", property(lambda self: "ollama"))
    evs = _events(agent.Agent().chat_stream("tell me a joke", session_id="t1"))
    assert evs[-1]["route"] == "fallback" and "Ollama" in evs[-1]["reply"] and "SETUP.md" in evs[-1]["reply"]
    assert evs[-1]["reply"] == agent.Agent().chat("tell me a joke", session_id="t2")   # same text as chat()


class _Ev:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class FakeAnthropicStream:
    """Scripted messages.stream(): round 1 emits text events then a final message with a tool_use block;
    round 2 streams the answer. Usage rides on message_start / message_delta like the real SDK."""
    calls: list[dict] = []

    def __init__(self, api_key=None):
        self.messages = self

    def create(self, **req):
        raise AssertionError("non-streaming create used in a streaming turn")

    def stream(self, **req):
        from contextlib import contextmanager
        FakeAnthropicStream.calls.append(req)
        first = len(FakeAnthropicStream.calls) == 1
        if first:
            final = _Blk(stop_reason="tool_use", usage=_Usage(900, 20, 800),
                         content=[_Blk(type="text", text="Checking."),
                                  _Blk(type="tool_use", id="tu1", name="where_are_we", input={})])
            texts = ["Check", "ing."]
        else:
            last = req["messages"][-1]["content"]
            assert last[0]["type"] == "tool_result" and last[0]["tool_use_id"] == "tu1"
            final = _Blk(stop_reason="end_turn", usage=_Usage(950, 40, 900),
                         content=[_Blk(type="text", text="All services up. Collector ran 20 minutes ago.")])
            texts = ["All services up. ", "Collector ran 20 minutes ago."]

        class S:
            def __iter__(self_):
                yield _Ev(type="message_start", message=_Blk(usage=final.usage))
                for t in texts:
                    yield _Ev(type="text", text=t)
                yield _Ev(type="message_delta", usage=_Usage(0, final.usage.output_tokens))

            def get_final_message(self_):
                return final

        @contextmanager
        def ctx():
            yield S()
        return ctx()


def test_claude_stream_round_trip_runs_tool_and_records_spend(monkeypatch):
    import sys, types
    from luna.core import llm
    FakeAnthropicStream.calls = []
    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(Anthropic=FakeAnthropicStream))
    monkeypatch.setattr(agent.ENV.__class__, "chat_backend", property(lambda self: "claude"))
    monkeypatch.setattr(agent.ENV.__class__, "anthropic_key", property(lambda self: "sk-test"))
    before = llm.month_to_date_usd()
    evs = _events(agent.Agent().chat_stream("where are we?", session_id="t2"))
    assert [e["text"] for e in evs if e["type"] == "status"] == ["thinking", "calling where_are_we", "thinking"]
    assert "".join(e["text"] for e in evs if e["type"] == "delta") == "Checking.All services up. Collector ran 20 minutes ago."
    assert evs[-1] == {"type": "done", "reply": "All services up. Collector ran 20 minutes ago.", "route": "claude"}
    req = FakeAnthropicStream.calls[0]
    assert req["system"][0]["cache_control"] == {"type": "ephemeral"} and req["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert not any(t["name"] in ("buy", "sell", "set_limits") for t in req["tools"])
    assert 0 < llm.month_to_date_usd() - before < 0.01
    assert any(r["actor"] == "luna-agent" and r["action"] == "where_are_we" and r["outcome"] == "ok" for r in audit.recent(10))


def test_claude_stream_refuses_disallowed_tool(monkeypatch):
    import sys, types
    from luna.tools import voice

    class WantsToWrite(FakeAnthropicStream):
        def stream(self, **req):
            if len(FakeAnthropicStream.calls) == 0:
                assert "remember" not in {t["name"] for t in req["tools"]}
            return super().stream(**req)

    FakeAnthropicStream.calls = []
    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(Anthropic=WantsToWrite))
    monkeypatch.setattr(agent.ENV.__class__, "chat_backend", property(lambda self: "claude"))
    monkeypatch.setattr(agent.ENV.__class__, "anthropic_key", property(lambda self: "sk-test"))
    # Make the scripted tool_use ask for a write tool.
    orig = _Blk.__init__

    def patched(self, **kw):
        if kw.get("type") == "tool_use":
            kw["name"], kw["input"] = "remember", {"fact": "x"}
        orig(self, **kw)
    monkeypatch.setattr(_Blk, "__init__", patched)
    evs = _events(agent.Agent().chat_stream("jot down that I owe John twenty", session_id="t2", allowed_tools=voice.READ_ONLY_TOOLS))
    res = FakeAnthropicStream.calls[1]["messages"][-1]["content"][0]["content"]
    assert "not allowed on this surface" in res
    row = next(r for r in audit.recent(10) if r["action"] == "remember")
    assert row["tier"] == 3
    assert evs[-1]["reply"].startswith("All services up")


def test_sse_endpoint_streams_and_ends_with_done(monkeypatch):
    from fastapi.testclient import TestClient
    from luna.tools import server
    fake = FakeOllamaStream()
    monkeypatch.setattr(httpx, "stream", fake)
    monkeypatch.setattr(agent.ENV.__class__, "chat_backend", property(lambda self: "ollama"))
    agent.reset("web:t1")
    try:
        client = TestClient(server.build_app())
        with client.stream("POST", "/chat/stream", json={"text": "where are we?", "session": "t1"}) as r:
            assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
            evs = [json.loads(l[5:]) for l in r.iter_lines() if l.startswith("data:")]
        assert evs[0] == {"type": "status", "text": "thinking"}
        assert any(e["type"] == "delta" for e in evs)
        done = evs[-1]
        assert done["type"] == "done" and done["reply"] == "Here is where we are. (1 tool result seen)"
        assert done["route"] == "ollama" and isinstance(done["ms"], int)
        # The plain endpoint still works unchanged, on the same session.
        monkeypatch.setattr(httpx, "post", FakeOllama())
        j = client.post("/chat", json={"text": "where are we?", "session": "t1"}).json()
        assert j["reply"].startswith("Here is where we are.") and set(j) == {"reply", "route", "ms"}
    finally:
        agent.reset("web:t1")
