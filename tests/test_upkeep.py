"""Vehicle and home maintenance. Offline; the fixture YAML is dated against a pinned 2026-10-29."""
from __future__ import annotations

import shutil
from datetime import date
from pathlib import Path

import pytest
import yaml

from luna.core import audit
from luna.skills import upkeep as u

FIX = Path(__file__).parent / "fixtures" / "upkeep" / "upkeep.yaml"
TODAY = date(2026, 10, 29)


@pytest.fixture
def yml(monkeypatch, tmp_path):
    p = tmp_path / "upkeep.yaml"
    shutil.copy(FIX, p)
    monkeypatch.setattr(u, "UPKEEP", p)
    monkeypatch.setattr(u, "TEMPLATE", tmp_path / "upkeep.example.yaml")
    monkeypatch.setattr(u, "today", lambda: TODAY)
    return p


def test_due_upkeep_by_miles_date_and_season(yml):
    d = u.due_upkeep()
    by = {(i["vehicle"], i["task"]): i for i in d["items"]}
    assert set(by) == {("home", "furnace filter"), ("Pilot", "cabin air filter"), ("home", "gutters"),
                       ("Pilot", "registration"), ("Pilot", "tire rotation")}
    assert by[("home", "furnace filter")]["overdue"] and by[("home", "furnace filter")]["days_left"] == -9
    assert by[("Pilot", "tire rotation")]["reason"] == "miles" and by[("Pilot", "tire rotation")]["miles_left"] == 800
    assert by[("Pilot", "registration")]["due_date"] == "2026-11-12"
    assert by[("Pilot", "cabin air filter")]["note"].startswith("no record")
    assert by[("home", "gutters")]["season"] == "fall"
    assert d["overdue"] == 1 and d["items"][0]["task"] == "furnace filter"   # overdue sorts first
    assert d["notes"] == []
    # a wider window pulls the oil change in by date (2026-12-15) and brake fluid stays out
    wide = {i["task"] for i in u.due_upkeep(days=60)["items"]}
    assert "oil change" in wide and "brake fluid" not in wide


def test_miles_per_day_and_projection(yml):
    v = u._read()["vehicles"][0]
    assert u.miles_per_day(v) == pytest.approx(32.5)
    # one reading: no projection, so tire rotation (149000) drops out at 500 mi ahead and is back at 1000
    v["mileage_log"] = v["mileage_log"][-1:]
    assert u.miles_per_day(v) is None
    u._write({"vehicles": [v], "home": [], "warranties": []})
    d = u.due_upkeep(days=30, miles_ahead=500)
    assert "tire rotation" not in {i["task"] for i in d["items"]}
    assert any("one odometer reading" in n for n in d["notes"])
    assert "tire rotation" in {i["task"] for i in u.due_upkeep(days=30, miles_ahead=1000)["items"]}


def test_log_mileage_and_audit(yml):
    r = u.log_mileage("pilot", 148600)
    assert r["vehicle"] == "Pilot" and r["miles"] == 148600 and r["miles_per_day"] == pytest.approx(44.4, abs=0.1)
    data = yaml.safe_load(yml.read_text())
    assert data["vehicles"][0]["mileage"] == 148600 and data["vehicles"][0]["mileage_log"][-1]["miles"] == 148600
    assert "error" in u.log_mileage("pilot", 100)          # odometers do not go backwards
    assert "error" in u.log_mileage("civic", 1)
    assert audit.recent(1)[0]["action"] == "log_mileage"


def test_mark_done_vehicle_and_home(yml):
    r = u.mark_done("Pilot", "tire", miles=148650)
    assert r["done"] and r["miles"] == 148650
    data = yaml.safe_load(yml.read_text())
    item = next(i for i in data["vehicles"][0]["items"] if i["task"] == "tire rotation")
    assert item["last_miles"] == 148650 and item["last_date"] == "2026-10-29"
    assert data["vehicles"][0]["mileage"] == 148650   # a higher reading moves the odometer too
    assert "tire rotation" not in {i["task"] for i in u.due_upkeep()["items"]}
    assert u.mark_done("home", "furnace", date="2026-10-28")["date"] == "2026-10-28"
    assert "furnace filter" not in {i["task"] for i in u.due_upkeep()["items"]}
    assert "error" in u.mark_done("home", "nope") and "error" in u.mark_done("home", "furnace", date="soon")
    # the same-day second reading must not wipe the miles/day estimate
    u.log_mileage("Pilot", 148700)
    assert u.miles_per_day(u._read()["vehicles"][0]) is not None


def test_warranties(yml):
    w = u.warranties_expiring(90)
    assert [x["item"] for x in w["items"]] == ["phone screen", "laptop"]
    assert w["items"][0]["expired"] and w["items"][1]["days_left"] == 47
    assert [x["item"] for x in u.warranties_expiring(200)["items"]][-1] == "water heater"


def test_summary_and_template(yml, tmp_path):
    s = u.upkeep_summary()
    assert s.startswith("Upkeep: 5 due, 1 overdue.")
    assert "furnace filter (overdue by 9d)" in s and "tire rotation (in 800 mi)" in s
    assert "warranty: laptop expires 2026-12-15 (47d)" in s
    t = u.write_template()
    txt = Path(t["written"]).read_text()
    assert txt.startswith("# Luna upkeep file") and yaml.safe_load(txt)["vehicles"][0]["name"] == "Pilot"


def test_no_file_yet(monkeypatch, tmp_path):
    monkeypatch.setattr(u, "UPKEEP", tmp_path / "missing.yaml")
    assert u.due_upkeep()["count"] == 0
    assert "no data/upkeep.yaml yet" in u.upkeep_summary()
    assert "error" in u.log_mileage("Pilot", 1)
