"""
Step 7 score adjustments from analyst events and EPS revisions (plan F).
analyst.score_analyst_events() and estimates.eps_revision_adjustment() are pure;
calculate_investability_score() applies both before the [0,100] clamp.
"""
import pytest

from conftest import load_handler

sc = load_handler("score-calculator")
import analyst  # noqa: E402  (score-calculator folder is on sys.path after load_handler)
import estimates  # noqa: E402

TODAY = "2026-11-20"


def _down(days_ago, firm="Baird"):
    from datetime import date, timedelta
    d = (date.fromisoformat(TODAY) - timedelta(days=days_ago)).isoformat()
    return {"firm": firm, "from": "Outperform", "to": "Neutral", "action": "downgrade", "date": d}


def _up(days_ago, firm="X"):
    e = _down(days_ago, firm)
    return {**e, "action": "upgrade", "from": "Neutral", "to": "Buy"}


def _chg(days_ago, pct, firm="JPM"):
    from datetime import date, timedelta
    d = (date.fromisoformat(TODAY) - timedelta(days=days_ago)).isoformat()
    return {"firm": firm, "from_target": 100, "to_target": 100 + pct, "pct": pct, "date": d}


@pytest.mark.unit
def test_downgrade_14_days_old_is_minus_1_07():
    adj, detail = analyst.score_analyst_events([_down(14)], [], TODAY)
    assert adj == pytest.approx(-1.07, abs=0.005)
    assert detail


@pytest.mark.unit
def test_upgrade_and_target_events():
    assert analyst.score_analyst_events([_up(0)], [], TODAY)[0] == pytest.approx(1.0)
    assert analyst.score_analyst_events([], [_chg(0, -23.5)], TODAY)[0] == pytest.approx(-1.5)
    assert analyst.score_analyst_events([], [_chg(0, 12.0)], TODAY)[0] == pytest.approx(0.5)


@pytest.mark.unit
def test_small_target_move_ignored_and_old_events_ignored():
    assert analyst.score_analyst_events([], [_chg(0, -9.9)], TODAY)[0] == 0
    assert analyst.score_analyst_events([_down(30)], [], TODAY)[0] == 0
    assert analyst.score_analyst_events([_down(45)], [], TODAY)[0] == 0


@pytest.mark.unit
def test_caps_per_sign():
    downs = [_down(0, f"F{i}") for i in range(5)]          # -10 raw, cap -6
    assert analyst.score_analyst_events(downs, [], TODAY)[0] == -6
    ups = [_up(0, f"F{i}") for i in range(5)]               # +5 raw, cap +3
    assert analyst.score_analyst_events(ups, [], TODAY)[0] == 3
    cuts = [_chg(0, -20, f"F{i}") for i in range(4)]        # -6 raw, cap -3
    assert analyst.score_analyst_events([], cuts, TODAY)[0] == -3
    raises = [_chg(0, 20, f"F{i}") for i in range(4)]       # +2 raw, cap +1
    assert analyst.score_analyst_events([], raises, TODAY)[0] == 1


@pytest.mark.unit
def test_total_clamped_to_minus_8_and_plus_3():
    downs = [_down(0, f"F{i}") for i in range(5)]
    cuts = [_chg(0, -20, f"G{i}") for i in range(4)]
    assert analyst.score_analyst_events(downs, cuts, TODAY)[0] == -8      # -6 + -3 = -9 -> -8
    ups = [_up(0, f"F{i}") for i in range(5)]
    raises = [_chg(0, 20, f"G{i}") for i in range(4)]
    assert analyst.score_analyst_events(ups, raises, TODAY)[0] == 3       # +3 + +1 = 4 -> 3


@pytest.mark.unit
def test_empty_or_bad_input_is_zero():
    assert analyst.score_analyst_events(None, None, TODAY)[0] == 0
    assert analyst.score_analyst_events([{"action": "downgrade"}], [{"pct": None}], TODAY)[0] == 0


@pytest.mark.unit
@pytest.mark.parametrize("rev7,rev30,expected", [
    (-1.96, None, 0),     # HLIO 11-10 -> 11-20: no adjustment
    (-1.96, -1.96, 0),
    (-10.0, -10.0, -5),
    (-30.0, None, -5),    # floor
    (-4.0, None, -2.0),
    (0.0, 10.0, 2),
    (1.0, 6.0, 1.2),
    (0.0, 4.9, 0),
    (None, None, 0),
])
def test_eps_revision_adjustment_numbers(rev7, rev30, expected):
    adj, _ = estimates.eps_revision_adjustment({"fy1_7d": rev7, "fy1_30d": rev30})
    assert adj == pytest.approx(expected)


@pytest.mark.unit
def test_eps_revision_adjustment_none_input():
    assert estimates.eps_revision_adjustment(None)[0] == 0


def _snap(fy1, fy1_end, n1=5, fy2=None, fy2_end=None, n2=5):
    return {"eps_fy1": fy1, "eps_fy1_period_end": fy1_end, "eps_fy1_analysts": n1,
            "eps_fy2": fy2, "eps_fy2_period_end": fy2_end, "eps_fy2_analysts": n2}


@pytest.mark.unit
def test_compute_eps_revision_matches_periods_and_thin_gate():
    hist = {"2026-11-10": _snap(3.18, "2026-12-31", fy2=3.5, fy2_end="2027-12-31"),
            "2026-10-20": _snap(3.00, "2026-12-31", fy2=3.4, fy2_end="2027-12-31")}
    cur = _snap(3.115, "2026-12-31", fy2=3.4, fy2_end="2027-12-31")
    rev = estimates.compute_eps_revision(hist, cur, TODAY, prior=None)
    assert rev["fy1_7d"] == pytest.approx(-2.04, abs=0.01)
    assert rev["base_7d_date"] == "2026-11-10"
    assert rev["fy1_30d"] == pytest.approx(3.83, abs=0.01)
    assert rev["base_30d_date"] == "2026-10-20"
    assert rev["new_cut"] is False
    # one analyst now -> no revision at all
    thin = _snap(3.115, "2026-12-31", n1=1)
    assert estimates.compute_eps_revision(hist, thin, TODAY, prior=None)["fy1_7d"] is None


@pytest.mark.regression
def test_hlio_audit_series_revision_is_minus_1_96():
    """Audit gap 7: HLIO eps_fy1 3.17717 (2026-11-10) to 3.115 (2026-11-20) is -1.96%."""
    hist = {"2026-11-10": _snap(3.17717, "2026-12-31")}
    rev = estimates.compute_eps_revision(hist, _snap(3.115, "2026-12-31"), "2026-11-20", prior=None)
    assert rev["fy1_7d"] == pytest.approx(-1.96, abs=0.005)
    assert rev["base_7d_date"] == "2026-11-10"
    assert rev["new_cut"] is False


@pytest.mark.unit
def test_compute_eps_revision_fiscal_year_rollover_uses_period_end():
    # Base: FY1 = 2026 (3.0), FY2 = 2027 (4.0). Now FY1 = 2027 (4.4): compare with 4.0, not 3.0.
    hist = {"2026-11-10": _snap(3.0, "2026-12-31", fy2=4.0, fy2_end="2027-12-31")}
    cur = _snap(4.4, "2027-12-31")
    rev = estimates.compute_eps_revision(hist, cur, TODAY, prior=None)
    assert rev["fy1_7d"] == pytest.approx(10.0)


@pytest.mark.unit
def test_compute_eps_revision_new_cut_only_when_prior_not_already_cut():
    hist = {"2026-11-10": _snap(4.0, "2026-12-31")}
    cur = _snap(3.6, "2026-12-31")   # -10%
    assert estimates.compute_eps_revision(hist, cur, TODAY, prior=None)["new_cut"] is True
    assert estimates.compute_eps_revision(hist, cur, TODAY, prior={"fy1_7d": -2.0})["new_cut"] is True
    assert estimates.compute_eps_revision(hist, cur, TODAY, prior={"fy1_7d": -8.0})["new_cut"] is False


@pytest.mark.unit
def test_compute_eps_revision_no_baseline_is_none():
    cur = _snap(3.6, "2026-12-31")
    assert estimates.compute_eps_revision({}, cur, TODAY, prior=None) is None


def _scorable(**over):
    s = {"symbol": "T", "fundamental_score": 100.0,
         "sentiment": {"sentiment_score": 1.0, "confidence": 1.0},
         "competition": {"competition_score": 1}}
    s.update(over)
    return s


@pytest.mark.unit
def test_score_includes_adjustments_and_breakdown():
    base = sc.calculate_investability_score(_scorable(fundamental_score=50.0), [], TODAY)
    s = sc.calculate_investability_score(
        _scorable(fundamental_score=50.0, analyst_actions=[_down(14)],
                  eps_revision={"fy1_7d": -10.0, "fy1_30d": None}), [], TODAY)
    bd = s["score_breakdown"]
    assert bd["analyst_adjustment"] == pytest.approx(-1.07, abs=0.005)
    assert bd["eps_revision_adjustment"] == -5
    assert "analyst_detail" in bd and "eps_revision_detail" in bd
    assert s["investability_score"] == pytest.approx(base["investability_score"] - 1.07 - 5, abs=0.15)


@pytest.mark.unit
def test_score_stays_in_0_100_worst_and_best_case():
    worst = _scorable(
        fundamental_score=10.0, sentiment={"sentiment_score": -1.0, "confidence": 1.0},
        competition={"competition_score": 5},
        sentiment_risk=None,
        analyst_actions=[_down(0, f"F{i}") for i in range(5)],
        analyst_target_changes=[_chg(0, -20, f"G{i}") for i in range(4)],
        eps_revision={"fy1_7d": -30.0, "fy1_30d": -30.0},
        guidance_signal={"verdict": "negative", "confidence": 1.0, "event_date": TODAY,
                         "guidance_vs_prior": "lowered", "guidance_vs_consensus": "below",
                         "margin_outlook": "down", "demand_outlook": "down",
                         "one_time_or_pull_forward_flag": True})
    worst["sentiment"]["risk_flags"] = ["fraud_allegation"]
    s = sc.calculate_investability_score(worst, [], TODAY)
    assert s["investability_score"] == 0.0
    best = _scorable(analyst_actions=[_up(0, f"F{i}") for i in range(5)],
                     analyst_target_changes=[_chg(0, 20, f"G{i}") for i in range(4)],
                     eps_revision={"fy1_7d": 5.0, "fy1_30d": 20.0}, revenue_accel_underpriced=True)
    assert sc.calculate_investability_score(best, [], TODAY)["investability_score"] == 100.0


@pytest.mark.unit
def test_vendored_copies_identical(repo_root):
    import os
    for name in ("analyst.py", "estimates.py", "valuation.py"):
        ref = open(os.path.join(repo_root, "lambdas", "shared", name), "rb").read()
        for lam in ("enrichment", "score-calculator"):
            assert open(os.path.join(repo_root, "lambdas", lam, name), "rb").read() == ref, (lam, name)
