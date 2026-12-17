"""Build a clean financial picture of one ticker from the point-in-time store.

Reads only. Three datasets written by the Data Collector:
  edgar_facts  (ticker, cik, concept, unit, fy, fp, form, as_of, known_at, value)
  prices       (ticker, as_of, open, high, low, close, volume, known_at)
  fred         (series, as_of, value, known_at)       -- used by wacc.py, loaded here

Annual series use fp == 'FY' from 10-K filings. A 10-K for fiscal year N also
restates N-1 and N-2 under fy == N, so for each fy we keep the row whose
period end (as_of) is latest: that is the year's own figure. Concept names
vary by filer; each line item has an ordered list of accepted tags.

Never raises on missing data: the result carries `error` (fatal) and
`missing` (non-fatal line items that could not be derived).
"""
from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pandas as pd

from luna.core import Store

# Ordered by preference. First tag with data wins, per fiscal year.
CONCEPTS: dict[str, list[str]] = {
    "revenue": [
        "Revenues",
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
        "SalesRevenueNet",
        "SalesRevenueGoodsNet",
        "RevenuesNetOfInterestExpense",
    ],
    "net_income": [
        "NetIncomeLoss",
        "ProfitLoss",
        "NetIncomeLossAvailableToCommonStockholdersBasic",
    ],
    "ocf": [
        "NetCashProvidedByUsedInOperatingActivities",
        "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
    ],
    "capex": [
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "PaymentsToAcquireProductiveAssets",
        "PaymentsForCapitalImprovements",
        "PaymentsToAcquireOtherPropertyPlantAndEquipment",
    ],
    "cash": [
        "CashAndCashEquivalentsAtCarryingValue",
        "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
        "CashCashEquivalentsAndShortTermInvestments",
        "Cash",
    ],
    "equity": [
        "StockholdersEquity",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
    ],
    "interest_expense": [
        "InterestExpense",
        "InterestExpenseDebt",
        "InterestExpenseNonoperating",
        "InterestPaidNet",
        "InterestPaid",
    ],
    "pretax_income": [
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesDomestic",
    ],
    "tax_expense": ["IncomeTaxExpenseBenefit"],
    "receivables": [
        "AccountsReceivableNetCurrent",
        "ReceivablesNetCurrent",
        "AccountsNotesAndLoansReceivableNetCurrent",
    ],
    "assets": ["Assets"],
    # Extra items for the Beneish screen (optional; absence is tolerated).
    "cogs": ["CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold", "CostOfServices"],
    "ppe_net": ["PropertyPlantAndEquipmentNet"],
    "current_assets": ["AssetsCurrent"],
    "current_liabilities": ["LiabilitiesCurrent"],
    "depreciation": [
        "DepreciationDepletionAndAmortization",
        "DepreciationAndAmortization",
        "DepreciationAmortizationAndAccretionNet",
        "Depreciation",
    ],
    "sga": ["SellingGeneralAndAdministrativeExpense"],
    "long_term_debt": ["LongTermDebtNoncurrent", "LongTermDebtAndCapitalLeaseObligations"],
}

# Debt is a sum of components when the composite tag is absent.
DEBT_COMPOSITE = ["LongTermDebt", "DebtLongtermAndShorttermCombinedAmount"]
DEBT_PARTS = ["LongTermDebtNoncurrent", "LongTermDebtCurrent", "ShortTermBorrowings", "CommercialPaper",
              "DebtCurrent", "LongTermDebtAndCapitalLeaseObligations", "LongTermDebtAndCapitalLeaseObligationsCurrent"]

SHARE_CONCEPTS_ANNUAL = [
    "CommonStockSharesOutstanding",
    "WeightedAverageNumberOfDilutedSharesOutstanding",
    "WeightedAverageNumberOfSharesOutstandingBasic",
]
SHARE_CONCEPT_COVER = "EntityCommonStockSharesOutstanding"  # dei, any form, point-in-time

REQUIRED = ("ocf", "capex", "net_income", "assets")  # minimum for a DCF plus the accruals screen
TRADING_DAYS_1Y = 252


def _now_ts(known_before: str | None) -> pd.Timestamp:
    return pd.Timestamp(known_before) if known_before else pd.Timestamp(datetime.now(timezone.utc)).tz_localize(None)


def _facts(ticker: str, store: Store, known_before: str | None) -> pd.DataFrame:
    df = store.latest("edgar_facts", ["ticker", "concept", "unit", "fy", "fp", "form"], known_before)
    if df.empty:
        return df
    df = df[df["ticker"].astype(str).str.upper() == ticker.upper()].copy()
    if df.empty:
        return df
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    df["fy"] = pd.to_numeric(df["fy"], errors="coerce")
    df = df.dropna(subset=["value", "fy"])
    df["fy"] = df["fy"].astype(int)
    df["as_of"] = pd.to_datetime(df["as_of"])
    return df


def _annual(df: pd.DataFrame, concepts: list[str], unit: str = "USD") -> pd.Series:
    """Series indexed by fiscal year from 10-K FY rows, first concept with data wins per year."""
    if df.empty:
        return pd.Series(dtype=float)
    fy_rows = df[(df["fp"].astype(str).str.upper() == "FY") & df["form"].astype(str).str.startswith("10-K")]
    out: dict[int, float] = {}
    for concept in concepts:
        sub = fy_rows[fy_rows["concept"] == concept]
        if unit:
            u = sub[sub["unit"] == unit]
            sub = u if not u.empty else sub
        if sub.empty:
            continue
        # Per fiscal year, the latest period end is the year's own figure (earlier ones are restated priors).
        picked = sub.sort_values("as_of").groupby("fy").tail(1)
        for fy, val in zip(picked["fy"], picked["value"]):
            out.setdefault(int(fy), float(val))
    return pd.Series(out, dtype=float).sort_index()


def _debt(df: pd.DataFrame) -> pd.Series:
    comp = _annual(df, DEBT_COMPOSITE)
    parts = [_annual(df, [c]) for c in DEBT_PARTS]
    parts = [p for p in parts if not p.empty]
    if parts:
        summed = pd.concat(parts, axis=1).sum(axis=1, min_count=1)
        # Avoid double counting: if a composite exists for a year, prefer the larger of the two.
        if not comp.empty:
            summed = pd.concat([summed, comp], axis=1).max(axis=1)
        return summed.sort_index()
    return comp


def _shares(df: pd.DataFrame) -> tuple[pd.Series, float | None]:
    annual = _annual(df, SHARE_CONCEPTS_ANNUAL, unit="shares")
    latest: float | None = None
    cover = df[df["concept"] == SHARE_CONCEPT_COVER]
    if not cover.empty:
        latest = float(cover.sort_values("as_of").iloc[-1]["value"])
    elif not annual.empty:
        latest = float(annual.iloc[-1])
    return annual, latest


def load_close(ticker: str, store: Store, known_before: str | None = None) -> pd.Series:
    """Daily close indexed by date, point-in-time. Empty Series if no data."""
    px = store.latest("prices", ["ticker"], known_before)
    if px.empty or "ticker" not in px.columns:
        return pd.Series(dtype=float)
    px = px[px["ticker"].astype(str).str.upper() == ticker.upper()]
    if px.empty:
        return pd.Series(dtype=float)
    s = pd.Series(pd.to_numeric(px["close"], errors="coerce").to_numpy(),
                  index=pd.to_datetime(px["as_of"]), dtype=float).dropna()
    if known_before:
        s = s[s.index <= _now_ts(known_before)]
    return s[~s.index.duplicated(keep="last")].sort_index()


def latest_fred(series: str, store: Store, known_before: str | None = None) -> float | None:
    fr = store.latest("fred", ["series"], known_before)
    if fr.empty or "series" not in fr.columns:
        return None
    fr = fr[fr["series"] == series]
    if fr.empty:
        return None
    val = pd.to_numeric(fr.sort_values("as_of")["value"], errors="coerce").dropna()
    return float(val.iloc[-1]) if not val.empty else None


def build_financials(ticker: str, store: Store, known_before: str | None = None) -> dict:
    """Annual series (indexed by fiscal year) plus the scalars the DCF and WACC need."""
    ticker = ticker.upper()
    out: dict = {"ticker": ticker, "error": None, "missing": []}
    try:
        df = _facts(ticker, store, known_before)
    except Exception as e:  # noqa: BLE001
        out["error"] = f"edgar_facts unreadable: {e}"
        return out
    if df.empty:
        out["error"] = f"no EDGAR facts for {ticker} in the store"
        return out

    for name, concepts in CONCEPTS.items():
        s = _annual(df, concepts)
        out[name] = s
        if s.empty:
            out["missing"].append(name)
    out["total_debt"] = _debt(df)
    if out["total_debt"].empty:
        out["missing"].append("total_debt")
    out["shares"], out["shares_outstanding"] = _shares(df)
    if out["shares_outstanding"] is None:
        out["missing"].append("shares_outstanding")

    # FCF = OCF - capex. Capex is reported as a positive payment in XBRL.
    ocf, capex = out["ocf"], out["capex"]
    if not ocf.empty:
        fcf = ocf - capex.abs().reindex(ocf.index).fillna(0.0) if not capex.empty else ocf.copy()
        out["fcf"] = fcf.dropna().sort_index()
    else:
        out["fcf"] = pd.Series(dtype=float)

    fatal = [r for r in REQUIRED if out[r].empty]
    if fatal:
        out["error"] = f"missing required line items for {ticker}: {', '.join(fatal)}"

    years = out["fcf"].index
    out["fiscal_years"] = [int(y) for y in years]
    out["latest_fy"] = int(years.max()) if len(years) else None
    fy_rows = df[(df["fp"].astype(str).str.upper() == "FY")]
    out["latest_period_end"] = fy_rows["as_of"].max() if not fy_rows.empty else None
    out["last_filing_known_at"] = pd.to_datetime(df["known_at"]).max()

    # Prices.
    try:
        close = load_close(ticker, store, known_before)
    except Exception as e:  # noqa: BLE001
        close = pd.Series(dtype=float)
        out["missing"].append(f"prices ({e})")
    out["close"] = close
    if close.empty:
        out["price"], out["price_date"] = None, None
        out["returns_1y"] = pd.Series(dtype=float)
        if not out["error"]:
            out["error"] = f"no prices for {ticker} in the store"
    else:
        out["price"] = float(close.iloc[-1])
        out["price_date"] = close.index[-1]
        out["returns_1y"] = close.pct_change().dropna().tail(TRADING_DAYS_1Y)

    out["market_cap"] = (out["price"] * out["shares_outstanding"]
                         if out["price"] is not None and out["shares_outstanding"] else None)
    return out


def last(s: pd.Series | None, default: float | None = None) -> float | None:
    """Latest value of an annual series, or default."""
    if s is None or len(s) == 0:
        return default
    v = s.iloc[-1]
    return default if v is None or (isinstance(v, float) and np.isnan(v)) else float(v)
