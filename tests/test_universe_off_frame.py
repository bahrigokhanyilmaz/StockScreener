"""
Round 5: Step 1 universe and companies that the latest-quarter frame does not hold.

Base logic (regression): the universe was "companies with a NetIncomeLoss row in the latest
calendar-quarter frame" (CY2026Q3 on 2026-12-01). Every company whose latest quarter was a fiscal
Q4 (filed in a 10-K: MU, QCOM, TEL, DLB), whose quarter SEC filed under an earlier calendar frame
(CNM, MDT, SHOE) or that tags quarterly net income differently (JLL) was left out; on 2026-11-30
none of them was in Step 1. The fallback for them was a monthly "foreign filer" file whose job had
timed out every month since September (file dated 2026-08-11).

Fixtures are trimmed real SEC companyfacts responses recorded on 2026-12-01
(tests/fixtures/contracts/edgar_companyfacts_<T>_trimmed.json). Time is frozen at 2026-12-01.
"""
import json
import os
import re
import sys
from datetime import date

import pytest

from conftest import LAMBDAS_DIR, REPO_ROOT, load_handler

sys.path.insert(0, os.path.join(LAMBDAS_DIR, "fundamentals-fetcher"))
from providers import edgar_provider as ep  # noqa: E402
from providers.base import ProviderError  # noqa: E402

enrichment = load_handler("enrichment")

TODAY = date(2026, 12, 1)
FIXTURES = os.path.join(REPO_ROOT, "tests", "fixtures", "contracts")


def facts(ticker):
    with open(os.path.join(FIXTURES, f"edgar_companyfacts_{ticker}_trimmed.json")) as fh:
        return json.load(fh)


@pytest.fixture(autouse=True)
def frozen(monkeypatch):
    monkeypatch.setattr(ep, "_today", lambda: TODAY)


# ---------- universe from SEC's filing index ----------

def idx_line(form, name, cik, filed):
    return f"{form:<12}{name:<62}{cik:<12}{filed}  edgar/data/{cik}/x.txt"


INDEX_HEADER = "Description: Master Index of EDGAR Dissemination Feed by Form Type\n" + "-" * 80 + "\n"


@pytest.mark.unit
def test_periodic_filings_after_the_cutoff_are_kept_and_others_are_not():
    text = INDEX_HEADER + "\n".join([
        idx_line("10-K", "MICRON TECHNOLOGY INC", 723125, "2026-10-09"),
        idx_line("10-Q/A", "AMENDED CO", 11, "2026-09-01"),
        idx_line("20-F", "FOREIGN CO", 12, "2026-07-01"),
        idx_line("8-K", "EVENT CO", 13, "2026-11-01"),          # not a periodic report
        idx_line("10-Q", "OLD FILER", 14, "2026-05-01"),        # before the cutoff
    ])
    cutoff = date(2026, 6, 4).toordinal()
    assert ep.ciks_with_periodic_filings(text, cutoff) == {723125, 11, 12}


def _universe_provider(requests_mock, quarters, exchange_rows, ticker_map):
    for (year, q), body in quarters.items():
        url = f"https://www.sec.gov/Archives/edgar/full-index/{year}/QTR{q}/form.idx"
        if body is None:
            requests_mock.get(url, status_code=404)
        else:
            requests_mock.get(url, text=body)
    requests_mock.get(ep.EdgarProvider.TICKERS_EXCHANGE_URL,
                      json={"fields": ["cik", "name", "ticker", "exchange"], "data": exchange_rows})
    prov = ep.EdgarProvider()
    prov._ticker_to_cik = {t: c for t, c in ticker_map.items()}
    prov._cik_to_ticker = {c: t for t, c in ticker_map.items()}
    prov._cik_to_company = {c: t for t, c in ticker_map.items()}
    return prov


@pytest.mark.regression
def test_universe_includes_a_company_whose_latest_report_is_a_10k(requests_mock):
    q4 = INDEX_HEADER + idx_line("10-K", "MICRON TECHNOLOGY INC", 723125, "2026-10-09")
    q3 = INDEX_HEADER + idx_line("10-Q", "CORE & MAIN", 1856525, "2026-09-09")
    prov = _universe_provider(requests_mock, {(2026, 4): q4, (2026, 3): q3, (2026, 2): INDEX_HEADER},
                              [[723125, "Micron", "MU", "Nasdaq"], [1856525, "Core & Main", "CNM", "NYSE"]],
                              {"MU": 723125, "CNM": 1856525})
    assert prov.get_stock_universe() == ["CNM", "MU"]     # base code: neither (no CY2026Q3 row)


@pytest.mark.unit
def test_universe_keeps_only_nyse_nasdaq_clean_tickers(requests_mock):
    q4 = INDEX_HEADER + "\n".join([idx_line("10-Q", "A", 1, "2026-11-01"), idx_line("10-Q", "B", 2, "2026-11-01"),
                                   idx_line("10-Q", "C", 3, "2026-11-01")])
    prov = _universe_provider(requests_mock, {(2026, 4): q4, (2026, 3): INDEX_HEADER, (2026, 2): INDEX_HEADER},
                              [[1, "A", "AAA", "NYSE"], [2, "B", "BBB", "OTC"], [3, "C", "CC-PA", "NYSE"]],
                              {"AAA": 1, "BBB": 2, "CC-PA": 3})
    assert prov.get_stock_universe() == ["AAA"]


@pytest.mark.unit
def test_a_missing_index_for_the_new_quarter_is_skipped_but_any_other_failure_raises(requests_mock):
    q3 = INDEX_HEADER + idx_line("10-Q", "A", 1, "2026-11-01")
    prov = _universe_provider(requests_mock, {(2026, 4): None, (2026, 3): q3, (2026, 2): INDEX_HEADER},
                              [[1, "A", "AAA", "NYSE"]], {"AAA": 1})
    assert prov.get_stock_universe() == ["AAA"]
    prov = _universe_provider(requests_mock, {(2026, 4): q3, (2026, 3): None, (2026, 2): INDEX_HEADER},
                              [[1, "A", "AAA", "NYSE"]], {"AAA": 1})
    with pytest.raises(ProviderError):
        prov.get_stock_universe()


# ---------- companies built from their own filings ----------

def _batch(monkeypatch, symbols, ticker_map, latest_ends, frames, facts_by_cik):
    prov = ep.EdgarProvider()
    prov._ticker_to_cik = dict(ticker_map)
    prov._cik_to_company = {c: t for t, c in ticker_map.items()}
    monkeypatch.setattr(prov, "_load_ticker_mapping", lambda: None)

    def fetch_all():
        prov._latest_ends = dict(latest_ends)
        return frames
    monkeypatch.setattr(prov, "_fetch_all_frames", fetch_all)
    monkeypatch.setattr(prov, "_fetch_companyfacts", lambda cik: facts_by_cik.get(cik, {}))
    return prov, {s.symbol: s for s in prov.get_fundamentals_batch(symbols)}


@pytest.mark.regression
def test_a_company_whose_latest_report_is_a_10k_is_built_from_that_10k(monkeypatch):
    prov, out = _batch(monkeypatch, ["MU"], {"MU": 723125}, {}, {}, {723125: facts("MU")})
    mu = out["MU"]
    assert mu.period_end == "2026-09-03"                                   # MU's FY2026 10-K
    assert mu.eps == pytest.approx(84_969_000_000 / 1_131_000_000)         # FY2026 net income / shares
    assert mu.fcf_per_share == pytest.approx((89_675_000_000 - 30_712_000_000) / 1_131_000_000)
    assert mu.revenue_growth_yoy == pytest.approx(133_188 / 37_378 - 1)
    assert prov.off_frame_stats["built"] == 1


@pytest.mark.regression
def test_a_quarter_sec_filed_under_an_earlier_frame_is_built_at_that_quarter(monkeypatch):
    _, out = _batch(monkeypatch, ["CNM"], {"CNM": 1856525}, {}, {}, {1856525: facts("CNM")})
    cnm = out["CNM"]
    assert cnm.period_end == "2026-08-02"                                  # CNM's latest 10-Q
    assert cnm.eps == pytest.approx(459_000_000 / 193_359_334)            # latest-quarter average (reported diluted TTM 2.43)
    assert cnm.debt_to_equity is not None and cnm.quick_ratio is not None  # balance sheet at 2026-08-02


@pytest.mark.regression
def test_quarterly_net_income_under_the_available_to_common_tag_is_used(monkeypatch):
    _, out = _batch(monkeypatch, ["JLL"], {"JLL": 1037976}, {}, {}, {1037976: facts("JLL")})
    assert out["JLL"].eps == pytest.approx(1_096_100_000 / 45_678_955)     # base code: None


@pytest.mark.regression
def test_capex_filed_under_different_tags_in_the_10k_and_10qs_is_combined_by_period():
    f = facts("CXT")
    # FY2025 10-K (PaymentsToAcquirePropertyPlantAndEquipment) 43.2M + 2026 nine months
    # (PaymentsForCapitalImprovements) 45.0M - 2025 nine months 33.4M
    assert ep.first_ttm(f, ep.CAPEX_TAGS, "2026-09-30") == pytest.approx(54_800_000)


@pytest.mark.unit
def test_one_tag_is_preferred_when_it_gives_a_ttm_on_its_own():
    f = facts("CXT")
    only_ppe = ep.ttm_from_companyfacts(f, "PaymentsToAcquirePropertyPlantAndEquipment", "USD", "2026-09-30")
    assert only_ppe is None                    # the 10-K tag alone has no 2026 year-to-date
    ocf = ep.first_ttm(f, ep.OPERATING_CF_TAGS, "2026-09-30")
    assert ocf == ep.ttm_from_companyfacts(f, ep.OPERATING_CF_TAGS[0], "USD", "2026-09-30")


@pytest.mark.unit
def test_balance_sheet_comes_from_the_latest_period_end_only():
    f = facts("CNM")
    assert ep.instant_at(f, "StockholdersEquity", "2026-08-02") is not None
    assert ep.instant_at(f, "StockholdersEquity", "2026-12-01") is None    # no balance sheet dated then


@pytest.mark.unit
def test_a_company_in_the_latest_frame_is_still_built_from_the_frames(monkeypatch):
    frames = {"net_income": {1: 50}, "stockholders_equity": {1: 500}, "shares_outstanding": {1: 100}}
    prov, out = _batch(monkeypatch, ["AAA"], {"AAA": 1}, {1: "2026-09-30"}, frames, {})
    assert out["AAA"].eps == pytest.approx(0.5) and out["AAA"].period_end == "2026-09-30"
    assert prov.off_frame_stats["needed"] == 0


@pytest.mark.regression
def test_zero_net_income_is_a_value_not_a_gap(monkeypatch):
    frames = {"net_income": {1: 0}, "stockholders_equity": {1: 500}, "shares_outstanding": {1: 100},
              "operating_income": {1: 0}, "revenue": {1: 1000}}
    _, out = _batch(monkeypatch, ["AAA"], {"AAA": 1}, {1: "2026-09-30"}, frames, {})
    assert out["AAA"].eps == 0.0 and out["AAA"].operating_margin == 0.0   # base code: None, None


@pytest.mark.unit
def test_an_off_frame_company_whose_latest_report_is_too_old_is_dropped(monkeypatch):
    old = {"facts": {"us-gaap": {"NetIncomeLoss": {"units": {"USD": [
        {"start": "2025-01-01", "end": "2025-12-31", "val": 10, "form": "10-K", "filed": "2026-02-20"}]}},
        "StockholdersEquity": {"units": {"USD": [
            {"end": "2025-12-31", "val": 100, "form": "10-K", "filed": "2026-02-20"}]}}}}}
    prov, out = _batch(monkeypatch, ["OLD"], {"OLD": 5}, {}, {}, {5: old})
    assert out == {} and prov.stale_excluded["too_old"] == 1              # 2025-12-31 is 335 days old


@pytest.mark.unit
def test_single_stock_lookup_uses_the_same_build_as_the_batch(monkeypatch):
    prov = ep.EdgarProvider()
    prov._ticker_to_cik = {"MU": 723125}
    prov._cik_to_company = {723125: "Micron"}
    monkeypatch.setattr(prov, "_load_ticker_mapping", lambda: None)
    monkeypatch.setattr(prov, "_fetch_companyfacts", lambda cik: facts("MU"))
    mu = prov.get_fundamentals("MU")
    assert mu.period_end == "2026-09-03" and mu.eps == pytest.approx(84_969_000_000 / 1_131_000_000)


# ---------- Step 3 pre-filter ----------

@pytest.fixture
def prefilter(aws_env, monkeypatch):
    monkeypatch.delenv("RAW_DATA_BUCKET", raising=False)
    return lambda stocks, prices: enrichment.local_prefilter(stocks, prices)


@pytest.mark.regression
def test_a_company_without_an_edgar_fcf_reaches_fmp_which_decides(prefilter):
    s = {"symbol": "APP", "eps": 5.0, "eps_growth_yoy": 0.5, "fcf_per_share": None}
    candidates, *_ = prefilter([s], {"APP": 40.0})                        # P/E 8
    assert [c["symbol"] for c in candidates] == ["APP"]                   # base code: not a candidate


@pytest.mark.unit
@pytest.mark.parametrize("fcf,price", [(-1.0, 40.0), (1.0, 40.0)])     # negative FCF; P/FCF 40
def test_a_negative_edgar_fcf_or_a_high_p_fcf_still_stops_the_stock(prefilter, fcf, price):
    s = {"symbol": "X", "eps": 5.0, "eps_growth_yoy": 0.5, "fcf_per_share": fcf}
    assert prefilter([s], {"X": price})[0] == []


# ---------- the monthly file is gone ----------

@pytest.mark.unit
def test_no_foreign_filer_reference_file_is_read_or_generated():
    assert not hasattr(enrichment, "load_foreign_filers")
    assert not os.path.exists(os.path.join(LAMBDAS_DIR, "tag-discovery", "generate_foreign_filers.py"))
    src = open(os.path.join(LAMBDAS_DIR, "enrichment", "handler.py")).read()
    assert "foreign_filer_fundamentals.json" not in src


@pytest.mark.regression
def test_tag_discovery_failure_is_a_lambda_error_not_a_returned_success(monkeypatch):
    sys.path.insert(0, os.path.join(LAMBDAS_DIR, "tag-discovery"))
    import importlib.util
    spec = importlib.util.spec_from_file_location("tag_discovery_handler",
                                                  os.path.join(LAMBDAS_DIR, "tag-discovery", "handler.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def boom(event, context):
        raise RuntimeError("SEC down")
    monkeypatch.setattr(mod, "discovery_handler", boom)
    with pytest.raises(RuntimeError):                                     # base code: returned {"error": ...}
        mod.handler({}, None)


# ---------- one ticker per company: its main common stock ----------

# Shape and order of SEC's company_tickers.json as recorded on 2026-12-01 (AMG and Alphabet rows).
COMPANY_TICKERS = {
    "0": {"cik_str": 1652044, "ticker": "GOOGL", "title": "Alphabet Inc."},
    "1": {"cik_str": 1652044, "ticker": "GOOG", "title": "Alphabet Inc."},
    "999": {"cik_str": 1004434, "ticker": "AMG", "title": "AFFILIATED MANAGERS GROUP, INC."},
    "9760": {"cik_str": 1004434, "ticker": "MGRE", "title": "AFFILIATED MANAGERS GROUP, INC."},
    "9763": {"cik_str": 1004434, "ticker": "MGRB", "title": "AFFILIATED MANAGERS GROUP, INC."},
    "9900": {"cik_str": 1652044, "ticker": "GOOGM", "title": "Alphabet Inc."},
}


@pytest.mark.regression
def test_each_company_maps_to_its_first_listed_ticker(requests_mock):
    requests_mock.get(ep.EdgarProvider.TICKERS_URL, json=COMPANY_TICKERS)
    prov = ep.EdgarProvider()
    prov._load_ticker_mapping()
    assert prov._cik_to_ticker[1004434] == "AMG"          # base code: MGRB (last wins)
    assert prov._cik_to_ticker[1652044] == "GOOGL"        # base code: GOOGM
    assert prov._ticker_to_cik["MGRB"] == 1004434         # every ticker still resolves to its company


@pytest.mark.regression
def test_universe_names_the_company_by_its_common_stock(requests_mock):
    requests_mock.get(ep.EdgarProvider.TICKERS_URL, json=COMPANY_TICKERS)
    q4 = INDEX_HEADER + idx_line("10-Q", "AFFILIATED MANAGERS GROUP", 1004434, "2026-11-09")
    for year, q in ((2026, 4), (2026, 3), (2026, 2)):
        requests_mock.get(f"https://www.sec.gov/Archives/edgar/full-index/{year}/QTR{q}/form.idx",
                          text=q4 if q == 4 else INDEX_HEADER)
    requests_mock.get(ep.EdgarProvider.TICKERS_EXCHANGE_URL, json={
        "fields": ["cik", "name", "ticker", "exchange"],
        "data": [[1004434, "AMG", "AMG", "NYSE"], [1004434, "AMG", "MGR", "NYSE"], [1004434, "AMG", "MGRB", "NYSE"]]})
    prov = ep.EdgarProvider()
    assert prov.get_stock_universe() == ["AMG"]


# ---------- review findings (round 5) ----------

def _e(form, start, end, val):
    return {"form": form, "start": start, "end": end, "val": val, "filed": "2026-11-01"}


@pytest.mark.regression
def test_operating_income_and_pretax_income_are_never_combined():
    """Reviewer's case: 10-K tags OperatingIncomeLoss, the 10-Qs only pretax income. Combining gave
    100 + 40 - 70 = 70, a blend of two concepts; it must be None (Missing Data = FAIL)."""
    pretax = ep.OPERATING_INCOME_TAGS[1]
    f = {"facts": {"us-gaap": {
        "OperatingIncomeLoss": {"units": {"USD": [_e("10-K", "2025-01-01", "2025-12-31", 100)]}},
        pretax: {"units": {"USD": [_e("10-Q", "2026-01-01", "2026-09-30", 40),
                                   _e("10-Q", "2025-01-01", "2025-09-30", 70)]}}}}}
    assert ep.first_ttm(f, ep.OPERATING_INCOME_TAGS, "2026-09-30") is None


@pytest.mark.regression
def test_prior_year_ttm_comes_from_the_same_tag_as_the_current_one():
    """Current revenue only under tag 2; tag 1 has a prior-year TTM. Growth must not compare tag 2 now
    with tag 1 a year ago."""
    t1, t2 = ep.REVENUE_SOURCES[0][0], ep.REVENUE_SOURCES[3][0]     # Revenues; contract revenue
    f = {"facts": {"us-gaap": {
        t1: {"units": {"USD": [_e("10-K", "2024-01-01", "2024-12-31", 500), _e("10-Q", "2025-01-01", "2025-09-30", 400),
                               _e("10-Q", "2024-01-01", "2024-09-30", 380)]}},
        t2: {"units": {"USD": [_e("10-K", "2025-01-01", "2025-12-31", 1000), _e("10-Q", "2026-01-01", "2026-09-30", 900),
                               _e("10-Q", "2025-01-01", "2025-09-30", 800)]}},
        "NetIncomeLoss": {"units": {"USD": [_e("10-Q", "2026-01-01", "2026-09-30", 1)]}}}}}
    v = ep.values_from_companyfacts(f, "2026-09-30")
    assert v["revenue"] == 1100                       # contract revenue: 1000 + 900 - 800
    assert v["prev_revenue"] is None                  # never Revenues a year ago (520)


@pytest.mark.regression
def test_companyfacts_is_retried_after_a_429_and_failures_are_counted(monkeypatch, requests_mock):
    monkeypatch.setattr(ep.time, "sleep", lambda s: None)
    url = ep.EdgarProvider.COMPANYFACTS_URL.format(cik=7)
    requests_mock.get(url, [{"status_code": 429}, {"json": {"facts": {}}, "status_code": 200}])
    prov = ep.EdgarProvider()
    assert prov._fetch_companyfacts(7) == {"facts": {}} and prov.companyfacts_failures == 0
    requests_mock.get(url, status_code=503)
    assert prov._fetch_companyfacts(7) == {} and prov.companyfacts_failures == 1
    requests_mock.get(url, status_code=404)
    assert prov._fetch_companyfacts(7) == {} and prov.companyfacts_failures == 1   # no data is not a failure


@pytest.mark.regression
def test_a_frames_company_without_net_income_or_equity_is_built_from_its_filings(monkeypatch):
    frames = {"interest_expense": {723125: 5}}                  # in the latest frame for interest only
    _, out = _batch(monkeypatch, ["MU"], {"MU": 723125}, {723125: "2026-09-03"}, frames, {723125: facts("MU")})
    assert out["MU"].eps == pytest.approx(84_969_000_000 / 1_131_000_000)   # base code: dropped


@pytest.mark.unit
def test_a_run_that_builds_too_few_companies_raises(monkeypatch):
    pairs = {f"T{i}": i for i in range(1, 11)}
    with pytest.raises(ProviderError):
        _batch(monkeypatch, list(pairs), pairs, {}, {}, {})     # all companyfacts empty: 0 of 10 built


@pytest.mark.regression
def test_one_malformed_filing_is_counted_not_fatal(monkeypatch):
    pairs = {f"T{i}": i for i in range(1, 11)}
    good = facts("MU")
    def fetch(cik):
        return {"facts": None} if cik == 3 else good           # CIK 3: malformed JSON shape
    prov = ep.EdgarProvider()
    prov._ticker_to_cik = dict(pairs)
    prov._cik_to_company = {c: t for t, c in pairs.items()}
    monkeypatch.setattr(prov, "_load_ticker_mapping", lambda: None)
    monkeypatch.setattr(prov, "_fetch_all_frames", lambda: {})
    monkeypatch.setattr(prov, "_fetch_companyfacts", fetch)
    built = prov.get_fundamentals_batch(list(pairs))
    assert len(built) == 9 and prov.off_frame_stats["error"] == 1


@pytest.mark.regression
def test_an_sec_outage_stops_the_run_early(monkeypatch, requests_mock):
    monkeypatch.setattr(ep.time, "sleep", lambda s: None)
    requests_mock.get(re.compile(r"https://data.sec.gov/api/xbrl/companyfacts/.*"), status_code=503)
    prov = ep.EdgarProvider()
    with pytest.raises(ProviderError):
        for cik in range(ep.EdgarProvider.BREAKER_MIN_ATTEMPTS):
            prov._fetch_companyfacts(cik)
    assert prov.companyfacts_attempts == ep.EdgarProvider.BREAKER_MIN_ATTEMPTS
    assert prov.companyfacts_failure_reasons == {"HTTP 503": ep.EdgarProvider.BREAKER_MIN_ATTEMPTS}


@pytest.mark.regression
def test_a_one_percent_failure_rate_does_not_stop_the_run(monkeypatch, requests_mock):
    """2026-12-01: 51 of ~5,100 requests (1%) failed after retries; the old fixed limit of 50 stopped the run."""
    monkeypatch.setattr(ep.time, "sleep", lambda s: None)
    # requests_mock tries the most recently registered matcher first
    requests_mock.get(re.compile(r"https://data.sec.gov/api/xbrl/companyfacts/.*"), json={"facts": {}})
    requests_mock.get(re.compile(r"https://data.sec.gov/api/xbrl/companyfacts/CIK0*\d*[1-9]00\.json"), status_code=503)
    prov = ep.EdgarProvider()
    for cik in range(1, 6001):
        prov._fetch_companyfacts(cik)
    assert prov.companyfacts_failures == 54 and prov.companyfacts_attempts == 6000


# ---------- frames path: prior-year TTM uses the same tag ----------

QE = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}
QS = {1: "01-01", 2: "04-01", 3: "07-01", 4: "10-01"}


def _q(cik, y, q, val):
    return {"cik": cik, "start": f"{y}-{QS[q]}", "end": f"{y}-{QE[q]}", "val": val}


@pytest.mark.regression
def test_frames_prior_year_revenue_uses_the_tag_of_the_current_revenue(monkeypatch, requests_mock):
    """CIK 1: current revenue only under tag 2 (4 quarters to 2026Q3); prior year only under tag 1.
    Growth must not compare tag 2 now with tag 1 a year ago: prev_revenue is None."""
    t1, t2 = ep.REVENUE_SOURCES[0][0], ep.REVENUE_SOURCES[3][0]
    db = {t2: {"CY2025Q4": [_q(1, 2025, 4, 10)], "CY2026Q1": [_q(1, 2026, 1, 11)],
               "CY2026Q2": [_q(1, 2026, 2, 12)], "CY2026Q3": [_q(1, 2026, 3, 13)]},
          t1: {"CY2024Q4": [_q(1, 2024, 4, 5)], "CY2025Q1": [_q(1, 2025, 1, 5)],
               "CY2025Q2": [_q(1, 2025, 2, 5)], "CY2025Q3": [_q(1, 2025, 3, 5)]}}
    base = "https://data.sec.gov/api/xbrl/frames/us-gaap"

    def respond(request, context):
        m = re.match(rf"{base}/(\w+)/USD/(CY\w+)\.json", request.url)
        rows = db.get(m.group(1), {}).get(m.group(2)) if m else None
        if rows is None:
            context.status_code = 404
            return {}
        return {"data": rows}
    requests_mock.get(re.compile(rf"{base}/.*"), json=respond)
    prov = ep.EdgarProvider()
    prov._latest_quarter, prov._lq_year, prov._lq_q = "CY2026Q3", 2026, 3
    prov._latest_ends, prov._ttm_tag, prov.ttm_stats = {1: "2026-09-30"}, {}, {}
    current = prov._build_source_ttm("revenue", ep.REVENUE_SOURCES)
    prior = prov._build_source_ttm("prev_revenue", ep.REVENUE_SOURCES, shift_years=1, same_source_as="revenue")
    assert current == {1: 46} and prov._ttm_tag["revenue"][1] == 3
    assert prior == {}                                         # never Revenues a year ago (20)


# ---------- Up-C share count (FLOC, 2026-12-01) ----------

@pytest.mark.regression
def test_up_c_eps_divides_parent_net_income_by_public_shares(monkeypatch):
    """FLOC: net income to the public company TTM $57.3M; basic (Class A) shares 44.4M; diluted 91.4M
    includes the insiders' units as if converted. Google Finance: EPS $1.32, 44.99M shares; FMP $1.29.
    Base code used diluted shares: $0.63."""
    f = facts("FLOC")
    v = ep.values_from_companyfacts(f, "2026-09-30")
    assert v["shares_outstanding"] == 44_363_299                       # latest-quarter basic average
    _, out = _batch(monkeypatch, ["FLOC"], {"FLOC": 2035149}, {}, {}, {2035149: f})
    assert out["FLOC"].eps == pytest.approx(1.29, abs=0.01)            # base code: 0.63


@pytest.mark.regression
def test_frames_share_fallback_order_and_scaling_errors(monkeypatch, requests_mock):
    """Order: balance sheet, cover page (dei), basic, diluted; a count under 1M is a filing scaling
    error and is never used (NPK tags basic weighted shares in thousands: 7,168; cover page 7,138,094)."""
    monkeypatch.setattr(ep.time, "sleep", lambda s: None)
    us = "https://data.sec.gov/api/xbrl/frames/us-gaap"
    rows = {
        "WeightedAverageNumberOfSharesOutstandingBasic": [
            {"cik": 9, "val": 44_000_000, "end": "2026-09-30"},       # Up-C: public shares
            {"cik": 7, "val": 7_168, "end": "2026-10-04"},             # NPK: in thousands
            {"cik": 6, "val": 30_000_000, "end": "2026-09-30"}],
        "WeightedAverageNumberOfDilutedSharesOutstanding": [
            {"cik": 9, "val": 91_000_000, "end": "2026-09-30"},       # Up-C: incl. insiders' units
            {"cik": 8, "val": 50_000_000, "end": "2026-09-30"}]}
    cover = [{"cik": 7, "val": 7_138_094, "end": "2026-11-13"}, {"cik": 6, "val": 31_000_000, "end": "2026-11-01"}]

    def respond(request, context):
        m = re.match(rf"{us}/(\w+)/\w+/(CY\w+)\.json", request.url)
        tag, frame = m.group(1), m.group(2)
        if frame == "CY2026Q3" and tag in rows:
            return {"data": rows[tag]}
        if tag == "NetIncomeLoss" and frame == "CY2026Q3":
            return {"data": [{"cik": c, "val": 1, "end": "2026-09-30"} for c in range(4000)]}
        context.status_code = 404
        return {}
    requests_mock.get(re.compile(rf"{us}/.*"), json=respond)
    requests_mock.get("https://data.sec.gov/api/xbrl/frames/dei/EntityCommonStockSharesOutstanding/shares/CY2026Q3I.json",
                      json={"data": cover})
    shares = ep.EdgarProvider()._fetch_all_frames()["shares_outstanding"]
    assert shares[9] == 44_000_000          # basic before diluted (base code: 91M)
    assert shares[8] == 50_000_000          # diluted only when nothing else
    assert shares[7] == 7_138_094           # cover page; the 7,168 is never used (round-5 first cut: 7,168)
    assert shares[6] == 31_000_000          # cover page before the weighted averages


@pytest.mark.unit
def test_a_share_count_under_one_million_is_treated_as_missing():
    f = {"facts": {"us-gaap": {"WeightedAverageNumberOfSharesOutstandingBasic": {"units": {"shares": [
        {"form": "10-Q", "start": "2026-07-06", "end": "2026-10-04", "val": 7_168, "filed": "2026-11-13"}]}}}}}
    assert ep.shares_at(f, "2026-10-04") is None



# ---------- revenue sources and EPS basis (2026-12-01) ----------

def _rev(tag, now, prior_ytd, annual):
    return {tag: {"units": {"USD": [_e("10-Q", "2026-01-01", "2026-09-30", now), _e("10-Q", "2025-01-01", "2025-09-30", prior_ytd),
                                    _e("10-K", "2025-01-01", "2025-12-31", annual)]}}}


@pytest.mark.regression
def test_total_revenues_outrank_contract_revenue():
    """AMT (2026-09-30): Revenues $11,010M vs contract revenue $850M; base code used the $850M."""
    f = {"facts": {"us-gaap": {**_rev("Revenues", 8000, 7500, 10510),
                               **_rev("RevenueFromContractWithCustomerExcludingAssessedTax", 600, 550, 800)}}}
    assert ep.source_ttm(f, ep.REVENUE_SOURCES, "2026-09-30")[0] == 11010


@pytest.mark.regression
def test_bank_revenue_is_net_interest_income_plus_noninterest_income():
    """BKU: net interest income $1,023M + noninterest income $104M; base code used a $25M fee tag."""
    f = {"facts": {"us-gaap": {**_rev("InterestIncomeExpenseNet", 770, 750, 1003),
                               **_rev("NoninterestIncome", 80, 76, 100),
                               **_rev("RevenueFromContractWithCustomerIncludingAssessedTax", 19, 18, 24)}}}
    value, source = ep.source_ttm(f, ep.REVENUE_SOURCES, "2026-09-30")
    assert value == 1023 + 104 and ep.REVENUE_SOURCES[source] == ("InterestIncomeExpenseNet", "NoninterestIncome")


@pytest.mark.unit
@pytest.mark.parametrize("reported,computed,ni,rps,expected", [
    (2.35, 1.00, 98.0, 57.1, (2.35, "reported")),     # WAT: share count changed after a merger
    (1.36, 0.63, 57.3, 20.0, (1.36, "reported")),     # FLOC
    (-284.98, -0.49, -10.0, 0.5, (-0.49, "computed_split")),  # 580x apart: per-share figures span a split
    (168.16, 9.65, 3000.0, 80.0, (9.65, "computed_split")),     # BKNG 2026: split mid-year
    (-3.0, -2.5, -10.0, 0.5, (-3.0, "reported")),      # a loss larger than revenue is normal (biotech)
    (40.0, 30.0, 50.0, 30.0, (30.0, "computed")),      # a profit larger than revenue per share
    (-1.0, 2.0, 50.0, 30.0, (2.0, "computed")),       # wrong sign vs net income
    (None, 3.0, 30.0, 40.0, (3.0, "computed")),
    (None, None, None, None, (None, None)),
])
def test_reported_eps_is_used_when_plausible(reported, computed, ni, rps, expected):
    assert ep.pick_eps(reported, computed, ni, rps) == expected


# ---------- restatements (APTV 2026 spin-off, real values recorded 2026-12-01) ----------

def _aptv_revenue():
    """APTV Revenues entries as SEC returns them: 2025 quarters restated in 2026 10-Qs after a spin-off;
    the FY2025 10-K (filed 2026-02-06) is on the old basis."""
    rows = [("2025-01-01", "2025-09-30", "2025-10-30", "10-Q", 15245), ("2025-01-01", "2025-09-30", "2026-11-03", "10-Q", 9313),
            ("2025-01-01", "2025-12-31", "2026-02-06", "10-K", 20398),
            ("2026-01-01", "2026-09-30", "2026-11-03", "10-Q", 9505)]
    return {"facts": {"us-gaap": {"Revenues": {"units": {"USD": [
        {"start": a, "end": b, "filed": c, "form": d, "val": v * 1_000_000} for a, b, c, d, v in rows]}}}}}


@pytest.mark.regression
def test_a_ttm_that_mixes_a_restated_year_with_an_older_annual_is_none():
    # base code: 20,398 + 9,505 - 9,313 = 20,590M (the old annual added to restated quarters)
    assert ep.ttm_from_companyfacts(_aptv_revenue(), "Revenues", "USD", "2026-09-30") is None
    assert ep.restated_since_annual(_aptv_revenue(), "2026-09-30") is True


@pytest.mark.unit
def test_an_unrestated_history_is_unaffected():
    f = _aptv_revenue()
    f["facts"]["us-gaap"]["Revenues"]["units"]["USD"] = [u for u in f["facts"]["us-gaap"]["Revenues"]["units"]["USD"]
                                                          if u["filed"] != "2026-11-03" or u["start"] == "2026-01-01"]
    assert ep.ttm_from_companyfacts(f, "Revenues", "USD", "2026-09-30") == (20398 + 9505 - 15245) * 1_000_000
    assert ep.restated_since_annual(f, "2026-09-30") is False


@pytest.mark.regression
def test_a_frames_built_company_with_a_restatement_is_rebuilt_from_its_filings(monkeypatch, requests_mock):
    monkeypatch.setattr(ep.time, "sleep", lambda s: None)
    f = _aptv_revenue()
    f["facts"]["us-gaap"]["CommonStockSharesOutstanding"] = {"units": {"shares": [
        {"end": "2026-09-30", "val": 203_657_038, "form": "10-Q", "filed": "2026-11-03"}]}}
    requests_mock.get(re.compile(r"https://data.sec.gov/api/xbrl/companyfacts/.*"), json=f)
    prov = ep.EdgarProvider()
    prov._ticker_to_cik = {"APTV": 1521332}
    prov._latest_ends = {1521332: "2026-09-30"}
    from providers.base import StockFundamentals
    stock = StockFundamentals(symbol="APTV", revenue_per_share=101.1, eps=5.0, period_end="2026-09-30")
    prov._backfill_missing_from_companyfacts([stock])
    assert stock.revenue_per_share is None                 # base code: kept the mixed frame value
    assert prov.backfill_stats["restated_rebuilt"] == 1 and stock.period_end == "2026-09-30"


@pytest.mark.unit
def test_a_small_reclassification_keeps_the_ttm():
    """BMRC-like: prior-year nine months restated by $1M on a $110M year: under 2% of the annual."""
    rows = [("2025-01-01", "2025-09-30", "2025-10-30", "10-Q", 82), ("2025-01-01", "2025-09-30", "2026-11-05", "10-Q", 81),
            ("2025-01-01", "2025-12-31", "2026-02-20", "10-K", 110), ("2026-01-01", "2026-09-30", "2026-11-05", "10-Q", 85)]
    f = {"facts": {"us-gaap": {"Revenues": {"units": {"USD": [
        {"start": a, "end": b, "filed": c, "form": d, "val": v * 1_000_000} for a, b, c, d, v in rows]}}}}}
    assert ep.ttm_from_companyfacts(f, "Revenues", "USD", "2026-09-30") == (110 + 85 - 81) * 1_000_000
