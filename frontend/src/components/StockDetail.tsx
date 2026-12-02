import { useState, useEffect } from 'react';
import { getStockDetail, getStockHistory, getStockNews, getStockPrices } from '../api.ts';
import type { Stock, ScoreHistoryPoint, NewsArticle, PriceBar, GuidanceSignal } from '../api.ts';
import { calculateTrend } from '../utils/trends.ts';
import type { TrendData } from '../utils/trends.ts';
import { scoreColor } from '../utils/history.ts';
import ScoreHistoryChart from './ScoreHistoryChart.tsx';
import { epsRevisionLines, growthBasisLabel, noRatingNote, priceBasisLine } from '../utils/analyst.ts';
import { dataAsOfRows, stalenessNote } from '../utils/freshness.ts';
import { daysSince, divergenceMessage, guidanceLines, isArticleScored, isNegativeGuidance } from '../utils/signals.ts';
import { NO_FRESH_NEWS_TEXT, articleAgeLabel, newsAsOfLabel, parseArticleTime } from '../utils/news.ts';
import MetricsGuide from './MetricsGuide.tsx';
import { NOT_COMPUTABLE_TEXT } from '../utils/score.ts';

/**
 * StockDetail Component
 *
 * Two-tab detail panel when a stock row is clicked:
 *
 * Tab 1 — Overview:
 *   - Company description (real business summary)
 *   - Three score cards (investability, fundamental, sentiment)
 *   - Recent news articles (expandable, fetched live)
 *   - Risk flags if any
 *
 * Tab 2 — Metrics Guide:
 *   - Industry average comparison for this stock
 *   - Definitions of all monitored metrics
 *   - Interpretation of movement in either direction
 */

interface Props {
  ticker: string;
  onClose: () => void;
}

export default function StockDetail({ ticker, onClose }: Props) {
  const [stock, setStock] = useState<Stock | null>(null);
  const [history, setHistory] = useState<ScoreHistoryPoint[]>([]);
  const [news, setNews] = useState<NewsArticle[]>([]);
  const [priceBars, setPriceBars] = useState<PriceBar[]>([]);
  const [trend, setTrend] = useState<TrendData | null>(null);
  const [loading, setLoading] = useState(true);
  const [newsExpanded, setNewsExpanded] = useState(true);
  const nowMs = Date.now();
  const [activeTab, setActiveTab] = useState<'overview' | 'metrics'>('overview');

  useEffect(() => {
    async function load() {
      setLoading(true);
      setNewsExpanded(true);
      setActiveTab('overview');
      try {
        const [detailData, historyData, newsData, priceData] = await Promise.all([
          getStockDetail(ticker),
          getStockHistory(ticker),
          getStockNews(ticker),
          getStockPrices(ticker),
        ]);
        setStock(detailData.stock);
        setHistory(historyData.history);
        // Order news newest-first by publication date. Articles without a
        // published_at fall to the bottom.
        const sortedNews = [...(newsData.articles || [])].sort((a, b) => {
          const ta = parseArticleTime(a.published_at) ?? 0;
          const tb = parseArticleTime(b.published_at) ?? 0;
          return tb - ta;
        });
        setNews(sortedNews);
        setPriceBars(priceData.bars || []);
        setTrend(calculateTrend(priceData.bars || []));
      } catch (err) {
        console.error('Failed to load stock detail:', err);
      } finally {
        setLoading(false);
      }
    }
    load();
  }, [ticker]);

  if (loading) return <div className="detail-loading">Loading {ticker}...</div>;
  if (!stock) return <div className="detail-error">Stock not found</div>;

  return (
    <div className="stock-detail">
      {/* Header */}
      <div className="detail-header">
        <div className="detail-header-left">
          {stock.logo && <img src={stock.logo} alt={stock.symbol} className="company-logo" />}
          <div>
            <h2>{stock.symbol}</h2>
            <p className="company-name">{stock.company_name}</p>
            <p className="sector-info">{stock.sector}{stock.industry ? ` / ${stock.industry}` : ''}</p>
            {stock.weburl && (
              <a href={stock.weburl} target="_blank" rel="noopener noreferrer" className="company-link">
                {stock.weburl.replace(/^https?:\/\/(www\.)?/, '').replace(/\/$/, '')}
              </a>
            )}
          </div>
        </div>
        <button className="close-btn" onClick={onClose}>Close</button>
      </div>

      {/* Tabs */}
      <div className="detail-tabs">
        <button
          className={`detail-tab ${activeTab === 'overview' ? 'active' : ''}`}
          onClick={() => setActiveTab('overview')}
        >
          Overview
        </button>
        <button
          className={`detail-tab ${activeTab === 'metrics' ? 'active' : ''}`}
          onClick={() => setActiveTab('metrics')}
        >
          Metrics Guide
        </button>
      </div>

      {/* Tab Content */}
      {activeTab === 'overview' ? (
        <div className="tab-content">
          {/* Company Description / Business Model */}
          {stock.company_description && (
            <div className="company-profile">
              <h4>Company Profile</h4>
              <p className="company-description">{stock.company_description}</p>
            </div>
          )}

          {/* Score Cards */}
          <div className="score-section">
            <ScoreCard label="Investability" value={stock.investability_score} max={100} color={scoreColor(stock.investability_score)}
              caption={stock.investability_score == null ? NOT_COMPUTABLE_TEXT : undefined} />
            <ScoreCard label="Fundamental" value={stock.fundamental_score} max={100} color="#3b82f6"
              caption={stock.fundamental_score == null ? 'n/a: an input of the screen is missing or stale today' : undefined} />
            <ScoreCard label="Sentiment" value={stock.sentiment_score !== null ? stock.sentiment_score * 100 : null} max={100} min={-100} color={sentimentColor(stock.sentiment_score)}
              caption={sentimentCaption(stock)} />
          </div>

          {/* Price Sparkline */}
          {priceBars.length > 1 && trend && (
            <div className="sparkline-section">
              <div className="sparkline-header">
                <span className="sparkline-label">30-Day Price</span>
                <span className="sparkline-stats">
                  <span style={{ color: trend.changePercent >= 0 ? '#4ade80' : '#f87171' }}>
                    {trend.changePercent >= 0 ? '↑' : '↓'} {(Math.abs(trend.changePercent) * 100).toFixed(1)}%
                  </span>
                  <span className="sparkline-days">{priceBars.length}d</span>
                </span>
              </div>
              <div className="sparkline-chart">
                <Sparkline closes={trend.closes} isFalling={trend.isFalling} />
              </div>
              {trend.isFalling && (
                <div className="falling-warning">
                  ⚠ Sustained decline detected ({trend.consecutiveDownDays} consecutive down days
                  {trend.change10d <= -0.15 ? `, ${(trend.change10d * 100).toFixed(1)}% in 10d` : ''})
                </div>
              )}
              {trend.isStabilizing && (
                <div className="stabilizing-notice">
                  ◆ Decline appears to be stabilizing — flat/up for {trend.consecutiveUpDays} day{trend.consecutiveUpDays > 1 ? 's' : ''} after a significant drop
                </div>
              )}
              {trend.isRecovering && (
                <div className="recovering-notice">
                  ▲ Recovery underway — {trend.consecutiveUpDays} consecutive up days following a decline
                </div>
              )}
            </div>
          )}

          {stock.news_price_divergence && (
            <div className={`divergence-banner divergence-${stock.news_price_divergence.tier}`}>
              ⚠ {divergenceMessage(stock.news_price_divergence)}
              <span className="divergence-meta">
                {' '}(sentiment {stock.news_price_divergence.sentiment >= 0 ? '+' : ''}{stock.news_price_divergence.sentiment.toFixed(2)}
                {stock.news_price_divergence.volume_ratio != null ? `, volume ${stock.news_price_divergence.volume_ratio.toFixed(1)}x normal` : ''}
                , prices checked {stock.news_price_divergence.as_of})
              </span>
            </div>
          )}

          {/* Analyst, EPS revisions, price basis */}
          <AnalystBlock stock={stock} />
          {/* As-of date of every data element */}
          <DataAsOfBlock stock={stock} />
          {/* Earnings Guidance */}
          {stock.guidance_signal && <GuidanceBlock signal={stock.guidance_signal} />}

          {/* Risk Flags */}
          {stock.risk_flags && stock.risk_flags.length > 0 && (
            <div className="risk-flags">
              <h4>Risk Flags</h4>
              {stock.risk_flags.map((flag: string | Record<string, unknown>, i: number) => {
                const entry = typeof flag === 'string'
                  ? { flag, first_seen: '', last_seen: '', days_active: 0, status: '' }
                  : flag as Record<string, unknown>;
                const flagName = (entry.flag as string) || (typeof flag === 'string' ? flag : '');
                const firstSeen = entry.first_seen as string || '';
                const daysActive = entry.days_active as number || 0;
                const status = entry.status as string || '';
                return (
                  <div key={i} className="risk-flag-item">
                    <span className={`risk-flag-badge ${status === 'decayed' ? 'risk-decayed' : ''}`}>
                      {flagName.replace(/_/g, ' ')}
                    </span>
                    {firstSeen && (
                      <span className="risk-flag-meta">
                        since {firstSeen}{daysActive > 1 ? ` · ${daysActive}d confirmed` : ''}
                        {status === 'decayed' && ' · priced in'}
                        {status === 'decaying' && ' · decaying'}
                        {status === 'active' && ' · active'}
                      </span>
                    )}
                  </div>
                );
              })}
            </div>
          )}

          {/* Score History */}
          {history.length > 1 && <ScoreHistoryChart history={history} />}

          {/* Recent News */}
          <div className="news-section">
            <div className="news-header" onClick={() => setNewsExpanded(!newsExpanded)}>
              <h4>Recent News {news.length > 0 ? `(${news.length})` : ''}</h4>
              <span className="expand-icon">{newsExpanded ? '▼' : '▶'}</span>
            </div>
            {newsExpanded && (
              <div className="news-list">
                {news.length === 0 ? (
                  <p className="news-empty">{NO_FRESH_NEWS_TEXT}</p>
                ) : (
                  news.map((article, i) => {
                    const scored = isArticleScored(article);
                    // 0 is a real score only for scored articles; unscored ones show "not scored" instead
                    const hasScore = scored && article.sentiment !== undefined;
                    return (
                      <a key={i} href={article.url} target="_blank" rel="noopener noreferrer"
                        className={`news-item ${scored ? '' : 'news-unscored'}`}>
                        <span className="news-title">
                          {article.title}
                          {article.risk_flags && article.risk_flags.length > 0 && (
                            article.risk_flags.map((flag: string, fi: number) => (
                              <span key={fi} className="article-risk-badge">
                                {formatArticleFlag(flag)}
                              </span>
                            ))
                          )}
                        </span>
                        <span className="news-meta">
                          {article.source}
                          {` · ${articleAgeLabel(article.published_at, nowMs)}`}
                          {hasScore && (
                            <span className={`article-sentiment ${article.sentiment! > 0 ? 'positive' : article.sentiment! < 0 ? 'negative' : 'zero'}`}>
                              {article.sentiment! > 0 ? '+' : ''}{(article.sentiment! * 100).toFixed(0)}
                            </span>
                          )}
                          {hasScore && article.confidence !== undefined && (
                            <span className="article-confidence" title="Model confidence in this score">
                              conf {(article.confidence * 100).toFixed(0)}%
                            </span>
                          )}
                          {!scored && (
                            <span className="not-scored-tag"
                              title={article.duplicate_of ? `Same event as: ${article.duplicate_of}` : 'Not counted toward sentiment'}>
                              {article.duplicate_of ? 'duplicate · not scored' : 'not scored'}
                            </span>
                          )}
                        </span>
                        {scored && article.summary && (
                          <span className="news-desc">{article.summary}</span>
                        )}
                        {!scored && (article.snippet || article.description) && (
                          <span className="news-desc">
                            {(article.snippet || article.description).slice(0, 160)}...
                          </span>
                        )}
                        {scored && !article.summary && article.description && (
                          <span className="news-desc">{article.description.slice(0, 120)}...</span>
                        )}
                      </a>
                    );
                  })
                )}
              </div>
            )}
          </div>
        </div>
      ) : (
        <div className="tab-content">
          <MetricsGuide stock={stock} />
        </div>
      )}

      <div className="detail-footer">
        <small>Last updated: {stock.last_updated ? new Date(stock.last_updated).toLocaleString() : '—'}</small>
      </div>
    </div>
  );
}

function Sparkline({ closes, isFalling }: { closes: number[]; isFalling: boolean }) {
  if (closes.length < 2) return null;

  const width = 280;
  const height = 40;
  const padding = 2;

  const min = Math.min(...closes);
  const max = Math.max(...closes);
  const range = max - min || 1;

  const points = closes.map((c, i) => {
    const x = padding + (i / (closes.length - 1)) * (width - padding * 2);
    const y = padding + (1 - (c - min) / range) * (height - padding * 2);
    return `${x},${y}`;
  }).join(' ');

  const color = isFalling ? '#ef4444' : closes[closes.length - 1] >= closes[0] ? '#4ade80' : '#fb923c';

  return (
    <svg width={width} height={height} className="sparkline-svg">
      <polyline
        points={points}
        fill="none"
        stroke={color}
        strokeWidth="1.5"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

function sentimentCaption(stock: Stock): string | undefined {
  const parts: string[] = [];
  const scored = stock.sentiment_scored_count;
  const total = stock.sentiment_article_count;
  if (scored != null && total != null) parts.push(`scored ${scored} of ${total} articles`);
  if (stock.sentiment_confidence != null) parts.push(`confidence ${(stock.sentiment_confidence * 100).toFixed(0)}%`);
  const asOf = newsAsOfLabel(stock, Date.now());
  if (asOf) parts.push(asOf);
  return parts.length ? parts.join(' · ') : undefined;
}

const GUIDANCE_VERDICT_COLOR: Record<string, string> = { negative: '#ef4444', neutral: '#f59e0b', positive: '#22c55e' };

function DataAsOfBlock({ stock }: { stock: Stock }) {
  const rows = dataAsOfRows(stock, Date.now());
  const note = stalenessNote(stock);
  return (
    <div className="guidance-block data-asof-block">
      <h4>Data as of</h4>
      {note && <div className="guidance-meta stale-value">{note}. A stale value is cleared and, where a filter needs it, the stock fails (missing data = fail).</div>}
      {rows.map(r => (
        <div key={r.label} className={`guidance-meta ${r.stale ? 'stale-value' : ''}`}>
          {r.label}: {r.text}{r.stale ? ' · STALE' : ''}
        </div>
      ))}
    </div>
  );
}

function AnalystBlock({ stock }: { stock: Stock }) {
  const grades = stock.analyst_grades ?? [];
  const actions = stock.analyst_actions ?? [];
  const changes = stock.analyst_target_changes ?? [];
  const revisions = epsRevisionLines(stock);
  const missingRating = noRatingNote(stock);
  return (
    <div className="guidance-block analyst-block">
      <h4>Analysts</h4>
      <div className="guidance-meta">{priceBasisLine(stock)}</div>
      <div className="guidance-meta">
        EPS growth basis: {growthBasisLabel(stock, 'eps')} · Revenue growth basis: {growthBasisLabel(stock, 'revenue')}
      </div>
      {missingRating && <div className="guidance-meta">{missingRating}</div>}
      {stock.analyst_recommendation != null && (
        <div className="guidance-meta">
          Rating {stock.analyst_recommendation.toFixed(2)} (1 = Strong Buy, 5 = Strong Sell) from {stock.analyst_firm_count ?? grades.length} firms, newest grade per firm in the last 12 months
        </div>
      )}
      {grades.length > 0 && (
        <div className="guidance-lines">
          {grades.map(g => (
            <div key={g.firm} className="guidance-line">
              <span className="guidance-label">{g.firm}</span>
              <span className="guidance-value">{g.grade} · {g.date}</span>
            </div>
          ))}
        </div>
      )}
      {actions.length > 0 && (
        <div className="guidance-actions">
          {actions.map((a, i) => (
            <span key={i} className="guidance-action">{a.date} {a.firm}: {a.action} {a.from ?? '?'} → {a.to ?? '?'}</span>
          ))}
        </div>
      )}
      <div className="guidance-meta">
        {stock.analyst_target_price != null
          ? `Target $${stock.analyst_target_price.toFixed(2)} from ${stock.analyst_target_count ?? '?'} firm(s), newest per firm in the last 90 days`
          : 'No price target in the last 90 days'}
      </div>
      {changes.length > 0 && (
        <div className="guidance-actions">
          {changes.map((c, i) => (
            <span key={i} className="guidance-action">{c.date} {c.firm}: ${c.from_target} → ${c.to_target} ({c.pct.toFixed(1)}%)</span>
          ))}
        </div>
      )}
      {stock.estimate_thin && stock.estimate_thin.length > 0 && (
        <div className="guidance-meta">Left empty for thin coverage (under 2 analysts): {stock.estimate_thin.join(', ')}</div>
      )}
      {revisions.length > 0 && (
        <div className="guidance-lines">
          {revisions.map(r => (
            <div key={r.label} className="guidance-line">
              <span className="guidance-label">{r.label}</span>
              <span className="guidance-value">{r.value}{r.base ? ` vs ${r.base}` : ''}</span>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
function GuidanceBlock({ signal }: { signal: GuidanceSignal }) {
  const stated = signal.evidence_fields_present?.length ?? 0;
  return (
    <div className="guidance-block">
      <h4>
        Guidance{' '}
        <span className="guidance-verdict" style={{ color: GUIDANCE_VERDICT_COLOR[signal.verdict] }}>
          {signal.verdict}
        </span>
      </h4>
      <div className="guidance-meta">
        Earnings of {signal.event_date} · read {daysSince(signal.extracted_on)}d ago · confidence {(signal.confidence * 100).toFixed(0)}%
        {isNegativeGuidance(signal) ? ' · lowers the Investability Score (decays over 30 days)' : ' · does not change the score'}
      </div>
      <div className="guidance-lines">
        {guidanceLines(signal).map(line => (
          <div key={line.label} className="guidance-line">
            <span className="guidance-label">{line.label}</span>
            <span className={`guidance-value ${line.bad ? 'guidance-bad' : ''}`}>{line.value}</span>
          </div>
        ))}
      </div>
      {signal.analyst_actions?.length > 0 && (
        <div className="guidance-actions">
          {signal.analyst_actions.map((a, i) => (
            <span key={i} className="guidance-action">{a.firm}: {a.action}{a.target ? ` ${a.target}` : ''}</span>
          ))}
        </div>
      )}
      {signal.key_quotes_or_numbers?.length > 0 && (
        <ul className="guidance-quotes">
          {signal.key_quotes_or_numbers.map((q, i) => <li key={i}>{q}</li>)}
        </ul>
      )}
      {stated === 0 && <div className="guidance-meta">The coverage did not state any guidance figures.</div>}
    </div>
  );
}

function ScoreCard({ label, value, max, min = 0, color, caption }: {
  label: string; value: number | null; max: number; min?: number; color: string; caption?: string;
}) {
  const display = value == null ? 'n/a' : value.toFixed(0);
  const percentage = value != null ? ((value - min) / (max - min)) * 100 : 0;
  return (
    <div className="score-card">
      <div className="score-value" style={{ color }}>{display}</div>
      <div className="score-bar-bg">
        <div className="score-bar-fill" style={{ width: `${Math.max(0, Math.min(100, percentage))}%`, backgroundColor: color }} />
      </div>
      <div className="score-label">{label}</div>
      {caption && <div className="score-caption">{caption}</div>}
    </div>
  );
}

function sentimentColor(score: number | null): string {
  if (score === null) return '#6b7280';
  if (score > 0.1) return '#22c55e';
  if (score < -0.1) return '#ef4444';
  return '#f59e0b';
}

function formatArticleFlag(flag: string): string {
  const map: Record<string, string> = {
    'fraud_allegation': 'FRAUD',
    'SEC_investigation': 'SEC',
    'accounting_irregularity': 'ACCT',
    'lawsuit': 'LAWSUIT',
    'regulatory_risk': 'REG RISK',
    'management_departure': 'MGMT',
    'product_recall': 'RECALL',
    'revenue_risk': 'REV RISK',
  };
  return map[flag] || flag.replace(/_/g, ' ').toUpperCase().slice(0, 10);
}
