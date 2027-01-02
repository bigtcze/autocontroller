import { afterEach, describe, expect, it, vi } from 'vitest';
import { TranscriptStore, CATCH_UP_MAX_PAGES, TRANSCRIPT_PAGE, TRANSCRIPT_RETRY_MS } from './transcript';
import { json } from '../test/render';

/** A message with a stable id, so ordering and de-duplication can be checked. */
const msg = (n: number) => ({ id: `msg_${String(n).padStart(4, '0')}`, type: 'assistant', content: [] });
type Msg = ReturnType<typeof msg>;

/**
 * Serves the messages route from `history()` (read at each call, so a test can grow the session). The newest page is
 * the last TRANSCRIPT_PAGE messages; a cursor is the index of the next older message, so pages never overlap or skip.
 */
function serve(history: () => Msg[]) {
  const calls: string[] = [];
  vi.stubGlobal('fetch', vi.fn(async (request: Request) => {
    const url = new URL(request.url);
    calls.push(url.search);
    const all = history();
    const cursor = url.searchParams.get('cursor');
    const end = cursor === null ? all.length : Number(cursor);
    const start = Math.max(0, end - TRANSCRIPT_PAGE);
    return json({ items: all.slice(start, end), cursor: start > 0 ? String(start) : null, truncated: start > 0 });
  }));
  return { calls };
}

async function settled(store: TranscriptStore) {
  await vi.waitFor(() => expect(store.getSnapshot().loading).toBe(false));
}

describe('TranscriptStore', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('reads the newest page on start and keeps the older cursor for "Load earlier"', async () => {
    const all = Array.from({ length: 120 }, (_, i) => msg(i));
    serve(() => all);
    const store = new TranscriptStore('ses_a');
    store.start();
    await settled(store);
    const snap = store.getSnapshot();
    expect(snap.items).toHaveLength(TRANSCRIPT_PAGE);
    expect(snap.items[0].id).toBe(msg(70).id);
    expect(snap.olderCursor).not.toBeNull();
    store.stop();
  });

  it('merges an older page without duplicates and keeps ascending order', async () => {
    const all = Array.from({ length: 120 }, (_, i) => msg(i));
    serve(() => all);
    const store = new TranscriptStore('ses_a');
    store.start();
    await settled(store);
    await store.loadOlder();
    const ids = store.getSnapshot().items.map((m) => m.id);
    expect(new Set(ids).size).toBe(ids.length);
    expect(ids).toEqual([...ids].sort());
    expect(ids).toEqual(all.slice(20).map((m) => m.id));
    store.stop();
  });

  it('catches up a missed burst larger than a page: missed messages appear exactly once', async () => {
    let all = Array.from({ length: 30 }, (_, i) => msg(i));
    const { calls } = serve(() => all);
    const store = new TranscriptStore('ses_a');
    store.start();
    await settled(store);
    expect(store.getSnapshot().items).toHaveLength(30);

    // 120 new messages arrive while the reader is away: more than a page.
    all = Array.from({ length: 150 }, (_, i) => msg(i));
    const before = calls.length;
    store.refresh();
    await vi.waitFor(() => expect(store.getSnapshot().items).toHaveLength(150));
    const ids = store.getSnapshot().items.map((m) => m.id);
    expect(new Set(ids).size).toBe(150);
    expect(ids).toEqual(all.map((m) => m.id));
    expect(calls.length - before).toBeGreaterThan(1);
    store.stop();
  });

  it('resets to the newest page when the bound is hit, and "Load earlier" reaches the rest', async () => {
    const big = Array.from({ length: TRANSCRIPT_PAGE * (CATCH_UP_MAX_PAGES + 5) }, (_, i) => msg(i));
    let all = big.slice(0, TRANSCRIPT_PAGE);
    serve(() => all);
    const store = new TranscriptStore('ses_a');
    store.start();
    await settled(store);
    all = big;
    store.refresh();
    await vi.waitFor(() => expect(store.getSnapshot().items.at(-1)?.id).toBe(big.at(-1)?.id));
    expect(store.getSnapshot().items).toHaveLength(TRANSCRIPT_PAGE);
    expect(store.getSnapshot().olderCursor).not.toBeNull();
    store.stop();
  });

  it('reconnecting while reading earlier messages, after more than a page was missed, keeps each message once and matches the session', async () => {
    // The reader holds the newest page and has read one older page; the stream is away while two full pages arrive.
    let all = Array.from({ length: TRANSCRIPT_PAGE * 2 }, (_, i) => msg(i));
    serve(() => all);
    const store = new TranscriptStore('ses_a');
    store.start();
    await settled(store);
    await store.loadOlder();
    expect(store.getSnapshot().items).toHaveLength(TRANSCRIPT_PAGE * 2);

    all = Array.from({ length: TRANSCRIPT_PAGE * 4 }, (_, i) => msg(i));
    // The reconnect resyncs the transcript (onResync -> refresh), and the later notices trigger more refreshes.
    store.refresh();
    store.refresh();
    await vi.waitFor(() => expect(store.getSnapshot().items).toHaveLength(TRANSCRIPT_PAGE * 4));
    const ids = store.getSnapshot().items.map((m) => m.id);
    expect(new Set(ids).size).toBe(ids.length);
    expect(ids).toEqual(all.map((m) => m.id));
    store.stop();
  });

  it('an older page that resolves after a reset is discarded, so the window has no gap and no stale cursor', async () => {
    const big = Array.from({ length: TRANSCRIPT_PAGE * 3 }, (_, i) => msg(i));
    let all = big;
    const pending: (() => void)[] = [];
    let hold = false;
    vi.stubGlobal('fetch', vi.fn(async (request: Request) => {
      const url = new URL(request.url);
      const cursor = url.searchParams.get('cursor');
      const end = cursor === null ? all.length : Number(cursor);
      const start = Math.max(0, end - TRANSCRIPT_PAGE);
      const body = json({ items: all.slice(start, end), cursor: start > 0 ? String(start) : null, truncated: start > 0 });
      // An older page (a cursor read) waits until the test releases it: that is the race.
      if (cursor !== null && hold) {
        await new Promise<void>((resolve) => pending.push(resolve));
      }
      return body;
    }));
    const store = new TranscriptStore('ses_a');
    store.start();
    await settled(store);
    const oldCursor = store.getSnapshot().olderCursor;
    expect(oldCursor).not.toBeNull();

    hold = true;
    const older = store.loadOlder();
    // The older read must reach the network and be held before the reset, or the race is not exercised.
    await vi.waitFor(() => expect(pending).toHaveLength(1));
    // While the older page is in flight, the session grows past the catch-up bound, so the refresh resets the window to
    // the newest page: the held messages no longer overlap the bounded read (the reset path in refreshNewest).
    all = Array.from({ length: TRANSCRIPT_PAGE * (CATCH_UP_MAX_PAGES + 3) }, (_, i) => msg(i));
    hold = false;
    store.refresh();
    await vi.waitFor(() => expect(store.getSnapshot().items.at(-1)?.id).toBe(all.at(-1)?.id));
    const window = store.getSnapshot();
    expect(window.items).toHaveLength(TRANSCRIPT_PAGE);
    // Now the stale older page is released: it must not be merged into the new window.
    pending.forEach((release) => release());
    await older;
    const after = store.getSnapshot();
    expect(after.items.map((m) => m.id)).toEqual(window.items.map((m) => m.id));
    expect(after.olderCursor).toBe(window.olderCursor);
    expect(after.loadingOlder).toBe(false);
    store.stop();
  });

  it('an older page that resolves after a normal refresh is applied: the boundary did not move', async () => {
    let all = Array.from({ length: TRANSCRIPT_PAGE * 3 }, (_, i) => msg(i));
    const pending: (() => void)[] = [];
    let hold = false;
    vi.stubGlobal('fetch', vi.fn(async (request: Request) => {
      const url = new URL(request.url);
      const cursor = url.searchParams.get('cursor');
      const end = cursor === null ? all.length : Number(cursor);
      const start = Math.max(0, end - TRANSCRIPT_PAGE);
      const body = json({ items: all.slice(start, end), cursor: start > 0 ? String(start) : null, truncated: start > 0 });
      if (cursor !== null && hold) {
        await new Promise<void>((resolve) => pending.push(resolve));
      }
      return body;
    }));
    const store = new TranscriptStore('ses_a');
    store.start();
    await settled(store);
    hold = true;
    const older = store.loadOlder();
    await vi.waitFor(() => expect(pending).toHaveLength(1));
    // Two new messages arrive: a normal refresh overlaps the held window and keeps the older boundary.
    all = Array.from({ length: all.length + 2 }, (_, i) => msg(i));
    hold = false;
    store.refresh();
    await vi.waitFor(() => expect(store.getSnapshot().items.at(-1)?.id).toBe(all.at(-1)?.id));
    pending.forEach((release) => release());
    await older;
    const after = store.getSnapshot();
    // The older page (messages 50..99, cursor 50) is prepended to the refreshed window (100..151): the "Load earlier"
    // click was not dropped, and the window is 50..151 in order with no gap or duplicate.
    expect(after.items.map((m) => m.id)).toEqual(all.slice(TRANSCRIPT_PAGE).map((m) => m.id));
    expect(after.items).toHaveLength(TRANSCRIPT_PAGE + 2 + TRANSCRIPT_PAGE);
    expect(after.olderCursor).toBe(String(TRANSCRIPT_PAGE));
    expect(after.loadingOlder).toBe(false);
    store.stop();
  });

  it('a failed refresh keeps the shown transcript and records the error', async () => {
    const all = Array.from({ length: 30 }, (_, i) => msg(i));
    let fail = false;
    vi.stubGlobal('fetch', vi.fn(async () => {
      if (fail) {
        return new Response('{}', { status: 503 });
      }
      return json({ items: all, cursor: null, truncated: false });
    }));
    const store = new TranscriptStore('ses_a');
    store.start();
    await settled(store);
    const shown = store.getSnapshot().items;
    fail = true;
    store.refresh();
    await vi.waitFor(() => expect(store.getSnapshot().error).not.toBeNull());
    expect(store.getSnapshot().items).toBe(shown);
    store.stop();
  });

  it('a failed refresh is retried with a bounded delay, and a later success clears the error', async () => {
    vi.useFakeTimers();
    try {
      const all = Array.from({ length: 30 }, (_, i) => msg(i));
      let failures = 2;
      const fetchMock = vi.fn(async () => {
        if (failures > 0) {
          failures -= 1;
          return new Response('{}', { status: 503 });
        }
        return json({ items: all, cursor: null, truncated: false });
      });
      vi.stubGlobal('fetch', fetchMock);
      const store = new TranscriptStore('ses_a');
      store.start();
      // The first read fails (no notice needed): the retry is scheduled, then fails too, then succeeds.
      await vi.waitFor(() => expect(store.getSnapshot().error).not.toBeNull());
      const reads = () => fetchMock.mock.calls.length;
      const before = reads();
      await vi.advanceTimersByTimeAsync(TRANSCRIPT_RETRY_MS[0]);
      expect(reads()).toBeGreaterThan(before);
      await vi.advanceTimersByTimeAsync(TRANSCRIPT_RETRY_MS[1]);
      await vi.waitFor(() => expect(store.getSnapshot().error).toBeNull());
      expect(store.getSnapshot().items).toHaveLength(30);
      store.stop();
    } finally {
      vi.useRealTimers();
    }
  });

  it('a retry that is still failing keeps retrying slowly, and stop cancels the pending retry', async () => {
    vi.useFakeTimers();
    try {
      const fetchMock = vi.fn(async () => new Response('{}', { status: 503 }));
      vi.stubGlobal('fetch', fetchMock);
      const store = new TranscriptStore('ses_a');
      store.start();
      await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
      // Every delay of the schedule, with the last one repeating: the reads keep coming while mounted.
      for (const delay of [...TRANSCRIPT_RETRY_MS, TRANSCRIPT_RETRY_MS[TRANSCRIPT_RETRY_MS.length - 1]]) {
        await vi.advanceTimersByTimeAsync(delay + 1);
      }
      expect(fetchMock.mock.calls.length).toBeGreaterThan(TRANSCRIPT_RETRY_MS.length);
      store.stop();
      const settledCount = fetchMock.mock.calls.length;
      await vi.advanceTimersByTimeAsync(TRANSCRIPT_RETRY_MS[TRANSCRIPT_RETRY_MS.length - 1] * 4);
      expect(fetchMock.mock.calls.length).toBe(settledCount);
    } finally {
      vi.useRealTimers();
    }
  });
});
