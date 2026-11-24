import type { Stock } from '../api.ts';

/** Scoring window in days. Must equal NEWS_MAX_AGE_DAYS in lambdas/shared/news_text.py. */
export const NEWS_MAX_AGE_DAYS = 14;
const DAY_MS = 86_400_000;

/** Epoch ms of an article timestamp ("YYYY-MM-DD HH:MM:SS" is UTC, as the pipeline stores it), or null when undated. */
export function parseArticleTime(value: number | string | null | undefined): number | null {
  if (value === null || value === undefined || value === '' || value === 0) return null;
  if (typeof value === 'number') {
    if (!Number.isFinite(value) || value <= 0) return null;
    return value > 1e12 ? value : value * 1000;
  }
  const text = value.trim();
  if (!text) return null;
  const iso = /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(text) ? text.replace(' ', 'T') + 'Z' : text;
  const ms = new Date(iso).getTime();
  return Number.isNaN(ms) ? null : ms;
}

/** Age in days at `nowMs`, or null when undated. */
export function articleAgeDays(value: number | string | null | undefined, nowMs: number): number | null {
  const ms = parseArticleTime(value);
  return ms === null ? null : (nowMs - ms) / DAY_MS;
}

/** "undated", "5h ago", "3d ago (Nov 19)", with "stale" appended beyond the window. */
export function articleAgeLabel(value: number | string | null | undefined, nowMs: number): string {
  const age = articleAgeDays(value, nowMs);
  const ms = parseArticleTime(value);
  if (age === null || ms === null) return 'undated';
  if (age < 1 / 24) return 'just now';
  const when = new Date(ms).toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' });
  if (age < 1) return `${Math.floor(age * 24)}h ago (${when})`;
  const label = `${Math.floor(age)}d ago (${when})`;
  return age > NEWS_MAX_AGE_DAYS ? `${label} · older than ${NEWS_MAX_AGE_DAYS}d` : label;
}

export function isArticleStale(value: number | string | null | undefined, nowMs: number): boolean {
  const age = articleAgeDays(value, nowMs);
  return age === null || age > NEWS_MAX_AGE_DAYS;
}

export const NO_FRESH_NEWS_TEXT =
  `No articles from the last ${NEWS_MAX_AGE_DAYS} days. Sentiment is neutral (0) with no confidence.`;

/** One line for the sentiment card: how old the newest scored article is, or that none is fresh. */
export function newsAsOfLabel(stock: Pick<Stock, 'sentiment_scored_count' | 'sentiment_newest_article_at' | 'sentiment_as_of'>,
  nowMs: number): string | undefined {
  if (stock.sentiment_as_of == null && stock.sentiment_newest_article_at == null) return 'news as-of unknown';
  if (!stock.sentiment_scored_count) return `no fresh news (${NEWS_MAX_AGE_DAYS}d window): neutral`;
  const newest = articleAgeDays(stock.sentiment_newest_article_at, nowMs);
  if (newest === null) return `news as of ${stock.sentiment_as_of}`;
  return `newest scored article ${newest < 1 ? 'today' : `${Math.floor(newest)}d ago`}, as of ${stock.sentiment_as_of}`;
}
