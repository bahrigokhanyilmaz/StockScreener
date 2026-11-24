"""
No stale market, fundamental and analyst data (round 3, section C-market).
Time is frozen at Sunday 2026-11-22; the latest session is Friday 2026-11-20.
Elements, as-of fields and maximum ages (numbers and reasons: r3-findings.md "C-market",
architecture.md "Data Freshness: Market and Fundamental Data"):
  price 4 d | EDGAR period end 180 d | FMP ratios/profile fetch 4 d | estimates fetch 4 d |
  grades fetch 4 d | targets fetch 4 d | guidance 30 d | industry P/E 4 d | HHI 7 d |
  industry averages 7 d | foreign-filer file 35 d.
"""
import importlib.util
import os
import re
import sys
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from conftest import LAMBDAS_DIR, load_handler

sys.path.insert(0, os.path.join(LAMBDAS_DIR, "shared"))
import freshness as fr  # noqa: E402

sys.path.insert(0, os.path.join(LAMBDAS_DIR, "fundamentals-fetcher"))
from providers import edgar_provider as ep  # noqa: E402

enrichment = load_handler("enrichment")
screener = load_handler("stock-screener")
sc = load_handler("score-calculator")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("audit_data_integrity", os.path.join(REPO, "scripts", "audit_data_integrity.py"))
audit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(audit)

TODAY = "2026-11-22"
NOW = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)


def d(n):
    """ISO date n days before the frozen today."""
    return date.fromordinal(date(2026, 11, 22).toordinal() - n).isoformat()


# ---------- the module: numbers ----------
@pytest.mark.unit
def test_max_ages_are_the_documented_numbers():
    assert fr.PRICE_MAX_AGE_DAYS == 4
    assert fr.EDGAR_MAX_AGE_DAYS == 180
    assert fr.FOREIGN_FILE_MAX_AGE_DAYS == 35
    assert fr.FMP_MAX_AGE_DAYS == 4
    assert fr.GROWTH_PERIOD_MAX_AGE_DAYS == 400
    assert fr.GUIDANCE_MAX_AGE_DAYS == 30
    assert fr.INDUSTRY_PE_MAX_AGE_DAYS == 4
    assert fr.HHI_MAX_AGE_DAYS == 7
    assert fr.INDUSTRY_AVG_MAX_AGE_DAYS == 7


@pytest.mark.unit
def test_age_days_accepts_dates_and_iso_timestamps():
    assert fr.age_days("2026-11-20", TODAY) == 2
    assert fr.age_days("2026-11-20T22:04:33+00:00", TODAY) == 2
    assert fr.age_days("2026-11-20T22:04:33Z", TODAY) == 2
    assert fr.age_days(None, TODAY) is None
    assert fr.age_days("not a date", TODAY) is None


@pytest.mark.unit
def test_is_fresh_boundary_and_future_dates():
    assert fr.is_fresh(d(4), 4, TODAY) is True
    assert fr.is_fresh(d(5), 4, TODAY) is False
    assert fr.is_fresh(None, 4, TODAY) is False            # no as-of: cannot be shown to be recent
    assert fr.is_fresh("2026-11-30", 4, TODAY) is False    # a date in the future is not a valid as-of


def _item(**kw):
    base = {"price": 10.0, "price_as_of": d(2), "eps_ttm": 2.0, "period_end": d(53),
            "fcf_per_share_fmp": 1.0, "fmp_ratios_as_of": d(0),
            "shares_implied": 1e6, "fmp_profile_as_of": d(0),
            "eps_ntm": 2.5, "forward_pe": 4.0, "peg_ratio": 0.5, "est_lt_growth": 0.1,
            "estimates_as_of": d(0),
            "analyst_recommendation": 2.0, "analyst_grades": [{"firm": "A"}], "grades_as_of": d(0),
            "analyst_target_price": 12.0, "target_price_upside": 0.2, "targets_as_of": d(0),
            "pe_industry_median": 20.0, "pe_industry_as_of": d(2)}
    base.update(kw)
    return base


@pytest.mark.unit
def test_stale_report_is_empty_when_every_element_is_inside_its_age():
    assert fr.stale_report(_item(), TODAY) == []


@pytest.mark.unit
@pytest.mark.parametrize("field,old,element", [
    ("price_as_of", d(5), "price"),
    ("period_end", d(181), "edgar"),
    ("fmp_ratios_as_of", d(5), "fmp_ratios"),
    ("fmp_profile_as_of", d(5), "fmp_profile"),
    ("estimates_as_of", d(5), "estimates"),
    ("grades_as_of", d(5), "grades"),
    ("targets_as_of", d(5), "targets"),
    ("pe_industry_as_of", d(5), "industry_pe"),
])
def test_each_element_is_flagged_one_day_past_its_max_age(field, old, element):
    names = [r["element"] for r in fr.stale_report(_item(**{field: old}), TODAY)]
    assert names == [element]


@pytest.mark.unit
def test_data_without_as_of_is_flagged_but_absent_data_is_not():
    rep = fr.stale_report(_item(fmp_ratios_as_of=None), TODAY)
    assert [(r["element"], r["reason"]) for r in rep] == [("fmp_ratios", "missing_as_of")]
    no_data = _item(fmp_ratios_as_of=None, fcf_per_share_fmp=None, revenue_per_share_fmp=None)
    assert fr.stale_report(no_data, TODAY) == []


@pytest.mark.unit
def test_guidance_is_flagged_after_30_days():
    sig = {"event_date": d(31), "verdict": "negative"}
    assert [r["element"] for r in fr.stale_report(_item(guidance_signal=sig), TODAY)] == ["guidance"]
    assert fr.stale_report(_item(guidance_signal={"event_date": d(30)}), TODAY) == []


@pytest.mark.unit
def test_gate_nulls_only_stale_elements_and_reports_them():
    item = _item(estimates_as_of=d(9), analyst_actions=[{"firm": "A"}])
    stale = fr.apply_stale_gate(item, TODAY)
    assert [r["element"] for r in stale] == ["estimates"]
    for f in ("eps_ntm", "forward_pe", "peg_ratio", "est_lt_growth"):
        assert item[f] is None
    assert item["analyst_recommendation"] == 2.0 and item["pe_industry_median"] == 20.0
    assert item["price"] == 10.0


@pytest.mark.unit
def test_gate_keeps_the_as_of_date_so_the_ui_can_say_how_old():
    item = _item(grades_as_of=d(9))
    fr.apply_stale_gate(item, TODAY)
    assert item["analyst_recommendation"] is None and item["analyst_grades"] is None
    assert item["grades_as_of"] == d(9)


@pytest.mark.unit
def test_gate_does_not_touch_the_price_element():
    item = _item(price_as_of=d(9))
    fr.apply_stale_gate(item, TODAY)
    assert item["price"] == 10.0     # price staleness is decided where the bars are read


@pytest.mark.unit
def test_industry_avg_item_age():
    assert fr.industry_avg_stale({"last_updated": "2026-11-15T22:00:00+00:00"}, TODAY) is False
    assert fr.industry_avg_stale({"last_updated": "2026-11-14T22:00:00+00:00"}, TODAY) is True
    assert fr.industry_avg_stale({}, TODAY) is True


@pytest.mark.unit
def test_freshness_vendored_copies_identical():
    src = open(os.path.join(LAMBDAS_DIR, "shared", "freshness.py"), "rb").read()
    for folder in ("enrichment", "stock-screener", "score-calculator", "api", "fundamentals-fetcher", "sentiment-analyzer"):
        assert open(os.path.join(LAMBDAS_DIR, folder, "freshness.py"), "rb").read() == src, folder


# ---------- Step 1: EDGAR period end ----------
def _fund(symbol, **kw):
    return SimpleNamespace(symbol=symbol, period_end=None, **kw)


def _prov(latest_ends, mapping):
    prov = ep.EdgarProvider()
    prov._ticker_to_cik = mapping
    prov._latest_ends = latest_ends
    return prov


@pytest.fixture
def frozen_edgar(monkeypatch):
    monkeypatch.setattr(ep, "_today", lambda: date(2026, 11, 22), raising=False)
    monkeypatch.setattr(ep.time, "sleep", lambda s: None)


@pytest.mark.regression
def test_step1_stock_has_a_period_end_field():
    from providers.base import StockFundamentals
    assert "period_end" in StockFundamentals(symbol="X").to_dict()


@pytest.mark.regression
def test_step1_excludes_fundamentals_whose_period_ended_more_than_180_days_ago(frozen_edgar):
    # Base logic: only the companyfacts backfill had a recency check; frame-built stocks had none and no date.
    prov = _prov({1: d(179), 2: d(181), 3: None}, {"OK": 1, "OLD": 2, "NONE": 3})
    kept = prov._apply_period_end([_fund("OK"), _fund("OLD"), _fund("NONE")])
    assert [s.symbol for s in kept] == ["OK"]
    assert kept[0].period_end == d(179)
    assert prov.stale_excluded == {"too_old": 1, "no_period_end": 1}


@pytest.mark.regression
def test_step1_companyfacts_recovered_stock_is_dated_by_its_latest_filing(frozen_edgar, requests_mock):
    from test_edgar_ttm import _e, _stock
    facts = {"facts": {"us-gaap": {
        "NetIncomeLoss": {"units": {"USD": [_e("10-Q", "2026-01-01", "2026-09-30", 63)]}},
        "CommonStockSharesOutstanding": {"units": {"shares": [{"end": "2026-09-30", "val": 100}]}}}}}
    prov = _prov({}, {"LEV": 11})
    requests_mock.get(re.compile(r"https://data.sec.gov/api/xbrl/companyfacts/CIK\d+\.json"), json=facts)
    stock = _stock("LEV", 0.5)
    stock.eps = None
    stock.period_end = None
    prov._backfill_missing_from_companyfacts([stock])
    assert stock.period_end == "2026-09-30"


# ---------- Step 3: prices, FMP as-of stamps, foreign filers, industry P/E ----------
@pytest.mark.regression
def test_polygon_prices_older_than_4_days_are_not_used(monkeypatch):
    # Base logic: get_last_trading_day walked back up to 10 days and the date was used as "current".
    prices = {"HLIO": 42.1}
    assert enrichment.fresh_prices(prices, "2026-11-20", TODAY) == prices
    assert enrichment.fresh_prices(prices, "2026-11-18", TODAY) == prices      # 4 days
    assert enrichment.fresh_prices(prices, "2026-11-17", TODAY) == {}          # 5 days


def _stock3(**kw):
    s = {"symbol": "HLIO", "eps": 2.4, "price": 42.1, "price_date": "2026-11-20"}
    s.update(kw)
    return s


FMP_PROFILE = {"price": 42.0, "marketCap": 2.0e9, "companyName": "Helios"}
FMP_RATIOS = {"freeCashFlowPerShareTTM": 2.0, "revenuePerShareTTM": 20.0}
FMP_GROWTH = {"date": "2025-12-31", "epsgrowth": 0.1, "revenueGrowth": 0.1}
FMP_ESTIMATES = [
    {"date": "2026-12-31", "epsAvg": 3.0, "numAnalystsEps": 4, "revenueAvg": 100.0, "numAnalystsRevenue": 4},
    {"date": "2027-12-31", "epsAvg": 3.4, "numAnalystsEps": 4, "revenueAvg": 110.0, "numAnalystsRevenue": 4},
]


@pytest.mark.regression
def test_enrichment_stamps_an_as_of_date_per_fmp_endpoint():
    s = enrichment.enrich_with_fmp(_stock3(), FMP_RATIOS, FMP_GROWTH, FMP_ESTIMATES, {}, FMP_PROFILE, {}, today=TODAY)
    assert s["fmp_ratios_as_of"] == TODAY
    assert s["fmp_profile_as_of"] == TODAY
    assert s["estimates_as_of"] == TODAY
    assert s["grades_as_of"] == TODAY
    assert s["targets_as_of"] == TODAY
    assert s["screen_price_as_of"] == TODAY and s["screen_price_source"] == "fmp_profile"


@pytest.mark.regression
def test_a_failed_endpoint_gets_no_new_as_of_so_old_values_keep_their_old_date():
    fetched = {"ratios": False, "profile": True, "growth": True, "estimates": False, "targets": True, "grades": False}
    s = enrichment.enrich_with_fmp(_stock3(), {}, FMP_GROWTH, [], {}, FMP_PROFILE, {}, today=TODAY, fetched=fetched)
    assert "fmp_ratios_as_of" not in s and "estimates_as_of" not in s and "grades_as_of" not in s
    assert s["fmp_profile_as_of"] == TODAY and s["targets_as_of"] == TODAY


@pytest.mark.regression
def test_polygon_screen_price_is_dated_by_its_trading_day():
    s = enrichment.enrich_with_fmp(_stock3(), FMP_RATIOS, FMP_GROWTH, FMP_ESTIMATES, {}, {}, {}, today=TODAY)
    assert s["screen_price_source"] == "polygon" and s["screen_price_as_of"] == "2026-11-20"


@pytest.mark.regression
def test_bundle_reports_which_fmp_calls_succeeded(monkeypatch):
    monkeypatch.setattr(enrichment, "fetch_fmp_profile", lambda *a: dict(FMP_PROFILE))
    monkeypatch.setattr(enrichment, "fetch_fmp_ratios", lambda *a: {})
    monkeypatch.setattr(enrichment, "fetch_fmp_growth", lambda *a: dict(FMP_GROWTH))
    monkeypatch.setattr(enrichment, "fetch_fmp_estimates", lambda *a: (enrichment._note_failure(), [])[1])
    monkeypatch.setattr(enrichment, "fetch_fmp_targets", lambda *a: {})
    monkeypatch.setattr(enrichment, "fetch_fmp_grades", lambda *a: (enrichment._note_failure(), {})[1])
    out = enrichment._fetch_fmp_bundle({"symbol": "HLIO"}, "KEY", TODAY, False, enrichment._now(), 800.0)
    assert out["fetched"] == {"profile": True, "ratios": True, "growth": True,
                              "estimates": False, "targets": True, "grades": False}


@pytest.mark.regression
def test_enriched_latest_fields_carry_every_as_of_date():
    for f in ("fmp_ratios_as_of", "fmp_profile_as_of", "estimates_as_of", "grades_as_of", "targets_as_of",
              "screen_price_as_of", "pe_industry_as_of", "period_end"):
        assert f in enrichment.ENRICHED_LATEST_FIELDS, f
        assert f in sc.CARRIED_LATEST_FIELDS, f


def _ref(generated_days_ago, filings):
    return {"generated_at": f"{d(generated_days_ago)}T06:00:00+00:00",
            "stocks": [{"symbol": s, "last_filing_date": d(age), "eps": 1.0} for s, age in filings]}


@pytest.mark.regression
def test_foreign_filer_file_older_than_35_days_is_ignored():
    prices = {"ATAT": 20.0}
    assert enrichment.load_foreign_filers(_ref(36, [("ATAT", 60)]), prices, set(), TODAY) == []
    assert [s["symbol"] for s in enrichment.load_foreign_filers(_ref(35, [("ATAT", 60)]), prices, set(), TODAY)] == ["ATAT"]


@pytest.mark.regression
def test_foreign_filer_with_old_filing_is_dropped_and_the_rest_are_dated():
    prices = {"A": 1.0, "B": 2.0, "C": 3.0}
    out = enrichment.load_foreign_filers(_ref(5, [("A", 100), ("B", 181), ("C", 60)]), prices, {"C"}, TODAY)
    assert [s["symbol"] for s in out] == ["A"]          # B too old, C already covered by Step 1
    assert out[0]["period_end"] == d(100) and out[0]["price"] == 1.0
    assert enrichment.load_foreign_filers({"stocks": [{"symbol": "A"}]}, prices, set(), TODAY) == []   # no generated_at


@pytest.mark.regression
def test_foreign_filer_without_a_filing_date_is_dropped():
    ref = {"generated_at": f"{d(1)}T06:00:00+00:00", "stocks": [{"symbol": "A", "eps": 1.0}]}
    assert enrichment.load_foreign_filers(ref, {"A": 1.0}, set(), TODAY) == []


@pytest.mark.regression
def test_industry_pe_median_is_dated_by_the_price_day_it_was_computed_on():
    stocks = [{"symbol": "A", "pe_industry_median": 20.0}, {"symbol": "B", "pe_industry_median": None}, {"symbol": "C"}]
    enrichment.stamp_industry_as_of(stocks, "2026-11-20")
    assert stocks[0]["pe_industry_as_of"] == "2026-11-20"
    assert "pe_industry_as_of" not in stocks[1] and "pe_industry_as_of" not in stocks[2]


# ---------- Step 4: fundamentals older than 180 days cannot pass ----------
@pytest.mark.regression
def test_step4_stock_with_stale_or_missing_period_end_cannot_pass():
    stocks = [{"symbol": "OK", "passes_screen": True, "period_end": d(53)},
              {"symbol": "OLD", "passes_screen": True, "period_end": d(181)},
              {"symbol": "NONE", "passes_screen": True}]
    screener.apply_fundamentals_freshness(stocks, TODAY)
    assert [s["passes_screen"] for s in stocks] == [True, False, False]
    assert stocks[1]["stale_inputs"][0]["element"] == "edgar"
    assert stocks[2]["stale_inputs"][0]["reason"] == "missing_as_of"


# ---------- Step 7: gate, price ----------
@pytest.mark.regression
def test_step7_stale_estimates_null_forward_metrics_and_fail_the_screen():
    # Base logic: forward_pe / peg_ratio / est_lt_growth were carried from LATEST at any age.
    stock = _item(estimates_as_of=d(9), passes_screen=True)
    sc.apply_freshness_gate(stock, TODAY)
    assert stock["forward_pe"] is None and stock["peg_ratio"] is None
    assert stock["passes_screen"] is False
    assert [r["element"] for r in stock["stale_elements"]] == ["estimates"]
    assert "estimates" in stock["stale_failed"]


@pytest.mark.regression
def test_step7_stale_grades_and_targets_clear_the_analyst_fields_without_failing_the_screen():
    stock = _item(grades_as_of=d(9), targets_as_of=d(9), passes_screen=True,
                  analyst_actions=[{"firm": "A", "action": "downgrade"}], analyst_target_changes=[{"firm": "A"}])
    sc.apply_freshness_gate(stock, TODAY)
    for f in ("analyst_recommendation", "analyst_grades", "analyst_actions", "analyst_target_price",
              "target_price_upside", "analyst_target_changes"):
        assert stock[f] is None, f
    assert stock["passes_screen"] is True     # analyst fields are soft filters


@pytest.mark.regression
def test_step7_stale_ratio_inputs_null_the_balance_sheet_ratios_and_fail_the_screen():
    stock = _item(fmp_ratios_as_of=d(9), passes_screen=True, debt_to_equity=0.4, quick_ratio=1.5,
                  operating_margin=0.2, interest_coverage_ratio=8.0, price_to_fcf=10.0)
    sc.apply_freshness_gate(stock, TODAY)
    for f in ("fcf_per_share_fmp", "price_to_fcf", "debt_to_equity", "quick_ratio", "operating_margin"):
        assert stock[f] is None, f
    assert stock["passes_screen"] is False


@pytest.mark.regression
def test_step7_stale_shares_implied_does_not_feed_market_cap():
    stock = _item(fmp_profile_as_of=d(9), market_cap=1e9)
    sc.apply_freshness_gate(stock, TODAY)
    assert stock["shares_implied"] is None and stock["market_cap"] is None


@pytest.mark.regression
def test_step7_stale_industry_median_fails_the_pe_filter():
    stock = _item(pe_industry_as_of=d(9), passes_screen=True)
    sc.apply_freshness_gate(stock, TODAY)
    assert stock["pe_industry_median"] is None and stock["passes_screen"] is False


@pytest.mark.regression
def test_step7_fresh_stock_is_untouched():
    stock = _item(passes_screen=True)
    before = dict(stock)
    sc.apply_freshness_gate(stock, TODAY)
    assert stock["passes_screen"] is True and stock["stale_elements"] == []
    assert {k: v for k, v in stock.items() if k not in ("stale_elements",)} == before


@pytest.mark.regression
def test_step7_price_older_than_4_days_is_not_shown_as_current(dynamodb_table, monkeypatch):
    import boto3
    monkeypatch.setattr(sc, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    monkeypatch.setattr(sc, "get_fmp_key", lambda: "TEST_KEY")
    monkeypatch.setattr(sc.time, "sleep", lambda *_: None)

    def boom(*a, **k):
        raise RuntimeError("FMP down")
    monkeypatch.setattr(sc, "_fetch_fmp_bars", boom, raising=False)
    from decimal import Decimal
    dynamodb_table.put_item(Item={"PK": "PRICE_HISTORY#OLD", "SK": "DAILY", "last_final_date": "2026-11-12",
                                  "fetched_at": "2026-11-12T22:30:00Z",
                                  "bars": [{"d": "2026-11-12", "c": Decimal("10")}]})
    dynamodb_table.put_item(Item={"PK": "PRICE_HISTORY#NEW", "SK": "DAILY", "last_final_date": "2026-11-18",
                                  "fetched_at": "2026-11-18T22:30:00Z",
                                  "bars": [{"d": "2026-11-18", "c": Decimal("11")}]})
    stocks = [{"symbol": "OLD", "price": 99.0, "market_cap": 5e8, "shares_implied": 1e7},
              {"symbol": "NEW", "price": 99.0, "market_cap": 5e8, "shares_implied": 1e7}]
    sc.backfill_price_history(stocks, TODAY, now_utc=NOW)
    old, new = stocks
    assert old["price"] is None and old["market_cap"] is None
    assert old["price_stale"] is True and old["price_as_of"] == "2026-11-12"
    assert new["price"] == 11.0 and new["price_as_of"] == "2026-11-18" and not new.get("price_stale")


@pytest.mark.regression
def test_step7_persists_every_as_of_date_and_the_stale_list(dynamodb_table, monkeypatch):
    import boto3
    monkeypatch.setattr(sc, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    stock = {**_item(passes_screen=True), "symbol": "HLIO", "investability_score": 50.0,
             "stale_elements": [{"element": "grades", "as_of": d(9), "age_days": 9, "max_days": 4}],
             "price_stale": False, "hhi_as_of": d(1)}
    sc.persist_to_dynamodb([stock], TODAY)
    item = dynamodb_table.get_item(Key={"PK": "STOCK#HLIO", "SK": "LATEST"})["Item"]
    for f in ("period_end", "fmp_ratios_as_of", "fmp_profile_as_of", "estimates_as_of", "grades_as_of",
              "targets_as_of", "pe_industry_as_of", "hhi_as_of"):
        assert item.get(f) is not None, f
    assert item["stale_elements"][0]["element"] == "grades"


# ---------- audit ----------
@pytest.mark.regression
def test_audit_flags_every_stored_element_older_than_its_max_age():
    latest = [{"symbol": "AAA", **_item(price_as_of=d(9), period_end=d(200), fmp_ratios_as_of=d(9),
                                        estimates_as_of=d(9), grades_as_of=d(9), targets_as_of=d(9),
                                        pe_industry_as_of=d(9), fmp_profile_as_of=d(9),
                                        guidance_signal={"event_date": d(40)}, hhi_score=3, hhi_as_of=d(9))}]
    issues = audit.audit_freshness(latest, today=TODAY)
    text = " ".join(i["message"] for i in issues)
    for element in ("price", "edgar", "fmp_ratios", "fmp_profile", "estimates", "grades", "targets",
                    "industry_pe", "guidance", "hhi"):
        assert f"[{element}]" in text, element
    assert all(i["severity"] in ("HIGH", "MED") for i in issues)


@pytest.mark.regression
def test_audit_is_quiet_for_fresh_data_and_flags_missing_as_of():
    assert audit.audit_freshness([{"symbol": "AAA", **_item()}], today=TODAY) == []
    issues = audit.audit_freshness([{"symbol": "AAA", **_item(grades_as_of=None)}], today=TODAY)
    assert len(issues) == 1 and "missing as-of" in issues[0]["message"]


@pytest.mark.regression
def test_audit_flags_industry_average_items_older_than_7_days():
    items = [{"industry": "Software", "last_updated": "2026-11-10T22:00:00+00:00"},
             {"industry": "Banks", "last_updated": "2026-11-21T22:00:00+00:00"}]
    issues = audit.audit_industry_avg(items, today=TODAY)
    assert [i["symbol"] for i in issues] == ["INDUSTRY_AVG#Software"]


@pytest.mark.regression
def test_audit_flags_a_stale_marker_the_pipeline_wrote():
    issues = audit.audit_freshness([{"symbol": "AAA", **_item(price_stale=True)}], today=TODAY)
    assert any("price_stale" in i["message"] for i in issues)


@pytest.mark.regression
def test_step7_stale_price_clears_every_price_dependent_value_and_fails_the_screen():
    stock = _item(price=None, price_stale=True, price_as_of=d(9), passes_screen=True, pe_ratio=5.0,
                  eps_ttm=2.0, price_to_sales=1.0, target_price_upside=0.3)
    sc.recompute_valuation_fields(stock)
    for f in ("pe_ratio", "forward_pe", "peg_ratio", "price_to_fcf", "price_to_sales", "target_price_upside"):
        assert stock[f] is None, f
    assert stock["passes_screen"] is False and stock["valuation_failed"] == ["price_stale"]
    assert stock["price_as_of"] == d(9)


# ---------- Step 6: HHI as-of ----------
@pytest.mark.regression
def test_hhi_is_dated_by_the_industry_avg_item_it_came_from():
    sa = load_handler("sentiment-analyzer")
    items = [{"industry": "Software", "hhi_score": 1200, "last_updated": "2026-11-21T22:10:00+00:00"},
             {"industry": "Banks", "hhi_score": 900, "last_updated": "2026-11-10T22:10:00+00:00"}]
    assert sa.hhi_as_of_by_industry(items, NOW) == {"Software": "2026-11-21"}


# ---------- API: staleness at read time ----------
@pytest.mark.regression
def test_api_marks_stored_values_that_have_aged_since_the_write():
    api = load_handler("api")
    stock = _item(grades_as_of=d(0), estimates_as_of=d(0))
    api.attach_staleness(stock, "2026-11-29")      # a week later, no pipeline run in between
    names = sorted(r["element"] for r in stock["data_staleness"])
    assert names == sorted(["estimates", "fmp_ratios", "fmp_profile", "grades", "industry_pe", "price", "targets"])
    fresh = _item()
    api.attach_staleness(fresh, TODAY)
    assert fresh["data_staleness"] == []


@pytest.mark.regression
def test_api_industries_carry_their_as_of_and_a_stale_flag(monkeypatch):
    api = load_handler("api")
    row = {"industry": "Software", "last_updated": "2026-11-10T22:00:00+00:00"}
    api.attach_industry_staleness(row, TODAY)
    assert row["as_of"] == "2026-11-10" and row["stale"] is True and row["max_age_days"] == 7
    ok = {"industry": "Banks", "last_updated": "2026-11-21T22:00:00+00:00"}
    api.attach_industry_staleness(ok, TODAY)
    assert ok["stale"] is False


@pytest.mark.integration
def test_step7_handler_gates_stale_inputs_before_scoring(monkeypatch):
    """End to end through Step 7's handler: a stock with week-old estimates is scored without them and fails."""
    for var in ("DATA_TABLE_NAME", "RAW_DATA_BUCKET"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(sc, "eastern_today", lambda: TODAY)
    monkeypatch.setattr(sc, "enrich_with_sic_industry", lambda stocks: None)
    stock = {**_item(passes_screen=True, estimates_as_of=d(9)), "symbol": "HLIO", "fundamental_score": 70.0,
             "company_description": "x", "sentiment": {"sentiment_score": 0.0, "confidence": 0.0},
             "competition": {}, "price_date": d(2)}
    out = sc.handler({"stocks_with_sentiment": [stock]}, None)
    scored = out["scored_stocks"][0]
    assert scored["forward_pe"] is None and scored["peg_ratio"] is None
    assert scored["passes_screen"] is False and scored["stale_failed"] == ["estimates"]
    assert scored["stale_elements"][0]["element"] == "estimates"


@pytest.mark.regression
def test_guidance_older_than_30_days_is_not_current():
    from guidance_penalty import guidance_is_current
    # carried while younger than 30 days: the penalty decays to exactly 0 on day 30
    assert guidance_is_current({"event_date": d(29)}, TODAY) is True
    assert guidance_is_current({"event_date": d(30)}, TODAY) is False
