import { describe, expect, it } from 'vitest';
import { NOT_COMPUTABLE_TEXT, notComputableTooltip, scoreDisplay, scoreSortKey } from '../utils/score.ts';

describe('score display when the investability is not computable', () => {
  it('shows a dash for null and for a missing key, never "0" or "undefined"', () => {
    expect(scoreDisplay(null)).toBe('—');
    expect(scoreDisplay(undefined)).toBe('—');
    expect(scoreDisplay(0)).toBe('0');          // a real zero is still a number
    expect(scoreDisplay(71.4)).toBe('71');
  });
  it('explains why in the tooltip, and only when there is no score', () => {
    expect(notComputableTooltip(null)).toBe(NOT_COMPUTABLE_TEXT);
    expect(notComputableTooltip(undefined)).toBe(NOT_COMPUTABLE_TEXT);
    expect(notComputableTooltip(55)).toBeUndefined();
    expect(NOT_COMPUTABLE_TEXT).toContain('Not computable');
  });
  it('sorts a missing score below every real score, including 0', () => {
    const sorted = [0, null, 80, undefined, 40].sort((a, b) => scoreSortKey(b) - scoreSortKey(a));
    expect(sorted).toEqual([80, 40, 0, null, undefined]);
  });
});
