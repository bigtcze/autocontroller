import { describe, expect, it } from 'vitest';
import { screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App } from '../App';
import { json, mockApi, pickOption, renderApp } from '../test/render';

const STATUS = {
  version: '1.2.3',
  controller: { running: false, health: 'unknown', unit: { state: 'inactive' } },
  runtime: { live: true, health: 'healthy', unit: { state: 'active' } },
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

  it('with every required step done and no project, shows the onboarding form and the server refusal detail', async () => {
    const detail = 'the orchestrator role has no model; assign every agent first';
    const allRoles = Object.fromEntries(
      ['orchestrator', 'oracle', 'fixer', 'designer', 'explorer'].map((role) => [role, { model: 'openai/gpt-4o', variant: null }]),
    );
    mockApi({
      ...wizardRoutes(allRoles),
      'GET /api/v1/github/repositories': () => json({
        repositories: [{ repo: 'example-owner/example-repo', default_branch: 'main', private: false, admin: true, configured: false }],
      }),
      'POST /api/v1/onboarding': () => json({ error: 'refused', detail }, 409),
    });
    renderApp(<App />, '/setup');

    // Nothing is missing, so the resume point is the first project and the readiness notice is not shown.
    expect(await screen.findByRole('heading', { name: 'First project' })).toBeTruthy();
    expect(screen.queryByText(/Finish the required steps first/)).toBeNull();

    const repo = await screen.findByRole('combobox', { name: 'Repository' });
    await pickOption(repo, 'example-owner/example-repo');
    await userEvent.click(screen.getByRole('checkbox', { name: 'I understand and allow these actions.' }));
    await userEvent.click(screen.getByRole('button', { name: 'Start setup' }));
    expect(await screen.findByText(detail)).toBeTruthy();
  });

  it('on a pending database the models and agents steps say "Pending migration", not "To do" (#301)', async () => {
    // A stopped upgrade: a provider is offered (so the resume point is Models), but the catalog and roles read empty.
    mockApi({
      ...wizardRoutes({}),
      'GET /api/v1/status': () => json({ ...STATUS, database: { state: 'pending_migration' } }),
      'GET /api/v1/models': () => json({ models: [], source: 'cache' }),
    });
    renderApp(<App />, '/setup');

    expect(await screen.findByRole('heading', { name: 'Models' })).toBeTruthy();
    // The Models step's stepper description and badge both say "Pending migration" (the badge is the active step).
    expect(screen.getAllByText('Pending migration').length).toBeGreaterThanOrEqual(2);
    // First project and Finish are not pending: they keep "To do" (they have no data on a stopped upgrade either).
    expect(screen.getAllByText('To do').length).toBeGreaterThan(0);
    // The AI agents step is pending too: its stepper description is "Pending migration", never "To do".
    const agentsStep = screen.getByText('AI agents').closest('button') as HTMLElement;
    expect(within(agentsStep).queryByText('To do')).toBeNull();
    expect(within(agentsStep).getByText('Pending migration')).toBeTruthy();
  });

  it('a migrated install with a configured project resumes at Finish, not at the setup steps', async () => {
    mockApi(wizardRoutes({}, [{ name: 'example-project', repo: 'example-owner/example-project', enabled: true, state: 'IDLE' }]));
    renderApp(<App />, '/setup');

    expect(await screen.findByRole('heading', { name: 'Finish' })).toBeTruthy();
    expect(screen.queryByText(/Finish the required steps first/)).toBeNull();
  });
});
