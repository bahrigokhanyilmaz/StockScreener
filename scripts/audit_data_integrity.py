"""
Data-integrity audit for the live DynamoDB table.

Checks every tracked stock against the invariants the pipeline documents:
hard filters (with overrides), sanity ranges, PEG<->forward-PE consistency,
market-cap floor, data recency, first_tracked presence — plus orphan items and
industry P/E coverage.

Usage:
    .venv/bin/python3 scripts/audit_data_integrity.py            # human-readable report
    .venv/bin/python3 scripts/audit_data_integrity.py --json     # machine-readable

Exit code: 0 if no HIGH/MED issues, 1 otherwise (so it can gate CI / hooks).

The core logic lives in audit_tracked_stocks() so tests can call it directly
against a mocked table.
"""
import os
import sys
import json
from datetime import datetime, timezone

import boto3
from boto3.dynamodb.conditions import Attr

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lambdas", "shared"))
from market_time import (  # noqa: E402
    is_bar_final, latest_final_session_date, new_york_date, parse_utc_iso, previous_weekday,
)
from news_text import NEWS_MAX_AGE_DAYS, article_age_days, published_utc  # noqa: E402
from freshness import industry_avg_stale, stale_report  # noqa: E402

# A stored as-of date older than this is stale. 4 days = a long weekend (Fri run, Tue close) with no missed run.
NEWS_AS_OF_MAX_DAYS = 4


def _f(v):
    return float(v) if v is not None else None


def audit_tracked_stocks(latest_items, today=None, price_bars_by_symbol=None, now_utc=None,
                         price_meta_by_symbol=None):
    """
    Pure function: given the list of LATEST items, return a list of issues.
    Each issue is a dict: {severity, symbol, message}. No AWS calls here so it's
    unit-testable.

    Severities:
      HIGH/MED/LOW — invariant violations (gate the audit, exit 1).
      ODD          — advisory plausibility warnings (internally-consistent but
                     suspicious values, e.g. divergent P/E, price outside its
                     30-day range). These NEVER gate; they just surface oddities
                     that may indicate bad source data.

    price_bars_by_symbol: optional {symbol: [bar,...]} for range checks.
    now_utc: audit time for the bar-finality checks (default: current time).
    price_meta_by_symbol: optional {symbol: {"fetched_at", "last_final_date"}} from
        the PRICE_HISTORY#{sym}/DAILY item; used to judge newest-bar finality.
    """
    if today is None:
        today = datetime.now(timezone.utc).date()
    price_bars_by_symbol = price_bars_by_symbol or {}
    price_meta_by_symbol = price_meta_by_symbol or {}
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    issues = []

    def flag(sym, sev, msg):
        issues.append({"severity": sev, "symbol": sym, "message": msg})

    for s in latest_items:
        sym = s.get("symbol")
        peg = _f(s.get("peg_ratio")); pe = _f(s.get("pe_ratio")); fpe = _f(s.get("forward_pe"))
        de = _f(s.get("debt_to_equity")); icr = _f(s.get("interest_coverage_ratio")); qr = _f(s.get("quick_ratio"))
        om = _f(s.get("operating_margin")); revg = _f(s.get("revenue_growth_yoy")); fwd_revg = _f(s.get("est_lt_revenue_growth"))
        lt = _f(s.get("est_lt_growth")); price = _f(s.get("price")); mc = _f(s.get("market_cap")); pfcf = _f(s.get("price_to_fcf"))
        inv = _f(s.get("investability_score")); fund = _f(s.get("fundamental_score"))
        sent = _f(s.get("sentiment_score")); comp = _f(s.get("competition_score"))
        ft = s.get("first_tracked"); lu = s.get("last_updated")
        status = s.get("tracking_status")

        # --- HARD FILTERS ---
        # Only ACTIVE stocks must satisfy every hard filter. GRACE stocks are, by
        # definition, ones that stopped passing — they're EXPECTED to breach a
        # filter while they wind down, so checking them here is a false positive.
        if status == "ACTIVE":
            if peg is None:
                flag(sym, "HIGH", "PEG blank but ACTIVE (should fail: missing=FAIL)")
            elif peg > 1.0:
                flag(sym, "HIGH", f"PEG={peg} > 1.0 but ACTIVE")
            if fwd_revg is None:
                flag(sym, "HIGH", "forward revenue growth blank but ACTIVE")
            elif fwd_revg <= 0:
                flag(sym, "HIGH", f"forward revenue growth={fwd_revg} <= 0 but ACTIVE")
            if de is not None and de > 1.0 and not (icr is not None and icr > 3.0):
                flag(sym, "HIGH", f"D/E={de} > 1.0 and ICR override not met (ICR={icr})")
            if qr is None:
                flag(sym, "MED", "quick_ratio blank")
            elif qr < 1.0:
                flag(sym, "HIGH", f"quick_ratio={qr} < 1.0 but ACTIVE")
            if om is not None and om <= 0 and not (revg is not None and revg > 0.20):
                flag(sym, "HIGH", f"operating_margin={om} <= 0 and rev-growth override not met (revg={revg})")
            if pfcf is None:
                flag(sym, "MED", "price_to_fcf blank")
            elif pfcf > 20 or pfcf < 0:
                flag(sym, "HIGH", f"price_to_fcf={pfcf} fails <20 but ACTIVE")

        # --- SANITY RANGES ---
        if price is None or price <= 0:
            flag(sym, "HIGH", f"price invalid: {price}")
        if mc is not None and mc < 150_000_000:
            flag(sym, "MED", f"market_cap {mc:.0f} below 150M floor")
        if pe is not None and (pe < 0 or pe > 500):
            flag(sym, "MED", f"pe_ratio out of range: {pe}")
        if inv is None or not (0 <= inv <= 100):
            flag(sym, "MED", f"investability_score out of range: {inv}")
        if fund is None or not (0 <= fund <= 100):
            flag(sym, "MED", f"fundamental_score out of range: {fund}")
        if sent is not None and not (-1 <= sent <= 1):
            flag(sym, "LOW", f"sentiment_score (raw) out of [-1,1]: {sent}")
        if comp is not None and not (1 <= comp <= 5):
            flag(sym, "MED", f"competition_score out of [1,5]: {comp}")

        # --- CONSISTENCY ---
        if peg is not None and fpe is not None and lt is not None and lt > 0:
            exp = round(fpe / (lt * 100), 2)
            if abs(exp - peg) > 0.02:
                flag(sym, "MED", f"PEG={peg} inconsistent with forward_pe/(lt*100)={exp}")

        # --- CALC VERSION 2: one price basis, analyst and thin-coverage rules ---
        if s.get("calc_version") != 2:
            flag(sym, "MED", f"calc_version={s.get('calc_version')} (expected 2: row not rewritten by the new Step 7)")
        vp = _f(s.get("valuation_price"))
        if vp is None or vp <= 0:
            flag(sym, "MED", "valuation_price missing (valuation not recomputed on the canonical price)")
        else:
            if price is not None and price > 0 and abs(vp - price) / price > 0.005:
                flag(sym, "MED", f"valuation_price {vp} != price {price}")
            eps_ntm = _f(s.get("eps_ntm"))
            if fpe is not None and eps_ntm is not None and eps_ntm > 0:
                exp_fpe = vp / eps_ntm
                if abs(exp_fpe - fpe) / exp_fpe > 0.01:
                    flag(sym, "MED", f"forward_pe={fpe} != valuation_price/eps_ntm={exp_fpe:.2f}")
            target = _f(s.get("analyst_target_price")); upside = _f(s.get("target_price_upside"))
            if target is not None and upside is not None:
                exp_up = (target - vp) / vp
                if abs(exp_up - upside) > 0.01:
                    flag(sym, "MED", f"target_price_upside={upside} != (target-valuation_price)/valuation_price={exp_up:.4f}")
        if s.get("analyst_target_price") is not None:
            tc = _f(s.get("analyst_target_count"))
            if tc is None or tc < 1:
                flag(sym, "MED", f"analyst_target_price set but analyst_target_count={tc}")
        for name in (s.get("estimate_thin") or []):
            if s.get(name) is not None:
                flag(sym, "HIGH", f"{name} is set but listed in estimate_thin (thin coverage must leave it empty)")

        # --- RECENCY / METADATA ---
        if lu:
            try:
                lud = datetime.fromisoformat(str(lu).replace("Z", "+00:00")).date()
                if (today - lud).days > 4:
                    flag(sym, "MED", f"last_updated stale: {lud}")
            except (ValueError, TypeError):
                flag(sym, "LOW", f"unparseable last_updated: {lu}")
        if not ft:
            flag(sym, "MED", "first_tracked missing")

        # --- ODD: advisory plausibility (never gates) ---
        # Trailing vs forward P/E wildly divergent — usually a data error on one.
        if pe is not None and fpe is not None and pe > 0 and fpe > 0:
            ratio = max(pe, fpe) / min(pe, fpe)
            if ratio >= 3.0:
                flag(sym, "ODD", f"trailing P/E ({pe}) and forward P/E ({fpe}) differ {ratio:.1f}x")
        # Market cap should be roughly price * shares; if price is tiny but mc huge
        # (or vice versa) it hints at a stale/mismatched field. Loose bounds only.
        if price is not None and mc is not None and price > 0:
            if price < 1 and mc > 10_000_000_000:
                flag(sym, "ODD", f"sub-$1 price ({price}) with >$10B market cap ({mc:.0f})")
            if price > 1000 and mc < 300_000_000:
                flag(sym, "ODD", f">$1000 price ({price}) with <$300M market cap ({mc:.0f})")
        # Current price outside its own 30-day OHLCV range — price vs history mismatch.
        bars = price_bars_by_symbol.get(sym) or []
        closes = [_f(b.get("c")) for b in bars if b.get("c") is not None]
        closes = [c for c in closes if c is not None]
        if price is not None and price > 0 and len(closes) >= 5:
            lo, hi = min(closes), max(closes)
            # Allow 15% slack beyond the observed range (a fresh close can exceed it).
            if price < lo * 0.85 or price > hi * 1.15:
                flag(sym, "ODD", f"price {price} outside 30d range [{lo:.2f}, {hi:.2f}] (+/-15% slack)")
        # Price must match the latest price-history bar close — they come from the
        # same series now. A mismatch means Price/"Since Mark" and "Daily" would
        # disagree (the MU 855.10-vs-797.64 bug). Bars are stored date-ascending.
        if price is not None and price > 0 and bars:
            latest_bar_close = _f(bars[-1].get("c"))
            if latest_bar_close is not None and latest_bar_close > 0:
                diff_pct = abs(price - latest_bar_close) / latest_bar_close * 100
                if diff_pct > 0.5:  # allow tiny rounding; flag real divergence
                    flag(sym, "MED",
                         f"price {price} != latest price-history close {latest_bar_close} "
                         f"({diff_pct:.1f}% apart) — Price/Since-Mark out of sync with Daily")
        # Bar finality / canonical-price provenance. Only when the newest bar carries
        # a date (bars are stored date-ascending); runs only if bars are present.
        nb = bars[-1] if bars else None
        nb_d = nb.get("d") if isinstance(nb, dict) else None
        if isinstance(nb_d, str) and len(nb_d) == 10:
            # Finality is judged from the PRICE_HISTORY item's own provenance (what
            # Step 7 / the repair script stamp), not LATEST.last_updated, which a
            # repair does not touch. Provisional only if the series was fetched
            # before the bar was final AND last_final_date doesn't cover the bar.
            meta = price_meta_by_symbol.get(sym) or {}
            lfd = meta.get("last_final_date")
            fetched_dt = parse_utc_iso(meta.get("fetched_at"))
            if lfd or fetched_dt is not None:
                if not (lfd and str(lfd) >= nb_d) and fetched_dt is not None \
                        and not is_bar_final(nb_d, fetched_dt):
                    flag(sym, "MED", f"latest bar {nb_d} may be provisional "
                                     f"(series fetched {meta.get('fetched_at')}, before it was final)")
            else:
                # Legacy item, no provenance: finality is unknowable, so never MED.
                # Fall back to the LATEST.last_updated heuristic as advisory only.
                lu_dt = parse_utc_iso(lu)
                if lu_dt is not None and nb_d == new_york_date(lu_dt) and not is_bar_final(nb_d, lu_dt):
                    flag(sym, "ODD", f"latest bar {nb_d} may be provisional "
                                     f"(legacy series, no fetched_at; LATEST written {lu})")
            pao = s.get("price_as_of")
            if pao is None:
                flag(sym, "ODD", "price_as_of missing (written before canonical-price rollout?)")
            elif is_bar_final(nb_d, now_utc) and pao != nb_d:
                flag(sym, "MED", f"price_as_of {pao} != latest bar date {nb_d}")
            if nb_d < previous_weekday(latest_final_session_date(now_utc)):
                flag(sym, "ODD", f"price bars stale: newest bar {nb_d}")
        # PEG present but its inputs (forward P/E or growth) missing — shouldn't happen.
        if peg is not None and (fpe is None or lt is None):
            flag(sym, "ODD", f"PEG={peg} present but forward_pe={fpe} / est_lt_growth={lt} missing")

    return issues


def _to_date(value):
    """date from 'YYYY-MM-DD' or an ISO timestamp; None when unparseable."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except ValueError:
        return None


def audit_news(latest_items, articles_by_symbol, today=None):
    """
    News, sentiment, competition and risk-flag staleness (round 3, section C). Pure function.
    latest_items: LATEST items. articles_by_symbol: {symbol: ARTICLES item or None}.
    Checks (HIGH/MED gate the audit):
      - sentiment_as_of and competition_as_of present and at most NEWS_AS_OF_MAX_DAYS old;
      - a stored article is dated and was at most NEWS_MAX_AGE_DAYS old when the item was written
        (the item ages after the write; that alone is not a violation);
      - the ARTICLES item itself was written at most NEWS_AS_OF_MAX_DAYS ago;
      - sentiment is neutral (0, confidence 0) when no fresh article was scored;
      - the stored list holds a scored article whenever scored_count > 0;
      - every risk-flag ledger entry rests on an article at most NEWS_MAX_AGE_DAYS old at write time.
    """
    today = today or datetime.now(timezone.utc).date()
    issues = []

    def flag(sym, sev, msg):
        issues.append({"severity": sev, "symbol": sym, "message": msg})

    for s in latest_items:
        sym = s.get("symbol")
        for field in ("sentiment_as_of", "competition_as_of"):
            d = _to_date(s.get(field))
            if d is None:
                flag(sym, "MED", f"{field} missing (row written before as-of dates, or never refreshed)")
            elif (today - d).days > NEWS_AS_OF_MAX_DAYS:
                flag(sym, "MED", f"{field} stale: {d}")
        written = _to_date(s.get("last_updated")) or today
        for entry in (s.get("risk_flags") or []):
            if not isinstance(entry, dict):
                continue
            evidence = _to_date(entry.get("last_article_date"))
            if evidence is not None and (written - evidence).days > NEWS_MAX_AGE_DAYS:
                flag(sym, "MED", f"risk flag {entry.get('flag')} rests on an article from {evidence} "
                                 f"(older than {NEWS_MAX_AGE_DAYS} days at write time)")
        scored = s.get("sentiment_scored_count")
        score, conf = _f(s.get("sentiment_score")) or 0.0, _f(s.get("sentiment_confidence")) or 0.0
        if (score != 0.0 or conf != 0.0) and not scored:
            flag(sym, "HIGH", f"sentiment {score} (confidence {conf}) with no scored fresh article: "
                              f"stale news is being used as current")
        item = articles_by_symbol.get(sym)
        if item is None:
            if scored:
                flag(sym, "MED", f"ARTICLES item missing but sentiment_scored_count={scored}")
            continue
        item_written = _to_date(item.get("last_updated"))
        if item_written is None or (today - item_written).days > NEWS_AS_OF_MAX_DAYS:
            flag(sym, "MED", f"ARTICLES last_updated stale: {item_written}")
        stored = item.get("articles") or []
        for a in stored:
            written_dt = parse_utc_iso(item.get("last_updated"))
            age = article_age_days(a.get("published_at"), written_dt) if written_dt else None
            if published_utc(a.get("published_at")) is None:
                flag(sym, "MED", f"stored article is undated: {str(a.get('title'))[:60]}")
            elif age is not None and age > NEWS_MAX_AGE_DAYS:
                flag(sym, "MED", f"stored article older than {NEWS_MAX_AGE_DAYS} days at write time "
                                 f"({age:.0f} days): {str(a.get('title'))[:60]}")
        if scored and not any(a.get("scored") for a in stored):
            flag(sym, "HIGH", f"sentiment_scored_count={scored} but no stored article is marked scored")
    return issues


def audit_freshness(latest_items, today=None):
    """
    Market, fundamental and analyst staleness (round 3, section C-market). Pure function.
    Flags every stored element that is older than its maximum age (freshness.ELEMENTS) or has data
    but no as-of date, plus the pipeline's own `price_stale` marker. MED gates the audit; a price,
    EDGAR period or fetch date more than 3 times its maximum is HIGH.
    LATEST rows written before the as-of fields existed are reported until the next pipeline run.
    """
    today = today or datetime.now(timezone.utc).date()
    issues = []
    for s in latest_items:
        sym = s.get("symbol")
        for r in stale_report(s, today):
            if r["reason"] == "missing_as_of":
                if s.get("calc_version") in (None, 1):
                    # Written before the as-of dates existed: expected until the first run after the
                    # rollout refreshes the row (Step 3 refreshes every tracked stock). Still MED.
                    cause = "legacy_row_before_rollout: no calc_version 2, written before as-of dates existed"
                else:
                    cause = "calc_version 2 row: the fetch for this element never succeeded (a missed refresh)"
                issues.append({"severity": "MED", "symbol": sym,
                               "message": f"[{r['element']}] missing as-of date (max age {r['max_days']} days); {cause}"})
            else:
                sev = "HIGH" if r["age_days"] > 3 * r["max_days"] else "MED"
                issues.append({"severity": sev, "symbol": sym,
                               "message": f"[{r['element']}] as of {r['as_of']} is {r['age_days']} days old "
                                          f"(max {r['max_days']})"})
        if s.get("price_stale"):
            issues.append({"severity": "MED", "symbol": sym,
                           "message": f"price_stale: last close {s.get('price_as_of')} is older than the maximum; "
                                      f"price and market cap were cleared"})
    return issues


def audit_fundamental_score(latest_items):
    """
    fundamental_score is recomputed every run for every tracked stock and never carried (round 4).
    A LATEST row is written in the same run that computes the score, so `fundamental_score_as_of`
    must equal the New York date of the row's `last_updated`. Flags (pure function):
      HIGH  a passing stock (`passes_screen` true) with no fundamental_score
      MED   a score with no as-of date, or an as-of that differs from the row's write date (carried)
    A tracked stock with no score that does not pass is the intended "not computable" state: LOW.
    """
    issues = []
    for s in latest_items:
        sym = s.get("symbol")
        score = s.get("fundamental_score")
        if score is None:
            if s.get("passes_screen"):
                issues.append({"severity": "HIGH", "symbol": sym,
                               "message": "passes_screen is true but fundamental_score is missing"})
            else:
                issues.append({"severity": "LOW", "symbol": sym,
                               "message": "fundamental_score not computable today (a screen input is missing or stale); "
                                          "investability is not shown"})
            continue
        as_of = s.get("fundamental_score_as_of")
        written = new_york_date(parse_utc_iso(s.get("last_updated"))) if parse_utc_iso(s.get("last_updated")) else None
        if not as_of:
            issues.append({"severity": "MED", "symbol": sym, "message": "fundamental_score has no as-of date"})
        elif written and str(as_of)[:10] != written:
            issues.append({"severity": "MED", "symbol": sym,
                           "message": f"fundamental_score as of {as_of} but the row was written {written}: "
                                      f"the score was carried, not recomputed"})
    return issues


def audit_industry_avg(items, today=None):
    """INDUSTRY_AVG items whose data is undated or older than INDUSTRY_AVG_MAX_AGE_DAYS (7): `last_updated`,
    or `pe_updated` for a row that holds only the P/E median (freshness.industry_avg_stale)."""
    today = today or datetime.now(timezone.utc).date()
    return [{"severity": "MED", "symbol": f"INDUSTRY_AVG#{i.get('industry') or i.get('PK', '')}",
             "message": f"industry averages last_updated {i.get('last_updated')} is missing or older than 7 days"}
            for i in items if industry_avg_stale(i, today)]


def _scan(table, **kw):
    r = table.scan(**kw); items = r.get("Items", [])
    while r.get("LastEvaluatedKey"):
        r = table.scan(ExclusiveStartKey=r["LastEvaluatedKey"], **kw); items += r.get("Items", [])
    return items


def find_orphans(table):
    """Items (SCORE#/ARTICLES/PRICE_HISTORY) for stocks that have no LATEST."""
    latest = _scan(table, FilterExpression=Attr("SK").eq("LATEST"), ProjectionExpression="symbol")
    live = {s["symbol"] for s in latest}
    allitems = _scan(table, ProjectionExpression="PK, SK")
    orphans = {}
    for it in allitems:
        pk = it["PK"]
        if pk.startswith("STOCK#") and it["SK"] != "TRACKING":
            sym = pk.split("#", 1)[1]
            if sym not in live:
                orphans[sym] = orphans.get(sym, 0) + 1
        elif pk.startswith("PRICE_HISTORY#"):
            sym = pk.split("#", 1)[1]
            if sym not in live:
                orphans[sym] = orphans.get(sym, 0) + 1
    return orphans


def main():
    as_json = "--json" in sys.argv
    table = boto3.Session(profile_name="stock-screener", region_name="us-east-2") \
        .resource("dynamodb").Table("stock-screener-data")
    latest = _scan(table, FilterExpression=Attr("SK").eq("LATEST"))
    # Pull price-history bars for the range plausibility check.
    price_bars = {}
    price_meta = {}
    for s in latest:
        sym = s.get("symbol")
        ph = table.get_item(Key={"PK": f"PRICE_HISTORY#{sym}", "SK": "DAILY"}).get("Item")
        if ph and ph.get("bars"):
            price_bars[sym] = ph["bars"]
            price_meta[sym] = {"fetched_at": ph.get("fetched_at"),
                               "last_final_date": ph.get("last_final_date")}
    issues = audit_tracked_stocks(latest, price_bars_by_symbol=price_bars,
                                  price_meta_by_symbol=price_meta)
    articles = {s.get("symbol"): table.get_item(Key={"PK": f"STOCK#{s.get('symbol')}", "SK": "ARTICLES"}).get("Item")
                for s in latest}
    issues += audit_news(latest, articles)
    issues += audit_freshness(latest)
    issues += audit_fundamental_score(latest)
    issues += audit_industry_avg(_scan(table, FilterExpression=Attr("PK").begins_with("INDUSTRY_AVG#"),
                                       ProjectionExpression="PK, industry, last_updated, pe_updated, sample_size, debt_to_equity"))
    orphans = find_orphans(table)

    if as_json:
        print(json.dumps({"audited": len(latest), "issues": issues, "orphans": orphans}, default=str))
    else:
        print(f"Audited {len(latest)} tracked stocks.\n")
        for sev in ["HIGH", "MED", "LOW", "ODD"]:
            rows = [i for i in issues if i["severity"] == sev]
            label = f"{sev} (advisory)" if sev == "ODD" else sev
            print(f"=== {label} ({len(rows)}) ===")
            for i in sorted(rows, key=lambda x: x["symbol"]):
                print(f"  {i['symbol']}: {i['message']}")
            print()
        print("=== ORPHANS ===")
        print("  none" if not orphans else "\n".join(f"  {k}: {v} leftover items" for k, v in sorted(orphans.items())))

    # ODD is advisory and never gates — only real violations + orphans set exit 1.
    gating = [i for i in issues if i["severity"] in ("HIGH", "MED")]
    return 1 if (gating or orphans) else 0


if __name__ == "__main__":
    sys.exit(main())
