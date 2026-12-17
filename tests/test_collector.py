"""Collector tests. No network: HTTP is monkeypatched, the Store lives in tmp_path."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd
import pytest

from luna.core import ENV, Health, Store
from luna.services.collector import edgar, fred, prices, run
from luna.services.collector.validate import validate

# ------------------------------------------------------------------ fixtures

SAMPLE_FACTS = {
    "cik": 320193,
    "entityName": "Apple Inc.",
    "facts": {
        "us-gaap": {
            "Revenues": {
                "units": {
                    "USD": [
                        # Original 10-K, then a restatement a year later: same as_of, later known_at.
                        {"start": "2022-09-25", "end": "2023-09-30", "val": 383_285_000_000, "accn": "0000320193-23-000106",
                         "fy": 2023, "fp": "FY", "form": "10-K", "filed": "2023-11-03"},
                        {"start": "2022-09-25", "end": "2023-09-30", "val": 383_300_000_000, "accn": "0000320193-24-000123",
                         "fy": 2024, "fp": "FY", "form": "10-K", "filed": "2024-11-01"},
                        # Q4 duration in the same 10-K: same end, different start.
                        {"start": "2023-07-02", "end": "2023-09-30", "val": 89_498_000_000, "accn": "0000320193-23-000106",
                         "fy": 2023, "fp": "FY", "form": "10-K", "filed": "2023-11-03"},
                    ]
                }
            },
            "CommonStockSharesOutstanding": {
                "units": {"shares": [
                    {"end": "2023-10-20", "val": 15_552_752_000, "accn": "0000320193-23-000106",
                     "fy": 2023, "fp": "FY", "form": "10-K", "filed": "2023-11-03"},
                ]}
            },
            "SomeConceptWeDoNotTrack": {"units": {"USD": [
                {"end": "2023-09-30", "val": 1, "fy": 2023, "fp": "FY", "form": "10-K", "filed": "2023-11-03"}]}},
        }
    },
}

SAMPLE_SUBMISSIONS = {
    "cik": "320193", "name": "Apple Inc.",
    "filings": {"recent": {
        "form": ["8-K", "4", "10-Q", "SC 13G", "10-K"],
        "accessionNumber": ["a1", "a2", "a3", "a4", "a5"],
        "filingDate": ["2024-05-02", "2024-04-20", "2024-02-02", "2024-02-10", "2023-11-03"],
        "acceptanceDateTime": ["2024-05-02T16:31:00.000Z", "2024-04-20T18:00:00.000Z",
                               "2024-02-02T18:05:00.000Z", "2024-02-10T10:00:00.000Z", "2023-11-03T18:08:00.000Z"],
        "primaryDocument": ["d1.htm", "d2.xml", "d3.htm", "d4.htm", "d5.htm"],
        "primaryDocDescription": ["8-K", "FORM 4", "10-Q", "SC 13G", "10-K"],
    }},
}


class FakeResponse:
    def __init__(self, *, json_data=None, text=""):
        self._json, self.text, self.status_code = json_data, text, 200

    def json(self): return self._json
    def raise_for_status(self): return None


def _bars(ticker: str, days: pd.DatetimeIndex, close: float = 100.0) -> pd.DataFrame:
    return pd.DataFrame({"ticker": ticker, "as_of": days, "open": close, "high": close + 1,
                         "low": close - 1, "close": close, "volume": 1_000_000,
                         "known_at": datetime.now(timezone.utc)})


# -------------------------------------------------------------------- EDGAR

def test_parse_company_facts_point_in_time():
    df = edgar.parse_company_facts(SAMPLE_FACTS, "aapl")
    assert set(df["concept"]) == {"Revenues", "CommonStockSharesOutstanding"}
    assert (df["ticker"] == "AAPL").all() and (df["cik"] == 320193).all()
    rev = df[(df["concept"] == "Revenues") & (df["start"] == "2022-09-25")].sort_values("known_at")
    assert len(rev) == 2
    # as_of is the period end; known_at is the filing date of each report, not now.
    assert (rev["as_of"] == pd.Timestamp("2023-09-30")).all()
    assert list(rev["known_at"].dt.date) == [date(2023, 11, 3), date(2024, 11, 1)]
    assert rev["known_at"].dt.tz is not None
    assert list(rev["value"]) == [383_285_000_000.0, 383_300_000_000.0]
    # Quarter and year with the same end survive dedupe because `start` is a key.
    assert df.drop_duplicates(subset=edgar.FACT_KEYS + ["as_of", "known_at"]).shape[0] == len(df)


def test_parse_submissions_filters_forms_and_limits():
    df = edgar.parse_submissions(SAMPLE_SUBMISSIONS, "AAPL", forms=("8-K", "4", "10-K", "10-Q"), limit=3)
    assert list(df["form"]) == ["8-K", "4", "10-Q"]  # SC 13G dropped, 10-K cut by limit
    assert list(df.columns) == edgar.FILING_COLUMNS
    assert df.loc[0, "as_of"] == pd.Timestamp("2024-05-02")
    assert df.loc[0, "known_at"] == pd.Timestamp("2024-05-02T16:31:00Z")


def test_ticker_to_cik_uses_cache(monkeypatch, tmp_path):
    calls = []

    def fake_get(url, **kw):
        calls.append(url)
        return FakeResponse(json_data={"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
                                       "1": {"cik_str": 1067983, "ticker": "BRK-B", "title": "Berkshire"}})

    monkeypatch.setattr(edgar.httpx, "get", fake_get)
    monkeypatch.setattr(edgar, "MIN_INTERVAL_S", 0)
    cache = tmp_path / "cik_map.json"
    assert edgar.ticker_to_cik("aapl", cache_path=cache) == 320193
    assert edgar.ticker_to_cik("BRK.B", cache_path=cache) == 1067983
    assert len(calls) == 1 and calls[0] == edgar.TICKERS_URL
    assert json.loads(cache.read_text())["AAPL"] == 320193
    with pytest.raises(KeyError):
        edgar.ticker_to_cik("NOPE", cache_path=cache)


def test_edgar_requests_carry_user_agent(monkeypatch):
    seen = {}

    def fake_get(url, headers=None, **kw):
        seen["ua"] = headers["User-Agent"]
        return FakeResponse(json_data=SAMPLE_FACTS)

    monkeypatch.setattr(edgar.httpx, "get", fake_get)
    monkeypatch.setattr(edgar, "MIN_INTERVAL_S", 0)
    df = edgar.company_facts(320193, "AAPL")
    assert seen["ua"] == ENV.edgar_user_agent and seen["ua"]
    assert not df.empty


# --------------------------------------------------------------------- FRED

def test_fred_csv_parse_drops_missing():
    text = "observation_date,DGS10\n2024-01-01,.\n2024-01-02,3.95\n2024-01-03,3.91\n"
    df = fred.parse_csv(text, "DGS10", known_at=datetime(2024, 1, 4, tzinfo=timezone.utc))
    assert list(df.columns) == fred.COLUMNS
    assert len(df) == 2 and df["value"].tolist() == [3.95, 3.91]
    assert df["as_of"].iloc[0] == pd.Timestamp("2024-01-02")


def test_fred_fetch_without_key_uses_csv_endpoint(monkeypatch):
    urls = []

    def fake_get(url, **kw):
        urls.append(url)
        return FakeResponse(text="observation_date,X\n2024-01-02,1.0\n")

    monkeypatch.setattr(fred.httpx, "get", fake_get)
    monkeypatch.setenv("FRED_API_KEY", "")
    df = fred.fetch(("DGS10", "UNRATE"))
    assert all("fredgraph.csv" in u for u in urls) and len(urls) == 2
    assert set(df["series"]) == {"DGS10", "UNRATE"}


# ------------------------------------------------------------------- prices

def test_stooq_parse_and_symbols():
    text = "Date,Open,High,Low,Close,Volume\n2024-01-02,185,186,183,185.5,50000000\n"
    df = prices.parse_stooq(text, "brk-b")
    assert df.loc[0, "ticker"] == "BRK-B" and df.loc[0, "close"] == 185.5
    assert prices.parse_stooq("No data", "X").empty
    assert prices._stooq_symbol("BRK-B") == "brk-b.us"
    assert prices._alpaca_symbol("BRK-B") == "BRK.B"


def test_alpaca_parse_dates_and_fallback_selection(monkeypatch):
    payload = {"bars": {"BRK.B": [{"t": "2024-01-02T05:00:00Z", "o": 1, "h": 2, "l": 0.5, "c": 1.5, "v": 10}]}}
    df = prices.parse_alpaca(payload)
    assert df.loc[0, "ticker"] == "BRK-B" and df.loc[0, "as_of"] == pd.Timestamp("2024-01-02")
    monkeypatch.setenv("ALPACA_API_KEY", "")
    monkeypatch.setenv("ALPACA_API_SECRET", "")
    assert not prices.have_alpaca() and "stooq" in prices.source_name()


# ----------------------------------------------------------------- validate

def test_validate_flags_gap_zero_and_stale():
    today = date(2024, 3, 15)  # a Friday
    days = pd.bdate_range(end=today, periods=70)
    good = _bars("GOOD", days)
    # Plant a gap: drop two full weeks in the middle of the last 60 days.
    gap_days = days.difference(days[-25:-15])
    gappy = _bars("GAPPY", gap_days)
    zero = _bars("ZERO", days)
    zero.loc[zero.index[-3], "close"] = 0.0
    stale = _bars("STALE", days[:-4])
    result = validate(pd.concat([good, gappy, zero, stale]), None, today=today, stale_sessions=1)
    assert not result["ok"]
    joined = "\n".join(result["issues"])
    assert "GAPPY gap of" in joined
    assert "close <= 0" in joined and "ZERO" in joined
    assert "STALE stale" in joined
    assert "GOOD" not in joined


def test_validate_clean_frame_and_duplicates():
    today = date(2024, 3, 15)
    days = pd.bdate_range(end=today, periods=70)
    clean = _bars("AAPL", days)
    assert validate(clean, None, today=today, stale_sessions=1) == {"ok": True, "issues": [], "notes": []}
    dup = pd.concat([clean, clean.tail(1)])
    out = validate(dup, None, today=today, stale_sessions=1)
    assert any("duplicate" in i for i in out["issues"])


def test_validate_fred_staleness():
    today = date(2024, 3, 15)
    fr = pd.DataFrame({"series": ["DGS10", "UNRATE"], "as_of": [pd.Timestamp("2024-02-01")] * 2,
                       "value": [4.0, 3.9], "known_at": datetime.now(timezone.utc)})
    out = validate(None, fr, today=today)
    assert out["issues"] == ["fred: DGS10 daily series stale, latest 2024-02-01"]  # monthly UNRATE is fine


# -------------------------------------------------------------------- Store

def test_store_known_before_round_trip(tmp_path):
    store = Store(root=tmp_path)
    older = pd.DataFrame({"ticker": ["AAPL"], "as_of": ["2023-09-30"], "value": [1.0],
                          "known_at": [pd.Timestamp("2023-11-03", tz="UTC")]})
    newer = older.assign(value=[2.0], known_at=[pd.Timestamp("2024-11-01", tz="UTC")])
    assert store.append("facts", older, ["ticker"]) == 1
    assert store.append("facts", newer, ["ticker"]) == 1
    assert store.append("facts", newer, ["ticker"]) == 0  # exact duplicate dropped

    assert store.latest("facts", ["ticker"])["value"].tolist() == [2.0]
    seen_in_2024 = store.latest("facts", ["ticker"], known_before="2024-06-01")
    assert seen_in_2024["value"].tolist() == [1.0]
    assert store.latest("facts", ["ticker"], known_before="2023-01-01").empty


def test_store_edgar_facts_keys_keep_quarter_and_year(tmp_path):
    store = Store(root=tmp_path)
    df = edgar.parse_company_facts(SAMPLE_FACTS, "AAPL")
    n = store.append("edgar_facts", df, edgar.FACT_KEYS)
    assert n == len(df) == 4
    latest = store.latest("edgar_facts", edgar.FACT_KEYS)
    # Two Revenues rows for 2023-09-30 (annual + Q4); the restated annual wins.
    annual = latest[(latest["concept"] == "Revenues") & (latest["start"] == pd.Timestamp("2022-09-25"))]
    assert annual["value"].tolist() == [383_300_000_000.0]


# ---------------------------------------------------------------------- run

def test_run_premarket_offline(monkeypatch, tmp_path):
    today = date.today()
    days = pd.bdate_range(end=today, periods=70)
    fake_px = pd.concat([_bars("AAPL", days), _bars("SPY", days)], ignore_index=True)
    fake_fr = pd.DataFrame({"series": ["DGS10"], "as_of": [pd.Timestamp(np.busday_offset(np.datetime64(today, "D"), 0, roll="backward"))],
                            "value": [4.1], "known_at": datetime.now(timezone.utc)})
    monkeypatch.setattr(run.prices, "fetch", lambda tickers, start=None, end=None: fake_px)
    monkeypatch.setattr(run.fred, "fetch", lambda *a, **k: fake_fr)

    store = Store(root=tmp_path / "store")
    health = Health("collector", path=tmp_path / "collector.json")
    result = run.run_premarket(["AAPL", "SPY"], store=store, health=health)
    assert result["ok"], result["issues"]
    assert result["rows"] == 141
    assert store.datasets() == ["fred", "prices"]
    assert health.read()["error"] is None and health.read()["rows"] == 141

    # A missing ticker shows up as a failed health check, not a silent ok.
    result = run.run_premarket(["AAPL", "SPY", "MSFT"], store=store, health=health)
    assert not result["ok"] and any("MSFT" in i for i in result["issues"])
    assert health.read()["error"]


def test_cli_parses_tickers(monkeypatch, capsys):
    seen = {}

    def fake_full(universe=None, store=None, health=None):
        seen["u"] = universe
        return {"mode": "full", "ok": True, "rows": 0, "rows_by_dataset": {}, "issues": []}

    monkeypatch.setattr(run, "run_full", fake_full)
    assert run.main(["--once", "--tickers", "aapl, msft"]) == 0
    assert seen["u"] == ["AAPL", "MSFT"]
    assert "ok=True" in capsys.readouterr().out


def test_new_ticker_gets_full_history_start(tmp_path):
    """A ticker added to the universe must not inherit the store's global high-water mark."""
    from datetime import date, timedelta
    import pandas as pd
    from luna.core.store import Store
    from luna.services.collector import run as crun
    store = Store(root=tmp_path)
    days = [date.today() - timedelta(days=d) for d in (crun.HISTORY_DAYS - 5, 200, 1)]   # a full-window history
    store.append("prices", pd.DataFrame({"ticker": "AAPL", "as_of": days, "close": [1.0] * 3,
                                         "known_at": ["2026-01-01T00:00:00Z"] * 3}), ["ticker"])
    groups = crun._price_starts(["AAPL", "NVDA"], store)
    starts = {t: d for d, ts in groups.items() for t in ts}
    assert starts["NVDA"] == date.today() - timedelta(days=crun.HISTORY_DAYS)
    assert starts["AAPL"] == date.today() - timedelta(days=11)


def test_thin_history_ticker_gets_full_window(tmp_path):
    from datetime import date, timedelta
    import pandas as pd
    from luna.core.store import Store
    from luna.services.collector import run as crun
    store = Store(root=tmp_path)
    recent = [date.today() - timedelta(days=d) for d in (3, 2, 1)]
    store.append("prices", pd.DataFrame({"ticker": "XOM", "as_of": recent, "close": [1.0] * 3,
                                         "known_at": ["2026-01-01T00:00:00Z"] * 3}), ["ticker"])
    groups = crun._price_starts(["XOM"], store)
    assert list(groups) == [date.today() - timedelta(days=crun.HISTORY_DAYS)]
