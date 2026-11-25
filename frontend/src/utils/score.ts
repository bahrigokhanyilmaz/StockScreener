/**
 * Investability and fundamental score display. Step 7 stores no investability score when the
 * fundamental score could not be computed today (a screen input is missing or stale): the API then
 * returns null and `score_not_computable` true. A carried or zero score is never shown in its place.
 */
export const NOT_COMPUTABLE_TEXT =
  'Not computable: the fundamental score could not be calculated today (a screen input is missing or stale), so no investability score is shown.';

/** "—" for a missing score, else the rounded number. Also safe for `undefined` (key absent). */
export function scoreDisplay(value: number | null | undefined): string {
  return value == null ? '—' : value.toFixed(0);
}

/** Tooltip for a missing score; undefined when there is a score. */
export function notComputableTooltip(value: number | null | undefined): string | undefined {
  return value == null ? NOT_COMPUTABLE_TEXT : undefined;
}

/** Sort key that puts a missing score last in a descending list. */
export function scoreSortKey(value: number | null | undefined): number {
  return value == null ? -1 : value;
}
