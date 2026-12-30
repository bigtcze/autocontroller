import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Route, Routes } from 'react-router';
import { describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { POLL_MS } from '../api/queries';
import { apiError, json, mockApi, renderApp } from '../test/render';
import { AppLayout } from './AppLayout';

// #301: a stopped upgraded install (schema 1) shows one app-wide notice on every view, not 500s or "unreadable".
const SESSION = { authenticated: true, csrf_token: 'csrf-1' };
const ROLES = { restart_hint: '', roles: { fixer: { model: 'example-provider/fix' } } };
// One offered provider with one catalog model, for the AI Agents page after activation (#301).
const AGENT_PROVIDER = {
  id: 'example-provider', name: 'Example', custom: false, configured: true, compatibility: 'openai', base_url: null,
  models: [], methods: [], connections: [],
};
const AGENT_MODEL = {
  provider: 'example-provider', id: 'fix', model_id: 'fix', name: 'Fix', family: null,
  limit: { context: 8192, input: null, output: 1024 },
  capabilities: { tools: true, temperature: true, input: ['text'], output: ['text'], structured_output: null, reasoning: false },
  variants: [], cost: null, status: 'active', refreshed_at: 1_800_000_000,
};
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
      // The activation restarts the runtime: after it, providers answers 503 twice (the refetch on activation and the
      // first poll), then 200. The page must recover with no user action (#301).
      let providerColdReads = 2;
      const { calls } = mockApi({
        'GET /api/v1/setup': () => json({ required: false }),
        'GET /api/v1/session': () => json(SESSION),
        'GET /api/v1/status': () => json(STATUS(migrated ? 'normal' : 'pending_migration')),
        'GET /api/v1/projects': () => json({ projects: [] }),
        'GET /api/v1/engram': () => json({ state: 'healthy', problems: [], notes: [], evidence: 'current' }),
        'GET /api/v1/runtime': () => json({ version: '2.5.1', live: true }),
        // Before activation the roles read is empty and the catalog is empty: the AI Agents page is mounted, so it has
        // active roles, models and providers queries (#301). After activation the stored roles and catalog are read.
        'GET /api/v1/roles': () => json(migrated ? ROLES : { restart_hint: '', roles: {} }),
        'GET /api/v1/models': () => json({ models: migrated ? [AGENT_MODEL] : [], source: 'cache' }),
        'GET /api/v1/providers': () => {
          if (migrated && providerColdReads > 0) {
            providerColdReads -= 1;
            return apiError(503, 'runtime_unavailable');
          }
          return json({ providers: migrated ? [AGENT_PROVIDER] : [] });
        },
      });
      renderApp(<App />, '/ai-agents');
      expect(await screen.findByText(/database upgrade is pending/i)).toBeTruthy();
      expect(screen.getAllByText(/autocontroller start/).length).toBeGreaterThan(0);
      const rolesBefore = calls.filter((call) => call.key === 'GET /api/v1/roles').length;
      // Before activation the AI Agents page says the roles are not available yet. It does not show the five roles as
      // unassigned and editable, and it does not tell the operator to connect a provider or refresh the catalog: both
      // are refused until the migration (#301).
      expect(await screen.findByText(/Agent roles are not available until the controller migrates the database/)).toBeTruthy();
      expect(screen.queryByText(/Connect or configure a provider/)).toBeNull();
      expect(screen.queryByRole('region', { name: 'Fixer' })).toBeNull();
      expect(screen.queryByRole('button', { name: 'Save role' })).toBeNull();

      // The controller activates: the next status poll reads normal. The layout must refetch the mounted views too.
      migrated = true;
      const providerReadsBefore = calls.filter((call) => call.key === 'GET /api/v1/providers').length;
      // Each tick is past one poll interval: the status poll sees normal, the layout refetches once, and the providers
      // query's own poll repeats while it answers 503. Three ticks cover the refetch and two polls.
      for (let tick = 0; tick < 3; tick += 1) {
        await vi.advanceTimersByTimeAsync(POLL_MS + 1);
      }
      await waitFor(() => expect(screen.queryByText(/database upgrade is pending/i)).toBeNull());
      await waitFor(() => expect(calls.filter((call) => call.key === 'GET /api/v1/roles').length)
        .toBeGreaterThan(rolesBefore));
      await waitFor(() => expect(calls.filter((call) => call.key === 'GET /api/v1/providers').length)
        .toBeGreaterThanOrEqual(providerReadsBefore + 3));
      // After activation the stored roles are shown and editable; the pending text is gone.
      expect(await screen.findByRole('region', { name: 'Fixer' })).toBeTruthy();
      expect(screen.queryByText(/Agent roles are not available until/)).toBeNull();
      expect((await screen.findAllByRole('button', { name: 'Save role' })).length).toBeGreaterThan(0);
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

describe('AppLayout sidebar toggle', () => {
  it('names what pressing it does and reports the state, for the phone and the wide-screen control', async () => {
    mockApi({ 'GET /api/v1/session': () => json(SESSION), 'GET /api/v1/status': () => json(STATUS('normal')) });
    renderApp(shell(), '/');
    // jsdom is wider than the breakpoint: the wide-screen control is the visible one, and the phone one is hidden.
    const wide = await screen.findByRole('button', { name: 'Hide navigation' });
    expect(wide.getAttribute('aria-expanded')).toBe('true');
    await userEvent.click(wide);
    expect(wide.getAttribute('aria-expanded')).toBe('false');
    expect(wide.getAttribute('aria-label')).toBe('Show navigation');

    const phone = screen.getAllByRole('button', { name: 'Show navigation', hidden: true }).find((button) => button !== wide)!;
    expect(phone.getAttribute('aria-expanded')).toBe('false');
    // The stylesheet hides the phone control at this width, so it is clicked directly rather than through the pointer.
    act(() => phone.click());
    expect(phone.getAttribute('aria-label')).toBe('Hide navigation');
    // Following a link closes the phone menu again.
    await userEvent.click(screen.getByRole('link', { name: 'Overview' }));
    expect(phone.getAttribute('aria-expanded')).toBe('false');
  });

  it('closes the phone menu on Escape and returns focus to its toggle, unless an open header menu takes the key', async () => {
    mockApi({ 'GET /api/v1/session': () => json(SESSION), 'GET /api/v1/status': () => json(STATUS('normal')) });
    renderApp(shell(), '/');
    await screen.findByRole('button', { name: 'Hide navigation' });
    const phone = screen.getAllByRole('button', { name: 'Show navigation', hidden: true })[0];
    act(() => phone.click());
    await userEvent.click(screen.getByRole('button', { name: 'Account' }));
    (await screen.findByRole('menuitem', { name: 'Sign out' })).focus();
    await userEvent.keyboard('{Escape}');
    expect(phone.getAttribute('aria-expanded')).toBe('true');

    // jsdom is wide, so the phone toggle is hidden and cannot hold focus: the focus request is what is checked.
    const focus = vi.spyOn(phone, 'focus');
    screen.getByRole('link', { name: 'Overview' }).focus();
    await userEvent.keyboard('{Escape}');
    expect(phone.getAttribute('aria-expanded')).toBe('false');
    expect(focus).toHaveBeenCalled();
  });
});
