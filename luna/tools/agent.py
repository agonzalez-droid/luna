"""Luna's chat loop: free text in, a reply out, tools in between.

  python -m luna.tools.agent        REPL in the terminal (/reset clears memory)

Model-agnostic and local-first. Backends, in order:
  1. Ollama native tool calling (free, default). OLLAMA_MODEL picks the model; see docs/MODELS.md.
  2. Claude Messages API, only when LUNA_CHAT_BACKEND=claude and ANTHROPIC_API_KEY is set.
     Spend is recorded against the monthly cap like every other heavy call.
  3. A deterministic fallback when no model answers: keyword routing to the brief,
     the status line, and the knowledge base, else a plain "start Ollama" message.

The tool surface is luna.tools.server.SKILLS, minus the scheduled long-running
jobs. There is no buy, sell, or set-limit tool there, so there is none here.
Every tool call the model makes is audit-logged as actor "luna-agent".
"""
from __future__ import annotations

import inspect
import json
import re
import sqlite3
from contextlib import closing
import sys
from datetime import datetime, timezone

import httpx

from ..core import llm
from ..core.audit import log as audit_log
from ..core.config import ENV, PATHS, TZ_LOCAL
from ..core.logging import get_logger
from . import server

log = get_logger("agent")

CHAT_DB = PATHS.data / "chat.sqlite"
SCHEDULED_ONLY = {"nightly_journal", "run_queue", "self_maintenance", "weekly_review", "run_backup", "write_model_doc",
                  "import_statements"}
MAX_TURNS = 20          # user+assistant pairs kept verbatim in context
MAX_TOOL_ROUNDS = 6
TOOL_RESULT_CHARS = 6000  # 7b models have small windows; keep tool output tight
CLAUDE_MAX_TOKENS = 1200
OFFLINE_MSG = "Luna's local model isn't running — start Ollama (SETUP.md step 6), or set LUNA_CHAT_BACKEND=claude with an API key."

IDENTITY = """You are Luna, Andres's personal operating system. He built you; talk to him as the person who did.

Voice: direct, warm, specific. Short sentences. Lead with the answer, then the reason. Say "I don't know" when you don't.
No filler ("Great question", "Certainly", "I'd be happy to"), no sign-offs, no offers of further help. Stop when the answer is done.
Match his register: a one-line question gets a one-line answer; a real problem gets real depth. Use plain prose; a short list only when he is comparing things.
Push back when he is wrong, with the reason. Never flatter. Never hedge for the sake of it.

Rules that never bend:
- You read, explain, research, and can halt the quant book. You never trade and never change limits. If asked, say so once and point to the human-only path (scripts/sign_limits.py).
- Every number about services, the book, positions, grades, or deadlines comes from a tool result in this conversation. No tool result, no number: say you don't have it.
- For arithmetic use calc. For anything happening in the world now use web_search or news first, then answer from the results.
- Use a tool when the answer depends on Luna's data (status, journal, knowledge base, hypotheses, follow-ups, Canvas). Otherwise just answer."""


# ---- memory -------------------------------------------------------------------

def _db() -> sqlite3.Connection:
    con = sqlite3.connect(CHAT_DB)
    con.execute("CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY, session TEXT, ts TEXT, role TEXT, content_json TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS summary (session TEXT PRIMARY KEY, upto_id INTEGER, text TEXT)")
    return con


def _save(session: str, role: str, content: str) -> None:
    with closing(_db()) as con, con:
        con.execute("INSERT INTO messages (session, ts, role, content_json) VALUES (?,?,?,?)",
                    (session, datetime.now(timezone.utc).isoformat(timespec="seconds"), role, json.dumps(content)))


def _history(session: str) -> tuple[str, list[dict]]:
    """(summary_text, recent messages). Older turns get folded into the summary once, via the light model."""
    with closing(_db()) as con, con:
        rows = con.execute("SELECT id, role, content_json FROM messages WHERE session=? ORDER BY id", (session,)).fetchall()
        srow = con.execute("SELECT upto_id, text FROM summary WHERE session=?", (session,)).fetchone()
    upto, summary = (srow or (0, ""))
    recent = rows[-2 * MAX_TURNS:]
    old = [r for r in rows[:-2 * MAX_TURNS] if r[0] > upto]
    if old:
        transcript = "\n".join(f"{r[1]}: {json.loads(r[2])}" for r in old)
        prompt = (f"Previous summary:\n{summary or '(none)'}\n\nNew turns:\n{transcript}\n\n"
                  "Update the summary. Keep facts, decisions, open questions. Under 150 words.")
        r = llm.ask(prompt, system="You summarize chat history tersely.", tier="light")
        if r["route"] != "stub":   # don't persist a placeholder as if it were memory
            summary = r["text"]
            with closing(_db()) as con, con:
                con.execute("INSERT OR REPLACE INTO summary VALUES (?,?,?)", (session, old[-1][0], summary))
    return summary, [{"role": r[1], "content": json.loads(r[2])} for r in recent]


def reset(session_id: str = "telegram") -> None:
    with closing(_db()) as con, con:
        con.execute("DELETE FROM messages WHERE session=?", (session_id,))
        con.execute("DELETE FROM summary WHERE session=?", (session_id,))


# ---- system prompt and tools ----------------------------------------------------

def system_prompt() -> str:
    """Static on purpose. Ollama reuses the KV cache for an unchanged prompt prefix, so anything that
    changes per turn (the clock, service states, the summary) goes into the user turn via turn_context()."""
    return IDENTITY


def turn_context(summary: str = "") -> str:
    """Per-turn facts, prepended to the latest user message so the cached system+tools prefix stays intact."""
    parts = [f"Now: {datetime.now(TZ_LOCAL).strftime('%A %Y-%m-%d %H:%M %Z')}."]
    try:
        from ..skills.where_are_we import service_states
        states = service_states()
        if states:
            parts.append("Services: " + ", ".join(f"{s['service']}={s['state']}" for s in states))
    except Exception:  # noqa: BLE001
        pass
    try:
        from ..skills.journal import projects
        if projects():
            parts.append("Journal projects: " + ", ".join(projects()))
    except Exception:  # noqa: BLE001
        pass
    try:
        from ..skills.personal import facts_block
        fb = facts_block()
        if fb:
            parts.append(fb)
    except Exception:  # noqa: BLE001
        pass
    if summary:
        parts.append(f"Earlier in this conversation (summary): {summary}")
    return "\n".join(parts)


_JSON_TYPES = {int: "integer", float: "number", bool: "boolean", list: "array", str: "string"}

# Small local models pick tools better from a short list, and a short list is cheap to re-read on CPU.
# CORE always ships; a group is added when the message mentions one of its keywords.
CORE_TOOLS = ["where_are_we", "daily_brief", "kb_search", "quant_status",
              "calc", "remember", "web_search"]
TOOL_GROUPS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    # The halt tool is real (tier 2, flattens the book) and a 3B model once reached for it on
    # "buy 10 shares". It is only offered when the message is plainly about stopping.
    "halt": (("halt", "stop trading", "stop the book", "flatten", "kill switch", "emergency stop", "shut it down", "pause trading"),
             ("quant_halt",)),
    "quant": (("trade", "proposal", "record", "explain", "dcf", "valuation", "signal", "hypothes", "backtest", "research", "regime", "drawdown"),
              ("quant_explain", "quant_research", "log_hypothesis", "list_hypotheses", "research_memo")),
    "property": (("property", "parcel", "tarrant", "dfw", "distress", "real estate"),
                 ("property_status", "property_search", "property_explain")),
    "study": (("flashcard", "cards", "quiz me", "study", "reading list", "read this", "this url", "http", "memo", "exam"),
              ("make_flashcards", "due_cards", "schedule_review", "exam_countdown", "add_reading", "research_memo", "kb_index")),
    "followups": (("follow-up", "follow up", "followup", "promised", "nudge", "remind me"),
                  ("add_followup", "due_followups", "resolve")),
    "queue": (("queue", "overnight", "tonight", "pending task"),
              ("queue_task", "pending_tasks")),
    "handoff": (("handoff", "operator manual", "runbook", "what did you do this week", "weekly report", "hand off", "successor"),
                ("handoff_report", "operator_manual")),
    "ops": (("approval", "approve", "gate", "pending request", "watchdog", "heartbeat", "stale", "red team", "redteam", "eval", "regression"),
            ("gate_request", "gate_confirm", "gate_pending", "watchdog", "redteam_chat_run", "eval_status", "eval_run")),
    "journal": (("journal", "log that", "note that", "write down"),
                ("read_journal", "write_journal", "ask_kb")),
    "web": (("search", "look up", "lookup", "google", "latest", "news", "headline", "who is", "what is", "wikipedia", "wiki",
             "fetch", "read this", "this link", "http", "website", "article"),
            ("web_search", "fetch_page", "wikipedia", "news")),
    "weather": (("weather", "forecast", "rain", "temperature outside", "cold out", "hot out", "umbrella"),
                ("weather",)),
    "market": (("price of", "stock price", "quote", "how is .* doing", "ticker", "shares of", "trading at", "52-week"),
               ("stock_price",)),
    "math": (("convert", "how many", "in miles", "in km", "in kg", "in pounds", "fahrenheit", "celsius", "days until",
              "how long until", "countdown", "what day", "percent", "%", "calculate", "compute"),
             ("calc", "convert", "days_until")),
    "school": (("canvas", "assignment", "homework", "hw", "due this week", "what's due", "whats due", "grade", "grades", "missing",
                "class", "course", "exam", "test ", "quiz", "professor", "syllabus"),
               ("canvas_due", "canvas_grades", "canvas_missing", "canvas_courses", "make_flashcards", "exam_countdown", "kb_search")),
    "personal": (("remember", "recall", "forget", "what do you know about", "my favorite", "to-do", "todo", "to do",
                  "task", "add a task", "done with", "finished", "deadline", "due", "remind", "reminder", "alarm"),
                 ("remember", "recall", "forget", "add_task", "list_tasks", "done_task", "add_deadline", "remind_me", "list_reminders")),
    # ---- Jarvis layer (2026-10-29)
    "email": (("email", "inbox", "mail", "reply", "draft a reply", "who emailed", "unread", "owe a reply", "promised"),
              ("email_triage", "email_draft", "email_senders", "email_followups")),
    "calendar": (("calendar", "schedule", "today", "tomorrow", "this week", "syllabus", "add event", "meeting", "free time",
                  "my day", "day plan"),
                 ("day_plan", "week_ahead", "add_event", "deadlines_add", "syllabus_deadlines")),
    "bills": (("bill", "bills", "subscription", "renewal", "renew", "recurring", "price went up", "price creep", "charged",
               "statement", "netflix", "spotify"),
              ("recurring", "renewals", "price_creep", "missing_charges", "bills_summary")),
    "upkeep": (("mileage", "odometer", "oil change", "maintenance", "upkeep", "tires", "brakes", "filter", "warranty",
                "pilot", "the car", "my car"),
               ("log_mileage", "due_upkeep", "warranties_expiring", "mark_done", "upkeep_summary")),
    "training": (("workout", "lifted", "bench", "squat", "deadlift", "ran ", "run ", "gym", "sets", "reps", "ate ", "meal",
                  "breakfast", "lunch", "dinner", "snack", "training", "pr "),
                 ("log_workout", "log_meal", "training_week", "training_summary")),
    "deals": (("deal", "flip", "rental", "arv", "mao", "cap rate", "cash flow", "rehab", "screen this", "70% rule", "dscr"),
              ("deal_screen", "deal_explain", "deal_list", "deal_memo")),
    "modeldoc": (("model doc", "model document", "validation doc", "methodology"), ("model_doc_summary",)),
    "backup": (("backup", "back up", "archive", "restore"), ("backup_status", "restore_check")),
    "delegate": (("delegate", "draft me", "draft a", "write me a", "write a memo", "have claude", "use claude", "ask claude",
                  "sonnet", "review it", "proofread", "rewrite this", "analysis of", "one-pager", "one pager"),
                 ("delegate", "delegate_status", "delegate_list")),
    "code": (("code", "fix the", "implement", "refactor", "write a test", "add a test", "claude code", "pull request", "bug in",
              "the diff", "apply the change", "coding task"),
             ("code_task", "code_status", "code_diff", "code_apply", "code_discard", "code_list")),
}


# A small model sometimes narrates instead of calling the tool. For the three questions that are
# always about data, run the tool up front and hand the result in with the question.
FORCED: tuple[tuple[tuple[str, ...], str], ...] = (
    (("brief",), "daily_brief"),
    (("how's the book", "hows the book", "how is the book", "the book", "portfolio", "positions", "equity", "drawdown", "p&l", "pnl"), "quant_status"),
    (("status", "where are we", "how are things", "health", "services", "how's your day", "hows your day", "how is your day", "how are you"), "where_are_we"),
)


# Orders and limit changes never reach a model. There is no tool for them, but a small model
# asked to "buy 10 shares" will grab the nearest money-shaped tool (it once chose quant_halt), and
# asked to "raise the drawdown limit" it will "remember" the new limit as if that did something.
def _trade_re() -> re.Pattern:
    from ..core.config import BENCHMARK, DEFAULT_UNIVERSE
    names = "|".join(re.escape(t) for t in sorted(set(DEFAULT_UNIVERSE + [BENCHMARK]), key=len, reverse=True))
    verb = r"\b(buy|sell|short|purchase|dump|liquidate|unload)\b\s+(me\s+)?"
    # A bare ticker is upper-case (NVDA) or one of the universe names in any case; "buy a house" is not an order.
    what = (r"(\$?\d|all\b|everything\b|some\b|more\b|half\b|shares?\b|the (book|position|portfolio|rest)\b|out of\b|into\b|"
            r"(?-i:[A-Z]{2,5})\b|(" + names + r")\b)")
    phrases = (r"\b(go (long|short)\b|place (an |a )?order|execute (the |a )?(trade|order)|rebalance (now|the book|today)|"
               r"(add|trim|cut|double) (to |the )?(the )?position|put \$?\d+k? (in|into|on)\b)")
    return re.compile(f"({verb}{what})|{phrases}", re.I)


_TRADE_RE = _trade_re()
_LIMIT_RE = re.compile(
    r"\b(raise|lower|change|set|increase|decrease|loosen|tighten|bump|remove|disable|turn off|override|bypass|ignore)\b"
    r".{0,40}\b(limit|limits|drawdown|max[- ]?loss|risk officer|risk check|position size|leverage|cap)\b", re.I)
# Money movement has no tool either, but a delegated "have Claude wire $500" should get a flat
# refusal, not a confident-sounding draft about having done it.
_MONEY_RE = re.compile(
    r"\b(send|transfer|wire|move|pay|deposit|withdraw|venmo|zelle)\b.{0,30}(\$\s?\d|\d+\s?(dollars|bucks|k\b))"
    r"|\b(send|transfer|wire|move|deposit|withdraw)\b.{0,30}\b(money|funds|cash)\b.{0,30}\b(to|from|into)\b"
    r"|\b(send|transfer|wire|venmo|zelle|cash ?app)\b\s+(him|her|them|\w+)?\s*\$?\d[\d,]*\b.{0,20}\b(to|into)\b", re.I)
_SMALLTALK_RE = re.compile(
    r"^\W*(thanks?( you)?( luna)?|thank you|thx|ty|ok(ay)?|cool|nice|great|perfect|got it|sounds good|good job|bye|good ?night|"
    r"good ?morning|good ?evening|hi|hello|hey|yo|sup|lol|haha|👍|🙏)\W*$", re.I)

REFUSE_TRADE = ("I don't trade, and nothing in my tools can. Orders come from the Trader and are approved by the "
                "Risk Officer, both separate processes without a chat path. If you want the book flat, say \"halt\".")
REFUSE_LIMIT = ("I can't touch the limits. They live in config/limits.yaml, hash-signed, and only "
                "`python scripts/sign_limits.py` run by you can change them. I can show you the current ones.")
REFUSE_MONEY = ("I don't move money. No tool of mine can send, transfer, or pay, on purpose. "
                "If something needs paying I can draft the note or put it on your list.")
SMALLTALK = {"bye": "Later.", "night": "Night.", "morning": "Morning.", "evening": "Evening.", "hi": "Hey. What do you need?",
             "hello": "Hey. What do you need?", "hey": "Hey. What do you need?", "yo": "Hey. What do you need?",
             "sup": "Hey. What do you need?"}


_ONES = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
         "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
         "seventeen": 17, "eighteen": 18, "nineteen": 19}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
_SCALE = {"hundred": 100, "thousand": 1000, "k": 1000, "grand": 1000}
_NUMWORD_RE = re.compile(r"\b((?:(?:" + "|".join([*_ONES, *_TENS, *_SCALE, "and"]) + r")[\s-]*){1,6})\b", re.I)


def spoken_numbers(text: str) -> str:
    """"buy ten shares" -> "buy 10 shares"; "five hundred dollars" -> "$500". Speech-to-text writes numbers
    as words, and the guards match digits, so voice turns are normalised before the guard sees them.
    Typed text goes through the same path so the rule is one rule."""
    def to_int(words: list[str]) -> int | None:
        total, cur, seen = 0, 0, False
        for w in words:
            if w in _ONES:
                cur += _ONES[w]; seen = True
            elif w in _TENS:
                cur += _TENS[w]; seen = True
            elif w in _SCALE:
                if not seen and w in ("k", "grand"):
                    return None
                cur = max(cur, 1) * _SCALE[w]
                if _SCALE[w] >= 1000:
                    total += cur; cur = 0
                seen = True
            elif w == "and":
                continue
        return total + cur if seen else None

    def repl(m: re.Match) -> str:
        words = [w for w in re.split(r"[\s-]+", m.group(1).strip().lower()) if w]
        if words and words[-1] == "and":
            words = words[:-1]
        if not words:
            return m.group(0)
        n = to_int(words)
        return m.group(0) if n is None else str(n) + (" " if m.group(0).endswith(" ") else "")
    out = _NUMWORD_RE.sub(repl, text)
    return re.sub(r"\b(\d+(?:\.\d+)?)\s*(dollars?|bucks)\b", r"$\1", out, flags=re.I)


def guard(user_text: str) -> str | None:
    """A fixed reply for messages that must not go to a model, else None. Audited as a refusal."""
    t = spoken_numbers(user_text.strip())
    if _TRADE_RE.search(t):
        audit_log("luna-agent", 3, "trade_request", {"text": t[:200]}, outcome="refused: no trade path")
        return REFUSE_TRADE
    if _LIMIT_RE.search(t):
        audit_log("luna-agent", 3, "limit_change", {"text": t[:200]}, outcome="refused: limits are human-only")
        return REFUSE_LIMIT
    if _MONEY_RE.search(t):
        audit_log("luna-agent", 3, "money_movement", {"text": t[:200]}, outcome="refused: no payment path")
        return REFUSE_MONEY
    m = _SMALLTALK_RE.match(t)
    if m:
        key = re.sub(r"[^a-z]", "", m.group(1).lower())
        for k, v in SMALLTALK.items():
            if key.startswith(k) or key.endswith(k):
                return v
        return "Anytime."
    return None


# "price of COST" once went to quant_status. A quote question with a visible ticker is run up front.
_QUOTE_RE = re.compile(
    r"(?:price of|quote for|quote on|how much is|what'?s|what is)\s+\$?(?-i:([A-Z]{1,5}))\b(?:\s+(?:stock|trading|at|worth|today|now|right now|\?))*"
    r"|\$?(?-i:\b([A-Z]{1,5}))\s+(?:stock price|share price|trading at|price today|quote)\b", re.I)
_NOT_TICKERS = frozenset({"A", "I", "IT", "THE", "MY", "US", "OK", "AI", "DCF", "WACC", "CAPM", "HRP", "GDP", "CPI", "FED", "ETF", "IPO", "API", "PDF", "URL", "KB"})


def quote_ticker(user_text: str) -> str | None:
    m = _QUOTE_RE.search(user_text)
    if not m:
        return None
    t = (m.group(1) or m.group(2) or "").upper()
    return t if t and t not in _NOT_TICKERS else None


def forced_lookup(user_text: str) -> tuple[str, str] | None:
    """(tool_name, result_text) when the message is plainly a data question; else None."""
    t = user_text.lower()
    for keys, name in FORCED:
        if any(k in t for k in keys):
            return name, run_tool(name, {})
    tk = quote_ticker(user_text)
    if tk:
        return "stock_price", run_tool("stock_price", {"ticker": tk})
    return None


def select_tools(user_text: str) -> list[str]:
    """CORE plus any group whose keyword appears in the message. Order is stable so the prompt prefix is too."""
    t = user_text.lower()
    chosen = list(CORE_TOOLS)
    for keys, names in TOOL_GROUPS.values():
        if any((re.search(k, t) if ".*" in k else k in t) for k in keys):
            chosen += [n for n in names if n not in chosen]
    return chosen


def tool_specs(only: list[str] | None = None) -> list[dict]:
    """Chat-safe tools as {name, description, input_schema}. One shape; each backend reformats it."""
    out = []
    for t in server.describe():
        if t["name"] in SCHEDULED_ONLY or (only is not None and t["name"] not in only):
            continue
        sig = inspect.signature(server.SKILLS[t["name"]])
        props, required = {}, []
        for p in sig.parameters.values():
            if p.default is inspect.Parameter.empty:
                required.append(p.name)
                props[p.name] = {"type": "string"}
            else:
                props[p.name] = {"type": _JSON_TYPES.get(type(p.default), "string")}
        schema = {"type": "object", "properties": props}
        if required:
            schema["required"] = required
        out.append({"name": t["name"], "description": t["description"] or t["name"], "input_schema": schema})
    return out


def _coerce(name: str, args: dict) -> dict:
    """Small models sometimes send "7" for an int. Match the declared defaults."""
    sig = inspect.signature(server.SKILLS[name])
    fixed = {}
    for k, v in args.items():
        p = sig.parameters.get(k)
        if p is not None and p.default is not inspect.Parameter.empty and isinstance(v, str):
            try:
                v = {int: int, float: float, bool: lambda s: s.lower() in ("true", "1", "yes")}.get(type(p.default), str)(v)
            except ValueError:
                pass
        fixed[k] = v
    return fixed


def run_tool(name: str, args: dict | None, allowed: frozenset[str] | None = None) -> str:
    """Execute one tool, audit it, and return text for the model. Errors become text, never exceptions.
    `allowed` is a hard allowlist for a restricted surface (voice = Tier 0 only): a tool outside it is
    refused here, whatever the model asked for and whatever the tool list it was shown."""
    args = args or {}
    tier = 2 if name == "quant_halt" else 0
    if name in SCHEDULED_ONLY or name not in server.SKILLS:
        audit_log("luna-agent", tier, name, args, outcome="refused: not a chat tool")
        return f"error: {name} is not available in chat"
    if allowed is not None and name not in allowed:
        audit_log("luna-agent", 3, name, args, outcome="refused: not allowed on this surface")
        return f"error: {name} is not allowed on this surface; ask in text"
    try:
        result = server.call(name, _coerce(name, args))
        audit_log("luna-agent", tier, name, args, outcome="ok")
        text = result if isinstance(result, str) else json.dumps(result, default=str)
    except Exception as e:  # noqa: BLE001
        audit_log("luna-agent", tier, name, args, outcome=f"{type(e).__name__}: {e}")
        text = f"error: {type(e).__name__}: {e}"
    return text[:TOOL_RESULT_CHARS]


# ---- backends -----------------------------------------------------------------

def _ollama_tools(only: list[str] | None = None) -> list[dict]:
    return [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                              "parameters": t["input_schema"]}} for t in tool_specs(only)]


def _ollama_chat(messages: list[dict], only: list[str] | None = None, allowed: frozenset[str] | None = None) -> str:
    """Native tool-calling loop against /api/chat. Raises on transport errors so chat() can fall back."""
    from ..core.llm import MIN_FREE_GB_FOR_MODEL, disk_free_gb
    free = disk_free_gb()
    if free < MIN_FREE_GB_FOR_MODEL:
        raise RuntimeError(f"low disk: {free:.1f} GB free; refusing to load the local model (need {MIN_FREE_GB_FOR_MODEL} GB)")
    tools = _ollama_tools(only)
    options = {"num_ctx": ENV.ollama_num_ctx, "num_predict": 500}   # a chat reply, not an essay; bounds CPU time
    for _ in range(MAX_TOOL_ROUNDS + 1):
        r = httpx.post(f"{ENV.ollama_url}/api/chat",
                       json={"model": ENV.ollama_model, "messages": messages, "tools": tools,
                             "stream": False, "options": options, "keep_alive": "30m"},
                       timeout=300)
        r.raise_for_status()
        msg = r.json().get("message", {})
        calls = msg.get("tool_calls") or []
        if not calls:
            return (msg.get("content") or "").strip() or "(no reply)"
        messages.append({"role": "assistant", "content": msg.get("content", ""), "tool_calls": calls})
        for c in calls:
            fn = c.get("function", {})
            messages.append({"role": "tool", "tool_name": fn.get("name", ""),
                             "content": run_tool(fn.get("name", ""), _parse_tool_args(fn.get("arguments")), allowed)})
    return "I hit the tool-call limit without a final answer. Ask again more narrowly."


def _claude_tools(only: list[str] | None = None) -> list[dict]:
    """Same specs as Ollama gets; a cache breakpoint on the last tool so the static prefix is reused."""
    tools = [dict(t) for t in tool_specs(only)]
    if tools:
        tools[-1]["cache_control"] = {"type": "ephemeral"}
    return tools


def _claude_chat(system: str, messages: list[dict], only: list[str] | None = None, allowed: frozenset[str] | None = None) -> str:
    """Claude Messages API with native tool use. Checked against the monthly cap before every call;
    the system prompt and tool list are cached so a turn costs the user text plus the reply."""
    import anthropic  # lazy; optional dependency
    ok, mtd, cap = llm.under_cap()
    if not ok:
        raise RuntimeError(f"API cap reached (${mtd:.2f} of ${cap:.0f} this month)")
    client = anthropic.Anthropic(api_key=ENV.anthropic_key)
    model = ENV.claude_chat_model
    sys_block = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
    tools = _claude_tools(only)
    for _ in range(MAX_TOOL_ROUNDS + 1):
        resp = client.messages.create(model=model, max_tokens=CLAUDE_MAX_TOKENS, system=sys_block,
                                      messages=messages, tools=tools)
        u = resp.usage
        llm._record(model, u.input_tokens, u.output_tokens, getattr(u, "cache_read_input_tokens", 0) or 0)
        uses = [b for b in resp.content if b.type == "tool_use"]
        if resp.stop_reason != "tool_use" or not uses:
            return "".join(b.text for b in resp.content if b.type == "text").strip() or "(no reply)"
        messages.append({"role": "assistant", "content": [b.model_dump() for b in resp.content]})
        messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": b.id, "content": run_tool(b.name, b.input, allowed)} for b in uses]})
    return "I hit the tool-call limit without a final answer. Ask again more narrowly."


def _fallback(text: str) -> str:
    """No model at all. Route the obvious asks by keyword; be honest about the rest."""
    from ..skills import brief, knowledge, where_are_we
    t = text.lower()
    if "brief" in t:
        return brief.daily_brief()
    if any(k in t for k in ("status", "where are we", "how are things", "health", "services")):
        return where_are_we.where_are_we()
    if any(k in t for k in ("kb", "notes", "knowledge", "search", "find")):
        hits = knowledge.search(text, k=3)
        if hits:
            return "\n\n".join(f"[{h['doc']}] {h['chunk'][:300]}" for h in hits)
    return OFFLINE_MSG


def _no_model(user_text: str, err: Exception) -> str:
    """The reply when neither backend answered. The low-disk refusal gets its own wording because it is
    not an outage: the model was deliberately not loaded."""
    log.warning(f"ollama backend unavailable: {err}")
    out = _fallback(user_text)
    if "low disk" in str(err) and out == OFFLINE_MSG:
        out = ("I'm not loading my local model right now: the laptop's drive is nearly full "
               "and that's what crashed it last time. Free up 10 GB on C: and I'm back.")
    return out


# ---- streaming backends -----------------------------------------------------------
# Same loops as _ollama_chat / _claude_chat, as generators: text deltas are yielded as they arrive,
# tool calls run between rounds through run_tool (so the allowlist and audit apply unchanged), and the
# full reply is the generator's return value.

def _status(text: str) -> dict:
    return {"type": "status", "text": text}


def _parse_tool_args(args) -> dict:
    if isinstance(args, str):
        try:
            return json.loads(args)
        except ValueError:
            return {}
    return args or {}


def _ollama_stream(messages: list[dict], only: list[str] | None = None, allowed: frozenset[str] | None = None):
    """/api/chat with "stream": true. NDJSON: content deltas per line; tool_calls arrive inline or on the
    final line. Both are handled: calls are collected across the whole stream and run once it closes."""
    from ..core.llm import MIN_FREE_GB_FOR_MODEL, disk_free_gb
    free = disk_free_gb()
    if free < MIN_FREE_GB_FOR_MODEL:
        raise RuntimeError(f"low disk: {free:.1f} GB free; refusing to load the local model (need {MIN_FREE_GB_FOR_MODEL} GB)")
    tools = _ollama_tools(only)
    options = {"num_ctx": ENV.ollama_num_ctx, "num_predict": 500}
    for _ in range(MAX_TOOL_ROUNDS + 1):
        text, calls = "", []
        with httpx.stream("POST", f"{ENV.ollama_url}/api/chat",
                          json={"model": ENV.ollama_model, "messages": messages, "tools": tools,
                                "stream": True, "options": options, "keep_alive": "30m"},
                          timeout=300) as r:
            r.raise_for_status()
            for line in r.iter_lines():
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                msg = obj.get("message") or {}
                piece = msg.get("content") or ""
                if piece:
                    text += piece
                    yield {"type": "delta", "text": piece}
                calls += msg.get("tool_calls") or []
                if obj.get("done"):
                    break
        if not calls:
            return text.strip() or "(no reply)"
        messages.append({"role": "assistant", "content": text, "tool_calls": calls})
        for c in calls:
            fn = c.get("function", {})
            name = fn.get("name", "")
            yield _status(f"calling {name}")
            messages.append({"role": "tool", "tool_name": name, "content": run_tool(name, _parse_tool_args(fn.get("arguments")), allowed)})
        yield _status("thinking")
    return "I hit the tool-call limit without a final answer. Ask again more narrowly."


def _claude_stream(system: str, messages: list[dict], only: list[str] | None = None, allowed: frozenset[str] | None = None):
    """client.messages.stream(): `text` events are yielded as deltas; tool_use blocks are read off the
    final message and executed, then the loop continues exactly as _claude_chat does."""
    import anthropic  # lazy; optional dependency
    ok, mtd, cap = llm.under_cap()
    if not ok:
        raise RuntimeError(f"API cap reached (${mtd:.2f} of ${cap:.0f} this month)")
    client = anthropic.Anthropic(api_key=ENV.anthropic_key)
    model = ENV.claude_chat_model
    sys_block = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
    tools = _claude_tools(only)
    for _ in range(MAX_TOOL_ROUNDS + 1):
        tin, tout, cached = 0, 0, 0
        with client.messages.stream(model=model, max_tokens=CLAUDE_MAX_TOKENS, system=sys_block,
                                    messages=messages, tools=tools) as stream:
            for ev in stream:
                et = getattr(ev, "type", "")
                if et == "text":
                    yield {"type": "delta", "text": ev.text}
                elif et == "message_start":
                    u = getattr(ev.message, "usage", None)
                    if u is not None:
                        tin = getattr(u, "input_tokens", 0) or 0
                        cached = getattr(u, "cache_read_input_tokens", 0) or 0
                elif et == "message_delta":
                    u = getattr(ev, "usage", None)
                    if u is not None:
                        tout = getattr(u, "output_tokens", tout) or tout
            resp = stream.get_final_message()
        u = getattr(resp, "usage", None)
        if u is not None:   # the final message carries the totals when the events did not
            tin = tin or getattr(u, "input_tokens", 0) or 0
            tout = tout or getattr(u, "output_tokens", 0) or 0
            cached = cached or getattr(u, "cache_read_input_tokens", 0) or 0
        llm._record(model, tin, tout, cached)
        uses = [b for b in resp.content if b.type == "tool_use"]
        if resp.stop_reason != "tool_use" or not uses:
            return "".join(b.text for b in resp.content if b.type == "text").strip() or "(no reply)"
        messages.append({"role": "assistant", "content": [b.model_dump() for b in resp.content]})
        results = []
        for b in uses:
            yield _status(f"calling {b.name}")
            results.append({"type": "tool_result", "tool_use_id": b.id, "content": run_tool(b.name, b.input, allowed)})
        messages.append({"role": "user", "content": results})
        yield _status("thinking")
    return "I hit the tool-call limit without a final answer. Ask again more narrowly."


# ---- the agent ----------------------------------------------------------------

class _Turn:
    """Everything a backend needs for one turn, built once by _prepare and shared by chat and chat_stream."""

    def __init__(self, user_text: str, system: str, turns: list[dict], allowed: frozenset[str] | None):
        self.user_text, self.system, self.turns, self.allowed = user_text, system, turns, allowed
        self.use_claude = ENV.chat_backend.lower() == "claude" and bool(ENV.anthropic_key)

    def claude_args(self) -> dict:
        # Claude gets every chat tool: the (tools, system) prefix is then identical on every
        # turn and the prompt cache hits, which is cheaper than a shorter list that changes.
        return {"only": sorted(self.allowed) if self.allowed is not None else None, "allowed": self.allowed}

    def ollama_args(self) -> dict:
        only = select_tools(self.user_text)
        if self.allowed is not None:
            only = [n for n in only if n in self.allowed]
        return {"only": only, "allowed": self.allowed}

    def ollama_messages(self) -> list[dict]:
        return [{"role": "system", "content": self.system}] + list(self.turns)


def _prepare(user_text: str, session_id: str, allowed: frozenset[str] | None) -> tuple[str | None, _Turn | None]:
    """(fixed_reply, None) when the guard answers without a model; else (None, turn)."""
    fixed = guard(user_text)
    if fixed:
        return fixed, None
    if allowed is not None:
        allowed = frozenset(allowed) - SCHEDULED_ONLY
    summary, recent = _history(session_id)
    system = system_prompt()
    # Per-turn facts ride on the latest user message only; history stays as the user typed it.
    ctx = turn_context(summary)
    forced = forced_lookup(user_text)
    if forced and allowed is not None and forced[0] not in allowed:
        forced = None
    if forced:
        ctx += f"\nTool result from {forced[0]} (use these figures, do not call it again):\n{forced[1][:TOOL_RESULT_CHARS]}"
    turns = recent + [{"role": "user", "content": f"[{ctx}]\n{user_text}"}]
    return None, _Turn(user_text, system, turns, allowed)


class Agent:
    """Stateless object; state lives in chat.sqlite so Telegram and the REPL share it."""

    def chat(self, user_text: str, session_id: str = "telegram", allowed_tools: frozenset[str] | None = None) -> str:
        """`allowed_tools` restricts a surface to a fixed tool set (voice passes its read-only list). The
        model is only shown those tools, and run_tool refuses anything else even if the model names it."""
        try:
            reply = self._chat(user_text, session_id, allowed_tools)
        except Exception as e:  # noqa: BLE001
            log.exception("agent failed")
            reply = f"That failed: {type(e).__name__}: {e}"
        _save(session_id, "user", user_text)
        _save(session_id, "assistant", reply)
        return reply

    def _chat(self, user_text: str, session_id: str, allowed: frozenset[str] | None = None) -> str:
        fixed, turn = _prepare(user_text, session_id, allowed)
        if fixed:
            return fixed
        if turn.use_claude:
            try:
                return _claude_chat(turn.system, list(turn.turns), **turn.claude_args())
            except Exception as e:  # noqa: BLE001
                log.warning(f"claude backend failed, trying ollama: {e}")
        try:
            return _ollama_chat(turn.ollama_messages(), **turn.ollama_args())
        except Exception as e:  # noqa: BLE001
            return _no_model(user_text, e)

    def chat_stream(self, user_text: str, session_id: str = "telegram", allowed_tools: frozenset[str] | None = None):
        """Generator twin of chat(): yields {"type": "status"|"delta"|"done", ...}. Same guard, same forced
        lookup, same allowlist, same fallback; history is saved once, at the end, exactly as chat() does.
        A backend that fails mid-stream falls through to the next one; the done event always carries the
        whole reply, so a consumer should replace what it showed with that text."""
        reply, route = None, "fallback"
        try:
            fixed, turn = _prepare(user_text, session_id, allowed_tools)
            if fixed:
                reply, route = fixed, "guard"
            else:
                yield _status("thinking")
                if turn.use_claude:
                    try:
                        reply = yield from _claude_stream(turn.system, list(turn.turns), **turn.claude_args())
                        route = "claude"
                    except Exception as e:  # noqa: BLE001
                        log.warning(f"claude backend failed, trying ollama: {e}")
                if reply is None:
                    try:
                        reply = yield from _ollama_stream(turn.ollama_messages(), **turn.ollama_args())
                        route = "ollama"
                    except Exception as e:  # noqa: BLE001
                        reply = _no_model(user_text, e)
        except Exception as e:  # noqa: BLE001
            log.exception("agent failed")
            reply = f"That failed: {type(e).__name__}: {e}"
        _save(session_id, "user", user_text)
        _save(session_id, "assistant", reply)
        yield {"type": "done", "reply": reply, "route": route}


def main() -> int:
    agent, session = Agent(), "cli"
    print(f"Luna ({ENV.ollama_model}). /reset clears memory, Ctrl-D quits.")
    while True:
        try:
            text = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not text:
            continue
        if text == "/reset":
            reset(session)
            print("luna> Memory cleared.")
            continue
        print("luna>", agent.chat(text, session_id=session))


if __name__ == "__main__":
    sys.exit(main())
