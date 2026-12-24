import { describe, expect, it } from 'vitest';
import { statusPillTitle, failedFilterLine } from '../utils/failedFilters.ts';
import type { Stock } from '../api.ts';

const stock = (over: Record<string, unknown>) =>
  ({ symbol: 'X', tracking_status: 'GRACE', passes_screen: false, grace_days_left: 12, ...over }) as unknown as Stock;

describe('status pill tooltip', () => {
  it('lists each failing metric with its value and rule for a GRACE stock', () => {
    const t = statusPillTitle(stock({ peg_ratio: 1.14, quick_ratio: null, failed_filters: ['peg_ratio', 'quick_ratio'] }));
    expect(t).toContain('12 day(s) until removed');
    expect(t).toContain('PEG 1.14: must be 1.0 or less');
    expect(t).toContain('Quick ratio missing: must be at least 1.0');
  });
  it('compares P/E with the industry median', () => {
    expect(failedFilterLine('pe_ratio', stock({ pe_ratio: 30.1, pe_industry_median: 22 })))
      .toBe('P/E 30.10: must be positive and under the industry median 22.00');
  });
  it('names a stale input', () => {
    expect(failedFilterLine('stale:fmp_ratios', stock({}))).toBe('Stale FMP ratios: too old to screen on');
  });
  it('says so when a failing stock has no recorded metric yet', () => {
    expect(statusPillTitle(stock({ failed_filters: null }))).toContain('no failing metric is recorded yet');
  });
  it('lists failures for a MANUAL stock that fails, nothing for one that passes', () => {
    expect(statusPillTitle(stock({ tracking_status: 'MANUAL', failed_filters: ['price_to_fcf'], price_to_fcf: 22.7 })))
      .toContain('P/FCF 22.70: must be 20 or less');
    expect(statusPillTitle(stock({ tracking_status: 'MANUAL', passes_screen: true }))).toBe('');
  });
  it('keeps the plain tooltip for ACTIVE stocks', () => {
    expect(statusPillTitle(stock({ tracking_status: 'ACTIVE', passes_screen: true, grace_days_left: null }))).toBe('');
  });
});
