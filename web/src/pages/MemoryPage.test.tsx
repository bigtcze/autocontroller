import { describe, expect, it } from 'vitest';
import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App } from '../App';
import { MemoryPage } from './MemoryPage';
import { apiError, json, lastQueryClient, mockApi, pickOption, renderApp, type RecordedCall } from '../test/render';

const SESSION = { authenticated: true, csrf_token: 'csrf-1' };
const REPO = `autocontroller-repo-${'0'.repeat(32)}`;
const SCOPES = [
  { id: REPO, label: 'example-owner/example-repo', repo: 'example-owner/example-repo', removed: false },
  { id: 'autocontroller-shared', label: 'shared', repo: null, removed: false },
];

/** One page of list items for any page number; `total` is the whole filtered count. */
function listPage(page: number, pageSize: number, total: number) {
  const start = (page - 1) * pageSize;
  const count = Math.max(0, Math.min(pageSize, total - start));
  const items = Array.from({ length: count }, (_, index) => ({
    id: start + index + 1, scope: REPO, repo: 'example-owner/example-repo', title: `Record ${start + index + 1}`,
    status: 'confirmed', created_at: '2026-12-18T10:00:00Z', updated_at: '2026-12-19T10:00:00Z', revision: 1,
  }));
  return { items, total, page, page_size: pageSize, scopes: SCOPES };
}

/** A full record as the detail endpoint returns it. Evidence mixes a GitHub link with a value that must stay text. */
function detail(overrides: Record<string, unknown> = {}) {
  return {
    id: 1, scope: REPO, key: 'lock-check', title: 'Check the lock', status: 'candidate',
    trigger: 'Lock held', lesson: 'Wait for the lock', proof: 'Observed in CI',
    evidence: ['https://github.com/example-owner/example-repo/pull/7', 'javascript:alert(1)'],
    origins: ['example-owner/example-repo:issue#4'],
    confirmations: [{ task: 'pr#9', result: 'confirmed', evidence: 'https://github.com/example-owner/example-repo/pull/9', reason: 'Fixed' }],
    created_at: '2026-12-18T10:00:00Z', updated_at: '2026-12-19T10:00:00Z', revision: 2,
    ...overrides,
  };
}

/**
 * Routes for the page. The list handler answers the page named by the last list request's URL, so a test can check
 * that a page change reaches the server. Every request is recorded in `calls`.
 */
function memoryRoutes(extra: Record<string, () => Response | Promise<Response>> = {}) {
  const mock = mockApi({
    'GET /api/v1/session': () => json(SESSION),
    'GET /api/v1/memory': () => {
      const url = new URL(lastListUrl());
      const page = Number(url.searchParams.get('page') ?? 1);
      const pageSize = Number(url.searchParams.get('page_size') ?? 25);
      return json(listPage(page, pageSize, 60));
    },
    [`GET /api/v1/memory/${REPO}/1`]: () => json(detail()),
    ...extra,
  });
  const lastListUrl = () => mock.calls.filter((call) => call.key === 'GET /api/v1/memory').at(-1)?.url ?? 'http://x/api/v1/memory';
  return mock;
}

/** The request record for one method and path, in order. */
function requests(calls: RecordedCall[], key: string) {
  return calls.filter((call) => call.key === key);
}

describe('Memory page', () => {
  it('pages on the server with the filters, shows the real total, and resets to page 1 when a filter changes', async () => {
    const { calls } = memoryRoutes();
    renderApp(<MemoryPage />, '/memory');
    expect(await screen.findByText('Showing 1 to 25 of 60')).toBeTruthy();

    await userEvent.click(screen.getByRole('button', { name: '2' }));
    expect(await screen.findByText('Showing 26 to 50 of 60')).toBeTruthy();
    const second = requests(calls, 'GET /api/v1/memory').at(-1)?.url ?? '';
    expect(new URL(second).searchParams.get('page')).toBe('2');
    expect(new URL(second).searchParams.get('page_size')).toBe('25');

    // Changing the status filter restarts at page 1 with the filter sent to the server.
    await pickOption(screen.getByRole('combobox', { name: 'Status' }), 'Confirmed');
    await waitFor(() => expect(new URL(requests(calls, 'GET /api/v1/memory').at(-1)?.url ?? '').searchParams.get('status')).toBe('confirmed'));
    expect(new URL(requests(calls, 'GET /api/v1/memory').at(-1)?.url ?? '').searchParams.get('page')).toBe('1');
    expect(await screen.findByText('Showing 1 to 25 of 60')).toBeTruthy();
  });

  it('renders untrusted title and evidence as plain text, and links only GitHub https evidence', async () => {
    const hostile = '<img src=x onerror="alert(1)"> Check the lock';
    memoryRoutes({
      [`GET /api/v1/memory/${REPO}/1`]: () => json(detail({ title: hostile })),
      'GET /api/v1/memory': () => json({ ...listPage(1, 25, 1), items: [{ ...listPage(1, 25, 1).items[0], id: 1, title: hostile }] }),
    });
    renderApp(<MemoryPage />, '/memory');
    await userEvent.click(await screen.findByRole('button', { name: hostile }));

    const drawer = await screen.findByRole('dialog', { name: 'Learning' });
    expect(within(drawer).getByText(hostile)).toBeTruthy();
    expect(document.querySelector('img')).toBeNull();
    // The javascript: value is text; only the GitHub URL is a link, and it opens in a new tab without an opener.
    expect(document.querySelector('a[href^="javascript"]')).toBeNull();
    expect(within(drawer).getByText('javascript:alert(1)')).toBeTruthy();
    const link = within(drawer).getByRole('link', { name: 'https://github.com/example-owner/example-repo/pull/7' });
    expect(link.getAttribute('target')).toBe('_blank');
    expect(link.getAttribute('rel')).toBe('noopener noreferrer');
  });

  it('sends the loaded revision with an edit, shows the server message on 422 and a conflict with reload on 409, and has no proof field for shared knowledge', async () => {
    let attempt = 0;
    const { calls } = memoryRoutes({
      [`PATCH /api/v1/memory/${REPO}/1`]: () => {
        attempt += 1;
        return attempt === 1
          ? json({ error: 'invalid_request', detail: 'Potentially sensitive or project-specific field' }, 422)
          : apiError(409, 'conflict');
      },
    });
    renderApp(<MemoryPage />, '/memory');
    await userEvent.click(await screen.findByRole('button', { name: 'Record 1' }));
    const drawer = await screen.findByRole('dialog', { name: 'Learning' });

    await userEvent.click(within(drawer).getByRole('button', { name: 'Edit' }));
    const title = within(drawer).getByRole('textbox', { name: 'Title' });
    await userEvent.clear(title);
    await userEvent.type(title, 'Check the lock first');
    await userEvent.click(within(drawer).getByRole('button', { name: 'Save changes' }));
    expect(await within(drawer).findByText('Potentially sensitive or project-specific field')).toBeTruthy();

    await userEvent.click(within(drawer).getByRole('button', { name: 'Save changes' }));
    expect(await within(drawer).findByText(/This learning changed since you opened it/)).toBeTruthy();
    expect(within(drawer).getByRole('button', { name: 'Reload' })).toBeTruthy();
    const patch = requests(calls, `PATCH /api/v1/memory/${REPO}/1`)[0];
    expect(JSON.parse(patch.body)).toEqual({
      revision: 2, title: 'Check the lock first', trigger: 'Lock held', lesson: 'Wait for the lock', proof: 'Observed in CI',
    });
  });

  it('shows no proof field in the edit form for a shared-scope record', async () => {
    const shared = 'autocontroller-shared';
    const sharedItem = { id: 1, scope: shared, repo: null, title: 'Shared rule', status: 'shared',
      created_at: '2026-12-18T10:00:00Z', updated_at: '2026-12-19T10:00:00Z', revision: 1 };
    memoryRoutes({
      'GET /api/v1/memory': () => json({ ...listPage(1, 25, 1), items: [sharedItem] }),
      [`GET /api/v1/memory/${shared}/1`]: () => json(detail({ id: 1, scope: shared, title: 'Shared rule', proof: null })),
    });
    renderApp(<MemoryPage />, '/memory');
    await userEvent.click(await screen.findByRole('button', { name: 'Shared rule' }));
    const drawer = await screen.findByRole('dialog', { name: 'Learning' });
    await userEvent.click(within(drawer).getByRole('button', { name: 'Edit' }));

    expect(within(drawer).getByRole('textbox', { name: 'Title' })).toBeTruthy();
    expect(within(drawer).queryByRole('textbox', { name: 'Proof' })).toBeNull();
  });

  it('requires the confirmation dialog, showing the record and its scope, before the DELETE is sent', async () => {
    const { calls } = memoryRoutes({
      [`DELETE /api/v1/memory/${REPO}/1`]: () => json({ id: 1, scope: REPO, deleted: true }),
    });
    renderApp(<MemoryPage />, '/memory');
    await userEvent.click(await screen.findByRole('button', { name: 'Record 1' }));
    const drawer = await screen.findByRole('dialog', { name: 'Learning' });

    await userEvent.click(within(drawer).getByRole('button', { name: 'Delete' }));
    const dialog = await screen.findByRole('dialog', { name: 'Delete this learning?' });
    expect(within(dialog).getByText('Check the lock')).toBeTruthy();
    expect(within(dialog).getByText('example-owner/example-repo')).toBeTruthy();
    expect(requests(calls, `DELETE /api/v1/memory/${REPO}/1`)).toHaveLength(0);

    await userEvent.click(within(dialog).getByRole('button', { name: 'Delete learning' }));
    await waitFor(() => expect(requests(calls, `DELETE /api/v1/memory/${REPO}/1`)).toHaveLength(1));
    expect(JSON.parse(requests(calls, `DELETE /api/v1/memory/${REPO}/1`)[0].body)).toEqual({ revision: 2 });
    expect(await screen.findByText('Learning deleted. Agents no longer receive it.')).toBeTruthy();
  });

  it('shows no green Confirmed row after a failed list refetch (#330 review)', async () => {
    let failList = false;
    mockApi({
      'GET /api/v1/session': () => json(SESSION),
      'GET /api/v1/memory': () => (failList ? apiError(500, 'internal') : json(listPage(1, 25, 3))),
      [`GET /api/v1/memory/${REPO}/1`]: () => json(detail()),
    });
    renderApp(<MemoryPage />, '/memory');
    expect((await screen.findAllByText('Confirmed')).length).toBeGreaterThan(0);
    failList = true;
    await act(async () => {
      await lastQueryClient()?.refetchQueries({ queryKey: ['memory'] });
    });
    expect(await screen.findByRole('button', { name: /retry/i })).toBeTruthy();
    // The retained rows must not stay on screen. "Confirmed" still appears once as the status filter's own option, so
    // the row title is the check for the rows, not the word.
    expect(screen.queryByText('Record 1')).toBeNull();
  });

  it('during an Apply restart, shows a waiting line (not an error) and loads by itself once Engram is ready (#288)', async () => {
    // Navigating to Memory while Engram starts: the memory store answers 503 until the restart finishes.
    let ready = false;
    const restarting = (engram: 'starting' | 'healthy') => json({
      version: '1.2.3',
      controller: { running: ready, health: ready ? 'healthy' : 'unknown', unit: { state: ready ? 'active' : 'activating' } },
      runtime: { live: ready, health: ready ? 'healthy' : 'unknown', unit: { state: ready ? 'active' : 'activating' } },
      web: { unit: { state: 'active' } },
      drain: { requested: false },
      pending: { config: false, roles: false, providers: false },
      apply: {
        record: { status: 'applied', message: 'Applied 1 change.', at: 't2' },
        unit: { state: 'inactive' },
        wait: ready ? null : 'pending',
      },
      projects: {},
      engram: engram,
    });
    const { calls } = mockApi({
      'GET /api/v1/session': () => json(SESSION),
      'GET /api/v1/setup': () => json({ required: false }),
      'GET /api/v1/status': () => restarting(ready ? 'healthy' : 'starting'),
      'GET /api/v1/engram': () => json({ state: ready ? 'healthy' : 'starting', problems: [], notes: [], evidence: 'current' }),
      'GET /api/v1/memory': () => (ready ? json(listPage(1, 25, 3)) : apiError(503, 'memory_unavailable')),
      'GET /api/v1/projects': () => json({ projects: [] }),
      'GET /api/v1/runtime': () => json({ version: '2.5.1', live: ready }),
      'GET /api/v1/providers': () => json({ providers: [] }),
      'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }),
      'GET /api/v1/roles': () => json({ roles: {} }),
    });
    renderApp(<App />, '/memory');
    expect(await screen.findByText(/The memory store is starting after Apply/)).toBeTruthy();
    // It is a waiting line, not the error alert, and the page keeps its heading.
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByRole('heading', { name: 'Memory' })).toBeTruthy();

    ready = true;
    // The memory list recovers without a Retry: it is re-read until it answers.
    expect(await screen.findByText('Record 1', {}, { timeout: 8000 })).toBeTruthy();
    expect(requests(calls, 'GET /api/v1/memory').length).toBeGreaterThan(1);
  }, 15000);

  it('does not mask an unrelated Memory error during an Apply restart', async () => {
    // The restart is under way (the apply unit runs), but this failure is not a startup 503: it is a real error.
    memoryRoutes({
      'GET /api/v1/setup': () => json({ required: false }),
      'GET /api/v1/projects': () => json({ projects: [] }),
      'GET /api/v1/runtime': () => json({ version: '2.5.1', live: false }),
      'GET /api/v1/providers': () => json({ providers: [] }),
      'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }),
      'GET /api/v1/roles': () => json({ roles: {} }),
      'GET /api/v1/engram': () => json({ state: 'starting', problems: [], notes: [], evidence: 'current' }),
      'GET /api/v1/memory': () => apiError(500, 'internal'),
      'GET /api/v1/status': () => json({
        version: '1.2.3',
        controller: { running: false, health: 'unknown', unit: { state: 'activating' } },
        runtime: { live: false, health: 'unknown', unit: { state: 'activating' } },
        web: { unit: { state: 'active' } },
        drain: { requested: false },
        pending: { config: false, roles: false, providers: false },
        apply: { record: { status: 'applying', message: 'applying', at: 't1' }, unit: { state: 'activating' }, wait: 'pending' },
        projects: {},
      }),
    });
    renderApp(<App />, '/memory');
    // The bar shows the restart is under way; the page still shows its own error.
    expect(await screen.findByText(/Services are starting after Apply/)).toBeTruthy();
    expect(await screen.findByRole('button', { name: 'Retry' }, { timeout: 5000 })).toBeTruthy();
    expect(screen.queryByText(/The memory store is starting after Apply/)).toBeNull();
  });

  it('shows the unavailable state with retry while the filters and heading stay on screen', async () => {
    memoryRoutes({
      'GET /api/v1/memory': () => apiError(503, 'memory_unavailable'),
    });
    renderApp(<MemoryPage />, '/memory');
    expect(await screen.findByText('The memory store is unavailable. Check the Engram section on the Troubleshooting page, then retry.')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Retry' })).toBeTruthy();
    expect(screen.getByRole('heading', { name: 'Memory' })).toBeTruthy();
    expect(screen.getByRole('combobox', { name: 'Status' })).toBeTruthy();
  });
});

describe('startup wait holds through a slow recheck (#288)', () => {
  it('keeps the waiting line, not a loader, while a recheck of the startup 503 is in flight', async () => {
    // Engram starts: the memory store answers 503. Each recheck is slow; the waiting line must stay through it.
    let reads = 0;
    let release: () => void = () => undefined;
    const slow = new Promise<void>((resolve) => { release = resolve; });
    memoryRoutes({
      'GET /api/v1/setup': () => json({ required: false }),
      'GET /api/v1/projects': () => json({ projects: [] }),
      'GET /api/v1/runtime': () => json({ version: '2.5.1', live: false }),
      'GET /api/v1/providers': () => json({ providers: [] }),
      'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }),
      'GET /api/v1/roles': () => json({ roles: {} }),
      'GET /api/v1/engram': () => json({ state: 'starting', problems: [], notes: [], evidence: 'current' }),
      'GET /api/v1/status': () => json({
        version: '1.2.3',
        controller: { running: false, health: 'unknown', unit: { state: 'activating' } },
        runtime: { live: false, health: 'unknown', unit: { state: 'activating' } },
        web: { unit: { state: 'active' } },
        drain: { requested: false },
        pending: { config: false, roles: false, providers: false },
        apply: { record: { status: 'applying', message: 'applying', at: 't1' }, unit: { state: 'activating' }, wait: 'pending' },
        projects: {},
      }),
      'GET /api/v1/memory': async () => {
        reads += 1;
        if (reads > 1) {
          // A slow recheck: the request is in flight while the test looks at the screen.
          await slow;
        }
        return apiError(503, 'memory_unavailable');
      },
    });
    renderApp(<App />, '/memory');
    expect(await screen.findByText(/The memory store is starting after Apply/, {}, { timeout: 5000 })).toBeTruthy();
    // The recheck fires every LIVE_POLL_MS; wait for the second read, which is now in flight.
    await waitFor(() => expect(reads).toBeGreaterThan(1), { timeout: 8000 });
    expect(screen.getByText(/The memory store is starting after Apply/)).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    release();
  }, 20000);
});

describe('a real failure is not waited for (#288)', () => {
  it('after applied, with Engram failed, the Memory page shows the normal error, not a waiting line', async () => {
    // The apply finished (applied, inside its window) but Engram failed: a real failure, so no wait.
    memoryRoutes({
      'GET /api/v1/setup': () => json({ required: false }),
      'GET /api/v1/projects': () => json({ projects: [] }),
      'GET /api/v1/runtime': () => json({ version: '2.5.1', live: true }),
      'GET /api/v1/providers': () => json({ providers: [] }),
      'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }),
      'GET /api/v1/roles': () => json({ roles: {} }),
      'GET /api/v1/engram': () => json({ state: 'failed', problems: ['Engram did not start.'], notes: [], evidence: 'current' }),
      'GET /api/v1/status': () => json({
        version: '1.2.3',
        controller: { running: true, health: 'healthy', unit: { state: 'active' } },
        runtime: { live: false, health: 'unknown', unit: { state: 'failed' } },
        web: { unit: { state: 'active' } },
        drain: { requested: false },
        pending: { config: false, roles: false, providers: false },
        apply: { record: { status: 'applied', message: 'Applied 1 change.', at: 't-now' }, unit: { state: 'inactive' }, wait: 'pending' },
        projects: {},
      }),
      'GET /api/v1/memory': () => apiError(503, 'memory_unavailable'),
    });
    renderApp(<App />, '/memory');
    expect(await screen.findByRole('alert', {}, { timeout: 5000 })).toBeTruthy();
    expect(screen.queryByText(/is starting after Apply/)).toBeNull();
  }, 15000);
});

describe('a killed apply and an unrelated 503 are not waited for (#288)', () => {
  const READY_STATUS = {
    version: '1.2.3',
    controller: { running: true, health: 'healthy', unit: { state: 'active' } },
    runtime: { live: true, health: 'healthy', unit: { state: 'active' } },
    web: { unit: { state: 'active' } },
    drain: { requested: false },
    pending: { config: false, roles: false, providers: false },
    projects: {},
  };
  const COMMON = {
    'GET /api/v1/setup': () => json({ required: false }),
    'GET /api/v1/projects': () => json({ projects: [] }),
    'GET /api/v1/runtime': () => json({ version: '2.5.1', live: true }),
    'GET /api/v1/providers': () => json({ providers: [] }),
    'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }),
    'GET /api/v1/roles': () => json({ roles: {} }),
    'GET /api/v1/engram': () => json({ state: 'healthy', problems: [], notes: [], evidence: 'current' }),
  };

  it('a killed apply (record applying, unit inactive, services healthy) shows the normal error, not starting', async () => {
    memoryRoutes({
      ...COMMON,
      'GET /api/v1/status': () => json({
        ...READY_STATUS,
        apply: { record: { status: 'applying', message: 'applying', at: 't-killed' }, unit: { state: 'inactive' }, wait: 'pending' },
      }),
      'GET /api/v1/memory': () => apiError(503, 'memory_unavailable'),
    });
    renderApp(<App />, '/memory');
    expect(await screen.findByRole('alert', {}, { timeout: 5000 })).toBeTruthy();
    expect(screen.queryByText(/is starting after Apply/)).toBeNull();
  }, 15000);

  it('after ready, an unrelated memory_unavailable within 5 minutes is a normal error, not startup', async () => {
    memoryRoutes({
      ...COMMON,
      'GET /api/v1/status': () => json({
        ...READY_STATUS,
        apply: { record: { status: 'applied', message: 'Applied 1 change.', at: 't-recent' }, unit: { state: 'inactive' }, wait: 'pending' },
      }),
      'GET /api/v1/memory': () => apiError(503, 'memory_unavailable'),
    });
    renderApp(<App />, '/memory');
    expect(await screen.findByRole('alert', {}, { timeout: 5000 })).toBeTruthy();
    expect(screen.queryByText(/The memory store is starting after Apply/)).toBeNull();
  }, 15000);
});

describe('a held startup error belongs to its own query key (#288)', () => {
  it('after a filter change, the new key loads and shows no error from the previous key', async () => {
    let filtered = false;
    let release: () => void = () => undefined;
    const slow = new Promise<void>((resolve) => { release = resolve; });
    memoryRoutes({
      'GET /api/v1/setup': () => json({ required: false }),
      'GET /api/v1/projects': () => json({ projects: [] }),
      'GET /api/v1/runtime': () => json({ version: '2.5.1', live: false }),
      'GET /api/v1/providers': () => json({ providers: [] }),
      'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }),
      'GET /api/v1/roles': () => json({ roles: {} }),
      'GET /api/v1/engram': () => json({ state: 'starting', problems: [], notes: [], evidence: 'current' }),
      'GET /api/v1/status': () => json({
        version: '1.2.3',
        controller: { running: false, health: 'unknown', unit: { state: 'activating' } },
        runtime: { live: false, health: 'unknown', unit: { state: 'activating' } },
        web: { unit: { state: 'active' } },
        drain: { requested: false },
        pending: { config: false, roles: false, providers: false },
        apply: { record: { status: 'applied', message: 'Applied 1 change.', at: 't-key' }, unit: { state: 'activating' }, wait: 'pending' },
        projects: {},
      }),
      'GET /api/v1/memory': async () => {
        // Only the first (unfiltered) key answers 503; the filtered key's request is held open.
        if (!filtered) {
          return apiError(503, 'memory_unavailable');
        }
        await slow;
        return json({ items: [], total: 0, page: 1, page_size: 25 });
      },
    });
    renderApp(<App />, '/memory');
    expect(await screen.findByText(/The memory store is starting after Apply/, {}, { timeout: 5000 })).toBeTruthy();
    filtered = true;
    await pickOption(screen.getByRole('combobox', { name: 'Status' }), 'Confirmed');
    // The new key is loading: its loader shows, and the previous key's startup error does not.
    await waitFor(() => expect(screen.queryByText(/The memory store is starting after Apply/)).toBeNull(), { timeout: 5000 });
    release();
  }, 20000);
});

describe('a startup hold with placeholder rows (#288)', () => {
  it('a filter change with rows already loaded shows the new key loading, not the previous rows or its error', async () => {
    let filtered = false;
    let release: () => void = () => undefined;
    const slow = new Promise<void>((resolve) => { release = resolve; });
    const { calls } = memoryRoutes({
      'GET /api/v1/setup': () => json({ required: false }),
      'GET /api/v1/projects': () => json({ projects: [] }),
      'GET /api/v1/runtime': () => json({ version: '2.5.1', live: true }),
      'GET /api/v1/providers': () => json({ providers: [] }),
      'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }),
      'GET /api/v1/roles': () => json({ roles: {} }),
      'GET /api/v1/engram': () => json({ state: 'healthy', problems: [], notes: [], evidence: 'current' }),
      'GET /api/v1/status': () => json({
        version: '1.2.3',
        controller: { running: true, health: 'healthy', unit: { state: 'active' } },
        runtime: { live: true, health: 'healthy', unit: { state: 'active' } },
        web: { unit: { state: 'active' } },
        drain: { requested: false },
        pending: { config: false, roles: false, providers: false },
        apply: { record: null, unit: { state: 'inactive' } },
        projects: {},
      }),
      'GET /api/v1/memory': async () => {
        if (!filtered) {
          return json(listPage(1, 25, 60));
        }
        // The filtered key: its first request is a startup 503 that is held until the release.
        await slow;
        return apiError(503, 'memory_unavailable');
      },
    });
    renderApp(<App />, '/memory');
    expect(await screen.findByText('Showing 1 to 25 of 60')).toBeTruthy();
    filtered = true;
    await pickOption(screen.getByRole('combobox', { name: 'Status' }), 'Confirmed');
    // The new key is loading (placeholder rows stay, as on any filter change). Its held startup error must not appear:
    // the hold keeps only the same key's error, so the previous key's state never reaches the new one.
    await waitFor(() => expect(requests(calls, 'GET /api/v1/memory').at(-1)?.url).toContain('status=confirmed'));
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 300)); });
    expect(screen.queryByText(/The memory store is starting after Apply/)).toBeNull();
    release();
  }, 20000);
});

describe('Apply restart sequence on the Memory page never shows a red alert (#288)', () => {
  /** One server snapshot per step of the reproduction; the Apply POST moves the fake server to its first step. */
  type Step = {
    status: Record<string, unknown>;
    engram: Record<string, unknown>;
    memory: 'ok' | 'starting' | 'slow-starting';
  };
  const UP = { live: true, health: 'healthy', unit: { state: 'active' } };
  const DOWN = { live: false, health: 'unknown', unit: { state: 'inactive' } };
  const STATUS_BASE = {
    version: '1.2.3',
    web: { unit: { state: 'active' } },
    drain: { requested: false },
    pending: { config: true, roles: false, providers: false },
    projects: {},
  };
  const status = (controller: Record<string, unknown>, runtime: Record<string, unknown>, apply: Record<string, unknown>) =>
    ({ ...STATUS_BASE, controller, runtime, apply });
  const RUNNING = { running: true, health: 'healthy', unit: { state: 'active' } };
  const STOPPED = { running: false, health: 'unknown', unit: { state: 'inactive' } };
  const STARTING_ENGRAM = { state: 'starting', problems: ['Engram is starting.'], notes: [], evidence: 'current' };
  const HEALTHY_ENGRAM = { state: 'healthy', problems: [], notes: [], evidence: 'current' };
  const OLD_APPLIED = { record: { status: 'applied', message: 'Applied 1 change.', at: 't-old' }, unit: { state: 'inactive' }, wait: 'expired' };

  it.each([
    ['an old applied record past its wait', OLD_APPLIED],
    ['no record yet', { record: null, unit: { state: 'inactive' }, wait: null }],
  ])('from %s: no step shows a role=alert and the rows load after the restart', async (_label, oldApply) => {
    // The fake server's state, moved by the Apply POST and by each status step below.
    let step = 0;
    let memoryReads = 0;
    let releaseMemory: () => void = () => undefined;
    const memoryGate = new Promise<void>((resolve) => { releaseMemory = resolve; });
    const steps: Step[] = [
      // 1. The apply unit runs with the OLD record: the bar's running line; not an alert. (Before the click the unit is
      // inactive with the old record, so Apply is offered; see `before` below.)
      { status: status(STOPPED, DOWN, { record: oldApply.record, unit: { state: 'activating' }, wait: oldApply.wait }), engram: STARTING_ENGRAM, memory: 'starting' },
      // 2. A new `applying` record, units inactive: the apply has begun but nothing is up yet.
      { status: status(STOPPED, DOWN, { record: { status: 'applying', message: 'applying', at: 't2' }, unit: { state: 'inactive' }, wait: 'pending' }), engram: STARTING_ENGRAM, memory: 'starting' },
      // 3. Services active but not ready (the controller is up, the runtime is not live yet).
      { status: status(RUNNING, DOWN, { record: { status: 'applying', message: 'applying', at: 't2' }, unit: { state: 'activating' }, wait: 'pending' }), engram: STARTING_ENGRAM, memory: 'starting' },
      // 3b. Every service is observed ready, but the apply unit still runs and the record is `applying`: the server holds
      // lifecycle.lock until `applied` is written, so Memory still answers 503 (migration_pending). The wait holds.
      { status: status(RUNNING, UP, { record: { status: 'applying', message: 'applying', at: 't2' }, unit: { state: 'activating' }, wait: 'pending' }), engram: HEALTHY_ENGRAM, memory: 'starting' },
      // 4. `applied` with Engram still starting: the wait is pending, so the starting line.
      { status: status(RUNNING, UP, { record: { status: 'applied', message: 'Applied 1 change.', at: 't3' }, unit: { state: 'inactive' }, wait: 'pending' }), engram: STARTING_ENGRAM, memory: 'starting' },
      // 5. Engram healthy, the Memory response still held: the page keeps its waiting line, not an alert.
      { status: status(RUNNING, UP, { record: { status: 'applied', message: 'Applied 1 change.', at: 't3' }, unit: { state: 'inactive' }, wait: 'pending' }), engram: HEALTHY_ENGRAM, memory: 'slow-starting' },
      // 6. The Memory response is served: the rows show.
      { status: status(RUNNING, UP, { record: { status: 'applied', message: 'Applied 1 change.', at: 't3' }, unit: { state: 'inactive' }, wait: 'pending' }), engram: HEALTHY_ENGRAM, memory: 'ok' },
    ];
    const current = () => steps[Math.min(step, steps.length - 1)];
    const memoryOk = () => json({ items: [{ id: 1, scope: REPO, repo: 'example-owner/example-repo', title: 'Record 1', status: 'confirmed', created_at: '2026-12-18T10:00:00Z', updated_at: '2026-12-19T10:00:00Z', revision: 1 }], total: 1, page: 1, page_size: 25, scopes: SCOPES });
    const atRest = status(RUNNING, UP, { record: oldApply.record, unit: { state: 'inactive' }, wait: oldApply.wait });
    // Before Apply (step 0 of the page) the store is healthy, so the page loads normally.
    const before = () => (step === 0 ? 'ok' : current().memory);

    const { calls } = memoryRoutes({
      'GET /api/v1/setup': () => json({ required: false }),
      'GET /api/v1/projects': () => json({ projects: [] }),
      'GET /api/v1/runtime': () => json({ version: '2.5.1', live: true }),
      'GET /api/v1/providers': () => json({ providers: [] }),
      'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }),
      'GET /api/v1/roles': () => json({ roles: {} }),
      'GET /api/v1/status': () => json(step === 0 ? atRest : current().status),
      'GET /api/v1/engram': () => json(step === 0 ? HEALTHY_ENGRAM : current().engram),
      'POST /api/v1/apply': () => {
        step = 1;
        return json({ accepted: true }, 202);
      },
      'GET /api/v1/memory': async () => {
        memoryReads += 1;
        if (before() === 'ok') {
          return memoryOk();
        }
        if (before() === 'slow-starting') {
          await memoryGate;
          // The held read answers with the store's state at the time it is served, not the state it started with.
          return before() === 'ok' ? memoryOk() : apiError(503, 'memory_unavailable');
        }
        return apiError(503, 'memory_unavailable');
      },
    });
    // The bar and the Memory page both render; the alert set is checked at each step.
    renderApp(<App />, '/memory');

    // A red error alert is the flash the issue describes. A warn prompt (orange, announced as an alert) is allowed: it
    // is the saved-change prompt, not an error. Mantine sets the colour in --alert-bg.
    const redAlerts = () => screen.queryAllByRole('alert').filter((node) => node.getAttribute('style')?.includes('red-light'));
    const noAlert = () => expect(redAlerts()).toEqual([]);
    // Step 0: the page loads with the old state; the bar is idle or running, never an alert.
    await waitFor(() => expect(calls.some((call) => call.key === 'GET /api/v1/status')).toBe(true));
    noAlert();

    await userEvent.click(await screen.findByRole('button', { name: 'Apply all pending changes' }));
    // Each step: give the page a poll or two to read the new snapshot, then check for any alert.
    for (let index = 1; index < steps.length; index += 1) {
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 2300)); });
      // Name the step in the failure, so a red alert says which state of the reproduction showed it.
      expect({ step: index - 1, red: redAlerts().length }).toEqual({ step: index - 1, red: 0 });
      step = index;
    }
    // The held Memory response is served after Engram is healthy: the rows show, with no alert before or after.
    releaseMemory();
    expect(await screen.findByText('Record 1', {}, { timeout: 8000 })).toBeTruthy();
    noAlert();
    expect(memoryReads).toBeGreaterThan(1);
  }, 60000);
});
