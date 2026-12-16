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
    defaultOptions: { queries: { refetchOnWindowFocus: false } },
  });
  return queryClient;
}
