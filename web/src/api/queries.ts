import { useMutation, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import { ApiError, apiFetch, type CsrfResponse, type EngramResponse, type ProjectsResponse, type RuntimeResponse,
  type SessionState, type SetupState, type StatusResponse } from './client';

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
    queryFn: () => apiFetch<SetupState>('/setup'),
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
    queryFn: async (): Promise<SessionState | null> => {
      try {
        return await apiFetch<SessionState>('/session');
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
      apiFetch<CsrfResponse>('/login', { method: 'POST', body: { password } }),
    onSuccess: (data) => {
      queryClient.setQueryData<SessionState>(queryKeys.session, { authenticated: true, csrf_token: data.csrf_token });
    },
  });
}

export function useSetup() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { token: string; password: string }) =>
      apiFetch<CsrfResponse>('/setup', { method: 'POST', body: input }),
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
    mutationFn: () => apiFetch<{ status: string }>('/logout', { method: 'POST', body: {}, csrfToken }),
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
      apiFetch<{ status: string }>('/password', { method: 'POST', body: input, csrfToken }),
  });
}

/** Polling interval for Overview data that the live event stream does not carry (and status while the stream is off). */
export const POLL_MS = 15_000;

/** Overview data: the real management API. Refetch interval is the fallback when the live event stream is off. */
export function useStatus(options: { refetchInterval?: number | false } = {}) {
  return useQuery({ queryKey: queryKeys.status, queryFn: () => apiFetch<StatusResponse>('/status'),
    refetchInterval: options.refetchInterval ?? false, retry: 1 });
}

export function useProjects() {
  return useQuery({ queryKey: queryKeys.projects, queryFn: () => apiFetch<ProjectsResponse>('/projects'), retry: 1 });
}

/** Engram is not part of the status snapshot, so it always polls. */
export function useEngram() {
  return useQuery({ queryKey: queryKeys.engram, queryFn: () => apiFetch<EngramResponse>('/engram'),
    refetchInterval: POLL_MS, retry: 1 });
}

export function useRuntime() {
  return useQuery({ queryKey: queryKeys.runtime, queryFn: () => apiFetch<RuntimeResponse>('/runtime'), retry: 0 });
}
