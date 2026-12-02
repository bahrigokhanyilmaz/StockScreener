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

def _batch(monkeypatch, symbols, ticker_map, facts_by_cik):
    prov = ep.EdgarProvider()
    prov._ticker_to_cik = dict(ticker_map)
    prov._cik_to_company = {c: t for t, c in ticker_map.items()}
    monkeypatch.setattr(prov, "_load_ticker_mapping", lambda: None)
    monkeypatch.setattr(prov, "_fetch_companyfacts", lambda cik: facts_by_cik.get(cik, {}))
    return prov, {s.symbol: s for s in prov.get_fundamentals_batch(symbols)}


@pytest.mark.regression
def test_a_company_whose_latest_report_is_a_10k_is_built_from_that_10k(monkeypatch):
    prov, out = _batch(monkeypatch, ["MU"], {"MU": 723125}, {723125: facts("MU")})
    mu = out["MU"]
    assert mu.period_end == "2026-09-03"                                   # MU's FY2026 10-K
    assert mu.eps == pytest.approx(84_969_000_000 / 1_131_000_000)         # FY2026 net income / shares
    assert mu.fcf_per_share == pytest.approx((89_675_000_000 - 30_712_000_000) / 1_143_000_000)   # diluted shares
    assert mu.revenue_growth_yoy == pytest.approx(133_188 / 37_378 - 1)
    assert prov.build_stats["built"] == 1


@pytest.mark.regression
def test_a_quarter_sec_filed_under_an_earlier_frame_is_built_at_that_quarter(monkeypatch):
    _, out = _batch(monkeypatch, ["CNM"], {"CNM": 1856525}, {1856525: facts("CNM")})
    cnm = out["CNM"]
    assert cnm.period_end == "2026-08-02"                                  # CNM's latest 10-Q
    assert cnm.eps == pytest.approx(459_000_000 / 193_359_334)            # latest-quarter average (reported diluted TTM 2.43)
    assert cnm.debt_to_equity is not None and cnm.quick_ratio is not None  # balance sheet at 2026-08-02


@pytest.mark.regression
def test_quarterly_net_income_under_the_available_to_common_tag_is_used(monkeypatch):
    _, out = _batch(monkeypatch, ["JLL"], {"JLL": 1037976}, {1037976: facts("JLL")})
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
def test_every_company_is_read_once_from_its_own_filings(monkeypatch):
    calls = []
    prov = ep.EdgarProvider()
    prov._ticker_to_cik = {"MU": 723125, "CNM": 1856525}
    monkeypatch.setattr(prov, "_load_ticker_mapping", lambda: None)
    monkeypatch.setattr(prov, "_fetch_companyfacts", lambda cik: calls.append(cik) or facts(
        {723125: "MU", 1856525: "CNM"}[cik]))
    built = prov.get_fundamentals_batch(["MU", "CNM", "MU"])
    assert sorted(calls) == [723125, 1856525] and [s.symbol for s in built] == ["CNM", "MU"]
    assert prov.build_stats["needed"] == 2 and prov.build_stats["built"] == 2


@pytest.mark.regression
def test_zero_net_income_is_a_value_not_a_gap(monkeypatch):
    monkeypatch.setattr(ep, "MIN_SHARES", 1)
    stock = ep.EdgarProvider()._assemble("AAA", 1, {"net_income": 0, "stockholders_equity": 500,
                                                    "shares_outstanding": 100, "operating_income": 0, "revenue": 1000})
    assert stock.eps == 0.0 and stock.operating_margin == 0.0   # base code: None, None


@pytest.mark.unit
def test_an_off_frame_company_whose_latest_report_is_too_old_is_dropped(monkeypatch):
    old = {"facts": {"us-gaap": {"NetIncomeLoss": {"units": {"USD": [
        {"start": "2025-01-01", "end": "2025-12-31", "val": 10, "form": "10-K", "filed": "2026-02-20"}]}},
        "StockholdersEquity": {"units": {"USD": [
            {"end": "2025-12-31", "val": 100, "form": "10-K", "filed": "2026-02-20"}]}}}}}
    prov, out = _batch(monkeypatch, ["OLD"], {"OLD": 5}, {5: old})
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
    t1, t2 = ep.REVENUE_SOURCES[0][0], "RevenueFromContractWithCustomerExcludingAssessedTax"     # Revenues; contract revenue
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


@pytest.mark.unit
def test_a_run_that_builds_too_few_companies_raises(monkeypatch):
    pairs = {f"T{i}": i for i in range(1, 11)}
    with pytest.raises(ProviderError):
        _batch(monkeypatch, list(pairs), pairs, {})     # all companyfacts empty: 0 of 10 built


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
    monkeypatch.setattr(prov, "_fetch_companyfacts", fetch)
    built = prov.get_fundamentals_batch(list(pairs))
    assert len(built) == 9 and prov.build_stats["error"] == 1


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


# ---------- Up-C share count (FLOC, 2026-12-01) ----------

@pytest.mark.regression
def test_up_c_eps_divides_parent_net_income_by_public_shares(monkeypatch):
    """FLOC: net income to the public company TTM $57.3M; basic (Class A) shares 44.4M; diluted 91.4M
    includes the insiders' units as if converted. Google Finance: EPS $1.32, 44.99M shares; FMP $1.29.
    Base code used diluted shares: $0.63."""
    f = facts("FLOC")
    v = ep.values_from_companyfacts(f, "2026-09-30")
    assert v["shares_outstanding"] == 44_363_299                       # latest-quarter basic average
    _, out = _batch(monkeypatch, ["FLOC"], {"FLOC": 2035149}, {2035149: f})
    assert out["FLOC"].eps == pytest.approx(1.29, abs=0.01)            # base code: 0.63


@pytest.mark.regression
def test_share_fallback_order_and_scaling_errors():
    """Order: balance sheet, cover page (dei), basic, diluted; a count under 1M is a filing scaling
    error and is never used (NPK tags basic weighted shares in thousands: 7,168; cover page 7,138,094)."""
    def company(basic=None, diluted=None, cover=None, balance=None):
        g, dei = {}, {}
        if basic:
            g["WeightedAverageNumberOfSharesOutstandingBasic"] = {"units": {"shares": [_e("10-Q", "2026-07-01", "2026-09-30", basic)]}}
        if diluted:
            g["WeightedAverageNumberOfDilutedSharesOutstanding"] = {"units": {"shares": [_e("10-Q", "2026-07-01", "2026-09-30", diluted)]}}
        if balance:
            g["CommonStockSharesOutstanding"] = {"units": {"shares": [{"end": "2026-09-30", "val": balance, "form": "10-Q", "filed": "2026-11-01"}]}}
        if cover:
            dei["EntityCommonStockSharesOutstanding"] = {"units": {"shares": [{"end": "2026-11-01", "val": cover, "form": "10-Q", "filed": "2026-11-05"}]}}
        return {"facts": {"us-gaap": g, "dei": dei}}
    assert ep.shares_at(company(basic=44_000_000, diluted=91_000_000), "2026-09-30") == 44_000_000   # Up-C (base: 91M)
    assert ep.shares_at(company(diluted=50_000_000), "2026-09-30") == 50_000_000      # diluted only when nothing else
    assert ep.shares_at(company(basic=7_168, cover=7_138_094), "2026-09-30") == 7_138_094   # NPK: never the 7,168
    assert ep.shares_at(company(basic=30_000_000, cover=31_000_000), "2026-09-30") == 31_000_000   # cover before averages
    assert ep.shares_at(company(balance=32_000_000, cover=31_000_000), "2026-09-30") == 32_000_000   # balance sheet first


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
@pytest.mark.unit
def test_an_unrestated_history_is_unaffected():
    f = _aptv_revenue()
    f["facts"]["us-gaap"]["Revenues"]["units"]["USD"] = [u for u in f["facts"]["us-gaap"]["Revenues"]["units"]["USD"]
                                                          if u["filed"] != "2026-11-03" or u["start"] == "2026-01-01"]
    assert ep.ttm_from_companyfacts(f, "Revenues", "USD", "2026-09-30") == (20398 + 9505 - 15245) * 1_000_000
@pytest.mark.regression
def test_a_company_with_a_restatement_gets_no_mixed_revenue(monkeypatch):
    f = _aptv_revenue()
    f["facts"]["us-gaap"]["StockholdersEquity"] = {"units": {"USD": [
        {"end": "2026-09-30", "val": 10_000_000_000, "form": "10-Q", "filed": "2026-11-03"}]}}
    f["facts"]["us-gaap"]["CommonStockSharesOutstanding"] = {"units": {"shares": [
        {"end": "2026-09-30", "val": 203_657_038, "form": "10-Q", "filed": "2026-11-03"}]}}
    _, out = _batch(monkeypatch, ["APTV"], {"APTV": 1521332}, {1521332: f})
    assert out["APTV"].revenue_per_share is None             # base code: 20,590M / shares (mixed bases)
    assert out["APTV"].period_end == "2026-09-30"


@pytest.mark.unit
def test_a_small_reclassification_keeps_the_ttm():
    """BMRC-like: prior-year nine months restated by $1M on a $110M year: under 2% of the annual."""
    rows = [("2025-01-01", "2025-09-30", "2025-10-30", "10-Q", 82), ("2025-01-01", "2025-09-30", "2026-11-05", "10-Q", 81),
            ("2025-01-01", "2025-12-31", "2026-02-20", "10-K", 110), ("2026-01-01", "2026-09-30", "2026-11-05", "10-Q", 85)]
    f = {"facts": {"us-gaap": {"Revenues": {"units": {"USD": [
        {"start": a, "end": b, "filed": c, "form": d, "val": v * 1_000_000} for a, b, c, d, v in rows]}}}}}
    # the prior nine months as known when the annual was filed (82), so Q4 2025 = 110 - 82 on one basis
    assert ep.ttm_from_companyfacts(f, "Revenues", "USD", "2026-09-30") == (110 + 85 - 82) * 1_000_000



# ---------- whole-company per-share figures on all shares (FLOC, 2026-12-01) ----------

@pytest.mark.regression
def test_whole_company_per_share_figures_use_all_share_classes(monkeypatch):
    """FLOC: revenue $901M is the whole company's; listed shares 44.4M, diluted (all classes) 91.4M.
    Base code: revenue per share 20.31 (listed shares only), so P/S looked half of FMP's 2.25."""
    _, out = _batch(monkeypatch, ["FLOC"], {"FLOC": 2035149}, {2035149: facts("FLOC")})
    floc = out["FLOC"]
    assert floc.revenue_per_share == pytest.approx(901_000_000 / 91_410_610, rel=0.01)
    assert floc.eps == pytest.approx(1.29, abs=0.01)                    # EPS stays on listed shares


@pytest.mark.unit
def test_economic_shares_is_the_larger_count():
    assert ep.economic_shares(44_363_299, 91_410_610) == 91_410_610
    assert ep.economic_shares(1_131_000_000, 1_143_000_000) == 1_143_000_000
    assert ep.economic_shares(30_000_000, None) == 30_000_000
    assert ep.economic_shares(None, 5_000) is None                       # under MIN_SHARES


@pytest.mark.regression
def test_p_fcf_and_p_s_are_market_cap_over_whole_company_totals():
    """FLOC (FMP 2026-12-01): price 21.765, market cap $2.026B (93.1M shares), FMP P/FCF 8.53, P/S 2.25;
    FMP FCF per share 5.35 divides by listed shares. Base code: price / 5.35 = 4.07."""
    sys.path.insert(0, os.path.join(LAMBDAS_DIR, "shared"))
    import valuation as v
    inputs = {"shares_implied": 93_086_752, "fcf_ttm_fmp": round(2_026_033_157 / 8.530414501467325),
              "revenue_ttm_fmp": round(2_026_033_157 / 2.2480905490754797), "fcf_per_share_fmp": 5.3537}
    out = v.recompute_valuation(inputs, 21.765)
    assert out["price_to_fcf"] == pytest.approx(8.53, abs=0.01) and out["price_to_sales"] == pytest.approx(2.25, abs=0.01)
    fallback = v.recompute_valuation({"fcf_per_share_fmp": 5.3537}, 21.765)
    assert fallback["price_to_fcf"] == pytest.approx(4.07, abs=0.01)    # per-share only when no total


@pytest.mark.regression
def test_enrichment_stores_whole_company_totals_from_fmp_ratios(aws_env):
    """FMP FLOC 2026-12-01: marketCap 2,026,033,157; P/FCF 8.5304; P/S 2.2481."""
    s = {"symbol": "FLOC", "eps": 1.38, "price": 21.765}
    ratios = {"priceToFreeCashFlowRatioTTM": 8.530414501467325, "priceToSalesRatioTTM": 2.2480905490754797,
              "freeCashFlowPerShareTTM": 5.353682105562077, "revenuePerShareTTM": 20.3146298926056}
    enrichment.enrich_with_fmp(s, ratios, {}, [], {}, {"price": 21.765, "marketCap": 2_026_033_157}, {},
                               today="2026-12-01")
    assert s["fcf_ttm_fmp"] == round(2_026_033_157 / 8.530414501467325)       # $237.5M
    assert s["revenue_ttm_fmp"] == round(2_026_033_157 / 2.2480905490754797)  # $901.2M


# ---------- annual figures listed under another filing; units corrections (recorded 2026-12-01) ----------
@pytest.mark.regression
def test_an_annual_listed_only_under_the_proxy_statement_completes_the_ttm():
    """VRSN: companyfacts lists FY2025 net income ($825.7M) only under the DEF 14A, not the 10-K.
    Base code: no annual, so no net income TTM and no EPS."""
    f = facts("VRSN")
    assert ep.facts_latest_end(f) == "2026-09-30"
    ttm = ep.ttm_from_companyfacts(f, "NetIncomeLoss", "USD", "2026-09-30")
    assert ttm == 825_700_000 + 643_600_000 - 619_500_000


@pytest.mark.unit
def test_a_copy_form_never_supplies_a_quarter_or_the_latest_period_or_overrides_a_10k():
    rows = [_e("10-Q", "2026-01-01", "2026-09-30", 63), _e("10-Q", "2025-01-01", "2025-09-30", 60),
            _e("10-K", "2025-01-01", "2025-12-31", 100), _e("DEF 14A", "2025-01-01", "2025-12-31", 999),
            _e("8-K", "2026-01-01", "2026-12-31", 120), _e("8-K", "2026-07-01", "2026-09-30", 5)]
    f = {"facts": {"us-gaap": {"NetIncomeLoss": {"units": {"USD": rows}}}}}
    assert ep.facts_latest_end(f) == "2026-09-30"                         # the 8-K year end is not a period end
    assert ep.ttm_from_companyfacts(f, "NetIncomeLoss", "USD", "2026-09-30") == 103   # the 10-K wins, not 999
    forms = {(u["start"], u["end"]): u["form"] for u in ep._facts_entries(f, "NetIncomeLoss")}
    assert ("2026-07-01", "2026-09-30") not in forms or forms[("2026-07-01", "2026-09-30")] != "8-K"


@pytest.mark.regression
def test_a_units_correction_is_not_a_restatement():
    """BE: 2025 nine-month diluted EPS first filed as -380, corrected to -0.38 in the 2026 10-Q. Base
    code read that as a restatement and dropped the EPS TTM (reported: 1.64 nine months 2026)."""
    f = facts("BE")
    value = ep.ttm_from_companyfacts(f, "EarningsPerShareDiluted", "USD/shares", "2026-09-30")
    assert value == pytest.approx(-0.37 + 1.64 + 0.38)


@pytest.mark.regression
def test_a_reclassification_keeps_q4_on_the_annuals_basis():
    """BAC: 2025 nine-month revenue $81.9B as filed, $84.7B restated in the 2026 10-Q (2.5% of the
    $113.1B year). Base code rejected the TTM (2% guard) and used lease income ($2.3B) as revenue."""
    f = facts("BAC")
    value, source = ep.revenue_ttm(f, "2026-09-30")
    assert ep.REVENUE_SOURCES[source] == ("Revenues",)
    assert value == 113_097_000_000 + 91_788_000_000 - 81_917_000_000


@pytest.mark.regression
def test_a_restated_total_is_never_replaced_by_a_part():
    f = _aptv_revenue()
    f["facts"]["us-gaap"]["LeaseIncome"] = _rev("LeaseIncome", 30, 28, 40)["LeaseIncome"]
    assert ep.revenue_ttm(f, "2026-09-30") == (None, None)       # base code: lease income 42 as revenue


@pytest.mark.regression
def test_lease_income_alone_never_outranks_a_total():
    """CPRT: lease income $17.1M vs contract revenue incl. taxes $4,666M (its only total line).
    Base code: the last-resort rule demoted the total below the lease income, so revenue was $17.1M."""
    f = {"facts": {"us-gaap": {**_rev("OperatingLeaseLeaseIncome", 13, 12, 16),
                               **_rev("RevenueFromContractWithCustomerIncludingAssessedTax", 3500, 3400, 4566)}}}
    value, source = ep.revenue_ttm(f, "2026-09-30")
    assert value == 4666 and ep.REVENUE_SOURCES[source] == ("RevenueFromContractWithCustomerIncludingAssessedTax",)
    lessor = {"facts": {"us-gaap": _rev("OperatingLeaseLeaseIncome", 13, 12, 16)}}
    assert ep.revenue_ttm(lessor, "2026-09-30")[0] == 17                # a pure lessor: lease income is revenue


@pytest.mark.unit
def test_contract_revenue_including_taxes_is_used_only_without_another_total():
    f = {"facts": {"us-gaap": {**_rev("RevenueFromContractWithCustomerExcludingAssessedTax", 900, 800, 1000),
                               **_rev("RevenueFromContractWithCustomerIncludingAssessedTax", 990, 880, 1100)}}}
    assert ep.revenue_ttm(f, "2026-09-30")[0] == 1100                  # excl. taxes: 1000 + 900 - 800


@pytest.mark.regression
def test_a_bank_without_a_noninterest_total_uses_net_interest_income():
    """FVCB: no NoninterestIncome total; net interest income $71.9M vs contract (fee) revenue $2.2M."""
    f = {"facts": {"us-gaap": {**_rev("InterestIncomeExpenseNet", 54, 50, 68),
                               **_rev("RevenueFromContractWithCustomerExcludingAssessedTax", 1.6, 1.4, 2.0)}}}
    assert ep.revenue_ttm(f, "2026-09-30")[0] == 72


@pytest.mark.regression
def test_a_bdc_revenue_is_its_total_investment_income():
    """TRIN (2026-09-30): total investment income $275.7M for nine months; base code used net interest
    income ($3.1M), so its revenue per share was 0.04 vs FMP 3.32."""
    f = {"facts": {"us-gaap": {**_rev("GrossInvestmentIncomeOperating", 275.7, 240.0, 330.0),
                               **_rev("InterestIncomeExpenseNet", 3.1, 2.9, 4.1)}}}
    value, source = ep.revenue_ttm(f, "2026-09-30")
    assert value == pytest.approx(365.7) and ep.REVENUE_SOURCES[source] == ("GrossInvestmentIncomeOperating",)


@pytest.mark.regression
def test_a_funds_minor_net_interest_line_is_not_its_revenue():
    """TRIN: net interest income TTM $4.3M vs interest and dividend income ~$318M; its 10-K tags no total
    investment income. Base code used the $4.3M as revenue; now there is none (Missing Data = FAIL)."""
    f = {"facts": {"us-gaap": {**_rev("InterestIncomeExpenseNet", 3.1, 3.7, 4.9),
                               **_rev("InterestAndDividendIncomeOperating", 248.9, 210.0, 279.5)}}}
    assert ep.revenue_ttm(f, "2026-09-30") == (None, None)
    bank = {"facts": {"us-gaap": {**_rev("InterestIncomeExpenseNet", 54, 50, 68),
                                  **_rev("InterestAndDividendIncomeOperating", 91.3, 85, 115)}}}
    assert ep.revenue_ttm(bank, "2026-09-30")[0] == 72             # FVCB-like lender: 59% spread


# ---------- stock splits after the latest filing (SNDK 8-for-1 on 2026-11-20, recorded 2026-12-01) ----------
SNDK_SPLIT = {"execution_date": "2026-11-20", "split_from": 1, "split_to": 8, "ticker": "SNDK"}


@pytest.mark.unit
def test_split_factor_counts_only_splits_after_the_filing_and_not_in_the_future():
    assert ep.split_factor([SNDK_SPLIT], "2026-10-30", "2026-12-01") == 8
    assert ep.split_factor([SNDK_SPLIT], "2026-11-25", "2026-12-01") is None      # filed after: already restated
    assert ep.split_factor([SNDK_SPLIT], "2026-10-30", "2026-11-19") is None      # not executed yet
    assert ep.split_factor([SNDK_SPLIT], None, "2026-12-01") is None
    reverse = {"execution_date": "2026-11-10", "split_from": 10, "split_to": 1}
    assert ep.split_factor([SNDK_SPLIT, reverse], "2026-10-30", "2026-12-01") == pytest.approx(0.8)


@pytest.mark.unit
def test_latest_filed_is_the_filing_date_of_the_latest_report():
    f = {"facts": {"us-gaap": {"NetIncomeLoss": {"units": {"USD": [
        {"form": "10-Q", "start": "2026-07-04", "end": "2026-10-02", "val": 1, "filed": "2026-10-30"},
        {"form": "10-K", "start": "2025-06-28", "end": "2026-07-03", "val": 2, "filed": "2026-08-17"}]}}}}}
    assert ep.facts_latest_filed(f, "2026-10-02") == "2026-10-30"


@pytest.mark.regression
def test_per_share_values_are_adjusted_for_a_split_after_the_filing(monkeypatch, requests_mock):
    """SNDK: EPS $125.61 on the pre-split count (10-Q filed 2026-10-30); 8-for-1 on 2026-11-20. Base code
    kept 125.61, so the P/E was 0.75 at $93.87 and the stock passed the screen on it."""
    from providers.base import StockFundamentals
    monkeypatch.setattr(ep, "_today", lambda: date(2026, 12, 1), raising=False)
    monkeypatch.setattr(ep.time, "sleep", lambda s: None)
    url = ep.POLYGON_SPLITS_URL
    requests_mock.get(url, [{"json": {"results": [SNDK_SPLIT], "next_url": url + "?cursor=2"}},
                            {"json": {"results": [{**SNDK_SPLIT, "ticker": "OTHER"}]}}])
    prov = ep.EdgarProvider(polygon_api_key="k")
    sndk = StockFundamentals(symbol="SNDK", eps=125.61, revenue_per_share=201.19, fcf_per_share=60.0,
                             period_end="2026-10-02", period_filed="2026-10-30")
    other = StockFundamentals(symbol="AAA", eps=2.0, period_end="2026-09-30", period_filed="2026-11-05")
    prov._apply_splits([sndk, other])
    assert sndk.eps == pytest.approx(15.70, abs=0.01) and sndk.split_factor == 8
    assert sndk.revenue_per_share == pytest.approx(25.15, abs=0.01) and sndk.fcf_per_share == 7.5
    assert other.eps == 2.0 and other.split_factor is None
    assert prov.split_stats == {"checked": True, "splits_listed": 2, "adjusted": {"SNDK": 8}}
    assert requests_mock.call_count == 2


@pytest.mark.unit
def test_an_unreadable_split_list_fails_the_run(monkeypatch, requests_mock):
    monkeypatch.setattr(ep.time, "sleep", lambda s: None)
    requests_mock.get(ep.POLYGON_SPLITS_URL, status_code=503)
    with pytest.raises(ep.ProviderError):
        ep.EdgarProvider(polygon_api_key="k")._apply_splits([])
    assert requests_mock.call_count == ep.EdgarProvider.SPLITS_ATTEMPTS
