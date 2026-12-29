import { screen, waitFor } from '@testing-library/react';
import { Route, Routes } from 'react-router';
import { describe, expect, it } from 'vitest';
import { json, mockApi, renderApp } from '../test/render';
import { AppLayout } from './AppLayout';

// #301: a stopped upgraded install (schema 1) shows one app-wide notice on every view, not 500s or "unreadable".
const SESSION = { authenticated: true, csrf_token: 'csrf-1' };
const STATUS = (state: string) => ({
  version: '2.0.0',
  controller: { running: false, health: 'unknown', unit: { state: 'inactive' } },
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
  it('shows the notice with the next step when controller.db is at an older schema', async () => {
    const { calls } = mockApi({
      'GET /api/v1/session': () => json(SESSION),
      'GET /api/v1/status': () => json(STATUS('pending_migration')),
    });
    renderApp(shell(), '/');
    expect(await screen.findByText(/database upgrade is pending/i)).toBeTruthy();
    expect(screen.getByText(/autocontroller start/)).toBeTruthy();
    expect(calls.some((call) => call.key === 'GET /api/v1/status')).toBe(true);
  });

  it('shows no notice once the database is current, and the page still renders', async () => {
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
});
