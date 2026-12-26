import { describe, expect, it } from 'vitest';
import type { StatusResponse } from './client';
import { applyView, type ApplyIntent } from './applyState';

const IDLE: ApplyIntent = { awaiting: false, launched: false, baseline: null };
const LAUNCHED: ApplyIntent = { awaiting: false, launched: true, baseline: null };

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
    const launched: ApplyIntent = { awaiting: false, launched: true, baseline: 'old' };
    expect(applyView(status({ apply: { record: APPLIED, unit: { state: 'inactive' } } }), launched)).toEqual({
      kind: 'done', message: 'Applied 2 changes.',
    });
    // The same record as before the launch is not this apply's outcome.
    const same: ApplyIntent = { awaiting: false, launched: true, baseline: String(APPLIED.at) };
    expect(applyView(status({ apply: { record: APPLIED, unit: { state: 'inactive' } } }), same).kind).toBe('noOutcome');
  });

  it('never reports success when the unit state is unreadable after a launch', () => {
    const launched: ApplyIntent = { awaiting: false, launched: true, baseline: null };
    expect(applyView(status({ apply: { record: APPLIED, unit: { state: 'unknown' } } }), launched).kind).toBe('unknown');
  });

  it('shows a fresh failure with its message while the controller is not settled, as after a reload', () => {
    const launched: ApplyIntent = { awaiting: false, launched: true, baseline: String(APPLIED.at) };
    const stopped = status({ controller: { running: false }, apply: { record: FAILED, unit: { state: 'inactive' } } });
    expect(applyView(stopped, launched)).toEqual({ kind: 'failed', message: 'systemd refused the unit.' });
  });

  it('does not keep a fresh failure once the controller is settled, the same as after a reload', () => {
    const launched: ApplyIntent = { awaiting: false, launched: true, baseline: String(APPLIED.at) };
    const settled = status({ apply: { record: FAILED, unit: { state: 'inactive' } } });
    expect(applyView(settled, launched).kind).toBe('idle');
    expect(applyView(settled, IDLE).kind).toBe('idle');
  });

  it('keeps an old failure visible after a reload until the controller is settled', () => {
    const stopped = status({ controller: { running: false }, apply: { record: FAILED, unit: { state: 'inactive' } } });
    expect(applyView(stopped, IDLE).kind).toBe('failed');
    const settled = status({ apply: { record: FAILED, unit: { state: 'inactive' } } });
    expect(applyView(settled, IDLE).kind).toBe('idle');
  });

  it('says an unrecorded launch has no outcome, and a dangling applying record is interrupted', () => {
    const launched: ApplyIntent = { awaiting: false, launched: true, baseline: null };
    expect(applyView(status({ pending: { config: false, roles: false, providers: true } }), launched).kind).toBe('noOutcome');
    expect(applyView(status({ apply: { record: { status: 'applying', message: '', at: 'x' }, unit: { state: 'inactive' } } }), IDLE).kind)
      .toBe('interrupted');
  });
});
