import { describe, expect, it } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import { App } from '../App';
import { json, lastQueryClient, mockApi, renderApp } from '../test/render';

const SIGNED_IN = {
  'GET /api/v1/setup': () => json({ required: false }),
  'GET /api/v1/session': () => json({ authenticated: true, csrf_token: 'csrf-1' }),
  'GET /api/v1/runtime': () => json({ version: '2.5.1', live: true }),
  'GET /api/v1/providers': () => json({ providers: [] }),
  'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }),
  'GET /api/v1/roles': () => json({ roles: {} }),
  'GET /api/v1/engram': () => json({ state: 'healthy', problems: [], notes: [], evidence: 'current' }),
};

const MINUTE = 60_000;
const ago = (minutes: number) => new Date(Date.now() - minutes * MINUTE).toISOString();
const REPO = 'example-owner/autocontroller';
const GITHUB = `https://github.com/${REPO}`;

type Data = Record<string, unknown>;

function activity(code: string, overrides: Data = {}): Data {
  return { code, evidence: 'worker', work: null, since: null, until: null, reason: null, session_id: null, blockers: [],
    ...overrides };
}

function project(name: string, state: string, current: Data | null, overrides: Data = {}): Data {
  return { name, repo: `example-owner/${name}`, enabled: true, state, task: null, release: null, activity: current,
    ...overrides };
}

function status(projects: Data[], overrides: Data = {}): Data {
  return {
    version: '2.0.0',
    controller: { running: true, health: 'healthy', unit: { state: 'active' } },
    runtime: { live: true, health: 'healthy', unit: { state: 'active' } },
    web: { unit: { state: 'active' } },
    drain: { requested: false },
    pending: {},
    apply: { record: null, unit: { state: 'inactive' } },
    projects: Object.fromEntries(projects.map((item) => [item.name, item.state])),
    ...overrides,
  };
}

/** The four-project scenario from the Issue: AutoController implements #286, Tendo waits for release approval. */
const FOUR = [
  project('autocontroller', 'RUNNING', activity('task_implementation', {
    work: { kind: 'issue', number: 286, title: 'Redesign Overview', url: `${GITHUB}/issues/286` },
    since: ago(38), session_id: 'ses_example',
    blockers: [{ code: 'awaiting_input', kind: 'issue', number: 291, title: null, url: `${GITHUB}/issues/291`,
      reason: 'Which region should the export use?', since: ago(600) }],
  }), { task: { kind: 'issue', number: 286, phase: 'code', pr_number: null } }),
  project('tendo', 'WAITING', activity('release_approval', {
    reason: 'Release v1.3.0 waits for the owner', since: ago(90),
    work: { kind: 'issue', number: 40, title: null, url: `${GITHUB}/issues/40` },
    blockers: [{ code: 'release_approval', kind: 'issue', number: 40, title: null, url: `${GITHUB}/issues/40`,
      reason: 'Release v1.3.0 waits for the owner', since: ago(90) }],
  }), { release: { type: 'FEATURE', phase: 'approval', tag: 'v1.3.0', number: 40 } }),
  project('docs-site', 'IDLE', activity('idle')),
  project('legacy-importer', 'DISABLED', null, { enabled: false }),
];

describe('Overview: four-project scenario (#294)', () => {
  it('shows current work, then the needs-approval row with its review link, then other projects compactly', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status(FOUR)),
      'GET /api/v1/projects': () => json({ projects: FOUR }),
    });
    renderApp(<App />, '/');

    const attention = await screen.findByRole('region', { name: 'Needs attention' });
    const current = screen.getByRole('region', { name: 'Current work' });
    const others = screen.getByRole('region', { name: 'Other projects' });

    // The approval is first and names its review link; the project's release badge is shown once.
    expect(within(attention).getByRole('link', { name: 'tendo' }).getAttribute('href')).toBe('/projects/tendo');
    expect(within(attention).getByRole('link', { name: 'Review approval' }).getAttribute('href')).toBe('/releases');
    expect(within(attention).getByText('v1.3.0')).toBeTruthy();
    expect(within(attention).getByRole('link', { name: 'Issue #40' })).toBeTruthy();

    // AutoController is working on #286 and links to its session.
    expect(within(current).getByRole('link', { name: 'autocontroller' })).toBeTruthy();
    expect(within(current).getByRole('link', { name: 'Issue #286' }).getAttribute('href')).toBe(`${GITHUB}/issues/286`);
    expect(within(current).getByRole('link', { name: 'Open session' }).getAttribute('href')).toBe('/sessions/ses_example');
    // The question that needs an answer is an attention row of its own, not part of the current work.
    expect(within(attention).getByText('Which region should the export use?')).toBeTruthy();
    expect(within(attention).getByRole('link', { name: 'Issue #291' }).getAttribute('href')).toBe(`${GITHUB}/issues/291`);

    // Idle and disabled are one compact line each, without a repo line.
    expect(within(others).getByRole('link', { name: 'docs-site' })).toBeTruthy();
    expect(within(others).getByRole('link', { name: 'legacy-importer' })).toBeTruthy();
    expect(within(others).queryByText('example-owner/docs-site')).toBeNull();
    expect(screen.queryByText('example-owner/autocontroller')).toBeNull();
    expect(screen.queryByText(/example-owner\//)).toBeNull();
  });

  it('keeps the Tendo approval and the AutoController wait in the order the page promises', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status(FOUR)),
      'GET /api/v1/projects': () => json({ projects: FOUR }),
    });
    renderApp(<App />, '/');
    const attention = await screen.findByRole('region', { name: 'Needs attention' });
    // Both rows need a person (rank 0). Project order is kept within that rank, so autocontroller's question comes
    // before tendo's approval, which is the project order of the scenario.
    const names = within(attention).getAllByRole('link').map((link) => link.textContent);
    expect(names.indexOf('autocontroller')).toBeLessThan(names.indexOf('tendo'));
  });
});

describe('Overview: attention, all idle, degraded, first run and errors (#294)', () => {
  it('says plainly that nothing works right now when every project is idle', async () => {
    const idle = [
      project('docs-site', 'IDLE', activity('idle')),
      project('api', 'IDLE', activity('idle')),
    ];
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status(idle)),
      'GET /api/v1/projects': () => json({ projects: idle }),
    });
    renderApp(<App />, '/');
    const current = await screen.findByRole('region', { name: 'Current work' });
    expect(within(current).getByText('No project is working right now.')).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'Needs attention' })).toBeNull();
    expect(within(screen.getByRole('region', { name: 'Other projects' })).getAllByRole('link')).toHaveLength(2);
  });

  it('does not claim nothing works when a project needs attention', async () => {
    const recovering = [project('mobile-app', 'RECOVERING', activity('task_repair', { work: { kind: 'issue', number: 40 } }))];
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status(recovering)),
      'GET /api/v1/projects': () => json({ projects: recovering }),
    });
    renderApp(<App />, '/');
    const attention = await screen.findByRole('region', { name: 'Needs attention' });
    expect(within(attention).getByRole('link', { name: 'mobile-app' })).toBeTruthy();
    const current = screen.getByRole('region', { name: 'Current work' });
    expect(within(current).getByText('No other project is working right now. The items above need attention.')).toBeTruthy();
  });

  it('shows a recovery state beside its repair, with the detail and next retry (#294 review)', async () => {
    const later = new Date(Date.now() + 60 * MINUTE).toISOString();
    const recovering = [
      project('mobile-app', `RECOVERING until ${later} (GitHub search failed)`, activity('task_repair', {
        work: { kind: 'issue', number: 41 }, since: ago(12),
      })),
      project('ledger', `RECOVERY_FAILED until ${later} (worker backoff)`, activity('task_repair', {
        work: { kind: 'issue', number: 42 }, since: ago(5),
      })),
    ];
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status(recovering)),
      'GET /api/v1/projects': () => json({ projects: recovering }),
    });
    renderApp(<App />, '/');
    const attention = await screen.findByRole('region', { name: 'Needs attention' });
    expect(within(attention).getByText('Recovering')).toBeTruthy();
    expect(within(attention).getAllByText('Repairing')).toHaveLength(2);
    expect(within(attention).getByText(/GitHub search failed/)).toBeTruthy();
    expect(within(attention).getByText('Recovery failed')).toBeTruthy();
    expect(within(attention).getByText(/worker backoff/)).toBeTruthy();
  });

  it('keeps a disabled project\'s state when it also reports an activity (#294 review)', async () => {
    const list = [project('legacy-importer', 'DISABLED', activity('idle'), { enabled: false })];
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(status(list)), 'GET /api/v1/projects': () => json({ projects: list }) });
    renderApp(<App />, '/');
    const others = await screen.findByRole('region', { name: 'Other projects' });
    expect(within(others).getByText('Disabled')).toBeTruthy();
    expect(within(others).getByText('Idle')).toBeTruthy();
  });

  it('keeps a real wait or an unrecognised activity under other projects when an attention wait is shown (#294 review)', async () => {
    const rateLimit = { code: 'github_rate_limit', reason: 'search: rate limit', until: null, kind: null, number: null,
      title: null, url: null, since: null };
    const list = [
      project('ops', 'RUNNING', activity('backlog_unchanged', { blockers: [rateLimit] })),
      project('ledger', 'RUNNING', activity('mystery_step', { blockers: [rateLimit] })),
      project('docs', 'IDLE', activity('idle', { blockers: [rateLimit] })),
    ];
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(status(list)), 'GET /api/v1/projects': () => json({ projects: list }) });
    renderApp(<App />, '/');
    const others = await screen.findByRole('region', { name: 'Other projects' });
    expect(within(others).getByRole('link', { name: 'ops' })).toBeTruthy();
    expect(within(others).getByText('Watching the backlog')).toBeTruthy();
    expect(within(others).getByRole('link', { name: 'ledger' })).toBeTruthy();
    expect(within(others).getByText('Unrecognised activity: mystery_step')).toBeTruthy();
    // An idle primary that the state adds nothing to is left out: its attention wait is the project's row.
    expect(within(others).queryByRole('link', { name: 'docs' })).toBeNull();
    const attention = screen.getByRole('region', { name: 'Needs attention' });
    expect(within(attention).getAllByText('GitHub rate limit reached')).toHaveLength(3);
  });

  it('says no project is working when the only attention item is a release approval and the rest is idle (#294 review)', async () => {
    const list = [
      project('tendo', 'WAITING', activity('release_approval', {
        reason: 'Release v1.3.0 waits for the owner', since: ago(90),
        work: { kind: 'issue', number: 40, title: null, url: `${GITHUB}/issues/40` },
        blockers: [{ code: 'release_approval', kind: 'issue', number: 40, title: null, url: `${GITHUB}/issues/40`,
          reason: 'Release v1.3.0 waits for the owner', since: ago(90) }],
      })),
      project('docs-site', 'IDLE', activity('idle')),
    ];
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(status(list)), 'GET /api/v1/projects': () => json({ projects: list }) });
    renderApp(<App />, '/');
    const attention = await screen.findByRole('region', { name: 'Needs attention' });
    expect(within(attention).getByRole('link', { name: 'tendo' })).toBeTruthy();
    const current = screen.getByRole('region', { name: 'Current work' });
    expect(within(current).getByText('No project is working right now.')).toBeTruthy();
    expect(screen.queryByText(/No other project/)).toBeNull();
  });

  it('shows a disabled project\'s owned task on its compact line when it has no activity (#294 review)', async () => {
    const list = [project('legacy-importer', 'DISABLED', null, {
      enabled: false, task: { kind: 'issue', number: 12, phase: 'code', pr_number: null },
    })];
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(status(list)), 'GET /api/v1/projects': () => json({ projects: list }) });
    renderApp(<App />, '/');
    const others = await screen.findByRole('region', { name: 'Other projects' });
    expect(within(others).getByRole('link', { name: 'Issue #12' }).getAttribute('href'))
      .toBe(`https://github.com/example-owner/legacy-importer/issues/12`);
    expect(within(others).getByText('Implementing')).toBeTruthy();
    expect(within(others).getByText('Disabled')).toBeTruthy();
  });

  it('shows a quiet background wait as one label line that links to the project (#294 review)', async () => {
    const quiet = { code: 'backlog_unchanged', reason: null, until: null, kind: null, number: null, title: null, url: null,
      since: null };
    const list = [project('billing', 'RUNNING', activity('task_implementation', {
      work: { kind: 'issue', number: 7 }, since: ago(5), blockers: [quiet],
    }))];
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(status(list)), 'GET /api/v1/projects': () => json({ projects: list }) });
    renderApp(<App />, '/');
    const current = await screen.findByRole('region', { name: 'Current work' });
    const line = within(current).getByRole('link', { name: 'In the background: Watching the backlog' });
    expect(line.getAttribute('href')).toBe('/projects/billing');
    // Quiet waits are not listed as their own rows, and do not read as an attention item.
    expect(screen.queryByRole('region', { name: 'Needs attention' })).toBeNull();
  });

  it('lists a project\'s background attention wait as its own row and never as idle', async () => {
    const list = [project('billing', 'RUNNING', activity('task_implementation', {
      work: { kind: 'issue', number: 7 },
      blockers: [{ code: 'github_rate_limit', reason: 'search: rate limit', until: null, kind: null, number: null, title: null, url: null,
        since: null }],
    }))];
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(status(list)), 'GET /api/v1/projects': () => json({ projects: list }) });
    renderApp(<App />, '/');
    const attention = await screen.findByRole('region', { name: 'Needs attention' });
    expect(within(attention).getByText('GitHub rate limit reached')).toBeTruthy();
    expect(within(screen.getByRole('region', { name: 'Current work' })).getByText('Implementing')).toBeTruthy();
  });

  it('shows no Needs attention and no degraded alert for healthy services', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status(FOUR)),
      'GET /api/v1/projects': () => json({ projects: FOUR }),
    });
    renderApp(<App />, '/');
    await screen.findByRole('region', { name: 'Current work' });
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('names a degraded service with its state and links to Troubleshooting and logs', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status(FOUR, {
        runtime: { live: false, health: 'unhealthy', unit: { state: 'active' } },
      })),
      'GET /api/v1/projects': () => json({ projects: FOUR }),
    });
    renderApp(<App />, '/');
    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText('Runtime: Unhealthy')).toBeTruthy();
    expect(within(alert).getByRole('link', { name: 'Open Troubleshooting' }).getAttribute('href')).toBe('/troubleshooting');
    expect(within(alert).getByRole('link', { name: 'Open logs' }).getAttribute('href')).toBe('/logs');
  });

  it('shows Engram problem texts in the degraded alert', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status(FOUR)),
      'GET /api/v1/projects': () => json({ projects: FOUR }),
      'GET /api/v1/engram': () => json({ state: 'unhealthy', problems: ['Engram database is unreadable.'], notes: [], evidence: 'current' }),
    });
    renderApp(<App />, '/');
    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText('Engram database is unreadable.')).toBeTruthy();
  });

  it('does not show a red alert for a service still starting after an Apply restart (#288)', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status(FOUR, {
        apply: { record: { status: 'applied', message: 'Applied 1 change.', at: 't2' }, unit: { state: 'inactive' }, wait: 'pending' },
      })),
      'GET /api/v1/projects': () => json({ projects: FOUR }),
      'GET /api/v1/engram': () => json({ state: 'starting', problems: ['Engram is starting'], notes: [], evidence: 'current' }),
    });
    renderApp(<App />, '/');
    expect(await screen.findByText(/Engram memory is starting after Apply/)).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.queryByText('Engram is starting')).toBeNull();
  });

  it('does not call an inactive controller degraded on a fresh install with no projects (#294 review)', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status([], { controller: { running: false, health: 'unknown', unit: { state: 'inactive' } } })),
      'GET /api/v1/projects': () => json({ projects: [] }),
    });
    renderApp(<App />, '/');
    await screen.findByRole('link', { name: 'Finish setup' });
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.queryByText('Services need attention')).toBeNull();
  });

  it('does not flash a degraded alert for an inactive controller while projects are still loading (#294 review)', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status([], { controller: { running: false, health: 'unknown', unit: { state: 'inactive' } } })),
      'GET /api/v1/projects': () => new Promise(() => {}),
    });
    renderApp(<App />, '/');
    await screen.findByRole('heading', { name: 'Overview' });
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.queryByText('Services need attention')).toBeNull();
  });

  it('calls an inactive controller degraded when projects are configured, as work is stopped (#294 review)', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status(FOUR, { controller: { running: false, health: 'unknown', unit: { state: 'inactive' } } })),
      'GET /api/v1/projects': () => json({ projects: FOUR }),
    });
    renderApp(<App />, '/');
    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText('Controller: Inactive')).toBeTruthy();
  });

  it('calls an inactive controller degraded when the projects read failed (#294 review)', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status([], { controller: { running: false, health: 'unknown', unit: { state: 'inactive' } } })),
      'GET /api/v1/projects': () => json({ error: 'internal', detail: '' }, 500),
    });
    renderApp(<App />, '/');
    // The errored projects read settles after the default wait. Wait for the line itself, then check it sits in an alert.
    const line = await screen.findByText('Controller: Inactive', {}, { timeout: 10000 });
    expect(line.closest('[role="alert"]')).not.toBeNull();
    expect(line.closest('[role="alert"]')?.textContent).toContain('Services need attention');
  }, 20000);

  it('calls a failed controller unit degraded on a fresh install (#294 review)', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status([], { controller: { running: false, health: 'unknown', unit: { state: 'failed' } } })),
      'GET /api/v1/projects': () => json({ projects: [] }),
    });
    renderApp(<App />, '/');
    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText('Controller: Failed')).toBeTruthy();
  });

  it('does not list a cleanly stopped Engram, but lists a stopped Engram with a problem (#294 review)', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status(FOUR)),
      'GET /api/v1/projects': () => json({ projects: FOUR }),
      'GET /api/v1/engram': () => json({ state: 'stopped', problems: [], notes: [], evidence: 'current' }),
    });
    renderApp(<App />, '/');
    await screen.findByRole('region', { name: 'Needs attention' });
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('lists a stopped Engram that has a problem as degraded (#294 review)', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status(FOUR)),
      'GET /api/v1/projects': () => json({ projects: FOUR }),
      'GET /api/v1/engram': () => json({ state: 'stopped', problems: ['Engram socket is missing.'], notes: [], evidence: 'current' }),
    });
    renderApp(<App />, '/');
    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText('Engram memory: Stopped')).toBeTruthy();
  });

  it('does not flag the real fresh-install Engram payload (unknown with no record) on a first run (#294 review)', async () => {
    const fresh = { state: 'unknown', phase: null, problems: ['no readable Engram health record (state/memory/health.json)'],
      notes: [], evidence: 'unknown', cause: null, next_step: null };
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status([], { controller: { running: false, health: 'unknown', unit: { state: 'inactive' } } })),
      'GET /api/v1/projects': () => json({ projects: [] }),
      'GET /api/v1/engram': () => json(fresh),
    });
    renderApp(<App />, '/');
    await screen.findByRole('link', { name: 'Finish setup' });
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('lists an unknown Engram on a first run when the controller is running (#294 review)', async () => {
    const fresh = { state: 'unknown', phase: null, problems: ['unrecognized Engram phase \'x\''], notes: [], evidence: 'current', cause: null, next_step: null };
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status([])),
      'GET /api/v1/projects': () => json({ projects: [] }),
      'GET /api/v1/engram': () => json(fresh),
    });
    renderApp(<App />, '/');
    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText('Engram memory: Unknown')).toBeTruthy();
  });

  it('does not list an expected stop during an Apply restart whose controller is stopped and runtime healthy (#294 review)', async () => {
    const restarting = status(FOUR, {
      controller: { running: false, health: 'unknown', unit: { state: 'inactive' } },
      apply: { record: { status: 'applying', message: 'Applying.', at: 't1' }, unit: { state: 'activating' }, wait: 'pending' },
    });
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(restarting), 'GET /api/v1/projects': () => json({ projects: FOUR }) });
    renderApp(<App />, '/');
    await screen.findByRole('region', { name: 'Needs attention' });
    expect(screen.queryByText('Controller: Inactive')).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('does not list a stopped controller and runtime during a restart within its wait (#294 review)', async () => {
    const restarting = status(FOUR, {
      controller: { running: false, health: 'unknown', unit: { state: 'inactive' } },
      runtime: { live: false, health: 'unknown', unit: { state: 'inactive' } },
      apply: { record: { status: 'applying', message: 'Applying.', at: 't1' }, unit: { state: 'activating' }, wait: 'pending' },
    });
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(restarting), 'GET /api/v1/projects': () => json({ projects: FOUR }) });
    renderApp(<App />, '/');
    await screen.findByRole('region', { name: 'Needs attention' });
    expect(screen.queryByText('Controller: Inactive')).toBeNull();
    expect(screen.queryByText('Runtime: Inactive')).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('still lists a failed unit during a restart within its wait (#294 review)', async () => {
    const restarting = status(FOUR, {
      controller: { running: false, health: 'unknown', unit: { state: 'failed' } },
      apply: { record: { status: 'applying', message: 'Applying.', at: 't1' }, unit: { state: 'activating' }, wait: 'pending' },
    });
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(restarting), 'GET /api/v1/projects': () => json({ projects: FOUR }) });
    renderApp(<App />, '/');
    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText('Controller: Failed')).toBeTruthy();
  });

  it('does not list a runtime that is still deactivating, or an unknown Engram, inside a restart window (#294 review)', async () => {
    const stopping = status(FOUR, {
      runtime: { live: false, health: 'unknown', unit: { state: 'deactivating' } },
      apply: { record: { status: 'applying', message: 'Applying.', at: 't1' }, unit: { state: 'activating' }, wait: 'pending' },
    });
    const unknownEngram = { state: 'unknown', problems: ['last Engram record is a clean stop from an earlier run'], notes: [], evidence: 'historical', cause: null, next_step: null, phase: null };
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(stopping),
      'GET /api/v1/projects': () => json({ projects: FOUR }),
      'GET /api/v1/engram': () => json(unknownEngram),
    });
    renderApp(<App />, '/');
    await screen.findByRole('region', { name: 'Needs attention' });
    expect(screen.queryByText('Runtime: Starting')).toBeNull();
    expect(screen.queryByText(/Engram memory:/)).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('still lists a failed Engram inside a restart window (#294 review)', async () => {
    const restarting = status(FOUR, {
      apply: { record: { status: 'applying', message: 'Applying.', at: 't1' }, unit: { state: 'activating' }, wait: 'pending' },
    });
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(restarting),
      'GET /api/v1/projects': () => json({ projects: FOUR }),
      'GET /api/v1/engram': () => json({ state: 'failed', problems: ['Engram socket is missing.'], notes: [], evidence: 'current' }),
    });
    renderApp(<App />, '/');
    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText('Engram memory: Failed')).toBeTruthy();
  });

  it('lists a runtime that is deactivating outside a restart window (#294 review)', async () => {
    const stopping = status(FOUR, { runtime: { live: false, health: 'unknown', unit: { state: 'deactivating' } } });
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(stopping), 'GET /api/v1/projects': () => json({ projects: FOUR }) });
    renderApp(<App />, '/');
    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText('Runtime: Starting')).toBeTruthy();
  });

  it('lists a stopped controller when an applying restart has an expired wait (#294 review)', async () => {
    // The apply unit still runs (activating) but the server's wait has expired: outside the window, so the stop is listed.
    const expired = status(FOUR, {
      controller: { running: false, health: 'unknown', unit: { state: 'inactive' } },
      apply: { record: { status: 'applying', message: 'Applying.', at: 't1' }, unit: { state: 'activating' }, wait: 'expired' },
    });
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(expired), 'GET /api/v1/projects': () => json({ projects: FOUR }) });
    renderApp(<App />, '/');
    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText('Controller: Inactive')).toBeTruthy();
  });

  it('does not treat an activating unit with an ordinary start sub as degraded (#294 review)', async () => {
    const starting = status(FOUR, { runtime: { live: false, health: 'unknown', unit: { state: 'activating', sub: 'start' } } });
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(starting), 'GET /api/v1/projects': () => json({ projects: FOUR }) });
    renderApp(<App />, '/');
    await screen.findByRole('region', { name: 'Needs attention' });
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('shows a pending release approval as attention when the controller is stopped and the activity unknown (#294 review)', async () => {
    const list = [project('tendo', 'UNKNOWN', activity('unknown'), {
      release: { type: 'FEATURE', phase: 'approval', tag: 'v1.3.0', number: 40 },
    })];
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status(list, { controller: { running: false, health: 'unknown', unit: { state: 'inactive' } } })),
      'GET /api/v1/projects': () => json({ projects: list }),
    });
    renderApp(<App />, '/');
    const attention = await screen.findByRole('region', { name: 'Needs attention' });
    const link = within(attention).getByRole('link', { name: 'Issue #40' });
    expect(link.getAttribute('href')).toBe('https://github.com/example-owner/tendo/issues/40');
    expect(within(attention).getByText('Release needs approval')).toBeTruthy();
    expect(within(attention).getByRole('link', { name: 'Review approval' }).getAttribute('href')).toBe('/releases');
    // The release phase badge is left out on an approval row: the row's label already says it. The approval row is the
    // project's first row, so it owns the tag, and the tag shows once.
    expect(within(attention).getByText('v1.3.0')).toBeTruthy();
    expect(within(attention).queryByText('Awaiting approval')).toBeNull();
    expect(screen.getAllByText('v1.3.0')).toHaveLength(1);
  });

  it('shows an idle project with a pending approval as one attention row, with the tag and no phase badge (#294 review)', async () => {
    const list = [project('tendo', 'IDLE', activity('idle'), {
      release: { type: 'FEATURE', phase: 'approval', tag: 'v1.3.0', number: 40 },
    })];
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(status(list)), 'GET /api/v1/projects': () => json({ projects: list }) });
    renderApp(<App />, '/');
    const attention = await screen.findByRole('region', { name: 'Needs attention' });
    expect(within(attention).getAllByRole('link', { name: 'tendo' })).toHaveLength(1);
    expect(within(attention).getByRole('link', { name: 'Review approval' })).toBeTruthy();
    expect(within(attention).getByText('v1.3.0')).toBeTruthy();
    expect(within(attention).queryByText('Awaiting approval')).toBeNull();
    // The idle primary is left out, so the project is not repeated under other projects.
    expect(screen.queryByRole('region', { name: 'Other projects' })).toBeNull();
    expect(screen.getAllByText('tendo')).toHaveLength(1);
  });

  it('shows the tag inside the attention row of a working project, with no "Awaiting approval" badge anywhere (#294 review)', async () => {
    const list = [project('tendo', 'RUNNING', activity('task_implementation', {
      work: { kind: 'issue', number: 12 }, since: ago(5),
    }), { release: { type: 'FEATURE', phase: 'approval', tag: 'v1.3.0', number: 40 } })];
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(status(list)), 'GET /api/v1/projects': () => json({ projects: list }) });
    renderApp(<App />, '/');
    const attention = await screen.findByRole('region', { name: 'Needs attention' });
    expect(within(attention).getByRole('link', { name: 'Review approval' })).toBeTruthy();
    expect(within(attention).getByText('v1.3.0')).toBeTruthy();
    expect(screen.queryByText('Awaiting approval')).toBeNull();
    const current = screen.getByRole('region', { name: 'Current work' });
    expect(within(current).getByRole('link', { name: 'tendo' })).toBeTruthy();
    expect(within(current).queryByText('v1.3.0')).toBeNull();
  });

  it('does not duplicate the approval row when a release_approval wait already shows it (#294 review)', async () => {
    const list = [project('tendo', 'WAITING', activity('task_implementation', {
      work: { kind: 'issue', number: 12 }, since: ago(5),
      blockers: [{ code: 'release_approval', kind: 'issue', number: 40, title: null, url: `${GITHUB}/issues/40`,
        reason: 'Release v1.3.0 waits for the owner', since: ago(90), until: null }],
    }), { release: { type: 'FEATURE', phase: 'approval', tag: 'v1.3.0', number: 40 } })];
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(status(list)), 'GET /api/v1/projects': () => json({ projects: list }) });
    renderApp(<App />, '/');
    const attention = await screen.findByRole('region', { name: 'Needs attention' });
    expect(within(attention).getAllByRole('link', { name: 'Review approval' })).toHaveLength(1);
  });

  it('adds no approval row for a disabled project or a release outside approval (#294 review)', async () => {
    const list = [
      project('legacy', 'DISABLED', null, { enabled: false, release: { type: 'FEATURE', phase: 'approval', tag: 'v1.3.0', number: 40 } }),
      project('docs-site', 'IDLE', activity('idle'), { release: { type: 'FEATURE', phase: 'qualification', tag: 'v1.4.0', number: 41 } }),
    ];
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(status(list)), 'GET /api/v1/projects': () => json({ projects: list }) });
    renderApp(<App />, '/');
    await screen.findByRole('region', { name: 'Other projects' });
    expect(screen.queryByRole('region', { name: 'Needs attention' })).toBeNull();
  });

  it('lists a crash-looping runtime during a restart window, even though startup lists it as not ready (#294 review)', async () => {
    const looping = status(FOUR, {
      runtime: { live: false, health: 'unknown', unit: { state: 'activating', sub: 'auto-restart' } },
      apply: { record: { status: 'applying', message: 'Applying.', at: 't1' }, unit: { state: 'activating' }, wait: 'pending' },
    });
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(looping), 'GET /api/v1/projects': () => json({ projects: FOUR }) });
    renderApp(<App />, '/');
    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText('Runtime: Starting')).toBeTruthy();
  });

  it('lists an activating unit in auto-restart as degraded (#294 review)', async () => {
    const restarting = status(FOUR, { runtime: { live: false, health: 'unknown', unit: { state: 'activating', sub: 'auto-restart' } } });
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(restarting), 'GET /api/v1/projects': () => json({ projects: FOUR }) });
    renderApp(<App />, '/');
    const alert = await screen.findByRole('alert');
    expect(within(alert).getByText('Runtime: Starting')).toBeTruthy();
  });

  it('says current work is not known when an enabled project\'s activity is unrecognised (#294 review)', async () => {
    const list = [project('ops', 'RUNNING', activity('mystery_step'))];
    mockApi({ ...SIGNED_IN, 'GET /api/v1/status': () => json(status(list)), 'GET /api/v1/projects': () => json({ projects: list }) });
    renderApp(<App />, '/');
    const current = await screen.findByRole('region', { name: 'Current work' });
    expect(within(current).getByText('Current work is not known for every project.')).toBeTruthy();
    expect(within(current).queryByText('No project is working right now.')).toBeNull();
  });

  it('shows the finish-setup card as the first content on a first run', async () => {
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status([])),
      'GET /api/v1/projects': () => json({ projects: [] }),
    });
    renderApp(<App />, '/');
    expect(await screen.findByRole('link', { name: 'Finish setup' })).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'Needs attention' })).toBeNull();
    expect(screen.queryByRole('region', { name: 'Current work' })).toBeNull();
  });

  it('shows no retained project rows or attention after an errored projects read', async () => {
    let fail = false;
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(status(FOUR)),
      'GET /api/v1/projects': () => (fail ? json({ error: 'internal', detail: '' }, 500) : json({ projects: FOUR })),
    });
    renderApp(<App />, '/');
    await screen.findByRole('region', { name: 'Needs attention' });
    fail = true;
    await lastQueryClient()?.refetchQueries({ queryKey: ['projects'] });
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Needs attention' })).toBeNull());
    expect(screen.queryByRole('link', { name: 'tendo' })).toBeNull();
  });
});

const RECENT = { status: 'applied', message: 'Applied 1 change.', at: 't-recent' };

/** Every service ready, and a recent applied record whose wait is still pending (inside the 5-minute bound). */
function settledStatus() {
  return {
    version: '1.2.3',
    controller: { running: true, health: 'healthy', unit: { state: 'active' } },
    runtime: { live: true, health: 'healthy', unit: { state: 'active' } },
    web: { unit: { state: 'active' } },
    drain: { requested: false },
    pending: { config: false, roles: false, providers: false },
    projects: {},
    apply: { record: RECENT, unit: { state: 'inactive' }, wait: 'pending' },
  };
}

describe('Overview shows a real Engram problem after a settled Apply (#288)', () => {
  it('an Engram problem after the record settled is shown, not hidden as "starting after Apply"', async () => {
    // Engram was healthy while every service was ready, so the record settled (the latch). Later Engram reports a real
    // problem (degraded) still inside the 5-minute bound. The Overview must show the problem: a settled record never
    // reports starting again. Without the settled key the Overview judged this as starting and hid the problem.
    let engram: Record<string, unknown> = { state: 'healthy', problems: [], notes: [], evidence: 'current' };
    mockApi({
      ...SIGNED_IN,
      'GET /api/v1/status': () => json(settledStatus()),
      'GET /api/v1/engram': () => json(engram),
    });
    renderApp(<App />, '/');
    // The first reads settle the record: every service ready and Engram healthy.
    await waitFor(() => expect(screen.queryByText(/starting after Apply/)).toBeNull());
    await screen.findByRole('heading', { name: 'Overview' });

    // Engram now reports a real problem, still inside the bound. The next Engram poll shows it.
    engram = { state: 'unhealthy', problems: ['Engram database is unreadable.'], notes: [], evidence: 'current' };
    const shown = await screen.findByText('Engram database is unreadable.', {}, { timeout: 20000 });
    expect(shown).toBeTruthy();
    expect(screen.queryByText(/starting after Apply/)).toBeNull();
  }, 30000);
});
