"""
Price & Metrics Enrichment Lambda
==================================
Step 3 in the pipeline.

Optimized 3-stage funnel that minimizes external API calls:

Stage 1 — Bulk data (0 per-symbol calls):
  - Polygon Grouped Daily: 1 API call → prices for ALL 12,000+ stocks
  - EDGAR data: already in the input from Step 1 (EPS, D/E, QR, OpMargin)

Stage 2 — Local compute & pre-filter (in-memory, milliseconds):
  - Calculate P/E locally: Price ÷ EPS (no API needed)
  - Apply hard filters: P/E < industry median, D/E < 1 (or ICR>3), QR > 1, OpMargin > 0
  - Measured 2026-11-20: 411 candidates reach Stage 3, 347 are enriched (not ~30-50)

Stage 3 — FMP enrichment (only for survivors):
  - /stable/ratios-ttm → per-share FCF and revenue, D/E, ICR, QR, margin (its P/E kept as pe_ratio_fmp only)
  - /stable/financial-growth → FY growth (recorded beside the EDGAR TTM growth)
  - /stable/analyst-estimates → NTM EPS → Forward P/E, EPS CAGR (thin rule: >= 2 analysts)
  - /stable/price-target-news → newest target per firm in 90 days (own-company rows only)
  - /stable/grades → newest grade per firm in 365 days → recommendation (1-5)
  - /stable/profile → Description, logo, website, sector, industry
  - 6 calls per survivor (profile first; a stock excluded by the profile costs 1 call)
    × 347 enriched + tracked refresh: 2,082 calls measured on 2026-11-20, 2,722 planned bound
  - 6 workers behind a 4 req/s limiter = ~680 s bound (old sequential run: 725-871 s)
  - Budgets (800 s candidates / 700 s tracked) count from handler start; no new stock starts
    inside the last 120 s of the Lambda timeout; skipped stocks are deferred, not dropped

Total API calls per run:
  - Polygon: 1 (grouped daily prices)
  - FMP: 2,082 measured on 2026-11-20 (2,722 planned bound incl. tracked refresh)

Environment Variables:
    POLYGON_API_KEY_PARAM  - SSM path for Polygon.io key
    FMP_API_KEY_PARAM      - SSM path for FMP key
    RAW_DATA_BUCKET        - S3 bucket for pipeline I/O
    DATA_TABLE_NAME        - DynamoDB table for industry averages
"""

import json
import os
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta, date

import boto3
import requests as http_requests

from estimates import build_estimates_snapshot, has_estimate_data
from analyst import parse_grades, parse_price_targets
from valuation import (eps_ntm as compute_eps_ntm, est_lt_growth_cagr, est_lt_revenue_growth,
                       forward_peg, recompute_valuation, split_rows, thin_fields)
from market_time import new_york_date
from freshness import (EDGAR_MAX_AGE_DAYS, FOREIGN_FILE_MAX_AGE_DAYS, PRICE_MAX_AGE_DAYS, age_days,
                       parse_day)

# AWS
ssm_client = boto3.client("ssm")

# API URLs
POLYGON_GROUPED_URL = "https://api.polygon.io/v2/aggs/grouped/locale/us/market/stocks"
FMP_BASE = "https://financialmodelingprep.com/stable"

# Cache
_polygon_key = None
_fmp_key = None


def get_ssm_param(param_name: str) -> str:
    response = ssm_client.get_parameter(Name=param_name, WithDecryption=True)
    return response["Parameter"]["Value"]


def get_polygon_key() -> str:
    global _polygon_key
    if not _polygon_key:
        _polygon_key = get_ssm_param(os.environ.get("POLYGON_API_KEY_PARAM", "/stock-screener/polygon-api-key"))
    return _polygon_key


def get_fmp_key() -> str:
    global _fmp_key
    if not _fmp_key:
        _fmp_key = get_ssm_param(os.environ.get("FMP_API_KEY_PARAM", "/stock-screener/fmp-api-key"))
    return _fmp_key


def get_last_trading_day(polygon_key: str = None) -> str:
    """
    Get the most recent COMPLETED trading day that ACTUALLY HAS price data.

    Strategy: Walk backward day-by-day from T-1, and for each candidate ask
    Polygon's grouped-daily endpoint whether it has real prices. Return the
    first day with a non-empty result set.

    Why check the result COUNT, not just the HTTP status: on a market holiday
    (e.g. Labor Day) Polygon returns HTTP 200 with `resultsCount: 0` and an
    empty `results` array — NOT an error. The old code only checked the status
    code, so it accepted the holiday date, matched 0 prices, and cascaded into
    every stock failing the screen. Walking back until resultsCount > 0 is
    data-driven and correctly skips weekends AND holidays without a hardcoded
    calendar.

    Polygon free tier publishes the previous day's data by ~5 AM UTC and our
    pipeline runs at 5 PM New York time, so T-1 normally has data — unless T-1 was a
    holiday/weekend, in which case we step further back.
    """
    target = datetime.now(timezone.utc).date() - timedelta(days=1)

    # Without an API key we can't verify data presence; fall back to the old
    # weekend-only heuristic (best effort).
    if not polygon_key:
        while target.weekday() >= 5:
            target = target - timedelta(days=1)
        return target.strftime("%Y-%m-%d")

    # Walk back up to ~10 days to clear long weekends / holiday stretches.
    for _ in range(10):
        # Cheap skip for weekends before spending an API call.
        if target.weekday() >= 5:
            target = target - timedelta(days=1)
            continue
        date_str = target.strftime("%Y-%m-%d")
        url = f"{POLYGON_GROUPED_URL}/{date_str}"
        try:
            resp = http_requests.get(url, params={"apiKey": polygon_key}, timeout=15)
            if resp.status_code == 200 and (resp.json().get("resultsCount") or 0) > 0:
                return date_str
            print(f"  {date_str} has no price data (holiday/unpublished) — stepping back")
        except Exception as e:
            print(f"  {date_str} check failed ({e}) — stepping back")
        target = target - timedelta(days=1)

    # Exhausted the window — return best-effort weekday date.
    print("  WARNING: no trading day with data found in last 10 days; using fallback")
    return target.strftime("%Y-%m-%d")


# ==========================================
# STAGE 1: Bulk price fetch (1 API call)
# ==========================================

def fetch_all_prices(polygon_key: str, date: str) -> dict[str, float]:
    """ONE Polygon call → prices for all 12,000+ US stocks."""
    url = f"{POLYGON_GROUPED_URL}/{date}"
    response = http_requests.get(url, params={"apiKey": polygon_key}, timeout=30)
    if response.status_code != 200:
        print(f"  Warning: Polygon returned {response.status_code}")
        return {}
    data = response.json()
    return {item["T"]: item["c"] for item in data.get("results", []) if "T" in item and "c" in item}


def fresh_prices(prices: dict, trading_date: str, today: str) -> dict:
    """
    The Polygon prices, or {} when their trading day is more than PRICE_MAX_AGE_DAYS (4) old.
    get_last_trading_day walks back up to 10 days and falls back to a best-effort date; a close
    that old must not be screened as the current price (Missing Data = FAIL, nothing passes).
    """
    age = age_days(trading_date, today)
    if age is None or not 0 <= age <= PRICE_MAX_AGE_DAYS:
        print(f"  WARN Polygon prices are from {trading_date} ({age} days old, limit {PRICE_MAX_AGE_DAYS}): not used")
        return {}
    return prices


def load_foreign_filers(reference: dict, prices: dict, covered_symbols: set, today: str) -> list:
    """
    Foreign filers (20-F/6-K) from the monthly reference file, with a Polygon price and a
    `period_end`. The file is ignored when it was generated more than FOREIGN_FILE_MAX_AGE_DAYS
    (35) ago or has no `generated_at`; a stock is dropped when its latest filing period ended more
    than EDGAR_MAX_AGE_DAYS (180) ago or is unknown. Stocks already in Step 1 are skipped.
    """
    generated = age_days(reference.get("generated_at"), today)
    if generated is None or not 0 <= generated <= FOREIGN_FILE_MAX_AGE_DAYS:
        print(f"  Foreign filer file generated {reference.get('generated_at')} "
              f"(limit {FOREIGN_FILE_MAX_AGE_DAYS} days): not used")
        return []
    out = []
    for stock in reference.get("stocks", []):
        sym = stock.get("symbol", "")
        if sym not in prices or sym in covered_symbols:
            continue
        end = stock.get("last_filing_date")
        age = age_days(end, today)
        if age is None or not 0 <= age <= EDGAR_MAX_AGE_DAYS:
            continue
        stock["period_end"] = str(parse_day(end))
        stock["price"] = prices[sym]
        out.append(stock)
    return out


def stamp_industry_as_of(stocks: list, price_date: str) -> None:
    """The industry P/E median is computed from the closes of `price_date`; date it so."""
    for stock in stocks:
        if stock.get("pe_industry_median") is not None:
            stock["pe_industry_as_of"] = price_date


# ==========================================
# STAGE 2: Local compute & pre-filter
# ==========================================

def load_step1_universe(s3, bucket: str) -> list:
    """Today's Step 1 output (every stock with its EDGAR fundamentals and `period_end`), [] if absent."""
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    resp = s3.list_objects_v2(Bucket=bucket, Prefix=f"pipeline/{today_str}/step1_fundamentals_")
    keys = [obj["Key"] for obj in resp.get("Contents", [])]
    if not keys:
        return []
    body = s3.get_object(Bucket=bucket, Key=keys[-1])["Body"].read().decode("utf-8")
    return json.loads(body).get("stocks", [])


def local_prefilter(stocks: list, prices: dict) -> tuple[list, list, dict, dict, dict]:
    """
    Calculate P/E locally, compute industry P/E medians, and apply filters.

    P/E filter is industry-relative: a stock passes if its P/E is below the
    median (50th percentile) of its SEC SIC industry group.
    This means "cheaper than the median peer in the same industry."

    Returns (candidates_for_fmp, all_stocks_with_price, industry_pe_median,
    industry_pe_q1, pe_source_by_industry). The Q1 dict is persisted for display only.
    """
    import json
    import boto3
    from collections import defaultdict

    all_enriched = []
    candidates = []

    # Step 1: Assign prices and compute P/E, PEG, Price/FCF for ALL stocks
    for stock in stocks:
        symbol = stock.get("symbol", "")
        price = prices.get(symbol)

        if price:
            stock["price"] = price

            # Calculate P/E locally: Price ÷ TTM EPS (from EDGAR). eps_ttm is stored so
            # later steps re-price the same EPS basis the industry median uses.
            eps = stock.get("eps")
            stock["eps_ttm"] = eps
            stock["pe_ratio"] = round(price / eps, 2) if eps and eps > 0 else None

            # Pre-filter PEG (trailing) — ONLY used to gate which candidates get
            # FMP calls. Stored under a private key so it never becomes the
            # displayed PEG; the real forward PEG is computed after FMP enrichment.
            pe = stock.get("pe_ratio")
            eps_growth = stock.get("eps_growth_yoy")
            if pe and eps_growth and eps_growth > 0:
                stock["_prefilter_peg"] = round(pe / (eps_growth * 100), 2)

            # Calculate Price/FCF locally: Price ÷ FCF per share (from EDGAR)
            fcf_ps = stock.get("fcf_per_share")
            if fcf_ps and fcf_ps > 0:
                stock["price_to_fcf"] = round(price / fcf_ps, 2)

        all_enriched.append(stock)

    # Step 2: Load industry map and compute P/E median per industry
    # Uses ALL stocks from Step 1 (full universe ~4,500) for meaningful industry samples,
    # not just the 70 pre-screen passers.
    industry_pe_median = {}
    industry_pe_q1 = {}
    pe_source_by_industry = {}
    industry_ps_median = {}  # industry name -> median P/S (for revenue-accel flag)
    try:
        bucket = os.environ.get("RAW_DATA_BUCKET", "")
        if bucket:
            s3 = boto3.client("s3")

            # Load industry map
            resp = s3.get_object(Bucket=bucket, Key="reference/ticker_industry_map.json")
            industry_map = json.loads(resp["Body"].read().decode("utf-8"))

            # Load full Step 1 output (all ~4,500 stocks with TTM EPS)
            all_universe_stocks = load_step1_universe(s3, bucket)
            # Compute P/E for the full universe using Polygon prices, grouped by
            # 4-digit SIC (so we can fall back to the 3-digit group when thin).
            pe_by_sic: dict[str, list] = defaultdict(list)
            ps_by_sic: dict[str, list] = defaultdict(list)  # P/S for revenue-accel flag
            sic_to_industry: dict[str, str] = {}  # 4-digit SIC -> industry name
            for stock in all_universe_stocks:
                symbol = stock.get("symbol", "")
                eps = stock.get("eps")
                revenue_ps = stock.get("revenue_per_share")
                price = prices.get(symbol)
                entry = industry_map.get(symbol)
                sic4 = str(entry["sic"]) if entry and entry.get("sic") else None
                if sic4:
                    sic_to_industry.setdefault(sic4, entry.get("industry", ""))

                # P/S for the universe (price / revenue per share), same source as P/E.
                # Sanity: positive, and cap absurd values to match the P/E guard.
                if price and revenue_ps and revenue_ps > 0 and sic4:
                    ps = price / revenue_ps
                    if 0 < ps < 100:
                        ps_by_sic[sic4].append(ps)

                if price and eps and eps > 0:
                    pe = price / eps
                    # Sanity checks: exclude data artifacts from median computation
                    # P/E < 1 means EPS > price (impossible without one-time gains)
                    # EPS > revenue/share means net income > revenue (impossible for normal ops)
                    if pe < 1:
                        continue
                    if revenue_ps and revenue_ps > 0 and eps > revenue_ps:
                        continue
                    if pe > 500:  # Nonsensically high
                        continue
                    if sic4:
                        pe_by_sic[sic4].append(pe)

            # Median (+ Q1, display only) per SIC, with 3-digit fallback for thin 4-digit industries.
            thresholds = compute_industry_pe_thresholds(pe_by_sic)
            # Map SIC-keyed thresholds back to industry-name keyed dicts (used by the
            # rest of the pipeline + DynamoDB persistence, which key on industry name).
            for sic4, med in thresholds["median"].items():
                industry = sic_to_industry.get(sic4)
                if industry:
                    industry_pe_median[industry] = med
                    industry_pe_q1[industry] = thresholds["q1"].get(sic4, med)
                    pe_source_by_industry[industry] = thresholds["source"].get(sic4, "4-digit")

            fb = sum(1 for v in thresholds["source"].values() if v == "3-digit")
            print(f"  Computed P/E median for {len(industry_pe_median)} industries "
                  f"({fb} via 3-digit fallback) from {len(all_universe_stocks)} stocks")

            # Industry-median P/S (same SIC + 3-digit fallback), mapped to names.
            ps_res = compute_industry_ps_medians(ps_by_sic)
            for sic4, med in ps_res["median"].items():
                industry = sic_to_industry.get(sic4)
                if industry:
                    industry_ps_median[industry] = med
            print(f"  Computed P/S median for {len(industry_ps_median)} industries")

            # Tag each pre-screen passer with its industry P/E threshold + source,
            # plus its own P/S and industry-median P/S (for the revenue-accel flag).
            for stock in all_enriched:
                symbol = stock.get("symbol", "")
                entry = industry_map.get(symbol)
                if entry:
                    stock["_sic_industry"] = entry["industry"]
                    stock["_pe_industry_median"] = industry_pe_median.get(entry["industry"])
                    stock["pe_industry_median"] = stock["_pe_industry_median"]
                    stock["_pe_threshold_source"] = pe_source_by_industry.get(entry["industry"])
                    stock["_industry_ps_median"] = industry_ps_median.get(entry["industry"])
    except Exception as e:
        print(f"  Warning: Could not compute industry P/E medians: {e}")

    # Price-dependent pre-filter: only checks conditions Step 2 cannot evaluate
    # (Step 2 has no prices, so it can't compute P/E, PEG, or P/FCF)
    for stock in all_enriched:
        price = stock.get("price")
        pe = stock.get("pe_ratio")
        # Pre-filter uses the trailing pre-filter PEG (forward PEG isn't available
        # until after FMP enrichment). This only gates which candidates get FMP
        # calls; the strict forward-PEG check happens later in the full screen.
        peg = stock.get("_prefilter_peg")
        pfcf = stock.get("price_to_fcf")

        if price is None:
            continue

        pe_threshold = stock.get("_pe_industry_median") or 50
        pe_passes = pe is not None and pe > 0 and pe < pe_threshold
        peg_passes = peg is not None and peg > 0 and peg < 1.0
        pfcf_passes = pfcf is not None and pfcf > 0 and pfcf < 20

        # Valuation gate: must pass at least one of P/E or PEG
        # PEG < 1.0 exempts from P/E check (growth justifies the multiple)
        # P/E < industry median exempts from PEG check (cheap regardless of growth)
        valuation_passes = pe_passes or peg_passes

        # Must have at least one computable valuation metric
        has_valuation = (pe is not None and pe > 0) or (peg is not None and peg > 0)

        passes = valuation_passes and has_valuation and pfcf_passes

        if passes:
            candidates.append(stock)
        else:
            # Stock dropped at the pre-filter won't reach FMP/score-calculator, so
            # its LATEST valuation metrics would otherwise stay stale (showing an
            # old passing value while the stock sits in GRACE). Refresh them with
            # this run's recomputed values so the dashboard matches reality.
            _refresh_latest_valuation(stock)

    return candidates, all_enriched, industry_pe_median, industry_pe_q1, pe_source_by_industry


def _refresh_latest_valuation(stock: dict):
    """Update a dropped stock's LATEST item with freshly-recomputed valuation
    metrics (pe_ratio, price_to_fcf). Only if a LATEST item already exists
    (i.e. the stock is currently tracked). Does NOT write price: Step 7 is the
    single writer of LATEST.price / price_as_of."""
    symbol = stock.get("symbol", "")
    table_name = os.environ.get("DATA_TABLE_NAME", "")
    if not symbol or not table_name:
        return
    try:
        from decimal import Decimal
        table = boto3.resource("dynamodb").Table(table_name)
        existing = table.get_item(Key={"PK": f"STOCK#{symbol}", "SK": "LATEST"},
                                  ProjectionExpression="symbol").get("Item")
        if not existing:
            return
        sets, vals = [], {}
        for field in ("pe_ratio", "price_to_fcf"):
            v = stock.get(field)
            if v is not None:
                sets.append(f"{field} = :{field}")
                vals[f":{field}"] = Decimal(str(v))
        if sets:
            table.update_item(
                Key={"PK": f"STOCK#{symbol}", "SK": "LATEST"},
                UpdateExpression="SET " + ", ".join(sets),
                ExpressionAttributeValues=vals,
            )
    except Exception as e:
        print(f"    {symbol}: could not refresh LATEST valuation ({e})")


def _to_ddb(obj):
    """Floats -> Decimal (recursively) for DynamoDB."""
    from decimal import Decimal
    if isinstance(obj, float):
        return Decimal(str(round(obj, 6)))
    if isinstance(obj, dict):
        return {k: _to_ddb(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_to_ddb(v) for v in obj]
    return obj


# Enrichment-derived fields written to a tracked stock's LATEST item (candidates and the
# N1 tracked refresh). `estimates` and `shares_implied` have their own no-wipe rules below.
ENRICHED_LATEST_FIELDS = (
    "eps_ttm", "pe_ratio", "pe_ratio_fmp", "eps_ntm", "eps_ntm_basis", "forward_pe",
    "est_lt_growth", "est_lt_revenue_growth", "estimate_thin", "analyst_count",
    "analyst_recommendation", "analyst_firm_count", "analyst_grades", "analyst_actions",
    "grades_unmapped", "analyst_target_price", "analyst_target_count", "analyst_targets",
    "analyst_target_changes", "target_price_upside", "screen_price", "screen_price_source",
    "fcf_per_share_fmp", "revenue_per_share_fmp", "price_to_fcf", "price_to_sales",
    "peg_ratio", "eps_growth_fy", "revenue_growth_fy", "growth_fy_period",
    "eps_growth_basis", "revenue_growth_basis", "pe_industry_median",
    "estimates", "shares_implied",
    # as-of dates, written with the values they date: a failed fetch keeps the old date
    "period_end", "fmp_ratios_as_of", "fmp_profile_as_of", "estimates_as_of", "grades_as_of",
    "targets_as_of", "screen_price_as_of", "pe_industry_as_of",
)


def _persist_enrichment_snapshot_to_latest(stock: dict, profile_fetched: bool = False,
                                           complete: bool = False):
    """
    Write this run's enrichment-derived fields (ENRICHED_LATEST_FIELDS) to the stock's
    LATEST item so Step 7 and the dashboard never read last week's analyst or estimate
    data (GRACE stocks bypass Steps 4-6; tracked non-candidates bypass Steps 3-6).
    Conditional on LATEST existing, so only tracked stocks are touched. Failures only
    warn: the previous values stay (visibly stale via estimates_as_of).
    No-wipe rules: a field whose value is None is removed only when `complete` (every
    FMP call for this stock succeeded), so a failed fetch never erases a stored value
    while a genuinely absent value (thin coverage, no targets) clears a stale one. An
    all-empty estimate snapshot is never written; shares_implied is removed only when
    the profile was returned (profile_fetched) but unusable.
    """
    symbol = stock.get("symbol", "")
    table_name = os.environ.get("DATA_TABLE_NAME", "")
    if not symbol or not table_name:
        return
    names, vals, sets, removes = {}, {}, [], []
    for i, field in enumerate(ENRICHED_LATEST_FIELDS):
        if field not in stock:
            continue
        value = stock[field]
        if field == "estimates":
            if not has_estimate_data(value):
                continue
        elif field == "shares_implied":
            if value is None and not profile_fetched:
                continue
        elif value is None and not complete:
            continue
        names[f"#f{i}"] = field
        if value is None:
            removes.append(f"#f{i}")
        else:
            sets.append(f"#f{i} = :v{i}")
            vals[f":v{i}"] = _to_ddb(value)
    if not sets and not removes:
        return
    expr = " ".join(x for x in (("SET " + ", ".join(sets)) if sets else "",
                                ("REMOVE " + ", ".join(removes)) if removes else "") if x)
    try:
        boto3.resource("dynamodb").Table(table_name).update_item(
            Key={"PK": f"STOCK#{symbol}", "SK": "LATEST"},
            UpdateExpression=expr,
            ConditionExpression="attribute_exists(PK)",
            ExpressionAttributeNames=names,
            **({"ExpressionAttributeValues": vals} if vals else {}),
        )
    except Exception as e:
        code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
        if code != "ConditionalCheckFailedException":  # untracked stock: expected, silent
            print(f"    {symbol}: WARN could not persist enrichment fields ({type(e).__name__})")


def load_tracked_symbols(table) -> list:
    """ACTIVE, GRACE and MANUAL tracked stocks (GSI tracking-status-index) as seed dicts for the
    FMP refresh. A stock is seeded from its LATEST row. A MANUAL mark whose LATEST row is not on
    the index under MANUAL is found through its TRACKING row; a mark with no LATEST row at all has
    nothing to refresh and is skipped. EDGAR inputs come from what LATEST stored (`eps_ttm`, the
    trailing growth rates and `period_end`, which Step 4 checks against the 180-day limit); a
    missing one stays None and is reported as missing. FMP-sourced ratios are not seeded: they
    come from this run's FMP call or stay None (Missing Data = FAIL)."""
    from boto3.dynamodb.conditions import Key
    def num(v):
        return float(v) if v is not None else None
    def seed(item, status):
        return {
            "symbol": item["symbol"],
            "company_name": item.get("company_name", ""),
            "sic_industry": item.get("sic_industry", ""),
            "eps": num(item.get("eps_ttm")),
            "eps_growth_yoy": num(item.get("eps_growth_yoy")),
            "revenue_growth_yoy": num(item.get("revenue_growth_yoy")),
            "period_end": item.get("period_end"),
            "tracking_status": status,
        }
    out, seen, manual_marks = [], set(), []
    for status in ("ACTIVE", "GRACE", "MANUAL"):
        kwargs = {"IndexName": "tracking-status-index",
                  "KeyConditionExpression": Key("tracking_status").eq(status)}
        while True:
            resp = table.query(**kwargs)
            for item in resp.get("Items", []):
                if not item.get("symbol"):
                    continue
                if item.get("SK") == "LATEST" and item["symbol"] not in seen:
                    seen.add(item["symbol"])
                    out.append(seed(item, status))
                elif item.get("SK") == "TRACKING" and status == "MANUAL":
                    manual_marks.append(item["symbol"])
            if not resp.get("LastEvaluatedKey"):
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    for symbol in manual_marks:
        if symbol in seen:
            continue
        latest = table.get_item(Key={"PK": f"STOCK#{symbol}", "SK": "LATEST"}).get("Item")
        if latest and latest.get("symbol"):
            seen.add(symbol)
            out.append(seed(latest, "MANUAL"))
    return out


# ==========================================
# STAGE 3: FMP enrichment (only candidates)
# ==========================================

FMP_RATE_PER_SECOND = 4          # 240/min, below the 300/min this code was written against
FMP_WORKERS = 6
CANDIDATE_BUDGET_S = 800         # no new candidate stock is started after this many seconds
TRACKED_BUDGET_S = 700           # no new tracked-refresh stock is started after this many seconds
POST_FMP_RESERVE_S = 120         # kept free of the Lambda timeout for the persist + S3 output after FMP
MARKET_CAP_FLOOR = 150_000_000


class RateLimiter:
    """Token bucket with strictly spaced slots: at most `rate` acquisitions per second
    across all threads. clock/sleep are injectable so tests run in virtual time."""

    def __init__(self, rate: float, clock=time.monotonic, sleep=time.sleep):
        self._interval = 1.0 / rate
        self._clock, self._sleep = clock, sleep
        self._lock = threading.Lock()
        self._next = 0.0

    def acquire(self):
        with self._lock:
            now = self._clock()
            slot = max(now, self._next)
            self._next = slot + self._interval
        if slot > now:
            self._sleep(slot - now)


_RATE_LIMITER = RateLimiter(FMP_RATE_PER_SECOND)
_now = time.monotonic             # elapsed-time clock for the budgets (patched in tests)
_CALL_LOCK = threading.Lock()
_FMP_CALLS = 0                    # real HTTP attempts, read by run_fmp_enrichment
_TL = threading.local()           # per-worker count of fmp_get calls that ended in None


def _note_failure():
    _TL.failed = getattr(_TL, "failed", 0) + 1


def fmp_get(path: str, api_key: str, params: dict = None, max_retries: int = 3):
    """
    Make a GET request to FMP stable API with retry on transient failures.

    Retries up to max_retries times with exponential backoff (2s, 4s, 8s)
    for timeouts and server errors (5xx).

    Returns:
      - Parsed JSON (list or dict) on success
      - [] on HTTP 200 with empty response OR HTTP 404 (stock doesn't exist)
      - None only after all retries exhausted (genuine persistent failure)
    """
    url = f"{FMP_BASE}/{path}"
    query_parts = [f"apikey={api_key}"]
    if params:
        for k, v in params.items():
            query_parts.append(f"{k}={v}")
    url += "?" + "&".join(query_parts)

    global _FMP_CALLS
    for attempt in range(max_retries):
        _RATE_LIMITER.acquire()
        with _CALL_LOCK:
            _FMP_CALLS += 1
        req = urllib.request.Request(url, headers={"User-Agent": "StockScreener/2.0"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return []  # Stock genuinely doesn't exist
            if e.code == 429:
                # Rate limited — wait longer and retry
                wait = (attempt + 1) * 5
                print(f"    FMP {path}: rate limited (429), waiting {wait}s...")
                time.sleep(wait)
                continue
            if e.code >= 500:
                # Server error — retry with backoff
                wait = 2 ** (attempt + 1)
                print(f"    FMP {path}: server error ({e.code}), retry {attempt+1}/{max_retries} in {wait}s...")
                time.sleep(wait)
                continue
            # Client error (4xx other than 404/429) — don't retry
            print(f"    FMP {path} error: HTTP {e.code}")
            _note_failure()
            return None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            # Network timeout or connection failure — retry with backoff
            wait = 2 ** (attempt + 1)
            print(f"    FMP {path}: timeout/network error, retry {attempt+1}/{max_retries} in {wait}s...")
            time.sleep(wait)
            continue
        except Exception as e:
            print(f"    FMP {path} unexpected error: {e}")
            _note_failure()
            return None

    # All retries exhausted
    print(f"    FMP {path}: FAILED after {max_retries} retries")
    _note_failure()
    return None


def fetch_fmp_ratios(symbol: str, api_key: str) -> dict:
    """
    Fetch TTM ratios from FMP. 1 API call, 62 fields.
    Returns dict of ratios on success, {} if not found or error.
    """
    data = fmp_get("ratios-ttm", api_key, {"symbol": symbol})
    if data and isinstance(data, list) and data[0]:
        return data[0]
    return {}


def fetch_fmp_profile(symbol: str, api_key: str) -> dict | None:
    """
    Fetch company profile. Retries if FMP returns empty (FMP sometimes
    returns [] for valid stocks on transient data issues).

    Returns:
      - dict with profile data on success
      - {} if consistently empty after retries (stock may not exist)
      - None if API errors persist after retries
    """
    data = fmp_get("profile", api_key, {"symbol": symbol})
    if data is None:
        return None  # All retries failed with errors

    if isinstance(data, list) and data:
        return data[0]  # Success

    # Got empty [] — FMP sometimes does this transiently. Retry once more.
    time.sleep(2)
    data = fmp_get("profile", api_key, {"symbol": symbol})
    if data and isinstance(data, list) and data:
        return data[0]  # Succeeded on retry

    return {}  # Consistently empty — stock likely doesn't exist


def fetch_fmp_growth(symbol: str, api_key: str) -> dict:
    """
    Fetch annual financial growth. 1 API call.
    Key fields: date, epsgrowth, revenueGrowth
    """
    data = fmp_get("financial-growth", api_key, {"symbol": symbol, "period": "annual", "limit": "1"})
    if data and isinstance(data, list) and data[0]:
        return data[0]
    return {}


def fetch_fmp_estimates(symbol: str, api_key: str) -> list:
    """
    Fetch analyst annual estimates. 1 API call (limit=10 is honored by FMP).
    Returns ALL rows ascending by fiscal year end, past and future. The caller
    splits them by date: the newest past row is the growth base, future rows are
    the estimates. Fields: date, epsAvg, numAnalystsEps, revenueAvg, numAnalystsRevenue.
    """
    data = fmp_get("analyst-estimates", api_key, {"symbol": symbol, "period": "annual", "limit": "10"})
    if data and isinstance(data, list):
        return sorted((e for e in data if isinstance(e, dict) and e.get("date")), key=lambda e: e["date"])
    return []


def fetch_fmp_targets(symbol: str, api_key: str, company_name: str, today: str) -> dict:
    """
    Fetch analyst price-target notes (/stable/price-target-news, limit=50, 1 call)
    and reduce them to the newest target per firm in the last 90 days.
    See analyst.parse_price_targets for the rows that are kept.
    """
    data = fmp_get("price-target-news", api_key, {"symbol": symbol, "limit": "50"})
    return parse_price_targets(data if isinstance(data, list) else [], symbol, company_name, today)


_UNMAPPED_SEEN = set()


def fetch_fmp_grades(symbol: str, api_key: str, today: str) -> dict:
    """
    Fetch analyst grades (/stable/grades, 1 call, full history) and reduce them to
    the recommendation score (1=Strong Buy ... 5=Strong Sell), per-firm grades and
    the last 90 days of grade changes. See analyst.parse_grades.
    """
    data = fmp_get("grades", api_key, {"symbol": symbol})
    result = parse_grades(data if isinstance(data, list) else [], today)
    for grade in result["unmapped"]:
        if grade not in _UNMAPPED_SEEN:
            _UNMAPPED_SEEN.add(grade)
            print(f"    WARN unmapped analyst grade {grade!r} ({symbol}); not scored")
    return result


def _lambda_deadline(context, now=None):
    """Monotonic time after which no new FMP stock may start: the Lambda's remaining time
    minus POST_FMP_RESERVE_S. None when there is no Lambda context (local runs)."""
    getter = getattr(context, "get_remaining_time_in_millis", None)
    if getter is None:
        return None
    return (now if now is not None else _now()) + getter() / 1000.0 - POST_FMP_RESERVE_S


def _fetch_fmp_bundle(stock: dict, api_key: str, business_date: str, tracked: bool,
                      start: float, budget: float, deadline: float = None) -> dict:
    """Worker: all FMP calls for one stock, profile first. No shared state is written
    here; the main thread applies the result in input order."""
    if _now() - start >= budget or (deadline is not None and _now() >= deadline):
        return {"status": "deferred"}
    _TL.failed = 0
    symbol = stock.get("symbol", "")
    profile = fetch_fmp_profile(symbol, api_key)
    # profile == {} : FMP does not know the symbol (OTC / historical ghost)
    # profile is None: transient API failure, continue without a profile
    if profile == {}:
        return {"status": "not_found"}
    profile_ok = profile is not None
    profile = profile or {}
    if profile_ok and not tracked and (profile.get("marketCap", 0) or 0) < MARKET_CAP_FLOOR:
        return {"status": "small_cap", "market_cap": profile.get("marketCap", 0) or 0}
    fetched = {"profile": profile_ok}

    def call(name, fn, *args):
        """Run one FMP fetch; it succeeded when it added no failure to this worker's count."""
        before = _TL.failed
        result = fn(*args)
        fetched[name] = _TL.failed == before
        return result

    ratios = call("ratios", fetch_fmp_ratios, symbol, api_key)
    growth = call("growth", fetch_fmp_growth, symbol, api_key)
    estimates = call("estimates", fetch_fmp_estimates, symbol, api_key)
    company_name = profile.get("companyName") or stock.get("company_name") or ""
    targets = call("targets", fetch_fmp_targets, symbol, api_key, company_name, business_date)
    grades = call("grades", fetch_fmp_grades, symbol, api_key, business_date)
    return {"status": "ok", "ratios": ratios, "growth": growth, "estimates": estimates,
            "targets": targets, "profile": profile, "grades": grades, "fetched": fetched,
            "profile_fetched": profile_ok, "complete": _TL.failed == 0}


def run_fmp_enrichment(candidates: list, tracked: list, api_key: str, business_date: str,
                       start: float = None, deadline: float = None) -> dict:
    """
    Stage 3: FMP enrichment of the pre-filter candidates, then the N1 refresh of tracked
    stocks that are not candidates. FMP_WORKERS threads share one rate limiter. Tasks are
    queued candidates first, so the tracked refresh only uses the time candidates leave.
    Returns {"enriched", "tracked_refreshed", "deferred", "fmp_calls", "tracked_incomplete"}; deferred stocks
    were not started because their budget ran out (they are marked `_fmp_deferred`).
    `start` is the handler's start on the `_now()` clock, so Stages A-C count against the
    budgets (default: the start of this phase). `deadline` is the Lambda-remaining-time
    cutoff from `_lambda_deadline`; no new stock starts after it.
    """
    global _FMP_CALLS
    with _CALL_LOCK:
        calls_before = _FMP_CALLS
    if start is None:
        start = _now()
    jobs = [(s, False, CANDIDATE_BUDGET_S) for s in candidates] + \
           [(s, True, TRACKED_BUDGET_S) for s in tracked]
    enriched = tracked_refreshed = 0
    deferred = []
    incomplete = []     # tracked stocks refreshed with at least one failed FMP call
    with ThreadPoolExecutor(max_workers=FMP_WORKERS) as pool:
        futures = [(stock, is_tracked, pool.submit(_fetch_fmp_bundle, stock, api_key, business_date,
                                                   is_tracked, start, budget, deadline))
                   for stock, is_tracked, budget in jobs]
        for i, (stock, is_tracked, fut) in enumerate(futures):
            symbol = stock.get("symbol", "")
            res = fut.result()
            status = res["status"]
            if status == "deferred":
                stock["_fmp_deferred"] = True
                deferred.append(symbol)
            elif status == "not_found":
                print(f"    {symbol}: not found in FMP (OTC/historical?), skipping")
                stock["_fmp_excluded"] = True
            elif status == "small_cap":
                print(f"    {symbol}: market cap ${res['market_cap']/1e6:.0f}M < $150M floor, skipping")
                stock["_fmp_excluded"] = True
            else:
                if not res["profile_fetched"]:
                    print(f"    {symbol}: FMP profile call failed (transient), proceeding without")
                enrich_with_fmp(stock, res["ratios"], res["growth"], res["estimates"],
                                res["targets"], res["profile"], res["grades"], today=business_date,
                                fetched=res["fetched"])
                if not res["complete"]:
                    print(f"    {symbol}: WARN some FMP calls failed; stored values kept for the missing fields")
                    if is_tracked:
                        incomplete.append(symbol)
                _persist_enrichment_snapshot_to_latest(
                    stock, profile_fetched=res["profile_fetched"], complete=res["complete"])
                if is_tracked:
                    tracked_refreshed += 1
                else:
                    enriched += 1
            if (i + 1) % 25 == 0:
                print(f"    [{i+1}/{len(futures)}] enriched {enriched}, tracked {tracked_refreshed}, "
                      f"deferred {len(deferred)}")
    if deferred:
        print(f"  WARN FMP budget reached: {len(deferred)} stocks deferred to the next run: {deferred}")
    with _CALL_LOCK:
        calls = _FMP_CALLS - calls_before
    return {"enriched": enriched, "tracked_refreshed": tracked_refreshed,
            "deferred": deferred, "fmp_calls": calls, "tracked_incomplete": incomplete}


def compute_industry_pe_thresholds(pe_by_sic: dict):
    """
    Compute per-SIC P/E median (the screening threshold) + 25th percentile (display only), with a 3-digit
    fallback for thin 4-digit industries.

    pe_by_sic: {sic4 (str): [pe, pe, ...]} — valid P/Es grouped by 4-digit SIC.

    Rules:
      - A 4-digit SIC with >= 5 valid P/Es uses its own median/Q1 (source="4-digit").
      - A 4-digit SIC with < 5 falls back to its 3-digit group (first 3 chars),
        IF that group (all 4-digit siblings combined) has >= 5 (source="3-digit").
      - Otherwise no threshold (blank). Never rolls up to 2-digit.

    Returns {"median": {sic4: v}, "q1": {sic4: v}, "source": {sic4: "4-digit"|"3-digit"}}.
    """
    def pctile(sorted_vals, which):
        idx = len(sorted_vals) // 2 if which == "median" else len(sorted_vals) // 4
        return round(sorted_vals[idx], 2)

    # Build 3-digit group pools by combining 4-digit siblings.
    group3 = {}
    for sic4, vals in pe_by_sic.items():
        g = sic4[:3]
        group3.setdefault(g, []).extend(vals)

    median, q1, source = {}, {}, {}
    for sic4, vals in pe_by_sic.items():
        if len(vals) >= 5:
            sv = sorted(vals)
            median[sic4] = pctile(sv, "median")
            q1[sic4] = pctile(sv, "q1")
            source[sic4] = "4-digit"
        else:
            gvals = group3.get(sic4[:3], [])
            if len(gvals) >= 5:
                sv = sorted(gvals)
                median[sic4] = pctile(sv, "median")
                q1[sic4] = pctile(sv, "q1")
                source[sic4] = "3-digit"
            # else: leave blank
    return {"median": median, "q1": q1, "source": source}


def is_revenue_accel_underpriced(fwd_rev, trailing_rev, ps, industry_median_ps):
    """
    Advisory flag: revenue is accelerating but not reflected in the sales multiple.

    True when BOTH:
      - fwd_rev > trailing_rev (forward revenue growth exceeds trailing), AND
      - 0 < ps < industry_median_ps (cheaper on P/S than its industry peers).

    Display-only (badge); never gates the screen. All comparisons are relative —
    no arbitrary magnitude thresholds. P/S (not EV/Sales) because EV components
    aren't available universe-wide; the debt blind-spot is bounded by D/E<1.
    """
    if fwd_rev is None or trailing_rev is None or ps is None or industry_median_ps is None:
        return False
    if ps <= 0 or industry_median_ps <= 0:
        return False
    return fwd_rev > trailing_rev and ps < industry_median_ps


def compute_industry_ps_medians(ps_by_sic: dict):
    """
    Per-SIC P/S median with 3-digit fallback for thin 4-digit industries.
    Same structure as compute_industry_pe_thresholds, median only.

    ps_by_sic: {sic4 (str): [ps, ...]}
    Returns {"median": {sic4: v}, "source": {sic4: "4-digit"|"3-digit"}}.
    """
    def med(vals):
        sv = sorted(vals)
        return round(sv[len(sv) // 2], 2)

    group3 = {}
    for sic4, vals in ps_by_sic.items():
        group3.setdefault(sic4[:3], []).extend(vals)

    median, source = {}, {}
    for sic4, vals in ps_by_sic.items():
        if len(vals) >= 5:
            median[sic4] = med(vals)
            source[sic4] = "4-digit"
        else:
            gvals = group3.get(sic4[:3], [])
            if len(gvals) >= 5:
                median[sic4] = med(gvals)
                source[sic4] = "3-digit"
    return {"median": median, "source": source}


def compute_forward_peg(forward_pe, est_lt_growth):
    """
    Forward PEG — forward-looking on BOTH sides:
        PEG = forward_pe / (est_lt_growth * 100)
    where est_lt_growth is a decimal ratio (0.30 = 30%).

    Returns None (blank) when PEG is not meaningful:
      - forward_pe missing or <= 0 (no positive forward earnings)
      - est_lt_growth missing or <= 0 (flat/declining forward growth)

    Rationale: the previous PEG used TRAILING eps_growth_yoy, which for
    recovery/low-base stocks is a huge ratio that crushed PEG toward 0.00
    (e.g. RAMP). A forward P/E over forward growth is the textbook definition
    and gives comparable, sensible values.
    """
    return forward_peg(forward_pe, est_lt_growth)


def _positive(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0


def _number(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def enrich_with_fmp(stock: dict, ratios: dict, growth: dict,
                    estimates: list, targets: dict, profile: dict,
                    grades: dict, today: str = None, fetched: dict = None) -> dict:
    """
    Apply FMP data to a stock dict.

    estimates: ALL analyst-estimates rows (past and future, see fetch_fmp_estimates).
    targets:   analyst.parse_price_targets() result.
    grades:    analyst.parse_grades() result.
    today:     ET business date (YYYY-MM-DD); defaults to the current New York date.
    fetched:   {"profile","ratios","growth","estimates","targets","grades": bool}, which FMP calls
               succeeded (default: all). Each `*_as_of` date below is stamped only for a call that
               succeeded, so a value kept from an earlier run keeps its own, older date.

    Price basis: every price-dependent metric is computed here on `screen_price`
    (FMP profile price, the same instant as market cap; Polygon close if the profile
    has none) from stored per-share inputs, so Step 7 can re-price them on the
    canonical bar close with the same formulas (valuation.recompute_valuation).
    FMP's own ratios mix prices (HLIO: P/E at 42.14, P/FCF and P/S at 41.79), so
    only the per-share inputs and balance-sheet ratios are taken from ratios-ttm.
    """
    today = today or new_york_date()
    fetched = fetched or {}
    ok = lambda name: fetched.get(name, True)  # noqa: E731
    profile = profile or {}
    grades = grades or {}
    targets = targets or {}
    symbol = stock.get("symbol", "")

    # --- Price basis ---
    if _positive(profile.get("price")):
        screen_price, source = float(profile["price"]), "fmp_profile"
    elif _positive(stock.get("price")):
        screen_price, source = float(stock["price"]), "polygon"
    else:
        screen_price, source = None, None
    stock["screen_price"] = screen_price
    stock["screen_price_source"] = source
    stock["screen_price_as_of"] = (today if source == "fmp_profile" else stock.get("price_date")) if source else None
    # --- As-of dates (FMP gives no period date for ratios-ttm or profile: the fetch day is the date) ---
    for name, field in (("ratios", "fmp_ratios_as_of"), ("profile", "fmp_profile_as_of"),
                        ("estimates", "estimates_as_of"), ("grades", "grades_as_of"),
                        ("targets", "targets_as_of")):
        if ok(name):
            stock[field] = today

    # --- Per-share inputs (stored so Step 7 can re-price) ---
    eps = _number(stock.get("eps"))
    stock["eps_ttm"] = eps                                  # EDGAR TTM EPS, same basis as the industry median
    stock["fcf_per_share_fmp"] = _number(ratios.get("freeCashFlowPerShareTTM"))
    stock["revenue_per_share_fmp"] = _number(ratios.get("revenuePerShareTTM"))
    pe_fmp = ratios.get("priceToEarningsRatioTTM")
    stock["pe_ratio_fmp"] = round(pe_fmp, 2) if _positive(pe_fmp) else None   # display only

    # --- Balance sheet / margin ratios from FMP ---
    de_fmp = ratios.get("debtToEquityRatioTTM")
    if de_fmp is not None:
        stock["debt_to_equity"] = round(de_fmp, 3)
    icr_fmp = ratios.get("interestCoverageRatioTTM")
    if icr_fmp is not None and icr_fmp != 0:
        stock["interest_coverage_ratio"] = round(icr_fmp, 2)
    qr_fmp = ratios.get("quickRatioTTM")
    if qr_fmp is not None:
        stock["quick_ratio"] = round(qr_fmp, 3)
    om_fmp = ratios.get("operatingProfitMarginTTM")
    if om_fmp is not None:
        stock["operating_margin"] = round(om_fmp, 4)

    # --- Analyst estimates (thin coverage -> None; see valuation.py) ---
    past, future = split_rows(estimates, today)
    ntm, ntm_basis = compute_eps_ntm(future, today)
    stock["eps_ntm"], stock["eps_ntm_basis"] = ntm, ntm_basis
    stock["est_lt_growth"] = est_lt_growth_cagr(past, future, today)
    stock["est_lt_revenue_growth"] = est_lt_revenue_growth(future)
    stock["analyst_count"] = int(future[0]["numAnalystsEps"]) if (
        future and _number(future[0].get("numAnalystsEps")) is not None) else None

    # --- Analyst targets and grades ---
    stock["analyst_target_price"] = targets.get("target")
    stock["analyst_target_count"] = targets.get("count")
    stock["analyst_targets"] = targets.get("targets") or []
    stock["analyst_target_changes"] = targets.get("changes") or []
    stock["analyst_recommendation"] = grades.get("recommendation")
    stock["analyst_firm_count"] = grades.get("firm_count")
    stock["analyst_grades"] = grades.get("grades") or []
    stock["analyst_actions"] = grades.get("actions") or []
    stock["grades_unmapped"] = grades.get("unmapped") or []

    # --- Price-dependent metrics on screen_price (same function Step 7 uses) ---
    stock.update(recompute_valuation(stock, screen_price))
    stock["estimate_thin"] = thin_fields(future, stock)

    # --- Growth: EDGAR TTM stays; FMP annual growth is recorded beside it ---
    period = str(growth.get("date") or "")[:10] or None
    for key, fy_key, basis_key, fy_val in (
            ("eps_growth_yoy", "eps_growth_fy", "eps_growth_basis", _number(growth.get("epsgrowth"))),
            ("revenue_growth_yoy", "revenue_growth_fy", "revenue_growth_basis", _number(growth.get("revenueGrowth")))):
        stock[fy_key] = round(fy_val, 4) if fy_val is not None else None
        if stock.get(key) is not None:
            stock[basis_key] = "ttm_edgar"
        elif fy_val is not None and period and 0 <= _age_days(period, today) <= 400:
            stock[key] = round(fy_val, 4)
            stock[basis_key] = f"fy:{period}"
        else:
            stock[key] = None
            stock[basis_key] = None
    stock["growth_fy_period"] = period

    # --- Profile data ---
    if profile:
        stock["company_name"] = profile.get("companyName", stock.get("company_name", ""))
        stock["company_description"] = profile.get("description", "")
        stock["logo"] = profile.get("image", "")
        stock["weburl"] = profile.get("website", "")
        if profile.get("sector"):
            stock["sector"] = profile["sector"]
        if profile.get("industry"):
            stock["industry"] = profile["industry"]
        mc = profile.get("marketCap")
        if mc:
            stock["market_cap"] = mc
        avg_vol = profile.get("averageVolume")
        if avg_vol:
            stock["average_volume"] = avg_vol

    # Implied share count = profile marketCap / profile price (same quote instant),
    # so Step 7 can recompute market_cap against the canonical bar price. Only when
    # both are positive: never divide by a different-instant (e.g. Polygon T-1) price.
    p_mc = profile.get("marketCap")
    p_px = profile.get("price")
    if _positive(p_mc) and _positive(p_px):
        stock["shares_implied"] = p_mc / p_px
        print(f"    {symbol}: shares_implied from profile marketCap={p_mc} price={p_px} "
              f"(polygon close={stock.get('price')})")
    else:
        stock["shares_implied"] = None

    # Daily estimate snapshot (no extra FMP calls: reuses data fetched above).
    stock["estimates"] = build_estimates_snapshot(
        future, targets, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))

    # Advisory flag (display-only): revenue accelerating + cheap on P/S vs peers.
    stock["revenue_accel_underpriced"] = is_revenue_accel_underpriced(
        fwd_rev=stock.get("est_lt_revenue_growth"),
        trailing_rev=stock.get("revenue_growth_yoy"),
        ps=stock.get("price_to_sales"),
        industry_median_ps=stock.get("_industry_ps_median"),
    )

    return stock


def _age_days(day: str, today: str) -> int:
    """Days from `day` to `today`; -1 when `day` is not an ISO date (treated as unusable)."""
    try:
        return (date.fromisoformat(today) - date.fromisoformat(day)).days
    except ValueError:
        return -1


# ==========================================
# HANDLER
# ==========================================

def handler(event, context):
    from pipeline_io import read_pipeline_input, write_pipeline_output

    start_time = datetime.now(timezone.utc)
    handler_start = _now()
    print(f"Starting enrichment at {start_time.isoformat()}")

    # Read pre-screened stocks from S3
    data = read_pipeline_input(event)
    passing = data.get("passing_stocks", [])

    if not passing:
        return write_pipeline_output(
            {"enriched_stocks": [], "metadata": {"error": "No stocks provided"}},
            step_name="step3_enriched"
        )

    print(f"Input: {len(passing)} stocks from pre-screen")

    # STAGE 1: Bulk prices from Polygon (1 API call)
    polygon_key = get_polygon_key()
    trading_date = get_last_trading_day(polygon_key)
    print(f"  Stage 1: Polygon grouped daily for {trading_date}...")
    business_date = new_york_date()
    all_prices = fresh_prices(fetch_all_prices(polygon_key, trading_date), trading_date, business_date)
    print(f"  Got {len(all_prices)} prices (trading day {trading_date})")

    # Load foreign filer fundamentals from monthly reference file
    # These are 20-F/6-K filers not covered by the Frames API
    bucket = os.environ.get("RAW_DATA_BUCKET", "")
    if bucket:
        try:
            s3_ref = boto3.client("s3")
            ref_resp = s3_ref.get_object(Bucket=bucket, Key="reference/foreign_filer_fundamentals.json")
            foreign = load_foreign_filers(json.loads(ref_resp["Body"].read()), all_prices,
                                          {s.get("symbol") for s in passing}, business_date)
            passing.extend(foreign)
            if foreign:
                print(f"  Loaded {len(foreign)} foreign filers from reference file")
        except Exception as e:
            print(f"  Note: No foreign filer reference file yet ({e})")

    # STAGE 2: Local P/E calculation + pre-filter (zero API calls)
    print(f"  Stage 2: Local P/E + industry-relative pre-filter...")
    candidates, all_enriched, industry_pe_median, industry_pe_q1, pe_source_by_industry = local_prefilter(passing, all_prices)
    print(f"  Pre-filter: {len(candidates)} candidates for FMP (from {len(passing)})")
    for stock in all_enriched:
        if stock.get("price") is not None:
            stock["price_date"] = trading_date
    stamp_industry_as_of(all_enriched, trading_date)

    # STAGE 3: FMP enrichment (parallel, rate limited) + N1 tracked-stock refresh
    fmp_key = get_fmp_key()
    candidate_symbols = {s.get("symbol") for s in candidates}
    tracked = []
    table_name = os.environ.get("DATA_TABLE_NAME", "")
    if table_name:
        try:
            by_symbol = {s.get("symbol"): s for s in all_enriched}
            seeds = load_tracked_symbols(boto3.resource("dynamodb").Table(table_name))
            universe = {}
            if bucket and any(sd["symbol"] not in by_symbol for sd in seeds):
                # Tracked stocks that failed the pre-screen take today's EDGAR inputs (with their
                # period_end) from the Step 1 output, the same source a candidate has; LATEST only
                # fills in a stock that Step 1 does not list.
                universe = {u.get("symbol"): u for u in load_step1_universe(boto3.client("s3"), bucket)}
            for seed in seeds:
                sym = seed["symbol"]
                if sym in candidate_symbols:
                    continue
                if sym not in by_symbol and sym in universe:
                    seed = {**universe[sym], "company_name": seed.get("company_name") or universe[sym].get("company_name", ""),
                            "sic_industry": seed.get("sic_industry", ""), "tracking_status": seed["tracking_status"]}
                stock = by_symbol.get(sym) or seed       # pre-screen passer keeps its EDGAR inputs
                if stock is seed and industry_pe_median.get(seed.get("sic_industry")) is not None:
                    # not a pre-screen passer: its industry P/E median comes from this run's universe
                    stock["_pe_industry_median"] = stock["pe_industry_median"] = industry_pe_median[seed["sic_industry"]]
                if all_prices.get(sym):
                    stock["price"] = all_prices[sym]
                    stock["price_date"] = trading_date
                    stamp_industry_as_of([stock], trading_date)
                tracked.append(stock)
        except Exception as e:
            print(f"  WARN could not load tracked stocks for the FMP refresh: {e}")
    print(f"  Stage 3: FMP enrichment for {len(candidates)} candidates + {len(tracked)} tracked stocks...")
    fmp = run_fmp_enrichment(candidates, tracked, fmp_key, business_date,
                             start=handler_start, deadline=_lambda_deadline(context))
    fmp_enriched = fmp["enriched"]
    # Output: ALL candidates except those excluded by FMP (not found / below the market cap
    # floor) or deferred by the time budget (un-enriched stocks would fail Step 4 as Missing Data)
    final_candidates = [s for s in candidates if not s.get("_fmp_excluded") and not s.get("_fmp_deferred")]
    end_time = datetime.now(timezone.utc)
    duration = (end_time - start_time).total_seconds()

    pe_count = sum(1 for s in final_candidates if s.get("pe_ratio") is not None)
    peg_count = sum(1 for s in final_candidates if s.get("peg_ratio") is not None)

    # Persist industry P/E medians (+ Q1 for display) to DynamoDB (for full screen + dashboard)
    if industry_pe_median:
        try:
            import boto3 as _boto3
            from decimal import Decimal
            _dynamodb = _boto3.resource("dynamodb")
            _table_name = os.environ.get("DATA_TABLE_NAME", "")
            if _table_name:
                _table = _dynamodb.Table(_table_name)
                today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                with _table.batch_writer() as batch:
                    for industry, median_pe in industry_pe_median.items():
                        q1_pe = industry_pe_q1.get(industry, median_pe)
                        source = pe_source_by_industry.get(industry, "4-digit")
                        # Update existing INDUSTRY_AVG item with both pe thresholds
                        # + which SIC level produced them (4-digit or 3-digit fallback).
                        # Set `industry` too: for thin industries that got only a
                        # 3-digit-fallback P/E, no base item was created in Step 2,
                        # so this update_item would otherwise create a bare item
                        # with no `industry` field — which /industries skips.
                        _table.update_item(
                            Key={"PK": f"INDUSTRY_AVG#{industry}", "SK": "METRICS"},
                            UpdateExpression="SET pe_median = :med, pe_lower_quartile = :q1, pe_updated = :d, pe_source = :src, industry = if_not_exists(industry, :ind)",
                            ExpressionAttributeValues={
                                ":med": Decimal(str(median_pe)),
                                ":q1": Decimal(str(q1_pe)),
                                ":d": today,
                                ":src": source,
                                ":ind": industry,
                            },
                        )
                print(f"  Persisted P/E median + Q1 for {len(industry_pe_median)} industries")
        except Exception as e:
            print(f"  Warning: Could not persist P/E medians: {e}")

    tracked_symbols = {s.get("symbol") for s in tracked}
    tracked_unrefreshed = sorted(
        {s for s in fmp["deferred"] if s in tracked_symbols}
        | {s.get("symbol") for s in tracked if s.get("_fmp_excluded")}
        | set(fmp["tracked_incomplete"]))
    if tracked_unrefreshed:
        print(f"  WARN {len(tracked_unrefreshed)} tracked stocks not fully refreshed (their score may be None): "
              f"{tracked_unrefreshed}")
    result = {
        "enriched_stocks": final_candidates,
        # Tracked non-candidates after the FMP refresh (with whatever inputs they have): Step 4
        # computes their fundamental_score today. Kept out of enriched_stocks so candidate
        # behaviour and the Step 5 gates are unchanged.
        "tracked_stocks": tracked,
        "metadata": {
            "total_stocks": len(passing),
            "prices_matched": sum(1 for s in final_candidates if s.get("price")),
            "local_prefilter_pass": len(candidates),
            "fmp_enriched": fmp_enriched,
            "pe_available": pe_count,
            "peg_available": peg_count,
            "trading_date": trading_date,
            "tracked_refreshed": fmp["tracked_refreshed"],
            "tracked_unrefreshed": tracked_unrefreshed,
            "fmp_calls": fmp["fmp_calls"],
            "fmp_deferred": fmp["deferred"],
            "industries_with_pe_median": len(industry_pe_median),
            "duration_seconds": duration,
            "timestamp": end_time.isoformat(),
        },
    }

    print(f"Done in {duration:.1f}s. FMP calls: {fmp['fmp_calls']}")
    return write_pipeline_output(result, step_name="step3_enriched")
