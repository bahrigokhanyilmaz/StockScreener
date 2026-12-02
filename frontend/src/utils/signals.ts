import type { GuidanceSignal, NewsArticle, NewsPriceDivergence, Stock } from '../api.ts';

function shortDate(iso: string): string {
  const [y, m, day] = iso.split('-').map(Number);
  return new Date(Date.UTC(y, m - 1, day)).toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' });
}
function signedPct(x: number): string {
  return `${x >= 0 ? '+' : '−'}${Math.abs(x * 100).toFixed(1)}%`;
}
/** Tooltip/banner text for the warning: when the price fell, while the news published then was positive, and the change since. */
export function divergenceMessage(d: NewsPriceDivergence): string {
  const drop = (Math.abs(d.return_3d) * 100).toFixed(1);
  const when = d.drop_start ? `${shortDate(d.drop_start)}–${shortDate(d.trigger_date)}` : `in 3 days to ${shortDate(d.trigger_date)}`;
  const news = d.news_count != null ? ` (${d.news_count} article${d.news_count === 1 ? '' : 's'} from those days)` : '';
  const since = d.return_since != null ? `; ${signedPct(d.return_since)} since` : '';
  return `Price fell ${drop}% ${when} while the news published then was positive${news}${since}: check why`;
}

export function isNegativeGuidance(g: GuidanceSignal | null | undefined): boolean {
  return g?.verdict === 'negative';
}

function words(value: string): string {
  return value.replace(/_/g, ' ');
}

/** One line per component that the text actually stated (plus the pull-forward flag when true). */
export function guidanceLines(g: GuidanceSignal): { label: string; value: string; bad: boolean }[] {
  const rows: { label: string; value: string; bad: boolean }[] = [
    { label: 'Guidance vs prior', value: g.guidance_vs_prior, bad: g.guidance_vs_prior === 'lowered' },
    { label: 'Guidance vs consensus', value: g.guidance_vs_consensus, bad: g.guidance_vs_consensus === 'below' },
    { label: 'Margin outlook', value: g.margin_outlook, bad: g.margin_outlook === 'down' },
    { label: 'Demand outlook', value: g.demand_outlook, bad: g.demand_outlook === 'down' },
  ];
  const lines = rows.map(r => ({ ...r, value: words(r.value) }));
  lines.push({
    label: 'Pull-forward / one-time',
    value: g.one_time_or_pull_forward_flag ? 'yes' : 'not stated',
    bad: g.one_time_or_pull_forward_flag,
  });
  return lines;
}

/** Compact table tooltip: the components that count against the stock. */
export function guidanceTooltip(g: GuidanceSignal): string {
  const bad = guidanceLines(g).filter(l => l.bad).map(l => `${l.label}: ${l.value}`);
  const head = `Earnings guidance ${g.event_date}: ${g.verdict}`;
  return bad.length ? `${head}\n${bad.join('\n')}` : head;
}

/** Whole days between an ISO date (YYYY-MM-DD) and today, never negative. */
export function daysSince(isoDate: string, now: number = Date.now()): number {
  const ms = new Date(`${isoDate}T00:00:00Z`).getTime();
  return Number.isNaN(ms) ? 0 : Math.max(0, Math.floor((now - ms) / 86400000));
}

/** Stored articles flagged scored=false (or, for legacy items, relevant=false) did not count toward sentiment. */
export function isArticleScored(a: NewsArticle): boolean {
  if (a.scored !== undefined) return a.scored;
  return a.relevant !== false;
}

export type SignalSlot =
  | { key: 'div'; label: 'DIV'; tier: string; tooltip: string }
  | { key: 'guidance'; label: 'G▼'; tooltip: string }
  | null;

/** Fixed-order slots for the table's Signals column: [divergence, guidance]. A missing signal is null so its width stays reserved. */
export function buildSignalSlots(
  stock: Pick<Stock, 'news_price_divergence' | 'guidance_signal'>,
): [SignalSlot, SignalSlot] {
  const d = stock.news_price_divergence;
  const g = stock.guidance_signal;
  return [
    d ? { key: 'div', label: 'DIV', tier: d.tier, tooltip: divergenceMessage(d) } : null,
    g && isNegativeGuidance(g) ? { key: 'guidance', label: 'G▼', tooltip: guidanceTooltip(g) } : null,
  ];
}

export type AnalystSignal = { key: 'downgrade' | 'target_cut' | 'eps_cut'; label: 'A▼' | 'T▼' | 'E▼'; tooltip: string };
const ANALYST_WINDOW_DAYS = 30;
const TARGET_CUT_PCT = -10;
const EPS_CUT_PCT = -3;
function within(date: string, now: number): boolean {
  return daysSince(date, now) <= ANALYST_WINDOW_DAYS;
}
/**
 * Analyst signals, using the same windows and thresholds as the Step 7 score adjustment:
 * a downgrade or a target cut (pct <= -10) in the last 30 days, and an FY1 EPS revision
 * of -3% or lower (the lower of the 7-day and 30-day revision).
 */
export function buildAnalystSignals(
  stock: Pick<Stock, 'analyst_actions' | 'analyst_target_changes' | 'eps_revision'>,
  now: number = Date.now(),
): AnalystSignal[] {
  const out: AnalystSignal[] = [];
  const downs = (stock.analyst_actions ?? []).filter(a => a.action === 'downgrade' && within(a.date, now));
  if (downs.length) {
    out.push({
      key: 'downgrade', label: 'A▼',
      tooltip: downs.map(a => `${a.firm}: ${a.from ?? '?'} → ${a.to ?? '?'} (${a.date})`).join('\n'),
    });
  }
  const cuts = (stock.analyst_target_changes ?? []).filter(c => c.pct <= TARGET_CUT_PCT && within(c.date, now));
  if (cuts.length) {
    out.push({
      key: 'target_cut', label: 'T▼',
      tooltip: cuts.map(c => `${c.firm}: $${c.from_target} → $${c.to_target} (${c.pct.toFixed(1)}%, ${c.date})`).join('\n'),
    });
  }
  const rev = stock.eps_revision;
  const known = [rev?.fy1_7d, rev?.fy1_30d].filter((v): v is number => typeof v === 'number');
  if (known.length && Math.min(...known) <= EPS_CUT_PCT) {
    out.push({
      key: 'eps_cut', label: 'E▼',
      tooltip: `FY1 EPS estimate revised ${Math.min(...known).toFixed(2)}% (lower of 7-day and 30-day)`,
    });
  }
  return out;
}
export function activeSignalCount(
  stock: Pick<Stock, 'news_price_divergence' | 'guidance_signal' | 'analyst_actions' | 'analyst_target_changes' | 'eps_revision'>,
  now: number = Date.now(),
): number {
  return buildSignalSlots(stock).filter(Boolean).length + buildAnalystSignals(stock, now).length;
}
