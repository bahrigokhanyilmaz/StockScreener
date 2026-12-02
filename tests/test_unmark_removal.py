"""
Unmarking a stock that is not ACTIVE removes it (RAMP, 2026-12-02): before, the API deleted only
TRACKING, so the LATEST row kept the stock on the dashboard and the next run (which refreshes
every GRACE stock) wrote a new TRACKING row. Closed-stint records (TRACK_HIST#) are kept.
"""
import json
from decimal import Decimal

import boto3
import pytest
from boto3.dynamodb.conditions import Key
from conftest import load_handler

api = load_handler("api")


@pytest.fixture
def table(dynamodb_table, monkeypatch):
    monkeypatch.setattr(api, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    monkeypatch.setattr(api, "TABLE_NAME", "stock-screener-data")
    return dynamodb_table


def _seed(table, sym, status):
    for item in ({"SK": "LATEST", "symbol": sym, "tracking_status": status, "price": Decimal("38.5"),
                  "price_as_of": "2026-10-30"},
                 {"SK": "TRACKING", "symbol": sym, "tracking_status": status, "mark_price": Decimal("37.75"),
                  "mark_date": "2026-09-09", "first_tracked": "2026-09-09"},
                 {"SK": "ARTICLES", "symbol": sym},
                 {"SK": "SCORE#2026-09-09", "symbol": sym},
                 {"SK": "TRACK_HIST#2026-10-01T00:00:00+00:00", "symbol": sym, "record_type": "TRACK_HIST"}):
        table.put_item(Item={"PK": f"STOCK#{sym}", **item})
    table.put_item(Item={"PK": f"PRICE_HISTORY#{sym}", "SK": "DAILY", "symbol": sym, "bars": []})


def _sks(table, sym):
    return sorted(i["SK"] for i in table.query(KeyConditionExpression=Key("PK").eq(f"STOCK#{sym}"))["Items"])


@pytest.mark.regression
def test_unmarking_a_grace_stock_removes_it_and_keeps_its_track_history(table):
    _seed(table, "RAMP", "GRACE")
    body = json.loads(api.untrack_stock("RAMP")["body"])
    assert body["removed_from_dashboard"] is True and body["change_pct"] == pytest.approx(1.99)
    sks = _sks(table, "RAMP")
    assert [s for s in sks if not s.startswith("TRACK_HIST#")] == []
    assert len([s for s in sks if s.startswith("TRACK_HIST#")]) == 2         # the earlier stint + this one
    assert "Item" not in table.get_item(Key={"PK": "PRICE_HISTORY#RAMP", "SK": "DAILY"})


@pytest.mark.unit
def test_unmarking_an_active_stock_keeps_it(table):
    _seed(table, "HLIO", "ACTIVE")
    body = json.loads(api.untrack_stock("HLIO")["body"])
    assert body["removed_from_dashboard"] is False
    assert "LATEST" in _sks(table, "HLIO") and "TRACKING" not in _sks(table, "HLIO")


@pytest.mark.unit
def test_unmarking_a_held_stock_keeps_it(table):
    _seed(table, "MU", "GRACE")
    table.put_item(Item={"PK": "PORTFOLIO#MU", "SK": "SUMMARY", "symbol": "MU"})
    assert json.loads(api.untrack_stock("MU")["body"])["removed_from_dashboard"] is False
    assert "LATEST" in _sks(table, "MU")
