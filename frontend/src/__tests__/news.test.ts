import { describe, expect, it } from 'vitest';
import { NEWS_MAX_AGE_DAYS, articleAgeDays, articleAgeLabel, isArticleStale, newsAsOfLabel, parseArticleTime } from '../utils/news.ts';

// Frozen: Sunday 2026-11-22 12:00 UTC
const NOW = Date.UTC(2026, 10, 22, 12, 0, 0);
const ago = (days: number) => new Date(NOW - days * 86_400_000).toISOString().replace('T', ' ').slice(0, 19);

describe('article age', () => {
  it('window matches the backend (14 days)', () => {
    expect(NEWS_MAX_AGE_DAYS).toBe(14);
  });
  it('parses pipeline timestamps as UTC and epoch values', () => {
    expect(parseArticleTime('2026-11-20 10:00:00')).toBe(Date.UTC(2026, 10, 20, 10));
    expect(parseArticleTime(Date.UTC(2026, 10, 20, 10))).toBe(Date.UTC(2026, 10, 20, 10));
    expect(parseArticleTime(1795168800)).toBe(1795168800 * 1000);
  });
  it('treats missing, zero and garbage as undated', () => {
    for (const v of [null, undefined, '', 0, 'garbage']) expect(parseArticleTime(v as never)).toBeNull();
    expect(articleAgeLabel(0, NOW)).toBe('undated');
    expect(isArticleStale(0, NOW)).toBe(true);
  });
  it('labels hours, days with the date, and flags articles beyond the window', () => {
    expect(articleAgeLabel(ago(0.2), NOW)).toMatch(/^4h ago \(Nov 22\)$/);
    expect(articleAgeLabel(ago(3), NOW)).toBe('3d ago (Nov 19)');
    expect(articleAgeLabel(ago(20), NOW)).toBe('20d ago (Nov 2) · older than 14d');
    expect(articleAgeDays(ago(2), NOW)).toBeCloseTo(2, 5);
    expect(isArticleStale(ago(14), NOW)).toBe(false);
    expect(isArticleStale(ago(14.5), NOW)).toBe(true);
  });
});

describe('newsAsOfLabel', () => {
  it('says neutral when no fresh article was scored', () => {
    expect(newsAsOfLabel({ sentiment_scored_count: 0, sentiment_as_of: '2026-11-20', sentiment_newest_article_at: null }, NOW))
      .toBe('no fresh news (14d window): neutral');
  });
  it('shows the newest scored article age and the as-of date', () => {
    expect(newsAsOfLabel({ sentiment_scored_count: 3, sentiment_as_of: '2026-11-22', sentiment_newest_article_at: ago(2) }, NOW))
      .toBe('newest scored article 2d ago, as of 2026-11-22');
  });
  it('flags rows written before as-of dates existed', () => {
    expect(newsAsOfLabel({ sentiment_scored_count: 2 }, NOW)).toBe('news as-of unknown');
  });
});
