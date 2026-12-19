import { describe, expect, it } from 'vitest';
import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App } from '../App';
import { json, mockApi, renderApp } from '../test/render';

const STATUS = {
  version: '1.2.3',
  controller: { running: false, unit: { state: 'inactive' } },
  runtime: { live: true, unit: { state: 'active' } },
  web: { unit: { state: 'active' } },
  drain: { requested: false },
  pending: { config: false, roles: false, providers: false },
  apply: { record: null, unit: { state: 'inactive' } },
  projects: {},
};

const SIGNED_IN = {
  'GET /api/v1/setup': () => json({ required: false }),
  'GET /api/v1/session': () => json({ authenticated: true, csrf_token: 'csrf-1' }),
  'GET /api/v1/status': () => json(STATUS),
  'GET /api/v1/projects': () => json({ projects: [] }),
  'GET /api/v1/engram': () => json({ state: 'healthy', problems: [], notes: [], evidence: 'current' }),
  'GET /api/v1/runtime': () => json({ version: '2.5.1', live: true }),
  'GET /api/v1/onboarding': () => json({ record: null, unit: { state: 'inactive' } }),
  'GET /api/v1/github/repositories': () => json({ repositories: [] }),
  'GET /api/v1/mcp': () => json({ servers: [], runtime_error: null }),
  'GET /api/v1/mcp-config': () => json({ revision: 'r1', mcp: {} }),
  'GET /api/v1/provider-config': () => json({ revision: 'r1', providers: {} }),
};

const CONNECTED_GITHUB = { logged_in: true, token_env: false, scopes: ['repo'], required_scopes: ['repo'], missing_scopes: [], ok: true };
const OPENAI = {
  id: 'openai', name: 'OpenAI', custom: false, configured: true, compatibility: 'openai', base_url: null,
  models: ['gpt-4o'], methods: [{ type: 'key', label: 'API key' }], connections: [],
};
const CATALOG_ROW = {
  provider: 'openai', id: 'gpt-4o', model_id: 'gpt-4o', name: 'GPT-4o', family: null,
  limit: { context: 128000, input: null, output: 16384 },
  capabilities: { tools: true, temperature: null, input: ['text'], output: ['text'], structured_output: null, reasoning: false },
  variants: [], cost: null, status: 'active', refreshed_at: 1_800_000_000,
};

/** Everything the wizard reads, with GitHub connected and a provider and model present; roles are set by the caller. */
function wizardRoutes(roles: Record<string, { model: string; variant: null } | null>, projects: unknown[] = []) {
  return {
    ...SIGNED_IN,
    'GET /api/v1/github': () => json(CONNECTED_GITHUB),
    'GET /api/v1/providers': () => json({ providers: [OPENAI] }),
    'GET /api/v1/models': () => json({ models: [CATALOG_ROW], source: 'cache' }),
    'GET /api/v1/roles': () => json({ roles, restart_hint: '' }),
    'GET /api/v1/projects': () => json({ projects }),
  };
}

describe('setup wizard', () => {
  it('resumes at the first incomplete required step and blocks the project step until roles are assigned', async () => {
    mockApi(wizardRoutes({ orchestrator: { model: 'openai/gpt-4o', variant: null } }));
    renderApp(<App />, '/setup');

    // Four of five roles are unassigned in this fixture: the resume point is the agents step, not the first one.
    expect(await screen.findByRole('heading', { name: 'AI agents' })).toBeTruthy();

    // Opening the project step reports the readiness requirement instead of the onboarding form.
    await userEvent.click(screen.getByRole('button', { name: /First project/ }));
    expect(await screen.findByText('Finish the required steps first: AI agents.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Start setup' })).toBeNull();
  });

  it('a migrated install with a configured project resumes at Finish, not at the setup steps', async () => {
    mockApi(wizardRoutes({}, [{ name: 'example-project', repo: 'example-owner/example-project', enabled: true, state: 'IDLE' }]));
    renderApp(<App />, '/setup');

    expect(await screen.findByRole('heading', { name: 'Finish' })).toBeTruthy();
    expect(screen.queryByText(/Finish the required steps first/)).toBeNull();
  });
});
