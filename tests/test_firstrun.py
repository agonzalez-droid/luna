"""First-run tooling: doctor, Property Intel wrapper, registry and knowledge seeds.

All offline. conftest points LUNA_HOME at a temp dir; scripts/ is imported
via importlib so each script's module-level ROOT resolves to the real repo.
"""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

import httpx
import pytest

from luna.core.config import PATHS

ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(f"scripts_{name}", ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---- doctor -------------------------------------------------------------------

def test_doctor_runs_offline_and_exits_zero(monkeypatch, capsys):
    def boom(*a, **k):
        raise httpx.ConnectError("offline")
    monkeypatch.setattr(httpx, "get", boom)
    doctor = _load_script("doctor")
    assert doctor.main() == 0
    out = capsys.readouterr().out
    assert "Luna doctor" in out and "What to do next" in out
    assert "Ollama not reachable" in out
    assert "sandbox or proxy may block" in out
    # never leaks a value: the only thing printed about a key is its name and set/not set
    assert "dev-halt-token" not in out


def test_doctor_model_recommendation():
    doctor = _load_script("doctor")
    assert doctor.recommend_model(32)[0] == "qwen2.5:7b"
    assert doctor.recommend_model(12)[0] == "qwen2.5:3b"
    model, warn = doctor.recommend_model(4)
    assert model == "llama3.2:1b" and warn
    assert doctor._model_pulled("llama3.2", ["llama3.2:latest"])
    assert doctor._model_pulled("qwen2.5:7b", ["qwen2.5:7b"])
    assert not doctor._model_pulled("qwen2.5:7b", ["qwen2.5:3b"])


# ---- property intel -----------------------------------------------------------

@pytest.fixture
def spine_db(tmp_path, monkeypatch) -> Path:
    db = tmp_path / "backtest.db"
    with sqlite3.connect(db) as con:
        con.execute("""CREATE TABLE parcel_spine (
            parcel_id TEXT PRIMARY KEY, address TEXT, owner TEXT,
            sig_tax_delinquent INTEGER, sig_code_violation INTEGER, sig_vacant INTEGER,
            sig_probate INTEGER, lien_flag INTEGER, est_value REAL,
            sold_conventional INTEGER, foreclosed INTEGER)""")
        con.executemany("INSERT INTO parcel_spine VALUES (?,?,?,?,?,?,?,?,?,?,?)", [
            ("P1", "1 Main St", "A", 1, 1, 1, 1, 1, 150000.0, 0, 1),
            ("P2", "2 Main St", None, 1, 0, 1, 0, 1, None, 1, 0),
            ("P3", "3 Main St", "C", 0, 0, 0, 0, 0, 90000.0, 0, 0),
            ("P4", "4 Main St", "D", 1, 1, 1, 0, 1, 120000.0, 0, 0),
        ])
        con.execute("CREATE TABLE leads (id INTEGER PRIMARY KEY, parcel_id TEXT)")
        con.execute("INSERT INTO leads VALUES (1, 'P1')")
    monkeypatch.setenv("PROPERTY_DB", str(db))
    return db


def _client():
    from fastapi.testclient import TestClient
    from luna.services.property import service
    return TestClient(service.app)


def test_property_search_orders_by_signal_count(spine_db):
    c = _client()
    r = c.get("/property/search", params={"min_signals": 3, "limit": 20}).json()
    assert r["available"] is True and r["table"] == "parcel_spine"
    ids = [row["parcel_id"] for row in r["rows"]]
    assert ids == ["P1", "P4", "P2"]
    counts = [row["signal_count"] for row in r["rows"]]
    assert counts == sorted(counts, reverse=True) and counts[0] == 5
    assert set(r["signal_columns"]) == {"sig_tax_delinquent", "sig_code_violation", "sig_vacant", "sig_probate", "lien_flag"}
    assert "sold_conventional" not in r["signal_columns"]
    assert c.get("/property/search", params={"min_signals": 6}).json()["rows"] == []


def test_property_explain_and_status(spine_db):
    c = _client()
    r = c.get("/property/explain/P2").json()
    assert r["available"] and r["fields"]["address"] == "2 Main St"
    assert "owner" not in r["fields"] and "est_value" not in r["fields"]   # nulls dropped
    assert r["signal_count"] == 3 and "sig_vacant" in r["signals"]
    assert c.get("/property/explain/NOPE").status_code == 404
    s = c.get("/property/status").json()
    assert s["available"] and s["parcels"] == 4 and s["parcels_with_3plus_signals"] == 3
    assert s["outcome_columns"] == {"sold_conventional": 1, "foreclosed": 1}
    assert s["tables"]["leads"] == 1
    assert c.get("/health").json()["read_only"] is True


def test_property_missing_db_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.setenv("PROPERTY_DB", str(tmp_path / "nope.db"))
    c = _client()
    assert c.get("/property/status").json()["available"] is False
    r = c.get("/property/search").json()
    assert r["available"] is False and r["rows"] == [] and "PROPERTY_DB" in r["note"]
    assert c.get("/property/explain/P1").json()["available"] is False


def test_property_skills_degrade_without_service(monkeypatch):
    from luna.skills import property as ps

    def boom(*a, **k):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(httpx, "get", boom)
    assert ps.property_status()["available"] is False
    assert ps.property_search()["rows"] == []
    assert "not reachable" in ps.property_explain("P1")["error"]


def test_property_skills_registered_in_tool_server():
    from luna.tools import server
    assert {"property_status", "property_search", "property_explain"} <= set(server.SKILLS)
    assert not any(n in server.SKILLS for n in ("property_contact", "property_outreach"))


# ---- seed_registry ------------------------------------------------------------

def test_seed_registry_idempotent_with_graveyard():
    from luna.skills import registry_skill
    seed = _load_script("seed_registry")
    first = seed.seed()
    assert "core" in first["added"] and "social_sentiment_direction" in first["added"]
    n1 = sum(first["counts"].values())
    second = seed.seed()
    assert second["added"] == []
    assert sum(second["counts"].values()) == n1
    names = {h["name"] for h in registry_skill.list_hypotheses()}
    assert {"core", "momentum_12_1", "reversal_1m", "value_ey", "quality_gp_assets", "low_vol",
            "earnings_drift", "insider_cluster", "risk_factor_change_10k", "regime_gate_reduces_dd"} <= names
    grave = registry_skill.list_hypotheses(status="graveyard")
    assert [g["name"] for g in grave] == ["social_sentiment_direction"]
    assert "volatility not direction" in grave[0]["notes"]
    core = next(h for h in registry_skill.list_hypotheses() if h["name"] == "core")
    assert core["horizon_days"] == 90 and core["test_stat_min"] == 2.0 and "Sharpe" in core["decision_rule"]


# ---- seed_knowledge -----------------------------------------------------------

def test_seed_knowledge_writes_luna_docs_and_indexes(tmp_path):
    from luna.skills import knowledge
    seed = _load_script("seed_knowledge")
    sd = tmp_path / "StudyDesk"
    sd.mkdir()
    (sd / "valuation-notes.md").write_text("# WACC\nCost of equity via CAPM. Terminal value by Gordon growth.\n")
    assert seed.main(["--studydesk", str(sd)]) == 0
    luna_dir = PATHS.knowledge / "luna"
    assert {p.name for p in luna_dir.iterdir()} >= {"luna-blueprint-condensed.md", "SETUP.md", "STATUS.md"}
    assert (PATHS.knowledge / "studydesk" / "valuation-notes.md").exists()
    hits = knowledge.search("limits file")
    assert hits and any("limits" in h["chunk"].lower() for h in hits)
    assert knowledge.search("Gordon growth terminal value")[0]["doc"].startswith("studydesk/")
    # idempotent: second run rewrites nothing and re-indexes nothing
    docs2 = seed.seed_luna_docs()
    assert docs2["written"] == []
    sd2 = seed.seed_studydesk(sd)
    assert sd2["copied"] == 0 and sd2["unchanged"] == 1
    assert knowledge.index()["indexed"] == 0


def test_property_date_columns_count_as_signals(tmp_path, monkeypatch):
    """tarrant-backtest stores signals as observation dates, not int flags."""
    import sqlite3
    from luna.services.property import service as ps
    db = tmp_path / "bt.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE parcels (parcel_id TEXT, absentee_flag INTEGER, tax_delinquent_date TEXT, "
                "code_violation_date TEXT, probate_date TEXT, sold_conventional_date TEXT, sold_conventional INTEGER)")
    con.executemany("INSERT INTO parcels VALUES (?,?,?,?,?,?,?)", [
        ("A", 1, "2024-01-01", "2024-02-01", None, None, 0),
        ("B", 0, "2024-01-01", "2024-02-01", "2024-03-01", "2024-09-01", 1),
        ("C", 0, None, "", None, None, 0),
    ])
    con.commit(); con.close()
    monkeypatch.setenv("PROPERTY_DB", str(db))
    st = ps.status()
    assert set(st["signal_columns"]) == {"absentee_flag", "tax_delinquent_date", "code_violation_date", "probate_date"}
    assert st["parcels_per_signal"]["code_violation_date"] == 2      # '' is not a signal
    assert st["parcels_with_3plus_signals"] == 2
    rows = ps.search(min_signals=3, limit=10)["rows"]
    assert [r["parcel_id"] for r in rows] == ["A", "B"] or [r["parcel_id"] for r in rows] == ["B", "A"]
