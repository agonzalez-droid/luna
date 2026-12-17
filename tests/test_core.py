"""Core tests: limits signing, store point-in-time, gate, llm fallback. Offline."""
import os
from datetime import datetime, timedelta

import pandas as pd
import pytest

from luna.core import limits as L
from luna.core.store import Store
from luna.core import audit


def test_limits_sign_and_tamper(tmp_path):
    p = tmp_path / "limits.yaml"
    lim = L.write_limits({"signed_by": "Test", "mode": "mock"}, path=p)
    assert lim.is_signed and lim.mode == "mock"
    loaded = L.load_limits(p)
    assert loaded.sha256 == lim.sha256
    assert loaded.frac["max_drawdown"] == 0.20
    # Roth rule overrides anything typed
    lim2 = L.write_limits({"signed_by": "T", "leverage_allowed": True, "account_type": "roth_ira"}, path=p)
    assert L.load_limits(p).leverage_allowed is False
    # tamper -> halt, not defaults
    p.write_text(p.read_text().replace("max_drawdown_pct: 20.0", "max_drawdown_pct: 90.0"))
    with pytest.raises(L.LimitsError):
        L.load_limits(p)


def test_limits_missing_strict(tmp_path):
    with pytest.raises(L.LimitsError):
        L.load_limits(tmp_path / "nope.yaml")
    assert L.load_limits(tmp_path / "nope.yaml", strict=False).mode == "paper"


def test_store_point_in_time(tmp_path):
    s = Store(root=tmp_path)
    t0 = datetime(2026, 1, 10)
    df1 = pd.DataFrame({"ticker": ["AAA"], "as_of": ["2025-12-31"], "value": [100.0], "known_at": [t0]})
    df2 = pd.DataFrame({"ticker": ["AAA"], "as_of": ["2025-12-31"], "value": [95.0], "known_at": [t0 + timedelta(days=30)]})
    assert s.append("facts", df1, ["ticker"]) == 1
    assert s.append("facts", df2, ["ticker"]) == 1
    assert s.append("facts", df2, ["ticker"]) == 0  # dedupe
    latest = s.latest("facts", ["ticker"])
    assert latest.value.iloc[0] == 95.0
    asof = s.latest("facts", ["ticker"], known_before="2026-01-15")
    assert asof.value.iloc[0] == 100.0  # restatement invisible before it was known
    assert "facts" in s.summary()


def test_gate_tiers(tmp_path, monkeypatch):
    monkeypatch.setattr(audit, "_conn", lambda path=tmp_path / "a.sqlite": audit.sqlite3.connect(path) if False else _mk(tmp_path))
    g = audit.Gate(timeout_minutes=5)
    assert g.check(0, "read")["allowed"]
    assert g.check(1, "log")["allowed"]
    with pytest.raises(audit.GateError):
        g.check(3, "trade")
    req = g.check(2, "send email", {"to": "x"})
    rid = req["pending_id"]
    assert not g.confirm(rid, by_user_id="stranger", allowed_user_id="andres")
    assert g.confirm(rid, by_user_id="andres", allowed_user_id="andres")
    assert g.is_confirmed(rid)
    assert not g.confirm(rid, "andres", "andres")  # already consumed
    assert any(r["outcome"] == "confirmed" for r in audit.recent())


def _mk(tmp_path):
    con = audit.sqlite3.connect(tmp_path / "a.sqlite")
    con.execute("""CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY, ts TEXT, actor TEXT, tier INTEGER, action TEXT, detail TEXT, outcome TEXT)""")
    con.execute("""CREATE TABLE IF NOT EXISTS pending (id TEXT PRIMARY KEY, created TEXT, expires TEXT, tier INTEGER, action TEXT, detail TEXT, status TEXT)""")
    return con


def test_llm_never_blocks(monkeypatch):
    from luna.core import llm
    monkeypatch.setattr(llm, "_ollama", lambda p, s: None)
    monkeypatch.setattr(llm, "_claude", lambda p, s, **kw: None)
    r = llm.ask("hello", tier="heavy")
    assert r["route"] == "stub" and "hello" in r["text"]
    j = llm.ask_json("give json")
    assert "_raw" in j


# ---- point-in-time store: re-downloads are not revisions ---------------------

def _px(as_of, close, known_at):
    return pd.DataFrame({"ticker": ["AAPL"], "as_of": [as_of], "close": [close], "known_at": [known_at]})


def test_store_skips_unchanged_redownload(tmp_path):
    s = Store(root=tmp_path)
    assert s.append("prices", _px("2026-01-02", 100.0, "2026-01-03T01:00:00Z"), ["ticker"]) == 1
    # Same bar pulled again the next night: nothing new was learned, nothing stored.
    assert s.append("prices", _px("2026-01-02", 100.0, "2026-01-04T01:00:00Z"), ["ticker"]) == 0
    assert len(pd.read_parquet(tmp_path / "prices.parquet")) == 1


def test_store_keeps_true_revisions(tmp_path):
    s = Store(root=tmp_path)
    s.append("prices", _px("2026-01-02", 100.0, "2026-01-03T01:00:00Z"), ["ticker"])
    assert s.append("prices", _px("2026-01-02", 101.5, "2026-01-04T01:00:00Z"), ["ticker"]) == 1
    old = s.latest("prices", ["ticker"], known_before="2026-01-03T12:00:00")
    new = s.latest("prices", ["ticker"])
    assert float(old.close.iloc[0]) == 100.0 and float(new.close.iloc[0]) == 101.5


def test_store_compact_collapses_duplicate_vintages(tmp_path):
    s = Store(root=tmp_path)
    rows = pd.concat([_px("2026-01-02", 100.0, f"2026-01-{d:02d}T01:00:00Z") for d in range(3, 13)]
                     + [_px("2026-01-02", 99.0, "2026-01-13T01:00:00Z")], ignore_index=True)
    rows["as_of"] = pd.to_datetime(rows["as_of"]); rows["known_at"] = pd.to_datetime(rows["known_at"], utc=True).dt.tz_convert(None)
    rows.to_parquet(tmp_path / "prices.parquet", index=False)   # the old bloated layout
    assert s.compact("prices", ["ticker"]) == (11, 2)
    assert s.compact("prices", ["ticker"]) == (2, 2)
    assert float(s.latest("prices", ["ticker"]).close.iloc[0]) == 99.0


def test_health_write_survives_concurrent_writers(tmp_path):
    """Many threads heartbeating one file must not raise and must leave valid JSON."""
    import threading
    from luna.core.logging import Health
    h = Health("shared", path=tmp_path / "shared.json")
    errors = []

    def hammer(i):
        try:
            for _ in range(30):
                h.ok(last_job=f"t{i}")
                h.heartbeat()
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    ts = [threading.Thread(target=hammer, args=(i,)) for i in range(6)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert not errors
    assert h.read()["service"] == "shared"
    assert not list(tmp_path.glob("*.tmp"))
