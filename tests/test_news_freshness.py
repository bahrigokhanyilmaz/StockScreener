"""
No stale news (round 3, section C). Time is frozen at Sunday 2026-11-22 12:00 UTC.

Window (numbers in .agents/tasks/task-data-input-audit-fixes/r3-findings.md, "C-news"):
- scoring window 14 days: an article older than that has recency weight < 0.09 and the
  recency floor (0.05) would otherwise keep it in the score forever; the 2026-11-20 run
  had articles up to 91 days old (median 7.5, p90 15.9 days);
- earnings evidence window 30 days (the guidance penalty decays to 0 on day 30): earnings-titled
  articles of a detected event stay available to the guidance extraction, but are never scored
  or stored for display.
Undated articles are excluded. With no fresh article, sentiment is 0.0 with confidence 0.0.
"""
import importlib.util
import os
import sys
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import boto3
import pytest

from conftest import LAMBDAS_DIR, load_handler

sys.path.insert(0, os.path.join(LAMBDAS_DIR, "shared"))
import news_select as ns  # noqa: E402
import news_text as nt  # noqa: E402

sa = load_handler("sentiment-analyzer")
sc = load_handler("score-calculator")
api = load_handler("api")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("audit_data_integrity", os.path.join(REPO, "scripts", "audit_data_integrity.py"))
audit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(audit)

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)
TODAY = "2026-11-22"


def ago(days=0.0, hours=0.0):
    return (NOW - timedelta(days=days, hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


def art(title, days_ago, sentiment=0.9, conf=0.9, relevant=True, flags=None, published="auto", source="Zacks"):
    return {"title": title, "source": source, "description": "d" * 100,
            "published_at": ago(days_ago) if published == "auto" else published,
            "analysis": {"relevant": relevant, "sentiment": sentiment, "confidence": conf,
                         "summary": "", "risk_flags": flags or []}}


# ---------- news_text: the freshness rule ----------

@pytest.mark.unit
def test_window_constants():
    assert nt.NEWS_MAX_AGE_DAYS == 14
    assert nt.EVENT_EVIDENCE_MAX_AGE_DAYS == 30


@pytest.mark.unit
def test_age_and_boundaries():
    assert nt.article_age_days(ago(3), NOW) == pytest.approx(3.0)
    assert nt.is_fresh(ago(14), NOW)                       # exactly 14 days: in
    assert not nt.is_fresh(ago(14, hours=1), NOW)          # 14 days 1 hour: out
    assert nt.is_fresh(ago(0), NOW)
    assert not nt.is_fresh(ago(92), NOW)


@pytest.mark.unit
@pytest.mark.parametrize("value", [None, "", "   ", 0, "garbage", "2026-13-45 99:00:00"])
def test_undated_is_never_fresh(value):
    assert nt.article_age_days(value, NOW) is None
    assert not nt.is_fresh(value, NOW)


@pytest.mark.unit
def test_future_dated_beyond_skew_is_not_fresh():
    assert nt.is_fresh((NOW + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"), NOW)
    assert not nt.is_fresh((NOW + timedelta(hours=25)).strftime("%Y-%m-%d %H:%M:%S"), NOW)


# ---------- news_select.split_by_freshness (Step 5 filter, FMP and TickerTick alike) ----------

def _raw(title, days_ago, published="auto", desc="d" * 100):
    return {"title": title, "description": desc, "source": "s", "url": "",
            "published_at": ago(days_ago) if published == "auto" else published}


@pytest.mark.regression
def test_stale_and_undated_are_dropped_old_code_kept_them():
    arts = [_raw("fresh", 2), _raw("edge", 14), _raw("stale 20d", 20), _raw("stale 92d", 92),
            _raw("undated", 0, published=""), _raw("undated2", 0, published="not a date")]
    fresh, evidence, stats = ns.split_by_freshness(arts, NOW, has_event=False)
    assert [a["title"] for a in fresh] == ["fresh", "edge"]
    assert evidence == []
    assert stats == {"stale": 2, "undated": 2, "evidence_only": 0}


@pytest.mark.unit
def test_earnings_evidence_between_14_and_30_days_is_kept_only_with_an_event():
    arts = [_raw("Acme Q3 2026 Earnings Call Transcript", 20), _raw("Acme opens a new plant", 20),
            _raw("Acme Q2 earnings call transcript", 35), _raw("Acme to report earnings next week", 20)]
    fresh, evidence, stats = ns.split_by_freshness(arts, NOW, has_event=True)
    assert fresh == []
    assert [a["title"] for a in evidence] == ["Acme Q3 2026 Earnings Call Transcript"]
    assert stats["evidence_only"] == 1 and stats["stale"] == 3
    _, evidence_no_event, _ = ns.split_by_freshness(arts, NOW, has_event=False)
    assert evidence_no_event == []


# ---------- Step 6 aggregation ----------

@pytest.mark.regression
def test_only_stale_positive_news_gives_neutral_zero_confidence():
    """Old code: a 92-day-old +0.9 article kept the recency floor weight and returned +0.9."""
    arts = [art("Acme record year", 92, sentiment=0.9, conf=0.9, flags=["lawsuit"])]
    agg = sa.calculate_aggregate_sentiment(arts, now=NOW)
    assert agg["sentiment_score"] == 0.0 and agg["confidence"] == 0.0
    assert agg["scored_count"] == 0 and agg["risk_flags"] == [] and agg["risk_flags_with_dates"] == []
    assert agg["excluded_stale"] == 1 and agg["newest_article_at"] is None
    assert arts[0]["analysis"]["counted"] is False
    assert arts[0]["analysis"]["excluded"] == "stale"


@pytest.mark.regression
def test_undated_article_is_not_scored():
    """Old code scored an undated article as if it were 7 days old."""
    arts = [art("Acme undated rave", 0, sentiment=0.9, published="")]
    agg = sa.calculate_aggregate_sentiment(arts, now=NOW)
    assert agg["sentiment_score"] == 0.0 and agg["confidence"] == 0.0 and agg["scored_count"] == 0
    assert agg["excluded_undated"] == 1
    assert arts[0]["analysis"]["excluded"] == "undated"


@pytest.mark.unit
def test_fresh_negative_is_not_diluted_by_stale_positive():
    fresh_only = sa.calculate_aggregate_sentiment([art("Acme guide cut", 1, sentiment=-0.6)], now=NOW)
    mixed = sa.calculate_aggregate_sentiment(
        [art("Acme guide cut", 1, sentiment=-0.6), art("Acme old rave", 40, sentiment=0.9),
         art("Acme undated rave", 0, sentiment=0.9, published="")], now=NOW)
    assert mixed["sentiment_score"] == fresh_only["sentiment_score"] == -0.6
    assert mixed["scored_count"] == 1 and mixed["article_count"] == 3
    assert mixed["newest_article_at"].startswith("2026-11-21")


@pytest.mark.unit
def test_boundary_14_days_scored_and_as_of_fields():
    agg = sa.calculate_aggregate_sentiment([art("Acme edge", 14, sentiment=0.5, conf=0.8)], now=NOW)
    assert agg["scored_count"] == 1 and agg["sentiment_score"] == 0.5
    assert agg["as_of"] == TODAY and agg["max_age_days"] == 14


@pytest.mark.unit
def test_stale_article_risk_flag_is_not_collected():
    arts = [art("Acme fraud probe", 30, flags=["fraud_allegation"]), art("Acme fine", 1)]
    agg = sa.calculate_aggregate_sentiment(arts, now=NOW)
    assert agg["risk_flags"] == []


@pytest.mark.unit
def test_no_articles_is_neutral_with_as_of():
    agg = sa.calculate_aggregate_sentiment([], now=NOW)
    assert agg["sentiment_score"] == 0.0 and agg["confidence"] == 0.0 and agg["as_of"] == TODAY


@pytest.mark.regression
def test_investability_treats_no_fresh_news_as_neutral_50():
    agg = sa.calculate_aggregate_sentiment([art("Acme old rave", 92, sentiment=0.9)], now=NOW)
    out = sc.calculate_investability_score(
        {"symbol": "ACME", "fundamental_score": 50.0, "sentiment": agg,
         "competition": {"competition_score": 3}}, [], TODAY)
    assert out["score_breakdown"]["sentiment_normalized"] == 50.0


class _Bedrock:
    calls = []


@pytest.mark.regression
def test_handler_does_not_send_evidence_only_articles_to_bedrock(monkeypatch):
    analyzed = []

    def fake_analyze(article, symbol, company, model_id):
        analyzed.append(article["title"])
        return {**article, "analysis": {"relevant": True, "sentiment": 0.2, "confidence": 0.8,
                                        "summary": "s", "risk_flags": []}}

    import types
    monkeypatch.setitem(sys.modules, "pipeline_io", types.SimpleNamespace(
        read_pipeline_input=lambda e: e, write_pipeline_output=lambda r, step_name: r))
    monkeypatch.setattr(sa, "analyze_article", fake_analyze)
    monkeypatch.setattr(sa, "assess_competition", lambda stock, arts, model: {
        "hhi_score": None, "competition_score": 3, "ai_threat": "", "competition_reasoning": ""})
    monkeypatch.setattr(sa, "select_guidance_targets", lambda stocks: ([], []))
    monkeypatch.setattr(sa, "_now_utc", lambda: NOW)
    monkeypatch.delenv("RAW_DATA_BUCKET", raising=False)
    monkeypatch.delenv("DATA_TABLE_NAME", raising=False)
    stock = {"symbol": "ACME", "company_name": "Acme", "articles": [
        {**_raw("Acme fresh news", 1)},
        {**_raw("Acme Q3 earnings call transcript", 20), "evidence_only": True}]}
    out = sa.handler({"stocks_with_news": [stock]}, None)
    assert analyzed == ["Acme fresh news"]
    result = out["stocks_with_sentiment"][0]
    titles = {a["title"]: a for a in result["articles"]}
    assert titles["Acme Q3 earnings call transcript"]["analysis"]["counted"] is False
    assert result["sentiment"]["scored_count"] == 1


# ---------- competition: HHI age ----------

@pytest.mark.unit
def test_hhi_older_than_limit_is_not_used():
    items = [{"industry": "Fresh", "hhi_score": Decimal("2"), "last_updated": "2026-11-21T22:00:00+00:00"},
             {"industry": "Old", "hhi_score": Decimal("4"), "last_updated": "2026-11-10T22:00:00+00:00"},
             {"industry": "Undated", "hhi_score": Decimal("5")}]
    assert sa.HHI_MAX_AGE_DAYS == 7
    assert sa.fresh_hhi_by_industry(items, NOW) == {"Fresh": 2}


@pytest.mark.regression
def test_competition_without_hhi_is_not_defaulted_to_three(monkeypatch):
    """Old code: a stock with no HHI got hhi_score 3 in the prompt and as the failure fallback."""
    def boom(**kw):
        raise RuntimeError("down")
    monkeypatch.setattr(sa.bedrock_client, "invoke_model", boom)
    out = sa.assess_competition({"symbol": "X"}, [], "m")
    assert out["hhi_score"] is None and out["competition_score"] is None
    assert out["competition_source"] == "none"


@pytest.mark.unit
def test_competition_failure_with_hhi_is_labelled_fallback(monkeypatch):
    def boom(**kw):
        raise RuntimeError("down")
    monkeypatch.setattr(sa.bedrock_client, "invoke_model", boom)
    out = sa.assess_competition({"symbol": "X", "hhi_score": 4}, [], "m")
    assert out["competition_score"] == 4 and out["competition_source"] == "hhi_fallback"


# ---------- Step 7: stored ARTICLES consistent with what was scored ----------

def _stored(title, days_ago, **analysis):
    a = art(title, days_ago)
    a["analysis"].update(analysis)
    return a


@pytest.mark.regression
def test_select_articles_to_store_drops_stale_undated_and_evidence_only():
    arts = [_stored("fresh", 2), _stored("edge", 14), _stored("stale", 20), _stored("undated", 0),
            {**_stored("evidence", 3), "evidence_only": True}]
    arts[3]["published_at"] = ""
    chosen = sc.select_articles_to_store(arts, 10, now=NOW)
    assert [a["title"] for a in chosen] == ["fresh", "edge"]


@pytest.fixture
def table_env(dynamodb_table, monkeypatch):
    monkeypatch.setattr(sc, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    monkeypatch.setenv("DATA_TABLE_NAME", "stock-screener-data")
    monkeypatch.setattr(sc, "_now_utc", lambda: NOW)
    monkeypatch.setattr(api, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    monkeypatch.setattr(api, "TABLE_NAME", "stock-screener-data")
    monkeypatch.setattr(api, "_now_utc", lambda: NOW)
    return dynamodb_table


def _stock(articles, sentiment=None, **extra):
    return {"symbol": "ACME", "passes_screen": True, "price": 10.0, "price_as_of": "2026-11-20",
            "sentiment": sentiment or {"sentiment_score": 0.0, "confidence": 0.0, "scored_count": 0, "article_count": 0,
                                       "risk_flags": [], "as_of": TODAY, "max_age_days": 14,
                                       "newest_article_at": None},
            "competition": {"competition_score": 3, "hhi_score": 3, "competition_source": "claude"},
            "articles": articles, **extra}


@pytest.mark.regression
def test_yesterdays_articles_do_not_survive_a_run_with_no_fresh_news(table_env):
    """Old code wrote ARTICLES only `if articles:`, so a stock with no fresh news kept the old item."""
    table_env.put_item(Item={"PK": "STOCK#ACME", "SK": "ARTICLES", "symbol": "ACME", "article_count": 1,
                             "articles": [{"title": "old rave", "published_at": ago(30)}],
                             "last_updated": "2026-11-20T22:00:00+00:00"})
    sc.persist_to_dynamodb([_stock([])], TODAY)
    item = table_env.get_item(Key={"PK": "STOCK#ACME", "SK": "ARTICLES"})["Item"]
    assert item["articles"] == [] and item["article_count"] == 0
    assert item["as_of"] == TODAY and item["max_age_days"] == 14


@pytest.mark.regression
def test_stored_articles_match_scored_set_and_latest_has_as_of(table_env):
    stale = _stored("old rave", 40)
    fresh = _stored("fresh item", 1)
    sentiment = {"sentiment_score": 0.9, "confidence": 0.9, "scored_count": 1, "article_count": 2, "risk_flags": [],
                 "as_of": TODAY, "max_age_days": 14, "newest_article_at": ago(1)}
    sc.persist_to_dynamodb([_stock([stale, fresh], sentiment)], TODAY)
    item = table_env.get_item(Key={"PK": "STOCK#ACME", "SK": "ARTICLES"})["Item"]
    assert [a["title"] for a in item["articles"]] == ["fresh item"]
    latest = table_env.get_item(Key={"PK": "STOCK#ACME", "SK": "LATEST"})["Item"]
    assert latest["sentiment_as_of"] == TODAY
    assert latest["sentiment_max_age_days"] == 14
    assert latest["sentiment_newest_article_at"] == ago(1)
    assert latest["competition_as_of"] == TODAY and latest["competition_source"] == "claude"


# ---------- risk-flag ledger: evidence age ----------

@pytest.mark.regression
def test_flag_expires_14_days_after_its_newest_article_not_after_last_reconfirm():
    """Old code: last_seen = run date every time an article in the batch carried the flag, so a
    flag stayed 14 days past the run that last saw it (28+ days after the article)."""
    ledger = [{"flag": "lawsuit", "first_seen": "2026-11-01", "last_seen": "2026-11-21",
               "last_article_date": "2026-11-07", "days_active": 20}]
    out = sc.build_risk_flag_ledger([], ledger, TODAY)           # newest article is 15 days old
    assert out == []
    ledger[0]["last_article_date"] = "2026-11-08"                # 14 days old: still in
    assert len(sc.build_risk_flag_ledger([], ledger, TODAY)) == 1


@pytest.mark.unit
def test_new_flag_records_newest_article_date_and_reconfirm_advances_it():
    new = [{"flag": "lawsuit", "article_date": "2026-11-10", "latest_article_date": "2026-11-18"}]
    ledger = sc.build_risk_flag_ledger(new, [], TODAY)
    assert ledger[0]["first_seen"] == "2026-11-10" and ledger[0]["last_article_date"] == "2026-11-18"
    again = sc.build_risk_flag_ledger(
        [{"flag": "lawsuit", "article_date": "2026-11-10", "latest_article_date": "2026-11-20"}], ledger, TODAY)
    assert again[0]["last_article_date"] == "2026-11-20"


@pytest.mark.unit
def test_legacy_ledger_entry_without_article_date_keeps_last_seen_rule():
    legacy = {"flag": "lawsuit", "first_seen": "2026-11-01", "last_seen": "2026-11-08", "days_active": 3}
    assert len(sc.build_risk_flag_ledger([], [dict(legacy)], TODAY)) == 1                       # 14 days
    assert sc.build_risk_flag_ledger([], [{**legacy, "last_seen": "2026-11-07"}], TODAY) == []  # 15 days


# ---------- API: never serve stale stored articles ----------

@pytest.mark.regression
def test_api_filters_stale_stored_articles_and_reports_as_of(table_env):
    """A stored ARTICLES item ages: after a missed run its 13-day-old article is 20 days old."""
    table_env.put_item(Item={"PK": "STOCK#ACME", "SK": "ARTICLES", "symbol": "ACME", "article_count": 3,
                             "articles": [{"title": "ok", "published_at": ago(2), "scored": True},
                                          {"title": "old", "published_at": ago(20), "scored": True},
                                          {"title": "undated", "published_at": 0, "scored": True}],
                             "last_updated": "2026-11-21T22:00:00+00:00"})
    import json
    body = json.loads(api.get_stock_news("ACME")["body"])
    assert [a["title"] for a in body["articles"]] == ["ok"]
    assert body["count"] == 1 and body["max_age_days"] == 14 and body["as_of"] == "2026-11-21T22:00:00+00:00"


@pytest.mark.regression
def test_api_live_fallback_applies_the_same_window(table_env, requests_mock):
    stories = [{"title": "Acme news", "description": "Acme Corp stock " + "x" * 80, "url": "u", "site": "s",
                "time": int((NOW - timedelta(days=1)).timestamp() * 1000)},
               {"title": "Acme old news", "description": "Acme Corp stock " + "x" * 80, "url": "u", "site": "s",
                "time": int((NOW - timedelta(days=40)).timestamp() * 1000)}]
    requests_mock.get("https://api.tickertick.com/feed", json={"stories": stories})
    table_env.put_item(Item={"PK": "STOCK#ACME", "SK": "LATEST", "symbol": "ACME", "company_name": "Acme Corp"})
    import json
    body = json.loads(api.get_stock_news("ACME")["body"])
    assert [a["title"] for a in body["articles"]] == ["Acme news"]


# ---------- audit_data_integrity: news checks ----------

def _latest(**extra):
    return {"symbol": "ACME", "tracking_status": "ACTIVE", "sentiment_score": 0.0, "sentiment_confidence": 0.0,
            "sentiment_scored_count": 0, "sentiment_as_of": TODAY, "sentiment_max_age_days": 14,
            "competition_as_of": TODAY, "risk_flags": [], **extra}


def _issues(latest, articles_item, today=date(2026, 11, 22)):
    return audit.audit_news([latest], {"ACME": articles_item}, today=today)


@pytest.mark.unit
def test_audit_clean_news_has_no_issues():
    item = {"last_updated": "2026-11-21T22:00:00+00:00", "articles": [{"title": "t", "published_at": ago(2)}]}
    assert _issues(_latest(), item) == []


@pytest.mark.regression
def test_audit_flags_article_older_than_window_at_write_time():
    item = {"last_updated": "2026-11-21T22:00:00+00:00", "articles": [{"title": "old", "published_at": ago(40)}]}
    msgs = [i["message"] for i in _issues(_latest(), item)]
    assert any("older than 14 days" in m for m in msgs)


@pytest.mark.unit
def test_audit_does_not_flag_an_article_that_aged_since_a_friday_write():
    item = {"last_updated": "2026-11-20T22:00:00+00:00",
            "articles": [{"title": "t", "published_at": "2026-11-07 10:00:00"}]}      # 13 days at write
    assert _issues(_latest(), item) == []


@pytest.mark.unit
def test_audit_flags_undated_article_and_stale_item():
    item = {"last_updated": "2026-11-10T22:00:00+00:00", "articles": [{"title": "t", "published_at": 0}]}
    msgs = [i["message"] for i in _issues(_latest(), item)]
    assert any("undated" in m for m in msgs) and any("ARTICLES last_updated stale" in m for m in msgs)


@pytest.mark.regression
def test_audit_flags_non_neutral_sentiment_with_nothing_scored_in_window():
    item = {"last_updated": "2026-11-21T22:00:00+00:00", "articles": []}
    issues = _issues(_latest(sentiment_score=0.7, sentiment_confidence=0.8), item)
    assert any(i["severity"] == "HIGH" and "no scored fresh article" in i["message"] for i in issues)


@pytest.mark.unit
def test_audit_flags_missing_or_old_sentiment_and_competition_as_of_and_old_flag_evidence():
    item = {"last_updated": "2026-11-21T22:00:00+00:00", "articles": []}
    latest = _latest(sentiment_as_of="2026-11-10", competition_as_of=None,
                     risk_flags=[{"flag": "lawsuit", "last_article_date": "2026-11-01"}])
    msgs = [i["message"] for i in _issues(latest, item)]
    assert any("sentiment_as_of" in m for m in msgs)
    assert any("competition_as_of" in m for m in msgs)
    assert any("risk flag lawsuit" in m for m in msgs)
