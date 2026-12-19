import { describe, expect, it } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { BUFFER_MAX, LogsPage, buildQuery, mergeEntries, type Entry } from './LogsPage';
import { apiError, json, mockApi, openSelect, pickOption, renderApp } from '../test/render';

const SESSION = { authenticated: true, csrf_token: 'csrf-1' };
const PROJECTS = { projects: [{ name: 'example-project', repo: 'example-owner/example-repo', state: 'RUNNING' }] };

function entry(cursor: string, message: string, overrides: Record<string, unknown> = {}) {
  return { cursor, time: 1_767_000_000_000_000, source: 'controller', priority: 3, level: 'err', message, truncated: false,
    ...overrides };
}

function logsRoutes(logs: Record<string, unknown>) {
  return {
    'GET /api/v1/setup': () => json({ required: false }),
    'GET /api/v1/session': () => json(SESSION),
    'GET /api/v1/status': () => json({
      version: '1.2.3', controller: { running: true, unit: { state: 'active' } },
      runtime: { live: true, unit: { state: 'active' } }, web: { unit: { state: 'active' } },
      drain: { requested: false }, pending: { config: false, roles: false, providers: false },
      apply: { record: null, unit: { state: 'unknown' } }, projects: {},
    }),
    'GET /api/v1/projects': () => json(PROJECTS),
    'GET /api/v1/engram': () => json({ state: 'healthy', problems: [], notes: [], evidence: 'current' }),
    'GET /api/v1/runtime': () => json({ version: '2.5.1', live: true }),
    'GET /api/v1/logs': () => json(logs),
  };
}

/** The query parameters of the last request to the logs endpoint. */
function lastLogsQuery(calls: { url: string; key: string }[]): URLSearchParams {
  const logCalls = calls.filter((call) => call.key === 'GET /api/v1/logs');
  return new URL(logCalls[logCalls.length - 1].url).searchParams;
}

describe('buildQuery', () => {
  const ALL = { sources: ['controller', 'runtime', 'web', 'engram'], project: null, severity: null, since: '', until: '' };

  it('sends no source filter when all four sources are selected', () => {
    expect(buildQuery(ALL)).toEqual({});
  });

  it('sends the selected sources comma-separated when only some are selected', () => {
    expect(buildQuery({ ...ALL, sources: ['controller', 'web'] })).toEqual({ sources: 'controller,web' });
  });

  it('sends project, severity and trimmed since/until, and omits empty values', () => {
    expect(buildQuery({ ...ALL, project: 'example-project', severity: 'err', since: ' 2026-12-19 08:00 ', until: '' }))
      .toEqual({ project: 'example-project', severity: 'err', since: '2026-12-19 08:00' });
  });
});

describe('mergeEntries', () => {
  const row = (cursor: string): Entry => ({ cursor, time: 1, source: 'controller', level: 'err', message: cursor, truncated: false });

  it('puts fresh entries first, keeps order, and drops a duplicate cursor (first occurrence wins)', () => {
    const merged = mergeEntries([row('c4'), row('c3')], [row('c2')], [row('c2'), row('c1')]);
    expect(merged.map((entry) => entry.cursor)).toEqual(['c4', 'c3', 'c2', 'c1']);
  });

  it('caps the list at the buffer limit and keeps the newest', () => {
    const older = Array.from({ length: BUFFER_MAX }, (_, i) => row(`old${i}`));
    const merged = mergeEntries([row('new')], [], older);
    expect(merged).toHaveLength(BUFFER_MAX);
    expect(merged[0].cursor).toBe('new');
  });
});

describe('Logs page', () => {
  it('disables Apply and does not send a query when no source is selected', async () => {
    const { calls } = mockApi(logsRoutes({ available: true, reason: null, items: [], older: null, newest: null, truncated: false }));
    renderApp(<LogsPage />, '/logs');
    await screen.findByText('No entries match these filters.');
    // Deselect every source by toggling each option in the open listbox; the selection ends up empty.
    const list = await openSelect(screen.getByRole('combobox', { name: 'Sources' }));
    for (const label of ['Controller', 'Runtime', 'Web', 'Engram']) {
      await userEvent.click(within(list).getByText(label));
    }
    expect(screen.getByRole('button', { name: 'Apply filters' }).hasAttribute('disabled')).toBe(true);
    expect(screen.getByText('Select at least one source to apply the filters.')).toBeTruthy();
    const before = calls.filter((call) => call.key === 'GET /api/v1/logs').length;
    await userEvent.click(screen.getByRole('button', { name: 'Apply filters' }));
    expect(calls.filter((call) => call.key === 'GET /api/v1/logs').length).toBe(before);
  });

  it('follow merges new entries ahead of the shown ones, without duplicates', async () => {
    const { calls } = mockApi(logsRoutes({
      available: true, reason: null, items: [entry('c2', 'second line'), entry('c1', 'first line')],
      older: 'c1', newest: 'c2', truncated: false,
    }));
    renderApp(<LogsPage />, '/logs');
    await screen.findByText('second line');
    await userEvent.click(screen.getByRole('checkbox', { name: 'Follow live' }));
    await waitFor(() => expect(lastLogsQuery(calls).get('after')).toBe('c2'));
    // The stub returns the same page again; nothing is duplicated.
    expect(screen.getAllByText('second line')).toHaveLength(1);
  });

  it('shows the display-limit notice when the list reaches the buffer cap', async () => {
    const many = Array.from({ length: BUFFER_MAX }, (_, i) => entry(`c${i}`, `line ${i}`));
    mockApi(logsRoutes({ available: true, reason: null, items: many, older: 'c0', newest: 'c1999', truncated: true }));
    renderApp(<LogsPage />, '/logs');
    expect(await screen.findByText(/Display limit of 2000 entries reached/)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Load older' }).hasAttribute('disabled')).toBe(true);
  });

  it('shows a non-blocking notice when a follow poll fails, and keeps the list', async () => {
    let fail = false;
    mockApi({
      ...logsRoutes({ available: true, reason: null, items: [entry('c2', 'kept line')], older: 'c2', newest: 'c2', truncated: false }),
      'GET /api/v1/logs': () => {
        if (fail) {
          return apiError(500, 'internal');
        }
        return json({ available: true, reason: null, items: [entry('c2', 'kept line')], older: 'c2', newest: 'c2', truncated: false });
      },
    });
    renderApp(<LogsPage />, '/logs');
    await screen.findByText('kept line');
    fail = true;
    await userEvent.click(screen.getByRole('checkbox', { name: 'Follow live' }));
    expect(await screen.findByText('Live follow failed. It keeps retrying every few seconds.')).toBeTruthy();
    expect(screen.getByText('kept line')).toBeTruthy();
  });

  it('apply builds the query from the filters', async () => {
    const { calls } = mockApi(logsRoutes({ available: true, reason: null, items: [], older: null, newest: null, truncated: false }));
    renderApp(<LogsPage />, '/logs');
    await screen.findByText('No entries match these filters.');
    await pickOption(screen.getByRole('combobox', { name: 'Project' }), 'example-project');
    await pickOption(screen.getByRole('combobox', { name: 'Minimum severity' }), 'Error and worse');
    await userEvent.type(screen.getByRole('textbox', { name: 'Since' }), '2026-12-19 08:00');
    await userEvent.click(screen.getByRole('button', { name: 'Apply filters' }));
    await waitFor(() => expect(lastLogsQuery(calls).get('project')).toBe('example-project'));
    const params = lastLogsQuery(calls);
    expect(params.get('severity')).toBe('err');
    expect(params.get('since')).toBe('2026-12-19 08:00');
    expect(params.has('older')).toBe(false);
    expect(params.has('after')).toBe(false);
  });

  it('load older requests the next page with the older cursor', async () => {
    const { calls } = mockApi(logsRoutes({
      available: true, reason: null, items: [entry('c2', 'newer line'), entry('c1', 'older line')],
      older: 'c1', newest: 'c2', truncated: true,
    }));
    renderApp(<LogsPage />, '/logs');
    await screen.findByText('newer line');
    await userEvent.click(screen.getByRole('button', { name: 'Load older' }));
    await waitFor(() => expect(lastLogsQuery(calls).get('older')).toBe('c1'));
    expect(lastLogsQuery(calls).has('after')).toBe(false);
  });

  it('follow live polls with after=<newest entry shown>, never with older', async () => {
    const { calls } = mockApi(logsRoutes({
      available: true, reason: null, items: [entry('c2', 'newest line')], older: 'c2', newest: 'c2', truncated: false,
    }));
    renderApp(<LogsPage />, '/logs');
    await screen.findByText('newest line');
    await userEvent.click(screen.getByRole('checkbox', { name: 'Follow live' }));
    await waitFor(() => expect(lastLogsQuery(calls).get('after')).toBe('c2'));
    expect(lastLogsQuery(calls).has('older')).toBe(false);
  });

  it('shows available:false with its reason, not as a crash', async () => {
    mockApi(logsRoutes({ available: false, reason: 'journal not readable', items: [], older: null, newest: null, truncated: false }));
    renderApp(<LogsPage />, '/logs');
    expect(await screen.findByText('Logs are unavailable: journal not readable')).toBeTruthy();
    expect(screen.queryByText('No entries match these filters.')).toBeNull();
  });

  it('renders a hostile log line as literal text, with no img or script element', async () => {
    const hostile = '<img src=x onerror=alert(1)><script>alert(2)</script>';
    mockApi(logsRoutes({
      available: true, reason: null, items: [entry('c1', hostile)], older: 'c1', newest: 'c1', truncated: false,
    }));
    const { container } = renderApp(<LogsPage />, '/logs');
    expect(await screen.findByText(hostile)).toBeTruthy();
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('script')).toBeNull();
  });
});
