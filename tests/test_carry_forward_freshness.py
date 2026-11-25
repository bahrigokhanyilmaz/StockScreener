"""
Carried-forward values have a maximum age (round 3, C-carry).
Step 7 rewrites LATEST whole, so values for a stock whose fetch failed or that bypassed Steps 2-4
are copied from the previous LATEST. Rules under test (numbers: r3-findings.md "C-carry-D"):
  - a carried group (estimates, FMP ratios, profile/shares, grades, targets, industry P/E,
    screen price, EDGAR) is copied only when ALL of its fields are missing today, only when the
    stored as-of is at most its max age (4 days; EDGAR 180), and always together with that stored
    as-of (never relabelled as today);
  - a group with some values today is never topped up from yesterday (mixed periods);
  - a stored value with no as-of date is not carried;
  - fundamental_score is never carried from LATEST (round 4: recomputed every run, None when it cannot be);
  - guidance carries up to its 30-day window.
Time is frozen at Sunday 2026-11-22 (latest session Friday 2026-11-20).
"""
import os
import sys
from decimal import Decimal

import boto3
import pytest

from conftest import LAMBDAS_DIR, load_handler

sys.path.insert(0, os.path.join(LAMBDAS_DIR, "shared"))
import freshness as fr  # noqa: E402

sc = load_handler("score-calculator")
alerts = load_handler("alert-checker")

TODAY = "2026-11-22"


@pytest.fixture
def table(dynamodb_table, monkeypatch):
    monkeypatch.setattr(sc, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    monkeypatch.setenv("DATA_TABLE_NAME", "stock-screener-data")
    return dynamodb_table


def _latest(table, **fields):
    table.put_item(Item={"PK": "STOCK#K", "SK": "LATEST", "symbol": "K", **fields})


SNAP = {"fetched_at": "2026-11-20T22:05:00Z", "eps_fy1": Decimal("2.5"), "eps_fy1_period_end": "2026-12-31"}


# ---------- estimates group ----------

@pytest.mark.regression
def test_estimates_two_days_old_are_carried_with_their_own_as_of(table):
    _latest(table, eps_ntm=Decimal("3.4"), est_lt_growth=Decimal("0.1"), estimates=SNAP,
            estimates_as_of="2026-11-20")
    stock = {"symbol": "K", "fundamental_score": 50.0}
    sc._carry_forward_enrichment(table, [stock], TODAY)
    assert stock["eps_ntm"] == 3.4 and stock["est_lt_growth"] == 0.1
    assert stock["estimates_as_of"] == "2026-11-20"


@pytest.mark.regression
def test_estimates_five_days_old_are_not_carried(table):
    _latest(table, eps_ntm=Decimal("3.4"), est_lt_growth=Decimal("0.1"), estimates=SNAP,
            estimates_as_of="2026-11-17")
    stock = {"symbol": "K", "fundamental_score": 50.0}
    sc._carry_forward_enrichment(table, [stock], TODAY)
    assert stock.get("eps_ntm") is None and stock.get("est_lt_growth") is None
    assert not stock.get("estimates")


@pytest.mark.regression
def test_estimates_with_no_as_of_are_not_carried(table):
    _latest(table, eps_ntm=Decimal("3.4"))
    stock = {"symbol": "K", "fundamental_score": 50.0}
    sc._carry_forward_enrichment(table, [stock], TODAY)
    assert stock.get("eps_ntm") is None


@pytest.mark.regression
def test_empty_fetch_today_does_not_leave_old_values_beside_todays_date(table):
    """Today's call succeeded and returned nothing (as-of stamped today). The old values may be
    carried only with their own older date, never under today's."""
    _latest(table, eps_ntm=Decimal("3.4"), estimates=SNAP, estimates_as_of="2026-11-20")
    stock = {"symbol": "K", "fundamental_score": 50.0, "estimates_as_of": TODAY, "eps_ntm": None}
    sc._carry_forward_enrichment(table, [stock], TODAY)
    assert stock["eps_ntm"] == 3.4
    assert stock["estimates_as_of"] == "2026-11-20"


@pytest.mark.regression
def test_group_with_values_today_is_not_topped_up_from_yesterday(table):
    """eps_ntm is from today's fetch; est_lt_growth missing today must not come from yesterday's period."""
    _latest(table, eps_ntm=Decimal("3.4"), est_lt_growth=Decimal("0.1"), estimates=SNAP,
            estimates_as_of="2026-11-20")
    stock = {"symbol": "K", "fundamental_score": 50.0, "eps_ntm": 3.9, "estimates_as_of": TODAY,
             "est_lt_growth": None}
    sc._carry_forward_enrichment(table, [stock], TODAY)
    assert stock["eps_ntm"] == 3.9 and stock["est_lt_growth"] is None
    assert stock["estimates_as_of"] == TODAY


# ---------- profile / shares / market cap ----------

@pytest.mark.regression
def test_legacy_market_cap_without_a_profile_date_is_not_carried(table):
    _latest(table, market_cap=Decimal("1640280868"), shares_implied=Decimal("34000000"))
    stock = {"symbol": "K"}
    sc.backfill_from_latest([stock], TODAY)
    assert stock.get("market_cap") is None and stock.get("shares_implied") is None


@pytest.mark.regression
def test_market_cap_and_shares_carry_with_the_profile_date_when_fresh(table):
    _latest(table, fundamental_score=Decimal("55"), fundamental_score_as_of="2026-11-20",
            market_cap=Decimal("1640280868"), shares_implied=Decimal("34000000"),
            fmp_profile_as_of="2026-11-19")
    stock = {"symbol": "K"}
    sc.backfill_from_latest([stock], TODAY)
    assert stock["market_cap"] == 1640280868 and stock["shares_implied"] == 34000000
    assert stock["fmp_profile_as_of"] == "2026-11-19"


@pytest.mark.regression
def test_profile_older_than_four_days_is_not_carried(table):
    _latest(table, fundamental_score=Decimal("55"), market_cap=Decimal("1640280868"),
            shares_implied=Decimal("34000000"), fmp_profile_as_of="2026-11-17")
    stock = {"symbol": "K"}
    sc.backfill_from_latest([stock], TODAY)
    assert stock.get("market_cap") is None and stock.get("shares_implied") is None


# ---------- FMP ratios, grades, targets, industry P/E, EDGAR ----------

@pytest.mark.regression
def test_ratios_older_than_four_days_are_not_carried_and_fresh_ones_are(table):
    _latest(table, debt_to_equity=Decimal("0.4"), quick_ratio=Decimal("1.5"),
            fcf_per_share_fmp=Decimal("3"), fmp_ratios_as_of="2026-11-17")
    old = {"symbol": "K", "fundamental_score": 50.0}
    sc._carry_forward_enrichment(table, [old], TODAY)
    assert old.get("debt_to_equity") is None and old.get("fcf_per_share_fmp") is None
    _latest(table, debt_to_equity=Decimal("0.4"), quick_ratio=Decimal("1.5"),
            fcf_per_share_fmp=Decimal("3"), fmp_ratios_as_of="2026-11-20")
    new = {"symbol": "K", "fundamental_score": 50.0}
    sc._carry_forward_enrichment(table, [new], TODAY)
    assert new["debt_to_equity"] == 0.4 and new["fmp_ratios_as_of"] == "2026-11-20"


@pytest.mark.regression
def test_grades_targets_and_industry_pe_follow_their_own_dates(table):
    _latest(table, analyst_recommendation=Decimal("2.0"), grades_as_of="2026-11-17",
            analyst_target_price=Decimal("77.5"), targets_as_of="2026-11-21",
            pe_industry_median=Decimal("30"), pe_industry_as_of="2026-11-16")
    stock = {"symbol": "K", "fundamental_score": 50.0}
    sc._carry_forward_enrichment(table, [stock], TODAY)
    assert stock.get("analyst_recommendation") is None      # 5 days
    assert stock["analyst_target_price"] == 77.5            # 1 day
    assert stock.get("pe_industry_median") is None          # 6 days


@pytest.mark.regression
def test_edgar_period_carries_up_to_180_days(table):
    _latest(table, eps_ttm=Decimal("5"), period_end="2026-09-30")
    ok = {"symbol": "K", "fundamental_score": 50.0}
    sc._carry_forward_enrichment(table, [ok], TODAY)
    assert ok["eps_ttm"] == 5 and ok["period_end"] == "2026-09-30"
    _latest(table, eps_ttm=Decimal("5"), period_end="2026-05-01")      # 205 days
    old = {"symbol": "K", "fundamental_score": 50.0}
    sc._carry_forward_enrichment(table, [old], TODAY)
    assert old.get("eps_ttm") is None


# ---------- fundamental_score ----------
@pytest.mark.regression
@pytest.mark.parametrize("as_of", ["2026-11-21", "2026-11-16", None])
def test_fundamental_score_is_never_carried_from_latest(table, as_of):
    """Round 4 policy: a stored score, fresh, old or undated, is not copied into today's stock."""
    stored = {"fundamental_score": Decimal("61")}
    if as_of:
        stored["fundamental_score_as_of"] = as_of
    _latest(table, **stored)
    stock = {"symbol": "K"}
    sc.backfill_from_latest([stock], TODAY)
    assert stock.get("fundamental_score") is None
    assert "fundamental_score_as_of" not in stock and "fundamental_score_stale" not in stock


@pytest.mark.regression
def test_fresh_step4_score_is_dated_today(table):
    stock = {"symbol": "K", "fundamental_score": 70.0, "passes_screen": True}
    sc.backfill_from_latest([stock], TODAY)
    assert stock["fundamental_score"] == 70.0 and stock["fundamental_score_as_of"] == TODAY
    assert "fundamental_score_stale" not in stock


@pytest.mark.regression
def test_tracked_stock_with_a_score_today_still_gets_its_descriptive_fields_from_latest(table):
    """The LATEST read used to depend on the score being missing; a tracked stock that failed the screen
    but has a computed score must still keep its description and logo."""
    _latest(table, company_description="Makes widgets", logo="http://logo")
    stock = {"symbol": "K", "fundamental_score": 42.0}      # tracked stock: no passes_screen key
    sc.backfill_from_latest([stock], TODAY)
    assert stock["company_description"] == "Makes widgets" and stock["logo"] == "http://logo"
    assert stock["fundamental_score"] == 42.0


# ---------- guidance ----------

@pytest.mark.regression
def test_guidance_carries_inside_30_days_only(table):
    _latest(table, guidance_signal={"verdict": "negative", "event_date": "2026-10-24", "confidence": Decimal("0.8")})
    inside = {"symbol": "K"}
    sc._carry_forward_guidance(table, [inside], TODAY)          # 29 days
    assert inside["guidance_signal"]["event_date"] == "2026-10-24"
    _latest(table, guidance_signal={"verdict": "negative", "event_date": "2026-10-22", "confidence": Decimal("0.8")})
    outside = {"symbol": "K"}
    sc._carry_forward_guidance(table, [outside], TODAY)         # 31 days
    assert "guidance_signal" not in outside


# ---------- the carry table covers every carried field ----------

@pytest.mark.unit
def test_every_carried_field_has_a_max_age_or_a_written_exemption():
    carried = set(sc.CARRIED_LATEST_FIELDS) | set(sc.BACKFILL_PROJECTION.split(", "))
    covered = {f for g in fr.CARRY_GROUPS.values() for f in (*g["values"], *g["as_of"])}
    unexplained = sorted(carried - covered - set(fr.CARRY_EXEMPT) - {"fundamental_score"})
    assert unexplained == []
    for name, reason in fr.CARRY_EXEMPT.items():
        assert len(reason) > 20, name


@pytest.mark.unit
def test_carry_group_max_ages_match_the_documented_numbers():
    assert {k: g["max_days"] for k, g in fr.CARRY_GROUPS.items()} == {
        "edgar": 180, "fmp_ratios": 4, "fmp_profile": 4, "estimates": 4, "grades": 4, "targets": 4,
        "industry_pe": 4, "screen_price": 4, "growth_fy": 400}


@pytest.mark.unit
def test_fundamental_score_has_no_stale_window_because_it_is_never_carried():
    assert fr.stale_report({"fundamental_score": 60, "fundamental_score_as_of": "2026-11-10"}, TODAY) == []


def _audit():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "audit_data_integrity", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                             "scripts", "audit_data_integrity.py"))
    audit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit)
    return audit


@pytest.mark.regression
def test_audit_flags_a_fundamental_score_that_was_not_computed_in_the_run_that_wrote_the_row():
    rows = [{"symbol": "CARRIED", "fundamental_score": 60, "fundamental_score_as_of": "2026-11-17",
             "last_updated": "2026-11-20T22:30:00+00:00"},
            {"symbol": "OK", "fundamental_score": 60, "fundamental_score_as_of": "2026-11-20",
             "last_updated": "2026-11-20T22:30:00+00:00"},
            {"symbol": "UNDATED", "fundamental_score": 60, "last_updated": "2026-11-20T22:30:00+00:00"}]
    issues = _audit().audit_fundamental_score(rows)
    assert {(i["symbol"], i["severity"]) for i in issues} == {("CARRIED", "MED"), ("UNDATED", "MED")}
    assert "carried" in [i for i in issues if i["symbol"] == "CARRIED"][0]["message"]


@pytest.mark.regression
def test_audit_flags_a_passing_stock_with_no_score_and_marks_a_failing_one_as_not_computable():
    rows = [{"symbol": "PASS", "passes_screen": True, "last_updated": "2026-11-20T22:30:00+00:00"},
            {"symbol": "GRACE", "passes_screen": False, "last_updated": "2026-11-20T22:30:00+00:00"}]
    issues = {i["symbol"]: i for i in _audit().audit_fundamental_score(rows)}
    assert issues["PASS"]["severity"] == "HIGH" and issues["GRACE"]["severity"] == "LOW"
    assert "not computable" in issues["GRACE"]["message"]


# ---------- alert-checker: a drop caused by stale data says so ----------

@pytest.mark.regression
def test_drop_caused_by_stale_data_is_reported_as_stale_not_as_failing_the_filters():
    stock = {"symbol": "K", "passes_screen": False, "stale_failed": ["estimates"],
             "investability_score": 50.0}
    out, _ = alerts.check_tracking_changes(
        [stock], {"K": {"tracking_status": "ACTIVE", "last_passed": "2026-11-20",
                        "first_tracked": "2026-11-01", "grace_start": ""}}, TODAY)
    assert "stale" in out[0]["message"].lower() and "estimates" in out[0]["message"]
    assert out[0]["data"]["stale_failed"] == ["estimates"]
