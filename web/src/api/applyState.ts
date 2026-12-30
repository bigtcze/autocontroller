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
};

export const APPLY_INTENT_KEY = ['apply', 'intent'] as const;
const NO_INTENT: ApplyIntent = { awaiting: false, seq: 0, cover: undefined, launched: false, baseline: undefined };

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

/**
 * True while services restart after an Apply: this tab is launching one, the apply unit runs (until its wait expires),
 * or a recent record says applying or applied. Pure; it never fetches, and the server bounds the wait.
 */
export function restartingNow(status: StatusResponse | undefined, launching: boolean): boolean {
  if (launching) {
    return true;
  }
  if (status === undefined) {
    return false;
  }
  const wait = applyWait(status);
  // A running apply unit is a restart in progress, even when the record is an older one (its own record is written
  // later). Only a record past the server's whole window (wait null) stops it, so a stuck unit cannot hold the wait.
  if (RUNNING_UNIT_STATES.has(applyUnitState(status)) && wait !== null) {
    return true;
  }
  const state = applyRecord(status)?.status;
  return wait === 'pending' && (state === 'applying' || state === 'applied');
}

export type StartupService = 'controller' | 'runtime' | 'engram';

export type StartupView =
  | { kind: 'idle' }
  | { kind: 'starting'; waitingWork: boolean; notReady: StartupService[] }
  | { kind: 'timedOut'; notReady: StartupService[] }
  | { kind: 'failed'; notReady: StartupService[]; detail: string }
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
 * Where the services stand after an Apply, from one status snapshot and the Engram observation. Pure.
 *
 * - The apply's own record governs. `applying` is in progress while its wait is `pending`; past its wait it is over the
 *   bound (`timedOut`, or `idle` when nothing observed is not ready). An `applied` record governs only inside its wait.
 * - A running unit whose record is not this apply's (an old record, or none yet) waits only inside the server's window
 *   (`wait` not null). Past it, the record says nothing about this apply, so it is `idle`.
 * - `ready` needs positive evidence for every required service. A service never observed is not ready, and an unknown
 *   Engram is not ready.
 * - `failed` is attributed only once the apply has finished, when the record is `failed` or a unit reports failed. It
 *   needs an observed not-ready service. Otherwise the bar's own view decides (`idle`).
 * - `timedOut` needs an observed not-ready service and a bound: the record's own `expired` wait, or an apply record past
 *   its wait.
 * - Anything else during the wait is `starting` (inside a bound), with the not-ready list, and `waitingWork` when a
 *   drain is requested. A failed record is never `starting`.
 */
export function startupView(status: StatusResponse | undefined, engram: EngramObservation): StartupView {
  if (status === undefined) {
    return { kind: 'idle' };
  }
  const record = applyRecord(status);
  const wait = applyWait(status);
  const unit = applyUnitState(status);
  // An apply is in progress when its unit runs (a new apply whose record is not written yet: an older record must not
  // govern it), or its record says applying and the unit cannot be read.
  const applying = RUNNING_UNIT_STATES.has(unit) || (record?.status === 'applying' && unit === 'unknown');
  // A recorded `applying` with the unit stopped is an interrupted apply: the bar's own view keeps its Retry.
  if (record?.status === 'applying' && !applying) {
    return { kind: 'idle' };
  }
  // Otherwise only a failed record, or an `applied` one inside its wait, governs the services.
  if (!applying && record?.status !== 'failed' && !(record?.status === 'applied' && wait !== null)) {
    return { kind: 'idle' };
  }

  const controllerUnit = unitOf(status.controller);
  const runtimeUnit = unitOf(status.runtime);
  const controllerRequired = controllerUnit !== 'inactive';
  const required: StartupService[] = [];
  if (controllerRequired) required.push('controller');
  if (runtimeUnit !== 'inactive') required.push('runtime');
  if (controllerRequired) required.push('engram');

  const controller = status.controller as { running?: unknown; health?: unknown };
  const runtime = status.runtime as { live?: unknown; health?: unknown };
  const ready: Record<StartupService, boolean> = {
    controller: controller.running === true && controller.health === 'healthy',
    runtime: runtime.live === true && runtime.health === 'healthy',
    engram: engram === 'healthy',
  };
  const notReady = required.filter((service) => !ready[service]);
  // Nothing is starting when every observed service is ready: the bar's own view (Apply, interrupted, done) decides.
  if (notReady.length === 0) {
    return { kind: 'ready' };
  }
  // Only a service actually observed not ready counts: an unanswered Engram read is not one.
  const observedNotReady = notReady.filter((service) => !(service === 'engram' && engram === 'unknown'));
  const notReadyOrIdle = (): StartupView => (observedNotReady.length > 0
    ? { kind: 'timedOut', notReady: observedNotReady } : { kind: 'idle' });

  // The apply's own `applying` record past its wait is over the bound, whatever the unit says. `expired` is the server's
  // bound; `null` is the same (past the whole window), so it is not a wait either. Only `pending` keeps waiting.
  if (record?.status === 'applying' && wait !== 'pending') {
    return notReadyOrIdle();
  }
  // A running unit whose record is not this apply's (an old `applied`/`failed` record), with no wait left, says nothing
  // about this apply. An `applying` record is this apply's own, so it is not dropped here.
  if (applying && record?.status !== 'applying' && wait === null) {
    return { kind: 'idle' };
  }
  if (!applying) {
    // A failure is attributed only once the apply has finished: while it runs, a failed unit may be the very thing it
    // is repairing.
    const failedUnits = required.filter((service) => service === 'controller' ? controllerUnit === 'failed'
      : service === 'runtime' ? runtimeUnit === 'failed' : engram === 'failed');
    if (record?.status === 'failed' || failedUnits.length > 0) {
      if (observedNotReady.length === 0) {
        return { kind: 'idle' };
      }
      // The recorded message names the cause when the record is `failed`; otherwise name the units that failed.
      const detail = record?.status === 'failed' && record.message.trim() !== ''
        ? record.message
        : `Failed: ${(failedUnits.length > 0 ? failedUnits : observedNotReady).join(', ')}.`;
      return { kind: 'failed', notReady: observedNotReady, detail };
    }
    if (wait === 'expired') {
      return notReadyOrIdle();
    }
  }
  const drain = (status.drain as { requested?: unknown } | undefined)?.requested === true;
  return { kind: 'starting', waitingWork: drain && applying, notReady };
}

/**
 * Whether a startup-class read failure (a 503 from a service) is an Apply restart the view should wait for, rather
 * than a normal error. Pure, and read from the cached status only: it never fetches.
 *
 * - Launching here, or the apply unit running: the restart is in progress, so any startup failure waits.
 * - Otherwise the services' own view decides: `starting` waits. `ready` waits only for `runtime_not_ready` (the catalog
 *   is still loading after the restart). Everything else is a normal error: `failed`, `timedOut`, `idle`, and
 *   `memory_unavailable` once every service is observed ready (it is unrelated to the restart).
 * `engram` is the cached Engram observation; `unknown` is never ready and never a timeout.
 */
export function startupWaiting(
  status: StatusResponse | undefined,
  engram: EngramObservation,
  launching: boolean,
  code: string,
): boolean {
  if (launching) {
    return true;
  }
  if (status === undefined) {
    return false;
  }
  if (RUNNING_UNIT_STATES.has(applyUnitState(status)) && applyWait(status) !== null) {
    return true;
  }
  const view = startupView(status, engram);
  if (view.kind === 'starting') {
    return true;
  }
  return view.kind === 'ready' && code === 'runtime_not_ready';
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
    // An errored status read keeps its retained data, which is not current: it counts as unknown, as Engram does.
    const statusState = queryClient.getQueryState(STATUS_KEY);
    const status = statusState?.status === 'success' ? queryClient.getQueryData<StatusResponse>(STATUS_KEY) : undefined;
    const engram = queryClient.getQueryState(ENGRAM_KEY);
    const observation: EngramObservation = engram?.status === 'success' && engram.data !== undefined
      ? engramObservation({ isSuccess: true, data: engram.data as { state: string } })
      : 'unknown';
    return startupWaiting(status, observation, launching, code);
  });
}

/** A service's systemd unit state from its status section, or 'unknown' when it could not be read. */
function unitOf(section: unknown): string {
  const state = (section as { unit?: { state?: unknown } } | undefined)?.unit?.state;
  return typeof state === 'string' ? state : 'unknown';
}
