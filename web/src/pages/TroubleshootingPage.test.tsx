import { describe, expect, it } from 'vitest';
import { act, screen, within } from '@testing-library/react';
import { TroubleshootingPage } from './TroubleshootingPage';
import { apiError, json, lastQueryClient, mockApi, renderApp } from '../test/render';

const SESSION = { authenticated: true, csrf_token: 'csrf-1' };

/** A troubleshooting document with a stopped controller and an unavailable Engram with a recorded failure. */
function doc(overrides: Record<string, unknown> = {}) {
  return {
    generated_at: 1_767_000_000,
    status: {
      version: '1.2.3',
      controller: { running: false, health: 'unknown', unit: { state: 'inactive' } },
      runtime: { live: false, health: 'unknown', unit: { state: 'active' } },
      web: { unit: { state: 'active' } },
      drain: { requested: false },
      pending: { config: true, roles: false, providers: 'unknown' },
      apply: { record: { status: 'failed' }, unit: { state: 'inactive' } },
      projects: {},
    },
    engram: {
      state: 'retrying',
      cause: 'socket missing',
      problems: ['Engram backend is not running healthily'],
      notes: [],
      next_step: 'Check the Engram unit logs.',
      evidence: 'historical',
      phase: 'failed',
      controller: { running: false, pid: null },
      unit: { active_state: 'failed' },
      engram: { process: 'down', pid: null, socket: 'missing', http: 'down', generation: 3, database_bytes: 4096 },
      version: { active: '0.9.0', pinned: '0.9.0', match: true },
      probe: { result: 'failed', at: '2026-12-18T23:00:00Z', age_seconds: 3600, stale: true },
      failure_marker: 'failed',
      retry: { attempt: 2, attempts: 5 },
      current_failure: null,
      historical_failure: { kind: 'socket', message: 'socket file never appeared', at: '2026-12-18T22:59:00Z', age: 3660 },
      evidence_note: null,
    },
    runtime: { state: 'unavailable', reason: 'connection refused' },
    controller: { unit: { state: 'inactive', sub: 'dead', restarts: 2 } },
    components: { runtime: { version: '2.5.1' } },
    projects: [{ name: 'example-project', state: 'STOPPED', recovery: { pending: false, latest_result: null } }],
    logs: { available: true, reason: null, items: [
      { cursor: 'c1', time: 1, source: 'controller', priority: 3, level: 'err', message: 'controller failed', truncated: false },
    ] },
    ...overrides,
  };
}

function routes(body: Record<string, unknown>) {
  return {
    'GET /api/v1/setup': () => json({ required: false }),
    'GET /api/v1/session': () => json(SESSION),
    'GET /api/v1/status': () => json(body.status ?? {}),
    'GET /api/v1/projects': () => json({ projects: [] }),
    'GET /api/v1/engram': () => json({ state: 'healthy', problems: [], notes: [], evidence: 'current' }),
    'GET /api/v1/runtime': () => json({ version: '2.5.1', live: true }),
    'GET /api/v1/troubleshooting': () => json(body),
  };
}

describe('Troubleshooting page', () => {
  it('shows a stopped controller, unavailable Engram with the recorded failure and timestamp, and a down runtime', async () => {
    mockApi(routes(doc()));
    renderApp(<TroubleshootingPage />, '/troubleshooting');
    expect(await screen.findByText('Not running')).toBeTruthy();
    // Engram: current state, the cause, and the historical failure with its timestamp (never shown as current).
    expect(screen.getByText(/Last failure \(historical\)/).textContent)
      .toContain(`socket file never appeared at ${new Date('2026-12-18T22:59:00Z').toLocaleString()}`);
    expect(screen.getByText('Historical evidence: from an earlier run')).toBeTruthy();
    expect(screen.getByText('Check the Engram unit logs.')).toBeTruthy();
    // The stale probe is marked explicitly.
    expect(screen.getByText(/Stale: this value was recorded/)).toBeTruthy();
    // The runtime is down, with its reason.
    expect(screen.getByText('Unavailable')).toBeTruthy();
    expect(screen.getByText('connection refused')).toBeTruthy();
  });

  it('marks a failed section with its own error marker and keeps the other sections honest', async () => {
    // The engram section failed on the backend: fault isolation gives an unknown state with a reason.
    mockApi(routes(doc({ engram: { state: 'unknown', reason: 'OSError' } })));
    renderApp(<TroubleshootingPage />, '/troubleshooting');
    const engram = (await screen.findByRole('heading', { name: 'Engram memory' })).closest('div')?.parentElement;
    expect(engram).not.toBeNull();
    expect(within(engram as HTMLElement).getByText('Unavailable: this section failed to load.')).toBeTruthy();
    // Other sections still render their data.
    expect(screen.getByText('Not running')).toBeTruthy();
    expect(screen.getByText('connection refused')).toBeTruthy();
  });

  it('shows the Engram retry as attempt N of M while retrying', async () => {
    mockApi(routes(doc()));
    renderApp(<TroubleshootingPage />, '/troubleshooting');
    expect(await screen.findByText('attempt 2 of 5')).toBeTruthy();
  });

  it('shows "Not retrying" when the backend reports no retry', async () => {
    const base = doc();
    mockApi(routes({ ...base, engram: { ...(base.engram as Record<string, unknown>), retry: null } }));
    renderApp(<TroubleshootingPage />, '/troubleshooting');
    expect(await screen.findByText('Not retrying')).toBeTruthy();
  });

  it('shows a project pending recovery request and its latest result with outcome and time', async () => {
    mockApi(routes(doc({
      projects: [{ name: 'example-project', state: 'STOPPED', recovery: {
        pending: true,
        latest_result: { schema: 1, nonce: 'n1', status: 'failed', message: 'worker did not start', at: '2026-12-19T10:00:00Z' },
      } }],
    })));
    renderApp(<TroubleshootingPage />, '/troubleshooting');
    expect((await screen.findByText(/Pending · Last result: failed at/)).textContent)
      .toContain(`failed at ${new Date('2026-12-19T10:00:00Z').toLocaleString()}: worker did not start`);
  });

  it('marks the pending panel as failed when the status section failed', async () => {
    mockApi(routes(doc({ status: { state: 'unknown', reason: 'OSError' } })));
    renderApp(<TroubleshootingPage />, '/troubleshooting');
    const pending = (await screen.findByRole('heading', { name: 'Pending changes' })).closest('div')?.parentElement;
    expect(within(pending as HTMLElement).getByText('Unavailable: this section failed to load.')).toBeTruthy();
  });

  it('shows the project state and a link to its detail page, with no action buttons', async () => {
    mockApi(routes(doc()));
    renderApp(<TroubleshootingPage />, '/troubleshooting');
    const link = await screen.findByRole('link', { name: 'Open project' });
    expect(link.getAttribute('href')).toBe('/projects/example-project');
    // Passive only: no action buttons anywhere on the page (only the navigation controls).
    const buttons = screen.queryAllByRole('button').map((button) => button.textContent ?? '');
    expect(buttons.filter((label) => /restart|start|stop|repair|apply|test|retry|fix/i.test(label))).toEqual([]);
  });

  it('shows the unavailable-logs reason when the journal is not readable', async () => {
    mockApi(routes(doc({ logs: { available: false, reason: 'journal not readable', items: [] } })));
    renderApp(<TroubleshootingPage />, '/troubleshooting');
    expect(await screen.findByText('Logs are unavailable: journal not readable')).toBeTruthy();
  });

  it('says more error entries may exist when the logs section is truncated', async () => {
    mockApi(routes(doc({ logs: { available: true, reason: null, truncated: true, items: [
      { cursor: 'c1', time: 1, source: 'controller', priority: 3, level: 'err', message: 'controller failed', truncated: false },
    ] } })));
    renderApp(<TroubleshootingPage />, '/troubleshooting');
    expect(await screen.findByText(/More error entries may exist beyond this bounded search/)).toBeTruthy();
  });

  it('shows only the error after a failed refresh, never the last good document\'s states', async () => {
    // Good data first, then the same mounted page's refetch fails. TanStack keeps the good data on error; the page
    // must show the error, not the retained sections.
    let fail = false;
    mockApi({
      ...routes(doc()),
      'GET /api/v1/troubleshooting': () => (fail ? apiError(500, 'internal') : json(doc())),
    });
    renderApp(<TroubleshootingPage />, '/troubleshooting');
    expect(await screen.findByText('Controller')).toBeTruthy();
    fail = true;
    await act(async () => {
      await lastQueryClient()?.refetchQueries({ queryKey: ['troubleshooting'] });
    });
    expect(await screen.findByText('This section could not be read.')).toBeTruthy();
    expect(screen.queryByText('Controller')).toBeNull();
  });

  it('shows a 500 response as a failed section, not as a healthy page', async () => {
    mockApi({ ...routes(doc()), 'GET /api/v1/troubleshooting': () => apiError(500, 'internal') });
    renderApp(<TroubleshootingPage />, '/troubleshooting');
    expect(await screen.findByText('This section could not be read.')).toBeTruthy();
  });
});
