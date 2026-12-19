import { describe, expect, it } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { LogsPage, buildQuery } from './LogsPage';
import { json, mockApi, pickOption, renderApp } from '../test/render';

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

describe('Logs page', () => {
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
