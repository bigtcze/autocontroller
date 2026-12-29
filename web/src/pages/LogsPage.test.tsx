import { describe, expect, it, vi } from 'vitest';
import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { BUFFER_MAX, FOLLOW_MS, LogsPage, buildQuery, mergeEntries, parseLogTime, type Entry } from './LogsPage';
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
      version: '1.2.3', controller: { running: true, health: 'healthy', unit: { state: 'active' } },
      runtime: { live: true, health: 'healthy', unit: { state: 'active' } }, web: { unit: { state: 'active' } },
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

  it('sends project, severity and since as epoch seconds (local time), and omits empty values', () => {
    const since = Math.floor(new Date('2026-12-19T08:00').getTime() / 1000);
    expect(buildQuery({ ...ALL, project: 'example-project', severity: 'err', since: ' 2026-12-19 08:00 ', until: '' }))
      .toEqual({ project: 'example-project', severity: 'err', since });
  });

  it('refuses a time that is not in the accepted form, so Apply shows the hint instead of sending it', () => {
    expect(buildQuery({ ...ALL, since: '2 hours ago' })).toBeNull();
    expect(buildQuery({ ...ALL, until: '2026-13-40 99:99' })).toBeNull();
  });
});

describe('parseLogTime', () => {
  it('reads the accepted form as local epoch seconds and rejects everything else', () => {
    expect(parseLogTime('2026-12-19 08:00')).toBe(Math.floor(new Date('2026-12-19T08:00').getTime() / 1000));
    expect(parseLogTime('2026-12-19T08:00:30')).toBe(Math.floor(new Date('2026-12-19T08:00:30').getTime() / 1000));
    expect(parseLogTime('2 hours ago')).toBeNull();
    expect(parseLogTime('--output=cat')).toBeNull();
    // Impossible parts roll over in Date; they are refused rather than sent as another time.
    expect(parseLogTime('2026-02-31 08:00')).toBeNull();
    expect(parseLogTime('2026-12-19 24:00')).toBeNull();
    expect(parseLogTime('2026-12-19 08:60')).toBeNull();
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

  it('follow moves its cursor to the response newest even when a poll returns no items (K2)', async () => {
    // The walk examined rows that matched nothing: items are empty, but `newest` moved. The next poll must use it;
    // before the fix the cursor stayed on the newest shown item, so the same window was re-read forever.
    let served = 0;
    const { calls } = mockApi({
      ...logsRoutes({ available: true, reason: null, items: [entry('c2', 'shown line')], older: 'c2', newest: 'c2', truncated: false }),
      'GET /api/v1/logs': () => {
        served += 1;
        if (served === 1) {
          return json({ available: true, reason: null, items: [entry('c2', 'shown line')], older: 'c2', newest: 'c2', truncated: false });
        }
        return json({ available: true, reason: null, items: [], older: 'c3', newest: 'c9', truncated: served === 2 });
      },
    });
    renderApp(<LogsPage />, '/logs');
    await screen.findByText('shown line');
    await userEvent.click(screen.getByRole('checkbox', { name: 'Follow live' }));
    await waitFor(() => expect(lastLogsQuery(calls).get('after')).toBe('c9'));
    expect(screen.getAllByText('shown line')).toHaveLength(1);
  });

  it('follow polls at its interval, not nonstop, when every response moves newest (B1)', async () => {
    // Every response moves `newest`. Before the fix the cursor was in the query key, so each new cursor fetched at once
    // and the interval never applied. Fake timers: the test advances the clock, nothing waits in real time.
    let served = 0;
    const { calls } = mockApi({
      ...logsRoutes({ available: true, reason: null, items: [entry('c2', 'shown line')], older: 'c2', newest: 'c2', truncated: false }),
      'GET /api/v1/logs': () => {
        served += 1;
        if (served === 1) {
          return json({ available: true, reason: null, items: [entry('c2', 'shown line')], older: 'c2', newest: 'c2', truncated: false });
        }
        return json({ available: true, reason: null, items: [], older: 'c2', newest: `c${100 + served}`, truncated: false });
      },
    });
    renderApp(<LogsPage />, '/logs');
    // Real timers until the page has its first response; the fake clock starts only for the follow interval.
    await screen.findByText('shown line');
    const logCalls = () => calls.filter((call) => call.key === 'GET /api/v1/logs');
    const before = logCalls().length;
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] });
    try {
      await act(async () => {
        screen.getByRole('checkbox', { name: 'Follow live' }).click();
        await Promise.resolve();
      });
      const started = logCalls().length - before;
      // Half an interval later: no burst from the cursor moving.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(FOLLOW_MS / 2);
      });
      expect(logCalls().length - before - started).toBe(0);
      // One interval after the start: at most one follow request, never a run of them.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(FOLLOW_MS / 2);
      });
      expect(logCalls().length - before - started).toBeLessThanOrEqual(1);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(FOLLOW_MS * 2);
      });
      // Three more intervals: about one request each, not a burst. The cursor moved, so `after` advanced.
      expect(logCalls().length - before - started).toBeLessThanOrEqual(4);
      const afters = logCalls().map((call) => new URL(call.url).searchParams.get('after'));
      expect(afters.at(-1)).not.toBe(afters[0]);
    } finally {
      vi.useRealTimers();
    }
  });

  it('apply with follow on sends no cursorless follow walk and shows no new entries badge (N1)', async () => {
    // Before the fix, Follow fetched at once with no `after` after Apply (the cursor was empty while the new page
    // loaded): a full newest-first walk, merged as "new entries". Only the page request may run without `after`.
    let filtered = false;
    const { calls } = mockApi({
      ...logsRoutes({ available: true, reason: null, items: [], older: null, newest: null, truncated: false }),
      // A real tail after `b1` returns nothing new, so a follow request with `after` gets no rows.
      'GET /api/v1/logs': () => {
        const after = new URL(calls[calls.length - 1].url).searchParams.get('after');
        if (filtered && after === null) {
          return json({ available: true, reason: null, items: [entry('b1', 'filtered line B')], older: 'b1', newest: 'b1', truncated: false });
        }
        if (filtered) {
          return json({ available: true, reason: null, items: [], older: null, newest: 'b1', truncated: false });
        }
        return json({ available: true, reason: null, items: [entry('a2', 'first line A')], older: 'a2', newest: 'a2', truncated: false });
      },
    });
    renderApp(<LogsPage />, '/logs');
    await screen.findByText('first line A');
    await userEvent.click(screen.getByRole('checkbox', { name: 'Follow live' }));
    await waitFor(() => expect(lastLogsQuery(calls).get('after')).toBe('a2'));
    const logCalls = () => calls.filter((call) => call.key === 'GET /api/v1/logs');
    const withoutAfter = () => logCalls().filter((call) => !new URL(call.url).searchParams.has('after')).length;
    const before = withoutAfter();
    filtered = true;
    await pickOption(screen.getByRole('combobox', { name: 'Minimum severity' }), 'Error and worse');
    await userEvent.click(screen.getByRole('button', { name: 'Apply filters' }));
    await screen.findByText('filtered line B');
    expect(withoutAfter() - before).toBe(1);
    // The badge is "N new entries"; the follow hint also contains the words, so match the badge exactly.
    expect(screen.queryByText(/^\d+ new entries$/)).toBeNull();
  });

  it('a follow response still pending across Apply does not add rows or move the cursor (N1 optional)', async () => {
    // The first follow poll (after=a2) is held open. Apply changes the filter; the held response is released after.
    let served = 0;
    let releaseStale: (response: Response) => void = () => {};
    const { calls } = mockApi({
      ...logsRoutes({ available: true, reason: null, items: [], older: null, newest: null, truncated: false }),
      'GET /api/v1/logs': () => {
        served += 1;
        if (served === 1) {
          return json({ available: true, reason: null, items: [entry('a2', 'first line A')], older: 'a2', newest: 'a2', truncated: false });
        }
        if (served === 2) {
          return new Promise<Response>((resolve) => {
            releaseStale = resolve;
          });
        }
        const filtered = new URL(calls[calls.length - 1].url).searchParams.get('after') === null;
        return json(filtered
          ? { available: true, reason: null, items: [entry('b1', 'filtered line B')], older: 'b1', newest: 'b1', truncated: false }
          : { available: true, reason: null, items: [], older: null, newest: 'b1', truncated: false });
      },
    });
    renderApp(<LogsPage />, '/logs');
    await screen.findByText('first line A');
    await userEvent.click(screen.getByRole('checkbox', { name: 'Follow live' }));
    await waitFor(() => expect(served).toBe(2));
    await pickOption(screen.getByRole('combobox', { name: 'Minimum severity' }), 'Error and worse');
    await userEvent.click(screen.getByRole('button', { name: 'Apply filters' }));
    await screen.findByText('filtered line B');
    await act(async () => {
      releaseStale(json({ available: true, reason: null, items: [entry('x1', 'stale line')], older: 'x1', newest: 'x9', truncated: false }));
    });
    expect(screen.queryByText('stale line')).toBeNull();
    expect(screen.queryByText(/^\d+ new entries$/)).toBeNull();
  });

  it('Clear keeps Follow live working: the new row appears and the next after moves (B1)', async () => {
    // Before the fix, Clear gave the cleared filter a new object, so the follow filter check dropped every response
    // and the cursor never moved.
    const { calls } = mockApi({
      ...logsRoutes({ available: true, reason: null, items: [entry('a2', 'first line A')], older: 'a2', newest: 'a2', truncated: false }),
      'GET /api/v1/logs': () => {
        const after = new URL(calls[calls.length - 1].url).searchParams.get('after');
        if (after === 'a2') {
          return json({ available: true, reason: null, items: [entry('a3', 'cleared follow line')], older: 'a3', newest: 'a3', truncated: false });
        }
        if (after === 'a3') {
          return json({ available: true, reason: null, items: [], older: null, newest: 'a3', truncated: false });
        }
        return json({ available: true, reason: null, items: [entry('a2', 'first line A')], older: 'a2', newest: 'a2', truncated: false });
      },
    });
    renderApp(<LogsPage />, '/logs');
    await screen.findByText('first line A');
    await userEvent.click(screen.getByRole('button', { name: 'Clear filters' }));
    // Fake clock from the moment Follow starts: the polls are driven by advancing it, not by real waiting.
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] });
    try {
      await act(async () => {
        screen.getByRole('checkbox', { name: 'Follow live' }).click();
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(screen.getByText('cleared follow line')).toBeTruthy();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(FOLLOW_MS);
      });
      expect(lastLogsQuery(calls).get('after')).toBe('a3');
    } finally {
      vi.useRealTimers();
    }
  });

  it('empty first page with newest: follow starts from it and a matching row appears (NB1)', async () => {
    // A filter with no matches still examined rows: its `newest` is the follow start. Before the fix Follow stayed idle.
    const { calls } = mockApi({
      ...logsRoutes({ available: true, reason: null, items: [], older: null, newest: 'x9', truncated: false }),
      'GET /api/v1/logs': () => {
        const after = new URL(calls[calls.length - 1].url).searchParams.get('after');
        if (after === 'x9') {
          return json({ available: true, reason: null, items: [entry('x10', 'later error line')], older: 'x10', newest: 'x10', truncated: false });
        }
        return json({ available: true, reason: null, items: [], older: null, newest: 'x9', truncated: false });
      },
    });
    renderApp(<LogsPage />, '/logs');
    await screen.findByText('No entries match these filters.');
    await userEvent.click(screen.getByRole('checkbox', { name: 'Follow live' }));
    await waitFor(() => expect(lastLogsQuery(calls).get('after')).toBe('x9'));
    expect(await screen.findByText('later error line')).toBeTruthy();
  });

  it('shows the display-limit notice when the list reaches the buffer cap', async () => {
    // A small injected cap: the real 2,000 rows made this test slow on hosted runners. The cap logic is the same.
    const cap = 3;
    const many = Array.from({ length: cap }, (_, i) => entry(`c${i}`, `line ${i}`));
    mockApi(logsRoutes({ available: true, reason: null, items: many, older: 'c0', newest: 'c2', truncated: true }));
    renderApp(<LogsPage bufferMax={cap} />, '/logs');
    expect(await screen.findByText(new RegExp(`Display limit of ${cap} entries reached`))).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Load older' }).hasAttribute('disabled')).toBe(true);
  });

  it('typing in a filter does not re-render the log rows (one toLocaleString per row)', async () => {
    // Each rendered row formats its time once. A keystroke in the Since field must not format any row again.
    mockApi(logsRoutes({
      available: true, reason: null, items: [entry('c3', 'line 3'), entry('c2', 'line 2'), entry('c1', 'line 1')],
      older: 'c1', newest: 'c3', truncated: false,
    }));
    const spy = vi.spyOn(Date.prototype, 'toLocaleString');
    try {
      renderApp(<LogsPage />, '/logs');
      await screen.findByText('line 1');
      expect(spy).toHaveBeenCalled();
      spy.mockClear();
      await userEvent.type(screen.getByRole('textbox', { name: 'Since' }), '2026-12-19 08:00');
      expect(spy).not.toHaveBeenCalled();
    } finally {
      spy.mockRestore();
    }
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
    expect(params.get('since')).toBe(String(Math.floor(new Date('2026-12-19T08:00').getTime() / 1000)));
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
