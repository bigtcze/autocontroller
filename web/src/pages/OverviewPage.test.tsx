import { describe, expect, it } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import { App } from '../App';
import { mockApi, json, renderApp } from '../test/render';

const SIGNED_IN = {
  'GET /api/v1/setup': () => json({ required: false }),
  'GET /api/v1/session': () => json({ authenticated: true, csrf_token: 'csrf-1' }),
  'GET /api/v1/projects': () => json({ projects: [] }),
  'GET /api/v1/runtime': () => json({ version: '2.5.1', live: true }),
  'GET /api/v1/providers': () => json({ providers: [] }),
  'GET /api/v1/settings': () => json({ revision: 'rev-1', config: { projects: [] } }),
  'GET /api/v1/roles': () => json({ roles: {} }),
};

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

describe('Overview shows a real Engram problem after a settled Apply (#288 item 1)', () => {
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
    engram = { state: 'degraded', problems: ['Engram database is unreadable.'], notes: [], evidence: 'current' };
    const shown = await screen.findByText('Engram database is unreadable.', {}, { timeout: 20000 });
    expect(shown).toBeTruthy();
    expect(screen.queryByText(/starting after Apply/)).toBeNull();
  }, 30000);
});
