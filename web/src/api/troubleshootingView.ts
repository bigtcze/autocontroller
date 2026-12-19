import { asDict } from './readers';

/**
 * Section-level reads of the troubleshooting document. Every section is `unknown`-typed in the generated contract, and the
 * backend marks a failed section as `{state: 'unknown', reason}`. Primitive readers live in ./readers.
 */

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

/**
 * Engram retry state. The backend sends `{attempt, attempts}` while a recovery is retrying, and null otherwise.
 * Returns null when there is no retry, so the page says "Not retrying".
 */
export function retryAttempt(retry: unknown): { attempt: number; attempts: number } | null {
  const dict = asDict(retry);
  const attempt = typeof dict?.attempt === 'number' && Number.isFinite(dict.attempt) ? dict.attempt : null;
  const attempts = typeof dict?.attempts === 'number' && Number.isFinite(dict.attempts) ? dict.attempts : null;
  return attempt === null || attempts === null ? null : { attempt, attempts };
}

export type RecoveryResult = { status: string; message: string; at: string | null };

/**
 * The latest recovery outcome of one project, from `lifecycle.read_recovery_result`: {schema, nonce, status, message, at}.
 * `at` is an ISO string once the backend converts the stamp. Returns null when there is none.
 */
export function recoveryResult(value: unknown): RecoveryResult | null {
  const dict = asDict(value);
  if (!dict || typeof dict.status !== 'string') {
    return null;
  }
  return {
    status: dict.status,
    message: typeof dict.message === 'string' ? dict.message : '',
    at: typeof dict.at === 'string' && dict.at !== '' ? dict.at : null,
  };
}
