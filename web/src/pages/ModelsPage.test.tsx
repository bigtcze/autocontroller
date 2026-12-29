import { describe, expect, it } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App } from '../App';
import { apiError, json, mockApi, pickOption, renderApp } from '../test/render';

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

/** A signed-in session whose Overview endpoints answer, so the app shell renders around the models page. */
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
    custom: false, configured: false, compatibility: null, base_url: null, models: [], methods: [], connections: [],
    ...overrides,
  };
}

const OPENAI = provider({ id: 'openai', name: 'OpenAI', configured: true, compatibility: 'openai' });
const ANTHROPIC = provider({ id: 'anthropic', name: 'Anthropic', configured: true, compatibility: 'anthropic' });
const UNUSED = provider({ id: 'unused', name: 'Unused' });

/** A catalog row as the server returns it: null for every value the runtime did not report. */
function row(overrides: Record<string, unknown>) {
  return {
    provider: 'openai', id: 'gpt-4o', model_id: 'gpt-4o', name: 'GPT-4o', family: null,
    limit: { context: 128000, input: null, output: 16384 },
    capabilities: { tools: true, temperature: null, input: ['text', 'image'], output: ['text'], structured_output: null, reasoning: false },
    variants: [], cost: { input: 2.5, output: 10, cache_read: null, cache_write: null }, status: 'active',
    refreshed_at: 1_800_000_000,
    ...overrides,
  };
}

const GPT = row({});
const CLAUDE = row({
  provider: 'anthropic', id: 'claude-sonnet', model_id: 'claude-sonnet', name: 'Claude Sonnet',
  limit: { context: 200000, input: null, output: 64000 },
  capabilities: { tools: true, temperature: true, input: ['text'], output: ['text'], structured_output: null, reasoning: true },
  variants: ['low', 'high'], cost: null,
});
const ELSEWHERE = row({ provider: 'unused', id: 'mystery', model_id: 'mystery', name: 'Mystery' });

/** Opens the Models page with the given catalog and provider routes. */
function renderModels(routes: Parameters<typeof mockApi>[0]) {
  const mock = mockApi({ ...SIGNED_IN, ...routes });
  renderApp(<App />, '/models');
  return mock;
}

describe('models list', () => {
  it('shows metadata for configured providers only, and "Unknown" for every null value', async () => {
    renderModels({
      'GET /api/v1/providers': () => json({ providers: [OPENAI, ANTHROPIC, UNUSED] }),
      'GET /api/v1/models': () => json({ models: [GPT, CLAUDE, ELSEWHERE], source: 'cache' }),
    });
    const table = await screen.findByRole('table');
    expect(within(table).getByText('openai/gpt-4o')).toBeTruthy();
    expect(within(table).getByText('anthropic/claude-sonnet')).toBeTruthy();
    // The unconfigured provider's model is outside the scope of the page.
    expect(within(table).queryByText('unused/mystery')).toBeNull();

    const gptRow = within(table).getByText('openai/gpt-4o').closest('tr')!;
    // Input limit (null), temperature (null) and structured output (null) are "Unknown", never a guessed value.
    expect(within(gptRow).getAllByText('Unknown').length).toBeGreaterThanOrEqual(3);
    expect(within(gptRow).getByText('128,000')).toBeTruthy();
    expect(within(gptRow).getByText('Input: text, image')).toBeTruthy();
    expect(within(gptRow).getByText('Input: 2.5')).toBeTruthy();
  });

  it('filters by provider and searches over the id and name', async () => {
    renderModels({
      'GET /api/v1/providers': () => json({ providers: [OPENAI, ANTHROPIC] }),
      'GET /api/v1/models': () => json({ models: [GPT, CLAUDE], source: 'cache' }),
    });
    const table = await screen.findByRole('table');
    await userEvent.type(screen.getByRole('searchbox', { name: 'Search models' }), 'sonnet');
    expect(within(table).queryByText('openai/gpt-4o')).toBeNull();
    expect(within(table).getByText('anthropic/claude-sonnet')).toBeTruthy();

    await userEvent.clear(screen.getByRole('searchbox', { name: 'Search models' }));
    await pickOption(screen.getByRole('combobox', { name: 'All providers' }), 'openai');
    expect(within(table).getByText('openai/gpt-4o')).toBeTruthy();
    expect(within(table).queryByText('anthropic/claude-sonnet')).toBeNull();
  });

  // The providers list and the model list are separate runtime calls: a runtime that is up but still loading its model
  // list answers providers 200 and the refresh 503 (cold). With the runtime stopped, providers is 503 too. The cold
  // case is runtime_not_ready (#301); a down runtime is runtime_unavailable. Both keep the cached catalog.
  for (const code of ['runtime_not_ready', 'runtime_unavailable']) {
    it(`a refresh answered ${code} says the cached catalog is still in use (#301)`, async () => {
      renderModels({
        'GET /api/v1/providers': () => json({ providers: [OPENAI] }),
        'GET /api/v1/models': () => json({ models: [GPT], source: 'cache' }),
        'POST /api/v1/models/refresh': () => apiError(503, code),
      });
      await screen.findByRole('table');
      await userEvent.click(screen.getByRole('button', { name: 'Refresh catalog' }));
      expect(await screen.findByText(/The cached catalog is still in use/)).toBeTruthy();
      expect(screen.getByRole('table')).toBeTruthy();
    });
  }
});

describe('custom models', () => {
  const CUSTOM = provider({
    id: 'my-local', name: 'My Local', custom: true, configured: true, compatibility: 'openai',
    base_url: 'http://localhost:9000/v1', models: ['local-1'],
  });
  const LOCAL = row({ provider: 'my-local', id: 'local-1', model_id: 'local-1', name: 'Local 1', status: 'custom',
    limit: { context: 8192, input: null, output: 1024 },
    capabilities: { tools: false, temperature: false, input: ['text'], output: ['text'], structured_output: null, reasoning: false },
    variants: [], cost: null });

  it('alias mode sends {alias_of} for a new alias, and editing an alias opens its source and sends {alias_of, name}', async () => {
    // The catalog row of an existing alias carries alias_of (the backend exposes it on every catalog row).
    const ALIAS = row({ provider: 'my-local', id: 'gpt-alias', model_id: 'gpt-alias', name: 'GPT alias', status: 'custom',
      alias_of: 'openai/gpt-4o' });
    const { calls } = renderModels({
      'GET /api/v1/providers': () => json({ providers: [CUSTOM, OPENAI] }),
      'GET /api/v1/models': () => json({ models: [GPT, LOCAL, ALIAS], source: 'cache' }),
      'PUT /api/v1/providers/my-local/models/gpt-alias': () => json({ configured: true, reloaded: true, pending_apply: false }),
    });
    await screen.findByRole('table');

    // Creating: the source is chosen explicitly and only {alias_of} is sent.
    await pickOption(screen.getByRole('combobox', { name: 'Add model' }), 'My Local');
    await userEvent.click(await screen.findByRole('radio', { name: 'Alias of a catalog model' }));
    await userEvent.type(screen.getByLabelText(/^Model ID/), 'gpt-new');
    await pickOption(screen.getByRole('combobox', { name: 'Catalog model to copy from' }), 'GPT-4o');
    await userEvent.click(screen.getByRole('button', { name: 'Save model' }));
    await waitFor(() => expect(calls.some((c) => c.key === 'PUT /api/v1/providers/my-local/models/gpt-new')).toBe(true));
    expect(JSON.parse(calls.find((c) => c.key === 'PUT /api/v1/providers/my-local/models/gpt-new')!.body))
      .toEqual({ alias_of: 'openai/gpt-4o' });

    // Editing: the alias opens in alias mode with its stored source preselected; a name change is sent with alias_of.
    await userEvent.click(await screen.findByRole('button', { name: /Edit model: my-local\/gpt-alias/ }));
    const drawer = await screen.findByRole('dialog', { name: 'Edit model' });
    expect(within(drawer).getByRole('radio', { name: 'Alias of a catalog model', hidden: true })).toBeTruthy();
    expect((within(drawer).getByRole('combobox', { name: 'Catalog model to copy from' }) as HTMLInputElement).value).toBe('GPT-4o');
    const name = within(drawer).getByLabelText(/^Name/);
    await userEvent.clear(name);
    await userEvent.type(name, 'Renamed alias');
    await userEvent.click(within(drawer).getByRole('button', { name: 'Save model' }));
    await waitFor(() => expect(calls.filter((c) => c.key === 'PUT /api/v1/providers/my-local/models/gpt-alias')).toHaveLength(1));
    expect(JSON.parse(calls.find((c) => c.key === 'PUT /api/v1/providers/my-local/models/gpt-alias')!.body))
      .toEqual({ alias_of: 'openai/gpt-4o', name: 'Renamed alias' });
  });

  it('custom mode validates locally and sends the validated body with numbers, not strings', async () => {
    const { calls } = renderModels({
      'GET /api/v1/providers': () => json({ providers: [CUSTOM] }),
      'GET /api/v1/models': () => json({ models: [LOCAL], source: 'cache' }),
      'PUT /api/v1/providers/my-local/models/new-1': () => json({ configured: true, reloaded: true, pending_apply: false }),
    });
    await screen.findByRole('table');
    await pickOption(screen.getByRole('combobox', { name: 'Add model' }), 'My Local');
    // The editor opens in a drawer; its fields are queried inside that dialog only.
    const drawer = await screen.findByRole('dialog', { name: 'Add model' });

    // A zero context window is refused on the client: nothing is sent.
    await userEvent.type(within(drawer).getByLabelText(/^Model ID/), 'new-1');
    await userEvent.type(within(drawer).getByLabelText(/^Name/), 'New 1');
    await userEvent.type(within(drawer).getByLabelText(/^Context window/), '0');
    await userEvent.type(within(drawer).getByLabelText(/^Output limit/), '512');
    await userEvent.click(within(drawer).getByRole('button', { name: 'Save model' }));
    expect(await within(drawer).findByText('Use a whole number of at least 1.')).toBeTruthy();
    expect(calls.some((c) => c.key.startsWith('PUT'))).toBe(false);

    await userEvent.clear(within(drawer).getByLabelText(/^Context window/));
    await userEvent.type(within(drawer).getByLabelText(/^Context window/), '4096');
    await userEvent.click(within(drawer).getByRole('button', { name: 'Save model' }));
    await waitFor(() => expect(calls.some((c) => c.key === 'PUT /api/v1/providers/my-local/models/new-1')).toBe(true));
    const body = JSON.parse(calls.find((c) => c.key === 'PUT /api/v1/providers/my-local/models/new-1')!.body);
    expect(body).toMatchObject({
      name: 'New 1',
      limit: { context: 4096, output: 512 },
      capabilities: { tools: false, temperature: false, input: ['text'], output: ['text'] },
    });
    expect(body).not.toHaveProperty('alias_of');
    expect(body.limit).not.toHaveProperty('input');
  });

  it('an empty catalog on a pending database says the migration is pending, not to refresh (#301)', async () => {
    const pending = { ...STATUS, database: { state: 'pending_migration' } };
    const { calls } = renderModels({
      'GET /api/v1/status': () => json(pending),
      'GET /api/v1/providers': () => json({ providers: [OPENAI] }),
      'GET /api/v1/models': () => json({ models: [], source: 'cache' }),
    });
    expect(await screen.findByText(/Model catalog is not available until the controller migrates the database/)).toBeTruthy();
    expect(screen.queryByText(/refresh it after the AI runtime has started/)).toBeNull();
    expect(calls.some((c) => c.key === 'POST /api/v1/models/refresh')).toBe(false);
    expect((screen.getByRole('button', { name: 'Refresh catalog' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('removes a custom model after confirmation, and shows the 409 refusal naming what still uses it', async () => {
    const refused = 'my-local/local-1 is still used by the orchestrator role; change those first';
    const { calls } = renderModels({
      'GET /api/v1/providers': () => json({ providers: [CUSTOM] }),
      'GET /api/v1/models': () => json({ models: [LOCAL], source: 'cache' }),
      'DELETE /api/v1/providers/my-local/models/local-1': () => json({ error: 'refused', detail: refused }, 409),
    });
    await userEvent.click(await screen.findByRole('button', { name: /Edit model: my-local\/local-1/ }));
    await userEvent.click(await screen.findByRole('button', { name: 'Remove model' }));
    const dialog = await screen.findByRole('dialog', { name: 'Remove this model?' });
    expect(calls.some((c) => c.key.startsWith('DELETE'))).toBe(false);
    await userEvent.click(within(dialog).getByRole('button', { name: 'Remove' }));
    expect(await screen.findByText(refused)).toBeTruthy();
    expect(calls.filter((c) => c.key.startsWith('DELETE'))).toHaveLength(1);
  });
});
