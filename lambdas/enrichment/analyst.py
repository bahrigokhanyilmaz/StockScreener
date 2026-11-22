"""
Analyst grade and price-target parsing: pure functions, no I/O.

parse_grades(): FMP /stable/grades rows -> recommendation (1-5, mean of each firm's
newest grade inside a 365-day window) + the grade changes of the last 90 days.
The endpoint returns the full history, so nothing here depends on a row limit.

parse_price_targets(): FMP /stable/price-target-news rows -> mean of each firm's
newest target inside a 90-day window, plus per-firm change events. A row is kept
only when it is about this company (the feed attaches other companies' notes to a
ticker, e.g. a "Galaxy Digital (GLXY)" note under HLIO).

Missing data is None / 0 firms, never a stale or invented value.

This is the copy of record. It is vendored byte-identical into
lambdas/enrichment/ and lambdas/score-calculator/.
"""
import re
from datetime import date, timedelta

GRADE_MAP = {
    # Strong Buy
    "strong buy": 1, "strong-buy": 1, "top pick": 1,
    "outperform": 1.5, "overweight": 1.5,
    # Buy
    "buy": 2, "positive": 2, "accumulate": 2, "sector outperform": 2,
    "market outperform": 2, "add": 2,
    # Hold
    "hold": 3, "neutral": 3, "equal-weight": 3, "equal weight": 3,
    "market perform": 3, "sector perform": 3, "in-line": 3, "in line": 3,
    "perform": 3, "sector weight": 3, "peer perform": 3, "market weight": 3,
    # Sell
    "sell": 4, "underperform": 4, "underweight": 4, "reduce": 4,
    "negative": 4, "sector underperform": 4, "market underperform": 4,
    # Strong Sell
    "strong sell": 5,
}

CHANGE_ACTIONS = {"upgrade", "downgrade", "initiate", "initiated", "initialise", "initialize"}
CUT_PCT = -10.0
RAISE_PCT = 10.0

_LEGAL_SUFFIXES = {
    "inc", "corp", "corporation", "co", "company", "ltd", "limited", "plc",
    "llc", "lp", "holdings", "nv", "sa", "ag",
}
_PAREN_TICKER = re.compile(r"\(([A-Z][A-Z.]{0,5})\)")


def _day(s):
    """date from the first 10 chars of an ISO string; None if unparseable."""
    try:
        return date.fromisoformat(str(s)[:10])
    except (TypeError, ValueError):
        return None


def _plain(text) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (text or "").lower().replace(".", "")).split())


def _core_name(company_name) -> str:
    tokens = _plain(company_name).split()
    while tokens and tokens[-1] in _LEGAL_SUFFIXES:
        tokens.pop()
    return " ".join(tokens)


def _firm_key(name) -> str:
    return " ".join(str(name or "").lower().split())


def _num(v):
    if isinstance(v, bool) or v is None:
        return None
    return float(v) if isinstance(v, (int, float)) else None


def parse_grades(rows, today, window_days=365, action_days=90) -> dict:
    """
    Returns {recommendation, firm_count, grades, actions, unmapped}.
    grades: newest grade per firm inside the window: {firm, grade, score, date}
    (score None when the grade string is not in GRADE_MAP; listed in `unmapped`).
    actions: upgrades/downgrades/initiations in the last `action_days`, newest first.
    """
    out = {"recommendation": None, "firm_count": 0, "grades": [], "actions": [], "unmapped": []}
    t = _day(today)
    if t is None or not isinstance(rows, list):
        return out
    cutoff = t - timedelta(days=window_days)
    action_cutoff = t - timedelta(days=action_days)

    dated = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        d = _day(r.get("date"))
        firm = r.get("gradingCompany")
        if d is None or not firm or d > t:
            continue
        dated.append((d, r))
    dated.sort(key=lambda x: x[0], reverse=True)  # stable: same-day rows keep feed order

    newest = {}
    for d, r in dated:
        if d < cutoff:
            break
        newest.setdefault(_firm_key(r["gradingCompany"]), (d, r))

    scores, unmapped = [], []
    for d, r in newest.values():
        grade = (r.get("newGrade") or "").strip()
        score = GRADE_MAP.get(grade.lower())
        out["grades"].append({"firm": r["gradingCompany"], "grade": grade, "score": score, "date": d.isoformat()})
        if score is None:
            if grade and grade not in unmapped:
                unmapped.append(grade)
        else:
            scores.append(score)
    out["grades"].sort(key=lambda g: (g["date"], g["firm"]), reverse=True)
    out["firm_count"] = len(scores)
    out["recommendation"] = round(sum(scores) / len(scores), 2) if scores else None
    out["unmapped"] = unmapped

    for d, r in dated:
        if d < action_cutoff:
            break
        if str(r.get("action") or "").lower() in CHANGE_ACTIONS:
            out["actions"].append({"firm": r["gradingCompany"], "from": r.get("previousGrade"),
                                   "to": r.get("newGrade"), "action": str(r["action"]).lower(),
                                   "date": d.isoformat()})
    return out


def _about_company(title, symbol, core) -> bool:
    title = title or ""
    named = _PAREN_TICKER.findall(title)
    if any(n != symbol for n in named):
        return False
    if symbol in named:
        return True
    return bool(core) and bool(re.search(r"\b" + re.escape(core) + r"\b", _plain(title)))


def parse_price_targets(rows, symbol, company_name, today, window_days=90) -> dict:
    """
    Returns {target, count, window_days, targets, changes}.
    targets: newest kept row per firm inside the window: {firm, target, date}.
    changes: per-firm newest-vs-previous kept row, dated inside the window:
             {firm, from_target, to_target, pct, date} (pct is percent, e.g. -23.53).
    No firm in the window -> target None, count 0.
    """
    out = {"target": None, "count": 0, "window_days": window_days, "targets": [], "changes": []}
    t = _day(today)
    if t is None or not isinstance(rows, list):
        return out
    core = _core_name(company_name)
    cutoff = t - timedelta(days=window_days)

    kept = []
    for r in rows:
        if not isinstance(r, dict) or r.get("symbol") != symbol:
            continue
        price, d, firm = _num(r.get("priceTarget")), _day(r.get("publishedDate")), r.get("analystCompany")
        if price is None or price <= 0 or d is None or d > t or not firm:
            continue
        if not _about_company(r.get("newsTitle"), symbol, core):
            continue
        kept.append((d, _firm_key(firm), firm, price))
    kept.sort(key=lambda x: x[0], reverse=True)

    by_firm = {}
    for d, key, firm, price in kept:
        by_firm.setdefault(key, []).append((d, firm, price))

    prices = []
    for rows_f in by_firm.values():
        d, firm, price = rows_f[0]
        if d >= cutoff:
            prices.append(price)
            out["targets"].append({"firm": firm, "target": price, "date": d.isoformat()})
            if len(rows_f) > 1 and rows_f[1][2] > 0:
                prev = rows_f[1][2]
                if price != prev:
                    out["changes"].append({"firm": firm, "from_target": prev, "to_target": price,
                                           "pct": round((price - prev) / prev * 100, 2), "date": d.isoformat()})
    out["targets"].sort(key=lambda x: (x["date"], x["firm"]), reverse=True)
    out["changes"].sort(key=lambda x: (x["date"], x["firm"]), reverse=True)
    out["count"] = len(prices)
    out["target"] = round(sum(prices) / len(prices), 2) if prices else None
    return out
