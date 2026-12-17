"""Email triage: read the inbox over IMAP, sort it, draft replies. Never sends.

Blueprint §15 "Email triage": needs-reply / FYI / junk, replies drafted in Andres's
voice. Reading is tier 0 and strictly read-only: the mailbox is opened with EXAMINE,
nothing is marked seen, moved, or deleted. Sending is tier 2 and is NOT built here;
a draft is a text file under data/email/drafts/ that Andres copies into his mail client.

Config (env, read lazily, never logged):
  IMAP_HOST, IMAP_USER, IMAP_PASSWORD (an app password), IMAP_FOLDER (default INBOX).
With no config every fetch returns [] and a one-line note; triage of fixtures still works.

Classification is rules first (deterministic, testable), then `llm.ask(tier="light")`
refines the ambiguous ones when a model is present. With the stub the rules stand.

Follow-ups (blueprint §15 "Follow-up tracker"): `email_followups` turns two kinds of silence into rows
in the follow-up tracker. (1) A needs_reply message in the cached triage older than N days: Andres owes
them. (2) A promise in his own Sent mail ("I'll send", "will follow up", "by Friday"): he owes it. Both
are deduped by uid in data/email/followups_seen.json so a nightly run never re-creates a row.

## Integration
Tool functions: email_triage(days=3), email_draft(uid, intent=""), email_senders(days=30), email_followups(days=3)
Scheduler jobs: email_triage at 06:40 daily (before the brief) and 16:00; cache feeds the brief's
  "Email:" line (read data/email/triage_latest.json; do not re-fetch).
  email_followups at 16:10 daily (after the afternoon triage; reads the cache, fetches Sent read-only).
Dashboard line: "Email: N need a reply, M fyi, K junk (as of HH:MM)".
TOOL_GROUPS: "email": (("email", "inbox", "mail", "reply", "draft a reply", "who emailed", "unread", "follow up",
                        "promised"),
                       ("email_triage", "email_draft", "email_senders", "email_followups"))
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path

from ..core import audit
from ..core.config import PATHS
from ..core.llm import ask
from ._common import utc_iso

SNIPPET_CHARS = 500
BUCKETS = ("needs_reply", "fyi", "junk")

# Andres's own addresses. Reply-to-me cues check these; set LUNA_EMAIL_ME to override.
_ME_HINTS = ("andres", "gonz8634", "agonzalez")

_JUNK_SUBJECT = re.compile(
    r"(you (have )?won|congratulations|claim your|act now|limited time|free gift|lottery|prize|"
    r"crypto|bitcoin|casino|viagra|weight loss|\$\$\$|100% free|risk[- ]free|urgent response|"
    r"wire transfer|inheritance|prince|verify your account|password expir)", re.I)
_JUNK_FROM = re.compile(r"(^|[.@-])(promo|promotions|deals|offers|marketing|sales)[.@-]", re.I)
_NOREPLY = re.compile(r"(no[-_.]?reply|do[-_.]?not[-_.]?reply|donotreply|notifications?|mailer-daemon|bounce)", re.I)
_RECEIPT = re.compile(r"(receipt|your order|order confirmation|invoice|payment (received|confirmation)|"
                      r"shipped|delivery|statement is ready|verification code|security alert)", re.I)
_QUESTION = re.compile(r"\?")
_ASK_CUES = re.compile(
    r"(can you|could you|would you|will you|please (send|reply|confirm|let me know|get back)|"
    r"let me know|get back to me|when (can|could|are) you|are you (free|available|interested)|"
    r"what do you think|thoughts\?|rsvp|confirm (your|that)|do you (want|have|know)|"
    r"need (your|an) (answer|reply|response)|by (friday|monday|tuesday|wednesday|thursday|tomorrow|end of))", re.I)


# ---- config -------------------------------------------------------------------------

def _config() -> dict | None:
    """IMAP settings or None. The password stays inside this dict and is never written anywhere."""
    host, user, pw = os.environ.get("IMAP_HOST", ""), os.environ.get("IMAP_USER", ""), os.environ.get("IMAP_PASSWORD", "")
    if not (host and user and pw):
        return None
    return {"host": host, "user": user, "password": pw, "folder": os.environ.get("IMAP_FOLDER", "INBOX") or "INBOX"}


def _dir(sub: str = "") -> Path:
    p = PATHS.data / "email" / sub if sub else PATHS.data / "email"
    p.mkdir(parents=True, exist_ok=True)
    return p


# ---- parsing ------------------------------------------------------------------------

def _decode_header(raw) -> str:
    from email.header import decode_header, make_header
    if raw is None:
        return ""
    try:
        return str(make_header(decode_header(str(raw)))).strip()
    except Exception:  # noqa: BLE001
        return str(raw).strip()


def _body_text(msg) -> tuple[str, bool]:
    """(plain text, has_attachments). Prefers text/plain; strips tags from HTML-only mail."""
    has_att = False
    plain, html_ = [], []
    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        ctype = part.get_content_type()
        disp = str(part.get("Content-Disposition", "") or "")
        if "attachment" in disp.lower() or part.get_filename():
            has_att = True
            continue
        if ctype not in ("text/plain", "text/html"):
            continue
        try:
            payload = part.get_payload(decode=True)
            text = payload.decode(part.get_content_charset() or "utf-8", errors="replace") if payload else ""
        except Exception:  # noqa: BLE001
            text = ""
        (plain if ctype == "text/plain" else html_).append(text)
    text = "\n".join(plain) if plain else re.sub(r"<[^>]+>", " ", "\n".join(html_))
    # Quoted history and signatures are noise for triage; keep what the sender actually wrote.
    text = re.split(r"\n(On .{0,80}wrote:|-{2,}\s*\n|_{5,}|From: )", text, maxsplit=1)[0]
    return re.sub(r"\s+", " ", text).strip(), has_att


def parse_message(raw: bytes, uid: str = "") -> dict:
    """One raw RFC822 message → the plain dict every other function consumes. Same path for IMAP and fixtures."""
    import email
    from email import policy
    msg = email.message_from_bytes(raw, policy=policy.default)
    text, has_att = _body_text(msg)
    try:
        dt = parsedate_to_datetime(msg.get("Date", "") or "")
        date_iso = dt.astimezone(timezone.utc).isoformat(timespec="seconds") if dt else ""
    except Exception:  # noqa: BLE001
        date_iso = ""
    return {
        "uid": str(uid or msg.get("Message-ID", "") or "").strip("<>"),
        "from": _decode_header(msg.get("From")),
        "to": _decode_header(msg.get("To")),
        "subject": _decode_header(msg.get("Subject")),
        "date": date_iso,
        "snippet": text[:SNIPPET_CHARS],
        "has_attachments": has_att,
        # Headers the rules need. Only presence matters; values are not kept.
        "list_unsubscribe": bool(msg.get("List-Unsubscribe")),
        "precedence": str(msg.get("Precedence", "") or "").lower(),
        "auto_submitted": str(msg.get("Auto-Submitted", "") or "").lower(),
    }


# ---- IMAP (read-only) ---------------------------------------------------------------

def fetch_recent(days: int = 3, limit: int = 50, folder: str = "") -> list[dict]:
    """Messages from the last `days` days, newest first, read-only. [] with no IMAP config or on any error.
    `folder` overrides the configured one (e.g. "Sent"); the mailbox is still opened read-only."""
    cfg = _config()
    if cfg is None:
        return []
    if folder:
        cfg = {**cfg, "folder": folder}
    import imaplib
    since = (datetime.now(timezone.utc) - timedelta(days=int(days))).strftime("%d-%b-%Y")
    out: list[dict] = []
    try:
        con = imaplib.IMAP4_SSL(cfg["host"])
        try:
            con.login(cfg["user"], cfg["password"])
            # EXAMINE = read-only select. Nothing in this function can change a flag.
            con.select(cfg["folder"], readonly=True)
            ok, data = con.uid("search", None, f"(SINCE {since})")
            uids = (data[0].split() if ok == "OK" and data and data[0] else [])[-int(limit):]
            for uid in reversed(uids):
                # BODY.PEEK keeps \Seen untouched; a plain BODY[] fetch would mark it read.
                ok, parts = con.uid("fetch", uid, "(BODY.PEEK[])")
                raw = next((p[1] for p in parts if isinstance(p, tuple) and len(p) > 1), None) if ok == "OK" else None
                if raw:
                    out.append(parse_message(raw, uid=uid.decode() if isinstance(uid, bytes) else str(uid)))
        finally:
            try:
                con.logout()
            except Exception:  # noqa: BLE001
                pass
    except Exception as e:  # noqa: BLE001
        audit.log("email", 0, "fetch_recent", {"error": type(e).__name__}, outcome="failed")
        _LAST_ERROR["error"] = f"IMAP fetch failed: {type(e).__name__}"   # never the message: it can carry the host or user
        return []
    _LAST_ERROR["error"] = ""
    return out


_LAST_ERROR: dict[str, str] = {"error": ""}


def fetch_note() -> str:
    return "" if _config() else "IMAP not configured: set IMAP_HOST, IMAP_USER, IMAP_PASSWORD (app password)."


# ---- triage -------------------------------------------------------------------------

def _is_me(addr: str) -> bool:
    me = os.environ.get("LUNA_EMAIL_ME", "").lower() or os.environ.get("IMAP_USER", "").lower()
    a = addr.lower()
    return bool(me and me in a) or any(h in a for h in _ME_HINTS)


def classify_rules(m: dict) -> tuple[str, str] | None:
    """Deterministic bucket, or None when the rules cannot say. Order matters: junk before noise before asks."""
    frm, subj, body = m.get("from", ""), m.get("subject", ""), m.get("snippet", "")
    _, from_addr = parseaddr(frm)
    text = f"{subj} {body}"
    spammy = bool(_JUNK_SUBJECT.search(subj) or _JUNK_SUBJECT.search(body))
    second = bool(m.get("list_unsubscribe") or _NOREPLY.search(from_addr) or _JUNK_FROM.search(from_addr)
                  or not _is_me(m.get("to", "")))
    # One spam word is not enough for mail sent to Andres by name: "Congratulations on the fellowship"
    # from a professor is a reply he owes. Junk needs the pattern plus a bulk/no-reply/not-to-me signal.
    if spammy and second:
        return "junk", "spam pattern plus bulk or anonymous sender"
    if _JUNK_FROM.search(from_addr) and m.get("list_unsubscribe"):
        return "junk", "marketing sender with unsubscribe link"
    if _NOREPLY.search(from_addr):
        return "fyi", "no-reply sender"
    if m.get("auto_submitted") and m["auto_submitted"] != "no":
        return "fyi", "auto-generated message"
    if m.get("list_unsubscribe") or m.get("precedence") in ("bulk", "list"):
        return "fyi", "newsletter or list mail"
    if _RECEIPT.search(subj):
        return "fyi", "receipt or notification"
    if _ASK_CUES.search(text):
        return "needs_reply", "asks you for something"
    if _QUESTION.search(body) and _is_me(m.get("to", "")):
        return "needs_reply", "direct question to you"
    return None


def _llm_refine(m: dict) -> tuple[str, str] | None:
    """Ask the light model for the ambiguous ones. Any answer that is not one of the buckets is ignored."""
    prompt = (f"Sort this email for Andres into exactly one bucket: needs_reply, fyi, junk.\n"
              f"From: {m.get('from','')}\nSubject: {m.get('subject','')}\nBody: {m.get('snippet','')[:400]}\n"
              f"Answer as 'bucket: reason' on one line.")
    r = ask(prompt, system="You sort email. One line. No preamble.", tier="light")
    if r.get("route") == "stub":
        return None
    line = r.get("text", "").strip().splitlines()[0] if r.get("text", "").strip() else ""
    mm = re.match(r"\s*(needs_reply|fyi|junk)\s*[:\-]?\s*(.*)", line, re.I)
    if not mm:
        return None
    return mm.group(1).lower(), (mm.group(2).strip() or "model call")[:80]


def triage(messages: list[dict]) -> list[dict]:
    """Attach bucket + reason to each message. Rules decide; the model only breaks ties."""
    out = []
    for m in messages:
        verdict = classify_rules(m)
        if verdict is None:
            verdict = _llm_refine(m)
        if verdict is None:
            # Unknown but personal mail is worth a look; unknown bulk-looking mail is not.
            verdict = ("needs_reply", "personal mail, unclassified") if _is_me(m.get("to", "")) else ("fyi", "unclassified")
        d = dict(m)
        d["bucket"], d["reason"] = verdict
        out.append(d)
    return out


def _public(m: dict) -> dict:
    """Drop the header flags before caching; they are triage inputs, not something to show."""
    return {k: v for k, v in m.items() if k not in ("list_unsubscribe", "precedence", "auto_submitted")}


# ---- tools ---------------------------------------------------------------------------

def email_triage(days: int = 3) -> dict:
    """Sort the last N days of inbox into needs_reply / fyi / junk with a reason each. Read-only; cached to data/email/triage_latest.json."""
    msgs = fetch_recent(days=int(days))
    sorted_msgs = triage(msgs)
    counts = {b: sum(1 for m in sorted_msgs if m["bucket"] == b) for b in BUCKETS}
    needs = [m for m in sorted_msgs if m["bucket"] == "needs_reply"]
    result = {
        "as_of": utc_iso(), "days": int(days), "fetched": len(msgs), "counts": counts,
        "needs_reply": [{"uid": m["uid"], "from": m["from"], "subject": m["subject"], "date": m["date"], "reason": m["reason"]}
                        for m in needs[:10]],
        "note": fetch_note() or _LAST_ERROR["error"],
        "error": _LAST_ERROR["error"] or None,
    }
    (_dir() / "triage_latest.json").write_text(json.dumps({**result, "messages": [_public(m) for m in sorted_msgs]}, indent=1))
    return result


def _cached_message(uid: str) -> dict | None:
    p = _dir() / "triage_latest.json"
    if not p.exists():
        return None
    try:
        for m in json.loads(p.read_text()).get("messages", []):
            if str(m.get("uid")) == str(uid):
                return m
    except (OSError, json.JSONDecodeError):
        pass
    return None


def _template_reply(m: dict, intent: str) -> str:
    name = parseaddr(m.get("from", ""))[0].split()[0] if parseaddr(m.get("from", ""))[0] else ""
    greet = f"Hi {name}," if name else "Hi,"
    body = intent.strip() or "Got it. I'll get back to you with details shortly."
    return f"{greet}\n\n{body}\n\nThanks,\nAndres"


def draft_reply(m: dict, intent: str = "") -> dict:
    """Draft text for one message dict. Heavy model when present, template otherwise."""
    system = ("Write an email reply as Andres, a finance student. Short sentences. Direct. No filler, no "
              "'I hope this finds you well', no corporate phrasing. Sign off 'Andres'. Output only the reply body.")
    prompt = (f"Reply to this email.\nFrom: {m.get('from','')}\nSubject: {m.get('subject','')}\n"
              f"Body: {m.get('snippet','')}\n" + (f"What Andres wants to say: {intent}\n" if intent else ""))
    r = ask(prompt, system=system, tier="heavy")
    if r.get("route") == "stub":
        return {"text": _template_reply(m, intent), "route": "template"}
    return {"text": r["text"].strip(), "route": r["route"]}


def email_draft(uid: str, intent: str = "") -> dict:
    """Draft a reply to a triaged message (by uid) in Andres's voice and save it to data/email/drafts/<uid>.txt. Drafts only: sending is Tier 2 and is not built."""
    m = _cached_message(uid)
    if m is None:
        return {"error": f"uid {uid} not in the last triage; run email_triage first"}
    d = draft_reply(m, intent)
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(uid))[:80]
    path = _dir("drafts") / f"{safe}.txt"
    subject = m.get("subject", "")
    header = f"To: {m.get('from','')}\nSubject: {'Re: ' if not subject.lower().startswith('re:') else ''}{subject}\n\n"
    path.write_text(header + d["text"])
    audit.log("email", 1, "email_draft", {"uid": uid, "to": m.get("from", ""), "route": d["route"]})
    return {"uid": uid, "to": m.get("from", ""), "subject": subject, "draft": d["text"], "route": d["route"],
            "path": str(path), "sent": False, "note": "Draft only. Sending is not built; copy it into your mail client."}


# ---- follow-ups -----------------------------------------------------------------------

# Things Andres writes when he owes someone a next step. Scanned in his own Sent mail only.
_PROMISE = re.compile(
    r"(I'?ll send|I will send|I'?ll get back|I will get back|will follow up|I'?ll follow up|"
    r"I'?ll (?:have|get) (?:it|that|this|those) (?:to you|over|done)|"
    r"by (monday|tuesday|wednesday|thursday|friday|saturday|sunday|tomorrow|next week|end of (?:the )?(?:day|week)))", re.I)
SENT_FOLDERS = ("Sent", "[Gmail]/Sent Mail", "Sent Items", "INBOX.Sent")


def _seen_path() -> Path:
    return _dir() / "followups_seen.json"


def _load_seen() -> dict:
    p = _seen_path()
    if not p.exists():
        return {}
    try:
        d = json.loads(p.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _age_days(date_iso: str) -> float | None:
    try:
        dt = datetime.fromisoformat(date_iso)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() / 86400


def _cached_needs_reply() -> list[dict]:
    p = _dir() / "triage_latest.json"
    if not p.exists():
        return []
    try:
        msgs = json.loads(p.read_text()).get("messages", [])
    except (OSError, json.JSONDecodeError):
        return []
    return [m for m in msgs if m.get("bucket") == "needs_reply"]


def promises_in(msgs: list[dict]) -> list[dict]:
    """Sent messages that contain a promise → [{uid, to, subject, promise, date}]. Pure; no IMAP."""
    out = []
    for m in msgs:
        mm = _PROMISE.search(m.get("snippet", ""))
        if not mm:
            continue
        # The sentence around the match is the "what"; the whole snippet is too much for a tracker row.
        snip = m.get("snippet", "")
        start = max(snip.rfind(".", 0, mm.start()) + 1, 0)
        end = snip.find(".", mm.end())
        sentence = snip[start:end if end > 0 else len(snip)].strip()
        out.append({"uid": str(m.get("uid", "")), "to": m.get("to", ""), "subject": m.get("subject", ""),
                    "promise": sentence[:140], "date": m.get("date", "")})
    return out


def fetch_sent(days: int = 7, limit: int = 100) -> list[dict]:
    """Andres's own recent mail from the first Sent folder that answers. [] with no config."""
    if _config() is None:
        return []
    for folder in (os.environ.get("IMAP_SENT_FOLDER", ""),) + SENT_FOLDERS:
        if not folder:
            continue
        msgs = fetch_recent(days=days, limit=limit, folder=folder)
        if msgs or not _LAST_ERROR["error"]:
            return msgs
    return []


def email_followups(days: int = 3) -> dict:
    """Create follow-ups from mail: needs_reply messages older than N days in the last triage cache (no re-fetch), and promises in Andres's own Sent mail ("I'll send", "will follow up", "by Friday"). Deduped by uid; nothing is sent."""
    from . import followups as fu
    seen = _load_seen()
    created, skipped = [], 0
    n = int(days)
    for m in _cached_needs_reply():
        uid = f"inbox:{m.get('uid', '')}"
        age = _age_days(m.get("date", ""))
        if age is None or age < n:
            continue
        if uid in seen:
            skipped += 1
            continue
        who = parseaddr(m.get("from", ""))[0] or parseaddr(m.get("from", ""))[1] or "?"
        row = fu.add_followup(who, f"reply: {m.get('subject', '') or '(no subject)'} (waiting {int(age)}d)", nudge_after_days=1)
        seen[uid] = {"followup_id": row["id"], "created": utc_iso(), "kind": "needs_reply"}
        created.append({**row, "kind": "needs_reply", "uid": m.get("uid", "")})
    promises = promises_in(fetch_sent())
    for p in promises:
        uid = f"sent:{p['uid']}"
        if uid in seen:
            skipped += 1
            continue
        who = parseaddr(p["to"])[0] or parseaddr(p["to"])[1] or "?"
        row = fu.add_followup(who, f"promised: {p['promise']}" + (f" (re: {p['subject']})" if p["subject"] else ""),
                              nudge_after_days=n)
        seen[uid] = {"followup_id": row["id"], "created": utc_iso(), "kind": "promise"}
        created.append({**row, "kind": "promise", "uid": p["uid"]})
    if created:
        _seen_path().write_text(json.dumps(seen, indent=1))
        audit.log("email", 1, "email_followups", {"created": len(created), "skipped": skipped})
    return {"days": n, "created": len(created), "skipped_seen": skipped, "followups": created,
            "counts": {"needs_reply": sum(1 for c in created if c["kind"] == "needs_reply"),
                       "promises": sum(1 for c in created if c["kind"] == "promise")},
            "note": fetch_note() or _LAST_ERROR["error"]}


def email_senders(days: int = 30) -> dict:
    """Who emails most over the last N days: [{sender, count, last}] for the follow-up tracker. Read-only."""
    msgs = fetch_recent(days=int(days), limit=500)
    return senders_from(msgs, days=int(days))


def senders_from(msgs: list[dict], days: int = 30) -> dict:
    tally: dict[str, dict] = {}
    for m in msgs:
        name, addr = parseaddr(m.get("from", ""))
        key = (addr or name or "?").lower()
        t = tally.setdefault(key, {"sender": name or addr, "address": addr, "count": 0, "last": ""})
        t["count"] += 1
        t["last"] = max(t["last"], m.get("date", ""))
    rows = sorted(tally.values(), key=lambda r: (-r["count"], r["sender"]))
    return {"days": days, "fetched": len(msgs), "senders": rows[:25], "note": fetch_note()}
