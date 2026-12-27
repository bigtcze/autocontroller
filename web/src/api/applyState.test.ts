import { describe, expect, it } from 'vitest';
import type { StatusResponse } from './client';
import { QueryClient } from '@tanstack/react-query';
import { acceptApply, applyView, clearCoveredSave, establishBaseline, markApplyNeeded, APPLY_INTENT_KEY, type ApplyIntent } from './applyState';

const IDLE: ApplyIntent = { awaiting: false, seq: 0, baseline: null, launched: false, readsAtSave: 0 };
const LAUNCHED: ApplyIntent = { awaiting: false, seq: 0, baseline: null, launched: true, readsAtSave: 0 };

function status(overrides: Record<string, unknown> = {}): StatusResponse {
  return {
    version: '1.2.3',
    controller: { running: true, unit: { state: 'active' } },
    runtime: { live: true, unit: { state: 'active' } },
    web: { unit: { state: 'active' } },
    drain: { requested: false },
    pending: { config: false, roles: false, providers: false },
    apply: { record: null, unit: { state: 'inactive' } },
    projects: {},
    ...overrides,
  } as unknown as StatusResponse;
}

const APPLIED = { status: 'applied', message: 'Applied 2 changes.', at: '2026-12-26T10:00:00Z' };
const FAILED = { status: 'failed', message: 'systemd refused the unit.', at: '2026-12-26T09:00:00Z' };

/** A QueryClient whose status query has the given snapshot cached and a completed-read count of `reads`. */
function clientWithStatus(snapshot: StatusResponse | undefined, reads = 1) {
  const client = new QueryClient();
  if (snapshot !== undefined) {
    for (let i = 0; i < reads; i += 1) {
      client.setQueryData(['status'], snapshot);
    }
  }
  return client;
}

describe('apply intent (save sequence and baseline)', () => {
  const FINISHED = status({ apply: { record: APPLIED, unit: { state: 'inactive' } } });

  it.each([
    // A save with no cached status, after an apply already finished: the stale finished record must not clear it.
    { label: 'no cached status', cached: undefined },
    // The save is made while the cached snapshot is the finished apply: the same record is not an outside apply.
    { label: 'cached finished apply', cached: FINISHED },
  ])('keeps the prompt for a save after a finished apply until a read after the save confirms it ($label)', ({ cached }) => {
    const client = clientWithStatus(cached);
    markApplyNeeded(client);
    clearCoveredSave(client, FINISHED);
    expect(client.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)?.awaiting).toBe(true);
    // A read that completed after the save, with no apply active, establishes the baseline (the finished record).
    client.setQueryData(['status'], FINISHED);
    establishBaseline(client, FINISHED, client.getQueryState(['status'])!.dataUpdateCount, false);
    expect(client.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)?.baseline).toBe(String(APPLIED.at));
    // Clearing still needs a record newer than that baseline.
    clearCoveredSave(client, FINISHED);
    expect(client.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)?.awaiting).toBe(true);
  });

  it('keeps the prompt when a save is made while this tab\'s launch is in flight, and the launch answers later', () => {
    const client = clientWithStatus(status({ pending: { config: true, roles: false, providers: false } }));
    markApplyNeeded(client);
    const clicked = client.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)!.seq;
    // A second save lands before the launch answers: its sequence is newer than the click's.
    markApplyNeeded(client);
    acceptApply(client, null, clicked);
    expect(client.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)?.awaiting).toBe(true);
  });

  it('clears the save its own launch covers when no save happened since the click', () => {
    const client = clientWithStatus(status({ pending: { config: true, roles: false, providers: false } }));
    markApplyNeeded(client);
    const clicked = client.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)!.seq;
    acceptApply(client, null, clicked);
    expect(client.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)?.awaiting).toBe(false);
  });

  it.each([
    // An unreadable unit cannot prove the apply finished, so it keeps the prompt.
    { label: 'unknown unit state', unit: { state: 'unknown' } },
    // A unit still running is not a finished apply.
    { label: 'unit still active', unit: { state: 'active' } },
  ])('does not clear the prompt for a record that is not proven finished ($label)', ({ unit }) => {
    const client = clientWithStatus(status(), 1);
    markApplyNeeded(client);
    // The baseline is set from a rest-state read after the save (its completed count is past the save's).
    establishBaseline(client, status({ apply: { record: null, unit: { state: 'inactive' } } }), 2, false);
    expect(client.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)?.baseline).toBe(null);
    clearCoveredSave(client, status({ apply: { record: APPLIED, unit } }));
    expect(client.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)?.awaiting).toBe(true);
  });

  it('does not take a baseline while this tab\'s Apply is in flight, even from a read after the save', () => {
    // Verifier case: a save is made while this tab's POST is in flight. A rest-state read that completes after the save
    // must not become the baseline, or the launch's own record could be mistaken for an outside one.
    const client = clientWithStatus(status(), 1);
    markApplyNeeded(client);
    establishBaseline(client, status({ apply: { record: null, unit: { state: 'inactive' } } }), 2, true);
    expect(client.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)?.baseline).toBeUndefined();
  });

  it('does not take a baseline from a read that completed before the save', () => {
    const client = clientWithStatus(status(), 3);
    markApplyNeeded(client);
    establishBaseline(client, status({ apply: { record: null, unit: { state: 'inactive' } } }), 3, false);
    expect(client.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)?.baseline).toBeUndefined();
  });

  it('keeps the baseline of a launch in progress when a save is made during it', () => {
    const client = clientWithStatus(status({ pending: { config: true, roles: false, providers: false } }));
    markApplyNeeded(client);
    acceptApply(client, 'old', client.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)!.seq);
    markApplyNeeded(client);
    expect(client.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)?.baseline).toBe('old');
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
    const launched: ApplyIntent = { awaiting: false, seq: 0, launched: true, baseline: 'old', readsAtSave: 0 };
    expect(applyView(status({ apply: { record: APPLIED, unit: { state: 'inactive' } } }), launched)).toEqual({
      kind: 'done', message: 'Applied 2 changes.',
    });
    // The same record as before the launch is not this apply's outcome.
    const same: ApplyIntent = { awaiting: false, seq: 0, launched: true, baseline: String(APPLIED.at), readsAtSave: 0 };
    expect(applyView(status({ apply: { record: APPLIED, unit: { state: 'inactive' } } }), same).kind).toBe('noOutcome');
  });

  it('never reports success when the unit state is unreadable after a launch', () => {
    const launched: ApplyIntent = { awaiting: false, seq: 0, launched: true, baseline: null, readsAtSave: 0 };
    expect(applyView(status({ apply: { record: APPLIED, unit: { state: 'unknown' } } }), launched).kind).toBe('unknown');
  });

  it('shows a fresh failure with its message while the controller is not settled, as after a reload', () => {
    const launched: ApplyIntent = { awaiting: false, seq: 0, launched: true, baseline: String(APPLIED.at), readsAtSave: 0 };
    const stopped = status({ controller: { running: false }, apply: { record: FAILED, unit: { state: 'inactive' } } });
    expect(applyView(stopped, launched)).toEqual({ kind: 'failed', message: 'systemd refused the unit.' });
  });

  it('keeps a fresh failure of an apply launched here visible even when the controller is settled', () => {
    const launched: ApplyIntent = { awaiting: false, seq: 0, launched: true, baseline: String(APPLIED.at), readsAtSave: 0 };
    const settled = status({ apply: { record: FAILED, unit: { state: 'inactive' } } });
    expect(applyView(settled, launched)).toEqual({ kind: 'failed', message: 'systemd refused the unit.' });
  });

  it('keeps an old failure visible after a reload until the controller is settled', () => {
    const stopped = status({ controller: { running: false }, apply: { record: FAILED, unit: { state: 'inactive' } } });
    expect(applyView(stopped, IDLE).kind).toBe('failed');
    const settled = status({ apply: { record: FAILED, unit: { state: 'inactive' } } });
    expect(applyView(settled, IDLE).kind).toBe('idle');
  });

  it('says an unrecorded launch has no outcome, and a dangling applying record is interrupted', () => {
    const launched: ApplyIntent = { awaiting: false, seq: 0, launched: true, baseline: null, readsAtSave: 0 };
    expect(applyView(status({ pending: { config: false, roles: false, providers: true } }), launched).kind).toBe('noOutcome');
    expect(applyView(status({ apply: { record: { status: 'applying', message: '', at: 'x' }, unit: { state: 'inactive' } } }), IDLE).kind)
      .toBe('interrupted');
  });
});
