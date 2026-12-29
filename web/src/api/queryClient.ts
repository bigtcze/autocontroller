import { QueryCache, QueryClient } from '@tanstack/react-query';
import { ApiError } from './client';
import { endSignedInSession } from './queries';

/**
 * Any signed-in request that returns 401 means the session ended: the same teardown as sign-out, which sends the
 * router to login. Other errors stay with the query that failed so its view can show them.
 */
export function createQueryClient(): QueryClient {
  const queryClient: QueryClient = new QueryClient({
    queryCache: new QueryCache({
      onError: (error) => {
        if (error instanceof ApiError && error.status === 401) {
          endSignedInSession(queryClient);
        }
      },
    }),
    // Queries run even when the browser reports offline. The default ('online') pauses a query without an error, so a
    // retained healthy badge would stay on screen. 'always' makes the request fail, and its error view replaces the
    // retained data. Reconnect refetches stay on (they default to off with 'always').
    defaultOptions: { queries: { refetchOnWindowFocus: false, networkMode: 'always', refetchOnReconnect: true } },
  });
  return queryClient;
}
