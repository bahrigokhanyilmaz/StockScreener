"""
Step 7 re-prices stored valuation inputs on the canonical bar close and re-checks the
price-dependent hard filters (plan E). Also first_seen stamping for analyst events and
the persisted shape (LATEST calc_version 2, SCORE# analyst fields).
"""
import boto3
import pytest

from conftest import load_handler

sc = load_handler("score-calculator")
screener = load_handler("stock-screener")

TODAY = "2026-11-20"


def _intu(price):
    return {"symbol": "INTU", "price": price, "price_as_of": "2026-11-20", "passes_screen": True,
            "eps_ttm": 12.0, "eps_ntm": 22.98, "est_lt_growth": 0.16,
            "fcf_per_share_fmp": 20.0, "revenue_per_share_fmp": 50.0,
            "analyst_target_price": 342.59, "pe_industry_median": 40.0,
            "pe_ratio": 25.9, "forward_pe": 13.5, "target_price_upside": 0.105,
            "screen_price": 310.02}


@pytest.mark.regression
def test_intu_upside_and_forward_pe_use_canonical_price_not_t_minus_1():
    stock = _intu(270.44)          # price fell 12.8% from the 310.02 screen price
    sc.recompute_valuation_fields(stock)
    assert stock["target_price_upside"] == pytest.approx(0.2668, abs=0.0005)
    assert stock["forward_pe"] == round(270.44 / 22.98, 2)
    assert stock["pe_ratio"] == round(270.44 / 12.0, 2)
    assert stock["valuation_price"] == 270.44
    assert stock["valuation_as_of"] == "2026-11-20"


def _recorded_close(day, symbol):
    import json, os
    with open(os.path.join(os.path.dirname(__file__), "fixtures", "contracts",
                           f"polygon_grouped-daily_{day}.json")) as f:
        return next(r["c"] for r in json.load(f)["results"] if r["T"] == symbol)


@pytest.mark.regression
def test_intu_price_basis_with_recorded_polygon_grouped_daily():
    """INTU: T-1 (11-19) close 310.02 vs canonical 11-20 close 270.44, both from recorded Polygon."""
    t1, t0 = _recorded_close("2026-11-19", "INTU"), _recorded_close("2026-11-20", "INTU")
    assert (t1, t0) == (310.02, 270.44)
    stock = _intu(t0)
    stock["screen_price"] = t1
    sc.recompute_valuation_fields(stock)
    assert stock["target_price_upside"] == pytest.approx((342.59 - t0) / t0, abs=1e-4)
    assert stock["forward_pe"] == round(t0 / 22.98, 2)


@pytest.mark.regression
def test_peg_crossing_one_at_canonical_price_fails_screen():
    ok = {"symbol": "A", "price": 90.0, "price_as_of": TODAY, "passes_screen": True, "eps_ttm": 5.0,
          "eps_ntm": 10.0, "est_lt_growth": 0.10, "fcf_per_share_fmp": 10.0,
          "revenue_per_share_fmp": 30.0, "pe_industry_median": 30.0}
    sc.recompute_valuation_fields(ok)
    assert ok["peg_ratio"] == 0.9 and ok["passes_screen"] is True
    bad = {**ok, "price": 110.0, "passes_screen": True}
    sc.recompute_valuation_fields(bad)
    assert bad["peg_ratio"] == 1.1
    assert bad["passes_screen"] is False
    assert "peg_ratio" in bad["valuation_failed"]


@pytest.mark.regression
def test_failing_stock_is_written_as_grace(dynamodb_table, monkeypatch):
    monkeypatch.setattr(sc, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    stock = {"symbol": "A", "price": 110.0, "price_as_of": TODAY, "passes_screen": True, "eps_ttm": 5.0,
             "eps_ntm": 10.0, "est_lt_growth": 0.10, "fcf_per_share_fmp": 10.0,
             "revenue_per_share_fmp": 30.0, "pe_industry_median": 30.0}
    sc.recompute_valuation_fields(stock)
    sc.persist_to_dynamodb([sc.calculate_investability_score(stock, [], TODAY)], TODAY)
    assert dynamodb_table.get_item(Key={"PK": "STOCK#A", "SK": "LATEST"})["Item"]["tracking_status"] == "GRACE"
    assert dynamodb_table.get_item(Key={"PK": "STOCK#A", "SK": "TRACKING"})["Item"]["tracking_status"] == "GRACE"


@pytest.mark.unit
@pytest.mark.parametrize("price", [60.0, 90.0, 100.0, 110.0, 150.0, 400.0])
@pytest.mark.parametrize("q1", [None, 25.0])
def test_recheck_agrees_with_screen_stock(price, q1):
    stock = {"symbol": "A", "price": price, "price_as_of": TODAY, "passes_screen": True, "eps_ttm": 5.0,
             "eps_ntm": 10.0, "est_lt_growth": 0.10, "fcf_per_share_fmp": 10.0,
             "revenue_per_share_fmp": 30.0, "pe_industry_median": q1}
    sc.recompute_valuation_fields(stock)
    screen_in = {k: stock.get(k) for k in ("pe_ratio", "peg_ratio", "price_to_fcf")}
    screen_in["_pe_industry_median"] = q1
    res = screener.screen_stock(screen_in, _filters())["filter_results"]
    screener_failed = sorted(n for n in ("pe_ratio", "peg_ratio", "price_to_fcf") if not res[n]["passes"])
    assert sorted(stock.get("valuation_failed", [])) == screener_failed


def _filters():
    import json
    import os
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "shared", "config", "screener-filters.json")
    return json.load(open(path))["filters"]


@pytest.mark.unit
def test_legacy_stock_without_inputs_is_left_alone():
    stock = {"symbol": "OLD", "price": 50.0, "price_as_of": TODAY, "passes_screen": True,
             "pe_ratio": 12.0, "forward_pe": 10.0}
    sc.recompute_valuation_fields(stock)
    assert stock["pe_ratio"] == 12.0 and stock["passes_screen"] is True
    assert "valuation_price" not in stock


@pytest.mark.unit
def test_no_canonical_price_leaves_stock_untouched():
    stock = _intu(None)
    del stock["price"]
    sc.recompute_valuation_fields(stock)
    assert stock["forward_pe"] == 13.5 and "valuation_price" not in stock


def _action(firm, date, to="Neutral"):
    return {"firm": firm, "from": "Buy", "to": to, "action": "downgrade", "date": date}


def _target_chg(firm, date, to_target=65, pct=-23.5):
    return {"firm": firm, "from_target": 85, "to_target": to_target, "pct": pct, "date": date}


@pytest.mark.regression
def test_first_seen_only_when_new_vs_prior_latest(dynamodb_table, monkeypatch):
    monkeypatch.setattr(sc, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    # Prior LATEST has already seen Baird on 2026-11-18.
    dynamodb_table.put_item(Item={
        "PK": "STOCK#HLIO", "SK": "LATEST",
        "analyst_seen": {"act|Baird|2026-11-06|Neutral": "2026-11-18"}})
    stock = {"symbol": "HLIO",
             "analyst_actions": [_action("Baird", "2026-11-06"), _action("JPM", "2026-11-19")],
             "analyst_target_changes": [_target_chg("JPM", "2026-11-19")]}
    sc.stamp_first_seen(dynamodb_table, [stock], TODAY)
    by_firm = {a["firm"]: a for a in stock["analyst_actions"]}
    assert by_firm["Baird"]["first_seen"] == "2026-11-18"      # kept
    assert by_firm["JPM"]["first_seen"] == TODAY               # new
    assert stock["analyst_target_changes"][0]["first_seen"] == TODAY
    assert stock["analyst_seen"]["act|Baird|2026-11-06|Neutral"] == "2026-11-18"
    # next day: stamped values survive through the persisted analyst_seen map
    sc.persist_to_dynamodb([sc.calculate_investability_score(stock, [], TODAY)], TODAY)
    stock2 = {"symbol": "HLIO",
              "analyst_actions": [_action("Baird", "2026-11-06"), _action("JPM", "2026-11-19")],
              "analyst_target_changes": [_target_chg("JPM", "2026-11-19")]}
    sc.stamp_first_seen(dynamodb_table, [stock2], "2026-11-21")
    assert {a["firm"]: a["first_seen"] for a in stock2["analyst_actions"]}["JPM"] == TODAY
    assert stock2["analyst_target_changes"][0]["first_seen"] == TODAY


@pytest.mark.regression
def test_first_run_without_prior_seen_map_uses_event_date_not_today(dynamodb_table, monkeypatch):
    """Rollout: events already in the 90-day window must not alert as brand new."""
    monkeypatch.setattr(sc, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    dynamodb_table.put_item(Item={"PK": "STOCK#HLIO", "SK": "LATEST", "symbol": "HLIO"})
    stock = {"symbol": "HLIO", "analyst_actions": [_action("Baird", "2026-11-06")],
             "analyst_target_changes": [_target_chg("Baird", "2026-11-06")]}
    sc.stamp_first_seen(dynamodb_table, [stock], TODAY)
    assert stock["analyst_actions"][0]["first_seen"] == "2026-11-06"
    assert stock["analyst_target_changes"][0]["first_seen"] == "2026-11-06"


@pytest.mark.integration
def test_persist_writes_new_fields_and_calc_version(dynamodb_table, monkeypatch):
    monkeypatch.setattr(sc, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    stock = _intu(270.44)
    stock.update({"fundamental_score": 60.0, "sentiment": {"sentiment_score": 0.1, "confidence": 0.5},
                  "competition": {"competition_score": 3}, "analyst_recommendation": 2.39,
                  "analyst_actions": [_action("Baird", "2026-11-06")],
                  "analyst_target_changes": [_target_chg("JPM", "2026-11-19")],
                  "eps_revision": {"fy1_7d": -2.0, "new_cut": False},
                  "estimate_thin": ["forward_pe"], "grades_unmapped": ["Weird"],
                  "eps_ntm_basis": "blend", "pe_ratio_fmp": 20.0})
    sc.recompute_valuation_fields(stock)
    sc.persist_to_dynamodb([sc.calculate_investability_score(stock, [], TODAY)], TODAY)
    latest = dynamodb_table.get_item(Key={"PK": "STOCK#INTU", "SK": "LATEST"})["Item"]
    assert latest["calc_version"] == 2
    for k in ("eps_ttm", "eps_ntm", "eps_ntm_basis", "pe_ratio_fmp", "pe_industry_median", "screen_price",
              "valuation_price", "valuation_as_of", "fcf_per_share_fmp", "revenue_per_share_fmp",
              "analyst_actions", "analyst_target_changes", "estimate_thin", "grades_unmapped",
              "eps_revision"):
        assert k in latest, k
    score = dynamodb_table.get_item(Key={"PK": "STOCK#INTU", "SK": f"SCORE#{TODAY}"})["Item"]
    for k in ("analyst_recommendation", "analyst_target_price", "target_price_upside", "forward_pe",
              "analyst_actions", "analyst_target_changes", "eps_revision", "valuation_price", "estimates"):
        assert k in score, k


@pytest.mark.integration
def test_backfill_projection_covers_every_persisted_enrichment_field():
    """A stock bypassing Steps 2-4 must keep every enrichment field written to LATEST."""
    for k in sc.CARRIED_LATEST_FIELDS:
        assert k in sc.BACKFILL_PROJECTION, k
    enrich = load_handler("enrichment")
    missing = [f for f in enrich.ENRICHED_LATEST_FIELDS if f not in sc.CARRIED_LATEST_FIELDS]
    assert missing == []


@pytest.mark.integration
def test_backfilled_stock_gets_enrichment_fields_from_latest(dynamodb_table, monkeypatch):
    monkeypatch.setattr(sc, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    monkeypatch.setenv("DATA_TABLE_NAME", "stock-screener-data")
    from decimal import Decimal
    dynamodb_table.put_item(Item={
        "PK": "STOCK#G", "SK": "LATEST", "fundamental_score": Decimal("55"),
        "eps_ttm": Decimal("5"), "eps_ntm": Decimal("10"), "fcf_per_share_fmp": Decimal("10"),
        "pe_industry_median": Decimal("30"), "analyst_actions": [{"firm": "Baird", "date": "2026-11-06"}],
        "analyst_seen": {"k": "2026-11-18"}, "estimate_thin": ["forward_pe"],
        "shares_implied": Decimal("1000000"), "period_end": "2026-09-30", "estimates_as_of": "2026-11-20",
        "fmp_ratios_as_of": "2026-11-20", "grades_as_of": "2026-11-20", "pe_industry_as_of": "2026-11-20",
        "fmp_profile_as_of": "2026-11-20"})
    stock = {"symbol": "G"}
    sc.backfill_from_latest([stock], TODAY)
    assert stock["eps_ttm"] == 5 and stock["pe_industry_median"] == 30
    assert stock["analyst_actions"][0]["firm"] == "Baird"
    assert stock["estimate_thin"] == ["forward_pe"]


def _snap_item(date, fy1, n=5):
    from decimal import Decimal
    return {"PK": "STOCK#R", "SK": f"SCORE#{date}",
            "estimates": {"eps_fy1": Decimal(str(fy1)), "eps_fy1_period_end": "2026-12-31",
                          "eps_fy1_analysts": n}}


@pytest.mark.integration
def test_attach_eps_revision_uses_history_and_skips_stale_snapshot(dynamodb_table, monkeypatch):
    monkeypatch.setattr(sc, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    dynamodb_table.put_item(Item=_snap_item("2026-11-10", 4.0))
    fresh = {"symbol": "R", "estimates": {"fetched_at": "2026-11-20T22:30:00Z", "eps_fy1": 3.6,
                                          "eps_fy1_period_end": "2026-12-31", "eps_fy1_analysts": 5}}
    sc.attach_eps_revision(dynamodb_table, [fresh], TODAY)
    assert fresh["eps_revision"]["fy1_7d"] == -10.0 and fresh["eps_revision"]["new_cut"] is True
    stale = {"symbol": "R", "estimates": {**fresh["estimates"], "fetched_at": "2026-11-19T22:30:00Z"}}
    sc.attach_eps_revision(dynamodb_table, [stale], TODAY)
    assert "eps_revision" not in stale


@pytest.mark.regression
def test_failed_fmp_fields_are_carried_forward_not_wiped(dynamodb_table, monkeypatch):
    """Whole-item LATEST put: a stock whose FMP calls failed today keeps yesterday's analyst data."""
    from decimal import Decimal
    monkeypatch.setattr(sc, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    dynamodb_table.put_item(Item={"PK": "STOCK#K", "SK": "LATEST", "analyst_recommendation": Decimal("2.0"),
                                  "eps_ntm": Decimal("3.4"), "analyst_target_price": Decimal("77.5"),
                                  "grades_as_of": "2026-11-20", "estimates_as_of": "2026-11-20",
                                  "targets_as_of": "2026-11-20"})
    stock = {"symbol": "K", "fundamental_score": 50.0, "analyst_recommendation": None}
    sc._carry_forward_enrichment(dynamodb_table, [stock], TODAY)
    assert stock["analyst_recommendation"] == 2.0 and stock["eps_ntm"] == 3.4
    assert stock["analyst_target_price"] == 77.5
