/**
 * Typed reads of the troubleshooting document. Every section is `unknown`-typed in the generated contract, and the
 * backend marks a failed section as `{state: 'unknown', reason}`. Each reader returns null for a missing or
 * wrong-typed value, so the page shows "missing" and never a guessed value.
 */

export type Dict = Record<string, unknown>;

export function asDict(value: unknown): Dict | null {
  return typeof value === 'object' && value !== null && !Array.isArray(value) ? (value as Dict) : null;
}

export function text(value: unknown): string | null {
  return typeof value === 'string' && value !== '' ? value : null;
}

export function num(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

export function bool(value: unknown): boolean | null {
  return typeof value === 'boolean' ? value : null;
}

/**
 * A section the backend could not read is `{state: 'unknown', reason}` (fault isolation). A section that is missing
 * entirely is also a failure to the UI, so both show the section's error marker. A list section (projects) is valid
 * when it is an array, even an empty one.
 */
export function sectionFailed(section: unknown): boolean {
  if (Array.isArray(section)) {
    return false;
  }
  const dict = asDict(section);
  return dict === null || (dict.state === 'unknown' && typeof dict.reason === 'string');
}
