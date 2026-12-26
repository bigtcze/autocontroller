import { describe, expect, it } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App } from '../App';
import { apiError, json, mockApi, renderApp } from '../test/render';

const SIGNED_IN = {
  'GET /api/v1/setup': () => json({ required: false }),
  'GET /api/v1/session': () => json({ authenticated: true, csrf_token: 'csrf-1' }),
  'GET /api/v1/projects': () => json({ projects: [] }),
  'GET /api/v1/engram': () => json({ state: 'healthy', problems: [], notes: [], evidence: 'current' }),
  'GET /api/v1/runtime': () => json({ version: '2.5.1', live: true }),
  'GET /api/v1/providers': () => json({ providers: [] }),
  'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }),
  'GET /api/v1/roles': () => json({ roles: {} }),
};

function status(overrides: Record<string, unknown> = {}) {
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
  };
}

const APPLY = 'Apply all pending changes';

describe('app-wide Apply bar', () => {
  it('shows nothing when no change is pending', async () => {
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(status()) });
    renderApp(<App />, '/projects');
    expect(await screen.findByRole('heading', { name: 'Projects' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: APPLY })).toBeNull();
  });

  it('asks for Apply when a status flag is pending, on any page', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status({ pending: { config: true, roles: false, providers: false } })),
    });
    renderApp(<App />, '/settings');
    expect(await screen.findByText(/Saved changes take effect after Apply/)).toBeTruthy();
    expect(screen.getAllByRole('button', { name: APPLY })).toHaveLength(1);
  });

  it('still asks for Apply when the save answers after the operator has left the page', async () => {
    // The intent is set by the hook, so the save's response is recorded even when its page has unmounted.
    let release: (() => void) | null = null;
    const answered = new Promise<void>((resolve) => { release = resolve; });
    const { calls } = mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status()),
      'GET /api/v1/settings': () => json({ revision: 'rev-9', config: { projects: [], poll_seconds: 300 } }),
      'PATCH /api/v1/settings': async () => {
        await answered;
        return json({ revision: 'rev-10', config: { projects: [], poll_seconds: 600 } });
      },
    });
    renderApp(<App />, '/settings');
    const poll = await screen.findByLabelText(/Idle check interval/);
    await userEvent.clear(poll);
    await userEvent.type(poll, '600');
    await userEvent.click(screen.getAllByRole('button', { name: 'Save' })[0]!);
    await waitFor(() => expect(calls.some((c) => c.key === 'PATCH /api/v1/settings')).toBe(true));

    // Leave before the save answers: the page unmounts, the layout bar does not.
    await userEvent.click(screen.getByRole('link', { name: 'Projects' }));
    expect(await screen.findByRole('heading', { name: 'Projects' })).toBeTruthy();
    (release as (() => void) | null)?.();
    expect(await screen.findByRole('button', { name: APPLY })).toBeTruthy();
  });

  it('keeps the prompt after navigating to another page while a change is pending', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status({ pending: { config: true, roles: false, providers: false } })),
    });
    renderApp(<App />, '/projects');
    expect(await screen.findByRole('button', { name: APPLY })).toBeTruthy();
    await userEvent.click(screen.getByRole('link', { name: 'Settings' }));
    expect(await screen.findByRole('button', { name: APPLY })).toBeTruthy();
  });

  it('never reads a failed status read as success, and offers a re-read', async () => {
    let healthy = false;
    const { calls } = mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => (healthy ? json(status()) : apiError(500, 'internal')),
    });
    renderApp(<App />, '/projects');
    // The status query retries once before it reports an error, so allow for that delay.
    expect(await screen.findByText(/cannot be confirmed/, {}, { timeout: 5000 })).toBeTruthy();
    expect(screen.queryByText(/^Applied/)).toBeNull();
    expect(screen.queryByRole('button', { name: APPLY })).toBeNull();
    healthy = true;
    await userEvent.click(screen.getByRole('button', { name: 'Read status again' }));
    await waitFor(() => expect(screen.queryByText(/cannot be confirmed/)).toBeNull());
    expect(calls.some((c) => c.key === 'POST /api/v1/apply')).toBe(false);
  });

  it('shows the recorded failure with a retry, and does not report success', async () => {
    let applied = false;
    const { calls } = mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status({
        pending: { config: true, roles: false, providers: false },
        apply: applied
          ? { record: { status: 'failed', message: 'The runtime health check failed.', at: '2026-12-26T10:00:00Z' }, unit: { state: 'inactive' } }
          : { record: null, unit: { state: 'inactive' } },
      })),
      'POST /api/v1/apply': () => {
        applied = true;
        return json({ started: true, unit: 'autocontroller-apply' });
      },
    });
    renderApp(<App />, '/projects');
    await userEvent.click(await screen.findByRole('button', { name: APPLY }));
    expect(await screen.findByText(/The last apply failed: The runtime health check failed\./)).toBeTruthy();
    expect(screen.queryByText(/^Applied\./)).toBeNull();
    expect(screen.getByRole('button', { name: 'Retry Apply' })).toBeTruthy();
    expect(calls.filter((c) => c.key === 'POST /api/v1/apply')).toHaveLength(1);
  });

  it('stays running after the launch until a fresh status is read, never showing no-outcome from the stale snapshot', async () => {
    // The pre-launch snapshot is still cached (unit inactive, same record). The refetch after the POST is held, so the
    // bar must not read the cached snapshot as "the apply recorded nothing". The Apply control must not come back either.
    let launched = false;
    let releaseStatus: (() => void) | null = null;
    const held = new Promise<void>((resolve) => { releaseStatus = resolve; });
    const pendingStatus = () => status({ pending: { config: true, roles: false, providers: false } });
    const { calls } = mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': async () => {
        if (!launched) {
          return json(pendingStatus());
        }
        await held;
        return json(status({ apply: { record: { status: 'applied', message: 'Applied 1 change.', at: 't2' }, unit: { state: 'inactive' } } }));
      },
      'POST /api/v1/apply': () => {
        launched = true;
        return json({ started: true, unit: 'autocontroller-apply' });
      },
    });
    renderApp(<App />, '/projects');
    await userEvent.click(await screen.findByRole('button', { name: APPLY }));
    await waitFor(() => expect(calls.some((c) => c.key === 'POST /api/v1/apply')).toBe(true));

    // The refetch is in flight: the bar shows progress, and no no-outcome line, retry, or Apply control.
    expect(await screen.findByText(/Applying all pending changes/)).toBeTruthy();
    expect(screen.queryByText(/did not record an outcome/)).toBeNull();
    expect(screen.queryByRole('button', { name: 'Retry Apply' })).toBeNull();
    expect(screen.queryByRole('button', { name: APPLY })).toBeNull();

    (releaseStatus as (() => void) | null)?.();
    expect(await screen.findByText(/^Applied\. Applied 1 change\.$/)).toBeTruthy();
  });

  it.each([
    // The apply unit runs (a web or controller-started apply).
    { label: 'unit running', unit: 'activating', shown: /Applying all pending changes/, applyHidden: true },
    // The record says applying but the unit is inactive (the CLI ran it): the bar reads it as interrupted until it ends.
    { label: 'CLI run, unit inactive', unit: 'inactive', shown: /outcome is not recorded/, applyHidden: false },
  ])('adopts an apply already running when the page loads ($label), then shows its outcome and refetches the data', async ({ unit, shown, applyHidden }) => {
    // A reload (or the CLI, or another tab) started the apply: this session launched nothing, so it has no baseline.
    let finished = false;
    const { calls } = mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(finished
        ? status({ apply: { record: { status: 'applied', message: 'Applied 1 change.', at: 't2' }, unit: { state: 'inactive' } } })
        : status({ apply: { record: { status: 'applying', message: 'applying', at: 't1' }, unit: { state: unit } } })),
    });
    renderApp(<App />, '/projects');
    expect(await screen.findByText(shown)).toBeTruthy();
    if (applyHidden) {
      expect(screen.queryByRole('button', { name: APPLY })).toBeNull();
    }

    // The running apply finishes. The bar polls faster while it runs, so the outcome arrives without a reload.
    finished = true;
    expect(await screen.findByText(/^Applied\. Applied 1 change\.$/, {}, { timeout: 8000 })).toBeTruthy();
    expect(calls.filter((c) => c.key === 'GET /api/v1/projects').length).toBeGreaterThan(1);
  });

  it('shows a refused launch as an error and re-reads status, with no success', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status({ pending: { config: true, roles: false, providers: false } })),
      'POST /api/v1/apply': () => apiError(409, 'busy'),
    });
    renderApp(<App />, '/projects');
    await userEvent.click(await screen.findByRole('button', { name: APPLY }));
    expect(await screen.findByText('Another change is in progress. Wait a moment and retry.')).toBeTruthy();
    expect(screen.queryByText(/^Applied\./)).toBeNull();
  });
});
