"""Bills and subscriptions. Offline; fixtures are two differently shaped CSV exports.

The fixtures carry absolute dates (Nov 2025 - Oct 2026) so `today` is pinned to 2026-10-29.
"""
from __future__ import annotations

import shutil
from datetime import date
from pathlib import Path

import pytest

from luna.skills import bills

FIX = Path(__file__).parent / "fixtures" / "bills"
TODAY = date(2026, 10, 29)


@pytest.fixture
def folder(monkeypatch, tmp_path):
    d = tmp_path / "bills"
    d.mkdir()
    for f in FIX.glob("*.csv"):
        shutil.copy(f, d / f.name)
    monkeypatch.setattr(bills, "BILLS_DIR", d)
    monkeypatch.setattr(bills, "today", lambda: TODAY)
    return d


def test_merchant_key_strips_noise():
    assert bills.merchant_key("NETFLIX.COM 866-579-7172 CA") == "netflix"
    assert bills.merchant_key("LA FITNESS 0123 DALLAS TX") == "la fitness"
    assert bills.merchant_key("PAYPAL *SPOTIFY USA") == "spotify"
    assert bills.merchant_key("AMAZON PRIME*2K3J8ZZ") == "amazon prime"
    assert bills.merchant_key("12345") == "unknown"


def test_import_handles_both_shapes_dedupes_and_counts_skips(folder):
    r = bills.import_statements()
    assert r["files"] == ["bank_debitcredit.csv", "card_signed.csv"]
    assert r["rows_added"] == 39 and r["duplicates"] == 1
    assert r["skipped"] == {"bad date": 1, "no amount": 1}
    assert not r["errors"]
    df = bills._load(folder)
    # charges positive in both files; payments / payroll / refunds negative
    assert (df[df["merchant"] == "netflix"]["amount"] == 15.49).all()
    assert (df[df["merchant"] == "amazon prime"]["amount"] == 14.99).all()
    assert (df[df["merchant"].isin(["payroll nelson", "payment thank"])]["amount"] < 0).all()
    # idempotent
    again = bills.import_statements()
    assert again["rows_added"] == 0 and again["total"] == 39


def test_import_reports_unrecognized_file(folder):
    (folder / "weird.csv").write_text("a,b,c\n1,2,3\n")
    r = bills.import_statements()
    assert "weird.csv" in r["errors"] and "columns not recognized" in r["errors"]["weird.csv"]
    assert r["total"] == 39


def test_import_empty_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(bills, "BILLS_DIR", tmp_path / "none")
    r = bills.import_statements()
    assert r["files"] == [] and r["total"] == 0
    assert bills.recurring()["count"] == 0
    assert "Drop bank or card CSV" in bills.bills_summary()


def test_recurring_finds_monthly_and_keyword_yearly(folder):
    bills.import_statements()
    r = bills.recurring()
    by = {i["merchant"]: i for i in r["items"]}
    assert set(by) == {"netflix", "la fitness", "spotify", "amazon prime", "namecheap domain"}
    assert by["netflix"]["cadence"] == "monthly" and by["netflix"]["count"] == 8
    assert by["netflix"]["next_expected"] == "2026-11-12"
    assert by["namecheap domain"]["cadence"] == "yearly" and by["namecheap domain"]["next_expected"] == "2026-11-20"
    assert by["la fitness"]["last_amount"] == 39.99 and by["la fitness"]["avg_amount"] < 39.99
    # one-offs are not recurring
    assert "chipotle" not in by and "walmart supercenter" not in by
    assert r["monthly_equivalent"] == pytest.approx(15.49 + 33.32 + 10.99 + 14.99 + 14.98 / 12, abs=0.05)


def test_renewals_flags_annual_first(folder):
    bills.import_statements()
    r = bills.renewals(30)
    assert r["count"] == 4
    assert r["upcoming"][0]["merchant"] == "namecheap domain" and r["upcoming"][0]["annual"]
    assert r["annual"][0]["in_days"] == 22
    assert {u["merchant"] for u in r["upcoming"]} == {"namecheap domain", "la fitness", "netflix", "amazon prime"}
    assert bills.renewals(7)["count"] == 1   # only the gym on Nov 3


def test_price_creep_and_missing(folder):
    bills.import_statements()
    creep = bills.price_creep()
    assert [c["merchant"] for c in creep["items"]] == ["la fitness"]
    assert creep["items"][0]["avg_amount"] == pytest.approx(31.99, abs=0.01) and creep["items"][0]["pct"] == 25.0
    missing = bills.missing_charges()
    assert [m["merchant"] for m in missing["items"]] == ["spotify"]
    assert missing["items"][0]["last_date"] == "2026-07-20" and missing["items"][0]["days_overdue"] == 71


def test_summary_text(folder):
    bills.import_statements()
    s = bills.bills_summary()
    assert s.startswith("Bills: 5 recurring (4 monthly, 1 yearly)")
    assert "ANNUAL namecheap domain" in s and "up: la fitness" in s and "stopped: spotify" in s
    assert len(s.splitlines()) <= 12
