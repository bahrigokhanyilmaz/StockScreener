"""Unit tests for lambdas/shared/analyst.py (pure grade / price-target parsing)."""
import os
import sys

import pytest

from conftest import LAMBDAS_DIR

sys.path.insert(0, os.path.join(LAMBDAS_DIR, "shared"))
import analyst  # noqa: E402

TODAY = "2026-11-20"


def g(firm, new, date, prev="Hold", action="maintain"):
    return {"gradingCompany": firm, "newGrade": new, "previousGrade": prev, "date": date, "action": action}


def t(firm, price, date, title, symbol="ACM"):
    return {"symbol": symbol, "analystCompany": firm, "priceTarget": price,
            "publishedDate": date + "T10:00:00.000Z", "newsTitle": title}


@pytest.mark.unit
def test_grade_map_has_in_line_and_perform():
    assert analyst.GRADE_MAP["in line"] == 3 and analyst.GRADE_MAP["perform"] == 3
    assert analyst.GRADE_MAP["market perform"] == 3 and analyst.GRADE_MAP["strong buy"] == 1


@pytest.mark.unit
def test_newest_grade_per_firm_wins_and_mean_rounded():
    r = analyst.parse_grades([g("A", "Buy", "2026-01-01"), g("A", "Sell", "2026-06-01"),
                              g("B", "Hold", "2026-02-01")], TODAY)
    assert r["recommendation"] == 3.5 and r["firm_count"] == 2
    assert {x["firm"]: x["grade"] for x in r["grades"]} == {"A": "Sell", "B": "Hold"}


@pytest.mark.unit
def test_window_excludes_old_and_boundary_included():
    r = analyst.parse_grades([g("A", "Buy", "2025-11-20"), g("B", "Sell", "2025-11-19")], TODAY)
    assert r["recommendation"] == 2.0 and r["firm_count"] == 1


@pytest.mark.unit
def test_unmapped_grade_listed_not_scored():
    r = analyst.parse_grades([g("A", "Buy", "2026-06-01"), g("B", "Zorp", "2026-06-01")], TODAY)
    assert r["recommendation"] == 2.0 and r["firm_count"] == 1 and r["unmapped"] == ["Zorp"]


@pytest.mark.unit
def test_actions_only_recent_changes():
    rows = [g("A", "Sell", "2026-11-01", "Buy", "downgrade"), g("B", "Buy", "2026-11-02", "Hold", "upgrade"),
            g("C", "Buy", "2026-11-03", "Buy", "maintain"), g("D", "Sell", "2026-05-01", "Buy", "downgrade")]
    acts = analyst.parse_grades(rows, TODAY)["actions"]
    assert [(a["firm"], a["action"]) for a in acts] == [("B", "upgrade"), ("A", "downgrade")]
    assert acts[0] == {"firm": "B", "from": "Hold", "to": "Buy", "action": "upgrade", "date": "2026-11-02"}


@pytest.mark.unit
def test_empty_and_junk_rows():
    for rows in (None, [], "x", [None, {"newGrade": "Buy"}]):
        r = analyst.parse_grades(rows, TODAY)
        assert r["recommendation"] is None and r["firm_count"] == 0


@pytest.mark.unit
def test_targets_filter_other_ticker_and_require_own_reference():
    rows = [t("F1", 100, "2026-11-10", "Acme Corp (ACM) PT Raised to $100"),
            t("F2", 50, "2026-11-10", "Other Co (OTH) PT Lowered to $50"),       # another ticker
            t("F3", 70, "2026-11-10", "Acme Corp price target raised to $70"),    # core name only
            t("F4", 10, "2026-11-10", "Sector note on materials"),                # no reference
            t("F5", 90, "2026-11-10", "Acme Corp (ACM) PT $90", symbol="ZZZ")]    # wrong symbol
    r = analyst.parse_price_targets(rows, "ACM", "Acme Corp.", TODAY)
    assert r["target"] == 85.0 and r["count"] == 2


@pytest.mark.unit
def test_targets_window_newest_per_firm_and_none_when_empty():
    rows = [t("F1", 100, "2026-11-10", "Acme (ACM) up"), t("F1", 80, "2026-10-01", "Acme (ACM) old"),
            t("F2", 60, "2026-08-21", "Acme (ACM) outside")]
    r = analyst.parse_price_targets(rows, "ACM", "Acme", TODAY)
    assert r["target"] == 100.0 and r["count"] == 1
    none = analyst.parse_price_targets([t("F2", 60, "2026-08-01", "Acme (ACM) old")], "ACM", "Acme", TODAY)
    assert none["target"] is None and none["count"] == 0 and none["targets"] == []


@pytest.mark.unit
def test_target_change_event_vs_previous_row():
    rows = [t("F1", 90, "2026-11-10", "Acme (ACM) lowered"), t("F1", 100, "2026-05-01", "Acme (ACM) before")]
    ch = analyst.parse_price_targets(rows, "ACM", "Acme", TODAY)["changes"]
    assert ch == [{"firm": "F1", "from_target": 100, "to_target": 90, "pct": -10.0, "date": "2026-11-10"}]


@pytest.mark.unit
def test_vendored_copies_identical():
    ref = open(os.path.join(LAMBDAS_DIR, "shared", "analyst.py"), "rb").read()
    for lam in ("enrichment", "score-calculator"):
        assert open(os.path.join(LAMBDAS_DIR, lam, "analyst.py"), "rb").read() == ref


# ---------- split-adjusted targets (SNDK 8-for-1 on 2026-11-20, recorded 2026-12-02) ----------
@pytest.mark.regression
def test_targets_use_the_split_adjusted_value():
    """Base code read priceTarget (as published): $2,150 mean against a $90 post-split price."""
    import json
    rows = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "contracts",
                                       "fmp_price-target-news_SNDK.json")))["rows"]
    out = analyst.parse_price_targets(rows, "SNDK", "Sandisk Corporation", "2026-12-02")
    assert out["count"] == 3 and out["target"] == pytest.approx((300 + 250 + 256.25) / 3, abs=0.01)   # 268.75
    mizuho = [c for c in out["changes"] if c["firm"] == "Mizuho Securities"]
    assert mizuho and mizuho[0]["from_target"] == pytest.approx(234.38) and mizuho[0]["pct"] > 0   # 1,875 -> 2,050 pre-split


@pytest.mark.unit
def test_a_pre_split_and_a_post_split_target_are_not_a_cut():
    rows = [{**t("Goldman Sachs", 2000, "2026-10-30", "Sandisk (ACM) PT raised"), "adjPriceTarget": 250},
            {**t("Goldman Sachs", 260, "2026-11-25", "Sandisk (ACM) PT raised"), "adjPriceTarget": 260}]
    out = analyst.parse_price_targets(rows, "ACM", "Acme Corp", "2026-12-02")
    assert out["target"] == 260 and out["changes"][0]["pct"] == pytest.approx(4.0)   # base code: -87%
    no_adj = [t("Barclays", 50, "2026-11-25", "Acme (ACM) PT set")]
    assert analyst.parse_price_targets(no_adj, "ACM", "Acme Corp", "2026-12-02")["target"] == 50   # fallback
