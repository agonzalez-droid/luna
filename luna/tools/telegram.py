"""Telegram channel: long polling over httpx, one allowlisted user, no framework.

  python -m luna.tools.telegram

Anyone who is not ENV.telegram_user_id is ignored silently and logged. The
bot relays; it holds no service credentials beyond its own token. `send()` is
importable so the scheduler can push the brief and alerts.
"""
from __future__ import annotations

import sys
import time

import httpx

from ..core.config import ENV
from ..core.llm import ask
from ..core.logging import Health, get_logger
from ..skills import brief, gate, journal, knowledge, overnight, registry_skill, research, where_are_we
from ..skills import backup, bills, calendar, deals, email, training, upkeep
from . import server as tools

log = get_logger("telegram")
API = "https://api.telegram.org/bot{token}/{method}"
MAX_LEN = 4000

HELP = """Just type to chat. Luna can read her data and explain; she cannot trade.
Commands:
/brief  /status  /pending  /reset
/journal <project> <text>
/hyp <name> | <claim> [| horizon_days]
/ask <question>   /memo <question>   /kb <query>
/queue <task>     /halt <reason>
/plan [day]  /week  /email  /bills  /upkeep  /backup
/miles <vehicle> <odometer>   /log <workout>   /ate <meal>   /training
/deal flip <purchase> <rehab> <arv>   /deal rental <purchase> <rent>
yes <id>  confirms a pending action"""

_agent = None


def _default_agent():
    """Built on first use so importing this module never touches chat.sqlite or the tool registry."""
    global _agent
    if _agent is None:
        from .agent import Agent
        _agent = Agent()
    return _agent


def send(text: str, chat_id: str | None = None) -> bool:
    """Push a message to the allowlisted user. Returns False (and logs) if the token or network is missing."""
    token, chat = ENV.telegram_token, chat_id or ENV.telegram_user_id
    if not token or not chat:
        log.warning("telegram send skipped: token or user id not set")
        return False
    ok = True
    for i in range(0, max(len(text), 1), MAX_LEN):
        try:
            r = httpx.post(API.format(token=token, method="sendMessage"),
                           json={"chat_id": chat, "text": text[i:i + MAX_LEN]}, timeout=15)
            ok &= r.status_code == 200
        except Exception as e:  # noqa: BLE001
            log.warning(f"telegram send failed: {e}")
            ok = False
    return ok


def _fmt(obj) -> str:
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        return "\n".join(f"{k}: {v}" for k, v in obj.items())
    if isinstance(obj, list):
        return "\n".join(_fmt(x) if isinstance(x, str) else str(x) for x in obj) or "(none)"
    return str(obj)


def handle_command(text: str, user_id: str, agent=None, chat_id: str = "", session: str | None = None) -> str:
    """Map one message from the allowlisted user to a reply. Pure function; no network of its own.

    Slash commands and "yes <id>" are handled here. Anything else is conversation and goes to the
    agent (injectable for tests; the real one is built lazily)."""
    text = text.strip()
    cmd, _, rest = text.partition(" ")
    cmd = cmd.lower().split("@")[0]
    rest = rest.strip()
    session = session or f"tg:{chat_id or user_id}"
    if cmd in ("/start", "/help"):
        return HELP
    if cmd == "/reset":
        from .agent import reset
        reset(session)
        return "Memory cleared."
    if cmd == "/brief":
        return brief.daily_brief()
    if cmd == "/status":
        return where_are_we.where_are_we()
    if cmd == "/pending":
        p = gate.pending()
        return "\n".join(f"{x['id']}: {x['action']} {x['detail']} (until {x['expires'][11:16]}Z)" for x in p) or "Nothing pending."
    if cmd == "/journal":
        project, _, body = rest.partition(" ")
        if not project or not body:
            return "Usage: /journal <project> <text>"
        journal.write_journal(project, body)
        return f"Logged to {project}."
    if cmd == "/hyp":
        parts = [p.strip() for p in rest.split("|")]
        if len(parts) < 2 or not parts[0] or not parts[1]:
            return "Usage: /hyp <name> | <claim> [| horizon_days]"
        horizon = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 90
        h = registry_skill.log_hypothesis(parts[0], parts[1], horizon)
        return f"Hypothesis #{h['id']} '{h['name']}' registered. OOS window {h['oos_start']} to {h['oos_end']}."
    if cmd == "/ask":
        r = ask(rest or "Say hello.", tier="light")
        return f"{r['text']}\n({r['route']})"
    if cmd == "/memo":
        if not rest:
            return "Usage: /memo <question>"
        r = research.research_memo(rest)
        return f"{r['text'][:3500]}\n\nSaved: {r['path']}"
    if cmd == "/kb":
        hits = knowledge.search(rest, k=3)
        return "\n\n".join(f"[{h['doc']}] {h['chunk'][:300]}" for h in hits) or "No hits. Try /kb after indexing."
    if cmd == "/queue":
        if not rest:
            return "Usage: /queue <task>"
        t = overnight.queue_task(rest)
        return f"Queued #{t['id']} -> {t['route']}. Runs at 02:00."
    # ---- desks (2026-10-29): one command each, all read-only except /log and /deal (Tier 1, Luna's own files)
    if cmd == "/plan":
        d = calendar.day_plan(rest or "today")
        if d.get("error"):
            return d["error"]
        ev = "\n".join(f"  {e.get('start', '')[-5:] if e.get('start') else 'all day'}  {e.get('title', '')}" for e in d["events"]) or "  nothing scheduled"
        due = "\n".join(f"  DUE {x['title']}" for x in d.get("deadlines_due", []))
        flags = ""
        if d.get("collisions"):
            flags += f"\nCollisions: {len(d['collisions'])}"
        if d.get("travel_flags"):
            flags += f"\nTight travel gaps: {len(d['travel_flags'])}"
        return f"{d['weekday']} {d['day']}\n{ev}" + (f"\n{due}" if due else "") + flags
    if cmd == "/week":
        w = calendar.week_ahead(7)
        lines = []
        for d in w.get("days", []):
            if d.get("events") or d.get("deadlines_due"):
                lines.append(f"{d.get('weekday', '')[:3]} {d.get('day', '')}")
                lines += [f"  {e.get('start', '')[-5:] if e.get('start') else 'all day'}  {e.get('title', '')}" for e in d["events"]]
                lines += [f"  DUE {x['title']}" for x in d.get("deadlines_due", [])]
        return "\n".join(lines[:40]) or "Nothing in the next 7 days."
    if cmd == "/bills":
        return bills.bills_summary()
    if cmd == "/upkeep":
        return upkeep.upkeep_summary()
    if cmd == "/miles":
        parts = rest.split()
        if len(parts) < 2 or not parts[-1].replace(",", "").isdigit():
            return "Usage: /miles <vehicle> <odometer>"
        r = upkeep.log_mileage(" ".join(parts[:-1]), int(parts[-1].replace(",", "")))
        return _fmt(r)
    if cmd == "/log":
        if not rest:
            return "Usage: /log <workout text, e.g. bench 3x5 185, ran 2 miles 16:30>"
        r = training.log_workout(rest)
        return f"Logged {', '.join(r.get('exercises', [])) or 'nothing parsed'}; {r.get('sets', 0)} sets." + (f" Unparsed: {r['unparsed']}" if r.get("unparsed") else "")
    if cmd == "/ate":
        if not rest:
            return "Usage: /ate <what you ate>"
        training.log_meal(rest)
        return "Logged."
    if cmd == "/training":
        return training.training_summary()
    if cmd == "/email":
        t = email.email_triage(3)
        c = t.get("counts", {})
        top = "\n".join(f"  {m['from'][:40]}: {m['subject'][:50]}" for m in t.get("needs_reply", [])[:5])
        return (t.get("note") or f"{c.get('needs_reply', 0)} need a reply, {c.get('fyi', 0)} fyi, {c.get('junk', 0)} junk") + ("\n" + top if top else "")
    if cmd == "/deal":
        # /deal flip <purchase> <rehab> <arv>   |   /deal rental <purchase> <rent> [rehab]
        p = rest.split()
        try:
            if p and p[0] == "flip" and len(p) >= 4:
                r = deals.deal_screen("flip", float(p[1]), arv=float(p[3]), rehab=float(p[2]))
            elif p and p[0] == "rental" and len(p) >= 3:
                r = deals.deal_screen("rental", float(p[1]), rent=float(p[2]), rehab=float(p[3]) if len(p) > 3 else 0)
            else:
                return "Usage: /deal flip <purchase> <rehab> <arv>  or  /deal rental <purchase> <rent> [rehab]"
        except ValueError:
            return "Numbers only, no $ or commas."
        if r.get("error"):
            return f"Deal service: {r['error']}"
        return deals.deal_memo(r.get("id") or r.get("deal_id", ""))
    if cmd == "/backup":
        return backup.backup_status()["note"]
    if cmd == "/halt":
        r = tools.quant_halt(rest or f"halt requested via telegram by {user_id}")
        return "HALT sent.\n" + _fmt(r)
    if cmd == "yes" and rest:
        ok = gate.confirm(rest.split()[0], user_id)
        return f"Confirmed {rest.split()[0]}." if ok else f"Not confirmed: {rest.split()[0]} unknown, expired, or not yours."
    if cmd.startswith("/"):
        return "Not a command I know. /help lists them."
    return (agent or _default_agent()).chat(text, session_id=session)


def handle_update(update: dict, agent=None) -> str | None:
    """One Telegram update -> reply text, or None when it should be ignored (wrong user, no text)."""
    msg = update.get("message") or update.get("edited_message") or {}
    text = msg.get("text")
    from_id = str((msg.get("from") or {}).get("id", ""))
    if not text:
        return None
    if not ENV.telegram_user_id or from_id != ENV.telegram_user_id:
        log.warning(f"ignored message from non-allowlisted user {from_id}")
        return None
    try:
        return handle_command(text, from_id, agent=agent, chat_id=str((msg.get("chat") or {}).get("id", "")))
    except Exception as e:  # noqa: BLE001
        log.exception("command failed")
        return f"That failed: {type(e).__name__}: {e}"


def main() -> int:
    token = ENV.telegram_token
    if not token:
        print("TELEGRAM_BOT_TOKEN is empty. Set it (and TELEGRAM_ALLOWED_USER_ID) in the environment to run the bot.")
        return 0
    if not ENV.telegram_user_id:
        print("TELEGRAM_ALLOWED_USER_ID is empty. Refusing to run a bot that answers everyone.")
        return 1
    health = Health("telegram")
    offset = 0
    log.info("telegram bot polling")
    while True:
        try:
            r = httpx.get(API.format(token=token, method="getUpdates"),
                          params={"offset": offset, "timeout": 30}, timeout=40)
            for upd in r.json().get("result", []):
                offset = upd["update_id"] + 1
                reply = handle_update(upd)
                if reply:
                    msg = upd.get("message") or upd.get("edited_message") or {}
                    send(reply, chat_id=str(msg.get("chat", {}).get("id", ENV.telegram_user_id)))
            health.ok()
        except KeyboardInterrupt:
            return 0
        except Exception as e:  # noqa: BLE001
            log.warning(f"poll error: {e}")
            health.fail(str(e))
            time.sleep(5)


if __name__ == "__main__":
    sys.exit(main())
