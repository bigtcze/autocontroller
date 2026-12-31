import { describe, expect, it } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App } from '../App';
import { json, mockApi, openSelect, pickOption, renderApp } from '../test/render';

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

const SONNET = {
  provider: 'anthropic', id: 'claude-sonnet', model_id: 'claude-sonnet', name: 'Claude Sonnet', family: null,
  limit: { context: 200000, input: null, output: 64000 },
  capabilities: { tools: true, temperature: true, input: ['text'], output: ['text'], structured_output: null, reasoning: true },
  variants: ['low', 'high'], cost: null, status: 'active', refreshed_at: 1_800_000_000,
};
const GPT = {
  provider: 'openai', id: 'gpt-4o', model_id: 'gpt-4o', name: 'GPT-4o', family: null,
  limit: { context: 128000, input: null, output: 16384 },
  capabilities: { tools: true, temperature: null, input: ['text'], output: ['text'], structured_output: null, reasoning: false },
  variants: [], cost: null, status: 'active', refreshed_at: 1_800_000_000,
};

/**
 * Providers for the offer rule. Anthropic has no managed entry but a usable API-key connection (offered); OpenAI is
 * configured (offered); Mistral is neither, so its models must not be offered.
 */
const PROVIDERS = {
  providers: [
    { id: 'anthropic', name: 'Anthropic', custom: false, configured: false, compatibility: 'anthropic', base_url: null,
      models: [], methods: [], connections: [{ id: 'key-1', method: 'key', status: { status: 'connected' } }] },
    { id: 'openai', name: 'OpenAI', custom: false, configured: true, compatibility: 'openai', base_url: null,
      models: [], methods: [], connections: [] },
    { id: 'mistral', name: 'Mistral', custom: false, configured: false, compatibility: 'openai', base_url: null,
      models: [], methods: [], connections: [] },
  ],
};
const MISTRAL = {
  provider: 'mistral', id: 'large', model_id: 'large', name: 'Mistral Large', family: null,
  limit: { context: 128000, input: null, output: 8192 },
  capabilities: { tools: true, temperature: true, input: ['text'], output: ['text'], structured_output: null, reasoning: false },
  variants: [], cost: null, status: 'active', refreshed_at: 1_800_000_000,
};

/** The stored roles: orchestrator is set to a model that is no longer in the catalog, the rest use the default. */
const ROLES = {
  roles: {
    orchestrator: { model: 'retired/old-model', variant: null },
    oracle: null,
    fixer: null,
    designer: null,
    explorer: null,
  },
  restart_hint: 'systemctl --user restart autocontroller-runtime.service',
};

function renderAgents(routes: Parameters<typeof mockApi>[0]) {
  const mock = mockApi({ ...SIGNED_IN, ...routes });
  renderApp(<App />, '/ai-agents');
  return mock;
}

describe('AI Agents roles', () => {
  it('shows the five roles, and warns about a stored model that is no longer in the catalog without changing it', async () => {
    renderAgents({
      'GET /api/v1/roles': () => json(ROLES),
      'GET /api/v1/models': () => json({ models: [GPT, SONNET, MISTRAL], source: 'cache' }),
      'GET /api/v1/providers': () => json(PROVIDERS),
    });
    for (const name of ['Orchestrator', 'Oracle', 'Fixer', 'Designer', 'Explorer']) {
      expect(await screen.findByRole('region', { name })).toBeTruthy();
    }
    expect(screen.getByText(/no longer in the model catalog/)).toBeTruthy();
    expect(screen.getByText('Current: retired/old-model')).toBeTruthy();
  });

  it('keeps stored roles visible on a pending database that the readers can read (schema 3..7, #301)', async () => {
    renderAgents({
      'GET /api/v1/status': () => json({ ...STATUS, database: { state: 'pending_migration' } }),
      'GET /api/v1/roles': () => json(ROLES),
      'GET /api/v1/models': () => json({ models: [GPT, SONNET], source: 'cache' }),
      'GET /api/v1/providers': () => json(PROVIDERS),
    });
    expect(await screen.findByRole('region', { name: 'Orchestrator' })).toBeTruthy();
    expect(screen.queryByText(/Agent roles are not available until/)).toBeNull();
  });

  it('offers only models of configured or connected providers', async () => {
    renderAgents({
      'GET /api/v1/roles': () => json(ROLES),
      'GET /api/v1/models': () => json({ models: [GPT, SONNET, MISTRAL], source: 'cache' }),
      'GET /api/v1/providers': () => json(PROVIDERS),
    });
    const oracle = await screen.findByRole('region', { name: 'Oracle' });
    await openSelect(within(oracle).getByRole('combobox', { name: 'Model' }));
    // The key-connected Anthropic model and the configured OpenAI model are offered; the unconfigured Mistral one is not.
    const offered = screen.getAllByRole('option', { hidden: true }).map((o) => o.textContent);
    expect(offered).toEqual(expect.arrayContaining(['Claude Sonnet', 'GPT-4o']));
    expect(offered).not.toContain('Mistral Large');
  });

  it('limits the effort options to the selected model variants and sends {model, variant} on save', async () => {
    const { calls } = renderAgents({
      'GET /api/v1/roles': () => json(ROLES),
      'GET /api/v1/models': () => json({ models: [GPT, SONNET, MISTRAL], source: 'cache' }),
      'GET /api/v1/providers': () => json(PROVIDERS),
      'PUT /api/v1/roles/oracle': () => json({
        ...ROLES,
        roles: { ...ROLES.roles, oracle: { model: 'anthropic/claude-sonnet', variant: 'high' } },
      }),
    });
    const oracle = await screen.findByRole('region', { name: 'Oracle' });
    const modelBox = within(oracle).getByRole('combobox', { name: 'Model' });
    await pickOption(modelBox, 'Claude Sonnet');

    // GPT-4o has no variants, Claude Sonnet has low and high; the Default option is always first.
    const effort = within(oracle).getByRole('combobox', { name: 'Reasoning effort' });
    const list = await openSelect(effort);
    // Exactly the default plus this model's two variants: no variant of another model leaks in.
    expect(within(list).getAllByRole('option', { hidden: true }).map((o) => o.textContent)).toEqual(['Default', 'low', 'high']);
    await userEvent.click(within(list).getByText('high'));

    await userEvent.click(within(oracle).getByRole('button', { name: 'Save role' }));
    await waitFor(() => expect(calls.some((c) => c.key === 'PUT /api/v1/roles/oracle')).toBe(true));
    const put = calls.find((c) => c.key === 'PUT /api/v1/roles/oracle')!;
    expect(JSON.parse(put.body)).toEqual({ model: 'anthropic/claude-sonnet', variant: 'high' });
    expect(put.headers.get('x-csrf-token')).toBe('csrf-1');
  });

  it('a saved role offers Apply, which launches the apply that covers it', async () => {
    // The status keeps every pending flag false after the save, so only the save itself can ask for Apply.
    const { calls } = renderAgents({
      'GET /api/v1/roles': () => json(ROLES),
      'GET /api/v1/models': () => json({ models: [GPT, SONNET, MISTRAL], source: 'cache' }),
      'GET /api/v1/providers': () => json(PROVIDERS),
      'PUT /api/v1/roles/oracle': () => json({ ...ROLES, roles: { ...ROLES.roles, oracle: { model: 'anthropic/claude-sonnet', variant: null } } }),
      'POST /api/v1/apply': () => json({ started: true, unit: 'autocontroller-apply' }),
    });
    const oracle = await screen.findByRole('region', { name: 'Oracle' });
    await pickOption(within(oracle).getByRole('combobox', { name: 'Model' }), 'Claude Sonnet');
    await userEvent.click(within(oracle).getByRole('button', { name: 'Save role' }));
    await waitFor(() => expect(calls.some((c) => c.key === 'PUT /api/v1/roles/oracle')).toBe(true));

    // The save marks an apply as needed, so the one Apply control appears; a click launches exactly one apply.
    const apply = await screen.findByRole('button', { name: 'Apply all pending changes' });
    expect(screen.getAllByRole('button', { name: 'Apply all pending changes' })).toHaveLength(1);
    await userEvent.click(apply);
    await waitFor(() => expect(calls.filter((c) => c.key === 'POST /api/v1/apply')).toHaveLength(1));
  });

  it('shows the runtime detail for a 422 invalid_settings refusal', async () => {
    const detail = 'anthropic/claude-sonnet has no reasoning variant \'max\'; supported: low, high';
    renderAgents({
      'GET /api/v1/roles': () => json(ROLES),
      'GET /api/v1/models': () => json({ models: [GPT, SONNET, MISTRAL], source: 'cache' }),
      'GET /api/v1/providers': () => json(PROVIDERS),
      'PUT /api/v1/roles/fixer': () => json({ error: 'invalid_settings', detail }, 422),
    });
    const fixer = await screen.findByRole('region', { name: 'Fixer' });
    await pickOption(within(fixer).getByRole('combobox', { name: 'Model' }), 'Claude Sonnet');
    await userEvent.click(within(fixer).getByRole('button', { name: 'Save role' }));
    expect(await screen.findByText(detail)).toBeTruthy();
  });

  it('"Use runtime default" sends DELETE for that role only', async () => {
    const { calls } = renderAgents({
      'GET /api/v1/roles': () => json(ROLES),
      'GET /api/v1/models': () => json({ models: [GPT, SONNET, MISTRAL], source: 'cache' }),
      'GET /api/v1/providers': () => json(PROVIDERS),
      'DELETE /api/v1/roles/orchestrator': () => json({
        ...ROLES,
        roles: { ...ROLES.roles, orchestrator: null },
      }),
    });
    const orchestrator = await screen.findByRole('region', { name: 'Orchestrator' });
    await userEvent.click(within(orchestrator).getByRole('button', { name: 'Use runtime default' }));
    await waitFor(() => expect(calls.some((c) => c.key === 'DELETE /api/v1/roles/orchestrator')).toBe(true));
    expect(calls.filter((c) => c.key.startsWith('DELETE'))).toHaveLength(1);
    expect(calls.some((c) => c.key === 'PUT /api/v1/roles/orchestrator')).toBe(false);
  });
});

/** The effective view for a runtime with one operator setting saved: oracle is pinned, the rest use the default.
 * `mcps` is null for every role with no operator list (inherited from OMO), as the server sends it (issue #352). */
const EFFECTIVE = {
  roles: {
    orchestrator: { model: 'openai/gpt-4o', variant: null, source: 'default', temperature: null, skills: null,
      mcps: null, catalog_warning: null, mcp_warning: null },
    oracle: { model: 'anthropic/claude-sonnet', variant: 'high', source: 'role', temperature: 0.2, skills: null,
      mcps: null, catalog_warning: null, mcp_warning: null },
    fixer: { model: 'openai/gpt-4o', variant: null, source: 'default', temperature: null, skills: null,
      mcps: null, catalog_warning: null, mcp_warning: null },
    designer: { model: 'openai/gpt-4o', variant: null, source: 'default', temperature: null, skills: null,
      mcps: null, catalog_warning: null, mcp_warning: null },
    explorer: { model: 'openai/gpt-4o', variant: null, source: 'default', temperature: null, skills: null,
      mcps: null, catalog_warning: null, mcp_warning: null },
  },
  versions: { opencode: '2.5.1', 'oh-my-opencode-slim': '3.0.9' },
  problem: null,
  pending: true,
};

const OMO_REVISION = 'a'.repeat(64);
const OMO_SAVED = { settings: { agents: { oracle: { temperature: 0.2 } } }, present: true, problem: null,
  revision: OMO_REVISION };

describe('AI Agents OMO settings (issue #346)', () => {
  it('shows the effective configuration per role, the installed version pair and the saved-but-not-applied notice', async () => {
    renderAgents({
      'GET /api/v1/roles': () => json(ROLES),
      'GET /api/v1/models': () => json({ models: [GPT, SONNET], source: 'cache' }),
      'GET /api/v1/providers': () => json(PROVIDERS),
      'GET /api/v1/omo-effective': () => json(EFFECTIVE),
      'GET /api/v1/omo-settings': () => json(OMO_SAVED),
    });
    const section = await screen.findByRole('region', { name: 'OMO agent settings' });
    // The effective table loads after the section mounts: wait for its data, not for the section.
    expect(await within(section).findByText('anthropic/claude-sonnet')).toBeTruthy();
    // Orchestrator, fixer, designer and explorer use the managed default; oracle is pinned by a role row.
    expect(within(section).getAllByText('managed default', { exact: false })).toHaveLength(4);
    expect(within(section).getByText('0.2')).toBeTruthy();
    // Issue #352: no role has an MCP override, so every MCP cell reads as OMO's default (none is copied from OMO).
    // Each role's MCP cell (the last cell of its row) reads as OMO's default: no list is shown for a role with no override.
    for (const name of ['Orchestrator', 'Oracle', 'Fixer', 'Designer', 'Explorer']) {
      const row = within(section).getByRole('row', { name: new RegExp(name) });
      const cells = within(row).getAllByRole('cell');
      expect(cells[cells.length - 1].textContent).toBe('OMO default');
    }
    expect(within(section).getByText(/opencode 2\.5\.1, oh-my-opencode-slim 3\.0\.9/)).toBeTruthy();
    expect(within(section).getByText(/Saved settings are pending/)).toBeTruthy();
  });

  it('shows an invalid settings file with its reason and resets it through an explicit DELETE', async () => {
    const { calls } = renderAgents({
      'GET /api/v1/roles': () => json(ROLES),
      'GET /api/v1/models': () => json({ models: [GPT, SONNET], source: 'cache' }),
      'GET /api/v1/providers': () => json(PROVIDERS),
      'GET /api/v1/omo-effective': () => json({ ...EFFECTIVE, roles: null, problem: "operator settings key 'x' is not an allowed OMO setting", pending: null }),
      'GET /api/v1/omo-settings': () => json({ settings: null, present: true, problem: "operator settings key 'x' is not an allowed OMO setting", revision: OMO_REVISION }),
      'DELETE /api/v1/omo-settings': () => json({ settings: {}, present: false, problem: null, revision: OMO_REVISION }),
    });
    const section = await screen.findByRole('region', { name: 'OMO agent settings' });
    expect(await within(section).findByText(/stops the runtime from starting/)).toBeTruthy();
    expect(within(section).getByText(/not an allowed OMO setting/)).toBeTruthy();
    await userEvent.click(within(section).getByRole('button', { name: 'Reset settings file' }));
    await waitFor(() => expect(calls.some((c) => c.key === 'DELETE /api/v1/omo-settings')).toBe(true));
    expect(calls.filter((c) => c.key === 'DELETE /api/v1/omo-settings')).toHaveLength(1);
  });

  it('a reset clears unsaved hook and skill edits, so the next valid file shows its stored values and a save does not write the typed ones', async () => {
    // The hook and skill fields keep unsaved text in component state. The file turns invalid while the page is
    // mounted (the editor is replaced by the reset notice), and a reset must clear that text. Otherwise the next valid
    // file would show the typed values and a save would write them back.
    // Driven by a 409 conflict: the page reloads the stored document, which the file has made invalid, while the typed
    // hook and skill text is still in state. Then Reset runs, and the next valid file must show its stored values.
    let storedReads = 0;
    let mode: 'valid' | 'invalid' | 'reset' = 'valid';
    const { calls } = renderAgents({
      'GET /api/v1/roles': () => json(ROLES),
      'GET /api/v1/models': () => json({ models: [GPT, SONNET], source: 'cache' }),
      'GET /api/v1/providers': () => json(PROVIDERS),
      'GET /api/v1/omo-effective': () => json({ ...EFFECTIVE, pending: false }),
      'GET /api/v1/omo-settings': () => {
        storedReads += 1;
        if (mode === 'invalid') {
          return json({ settings: null, present: true, problem: "operator settings key 'x' is not an allowed OMO setting", revision: OMO_REVISION });
        }
        return json({ settings: { disabled_hooks: ['phase-reminder'], disabled_skills: ['docs'] }, present: true, problem: null, revision: OMO_REVISION });
      },
      'PUT /api/v1/omo-settings': () => {
        mode = 'invalid';
        return json({ code: 'conflict', error: 'conflict', detail: 'changed' }, 409);
      },
      'DELETE /api/v1/omo-settings': () => {
        mode = 'valid';
        return json({ settings: {}, present: false, problem: null, revision: OMO_REVISION });
      },
    });
    const section = await screen.findByRole('region', { name: 'OMO agent settings' });
    const hooks = await within(section).findByRole('textbox', { name: 'Disabled hooks' });
    await userEvent.clear(hooks);
    await userEvent.type(hooks, 'cache-monitor');
    await userEvent.type(within(section).getByRole('textbox', { name: 'Disabled skills' }), 'simplify');
    await userEvent.click(within(section).getByRole('button', { name: 'Save settings' }));
    await waitFor(() => expect(within(section).getByRole('button', { name: 'Reset settings file' })).toBeTruthy());
    await userEvent.click(within(section).getByRole('button', { name: 'Reset settings file' }));
    await waitFor(() => expect(calls.some((c) => c.key === 'DELETE /api/v1/omo-settings')).toBe(true));
    // The reset stores the DELETE response (no hooks or skills), so the fields show that: never the typed text.
    await waitFor(() => expect((within(section).getByRole('textbox', { name: 'Disabled hooks' }) as HTMLTextAreaElement).value).toBe(''));
    expect((within(section).getByRole('textbox', { name: 'Disabled skills' }) as HTMLTextAreaElement).value).toBe('');
    expect(storedReads).toBeGreaterThan(1);
  });

  it('saves only allow-listed values, and the save is the only write', async () => {
    const { calls } = renderAgents({
      'GET /api/v1/roles': () => json(ROLES),
      'GET /api/v1/models': () => json({ models: [GPT, SONNET], source: 'cache' }),
      'GET /api/v1/providers': () => json(PROVIDERS),
      'GET /api/v1/omo-effective': () => json({ ...EFFECTIVE, pending: false }),
      'GET /api/v1/omo-settings': () => json({ settings: {}, present: false, problem: null, revision: OMO_REVISION }),
      'PUT /api/v1/omo-settings': () => json(OMO_SAVED),
    });
    const section = await screen.findByRole('region', { name: 'OMO agent settings' });
    await within(section).findByRole('button', { name: 'Save settings' });
    // Each role's fields are a named group, so the repeated field labels say which role they edit.
    const oracle = within(section).getByRole('group', { name: 'Oracle' });
    expect(within(oracle).getByRole('textbox', { name: 'MCP servers', description: /Comma-separated/ })).toBeTruthy();
    await userEvent.type(within(oracle).getByRole('textbox', { name: 'Temperature' }), '0.2');
    await userEvent.click(within(section).getByRole('button', { name: 'Save settings' }));
    await waitFor(() => expect(calls.some((c) => c.key === 'PUT /api/v1/omo-settings')).toBe(true));
    const put = calls.find((c) => c.key === 'PUT /api/v1/omo-settings')!;
    // mockApi records the request body as its raw JSON text.
    const body = JSON.parse(String(put.body)) as { revision: string; settings: Record<string, unknown> };
    expect(body.revision).toBe(OMO_REVISION);
    expect(Object.keys(body.settings)).toEqual(['agents']);
    expect(body.settings.agents).toEqual({ oracle: { temperature: 0.2 } });
    // Each role carries only the per-role keys the editor offers: never a model, variant, prompt or permission.
    for (const entry of Object.values(body.settings.agents as Record<string, Record<string, unknown>>)) {
      expect(Object.keys(entry).every((key) => ['temperature', 'skills', 'mcps'].includes(key))).toBe(true);
    }
    expect(calls.some((c) => c.key === 'PUT /api/v1/roles/oracle')).toBe(false);
  });

  it('an unrelated save leaves every stored value as it was, and clearing a saved MCP field omits mcps for that role only', async () => {
    // Stored overrides: the fixer has an `mcps` list and a temperature, the designer an `mcps` list only, the oracle a
    // zero temperature. Saving an unrelated change must keep each of them: a dropped `mcps` key gives the role OMO's
    // default servers, and a dropped zero is a different value. Only the fixer's MCP field is cleared, so only its
    // `mcps` key is omitted and its temperature stays. An empty `mcps` is refused by the server, so it is never stored.
    const stored = {
      agents: {
        fixer: { mcps: ['exa'], temperature: 0.3 },
        designer: { mcps: ['ast_grep'] },
        oracle: { temperature: 0 },
      },
      disabled_hooks: [],
      disabled_skills: ['x'],
    };
    const { calls } = renderAgents({
      'GET /api/v1/roles': () => json(ROLES),
      'GET /api/v1/models': () => json({ models: [GPT, SONNET], source: 'cache' }),
      'GET /api/v1/providers': () => json(PROVIDERS),
      'GET /api/v1/omo-effective': () => json({ ...EFFECTIVE, pending: false }),
      'GET /api/v1/omo-settings': () => json({ settings: stored, present: true, problem: null, revision: OMO_REVISION }),
      'PUT /api/v1/omo-settings': () => json(OMO_SAVED),
    });
    const section = await screen.findByRole('region', { name: 'OMO agent settings' });
    await within(section).findByRole('button', { name: 'Save settings' });
    // An unrelated edit: the explorer's skills. Clearing the fixer's saved MCP field is the inheritance edit (issue
    // #352): the fixer's `mcps` key is omitted, so OMO's default applies, and its other options would be kept.
    const explorer = within(section).getByRole('group', { name: 'Explorer' });
    await userEvent.type(within(explorer).getByRole('textbox', { name: 'Skills' }), 'docs');
    const fixer = within(section).getByRole('group', { name: 'Fixer' });
    await userEvent.clear(within(fixer).getByRole('textbox', { name: 'MCP servers' }));
    await userEvent.click(within(section).getByRole('button', { name: 'Save settings' }));
    await waitFor(() => expect(calls.some((c) => c.key === 'PUT /api/v1/omo-settings')).toBe(true));
    const put = calls.find((c) => c.key === 'PUT /api/v1/omo-settings')!;
    const body = JSON.parse(String(put.body)) as { settings: Record<string, unknown> };
    const agents = body.settings.agents as Record<string, Record<string, unknown>>;
    expect(agents.fixer).toEqual({ temperature: 0.3 });
    expect(agents.designer).toEqual({ mcps: ['ast_grep'] });
    expect(agents.oracle).toEqual({ temperature: 0 });
    expect(agents.explorer).toEqual({ skills: ['docs'] });
    expect(body.settings.disabled_skills).toEqual(['x']);
    expect(body.settings.disabled_hooks).toBeUndefined();
  });

  it('shows a stored controller-only MCP list as its names, a zero temperature as 0, and an absent list as OMO default', async () => {
    renderAgents({
      'GET /api/v1/roles': () => json(ROLES),
      'GET /api/v1/models': () => json({ models: [GPT, SONNET], source: 'cache' }),
      'GET /api/v1/providers': () => json(PROVIDERS),
      'GET /api/v1/omo-effective': () => json({
        ...EFFECTIVE, pending: false,
        roles: { ...EFFECTIVE.roles, fixer: { ...EFFECTIVE.roles.fixer, mcps: ['ast_grep'], temperature: 0 },
          designer: { ...EFFECTIVE.roles.designer, mcps: null } },
      }),
      'GET /api/v1/omo-settings': () => json({ settings: { agents: { fixer: { mcps: ['ast_grep'] } } }, present: true, problem: null,
        revision: OMO_REVISION }),
      'PUT /api/v1/omo-settings': () => json(OMO_SAVED),
    });
    const section = await screen.findByRole('region', { name: 'OMO agent settings' });
    await within(section).findByRole('button', { name: 'Save settings' });
    // The MCP column is the last cell of each role's row in the effective table.
    const fixer = within(section).getByRole('row', { name: /Fixer/ });
    const fixerCells = within(fixer).getAllByRole('cell');
    expect(fixerCells[fixerCells.length - 1].textContent).toBe('ast_grep');
    expect(fixerCells[3].textContent).toBe('0');
    const designer = within(section).getByRole('row', { name: /Designer/ });
    const designerCells = within(designer).getAllByRole('cell');
    expect(designerCells[designerCells.length - 1].textContent).toBe('OMO default');
  });

  it('does not offer a save until the stored document has loaded, so an early click cannot erase it', async () => {
    // While the settings load, the editor is replaced by a loading state; nothing can be sent.
    const { calls } = renderAgents({
      'GET /api/v1/roles': () => json(ROLES),
      'GET /api/v1/models': () => json({ models: [GPT, SONNET], source: 'cache' }),
      'GET /api/v1/providers': () => json(PROVIDERS),
      'GET /api/v1/omo-effective': () => json(EFFECTIVE),
      'GET /api/v1/omo-settings': () => new Promise<Response>(() => undefined),
      'PUT /api/v1/omo-settings': () => json(OMO_SAVED),
    });
    const section = await screen.findByRole('region', { name: 'OMO agent settings' });
    expect(within(section).getByText('Loading the OMO settings…')).toBeTruthy();
    expect(within(section).queryByRole('button', { name: 'Save settings' })).toBeNull();
    expect(calls.some((c) => c.key === 'PUT /api/v1/omo-settings')).toBe(false);
  });

  it('refuses a non-number temperature before sending, and names the field', async () => {
    const { calls } = renderAgents({
      'GET /api/v1/roles': () => json(ROLES),
      'GET /api/v1/models': () => json({ models: [GPT, SONNET], source: 'cache' }),
      'GET /api/v1/providers': () => json(PROVIDERS),
      'GET /api/v1/omo-effective': () => json({ ...EFFECTIVE, pending: false }),
      'GET /api/v1/omo-settings': () => json({ settings: {}, present: false, problem: null, revision: OMO_REVISION }),
      'PUT /api/v1/omo-settings': () => json(OMO_SAVED),
    });
    const section = await screen.findByRole('region', { name: 'OMO agent settings' });
    await within(section).findByRole('button', { name: 'Save settings' });
    const oracleTemperature = within(section).getAllByRole('textbox', { name: 'Temperature' })[1];
    await userEvent.type(oracleTemperature, 'x');
    await userEvent.click(within(section).getByRole('button', { name: 'Save settings' }));
    expect(await within(section).findByText(/agents\.oracle\.temperature must be a number/)).toBeTruthy();
    expect(calls.some((c) => c.key === 'PUT /api/v1/omo-settings')).toBe(false);
  });

  it('reloads the stored document when a save is a conflict, so the next save starts from the current file', async () => {
    let storedReads = 0;
    const { calls } = renderAgents({
      'GET /api/v1/roles': () => json(ROLES),
      'GET /api/v1/models': () => json({ models: [GPT, SONNET], source: 'cache' }),
      'GET /api/v1/providers': () => json(PROVIDERS),
      'GET /api/v1/omo-effective': () => json({ ...EFFECTIVE, pending: false }),
      'GET /api/v1/omo-settings': () => {
        storedReads += 1;
        return json({ settings: {}, present: false, problem: null, revision: OMO_REVISION });
      },
      'PUT /api/v1/omo-settings': () => json({ code: 'conflict', error: 'conflict', detail: 'changed' }, 409),
    });
    const section = await screen.findByRole('region', { name: 'OMO agent settings' });
    await within(section).findByRole('button', { name: 'Save settings' });
    const oracleTemperature = within(section).getAllByRole('textbox', { name: 'Temperature' })[1];
    await userEvent.type(oracleTemperature, '0.2');
    await userEvent.click(within(section).getByRole('button', { name: 'Save settings' }));
    await waitFor(() => expect(calls.some((c) => c.key === 'PUT /api/v1/omo-settings')).toBe(true));
    await waitFor(() => expect(storedReads).toBeGreaterThan(1));
  });
});
