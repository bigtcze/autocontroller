import { useEffect, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { SESSION_QUERY_ROOT } from './queries';

/** Reconnect delays after an unavailable event or a stream error, in ms. The last value repeats. */
export const SESSION_BACKOFF_MS = [1_000, 2_000, 5_000, 10_000, 30_000];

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

/**
 * One EventSource to /api/v1/sessions/events for an open Sessions view (the pattern of OverviewPage, no new transport).
 * A notice with a sessionID invalidates that session's detail, messages and diff. A notice without one, or a connect
 * (the first `connected` event, or a reconnect), invalidates every session query, so a resync never shows stale rows.
 * `unavailable` or a stream error marks the view paused and reconnects with backoff; the reconnect then resyncs.
 * A 429 (too many streams) is seen only as a stream error, so it also backs off and retries instead of failing hard.
 * The stream closes on unmount.
 */
export function useSessionLive(): LiveState {
  const queryClient = useQueryClient();
  const [state, setState] = useState<LiveState>('connecting');

  useEffect(() => {
    if (typeof EventSource === 'undefined') {
      return;
    }
    let source: EventSource | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let attempt = 0;
    let stopped = false;

    const resyncAll = () => void queryClient.invalidateQueries({ queryKey: [...SESSION_QUERY_ROOT] });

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
          resyncAll();
          return;
        }
        if (notice.type === 'unavailable') {
          scheduleReconnect();
          return;
        }
        // A child's notice also changes its open parent's tree, so every session-detail query is invalidated (bounded
        // and cheap); the session's own messages and diff refresh with the notice's session.
        if (typeof notice.sessionID === 'string') {
          void queryClient.invalidateQueries({ queryKey: [...SESSION_QUERY_ROOT, 'messages', notice.sessionID] });
          void queryClient.invalidateQueries({ queryKey: [...SESSION_QUERY_ROOT, 'diff', notice.sessionID] });
        }
        void queryClient.invalidateQueries({ queryKey: [...SESSION_QUERY_ROOT, 'detail'] });
        void queryClient.invalidateQueries({ queryKey: [...SESSION_QUERY_ROOT, 'list'] });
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
    };
  }, [queryClient]);

  return state;
}
