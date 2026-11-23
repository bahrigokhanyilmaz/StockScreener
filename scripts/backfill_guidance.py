"""
Backfill guidance_signal for tracked stocks that have none.

Background: Step 5 used to look for an earnings event only in the last 7 days, and the
TickerTick cutoff was 14 days, so stocks whose earnings fell 8-30 days ago never got a
guidance extraction although the penalty window is 30 days (HLIO, 2026-11-20). The
pipeline now covers that window; this script fills in the stocks already tracked.

For every ACTIVE/GRACE stock without a guidance_signal it fetches FMP news and TickerTick
(paged), finds an earnings event in the last 30 days, runs the same Bedrock extraction as
Step 6 and, with --apply, writes guidance_signal to LATEST.

Usage:
    .venv/bin/python3 scripts/backfill_guidance.py [--symbols HLIO,INTU] [--max-calls 40]          # dry run
    .venv/bin/python3 scripts/backfill_guidance.py [--symbols HLIO,INTU] [--max-calls 40] --apply  # write

Safety:
  - Dry run reads DynamoDB, FMP and TickerTick and calls Bedrock (to show the verdict), but writes nothing.
  - The write is a conditional update: the item must exist and must still have no guidance_signal,
    so a signal written by the pipeline in the meantime is never overwritten.
  - Bedrock calls are capped (--max-calls, default 40).
  - With --apply, an event dated today is refused before 17:00 ET (the coverage may still be arriving).
  - The FMP API key is read from SSM in-process and never printed.
"""
import argparse
import importlib.util
import json
import os
import re
import sys
from datetime import datetime, timezone
from decimal import Decimal

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
for folder in ("shared", "news-fetcher", "sentiment-analyzer"):
    sys.path.insert(0, os.path.join(REPO, "lambdas", folder))

from market_time import new_york_date, new_york_dt  # noqa: E402
from news_select import GUIDANCE_WINDOW_DAYS, cap_articles, needs_older_page, newest_date  # noqa: E402
from news_text import dedupe_articles  # noqa: E402
import guidance  # noqa: E402


def _load(folder, name):
    path = os.path.join(REPO, "lambdas", folder, "handler.py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


nf = _load("news-fetcher", "backfill_news_fetcher")
sa = _load("sentiment-analyzer", "backfill_sentiment_analyzer")

DEFAULT_MAX_CALLS = 40
CLOSE_HOUR_ET = 17


def redact(msg, key):
    """Remove the API key (and any apikey= query value) from text before printing."""
    text = str(msg)
    if key:
        text = text.replace(key, "***")
    return re.sub(r"(apikey=)[^&\s'\"]+", r"\1***", text, flags=re.IGNORECASE)


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--apply", action="store_true", help="write guidance_signal (default: dry run)")
    ap.add_argument("--symbols", type=lambda v: [s.strip().upper() for s in v.split(",") if s.strip()],
                    help="comma-separated tickers (default: every tracked stock without a signal)")
    ap.add_argument("--max-calls", type=int, default=DEFAULT_MAX_CALLS, help="Bedrock call cap")
    return ap.parse_args(argv)


def load_tracked_latest(table):
    """LATEST items of ACTIVE and GRACE stocks (tracking-status-index)."""
    from boto3.dynamodb.conditions import Key
    items = []
    for status in ("ACTIVE", "GRACE"):
        kwargs = {"IndexName": "tracking-status-index", "KeyConditionExpression": Key("tracking_status").eq(status)}
        while True:
            resp = table.query(**kwargs)
            items += [i for i in resp.get("Items", []) if i.get("SK") == "LATEST"]
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return items


def collect_articles(symbol, company_name, key, today, fetch_fmp, fetch_tt_page, sleep):
    """FMP + paged TickerTick articles, merged and capped exactly as Step 5 does. Returns (event, articles)."""
    fmp = fetch_fmp(symbol, key)
    tt, last_id, anchor = [], None, None
    for page_no in range(1 + nf.TT_MAX_EXTRA_PAGES):
        if page_no:
            sleep(nf.TT_PACE_SECONDS)
        page, last_id = fetch_tt_page(symbol, last_id)
        tt += page
        if page_no == 0:
            anchor = newest_date(page)
        if not (last_id and needs_older_page(page, anchor, nf.TT_FEED_SIZE)):
            break
    event, merged, _, _ = nf.merge_tickertick(fmp, tt, symbol, company_name, today)
    deduped, _ = dedupe_articles(merged, company_name, symbol)
    return event, cap_articles(deduped, nf.MAX_ARTICLES_PER_STOCK)


def write_signal(table, symbol, signal):
    """Conditional write; False when the item vanished or a signal appeared meanwhile."""
    from botocore.exceptions import ClientError
    try:
        table.update_item(
            Key={"PK": f"STOCK#{symbol}", "SK": "LATEST"},
            UpdateExpression="SET guidance_signal = :g",
            ConditionExpression="attribute_exists(PK) AND attribute_not_exists(guidance_signal)",
            ExpressionAttributeValues={":g": json.loads(json.dumps(signal), parse_float=Decimal)},
        )
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


def run(table, *, bedrock, model_id, fetch_fmp, fetch_tt_page, sleep, now_utc, apply,
        symbols=None, max_calls=DEFAULT_MAX_CALLS, key=None):
    """Returns the rows (dicts) that were, or with --apply would be, written."""
    today = new_york_date(now_utc)
    before_close = new_york_dt(now_utc).hour < CLOSE_HOUR_ET
    print(f"{'APPLY' if apply else 'DRY RUN'}: {today} ET, event window {GUIDANCE_WINDOW_DAYS} days, "
          f"Bedrock cap {max_calls}")
    candidates = [i for i in load_tracked_latest(table)
                  if not i.get("guidance_signal") and (not symbols or i.get("symbol") in symbols)]
    print(f"{len(candidates)} tracked stock(s) without a guidance_signal")
    rows, calls = [], 0
    for item in sorted(candidates, key=lambda i: i.get("symbol", "")):
        symbol, name = item["symbol"], item.get("company_name") or item["symbol"]
        try:
            event, articles = collect_articles(symbol, name, key, today, fetch_fmp, fetch_tt_page, sleep)
        except Exception as e:
            print(f"  {symbol}: news fetch failed: {redact(e, key)}")
            continue
        if not event:
            print(f"  {symbol}: no earnings event in the last {GUIDANCE_WINDOW_DAYS} days")
            continue
        if apply and event["event_date"] == today and before_close:
            print(f"  {symbol}: event dated today, refused before {CLOSE_HOUR_ET}:00 ET (coverage may be incomplete)")
            continue
        if calls >= max_calls:
            print(f"  Bedrock cap {max_calls} reached, {symbol} and later stocks not processed")
            break
        stock = {"symbol": symbol, "company_name": name, "articles": articles,
                 "earnings_event": {**event, "event_key": f"{symbol}:{event['event_date']}"}}
        calls += 1
        signal = guidance.extract_guidance(stock, bedrock, model_id, now_utc)
        if not signal:
            print(f"  {symbol}: extraction returned nothing (no usable text or unparseable reply)")
            continue
        row = {"symbol": symbol, "event_date": signal["event_date"], "verdict": signal["verdict"],
               "vs_consensus": signal["guidance_vs_consensus"], "margin": signal["margin_outlook"],
               "confidence": signal["confidence"], "input_chars": signal["input_chars"], "written": False}
        if apply:
            row["written"] = write_signal(table, symbol, signal)
            if not row["written"]:
                print(f"  {symbol}: not written, a guidance_signal appeared or the item is gone")
        rows.append(row)
    print(f"{'symbol':8} {'event':11} {'verdict':9} {'vs_consensus':13} {'margin':7} {'conf':5} {'chars':6} action")
    for r in rows:
        action = "written" if r["written"] else ("not written" if apply else "would write")
        print(f"{r['symbol']:8} {r['event_date']:11} {r['verdict']:9} {r['vs_consensus']:13} "
              f"{r['margin']:7} {r['confidence']:<5} {r['input_chars']:<6} {action}")
    print(f"Bedrock calls: {calls}")
    return rows


def main(argv=None):
    args = parse_args(argv)
    import time
    import boto3
    sess = boto3.Session(profile_name="stock-screener", region_name="us-east-2")
    table = sess.resource("dynamodb").Table("stock-screener-data")
    key = sess.client("ssm").get_parameter(Name="/stock-screener/fmp-api-key", WithDecryption=True)["Parameter"]["Value"]
    run(table, bedrock=sess.client("bedrock-runtime"), model_id=os.environ.get("BEDROCK_MODEL_ID", sa.DEFAULT_MODEL_ID),
        fetch_fmp=lambda sym, k: nf.fetch_news_for_ticker(sym, k, 10),
        fetch_tt_page=nf.fetch_tickertick_page, sleep=time.sleep,
        now_utc=datetime.now(timezone.utc), apply=args.apply, symbols=args.symbols,
        max_calls=args.max_calls, key=key)
    return 0


if __name__ == "__main__":
    sys.exit(main())
