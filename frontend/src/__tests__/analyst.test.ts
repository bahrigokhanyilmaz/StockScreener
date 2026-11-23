import { describe, expect, it } from 'vitest';
import { renderToString } from 'react-dom/server';
import { createElement } from 'react';
import SignalsCell from '../components/SignalsCell.tsx';
import { activeSignalCount, buildAnalystSignals } from '../utils/signals.ts';
import { epsRevisionLines, growthBasisLabel, isThinTarget, noRatingNote, priceBasisLine, targetCell } from '../utils/analyst.ts';
import type { Stock } from '../api.ts';

const mk = (extra: object) => extra as Stock;
const NOW = Date.parse('2026-11-20T12:00:00Z');

describe('targetCell', () => {
  it('shows value and firm count', () => {
    expect(targetCell(mk({ analyst_target_price: 77.5, analyst_target_count: 2, valuation_as_of: '2026-11-19' })))
      .toMatchObject({ text: '$77.50 (2)', thin: false });
  });
  it('marks one firm and a non-empty estimate_thin as thin', () => {
    expect(isThinTarget(mk({ analyst_target_price: 80, analyst_target_count: 1 }))).toBe(true);
    expect(isThinTarget(mk({ analyst_target_price: 80, analyst_target_count: 3, estimate_thin: ['forward_pe'] }))).toBe(true);
    expect(isThinTarget(mk({ analyst_target_price: 80, analyst_target_count: 3, estimate_thin: [] }))).toBe(false);
  });
  it('shows a dash with no target and puts valuation_as_of in the tooltip', () => {
    expect(targetCell(mk({ analyst_target_price: null })).text).toBe('—');
    expect(targetCell(mk({ analyst_target_price: 77.5, analyst_target_count: 2, valuation_as_of: '2026-11-19' })).tooltip)
      .toContain('2026-11-19');
  });
});

describe('buildAnalystSignals', () => {
  const down = { firm: 'Baird', from: 'Outperform', to: 'Neutral', action: 'downgrade', date: '2026-11-06' };
  it('flags a downgrade inside 30 days, ignores older and non-downgrade actions', () => {
    expect(buildAnalystSignals(mk({ analyst_actions: [down] }), NOW).map(s => s.key)).toEqual(['downgrade']);
    expect(buildAnalystSignals(mk({ analyst_actions: [{ ...down, date: '2026-10-01' }] }), NOW)).toEqual([]);
    expect(buildAnalystSignals(mk({ analyst_actions: [{ ...down, action: 'upgrade' }] }), NOW)).toEqual([]);
  });
  it('flags a target cut of 10% or more within 30 days (pct is in percent)', () => {
    const cut = { firm: 'JPM', from_target: 100, to_target: 90, pct: -10, date: '2026-11-10' };
    expect(buildAnalystSignals(mk({ analyst_target_changes: [cut] }), NOW).map(s => s.key)).toEqual(['target_cut']);
    expect(buildAnalystSignals(mk({ analyst_target_changes: [{ ...cut, pct: -9.9 }] }), NOW)).toEqual([]);
  });
  it('flags an EPS revision cut when the lower of 7d/30d is <= -3 percent', () => {
    expect(buildAnalystSignals(mk({ eps_revision: { fy1_7d: -1.96, fy1_30d: null } }), NOW)).toEqual([]);
    expect(buildAnalystSignals(mk({ eps_revision: { fy1_7d: -1, fy1_30d: -4 } }), NOW).map(s => s.key)).toEqual(['eps_cut']);
  });
  it('counts analyst signals in activeSignalCount and renders them after the existing badges', () => {
    const s = mk({ analyst_actions: [down], eps_revision: { fy1_7d: -6, fy1_30d: null } });
    expect(activeSignalCount(s, NOW)).toBe(2);
    const html = renderToString(createElement(SignalsCell, { stock: s, now: NOW }));
    expect(html).toContain('analyst-marker');
    expect(html.indexOf('A▼')).toBeLessThan(html.indexOf('E▼'));
  });
});

describe('detail formatters', () => {
  it('states the price basis with its date', () => {
    expect(priceBasisLine(mk({ valuation_price: 44.35, valuation_as_of: '2026-11-19' })))
      .toBe('Valuation price $44.35 as of 2026-11-19');
    expect(priceBasisLine(mk({}))).toBe('Valuation price not recomputed (legacy basis)');
  });
  it('labels the growth basis TTM or FY with the period date', () => {
    expect(growthBasisLabel(mk({ eps_growth_basis: 'ttm_edgar' }), 'eps')).toBe('TTM (SEC filings)');
    expect(growthBasisLabel(mk({ revenue_growth_basis: 'fy:2025-12-31' }), 'revenue')).toBe('FY ending 2025-12-31 (FMP)');
    expect(growthBasisLabel(mk({}), 'eps')).toBe('TTM (SEC filings)');
  });
  it('lists EPS revisions only for stated values', () => {
    expect(epsRevisionLines(mk({}))).toEqual([]);
    expect(epsRevisionLines(mk({ eps_revision: { fy1_7d: -1.96, fy2_7d: null, fy1_30d: 3.2, fy2_30d: 1, base_7d_date: '2026-11-10', base_30d_date: '2026-10-20' } })))
      .toEqual([
        { label: 'FY1 EPS, 7 days', value: '-1.96%', base: '2026-11-10' },
        { label: 'FY1 EPS, 30 days', value: '+3.20%', base: '2026-10-20' },
        { label: 'FY2 EPS, 30 days', value: '+1.00%', base: '2026-10-20' },
      ]);
  });
  it('explains a missing rating', () => {
    expect(noRatingNote(mk({ analyst_recommendation: null }))).toBe('No analyst rating in the last 12 months');
    expect(noRatingNote(mk({ analyst_recommendation: 2 }))).toBeNull();
  });
});
