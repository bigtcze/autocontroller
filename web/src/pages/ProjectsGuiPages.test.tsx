import { describe, expect, it } from 'vitest';
import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Route, Routes } from 'react-router';
import { App } from '../App';
import { ProjectDetailPage } from './ProjectDetailPage';
import { ProjectsPage } from './ProjectsPage';
import { ReleasesPage } from './ReleasesPage';
import { SettingsPage } from './SettingsPage';
import { GithubConnectPanel } from '../components/GithubConnectPanel';
import { OnboardingForm } from '../components/OnboardingForm';
import { apiError, json, lastQueryClient, mockApi, pickOption, renderApp } from '../test/render';

const SESSION = { authenticated: true, csrf_token: 'csrf-1' };
const GITHUB_NOT_CONNECTED = { logged_in: false, token_env: false, scopes: [], required_scopes: ['repo'], missing_scopes: ['repo'], ok: false };

function status(overrides: Record<string, unknown> = {}) {
  return {
    version: '1.2.3',
    controller: { running: true, health: 'healthy', unit: { state: 'active' } },
    runtime: { live: true, health: 'healthy', unit: { state: 'active' } },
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
  recovery_request: { pending: false, request: null, latest_result: null },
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

describe('project detail: a failed status refetch shows no retained state (#330 review)', () => {
  it('shows the error, and no RUNNING from the last good snapshot, after the status refetch fails', async () => {
    let failStatus = false;
    mockApi(detailRoutes({
      'GET /api/v1/status': () => (failStatus ? apiError(500, 'internal') : json(status())),
    }));
    renderDetail();
    expect(await screen.findByText('Running')).toBeTruthy();
    failStatus = true;
    await act(async () => {
      await lastQueryClient()?.refetchQueries({ queryKey: ['status'] });
    });
    expect(await screen.findByRole('button', { name: /retry/i })).toBeTruthy();
    expect(screen.queryByText('Running')).toBeNull();
  });
});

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
      'GET /api/v1/status': () => json(status({ controller: { running: false, health: 'unknown', unit: { state: 'inactive' } } })),
    }));
    renderDetail();

    expect((await screen.findByRole('button', { name: 'Recover project' })).hasAttribute("disabled")).toBe(true);
    expect(screen.getByText('The controller is not running, so recovery cannot start.')).toBeTruthy();
  });

  it('disables recovery with a reason when the project has no unfinished task', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/projects': () => json({ projects: [{ ...PROJECT, task: null, state: 'IDLE' }] }),
    }));
    renderDetail();

    expect((await screen.findByRole('button', { name: 'Recover project' })).hasAttribute('disabled')).toBe(true);
    expect(screen.getByText('There is no unfinished task to recover.')).toBeTruthy();
  });

  it('disables recovery with a reason when the project is disabled', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/projects': () => json({ projects: [{ ...PROJECT, enabled: false, task: null, state: 'DISABLED' }] }),
    }));
    renderDetail();

    expect((await screen.findByRole('button', { name: 'Recover project' })).hasAttribute('disabled')).toBe(true);
    expect(screen.getByText('Enable the project to recover it.')).toBeTruthy();
    // Item 4: a disabled project with no task is told only that it is disabled. The no-task reason is for enabled projects.
    expect(screen.queryByText('There is no unfinished task to recover.')).toBeNull();
  });

  it('shows not-found, not disabled, for a project missing from the list', async () => {
    // The backend 404s recovery for an unknown project; that must not surface as an error.
    mockApi(detailRoutes({
      'GET /api/v1/projects': () => json({ projects: [] }),
      'GET /api/v1/projects/example-project/recovery': () => apiError(404, 'not_found'),
    }));
    renderDetail();

    expect(await screen.findByText('Not found.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Recover project' })).toBeNull();
  });

  it('diagnose is read-only: it loads diagnostics with no confirmation and no POST', async () => {
    const { calls } = mockApi(detailRoutes());
    renderDetail();

    await userEvent.click(await screen.findByRole('button', { name: 'Diagnose' }));

    expect(await screen.findByText('Wait for the running session.')).toBeTruthy();
    // The backend always sends a recovery_request object; only a pending one is announced.
    expect(screen.queryByText(/recovery request is waiting/)).toBeNull();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(calls.some((call) => call.key.startsWith('POST'))).toBe(false);
  });

  it('shows a known task phase as text and announces a pending recovery request', async () => {
    mockApi(detailRoutes({
      'GET /api/v1/projects/example-project/diagnostics': () => json({
        ...DIAGNOSTICS, task: { number: 7, phase: 'ci' },
        recovery_request: { pending: true, request: null, latest_result: null },
      }),
    }));
    renderDetail();

    await userEvent.click(await screen.findByRole('button', { name: 'Diagnose' }));

    expect(await screen.findByText(/recovery request is waiting/)).toBeTruthy();
    expect(screen.getByText('#7 CI checks')).toBeTruthy();
  });
});

describe('projects: row detail', () => {
  it('shows the task phase and a Details link to the project page', async () => {
    mockApi({
      'GET /api/v1/session': () => json(SESSION),
      'GET /api/v1/status': () => json(status()),
      'GET /api/v1/projects': () => json({ projects: [PROJECT] }),
      'GET /api/v1/github': () => json(GITHUB_NOT_CONNECTED),
      'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }),
    });
    renderApp(<ProjectsPage />, '/projects');

    expect(await screen.findByText('implement')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Details' }).getAttribute('href')).toBe('/projects/example-project');
  });
});

describe('projects: pause', () => {
  it('pauses a project with a PATCH that carries the settings revision', async () => {
    const { calls } = mockApi({
      'GET /api/v1/setup': () => json({ required: false }),
      'GET /api/v1/session': () => json(SESSION),
      'GET /api/v1/status': () => json(status()),
      'GET /api/v1/projects': () => json({ projects: [PROJECT] }),
      'GET /api/v1/github': () => json(GITHUB_NOT_CONNECTED),
      'GET /api/v1/engram': () => json({ state: 'healthy', problems: [], notes: [], evidence: 'current' }),
      'GET /api/v1/runtime': () => json({ version: '2.5.1', live: true }),
      'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }),
      'PATCH /api/v1/settings': () => json({ revision: 'rev-2', config: { projects: [] } }),
    });
    renderApp(<App />, '/projects');

    await userEvent.click(await screen.findByRole('button', { name: 'Pause' }));

    await waitFor(() => expect(calls.some((call) => call.key === 'PATCH /api/v1/settings')).toBe(true));
    const patch = calls.find((call) => call.key === 'PATCH /api/v1/settings');
    expect(JSON.parse(patch?.body ?? '{}')).toEqual({
      revision: 'rev-1',
      changes: { projects: { 'example-project': { enabled: false } } },
    });
    expect(patch?.headers.get('X-CSRF-Token')).toBe('csrf-1');
    // The Apply prompt lives in the app layout, so the check goes through the real layout.
    expect(await screen.findByText(/Saved changes take effect after Apply\./)).toBeTruthy();
    expect(screen.getAllByRole('button', { name: 'Apply all pending changes' })).toHaveLength(1);
  });
});

describe('links from the server are checked before they reach href', () => {
  it('renders a javascript: task URL as plain text, not a link', async () => {
    mockApi({
      'GET /api/v1/session': () => json(SESSION),
      'GET /api/v1/status': () => json(status()),
      'GET /api/v1/projects': () => json({
        projects: [{ ...PROJECT, task: { ...PROJECT.task, url: 'javascript:alert(1)' } }],
      }),
      'GET /api/v1/github': () => json(GITHUB_NOT_CONNECTED),
      'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }),
    });
    renderApp(<ProjectsPage />, '/projects');

    expect(await screen.findByText('Issue #7')).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'Issue #7' })).toBeNull();
    expect(document.querySelectorAll('a[href^="javascript:"]').length).toBe(0);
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
    const unknown = { ...RELEASE_ROW, project: 'other-project', decision: 'SOMETHING_NEW', release: { ...RELEASE_ROW.release, approval: null, qualification: { sha: 'def5678', run_id: 556 } } };
    const noDecision = { ...RELEASE_ROW, project: 'no-decision-project', decision: null, release: { ...RELEASE_ROW.release, approval: null, qualification: undefined } };
    mockApi({ 'GET /api/v1/releases': () => json({ releases: [RELEASE_ROW, unknown, noDecision], available: true }) });
    renderApp(<ReleasesPage />, '/releases');

    expect(await screen.findByText('APPROVE v1.3.0 abc1234')).toBeTruthy();
    // A known decision code reads as a label; an unknown one stays as the backend sent it.
    expect(screen.getByText('Decision: Feature')).toBeTruthy();
    expect(screen.getByText('Decision: SOMETHING_NEW')).toBeTruthy();
    // The row without a decision renders no decision line at all: only the two rows that have one.
    expect(screen.getAllByText(/^Decision:/)).toHaveLength(2);
    expect(screen.getByRole('link', { name: 'Open coordinator issue' }).getAttribute('href')).toBe('https://github.com/example-owner/example-repo/issues/40');
    // Each row links its own qualification run, in row order; the row without a run has no link.
    expect(screen.getAllByRole('link', { name: 'Qualification run' }).map((link) => link.getAttribute('href'))).toEqual([
      'https://github.com/example-owner/example-repo/actions/runs/555',
      'https://github.com/example-owner/example-repo/actions/runs/556',
    ]);
    expect(screen.queryByRole('button', { name: /approve/i })).toBeNull();
  });

  it('says a stopped upgrade is pending a migration, and reserves "cannot be read" for a real read failure (#301)', async () => {
    const row = { ...RELEASE_ROW, release: null, release_enabled: true };
    mockApi({ 'GET /api/v1/releases': () => json({ releases: [row], available: false, database: 'pending migration' }) });
    renderApp(<ReleasesPage />, '/releases');
    expect(await screen.findByText(/until the controller migrates the database/)).toBeTruthy();
    expect(screen.queryByText(/cannot be read/)).toBeNull();
  });

  it('keeps the "cannot be read" notice for a database that really cannot be read', async () => {
    mockApi({ 'GET /api/v1/releases': () => json({ releases: [], available: false, database: 'unreadable' }) });
    renderApp(<ReleasesPage />, '/releases');
    expect(await screen.findByText(/cannot be read/)).toBeTruthy();
  });

  it('shows the first non-draft, non-prerelease release as the latest once history loads', async () => {
    mockApi({
      'GET /api/v1/releases': () => json({ releases: [RELEASE_ROW], available: true }),
      'GET /api/v1/projects/example-project/github-releases': () => json({
        releases: [
          { tag: 'v1.4.0-rc.1', prerelease: true, draft: false, published_at: '2026-12-18T10:00:00Z' },
          { tag: 'v1.4.0-draft', prerelease: false, draft: true, published_at: null },
          { tag: 'v1.3.0', prerelease: false, draft: false, published_at: '2026-12-10T10:00:00Z' },
          { tag: 'v1.2.3', prerelease: false, draft: false, published_at: '2026-11-01T10:00:00Z' },
        ],
      }),
    });
    renderApp(<ReleasesPage />, '/releases');

    await userEvent.click(await screen.findByRole('button', { name: 'example-project' }));

    expect(await screen.findByRole('link', { name: 'v1.3.0' })).toBeTruthy();
    expect(screen.getByText('Latest release').parentElement?.textContent).toBe('Latest release: v1.3.0');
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

describe('onboarding errors and GitHub cancel', () => {
  it('shows the controller message when a repository cannot be listed', async () => {
    mockApi({
      'GET /api/v1/github/repositories': () => apiError(503, 'github_unavailable'),
      'GET /api/v1/onboarding': () => json({ record: null, unit: { state: 'inactive' } }),
    });
    renderApp(<OnboardingForm csrfToken="csrf-1" />, '/');

    expect(await screen.findByText('GitHub could not be reached. Check the GitHub connection, then retry.')).toBeTruthy();
  });

  it('shows the cancel failure instead of dropping it', async () => {
    mockApi({
      'GET /api/v1/github': () => json(GITHUB_NOT_CONNECTED),
      'POST /api/v1/github/connect': () => json({
        status: 'device', attempt_id: 'att-2', code: 'WXYZ-9999', url: 'https://github.com/login/device', expires: 1,
      }),
      'GET /api/v1/github/connect/att-2': () => json({ status: 'pending' }),
      'DELETE /api/v1/github/connect/att-2': () => apiError(503, 'github_unavailable'),
    });
    renderApp(<GithubConnectPanel csrfToken="csrf-1" />, '/');

    await userEvent.click(await screen.findByRole('button', { name: 'Connect GitHub' }));
    await userEvent.click(await screen.findByRole('button', { name: 'Cancel' }));

    expect(await screen.findByText('GitHub could not be reached. Check the GitHub connection, then retry.')).toBeTruthy();
  });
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

  it('shows the controller detail for a 422 and keeps the form', async () => {
    mockApi({
      'GET /api/v1/session': () => json(SESSION),
      'GET /api/v1/settings': () => json({ revision: 'rev-1', config: CONFIG }),
      'GET /api/v1/status': () => json(status()),
      'GET /api/v1/github': () => json(GITHUB_NOT_CONNECTED),
      'PATCH /api/v1/settings': () => json({ error: 'invalid_settings', detail: 'poll_seconds must be at least 1' }, 422),
    });
    renderApp(<SettingsPage />, '/settings');

    const poll = await screen.findByLabelText(/Idle check interval/);
    await userEvent.clear(poll);
    await userEvent.type(poll, '600');
    await userEvent.click(screen.getAllByRole('button', { name: 'Save' })[0]);

    expect(await screen.findByText('poll_seconds must be at least 1')).toBeTruthy();
    expect((poll as HTMLInputElement).value).toBe('600');
  });

  it('sends a project form PATCH with only its changed field', async () => {
    const withProject = { ...CONFIG, projects: [{ name: 'example-project', repo: 'example-owner/example-repo', enabled: true, base_branch: 'main', merge_method: 'squash' }] };
    const { calls } = mockApi({
      'GET /api/v1/session': () => json(SESSION),
      'GET /api/v1/settings': () => json({ revision: 'rev-4', config: withProject }),
      'GET /api/v1/status': () => json(status()),
      'GET /api/v1/github': () => json(GITHUB_NOT_CONNECTED),
      'PATCH /api/v1/settings': () => json({ revision: 'rev-5', config: withProject }),
    });
    renderApp(<SettingsPage />, '/settings');

    await userEvent.click(await screen.findByRole('button', { name: 'Project example-project' }));
    const branch = await screen.findByLabelText('Base branch');
    await userEvent.clear(branch);
    await userEvent.type(branch, 'develop');
    // Inside the open project item the project form's Save comes first, the release form's second.
    await userEvent.click(screen.getAllByRole('button', { name: 'Save' })[0]);

    await waitFor(() => expect(calls.some((call) => call.key === 'PATCH /api/v1/settings')).toBe(true));
    expect(JSON.parse(calls.find((call) => call.key === 'PATCH /api/v1/settings')?.body ?? '{}')).toEqual({
      revision: 'rev-4',
      changes: { projects: { 'example-project': { base_branch: 'develop' } } },
    });
  });

  it('saves the Advanced JSON with its revision, and a 409 reloads it', async () => {
    let reads = 0;
    const { calls } = mockApi({
      'GET /api/v1/session': () => json(SESSION),
      'GET /api/v1/settings': () => {
        reads += 1;
        return json({ revision: 'rev-1', config: CONFIG });
      },
      'GET /api/v1/status': () => json(status()),
      'GET /api/v1/github': () => json(GITHUB_NOT_CONNECTED),
      'PUT /api/v1/settings': () => apiError(409, 'conflict'),
    });
    renderApp(<SettingsPage />, '/settings');

    await userEvent.click(await screen.findByRole('button', { name: 'Advanced JSON' }));
    const editor = await screen.findByRole('textbox', { name: 'Advanced JSON' });
    await userEvent.clear(editor);
    await userEvent.click(editor);
    await userEvent.paste(JSON.stringify({ ...CONFIG, poll_seconds: 45 }));
    await userEvent.click(screen.getByRole('button', { name: 'Save JSON' }));

    await waitFor(() => expect(calls.some((call) => call.key === 'PUT /api/v1/settings')).toBe(true));
    expect(JSON.parse(calls.find((call) => call.key === 'PUT /api/v1/settings')?.body ?? '{}')).toEqual({
      revision: 'rev-1',
      config: { ...CONFIG, poll_seconds: 45 },
    });
    expect(await screen.findByText('The configuration changed elsewhere. It was reloaded; review it and save again.')).toBeTruthy();
    await waitFor(() => expect(reads).toBeGreaterThanOrEqual(2));
  });
});
