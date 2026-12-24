import type { Stock } from '../api.ts';

type Num = number | null | undefined;

const num = (v: Num, digits = 2) => (v == null ? 'missing' : v.toFixed(digits));
const pct = (v: Num) => (v == null ? 'missing' : `${(v * 100).toFixed(1)}%`);

const STALE_LABELS: Record<string, string> = {
  edgar: 'SEC financials',
  fmp_ratios: 'FMP ratios',
  estimates: 'analyst estimates',
  industry_pe: 'industry P/E median',
};

/** One readable line per failed filter: the stock's value against the rule it breaks. */
export function failedFilterLine(name: string, s: Stock): string {
  switch (name) {
    case 'pe_ratio':
      return s.pe_industry_median != null
        ? `P/E ${num(s.pe_ratio)}: must be positive and under the industry median ${num(s.pe_industry_median)}`
        : `P/E ${num(s.pe_ratio)}: no industry median available`;
    case 'peg_ratio': return `PEG ${num(s.peg_ratio)}: must be 1.0 or less`;
    case 'price_to_fcf': return `P/FCF ${num(s.price_to_fcf)}: must be 20 or less`;
    case 'debt_to_equity':
      return `D/E ${num(s.debt_to_equity)}: must be 1.0 or less (or interest coverage above 3.0, now ${num(s.interest_coverage_ratio, 1)})`;
    case 'quick_ratio': return `Quick ratio ${num(s.quick_ratio)}: must be at least 1.0`;
    case 'operating_margin': return `Operating margin ${pct(s.operating_margin)}: must be above 0% (or revenue growth above 20%)`;
    case 'est_lt_revenue_growth': return `Forward revenue growth ${pct(s.est_lt_revenue_growth)}: must be at least 0%`;
    case 'eps_growth_yoy': return `EPS growth ${pct(s.eps_growth_yoy)}: must be at least 0%`;
    case 'est_lt_growth': return `Forward EPS growth ${pct(s.est_lt_growth)}: must be at least 0%`;
    case 'analyst_recommendation': return `Analyst rating ${num(s.analyst_recommendation)}: must be 3.0 or better`;
    case 'price_stale': return 'No current price (older than 4 days)';
    default:
      if (name.startsWith('stale:')) {
        const el = name.slice('stale:'.length);
        return `Stale ${STALE_LABELS[el] ?? el}: too old to screen on`;
      }
      return name.replace(/_/g, ' ');
  }
}

/** Tooltip of the status pill: GRACE (and MANUAL) stocks that fail the screen list what fails. */
export function statusPillTitle(s: Stock): string {
  const lines: string[] = [];
  if (s.tracking_status === 'GRACE' && s.grace_days_left != null) {
    lines.push(`${s.grace_days_left} day(s) until removed`);
  }
  if (s.tracking_status === 'GRACE' || s.tracking_status === 'MANUAL') {
    if (s.passes_screen === false) {
      const failed = s.failed_filters ?? [];
      lines.push(failed.length
        ? `Failing today:\n${failed.map(n => `• ${failedFilterLine(n, s)}`).join('\n')}`
        : 'Fails the screen, but no failing metric is recorded yet (shown after the next pipeline run)');
    }
  }
  return lines.join('\n');
}
