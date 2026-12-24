/**
 * API Client
 * 
 * All HTTP calls to the backend live here. Components never call fetch directly —
 * they use these functions. This gives us one place to change if the API evolves.
 */

import { API_BASE_URL } from './config.ts';

/** Advisory flag from Step 7: news is positive while the price fell sharply. Returns are fractions (-0.307 = -30.7%). */
export interface NewsPriceDivergence {
  flag: boolean;
  tier: 'strong' | 'mild';
  return_3d: number;
  return_1d: number | null;
  volume_ratio: number | null;
  sentiment: number;
  as_of: string;
  trigger_date: string;
  drop_start?: string;        // close the drop is measured from (written from 2026-12-02)
  return_since?: number;      // last close vs the close the drop ended on
  news_count?: number;        // articles published during the drop that the sentiment comes from
}

export interface GuidanceAnalystAction {
  firm: string;
  action: string;
  target: string;
}

/** Step 6 extraction of an earnings event; components the text did not state are 'not_stated'. */
export interface GuidanceSignal {
  guidance_vs_prior: 'raised' | 'maintained' | 'narrowed' | 'lowered' | 'not_stated';
  guidance_vs_consensus: 'above' | 'in_line' | 'below' | 'not_stated';
  margin_outlook: 'up' | 'flat' | 'down' | 'not_stated';
  demand_outlook: 'up' | 'flat' | 'down' | 'not_stated';
  one_time_or_pull_forward_flag: boolean;
  analyst_actions: GuidanceAnalystAction[];
  key_quotes_or_numbers: string[];
  evidence_fields_present: string[];
  verdict: 'positive' | 'neutral' | 'negative';
  confidence: number;
  event_key: string;
  event_date: string;
  extracted_at: string;
  extracted_on: string;
}

export interface AnalystGrade { firm: string; grade: string; score: number; date: string }
/** Grade change inside the last 90 days (Step 3). */
export interface AnalystAction { firm: string; from: string | null; to: string | null; action: string; date: string }
export interface AnalystTarget { firm: string; target: number; date: string }
/** Per-firm target change; pct is in percent (-23.53 = -23.53%). */
export interface AnalystTargetChange { firm: string; from_target: number; to_target: number; pct: number; date: string }
/** EPS revisions in percent versus the stored snapshot dated on/before today-7 and today-30. */
export interface EpsRevision {
  fy1_7d: number | null;
  fy2_7d: number | null;
  fy1_30d: number | null;
  fy2_30d: number | null;
  base_7d_date: string | null;
  base_30d_date: string | null;
  new_cut: boolean;
}
export interface StaleElement {
  element: string;
  as_of: string | null;
  age_days: number | null;
  max_days: number;
  reason: 'too_old' | 'missing_as_of';
}

export interface Stock {
  symbol: string;
  company_name: string;
  company_description: string;
  logo: string;
  weburl: string;
  sector: string;
  industry: string;
  sic_industry: string;
  price: number | null;
  market_cap: number | null;
  investability_score: number | null;
  fundamental_score: number | null;
  sentiment_score: number | null;
  sentiment_confidence: number | null;
  sentiment_scored_count?: number | null;
  sentiment_as_of?: string | null;
  sentiment_max_age_days?: number | null;
  sentiment_newest_article_at?: string | null;
  competition_as_of?: string | null;
  price_as_of?: string | null;
  price_stale?: boolean | null;
  period_end?: string | null;
  fmp_ratios_as_of?: string | null;
  fmp_profile_as_of?: string | null;
  estimates_as_of?: string | null;
  grades_as_of?: string | null;
  targets_as_of?: string | null;
  screen_price_as_of?: string | null;
  pe_industry_as_of?: string | null;
  hhi_as_of?: string | null;
  fundamental_score_as_of?: string | null;
  /** True when Step 7 stored no investability (the fundamental score could not be computed today). */
  score_not_computable?: boolean;
  /** Elements the pipeline cleared at write time because they were older than their limit. */
  stale_elements?: StaleElement[] | null;
  stale_failed?: string[] | null;
  /** Hard filters a not-passing stock fails today (Step 7); `stale:<element>` = a stale hard input. */
  failed_filters?: string[] | null;
  passes_screen?: boolean;
  pe_industry_median?: number | null;
  /** Elements older than their limit today (computed by the API at read time). */
  data_staleness?: StaleElement[] | null;
  competition_source?: string | null;
  sentiment_article_count?: number | null;
  news_price_divergence?: NewsPriceDivergence | null;
  guidance_signal?: GuidanceSignal | null;
  tracking_status: string;
  pe_ratio: number | null;
  forward_pe: number | null;
  peg_ratio: number | null;
  price_to_fcf: number | null;
  debt_to_equity: number | null;
  quick_ratio: number | null;
  operating_margin: number | null;
  eps_growth_yoy: number | null;
  operating_income_growth_yoy: number | null;
  revenue_growth_yoy: number | null;
  est_lt_growth: number | null;
  est_lt_revenue_growth: number | null;
  price_to_sales: number | null;
  revenue_accel_underpriced: boolean | null;
  grace_days_left: number | null;
  target_price_upside: number | null;
  analyst_target_price: number | null;
  analyst_count: number | null;
  analyst_recommendation?: number | null;
  analyst_firm_count?: number | null;
  analyst_grades?: AnalystGrade[] | null;
  analyst_actions?: AnalystAction[] | null;
  analyst_target_count?: number | null;
  analyst_targets?: AnalystTarget[] | null;
  analyst_target_changes?: AnalystTargetChange[] | null;
  grades_unmapped?: string[] | null;
  estimate_thin?: string[] | null;
  eps_revision?: EpsRevision | null;
  eps_ttm?: number | null;
  eps_ntm?: number | null;
  eps_ntm_basis?: string | null;
  pe_ratio_fmp?: number | null;
  valuation_price?: number | null;
  valuation_as_of?: string | null;
  valuation_failed?: string[] | null;
  eps_growth_fy?: number | null;
  revenue_growth_fy?: number | null;
  growth_fy_period?: string | null;
  eps_growth_basis?: string | null;
  revenue_growth_basis?: string | null;
  calc_version?: number | null;
  interest_coverage_ratio: number | null;
  hhi_score: number | null;
  competition_score: number | null;
  competition_reasoning: string | null;
  ai_threat: string | null;
  risk_flags: (string | Record<string, unknown>)[];
  first_tracked: string;
  last_updated: string;
  // Manual-tracking snapshot (present when the user has marked this stock)
  is_marked?: boolean;
  mark_price?: number | null;
  mark_date?: string | null;
  mark_change_pct?: number | null;
}

export interface ScoreHistoryPoint {
  date: string;
  investability_score: number | null;
  fundamental_score: number | null;
  sentiment_score: number | null;
  price: number | null;
}

export interface PipelineStatus {
  active_count: number;
  grace_count: number;
  manual_count: number;
  total_tracked: number;
  active_stocks: string[];
  grace_stocks: string[];
  manual_stocks: string[];
}

async function fetchJson<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch(`${API_BASE_URL}${path}`, options);
  if (!response.ok) {
    throw new Error(`API error: ${response.status} ${response.statusText}`);
  }
  return response.json();
}

export async function getStocks(): Promise<{ stocks: Stock[]; count: number }> {
  return fetchJson('/stocks');
}

export async function getStockDetail(ticker: string): Promise<{ stock: Stock }> {
  return fetchJson(`/stocks/${ticker}`);
}

export async function getStockHistory(ticker: string): Promise<{ history: ScoreHistoryPoint[]; data_points: number }> {
  return fetchJson(`/stocks/${ticker}/history`);
}

export interface NewsArticle {
  title: string;
  description: string;
  url: string;
  source: string;
  published_at: number | string;
  sentiment?: number;
  confidence?: number;
  risk_flags?: string[];
  summary?: string;
  // Stored articles only. Legacy items lack scored; fall back to relevant, then treat as scored.
  scored?: boolean;
  relevant?: boolean;
  duplicate_of?: string;
  snippet?: string;
}

export async function getStockNews(ticker: string): Promise<{ articles: NewsArticle[]; count: number; as_of?: string | null; max_age_days?: number }> {
  return fetchJson(`/stocks/${ticker}/news`);
}

export interface PriceBar {
  d: string;   // date YYYY-MM-DD
  o: number;   // open
  h: number;   // high
  l: number;   // low
  c: number;   // close
  v: number;   // volume
}

export async function getStockPrices(ticker: string): Promise<{ bars: PriceBar[]; bar_count: number }> {
  return fetchJson(`/stocks/${ticker}/prices`);
}

export interface TrackResult {
  message: string;
  status?: string;
  mark_price?: number | null;
  mark_date?: string | null;
}

export interface UntrackResult {
  message: string;
  mark_price?: number | null;
  mark_date?: string | null;
  unmark_price?: number | null;
  unmark_date?: string | null;
  change_pct?: number | null;
  removed_from_dashboard?: boolean;   // true when the stock was not ACTIVE and its data was removed
}

export async function trackStock(ticker: string): Promise<TrackResult> {
  return fetchJson(`/stocks/${ticker}/track`, { method: 'POST' });
}

export async function untrackStock(ticker: string): Promise<UntrackResult> {
  return fetchJson(`/stocks/${ticker}/track`, { method: 'DELETE' });
}

export interface TrackHistoryRecord {
  symbol: string;
  mark_date: string | null;
  mark_price: number | null;
  unmark_date: string | null;
  unmark_price: number | null;
  change_pct: number | null;
}

export async function getTrackHistory(): Promise<{ history: TrackHistoryRecord[]; count: number }> {
  return fetchJson('/track-history');
}

export interface TrackSummary {
  cumulative_pct: number | null;
  open_count: number;
  closed_count: number;
}

export async function getTrackSummary(): Promise<TrackSummary> {
  return fetchJson('/track-summary');
}

export async function getPipelineStatus(): Promise<PipelineStatus> {
  return fetchJson('/pipeline/status');
}

export interface PortfolioPosition {
  symbol: string;
  total_shares: number;
  avg_cost_basis: number;
  total_invested: number;
  current_price: number | null;
  unrealized_pnl: number | null;
  unrealized_pnl_pct: number | null;
  signal: string | null;
  signal_reasons: string[];
  peak_price: number | null;
}

export async function getPortfolio(): Promise<{ positions: PortfolioPosition[]; count: number }> {
  return fetchJson('/portfolio');
}

export async function getPortfolioDetail(ticker: string): Promise<{ ticker: string; summary: Record<string, unknown>; lots: Record<string, unknown>[]; current_price: number | null }> {
  return fetchJson(`/portfolio/${ticker}`);
}

export async function buyStock(ticker: string, price: number, shares: number, date: string): Promise<{ message: string }> {
  return fetchJson(`/portfolio/${ticker}/buy`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ price, shares, date }),
  });
}

export async function sellStock(ticker: string, price: number, lotId?: string): Promise<{ message: string }> {
  return fetchJson(`/portfolio/${ticker}/sell`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ price, lot_id: lotId }),
  });
}

export interface IndustryAverages {
  [industry: string]: {
    pe_ratio?: number;
    pe_median?: number;
    pe_lower_quartile?: number;
    debt_to_equity?: number;
    quick_ratio?: number;
    operating_margin?: number;
    eps_growth_yoy?: number;
    operating_income_growth_yoy?: number;
    revenue_growth_yoy?: number;
    sample_size?: number;
  };
}

export async function getIndustryAverages(): Promise<{ industries: IndustryAverages; count: number }> {
  return fetchJson('/industries');
}
