import { describe, expect, it } from 'vitest';
import { renderToString } from 'react-dom/server';
import StockTable from '../components/StockTable.tsx';
import type { Stock } from '../api.ts';

// Round 4, items 4 and 5: null growth and a missing investability must render as a dash, never NaN,
// "null%", "undefined" or a number.
const base = { symbol: 'INTU', company_name: 'Intuit', tracking_status: 'ACTIVE', risk_flags: [], investability_score: 71,
  fundamental_score: 60, price: 270.44, first_tracked: '2026-11-01' };
const render = (over: Record<string, unknown>) => renderToString(
  <StockTable stocks={[{ ...base, ...over } as unknown as Stock]} trends={{}} ownedSymbols={new Set()}
    industryAverages={{}} selectedTicker={null} onSelectStock={() => {}} onBuy={() => {}}
    onRelease={() => {}} onToggleMark={() => {}} />);

describe('StockTable with null data', () => {
  it('renders null growth rates without NaN, null or undefined text', () => {
    const html = render({ eps_growth_yoy: null, revenue_growth_yoy: null, est_lt_revenue_growth: null });
    expect(html).toContain('INTU');
    expect(html).not.toMatch(/NaN|null%|undefined/);
  });
  it('shows a dash and the not-computable reason when the investability is null', () => {
    const html = render({ investability_score: null, score_not_computable: true });
    expect(html).toContain('Not computable');
    expect(html).toMatch(/score-badge[^>]*title="Not computable[^"]*"[^>]*>—</);
  });
  it('does not crash when the key is absent (Step 7 stores no score)', () => {
    const row: Record<string, unknown> = { ...base };
    delete row.investability_score;
    const html = renderToString(<StockTable stocks={[row as unknown as Stock]} trends={{}} ownedSymbols={new Set()}
      industryAverages={{}} selectedTicker={null} onSelectStock={() => {}} onBuy={() => {}}
      onRelease={() => {}} onToggleMark={() => {}} />);
    expect(html).toContain('Not computable');
  });
  it('shows the number and no tooltip when the score exists', () => {
    const html = render({});
    expect(html).toMatch(/score-badge[^>]*>71</);
    expect(html).not.toContain('Not computable');
  });
});
