import { useEffect, useMemo, useSyncExternalStore } from 'react';
import { api, unwrap, type SessionMessagesResponse } from './client';
import { coalesce, type Coalesced } from './sessionLive';

/** One message as the API returns it (its shape is read by the conversation view, see pages/conversation). */
export type TranscriptMessage = { [key: string]: unknown };

/** Messages per page: the newest page on open, each older page on "Load earlier", and each catch-up page. */
export const TRANSCRIPT_PAGE = 50;
/** Older pages read in one refresh while looking for the held messages. Past this, the view resets to the newest page. */
export const CATCH_UP_MAX_PAGES = 20;
/** Minimum gap between two transcript refreshes, in ms. A burst of notices during a turn costs one read, plus one more. */
export const TRANSCRIPT_REFRESH_MS = 500;
/**
 * Retry delays after a failed refresh, in ms. The last value repeats, so a view that keeps failing is re-read slowly
 * while mounted (not once, then stale until the next notice). A successful read resets the schedule.
 */
export const TRANSCRIPT_RETRY_MS = [2_000, 5_000, 15_000, 30_000];

export type TranscriptSnapshot = {
  /** Oldest first, one entry per message id (an id-less message is kept as it is). */
  items: TranscriptMessage[];
  /** The token for the next older page, or null when the start of the session is loaded. */
  olderCursor: string | null;
  /** The first read has not finished and nothing is held yet. */
  loading: boolean;
  /** A read for "Load earlier" is in flight. */
  loadingOlder: boolean;
  /** The last read (a refresh or an older page) failed. The held items stay on screen. */
  error: unknown;
};

const messageKey = (message: TranscriptMessage): unknown =>
  typeof message.id === 'string' && message.id !== '' ? message.id : message;

/** Unique messages in first-seen order; a later copy replaces the content of an earlier one, in place. */
function dedupe(list: TranscriptMessage[]): TranscriptMessage[] {
  const byKey = new Map<unknown, TranscriptMessage>();
  for (const message of list) {
    byKey.set(messageKey(message), message);
  }
  return [...byKey.values()];
}

async function fetchPage(sessionId: string, cursor: string | null): Promise<SessionMessagesResponse> {
  return unwrap<SessionMessagesResponse>(api.GET('/api/v1/sessions/{session_id}/messages', {
    params: { path: { session_id: sessionId }, query: { cursor: cursor ?? undefined, limit: TRANSCRIPT_PAGE } },
  }));
}

/**
 * The transcript of one session: the newest page, plus older pages on demand, merged by message id. A refresh reads the
 * newest page; when it does not overlap what is held (more than a page was missed), it keeps reading older pages
 * until it does, so missed messages appear exactly once. If that takes more than CATCH_UP_MAX_PAGES, the store resets
 * to the newest page and "Load earlier" reaches the rest. A failed read keeps the held items and records the error.
 */
export class TranscriptStore {
  private snapshot: TranscriptSnapshot = {
    items: [], olderCursor: null, loading: true, loadingOlder: false, error: null,
  };
  private readonly listeners = new Set<() => void>();
  private lane: Coalesced | null = null;
  private generation = 0;
  /** The pending retry after a failed refresh, and how many failures in a row it has answered. */
  private retryTimer: ReturnType<typeof setTimeout> | undefined;
  private failures = 0;
  /**
   * Bumped only when the older boundary moves (a reset, or a catch-up that reads past the held cursor): an older read in
   * flight across that change belongs to the old boundary and goes stale. A normal refresh keeps the boundary, so it
   * leaves an older read in flight valid.
   */
  private windowEpoch = 0;

  constructor(readonly sessionId: string) {}

  readonly subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  readonly getSnapshot = (): TranscriptSnapshot => this.snapshot;

  /** Starts the store: the first refresh. Called again after a StrictMode remount, so it is safe to repeat. */
  start() {
    this.generation += 1;
    this.lane?.dispose();
    this.cancelRetry();
    this.failures = 0;
    this.lane = coalesce(() => this.refreshNewest(), TRANSCRIPT_REFRESH_MS);
    this.lane.request();
  }

  /** Stops the store: no read completes into it afterwards, and no retry is left pending. */
  stop() {
    this.generation += 1;
    this.lane?.dispose();
    this.lane = null;
    this.cancelRetry();
  }

  /** Asks for a refresh. While a read is in flight this never cancels it (see coalesce). */
  refresh() {
    this.lane?.request();
  }

  private cancelRetry() {
    clearTimeout(this.retryTimer);
    this.retryTimer = undefined;
  }

  /**
   * After a failed refresh: one retry at the next delay of TRANSCRIPT_RETRY_MS (the last one repeats), unless a refresh
   * is requested first. A success or a stop cancels it. Never more than one retry is pending.
   */
  private scheduleRetry() {
    this.cancelRetry();
    const delay = TRANSCRIPT_RETRY_MS[Math.min(this.failures, TRANSCRIPT_RETRY_MS.length - 1)];
    this.failures += 1;
    const generation = this.generation;
    this.retryTimer = setTimeout(() => {
      this.retryTimer = undefined;
      if (generation === this.generation) {
        this.lane?.request(true);
      }
    }, delay);
  }

  /** Reads one older page and prepends it. A second call while one is in flight is ignored. */
  async loadOlder() {
    const { olderCursor, loadingOlder } = this.snapshot;
    if (olderCursor === null || loadingOlder) {
      return;
    }
    const generation = this.generation;
    const epoch = this.windowEpoch;
    this.set({ loadingOlder: true });
    try {
      const page = await fetchPage(this.sessionId, olderCursor);
      // A page from before a reset or a catch-up replaced the window is stale: it is discarded, with its cursor, so the
      // window and its cursor stay consistent (no gap, no duplicate).
      if (generation !== this.generation || this.windowEpoch !== epoch) {
        this.set({ loadingOlder: false });
        return;
      }
      this.set({ items: dedupe([...page.items, ...this.snapshot.items]), olderCursor: page.cursor ?? null,
        loadingOlder: false, error: null });
    } catch (error) {
      if (generation === this.generation && this.windowEpoch === epoch) {
        this.set({ loadingOlder: false, error });
      } else {
        this.set({ loadingOlder: false });
      }
    }
  }

  private async refreshNewest() {
    const generation = this.generation;
    try {
      const newest = await fetchPage(this.sessionId, null);
      const pages: TranscriptMessage[][] = [newest.items];
      const held = new Set(this.snapshot.items.map(messageKey));
      const overlaps = (items: TranscriptMessage[]) => items.some((message) => held.has(messageKey(message)));
      let cursor = newest.cursor ?? null;
      let overlap = held.size === 0 || overlaps(newest.items);
      for (let read = 1; !overlap && cursor !== null && read < CATCH_UP_MAX_PAGES; read += 1) {
        const older = await fetchPage(this.sessionId, cursor);
        if (generation !== this.generation) {
          return;
        }
        pages.unshift(older.items);
        cursor = older.cursor ?? null;
        overlap = overlaps(older.items);
      }
      if (generation !== this.generation) {
        return;
      }
      this.failures = 0;
      this.cancelRetry();
      const fetched = pages.flat();
      if (overlap) {
        // The held messages older than the fetched window stay in front; the window replaces their copies in place.
        // The older boundary moves only when nothing is held yet (the first read); otherwise it is kept.
        const window = new Set(fetched.map(messageKey));
        const before = this.snapshot.items.filter((message) => !window.has(messageKey(message)));
        const olderCursor = held.size === 0 ? newest.cursor ?? null : this.snapshot.olderCursor;
        if (olderCursor !== this.snapshot.olderCursor) {
          this.windowEpoch += 1;
        }
        this.set({ items: dedupe([...before, ...fetched]), olderCursor, loading: false, error: null });
      } else if (cursor === null) {
        // The whole session was read and nothing is held in common: the runtime's list is the truth.
        this.windowEpoch += 1;
        this.set({ items: dedupe(fetched), olderCursor: null, loading: false, error: null });
      } else {
        // The bound was reached: the view resets to the newest page, and "Load earlier" reads the rest.
        this.windowEpoch += 1;
        this.set({ items: dedupe(newest.items), olderCursor: newest.cursor ?? null, loading: false, error: null });
      }
    } catch (error) {
      if (generation === this.generation) {
        this.set({ loading: false, error });
        this.scheduleRetry();
      }
    }
  }

  private set(patch: Partial<TranscriptSnapshot>) {
    this.snapshot = { ...this.snapshot, ...patch };
    for (const listener of this.listeners) {
      listener();
    }
  }
}

/** The store of one session id: created on id change, started on mount, stopped on unmount or id change. */
export function useTranscriptStore(sessionId: string): TranscriptStore {
  const store = useMemo(() => new TranscriptStore(sessionId), [sessionId]);
  useEffect(() => {
    store.start();
    return () => store.stop();
  }, [store]);
  return store;
}

export function useTranscript(store: TranscriptStore): TranscriptSnapshot {
  return useSyncExternalStore(store.subscribe, store.getSnapshot);
}
