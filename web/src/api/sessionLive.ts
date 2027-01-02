import { useEffect, useRef, useState } from 'react';
import { useQueryClient, type QueryClient } from '@tanstack/react-query';
import { SESSION_QUERY_ROOT } from './queries';

/** Reconnect delays after an unavailable event or a stream error, in ms. The last value repeats. */
export const SESSION_BACKOFF_MS = [1_000, 2_000, 5_000, 10_000, 30_000];

/**
 * Minimum gap between two reads of one kind, in ms. The list, the detail (with its child tree) and the diff are the
 * costly reads, so they run slower than the transcript, which is refreshed by its own store (see ./transcript).
 */
export const SESSION_REFRESH_MS = { list: 2_000, detail: 2_000, diff: 3_000 } as const;

export type LiveState = 'connecting' | 'live' | 'paused';

/** Payload of one `session` event: a minimal notice (no conversation content). */
type SessionNotice = { type: string; sessionID?: string };

function parseNotice(data: unknown): SessionNotice | null {
  if (typeof data !== 'string') {
    return null;
  }
  try {
    const value: unknown = JSON.parse(data);
    return typeof value === 'object' && value !== null && typeof (value as { type?: unknown }).type === 'string'
      ? (value as SessionNotice)
      : null;
  } catch {
    return null;
  }
}

export type Coalesced = { request(now?: boolean): void; dispose(): void };

/**
 * Runs `read` at most once at a time and at most once per `minMs`. A request made while a read is in flight never
 * cancels it: it sets one trailing run, which starts when that read finishes. Any number of notices during one read
 * therefore cost that read plus at most one more, and the later read sees everything that came before it.
 */
export function coalesce(read: () => Promise<unknown>, minMs: number): Coalesced {
  let inFlight = false;
  let trailing = false;
  let disposed = false;
  let last = Number.NEGATIVE_INFINITY;
  let timer: ReturnType<typeof setTimeout> | undefined;

  const run = () => {
    timer = undefined;
    if (disposed) {
      return;
    }
    inFlight = true;
    last = Date.now();
    void read().catch(() => undefined).finally(() => {
      inFlight = false;
      if (trailing) {
        trailing = false;
        request();
      }
    });
  };

  /** `now` skips the minimum interval (a resync after a reconnect); it still never cancels an in-flight read. */
  function request(now = false) {
    if (disposed) {
      return;
    }
    if (inFlight) {
      trailing = true;
      return;
    }
    if (timer === undefined) {
      timer = setTimeout(run, now ? 0 : Math.max(0, last + minMs - Date.now()));
    }
  }

  return {
    request,
    dispose() {
      disposed = true;
      clearTimeout(timer);
    },
  };
}

/**
 * The react-query refreshes of one open view. Reads are `refetchQueries` with `cancelRefetch: false`: an in-flight read
 * is kept, and a notice that arrives meanwhile is served by the coalesced trailing read.
 */
function refreshers(queryClient: QueryClient) {
  const read = (key: readonly unknown[]) => queryClient.refetchQueries(
    { queryKey: key, type: 'active' }, { cancelRefetch: false },
  );
  const list = coalesce(() => read([...SESSION_QUERY_ROOT, 'list']), SESSION_REFRESH_MS.list);
  const detail = coalesce(() => read([...SESSION_QUERY_ROOT, 'detail']), SESSION_REFRESH_MS.detail);
  const diffs = new Map<string, Coalesced>();
  return {
    list,
    detail,
    /** A notice for one session refreshes its own diff (the lane is per session id). */
    diff(id: string) {
      let lane = diffs.get(id);
      if (!lane) {
        lane = coalesce(() => read([...SESSION_QUERY_ROOT, 'diff', id]), SESSION_REFRESH_MS.diff);
        diffs.set(id, lane);
      }
      lane.request();
    },
    /** A resync re-reads every diff; the lanes stay, so the next notice still coalesces. */
    resyncDiffs() {
      void read([...SESSION_QUERY_ROOT, 'diff']);
    },
    dispose() {
      list.dispose();
      detail.dispose();
      for (const lane of diffs.values()) {
        lane.dispose();
      }
    },
  };
}

/**
 * Callbacks of an open view. `onSessionNotice` gets the id of a notice's session (the view decides whether it is its
 * own). `onResync` runs when the stream connects, the first time or after a reconnect: the view re-reads its data.
 */
export type SessionLiveHandlers = {
  onSessionNotice?: (sessionID: string) => void;
  onResync?: () => void;
};

/**
 * One EventSource to /api/v1/sessions/events for an open Sessions view (the pattern of OverviewPage, no new transport).
 * A notice refreshes the list and the detail (a child's notice changes its open parent's tree) and the notice's diff,
 * through coalesced reads that never cancel an in-flight read. `connected` (the first, or a reconnect) resyncs
 * everything. `unavailable` or a stream error marks the view paused and reconnects with backoff. A 429 (too many
 * streams) is seen only as a stream error, so it also backs off and retries. The stream closes on unmount.
 */
export function useSessionLive(handlers: SessionLiveHandlers = {}): LiveState {
  const queryClient = useQueryClient();
  const [state, setState] = useState<LiveState>('connecting');
  const latest = useRef(handlers);
  latest.current = handlers;

  useEffect(() => {
    if (typeof EventSource === 'undefined') {
      return;
    }
    let source: EventSource | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let attempt = 0;
    let stopped = false;
    const refresh = refreshers(queryClient);

    // `unavailable` is usually followed by the server closing the stream, which fires onerror too: one timer only.
    const scheduleReconnect = () => {
      source?.close();
      source = null;
      setState('paused');
      if (timer !== undefined) {
        clearTimeout(timer);
      }
      const delay = SESSION_BACKOFF_MS[Math.min(attempt, SESSION_BACKOFF_MS.length - 1)];
      attempt += 1;
      timer = setTimeout(connect, delay);
    };

    const connect = () => {
      if (stopped) {
        return;
      }
      source = new EventSource('/api/v1/sessions/events');
      // The server sends every item as `event: session`; the kind is the `type` field of the JSON payload.
      source.addEventListener('session', (event) => {
        const notice = parseNotice((event as MessageEvent).data);
        if (!notice) {
          return;
        }
        if (notice.type === 'connected') {
          attempt = 0;
          setState('live');
          refresh.list.request(true);
          refresh.detail.request(true);
          refresh.resyncDiffs();
          latest.current.onResync?.();
          return;
        }
        if (notice.type === 'unavailable') {
          scheduleReconnect();
          return;
        }
        if (typeof notice.sessionID === 'string') {
          latest.current.onSessionNotice?.(notice.sessionID);
          refresh.diff(notice.sessionID);
        }
        refresh.detail.request();
        refresh.list.request();
      });
      source.onerror = () => {
        // A closed stream (server end, 429 or a dropped connection) reconnects with backoff.
        scheduleReconnect();
      };
    };

    connect();
    return () => {
      stopped = true;
      if (timer !== undefined) {
        clearTimeout(timer);
      }
      source?.close();
      refresh.dispose();
    };
  }, [queryClient]);

  return state;
}
