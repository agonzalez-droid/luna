"""Training and nutrition log. Offline; three weeks of fixture logs dated relative to a pinned Sunday.

Fixture dates are `__D<n>__` = TODAY minus n days. TODAY is a Sunday so D0..D6 is "this week",
D7..D13 last week, D14..D20 the week before.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from luna.core import audit
from luna.skills import training as tr

FIX = Path(__file__).parent / "fixtures" / "training"
TODAY = date(2026, 11, 1)   # a Sunday


def _fill(text: str) -> str:
    return re.sub(r"__D(\d+)__", lambda m: (TODAY - timedelta(days=int(m.group(1)))).isoformat(), text)


@pytest.fixture
def logs(monkeypatch, tmp_path):
    d = tmp_path / "training"
    d.mkdir()
    for name in ("workouts.jsonl", "meals.jsonl"):
        (d / name).write_text(_fill((FIX / name).read_text()))
    monkeypatch.setattr(tr, "TRAINING_DIR", d)
    monkeypatch.setattr(tr, "WORKOUTS", d / "workouts.jsonl")
    monkeypatch.setattr(tr, "MEALS", d / "meals.jsonl")
    monkeypatch.setattr(tr, "today", lambda: TODAY)
    monkeypatch.setattr(tr, "_now", lambda: datetime(2026, 11, 1, 7, 30, tzinfo=tr.TZ_LOCAL))
    return d


def test_parse_workout_shapes():
    ex, un = tr.parse_workout("bench 3x5 185, squat 5x5 @ 225 lb, pullups 3x8, ran 2 miles 16:30 and some stretching")
    assert [e["name"] for e in ex] == ["bench", "squat", "pullups", "run"]
    assert ex[0] == {"name": "bench", "kind": "strength", "sets": 3, "reps": 5, "weight": 185.0, "unit": "lb"}
    assert ex[1]["weight"] == 225.0 and ex[2]["weight"] is None
    assert ex[3]["kind"] == "cardio" and ex[3]["miles"] == 2.0 and ex[3]["seconds"] == 990
    assert un == ["some stretching"]
    ex, _ = tr.parse_workout("ohp 95 3x5; rowed 2000m in 8:05; walked 30 min; deadlift 1x5 140kg")
    assert ex[0]["weight"] == 95.0 and ex[0]["sets"] == 3
    assert ex[1]["name"] == "row" and ex[1]["miles"] == pytest.approx(1.24, abs=0.01)
    assert ex[2]["seconds"] == 1800 and ex[2]["distance"] is None
    assert ex[3]["unit"] == "kg"


def test_log_workout_appends_and_audits(logs):
    before = len(tr._read(tr.WORKOUTS))
    r = tr.log_workout("bench 3x5 190, gibberish here")
    assert r["logged"] and r["exercises"] == ["bench"] and r["sets"] == 3 and r["unparsed"] == ["gibberish here"]
    recs = tr._read(tr.WORKOUTS)
    assert len(recs) == before + 1 and recs[-1]["raw"] == "bench 3x5 190, gibberish here"
    assert audit.recent(1)[0]["action"] == "log_workout"
    assert "error" in tr.log_workout("   ")


def test_log_meal_tags(logs):
    assert tr.log_meal("eggs and toast")["tag"] == "breakfast"           # 07:30 pinned
    assert tr.log_meal("dinner: tacos")["tag"] == "dinner"               # explicit prefix wins
    assert tr.log_meal("apple", tag="snack")["tag"] == "snack"
    recs = tr._read(tr.MEALS)
    assert recs[-2]["text"] == "tacos" and recs[-1]["text"] == "apple"
    assert tr._infer_tag(12) == "lunch" and tr._infer_tag(19) == "dinner" and tr._infer_tag(23) == "snack"
    # no nutrition math anywhere in a meal record
    assert not any(k in recs[-1] for k in ("calories", "kcal", "protein", "macros"))


def test_training_week_this_week(logs):
    w = tr.training_week(0)
    assert w["week_start"] == "2026-10-26" and w["week_end"] == "2026-11-01"
    assert w["sessions"] == 4 and w["days_trained"] == 4 and w["total_sets"] == 21
    assert w["run_miles"] == pytest.approx(5.11, abs=0.01)
    assert {p["exercise"] for p in w["prs"]} == {"bench", "squat", "ohp", "deadlift", "row"}
    bench = next(p for p in w["prs"] if p["exercise"] == "bench")
    assert bench["weight"] == 185.0 and bench["reps"] == 5 and bench["previous_best"] == 900.0 and not bench["first_time"]
    assert w["week_streak"] == 3 and w["meals_logged"] == 6
    assert w["unparsed"] == ["some mobility work"]


def test_training_week_back_and_empty(logs):
    w = tr.training_week(1)
    assert w["sessions"] == 4 and w["week_streak"] == 2
    assert {p["exercise"] for p in w["prs"]} == {"bench", "squat", "ohp", "deadlift"}
    assert tr.training_week(2)["prs"] and all(p["first_time"] for p in tr.training_week(2)["prs"])
    empty = tr.training_week(5)
    assert empty["sessions"] == 0 and empty["week_streak"] == 0 and empty["prs"] == []


def test_training_summary(logs):
    s = tr.training_summary()
    assert s.startswith("Training: 4 sessions on 4 days, 21 sets, 5.1 mi. Streak 3w.")
    assert "PRs: " in s and "bench 185x5" in s and "Meals logged: 6." in s and "some mobility work" in s


def test_training_summary_no_log(monkeypatch, tmp_path):
    monkeypatch.setattr(tr, "WORKOUTS", tmp_path / "none.jsonl")
    monkeypatch.setattr(tr, "MEALS", tmp_path / "none2.jsonl")
    assert tr.training_summary().startswith("Training: no log yet")
