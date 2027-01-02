import { useCallback, useSyncExternalStore } from 'react';
import { useIsMutating, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import type { StatusResponse } from './client';

/** The status query key (same as queryKeys.status in queries.ts; kept here to avoid an import cycle). */
const STATUS_KEY = ['status'] as const;
/** The Engram query key (same as queryKeys.engram in queries.ts; kept here to avoid an import cycle). */
const ENGRAM_KEY = ['engram'] as const;

/**
 * Apply intent of this signed-in session, held in the QueryClient cache (in memory; sign-out drops it). Two concerns,
 * kept apart:
 * - The launch: `launched` and `baseline` only compare an Apply's outcome. `baseline` is the record identity seen just
 *   before the Apply (`null` = no record). Only a record that changed from it is that Apply's outcome.
 * - The save: `awaiting` says a save needs Apply, even when the pending flags read false (controller stopped, or
 * runtime
 *   not live). `seq` counts saves. `cover` is the record identity seen after the latest save (`undefined` = not
 *   established yet, `null` = no record). Only a finished apply that differs from `cover` can clear `awaiting`.
 */
export type ApplyIntent = {
  awaiting: boolean;
  seq: number;
  cover: string | null | undefined;
  launched: boolean;
  baseline: string | null | undefined;
  /** The `applied` record key whose services were all observed ready: it never waits again (settledRecordKey). */
  settled: string | null;
};

export const APPLY_INTENT_KEY = ['apply', 'intent'] as const;
/**
 * The services after an Apply, as every view judges them: the snapshot, the Engram observation and this session's
 * settled record. There is one way in, so a page cannot pass the view without the settled key (see startupView).
 */
export function useStartupView(status: StatusResponse | undefined, engram: EngramObservation): StartupView {
  return startupView(status, engram, useApplyIntent().settled);
}

/** The session's settled record key (see settledRecordKey), or null. */
export function settledFrom(queryClient: QueryClient): string | null {
  return (queryClient.getQueryData<ApplyIntent>(APPLY_INTENT_KEY) ?? NO_INTENT).settled;
}

const NO_INTENT: ApplyIntent = { awaiting: false, seq: 0, cover: undefined, launched: false, baseline: undefined, settled: null };

/** The save sequence stamped on a status snapshot: the sequence the intent had when that read started. */
export const STAMP_KEY = '__applySeq';

/**
 * A saved change needs Apply. Every write the UI tells the operator to apply calls this. It resets `cover` only: the
 * launch's own baseline is untouched, so an Apply in progress still compares against its record. Nothing is cancelled;
 * a read that started before this save carries an older stamp and cannot establish `cover` (see establishCover).
 */
export function markApplyNeeded(queryClient: QueryClient) {
  queryClient.setQueryData<ApplyIntent>(APPLY_INTENT_KEY, (previous) => ({
    ...(previous ?? NO_INTENT),
    awaiting: true,
    seq: (previous?.seq ?? 0) + 1,
    cover: undefined,
  }));
}

/** The save sequence the intent has now: what a status read stamps when it starts. */
export function currentSaveSeq(queryClient: QueryClient): number {
  return (queryClient.getQueryData<ApplyIntent>(APPLY_INTENT_KEY) ?? NO_INTENT).seq;
}

/**
 * Establishes `cover` from a status snapshot. Eligible only when the snapshot's stamp is at least the current save
 * sequence (its read started after the latest save, so it cannot predate it), the unit is readable and not running, and
 * no Apply of this tab is pending (`launching`). Anything else leaves `cover` undefined, so the prompt stays.
 */
export function establishCover(queryClient: QueryClient, status: StatusResponse, launching: boolean) {
  const intent = queryClient.getQueryData<ApplyIntent>(APPLY_INTENT_KEY) ?? NO_INTENT;
  if (!intent.awaiting || intent.cover !== undefined || launching) {
    return;
  }
  if (!readAfterSave(status, intent)) {
    return;
  }
  if (applyUnitState(status) === 'unknown' || applyActive(status)) {
    return;
  }
  queryClient.setQueryData<ApplyIntent>(APPLY_INTENT_KEY, (previous) => ({ ...(previous ?? NO_INTENT), cover: recordKey(status) }));
}

/**
 * True when this snapshot comes from a status read that started after the latest save. An unstamped snapshot (pushed by
 * the Overview live stream) proves nothing about when it was taken.
 */
function readAfterSave(status: StatusResponse, intent: ApplyIntent): boolean {
  const stamp: unknown = (status as unknown as Record<string, unknown>)[STAMP_KEY];
  return typeof stamp === 'number' && stamp >= intent.seq;
}

/** A write answered `pending_apply: true` (the runtime or controller applies it later). Other answers change nothing. */
export function markIfPending(queryClient: QueryClient, write: unknown) {
  if (typeof write === 'object' && write !== null && (write as { pending_apply?: unknown }).pending_apply === true) {
    markApplyNeeded(queryClient);
  }
}

/**
 * Clears `awaiting` when the snapshot was read after the latest save, `cover` is established, the record is `applied`
 * with an identity different from `cover`, the
 * unit is readable and not running, and every pending flag is exactly false. It is independent of the launch: a
 * finished
 * apply that began after the save is proof whether this tab launched it or not. An unknown flag, an unknown unit, or an
 * unestablished `cover` keeps the prompt.
 */
export function clearCoveredSave(queryClient: QueryClient, status: StatusResponse) {
  const intent = queryClient.getQueryData<ApplyIntent>(APPLY_INTENT_KEY) ?? NO_INTENT;
  const record = applyRecord(status);
  if (!intent.awaiting || intent.cover === undefined || !readAfterSave(status, intent) || record?.status !== 'applied') {
    return;
  }
  if (recordKey(status) === intent.cover || applyUnitState(status) === 'unknown' || applyActive(status)) {
    return;
  }
  if (!Object.values(status.pending).every((value) => value === false)) {
    return;
  }
  queryClient.setQueryData<ApplyIntent>(APPLY_INTENT_KEY, (previous) => ({ ...(previous ?? NO_INTENT), awaiting: false }));
}

/**
 * An Apply was accepted; `baseline` is the record key read just before it, `seq` the save sequence the click was made
 * under. `awaiting` is cleared only if no save happened since the click (a later save must keep its own prompt).
 */
export function acceptApply(queryClient: QueryClient, baseline: string | null, seq: number) {
  queryClient.setQueryData<ApplyIntent>(APPLY_INTENT_KEY, (previous) => {
    const current = previous ?? NO_INTENT;
    return {
      ...current,
      launched: true,
      baseline,
      awaiting: current.seq === seq ? false : current.awaiting,
    };
  });
}

/**
 * An apply this session did not launch is running (a reload, the CLI, or another tab). Adopt it, so its outcome is
 * shown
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

/** Latches a settled `applied` record (see settledRecordKey). Only ever set, never cleared: a later record is a new key. */
export function latchSettled(queryClient: QueryClient, key: string) {
  queryClient.setQueryData<ApplyIntent>(APPLY_INTENT_KEY, (previous) => ({ ...(previous ?? NO_INTENT), settled: key }));
}

/** The outcome of an accepted Apply was shown: stop comparing against its baseline. `cover` is left alone. */
export function settleApply(queryClient: QueryClient) {
  queryClient.setQueryData<ApplyIntent>(APPLY_INTENT_KEY, (previous) => ({ ...(previous ?? NO_INTENT), launched: false, baseline: undefined }));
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

export type ApplyRecord = {
  status: 'applying' | 'applied' | 'failed';
  message: string;
  at: string | number;
  /** The services a finished Apply restarted; absent in other records. */
  restarted?: unknown[];
};

/** The apply record of a status snapshot, or null. A record that is not well formed reads as null. */
export function applyRecord(status: StatusResponse): ApplyRecord | null {
  const record: unknown = (status.apply as { record?: unknown } | undefined)?.record;
  if (typeof record !== 'object' || record === null) {
    return null;
  }
  const { status: state, message, at, restarted } = record as Record<string, unknown>;
  if ((state !== 'applying' && state !== 'applied' && state !== 'failed') || typeof message !== 'string'
    || (typeof at !== 'string' && typeof at !== 'number')) {
    return null;
  }
  return { status: state, message, at, restarted: Array.isArray(restarted) ? restarted : undefined };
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
  // An undefined baseline (not established) never counts as a changed record, so it can't be success.
  const fresh = intent.baseline !== undefined && recordKey(status) !== intent.baseline;
  if (fresh && record?.status === 'applied') {
    return { kind: 'done', message: record.message };
  }
  // A failure of an apply launched or adopted here stays visible until a new Apply or a reload. The settled rule
  // applies
  // only after a reload (the unlaunched branch above).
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

/** The server's wait state for the apply record (`apply.wait`): 'pending', 'expired', or null (no recent record). */
function applyWait(status: StatusResponse): string | null {
  const wait: unknown = (status.apply as { wait?: unknown } | undefined)?.wait;
  return typeof wait === 'string' ? wait : null;
}

export type StartupService = 'controller' | 'runtime' | 'engram';

/**
 * What the services are doing after an Apply. `starting` waits (inside the bound); `notReady` only lists what is not
 * ready once the wait has ended; `failed` is a required unit or Engram that failed after the record was written.
 */
export type StartupView =
  | { kind: 'idle' }
  | { kind: 'starting'; notReady: StartupService[] }
  | { kind: 'notReady'; notReady: StartupService[] }
  | { kind: 'failed'; notReady: StartupService[]; failed: StartupService[] }
  | { kind: 'ready' };

/**
 * Engram's state as the bar may use it: `unknown` when the read has not answered, or the last read failed (a retained
 * value from before the failure is not current). Only a current answer can prove readiness or failure.
 */
export type EngramObservation = 'healthy' | 'failed' | 'other' | 'unknown';

/**
 * The Engram observation of a query: only a current answer counts. No answer yet, or a failed read (its retained data is
 * not current), is `unknown`. Shared by the Apply bar and the Overview, so both judge Engram the same way.
 */
export function engramObservation(query: { isSuccess: boolean; data?: { state: string } }): EngramObservation {
  if (!query.isSuccess || query.data === undefined) {
    return 'unknown';
  }
  return query.data.state === 'healthy' ? 'healthy' : query.data.state === 'failed' ? 'failed' : 'other';
}

/**
 * The restart facts both startupView and restartWithinWait use, so they never disagree. `applying`: the apply unit runs,
 * or the record says applying with the unit unreadable. `newRestart`: a running unit whose record is not `applying` yet;
 * the lock wait comes before the record is written (onboarding.py), so an older record's wait (possibly `expired`) does
 * not apply to it, and it waits. `wait`: the server's wait, `pending` for a new restart.
 */
function restartFacts(status: StatusResponse): { applying: boolean; newRestart: boolean; wait: string | null } {
  const record = applyRecord(status);
  const unit = applyUnitState(status);
  const running = RUNNING_UNIT_STATES.has(unit);
  const newRestart = running && record?.status !== 'applying';
  return {
    applying: running || (record?.status === 'applying' && unit === 'unknown'),
    newRestart,
    wait: newRestart ? 'pending' : applyWait(status),
  };
}

/**
 * The services after an Apply, from one status snapshot, the Engram observation and the settled latch (`settled`: the
 * record key that was once seen with every required service ready). Pure.
 *
 * - A `failed` record is `idle`: applyView shows its message and Retry. Views never wait for it.
 * - `applying` (the new record is written before any service stops, so a running unit with an older record never
 *   reaches here as `applying`): only with a unit running or unknown. `pending` is `starting`; past its wait it is
 *   `notReady` when something is observed not ready, else `idle`. With the unit stopped it is `idle`.
 * - `applied` (not settled): `pending` is `starting`, or `failed` when a required unit or Engram reports failed. `expired`
 *   is `notReady` when observed not ready, else `idle`. `null` (past the server's window) is `idle`.
 * - Every required service is observed ready: `ready`. Once an `applied` record has been seen this way it is settled,
 *   and it never reports `starting`, `failed` or `notReady` again (see settledRecordKey).
 * - An unanswered Engram is not ready, and it is never listed as not ready.
 */
export function startupView(status: StatusResponse | undefined, engram: EngramObservation, settled: string | null = null):
  StartupView {
  if (status === undefined) {
    return { kind: 'idle' };
  }
  const record = applyRecord(status);
  const unit = applyUnitState(status);
  const running = RUNNING_UNIT_STATES.has(unit);
  if (record?.status === 'failed' && !running) {
    return { kind: 'idle' };
  }
  const { newRestart, wait, applying } = restartFacts(status);
  const applied = record?.status === 'applied';
  if (!applying && !applied) {
    return { kind: 'idle' };
  }
  if (applied && !running && settled !== null && recordKey(status) === settled) {
    return { kind: 'ready' };
  }

  const controllerUnit = unitOf(status.controller);
  const runtimeUnit = unitOf(status.runtime);
  const required: StartupService[] = [];
  if (controllerUnit !== 'inactive') required.push('controller');
  if (runtimeUnit !== 'inactive') required.push('runtime');
  if (controllerUnit !== 'inactive') required.push('engram');
  // A finished Apply is waited for only as far as it restarted services (Engram runs under the controller). A stopped
  // controller is not started by Apply, whatever its unit says. A running unit is a newer Apply than this record.
  const restarted = applied && !running ? record?.restarted : undefined;
  const awaited = restarted === undefined ? required
    : required.filter((service) => restarted.includes(service === 'engram' ? 'controller' : service));

  const controller = status.controller as { running?: unknown; health?: unknown };
  const runtime = status.runtime as { live?: unknown; health?: unknown };
  const ready: Record<StartupService, boolean> = {
    controller: controller.running === true && controller.health === 'healthy',
    runtime: runtime.live === true && runtime.health === 'healthy',
    engram: engram === 'healthy',
  };
  const notReady = awaited.filter((service) => !ready[service]);
  if (notReady.length === 0) {
    // A restart still running is not readiness: a new restart (its unit runs before its record is written), or an
    // `applying` record with nothing required (the controller and the runtime both inactive). The list is empty, so
    // the bar names no service for it.
    const restarting = newRestart || (applying && awaited.length === 0);
    return restarting ? { kind: 'starting', notReady } : { kind: 'ready' };
  }
  const observedNotReady = notReady.filter((service) => !(service === 'engram' && engram === 'unknown'));
  const late = (): StartupView => (observedNotReady.length > 0 ? { kind: 'notReady', notReady: observedNotReady } : { kind: 'idle' });

  if (applying) {
    return wait === 'pending' ? { kind: 'starting', notReady } : late();
  }
  // applied: a failed required unit or Engram after the apply is a failure.
  const failedUnits = awaited.filter((service) => service === 'controller' ? controllerUnit === 'failed'
    : service === 'runtime' ? runtimeUnit === 'failed' : engram === 'failed');
  if (failedUnits.length > 0 && wait === 'pending') {
    return { kind: 'failed', notReady: observedNotReady, failed: failedUnits };
  }
  if (wait === 'pending') {
    return { kind: 'starting', notReady };
  }
  return wait === 'expired' ? late() : { kind: 'idle' };
}

/**
 * A restart is running within its server wait: the apply unit runs (or is about to), or the record says it is applying,
 * and the wait is still `pending`. It uses the same rules as startupView, so the two never disagree. Expired, null (past
 * the server's window) and interrupted records are outside it, so a stopped service is not expected downtime there.
 */
export function restartWithinWait(status: StatusResponse | undefined): boolean {
  if (status === undefined) {
    return false;
  }
  const { applying, wait } = restartFacts(status);
  return applying && wait === 'pending';
}

/**
 * Whether the bar should read Engram at all: a restart is relevant. True while launching here, while the apply unit
 * runs, or while an `applying` record or an `applied` record inside its wait has not settled. A settled record and an
 * idle or failed one do not read Engram. Pure; it does not depend on startupView.
 */
export function restartRelevant(status: StatusResponse | undefined, launching: boolean, settled: string | null): boolean {
  if (launching) {
    return true;
  }
  if (status === undefined) {
    return false;
  }
  if (RUNNING_UNIT_STATES.has(applyUnitState(status))) {
    return true;
  }
  const record = applyRecord(status);
  if (record?.status === 'applying') {
    return applyWait(status) !== null;
  }
  // An `applied` record stays relevant (Engram is read) until its services are latched, even past its wait.
  return record?.status === 'applied' && applyWait(status) !== null && recordKey(status) !== settled;
}

/**
 * Whether the status should poll at the fast cadence: only while a restart is still pending. Once the server's wait
 * is `expired` (or no wait), the status goes back to the normal cadence; Engram stays on through restartRelevant.
 */
export function restartPending(status: StatusResponse | undefined, launching: boolean, settled: string | null = null):
  boolean {
  if (launching) {
    return true;
  }
  if (status === undefined) {
    return false;
  }
  if (RUNNING_UNIT_STATES.has(applyUnitState(status))) {
    return true;
  }
  return applyWait(status) === 'pending' && recordKey(status) !== settled;
}

/**
 * The record key of the latest `applied` record whose services were all observed ready. It latches: a record once
 * settled never waits again. Pure; the caller stores it in the session intent.
 */
export function settledRecordKey(status: StatusResponse | undefined, engram: EngramObservation): string | null {
  if (status === undefined || applyRecord(status)?.status !== 'applied') {
    return null;
  }
  return startupView(status, engram).kind === 'ready' ? recordKey(status) : null;
}

/**
 * Whether a startup-class read failure (a 503 from a service) is an Apply restart the view should wait for, rather
 * than a normal error. Pure, and read from the cached status only: it never fetches.
 *
 * - Launching here: wait. So does a running apply unit whose `applying` record is inside its wait, even with every
 *   service ready: the server holds its lifecycle lock until `applied` is written, and Memory answers 503 until then.
 * - Otherwise `starting` waits (for `memory_unavailable` only while the controller or Engram is awaited), and so does `ready` for `runtime_not_ready` while the `applied` record's wait is pending
 *   (the catalog is still loading after the restart). Everything else is a normal error.
 */
export function startupWaiting(
  status: StatusResponse | undefined,
  engram: EngramObservation,
  launching: boolean,
  code: string,
  settled: string | null = null,
): boolean {
  if (launching) {
    return true;
  }
  if (status === undefined) {
    return false;
  }
  if (RUNNING_UNIT_STATES.has(applyUnitState(status)) && applyRecord(status)?.status === 'applying'
    && applyWait(status) === 'pending') {
    return true;
  }
  const view = startupView(status, engram, settled);
  if (view.kind === 'starting') {
    // Memory is served by Engram under the controller: with neither awaited, its error is its own. A running apply unit
    // may hold the lifecycle lock, which also makes Memory unavailable.
    return code !== 'memory_unavailable' || RUNNING_UNIT_STATES.has(applyUnitState(status))
      || view.notReady.some((service) => service === 'engram' || service === 'controller');
  }
  return view.kind === 'ready' && code === 'runtime_not_ready' && applyWait(status) === 'pending'
    && applyRecord(status)?.status === 'applied';
}

/**
 * The views' startup wait for a read failing with `code` (null when the failure is not a startup code). Reads the
 * cached status and Engram only, so it never fetches and is safe before sign-in.
 */
export function useStartupWaiting(code: string | null): boolean {
  const queryClient = useQueryClient();
  const launching = useIsMutating({ mutationKey: ['apply'] }) > 0;
  const subscribe = useCallback((notify: () => void) => queryClient.getQueryCache().subscribe(notify), [queryClient]);
  return useSyncExternalStore(subscribe, () => {
    if (code === null) {
      return false;
    }
    const settled = settledFrom(queryClient);
    // An errored status read keeps its retained data, which is not current: it counts as unknown, as Engram does.
    const statusState = queryClient.getQueryState(STATUS_KEY);
    const status = statusState?.status === 'success' ? queryClient.getQueryData<StatusResponse>(STATUS_KEY) : undefined;
    const engram = queryClient.getQueryState(ENGRAM_KEY);
    const observation: EngramObservation = engram?.status === 'success' && engram.data !== undefined
      ? engramObservation({ isSuccess: true, data: engram.data as { state: string } })
      : 'unknown';
    return startupWaiting(status, observation, launching, code, settled);
  });
}

/** A service's systemd unit state from its status section, or 'unknown' when it could not be read. */
function unitOf(section: unknown): string {
  const state = (section as { unit?: { state?: unknown } } | undefined)?.unit?.state;
  return typeof state === 'string' ? state : 'unknown';
}
