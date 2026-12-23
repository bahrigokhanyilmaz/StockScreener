"""
Alert Checker Lambda
====================
Step 6 (final) in the pipeline.

Compares today's scored stocks against:
1. User-defined thresholds (sentiment, risk flags)
2. Previous scores from DynamoDB (detects drops, new passers)
3. Tracking status (manages grace period lifecycle)

Alert types:
- sentiment_drop: stock's sentiment fell below threshold
- risk_flag: serious risk flag detected in news
- investability_warning: passes filters but low investability (sentiment dragging)
- new_passing: stock passes the screen for the first time
- dropped_off: stock that was ACTIVE no longer passes
- analyst_downgrade: an analyst downgrade first seen today (high when 2+ downgrades first seen within 7 days)
- target_cut: an analyst price-target cut of 10% or more first seen today
- eps_revision_cut: FY1 EPS consensus cut 5% or more over 7 days, newly crossed today

Also manages tracking lifecycle:
- New passing stocks → status = ACTIVE
- Previously passing stocks that now fail → status = GRACE, start grace timer
- Stocks in GRACE for 90+ days → removed from tracking

Environment Variables:
    ALERT_SNS_TOPIC_ARN      - SNS topic for notifications
    SENTIMENT_DROP_THRESHOLD  - Alert below this (default: -0.3)
    DATA_TABLE_NAME           - DynamoDB table
    GRACE_PERIOD_DAYS         - Days before removing from tracking (default: 90)
"""

import json
import os
from datetime import datetime, timezone, timedelta
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key

# US-Eastern business-date helper (dependency-free). Tracking lifecycle dates
# are keyed on the US market day, consistent with score-calculator.
from et_date import eastern_today

# AWS clients
sns_client = boto3.client("sns")
dynamodb = boto3.resource("dynamodb")

DEFAULT_SENTIMENT_THRESHOLD = -0.3
DEFAULT_GRACE_PERIOD_DAYS = 30


def get_previous_tracking_status(table, symbols: list[str]) -> dict[str, dict]:
    """
    Read previous tracking status for stocks from DynamoDB.

    Returns dict: symbol → {tracking_status, last_passed, ...}
    This lets us detect:
    - New stocks (no previous TRACKING item)
    - Stocks that dropped off (were ACTIVE, now fail)
    - Grace period expiration
    """
    previous = {}
    for symbol in symbols:
        try:
            response = table.get_item(
                Key={"PK": f"STOCK#{symbol}", "SK": "TRACKING"}
            )
            item = response.get("Item")
            if item:
                previous[symbol] = {
                    "tracking_status": item.get("tracking_status", ""),
                    "last_passed": item.get("last_passed", ""),
                    "first_tracked": item.get("first_tracked", ""),
                    "grace_start": item.get("grace_start", ""),
                    "mark_price": item.get("mark_price"),
                }
        except Exception:
            continue
    return previous


def is_marked(record) -> bool:
    """True when the user has marked (starred) the stock: its TRACKING row carries a mark_price."""
    return isinstance(record, dict) and record.get("mark_price") is not None
def check_tracking_changes(scored_stocks: list, previous_status: dict, today: str) -> tuple[list, list]:
    """
    Detect stocks that are newly passing or have dropped off the screen.

    Returns:
        (alerts, tracking_updates) — alerts to send + DynamoDB updates to make
    """
    alerts = []
    tracking_updates = []
    grace_days = int(os.environ.get("GRACE_PERIOD_DAYS", str(DEFAULT_GRACE_PERIOD_DAYS)))

    for stock in scored_stocks:
        symbol = stock.get("symbol", "")
        passes = stock.get("passes_screen", False)
        prev = previous_status.get(symbol)

        if passes and (not prev or prev["tracking_status"] != "ACTIVE"):
            # New passer (either brand new or was in GRACE)
            alerts.append({
                "type": "new_passing",
                "severity": "low",
                "symbol": symbol,
                "company_name": stock.get("company_name", ""),
                "message": (
                    f"NEW: {symbol} ({stock.get('company_name', '')}) now passes your value screen. "
                    f"Score: {_score_text(stock.get('investability_score'))}"
                ),
                "data": {
                    "investability_score": stock.get("investability_score"),
                    "fundamental_score": stock.get("fundamental_score"),
                },
            })
            tracking_updates.append({
                "symbol": symbol,
                "status": "ACTIVE",
                "last_passed": today,
                "first_tracked": prev.get("first_tracked", today) if prev else today,
            })

        elif passes and prev and prev["tracking_status"] == "ACTIVE":
            # Still passing — just update last_passed
            tracking_updates.append({
                "symbol": symbol,
                "status": "ACTIVE",
                "last_passed": today,
                "first_tracked": prev.get("first_tracked", today),
            })

        elif not passes and prev and prev["tracking_status"] == "ACTIVE":
            # Dropped off — move to GRACE
            stale_failed = list(stock.get("stale_failed") or [])
            reason = (f"its {', '.join(stale_failed)} data is stale (older than the maximum age), "
                      "so the screen cannot be evaluated" if stale_failed else "it no longer passes your value screen")
            alerts.append({
                "type": "dropped_off",
                "severity": "medium",
                "symbol": symbol,
                "company_name": stock.get("company_name", ""),
                "message": (
                    f"DROPPED: {symbol}: {reason}. "
                    f"Moving to {grace_days}-day grace period."
                ),
                "data": {
                    "investability_score": stock.get("investability_score"),
                    "previous_status": "ACTIVE",
                    "stale_failed": stale_failed,
                },
            })
            if is_marked(prev):
                # A marked stock stays tracked until the user unmarks it: no grace period, no removal clock.
                alerts[-1]["message"] = (f"DROPPED: {symbol}: {reason}. It is marked, so it stays tracked "
                                         "until you unmark it.")
                tracking_updates.append({"symbol": symbol, "status": "MANUAL",
                                         "last_passed": prev.get("last_passed", ""),
                                         "first_tracked": prev.get("first_tracked", today)})
                continue
            tracking_updates.append({
                "symbol": symbol,
                "status": "GRACE",
                "last_passed": prev.get("last_passed", ""),
                "first_tracked": prev.get("first_tracked", today),
                "grace_start": today,
            })

        elif not passes and prev and prev["tracking_status"] == "GRACE":
            if is_marked(prev):
                # Marked while in GRACE: the clock stops, the stock stays.
                tracking_updates.append({"symbol": symbol, "status": "MANUAL",
                                         "last_passed": prev.get("last_passed", ""),
                                         "first_tracked": prev.get("first_tracked", "")})
                continue
            # Already in grace — check if expired. Anchor on grace_start (the day
            # it entered GRACE); fall back to last_passed, then today.
            grace_start = prev.get("grace_start") or prev.get("last_passed") or today
            try:
                grace_start_date = datetime.strptime(grace_start, "%Y-%m-%d")
                today_date = datetime.strptime(today, "%Y-%m-%d")
                days_in_grace = (today_date - grace_start_date).days
                if days_in_grace >= grace_days:
                    tracking_updates.append({
                        "symbol": symbol,
                        "status": "EXPIRED",
                    })
                else:
                    # Still in grace, keep tracking
                    tracking_updates.append({
                        "symbol": symbol,
                        "status": "GRACE",
                        "last_passed": prev.get("last_passed", ""),
                        "first_tracked": prev.get("first_tracked", ""),
                    })
            except (ValueError, TypeError):
                pass

    return alerts, tracking_updates


def grace_days_cfg() -> int:
    return int(os.environ.get("GRACE_PERIOD_DAYS", str(DEFAULT_GRACE_PERIOD_DAYS)))
def check_absent_from_pipeline(table, pipeline_symbols: set, today: str, grace_days: int) -> tuple[list, list]:
    """
    ACTIVE stocks that did not reach Step 8 today (failed at Step 3 or earlier) go to GRACE; GRACE stocks
    that did not reach it are checked for expiry. A marked stock is never put on the removal clock: it
    becomes (or stays) MANUAL and raises no removal alert.
    Returns (tracking_updates, alerts).
    """
    from boto3.dynamodb.conditions import Key as _Key
    updates, alerts = [], []
    resp = table.query(IndexName="tracking-status-index", KeyConditionExpression=_Key("tracking_status").eq("ACTIVE"))
    missing_count = 0
    for item in resp.get("Items", []):
        if item.get("SK") != "TRACKING":
            continue
        sym = item.get("symbol", "")
        if sym and sym not in pipeline_symbols:
            missing_count += 1
            if is_marked(item):
                updates.append({"symbol": sym, "status": "MANUAL", "last_passed": item.get("last_passed", ""),
                                "first_tracked": item.get("first_tracked", "")})
                continue
            updates.append({"symbol": sym, "status": "GRACE", "last_passed": item.get("last_passed", ""),
                            "first_tracked": item.get("first_tracked", ""), "grace_start": today})
            alerts.append({
                "type": "dropped_off", "severity": "medium", "symbol": sym, "company_name": "",
                "message": f"DROPPED: {sym} no longer passes filters. Moving to {grace_days}-day grace period.",
                "data": {"previous_status": "ACTIVE", "reason": "absent_from_pipeline"},
            })
    if missing_count:
        print(f"  {missing_count} ACTIVE stocks absent from pipeline")
    resp_grace = table.query(IndexName="tracking-status-index", KeyConditionExpression=_Key("tracking_status").eq("GRACE"))
    expired_count = 0
    for item in resp_grace.get("Items", []):
        if item.get("SK") != "TRACKING":
            continue
        sym = item.get("symbol", "")
        if not sym or sym in pipeline_symbols:
            continue
        if is_marked(item):
            updates.append({"symbol": sym, "status": "MANUAL", "last_passed": item.get("last_passed", ""),
                            "first_tracked": item.get("first_tracked", "")})
            continue
        anchor = item.get("grace_start") or item.get("last_passed") or today   # grace_start, then last_passed, then today
        try:
            days_in_grace = (datetime.strptime(today, "%Y-%m-%d") - datetime.strptime(str(anchor), "%Y-%m-%d")).days
        except (ValueError, TypeError):
            continue
        if days_in_grace >= grace_days:
            expired_count += 1
            updates.append({"symbol": sym, "status": "EXPIRED"})
            alerts.append({
                "type": "grace_expired", "severity": "low", "symbol": sym,
                "message": f"EXPIRED: {sym} grace period ended ({days_in_grace} days). Removed from tracking.",
                "data": {"days_in_grace": days_in_grace},
            })
    if expired_count:
        print(f"  {expired_count} GRACE stocks expired -> removed")
    return updates, alerts
def _read_preserved_tracking_fields(table, symbol: str) -> dict:
    """
    Read persistent fields off the existing TRACKING item so they survive this
    rewrite. The alert-checker rebuilds the TRACKING item every run (after the
    score-calculator), so any field it doesn't explicitly carry forward gets
    wiped. Two fields must persist for the lifetime of the tracked stock:

      - mark_price / mark_date : the user's manual "mark to track" snapshot
        (wiping it resets the "Since Mark" %change)
      - first_tracked          : the original date the stock entered tracking
        (wiping it resets the "Days" column to 1)

    Reads the durable stored value directly rather than trusting the in-memory
    `prev` snapshot, which has occasionally been partial and caused resets.
    """
    try:
        existing = table.get_item(
            Key={"PK": f"STOCK#{symbol}", "SK": "TRACKING"},
            ProjectionExpression="mark_price, mark_date, first_tracked, grace_start, last_passed",
        ).get("Item", {})
    except Exception:
        return {}
    preserved = {}
    if existing.get("mark_price") is not None:
        preserved["mark_price"] = existing["mark_price"]
    if existing.get("mark_date"):
        preserved["mark_date"] = existing["mark_date"]
    if existing.get("first_tracked"):
        preserved["first_tracked"] = existing["first_tracked"]
    # grace_start is the 30-day removal anchor — must survive the rewrite, or
    # GRACE stocks become immortal. last_passed preserved for the same reason.
    if existing.get("grace_start"):
        preserved["grace_start"] = existing["grace_start"]
    if existing.get("last_passed"):
        preserved["last_passed"] = existing["last_passed"]
    return preserved


def update_tracking_in_dynamodb(table, tracking_updates: list, today: str):
    """Write tracking status updates to DynamoDB."""
    now_iso = datetime.now(timezone.utc).isoformat()

    with table.batch_writer() as batch:
        for update in tracking_updates:
            symbol = update["symbol"]
            status = update["status"]

            if status == "EXPIRED" and _read_preserved_tracking_fields(table, symbol).get("mark_price") is not None:
                # A marked stock is protected until the user unmarks it (unmark archives it).
                status = "MANUAL"
                update = {**update, "status": "MANUAL"}
                print(f"    PROTECTED: {symbol} is marked: kept as MANUAL, not removed")
            if status == "EXPIRED":
                # Check if user owns this stock — never expire portfolio positions
                try:
                    portfolio_check = table.get_item(
                        Key={"PK": f"PORTFOLIO#{symbol}", "SK": "SUMMARY"},
                        ProjectionExpression="symbol",
                    )
                    if portfolio_check.get("Item"):
                        # User owns this stock — keep it tracked as GRACE (don't delete)
                        print(f"    PROTECTED: {symbol} is in portfolio — keeping in GRACE despite expiry")
                        item = {
                            "PK": f"STOCK#{symbol}",
                            "SK": "TRACKING",
                            "symbol": symbol,
                            "tracking_status": "GRACE",
                            "last_updated": now_iso,
                        }
                        # Preserve mark snapshot + first_tracked across this rewrite.
                        item.update(_read_preserved_tracking_fields(table, symbol))
                        batch.put_item(Item=item)
                        continue
                except Exception:
                    pass

                # Remove ALL items for this stock (it's no longer tracked)
                for sk in ["TRACKING", "LATEST", "ARTICLES"]:
                    table.delete_item(Key={"PK": f"STOCK#{symbol}", "SK": sk})
                table.delete_item(Key={"PK": f"PRICE_HISTORY#{symbol}", "SK": "DAILY"})
                print(f"    EXPIRED: {symbol} removed from tracking (grace period exceeded)")
                continue

            item = {
                "PK": f"STOCK#{symbol}",
                "SK": "TRACKING",
                "symbol": symbol,
                "tracking_status": status,
                "last_passed": update.get("last_passed", ""),
                "first_tracked": update.get("first_tracked", today),
                "last_updated": now_iso,
            }
            if "grace_start" in update:
                item["grace_start"] = update["grace_start"]
            # Preserve mark snapshot + the original first_tracked across this rewrite.
            # The durable stored value wins over update.get(..., today) so a partial
            # `prev` can never regress the tracking-start date to today.
            item.update(_read_preserved_tracking_fields(table, symbol))
            if status == "MANUAL":
                item.pop("grace_start", None)   # no removal clock for a marked stock

            batch.put_item(Item=item)


def check_sentiment_alerts(stocks: list, threshold: float) -> list:
    """Check for stocks with dangerously negative sentiment."""
    alerts = []
    for stock in stocks:
        sentiment = stock.get("sentiment", {})
        score = sentiment.get("sentiment_score", 0.0)
        if score < threshold:
            alerts.append({
                "type": "sentiment_drop",
                "severity": "high" if score < -0.5 else "medium",
                "symbol": stock.get("symbol"),
                "company_name": stock.get("company_name", ""),
                "message": (
                    f"{stock.get('symbol')} sentiment is {score:.2f} "
                    f"(threshold: {threshold}). "
                    f"Risk flags: {sentiment.get('risk_flags', [])}"
                ),
                "data": {
                    "sentiment_score": score,
                    "risk_flags": sentiment.get("risk_flags", []),
                },
            })
    return alerts


def check_risk_flag_alerts(stocks: list) -> list:
    """Check for stocks with serious risk flags."""
    serious_flags = {
        "SEC_investigation", "fraud_allegation",
        "accounting_irregularity", "regulatory_risk",
    }
    alerts = []
    for stock in stocks:
        sentiment = stock.get("sentiment", {})
        flags = set(sentiment.get("risk_flags", []))
        serious_found = flags.intersection(serious_flags)
        if serious_found:
            alerts.append({
                "type": "risk_flag",
                "severity": "critical",
                "symbol": stock.get("symbol"),
                "company_name": stock.get("company_name", ""),
                "message": (
                    f"RISK: {stock.get('symbol')} — {list(serious_found)}"
                ),
                "data": {"flags": list(serious_found)},
            })
    return alerts


TARGET_CUT_PCT = -10.0
DOWNGRADE_HIGH_WINDOW_DAYS = 7


def check_analyst_alerts(stocks: list, today: str) -> list:
    """
    Analyst downgrades, price-target cuts and EPS-consensus cuts.
    Score-calculator stamps `first_seen` on each event the first run it appears, so an
    event alerts once (the run where first_seen == today) and never repeats. Events
    without a first_seen are ignored.
    """
    alerts = []
    cutoff = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=DOWNGRADE_HIGH_WINDOW_DAYS)).strftime("%Y-%m-%d")
    for stock in stocks:
        symbol = stock.get("symbol")
        name = stock.get("company_name", "")
        downgrades = [a for a in stock.get("analyst_actions") or []
                      if isinstance(a, dict) and str(a.get("action", "")).lower() == "downgrade"]
        recent = [a for a in downgrades if (a.get("first_seen") or "") >= cutoff]
        severity = "high" if len(recent) >= 2 else "medium"
        for a in downgrades:
            if a.get("first_seen") != today:
                continue
            alerts.append({
                "type": "analyst_downgrade", "severity": severity, "symbol": symbol, "company_name": name,
                "message": f"ANALYST: {symbol} downgraded by {a.get('firm')} "
                           f"({a.get('from')} -> {a.get('to')}, {a.get('date')})",
                "data": {"firm": a.get("firm"), "from": a.get("from"), "to": a.get("to"),
                         "date": a.get("date"), "downgrades_last_7d": len(recent)},
            })
        for c in stock.get("analyst_target_changes") or []:
            if not isinstance(c, dict) or c.get("first_seen") != today:
                continue
            pct = c.get("pct")
            if not isinstance(pct, (int, float)) or pct > TARGET_CUT_PCT:
                continue
            alerts.append({
                "type": "target_cut", "severity": "medium", "symbol": symbol, "company_name": name,
                "message": f"TARGET CUT: {symbol} {c.get('firm')} {c.get('from_target')} -> "
                           f"{c.get('to_target')} ({pct:+.1f}%, {c.get('date')})",
                "data": {"firm": c.get("firm"), "from_target": c.get("from_target"),
                         "to_target": c.get("to_target"), "pct": pct, "date": c.get("date")},
            })
        rev = stock.get("eps_revision")
        if isinstance(rev, dict) and rev.get("new_cut"):
            fy1 = rev.get("fy1_7d")
            alerts.append({
                "type": "eps_revision_cut", "severity": "medium", "symbol": symbol, "company_name": name,
                "message": f"EPS REVISION: {symbol} FY1 EPS consensus {fy1:+.1f}% over 7 days "
                           f"(vs {rev.get('base_7d_date')})",
                "data": {"fy1_7d": fy1, "base_7d_date": rev.get("base_7d_date")},
            })
    return alerts


def _score_text(score) -> str:
    """One decimal, or a plain label when the investability is not computable (None)."""
    return "not computable" if score is None else f"{score:.1f}"


def check_low_investability_alerts(stocks: list) -> list:
    """Alert when a passing stock has low investability (sentiment drag)."""
    alerts = []
    for stock in stocks:
        score = stock.get("investability_score")
        if score is None:
            continue   # not computable (fundamental_score missing today): no score, no warning
        if stock.get("passes_screen") and score < 40:
            alerts.append({
                "type": "investability_warning",
                "severity": "medium",
                "symbol": stock.get("symbol"),
                "company_name": stock.get("company_name", ""),
                "message": (
                    f"{stock.get('symbol')} passes filters but investability "
                    f"is low ({score:.1f}). Sentiment may be concerning."
                ),
                "data": {"investability_score": score},
            })
    return alerts


def send_alert_notification(alerts: list, sns_topic_arn: str):
    """Send consolidated alert notification via SNS."""
    if not alerts:
        return

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    subject = f"Stock Screener: {len(alerts)} alert(s) - {now}"

    body_lines = [
        "Stock Screener Alert Report",
        f"Generated: {now}",
        f"Total alerts: {len(alerts)}",
        "",
        "=" * 50,
    ]

    for severity in ["critical", "high", "medium", "low"]:
        group = [a for a in alerts if a["severity"] == severity]
        if group:
            labels = {"critical": "CRITICAL", "high": "HIGH", "medium": "MEDIUM", "low": "INFO"}
            body_lines.append(f"\n[{labels[severity]}]")
            for alert in group:
                body_lines.append(f"  - {alert['message']}")

    body = "\n".join(body_lines)

    try:
        sns_client.publish(
            TopicArn=sns_topic_arn,
            Subject=subject[:100],
            Message=body,
        )
        print(f"  Alert notification sent to SNS")
    except Exception as e:
        print(f"  Warning: Failed to send SNS: {e}")


def handler(event, context):
    """
    Lambda entry point. Final step in the pipeline.

    Checks alerts, manages tracking lifecycle, sends notifications.
    """
    from pipeline_io import read_pipeline_input, write_pipeline_output

    start_time = datetime.now(timezone.utc)
    today = eastern_today()  # US market calendar date (not UTC)
    print(f"Starting alert check at {start_time.isoformat()} (ET date {today})")

    # Read input from S3 if needed (Step Functions payload limit workaround)
    data = read_pipeline_input(event)

    scored_stocks = data.get("scored_stocks", [])
    if not scored_stocks:
        return {"alerts": [], "metadata": {"error": "No scored stocks provided"}}

    # Configuration
    sentiment_threshold = float(
        os.environ.get("SENTIMENT_DROP_THRESHOLD", str(DEFAULT_SENTIMENT_THRESHOLD))
    )
    sns_topic_arn = os.environ.get("ALERT_SNS_TOPIC_ARN", "")
    table_name = os.environ.get("DATA_TABLE_NAME", "")

    print(f"Checking {len(scored_stocks)} stocks...")

    # Read previous tracking status from DynamoDB
    tracking_alerts = []
    if table_name:
        table = dynamodb.Table(table_name)
        symbols = [s.get("symbol") for s in scored_stocks if s.get("symbol")]
        previous_status = get_previous_tracking_status(table, symbols)
        print(f"  Previous tracking data: {len(previous_status)} stocks")

        # Check for tracking changes (new passers, dropped off, grace expiry)
        tracking_alerts, tracking_updates = check_tracking_changes(
            scored_stocks, previous_status, today
        )

        # Also check for ACTIVE stocks that didn't appear in today's pipeline at all
        # (failed at Step 3 or earlier — never reached Step 8)
        pipeline_symbols = set(symbols)
        try:
            absent_updates, absent_alerts = check_absent_from_pipeline(table, pipeline_symbols, today, grace_days_cfg())
            tracking_updates.extend(absent_updates)
            tracking_alerts.extend(absent_alerts)
        except Exception as e:
            print(f"  Warning: Could not check for missing ACTIVE stocks: {e}")
        # Update tracking in DynamoDB
        update_tracking_in_dynamodb(table, tracking_updates, today)
        print(f"  Tracking updates: {len(tracking_updates)}")
    else:
        print("  Warning: DATA_TABLE_NAME not set — skipping tracking logic")

    # Run threshold-based alert checks
    all_alerts = []
    all_alerts.extend(tracking_alerts)
    all_alerts.extend(check_sentiment_alerts(scored_stocks, sentiment_threshold))
    all_alerts.extend(check_risk_flag_alerts(scored_stocks))
    all_alerts.extend(check_analyst_alerts(scored_stocks, today))
    all_alerts.extend(check_low_investability_alerts(scored_stocks))

    print(f"  Total alerts: {len(all_alerts)}")

    # Send notification
    if sns_topic_arn and all_alerts:
        send_alert_notification(all_alerts, sns_topic_arn)
    elif all_alerts:
        for alert in all_alerts:
            print(f"    [{alert['severity']}] {alert['message']}")

    end_time = datetime.now(timezone.utc)

    result = {
        "alerts": all_alerts,
        "metadata": {
            "stocks_checked": len(scored_stocks),
            "alerts_triggered": len(all_alerts),
            "critical_count": sum(1 for a in all_alerts if a["severity"] == "critical"),
            "high_count": sum(1 for a in all_alerts if a["severity"] == "high"),
            "medium_count": sum(1 for a in all_alerts if a["severity"] == "medium"),
            "low_count": sum(1 for a in all_alerts if a["severity"] == "low"),
            "tracking_updates": len(tracking_alerts),
            "sns_configured": bool(sns_topic_arn),
            "notification_sent": bool(sns_topic_arn and all_alerts),
            "duration_seconds": (end_time - start_time).total_seconds(),
            "timestamp": end_time.isoformat(),
        },
    }

    return write_pipeline_output(result, step_name="step8_alerts")
