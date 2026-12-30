import type { SessionView } from '../api/client';
import { sessionState } from '../api/sessionView';

/** Epoch milliseconds from the runtime; absent or not a number reads as "not reported" (null here). */
export function formatTime(ms: number | null | undefined): string | null {
  return typeof ms === 'number' && Number.isFinite(ms) ? new Date(ms).toLocaleString() : null;
}

/** The status code for `StatusBadge`: "active" while the session runs, else its reported outcome, else "finished". */
export function sessionStatus(session: SessionView): string {
  return sessionState(session) === 'active' ? 'active' : session.outcome ?? 'finished';
}
