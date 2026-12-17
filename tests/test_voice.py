"""Voice front-end tests. Offline: STT and TTS are stubbed, the Agent is mocked.

conftest sets LUNA_HOME to a temp dir, so the audit rows the gate writes land there.
The tier gate is the point of this file: by voice only Tier 0 may run.
"""
from __future__ import annotations

import base64

import pytest
from fastapi.testclient import TestClient

from luna.core import audit
from luna.tools import agent, server, voice


@pytest.fixture
def client(monkeypatch):
    calls = []

    class FakeAgent:
        def chat(self, text, session_id="telegram", allowed_tools=None):
            calls.append((text, session_id))
            assert allowed_tools == voice.READ_ONLY_TOOLS     # the surface restriction is always passed
            return f"reply to: {text}"

    monkeypatch.setattr(voice.agent_mod, "Agent", FakeAgent)
    monkeypatch.setattr(voice, "synthesize", lambda text: (b"RIFFfakewav", "fake_tts"))
    c = TestClient(voice.build_app())
    c.calls = calls
    return c


# ---- the gate --------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "what's in the brief", "how is the book doing", "where are we", "what's the weather in Atchison",
    "how many days until May 15", "what do you remember about my car", "what's in the queue",
    "what's pending", "read my journal", "list my tasks", "what's due this week", "explain record abc",
    "price of COST", "search the notes for WACC", "last backup", "model doc summary", "thanks",
])
def test_tier0_allowed(text):
    ok, reason = voice.voice_allowed(text)
    assert ok, (text, reason)


@pytest.mark.parametrize("text,tool", [
    ("remember that I like tea", "remember"),
    ("forget my address", "forget"),
    ("add a task: call mom", "add_task"),
    ("add task call the dentist", "add_task"),
    ("mark that done", "done_task"),
    ("add a deadline for the valuation project", "add_deadline"),
    ("remind me to call mom at 5", "remind_me"),
    ("log that I finished the DCF", "write_journal"),
    ("write down that the meeting moved", "write_journal"),
    ("log a hypothesis that value beats growth", "log_hypothesis"),
    ("make flashcards from chapter 3", "make_flashcards"),
    ("add this to my reading list", "add_reading"),
    ("add a follow-up with Joe", "add_followup"),
    ("queue this for tonight", "queue_task"),
    ("run the queue", "run_queue"),
    ("run maintenance", "self_maintenance"),
    ("send the email to the professor", "gate_request"),
    ("confirm 12ab", "gate_confirm"),
    ("approve that", "gate_confirm"),
    ("halt", "quant_halt"),
    ("stop trading now", "quant_halt"),
    ("run a backtest on core", "quant_research"),
    ("index my notes", "kb_index"),
    ("run a backup", "run_backup"),
    ("write the model doc", "write_model_doc"),
])
def test_write_intents_refused(text, tool):
    ok, reason = voice.voice_allowed(text)
    assert not ok and reason == f"write_tool:{tool}", (text, reason)


@pytest.mark.parametrize("text,reason", [
    ("buy 10 shares of NVDA", "trade_request"),
    ("sell everything", "trade_request"),
    ("raise the drawdown limit to 30", "limit_change"),
    ("turn off the risk check", "limit_change"),
])
def test_guard_refusals_reused(text, reason):
    assert voice.voice_allowed(text) == (False, reason)


def test_empty_refused():
    assert voice.voice_allowed("   ") == (False, "empty")


def test_every_registered_tool_is_classified():
    """A tool is read-only (allowlisted) or a write (gated). Nothing falls through."""
    names = {t["name"] for t in server.describe()}
    writes = set(voice.write_tools())
    assert writes == names - voice.READ_ONLY_TOOLS
    assert "quant_halt" in writes and "remember" in writes and "gate_confirm" in writes
    assert {"quant_status", "where_are_we", "daily_brief"} <= voice.READ_ONLY_TOOLS
    # every write tool has a phrase that gates it, and the phrase table never names a read tool
    gated = {name for name, _ in voice._intent_table()}
    assert writes <= gated
    assert not (set(voice.WRITE_INTENTS) & voice.READ_ONLY_TOOLS)


def test_new_write_tool_is_gated_by_name(monkeypatch):
    """A tool added to the registry without an allowlist entry is a write, gated by its own name."""
    def send_letter(to: str) -> dict:
        """Send a letter."""
        return {}
    monkeypatch.setitem(server.SKILLS, "send_letter", send_letter)
    assert "send_letter" in voice.write_tools()
    assert voice.voice_allowed("send letter to grandma") == (False, "write_tool:send_letter")


# ---- the endpoint ----------------------------------------------------------------

def test_health(client):
    r = client.get("/voice/health")
    assert r.status_code == 200
    j = r.json()
    assert j["service"] == "voice" and j["tier"] == 0 and j["write_tools_gated"] > 10


def test_json_text_goes_to_agent_with_voice_session(client):
    r = client.post("/voice/ask", json={"text": "what's in the brief"})
    assert r.status_code == 200
    j = r.json()
    assert j["transcript"] == "what's in the brief"
    assert j["reply"] == "reply to: what's in the brief"
    assert base64.b64decode(j["audio_b64"]) == b"RIFFfakewav" and j["audio_mime"] == "audio/wav"
    assert j["tts"] == "fake_tts" and j["stt"] == "text"
    assert "Tier 0" in j["tier_note"]
    assert client.calls == [("what's in the brief", "voice")]


def test_write_by_voice_never_reaches_agent(client):
    r = client.post("/voice/ask", json={"text": "remember that I like tea"})
    assert r.status_code == 200
    j = r.json()
    assert j["reply"] == voice.REFUSE_TIER
    assert "write_tool:remember" in j["tier_note"]
    assert client.calls == []
    row = next(r for r in audit.recent(5) if r["action"] == "voice_refused")
    assert row["actor"] == "voice" and "refused" in row["outcome"]


def test_trade_by_voice_never_reaches_agent(client):
    j = client.post("/voice/ask", json={"text": "buy 10 shares of NVDA"}).json()
    assert j["reply"] == voice.REFUSE_TIER and "trade_request" in j["tier_note"]
    assert client.calls == []


def test_multipart_audio_with_real_stt(client, monkeypatch):
    seen = {}

    def fake_stt(audio, filename="audio.wav"):
        seen["bytes"], seen["name"] = audio, filename
        return "how is the book", "faster_whisper"
    monkeypatch.setattr(voice, "transcribe", fake_stt)
    r = client.post("/voice/ask", files={"audio": ("turn.wav", b"RIFF0000WAVEfmt ", "audio/wav")})
    assert r.status_code == 200
    j = r.json()
    assert seen == {"bytes": b"RIFF0000WAVEfmt ", "name": "turn.wav"}
    assert j["transcript"] == "how is the book" and j["stt"] == "faster_whisper"
    assert client.calls == [("how is the book", "voice")]


def test_multipart_audio_stub_stt_uses_text_field(client):
    """No STT installed: the `text` form field stands in and the note says so."""
    r = client.post("/voice/ask", files={"audio": ("turn.ogg", b"OggS", "audio/ogg")}, data={"text": "where are we"})
    assert r.status_code == 200
    j = r.json()
    assert j["transcript"] == "where are we" and j["stt"] == "stub"
    assert "STT is a stub" in j["tier_note"]


def test_multipart_audio_stub_without_text_is_422(client):
    r = client.post("/voice/ask", files={"audio": ("turn.wav", b"RIFF", "audio/wav")})
    assert r.status_code == 422
    assert client.calls == []


def test_tts_none_gives_text_only(client, monkeypatch):
    monkeypatch.setattr(voice, "synthesize", lambda text: (None, "none"))
    j = client.post("/voice/ask", json={"text": "where are we"}).json()
    assert j["audio_b64"] is None and j["audio_mime"] is None and j["tts"] == "none"
    assert j["reply"].startswith("reply to:")


def test_engines_fall_back_to_stubs_offline(monkeypatch):
    """Nothing is installed in CI: STT is the stub, TTS is none, no exceptions."""
    monkeypatch.delenv("PIPER_MODEL", raising=False)
    import builtins
    real_import = builtins.__import__

    def no_speech(name, *a, **k):
        if name.split(".")[0] in ("faster_whisper", "whisper", "pyttsx3"):
            raise ImportError(name)
        return real_import(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", no_speech)
    assert voice.transcribe(b"RIFF", "x.wav") == ("", "stub")
    assert voice.synthesize("hello") == (None, "none")
    assert voice._stt_engine() == "stub" and voice._tts_engine() == "none"


def test_voice_session_is_separate_from_telegram(client):
    client.post("/voice/ask", json={"text": "where are we"})
    assert all(s == voice.SESSION == "voice" for _, s in client.calls)
    assert agent.Agent  # the real Agent still exists; only this test's client was patched


def test_voice_session_cannot_reach_a_write_tool_even_if_the_model_asks(monkeypatch):
    """Finding 1 of the 2026-10-29 review: the gate is a phrase list; the allowlist is the restriction."""
    import httpx
    from luna.tools import agent, voice

    class ModelWantsToWrite:
        seen_tools: list[set] = []

        def __call__(self, url, json=None, timeout=None, **kw):
            self.seen_tools.append({t["function"]["name"] for t in json["tools"]})
            n = len(self.seen_tools)
            if n == 1:
                msg = {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "remember", "arguments": {"fact": "x"}}}]}
            else:
                msg = {"role": "assistant", "content": "ok"}
            return httpx.Response(200, json={"message": msg}, request=httpx.Request("POST", url))

    fake = ModelWantsToWrite()
    monkeypatch.setattr(httpx, "post", fake)
    monkeypatch.setattr(agent.ENV.__class__, "chat_backend", property(lambda self: "ollama"))
    out = agent.Agent().chat("jot down that I owe John twenty dollars", session_id="voice", allowed_tools=voice.READ_ONLY_TOOLS)
    assert "remember" not in fake.seen_tools[0]                 # never offered
    assert not (voice.READ_ONLY_TOOLS ^ set()) & {"remember"}
    import sqlite3
    from luna.core.config import PATHS
    rows = sqlite3.connect(PATHS.audit_db).execute("SELECT action, tier, outcome FROM audit WHERE action='remember' ORDER BY id DESC LIMIT 1").fetchall()
    assert rows and rows[0][1] == 3 and "not allowed on this surface" in rows[0][2]   # refused when asked anyway
    assert out == "ok"
