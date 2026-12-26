import { useQuery, type QueryClient } from '@tanstack/react-query';
import type { StatusResponse } from './client';

/**
 * Apply intent of this signed-in session, held in the QueryClient cache (in memory; sign-out drops it).
 * `awaiting`: a save said it takes effect after Apply, even when the server's pending flags read false (controller
 * stopped, or runtime not live). `launched`: an Apply was accepted here; `baseline` is the apply record seen just
 * before it, and only a record that changed from it is that Apply's outcome.
 */
export type ApplyIntent = { awaiting: boolean; launched: boolean; baseline: string | null };

export const APPLY_INTENT_KEY = ['apply', 'intent'] as const;
const NO_INTENT: ApplyIntent = { awaiting: false, launched: false, baseline: null };

/** A saved change needs Apply. Every write the UI tells the operator to apply calls this. */
export function markApplyNeeded(queryClient: QueryClient) {
  queryClient.setQueryData<ApplyIntent>(APPLY_INTENT_KEY, (previous) => ({ ...(previous ?? NO_INTENT), awaiting: true }));
}

/** A write answered `pending_apply: true` (the runtime or controller applies it later). Other answers change nothing. */
export function markIfPending(queryClient: QueryClient, write: unknown) {
  if (typeof write === 'object' && write !== null && (write as { pending_apply?: unknown }).pending_apply === true) {
    markApplyNeeded(queryClient);
  }
}

/** An Apply was accepted; `baseline` is the record key read just before it. */
export function acceptApply(queryClient: QueryClient, baseline: string | null) {
  queryClient.setQueryData<ApplyIntent>(APPLY_INTENT_KEY, { awaiting: false, launched: true, baseline });
}

/**
 * An apply this session did not launch is running (a reload, the CLI, or another tab). Adopt it, so its outcome is shown
 * and its data refreshed. Only an `applying` record is adopted: an `applied` or `failed` record that is already written
 * stays a past outcome, so it cannot turn into a false "no outcome".
 */
export function adoptRunningApply(queryClient: QueryClient, status: StatusResponse) {
  const record = applyRecord(status);
  if (record?.status !== 'applying') {
    return;
  }
  queryClient.setQueryData<ApplyIntent>(APPLY_INTENT_KEY, (previous) => ({
    ...(previous ?? NO_INTENT),
    launched: true,
    baseline: recordKey(status),
  }));
}

/** The outcome of an accepted Apply was shown: stop comparing against its baseline. */
export function settleApply(queryClient: QueryClient) {
  queryClient.setQueryData<ApplyIntent>(APPLY_INTENT_KEY, (previous) => ({ ...(previous ?? NO_INTENT), launched: false, baseline: null }));
}

/** The apply intent of this session. It never fetches; the save and apply paths set it. */
export function useApplyIntent(): ApplyIntent {
  const intent = useQuery<ApplyIntent>({
    queryKey: APPLY_INTENT_KEY,
    queryFn: () => NO_INTENT,
    initialData: NO_INTENT,
    enabled: false,
    gcTime: Infinity,
  });
  return intent.data;
}

export type ApplyRecord = { status: 'applying' | 'applied' | 'failed'; message: string; at: string | number };

/** The apply record of a status snapshot, or null. A record that is not well formed reads as null. */
export function applyRecord(status: StatusResponse): ApplyRecord | null {
  const record: unknown = (status.apply as { record?: unknown } | undefined)?.record;
  if (typeof record !== 'object' || record === null) {
    return null;
  }
  const { status: state, message, at } = record as Record<string, unknown>;
  if ((state !== 'applying' && state !== 'applied' && state !== 'failed') || typeof message !== 'string'
    || (typeof at !== 'string' && typeof at !== 'number')) {
    return null;
  }
  return { status: state, message, at };
}

/** Identity of a record: its `at` changes with every apply. */
export function recordKey(status: StatusResponse): string | null {
  const record = applyRecord(status);
  return record === null ? null : String(record.at);
}

/** The apply unit's systemd ActiveState, or 'unknown' when it could not be read. */
function applyUnitState(status: StatusResponse): string {
  const state: unknown = (status.apply as { unit?: { state?: unknown } } | undefined)?.unit?.state;
  return typeof state === 'string' ? state : 'unknown';
}

/** Unit states in which the apply unit is still running or about to. */
const RUNNING_UNIT_STATES = new Set(['active', 'activating', 'reloading', 'deactivating']);

/** An apply is in progress by the server's account: the unit runs, or the record says it is applying. */
export function applyActive(status: StatusResponse): boolean {
  return RUNNING_UNIT_STATES.has(applyUnitState(status)) || applyRecord(status)?.status === 'applying';
}

/** True when any pending flag (config, roles, providers) still reports a change to apply. */
export function anyPending(pending: Record<string, unknown> | undefined): boolean {
  return Object.values(pending ?? {}).some((value) => value === true);
}

export type ApplyView =
  | { kind: 'unknown' }
  | { kind: 'idle' }
  | { kind: 'needed' }
  | { kind: 'running' }
  | { kind: 'done'; message: string }
  | { kind: 'failed'; message: string }
  | { kind: 'noOutcome' }
  | { kind: 'interrupted' };

/**
 * What the bar shows, derived from one status snapshot and the session intent. Pure: nothing is latched from an earlier
 * snapshot, so a reload or a stale read cannot report success. `status` is undefined when the read failed or has not
 * arrived, which is "unknown", never success.
 */
export function applyView(status: StatusResponse | undefined, intent: ApplyIntent): ApplyView {
  if (status === undefined || typeof status.pending !== 'object' || status.pending === null) {
    return { kind: 'unknown' };
  }
  const record = applyRecord(status);
  const unit = applyUnitState(status);
  const needed = anyPending(status.pending) || intent.awaiting;

  if (RUNNING_UNIT_STATES.has(unit) || (record?.status === 'applying' && unit === 'unknown')) {
    // A running unit, or a record still saying applying with the unit unreadable, is in progress.
    return { kind: 'running' };
  }
  if (!intent.launched) {
    // Nothing launched here: an old failure stays visible after a reload until the controller is settled.
    if (record?.status === 'failed' && !controllerSettled(status)) {
      return { kind: 'failed', message: record.message };
    }
    if (record?.status === 'applying') {
      return { kind: 'interrupted' };
    }
    return needed ? { kind: 'needed' } : { kind: 'idle' };
  }
  // An Apply was accepted here: only a record that changed from the baseline is its outcome.
  if (unit === 'unknown') {
    return { kind: 'unknown' };
  }
  const fresh = recordKey(status) !== intent.baseline;
  if (fresh && record?.status === 'applied') {
    return { kind: 'done', message: record.message };
  }
  if (fresh && record?.status === 'failed') {
    return { kind: 'failed', message: record.message };
  }
  if (record?.status === 'applying') {
    return { kind: 'interrupted' };
  }
  return { kind: 'noOutcome' };
}

/**
 * True when the status positively shows the controller running, the runtime live and no pending change. Only then is
 * an old failure hidden: a failed apply usually leaves the services stopped, so its pending flags can all read false.
 */
function controllerSettled(status: StatusResponse): boolean {
  const controller = status.controller as { running?: unknown } | undefined;
  const runtime = status.runtime as { live?: unknown } | undefined;
  return controller?.running === true && runtime?.live === true
    && Object.values(status.pending).every((value) => value === false);
}
