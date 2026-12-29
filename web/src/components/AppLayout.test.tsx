import { screen, waitFor, within } from '@testing-library/react';
import { Route, Routes } from 'react-router';
import { describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { POLL_MS } from '../api/queries';
import { json, mockApi, renderApp } from '../test/render';
import { AppLayout } from './AppLayout';

// #301: a stopped upgraded install (schema 1) shows one app-wide notice on every view, not 500s or "unreadable".
const SESSION = { authenticated: true, csrf_token: 'csrf-1' };
const ROLES = { restart_hint: '', roles: { fixer: { model: 'example-provider/fix' } } };
type Unit = { state: string; sub?: string; restarts?: number };
const STATUS = (state: string, unit: Unit = { state: 'inactive' }) => ({
  version: '2.0.0',
  controller: { running: false, health: 'unknown', unit: { sub: 'dead', restarts: 0, ...unit } },
  runtime: { live: false, health: 'unknown', last_restart: null, unit: { state: 'inactive' } },
  web: { unit: { state: 'active' } },
  drain: { requested: false },
  pending: {},
  apply: { record: null, unit: { state: 'inactive' } },
  database: { state },
  projects: { demo: 'unknown' },
});

// The layout with an outlet, as App mounts it: the notice sits above the page.
function shell() {
  return (
    <Routes>
      <Route element={<AppLayout />}>
        <Route path="/" element={<p>overview page</p>} />
      </Route>
    </Routes>
  );
}

describe('AppLayout pending migration notice', () => {
  it('shows the normal page with no notice once the database is current', async () => {
    const { calls } = mockApi({
      'GET /api/v1/session': () => json(SESSION),
      'GET /api/v1/status': () => json(STATUS('normal')),
    });
    renderApp(shell(), '/');
    // Positive signals first: the status read happened and the page rendered. Then the notice must be absent.
    await waitFor(() => expect(calls.some((call) => call.key === 'GET /api/v1/status')).toBe(true));
    expect(await screen.findByText('overview page')).toBeTruthy();
    expect(screen.queryByText(/database upgrade is pending/i)).toBeNull();
  });

  it('shows the pending notice, then on activation clears it and refetches the views that were empty (#301)', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'], shouldAdvanceTime: true });
    try {
      let migrated = false;
      const { calls } = mockApi({
        'GET /api/v1/setup': () => json({ required: false }),
        'GET /api/v1/session': () => json(SESSION),
        'GET /api/v1/status': () => json(STATUS(migrated ? 'normal' : 'pending_migration')),
        'GET /api/v1/projects': () => json({ projects: [] }),
        'GET /api/v1/engram': () => json({ state: 'healthy', problems: [], notes: [], evidence: 'current' }),
        'GET /api/v1/runtime': () => json({ version: '2.5.1', live: true }),
        // Before activation the roles read is empty: the AI Agents page is mounted, so it has an active roles query.
        'GET /api/v1/roles': () => json(migrated ? ROLES : { restart_hint: '', roles: {} }),
      });
      renderApp(<App />, '/ai-agents');
      expect(await screen.findByText(/database upgrade is pending/i)).toBeTruthy();
      expect(screen.getByText(/autocontroller start/)).toBeTruthy();
      const rolesBefore = calls.filter((call) => call.key === 'GET /api/v1/roles').length;

      // The controller activates: the next status poll reads normal. The layout must refetch the mounted views too.
      migrated = true;
      await vi.advanceTimersByTimeAsync(POLL_MS + 1);
      await waitFor(() => expect(screen.queryByText(/database upgrade is pending/i)).toBeNull());
      await waitFor(() => expect(calls.filter((call) => call.key === 'GET /api/v1/roles').length)
        .toBeGreaterThan(rolesBefore));
    } finally {
      vi.useRealTimers();
    }
  });

  it('shows an error, not the wait-for-start notice, when the controller unit failed to migrate the database (#301)', async () => {
    // A failed activation exits 70 and systemd restarts the unit after 120 s: the unit is in auto-restart, not running.
    mockApi({
      'GET /api/v1/session': () => json(SESSION),
      'GET /api/v1/status': () => json(STATUS('pending_migration', { state: 'activating', sub: 'auto-restart', restarts: 1 })),
    });
    renderApp(shell(), '/');
    const text = await screen.findByText(/controller failed to start, so the database has not been migrated/i);
    const alert = text.closest('[role="alert"]') as HTMLElement;
    expect(alert).toBeTruthy();
    expect(within(alert).getByText(/Logs page/)).toBeTruthy();
    expect(within(alert).getByText(/journalctl --user -u autocontroller.service/)).toBeTruthy();
    expect(screen.queryByText(/database upgrade is pending/i)).toBeNull();
  });
});
