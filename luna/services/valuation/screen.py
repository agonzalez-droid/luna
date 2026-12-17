"""Accounting red flags. A failed screen caps the name at zero weight (Blueprint 6.3, 8.6).

  Beneish M-score, 8 variables (Beneish 1999):
    M = -4.84 + 0.920 DSRI + 0.528 GMI + 0.404 AQI + 0.892 SGI + 0.115 DEPI
        - 0.172 SGAI + 4.679 TATA - 0.327 LVGI
    M > -1.78 flags a likely manipulator. Ratios whose inputs are missing are
    set to their neutral value 1.0 and listed in `m_score_missing`; if TATA
    cannot be computed the score is not reported.
  Accruals ratio = (net income - operating cash flow) / average total assets.
    > 0.10 is the exclusion threshold (Sloan 1996 decile-10 territory).
  Share count growth > 10%/yr flags dilution (not an exclusion by itself).
  Auditor change: any 8-K in the last 400 days whose description mentions
    'auditor' or Item 4.01. Needs an `edgar_filings` dataset
    (ticker, form, as_of, description), which may not exist yet.
"""
from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pandas as pd

from luna.core import Store

from .financials import last

M_THRESHOLD = -1.78
ACCRUALS_THRESHOLD = 0.10
DILUTION_THRESHOLD = 0.10
AUDITOR_LOOKBACK_DAYS = 400


def _pair(s: pd.Series | None, fy: int) -> tuple[float | None, float | None]:
    """(value at fy, value at fy-1) or Nones."""
    if s is None or len(s) == 0:
        return None, None
    cur = float(s.get(fy)) if fy in s.index and np.isfinite(s.get(fy)) else None
    prev = float(s.get(fy - 1)) if (fy - 1) in s.index and np.isfinite(s.get(fy - 1)) else None
    return cur, prev


def _ok(*xs) -> bool:
    return all(x is not None and np.isfinite(x) for x in xs)


def beneish(fin: dict, fy: int) -> dict:
    """Returns {m_score, components, missing}. m_score None if TATA cannot be built."""
    rev, rev0 = _pair(fin.get("revenue"), fy)
    rec, rec0 = _pair(fin.get("receivables"), fy)
    cogs, cogs0 = _pair(fin.get("cogs"), fy)
    ca, ca0 = _pair(fin.get("current_assets"), fy)
    ppe, ppe0 = _pair(fin.get("ppe_net"), fy)
    ta, ta0 = _pair(fin.get("assets"), fy)
    dep, dep0 = _pair(fin.get("depreciation"), fy)
    sga, sga0 = _pair(fin.get("sga"), fy)
    ltd, ltd0 = _pair(fin.get("long_term_debt"), fy)
    cl, cl0 = _pair(fin.get("current_liabilities"), fy)
    ni, _ = _pair(fin.get("net_income"), fy)
    ocf, _ = _pair(fin.get("ocf"), fy)

    comp: dict[str, float] = {}
    missing: list[str] = []

    def put(name: str, cond: bool, fn):
        if cond:
            try:
                v = float(fn())
                if np.isfinite(v):
                    comp[name] = v
                    return
            except ZeroDivisionError:
                pass
        comp[name] = 1.0
        missing.append(name)

    put("DSRI", _ok(rec, rev, rec0, rev0) and rev and rev0 and rec0, lambda: (rec / rev) / (rec0 / rev0))
    put("GMI", _ok(rev, cogs, rev0, cogs0) and rev and rev0 and (rev - cogs),
        lambda: ((rev0 - cogs0) / rev0) / ((rev - cogs) / rev))
    put("AQI", _ok(ca, ppe, ta, ca0, ppe0, ta0) and ta and ta0 and (1 - (ca0 + ppe0) / ta0),
        lambda: (1 - (ca + ppe) / ta) / (1 - (ca0 + ppe0) / ta0))
    put("SGI", _ok(rev, rev0) and rev0, lambda: rev / rev0)
    put("DEPI", _ok(dep, ppe, dep0, ppe0) and (dep0 + ppe0) and (dep + ppe) and dep,
        lambda: (dep0 / (dep0 + ppe0)) / (dep / (dep + ppe)))
    put("SGAI", _ok(sga, rev, sga0, rev0) and rev and rev0 and sga0, lambda: (sga / rev) / (sga0 / rev0))
    put("LVGI", _ok(ltd, cl, ta, ltd0, cl0, ta0) and ta and ta0 and (ltd0 + cl0),
        lambda: ((ltd + cl) / ta) / ((ltd0 + cl0) / ta0))

    if _ok(ni, ocf, ta) and ta:
        comp["TATA"] = (ni - ocf) / ta
    else:
        return {"m_score": None, "components": comp, "missing": missing + ["TATA"]}

    m = (-4.84 + 0.920 * comp["DSRI"] + 0.528 * comp["GMI"] + 0.404 * comp["AQI"] + 0.892 * comp["SGI"]
         + 0.115 * comp["DEPI"] - 0.172 * comp["SGAI"] + 4.679 * comp["TATA"] - 0.327 * comp["LVGI"])
    return {"m_score": float(m), "components": comp, "missing": missing}


def accruals_ratio(fin: dict, fy: int) -> float | None:
    ni, _ = _pair(fin.get("net_income"), fy)
    ocf, _ = _pair(fin.get("ocf"), fy)
    ta, ta0 = _pair(fin.get("assets"), fy)
    if not _ok(ni, ocf, ta):
        return None
    avg = (ta + ta0) / 2 if _ok(ta0) else ta
    return float((ni - ocf) / avg) if avg else None


def share_growth(fin: dict, fy: int) -> float | None:
    cur, prev = _pair(fin.get("shares"), fy)
    if not _ok(cur, prev) or prev <= 0:
        return None
    return float(cur / prev - 1)


def auditor_change(ticker: str, store: Store, known_before: str | None = None) -> tuple[bool, str | None]:
    """True if an 8-K mentioning the auditor or Item 4.01 was filed in the lookback window."""
    try:
        df = store.latest("edgar_filings", ["ticker", "form", "as_of"], known_before)
    except Exception as e:  # noqa: BLE001
        return False, f"edgar_filings unreadable: {e}"
    if df.empty or "form" not in df.columns:
        return False, "edgar_filings dataset absent; auditor-change check skipped"
    df = df[(df["ticker"].astype(str).str.upper() == ticker.upper())
            & df["form"].astype(str).str.upper().str.startswith("8-K")]
    if df.empty:
        return False, None
    cutoff = (pd.Timestamp(known_before) if known_before
              else pd.Timestamp(datetime.now(timezone.utc)).tz_localize(None)) - pd.Timedelta(days=AUDITOR_LOOKBACK_DAYS)
    df = df[pd.to_datetime(df["as_of"]) >= cutoff]
    desc = df.get("description", pd.Series([""] * len(df))).fillna("").astype(str).str.lower()
    hit = desc.str.contains("auditor") | desc.str.contains("4.01", regex=False)
    return bool(hit.any()), None


def screen(fin: dict, store: Store, known_before: str | None = None) -> dict:
    """{flags, exclude, m_score, accruals, share_growth, beneish{...}, notes}. Never raises."""
    flags: list[str] = []
    notes: list[str] = []
    fy = fin.get("latest_fy")
    if fy is None:
        return {"flags": ["screen_skipped: no fiscal years"], "exclude": False, "m_score": None,
                "accruals": None, "share_growth": None, "beneish": None, "notes": notes}

    b = beneish(fin, fy)
    m = b["m_score"]
    if m is None:
        notes.append("m_score unavailable: " + ", ".join(b["missing"]))
    elif b["missing"]:
        notes.append("m_score partial; neutral 1.0 used for " + ", ".join(b["missing"]))
    if m is not None and m > M_THRESHOLD:
        flags.append(f"beneish_m_score {m:.2f} > {M_THRESHOLD}")

    acc = accruals_ratio(fin, fy)
    if acc is None:
        notes.append("accruals unavailable")
    elif acc > ACCRUALS_THRESHOLD:
        flags.append(f"accruals_ratio {acc:.3f} > {ACCRUALS_THRESHOLD}")

    sg = share_growth(fin, fy)
    if sg is not None and sg > DILUTION_THRESHOLD:
        flags.append(f"share_count_growth {sg:.1%} > {DILUTION_THRESHOLD:.0%}/yr")

    auditor, note = auditor_change(fin.get("ticker", ""), store, known_before)
    if note:
        notes.append(note)
    if auditor:
        flags.append("auditor_change: 8-K mentioning auditor / Item 4.01 in last 400 days")

    exclude = (m is not None and m > M_THRESHOLD) or (acc is not None and acc > ACCRUALS_THRESHOLD) or auditor
    return {"flags": flags, "exclude": bool(exclude), "m_score": m, "accruals": acc,
            "share_growth": sg, "beneish": b, "fiscal_year": int(fy), "notes": notes}
