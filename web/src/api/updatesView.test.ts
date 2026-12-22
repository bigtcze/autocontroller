import { describe, expect, it } from 'vitest';
import type { UpdatesAvailableResponse, UpdatesStatusResponse } from './client';
import {
  actionsDisabled, availabilityKind, canOfferUpdate, isNewRecord, launchOutcome, progressState, rollbackState, runIsLive,
  type ProgressRecord,
} from './updatesView';

const IDLE: UpdatesStatusResponse = {
  installed: { tag: 'v1.3.0' },
  rollback: { available: true, tag: 'v1.2.3', state_copy: true, restore_state_possible: true },
  update_unit: { state: 'inactive' },
  lock_held: false,
  transition_pending: false,
  record: null,
  recovery: null,
} as UpdatesStatusResponse;

describe('availability', () => {
  it('reads an unavailable check as unavailable, never as up to date', () => {
    const answer = { installed: 'v1.3.0', available: null, reason: 'GitHub did not answer' } as UpdatesAvailableResponse;
    expect(availabilityKind(answer)).toBe('unavailable');
    expect(canOfferUpdate(answer)).toBeNull();
  });

  it('treats newer: null as unknown and offers nothing', () => {
    const answer = { installed: null, available: { tag: 'v1.4.0', newer: null }, reason: null } as UpdatesAvailableResponse;
    expect(availabilityKind(answer)).toBe('unknown');
    expect(canOfferUpdate(answer)).toBeNull();
  });

  it('offers an update only when newer is true', () => {
    const newer = { installed: 'v1.3.0', available: { tag: 'v1.4.0', newer: true }, reason: null } as UpdatesAvailableResponse;
    const same = { installed: 'v1.3.0', available: { tag: 'v1.3.0', newer: false }, reason: null } as UpdatesAvailableResponse;
    expect(canOfferUpdate(newer)?.tag).toBe('v1.4.0');
    expect(canOfferUpdate(same)).toBeNull();
    expect(availabilityKind(same)).toBe('current');
  });
});

describe('restore_state gating', () => {
  it('offers the explicit choice only when the server says it is possible', () => {
    expect(rollbackState(IDLE).restoreStatePossible).toBe(true);
    const copyless = { ...IDLE, rollback: { available: true, tag: 'v1.2.3', state_copy: false, restore_state_possible: false } } as UpdatesStatusResponse;
    expect(rollbackState(copyless).restoreStatePossible).toBe(false);
  });

  it('reports no rollback when no candidate is kept', () => {
    const none = { ...IDLE, rollback: { available: false, tag: null } } as UpdatesStatusResponse;
    expect(rollbackState(none).available).toBe(false);
  });
});

describe('web unit warning (#127 F5)', () => {
  const withWebUnit = (web_unit: boolean | null | undefined) =>
    ({ ...IDLE, rollback: { available: true, tag: 'v1.2.3', state_copy: false, restore_state_possible: false, web_unit } }) as UpdatesStatusResponse;

  it('warns only when the kept release is known to have no web unit', () => {
    expect(rollbackState(withWebUnit(false)).webUnitAbsent).toBe(true);
    expect(rollbackState(withWebUnit(true)).webUnitAbsent).toBe(false);
  });

  it('claims neither way when the server could not read the kept release (null) or the field is missing', () => {
    expect(rollbackState(withWebUnit(null)).webUnitAbsent).toBe(false);
    expect(rollbackState(withWebUnit(undefined)).webUnitAbsent).toBe(false);
  });
});

describe('progress records', () => {
  const OLD: ProgressRecord = { action: 'update', status: 'completed', started: '2026-12-20T10:00:00Z', to: 'v1.2.3' };
  const NEW: ProgressRecord = { action: 'update', status: 'running', started: '2026-12-22T09:00:00Z', to: 'v1.4.0' };

  it('does not show an older record as the new result', () => {
    // The launch saw OLD. A fresh read still shows OLD and the unit is gone: the run ended without a new record.
    const gone = { ...IDLE, record: OLD } as UpdatesStatusResponse;
    expect(isNewRecord(OLD, OLD)).toBe(false);
    expect(launchOutcome(OLD, true, gone)).toBe('gone');
  });

  it('shows the result only once a record of this launch exists', () => {
    const done = { ...IDLE, record: { ...NEW, status: 'completed' } } as UpdatesStatusResponse;
    expect(launchOutcome(OLD, true, done)).toBe('result');
    const running = { ...IDLE, update_unit: { state: 'active' }, record: NEW } as UpdatesStatusResponse;
    expect(launchOutcome(OLD, true, running)).toBe('waiting');
  });

  it('waits on a read that began before the launch is known to be fresh', () => {
    const gone = { ...IDLE, record: OLD } as UpdatesStatusResponse;
    expect(launchOutcome(OLD, false, gone)).toBe('waiting');
  });

  it('shows interrupted, failed, unknown and transition_pending as their own states', () => {
    expect(progressState({ status: 'interrupted' })).toBe('interrupted');
    expect(progressState({ status: 'failed' })).toBe('failed');
    expect(progressState({ status: 'unknown' })).toBe('unknown');
    expect(progressState({ status: 'something-new' })).toBe('unknown');
    expect(progressState(null)).toBeNull();
  });

  it('counts a loaded unit or a held lock as live', () => {
    expect(runIsLive({ ...IDLE, update_unit: { state: 'activating' } } as UpdatesStatusResponse)).toBe(true);
    expect(runIsLive({ ...IDLE, lock_held: true } as UpdatesStatusResponse)).toBe(true);
    expect(runIsLive(IDLE)).toBe(false);
  });

  it('counts an unknown or missing unit state as live, and no status as not live (#127 F2)', () => {
    expect(runIsLive({ ...IDLE, update_unit: { state: 'unknown' } } as UpdatesStatusResponse)).toBe(true);
    expect(runIsLive({ ...IDLE, update_unit: {} } as UpdatesStatusResponse)).toBe(true);
    expect(runIsLive(undefined)).toBe(false);
  });

  it('keeps a launch waiting while the unit is unknown and only an older record exists', () => {
    // The unit could not be read after the launch: it may be loaded, so the run is not reported as gone.
    const unknown = { ...IDLE, update_unit: { state: 'unknown' }, record: OLD } as UpdatesStatusResponse;
    expect(launchOutcome(OLD, true, unknown)).toBe('waiting');
  });

  it('keeps a launch waiting while a new record reads unknown and the unit may be live', () => {
    const newUnknown = { ...IDLE, update_unit: { state: 'unknown' }, record: { ...NEW, status: 'unknown' } } as UpdatesStatusResponse;
    expect(launchOutcome(OLD, true, newUnknown)).toBe('waiting');
  });

  it('reads an inactive unit with only an older record as gone, and a new completed or failed record as the result', () => {
    expect(launchOutcome(OLD, true, { ...IDLE, record: OLD } as UpdatesStatusResponse)).toBe('gone');
    expect(launchOutcome(OLD, true, { ...IDLE, record: { ...NEW, status: 'completed' } } as UpdatesStatusResponse)).toBe('result');
    expect(launchOutcome(OLD, true, { ...IDLE, record: { ...NEW, status: 'failed' } } as UpdatesStatusResponse)).toBe('result');
  });
});

describe('disabled states', () => {
  it('disables both actions while the unit is loaded, the lock is held, or a transition is pending', () => {
    expect(actionsDisabled(IDLE, false)).toBe(false);
    expect(actionsDisabled({ ...IDLE, update_unit: { state: 'active' } } as UpdatesStatusResponse, false)).toBe(true);
    expect(actionsDisabled({ ...IDLE, lock_held: true } as UpdatesStatusResponse, false)).toBe(true);
    expect(actionsDisabled({ ...IDLE, transition_pending: true } as UpdatesStatusResponse, false)).toBe(true);
  });

  it('disables both actions while a launch is in flight or the status is unknown', () => {
    expect(actionsDisabled(IDLE, true)).toBe(true);
    expect(actionsDisabled(undefined, false)).toBe(true);
  });
});
