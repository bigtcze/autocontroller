import { describe, expect, it } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App } from '../App';
import { apiError, json, lastQueryClient, mockApi, renderApp } from '../test/render';

const STATUS = {
  version: '1.2.3',
  controller: { running: true, health: 'healthy', unit: { state: 'active' } },
  runtime: { live: true, health: 'healthy', unit: { state: 'active' } },
  web: { unit: { state: 'active' } },
  drain: { requested: false },
  pending: { config: false, roles: false, providers: false },
  apply: { record: null, unit: { state: 'unknown' } },
  projects: {},
};

/** A signed-in session whose Overview endpoints answer, so the app shell renders around the providers page. */
const SIGNED_IN = {
  'GET /api/v1/setup': () => json({ required: false }),
  'GET /api/v1/session': () => json({ authenticated: true, csrf_token: 'csrf-1' }),
  'GET /api/v1/status': () => json(STATUS),
  'GET /api/v1/projects': () => json({ projects: [] }),
  'GET /api/v1/engram': () => json({ state: 'healthy', problems: [], notes: [], evidence: 'current' }),
  'GET /api/v1/runtime': () => json({ version: '2.5.1', live: true }),
};

function provider(overrides: Record<string, unknown>) {
  return {
    custom: false,
    configured: false,
    compatibility: null,
    base_url: null,
    models: [],
    methods: [],
    connections: [],
    ...overrides,
  };
}

const GROQ = provider({ id: 'groq', name: 'Groq', methods: [{ type: 'key', label: 'API key' }] });
const ANTHROPIC = provider({
  id: 'anthropic',
  name: 'Anthropic',
  configured: true,
  models: ['claude-sonnet'],
  methods: [{ type: 'key', label: 'API key' }, { type: 'env', names: ['ANTHROPIC_API_KEY'] }],
  connections: [{ type: 'credential', id: 'cred-1', label: 'Work key', method: 'key' }],
});
const GITLAB = provider({
  id: 'gitlab',
  name: 'GitLab',
  methods: [{ type: 'oauth', id: 'pkce', label: 'Browser sign-in' }],
});
const MY_LOCAL = provider({
  id: 'my-local',
  name: 'My Local',
  custom: true,
  configured: true,
  compatibility: 'openai',
  base_url: 'http://localhost:9000/v1',
  models: ['local-1'],
  methods: [{ type: 'key', label: 'Manually enter API Key' }],
});

/** Mocks the signed-in shell plus the given provider routes, then opens the AI Providers page. */
function renderProviders(routes: Parameters<typeof mockApi>[0]) {
  const mock = mockApi({ ...SIGNED_IN, ...routes });
  renderApp(<App />, '/ai-providers');
  return mock;
}

describe('AI providers list', () => {
  it('lists connected providers first and shows connection state as text', async () => {
    renderProviders({ 'GET /api/v1/providers': () => json({ providers: [GROQ, ANTHROPIC] }) });
    const list = await screen.findByRole('group', { name: 'Providers' });
    const rows = within(list).getAllByRole('button');
    expect(rows[0]!.textContent).toContain('Anthropic');
    expect(within(rows[0]!).getByText('Connected')).toBeTruthy();
  });

  it('shows a retryable error on 503 runtime_unavailable, never an empty list', async () => {
    let online = false;
    renderProviders({
      'GET /api/v1/providers': () => (online ? json({ providers: [GROQ] }) : apiError(503, 'runtime_unavailable')),
    });
    expect(await screen.findByText(/AI runtime is not reachable/)).toBeTruthy();
    expect(screen.queryByRole('group', { name: 'Providers' })).toBeNull();
    online = true;
    await userEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByRole('group', { name: 'Providers' })).toBeTruthy();
  });

  it('shows a cold catalog (503 runtime_not_ready) as loading, not as unreachable, and recovers on Retry (#301)', async () => {
    let online = false;
    renderProviders({
      'GET /api/v1/providers': () => (online ? json({ providers: [GROQ] }) : apiError(503, 'runtime_not_ready')),
    });
    expect(await screen.findByText(/still loading its provider catalog/)).toBeTruthy();
    expect(screen.queryByText(/AI runtime is not reachable/)).toBeNull();
    expect(screen.queryByRole('group', { name: 'Providers' })).toBeNull();
    online = true;
    await userEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByRole('group', { name: 'Providers' })).toBeTruthy();
  });
});

describe('connecting and disconnecting', () => {
  it('posts the key once, clears the field, and the key never stays in the DOM', async () => {
    const secret = 'sk-test-0123456789abcdef';
    const { calls } = renderProviders({
      'GET /api/v1/providers': () => json({ providers: [GROQ] }),
      'POST /api/v1/providers/groq/key': () => json({ status: 'ok' }),
    });
    await userEvent.click(await screen.findByRole('button', { name: /Groq/ }));
    await userEvent.type(await screen.findByLabelText(/^API key/), secret);
    await userEvent.click(screen.getByRole('button', { name: 'Save API key' }));
    expect(await screen.findByText('API key saved.')).toBeTruthy();

    const post = calls.find((c) => c.key === 'POST /api/v1/providers/groq/key')!;
    expect(JSON.parse(post.body)).toMatchObject({ key: secret });
    expect(post.headers.get('x-csrf-token')).toBe('csrf-1');
    expect((screen.getByLabelText(/^API key/) as HTMLInputElement).value).toBe('');
    expect(document.body.innerHTML).not.toContain(secret);
  });

  it('asks for confirmation before disconnecting, and deletes only after it', async () => {
    const { calls } = renderProviders({
      'GET /api/v1/providers': () => json({ providers: [ANTHROPIC] }),
      'DELETE /api/v1/providers/anthropic/connections/cred-1': () => json({ status: 'ok' }),
    });
    await userEvent.click(await screen.findByRole('button', { name: /Anthropic/ }));
    await userEvent.click(screen.getByRole('button', { name: 'Disconnect' }));
    const dialog = await screen.findByRole('dialog', { name: 'Disconnect this credential?' });
    expect(calls.some((c) => c.key.startsWith('DELETE'))).toBe(false);
    await userEvent.click(within(dialog).getByRole('button', { name: 'Disconnect' }));
    await waitFor(() => expect(calls.some((c) => c.key.startsWith('DELETE'))).toBe(true));
  });
});

describe('secrets in the query cache', () => {
  it('after a key is saved, no mutation in the MutationCache still holds the key', async () => {
    const secret = 'sk-cache-check-0123456789';
    renderProviders({
      'GET /api/v1/providers': () => json({ providers: [GROQ] }),
      'POST /api/v1/providers/groq/key': () => json({ status: 'ok' }),
    });
    await userEvent.click(await screen.findByRole('button', { name: /Groq/ }));
    await userEvent.type(await screen.findByLabelText(/^API key/), secret);
    await userEvent.click(screen.getByRole('button', { name: 'Save API key' }));
    expect(await screen.findByText('API key saved.')).toBeTruthy();
    // gcTime 0 drops the settled mutation; the cache must not retain its variables (the key).
    await waitFor(() => expect(JSON.stringify(lastQueryClient()?.getMutationCache().getAll().map((m) => m.state.variables) ?? [])).not.toContain(secret));
  });
});

describe('OAuth sign-in', () => {
  it('shows a safe link, pastes the code and completes; a 422 shows the runtime detail', async () => {
    let completes = 0;
    const { calls } = renderProviders({
      'GET /api/v1/providers': () => json({ providers: [GITLAB] }),
      'POST /api/v1/providers/gitlab/oauth': () => json({
        attempt_id: 'att-1',
        url: 'https://gitlab.example/oauth',
        instructions: 'Approve the request in the browser.',
        mode: 'code',
        paste: true,
        expires: null,
      }),
      'GET /api/v1/providers/gitlab/oauth/att-1': () => json({ status: 'pending' }),
      'POST /api/v1/providers/gitlab/oauth/att-1/complete': () => {
        completes += 1;
        return completes === 1
          ? json({ error: 'provider_error', detail: 'The sign-in code was rejected.' }, 422)
          : json({ status: 'ok' });
      },
    });
    await userEvent.click(await screen.findByRole('button', { name: /GitLab/ }));
    await userEvent.click(screen.getByRole('button', { name: 'Start sign-in' }));

    const link = await screen.findByRole('link', { name: 'Open the sign-in page' });
    expect(link.getAttribute('href')).toBe('https://gitlab.example/oauth');
    expect(link.getAttribute('target')).toBe('_blank');
    expect(link.getAttribute('rel')).toBe('noopener noreferrer');

    await userEvent.type(screen.getByLabelText(/^Paste the code/), 'bad-code');
    await userEvent.click(screen.getByRole('button', { name: 'Finish sign-in' }));
    expect(await screen.findByText('The sign-in code was rejected.')).toBeTruthy();
    expect(calls.some((c) => c.key === 'POST /api/v1/providers/gitlab/oauth/att-1/complete')).toBe(true);
  });
});

describe('custom provider', () => {
  it('sends the PUT body without package or npm fields, then stores the key', async () => {
    let created = false;
    const { calls } = renderProviders({
      'GET /api/v1/providers': () => json({ providers: created ? [MY_LOCAL] : [] }),
      'PUT /api/v1/providers/my-local': () => {
        created = true;
        return json({ configured: true, reloaded: true });
      },
      'POST /api/v1/providers/my-local/key': () => json({ status: 'ok' }),
    });
    await userEvent.click(await screen.findByRole('button', { name: 'Custom provider' }));
    await userEvent.type(await screen.findByLabelText(/^Name/), 'My Local');
    await userEvent.type(screen.getByLabelText('Endpoint URL'), 'http://localhost:9000/v1');
    await userEvent.type(screen.getByPlaceholderText('Model ID, for example gpt-4o'), 'local-1');
    await userEvent.click(screen.getByRole('button', { name: 'Add model' }));
    await userEvent.type(screen.getByLabelText('API key (optional)'), 'local-secret');
    await userEvent.click(screen.getByRole('button', { name: 'Save provider' }));
    // After a create, the page selects the new provider, so its connection panel is now showing.
    expect(await screen.findByRole('button', { name: /My Local/, pressed: true })).toBeTruthy();

    const put = calls.find((c) => c.key === 'PUT /api/v1/providers/my-local')!;
    expect(JSON.parse(put.body)).toEqual({
      name: 'My Local',
      compatibility: 'openai',
      base_url: 'http://localhost:9000/v1',
      models: ['local-1'],
    });
    expect(put.body).not.toMatch(/package|npm|sdk/i);
    const putAt = calls.indexOf(put);
    const keyAt = calls.findIndex((c) => c.key === 'POST /api/v1/providers/my-local/key');
    expect(keyAt).toBeGreaterThan(putAt);
  });

  it('confirms a 409 credentials_would_move change and resends with keep_credentials only after confirmation', async () => {
    const refused = 'changing the endpoint of my-local would send its stored credentials elsewhere';
    let puts = 0;
    const { calls } = renderProviders({
      'GET /api/v1/providers': () => json({ providers: [MY_LOCAL] }),
      'PUT /api/v1/providers/my-local': () => {
        puts += 1;
        return puts === 1 ? json({ error: 'credentials_would_move', detail: refused }, 409) : json({ configured: true, reloaded: true });
      },
    });
    await userEvent.click(await screen.findByRole('button', { name: /My Local/ }));
    // A key typed with the refused save: it must not be resent on confirm, and the page must say it was not stored.
    const typedKey = 'local-typed-secret';
    await userEvent.type(screen.getByLabelText('API key (optional)'), typedKey);
    await userEvent.click(await screen.findByRole('button', { name: 'Save provider' }));
    expect(await screen.findByText(refused)).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: 'Change anyway, keep credentials' }));
    await waitFor(() => expect(puts).toBe(2));
    expect(await screen.findByText('Provider saved. The API key was not stored, so enter it again in the connections section.')).toBeTruthy();

    const puts2 = calls.filter((c) => c.key === 'PUT /api/v1/providers/my-local');
    expect(JSON.parse(puts2[0]!.body)).not.toHaveProperty('keep_credentials');
    expect(JSON.parse(puts2[1]!.body)).toMatchObject({ keep_credentials: true });
    expect(calls.some((c) => c.key === 'POST /api/v1/providers/my-local/key')).toBe(false);
    expect(calls.map((c) => c.body).join('\n')).not.toContain(typedKey);
    expect(document.body.innerHTML).not.toContain(typedKey);
  });
});

describe('409 refusals that are not credential routing', () => {
  it('shows a plain refused (still referenced) as an error with no keep-credentials confirmation', async () => {
    const refused = 'my-local is still used by the default model; change those first';
    const { calls } = renderProviders({
      'GET /api/v1/providers': () => json({ providers: [MY_LOCAL] }),
      'PUT /api/v1/providers/my-local': () => json({ error: 'refused', detail: refused }, 409),
    });
    await userEvent.click(await screen.findByRole('button', { name: /My Local/ }));
    await userEvent.click(await screen.findByRole('button', { name: 'Save provider' }));
    expect(await screen.findByText(refused)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Change anyway, keep credentials' })).toBeNull();
    expect(screen.queryByText('Change the endpoint anyway?')).toBeNull();
    // Only the one save was sent: no automatic retry with keep_credentials.
    const puts = calls.filter((c) => c.key === 'PUT /api/v1/providers/my-local');
    expect(puts).toHaveLength(1);
    expect(puts[0]!.body).not.toMatch(/keep_credentials/);
  });
});

describe('needs sign-in', () => {
  const staleConnection = (status: Record<string, unknown>) => ({
    type: 'credential',
    id: 'cred-2',
    label: 'Old key',
    method: 'key',
    status,
  });
  const NEEDS_AUTH = provider({
    id: 'openai',
    name: 'OpenAI',
    configured: true,
    methods: [{ type: 'key', label: 'API key' }],
    connections: [staleConnection({ status: 'needs_auth', message: 'The stored sign-in expired.', url: 'javascript:alert(1)' })],
  });

  it('is never shown as Connected: it shows Needs sign-in and its message, and no unsafe link', async () => {
    renderProviders({
      'GET /api/v1/providers': () => json({ providers: [NEEDS_AUTH] }),
    });
    const row = await screen.findByRole('button', { name: /OpenAI/ });
    expect(within(row).queryByText('Connected')).toBeNull();
    expect(within(row).getByText('Needs sign-in')).toBeTruthy();
    await userEvent.click(row);
    expect(await screen.findByText('The stored sign-in expired.')).toBeTruthy();
    // A javascript: url is never rendered as a link.
    expect(document.querySelector('a[href^="javascript:"]')).toBeNull();
  });

  it('renders an http(s) status url as a safe external link', async () => {
    const withLink = provider({
      id: 'openai',
      name: 'OpenAI',
      configured: true,
      methods: [{ type: 'key', label: 'API key' }],
      connections: [staleConnection({ status: 'needs_auth', url: 'https://auth.example/login' })],
    });
    renderProviders({
      'GET /api/v1/providers': () => json({ providers: [withLink] }),
    });
    await userEvent.click(await screen.findByRole('button', { name: /OpenAI/ }));
    const link = await screen.findByRole('link', { name: 'Open the sign-in link' });
    expect(link.getAttribute('href')).toBe('https://auth.example/login');
    expect(link.getAttribute('target')).toBe('_blank');
    expect(link.getAttribute('rel')).toBe('noopener noreferrer');
  });
});

describe('custom provider outcomes', () => {
  it('reports a partial failure when the key is rejected after the provider was saved', async () => {
    const { calls } = renderProviders({
      'GET /api/v1/providers': () => json({ providers: [MY_LOCAL] }),
      'PUT /api/v1/providers/my-local': () => json({ configured: true, reloaded: true }),
      'POST /api/v1/providers/my-local/key': () => json({ error: 'provider_error', detail: 'Key rejected by the runtime.' }, 422),
    });
    await userEvent.click(await screen.findByRole('button', { name: /My Local/ }));
    await userEvent.type(screen.getByLabelText('API key (optional)'), 'bad-key');
    await userEvent.click(screen.getByRole('button', { name: 'Save provider' }));
    expect(await screen.findByText(/The provider was saved, but the API key was not stored: Key rejected by the runtime/)).toBeTruthy();
    expect(screen.queryByText('Provider saved.')).toBeNull();
    expect(calls.some((c) => c.key === 'POST /api/v1/providers/my-local/key')).toBe(true);
  });

  it('says the change takes effect on restart or reload when the runtime did not reload', async () => {
    renderProviders({
      'GET /api/v1/providers': () => json({ providers: [MY_LOCAL] }),
      'PUT /api/v1/providers/my-local': () => json({ configured: true, reloaded: false }),
    });
    await userEvent.click(await screen.findByRole('button', { name: /My Local/ }));
    await userEvent.click(screen.getByRole('button', { name: 'Save provider' }));
    expect(await screen.findByText('Provider saved. It takes effect when the runtime restarts or reloads.')).toBeTruthy();
  });

  it('says the change takes effect after Apply while the controller runs', async () => {
    renderProviders({
      'GET /api/v1/providers': () => json({ providers: [MY_LOCAL] }),
      'PUT /api/v1/providers/my-local': () => json({ configured: true, reloaded: false, pending_apply: true }),
    });
    await userEvent.click(await screen.findByRole('button', { name: /My Local/ }));
    await userEvent.click(screen.getByRole('button', { name: 'Save provider' }));
    expect(await screen.findByText('Provider saved. It takes effect after Apply, because the controller is running.')).toBeTruthy();
  });

  it('keeps the deferred create visible with its key-not-stored notice, clears the key, and sends no key request', async () => {
    // The runtime catalog does not list the provider until Apply, so the list stays empty after the save.
    const { calls } = renderProviders({
      'GET /api/v1/providers': () => json({ providers: [] }),
      'PUT /api/v1/providers/fresh-local': () => json({ configured: true, reloaded: false, pending_apply: true }),
    });
    await userEvent.click(await screen.findByRole('button', { name: 'Custom provider' }));
    await userEvent.type(await screen.findByLabelText(/^Name/), 'Fresh Local');
    await userEvent.type(screen.getByLabelText('Endpoint URL'), 'https://fresh.example/v1');
    await userEvent.type(screen.getByLabelText('API key (optional)'), 'typed-key');
    await userEvent.click(screen.getByRole('button', { name: 'Save provider' }));
    expect(await screen.findByText('Provider saved. The API key was not stored, because the provider takes effect after Apply. Enter the key after Apply.')).toBeTruthy();
    expect((screen.getByLabelText('API key (optional)') as HTMLInputElement).value).toBe('');
    expect((screen.getByRole('button', { name: 'Save provider' }) as HTMLButtonElement).disabled).toBe(true);
    expect(calls.map((c) => c.key)).toContain('PUT /api/v1/providers/fresh-local');
    expect(calls.some((c) => c.key.endsWith('/key'))).toBe(false);
    expect(calls.map((c) => c.body).join('')).not.toContain('typed-key');
  });
});

describe('deferred apply notices while the controller runs', () => {
  it('applies a saved provider from the same page, once, and shows the recorded outcome', async () => {
    // Regression for #286: a pending provider save used to leave no Apply action on this page. Here the status flags
    // read false after the save (the controller is stopped), so only the save's own pending_apply can ask for Apply.
    // The record changes from `null` to `applied` only after the POST, the way the controller writes it.
    let launched = false;
    let applyCalls = 0;
    const status = () => ({
      ...STATUS,
      pending: { config: false, roles: false, providers: false },
      apply: launched
        ? { record: { status: 'applied', message: 'Applied 1 change.', at: '2026-12-26T10:00:00Z' }, unit: { state: 'inactive' } }
        : { record: null, unit: { state: 'inactive' } },
    });
    const { calls } = renderProviders({
      'GET /api/v1/status': () => json(status()),
      'GET /api/v1/providers': () => json({ providers: [MY_LOCAL] }),
      'PUT /api/v1/providers/my-local': () => json({ configured: true, reloaded: false, pending_apply: true }),
      'POST /api/v1/apply': () => {
        applyCalls += 1;
        launched = true;
        return json({ started: true, unit: 'autocontroller-apply' });
      },
    });
    await userEvent.click(await screen.findByRole('button', { name: /My Local/ }));
    await userEvent.click(screen.getByRole('button', { name: 'Save provider' }));
    expect(await screen.findByText('Provider saved. It takes effect after Apply, because the controller is running.')).toBeTruthy();

    // Exactly one Apply control on the screen. One click launches exactly one apply (asserted below).
    const apply = await screen.findByRole('button', { name: 'Apply all pending changes' });
    expect(screen.getAllByRole('button', { name: 'Apply all pending changes' })).toHaveLength(1);
    await userEvent.click(apply);

    expect(await screen.findByText(/^Applied\. Applied 1 change\.$/)).toBeTruthy();
    expect(applyCalls).toBe(1);
    expect(calls.filter((c) => c.key === 'POST /api/v1/apply')).toHaveLength(1);
  });

  it('on a narrow screen, the open AI Providers drawer shows exactly one Apply control', async () => {
    // The layout bar is covered while the drawer is open, so the drawer's own bar is the only Apply on screen.
    const realMatchMedia = window.matchMedia;
    window.matchMedia = (query: string) => ({ ...realMatchMedia(query), matches: query.includes('max-width') });
    try {
      renderProviders({
        'GET /api/v1/status': () => json({ ...STATUS, pending: { config: true, roles: false, providers: false } }),
        'GET /api/v1/providers': () => json({ providers: [MY_LOCAL] }),
      });
      await userEvent.click(await screen.findByRole('button', { name: /My Local/ }));
      await userEvent.click(await screen.findByRole('button', { name: 'Connections' }));
      expect(await screen.findByRole('dialog')).toBeTruthy();
      expect(await screen.findAllByRole('button', { name: 'Apply all pending changes' })).toHaveLength(1);
    } finally {
      window.matchMedia = realMatchMedia;
    }
  });

  it('says the advanced JSON save takes effect after Apply when the write is pending', async () => {
    const { calls } = renderProviders({
      'GET /api/v1/providers': () => json({ providers: [MY_LOCAL] }),
      'GET /api/v1/provider-config': () => json({ revision: 'rev-1', providers: {} }),
      'PUT /api/v1/provider-config': () => json({ revision: 'rev-2', providers: {}, reloaded: false, pending_apply: true }),
    });
    await userEvent.click(await screen.findByRole('button', { name: /My Local/ }));
    await userEvent.click(await screen.findByRole('button', { name: /Advanced JSON/ }));
    // Save stays disabled until the editor reports a valid change; a trailing space is a valid, no-op edit.
    await userEvent.type(await screen.findByRole('textbox', { name: 'Advanced JSON' }), ' ');
    await userEvent.click(await screen.findByRole('button', { name: 'Save JSON' }));
    expect(await screen.findByText('Provider configuration saved. It takes effect after Apply, because the controller is running.')).toBeTruthy();
    expect(calls.some((c) => c.key === 'PUT /api/v1/provider-config')).toBe(true);
  });

  it('says a removal leaves the runtime after Apply when the delete is pending', async () => {
    renderProviders({
      'GET /api/v1/providers': () => json({ providers: [MY_LOCAL] }),
      'DELETE /api/v1/providers/my-local': () => json({ configured: false, reloaded: false, pending_apply: true }),
    });
    await userEvent.click(await screen.findByRole('button', { name: /My Local/ }));
    await userEvent.click(await screen.findByRole('button', { name: 'Remove provider' }));
    await userEvent.click(await screen.findByRole('button', { name: 'Remove' }));
    expect(await screen.findByText('Provider removed. It leaves the runtime after Apply, because the controller is running.')).toBeTruthy();
  });
});

describe('OAuth poll failure and expiry', () => {
  it('shows the status error with retry and cancel, and stops saying it is waiting', async () => {
    let polls = 0;
    renderProviders({
      'GET /api/v1/providers': () => json({ providers: [GITLAB] }),
      'POST /api/v1/providers/gitlab/oauth': () => json({
        attempt_id: 'att-2', url: 'https://gitlab.example/oauth', instructions: null, mode: 'auto', paste: false, expires: null,
      }),
      'GET /api/v1/providers/gitlab/oauth/att-2': () => {
        polls += 1;
        return apiError(503, 'runtime_unavailable');
      },
      'DELETE /api/v1/providers/gitlab/oauth/att-2': () => json({ status: 'ok' }),
    });
    await userEvent.click(await screen.findByRole('button', { name: /GitLab/ }));
    await userEvent.click(screen.getByRole('button', { name: 'Start sign-in' }));
    expect(await screen.findByText(/AI runtime is not reachable/)).toBeTruthy();
    expect(screen.queryByText('Waiting for the sign-in to finish…')).toBeNull();
    expect(screen.getByRole('button', { name: 'Cancel sign-in' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Retry' })).toBeTruthy();
    expect(polls).toBeGreaterThan(0);
  });

  it('shows the expired state once the attempt expiry has passed, without a server status', async () => {
    const past = Math.floor((Date.now() - 1_000) / 1000);
    renderProviders({
      'GET /api/v1/providers': () => json({ providers: [GITLAB] }),
      'POST /api/v1/providers/gitlab/oauth': () => json({
        attempt_id: 'att-3', url: 'https://gitlab.example/oauth', instructions: null, mode: 'auto', paste: false, expires: past,
      }),
      'GET /api/v1/providers/gitlab/oauth/att-3': () => json({ status: 'pending' }),
    });
    await userEvent.click(await screen.findByRole('button', { name: /GitLab/ }));
    await userEvent.click(screen.getByRole('button', { name: 'Start sign-in' }));
    expect(await screen.findByText('The sign-in expired. Start again.')).toBeTruthy();
  });
});

describe('startup wait holds through a slow recheck on another page (#288 review B)', () => {
  it('keeps the waiting line, not a loader, while a recheck of the runtime 503 is in flight', async () => {
    // The apply unit runs: the runtime is starting after Apply, so its 503 is a wait. Each recheck is slow.
    let reads = 0;
    let release: () => void = () => undefined;
    const slow = new Promise<void>((resolve) => { release = resolve; });
    renderProviders({
      'GET /api/v1/status': () => json({
        ...STATUS,
        runtime: { live: false, health: 'unknown', unit: { state: 'activating' } },
        apply: { record: { status: 'applying', message: 'applying', at: 't1' }, unit: { state: 'activating' }, wait: 'pending' },
      }),
      'GET /api/v1/providers': async () => {
        reads += 1;
        if (reads > 1) {
          // A slow recheck: the request is in flight while the test looks at the screen.
          await slow;
        }
        return apiError(503, 'runtime_unavailable');
      },
    });
    expect(await screen.findByText(/The AI runtime is starting after Apply/, {}, { timeout: 5000 })).toBeTruthy();
    // Wait for the recheck to start (the interval fires every LIVE_POLL_MS): the second read is now in flight.
    await waitFor(() => expect(reads).toBeGreaterThan(1), { timeout: 8000 });
    expect(screen.getByText(/The AI runtime is starting after Apply/)).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    release();
  }, 20000);
});

describe('a held startup error never flashes as an alert at recovery (#288 review B)', () => {
  it('after the runtime answers, the list shows and no alert appears from the held error', async () => {
    let online = false;
    renderProviders({
      'GET /api/v1/status': () => json({
        ...STATUS,
        runtime: { live: false, health: 'unknown', unit: { state: 'activating' } },
        apply: { record: { status: 'applying', message: 'applying', at: 't1' }, unit: { state: 'activating' }, wait: 'pending' },
      }),
      'GET /api/v1/providers': () => (online ? json({ providers: [GROQ] }) : apiError(503, 'runtime_unavailable')),
    });
    expect(await screen.findByText(/The AI runtime is starting after Apply/, {}, { timeout: 5000 })).toBeTruthy();
    online = true;
    // The next recheck answers: the list appears, and at no point is the held error shown as a red alert.
    expect(await screen.findByRole('group', { name: 'Providers' }, { timeout: 8000 })).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.queryByText(/The AI runtime is starting after Apply/)).toBeNull();
  }, 20000);
});
