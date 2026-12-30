import { describe, expect, it } from 'vitest';
import { renderHook } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { useStartupWaiting } from './applyState';
import type { StatusResponse } from './client';

// A restart in progress: the apply unit runs inside the server window, so a startup 503 is a wait.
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

function wrapperFor(client: QueryClient) {
  return ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

describe('useStartupWaiting reads the status only when it is current (#288 review, item 4)', () => {
  it('an errored status refetch keeps its retained data, so the view does not wait on a stale snapshot', async () => {
    const client = new QueryClient();
    client.setQueryData(['status'], RESTARTING);
    // The latest status read failed: the retained snapshot is not current.
    await client.getQueryCache().find({ queryKey: ['status'] })!.setState({
      ...client.getQueryCache().find({ queryKey: ['status'] })!.state,
      status: 'error',
      error: new Error('status unavailable'),
      fetchStatus: 'idle',
    });
    const { result } = renderHook(() => useStartupWaiting('runtime_unavailable'), { wrapper: wrapperFor(client) });
    expect(result.current).toBe(false);
  });

  it('a current, successful status read still waits for a startup 503 during the restart', () => {
    const client = new QueryClient();
    client.setQueryData(['status'], RESTARTING);
    const { result } = renderHook(() => useStartupWaiting('runtime_unavailable'), { wrapper: wrapperFor(client) });
    expect(result.current).toBe(true);
  });
});
