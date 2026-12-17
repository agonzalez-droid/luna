"""Corporate actions: parser, no-key behaviour, store round-trip, split adjustment, validator notes."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from luna.core import Store
from luna.services.collector import corporate_actions as ca
from luna.services.collector.validate import check_splits, validate

FIXTURE = Path(__file__).parent / "fixtures" / "collector" / "corporate_actions.json"
KNOWN = datetime(2024, 8, 1, tzinfo=timezone.utc)


def _payload() -> dict:
    return json.loads(FIXTURE.read_text())


def _bars(ticker: str, days: pd.DatetimeIndex, closes) -> pd.DataFrame:
    closes = np.asarray(closes, dtype=float)
    return pd.DataFrame({"ticker": ticker, "as_of": days, "open": closes, "high": closes * 1.01,
                         "low": closes * 0.99, "close": closes, "volume": 1_000,
                         "known_at": datetime.now(timezone.utc)})


# ------------------------------------------------------------------ parse

def test_parse_alpaca_fixture_shape_and_drops():
    df = ca.parse_alpaca(_payload(), known_at=KNOWN)
    assert list(df.columns) == ca.COLUMNS
    # BAD (unparseable rate) and NOEX (no ex_date) are dropped, never guessed.
    assert sorted(df["ticker"]) == ["AAPL", "BRK-B", "NVDA", "XYZ"]
    nvda = df[df["ticker"] == "NVDA"].iloc[0]
    assert nvda["action"] == "forward_split" and nvda["ratio"] == 10.0 and pd.isna(nvda["amount"])
    assert nvda["as_of"] == pd.Timestamp("2024-06-10")           # as_of is the ex-date
    assert pd.isna(df[df["ticker"] == "BRK-B"].iloc[0]["payable_date"])   # optional field missing is fine
    xyz = df[df["ticker"] == "XYZ"].iloc[0]
    assert xyz["action"] == "reverse_split" and xyz["ratio"] == pytest.approx(1 / 3)
    aapl = df[df["ticker"] == "AAPL"].iloc[0]
    assert aapl["action"] == "cash_dividend" and aapl["amount"] == 0.25 and pd.isna(aapl["ratio"])
    assert (df["known_at"] == KNOWN).all()


def test_parse_alpaca_tolerates_unwrapped_and_empty():
    assert ca.parse_alpaca({}).empty
    assert ca.parse_alpaca({"corporate_actions": {}}).empty
    unwrapped = {"forward_splits": [{"symbol": "A", "new_rate": 2, "old_rate": 1, "ex_date": "2024-01-02"}]}
    df = ca.parse_alpaca(unwrapped)
    assert len(df) == 1 and df.loc[0, "ratio"] == 2.0
    zero = {"corporate_actions": {"forward_splits": [{"symbol": "A", "new_rate": 2, "old_rate": 0, "ex_date": "2024-01-02"}]}}
    assert ca.parse_alpaca(zero).empty


# ------------------------------------------------------------------ fetch

def test_fetch_without_key_is_empty_with_note_and_no_http(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", "")
    monkeypatch.setenv("ALPACA_API_SECRET", "")
    monkeypatch.setattr(ca.httpx, "get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no HTTP without a key")))
    df, note = ca.fetch(["AAPL"])
    assert df.empty and list(df.columns) == ca.COLUMNS
    assert "no Alpaca key" in note and "no fallback" in note


def test_fetch_with_key_pages_and_parses(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_API_SECRET", "s")
    calls = []

    class R:
        def __init__(self, payload): self._p = payload
        def json(self): return self._p
        def raise_for_status(self): return None

    page1 = _payload()
    page1["next_page_token"] = "t2"
    page2 = {"corporate_actions": {"cash_dividends": [{"symbol": "MSFT", "rate": 0.75, "ex_date": "2024-08-15"}]},
             "next_page_token": None}

    def fake_get(url, headers=None, params=None, timeout=None):
        calls.append(dict(params))
        assert url == ca.ALPACA_CA_URL and headers["APCA-API-KEY-ID"] == "k"
        return R(page2 if params.get("page_token") == "t2" else page1)

    monkeypatch.setattr(ca.httpx, "get", fake_get)
    df, note = ca.fetch(["AAPL", "BRK-B"], start=date(2024, 1, 1), end=date(2024, 12, 31))
    assert len(calls) == 2 and calls[0]["symbols"] == "AAPL,BRK.B" and "forward_split" in calls[0]["types"]
    assert "MSFT" in set(df["ticker"]) and len(df) == 5
    assert "5 row(s)" in note


def test_pull_helper_stores_and_counts(monkeypatch, tmp_path):
    store = Store(root=tmp_path)
    counts, issues = {}, []
    monkeypatch.setattr(ca, "fetch", lambda universe, start=None, end=None: (ca.parse_alpaca(_payload(), KNOWN), "ok"))
    df = ca._pull_corporate_actions(["NVDA", "AAPL"], store, counts, issues)
    assert counts[ca.DATASET] == 4 and issues == [] and len(df) == 4
    assert ca._pull_corporate_actions(["NVDA"], store, counts, issues) is not None and counts[ca.DATASET] == 0  # dedup
    # A fetch failure is an issue, not a crash.
    monkeypatch.setattr(ca, "fetch", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert ca._pull_corporate_actions(["NVDA"], store, counts, issues).empty
    assert issues and "fetch failed" in issues[0]


def test_store_round_trip_point_in_time(tmp_path):
    store = Store(root=tmp_path)
    df = ca.parse_alpaca(_payload(), known_at=KNOWN)
    assert store.append(ca.DATASET, df, ca.KEYS) == 4
    back = store.latest(ca.DATASET, ca.KEYS)
    assert len(back) == 4 and set(back["action"]) == {"forward_split", "reverse_split", "cash_dividend"}
    assert store.latest(ca.DATASET, ca.KEYS, known_before="2024-01-01").empty   # not known yet


# ----------------------------------------------------------------- adjust

def test_adjust_prices_back_adjusts_before_ex_date_only():
    days = pd.bdate_range("2024-06-03", periods=10)          # 2024-06-10 is the 6th day
    closes = [1200.0] * 5 + [120.0] * 5                       # 10:1 split on 06-10
    px = _bars("NVDA", days, closes)
    other = _bars("AAPL", days, [100.0] * 10)
    actions = ca.parse_alpaca(_payload(), known_at=KNOWN)
    adj = ca.adjust_prices(pd.concat([px, other], ignore_index=True), actions)
    nv = adj[adj["ticker"] == "NVDA"].reset_index(drop=True)
    assert nv["close"].tolist() == [120.0] * 10                # continuous in today's units
    assert nv.loc[0, "volume"] == 10_000 and nv.loc[9, "volume"] == 1_000
    assert nv.loc[0, "high"] == pytest.approx(1212.0 / 10)
    assert adj[adj["ticker"] == "AAPL"]["close"].tolist() == [100.0] * 10   # dividend row leaves AAPL alone
    assert px["close"].tolist()[0] == 1200.0                   # input untouched


def test_adjust_prices_compounds_and_handles_reverse():
    days = pd.bdate_range("2024-02-26", periods=8)            # 03-04 is day index 5
    px = _bars("BRK-B", days, [800.0] * 5 + [400.0] * 3)
    actions = pd.DataFrame({
        "ticker": ["BRK-B", "BRK-B"], "action": ["forward_split", "forward_split"],
        "as_of": [pd.Timestamp("2024-03-04"), pd.Timestamp("2024-02-28")], "ratio": [2.0, 2.0],
        "amount": [None, None], "known_at": [KNOWN, KNOWN],
    })
    adj = ca.adjust_prices(px, actions)
    # Two 2:1 splits: bars before 02-28 are divided by 4, 02-28..03-01 by 2, after by 1.
    assert adj["close"].tolist() == [200.0, 200.0, 400.0, 400.0, 400.0, 400.0, 400.0, 400.0]
    rev = ca.adjust_prices(_bars("XYZ", pd.bdate_range("2024-07-15", periods=2), [10.0, 30.0]), ca.parse_alpaca(_payload()))
    assert rev["close"].tolist() == [30.0, 30.0]
    assert ca.adjust_prices(px, None).equals(px) and ca.adjust_prices(px, pd.DataFrame()).equals(px)


# --------------------------------------------------------------- validate

def test_validator_flags_possible_split_without_actions():
    today = date(2024, 6, 14)
    days = pd.bdate_range(end=today, periods=70)
    closes = [1200.0] * 65 + [120.0] * 5                       # ex-date = days[65] = 2024-06-10
    assert days[65] == pd.Timestamp("2024-06-10")
    out = validate(_bars("NVDA", days, closes), None, today=today, stale_sessions=1)
    assert not out["ok"] and out["notes"] == []
    assert any("possible split" in i and "NVDA" in i and "no corporate action" in i for i in out["issues"])


def test_validator_downgrades_to_note_with_matching_split():
    today = date(2024, 6, 14)
    days = pd.bdate_range(end=today, periods=70)
    px = _bars("NVDA", days, [1200.0] * 65 + [120.0] * 5)
    actions = ca.parse_alpaca(_payload(), known_at=KNOWN)
    out = validate(px, None, today=today, stale_sessions=1, actions=actions)
    assert out["ok"] and out["issues"] == []
    assert len(out["notes"]) == 1 and "forward_split 10" in out["notes"][0] and "NVDA" in out["notes"][0]


def test_validator_keeps_issue_when_split_does_not_explain_the_move():
    today = date(2024, 6, 14)
    days = pd.bdate_range(end=today, periods=70)
    actions = ca.parse_alpaca(_payload(), known_at=KNOWN)
    # Wrong magnitude: a 10:1 split on file, but the close only halved.
    issues, notes = check_splits(_bars("NVDA", days, [1200.0] * 65 + [600.0] * 5), actions)
    assert issues and not notes
    # Wrong date: the halving is a week before the ex-date.
    issues, notes = check_splits(_bars("NVDA", days, [1200.0] * 60 + [120.0] * 10), actions)
    assert issues and not notes
    # Reverse split (1:3) on 2024-07-16 explains a tripling.
    d2 = pd.bdate_range("2024-07-10", periods=6)             # 07-16 is index 4
    issues, notes = check_splits(_bars("XYZ", d2, [10.0] * 4 + [30.0] * 2), actions)
    assert not issues and len(notes) == 1 and "reverse_split" in notes[0]
    # Dividends are not splits: a halving with only a dividend on file stays an issue.
    issues, _ = check_splits(_bars("AAPL", pd.bdate_range("2024-05-08", periods=4), [100, 100, 50, 50]), actions)
    assert issues
