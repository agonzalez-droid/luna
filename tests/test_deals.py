"""Deal screener: model math against hand-computed numbers, service records, comps degradation, skill wrappers.

All offline. conftest points LUNA_HOME at a temp dir, so PATHS.records is throwaway; the service
reads cfg.PATHS at call time, so tests that want their own folder repoint it with monkeypatch.
"""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from luna.core import config as cfg
from luna.services.deals import model


# ---- model: flip ---------------------------------------------------------------

def test_flip_seventy_percent_rule_example():
    """ARV 290k, rehab 35k -> MAO 168k. Purchase 180k is over MAO but under +10%: marginal."""
    r = model.flip_analysis(purchase=180_000, rehab=35_000, arv=290_000)
    o = r["outputs"]
    assert o["mao"] == 168_000.0
    assert o["margin_vs_mao"] == -12_000.0
    assert o["contingency"] == 3_500.0 and o["closing_buy"] == 3_600.0 and o["closing_sell"] == 20_300.0
    # holding: taxes 2% of 180k = 3600/yr -> 1800; insurance 0.5% = 900/yr -> 450; utilities 200*6 = 1200
    assert o["holding_costs"] == {"taxes": 1800.0, "insurance": 450.0, "utilities": 1200.0, "total": 3450.0}
    assert o["all_in"] == 245_850.0 and o["profit"] == 44_150.0 and o["cash_in"] == 225_550.0
    assert o["roi"] == pytest.approx(44_150 / 225_550, abs=1e-4)
    assert o["roi_annualized"] == pytest.approx(2 * 44_150 / 225_550, abs=1e-4)
    assert r["verdict"] == "marginal" and "over MAO" in r["rule"]
    # every default is echoed and flagged, never silent
    names = {a["name"]: a for a in r["assumptions"]}
    assert names["taxes_annual"]["source"] == "default" and names["taxes_annual"]["value"] == 3600.0
    assert names["insurance_annual"]["source"] == "default"
    assert names["finance"]["value"] is None
    assert names["mao_rule_pct"]["value"] == 0.70


def test_flip_with_hard_money():
    r = model.flip_analysis(purchase=180_000, rehab=35_000, arv=290_000, finance={"rate": 12, "points": 2, "ltv": 0.8})
    o = r["outputs"]
    assert o["loan"] == 144_000.0
    assert o["interest"] == 8_640.0          # 144k * 12% * 6/12
    assert o["points_cost"] == 2_880.0       # 144k * 2%
    assert o["all_in"] == 257_370.0 and o["profit"] == 32_630.0
    assert o["cash_in"] == 93_070.0          # all_in - closing_sell - loan
    assert o["roi"] == pytest.approx(32_630 / 93_070, abs=1e-4)
    assert r["inputs"]["finance"] == {"rate": 0.12, "points": 0.02, "ltv": 0.8}   # percents normalised


def test_flip_pass_and_fail_rules():
    ok = model.flip_analysis(purchase=150_000, rehab=35_000, arv=290_000)
    assert ok["verdict"] == "pass" and ok["outputs"]["profit"] == 75_125.0
    over = model.flip_analysis(purchase=200_000, rehab=35_000, arv=290_000)
    assert over["verdict"] == "fail" and "10% over MAO" in over["rule"] and over["outputs"]["profit"] > 0
    loser = model.flip_analysis(purchase=260_000, rehab=35_000, arv=290_000)
    assert loser["verdict"] == "fail" and "loses money" in loser["rule"]
    given = model.flip_analysis(purchase=150_000, rehab=35_000, arv=290_000, taxes=4_000, insurance=1_200, utilities_monthly=150)
    assert given["outputs"]["holding_costs"]["total"] == 4_000 / 2 + 600 + 900
    assert all(a["source"] == "given" for a in given["assumptions"] if a["name"] in ("taxes_annual", "insurance_annual", "utilities_monthly"))
    with pytest.raises(ValueError):
        model.flip_analysis(purchase=0, rehab=1, arv=1)


# ---- model: rental -------------------------------------------------------------

def test_rental_all_cash_numbers():
    r = model.rental_analysis(purchase=180_000, rent=1_900, rehab=10_000, taxes=3_600, insurance=1_200)
    o = r["outputs"]
    assert o["gross_rent"] == 22_800.0 and o["vacancy"] == 1_824.0 and o["egi"] == 20_976.0
    assert o["opex"]["mgmt"] == 1_678.08 and o["opex"]["maint"] == 1_824.0 and o["opex"]["capex"] == 1_140.0
    assert o["opex"]["total"] == 9_442.08 and o["noi"] == 11_533.92
    assert o["basis"] == 193_600.0
    assert o["cap_rate"] == pytest.approx(11_533.92 / 193_600, abs=1e-4)
    assert o["dscr"] is None and o["debt_service"] == 0.0
    assert o["cash_flow"] == 11_533.92 and o["cash_invested"] == 193_600.0
    assert o["one_pct_rule"] is True and o["one_pct_rent"] == 1_900.0
    assert o["break_even_rent"] == pytest.approx(4_800 / (12 * (0.92 * 0.92 - 0.13)), abs=0.01)
    assert r["verdict"] == "marginal" and "cap rate" in r["rule"]
    assert all(a["source"] == "given" for a in r["assumptions"] if a["name"] in ("taxes_annual", "insurance_annual"))


def test_rental_financed_dscr_and_defaults_flagged():
    r = model.rental_analysis(purchase=180_000, rent=1_900, rehab=10_000, taxes=3_600, insurance=1_200,
                              finance={"rate": 0.07, "ltv": 0.75, "term_years": 30})
    o = r["outputs"]
    assert o["loan"] == 135_000.0
    assert o["debt_service"] == pytest.approx(898.16 * 12, abs=1.0)   # $135k at 7%/30y is $898.16 a month
    assert o["dscr"] == pytest.approx(11_533.92 / (898.16 * 12), abs=0.01)
    assert r["verdict"] == "marginal" and "DSCR" in r["rule"]
    assert o["cash_invested"] == 193_600.0 - 135_000.0
    # defaults: taxes and insurance estimated and flagged
    d = model.rental_analysis(purchase=100_000, rent=1_500)
    names = {a["name"]: a for a in d["assumptions"]}
    assert names["taxes_annual"] == {"name": "taxes_annual", "value": 2_000.0, "source": "default",
                                     "note": names["taxes_annual"]["note"]}
    assert "county" in names["taxes_annual"]["note"] and names["insurance_annual"]["source"] == "default"
    assert d["verdict"] == "pass"
    # underwater
    bad = model.rental_analysis(purchase=400_000, rent=1_500, finance={"rate": 0.07, "ltv": 0.8, "term_years": 30})
    assert bad["verdict"] == "fail"
    with pytest.raises(ValueError):
        model.rental_analysis(purchase=100_000, rent=0)


def test_amortization_zero_rate():
    assert model._amortized_annual_debt_service(120_000, 0.0, 10) == 12_000.0
    assert model._amortized_annual_debt_service(0, 0.07, 30) == 0.0


# ---- model: sensitivity --------------------------------------------------------

def test_sensitivity_grid_flip_default_and_custom():
    base = {"purchase": 180_000, "rehab": 35_000, "arv": 290_000}
    s = model.sensitivity("flip", base)
    assert s["varied"] == ["arv", "rehab"] and len(s["cells"]) == 9
    centre = next(c for c in s["cells"] if c["deltas"] == {"arv": 0.0, "rehab": 0.0})
    assert centre["profit"] == 44_150.0 and centre["verdict"] == "marginal"
    assert s["worst"]["deltas"] == {"arv": -0.1, "rehab": 0.2}
    assert s["worst"]["profit"] < centre["profit"]
    assert s["fails"] >= 1 and s["passes"] + s["fails"] <= 9
    custom = model.sensitivity("rental", {"purchase": 100_000, "rent": 1_500}, {"rent": [-0.2, 0.2]})
    assert len(custom["cells"]) == 2 and custom["cells"][0]["inputs"] == {"rent": 1_200.0}
    with pytest.raises(ValueError):
        model.sensitivity("land", base)


# ---- service -------------------------------------------------------------------

@pytest.fixture
def records(tmp_path, monkeypatch) -> Path:
    from luna.services.quant.common import paths_under
    monkeypatch.setattr(cfg, "PATHS", paths_under(tmp_path))
    return cfg.PATHS.records


@pytest.fixture
def offline(monkeypatch):
    def boom(*a, **k):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(httpx, "get", boom)


def _client():
    from fastapi.testclient import TestClient
    from luna.services.deals import service
    return TestClient(service.app)


def test_screen_writes_record_and_degrades_without_property(records, offline):
    c = _client()
    r = c.post("/deals/screen", json={"kind": "flip", "address": "1234 N Main St, Fort Worth TX",
                                      "inputs": {"purchase": 180_000, "rehab": 35_000, "arv": 290_000}})
    assert r.status_code == 200, r.text
    rec = r.json()
    assert rec["verdict"] == "marginal" and rec["outputs"]["mao"] == 168_000.0
    assert rec["comps"] == [] and "not reachable" in rec["comps_note"]
    assert rec["subject_parcel"] is None
    assert len(rec["sensitivity"]["cells"]) == 9
    files = list(records.glob("deal_*.json"))
    assert len(files) == 1 and files[0].name == f"deal_{rec['id']}.json"
    on_disk = json.loads(files[0].read_text())
    assert on_disk["assumptions"] == rec["assumptions"] and on_disk["inputs"]["arv"] == 290_000.0
    # Tier 1: audit-logged
    from luna.core.audit import recent
    assert any(a["action"] == "deal_screen" and a["tier"] == 1 for a in recent(5))
    # read back + list
    assert c.get(f"/deals/{rec['id']}").json()["id"] == rec["id"]
    lst = c.get("/deals").json()
    assert lst["count"] == 1 and lst["deals"][0]["headline"] == 44_150.0 and lst["deals"][0]["verdict"] == "marginal"
    assert c.get("/deals/nope").status_code == 404
    assert c.get("/deals/../etc").status_code in (404, 422)
    h = c.get("/health").json()
    assert h["service"] == "deals" and h["records"] == 1 and h["read_only"] is True


def test_screen_rental_and_bad_inputs(records, offline):
    c = _client()
    r = c.post("/deals/screen", json={"kind": "rental", "inputs": {"purchase": 100_000, "rent": 1_500}}).json()
    assert r["verdict"] == "pass" and r["outputs"]["one_pct_rule"] is True
    assert "no address" in r["comps_note"]
    assert c.post("/deals/screen", json={"kind": "flip", "inputs": {"purchase": 1}}).status_code == 422
    assert c.post("/deals/screen", json={"kind": "flip", "inputs": {"purchase": 0, "rehab": 1, "arv": 1}}).status_code == 422
    assert c.post("/deals/screen", json={"kind": "land", "inputs": {}}).status_code == 422


class _Resp:
    def __init__(self, payload: dict, status: int = 200):
        self._p, self.status_code = payload, status

    def json(self):
        return self._p

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("err", request=None, response=None)


def test_comps_from_property_intel_same_street(records, monkeypatch):
    rows = [{"parcel_id": "P1", "situs_address": "1200 MAIN ST", "est_value": 150_000.0, "signal_count": 2},
            {"parcel_id": "P2", "situs_address": "9 ELM AVE", "est_value": None, "signal_count": 1},
            {"parcel_id": "P3", "situs_address": "1300 N MAIN STREET", "est_value": 160_000.0, "signal_count": 0}]

    def fake_get(url, params=None, timeout=None):
        if url.endswith("/property/explain/P1"):
            return _Resp({"available": True, "parcel_id": "P1", "fields": {"situs_address": "1200 MAIN ST"}})
        if "/property/search" in url:
            assert timeout == 2.0 and params["min_signals"] == 0
            return _Resp({"available": True, "rows": rows})
        return _Resp({}, 404)
    monkeypatch.setattr(httpx, "get", fake_get)
    c = _client()
    rec = c.post("/deals/screen", json={"kind": "flip", "address": "1234 Main St", "parcel_id": "P1",
                                        "inputs": {"purchase": 150_000, "rehab": 35_000, "arv": 290_000}}).json()
    assert [x["parcel_id"] for x in rec["comps"]] == ["P1", "P3"]
    assert "est_value" not in rec["comps"][0] or rec["comps"][0]["est_value"] == 150_000.0
    assert "not verified sales" in rec["comps_note"]
    assert rec["subject_parcel"]["parcel_id"] == "P1"
    # no DB loaded on the property side -> no comps, said plainly
    monkeypatch.setattr(httpx, "get", lambda url, params=None, timeout=None: _Resp({"available": False, "rows": []}))
    rec2 = c.post("/deals/screen", json={"kind": "flip", "address": "1234 Main St",
                                         "inputs": {"purchase": 150_000, "rehab": 35_000, "arv": 290_000}}).json()
    assert rec2["comps"] == [] and "no database" in rec2["comps_note"]


def test_street_key():
    from luna.services.deals.service import _street_key
    assert _street_key("1234 N Main St, Fort Worth TX") == "main"
    assert _street_key("1300 N MAIN STREET") == "main"
    assert _street_key("") == "" and _street_key("12345") == ""


def test_cli_flip(records, offline, capsys):
    from luna.services.deals import service
    assert service.main(["flip", "--purchase", "180000", "--rehab", "35000", "--arv", "290000"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["verdict"] == "marginal" and out["outputs"]["mao"] == 168_000.0
    assert service.main(["rental", "--purchase", "100000", "--rent", "1500"]) == 0
    assert json.loads(capsys.readouterr().out)["verdict"] == "pass"
    assert len(list(records.glob("deal_*.json"))) == 2


# ---- skills --------------------------------------------------------------------

def test_deal_skills_with_mocked_http(monkeypatch):
    from luna.skills import deals as ds
    calls = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        calls["post"] = (url, json)
        return _Resp({"id": "X1", "kind": json["kind"], "address": json["address"], "verdict": "pass", "rule": "fine",
                      "outputs": {"profit": 1.0}, "assumptions": [], "comps": [], "comps_note": "none", "sensitivity": {}})

    def fake_get(url, timeout=None, **k):
        calls["get"] = url
        if url.endswith("/deals"):
            return _Resp({"count": 1, "deals": [{"id": "X1"}]})
        return _Resp({"id": "X1", "kind": "flip", "verdict": "pass", "rule": "fine", "inputs": {}, "outputs": {}})
    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "get", fake_get)
    out = ds.deal_screen("flip", purchase=180_000, arv=290_000, rehab=35_000, address="1 Main St")
    assert calls["post"][0] == "http://127.0.0.1:8106/deals/screen"
    assert calls["post"][1]["inputs"] == {"purchase": 180_000.0, "rehab": 35_000.0, "arv": 290_000.0}
    assert out["verdict"] == "pass" and out["id"] == "X1" and "sensitivity" not in out
    assert ds.deal_screen("rental", purchase=100_000, rent=1_500)["id"] == "X1"
    assert calls["post"][1]["inputs"] == {"purchase": 100_000.0, "rehab": 0.0, "rent": 1_500.0}
    assert "error" in ds.deal_screen("flip", purchase=1)          # no arv
    assert "error" in ds.deal_screen("rental", purchase=1)        # no rent
    assert "error" in ds.deal_screen("land", purchase=1)
    assert ds.deal_list()["deals"] == [{"id": "X1"}]
    assert ds.deal_explain("X1")["verdict"] == "pass" and calls["get"].endswith("/deals/X1")


def test_deal_skills_degrade_and_memo_from_local_record(records, offline, monkeypatch):
    from luna.services.deals import service
    from luna.skills import deals as ds
    monkeypatch.setattr(httpx, "post", httpx.get)   # post also down
    assert "error" in ds.deal_screen("flip", purchase=180_000, arv=290_000, rehab=35_000)
    assert ds.deal_list()["deals"] == [] and "not reachable" in ds.deal_list()["error"]
    assert ds.deal_memo("nope").startswith("No deal nope")
    # a record on disk still renders a memo with the service down (llm is the stub here)
    monkeypatch.setattr(ds, "PATHS", cfg.PATHS)
    rec = service.run_screen("flip", {"purchase": 180_000, "rehab": 35_000, "arv": 290_000}, address="1234 Main St")
    memo = ds.deal_memo(rec["id"])
    lines = memo.splitlines()
    assert lines[0].startswith(f"Deal {rec['id']}: 1234 Main St (flip)")
    assert lines[1].startswith("Verdict: MARGINAL.") and "168,000" in lines[1]
    assert "Profit $44,150" in memo and "MAO $168,000" in memo and "all cash" in memo
    assert "Comps: none." in memo and "Worst case" in memo
    assert "Defaulted, not given" in memo and "taxes_annual" in memo
    assert "[no model available]" not in memo
    # a model that keeps the verdict wins; one that drops it loses to the template
    monkeypatch.setattr(ds.llm, "ask", lambda *a, **k: {"text": "MARGINAL. Over MAO by $12,000. Profit $44,150.", "route": "claude"})
    assert ds.deal_memo(rec["id"]).startswith("MARGINAL.")
    monkeypatch.setattr(ds.llm, "ask", lambda *a, **k: {"text": "Looks interesting, maybe consider it further.", "route": "ollama"})
    assert ds.deal_memo(rec["id"]) == memo
    rental = service.run_screen("rental", {"purchase": 100_000, "rent": 1_500}, address="")
    m2 = ds.render_memo(rental)
    assert "(rental)" in m2 and "Cap rate" in m2 and "1% rule: yes" in m2 and "no address" in m2
