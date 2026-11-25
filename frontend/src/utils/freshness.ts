import type { Stock, StaleElement } from '../api.ts';

const DAY_MS = 86_400_000;

/** Words for the element names in freshness.py ELEMENTS (lambdas/shared/freshness.py). */
export const ELEMENT_LABELS: Record<string, string> = {
  price: 'price',
  edgar: 'SEC financials',
  fmp_ratios: 'FMP ratios',
  fmp_profile: 'company profile / shares',
  estimates: 'analyst estimates',
  growth_fy: 'FMP annual growth',
  grades: 'analyst grades',
  targets: 'analyst targets',
  industry_pe: 'industry P/E median',
  guidance: 'guidance',
  hhi: 'industry HHI',
};

function dayMs(value: string | null | undefined): number | null {
  if (!value || !/^\d{4}-\d{2}-\d{2}/.test(value)) return null;
  const ms = Date.parse(value.slice(0, 10) + 'T00:00:00Z');
  return Number.isNaN(ms) ? null : ms;
}

function shortDate(ms: number): string {
  return new Date(ms).toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' });
}

function ageDays(value: string | null | undefined, nowMs: number): number | null {
  const ms = dayMs(value);
  if (ms === null) return null;
  const today = Date.parse(new Date(nowMs).toISOString().slice(0, 10) + 'T00:00:00Z');
  return Math.round((today - ms) / DAY_MS);
}

/** "Nov 20 (2d ago)", "Nov 22 (today)", or "date unknown". */
export function asOfText(value: string | null | undefined, nowMs: number): string {
  const ms = dayMs(value);
  const age = ageDays(value, nowMs);
  if (ms === null || age === null) return 'date unknown';
  return `${shortDate(ms)} (${age <= 0 ? 'today' : `${age}d ago`})`;
}

function staleList(stock: Pick<Stock, 'data_staleness' | 'stale_elements'>): StaleElement[] {
  return [...(stock.stale_elements ?? []), ...(stock.data_staleness ?? [])];
}

export interface PriceCell { text: string; stale: boolean; tooltip: string }

/** The price column: the close with its date, or "stale" once the price is older than its limit. */
export function priceCell(stock: Pick<Stock, 'price' | 'price_as_of' | 'price_stale' | 'data_staleness' | 'stale_elements'>,
  nowMs: number): PriceCell {
  if (stock.price == null) {
    if (stock.price_stale) {
      return { text: 'stale', stale: true,
        tooltip: `No current price: last close ${shortDate(dayMs(stock.price_as_of) ?? 0)} is older than the limit` };
    }
    return { text: '—', stale: false, tooltip: 'No price' };
  }
  const stale = staleList(stock).some(r => r.element === 'price');
  const when = asOfText(stock.price_as_of, nowMs);
  return { text: `$${stock.price.toFixed(2)}`, stale,
    tooltip: stale ? `Stale: close as of ${when}` : `Close as of ${when}` };
}

/** "Stale: analyst grades 12d old (limit 4d); analyst targets no date", or "" when nothing is stale. */
export function stalenessNote(stock: Pick<Stock, 'data_staleness' | 'stale_elements'>): string {
  const rows = staleList(stock).filter(r => r.element !== 'price');
  if (!rows.length) return '';
  const seen = new Set<string>();
  const parts: string[] = [];
  for (const r of rows) {
    if (seen.has(r.element)) continue;
    seen.add(r.element);
    const label = ELEMENT_LABELS[r.element] ?? r.element;
    parts.push(r.reason === 'missing_as_of' || r.age_days == null
      ? `${label} no date` : `${label} ${r.age_days}d old (limit ${r.max_days}d)`);
  }
  return `Stale: ${parts.join('; ')}`;
}

export interface AsOfRow { label: string; text: string; stale: boolean }

/** One row per data element: its as-of date and whether it is stale (cleared by the pipeline or aged since). */
export function dataAsOfRows(stock: Stock, nowMs: number): AsOfRow[] {
  const stale = new Set(staleList(stock).map(r => r.element));
  const row = (label: string, element: string, text: string): AsOfRow => ({ label, text, stale: stale.has(element) });
  const quarter = stock.period_end ? `quarter ended ${asOfText(stock.period_end, nowMs)}` : 'date unknown';
  const guidanceDate = stock.guidance_signal?.event_date;
  return [
    row('Price', 'price', asOfText(stock.price_as_of, nowMs)),
    row('Financials (SEC)', 'edgar', quarter),
    row('Ratios (FMP)', 'fmp_ratios', asOfText(stock.fmp_ratios_as_of, nowMs)),
    row('Company profile / shares', 'fmp_profile', asOfText(stock.fmp_profile_as_of, nowMs)),
    row('Analyst estimates', 'estimates', asOfText(stock.estimates_as_of, nowMs)),
    row('Analyst grades', 'grades', asOfText(stock.grades_as_of, nowMs)),
    row('Analyst price targets', 'targets', asOfText(stock.targets_as_of, nowMs)),
    row('Industry P/E median', 'industry_pe', asOfText(stock.pe_industry_as_of, nowMs)),
    row('Guidance', 'guidance', guidanceDate ? `earnings ${asOfText(guidanceDate, nowMs)}` : 'none in the last 30 days'),
    row('Industry HHI', 'hhi', asOfText(stock.hhi_as_of, nowMs)),
    // Recomputed every run, never carried: the date shows the run that computed it (no STALE mark)
    row('Fundamental score', 'fundamental_score', stock.fundamental_score == null ? 'not computable today' : asOfText(stock.fundamental_score_as_of, nowMs)),
  ];
}
