import { describe, expect, it } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { useRestartWait } from './StateViews';
import type { StatusResponse } from '../api/client';

// A restart in progress: a startup 503 is a wait while the apply record says applying and the wait is pending.
const RESTARTING = {
  version: '1',
  controller: { running: false, health: 'unknown', unit: { state: 'activating' } },
  runtime: { live: false, health: 'unknown', unit: { state: 'activating' } },
  web: { unit: { state: 'active' } },
  drain: { requested: false },
  pending: { config: false, roles: false, providers: false },
  apply: { record: { status: 'applying', message: 'applying', at: 't1' }, unit: { state: 'activating' }, wait: 'pending' },
  projects: {},
} as unknown as StatusResponse;

// The restart is over: the services are ready and the record has settled (no wait).
const DONE = {
  ...RESTARTING,
  controller: { running: true, health: 'healthy', unit: { state: 'active' } },
  runtime: { live: true, health: 'healthy', unit: { state: 'active' } },
  apply: { record: { status: 'applied', message: 'Applied 1 change.', at: 't1' }, unit: { state: 'inactive' }, wait: 'expired' },
} as unknown as StatusResponse;

function wrapperFor(client: QueryClient) {
  return ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

describe('useRestartWait keeps the waiting line until the falling-edge recheck settles (#288 item 5)', () => {
  it('after the wait ends, the recheck runs once and the line holds until it settles, then clears', async () => {
    const client = new QueryClient();
    client.setQueryData(['status'], RESTARTING);
    let finish: () => void = () => undefined;
    let rechecks = 0;
    const recheck = () => {
      rechecks += 1;
      return new Promise<void>((resolve) => { finish = resolve; });
    };
    const { result } = renderHook(
      ({ code }: { code: string | null }) => useRestartWait(code, recheck),
      { wrapper: wrapperFor(client), initialProps: { code: 'runtime_unavailable' as string | null } },
    );
    expect(result.current).toBe(true);

    // The services become ready: the wait ends. The falling-edge recheck starts at once, and the line still shows.
    await act(async () => {
      client.setQueryData(['status'], DONE);
      await Promise.resolve();
    });
    expect(rechecks).toBe(1);
    expect(result.current).toBe(true);

    // The recheck settles: now the line clears, and it did not run again.
    await act(async () => { finish(); await Promise.resolve(); await Promise.resolve(); });
    expect(result.current).toBe(false);
    expect(rechecks).toBe(1);
  });
});
