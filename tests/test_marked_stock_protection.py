"""
A stock the user marks (star, mark_price on its TRACKING row) is protected from deletion until the user unmarks it
(unmark archives it as a TRACK_HIST# record). Production bug, TCMD 2026-12-22: marked 2026-10-01, passed the screen
until 2026-11-20, then sat in GRACE (grace_start 2026-11-23, 29 of 30 days). Step 7 rewrote its status to GRACE every
run (it never looked at the mark) and the expiry deleted TRACKING, LATEST, ARTICLES and PRICE_HISTORY on day 30,
losing the mark and its history without a TRACK_HIST# record. Only portfolio positions were protected.
"""
from decimal import Decimal
import boto3
import pytest
from conftest import load_handler
score_calc = load_handler("score-calculator")
alert_checker = load_handler("alert-checker")
TODAY = "2026-12-23"
def _seed(table, symbol, status, marked, grace_start=None):
    tracking = {"PK": f"STOCK#{symbol}", "SK": "TRACKING", "symbol": symbol, "tracking_status": status,
                "first_tracked": "2026-10-01", "last_passed": "2026-11-20", "last_updated": "2026-12-22T22:28:47+00:00"}
    if grace_start:
        tracking["grace_start"] = grace_start
    if marked:
        tracking.update({"mark_price": Decimal("21.71"), "mark_date": "2026-10-01"})
    table.put_item(Item=tracking)
    table.put_item(Item={"PK": f"STOCK#{symbol}", "SK": "LATEST", "symbol": symbol, "tracking_status": status,
                         "passes_screen": False, "last_updated": "2026-12-22T22:28:36+00:00"})
    table.put_item(Item={"PK": f"STOCK#{symbol}", "SK": "ARTICLES", "articles": []})
    table.put_item(Item={"PK": f"PRICE_HISTORY#{symbol}", "SK": "DAILY", "bars": []})
def _tracking(table, symbol):
    return table.get_item(Key={"PK": f"STOCK#{symbol}", "SK": "TRACKING"}).get("Item")
def _exists(table, pk, sk):
    return table.get_item(Key={"PK": pk, "SK": sk}).get("Item") is not None
def _step7(table, monkeypatch, symbol, passes):
    monkeypatch.setattr(score_calc, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    scored = [{"symbol": symbol, "passes_screen": passes, "price": 20.0, "fundamental_score": 50 if passes else None,
               "investability_score": 50 if passes else None, "sentiment": {"sentiment_score": 0.0, "confidence": 0.0},
               "competition": {"competition_score": 3, "hhi_score": 3}, "risk_ledger": []}]
    score_calc.persist_to_dynamodb(scored, TODAY)
# ---- Step 7: status written every run ----
@pytest.mark.regression
def test_step7_failing_marked_stock_becomes_manual_with_no_removal_clock(dynamodb_table, monkeypatch):
    _seed(dynamodb_table, "TCMD", "GRACE", marked=True, grace_start="2026-11-23")
    _step7(dynamodb_table, monkeypatch, "TCMD", passes=False)
    t = _tracking(dynamodb_table, "TCMD")
    assert t["tracking_status"] == "MANUAL" and "grace_start" not in t
    assert t["mark_price"] == Decimal("21.71") and t["mark_date"] == "2026-10-01" and t["first_tracked"] == "2026-10-01"
    latest = dynamodb_table.get_item(Key={"PK": "STOCK#TCMD", "SK": "LATEST"})["Item"]
    assert latest["tracking_status"] == "MANUAL"
@pytest.mark.regression
def test_step7_failing_unmarked_stock_still_enters_grace(dynamodb_table, monkeypatch):
    _seed(dynamodb_table, "XYZ", "ACTIVE", marked=False)
    _step7(dynamodb_table, monkeypatch, "XYZ", passes=False)
    t = _tracking(dynamodb_table, "XYZ")
    assert t["tracking_status"] == "GRACE" and t["grace_start"] == TODAY
@pytest.mark.regression
def test_step7_passing_marked_stock_is_active(dynamodb_table, monkeypatch):
    _seed(dynamodb_table, "TCMD", "MANUAL", marked=True)
    _step7(dynamodb_table, monkeypatch, "TCMD", passes=True)
    t = _tracking(dynamodb_table, "TCMD")
    assert t["tracking_status"] == "ACTIVE" and t["mark_price"] == Decimal("21.71")
# ---- Step 8: transitions and deletion ----
@pytest.mark.regression
def test_step8_marked_grace_stock_past_30_days_goes_manual_not_expired():
    scored = [{"symbol": "TCMD", "passes_screen": False}]
    prev = {"TCMD": {"tracking_status": "GRACE", "grace_start": "2026-11-23", "last_passed": "2026-11-20",
                     "first_tracked": "2026-10-01", "mark_price": Decimal("21.71")}}
    _alerts, updates = alert_checker.check_tracking_changes(scored, prev, TODAY)
    assert [u["status"] for u in updates if u["symbol"] == "TCMD"] == ["MANUAL"]
@pytest.mark.regression
def test_step8_marked_active_stock_that_fails_goes_manual_not_grace():
    scored = [{"symbol": "TCMD", "passes_screen": False}]
    prev = {"TCMD": {"tracking_status": "ACTIVE", "grace_start": "", "last_passed": "2026-12-22",
                     "first_tracked": "2026-10-01", "mark_price": Decimal("21.71")}}
    _alerts, updates = alert_checker.check_tracking_changes(scored, prev, TODAY)
    assert [u["status"] for u in updates if u["symbol"] == "TCMD"] == ["MANUAL"]
@pytest.mark.regression
def test_step8_unmarked_grace_stock_past_30_days_still_expires():
    scored = [{"symbol": "X", "passes_screen": False}]
    prev = {"X": {"tracking_status": "GRACE", "grace_start": "2026-11-23", "last_passed": "", "first_tracked": "2026-10-01"}}
    _alerts, updates = alert_checker.check_tracking_changes(scored, prev, TODAY)
    assert [u["status"] for u in updates] == ["EXPIRED"]
@pytest.mark.regression
def test_expired_update_never_deletes_a_marked_stock(dynamodb_table):
    """Safety net at the single place that deletes: a mark protects whatever status or path asked for removal."""
    _seed(dynamodb_table, "TCMD", "GRACE", marked=True, grace_start="2026-11-23")
    alert_checker.update_tracking_in_dynamodb(dynamodb_table, [{"symbol": "TCMD", "status": "EXPIRED"}], TODAY)
    t = _tracking(dynamodb_table, "TCMD")
    assert t["tracking_status"] == "MANUAL" and "grace_start" not in t and t["mark_price"] == Decimal("21.71")
    for pk, sk in (("STOCK#TCMD", "LATEST"), ("STOCK#TCMD", "ARTICLES"), ("PRICE_HISTORY#TCMD", "DAILY")):
        assert _exists(dynamodb_table, pk, sk)
@pytest.mark.regression
def test_expired_update_still_deletes_an_unmarked_stock(dynamodb_table):
    _seed(dynamodb_table, "XYZ", "GRACE", marked=False, grace_start="2026-11-23")
    alert_checker.update_tracking_in_dynamodb(dynamodb_table, [{"symbol": "XYZ", "status": "EXPIRED"}], TODAY)
    assert _tracking(dynamodb_table, "XYZ") is None
    assert not _exists(dynamodb_table, "PRICE_HISTORY#XYZ", "DAILY")
@pytest.mark.regression
def test_manual_update_clears_the_grace_anchor(dynamodb_table):
    _seed(dynamodb_table, "TCMD", "GRACE", marked=True, grace_start="2026-11-23")
    alert_checker.update_tracking_in_dynamodb(
        dynamodb_table, [{"symbol": "TCMD", "status": "MANUAL", "last_passed": "2026-11-20", "first_tracked": "2026-10-01"}], TODAY)
    t = _tracking(dynamodb_table, "TCMD")
    assert t["tracking_status"] == "MANUAL" and "grace_start" not in t and t["first_tracked"] == "2026-10-01"
# ---- Step 8: stocks the pipeline did not score today ----
@pytest.mark.regression
def test_absent_marked_stocks_become_manual_and_raise_no_removal_alert(dynamodb_table):
    _seed(dynamodb_table, "TCMD", "GRACE", marked=True, grace_start="2026-11-23")
    _seed(dynamodb_table, "XYZ", "GRACE", marked=False, grace_start="2026-11-23")
    updates, alerts = alert_checker.check_absent_from_pipeline(dynamodb_table, set(), TODAY, 30)
    by_symbol = {u["symbol"]: u["status"] for u in updates}
    assert by_symbol["TCMD"] == "MANUAL" and by_symbol["XYZ"] == "EXPIRED"
    assert [a["symbol"] for a in alerts if a["type"] == "grace_expired"] == ["XYZ"]
