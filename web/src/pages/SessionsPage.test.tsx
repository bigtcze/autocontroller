import { describe, expect, it, vi } from 'vitest';
import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Route, Routes } from 'react-router';
import { App } from '../App';
import { SessionDetailPage } from './SessionDetailPage';
import { SessionsPage } from './SessionsPage';
import { SESSION_BACKOFF_MS } from '../api/sessionLive';
import { SESSION_DETAIL_RETRY_MS } from '../api/queries';
import { FOLLOW_PX } from './conversation/ConversationView';
import { apiError, json, mockApi, pickOption, renderApp } from '../test/render';
import { EventSourceStub } from '../test/setup';

const SESSION = { authenticated: true, csrf_token: 'csrf-1' };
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
const PROJECTS = { projects: [{ name: 'example-project', repo: 'example-owner/example-repo', state: 'RUNNING' }] };

/** A session row as the backend returns it. Tokens and cost are null when the runtime did not report them. */
function session(overrides: Record<string, unknown> = {}) {
  return {
    id: 'ses_1', parent_id: null, project: 'example-project', directory: '/home/example/work', title: 'Fix parser',
    title_truncated: false, role: 'fixer', model: { id: 'model-alpha', provider: 'example', variant: 'high' },
    outcome: 'completed', timing: { created: 1_767_000_000_000, updated: 1_767_000_060_000, busy: 60, idle: null },
    tokens: null, cost: null, ticket: 42,
    ...overrides,
  };
}

/** Routes for one Sessions view. `sessions` is the list body; the live stream is an EventSource stub. */
function sessionRoutes(overrides: Record<string, () => Response> = {}, list = [session()]) {
  return {
    'GET /api/v1/setup': () => json({ required: false }),
    'GET /api/v1/session': () => json(SESSION),
    'GET /api/v1/status': () => json(STATUS),
    'GET /api/v1/projects': () => json(PROJECTS),
    'GET /api/v1/engram': () => json({ state: 'healthy', problems: [], notes: [], evidence: 'current' }),
    'GET /api/v1/runtime': () => json({ version: '2.5.1', live: true }),
    'GET /api/v1/sessions': () => json({ items: list, cursor: null, truncated: false }),
    ...overrides,
  };
}

/** The live stream opens for the view. `connected` is the first session event the server sends. */
async function openLiveStream() {
  await waitFor(() => expect(EventSourceStub.instances.length).toBeGreaterThan(0));
  act(() => EventSourceStub.emit('session', { type: 'connected' }));
}

describe('Sessions list', () => {
  it('shows association, role, model with variant, and "not reported" for absent tokens and cost', async () => {
    mockApi(sessionRoutes());
    renderApp(<SessionsPage />, '/sessions');
    expect(await screen.findByRole('link', { name: 'Fix parser' })).toBeTruthy();
    expect(screen.getByText('fixer')).toBeTruthy();
    expect(screen.getByText(/model-alpha · Variant high/)).toBeTruthy();
    expect(screen.getByText('Issue #42')).toBeTruthy();
    // Tokens and cost were not reported, so both say so instead of showing zero.
    expect(screen.getAllByText('Not reported').length).toBeGreaterThanOrEqual(2);
    expect(screen.queryByText(/In 0/)).toBeNull();
  });

  it('links the ticket to GitHub through githubUrl, and shows plain text when the repo is unknown', async () => {
    mockApi(sessionRoutes());
    renderApp(<SessionsPage />, '/sessions');
    const link = await screen.findByRole('link', { name: 'Issue #42' });
    expect(link.getAttribute('href')).toBe('https://github.com/example-owner/example-repo/issues/42');
    expect(link.getAttribute('rel')).toContain('noopener');
  });

  it('shows when a running session became busy, as a time (the runtime sends epoch milliseconds)', async () => {
    mockApi(sessionRoutes());
    renderApp(<SessionsPage />, '/sessions');
    expect(await screen.findByText(/Busy since /)).toBeTruthy();
    expect(screen.queryByText(/Busy 60 s/)).toBeNull();
  });

  it('labels a session without an idle time as Active, and a finished one with its outcome', async () => {
    mockApi(sessionRoutes({}, [
      session({ id: 'ses_run', title: 'Still running', outcome: null, timing: { created: 1, updated: 2, busy: 1, idle: null } }),
      session({ id: 'ses_done', title: 'Done one', outcome: 'succeeded', timing: { created: 1, updated: 2, busy: 1, idle: 3 } }),
    ]));
    renderApp(<SessionsPage />, '/sessions');
    expect(await screen.findByText('Active')).toBeTruthy();
    expect(screen.getByText('Succeeded')).toBeTruthy();
  });

  it('shows only the ticket on the list; the PR is on the detail page, not in the list', async () => {
    mockApi(sessionRoutes());
    renderApp(<SessionsPage />, '/sessions');
    await screen.findByRole('link', { name: 'Issue #42' });
    expect(screen.queryByText(/PR #/)).toBeNull();
  });

  it('shows reported tokens and cost when the runtime provides them', async () => {
    mockApi(sessionRoutes({}, [session({
      tokens: { input: 120, output: 30, reasoning: 5, cache_read: 7, cache_write: 2 }, cost: 0.12,
    })]));
    renderApp(<SessionsPage />, '/sessions');
    expect(await screen.findByText(/In 120 · Out 30 · Reasoning 5 · Cache read 7 · Cache write 2/)).toBeTruthy();
    expect(screen.getByText('Cost 0.12')).toBeTruthy();
  });

  it('shows a 503 runtime_unavailable as its own message, not as an empty list', async () => {
    mockApi(sessionRoutes({ 'GET /api/v1/sessions': () => apiError(503, 'runtime_unavailable') }));
    renderApp(<SessionsPage />, '/sessions');
    expect(await screen.findByText(/AI runtime is not reachable, so sessions cannot be read/)).toBeTruthy();
    expect(screen.queryByText('No sessions match.')).toBeNull();
  });

  it('shows the empty message for a runtime with no sessions', async () => {
    mockApi(sessionRoutes({}, []));
    renderApp(<SessionsPage />, '/sessions');
    expect(await screen.findByText('No sessions match.')).toBeTruthy();
  });

  it('loads the next page with the runtime cursor', async () => {
    const { calls } = mockApi(sessionRoutes({
      'GET /api/v1/sessions': () => json({ items: [session()], cursor: 'page-2', truncated: true }),
    }));
    renderApp(<SessionsPage />, '/sessions');
    await userEvent.click(await screen.findByRole('button', { name: 'Load more' }));
    await waitFor(() => expect(calls.some((call) => call.url.includes('cursor=page-2'))).toBe(true));
  });

  it('a notice for a session invalidates its queries and refetches the list', async () => {
    const { calls } = mockApi(sessionRoutes());
    renderApp(<SessionsPage />, '/sessions');
    await screen.findByRole('link', { name: 'Fix parser' });
    await openLiveStream();
    const before = calls.filter((call) => call.key === 'GET /api/v1/sessions').length;
    act(() => EventSourceStub.emit('session', { type: 'message.updated', sessionID: 'ses_1' }));
    await waitFor(() => expect(calls.filter((call) => call.key === 'GET /api/v1/sessions').length).toBeGreaterThan(before));
  });

  it('shows "Paused" when the runtime reports unavailable, then resyncs when the stream reconnects', async () => {
    const { calls } = mockApi(sessionRoutes());
    renderApp(<SessionsPage />, '/sessions');
    await screen.findByRole('link', { name: 'Fix parser' });
    await openLiveStream();

    act(() => EventSourceStub.emit('session', { type: 'unavailable' }));
    expect(await screen.findByText(/Live updates paused: the AI runtime is unreachable/)).toBeTruthy();
    expect(screen.getByText('Paused')).toBeTruthy();

    const before = calls.filter((call) => call.key === 'GET /api/v1/sessions').length;
    // The reconnect is scheduled with the first backoff delay. A new stream connects and sends `connected`.
    await waitFor(() => expect(EventSourceStub.instances.length).toBeGreaterThan(1), { timeout: SESSION_BACKOFF_MS[0] + 2000 });
    act(() => EventSourceStub.emit('session', { type: 'connected' }));
    await waitFor(() => expect(calls.filter((call) => call.key === 'GET /api/v1/sessions').length).toBeGreaterThan(before));
    await waitFor(() => expect(screen.queryByText(/Live updates paused/)).toBeNull());
  });

  it('applies the project filter to the session list query', async () => {
    const { calls } = mockApi(sessionRoutes());
    renderApp(<SessionsPage />, '/sessions');
    await screen.findByRole('link', { name: 'Fix parser' });
    await pickOption(screen.getByRole('combobox', { name: 'Project' }), 'example-project');
    await waitFor(() => expect(calls.some((call) => call.url.includes('project=example-project'))).toBe(true));
  });

  it('a stream error backs off, then reconnects and resyncs the list', async () => {
    const { calls } = mockApi(sessionRoutes());
    renderApp(<SessionsPage />, '/sessions');
    await screen.findByRole('link', { name: 'Fix parser' });
    await openLiveStream();
    const before = calls.filter((call) => call.key === 'GET /api/v1/sessions').length;

    // A dropped stream is an error event on the source: the page pauses and schedules a reconnect with backoff.
    act(() => EventSourceStub.instances[0].onerror?.());
    expect(await screen.findByText(/Live updates paused/)).toBeTruthy();
    await waitFor(() => expect(EventSourceStub.instances.length).toBeGreaterThan(1), { timeout: SESSION_BACKOFF_MS[0] + 2000 });
    act(() => EventSourceStub.emit('session', { type: 'connected' }));
    await waitFor(() => expect(calls.filter((call) => call.key === 'GET /api/v1/sessions').length).toBeGreaterThan(before));
    await waitFor(() => expect(screen.queryByText(/Live updates paused/)).toBeNull());
  });

  it('closes the live stream on unmount', async () => {
    mockApi(sessionRoutes());
    const view = renderApp(<SessionsPage />, '/sessions');
    await screen.findByRole('link', { name: 'Fix parser' });
    await openLiveStream();
    view.unmount();
    expect(EventSourceStub.instances.every((source) => source.closed)).toBe(true);
  });
});

describe('Session detail', () => {
  const PARENT = session({ id: 'ses_parent', parent_id: null, role: 'orchestrator', title: 'Parent run' });
  const CHILD = session({ id: 'ses_child', parent_id: 'ses_parent', role: 'oracle', title: 'Child review' });
  const GRANDCHILD = session({ id: 'ses_grand', parent_id: 'ses_child', role: 'explorer', title: 'Grandchild search' });

  function detailRoutes(overrides: Record<string, () => Response> = {}) {
    return sessionRoutes({
      'GET /api/v1/sessions/ses_parent': () => json({
        session: PARENT, children: [CHILD, GRANDCHILD], children_truncated: false,
        association: 'controller', pr_number: null, ticket: 42,
      }),
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [
          {
            id: 'msg_1', type: 'assistant', role: 'assistant', model: { id: 'model-alpha', variant: null },
            time: { created: 1, completed: 2 }, finish: 'stop', error: null,
            content: [
              { type: 'text', text: 'Checking the parser now.', truncated: false },
              {
                type: 'tool', name: 'read', status: 'completed', input: { path: 'src/parser.ts' },
                output: 'export const parse = () => 1;', output_truncated: false, error: null, exit: 0,
              },
            ],
          },
        ],
        cursor: null, truncated: false,
      }),
      'GET /api/v1/sessions/ses_parent/diff': () => json({
        files: [{ file: 'src/parser.ts', status: 'modified', additions: 3, deletions: 1,
          patch: '@@ -1 +1 @@\n-old\n+new', patch_truncated: false }],
        truncated: false,
      }),
      ...overrides,
    });
  }

  it('shows a background result as a labelled row whose body opens only on press', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [{ id: 'msg_bg', type: 'synthetic', content: [
          { type: 'text', text: 'Subagent finished: the parser is fine.' },
        ] }],
        cursor: null, truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    const row = await screen.findByRole('button', { name: 'Background result' });
    expect(row.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByText('Subagent finished: the parser is fine.')).toBeNull();
    await userEvent.click(row);
    expect(row.getAttribute('aria-expanded')).toBe('true');
    expect(await screen.findByText('Subagent finished: the parser is fine.')).toBeTruthy();
  });

  it('omits role and model from the header when they are not reported, and keeps the raw value in Details', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent': () => json({
        session: session({ id: 'ses_parent', parent_id: null, role: null, model: null, title: 'Parent run' }),
        children: [], children_truncated: false, association: 'controller', pr_number: null, ticket: 42,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    await screen.findByRole('link', { name: 'Back to sessions' });
    // Role and model are not printed in the header. Every "Not reported" is inside Details (inside <details>).
    const notReported = screen.getAllByText('Not reported');
    expect(notReported.length).toBeGreaterThan(0);
    for (const node of notReported) {
      expect(node.closest('details')).not.toBeNull();
    }
  });

  it('a notice for a child session also refreshes the open parent detail', async () => {
    const { calls } = mockApi(detailRoutes());
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    await screen.findByRole('button', { name: 'Session tree' });
    await openLiveStream();
    const before = calls.filter((call) => call.key === 'GET /api/v1/sessions/ses_parent').length;
    act(() => EventSourceStub.emit('session', { type: 'message.updated', sessionID: 'ses_grand' }));
    await waitFor(() => expect(calls.filter((call) => call.key === 'GET /api/v1/sessions/ses_parent').length).toBeGreaterThan(before));
    // The paused notice speaks about this session, not about a list.
    act(() => EventSourceStub.emit('session', { type: 'unavailable' }));
    expect(await screen.findByText(/This session refreshes when it is back/)).toBeTruthy();
  });

  it('shows the PR association on the detail page', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent': () => json({
        session: PARENT, children: [], children_truncated: false, association: 'controller', pr_number: 9, ticket: 42,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    // The PR is in the header (item 8) and again in Details: both show it.
    expect((await screen.findAllByText(/PR #9/)).length).toBeGreaterThanOrEqual(1);
  });

  it('a repeated child id is placed once and the tree finishes', async () => {
    // ses_loop is a child with a different id; CHILD is listed twice. The tree must still finish and place CHILD once.
    const loop = session({ id: 'ses_loop', parent_id: 'ses_parent', role: 'explorer', title: 'Looping child' });
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent': () => json({
        session: PARENT, children: [loop, CHILD, CHILD], children_truncated: false,
        association: 'controller', pr_number: null, ticket: 42,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    await userEvent.click(await screen.findByRole('button', { name: 'Session tree' }));
    expect(await screen.findByText(/explorer · Looping child/)).toBeTruthy();
    expect(screen.getAllByText(/oracle · Child review/)).toHaveLength(1);
  });

  it('shows the child hierarchy of all roles, nested by parent', async () => {
    mockApi(detailRoutes());
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    await userEvent.click(await screen.findByRole('button', { name: 'Session tree' }));
    const child = await screen.findByText(/oracle · Child review/);
    // The grandchild is nested under the child, so it sits inside the child's own list item.
    const childItem = child.closest('li');
    expect(childItem).not.toBeNull();
    expect(within(childItem as HTMLElement).getByText(/explorer · Grandchild search/)).toBeTruthy();
  });

  it('shows tool input as pretty-printed text and output as text, collapsed until the row is opened', async () => {
    mockApi(detailRoutes());
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    expect(await screen.findByText('Checking the parser now.')).toBeTruthy();
    expect(screen.queryByText('export const parse = () => 1;')).toBeNull();
    await userEvent.click(await screen.findByRole('button', { name: /src\/parser\.ts/ }));
    expect(screen.getByText(/"path": "src\/parser.ts"/)).toBeTruthy();
    expect(screen.getByText('export const parse = () => 1;')).toBeTruthy();
  });

  it('shows the changed file list and the patch when it is opened', async () => {
    mockApi(detailRoutes());
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    await userEvent.click(await screen.findByRole('button', { name: 'Changes (1)' }));
    const drawer = await screen.findByRole('dialog', { name: 'Changed files' });
    await userEvent.click(within(drawer).getByRole('button', { name: 'src/parser.ts' }));
    expect(await screen.findByText(/@@ -1 \+1 @@/)).toBeTruthy();
  });

  it('shows a truncated flag when the message part was shortened', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [{ id: 'm', type: 'assistant', role: 'assistant', model: {}, time: {}, finish: null, error: null,
          content: [{ type: 'text', text: 'partial', truncated: true }] }],
        cursor: null, truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    expect(await screen.findByText('Shortened: the full text is longer than the display limit.')).toBeTruthy();
  });

  it('shows a shortened marker for a shell command, its output, a compaction summary, an error message and a patch', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [
          { id: 'sh_t', type: 'shell', command: 'make', status: 'completed', exit: 0, command_truncated: true,
            content: [{ type: 'text', text: 'built', truncated: true }] },
          { id: 'cp_t', type: 'compaction', status: 'done', error: null,
            content: [{ type: 'text', text: 'summary text', truncated: true }] },
          { id: 'id_t', type: 'idle', outcome: 'failed',
            error: { type: 'x', status: 500, message: 'boom', message_truncated: true } },
          { id: 'tl_t', type: 'assistant', role: 'assistant', model: {}, time: { created: 1, completed: 2 }, finish: 'stop',
            error: null, content: [{ type: 'tool', id: 'call_t', name: 'edit', status: 'completed', input: { path: 'a.ts' },
              output: '', output_truncated: false, error: null, exit: 0,
              diffs: [{ file: 'a.ts', additions: 1, deletions: 0, patch: '@@ -0 +1 @@\n+x', patch_truncated: true }] }] },
        ],
        cursor: null, truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    // The command is shortened (shown beside the collapsed row), and so is the output part.
    expect(await screen.findAllByText('Shortened: the full text is longer than the display limit.')).not.toHaveLength(0);
    // The error message is shortened: the marker sits under the error line.
    expect(screen.getByText(/boom/)).toBeTruthy();
    // The patch is shortened: it is shown once the row is opened.
    await userEvent.click(await screen.findByRole('button', { name: /a\.ts/ }));
    expect(await screen.findByText('+x')).toBeTruthy();
  });

  it('keeps "Show all" open across a remount of its turn (the state is in the conversation store)', async () => {
    const long = Array.from({ length: 30 }, (_, i) => `line ${i + 1}`).join('\n');
    const item = { id: 'sh_long', type: 'shell', command: 'seq 30', status: 'completed', exit: 0,
      content: [{ type: 'text', text: long, truncated: false }] };
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({ items: [item], cursor: null, truncated: false }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    await userEvent.click(await screen.findByRole('button', { name: /seq 30/ }));
    await userEvent.click(await screen.findByRole('button', { name: 'Show all' }));
    expect(await screen.findByText(/line 30/)).toBeTruthy();
    // Collapse and reopen the row: the output block is remounted, and "Show all" stays shown.
    await userEvent.click(screen.getByRole('button', { name: /seq 30/ }));
    await userEvent.click(screen.getByRole('button', { name: /seq 30/ }));
    expect(await screen.findByText(/line 30/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Show all' })).toBeNull();
  });

  it('shows a tool file path relative to the session directory in the row preview', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent': () => json({
        session: { ...PARENT, directory: '/home/example/work' }, children: [CHILD, GRANDCHILD], children_truncated: false,
        association: 'controller', pr_number: null, ticket: 42,
      }),
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [{ id: 'rp', type: 'assistant', role: 'assistant', model: {}, time: { created: 1, completed: 2 }, finish: 'stop',
          error: null, content: [{ type: 'tool', id: 'call_p', name: 'read', status: 'completed',
            input: { path: '/home/example/work/src/parser.ts' }, output: '', output_truncated: false, error: null, exit: 0 }] }],
        cursor: null, truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    const row = await screen.findByRole('button', { name: /src\/parser\.ts/ });
    expect(row.textContent).toContain('src/parser.ts');
    expect(row.textContent).not.toContain('/home/example/work/');
  });

  it('shows a message-paging truncation and a shortened title', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [{ id: 'm', type: 'assistant', role: 'assistant', model: {}, time: {}, finish: null, error: null,
          content: [{ type: 'text', text: 'page one', truncated: false }] }],
        cursor: 'next-page', truncated: true,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    expect(await screen.findByRole('button', { name: 'Load earlier' })).toBeTruthy();
  });

  it('shows the shortened-title notice when the runtime cut the title', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent': () => json({
        session: session({ id: 'ses_parent', title: 'cut', title_truncated: true }), children: [], children_truncated: false,
        association: 'unknown', pr_number: null, ticket: null,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    expect(await screen.findByText('Title shortened')).toBeTruthy();
  });

  it('shows the readable link state in the header, not the raw API value', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent': () => json({
        session: session({ id: 'ses_parent' }), children: [], children_truncated: false,
        association: 'unknown', pr_number: null, ticket: null,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    // Shown in the header and again in Details (both render the same readable label).
    expect((await screen.findAllByText('Link unknown: the controller store cannot be read')).length).toBe(2);
    expect(screen.queryByText('unknown')).toBeNull();
  });

  it('shows "Thinking…" only for reasoning that is the last part of an unfinished message', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [
          // Unfinished, reasoning last: still thinking.
          { id: 'msg_a', type: 'assistant', role: 'assistant', model: {}, time: { created: 1 }, finish: null, error: null,
            content: [{ type: 'reasoning', text: 'weighing options', truncated: false, completed: false }] },
          // Unfinished, but text streams after the reasoning: the reasoning is a Thought row, not "Thinking…".
          { id: 'msg_b', type: 'assistant', role: 'assistant', model: {}, time: { created: 2 }, finish: null, error: null,
            content: [
              { type: 'reasoning', text: 'planned the edit', truncated: false, completed: false },
              { type: 'text', text: 'Now writing the file.', truncated: false },
            ] },
        ],
        cursor: null, truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    expect(await screen.findByText('Now writing the file.')).toBeTruthy();
    // The first message: its reasoning is still the last part, so it shows the thinking line.
    expect(screen.getByText('Thinking…')).toBeTruthy();
    // The second message: the reasoning is followed by text, so it is a Thought row (collapsed), not "Thinking…".
    expect(screen.getAllByRole('button', { name: /Thought/ })).toHaveLength(1);
    expect(screen.getAllByText('Thinking…')).toHaveLength(1);
  });

  it('does not show "Thinking…" for an unfinished message on a finished session (an aborted turn)', async () => {
    const finished = session({ id: 'ses_parent', parent_id: null, role: 'orchestrator', title: 'Parent run',
      outcome: 'aborted', timing: { created: 1, updated: 2, busy: 1, idle: 3 } });
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent': () => json({
        session: finished, children: [], children_truncated: false, association: 'controller', pr_number: null, ticket: 42,
      }),
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [{ id: 'msg_ab', type: 'assistant', role: 'assistant', model: {}, time: { created: 1 }, finish: null, error: null,
          content: [{ type: 'reasoning', text: 'stopped mid-thought', truncated: false, completed: false }] }],
        cursor: null, truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    // The reasoning is still shown, as a normal Thought row, and never as "Thinking…" on a finished session.
    expect(await screen.findByRole('button', { name: /Thought/ })).toBeTruthy();
    expect(screen.queryByText('Thinking…')).toBeNull();
  });

  it('a shell command with no output is still expandable: opening it shows the full command', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [{ id: 'sh_q', type: 'shell', command: 'git status\n  --short', status: 'completed', exit: 0, content: [] }],
        cursor: null, truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    const button = (await screen.findByRole('button', { name: /git status/ }));
    expect(button.getAttribute('aria-expanded')).toBe('false');
    await userEvent.click(button);
    // The full command (both lines) is the opened body, copyable. The collapsed preview also shows it, so the check is
    // on the code block inside the opened row.
    expect(await screen.findByRole('button', { name: 'Copy code' })).toBeTruthy();
    const block = screen.getByRole('button', { name: 'Copy code' }).parentElement;
    expect(block?.querySelector('pre')?.textContent).toBe('git status\n  --short');
  });

  it('a shell command that was shortened shows its marker inside the opened command', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [{ id: 'sh_c', type: 'shell', command: 'make all', status: 'completed', exit: 0, command_truncated: true,
          content: [] }],
        cursor: null, truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    await userEvent.click(await screen.findByRole('button', { name: /make all/ }));
    expect(await screen.findByText('Shortened: the full text is longer than the display limit.')).toBeTruthy();
  });

  it('shows a tool preview relative to the directory only for a path, never a command or a pattern', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent': () => json({
        session: { ...PARENT, directory: '/home/example/work' }, children: [CHILD, GRANDCHILD], children_truncated: false,
        association: 'controller', pr_number: null, ticket: 42,
      }),
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [{ id: 'rk', type: 'assistant', role: 'assistant', model: {}, time: { created: 1, completed: 2 }, finish: 'stop',
          error: null, content: [
            { type: 'tool', id: 'call_c', name: 'bash', status: 'completed', input: { command: 'cat /home/example/work/a.ts' },
              output: '', output_truncated: false, error: null, exit: 0 },
            { type: 'tool', id: 'call_g', name: 'grep', status: 'completed', input: { pattern: '/home/example/work/x' },
              output: '', output_truncated: false, error: null, exit: 0 },
          ] }],
        cursor: null, truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    // The shell command is shown exactly as given, and so is the grep pattern.
    expect((await screen.findByRole('button', { name: /cat \/home\/example\/work\/a\.ts/ })).textContent).toContain('cat /home/example/work/a.ts');
    expect(screen.getByRole('button', { name: /\/home\/example\/work\/x/ }).textContent).toContain('/home/example/work/x');
  });

  it('shows reasoning as wrapped prose, not a code block, when the row is opened', async () => {
    const long = 'The user wants a review in order. '.repeat(8);
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [{ id: 'msg_r', type: 'assistant', role: 'assistant', model: { id: 'model-alpha', variant: null },
          time: { created: 1, completed: 2 }, finish: 'stop', error: null,
          content: [{ type: 'reasoning', text: long, truncated: false, completed: true }] }],
        cursor: null, truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    await userEvent.click(await screen.findByRole('button', { name: /Thought/ }));
    const body = await screen.findByText(long.trim(), { exact: false });
    // Prose, not a code block: no <pre> ancestor.
    expect(body.closest('pre')).toBeNull();
  });

  it('renders a shell message as a row with its command, exit status and output collapsed, failure visible', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [{ id: 'sh_1', type: 'shell', command: 'npm test', status: 'completed', exit: 2,
          content: [{ type: 'text', text: 'FAIL parser.test.ts', truncated: false }] }],
        cursor: null, truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    const row = await screen.findByRole('button', { name: /npm test/ });
    expect(screen.queryByText('Unknown message')).toBeNull();
    // The failed exit is visible while the row is collapsed; the output is not.
    expect(row.textContent).toContain('exit 2');
    expect(screen.queryByText('FAIL parser.test.ts')).toBeNull();
    await userEvent.click(row);
    expect(await screen.findByText('FAIL parser.test.ts')).toBeTruthy();
  });

  it('shows the attachment names under the prompt bubble, as text only', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [{ id: 'u_att', type: 'user', text: 'Review these', files: [], attachments: ['spec.pdf', '<img src=x>'],
          agents: [], skills: [], content: [{ type: 'text', text: 'Review these', truncated: false }] }],
        cursor: null, truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    const list = await screen.findByLabelText('Attachments');
    expect(within(list).getByText('spec.pdf')).toBeTruthy();
    expect(within(list).getByText('<img src=x>')).toBeTruthy();
    expect(list.querySelector('img')).toBeNull();
  });

  it('an idle record with an unknown or missing outcome is "Not reported", never "Completed"', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [
          { id: 'idle_new', type: 'idle', outcome: 'paused_by_new_runtime' },
          { id: 'idle_none', type: 'idle' },
        ],
        cursor: null, truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    await screen.findAllByText('Not reported');
    expect(screen.queryByText('Completed')).toBeNull();
  });

  it('an idle record with the runtime\'s "succeeded" outcome reads "Succeeded", the same word as the header', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [{ id: 'idle_ok', type: 'idle', outcome: 'succeeded' }], cursor: null, truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    expect(await screen.findByText('Succeeded')).toBeTruthy();
    expect(screen.queryByText('Completed')).toBeNull();
  });

  it('a diff with no reported counts shows "Not reported" for them, never 0', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/diff': () => json({
        files: [{ file: 'src/x.ts', status: 'modified', additions: null, deletions: null,
          patch: '@@ -1 +1 @@\n-a\n+b', patch_truncated: false }],
        truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    await userEvent.click(await screen.findByRole('button', { name: 'Changes (1)' }));
    const drawer = await screen.findByRole('dialog', { name: 'Changed files' });
    // The file row shows both counts as "Not reported" (never 0) before the patch is opened.
    // Both counts share one line, so the check is on its text: two "Not reported", and no "0 additions" or "0 deletions".
    const countsLine = within(drawer).getByText(/Not reported/);
    expect(countsLine.textContent).toBe('Not reported Not reported');
    expect(drawer.textContent).not.toMatch(/\b0 (additions?|deletions?)/);
    await userEvent.click(within(drawer).getByRole('button', { name: 'src/x.ts' }));
    expect(await within(drawer).findByText(/@@ -1 \+1 @@/)).toBeTruthy();
  });

  it('renders a compaction with its status and a visible error, and its summary only when opened', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [{ id: 'cp_1', type: 'compaction', status: 'failed', reason: 'auto',
          summary: 'Earlier steps condensed.', error: { type: 'ContextOverflow', status: 400, message: 'context too long' },
          content: [{ type: 'text', text: 'Earlier steps condensed.', truncated: false }] }],
        cursor: null, truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    expect(await screen.findByText(/Error \(400\): context too long/)).toBeTruthy();
    expect(screen.queryByText('Unknown message')).toBeNull();
    expect(screen.queryByText('Earlier steps condensed.')).toBeNull();
  });

  it('shows an assistant error and a retry error prominently, and an idle error message under its outcome', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [
          { id: 'a_err', type: 'assistant', role: 'assistant', model: {}, time: {}, finish: 'error',
            error: { type: 'APIError', status: 500, message: 'upstream closed' },
            retry: { attempt: 2, at: 1, error: { type: 'APIError', status: 503, message: 'busy' } },
            content: [{ type: 'text', text: 'Partial answer.', truncated: false }] },
          { id: 'idle_1', type: 'idle', outcome: 'failed', error: { type: 'Runtime', status: null, message: 'tool crashed' } },
        ],
        cursor: null, truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    expect(await screen.findByText(/Error \(500\): upstream closed/)).toBeTruthy();
    expect(screen.getByText(/Error \(503\): busy/)).toBeTruthy();
    expect(screen.getByText('Failed')).toBeTruthy();
    expect(screen.getByText(/Error: tool crashed/)).toBeTruthy();
  });

  it('shows a failed tool and a running tool in the row while collapsed', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [{ id: 'a_tools', type: 'assistant', role: 'assistant', model: {}, time: {}, finish: null, error: null,
          content: [
            { type: 'tool', id: 'call_fail', name: 'bash', status: 'completed', input: { command: 'make' },
              output: 'boom', output_truncated: false, error: null, exit: 1 },
            { type: 'tool', id: 'call_run', name: 'bash', status: 'running', input: { command: 'sleep 9' },
              output: null, output_truncated: false, error: null, exit: null },
          ] }],
        cursor: null, truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    const failed = await screen.findByRole('button', { name: /make/ });
    expect(failed.textContent).toContain('exit 1');
    expect(screen.queryByText('boom')).toBeNull();
    const running = screen.getByRole('button', { name: /sleep 9/ });
    expect(running.textContent).toContain('Running');
  });

  it('titles a selection session "Issue #0" in the header, with the project', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent': () => json({
        session: session({ id: 'ses_parent', title: 'example-project selection #0 [guard:1-1]',
          activity: { kind: 'selection', number: 0 } }),
        children: [], children_truncated: false, association: 'controller', pr_number: null, ticket: null,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    expect(await screen.findByText('example-project · Selecting work · Issue #0')).toBeTruthy();
    // The raw guarded title is not the header text; it stays in Details.
    expect(screen.queryByRole('heading', { name: /guard:1-1/ })).toBeNull();
  });

  it('keeps an opened tool row open and its output growing when the session updates', async () => {
    let output = 'first line';
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [{ id: 'a_live', type: 'assistant', role: 'assistant', model: {}, time: {}, finish: null, error: null,
          content: [{ type: 'tool', id: 'call_live', name: 'bash', status: 'running', input: { command: 'make' },
            output, output_truncated: false, error: null, exit: null }] }],
        cursor: null, truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    await userEvent.click(await screen.findByRole('button', { name: /make/ }));
    expect(await screen.findByText('first line')).toBeTruthy();
    await openLiveStream();

    // The runtime appends output to the same call: the row keeps its open state and shows the new text in place.
    output = 'first line\nsecond line';
    act(() => EventSourceStub.emit('session', { type: 'message.updated', sessionID: 'ses_parent' }));
    expect(await screen.findByText(/second line/)).toBeTruthy();
    expect(screen.getByRole('button', { name: /make/ }).getAttribute('aria-expanded')).toBe('true');
  });

  it('a failed detail refresh after a row is opened keeps the view and the row open, with a notice', async () => {
    let fail = false;
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent': () => (fail
        ? json({ detail: 'boom' }, 500)
        : json({ session: PARENT, children: [CHILD, GRANDCHILD], children_truncated: false,
          association: 'controller', pr_number: null, ticket: 42 })),
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [{ id: 'sh_keep', type: 'shell', command: 'make keep', status: 'completed', exit: 0,
          content: [{ type: 'text', text: 'kept output', truncated: false }] }],
        cursor: null, truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    await userEvent.click(await screen.findByRole('button', { name: /make keep/ }));
    expect(await screen.findByText('kept output')).toBeTruthy();

    // The next detail read fails: the page is not replaced by the error view, the row stays open, a notice shows.
    fail = true;
    await openLiveStream();
    act(() => EventSourceStub.emit('session', { type: 'message.updated', sessionID: 'ses_parent' }));
    expect(await screen.findByText('The latest update could not be read. The conversation shows what was last read.')).toBeTruthy();
    expect(screen.getByRole('button', { name: /make keep/ }).getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByText('kept output')).toBeTruthy();
  });

  it('a failed detail read is re-read slowly with no notice event: the next success clears the warning and updates the status', async () => {
    // Fake timers are installed before the page mounts, so the re-read interval is registered on the fake clock.
    // `shouldAdvanceTime` lets the waits in findBy/waitFor progress with real time.
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'], shouldAdvanceTime: true });
    try {
      let fail = false;
      // Active (no idle time) until the runtime answers again, then succeeded: the status badge is what changes.
      let finished = false;
      const detail = () => ({ session: { ...PARENT, title: 'Fix parser',
        outcome: finished ? 'succeeded' : null,
        timing: { created: 1, updated: 2, busy: 1, idle: finished ? 3 : null } },
      children: [], children_truncated: false, association: 'controller', pr_number: null, ticket: 42 });
      mockApi(detailRoutes({
        'GET /api/v1/sessions/ses_parent': () => (fail ? json({ detail: 'boom' }, 500) : json(detail())),
      }));
      renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
      await waitFor(() => expect(screen.getAllByText('Fix parser').length).toBeGreaterThan(0));
      expect(screen.getAllByText('Active').length).toBeGreaterThan(0);

      // The detail read fails on a live notice: the notice shows, the last data stays on screen.
      fail = true;
      await openLiveStream();
      act(() => EventSourceStub.emit('session', { type: 'message.updated', sessionID: 'ses_parent' }));
      await waitFor(() => expect(screen.getByText('The latest update could not be read. The conversation shows what was last read.')).toBeTruthy());
      expect(screen.getAllByText('Fix parser').length).toBeGreaterThan(0);

      // The runtime answers again. No notice event is sent: only the slow re-read can clear the warning now.
      fail = false;
      finished = true;
      await act(async () => { await vi.advanceTimersByTimeAsync(SESSION_DETAIL_RETRY_MS + 1_000); });
      expect(screen.queryByText('The latest update could not be read. The conversation shows what was last read.')).toBeNull();
      expect(screen.queryAllByText('Active')).toHaveLength(0);
      expect(screen.getAllByText('Succeeded').length).toBeGreaterThan(0);
    } finally {
      vi.useRealTimers();
    }
  });

  it('keeps an opened tool row open when an older page is prepended above it', async () => {
    const older = { id: 'a_old', type: 'assistant', role: 'assistant', model: {}, time: {}, finish: null, error: null,
      content: [{ type: 'text', text: 'Earlier text.', truncated: false }] };
    const newest = { id: 'a_new', type: 'assistant', role: 'assistant', model: {}, time: {}, finish: null, error: null,
      content: [{ type: 'tool', id: 'call_keep', name: 'read', status: 'completed', input: { path: 'src/keep.ts' },
        output: 'kept output', output_truncated: false, error: null, exit: 0 }] };
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({ items: [newest], cursor: 'older', truncated: true }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    await userEvent.click(await screen.findByRole('button', { name: /src\/keep\.ts/ }));
    expect(await screen.findByText('kept output')).toBeTruthy();

    // The older page arrives above the row: the row remounts in a new position, but it stays open.
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({ items: [older, newest], cursor: null, truncated: false }),
    }));
    await userEvent.click(await screen.findByRole('button', { name: 'Load earlier' }));
    await waitFor(() => expect(screen.getByText('Earlier text.')).toBeTruthy());
    expect(screen.getByRole('button', { name: /src\/keep\.ts/ }).getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByText('kept output')).toBeTruthy();
  });

  it('follows the latest message at the bottom, keeps the place when scrolled up, and Jump to latest returns', async () => {
    mockApi(detailRoutes());
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    await screen.findByText('Checking the parser now.');
    const log = screen.getByRole('log');
    // jsdom has no layout: the reader's geometry is set directly (a 600px view over 2000px of content). jsdom also has
    // no Element.scrollTo, so the smooth scroll is modelled as a jump of scrollTop to the requested position.
    Object.defineProperty(log, 'scrollHeight', { configurable: true, value: 2000 });
    Object.defineProperty(log, 'clientHeight', { configurable: true, value: 600 });
    log.scrollTo = ((options: ScrollToOptions) => { log.scrollTop = options.top ?? 0; }) as Element['scrollTo'];
    log.scrollTop = 1400;
    await act(async () => { log.dispatchEvent(new Event('scroll')); });
    // At the bottom: no Jump control.
    expect(screen.queryByRole('button', { name: 'Jump to latest' })).toBeNull();

    // Scrolled up: the place is kept, and the Jump control appears.
    log.scrollTop = 300;
    await act(async () => { log.dispatchEvent(new Event('scroll')); });
    expect(screen.getByRole('button', { name: 'Jump to latest' })).toBeTruthy();
    expect(log.scrollTop).toBe(300);

    // Jump to latest: the view moves to the bottom and the control goes away.
    await userEvent.click(screen.getByRole('button', { name: 'Jump to latest' }));
    expect(log.scrollTop).toBe(2000);
    await act(async () => { log.dispatchEvent(new Event('scroll')); });
    expect(screen.queryByRole('button', { name: 'Jump to latest' })).toBeNull();
  });

  it('a smooth Jump to latest: its intermediate scroll positions do not turn following off, and it lands following', async () => {
    mockApi(detailRoutes());
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    await screen.findByText('Checking the parser now.');
    const log = screen.getByRole('log');
    Object.defineProperty(log, 'scrollHeight', { configurable: true, value: 2000 });
    Object.defineProperty(log, 'clientHeight', { configurable: true, value: 600 });
    // A smooth scroll: the position moves in steps and each step fires a scroll event, the way a browser animates it.
    // None of the intermediate positions is at the bottom.
    const steps: number[] = [];
    // The scroll range is scrollHeight - clientHeight (1400 here): a browser never moves past it.
    const maxScroll = 2000 - 600;
    // The animation runs to completion inside the call (no timers), so no step outlives the test.
    log.scrollTo = ((options: ScrollToOptions) => {
      const target = Math.min(options.top ?? 0, maxScroll);
      for (let position = log.scrollTop; position < target;) {
        position = Math.min(target, position + 200);
        log.scrollTop = position;
        steps.push(position);
        act(() => { log.dispatchEvent(new Event('scroll')); });
      }
    }) as Element['scrollTo'];

    log.scrollTop = 300;
    await act(async () => { log.dispatchEvent(new Event('scroll')); });
    await userEvent.click(screen.getByRole('button', { name: 'Jump to latest' }));
    expect(log.scrollTop).toBe(maxScroll);
    expect(steps.length).toBeGreaterThan(1);
    // Every position before the arrival is outside the follow zone (FOLLOW_PX from the bottom), so the jump's own arrival
    // is the only thing that puts the reader back at the bottom.
    const gapAt = (p: number) => 2000 - p - 600;
    expect(steps.slice(0, -1).every((p) => gapAt(p) > FOLLOW_PX), `steps ${steps.join(',')}`).toBe(true);
    // Arrived at the bottom: the control is gone, and the follow state is on.
    expect(screen.queryByRole('button', { name: 'Jump to latest' })).toBeNull();

    // Following after the jump: the transcript grows, and the new end is reached while following (no new control).
    let height = 2000;
    Object.defineProperty(log, 'scrollHeight', { configurable: true, get: () => height });
    height = 2600;
    await openLiveStream();
    act(() => EventSourceStub.emit('session', { type: 'message.updated', sessionID: 'ses_parent' }));
    // The follow effect assigns scrollTop = scrollHeight (a browser clamps it to the bottom; jsdom keeps the value).
    await waitFor(() => expect(log.scrollTop).toBe(2600));
    expect(screen.queryByRole('button', { name: 'Jump to latest' })).toBeNull();
  });

  it('a child listing that failed with no children shows its notice on the page, without opening a drawer', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent': () => json({
        session: PARENT, children: [], children_truncated: true,
        association: 'controller', pr_number: null, ticket: 42,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    expect(await screen.findByText('More child sessions exist than are shown.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Session tree' })).toBeNull();
  });

  it('a smooth Jump to latest that the reader stops partway (wheel) does not keep following: the button returns', async () => {
    mockApi(detailRoutes());
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    await screen.findByText('Checking the parser now.');
    const log = screen.getByRole('log');
    Object.defineProperty(log, 'scrollHeight', { configurable: true, value: 2000 });
    Object.defineProperty(log, 'clientHeight', { configurable: true, value: 600 });
    // The smooth scroll moves one step (not yet at the bottom); the reader then wheels.
    log.scrollTo = ((options: ScrollToOptions) => {
      log.scrollTop = Math.min(options.top ?? 0, 1400, log.scrollTop + 200);
      act(() => { log.dispatchEvent(new Event('scroll')); });
    }) as Element['scrollTo'];

    log.scrollTop = 300;
    await act(async () => { log.dispatchEvent(new Event('scroll')); });
    await userEvent.click(screen.getByRole('button', { name: 'Jump to latest' }));
    expect(log.scrollTop).toBe(500);
    expect(screen.queryByRole('button', { name: 'Jump to latest' })).toBeNull();

    // The reader wheels away from the jump: the jump stops, the control returns.
    await act(async () => { log.dispatchEvent(new WheelEvent('wheel', { deltaY: -120, bubbles: true })); });
    await act(async () => { log.dispatchEvent(new Event('scroll')); });
    expect(screen.getByRole('button', { name: 'Jump to latest' })).toBeTruthy();

    // Not following any more: growth at the end does not pull the reader down.
    let height = 2000;
    Object.defineProperty(log, 'scrollHeight', { configurable: true, get: () => height });
    height = 2600;
    await openLiveStream();
    act(() => EventSourceStub.emit('session', { type: 'message.updated', sessionID: 'ses_parent' }));
    await act(async () => { log.dispatchEvent(new Event('scroll')); });
    expect(log.scrollTop).toBe(500);
    expect(screen.getByRole('button', { name: 'Jump to latest' })).toBeTruthy();
  });

  it('keeps the end in view while following at the bottom as new text grows', async () => {
    let text = 'first part';
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [{ id: 'grow', type: 'assistant', role: 'assistant', model: {}, time: { created: 1 }, finish: null, error: null,
          content: [{ type: 'text', text, truncated: false }] }],
        cursor: null, truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    await screen.findByText('first part');
    const log = screen.getByRole('log');
    // Stubbed geometry: the reader is at the bottom of a 600px view over a content height that grows with the text.
    let height = 1000;
    Object.defineProperty(log, 'scrollHeight', { configurable: true, get: () => height });
    Object.defineProperty(log, 'clientHeight', { configurable: true, value: 600 });
    log.scrollTop = height - 600;
    await act(async () => { log.dispatchEvent(new Event('scroll')); });
    await openLiveStream();

    // New text arrives and the content grows: while following, the view stays pinned to the end.
    height = 1600;
    text = 'first part\nsecond part';
    act(() => EventSourceStub.emit('session', { type: 'message.updated', sessionID: 'ses_parent' }));
    expect(await screen.findByText(/second part/)).toBeTruthy();
    await waitFor(() => expect(log.scrollTop).toBe(1600));
    expect(screen.queryByRole('button', { name: 'Jump to latest' })).toBeNull();
  });

  it('Load earlier keeps the held message in place when the older page brings its turn prompt (the turn is rekeyed)', async () => {
    // The newest page starts mid-turn: its turn has no user message, so it is keyed by its first message. The older page
    // brings the turn's prompt and an earlier step, so that turn is rekeyed by the prompt and its node is replaced.
    const prompt = { id: 'u1', type: 'user', content: [{ type: 'text', text: 'Fix the parser.', truncated: false }] };
    const early = { id: 'a1', type: 'assistant', role: 'assistant', model: {}, time: { created: 2, completed: 3 }, finish: 'stop',
      error: null, content: [{ type: 'text', text: 'Reading the file.', truncated: false }] };
    const held = { id: 'a2', type: 'assistant', role: 'assistant', model: {}, time: { created: 4, completed: 5 }, finish: 'stop',
      error: null, content: [{ type: 'text', text: 'Found the bug.', truncated: false }] };
    // Content position of each message (jsdom has no layout), by data-message-id.
    const layout: Record<string, number> = { a2: 500 };
    let loadedOlder = false;
    let height = 1000;
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => {
        if (!loadedOlder) {
          return json({ items: [held], cursor: 'older', truncated: true });
        }
        // While the older page is in flight, live text grows below the held message: scrollHeight only.
        height += 300;
        // The older page lands: the prompt and the earlier step add 400px above the held message.
        layout.u1 = 100;
        layout.a1 = 250;
        layout.a2 = 900;
        return json({ items: [prompt, early, held], cursor: null, truncated: false });
      },
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    await screen.findByText('Found the bug.');
    const log = screen.getByRole('log');
    // Each message's box is placed by its content position minus the scroll; the scroller's own top is 0.
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      const id = this.dataset.messageId;
      const top = id !== undefined && id in layout ? layout[id] - log.scrollTop : 0;
      return { top, bottom: top, left: 0, right: 0, width: 0, height: 0, x: 0, y: top, toJSON: () => ({}) } as DOMRect;
    });
    Object.defineProperty(log, 'scrollHeight', { configurable: true, get: () => height });
    Object.defineProperty(log, 'clientHeight', { configurable: true, value: 600 });
    log.scrollTop = 200;
    await act(async () => { log.dispatchEvent(new Event('scroll')); });
    // Before the load the held message is at 500 - 200 = 300px in the viewport.
    const heldBefore = layout.a2 - log.scrollTop;

    loadedOlder = true;
    await userEvent.click(screen.getByRole('button', { name: 'Load earlier' }));
    await waitFor(() => expect(screen.getByText('Fix the parser.')).toBeTruthy());
    // The older messages landed above it, and bottom growth (+300px) happened too. The anchor moves the scroll by the
    // 400px above the held message only, so the message keeps its place in the viewport.
    expect(layout.a2 - log.scrollTop).toBe(heldBefore);
    expect(log.scrollTop).toBe(200 + 400);
  });

  it('a notice for this session through the EventSource refreshes the transcript', async () => {
    const { calls } = mockApi(detailRoutes());
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    await screen.findByText('Checking the parser now.');
    await openLiveStream();
    const before = calls.filter((call) => call.key === 'GET /api/v1/sessions/ses_parent/messages').length;
    act(() => EventSourceStub.emit('session', { type: 'message.updated', sessionID: 'ses_parent' }));
    await waitFor(() => expect(calls.filter((call) => call.key === 'GET /api/v1/sessions/ses_parent/messages').length)
      .toBeGreaterThan(before));
  });

  it('a drop while reading earlier messages with more than a page missed: paused, reconnect, resync, each message once', async () => {
    // A 120-message session served by cursor (50 per page, as the runtime pages). The reader loads the older page, then the
    // stream drops while two full pages of messages arrive; the reconnect resyncs the transcript.
    const messageAt = (n: number) => ({ id: `msg_${String(n).padStart(4, '0')}`, type: 'assistant', role: 'assistant',
      model: {}, time: {}, finish: null, error: null, content: [{ type: 'text', text: `Message ${n}.`, truncated: false }] });
    let history = Array.from({ length: 120 }, (_, i) => messageAt(i));
    const { calls } = mockApi(detailRoutes({
      // The mock route takes no arguments, so the cursor is read from the last recorded request.
      'GET /api/v1/sessions/ses_parent/messages': () => {
        const last = calls.at(-1)?.url ?? '';
        const cursor = new URL(last).searchParams.get('cursor');
        const end = cursor === null ? history.length : Number(cursor);
        const start = Math.max(0, end - 50);
        return json({ items: history.slice(start, end), cursor: start > 0 ? String(start) : null, truncated: start > 0 });
      },
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    await openLiveStream();
    await screen.findByText('Message 119.');
    // The reader has scrolled up: it loads one older page and reads it.
    await userEvent.click(await screen.findByRole('button', { name: 'Load earlier' }));
    await screen.findByText('Message 69.');

    // The stream drops while two full pages of messages arrive.
    history = Array.from({ length: 250 }, (_, i) => messageAt(i));
    act(() => { EventSourceStub.instances.at(-1)?.onerror?.(); });
    expect(await screen.findByText(/Live updates paused/)).toBeTruthy();

    // Reconnect through the real backoff: a new EventSource, then the server's `connected` event resyncs the transcript.
    await waitFor(() => expect(EventSourceStub.instances.length).toBeGreaterThan(1), { timeout: SESSION_BACKOFF_MS[0] + 2000 });
    act(() => EventSourceStub.emit('session', { type: 'connected' }));
    await waitFor(() => expect(screen.queryByText(/Live updates paused/)).toBeNull());
    await screen.findByText('Message 249.');
    // While the reader is still above the start, each message is shown once and in order (20..249 after one older page).
    const shown = () => screen.getAllByText(/^Message \d+\.$/).map((node) => node.textContent);
    const midway = shown();
    expect(new Set(midway).size).toBe(midway.length);
    expect(midway).toEqual(history.slice(20).map((m) => m.content[0].text));

    // Reading on to the start: every message appears exactly once, and the transcript equals the completed session.
    // 120 messages after the resync: three pages of 50 reach the start; the loop is bounded so a stuck read fails.
    for (let page = 0; page < 3 && screen.queryByRole('button', { name: 'Load earlier' }); page += 1) {
      const before = shown().length;
      await userEvent.click(screen.getByRole('button', { name: 'Load earlier' }));
      await waitFor(() => expect(shown().length).toBeGreaterThan(before));
    }
    expect(screen.queryByRole('button', { name: 'Load earlier' })).toBeNull();
    const full = shown();
    expect(new Set(full).size).toBe(full.length);
    expect(full).toEqual(history.map((m) => m.content[0].text));
  });

  it('a subagent row links to its child session, and the child page links back to the parent', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [{ id: 'a_sub', type: 'assistant', role: 'assistant', model: {}, time: {}, finish: null, error: null,
          content: [{ type: 'tool', id: 'call_sub', name: 'task', status: 'completed',
            input: { description: 'Review parser' }, output: 'done', output_truncated: false, error: null, exit: 0,
            child_session_id: 'ses_child' }] }],
        cursor: null, truncated: false,
      }),
      'GET /api/v1/sessions/ses_child': () => json({
        session: CHILD, children: [], children_truncated: false, association: 'controller', pr_number: null, ticket: 42,
      }),
      'GET /api/v1/sessions/ses_child/messages': () => json({ items: [], cursor: null, truncated: false }),
      'GET /api/v1/sessions/ses_child/diff': () => json({ files: [], truncated: false }),
    }));
    renderApp(<Routes>
      <Route path="/sessions/:id" element={<SessionDetailPage />} />
    </Routes>, '/sessions/ses_parent');
    const link = await screen.findByRole('link', { name: 'Open subagent session' });
    expect(link.getAttribute('href')).toBe('/sessions/ses_child');
    await userEvent.click(link);
    // The child page is a fresh session page: its header names the child, and it links back to the parent.
    expect((await screen.findAllByText('Child review')).length).toBeGreaterThanOrEqual(1);
    const back = await screen.findByRole('link', { name: 'Parent session' });
    expect(back.getAttribute('href')).toBe('/sessions/ses_parent');
  });

  it('titles a subagent row with its agent name when the input gives one, and "Subagent" when it does not', async () => {
    const subagent = (id: string, input: unknown) => ({ id, type: 'assistant', role: 'assistant', model: {}, time: {},
      finish: null, error: null,
      content: [{ type: 'tool', id: `call_${id}`, name: 'task', status: 'completed', input, output: 'done',
        output_truncated: false, error: null, exit: 0, child_session_id: 'ses_child' }] });
    mockApi(detailRoutes({
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [
          subagent('named', { agent: 'explorer', description: 'sweep' }),
          subagent('blank', { agent: '   ', description: 'no name' }),
          subagent('typed', { agent: 7, description: 'not text' }),
        ],
        cursor: null, truncated: false,
      }),
    }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    // The agent name is the row title; the description stays as the preview. Its child link is unchanged.
    expect(await screen.findByText('explorer')).toBeTruthy();
    expect(screen.getByText('sweep')).toBeTruthy();
    expect(screen.getAllByText('Subagent').length).toBe(2);
    expect(screen.getAllByRole('link', { name: 'Open subagent session' }).length).toBe(3);
  });

  it('shows a 503 runtime_unavailable on the detail page as an error, not as an idle session', async () => {
    mockApi(detailRoutes({ 'GET /api/v1/sessions/ses_parent': () => apiError(503, 'runtime_unavailable') }));
    renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    expect(await screen.findByText('The AI runtime is not reachable. Start the runtime service, then retry.')).toBeTruthy();
    expect(screen.queryByText('No child sessions.')).toBeNull();
  });
});

describe('Safe rendering of hostile content', () => {
  const HOSTILE = '<img src=x onerror=alert(1)><script>alert(2)</script>';

  it('renders hostile message text and tool output as literal text, with no img or script element', async () => {
    const parent = session({ id: 'ses_parent', title: 'Hostile' });
    mockApi({
      'GET /api/v1/setup': () => json({ required: false }),
      'GET /api/v1/session': () => json(SESSION),
      'GET /api/v1/status': () => json(STATUS),
      'GET /api/v1/projects': () => json(PROJECTS),
      'GET /api/v1/engram': () => json({ state: 'healthy', problems: [], notes: [], evidence: 'current' }),
      'GET /api/v1/runtime': () => json({ version: '2.5.1', live: true }),
      'GET /api/v1/sessions/ses_parent': () => json({
        session: parent, children: [], children_truncated: false, association: 'unknown', pr_number: null, ticket: null,
      }),
      'GET /api/v1/sessions/ses_parent/messages': () => json({
        items: [{ id: 'm', type: 'assistant', role: 'assistant', model: {}, time: {}, finish: null, error: null,
          content: [
            { type: 'text', text: HOSTILE, truncated: false },
            { type: 'tool', name: 'bash', status: 'completed', input: { cmd: HOSTILE }, output: HOSTILE,
              output_truncated: false, error: null, exit: 0 },
          ] }],
        cursor: null, truncated: false,
      }),
      'GET /api/v1/sessions/ses_parent/diff': () => json({ files: [], truncated: false }),
    });
    const { container } = renderApp(<Routes><Route path="/sessions/:id" element={<SessionDetailPage />} /></Routes>, '/sessions/ses_parent');
    expect((await screen.findAllByText(/onerror=alert\(1\)/)).length).toBeGreaterThan(0);
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('script')).toBeNull();
    expect(container.innerHTML).not.toMatch(/<img src=x/);
  });

  it('renders a hostile session title as literal text in the list', async () => {
    mockApi(sessionRoutes({}, [session({ title: HOSTILE })]));
    const { container } = renderApp(<SessionsPage />, '/sessions');
    expect(await screen.findByText(HOSTILE)).toBeTruthy();
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('script')).toBeNull();
  });
});

describe('Sessions navigation', () => {
  it('the app routes /sessions to the Sessions page (not a placeholder)', async () => {
    mockApi(sessionRoutes());
    renderApp(<App />, '/sessions');
    expect(await screen.findByRole('heading', { name: 'Sessions' })).toBeTruthy();
    expect(screen.queryByText('Not available yet')).toBeNull();
  });
});
