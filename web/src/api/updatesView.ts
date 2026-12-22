// View rules for the AutoController release panel (#127 slice 3). Pure functions, so the rules the page depends on are
// tested without rendering. The API contract leaves the record and availability objects open, so the fields read here
// are named in local view types (the same convention as ReleasesPage).

import type { UpdatesAvailableResponse, UpdatesStatusResponse } from './client';

export type ProgressRecord = {
  action?: string;
  status?: string;
  from?: string | null;
  to?: string | null;
  started?: string | null;
  finished?: string | null;
  message?: string;
};

export type AvailableRelease = {
  tag: string;
  published_at?: string | null;
  url?: string | null;
  notes?: string;
  newer: boolean | null;
};

/** The states the panel shows distinctly. Anything else from the server is shown as unknown. */
export const PROGRESS_STATES = ['running', 'completed', 'failed', 'interrupted', 'unknown'] as const;
export type ProgressState = (typeof PROGRESS_STATES)[number];

export function progressState(record: ProgressRecord | null | undefined): ProgressState | null {
  if (!record) {
    return null;
  }
  return (PROGRESS_STATES as readonly string[]).includes(record.status ?? '') ? (record.status as ProgressState) : 'unknown';
}

/**
 * Whether a record is this run's result. A record counts only when it differs from the one seen before the launch
 * (its `started` moved). Without a baseline, an older record is never shown as the new result.
 */
export function isNewRecord(record: ProgressRecord | null | undefined, before: ProgressRecord | null | undefined): boolean {
  if (!record || !record.started) {
    return false;
  }
  return record.started !== (before?.started ?? null);
}

/** Whether the latest release is offered for update: only when the server says it is newer. */
export function canOfferUpdate(available: UpdatesAvailableResponse | undefined): AvailableRelease | null {
  const release = available?.available as AvailableRelease | null | undefined;
  return release && release.newer === true && typeof release.tag === 'string' ? release : null;
}

/**
 * The version line for the available release: "could not check" when the server could not answer (never "up to
 * date"), unknown when newer is null, and the tag otherwise.
 */
export function availabilityKind(available: UpdatesAvailableResponse | undefined): 'loading' | 'unavailable' | 'unknown' | 'newer' | 'current' {
  if (!available) {
    return 'loading';
  }
  const release = available.available as AvailableRelease | null | undefined;
  if (!release) {
    return 'unavailable';
  }
  if (release.newer === true) {
    return 'newer';
  }
  if (release.newer === false) {
    return 'current';
  }
  return 'unknown';
}

/** The status fields the rollback dialog needs, with the explicit restore choice gated on the server's flag. */
export function rollbackState(status: UpdatesStatusResponse | undefined) {
  const rollback = (status?.rollback ?? {}) as { available?: boolean; tag?: string | null; restore_state_possible?: boolean };
  return {
    available: rollback.available === true,
    tag: rollback.tag ?? null,
    restoreStatePossible: rollback.restore_state_possible === true,
  };
}

/**
 * Both actions are disabled while the update unit is loaded (any state but inactive or failed; an unknown state counts
 * as loaded), the lifecycle lock is held, a transition is pending, or a launch is in flight.
 */
export function actionsDisabled(status: UpdatesStatusResponse | undefined, inFlight: boolean): boolean {
  if (!status || inFlight) {
    return true;
  }
  const state = (status.update_unit as { state?: string } | undefined)?.state;
  const unitIdle = state === 'inactive' || state === 'failed';
  return !unitIdle || status.lock_held === true || status.transition_pending === true;
}
