import { useState } from 'react';
import type { PriceBar } from '../api.ts';
export const SPARK_WIDTH = 280;
export const SPARK_HEIGHT = 40;
const PADDING = 2;
/** Index of the bar nearest to horizontal position `x` (in viewBox units) on a chart of `n` bars. */
export function nearestBarIndex(x: number, n: number, width: number = SPARK_WIDTH): number {
  if (n < 2) return 0;
  const frac = (x - PADDING) / (width - PADDING * 2);
  return Math.min(n - 1, Math.max(0, Math.round(frac * (n - 1))));
}
/** "Dec 8 (Mon)  $159.12  -2.1%" for bar `i`; the change is against the previous bar and omitted for the first. */
export function barReadout(bars: PriceBar[], i: number): string {
  const bar = bars[i];
  const [y, m, d] = bar.d.split('-').map(Number);
  const dt = new Date(Date.UTC(y, m - 1, d));
  const label = dt.toLocaleDateString('en-US', { month: 'short', day: 'numeric', weekday: 'short', timeZone: 'UTC' });
  const price = `$${bar.c.toFixed(2)}`;
  if (i === 0) return `${label}  ${price}`;
  const pct = (bar.c / bars[i - 1].c - 1) * 100;
  return `${label}  ${price}  ${pct >= 0 ? '+' : ''}${pct.toFixed(1)}%`;
}
/** 30-day close line. Hovering shows the date, close and 1-day change of the nearest bar. */
export default function PriceSparkline({ bars, isFalling }: { bars: PriceBar[]; isFalling: boolean }) {
  const [hover, setHover] = useState<number | null>(null);
  if (bars.length < 2) return null;
  const closes = bars.map((b) => b.c);
  const min = Math.min(...closes);
  const range = Math.max(...closes) - min || 1;
  const xAt = (i: number) => PADDING + (i / (closes.length - 1)) * (SPARK_WIDTH - PADDING * 2);
  const yAt = (c: number) => PADDING + (1 - (c - min) / range) * (SPARK_HEIGHT - PADDING * 2);
  const points = closes.map((c, i) => `${xAt(i)},${yAt(c)}`).join(' ');
  const color = isFalling ? '#ef4444' : closes[closes.length - 1] >= closes[0] ? '#4ade80' : '#fb923c';
  const onMove = (e: React.MouseEvent<SVGSVGElement>) => {
    const rect = e.currentTarget.getBoundingClientRect();
    if (rect.width <= 0) return;
    setHover(nearestBarIndex(((e.clientX - rect.left) / rect.width) * SPARK_WIDTH, bars.length));
  };
  return (
    <div className="sparkline-wrap">
      <div className="sparkline-readout">{hover === null ? '\u00a0' : barReadout(bars, hover)}</div>
      <svg viewBox={`0 0 ${SPARK_WIDTH} ${SPARK_HEIGHT}`} className="sparkline-svg"
           onMouseMove={onMove} onMouseLeave={() => setHover(null)}>
        <polyline points={points} fill="none" stroke={color} strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
        {hover !== null && (
          <>
            <line x1={xAt(hover)} x2={xAt(hover)} y1={0} y2={SPARK_HEIGHT} stroke="#9ca3af" strokeWidth="0.5" />
            <circle cx={xAt(hover)} cy={yAt(closes[hover])} r="2.5" fill={color} />
          </>
        )}
      </svg>
    </div>
  );
}
