import { describe, expect, it, vi, afterEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import { useRecheckWhile } from './StateViews';
import { LIVE_POLL_MS } from '../api/queries';

afterEach(() => {
  vi.useRealTimers();
});

describe('useRecheckWhile never starts a recheck over one in flight (#288 review, rule 9)', () => {
  it('a slow recheck is not restarted by the next tick: it runs once until it settles', async () => {
    vi.useFakeTimers();
    let calls = 0;
    let finish: () => void = () => undefined;
    const recheck = vi.fn(() => {
      calls += 1;
      return new Promise<void>((resolve) => { finish = resolve; });
    });
    renderHook(() => useRecheckWhile(true, recheck));
    // Three ticks while the first recheck is still in flight: a cancelling refetch would start a new one each tick.
    await act(async () => { vi.advanceTimersByTime(LIVE_POLL_MS * 3); });
    expect(calls).toBe(1);
    // It settles, then the next tick may start a new one.
    await act(async () => { finish(); await Promise.resolve(); });
    await act(async () => { vi.advanceTimersByTime(LIVE_POLL_MS); });
    expect(calls).toBe(2);
  });

  it('a recheck that resolves on each tick keeps the normal cadence', async () => {
    vi.useFakeTimers();
    const recheck = vi.fn(() => Promise.resolve());
    renderHook(() => useRecheckWhile(true, recheck));
    // Each tick runs after the previous recheck has settled (its promise is flushed), as in the browser.
    for (let tick = 0; tick < 3; tick += 1) {
      await act(async () => { vi.advanceTimersByTime(LIVE_POLL_MS); await Promise.resolve(); await Promise.resolve(); });
    }
    expect(recheck.mock.calls.length).toBe(3);
  });
});
