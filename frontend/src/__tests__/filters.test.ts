import { describe, expect, it } from 'vitest';
import { applyFilters, getDefaultFilters } from '../components/FilterSliders.tsx';

// Round 4, item 4: eps_growth_yoy and revenue_growth_yoy are null more often (EDGAR TTM not derivable).
// Missing Data = FAIL for any filter the user switches on; a null never renders as NaN.
const stock = (over: Record<string, unknown>) => ({ symbol: 'X', tracking_status: 'ACTIVE', eps_growth_yoy: 0.1,
  operating_margin: 0.1, ...over });

describe('growth filters with null data', () => {
  it('hides a stock with null EPS growth when the EPS YoY toggle is on', () => {
    const on = { ...getDefaultFilters(), toggle_eps_growth: true };
    expect(applyFilters([stock({ eps_growth_yoy: null }), stock({ symbol: 'Y' })], on).map(s => s.symbol)).toEqual(['Y']);
  });
  it('hides a stock with undefined EPS growth too (key absent)', () => {
    const on = { ...getDefaultFilters(), toggle_eps_growth: true };
    const row = stock({}); delete (row as Record<string, unknown>).eps_growth_yoy;
    expect(applyFilters([row], on)).toEqual([]);
  });
  it('hides a stock with negative EPS growth when the toggle is on, keeps it when off', () => {
    const neg = stock({ eps_growth_yoy: -0.2 });
    expect(applyFilters([neg], { ...getDefaultFilters(), toggle_eps_growth: true })).toEqual([]);
    expect(applyFilters([neg], getDefaultFilters())).toHaveLength(1);
  });
  it('keeps a null-growth stock when no growth filter is on (the value shows as a dash, not a filter result)', () => {
    expect(applyFilters([stock({ eps_growth_yoy: null })], getDefaultFilters())).toHaveLength(1);
  });
  it('still shows a GRACE stock with null growth under an active toggle (GRACE always renders)', () => {
    const on = { ...getDefaultFilters(), toggle_eps_growth: true };
    expect(applyFilters([stock({ eps_growth_yoy: null, tracking_status: 'GRACE' })], on)).toHaveLength(1);
  });
});
// Regression: NICE, NVDA, TCMD (MANUAL, failing the screen) were hidden on load by the default sliders.
describe('MANUAL stocks always render', () => {
  it('shows a MANUAL stock that breaks a default slider, with sliders and toggles active', () => {
    const f = { ...getDefaultFilters(), toggle_eps_growth: true };
    const row = stock({ tracking_status: 'MANUAL', price_to_fcf: 22.7, peg_ratio: 1.14, eps_growth_yoy: null });
    expect(applyFilters([row], f)).toHaveLength(1);
  });
  it('still hides an ACTIVE stock that breaks the same slider', () => {
    expect(applyFilters([stock({ price_to_fcf: 22.7 })], getDefaultFilters())).toEqual([]);
  });
});

describe('a moved slider applies to every status', () => {
  const moved = { ...getDefaultFilters(), est_lt_revenue_growth: 100 };
  it('hides GRACE and MANUAL stocks below a moved slider, keeps those above it', () => {
    const rows = ['GRACE', 'MANUAL'].flatMap(st => [
      stock({ symbol: st + 'LOW', tracking_status: st, est_lt_revenue_growth: 0.2 }),
      stock({ symbol: st + 'HIGH', tracking_status: st, est_lt_revenue_growth: 1.5 })]);
    expect(applyFilters(rows, moved).map(s => s.symbol)).toEqual(['GRACEHIGH', 'MANUALHIGH']);
  });
  it('a moved slider does not drag in the other default sliders for GRACE and MANUAL', () => {
    const row = stock({ tracking_status: 'MANUAL', price_to_fcf: 22.7, est_lt_revenue_growth: 1.5 });
    expect(applyFilters([row], moved)).toHaveLength(1);
  });
});
