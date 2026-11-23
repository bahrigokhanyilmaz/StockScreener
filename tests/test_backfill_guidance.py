"""
Tests for scripts/backfill_guidance.py: dry run by default, writes only with --apply,
only to tracked stocks that have no current guidance_signal, never over an existing one.
Network (FMP, TickerTick) and Bedrock are stubbed; DynamoDB is moto.
HLIO inputs are the recorded FMP and TickerTick responses (tests/fixtures/contracts).
"""
import importlib.util
import json
import os
import sys
from datetime import datetime, timezone

import pytest

from conftest import LAMBDAS_DIR

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONTRACTS = os.path.join(REPO, "tests", "fixtures", "contracts")
spec = importlib.util.spec_from_file_location("backfill_guidance", os.path.join(REPO, "scripts", "backfill_guidance.py"))
bg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bg)

AFTER_CLOSE = datetime(2026, 11, 20, 23, 0, tzinfo=timezone.utc)      # 18:00 ET
BEFORE_CLOSE = datetime(2026, 11, 20, 20, 0, tzinfo=timezone.utc)     # 15:00 ET
HLIO_NAME = "Helios Technologies, Inc."


def _contract(name):
    return json.load(open(os.path.join(CONTRACTS, name)))


class Body:
    def __init__(self, text):
        self.text = text

    def read(self):
        return json.dumps({"content": [{"text": self.text}]}).encode()


class FakeBedrock:
    def __init__(self):
        self.calls = 0

    def invoke_model(self, **kw):
        self.calls += 1
        reply = _contract("bedrock_sentiment-and-guidance_HLIO.json")["guidance_output"]
        return {"body": Body(json.dumps(reply))}


def _seed(table, sym="HLIO", status="ACTIVE", **extra):
    table.put_item(Item={"PK": f"STOCK#{sym}", "SK": "LATEST", "symbol": sym, "company_name": HLIO_NAME,
                         "tracking_status": status, "last_updated": "2026-11-20T22:00:00Z", **extra})


def _deps(bedrock, fmp=None):
    tt = _contract("tickertick_feed_HLIO.json")
    from datetime import datetime as dt

    def fetch_fmp(sym, key, n=10):
        return fmp if fmp is not None else bg.nf._normalize_articles(_contract("fmp_news-stock_HLIO.json"), sym)

    def fetch_tt(sym, last_id=None):
        arts = [{"title": s["title"], "description": s.get("description") or "", "url": s["url"], "source": s["site"],
                 "published_at": dt.fromtimestamp(s["time"] / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                 "image": "", "ticker": sym} for s in tt["stories"]] if not last_id else []
        return arts, tt["last_id"]
    return dict(bedrock=bedrock, model_id="m", fetch_fmp=fetch_fmp, fetch_tt_page=fetch_tt, sleep=lambda s: None)


def _latest(table, sym="HLIO"):
    return table.get_item(Key={"PK": f"STOCK#{sym}", "SK": "LATEST"})["Item"]


@pytest.mark.integration
def test_dry_run_prints_candidates_and_writes_nothing(dynamodb_table, capsys):
    _seed(dynamodb_table)
    bedrock = FakeBedrock()
    rows = bg.run(dynamodb_table, now_utc=AFTER_CLOSE, apply=False, **_deps(bedrock))
    out = capsys.readouterr().out
    assert [r["symbol"] for r in rows] == ["HLIO"]
    assert rows[0]["event_date"] == "2026-11-05" and rows[0]["verdict"] == "negative"
    assert "HLIO" in out and "2026-11-05" in out and "negative" in out and "DRY RUN" in out
    assert "guidance_signal" not in _latest(dynamodb_table)


@pytest.mark.integration
def test_apply_writes_guidance_signal_and_nothing_else(dynamodb_table):
    _seed(dynamodb_table, investability_score=55, passes_screen=True)
    before = _latest(dynamodb_table)
    bg.run(dynamodb_table, now_utc=AFTER_CLOSE, apply=True, **_deps(FakeBedrock()))
    after = _latest(dynamodb_table)
    sig = after.pop("guidance_signal")
    assert sig["event_key"] == "HLIO:2026-11-05" and sig["verdict"] == "negative"
    assert after == before


@pytest.mark.integration
def test_stock_with_current_signal_is_skipped_and_never_overwritten(dynamodb_table):
    existing = {"event_key": "HLIO:2026-11-05", "event_date": "2026-11-05", "verdict": "neutral"}
    _seed(dynamodb_table, guidance_signal=existing)
    bedrock = FakeBedrock()
    rows = bg.run(dynamodb_table, now_utc=AFTER_CLOSE, apply=True, **_deps(bedrock))
    assert rows == [] and bedrock.calls == 0
    assert _latest(dynamodb_table)["guidance_signal"]["verdict"] == "neutral"


@pytest.mark.integration
def test_signal_written_by_the_pipeline_between_read_and_write_is_not_clobbered(dynamodb_table):
    _seed(dynamodb_table)

    class Racing(FakeBedrock):
        def invoke_model(self, **kw):
            dynamodb_table.update_item(Key={"PK": "STOCK#HLIO", "SK": "LATEST"},
                                       UpdateExpression="SET guidance_signal = :g",
                                       ExpressionAttributeValues={":g": {"verdict": "positive", "event_date": "2026-11-05"}})
            return super().invoke_model(**kw)
    bg.run(dynamodb_table, now_utc=AFTER_CLOSE, apply=True, **_deps(Racing()))
    assert _latest(dynamodb_table)["guidance_signal"]["verdict"] == "positive"


@pytest.mark.integration
def test_untracked_and_removed_stocks_are_not_candidates(dynamodb_table):
    dynamodb_table.put_item(Item={"PK": "STOCK#ZZZ", "SK": "LATEST", "symbol": "ZZZ", "company_name": "Z"})
    bedrock = FakeBedrock()
    assert bg.run(dynamodb_table, now_utc=AFTER_CLOSE, apply=False, **_deps(bedrock)) == []
    assert bedrock.calls == 0


@pytest.mark.integration
def test_symbols_filter_and_bedrock_cap(dynamodb_table):
    for sym in ("HLIO", "ABCD", "WXYZ"):
        _seed(dynamodb_table, sym=sym)
    bedrock = FakeBedrock()
    rows = bg.run(dynamodb_table, now_utc=AFTER_CLOSE, apply=False, symbols=["HLIO"], **_deps(bedrock))
    assert [r["symbol"] for r in rows] == ["HLIO"]
    bedrock = FakeBedrock()
    rows = bg.run(dynamodb_table, now_utc=AFTER_CLOSE, apply=False, max_calls=2, **_deps(bedrock))
    assert bedrock.calls == 2 and len(rows) == 2


@pytest.mark.integration
def test_apply_refuses_event_dated_today_before_the_close(dynamodb_table, capsys):
    _seed(dynamodb_table)
    today_fmp = [{"title": "Helios Technologies Q3 Earnings Call Highlights", "description": "x" * 300,
                  "published_at": "2026-11-20 10:00:00", "source": "s", "url": "u", "ticker": "HLIO"}]
    deps = _deps(FakeBedrock(), fmp=today_fmp)
    deps["fetch_tt_page"] = lambda sym, last_id=None: ([], None)
    rows = bg.run(dynamodb_table, now_utc=BEFORE_CLOSE, apply=True, **deps)
    assert rows == []
    assert "before 17:00 ET" in capsys.readouterr().out
    assert "guidance_signal" not in _latest(dynamodb_table)


@pytest.mark.unit
def test_main_defaults_to_dry_run():
    args = bg.parse_args([])
    assert args.apply is False and args.max_calls == 40 and args.symbols is None
    assert bg.parse_args(["--apply", "--symbols", "HLIO,INTU"]).symbols == ["HLIO", "INTU"]
