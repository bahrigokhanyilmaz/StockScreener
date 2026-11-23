"""Unit tests for lambdas/shared/valuation.py (NTM EPS, CAGR, recompute, hard-filter recheck)."""
import json
import os
import sys

import pytest

from conftest import LAMBDAS_DIR, REPO_ROOT, load_handler

sys.path.insert(0, os.path.join(LAMBDAS_DIR, "shared"))
import valuation as v  # noqa: E402

TODAY = "2026-11-20"


def row(date, eps, n=3, rev=1000.0, nrev=3):
    return {"date": date, "epsAvg": eps, "numAnalystsEps": n, "revenueAvg": rev, "numAnalystsRevenue": nrev}


@pytest.mark.unit
def test_thin_rule():
    assert v.is_thin(row("2027-12-31", 1.0, n=1), "eps") is True
    assert v.is_thin(row("2027-12-31", 1.0, n=2), "eps") is False
    assert v.is_thin(row("2027-12-31", 0, n=5), "eps") is True            # non-positive
    assert v.is_thin(row("2027-12-31", 1.0, nrev=1), "revenue") is True
    assert v.is_thin({"date": "x", "epsAvg": 1.0}, "eps") is True         # count missing


@pytest.mark.unit
def test_days_to_fye():
    assert v.days_to_fye("2027-01-03", TODAY) == 44


@pytest.mark.unit
def test_ntm_blend_and_fy1_fallback_and_none():
    fut = [row("2027-01-03", 3.115, 4), row("2028-01-03", 3.41667, 4)]
    eps, basis = v.eps_ntm(fut, TODAY)
    w = 44 / 365
    assert eps == pytest.approx(w * 3.115 + (1 - w) * 3.41667, abs=1e-4) and basis == "blend"
    # FY2 thin, FY1 ends >= 180 days out: FY1 is NTM
    eps, basis = v.eps_ntm([row("2027-07-31", 2.0, 4), row("2028-07-31", 2.5, 1)], TODAY)
    assert (eps, basis) == (2.0, "fy1")
    # FY2 thin and FY1 ends soon: no NTM
    assert v.eps_ntm([row("2027-01-03", 2.0, 4), row("2028-01-03", 2.5, 1)], TODAY) == (None, None)
    assert v.eps_ntm([row("2027-07-31", 2.0, 1), row("2028-07-31", 2.5, 4)], TODAY) == (None, None)
    assert v.eps_ntm([], TODAY) == (None, None)


@pytest.mark.unit
def test_cagr_base_is_past_fy_and_endpoint_fy2_or_later():
    past = [row("2026-07-31", 24.0), row("2025-07-31", 20.0)]  # newest first
    fut = [row("2027-07-31", 23.0), row("2028-07-31", 26.0), row("2029-07-31", 29.0)]
    years = (date_diff("2026-07-31", "2029-07-31")) / 365.25
    assert v.est_lt_growth_cagr(past, fut, TODAY) == pytest.approx((29.0 / 24.0) ** (1 / years) - 1, abs=1e-4)


def date_diff(a, b):
    from datetime import date
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


@pytest.mark.unit
def test_cagr_skips_thin_endpoint_and_none_without_endpoint():
    fut = [row("2027-12-31", 2.0), row("2028-12-31", 2.5), row("2029-12-31", 9.0, n=1)]
    g = v.est_lt_growth_cagr([row("2025-12-31", 1.8)], fut, TODAY)
    years = date_diff("2025-12-31", "2028-12-31") / 365.25
    assert g == pytest.approx((2.5 / 1.8) ** (1 / years) - 1, abs=1e-4)
    assert v.est_lt_growth_cagr([], [row("2027-12-31", 2.0)], TODAY) is None    # FY1 only, no FY2+
    assert v.est_lt_growth_cagr([], [row("2027-12-31", 2.0, 1), row("2028-12-31", 3.0, 1)], TODAY) is None


@pytest.mark.unit
def test_cagr_uses_fy1_as_base_when_no_recent_past_row():
    fut = [row("2027-12-31", 2.0), row("2028-12-31", 2.5)]
    stale_past = [row("2024-12-31", 1.0)]                                       # > 400 days old
    g = v.est_lt_growth_cagr(stale_past, fut, TODAY)
    assert g == pytest.approx((2.5 / 2.0) ** (1 / (366 / 365.25)) - 1, abs=1e-4)


@pytest.mark.unit
def test_revenue_cagr_needs_two_thick_rows_over_a_year():
    fut = [row("2027-12-31", 1, rev=100.0), row("2029-12-31", 1, rev=121.0)]
    assert v.est_lt_revenue_growth(fut) == pytest.approx(0.1, abs=1e-3)
    assert v.est_lt_revenue_growth([fut[0], row("2029-12-31", 1, rev=121.0, nrev=1)]) is None
    assert v.est_lt_revenue_growth(fut[:1]) is None


@pytest.mark.unit
def test_recompute_valuation_on_new_price():
    inp = {"eps_ttm": 2.0, "eps_ntm": 4.0, "est_lt_growth": 0.2, "fcf_per_share_fmp": 5.0,
           "revenue_per_share_fmp": 20.0, "analyst_target_price": 60.0}
    out = v.recompute_valuation(inp, 40.0)
    assert out == {"pe_ratio": 20.0, "forward_pe": 10.0, "peg_ratio": 0.5, "price_to_fcf": 8.0,
                   "price_to_sales": 2.0, "target_price_upside": 0.5}


@pytest.mark.unit
def test_recompute_valuation_missing_inputs_are_none():
    out = v.recompute_valuation({"eps_ttm": 0, "eps_ntm": None, "fcf_per_share_fmp": -1}, 40.0)
    assert all(x is None for x in out.values())
    assert all(x is None for x in v.recompute_valuation({"eps_ttm": 2.0}, 0).values())


# recheck_hard_filters must agree with screen_stock on the same inputs
screener = load_handler("stock-screener")
FILTERS = json.load(open(os.path.join(REPO_ROOT, "shared", "config", "screener-filters.json")))["filters"]


@pytest.mark.unit
@pytest.mark.parametrize("pe,peg,pfcf,q1", [
    (10.0, 0.8, 15.0, 12.0), (13.0, 0.8, 15.0, 12.0), (12.0, 0.8, 15.0, 12.0),
    (10.0, 1.0, 20.0, 12.0), (10.0, 1.01, 20.0, 12.0), (10.0, 0.5, 20.5, 12.0),
    (None, 0.5, 10.0, 12.0), (10.0, None, 10.0, 12.0), (10.0, 0.5, None, 12.0),
    (-3.0, 0.5, 10.0, 12.0), (-3.0, 0.5, 10.0, None), (50.0, 0.5, 10.0, None), (51.0, 0.5, 10.0, None),
])
def test_recheck_agrees_with_screen_stock(pe, peg, pfcf, q1):
    stock = {"pe_ratio": pe, "peg_ratio": peg, "price_to_fcf": pfcf, "_pe_industry_median": q1}
    res = screener.screen_stock(stock, FILTERS)["filter_results"]
    expected_failed = sorted(k for k in ("pe_ratio", "peg_ratio", "price_to_fcf") if not res[k]["passes"])
    assert sorted(v.recheck_hard_filters(
        {"pe_ratio": pe, "peg_ratio": peg, "price_to_fcf": pfcf}, q1)) == expected_failed


@pytest.mark.unit
def test_vendored_copies_identical():
    ref = open(os.path.join(LAMBDAS_DIR, "shared", "valuation.py"), "rb").read()
    for lam in ("enrichment", "score-calculator"):
        assert open(os.path.join(LAMBDAS_DIR, lam, "valuation.py"), "rb").read() == ref
