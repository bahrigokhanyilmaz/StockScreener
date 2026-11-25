import { describe, expect, it } from 'vitest';
import { asOfText, dataAsOfRows, priceCell, stalenessNote } from '../utils/freshness.ts';
import type { Stock } from '../api.ts';

const mk = (extra: object) => extra as Stock;
// Frozen clock: Sunday 2026-11-22 12:00 UTC (latest session Friday 2026-11-20).
const NOW = Date.parse('2026-11-22T12:00:00Z');

describe('asOfText', () => {
  it('names the date and its age', () => {
    expect(asOfText('2026-11-20', NOW)).toBe('Nov 20 (2d ago)');
    expect(asOfText('2026-11-22', NOW)).toBe('Nov 22 (today)');
  });
  it('says unknown for a missing or invalid date', () => {
    expect(asOfText(null, NOW)).toBe('date unknown');
    expect(asOfText('garbage', NOW)).toBe('date unknown');
  });
});

describe('priceCell', () => {
  it('shows the close with its date in the tooltip', () => {
    expect(priceCell(mk({ price: 42.1, price_as_of: '2026-11-20' }), NOW))
      .toMatchObject({ text: '$42.10', stale: false, tooltip: 'Close as of Nov 20 (2d ago)' });
  });
  it('replaces a cleared stale price with the word stale and the last close date', () => {
    expect(priceCell(mk({ price: null, price_stale: true, price_as_of: '2026-11-12' }), NOW))
      .toMatchObject({ text: 'stale', stale: true });
    expect(priceCell(mk({ price: null, price_stale: true, price_as_of: '2026-11-12' }), NOW).tooltip)
      .toContain('last close Nov 12');
  });
  it('flags a stored price that aged past its limit since the write', () => {
    const stock = mk({ price: 42.1, price_as_of: '2026-11-20',
      data_staleness: [{ element: 'price', as_of: '2026-11-20', age_days: 9, max_days: 4, reason: 'too_old' }] });
    expect(priceCell(stock, NOW)).toMatchObject({ text: '$42.10', stale: true });
  });
});

describe('stalenessNote', () => {
  it('lists the stale elements with age and limit, in words', () => {
    const stock = mk({ data_staleness: [
      { element: 'grades', as_of: '2026-11-10', age_days: 12, max_days: 4, reason: 'too_old' },
      { element: 'targets', as_of: null, age_days: null, max_days: 4, reason: 'missing_as_of' }] });
    expect(stalenessNote(stock)).toBe('Stale: analyst grades 12d old (limit 4d); analyst targets no date');
  });
  it('is empty when nothing is stale', () => {
    expect(stalenessNote(mk({ data_staleness: [] }))).toBe('');
    expect(stalenessNote(mk({}))).toBe('');
  });
});

describe('dataAsOfRows', () => {
  const stock = mk({ price_as_of: '2026-11-20', period_end: '2026-09-30', fmp_ratios_as_of: '2026-11-20',
    estimates_as_of: '2026-11-20', grades_as_of: '2026-11-20', targets_as_of: '2026-11-20',
    pe_industry_as_of: '2026-11-20', fmp_profile_as_of: '2026-11-20',
    guidance_signal: { event_date: '2026-11-05' }, hhi_as_of: '2026-11-21',
    stale_elements: [{ element: 'targets', as_of: '2026-11-10', age_days: 12, max_days: 4, reason: 'too_old' }] });
  it('has one row per element with its as-of text', () => {
    const rows = dataAsOfRows(stock, NOW);
    expect(rows.map(r => r.label)).toEqual(['Price', 'Financials (SEC)', 'Ratios (FMP)', 'Company profile / shares',
      'Analyst estimates', 'Analyst grades', 'Analyst price targets', 'Industry P/E median', 'Guidance', 'Industry HHI', 'Fundamental score']);
    expect(rows[1].text).toBe('quarter ended Sep 30 (53d ago)');
    expect(rows[8].text).toBe('earnings Nov 5 (17d ago)');
  });
  it('shows the run that computed the fundamental score, with no stale mark (it is never carried)', () => {
    const row = dataAsOfRows(mk({ fundamental_score: 61, fundamental_score_as_of: '2026-11-20' }), NOW)
      .find(r => r.label === 'Fundamental score');
    expect(row).toEqual({ label: 'Fundamental score', text: 'Nov 20 (2d ago)', stale: false });
  });
  it('says "not computable today" when there is no fundamental score', () => {
    const row = dataAsOfRows(mk({ fundamental_score: null }), NOW).find(r => r.label === 'Fundamental score');
    expect(row).toEqual({ label: 'Fundamental score', text: 'not computable today', stale: false });
  });
  it('marks the element the pipeline cleared as stale', () => {
    const rows = dataAsOfRows(stock, NOW);
    expect(rows.find(r => r.label === 'Analyst price targets')?.stale).toBe(true);
    expect(rows.find(r => r.label === 'Price')?.stale).toBe(false);
  });
  it('shows no date for an element that has none', () => {
    expect(dataAsOfRows(mk({}), NOW).find(r => r.label === 'Guidance')?.text).toBe('none in the last 30 days');
  });
});
