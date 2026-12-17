"""Deal math. Pure functions, plain floats, no I/O.

Every number that is not an input is either derived by a formula written in the
docstring below it, or an assumption that is echoed back in `assumptions` with
its source ("default" or "given"). Nothing is estimated silently: a defaulted
tax or insurance figure is listed and flagged so the memo can say so.

Unit conventions
- Money: dollars, floats.
- Rates and percentages: decimals (0.12 = 12%). A value above 1 is read as a
  percent and divided by 100 (12 -> 0.12, "2 points" -> 0.02) so a chat user
  typing either form gets the same answer; the normalised value is what is
  echoed back.
- finance for a flip: {"rate": annual interest, "points": origination points, "ltv": loan-to-purchase}.
- finance for a rental: {"rate": annual interest, "ltv": loan-to-purchase, "term_years": amortisation}.
"""
from __future__ import annotations

import itertools
from typing import Any

# Defaults used when the caller gives no figure. They are DFW-flavoured guesses, not data,
# which is why each one is echoed back with source="default".
DEFAULT_TAX_RATE = 0.020        # annual property tax as a share of purchase (Tarrant/Dallas effective rates sit near 2%)
DEFAULT_INSURANCE_RATE = 0.005  # annual insurance as a share of purchase
DEFAULT_UTILITIES_MONTHLY = 200.0
FLIP_RULE_PCT = 0.70            # the 70% rule
FLIP_MIN_ROI = 0.15
FLIP_FAIL_OVER_MAO = 0.10       # purchase more than 10% above MAO fails outright
RENTAL_MIN_DSCR = 1.25
RENTAL_MIN_CAP = 0.06
RENTAL_MIN_COC = 0.08


def pct(x: float | None) -> float | None:
    """Normalise a rate: 12 -> 0.12, 0.12 -> 0.12, 2 (points) -> 0.02. None stays None."""
    if x is None:
        return None
    x = float(x)
    return x / 100.0 if x > 1.0 else x


def _r(x: float | None, nd: int = 2) -> float | None:
    return None if x is None else round(float(x), nd)


def _assume(assumptions: list[dict], name: str, value: Any, source: str, note: str = "") -> Any:
    assumptions.append({"name": name, "value": value, "source": source, "note": note})
    return value


def _carry_costs(purchase: float, months: float, taxes: float | None, insurance: float | None,
                 utilities_monthly: float | None, assumptions: list[dict]) -> dict:
    """Taxes and insurance are annual dollars; utilities monthly. Missing ones are estimated and flagged.

    holding = (taxes/12 + insurance/12 + utilities) * months
    """
    if taxes is None:
        taxes = _assume(assumptions, "taxes_annual", round(purchase * DEFAULT_TAX_RATE, 2), "default",
                        f"{DEFAULT_TAX_RATE:.1%} of purchase per year; replace with the county figure")
    else:
        _assume(assumptions, "taxes_annual", float(taxes), "given")
    if insurance is None:
        insurance = _assume(assumptions, "insurance_annual", round(purchase * DEFAULT_INSURANCE_RATE, 2), "default",
                            f"{DEFAULT_INSURANCE_RATE:.1%} of purchase per year; get a quote")
    else:
        _assume(assumptions, "insurance_annual", float(insurance), "given")
    if utilities_monthly is None:
        utilities_monthly = _assume(assumptions, "utilities_monthly", DEFAULT_UTILITIES_MONTHLY, "default",
                                    "flat monthly guess while the house is held empty")
    else:
        _assume(assumptions, "utilities_monthly", float(utilities_monthly), "given")
    monthly = taxes / 12 + insurance / 12 + utilities_monthly
    return {"taxes": taxes * months / 12, "insurance": insurance * months / 12,
            "utilities": utilities_monthly * months, "total": monthly * months}


def flip_analysis(purchase: float, rehab: float, arv: float, hold_months: float = 6, finance: dict | None = None,
                  closing_buy_pct: float = 0.02, closing_sell_pct: float = 0.07, contingency_pct: float = 0.10,
                  taxes: float | None = None, insurance: float | None = None,
                  utilities_monthly: float | None = None) -> dict:
    """Fix-and-flip screen.

    Formulas
        MAO            = ARV * 0.70 - rehab                       (the 70% rule)
        contingency    = rehab * contingency_pct
        closing_buy    = purchase * closing_buy_pct
        closing_sell   = ARV * closing_sell_pct                    (commissions + seller side, on the exit price)
        holding        = (taxes/12 + insurance/12 + utilities) * hold_months
        loan           = purchase * ltv                            (0 when no finance)
        interest       = loan * rate * hold_months / 12            (hard money is interest-only)
        points_cost    = loan * points
        all_in         = purchase + rehab + contingency + closing_buy + holding + interest + points_cost + closing_sell
        profit         = ARV - all_in
        cash_in        = all_in - closing_sell - loan              (what comes out of pocket before the sale)
        roi            = profit / cash_in
        roi_annualized = roi * 12 / hold_months
        margin_vs_mao  = MAO - purchase   (dollars)  and  (MAO - purchase) / MAO  (share)

    Verdict (first rule that fires decides, and is reported):
        fail      profit <= 0, or purchase > MAO * 1.10
        marginal  purchase > MAO, or roi < 15%
        pass      otherwise
    """
    purchase, rehab, arv = float(purchase), float(rehab), float(arv)
    hold_months = float(hold_months)
    if purchase <= 0 or arv <= 0 or hold_months <= 0:
        raise ValueError("purchase, arv and hold_months must be positive")
    if rehab < 0:
        raise ValueError("rehab cannot be negative")
    a: list[dict] = []
    closing_buy_pct = _assume(a, "closing_buy_pct", pct(closing_buy_pct), "given" if closing_buy_pct != 0.02 else "default",
                              "buyer closing costs as a share of purchase")
    closing_sell_pct = _assume(a, "closing_sell_pct", pct(closing_sell_pct), "given" if closing_sell_pct != 0.07 else "default",
                               "commissions + seller closing as a share of ARV")
    contingency_pct = _assume(a, "contingency_pct", pct(contingency_pct), "given" if contingency_pct != 0.10 else "default",
                              "rehab overrun reserve")
    _assume(a, "hold_months", hold_months, "given" if hold_months != 6 else "default")
    _assume(a, "mao_rule_pct", FLIP_RULE_PCT, "rule", "70% rule: MAO = ARV * 0.70 - rehab")

    mao = arv * FLIP_RULE_PCT - rehab
    contingency = rehab * contingency_pct
    closing_buy = purchase * closing_buy_pct
    closing_sell = arv * closing_sell_pct
    carry = _carry_costs(purchase, hold_months, taxes, insurance, utilities_monthly, a)

    loan = interest = points_cost = 0.0
    fin_echo: dict | None = None
    if finance:
        rate = pct(finance.get("rate", 0)) or 0.0
        points = pct(finance.get("points", 0)) or 0.0
        ltv = pct(finance.get("ltv", 0)) or 0.0
        loan = purchase * ltv
        interest = loan * rate * hold_months / 12
        points_cost = loan * points
        fin_echo = {"rate": rate, "points": points, "ltv": ltv}
        _assume(a, "finance", fin_echo, "given", "hard money, interest-only on purchase * ltv")
    else:
        _assume(a, "finance", None, "default", "all cash; no interest or points")

    all_in = purchase + rehab + contingency + closing_buy + carry["total"] + interest + points_cost + closing_sell
    profit = arv - all_in
    cash_in = all_in - closing_sell - loan
    roi = profit / cash_in if cash_in > 0 else 0.0
    roi_annualized = roi * 12 / hold_months
    margin_dollars = mao - purchase
    margin_share = margin_dollars / mao if mao > 0 else None

    if profit <= 0:
        verdict, rule = "fail", f"projected profit is {profit:,.0f}: the deal loses money at these numbers"
    elif purchase > mao * (1 + FLIP_FAIL_OVER_MAO):
        verdict, rule = "fail", f"purchase {purchase:,.0f} is more than 10% over MAO {mao:,.0f}"
    elif purchase > mao:
        verdict, rule = "marginal", f"purchase {purchase:,.0f} is over MAO {mao:,.0f} by {purchase - mao:,.0f}"
    elif roi < FLIP_MIN_ROI:
        verdict, rule = "marginal", f"ROI {roi:.1%} is under the {FLIP_MIN_ROI:.0%} floor"
    else:
        verdict, rule = "pass", f"purchase {purchase:,.0f} is under MAO {mao:,.0f} and ROI {roi:.1%} clears {FLIP_MIN_ROI:.0%}"

    return {
        "kind": "flip",
        "inputs": {"purchase": purchase, "rehab": rehab, "arv": arv, "hold_months": hold_months, "finance": fin_echo},
        "assumptions": a,
        "outputs": {
            "mao": _r(mao), "margin_vs_mao": _r(margin_dollars), "margin_vs_mao_pct": _r(margin_share, 4),
            "contingency": _r(contingency), "closing_buy": _r(closing_buy), "closing_sell": _r(closing_sell),
            "holding_costs": {k: _r(v) for k, v in carry.items()},
            "loan": _r(loan), "interest": _r(interest), "points_cost": _r(points_cost),
            "all_in": _r(all_in), "cash_in": _r(cash_in), "profit": _r(profit),
            "roi": _r(roi, 4), "roi_annualized": _r(roi_annualized, 4),
        },
        "verdict": verdict,
        "rule": rule,
    }


def _amortized_annual_debt_service(loan: float, rate: float, term_years: float) -> float:
    """Standard mortgage payment, times 12.

    monthly = loan * r / (1 - (1 + r)^-n),  r = rate/12, n = term_years*12   (rate 0 -> loan / n)
    """
    n = term_years * 12
    if n <= 0 or loan <= 0:
        return 0.0
    r = rate / 12
    if r == 0:
        return loan / n * 12
    return loan * r / (1 - (1 + r) ** (-n)) * 12


def rental_analysis(purchase: float, rent: float, rehab: float = 0, finance: dict | None = None,
                    vacancy_pct: float = 0.08, mgmt_pct: float = 0.08, maint_pct: float = 0.08,
                    taxes: float | None = None, insurance: float | None = None, capex_pct: float = 0.05,
                    closing_buy_pct: float = 0.02) -> dict:
    """Buy-and-hold screen.

    Formulas (annual unless noted; `rent` is monthly)
        gross          = rent * 12
        vacancy        = gross * vacancy_pct
        egi            = gross - vacancy                          (effective gross income)
        mgmt           = egi * mgmt_pct                           (managers take a cut of collected rent)
        maint          = gross * maint_pct
        capex          = gross * capex_pct
        opex           = mgmt + maint + capex + taxes + insurance
        noi            = egi - opex
        basis          = purchase + rehab + closing_buy
        cap_rate       = noi / basis
        loan           = purchase * ltv
        debt_service   = amortised payment * 12                    (see _amortized_annual_debt_service)
        dscr           = noi / debt_service                        (None with no finance)
        cash_flow      = noi - debt_service
        cash_invested  = basis - loan
        cash_on_cash   = cash_flow / cash_invested
        one_pct_rule   = rent >= 0.01 * (purchase + rehab)
        break_even_rent (monthly) = (taxes + insurance + debt_service)
                                    / (12 * ((1 - vacancy)(1 - mgmt) - maint - capex))

    Verdict (first rule that fires decides, and is reported):
        fail      cash_flow < 0, or dscr < 1.0
        marginal  dscr < 1.25, or cap_rate < 6%, or cash_on_cash < 8%
        pass      otherwise
    """
    purchase, rent, rehab = float(purchase), float(rent), float(rehab)
    if purchase <= 0 or rent <= 0:
        raise ValueError("purchase and rent must be positive")
    if rehab < 0:
        raise ValueError("rehab cannot be negative")
    a: list[dict] = []
    vacancy_pct = _assume(a, "vacancy_pct", pct(vacancy_pct), "given" if vacancy_pct != 0.08 else "default")
    mgmt_pct = _assume(a, "mgmt_pct", pct(mgmt_pct), "given" if mgmt_pct != 0.08 else "default", "share of collected rent")
    maint_pct = _assume(a, "maint_pct", pct(maint_pct), "given" if maint_pct != 0.08 else "default", "share of gross rent")
    capex_pct = _assume(a, "capex_pct", pct(capex_pct), "given" if capex_pct != 0.05 else "default", "roof/HVAC reserve, share of gross rent")
    closing_buy_pct = _assume(a, "closing_buy_pct", pct(closing_buy_pct), "given" if closing_buy_pct != 0.02 else "default")
    if taxes is None:
        taxes = _assume(a, "taxes_annual", round(purchase * DEFAULT_TAX_RATE, 2), "default",
                        f"{DEFAULT_TAX_RATE:.1%} of purchase per year; replace with the county figure")
    else:
        taxes = _assume(a, "taxes_annual", float(taxes), "given")
    if insurance is None:
        insurance = _assume(a, "insurance_annual", round(purchase * DEFAULT_INSURANCE_RATE, 2), "default",
                            f"{DEFAULT_INSURANCE_RATE:.1%} of purchase per year; get a quote")
    else:
        insurance = _assume(a, "insurance_annual", float(insurance), "given")

    gross = rent * 12
    vacancy = gross * vacancy_pct
    egi = gross - vacancy
    mgmt = egi * mgmt_pct
    maint = gross * maint_pct
    capex = gross * capex_pct
    opex = mgmt + maint + capex + taxes + insurance
    noi = egi - opex
    closing_buy = purchase * closing_buy_pct
    basis = purchase + rehab + closing_buy
    cap_rate = noi / basis

    loan = debt_service = 0.0
    dscr: float | None = None
    fin_echo: dict | None = None
    if finance:
        rate = pct(finance.get("rate", 0)) or 0.0
        ltv = pct(finance.get("ltv", 0)) or 0.0
        term = float(finance.get("term_years", 30))
        loan = purchase * ltv
        debt_service = _amortized_annual_debt_service(loan, rate, term)
        dscr = noi / debt_service if debt_service > 0 else None
        fin_echo = {"rate": rate, "ltv": ltv, "term_years": term}
        _assume(a, "finance", fin_echo, "given", "amortising loan on purchase * ltv")
    else:
        _assume(a, "finance", None, "default", "all cash; DSCR not applicable")

    cash_flow = noi - debt_service
    cash_invested = basis - loan
    coc = cash_flow / cash_invested if cash_invested > 0 else 0.0
    one_pct = rent >= 0.01 * (purchase + rehab)
    denom = 12 * ((1 - vacancy_pct) * (1 - mgmt_pct) - maint_pct - capex_pct)
    break_even_rent = (taxes + insurance + debt_service) / denom if denom > 0 else None

    if cash_flow < 0:
        verdict, rule = "fail", f"annual cash flow is {cash_flow:,.0f}: rent does not cover costs"
    elif dscr is not None and dscr < 1.0:
        verdict, rule = "fail", f"DSCR {dscr:.2f} is under 1.0: NOI does not cover the mortgage"
    elif dscr is not None and dscr < RENTAL_MIN_DSCR:
        verdict, rule = "marginal", f"DSCR {dscr:.2f} is under the {RENTAL_MIN_DSCR} lenders want"
    elif cap_rate < RENTAL_MIN_CAP:
        verdict, rule = "marginal", f"cap rate {cap_rate:.1%} is under {RENTAL_MIN_CAP:.0%}"
    elif coc < RENTAL_MIN_COC:
        verdict, rule = "marginal", f"cash-on-cash {coc:.1%} is under {RENTAL_MIN_COC:.0%}"
    else:
        verdict = "pass"
        rule = (f"cap rate {cap_rate:.1%}, cash-on-cash {coc:.1%}"
                + (f", DSCR {dscr:.2f}" if dscr is not None else "") + " all clear the floors")

    return {
        "kind": "rental",
        "inputs": {"purchase": purchase, "rent": rent, "rehab": rehab, "finance": fin_echo},
        "assumptions": a,
        "outputs": {
            "gross_rent": _r(gross), "vacancy": _r(vacancy), "egi": _r(egi),
            "opex": {"mgmt": _r(mgmt), "maint": _r(maint), "capex": _r(capex), "taxes": _r(taxes),
                     "insurance": _r(insurance), "total": _r(opex)},
            "noi": _r(noi), "basis": _r(basis), "cap_rate": _r(cap_rate, 4),
            "loan": _r(loan), "debt_service": _r(debt_service), "dscr": _r(dscr, 3),
            "cash_flow": _r(cash_flow), "cash_invested": _r(cash_invested), "cash_on_cash": _r(coc, 4),
            "one_pct_rule": one_pct, "one_pct_rent": _r(0.01 * (purchase + rehab)),
            "break_even_rent": _r(break_even_rent),
        },
        "verdict": verdict,
        "rule": rule,
    }


DEFAULT_VARY = {
    "flip": {"arv": (-0.10, 0.0, 0.10), "rehab": (-0.20, 0.0, 0.20)},
    "rental": {"rent": (-0.10, 0.0, 0.10), "purchase": (-0.10, 0.0, 0.10)},
}
_KEY_OUTPUTS = {"flip": ("profit", "roi", "mao"), "rental": ("cash_flow", "cap_rate", "dscr", "cash_on_cash")}


def sensitivity(kind: str, base_kwargs: dict, vary: dict | None = None) -> dict:
    """Grid of outcomes as inputs move. `vary` maps an input name to relative deltas, e.g. {"arv": [-0.1, 0, 0.1]}.

    Each cell re-runs the analysis with input * (1 + delta) for every varied input and keeps the
    key outputs and the verdict. Defaults: flip ARV +-10% x rehab +-20%; rental rent +-10% x purchase +-10%.
    """
    if kind not in ("flip", "rental"):
        raise ValueError("kind must be 'flip' or 'rental'")
    fn = flip_analysis if kind == "flip" else rental_analysis
    vary = dict(vary or DEFAULT_VARY[kind])
    names = list(vary)
    cells = []
    for deltas in itertools.product(*(vary[n] for n in names)):
        kw = dict(base_kwargs)
        for n, d in zip(names, deltas):
            kw[n] = float(base_kwargs[n]) * (1 + float(d))
        res = fn(**kw)
        cells.append({"deltas": dict(zip(names, [float(d) for d in deltas])),
                      "inputs": {n: _r(kw[n]) for n in names},
                      **{k: res["outputs"].get(k) for k in _KEY_OUTPUTS[kind]},
                      "verdict": res["verdict"]})
    worst = min(cells, key=lambda c: (c["profit"] if kind == "flip" else c["cash_flow"]) or 0.0)
    return {"kind": kind, "varied": names, "vary": {n: [float(d) for d in vary[n]] for n in names},
            "cells": cells, "worst": worst,
            "passes": sum(c["verdict"] == "pass" for c in cells), "fails": sum(c["verdict"] == "fail" for c in cells)}
