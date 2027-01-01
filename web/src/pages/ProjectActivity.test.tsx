// Issue #357: Overview, Projects and project detail give the same account of what a project is doing. Every scenario
// runs its steps on all three views and compares the rendered status block between them.
import type { ReactElement } from 'react';
import { describe, expect, it } from 'vitest';
import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Route, Routes } from 'react-router';
import { OverviewPage } from './OverviewPage';
import { ProjectDetailPage } from './ProjectDetailPage';
import { ProjectsPage } from './ProjectsPage';
import { apiError, json, lastQueryClient, mockApi, renderApp } from '../test/render';

const REPO = 'example-owner/example-repo';
const GITHUB = `https://github.com/${REPO}`;
const MINUTE = 60_000;

const ago = (minutes: number) => new Date(Date.now() - minutes * MINUTE).toISOString();
const ahead = (minutes: number) => new Date(Date.now() + minutes * MINUTE + 30_000).toISOString();

const renovate = { kind: 'renovate', number: 12, title: 'Update dependency vite', url: `${GITHUB}/pull/12` };
const issue = { kind: 'issue', number: 7, title: null, url: `${GITHUB}/issues/7` };

type Data = Record<string, unknown>;

function activity(code: string, overrides: Data = {}): Data {
  return { code, evidence: 'worker', work: null, since: null, until: null, reason: null, session_id: null, blockers: [],
    ...overrides };
}

function wait(code: string, overrides: Data = {}): Data {
  return { code, kind: null, number: null, title: null, url: null, since: null, until: null, reason: null, ...overrides };
}

function project(current: Data | null, overrides: Data = {}): Data {
  return { name: 'example-project', repo: REPO, enabled: true, state: 'IDLE', task: null, release: null,
    activity: current, ...overrides };
}

const VIEWS: { name: string; path: string; ui: ReactElement }[] = [
  { name: 'Overview', path: '/', ui: <OverviewPage /> },
  { name: 'Projects', path: '/projects', ui: <ProjectsPage /> },
  {
    name: 'detail', path: '/projects/example-project',
    ui: <Routes><Route path="/projects/:name" element={<ProjectDetailPage />} /></Routes>,
  },
];

function routes(current: () => Data, extra: Record<string, () => Response> = {}) {
  return {
    'GET /api/v1/session': () => json({ authenticated: true, csrf_token: 'csrf-1' }),
    'GET /api/v1/status': () => json({
      version: '1.2.3',
      controller: { running: true, health: 'healthy', unit: { state: 'active' } },
      runtime: { live: true, health: 'healthy', unit: { state: 'active' } },
      web: { unit: { state: 'active' } },
      drain: { requested: false },
      pending: {},
      apply: { record: null, unit: { state: 'inactive' } },
      projects: { 'example-project': current().state },
    }),
    'GET /api/v1/projects': () => json({ projects: [current()] }),
    'GET /api/v1/engram': () => json({ state: 'healthy', problems: [], notes: [], evidence: 'current' }),
    'GET /api/v1/runtime': () => json({ version: '2.5.1', live: true }),
    'GET /api/v1/github': () => json({ logged_in: false, token_env: false, scopes: [], required_scopes: [], missing_scopes: [], ok: false }),
    'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }),
    'GET /api/v1/projects/example-project/recovery': () => json({ project: 'example-project', pending: null, pending_problem: null, result: null }),
    'GET /api/v1/projects/example-project/backlog': () => json({ project: 'example-project', items: [] }),
    ...extra,
  };
}

const block = () => screen.getByTestId('project-activity');

type Step = { project: Data; shows: (string | RegExp)[]; hides?: (string | RegExp)[]; links?: [string, string][] };

function expectStep(step: Step, view: string) {
  const text = block().textContent ?? '';
  for (const wanted of step.shows) {
    expect(text, `${view} shows ${String(wanted)}`).toMatch(wanted);
  }
  for (const unwanted of step.hides ?? []) {
    expect(text, `${view} hides ${String(unwanted)}`).not.toMatch(unwanted);
  }
  for (const [label, href] of step.links ?? []) {
    expect(within(block()).getByRole('link', { name: label }).getAttribute('href'), `${view} links ${label}`).toBe(href);
  }
}

/** Runs the steps on every view, refetching between them, and requires the same status text on all three. */
async function onEveryView(steps: Step[]) {
  const texts: string[][] = steps.map(() => []);
  for (const view of VIEWS) {
    let current = steps[0].project;
    mockApi(routes(() => current));
    const rendered = renderApp(view.ui, view.path);
    for (const [index, step] of steps.entries()) {
      if (index > 0) {
        current = step.project;
        await act(async () => {
          await lastQueryClient()?.refetchQueries();
        });
      }
      await waitFor(() => expectStep(step, view.name));
      texts[index].push(block().textContent ?? '');
    }
    rendered.unmount();
  }
  for (const [overview, projects, detail] of texts) {
    expect(projects).toBe(overview);
    expect(detail).toBe(overview);
  }
}

const IDLE: Step = { project: project(activity('idle')), shows: ['Idle', 'There is nothing to work on.'] };

describe('project activity: Renovate', () => {
  it('names a CI hold without a checkpoint, then clears it when the hold completes', async () => {
    const hold = wait('renovate_ci_hold', { ...renovate, since: ago(12), until: ahead(4) });
    await onEveryView([
      {
        project: project(activity('renovate_ci_hold', { work: renovate, since: hold.since, until: hold.until, blockers: [hold] })),
        shows: ['Waiting for Renovate CI', 'Renovate PR #12', 'Update dependency vite', 'for 12 min', 'Held until', 'in 4 min'],
        hides: [/Issue #/, 'Idle', 'In the background', '#0'],
        links: [['Renovate PR #12', `${GITHUB}/pull/12`]],
      },
      { ...IDLE, hides: [/Renovate/, 'vite', 'Held until'] },
    ]);
  });

  it('follows a standalone Renovate PR from checks through merge and main CI to idle', async () => {
    const task = { kind: 'renovate', number: 12, url: renovate.url, phase: 'ci', pr_number: 12 };
    const step = (code: string, label: string, phase: string): Step => ({
      project: project(activity(code, { work: renovate, since: ago(3) }), { state: 'VERIFYING', task: { ...task, phase } }),
      shows: [label, 'Renovate PR #12', 'Update dependency vite'],
      hides: [/Issue/, 'Verifying'],
      links: [['Renovate PR #12', `${GITHUB}/pull/12`]],
    });
    await onEveryView([
      step('renovate_pr_checks', 'Waiting for PR checks', 'ci'),
      step('renovate_merge_blocked', 'Merge blocked', 'merge'),
      step('renovate_main_ci', 'Checking main after merge', 'postmerge'),
      { ...IDLE, hides: [/Renovate/, 'main after merge'] },
    ]);
  });

  it('names a failed release workflow, a waiting release and a held upgrade instead of idle', async () => {
    const wait = (code: string, label: string) => ({
      project: project(activity(code, { evidence: 'worker' }), { state: 'WAITING' }),
      shows: [label],
      hides: ['Idle'],
    });
    await onEveryView([
      wait('release_workflow_failed', 'Release workflow failed'),
      wait('release_waiting', 'Release waiting'),
      wait('standard_held', 'Upgrade held'),
    ]);
  });
});

describe('project activity: backlog and operational waits', () => {
  it('shows a selection without any Issue number, also in the diagnosis', async () => {
    const selecting = project(activity('selecting', { evidence: 'state' }),
      { state: 'DUE', task: { kind: 'selection', number: 0, url: null, phase: 'selection', pr_number: null } });
    await onEveryView([{ project: selecting, shows: ['Selecting work'], hides: ['#0', /Issue/, 'Due'] }]);

    mockApi(routes(() => selecting, {
      'GET /api/v1/projects/example-project/diagnostics': () => json({
        project: {}, state: 'DUE', task: { kind: 'selection', number: 0, phase: 'selection' }, execution: null,
        waiting: { task_retry: null, worker_backoff: null }, problems: [], next_step: 'Wait.', recovery_request: null,
      }),
    }));
    renderApp(VIEWS[2].ui, VIEWS[2].path);
    await userEvent.click(await screen.findByRole('button', { name: 'Diagnose' }));
    await screen.findByText('Wait.');
    expect(screen.queryByText(/#0(?!\w)/)).toBeNull();
    expect(screen.getByText('Current task').parentElement?.textContent).toBe('Current taskSelecting work');
  });

  it('never claims nothing is waiting in the diagnosis while a hold is shown', async () => {
    mockApi(routes(() => project(activity('renovate_ci_hold', { work: renovate })), {
      'GET /api/v1/projects/example-project/diagnostics': () => json({
        project: {}, state: 'IDLE', task: null, execution: null,
        waiting: { task_retry: null, worker_backoff: null }, problems: [], next_step: 'Wait.', recovery_request: null,
      }),
    }));
    renderApp(VIEWS[2].ui, VIEWS[2].path);
    await userEvent.click(await screen.findByRole('button', { name: 'Diagnose' }));
    await screen.findByText('Wait.');
    expect(screen.getByText('Waiting', { selector: 'dt' }).parentElement?.textContent).toBe('WaitingWaiting for Renovate CI');
    expect(screen.getByText('State', { selector: 'dt' }).parentElement?.textContent).toBe('StateWaiting for Renovate CI');
  });

  it('shows a blocked merge with its Issue and PR, then idle with nothing left over', async () => {
    const task = { kind: 'issue', number: 7, url: issue.url, phase: 'merge', pr_number: 12 };
    await onEveryView([
      {
        project: project(activity('task_merge_blocked', { work: issue, since: ago(75) }), { state: 'VERIFYING', task }),
        shows: ['Merge blocked', 'for 1 h 15 min', 'Issue #7', 'PR #12', 'required review or rules'],
        links: [['Issue #7', `${GITHUB}/issues/7`], ['PR #12', `${GITHUB}/pull/12`]],
      },
      { ...IDLE, hides: ['Merge blocked', /Issue #/, /PR #/] },
    ]);
  });

  it('shows a worker wait that has no task, with its next retry', async () => {
    const until = ahead(9);
    await onEveryView([{
      project: project(activity('worker_backoff', { until, reason: 'gh: connection reset',
        blockers: [wait('worker_backoff', { until, reason: 'gh: connection reset' })] })),
      shows: ['Paused after an error', 'gh: connection reset', 'Next retry', 'in 9 min'],
      hides: ['Idle', /Issue/, 'In the background'],
    }]);
  });

  it('keeps background waits apart from the active work', async () => {
    await onEveryView([{
      project: project(activity('task_implementation', {
        work: issue, session_id: 'ses_example',
        blockers: [
          wait('awaiting_input', { kind: 'issue', number: 9, reason: 'Which region should be used?' }),
          wait('github_rate_limit', { until: ahead(20), reason: 'search: rate limit' }),
        ],
      }), { state: 'RUNNING' }),
      shows: ['Implementing', 'Issue #7', 'In the background', 'Waiting for your input', 'Which region should be used?',
        'GitHub rate limit reached', 'Resumes'],
      links: [['Issue #9', `${GITHUB}/issues/9`], ['Open session', '/sessions/ses_example']],
    }]);

    mockApi(routes(() => project(activity('task_implementation', { work: issue, blockers: [wait('draining')] }))));
    renderApp(VIEWS[0].ui, VIEWS[0].path);
    const waits = await screen.findByRole('list', { name: 'In the background' });
    expect(waits.textContent).toBe('Not starting new work');
    expect(waits.textContent).not.toMatch('Implementing');
  });
});

describe('project activity: releases', () => {
  it('shows a held release with the reason and keeps the phase badge', async () => {
    const reason = 'open Issue #7; open Renovate PR #12';
    await onEveryView([{
      project: project(activity('release_held', { reason, blockers: [wait('release_held', { reason })] }),
        { release: { type: 'FEATURE', phase: 'prepare', tag: 'v1.3.0', number: 40 } }),
      shows: ['Release on hold', reason, 'Preparing release', 'v1.3.0'],
      hides: ['Idle'],
    }]);
  });

  it('links a failed qualification run', async () => {
    const url = `${GITHUB}/actions/runs/555`;
    await onEveryView([{
      project: project(activity('release_qualify_failed', { blockers: [wait('release_qualify_failed', { url })] })),
      shows: ['Release qualification failed'],
      links: [['Workflow run', url]],
    }]);
  });
});

describe('project activity: missing and unfamiliar evidence', () => {
  it('never reads unknown activity as idle, and names a code it does not know', async () => {
    await onEveryView([
      {
        project: project(activity('unknown', { evidence: 'state' })),
        shows: ['Activity unknown', 'has not reported'],
        hides: ['Idle'],
      },
      {
        project: project(activity('quantum_sync', { work: { kind: 'issue', number: 0 } })),
        shows: ['Unrecognised activity: quantum_sync'],
        hides: ['Idle', '#0', 'Activity unknown'],
      },
    ]);
  });

  it('says when a step is only the recorded one, and does not link a foreign URL', async () => {
    await onEveryView([{
      project: project(activity('task_implementation', { evidence: 'state',
        work: { ...issue, url: 'javascript:alert(1)' } }), { state: 'DUE' }),
      shows: ['Implementing', 'Issue #7', 'not confirmed by the running worker'],
    }]);
    expect(document.querySelectorAll('a[href^="javascript:"]')).toHaveLength(0);
  });

  it.each(VIEWS)('$name shows no retained activity after a failed refetch', async (view) => {
    let fail = false;
    mockApi({
      ...routes(() => project(activity('task_implementation', { work: issue }))),
      'GET /api/v1/projects': () => (fail ? apiError(500, 'internal')
        : json({ projects: [project(activity('task_implementation', { work: issue }))] })),
    });
    renderApp(view.ui, view.path);
    await screen.findByText('Implementing');
    fail = true;
    await act(async () => {
      await lastQueryClient()?.refetchQueries({ queryKey: ['projects'] });
    });
    expect((await screen.findAllByRole('button', { name: /retry/i })).length).toBeGreaterThan(0);
    expect(screen.queryByText('Implementing')).toBeNull();
    expect(screen.queryByText('Issue #7')).toBeNull();
  }, 15000);
});
