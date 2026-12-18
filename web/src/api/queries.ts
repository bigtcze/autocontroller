import { useMutation, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import { ApiError, api, csrfHeaders, unwrap, type CsrfResponse, type EngramResponse, type ProjectsResponse,
  type ProviderConfigResponse, type ProviderOauthStart, type ProviderOauthState, type ProviderWrite,
  type ModelsResponse, type McpConfigResponse, type McpListResponse, type McpTestResponse, type McpToolsResponse,
  type McpWriteResponse, type Provider, type ProvidersResponse, type RolesResponse, type RuntimeResponse, type Schemas,
  type SessionState, type SetupState, type StatusResponse } from './client';

export const queryKeys = {
  setup: ['setup'] as const,
  session: ['session'] as const,
  status: ['status'] as const,
  projects: ['projects'] as const,
  engram: ['engram'] as const,
  runtime: ['runtime'] as const,
  providers: ['providers'] as const,
  providerConfig: ['provider-config'] as const,
  models: ['models'] as const,
  roles: ['roles'] as const,
  mcp: ['mcp'] as const,
  mcpConfig: ['mcp-config'] as const,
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

// ---- AI providers. Every mutation invalidates the provider list and the advanced JSON document, so no screen keeps
// a stale view after a change. Secret values never enter the query cache: key mutations take the key as a variable
// that the caller clears, and the response is a status only.

/** Provider list (the runtime catalog). 503 runtime_unavailable is a retryable error, never an empty list. */
export function useProviders() {
  return useQuery({
    queryKey: queryKeys.providers,
    queryFn: ({ signal }) => unwrap<ProvidersResponse>(api.GET('/api/v1/providers', { signal })),
    retry: false,
  });
}

/**
 * One integration by id (GET providers/{id}). The provider list hides MCP integrations, but this route does not, so an
 * MCP server's `integration_id` can reuse the provider OAuth flow. Loaded only when the caller asks (enabled).
 */
export function useProviderDetail(providerId: string, enabled: boolean) {
  return useQuery({
    queryKey: ['provider-detail', providerId],
    queryFn: ({ signal }) => unwrap<Provider>(api.GET('/api/v1/providers/{provider_id}', {
      params: { path: { provider_id: providerId } },
      signal,
    })),
    enabled,
    retry: false,
  });
}

/** Advanced JSON: the providers object, with secrets redacted by the server. Loaded only when the disclosure opens. */
export function useProviderConfig(enabled: boolean) {
  return useQuery({
    queryKey: queryKeys.providerConfig,
    queryFn: ({ signal }) => unwrap<ProviderConfigResponse>(api.GET('/api/v1/provider-config', { signal })),
    enabled,
    retry: false,
  });
}

/**
 * Mutations whose variables carry a key or a pasted OAuth code. With gcTime 0 TanStack drops a settled mutation from
 * the MutationCache at once; `reset()` alone only detaches the observer, and the cache keeps the variables for gcTime.
 */
const SECRET_MUTATION = { gcTime: 0 } as const;

/** Refreshes everything a provider change can alter. Shared by the mutations and the OAuth completion path. */
export function invalidateProviders(queryClient: QueryClient) {
  void queryClient.invalidateQueries({ queryKey: queryKeys.providers });
  void queryClient.invalidateQueries({ queryKey: queryKeys.providerConfig });
}

export function useConnectKey(providerId: string, csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    ...SECRET_MUTATION,
    mutationFn: (input: { key: string; label?: string | null; answer?: Record<string, unknown> | null }) =>
      unwrap<Schemas['ProviderStatusOut']>(api.POST('/api/v1/providers/{provider_id}/key', {
        params: { path: { provider_id: providerId } },
        body: input,
        headers: csrfHeaders('POST', csrfToken),
      })),
    onSuccess: () => invalidateProviders(queryClient),
  });
}

export function useStartOauth(providerId: string, csrfToken: string | null) {
  return useMutation({
    mutationFn: (input: { method: string; label?: string | null; answer?: Record<string, unknown> | null }) =>
      unwrap<ProviderOauthStart>(api.POST('/api/v1/providers/{provider_id}/oauth', {
        params: { path: { provider_id: providerId } },
        body: input,
        headers: csrfHeaders('POST', csrfToken),
      })),
  });
}

/**
 * Polls one OAuth attempt every OAUTH_POLL_MS until it is terminal. The poll stops on a terminal status, on a failed
 * poll (the panel shows the error with retry and cancel), and once `deadlineMs` has passed (see oauthDeadlineMs).
 */
export function useOauthStatus(providerId: string, attemptId: string | null, deadlineMs: number | null) {
  return useQuery({
    queryKey: ['provider-oauth', providerId, attemptId],
    queryFn: ({ signal }) => unwrap<ProviderOauthState>(api.GET('/api/v1/providers/{provider_id}/oauth/{attempt}', {
      params: { path: { provider_id: providerId, attempt: attemptId ?? '' } },
      signal,
    })),
    enabled: attemptId !== null,
    retry: false,
    refetchInterval: (state) => {
      if (state.state.status === 'error') {
        return false;
      }
      const status = state.state.data?.status;
      if (status !== undefined && status !== 'pending') {
        return false;
      }
      return deadlineMs !== null && Date.now() >= deadlineMs ? false : OAUTH_POLL_MS;
    },
  });
}

/** Bounded poll interval for a pending OAuth attempt. */
export const OAUTH_POLL_MS = 2_000;

/** Longest poll when the runtime gives no expiry: polling always ends. */
export const OAUTH_MAX_POLL_MS = 15 * 60_000;

/**
 * The attempt's deadline in epoch milliseconds: its expiry when given, otherwise OAUTH_MAX_POLL_MS after the start.
 * The runtime sends `time.expires` in milliseconds (OpenCode uses Date.now()); a value below 1e12 is read as seconds.
 */
export function oauthDeadlineMs(expires: unknown, startedAt: number): number {
  if (typeof expires === 'number' && Number.isFinite(expires) && expires > 0) {
    return expires < 1e12 ? expires * 1000 : expires;
  }
  return startedAt + OAUTH_MAX_POLL_MS;
}

export function useCompleteOauth(providerId: string, attemptId: string, csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    ...SECRET_MUTATION,
    mutationFn: (code: string) =>
      unwrap<Schemas['ProviderStatusOut']>(api.POST('/api/v1/providers/{provider_id}/oauth/{attempt}/complete', {
        params: { path: { provider_id: providerId, attempt: attemptId } },
        body: { code },
        headers: csrfHeaders('POST', csrfToken),
      })),
    onSuccess: () => invalidateProviders(queryClient),
  });
}

export function useCancelOauth(providerId: string, attemptId: string, csrfToken: string | null) {
  return useMutation({
    mutationFn: () =>
      unwrap<Schemas['ProviderStatusOut']>(api.DELETE('/api/v1/providers/{provider_id}/oauth/{attempt}', {
        params: { path: { provider_id: providerId, attempt: attemptId } },
        headers: csrfHeaders('DELETE', csrfToken),
      })),
  });
}

export function useConnectExternal(providerId: string, csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { method: string; label?: string | null; answer?: Record<string, unknown> | null }) =>
      unwrap<Schemas['ProviderStatusOut']>(api.POST('/api/v1/providers/{provider_id}/external', {
        params: { path: { provider_id: providerId } },
        body: input,
        headers: csrfHeaders('POST', csrfToken),
      })),
    onSuccess: () => invalidateProviders(queryClient),
  });
}

export function useDisconnect(providerId: string, csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (credential: string) =>
      unwrap<Schemas['ProviderStatusOut']>(api.DELETE('/api/v1/providers/{provider_id}/connections/{credential}', {
        params: { path: { provider_id: providerId, credential } },
        headers: csrfHeaders('DELETE', csrfToken),
      })),
    onSuccess: () => invalidateProviders(queryClient),
  });
}

/**
 * Known and custom provider write. The caller builds the body; `keep_credentials` is set only when the user confirms
 * it, so a `false` is never sent as an implicit confirmation.
 */
export function useSaveProvider(providerId: string, csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: Schemas['ProviderPutIn']) =>
      unwrap<ProviderWrite>(api.PUT('/api/v1/providers/{provider_id}', {
        params: { path: { provider_id: providerId } },
        body,
        headers: csrfHeaders('PUT', csrfToken),
      })),
    onSuccess: () => invalidateProviders(queryClient),
  });
}

export function useDeleteProvider(providerId: string, csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => unwrap<ProviderWrite>(api.DELETE('/api/v1/providers/{provider_id}', {
      params: { path: { provider_id: providerId } },
      headers: csrfHeaders('DELETE', csrfToken),
    })),
    onSuccess: () => invalidateProviders(queryClient),
  });
}

export function useDiscoverModels(providerId: string, csrfToken: string | null) {
  return useMutation({
    mutationFn: () => unwrap<Schemas['ProviderModelsOut']>(api.POST('/api/v1/providers/{provider_id}/models/discover', {
      params: { path: { provider_id: providerId } },
      headers: csrfHeaders('POST', csrfToken),
    })),
  });
}

// ---- model catalog and native roles (issue #122). The catalog is read from the persisted cache; refresh asks the
// runtime. A catalog write also changes the provider list (model ids), so it refetches both.

export function useModels() {
  return useQuery({
    queryKey: queryKeys.models,
    queryFn: ({ signal }) => unwrap<ModelsResponse>(api.GET('/api/v1/models', { signal })),
    retry: false,
  });
}

export function useRefreshModels(csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => unwrap<Schemas['ModelsRefreshOut']>(api.POST('/api/v1/models/refresh', {
      headers: csrfHeaders('POST', csrfToken),
    })),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: queryKeys.models }),
  });
}

/** Saves one custom or alias model of a custom provider (PUT). Refetches the catalog and the provider list. */
export function useSaveProviderModel(providerId: string, csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ modelId, body }: { modelId: string; body: Schemas['ProviderModelIn'] }) =>
      unwrap<ProviderWrite>(api.PUT('/api/v1/providers/{provider_id}/models/{model_id}', {
        params: { path: { provider_id: providerId, model_id: modelId } },
        body,
        headers: csrfHeaders('PUT', csrfToken),
      })),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.models });
      invalidateProviders(queryClient);
    },
  });
}

/** Removes one custom model (DELETE). A 409 refused means a role or the default model still uses it. */
export function useDeleteProviderModel(providerId: string, csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (modelId: string) => unwrap<ProviderWrite>(api.DELETE('/api/v1/providers/{provider_id}/models/{model_id}', {
      params: { path: { provider_id: providerId, model_id: modelId } },
      headers: csrfHeaders('DELETE', csrfToken),
    })),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.models });
      invalidateProviders(queryClient);
    },
  });
}

export function useRoles() {
  return useQuery({
    queryKey: queryKeys.roles,
    queryFn: ({ signal }) => unwrap<RolesResponse>(api.GET('/api/v1/roles', { signal })),
    retry: false,
  });
}

/** Saves one role (PUT {model, variant}). The server checks the model against the catalog and the variant against it. */
export function useSaveRole(csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ role, body }: { role: string; body: Schemas['RoleIn'] }) =>
      unwrap<RolesResponse>(api.PUT('/api/v1/roles/{role}', {
        params: { path: { role } },
        body,
        headers: csrfHeaders('PUT', csrfToken),
      })),
    onSuccess: (data) => {
      queryClient.setQueryData<RolesResponse>(queryKeys.roles, data);
      void queryClient.invalidateQueries({ queryKey: queryKeys.status });
    },
  });
}

/** Returns one role to the runtime default (DELETE). */
export function useClearRole(csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (role: string) => unwrap<RolesResponse>(api.DELETE('/api/v1/roles/{role}', {
      params: { path: { role } },
      headers: csrfHeaders('DELETE', csrfToken),
    })),
    onSuccess: (data) => {
      queryClient.setQueryData<RolesResponse>(queryKeys.roles, data);
      void queryClient.invalidateQueries({ queryKey: queryKeys.status });
    },
  });
}

export function useSaveProviderConfig(csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: Schemas['ProviderConfigIn']) =>
      unwrap<ProviderConfigResponse>(api.PUT('/api/v1/provider-config', { body, headers: csrfHeaders('PUT', csrfToken) })),
    onSuccess: () => invalidateProviders(queryClient),
  });
}

// ---- MCP servers (issue #123). Every write refetches the list: the runtime picks a changed server up within a few
// seconds, so the first refetch may still show the old status. Writes never change the provider list.

/** MCP list: the managed servers with runtime status. A runtime that is down still lists the config (runtime_error). */
export function useMcp() {
  return useQuery({
    queryKey: queryKeys.mcp,
    queryFn: ({ signal }) => unwrap<McpListResponse>(api.GET('/api/v1/mcp', { signal })),
    retry: false,
  });
}

function invalidateMcp(queryClient: QueryClient) {
  void queryClient.invalidateQueries({ queryKey: queryKeys.mcp });
  void queryClient.invalidateQueries({ queryKey: queryKeys.mcpConfig });
}

/**
 * Creates or replaces one native server (PUT). The body is the whole entry; placeholders restore stored values. An
 * Exa / Context7 key travels in the body, so the settled mutation is dropped from the cache at once (as for keys).
 */
export function useSaveMcp(csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    ...SECRET_MUTATION,
    mutationFn: ({ name, entry }: { name: string; entry: Schemas['McpIn'] }) =>
      unwrap<McpWriteResponse>(api.PUT('/api/v1/mcp/{name}', {
        params: { path: { name } },
        body: entry,
        headers: csrfHeaders('PUT', csrfToken),
      })),
    onSuccess: () => invalidateMcp(queryClient),
  });
}

/** Deletes one native server (DELETE). */
export function useDeleteMcp(csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (name: string) => unwrap<Schemas['McpDeletedOut']>(api.DELETE('/api/v1/mcp/{name}', {
      params: { path: { name } },
      headers: csrfHeaders('DELETE', csrfToken),
    })),
    onSuccess: () => invalidateMcp(queryClient),
  });
}

/** Tools one server exposes (GET). Loaded on demand only, never on the list. */
export function useMcpTools(name: string) {
  return useMutation({
    mutationFn: () => unwrap<McpToolsResponse>(api.GET('/api/v1/mcp/{name}/tools', {
      params: { path: { name } },
    })),
  });
}

/** Connects one enabled server now and reports its status (POST). */
export function useTestMcp(name: string, csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => unwrap<McpTestResponse>(api.POST('/api/v1/mcp/{name}/test', {
      params: { path: { name } },
      headers: csrfHeaders('POST', csrfToken),
    })),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: queryKeys.mcp }),
  });
}

/** The advanced JSON document (mcp object) with its revision. Loaded only when the disclosure opens. */
export function useMcpConfig(enabled: boolean) {
  return useQuery({
    queryKey: queryKeys.mcpConfig,
    queryFn: ({ signal }) => unwrap<McpConfigResponse>(api.GET('/api/v1/mcp-config', { signal })),
    enabled,
    retry: false,
  });
}

/** Replaces the whole mcp object with revision CAS (PUT). A stale revision is 409 conflict. */
export function useSaveMcpConfig(csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: Schemas['McpConfigIn']) =>
      unwrap<McpConfigResponse>(api.PUT('/api/v1/mcp-config', { body, headers: csrfHeaders('PUT', csrfToken) })),
    onSuccess: () => invalidateMcp(queryClient),
  });
}
