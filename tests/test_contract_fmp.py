"""
Contract tests: recorded FMP responses (tests/fixtures/contracts, copied from the
data-input audit, key-redacted) replayed through the real enrichment functions.

Dates are fixed at TODAY = 2026-11-20 (the session the fixtures were recorded).
Expected values come from the audit: HLIO grades 2.00, targets 77.5 (2 firms),
NTM EPS 3.381; INTU grades 2.39; YALA has no usable estimates or grades.
"""
import json
import os

import pytest

from conftest import load_handler

enrichment = load_handler("enrichment")

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "contracts")
TODAY = "2026-11-20"


def fx(name):
    with open(os.path.join(FIX, name)) as f:
        return json.load(f)


def first(name):
    d = fx(name)
    return d[0] if isinstance(d, list) else d


@pytest.fixture
def fake_fmp(monkeypatch):
    """Route enrichment.fmp_get to recorded fixtures; records the calls."""
    calls = []
    table = {
        "grades": "fmp_grades_{s}.json",
        "price-target-news": "fmp_price-target-news_{s}_limit20.json",
        "analyst-estimates": "fmp_analyst-estimates_{s}.json",
    }

    def _get(path, key, params=None, max_retries=3):
        calls.append((path, dict(params or {})))
        name = table[path].format(s=params["symbol"])
        if not os.path.exists(os.path.join(FIX, name)):
            return []  # no recorded rows: FMP returns an empty list
        return fx(name)

    monkeypatch.setattr(enrichment, "fmp_get", _get)
    monkeypatch.setattr(enrichment, "_UNMAPPED_SEEN", set(), raising=False)
    return calls


def _stock(symbol, **kw):
    s = {"symbol": symbol, "price": 40.0, "eps": 1.855, "revenue_growth_yoy": 0.05,
         "eps_growth_yoy": 0.10, "company_name": ""}
    s.update(kw)
    return s


def _enrich(symbol, company, today=TODAY, **stock_kw):
    prof = first(f"fmp_profile_{symbol}.json")
    stock = _stock(symbol, company_name=company, **stock_kw)
    estimates = enrichment.fetch_fmp_estimates(symbol, "K")
    targets = enrichment.fetch_fmp_targets(symbol, "K", company, TODAY)
    grades = enrichment.fetch_fmp_grades(symbol, "K", TODAY)
    enrichment.enrich_with_fmp(stock, first(f"fmp_ratios-ttm_{symbol}.json"),
                               first(f"fmp_financial-growth_{symbol}.json"),
                               estimates, targets, prof, grades, today=today)
    return stock


# ---------------------------------------------------------------- grades (gap 1)
@pytest.mark.regression
def test_hlio_grades_recommendation_and_baird_downgrade(fake_fmp):
    g = enrichment.fetch_fmp_grades("HLIO", "K", TODAY)
    assert g["recommendation"] == 2.0
    assert g["firm_count"] == 4
    baird = [a for a in g["actions"] if a["firm"] == "Baird"]
    assert baird and baird[0]["action"] == "downgrade" and baird[0]["date"] == "2026-11-06"
    assert (baird[0]["from"], baird[0]["to"]) == ("Outperform", "Neutral")
    # the recommendation never depends on a row-count limit
    assert all("limit" not in p for _, p in fake_fmp)


@pytest.mark.regression
def test_intu_grades_maps_in_line_and_perform(fake_fmp):
    g = enrichment.fetch_fmp_grades("INTU", "K", TODAY)
    assert g["recommendation"] == 2.39
    assert g["unmapped"] == []


@pytest.mark.regression
def test_yala_grades_none_when_nothing_in_window(fake_fmp):
    g = enrichment.fetch_fmp_grades("YALA", "K", TODAY)
    assert g["recommendation"] is None and g["firm_count"] == 0


@pytest.mark.regression
def test_grades_independent_of_old_row_count():
    from analyst import parse_grades
    rows = fx("fmp_grades_HLIO.json")
    old = [{"symbol": "HLIO", "date": "2019-01-01", "gradingCompany": f"Old{i}",
            "previousGrade": "Sell", "newGrade": "Sell", "action": "maintain"} for i in range(200)]
    assert parse_grades(rows, TODAY) == parse_grades(rows + old, TODAY)


# ---------------------------------------------------------------- targets (gap 3)
@pytest.mark.regression
def test_hlio_targets_exclude_glxy_and_stale_rows(fake_fmp):
    t = enrichment.fetch_fmp_targets("HLIO", "K", "Helios Technologies, Inc.", TODAY)
    assert t["target"] == 77.5 and t["count"] == 2
    assert {x["firm"] for x in t["targets"]} == {"J.P. Morgan", "Robert W. Baird"}
    baird = [c for c in t["changes"] if c["firm"] == "Robert W. Baird"][0]
    assert (baird["from_target"], baird["to_target"], baird["date"]) == (85, 65, "2026-11-06")
    assert baird["pct"] <= -10
    assert ("price-target-news", {"symbol": "HLIO", "limit": "50"}) in fake_fmp


@pytest.mark.regression
def test_yala_targets_none_without_rows(fake_fmp):
    t = enrichment.fetch_fmp_targets("YALA", "K", "Yalla Group Limited", TODAY)
    assert t["target"] is None and t["count"] == 0


# ---------------------------------------------------------------- estimates (gaps 4, 10-12)
@pytest.mark.regression
def test_estimates_return_all_rows_ascending_incl_past(fake_fmp):
    rows = enrichment.fetch_fmp_estimates("INTU", "K")
    dates = [r["date"] for r in rows]
    assert dates == sorted(dates) and "2026-07-31" in dates and len(rows) == 10


@pytest.mark.regression
def test_hlio_ntm_eps_forward_pe_and_cagr(fake_fmp):
    s = _enrich("HLIO", "Helios Technologies, Inc.")
    assert s["eps_ntm"] == pytest.approx(3.381, abs=0.005)
    assert s["eps_ntm_basis"] == "blend"
    assert s["screen_price"] == 42.1 and s["screen_price_source"] == "fmp_profile"
    assert s["forward_pe"] == pytest.approx(42.1 / s["eps_ntm"], abs=0.01)
    # CAGR from the past FY (2026-01-03, consensus 2.52551) to FY2028 row (2029-01-03, n=2)
    years = (365 * 3 + 1) / 365.25
    assert s["est_lt_growth"] == pytest.approx((3.84333 / 2.52551) ** (1 / years) - 1, abs=1e-4)
    assert s["estimate_thin"] == [] or "est_lt_growth" not in s["estimate_thin"]
    assert s["analyst_count"] == 4


@pytest.mark.regression
def test_intu_past_fy_is_base_not_future(fake_fmp):
    s = _enrich("INTU", "Intuit Inc.", eps=18.0)
    years = (365 * 3 + 1) / 365.25
    assert s["est_lt_growth"] == pytest.approx((28.61223 / 23.82812) ** (1 / years) - 1, abs=1e-4)
    # FY1 is 2027-07-31, never the already-reported 2026-07-31 row
    assert s["estimates"]["eps_fy1_period_end"] == "2027-07-31"


@pytest.mark.regression
def test_yala_thin_estimates_never_produce_growth(fake_fmp):
    s = _enrich("YALA", "Yalla Group Limited", eps=0.8)
    assert s["est_lt_growth"] is None          # old code fell back to fiveYNetIncomeGrowthPerShare = 0.9393
    assert s["forward_pe"] is None and s["peg_ratio"] is None
    assert "forward_pe" in s["estimate_thin"] and "est_lt_growth" in s["estimate_thin"]
    assert s["analyst_count"] == 1
    assert s["est_lt_revenue_growth"] is None


# ---------------------------------------------------------------- growth (gap 9)
@pytest.mark.regression
def test_growth_keeps_edgar_ttm_and_records_fy(fake_fmp):
    s = _enrich("HLIO", "Helios Technologies, Inc.", eps_growth_yoy=0.10, revenue_growth_yoy=0.05)
    assert s["eps_growth_yoy"] == 0.10 and s["revenue_growth_yoy"] == 0.05
    assert s["eps_growth_fy"] == pytest.approx(0.2479, abs=1e-4)
    assert s["revenue_growth_fy"] == pytest.approx(0.0411, abs=1e-4)
    assert s["growth_fy_period"] == "2026-01-03"
    assert s["eps_growth_basis"] == "ttm_edgar"


@pytest.mark.regression
def test_growth_fy_fallback_only_when_edgar_missing_and_recent(fake_fmp):
    s = _enrich("HLIO", "Helios Technologies, Inc.", eps_growth_yoy=None)
    assert s["eps_growth_yoy"] == pytest.approx(0.2479, abs=1e-4)
    assert s["eps_growth_basis"] == "fy:2026-01-03"
    old = _enrich("YALA", "Yalla Group Limited", eps_growth_yoy=None)  # FY row 2025-12-31: 324 days, recent
    assert old["eps_growth_basis"] == "fy:2025-12-31"
    stale = _enrich("YALA", "Yalla Group Limited", today="2027-03-01", eps_growth_yoy=None)
    assert stale["eps_growth_yoy"] is None and stale["eps_growth_basis"] is None


# ---------------------------------------------------------------- P/E and price basis (gaps 8, N2)
@pytest.mark.regression
def test_pe_is_price_over_edgar_ttm_eps_and_fmp_pe_kept_apart(fake_fmp):
    s = _enrich("HLIO", "Helios Technologies, Inc.", eps=1.855)
    assert s["eps_ttm"] == 1.855
    assert s["pe_ratio"] == round(42.1 / 1.855, 2)
    assert s["pe_ratio_fmp"] == 17.62          # FMP normalised P/E, display only
    assert s["fcf_per_share_fmp"] == pytest.approx(3.6687, abs=1e-3)
    assert s["price_to_fcf"] == round(42.1 / s["fcf_per_share_fmp"], 2)
    assert s["revenue_per_share_fmp"] == pytest.approx(27.3769, abs=1e-3)
    assert s["price_to_sales"] == round(42.1 / s["revenue_per_share_fmp"], 2)
    assert s["target_price_upside"] == round((77.5 - 42.1) / 42.1, 4)


@pytest.mark.regression
def test_missing_edgar_eps_means_no_pe(fake_fmp):
    s = _enrich("HLIO", "Helios Technologies, Inc.", eps=None)
    assert s["pe_ratio"] is None and s["eps_ttm"] is None
    assert s["pe_ratio_fmp"] == 17.62


@pytest.mark.regression
def test_screen_price_falls_back_to_polygon_when_profile_price_missing(fake_fmp):
    stock = _stock("HLIO", company_name="Helios Technologies, Inc.", price=40.0)
    prof = dict(first("fmp_profile_HLIO.json"))
    prof.pop("price")
    enrichment.enrich_with_fmp(stock, first("fmp_ratios-ttm_HLIO.json"), {}, fx("fmp_analyst-estimates_HLIO.json"),
                               {"target": None, "count": 0, "targets": [], "changes": []}, prof, None, today=TODAY)
    assert stock["screen_price"] == 40.0 and stock["screen_price_source"] == "polygon"


@pytest.mark.regression
def test_enriched_stock_carries_analyst_fields(fake_fmp):
    s = _enrich("HLIO", "Helios Technologies, Inc.")
    assert s["analyst_recommendation"] == 2.0 and s["analyst_firm_count"] == 4
    assert s["analyst_target_price"] == 77.5 and s["analyst_target_count"] == 2
    assert any(a["firm"] == "Baird" for a in s["analyst_actions"])
    assert s["grades_unmapped"] == []
    assert s["estimates"]["target_price_avg"] == 77.5 and s["estimates"]["target_price_count"] == 2


@pytest.mark.regression
def test_snapshot_intu_analyst_and_valuation_fields(fake_fmp):
    """Section 4 snapshot, INTU: 22 firms graded, 'In Line'/'Perform' mapped, no price-target rows."""
    s = _enrich("INTU", "Intuit Inc.", eps=18.0)
    assert s["analyst_recommendation"] == 2.39 and s["analyst_firm_count"] == 22
    assert s["grades_unmapped"] == []
    assert s["analyst_target_price"] is None and s["analyst_target_count"] == 0 and s["target_price_upside"] is None
    assert s["analyst_count"] == 20 and s["estimate_thin"] == []
    assert s["screen_price"] == 270.44 and s["screen_price_source"] == "fmp_profile"
    assert s["eps_ntm"] == pytest.approx(23.871, abs=0.005) and s["eps_ntm_basis"] == "blend"
    assert s["estimates"]["eps_fy1_period_end"] == "2027-07-31" and s["estimates"]["eps_fy1"] == 22.97649
    assert s["pe_ratio"] == round(270.44 / 18.0, 2)
    assert s["forward_pe"] == round(270.44 / s["eps_ntm"], 2)
    assert s["price_to_fcf"] == round(270.44 / s["fcf_per_share_fmp"], 2)
    assert s["price_to_sales"] == round(270.44 / s["revenue_per_share_fmp"], 2)
    assert s["peg_ratio"] == round(s["forward_pe"] / (s["est_lt_growth"] * 100), 2)


@pytest.mark.regression
def test_snapshot_yala_analyst_and_valuation_fields(fake_fmp):
    """Section 4 snapshot, YALA: one analyst, no grades, no targets; nothing forward-looking is invented."""
    s = _enrich("YALA", "Yalla Group Limited", eps=0.8)
    assert s["analyst_recommendation"] is None and s["analyst_firm_count"] == 0 and s["analyst_grades"] == []
    assert s["analyst_target_price"] is None and s["analyst_target_count"] == 0
    assert s["analyst_count"] == 1
    assert s["eps_ntm"] is None and s["eps_ntm_basis"] is None
    assert s["forward_pe"] is None and s["peg_ratio"] is None and s["target_price_upside"] is None
    assert s["est_lt_growth"] is None and s["est_lt_revenue_growth"] is None
    assert set(s["estimate_thin"]) == {"forward_pe", "est_lt_growth", "est_lt_revenue_growth"}
    assert s["screen_price"] == 5.54
    assert s["pe_ratio"] == round(5.54 / 0.8, 2)
    assert s["fcf_per_share_fmp"] == 0.0 and s["price_to_fcf"] is None   # non-positive FMP FCF gives no P/FCF
    assert s["price_to_sales"] == round(5.54 / s["revenue_per_share_fmp"], 2)
