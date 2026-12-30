import { describe, expect, it } from 'vitest';
import { ApiError } from './client';
import { holdStartupError } from './queries';

/** A query result shaped like TanStack's: the fields the hold reads. */
type Result = { error: unknown; isError: boolean; isPending: boolean; isFetching: boolean; data: unknown; isLoadingError: boolean };

function errored(code: string): Result {
  return { error: new ApiError(503, code, 'x'), isError: true, isPending: false, isFetching: false, data: undefined, isLoadingError: true };
}
/** TanStack's reset of an errored query with no data for a refetch: pending, error null, fetching. */
const RESET: Result = { error: null, isError: false, isPending: true, isFetching: true, data: undefined, isLoadingError: false };
const SUCCESS: Result = { error: null, isError: false, isPending: false, isFetching: false, data: { ok: true }, isLoadingError: false };

describe('holdStartupError (#288 review B)', () => {
  it('holds a startup 503 through the refetch reset: error kept, not pending', () => {
    const held = { current: null };
    holdStartupError(errored('runtime_unavailable'), held);
    const out = holdStartupError(RESET, held);
    expect(out.isPending).toBe(false);
    expect(out.isError).toBe(true);
    expect(out.error).toBeInstanceOf(ApiError);
    expect((out.error as ApiError).code).toBe('runtime_unavailable');
  });

  it('does not hold a non-startup error: the reset shows as a normal load, not the alert', () => {
    const held = { current: null };
    holdStartupError(errored('not_found'), held);
    const out = holdStartupError(RESET, held);
    expect(out.isPending).toBe(true);
    expect(out.isError).toBe(false);
  });

  it('a recovery (success) clears the hold, so no held error flashes after it', () => {
    const held = { current: null };
    holdStartupError(errored('memory_unavailable'), held);
    holdStartupError(SUCCESS, held);
    expect(held.current).toBeNull();
    const after = holdStartupError(RESET, held);
    expect(after.isError).toBe(false);
  });

  it('a different error replaces the held one, so the page shows the real error', () => {
    const held = { current: null };
    holdStartupError(errored('runtime_unavailable'), held);
    const real = errored('internal_error');
    const out = holdStartupError(real, held);
    expect(out.error).toBe(real.error);
    expect(held.current).toBeNull();
  });

  it('a held error with data already present is not held (the data path is a normal read)', () => {
    const held = { current: null };
    holdStartupError(errored('runtime_unavailable'), held);
    const withData: Result = { ...RESET, data: { stale: true } };
    const out = holdStartupError(withData, held);
    expect(out.isPending).toBe(true);
  });
});
