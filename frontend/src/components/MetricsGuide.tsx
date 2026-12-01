import { useState, useEffect } from 'react';
import { getIndustryAverages } from '../api.ts';
import type { Stock, IndustryAverages } from '../api.ts';
import { asOfText } from '../utils/freshness.ts';

/**
 * MetricsGuide Component
 *
 * Two sections:
 * 1. Metric definitions with interpretation of movement in either direction
 * 2. Industry average comparison for the selected stock's industry
 *    (real medians computed from ~5,097 stocks, persisted daily by pipeline)
 *
 * Displayed as a tab in the detail panel when a stock is selected.
 */

interface Props {
  stock: Stock;
}

// ==========================================
// METRIC DEFINITIONS & INTERPRETATION
// ==========================================

interface MetricDefinition {
  key: string;
  name: string;
  shortName: string;
  definition: string;
  formula: string;
  threshold: string;
  increasing: string;
  decreasing: string;
  category: 'valuation' | 'financial_health' | 'growth' | 'sentiment';
}

const METRIC_DEFINITIONS: MetricDefinition[] = [
  {
    key: 'pe_ratio',
    name: 'Price-to-Earnings Ratio (P/E)',
    shortName: 'P/E',
    definition: 'How much investors pay per dollar of earnings. Measures whether a stock is overvalued or undervalued relative to its profits.',
    formula: 'Valuation price / EDGAR trailing-12-month EPS (the same EPS basis as the industry median). Missing EPS → blank → fails.',
    threshold: '< industry median (industry-relative). Thin 4-digit SIC industries fall back to their 3-digit SIC group median; blank if still too few peers.',
    increasing: 'Stock becoming more expensive relative to earnings. Could signal overvaluation, or that investors expect accelerating future growth.',
    decreasing: 'Stock becoming cheaper relative to earnings. Could signal a buying opportunity (undervalued), or that the market expects declining earnings ahead.',
    category: 'valuation',
  },
  {
    key: 'forward_pe',
    name: 'Forward Price-to-Earnings (Fwd P/E)',
    shortName: 'Fwd P/E',
    definition: 'P/E calculated using analyst-estimated next-year earnings rather than trailing. Shows what the market expects the company to earn next year. Also the numerator of the forward PEG.',
    formula: 'Valuation price / NTM EPS. NTM EPS = w × FY1 + (1 - w) × FY2 with w = days to FY1 end / 365 (0 to 1). Each year needs at least 2 analysts. If FY2 is thin, FY1 alone is used only when FY1 ends 180+ days out; otherwise blank.',
    threshold: 'Display only — not a filter (we gate valuation on industry-relative P/E and forward PEG instead).',
    increasing: 'Analysts are revising earnings estimates down, or the stock price is rising faster than expected earnings growth. Suggests overvaluation risk.',
    decreasing: 'Analysts expect stronger future earnings, or the stock price hasn\'t caught up to improving estimates. Signals potential undervaluation.',
    category: 'valuation',
  },
  {
    key: 'peg_ratio',
    name: 'Forward PEG (Price/Earnings-to-Growth)',
    shortName: 'PEG',
    definition: 'Adjusts valuation for growth, fully forward-looking on BOTH sides: forward P/E divided by forward long-term growth. A PEG of 1.0 means you pay a "fair" price for expected growth; below 1.0 is growth at a discount. Uses forward (not trailing) inputs because trailing earnings are distorted by one-time items.',
    formula: 'Forward P/E / (Est. Long-Term Growth × 100)',
    threshold: '< 1.0 (hard filter). Blank/FAIL if no positive forward P/E or forward growth.',
    increasing: 'Growth slowing relative to valuation. Either forward P/E is expanding or expected growth is decelerating. Less attractive for value investors.',
    decreasing: 'Growth accelerating relative to valuation. More expected growth per dollar of price — the value-growth sweet spot.',
    category: 'valuation',
  },
  {
    key: 'price_to_fcf',
    name: 'Price-to-Free Cash Flow (P/FCF)',
    shortName: 'P/FCF',
    definition: 'How much you pay per dollar of actual cash the business generates after capital expenditures. More reliable than P/E since cash flow is harder to manipulate than earnings.',
    formula: 'Market cap / FMP whole-company free cash flow (TTM), at the valuation price; price / FMP FCF per share only when the total is unavailable. Whole-company figures count every share class (a company whose founders hold an unlisted class looks 2x cheaper on per-share figures). Missing or <= 0 → blank → fails.',
    threshold: '< 20 (our filter)',
    increasing: 'Cash generation declining relative to price. Could mean heavy capex investment (good long-term) or deteriorating cash conversion (bad).',
    decreasing: 'Cash generation improving relative to price. The business is throwing off more cash per dollar of stock price — strong buy signal for value investors.',
    category: 'valuation',
  },
  {
    key: 'price_to_sales',
    name: 'Price-to-Sales (P/S)',
    shortName: 'P/S',
    definition: 'How much you pay per dollar of revenue. Revenue is harder to manipulate than earnings, so P/S is useful for valuing companies on their top line. Used to power the ▲REV flag (compared to the industry-median P/S). Note: P/S ignores debt (unlike EV/Sales); our Debt/Equity < 1 filter bounds that blind spot.',
    formula: 'Market cap / FMP whole-company revenue (TTM), at the valuation price; price / FMP revenue per share as fallback',
    threshold: 'Display only — not a filter. Compared to industry-median P/S for the ▲REV flag.',
    increasing: 'Market paying more per dollar of sales. Richer valuation — the growth may already be priced in.',
    decreasing: 'Market paying less per dollar of sales. Cheaper on the top line; if revenue is accelerating this can signal mispricing (see ▲REV).',
    category: 'valuation',
  },
  {
    key: 'debt_to_equity',
    name: 'Debt-to-Equity Ratio (D/E)',
    shortName: 'D/E',
    definition: 'Total debt divided by shareholder equity. Measures financial leverage. Lower means the company relies less on borrowed money to fund operations.',
    formula: 'Total Liabilities / Shareholder Equity',
    threshold: '< 1.0 (our filter)',
    increasing: 'Company is taking on more debt relative to equity. Could signal aggressive expansion, share buybacks financed by debt, or deteriorating fundamentals forcing borrowing.',
    decreasing: 'Company is paying down debt or growing equity through retained earnings. Signals financial strengthening and lower bankruptcy risk.',
    category: 'financial_health',
  },
  {
    key: 'quick_ratio',
    name: 'Quick Ratio (Acid Test)',
    shortName: 'Quick Ratio',
    definition: 'Can the company pay all its short-term obligations with its most liquid assets (cash + receivables)? Excludes inventory which may be hard to sell quickly.',
    formula: '(Cash + Short-term Investments + Receivables) / Current Liabilities',
    threshold: '> 1.0 (our filter)',
    increasing: 'Liquidity improving. Company has more cash buffer to handle unexpected expenses or downturns. Reduces short-term risk.',
    decreasing: 'Liquidity tightening. Could signal heavy spending, slowing collections, or growing short-term debts. Below 1.0 is a red flag for potential cash crunch.',
    category: 'financial_health',
  },
  {
    key: 'operating_margin',
    name: 'Operating Margin',
    shortName: 'Op Margin',
    definition: 'What percentage of revenue becomes operating profit after paying for cost of goods and operating expenses (but before interest and taxes). Measures core business profitability.',
    formula: 'Operating Income / Revenue',
    threshold: '> 0% (hard filter). Override: passes if revenue growth > 20% (investing heavily for growth).',
    increasing: 'Business becoming more efficient. Could signal pricing power, cost reductions, or economies of scale. Sustainable margin expansion is very bullish.',
    decreasing: 'Profitability eroding. Could signal rising costs, competitive pressure, or heavy investment in growth. Temporary dips for expansion are OK; persistent declines are concerning.',
    category: 'financial_health',
  },
  {
    key: 'operating_income_growth_yoy',
    name: 'Operating Income Growth (Year-over-Year)',
    shortName: 'Op Income Growth',
    definition: 'How much operating income grew versus the same period last year. Measures the trajectory of core-business profitability (before interest and taxes).',
    formula: '(Current Operating Income - Prior Year Operating Income) / Prior Year Operating Income',
    threshold: 'Display only — not a filter.',
    increasing: 'Accelerating earnings growth. Strongest signal for stock price appreciation. Market typically rewards accelerating earnings with multiple expansion.',
    decreasing: 'Earnings growth slowing or turning negative. Stock may face downward pressure. Persistent negative growth often precedes significant price declines.',
    category: 'growth',
  },
  {
    key: 'revenue_growth_yoy',
    name: 'Revenue Growth — Trailing (Rev ←)',
    shortName: 'Rev ← (trailing)',
    definition: 'How much the company\'s top-line sales grew compared to last year, from actual filings. Backward-looking. Shown for context only — it is NOT a screening filter.',
    formula: '(Current TTM Revenue - Prior TTM Revenue) / Prior TTM Revenue (SEC filings; the stock panel shows the basis). Each TTM must end at the company\'s latest reported quarter (four consecutive quarters, Q4 derived from the annual figure); if it cannot, the value is blank, never an older period.',
    threshold: 'Not filtered (display only)',
    increasing: 'Demand accelerating. Company is gaining market share or expanding into new markets. Combined with stable margins, this drives sustainable growth.',
    decreasing: 'Demand slowed last year. Could signal market saturation, competitive losses, or macro headwinds. We now screen on forward revenue growth instead.',
    category: 'growth',
  },
  {
    key: 'est_lt_revenue_growth',
    name: 'Revenue Growth — Forward (Rev →)',
    shortName: 'Rev → (forward)',
    definition: 'Analyst consensus estimate of the company\'s revenue (top-line) growth rate over the next 1-3 years. Forward-looking. This is our hard revenue filter: a company must be expected to keep growing sales.',
    formula: 'CAGR from the latest past fiscal-year consensus row (within 400 days) to the furthest of the first 5 future rows with at least 2 revenue analysts. Years = days between the two period ends / 365.25.',
    threshold: '> 0% (hard filter — missing = FAIL)',
    increasing: 'Analysts expect sales to keep expanding. Sustainable top-line growth underpins long-term value creation.',
    decreasing: 'Analysts expect sales to shrink. A company projected to lose revenue is excluded regardless of current profitability.',
    category: 'growth',
  },
  {
    key: 'revenue_accel_underpriced',
    name: 'Revenue Acceleration Underpriced (▲REV)',
    shortName: '▲REV',
    definition: 'Advisory flag (badge next to the ticker). Highlights stocks whose revenue is ACCELERATING (forward revenue growth > trailing revenue growth) yet still trade BELOW their industry-median Price-to-Sales — i.e., the acceleration may not be reflected in the price yet. Revenue-based (not earnings) to avoid one-time-item distortion. Display-only; it never affects screening.',
    formula: 'Flag if (est_lt_revenue_growth > revenue_growth_yoy) AND (P/S < industry-median P/S)',
    threshold: 'Advisory badge only — not a filter.',
    increasing: 'When set: a candidate worth investigating — accelerating top line not yet priced in on a sales basis.',
    decreasing: 'When absent: either growth is not accelerating, or the stock already trades at/above its peers on P/S.',
    category: 'growth',
  },
  {
    key: 'est_lt_growth',
    name: 'Estimated Long-Term EPS (Earnings) Growth — Forward (EPS Gr →)',
    shortName: 'EPS Gr → (forward)',
    definition: 'Analyst consensus estimate of the company\'s EARNINGS (EPS) growth rate over the next 1-3 years (CAGR to the furthest available estimate, up to 3 years). Forward-looking. Distinct from revenue growth — earnings can be temporarily negative while a company invests, even as revenue grows. Also the denominator of the forward PEG.',
    formula: 'CAGR from the latest past fiscal-year consensus EPS (within 400 days; FY1 if none) to the furthest of the first 3 future rows with at least 2 EPS analysts (FY2 or later). Years = days between period ends / 365.25. Blank when no row qualifies.',
    threshold: 'Must be > 0 for a valid forward PEG (negative/zero forward growth → PEG blank → stock fails).',
    increasing: 'Analysts becoming more optimistic about future earnings. Positive revisions often precede stock price gains.',
    decreasing: 'Analysts cutting earnings forecasts. Negative revisions signal deteriorating business outlook — but may also reflect heavy reinvestment while revenue still grows.',
    category: 'growth',
  },
  {
    key: 'analyst_recommendation',
    name: 'Analyst Recommendation',
    shortName: 'Analyst Rec',
    definition: 'Average analyst consensus rating. Scale: 1 = Strong Buy, 2 = Buy, 3 = Hold, 4 = Sell, 5 = Strong Sell. We require Hold or better (score <= 3.0).',
    formula: 'Mean of each firm\'s NEWEST grade in the last 12 months (Strong Buy / Outperform-class 1 to 1.5, Buy 2, Hold 3, Sell 4, Strong Sell 5). A firm counts once. No grade in 12 months → blank (the soft filter skips it).',
    threshold: '<= 3.0 (soft — applied if data available)',
    increasing: 'Analysts downgrading. Moving from Buy toward Hold/Sell. Suggests consensus is becoming less bullish on the stock.',
    decreasing: 'Analysts upgrading. Moving from Hold toward Buy/Strong Buy. Signals growing institutional conviction in the stock.',
    category: 'sentiment',
  },
  {
    key: 'sentiment_score',
    name: 'News Sentiment Score',
    shortName: 'Sentiment',
    definition: 'AI-analyzed sentiment from recent news articles. Range: -1.0 (extremely negative) to +1.0 (extremely positive). Captures market perception and potential catalysts not yet in the numbers.',
    formula: 'Weighted average of Claude AI sentiment scores over articles at most 14 days old (none = neutral 0, confidence 0): weight = confidence × recency (half-life 4 days) × source (company press releases 0.5). Same-event articles count once.',
    threshold: '> -0.3 (our filter)',
    increasing: 'News coverage becoming more positive. Could signal improving perception, upcoming catalysts, or resolution of previous concerns.',
    decreasing: 'News coverage becoming more negative. May precede price declines. Watch for risk flags (lawsuits, SEC investigations, management changes).',
    category: 'sentiment',
  },
  {
    key: 'competition_score',
    name: 'Competition Score',
    shortName: 'Comp',
    definition: 'Competitive landscape rating from 1 (dominant/near-monopoly) to 5 (highly competitive/fragmented). Combines quantitative HHI analysis from SEC revenue data with Claude AI adjustment for niche positioning, moat strength, recent competitive dynamics, and AI disruption threat (how easily the company\'s offerings can be replicated or replaced by others using AI).',
    formula: 'Base: HHI from SEC SIC industry revenue concentration → mapped to 1-5. Adjusted by Claude considering moat, switching costs, brand, network effects, recent news, and AI disruptability (easily-replicable software/content/routine services push toward commoditization; proprietary data, regulatory barriers, physical assets, and network effects are AI-resilient).',
    threshold: 'Lower is better (1=strong position, contributes +15% to investability)',
    increasing: 'Competition intensifying. New entrants, pricing pressure, or loss of differentiation. May signal margin compression ahead.',
    decreasing: 'Competitive position strengthening. Could indicate consolidation, regulatory barriers, or successful moat building.',
    category: 'sentiment',
  },
];

// ==========================================
// INDUSTRY AVERAGES (fetched from API — real medians from 5,097 stocks)
// ==========================================

interface IndustryMetrics {
  pe_ratio?: number;
  debt_to_equity?: number;
  quick_ratio?: number;
  operating_margin?: number;
  operating_income_growth_yoy?: number;
  revenue_growth_yoy?: number;
  sample_size?: number;
  as_of?: string | null;
  stale?: boolean;
  max_age_days?: number;
}

function comparisonLabel(stockValue: number | null, industryAvg: number, type: 'max' | 'min'): { label: string; color: string } {
  if (stockValue === null || stockValue === undefined) return { label: '—', color: '#64748b' };
  const diff = ((stockValue - industryAvg) / Math.abs(industryAvg || 1)) * 100;

  if (type === 'max') {
    // Lower is better for max filters (P/E, D/E)
    if (diff <= -20) return { label: 'Well Below Avg', color: '#4ade80' };
    if (diff <= -5) return { label: 'Below Avg', color: '#86efac' };
    if (diff <= 5) return { label: 'At Avg', color: '#fbbf24' };
    if (diff <= 20) return { label: 'Above Avg', color: '#fb923c' };
    return { label: 'Well Above Avg', color: '#f87171' };
  } else {
    // Higher is better for min filters (margins, growth)
    if (diff >= 20) return { label: 'Well Above Avg', color: '#4ade80' };
    if (diff >= 5) return { label: 'Above Avg', color: '#86efac' };
    if (diff >= -5) return { label: 'At Avg', color: '#fbbf24' };
    if (diff >= -20) return { label: 'Below Avg', color: '#fb923c' };
    return { label: 'Well Below Avg', color: '#f87171' };
  }
}

const CATEGORY_LABELS: Record<string, string> = {
  valuation: 'Valuation Metrics',
  financial_health: 'Financial Health',
  growth: 'Growth Metrics',
  sentiment: 'Sentiment & Analyst',
};

const CATEGORY_ORDER = ['valuation', 'financial_health', 'growth', 'sentiment'];

export default function MetricsGuide({ stock }: Props) {
  const [industryData, setIndustryData] = useState<IndustryMetrics | null>(null);
  const [industryName, setIndustryName] = useState<string>('');
  const [sampleSize, setSampleSize] = useState<number>(0);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    async function loadAverages() {
      setLoading(true);
      try {
        const data = await getIndustryAverages();
        const industries = data.industries || {};

        // Match using SEC SIC industry (exact match against DynamoDB keys)
        const sicIndustry = stock.sic_industry || '';
        let matched: IndustryMetrics | null = null;
        let matchedName = '';

        if (sicIndustry && industries[sicIndustry]) {
          matched = industries[sicIndustry];
          matchedName = sicIndustry;
        } else {
          // Fallback: try Finnhub industry with partial matching
          const stockIndustry = stock.industry || '';
          for (const [key, val] of Object.entries(industries)) {
            const lower = stockIndustry.toLowerCase();
            if (key.toLowerCase().includes(lower) || lower.includes(key.toLowerCase())) {
              matched = val as IndustryMetrics;
              matchedName = key;
              break;
            }
          }
        }

        setIndustryData(matched);
        setIndustryName(matchedName || sicIndustry || stock.industry || '');
        setSampleSize((matched as IndustryMetrics)?.sample_size || 0);
      } catch (err) {
        console.error('Failed to load industry averages:', err);
      } finally {
        setLoading(false);
      }
    }
    loadAverages();
  }, [stock.sic_industry, stock.industry]);

  return (
    <div className="metrics-guide">
      {/* Industry Comparison Header */}
      <div className="industry-comparison-header">
        <h4>vs. Industry Median</h4>
        <span className="industry-name">
          {industryName || 'Unknown'}
          {sampleSize > 0 && <span className="sample-size"> ({sampleSize} companies)</span>}
        </span>
        {industryData && (
          <span className={`sample-size ${industryData.stale ? 'stale-value' : ''}`}>
            {' '}· medians computed {asOfText(industryData.as_of, Date.now())}
            {industryData.stale ? ` · STALE (limit ${industryData.max_age_days ?? 7} days)` : ''}
          </span>
        )}
      </div>

      <p className="data-freshness-note" style={{ color: '#64748b', fontSize: '0.7rem', margin: '0.25rem 0 0.5rem' }}>
        Data freshness: every value carries an as-of date (see "Data as of" on the Overview tab). Limits: price,
        FMP ratios, estimates, grades, targets and the industry P/E median 4 days; SEC financials 180 days after the
        quarter ended; guidance 30 days; industry HHI and averages 7 days; news 14 days. Older values are cleared, and a
        filter that needs one fails. A value kept from the previous run keeps its own older date and is carried only inside
        these limits. The fundamental score is never carried: it is recomputed every run for every tracked stock (ACTIVE, GRACE and manually marked), and when a screen input is missing or stale it is blank and the investability score is shown as "not computable" (a dash). Trailing-12-month figures always end at the latest reported quarter or are blank. Free cash flow from SEC filings is operating cash flow minus capex and is blank when the capex is missing (a capex of 0 reported by the company counts as 0).
      </p>
      {/* Comparison Table */}
      {loading ? (
        <p style={{ color: '#64748b', fontSize: '0.8rem', padding: '0.5rem' }}>Loading industry data...</p>
      ) : !industryData ? (
        <p style={{ color: '#64748b', fontSize: '0.8rem', padding: '0.5rem' }}>
          No industry average data available for "{stock.industry || 'unknown'}".
          Industry medians are computed on each pipeline run.
        </p>
      ) : (
        <div className="comparison-table">
          <div className="comparison-row comparison-header-row">
            <span className="comp-metric">Metric</span>
            <span className="comp-stock">{stock.symbol}</span>
            <span className="comp-avg">Ind. Median</span>
            <span className="comp-verdict">vs. Industry</span>
          </div>
          {industryData.pe_ratio != null && renderComparisonRow('P/E', stock.pe_ratio, industryData.pe_ratio, 'max')}
          {industryData.debt_to_equity != null && renderComparisonRow('D/E', stock.debt_to_equity, industryData.debt_to_equity, 'max')}
          {industryData.quick_ratio != null && renderComparisonRow('Quick Ratio', stock.quick_ratio, industryData.quick_ratio, 'min')}
          {industryData.operating_margin != null && renderComparisonRow('Op Margin', stock.operating_margin, industryData.operating_margin, 'min', true)}
          {industryData.operating_income_growth_yoy != null && renderComparisonRow('Op Income Growth', stock.operating_income_growth_yoy, industryData.operating_income_growth_yoy, 'min', true)}
          {industryData.revenue_growth_yoy != null && renderComparisonRow('Rev Growth', stock.revenue_growth_yoy, industryData.revenue_growth_yoy, 'min', true)}
        </div>
      )}

      {/* Metric Definitions by Category */}
      <div className="definitions-section">
        <h4>How Scores Are Calculated</h4>

        <div className="definition-card">
          <div className="def-header">
            <span className="def-name">Investability Score (0–100)</span>
          </div>
          <p className="def-text">
            The final ranking score that combines fundamentals, market sentiment, and competitive positioning. All components are on a 0–100 scale, so the result properly fills 0–100.
          </p>
          <div className="def-formula">
            <span className="formula-label">Formula:</span> (0.6 × Fundamental Score) + (0.25 × Sentiment Normalized) + (0.15 × Competition Normalized) + Risk Penalties + Guidance Penalty + Analyst Adjustment + EPS Revision Adjustment + ▲REV bonus (+5), clamped to 0–100
          </div>
          <div className="score-breakdown-details">
            <p><strong>Sentiment Normalized (0–100):</strong> 50 + (raw_sentiment × 50 × confidence)</p>
            <p>• Neutral news or low confidence → 50 (no impact)</p>
            <p>• Very positive, high confidence → approaches 100 (boosts score)</p>
            <p>• Very negative, high confidence → approaches 0 (drags score down)</p>
            <p><strong>Competition Normalized (0–100):</strong> (5 - competition_score) × 25</p>
            <p>• Score 1 (dominant) → 100 | Score 3 (moderate) → 50 | Score 5 (fragmented) → 0</p>
            <p><strong>Risk Penalties:</strong> Fraud (-35), SEC investigation (-30), accounting irregularity (-25), revenue risk (-15), regulatory risk (-15), lawsuit/management/recall (-10)</p>
            <p><strong>Guidance Penalty (0 to -15):</strong> applied only when the earnings-guidance reading (see the Guidance card below) is negative: forward guidance below analyst consensus, or guidance lowered against the company's prior range when no consensus is stated. Once negative, every stated component adds points: guidance lowered vs prior +6, guidance below consensus +5, margin outlook down +4, demand outlook down +3, pull-forward or one-time items +2 (total capped at 15). Penalty = -points × confidence × decay, where decay = 1 - days since earnings / 30 (zero after 30 days). Good guidance gives no bonus.</p>
            <p><strong>Analyst Adjustment (-8 to +3):</strong> events from the last 30 days, each scaled by decay = 1 - age / 30. Downgrade -2.0 each (downgrades total at most -6), upgrade +1.0 each (upgrades total at most +3), price-target cut of 10% or more -1.5 each (cuts total at most -3), target raise of 10% or more +0.5 each (raises total at most +1). The sum is clamped to -8…+3. Example: a downgrade 14 days old is -2 × (1 - 14/30) = -1.07.</p>
            <p><strong>EPS Revision Adjustment (-5 to +2):</strong> uses FY1 EPS revisions from our stored daily snapshots against the snapshot dated 7 and 30 days ago (matched by fiscal period end). r = the lower of the 7-day and 30-day revision. If r is -3% or lower the adjustment is max(-5, r / 2), so -10% gives -5. Otherwise, if the 30-day revision is +5% or higher, it is min(+2, revision_30d / 5). Otherwise 0. Needs at least 2 FY1 analysts in both snapshots; without them there is no adjustment. Example: -1.96% gives 0.</p>
            <p><strong>Example:</strong> Fundamental 64, Sentiment raw -0.28 with confidence 0.55, Competition score 2 → Sentiment normalized = 42.3, Competition normalized = 75 → Investability = (0.6 × 64) + (0.25 × 42.3) + (0.15 × 75) = 38.4 + 10.6 + 11.3 = <strong>60.3</strong> before penalties.</p>
            <p><strong>Guidance example:</strong> below consensus (5) + margin down (4) + pull-forward (2) = 11 points, confidence 0.8: penalty is -8.8 on earnings day and -4.4 fifteen days later, so 60.3 becomes 51.5, then 55.9.</p>
          </div>
        </div>

        <div className="definition-card">
          <div className="def-header">
            <span className="def-name">Fundamental Score (0–100)</span>
          </div>
          <p className="def-text">
            Measures how strongly a stock passes each value filter. A stock that barely passes every metric scores low; one that crushes every threshold scores high.
          </p>
          <div className="def-formula">
            <span className="formula-label">Method:</span> Each filter is scored 0–1 individually, then all scores are averaged and multiplied by 100.
          </div>
          <div className="score-breakdown-details">
            <p><strong>Per-filter scoring (0 to 1):</strong></p>
            <p>• At the threshold = 0 (you just barely passed)</p>
            <p>• At the best end of the range = 1.0 (you crushed it)</p>
            <p><strong>Final score:</strong> average of all per-filter scores × 100</p>
            <p><strong>Missing input:</strong> if any filter has no value for the stock (or its SEC financials are stale), the Fundamental Score is blank, not an average of the filters that have data. The Investability Score is then "not computable" and is not replaced by an older number or by 0. Blank growth rates (Rev ←, EPS ←) are not filters: a blank Rev ← only means the operating-margin override for negative margins cannot apply.</p>
            <p><strong>Example:</strong> PEG threshold is 1.0 (best possible is 0.1). Stock with PEG 0.3: score = (1.0 - 0.3) / (1.0 - 0.1) = 0.78. Stock at PEG 0.95: score = (1.0 - 0.95) / (1.0 - 0.1) = 0.06 (barely passed). If all filters average 0.60, the Fundamental Score = <strong>60</strong>.</p>
          </div>
        </div>

        <div className="definition-card">
          <div className="def-header">
            <span className="def-name">Sentiment Score (-100 to +100)</span>
          </div>
          <p className="def-text">
            AI-analyzed news sentiment from recent articles. Claude AI reads each article about the stock, rates it from -1.0 (extremely negative) to +1.0 (extremely positive), and assigns a confidence level (0–1). The final score is displayed scaled to -100 to +100 in the UI. With no article from the last 14 days the score is neutral (0) with no confidence. Each article shows its age; the card shows the newest scored article's age and the as-of date. The card shows "scored n of m articles": m articles were analyzed, n of them counted (irrelevant articles and repeats of the same event are shown greyed as "not scored").
          </p>
          <div className="def-formula">
            <span className="formula-label">Method:</span> For each counted article: weight = confidence × recency × source. Only articles with a publish date and at most 14 days old are counted (older and undated ones are dropped before scoring). Recency halves every 4 days (floor 0.05). Company-issued wires (Business Wire, GlobeNewswire, PR Newswire, Accesswire) weigh 0.5 unless they carry a risk flag. Raw score = sum(sentiment × weight) / sum(weight). Displayed as raw score × 100.
          </div>
          <div className="score-breakdown-details">
            <p><strong>Step 1:</strong> Fetch up to 12 articles per stock, none older than 14 days (earnings coverage up to 30 days old is read for guidance only, never scored) (FMP, plus TickerTick after earnings, a price-vs-news divergence, or thin FMP coverage), keeping only stories about the company.</p>
            <p><strong>Step 2:</strong> Claude AI reads each article and rates: Is it relevant to this stock? What's the sentiment (-1 to +1)? How confident is it (0 to 1)?</p>
            <p><strong>Step 3:</strong> Irrelevant articles are discarded and the same event reported twice counts once. Remaining articles are averaged by weight: confidence × recency × source (a fresh, confident article counts far more than a week-old recap or a company press release).</p>
            <p><strong>Step 4:</strong> Risk flags extracted (fraud allegations, SEC investigations, lawsuits, etc.) — these become hard penalties on the Investability Score.</p>
            <p><strong>Example:</strong> 3 counted articles: (sentiment=+0.6, conf=0.9, today), (+0.2, conf=0.5, 4 days old), (-0.3, conf=0.7, 8 days old). Weights = 0.9, 0.5×0.5 = 0.25, 0.7×0.25 = 0.175. Raw score = (0.54 + 0.05 - 0.0525) / 1.325 = <strong>+0.41</strong> → displayed as <strong>+41</strong> in the UI. A score of 0 on a scored article is shown as a grey 0; "not scored" articles show no number.</p>
          </div>
        </div>

        <div className="definition-card">
          <div className="def-header">
            <span className="def-name">Earnings Guidance</span>
          </div>
          <p className="def-text">
            Article-by-article sentiment misses the outlook: a company can beat the quarter while guiding below consensus, and the stock falls. After an earnings event (earnings or results headlines in the last 7 days), Claude reads, once, the company's official earnings release filed with the SEC (8-K; fixed text, so every reading of one event starts from the same company document), the analyst consensus this app recorded before the release when it has one, analyst notes and the transcript, and reports what the text states: guidance versus prior, guidance versus consensus, margin outlook, demand outlook, pull-forward or one-time items, and analyst actions. Anything the text does not state is "not stated"; the model is not allowed to guess consensus. The verdict is set by the system from those stated fields with a ranked rule, not taken from the model: (1) guidance below consensus, or (2) guidance lowered vs prior when no consensus is stated, makes it negative, even if the quarter beat or the full-year range was raised. Margin down, demand down and pull-forward/one-time items on their own are cautions: shown in the card, never a negative reading, and no penalty. The model's own verdict is stored as model_verdict. On identical text the reading is the same every time (28 of 28 runs on 2026-12-01).
          </p>
          <div className="def-formula">
            <span className="formula-label">Effect:</span> a negative verdict lowers the Investability Score by up to 15 points (see Guidance Penalty above), fading to zero over 30 days. The Table shows G▼ for a negative reading. At most 12 stocks are read per run and each earnings event is read once (one re-read if the transcript arrives later).
          </div>
        </div>

        <div className="definition-card">
          <div className="def-header">
            <span className="def-name">Analyst data rules</span>
          </div>
          <p className="def-text">
            Grades: FMP returns each firm's full history, so we keep the newest grade per firm inside 12 months. Price targets: only notes about this company count (a note about another company filed under the ticker is dropped); we keep each firm's newest target inside 90 days and average them. The Target column shows the count, for example "$77.50 (2)". No target in 90 days leaves the target and upside blank; a year-long average is not used. Targets and estimates from a single firm or analyst are marked "thin". A thin estimate cannot satisfy a hard filter: forward P/E, EPS growth and revenue growth need at least 2 analysts, and an empty value fails the screen. The Signals column shows A▼ (downgrade in 30 days), T▼ (target cut of 10% or more in 30 days) and E▼ (FY1 EPS revised down 3% or more).
          </p>
        </div>
        <div className="definition-card">
          <div className="def-header">
            <span className="def-name">Price basis</span>
          </div>
          <p className="def-text">
            Step 3 screens on the FMP profile price (same moment as market cap), falling back to the Polygon close. Step 7 then recomputes P/E, forward P/E, PEG, P/FCF, P/S and target upside on one price, the newest final daily bar close, and re-checks the P/E, PEG and P/FCF hard filters on it. A stock that now fails moves to GRACE. The stock panel shows the valuation price and its date. Growth figures are EDGAR trailing-12-month values; FMP fiscal-year growth is used only when the filing value is missing and the fiscal year ended within 400 days, and the panel then labels it with the fiscal year end.
          </p>
        </div>
        <div className="definition-card">
          <div className="def-header">
            <span className="def-name">Price vs News Divergence (DIV)</span>
          </div>
          <p className="def-text">
            Advisory flag, never part of the score or the screen. It lights when news sentiment is clearly positive (above +0.30) while the price dropped sharply: down 10% or more over 3 trading days (strong, red), or down 7% or more with volume at least 2x the prior 20-day average (mild, amber). It stays lit for about 5 sessions after the drop. It means "check why": the news we scored may be missing the reason for the fall.
          </p>
        </div>
      </div>

      {/* Metric Definitions by Category */}
      <div className="definitions-section">
        <h4>Metric Definitions & Interpretation</h4>
        {CATEGORY_ORDER.map(cat => {
          const metrics = METRIC_DEFINITIONS.filter(m => m.category === cat);
          return (
            <div key={cat} className="definition-category">
              <h5>{CATEGORY_LABELS[cat]}</h5>
              {metrics.map(metric => (
                <div key={metric.key} className="definition-card">
                  <div className="def-header">
                    <span className="def-name">{metric.name}</span>
                    <span className="def-threshold">{metric.threshold}</span>
                  </div>
                  <p className="def-text">{metric.definition}</p>
                  <div className="def-formula">
                    <span className="formula-label">Formula:</span> {metric.formula}
                  </div>
                  <div className="def-interpretations">
                    <div className="interp-item interp-up">
                      <span className="interp-arrow">↑</span>
                      <span>{metric.increasing}</span>
                    </div>
                    <div className="interp-item interp-down">
                      <span className="interp-arrow">↓</span>
                      <span>{metric.decreasing}</span>
                    </div>
                  </div>
                </div>
              ))}
            </div>
          );
        })}
      </div>
    </div>
  );
}

function renderComparisonRow(
  label: string,
  stockValue: number | null | undefined,
  avgValue: number,
  type: 'max' | 'min',
  isPercent = false,
) {
  const val = stockValue ?? null;
  const comparison = comparisonLabel(val, avgValue, type);
  const formatVal = (v: number | null) => {
    if (v === null || v === undefined) return '—';
    return isPercent ? `${(v * 100).toFixed(1)}%` : v.toFixed(2);
  };
  const formatAvg = (v: number) => {
    return isPercent ? `${(v * 100).toFixed(1)}%` : v.toFixed(2);
  };

  return (
    <div className="comparison-row">
      <span className="comp-metric">{label}</span>
      <span className="comp-stock">{formatVal(val)}</span>
      <span className="comp-avg">{formatAvg(avgValue)}</span>
      <span className="comp-verdict" style={{ color: comparison.color }}>{comparison.label}</span>
    </div>
  );
}
