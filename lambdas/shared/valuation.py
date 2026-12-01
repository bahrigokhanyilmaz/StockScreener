"""
Valuation helpers: pure functions, no I/O.

Estimate rows are FMP analyst-estimates annual rows (`date` = fiscal year end,
epsAvg, revenueAvg, numAnalystsEps, numAnalystsRevenue). "Future" rows end after
today; the newest row that already ended is the base for growth.

Thin rule: a row feeds a hard filter only when at least 2 analysts contribute and
the value is positive. Anything else is None (Missing Data = FAIL downstream).

recompute_valuation() re-prices stored inputs on one price; recheck_hard_filters()
applies the price-dependent hard filters exactly as stock-screener screen_stock does.

This is the copy of record. It is vendored byte-identical into
lambdas/enrichment/ and lambdas/score-calculator/.
"""
from datetime import date

MIN_ANALYSTS = 2
BASE_MAX_AGE_DAYS = 400
FY1_ONLY_MIN_DAYS = 180

PE_DEFAULT_MAX = 50
PEG_MAX = 1.0
PFCF_MAX = 20


def _num(v):
    if isinstance(v, bool) or v is None:
        return None
    return float(v) if isinstance(v, (int, float)) else None


def _day(s):
    try:
        return date.fromisoformat(str(s)[:10])
    except (TypeError, ValueError):
        return None


def days_to_fye(row_date, today) -> int:
    return (_day(row_date) - _day(today)).days


def is_thin(row, kind) -> bool:
    """True when the row cannot feed a hard filter. kind: "eps" or "revenue"."""
    if not isinstance(row, dict):
        return True
    val_key, n_key = ("epsAvg", "numAnalystsEps") if kind == "eps" else ("revenueAvg", "numAnalystsRevenue")
    val, n = _num(row.get(val_key)), _num(row.get(n_key))
    return val is None or val <= 0 or n is None or n < MIN_ANALYSTS


def split_rows(rows, today):
    """(past newest-first, future nearest-first) from rows in any order; rows without a date are dropped."""
    t = _day(today)
    dated = sorted((r for r in (rows or []) if isinstance(r, dict) and _day(r.get("date"))),
                   key=lambda r: r["date"][:10])
    past = [r for r in dated if _day(r["date"]) <= t]
    future = [r for r in dated if _day(r["date"]) > t]
    return past[::-1], future


def eps_ntm(future, today):
    """
    Next-twelve-month EPS as (value, basis). Blend of FY1 and FY2 weighted by how
    much of the next 365 days FY1 covers; FY1 alone when FY2 is thin and FY1 ends
    at least 180 days out; otherwise (None, None).
    """
    if not future or is_thin(future[0], "eps"):
        return None, None
    fy1 = future[0]
    days = days_to_fye(fy1["date"], today)
    if len(future) > 1 and not is_thin(future[1], "eps"):
        w = min(1.0, max(0.0, days / 365))
        return round(w * fy1["epsAvg"] + (1 - w) * future[1]["epsAvg"], 4), "blend"
    if days >= FY1_ONLY_MIN_DAYS:
        return float(fy1["epsAvg"]), "fy1"
    return None, None


def est_lt_growth_cagr(past, future, today):
    """
    EPS CAGR on a consensus basis. Base: newest past row with epsAvg > 0 ending
    within 400 days, else FY1 (which must pass the thin rule). Endpoint: the
    furthest of the first three future rows that passes the thin rule and is FY2
    or later. None when no endpoint qualifies.
    """
    if not future:
        return None
    t = _day(today)
    base = next((r for r in (past or [])
                 if (_num(r.get("epsAvg")) or 0) > 0 and (t - _day(r["date"])).days <= BASE_MAX_AGE_DAYS), None)
    if base is None:
        base = future[0] if not is_thin(future[0], "eps") else None
    if base is None:
        return None
    end = None
    for i in range(min(3, len(future)) - 1, 0, -1):
        if not is_thin(future[i], "eps"):
            end = future[i]
            break
    if end is None:
        return None
    years = (_day(end["date"]) - _day(base["date"])).days / 365.25
    if years <= 0:
        return None
    try:
        g = (end["epsAvg"] / base["epsAvg"]) ** (1 / years) - 1
    except (ZeroDivisionError, OverflowError):
        return None
    return None if isinstance(g, complex) else round(g, 4)


def est_lt_revenue_growth(future):
    """Revenue CAGR from the nearest to the furthest of the first five future rows that pass the thin rule (>= 1 year apart)."""
    rows = [r for r in (future or [])[:5] if not is_thin(r, "revenue")]
    if len(rows) < 2:
        return None
    years = (_day(rows[-1]["date"]) - _day(rows[0]["date"])).days / 365.25
    if years < 1:
        return None
    g = (rows[-1]["revenueAvg"] / rows[0]["revenueAvg"]) ** (1 / years) - 1
    return None if isinstance(g, complex) else round(g, 4)


def thin_fields(future, values) -> list:
    """
    Names of estimate-derived fields that are None only because analyst coverage
    is thin: some row has a positive estimate but none qualifies.
    values: {"forward_pe", "est_lt_growth", "est_lt_revenue_growth"} as computed.
    """
    out = []
    rows = future or []
    has_eps = any((_num(r.get("epsAvg")) or 0) > 0 for r in rows[:3])
    has_rev = any((_num(r.get("revenueAvg")) or 0) > 0 for r in rows[:5])
    if values.get("forward_pe") is None and has_eps:
        out.append("forward_pe")
    if values.get("est_lt_growth") is None and has_eps:
        out.append("est_lt_growth")
    if values.get("est_lt_revenue_growth") is None and has_rev:
        out.append("est_lt_revenue_growth")
    return out


def forward_peg(forward_pe, growth):
    """forward_pe / (growth * 100); None unless both are positive."""
    if forward_pe is None or forward_pe <= 0 or growth is None or growth <= 0:
        return None
    return round(forward_pe / (growth * 100), 2)


def _ratio(price, per_share):
    p, d = _num(price), _num(per_share)
    return round(p / d, 2) if p and p > 0 and d and d > 0 else None


def _cap_ratio(price, shares, total):
    """Market cap / a whole-company total (price x all shares / dollars), or None."""
    p, n, t = _num(price), _num(shares), _num(total)
    return round(p * n / t, 2) if p and p > 0 and n and n > 0 and t and t > 0 else None


def recompute_valuation(inputs, price) -> dict:
    """
    Price-dependent metrics from stored inputs on one price.
    inputs: eps_ttm, eps_ntm, est_lt_growth, fcf_ttm_fmp, revenue_ttm_fmp, shares_implied,
    fcf_per_share_fmp, revenue_per_share_fmp, analyst_target_price. Missing/non-positive -> None.
    P/FCF and P/S are market cap / the whole company's FCF or revenue (as FMP computes them). A
    per-share division is only the fallback when a total is missing: FMP's per-share FCF and revenue
    divide by the listed shares only, which halves P/FCF for a company whose founders hold a second,
    unlisted share class (FLOC: price / FCF per share 4.07, market cap / FCF 8.53).
    target_price_upside is a fraction ((target - price) / price).
    """
    inputs = inputs or {}
    forward_pe = _ratio(price, inputs.get("eps_ntm"))
    target = _num(inputs.get("analyst_target_price"))
    p = _num(price)
    upside = round((target - p) / p, 4) if p and p > 0 and target and target > 0 else None
    return {
        "pe_ratio": _ratio(price, inputs.get("eps_ttm")),
        "forward_pe": forward_pe,
        "peg_ratio": forward_peg(forward_pe, _num(inputs.get("est_lt_growth"))),
        "price_to_fcf": (_cap_ratio(price, inputs.get("shares_implied"), inputs.get("fcf_ttm_fmp"))
                         if _num(inputs.get("fcf_ttm_fmp")) is not None and _num(inputs.get("shares_implied"))
                         else _ratio(price, inputs.get("fcf_per_share_fmp"))),
        "price_to_sales": (_cap_ratio(price, inputs.get("shares_implied"), inputs.get("revenue_ttm_fmp"))
                           if _num(inputs.get("revenue_ttm_fmp")) is not None and _num(inputs.get("shares_implied"))
                           else _ratio(price, inputs.get("revenue_per_share_fmp"))),
        "target_price_upside": upside,
    }


def recheck_hard_filters(values, pe_industry_median) -> list:
    """
    Names of failed price-dependent hard filters (pe_ratio, peg_ratio, price_to_fcf),
    mirroring screen_stock: None fails; P/E must be in (0, industry median) when the median is
    known, else <= 50; PEG <= 1.0; P/FCF <= 20.
    """
    values = values or {}
    failed = []
    pe = values.get("pe_ratio")
    if pe is None:
        failed.append("pe_ratio")
    elif pe_industry_median is not None:
        if not (pe > 0 and pe < pe_industry_median):
            failed.append("pe_ratio")
    elif not pe <= PE_DEFAULT_MAX:
        failed.append("pe_ratio")
    peg = values.get("peg_ratio")
    if peg is None or not peg <= PEG_MAX:
        failed.append("peg_ratio")
    pfcf = values.get("price_to_fcf")
    if pfcf is None or not pfcf <= PFCF_MAX:
        failed.append("price_to_fcf")
    return failed
