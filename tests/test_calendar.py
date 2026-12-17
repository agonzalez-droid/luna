"""Calendar and deadlines tests. Offline; every file lives under the temp LUNA_HOME.

Fixture times are floating (no Z, no TZID) so they are read as America/Chicago and the
"today" in the test is the same "today" the skill computes, whatever the box's clock says.
"""
from __future__ import annotations

import shutil
from datetime import date, timedelta
from pathlib import Path

import pytest
import yaml

from luna.core import audit
from luna.core.config import PATHS
from luna.skills import calendar as cal
from luna.skills._common import today

FIX = Path(__file__).parent / "fixtures" / "calendar"


def _d(off: int = 0) -> str:
    return (today() + timedelta(days=off)).strftime("%Y%m%d")


def _ics(*blocks: str) -> str:
    return "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//t//EN\n" + "\n".join(blocks) + "\nEND:VCALENDAR\n"


def _ev(uid: str, start: str, end: str = "", summary: str = "x", loc: str = "", extra: str = "") -> str:
    lines = [f"BEGIN:VEVENT", f"UID:{uid}", f"DTSTART:{start}"]
    if end:
        lines.append(f"DTEND:{end}")
    lines.append(f"SUMMARY:{summary}")
    if loc:
        lines.append(f"LOCATION:{loc}")
    if extra:
        lines.append(extra)
    lines.append("END:VEVENT")
    return "\n".join(lines)


@pytest.fixture(autouse=True)
def _clean():
    PATHS.ensure()
    for p in ("calendar.ics", "deadlines.yaml", "deadlines_proposed.yaml"):
        (PATHS.data / p).unlink(missing_ok=True)
    shutil.rmtree(PATHS.data / "calendar", ignore_errors=True)
    for f in PATHS.knowledge.glob("*syllabus*"):
        f.unlink()
    yield


def test_parse_full_handles_time_end_location_and_folding():
    text = _ics(_ev("a", f"{_d()}T090000", f"{_d()}T101500", "Valuation", "Ferrell 210"),
                "BEGIN:VEVENT\nUID:b\nDTSTART;VALUE=DATE:" + _d(1) + "\nSUMMARY:Long title that\n  folds\nLOCATION:Main\\, Hall\nEND:VEVENT",
                _ev("c", f"{_d()}T150000Z", summary="Zulu"))
    evs, bad = cal.parse_ics_full(text)
    assert bad == 0 and [e["uid"] for e in evs] == ["a", "b", "c"]
    a, b, c = evs
    assert a["start"].hour == 9 and a["end"].minute == 15 and a["location"] == "Ferrell 210" and not a["all_day"]
    assert b["all_day"] and b["title"] == "Long title that folds" and b["location"] == "Main, Hall"
    assert b["end"].date() == b["start"].date() + timedelta(days=1)   # all-day default: one day
    assert c["start"].tzinfo is not None and (c["end"] - c["start"]) == timedelta(hours=1)   # timed default: one hour
    # the brief's minimal parser still reads the same file
    from luna.skills.brief import parse_ics
    assert len(parse_ics(text)) == 3


def test_weekly_rrule_byday_until_and_count():
    # Anchor on a Monday so BYDAY expectations are stable.
    mon = today() - timedelta(days=today().weekday())
    s = mon.strftime("%Y%m%d")
    until = (mon + timedelta(days=14)).strftime("%Y%m%d")
    text = _ics(_ev("w", f"{s}T140000", f"{s}T151500", "Class", "Ferrell 101", f"RRULE:FREQ=WEEKLY;BYDAY=MO,WE;UNTIL={until}"),
                _ev("k", f"{s}T080000", f"{s}T090000", "Gym", extra="RRULE:FREQ=WEEKLY;COUNT=3"),
                _ev("m", f"{s}T120000", summary="Monthly thing", extra="RRULE:FREQ=MONTHLY;BYMONTHDAY=1"))
    evs, bad = cal.parse_ics_full(text, horizon=mon + timedelta(days=60))
    cls = [e for e in evs if e["uid"] == "w"]
    assert [e["start"].weekday() for e in cls] == [0, 2, 0, 2, 0]      # Mon/Wed through UNTIL inclusive
    assert all(e["recurring"] and e["end"] - e["start"] == timedelta(minutes=75) for e in cls)
    gym = [e for e in evs if e["uid"] == "k"]
    assert len(gym) == 3 and [(e["start"].date() - mon).days for e in gym] == [0, 7, 14]
    assert bad == 1 and len([e for e in evs if e["uid"] == "m"]) == 1     # monthly: one occurrence, counted


def test_day_plan_collisions_travel_free_blocks_and_deadlines():
    t = _d()
    (PATHS.data / "calendar.ics").write_text(_ics(
        _ev("1", f"{t}T090000", f"{t}T100000", "Valuation", "Ferrell 210"),
        _ev("2", f"{t}T100500", f"{t}T110000", "Econ", "Westerman 120"),        # 5 min gap, different building
        _ev("3", f"{t}T103000", f"{t}T113000", "Advising", "Westerman 120"),     # overlaps Econ, same place
        _ev("4", f"{t}T140000", f"{t}T150000", "Office hours", "Ferrell 210"),  # 150 min after -> no flag
        "BEGIN:VEVENT\nUID:5\nDTSTART;VALUE=DATE:" + t + "\nSUMMARY:Homecoming\nEND:VEVENT",
        _ev("old", "20200101T090000", summary="Old")))
    (PATHS.data / "calendar").mkdir()
    (PATHS.data / "calendar" / "phone.ics").write_text(_ics(_ev("p1", f"{t}T190000", f"{t}T200000", "Dinner", "Downtown")))
    (PATHS.data / "deadlines.yaml").write_text(yaml.safe_dump([
        {"title": "PS4", "due": today().isoformat(), "course": "FIN 410"},
        {"title": "Late thing", "due": (today() - timedelta(days=2)).isoformat()},
        {"title": "Far", "due": (today() + timedelta(days=20)).isoformat()}]))
    p = cal.day_plan()
    assert p["day"] == today().isoformat() and p["note"] == ""
    assert [e["title"] for e in p["events"]] == ["Homecoming", "Valuation", "Econ", "Advising", "Office hours", "Dinner"]
    assert p["events"][0]["time"] == "all day" and p["events"][1]["time"] == "09:00-10:00"
    assert p["events"][-1]["source"] == "phone.ics" and p["events"][1]["source"] == "luna"
    assert p["collisions"] == [{"a": "Econ", "b": "Advising", "overlap_min": 30}]
    assert len(p["travel_flags"]) == 1 and p["travel_flags"][0]["to"] == "Econ" and p["travel_flags"][0]["gap_min"] == 5
    assert p["deadlines_due"] == [{"title": "PS4", "course": "FIN 410", "due": today().isoformat()}]
    assert [x["title"] for x in p["overdue"]] == ["Late thing"]
    fb = p["free_blocks"]
    assert fb[0] == {"start": "08:00", "end": "09:00", "minutes": 60}
    assert {"start": "11:30", "end": "14:00", "minutes": 150} in fb and fb[-1]["end"] == "22:00"
    assert sorted(p["sources"]) == ["calendar.ics", "calendar/phone.ics"]
    assert "error" in cal.day_plan("not a day")
    assert cal.day_plan("tomorrow")["events"] == [] and cal.day_plan("tomorrow")["overdue"] == []


def test_day_plan_empty_without_files():
    p = cal.day_plan("today")
    assert p["events"] == [] and p["free_blocks"][0]["minutes"] == 14 * 60 and "No calendar files" in p["note"]


def test_week_ahead_groups_and_counts():
    (PATHS.data / "calendar.ics").write_text(_ics(
        _ev("a", f"{_d(1)}T090000", f"{_d(1)}T100000", "A", "X"),
        _ev("b", f"{_d(1)}T100500", f"{_d(1)}T110000", "B", "Y"),
        _ev("c", f"{_d(9)}T090000", summary="Beyond")))
    (PATHS.data / "deadlines.yaml").write_text(yaml.safe_dump([{"title": "PS", "due": (today() + timedelta(3)).isoformat()}]))
    w = cal.week_ahead(7)
    assert [d["day"] for d in w["days"]] == [(today() + timedelta(1)).isoformat(), (today() + timedelta(3)).isoformat()]
    assert w["event_count"] == 2 and w["deadline_count"] == 1 and w["travel_flag_count"] == 1 and w["collision_count"] == 0
    assert "Beyond" not in str(w)


def test_add_event_appends_valid_vevent_and_audits():
    r = cal.add_event("Coffee with Joe", f"{today().isoformat()}T15:30", location="Union")
    assert r["uid"].endswith("@luna") and r["all_day"] is False and "T16:30" in r["end"]
    r2 = cal.add_event("Trip", (today() + timedelta(1)).isoformat())
    assert r2["all_day"] is True
    text = (PATHS.data / "calendar.ics").read_text()
    assert text.count("BEGIN:VEVENT") == 2 and text.rstrip().endswith("END:VCALENDAR") and text.count("END:VCALENDAR") == 1
    p = cal.day_plan()
    assert [e["title"] for e in p["events"]] == ["Coffee with Joe"] and p["events"][0]["time"] == "15:30-16:30"
    assert cal.day_plan("tomorrow")["events"][0]["title"] == "Trip"
    assert audit.recent(2)[1]["action"] == "add_event"
    assert "error" in cal.add_event("", "2026-01-01") and "error" in cal.add_event("x", "garbage")
    assert "error" in cal.add_event("x", "2026-01-01T10:00", "2026-01-01T09:00")


def test_deadlines_add_dedupes_and_audits():
    r = cal.deadlines_add("Quiz 3", "2026-11-11", course="FIN 410")
    assert r["added"] and (PATHS.data / "deadlines.yaml").exists()
    assert cal.deadlines_add("quiz 3", "2026-11-11")["added"] is False
    rows = yaml.safe_load((PATHS.data / "deadlines.yaml").read_text())
    assert rows == [{"title": "Quiz 3", "due": "2026-11-11", "course": "FIN 410"}]
    assert "error" in cal.deadlines_add("x", "soon")
    assert audit.recent(1)[0]["action"] == "deadlines_add"


def test_syllabus_scan_proposes_but_never_writes_deadlines():
    shutil.copy(FIX / "fin_410_syllabus.md", PATHS.knowledge / "fin_410_syllabus.md")
    (PATHS.knowledge / "dcf_notes.md").write_text("# DCF\nfinal value on 2026-01-01 is not a deadline\n")
    (PATHS.data / "deadlines.yaml").write_text(yaml.safe_dump([{"title": "Problem set 4 due Nov 6", "due": "2026-11-06"}]))
    r = cal.syllabus_deadlines()
    assert r["files_scanned"] == ["fin_410_syllabus.md"]
    dues = {p["due"]: p["title"] for p in r["proposals"]}
    assert "2026-11-06" not in dues                      # already in deadlines.yaml
    assert dues["2026-11-11"].startswith("Quiz 3") and dues["2026-11-20"].startswith("Group presentation")
    assert dues["2026-12-02"].startswith("Midterm 2") and "final exam" in dues["2026-12-14"].lower()
    assert all(p["course"].startswith("FIN 410") for p in r["proposals"]) and r["proposed"] == 4
    assert yaml.safe_load((PATHS.data / "deadlines_proposed.yaml").read_text()) == r["proposals"]
    assert yaml.safe_load((PATHS.data / "deadlines.yaml").read_text()) == [{"title": "Problem set 4 due Nov 6", "due": "2026-11-06"}]
    one = cal.syllabus_deadlines(str(FIX / "fin_410_syllabus.md"))
    assert one["proposed"] == 4 and one["files_scanned"] == ["fin_410_syllabus.md"]
    assert "error" in cal.syllabus_deadlines("/nowhere/at/all")


# ---- syllabus date formats and PDF ---------------------------------------------------

def test_parse_syllabus_date_formats():
    t = date(2026, 10, 29)
    assert cal.parse_syllabus_date("Problem set due Oct 31", t) == date(2026, 10, 31)
    assert cal.parse_syllabus_date("quiz 10/31", t) == date(2026, 10, 31)
    assert cal.parse_syllabus_date("exam on October 31, 2026", t) == date(2026, 10, 31)
    assert cal.parse_syllabus_date("due Fri 10/31", t) == date(2026, 10, 31)
    assert cal.parse_syllabus_date("due Thurs., Oct. 1st", t) == date(2026, 10, 1)
    assert cal.parse_syllabus_date("ISO 2026-12-14 works", t) == date(2026, 12, 14)
    assert cal.parse_syllabus_date("final 12/14/26", t) == date(2026, 12, 14)
    # a month before today's month without a year is next year's
    assert cal.parse_syllabus_date("Final exam Jan 15", t) == date(2027, 1, 15)
    assert cal.parse_syllabus_date("paper due 3/2", t) == date(2027, 3, 2)
    assert cal.parse_syllabus_date("Dec 1", t) == date(2026, 12, 1)
    # a year the syllabus names wins over the roll-forward
    assert cal.parse_syllabus_date("Jan 15", t, year_hint=2026) == date(2026, 1, 15)
    assert cal.parse_syllabus_date("no date here", t) is None
    assert cal.parse_syllabus_date("Feb 30", t) is None


def test_syllabus_pdf_is_scanned():
    pytest.importorskip("pypdf")
    shutil.copy(FIX / "econ_301_syllabus.pdf", PATHS.knowledge / "econ_301_syllabus.pdf")
    r = cal.syllabus_deadlines()
    assert r["files_scanned"] == ["econ_301_syllabus.pdf"] and r["skipped"] == []
    dues = {p["due"]: p["title"] for p in r["proposals"]}
    assert r["proposed"] == 2
    assert dues["2026-10-31"].startswith("Problem set 2") and dues["2026-11-19"].startswith("Midterm exam")
    assert all(p["course"].startswith("ECON 301") and p["source"] == "econ_301_syllabus.pdf" for p in r["proposals"])


def test_syllabus_pdf_without_pypdf_is_skipped_not_crashed(monkeypatch):
    import builtins
    real_import = builtins.__import__
    def no_pypdf(name, *a, **k):
        if name == "pypdf":
            raise ImportError("no pypdf")
        return real_import(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", no_pypdf)
    shutil.copy(FIX / "econ_301_syllabus.pdf", PATHS.knowledge / "econ_301_syllabus.pdf")
    shutil.copy(FIX / "fin_410_syllabus.md", PATHS.knowledge / "fin_410_syllabus.md")
    r = cal.syllabus_deadlines()
    assert r["files_scanned"] == ["fin_410_syllabus.md"] and r["proposed"] == 5
    assert r["skipped"] == [{"file": "econ_301_syllabus.pdf", "reason": "pypdf not installed"}]
    # a broken PDF is skipped with a reason too
    (PATHS.knowledge / "bad_syllabus.pdf").write_bytes(b"%PDF-1.4 garbage")
    monkeypatch.setattr(builtins, "__import__", real_import)
    r2 = cal.syllabus_deadlines()
    assert any(s["file"] == "bad_syllabus.pdf" and s["reason"] for s in r2["skipped"])
