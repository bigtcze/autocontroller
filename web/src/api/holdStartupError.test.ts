import { describe, expect, it } from 'vitest';
import { ApiError } from './client';
import { holdStartupError } from './queries';

/** A query result shaped like TanStack's: the fields the hold reads. */
type Result = {
  error: unknown; isError: boolean; isPending: boolean; isFetching: boolean; data: unknown; isLoadingError: boolean;
  errorUpdatedAt: number;
};

const KEY_A = ['memory', 'list', 'a'] as const;
const KEY_B = ['memory', 'list', 'b'] as const;

function errored(code: string): Result {
  return {
    error: new ApiError(503, code, 'x'), isError: true, isPending: false, isFetching: false, data: undefined,
    isLoadingError: true, errorUpdatedAt: 1,
  };
}
/** TanStack's reset of an errored query with no data for a refetch: pending, error null, fetching. */
const RESET: Result = {
  error: null, isError: false, isPending: true, isFetching: true, data: undefined, isLoadingError: false, errorUpdatedAt: 1,
};
const SUCCESS: Result = {
  error: null, isError: false, isPending: false, isFetching: false, data: { ok: true }, isLoadingError: false, errorUpdatedAt: 2,
};
/** A brand-new key with no cache: pending, not fetched before, never errored (`errorUpdatedAt` 0). */
const NEW_KEY: Result = {
  error: null, isError: false, isPending: true, isFetching: true, data: undefined, isLoadingError: false, errorUpdatedAt: 0,
};

describe('holdStartupError (#288 review B)', () => {
  it('holds a startup 503 through the refetch reset: error kept, not pending', () => {
    const held = { current: null };
    holdStartupError(errored('runtime_unavailable'), KEY_A, held);
    const out = holdStartupError(RESET, KEY_A, held);
    expect(out.isPending).toBe(false);
    expect(out.isError).toBe(true);
    expect(out.error).toBeInstanceOf(ApiError);
    expect((out.error as ApiError).code).toBe('runtime_unavailable');
  });

  it('does not hold a non-startup error: the reset shows as a normal load, not the alert', () => {
    const held = { current: null };
    holdStartupError(errored('not_found'), KEY_A, held);
    const out = holdStartupError(RESET, KEY_A, held);
    expect(out.isPending).toBe(true);
    expect(out.isError).toBe(false);
  });

  it('a recovery (success) clears the hold, so no held error flashes after it', () => {
    const held = { current: null };
    holdStartupError(errored('memory_unavailable'), KEY_A, held);
    holdStartupError(SUCCESS, KEY_A, held);
    expect(held.current).toBeNull();
    const after = holdStartupError(RESET, KEY_A, held);
    expect(after.isError).toBe(false);
  });

  it('a different error replaces the held one, so the page shows the real error', () => {
    const held = { current: null };
    holdStartupError(errored('runtime_unavailable'), KEY_A, held);
    const real = errored('internal_error');
    const out = holdStartupError(real, KEY_A, held);
    expect(out.error).toBe(real.error);
    expect(held.current).toBeNull();
  });

  it('a held error with data already present is not held (the data path is a normal read)', () => {
    const held = { current: null };
    holdStartupError(errored('runtime_unavailable'), KEY_A, held);
    const withData: Result = { ...RESET, data: { stale: true } };
    const out = holdStartupError(withData, KEY_A, held);
    expect(out.isPending).toBe(true);
  });

  it('a held error never shows for a different query key (a new Memory filter or session)', () => {
    const held = { current: null };
    holdStartupError(errored('memory_unavailable'), KEY_A, held);
    // The page moves to key B: its first load is a reset of a never-errored key, so nothing is held for it.
    const out = holdStartupError(NEW_KEY, KEY_B, held);
    expect(out.isError).toBe(false);
    expect(out.isPending).toBe(true);
  });
});

describe('holdStartupError with placeholder data (#288 review, rule 8)', () => {
  it('holds a same-key startup error while keepPreviousData shows placeholder rows during the refetch', () => {
    const held = { current: null };
    holdStartupError(errored('memory_unavailable'), KEY_A, held);
    // The refetch of the same key keeps the previous rows as placeholder data (isPlaceholderData), with no error.
    const placeholder = { ...RESET, data: { rows: [1] }, isPlaceholderData: true, isPending: false, isFetching: true };
    const out = holdStartupError(placeholder, KEY_A, held);
    expect(out.isError).toBe(true);
    expect((out.error as ApiError).code).toBe('memory_unavailable');
    expect(out.data).toBeUndefined();
  });

  it('a placeholder for another key is not a hold for this key', () => {
    const held = { current: null };
    holdStartupError(errored('memory_unavailable'), KEY_A, held);
    const placeholder = { ...RESET, data: { rows: [1] }, isPlaceholderData: true, isPending: false, isFetching: true };
    const out = holdStartupError(placeholder, KEY_B, held);
    expect(out.isError).toBe(false);
  });
});
