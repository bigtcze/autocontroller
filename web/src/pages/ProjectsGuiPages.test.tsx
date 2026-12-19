import { describe, expect, it } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Route, Routes } from 'react-router';
import { ProjectDetailPage } from './ProjectDetailPage';
import { ProjectsPage } from './ProjectsPage';
import { ReleasesPage } from './ReleasesPage';
import { SettingsPage } from './SettingsPage';
import { GithubConnectPanel } from '../components/GithubConnectPanel';
import { OnboardingForm } from '../components/OnboardingForm';
import { apiError, json, mockApi, pickOption, renderApp } from '../test/render';

const SESSION = { authenticated: true, csrf_token: 'csrf-1' };
const GITHUB_NOT_CONNECTED = { logged_in: false, token_env: false, scopes: [], required_scopes: ['repo'], missing_scopes: ['repo'], ok: false };

function status(overrides: Record<string, unknown> = {}) {
  return {
    version: '1.2.3',
    controller: { running: true, unit: { state: 'active' } },
    runtime: { live: true, unit: { state: 'active' } },
    web: { unit: { state: 'active' } },
    drain: { requested: false },
    pending: { config: false, roles: false, providers: false },
    apply: { record: null, unit: { state: 'inactive' } },
    projects: { 'example-project': 'RUNNING' },
    ...overrides,
  };
}

const PROJECT = {
  name: 'example-project', repo: 'example-owner/example-repo', enabled: true, state: 'RUNNING',
  task: { kind: 'issue', number: 7, url: 'https://github.com/example-owner/example-repo/issues/7', phase: 'implement', pr_number: 12 },
  release: null,
};

const DIAGNOSTICS = {
  project: { name: 'example-project', repo: 'example-owner/example-repo', enabled: true },
  state: 'RUNNING', task: { number: 7, phase: 'implement' }, execution: null,
  waiting: { task_retry: null, worker_backoff: null }, problems: [], next_step: 'Wait for the running session.',
  recovery_request: null,
};

const IDLE_RECOVERY = { project: 'example-project', pending: null, pending_problem: null, result: null };

/** The routes a project detail page loads; a test overrides only what it changes. */
function detailRoutes(overrides: Record<string, () => Response> = {}) {
  return {
    'GET /api/v1/session': () => json(SESSION),
    'GET /api/v1/status': () => json(status()),
    'GET /api/v1/projects': () => json({ projects: [PROJECT] }),
    'GET /api/v1/projects/example-project/recovery': () => json(IDLE_RECOVERY),
    'GET /api/v1/projects/example-project/backlog': () => json({ project: 'example-project', items: [] }),
    'GET /api/v1/projects/example-project/diagnostics': () => json(DIAGNOSTICS),
    ...overrides,
  };
}

function renderDetail() {
  return renderApp(
    <Routes>
      <Route path="/projects/:name" element={<ProjectDetailPage />} />
    </Routes>,
    '/projects/example-project',
  );
}

describe('project detail: recovery and diagnosis', () => {
  it('keeps recovery enabled while RUNNING with an unfinished task, and confirms before posting', async () => {
    const { calls } = mockApi(detailRoutes({
      'POST /api/v1/projects/example-project/recovery': () => json({ project: 'example-project', requested: true }),
    }));
    renderDetail();

    const button = await screen.findByRole('button', { name: 'Recover project' });
    expect((button).hasAttribute("disabled")).toBe(false);
    await userEvent.click(button);
    expect(calls.some((call) => call.key.startsWith('POST'))).toBe(false);

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText(/Other projects are not affected/)).toBeTruthy();
    await userEvent.click(within(dialog).getByRole('button', { name: 'Recover' }));

    await waitFor(() => expect(calls.some((call) => call.key === 'POST /api/v1/projects/example-project/recovery')).toBe(true));
    expect(calls.find((call) => call.key === 'POST /api/v1/projects/example-project/recovery')?.headers.get('X-CSRF-Token')).toBe('csrf-1');
  });

  it('disables recovery while a request is pending', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/projects/example-project/recovery': () => json({
        project: 'example-project',
        pending: { nonce: 'n1', requested_at: '2026-12-19T10:00:00Z', task: null, execution: null },
        pending_problem: null, result: null,
      }),
    }));
    renderDetail();

    expect((await screen.findByRole('button', { name: 'Recover project' })).hasAttribute("disabled")).toBe(true);
    expect(screen.getByText('A recovery is already pending.')).toBeTruthy();
  });

  it('disables recovery when the controller is not running', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/status': () => json(status({ controller: { running: false, unit: { state: 'inactive' } } })),
    }));
    renderDetail();

    expect((await screen.findByRole('button', { name: 'Recover project' })).hasAttribute("disabled")).toBe(true);
    expect(screen.getByText('The controller is not running, so recovery cannot start.')).toBeTruthy();
  });

  it('diagnose is read-only: it loads diagnostics with no confirmation and no POST', async () => {
    const { calls } = mockApi(detailRoutes());
    renderDetail();

    await userEvent.click(await screen.findByRole('button', { name: 'Diagnose' }));

    expect(await screen.findByText('Wait for the running session.')).toBeTruthy();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(calls.some((call) => call.key.startsWith('POST'))).toBe(false);
  });
});

describe('projects: pause', () => {
  it('pauses a project with a PATCH that carries the settings revision', async () => {
    const { calls } = mockApi({
      'GET /api/v1/session': () => json(SESSION),
      'GET /api/v1/status': () => json(status()),
      'GET /api/v1/projects': () => json({ projects: [PROJECT] }),
      'GET /api/v1/github': () => json(GITHUB_NOT_CONNECTED),
      'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }),
      'PATCH /api/v1/settings': () => json({ revision: 'rev-2', config: { projects: [] } }),
    });
    renderApp(<ProjectsPage />, '/projects');

    await userEvent.click(await screen.findByRole('button', { name: 'Pause' }));

    await waitFor(() => expect(calls.some((call) => call.key === 'PATCH /api/v1/settings')).toBe(true));
    const patch = calls.find((call) => call.key === 'PATCH /api/v1/settings');
    expect(JSON.parse(patch?.body ?? '{}')).toEqual({
      revision: 'rev-1',
      changes: { projects: { 'example-project': { enabled: false } } },
    });
    expect(patch?.headers.get('X-CSRF-Token')).toBe('csrf-1');
    expect(await screen.findByText('Some changes take effect after Apply.')).toBeTruthy();
  });
});

describe('releases', () => {
  const RELEASE_ROW = {
    project: 'example-project', repo: 'example-owner/example-repo', enabled: true, release_enabled: true,
    decision: 'FEATURE',
    release: {
      type: 'FEATURE', phase: 'approval', number: 40, tag: 'v1.3.0', candidate: 'abc1234', baseline: 'v1.2.3',
      qualification: { sha: 'abc1234', run_id: 555 }, request: true, version_scope: ['1.3.0'],
      notes: 'Adds the recovery view.', approval: { tag: 'v1.3.0', sha: 'abc1234', phrase: 'APPROVE v1.3.0 abc1234' },
    },
  };

  it('shows the approval phrase and links, and offers no approve action', async () => {
    mockApi({ 'GET /api/v1/releases': () => json({ releases: [RELEASE_ROW], available: true }) });
    renderApp(<ReleasesPage />, '/releases');

    expect(await screen.findByText('APPROVE v1.3.0 abc1234')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Open coordinator issue' }).getAttribute('href')).toBe('https://github.com/example-owner/example-repo/issues/40');
    expect(screen.getByRole('link', { name: 'Qualification run' }).getAttribute('href')).toBe('https://github.com/example-owner/example-repo/actions/runs/555');
    expect(screen.queryByRole('button', { name: /approve/i })).toBeNull();
  });
});

describe('GitHub connect', () => {
  it('shows the device code, polls the attempt, and refetches the GitHub status on completion', async () => {
    let attemptReads = 0;
    const { calls } = mockApi({
      'GET /api/v1/github': () => json(attemptReads > 0
        ? { logged_in: true, token_env: false, scopes: ['repo'], required_scopes: ['repo'], missing_scopes: [], ok: true }
        : GITHUB_NOT_CONNECTED),
      'POST /api/v1/github/connect': () => json({
        status: 'device', attempt_id: 'att-1', code: 'ABCD-1234', url: 'https://github.com/login/device', expires: 1,
      }),
      'GET /api/v1/github/connect/att-1': () => {
        attemptReads += 1;
        return json(attemptReads === 1 ? { status: 'pending' } : { status: 'completed' });
      },
    });
    renderApp(<GithubConnectPanel csrfToken="csrf-1" />, '/');

    await userEvent.click(await screen.findByRole('button', { name: 'Connect GitHub' }));
    expect(await screen.findByText('ABCD-1234')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Open GitHub' }).getAttribute('href')).toBe('https://github.com/login/device');

    await waitFor(() => expect(calls.filter((call) => call.key === 'GET /api/v1/github/connect/att-1').length).toBeGreaterThanOrEqual(2), { timeout: 8000 });
    await waitFor(() => expect(calls.filter((call) => call.key === 'GET /api/v1/github').length).toBeGreaterThanOrEqual(2), { timeout: 8000 });
  }, 15000);
});

describe('onboarding', () => {
  it('posts the repository URL, the ruleset choice and the chosen Project number', async () => {
    const { calls } = mockApi({
      'GET /api/v1/github/repositories': () => json({
        repositories: [{ repo: 'example-owner/example-repo', default_branch: 'main', private: false, admin: true, configured: false }],
      }),
      'GET /api/v1/github/projects': () => json({
        owner: 'example-owner', projects: [{ number: 3, title: 'Board', url: 'https://github.com/orgs/example-owner/projects/3' }],
      }),
      'GET /api/v1/onboarding': () => json({ record: null, unit: { state: 'inactive' } }),
      'POST /api/v1/onboarding': () => json({ started: true, unit: 'autocontroller-onboarding' }),
    });
    renderApp(<OnboardingForm csrfToken="csrf-1" />, '/');

    await pickOption(await screen.findByRole('combobox', { name: 'Repository' }), 'example-owner/example-repo');
    await pickOption(await screen.findByRole('combobox', { name: 'GitHub Project' }), 'Board (#3)');
    await userEvent.click(screen.getByRole('checkbox', { name: 'Add the required-check ruleset' }));
    await userEvent.click(screen.getByRole('checkbox', { name: 'I understand and allow these actions.' }));
    await userEvent.click(screen.getByRole('button', { name: 'Start setup' }));

    await waitFor(() => expect(calls.some((call) => call.key === 'POST /api/v1/onboarding')).toBe(true));
    expect(JSON.parse(calls.find((call) => call.key === 'POST /api/v1/onboarding')?.body ?? '{}')).toEqual({
      url: 'https://github.com/example-owner/example-repo',
      add_ruleset: true,
      project_number: 3,
    });
  });
});

describe('settings: partial PATCH', () => {
  const CONFIG = { agent: 'orchestrator', poll_seconds: 300, web: { bind: '0.0.0.0', port: 8790, trusted_proxies: [] }, projects: [] };

  it('sends only the fields the user changed, with the revision', async () => {
    const { calls } = mockApi({
      'GET /api/v1/session': () => json(SESSION),
      'GET /api/v1/settings': () => json({ revision: 'rev-9', config: CONFIG }),
      'GET /api/v1/status': () => json(status()),
      'GET /api/v1/github': () => json(GITHUB_NOT_CONNECTED),
      'PATCH /api/v1/settings': () => json({ revision: 'rev-10', config: CONFIG }),
    });
    renderApp(<SettingsPage />, '/settings');

    const poll = await screen.findByLabelText(/Idle check interval/);
    await userEvent.clear(poll);
    await userEvent.type(poll, '600');
    await userEvent.click(screen.getAllByRole('button', { name: 'Save' })[0]);

    await waitFor(() => expect(calls.some((call) => call.key === 'PATCH /api/v1/settings')).toBe(true));
    expect(JSON.parse(calls.find((call) => call.key === 'PATCH /api/v1/settings')?.body ?? '{}')).toEqual({
      revision: 'rev-9',
      changes: { poll_seconds: 600 },
    });
  });

  it('a 409 on save reloads the settings instead of overwriting them', async () => {
    let reads = 0;
    mockApi({
      'GET /api/v1/session': () => json(SESSION),
      'GET /api/v1/settings': () => {
        reads += 1;
        return json({ revision: `rev-${reads}`, config: CONFIG });
      },
      'GET /api/v1/status': () => json(status()),
      'GET /api/v1/github': () => json(GITHUB_NOT_CONNECTED),
      'PATCH /api/v1/settings': () => apiError(409, 'conflict'),
    });
    renderApp(<SettingsPage />, '/settings');

    const poll = await screen.findByLabelText(/Idle check interval/);
    await userEvent.clear(poll);
    await userEvent.type(poll, '600');
    await userEvent.click(screen.getAllByRole('button', { name: 'Save' })[0]);

    expect(await screen.findByText('The configuration changed elsewhere. It was reloaded; review it and save again.')).toBeTruthy();
    await waitFor(() => expect(reads).toBeGreaterThanOrEqual(2));
  });
});
