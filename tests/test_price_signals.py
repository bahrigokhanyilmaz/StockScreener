"""
Unit + regression tests for the price-vs-news divergence flag (Layer 1).

HLIO (Nov 2026): fell 30.7% in 3 sessions after Q3 earnings while every stored
article scored positive (stock sentiment +0.72). Fixture bars are the real
stored PRICE_HISTORY#HLIO series (read-only copy).
"""
import json
import os
import sys

import pytest

from conftest import LAMBDAS_DIR

sys.path.insert(0, os.path.join(LAMBDAS_DIR, "score-calculator"))
import price_signals as ps  # noqa: E402

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "hlio")


def hlio_bars(through=None):
    bars = json.load(open(os.path.join(FIXTURES, "hlio_price_bars.json")))
    return [b for b in bars if through is None or b["d"] <= through]


def news(sentiment, start="2026-09-01", days=120, confidence=0.8):
    """One counted article per calendar day from `start`, all with `sentiment` (Step 6 analysis shape)."""
    from datetime import date, timedelta
    d0 = date.fromisoformat(start)
    return [{"title": f"story {k}", "published_at": f"{d0 + timedelta(days=k)} 14:00:00",
             "analysis": {"relevant": True, "counted": True, "sentiment": sentiment, "confidence": confidence}}
            for k in range(days)]


def flat(n, close=100.0, vol=1000):
    return [{"d": f"2026-10-{i + 1:02d}", "c": close, "v": vol} for i in range(n)]


@pytest.mark.regression
def test_hlio_flag_triggers_on_real_bars_nov_5_and_6():
    nov5 = ps.news_price_divergence(hlio_bars("2026-11-05"), news(0.727))
    assert nov5["tier"] == "strong" and nov5["flag"] is True
    assert nov5["return_3d"] == pytest.approx(-0.1095, abs=1e-4)
    assert nov5["volume_ratio"] == pytest.approx(2.5, abs=0.1)

    nov6 = ps.news_price_divergence(hlio_bars("2026-11-06"), news(0.727))
    assert nov6["return_3d"] == pytest.approx(-0.3067, abs=1e-4)
    assert nov6["return_1d"] == pytest.approx(-0.2105, abs=1e-4)
    assert nov6["trigger_date"] == "2026-11-06" and nov6["as_of"] == "2026-11-06"
    assert nov6["sentiment"] == 0.727


@pytest.mark.regression
def test_hlio_not_flagged_before_drop():
    assert ps.news_price_divergence(hlio_bars("2026-11-04"), news(0.727)) is None


@pytest.mark.unit
def test_flag_stays_lit_for_lookback_then_clears():
    lit = [d for d in ("2026-11-09", "2026-11-12", "2026-11-13", "2026-11-16")
           if ps.news_price_divergence(hlio_bars(d), news(0.727))]
    assert lit == ["2026-11-09", "2026-11-12", "2026-11-13", "2026-11-16"]
    # trigger date stays the worst window, as_of moves
    r = ps.news_price_divergence(hlio_bars("2026-11-12"), news(0.727))
    assert r["trigger_date"] == "2026-11-06" and r["as_of"] == "2026-11-12"
    assert ps.news_price_divergence(hlio_bars("2026-11-17"), news(0.727)) is None


@pytest.mark.unit
@pytest.mark.parametrize("sentiment", [0.3, 0.1, 0.0, -0.5, None, "x", True])
def test_sentiment_gate(sentiment):
    assert ps.news_price_divergence(hlio_bars("2026-11-06"), news(sentiment)) is None


@pytest.mark.unit
def test_sentiment_just_above_gate_flags():
    assert ps.news_price_divergence(hlio_bars("2026-11-06"), news(0.301))["flag"] is True


@pytest.mark.unit
def test_mild_tier_needs_volume():
    bars = flat(25)
    bars[-1]["c"] = 92.0                     # -8% over 3 sessions (c[i-3]=100)
    bars[-1]["v"] = 1000                     # no volume spike
    assert ps.news_price_divergence(bars, news(0.5)) is None
    bars[-1]["v"] = 2500                     # 2.5x baseline
    r = ps.news_price_divergence(bars, news(0.5))
    assert r["tier"] == "mild" and r["volume_ratio"] == 2.5


@pytest.mark.unit
def test_mild_tier_not_reached_above_seven_percent_drop():
    bars = flat(25)
    bars[-1]["c"] = 94.0                     # -6%
    bars[-1]["v"] = 9000
    assert ps.news_price_divergence(bars, news(0.5)) is None


@pytest.mark.unit
def test_strong_tier_without_volume_data():
    bars = [{"d": f"2026-10-{i + 1:02d}", "c": c} for i, c in enumerate([100, 100, 100, 100, 88])]
    r = ps.news_price_divergence(bars, news(0.5))
    assert r["tier"] == "strong" and r["volume_ratio"] is None


@pytest.mark.unit
def test_exactly_ten_percent_is_strong_and_nine_is_not():
    assert ps.news_price_divergence(
        [{"d": f"2026-10-0{i}", "c": c, "v": 1} for i, c in enumerate([100, 100, 100, 90], 1)], news(0.5)
    )["tier"] == "strong"
    assert ps.news_price_divergence(
        [{"d": f"2026-10-0{i}", "c": c, "v": 1} for i, c in enumerate([100, 100, 100, 91], 1)], news(0.5)
    ) is None


@pytest.mark.unit
def test_too_few_or_bad_bars_returns_none():
    assert ps.news_price_divergence([], news(0.5)) is None
    assert ps.news_price_divergence(None, news(0.5)) is None
    assert ps.news_price_divergence(flat(3), news(0.5)) is None
    bad = [{"d": "2026-10-01", "c": 100}, {"d": "2026-10-02"}, {"d": "2026-10-03", "c": float("nan")},
           {"d": "2026-10-04", "c": 0}]
    assert ps.news_price_divergence(bad, news(0.5)) is None


@pytest.mark.unit
def test_rising_stock_never_flags():
    bars = [{"d": f"2026-10-{i + 1:02d}", "c": 100 + i, "v": 1000} for i in range(25)]
    assert ps.news_price_divergence(bars, news(0.9)) is None


SNDK_BARS = [{"d": d, "c": c, "v": 1} for d, c in [
    ("2026-11-11", 122.21), ("2026-11-12", 117.18), ("2026-11-13", 110.63), ("2026-11-16", 101.14),
    ("2026-11-17", 99.66), ("2026-11-18", 97.03), ("2026-11-19", 94.40), ("2026-11-20", 79.24),
    ("2026-11-23", 87.71), ("2026-11-24", 77.95), ("2026-11-25", 73.61), ("2026-11-27", 85.36),
    ("2026-11-30", 89.83), ("2026-12-01", 93.87)]]


def _art(day, sentiment, counted=True):
    return {"published_at": f"{day} 14:00:00",
            "analysis": {"relevant": counted, "counted": counted, "sentiment": sentiment, "confidence": 0.8}}


@pytest.mark.regression
def test_news_written_after_the_drop_does_not_flag_it():
    """SNDK 2026-12-01: fell 17.4% Nov 19-24; all 10 stored articles are from Nov 27-Dec 1 (the rebound),
    sentiment +0.50. Base code flagged it ("price fell while news is positive")."""
    after = [_art(d, 0.65) for d in ("2026-11-27", "2026-11-30", "2026-11-30", "2026-12-01")]
    assert ps.news_price_divergence(SNDK_BARS, after) is None


@pytest.mark.unit
def test_positive_news_during_the_drop_flags_it_with_its_dates():
    during = [_art("2026-11-21", 0.6), _art("2026-11-24", 0.5), _art("2026-11-30", -0.9)]
    r = ps.news_price_divergence([b for b in SNDK_BARS if b["d"] <= "2026-11-27"], during)
    assert r["drop_start"] == "2026-11-19" and r["trigger_date"] == "2026-11-24"
    assert r["return_3d"] == pytest.approx(-0.1743, abs=1e-4) and r["news_count"] == 2
    assert r["sentiment"] == pytest.approx(0.55) and r["return_since"] == pytest.approx(85.36 / 77.95 - 1, abs=1e-4)


@pytest.mark.unit
def test_uncounted_or_negative_drop_news_does_not_flag():
    assert ps.news_price_divergence(SNDK_BARS, [_art("2026-11-21", 0.8, counted=False)]) is None
    assert ps.news_price_divergence(SNDK_BARS, [_art("2026-11-21", 0.2)]) is None       # not clearly positive
# --- POWL 2026-12-11: JPMorgan downgrade 12/2, then a 13.1% drop 12/3 -> 12/8 flagged "news positive" ---
POWL_BARS = [{"d": d, "c": c, "v": v} for d, c, v in [
    ("2026-11-30", 164.56, 726231), ("2026-12-01", 182.48, 902176), ("2026-12-02", 181.99, 629135),
    ("2026-12-03", 183.13, 380190), ("2026-12-04", 168.85, 646954), ("2026-12-07", 162.57, 614419),
    ("2026-12-08", 159.12, 604134)]]
def _powl_articles(note=False):
    return [
        {"published_at": "2026-12-02 13:06:37", "analysis": {"relevant": True, "counted": True, "sentiment": -0.65, "confidence": 0.85}},
        {"published_at": "2026-12-06 11:14:47", "analysis": {"relevant": True, "counted": True, "sentiment": 0.3, "confidence": 0.45, "analyst_note": note}},
        {"published_at": "2026-12-08 07:07:22", "analysis": {"relevant": True, "counted": True, "sentiment": 0.65, "confidence": 0.55, "analyst_note": note}},
    ]
@pytest.mark.regression
def test_powl_downgrade_before_the_drop_explains_it():
    """Old code flagged it: the downgrade article (12/2) fell before the window start (12/3 close)."""
    assert ps.news_price_divergence(POWL_BARS, _powl_articles(), catalyst_dates=["2026-12-02"]) is None
@pytest.mark.regression
def test_powl_negative_article_before_the_drop_explains_it():
    assert ps.news_price_divergence(POWL_BARS, _powl_articles()) is None
@pytest.mark.regression
def test_powl_target_recaps_are_not_positive_evidence():
    arts = _powl_articles(note=True)[1:]       # no negative article, only the two recaps
    assert ps.news_price_divergence(POWL_BARS, arts) is None
@pytest.mark.unit
def test_recaps_without_catalyst_or_note_flag_still_fires():
    r = ps.news_price_divergence(POWL_BARS, _powl_articles()[1:])
    assert r["flag"] is True and r["sentiment"] == pytest.approx(0.493, abs=1e-3)
@pytest.mark.unit
def test_catalyst_outside_lookback_does_not_explain():
    # 11/30 is 3 sessions before 12/3 (inside); a downgrade 2026-11-20 is outside
    assert ps.news_price_divergence(POWL_BARS, _powl_articles()[1:], catalyst_dates=["2026-11-20"])["flag"] is True
    assert ps.news_price_divergence(POWL_BARS, _powl_articles()[1:], catalyst_dates=["2026-11-30"]) is None
# --- INSW 2026-12-21: fell 14.0% 12/10 -> 12/15 on one "buy the dip" article, flag still lit after a 15% rebound ---
INSW_BARS = [{"d": d, "c": c, "v": v} for d, c, v in [
    ("2026-12-08", 109.95, 880808), ("2026-12-09", 104.77, 803456), ("2026-12-10", 104.74, 744624),
    ("2026-12-11", 96.60, 1149875), ("2026-12-14", 92.34, 848885), ("2026-12-15", 90.07, 841968),
    ("2026-12-16", 93.89, 728598), ("2026-12-17", 98.03, 720472), ("2026-12-18", 103.05, 2360142),
    ("2026-12-21", 103.97, 651242)]]
def _insw(through, days):
    return ([b for b in INSW_BARS if b["d"] <= through], [_art(d, 0.55) for d in days])
@pytest.mark.regression
def test_insw_one_weak_article_in_the_window_does_not_flag():
    """The Zacks piece had confidence 0.45: under MIN_DROP_CONFIDENCE (0.6)."""
    bars, arts = _insw("2026-12-15", ["2026-12-14"])
    arts[0]["analysis"]["confidence"] = 0.45
    assert ps.news_price_divergence(bars, arts) is None
@pytest.mark.regression
def test_one_confident_article_still_flags_hlio_style():
    """HLIO 2026-11-05: one earnings article (confidence 0.75) in the window is real evidence."""
    bars, arts = _insw("2026-12-15", ["2026-12-14"])
    arts[0]["analysis"]["confidence"] = 0.75
    assert ps.news_price_divergence(bars, arts)["flag"] is True
@pytest.mark.unit
def test_two_weak_articles_add_up_to_enough_evidence():
    bars, arts = _insw("2026-12-15", ["2026-12-12", "2026-12-14"])
    for a in arts:
        a["analysis"]["confidence"] = 0.45
    assert ps.news_price_divergence(bars, arts)["flag"] is True
@pytest.mark.regression
def test_insw_recovered_price_clears_the_flag():
    bars, arts = _insw("2026-12-15", ["2026-12-12", "2026-12-14"])
    assert ps.news_price_divergence(bars, arts)["flag"] is True            # confident enough, still down 14%
    bars, arts = _insw("2026-12-21", ["2026-12-12", "2026-12-14"])
    assert ps.news_price_divergence(bars, arts) is None                    # 103.97 vs 104.74 start: recovered
@pytest.mark.unit
@pytest.mark.parametrize("last,flagged", [(97.9, True), (98.1, False)])
def test_recovery_tolerance_boundary(last, flagged):
    """Window 12-01 -> 12-04 falls 12%; the latest close is then 97.9 (2.1% below the start: still down) or 98.1 (within 2%)."""
    days = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07"]
    bars = [{"d": d, "c": c, "v": 1000} for d, c in zip(days, [100, 100, 100, 88, last])]
    arts = [_art("2026-12-02", 0.6), _art("2026-12-03", 0.6)]
    assert bool(ps.news_price_divergence(bars, arts)) is flagged
