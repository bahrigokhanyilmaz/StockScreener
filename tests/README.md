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

Frontend only: `cd frontend && npm test` (Vitest, `frontend/src/__tests__/`: `utils/history.ts`, `utils/signals.ts` (DIV, G▼, A▼, T▼, E▼), `utils/analyst.ts` formatters, `utils/news.ts`, `utils/freshness.ts` (as-of text, price cell, staleness note, data-as-of rows), and `renderToString` safety tests of `ScoreHistoryChart` and `SignalsCell`). Install once with `cd frontend && npm install`.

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
| `test_news_freshness.py` | Round 3 C (time frozen at 2026-11-22): 14-day window and boundaries, undated/future articles, `split_by_freshness` (FMP + TickerTick, evidence-only), sentiment neutral with no fresh article, stale-positive regression, HHI age, competition source, ARTICLES rewritten when empty, risk-flag evidence age, API window, `audit_news` |
| `test_data_freshness.py` | Round 3 C-market (time frozen at 2026-11-22): `freshness.py` numbers, boundaries and gate; Step 1 `period_end` (drop > 180 days or undated, companyfacts-dated); Step 3 `fresh_prices`, per-endpoint as-of stamping, industry P/E as-of; Step 4 `apply_fundamentals_freshness`; Step 7 gate per element, stale price clearing, persisted as-of fields, handler wiring; HHI as-of; API `data_staleness` and industry `stale`; `audit_freshness` / `audit_industry_avg`; guidance 30 days; vendored-copy equality |
| `test_carry_forward_freshness.py` | Round 3 C-carry (time frozen at 2026-11-22): per-group carry limits (4/180/400 days), stored date travels with the value, no top-up of a partly filled group, undated values not carried, `market_cap`/`shares_implied` need `fmp_profile_as_of`, `fundamental_score_as_of` and stale flag, guidance 30 days, every carried field has a limit or a written exemption, audit of `fundamental_score`, alert-checker stale-drop message |
| `test_universe_off_frame.py` | Round 5 (time frozen 2026-12-01, trimmed real companyfacts fixtures MU, CNM, JLL, CXT): universe from SEC's form index (10-K-latest and off-frame companies included, NYSE/Nasdaq clean tickers only, failed index raises); off-frame companies built from their own filings at their latest period (MU 10-K, CNM quarter in an earlier frame); JLL net-income tag; CXT capex combined by exact period; balance sheet dated at the latest period only; zero net income is a value; first listed ticker per company (AMG not MGRB, GOOGL not GOOGM); pre-filter passes a missing EDGAR FCF to FMP; no foreign-filer file; tag discovery raises. 17 of 19 original tests failed on the round-4 code. Rounds 6-7 (fixtures FLOC, VRSN, BE, BAC, INTU): every company read once from its own filings (no Frames API); share fallback order and scaling errors; revenue sources (largest total; contract revenue incl. taxes vs duplicates; lease income never outranks a total; bank net interest income alone only for a lender; BDC investment income; a restated total gives no value, never a part); reported EPS rules; restatements (prior year-to-date as known when the annual was filed: BAC; >10% rejected: APTV; units correction is not a restatement: BE); an annual listed only under a proxy statement (VRSN); Up-C economic shares; market-cap P/FCF and P/S |
| `test_fundamental_score_policy.py` | Round 4 (5): score None when any hard-filter input is missing (each filter) or EDGAR is stale, Step 4 `tracked_screened` (tracked stocks scored, not added to passers), Step 3 loads MANUAL and hands tracked stocks to Step 4 (`tracked_stocks`, `tracked_unrefreshed`), Step 5 copies today's score, Step 7 never carries a stored score and returns investability None, Step 8 no crash/alert on None, API null scores and sort, audit |
| `test_growth_none_propagation.py` | Round 4 (4): one test per consumer of `eps_growth_yoy` / `revenue_growth_yoy` when None (Step 2/4 screen and margin override, Step 3 pre-filter, FMP fallback within 400 days, revenue-accel flag, Step 7 flag reset, re-check equals screen, alerts, API) |
| `test_first_run_carry.py` | Round 4 (6): legacy LATEST rows (no as-of dates) are not a carry source and no date is inferred; Step 3 stamps every as-of on tracked stocks; tracked stocks that fail the pre-screen take today's EDGAR inputs and industry median; a failed group is None and listed |
| `test_news_fetcher_budget.py` | Step 5 handler: HLIO end to end, n=50, 45-call cap, start-to-start pacing, 420 s budget, remaining-time guard, UTC timestamps; SEC 8-K release + pre-release consensus attached to an event (recorded HLIO filing in `fixtures/sec/`; the event-day snapshot is never used; no fetch for an event extracted twice; SEC failures leave no release). The `env` fixture stubs `_sec_get`, so no test calls SEC |
| `test_guidance.py` | Guidance parser (fences, invalid JSON, NaN, enum + evidence gating), input builder (real HLIO transcript), idempotency, cap/priority, fake-Bedrock extraction, handler wiring |
| `test_guidance.py` (8-K section) | The recorded HLIO 8-K release is the primary source: two different feeds give the same primary text; outlook figures present; consensus block; signal records `release_accession`/`consensus_as_of`; prompt rules |
| `test_guidance.py` (verdict section) | Verdict derived from penalty components (HLIO neutral-verdict regression), `model_verdict` kept, never negative without a component |
| `test_guidance_penalty.py` | Component points, cap 15, confidence, 30-day decay, verdict gating, score stays in [0,100], no bonus |
| `test_guidance_persistence.py` | LATEST/SCORE# persistence, carry-forward regression, Decimal round trip, item size, tracking fields, unscored snippet, API + fetcher pass-through |
| `test_article_storage.py` | Newest-10 relevant-first article storage; score still uses all articles |
| `test_repair_provisional_bars.py` | Repair script: dry-run default (no writes), conditional `--apply`, key redaction, mark warning |
| `test_data_integrity.py` (and the audit sections of `test_news_freshness.py`, `test_data_freshness.py`, `test_carry_forward_freshness.py`) | Audit invariants incl. provisional-bar, `price_as_of` and stale-bar checks, `calc_version == 2`, forward P/E and target upside against `valuation_price`, target count, thin fields empty |
| `test_api_analyst_passthrough.py` | Step 7 → DynamoDB → `/stocks` and `/stocks/{ticker}` return the analyst, EPS-revision and price-basis fields unchanged |
| `test_analyst.py`, `test_valuation.py`, `test_contract_fmp.py` | Grades/targets parsing, thin rule, NTM EPS, CAGR, price basis; recorded FMP responses in `tests/fixtures/contracts/` replayed through the real functions |
| `test_enrichment_runtime.py` | Step 3 rate limiter, workers, budgets counted from handler start, Lambda-deadline guard, deferral, tracked refresh (virtual clock) |
| `test_edgar_ttm.py` | Companyfacts TTM ends at the latest reported quarter (Q4 = annual - YTD, longest YTD, no stale annual, no annual from another fiscal year), batch build (period end, ICR, FCF capex rules, the share count dated at the period), `_assemble` capex rules, latest-quarter balance sheet. Time frozen at 2026-11-22 |
| `test_step7_valuation.py`, `test_score_adjustments.py`, `test_analyst_alerts.py` | Step 7 recompute and hard-filter re-check, analyst and EPS-revision adjustments, carry-forward, analyst alerts |
| `test/stock-screener.test.ts` (Jest) | CDK: one `AWS::Scheduler::Schedule` (5 PM America/New_York), no old Events rule, Step 3 and Step 1 duration alarms at 800 s, pipeline failed/timed-out/aborted alarm, tag-discovery error alarm |

Round 3 conventions: freshness tests freeze time at 2026-11-22 (latest session Friday 2026-11-20), write the regression first and confirm it fails on the old logic. Round 4 (items 3-6) writes each regression first and confirms it fails on the parent commit d8a35fd (54 of the new or changed Python tests fail there). Last recorded results (round 4 close-out, before its commit): pytest 747 passed, jest 12 passed, vitest 79 passed, `npx tsc --noEmit` clean, `npm run build` built. `cdk synth` / `cdk diff`: NOT CHECKED.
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
