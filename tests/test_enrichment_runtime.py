"""
Step 3 runtime (gap 13) and tracked-stock refresh (N1).

FMP is simulated at the HTTP layer (urllib.request.urlopen) with a virtual clock
that is local to each worker thread: a call costs 0.42 s of virtual latency (the
measured sequential average) and the rate limiter's sleep advances the same
virtual clock. Nothing waits in real time.
"""
import io
import json
import threading
import time

import pytest

from conftest import load_handler

enrichment = load_handler("enrichment")

LATENCY = 0.42


class _Sim:
    def __init__(self, small_cap=()):
        self.local = threading.local()
        self.lock = threading.Lock()
        self.calls = []            # (virtual_time, path, symbol)
        self.small_cap = set(small_cap)

    def now(self):
        return getattr(self.local, "t", 0.0)

    def sleep(self, d):
        self.local.t = self.now() + d

    def urlopen(self, req, timeout=None):
        url = req.full_url
        path = url.split("/stable/")[1].split("?")[0]
        symbol = url.split("symbol=")[1].split("&")[0]
        with self.lock:
            self.calls.append((self.now(), path, symbol))
        self.local.t = self.now() + LATENCY
        time.sleep(0.0003)   # real yield so the worker threads interleave like real I/O waits
        if path == "profile":
            mcap = 1e8 if symbol in self.small_cap else 2e9
            body = [{"companyName": symbol + " Inc", "price": 50.0, "marketCap": mcap,
                     "description": "d", "sector": "Tech", "industry": "Software"}]
        elif path == "ratios-ttm":
            body = [{"freeCashFlowPerShareTTM": 5.0, "revenuePerShareTTM": 20.0}]
        elif path == "financial-growth":
            body = [{"date": "2025-12-31", "epsgrowth": 0.1, "revenueGrowth": 0.05}]
        else:
            body = []

        class _Resp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False
        return _Resp(json.dumps(body).encode())

    def per_symbol(self, symbol):
        return [c for c in self.calls if c[2] == symbol]


@pytest.fixture
def sim(monkeypatch):
    s = _Sim()
    monkeypatch.setattr(enrichment.urllib.request, "urlopen", s.urlopen)
    monkeypatch.setattr(enrichment, "_RATE_LIMITER",
                        enrichment.RateLimiter(4, clock=s.now, sleep=s.sleep))
    monkeypatch.setattr(enrichment, "_now", s.now)
    return s


def _stock(symbol):
    return {"symbol": symbol, "price": 40.0, "eps": 2.0, "company_name": symbol,
            "eps_growth_yoy": 0.1, "revenue_growth_yoy": 0.05}


def _run(cands, tracked, **kw):
    return enrichment.run_fmp_enrichment(cands, tracked, "K", "2026-11-20", **kw)


def test_350_candidates_plus_100_tracked_finish_under_800s_at_4_per_second(sim):
    cands = [_stock(f"C{i}") for i in range(350)]
    tracked = [_stock(f"T{i}") for i in range(100)]
    res = _run(cands, tracked)
    assert res["enriched"] == 350 and res["tracked_refreshed"] == 100
    assert res["deferred"] == []
    assert res["fmp_calls"] == len(sim.calls) == 450 * 6
    # simulated wall time = the latest any worker finished
    finish = max(t for t, _, _ in sim.calls) + LATENCY
    assert finish < 800, finish
    times = sorted(t for t, _, _ in sim.calls)
    for i in range(len(times) - 4):
        assert times[i + 4] - times[i] >= 1.0 - 1e-9, "more than 4 requests inside one second"


def test_market_cap_excluded_stock_costs_exactly_one_call(sim):
    sim.small_cap.add("SMALL")
    cands = [_stock("SMALL"), _stock("BIG")]
    res = _run(cands, [])
    assert len(sim.per_symbol("SMALL")) == 1 and sim.per_symbol("SMALL")[0][1] == "profile"
    assert len(sim.per_symbol("BIG")) == 6
    assert cands[0]["_fmp_excluded"] is True and "_fmp_excluded" not in cands[1]
    assert res["enriched"] == 1


def test_profile_is_the_first_call_for_every_stock(sim):
    _run([_stock(f"C{i}") for i in range(10)], [])
    for i in range(10):
        assert sim.per_symbol(f"C{i}")[0][1] == "profile"


def test_budget_defers_not_drops_candidates(sim, monkeypatch):
    monkeypatch.setattr(enrichment, "CANDIDATE_BUDGET_S", 15)
    cands = [_stock(f"C{i}") for i in range(40)]
    res = _run(cands, [])
    assert res["deferred"], "budget should have been hit"
    processed = {c[2] for c in sim.calls}
    assert set(res["deferred"]).isdisjoint(processed)
    assert res["enriched"] + len(res["deferred"]) == 40
    # deferred stocks are not silently dropped from the output list
    assert all(not s.get("_fmp_excluded") for s in cands)
    assert all(s["symbol"] in res["deferred"] for s in cands if "screen_price" not in s)


def test_tracked_refresh_runs_after_candidates_and_stops_at_its_budget(sim, monkeypatch):
    monkeypatch.setattr(enrichment, "TRACKED_BUDGET_S", 75)
    cands = [_stock(f"C{i}") for i in range(40)]
    tracked = [_stock(f"T{i}") for i in range(100)]
    res = _run(cands, tracked)
    assert res["enriched"] == 40
    assert 0 < res["tracked_refreshed"] < 100 and res["deferred"]
    assert all(s.startswith("T") for s in res["deferred"])
    assert res["tracked_refreshed"] + len(res["deferred"]) == 100
    last_cand = max(t for t, _, s in sim.calls if s.startswith("C"))
    first_tracked = min(t for t, _, s in sim.calls if s.startswith("T"))
    assert first_tracked >= last_cand - 10  # queue order: candidates are served first
    assert max(t for t, _, s in sim.calls if s.startswith("T")) < 75 + 10


def test_tracked_stock_below_market_cap_floor_is_still_refreshed(sim):
    sim.small_cap.add("T0")
    tracked = [_stock("T0")]
    res = _run([], tracked)
    assert res["tracked_refreshed"] == 1
    assert len(sim.per_symbol("T0")) == 6 and tracked[0].get("screen_price") == 50.0


def test_rate_limiter_spaces_requests():
    t = {"now": 0.0}
    sleeps = []
    lim = enrichment.RateLimiter(4, clock=lambda: t["now"], sleep=lambda d: (sleeps.append(d), t.__setitem__("now", t["now"] + d)))
    for _ in range(9):
        lim.acquire()
    assert t["now"] == pytest.approx(2.0)   # 9 requests: first free, 8 more at 0.25 s


# ---------- N1: tracked non-candidates persisted to LATEST ----------
@pytest.fixture
def table(aws_env, monkeypatch):
    import boto3
    from moto import mock_aws
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-2")
        t = ddb.create_table(
            TableName="stock-screener-data",
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"}, {"AttributeName": "SK", "AttributeType": "S"},
                {"AttributeName": "tracking_status", "AttributeType": "S"},
                {"AttributeName": "last_updated", "AttributeType": "S"}],
            GlobalSecondaryIndexes=[{
                "IndexName": "tracking-status-index",
                "KeySchema": [{"AttributeName": "tracking_status", "KeyType": "HASH"},
                              {"AttributeName": "last_updated", "KeyType": "RANGE"}],
                "Projection": {"ProjectionType": "ALL"}}],
            BillingMode="PAY_PER_REQUEST")
        monkeypatch.setenv("DATA_TABLE_NAME", "stock-screener-data")
        yield t


def _latest(table, symbol, status, **extra):
    item = {"PK": f"STOCK#{symbol}", "SK": "LATEST", "symbol": symbol, "tracking_status": status,
            "last_updated": "2026-11-19T22:00:00Z", "company_name": symbol + " Inc",
            "eps_ttm": 2, "pe_ratio": 99, "analyst_recommendation": 4}
    item.update(extra)
    table.put_item(Item=item)


def test_load_tracked_symbols_returns_active_grace_and_manual(table):
    _latest(table, "AAA", "ACTIVE")
    _latest(table, "BBB", "GRACE")
    _latest(table, "CCC", "MANUAL")
    got = {s["symbol"]: s for s in enrichment.load_tracked_symbols(table)}
    assert set(got) == {"AAA", "BBB", "CCC"}
    assert got["AAA"]["company_name"] == "AAA Inc"
    assert got["CCC"]["tracking_status"] == "MANUAL"


def test_tracked_non_candidate_gets_enrichment_fields_in_latest(table, sim):
    _latest(table, "AAA", "ACTIVE")
    tracked = [dict(_stock("AAA"))]
    _run([], tracked)
    item = table.get_item(Key={"PK": "STOCK#AAA", "SK": "LATEST"})["Item"]
    assert item["screen_price"] == 50
    assert item["screen_price_source"] == "fmp_profile"
    assert item["pe_ratio"] == 25            # 50 / eps 2.0, EDGAR basis; stale 99 replaced
    assert item["fcf_per_share_fmp"] == 5
    assert item["shares_implied"] > 0
    assert "analyst_recommendation" not in item or item["analyst_recommendation"] is None


def test_failed_calls_do_not_erase_stored_enrichment_fields(table, sim, monkeypatch):
    _latest(table, "AAA", "ACTIVE", fcf_per_share_fmp=7)
    real = sim.urlopen

    def failing(req, timeout=None):
        if "ratios-ttm" in req.full_url:
            raise OSError("boom")
        return real(req, timeout)
    monkeypatch.setattr(enrichment.urllib.request, "urlopen", failing)
    monkeypatch.setattr(enrichment.time, "sleep", lambda d: None)
    _run([], [dict(_stock("AAA"))])
    item = table.get_item(Key={"PK": "STOCK#AAA", "SK": "LATEST"})["Item"]
    assert item["fcf_per_share_fmp"] == 7     # ratios call failed: stored value kept
    assert item["screen_price"] == 50          # other fields still refreshed
# --- review finding 4: the budget is anchored to handler start / Lambda remaining time ---
def test_budget_counts_time_spent_before_the_fmp_phase(sim, monkeypatch):
    """Stages A-C took 790 s before the FMP phase: only 10 s of the 800 s candidate budget remain."""
    monkeypatch.setattr(enrichment, "CANDIDATE_BUDGET_S", 800)
    cands = [_stock(f"C{i}") for i in range(40)]
    res = _run(cands, [], start=sim.now() - 790)
    assert res["deferred"], "pre-FMP time must count against the budget"
    assert res["enriched"] + len(res["deferred"]) == 40
    assert res["enriched"] < 40


def test_budget_without_start_anchor_keeps_the_fmp_phase_clock(sim):
    res = _run([_stock(f"C{i}") for i in range(10)], [])
    assert res["deferred"] == [] and res["enriched"] == 10


def test_lambda_deadline_stops_new_stocks_even_when_the_budget_is_not_reached(sim):
    cands = [_stock(f"C{i}") for i in range(40)]
    res = _run(cands, [], deadline=sim.now() + 15)
    assert res["deferred"], "the Lambda deadline must defer stocks"
    assert res["enriched"] + len(res["deferred"]) == 40


def test_lambda_deadline_helper_reserves_time_for_persisting():
    class Ctx:
        def get_remaining_time_in_millis(self):
            return 600_000
    assert enrichment._lambda_deadline(Ctx(), now=1000.0) == 1000.0 + 600 - enrichment.POST_FMP_RESERVE_S
    assert enrichment._lambda_deadline(None, now=1000.0) is None
    assert enrichment._lambda_deadline(object(), now=1000.0) is None
