# Stock Screener — Test Suite

Automated tests that let us understand the blast radius of a change and catch
regressions **before** deploying. Per the architecture steering doc (Design
Principle #14), the suite MUST pass before every deploy.

## Setup (one time)

```bash
.venv/bin/python3 -m pip install -r requirements-dev.txt
```

## Run

```bash
./scripts/run_tests.sh                 # everything (pytest, Jest for CDK, Vitest for frontend)
./scripts/run_tests.sh -m regression   # only past-bug regression tests
./scripts/run_tests.sh -m unit         # only fast unit tests
./scripts/run_tests.sh -m integration  # cross-step / DynamoDB tests
```

Frontend only: `cd frontend && npm test` (Vitest, `frontend/src/__tests__/`: `utils/history.ts` logic and a `renderToString` safety test of `ScoreHistoryChart`). Install once with `cd frontend && npm install`.

## Layout

| File | Covers |
|------|--------|
| `test_enrichment_trading_day.py` | `get_last_trading_day` picks a day with real prices; skips weekends AND holidays (regression: Labor Day → 0 prices → all GRACE) |
| `test_tracking_preservation.py` | `mark_price`/`mark_date`/`first_tracked` survive the alert-checker (Step 8) TRACKING rewrite (regression: mark wipe + Days reset) |
| `test_market_gate.py` | Step 0 skips weekends/holidays, proceeds on trading days, fails open on API error |
| `test_screening_filters.py` | `apply_filter`: missing data = FAIL, percent_as_decimal conversion |
| `test_market_time.py` | `market_time`: NY clock across EDT/EST, 16:15 bar-finality boundary, weekends, DST days, vendored-copy equality |
| `test_bar_backfill.py` | Step 7 stores only FINAL bars; skip/settle rules; FMP error and write-failure fallbacks; legacy items; `market_cap` recompute (regression: HLIO partial bar frozen) |
| `test_price_sync.py` | Price synced to the newest final bar close |
| `test_estimates.py` | Estimate snapshot builder, `eps_revision_pct`, enrichment `shares_implied`/snapshot persistence, Step 7 `price_as_of`/`estimates` persistence |
| `test_price_signals.py` | Divergence flag thresholds, tiers, lookback; HLIO real-bar regression (fixtures in `tests/fixtures/hlio/`) |
| `test_divergence_persistence.py` | Step 7 writes/clears `news_price_divergence`, tracking + price fields untouched, API passes new fields through |
| `test_news_text.py` | Title normalization, date parsing, exact/near dedupe, vendored-copy equality (sentiment-analyzer, score-calculator, news-fetcher) |
| `test_sentiment_aggregation.py` | Aggregation (recency, wires, dedupe, counts) and prompt contract; HLIO duplicate-recap regression |
| `test_news_select.py` | TickerTick company filter (real HLIO feed), earnings-event detection, call plan, article cap |
| `test_news_contracts.py` | Recorded HLIO/INTU/YALA responses: 30-day guidance window vs 7-day trigger, FMP batch starvation, title-only items, TickerTick paging (`last`), API fallback company filter, competition clamp, EDGAR annual-row end-date validation, news_select/news_text vendoring |
| `test_backfill_guidance.py` | `scripts/backfill_guidance.py`: dry run writes nothing, conditional write, cap, symbols filter, before-close refusal |
| `test_news_fetcher_budget.py` | Step 5 handler: HLIO end to end, n=50, 45-call cap, start-to-start pacing, 420 s budget, remaining-time guard, UTC timestamps |
| `test_guidance.py` | Guidance parser (fences, invalid JSON, NaN, enum + evidence gating), input builder (real HLIO transcript), idempotency, cap/priority, fake-Bedrock extraction, handler wiring |
| `test_guidance_penalty.py` | Component points, cap 15, confidence, 30-day decay, verdict gating, score stays in [0,100], no bonus |
| `test_guidance_persistence.py` | LATEST/SCORE# persistence, carry-forward regression, Decimal round trip, item size, tracking fields, unscored snippet, API + fetcher pass-through |
| `test_article_storage.py` | Newest-10 relevant-first article storage; score still uses all articles |
| `test_repair_provisional_bars.py` | Repair script: dry-run default (no writes), conditional `--apply`, key redaction, mark warning |
| `test_data_integrity.py` | Audit invariants incl. provisional-bar, `price_as_of` and stale-bar checks |
| `test/stock-screener.test.ts` (Jest) | CDK: one `AWS::Scheduler::Schedule` (5 PM America/New_York), no old Events rule |

## How the tests import Lambdas

Each Lambda has its own `handler.py`. `tests/conftest.py` provides
`load_handler("<folder>")` to import a handler by path under a unique module
name so multiple handlers coexist in one session.

Mocking:
- **DynamoDB** — `moto` (`dynamodb_table` fixture builds the real single-table
  schema + `tracking-status-index` GSI).
- **HTTP (Polygon/FMP)** — `requests-mock`.
- **Time** — freeze `handler.datetime.now(...)` via `monkeypatch`.

## Markers

- `unit` — fast, isolated, no network/AWS
- `integration` — cross-step invariants over mocked AWS/HTTP
- `regression` — reproduces a specific past production bug; must fail against the
  old buggy code and pass against the fix

## Adding tests for a change (required workflow)

1. Identify the blast radius: which steps/functions/DynamoDB items/UI fields the
   change touches.
2. Add/extend unit tests for the changed logic.
3. If it touches TRACKING/scoring/pipeline flow, add/extend an integration test.
4. If fixing a bug, first write a `regression` test that FAILS on the current
   (broken) code, then fix until it passes.
5. `./scripts/run_tests.sh` must be green before deploying.
