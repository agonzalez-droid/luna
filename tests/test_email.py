"""Email triage tests. Offline: fixtures are parsed through the same parse_message path IMAP uses.

No IMAP env is set, so fetch_recent returns [] and the LLM falls through to the stub,
which triage treats as "no opinion". Every bucket decision below comes from the rules.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from luna.core import audit
from luna.core.config import PATHS
from luna.skills import email as em

FIX = Path(__file__).parent / "fixtures" / "email"


def _load() -> list[dict]:
    return [em.parse_message(p.read_bytes(), uid=p.stem.split("_")[0]) for p in sorted(FIX.glob("*.eml"))]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in ("IMAP_HOST", "IMAP_USER", "IMAP_PASSWORD", "IMAP_FOLDER", "LUNA_EMAIL_ME"):
        monkeypatch.delenv(k, raising=False)
    PATHS.ensure()
    yield


def test_fixtures_parse_to_plain_dicts():
    msgs = _load()
    assert len(msgs) == 6
    prof = msgs[0]
    assert prof["uid"] == "01" and "jking@benedictine.edu" in prof["from"] and "Dr. King" in prof["from"]
    assert prof["subject"].startswith("Problem set 4") and prof["date"].startswith("2026-10-27T19:12")
    assert "terminal growth rate" in prof["snippet"] and len(prof["snippet"]) <= em.SNIPPET_CHARS
    assert prof["has_attachments"] is False and prof["list_unsubscribe"] is False
    news = msgs[1]
    assert news["list_unsubscribe"] is True and news["precedence"] == "bulk" and "Fed held" in news["snippet"]
    assert msgs[4]["has_attachments"] is True              # recruiter PDF
    assert set(msgs[0]) >= {"uid", "from", "to", "subject", "date", "snippet", "has_attachments"}


def test_parse_html_only_and_bad_date():
    raw = b"From: a@b.c\nTo: me@x.y\nSubject: hi\nDate: not a date\nContent-Type: text/html\n\n<p>Hello <b>there</b></p>"
    m = em.parse_message(raw, uid="x")
    assert m["snippet"] == "Hello there" and m["date"] == "" and m["uid"] == "x"


def test_rules_bucket_every_fixture():
    got = {m["uid"]: (m["bucket"], m["reason"]) for m in em.triage(_load())}
    assert got["01"][0] == "needs_reply"          # professor asks a question
    assert got["02"] == ("fyi", "newsletter or list mail")
    assert got["03"] == ("fyi", "no-reply sender")
    assert got["04"][0] == "needs_reply"          # friend: "You in? Let me know by Friday"
    assert got["05"][0] == "needs_reply"          # recruiter: "Would you be available"
    assert got["06"][0] == "junk"
    assert all(r for _, r in got.values())


def test_rules_return_none_for_ambiguous_and_triage_falls_back():
    m = {"uid": "z", "from": "Someone <someone@example.com>", "to": "gonz8634@ravens.benedictine.edu",
         "subject": "notes from today", "date": "", "snippet": "Attached the notes from class.", "has_attachments": True,
         "list_unsubscribe": False, "precedence": "", "auto_submitted": ""}
    assert em.classify_rules(m) is None
    out = em.triage([m])[0]
    assert out["bucket"] == "needs_reply" and "unclassified" in out["reason"]
    m2 = dict(m, to="someone-else@example.com")
    assert em.triage([m2])[0]["bucket"] == "fyi"


def test_llm_refine_accepts_only_bucket_lines(monkeypatch):
    m = {"from": "x@y.z", "to": "", "subject": "s", "snippet": "b"}
    monkeypatch.setattr(em, "ask", lambda *a, **k: {"text": "junk: looks like spam", "route": "ollama"})
    assert em._llm_refine(m) == ("junk", "looks like spam")
    monkeypatch.setattr(em, "ask", lambda *a, **k: {"text": "I am not sure", "route": "ollama"})
    assert em._llm_refine(m) is None
    monkeypatch.setattr(em, "ask", lambda *a, **k: {"text": "[no model available] ...", "route": "stub"})
    assert em._llm_refine(m) is None


def test_fetch_without_config_is_empty_with_note():
    assert em.fetch_recent() == []
    assert "IMAP not configured" in em.fetch_note()
    r = em.email_triage(days=3)
    assert r["fetched"] == 0 and r["counts"] == {"needs_reply": 0, "fyi": 0, "junk": 0} and "IMAP" in r["note"]
    assert (PATHS.data / "email" / "triage_latest.json").exists()


def test_fetch_with_config_but_unreachable_host_fails_closed(monkeypatch):
    monkeypatch.setenv("IMAP_HOST", "127.0.0.1")   # nothing listens on 993 in tests
    monkeypatch.setenv("IMAP_USER", "u@example.com")
    monkeypatch.setenv("IMAP_PASSWORD", "app-password-secret")
    import socket
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(OSError("refused")))
    assert em.fetch_recent(days=1) == []
    assert em.fetch_note() == ""
    rows = audit.recent(5)
    assert any(r["action"] == "fetch_recent" and r["outcome"] == "failed" for r in rows)
    assert not any("app-password-secret" in json.dumps(r) for r in rows)


def test_email_triage_counts_and_cache(monkeypatch):
    monkeypatch.setattr(em, "fetch_recent", lambda days=3, limit=50: _load())
    r = em.email_triage(days=3)
    assert r["fetched"] == 6 and r["counts"] == {"needs_reply": 3, "fyi": 2, "junk": 1}
    assert {x["uid"] for x in r["needs_reply"]} == {"01", "04", "05"}
    cache = json.loads((PATHS.data / "email" / "triage_latest.json").read_text())
    assert len(cache["messages"]) == 6 and "list_unsubscribe" not in cache["messages"][0]


def test_email_draft_template_never_sends(monkeypatch):
    monkeypatch.setattr(em, "fetch_recent", lambda days=3, limit=50: _load())
    em.email_triage()
    r = em.email_draft("01", intent="I used 4.5% because of the sector's reinvestment rate; I will revise to 3.5%.")
    assert r["sent"] is False and r["route"] == "template" and "4.5%" in r["draft"]
    assert r["draft"].startswith("Hi Dr.") and r["draft"].rstrip().endswith("Andres")
    p = Path(r["path"])
    assert p.exists() and p.read_text().startswith("To: ") and "Subject: Re: Problem set 4" in p.read_text()
    assert audit.recent(1)[0]["action"] == "email_draft"
    assert "error" in em.email_draft("nope")
    # a model answer is used verbatim
    monkeypatch.setattr(em, "ask", lambda *a, **k: {"text": "Will do.\n\nAndres", "route": "claude"})
    r2 = em.email_draft("04")
    assert r2["route"] == "claude" and r2["draft"] == "Will do.\n\nAndres"


def test_email_senders_tally(monkeypatch):
    msgs = _load() + [dict(_load()[0], uid="07", date="2026-10-28T00:00:00+00:00")]
    monkeypatch.setattr(em, "fetch_recent", lambda days=30, limit=500: msgs)
    r = em.email_senders(days=30)
    top = r["senders"][0]
    assert top["address"] == "jking@benedictine.edu" and top["count"] == 2 and top["last"].startswith("2026-10-28")
    assert r["fetched"] == 7 and "IMAP" in r["note"]


def test_congratulations_from_a_professor_is_not_junk():
    from luna.skills import email as e
    m = {"uid": "9", "from": "Dr. King <king@benedictine.edu>", "to": "Andres Gonzalez <gonz8634@ravens.benedictine.edu>",
         "subject": "Congratulations on the fellowship", "date": "", "snippet": "Can you come by Friday to talk about next steps?",
         "has_attachments": False}
    bucket, _ = e.classify_rules(m) or e._llm_refine(m)
    assert bucket == "needs_reply"
    spam = {**m, "from": "promo@deals.example.com", "to": "undisclosed-recipients:;", "list_unsubscribe": "<mailto:x>",
            "subject": "Congratulations! You have won a prize"}
    assert e.classify_rules(spam)[0] == "junk"


def test_failed_fetch_is_reported_not_empty(monkeypatch):
    from luna.skills import email as e
    monkeypatch.setattr(e, "_config", lambda: {"host": "imap.example.com", "user": "u", "password": "p", "folder": "INBOX"})
    monkeypatch.setattr(e, "fetch_note", lambda: "")
    import imaplib
    class Boom:
        def __init__(self, *a, **k): raise OSError("no route to host")
    monkeypatch.setattr(imaplib, "IMAP4_SSL", Boom)
    r = e.email_triage(1)
    assert r["fetched"] == 0 and r["error"] and "IMAP fetch failed" in r["note"]
    assert "example.com" not in r["note"]


# ---- follow-ups ---------------------------------------------------------------------

SENT = FIX / "sent"


def _sent() -> list[dict]:
    return [em.parse_message(p.read_bytes(), uid=p.stem.split("_")[0]) for p in sorted(SENT.glob("*.eml"))]


def _old_cache(days_old: int = 5) -> None:
    """A fabricated triage_latest.json: two needs_reply (one old, one fresh), one fyi."""
    from datetime import datetime, timedelta, timezone
    old = (datetime.now(timezone.utc) - timedelta(days=days_old)).isoformat(timespec="seconds")
    fresh = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat(timespec="seconds")
    msgs = [
        {"uid": "01", "from": "Dr. King <jking@benedictine.edu>", "to": "gonz8634@ravens.benedictine.edu",
         "subject": "Problem set 4", "date": old, "snippet": "Can you explain the growth rate?", "bucket": "needs_reply", "reason": "asks"},
        {"uid": "05", "from": "Recruiter <r@firm.com>", "to": "gonz8634@ravens.benedictine.edu",
         "subject": "Summer analyst", "date": fresh, "snippet": "Would you be available?", "bucket": "needs_reply", "reason": "asks"},
        {"uid": "02", "from": "News <news@x.com>", "to": "gonz8634@ravens.benedictine.edu",
         "subject": "Weekly", "date": old, "snippet": "Fed held.", "bucket": "fyi", "reason": "list"},
    ]
    (PATHS.data / "email").mkdir(parents=True, exist_ok=True)
    (PATHS.data / "email" / "triage_latest.json").write_text(json.dumps({"messages": msgs}))


@pytest.fixture
def _fresh_followups():
    (PATHS.data / "followups.sqlite").unlink(missing_ok=True)
    (PATHS.data / "email" / "followups_seen.json").unlink(missing_ok=True)
    yield


def test_promise_scan_on_sent_fixtures():
    found = em.promises_in(_sent())
    assert [p["uid"] for p in found] == ["101"]
    assert "jking@benedictine.edu" in found[0]["to"] and "by Friday" in found[0]["promise"]
    assert found[0]["promise"].startswith("I'll send")


def test_fetch_recent_folder_param_opens_read_only(monkeypatch):
    monkeypatch.setattr(em, "_config", lambda: {"host": "h", "user": "u", "password": "p", "folder": "INBOX"})
    opened = []
    class Fake:
        def __init__(self, *a, **k): pass
        def login(self, *a): pass
        def select(self, folder, readonly=False): opened.append((folder, readonly)); return "OK", [b"0"]
        def uid(self, *a): return "OK", [b""]
        def logout(self): pass
    import imaplib
    monkeypatch.setattr(imaplib, "IMAP4_SSL", Fake)
    assert em.fetch_recent(days=1, folder="Sent") == []
    assert em.fetch_recent(days=1) == []
    assert opened == [("Sent", True), ("INBOX", True)]


def test_email_followups_created_once_not_twice(monkeypatch, _fresh_followups):
    from luna.skills import followups as fu
    _old_cache(days_old=5)
    monkeypatch.setattr(em, "fetch_sent", lambda days=7, limit=100: _sent())
    r = em.email_followups(days=3)
    assert r["created"] == 2 and r["skipped_seen"] == 0
    assert r["counts"] == {"needs_reply": 1, "promises": 1}
    rows = fu.open_followups()
    assert len(rows) == 2
    assert {x["person"] for x in rows} == {"Dr. King"}        # he owes a reply and a promise to the same person
    reply = [x for x in rows if x["about"].startswith("reply:")][0]
    assert reply["about"].startswith("reply: Problem set 4") and "waiting 5d" in reply["about"]
    promise = [x for x in rows if x["about"].startswith("promised:")][0]
    assert "I'll send" in promise["about"] and "Re: Problem set 4" in promise["about"]
    seen = json.loads((PATHS.data / "email" / "followups_seen.json").read_text())
    assert set(seen) == {"inbox:01", "sent:101"}
    assert audit.recent(1)[0]["action"] == "email_followups"
    # second run: same cache, same Sent mail -> nothing new
    r2 = em.email_followups(days=3)
    assert r2["created"] == 0 and r2["skipped_seen"] == 2 and len(fu.open_followups()) == 2
    # the fresh needs_reply crosses the threshold later -> one more, and only one more
    _old_cache(days_old=5)
    cache = json.loads((PATHS.data / "email" / "triage_latest.json").read_text())
    cache["messages"][1]["date"] = cache["messages"][0]["date"]
    (PATHS.data / "email" / "triage_latest.json").write_text(json.dumps(cache))
    r3 = em.email_followups(days=3)
    assert r3["created"] == 1 and r3["counts"]["needs_reply"] == 1 and len(fu.open_followups()) == 3


def test_email_followups_noop_without_cache_or_imap(_fresh_followups):
    (PATHS.data / "email" / "triage_latest.json").unlink(missing_ok=True)
    r = em.email_followups()
    assert r["created"] == 0 and r["skipped_seen"] == 0 and r["followups"] == [] and "IMAP" in r["note"]
    assert em.fetch_sent() == []
    assert not (PATHS.data / "email" / "followups_seen.json").exists()
    (PATHS.data / "email" / "triage_latest.json").write_text("{not json")
    assert em.email_followups()["created"] == 0
