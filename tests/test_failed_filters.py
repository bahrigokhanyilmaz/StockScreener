"""
The dashboard tells which metrics a not-passing (GRACE or MANUAL) stock fails.
Step 4 names the failures, Step 5 hands them to Step 7, Step 7 replaces the price-dependent
ones with its canonical-price re-check, adds stale hard inputs and stores `failed_filters`.
"""
import boto3
import pytest
from conftest import load_handler
import test_news_fetcher_budget as nb
from test_news_fetcher_budget import env  # noqa: F401  (fixture)

sc = load_handler("score-calculator")
TODAY = "2026-11-22"


def test_passing_stock_has_no_failed_filters():
    assert sc.build_failed_filters({"passes_screen": True, "step4_failed_filters": ["quick_ratio"]}) == []


def test_step4_names_are_kept_when_the_price_recheck_did_not_run():
    s = {"passes_screen": False, "step4_failed_filters": ["quick_ratio", "pe_ratio"]}
    assert sc.build_failed_filters(s) == ["quick_ratio", "pe_ratio"]


def test_price_recheck_replaces_step4_price_filters():
    # Step 4 priced P/E on the screening price (failed); the canonical close passes it, PEG fails.
    s = {"passes_screen": False, "step4_failed_filters": ["pe_ratio", "quick_ratio"], "valuation_failed": ["peg_ratio"]}
    assert sc.build_failed_filters(s) == ["quick_ratio", "peg_ratio"]


def test_stale_hard_inputs_are_named_and_duplicates_dropped():
    s = {"passes_screen": False, "step4_failed_filters": ["quick_ratio", "quick_ratio"],
         "valuation_failed": [], "stale_failed": ["fmp_ratios"]}
    assert sc.build_failed_filters(s) == ["quick_ratio", "stale:fmp_ratios"]


def test_price_stale_is_reported():
    s = {"passes_screen": False, "step4_failed_filters": [], "valuation_failed": ["price_stale"]}
    assert sc.build_failed_filters(s) == ["price_stale"]


@pytest.mark.regression
def test_step5_hands_step4_failures_to_tracked_stocks(env):  # noqa: F811
    env.table.put_item(Item={"PK": "STOCK#GRC", "SK": "LATEST", "symbol": "GRC", "tracking_status": "GRACE",
                             "last_updated": "2026-11-19T22:00:00Z", "company_name": "Grc Inc"})
    nb._install_http(env)
    nb._fmp(env, {})
    out = nb.fh.handler({
        "passing_stocks": [],
        "tracked_screened": [{"symbol": "GRC", "fundamental_score": 40.0, "fundamental_score_as_of": TODAY,
                              "filter_results": {"quick_ratio": {"passes": False}, "peg_ratio": {"passes": True},
                                                 "est_lt_growth": {"passes": None, "skipped": True}}}],
        "all_screened": []}, nb.Ctx(env.clock))
    got = {s["symbol"]: s for s in out["stocks_with_news"]}
    assert got["GRC"]["step4_failed_filters"] == ["quick_ratio"]


@pytest.mark.integration
def test_failed_filters_are_stored_on_latest_only_when_failing(dynamodb_table, monkeypatch):
    monkeypatch.setattr(sc, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    monkeypatch.setenv("DATA_TABLE_NAME", "stock-screener-data")
    base = {"price": 10.0, "price_as_of": "2026-11-20", "articles": [],
            "sentiment": {"sentiment_score": 0.0, "confidence": 0.0, "scored_count": 0, "article_count": 0, "risk_flags": []}}
    sc.persist_to_dynamodb([
        {**base, "symbol": "BAD", "passes_screen": False, "failed_filters": ["quick_ratio", "peg_ratio"]},
        {**base, "symbol": "OK", "passes_screen": True, "failed_filters": []}], "2026-11-20")
    get = lambda s: dynamodb_table.get_item(Key={"PK": f"STOCK#{s}", "SK": "LATEST"})["Item"]
    assert get("BAD")["failed_filters"] == ["quick_ratio", "peg_ratio"]
    assert "failed_filters" not in get("OK")
