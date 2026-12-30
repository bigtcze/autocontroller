import { describe, expect, it } from 'vitest';
import type { StatusResponse } from './client';
import { QueryClient } from '@tanstack/react-query';
import {
  acceptApply, applyView, clearCoveredSave, currentSaveSeq, establishCover, markApplyNeeded, recordKey, restartPending, restartRelevant, settledRecordKey, startupView, startupWaiting, APPLY_INTENT_KEY,
  STAMP_KEY, type ApplyIntent, type EngramObservation, type StartupView,
} from './applyState';

const IDLE: ApplyIntent = { awaiting: false, seq: 0, cover: undefined, launched: false, baseline: null, settled: null };
const LAUNCHED: ApplyIntent = { awaiting: false, seq: 0, cover: undefined, launched: true, baseline: null, settled: null };

function status(overrides: Record<string, unknown> = {}): StatusResponse {
  return {
    version: '1.2.3',
    controller: { running: true, health: 'healthy', unit: { state: 'active' } },
    runtime: { live: true, health: 'healthy', unit: { state: 'active' } },
    web: { unit: { state: 'active' } },
    drain: { requested: false },
    pending: { config: false, roles: false, providers: false },
    apply: { record: null, unit: { state: 'inactive' } },
    projects: {},
    ...overrides,
  } as unknown as StatusResponse;
}

/** A status snapshot stamped with the save sequence its read started under (what useStatus's queryFn does). */
function stamped(seq: number, overrides: Record<string, unknown> = {}): StatusResponse {
  return { ...status(overrides), [STAMP_KEY]: seq } as unknown as StatusResponse;
}

const APPLIED = { status: 'applied', message: 'Applied 2 changes.', at: '2026-12-26T10:00:00Z' };
const FAILED = { status: 'failed', message: 'systemd refused the unit.', at: '2026-12-26T09:00:00Z' };

/** The intent stored in this client. */
function intentOf(client: QueryClient): ApplyIntent {
  return client.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)!;
}

describe('apply intent: save cover and launch baseline', () => {
  it('a save resets only the cover: an Apply in progress keeps the record it compares against', () => {
    // A save made during this tab's launch must not discard that launch's baseline.
    const client = new QueryClient();
    markApplyNeeded(client);
    acceptApply(client, 'old', intentOf(client).seq);
    markApplyNeeded(client);
    expect(intentOf(client)).toMatchObject({ awaiting: true, launched: true, baseline: 'old', cover: undefined });
  });

  // A read that started before the latest save must not establish the cover, even when it answers after the save with a
  // finished apply. Its stamp is the older sequence. A snapshot with no stamp (never read through useStatus) is not
  // eligible either.
  it.each([
    // A read started before the save, answering after it with a finished apply.
    { label: 'pre-save stamp', snapshot: stamped(0, { apply: { record: APPLIED, unit: { state: 'inactive' } } }) },
    // The same read with no stamp at all.
    { label: 'no stamp', snapshot: status({ apply: { record: APPLIED, unit: { state: 'inactive' } } }) },
  ])('a status read that cannot prove it started after the save does not establish the cover ($label)', ({ snapshot }) => {
    const client = new QueryClient();
    markApplyNeeded(client);
    establishCover(client, snapshot, false);
    expect(intentOf(client).cover).toBeUndefined();
    clearCoveredSave(client, snapshot);
    expect(intentOf(client).awaiting).toBe(true);
  });

  it('a read started after the save establishes the cover; a later record different from it clears the prompt', () => {
    const client = new QueryClient();
    markApplyNeeded(client);
    establishCover(client, stamped(currentSaveSeq(client), { apply: { record: null, unit: { state: 'inactive' } } }), false);
    expect(intentOf(client).cover).toBe(null);
    // A live-stream snapshot carries no stamp, so it may be older than the cover: it does not clear.
    clearCoveredSave(client, status({ apply: { record: APPLIED, unit: { state: 'inactive' } } }));
    expect(intentOf(client).awaiting).toBe(true);
    clearCoveredSave(client, stamped(currentSaveSeq(client), { apply: { record: APPLIED, unit: { state: 'inactive' } } }));
    expect(intentOf(client).awaiting).toBe(false);
  });

  it('a finished apply that began after the save clears it, after a failed launch here and a saved fix', () => {
    // The failed launch (accepted, then a failed record), the operator saves a fix, then a CLI apply that started after
    // the save succeeds. The prompt must clear although this tab launched an earlier apply.
    const client = new QueryClient();
    markApplyNeeded(client);
    acceptApply(client, null, intentOf(client).seq);
    markApplyNeeded(client);
    establishCover(client, stamped(currentSaveSeq(client), { apply: { record: FAILED, unit: { state: 'inactive' } } }), false);
    expect(intentOf(client).cover).toBe(String(FAILED.at));
    clearCoveredSave(client, stamped(currentSaveSeq(client), { apply: { record: APPLIED, unit: { state: 'inactive' } } }));
    expect(intentOf(client).awaiting).toBe(false);
  });

  it('a save with an adopted apply in progress clears when that apply then succeeds', () => {
    // Cover t0, a CLI apply seen running at t1 (adopted: launched, baseline t1), then applied at t2 with every flag false.
    const client = new QueryClient();
    markApplyNeeded(client);
    establishCover(client, stamped(currentSaveSeq(client), { apply: { record: APPLIED, unit: { state: 'inactive' } } }), false);
    expect(intentOf(client).cover).toBe(String(APPLIED.at));
    client.setQueryData<ApplyIntent>(APPLY_INTENT_KEY, (previous) => ({ ...previous!, launched: true, baseline: 't1' }));
    clearCoveredSave(client, stamped(currentSaveSeq(client), { apply: { record: { status: 'applied', message: 'ok', at: 't2' }, unit: { state: 'inactive' } } }));
    expect(intentOf(client).awaiting).toBe(false);
  });

  it.each([
    // An unreadable unit cannot prove the apply finished.
    { label: 'unknown unit state', unit: { state: 'unknown' } },
    // A unit still running is not a finished apply.
    { label: 'unit still active', unit: { state: 'active' } },
  ])('does not clear the prompt for a record that is not proven finished ($label)', ({ unit }) => {
    const client = new QueryClient();
    markApplyNeeded(client);
    establishCover(client, stamped(currentSaveSeq(client), { apply: { record: null, unit: { state: 'inactive' } } }), false);
    clearCoveredSave(client, stamped(currentSaveSeq(client), { apply: { record: APPLIED, unit } }));
    expect(intentOf(client).awaiting).toBe(true);
  });

  it('does not establish the cover while this tab\'s Apply is in flight', () => {
    const client = new QueryClient();
    markApplyNeeded(client);
    establishCover(client, stamped(currentSaveSeq(client), { apply: { record: null, unit: { state: 'inactive' } } }), true);
    expect(intentOf(client).cover).toBeUndefined();
  });

  it('a launch that answers after a save keeps its prompt; a launch with no save since the click clears its own', () => {
    const client = new QueryClient();
    markApplyNeeded(client);
    const clicked = intentOf(client).seq;
    markApplyNeeded(client);
    acceptApply(client, null, clicked);
    expect(intentOf(client).awaiting).toBe(true);
    const own = new QueryClient();
    markApplyNeeded(own);
    acceptApply(own, null, intentOf(own).seq);
    expect(intentOf(own).awaiting).toBe(false);
  });
});

describe('applyView', () => {
  it('reads an absent or malformed status as unknown, never as success', () => {
    expect(applyView(undefined, LAUNCHED).kind).toBe('unknown');
    expect(applyView(status({ pending: 'nope' }), LAUNCHED).kind).toBe('unknown');
  });

  it('shows nothing when no change is pending and nothing was launched', () => {
    expect(applyView(status(), IDLE).kind).toBe('idle');
  });

  it('asks for Apply when a pending flag is true, and treats unknown as not done', () => {
    expect(applyView(status({ pending: { config: 'unknown', roles: false, providers: true } }), IDLE).kind).toBe('needed');
    expect(applyView(status({ pending: { config: 'unknown', roles: false, providers: 'unknown' } }), IDLE).kind).toBe('idle');
  });

  it('asks for Apply after a save even when the server flags read false', () => {
    expect(applyView(status(), { ...IDLE, awaiting: true }).kind).toBe('needed');
  });

  it('is running while the unit is active, and blocks a second submit', () => {
    expect(applyView(status({ apply: { record: null, unit: { state: 'activating' } } }), LAUNCHED).kind).toBe('running');
    expect(applyView(status({ apply: { record: { status: 'applying', message: '', at: 't1' }, unit: { state: 'unknown' } } }), LAUNCHED).kind)
      .toBe('running');
  });

  it('is success only for a record that changed from the launch baseline', () => {
    const launched: ApplyIntent = { awaiting: false, seq: 0, cover: undefined, launched: true, baseline: 'old', settled: null };
    expect(applyView(status({ apply: { record: APPLIED, unit: { state: 'inactive' } } }), launched)).toEqual({
      kind: 'done', message: 'Applied 2 changes.',
    });
    // The same record as before the launch is not this apply's outcome.
    const same: ApplyIntent = { awaiting: false, seq: 0, cover: undefined, launched: true, baseline: String(APPLIED.at), settled: null };
    expect(applyView(status({ apply: { record: APPLIED, unit: { state: 'inactive' } } }), same).kind).toBe('noOutcome');
  });

  it('never reports success when the unit state is unreadable after a launch', () => {
    const launched: ApplyIntent = { awaiting: false, seq: 0, cover: undefined, launched: true, baseline: null, settled: null };
    expect(applyView(status({ apply: { record: APPLIED, unit: { state: 'unknown' } } }), launched).kind).toBe('unknown');
  });

  it('shows a fresh failure with its message while the controller is not settled, as after a reload', () => {
    const launched: ApplyIntent = { awaiting: false, seq: 0, cover: undefined, launched: true, baseline: String(APPLIED.at), settled: null };
    const stopped = status({ controller: { running: false, health: 'unknown', unit: { state: 'inactive' } }, apply: { record: FAILED, unit: { state: 'inactive' } } });
    expect(applyView(stopped, launched)).toEqual({ kind: 'failed', message: 'systemd refused the unit.' });
  });

  it('keeps a fresh failure of an apply launched here visible even when the controller is settled', () => {
    const launched: ApplyIntent = { awaiting: false, seq: 0, cover: undefined, launched: true, baseline: String(APPLIED.at), settled: null };
    const settled = status({ apply: { record: FAILED, unit: { state: 'inactive' } } });
    expect(applyView(settled, launched)).toEqual({ kind: 'failed', message: 'systemd refused the unit.' });
  });

  it('keeps an old failure visible after a reload until the controller is settled', () => {
    const stopped = status({ controller: { running: false, health: 'unknown', unit: { state: 'inactive' } }, apply: { record: FAILED, unit: { state: 'inactive' } } });
    expect(applyView(stopped, IDLE).kind).toBe('failed');
    const settled = status({ apply: { record: FAILED, unit: { state: 'inactive' } } });
    expect(applyView(settled, IDLE).kind).toBe('idle');
  });

  it('says an unrecorded launch has no outcome, and a dangling applying record is interrupted', () => {
    const launched: ApplyIntent = { awaiting: false, seq: 0, cover: undefined, launched: true, baseline: null, settled: null };
    expect(applyView(status({ pending: { config: false, roles: false, providers: true } }), launched).kind).toBe('noOutcome');
    expect(applyView(status({ apply: { record: { status: 'applying', message: '', at: 'x' }, unit: { state: 'inactive' } } }), IDLE).kind)
      .toBe('interrupted');
  });
});

/** A snapshot with the services as given, the apply record and unit, and the server's wait (#288). */
function restart(options: {
  record?: { status: 'applying' | 'applied' | 'failed'; message: string; at: string } | null;
  unit?: string;
  wait?: 'pending' | 'expired' | null;
  controller?: Record<string, unknown>;
  runtime?: Record<string, unknown>;
}): StatusResponse {
  const healthy = { running: true, health: 'healthy', unit: { state: 'active' } };
  return status({
    controller: options.controller ?? healthy,
    runtime: options.runtime ?? { live: true, health: 'healthy', unit: { state: 'active' } },
    apply: { record: options.record ?? null, unit: { state: options.unit ?? 'inactive' }, wait: options.wait ?? null },
  });
}

const RECENT = { status: 'applied', message: 'Applied 2 changes.', at: 't-now' } as const;

describe('startupView (#288)', () => {
  it('applying with controller and runtime both inactive is a restart in progress, not ready', () => {
    // Nothing is required, so no service is awaited. That is not readiness: the restart is still running. The list is
    // empty, so the bar must not print a "starting: " line naming nothing.
    const view = startupView(restart({
      record: { ...RECENT, status: 'applying' }, unit: 'activating', wait: 'pending',
      controller: { running: false, health: 'unknown', unit: { state: 'inactive' } },
      runtime: { live: false, health: 'unknown', unit: { state: 'inactive' } },
    }), 'unknown');
    expect(view).toEqual({ kind: 'starting', notReady: [] });
  });

  it('a finished, healthy restart is ready: nothing is listed as starting', () => {
    expect(startupView(restart({ record: RECENT, wait: 'pending' }), 'healthy')).toEqual({ kind: 'ready' });
  });

  it('a killed apply (record applying, unit stopped, services healthy) is idle, so the bar keeps its interrupted Retry', () => {
    expect(startupView(restart({ record: { ...RECENT, status: 'applying' }, wait: 'pending' }), 'healthy')).toEqual({ kind: 'idle' });
  });

  it('an unanswered Engram read is never a timeout, even after the wait expired', () => {
    expect(startupView(restart({ record: RECENT, wait: 'expired' }), 'unknown')).toEqual({ kind: 'idle' });
  });

  it('an expired applied record names only the services observed not ready, as a not-ready line (no wait)', () => {
    const view = startupView(restart({
      record: RECENT, wait: 'expired', controller: { running: false, health: 'unknown', unit: { state: 'activating' } },
    }), 'healthy');
    expect(view).toEqual({ kind: 'notReady', notReady: ['controller'] });
  });

  it('a unit that was failed before a new apply starts is not a failure while that apply runs', () => {
    // A just-written `applying` record is inside its wait (the server reports `pending`), as in the real flow.
    const view = startupView(restart({
      record: { ...RECENT, status: 'applying' }, unit: 'activating', wait: 'pending',
      controller: { running: false, health: 'unknown', unit: { state: 'failed' } },
    }), 'unknown');
    expect(view.kind).toBe('starting');
    expect(view.kind === 'starting' && view.notReady).toContain('controller');
  });

  it('a failed record is idle for the views: applyView shows its message and Retry', () => {
    const view = startupView(restart({
      record: { status: 'failed', message: 'The controller did not start.', at: 't2' },
      controller: { running: false, health: 'unknown', unit: { state: 'failed' } },
    }), 'healthy');
    expect(view).toEqual({ kind: 'idle' });
  });

  it('an old expired record under a new running apply is a wait', () => {
    // The unit runs before its `applying` record is written, so the older record's `expired` wait does not apply.
    const view = startupView(restart({
      record: RECENT, unit: 'activating', wait: 'expired',
      controller: { running: false, health: 'unknown', unit: { state: 'activating' } },
    }), 'unknown');
    expect(view.kind).toBe('starting');
  });

  it('stopped services (controller and runtime inactive) are never awaited', () => {
    const view = startupView(restart({
      record: RECENT, wait: 'pending',
      controller: { running: false, health: 'unknown', unit: { state: 'inactive' } },
      runtime: { live: false, health: 'unknown', unit: { state: 'inactive' } },
    }), 'healthy');
    expect(view).toEqual({ kind: 'ready' });
  });
});

describe('startupWaiting: what the views wait for (#288)', () => {
  const HEALTHY = { running: true, health: 'healthy', unit: { state: 'active' } };
  const RUNTIME_OK = { live: true, health: 'healthy', unit: { state: 'active' } };

  it('after a runtime-only apply, the memory store is not awaited: its own error shows', () => {
    const stopped = { running: false, health: 'unknown', unit: { state: 'inactive' } };
    const after = (restarted: string[], unit = 'inactive') => restart({
      record: { ...RECENT, restarted } as typeof RECENT, unit, wait: 'pending', controller: stopped,
      runtime: { live: false, health: 'unknown', unit: { state: 'active' } },
    });
    expect(startupView(after(['runtime']), 'healthy')).toEqual({ kind: 'starting', notReady: ['runtime'] });
    expect(startupWaiting(after(['runtime']), 'other', false, 'memory_unavailable')).toBe(false);
    expect(startupWaiting(after(['runtime']), 'healthy', false, 'memory_unavailable')).toBe(false);
    expect(startupWaiting(after(['runtime']), 'other', false, 'runtime_unavailable')).toBe(true);
    // While the apply unit still runs, the lifecycle lock makes Memory answer 503: it waits.
    expect(startupWaiting(after(['runtime'], 'activating'), 'other', false, 'memory_unavailable')).toBe(true);
  });

  it('after applied, a failed Engram is a real failure: views do not wait (not "starting")', () => {
    const snap = restart({ record: RECENT, wait: 'pending' });
    expect(startupWaiting(snap, 'failed', false, 'memory_unavailable')).toBe(false);
    expect(startupWaiting(snap, 'failed', false, 'runtime_unavailable')).toBe(false);
  });

  it('after applied, a failed runtime unit is a real failure: views do not wait', () => {
    const snap = restart({ record: RECENT, wait: 'pending', runtime: { live: false, health: 'unknown', unit: { state: 'failed' } } });
    expect(startupWaiting(snap, 'unknown', false, 'runtime_unavailable')).toBe(false);
  });

  it('a killed apply (record applying, unit inactive) does not make views wait for ten minutes', () => {
    const snap = restart({ record: { ...RECENT, status: 'applying' }, wait: 'pending', controller: { running: false, health: 'unknown', unit: { state: 'inactive' } }, runtime: { live: false, health: 'unknown', unit: { state: 'inactive' } } });
    expect(startupWaiting(snap, 'unknown', false, 'runtime_unavailable')).toBe(false);
  });

  it('once every service is observed ready, an unrelated memory_unavailable is a normal error, even within 5 minutes', () => {
    const snap = restart({ record: RECENT, wait: 'pending', controller: HEALTHY, runtime: RUNTIME_OK });
    expect(startupWaiting(snap, 'healthy', false, 'memory_unavailable')).toBe(false);
  });

  it('after ready, runtime_not_ready (catalog still loading after the restart) keeps waiting', () => {
    const snap = restart({ record: RECENT, wait: 'pending', controller: HEALTHY, runtime: RUNTIME_OK });
    expect(startupWaiting(snap, 'healthy', false, 'runtime_not_ready')).toBe(true);
  });

  it('while the apply unit runs, a startup failure waits', () => {
    const snap = restart({ record: RECENT, unit: 'activating', wait: 'pending', controller: { running: false, health: 'unknown', unit: { state: 'activating' } } });
    expect(startupWaiting(snap, 'unknown', false, 'runtime_unavailable')).toBe(true);
  });

  it('launching here waits, even before any status arrives', () => {
    expect(startupWaiting(undefined, 'unknown', true, 'runtime_unavailable')).toBe(true);
  });

  it('a timeout is a normal error, not a wait', () => {
    const snap = restart({ record: RECENT, wait: 'expired', controller: { running: false, health: 'unknown', unit: { state: 'activating' } } });
    expect(startupWaiting(snap, 'unknown', false, 'runtime_unavailable')).toBe(false);
  });
});

describe('startupView expected results by rule (#288)', () => {
  // Each row: record, wait, apply unit, controller, Engram, and the expected kind. Runtime is active and live.
  const ACTIVE_RUNTIME = { live: true, health: 'healthy', unit: { state: 'active' } };
  const DOWN_RUNTIME = { live: false, health: 'unknown', unit: { state: 'active' } };
  const OK = { running: true, health: 'healthy', unit: { state: 'active' } };
  const DOWN = { running: false, health: 'unknown', unit: { state: 'activating' } };
  const FAILED = { running: false, health: 'unknown', unit: { state: 'failed' } };
  type Row = {
    name: string; record: 'applying' | 'applied' | 'failed' | null; wait: 'pending' | 'expired' | null; unit: string;
    controller: Record<string, unknown>; engram: EngramObservation; expected: StartupView['kind'];
  };
  const rows: Row[] = [
    // A failed record is idle, whatever is observed.
    { name: 'failed, controller down', record: 'failed', wait: null, unit: 'inactive', controller: DOWN, engram: 'unknown', expected: 'idle' },
    { name: 'failed, controller failed', record: 'failed', wait: null, unit: 'inactive', controller: FAILED, engram: 'failed', expected: 'idle' },
    // Applying waits only with a running unit and a pending wait.
    { name: 'applying, pending, controller down', record: 'applying', wait: 'pending', unit: 'activating', controller: DOWN, engram: 'unknown', expected: 'starting' },
    { name: 'applying, pending, all ready', record: 'applying', wait: 'pending', unit: 'active', controller: OK, engram: 'healthy', expected: 'ready' },
    { name: 'applying, expired, controller down', record: 'applying', wait: 'expired', unit: 'activating', controller: DOWN, engram: 'unknown', expected: 'notReady' },
    { name: 'applying, expired, Engram unknown only', record: 'applying', wait: 'expired', unit: 'activating', controller: OK, engram: 'unknown', expected: 'idle' },
    { name: 'applying, unit stopped (killed)', record: 'applying', wait: 'pending', unit: 'inactive', controller: DOWN, engram: 'unknown', expected: 'idle' },
    // Applied waits only while pending, and a failed required service is a failure.
    { name: 'applied, pending, controller down', record: 'applied', wait: 'pending', unit: 'inactive', controller: DOWN, engram: 'unknown', expected: 'starting' },
    { name: 'applied, pending, controller failed', record: 'applied', wait: 'pending', unit: 'inactive', controller: FAILED, engram: 'failed', expected: 'failed' },
    { name: 'applied, expired, controller down', record: 'applied', wait: 'expired', unit: 'inactive', controller: DOWN, engram: 'unknown', expected: 'notReady' },
    { name: 'applied, expired, Engram failed only', record: 'applied', wait: 'expired', unit: 'inactive', controller: OK, engram: 'failed', expected: 'notReady' },
    { name: 'applied, null wait, controller down', record: 'applied', wait: null, unit: 'inactive', controller: DOWN, engram: 'unknown', expected: 'idle' },
    // Stopped and absent records never wait.
    { name: 'no record, controller down', record: null, wait: null, unit: 'inactive', controller: DOWN, engram: 'unknown', expected: 'idle' },
  ];

  for (const row of rows) {
    it(row.name, () => {
      const record = row.record === null ? null : { status: row.record, message: 'm', at: 't' };
      const snap = restart({
        record, wait: row.wait, unit: row.unit,
        controller: row.controller,
        runtime: row.unit === 'inactive' ? { live: false, health: 'unknown', unit: { state: 'inactive' } } : ACTIVE_RUNTIME,
      });
      expect(startupView(snap, row.engram).kind).toBe(row.expected);
    });
  }

  it('a runtime that is active but not live, after applied with a pending wait, is starting', () => {
    const snap = restart({ record: RECENT, wait: 'pending', controller: OK, runtime: DOWN_RUNTIME });
    expect(startupView(snap, 'healthy').kind).toBe('starting');
  });
});

describe('settled latch and Engram gate (#288)', () => {
  const APPLIED_OLD = { record: { status: 'applied', message: 'Applied 1 change.', at: 't-old' }, unit: { state: 'inactive' }, wait: 'pending' };
  const HEALTHY_ENGRAM: EngramObservation = 'healthy';

  it('a settled applied record never produces starting or not-ready again, even inside its wait', () => {
    const key = settledRecordKey(status({ apply: APPLIED_OLD }), HEALTHY_ENGRAM);
    expect(key).toBe('t-old');
    // The controller goes down later in the same record window: the latched record stays ready in the views.
    const later = status({ controller: { running: false, health: 'unknown', unit: { state: 'activating' } }, apply: APPLIED_OLD });
    expect(startupView(later, 'unknown', key).kind).toBe('ready');
    expect(startupView(later, 'unknown', null).kind).toBe('starting');
    expect(restartRelevant(later, false, key)).toBe(false);
    expect(restartRelevant(later, false, null)).toBe(true);
  });

  it('a settled record stops the 2 s status polling even while its wait is still pending', () => {
    const key = settledRecordKey(status({ apply: APPLIED_OLD }), HEALTHY_ENGRAM);
    expect(key).toBe('t-old');
    expect(restartPending(status({ apply: APPLIED_OLD }), false, key)).toBe(false);
    expect(restartPending(status({ apply: APPLIED_OLD }), false, null)).toBe(true);
    // A settled record with a unit still running is a restart in progress: that still polls fast.
    expect(restartPending(status({ apply: { ...APPLIED_OLD, unit: { state: 'activating' } } }), false, key)).toBe(true);
  });

  it('after every service is ready, the apply unit still running with applying keeps Memory waiting', () => {
    // lifecycle.lock is held until `applied` is written, so every service can be ready while Memory still answers 503.
    const applying = status({
      apply: { record: { status: 'applying', message: 'applying', at: 't2' }, unit: { state: 'activating' }, wait: 'pending' },
    });
    expect(startupWaiting(applying, 'healthy', false, 'memory_unavailable', null)).toBe(true);
    expect(startupWaiting(applying, 'healthy', false, 'runtime_not_ready', null)).toBe(true);
  });

  it('a settled record no longer keeps the bar polling Engram', () => {
    const key = settledRecordKey(status({ apply: APPLIED_OLD }), HEALTHY_ENGRAM);
    expect(restartRelevant(status({ apply: APPLIED_OLD }), false, key)).toBe(false);
    expect(restartRelevant(status({ apply: APPLIED_OLD }), false, null)).toBe(true);
  });

  it('an expired wait returns the status to the normal cadence, while Engram stays on', () => {
    const expired = status({ apply: { record: { status: 'applied', message: 'a', at: 't' }, unit: { state: 'inactive' }, wait: 'expired' } });
    expect(restartPending(expired, false)).toBe(false);
    expect(restartRelevant(expired, false, null)).toBe(true);
    const pending = status({ apply: { record: { status: 'applied', message: 'a', at: 't' }, unit: { state: 'inactive' }, wait: 'pending' } });
    expect(restartPending(pending, false)).toBe(true);
    expect(restartPending(undefined, true)).toBe(true);
  });

  it('a recovery after an expired record re-reads Engram: the gate follows the record, not a cached unknown', () => {
    // `expired` is a non-null wait (the server keeps it up to 1 h), so the gate stays on until the record settles.
    const expired = status({ apply: { record: { status: 'applied', message: 'a', at: 't' }, unit: { state: 'inactive' }, wait: 'expired' } });
    expect(restartRelevant(expired, false, null)).toBe(true);
    expect(restartRelevant(expired, false, recordKey(expired))).toBe(false);
    const pendingAgain = status({ apply: { record: { status: 'applied', message: 'a', at: 't2' }, unit: { state: 'inactive' }, wait: 'pending' } });
    expect(restartRelevant(pendingAgain, false, null)).toBe(true);
  });
});

describe('a finished Apply is waited for only as far as it restarted services (#288)', () => {
  const after = (restarted: string[] | undefined, unit = 'inactive') => status({
    controller: { running: false, health: 'unknown', unit: { state: 'failed' } },
    runtime: { live: false, health: 'unknown', unit: { state: 'failed' } },
    apply: {
      record: { status: 'applied', message: 'the controller is not running and the runtime is inactive; config applies at the next start (`autocontroller start`)', at: 't2', restarted },
      unit: { state: unit },
      wait: 'pending',
    },
  });

  it('nothing restarted: a failed controller is not a start failure of this Apply', () => {
    expect(startupView(after([]), 'other')).toEqual({ kind: 'ready' });
  });

  it('only the runtime restarted: the controller and Engram are not waited for', () => {
    expect(startupView(after(['runtime']), 'other')).toEqual({ kind: 'failed', notReady: ['runtime'], failed: ['runtime'] });
  });

  it('an older record does not narrow a newer Apply that is running', () => {
    expect(startupView(after([], 'activating'), 'other').kind).toBe('starting');
  });
});
