"""
TTM must end at the company's latest reported quarter (round 3, section B).
Base logic (regression): when a company lacked a quarter frame, TTM was
annual(lq_year-1) + CY{lq_year}Q1 - CY{lq_year-1}Q1, the 12 months ending Q1 of the latest
year, and it was stored as current TTM even when the latest quarter is Q2 or Q3. Measured on
2026-11-22: 3,581 net-income, 2,692 revenue, 3,686 operating-cash-flow TTMs came from that stale
fallback. Step 1 now builds every company from its own filings (companyfacts); the same invariants
are asserted on that path. Time is frozen at Sunday 2026-11-22; no real EDGAR calls.
"""
import os
import re
import sys
from datetime import date
import pytest
from conftest import LAMBDAS_DIR
sys.path.insert(0, os.path.join(LAMBDAS_DIR, "fundamentals-fetcher"))
from providers import edgar_provider as ep  # noqa: E402
CF_URL = re.compile(r"https://data.sec.gov/api/xbrl/companyfacts/CIK\d+\.json")
# ---------- companyfacts recovery ----------
def _e(form, start, end, val, filed="2026-11-01"):
    return {"form": form, "start": start, "end": end, "val": val, "filed": filed}


def _facts(tag, entries, unit="USD"):
    return {"facts": {"us-gaap": {tag: {"units": {unit: entries}}}}}


NI = "NetIncomeLoss"


@pytest.mark.regression
def test_companyfacts_uses_the_longest_ytd_not_the_three_month_entry():
    # Q3 10-Q holds a 3-month entry (listed first) and the 9-month YTD, same end date.
    facts = _facts(NI, [
        _e("10-Q", "2026-07-01", "2026-09-30", 31), _e("10-Q", "2026-01-01", "2026-09-30", 63),
        _e("10-Q", "2025-07-01", "2025-09-30", 30), _e("10-Q", "2025-01-01", "2025-09-30", 60),
        _e("10-K", "2025-01-01", "2025-12-31", 100)])
    assert ep.ttm_from_companyfacts(facts, NI, "USD", "2026-09-30") == 103   # base: 100 + 31 - 30 = 101


@pytest.mark.regression
def test_companyfacts_without_a_matching_prior_ytd_is_none_not_the_annual():
    facts = _facts(NI, [_e("10-Q", "2026-01-01", "2026-09-30", 63), _e("10-K", "2025-01-01", "2025-12-31", 100)])
    assert ep.ttm_from_companyfacts(facts, NI, "USD", "2026-09-30") is None   # base returned 100


@pytest.mark.regression
def test_companyfacts_tag_that_stopped_before_the_latest_quarter_is_none():
    facts = _facts(NI, [_e("10-K", "2025-01-01", "2025-12-31", 100)])
    assert ep.ttm_from_companyfacts(facts, NI, "USD", "2026-09-30") is None   # base returned 100


def test_companyfacts_latest_quarter_that_is_a_10k_year_end_returns_the_annual():
    facts = _facts(NI, [_e("10-K", "2026-01-01", "2026-12-31", 120), _e("10-Q", "2026-01-01", "2026-09-30", 90)])
    assert ep.ttm_from_companyfacts(facts, NI, "USD", "2026-12-31") == 120


def test_companyfacts_restated_value_uses_the_latest_filing():
    facts = _facts(NI, [
        _e("10-Q", "2026-01-01", "2026-09-30", 63, filed="2026-10-30"),
        _e("10-Q", "2025-01-01", "2025-09-30", 55, filed="2025-10-30"),
        _e("10-Q", "2025-01-01", "2025-09-30", 60, filed="2026-10-30"),    # restated in the 2026 10-Q
        _e("10-K", "2025-01-01", "2025-12-31", 100)])
    assert ep.ttm_from_companyfacts(facts, NI, "USD", "2026-09-30") == 103


@pytest.mark.regression
def test_companyfacts_q4_is_the_annual_less_the_ytd_so_the_ttm_ends_at_the_latest_quarter():
    # FY2025 = 100, 9-month YTD 2025 = 60 (so Q4 2025 = 40), 9-month YTD 2026 = 63 -> 103.
    facts = _facts(NI, [_e("10-Q", "2026-01-01", "2026-09-30", 63), _e("10-Q", "2025-01-01", "2025-09-30", 60),
                        _e("10-K", "2025-01-01", "2025-12-31", 100)])
    assert ep.ttm_from_companyfacts(facts, NI, "USD", "2026-09-30") == 103


@pytest.mark.regression
def test_companyfacts_annual_from_another_fiscal_year_is_not_used():
    # INTU-like: fiscal year ends July. Latest quarter ends 2026-10-31; the only annual ended 2025-07-31,
    # so there is no annual ending the day before the YTD (2026-08-01) and no TTM.
    facts = _facts(NI, [_e("10-Q", "2026-08-01", "2026-10-31", 7), _e("10-Q", "2025-08-01", "2025-10-31", 6),
                        _e("10-K", "2024-08-01", "2025-07-31", 25)])
    assert ep.ttm_from_companyfacts(facts, NI, "USD", "2026-10-31") is None


@pytest.mark.regression
def test_balance_sheet_is_never_filled_from_the_prior_quarter():
    facts = {"facts": {"us-gaap": {"StockholdersEquity": {"units": {"USD": [
        {"end": "2026-06-30", "val": 70, "form": "10-Q", "filed": "2026-08-01"}]}}}}}
    assert ep.instant_at(facts, "StockholdersEquity", "2026-09-30") is None    # base: 70, a quarter older
    assert ep.instant_at(facts, "StockholdersEquity", "2026-06-30") == 70


def test_facts_latest_end_reads_the_income_and_cash_flow_tags():
    facts = _facts(NI, [_e("10-Q", "2026-01-01", "2026-09-30", 63), _e("10-K", "2025-01-01", "2025-12-31", 100)])
    assert ep.facts_latest_end(facts) == "2026-09-30"
    assert ep.facts_latest_end({"facts": {}}) is None


# ---------- full build from companyfacts ----------
OCF_TAG = "NetCashProvidedByUsedInOperatingActivities"
CAPEX_TAG = "PaymentsToAcquirePropertyPlantAndEquipment"
def _ytd_facts(tag, ytd_now, ytd_prior, annual):
    return {tag: {"units": {"USD": [
        _e("10-Q", "2026-01-01", "2026-09-30", ytd_now), _e("10-Q", "2025-01-01", "2025-09-30", ytd_prior),
        _e("10-K", "2025-01-01", "2025-12-31", annual)]}}}
def _build(monkeypatch, requests_mock, us_gaap, symbols=("AAA",)):
    """Step 1 batch build of `symbols` (CIK 21, 22, ...) from one companyfacts document (toy share counts)."""
    monkeypatch.setattr(ep, "MIN_SHARES", 1)
    monkeypatch.setattr(ep, "_today", lambda: date(2026, 11, 22), raising=False)
    monkeypatch.setattr(ep.time, "sleep", lambda s: None)
    us_gaap = dict(us_gaap)
    us_gaap.setdefault("NetIncomeLoss", _ytd_facts(NI, 63, 60, 100)[NI])
    us_gaap.setdefault("CommonStockSharesOutstanding",
                       {"units": {"shares": [{"end": "2026-09-30", "val": 100, "form": "10-Q"}]}})
    prov = ep.EdgarProvider()
    prov._ticker_to_cik = {sym: 21 + i for i, sym in enumerate(symbols)}
    monkeypatch.setattr(prov, "_load_ticker_mapping", lambda: None)
    requests_mock.get(CF_URL, json={"facts": {"us-gaap": us_gaap}})
    return prov, {st.symbol: st for st in prov.get_fundamentals_batch(list(symbols))}


def test_companyfacts_build_dates_each_stock_by_its_latest_filing(monkeypatch, requests_mock):
    prov, built = _build(monkeypatch, requests_mock, {})
    assert built["AAA"].period_end == "2026-09-30" and built["AAA"].eps == pytest.approx(1.03)
    assert prov.build_stats["built"] == 1 and requests_mock.call_count == 1


def test_icr_is_computed_from_companyfacts_ttms(monkeypatch, requests_mock):
    facts = {**_ytd_facts("OperatingIncomeLoss", 80, 60, 80), **_ytd_facts("InterestExpense", 16, 12, 16)}
    _prov, built = _build(monkeypatch, requests_mock, facts, symbols=("LEV", "LOW"))
    for stock in built.values():
        assert stock.interest_coverage_ratio == pytest.approx((80 + 80 - 60) / (16 + 16 - 12))   # 100 / 20
    assert requests_mock.call_count == 2                     # one companyfacts read per company


# ---------- free cash flow: a missing capex is not zero (round 4, item 3) ----------
@pytest.mark.regression
def test_companyfacts_ocf_without_a_capex_tag_leaves_fcf_none(monkeypatch, requests_mock):
    # OCF TTM = 100 + 80 - 60 = 120. No capex tag: old code returned 120 / 100 = 1.2 (overstated).
    _p, built = _build(monkeypatch, requests_mock, _ytd_facts(OCF_TAG, 80, 60, 100))
    assert built["AAA"].fcf_per_share is None
@pytest.mark.regression
def test_companyfacts_reported_zero_capex_is_a_real_zero(monkeypatch, requests_mock):
    facts = {**_ytd_facts(OCF_TAG, 80, 60, 100), **_ytd_facts(CAPEX_TAG, 0, 0, 0)}
    _p, built = _build(monkeypatch, requests_mock, facts)
    assert built["AAA"].fcf_per_share == pytest.approx(1.2)
def test_companyfacts_positive_capex_is_subtracted(monkeypatch, requests_mock):
    facts = {**_ytd_facts(OCF_TAG, 80, 60, 100), **_ytd_facts(CAPEX_TAG, 30, 20, 40)}   # capex TTM = 50
    _p, built = _build(monkeypatch, requests_mock, facts)
    assert built["AAA"].fcf_per_share == pytest.approx((120 - 50) / 100)
def test_companyfacts_zero_ocf_is_a_value_not_a_gap(monkeypatch, requests_mock):
    facts = {**_ytd_facts(OCF_TAG, 0, 0, 0), **_ytd_facts(CAPEX_TAG, 30, 20, 40)}       # OCF TTM 0, capex 50
    _p, built = _build(monkeypatch, requests_mock, facts)
    assert built["AAA"].fcf_per_share == pytest.approx(-0.5)


def _assembled(monkeypatch, ocf, capex, shares=100):
    """_assemble on raw values: the capex rule, whatever the source of the values."""
    monkeypatch.setattr(ep, "MIN_SHARES", 1)
    prov = ep.EdgarProvider()
    prov._cik_to_company = {31: "Aaa Inc"}
    return prov._assemble("AAA", 31, {"net_income": 50, "stockholders_equity": 500, "shares_outstanding": shares,
                                      "operating_cash_flow": ocf, "capex": capex})
@pytest.mark.regression
def test_assemble_ocf_without_capex_leaves_fcf_none(monkeypatch):
    assert _assembled(monkeypatch, ocf=200, capex=None).fcf_per_share is None   # old code: 2.0
def test_assemble_capex_of_zero_is_a_real_zero(monkeypatch):
    assert _assembled(monkeypatch, ocf=200, capex=0).fcf_per_share == pytest.approx(2.0)
def test_assemble_positive_capex_is_subtracted(monkeypatch):
    assert _assembled(monkeypatch, ocf=200, capex=50).fcf_per_share == pytest.approx(1.5)
def test_assemble_zero_ocf_is_a_value_not_a_gap(monkeypatch):
    assert _assembled(monkeypatch, ocf=0, capex=50).fcf_per_share == pytest.approx(-0.5)   # old code: None


@pytest.mark.regression
def test_per_share_values_use_the_count_dated_at_the_latest_period_not_another_class(monkeypatch, requests_mock):
    """DUOL (2026-12-01): the newest CommonStockSharesOutstanding at any date was one share class
    (16.65M of 49.84M), so FCF per share was 3x FMP's. The count dated at the period end is used."""
    facts = {**_ytd_facts(OCF_TAG, 80, 60, 100), **_ytd_facts(CAPEX_TAG, 30, 20, 40)}   # FCF TTM = 70
    facts["CommonStockSharesOutstanding"] = {"units": {"shares": [
        {"end": "2026-09-30", "val": 200, "form": "10-Q"},
        {"end": "2026-10-25", "val": 30, "form": "10-Q"}]}}                            # other class, later date
    _p, built = _build(monkeypatch, requests_mock, facts)
    assert built["AAA"].fcf_per_share == pytest.approx(70 / 200)      # base code: 70 / 30
