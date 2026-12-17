"""Calendar and deadlines: the day plan, the week ahead, collisions and travel flags.

Blueprint §15 "Calendar and deadlines". Sources, all local files:
  data/calendar.ics        Luna's own calendar. Tier 1 writes (add_event) go here.
  data/calendar/*.ics      Device exports Andres drops in. Read-only.
  data/deadlines.yaml      [{title, due, course?}]. Tier 1 writes (deadlines_add).
  data/deadlines_proposed.yaml   What syllabus_deadlines found. Never merged automatically.

The ICS parser extends brief.parse_ics (which stays the brief's) with times, DTEND, LOCATION
and weekly recurrence (FREQ=WEEKLY, BYDAY, UNTIL, COUNT, INTERVAL). No external lib; anything
fancier than weekly is expanded as a single occurrence and counted in `unsupported_rrules`.
Writing to a real device calendar is tier 2 and is NOT built.

## Integration
Tool functions: day_plan(day="today"), week_ahead(days=7), add_event(title, start_iso, end_iso="", location=""),
  syllabus_deadlines(path=""), deadlines_add(title, due, course="")
  Syllabi may be .md, .txt or .pdf (text extracted with pypdf, the same path knowledge.py uses; without pypdf
  the PDF is counted in `skipped` with a reason). Dates like "Oct 31", "10/31", "Fri 10/31" and
  "October 31, 2026" go through parse_syllabus_date; a bare month earlier than today's month rolls to next year.
Scheduler jobs: day_plan at 06:40 (feeds the brief, optional), syllabus_deadlines weekly SUN 07:30
  (proposals only; Andres merges with deadlines_add).
Dashboard line: "Today: N events, M due, collisions K, travel flags J".
TOOL_GROUPS: "calendar": (("calendar", "schedule", "today", "tomorrow", "this week", "deadline", "due", "syllabus",
                            "add event", "meeting", "class", "free time"),
                           ("day_plan", "week_ahead", "add_event", "deadlines_add", "syllabus_deadlines"))
"""
from __future__ import annotations

import re
import uuid
from datetime import date, datetime, time, timedelta
from pathlib import Path

import yaml

from ..core import audit
from ..core.config import PATHS, TZ_LOCAL
from ._common import read_yaml_list, to_date, today
from .brief import parse_ics as _brief_parse_ics  # noqa: F401  (kept importable; the brief owns the minimal one)

DAY_START, DAY_END = time(8, 0), time(22, 0)   # free blocks are computed inside waking hours
TRAVEL_GAP_MIN = 20
_WD = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
_MONTHS = "jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec"
_MON_NUM = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_MON_NUM["sept"] = 9


# ---- ICS parsing ------------------------------------------------------------------

def _unfold(text: str) -> str:
    """RFC 5545 folds long lines with CRLF + space; undo that before any regex."""
    return re.sub(r"\r?\n[ \t]", "", text)


def _prop(block: str, name: str) -> tuple[str, str] | None:
    """(params, value) of the first NAME line, e.g. DTSTART;TZID=America/Chicago:20261029T140000."""
    m = re.search(rf"^{name}((?:;[^:\n]*)?):(.*)$", block, flags=re.M)
    return (m.group(1), m.group(2).strip()) if m else None


def _parse_dt(params: str, value: str) -> tuple[datetime, bool]:
    """ICS date/datetime → (local-aware datetime, all_day). 'Z' means UTC; a TZID or floating time is taken as local."""
    from zoneinfo import ZoneInfo
    if "VALUE=DATE" in params.upper() or re.fullmatch(r"\d{8}", value):
        d = datetime.strptime(value[:8], "%Y%m%d")
        return d.replace(tzinfo=TZ_LOCAL), True
    v = value.rstrip("Z")
    dt = datetime.strptime(v[:15], "%Y%m%dT%H%M%S")
    if value.endswith("Z"):
        from datetime import timezone
        return dt.replace(tzinfo=timezone.utc).astimezone(TZ_LOCAL), False
    tz = re.search(r"TZID=([^;:]+)", params)
    if tz:
        try:
            return dt.replace(tzinfo=ZoneInfo(tz.group(1).strip('"'))).astimezone(TZ_LOCAL), False
        except Exception:  # noqa: BLE001
            pass
    return dt.replace(tzinfo=TZ_LOCAL), False


def _rrule(spec: str) -> dict:
    out = {}
    for part in spec.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.upper()] = v
    return out


def _expand_weekly(ev: dict, rule: dict, horizon: date) -> list[dict]:
    """Weekly occurrences from DTSTART up to UNTIL / COUNT / horizon. BYDAY may list several days."""
    start: datetime = ev["start"]
    dur = ev["end"] - start
    interval = max(1, int(rule.get("INTERVAL", "1") or 1))
    days = sorted({_WD[d] for d in rule.get("BYDAY", "").split(",") if d in _WD}) or [start.weekday()]
    until = None
    if rule.get("UNTIL"):
        until = _parse_dt("", rule["UNTIL"])[0].date()
    count = int(rule["COUNT"]) if rule.get("COUNT") else None
    out, n = [], 0
    week0 = start.date() - timedelta(days=start.weekday())
    week = week0
    while week <= horizon and (count is None or n < count):
        if ((week - week0).days // 7) % interval == 0:
            for wd in days:
                d = week + timedelta(days=wd)
                if d < start.date() or (until and d > until) or d > horizon:
                    continue
                if count is not None and n >= count:
                    break
                s = datetime.combine(d, start.timetz())
                out.append({**ev, "start": s, "end": s + dur, "recurring": True})
                n += 1
        week += timedelta(days=7)
    return out


def parse_ics_full(text: str, horizon: date | None = None) -> tuple[list[dict], int]:
    """All VEVENTs (weekly recurrence expanded to `horizon`) as dicts: uid, title, start, end, location, all_day.
    Returns (events, unsupported_rrule_count)."""
    horizon = horizon or (today() + timedelta(days=60))
    events, unsupported = [], 0
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", _unfold(text), flags=re.S):
        ds = _prop(block, "DTSTART")
        if not ds:
            continue
        try:
            start, all_day = _parse_dt(*ds)
        except ValueError:
            continue
        de = _prop(block, "DTEND")
        end = None
        if de:
            try:
                end = _parse_dt(*de)[0]
            except ValueError:
                end = None
        if end is None:
            end = start + timedelta(days=1) if all_day else start + timedelta(hours=1)
        summ, loc, uid = _prop(block, "SUMMARY"), _prop(block, "LOCATION"), _prop(block, "UID")
        ev = {"uid": uid[1] if uid else "", "title": (summ[1] if summ else "(no title)").replace("\\,", ","),
              "start": start, "end": end, "location": (loc[1] if loc else "").replace("\\,", ",").strip(),
              "all_day": all_day, "recurring": False}
        rr = _prop(block, "RRULE")
        if rr:
            rule = _rrule(rr[1])
            if rule.get("FREQ", "").upper() == "WEEKLY":
                events += _expand_weekly(ev, rule, horizon)
                continue
            unsupported += 1   # expanded as its first occurrence only; counted, not hidden
        events.append(ev)
    return events, unsupported


def _sources() -> list[Path]:
    paths = [PATHS.data / "calendar.ics"]
    d = PATHS.data / "calendar"
    if d.is_dir():
        paths += sorted(d.glob("*.ics"))
    return [p for p in paths if p.exists()]


def load_events(horizon: date | None = None) -> tuple[list[dict], dict]:
    """Every event from every source, sorted. Meta: sources read, unsupported rrules."""
    events, meta = [], {"sources": [], "unsupported_rrules": 0}
    for p in _sources():
        evs, bad = parse_ics_full(p.read_text(errors="ignore"), horizon)
        for e in evs:
            e["source"] = p.name if p.parent != PATHS.data else "luna"
        events += evs
        meta["sources"].append(p.relative_to(PATHS.data).as_posix())
        meta["unsupported_rrules"] += bad
    events.sort(key=lambda e: (e["start"], e["title"]))
    return events, meta


def _deadlines() -> list[dict]:
    out = []
    for d in read_yaml_list(PATHS.data / "deadlines.yaml"):
        due = to_date(d.get("due"))
        if due:
            out.append({"title": str(d.get("title", "?")), "due": due, "course": str(d.get("course", "") or "")})
    return sorted(out, key=lambda d: d["due"])


# ---- day plan -----------------------------------------------------------------------

def _resolve_day(day: str) -> date | None:
    s = (day or "today").strip().lower()
    if s in ("", "today"):
        return today()
    if s == "tomorrow":
        return today() + timedelta(days=1)
    if s == "yesterday":
        return today() - timedelta(days=1)
    if s in _WD_NAMES:
        delta = (_WD_NAMES[s] - today().weekday()) % 7
        return today() + timedelta(days=delta)
    return to_date(day)


_WD_NAMES = {n: i for i, n in enumerate(["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"])}
_WD_NAMES.update({k[:3]: v for k, v in list(_WD_NAMES.items())})


def _fmt(ev: dict) -> dict:
    return {"uid": ev["uid"], "title": ev["title"], "location": ev["location"], "all_day": ev["all_day"],
            "start": ev["start"].isoformat(timespec="minutes"), "end": ev["end"].isoformat(timespec="minutes"),
            "time": "all day" if ev["all_day"] else f"{ev['start'].strftime('%H:%M')}-{ev['end'].strftime('%H:%M')}",
            "source": ev.get("source", "luna")}


def _on_day(e: dict, d: date) -> bool:
    """All-day events end at an exclusive date; timed ones count on every date they touch, except an
    end at exactly midnight (that is the previous day's event ending)."""
    s, en = e["start"].date(), e["end"].date()
    if e["all_day"]:
        return s <= d < en
    if d == s:
        return True
    return s < d and (d < en or (d == en and e["end"].time() != time(0, 0)))


def _events_on(events: list[dict], d: date) -> list[dict]:
    return [e for e in events if _on_day(e, d)]


def collisions(timed: list[dict]) -> list[dict]:
    """Pairs of timed events whose intervals overlap."""
    out = []
    for i, a in enumerate(timed):
        for b in timed[i + 1:]:
            if b["start"] < a["end"] and a["start"] < b["end"]:
                out.append({"a": a["title"], "b": b["title"],
                            "overlap_min": int((min(a["end"], b["end"]) - max(a["start"], b["start"])).total_seconds() // 60)})
    return out


def travel_flags(timed: list[dict], gap_min: int = TRAVEL_GAP_MIN) -> list[dict]:
    """Consecutive events at different, named locations with less than `gap_min` between them."""
    out = []
    for a, b in zip(timed, timed[1:]):
        if a["location"] and b["location"] and a["location"].lower() != b["location"].lower():
            gap = int((b["start"] - a["end"]).total_seconds() // 60)
            if gap < gap_min:
                out.append({"from": a["title"], "to": b["title"], "from_location": a["location"],
                            "to_location": b["location"], "gap_min": gap})
    return out


def free_blocks(timed: list[dict], d: date, min_minutes: int = 30) -> list[dict]:
    """Gaps of at least `min_minutes` between DAY_START and DAY_END not covered by a timed event."""
    cursor = datetime.combine(d, DAY_START, tzinfo=TZ_LOCAL)
    end_of_day = datetime.combine(d, DAY_END, tzinfo=TZ_LOCAL)
    out = []
    for e in sorted(timed, key=lambda e: e["start"]):
        if e["start"] > cursor:
            gap = min(e["start"], end_of_day) - cursor
            if gap >= timedelta(minutes=min_minutes) and cursor < end_of_day:
                out.append({"start": cursor.strftime("%H:%M"), "end": min(e["start"], end_of_day).strftime("%H:%M"),
                            "minutes": int(gap.total_seconds() // 60)})
        cursor = max(cursor, e["end"])
    if end_of_day - cursor >= timedelta(minutes=min_minutes):
        out.append({"start": cursor.strftime("%H:%M"), "end": end_of_day.strftime("%H:%M"),
                    "minutes": int((end_of_day - cursor).total_seconds() // 60)})
    return out


def day_plan(day: str = "today") -> dict:
    """The plan for one day ('today', 'tomorrow', a weekday, or YYYY-MM-DD): events in order, deadlines due, free blocks, collisions, travel flags."""
    d = _resolve_day(day)
    if d is None:
        return {"error": f"cannot read day '{day}'; use today, tomorrow, a weekday, or YYYY-MM-DD"}
    events, meta = load_events(horizon=d + timedelta(days=1))
    todays = _events_on(events, d)
    timed = sorted([e for e in todays if not e["all_day"]], key=lambda e: e["start"])
    due = [{"title": x["title"], "course": x["course"], "due": x["due"].isoformat()} for x in _deadlines() if x["due"] == d]
    overdue = [{"title": x["title"], "course": x["course"], "due": x["due"].isoformat()}
               for x in _deadlines() if x["due"] < d and d == today()]
    return {
        "day": d.isoformat(), "weekday": d.strftime("%A"),
        "events": [_fmt(e) for e in sorted(todays, key=lambda e: (not e["all_day"], e["start"]))],
        "deadlines_due": due, "overdue": overdue,
        "free_blocks": free_blocks(timed, d),
        "collisions": collisions(timed), "travel_flags": travel_flags(timed),
        "sources": meta["sources"], "unsupported_rrules": meta["unsupported_rrules"],
        "note": "" if meta["sources"] else "No calendar files yet: data/calendar.ics or drop exports in data/calendar/.",
    }


def week_ahead(days: int = 7) -> dict:
    """Events and deadlines for the next N days, grouped by day, with each day's collisions and travel flags."""
    n = max(1, int(days))
    start = today()
    horizon = start + timedelta(days=n - 1)
    events, meta = load_events(horizon=horizon)
    dls = _deadlines()
    out_days = []
    for i in range(n):
        d = start + timedelta(days=i)
        todays = _events_on(events, d)
        timed = sorted([e for e in todays if not e["all_day"]], key=lambda e: e["start"])
        due = [{"title": x["title"], "course": x["course"]} for x in dls if x["due"] == d]
        if not todays and not due:
            continue
        out_days.append({"day": d.isoformat(), "weekday": d.strftime("%a"),
                         "events": [_fmt(e) for e in sorted(todays, key=lambda e: (not e["all_day"], e["start"]))],
                         "deadlines_due": due, "collisions": collisions(timed), "travel_flags": travel_flags(timed)})
    return {"from": start.isoformat(), "to": horizon.isoformat(), "days": out_days,
            "event_count": sum(len(x["events"]) for x in out_days),
            "deadline_count": sum(len(x["deadlines_due"]) for x in out_days),
            "collision_count": sum(len(x["collisions"]) for x in out_days),
            "travel_flag_count": sum(len(x["travel_flags"]) for x in out_days),
            "sources": meta["sources"], "unsupported_rrules": meta["unsupported_rrules"]}


# ---- writes (tier 1) ----------------------------------------------------------------

def _ics_text(v: str) -> str:
    return v.replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;").replace("\n", "\\n")


def _ics_stamp(dt: datetime) -> str:
    from datetime import timezone
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def add_event(title: str, start_iso: str, end_iso: str = "", location: str = "") -> dict:
    """Add an event to Luna's own calendar (data/calendar.ics). start_iso like 2026-11-03T14:00 (local) or 2026-11-03 for all day. Writing to a device calendar is Tier 2 and is not built."""
    title = (title or "").strip()
    if not title:
        return {"error": "title is required"}
    try:
        s = datetime.fromisoformat(start_iso.strip())
    except (ValueError, AttributeError):
        return {"error": f"cannot read start '{start_iso}'; use YYYY-MM-DD or YYYY-MM-DDTHH:MM"}
    all_day = "T" not in start_iso.strip() and len(start_iso.strip()) <= 10
    if s.tzinfo is None:
        s = s.replace(tzinfo=TZ_LOCAL)
    if end_iso.strip():
        try:
            e = datetime.fromisoformat(end_iso.strip())
        except ValueError:
            return {"error": f"cannot read end '{end_iso}'"}
        if e.tzinfo is None:
            e = e.replace(tzinfo=TZ_LOCAL)
    else:
        e = s + (timedelta(days=1) if all_day else timedelta(hours=1))
    if e <= s:
        return {"error": "end must be after start"}
    uid = f"{uuid.uuid4().hex[:12]}@luna"
    if all_day:
        dts, dte = f"DTSTART;VALUE=DATE:{s.strftime('%Y%m%d')}", f"DTEND;VALUE=DATE:{e.strftime('%Y%m%d')}"
    else:
        dts, dte = f"DTSTART:{_ics_stamp(s)}", f"DTEND:{_ics_stamp(e)}"
    lines = ["BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{_ics_stamp(datetime.now(TZ_LOCAL))}", dts, dte,
             f"SUMMARY:{_ics_text(title)}"]
    if location.strip():
        lines.append(f"LOCATION:{_ics_text(location.strip())}")
    lines.append("END:VEVENT")
    path = PATHS.data / "calendar.ics"
    if not path.exists():
        path.write_text("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Luna//EN\r\nEND:VCALENDAR\r\n")
    text = path.read_text(errors="ignore")
    block = "\r\n".join(lines) + "\r\n"
    # Insert before the closing line so the file stays a valid VCALENDAR; append if the footer is missing.
    i = text.rfind("END:VCALENDAR")
    text = text[:i] + block + text[i:] if i >= 0 else text + block + "END:VCALENDAR\r\n"
    path.write_text(text)
    audit.log("calendar", 1, "add_event", {"uid": uid, "title": title, "start": s.isoformat(), "end": e.isoformat(),
                                           "location": location})
    return {"uid": uid, "title": title, "start": s.isoformat(timespec="minutes"), "end": e.isoformat(timespec="minutes"),
            "location": location, "all_day": all_day, "path": str(path),
            "note": "Written to Luna's calendar only; the device calendar is not touched."}


def deadlines_add(title: str, due: str, course: str = "") -> dict:
    """Add a deadline to data/deadlines.yaml (title, due YYYY-MM-DD, course). Tier 1, audit-logged. Duplicates (same title and due) are skipped."""
    title = (title or "").strip()
    d = to_date(due)
    if not title or d is None:
        return {"error": "need a title and a due date like 2026-11-14"}
    path = PATHS.data / "deadlines.yaml"
    rows = read_yaml_list(path)
    if any(str(r.get("title", "")).strip().lower() == title.lower() and to_date(r.get("due")) == d for r in rows):
        return {"title": title, "due": d.isoformat(), "course": course, "added": False, "note": "already there"}
    row = {"title": title, "due": d.isoformat()}
    if course.strip():
        row["course"] = course.strip()
    rows.append(row)
    path.write_text(yaml.safe_dump(rows, sort_keys=False, allow_unicode=True))
    audit.log("calendar", 1, "deadlines_add", row)
    return {**row, "course": course, "added": True, "path": str(path)}


# ---- syllabus scan ------------------------------------------------------------------

_KEY = re.compile(r"\b(due|exam|quiz|midterm|final|test|presentation|paper|project|homework|hw|problem set|assignment)\b", re.I)
_DATE_PATTERNS = [
    re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"),                                        # 2026-11-14
    re.compile(rf"\b({_MONTHS})[a-z]*\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(\d{{4}}))?\b", re.I),  # Nov 14, 2026 / Nov 14
    re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b"),                             # 11/14/2026 / 11/14
]


_WD_PREFIX = re.compile(r"\b(mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)[a-z]*\.?,?\s+", re.I)


def _year_hint(text: str) -> int | None:
    """The year the syllabus names (e.g. 'Fall 2026'); None when it does not say."""
    m = re.search(r"\b(20\d{2})\b", text)
    return int(m.group(1)) if m else None


def _academic_year(month: int, day: int, today_: date, hint: int | None) -> int:
    """Year for a month/day that carries none. A syllabus year wins. Otherwise: a month earlier than today's
    is next year's (a January exam read in October), the same month or later is this year's."""
    if hint:
        return hint
    return today_.year + 1 if month < today_.month else today_.year


def parse_syllabus_date(text: str, today: date | None = None, year_hint: int | None = None) -> date | None:
    """First date in `text`, or None. Handles 2026-10-31, Oct 31, Oct. 31st, October 31, 2026, 10/31, 10/31/26,
    10/31/2026, and a weekday prefix like 'Fri 10/31'. Bare dates take the academic year: `year_hint` when the
    syllabus names one, else next year for months before today's month."""
    found = _dates_in(text, today or _today_(), year_hint)
    return found[0] if found else None


def _today_() -> date:
    return today()


def _dates_in(line: str, today_: date, year_hint: int | None) -> list[date]:
    found = []
    line = _WD_PREFIX.sub("", line)
    m = _DATE_PATTERNS[0].search(line)
    if m:
        try:
            found.append(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:
            pass
    for m in _DATE_PATTERNS[1].finditer(line):
        mon = _MON_NUM.get(m.group(1).lower()[:3])
        try:
            y = int(m.group(3)) if m.group(3) else _academic_year(mon, int(m.group(2)), today_, year_hint)
            found.append(date(y, mon, int(m.group(2))))
        except (ValueError, TypeError):
            pass
    if not found:
        for m in _DATE_PATTERNS[2].finditer(line):
            y = m.group(3)
            mon, day = int(m.group(1)), int(m.group(2))
            y = int(y) + 2000 if y and len(y) == 2 else int(y) if y else _academic_year(mon, day, today_, year_hint)
            try:
                found.append(date(y, mon, day))
            except ValueError:
                pass
    return found


def _syllabus_text(path: Path) -> tuple[str, str]:
    """(text, skip reason). PDFs go through pypdf like the knowledge base; missing library = skipped, not a crash."""
    if path.suffix.lower() == ".pdf":
        try:
            from pypdf import PdfReader  # optional, lazy: the rest of the skill works without it
        except ImportError:
            return "", "pypdf not installed"
        try:
            return "\n".join((pg.extract_text() or "") for pg in PdfReader(str(path)).pages), ""
        except Exception as e:  # noqa: BLE001
            return "", f"{type(e).__name__}: {e}"[:120]
    try:
        return path.read_text(errors="ignore"), ""
    except OSError as e:
        return "", str(e)[:120]


def _course_of(path: Path, text: str) -> str:
    m = re.search(r"^#\s*(.+)$", text, flags=re.M) or re.search(r"\b([A-Z]{2,4}\s?\d{3,4})\b", text)
    return (m.group(1).strip() if m else path.stem.replace("_", " "))[:60]


def scan_syllabus(path: Path, text: str | None = None) -> list[dict]:
    """Lines with a deadline keyword and a date → [{title, due, course, source, line}]."""
    if text is None:
        text, _ = _syllabus_text(path)
    year = _year_hint(text)
    course = _course_of(path, text)
    today_ = today()
    out, seen = [], set()
    for raw in text.splitlines():
        # A markdown table row carries the deadline in one cell; the rest is week number and topic.
        cells = [c.strip() for c in raw.split("|")] if "|" in raw else [raw.strip().lstrip("-*#> ").strip()]
        for cell in cells:
            if not cell or not _KEY.search(cell) or not _dates_in(cell, today_, year):
                continue
            line = cell
            for d in _dates_in(line, today_, year):
                title = re.sub(r"\s+", " ", line).strip(" .:;")[:90]
                key = (title.lower(), d)
                if key in seen:
                    continue
                seen.add(key)
                out.append({"title": title, "due": d.isoformat(), "course": course, "source": path.name})
    return out


def syllabus_deadlines(path: str = "") -> dict:
    """Scan syllabi (*.md/*.txt/*.pdf in the knowledge folder, or one file/folder given) for dated due/exam/quiz lines and write proposals to data/deadlines_proposed.yaml. Never edits deadlines.yaml; use deadlines_add to accept one."""
    root = Path(path) if path else PATHS.knowledge
    if not root.exists():
        return {"error": f"{root} does not exist", "proposed": 0}
    candidates = [root] if root.is_file() else sorted(p for ext in ("*.md", "*.txt", "*.pdf") for p in root.rglob(ext))
    existing = {(x["title"].lower(), x["due"]) for x in _deadlines()}
    proposals, files, skipped = [], [], []
    for f in candidates:
        text, why = _syllabus_text(f)
        if why:
            skipped.append({"file": f.name, "reason": why})
            continue
        # Only files that look like syllabi; a DCF note with "final value" and a date is not a deadline.
        if not root.is_file() and not re.search(r"syllab|schedule|course|class", f.name + text[:400], re.I):
            continue
        files.append(f)
        for p in scan_syllabus(f, text=text):
            if (p["title"].lower(), to_date(p["due"])) not in existing:
                proposals.append(p)
    proposals.sort(key=lambda p: (p["due"], p["course"]))
    out = PATHS.data / "deadlines_proposed.yaml"
    out.write_text(yaml.safe_dump(proposals, sort_keys=False, allow_unicode=True))
    audit.log("calendar", 1, "syllabus_deadlines", {"files": len(files), "proposed": len(proposals), "skipped": len(skipped)})
    return {"files_scanned": [f.name for f in files], "skipped": skipped, "proposed": len(proposals),
            "proposals": proposals[:40], "path": str(out),
            "note": "Proposals only. Accept one with deadlines_add(title, due, course)."}
