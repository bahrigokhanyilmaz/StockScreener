"""
Regression: /pipeline/status counted only ACTIVE and GRACE, so the 5 MANUAL (starred)
stocks were missing from "Tracked" (68 shown, 73 stored, 2026-12).
"""
import json
import os
import boto3
import pytest
from conftest import load_handler

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
api = load_handler("api")


@pytest.fixture
def env(dynamodb_table, monkeypatch):
    monkeypatch.setattr(api, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    monkeypatch.setattr(api, "TABLE_NAME", "stock-screener-data")
    return dynamodb_table


def _put(table, symbol, status):
    table.put_item(Item={"PK": f"STOCK#{symbol}", "SK": "LATEST", "symbol": symbol,
                         "tracking_status": status, "last_updated": "2026-12-23T22:00:00Z"})


@pytest.mark.regression
def test_pipeline_status_counts_manual_in_total(env):
    for s, st in [("A", "ACTIVE"), ("B", "ACTIVE"), ("C", "GRACE"), ("D", "MANUAL"), ("E", "MANUAL")]:
        _put(env, s, st)
    body = json.loads(api.get_pipeline_status()["body"])
    assert body["active_count"] == 2
    assert body["grace_count"] == 1
    assert body["manual_count"] == 2
    assert body["total_tracked"] == 5
    assert sorted(body["manual_stocks"]) == ["D", "E"]


@pytest.mark.regression
def test_pipeline_status_follows_pagination(env, monkeypatch):
    for i in range(6):
        _put(env, f"P{i}", "ACTIVE")
    real = env.query
    def paged(**kw):
        kw["Limit"] = 2
        return real(**kw)
    monkeypatch.setattr(env, "query", paged)
    monkeypatch.setattr(api, "get_table", lambda: env)
    assert json.loads(api.get_pipeline_status()["body"])["active_count"] == 6
