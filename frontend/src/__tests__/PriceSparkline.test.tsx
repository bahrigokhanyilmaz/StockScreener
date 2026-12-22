import { describe, expect, it } from 'vitest';
import { renderToString } from 'react-dom/server';
import PriceSparkline, { SPARK_WIDTH, barReadout, nearestBarIndex } from '../components/PriceSparkline.tsx';
import type { PriceBar } from '../api.ts';
const bar = (d: string, c: number): PriceBar => ({ d, o: c, h: c, l: c, c, v: 1 });
const BARS = [bar('2026-12-03', 183.13), bar('2026-12-04', 168.85), bar('2026-12-07', 162.57), bar('2026-12-08', 159.12)];
describe('PriceSparkline hover', () => {
  it('maps the pointer position to the nearest bar and clamps at the ends', () => {
    expect(nearestBarIndex(0, 4)).toBe(0);
    expect(nearestBarIndex(SPARK_WIDTH, 4)).toBe(3);
    expect(nearestBarIndex(SPARK_WIDTH / 2, 4)).toBe(2);
    expect(nearestBarIndex(-50, 4)).toBe(0);
    expect(nearestBarIndex(999, 4)).toBe(3);
    expect(nearestBarIndex(100, 1)).toBe(0);
  });
  it('reads out weekday, date, close and the change against the previous bar', () => {
    expect(barReadout(BARS, 0)).toBe('Thu, Dec 3  $183.13');
    expect(barReadout(BARS, 1)).toBe('Fri, Dec 4  $168.85  -7.8%');
    expect(barReadout(BARS, 3)).toBe('Tue, Dec 8  $159.12  -2.1%');
  });
  it('renders a scalable svg with a placeholder readout and no marker until hovered', () => {
    const html = renderToString(<PriceSparkline bars={BARS} isFalling={true} />);
    expect(html).toContain(`viewBox="0 0 ${SPARK_WIDTH} 40"`);
    expect(html).toContain('<polyline');
    expect(html).not.toContain('<circle');
  });
  it('renders nothing with fewer than two bars', () => {
    expect(renderToString(<PriceSparkline bars={[BARS[0]]} isFalling={false} />)).toBe('');
  });
});
