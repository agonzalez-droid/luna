"""Vehicle and home maintenance: mileage and seasonal reminders, warranty dates.

Source of truth is one YAML file Andres maintains by hand: data/upkeep.yaml. Luna reads it,
appends mileage logs and "done" marks (tier 1, audited), and never deletes anything.
`write_template()` drops a commented example at data/upkeep.example.yaml to copy from.

Schema (data/upkeep.yaml):
  vehicles:
    - name: Pilot                 # what Andres calls it; matched case-insensitively, partial ok
      year: 2014
      make: Honda
      model: Pilot
      mileage: 148200             # latest odometer reading
      mileage_as_of: 2026-10-20   # date of that reading
      mileage_log:                # kept by log_mileage; last two entries give miles/day
        - {date: 2026-09-01, miles: 146900}
        - {date: 2026-10-20, miles: 148200}
      items:
        - task: oil change
          every_miles: 5000       # either or both of every_miles / every_months
          every_months: 6
          last_miles: 145000
          last_date: 2026-06-15
  home:
    - task: furnace filter
      every_months: 3
      last_date: 2026-08-01
      season: fall                # optional: spring | summer | fall | winter | a month name/number
  warranties:
    - item: water heater
      expires: 2027-03-01
      notes: Rheem, receipt in the garage drawer

Rules: an item is due by miles when the odometer (now, or projected over `days` at the observed
miles/day, or within `miles_ahead`) reaches last_miles + every_miles; due by date when
last_date + every_months lands inside `days`. An item with no last record is reported as "no record",
not guessed. A seasonal item is due while the calendar is inside its season and it has not been
done this season. Miles/day comes from the last two mileage_log entries; with fewer than two
there is no projection and the summary says so.

## Integration
Tool functions: log_mileage, due_upkeep, warranties_expiring, mark_done, upkeep_summary, write_template
Scheduler jobs: due_upkeep(30) Monday 07:00 into the brief; warranties_expiring(90) first of the month.
Dashboard lines: "Upkeep: N due (first: <vehicle> <task>)", "Warranty: <item> expires in Nd".
TOOL_GROUPS keywords: "mileage", "odometer", "oil change", "maintenance", "upkeep", "tires", "brakes",
  "filter", "warranty", "pilot", "the car" -> (log_mileage, due_upkeep, warranties_expiring, mark_done)
"""
from __future__ import annotations

from datetime import date, timedelta

import yaml

from ..core.audit import Gate
from ..core.config import PATHS
from ._common import to_date, today

UPKEEP = PATHS.data / "upkeep.yaml"
TEMPLATE = PATHS.data / "upkeep.example.yaml"

_SEASONS = {"spring": (3, 4, 5), "summer": (6, 7, 8), "fall": (9, 10, 11), "autumn": (9, 10, 11), "winter": (12, 1, 2)}
_MONTHS = {m: i + 1 for i, m in enumerate(("january", "february", "march", "april", "may", "june", "july",
                                            "august", "september", "october", "november", "december"))}

_TEMPLATE_TEXT = """# Luna upkeep file. Copy to data/upkeep.yaml and edit. Dates are YYYY-MM-DD.
# Luna appends to mileage_log and updates last_* when you say "done"; she never removes lines.
vehicles:
  - name: Pilot                # what you call it in chat
    year: 2014
    make: Honda
    model: Pilot
    mileage: 148200            # latest odometer reading
    mileage_as_of: 2026-10-20
    mileage_log:               # log_mileage keeps this; the last two entries give miles/day
      - {date: 2026-09-01, miles: 146900}
      - {date: 2026-10-20, miles: 148200}
    items:
      - task: oil change
        every_miles: 5000      # either or both of every_miles / every_months
        every_months: 6
        last_miles: 145000
        last_date: 2026-06-15
      - task: tire rotation
        every_miles: 6000
        last_miles: 143000
      - task: registration
        every_months: 12
        last_date: 2026-02-10
home:
  - task: furnace filter
    every_months: 3
    last_date: 2026-08-01
  - task: gutters
    every_months: 12
    season: fall               # spring | summer | fall | winter | a month name or number
    last_date: 2025-11-02
warranties:
  - item: water heater
    expires: 2027-03-01
    notes: Rheem, receipt in the garage drawer
"""


# ---- file -------------------------------------------------------------------------

def _read() -> dict:
    if not UPKEEP.exists():
        return {"vehicles": [], "home": [], "warranties": []}
    try:
        data = yaml.safe_load(UPKEEP.read_text()) or {}
    except yaml.YAMLError:
        return {"vehicles": [], "home": [], "warranties": [], "error": "upkeep.yaml does not parse"}
    if not isinstance(data, dict):
        data = {}
    for k in ("vehicles", "home", "warranties"):
        data[k] = [d for d in (data.get(k) or []) if isinstance(d, dict)]
    return data


def _write(data: dict) -> None:
    UPKEEP.parent.mkdir(parents=True, exist_ok=True)
    UPKEEP.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))


def write_template(path: str = "") -> dict:
    """Write a commented upkeep.example.yaml to copy from. Does not touch upkeep.yaml."""
    p = (PATHS.data / path).resolve() if path else TEMPLATE
    if path and PATHS.data.resolve() not in p.parents:
        return {"error": "path must be under data/"}
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(_TEMPLATE_TEXT)
    return {"written": str(p)}


def _find_vehicle(data: dict, name: str) -> dict | None:
    q = name.strip().lower()
    for v in data["vehicles"]:
        label = " ".join(str(v.get(k, "")) for k in ("name", "year", "make", "model")).lower()
        if q and (q == str(v.get("name", "")).lower() or q in label):
            return v
    return None


# ---- helpers ------------------------------------------------------------------------

def _add_months(d: date, months: int) -> date:
    m = d.month - 1 + int(months)
    y, m = d.year + m // 12, m % 12 + 1
    day = min(d.day, [31, 29 if y % 4 == 0 and (y % 100 or y % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1])
    return date(y, m, day)


def _season_months(season) -> tuple[int, ...]:
    if season is None or season == "":
        return ()
    if isinstance(season, int):
        return (season,) if 1 <= season <= 12 else ()
    s = str(season).strip().lower()
    if s in _SEASONS:
        return _SEASONS[s]
    if s in _MONTHS:
        return (_MONTHS[s],)
    if s[:3] in {k[:3]: k for k in _MONTHS}:
        return (_MONTHS[{k[:3]: k for k in _MONTHS}[s[:3]]],)
    return ()


def miles_per_day(vehicle: dict) -> float | None:
    """Observed rate from the last two mileage_log entries. None until there are two on different days."""
    log = [(to_date(e.get("date")), e.get("miles")) for e in vehicle.get("mileage_log") or [] if isinstance(e, dict)]
    log = sorted((d, float(m)) for d, m in log if d and m is not None)
    if len(log) < 2:
        return None
    d1, m1 = log[-1]
    # Two readings on one day (log_mileage then mark_done) say nothing about a rate; step back.
    prev = [(d, m) for d, m in log[:-1] if d < d1]
    if not prev:
        return None
    d0, m0 = prev[-1]
    if m1 < m0:
        return None
    return (m1 - m0) / (d1 - d0).days


def _item_status(item: dict, t: date, days: int, mileage: float | None, rate: float | None, miles_ahead: int) -> dict | None:
    """One maintenance item -> a due record, or None when it is fine."""
    out = {"task": item.get("task", "?"), "overdue": False, "reason": ""}
    due = False
    if item.get("every_miles") and mileage is not None:
        last = item.get("last_miles")
        if last is None:
            out.update(reason="miles", note="no record of it ever being done")
            due = True
        else:
            at = float(last) + float(item["every_miles"])
            horizon = mileage + (rate * days if rate else 0) + miles_ahead
            out.update(due_at_miles=int(at), miles_left=int(at - mileage))
            if at <= horizon:
                due, out["reason"] = True, "miles"
                out["overdue"] = at <= mileage
    if item.get("every_months"):
        last_d = to_date(item.get("last_date"))
        if last_d is None:
            if not due:
                out.update(reason="date", note="no record of it ever being done")
            due = True
        else:
            due_d = _add_months(last_d, int(item["every_months"]))
            out.update(due_date=due_d.isoformat(), days_left=(due_d - t).days)
            if due_d <= t + timedelta(days=days):
                due = True
                out["reason"] = out["reason"] or "date"
                out["overdue"] = out["overdue"] or due_d < t
    season = _season_months(item.get("season"))
    if season and t.month in season:
        last_d = to_date(item.get("last_date"))
        done_this_season = last_d is not None and (t - last_d).days <= 120 and last_d.month in season
        if not done_this_season:
            due = True
            out["reason"] = out["reason"] or "season"
            out["season"] = str(item.get("season"))
    return out if due else None


# ---- tools --------------------------------------------------------------------------

def log_mileage(vehicle: str, miles: int) -> dict:
    """Record an odometer reading for a vehicle ("Pilot", 148500). Keeps a history to estimate miles/day."""
    data = _read()
    v = _find_vehicle(data, vehicle)
    if v is None:
        return {"error": f"no vehicle matching '{vehicle}' in {UPKEEP.name}",
                "vehicles": [x.get("name") for x in data["vehicles"]]}
    miles = int(miles)
    if v.get("mileage") is not None and miles < int(v["mileage"]):
        return {"error": f"{miles} is below the last reading ({v['mileage']}); not recorded"}
    t = today().isoformat()
    v.setdefault("mileage_log", []).append({"date": t, "miles": miles})
    v["mileage_log"] = v["mileage_log"][-24:]   # two years of monthly readings is plenty
    v["mileage"], v["mileage_as_of"] = miles, t
    _write(data)
    Gate().check(1, "log_mileage", {"vehicle": v.get("name"), "miles": miles})
    rate = miles_per_day(v)
    return {"vehicle": v.get("name"), "miles": miles, "as_of": t,
            "miles_per_day": round(rate, 1) if rate else None}


def due_upkeep(days: int = 30, miles_ahead: int = 500) -> dict:
    """Vehicle and home maintenance due now or within N days / N miles, seasonal items included."""
    data = _read()
    t = today()
    items, notes = [], []
    for v in data["vehicles"]:
        mileage = float(v["mileage"]) if v.get("mileage") is not None else None
        rate = miles_per_day(v)
        if mileage is None:
            notes.append(f"{v.get('name')}: no mileage; log one to get mileage reminders")
        elif rate is None:
            notes.append(f"{v.get('name')}: one odometer reading; log another for a miles/day projection")
        for it in v.get("items") or []:
            if not isinstance(it, dict):
                continue
            s = _item_status(it, t, int(days), mileage, rate, int(miles_ahead))
            if s:
                s["vehicle"] = v.get("name")
                items.append(s)
    for it in data["home"]:
        s = _item_status(it, t, int(days), None, None, 0)
        if s:
            s["vehicle"] = "home"
            items.append(s)
    items.sort(key=lambda i: (not i["overdue"], i.get("days_left", i.get("miles_left", 0))))
    if "error" in data:
        notes.append(data["error"])
    if not UPKEEP.exists():
        notes.append(f"no {UPKEEP.name} yet; run write_template and copy data/upkeep.example.yaml")
    return {"days": int(days), "miles_ahead": int(miles_ahead), "count": len(items),
            "overdue": sum(i["overdue"] for i in items), "items": items, "notes": notes}


def warranties_expiring(days: int = 90) -> dict:
    """Warranties expiring within N days, plus any that already lapsed in the last 30."""
    data = _read()
    t = today()
    out = []
    for w in data["warranties"]:
        exp = to_date(w.get("expires"))
        if exp is None:
            continue
        left = (exp - t).days
        if -30 <= left <= int(days):
            out.append({"item": w.get("item", "?"), "expires": exp.isoformat(), "days_left": left,
                        "expired": left < 0, "notes": w.get("notes", "")})
    out.sort(key=lambda w: w["days_left"])
    return {"days": int(days), "count": len(out), "items": out}


def mark_done(vehicle_or_home: str, task: str, miles: int | None = None, date: str = "") -> dict:
    """Mark a maintenance task done today (or on `date`), for a vehicle by name or for "home"."""
    data = _read()
    when = to_date(date) if date else today()
    if when is None:
        return {"error": f"can't read date '{date}'; use YYYY-MM-DD"}
    q = task.strip().lower()
    if vehicle_or_home.strip().lower() == "home":
        scope, items, name = "home", data["home"], "home"
    else:
        v = _find_vehicle(data, vehicle_or_home)
        if v is None:
            return {"error": f"no vehicle matching '{vehicle_or_home}'", "vehicles": [x.get("name") for x in data["vehicles"]]}
        scope, items, name = "vehicle", v.get("items") or [], v.get("name")
    hit = next((i for i in items if isinstance(i, dict) and q and q in str(i.get("task", "")).lower()), None)
    if hit is None:
        return {"error": f"no task matching '{task}' under {name}", "tasks": [i.get("task") for i in items if isinstance(i, dict)]}
    hit["last_date"] = when.isoformat()
    if scope == "vehicle":
        if miles is not None:
            hit["last_miles"] = int(miles)
            if v.get("mileage") is None or int(miles) > int(v["mileage"]):
                v["mileage"], v["mileage_as_of"] = int(miles), when.isoformat()
                v.setdefault("mileage_log", []).append({"date": when.isoformat(), "miles": int(miles)})
        elif v.get("mileage") is not None:
            hit["last_miles"] = int(v["mileage"])
    _write(data)
    Gate().check(1, "mark_done", {"scope": name, "task": hit.get("task"), "date": when.isoformat(), "miles": miles})
    return {"done": True, "scope": name, "task": hit.get("task"), "date": when.isoformat(), "miles": hit.get("last_miles")}


def upkeep_summary() -> str:
    """Short plain-text block on maintenance and warranties for the brief."""
    due = due_upkeep()
    if not UPKEEP.exists():
        return "Upkeep: no data/upkeep.yaml yet. Copy data/upkeep.example.yaml and fill it in."
    lines = []
    if due["count"]:
        lines.append(f"Upkeep: {due['count']} due, {due['overdue']} overdue.")
        for i in due["items"][:6]:
            if i["reason"] == "miles" and "miles_left" in i:
                how = f"overdue by {-i['miles_left']} mi" if i["overdue"] else f"in {i['miles_left']} mi"
            elif i["reason"] == "date" and "days_left" in i:
                how = f"overdue by {-i['days_left']}d" if i["overdue"] else f"due {i['due_date']}"
            elif i["reason"] == "season":
                how = f"{i['season']} item, not done yet"
            else:
                how = i.get("note", "")
            lines.append(f"  {i['vehicle']}: {i['task']} ({how})")
    else:
        lines.append("Upkeep: nothing due in 30 days.")
    w = warranties_expiring()
    for x in w["items"][:4]:
        lines.append(f"  warranty: {x['item']} {'expired' if x['expired'] else 'expires'} {x['expires']} ({x['days_left']}d)")
    for n in due["notes"][:2]:
        lines.append(f"  note: {n}")
    return "\n".join(lines)
