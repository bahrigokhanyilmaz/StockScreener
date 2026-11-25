"""
Round 4, item 6: the first run after the as-of rollout.

LATEST rows written before round 3 have none of the as-of dates (fmp_ratios_as_of, fmp_profile_as_of,
estimates_as_of, grades_as_of, targets_as_of, screen_price_as_of, pe_industry_as_of). The carry rules
copy a group only with a fresh stored as-of, so a legacy row is never a source (no inferred dates).
Safe first run: Step 3 refreshes every tracked stock, which stamps every group with today's date from
the fetch itself; a stock Step 3 could not refresh is listed in `tracked_unrefreshed` and its groups
are None (Missing Data = FAIL), not stale values; the audit labels the legacy rows.
"""
import json
from decimal import Decimal

import boto3
import pytest
from moto import mock_aws  # noqa: F401  (the dynamodb_table fixture runs inside mock_aws)

from conftest import load_handler  # noqa: E402
# The same handler module objects the shared `step3` fixture patches
from test_fundamental_score_policy import (  # noqa: F401  (step3 is a fixture)
    TODAY, _latest, _step3_input, enrichment, sc, step3,
)

AS_OF_FIELDS = ("fmp_ratios_as_of", "fmp_profile_as_of", "estimates_as_of", "grades_as_of", "targets_as_of",
                "screen_price_as_of")


def _legacy(table, symbol="TRK"):
    """A LATEST row as stored before the as-of dates existed: values, no dates, no calc_version."""
    table.put_item(Item={"PK": f"STOCK#{symbol}", "SK": "LATEST", "symbol": symbol, "tracking_status": "ACTIVE",
                         "last_updated": "2026-11-19T22:00:00Z", "sic_industry": "Software", "eps_ttm": 2, "fcf_per_share_fmp": 5,
                         "revenue_per_share_fmp": 20, "debt_to_equity": Decimal("0.4"), "est_lt_growth": Decimal("0.1"),
                         "analyst_recommendation": 2, "analyst_target_price": 60, "pe_industry_median": 20})


@pytest.mark.regression
def test_a_legacy_row_is_not_a_carry_source_even_one_day_after_the_fetch(dynamodb_table, monkeypatch):
    """No as-of date: nothing is carried and no date is inferred from last_updated."""
    monkeypatch.setattr(sc, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    _legacy(dynamodb_table)
    stock = {"symbol": "TRK"}
    sc._carry_forward_enrichment(dynamodb_table, [stock], TODAY)
    for field in ("fcf_per_share_fmp", "debt_to_equity", "est_lt_growth", "analyst_recommendation",
                  "analyst_target_price", "pe_industry_median", "eps_ttm", "estimates"):
        assert stock.get(field) is None, field
    assert not any(stock.get(f) for f in AS_OF_FIELDS)


@pytest.mark.regression
def test_step3_stamps_every_as_of_on_a_legacy_row_so_nothing_is_lost_on_the_first_run(step3):
    """The Monday-run scenario: legacy LATEST rows, Step 3 refreshes both tracked stocks."""
    _legacy(step3.table, "TRK")
    enrichment.handler(_step3_input(), None)
    for symbol in ("TRK", "GRC"):
        item = step3.table.get_item(Key={"PK": f"STOCK#{symbol}", "SK": "LATEST"})["Item"]
        for field in AS_OF_FIELDS:
            assert item[field] == TODAY, (symbol, field)
        assert item["fcf_per_share_fmp"] == 5 and item["est_lt_revenue_growth"] > 0


@pytest.mark.regression
def test_tracked_stocks_that_fail_the_prescreen_get_todays_edgar_inputs_and_industry_median(step3, monkeypatch):
    from datetime import datetime, timezone
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    bucket = "first-run-bucket"
    monkeypatch.setenv("RAW_DATA_BUCKET", bucket)
    universe = [{"symbol": f"U{i}", "eps": 1.0, "revenue_per_share": 50.0} for i in range(5)]
    # TRK is in today's Step 1 output (with its quarter end); GRC is not, and its legacy LATEST row has none
    universe.append({"symbol": "TRK", "eps": 2.0, "period_end": "2026-09-30", "revenue_growth_yoy": 0.3,
                     "debt_to_equity": 0.4, "company_name": "TRK Inc"})
    _legacy(step3.table, "TRK")
    _legacy(step3.table, "GRC")
    imap = {s["symbol"]: {"sic": "7372", "industry": "Software"} for s in universe}
    imap.update({s: {"sic": "7372", "industry": "Software"} for s in ("CND", "TRK", "GRC")})
    prices = {f"U{i}": float(p) for i, p in enumerate([10, 12, 14, 16, 18])}        # P/E 10..18 and TRK 25, median 16
    prices.update({"CND": 50.0, "TRK": 50.0, "GRC": 50.0})
    monkeypatch.setattr(enrichment, "fetch_all_prices", lambda key, d: prices)
    s3 = boto3.client("s3", region_name="us-east-2")
    s3.create_bucket(Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": "us-east-2"})
    s3.put_object(Bucket=bucket, Key="reference/ticker_industry_map.json", Body=json.dumps(imap))
    s3.put_object(Bucket=bucket, Key=f"pipeline/{day}/step1_fundamentals_000000.json", Body=json.dumps({"stocks": universe}))
    s3.put_object(Bucket=bucket, Key="reference/foreign_filer_fundamentals.json", Body=json.dumps({}))
    out = enrichment.handler(_step3_input(), None)
    trk = {s["symbol"]: s for s in out["tracked_stocks"]}["TRK"]
    assert trk["_pe_industry_median"] == 16 and trk["pe_industry_median"] == 16
    assert trk["pe_industry_as_of"] == "2026-11-20"
    assert trk["period_end"] == "2026-09-30" and trk["eps"] == 2.0 and trk["tracking_status"] == "ACTIVE"
    grc = {s["symbol"]: s for s in out["tracked_stocks"]}["GRC"]
    assert grc.get("period_end") is None            # legacy row, not in Step 1: no date is invented
    item = step3.table.get_item(Key={"PK": "STOCK#TRK", "SK": "LATEST"})["Item"]
    assert item["pe_industry_median"] == 16 and item["pe_industry_as_of"] == "2026-11-20"
    assert item["period_end"] == "2026-09-30"
    screener = load_handler("stock-screener")
    rows = {r["symbol"]: r for r in screener.screen_tracked_stocks(out["tracked_stocks"], screener.load_default_filters(), TODAY)}
    assert isinstance(rows["TRK"]["fundamental_score"], float)       # scored on its first run
    assert rows["GRC"]["fundamental_score"] is None and rows["GRC"]["stale_inputs"]     # not scored: no quarter end


@pytest.mark.regression
def test_a_group_the_refresh_could_not_fetch_is_none_not_a_stale_value(step3):
    """FMP ratios failed for GRC: its stored (undated) ratios are not kept as current; the stock is listed."""
    _legacy(step3.table, "GRC")
    step3.monkeypatch.setattr(
        enrichment, "fetch_fmp_ratios",
        lambda s, k: (enrichment._note_failure(), {})[1] if s == "GRC" else {"debtToEquityRatioTTM": 0.3})
    out = enrichment.handler(_step3_input(), None)
    grc = {s["symbol"]: s for s in out["tracked_stocks"]}["GRC"]
    assert grc.get("fcf_per_share_fmp") is None and grc.get("debt_to_equity") is None
    assert "fmp_ratios_as_of" not in grc
    assert out["metadata"]["tracked_unrefreshed"] == ["GRC"]


@pytest.mark.unit
def test_step3_refreshed_stock_keeps_todays_as_of_through_step7_carry(dynamodb_table, monkeypatch):
    """A stock whose groups all have values today is not topped up from LATEST (no mixed dates)."""
    monkeypatch.setattr(sc, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    dynamodb_table.put_item(Item={"PK": "STOCK#K", "SK": "LATEST", "symbol": "K", "fmp_ratios_as_of": "2026-11-21",
                                  "fcf_per_share_fmp": 9, "revenue_per_share_fmp": 30})
    stock = {"symbol": "K", "fcf_per_share_fmp": 5.0, "revenue_per_share_fmp": 20.0, "fmp_ratios_as_of": TODAY,
             "eps_ttm": 2.0, "period_end": "2026-09-30", "shares_implied": 1e7, "fmp_profile_as_of": TODAY,
             "eps_ntm": 2.2, "estimates_as_of": TODAY, "analyst_recommendation": 2.0, "grades_as_of": TODAY,
             "analyst_target_price": 60.0, "targets_as_of": TODAY, "pe_industry_median": 20.0,
             "pe_industry_as_of": TODAY, "screen_price": 50.0, "screen_price_as_of": TODAY,
             "eps_growth_fy": 0.1, "growth_fy_period": "2025-12-31"}
    before = dict(stock)
    sc._carry_forward_enrichment(dynamodb_table, [stock], TODAY)
    assert stock == before
