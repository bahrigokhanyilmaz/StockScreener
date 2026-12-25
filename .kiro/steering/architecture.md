# Stock Screener — Architecture & Decisions

## Overview

A value stock screening application that combines fundamental financial analysis
with news sentiment scoring to produce an "Investability Score" for each stock.
Built on AWS serverless, designed to be modular, scalable, and cost-effective.

The user is a long-term value investor learning to build this from scratch.
Always explain concepts, teach the stack, and keep the user engaged.
Always keep README and steering docs updated without being asked.

## Design Principles (NON-NEGOTIABLE)

1. **No Shortcuts** — Never sacrifice long-term quality for short-term convenience
2. **Modularity & Swappability** — Interfaces everywhere, swap via config
3. **Provider Abstraction** — Strategy Pattern for data sources
4. **Free First, Upgrade Later** — Architecture doesn't change, only implementation
5. **Clean As You Go** — No dead code or obsolete artifacts
6. **Security By Default** — SSM for secrets, never hardcode
7. **Teach While Building** — Explain every concept
8. **Production-Grade Tooling** — Docker, ARM64, CDK, version control
9. **Always Reassess** — Pivot when better options exist
10. **Test Locally First** — Use `.venv/bin/python3` for local tests, deploy only when verified
11. **Keep Docs Updated** — Steering file and README always reflect current state
12. **Missing Data = FAIL** — Stocks missing any filter metric are rejected (no skipping)
13. **Be Frugal** — Plan before deploying, minimize wasted API calls
14. **Tests Are Mandatory (NON-NEGOTIABLE)** — Every change or addition MUST be covered by automated tests. Before writing code, identify the blast radius (which steps/functions/DynamoDB items/UI fields the change touches) and ensure tests exist or are added for each affected area. Rules:
    - **Unit tests** for every Lambda's core logic (screening filters, scoring math, date/trading-day resolution, tracking-field preservation, sentiment/competition parsing, market-gate decisions).
    - **Integration tests** for cross-step invariants: TRACKING item survives Step 7 → Step 8 rewrites (mark_price, mark_date, first_tracked must persist); enrichment resolves a real trading day (never a holiday); a full-pipeline dry run over fixture data lands the expected DynamoDB shape.
    - **Regression tests** — every production bug gets a test that reproduces it BEFORE the fix, so it can never silently return (e.g. holiday→0 prices→all GRACE, mark wipe, Days reset).
    - Run the full suite (`pytest`) and confirm green BEFORE every deploy. A deploy without passing tests is not allowed.
    - No "wipe and rerun to see what happens" as a substitute for tests. We must understand impact ahead of time, not discover it in production.
    - When a change breaks a test, fix the code (or the test if the contract legitimately changed) — never delete a test to make the suite pass.
15. **Be Concise (NON-NEGOTIABLE)** — Say something once. No restating the same point in different words, no recap sections, no re-explaining what was already said. Lead with the answer. Trust the user to ask follow-ups. Verbosity and repetition waste tokens and the user's time. User is in Pacific time.
16. **Verify Before Explaining (NON-NEGOTIABLE)** — Never assert a cause, number, or behavior you have not checked against the actual data (DynamoDB items, S3 outputs, price bars, logs, code). Read the record first, then explain. If you have not verified something, say so plainly ("I haven't checked X") instead of inventing a plausible-sounding reason. A fabricated explanation that happens to sound reasonable is a lie and is worse than admitting uncertainty. When the user reports a discrepancy, reproduce it from the stored data before offering any theory.

## Current Architecture (Deployed & Working)

### 8-Step Pipeline

```
EventBridge Scheduler (Mon-Fri 5PM America/New_York, DST-aware)
    → Step Functions (stock-screener-pipeline)
        → Step 0: Market Gate (is US market open today? skip weekends/holidays → Choice, instant)
        → Step 1: EDGAR fundamentals from each company's own filings (4,389 stocks on 2026-12-01, 535 s)
        → Step 2: Pre-Screen (non-price EDGAR filters → 751 pass on 2026-11-20, instant)
        → Step 3: Enrichment (Polygon 1 call + up to 6 FMP calls/candidate → 725-871 s measured sequentially, ~680 s bound with the limiter)
        → Step 4: Full Screen + Scoring (fundamental_score + soft filters, instant)
        → Step 5: News Fetch (FMP + TickerTick merged → ~4 min)
        → Step 6: Sentiment Analysis (Bedrock Claude Haiku 4.5 → ~5 min)
        → Step 7: Score Calculator (investability + FMP price history + DynamoDB → ~1 min)
        → Step 8: Alert Checker (thresholds + tracking lifecycle → SNS, instant)

Total: about 29 minutes per run (2026-11-20 output file times: Step 1 22:04:33 UTC to Step 8 22:33:02 UTC; Step 3 alone took 871 s).
```

### Pipeline Step Details & Reasoning

**Step 0 — Market Gate** (instant)
- Lambda `stock-screener-market-gate`. First state in the machine (`StartAt: MarketGateCheck`).
- Determines if the US equity market is OPEN today:
  - Weekend check (Sat/Sun always closed)
  - Polygon `/v1/marketstatus/upcoming` holiday calendar — if today is listed as `closed` for NYSE/NASDAQ, the market is closed. Data-driven, self-maintaining (no hardcoded holiday list).
- Returns `{"market_open": bool, "reason", "today"}`. A Step Functions `Choice` (`MarketOpen?`) routes: closed → `MarketClosed` (Succeed, pipeline skipped, zero cost); open → full pipeline.
- Fail-open: if the Polygon call errors, it proceeds (never skips a real trading day over a transient API error). Weekend check runs regardless.
- No time-of-day awareness: the 5 PM ET schedule is what guarantees the close has passed. Step 7 additionally refuses to store non-final bars (see "Price canonicalisation and bar finality").
- **Reasoning:** The schedule fires Mon-Fri but has no holiday awareness. On holidays (e.g. Labor Day) prices don't advance, so a run adds no new market data yet still incurs Bedrock/API cost. This gate stops the no-op spend. Consistent with "be frugal" + "data-driven, no hardcoded lists".

**Step 1 — EDGAR Fundamentals from each company's own filings** (535 s measured 2026-12-01; Lambda timeout 15 minutes; alarm `stock-screener-step1-duration` at 800 s)
- Source: SEC EDGAR (free, US government): SEC's quarterly form index for the universe, then one companyfacts request per company (~4,660 requests at 9/s). **The bulk Frames API is no longer used (round 7, 2026-12-01).** Its rows carry no filing date (a restatement is invisible), it files a fiscal year under the calendar year it mostly overlaps, and some annual rows were mis-scaled: RCMT FY2025 net income 16,334,000,000 vs $16.3M filed, REAL +41.8B vs -41.8M, STLN 60.6B. Measured on the same day, companyfacts-only vs frames + backfill: EPS 3,821 -> 3,831, revenue/share 3,233 -> 3,294, FCF/share 2,799 -> 2,835, revenue growth 2,789 -> 3,218, EPS growth 1,851 -> 2,029, operating margin 3,115 -> 3,172, interest coverage 1,005 -> 2,144 (now computed for every company, not only D/E > 1), D/E 2,533 -> 2,532, quick ratio 3,532 -> 3,530. The 9 companies lost are crypto ETFs, a SPAC and 3 companies without a usable latest report. All 68 tracked stocks that were in Step 1 still are.
- **Universe (round 5):** every NYSE/Nasdaq company that filed a 10-Q, 10-K, 10-KT, 20-F or 40-F (or an amendment) in the last 180 days, from SEC's form index (`full-index/{year}/QTR{q}/form.idx`, current and two prior quarters) and `company_tickers_exchange.json`; clean tickers only (no `-`, `/`, `+`, `.`). 4,662 companies on 2026-12-01; 4,389 built (4,503 before the 180-day drop). A failed index read raises (the run fails and alarms); it never runs on a smaller universe.
- **One ticker per company = its main common stock (round 5).** SEC lists a company's common stock first; the code kept the last, so 1,419 companies were screened under another security (GOOGM, METAM, BML-PJ, MGRB, DAVEW). Now the first listed ticker is kept.
- **Build** (`_build_from_companyfacts`, `values_from_companyfacts`, `_assemble`): every value ends at the company's latest periodic report (`facts_latest_end`, periodic forms only): TTM = the annual that ends there, or annual + year-to-date - prior year-to-date (the year-to-date is the longest 60-300 day period ending there: some 10-Qs also carry a trailing-12-month figure, FCBC); the balance sheet dated at that report; shares dated at it; prior-year TTM for growth from the same tag/source. USD only (no FX). Annual forms: 10-K, 10-KT, 20-F, 40-F and the audited annual statements in an S-1/F-1 (a company that listed this year has its only annual there, RNA). Build outcomes go to the Step 1 metadata (`provider_stats.build`: built 4,503, no income/cash-flow filing 123, no companyfacts 12, neither net income nor equity 24).
- **Annual figures listed under another filing (round 7):** SEC's companyfacts lists a fact under one filing when several report the same value, so an annual can appear only under the proxy statement or an 8-K (VRSN FY2025 net income $825.7M: DEF 14A, not the 10-K). `ANNUAL_COPY_FORMS` (DEF 14A, DEFA14A, 8-K) supply a full-year period only when no periodic report carries it, and never a quarter or the latest period.
- **Tags:** shared lists (`NET_INCOME_TAGS`, `REVENUE_SOURCES`, `EPS_SOURCES`, `OPERATING_INCOME_TAGS`, `OPERATING_CF_TAGS`, `CAPEX_TAGS`, `INTEREST_EXPENSE_TAGS`, `EQUITY_TAGS`). A value comes from one tag (the first that gives the period). Only capex tags (`COMBINABLE_TAGS`: they report the same item) may be combined one entry per exact period (CXT: `PaymentsToAcquirePropertyPlantAndEquipment` in the 10-K, `PaymentsForCapitalImprovements` in the 10-Qs). Other lists are alternatives for different concepts and are never mixed.
- **Failures are visible:** companyfacts requests are retried (3 attempts, 429/5xx/network); failures after retries are counted; one malformed filing is counted (`error`), not fatal; Step 1 raises when it builds fewer than 85% of its universe (`MIN_BUILT_SHARE`). Circuit breaker: the run stops when more than 5% of at least 200 requests fail after retries (0 of 4,662 failed on 2026-12-01).
- **Zero is a value:** net income, operating income of 0 give EPS / margin 0, not None.
- **Revenue (rounds 6-7):** the largest of the total-revenue candidates for the period (`REVENUE_SOURCES`): `Revenues`; `RevenuesNetOfInterestExpense`; net interest income + noninterest income (banks); lease income + contract revenue (REITs: CPT $1,554M + $15M); lease income alone; contract revenue excluding taxes; contract revenue including taxes; net interest income alone; total investment income (`GrossInvestmentIncomeOperating`, business development companies). A part is never larger than the whole. Rules: contract revenue including taxes repeats `Revenues`/contract revenue excluding taxes with the taxes added, so it is ignored when either exists (`REVENUE_DUPLICATES`), otherwise it competes (CPRT, WYNN, LOCO file no other total: CPRT $4,666M, it used to lose to its $17.1M lease income); net interest income alone counts only when it is at least 25% of gross interest income (a lender's spread: FVCB 59%; TRIN, a fund, 1%, so TRIN has no revenue rather than $4.3M); a candidate rejected as restated means no revenue, never a smaller part (BAC used to get lease income $2.3B). Prior-year revenue uses the same source.
- **EPS (round 6):** the reported diluted EPS over the last 4 quarters (`EPS_SOURCES`), `eps_basis` = `reported`. Net income / shares (`computed`) when it is not reported, has the opposite sign of net income, or is a profit larger than revenue per share. More than 10x apart: stock split, computed is used (`computed_split`, BKNG). Checked against FMP `netIncomePerShareTTM` on the final run: within 10% for 60 of 68 tracked; AMG, DAVE, PEGA, RSI differ by diluted vs basic shares; SNDK: split after its 10-Q (see stock splits); IIIV: filings 0.12, FMP 0.19 (cause not checked); STRA 0.32 = filings (FMP 0.45); SHOE: see the 8-K lag below.
- **Shares (EPS basis):** balance-sheet `CommonStockSharesOutstanding`, then the cover-page count (`dei:EntityCommonStockSharesOutstanding`), then basic, then diluted weighted average (latest quarter). Counts under 1,000,000 are filing scaling errors and never used (NPK: 7,168). Basic before diluted because an Up-C's diluted count includes the founders' units (FLOC: basic 44.4M, diluted 91.4M; EPS 1.36 reported, Google 1.32). **Whole-company per-share figures** (revenue, FCF) divide by `economic_shares` = max(EPS share count, diluted shares): revenue and cash flow belong to every share class (FLOC: revenue per share on 91.4M).
- **Restatements (rounds 6-7):** TTM = annual + year-to-date - prior year-to-date **as known when the annual was filed** (`value_as_of`), so the annual and the subtracted figure share one basis and only fiscal Q4 stays on the old one. BAC restated 2025 nine-month revenue from $81.9B to $84.7B (2.5% of the year); subtracting the restated figure mixed bases. A restatement larger than 10% of the annual (`RESTATEMENT_TOLERANCE`) means the business changed (spin-off, discontinued operation: APTV 39%, DD after the Qnity spin-off): no TTM until a 10-K on the new basis (Missing Data = FAIL). A units correction is not a restatement (`_scale_fix`: BE's 2025 nine-month EPS first filed as -380, corrected to -0.38).
- **Stock splits after the latest filing (round 7):** a company restates per-share figures for a split before its report is filed, but a split executed AFTER the filing leaves EDGAR EPS, revenue per share and FCF per share on the old share count until the next report. Step 1 reads every split Polygon lists for the last 180 days (`/v3/reference/splits`, ~1,070 splits in 3 pages, 15 s) and divides those values by the product of split_to/split_from for splits executed after `period_filed` (the latest report's filing date) and on or before today (`split_factor`, recorded per stock). An unreadable list fails the run. SNDK: 8-for-1 on 2026-11-20, 10-Q filed 2026-10-30: EPS $125.61 per old share gave P/E 0.75 at $93.87 and the stock passed on it; now $15.70, P/E 5.98. 51 stocks adjusted on 2026-12-01, mostly reverse splits (LAB 35-for-1). Earlier note that FMP was stale for SNDK was wrong: FMP had already applied the split.
- **Free cash flow needs a capex (round 4):** `fcf_per_share` = (operating cash flow - capex) / economic shares, only when both exist; a reported 0 capex is a real zero. The EDGAR FCF only picks which stocks get FMP calls in Step 3; the P/FCF filter uses FMP (see Step 3: market cap / FMP free cash flow).
- **Net income above revenue** (net margin > 100%), final run: 19 companies. 17 match FMP (one-off gains: royalty sales, tax benefits, disposals: ABUS, AD, BYND, LTC, NHI, RIGL ...); LAB matches its own filings (revenue restated after a divestiture; FMP's -3.49 EPS does not); AVZO and VESI have no FMP data.
- **Known lag (decision pending, 2026-12-01):** EDGAR values come from filed 10-Q/10-K reports. Between a company's earnings 8-K and its 10-Q (same day to ~5 weeks) Step 1 is one quarter behind FMP, which reads the release: SHOE EPS 0.88 (filed through 2026-08-01) vs FMP -0.10 (includes the quarter ended 2026-10-31, 8-K 2026-11-24); CNM likewise (8-K 2026-11-10). P/E uses this EDGAR EPS (same basis as the industry medians); P/FCF, P/S, D/E, quick ratio and operating margin use FMP for enriched stocks.
- **Reasoning:** EDGAR is free, covers the entire US market, and gives the raw fundamentals needed for initial filtering. No API key required.

**Step 2 — Pre-Screen** (instant)
- Applies non-price hard filters (these don't require stock prices):
  - Debt/Equity ≤ 1.0 (override: ICR > 3.0 — can service debt comfortably)
  - Quick Ratio > 1.0 (can pay short-term obligations)
  - Operating Margin > 0% (override: Revenue Growth > 20% — investing for growth)
  - Revenue Growth YoY > 0% (top-line expanding)
- Missing data = skip (pre-screen is lenient because EDGAR coverage varies)
- 4,246 → 751 pass on 2026-11-20 (lenient because many stocks have None fields that get skipped)
- Also computes industry medians (D/E, QR, Op Margin, Rev Growth) from full universe and persists to DynamoDB
- **Reasoning:** Cheap first, expensive second. Eliminates obviously disqualified stocks before we spend any API calls. Price-dependent checks (P/E, PEG, P/FCF) cannot run here because EDGAR doesn't provide stock prices.

**Step 3 — Enrichment** (measured 725-871 s for 11-05 to 11-20 when run sequentially; ~680 s bound with the 4 req/s limiter, NOT CHECKED on a real run yet)
- **Stage A — Bulk prices:** Polygon.io Grouped Daily (1 free API call → 12,000+ US stock prices)
- **Stage B — Industry P/E medians:** Loads full ~5,000 stock universe from Step 1 S3 output. Computes P/E for each using Polygon price ÷ EDGAR EPS. Groups by 4-digit SEC SIC. Calculates the median (50th percentile, the screening threshold) and the 25th percentile (display only) per industry (min 5 valid-P/E peers). **3-digit fallback:** if a 4-digit SIC has <5 valid-P/E peers, uses its 3-digit SIC group median instead (stops at 3 digits — never 2-digit). Persists pe_median/pe_lower_quartile/pe_source (4-digit|3-digit) to DynamoDB. `compute_industry_pe_thresholds` is unit-tested.
- **Stage C — Price-dependent filter on the ~500 passers (751 on 2026-11-20):** Computes their P/E, PEG, P/FCF locally (Polygon price + EDGAR EPS/FCF). Applies: P/E < industry median, PEG < 1.0, P/FCF < 20. Measured 2026-11-20: 751 Step 2 passers → 411 pass this local filter.
- **Stage D — FMP enrichment (the 411 survivors measured 2026-11-20, plus tracked stocks):** For each:
  - `/stable/profile` → if stock doesn't exist in FMP: exclude (OTC ghost). If market cap < $150M: exclude (no analyst coverage).
  - `/stable/ratios-ttm` → D/E, ICR, QR, Operating Margin, per-share FCF and revenue (`fcf_per_share_fmp`, `revenue_per_share_fmp`), FMP P/E (display only, `pe_ratio_fmp`)
  - `/stable/financial-growth` → fiscal-year EPS/revenue growth (`eps_growth_fy`, `revenue_growth_fy`, `growth_fy_period`). The filter values stay the EDGAR TTM growth; the FMP value is a fallback only when the EDGAR value is missing and the fiscal year ended within 400 days (`eps_growth_basis` / `revenue_growth_basis` = `ttm_edgar` or `fy:<date>`)
  - `/stable/analyst-estimates` → all rows. Future rows are those dated after the New York date. A row counts for an estimate-derived hard filter only when `numAnalystsEps >= 2` (revenue: `numAnalystsRevenue >= 2`) and the value is positive; a thin field is None and listed in `estimate_thin` (Missing Data = FAIL). `eps_ntm` = w × FY1 + (1 - w) × FY2 with w = days to FY1 end / 365 (0 to 1); if FY2 is thin, FY1 alone when FY1 ends 180+ days out (`eps_ntm_basis` = `fy1`), else None. `est_lt_growth` = CAGR from the latest past fiscal-year consensus EPS (within 400 days, else FY1) to the furthest of the first 3 future rows that passes the thin rule (FY2 or later); years = days between period ends / 365.25. `est_lt_revenue_growth` follows the same endpoint rule on revenue. `fiveYNetIncomeGrowthPerShare` is never read
  - `/stable/price-target-news?limit=50` → price targets. Only notes about this company are kept (symbol match, the title names no other ticker, and the own ticker in parentheses or the company core name appears). Target value = `adjPriceTarget` (restated for later stock splits; `priceTarget` only when absent: SNDK pre-split targets gave $2,150 vs a $90 price, 2026-12-02). Window 90 days, newest row per firm, mean of those = `analyst_target_price`, `analyst_target_count` = firms. No firm in 90 days = None (a year average is stale and is not used). Per-firm change events (`analyst_target_changes`, pct in percent): cut at pct <= -10, raise at pct >= +10
  - `/stable/grades` → FMP returns the full history, so nothing relies on a row limit. Window 365 days, newest grade per firm, `analyst_recommendation` = mean of mapped scores (strong buy 1, outperform/overweight 1.5, buy 2, hold-class 3, sell 4, strong sell 5), round 2. No firm in 12 months = None (the soft filter skips it and the Step 5 `has_analyst` gate excludes new passers). Also `analyst_grades` (newest per firm), `analyst_actions` (upgrade/downgrade/initiate in the last 90 days), `grades_unmapped` (grade strings not in the map)
  - `/stable/profile` → company description, logo, website, sector, industry
  - 6 API calls per stock with retry logic (3 retries, exponential backoff)
  - Runtime (gap 13): profile is called first (a stock FMP does not know, or under $150M market cap, costs 1 call, else 6). 6 worker threads share one 4 requests/second limiter (`RateLimiter`); measured sequential latency 0.42 s/call, so 350 candidates + 100 tracked stocks are about 2,700 calls, ~680 s. Budgets: candidates stop starting at 800 s, tracked refresh at 700 s; stocks not started are listed in metadata `fmp_deferred` and left out of Step 4 input. Alarm `stock-screener-step3-duration` at 800 s (Lambda timeout 900 s)
  - Tracked refresh (N1, round 4): ACTIVE, GRACE and MANUAL stocks (a MANUAL mark is found through its TRACKING row when its LATEST row is not on the index under MANUAL; a mark with no LATEST row has nothing to refresh) that are not candidates are FMP-refreshed after the candidates and their enrichment fields (`ENRICHED_LATEST_FIELDS`) are written to LATEST. A tracked stock that failed the pre-screen takes today's EDGAR inputs, with `period_end`, from the Step 1 output (the source a candidate has), and LATEST only when Step 1 does not list it; its industry P/E median comes from this run. The refreshed tracked stocks are output under `tracked_stocks` (not in `enriched_stocks`, so candidate behaviour and budgets are unchanged) for Step 4. Metadata `tracked_unrefreshed` lists the tracked stocks that were deferred by the budget, not found in FMP, or refreshed with a failed call A failed FMP call never erases a stored value; a genuinely absent value (thin coverage, no targets) clears a stale one. Tested in `tests/test_enrichment_runtime.py` (virtual clock, no real waiting)
  - Price basis: `screen_price` = FMP profile price (same moment as market cap) when positive, else the Polygon close; `screen_price_source` records which. `pe_ratio` = `screen_price` / EDGAR TTM EPS (`eps_ttm`), the same EPS basis as the industry median. P/FCF and P/S = market cap / FMP whole-company totals (`fcf_ttm_fmp`, `revenue_ttm_fmp` = FMP profile `marketCap` / FMP `priceToFreeCashFlowRatioTTM` or `priceToSalesRatioTTM`), re-priced on one price via `shares_implied` (`valuation._cap_ratio`); price / FMP per-share value is the fallback only. Reason (round 7): FMP's per-share figures divide whole-company FCF and revenue by the listed shares, so an Up-C with an unlisted founders' class came out about 2x too cheap (FLOC P/FCF 4.07 vs FMP 8.53; now 8.37, P/S 2.21 vs 2.25). A stock with no positive FMP FCF has no P/FCF and fails. Measured on the 2026-11-20 Step 3 output (old logic, 347 candidates): 316 had an FMP P/FCF ratio that differed from the local EDGAR one, 31 had P/FCF equal to the local value (FMP ratio absent, or equal by coincidence; upper bound), 7 of those 31 passed the screen (IDR, SIGA, VISN, VFF, NC, XPEL, NUS). FMP `freeCashFlowPerShareTTM` itself was not in that output, so the exact count is NOT CHECKED. The Stage C pre-filter still uses the Polygon close because it only decides which stocks get FMP calls
  - Output: 347 enriched stocks on 2026-11-20 (411 candidates; the rest were excluded by the profile checks), 2,082 FMP calls
- **Reasoning:** The price-dependent filter runs BEFORE FMP calls to minimize expensive API usage. 751 stocks × 6 FMP calls = about 4,500 calls (too many). 411 survivors cost 2,082 calls measured. The local P/E/PEG/P/FCF computation using free Polygon+EDGAR data eliminates about 45% of the Step 2 passers (751 → 411) at zero API cost.

**Step 4 — Full Screen + Scoring** (instant)
- Receives the enriched stocks from Step 3 (347 on 2026-11-20) and the refreshed tracked stocks (`tracked_stocks`)
- Re-evaluates ALL hard filters using FMP-enriched data (catches values FMP updated that differ from EDGAR)
- Computes `fundamental_score` (0-100): for each filter, scores 0-1 based on how far beyond threshold. Average × 100. **Round 4: the score is None, not a partial average, when any hard filter has no input** (a stock with one strong metric and the rest missing no longer scores 100), and None when the EDGAR inputs are stale or undated. A stock that fails a filter with every input present still gets a number. Passers have every input, so their scores are unchanged.
- **Tracked stocks (ACTIVE, GRACE, MANUAL) are screened every run too** (`screen_tracked_stocks`): the output carries `tracked_screened` rows (`fundamental_score`, `fundamental_score_as_of` = today, `score_missing_inputs`, `passes_screen`, `filter_results`, `stale_inputs`). They are not added to `passing_stocks` or `near_misses` (those drive the Step 5 gates and new-passer alerts). `all_screened` rows carry `fundamental_score_as_of` too
- Missing data = FAIL (full screen is strict — stock must prove it qualifies with complete data)
- 347 → 51 pass with scores on 2026-11-20 (239 near misses)
- **Reasoning:** Step 4 exists to compute `fundamental_score` which is 60% of the investability formula. It also catches edge cases where FMP data differs from EDGAR (e.g., FMP reports different revenue growth than EDGAR computed from filings).

**Step 5 — News Fetch** (~7-9 minutes worst case; was ~2 min)
- For each passing stock + ACTIVE/GRACE/MANUAL stocks from DynamoDB (each tracked stock gets today's `fundamental_score` and its as-of from Step 4's `tracked_screened` / `all_screened`; never from LATEST):
  - FMP `/stable/news/stock` — batched 5 symbols per call, good article summaries. `limit` is shared by the batch: when the response reaches the limit, every symbol with fewer than its share is refetched individually (recorded: a 3-symbol batch returned 30 rows, all INTU)
  - TickerTick API (`tt:{sym}&n=50`) — paced 6.5s start-to-start. Called when ANY of: fewer than 4 FMP articles that pass the 14-day filter (stale rows do not count as coverage); an earnings event in the last 7 days (`EVENT_WINDOW_DAYS`; `news_select.detect_earnings_event`: earnings/results/guidance/transcript titles, scheduling and preview titles vetoed, no new API call); an event in the last 30 days (`GUIDANCE_WINDOW_DAYS`, the guidance-penalty window) whose guidance is not yet extracted (`prior_guidance.event_key` differs); `LATEST.news_price_divergence` is set. When a full page of 50 stories all lies within the newest 2 days, up to 2 older pages are fetched with `last=<last_id of the previous response>` (verified live: older stories, no overlap)
  - TickerTick results go through a company filter (`is_company_article`: core company name or an explicit ticker reference such as `(NYSE:HLIO)`), because the feed tags every story mentioning "Helios" with HLIO. Stories older than 30 days (event detection window), or with descriptions under 40 chars, are dropped, except title-only items whose title is an earnings or analyst headline (`is_title_evidence`); event detection runs before the length drop. Step 6 uses the title as the article text when the description is empty
  - Dedupe (`shared/news_text.dedupe_articles`): exact normalized title across FMP and TickerTick; the longest description wins (a transcript arrives as 9,999/200/75 chars)
  - Per stock at most 12 articles (`cap_articles`): earnings/analyst titles first, long texts (>= 2,000 chars) before short snippets, then newest
- Call budget (`plan_tickertick_calls`): at most 45 calls per run. Order: divergence, then 7-day events newest first, then 30-day events pending extraction newest first, then under-covered stocks rotated by day number. Extra pages count toward the cap. The phase stops at 420 s or when the Lambda has under 150 s left. Worst case with every call timing out is about 465 s of 900 s, so no timeout change
- **Freshness filter** (`news_select.split_by_freshness`, applied to FMP and TickerTick articles after the merge, before Step 6): an article must have a parseable `published_at` and be at most 14 days old (`NEWS_MAX_AGE_DAYS`, `lambdas/shared/news_text.py`). Undated, older and more-than-24-hours-in-the-future articles are dropped. Exception: when the stock has a 30-day earnings event, earnings-titled articles (not scheduling notices) aged 15-30 days (`EVENT_EVIDENCE_MAX_AGE_DAYS`) are kept with `evidence_only: true` for the guidance extraction only; Step 6 does not send them to Bedrock or score them and Step 7 does not store them. Per stock the output carries `news_as_of`, `newest_article_at`, `articles_dropped_stale`, `articles_dropped_undated`; the metadata carries `news_as_of`, `max_age_days`, `evidence_max_age_days` and the dropped totals (`lookback_hours` was a label and is removed)
- Output per stock gains `earnings_event` (30-day window; {event_date, event_key, evidence_titles}) and `news_price_divergence` (copied from LATEST) when present
- **Reasoning:** FMP misses critical articles (short-interest reports for WETH; for HLIO, the Q4 guide below consensus and the price-target cuts only appeared on TickerTick). n=6 never reached the earnings items (the newest six were wrong-company noise), so n=50 with a company filter. The budget keeps the free-tier 10 req/min limit and the Lambda timeout safe at peak earnings season.

**Step 6 — Sentiment Analysis** (~5 minutes)
- Amazon Bedrock Claude Haiku 4.5 per article
- Returns: relevance, sentiment (-1 to +1), confidence, risk flags, summary
- Risk flags constrained to 8 values (fraud, SEC investigation, accounting, regulatory, lawsuit, revenue risk, management departure, product recall)
- Prompt: earnings releases, transcripts and analyst rating/price-target notes are always relevant (short text = low confidence, not irrelevant). Negative anchors: guidance below consensus/lowered, margin compression, price target cut, downgrade, pull-forward. Company wires are promotional; consensus is judged ONLY if the text states it
- Aggregate per stock (`calculate_aggregate_sentiment`): weight = confidence × recency × source. Only dated articles at most 14 days old are counted (others get `analysis.excluded` = `stale` | `undated` | `evidence_only`, `counted: false`). Recency half-life 4 days (floor 0.05). Company wires (Business Wire, GlobeNewswire, PR Newswire, Accesswire) ×0.5 unless the article carries a risk flag. Analyst notes (price-target, rating, upgrade/downgrade and estimate-revision write-ups, by title: `is_analyst_note`; earnings releases, transcripts and call recaps excluded) ×0.25 unless flagged, stamped `analysis.analyst_note`: Step 7 already scores analyst events, and the model rated target recaps positive without comparing the target to the price (POWL 2026-12-08: Argus $173 on a $162 stock, +0.65). Same-event articles count once (`lambdas/shared/news_text.py`: exact normalized title at any date, or token Jaccard ≥ 0.75 within 2 days; higher confidence wins). Each article gets `analysis.counted`/`duplicate_of`. `sentiment_score = Σ(s·w)/Σw`, `confidence = Σ(w·c)/Σw`; also returns `scored_count` (counted relevant articles), `article_count` (all analyzed except `evidence_only`), `excluded_stale`, `excluded_undated`, `as_of` (New York date), `max_age_days` and `newest_article_at`. With no countable article: `sentiment_score` 0.0 and `confidence` 0.0 (investability sentiment term = 50, neutral), never an old value
- **Earnings guidance extraction** (`sentiment-analyzer/guidance.py`): for stocks with `earnings_event` (from Step 5), ONE Bedrock call per event. Input (round 7): the company's SEC 8-K earnings release when Step 5 found it (`earnings_release`: exhibit EX-99 of the Item 2.02 8-K filed within 4 days of the event, `news-fetcher/sec_release.py`; the opening plus the outlook section, about 8,500 chars; fixed text, so two runs on one event read the same company text; HLIO 2026-11-05 carries prior FY26 sales $880-900M, new $895-902M, 4Q26 $205-212M), then the analyst consensus recorded before the release (`consensus_before`: the newest `SCORE#{date}.estimates` dated before the event, within 10 days; the event day is never used, it may already reflect the release; snapshots exist from 2026-11-10, so HLIO's own event has none), then up to 8 analyst/guidance snippets cut to 500 chars, then the transcript in the space left. Without a release: the longest earnings-titled description first (transcript or full release, up to 10,000 chars), as before. Capped at 16,000 chars. The prompt compares guidance with the recorded consensus only for the same fiscal period (midpoint of a range, under 1% = in_line). Each signal stores `release_accession` and `consensus_as_of`. Step 5 fetches releases only for events that can still be extracted (at most 15 stocks, 3 SEC requests each, skipped when under 120 s of Lambda time remain) (about 4-5k tokens), `max_tokens` 700, temperature 0. Strict JSON: `guidance_vs_prior` (raised|maintained|narrowed|lowered|not_stated), `guidance_vs_consensus` (above|in_line|below|not_stated), `margin_outlook` and `demand_outlook` (up|flat|down|not_stated), `one_time_or_pull_forward_flag`, `analyst_actions` (max 8), `key_quotes_or_numbers` (max 3), `evidence_fields_present`, `verdict` (set by the parser from the components; model value in `model_verdict`), `confidence`. The parser coerces any component not listed in `evidence_fields_present` to `not_stated`, so the model cannot invent consensus; unparseable replies return None (no write, retried next run). Cap 12 calls per run (peak seen: 9 new events in one day), divergence-flagged stocks first, then newest event; the rest are deferred and retried (still inside the 7-day window). Idempotent by `event_key` (`SYMBOL:event_date`, stable via the stored `prior_guidance`); one re-extraction when the input grew by 2,000+ chars (the transcript usually lands a day after the release). Cost cap about $0.10/day (Bedrock price NOT CHECKED)
- **Competition assessment:** One additional Claude call per stock after all articles analyzed. Receives HHI score + article summaries, returns adjusted competition_score (clamped to an integer 1-5; a non-numeric reply falls back to the HHI score) + reasoning.
- **Reasoning:** AI reads every article and produces structured sentiment. Humans can't read 200 articles daily. Claude identifies specific risk categories that feed into the scoring penalty system. Competition assessment leverages Claude's broad knowledge of market dynamics to adjust the quantitative HHI score.

**Step 7 — Score Calculator** (~1-2 minutes)
- Investability = (0.6 × fundamental_score) + (0.25 × sentiment_normalized) + (0.15 × competition_normalized) + risk_penalties + guidance_penalty + analyst_adjustment + eps_revision_adjustment + rev_accel_bonus (see Investability Score Formula)
- Fetches 30-day OHLCV price history from FMP `/stable/historical-price-eod/full` (1s pacing)
- Fetches company descriptions from FMP `/stable/profile` (fallback if not already present)
- Manages risk flag ledger (time-decay for one-time events, persistence for uncertain events)
- Persists ALL to DynamoDB: LATEST, SCORE#date, TRACKING, ARTICLES, PRICE_HISTORY#
- ARTICLES stores a raw 240-char `snippet` for unscored articles (the model summary of an unscored article can mislead, e.g. "scheduling announcement" on a transcript); the UI shows it instead
- ARTICLES stores the 10 best articles (`select_articles_to_store`: scored first, newest first, then the rest; output newest first) with `scored` and `duplicate_of`. The stock score uses ALL articles (computed in Step 6)
- **Guidance penalty** (`guidance_penalty.py`): `penalty = -min(15, points) × confidence × decay` only when `guidance_signal.verdict == "negative"`. The stored verdict is derived in code (`guidance.outlook_is_negative`) with a ranked rule (user-approved 2026-12-01): `negative` when (1) guidance is below consensus, or (2) guidance is lowered vs prior and no consensus is stated, even if the full-year range was raised (HLIO). Margin down, demand down and pull-forward/one-time are secondary (`cautions`): alone they are listed and give no penalty (the verdict is not negative); with (1) or (2) they add points. Evidence: on identical text the model returned the same components 28 of 28 times (7 stocks x 4 runs); the earlier dry-run vs apply flips (7 of 24) came from different input text (input sizes differed, e.g. XPEL 1,964 vs 13,144 chars). Each signal stores `input_sha` (fingerprint of the exact text) and `input_chars`. Under the old "any component" rule ENS (margin down only), PSIX and HRMY were negative; now neutral. The model's own verdict is kept as `model_verdict`. Reason: HLIO dry run 2026-11-25 (2 runs) returned consensus below + margin down with model verdict neutral, which charged 0; now -2.93 on 2026-11-22 (9 points × 0.75 × (1 - 17/30)), 0 from 2026-12-05. Points: guidance lowered vs prior 6, below consensus 5, margin down 4, demand down 3, pull-forward/one-time 2. `decay = max(0, 1 - days since event_date / 30)`. Negative only (no bonus), a separate term so the positive recaps of the same release cannot dilute it. HLIO example (5+4+2 = 11 points, confidence 0.8): -8.8 on day 0, -4.4 on day 15, 0 from day 30. `LATEST` is a whole-item put, so `_carry_forward_guidance` copies the stored `guidance_signal` forward while it is inside the 30-day window. `guidance_signal` is written to `LATEST` every run and to `SCORE#{date}` only on the extraction day. Advisory fields `score_breakdown.guidance_penalty`/`guidance_detail` go to the S3 output only
- **News-vs-price divergence** (`price_signals.news_price_divergence`, advisory, never gates or scores): reads the stored final bars after the backfill. Flags when the articles published DURING the drop (from the close the 3-session return is measured from to the close it ends on; counted articles only, confidence-weighted, `drop_period_sentiment`) have sentiment > 0.3, and a 3-session return ≤ -10% (strong) or ≤ -7% with volume ≥ 2× the prior-20-bar mean (mild), looking back over the last 5 rolling windows (HLIO stayed lit 8 sessions). Written to `LATEST.news_price_divergence` only when flagged, so absence clears it
- **Order inside the handler:** backfill from LATEST → carry guidance → ledgers → descriptions → SIC → price-history backfill → `recompute_valuation_fields` → `stamp_first_seen` → `attach_eps_revision` → `calculate_investability_score` (single call site) → divergence → persist. Scoring runs after the canonical price exists.
- **Valuation recompute** (`shared/valuation.py`): P/E (price / `eps_ttm`), forward P/E (price / `eps_ntm`), PEG (forward P/E / (`est_lt_growth` × 100)), P/FCF, P/S and `target_price_upside` ((target - price) / price) are recomputed from the stored inputs on the newest final bar close (`valuation_price`, `valuation_as_of`). The P/E (vs `pe_industry_median`), PEG <= 1.0 and P/FCF < 20 hard filters are re-evaluated with the same rules as Step 4 (`recheck_hard_filters`, tested equal to `screen_stock`). A stock that now fails gets `passes_screen` False (GRACE) and `valuation_failed` names the filters. A legacy item with none of the Step 3 inputs is left unchanged and has no `valuation_price`
- **Analyst events** (`shared/analyst.py`): `first_seen` stamps live in `LATEST.analyst_seen` ({`firm|date|to`: date}) because Step 3 rewrites `analyst_actions` without them. The first run with no `analyst_seen` stamps the event date, so rollout sends no alert burst
- **EPS revision** (`shared/estimates.py`): from the `SCORE#` `estimates` snapshots, baseline = newest snapshot dated on or before today-7 / today-30, periods matched by fiscal period end. Stored on LATEST as `eps_revision` {fy1_7d, fy2_7d, fy1_30d, fy2_30d, base_7d_date, base_30d_date, new_cut} (percent). Computed only when today's snapshot was fetched today (New York date)
- `calc_version` = 2 is written on every LATEST. Step 3 fields are carried forward from LATEST when a stock's FMP calls failed (`CARRIED_LATEST_FIELDS`)
- **No stored `fundamental_score` is read (round 4).** `backfill_from_latest` copies only descriptive fields and the dated groups. If Step 4 gave the stock no score today, `fundamental_score` is None and `calculate_investability_score` returns `investability_score` None with `score_breakdown.not_computable = "fundamental_score"` (the risk ledger is still kept). A None is stored as an absent key (LATEST and SCORE# are whole-item writes), never as 0 and never as yesterday's number. Step 7 also sets the score to None when its own gate cleared a hard-filter input (`stale_failed`) or the price (`price_stale`). `revenue_accel_underpriced` becomes False when `est_lt_revenue_growth`, `revenue_growth_yoy` or `price_to_sales` was cleared or is None (`reset_revenue_accel_flag_on_missing_input`), so the +5 bonus never rests on a missing value. Ranking: a stock with no investability sorts last and is in no high/moderate/low list; metadata `not_computable`, `not_computable_count`
- Computes portfolio signals (green/yellow/red) for owned stocks
- **Reasoning:** Single step that combines fundamental + sentiment + competition into one actionable score, persists everything for the dashboard, and maintains the risk lifecycle.

**Step 8 — Alert Checker** (instant)
- Detects: new passers, dropped stocks, sentiment crashes, risk flags, grace expiry
- ACTIVE → GRACE (30 days) → removed (full cleanup)
- A stock with no investability (None) gets no `investability_warning` and its `new_passing` message says "Score: not computable"
- Analyst alerts (`check_analyst_alerts`): `analyst_downgrade` (medium; high when 2+ downgrades have `first_seen` in the last 7 days), `target_cut` (medium, cut event first seen today), `eps_revision_cut` (medium, `eps_revision.new_cut`)
- Sends email via SNS if thresholds breached
- **Reasoning:** Lifecycle management ensures stale stocks don't persist forever. Alerts notify the user of material changes between dashboard visits.
### Data Sources & Rate Limits

| Source | What | Rate Limit | Status |
|--------|------|-----------|--------|
| SEC EDGAR (companyfacts, form index, submissions + 8-K archive) | Fundamentals (4,389 companies on 2026-12-01; universe from the form index); earnings releases for guidance (Step 5) | 10 req/s | ACTIVE |
| Polygon.io Grouped Daily | ALL US stock prices in 1 call | 5 req/min | ACTIVE |
| FMP /stable (profile, ratios-ttm, financial-growth, analyst-estimates, price-target-news, grades, historical-price-eod/full, news/stock) | Enrichment, analyst data, price bars, news | Step 3 limiter 4 req/s (chosen value; the FMP plan limit is NOT CHECKED) | ACTIVE |
| TickerTick | News articles (earnings/divergence/under-covered stocks, max 45 calls/run) | 10 req/min | ACTIVE |
| Bedrock Claude Haiku 4.5 | Sentiment analysis | Pay per token | ACTIVE |
| Alpha Vantage | — | — | INACTIVE (25/day too few) |
| Twelve Data | — | — | INACTIVE (replaced by Polygon) |

### AWS Resources

| Resource | Name/ID |
|----------|---------|
| AWS Account | 116488731375, us-east-2 |
| AWS Profile | stock-screener |
| CloudFormation Stack | StockScreenerStack |
| S3 Bucket | stock-screener-raw-data-116488731375 |
| DynamoDB Table | stock-screener-data |
| DynamoDB GSI | tracking-status-index (PK: tracking_status, SK: last_updated) |
| Step Functions | stock-screener-pipeline |
| EventBridge Scheduler | stock-screener-daily-trigger (cron(0 17 ? * MON-FRI *), America/New_York; replaced the UTC-only Events rule, which ran at 3 PM EST in winter) |
| SNS Topic | stock-screener-alerts |
| API Gateway | https://kw8mlahpj2.execute-api.us-east-2.amazonaws.com/prod/ |
| Lambda (Step 1) | stock-screener-fundamentals-fetcher |
| Lambda (Steps 2 & 4) | stock-screener-filter |
| Lambda (Step 3) | stock-screener-price-enrichment |
| Lambda (Step 5) | stock-screener-news-fetcher |
| Lambda (Step 6) | stock-screener-sentiment-analyzer |
| Lambda (Step 7) | stock-screener-score-calculator |
| Lambda (Step 8) | stock-screener-alert-checker |
| Lambda (API) | stock-screener-api |
| Amplify Hosting | d2ned6rk557ndc (https://main.d2ned6rk557ndc.amplifyapp.com) |

### SSM Parameters

| Service | SSM Path | Status |
|---------|----------|--------|
| Polygon.io | /stock-screener/polygon-api-key | ACTIVE |
| FMP | /stock-screener/fmp-api-key | ACTIVE |
| Alpha Vantage | /stock-screener/alpha-vantage-api-key | INACTIVE |
| Twelve Data | /stock-screener/twelve-data-api-key | INACTIVE |

### DynamoDB Schema (Single-Table)

| PK | SK | Purpose |
|----|----|---------| 
| STOCK#{ticker} | LATEST | Current scores + all fundamentals + profile (overwritten daily) |
| STOCK#{ticker} | SCORE#{date} | Historical score snapshot (one per day). Also `guidance_signal` (only on the extraction day), `price_as_of`, `estimates` (analyst-estimate snapshot map), `estimates_as_of` (New York date of the FMP fetch) |
| STOCK#{ticker} | TRACKING | Tracking status (ACTIVE/GRACE/MANUAL). Holds first_tracked, last_passed, grace_start, and for manual marks mark_price+mark_date. NOTE: BOTH Step 7 (score-calculator) and Step 8 (alert-checker) rewrite this item every run and MUST preserve first_tracked, mark_price/mark_date, AND grace_start — else "Since Mark" resets or GRACE stocks never expire. grace_start = day it entered GRACE; the 30-day removal clock counts from it (cleared on passing, stamped once on failing) |
| STOCK#{ticker} | ARTICLES | Up to 10 analyzed articles (newest first, scored preferred) with per-article risk flags, `scored`, `duplicate_of` (overwritten daily) |
| STOCK#{ticker} | TRACK_HIST#{unmark_ts} | Closed manual-tracking stint: mark_date, mark_price, unmark_date, unmark_price, change_pct. record_type=TRACK_HIST. Persisted on unmark, never overwritten |
| PRICE_HISTORY#{ticker} | DAILY | 30-day OHLCV FINAL bars only (overwritten when refetched). Also `last_final_date`, `fetched_at` (ISO UTC), `to_date` (= newest bar date). `last_backfill` is no longer written |
| INDUSTRY_AVG#{industry} | METRICS | Industry median benchmarks (overwritten each pipeline run) |

**GSI**: `tracking-status-index` (PK: tracking_status, SK: last_updated, projection: ALL)

**LATEST item fields**: symbol, company_name, company_description, logo, weburl, sector, industry, sic_industry, price, market_cap, investability_score, fundamental_score, sentiment_score, sentiment_confidence, sentiment_scored_count, sentiment_article_count, guidance_signal (map: the guidance_* components, verdict, confidence, analyst_actions, key_quotes_or_numbers, evidence_fields_present, event_key/event_date, extracted_at/extracted_on, extraction_count, input_chars, input_titles, model; about 1.5-2.5 KB; kept 30 days after the event), news_price_divergence (only when flagged: flag/tier/return_3d/return_1d/volume_ratio/sentiment/as_of/trigger_date; returns are fractions), hhi_score, competition_score, competition_reasoning, failed_filters (only on a not-passing stock: names of the hard filters it fails, `stale:<element>` for a stale hard input, `price_stale`), risk_flags (ledger: list of objects with flag/first_seen/last_seen/days_active), passes_screen, tracking_status, pe_ratio, forward_pe, peg_ratio, price_to_fcf, debt_to_equity, quick_ratio, interest_coverage_ratio, operating_margin, eps_growth_yoy, revenue_growth_yoy, est_lt_growth, analyst_recommendation, analyst_target_price, target_price_upside, institutional_transactions, last_updated.
**Calc-version-2 LATEST fields** (Step 3 writes, Step 7 carries and recomputes): `calc_version` (2), `eps_ttm`, `eps_ntm`, `eps_ntm_basis` (blend|fy1), `pe_ratio_fmp` (display only), `pe_industry_median` (the P/E screening threshold; legacy items carried it as `pe_industry_q1`, which Step 7 maps to the new name on read), `fcf_per_share_fmp`, `revenue_per_share_fmp`, `screen_price`, `screen_price_source`, `valuation_price`, `valuation_as_of`, `valuation_failed`, `estimate_thin`, `eps_growth_fy`, `revenue_growth_fy`, `growth_fy_period`, `eps_growth_basis`, `revenue_growth_basis`, `analyst_firm_count`, `analyst_grades`, `analyst_actions`, `grades_unmapped`, `analyst_target_count`, `analyst_targets`, `analyst_target_changes`, `analyst_seen`, `eps_revision`, `shares_implied`, `estimates`. `SCORE#{date}` also keeps `analyst_recommendation`, `analyst_target_price`, `target_price_upside`, `forward_pe`, `analyst_actions`, `analyst_target_changes`, `eps_revision`, `valuation_price`.

### API Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | /stocks | All tracked stocks with latest scores (sorted by investability) |
| GET | /stocks/{ticker} | Full stock detail (profile + fundamentals + sentiment). Returns the LATEST item as stored, so every field above reaches the UI untouched (`tests/test_api_analyst_passthrough.py`) |
| GET | /stocks/{ticker}/history | Score history time series (for trend charts) |
| GET | /stocks/{ticker}/prices | 30-day OHLCV price bars (for sparkline + trend) |
| GET | /stocks/{ticker}/news | Live news from TickerTick |
| POST | /stocks/{ticker}/track | Mark a stock to track. Snapshots current closing price (mark_price) + mark_date |
| DELETE | /stocks/{ticker}/track | Unmark a stock. Persists a TRACK_HIST# record with % change (mark → unmark) and returns it. A stock that is not ACTIVE and not in the portfolio is removed with all its data except TRACK_HIST# (`removed_from_dashboard`); before, its LATEST row kept it on the dashboard and the next run revived it (RAMP, 2026-12-02) |
| GET | /track-history | All closed manual-tracking stints with their % change (newest first) |
| GET | /industries | Industry median benchmarks (from SEC SIC data) |
| GET | /pipeline/status | Pipeline summary (active/grace/manual counts; `total_tracked` is their sum; follows query pagination) |

### Frontend (React + TypeScript, Vite 8)

Located at `frontend/`. Deployed to Amplify: https://main.d2ned6rk557ndc.amplifyapp.com
Deploy script: `./scripts/deploy_frontend.sh`

Layout: Filters (collapsible top bar) → 2-column (table + detail panel)

Components:
- `App.tsx` — Layout, filter sliders at top, fetches trends for all stocks on load
- `StockTable.tsx` — `Target $` column (value and firm count, e.g. `$77.50 (2)`, `thin` badge when `analyst_target_count` is 1 or `estimate_thin` is non-empty, tooltip with `valuation_as_of`; sorts by value). Signals column also shows A▼ (downgrade, 30 days), T▼ (target cut of 10%+, 30 days), E▼ (FY1 EPS revision of -3% or lower). All metrics + 30d trend column + risk badges (Risk column holds only risk-flag badges) + ICR override badge + a separate `Signals` column right after Risk (sortable by active-signal count; one left-aligned row, DIV then G▼, so every badge starts at the column's left edge; `SignalsCell.tsx`, `buildSignalSlots` in `utils/signals.ts`) holding the `DIV` badge (price-vs-news divergence, red strong / amber mild, tooltip "Price fell X% in 3 days while news is positive: check why") + `G▼` marker (negative earnings guidance, tooltip lists the components). One row per stock. Extra columns: "Since Mark" (live % since manual mark), "Track" (☆/★ mark toggle), "Trade" (Buy / ✕ remove). NEW stocks (first tracked today) float to top.
- `TrackHistory.tsx` — Closed manual-tracking stints, grouped by stock. Top row per stock (stint count + avg % change), expandable to a nested table of individual mark→unmark stints. Hidden when no history exists.
- `PriceSparkline.tsx` — 30-day close line in the detail panel. Hovering shows the nearest bar's weekday, date, close and 1-day change plus a marker (`nearestBarIndex`, `barReadout`; `__tests__/PriceSparkline.test.tsx`)
- `StockDetail.tsx` — Two tabs:
  - Overview: Analysts block (valuation price and date, EPS/revenue growth basis, newest grade per firm, 90-day actions, target and target changes, thin fields, EPS revisions 7d/30d, "No analyst rating in the last 12 months" when None; `utils/analyst.ts`), Company profile, score cards (sentiment card shows "scored n of m articles" and confidence), sparkline chart, divergence banner, Guidance block (components, analyst actions, quotes, event date, age), risk flags (with ledger metadata), news (unscored articles greyed with a "not scored" tag and the raw snippet instead of the model summary, per-article confidence, grey 0 badge for a genuinely scored 0)
  - Metrics Guide: Industry comparison (real medians from SEC SIC data), scoring methodology, metric definitions with interpretation
- `ScoreHistoryChart.tsx` — Score history as one responsive SVG (viewBox 340x80, bar width = W/n, 1px gap, no min-width, so it cannot overflow). Range buttons 30D/90D/1Y/All by calendar span from the newest snapshot (a button that repeats a shorter range is hidden); windows over 120 points show the last snapshot per ISO week. Heading `Score History (N snapshots, since DATE)`; date labels at first/middle/last; `<title>` tooltip per bar. Logic in `utils/history.ts`
- `FilterSliders.tsx` — Client-side re-filtering with D/E override note ("or ICR > 3.0x")
- `MetricsGuide.tsx` — Industry averages (fetched from API), metric definitions with exact formulas, scoring formulas (analyst and EPS-revision caps), analyst data rules, price basis
- `utils/signals.ts` — divergence message, guidance lines/tooltip, `isArticleScored` (legacy items without `scored` fall back to `relevant`)
- `utils/trends.ts` — calculateTrend: changePercent, consecutiveDown/Up, isFalling/isStabilizing/isRecovering

### Screening Filters Config

Source of truth: `shared/config/screener-filters.json`

**Hard Filters (8 total, ~100% EDGAR+Polygon coverage):**
| Filter | Type | Threshold | Data Format | Source |
|--------|------|---------|-------------|--------|
| pe_ratio | max | Industry median (50th pctile) | ratio | `screen_price` ÷ EDGAR TTM EPS (`eps_ttm`); Step 7 re-checks it on the canonical bar close. The threshold is held in `pe_industry_median` (renamed from `pe_industry_q1`). The 25th percentile is still persisted as `pe_lower_quartile` in `INDUSTRY_AVG` for display and the `P/E < Q1` dashboard toggle only |
| peg_ratio | max | 1.0 | ratio | FORWARD PEG = forward_pe ÷ (est_lt_growth × 100). Both sides forward-looking. None (fails) if no positive forward P/E or forward growth, including when thin coverage (under 2 analysts) emptied either input |
| price_to_fcf | max | 20 | ratio | market cap ÷ FMP whole-company free cash flow (TTM), price ÷ FMP FCF per share as fallback; missing or <= 0 fails. Re-checked in Step 7 |
| debt_to_equity | max | 1.0 (or ICR > 3.0) | ratio | EDGAR: (Liabilities - LiabilitiesCurrent) / Equity |
| quick_ratio | min | 1.0 | ratio | EDGAR |
| operating_margin | min | 0% | percent_as_decimal | EDGAR: OperatingIncomeLoss / Revenue |
| eps_growth_yoy | min | 0% | percent_as_decimal | EDGAR TTM vs prior TTM |
| est_lt_revenue_growth | min | 0% | percent_as_decimal | FMP analyst-estimates (forward revenue CAGR). Enrichment-dependent: skipped in Step 2 pre-screen (no FMP data yet), applied strictly in Step 4 (missing = FAIL) |

**Note on revenue growth:** As of the forward-revenue-growth swap, the hard filter is `est_lt_revenue_growth` (forward-looking analyst revenue CAGR), NOT trailing `revenue_growth_yoy`. Trailing `revenue_growth_yoy` is still computed from EDGAR and stored on the stock (used for the operating-margin override "rev growth > 20%" and displayed on the dashboard), but it is no longer a pass/fail filter. Rationale: a value investor cares whether the business is expected to keep growing, not just whether it grew last year. Missing forward estimate = FAIL (can't invest on absent forward data).

**Soft Filters (applied if data exists, skipped when FMP has no qualifying value):**
| Filter | Type | Threshold | Source |
|--------|------|---------|--------|
| est_lt_growth | min | 0% | FMP analyst-estimates (2+ analysts) |
| analyst_recommendation | max | 3.0 | FMP grades (newest grade per firm, 12 months) |

**Deferred (no free data source):**
| Filter | Reason |
|--------|--------|
| target_price_upside | Computed in Step 7 and displayed; the threshold filter stays deferred |
| institutional_transactions | No reliable free source |
| sentiment_score | Applied post-scoring in Step 6/7, not in screen |

### Investability Score Formula

```
investability = (0.6 × fundamental_score) + (0.25 × sentiment_normalized) + (0.15 × competition_normalized) + risk_penalties + guidance_penalty + analyst_adjustment + eps_revision_adjustment + rev_accel_bonus

guidance_penalty: 0 to -15, see Step 7 (negative earnings-guidance verdict only, × confidence × 30-day decay). Never positive.

analyst_adjustment: [-8, +3]. Events in the last 30 days, each scaled by decay d = max(0, 1 - age_days / 30):
  downgrade -2.0 × d each (downgrades total >= -6); upgrade +1.0 × d each (upgrades total <= +3);
  target cut (pct <= -10) -1.5 × d each (cuts total >= -3); target raise (pct >= +10) +0.5 × d each (raises total <= +1).
  Total clamped to [-8, +3]. Example: a downgrade 14 days old = -2 × (1 - 14/30) = -1.07.

eps_revision_adjustment: [-5, +2]. r = min(fy1_7d, fy1_30d) (None ignored).
  r <= -3 -> max(-5, r / 2) (-10% gives -5); else fy1_30d >= 5 -> min(+2, fy1_30d / 5); else 0.
  Needs 2+ FY1 analysts in both snapshots, else None and no adjustment. Example: -1.96% -> 0.

rev_accel_bonus: +5 flat when revenue_accel_underpriced flag is set (fwd rev growth > trailing AND P/S < industry median). Clamped into [0,100].

fundamental_score: 0-100
  Per filter: 0 = at threshold (barely passed), 1.0 = best possible
  For percent_as_decimal filters: value × 100 before comparing to config ranges
  Final = average(per_filter_scores) × 100

sentiment_normalized: 0-100
  = 50 + (raw_sentiment × 50 × confidence)
  Where raw_sentiment is -1 to +1, confidence is 0 to 1
  Neutral (no news or low confidence) = 50

competition_normalized: 0-100
  = (5 - competition_score) × 25
  Where competition_score is 1-5 (1=dominant, 5=fragmented)
  Maps: 1→100, 2→75, 3→50, 4→25, 5→0
  
risk_penalties: applied from risk flag ledger (see below)
Final: clamped [0, 100]

Range verification:
  Max: (0.6 × 100) + (0.25 × 100) + (0.15 × 100) = 100 ✓
  Min: 0 (clamped) ✓
  Neutral midpoint: (0.6 × 50) + (0.25 × 50) + (0.15 × 50) = 50 ✓
```

### Competition Score (Competitive Landscape Rating)

**Two-stage assessment:**
1. **HHI (Herfindahl-Hirschman Index)** — computed in Step 2 from EDGAR revenue data grouped by SEC SIC industry. Measures market concentration. Mapped to 1-5 scale.
2. **Claude adjustment** — per-stock Claude call in Step 6 receives the HHI score + article summaries and adjusts based on actual moat, niche dominance, switching costs, and recent competitive dynamics from news.

**HHI → Score mapping:**
| HHI Range | Score | Meaning |
|-----------|-------|---------|
| ≥ 4000 | 1 | Very concentrated (near monopoly) |
| 2500-3999 | 2 | Concentrated (few players) |
| 1500-2499 | 3 | Moderate concentration |
| 750-1499 | 4 | Competitive |
| < 750 | 5 | Highly competitive (fragmented) |

**Claude adjustment prompt includes:**
- **AI disruption threat** — how easily the company's core offerings can be replicated/replaced by others using AI. Easily-copied software/content/routine digital services push the score toward commoditization (higher = more competitive); proprietary data, regulatory barriers, physical assets, network effects, and high switching costs are treated as AI-resilient. Instructed to weigh both erosion and resilience, not blindly penalize AI exposure. Returns an `ai_threat` field (low/moderate/high) and must explain in reasoning how AI threat factored in.
- Warning that SEC SIC categories are broad (company may dominate a niche within a broadly classified industry)
- Warning that training data may not reflect recent market entries/exits — consider news
- Request to assess moat, switching costs, brand, network effects, regulatory barriers

**Stored in DynamoDB LATEST:** `hhi_score` (raw), `competition_score` (Claude-adjusted), `competition_reasoning`, `ai_threat` (low/moderate/high)

**Frontend display:** Shows both scores when they differ (e.g., "3→2"), color-coded green (1) to red (5), tooltip shows reasoning.

### Risk Flag System

**Constrained flag list** (Claude can ONLY return these 8 flags):
| Flag | Penalty | Category |
|------|---------|----------|
| fraud_allegation | -35 | Uncertain (persists) |
| SEC_investigation | -30 | Uncertain (persists) |
| accounting_irregularity | -25 | Uncertain (persists) |
| regulatory_risk | -15 | Uncertain (persists) |
| lawsuit | -10 | Uncertain (persists) |
| revenue_risk | -15 | One-time (decays over 5 days) |
| management_departure | -10 | One-time (decays over 5 days) |
| product_recall | -10 | One-time (decays over 5 days) |

**Risk Flag Ledger** (tracked over time in DynamoDB):
- Each flag stored with: `flag`, `first_seen` (article publication date), `last_seen`, `days_active`
- `first_seen` uses the article's publication date (not pipeline run date) so time-decay starts when the market reacted
- Uncertain flags: full penalty persists until flag expires (no decay)
- One-time flags: penalty decays linearly to 0 over 5 days from `first_seen`
- `last_article_date` = publish date of the newest article carrying the flag (from `risk_flags_with_dates.latest_article_date`). A flag leaves the ledger 14 days after that date (`FLAG_EXPIRY_DAYS` = `NEWS_MAX_AGE_DAYS`), so no penalty rests on an article older than the scoring window. Before this change the clock ran from `last_seen`, which moves to the run date whenever any article in the batch carries the flag, and the batch had no age filter: an article of any age (the 2026-11-20 run had one 91 days old) kept the flag alive, and the flag stayed 14 more days after the last such run. Legacy ledger entries without `last_article_date` keep the `last_seen` rule until they are re-confirmed
- `risk_flags` in DynamoDB LATEST is now a list of objects (not strings)

### Data Freshness: News, Sentiment, Competition, Risk Flags

User rule: "I don't want any stale data. All data should be recent to inform investment decisions. Same with news articles." Dates below: today Sunday 2026-11-22, latest session Friday 2026-11-20, next run Monday 2026-11-23 17:00 ET.

| Element | As-of stored | Max age | Enforced in |
|---|---|---|---|
| News article | `published_at` (per article), `news_as_of` (Step 5 run time) | 14 days (scoring); 30 days for earnings-titled evidence of a 30-day event, never scored | Step 5 `split_by_freshness`; Step 6 `calculate_aggregate_sentiment`; Step 7 `select_articles_to_store(now=)`; API `get_stock_news` |
| Sentiment | `LATEST.sentiment_as_of` (NY date), `sentiment_newest_article_at`, `sentiment_max_age_days`, `sentiment_scored_count` | Built only from articles at most 14 days old; none left = 0.0 score, 0.0 confidence | Step 6; audit `audit_news` |
| ARTICLES item | `as_of`, `max_age_days`, `last_updated` | 14 days per article at write time; item rewritten every run, also when empty | Step 7 persist (always writes); API re-applies the window at read time |
| Risk flag | `last_article_date`, `last_seen`, `first_seen` | 14 days after the newest article carrying it | Step 7 `build_risk_flag_ledger` |
| Competition | `LATEST.competition_as_of`, `competition_source` (`claude` / `hhi_fallback` / `none`) | Re-assessed every run from fresh articles; industry HHI at most 7 days old (`HHI_MAX_AGE_DAYS`), else not used and the score comes from the model alone, or None (neutral 50) when the call fails | Step 6 `fresh_hhi_by_industry`, `assess_competition` |

**Why 14 days (measured on the 2026-11-20 Step 5 output, 83 stocks, 724 articles, run at 22:24 UTC):** age median 7.5 days, p90 15.9, max 91.2, 0 undated. Share of articles kept and stocks left with no fresh article: 3 days 28.5% / 27 stocks; 5 days 44.6% / 11; 7 days 47.0% / 10; 10 days 62.7% / 7; **14 days 78.0% / 3**; 21 days 95.0% / 0; 30 days 97.9% / 0. Recency weight (half-life 4 days) is 0.297 at 7 days, 0.088 at 14 days and 0.050 at 17.3 days, so an article past 14 days adds under 9% of a fresh article's weight but, with the 0.05 floor, would never leave the score. 7 days would drop 53% of articles and neutralise 10 of 83 stocks; 14 days neutralises 3 and matches the flag-expiry and one-time-flag decay windows. Re-scoring the stored 2026-11-20 analyses with the 14-day rule changes the sentiment of 20 of 83 stocks by more than 0.05 or to neutral (largest: VVX, SPSC, STRA, FLOC, EPAM, NATR, XPEL, ACIW).

**Why 30 days for earnings evidence:** the guidance penalty decays to zero on day 30 and Step 6 extracts guidance once per event, deferring beyond 12 calls a run. An event whose extraction is deferred needs its transcript or release for up to 30 days. In the 2026-11-20 output 9 earnings-titled articles for 4 stocks were 15-30 days old; none of the 30 events was older than 14 days. These articles are kept as `evidence_only` and never scored or shown.

**Carry-forward audit (Step 7):** sentiment, competition and articles are not carried from LATEST (rewritten from Step 6 each run). `guidance_signal` is carried only while `guidance_is_current` (30 days from the event). The risk ledger is carried and ages by article date (above). Every other carried value is covered by "Data Freshness: Carried-Forward Values" below.

**UI:** every article row shows its age and date ("3d ago (Nov 19)"; "undated" and "older than 14d" are labelled); the sentiment card caption shows the newest scored article's age and the as-of date, or "no fresh news (14d window): neutral"; with no article the list says so; the Comp tooltip shows `competition_as_of` and a fallback note.

**Audit:** `scripts/audit_data_integrity.py` `audit_news` flags (HIGH/MED): missing or more than 4-day-old `sentiment_as_of`/`competition_as_of`; a stored article that is undated or was more than 14 days old when the item was written; an ARTICLES item more than 4 days old; non-neutral sentiment with `sentiment_scored_count` 0; `scored_count` > 0 with no stored scored article; a risk flag whose `last_article_date` was more than 14 days before the write.

### Data Freshness: Market and Fundamental Data

User rule: "I don't want any stale data. All data should be recent to inform investment decisions." Dates: today Sunday 2026-11-22, latest session Friday 2026-11-20. Single source of the numbers: `lambdas/shared/freshness.py` (vendored byte-identical into enrichment, stock-screener, score-calculator, api, fundamentals-fetcher, sentiment-analyzer). Each element has an as-of date stored beside the value, a maximum age, and a gate: a value past its age, or with no as-of date, is set to None. A hard filter that needs it fails (Missing Data = FAIL); the UI shows the date instead of the number.

| Element | As-of stored | Max age | Enforced in |
|---|---|---|---|
| Price and bars | `price_as_of` (newest final bar date), `last_final_date`, `fetched_at` | 4 days | Step 7 `backfill_price_history` (`_apply_price_age`): older than 4 days or undated: `price` and `market_cap` None, `price_stale` true, `price_as_of` kept; `recompute_valuation_fields` then clears P/E, forward P/E, PEG, P/FCF, P/S, upside and fails the screen |
| Screening price (Polygon) | `price_date` (trading day), `screen_price_as_of` | 4 days | Step 3 `fresh_prices`: prices older than 4 days are not used at all |
| EDGAR fundamentals and TTM | `period_end` (end of the company's latest reported quarter) | 180 days | Step 1 `_apply_period_end` drops stocks with an older or missing `period_end`; Step 2/4 `apply_fundamentals_freshness` (no `period_end` or older: cannot pass); Step 7 gate clears `eps_ttm`, `pe_ratio`, `eps_growth_yoy`, `revenue_growth_yoy` |
| FMP ratios (D/E, quick ratio, margin, ICR, FCF and revenue per share) | `fmp_ratios_as_of` (fetch day; ratios-ttm carries no period date: checked in the recorded fixtures) | 4 days | Step 7 gate clears the ratios and the per-share inputs; fails the screen |
| FMP profile, `shares_implied`, market cap | `fmp_profile_as_of` | 4 days | Step 7 gate clears `shares_implied` and `market_cap` |
| Analyst estimates (forward EPS, forward P/E, PEG, LT growth, revenue growth) | `estimates_as_of` (fetch day; `estimates.fetched_at`) | 4 days | Step 7 gate; fails the screen |
| FMP annual growth fallback | `growth_fy_period` (fiscal year end) | 400 days | Step 3 (existing) and Step 7 gate |
| Analyst grades | `grades_as_of` (fetch day); each grade has its date, newest per firm within 365 days | fetch 4 days; grade 365 days | Step 7 gate clears rating, grades, actions (soft filter: no fail) |
| Price targets | `targets_as_of` (fetch day); each target has its date, newest per firm within 90 days | fetch 4 days; target 90 days | Step 7 gate clears target, changes, upside |
| Guidance | `guidance_signal.event_date` | 30 days (carried while younger than 30) | `guidance_is_current` |
| Industry P/E median | `pe_industry_as_of` (price day it was computed on) | 4 days | Step 7 gate clears it and fails the screen |
| Industry HHI | `hhi_as_of` (`INDUSTRY_AVG.last_updated`) | 7 days | Step 6 `fresh_hhi_by_industry` |
| Industry averages (Metrics Guide) | `INDUSTRY_AVG.last_updated`; `/industries` returns `as_of`, `stale`, `max_age_days` | 7 days | UI label; audit |

**Why these numbers.**
- 4 days (price, FMP fetches, industry P/E): the pipeline runs every trading day at 17:00 ET. A Friday run is still the newest valid input on Tuesday after a Monday holiday (the market gate skips the holiday). One day more means a missed run.
- 180 days (EDGAR): a 10-Q is due 40-45 days after the quarter; a 10-K is due up to 90 days after the fiscal year end. A company on a September fiscal year has its June quarter as latest until late December (about 145 days on 2026-11-22). 90 + 90 = 180 keeps those and drops companies that stopped filing. Measured on 2026-11-22 over the NetIncomeLoss frames CY2026Q1-Q3 and CY2025Q4: 5,599 companies, newest period older than 90 days 914, 135 days 697, 180 days 273, 240 days 48. 273 companies are therefore dropped; none of the 86 tracked stocks that have a frame row is among them. Foreign filers (20-F/40-F) follow the same rule: a 20-F is annual, so on 2026-12-01 the tracked NTB, YALA, CHA, NICE, TUYA, WB, MNDY, WSE, ZTO and BZ have no periodic report filed in the last 180 days and are not in Step 1 (fundamental score not computable). RAMP (LiveRamp) filed Form 15 on 2026-11-12 (deregistration) and is gone from SEC's ticker list.
- 400 days: one fiscal year plus 35 days to file (existing rule).
- 7 days (HHI, industry averages): recomputed in Step 2 every run; 7 covers a long weekend plus one missed run.

**Where the values come from at read time.** The pipeline checks at write time; the API (`attach_staleness`) checks again at read time against today and returns `data_staleness`, so a row that aged because a run was missed shows STALE in the UI. The API does not null values at read time; the UI shows the flag and the date.

**Per-endpoint as-of stamping.** `_fetch_fmp_bundle` records which of the six FMP calls succeeded (`fetched`); `enrich_with_fmp` stamps a `*_as_of` date only for a call that succeeded. A value kept from an earlier run therefore keeps its own older date, and Step 7 clears it when that date passes the limit.

**UI.** Table price cell: the close with `title` "Close as of Nov 20 (2d ago)"; "stale" when the price was cleared; a warning mark when the stored price aged. StockDetail "Data as of": one row per element (price, financials quarter end, ratios, profile/shares, estimates, grades, targets, industry P/E median, guidance, HHI) with STALE marks and the list of what the pipeline cleared. Metrics Guide: industry medians show their computed day and STALE after 7 days, plus a limits note.

**Audit:** `audit_freshness` flags every stored element older than its limit, any element with data and no as-of date, and `price_stale`; `audit_industry_avg` flags INDUSTRY_AVG items older than 7 days. Rows written before the as-of fields existed are reported (MED) until the next pipeline run rewrites them.

**Carry-forward:** see the next section.

### Data Freshness: Carried-Forward Values

Step 7 rewrites LATEST whole, so a stock whose fetch failed today, or that bypassed Steps 2-4 (GRACE), gets values copied from the previous LATEST (`_carry_forward_enrichment`, `backfill_from_latest`, `_carry_forward_guidance`). Single source: `freshness.CARRY_GROUPS`, `CARRY_EXEMPT`.

Rules (each has a frozen-time test in `tests/test_carry_forward_freshness.py`):
1. A group is copied only when none of its anchor fields has a value today. A group never mixes two fetch days (before: a missing `est_lt_growth` was filled from yesterday while `eps_ntm` came from today).
2. Only while the stored as-of is within the group's maximum age. A stored value with no as-of date is not carried.
3. Always with the stored as-of date. Before: when today's call succeeded and returned nothing, today's date was stamped beside yesterday's value.

| Carried group | As-of carried | Max age | Reason |
|---|---|---|---|
| EDGAR (`eps_ttm`, `pe_ratio`, growth YoY and basis) | `period_end` | 180 days | same as the EDGAR rule |
| FMP ratios (per-share inputs, P/FCF, P/S, D/E, quick ratio, margin, ICR) | `fmp_ratios_as_of` | 4 days | refreshed every run for tracked stocks (Step 3); 4 = Friday run valid through Tuesday |
| Profile (`shares_implied`, `market_cap`) | `fmp_profile_as_of` | 4 days | `market_cap` was carried with no date |
| Estimates snapshot and derived fields | `estimates_as_of` | 4 days | |
| Grades, targets | `grades_as_of`, `targets_as_of` | 4 days | |
| Industry P/E median | `pe_industry_as_of` | 4 days | |
| Screening price | `screen_price_as_of` | 4 days | |
| FMP annual growth | `growth_fy_period` | 400 days | existing rule |
| `guidance_signal` | `event_date` | 30 days | penalty decays to 0 on day 30 |
| Risk-flag ledger | `last_article_date` | 14 days | see News |
| Sentiment, competition, ARTICLES | not carried | rewritten each run | |
| Description, logo, website, sector, industry | exempt | none | descriptive; feed no filter or score |

The Step 7 gate still runs after the carry and clears anything past its limit, so a value that gets through is at most the limit old. Alert-checker carries only TRACKING lifecycle fields (`first_tracked`, `mark_*`, `grace_start`, `last_passed`; dates of the user's tracking, not market data). Its `dropped_off` alert now states "data is stale" and lists `stale_failed` when the stock failed on stale data, instead of "no longer passes your value screen".

**`fundamental_score` is not a carried value (round 4, decided by the user's policy: no stale data).** It is recomputed by Step 4 every run for every tracked stock, ACTIVE, GRACE and MANUAL. A stock whose inputs are missing or stale has score None and its investability is not computable. UI: the table score cell shows a dash with the tooltip "Not computable: the fundamental score could not be calculated today (a screen input is missing or stale), so no investability score is shown."; the detail panel shows "n/a" with that reason (Investability) and "n/a: an input of the screen is missing or stale today" (Fundamental); the score-history chart shows a gap, not a low bar; the list sorts these stocks last; the API returns null scores and `score_not_computable` true. "Data as of" shows the run date of the score, or "not computable today". Audit: `audit_fundamental_score` flags a passing stock with no score (HIGH), a score with no as-of date or an as-of different from the row's New York write date, i.e. a carried score (MED), and notes a failing stock with no score (LOW).

**Round 4 close-out (measured 2026-11-22 on the 2026-11-20 data and live DynamoDB; numbers and method in `.agents/tasks/round4-closeout/measurements.md`):**
- **Closed:** the `fundamental_score` decision (never carried, see above); FCF with a missing capex; `eps_growth_yoy` / `revenue_growth_yoy` None-propagation; the first-run carry gap.
- **None growth.** Neither field is a hard filter. `revenue_growth_yoy` only feeds the operating-margin override, so a None means no override and a margin at or below 0 fails (265 stocks in the universe, none tracked). The pre-filter has no `_prefilter_peg` for a None EPS growth; Step 3 fills a None from FMP's fiscal-year growth only within 400 days (`*_growth_basis`); `is_revenue_accel_underpriced` is False when any input is None. Every consumer has a test (`tests/test_growth_none_propagation.py`, frontend `filters.test.ts`, `stocktable.test.tsx`).
- **First run after the as-of rollout.** 0 of 87 tracked LATEST rows have any as-of date or `calc_version`; without a refresh all 87 would lose 517 groups (edgar 87, fmp_ratios 87, fmp_profile 87, estimates 86, grades 87, targets 83). Step 3 refreshes every tracked stock, which stamps each group from the fetch (no date is inferred from `last_updated`), so Monday's run restores them. A stock whose FMP call fails or is deferred has that group None and is listed in `tracked_unrefreshed`. The audit labels an undated group on a row without `calc_version` 2 as `legacy_row_before_rollout` (still MED). Rollout order: deploy, `scripts/backfill_guidance.py --apply`, wait for the Monday 17:00 ET run, then `scripts/audit_data_integrity.py`.
- **Closed in round 5 (2026-12-01):** the 25 tracked stocks without an EDGAR source. Cause: the Step 1 universe (see Step 1) and the monthly foreign-filer file, whose job (`tag-discovery`, 600 s) timed out every month from 2026-09 to 2026-12 after 4,300 of 5,654 companies and caught its own error, so nothing alerted (file dated 2026-08-11). The file is retired: foreign filers are built daily in Step 1 like every other company. Now 68 of 79 tracked stocks are in Step 1 (58 on 2026-11-30); the 11 missing are the 10 foreign filers without a periodic report in 180 days and RAMP (deregistered). CXT and HRMY: CXT has an EDGAR FCF again (capex tags combined); HRMY has no capex tag and reaches FMP through the pre-filter change.
- **Open, NOT CHECKED:** FMP inputs of the 87 tracked stocks on Monday (about 522 calls); the full-screen result of CXT and HRMY on FMP data; `_refresh_latest_valuation` (Step 3, dropped tracked stocks) writes `pe_ratio` and `price_to_fcf` without their own as-of (Step 7 clears them if the dates are stale); FMP `ratios-ttm` and `profile` carry no period date; the API computes the age with `eastern_today()`, which is the Pacific date (between 21:00 and 24:00 Pacific the age can be one day lower than the New York date gives); the Bedrock cost of about 22% fewer analysed articles; the cause of 18 of 86 tracked stocks having estimates 5-11 days old; `cdk synth` / `cdk diff` (resource change recorded so far: `stock-screener-fundamentals-fetcher` Timeout 600 to 900 s).
### Interest Coverage Ratio (D/E Override)

```
ICR = Operating Income / Interest Expense (TTM, from EDGAR multi-tag merge)
Interest Expense tags: InterestExpense, InterestAndDebtExpense, InterestPaidNet
(3 reliable tags merged for ~3,400 company coverage vs 829 with single tag)
```
- Rule applied consistently at ALL 3 stages: Step 2 pre-screen, Step 3 enrichment pre-filter, Step 4 full screen
- If D/E > 1.0 (would normally fail), stock passes if ICR > 3.0
- Companies like CRM, META, MSFT now get the override (was broken before due to single-tag coverage)
- AAPL still fails (doesn't report interest expense in any EDGAR frame tag)
- Shown in table: D/E value in amber with "ICR✓" badge
- Filter slider shows "or ICR > 3.0x" note

### Industry Averages (Static Reference Map)

Architecture:
- `ticker_industry_map.json` in S3 (600KB, 9,075 tickers → 401 SEC SIC industries)
- Built once from SEC submissions API (one-time script, re-run monthly if needed)
- Step 2 (pre-screen) loads map, joins to all 5,097 stocks, computes medians per industry
- Persisted to DynamoDB as `INDUSTRY_AVG#{industry}` items (189 industries, min 5 stocks each)
- API endpoint: `GET /industries` returns all industry medians
- Frontend MetricsGuide matches via `sic_industry` field on each stock
- Metrics computed: debt_to_equity, quick_ratio, operating_margin, eps_growth_yoy, revenue_growth_yoy
- P/E median not available (requires prices which aren't in Step 1)

### Price History & Trend Detection

- Score calculator fetches 30-day OHLCV bars from FMP `/stable/historical-price-eod/full`
- Stored as `PRICE_HISTORY#{ticker}` in DynamoDB (one item per stock, ~19 trading bars)
- Skips the refetch only when the stored series is final and was fetched at/after 17:00 ET on the session date (`should_skip_backfill`); legacy items are refetched
- API endpoint: `GET /stocks/{ticker}/prices`
- Frontend calculates trends from bars:
  - `changePercent`: overall period change
  - `consecutiveDownDays`: sustained directional decline (not volatility)
  - `consecutiveUpDays`: sustained recovery
  - **FALLING**: 5+ consecutive down days OR -15% in 10 trading days
  - **STABILIZING**: Was falling (>10% decline in days 5-14 ago), last 1-2 days flat/up
  - **RECOVERING**: Was falling, now 3+ consecutive up days
- Table shows **daily change** column (last day %, color-coded), NOT 30d total
- Detail panel shows SVG sparkline chart with 30-day trend + state badge + day count
- Price fetching is batched (4 at a time) to avoid API throttling

### Price canonicalisation and bar finality

- `lambdas/shared/market_time.py` (vendored byte-identical into `score-calculator/`) is real America/New_York time, pure stdlib. `et_date.eastern_date` is PACIFIC despite its name; it is unchanged and still keys `SCORE#`, `first_tracked`, etc. At the 5 PM ET run time both give the same calendar date.
- A bar dated today is FINAL at/after 16:15 ET on a weekday (`BAR_FINAL_AFTER`). Step 7 stores only final bars, so no consumer needs to know about "provisional" bars. Holidays are handled as data (FMP returns no bar for them); no holiday list.
- `LATEST.price` = close of the newest final bar, `price_as_of` = that bar's date, `market_cap = shares_implied * price` when `shares_implied` is known. `shares_implied = profile.marketCap / profile.price` is set in enrichment only when both are positive (no Polygon fallback). Step 7 is the single writer of `LATEST.price`; `_refresh_latest_valuation` no longer writes it.
- Stocks never FMP-enriched since rollout keep their legacy `market_cap` beside the new `price` (residual gap, not audited).
- T-1 note: screening ratios (P/E, forward P/E, P/FCF, PEG, target upside) use the Polygon grouped-daily close for the last trading day (T-1), so after a 5 PM ET run they can be one session older than the displayed `price`. Pre-existing; not changed here.
- Estimate snapshots (`lambdas/shared/estimates.py`, vendored to `enrichment/` and `score-calculator/`): built from data enrichment already fetched (zero new FMP calls), stored in `SCORE#{date}` and `LATEST`. `eps_revision_pct` matches fiscal periods by period end. Not yet wired into any UI or alert.
- `scripts/repair_provisional_bars.py` repairs bars stored before the rollout (dry run by default; `--apply` only after 17:00 ET, conditional writes).

### GRACE Stock Lifecycle

- **ACTIVE**: passes today's filters. Refreshed daily (news, sentiment, prices, scores).
- **GRACE**: failed today but was previously ACTIVE. Still refreshed daily.
  - Step 5 (news-fetcher) reads GRACE stocks from DynamoDB and includes them alongside passers
  - They flow through Steps 5→6→7→8 getting fresh news, sentiment, scores, price history
  - No stock on the dashboard ever shows stale data
- **A marked stock is never removed (2026-12-23).** A stock with a manual mark (`mark_price` on its TRACKING row, the star) supersedes the lifecycle: passing = ACTIVE, failing = MANUAL (never GRACE, no `grace_start`, no removal clock), until the user unmarks it (unmark saves the `TRACK_HIST#` record and removes the stock from the dashboard). Step 7 writes the status (`_tracking_status`), Step 8 (`check_tracking_changes`, `check_absent_from_pipeline`) never sends a marked stock to GRACE or EXPIRED, and `update_tracking_in_dynamodb` refuses to delete a stock that has a mark (portfolio positions were already protected). Before this, only portfolio positions were protected: TCMD (marked 2026-10-01, GRACE since 2026-11-23) was due for deletion on day 30 with its mark and no history record; PSIX, NICE, CRTO and NVDA were also marked and on the clock (`tests/test_marked_stock_protection.py`)
- **After 30 days in GRACE**: stock is completely removed (LATEST, TRACKING, ARTICLES, PRICE_HISTORY all deleted)
- Grace period: 30 days (configurable via GRACE_PERIOD_DAYS or screener-filters.json)

### Analyzed Articles in DynamoDB

- Score calculator persists analyzed articles as `PK: STOCK#{ticker}, SK: ARTICLES`
- Each article stored with: title, url, source, published_at, sentiment, confidence, risk_flags, summary
- API serves these (with per-article flags) instead of live TickerTick when available
- Frontend shows risk flag badges (REV RISK, FRAUD, etc.) next to the specific article that triggered them
- Also shows per-article sentiment score (+42, -65) next to source/time
- Falls back to live TickerTick (no flags) if ARTICLES item doesn't exist yet

### Key Decisions Log

| Decision | Rationale |
|----------|-----------|
| Manual price-tracking on the track mechanism | Reused MANUAL track (not the portfolio buy/sell) for "mark to watch price change." Mark snapshots the pipeline closing price; unmark persists a TRACK_HIST# record + returns % change. Persisted history (not display-once) so the user can review how each idea performed. Closing price (Polygon T-1), consistent with the rest of the dashboard |
| NEW stocks sort to top | Table comparator floats first-tracked-today stocks above all others regardless of sort column; Days column shows "NEW" instead of "<1" |
| News ordered newest-first | Right panel sorts articles by published_at desc; the API no longer returns undated articles |
| Forward revenue growth filter (swap) | Replaced trailing `revenue_growth_yoy` hard filter with `est_lt_revenue_growth` (forward analyst revenue CAGR). Value investing cares about expected future growth, not just last year. Removed from Step 2 (no FMP data yet), applied strictly in Step 4 (missing = FAIL). Trailing rev growth still computed/stored for op-margin override + display |
| EDGAR over FMP/yfinance for bulk | EDGAR is free and covers every filer. FMP bandwidth-limited, yfinance blocked from Lambda |
| Companyfacts only, no Frames API (round 7) | Frames rows have no filing dates, file fiscal years under calendar years, and some annual rows were mis-scaled (RCMT, REAL, STLN). One companyfacts read per company takes 535 s and covers more of every metric except D/E and quick ratio (-1, -2). See Step 1 |
| Guidance input from the SEC 8-K release (round 7) | The 7 of 24 verdict flips came from different feed text; the release is fixed once filed. Consensus from our own pre-release snapshot when one exists, else from snippets |
| P/FCF and P/S on whole-company totals (round 7) | Market cap / FMP whole-company FCF or revenue. FMP per-share values divide by listed shares only (Up-C: FLOC 2x too cheap) |
| Polygon Grouped Daily for prices | 1 call = 12,000+ stock prices. Replaced Twelve Data (8/min too slow) |
| Finnhub removed | Early builds used Finnhub for analyst data and profiles. No Lambda calls it now: FMP supplies analyst data. Kept as history only |
| FMP profile for company descriptions | Step 7 reads `/stable/profile` (verified in code); replaced the earlier Polygon ticker-details call |
| FMP for 30-day price history | Per-stock OHLCV bars from `/stable/historical-price-eod/full`; replaced the earlier Polygon per-stock call |
| Deferred institutional_transactions | No reliable free source |
| Local growth/FCF computation | EPS growth from EDGAR (CY2025-CY2024). Gives ~100% coverage |
| Missing data = FAIL in full screen | Conservative: if data unavailable, stock doesn't qualify |
| D/E override by ICR | Company with D/E > 1.0 passes if Interest Coverage > 3.0 (can service debt) |
| Static industry map in S3 | SEC SIC codes for 9,075 tickers. One-time build, never changes. No API calls per run |
| Industry medians from full universe | Computed in Step 2 from all 5,097 stocks (not just filtered survivors) |
| Risk flags constrained to 8 values | Prevents Claude from inventing flags and double-counting |
| Time-decay on one-time risk flags | Market prices in contract losses within days. Penalty fades over 5 days |
| first_seen from article date | Time-decay starts when market reacted (article published), not when we detected it |
| Sentiment normalized to 0-100 | Old formula maxed at 77.5. New: 50 = neutral, properly fills 0-100 range |
| Fundamental score 0-1 per filter | Removed old `× 0.5 + 0.5` compression. 0 = at threshold, 1 = best. Simple |
| percent_as_decimal conversion in scoring | Data stores 0.15, config uses 15. Must × 100 before comparing |
| Strip markdown from Claude responses | Claude wraps JSON in ```json fences. Parser strips before json.loads() |
| Broad XBRL tags over specific | `Liabilities` (4,862) vs `LongTermDebt` (1,601). Universal coverage, no tag guessing |
| D/E = (Liabilities - LiabilitiesCurrent) / Equity | Captures ALL non-current obligations. Companies can't hide behind variant tag names |
| Multi-tag revenue for TTM | Both `RevenueFromContract...` + `Revenues` merged across ALL TTM quarters |
| Diluted shares fallback | `WeightedAverageNumberOfDilutedSharesOutstanding` fills 500+ companies missing from instant frame |
| Dynamic quarter discovery | No hardcoded dates. Tests from newest to oldest, picks first with >=4000 companies |
| TTM = 4 actual quarters (not annualized) | Sum of Q1+Q4+Q3+Q2 with annual derivation fallback. No shortcuts |
| Prior TTM = same derivation shifted 1 year | Gives proper rolling YoY growth |
| P/E is industry-relative (median) | Computed from full universe (98 industries). Every industry uses the 50th percentile (median) as the threshold. Earlier text said "lower quartile / 25th for non-tech"; that was stale: the code has used the median for all industries, and the stored field `pe_industry_q1` is renamed `pe_industry_median` (regression test `tests/test_pe_threshold_is_median.py`) |
| P/E median 3-digit SIC fallback | Thin 4-digit SIC industries (<5 valid-P/E peers, e.g. QCOM's 3663) fall back to the 3-digit group median (366). Stops at 3 digits — 2-digit is too broad to be a real peer set. Blank if 3-digit still thin. pe_source field records which level was used |
| Revenue-acceleration-underpriced flag (▲REV) | Advisory badge (display-only, never gates). Flags when forward revenue growth > trailing revenue growth AND P/S < industry-median P/S — accelerating top line not yet priced in. Uses P/S not EV/Sales because EV components (debt/cash) aren't available universe-wide; the debt blind-spot is bounded by the D/E<1 filter. P/S computed in the same universe loop as P/E (price ÷ revenue_per_share); industry-median P/S reuses the SIC + 3-digit-fallback machinery. Earnings-free by design (revenue less distorted by one-time items). Fields: price_to_sales, revenue_accel_underpriced |
| Soft filters for coverage-dependent metrics | est_lt_growth, analyst_recommendation: skip if absent, apply if present |
| Polygon T-2 for price date | Free tier requires completed trading day; always go back 2 days |
| Revenue TTM: require all 4 quarters or use derivation | Partial sums (3 of 4 quarters) produce wrong growth; must be all-or-nothing |
| P/E median sanity: exclude P/E<1, EPS>revenue/share | One-time gains create impossible P/E values that pollute industry distributions |
| Forward EPS growth override | Trailing negative + forward analyst growth positive = pass (matches Finviz) |
| Interest expense multi-tag (3 tags) | InterestExpense + InterestAndDebtExpense + InterestPaidNet → ~3,400 coverage |
| D/E override consistent at all 3 stages | Pre-screen, enrichment pre-filter, and full screen all use same rule |
| MANUAL stocks bypass dashboard filters (2026-12) | `applyFilters` already exempted GRACE; MANUAL (starred) stocks that fail the screen were hidden by the default sliders (NICE, NVDA, TCMD). Both statuses now always render. Tracking History panel starts collapsed. Test: `filters.test.ts` | **Refined:** only default sliders and the toggles are bypassed; a slider the user moved applies to every status (`filters.test.ts`).
| Header pills count MANUAL (2026-12) | `/pipeline/status` summed ACTIVE + GRACE only, so "68 Tracked" hid the 5 starred stocks (73 stored). Now returns `manual_count`; `total_tracked` = all three; the UI shows a Manual pill. Test: `tests/test_api_pipeline_status.py` |
| Status pill shows failing metrics (2026-12) | Hovering GRACE/MANUAL shows each failed filter with value vs rule. Step 5 hands Step 4's failed names (`step4_failed_filters`) to Step 7, which swaps the P/E, PEG, P/FCF ones for its canonical-price re-check (`valuation_failed`), adds stale hard inputs and stores `failed_filters`. Populated from the next pipeline run; until then the tooltip says no metric is recorded yet. Tests: `tests/test_failed_filters.py`, `failedFilters.test.ts` |
| GRACE stocks refreshed daily | News-fetcher reads GRACE from DynamoDB, includes in pipeline. No stale data. |
| Grace period 30 days (was 90) | Full cleanup on expiry (LATEST + TRACKING + ARTICLES + PRICE_HISTORY deleted) |
| Articles stored in DynamoDB | Per-article risk flags visible in UI. Replaced live TickerTick (which has no flags) |
| Score calculator timeout 600s | 19 stocks × 12s/stock for prices + descriptions = needs 5+ minutes |
| Step 1 timeout 15 minutes | Was 10. One companyfacts request per company at 9/s: 535 s on 2026-12-01 (alarm at 800 s) |
| Step 1 workers 16, memory 1769 MB (2026-12-19) | Step 1 timed out at 900 s on 2026-12-18 (Duration by day: 581-619 s on 12-01..12-14 except 842, 782, 801, 768, 801, 781, 773 s on 12-03, 12-07, 12-09, 12-10, 12-15, 12-16, 12-17). The request limiter is 9/s (floor 516 s), but 8 worker threads only sustain 9/s while a request takes under 0.89 s, and 512 MB is about 0.3 vCPU for 4,600 JSON parses. Cause NOT verified (no per-request timing was logged; SEC latency from a laptop measured 0.35 s). Change: `BUILD_WORKERS` 16, memory 1769 MB (one vCPU), a progress line every 500 companies (elapsed, requests, failures). Check the first Monday run's Duration; if still near 800 s the progress lines show whether the limiter or the CPU is the bound |
| P/E slider removed from UI | Now industry-relative; no fixed threshold to adjust |
| Daily change in table (not 30d) | 30d already in detail panel sparkline; daily is more actionable |
| yfinance blocked from Lambda | Yahoo blocks AWS data center IPs. Can't use from Lambda |
| finvizfinance blocked from Lambda | 403 Forbidden from AWS IPs |
| Competition score: HHI + Claude hybrid | HHI from EDGAR revenue is quantitative but SEC SIC too broad. Claude adjusts with moat/niche knowledge. Stores both for transparency |
| Competition weight 15% of investability | Enough to differentiate but doesn't dominate. Fundamentals (60%) remain primary signal |
| Business dates keyed on US Eastern, not UTC | first_tracked, SCORE#{date}, mark_date, the Days column, and the market-gate holiday/weekend check are all US market (ET) calendar dates. Keying on UTC collapsed two same-UTC-day runs into one SCORE# snapshot and made same-day "NEW" stocks read "1" after UTC midnight. Shared dependency-free helper `et_date.py` (pure-stdlib US DST rules, no tzdata needed) vendored into each Lambda; frontend uses Intl `America/New_York`. Instants/timestamps (last_updated ISO) and S3 raw/ partitions stay UTC. Covered by tests/test_et_date.py (incl. DST boundaries) |
| EventBridge Scheduler at 5 PM America/New_York | Events rules are UTC-only: `cron(0 20 ...)` was 4 PM EDT but 3 PM EST, so winter runs fired before the close and stored a partial bar (HLIO 2026-11-09). Scheduler takes an IANA timezone, so the time holds across DST; bounded retry (2 attempts / 1h) so a failed start cannot run hours late |
| Only FINAL bars are stored (exclude, not flag) | Stored series is always complete, so no consumer needs a provisional state. `last_final_date` + `fetched_at` replace `last_backfill`; a series fetched before 17:00 ET on its session date is refetched rather than frozen |
| Canonical price = newest final bar | `price`, `price_as_of`, `market_cap` set by Step 7 only; `shares_implied` carries the share count from enrichment |
| Missed-run alarm + no-wipe on failed FMP fetch | Scheduler target has an SQS DLQ (`stock-screener-schedule-dlq`) and a CloudWatch alarm `stock-screener-schedule-failed` to the alerts topic, so a run that never starts is not silent. A failed/empty FMP profile or estimates fetch never erases stored `shares_implied`/`estimates` (enrichment skips the write; Step 7 carries them forward from LATEST); `shares_implied` is removed only when a profile was returned but unusable |
| Estimate snapshot in SCORE#/LATEST | Daily analyst-estimate map (EPS FY1/FY2 + period ends, revenue FY1, target price + count) so revisions can be measured later. Zero extra FMP calls |
| Market gate (Step 0) skips weekends/holidays | EventBridge Mon-Fri has no holiday awareness; holiday runs re-process stale prices at full Bedrock/API cost. Step 0 Lambda checks weekend + Polygon holiday calendar (data-driven, self-maintaining), Choice state skips to Succeed when closed. Fail-open on API error |
| first_tracked preserved in alert-checker too | Same class of bug as the mark wipe: Step 8 rebuilds TRACKING every run and reset first_tracked to today when the in-memory `prev` was partial (Days column reset to 1). Fix reads the durable stored first_tracked and never regresses it. Also fixed the portfolio-protected GRACE path which wrote no first_tracked at all |
| Grace clock anchored on durable grace_start | ROOT-CAUSE BUG: score-calculator wrote last_passed=None and no grace_start for GRACE stocks every run, so the 30-day removal clock had no anchor → GRACE stocks never expired (immortal). Fix: stamp grace_start when a stock enters GRACE, preserve it across Step 7 AND Step 8 rewrites, clear it on passing. Expiry + the UI "days left" both count from grace_start. GRACE pill turns red when ≤5 days left. Backfilled existing GRACE stocks (lost real drop date → fresh 30-day clock). Covered by tests/test_grace_anchor.py |
| Manual mark preserved in BOTH Step 7 and Step 8 | The TRACKING item is rewritten every run by score-calculator (Step 7) AND alert-checker (Step 8, even for still-ACTIVE stocks). Both must carry mark_price/mark_date forward or the mark is wiped overnight. First fix only covered Step 7; Step 8 was silently clobbering it. Verified end-to-end that the mark survives the full pipeline |
| AI disruption threat in competition score | Competition prompt now explicitly weighs how easily offerings can be replicated/replaced by AI. Easily-copied digital offerings → commoditized (higher score); proprietary data / regulatory / physical / network-effect moats → AI-resilient. Adds `ai_threat` field. Verified with contrasting test cases (generic content SaaS → high/5; regulated utility → low/2) |
| revenue_risk prompt tightened | Only flags concrete forward threats (guidance cuts, contract loss). Past declines or normalizations excluded |
| EDGAR multi-tag merge (capex, OCF, opIncome, equity, revenue) | Single-tag coverage was 50-76%. Multi-tag adds fallbacks for companies using alternative XBRL taxonomy |
| Monthly tag discovery Lambda | Queries EDGAR companyfacts for companies with missing data, discovers alternative tags. EventBridge 1st of month |
| Balance sheet from the latest quarter only | The prior-quarter instant fallback filled 3 to 30 companies per field (equity 9, liabilities 5, current assets 3, current liabilities 8, shares 30; measured 2026-11-22) with a balance sheet one quarter older than the TTM. Removed; the field is None (Missing Data = FAIL) |
| TTM must end at the latest reported quarter (stale-TTM fix, round 3) | The old fallback `annual + latest-year Q1 - prior-year Q1` ended at Q1 and was stored as current TTM when the latest frame quarter was Q3 (CY2026Q3 on 2026-11-22). Measured over the 4,333-company universe: it applied to 3,746 net-income, 2,976 revenue, 2,391 interest-expense, 2,385 capex, 3,701 operating-income and 3,890 operating-cash-flow TTMs. Now: 3,507 net-income TTMs are derived exactly (Q4 = annual - Q1 - Q2 - Q3), 239 end with no frame value and go to companyfacts or None. Operating cash flow and capex are tagged only as year-to-date, so 3,851 and 2,337 companies depend on the companyfacts recovery (3,619 recovered FCF; 501 of the 4,125 stocks that needed a recovery still have no FCF). Gap 21 (stale annual row) effect: 164 net-income, 133 revenue, 164 operating-income companies had an annual row ending more than 410 days before their latest quarter, so the old annual fallback could not be applied to them; INTU's TTM EPS went 15.33 → 17.94 (derivation path NOT CHECKED) and its revenue and EPS growth are None (prior-year TTM not derivable). Coverage on common stocks vs the 2026-11-20 output: EPS 3,770 → 3,668, FCF/share 3,764 → 3,587, operating margin 2,959 → 2,788, interest coverage 1,847 → 751, revenue growth 2,580 → 2,386, EPS growth 1,677 → 1,597. Companyfacts TTM also had a bug (it picked the 3-month entry as the year-to-date, and returned an older annual when no year-to-date matched) |
| Foreign filer reference file retired (round 5) | The monthly file timed out every month from 2026-09 and was 103 days old; it also fed Step 3 directly, past the Step 2 pre-screen. Foreign filers (20-F/40-F) are now built daily in Step 1 from their own filings, USD only (no FX conversion; the generator's IFRS mapping is gone with it). A 20-F is annual, so a foreign filer drops out once its latest report is older than 180 days |
| Step 1 universe from SEC's form index (round 5) | NYSE/Nasdaq companies with a periodic report filed in 180 days, not "companies in the latest calendar-quarter frame", which left out fiscal-Q4 10-K filers, quarters SEC filed under an earlier frame and other net-income tags (MU, QCOM, TEL, DLB, CNM, MDT, SHOE, JLL). Off-frame companies are built from their own filings at their latest period (+80 s per run) |
| First listed ticker per company (round 5) | SEC lists the common stock first; keeping the last screened 1,419 companies under a preferred, warrant or note (GOOGM, METAM, BML-PJ, MGRB, DAVEW) priced with that security's quote |
| Alarms on failed runs (round 5) | `stock-screener-pipeline-failed` (Step Functions failed, timed out or aborted), `stock-screener-step1-duration` (800 s), `stock-screener-tag-discovery-failed` (Lambda errors; the handler now raises instead of returning success with an error inside) |
| 180-day EDGAR recency on the period end | Before round 3 the 180-day rule ran only inside the companyfacts backfill; frame-built stocks had no date (273 of 5,599 companies have a newest period older than 180 days). Now every stock carries `period_end` and Step 1 drops stocks with an older or missing one (foreign filers included; the separate foreign-filer file is retired, round 5). See "Data Freshness: Market and Fundamental Data" |
| P/E exemption when PEG < 1.0 | If PEG proves growth justifies valuation, P/E industry check is bypassed. Prevents blocking high-growth value stocks (e.g., WAY PEG=0.096) |
| Forward PEG (both numerator + denominator) | PEG = forward_pe ÷ (forward est_lt_growth × 100). Replaced trailing PEG (P/E ÷ trailing eps_growth_yoy), which for low-base/recovery stocks produced a huge growth ratio that crushed PEG to ~0.00 (e.g. RAMP). Trailing PEG kept ONLY as a private pre-filter key (_prefilter_peg) to gate FMP calls cheaply before forward data exists; the displayed/filtered PEG is forward. No positive forward growth → PEG=None → fails screen (missing=FAIL). compute_forward_peg() covered by tests/test_forward_peg.py |
| Polygon T-1 with T-2 fallback | Changed from hardcoded T-2 to T-1 first (the last completed trading day for screening ratios). Falls back to T-2 if Polygon returns error. The pipeline runs at 5 PM ET, well past the publish time |
| TickerTick after earnings or divergence (replaces under-covered-only rule) | HLIO fell 26% after earnings while TickerTick, the only source with the guide and target cuts, was skipped (FMP returned 4+ articles) and n=6 would not have reached them. Now: <4 FMP articles OR earnings event in 7 days OR divergence flag, n=50, company filter (39 of 100 HLIO stories kept), cap 45 calls/run, 420 s phase budget, 150 s Lambda-time guard, 12 articles/stock. No timeout bump: worst case 465 s of 900 s |
| News-fetcher includes all tracked stocks | ACTIVE + GRACE stocks from DynamoDB included in news fetch, not just today's passers. No tracked stock goes stale |
| FMP ICR=0 treated as null | FMP returns interestCoverageRatioTTM=0 for debt-free companies. We now skip 0 values to avoid overwriting valid null with misleading zero |
| News-vs-price divergence flag | HLIO fell 30.7% in 3 sessions after earnings while stock sentiment was +0.72. Round 7: the sentiment comes only from articles published during the drop; SNDK was flagged for a Nov 19-24 drop on articles from Nov 27-Dec 1 (the rebound). The warning shows the drop dates, the article count and the change since (`drop_start`, `news_count`, `return_since`). Advisory flag from stored final bars (zero API cost): sentiment > 0.3 (0.3 flags 7 of 81 tracked stocks today; 0.2 flags 10) and 3-day return ≤ -10% (5.5% of 2,497 stored windows) or ≤ -7% with volume ≥ 2× (2.9%). Lookback 5 windows so a weekend cannot clear it. **Explained drops are not flagged (2026-12-11, POWL):** no flag when an analyst downgrade, a target cut of 10%+ or a counted article with sentiment <= -0.3 is dated from 3 sessions before the window's starting close through its last close (news precedes price; POWL's JPMorgan downgrade of 12/2 fell one day before the window 12/3-12/8 and the flag counted two target-recap articles). Articles stamped `analyst_note` never count as positive drop-period news. The 3-session lookback is a judgment, not a measured value. **Two more conditions (2026-12-21, INSW):** the counted articles in the window must have confidences adding up to 0.6 (`MIN_DROP_CONFIDENCE`; INSW's flag rested on one Zacks 'buy the dip' piece at confidence 0.45; a count of 2 was tried first and would have delayed HLIO's flag from 11/6 to 11/9, since its one earnings article has confidence 0.75), and the flag is off when the latest close is within 2% of, or above, the window's starting close (`RECOVERY_TOLERANCE`; INSW had rebounded 15.4% from its 12/15 low to $103.97 vs the $104.74 start). Both are judgment values, tuned on INSW, HLIO, VVX, NXPI, PATH and SEZL, not on outcomes. Never gates the screen or changes the score. Computed in Step 7 from `PRICE_HISTORY#` read back after the backfill |
| News window 14 days, evidence 30 days | `lookback_hours: 168` was a label; the audit measured 37% of articles older than 7 days and a maximum of 92. Real `published_at` filter for FMP and TickerTick before sentiment; undated excluded; no fresh article = sentiment 0.0 / confidence 0.0. Numbers in "Data Freshness" above. Risk flags expire 14 days after their newest article, not after the last run that saw them |
| Sentiment recency half-life 4 days | Matches the 5-day one-time risk-flag decay; median article (4 days old) weighs 0.5, p90 (15 days) 0.07. The old docstring claimed recency weighting that did not exist |
| Same-event articles count once | HLIO had the same "Q3 Earnings Call Highlights" recap twice (MarketBeat, Defense World). Aggregation dedupes; risk flags are still collected from every relevant article so a duplicate cannot hide one |
| Company wires weigh 0.5 | Business Wire/GlobeNewswire/PR Newswire/Accesswire are issuer-written. Exempt when the article carries a risk flag (adverse disclosures are not promotional) |
| Guidance extraction + separate penalty | HLIO's guide below consensus, margin down and pull-forward appeared only in long texts the per-article scorer never read, and 3 of 4 relevant HLIO articles were positive recaps, so any sentiment adjustment would be diluted. One capped Bedrock call per earnings event over the transcript/release returns an evidence-gated signal; a negative verdict subtracts up to 15 points × confidence × 30-day decay. Cap 12 calls/run, idempotent by event key, one re-read when the text grows 2,000+ chars. Asymmetric by design: no bonus for good guidance. Components the text does not state are `not_stated`, so the model cannot invent consensus |
| Unscored articles keep a raw snippet | The model summary of an irrelevant/duplicate article can describe the wrong thing, so Step 7 stores a 240-char raw snippet and the UI labels the article "not scored" instead of showing the summary |
| calc_version 2 rollout | Step 7 writes `calc_version: 2` on every LATEST. Step 3 refreshes every tracked stock and Step 7 rewrites every tracked LATEST, so the first full pipeline run after deploy puts every row on the new basis and the scores of every stock change on that run. Order: deploy, `scripts/backfill_guidance.py --apply`, one pipeline run on a trading day after 17:00 ET (`scripts/trigger_pipeline.py`), then `scripts/audit_data_integrity.py`. Until that run the audit reports calc_version / valuation_price as MED |
| Thin estimates cannot pass hard filters | 74 of 347 enriched stocks had a single FY1 analyst in the audit. An estimate-derived field needs 2+ analysts, otherwise it is None (Missing Data = FAIL) and `estimate_thin` lists it. Those stocks leave the screen; stated as intended |
| Stale inputs become None | Every market, fundamental and analyst element has an as-of date and a maximum age (`lambdas/shared/freshness.py`). Step 7 clears a stale or undated element and fails the hard filters that need it; the UI shows the date. Prices older than 4 days are cleared, not shown. Numbers in "Data Freshness: Market and Fundamental Data" |
| Analyst data windows | Grades: newest per firm in 365 days. Targets: newest per firm in 90 days from `price-target-news`, own-company notes only. No target in 90 days = None, never a year average. Score adjustment events use a 30-day linear decay |
| One valuation price | Step 3 screens on the FMP profile price; Step 7 recomputes every price-dependent metric on the newest final bar close and re-checks P/E, PEG, P/FCF. FMP ratios-ttm mixed prices (P/E at 42.14, P/FCF and P/S at 41.79 for HLIO), so only per-share inputs are used |
| Newly found gaps N1-N4 | N1: Step 3 never refreshed tracked GRACE/non-candidate stocks, so analyst and estimate fields stayed frozen (fixed). N2: ratios-ttm mixed prices (fixed by the Step 7 recompute). N3: the Step 5 `has_analyst` gate relied on the all-history recommendation, so nearly any stock with old grades passed (fixed with the 12-month window). N4: the TickerTick 14-day cutoff discarded earnings coverage still inside the 30-day penalty window (fixed). Resolved: the P/E threshold is the industry median; `pe_industry_q1` was renamed `pe_industry_median` and labels fixed (behavior unchanged). Open: Step 4 screens on `screen_price` while Step 7 re-checks on the bar close, so a stock can pass Step 4 and be demoted in Step 7 (frequency NOT measured) |
| Hollow growth exclusion | Exclude stocks where Forward P/E < Trailing P/E AND LT Growth ≤ 0. Near-term earnings improving but long-term outlook negative = value trap (cost-cutting, not real growth) |
| FCF needs a reported capex (round 4) | `ocf - (capex or 0)` made a missing capex look like a zero capex and overstated FCF for 1,147 of 4,317 stocks (6 of 87 tracked). FCF is now None unless both operating cash flow and capex are present; a capex of 0 reported by the company is kept. Side effect, measured: CXT and HRMY (ACTIVE) lose their Step 3 candidacy and go to GRACE; the lenient-pre-filter alternative is a user decision (see "Round 4 close-out") |
| `fundamental_score` is never carried (round 4) | User policy: no stale data. Step 3 refreshes and Step 4 scores every tracked stock (ACTIVE, GRACE, MANUAL) each run; a score that cannot be computed (any hard-filter input missing, EDGAR stale) is None, investability is None ("not computable"), stored as an absent key, shown as a dash with the reason. Removed: the 4-day carry, `fundamental_score_stale`, the `fundamental_score` freshness element. Audit checks that the score was computed in the run that wrote the row |
| Tracked non-passers take Step 1 inputs (round 4) | 0 of 87 LATEST rows have a `period_end`, so seeding a tracked stock that fails the pre-screen from LATEST gives a None score for no data reason. Step 3 seeds it from today's Step 1 output (EDGAR fields with `period_end`), LATEST only when Step 1 does not list it |
| Revenue-accel flag follows its inputs (round 4) | The flag was computed in Step 3 and stored; Step 7's gate can clear `revenue_growth_yoy` afterwards while the +5 bonus stayed. The flag is now False when `est_lt_revenue_growth`, `revenue_growth_yoy` or `price_to_sales` is None |

### Build Progress

| Phase | Status |
|-------|--------|
| EDGAR fundamentals pipeline | COMPLETE |
| Polygon prices + FMP enrichment | COMPLETE |
| Two-pass screening (pre + full) | COMPLETE |
| News + Sentiment (TickerTick + Bedrock) | COMPLETE |
| Scoring + DynamoDB persistence | COMPLETE |
| Alert checker + SNS | COMPLETE |
| API Gateway (REST) | COMPLETE |
| React dashboard (table + detail + news) | COMPLETE |
| Company profiles (FMP + Polygon) | COMPLETE |
| Amplify deployment (public URL) | COMPLETE |
| Industry averages (SEC SIC static map) | COMPLETE |
| Interest Coverage Ratio + D/E override | COMPLETE |
| Risk flag ledger (time-decay lifecycle) | COMPLETE |
| 30-day price history + trend detection | COMPLETE |
| Scoring formula normalization (0-100) | COMPLETE |
| Metrics Guide (definitions + methodology) | COMPLETE |
| TTM EPS (proper 4-quarter sum) | COMPLETE |
| Broad XBRL tags (universal coverage) | COMPLETE |
| Industry-relative P/E (median) | COMPLETE |
| Soft analyst filters | COMPLETE |
| Dynamic EDGAR dates (no hardcoded quarters) | COMPLETE |
| Competition score (HHI + Claude hybrid) | COMPLETE |
| EDGAR multi-tag coverage (capex, OCF, opIncome, equity, revenue) | COMPLETE |
| Monthly tag discovery Lambda | COMPLETE |
| Industry P/E median (50th pctile for all) | COMPLETE |
| Step 1 from each company's own filings (companyfacts only) | COMPLETE |
| Guidance from the SEC 8-K release + pre-release consensus | COMPLETE |
| Foreign filers built daily in Step 1 (reference file retired) | COMPLETE |
| EDGAR period-end recency (180 days) + market/analyst freshness gates | COMPLETE |
| P/E exemption when PEG < 1.0 | COMPLETE |
| Polygon T-1 pricing (fresher data) | COMPLETE |
| Column sorting (click any header) | COMPLETE |
| Custom domain for Amplify | NEXT (user to purchase domain) |
| Retroactive analysis (Athena) | FUTURE |

### Conventions

- Lambdas: Python 3.12, ARM64, handler.py + requirements.txt per folder
- Dependencies: Docker-bundled via PythonFunction (or plain Function if no deps)
- Infrastructure: TypeScript CDK, single stack
- Config: JSON in shared/config/ — single source of truth
- Naming: kebab-case folders, snake_case Python, camelCase TypeScript
- Secrets: SSM Parameter Store (SecureString), never in code
- Pin dependency versions
- Test locally first, deploy only when verified
- Remove dead code immediately
- Commit and push after every meaningful change
- GitHub: https://github.com/bahrigokhanyilmaz/StockScreener

### Testing (see Design Principle #14 + tests/README.md)

- Suite lives in `tests/` (pytest). Dev deps in `requirements-dev.txt`
  (`pytest`, `moto`, `requests-mock`) — install once with
  `.venv/bin/python3 -m pip install -r requirements-dev.txt`.
- Run: `./scripts/run_tests.sh` (pytest, then `npx jest` for the CDK assertions including the Step 3 duration alarm, then Vitest for the frontend: `utils/history.ts`, `utils/signals.ts`, `utils/analyst.ts` and render safety) / `-m unit|integration|regression` (pytest args only).
- MUST be green before every deploy. Ad-hoc `scripts/test_*.py` (live-API
  probes) are NOT the suite and are excluded from pytest collection.
- Mocking: `moto` for DynamoDB (single-table + tracking-status-index GSI),
  `requests-mock` for Polygon/FMP, `monkeypatch` to freeze time.
- Coverage today: TTM period rule and companyfacts recovery (`test_edgar_ttm.py`), analyst/valuation/thin-rule contracts replayed from recorded FMP responses (`test_analyst.py`, `test_valuation.py`, `test_contract_fmp.py`, fixtures in `tests/fixtures/contracts/`), Step 3 runtime with a virtual clock (`test_enrichment_runtime.py`), Step 7 recompute and score adjustments (`test_step7_valuation.py`, `test_score_adjustments.py`), analyst alerts (`test_analyst_alerts.py`), news/guidance windows and paging (`test_news_contracts.py`, `test_backfill_guidance.py`), API pass-through of the new fields (`test_api_analyst_passthrough.py`), enrichment trading-day (holiday regression), TRACKING field
  preservation across Step 7/8 (mark + first_tracked regressions), market-gate
  decisions, screening filter logic, bar finality / price canonicalisation (`test_market_time.py`, `test_bar_backfill.py`), estimate snapshots (`test_estimates.py`), the repair script, divergence/aggregation/news selection, guidance extraction + penalty + persistence + API pass-through (`test_guidance*.py`), a Jest test asserting the Scheduler schedule (and the Step 1 timeout of 900 s), and the round 3 freshness suites with time frozen at 2026-11-22 (`test_news_freshness.py`, `test_data_freshness.py`, `test_carry_forward_freshness.py`, frontend `news.test.ts`, `freshness.test.ts`). Last recorded results (round 7, 2026-12-01): pytest 814 passed, jest 15 passed, vitest 79 passed, `tsc --noEmit` clean, `npm run build` built. Round 5 adds `test_universe_off_frame.py` and removes `test_foreign_filer_fcf.py` (its generator is retired); round 4 added `test_fundamental_score_policy.py`, `test_growth_none_propagation.py`, `test_first_run_carry.py`, frontend `score.test.ts`, `filters.test.ts`, `stocktable.test.tsx`. Every new change adds/extends tests for its
  blast radius; every fixed bug gets a regression test that fails on old code.
- A `PostFileSave` hook (`.kiro/hooks/test-on-handler-save.json`) runs the suite
  automatically when any `lambdas/**/handler.py` is saved.
- **Data-integrity audit** (`scripts/audit_data_integrity.py`): checks every
  tracked stock in the LIVE table against documented invariants (hard filters +
  overrides, sanity ranges, PEG↔forward-PE consistency, market-cap floor, data
  recency, orphan items, `calc_version == 2`, forward P/E and target upside against `valuation_price`, target count >= 1, no value in a field listed in `estimate_thin`; round 3 freshness checks: `audit_freshness` (every element older than its max age, any element with data and no as-of date, labelled `legacy_row_before_rollout` when the row has no `calc_version` 2, `price_stale`), `audit_fundamental_score` (a passing stock with no score, a carried score), `audit_industry_avg` (INDUSTRY_AVG older than 7 days), `audit_news` (see "Data Freshness: News..."). Rows written before the as-of fields existed are reported MED until the next run; the audit has been run against fixtures only, not the live table after this change: NOT CHECKED). Run manually (`--json` for machine output) or via the
  `audit-after-task` hook. Logic is unit-tested in `tests/test_data_integrity.py`.
  Scope limit: validates data IN DynamoDB against the rules — it cannot catch bad
  data from sources (FMP/EDGAR) or logic with no checkable DB trace.
