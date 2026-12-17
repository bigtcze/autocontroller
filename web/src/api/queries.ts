import { useMutation, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import { ApiError, api, csrfHeaders, unwrap, type CsrfResponse, type EngramResponse, type ProjectsResponse,
  type RuntimeResponse, type SessionState, type SetupState, type StatusResponse } from './client';

export const queryKeys = {
  setup: ['setup'] as const,
  session: ['session'] as const,
  status: ['status'] as const,
  projects: ['projects'] as const,
  engram: ['engram'] as const,
  runtime: ['runtime'] as const,
};

/** The first-run state. Setup is needed before login; it never requires a session. */
export function useSetupState() {
  return useQuery({
    queryKey: queryKeys.setup,
    queryFn: ({ signal }) => unwrap<SetupState>(api.GET('/api/v1/setup', { signal })),
    retry: false,
  });
}

/**
 * Session check. 401 means signed out, which is a normal state here, not an error to retry: the router sends the
 * user to login. Other failures stay errors so the UI can show them.
 */
export function useSession() {
  return useQuery({
    queryKey: queryKeys.session,
    queryFn: async ({ signal }): Promise<SessionState | null> => {
      try {
        return await unwrap<SessionState>(api.GET('/api/v1/session', { signal }));
      } catch (error) {
        if (error instanceof ApiError && error.status === 401) {
          return null;
        }
        throw error;
      }
    },
    retry: false,
    staleTime: 60_000,
  });
}

/**
 * The one way a signed-in session ends on the client (explicit sign-out and a 401 from any signed-in request).
 * It drops the signed-in cached data so no stale view survives re-login, and keeps the session query observed so
 * the gate re-renders the login screen.
 */
export function endSignedInSession(queryClient: QueryClient) {
  queryClient.removeQueries({
    predicate: (query) => query.queryKey[0] !== queryKeys.setup[0] && query.queryKey[0] !== queryKeys.session[0],
  });
  queryClient.setQueryData<SessionState | null>(queryKeys.session, null);
}

export function useLogin() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (password: string) =>
      unwrap<CsrfResponse>(api.POST('/api/v1/login', { body: { password } })),
    onSuccess: (data) => {
      queryClient.setQueryData<SessionState>(queryKeys.session, { authenticated: true, csrf_token: data.csrf_token });
    },
  });
}

export function useSetup() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { token: string; password: string }) =>
      unwrap<CsrfResponse>(api.POST('/api/v1/setup', { body: input })),
    onSuccess: (data) => {
      queryClient.setQueryData<SessionState>(queryKeys.session, { authenticated: true, csrf_token: data.csrf_token });
      queryClient.setQueryData<SetupState>(queryKeys.setup, { required: false });
    },
  });
}

/**
 * Sign-out. The session ends only when the server confirms it (or says it already ended, 401). A failed request
 * keeps the user signed in, because the session cookie may still be valid; the caller shows the error.
 */
export function useLogout(csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    // Logout has no request body. The server still requires application/json on every mutation (edge check), and
    // openapi-fetch sets no Content-Type without a body, so csrfHeaders adds it explicitly.
    mutationFn: () => unwrap<{ status: string }>(api.POST('/api/v1/logout', { headers: csrfHeaders('POST', csrfToken) })),
    onSuccess: () => endSignedInSession(queryClient),
    onError: (error) => {
      if (error instanceof ApiError && error.status === 401) {
        endSignedInSession(queryClient);
      }
    },
  });
}

export function usePasswordChange(csrfToken: string | null) {
  return useMutation({
    mutationFn: (input: { current_password: string; new_password: string }) =>
      unwrap<{ status: string }>(api.POST('/api/v1/password', { body: input, headers: csrfHeaders('POST', csrfToken) })),
  });
}

/** Polling interval for Overview data that the live event stream does not carry (and status while the stream is off). */
export const POLL_MS = 15_000;

/** Overview data: the real management API. Refetch interval is the fallback when the live event stream is off. */
export function useStatus(options: { refetchInterval?: number | false } = {}) {
  return useQuery({
    queryKey: queryKeys.status,
    queryFn: ({ signal }) => unwrap<StatusResponse>(api.GET('/api/v1/status', { signal })),
    refetchInterval: options.refetchInterval ?? false,
    retry: 1,
  });
}

export function useProjects() {
  return useQuery({
    queryKey: queryKeys.projects,
    queryFn: ({ signal }) => unwrap<ProjectsResponse>(api.GET('/api/v1/projects', { signal })),
    retry: 1,
  });
}

/** Engram is not part of the status snapshot, so it always polls. */
export function useEngram() {
  return useQuery({
    queryKey: queryKeys.engram,
    queryFn: ({ signal }) => unwrap<EngramResponse>(api.GET('/api/v1/engram', { signal })),
    refetchInterval: POLL_MS,
    retry: 1,
  });
}

export function useRuntime() {
  return useQuery({
    queryKey: queryKeys.runtime,
    queryFn: ({ signal }) => unwrap<RuntimeResponse>(api.GET('/api/v1/runtime', { signal })),
    retry: 0,
  });
}
