import type { Stock } from '../api.ts';

export interface TargetCell { text: string; thin: boolean; tooltip: string }

/** Thin coverage: one firm behind the target, or any estimate-derived field left empty for want of 2 analysts. */
export function isThinTarget(stock: Pick<Stock, 'analyst_target_count' | 'estimate_thin'>): boolean {
  return stock.analyst_target_count === 1 || (stock.estimate_thin?.length ?? 0) > 0;
}

/** "$77.50 (2)": target value and the number of firms behind it. */
export function targetCell(
  stock: Pick<Stock, 'analyst_target_price' | 'analyst_target_count' | 'estimate_thin' | 'valuation_as_of'>,
): TargetCell {
  const price = stock.analyst_target_price;
  if (price == null) return { text: '—', thin: false, tooltip: 'No analyst price target in the last 90 days' };
  const count = stock.analyst_target_count;
  const thin = isThinTarget(stock);
  const parts = [`Mean of each firm's newest target in the last 90 days (${count ?? '?'} firm${count === 1 ? '' : 's'})`];
  if (stock.valuation_as_of) parts.push(`Upside computed on the ${stock.valuation_as_of} close`);
  if (stock.estimate_thin?.length) parts.push(`Thin estimates left empty: ${stock.estimate_thin.join(', ')}`);
  return { text: `$${price.toFixed(2)}${count != null ? ` (${count})` : ''}`, thin, tooltip: parts.join('\n') };
}

export function priceBasisLine(stock: Pick<Stock, 'valuation_price' | 'valuation_as_of'>): string {
  if (stock.valuation_price == null) return 'Valuation price not recomputed (legacy basis)';
  return `Valuation price $${stock.valuation_price.toFixed(2)} as of ${stock.valuation_as_of ?? 'unknown date'}`;
}

/** Where a growth figure comes from: EDGAR TTM by default, FMP fiscal year only as a dated fallback. */
export function growthBasisLabel(
  stock: Pick<Stock, 'eps_growth_basis' | 'revenue_growth_basis'>,
  kind: 'eps' | 'revenue',
): string {
  const basis = kind === 'eps' ? stock.eps_growth_basis : stock.revenue_growth_basis;
  if (basis && basis.startsWith('fy:')) return `FY ending ${basis.slice(3)} (FMP)`;
  return 'TTM (SEC filings)';
}

function signed(v: number): string {
  return `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`;
}

/** One row per stated revision (null values are not shown). Values are percent. */
export function epsRevisionLines(stock: Pick<Stock, 'eps_revision'>): { label: string; value: string; base: string | null }[] {
  const r = stock.eps_revision;
  if (!r) return [];
  const rows: [string, number | null, string | null][] = [
    ['FY1 EPS, 7 days', r.fy1_7d, r.base_7d_date],
    ['FY2 EPS, 7 days', r.fy2_7d, r.base_7d_date],
    ['FY1 EPS, 30 days', r.fy1_30d, r.base_30d_date],
    ['FY2 EPS, 30 days', r.fy2_30d, r.base_30d_date],
  ];
  return rows.filter(([, v]) => v != null).map(([label, v, base]) => ({ label, value: signed(v as number), base }));
}

export function noRatingNote(stock: Pick<Stock, 'analyst_recommendation'>): string | null {
  return stock.analyst_recommendation == null ? 'No analyst rating in the last 12 months' : null;
}
