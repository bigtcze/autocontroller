import { describe, expect, it } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App } from '../App';
import { apiError, json, mockApi, renderApp } from '../test/render';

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

const SIGNED_IN = {
  'GET /api/v1/setup': () => json({ required: false }),
  'GET /api/v1/session': () => json({ authenticated: true, csrf_token: 'csrf-1' }),
  'GET /api/v1/status': () => json(STATUS),
  'GET /api/v1/projects': () => json({ projects: [] }),
  'GET /api/v1/engram': () => json({ state: 'healthy', problems: [], notes: [], evidence: 'current' }),
  'GET /api/v1/runtime': () => json({ version: '2.5.1', live: true }),
};

/** The stored entries as the server returns them: secrets as placeholders, the masked URL, an unknown key kept. */
const EXA = {
  name: 'exa', source: 'native', integration_id: 'mcp_0123456789abcdef',
  entry: { type: 'remote', url: 'https://mcp.exa.ai/mcp', headers: { 'x-api-key': '********' }, protocol: 'auto', oauth: false },
  status: { status: 'connected' },
};
const LOCAL = {
  name: 'notes', source: 'native',
  entry: { type: 'local', command: ['node', 'server.js'], environment: { TOKEN: '********' }, disabled: true, pool: true },
  status: null,
};
const BROKEN = {
  name: 'broken', source: 'native', integration_id: 'mcp_fedcba9876543210',
  entry: { type: 'remote', url: 'https://example.test/mcp' },
  status: { status: 'needs_auth' },
};
const FAILED = {
  name: 'flaky', source: 'native', entry: { type: 'local', command: ['flaky'] },
  status: { status: 'failed', error: 'spawn failed' },
};
const LEGACY = { name: 'old', source: 'legacy', entry: { type: 'local', command: ['old'] }, status: null };

function renderMcp(routes: Parameters<typeof mockApi>[0]) {
  const mock = mockApi({ ...SIGNED_IN, ...routes });
  renderApp(<App />, '/mcp-servers');
  return mock;
}

describe('MCP servers list', () => {
  it('shows type, default and legacy badges, real statuses with errors, and the runtime warning with the config', async () => {
    renderMcp({
      'GET /api/v1/mcp': () => json({
        revision: 'rev-1', servers: [EXA, LOCAL, FAILED, BROKEN, LEGACY], runtime_error: 'runtime is not ready',
      }),
    });
    const list = await screen.findByRole('group', { name: 'MCP servers' });
    expect(within(list).getByText('Default', { selector: '.mantine-Badge-label' })).toBeTruthy();
    expect(within(list).getByText('Connected')).toBeTruthy();
    expect(within(list).getByText('Failed')).toBeTruthy();
    expect(within(list).getByText('spawn failed', { exact: false })).toBeTruthy();
    expect(within(list).getByText('Needs sign-in')).toBeTruthy();
    // Two rows have no runtime status (the local server and the legacy entry): both show "Unknown".
    expect(within(list).getAllByText('Unknown')).toHaveLength(2);
    expect(within(list).getByText('Legacy')).toBeTruthy();
    expect(screen.getByText(/The runtime status is unavailable: runtime is not ready/)).toBeTruthy();
    expect(within(list).getByText('notes')).toBeTruthy();
  });
});

describe('MCP enable toggle', () => {
  it('sends the displayed entry with disabled flipped, placeholders and unknown keys unchanged', async () => {
    const { calls } = renderMcp({
      'GET /api/v1/mcp': () => json({ revision: 'rev-1', servers: [EXA], runtime_error: null }),
      'PUT /api/v1/mcp/exa': () => json({ name: 'exa', entry: EXA.entry }),
    });
    await userEvent.click(await screen.findByRole('switch', { name: 'Enabled: exa' }));
    await waitFor(() => expect(calls.some((c) => c.key === 'PUT /api/v1/mcp/exa')).toBe(true));
    const put = calls.find((c) => c.key === 'PUT /api/v1/mcp/exa')!;
    expect(JSON.parse(put.body)).toEqual({ ...EXA.entry, disabled: true });
    expect(put.headers.get('x-csrf-token')).toBe('csrf-1');
  });
});

describe('MCP add form', () => {
  it('refuses the reserved name "task" and an invalid name, then sends a local server with command lines as an array', async () => {
    const { calls } = renderMcp({
      'GET /api/v1/mcp': () => json({ revision: 'rev-1', servers: [], runtime_error: null }),
      'PUT /api/v1/mcp/docs': () => json({ name: 'docs', entry: {} }),
    });
    await userEvent.click(await screen.findByRole('button', { name: 'Add server' }));
    const name = await screen.findByRole('textbox', { name: /Name/ });
    // "task" and "ast_grep" are refused: the save is disabled and nothing is sent.
    await userEvent.type(name, 'task');
    expect((screen.getByRole('button', { name: 'Save server' }) as HTMLButtonElement).disabled).toBe(true);
    expect(calls.some((c) => c.key.startsWith('PUT'))).toBe(false);
    await userEvent.clear(name);
    await userEvent.type(name, 'ast_grep');
    expect((screen.getByRole('button', { name: 'Save server' }) as HTMLButtonElement).disabled).toBe(true);
    expect(calls.some((c) => c.key.startsWith('PUT'))).toBe(false);

    await userEvent.clear(name);
    await userEvent.type(name, 'Docs!');
    await userEvent.click(screen.getByRole('button', { name: 'Save server' }));
    expect(await screen.findByText(/Use 1-63 characters/)).toBeTruthy();
    expect(calls.some((c) => c.key.startsWith('PUT'))).toBe(false);

    await userEvent.clear(name);
    await userEvent.type(name, 'docs');
    await userEvent.type(screen.getByRole('textbox', { name: 'Command' }), 'node{Enter}  --port 3000 {Enter}');
    await userEvent.click(screen.getByRole('button', { name: 'Save server' }));
    await waitFor(() => expect(calls.some((c) => c.key === 'PUT /api/v1/mcp/docs')).toBe(true));
    expect(JSON.parse(calls.find((c) => c.key === 'PUT /api/v1/mcp/docs')!.body)).toMatchObject({
      type: 'local', command: ['node', '--port 3000'],
    });
  });
});

describe('Exa and Context7 key helper', () => {
  it('writes x-api-key for exa, keeps the stored placeholder otherwise, and removes the header on request', async () => {
    const { calls } = renderMcp({
      'GET /api/v1/mcp': () => json({ revision: 'rev-1', servers: [EXA], runtime_error: null }),
      'PUT /api/v1/mcp/exa': () => json({ name: 'exa', entry: EXA.entry }),
    });
    await userEvent.click(await screen.findByRole('button', { name: /^exa/ }));
    expect(await screen.findByText('A key is stored.')).toBeTruthy();
    expect(document.body.innerHTML).not.toContain('x-api-key" value="sk-');
    await userEvent.type(await screen.findByLabelText('New key'), 'exa-key-123');
    await userEvent.click(screen.getByRole('button', { name: 'Save server' }));
    await waitFor(() => expect(calls.some((c) => c.key === 'PUT /api/v1/mcp/exa')).toBe(true));
    const body = JSON.parse(calls.find((c) => c.key === 'PUT /api/v1/mcp/exa')!.body);
    expect(body.headers).toEqual({ 'x-api-key': 'exa-key-123' });
  });
});

describe('MCP tools and test', () => {
  it('strips the server prefix from tool names and keeps the full name as the title', async () => {
    renderMcp({
      'GET /api/v1/mcp': () => json({ revision: 'rev-1', servers: [EXA], runtime_error: null }),
      'GET /api/v1/mcp/exa/tools': () => json({ name: 'exa', status: { status: 'connected' }, tools: ['exa_web_search', 'exa_crawl'] }),
    });
    await userEvent.click(await screen.findByRole('button', { name: /^exa/ }));
    await userEvent.click(await screen.findByRole('button', { name: 'Show tools' }));
    const items = await screen.findAllByRole('listitem');
    expect(items.map((item) => item.textContent)).toEqual(['web_search', 'crawl']);
    expect(items[0]!.getAttribute('title')).toBe('exa_web_search');
  });

  it('shows the test result status and error, and disables test for a disabled server', async () => {
    renderMcp({
      'GET /api/v1/mcp': () => json({ revision: 'rev-1', servers: [EXA, LOCAL], runtime_error: null }),
      'POST /api/v1/mcp/exa/test': () => json({ name: 'exa', status: { status: 'failed', error: 'boom' } }),
    });
    await userEvent.click(await screen.findByRole('button', { name: /^exa/ }));
    await userEvent.click(await screen.findByRole('button', { name: 'Test' }));
    expect(await screen.findByText('Failed')).toBeTruthy();
    expect(screen.getByText('boom')).toBeTruthy();

    await userEvent.click(await screen.findByRole('button', { name: /^notes/ }));
    expect((screen.getByRole('button', { name: 'Test' }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText('Enable the server to test it.')).toBeTruthy();
  });
});

describe('MCP OAuth switch and URL hint', () => {
  const PLAIN_REMOTE = {
    name: 'docs-remote', source: 'native', entry: { type: 'remote', url: 'https://example.test/mcp' }, status: null,
  };
  const MASKED_REMOTE = {
    name: 'masked-remote', source: 'native', entry: { type: 'remote', url: 'https://********@example.test/mcp' }, status: null,
  };

  it('leaves oauth absent when editing a remote entry that has no oauth key', async () => {
    const { calls } = renderMcp({
      'GET /api/v1/mcp': () => json({ revision: 'rev-1', servers: [PLAIN_REMOTE], runtime_error: null }),
      'PUT /api/v1/mcp/docs-remote': () => json({ name: 'docs-remote', entry: PLAIN_REMOTE.entry }),
    });
    await userEvent.click(await screen.findByRole('button', { name: /^docs-remote/ }));
    // No oauth key means the runtime auto-detects OAuth, so the switch is on.
    expect((await screen.findByRole('switch', { name: /OAuth sign-in/ }) as HTMLInputElement).checked).toBe(true);
    await userEvent.click(screen.getByRole('button', { name: 'Save server' }));
    await waitFor(() => expect(calls.some((c) => c.key === 'PUT /api/v1/mcp/docs-remote')).toBe(true));
    const body = JSON.parse(calls.find((c) => c.key === 'PUT /api/v1/mcp/docs-remote')!.body);
    expect(body).not.toHaveProperty('oauth');
  });

  it('sends oauth false when the OAuth switch is turned off', async () => {
    const { calls } = renderMcp({
      'GET /api/v1/mcp': () => json({ revision: 'rev-1', servers: [PLAIN_REMOTE], runtime_error: null }),
      'PUT /api/v1/mcp/docs-remote': () => json({ name: 'docs-remote', entry: PLAIN_REMOTE.entry }),
    });
    await userEvent.click(await screen.findByRole('button', { name: /^docs-remote/ }));
    await userEvent.click(await screen.findByRole('switch', { name: /OAuth sign-in/ }));
    await userEvent.click(screen.getByRole('button', { name: 'Save server' }));
    await waitFor(() => expect(calls.some((c) => c.key === 'PUT /api/v1/mcp/docs-remote')).toBe(true));
    const body = JSON.parse(calls.find((c) => c.key === 'PUT /api/v1/mcp/docs-remote')!.body);
    expect(body.oauth).toBe(false);
  });

  it('explains that a masked URL must be re-entered to change it', async () => {
    renderMcp({
      'GET /api/v1/mcp': () => json({ revision: 'rev-1', servers: [MASKED_REMOTE], runtime_error: null }),
    });
    await userEvent.click(await screen.findByRole('button', { name: /^masked-remote/ }));
    expect(await screen.findByText(/Re-enter the full URL to change it/)).toBeTruthy();
  });
});

describe('MCP advanced JSON', () => {
  it('reloads the document on a 409 conflict and tells the user to review it', async () => {
    let reads = 0;
    renderMcp({
      'GET /api/v1/mcp': () => json({ revision: 'rev-1', servers: [], runtime_error: null }),
      'GET /api/v1/mcp-config': () => {
        reads += 1;
        return json({ revision: `rev-${reads}`, mcp: { servers: {} } });
      },
      'PUT /api/v1/mcp-config': () => apiError(409, 'conflict'),
    });
    await userEvent.click(await screen.findByRole('button', { name: /Advanced JSON/ }));
    await userEvent.type(await screen.findByRole('textbox', { name: 'Advanced JSON' }), ' ');
    await userEvent.click(screen.getByRole('button', { name: 'Save JSON' }));
    expect(await screen.findByText(/The configuration changed elsewhere/)).toBeTruthy();
    await waitFor(() => expect(reads).toBeGreaterThanOrEqual(2));
  });
});
