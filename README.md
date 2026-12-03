# Stock Screener

A value stock screening application that combines fundamental financial analysis with news sentiment scoring to produce an "Investability Score" for each stock. Built on AWS serverless, runs daily at market close.

## What It Does

1. **Scans the entire US stock market** — SEC EDGAR provides financials for ~5,097 companies in ~10 API calls
2. **Two-pass filtering** — Pre-screen (EDGAR metrics) narrows to a few hundred, price-dependent checks leave ~30, then FMP enrichment and the full screen (missing data = fail) leave the final picks
3. **Fetches news** — Recent articles from ~10,000 sources per passing stock (TickerTick)
4. **Analyzes sentiment** — Claude AI (Bedrock Haiku 4.5) scores each article and detects risk flags. Only dated articles at most 14 days old are fetched into the score; with none, sentiment is neutral (0) with no confidence, and the UI shows each article's age. Recent articles weigh more (4-day half-life), repeated coverage of one event counts once, and company press releases weigh half
   A price-vs-news flag warns when positive sentiment meets a sharp 3-day drop (advisory only)
   After earnings, one Claude call reads the company's SEC 8-K earnings release (fixed text), the analyst consensus we recorded before the release, analyst snippets and the transcript, and extracts the guidance (vs prior, vs consensus, margin, demand, pull-forward); a negative reading lowers the score by up to 15 points, fading over 30 days
   Analyst downgrades, price-target cuts and falling EPS estimates in the last 30 days also adjust the score (see below)
5. **Calculates investability** — Combines fundamental quality (60%), sentiment (25%) and competition (15%) into a 0-100 score, less risk-flag, earnings-guidance, analyst-action and EPS-revision adjustments
6. **Shows company profiles** — Business descriptions, logos and industry from FMP; the panel shows the valuation price and its date, the newest grade per firm, price targets and EPS revisions
7. **Alerts you** — Email notification when stocks breach thresholds or new value picks appear

## Architecture

AWS serverless — runs daily Mon-Fri at 5 PM ET (DST-aware, after the 4 PM close), costs under $5/month.

```
EventBridge Scheduler (Mon-Fri 5PM America/New_York) → Step Functions (8-step pipeline)
  Step 1: EDGAR fundamentals from each company's own filings (companyfacts; 4,389 stocks on 2026-12-01, 535 s; every TTM ends at the company's latest filed report)
  Step 2: Pre-Screen (D/E, QR, OpMargin, EPS Growth → a few hundred pass)
  Step 3: Polygon Bulk Prices (1 call) + price-dependent filter + FMP enrichment (6 calls/survivor, plus tracked stocks; 6 workers, 4 req/s, duration alarm at 800 s)
  Step 4: Full Screen (all hard filters, missing data = FAIL)
  Step 5: News Fetch (FMP + TickerTick after earnings/divergence/thin coverage, company-filtered, max 12 articles/stock)
  Step 6: Sentiment Analysis + earnings guidance extraction (Bedrock Claude Haiku 4.5)
  Step 7: Score Calculator (one canonical price, valuation recompute + hard-filter re-check, investability score, DynamoDB; `calc_version` 2)
  Step 8: Alert Checker (threshold monitoring + tracking lifecycle + SNS)

API Gateway (REST) → Lambda → DynamoDB → React Dashboard
```

## Live Demo

- **Dashboard**: https://main.d2ned6rk557ndc.amplifyapp.com
- **API**: https://kw8mlahpj2.execute-api.us-east-2.amazonaws.com/prod/
- **Frontend (local)**: `cd frontend && npm run dev`

## Quick Start

### Prerequisites
- AWS CLI configured (`aws configure --profile stock-screener`)
- Node.js 20+, Python 3.12+, Docker Desktop
- CDK CLI (`npm install -g aws-cdk`)

### Deploy
```bash
npm install
npx cdk deploy --profile stock-screener
```

### Run Pipeline Manually
```bash
aws stepfunctions start-execution \
  --state-machine-arn arn:aws:states:us-east-2:116488731375:stateMachine:stock-screener-pipeline \
  --input '{}' \
  --profile stock-screener --region us-east-2
```

### Run Frontend Locally
```bash
cd frontend
npm install
npm run dev
```

## API Endpoints

Base URL: `https://kw8mlahpj2.execute-api.us-east-2.amazonaws.com/prod`

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | /stocks | All tracked stocks with scores and metrics |
| GET | /stocks/{ticker} | Full stock detail (profile, fundamentals, sentiment) |
| GET | /stocks/{ticker}/history | Score history time series |
| GET | /stocks/{ticker}/news | Analyzed articles from the last 14 days (stored by Step 7), or live TickerTick news inside the same window; response carries `as_of` and `max_age_days` |
| POST | /stocks/{ticker}/track | Manually track a stock |
| DELETE | /stocks/{ticker}/track | Stop tracking |
| GET | /pipeline/status | Pipeline summary (active/grace counts) |

## Screening Criteria

Based on value investing principles. All configurable via `shared/config/screener-filters.json`.

| Filter | Type | Threshold | Source |
|--------|------|-----------|--------|
| P/E Ratio | max | industry-relative threshold | Price ÷ EDGAR TTM EPS |
| PEG Ratio | max | 1.0 | Forward P/E ÷ (forward EPS growth × 100); forward estimates need 2+ analysts |
| Price/FCF | max | 20 | Price ÷ FMP free cash flow per share |
| Debt/Equity | max | 1.0 | EDGAR |
| Quick Ratio | min | 1.0 | EDGAR |
| Operating Margin | min | 0% | EDGAR |
| EPS Growth YoY | min | 0% | EDGAR |
| Forward Revenue Growth | min | 0% | FMP analyst estimates (2+ analysts) |
| Est. LT Growth (soft) | min | 0% | FMP analyst estimates (2+ analysts) |
| Analyst Recommendation (soft) | max | 3.0 | FMP grades: newest grade per firm in 12 months (1=Strong Buy, 5=Strong Sell) |

**Deferred** (no reliable free source): `institutional_transactions`. `target_price_upside` is computed and displayed; its threshold filter is deferred.

**Score adjustments** (Investability stays clamped to 0-100): analyst adjustment -8 to +3 from the last 30 days (downgrade -2, upgrade +1, target cut of 10%+ -1.5, raise of 10%+ +0.5, each fading linearly to 0 over 30 days, with caps) and EPS revision adjustment -5 to +2 from FY1 estimate revisions over 7 and 30 days. Exact formulas: the Metrics Guide tab and `.kiro/steering/architecture.md`.

**No stale data**: every value carries an as-of date and has a maximum age: price, FMP ratios, profile, estimates, grades, targets and the industry P/E median 4 days; SEC financials 180 days after the quarter ended; guidance 30 days; industry HHI and averages 7 days; news 14 days. Older or undated values are cleared (None), the hard filters that need them fail (missing data = fail), and the dashboard shows the as-of date (Data as of block, price tooltip, Metrics Guide). `scripts/audit_data_integrity.py` flags any stored element past its limit. Values copied from the previous run (failed fetch, GRACE stocks) follow the same limits and keep their own date. Numbers and reasons: `.kiro/steering/architecture.md`, "Data Freshness: Market and Fundamental Data" and "Carried-Forward Values".
**Free cash flow and missing data (round 4)**: EDGAR free cash flow = operating cash flow - capex, computed only when both exist (a capex the filings report as 0 is a real zero). A missing capex leaves it empty; before, it was treated as 0 and overstated FCF (1,147 of 4,317 stocks, 6 of 87 tracked stocks). It only picks which stocks get FMP calls in Step 3; the P/FCF filter uses FMP free cash flow per share.
**Fundamental score is never carried (round 4)**: Step 4 scores every tracked stock (ACTIVE, GRACE, MANUAL) every run. If a screen input is missing or stale, the score is empty and the investability score is "not computable" (a dash with the reason in the table and the detail panel, a gap in the history chart, no alert), not an old number and not 0. Numbers and method: `.agents/tasks/round4-closeout/measurements.md`; open items and the rollout order (deploy, `scripts/backfill_guidance.py --apply`, Monday 17:00 ET run, then the audit): `.kiro/steering/architecture.md`, "Round 4 close-out".
**TTM rule**: every trailing-12-month figure (net income, revenue, operating income, interest, capex, operating cash flow) ends at the company's latest filed 10-Q/10-K and comes from its own SEC filings (companyfacts): the annual ending there, or annual + year-to-date - prior year-to-date as known when the annual was filed. If it cannot be formed the field stays empty and the stock fails the filter that needs it. The SEC bulk Frames API is no longer used (no filing dates, fiscal years filed under calendar years, mis-scaled annual rows such as RCMT's 16.3 billion for $16.3M). A restatement over 10% of the year (spin-off) leaves the TTM empty until a 10-K on the new basis. Revenue is the largest total-revenue line the company files (Revenues, bank net interest + noninterest income, REIT lease + contract revenue, fund investment income, ...); a part never stands in for the total. Whole-company per-share values (revenue, FCF) use all share classes. A stock split executed after the latest filing divides the per-share values by the split ratio (Polygon split list; SNDK 8-for-1). Known lag: between an earnings 8-K and the 10-Q, Step 1 is one quarter behind (SHOE, CNM on 2026-12-01). Details: `.kiro/steering/architecture.md`, Step 1.
**News window**: only articles published in the last 14 days are scored (measured on the 2026-11-20 run: 78.0% of 724 articles kept, 3 of 83 stocks with no fresh article). Undated articles are not scored. With no fresh article, sentiment is 0.0 with confidence 0.0 (neutral), never an old positive score. Earnings releases and transcripts up to 30 days old are used only for guidance extraction. Risk flags expire 14 days after their newest article.
**Audit checks**: `scripts/audit_data_integrity.py` includes `audit_freshness` (labels undated groups on pre-rollout rows `legacy_row_before_rollout`), `audit_fundamental_score` (a passing stock with no score, a carried score), `audit_industry_avg` and `audit_news` (stored element past its max age, element with no as-of date, stale price, article older than 14 days, undated article, sentiment without scored articles). Not yet run against the live table after this change: NOT CHECKED.
**Data rules**: an estimate from fewer than 2 analysts is left empty (so the stock fails the hard filter), the price target is the mean of each firm's newest target in 90 days (split-adjusted: FMP `adjPriceTarget`), and Step 7 recomputes every price-dependent metric on the newest final close before re-checking the P/E, PEG and P/FCF filters.

## Data Sources

| Source | What | Cost | Rate Limit |
|--------|------|------|------------|
| SEC EDGAR | Financial statements (~5,097 companies) | Free | Unlimited |
| Polygon.io | Stock prices (grouped daily), market-holiday calendar | Free | 5 req/min |
| FMP | Profile, ratios, estimates, grades, price targets, price bars, news | Plan NOT CHECKED | Step 3 limiter 4 req/s (plan limit NOT CHECKED) |
| TickerTick | News articles per ticker | Free | 10 req/min |
| Bedrock Claude Haiku 4.5 | Sentiment analysis | ~$3.60/month | Pay per token |

## Project Structure

```
stock-screener/
├── lib/stock-screener-stack.ts        CDK infrastructure (all AWS resources)
├── lambdas/
│   ├── fundamentals-fetcher/          Step 1: SEC EDGAR fundamentals (companyfacts)
│   │   └── providers/
│   │       ├── base.py                DataProvider ABC + StockFundamentals
│   │       ├── edgar_provider.py      ACTIVE: EDGAR companyfacts (one request per company)
│   │       └── fmp_provider.py        INACTIVE: retained for paid upgrade
│   ├── stock-screener/                Steps 2 & 4: Value filter (pre-screen + full screen)
│   ├── enrichment/                    Step 3: Polygon prices + FMP enrichment (parallel, rate-limited)
│   ├── news-fetcher/                  Step 5: FMP + TickerTick news, SEC 8-K earnings releases (sec_release.py)
│   ├── sentiment-analyzer/            Step 6: Bedrock/Claude sentiment
│   ├── score-calculator/              Step 7: Valuation recompute + investability score + DynamoDB
│   ├── alert-checker/                 Step 8: Threshold monitoring + SNS alerts
│   └── api/                           REST API for dashboard
├── frontend/                          React + TypeScript dashboard (Vite 8)
│   └── src/components/
│       ├── StockTable.tsx             Metrics table with color-coded pass/fail
│       ├── StockDetail.tsx            Company profile + scores + analysts + news
│       └── ScoreHistoryChart.tsx      Responsive SVG score history (30D/90D/1Y/All)
├── shared/config/
│   └── screener-filters.json          Filter thresholds (source of truth)
├── scripts/                           One-time utility scripts
└── .kiro/steering/architecture.md     Architecture & decisions doc
```

## GitHub

https://github.com/bahrigokhanyilmaz/StockScreener
