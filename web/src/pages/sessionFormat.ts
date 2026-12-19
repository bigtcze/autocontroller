import type { TFunction } from 'i18next';
import type { SessionView } from '../api/client';
import { sessionState } from '../api/sessionView';

/** Epoch milliseconds from the runtime; absent or not a number reads as "not reported" (null here). */
export function formatTime(ms: number | null | undefined): string | null {
  return typeof ms === 'number' && Number.isFinite(ms) ? new Date(ms).toLocaleString() : null;
}

/**
 * The state badge of a session: a running session is "Active"; a finished one shows its outcome, or "Finished" when no
 * outcome was reported.
 */
export function stateLabel(session: SessionView, t: TFunction): { active: boolean; text: string } {
  if (sessionState(session) === 'active') {
    return { active: true, text: t('sessions.stateActive') };
  }
  return { active: false, text: session.outcome ?? t('sessions.stateFinished') };
}
