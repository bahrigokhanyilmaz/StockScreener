"""
TTM must end at the company's latest reported quarter (round 3, section B).

Base logic (regression): when a company lacked a quarter frame, TTM was
annual(lq_year-1) + CY{lq_year}Q1 - CY{lq_year-1}Q1, the 12 months ending Q1 of the latest
year, and it was stored as current TTM even when the latest quarter is Q2 or Q3. Measured on
2026-11-22 (latest frame CY2026Q3, 4,685 companies): 3,581 net-income, 2,692 revenue,
3,686 operating-cash-flow TTMs came from that stale fallback.

Time is frozen at Sunday 2026-11-22 (latest session Friday 2026-11-20); no real EDGAR calls.
"""
import os
import re
import sys
from datetime import date

import pytest

from conftest import LAMBDAS_DIR

sys.path.insert(0, os.path.join(LAMBDAS_DIR, "fundamentals-fetcher"))
from providers import edgar_provider as ep  # noqa: E402

BASE = "https://data.sec.gov/api/xbrl/frames/us-gaap"
QEND = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}
QSTART = {1: "01-01", 2: "04-01", 3: "07-01", 4: "10-01"}


def _q(cik, y, q, val):
    return {"cik": cik, "start": f"{y}-{QSTART[q]}", "end": f"{y}-{QEND[q]}", "val": val}


def _year(cik, y, val):
    return {"cik": cik, "start": f"{y}-01-01", "end": f"{y}-12-31", "val": val}


# Company 1 (calendar): 2025 quarters are 10, 20, 30, 40 (FY2025 = 100); 2026 Q1-Q3 are 11, 21, 31.
#   True TTM ending 2026-09-30 = 40 + 11 + 21 + 31 = 103. Base fallback: 100 + 11 - 10 = 101.
# Company 2: Q2 2026 missing (not a Q4 gap).
# Company 3: no annual row and no Q4 frame.
# Company 4 (INTU-like): fiscal year ends July, so its CY2025 annual row ended 2025-07-31.
# Company 5 (added per test): all four quarters present.
def make_frames():
    return {"NetIncomeLoss": {
        "CY2026Q3": [_q(1, 2026, 3, 31), _q(2, 2026, 3, 33), _q(3, 2026, 3, 5),
                     {"cik": 4, "start": "2026-08-01", "end": "2026-10-31", "val": 7}],
        "CY2026Q2": [_q(1, 2026, 2, 21), _q(3, 2026, 2, 4)],
        "CY2026Q1": [_q(1, 2026, 1, 11), _q(2, 2026, 1, 13), _q(3, 2026, 1, 3)],
        "CY2025Q4": [_q(3, 2025, 4, 2), {"cik": 4, "start": "2025-11-01", "end": "2026-01-31", "val": 6}],
        "CY2025Q3": [_q(1, 2025, 3, 30), _q(2, 2025, 3, 30)],
        "CY2025Q2": [_q(1, 2025, 2, 20), _q(2, 2025, 2, 20)],
        "CY2025Q1": [_q(1, 2025, 1, 10), _q(2, 2025, 1, 10)],
        "CY2025": [_year(1, 2025, 100), _year(2, 2025, 90),
                   {"cik": 4, "start": "2024-08-01", "end": "2025-07-31", "val": 25}],
    }}


@pytest.fixture
def frames_db():
    return make_frames()


@pytest.fixture
def provider(monkeypatch, requests_mock, frames_db):
    monkeypatch.setattr(ep, "_today", lambda: date(2026, 11, 22), raising=False)
    monkeypatch.setattr(ep.time, "sleep", lambda s: None)

    def respond(request, context):
        m = re.match(rf"{BASE}/(\w+)/(\w+)/(CY\w+)\.json", request.url)
        rows = frames_db.get(m.group(1), {}).get(m.group(3)) if m else None
        if rows is None:
            context.status_code = 404
            return {}
        return {"data": rows}

    requests_mock.get(re.compile(rf"{BASE}/.*"), json=respond)
    prov = ep.EdgarProvider()
    prov._ticker_to_cik = {}
    return prov


@pytest.mark.regression
def test_q4_gap_is_derived_so_the_ttm_ends_at_the_latest_quarter(provider):
    frames = provider._fetch_all_frames()
    assert provider._latest_quarter == "CY2026Q3"
    # Q4 2025 = annual - Q1 - Q2 - Q3 = 40; TTM = 40 + 11 + 21 + 31 = 103 (base logic stored 101)
    assert frames["net_income"][1] == 103


@pytest.mark.regression
def test_a_missing_non_q4_quarter_is_never_filled_with_a_stale_ttm(provider):
    frames = provider._fetch_all_frames()
    # Company 2 lacks Q2 2026. Base logic stored annual + Q1 - Q1 = 90 + 13 - 10 (ending Q1 2026).
    assert 2 not in frames["net_income"]


@pytest.mark.regression
def test_annual_from_another_fiscal_year_is_not_used(provider):
    frames = provider._fetch_all_frames()
    # Company 4's annual row is the year ended 2025-07-31, 15 months before its latest quarter.
    assert 4 not in frames["net_income"]


def test_all_four_quarters_present_is_a_direct_sum(provider, frames_db):
    ni = frames_db["NetIncomeLoss"]
    ni["CY2025Q4"].append(_q(5, 2025, 4, 9))
    for q in (1, 2, 3):
        ni[f"CY2026Q{q}"].append(_q(5, 2026, q, 1))
    assert provider._fetch_all_frames()["net_income"][5] == 12


def test_ttm_stats_count_direct_derived_and_missing(provider):
    provider._fetch_all_frames()
    stats = provider.ttm_stats["net_income"]
    assert stats["derived_q4"] == 1          # company 1
    assert stats["missing"] >= 2             # companies 2 and 4 (3 has no annual)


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


def test_facts_latest_end_reads_the_income_and_cash_flow_tags():
    facts = _facts(NI, [_e("10-Q", "2026-01-01", "2026-09-30", 63), _e("10-K", "2025-01-01", "2025-12-31", 100)])
    assert ep.facts_latest_end(facts) == "2026-09-30"
    assert ep.facts_latest_end({"facts": {}}) is None


# ---------- interest coverage recovery (only where D/E > 1.0, the override case) ----------
def _stock(symbol, de, icr=None):
    from types import SimpleNamespace
    return SimpleNamespace(symbol=symbol, eps=1.0, fcf_per_share=2.0, operating_margin=0.1,
                           quick_ratio=1.5, debt_to_equity=de, interest_coverage_ratio=icr,
                           revenue_per_share=10.0)


def test_icr_is_recovered_from_companyfacts_only_for_stocks_with_de_above_one(monkeypatch, requests_mock):
    monkeypatch.setattr(ep, "_today", lambda: date(2026, 11, 22), raising=False)
    monkeypatch.setattr(ep.time, "sleep", lambda s: None)
    facts = {"facts": {"us-gaap": {
        "NetIncomeLoss": {"units": {"USD": [_e("10-Q", "2026-01-01", "2026-09-30", 63)]}},
        "OperatingIncomeLoss": {"units": {"USD": [
            _e("10-Q", "2026-01-01", "2026-09-30", 80), _e("10-Q", "2025-01-01", "2025-09-30", 60),
            _e("10-K", "2025-01-01", "2025-12-31", 80)]}},
        "InterestExpense": {"units": {"USD": [
            _e("10-Q", "2026-01-01", "2026-09-30", 16), _e("10-Q", "2025-01-01", "2025-09-30", 12),
            _e("10-K", "2025-01-01", "2025-12-31", 16)]}},
        "CommonStockSharesOutstanding": {"units": {"shares": [{"end": "2026-09-30", "val": 100}]}}}}}
    prov = ep.EdgarProvider()
    prov._ticker_to_cik = {"LEV": 11, "LOW": 12}
    prov._latest_ends = {11: "2026-09-30", 12: "2026-09-30"}
    requests_mock.get(re.compile(r"https://data.sec.gov/api/xbrl/companyfacts/CIK\d+\.json"), json=facts)
    leveraged, low = _stock("LEV", 2.0), _stock("LOW", 0.5)
    prov._backfill_missing_from_companyfacts([leveraged, low])
    assert leveraged.interest_coverage_ratio == pytest.approx((80 + 80 - 60) / (16 + 16 - 12))   # 100 / 20
    assert low.interest_coverage_ratio is None                      # D/E <= 1: no override needed, no fetch
    assert requests_mock.call_count == 1


# ---------- balance sheet: same period as the TTM (newly found, same class) ----------
@pytest.mark.regression
def test_balance_sheet_is_never_filled_from_the_prior_quarter(provider, frames_db):
    instant = lambda cik, end, val: {"cik": cik, "end": end, "val": val}
    frames_db["StockholdersEquity"] = {
        "CY2026Q3I": [instant(1, "2026-09-30", 500)],
        "CY2026Q2I": [instant(1, "2026-06-30", 480), instant(2, "2026-06-30", 70)],   # company 2 has no Q3 balance sheet
    }
    frames = provider._fetch_all_frames()
    assert frames["stockholders_equity"] == {1: 500}   # base: {1: 500, 2: 70}, a quarter older than the TTM
