"""
Round 4, item 4: eps_growth_yoy and revenue_growth_yoy are None more often since the TTM rule
(INTU: prior-year TTM not derivable; SCSC, EEFT: no TTM ending at the latest quarter). One test per
consumer. Trace (file, behaviour on None):

  Step 2 pre-screen   stock-screener screen_stock(is_prescreen=True): neither field is a hard filter;
                      revenue_growth_yoy only feeds the operating-margin override -> None = no override.
  Step 3 pre-filter   enrichment.local_prefilter: no `_prefilter_peg` (not 0, no crash).
  Step 3 FMP          enrichment.enrich_with_fmp: the FMP fiscal-year value fills in only within 400 days.
  Step 3 flag         enrichment.is_revenue_accel_underpriced: None input -> False.
  Step 4 full screen  screen_stock(is_prescreen=False): operating margin <= 0 and growth None -> FAIL.
  Step 7              score-calculator: a flag that rests on a cleared value is reset; the +5 bonus goes.
  Step 7 re-check     valuation.recheck_hard_filters never reads growth; equal to screen_stock.
  Step 8              alert-checker: no field read; None must not crash any check.
  API                 passes None through.
Frontend: tests in frontend/src/__tests__/filters.test.ts and stocktable.test.tsx.
"""
import pytest

from conftest import load_handler

screener = load_handler("stock-screener")
enrichment = load_handler("enrichment")
sc = load_handler("score-calculator")
alerts = load_handler("alert-checker")
api = load_handler("api")

FILTERS = screener.load_default_filters()


def stock(**over):
    s = {"symbol": "INTU", "debt_to_equity": 0.3, "quick_ratio": 2.0, "operating_margin": 0.2,
         "est_lt_revenue_growth": 0.1, "pe_ratio": 10.0, "_pe_industry_median": 20.0, "peg_ratio": 0.5,
         "price_to_fcf": 10.0, "eps_growth_yoy": 0.1, "revenue_growth_yoy": 0.1}
    s.update(over)
    return s


# ---------- Step 2 / Step 4: hard filters ----------
def test_neither_growth_field_is_a_hard_filter():
    assert "eps_growth_yoy" not in FILTERS and "revenue_growth_yoy" not in FILTERS


@pytest.mark.parametrize("prescreen", [True, False])
def test_none_growth_does_not_change_pass_or_fail_when_margin_is_positive(prescreen):
    base = screener.screen_stock(stock(), FILTERS, is_prescreen=prescreen)
    none = screener.screen_stock(stock(eps_growth_yoy=None, revenue_growth_yoy=None), FILTERS, is_prescreen=prescreen)
    assert none["passes_screen"] is base["passes_screen"] is True
    assert none["filter_results"] == base["filter_results"]


@pytest.mark.regression
@pytest.mark.parametrize("prescreen", [True, False])
def test_negative_margin_with_none_revenue_growth_gets_no_override_and_fails(prescreen):
    """Missing Data = FAIL: the high-growth override needs a revenue growth value."""
    result = screener.screen_stock(stock(operating_margin=-0.05, revenue_growth_yoy=None), FILTERS, is_prescreen=prescreen)
    margin = result["filter_results"]["operating_margin"]
    assert margin["passes"] is False and "override" not in margin
    assert result["passes_screen"] is False


def test_negative_margin_with_revenue_growth_over_20_percent_is_overridden():
    result = screener.screen_stock(stock(operating_margin=-0.05, revenue_growth_yoy=0.25), FILTERS)
    assert result["filter_results"]["operating_margin"]["override"] == "high_revenue_growth"
    assert result["passes_screen"] is True


def test_revenue_growth_of_exactly_20_percent_is_not_enough():
    result = screener.screen_stock(stock(operating_margin=-0.05, revenue_growth_yoy=0.20), FILTERS)
    assert result["filter_results"]["operating_margin"]["passes"] is False


def test_none_margin_fails_even_with_high_revenue_growth():
    result = screener.screen_stock(stock(operating_margin=None, revenue_growth_yoy=0.5), FILTERS)
    assert result["filter_results"]["operating_margin"]["passes"] is False and result["passes_screen"] is False


def test_the_step4_fmp_fallback_growth_enables_the_override_that_edgar_none_would_block():
    """Step 3 writes the FMP fiscal-year growth into revenue_growth_yoy when EDGAR has none, so Step 4 sees it."""
    s = stock(operating_margin=-0.05, revenue_growth_yoy=None, eps=2.0, price=50.0)
    enrichment.enrich_with_fmp(s, {"operatingProfitMarginTTM": -0.05}, {"date": "2026-06-30", "revenueGrowth": 0.3},
                               [], {}, {"price": 50.0, "marketCap": 1e9}, {}, today="2026-11-22")
    assert s["revenue_growth_yoy"] == 0.3 and s["revenue_growth_basis"] == "fy:2026-06-30"
    assert screener.screen_stock({**s, "debt_to_equity": 0.3, "quick_ratio": 2.0}, FILTERS)["filter_results"][
        "operating_margin"]["override"] == "high_revenue_growth"


# ---------- Step 3 ----------
@pytest.fixture
def prefilter(aws_env, monkeypatch):
    monkeypatch.delenv("RAW_DATA_BUCKET", raising=False)
    return lambda stocks, prices: enrichment.local_prefilter(stocks, prices)


@pytest.mark.regression
def test_prefilter_with_none_eps_growth_has_no_prefilter_peg_and_keeps_a_cheap_pe_stock(prefilter):
    s = {"symbol": "INTU", "eps": 5.0, "eps_growth_yoy": None, "fcf_per_share": 10.0, "revenue_per_share": 40.0}
    candidates, enriched, *_ = prefilter([s], {"INTU": 40.0})            # P/E 8, P/FCF 4
    assert "_prefilter_peg" not in enriched[0]
    assert [c["symbol"] for c in candidates] == ["INTU"]


def test_prefilter_with_none_eps_growth_and_a_rich_pe_is_not_a_candidate(prefilter):
    s = {"symbol": "RICH", "eps": 1.0, "eps_growth_yoy": None, "fcf_per_share": 10.0}
    candidates, enriched, *_ = prefilter([s], {"RICH": 80.0})            # P/E 80 >= 50, no PEG to rescue it
    assert candidates == [] and "_prefilter_peg" not in enriched[0]


def test_prefilter_with_positive_eps_growth_still_computes_the_peg(prefilter):
    s = {"symbol": "G", "eps": 1.0, "eps_growth_yoy": 0.5, "fcf_per_share": 10.0}
    _, enriched, *_ = prefilter([s], {"G": 40.0})                         # P/E 40, growth 50 -> PEG 0.8
    assert enriched[0]["_prefilter_peg"] == 0.8


def test_prefilter_with_zero_or_negative_growth_has_no_peg(prefilter):
    for growth in (0.0, -0.1):
        s = {"symbol": "G", "eps": 1.0, "eps_growth_yoy": growth, "fcf_per_share": 10.0}
        assert "_prefilter_peg" not in prefilter([s], {"G": 40.0})[1][0]


@pytest.mark.regression
@pytest.mark.parametrize("fwd,trail,ps,med", [(None, 0.1, 1.0, 2.0), (0.2, None, 1.0, 2.0),
                                              (0.2, 0.1, None, 2.0), (0.2, 0.1, 1.0, None)])
def test_revenue_accel_flag_is_false_when_any_input_is_none(fwd, trail, ps, med):
    assert enrichment.is_revenue_accel_underpriced(fwd, trail, ps, med) is False


def test_revenue_accel_flag_with_zero_trailing_growth_is_a_real_value():
    assert enrichment.is_revenue_accel_underpriced(0.2, 0.0, 1.0, 2.0) is True


def _fmp(stock_, growth, today="2026-11-22"):
    enrichment.enrich_with_fmp(stock_, {}, growth, [], {}, {"price": 50.0}, {}, today=today)
    return stock_


@pytest.mark.regression
def test_fmp_growth_fills_a_none_edgar_value_only_within_400_days():
    fresh = _fmp({"symbol": "A", "eps": 2.0, "eps_growth_yoy": None, "revenue_growth_yoy": None},
                 {"date": "2025-12-31", "epsgrowth": 0.12, "revenueGrowth": 0.07})
    assert (fresh["eps_growth_yoy"], fresh["eps_growth_basis"]) == (0.12, "fy:2025-12-31")
    assert (fresh["revenue_growth_yoy"], fresh["revenue_growth_basis"]) == (0.07, "fy:2025-12-31")
    old = _fmp({"symbol": "A", "eps": 2.0, "eps_growth_yoy": None, "revenue_growth_yoy": None},
               {"date": "2025-01-31", "epsgrowth": 0.12, "revenueGrowth": 0.07})      # 660 days
    assert old["eps_growth_yoy"] is None and old["eps_growth_basis"] is None
    assert old["revenue_growth_yoy"] is None and old["revenue_growth_basis"] is None


def test_edgar_growth_wins_over_the_fmp_value_and_none_stays_none_without_fmp_growth():
    edgar = _fmp({"symbol": "A", "eps": 2.0, "eps_growth_yoy": 0.3, "revenue_growth_yoy": 0.2},
                 {"date": "2025-12-31", "epsgrowth": 0.12, "revenueGrowth": 0.07})
    assert edgar["eps_growth_yoy"] == 0.3 and edgar["eps_growth_basis"] == "ttm_edgar"
    nothing = _fmp({"symbol": "A", "eps": 2.0, "eps_growth_yoy": None, "revenue_growth_yoy": None}, {})
    assert nothing["eps_growth_yoy"] is None and nothing["revenue_accel_underpriced"] is False


# ---------- Step 7 ----------
@pytest.mark.regression
def test_flag_resting_on_a_cleared_input_is_reset_and_the_bonus_goes():
    s = {"symbol": "K", "revenue_accel_underpriced": True, "est_lt_revenue_growth": 0.2,
         "revenue_growth_yoy": None, "price_to_sales": 1.0}                    # EDGAR gate cleared trailing growth
    sc.reset_revenue_accel_flag_on_missing_input(s)
    assert s["revenue_accel_underpriced"] is False
    scored = sc.calculate_investability_score(
        {**s, "fundamental_score": 60.0, "sentiment": {}, "competition": {"competition_score": 3}}, [], "2026-11-22")
    assert scored["score_breakdown"]["rev_accel_bonus"] == 0.0              # old code: 5.0


def test_flag_with_all_inputs_present_keeps_the_bonus():
    s = {"symbol": "K", "revenue_accel_underpriced": True, "est_lt_revenue_growth": 0.2,
         "revenue_growth_yoy": 0.0, "price_to_sales": 1.0}                      # 0.0 is a value, not missing
    sc.reset_revenue_accel_flag_on_missing_input(s)
    assert s["revenue_accel_underpriced"] is True


def test_the_step7_edgar_gate_clears_both_growth_fields_when_period_end_is_stale():
    s = {"symbol": "K", "eps_ttm": 2.0, "period_end": "2026-03-31", "eps_growth_yoy": 0.1, "revenue_growth_yoy": 0.1,
         "passes_screen": True}
    sc.apply_freshness_gate(s, "2026-11-22")
    assert s["eps_growth_yoy"] is None and s["revenue_growth_yoy"] is None and s["passes_screen"] is False


def test_step7_recheck_ignores_growth_and_matches_screen_stock_with_none_growth():
    import valuation
    values = {"pe_ratio": 10.0, "peg_ratio": 0.5, "price_to_fcf": 10.0}
    assert valuation.recheck_hard_filters(values, 20.0) == []
    result = screener.screen_stock(stock(eps_growth_yoy=None, revenue_growth_yoy=None), FILTERS)
    failed = [n for n in ("pe_ratio", "peg_ratio", "price_to_fcf") if not result["filter_results"][n]["passes"]]
    assert failed == valuation.recheck_hard_filters(values, 20.0)


# ---------- Step 8 and API ----------
def test_alert_checks_accept_stocks_with_none_growth_fields():
    row = {"symbol": "INTU", "company_name": "Intuit", "passes_screen": True, "investability_score": 55.0,
           "eps_growth_yoy": None, "revenue_growth_yoy": None, "eps_growth_fy": None, "sentiment": {}}
    found, updates = alerts.check_tracking_changes([row], {}, "2026-11-22")
    assert found[0]["type"] == "new_passing" and updates[0]["status"] == "ACTIVE"
    assert alerts.check_low_investability_alerts([row]) == []
    assert alerts.check_risk_flag_alerts([row]) == [] and alerts.check_analyst_alerts([row], "2026-11-22") == []


def test_api_passes_none_growth_through_unchanged():
    item = {"symbol": "INTU", "eps_growth_yoy": None, "revenue_growth_yoy": None, "investability_score": 50.0}
    api.attach_staleness(item, "2026-11-22")
    api.attach_score_status(item)
    assert item["eps_growth_yoy"] is None and item["revenue_growth_yoy"] is None
