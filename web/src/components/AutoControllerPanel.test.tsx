import { describe, expect, it } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { AutoControllerPanel } from './AutoControllerPanel';
import { json, mockApi, renderApp } from '../test/render';

const SESSION = { authenticated: true, csrf_token: 'csrf-1' };
const IDLE_STATUS = {
  installed: { tag: 'v1.3.0' },
  rollback: { available: true, tag: 'v1.2.3', state_copy: true, restore_state_possible: true },
  update_unit: { state: 'inactive' },
  lock_held: false,
  transition_pending: false,
  record: null,
  recovery: null,
};
const NEWER = { installed: 'v1.3.0', available: { tag: 'v1.4.0', published_at: '2026-12-20T10:00:00Z', url: 'https://github.com/bigtcze/autocontroller/releases/tag/v1.4.0', notes: 'Plain notes.', newer: true }, reason: null };

function renderPanel(routes: Record<string, () => Response | Promise<Response>>) {
  const api = mockApi({ 'GET /api/v1/session': () => json(SESSION), ...routes });
  renderApp(<AutoControllerPanel csrfToken="csrf-1" />, '/releases');
  return api;
}

describe('AutoController panel', () => {
  it('shows "could not check" with the reason when the release is unavailable, never "up to date"', async () => {
    renderPanel({
      'GET /api/v1/updates/status': () => json(IDLE_STATUS),
      'GET /api/v1/updates/available': () => json({ installed: 'v1.3.0', available: null, reason: 'GitHub did not answer' }),
    });
    expect(await screen.findByText('Could not check the latest release: GitHub did not answer')).toBeTruthy();
    expect(screen.queryByText(/Up to date/)).toBeNull();
    expect(screen.queryByRole('button', { name: /^Update to/ })).toBeNull();
  });

  it('offers the update only when newer is true, and the dialog names the pinned tag', async () => {
    const { calls } = renderPanel({
      'GET /api/v1/updates/status': () => json(IDLE_STATUS),
      'GET /api/v1/updates/available': () => json(NEWER),
      'POST /api/v1/updates/update': () => json({ unit: 'autocontroller-update', started: true }, 202),
    });
    await userEvent.click(await screen.findByRole('button', { name: 'Update to v1.4.0' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('Update AutoController to v1.4.0?')).toBeTruthy();
    await userEvent.click(within(dialog).getByRole('button', { name: 'Start' }));
    await waitFor(() => expect(calls.some((call) => call.key === 'POST /api/v1/updates/update')).toBe(true));
    const post = calls.find((call) => call.key === 'POST /api/v1/updates/update');
    expect(JSON.parse(post?.body ?? '{}')).toEqual({ tag: 'v1.4.0' });
  });

  it('defaults restore_state to off, offers it only when possible, and sends the explicit choice', async () => {
    const { calls } = renderPanel({
      'GET /api/v1/updates/status': () => json(IDLE_STATUS),
      'GET /api/v1/updates/available': () => json({ installed: 'v1.3.0', available: null, reason: 'x' }),
      'POST /api/v1/updates/rollback': () => json({ unit: 'autocontroller-update', started: true }, 202),
    });
    await userEvent.click(await screen.findByRole('button', { name: 'Roll back' }));
    const dialog = await screen.findByRole('dialog');
    const checkbox = within(dialog).getByRole('checkbox') as HTMLInputElement;
    expect(checkbox.checked).toBe(false);
    await userEvent.click(checkbox);
    await userEvent.click(within(dialog).getByRole('button', { name: 'Start' }));
    await waitFor(() => expect(calls.some((call) => call.key === 'POST /api/v1/updates/rollback')).toBe(true));
    expect(JSON.parse(calls.find((call) => call.key === 'POST /api/v1/updates/rollback')?.body ?? '{}')).toEqual({ restore_state: true });
  });

  it('hides the restore_state choice when the server does not offer it', async () => {
    renderPanel({
      'GET /api/v1/updates/status': () => json({ ...IDLE_STATUS, rollback: { available: true, tag: 'v1.2.3', state_copy: false, restore_state_possible: false } }),
      'GET /api/v1/updates/available': () => json({ installed: 'v1.3.0', available: null, reason: 'x' }),
    });
    await userEvent.click(await screen.findByRole('button', { name: 'Roll back' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).queryByRole('checkbox')).toBeNull();
  });

  it('renders hostile release notes as plain text, with no link for a non-GitHub URL', async () => {
    const hostile = '<img src=x onerror="alert(1)"> [click](javascript:alert(2))';
    renderPanel({
      'GET /api/v1/updates/status': () => json(IDLE_STATUS),
      'GET /api/v1/updates/available': () => json({ ...NEWER, available: { ...NEWER.available, notes: hostile, url: 'javascript:alert(3)' } }),
    });
    expect(await screen.findByText(hostile)).toBeTruthy();
    expect(document.querySelector('img[src="x"]')).toBeNull();
    expect(screen.queryByRole('link', { name: 'Open on GitHub' })).toBeNull();
  });

  it('shows a stale record as the last run, and never as the result of a new launch', async () => {
    const stale = { action: 'update', status: 'completed', started: '2026-12-01T10:00:00Z', from: 'v1.2.3', to: 'v1.3.0', message: 'done' };
    renderPanel({
      'GET /api/v1/updates/status': () => json({ ...IDLE_STATUS, record: stale }),
      'GET /api/v1/updates/available': () => json(NEWER),
    });
    expect(await screen.findByText('Last update or rollback')).toBeTruthy();
    expect(screen.getByText(/Completed/)).toBeTruthy();
  });

  it('shows the interrupted state distinctly from completed and failed', async () => {
    renderPanel({
      'GET /api/v1/updates/status': () => json({ ...IDLE_STATUS, record: { action: 'rollback', status: 'interrupted', started: '2026-12-01T10:00:00Z' } }),
      'GET /api/v1/updates/available': () => json(NEWER),
    });
    expect(await screen.findByText(/Interrupted/)).toBeTruthy();
    expect(screen.queryByText(/Completed/)).toBeNull();
  });

  it('disables both actions while the unit is loaded or a transition is pending', async () => {
    renderPanel({
      'GET /api/v1/updates/status': () => json({ ...IDLE_STATUS, update_unit: { state: 'active' } }),
      'GET /api/v1/updates/available': () => json(NEWER),
    });
    expect((await screen.findByRole('button', { name: 'Update to v1.4.0' })).hasAttribute('disabled')).toBe(true);
    expect((screen.getByRole('button', { name: 'Roll back' })).hasAttribute('disabled')).toBe(true);
  });

  it('shows only the could-not-check notice when the release request fails with no data (#127 F4)', async () => {
    renderPanel({
      'GET /api/v1/updates/status': () => json(IDLE_STATUS),
      'GET /api/v1/updates/available': () => json({ error: 'github_unavailable', detail: '' }, 503),
    });
    expect(await screen.findByText(/Could not check the latest release/)).toBeTruthy();
    expect(screen.queryByText('Checking the latest release…')).toBeNull();
    expect(screen.queryByText(/Up to date/)).toBeNull();
    expect(screen.queryByRole('button', { name: /^Update to/ })).toBeNull();
  });

  it('shows the latest tag and no update button when newer is unknown (#127 F5)', async () => {
    renderPanel({
      'GET /api/v1/updates/status': () => json(IDLE_STATUS),
      'GET /api/v1/updates/available': () => json({ installed: 'v1.3.0', available: { tag: 'v1.4.0', published_at: null, url: null, notes: '', newer: null }, reason: null }),
    });
    expect(await screen.findByText('Could not tell whether v1.4.0 is newer than the installed one. It is not offered for update.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /^Update to/ })).toBeNull();
  });

  it('keeps polling through an unknown unit read, then shows the completed result (#127 F2)', async () => {
    // The server's shape while the unit cannot be read: the unit is unknown and the new record reads unknown too.
    const unreadable = { ...IDLE_STATUS, update_unit: { state: 'unknown' }, record: { action: 'update', status: 'unknown', started: '2026-12-22T09:00:00Z', to: 'v1.4.0' } };
    const completed = { ...IDLE_STATUS, update_unit: { state: 'inactive' }, record: { action: 'update', status: 'completed', started: '2026-12-22T09:00:00Z', from: 'v1.3.0', to: 'v1.4.0', message: 'updated' } };
    let readsAfterLaunch = 0;
    const { calls } = renderPanel({
      'GET /api/v1/updates/status': () => {
        if (!calls.some((call) => call.key === 'POST /api/v1/updates/update')) {
          return json(IDLE_STATUS); // the baseline before the 202: no record
        }
        readsAfterLaunch += 1;
        // Two unreadable reads keep the launch waiting; the third read has the completed result.
        return json(readsAfterLaunch >= 3 ? completed : unreadable);
      },
      'GET /api/v1/updates/available': () => json(NEWER),
      'POST /api/v1/updates/update': () => json({ unit: 'autocontroller-update', started: true }, 202),
    });
    await userEvent.click(await screen.findByRole('button', { name: 'Update to v1.4.0' }));
    await userEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Start' }));
    expect(await screen.findByText(/Completed/, {}, { timeout: 8000 })).toBeTruthy();
    expect(readsAfterLaunch).toBeGreaterThanOrEqual(3);
  });

  it('shows the server reason for a 409 refusal', async () => {
    renderPanel({
      'GET /api/v1/updates/status': () => json(IDLE_STATUS),
      'GET /api/v1/updates/available': () => json(NEWER),
      'POST /api/v1/updates/update': () => json({ error: 'refused', detail: 'Refused: the runtime is not active.' }, 409),
    });
    await userEvent.click(await screen.findByRole('button', { name: 'Update to v1.4.0' }));
    await userEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Start' }));
    expect(await screen.findByText('Refused: the runtime is not active.')).toBeTruthy();
  });
});
