/**
 * Typed primitive readers for the untyped parts of the API contract. The generated types make many fields `unknown`
 * or open maps; each reader returns null for a missing or wrong-typed value, so the UI shows "not reported" and never a
 * guessed value. This is the one place these readers live; session and troubleshooting views import them from here.
 */

export type Dict = Record<string, unknown>;

export function asDict(value: unknown): Dict | null {
  return typeof value === 'object' && value !== null && !Array.isArray(value) ? (value as Dict) : null;
}

/** A non-empty string, or null. */
export function text(value: unknown): string | null {
  return typeof value === 'string' && value !== '' ? value : null;
}

/** A finite number, or null (booleans and numeric strings are not numbers here). */
export function num(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

export function bool(value: unknown): boolean | null {
  return typeof value === 'boolean' ? value : null;
}
