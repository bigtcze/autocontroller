import { describe, expect, it } from 'vitest';
import { act, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App } from '../App';
import { APPLY_INTENT_KEY, type ApplyIntent } from '../api/applyState';
import { apiError, json, lastQueryClient, mockApi, renderApp } from '../test/render';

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
    controller: { running: true, health: 'healthy', unit: { state: 'active' } },
    runtime: { live: true, health: 'healthy', unit: { state: 'active' } },
    web: { unit: { state: 'active' } },
    drain: { requested: false },
    pending: { config: false, roles: false, providers: false },
    apply: { record: null, unit: { state: 'inactive' } },
    projects: {},
    ...overrides,
  };
}

const APPLY = 'Apply all pending changes';
const REFUSED = 'Another change is in progress. Wait a moment and retry.';
const APPLIED_OLD = { status: 'applied', message: 'Applied 1 change.', at: 't0' };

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
    // The controller is stopped, so the failure stays visible (a settled controller would hide it).
    let applied = false;
    const { calls } = mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status({
        controller: { running: false, health: 'unknown', unit: { state: 'inactive' } },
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

    // Retry launches a second apply. The retry is the only way to run it again.
    await userEvent.click(screen.getByRole('button', { name: 'Retry Apply' }));
    await waitFor(() => expect(calls.filter((c) => c.key === 'POST /api/v1/apply')).toHaveLength(2));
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
        : status({ apply: { record: { status: 'applying', message: 'applying', at: 't1' }, unit: { state: unit }, wait: 'pending' } })),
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

  it.each([
    // A save at rest, then an outside apply (the CLI) that starts and ends between two polls: its record is newer than
    // the cover the rest-state read established, so it covers the save and the prompt goes.
    { label: 'outside apply after the save', before: { record: null }, covers: true },
    // An apply was already running when the save was made: the cover is not established from it, so the prompt
    // stays (the bar reads the running apply and shows its retry line, not a clear).
    { label: 'apply already running at save time', before: { record: { status: 'applying', message: 'applying', at: 't0' } }, covers: false },
  ])('after a save, an outside apply clears the prompt only when it began after the save ($label)', async ({ before, covers }) => {
    // The save reports pending, but the status flags read false (the controller is stopped), so only the save can ask.
    let outsideApplied = false;
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(outsideApplied
        ? status({ apply: { record: { status: 'applied', message: 'Applied 1 change.', at: 't9' }, unit: { state: 'inactive' } } })
        : status({ pending: { config: false, roles: false, providers: false }, apply: { record: before.record, unit: { state: 'inactive' } } })),
      'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }),
      'PATCH /api/v1/settings': () => json({ revision: 'rev-2', config: { projects: [] } }),
    });
    renderApp(<App />, '/settings');
    const poll = await screen.findByLabelText(/Idle check interval/);
    await userEvent.clear(poll);
    await userEvent.type(poll, '600');
    await userEvent.click(screen.getAllByRole('button', { name: 'Save' })[0]!);
    // A save with a running apply adopts it (no Apply label); the save's prompt is the intent, read below.
    if (covers) {
      expect(await screen.findByRole('button', { name: APPLY })).toBeTruthy();
    }
    // The save's read after the change: a rest state establishes the cover. A running apply at save time does not.
    if (covers) {
      await waitFor(() => expect(lastQueryClient()?.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)?.cover).toBe(null));
    }

    // The outside apply starts and finishes between polls: the status now reports a newer applied record and no pending
    // change. The next status read sees it. The idle poll is 15 s, so the test forces a read by invalidating status the
    // way the app does after a write, without a second save (a second save would reset the cover).
    outsideApplied = true;
    await act(async () => {
      await lastQueryClient()?.invalidateQueries({ queryKey: ['status'] });
    });
    if (covers) {
      await waitFor(() => expect(screen.queryByRole('button', { name: APPLY })).toBeNull());
    } else {
      await waitFor(() => expect(lastQueryClient()?.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)?.awaiting).toBe(true));
    }
  });

  it('shows a refused launch as an error, then clears it when an outside apply is confirmed applied', async () => {
    // This tab's launch is refused (409 busy) because a CLI apply has started. The bar then adopts that running apply and
    // confirms its outcome. The refusal must not survive beside "Applied": adoption and confirmation clear it.
    // phase: 'before' (the bar still reads a pending change), 'running' (the CLI apply is seen), 'done' (it finished).
    let phase: 'before' | 'running' | 'done' = 'before';
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(phase === 'before'
        ? status({ pending: { config: true, roles: false, providers: false } })
        : phase === 'running'
          ? status({ pending: { config: true, roles: false, providers: false }, apply: { record: { status: 'applying', message: 'applying', at: 't1' }, unit: { state: 'inactive' }, wait: 'pending' } })
          : status({ apply: { record: { status: 'applied', message: 'Applied 1 change.', at: 't2' }, unit: { state: 'inactive' } } })),
      'POST /api/v1/apply': () => {
        phase = 'running';
        return apiError(409, 'busy');
      },
    });
    renderApp(<App />, '/projects');
    await userEvent.click(await screen.findByRole('button', { name: APPLY }));
    expect(await screen.findByText(REFUSED)).toBeTruthy();
    // The CLI apply reads as interrupted, where the refusal still explains itself; it must not outlive the outcome.
    expect(await screen.findByText(/outcome is not recorded/, {}, { timeout: 8000 })).toBeTruthy();
    phase = 'done';
    expect(await screen.findByText(/^Applied\. Applied 1 change\.$/, {}, { timeout: 8000 })).toBeTruthy();
    expect(screen.queryByText(REFUSED)).toBeNull();
  });

  it('a save made right after an Apply is accepted keeps the launch pending while the re-read is in flight', async () => {
    // The post-accept status re-read is held. A save lands meanwhile: its status refresh must not cancel that read, or the
    // bar would show "did not record an outcome" for a launch that is still being confirmed.
    let slow = false;
    let now = status({ pending: { config: true, roles: false, providers: false }, apply: { record: APPLIED_OLD, unit: { state: 'inactive' } } });
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': async () => {
        if (slow) {
          await new Promise((r) => setTimeout(r, 1500));
        }
        return json(now);
      },
      'POST /api/v1/apply': () => {
        slow = true;
        now = status({ apply: { record: { status: 'applying', message: 'applying', at: 't1' }, unit: { state: 'active' } } });
        return json({ started: true, unit: 'autocontroller-apply' }, 202);
      },
      'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }),
      'PATCH /api/v1/settings': () => json({ revision: 'rev-2', config: { projects: [] } }),
    });
    renderApp(<App />, '/settings');
    await userEvent.click(await screen.findByRole('button', { name: APPLY }));
    await waitFor(() => expect(lastQueryClient()?.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)?.launched).toBe(true));
    const poll = await screen.findByLabelText(/Idle check interval/);
    await userEvent.clear(poll);
    await userEvent.type(poll, '7');
    await userEvent.click(screen.getAllByRole('button', { name: 'Save' })[0]!);
    await act(async () => { await new Promise((r) => setTimeout(r, 200)); });
    expect(screen.queryByText(/did not record an outcome/)).toBeNull();
    expect(screen.queryByText(/Applying all pending changes/)).not.toBeNull();
  });

  it('a read that started before a save and answers after it does not establish the cover', async () => {
    // The first status read is in flight when the save is made, and answers after it with the state from before an apply
    // that finished ahead of the save. Taken as the cover, that apply would look newer and clear the prompt.
    let releaseFirst!: () => void;
    const firstHeld = new Promise<void>((resolve) => { releaseFirst = resolve; });
    let reads = 0;
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': async () => {
        reads += 1;
        if (reads === 1) {
          await firstHeld;
          return json(status({ apply: { record: null, unit: { state: 'inactive' } } }));
        }
        return json(status({ apply: { record: APPLIED_OLD, unit: { state: 'inactive' } } }));
      },
      'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }),
      'PATCH /api/v1/settings': () => json({ revision: 'rev-2', config: { projects: [] } }),
    });
    renderApp(<App />, '/settings');
    const poll = await screen.findByLabelText(/Idle check interval/);
    await userEvent.clear(poll);
    await userEvent.type(poll, '600');
    await userEvent.click(screen.getAllByRole('button', { name: 'Save' })[0]!);
    await waitFor(() => expect(lastQueryClient()?.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)?.awaiting).toBe(true));
    releaseFirst();
    expect(await screen.findByRole('button', { name: APPLY })).toBeTruthy();
    await act(async () => { await lastQueryClient()?.invalidateQueries({ queryKey: ['status'] }); });
    await act(async () => { await new Promise((r) => setTimeout(r, 100)); });
    expect(lastQueryClient()?.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)?.awaiting).toBe(true);
  });

  it('an identical body answered after a save still lets the cover be established (the stamp changes the data)', async () => {
    // The save sequence is stamped on each read. A read started after the save returns the same body as before, and it
    // still counts: a later record different from the cover clears the prompt.
    const body = status({ pending: { config: false, roles: false, providers: false }, apply: { record: APPLIED_OLD, unit: { state: 'inactive' } } });
    let now = body;
    let announced = false;
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': async () => {
        // The first read after the save answers late with the identical body.
        if (announced) {
          await new Promise((r) => setTimeout(r, 300));
        }
        return json(now);
      },
      'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }),
      'PATCH /api/v1/settings': () => json({ revision: 'rev-2', config: { projects: [] } }),
    });
    renderApp(<App />, '/settings');
    const poll = await screen.findByLabelText(/Idle check interval/);
    await userEvent.clear(poll);
    await userEvent.type(poll, '600');
    announced = true;
    await userEvent.click(screen.getAllByRole('button', { name: 'Save' })[0]!);
    await act(async () => { await new Promise((r) => setTimeout(r, 500)); });
    // The later record differs from the cover (the identical body's record), with every flag false: the prompt clears.
    now = status({ apply: { record: { status: 'applied', message: 'Applied 1 change.', at: 't9' }, unit: { state: 'inactive' } } });
    await act(async () => { await lastQueryClient()?.invalidateQueries({ queryKey: ['status'] }); });
    await waitFor(() => expect(screen.queryByRole('button', { name: APPLY })).toBeNull());
  });

  it.each([
    // This tab launched an apply that failed; the operator saves a fix; a CLI apply that began after the save succeeds.
    { label: 'failed launch, then a save, then a CLI success', launchFirst: true },
    // An outside apply seen running after the save (adopted here), then applied with every flag false.
    { label: 'adopted CLI apply after the save', launchFirst: false },
  ])('a finished apply that began after a save clears the prompt, whether this tab launched it or not: $label', async ({ launchFirst }) => {
    let now = status({ apply: { record: APPLIED_OLD, unit: { state: 'inactive' } } });
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(now),
      'POST /api/v1/apply': () => {
        now = status({ pending: { config: true, roles: false, providers: false }, apply: { record: { status: 'failed', message: 'It failed.', at: 't1' }, unit: { state: 'inactive' } } });
        return json({ started: true, unit: 'autocontroller-apply' }, 202);
      },
      'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }),
      'PATCH /api/v1/settings': () => json({ revision: 'rev-2', config: { projects: [] } }),
    });
    renderApp(<App />, '/settings');
    await screen.findByLabelText(/Idle check interval/);
    now = status({ pending: { config: true, roles: false, providers: false }, apply: { record: APPLIED_OLD, unit: { state: 'inactive' } } });
    await act(async () => { await lastQueryClient()?.invalidateQueries({ queryKey: ['status'] }); });
    if (launchFirst) {
      // This tab's own Apply fails: the failed record is what the launch reports.
      await userEvent.click(await screen.findByRole('button', { name: APPLY }));
      await screen.findByRole('button', { name: 'Retry Apply' });
    } else {
      // No launch here: the prompt is the save's alone.
      await screen.findByRole('button', { name: APPLY });
    }
    const poll = await screen.findByLabelText(/Idle check interval/);
    await userEvent.clear(poll);
    await userEvent.type(poll, '600');
    await userEvent.click(screen.getAllByRole('button', { name: 'Save' })[0]!);
    await act(async () => { await new Promise((r) => setTimeout(r, 200)); });
    if (!launchFirst) {
      // The CLI apply that began after the save is seen running, so this tab adopts it.
      now = status({ apply: { record: { status: 'applying', message: 'applying', at: 't1' }, unit: { state: 'active' } } });
      await act(async () => { await lastQueryClient()?.invalidateQueries({ queryKey: ['status'] }); });
      await waitFor(() => expect(lastQueryClient()?.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)?.launched).toBe(true));
    }
    // The CLI apply that began after the save finishes: applied, with every flag false.
    now = status({ apply: { record: { status: 'applied', message: 'Applied 1 change.', at: 't2' }, unit: { state: 'inactive' } } });
    await act(async () => { await lastQueryClient()?.invalidateQueries({ queryKey: ['status'] }); });
    await waitFor(() => expect(lastQueryClient()?.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)?.awaiting).toBe(false));
    expect(screen.queryByRole('button', { name: APPLY })).toBeNull();
  }, 15000);

  it.each([
    { code: 503, error: 'runtime_unavailable', text: /The AI runtime is not reachable/ },
    { code: 409, error: 'busy', text: REFUSED },
  ])('an Apply refused on an adopted interrupted view shows its refusal ($code), and it stays visible', async ({ code, error, text }) => {
    // A CLI run is interrupted (record applying, unit inactive): adopted here, the view stays interrupted. This tab's own
    // Apply is then refused. The refusal must show, not be cleared because the view is interrupted.
    const { calls } = mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status({ pending: { config: true, roles: false, providers: false }, apply: { record: { status: 'applying', message: 'applying', at: 't1' }, unit: { state: 'inactive' } } })),
      'POST /api/v1/apply': () => apiError(code, error),
    });
    renderApp(<App />, '/projects');
    await screen.findByText(/outcome is not recorded/);
    await waitFor(() => expect(lastQueryClient()?.getQueryData<ApplyIntent>(APPLY_INTENT_KEY)?.launched).toBe(true));
    await userEvent.click(screen.getByRole('button', { name: APPLY }));
    expect(await screen.findByText(text)).toBeTruthy();
    await act(async () => { await new Promise((r) => setTimeout(r, 300)); });
    expect(screen.queryByText(text)).not.toBeNull();
    expect(calls.filter((c) => c.key === 'POST /api/v1/apply')).toHaveLength(1);
  });

  it('a refused launch is cleared once a status read shows the apply is no longer pending', async () => {
    // 409, then the status jumps straight to applied (no running state seen). The refusal is shown while
    // the status still reads pending, then the read that shows the apply finished clears it: no refusal survives beside
    // a view that no longer offers a launch.
    let applied = false;
    let releaseRead: (() => void) | null = null;
    const held = new Promise<void>((resolve) => { releaseRead = resolve; });
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': async () => {
        if (!applied) {
          return json(status({ pending: { config: true, roles: false, providers: false } }));
        }
        // The re-read after the refusal is held, so the refusal is on screen before the status can clear it.
        await held;
        return json(status({ apply: { record: { status: 'applied', message: 'Applied 1 change.', at: 't2' }, unit: { state: 'inactive' } } }));
      },
      'POST /api/v1/apply': () => {
        applied = true;
        return apiError(409, 'busy');
      },
    });
    renderApp(<App />, '/projects');
    await userEvent.click(await screen.findByRole('button', { name: APPLY }));
    expect(await screen.findByText(REFUSED)).toBeTruthy();
    (releaseRead as (() => void) | null)?.();
    // The re-read reports the applied record and no pending change: the refusal is cleared with it. This tab launched
    // nothing (the refusal set no baseline), so the record is not claimed as this tab's "Applied" outcome.
    await waitFor(() => expect(screen.queryByText(REFUSED)).toBeNull(), { timeout: 8000 });
    expect(screen.queryByText(/^Applied\. Applied 1 change\.$/)).toBeNull();
  }, 15000);
});

/**
 * A snapshot in the middle of an Apply restart: the apply record and unit say so, the server's wait bound is `wait`,
 * and the services are as given (the default is a controller and runtime that are starting, not yet healthy).
 */
function restarting(options: {
  record?: { status: 'applying' | 'applied' | 'failed'; message: string; at: string };
  unit?: string;
  wait?: 'pending' | 'expired' | null;
  controller?: Record<string, unknown>;
  runtime?: Record<string, unknown>;
} = {}) {
  return status({
    controller: options.controller ?? { running: false, health: 'unknown', unit: { state: 'activating' } },
    runtime: options.runtime ?? { live: false, health: 'unknown', unit: { state: 'activating' } },
    apply: {
      record: options.record ?? { status: 'applying', message: 'applying', at: 't1' },
      unit: { state: options.unit ?? 'activating' },
      wait: options.wait === undefined ? 'pending' : options.wait,
    },
  });
}

const STARTING_ENGRAM = { state: 'starting', problems: [], notes: [], evidence: 'current' };
const HEALTHY_ENGRAM = { state: 'healthy', problems: [], notes: [], evidence: 'current' };
/** Controller and runtime observed ready (the services a finished, healthy restart reports). */
const HEALTHY_SERVICES = {
  controller: { running: true, health: 'healthy', unit: { state: 'active' } },
  runtime: { live: true, health: 'healthy', unit: { state: 'active' } },
};

describe('restart after Apply (#288)', () => {
  it('shows a persistent progress line after a reload, from the server snapshot alone', async () => {
    // A fresh page: no launch in this tab, the apply unit runs. The bar restores the progress from the snapshot.
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(restarting()) });
    renderApp(<App />, '/projects');
    // The restart is shown as the services it waits for: the status line says so, with no failure alert.
    expect(await screen.findByText(/Services are starting after Apply/)).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('names the services still starting, as a waiting line and not a failure, while the wait is pending', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(restarting({ record: { status: 'applied', message: 'Applied 1 change.', at: 't2' }, unit: 'inactive' })),
      'GET /api/v1/engram': () => json(STARTING_ENGRAM),
    });
    renderApp(<App />, '/projects');
    expect(await screen.findByText(/Services are starting after Apply: the controller, the AI runtime, Engram memory/)).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('shows the timeout with the services not ready and a recheck, not a spinner, once the wait expired', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(restarting({ record: { status: 'applied', message: 'Applied 1 change.', at: 't2' }, unit: 'inactive', wait: 'expired' })),
      'GET /api/v1/engram': () => json(STARTING_ENGRAM),
    });
    renderApp(<App />, '/projects');
    expect(await screen.findByText(/Not ready: the controller, the AI runtime, Engram memory/)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Read status again' })).toBeTruthy();
  });

  it('shows a failed Apply record once, with its message and Retry, and no waiting or startup line', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(restarting({
        record: { status: 'failed', message: 'The controller did not start.', at: 't2' },
        unit: 'inactive',
        controller: { running: false, health: 'unknown', unit: { state: 'failed' } },
      })),
    });
    renderApp(<App />, '/projects');
    expect(await screen.findByText(/The controller did not start/)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Retry Apply' })).toBeTruthy();
    expect(screen.queryByText(/starting after Apply/)).toBeNull();
  });

  it('recovers by itself: when the services become ready the bar clears and every query refreshes, with no Retry', async () => {
    let ready = false;
    const { calls } = mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(ready
        ? status({ apply: { record: { status: 'applied', message: 'Applied 1 change.', at: 't2' }, unit: { state: 'inactive' }, wait: 'pending' } })
        : restarting({ record: { status: 'applied', message: 'Applied 1 change.', at: 't2' }, unit: 'inactive' })),
      'GET /api/v1/engram': () => json(ready ? HEALTHY_ENGRAM : STARTING_ENGRAM),
    });
    renderApp(<App />, '/projects');
    expect(await screen.findByText(/Services are starting after Apply/)).toBeTruthy();
    const before = calls.filter((c) => c.key === 'GET /api/v1/projects').length;

    ready = true;
    await waitFor(() => expect(screen.queryByText(/Services are starting after Apply/)).toBeNull(), { timeout: 8000 });
    // Once the services are ready every query is refreshed, so the projects read happens again without any user action.
    await waitFor(() => expect(calls.filter((c) => c.key === 'GET /api/v1/projects').length).toBeGreaterThan(before));
  }, 15000);

  it('does not wait for intentionally stopped services: controller and runtime inactive means nothing is awaited', async () => {
    // The services were stopped on purpose: their units are inactive, so no readiness is required and no wait shows.
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status({
        controller: { running: false, health: 'unknown', unit: { state: 'inactive' } },
        runtime: { live: false, health: 'unknown', unit: { state: 'inactive' } },
        apply: { record: { status: 'applied', message: 'Applied 1 change.', at: 't2' }, unit: { state: 'inactive' }, wait: 'pending' },
      })),
      'GET /api/v1/engram': () => json(STARTING_ENGRAM),
    });
    renderApp(<App />, '/projects');
    expect(await screen.findByRole('heading', { name: 'Projects' })).toBeTruthy();
    // No wait is awaited for the stopped services, so no starting line (and no failure) shows.
    expect(screen.queryByText(/Services are starting after Apply/)).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('does not mask an unrelated error during Apply: a read that fails for another reason is shown as its own error', async () => {
    // The projects list is an ordinary read: its 500 is a real error, and the restart does not turn it into a wait.
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(restarting()),
      'GET /api/v1/projects': () => apiError(500, 'internal'),
    });
    renderApp(<App />, '/projects');
    expect(await screen.findByText(/Services are starting after Apply/)).toBeTruthy();
    expect(await screen.findByRole('alert', {}, { timeout: 5000 })).toBeTruthy();
    expect(screen.queryByText(/loads by itself when it is ready/)).toBeNull();
  });
});

/** Regression cases for the Apply restart (#288). */
describe('restart edge cases (#288)', () => {
  it('a finished, healthy restart whose record is still applying is not "starting" with every service listed', async () => {
    // Every required service reads ready, but the record still says applying: nothing is starting, so no line lists them.
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status({
        ...HEALTHY_SERVICES,
        apply: { record: { status: 'applying', message: 'applying', at: 't1' }, unit: { state: 'inactive' }, wait: 'pending' },
      })),
      'GET /api/v1/engram': () => json(HEALTHY_ENGRAM),
    });
    renderApp(<App />, '/projects');
    expect(await screen.findByText(/outcome is not recorded/)).toBeTruthy();
    expect(screen.queryByText(/Services are starting/)).toBeNull();
    expect(screen.queryByText(/Not ready:/)).toBeNull();
    expect(screen.getByRole('button', { name: 'Apply all pending changes' })).toBeTruthy();
  });

  it('a unit that is failed before a new apply starts is not reported as a failure after Apply', async () => {
    // The operator applies to repair an already failed controller: the new apply is applying, the old unit is failed.
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(restarting({
        controller: { running: false, health: 'unknown', unit: { state: 'failed' } },
      })),
      'GET /api/v1/engram': () => json(STARTING_ENGRAM),
    });
    renderApp(<App />, '/projects');
    expect(await screen.findByText(/Services are starting after Apply/)).toBeTruthy();
    expect(screen.queryByText(/failed to start after Apply/)).toBeNull();
  });

  it('a new apply running with an old expired record shows the waiting line and fast-polls, not a timeout', async () => {
    // The record is from an earlier apply (`expired`), and this new apply's unit is running with no record yet.
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status({
        controller: { running: false, health: 'unknown', unit: { state: 'activating' } },
        apply: { record: { status: 'applied', message: 'Applied 1 change.', at: 't-old' }, unit: { state: 'activating' }, wait: 'expired' },
      })),
      'GET /api/v1/engram': () => json(STARTING_ENGRAM),
    });
    renderApp(<App />, '/projects');
    // The unit is running, so this is a waiting line for the services, never the timeout for the old record.
    expect(await screen.findByText(/Services are starting after Apply/)).toBeTruthy();
    expect(screen.queryByText(/Not ready:/)).toBeNull();
  });

  it('an Engram read that has not answered yet neither proves readiness nor shows a timeout', async () => {
    // The services are healthy, but the Engram read never answers: no Engram state is known. The bar must not say
    // Engram is ready, and must not say it did not become ready (that would be a claim with no observed state).
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(restarting({
        ...HEALTHY_SERVICES,
        record: { status: 'applied', message: 'Applied 1 change.', at: 't2' },
        unit: 'inactive',
        wait: 'expired',
      })),
      'GET /api/v1/engram': () => new Promise<Response>(() => undefined),
    });
    renderApp(<App />, '/projects');
    // The bar renders nothing until the status snapshot is in. Wait for the snapshot-driven line, then assert that no
    // readiness or timeout claim is made about services whose Engram state was never observed.
    await waitFor(() => expect(lastQueryClient()?.getQueryData(['status'])).toBeDefined(), { timeout: 5000 });
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 50)); });
    expect(screen.queryByText(/Not ready:/)).toBeNull();
    expect(lastQueryClient()?.getQueryData<{ settled: string | null }>(['apply', 'intent'])?.settled ?? null).toBeNull();
  });

  it('a retained healthy Engram value after an errored read is not readiness', async () => {
    let engramOk = true;
    let servicesReady = false;
    const record = { status: 'applied', message: 'Applied 1 change.', at: 't2' } as const;
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(restarting({ ...(servicesReady ? HEALTHY_SERVICES : {}), record, unit: 'inactive' })),
      'GET /api/v1/engram': () => (engramOk ? json(HEALTHY_ENGRAM) : apiError(500, 'internal')),
    });
    renderApp(<App />, '/projects');
    await screen.findByText(/Services are starting after Apply: the controller, the AI runtime\./, {}, { timeout: 5000 });
    engramOk = false;
    await act(async () => { await lastQueryClient()?.refetchQueries({ queryKey: ['engram'] }); });
    servicesReady = true;
    await act(async () => { await lastQueryClient()?.refetchQueries({ queryKey: ['status'] }); });
    // The other services are ready, but the errored read leaves Engram unknown: it is still waited for.
    expect(await screen.findByText(/Services are starting after Apply: Engram memory\./)).toBeTruthy();
  });

  it('a failed apply record names its recorded message', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status({
        apply: { record: { status: 'failed', message: 'Engram did not start: port 7777 is in use.', at: 't2' }, unit: { state: 'inactive' } },
        pending: { config: true, roles: false, providers: false },
      })),
    });
    renderApp(<App />, '/projects');
    expect(await screen.findByText(/Engram did not start: port 7777 is in use\./)).toBeTruthy();
  });
});

describe('restart edge cases: Overview and Engram (#288)', () => {
  it('Overview shows a waiting line, not the red Engram alert, while Engram is still starting after Apply', async () => {
    // Engram reports its problems while it starts: during the restart those are the expected downtime, not a failure.
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(restarting({ record: { status: 'applied', message: 'Applied 1 change.', at: 't2' }, unit: 'inactive' })),
      'GET /api/v1/engram': () => json({ state: 'starting', problems: ['Engram is starting'], notes: [], evidence: 'current' }),
    });
    renderApp(<App />, '/');
    expect(await screen.findByText(/Engram memory is starting after Apply/)).toBeTruthy();
    expect(screen.queryByText('Engram is starting')).toBeNull();
  });

  it('Overview keeps the red Engram problems alert for a real failure past the wait', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(restarting({ record: { status: 'applied', message: 'Applied 1 change.', at: 't2' }, unit: 'inactive', wait: 'expired' })),
      'GET /api/v1/engram': () => json({ state: 'failed', problems: ['Engram did not start: port 7777 is in use.'], notes: [], evidence: 'current' }),
    });
    renderApp(<App />, '/');
    expect(await screen.findByText('Engram did not start: port 7777 is in use.')).toBeTruthy();
    expect(screen.queryByText(/Engram memory is starting after Apply/)).toBeNull();
  });

  it('the bar does not read Engram on a page while no restart is relevant', async () => {
    // An idle system must not poll Engram from the bar. Overview reads it on its own, so the check is on the bar.
    const { calls } = mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(status()) });
    renderApp(<App />, '/projects');
    expect(await screen.findByRole('heading', { name: 'Projects' })).toBeTruthy();
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 100)); });
    expect(calls.filter((c) => c.key === 'GET /api/v1/engram')).toHaveLength(0);
  });
});

describe('restart rules (#288): bar, Engram and recheck', () => {
  it('an accepted Apply whose outcome never shows does not fast-poll the status forever', async () => {
    // The Apply is accepted (202), but no restart or record ever appears. The launch flag stays set, so a cadence keyed on
    // it would poll every 2 s for good. The cadence follows the in-flight mutation and the record, so it returns to 15 s.
    let statusReads = 0;
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => { statusReads += 1; return json(status({ pending: { config: true, roles: false, providers: false } })); },
      'POST /api/v1/apply': () => json({ accepted: true }, 202),
    });
    renderApp(<App />, '/projects');
    await userEvent.click(await screen.findByRole('button', { name: APPLY }));
    await waitFor(() => expect(statusReads).toBeGreaterThan(0));
    // The launch settles (no mutation pending). Over 6 s the live cadence (2 s) would read about 3 times; the normal
    // cadence (15 s) reads at most once.
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 500)); });
    const settledAt = statusReads;
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 6000)); });
    expect(statusReads - settledAt).toBeLessThanOrEqual(1);
  }, 15000);

  it('Read status again re-reads Engram as well as the status', async () => {
    let engramReads = 0;
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(restarting({ record: { status: 'applied', message: 'Applied 1 change.', at: 't2' }, unit: 'inactive', wait: 'expired' })),
      'GET /api/v1/engram': () => { engramReads += 1; return json(STARTING_ENGRAM); },
    });
    renderApp(<App />, '/projects');
    await userEvent.click(await screen.findByRole('button', { name: 'Read status again' }));
    await waitFor(() => expect(engramReads).toBeGreaterThanOrEqual(2));
  });

  it('a not-ready line offers Apply when a saved change still needs it', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status({
        pending: { config: true, roles: false, providers: false },
        controller: { running: false, health: 'unknown', unit: { state: 'activating' } },
        apply: { record: { status: 'applied', message: 'Applied 1 change.', at: 't2' }, unit: { state: 'inactive' }, wait: 'expired' },
      })),
      'GET /api/v1/engram': () => json(STARTING_ENGRAM),
    });
    renderApp(<App />, '/projects');
    expect(await screen.findByRole('button', { name: APPLY })).toBeTruthy();
  });

  it('an old failed record with an empty catalog is not a wait for the views', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status({
        apply: { record: { status: 'failed', message: 'The controller did not start.', at: 't-old' }, unit: { state: 'inactive' }, wait: null },
        controller: { running: false, health: 'unknown', unit: { state: 'inactive' } },
        runtime: { live: false, health: 'unknown', unit: { state: 'inactive' } },
      })),
      'GET /api/v1/providers': () => json({ providers: [] }),
    });
    renderApp(<App />, '/projects');
    expect(await screen.findByText(/The controller did not start/)).toBeTruthy();
    expect(screen.queryByText(/starting after Apply/)).toBeNull();
  });
});

describe('restart rules (#288): running, no outcome, nothing required', () => {
  it('a running apply unit with an older record is a restart in progress: the waiting line, not a startup failure', async () => {
    // Retry Apply launched a new restart: the unit runs, but its `applying` record is not written yet. The old record
    // (a failed services start) must not show as the failure: the running restart is what the operator sees.
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status({
        controller: { running: false, health: 'unknown', unit: { state: 'failed' } },
        runtime: { live: false, health: 'unknown', unit: { state: 'activating' } },
        apply: { record: { status: 'applied', message: 'Applied 1 change.', at: 't-old' }, unit: { state: 'activating' }, wait: 'pending' },
      })),
      'GET /api/v1/engram': () => json(STARTING_ENGRAM),
    });
    renderApp(<App />, '/projects');
    expect(await screen.findByText(/Services are starting after Apply/)).toBeTruthy();
    expect(screen.queryByText(/failed to start after Apply/)).toBeNull();
  });

  it('noOutcome keeps its Retry Apply button even when services are not ready', async () => {
    // This tab's Apply was accepted, but no record ever changed, and the services are down. The own-action line (noOutcome)
    // keeps its Retry button; the not-ready line must not take its place.
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status({
        pending: { config: true, roles: false, providers: false },
        controller: { running: false, health: 'unknown', unit: { state: 'inactive' } },
        runtime: { live: false, health: 'unknown', unit: { state: 'inactive' } },
        apply: { record: APPLIED_OLD, unit: { state: 'inactive' }, wait: 'expired' },
      })),
      'GET /api/v1/engram': () => json(STARTING_ENGRAM),
      'POST /api/v1/apply': () => json({ accepted: true }, 202),
    });
    renderApp(<App />, '/projects');
    await userEvent.click(await screen.findByRole('button', { name: APPLY }));
    expect(await screen.findByText(/did not record an outcome/)).toBeTruthy();
    expect(screen.queryByText(/Not ready:/)).toBeNull();
    expect(screen.getByRole('button', { name: 'Retry Apply' })).toBeTruthy();
  });

  it('applying with controller and runtime both inactive is not ready: no empty "starting" list', async () => {
    // Nothing is required (both inactive) while the restart's record is applying: the bar must not say the services are
    // ready, and must not print an empty waiting list.
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(restarting({
        controller: { running: false, health: 'unknown', unit: { state: 'inactive' } },
        runtime: { live: false, health: 'unknown', unit: { state: 'inactive' } },
        unit: 'activating',
      })),
      'GET /api/v1/engram': () => json(STARTING_ENGRAM),
    });
    renderApp(<App />, '/projects');
    expect(await screen.findByText(/Applying all pending changes/)).toBeTruthy();
    expect(screen.queryByText(/starting after Apply:\s*\./)).toBeNull();
  });
});

describe('late recovery refreshes every query (#288)', () => {
  it('a wait that ended in not-ready refreshes the views when the services recover, with no Retry', async () => {
    // The wait expired with the runtime still down: the not-ready line shows. When the services recover later, the views
    // that gave up must load again by themselves.
    let recovered = false;
    const { calls } = mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(recovered
        ? status({ apply: { record: { status: 'applied', message: 'Applied 1 change.', at: 't2' }, unit: { state: 'inactive' }, wait: 'expired' } })
        : status({
          controller: { running: false, health: 'unknown', unit: { state: 'active' } },
          runtime: { live: false, health: 'unknown', unit: { state: 'active' } },
          apply: { record: { status: 'applied', message: 'Applied 1 change.', at: 't2' }, unit: { state: 'inactive' }, wait: 'expired' },
        })),
      'GET /api/v1/engram': () => json(recovered ? HEALTHY_ENGRAM : STARTING_ENGRAM),
    });
    renderApp(<App />, '/projects');
    expect(await screen.findByText(/Not ready:/)).toBeTruthy();
    // Settings never polls, so another read of it can only come from the refresh.
    const before = calls.filter((c) => c.key === 'GET /api/v1/settings').length;

    // Once the wait has expired the status polls at the normal cadence (POLL_MS), so the recovery is read on the
    // next poll: the wait must cover one full POLL_MS.
    recovered = true;
    await waitFor(() => expect(calls.filter((c) => c.key === 'GET /api/v1/settings').length).toBeGreaterThan(before), { timeout: 18000 });
  }, 25000);
  it('a wait that ended in a startup failure refreshes the views when the failed service recovers, with no Retry', async () => {
    // A required unit failed after the Apply: the failure line shows. When the unit recovers, the views that gave up must
    // load again by themselves (the wait's end, not only a restart's start, refreshes).
    let recovered = false;
    const { calls } = mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(recovered
        ? status({ apply: { record: { status: 'applied', message: 'Applied 1 change.', at: 't2' }, unit: { state: 'inactive' }, wait: 'expired' } })
        : status({
          controller: { running: false, health: 'unknown', unit: { state: 'failed' } },
          runtime: { live: false, health: 'unknown', unit: { state: 'inactive' } },
          apply: { record: { status: 'applied', message: 'Applied 1 change.', at: 't2' }, unit: { state: 'inactive' }, wait: 'pending' },
        })),
      'GET /api/v1/engram': () => json(recovered ? HEALTHY_ENGRAM : STARTING_ENGRAM),
    });
    renderApp(<App />, '/projects');
    expect(await screen.findByText(/failed to start after Apply/)).toBeTruthy();
    const before = calls.filter((c) => c.key === 'GET /api/v1/settings').length;

    recovered = true;
    await waitFor(() => expect(calls.filter((c) => c.key === 'GET /api/v1/settings').length).toBeGreaterThan(before), { timeout: 18000 });
  }, 25000);
});

describe('an errored status read is not the end of a wait (#288)', () => {
  it('views are refreshed when status returns ready, not when the status read fails', async () => {
    let phase: 'starting' | 'errored' | 'ready' = 'starting';
    const applied = { record: { status: 'applied', message: 'Applied 1 change.', at: 't2' }, unit: { state: 'inactive' }, wait: 'pending' };
    const { calls } = mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => {
        if (phase === 'errored') {
          return apiError(500, 'internal_error');
        }
        return json(status(phase === 'ready' ? { apply: applied }
          : { apply: applied, runtime: { live: false, health: 'unknown', unit: { state: 'activating' } } }));
      },
      'GET /api/v1/engram': () => json(HEALTHY_ENGRAM),
    });
    renderApp(<App />, '/projects');
    await screen.findByText(/Services are starting after Apply/);
    phase = 'errored';
    await screen.findByRole('button', { name: 'Read status again' }, { timeout: 8000 });
    // Settings never polls, so another read of it can only come from the refresh.
    const before = calls.filter((c) => c.key === 'GET /api/v1/settings').length;

    phase = 'ready';
    await userEvent.click(screen.getByRole('button', { name: 'Read status again' }));
    await waitFor(() => expect(calls.filter((c) => c.key === 'GET /api/v1/settings').length).toBeGreaterThan(before), { timeout: 8000 });
  }, 20000);
});

describe('Retry Apply with a stopped controller (#288)', () => {
  it('shows the recorded outcome, not a start failure of a controller Apply never starts', async () => {
    const message = 'the controller is not running and the runtime is inactive; config applies at the next start (`autocontroller start`)';
    let launched = false;
    const stopped = {
      controller: { running: false, health: 'unknown', unit: { state: 'failed' } },
      runtime: { live: false, health: 'unknown', unit: { state: 'inactive' } },
    };
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status({
        ...stopped,
        pending: { config: !launched, roles: false, providers: false },
        apply: launched
          ? { record: { status: 'applied', message, at: 't2', restarted: [] }, unit: { state: 'inactive' }, wait: 'pending' }
          : { record: { status: 'failed', message: 'not healthy', at: 't1' }, unit: { state: 'inactive' } },
      })),
      'GET /api/v1/engram': () => json(STARTING_ENGRAM),
      'POST /api/v1/apply': () => {
        launched = true;
        return json({ started: true, unit: 'autocontroller-apply' });
      },
    });
    renderApp(<App />, '/projects');
    await userEvent.click(await screen.findByRole('button', { name: 'Retry Apply' }));
    expect(await screen.findByText(/Applied\. the controller is not running/)).toBeTruthy();
    expect(screen.queryByText(/failed to start after Apply/)).toBeNull();
  });
});

describe('startup failure copy names only the services (#288)', () => {
  it('a failed required unit is named once, with no hard-coded English "Failed:" detail', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(restarting({
        controller: { running: false, health: 'unknown', unit: { state: 'failed' } },
        runtime: { live: false, health: 'unknown', unit: { state: 'inactive' } },
        record: { status: 'applied', message: 'Applied 1 change.', at: 't2' },
        unit: 'inactive',
        wait: 'pending',
      })),
      'GET /api/v1/engram': () => json(STARTING_ENGRAM),
    });
    renderApp(<App />, '/projects');
    // The apply unit has stopped (the real post-failure state): the failure line shows, and a running unit would not.
    // Engram is still starting: once it has answered, it must not be named as failed.
    await waitFor(() => expect(lastQueryClient()?.getQueryData(['engram'])).toBeDefined(), { timeout: 5000 });
    expect(await screen.findByText(/A required service failed to start after Apply: the controller\./)).toBeTruthy();
    expect(screen.queryByText(/Failed: /)).toBeNull();
  });

  it('a failed Engram is named alone, not with a runtime that is only still starting', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(restarting({
        controller: HEALTHY_SERVICES.controller,
        runtime: { live: false, health: 'unknown', unit: { state: 'active' } },
        record: { status: 'applied', message: 'Applied 1 change.', at: 't2' },
        unit: 'inactive',
        wait: 'pending',
      })),
      'GET /api/v1/engram': () => json({ ...STARTING_ENGRAM, state: 'failed' }),
    });
    renderApp(<App />, '/projects');
    expect(await screen.findByText(/A required service failed to start after Apply: Engram memory\./)).toBeTruthy();
  });
});
