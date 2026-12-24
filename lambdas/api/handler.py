"""
API Lambda Handler
==================
Serves REST endpoints for the React frontend.

This is a single Lambda that handles all API routes. API Gateway passes
the HTTP method and path, and we route to the appropriate handler function.

Why one Lambda instead of one-per-endpoint?
- Fewer cold starts (one function stays warm, not five)
- Shared code (DynamoDB client, response helpers) isn't duplicated
- Simpler deployment
- For our scale (~100 req/day), this is the right trade-off
- When you need to scale to millions of requests, you'd split them

Endpoints:
    GET  /stocks              → List all tracked stocks with latest scores
    GET  /stocks/{ticker}     → Single stock detail
    GET  /stocks/{ticker}/history → Score history (for trend charts)
    POST /stocks/{ticker}/track  → Manually track a stock
    DELETE /stocks/{ticker}/track → Stop tracking a stock
    GET  /pipeline/status     → Latest pipeline run info

Environment Variables:
    DATA_TABLE_NAME - DynamoDB table name
"""

import json
import os
from datetime import datetime, timezone
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key, Attr

# US-Eastern business-date helper (dependency-free). Mark/track dates are keyed
# on the US market day, consistent with the pipeline.
from et_date import eastern_today
from news_select import filter_company_articles
from freshness import INDUSTRY_AVG_MAX_AGE_DAYS, industry_avg_stale, parse_day, stale_report
from news_text import NEWS_MAX_AGE_DAYS, is_fresh

# DynamoDB
dynamodb = boto3.resource("dynamodb")
TABLE_NAME = os.environ.get("DATA_TABLE_NAME", "stock-screener-data")


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def get_table():
    return dynamodb.Table(TABLE_NAME)


# ==========================================
# RESPONSE HELPERS
# ==========================================

def response(status_code: int, body: dict) -> dict:
    """
    Build an API Gateway response.

    API Gateway expects this exact format:
    - statusCode: HTTP status
    - headers: must include CORS headers for browser access
    - body: JSON string (not a dict — API Gateway requires stringified JSON)
    """
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",  # CORS — allows any frontend to call this
            "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
        },
        "body": json.dumps(body, default=str),
    }


def decimal_to_float(obj):
    """Convert DynamoDB Decimal types to float for JSON serialization."""
    if isinstance(obj, Decimal):
        return float(obj)
    elif isinstance(obj, dict):
        return {k: decimal_to_float(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [decimal_to_float(i) for i in obj]
    return obj


# ==========================================
# ROUTE HANDLERS
# ==========================================

def attach_staleness(stock: dict, today: str) -> None:
    """
    `data_staleness`: the elements of a stored row that are older than their maximum age TODAY
    (freshness.ELEMENTS). The pipeline checks at write time; this catches a row that aged since,
    for example when a run was missed, so the UI never shows an old number as current.
    """
    stock["data_staleness"] = stale_report(stock, today)


def attach_score_status(stock: dict) -> None:
    """
    Step 7 stores no investability_score when the fundamental score could not be computed today
    (an input is missing or stale), so the key is absent. Return it as an explicit null with
    `score_not_computable` true, so the UI shows "not computable" instead of a number or a gap.
    """
    for key in ("investability_score", "fundamental_score"):
        stock.setdefault(key, None)
    stock["score_not_computable"] = stock["investability_score"] is None


def attach_industry_staleness(row: dict, today: str) -> None:
    """Industry averages carry the day they were computed and whether that is older than 7 days."""
    day = parse_day(row.get("last_updated"))
    row["as_of"] = day.isoformat() if day else None
    row["stale"] = industry_avg_stale(row, today)
    row["max_age_days"] = INDUSTRY_AVG_MAX_AGE_DAYS


def get_stocks():
    """
    GET /stocks — List all tracked stocks with their latest scores.

    Queries the GSI (tracking-status-index) to find all ACTIVE and GRACE stocks,
    then deduplicates (GSI returns both LATEST and TRACKING items).

    Returns a list sorted by investability score (highest first).
    """
    table = get_table()

    all_stocks = []
    seen_symbols = set()
    # Manual-track snapshots keyed by symbol: {symbol: {mark_price, mark_date}}
    mark_snapshots = {}
    # grace_start (from TRACKING) keyed by symbol — anchor for grace-days-left.
    grace_start_by_symbol = {}

    for status in ["ACTIVE", "GRACE", "MANUAL"]:
        result = table.query(
            IndexName="tracking-status-index",
            KeyConditionExpression=Key("tracking_status").eq(status),
        )
        for item in result.get("Items", []):
            symbol = item.get("symbol", "")
            # Capture the manual-mark snapshot from the TRACKING item so we can
            # attach it to the stock's LATEST row below (for "since mark" %change).
            # A mark is independent of screen status: a marked stock may show up
            # under ACTIVE/GRACE (if it also passes the screen) or MANUAL. We key
            # off the presence of mark_price, not the tracking_status.
            if item.get("SK") == "TRACKING":
                if item.get("mark_price") is not None:
                    mark_snapshots[symbol] = {
                        "mark_price": decimal_to_float(item.get("mark_price")),
                        "mark_date": item.get("mark_date") or item.get("first_tracked"),
                    }
                if item.get("grace_start"):
                    grace_start_by_symbol[symbol] = item.get("grace_start")
            # Only take LATEST items (which have investability_score)
            # Skip TRACKING items to avoid duplicates
            if symbol in seen_symbols:
                continue
            if item.get("SK") != "LATEST":
                continue
            seen_symbols.add(symbol)
            item["_tracking_status"] = status
            all_stocks.append(decimal_to_float(item))

    # A manually-tracked stock may not have surfaced a LATEST row above (e.g. it
    # doesn't pass the screen and its LATEST isn't tagged MANUAL on the GSI).
    # Pull those LATEST rows in directly so the mark still shows on the dashboard.
    for symbol in mark_snapshots:
        if symbol in seen_symbols:
            continue
        latest = table.get_item(
            Key={"PK": f"STOCK#{symbol}", "SK": "LATEST"}
        ).get("Item")
        if latest:
            seen_symbols.add(symbol)
            latest["_tracking_status"] = "MANUAL"
            all_stocks.append(decimal_to_float(latest))

    # Attach the mark snapshot + live "since mark" %change to marked stocks.
    for s in all_stocks:
        snap = mark_snapshots.get(s.get("symbol"))
        if not snap:
            continue
        s["is_marked"] = True
        s["mark_price"] = snap["mark_price"]
        s["mark_date"] = snap["mark_date"]
        mp = snap["mark_price"]
        cur = s.get("price")
        if mp and cur is not None and mp > 0:
            s["mark_change_pct"] = round((cur - mp) / mp * 100, 2)

    # Grace-days-left for GRACE stocks: removed at last_passed + 30 days.
    grace_period = int(os.environ.get("GRACE_PERIOD_DAYS", "30"))
    today_et = eastern_today()
    for s in all_stocks:
        attach_staleness(s, today_et)
        attach_score_status(s)
        if s.get("tracking_status") == "GRACE":
            gs = grace_start_by_symbol.get(s.get("symbol"))
            if gs:
                try:
                    from datetime import date
                    days_in_grace = (date.fromisoformat(today_et) - date.fromisoformat(gs)).days
                    s["grace_days_left"] = max(0, grace_period - days_in_grace)
                except (ValueError, TypeError):
                    pass

    # Sort by investability score (highest first)
    # Highest first; a stock with no computable investability (missing key) goes last
    all_stocks.sort(key=lambda s: (s.get("investability_score") is not None, s.get("investability_score") or 0),
                    reverse=True)

    return response(200, {
        "stocks": all_stocks,
        "count": len(all_stocks),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })


def get_stock_detail(ticker: str):
    """
    GET /stocks/{ticker} — Full detail for a single stock.

    Returns the LATEST item which contains all current data:
    fundamentals, sentiment, scores, tracking status.
    """
    table = get_table()

    result = table.get_item(
        Key={"PK": f"STOCK#{ticker.upper()}", "SK": "LATEST"}
    )

    item = result.get("Item")
    if not item:
        return response(404, {"error": f"Stock {ticker} not found or not tracked"})

    stock = decimal_to_float(item)
    attach_staleness(stock, eastern_today())
    attach_score_status(stock)
    return response(200, {"stock": stock})


def get_stock_history(ticker: str):
    """
    GET /stocks/{ticker}/history — Score history over time.

    Queries all SCORE#date items for the given stock.
    Returns a time series that the frontend renders as a chart.

    The sort key (SK) starts with "SCORE#" followed by a date (YYYY-MM-DD),
    so querying with begins_with gives us all historical scores in order.
    """
    table = get_table()

    result = table.query(
        KeyConditionExpression=(
            Key("PK").eq(f"STOCK#{ticker.upper()}")
            & Key("SK").begins_with("SCORE#")
        ),
        ScanIndexForward=True,  # Oldest first (chronological for charts)
    )

    items = [decimal_to_float(item) for item in result.get("Items", [])]

    return response(200, {
        "ticker": ticker.upper(),
        "history": items,
        "data_points": len(items),
    })


def get_stock_news(ticker: str):
    """
    GET /stocks/{ticker}/news — Analyzed news articles for a stock.

    Primary: serves pipeline-analyzed articles from DynamoDB (with risk flags per article).
    Fallback: fetches live from TickerTick if the stock has no ARTICLES item.
    Both paths drop undated articles and articles older than NEWS_MAX_AGE_DAYS: a stored item
    ages after a missed run, so the window is applied again at read time. `as_of` is when the
    stored list was written (or the request time for live news).
    """
    now = _now_utc()
    table = get_table()

    # Try DynamoDB first (has risk flags and sentiment per article)
    result = table.get_item(
        Key={"PK": f"STOCK#{ticker.upper()}", "SK": "ARTICLES"}
    )
    item = result.get("Item")
    if item is not None:
        articles = [a for a in decimal_to_float(item.get("articles", []))
                    if is_fresh(a.get("published_at"), now, NEWS_MAX_AGE_DAYS)]
        return response(200, {
            "ticker": ticker.upper(),
            "articles": articles,
            "count": len(articles),
            "source": "pipeline_analyzed",
            "as_of": item.get("last_updated"),
            "max_age_days": NEWS_MAX_AGE_DAYS,
        })

    # Fallback: live from TickerTick (no risk flags)
    import requests as http_requests
    try:
        url = "https://api.tickertick.com/feed"
        params = {"q": f"tt:{ticker.lower()}", "lang": "en", "n": 15}
        resp = http_requests.get(url, params=params, timeout=10)

        if resp.status_code == 200:
            data = resp.json()
            stories = data.get("stories", [])
            # TickerTick tags every story that mentions the name (AMD Helios, Helios Towers) with the ticker
            latest = table.get_item(Key={"PK": f"STOCK#{ticker.upper()}", "SK": "LATEST"},
                                    ProjectionExpression="company_name").get("Item") or {}
            stories = filter_company_articles(stories, ticker.upper(), latest.get("company_name", ""))
            articles = [{
                "title": s.get("title", ""),
                "description": s.get("description", ""),
                "url": s.get("url", ""),
                "source": s.get("site", ""),
                "published_at": s.get("time", 0),
                "risk_flags": [],
            } for s in stories if is_fresh(s.get("time", 0), now, NEWS_MAX_AGE_DAYS)]

            return response(200, {
                "ticker": ticker.upper(),
                "articles": articles,
                "count": len(articles),
                "source": "tickertick_live",
                "as_of": now.isoformat(),
                "max_age_days": NEWS_MAX_AGE_DAYS,
            })
    except Exception:
        pass

    return response(200, {
        "ticker": ticker.upper(),
        "articles": [],
        "count": 0,
        "source": "none",
        "as_of": now.isoformat(),
        "max_age_days": NEWS_MAX_AGE_DAYS,
    })


def track_stock(ticker: str):
    """
    POST /stocks/{ticker}/track — Manually track a stock.

    Adds a TRACKING item with status=MANUAL and snapshots the current
    closing price (mark_price) + mark_date. The snapshot is the baseline
    for the "since mark" % change reported while tracked and persisted to
    the tracking-history record when the stock is later untracked.

    This stock will also get news/sentiment analysis on future pipeline
    runs even if it doesn't pass the value screen.
    """
    table = get_table()
    sym = ticker.upper()
    now = datetime.now(timezone.utc).isoformat()
    today = eastern_today()  # US market calendar date (not UTC)

    mark_price = _get_current_price(sym)

    item = {
        "PK": f"STOCK#{sym}",
        "SK": "TRACKING",
        "symbol": sym,
        "tracking_status": "MANUAL",
        "first_tracked": today,
        "mark_date": today,
        "last_updated": now,
    }
    if mark_price is not None:
        item["mark_price"] = Decimal(str(mark_price))

    table.put_item(Item=item)

    return response(200, {
        "message": f"{sym} is now manually tracked",
        "status": "MANUAL",
        "mark_price": mark_price,
        "mark_date": today,
    })


def untrack_stock(ticker: str):
    """
    DELETE /stocks/{ticker}/track — Stop tracking a stock.

    Before removing the TRACKING item, we persist a tracking-history
    record (SK=TRACK_HIST#{unmark_timestamp}) capturing the mark price/date,
    the unmark price/date, and the % change over the tracked stint. This
    lets the user review how each tracked idea performed over time.

    Returns the final % change so the UI can report it immediately.
    """
    table = get_table()
    sym = ticker.upper()
    now_iso = datetime.now(timezone.utc).isoformat()
    today = eastern_today()  # US market calendar date (not UTC)

    # Read the existing TRACKING item to recover the mark snapshot.
    existing = table.get_item(
        Key={"PK": f"STOCK#{sym}", "SK": "TRACKING"}
    ).get("Item", {})

    mark_price = existing.get("mark_price")
    mark_date = existing.get("mark_date") or existing.get("first_tracked")
    unmark_price = _get_current_price(sym)

    change_pct = None
    if mark_price is not None and unmark_price is not None:
        mp = float(mark_price)
        if mp > 0:
            change_pct = round((unmark_price - mp) / mp * 100, 2)

    # Persist the closed tracking stint (only if it was actually marked).
    if existing:
        hist = {
            "PK": f"STOCK#{sym}",
            "SK": f"TRACK_HIST#{now_iso}",
            "record_type": "TRACK_HIST",
            "symbol": sym,
            "mark_date": mark_date,
            "unmark_date": today,
            "last_updated": now_iso,
        }
        if mark_price is not None:
            hist["mark_price"] = Decimal(str(mark_price))
        if unmark_price is not None:
            hist["unmark_price"] = Decimal(str(unmark_price))
        if change_pct is not None:
            hist["change_pct"] = Decimal(str(change_pct))
        table.put_item(Item=hist)

    table.delete_item(
        Key={"PK": f"STOCK#{sym}", "SK": "TRACKING"}
    )
    removed = _remove_if_not_active(table, sym)
    return response(200, {
        "message": f"{sym} removed from tracking" + (" and from the dashboard" if removed else ""),
        "removed_from_dashboard": removed,
        "mark_price": float(mark_price) if mark_price is not None else None,
        "mark_date": mark_date,
        "unmark_price": unmark_price,
        "unmark_date": today,
        "change_pct": change_pct,
    })


def _remove_if_not_active(table, sym: str) -> bool:
    """
    After an unmark: a stock that is not ACTIVE (it no longer passes the screen) and is not held in the
    portfolio is removed with all its data except the closed-stint records (TRACK_HIST#). Otherwise its
    LATEST row kept it on the dashboard, and the next run, which refreshes every GRACE stock, wrote a new
    TRACKING row (RAMP, 2026-12-02). Same removal as the GRACE expiry, plus its score history, so a stock
    that passes again later starts as NEW. Returns True when the stock was removed.
    """
    from boto3.dynamodb.conditions import Key
    latest = table.get_item(Key={"PK": f"STOCK#{sym}", "SK": "LATEST"},
                            ProjectionExpression="tracking_status").get("Item") or {}
    if latest.get("tracking_status") == "ACTIVE":
        return False
    if table.get_item(Key={"PK": f"PORTFOLIO#{sym}", "SK": "SUMMARY"}).get("Item"):
        return False
    keys, kwargs = [], {"KeyConditionExpression": Key("PK").eq(f"STOCK#{sym}"), "ProjectionExpression": "PK, SK"}
    while True:
        page = table.query(**kwargs)
        keys += [(i["PK"], i["SK"]) for i in page.get("Items", []) if not i["SK"].startswith("TRACK_HIST#")]
        if "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    keys.append((f"PRICE_HISTORY#{sym}", "DAILY"))
    with table.batch_writer() as batch:
        for pk, sk in keys:
            batch.delete_item(Key={"PK": pk, "SK": sk})
    return True


def _get_current_price(symbol: str):
    """
    Return the latest closing price for a symbol.

    Prefers the most recent price-history bar (the authoritative latest close,
    same series the "Daily" column uses). Falls back to LATEST.price only if no
    bars exist. This matters for marking at night: LATEST.price can lag a day
    behind the real latest close, which would set a stale mark baseline.
    """
    table = get_table()
    sym = symbol.upper()

    # 1) Latest price-history bar close (date-ascending, so last = newest).
    ph = table.get_item(
        Key={"PK": f"PRICE_HISTORY#{sym}", "SK": "DAILY"},
        ProjectionExpression="bars",
    ).get("Item")
    bars = (ph or {}).get("bars") or []
    if bars:
        try:
            c = bars[-1].get("c")
            if c is not None:
                return float(c)
        except (TypeError, ValueError, AttributeError):
            pass

    # 2) Fallback: LATEST.price.
    item = table.get_item(
        Key={"PK": f"STOCK#{sym}", "SK": "LATEST"},
        ProjectionExpression="price",
    ).get("Item")
    if item and item.get("price") is not None:
        try:
            return float(item["price"])
        except (TypeError, ValueError):
            return None
    return None


def get_track_history():
    """
    GET /track-history — All closed manual-tracking stints.

    Scans for TRACK_HIST# records (persisted when a stock is untracked) and
    returns them sorted newest-first. Each record captures the mark/unmark
    price + date and the % change over the tracked period.
    """
    table = get_table()
    records = []

    resp = table.scan(
        FilterExpression=Attr("record_type").eq("TRACK_HIST"),
    )
    records.extend(resp.get("Items", []))
    while resp.get("LastEvaluatedKey"):
        resp = table.scan(
            FilterExpression=Attr("record_type").eq("TRACK_HIST"),
            ExclusiveStartKey=resp["LastEvaluatedKey"],
        )
        records.extend(resp.get("Items", []))

    records = [decimal_to_float(r) for r in records]
    records.sort(key=lambda r: r.get("unmark_date", ""), reverse=True)

    return response(200, {"history": records, "count": len(records)})


def compute_cumulative_tracking(open_marks, closed_stints):
    """
    Cumulative gain/loss across ALL tracked ideas, EQUAL-WEIGHTED:

        cumulative % = average( (end_price − mark_price) / mark_price × 100 )

    Every idea weighs the same regardless of share price (equal-dollar basis),
    so a $500 stock and a $10 stock count equally. end_price is the current
    price (still marked) or unmark_price (closed). Open and closed stints both
    contribute; a re-marked ticker contributes once per stint.

    open_marks:    list of {mark_price, current_price}
    closed_stints: list of {mark_price, unmark_price}
    Returns {cumulative_pct, open_count, closed_count}.
    Pure function — no AWS, unit-testable.
    """
    pcts = []
    open_count = closed_count = 0

    for m in open_marks:
        mp, cur = m.get("mark_price"), m.get("current_price")
        if mp is not None and mp > 0 and cur is not None:
            pcts.append((cur - mp) / mp * 100)
            open_count += 1
    for s in closed_stints:
        mp, up = s.get("mark_price"), s.get("unmark_price")
        if mp is not None and mp > 0 and up is not None:
            pcts.append((up - mp) / mp * 100)
            closed_count += 1

    cumulative_pct = round(sum(pcts) / len(pcts), 2) if pcts else None
    return {
        "cumulative_pct": cumulative_pct,
        "open_count": open_count,
        "closed_count": closed_count,
    }


def get_track_summary():
    """
    GET /track-summary — Cumulative gain/loss across all tracked ideas.

    Combines currently-marked stocks (mark_price -> current price) with closed
    stints from TRACK_HIST (mark_price -> unmark_price). Share-dollar weighted.
    """
    table = get_table()

    # Open marks: TRACKING items with a mark_price, paired with current price.
    open_marks = []
    resp = table.scan(FilterExpression=Attr("SK").eq("TRACKING") & Attr("mark_price").exists())
    items = resp.get("Items", [])
    while resp.get("LastEvaluatedKey"):
        resp = table.scan(FilterExpression=Attr("SK").eq("TRACKING") & Attr("mark_price").exists(),
                          ExclusiveStartKey=resp["LastEvaluatedKey"])
        items.extend(resp.get("Items", []))
    for it in items:
        sym = it.get("symbol", "")
        mp = decimal_to_float(it.get("mark_price"))
        cur = _get_current_price(sym)
        open_marks.append({"symbol": sym, "mark_price": mp, "current_price": cur})

    # Closed stints: TRACK_HIST records.
    closed = []
    resp = table.scan(FilterExpression=Attr("record_type").eq("TRACK_HIST"))
    recs = resp.get("Items", [])
    while resp.get("LastEvaluatedKey"):
        resp = table.scan(FilterExpression=Attr("record_type").eq("TRACK_HIST"),
                          ExclusiveStartKey=resp["LastEvaluatedKey"])
        recs.extend(resp.get("Items", []))
    for r in recs:
        closed.append({
            "mark_price": decimal_to_float(r.get("mark_price")),
            "unmark_price": decimal_to_float(r.get("unmark_price")),
        })

    summary = compute_cumulative_tracking(open_marks, closed)
    return response(200, summary)


def get_pipeline_status():
    """
    GET /pipeline/status — Latest pipeline run information.

    Returns a summary: how many stocks tracked, when last updated.
    """
    table = get_table()

    by_status = {"ACTIVE": [], "GRACE": [], "MANUAL": []}

    for status, target_list in by_status.items():
        seen = set()
        kwargs = {
            "IndexName": "tracking-status-index",
            "KeyConditionExpression": Key("tracking_status").eq(status),
        }
        while True:
            result = table.query(**kwargs)
            for item in result.get("Items", []):
                symbol = item.get("symbol", "")
                if symbol and symbol not in seen and item.get("SK") == "LATEST":
                    seen.add(symbol)
                    target_list.append(symbol)
            if "LastEvaluatedKey" not in result:
                break
            kwargs["ExclusiveStartKey"] = result["LastEvaluatedKey"]

    active_stocks = by_status["ACTIVE"]
    grace_stocks = by_status["GRACE"]
    manual_stocks = by_status["MANUAL"]

    return response(200, {
        "active_count": len(active_stocks),
        "grace_count": len(grace_stocks),
        "manual_count": len(manual_stocks),
        "total_tracked": len(active_stocks) + len(grace_stocks) + len(manual_stocks),
        "active_stocks": active_stocks,
        "grace_stocks": grace_stocks,
        "manual_stocks": manual_stocks,
    })


# ==========================================
# PORTFOLIO ENDPOINTS
# ==========================================

def buy_stock(ticker: str, body: dict):
    """
    POST /portfolio/{ticker}/buy — Record a stock purchase.

    Body: { "price": 45.50, "shares": 100, "date": "2026-08-01" }
    Creates a new lot item in DynamoDB and updates the summary.
    """
    table = get_table()
    now = datetime.now(timezone.utc)

    price = body.get("price")
    shares = body.get("shares")
    purchase_date = body.get("date", now.strftime("%Y-%m-%d"))

    if not price or not shares:
        return response(400, {"error": "price and shares are required"})

    symbol = ticker.upper()
    lot_id = now.isoformat()  # Unique per lot

    # Write the lot
    from decimal import Decimal
    lot_item = {
        "PK": f"PORTFOLIO#{symbol}",
        "SK": f"LOT#{lot_id}",
        "symbol": symbol,
        "purchase_price": Decimal(str(price)),
        "purchase_date": purchase_date,
        "shares": Decimal(str(shares)),
        "status": "OPEN",
        "created_at": lot_id,
    }
    table.put_item(Item=lot_item)

    # Update summary (recalculate from all open lots)
    _update_portfolio_summary(table, symbol)

    return response(200, {
        "message": f"Recorded purchase: {shares} shares of {symbol} at ${price}",
        "lot_id": lot_id,
    })


def get_portfolio():
    """
    GET /portfolio — All open positions with current P&L and signals.
    """
    table = get_table()

    # Scan for all PORTFOLIO# SUMMARY items
    result = table.scan(
        FilterExpression=Attr("PK").begins_with("PORTFOLIO#") & Attr("SK").eq("SUMMARY"),
    )

    positions = []
    for item in result.get("Items", []):
        symbol = item.get("symbol", "")
        # Get current price from LATEST
        latest = table.get_item(Key={"PK": f"STOCK#{symbol}", "SK": "LATEST"}).get("Item", {})
        current_price = float(latest.get("price", 0)) if latest.get("price") else None

        position = decimal_to_float(item)
        position["current_price"] = current_price
        if current_price and item.get("avg_cost_basis"):
            cost = float(item["avg_cost_basis"])
            position["unrealized_pnl_pct"] = round((current_price - cost) / cost * 100, 2)
            position["unrealized_pnl"] = round((current_price - cost) * float(item.get("total_shares", 0)), 2)
        positions.append(position)

    positions.sort(key=lambda p: p.get("unrealized_pnl_pct", 0), reverse=True)

    return response(200, {
        "positions": positions,
        "count": len(positions),
    })


def get_portfolio_detail(ticker: str):
    """
    GET /portfolio/{ticker} — Lot history and details for a single position.
    """
    table = get_table()
    symbol = ticker.upper()

    # Get all lots
    result = table.query(
        KeyConditionExpression=Key("PK").eq(f"PORTFOLIO#{symbol}") & Key("SK").begins_with("LOT#"),
        ScanIndexForward=True,
    )
    lots = [decimal_to_float(item) for item in result.get("Items", [])]

    # Get summary
    summary = table.get_item(Key={"PK": f"PORTFOLIO#{symbol}", "SK": "SUMMARY"}).get("Item", {})

    # Get current price
    latest = table.get_item(Key={"PK": f"STOCK#{symbol}", "SK": "LATEST"}).get("Item", {})
    current_price = float(latest.get("price", 0)) if latest.get("price") else None

    return response(200, {
        "ticker": symbol,
        "summary": decimal_to_float(summary),
        "lots": lots,
        "current_price": current_price,
    })


def sell_stock(ticker: str, body: dict):
    """
    POST /portfolio/{ticker}/sell — Close a position (all lots or specific lot).

    Body: { "lot_id": "2026-08-01T..." } (optional — if omitted, closes all open lots)
          { "price": 55.00 } (required — the sell price)
    """
    table = get_table()
    symbol = ticker.upper()
    sell_price = body.get("price")
    lot_id = body.get("lot_id")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    if not sell_price:
        return response(400, {"error": "price is required"})

    from decimal import Decimal

    if lot_id:
        # Close specific lot
        table.update_item(
            Key={"PK": f"PORTFOLIO#{symbol}", "SK": f"LOT#{lot_id}"},
            UpdateExpression="SET #s = :s, closed_price = :p, closed_date = :d",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":s": "CLOSED",
                ":p": Decimal(str(sell_price)),
                ":d": today,
            },
        )
    else:
        # Close all open lots
        result = table.query(
            KeyConditionExpression=Key("PK").eq(f"PORTFOLIO#{symbol}") & Key("SK").begins_with("LOT#"),
        )
        for item in result.get("Items", []):
            if item.get("status") == "OPEN":
                table.update_item(
                    Key={"PK": item["PK"], "SK": item["SK"]},
                    UpdateExpression="SET #s = :s, closed_price = :p, closed_date = :d",
                    ExpressionAttributeNames={"#s": "status"},
                    ExpressionAttributeValues={
                        ":s": "CLOSED",
                        ":p": Decimal(str(sell_price)),
                        ":d": today,
                    },
                )

    _update_portfolio_summary(table, symbol)

    return response(200, {"message": f"Sold {symbol} at ${sell_price}"})


def _update_portfolio_summary(table, symbol: str):
    """Recalculate portfolio summary from all open lots."""
    from decimal import Decimal

    result = table.query(
        KeyConditionExpression=Key("PK").eq(f"PORTFOLIO#{symbol}") & Key("SK").begins_with("LOT#"),
    )

    total_shares = Decimal("0")
    total_cost = Decimal("0")

    for item in result.get("Items", []):
        if item.get("status") == "OPEN":
            shares = item.get("shares", Decimal("0"))
            price = item.get("purchase_price", Decimal("0"))
            total_shares += shares
            total_cost += shares * price

    if total_shares > 0:
        avg_cost = total_cost / total_shares
        table.put_item(Item={
            "PK": f"PORTFOLIO#{symbol}",
            "SK": "SUMMARY",
            "symbol": symbol,
            "total_shares": total_shares,
            "avg_cost_basis": avg_cost.quantize(Decimal("0.01")),
            "total_invested": total_cost.quantize(Decimal("0.01")),
            "last_updated": datetime.now(timezone.utc).isoformat(),
        })
    else:
        # No open lots — delete summary
        table.delete_item(Key={"PK": f"PORTFOLIO#{symbol}", "SK": "SUMMARY"})


def get_price_history(ticker: str):
    """
    GET /stocks/{ticker}/prices — 30-day daily price history.

    Returns OHLCV bars for the stock, used for trend detection and mini charts.
    Data comes from Polygon via the score calculator's daily backfill.
    """
    table = get_table()

    result = table.get_item(
        Key={"PK": f"PRICE_HISTORY#{ticker.upper()}", "SK": "DAILY"}
    )

    item = result.get("Item")
    if not item:
        return response(200, {"ticker": ticker.upper(), "bars": [], "bar_count": 0})

    return response(200, decimal_to_float({
        "ticker": ticker.upper(),
        "bars": item.get("bars", []),
        "bar_count": item.get("bar_count", 0),
        "from_date": item.get("from_date", ""),
        "to_date": item.get("to_date", ""),
    }))


def get_industry_averages():
    """
    GET /industries — Industry median benchmarks.

    Returns median values for key metrics computed from the full 5,097-stock universe,
    grouped by SEC SIC industry classification.

    These are recalculated on every pipeline run from real market data.
    The frontend uses them to compare individual stocks against their industry peers.
    """
    table = get_table()

    # Scan for all INDUSTRY_AVG# items (paginate — >1MB of items would otherwise
    # be silently truncated).
    items = []
    result = table.scan(FilterExpression=Attr("PK").begins_with("INDUSTRY_AVG#"))
    items.extend(result.get("Items", []))
    while result.get("LastEvaluatedKey"):
        result = table.scan(
            FilterExpression=Attr("PK").begins_with("INDUSTRY_AVG#"),
            ExclusiveStartKey=result["LastEvaluatedKey"],
        )
        items.extend(result.get("Items", []))

    industries = {}
    for item in items:
        # Prefer the stored industry name; fall back to deriving it from the PK
        # (INDUSTRY_AVG#<name>) for items that only ever got a P/E fallback write
        # and never a base record with the `industry` field.
        industry_name = item.get("industry") or item.get("PK", "").replace("INDUSTRY_AVG#", "")
        if not industry_name:
            continue
        industries[industry_name] = decimal_to_float(item)
        attach_industry_staleness(industries[industry_name], eastern_today())

    return response(200, {
        "industries": industries,
        "count": len(industries),
    })


# ==========================================
# ROUTER
# ==========================================

def handler(event, context):
    """
    API Gateway Lambda entry point.

    API Gateway passes the HTTP request as an event with:
    - httpMethod: GET, POST, DELETE, OPTIONS
    - path: /stocks, /stocks/AAPL, /stocks/AAPL/history, etc.
    - pathParameters: extracted path variables (e.g., {ticker} = "AAPL")
    - body: request body for POST requests (JSON string)

    We route based on method + path to the appropriate handler.
    """
    method = event.get("httpMethod", "GET")
    path = event.get("path", "")
    path_params = event.get("pathParameters") or {}

    print(f"API request: {method} {path}")

    # Handle CORS preflight
    if method == "OPTIONS":
        return response(200, {})

    try:
        # Route: GET /stocks
        if path == "/stocks" and method == "GET":
            return get_stocks()

        # Route: GET /pipeline/status
        elif path == "/pipeline/status" and method == "GET":
            return get_pipeline_status()

        # Route: GET /industries
        elif path == "/industries" and method == "GET":
            return get_industry_averages()

        # Route: GET /track-history
        elif path == "/track-history" and method == "GET":
            return get_track_history()

        # Route: GET /track-summary
        elif path == "/track-summary" and method == "GET":
            return get_track_summary()

        # Route: GET /portfolio
        elif path == "/portfolio" and method == "GET":
            return get_portfolio()

        # Route: GET /portfolio/{ticker}
        elif path.startswith("/portfolio/") and "/buy" not in path and "/sell" not in path and method == "GET":
            ticker = path.split("/")[2]
            return get_portfolio_detail(ticker)

        # Route: POST /portfolio/{ticker}/buy
        elif "/portfolio/" in path and "/buy" in path and method == "POST":
            ticker = path.split("/")[2]
            body = json.loads(event.get("body", "{}") or "{}")
            return buy_stock(ticker, body)

        # Route: POST /portfolio/{ticker}/sell
        elif "/portfolio/" in path and "/sell" in path and method == "POST":
            ticker = path.split("/")[2]
            body = json.loads(event.get("body", "{}") or "{}")
            return sell_stock(ticker, body)

        # Route: GET /stocks/{ticker}/history
        elif "/history" in path and method == "GET":
            ticker = path_params.get("ticker") or path.split("/")[2]
            return get_stock_history(ticker)

        # Route: GET /stocks/{ticker}/prices
        elif "/prices" in path and method == "GET":
            ticker = path_params.get("ticker") or path.split("/")[2]
            return get_price_history(ticker)

        # Route: GET /stocks/{ticker}/news
        elif "/news" in path and method == "GET":
            ticker = path_params.get("ticker") or path.split("/")[2]
            return get_stock_news(ticker)

        # Route: POST /stocks/{ticker}/track
        elif "/track" in path and method == "POST":
            ticker = path_params.get("ticker") or path.split("/")[2]
            return track_stock(ticker)

        # Route: DELETE /stocks/{ticker}/track
        elif "/track" in path and method == "DELETE":
            ticker = path_params.get("ticker") or path.split("/")[2]
            return untrack_stock(ticker)

        # Route: GET /stocks/{ticker}
        elif path.startswith("/stocks/") and method == "GET":
            ticker = path_params.get("ticker") or path.split("/")[2]
            return get_stock_detail(ticker)

        else:
            return response(404, {"error": f"Route not found: {method} {path}"})

    except Exception as e:
        print(f"ERROR: {e}")
        return response(500, {"error": str(e)})
