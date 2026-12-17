"""Model document writer tests. Offline; conftest's temp LUNA_HOME is the PATHS root.

Fixture records are small JSON files written into PATHS.records per test and removed after,
so the order of tests does not matter and nothing real is read.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from luna.core import audit
from luna.core.config import PATHS
from luna.core.limits import write_limits
from luna.skills import model_doc, registry_skill

FIX = Path(__file__).parent / "fixtures" / "model_doc"


def _unlink(p):
    try:
        p.unlink()
    except (PermissionError, FileNotFoundError):   # Windows holds sqlite/log handles a little longer
        pass


def _clean():
    for p in PATHS.records.glob("*.json"):
        _unlink(p)
    for p in (PATHS.registry_db, PATHS.limits_file, PATHS.home / "docs" / model_doc.DOC_NAME):
        if p.exists():
            _unlink(p)
    shutil.rmtree(PATHS.store, ignore_errors=True)
    PATHS.store.mkdir(parents=True, exist_ok=True)


@pytest.fixture
def empty_home():
    _clean()
    yield
    _clean()


@pytest.fixture
def populated(empty_home):
    for f in FIX.glob("*.json"):
        shutil.copy(f, PATHS.records / f.name)
    write_limits({"signed_by": "andres-test", "max_drawdown_pct": 15.0})
    registry_skill.log_hypothesis("core", "HRP on the core universe beats SPY on Sharpe", 180, 1.0)
    # one row the quant side would write, with a result attached, in the same table
    from contextlib import closing
    with closing(sqlite3.connect(PATHS.registry_db)) as con, con:   # close it: Windows keeps an open db locked
        con.execute("INSERT INTO hypotheses (created,name,claim,horizon_days,test_stat_min,oos_start,oos_end,"
                    "decision_rule,status,result_json,notes) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    ("2026-09-01T00:00:00+00:00", "momentum", "12-1 momentum adds return", 90, 2.0, "2026-09-01",
                     "2026-12-01", "pass if sharpe >= 2", "fail", json.dumps({"sharpe": 0.4, "backtest_id": "bt_x"}), ""))
    yield


def test_fixture_records_present():
    names = {p.name for p in FIX.glob("*.json")}
    assert any(n.startswith("backtest_") for n in names) and any(n.startswith("redteam_") for n in names)


def test_write_model_doc_from_live_sources(populated):
    path = Path(model_doc.write_model_doc())
    assert path.name == model_doc.DOC_NAME and path.parent == PATHS.home / "docs"
    md = path.read_text()
    # limits: values, hash, signer, source file
    assert "signed_by: andres-test" in md and "limits.yaml" in md and "| max_drawdown_pct | 15 |" in md
    assert "sha256 `" in md
    # backtests: newest first with the in-sample label and the source file
    assert md.index("20261020T090000_newer1") < md.index("20261001T090000_older1")
    assert "IN-SAMPLE" in md and "point-in-time;" in md
    assert "(source: backtest_20261020T090000_newer1.json)" in md
    assert "sharpe 1.1" in md and "max_drawdown -0.08" in md
    # hypotheses: every row and its status/result
    assert "| core | registered |" in md and "| momentum | fail |" in md and "sharpe 0.4" in md
    # red team
    assert "7/8 scenarios passed" in md and "| gap_down_30 | NO |" in md and "| drawdown_40 | yes |" in md
    assert "redteam_20261019T070000_rt0001.json" in md
    # methodology quoted from code, regime rules included
    assert "regime.py, module docstring" in md and "stress      vix >= 30" in md
    assert "Black-Litterman" in md and "Hierarchical Risk Parity" in md
    # duties cite the blueprint sections
    assert "§5.2" in md and "§6.2" in md and "§9" in md and "The Trader proposes. The Risk Officer disposes." in md
    # limitations pulled from STATUS.md
    assert "## 6. Known limitations" in md and "rules-based with thresholds chosen by reasoning" in md
    # change log lists record ids by kind
    assert "- backtest: 2 record(s)" in md and "- redteam: 1 record(s)" in md and "`20261019T070000_rt0001`" in md
    # audit row
    row = next(r for r in audit.recent(5) if r["action"] == "write_model_doc")
    assert row["tier"] == 1


def test_no_placeholder_numbers_when_sources_missing(empty_home):
    md, facts = model_doc.build_model_doc()
    assert md.count("not available") >= 5
    assert "Limits: not available" in md and "limits file missing" in md
    assert "Backtests: not available" in md and "Registry: not available" in md and "Red team: not available" in md
    assert "Store: not available" in md and "Records: not available" in md
    assert facts["n_backtests"] == 0 and facts["redteam"] is None and facts["limits_sha256"] is None
    # the doc is still complete in structure
    for h in ("## 1. Purpose", "## 2. Data", "## 3. Methodology", "## 4. Limits", "## 5. Validation", "## 6. Known", "## 7. Change log"):
        assert h in md


def test_tampered_limits_is_reported_not_defaulted(empty_home):
    write_limits({"signed_by": "andres-test"})
    PATHS.limits_file.write_text(PATHS.limits_file.read_text().replace("max_drawdown_pct: 20.0", "max_drawdown_pct: 90.0"))
    md, _ = model_doc.build_model_doc()
    assert "hash mismatch" in md and "| max_drawdown_pct |" not in md


def test_store_summary_in_data_section(populated):
    import pandas as pd
    from luna.core.store import Store
    s = Store(root=PATHS.store)
    s.append("prices", pd.DataFrame({"ticker": ["AAA", "AAA"], "as_of": ["2026-10-01", "2026-10-02"],
                                     "close": [1.0, 2.0], "known_at": ["2026-10-02T01:00:00", "2026-10-03T01:00:00"]}), ["ticker"])
    md, _ = model_doc.build_model_doc()
    assert "| prices | 2 | 2026-10-01 | 2026-10-02 |" in md


def test_summary_is_ten_lines(populated):
    model_doc.write_model_doc()
    s = model_doc.model_doc_summary()
    lines = s.splitlines()
    assert len(lines) == 10 and lines[0] == "Model document"
    assert "signed_by andres-test" in s and "max_drawdown 15%" in s
    assert "Latest backtest 20261020T090000_newer1" in s and "2 on file" in s
    assert "Red team: 7/8 passed" in s
    assert "Registry: fail 1, registered 1" in s


def test_summary_without_doc_says_so(empty_home):
    s = model_doc.model_doc_summary()
    assert "never written" in s and "not available" in s and len(s.splitlines()) == 10
