"""
Contract tests for Step 5/6, the news API fallback and the EDGAR annual fallback,
replaying recorded responses from tests/fixtures/contracts/ (data-input audit,
gaps 6, 15-18, 21, 22 and N4).

Recorded facts these tests pin:
- HLIO reported on 2026-11-05; on 2026-11-20 the 7-day trigger window no longer
  sees it, but the guidance penalty window is 30 days.
- FMP /news/stock with 3 symbols and limit=30 returned 30 rows, all INTU.
- TickerTick pages with `last=<last_id of the previous response>` (older stories, no overlap).
- EDGAR frame CY2025 holds INTU's fiscal year 2024-08-01..2025-07-31; INTU has no
  CY2026Q2 row (fiscal Q4 is not a 10-Q), so the 4-quarter sum fails and the
  annual fallback combines a 15-month-old year with later quarters.
"""
import io
import json
import os
import sys

import pytest
import requests_mock as _rm  # noqa: F401  (fixture provider)

from conftest import LAMBDAS_DIR, load_handler
from test_news_fetcher_budget import Clock, Ctx, _Resp, _stock, env  # noqa: F401  (env is a fixture)
from test_news_fetcher_budget import fh

CONTRACTS = os.path.join(os.path.dirname(__file__), "fixtures", "contracts")
HLIO_NAME = "Helios Technologies, Inc."
sa = load_handler("sentiment-analyzer")
api = load_handler("api")
sys.path.insert(0, os.path.join(LAMBDAS_DIR, "news-fetcher"))
import guidance as g  # noqa: E402
import news_select as ns  # noqa: E402


def _contract(name):
    return json.load(open(os.path.join(CONTRACTS, name)))


def _tt_articles(stories):
    from datetime import datetime, timezone
    return [{"title": s["title"], "description": s.get("description") or "", "source": s["site"],
             "url": s["url"],
             "published_at": datetime.fromtimestamp(s["time"] / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")}
            for s in stories]


def _install(env, pages, latency=1.0):
    """Fake TickerTick: returns pages[i] for the i-th request, empty after. Returns requested URLs."""
    urls = []

    def fake_urlopen(req, timeout=0):
        urls.append(req.full_url)
        env.clock.now += latency
        i = len(urls) - 1
        body = pages[i] if i < len(pages) else {"stories": [], "last_id": ""}
        return _Resp(json.dumps(body).encode())
    env.monkeypatch.setattr(fh.urllib.request, "urlopen", fake_urlopen)
    return urls


def _fmp(env, per_symbol):
    env.monkeypatch.setattr(fh, "fetch_news_batch",
                            lambda syms, key, articles_per_stock=6: {s: list(per_symbol.get(s, [])) for s in syms})
    env.monkeypatch.setattr(fh, "fetch_news_for_ticker", lambda sym, key, max_articles=10: [])


def _fmp_hlio():
    return fh._normalize_articles(_contract("fmp_news-stock_HLIO.json"), "HLIO")


# ---------- gap 6 / N4: guidance window 30 days, trigger window 7 ----------

@pytest.mark.regression
def test_windows_are_7_for_trigger_and_30_for_guidance():
    assert ns.EVENT_WINDOW_DAYS == 7
    assert ns.GUIDANCE_WINDOW_DAYS == 30


@pytest.mark.regression
def test_hlio_selected_for_guidance_on_2026_11_20(env):
    env.monkeypatch.setattr(fh, "new_york_date", lambda now=None: "2026-11-20")
    fmp = _fmp_hlio()
    assert ns.detect_earnings_event(fmp, "2026-11-20") is None            # 7-day trigger window: nothing
    _fmp(env, {"HLIO": fmp})
    urls = _install(env, [_contract("tickertick_feed_HLIO.json")])
    out = fh.handler({"passing_stocks": [_stock("HLIO", HLIO_NAME)]}, Ctx(env.clock))
    stock = out["stocks_with_news"][0]
    assert stock["earnings_event"]["event_date"] == "2026-11-05"
    assert stock["earnings_event"]["event_key"] == "HLIO:2026-11-05"
    assert len(urls) >= 1                                                  # pending 30-day event earns a call
    targets, _ = g.select_guidance_targets([stock])
    assert [t["symbol"] for t in targets] == ["HLIO"]


@pytest.mark.regression
def test_tickertick_articles_up_to_30_days_old_are_kept():
    assert fh.TT_MAX_AGE_DAYS == 30
    arts = _tt_articles(_contract("tickertick_feed_HLIO.json")["stories"])
    kept = fh._recent_company_articles(arts, "HLIO", HLIO_NAME, "2026-11-20")
    assert any("Releases Q4 2026 Earnings Guidance" in a["title"] for a in kept)


@pytest.mark.unit
def test_plan_orders_divergence_event7_pending30_then_under_covered():
    ev = {"event_date": "2026-11-18"}
    cands = [
        {"symbol": "UND", "fmp_count": 0},
        {"symbol": "PEND", "fmp_count": 9, "pending_event": {"event_date": "2026-11-05"}},
        {"symbol": "EV7", "fmp_count": 9, "earnings_event": ev},
        {"symbol": "DIV", "fmp_count": 9, "divergence": True},
        {"symbol": "DONE", "fmp_count": 9},                                # event already extracted: no call
    ]
    selected, deferred = ns.plan_tickertick_calls(cands, 45, "2026-11-20")
    assert selected == ["DIV", "EV7", "PEND", "UND"]
    assert ns.plan_tickertick_calls(cands, 2, "2026-11-20") == (["DIV", "EV7"], ["PEND", "UND"])


@pytest.mark.regression
def test_already_extracted_event_does_not_trigger_a_call(env):
    env.monkeypatch.setattr(fh, "new_york_date", lambda now=None: "2026-11-20")
    env.table.put_item(Item={"PK": "STOCK#HLIO", "SK": "LATEST", "symbol": "HLIO", "tracking_status": "ACTIVE",
                             "last_updated": "x", "company_name": HLIO_NAME,
                             "guidance_signal": {"event_key": "HLIO:2026-11-06", "event_date": "2026-11-06",
                                                 "input_chars": 5000, "extraction_count": 1}})
    _fmp(env, {"HLIO": _fmp_hlio()})
    urls = _install(env, [_contract("tickertick_feed_HLIO.json")])
    fh.handler({"passing_stocks": [_stock("HLIO", HLIO_NAME)]}, Ctx(env.clock))
    assert urls == []


# ---------- gap 15: FMP batch limit starvation ----------

def _batch_urlopen(env, rows, calls):
    def fake(req, timeout=0):
        calls.append(req.full_url)
        return _Resp(json.dumps(rows).encode())
    env.monkeypatch.setattr(fh.urllib.request, "urlopen", fake)


@pytest.mark.regression
def test_batch_hitting_the_limit_refetches_starved_symbols(env):
    rows = _contract("fmp_news-stock_batch-HLIO-INTU-YALA.json")          # limit=30 -> 30 rows, all INTU
    assert len(rows) == 30 and {r["symbol"] for r in rows} == {"INTU"}
    batch_calls, single = [], []
    _batch_urlopen(env, rows, batch_calls)
    env.monkeypatch.setattr(fh, "fetch_news_for_ticker",
                            lambda sym, key, max_articles=10: single.append(sym) or [
                                {"title": f"{sym} story", "ticker": sym}])
    out = fh.fetch_news_batch(["HLIO", "INTU", "YALA"], "k", articles_per_stock=10)
    assert sorted(single) == ["HLIO", "YALA"]
    assert len(out["INTU"]) == 30
    assert out["HLIO"] == [{"title": "HLIO story", "ticker": "HLIO"}]


@pytest.mark.regression
def test_batch_under_the_limit_is_not_refetched(env):
    rows = _contract("fmp_news-stock_batch-HLIO-INTU-YALA.json")[:12]
    calls, single = [], []
    _batch_urlopen(env, rows, calls)
    env.monkeypatch.setattr(fh, "fetch_news_for_ticker", lambda *a, **k: single.append(a) or [])
    out = fh.fetch_news_batch(["HLIO", "INTU", "YALA"], "k", articles_per_stock=10)
    assert single == [] and len(out["INTU"]) == 12


# ---------- gap 16: title-only earnings / analyst items ----------

def _title_only_feed():
    stories = _contract("tickertick_feed_HLIO.json")["stories"]
    guid = next(s for s in stories if "Releases Q4 2026 Earnings Guidance" in s["title"])
    base = {"site": "marketbeat.com", "time": guid["time"], "url": "http://x/", "tags": ["hlio"]}
    mk = lambda i, title: {**base, "id": str(i), "title": title, "description": ""}  # noqa: E731
    return {"stories": [
        {**guid, "description": ""},
        mk(2, "Helios Technologies (NYSE:HLIO) Price Target Cut to $65.00 by Analysts at Stifel Nicolaus"),
        mk(3, "Helios Technologies (NYSE:HLIO) shares gap up"),
        mk(4, "Helios Technologies (NYSE:HLIO) to Release Earnings on Wednesday"),
    ], "last_id": "1"}


@pytest.mark.regression
def test_title_only_earnings_and_analyst_items_are_kept(env):
    env.monkeypatch.setattr(fh, "new_york_date", lambda now=None: "2026-11-09")
    _fmp(env, {"HLIO": []})
    _install(env, [_title_only_feed()])
    out = fh.handler({"passing_stocks": [_stock("HLIO", HLIO_NAME)]}, Ctx(env.clock))
    titles = [a["title"] for a in out["stocks_with_news"][0]["articles"]]
    assert any("Releases Q4 2026 Earnings Guidance" in t for t in titles)
    assert any("Price Target Cut to $65.00" in t for t in titles)
    assert not any("shares gap up" in t for t in titles)
    assert not any("to Release Earnings" in t for t in titles)


@pytest.mark.regression
def test_sentiment_uses_title_as_text_when_description_is_empty(monkeypatch):
    seen = {}

    class Body:
        def read(self):
            return json.dumps({"content": [{"text": json.dumps(
                {"relevant": True, "sentiment": -0.2, "confidence": 0.3, "summary": "s", "risk_flags": []})}]}).encode()

    monkeypatch.setattr(sa.bedrock_client, "invoke_model",
                        lambda **kw: seen.update(body=json.loads(kw["body"])) or {"body": Body()})
    title = "Helios Technologies (NYSE:HLIO) Releases Q4 2026 Earnings Guidance"
    sa.analyze_article({"title": title, "description": "", "source": "marketbeat.com"}, "HLIO", HLIO_NAME, "m")
    assert "Article text: " + title in seen["body"]["messages"][0]["content"]


# ---------- gap 17: TickerTick paging ----------

@pytest.mark.regression
def test_paging_parameter_is_last_with_the_previous_last_id(env):
    p1, p2 = _contract("tickertick_feed_INTU.json"), _contract("tickertick_feed_INTU_page2.json")
    assert not ({s["id"] for s in p1["stories"]} & {s["id"] for s in p2["stories"]})
    assert max(s["time"] for s in p2["stories"]) <= min(s["time"] for s in p1["stories"])
    _fmp(env, {})
    env.monkeypatch.setattr(fh, "new_york_date", lambda now=None: "2026-11-20")
    urls = _install(env, [p1, p2])
    fh.handler({"passing_stocks": [_stock("INTU", "Intuit Inc.")]}, Ctx(env.clock))
    assert f"last={p1['last_id']}" in urls[1]
    assert f"last={p2['last_id']}" in urls[2]
    assert len(urls) == 3                                                   # first page + at most 2 extra


@pytest.mark.regression
def test_no_paging_when_the_page_reaches_back_beyond_two_days(env):
    feed = _contract("tickertick_feed_HLIO.json")                            # spans weeks
    _fmp(env, {})
    env.monkeypatch.setattr(fh, "new_york_date", lambda now=None: "2026-11-20")
    urls = _install(env, [feed])
    fh.handler({"passing_stocks": [_stock("HLIO", HLIO_NAME)]}, Ctx(env.clock))
    assert len(urls) == 1


@pytest.mark.regression
def test_extra_pages_count_toward_the_call_cap(env):
    p1, p2 = _contract("tickertick_feed_INTU.json"), _contract("tickertick_feed_INTU_page2.json")
    _fmp(env, {"INTU": [{"title": "Intuit Q1 results beat", "description": "x" * 80,
                         "published_at": "2026-11-19 10:00:00", "source": "s", "url": "", "ticker": "INTU"}]})
    env.monkeypatch.setattr(fh, "new_york_date", lambda now=None: "2026-11-20")
    env.monkeypatch.setattr(fh, "TT_MAX_CALLS", 3)
    urls = _install(env, [p1, p2])
    fh.handler({"passing_stocks": [_stock("INTU", "Intuit Inc."), _stock("AAA"), _stock("BBB")]}, Ctx(env.clock))
    assert len(urls) == 3
    assert all("tt:intu" in u for u in urls)


# ---------- gap 18: API fallback company filter ----------

@pytest.mark.regression
def test_api_fallback_drops_other_company_stories(dynamodb_table, monkeypatch, requests_mock):
    import boto3
    monkeypatch.setattr(api, "dynamodb", boto3.resource("dynamodb", region_name="us-east-2"))
    monkeypatch.setattr(api, "TABLE_NAME", "stock-screener-data")
    dynamodb_table.put_item(Item={"PK": "STOCK#HLIO", "SK": "LATEST", "symbol": "HLIO", "company_name": HLIO_NAME})
    feed = _contract("tickertick_feed_HLIO.json")
    requests_mock.get("https://api.tickertick.com/feed", json=feed)
    body = json.loads(api.get_stock_news("HLIO")["body"])
    titles = [a["title"] for a in body["articles"]]
    assert body["source"] == "tickertick_live"
    assert titles and not any("AMD" in t for t in titles)
    assert len(titles) < len(feed["stories"])


@pytest.mark.unit
def test_news_select_and_news_text_vendored_identically():
    for name in ("news_select.py", "news_text.py"):
        ref = open(os.path.join(LAMBDAS_DIR, "shared", name), "rb").read()
        lams = ("news-fetcher", "api") if name == "news_select.py" else ("news-fetcher", "api", "sentiment-analyzer", "score-calculator")
        for lam in lams:
            assert open(os.path.join(LAMBDAS_DIR, lam, name), "rb").read() == ref, (name, lam)


# ---------- gap 22: competition clamp ----------

def _compete(monkeypatch, value):
    class Body:
        def read(self):
            return json.dumps({"content": [{"text": json.dumps(
                {"competition_score": value, "ai_threat": "low", "reasoning": "r"})}]}).encode()
    monkeypatch.setattr(sa.bedrock_client, "invoke_model", lambda **kw: {"body": Body()})
    return sa.assess_competition({"symbol": "X", "hhi_score": 3}, [], "m")["competition_score"]


@pytest.mark.regression
@pytest.mark.parametrize("raw,expected", [(7, 5), (0, 1), (-3, 1), (4, 4), ("x", 3), (None, 3), (True, 3)])
def test_competition_score_is_clamped_to_1_5(monkeypatch, raw, expected):
    assert _compete(monkeypatch, raw) == expected


# ---------- guidance reply contract ----------

@pytest.mark.unit
def test_parse_guidance_response_accepts_the_recorded_reply():
    rec = _contract("bedrock_sentiment-and-guidance_HLIO.json")["guidance_output"]
    parsed = g.parse_guidance_response(json.dumps(rec))
    assert parsed is not None
    assert parsed["verdict"] == "negative" and parsed["guidance_vs_consensus"] == "below"
    assert parsed["margin_outlook"] == "down" and parsed["one_time_or_pull_forward_flag"] is True
    assert [a["firm"] for a in parsed["analyst_actions"]] == ["JPMorgan Chase & Co.", "Stifel Nicolaus"]


# ---------- gap 21: EDGAR annual fallback validated by row end dates ----------

INTU, HELIOS, ISRG = 896878, 1024795, 1035267


def _edgar_provider(monkeypatch):
    sys.path.insert(0, os.path.join(LAMBDAS_DIR, "fundamentals-fetcher"))
    from providers import edgar_provider
    prov = edgar_provider.EdgarProvider.__new__(edgar_provider.EdgarProvider)
    prov._frame_ends = {}
    prov._latest_ends = {}
    prov._latest_quarter = "CY2026Q3"
    return prov


def _frame(name):
    f = _contract(f"edgar_frames_NetIncomeLoss_{name}_HLIO-INTU.json")
    return {"data": f["rows"]}


@pytest.mark.regression
def test_stale_annual_row_is_rejected_by_its_end_date(monkeypatch, requests_mock):
    prov = _edgar_provider(monkeypatch)
    base = prov.EDGAR_BASE_URL
    requests_mock.get(f"{base}/us-gaap/NetIncomeLoss/USD/CY2026Q3.json", json=_frame("CY2026Q3"))
    requests_mock.get(f"{base}/us-gaap/NetIncomeLoss/USD/CY2025.json", json=_frame("CY2025"))
    quarter = prov._fetch_frame("NetIncomeLoss", "USD", False, quarter="CY2026Q3")
    assert INTU in quarter
    annual = prov._fetch_frame("NetIncomeLoss", "USD", False, quarter="CY2025", max_gap_days=prov.ANNUAL_MAX_GAP_DAYS)
    assert INTU not in annual                                  # FY ended 2025-07-31, latest quarter ends 2026-10-31
    assert annual[ISRG] == 2856000000                           # calendar year: kept
    assert annual[HELIOS] == 48400000                           # 52/53-week year ending 2026-01-03: kept
    unchecked = prov._fetch_frame("NetIncomeLoss", "USD", False, quarter="CY2025")
    assert INTU in unchecked                                    # old behaviour accepted it


@pytest.mark.regression
def test_prior_annual_must_end_about_a_year_before(monkeypatch, requests_mock):
    prov = _edgar_provider(monkeypatch)
    base = prov.EDGAR_BASE_URL
    requests_mock.get(f"{base}/us-gaap/NetIncomeLoss/USD/CY2026Q3.json", json=_frame("CY2026Q3"))
    prior = {"data": [{"cik": INTU, "start": "2023-08-01", "end": "2024-07-31", "val": 2963000000},
                      {"cik": ISRG, "start": "2024-01-01", "end": "2024-12-31", "val": 1}]}
    requests_mock.get(f"{base}/us-gaap/NetIncomeLoss/USD/CY2024.json", json=prior)
    prov._fetch_frame("NetIncomeLoss", "USD", False, quarter="CY2026Q3")
    out = prov._fetch_frame("NetIncomeLoss", "USD", False, quarter="CY2024", max_gap_days=prov.PRIOR_ANNUAL_MAX_GAP_DAYS)
    assert INTU not in out and ISRG in out
