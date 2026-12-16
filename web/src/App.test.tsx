import { describe, expect, it, vi } from 'vitest';
// Testing-library's findBy* / getBy* throw when nothing matches, so plain truthy checks are sufficient here.
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App } from './App';
import { apiError, json, mockApi, renderApp } from './test/render';
import { EventSourceStub } from './test/eventSource';

const STATUS = {
  version: '1.2.3',
  controller: { running: true, unit: { state: 'active' } },
  runtime: { live: true, unit: { state: 'active' } },
  web: { unit: { state: 'active' } },
  drain: { requested: false },
  pending: { config: false, roles: false },
  apply: { record: null, unit: { state: 'unknown' } },
  projects: { 'example-project': 'IDLE' },
};
const PROJECTS = { projects: [{ name: 'example-project', repo: 'example-owner/example-project', enabled: true, state: 'IDLE' }] };
const ENGRAM = { state: 'healthy', problems: [], notes: [], evidence: 'current' };
const RUNTIME = { version: '2.5.1', live: true };

const PASSWORD = 'correct horse battery';

describe('authentication gate', () => {
  it('shows setup when no admin exists, and the setup token goes to the setup endpoint', async () => {
    const { calls } = mockApi({
      'GET /api/v1/setup': () => json({ required: true }),
      'GET /api/v1/session': () => json({ error: 'unauthenticated', detail: '' }, 401),
      'POST /api/v1/setup': () => json({ csrf_token: 'csrf-1' }),
    });
    renderApp(<App />);
    await userEvent.type(await screen.findByLabelText(/setup token/i), 'token-0123456789abcdef');
    await userEvent.type(screen.getByLabelText(/^new password/i), PASSWORD);
    await userEvent.type(screen.getByLabelText(/confirm password/i), PASSWORD);
    await userEvent.click(screen.getByRole('button', { name: /create administrator/i }));
    await waitFor(() => expect(calls.some((c) => c.key === 'POST /api/v1/setup')).toBe(true));
    const body = JSON.parse(String(calls.find((c) => c.key === 'POST /api/v1/setup')!.init?.body));
    expect(body).toEqual({ token: 'token-0123456789abcdef', password: PASSWORD });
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
      'GET /api/v1/setup': () => json({ required: false }),
      'GET /api/v1/session': () => json({ authenticated: true, csrf_token: 'csrf-1' }),
      'GET /api/v1/status': () => apiError(401, 'unauthenticated'),
      'GET /api/v1/projects': () => apiError(401, 'unauthenticated'),
      'GET /api/v1/engram': () => apiError(401, 'unauthenticated'),
      'GET /api/v1/runtime': () => apiError(401, 'unauthenticated'),
      'GET /api/v1/events': () => apiError(401, 'unauthenticated'),
    });
    vi.stubGlobal('EventSource', EventSourceStub);
    renderApp(<App />);
    expect(await screen.findByRole('button', { name: /sign in/i })).toBeTruthy();
  });
});

describe('overview and navigation', () => {
  it('renders the real controller state from the management API', async () => {
    mockApi({
      'GET /api/v1/setup': () => json({ required: false }),
      'GET /api/v1/session': () => json({ authenticated: true, csrf_token: 'csrf-1' }),
      'GET /api/v1/status': () => json(STATUS),
      'GET /api/v1/projects': () => json(PROJECTS),
      'GET /api/v1/engram': () => json(ENGRAM),
      'GET /api/v1/runtime': () => json(RUNTIME),
    });
    vi.stubGlobal('EventSource', EventSourceStub);
    renderApp(<App />);
    expect(await screen.findByText('1.2.3')).toBeTruthy();
    expect(within(screen.getByRole('main')).getByText('example-owner/example-project')).toBeTruthy();
    expect(screen.getByText('2.5.1')).toBeTruthy();
  });

  it('shows an actionable message for 503 runtime_unavailable, with the rest of the page still usable', async () => {
    mockApi({
      'GET /api/v1/setup': () => json({ required: false }),
      'GET /api/v1/session': () => json({ authenticated: true, csrf_token: 'csrf-1' }),
      'GET /api/v1/status': () => json(STATUS),
      'GET /api/v1/projects': () => json(PROJECTS),
      'GET /api/v1/engram': () => json(ENGRAM),
      'GET /api/v1/runtime': () => apiError(503, 'runtime_unavailable'),
    });
    vi.stubGlobal('EventSource', EventSourceStub);
    renderApp(<App />);
    expect(await screen.findByText(/AI runtime is not reachable/)).toBeTruthy();
    expect(screen.getByText('example-project')).toBeTruthy();
  });

  it('shows a network failure with a retry action', async () => {
    let online = false;
    mockApi({
      'GET /api/v1/setup': () => json({ required: false }),
      'GET /api/v1/session': () => json({ authenticated: true, csrf_token: 'csrf-1' }),
      'GET /api/v1/status': () => {
        if (!online) throw new TypeError('Failed to fetch');
        return json(STATUS);
      },
      'GET /api/v1/projects': () => json(PROJECTS),
      'GET /api/v1/engram': () => json(ENGRAM),
      'GET /api/v1/runtime': () => json(RUNTIME),
    });
    vi.stubGlobal('EventSource', EventSourceStub);
    renderApp(<App />);
    // The query retries once (about 1 s) before it shows the error, so allow for the retry delay here.
    expect(await screen.findByText(/Cannot reach the controller/, {}, { timeout: 5000 })).toBeTruthy();
    online = true;
    await userEvent.click(screen.getByRole('button', { name: /retry/i }));
    expect(await screen.findByText('1.2.3')).toBeTruthy();
  });

  it('exposes all ten navigation entries with accessible names', async () => {
    mockApi({
      'GET /api/v1/setup': () => json({ required: false }),
      'GET /api/v1/session': () => json({ authenticated: true, csrf_token: 'csrf-1' }),
      'GET /api/v1/status': () => json(STATUS),
      'GET /api/v1/projects': () => json(PROJECTS),
      'GET /api/v1/engram': () => json(ENGRAM),
      'GET /api/v1/runtime': () => json(RUNTIME),
    });
    vi.stubGlobal('EventSource', EventSourceStub);
    renderApp(<App />);
    const nav = await screen.findByRole('navigation', { name: /main navigation/i });
    const names = within(nav).getAllByRole('link').map((link) => link.textContent);
    expect(names).toEqual([
      'Overview', 'Projects', 'Sessions', 'AI Agents', 'AI Providers', 'Models', 'MCP Servers', 'Logs', 'Releases',
      'Settings',
    ]);
  });

  it('shows translated status labels instead of raw backend values', async () => {
    mockApi({
      'GET /api/v1/setup': () => json({ required: false }),
      'GET /api/v1/session': () => json({ authenticated: true, csrf_token: 'csrf-1' }),
      'GET /api/v1/status': () => json(STATUS),
      'GET /api/v1/projects': () => json(PROJECTS),
      'GET /api/v1/engram': () => json(ENGRAM),
      'GET /api/v1/runtime': () => json(RUNTIME),
    });
    vi.stubGlobal('EventSource', EventSourceStub);
    renderApp(<App />);
    // controller, runtime and web units are all 'active' in the fixture, so the label appears more than once.
    expect((await screen.findAllByText('Active')).length).toBeGreaterThan(0);
    expect(screen.getByText('Idle')).toBeTruthy();
    expect(screen.getByText('Healthy')).toBeTruthy();
    expect(screen.queryByText('IDLE')).toBeNull();
    expect(screen.queryByText('healthy')).toBeNull();
  });

  it('reaches the password change page from the account menu', async () => {
    mockApi({
      'GET /api/v1/setup': () => json({ required: false }),
      'GET /api/v1/session': () => json({ authenticated: true, csrf_token: 'csrf-1' }),
      'GET /api/v1/status': () => json(STATUS),
      'GET /api/v1/projects': () => json(PROJECTS),
      'GET /api/v1/engram': () => json(ENGRAM),
      'GET /api/v1/runtime': () => json(RUNTIME),
    });
    vi.stubGlobal('EventSource', EventSourceStub);
    renderApp(<App />);
    await userEvent.click(await screen.findByRole('button', { name: 'Account' }));
    await userEvent.click(await screen.findByRole('menuitem', { name: 'Change password' }));
    expect(await screen.findByRole('heading', { name: 'Change password' })).toBeTruthy();
  });

  it('theme control changes the color scheme', async () => {
    mockApi({
      'GET /api/v1/setup': () => json({ required: false }),
      'GET /api/v1/session': () => json({ authenticated: true, csrf_token: 'csrf-1' }),
      'GET /api/v1/status': () => json(STATUS),
      'GET /api/v1/projects': () => json(PROJECTS),
      'GET /api/v1/engram': () => json(ENGRAM),
      'GET /api/v1/runtime': () => json(RUNTIME),
    });
    vi.stubGlobal('EventSource', EventSourceStub);
    renderApp(<App />, '/', { persistColorScheme: true });
    await userEvent.click(await screen.findByRole('radio', { name: 'Dark' }));
    await waitFor(() => expect(window.localStorage.getItem('autocontroller-color-scheme')).toBe('dark'));
  });
});
