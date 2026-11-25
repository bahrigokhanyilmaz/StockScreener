"""
Round 4, item 5: fundamental_score is recomputed every run for every tracked stock (ACTIVE, GRACE,
MANUAL) and is never carried from LATEST. A stock that cannot be scored today has fundamental_score
None and its investability is not computable (stored as absent, shown as "not computable").

Time is frozen at Sunday 2026-11-22 (latest session Friday 2026-11-20).
"""
import sys
import types
from decimal import Decimal

import boto3
import pytest

from conftest import load_handler

screener = load_handler("stock-screener")
enrichment = load_handler("enrichment")
news = load_handler("news-fetcher")
sc = load_handler("score-calculator")
alerts = load_handler("alert-checker")
api = load_handler("api")

TODAY = "2026-11-22"
FILTERS = screener.load_default_filters()


def good(**over):
    """A stock with every hard-filter input present (passes every filter)."""
    stock = {"symbol": "GOOD", "pe_ratio": 10.0, "_pe_industry_median": 20.0, "peg_ratio": 0.5, "price_to_fcf": 10.0,
             "debt_to_equity": 0.3, "quick_ratio": 2.0, "operating_margin": 0.2, "est_lt_revenue_growth": 0.1,
             "period_end": "2026-09-30"}
    stock.update(over)
    return stock


# ---------- Step 4: the score is None when an input is missing ----------
@pytest.mark.regression
@pytest.mark.parametrize("missing", sorted(FILTERS))
def test_score_is_none_when_any_hard_filter_input_is_missing(missing):
    stock = good()
    stock[missing] = None
    assert screener.calculate_fundamental_score(stock, FILTERS) is None      # old code: a partial average


@pytest.mark.regression
def test_a_stock_with_one_strong_metric_and_the_rest_missing_is_not_scored_100():
    assert screener.calculate_fundamental_score({"quick_ratio": 5.0}, FILTERS) is None   # old code: 100.0


def test_a_stock_that_fails_a_filter_with_every_input_present_still_gets_a_number():
    stock = good(debt_to_equity=2.5, interest_coverage_ratio=None)      # fails D/E, all inputs present
    score = screener.calculate_fundamental_score(stock, FILTERS)
    result = screener.screen_stock(stock, FILTERS)
    assert isinstance(score, float) and 0 <= score <= 100
    assert result["passes_screen"] is False and result["fundamental_score"] == score


def test_passer_scores_are_unchanged_by_the_none_rule():
    result = screener.screen_stock(good(), FILTERS)
    assert result["passes_screen"] is True and result["fundamental_score"] == pytest.approx(
        screener.calculate_fundamental_score(good(), FILTERS))
    assert 0 < result["fundamental_score"] <= 100


@pytest.mark.regression
def test_stale_edgar_period_makes_the_score_none():
    stocks = [screener.screen_stock(good(period_end="2026-03-31"), FILTERS)]       # 235 days old on 2026-11-22
    screener.apply_fundamentals_freshness(stocks, TODAY)
    assert stocks[0]["passes_screen"] is False and stocks[0]["fundamental_score"] is None
    assert stocks[0]["stale_inputs"][0]["element"] == "edgar"


def test_missing_inputs_are_named():
    assert screener.missing_score_inputs(good(quick_ratio=None, peg_ratio=None), FILTERS) == ["peg_ratio", "quick_ratio"]


@pytest.fixture
def step4(monkeypatch):
    monkeypatch.setitem(sys.modules, "pipeline_io", types.SimpleNamespace(
        read_pipeline_input=lambda e: e, write_pipeline_output=lambda r, step_name: r))
    monkeypatch.setattr(screener, "new_york_date", lambda now=None: TODAY)
    return screener.handler


@pytest.mark.regression
def test_step4_scores_tracked_stocks_without_adding_them_to_the_passers(step4):
    out = step4({"enriched_stocks": [good(symbol="CAND")],
                 "tracked_stocks": [good(symbol="TRK"), good(symbol="GAP", quick_ratio=None),
                                    good(symbol="OLD", period_end="2026-03-31")]}, None)
    rows = {r["symbol"]: r for r in out["tracked_screened"]}
    assert set(rows) == {"TRK", "GAP", "OLD"}                      # old code: no tracked_screened key
    assert isinstance(rows["TRK"]["fundamental_score"], float) and rows["TRK"]["fundamental_score_as_of"] == TODAY
    assert rows["GAP"]["fundamental_score"] is None and rows["GAP"]["score_missing_inputs"] == ["quick_ratio"]
    assert rows["OLD"]["fundamental_score"] is None and rows["OLD"]["stale_inputs"]
    assert [s["symbol"] for s in out["passing_stocks"]] == ["CAND"]    # tracked stocks never become passers
    assert out["metadata"]["tracked_screened_count"] == 3


@pytest.mark.regression
def test_step4_sorts_near_misses_that_have_no_score(step4):
    """A near miss with a missing input has score None: sorting must not raise TypeError."""
    stocks = [good(symbol="A", quick_ratio=0.5), good(symbol="B", est_lt_revenue_growth=None)]
    out = step4({"enriched_stocks": stocks}, None)
    assert {s["symbol"] for s in out["near_misses"]} == {"A", "B"}
    assert out["near_misses"][-1]["symbol"] == "B" and out["near_misses"][-1]["fundamental_score"] is None


@pytest.mark.regression
def test_step4_scores_tracked_stocks_even_when_there_are_no_candidates(step4):
    out = step4({"enriched_stocks": [], "tracked_stocks": [good(symbol="TRK")]}, None)
    assert [r["symbol"] for r in out["tracked_screened"]] == ["TRK"] and out["passing_stocks"] == []


def test_step4_marks_each_screened_stock_with_the_run_date(step4):
    out = step4({"enriched_stocks": [good(symbol="CAND")]}, None)
    assert out["all_screened"][0]["fundamental_score_as_of"] == TODAY


# ---------- Step 3: tracked stocks are loaded, refreshed and handed to Step 4 ----------
def _latest(table, symbol, status, **extra):
    table.put_item(Item={"PK": f"STOCK#{symbol}", "SK": "LATEST", "symbol": symbol, "tracking_status": status,
                         "last_updated": "2026-11-19T22:00:00Z", "company_name": symbol + " Inc",
                         "sic_industry": "Software", "eps_ttm": Decimal("2"), "period_end": "2026-09-30",
                         "revenue_growth_yoy": Decimal("0.3"), **extra})


@pytest.mark.regression
def test_a_manual_mark_is_loaded_through_its_tracking_row(dynamodb_table):
    _latest(dynamodb_table, "MAN", "ACTIVE")       # LATEST still ACTIVE; the mark overwrote TRACKING with MANUAL
    dynamodb_table.put_item(Item={"PK": "STOCK#MAN", "SK": "TRACKING", "symbol": "MAN", "tracking_status": "MANUAL",
                                  "last_updated": "2026-11-22T10:00:00Z", "mark_price": Decimal("10")})
    dynamodb_table.put_item(Item={"PK": "STOCK#NOLATEST", "SK": "TRACKING", "symbol": "NOLATEST",
                                  "tracking_status": "MANUAL", "last_updated": "2026-11-22T10:00:00Z"})
    got = {s["symbol"]: s for s in enrichment.load_tracked_symbols(dynamodb_table)}
    assert set(got) == {"MAN"}                      # a mark with no LATEST row has nothing to refresh
    assert got["MAN"]["period_end"] == "2026-09-30" and got["MAN"]["eps"] == 2.0 and got["MAN"]["revenue_growth_yoy"] == 0.3


def test_a_manual_mark_under_a_latest_row_is_loaded_once(dynamodb_table):
    _latest(dynamodb_table, "MAN", "MANUAL")
    dynamodb_table.put_item(Item={"PK": "STOCK#MAN", "SK": "TRACKING", "symbol": "MAN", "tracking_status": "MANUAL",
                                  "last_updated": "2026-11-22T10:00:00Z"})
    assert [s["symbol"] for s in enrichment.load_tracked_symbols(dynamodb_table)] == ["MAN"]


@pytest.fixture
def step3(dynamodb_table, monkeypatch):
    monkeypatch.setitem(sys.modules, "pipeline_io", types.SimpleNamespace(
        read_pipeline_input=lambda e: e, write_pipeline_output=lambda r, step_name: r))
    monkeypatch.delenv("RAW_DATA_BUCKET", raising=False)
    monkeypatch.setattr(enrichment, "get_polygon_key", lambda: "p")
    monkeypatch.setattr(enrichment, "get_fmp_key", lambda: "k")
    monkeypatch.setattr(enrichment, "get_last_trading_day", lambda key=None: "2026-11-20")
    monkeypatch.setattr(enrichment, "fetch_all_prices", lambda key, day: {"CND": 50.0, "TRK": 50.0, "GRC": 50.0})
    monkeypatch.setattr(enrichment, "new_york_date", lambda now=None: TODAY)
    monkeypatch.setattr(enrichment, "fetch_fmp_profile", lambda s, k: {"companyName": s, "price": 50.0, "marketCap": 2e9})
    monkeypatch.setattr(enrichment, "fetch_fmp_ratios", lambda s, k: {
        "freeCashFlowPerShareTTM": 5.0, "revenuePerShareTTM": 20.0, "debtToEquityRatioTTM": 0.3,
        "quickRatioTTM": 2.0, "operatingProfitMarginTTM": 0.2})
    monkeypatch.setattr(enrichment, "fetch_fmp_growth", lambda s, k: {})
    monkeypatch.setattr(enrichment, "fetch_fmp_estimates", lambda s, k: [
        {"date": "2025-12-31", "epsAvg": 2.0, "numAnalystsEps": 3, "revenueAvg": 100.0, "numAnalystsRevenue": 3},
        {"date": "2026-12-31", "epsAvg": 2.5, "numAnalystsEps": 3, "revenueAvg": 110.0, "numAnalystsRevenue": 3},
        {"date": "2028-12-31", "epsAvg": 3.0, "numAnalystsEps": 3, "revenueAvg": 125.0, "numAnalystsRevenue": 3}])
    monkeypatch.setattr(enrichment, "fetch_fmp_targets", lambda s, k, n, t: {})
    monkeypatch.setattr(enrichment, "fetch_fmp_grades", lambda s, k, t: {})
    _latest(dynamodb_table, "TRK", "ACTIVE")
    _latest(dynamodb_table, "GRC", "GRACE")
    return types.SimpleNamespace(table=dynamodb_table, monkeypatch=monkeypatch)


def _step3_input():
    return {"passing_stocks": [{"symbol": "CND", "eps": 2.0, "fcf_per_share": 5.0, "company_name": "CND",
                                "revenue_growth_yoy": 0.1, "eps_growth_yoy": 0.1, "period_end": "2026-09-30"}]}


@pytest.mark.regression
def test_step3_hands_refreshed_tracked_stocks_to_step4_with_fresh_inputs(step3):
    out = enrichment.handler(_step3_input(), None)
    tracked = {s["symbol"]: s for s in out["tracked_stocks"]}
    assert set(tracked) == {"TRK", "GRC"}                          # old code: no tracked_stocks key
    assert [s["symbol"] for s in out["enriched_stocks"]] == ["CND"]   # candidates unchanged
    trk = tracked["TRK"]
    assert trk["debt_to_equity"] == 0.3 and trk["quick_ratio"] == 2.0 and trk["operating_margin"] == 0.2
    assert trk["est_lt_revenue_growth"] is not None and trk["pe_ratio"] == 25.0
    assert trk["period_end"] == "2026-09-30" and trk["revenue_growth_yoy"] == 0.3
    assert out["metadata"]["tracked_unrefreshed"] == []


@pytest.mark.regression
def test_step3_names_the_tracked_stocks_it_could_not_refresh(step3):
    step3.monkeypatch.setattr(enrichment, "TRACKED_BUDGET_S", 0)      # no tracked stock may start
    out = enrichment.handler(_step3_input(), None)
    assert out["metadata"]["tracked_unrefreshed"] == ["GRC", "TRK"]
    # they are still handed over, with only the EDGAR inputs: Step 4 gives them no score
    rows = screener.screen_tracked_stocks(out["tracked_stocks"], FILTERS, TODAY)
    assert all(r["fundamental_score"] is None for r in rows)


def test_step3_names_a_tracked_stock_whose_fmp_calls_partly_failed(step3):
    step3.monkeypatch.setattr(enrichment, "fetch_fmp_ratios",
                              lambda s, k: (enrichment._note_failure(), {})[1] if s == "GRC" else {
                                  "debtToEquityRatioTTM": 0.3, "quickRatioTTM": 2.0, "operatingProfitMarginTTM": 0.2,
                                  "freeCashFlowPerShareTTM": 5.0, "revenuePerShareTTM": 20.0})
    out = enrichment.handler(_step3_input(), None)
    assert out["metadata"]["tracked_unrefreshed"] == ["GRC"]


@pytest.mark.integration
def test_step3_to_step4_gives_every_tracked_stock_a_score_or_none(step3, monkeypatch):
    monkeypatch.setitem(sys.modules, "pipeline_io", types.SimpleNamespace(
        read_pipeline_input=lambda e: e, write_pipeline_output=lambda r, step_name: r))
    monkeypatch.setattr(screener, "new_york_date", lambda now=None: TODAY)
    out3 = enrichment.handler(_step3_input(), None)
    out4 = screener.handler({"enriched_stocks": out3["enriched_stocks"], "tracked_stocks": out3["tracked_stocks"]}, None)
    rows = {r["symbol"]: r for r in out4["tracked_screened"]}
    assert set(rows) == {"TRK", "GRC"}
    assert all(isinstance(r["fundamental_score"], float) for r in rows.values())
    assert all(r["fundamental_score_as_of"] == TODAY for r in rows.values())


# ---------- Step 5: the score reaches Step 7 on each tracked stock ----------
import test_news_fetcher_budget as nb  # noqa: E402
from test_news_fetcher_budget import env  # noqa: E402,F401  (fixture)


@pytest.mark.regression
def test_step5_copies_todays_score_onto_tracked_stocks_and_includes_manual(env):
    t = env.table
    for sym, status in (("TRK", "ACTIVE"), ("GRC", "GRACE"), ("MAN", "MANUAL"), ("GAP", "GRACE")):
        t.put_item(Item={"PK": f"STOCK#{sym}", "SK": "LATEST", "symbol": sym, "tracking_status": status,
                         "last_updated": "2026-11-19T22:00:00Z", "company_name": sym + " Inc",
                         "fundamental_score": Decimal("99"), "fundamental_score_as_of": "2026-11-10"})
    t.put_item(Item={"PK": "STOCK#MARK", "SK": "LATEST", "symbol": "MARK", "tracking_status": "ACTIVE",
                     "last_updated": "2026-11-19T22:00:00Z", "company_name": "Mark Inc"})
    t.put_item(Item={"PK": "STOCK#MARK", "SK": "TRACKING", "symbol": "MARK", "tracking_status": "MANUAL",
                     "last_updated": "2026-11-22T10:00:00Z"})
    nb._install_http(env)
    nb._fmp(env, {})
    out = nb.fh.handler({
        "passing_stocks": [],
        "tracked_screened": [
            {"symbol": "TRK", "fundamental_score": 61.5, "fundamental_score_as_of": TODAY},
            {"symbol": "GRC", "fundamental_score": 40.0, "fundamental_score_as_of": TODAY},
            {"symbol": "GAP", "fundamental_score": None, "fundamental_score_as_of": TODAY}],
        "all_screened": [{"symbol": "MAN", "fundamental_score": 33.0, "fundamental_score_as_of": TODAY}]},
        nb.Ctx(env.clock))
    got = {s["symbol"]: s for s in out["stocks_with_news"]}
    assert set(got) == {"TRK", "GRC", "MAN", "GAP", "MARK"}
    assert got["TRK"]["fundamental_score"] == 61.5 and got["TRK"]["fundamental_score_as_of"] == TODAY
    assert got["MAN"]["fundamental_score"] == 33.0
    assert got["GAP"]["fundamental_score"] is None            # not the 99 stored on LATEST
    assert got["MARK"]["fundamental_score"] is None           # Step 4 gave it no row: no score


# ---------- Step 7: no carry, investability not computable ----------
def _stock(**over):
    stock = {"symbol": "K", "fundamental_score": 60.0,
             "sentiment": {"sentiment_score": 0.0, "confidence": 0.0}, "competition": {"competition_score": 3}}
    stock.update(over)
    return stock


@pytest.mark.regression
def test_investability_is_none_when_the_fundamental_score_is_none():
    out = sc.calculate_investability_score(_stock(fundamental_score=None), [], TODAY)
    assert out["investability_score"] is None
    assert out["score_breakdown"] == {"not_computable": "fundamental_score"}


@pytest.mark.regression
def test_a_missing_score_key_is_not_a_zero_fundamental_score():
    stock = _stock()
    del stock["fundamental_score"]
    assert sc.calculate_investability_score(stock, [], TODAY)["investability_score"] is None   # old code: 25.0


def test_a_real_zero_fundamental_score_is_still_scored():
    out = sc.calculate_investability_score(_stock(fundamental_score=0.0), [], TODAY)
    assert out["investability_score"] == pytest.approx(0.25 * 50 + 0.15 * 50)


def test_investability_with_a_score_is_unchanged():
    out = sc.calculate_investability_score(_stock(fundamental_score=60.0), [], TODAY)
    assert out["investability_score"] == pytest.approx(0.6 * 60 + 0.25 * 50 + 0.15 * 50)


def test_the_risk_ledger_is_still_kept_when_the_score_is_not_computable():
    stock = _stock(fundamental_score=None)
    stock["sentiment"] = {"sentiment_score": -0.5, "confidence": 0.8, "risk_flags": ["lawsuit"],
                          "risk_flags_with_dates": [{"flag": "lawsuit", "latest_article_date": "2026-11-20"}]}
    out = sc.calculate_investability_score(stock, [], TODAY)
    assert [f["flag"] for f in out["risk_ledger"]] == ["lawsuit"]


@pytest.fixture
def ddb(dynamodb_table, monkeypatch):
    monkeypatch.setattr(sc, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    monkeypatch.setenv("DATA_TABLE_NAME", "stock-screener-data")
    return dynamodb_table


@pytest.mark.regression
@pytest.mark.integration
def test_a_stored_score_never_comes_back_through_step7(ddb):
    """Yesterday's LATEST has fundamental_score 61 and investability 70. Today Step 4 gave the stock no
    score: after Step 7 persists, LATEST has neither (the whole item is rewritten), not 61 and not 0."""
    ddb.put_item(Item={"PK": "STOCK#K", "SK": "LATEST", "symbol": "K", "tracking_status": "GRACE",
                       "fundamental_score": Decimal("61"), "fundamental_score_as_of": "2026-11-21",
                       "investability_score": Decimal("70"), "company_description": "Makes widgets"})
    stock = {"symbol": "K", "sentiment": {"sentiment_score": 0.0, "confidence": 0.0}, "competition": {"competition_score": 3}}
    sc.backfill_from_latest([stock], TODAY)
    assert stock.get("fundamental_score") is None and stock["company_description"] == "Makes widgets"
    scored = sc.calculate_investability_score(stock, [], TODAY)
    sc.persist_to_dynamodb([scored], TODAY)
    item = ddb.get_item(Key={"PK": "STOCK#K", "SK": "LATEST"})["Item"]
    assert "fundamental_score" not in item and "investability_score" not in item
    assert item["company_description"] == "Makes widgets" and item["tracking_status"] == "GRACE"
    snap = ddb.get_item(Key={"PK": "STOCK#K", "SK": f"SCORE#{TODAY}"})["Item"]
    assert "investability_score" not in snap          # the history shows a gap, not a number


@pytest.mark.integration
def test_a_score_computed_today_is_stored_with_todays_date(ddb):
    stock = _stock(passes_screen=True, fundamental_score_as_of=TODAY)
    scored = sc.calculate_investability_score(stock, [], TODAY)
    sc.persist_to_dynamodb([scored], TODAY)
    item = ddb.get_item(Key={"PK": "STOCK#K", "SK": "LATEST"})["Item"]
    assert item["fundamental_score"] == 60 and item["fundamental_score_as_of"] == TODAY
    assert item["investability_score"] == Decimal("56.0")


def _gate_item(**over):
    d = {"symbol": "HLIO", "passes_screen": True, "fundamental_score": 70.0, "price_date": "2026-11-20",
         "period_end": "2026-09-30", "eps_ttm": 2.0, "estimates_as_of": "2026-11-13", "eps_ntm": 2.2,
         "est_lt_growth": 0.1, "est_lt_revenue_growth": 0.1, "forward_pe": 12.0, "peg_ratio": 0.5,
         "company_description": "x", "sentiment": {"sentiment_score": 0.0, "confidence": 0.0}, "competition": {}}
    d.update(over)
    return d


@pytest.mark.regression
def test_step7_stale_hard_input_makes_the_score_and_investability_none(monkeypatch):
    for var in ("DATA_TABLE_NAME", "RAW_DATA_BUCKET"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(sc, "eastern_today", lambda: TODAY)
    monkeypatch.setattr(sc, "enrich_with_sic_industry", lambda stocks: None)
    out = sc.handler({"stocks_with_sentiment": [_gate_item()]}, None)
    scored = out["scored_stocks"][0]
    assert scored["stale_failed"] == ["estimates"]
    assert scored["fundamental_score"] is None and scored["investability_score"] is None
    assert out["metadata"]["not_computable"] == ["HLIO"] and out["summary"]["low_investability"] == []


def test_step7_ranks_a_not_computable_stock_last_and_in_no_category(monkeypatch):
    for var in ("DATA_TABLE_NAME", "RAW_DATA_BUCKET"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(sc, "eastern_today", lambda: TODAY)
    monkeypatch.setattr(sc, "enrich_with_sic_industry", lambda stocks: None)
    fresh = _gate_item(symbol="OK", estimates_as_of="2026-11-20")
    out = sc.handler({"stocks_with_sentiment": [_gate_item(), fresh]}, None)
    assert [s["symbol"] for s in out["scored_stocks"]] == ["OK", "HLIO"]
    assert out["scored_stocks"][0]["investability_score"] is not None
    assert out["metadata"]["not_computable_count"] == 1


# ---------- Step 8: no crash and no alert on a None investability ----------
@pytest.mark.regression
def test_new_passer_alert_with_no_investability_does_not_crash():
    stock = {"symbol": "K", "company_name": "K Inc", "passes_screen": True, "investability_score": None}
    found, updates = alerts.check_tracking_changes([stock], {}, TODAY)
    assert found[0]["type"] == "new_passing" and "not computable" in found[0]["message"]    # old code: TypeError
    assert updates[0]["status"] == "ACTIVE"


@pytest.mark.regression
def test_low_investability_alert_skips_a_none_score():
    stocks = [{"symbol": "A", "passes_screen": True, "investability_score": None},
              {"symbol": "B", "passes_screen": True, "investability_score": 30.0}]
    assert [a["symbol"] for a in alerts.check_low_investability_alerts(stocks)] == ["B"]     # old code: TypeError


# ---------- API ----------
@pytest.mark.regression
def test_api_returns_null_scores_and_a_flag_when_step7_stored_none():
    stock = {"symbol": "K"}
    api.attach_score_status(stock)
    assert stock["investability_score"] is None and stock["fundamental_score"] is None
    assert stock["score_not_computable"] is True
    ok = {"symbol": "K", "investability_score": 71.0, "fundamental_score": 60.0}
    api.attach_score_status(ok)
    assert ok["score_not_computable"] is False and ok["investability_score"] == 71.0


@pytest.mark.regression
def test_api_list_sorts_a_not_computable_stock_last(dynamodb_table, monkeypatch):
    import json
    monkeypatch.setattr(api, "get_table", lambda: dynamodb_table)
    for sym, score in (("LOW", Decimal("5")), ("HIGH", Decimal("80")), ("NONE", None)):
        item = {"PK": f"STOCK#{sym}", "SK": "LATEST", "symbol": sym, "tracking_status": "ACTIVE",
                "last_updated": "2026-11-20T22:00:00Z"}
        if score is not None:
            item["investability_score"] = score
        dynamodb_table.put_item(Item=item)
    body = json.loads(api.get_stocks()["body"])
    assert [s["symbol"] for s in body["stocks"]] == ["HIGH", "LOW", "NONE"]
    assert body["stocks"][2]["score_not_computable"] is True and body["stocks"][2]["investability_score"] is None


# ---------- freshness registry ----------
def test_fundamental_score_is_no_longer_a_freshness_element_or_carried_group():
    import freshness
    assert "fundamental_score" not in freshness.ELEMENTS and "fundamental_score" not in freshness.CARRY_EXEMPT
    assert not hasattr(freshness, "FUNDAMENTAL_SCORE_MAX_AGE_DAYS")
    assert "fundamental_score" not in sc.BACKFILL_PROJECTION
