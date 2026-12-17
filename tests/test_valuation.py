"""Valuation service tests. Synthetic store only; no network, no model."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from luna.core import Store
from luna.services.valuation import service
from luna.services.valuation.dcf import confidence, dcf, sensitivity
from luna.services.valuation.financials import build_financials
from luna.services.valuation.screen import screen
from luna.services.valuation.wacc import compute_wacc

TICKER = "SYN"
AS_OF = "2026-10-19"
YEARS = list(range(2020, 2026))
TRUE_BETA = 1.2


def _facts_for_year(fy: int, scale: float) -> dict[str, tuple[float, str]]:
    """Clean, growing company. Revenue scale grows 8%/yr; everything else is a fixed ratio."""
    rev = 10e9 * scale
    ni = 0.10 * rev
    ocf = 1.4 * ni                       # cash earnings exceed accounting earnings
    capex = 0.3 * ocf                    # FCF = 0.7 * OCF
    pretax = ni / 0.79
    return {
        "Revenues": (rev, "USD"),
        "NetIncomeLoss": (ni, "USD"),
        "NetCashProvidedByUsedInOperatingActivities": (ocf, "USD"),
        "PaymentsToAcquirePropertyPlantAndEquipment": (capex, "USD"),
        "CashAndCashEquivalentsAtCarryingValue": (2e9, "USD"),
        "StockholdersEquity": (8e9 * scale, "USD"),
        "InterestExpense": (0.15e9, "USD"),
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest": (pretax, "USD"),
        "IncomeTaxExpenseBenefit": (pretax - ni, "USD"),
        "AccountsReceivableNetCurrent": (0.10 * rev, "USD"),
        "Assets": (2.0 * rev, "USD"),
        "CostOfRevenue": (0.60 * rev, "USD"),
        "PropertyPlantAndEquipmentNet": (0.5 * rev, "USD"),
        "AssetsCurrent": (0.6 * rev, "USD"),
        "LiabilitiesCurrent": (0.3 * rev, "USD"),
        "DepreciationDepletionAndAmortization": (0.05 * rev, "USD"),
        "SellingGeneralAndAdministrativeExpense": (0.15 * rev, "USD"),
        "LongTermDebtNoncurrent": (3.0e9, "USD"),
        "LongTermDebtCurrent": (0.5e9, "USD"),
        "CommonStockSharesOutstanding": (1.0e9, "shares"),
    }


def synthetic_edgar_facts(ticker: str = TICKER) -> pd.DataFrame:
    rows = []
    for i, fy in enumerate(YEARS):
        filed = pd.Timestamp(f"{fy + 1}-02-15")
        for concept, (val, unit) in _facts_for_year(fy, 1.08 ** i).items():
            rows.append(dict(ticker=ticker, cik=1, concept=concept, unit=unit, fy=fy, fp="FY", form="10-K",
                             as_of=f"{fy}-12-31", known_at=filed, value=val))
        # The 10-K restates the prior year under the same fy; the loader must ignore these.
        if i > 0:
            for concept, (val, unit) in _facts_for_year(fy - 1, 1.08 ** (i - 1)).items():
                rows.append(dict(ticker=ticker, cik=1, concept=concept, unit=unit, fy=fy, fp="FY", form="10-K",
                                 as_of=f"{fy - 1}-12-31", known_at=filed, value=val))
        # A 10-Q that must not leak into annual series.
        rows.append(dict(ticker=ticker, cik=1, concept="Revenues", unit="USD", fy=fy, fp="Q3", form="10-Q",
                         as_of=f"{fy}-09-30", known_at=pd.Timestamp(f"{fy}-11-01"), value=1.0))
    rows.append(dict(ticker=ticker, cik=1, concept="EntityCommonStockSharesOutstanding", unit="shares", fy=2025,
                     fp="FY", form="10-K", as_of="2026-02-01", known_at=pd.Timestamp("2026-02-15"), value=1.0e9))
    return pd.DataFrame(rows)


def synthetic_prices(n: int = 500, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(end="2026-10-16", periods=n)
    rm = rng.normal(0.0004, 0.010, n)
    rs = TRUE_BETA * rm + rng.normal(0.0, 0.010, n)
    spy = 400 * np.cumprod(1 + rm)
    stk = 100 * np.cumprod(1 + rs)
    frames = []
    for tkr, px in (("SPY", spy), (TICKER, stk)):
        frames.append(pd.DataFrame({"ticker": tkr, "as_of": dates, "open": px, "high": px * 1.01, "low": px * 0.99,
                                    "close": px, "volume": 1_000_000, "known_at": dates + pd.Timedelta(days=1)}))
    return pd.concat(frames, ignore_index=True)


def synthetic_fred() -> pd.DataFrame:
    dates = pd.bdate_range(end="2026-10-16", periods=30)
    return pd.DataFrame({"series": "DGS10", "as_of": dates, "value": 4.2, "known_at": dates + pd.Timedelta(days=1)})


@pytest.fixture
def store(tmp_path: Path, monkeypatch) -> Store:
    s = Store(root=tmp_path / "store")
    s.append("edgar_facts", synthetic_edgar_facts(), ["ticker", "concept", "unit", "fy", "fp", "form"])
    s.append("prices", synthetic_prices(), ["ticker"])
    s.append("fred", synthetic_fred(), ["series"])
    # Keep records and health out of the real data directory.
    records = tmp_path / "records"
    records.mkdir()
    monkeypatch.setattr(service, "PATHS", type("P", (), {"records": records})())
    monkeypatch.setattr(service.health, "path", tmp_path / "valuation.json")
    return s


def test_financials_annual_series(store):
    fin = build_financials(TICKER, store, AS_OF)
    assert fin["error"] is None
    assert list(fin["fcf"].index) == YEARS
    assert fin["revenue"].loc[2025] == pytest.approx(10e9 * 1.08 ** 5)        # own-year row, not restated prior
    assert fin["fcf"].loc[2020] == pytest.approx(0.7 * 1.4 * 1e9)
    assert fin["total_debt"].loc[2025] == pytest.approx(3.5e9)
    assert fin["shares_outstanding"] == pytest.approx(1e9)
    assert fin["price"] is not None and fin["price"] > 0
    assert 200 <= len(fin["returns_1y"]) <= 252


def test_wacc_components(store):
    fin = build_financials(TICKER, store, AS_OF)
    w = compute_wacc(fin, store, AS_OF)
    assert 0.06 <= w["wacc"] <= 0.14
    assert abs(w["beta"] - TRUE_BETA) < 0.3
    assert w["beta_obs"] >= 200
    assert w["risk_free"] == pytest.approx(0.042)
    assert w["tax_rate"] == pytest.approx(0.21, abs=0.005)
    assert w["cost_of_debt"] == pytest.approx(0.15 / 3.5, abs=1e-6)
    assert w["size_premium"] == 0.0
    assert not any(f.startswith(("beta_fallback", "rf_fallback")) for f in w["flags"])


def test_value_end_to_end(store):
    r = service.value(TICKER, AS_OF, store=store)
    assert r["error"] is None
    assert r["intrinsic"] > 0
    assert r["dcf"]["terminal_growth"] < r["wacc"]["wacc"]
    assert r["dcf"]["terminal_growth"] == pytest.approx(0.025)
    assert r["dcf"]["growth"] == pytest.approx(0.08, abs=1e-6)
    assert r["confidence"] > 0.5
    assert r["screen"]["exclude"] is False
    assert r["screen"]["m_score"] < -1.78
    assert r["implied_annual_return"] is not None
    # Record written and JSON-clean.
    rec = Path(r["record"])
    assert rec.exists()
    loaded = json.loads(rec.read_text())
    assert loaded["ticker"] == TICKER
    assert len(r["sensitivity"]["wacc"]) == 7 and len(r["sensitivity"]["terminal_growth"]) == 7


def test_screen_flags_planted_accruals(store):
    fin = build_financials(TICKER, store, AS_OF)
    assert screen(fin, store, AS_OF)["exclude"] is False
    dirty = dict(fin)
    ni = fin["net_income"].copy()
    ni.loc[2025] = 3.0 * fin["ocf"].loc[2025]        # earnings far ahead of cash
    dirty["net_income"] = ni
    sc = screen(dirty, store, AS_OF)
    assert sc["exclude"] is True
    assert sc["accruals"] > 0.10
    assert any(f.startswith("accruals_ratio") for f in sc["flags"])


def test_auditor_change_flag(store, tmp_path):
    store.append("edgar_filings", pd.DataFrame([dict(
        ticker=TICKER, form="8-K", as_of="2026-06-01", known_at=pd.Timestamp("2026-06-02"),
        description="Item 4.01 Changes in Registrant's Certifying Accountant")]), ["ticker", "form"])
    fin = build_financials(TICKER, store, AS_OF)
    sc = screen(fin, store, AS_OF)
    assert sc["exclude"] is True
    assert any("auditor_change" in f for f in sc["flags"])


def test_api_endpoints(store, monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setattr(service, "Store", lambda: store)     # API builds its own Store(); point it at the fixture
    c = TestClient(service.create_app())
    assert c.get("/health").json()["service"] == "valuation"
    one = c.get(f"/value/{TICKER}", params={"known_before": AS_OF}).json()
    assert one["error"] is None and one["intrinsic"] > 0
    batch = c.post("/value/batch", json={"tickers": [TICKER, "ZZZ"], "known_before": AS_OF})
    assert batch.status_code == 200
    res = batch.json()["results"]
    assert res[0]["error"] is None and res[1]["error"]


def test_missing_ticker_never_raises(store):
    r = service.value("NOPE", AS_OF, store=store)
    assert r["error"]
    assert r["confidence"] == 0.0
    assert r["intrinsic"] is None


def test_point_in_time_cutoff(store):
    # Before the FY2025 10-K was filed, only five fiscal years are knowable.
    fin = build_financials(TICKER, store, "2026-01-31")
    assert fin["latest_fy"] == 2024
    assert len(fin["fcf"]) == 5


def test_dcf_hand_computed():
    # FCF 100 -> 110, growth fixed at 10%, wacc 10%, g 2%, 2 years, 10 shares, debt 100, cash 50.
    r = dcf([100.0, 110.0], shares=10, price=50.0, wacc=0.10, total_debt=100.0, cash=50.0,
            projection_years=2, terminal_growth=0.02, growth=0.10, horizon_years=3)
    assert r["error"] is None
    assert r["projected_fcf"] == pytest.approx([121.0, 133.1])
    pv1 = 121.0 / 1.1 ** 0.5           # 115.3690
    pv2 = 133.1 / 1.1 ** 1.5           # 115.3690
    assert r["pv_fcf"] == pytest.approx(pv1 + pv2)
    tv = 133.1 * 1.02 / (0.10 - 0.02)  # 1697.025
    assert r["terminal_value"] == pytest.approx(tv)
    pv_tv = tv / 1.1 ** 1.5            # 1470.95
    assert r["pv_terminal"] == pytest.approx(pv_tv)
    ev = pv1 + pv2 + pv_tv             # 1701.69
    assert r["enterprise_value"] == pytest.approx(ev)
    assert r["intrinsic"] == pytest.approx((ev - 100 + 50) / 10)   # 165.17
    assert r["intrinsic"] == pytest.approx(165.17, abs=0.01)
    assert r["implied_annual_return"] == pytest.approx((165.169 / 50) ** (1 / 3) - 1, abs=1e-4)


def test_dcf_guards():
    r = dcf([100, 120, 150], shares=10, price=20, wacc=0.03, rf=0.05)   # g default 2.5% too close to wacc
    assert r["terminal_growth"] < 0.03 and any("terminal_growth_clamped" in f for f in r["flags"])
    assert dcf([100], shares=0, price=1, wacc=0.1)["error"]
    assert dcf([-5, -3], shares=10, price=1, wacc=0.1)["growth"] == pytest.approx(0.03)
    grid = sensitivity([100, 110, 121], 10, 50, 0.04)
    assert grid["intrinsic"][0][-1] is None            # wacc 1%, g 4%: not computable
    assert grid["intrinsic"][-1][0] is not None        # wacc 7%, g 1%: fine


def test_confidence_scoring():
    good = confidence([100, 108, 117, 126, 136, 147], [1e9] * 6, days_since_filing=30)
    assert good["score"] > 0.9
    bad = confidence([100, -50, 80], [1e9, 1.3e9, 1.7e9], days_since_filing=500)
    assert bad["score"] < 0.3
    assert 0 <= bad["score"] <= 1
