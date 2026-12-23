"""
Price-vs-news divergence (advisory, never gates the screen).

Flags a stock whose news was clearly positive while its price dropped sharply. The news is
judged only from articles published during the drop (from the close the drop is measured from
to the close it ends on): SNDK on 2026-12-01 was flagged for a Nov 19-24 drop on the strength of
articles from Nov 27-Dec 1, written after the stock had recovered. With no article from the
drop period there is no flag. Prices come from the stored FINAL daily bars only.

Bars are ascending dicts: {"d": "YYYY-MM-DD", "c": close, "v": volume, ...}.
Returns are fractions (-0.307 = -30.7%).

The flag also needs enough confident evidence: the counted articles in the window must have confidences adding
up to MIN_DROP_CONFIDENCE (INSW 2026-12-21: one Zacks "buy the dip" piece, confidence 0.45, was the only article;
HLIO's one earnings article, confidence 0.75, is real evidence). The flag is off when the latest close is back
within RECOVERY_TOLERANCE of the window's starting close, and (INSW was up 15.4% from the low and near its starting close, flag still lit).

A drop is EXPLAINED, and not flagged, when a negative catalyst (analyst downgrade, price-target cut, or a
counted article with sentiment <= CATALYST_SENTIMENT) is dated from CATALYST_LOOKBACK sessions before the
window's starting close through its last close: news precedes the price reaction (POWL: JPMorgan downgrade
on 12/2, close 12/3 up, fell 13.1% by 12/8; the flag counted only two target-recap articles). Analyst-note
articles (`analysis.analyst_note`, set by Step 6) restate analyst opinion and are not evidence of good news.
"""

SENTIMENT_MIN = 0.3          # sentiment of the drop-period articles must be above this ("clearly positive")
STRONG_RETURN_3D = -0.10     # 3-session return at or below this: strong tier
MILD_RETURN_3D = -0.07       # at or below this AND volume_ratio >= MILD_VOLUME_RATIO: mild tier
MILD_VOLUME_RATIO = 2.0
MIN_DROP_CONFIDENCE = 0.6    # summed confidence of the window's counted articles: one weak article (0.45) is too thin
RECOVERY_TOLERANCE = 0.02    # latest close within 2% of (or above) the window's starting close: recovered, no flag
CATALYST_SENTIMENT = -0.3    # a counted article at or below this explains a drop
CATALYST_LOOKBACK = 3        # sessions before the window's starting close in which a catalyst still counts
LOOKBACK = 5                 # rolling 3-session windows examined, newest first
BASELINE_BARS = 20           # volume baseline: the 20 bars before the window
MIN_BASELINE_BARS = 10


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v


def _volume_ratio(bars: list, i: int):
    """max volume of bars i-2..i over the mean of the prior 20 bars; None if baseline thin."""
    baseline = [b.get("v") for b in bars[max(0, i - 2 - BASELINE_BARS):i - 2]]
    baseline = [v for v in baseline if _num(v) and v > 0]
    if len(baseline) < MIN_BASELINE_BARS:
        return None
    window = [b.get("v") for b in bars[i - 2:i + 1] if _num(b.get("v"))]
    if not window:
        return None
    return max(window) / (sum(baseline) / len(baseline))


def _day(article) -> str:
    return str(article.get("published_at") or "")[:10]


def drop_period_sentiment(articles: list, start: str, end: str):
    """(confidence-weighted sentiment, article count, summed confidence) of the counted articles published
    from `start` to `end` (dates, inclusive), or (None, 0, 0.0) when there is none. Counted = relevant, dated, not a
    duplicate (Step 6 sets analysis["counted"]) and not an analyst note."""
    total = weight = 0.0
    count = 0
    for a in articles or []:
        an = a.get("analysis") or {}
        day = _day(a)
        if not an.get("counted") or an.get("analyst_note") or not (start <= day <= end):
            continue
        s, c = an.get("sentiment"), an.get("confidence")
        if not (_num(s) and _num(c)) or c <= 0:
            continue
        total += s * c
        weight += c
        count += 1
    return (round(total / weight, 3), count, round(weight, 3)) if weight else (None, 0, 0.0)


def has_negative_catalyst(articles: list, catalyst_dates, start: str, end: str) -> bool:
    """True when a downgrade / target cut (`catalyst_dates`, YYYY-MM-DD) or a counted article with
    sentiment <= CATALYST_SENTIMENT is dated from `start` to `end` inclusive."""
    for d in catalyst_dates or []:
        if isinstance(d, str) and start <= d[:10] <= end:
            return True
    for a in articles or []:
        an = a.get("analysis") or {}
        s = an.get("sentiment")
        if an.get("counted") and _num(s) and s <= CATALYST_SENTIMENT and start <= _day(a) <= end:
            return True
    return False
def news_price_divergence(bars: list, articles: list, lookback: int = LOOKBACK, catalyst_dates=None):
    """
    Return the divergence dict when positive news meets a sharp price drop, else None.
    Examines the last `lookback` rolling 3-session windows (so a flag stays lit for
    several sessions after the drop). A window qualifies when its 3-session return is at the
    strong or mild threshold AND the articles published during that window are clearly
    positive and no negative catalyst explains the drop (see module docstring). Picks the strongest qualifying window: strong tier first, then the lowest return.
    """
    bars = [b for b in (bars or []) if isinstance(b, dict) and _num(b.get("c")) and b["c"] > 0
            and isinstance(b.get("d"), str)]
    if len(bars) < 4:
        return None
    best = None
    for i in range(max(3, len(bars) - lookback), len(bars)):
        r3 = round(bars[i]["c"] / bars[i - 3]["c"] - 1, 6)  # rounded so -10.0% sits exactly on the threshold
        ratio = _volume_ratio(bars, i)
        if r3 <= STRONG_RETURN_3D:
            tier = "strong"
        elif r3 <= MILD_RETURN_3D and ratio is not None and ratio >= MILD_VOLUME_RATIO:
            tier = "mild"
        else:
            continue
        sentiment, count, evidence = drop_period_sentiment(articles, bars[i - 3]["d"], bars[i]["d"])
        if sentiment is None or sentiment <= SENTIMENT_MIN or evidence < MIN_DROP_CONFIDENCE:
            continue
        if bars[-1]["c"] >= bars[i - 3]["c"] * (1 - RECOVERY_TOLERANCE):
            continue
        if has_negative_catalyst(articles, catalyst_dates, bars[max(0, i - 3 - CATALYST_LOOKBACK)]["d"], bars[i]["d"]):
            continue
        key = (tier == "strong", -r3)
        if best is None or key > best[0]:
            best = (key, tier, r3, ratio, i, sentiment, count)
    if best is None:
        return None
    _, tier, r3, ratio, i, sentiment, count = best
    return {
        "flag": True,
        "tier": tier,
        "return_3d": round(r3, 4),
        "return_1d": round(bars[-1]["c"] / bars[-2]["c"] - 1, 4),
        "return_since": round(bars[-1]["c"] / bars[i]["c"] - 1, 4),
        "volume_ratio": round(ratio, 2) if ratio is not None else None,
        "sentiment": sentiment,
        "news_count": count,
        "as_of": bars[-1]["d"],
        "drop_start": bars[i - 3]["d"],
        "trigger_date": bars[i]["d"],
    }
