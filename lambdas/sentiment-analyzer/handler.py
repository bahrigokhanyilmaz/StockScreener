"""
Sentiment Analyzer Lambda
==========================
Step 4 in the pipeline.

Takes stocks with their news articles (from news-fetcher, Step 3) and
sends each article to Amazon Bedrock (Claude) for sentiment analysis.

Claude evaluates each article and returns:
- relevance: Is this actually about the company? (filters noise)
- sentiment: Score from -1.0 (very negative) to +1.0 (very positive)
- confidence: How confident the model is in its assessment (0-1)
- summary: One-sentence summary of the article's implication
- risk_flags: Any detected red flags (lawsuits, fraud, regulatory, etc.)

The per-article sentiments are aggregated into a single sentiment score
per stock (weighted by recency and confidence).

Environment Variables:
    BEDROCK_MODEL_ID - Which Claude model to use (default: claude-3-haiku)
    RAW_DATA_BUCKET  - S3 bucket for storing raw sentiment results

Cost Estimate:
    ~300 articles/day × ~500 tokens input × $0.25/M = ~$0.04/day
    Output: ~200 tokens × $1.25/M × 300 = ~$0.08/day
    Total: ~$0.12/day = ~$3.60/month
"""

import json
import os
import re
import time
from datetime import datetime, timezone

import boto3

from guidance import GUIDANCE_MAX_CALLS, extract_guidance, select_guidance_targets
from market_time import new_york_date, parse_utc_iso
from news_text import NEWS_MAX_AGE_DAYS, article_age_days, dedupe_articles, is_fresh, published_utc

# AWS clients
s3_client = boto3.client("s3")
bedrock_client = boto3.client("bedrock-runtime")

# Default model — Claude Haiku 4.5 (successor to Claude 3 Haiku)
# Cheapest current Claude model, fast, good at classification tasks.
DEFAULT_MODEL_ID = "us.anthropic.claude-haiku-4-5-20251001-v1:0"

# Sentiment analysis prompt template
SENTIMENT_PROMPT = """You are a financial sentiment analyzer for stock investors. Analyze the following news article about {ticker} ({company_name}).

Return ONLY valid JSON (no markdown, no explanation) with this exact structure:
{{
  "relevant": true/false,
  "sentiment": <float from -1.0 to 1.0>,
  "confidence": <float from 0.0 to 1.0>,
  "summary": "<one sentence about the article's implication for investors>",
  "risk_flags": [<list of strings from allowed values only, empty if none>]
}}

Scoring guide:
- relevant: Is this article actually about {ticker} AND does it contain substantive information about the company's business, financials, or prospects? Earnings releases, earnings call transcripts or highlights, and analyst rating or price-target notes are ALWAYS relevant, even when the text is short: give them low confidence (0.4 or below) instead of marking them irrelevant. Mark FALSE only for: conference or webcast attendance and earnings-date notices with no business content, articles about a different company, and articles that mention the company only in passing.
- sentiment: -1.0 = very negative for stock (fraud, lawsuits, bankruptcy, guidance cut far below consensus). 0.0 = neutral. +1.0 = very positive (strong earnings beat, major contract win). Score negative for: guidance below consensus or lowered guidance, margin compression, a price target cut, an analyst downgrade, demand pulled forward from future quarters. A headline beat does not make an article positive if the outlook is weaker.
- Company-issued press releases (Business Wire, GlobeNewswire, PR Newswire) are promotional: lower your confidence unless independent reporting corroborates them. Judge guidance versus consensus ONLY if the text states the consensus figure; never assume it.
- confidence: How confident you are in the sentiment score. Low confidence for short/vague articles.
- risk_flags: Only include if the article describes one of these SPECIFIC situations. Use ONLY these exact values — do not invent new ones:
  "SEC_investigation" — active SEC enforcement or investigation
  "fraud_allegation" — alleged fraud by the company or executives
  "accounting_irregularity" — restatements, audit concerns, material weakness
  "lawsuit" — material litigation (class action, patent, antitrust)
  "regulatory_risk" — new regulation threatening the business model
  "management_departure" — sudden CEO/CFO exit without succession plan
  "product_recall" — major product safety issue or recall
  "revenue_risk" — concrete threat to future revenue: lowered guidance, major contract non-renewal announced, key customer publicly departing, regulatory ban on a revenue stream, or pricing collapse in core market. Do NOT flag for: past revenue declines already reflected in financials, one-time items normalizing, divestitures, or accounting reclassifications. A quarter-over-quarter decline alone is not a flag — there must be evidence of ongoing or future deterioration.

Article title: {title}
Article source: {source}
Article text: {description}
"""


def analyze_article(article: dict, ticker: str, company_name: str, model_id: str) -> dict:
    """
    Send a single article to Claude via Bedrock for sentiment analysis.

    Args:
        article: Dict with title, description, source, url
        ticker: Stock symbol
        company_name: Company name for context
        model_id: Bedrock model ID

    Returns:
        Dict with sentiment analysis results + original article data
    """
    prompt = SENTIMENT_PROMPT.format(
        ticker=ticker,
        company_name=company_name,
        title=article.get("title", ""),
        source=article.get("source", ""),
        # Title-only items (an earnings or analyst headline with no body) use the title as the text
        description=(article.get("description") or article.get("title") or "")[:2000],  # Limit text to save tokens
    )

    try:
        response = bedrock_client.invoke_model(
            modelId=model_id,
            contentType="application/json",
            accept="application/json",
            body=json.dumps({
                "anthropic_version": "bedrock-2023-05-31",
                "max_tokens": 300,
                "temperature": 0.0,  # Deterministic — we want consistent scoring
                "messages": [
                    {"role": "user", "content": prompt}
                ],
            }),
        )

        response_body = json.loads(response["body"].read())
        content = response_body.get("content", [{}])[0].get("text", "")

        # Strip markdown code fences if Claude wraps its JSON response
        content = content.strip()
        if content.startswith("```"):
            # Remove opening fence (```json or ```)
            content = content.split("\n", 1)[1] if "\n" in content else content[3:]
        if content.endswith("```"):
            content = content[:-3].strip()

        # Parse Claude's JSON response
        analysis = json.loads(content)

        return {
            **article,
            "analysis": {
                "relevant": analysis.get("relevant", True),
                "sentiment": analysis.get("sentiment", 0.0),
                "confidence": analysis.get("confidence", 0.5),
                "summary": analysis.get("summary", ""),
                "risk_flags": analysis.get("risk_flags", []),
            },
        }

    except json.JSONDecodeError:
        # Claude returned something we couldn't parse
        print(f"    Warning: Could not parse Claude response for {ticker}: {content[:100]}")
        return {
            **article,
            "analysis": {
                "relevant": True,
                "sentiment": 0.0,
                "confidence": 0.0,
                "summary": "Analysis failed — could not parse model response",
                "risk_flags": [],
            },
        }
    except Exception as e:
        print(f"    Warning: Bedrock error for {ticker}: {e}")
        return {
            **article,
            "analysis": {
                "relevant": True,
                "sentiment": 0.0,
                "confidence": 0.0,
                "summary": f"Analysis failed — {str(e)[:50]}",
                "risk_flags": [],
            },
        }


COMPETITION_PROMPT = """You are a financial analyst assessing the competitive landscape for {ticker} ({company_name}).

CONTEXT:
- SEC SIC Industry: {sic_industry}
- HHI-based competition score: {hhi_text} (1=concentrated/low competition, 5=fragmented/high competition)
- NOTE: The HHI score is computed from SEC SIC industry classifications which are BROAD. A company may dominate a specific niche within a broadly classified industry. Adjust accordingly.
- NOTE: Your training data may not reflect very recent market entries, exits, mergers, or competitive shifts. If the article summaries below mention new competitors, market share changes, or industry consolidation, factor that into your adjustment.

Recent article summaries for this stock:
{article_summaries}

TASK: Assess the ACTUAL competitive intensity this specific company faces (not just its broad industry).

Consider:
- Does this company have a moat? (brand, network effects, switching costs, patents, regulatory barriers)
- How many direct competitors operate in its specific niche (not just the broad SIC category)?
- Is competition increasing or decreasing based on recent news?
- Does the company have pricing power?
- AI disruption threat: How easily can this company's core products/services be replicated, automated, or replaced by others using modern AI? Offerings that are largely software, content, generic analysis, routine services, or easily-copied digital products face LOW barriers to entry in the AI era — AI lets new entrants replicate them cheaply and fast, eroding moats and pushing the market toward commoditization (higher score). Conversely, companies are AI-RESILIENT (and may even benefit from AI) when they are protected by proprietary/hard-to-obtain data, deep regulatory barriers, physical assets or infrastructure, entrenched network effects, high switching costs, or trusted brand/distribution that AI cannot easily replicate. Weigh both erosion and resilience — do not blindly penalize AI exposure.

Return ONLY valid JSON (no markdown):
{{
  "competition_score": <integer 1-5: 1=dominant/near-monopoly, 2=strong position/few competitors, 3=moderate competition, 4=competitive market, 5=highly competitive/commoditized>,
  "ai_threat": "<one of: low | moderate | high — how easily AI enables competitors to replicate/replace this company's offerings>",
  "reasoning": "<2-3 sentences explaining your adjustment from the HHI score (or why you agree with it), and explicitly noting how AI disruption threat factored into the score>"
}}
"""


def _clamp_competition_score(value, default: int) -> int:
    """Integer 1-5. Out-of-range values clamp to the nearest bound; non-numeric values use `default` (HHI)."""
    if isinstance(value, bool):
        return default
    try:
        number = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default
    return max(1, min(5, number))


def assess_competition(stock: dict, analyzed_articles: list, model_id: str) -> dict:
    """
    Make one Claude call per stock to assess competitive landscape.
    
    Receives the HHI-based score and article summaries, returns adjusted score.
    """
    ticker = stock.get("symbol", "?")
    company_name = stock.get("company_name", ticker)
    sic_industry = stock.get("sic_industry", stock.get("_sic_industry", "Unknown"))
    hhi_score = stock.get("hhi_score")  # None when the industry HHI is missing or older than HHI_MAX_AGE_DAYS

    # Build article summaries for context
    summaries = []
    for art in analyzed_articles:
        analysis = art.get("analysis", {})
        if analysis.get("relevant") and analysis.get("summary"):
            summaries.append(f"- {analysis['summary']}")
    article_summaries = "\n".join(summaries[:8]) if summaries else "No recent articles available."

    prompt = COMPETITION_PROMPT.format(
        ticker=ticker,
        company_name=company_name,
        sic_industry=sic_industry,
        hhi_text=f"{hhi_score}/5" if hhi_score is not None
        else "not available (no industry HHI newer than 7 days): judge from the company and the articles alone",
        article_summaries=article_summaries,
    )

    try:
        response = bedrock_client.invoke_model(
            modelId=model_id,
            contentType="application/json",
            accept="application/json",
            body=json.dumps({
                "anthropic_version": "bedrock-2023-05-31",
                "max_tokens": 300,
                "messages": [{"role": "user", "content": prompt}],
            }),
        )
        result = json.loads(response["body"].read())
        text = result["content"][0]["text"]

        # Strip markdown fences if present
        if text.startswith("```"):
            text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()

        analysis = json.loads(text)
        return {
            "hhi_score": hhi_score,
            "competition_score": _clamp_competition_score(analysis.get("competition_score"), hhi_score),
            "competition_source": "claude",
            "ai_threat": analysis.get("ai_threat", ""),
            "competition_reasoning": analysis.get("reasoning", ""),
        }
    except Exception as e:
        print(f"    Warning: Competition assessment failed for {ticker}: {e}")
        return {
            "hhi_score": hhi_score,
            "competition_score": hhi_score,  # Fall back to the fresh HHI; None (neutral in Step 7) when there is none
            "competition_source": "hhi_fallback" if hhi_score is not None else "none",
            "ai_threat": "",
            "competition_reasoning": f"Assessment failed, using HHI default: {e}",
        }


# Recency: a story loses half its weight every RECENCY_HALF_LIFE_DAYS (matches the
# 5-day decay of one-time risk flags). Articles older than NEWS_MAX_AGE_DAYS and undated
# articles are excluded before weighting, so the floor only matters inside the window.
RECENCY_HALF_LIFE_DAYS = 4.0
RECENCY_FLOOR = 0.05
# Company-issued wires are promotional; weigh them below independent reporting.
WIRE_WEIGHT = 0.5
WIRE_SOURCES = ("business wire", "businesswire", "globenewswire", "globe newswire",
                "pr newswire", "prnewswire", "accesswire")
# Analyst-note articles (price-target and rating recaps, estimate-revision write-ups) restate opinions
# the analyst adjustment in Step 7 already scores (downgrades, upgrades, target cuts and raises), and the
# model rates them positive without comparing the target to the price (POWL 2026-12-08: Argus target
# $173 on a $162 stock, rated +0.65). They keep a quarter of the weight, unless they carry a risk flag.
# Earnings releases, transcripts and call recaps are not analyst notes.
ANALYST_NOTE_WEIGHT = 0.25
_ANALYST_NOTE_TITLE = re.compile(
    r"price target|target price|price objective|\banalysts?\b|upgrad|downgrad|\bratings?\b"
    r"|reiterat|initiat\w* coverage|\bbrokers?\b|undervalued after", re.IGNORECASE)
_NOT_ANALYST_NOTE_TITLE = re.compile(
    r"earnings call|call highlights|transcript|\bresults\b|\breports?\b.{0,30}\b(quarter|q[1-4]|fiscal)\b|8-k",
    re.IGNORECASE)
# Industry HHI (Step 2 writes INDUSTRY_AVG items every run): older than this it is not used.
# 7 days covers a long weekend plus one missed run.


from freshness import HHI_MAX_AGE_DAYS  # noqa: E402  (7 days, one definition for Step 6, Step 7 and the audit)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def fresh_hhi_by_industry(items: list, now: datetime) -> dict:
    """{industry: hhi_score} from INDUSTRY_AVG items whose last_updated is at most HHI_MAX_AGE_DAYS old."""
    result = {}
    for item in items:
        industry, hhi = item.get("industry", ""), item.get("hhi_score")
        updated = parse_utc_iso(item.get("last_updated"))
        if not industry or hhi is None or updated is None:
            continue
        if 0 <= (now - updated).total_seconds() / 86400 <= HHI_MAX_AGE_DAYS:
            result[industry] = int(hhi)
    return result


def hhi_as_of_by_industry(items: list, now: datetime) -> dict:
    """{industry: 'YYYY-MM-DD'} for the same items fresh_hhi_by_industry keeps: the date the HHI was computed."""
    result = {}
    for industry, hhi in fresh_hhi_by_industry(items, now).items():
        for item in items:
            if item.get("industry") == industry:
                result[industry] = parse_utc_iso(item.get("last_updated")).date().isoformat()
                break
    return result


def _is_company_wire(article: dict) -> bool:
    source = str(article.get("source", "")).lower()
    return any(w in source for w in WIRE_SOURCES)


def is_analyst_note(article: dict) -> bool:
    """True for a price-target / rating / estimate-revision write-up (by title)."""
    title = str(article.get("title") or "")
    return bool(_ANALYST_NOTE_TITLE.search(title) and not _NOT_ANALYST_NOTE_TITLE.search(title))
def _article_weight(article: dict, now: datetime) -> float:
    """confidence x recency x source. Wires and analyst notes keep full weight when they carry a risk flag."""
    analysis = article["analysis"]
    age_days = max(0.0, article_age_days(article.get("published_at"), now))
    recency = max(RECENCY_FLOOR, 0.5 ** (age_days / RECENCY_HALF_LIFE_DAYS))
    source = WIRE_WEIGHT if _is_company_wire(article) and not analysis.get("risk_flags") else 1.0
    if analysis.get("analyst_note") and not analysis.get("risk_flags"):
        source = min(source, ANALYST_NOTE_WEIGHT)
    return analysis["confidence"] * recency * source


def _exclusion(article: dict, now: datetime):
    """Why an article cannot be scored: evidence_only, undated, stale, or None when it can."""
    if article.get("evidence_only"):
        return "evidence_only"
    if article_age_days(article.get("published_at"), now) is None:
        return "undated"
    return None if is_fresh(article.get("published_at"), now, NEWS_MAX_AGE_DAYS) else "stale"


def calculate_aggregate_sentiment(analyzed_articles: list, now: datetime = None) -> dict:
    """
    Aggregate per-article sentiments into a single score for the stock.

    Weighting:
    - Only relevant articles that are dated and at most NEWS_MAX_AGE_DAYS old are counted.
      Others get analysis["excluded"] = "stale" | "undated" | "evidence_only" and counted False.
    - The same event reported twice counts once (near-duplicate titles within
      2 days; the more confident article is kept). Every analyzed article gets
      analysis["counted"] (and analysis["duplicate_of"] for dropped ones) set in place.
    - weight = confidence x recency (half-life 4 days) x source (wires 0.5, analyst notes
      0.25, unless the article carries a risk flag)

    sentiment_score = sum(sentiment x weight) / sum(weight).
    confidence = sum(weight x confidence) / sum(weight).
    With no countable article both are 0.0 (neutral, no confidence), never a stale value.

    Returns:
        Dict with aggregate sentiment score and breakdown, `as_of` (New York date of the
        computation), `max_age_days` and `newest_article_at` (publish time of the newest counted article).
    """
    now = now or _now_utc()
    excluded_stale = excluded_undated = 0
    eligible = []
    for article in analyzed_articles:
        analysis = article["analysis"]
        reason = _exclusion(article, now)
        analysis.pop("excluded", None)
        if reason:
            analysis["excluded"] = reason
            excluded_stale += reason == "stale"
            excluded_undated += reason == "undated"
        elif analysis["relevant"]:
            eligible.append(article)

    kept, dropped = dedupe_articles(eligible, near_duplicates=True)
    kept_ids = {id(a) for a in kept}
    for article in analyzed_articles:
        analysis = article["analysis"]
        analysis["counted"] = id(article) in kept_ids
        analysis["analyst_note"] = is_analyst_note(article)
        if id(article) in {id(a) for a in eligible} and not analysis["counted"]:
            analysis["duplicate_of"] = dropped.get(article.get("title", ""), "")

    base = {
        "article_count": sum(1 for a in analyzed_articles if not a.get("evidence_only")),
        "excluded_stale": excluded_stale,
        "excluded_undated": excluded_undated,
        "as_of": new_york_date(now),
        "max_age_days": NEWS_MAX_AGE_DAYS,
    }
    if not eligible:
        return {
            **base,
            "sentiment_score": 0.0,
            "confidence": 0.0,
            "relevant_count": 0,
            "scored_count": 0,
            "newest_article_at": None,
            "risk_flags": [],
            "risk_flags_with_dates": [],
            "positive_count": 0,
            "negative_count": 0,
            "neutral_count": 0,
        }

    # Risk flags come from ALL eligible relevant articles: a duplicate must not hide a flag.
    # Each flag keeps its earliest and its newest article date (the ledger expires on the newest).
    all_risk_flags = []
    risk_flag_dates = {}    # flag -> earliest article publication date
    risk_flag_latest = {}   # flag -> newest article publication date
    for article in eligible:
        published = published_utc(article.get("published_at"))
        pub_date = published.strftime("%Y-%m-%d") if published else ""
        for flag in article["analysis"].get("risk_flags", []):
            all_risk_flags.append(flag)
            if flag not in risk_flag_dates or (pub_date and pub_date < risk_flag_dates[flag]):
                risk_flag_dates[flag] = pub_date
            if pub_date > risk_flag_latest.get(flag, ""):
                risk_flag_latest[flag] = pub_date

    total_weight = 0.0
    weighted_sentiment = 0.0
    weighted_confidence = 0.0
    positive = negative = neutral = 0
    for article in kept:
        analysis = article["analysis"]
        weight = _article_weight(article, now)
        weighted_sentiment += analysis["sentiment"] * weight
        weighted_confidence += analysis["confidence"] * weight
        total_weight += weight

        if analysis["sentiment"] > 0.1:
            positive += 1
        elif analysis["sentiment"] < -0.1:
            negative += 1
        else:
            neutral += 1

    aggregate_score = weighted_sentiment / total_weight if total_weight > 0 else 0.0
    aggregate_confidence = weighted_confidence / total_weight if total_weight > 0 else 0.0

    # Deduplicate risk flags, attach earliest and newest article date
    unique_flags = list(set(all_risk_flags))
    risk_flags_with_dates = [
        {"flag": f, "article_date": risk_flag_dates.get(f, ""), "latest_article_date": risk_flag_latest.get(f, "")}
        for f in unique_flags
    ]
    newest = max(kept, key=lambda a: published_utc(a.get("published_at")))

    return {
        **base,
        "sentiment_score": round(aggregate_score, 3),
        "confidence": round(aggregate_confidence, 3),
        "relevant_count": len(eligible),
        "scored_count": len(kept),
        "newest_article_at": newest.get("published_at"),
        "risk_flags": unique_flags,
        "risk_flags_with_dates": risk_flags_with_dates,
        "positive_count": positive,
        "negative_count": negative,
        "neutral_count": neutral,
    }


def _evidence_article(article: dict) -> dict:
    """An evidence_only article carries a not-scored analysis so every consumer sees the same shape."""
    return {**article, "analysis": {"relevant": False, "sentiment": 0.0, "confidence": 0.0, "summary": "",
                                    "risk_flags": [], "excluded": "evidence_only", "counted": False}}


def handler(event, context):
    """
    Lambda entry point. Called by Step Functions after news-fetcher.

    Input event:
        event["stocks_with_news"] — stocks with articles from news-fetcher

    Output:
        List of stocks with sentiment scores and per-article analysis.
    """
    from pipeline_io import read_pipeline_input, write_pipeline_output

    start_time = _now_utc()
    print(f"Starting sentiment analysis at {start_time.isoformat()}")

    # Read input from S3 if needed (Step Functions payload limit workaround)
    data = read_pipeline_input(event)

    stocks_with_news = data.get("stocks_with_news", [])
    if not stocks_with_news:
        return {
            "stocks_with_sentiment": [],
            "metadata": {"error": "No stocks with news provided"},
        }

    model_id = os.environ.get("BEDROCK_MODEL_ID", DEFAULT_MODEL_ID)
    bucket_name = os.environ.get("RAW_DATA_BUCKET")

    # Load HHI scores from DynamoDB industry averages (for competition assessment)
    hhi_by_industry, hhi_dates = {}, {}
    table_name = os.environ.get("DATA_TABLE_NAME", "")
    if table_name:
        try:
            dynamodb = boto3.resource("dynamodb")
            table = dynamodb.Table(table_name)
            # Scan for INDUSTRY_AVG items that have hhi_score
            response = table.scan(
                FilterExpression="begins_with(PK, :pk)",
                ExpressionAttributeValues={":pk": "INDUSTRY_AVG#"},
                ProjectionExpression="industry, hhi_score, last_updated",
            )
            items = response.get("Items", [])
            hhi_by_industry = fresh_hhi_by_industry(items, start_time)
            hhi_dates = hhi_as_of_by_industry(items, start_time)
            print(f"  Loaded HHI scores for {len(hhi_by_industry)} industries "
                  f"({len(items)} items, ignoring those older than {HHI_MAX_AGE_DAYS} days)")
        except Exception as e:
            print(f"  Warning: Could not load HHI scores: {e}")

    # Attach HHI score to each stock based on its sic_industry
    for stock in stocks_with_news:
        sic_industry = stock.get("sic_industry", "")
        if sic_industry and sic_industry in hhi_by_industry:
            stock["hhi_score"] = hhi_by_industry[sic_industry]
            stock["hhi_as_of"] = hhi_dates.get(sic_industry)

    print(f"Analyzing articles for {len(stocks_with_news)} stocks using {model_id}")

    from concurrent.futures import ThreadPoolExecutor, as_completed

    stocks_with_sentiment = []
    total_articles_analyzed = 0

    for stock in stocks_with_news:
        symbol = stock.get("symbol", "?")
        company_name = stock.get("company_name", symbol)
        articles = stock.get("articles", [])
        # Older earnings texts kept only for the guidance extraction are not analysed or scored.
        evidence = [a for a in articles if a.get("evidence_only")]
        articles = [a for a in articles if not a.get("evidence_only")]

        if not articles:
            competition = assess_competition(stock, [], model_id)
            stocks_with_sentiment.append({
                **stock,
                "articles": [_evidence_article(a) for a in evidence],
                "sentiment": calculate_aggregate_sentiment([], now=start_time),
                "competition": competition,
            })
            continue

        print(f"  {symbol}: analyzing {len(articles)} articles...")

        # Analyze articles in parallel (4 concurrent Bedrock calls per stock)
        analyzed_articles = []
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = {executor.submit(analyze_article, article, symbol, company_name, model_id): article 
                       for article in articles}
            for future in as_completed(futures):
                result = future.result()
                analyzed_articles.append(result)
                total_articles_analyzed += 1

        # Calculate aggregate sentiment for this stock
        analyzed_articles += [_evidence_article(a) for a in evidence]
        aggregate = calculate_aggregate_sentiment(analyzed_articles, now=start_time)

        # Assess competitive landscape (one call per stock)
        competition = assess_competition(stock, analyzed_articles, model_id)

        stocks_with_sentiment.append({
            **stock,
            "articles": analyzed_articles,  # Now includes per-article analysis
            "sentiment": aggregate,
            "competition": competition,
        })

        print(f"    Score: {aggregate['sentiment_score']}, "
              f"Confidence: {aggregate['confidence']}, "
              f"Flags: {aggregate['risk_flags']}, "
              f"Competition: HHI={competition['hhi_score']}→Adj={competition['competition_score']}")

    # Earnings guidance: one call per new earnings event (idempotent by event key, capped)
    targets, deferred = select_guidance_targets(stocks_with_news)
    print(f"  Guidance extraction: {len(targets)} calls (cap {GUIDANCE_MAX_CALLS}), "
          f"{len(deferred)} deferred {deferred[:10]}")
    if targets:
        now_utc = datetime.now(timezone.utc)
        by_symbol = {s["symbol"]: s for s in stocks_with_sentiment}
        with ThreadPoolExecutor(max_workers=4) as executor:
            signals = executor.map(lambda t: extract_guidance(t, bedrock_client, model_id, now_utc), targets)
            for target, signal in zip(targets, signals):
                if signal:
                    by_symbol[target["symbol"]]["guidance_signal"] = signal
                    print(f"    {target['symbol']}: guidance verdict={signal['verdict']} "
                          f"vs_consensus={signal['guidance_vs_consensus']} margin={signal['margin_outlook']}")

    # Store raw results in S3
    if bucket_name and stocks_with_sentiment:
        now = datetime.now(timezone.utc)
        key = (
            f"raw/sentiment/{now.strftime('%Y/%m/%d')}/"
            f"sentiment_{now.strftime('%Y%m%d_%H%M%S')}.json"
        )
        s3_client.put_object(
            Bucket=bucket_name,
            Key=key,
            Body=json.dumps(
                [{"symbol": s["symbol"], "sentiment": s["sentiment"]}
                 for s in stocks_with_sentiment],
                default=str
            ),
            ContentType="application/json",
        )
        print(f"  Stored sentiment results to s3://{bucket_name}/{key}")

    # Build response
    end_time = datetime.now(timezone.utc)
    duration = (end_time - start_time).total_seconds()

    result = {
        "stocks_with_sentiment": stocks_with_sentiment,
        "metadata": {
            "stocks_analyzed": len(stocks_with_news),
            "total_articles_analyzed": total_articles_analyzed,
            "model": model_id,
            "duration_seconds": duration,
            "timestamp": end_time.isoformat(),
        },
    }

    print(f"Done in {duration:.1f}s. Analyzed {total_articles_analyzed} articles "
          f"for {len(stocks_with_news)} stocks.")

    return write_pipeline_output(result, step_name="step6_sentiment")
