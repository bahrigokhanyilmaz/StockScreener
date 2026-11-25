"""
Regression (review finding 5): the P/E threshold the pipeline screens on is the industry
MEDIAN (50th percentile), but it was stored and labelled as `pe_industry_q1` / "lower
quartile". The field is now `pe_industry_median`. Legacy LATEST items that still carry the
old name must keep working until Step 7 rewrites them.
"""
import json

import boto3
import pytest
from moto import mock_aws

from conftest import load_handler

enrichment = load_handler("enrichment")
screener = load_handler("stock-screener")
sc = load_handler("score-calculator")

BUCKET = "test-raw-bucket"


@pytest.mark.regression
def test_local_prefilter_tags_stocks_with_the_industry_median_not_q1(aws_env, monkeypatch):
    from datetime import datetime, timezone
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    monkeypatch.setenv("RAW_DATA_BUCKET", BUCKET)
    universe = [{"symbol": f"S{i}", "eps": 1.0, "revenue_per_share": 50.0} for i in range(5)]
    prices = {f"S{i}": float(p) for i, p in enumerate([10, 12, 14, 16, 18])}   # P/E 10..18
    imap = {f"S{i}": {"sic": "3663", "industry": "Radio Equipment"} for i in range(5)}
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-2")
        s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "us-east-2"})
        s3.put_object(Bucket=BUCKET, Key="reference/ticker_industry_map.json", Body=json.dumps(imap))
        s3.put_object(Bucket=BUCKET, Key=f"pipeline/{today}/step1_fundamentals_000000.json",
                      Body=json.dumps({"stocks": universe}))
        stocks = [{"symbol": "S0", "eps": 1.0, "revenue_per_share": 50.0}]
        _, enriched, medians, q1s, _ = enrichment.local_prefilter(stocks, prices)
    assert medians["Radio Equipment"] == 14 and q1s["Radio Equipment"] == 12   # they differ here
    tagged = enriched[0]
    assert tagged["pe_industry_median"] == 14
    assert tagged["_pe_industry_median"] == 14
    assert "pe_industry_q1" not in tagged and "_pe_industry_q1" not in tagged


@pytest.mark.regression
def test_screen_stock_uses_the_median_threshold():
    flt = {"pe_ratio": {"type": "max", "default": 50, "data_format": "ratio"}}
    stock = {"pe_ratio": 13.0, "_pe_industry_median": 14.0}
    res = screener.screen_stock(stock, flt)["filter_results"]["pe_ratio"]
    assert res["passes"] is True and res["threshold"] == 14.0
    stock["pe_ratio"] = 15.0
    assert screener.screen_stock(stock, flt)["filter_results"]["pe_ratio"]["passes"] is False


@pytest.mark.regression
def test_stored_field_names_use_median_everywhere():
    assert "pe_industry_median" in enrichment.ENRICHED_LATEST_FIELDS
    assert "pe_industry_median" in sc.CARRIED_LATEST_FIELDS
    assert "pe_industry_q1" not in enrichment.ENRICHED_LATEST_FIELDS
    assert "pe_industry_q1" not in sc.CARRIED_LATEST_FIELDS


@pytest.mark.regression
def test_legacy_latest_with_old_field_name_is_read_as_median(dynamodb_table, monkeypatch):
    from decimal import Decimal
    monkeypatch.setattr(sc, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    monkeypatch.setenv("DATA_TABLE_NAME", "stock-screener-data")
    dynamodb_table.put_item(Item={"PK": "STOCK#OLD", "SK": "LATEST", "fundamental_score": Decimal("55"),
                                  "pe_industry_q1": Decimal("30"),
                                  "pe_industry_as_of": "2026-11-20"})
    stock = {"symbol": "OLD"}
    sc.backfill_from_latest([stock], "2026-11-20")
    assert stock["pe_industry_median"] == 30
    assert "pe_industry_q1" not in stock
    # carry-forward path (stock already has a fundamental_score, so no backfill)
    carried = {"symbol": "OLD", "fundamental_score": 70.0}
    sc.backfill_from_latest([carried], "2026-11-20")
    assert carried["pe_industry_median"] == 30 and "pe_industry_q1" not in carried
