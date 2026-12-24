"""
News Fetcher Lambda
===================
Step 5 in the pipeline.

Takes the list of passing/tracked stocks from the full screen (Step 4)
and fetches recent news articles for each using FMP /stable/news/stock.

FMP News:
- Requires Starter plan ($19/mo)
- Endpoint: /stable/news/stock?symbols=AAPL&limit=10
- Returns: symbol, publishedDate, publisher, title, text, url, image, site
- Rate limit: 300 requests/minute (very generous)
- Sources: Motley Fool, Seeking Alpha, Reuters, Bloomberg, etc.

Input (from Step Functions):
    event["passing_stocks"] — stocks that passed value filters

Output:
    - List of stocks with their recent articles attached
    - Articles include: title, description, source, url, published_at

Environment Variables:
    RAW_DATA_BUCKET - S3 bucket for storing raw news data
    DATA_TABLE_NAME - DynamoDB table for GRACE stocks lookup
    FMP_API_KEY_PARAM - SSM path for FMP API key
"""

import json
import os
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone

import boto3

from market_time import new_york_date
from news_select import (EVENT_WINDOW_DAYS, GUIDANCE_WINDOW_DAYS, cap_articles, detect_earnings_event,
                         filter_company_articles, is_title_evidence, needs_older_page, newest_date,
                         plan_tickertick_calls, split_by_freshness)
from news_text import EVENT_EVIDENCE_MAX_AGE_DAYS, NEWS_MAX_AGE_DAYS, dedupe_articles, normalize_title, published_utc
import sec_release

# AWS clients
s3_client = boto3.client("s3")
ssm_client = boto3.client("ssm")

# FMP API
FMP_BASE = "https://financialmodelingprep.com/stable"

# Rate limit: 300 requests/min → can go fast, but add small delay for safety
RATE_LIMIT_DELAY = 1.0  # seconds between requests

# TickerTick (free tier: 10 req/min). Calls are paced start-to-start and capped so
# the phase fits the 15-minute Lambda timeout even when every call times out:
# 20 s other work + 420 s phase budget + 15 s last call = about 465 s.
TT_PACE_SECONDS = 6.5
TT_MAX_CALLS = 45
TT_PHASE_BUDGET_S = 420
TT_MIN_REMAINING_MS = 150_000
# n=6 never reached the earnings items (HLIO: newest 6 were wrong-company noise); n=50 reaches back ~2 weeks.
TT_FEED_SIZE = 50
# 30 days = the guidance-penalty window: event detection and guidance evidence look this far back.
# Scoring uses the 14-day window (news_text.NEWS_MAX_AGE_DAYS), applied after the merge.
TT_MAX_AGE_DAYS = EVENT_EVIDENCE_MAX_AGE_DAYS
TT_MIN_DESCRIPTION_CHARS = 40
# A page whose 50 stories all fall in the newest 2 days hides older stories; `last=<last_id>` returns them.
TT_MAX_EXTRA_PAGES = 2
MAX_ARTICLES_PER_STOCK = 12

# Cache
_fmp_key = None


def get_fmp_key() -> str:
    global _fmp_key
    if not _fmp_key:
        param = os.environ.get("FMP_API_KEY_PARAM", "/stock-screener/fmp-api-key")
        resp = ssm_client.get_parameter(Name=param, WithDecryption=True)
        _fmp_key = resp["Parameter"]["Value"]
    return _fmp_key


def fetch_news_for_ticker(symbol: str, api_key: str, max_articles: int = 10) -> list[dict]:
    """
    Fetch recent news articles for a single stock ticker from FMP.
    Fallback for when batching doesn't return enough articles for a ticker.
    """
    url = (f"{FMP_BASE}/news/stock?symbols={symbol}&limit={max_articles}"
           f"&apikey={api_key}")
    req = urllib.request.Request(url, headers={"User-Agent": "StockScreener/2.0"})

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode())

        if not isinstance(data, list):
            return []

        return _normalize_articles(data, symbol)

    except urllib.error.HTTPError as e:
        print(f"  Warning: FMP news returned HTTP {e.code} for {symbol}")
        return []
    except Exception as e:
        print(f"  Warning: FMP news error for {symbol}: {e}")
        return []


def fetch_news_batch(symbols: list[str], api_key: str, articles_per_stock: int = 10) -> dict[str, list[dict]]:
    """
    Fetch news for multiple stocks in a single API call.

    FMP /stable/news/stock supports comma-separated symbols.
    The 'limit' parameter is TOTAL across all symbols (not per-symbol),
    so we set limit = len(symbols) × articles_per_stock to ensure coverage.

    Returns: {symbol: [articles]} dict
    """
    symbols_str = ",".join(symbols)
    total_limit = len(symbols) * articles_per_stock
    url = (f"{FMP_BASE}/news/stock?symbols={symbols_str}&limit={total_limit}"
           f"&apikey={api_key}")
    req = urllib.request.Request(url, headers={"User-Agent": "StockScreener/2.0"})

    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode())

        if not isinstance(data, list):
            return {sym: [] for sym in symbols}

        # Group articles by symbol
        result = {sym: [] for sym in symbols}
        for story in data:
            sym = story.get("symbol", "")
            if sym in result:
                result[sym].append(_normalize_article(story))
        if len(data) >= total_limit:
            # The shared limit was hit: one busy symbol can take every row (recorded: 30 of 30 were INTU).
            # Refetch each symbol that got fewer than its share on its own.
            for sym in symbols:
                if len(result[sym]) < articles_per_stock:
                    result[sym] = fetch_news_for_ticker(sym, api_key, articles_per_stock) or result[sym]
        return result

    except Exception as e:
        print(f"  Warning: Batch news fetch error: {e}")
        return {sym: [] for sym in symbols}


def _normalize_article(story: dict) -> dict:
    """Normalize a single FMP news story to our standard schema."""
    return {
        "title": story.get("title", ""),
        "description": story.get("text", ""),  # FMP 'text' = article summary
        "url": story.get("url", ""),
        "source": story.get("publisher", "") or story.get("site", ""),
        "published_at": story.get("publishedDate", ""),
        "image": story.get("image", ""),
        "ticker": story.get("symbol", ""),
    }


def _normalize_articles(data: list, symbol: str) -> list[dict]:
    """Normalize a list of FMP news stories."""
    articles = []
    for story in data:
        article = _normalize_article(story)
        article["ticker"] = symbol  # Ensure ticker is set
        articles.append(article)
    return articles


def fetch_tickertick_page(symbol: str, last_id: str = None, max_articles: int = TT_FEED_SIZE) -> tuple:
    """
    Fetch one page of news from TickerTick (free, no API key needed).
    Catches articles from sources FMP doesn't cover (tickerreport, gurufocus, sec.gov, etc.)
    `last_id` is the `last_id` of the previous response; the feed then returns older stories.
    Rate limit: 10 req/min — caller must pace. Returns (articles, last_id).
    """
    url = f"https://api.tickertick.com/feed?q=tt:{symbol.lower()}&lang=en&n={max_articles}"
    if last_id:
        url += f"&last={last_id}"
    req = urllib.request.Request(url, headers={"User-Agent": "StockScreener/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
        stories = data.get("stories", [])
        articles = []
        for story in stories:
            ts = story.get("time", 0)
            # Convert ms timestamp to a UTC date string (same convention as FMP)
            pub_date = ""
            if ts and ts > 0:
                pub_date = datetime.fromtimestamp(ts / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            articles.append({
                "title": story.get("title", ""),
                "description": story.get("description", ""),
                "url": story.get("url", ""),
                "source": story.get("site", ""),
                "published_at": pub_date,
                "image": "",
                "ticker": symbol,
            })
        return articles, data.get("last_id")
    except Exception as e:
        print(f"  TickerTick error for {symbol}: {e}")
        return [], None


def _decimal_number(value):
    """json default for DynamoDB Decimals: whole numbers stay int (extraction_count), others float."""
    return int(value) if value == int(value) else float(value)


GUIDANCE_NUMBERS = ("extraction_count", "input_chars", "confidence")


def _guidance_numbers(signal: dict) -> dict:
    """Numeric guidance fields as numbers. A signal written with numbers as strings (a one-off repair
    script, 2026-12-01: extraction_count "1") stopped Step 5; such a value is converted, and one that
    is not a number is dropped (treated as absent)."""
    out = dict(signal)
    for name in GUIDANCE_NUMBERS:
        value = out.get(name)
        if isinstance(value, str):
            try:
                number = float(value)
                out[name] = int(number) if number == int(number) and name != "confidence" else number
            except ValueError:
                out.pop(name)
    return out


def load_latest_signals(table, symbols: list[str]) -> dict[str, dict]:
    """
    Read-only: per symbol, the stored news_price_divergence (advisory flag from
    Step 7), the stored guidance event date, and prior_guidance (identity of the
    last extraction: event_key, event_date, input_chars, extraction_count) so
    Step 6 can skip events it already extracted. Symbols that fail to read are omitted.
    """
    signals = {}
    for sym in symbols:
        try:
            item = table.get_item(
                Key={"PK": f"STOCK#{sym}", "SK": "LATEST"},
                ProjectionExpression="news_price_divergence, guidance_signal.event_key, "
                                     "guidance_signal.event_date, guidance_signal.input_chars, "
                                     "guidance_signal.extraction_count",
            ).get("Item") or {}
        except Exception as e:
            print(f"  Warning: could not read LATEST signals for {sym}: {e}")
            continue
        divergence = item.get("news_price_divergence")
        prior_guidance = item.get("guidance_signal")
        signals[sym] = {
            # Decimal -> float so the value survives the JSON pipeline output
            "news_price_divergence": json.loads(json.dumps(divergence, default=float)) if divergence else None,
            "prior_event_date": (prior_guidance or {}).get("event_date"),
            "prior_guidance": _guidance_numbers(json.loads(json.dumps(prior_guidance, default=_decimal_number)))
                              if prior_guidance else None,
        }
    return signals


# SEC earnings releases: fetched only for stocks whose guidance for the event can still be extracted
# (Step 6 extracts an event at most twice). 3 SEC requests per stock plus one ticker list.
RELEASE_MAX_STOCKS = 15
RELEASE_MIN_REMAINING_MS = 120_000
CONSENSUS_LOOKBACK_DAYS = 10


def _sec_get(url: str):
    """Body of an SEC URL as text, or None. Paced under SEC's 10 requests/second; large exhibits are cut."""
    import requests
    try:
        resp = requests.get(url, headers=sec_release.SEC_HEADERS, timeout=20, stream=True)
        if resp.status_code != 200:
            print(f"    SEC {resp.status_code}: {url}")
            return None
        body = resp.raw.read(sec_release.MAX_EXHIBIT_BYTES, decode_content=True)
        return body.decode(resp.encoding or "utf-8", errors="replace")
    except Exception as e:
        print(f"    Warning: SEC request failed {url}: {type(e).__name__}: {e}")
        return None
    finally:
        time.sleep(0.15)


def load_consensus_before(table, symbol: str, event_date: str):
    """The analyst-estimate snapshot (SCORE#{date}.estimates) of the newest day BEFORE the event, within
    CONSENSUS_LOOKBACK_DAYS, as {"as_of", ...estimate fields}; None if there is none. A snapshot of the
    event day itself may already reflect the release, so it is never used."""
    from boto3.dynamodb.conditions import Key
    try:
        day = date.fromisoformat(event_date)
        resp = table.query(
            KeyConditionExpression=Key("PK").eq(f"STOCK#{symbol}") & Key("SK").between(
                f"SCORE#{(day - timedelta(days=CONSENSUS_LOOKBACK_DAYS)).isoformat()}",
                f"SCORE#{(day - timedelta(days=1)).isoformat()}"),
            ProjectionExpression="SK, estimates", ScanIndexForward=False)
    except Exception as e:
        print(f"  Warning: could not read consensus snapshots for {symbol}: {e}")
        return None
    for item in resp.get("Items", []):
        estimates = item.get("estimates")
        if estimates:
            return {"as_of": item["SK"][len("SCORE#"):], **json.loads(json.dumps(estimates, default=_decimal_number))}
    return None


def load_release_inputs(table, events: dict, signals: dict, get=None) -> dict:
    """
    {symbol: {"earnings_release": ..., "consensus_before": ...}} for stocks with an earnings event whose
    guidance can still be extracted (no extraction for the event yet, or one). Newest events first,
    at most RELEASE_MAX_STOCKS. Missing pieces are left out; a failure never stops the step.
    """
    get = get or _sec_get
    wanted = []
    for sym, event in events.items():
        if not event:
            continue
        prior = signals.get(sym, {}).get("prior_guidance") or {}
        if prior.get("event_key") == f"{sym}:{event['event_date']}" and (prior.get("extraction_count") or 1) >= 2:
            continue
        wanted.append((event["event_date"], sym))
    wanted = [sym for _d, sym in sorted(wanted, reverse=True)[:RELEASE_MAX_STOCKS]]
    if not wanted:
        return {}
    ciks = {}
    try:
        ciks = sec_release.ticker_ciks(json.loads(get(sec_release.TICKERS_URL) or "{}"))
    except ValueError:
        print("  Warning: SEC ticker list unreadable; no earnings releases this run")
    out = {}
    for sym in wanted:
        inputs = {}
        cik = ciks.get(sym)
        if cik:
            release = sec_release.fetch_earnings_release(cik, events[sym]["event_date"], get)
            if release:
                inputs["earnings_release"] = release
        if table is not None:
            consensus = load_consensus_before(table, sym, events[sym]["event_date"])
            if consensus:
                inputs["consensus_before"] = consensus
        if inputs:
            out[sym] = inputs
    print(f"  Earnings inputs: {len(wanted)} events, {sum('earnings_release' in v for v in out.values())} SEC releases, "
          f"{sum('consensus_before' in v for v in out.values())} pre-release consensus snapshots")
    return out


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _remaining_ms(context) -> float:
    getter = getattr(context, "get_remaining_time_in_millis", None)
    return getter() if getter else float("inf")


def _recent_company_articles(tt_articles: list, symbol: str, company_name: str, today: str) -> list:
    """TickerTick items about this company that are at most TT_MAX_AGE_DAYS old."""
    cutoff = datetime.fromisoformat(today).replace(tzinfo=timezone.utc).timestamp() - TT_MAX_AGE_DAYS * 86400
    fresh = []
    for a in filter_company_articles(tt_articles, symbol, company_name):
        try:
            ts = datetime.strptime(a.get("published_at") or "", "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
        if ts >= cutoff:
            fresh.append(a)
    return fresh


def merge_tickertick(fmp_articles: list, tt_articles: list, symbol: str, company_name: str, today: str,
                     prior_event_date: str = None) -> tuple:
    """
    Merge TickerTick stories into the FMP articles. Returns (event, articles, n_recent, n_usable).
    The event is detected on all recent company stories first: short items (sec.gov, empty
    Seeking Alpha) still evidence an event. Short items are then dropped unless the title
    alone is an earnings/analyst item.
    """
    tt_recent = _recent_company_articles(tt_articles, symbol, company_name, today)
    event = detect_earnings_event(fmp_articles + tt_recent, today, GUIDANCE_WINDOW_DAYS,
                                  prior_event_date=prior_event_date)
    usable = [a for a in tt_recent
              if len(a.get("description") or "") >= TT_MIN_DESCRIPTION_CHARS or is_title_evidence(a)]
    return event, fmp_articles + usable, len(tt_recent), len(usable)


def store_raw_news(bucket_name: str, data: list, symbol: str):
    """Store raw news data in S3, organized by date and ticker."""
    now = datetime.now(timezone.utc)
    key = (
        f"raw/news/{now.strftime('%Y/%m/%d')}/"
        f"{symbol}_{now.strftime('%Y%m%d_%H%M%S')}.json"
    )

    s3_client.put_object(
        Bucket=bucket_name,
        Key=key,
        Body=json.dumps(data, default=str),
        ContentType="application/json",
    )
    return key


def handler(event, context):
    """
    Lambda entry point. Called by Step Functions after stock-screener.

    Input event:
        event["passing_stocks"] — stocks that passed the screen
        event["near_misses"] — optional: near-miss stocks to also track news for

    Output:
        List of stocks with articles attached, ready for sentiment analysis.
    """
    from pipeline_io import read_pipeline_input, write_pipeline_output

    start_time = _now_utc()
    print(f"Starting news fetch at {start_time.isoformat()}")

    # Read input from S3 if needed (Step Functions payload limit workaround)
    data = read_pipeline_input(event)

    # Get passing stocks (Step Functions only passes stocks that cleared the full screen)
    passing_stocks = data.get("passing_stocks", [])

    # Investability gate: only stocks worth full analysis get news/sentiment/competition
    # - Average daily volume > 100K (can enter/exit position)
    # - At least 1 analyst covering (basic price discovery)
    # Stocks failing this gate still passed fundamentals but aren't investable
    qualified_stocks = []
    for stock in passing_stocks:
        avg_vol = stock.get("average_volume") or 0
        has_analyst = stock.get("analyst_recommendation") is not None
        if avg_vol >= 100_000 and has_analyst:
            qualified_stocks.append(stock)

    gated_count = len(passing_stocks) - len(qualified_stocks)
    if gated_count > 0:
        print(f"  Investability gate: {len(passing_stocks)} passed filters → {len(qualified_stocks)} qualify (volume>100K + analyst)")
        print(f"  Excluded: {gated_count} stocks (low volume or no analyst coverage)")
    passing_stocks = qualified_stocks

    # Also include ACTIVE, GRACE and MANUAL tracked stocks from DynamoDB
    # (they need fresh news/sentiment/competition even if they failed today's filters).
    # Each carries the fundamental_score Step 4 computed today (never one read from LATEST).
    scores_today = {}
    for row in data.get("all_screened", []) + data.get("tracked_screened", []):
        scores_today[row.get("symbol")] = row
    tracked_stocks = []
    table = None
    try:
        import boto3
        table_name = os.environ.get("DATA_TABLE_NAME", "")
        if table_name:
            dynamodb = boto3.resource("dynamodb")
            table = dynamodb.Table(table_name)
            passing_symbols = {s.get("symbol") for s in passing_stocks}
            seen = set()
            manual_marks = []
            def add(item):
                symbol = item.get("symbol")
                if symbol in passing_symbols or symbol in seen:
                    return
                seen.add(symbol)
                row = scores_today.get(symbol) or {}
                tracked_stocks.append({
                    "symbol": symbol,
                    "company_name": item.get("company_name", ""),
                    "sic_industry": item.get("sic_industry", ""),
                    "price": float(item["price"]) if item.get("price") else None,
                    "fundamental_score": row.get("fundamental_score"),
                    "fundamental_score_as_of": row.get("fundamental_score_as_of"),
                    "step4_failed_filters": [name for name, r in (row.get("filter_results") or {}).items()
                                             if r.get("passes") is False],
                })
            for status in ["GRACE", "ACTIVE", "MANUAL"]:
                resp = table.query(
                    IndexName="tracking-status-index",
                    KeyConditionExpression=boto3.dynamodb.conditions.Key("tracking_status").eq(status),
                )
                for item in resp.get("Items", []):
                    if item.get("SK") == "LATEST":
                        add(item)
                    elif item.get("SK") == "TRACKING" and status == "MANUAL":
                        manual_marks.append(item.get("symbol"))
            for symbol in manual_marks:
                if symbol in seen or symbol in passing_symbols:
                    continue
                latest = table.get_item(Key={"PK": f"STOCK#{symbol}", "SK": "LATEST"}).get("Item")
                if latest:
                    add(latest)
            if tracked_stocks:
                print(f"  Including {len(tracked_stocks)} tracked stocks (ACTIVE+GRACE+MANUAL) for news refresh")
    except Exception as e:
        print(f"  Warning: Could not load tracked stocks: {e}")
    all_stocks = passing_stocks + tracked_stocks
    symbols = [s.get("symbol") for s in all_stocks if s.get("symbol")]

    if not symbols:
        print("No stocks to fetch news for")
        return {
            "stocks_with_news": [],
            "metadata": {
                "stocks_requested": 0,
                "articles_fetched": 0,
                "timestamp": start_time.isoformat(),
            },
        }

    print(f"Fetching news for {len(symbols)} stocks: {symbols[:10]}...")

    # Configuration
    api_key = get_fmp_key()
    bucket_name = os.environ.get("RAW_DATA_BUCKET")

    # Fetch news in batches of 5 symbols (FMP limit is total, not per-symbol)
    # Batching: 5 symbols × 10 articles = limit=50 per call
    # For 20 stocks = 4 API calls instead of 20
    BATCH_SIZE = 5
    stocks_with_news = []
    total_articles = 0
    all_fetched = {}  # symbol → articles

    for batch_start in range(0, len(symbols), BATCH_SIZE):
        batch = symbols[batch_start:batch_start + BATCH_SIZE]
        batch_results = fetch_news_batch(batch, api_key, articles_per_stock=6)

        for sym, articles in batch_results.items():
            all_fetched[sym] = articles

        print(f"  Batch {batch_start//BATCH_SIZE + 1}: {batch} → "
              f"{sum(len(a) for a in batch_results.values())} articles")

        # Rate limiting between batches
        if batch_start + BATCH_SIZE < len(symbols):
            time.sleep(RATE_LIMIT_DELAY)

    # For any stock that got 0 articles from batching, try individual FMP fetch
    for sym in symbols:
        if not all_fetched.get(sym):
            articles = fetch_news_for_ticker(sym, api_key)
            all_fetched[sym] = articles
            if articles:
                print(f"  {sym}: fallback individual FMP fetch → {len(articles)} articles")
            time.sleep(0.5)

    # Earnings events and divergence flags decide who gets a TickerTick call
    today = new_york_date()
    stock_by_symbol = {s.get("symbol"): s for s in all_stocks}
    signals = load_latest_signals(table, symbols) if table is not None else {}
    events = {}          # event inside the 30-day guidance window (attached to the output)
    trigger = {}         # event inside the 7-day TickerTick trigger window
    for sym in symbols:
        prior = signals.get(sym, {}).get("prior_event_date")
        fmp_articles = all_fetched.get(sym, [])
        events[sym] = detect_earnings_event(fmp_articles, today, GUIDANCE_WINDOW_DAYS, prior_event_date=prior)
        trigger[sym] = detect_earnings_event(fmp_articles, today, EVENT_WINDOW_DAYS)

    def pending_event(sym):
        """30-day event whose guidance has not been extracted yet."""
        event = events.get(sym)
        if not event:
            return None
        prior_guidance = signals.get(sym, {}).get("prior_guidance") or {}
        extracted = prior_guidance.get("event_key") == f"{sym}:{event['event_date']}"
        return None if extracted else event

    candidates = [{
        "symbol": sym,
        # Coverage means articles that can still be scored: stale FMP rows do not count
        "fmp_count": len(split_by_freshness(all_fetched.get(sym, []), start_time, has_event=False)[0]),
        "earnings_event": trigger[sym],
        "pending_event": pending_event(sym),
        "divergence": bool(signals.get(sym, {}).get("news_price_divergence")),
    } for sym in symbols]
    selected, deferred = plan_tickertick_calls(candidates, TT_MAX_CALLS, today)
    print(f"  TickerTick plan: {len(selected)} stocks (cap {TT_MAX_CALLS} calls incl. extra pages), "
          f"{len(deferred)} deferred {deferred[:10]}, {sum(1 for e in trigger.values() if e)} events in "
          f"{EVENT_WINDOW_DAYS}d, {sum(1 for c in candidates if c['pending_event'])} events pending guidance, "
          f"{sum(1 for c in candidates if c['divergence'])} divergence flags")
    # TickerTick: 10 req/min free tier, paced start-to-start so a slow response does not add idle time
    tt_started = time.monotonic()
    last_call_start = None
    calls_made = 0
    stop = False
    for sym in selected:
        if stop:
            break
        company_name = stock_by_symbol.get(sym, {}).get("company_name", "")
        tt_articles, last_id, anchor = [], None, None
        for page_no in range(1 + TT_MAX_EXTRA_PAGES):
            if calls_made >= TT_MAX_CALLS:
                stop = True
                break
            if time.monotonic() - tt_started >= TT_PHASE_BUDGET_S:
                print(f"  TickerTick phase budget {TT_PHASE_BUDGET_S}s reached after {calls_made} calls")
                stop = True
                break
            if _remaining_ms(context) < TT_MIN_REMAINING_MS:
                print(f"  Lambda time nearly out, stopping TickerTick after {calls_made} calls")
                stop = True
                break
            if last_call_start is not None:
                wait = TT_PACE_SECONDS - (time.monotonic() - last_call_start)
                if wait > 0:
                    time.sleep(wait)
            last_call_start = time.monotonic()
            page, last_id = fetch_tickertick_page(sym, last_id)
            calls_made += 1
            tt_articles += page
            if page_no == 0:
                anchor = newest_date(page)
            if not (last_id and needs_older_page(page, anchor, TT_FEED_SIZE)):
                break
        if not tt_articles:
            continue
        events[sym], all_fetched[sym], n_recent, n_usable = merge_tickertick(
            all_fetched.get(sym, []), tt_articles, sym, company_name, today,
            signals.get(sym, {}).get("prior_event_date"))
        print(f"    {sym}: TickerTick {len(tt_articles)} stories, {n_recent} about the company, "
              f"{n_usable} usable")
    print(f"  TickerTick calls: planned {len(selected)} stocks, made {calls_made} calls")
    release_inputs = {}
    if _remaining_ms(context) >= RELEASE_MIN_REMAINING_MS:
        release_inputs = load_release_inputs(table, events, signals)
    else:
        print("  Lambda time nearly out, skipping SEC earnings releases")
    # Build output. The published_at filter runs here, for FMP and TickerTick articles alike and
    # before sentiment: undated and older-than-window articles never leave this step.
    dropped = {"stale": 0, "undated": 0, "evidence_only": 0}
    for symbol in symbols:
        stock_data = stock_by_symbol.get(symbol, {})
        name = stock_data.get("company_name", "")
        event = events.get(symbol)
        fresh, evidence, stats = split_by_freshness(all_fetched.get(symbol, []), start_time, has_event=bool(event))
        deduped, _ = dedupe_articles(fresh, name, symbol)
        fresh_titles = {normalize_title(a.get("title", ""), name, symbol) for a in deduped}
        evidence, _ = dedupe_articles(evidence, name, symbol)
        evidence = [a for a in evidence if normalize_title(a.get("title", ""), name, symbol) not in fresh_titles]
        articles = cap_articles(deduped + evidence, MAX_ARTICLES_PER_STOCK)
        total_articles += len(articles)
        for key in dropped:
            dropped[key] += stats[key]
        scored_pool = [a for a in articles if not a.get("evidence_only")]
        newest = max(scored_pool, key=lambda a: published_utc(a.get("published_at")), default=None)

        stock_out = {
            **stock_data,
            "articles": articles,
            "article_count": len(articles),
            "news_as_of": start_time.isoformat(),
            "newest_article_at": newest["published_at"] if newest else None,
            "articles_dropped_stale": stats["stale"],
            "articles_dropped_undated": stats["undated"],
        }
        if event:
            stock_out["earnings_event"] = {**event, "event_key": f"{symbol}:{event['event_date']}"}
            stock_out.update(release_inputs.get(symbol, {}))
        divergence = signals.get(symbol, {}).get("news_price_divergence")
        if divergence:
            stock_out["news_price_divergence"] = divergence
        prior_guidance = signals.get(symbol, {}).get("prior_guidance")
        if prior_guidance:
            stock_out["prior_guidance"] = prior_guidance
        stocks_with_news.append(stock_out)

        # Store raw news in S3
        if bucket_name and articles:
            store_raw_news(bucket_name, articles, symbol)

    # Build response
    end_time = _now_utc()
    duration = (end_time - start_time).total_seconds()

    result = {
        "stocks_with_news": stocks_with_news,
        "metadata": {
            "stocks_requested": len(symbols),
            "articles_fetched": total_articles,
            "news_as_of": start_time.isoformat(),
            "max_age_days": NEWS_MAX_AGE_DAYS,
            "evidence_max_age_days": EVENT_EVIDENCE_MAX_AGE_DAYS,
            "articles_dropped_stale": dropped["stale"],
            "articles_dropped_undated": dropped["undated"],
            "duration_seconds": duration,
            "timestamp": end_time.isoformat(),
        },
    }

    print(f"Done in {duration:.1f}s. Fetched {total_articles} articles "
          f"for {len(symbols)} stocks.")

    return write_pipeline_output(result, step_name="step5_news")
