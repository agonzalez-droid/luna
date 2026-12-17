"""Training and nutrition log: what Andres says he did and ate, summarized weekly.

Nothing medical. No calorie targets, no diet advice, no body-fat estimates, no supplements.
Luna records the words, parses what she can, and counts. The raw text is always kept, so a
line the parser misreads is never lost.

Files (JSONL, one record per line, append-only):
  data/training/workouts.jsonl  {ts, date, raw, exercises: [...], unparsed: [...]}
  data/training/meals.jsonl     {ts, date, tag, text}

Workout text is split on commas / semicolons / " and ". Each piece is matched best-effort:
  strength  "bench 3x5 185", "squat 5x5 @ 225 lb", "pullups 3x8", "ohp 95 3x5", "deadlift 1x5 315kg"
            -> {name, sets, reps, weight, unit}
  cardio    "ran 2 miles 16:30", "run 5k 24:10", "rowed 2000m in 8:05", "biked 10 km 30:00"
            -> {name, distance, unit, time, seconds, miles}
Anything else lands in `unparsed`. A PR is the best single-set weight x reps for an exercise,
compared with every earlier week on record.

## Integration
Tool functions: log_workout, log_meal, training_week, training_summary
Scheduler jobs: training_summary feeds the Sunday weekly review; nothing runs on its own.
Dashboard lines: "Training: N sessions this week, M sets, X mi; streak W weeks".
TOOL_GROUPS keywords: "workout", "lifted", "bench", "squat", "deadlift", "ran ", "run ", "gym",
  "sets", "reps", "ate ", "meal", "breakfast", "lunch", "dinner", "snack", "training", "pr " ->
  (log_workout, log_meal, training_week)
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from ..core.audit import Gate
from ..core.config import PATHS, TZ_LOCAL
from ._common import today

TRAINING_DIR = PATHS.data / "training"
WORKOUTS = TRAINING_DIR / "workouts.jsonl"
MEALS = TRAINING_DIR / "meals.jsonl"

_CARDIO_VERBS = r"(?P<verb>ran|run|jog(?:ged)?|walk(?:ed)?|hike[d]?|bik(?:e|ed)|cycl(?:e|ed)|row(?:ed)?|swam|swim|sprint(?:s|ed)?|elliptical|stairs?)"
_DIST = r"(?P<dist>\d+(?:\.\d+)?)\s*(?P<unit>miles?|mi|km|k|m|meters?|yards?|yd)?\b"
_TIME = r"(?:\s*(?:in\s+)?(?P<time>\d{1,2}:\d{2}(?::\d{2})?))?"
_CARDIO = re.compile(rf"^\s*{_CARDIO_VERBS}\s+{_DIST}{_TIME}\s*$", re.I)
_CARDIO_TIME_ONLY = re.compile(rf"^\s*{_CARDIO_VERBS}\s+(?:for\s+)?(?P<mins>\d+)\s*(?:min|mins|minutes)\s*$", re.I)
# "bench 3x5 185", "bench 3x5 @ 185 lb", "bench 3 x 5 at 185"
_STRENGTH = re.compile(
    r"^\s*(?P<name>[a-z][a-z .'-]*?)\s+(?P<sets>\d+)\s*x\s*(?P<reps>\d+)"
    r"(?:\s*(?:@|at|x|with)?\s*(?P<weight>\d+(?:\.\d+)?)\s*(?P<unit>lbs?|kg|#)?)?\s*$", re.I)
# "bench 185 3x5", "bench 185lb 3x5"
_STRENGTH_W_FIRST = re.compile(
    r"^\s*(?P<name>[a-z][a-z .'-]*?)\s+(?P<weight>\d+(?:\.\d+)?)\s*(?P<unit>lbs?|kg|#)?\s+(?P<sets>\d+)\s*x\s*(?P<reps>\d+)\s*$", re.I)
_TO_MILES = {"mi": 1.0, "mile": 1.0, "miles": 1.0, "km": 0.621371, "k": 0.621371, "m": 0.000621371,
             "meter": 0.000621371, "meters": 0.000621371, "yard": 0.000568182, "yards": 0.000568182, "yd": 0.000568182}
_MEAL_TAGS = ("breakfast", "lunch", "dinner", "snack")
_VERB_BASE = {"ran": "run", "jogged": "jog", "walked": "walk", "hiked": "hike", "biked": "bike", "cycled": "cycle",
              "rowed": "row", "swam": "swim", "sprints": "sprint", "sprinted": "sprint", "stair": "stairs"}


def _verb(v: str) -> str:
    v = v.lower()
    return _VERB_BASE.get(v, v)


# ---- storage --------------------------------------------------------------------------

def _append(path: Path, rec: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue   # a torn line is skipped, not repaired
    return out


def _now() -> datetime:
    return datetime.now(TZ_LOCAL)


# ---- parsing ----------------------------------------------------------------------------

def _seconds(t: str | None) -> int | None:
    if not t:
        return None
    parts = [int(p) for p in t.split(":")]
    return parts[0] * 60 + parts[1] if len(parts) == 2 else parts[0] * 3600 + parts[1] * 60 + parts[2]


def parse_workout(text: str) -> tuple[list[dict], list[str]]:
    """Free text -> (exercises, unparsed pieces). Best effort; never raises."""
    pieces = [p.strip() for p in re.split(r"[,;\n]|\band\b", text) if p.strip()]
    exercises, unparsed = [], []
    for p in pieces:
        m = _CARDIO.match(p)
        if m and m.group("verb") and (m.group("unit") or m.group("time")):
            unit = (m.group("unit") or "miles").lower()
            unit = {"mile": "miles", "mi": "miles", "k": "km", "meter": "m", "meters": "m", "yard": "yd", "yards": "yd"}.get(unit, unit)
            dist = float(m.group("dist"))
            exercises.append({"name": _verb(m.group("verb")), "kind": "cardio", "distance": dist, "unit": unit,
                              "time": m.group("time"), "seconds": _seconds(m.group("time")),
                              "miles": round(dist * _TO_MILES.get(unit, 0.0), 2)})
            continue
        m = _CARDIO_TIME_ONLY.match(p)
        if m:
            exercises.append({"name": _verb(m.group("verb")), "kind": "cardio", "distance": None, "unit": None,
                              "time": None, "seconds": int(m.group("mins")) * 60, "miles": 0.0})
            continue
        m = _STRENGTH.match(p) or _STRENGTH_W_FIRST.match(p)
        if m:
            w = m.group("weight")
            unit = (m.group("unit") or "lb").lower().replace("lbs", "lb").replace("#", "lb") if w else None
            exercises.append({"name": m.group("name").strip().lower(), "kind": "strength", "sets": int(m.group("sets")),
                              "reps": int(m.group("reps")), "weight": float(w) if w else None, "unit": unit})
            continue
        unparsed.append(p)
    return exercises, unparsed


def _infer_tag(hour: int) -> str:
    if 5 <= hour < 11:
        return "breakfast"
    if 11 <= hour < 15:
        return "lunch"
    if 17 <= hour < 22:
        return "dinner"
    return "snack"


# ---- tools --------------------------------------------------------------------------------

def log_workout(text: str) -> dict:
    """Log a workout from free text ("bench 3x5 185, squat 5x5 225, ran 2 miles 16:30"). Raw text is always kept."""
    text = text.strip()
    if not text:
        return {"error": "nothing to log"}
    exercises, unparsed = parse_workout(text)
    now = _now()
    rec = {"ts": now.isoformat(timespec="seconds"), "date": now.date().isoformat(), "raw": text,
           "exercises": exercises, "unparsed": unparsed}
    _append(WORKOUTS, rec)
    Gate().check(1, "log_workout", {"exercises": len(exercises), "unparsed": len(unparsed)})
    names = [e["name"] for e in exercises]
    return {"logged": True, "date": rec["date"], "exercises": names, "sets": sum(e.get("sets", 0) for e in exercises),
            "unparsed": unparsed, "path": str(WORKOUTS)}


def log_meal(text: str, tag: str = "") -> dict:
    """Log what was eaten, in Andres's words. Tag (breakfast/lunch/dinner/snack) is inferred from the time if not given."""
    text = text.strip()
    if not text:
        return {"error": "nothing to log"}
    low = text.lower()
    t = tag.strip().lower()
    for cand in _MEAL_TAGS:   # "lunch: chicken and rice" names its own tag
        if not t and low.startswith(cand):
            t, text = cand, text[len(cand):].lstrip(":- ").strip()
    now = _now()
    if t not in _MEAL_TAGS:
        t = _infer_tag(now.hour)
    rec = {"ts": now.isoformat(timespec="seconds"), "date": now.date().isoformat(), "tag": t, "text": text}
    _append(MEALS, rec)
    Gate().check(1, "log_meal", {"tag": t, "chars": len(text)})
    return {"logged": True, "date": rec["date"], "tag": t, "text": text}


def _week_bounds(weeks_back: int) -> tuple[date, date]:
    t = today() - timedelta(weeks=int(weeks_back))
    start = t - timedelta(days=t.weekday())
    return start, start + timedelta(days=6)


def _best_sets(records: list[dict]) -> dict[str, float]:
    """exercise -> best weight x reps across the records (sets without a weight do not count)."""
    best: dict[str, float] = {}
    for r in records:
        for e in r.get("exercises", []):
            if e.get("kind") == "strength" and e.get("weight"):
                score = float(e["weight"]) * int(e.get("reps", 1))
                if score > best.get(e["name"], 0):
                    best[e["name"]] = score
    return best


def training_week(weeks_back: int = 0) -> dict:
    """One week of training (Mon-Sun; 0 = this week): sessions, sets, run miles, PRs vs earlier weeks, streak."""
    start, end = _week_bounds(weeks_back)
    all_w = [r for r in _read(WORKOUTS) if r.get("date")]
    week = [r for r in all_w if start.isoformat() <= r["date"] <= end.isoformat()]
    prior = [r for r in all_w if r["date"] < start.isoformat()]
    meals = [r for r in _read(MEALS) if start.isoformat() <= r.get("date", "") <= end.isoformat()]

    sets = sum(e.get("sets", 0) for r in week for e in r.get("exercises", []) if e.get("kind") == "strength")
    miles = sum(e.get("miles") or 0.0 for r in week for e in r.get("exercises", []) if e.get("kind") == "cardio")
    cardio_s = sum(e.get("seconds") or 0 for r in week for e in r.get("exercises", []) if e.get("kind") == "cardio")
    best_now, best_prior = _best_sets(week), _best_sets(prior)
    prs = []
    for name, score in best_now.items():
        if score > best_prior.get(name, 0):
            top = max((e for r in week for e in r.get("exercises", []) if e.get("name") == name and e.get("weight")),
                      key=lambda e: float(e["weight"]) * int(e.get("reps", 1)))
            prs.append({"exercise": name, "weight": top["weight"], "reps": top["reps"], "unit": top.get("unit", "lb"),
                        "previous_best": best_prior.get(name), "first_time": name not in best_prior})
    per_ex: dict[str, int] = {}
    for r in week:
        for e in r.get("exercises", []):
            per_ex[e["name"]] = per_ex.get(e["name"], 0) + (e.get("sets") or 1)

    # Streak: consecutive weeks, ending at this one, with at least one session.
    weeks_with = {date.fromisoformat(r["date"]) - timedelta(days=date.fromisoformat(r["date"]).weekday()) for r in all_w}
    streak, cursor = 0, start
    while cursor in weeks_with:
        streak, cursor = streak + 1, cursor - timedelta(days=7)

    return {"week_start": start.isoformat(), "week_end": end.isoformat(), "sessions": len(week),
            "days_trained": len({r["date"] for r in week}), "total_sets": sets, "run_miles": round(miles, 2),
            "cardio_minutes": round(cardio_s / 60), "exercises": per_ex, "prs": prs, "week_streak": streak,
            "meals_logged": len(meals), "unparsed": [u for r in week for u in r.get("unparsed", [])]}


def training_summary() -> str:
    """Short plain-text block on this week's training for the weekly review."""
    w = training_week(0)
    if not w["sessions"]:
        if not WORKOUTS.exists():
            return "Training: no log yet. Say what you did and Luna writes it down."
        return f"Training: nothing logged this week (streak {w['week_streak']}w)."
    line = (f"Training: {w['sessions']} sessions on {w['days_trained']} days, {w['total_sets']} sets"
            + (f", {w['run_miles']:.1f} mi" if w["run_miles"] else "") + f". Streak {w['week_streak']}w.")
    lines = [line]
    if w["prs"]:
        lines.append("  PRs: " + ", ".join(f"{p['exercise']} {p['weight']:g}x{p['reps']}" + (" (new)" if p["first_time"] else "")
                                          for p in w["prs"]))
    if w["meals_logged"]:
        lines.append(f"  Meals logged: {w['meals_logged']}.")
    if w["unparsed"]:
        lines.append(f"  Couldn't parse: {'; '.join(w['unparsed'][:3])}")
    return "\n".join(lines)
