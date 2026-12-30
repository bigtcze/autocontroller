import { describe, expect, it } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { useRestartWait } from './StateViews';
import { ApiError, type StatusResponse } from '../api/client';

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

describe('useRestartWait keeps the waiting line until the falling-edge recheck settles (#288)', () => {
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

    // The first recheck may only have joined an older request: a second one starts after it, and the line holds.
    await act(async () => { finish(); });
    expect(rechecks).toBe(2);
    expect(result.current).toBe(true);

    await act(async () => { finish(); });
    expect(result.current).toBe(false);
    expect(rechecks).toBe(2);
  });

  it('a read refused before readiness and answered after it does not leave the query on its error', async () => {
    const client = new QueryClient();
    client.setQueryData(['status'], RESTARTING);
    const refused = new ApiError(503, 'runtime_unavailable', 'x');
    let ready = false;
    let reads = 0;
    let answerLate: () => void = () => undefined;
    const read = () => {
      reads += 1;
      if (ready) {
        return Promise.resolve('rows');
      }
      // The first read is refused at once; the second stays in flight until after readiness is seen.
      return reads === 1 ? Promise.reject(refused)
        : new Promise<string>((_resolve, reject) => { answerLate = () => reject(refused); });
    };
    const { result } = renderHook(() => {
      const query = useQuery({ queryKey: ['late'], queryFn: read, retry: false });
      useRestartWait('runtime_unavailable', () => query.refetch());
      return query;
    }, { wrapper: wrapperFor(client) });
    await waitFor(() => expect(result.current.isError).toBe(true));
    act(() => { void result.current.refetch(); });

    ready = true;
    await act(async () => { client.setQueryData(['status'], DONE); });
    await act(async () => { answerLate(); });
    await waitFor(() => expect(result.current.data).toBe('rows'));
  });

  it('ends at once, with no extra read, when the failure is no longer a startup one', async () => {
    const client = new QueryClient();
    client.setQueryData(['status'], RESTARTING);
    let rechecks = 0;
    const { result, rerender } = renderHook(
      ({ code }: { code: string | null }) => useRestartWait(code, () => { rechecks += 1; }),
      { wrapper: wrapperFor(client), initialProps: { code: 'runtime_unavailable' as string | null } },
    );
    expect(result.current).toBe(true);

    // The read succeeded, or it now fails for an unrelated reason: there is nothing left to wait for.
    await act(async () => { rerender({ code: null }); });
    expect(result.current).toBe(false);
    expect(rechecks).toBe(0);
  });
});
