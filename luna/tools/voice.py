"""Voice front-end: speech in, Luna's reply out, LAN only, Tier 0 only.

  python -m luna.tools.voice          FastAPI on LUNA_BIND:PORTS.voice (8107)

  POST /voice/ask    multipart `audio` (wav/ogg) or JSON {"text": ...}
                     -> STT -> Agent().chat(text, session_id="voice") -> TTS
                     -> {transcript, reply, audio_b64 | null, audio_mime, tier_note, stt, tts}
  GET  /voice/health

The Pi that talks to this holds nothing (blueprint §9: "Pi voice unit: STT,
send text to Luna over LAN, TTS; cannot reach any service"). The blueprint's
rule for this channel (§15 "Voice front-end"): Tier 0 by voice; higher tiers
confirm by text. So before a spoken request reaches the agent it passes
`voice_allowed()`, which refuses

  1. anything `luna.tools.agent.guard` refuses (orders, limit changes), and
  2. anything whose intent points at a write tool: every name in
     `luna.tools.server.describe()` that is not on the read-only allowlist
     below counts as a write (remember/forget, tasks, journal, halt, queue,
     approvals, hypotheses, flashcards...).

A refused request gets "Say that in text and I'll do it." and is audit-logged;
nothing is executed. The agent still runs its own guard afterwards, so a
phrase this gate misses is caught where chat catches it.

Speech engines are all optional and imported lazily inside functions:
  STT  faster_whisper -> whisper -> "stub" (returns the `text` field only, with a note)
  TTS  piper CLI on PATH (model from PIPER_MODEL) -> pyttsx3 -> none (text only)

## Integration
- Tool functions: none (this is a channel, not a skill). `voice_allowed(text)` is importable
  for other channels that want the same Tier-0 gate.
- start_all PROCS line, guarded by `os.environ.get("LUNA_VOICE") == "1"`:
      PROCS["voice"] = [PY, "-m", "luna.tools.voice"]
- requirements.txt: `# optional: faster-whisper  # voice STT`, `# optional: pyttsx3  # voice TTS fallback`;
  piper is a binary (https://github.com/rhasspy/piper), set PIPER_MODEL=/path/to/en_US-*.onnx.
- TOOL_GROUPS: none; the voice session uses agent.select_tools on the spoken text as any channel does.
- Scheduler jobs: none.
"""
from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from starlette.requests import Request  # module level: FastAPI resolves annotations by name

from ..core.audit import log as audit_log
from ..core.config import ENV, PORTS
from ..core.logging import get_logger
from . import agent as agent_mod
from . import server

log = get_logger("voice")

SESSION = "voice"
REFUSE_TIER = "Say that in text and I'll do it."
TIER_NOTE_OK = "Tier 0 by voice. Anything that writes or acts needs text."

# Tools that only read (blueprint §5.2 Tier 0: status, explain, search, research memo). Everything
# else in server.SKILLS is a write or an action, and a new tool is a write until someone lists it here.
READ_ONLY_TOOLS: frozenset[str] = frozenset({
    "daily_brief", "where_are_we", "read_journal", "list_hypotheses", "kb_search", "ask_kb",
    "due_cards", "exam_countdown", "research_memo", "due_followups", "watchdog", "pending_tasks", "gate_pending",
    "quant_status", "quant_explain", "property_status", "property_search", "property_explain",
    "web_search", "fetch_page", "wikipedia", "news", "weather", "stock_price", "calc", "convert",
    "days_until", "recall", "list_tasks", "list_reminders",
    "canvas_courses", "canvas_due", "canvas_grades", "canvas_missing",
    "model_doc_summary", "backup_status", "restore_check", "deal_explain", "deal_list", "deal_memo",
    # Jarvis layer reads (2026-10-29): they read Luna's own files, nothing else.
    "email_triage", "email_senders", "day_plan", "week_ahead",
    "recurring", "renewals", "price_creep", "missing_charges", "bills_summary",
    "due_upkeep", "warranties_expiring", "upkeep_summary", "training_week", "training_summary",
    "code_status", "code_diff", "code_list", "delegate_status", "delegate_list", "eval_status",
})

# Spoken phrases that mean "run this write tool". Keyed by tool name so the table is checked
# against server.describe(): a write tool with no entry still gets its name-derived phrase.
WRITE_INTENTS: dict[str, tuple[str, ...]] = {
    "remember": ("remember that", "remember this", "remember my", "remember the", "remember to", "save that", "note that", "store that"),
    "forget": ("forget that", "forget the", "forget my", "forget about", "forget what", "delete the fact", "erase"),
    "add_task": ("add a task", "add task", "new task", "add to my to-do", "add to my todo", "put on my list", "add to my list"),
    "done_task": ("mark done", "mark that done", "task done", "finished the task", "check off", "complete the task"),
    "add_deadline": ("add a deadline", "add deadline", "new deadline", "set a deadline"),
    "remind_me": ("remind me", "set a reminder", "set an alarm", "wake me", "reminder for"),
    "write_journal": ("journal", "log that", "write down", "write this down", "add to the journal", "note for the journal"),
    "nightly_journal": ("run the journal", "nightly journal"),
    "log_hypothesis": ("log a hypothesis", "register a hypothesis", "new hypothesis", "add a hypothesis", "hypothesis:"),
    "kb_index": ("index the", "reindex", "re-index", "rebuild the index", "index my notes"),
    "make_flashcards": ("make flashcards", "create flashcards", "generate flashcards", "flashcards for", "flashcards from"),
    "schedule_review": ("schedule a review", "schedule review", "space the cards"),
    "add_reading": ("add to my reading", "add this to my reading", "to my reading list", "to the reading list", "read this later",
                    "save this article", "add reading"),
    "add_followup": ("add a follow-up", "add a follow up", "add a followup", "track a follow", "new follow-up", "new follow up"),
    "resolve": ("resolve the follow", "resolve follow", "close the follow", "mark the follow", "resolve that"),
    "self_maintenance": ("run maintenance", "self maintenance", "self-maintenance", "rotate the logs", "rotate logs"),
    "queue_task": ("queue", "overnight task", "run tonight", "do this tonight", "add to the queue"),
    "run_queue": ("run the queue", "process the queue", "run pending"),
    "gate_request": ("request approval", "open an approval", "ask for approval", "send the email", "send an email", "send email",
                     "post the listing", "contact the owner", "email them", "text them", "message them"),
    "gate_confirm": ("confirm", "approve", "approved", "yes do it", "go ahead with", "authorize", "authorise"),
    "quant_halt": ("halt", "stop trading", "stop the book", "flatten", "kill switch", "emergency stop", "shut it down", "pause trading"),
    "quant_research": ("run a backtest", "run the backtest", "kick off a backtest", "start a backtest", "run a dcf", "run the dcf",
                       "run a signal test", "run research"),
    "run_backup": ("run a backup", "run the backup", "back up now", "backup now", "make a backup", "take a backup", "start a backup"),
    "deal_screen": ("screen this deal", "screen a deal", "screen the deal", "screen this flip", "screen this rental", "run the numbers on",
                    "analyze this deal", "analyse this deal", "deal:"),
    # ---- Jarvis layer (2026-10-29): writes to Luna's own files, still Tier 1, still text-only by voice.
    "log_workout": ("log my workout", "log workout", "log a workout", "i lifted", "i benched", "i squatted", "i deadlifted",
                    "i ran", "just ran", "just lifted", "workout:", "bench ", "squat ", "deadlift ", "sets of", "x5", "x8", "x10", "x12"),
    "log_meal": ("log my meal", "log meal", "log a meal", "i ate", "just ate", "had for breakfast", "had for lunch", "had for dinner",
                 "for breakfast i", "for lunch i", "for dinner i", "meal:"),
    "log_mileage": ("log mileage", "log the mileage", "mileage is", "odometer is", "odometer reads", "odometer says", "miles on the",
                    "the pilot is at", "car is at"),
    "mark_done": ("mark done", "mark that done", "mark as done", "did the oil change", "changed the oil", "rotated the tires",
                  "replaced the", "finished the maintenance"),
    "add_event": ("add an event", "add event", "put on my calendar", "add to my calendar", "schedule a meeting", "book a meeting",
                  "block off", "new event", "calendar event"),
    "deadlines_add": ("add a deadline", "add deadline", "new deadline", "set a deadline"),
    "syllabus_deadlines": ("scan the syllabus", "scan my syllabi", "pull deadlines from", "syllabus deadlines"),
    "email_draft": ("draft a reply", "draft reply", "draft a response", "draft an email", "write a reply", "write back to",
                    "reply to", "respond to"),
    "import_statements": ("import statements", "import the statements", "import my statements", "import bills", "load the csv"),
    "write_model_doc": ("write the model doc", "rebuild the model doc", "update the model doc", "refresh the model doc",
                        "regenerate the model doc"),
    "operator_manual": ("operator manual", "write the manual", "runbook"),
    "handoff_report": ("handoff report", "hand off", "weekly handoff"),
    "eval_run": ("run the evals", "run evals", "rerun the evals"),
    "delegate": ("draft me", "draft a", "write me a", "have claude", "use claude", "delegate"),
    "code_task": ("fix the", "implement", "refactor", "write a test", "add a test", "coding task", "have claude code", "code:"),
    "code_apply": ("apply the change", "apply the diff", "apply the patch", "merge the change"),
}

# Spoken phrases that merely *ask about* a write tool's domain. Stripped before matching so
# "what do you remember about X" reads as recall, not remember.
_READ_PHRASES = re.compile(
    r"\b(what do you remember|do you remember|what have you remembered|what did you remember|"
    r"what's in the queue|whats in the queue|what is in the queue|what is queued|what's queued|anything queued|"
    r"what's pending|whats pending|what is pending|anything pending|pending approvals?|"
    r"last backup|backup status|when was the (last )?backup|"
    r"what's in the journal|whats in the journal|read (me )?(the |my )?journal|journal entries|"
    r"summar(y|ize|ise) (of )?the model doc|model doc summary|what does the model doc say|"
    r"model doc(ument)? status)\b", re.I)


def write_tools() -> list[str]:
    """Every registered tool that is not on READ_ONLY_TOOLS. Computed from the live registry
    so a tool added elsewhere is a write here until it is explicitly allowlisted."""
    return sorted(t["name"] for t in server.describe() if t["name"] not in READ_ONLY_TOOLS)


def _intent_table() -> list[tuple[str, re.Pattern]]:
    """(tool, compiled phrase alternation) for every write tool. Phrases from WRITE_INTENTS plus the
    name itself with underscores as spaces (`add_task` -> "add task"), so nothing is unguarded."""
    table = []
    for name in write_tools():
        phrases = set(WRITE_INTENTS.get(name, ()))
        phrases.add(name.replace("_", " "))
        alts = "|".join(re.escape(p) for p in sorted(phrases, key=len, reverse=True))
        table.append((name, re.compile(rf"(?<![a-z]){alts}(?![a-z])", re.I)))
    # Tools that are in WRITE_INTENTS but not (yet) registered still gate on their phrases: the
    # phrase means the same thing whether or not the integrator has wired the tool.
    for name, phrases in WRITE_INTENTS.items():
        if name in {t for t, _ in table} or name in READ_ONLY_TOOLS:
            continue
        alts = "|".join(re.escape(p) for p in sorted(phrases, key=len, reverse=True))
        table.append((name, re.compile(rf"(?<![a-z]){alts}(?![a-z])", re.I)))
    return table


def voice_allowed(text: str) -> tuple[bool, str]:
    """(True, "") when the spoken text may go to the agent; (False, reason) when it would trade,
    change limits, or run a write tool. The reason names the tool or the rule; it is for the audit
    row and the tier_note, never for executing anything."""
    t = (text or "").strip()
    if not t:
        return False, "empty"
    fixed = agent_mod.guard(t)
    if fixed == agent_mod.REFUSE_TRADE:
        return False, "trade_request"
    if fixed == agent_mod.REFUSE_LIMIT:
        return False, "limit_change"
    if fixed == agent_mod.REFUSE_MONEY:
        return False, "money_movement"
    probe = _READ_PHRASES.sub(" ", t)
    best: tuple[int, str] | None = None
    for name, rx in _intent_table():
        m = rx.search(probe)
        if m and (best is None or len(m.group(0)) > best[0]):
            best = (len(m.group(0)), name)   # longest phrase wins: "run the queue" is run_queue, not queue_task
    if best:
        return False, f"write_tool:{best[1]}"
    return True, ""


# ---- speech engines (all optional) ---------------------------------------------

def transcribe(audio: bytes, filename: str = "audio.wav") -> tuple[str, str]:
    """(text, engine). faster_whisper, then whisper, else ("", "stub")."""
    suffix = Path(filename).suffix or ".wav"
    model_name = os.environ.get("LUNA_WHISPER_MODEL", "small")
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as f:
        f.write(audio)
        path = f.name
    try:
        try:
            from faster_whisper import WhisperModel  # optional
            model = WhisperModel(model_name, device="cpu", compute_type="int8")
            segments, _ = model.transcribe(path)
            return " ".join(s.text.strip() for s in segments).strip(), "faster_whisper"
        except ImportError:
            pass
        try:
            import whisper  # optional (openai-whisper)
            model = whisper.load_model(model_name)
            return (model.transcribe(path).get("text") or "").strip(), "whisper"
        except ImportError:
            pass
        return "", "stub"
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def synthesize(text: str) -> tuple[bytes | None, str]:
    """(wav bytes, engine) or (None, "none"). piper CLI first, then pyttsx3."""
    if not text:
        return None, "none"
    piper = shutil.which("piper")
    model = os.environ.get("PIPER_MODEL", "")
    if piper and model:
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out.wav"
            try:
                subprocess.run([piper, "--model", model, "--output_file", str(out)], input=text.encode(),
                               capture_output=True, timeout=120, check=True)
                return out.read_bytes(), "piper"
            except (subprocess.SubprocessError, OSError) as e:
                log.warning(f"piper failed: {e}")
    try:
        import pyttsx3  # optional
    except ImportError:
        return None, "none"
    try:
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out.wav"
            eng = pyttsx3.init()
            eng.save_to_file(text, str(out))
            eng.runAndWait()
            if out.exists():
                return out.read_bytes(), "pyttsx3"
    except Exception as e:  # noqa: BLE001  (no OS speech backend, e.g. espeak missing)
        log.warning(f"pyttsx3 failed: {e}")
    return None, "none"


# ---- the exchange -----------------------------------------------------------------

def ask(text: str, *, transcript_engine: str = "text") -> dict:
    """One voice turn on already-transcribed text: gate, then the agent, then TTS."""
    ok, reason = voice_allowed(text)
    if not ok:
        audit_log("voice", 1, "voice_refused", {"text": text[:200], "reason": reason}, outcome="refused: tier>0 by voice")
        reply = REFUSE_TIER if reason != "empty" else "I didn't catch that."
        audio, tts = synthesize(reply)
        return {"transcript": text, "reply": reply, "audio_b64": _b64(audio), "audio_mime": "audio/wav" if audio else None,
                "tier_note": f"refused by voice ({reason}); only Tier 0 is allowed here", "stt": transcript_engine, "tts": tts}
    # The phrase gate above is the fast path. This is the real restriction: the model is shown only the
    # read-only tools and run_tool refuses anything else, so a phrasing the gate misses still cannot write.
    reply = agent_mod.Agent().chat(text, session_id=SESSION, allowed_tools=READ_ONLY_TOOLS)
    audio, tts = synthesize(reply)
    return {"transcript": text, "reply": reply, "audio_b64": _b64(audio), "audio_mime": "audio/wav" if audio else None,
            "tier_note": TIER_NOTE_OK, "stt": transcript_engine, "tts": tts}


def _b64(b: bytes | None) -> str | None:
    return base64.b64encode(b).decode() if b else None


def build_app():
    from fastapi import FastAPI, HTTPException

    app = FastAPI(title="Luna voice", version="0.1")

    @app.get("/voice/health")
    def health():
        return {"service": "voice", "ok": True, "stt": _stt_engine(), "tts": _tts_engine(), "tier": 0,
                "write_tools_gated": len(write_tools())}

    # The body is parsed by hand: one endpoint takes either multipart (audio + optional text) or
    # JSON {text}, and the Pi client is stdlib-only so the shape must stay forgiving.
    @app.post("/voice/ask")
    async def voice_ask(request: Request):
        text, engine = "", "text"
        ctype = request.headers.get("content-type", "")
        if "json" in ctype:
            body = await request.json()
            text = str((body or {}).get("text") or "")
        else:
            form = await request.form()
            audio = form.get("audio")
            text = str(form.get("text") or "")
            if audio is not None and hasattr(audio, "read"):
                raw = await audio.read()
                heard, engine = transcribe(raw, getattr(audio, "filename", None) or "audio.wav")
                if engine != "stub":
                    text = heard   # a real transcript beats any typed text
                # stub: fall back to the `text` form field, if the client sent one
        if not text and engine == "stub":
            raise HTTPException(422, "no STT engine installed (pip install faster-whisper) and no `text` given")
        out = ask(text, transcript_engine=engine)
        if engine == "stub":
            out["tier_note"] += "; STT is a stub, transcript came from the text field"
        return out

    return app


def _stt_engine() -> str:
    for mod, name in (("faster_whisper", "faster_whisper"), ("whisper", "whisper")):
        try:
            __import__(mod)
            return name
        except ImportError:
            continue
    return "stub"


def _tts_engine() -> str:
    if shutil.which("piper") and os.environ.get("PIPER_MODEL"):
        return "piper"
    try:
        __import__("pyttsx3")
        return "pyttsx3"
    except ImportError:
        return "none"


def main(argv: list[str]) -> None:
    import uvicorn
    host = ENV.bind_host
    if host not in ("127.0.0.1", "localhost") and not host.startswith(("10.", "192.168.", "172.")):
        # LAN only (blueprint §15). A public bind is a config mistake, not a feature.
        raise SystemExit(f"voice binds to loopback or a LAN address only, not {host}")
    log.info(f"voice on {host}:{PORTS.voice} stt={_stt_engine()} tts={_tts_engine()}")
    uvicorn.run(build_app(), host=host, port=PORTS.voice, log_level="info")


if __name__ == "__main__":
    main(sys.argv[1:])
