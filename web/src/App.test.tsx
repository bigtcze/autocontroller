import { describe, expect, it } from 'vitest';
import { onlineManager } from '@tanstack/react-query';
// Testing-library's findBy* / getBy* throw when nothing matches, so plain truthy checks are sufficient here.
import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App } from './App';
import { apiError, json, lastQueryClient, mockApi, renderApp } from './test/render';
import { EventSourceStub } from './test/setup';

const STATUS = {
  version: '1.2.3',
  controller: { running: true, health: 'healthy', unit: { state: 'active' } },
  runtime: { live: true, health: 'healthy', unit: { state: 'active' } },
  web: { unit: { state: 'active' } },
  drain: { requested: false },
  pending: { config: false, roles: false },
  apply: { record: null, unit: { state: 'unknown' } },
  projects: { 'example-project': 'IDLE' },
};
const PROJECTS = { projects: [{ name: 'example-project', repo: 'example-owner/example-project', enabled: true, state: 'IDLE' }] };
const ENGRAM = { state: 'healthy', problems: [], notes: [], evidence: 'current' };
const RUNTIME = { version: '2.5.1', live: true };

/** A signed-in session with every Overview endpoint answering normally. Tests override only the routes they change. */
const SIGNED_IN = {
  'GET /api/v1/setup': () => json({ required: false }),
  'GET /api/v1/session': () => json({ authenticated: true, csrf_token: 'csrf-1' }),
  'GET /api/v1/status': () => json(STATUS),
  'GET /api/v1/projects': () => json(PROJECTS),
  'GET /api/v1/engram': () => json(ENGRAM),
  'GET /api/v1/runtime': () => json(RUNTIME),
};

const PASSWORD = 'correct horse battery';

describe('authentication gate', () => {
  it('shows setup when no admin exists, and the setup token goes to the setup endpoint', async () => {
    const { calls } = mockApi({
      'GET /api/v1/setup': () => json({ required: true }),
      'GET /api/v1/session': () => json({ error: 'unauthenticated', detail: '' }, 401),
      'POST /api/v1/setup': () => json({ csrf_token: 'csrf-1' }),
      // The first-run landing is the wizard, which reads these; an empty install answers with nothing configured.
      'GET /api/v1/github': () => json({ logged_in: false, token_env: false, scopes: [], required_scopes: ['repo'], missing_scopes: ['repo'], ok: false }),
      'GET /api/v1/providers': () => json({ providers: [] }),
      'GET /api/v1/models': () => json({ models: [], source: 'cache' }),
      'GET /api/v1/roles': () => json({ roles: {}, restart_hint: '' }),
      'GET /api/v1/projects': () => json({ projects: [] }),
      'GET /api/v1/status': () => json({ version: '1.2.3', controller: { running: false, health: 'unknown', unit: { state: 'inactive' } },
        runtime: { live: false, health: 'unknown', unit: { state: 'inactive' } }, web: { unit: { state: 'active' } }, drain: { requested: false },
        pending: { config: false, roles: false, providers: false }, apply: { record: null, unit: { state: 'inactive' } }, projects: {} }),
      'GET /api/v1/onboarding': () => json({ record: null, unit: { state: 'inactive' } }),
    });
    renderApp(<App />);
    await userEvent.type(await screen.findByLabelText(/setup token/i), 'token-0123456789abcdef');
    await userEvent.type(screen.getByLabelText(/^new password/i), PASSWORD);
    await userEvent.type(screen.getByLabelText(/confirm password/i), PASSWORD);
    await userEvent.click(screen.getByRole('button', { name: /create administrator/i }));
    await waitFor(() => expect(calls.some((c) => c.key === 'POST /api/v1/setup')).toBe(true));
    const body = JSON.parse(calls.find((c) => c.key === 'POST /api/v1/setup')!.body);
    expect(body).toEqual({ token: 'token-0123456789abcdef', password: PASSWORD });
    // The first-run landing is the setup wizard, reached through the authenticated shell.
    expect(await screen.findByRole('heading', { name: 'Setup' })).toBeTruthy();
  });

  it('shows the login error for a wrong password and maps rate limiting to a wait message', async () => {
    let attempts = 0;
    mockApi({
      'GET /api/v1/setup': () => json({ required: false }),
      'GET /api/v1/session': () => json({ error: 'unauthenticated', detail: '' }, 401),
      'POST /api/v1/login': () => {
        attempts += 1;
        return attempts === 1
          ? apiError(401, 'invalid_credentials')
          : apiError(429, 'rate_limited', { 'Retry-After': '42' });
      },
    });
    renderApp(<App />);
    const password = await waitFor(() => {
      const input = document.querySelector<HTMLInputElement>('input[type="password"]');
      if (!input) throw new Error('password field not rendered yet');
      return input;
    });
    await userEvent.type(password, 'wrong-password-value');
    await userEvent.click(screen.getByRole('button', { name: /sign in/i }));
    expect(await screen.findByText('The password is incorrect.')).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: /sign in/i }));
    expect(await screen.findByText(/Wait 42 seconds/)).toBeTruthy();
  });

  it('a 401 from a signed-in request sends the user back to login', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => apiError(401, 'unauthenticated'),
      'GET /api/v1/projects': () => apiError(401, 'unauthenticated'),
      'GET /api/v1/engram': () => apiError(401, 'unauthenticated'),
      'GET /api/v1/runtime': () => apiError(401, 'unauthenticated'),
    });
    renderApp(<App />);
    expect(await screen.findByRole('button', { name: /sign in/i })).toBeTruthy();
  });
});

describe('overview and navigation', () => {
  it('renders real state with translated labels, not raw backend values', async () => {
    mockApi(SIGNED_IN);
    renderApp(<App />);
    expect(await screen.findByText('1.2.3')).toBeTruthy();
    // Overview rows carry no repository line (the name links to the project); the repository is on Projects.
    expect(within(screen.getByRole('main')).queryByText('example-owner/example-project')).toBeNull();
    expect(screen.getByText('2.5.1')).toBeTruthy();
    // controller, runtime and web units are all 'active' in the fixture, so the label appears more than once.
    expect((await screen.findAllByText('Active')).length).toBeGreaterThan(0);
    expect(await screen.findByText('Idle')).toBeTruthy();
    // Controller and runtime are both active and healthy, and Engram is healthy: three green Healthy badges.
    expect((await screen.findAllByText('Healthy')).length).toBe(3);
    expect(screen.queryByText('IDLE')).toBeNull();
    expect(screen.queryByText('healthy')).toBeNull();
  });

  it('keeps the last good state when the live stream sends an error, then applies a live project-state change', async () => {
    mockApi(SIGNED_IN);
    renderApp(<App />);
    expect(await screen.findByText('Idle')).toBeTruthy();
    await waitFor(() => expect(EventSourceStub.instances.length).toBeGreaterThan(0));

    // The backend emits {"error": "status_unavailable"} when status reads fail. It must not blank the page.
    act(() => EventSourceStub.emit('status', { error: 'status_unavailable' }));
    expect(screen.getByRole('heading', { name: 'Overview' })).toBeTruthy();
    expect(await screen.findByText('Idle')).toBeTruthy();

    // A valid snapshot with a changed project state updates the project badge.
    act(() => EventSourceStub.emit('status', { ...STATUS, projects: { 'example-project': 'RUNNING' } }));
    expect(await screen.findByText('Running')).toBeTruthy();
    expect(screen.queryByText('Idle')).toBeNull();
  });

  it('shows no stale Healthy or Running after a failed status refetch (#330 review)', async () => {
    let failStatus = false;
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => (failStatus ? apiError(500, 'internal') : json(STATUS)),
    });
    renderApp(<App />);
    expect((await screen.findAllByText('Healthy')).length).toBe(3);
    expect(await screen.findByText('Idle')).toBeTruthy();
    // The retained data is good; the refetch fails. The status cards must show the error, not the last good badges.
    failStatus = true;
    await act(async () => {
      await lastQueryClient()?.refetchQueries({ queryKey: ['status'] });
    });
    expect(await screen.findByRole('button', { name: /retry/i })).toBeTruthy();
    expect(screen.queryByText('Running')).toBeNull();
    // The project row falls back to /projects (its own, fresh query), not to the retained status snapshot.
    expect(screen.getByText('Idle')).toBeTruthy();
    // The controller and runtime health badges come from the status snapshot: none remains. Engram is its own query
    // and still answers, so its one Healthy badge is correct.
    expect(screen.queryAllByText('Healthy')).toHaveLength(1);
  });

  it('shows no stale Healthy when the browser goes offline, and recovers on reconnect (#330 review)', async () => {
    let offline = false;
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => (offline ? Promise.reject(new TypeError('Failed to fetch')) : json(STATUS)),
      'GET /api/v1/projects': () => (offline ? Promise.reject(new TypeError('Failed to fetch')) : json(PROJECTS)),
      'GET /api/v1/engram': () => (offline ? Promise.reject(new TypeError('Failed to fetch')) : json(ENGRAM)),
      'GET /api/v1/runtime': () => (offline ? Promise.reject(new TypeError('Failed to fetch')) : json(RUNTIME)),
    });
    renderApp(<App />);
    expect((await screen.findAllByText('Healthy')).length).toBe(3);
    offline = true;
    await act(async () => {
      onlineManager.setOnline(false);
      for (const key of ['status', 'projects', 'engram', 'runtime']) {
        await lastQueryClient()?.refetchQueries({ queryKey: [key] });
      }
    });
    // Offline, the queries fail rather than pausing: the cards show the error, and no retained Healthy or Running stays.
    expect(await screen.findAllByRole('button', { name: /retry/i })).not.toHaveLength(0);
    expect(screen.queryByText('Healthy')).toBeNull();
    expect(screen.queryByText('Running')).toBeNull();
    // Reconnect: the browser is back and the server answers, so the queries refetch and the badges return.
    offline = false;
    await act(async () => {
      onlineManager.setOnline(true);
    });
    expect((await screen.findAllByText('Healthy')).length).toBe(3);
  });

  it('shows no stale Healthy after a failed Engram or runtime refetch (#330 review)', async () => {
    let failEngram = false;
    let failRuntime = false;
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/engram': () => (failEngram ? apiError(500, 'internal') : json(ENGRAM)),
      'GET /api/v1/runtime': () => (failRuntime ? apiError(500, 'internal') : json(RUNTIME)),
    });
    renderApp(<App />);
    expect((await screen.findAllByText('Healthy')).length).toBe(3);
    expect(await screen.findByText('2.5.1')).toBeTruthy();
    failEngram = true;
    failRuntime = true;
    await act(async () => {
      await lastQueryClient()?.refetchQueries({ queryKey: ['engram'] });
      await lastQueryClient()?.refetchQueries({ queryKey: ['runtime'] });
    });
    // Each card shows its own error. The retained runtime version is gone. The controller and runtime health badges
    // are still Healthy from the status snapshot, which did not fail; only the Engram badge (its own query) is gone.
    expect(await screen.findAllByRole('button', { name: /retry/i })).not.toHaveLength(0);
    for (const retry of screen.getAllByRole('button', { name: /retry/i })) {
      expect(retry.closest('dl')).toBeNull();
    }
    expect(screen.queryByText('2.5.1')).toBeNull();
    expect(screen.queryAllByText('Healthy')).toHaveLength(2);
  });

  it('shows an active but unhealthy runtime as Unhealthy, with the restart notice separate from health', async () => {
    const restarted = {
      ...STATUS,
      runtime: { live: true, health: 'unhealthy', unit: { state: 'active' },
        last_restart: { at: '2026-12-29T01:00:00Z', restarts: 2 } },
    };
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(restarted) });
    renderApp(<App />);
    expect(await screen.findByText('Unhealthy')).toBeTruthy();
    expect(screen.queryByText('Active')).toBeTruthy(); // the controller and web units are active; the runtime shows health
    const at = new Date('2026-12-29T01:00:00Z').toLocaleString();
    const notice = await screen.findByText(`The runtime restarted automatically at ${at} (2 restart(s) recorded).`, { exact: false });
    // Messages sit beside the system facts, not inside one, so they never widen or reorder them.
    expect(notice.closest('dl')).toBeNull();
  });

  it('offers Finish setup on Overview only while no project is configured', async () => {
    mockApi({ ...SIGNED_IN, 'GET /api/v1/projects': () => json({ projects: [] }) });
    const { unmount } = renderApp(<App />);
    expect(await screen.findByRole('link', { name: 'Finish setup' })).toBeTruthy();
    unmount();

    mockApi(SIGNED_IN);
    renderApp(<App />);
    expect(await screen.findByText('example-project')).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'Finish setup' })).toBeNull();
  });

  it('shows an actionable message for 503 runtime_unavailable, with the rest of the page still usable', async () => {
    mockApi({ ...SIGNED_IN, 'GET /api/v1/runtime': () => apiError(503, 'runtime_unavailable') });
    renderApp(<App />);
    expect(await screen.findByText(/AI runtime is not reachable/)).toBeTruthy();
    expect(screen.getByText('example-project')).toBeTruthy();
  });

  it('shows a network failure with a retry action', async () => {
    let online = false;
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => {
        if (!online) throw new TypeError('Failed to fetch');
        return json(STATUS);
      },
    });
    renderApp(<App />);
    // The query retries once (about 1 s) before it shows the error, so allow for the retry delay here.
    expect(await screen.findByText(/Cannot reach the controller/, {}, { timeout: 5000 })).toBeTruthy();
    online = true;
    await userEvent.click(screen.getByRole('button', { name: /retry/i }));
    expect(await screen.findByText('1.2.3')).toBeTruthy();
  });

  it('routes /logs and /troubleshooting to their pages, not to a placeholder', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/logs': () => json({ available: true, reason: null, items: [], older: null, newest: null, truncated: false }),
      'GET /api/v1/troubleshooting': () => json({ generated_at: 1, status: {}, engram: {}, runtime: {}, controller: {},
        components: {}, projects: [], logs: { available: true, reason: null, items: [] } }),
    });
    renderApp(<App />, '/logs');
    expect(await screen.findByRole('heading', { name: 'Logs' })).toBeTruthy();
    expect(screen.queryByText('Not available yet')).toBeNull();
  });

  it('routes /troubleshooting to the Troubleshooting page', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/troubleshooting': () => json({ generated_at: 1, status: {}, engram: {}, runtime: {}, controller: {},
        components: {}, projects: [], logs: { available: true, reason: null, items: [] } }),
    });
    renderApp(<App />, '/troubleshooting');
    expect(await screen.findByRole('heading', { name: 'Troubleshooting' })).toBeTruthy();
    expect(screen.queryByText('Not available yet')).toBeNull();
  });

  it('exposes all thirteen navigation entries, grouped by task, and marks only the current page', async () => {
    mockApi({ ...SIGNED_IN, 'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }) });
    renderApp(<App />, '/projects');
    const nav = await screen.findByRole('navigation', { name: /main navigation/i });
    const names = (group: string) => within(within(nav).getByRole('group', { name: group })).getAllByRole('link')
      .map((link) => link.textContent);
    expect(names('Work')).toEqual(['Overview', 'Projects', 'Sessions', 'Releases']);
    expect(names('Configuration')).toEqual(['AI Agents', 'AI Providers', 'Models', 'MCP Servers', 'Settings', 'Setup']);
    expect(names('Diagnostics')).toEqual(['Logs', 'Memory', 'Troubleshooting']);
    expect(within(nav).getAllByRole('link')).toHaveLength(13);
    const current = () => within(nav).getAllByRole('link').filter((link) => link.getAttribute('aria-current') === 'page')
      .map((link) => link.textContent);
    expect(current()).toEqual(['Projects']);
    await userEvent.click(within(nav).getByRole('link', { name: 'Overview' }));
    expect(current()).toEqual(['Overview']);
  });

  it('reaches the password change page from the account menu', async () => {
    mockApi(SIGNED_IN);
    renderApp(<App />);
    await userEvent.click(await screen.findByRole('button', { name: 'Account' }));
    await userEvent.click(await screen.findByRole('menuitem', { name: 'Change password' }));
    expect(await screen.findByRole('heading', { name: 'Change password' })).toBeTruthy();
  });

  it('sign-out posts with the CSRF token and returns to the login screen', async () => {
    const { calls } = mockApi({
      ...SIGNED_IN,
      'POST /api/v1/logout': () => json({ status: 'ok' }),
    });
    renderApp(<App />);
    await userEvent.click(await screen.findByRole('button', { name: 'Account' }));
    await userEvent.click(await screen.findByRole('menuitem', { name: 'Sign out' }));
    expect(await screen.findByRole('button', { name: /sign in/i })).toBeTruthy();
    const logout = calls.find((c) => c.key === 'POST /api/v1/logout')!;
    expect(logout.headers.get('x-csrf-token')).toBe('csrf-1');
    // The server refuses a mutation without application/json (415) even when there is no body.
    expect(logout.headers.get('content-type')).toBe('application/json');
  });

  it('a failed sign-out keeps the user signed in and shows the error', async () => {
    mockApi({
      ...SIGNED_IN,
      'POST /api/v1/logout': () => apiError(503, 'auth_unavailable'),
    });
    renderApp(<App />);
    await userEvent.click(await screen.findByRole('button', { name: 'Account' }));
    await userEvent.click(await screen.findByRole('menuitem', { name: 'Sign out' }));
    expect(await screen.findByText(/Sign-in is temporarily unavailable/)).toBeTruthy();
    expect(screen.getByRole('heading', { name: 'Overview' })).toBeTruthy();
  });

  it('password change posts the new password with the CSRF token and shows success', async () => {
    const { calls } = mockApi({
      ...SIGNED_IN,
      'POST /api/v1/password': () => json({ status: 'ok' }),
    });
    renderApp(<App />, '/account/password');
    await userEvent.type(await screen.findByLabelText(/^Current password/), 'correct horse battery');
    await userEvent.type(screen.getByLabelText(/^New password/), 'a brand new passphrase');
    await userEvent.type(screen.getByLabelText(/^Confirm new password/), 'a brand new passphrase');
    await userEvent.click(screen.getByRole('button', { name: 'Change password' }));
    expect(await screen.findByText('Password changed. Other sessions were signed out.')).toBeTruthy();
    const change = calls.find((c) => c.key === 'POST /api/v1/password')!;
    expect(change.headers.get('content-type')).toBe('application/json');
    expect(JSON.parse(change.body)).toEqual({
      current_password: 'correct horse battery',
      new_password: 'a brand new passphrase',
    });
    expect(change.headers.get('x-csrf-token')).toBe('csrf-1');
  });

  it('theme control changes the color scheme', async () => {
    mockApi(SIGNED_IN);
    renderApp(<App />, '/', { persistColorScheme: true });
    await userEvent.click(await screen.findByRole('radio', { name: 'Dark' }));
    await waitFor(() => expect(window.localStorage.getItem('autocontroller-color-scheme')).toBe('dark'));
  });
});
