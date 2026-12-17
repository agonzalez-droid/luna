from datetime import datetime, timedelta

from luna.skills import personal as p


def _redirect(monkeypatch, tmp_path):
    for name in ("FACTS", "TASKS", "DEADLINES", "REMINDERS"):
        monkeypatch.setattr(p, name, tmp_path / f"{name.lower()}.yaml")


def test_facts_round_trip(monkeypatch, tmp_path):
    _redirect(monkeypatch, tmp_path)
    assert p.remember("my advisor is Dr. King")["stored"]
    assert not p.remember("My advisor is Dr. King.")["stored"]
    assert p.recall("advisor")[0]["fact"] == "my advisor is Dr. King"
    assert "Dr. King" in p.facts_block()
    assert p.forget("advisor")["removed"] == 1
    assert p.facts_block() == ""


def test_tasks(monkeypatch, tmp_path):
    _redirect(monkeypatch, tmp_path)
    p.add_task("finish ACCT report", priority=1)
    p.add_task("laundry", priority=3)
    assert [t["title"] for t in p.list_tasks()] == ["finish ACCT report", "laundry"]
    assert p.done_task("acct")["done"]
    assert [t["title"] for t in p.list_tasks()] == ["laundry"]


def test_reminders(monkeypatch, tmp_path):
    _redirect(monkeypatch, tmp_path)
    assert p.remind_me("call mom", "in 20 min")["set"]
    assert p.remind_me("gym", "tomorrow 7am")["set"]
    assert "error" in p.remind_me("x", "whenever")
    assert len(p.list_reminders()) == 2
    sent = []
    assert p.due_reminders(sent.append) == 0
    monkeypatch.setattr(p, "_now", lambda: datetime.now(p.TZ_LOCAL) + timedelta(hours=1))
    assert p.due_reminders(sent.append) == 1 and sent == ["Reminder: call mom"]
    assert len(p.list_reminders()) == 1
