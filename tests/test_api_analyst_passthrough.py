"""
Step 7 -> DynamoDB -> API: the analyst / revision / price-basis fields the UI reads must
come back from /stocks and /stocks/{ticker} unchanged (floats, not Decimals).
"""
import json

import boto3
import pytest

from conftest import load_handler

sc = load_handler("score-calculator")
api = load_handler("api")

FIELDS = {
    "analyst_recommendation": 2.0,
    "analyst_firm_count": 4,
    "analyst_grades": [{"firm": "Baird", "grade": "Neutral", "score": 3, "date": "2026-11-06"}],
    "analyst_actions": [{"firm": "Baird", "from": "Outperform", "to": "Neutral", "action": "downgrade", "date": "2026-11-06"}],
    "analyst_target_price": 77.5,
    "analyst_target_count": 2,
    "analyst_targets": [{"firm": "JPM", "target": 90.0, "date": "2026-11-05"}],
    "analyst_target_changes": [{"firm": "Baird", "from_target": 85.0, "to_target": 65.0, "pct": -23.53, "date": "2026-11-06"}],
    "estimate_thin": ["est_lt_revenue_growth"],
    "eps_revision": {"fy1_7d": -1.96, "fy2_7d": None, "fy1_30d": 3.2, "fy2_30d": 1.0,
                     "base_7d_date": "2026-11-10", "base_30d_date": "2026-10-20", "new_cut": False},
    "eps_ttm": 1.855, "eps_ntm": 3.381, "eps_ntm_basis": "blend",
    "valuation_price": 44.35, "valuation_as_of": "2026-11-19",
    "eps_growth_basis": "ttm_edgar", "revenue_growth_basis": "fy:2025-12-31",
    "eps_growth_fy": 0.12, "revenue_growth_fy": 0.05, "growth_fy_period": "2025-12-31",
    "calc_version": 2,
}


@pytest.fixture
def env(dynamodb_table, monkeypatch):
    monkeypatch.setattr(sc, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    monkeypatch.setenv("DATA_TABLE_NAME", "stock-screener-data")
    monkeypatch.setattr(api, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    monkeypatch.setattr(api, "TABLE_NAME", "stock-screener-data")
    return dynamodb_table


def _stock():
    return {"symbol": "HLIO", "passes_screen": True, "price": 44.35, "price_as_of": "2026-11-19",
            "sentiment": {"sentiment_score": 0.7, "confidence": 0.8, "scored_count": 2, "article_count": 6,
                          "risk_flags": []}, "articles": [], **FIELDS}


@pytest.mark.integration
def test_stocks_and_detail_return_analyst_fields_untouched(env):
    sc.persist_to_dynamodb([_stock()], "2026-11-20")
    detail = json.loads(api.get_stock_detail("HLIO")["body"])["stock"]
    listed = [s for s in json.loads(api.get_stocks()["body"])["stocks"] if s["symbol"] == "HLIO"]
    assert len(listed) == 1
    for stock in (detail, listed[0]):
        for key, value in FIELDS.items():
            assert stock[key] == value, key
