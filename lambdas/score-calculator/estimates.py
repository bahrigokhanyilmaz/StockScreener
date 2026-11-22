"""
Analyst-estimate snapshot helpers — pure functions, no I/O.

build_estimates_snapshot() condenses the FMP analyst-estimates rows and the
parsed price targets (already fetched by enrichment) into a compact
map that is stored daily so estimate REVISIONS can be measured later.

eps_revision_pct() compares two snapshots by fiscal period end (not position),
so a fiscal-year rollover compares like with like.

Missing data is None, never 0. A genuine EPS of 0.0 is kept.

This is the copy of record. It is vendored byte-identical into
lambdas/enrichment/ and lambdas/score-calculator/.
"""


def _num(v):
    """float(v) for real numbers (bool excluded); None otherwise."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    return None


def _count(v):
    n = _num(v)
    return int(n) if n is not None else None


def _period_end(entry):
    d = entry.get("date") if isinstance(entry, dict) else None
    return d[:10] if isinstance(d, str) and len(d) >= 10 else None


def has_estimate_data(snapshot) -> bool:
    """True if the snapshot carries any real value besides its fetched_at stamp."""
    return isinstance(snapshot, dict) and any(
        v is not None for k, v in snapshot.items() if k != "fetched_at")


def build_estimates_snapshot(estimates, targets, fetched_at: str) -> dict:
    """
    estimates: list of future annual estimates, nearest first (fy1 = [0], fy2 = [1]).
    targets:   analyst.parse_price_targets() result: {target, count, window_days}
               (newest target per firm inside the window).
    fetched_at: ISO UTC timestamp of the FMP fetch.
    """
    ests = estimates if isinstance(estimates, list) else []
    tg = targets if isinstance(targets, dict) else {}

    def entry(i):
        return ests[i] if i < len(ests) and isinstance(ests[i], dict) else {}

    fy1, fy2 = entry(0), entry(1)

    avg = _num(tg.get("target"))
    cnt = _count(tg.get("count"))
    days = _count(tg.get("window_days"))
    if avg is None:
        cnt, window = None, None
    else:
        window = f"{days}d" if days else None
    return {
        "fetched_at": fetched_at,
        "eps_fy1": _num(fy1.get("epsAvg")),
        "eps_fy1_period_end": _period_end(fy1),
        "eps_fy1_analysts": _count(fy1.get("numAnalystsEps")),
        "eps_fy2": _num(fy2.get("epsAvg")),
        "eps_fy2_period_end": _period_end(fy2),
        "eps_fy2_analysts": _count(fy2.get("numAnalystsEps")),
        "revenue_fy1": _num(fy1.get("revenueAvg")),
        "target_price_avg": avg,
        "target_price_count": cnt,
        "target_price_window": window,
    }


def eps_revision_pct(prev, curr) -> dict:
    """
    Percent change in forward EPS between two snapshots, matched by period end.
    Returns {"fy1": pct|None, "fy2": pct|None}. Never raises.
    """
    out = {"fy1": None, "fy2": None}
    if not isinstance(prev, dict) or not isinstance(curr, dict):
        return out
    try:
        prev_by_period = {}
        for k in ("fy1", "fy2"):
            pe = prev.get(f"eps_{k}_period_end")
            if pe:
                prev_by_period[pe] = prev.get(f"eps_{k}")
        for k in ("fy1", "fy2"):
            pe = curr.get(f"eps_{k}_period_end")
            if not pe or pe not in prev_by_period:
                continue
            base, now = _num(prev_by_period[pe]), _num(curr.get(f"eps_{k}"))
            if base is None or now is None or base <= 0:
                continue
            out[k] = round((now - base) / base * 100, 2)
    except Exception:
        return {"fy1": None, "fy2": None}
    return out


def revision_baseline(snapshots_by_date, today, days):
    """
    (date, snapshot) of the newest stored snapshot dated on or before today - days,
    or None when there is none. snapshots_by_date: {"YYYY-MM-DD": snapshot}; today is
    an ISO date string. Keys that are not ISO dates are ignored.
    """
    from datetime import date, timedelta
    if not isinstance(snapshots_by_date, dict):
        return None
    try:
        cutoff = (date.fromisoformat(str(today)[:10]) - timedelta(days=days)).isoformat()
    except ValueError:
        return None
    ok = []
    for d, snap in snapshots_by_date.items():
        try:
            date.fromisoformat(str(d)[:10])
        except ValueError:
            continue
        if str(d)[:10] <= cutoff and isinstance(snap, dict):
            ok.append(str(d)[:10])
    if not ok:
        return None
    best = max(ok)
    return best, snapshots_by_date[best]


REVISION_CUT_PCT = -5.0
MIN_REVISION_ANALYSTS = 2


def _analysts_at(snapshot, period_end):
    for k in ("fy1", "fy2"):
        if snapshot.get(f"eps_{k}_period_end") == period_end:
            return _count(snapshot.get(f"eps_{k}_analysts"))
    return None


def _revision(base, curr, key):
    """FY revision percent, None unless >= 2 analysts stand behind both snapshots for that period."""
    if not base:
        return None
    period = curr.get(f"eps_{key}_period_end")
    pct = eps_revision_pct(base, curr)[key]
    if pct is None:
        return None
    for snap in (base, curr):
        n = _analysts_at(snap, period)
        if n is None or n < MIN_REVISION_ANALYSTS:
            return None
    return pct


def compute_eps_revision(snapshots_by_date, current, today, prior=None):
    """
    EPS revisions of `current` vs the 7-day and 30-day baselines (newest stored
    snapshot dated on or before today-7 / today-30), matched by fiscal period end.
    Returns {fy1_7d, fy2_7d, fy1_30d, fy2_30d, base_7d_date, base_30d_date, new_cut}
    or None when no baseline exists. new_cut: fy1_7d <= -5 and the prior run's
    fy1_7d (prior = previous stored eps_revision) was absent or above -5.
    """
    if not isinstance(current, dict):
        return None
    b7 = revision_baseline(snapshots_by_date, today, 7)
    b30 = revision_baseline(snapshots_by_date, today, 30)
    if b7 is None and b30 is None:
        return None
    out = {"base_7d_date": b7[0] if b7 else None, "base_30d_date": b30[0] if b30 else None}
    for label, base in (("7d", b7), ("30d", b30)):
        for key in ("fy1", "fy2"):
            out[f"{key}_{label}"] = _revision(base[1] if base else None, current, key)
    prior_7d = _num(prior.get("fy1_7d")) if isinstance(prior, dict) else None
    out["new_cut"] = bool(out["fy1_7d"] is not None and out["fy1_7d"] <= REVISION_CUT_PCT
                          and (prior_7d is None or prior_7d > REVISION_CUT_PCT))
    return out


def eps_revision_adjustment(revision):
    """
    (adjustment, detail) in [-5, +2] from FY1 revisions. r = the lower of the 7d and
    30d revision: r <= -3 gives max(-5, r/2); otherwise a 30d revision >= +5 gives
    min(+2, rev_30d/5); otherwise 0. No revision data gives 0.
    """
    if not isinstance(revision, dict):
        return 0.0, None
    r7, r30 = _num(revision.get("fy1_7d")), _num(revision.get("fy1_30d"))
    known = [r for r in (r7, r30) if r is not None]
    if not known:
        return 0.0, None
    low = min(known)
    if low <= -3:
        return round(max(-5.0, low / 2), 2), {"fy1_7d": r7, "fy1_30d": r30, "rule": "cut"}
    if r30 is not None and r30 >= 5:
        return round(min(2.0, r30 / 5), 2), {"fy1_7d": r7, "fy1_30d": r30, "rule": "raise"}
    return 0.0, {"fy1_7d": r7, "fy1_30d": r30, "rule": "none"}
