"""
Handler-level tests for Step 5 (news-fetcher): TickerTick selection, call budget,
pacing, dedupe, UTC timestamps. HTTP, SSM and time are faked; DynamoDB is moto.

Regression: HLIO fell ~26% after earnings but TickerTick (the only source with
the guidance and price-target cuts) was queried only when FMP returned fewer
than 4 articles, and with n=6 the newest six stories were wrong-company noise.
"""
import io
import json
import os
import sys
import time as real_time
import types
from datetime import datetime, timedelta, timezone
import pytest
from conftest import load_handler

fh = load_handler("news-fetcher")
FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "hlio")
HLIO_NAME = "Helios Technologies, Inc."
FROZEN_NOW = datetime(2026, 11, 9, 22, 0, tzinfo=timezone.utc)


def _fixture(name):
    return json.load(open(os.path.join(FIXTURES, name)))


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Clock:
    """Fake monotonic clock; sleep advances it, calls advance it by `latency`."""
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []
        self.call_starts = []

    def monotonic(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s


class Ctx:
    def __init__(self, clock, total_ms=900_000):
        self.clock, self.total_ms, self.t0 = clock, total_ms, clock.now

    def get_remaining_time_in_millis(self):
        return self.total_ms - (self.clock.now - self.t0) * 1000


@pytest.fixture
def env(dynamodb_table, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(fh, "time", types.SimpleNamespace(monotonic=clock.monotonic, sleep=clock.sleep))
    monkeypatch.setitem(sys.modules, "pipeline_io", types.SimpleNamespace(
        read_pipeline_input=lambda e: e, write_pipeline_output=lambda r, step_name: r))
    monkeypatch.setattr(fh, "get_fmp_key", lambda: "k")
    monkeypatch.setattr(fh, "new_york_date", lambda now=None: "2026-11-09")
    monkeypatch.setattr(fh, "_now_utc", lambda: FROZEN_NOW)
    monkeypatch.delenv("RAW_DATA_BUCKET", raising=False)
    monkeypatch.setattr(fh, "_sec_get", lambda url: None)        # no SEC network calls in tests
    return types.SimpleNamespace(clock=clock, table=dynamodb_table, monkeypatch=monkeypatch)


def _stock(sym, name="Acme Corp"):
    return {"symbol": sym, "company_name": name, "average_volume": 500_000, "analyst_recommendation": 2.0}


def _install_http(env, tt_stories=None, latency=1.5):
    """Fake TickerTick over urlopen. Returns the list of requested URLs."""
    urls = []

    def fake_urlopen(req, timeout=0):
        urls.append(req.full_url)
        env.clock.call_starts.append(env.clock.now)
        env.clock.now += latency
        return _Resp(json.dumps({"stories": tt_stories or []}).encode())

    env.monkeypatch.setattr(fh.urllib.request, "urlopen", fake_urlopen)
    return urls


def _fmp(env, per_symbol):
    """per_symbol: {sym: [article, ...]} returned by the FMP batch call."""
    env.monkeypatch.setattr(fh, "fetch_news_batch",
                            lambda syms, key, articles_per_stock=6: {s: list(per_symbol.get(s, [])) for s in syms})
    env.monkeypatch.setattr(fh, "fetch_news_for_ticker", lambda sym, key, max_articles=10: [])


def _fmp_filler(n, day="2026-11-01"):
    return [{"title": f"Filler story {i}", "description": "x" * 100, "published_at": f"{day} 10:00:00",
             "source": "s", "url": "", "ticker": ""} for i in range(n)]


def _run(env, stocks, with_ctx=True):
    ctx = Ctx(env.clock) if with_ctx else None
    return fh.handler({"passing_stocks": stocks}, ctx)


# ---------- HLIO end to end ----------

@pytest.mark.regression
def test_hlio_after_earnings_gets_tickertick_even_with_enough_fmp_articles(env):
    fmp = _fixture("hlio_fmp_step5.json")
    assert len(fmp) >= 4                                   # old rule: no TickerTick call
    _fmp(env, {"HLIO": fmp})
    urls = _install_http(env, _fixture("hlio_tickertick_n100.json"))

    out = _run(env, [_stock("HLIO", HLIO_NAME)])
    stock = out["stocks_with_news"][0]
    titles = [a["title"] for a in stock["articles"]]

    assert len(urls) == 1 and "q=tt:hlio" in urls[0]
    assert "n=50" in urls[0]                               # n=6 never reached the earnings items
    assert stock["earnings_event"] == {
        "event_date": "2026-11-05", "event_key": "HLIO:2026-11-05",
        "evidence_titles": stock["earnings_event"]["evidence_titles"]}
    assert len(stock["articles"]) <= fh.MAX_ARTICLES_PER_STOCK
    assert any("Releases Q4 2026 Earnings Guidance" in t for t in titles)
    assert any("Price Target Cut to $65.00 by Analysts at Stifel" in t for t in titles)
    for noise in ("Sanmina", "AMD Stocks", "Titan"):
        assert not any(noise in t for t in titles)


@pytest.mark.regression
def test_transcript_triplicate_keeps_the_9999_char_copy(env):
    release = [a for a in _fixture("hlio_fmp_step5.json") if "Third Quarter 2026 Results" in a["title"]]
    _fmp(env, {"HLIO": release + _fmp_filler(5)})              # one earnings title triggers the call
    _install_http(env, _fixture("hlio_tickertick_n100.json"))
    out = _run(env, [_stock("HLIO", HLIO_NAME)])
    transcripts = [a for a in out["stocks_with_news"][0]["articles"]
                   if a["title"] == "Helios (HLIO) Q3 2026 Earnings Call Transcript"]
    assert [len(a["description"]) for a in transcripts] == [9999]


@pytest.mark.unit
def test_fmp_only_duplicate_titles_are_removed(env):
    dup = {"title": "Acme Corp Q3 call", "description": "short", "published_at": "2026-11-05 10:00:00",
           "source": "a", "url": "", "ticker": ""}
    dup2 = {**dup, "description": "a much longer description of the same piece", "source": "b"}
    _fmp(env, {"ACME": [dup, dup2] + _fmp_filler(4)})
    _install_http(env)
    out = _run(env, [_stock("ACME")])
    same = [a for a in out["stocks_with_news"][0]["articles"] if a["title"] == "Acme Corp Q3 call"]
    assert len(same) == 1 and same[0]["source"] == "b"


@pytest.mark.regression
def test_tickertick_timestamps_are_utc_regardless_of_tz(monkeypatch):
    story = {"title": "t", "description": "d", "url": "u", "site": "s", "time": 1794302466000}
    monkeypatch.setattr(fh.urllib.request, "urlopen",
                        lambda req, timeout=0: _Resp(json.dumps({"stories": [story]}).encode()))
    results = set()
    old_tz = os.environ.get("TZ")
    try:
        for tz in ("UTC", "Asia/Tokyo", "America/Los_Angeles"):
            os.environ["TZ"] = tz
            real_time.tzset()
            results.add(fh.fetch_tickertick_page("ACME")[0][0]["published_at"])
    finally:
        if old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old_tz
        real_time.tzset()
    assert results == {"2026-11-10 09:21:06"}


# ---------- investability gate (N3) ----------
@pytest.mark.regression
def test_passer_without_analyst_rating_is_excluded_but_tracked_stock_flows(env, monkeypatch):
    """N3: grades now yield None when no firm graded in 365 days; such a passer is gated out of
    Step 5, while a tracked (ACTIVE) stock with the same None still gets its news refresh."""
    monkeypatch.setenv("DATA_TABLE_NAME", "stock-screener-data")
    env.table.put_item(Item={"PK": "STOCK#TRK", "SK": "LATEST", "symbol": "TRK", "company_name": "Tracked Co",
                             "tracking_status": "ACTIVE", "last_updated": "2026-11-19T00:00:00+00:00",
                             "analyst_recommendation": None})
    _fmp(env, {})
    _install_http(env)
    none_rating = {**_stock("NOAN"), "analyst_recommendation": None}
    out = _run(env, [none_rating, _stock("RATED")])
    symbols = {s["symbol"] for s in out["stocks_with_news"]}
    assert symbols == {"RATED", "TRK"}


# ---------- budget ----------

def _many(n):
    return [_stock(f"S{i:03d}") for i in range(n)]


@pytest.mark.unit
def test_call_count_never_exceeds_cap(env):
    _fmp(env, {})                                           # every stock under-covered
    urls = _install_http(env)
    _run(env, _many(70))
    assert len(urls) == fh.TT_MAX_CALLS


@pytest.mark.unit
def test_pacing_is_start_to_start(env):
    _fmp(env, {})
    _install_http(env, latency=1.5)
    _run(env, _many(4))
    starts = env.clock.call_starts
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert len(gaps) == 3
    assert all(abs(g - fh.TT_PACE_SECONDS) < 1e-6 for g in gaps)       # not 6.5 + latency
    assert all(abs(s - (fh.TT_PACE_SECONDS - 1.5)) < 1e-6 for s in env.clock.sleeps if s > 3)


@pytest.mark.unit
def test_phase_budget_stops_the_loop(env):
    _fmp(env, {})
    urls = _install_http(env, latency=15.0)                 # every call times out
    _run(env, _many(70))
    # 15 s per call (no wait needed since latency > pace) => budget hit at 420 s
    assert len(urls) == int(fh.TT_PHASE_BUDGET_S // 15)
    starts = env.clock.call_starts
    assert starts[-1] - starts[0] <= fh.TT_PHASE_BUDGET_S


@pytest.mark.unit
def test_low_remaining_time_skips_tickertick_entirely(env):
    _fmp(env, {})
    urls = _install_http(env)
    out = fh.handler({"passing_stocks": _many(5)}, Ctx(env.clock, total_ms=fh.TT_MIN_REMAINING_MS - 1))
    assert urls == []
    assert len(out["stocks_with_news"]) == 5                # FMP output still produced


@pytest.mark.unit
def test_no_context_does_not_crash(env):
    _fmp(env, {})
    _install_http(env)
    assert len(_run(env, _many(2), with_ctx=False)["stocks_with_news"]) == 2


@pytest.mark.unit
def test_well_covered_stock_without_event_or_divergence_is_not_queried(env):
    _fmp(env, {"ACME": _fmp_filler(6)})
    urls = _install_http(env)
    out = _run(env, [_stock("ACME")])
    assert urls == []
    assert "earnings_event" not in out["stocks_with_news"][0]


@pytest.mark.integration
def test_divergence_flag_from_latest_triggers_call_and_is_passed_on(env):
    from decimal import Decimal
    env.table.put_item(Item={
        "PK": "STOCK#ACME", "SK": "LATEST", "symbol": "ACME", "tracking_status": "ACTIVE",
        "last_updated": "2026-11-08T00:00:00Z", "company_name": "Acme Corp",
        "news_price_divergence": {"flag": True, "tier": "strong", "return_3d": Decimal("-0.307")},
    })
    _fmp(env, {"ACME": _fmp_filler(6)})
    urls = _install_http(env)
    out = _run(env, [])
    assert len(urls) == 1
    div = out["stocks_with_news"][0]["news_price_divergence"]
    assert div["tier"] == "strong" and div["return_3d"] == pytest.approx(-0.307)
    json.dumps(out)                                         # no Decimals left in the pipeline payload


@pytest.mark.unit
def test_load_latest_signals_reads_flag_and_prior_event(env):
    env.table.put_item(Item={"PK": "STOCK#AAA", "SK": "LATEST", "guidance_signal": {"event_date": "2026-11-05"}})
    env.table.put_item(Item={"PK": "STOCK#BBB", "SK": "LATEST"})
    got = fh.load_latest_signals(env.table, ["AAA", "BBB", "CCC"])
    assert got["AAA"] == {"news_price_divergence": None, "prior_event_date": "2026-11-05",
                          "prior_guidance": {"event_date": "2026-11-05"}}
    assert got["BBB"] == {"news_price_divergence": None, "prior_event_date": None, "prior_guidance": None}
    assert got["CCC"] == {"news_price_divergence": None, "prior_event_date": None, "prior_guidance": None}


@pytest.mark.integration
def test_prior_guidance_identity_is_read_and_passed_to_step_6(env):
    from decimal import Decimal
    env.table.put_item(Item={
        "PK": "STOCK#ACME", "SK": "LATEST", "symbol": "ACME", "tracking_status": "ACTIVE",
        "last_updated": "2026-11-08T00:00:00Z", "company_name": "Acme Corp",
        "guidance_signal": {"event_key": "ACME:2026-11-05", "event_date": "2026-11-05",
                            "input_chars": Decimal("4321"), "extraction_count": Decimal("1"),
                            "verdict": "negative", "analyst_actions": [{"firm": "x"}]}})
    _fmp(env, {"ACME": _fmp_filler(6)})
    _install_http(env)
    out = _run(env, [])
    prior = out["stocks_with_news"][0]["prior_guidance"]
    assert prior == {"event_key": "ACME:2026-11-05", "event_date": "2026-11-05",
                     "input_chars": 4321, "extraction_count": 1}      # identity only, ints stay ints
    json.dumps(out)


# ---------- freshness (round 3 C): a real published_at filter before sentiment ----------

def _aged(title, days, desc="d" * 100, published=None):
    when = (FROZEN_NOW - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    return {"title": title, "description": desc, "published_at": when if published is None else published,
            "source": "s", "url": "", "ticker": ""}


def _tt_story(title, days, desc="Acme Corp stock news " + "d" * 80):
    ts = int((FROZEN_NOW - timedelta(days=days)).timestamp() * 1000)
    return {"title": title, "description": desc, "url": "u", "site": "s", "time": ts}


@pytest.mark.regression
def test_fmp_and_tickertick_stale_and_undated_articles_never_reach_sentiment(env):
    """lookback_hours: 168 was only a label: a 92-day-old FMP story and a 20-day-old TickerTick story passed."""
    _fmp(env, {"ACME": [_aged("Acme fresh fmp", 2), _aged("Acme old fmp 92d", 92),
                        _aged("Acme undated fmp", 0, published="")]})
    _install_http(env, [_tt_story("Acme Corp fresh tt", 3), _tt_story("Acme Corp stale tt", 20),
                        _tt_story("Acme Corp edge tt", 14)])
    out = _run(env, [_stock("ACME")])
    stock = out["stocks_with_news"][0]
    assert {a["title"] for a in stock["articles"]} == {"Acme fresh fmp", "Acme Corp fresh tt", "Acme Corp edge tt"}
    assert stock["article_count"] == 3
    assert stock["articles_dropped_stale"] == 2 and stock["articles_dropped_undated"] == 1
    assert stock["news_as_of"] == FROZEN_NOW.isoformat()
    assert stock["newest_article_at"] == (FROZEN_NOW - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")


@pytest.mark.unit
def test_metadata_states_real_window_instead_of_lookback_label(env):
    _fmp(env, {"ACME": [_aged("Acme fresh", 1), _aged("Acme old", 50)]})
    _install_http(env)
    meta = _run(env, [_stock("ACME")])["metadata"]
    assert "lookback_hours" not in meta
    assert meta["max_age_days"] == 14 and meta["evidence_max_age_days"] == 30
    assert meta["news_as_of"] == FROZEN_NOW.isoformat() and meta["articles_dropped_stale"] == 1


@pytest.mark.regression
def test_old_earnings_text_stays_for_guidance_only_when_it_is_event_evidence(env):
    """An event 20 days ago is still inside the 30-day guidance window: its transcript is kept
    for the extraction but flagged evidence_only so it is neither scored nor stored."""
    _fmp(env, {"ACME": [_aged("Acme Q3 2026 Earnings Call Transcript", 20, desc="t" * 3000),
                        _aged("Acme opens new plant", 20), _aged("Acme fresh note", 1)]})
    _install_http(env)
    stock = _run(env, [_stock("ACME")])["stocks_with_news"][0]
    by_title = {a["title"]: a for a in stock["articles"]}
    assert by_title["Acme Q3 2026 Earnings Call Transcript"]["evidence_only"] is True
    assert "Acme opens new plant" not in by_title
    assert "evidence_only" not in by_title["Acme fresh note"]
    assert stock["earnings_event"]["event_date"] == "2026-10-20"


@pytest.mark.unit
def test_stock_with_no_fresh_article_is_still_emitted_with_empty_articles(env):
    _fmp(env, {"ACME": [_aged("Acme old", 60)]})
    _install_http(env)
    stock = _run(env, [_stock("ACME")])["stocks_with_news"][0]
    assert stock["articles"] == [] and stock["article_count"] == 0
    assert stock["newest_article_at"] is None


@pytest.mark.regression
def test_stale_fmp_articles_do_not_count_as_coverage_for_the_tickertick_call(env):
    """Six FMP articles that are all 30+ days old used to make the stock look well covered (>= 4), so
    TickerTick was never asked and the stock ended with no fresh news at all."""
    _fmp(env, {"ACME": [_aged(f"Acme stale {i}", 30 + i) for i in range(6)]})
    urls = _install_http(env, [_tt_story("Acme Corp fresh tt", 1)])
    stock = _run(env, [_stock("ACME")])["stocks_with_news"][0]
    assert len(urls) == 1
    assert [a["title"] for a in stock["articles"]] == ["Acme Corp fresh tt"]


# ---------- SEC earnings release + pre-release consensus (2026-12-01) ----------
SEC_DIR = os.path.join(os.path.dirname(__file__), "fixtures", "sec")


def _sec_files():
    import sec_release as sr
    read = lambda name: open(os.path.join(SEC_DIR, name), encoding="utf-8").read()
    return {
        sr.TICKERS_URL: json.dumps({"0": {"cik_str": 1024795, "ticker": "HLIO", "title": HLIO_NAME}}),
        sr.SUBMISSIONS_URL.format(cik=1024795): read("hlio_submissions.json"),
        sr.INDEX_URL.format(cik=1024795, acc_nodash="000119312526450071", acc="0001193125-26-450071"):
            read("hlio_8k_2026-11-05_index.htm"),
        "https://www.sec.gov/Archives/edgar/data/1024795/000119312526450071/hlio-ex99_1.htm":
            read("hlio_8k_2026-11-05_ex99_1.htm"),
    }


def _put_snapshot(table, day, eps):
    from decimal import Decimal
    table.put_item(Item={"PK": "STOCK#HLIO", "SK": f"SCORE#{day}", "estimates": {
        "eps_fy1": Decimal(str(eps)), "eps_fy1_period_end": "2027-01-03", "revenue_fy1": Decimal("910000000"),
        "eps_fy1_analysts": Decimal("4")}})


@pytest.mark.regression
def test_hlio_event_gets_its_sec_release_and_the_consensus_recorded_before_it(env):
    _put_snapshot(env.table, "2026-11-03", 3.10)
    _put_snapshot(env.table, "2026-11-04", 3.20)
    _put_snapshot(env.table, "2026-11-05", 3.05)            # event day: may already reflect the release
    files = _sec_files()
    env.monkeypatch.setattr(fh, "_sec_get", files.get)
    env.monkeypatch.setenv("DATA_TABLE_NAME", env.table.name)
    _fmp(env, {"HLIO": _fixture("hlio_fmp_step5.json")})
    _install_http(env, _fixture("hlio_tickertick_n100.json"))
    stock = _run(env, [_stock("HLIO", HLIO_NAME)])["stocks_with_news"][0]
    release = stock["earnings_release"]
    assert release["accession"] == "0001193125-26-450071" and "$895 to $902 million" in release["text"]
    assert stock["consensus_before"]["as_of"] == "2026-11-04" and stock["consensus_before"]["eps_fy1"] == 3.2


@pytest.mark.unit
def test_no_release_is_fetched_for_an_event_extracted_twice(env):
    calls = []
    signals = {"HLIO": {"prior_guidance": {"event_key": "HLIO:2026-11-05", "extraction_count": 2}}}
    out = fh.load_release_inputs(None, {"HLIO": {"event_date": "2026-11-05"}}, signals,
                                 get=lambda url: calls.append(url))
    assert out == {} and calls == []


@pytest.mark.unit
def test_release_fetch_failures_leave_the_stock_without_a_release(env):
    out = fh.load_release_inputs(None, {"HLIO": {"event_date": "2026-11-05"}}, {}, get=lambda url: None)
    assert out == {}


@pytest.mark.regression
def test_a_signal_stored_with_numbers_as_strings_does_not_stop_step5(env):
    """2026-12-01 17:00 ET run: 10 LATEST guidance signals held extraction_count "1" (a repair script
    serialized Decimals as strings); load_release_inputs compared it with 2 and Step 5 failed."""
    env.table.put_item(Item={"PK": "STOCK#EEFT", "SK": "LATEST", "symbol": "EEFT", "guidance_signal": {
        "event_key": "EEFT:2026-11-05", "event_date": "2026-11-05", "extraction_count": "1",
        "input_chars": "6718", "confidence": "0.75"}})
    prior = fh.load_latest_signals(env.table, ["EEFT"])["EEFT"]["prior_guidance"]
    assert prior["extraction_count"] == 1 and prior["input_chars"] == 6718
    calls = []
    fh.load_release_inputs(None, {"EEFT": {"event_date": "2026-11-05"}}, {"EEFT": {"prior_guidance": prior}},
                           get=lambda url: calls.append(url))
    assert calls == [fh.sec_release.TICKERS_URL]            # extracted once: the release is still fetched
