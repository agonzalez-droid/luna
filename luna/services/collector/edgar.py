"""SEC EDGAR client. Official endpoints only, declared user agent, polite pacing.

Point-in-time rule: a fact's `known_at` is the `filed` date of the filing that
reported it. A restated number shows up as a second row with a later
`known_at`, so `Store.latest(known_before=...)` returns whatever a reader on
that date would have seen.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pandas as pd

from luna.core import ENV, PATHS, get_logger

log = get_logger("collector")

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
CIK_CACHE = PATHS.data / "cik_map.json"

# SEC's published ceiling is 10 req/s; 0.12s keeps us under it with margin.
MIN_INTERVAL_S = 0.12

CONCEPTS: tuple[str, ...] = (
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "NetIncomeLoss",
    "NetCashProvidedByUsedInOperatingActivities",
    "PaymentsToAcquirePropertyPlantAndEquipment",
    "StockholdersEquity",
    "LongTermDebt",
    "LongTermDebtNoncurrent",
    "CashAndCashEquivalentsAtCarryingValue",
    "CommonStockSharesOutstanding",
    "Assets",
    "Liabilities",
    "AccountsReceivableNetCurrent",
    "InterestExpense",
    "IncomeTaxExpenseBenefit",
    "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
)

FACT_COLUMNS = ["ticker", "cik", "concept", "unit", "fy", "fp", "form", "start",
                "as_of", "known_at", "value", "accession"]
FILING_COLUMNS = ["ticker", "cik", "form", "accession", "as_of", "known_at",
                  "primary_doc", "description"]

# Dedupe keys for Store.append. `start` matters: a 10-K reports both the
# quarter and the full year for the same concept/unit/end on the same day.
FACT_KEYS = ["ticker", "concept", "unit", "start", "fp"]
FILING_KEYS = ["cik", "accession"]

_last_call = 0.0


def _headers() -> dict:
    return {"User-Agent": ENV.edgar_user_agent, "Accept-Encoding": "gzip, deflate"}


def _get_json(url: str) -> dict:
    global _last_call
    wait = MIN_INTERVAL_S - (time.monotonic() - _last_call)
    if wait > 0:
        time.sleep(wait)
    r = httpx.get(url, headers=_headers(), timeout=30, follow_redirects=True)
    _last_call = time.monotonic()
    r.raise_for_status()
    return r.json()


def _pad(cik: int | str) -> str:
    return str(int(cik)).zfill(10)


def _normalize_ticker(t: str) -> str:
    # SEC lists class shares as BRK-B; Alpaca uses BRK.B. Store the dash form.
    return t.upper().replace(".", "-")


# ---------------------------------------------------------------- CIK lookup

def load_cik_map(cache_path: Path = CIK_CACHE, max_age_days: int = 7) -> dict[str, int]:
    """ticker -> CIK. Cached on disk because the list changes rarely and the
    endpoint is on www.sec.gov, which is stricter about traffic than data.sec.gov."""
    if cache_path.exists():
        age = time.time() - cache_path.stat().st_mtime
        if age < max_age_days * 86400:
            return {k: int(v) for k, v in json.loads(cache_path.read_text()).items()}
    raw = _get_json(TICKERS_URL)
    mapping = {_normalize_ticker(row["ticker"]): int(row["cik_str"]) for row in raw.values()}
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(mapping))
    return mapping


def ticker_to_cik(ticker: str, cache_path: Path = CIK_CACHE) -> int:
    mapping = load_cik_map(cache_path)
    key = _normalize_ticker(ticker)
    if key not in mapping:
        raise KeyError(f"{ticker}: not in SEC company_tickers.json")
    return mapping[key]


# ------------------------------------------------------------ company facts

def parse_company_facts(data: dict, ticker: str, concepts: tuple[str, ...] = CONCEPTS) -> pd.DataFrame:
    """Pure: companyfacts JSON -> tidy frame. Separated from the fetch so it can be tested offline."""
    cik = int(data.get("cik", 0))
    gaap = data.get("facts", {}).get("us-gaap", {})
    rows = []
    for concept in concepts:
        for unit, facts in gaap.get(concept, {}).get("units", {}).items():
            for f in facts:
                if f.get("val") is None or not f.get("end") or not f.get("filed"):
                    continue
                rows.append({
                    "ticker": _normalize_ticker(ticker), "cik": cik, "concept": concept, "unit": unit,
                    "fy": f.get("fy"), "fp": f.get("fp"), "form": f.get("form"),
                    "start": f.get("start"), "as_of": f["end"], "known_at": f["filed"],
                    "value": float(f["val"]), "accession": f.get("accn"),
                })
    df = pd.DataFrame(rows, columns=FACT_COLUMNS)
    if df.empty:
        return df
    df["as_of"] = pd.to_datetime(df["as_of"])
    df["start"] = pd.to_datetime(df["start"])
    # Filing acceptance is an EDGAR business-day event; midnight UTC on the
    # filed date is the conservative "knowable from" stamp.
    df["known_at"] = pd.to_datetime(df["known_at"], utc=True)
    df["fy"] = df["fy"].astype("Int64")
    return df.drop_duplicates().reset_index(drop=True)


def company_facts(cik: int | str, ticker: str = "", concepts: tuple[str, ...] = CONCEPTS) -> pd.DataFrame:
    data = _get_json(FACTS_URL.format(cik=_pad(cik)))
    return parse_company_facts(data, ticker or str(data.get("entityName", cik)), concepts)


# ------------------------------------------------------------------ filings

def parse_submissions(data: dict, ticker: str, forms: tuple[str, ...], limit: int) -> pd.DataFrame:
    """Pure: submissions JSON (column-oriented `recent` block) -> one row per filing."""
    cik = int(data.get("cik", 0))
    recent = data.get("filings", {}).get("recent", {})
    df = pd.DataFrame({
        "form": recent.get("form", []),
        "accession": recent.get("accessionNumber", []),
        "as_of": recent.get("filingDate", []),
        "known_at": recent.get("acceptanceDateTime", []),
        "primary_doc": recent.get("primaryDocument", []),
        "description": recent.get("primaryDocDescription", []),
    })
    if df.empty:
        return pd.DataFrame(columns=FILING_COLUMNS)
    df = df[df["form"].isin(forms)].head(limit).copy()
    df.insert(0, "cik", cik)
    df.insert(0, "ticker", _normalize_ticker(ticker))
    df["as_of"] = pd.to_datetime(df["as_of"])
    # acceptanceDateTime is the exact moment EDGAR made it public; fall back to filing date.
    accepted = pd.to_datetime(df["known_at"], utc=True, errors="coerce")
    df["known_at"] = accepted.fillna(df["as_of"].dt.tz_localize("UTC"))
    return df[FILING_COLUMNS].reset_index(drop=True)


def recent_filings(cik: int | str, ticker: str = "", forms: tuple[str, ...] = ("8-K", "4", "10-K", "10-Q"),
                   limit: int = 50) -> pd.DataFrame:
    data = _get_json(SUBMISSIONS_URL.format(cik=_pad(cik)))
    return parse_submissions(data, ticker or str(data.get("name", cik)), forms, limit)


__all__ = ["CONCEPTS", "FACT_KEYS", "FILING_KEYS", "ticker_to_cik", "load_cik_map",
           "company_facts", "parse_company_facts", "recent_filings", "parse_submissions"]
