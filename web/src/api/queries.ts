import { useRef } from 'react';
import { keepPreviousData, useInfiniteQuery, useMutation, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import { acceptApply, markApplyNeeded, markIfPending, restartRelevant, settledFrom, STAMP_KEY, currentSaveSeq } from './applyState';
import { ApiError, api, csrfHeaders, unwrap, type CsrfResponse, type EngramResponse, type ProjectsResponse,
  type ProviderConfigResponse, type ProviderOauthStart, type ProviderOauthState, type ProviderWrite,
  type ModelsResponse, type McpConfigResponse, type McpListResponse, type McpTestResponse, type McpToolsResponse,
  type McpWriteResponse, type Provider, type ProvidersResponse, type RolesResponse, type RuntimeResponse, type Schemas,
  type SessionState, type SetupState, type StatusResponse, type GithubStatus, type GithubConnect, type GithubAttempt,
  type GithubRepositories, type GithubProjects, type OnboardingState, type OnboardingLaunch, type BacklogResponse,
  type RecoveryResponse, type ReleasesResponse, type GithubReleasesResponse, type SettingsResponse,
  type ApplyLaunch, type UpdatesStatusResponse, type UpdatesAvailableResponse, type UpdateLaunch,
  type DiagnosticsResponse, type RecoveryRequestResponse, type SessionListResponse,
  type SessionDetailResponse, type SessionMessagesResponse, type SessionDiffResponse, type TroubleshootingResponse,
  type LogsResponse, type MemoryDeletedResponse, type MemoryDetailResponse, type MemoryEdit, type MemoryListResponse,
  type MemoryStatus, type OmoEffectiveResponse, type OmoSettingsResponse } from './client';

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
  omoSettings: ['omo-settings'] as const,
  omoEffective: ['omo-effective'] as const,
  mcp: ['mcp'] as const,
  mcpConfig: ['mcp-config'] as const,
  github: ['github'] as const,
  onboarding: ['onboarding'] as const,
  releases: ['releases'] as const,
  settings: ['settings'] as const,
};

/** The runtime-backed and memory reads an Apply restart makes answer 503 until the service is ready. */
export const STARTUP_CODES = new Set(['runtime_unavailable', 'runtime_not_ready', 'memory_unavailable']);

/**
 * Holds a startup-class error (a 503 from a service that is starting after Apply) across a recheck.
 *
 * TanStack resets an errored query with no data to `pending` (error null, isError false) for each refetch. Every page
 * shows `isPending` as a loader and `isError` as the error, so a recheck would swap the waiting line for a loader and
 * unmount its interval. The hold keeps the startup error while the refetch runs: `error` and `isError` stay, and
 * `isPending` is false, so the page keeps its ErrorState. Only startup codes are held, and only while fetching with no
 * data.
 *
 * The hold belongs to one query key: `held` stores the key with the error, and it is used only for that same key. A
 * different key (another Memory filter or page, another session) never shows the previous key's error.
 */
export function holdStartupError<T extends { error: unknown; isError: boolean; isPending: boolean; isFetching: boolean;
  data: unknown; isPlaceholderData?: boolean }>(
  result: T,
  queryKey: readonly unknown[],
  held: { current: { key: string; error: ApiError } | null },
): T {
  const key = JSON.stringify(queryKey);
  if (result.isError && result.error instanceof ApiError && STARTUP_CODES.has(result.error.code)) {
    held.current = { key, error: result.error };
    return result;
  }
  const kept = held.current;
  if (kept !== null && kept.key === key && !result.isError && result.isFetching
    && (result.data === undefined || result.isPlaceholderData === true)) {
    // The reset of a refetch for the same key: keep the held error on screen. `isPending` is false: no loader. Placeholder
    // rows (keepPreviousData) belong to another key, so they are dropped too.
    return { ...result, data: undefined, error: kept.error, isError: true, isPending: false, isLoadingError: true, isPlaceholderData: false } as T;
  }
  // Another key, a success, a different error, or no refetch in progress: the hold ends.
  held.current = null;
  return result;
}

/**
 * The query's result with a startup error held across its recheck (see holdStartupError). Each read hook passes its
 * result and query key: the hook is not called inside a callback, and the hold is per key.
 */
function useHeld<T extends { error: unknown; isError: boolean; isPending: boolean; isFetching: boolean; data: unknown }>(
  result: T, queryKey: readonly unknown[],
): T {
  const held = useRef<{ key: string; error: ApiError } | null>(null);
  return holdStartupError(result, queryKey, held);
}

/** Poll interval for a GitHub connect attempt, onboarding and a recovery request while they are pending. */
export const LIVE_POLL_MS = 2_000;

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

/** Polling interval for status, projects and Engram, including while the live event stream is open. */
export const POLL_MS = 15_000;

/** Overview data: the real management API. Each page chooses the refetch interval. */
export function useStatus(options: {
  refetchInterval?: number | false | ((status: StatusResponse | undefined) => number | false);
} = {}) {
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: queryKeys.status,
    // The save sequence at the moment this read starts is stamped on the snapshot, so a read that started before a save
    // cannot establish the apply cover. A save changes the stamp, so an identical body still becomes a new object.
    queryFn: async ({ signal }) => {
      const seq = currentSaveSeq(queryClient);
      const snapshot = await unwrap<StatusResponse>(api.GET('/api/v1/status', { signal }));
      return { ...snapshot, [STAMP_KEY]: seq };
    },
    refetchInterval: (query) => (typeof options.refetchInterval === 'function'
      ? options.refetchInterval(query.state.data)
      : options.refetchInterval ?? false),
    retry: 1,
  });
}

export function useProjects(options: { refetchInterval?: number | false } = {}) {
  return useQuery({
    queryKey: queryKeys.projects,
    queryFn: ({ signal }) => unwrap<ProjectsResponse>(api.GET('/api/v1/projects', { signal })),
    refetchInterval: options.refetchInterval ?? false,
    retry: 1,
  });
}

/**
 * Engram is not part of the status snapshot, so it polls while enabled: every POLL_MS, or every LIVE_POLL_MS while an Apply
 * restart is in progress, so Engram readiness shows promptly after Apply (#288).
 */
export function useEngram(options: { enabled?: boolean } = {}) {
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: queryKeys.engram,
    queryFn: ({ signal }) => unwrap<EngramResponse>(api.GET('/api/v1/engram', { signal })),
    enabled: options.enabled ?? true,
    refetchInterval: () => (restartRelevant(queryClient.getQueryData<StatusResponse>(queryKeys.status),
      queryClient.isMutating({ mutationKey: ['apply'] }) > 0, settledFrom(queryClient)) ? LIVE_POLL_MS : POLL_MS),
    retry: 1,
  });
}

export function useRuntime() {
  return useHeld(useQuery({
    queryKey: queryKeys.runtime,
    queryFn: ({ signal }) => unwrap<RuntimeResponse>(api.GET('/api/v1/runtime', { signal })),
    retry: 0,
    refetchInterval: runtimeWarmingPoll,
  }), queryKeys.runtime);
}

// ---- AI providers. Every mutation invalidates the provider list and the advanced JSON document, so no screen keeps
// a stale view after a change. Secret values never enter the query cache: key mutations take the key as a variable
// that the caller clears, and the response is a status only.

/**
 * The poll interval for a runtime-backed read that a restart can leave in error: POLL_MS while the last answer was a
 * 503 the runtime sends while it starts (runtime_unavailable, runtime_not_ready), otherwise no poll. TanStack re-reads
 * this on every state change, so the poll stops on the first success and does not run for other errors (#301).
 */
export function runtimeWarmingPoll(query: { state: { error: unknown } }): number | false {
  const error = query.state.error;
  return error instanceof ApiError && (error.code === 'runtime_unavailable' || error.code === 'runtime_not_ready')
    ? POLL_MS
    : false;
}

/**
 * Provider list (the runtime catalog). 503 runtime_unavailable and runtime_not_ready are retryable, never an empty list:
 * while the runtime restarts after activation the list polls until it answers (#301).
 */
export function useProviders() {
  return useHeld(useQuery({
    queryKey: queryKeys.providers,
    queryFn: ({ signal }) => unwrap<ProvidersResponse>(api.GET('/api/v1/providers', { signal })),
    retry: false,
    refetchInterval: runtimeWarmingPoll,
  }), queryKeys.providers);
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
  // A provider change can set pending.providers, so the status (and the Apply bar that reads it) refreshes too.
  void queryClient.invalidateQueries({ queryKey: queryKeys.status });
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
    onSuccess: (write) => {
      markIfPending(queryClient, write);
      invalidateProviders(queryClient);
    },
  });
}

export function useDeleteProvider(providerId: string, csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => unwrap<ProviderWrite>(api.DELETE('/api/v1/providers/{provider_id}', {
      params: { path: { provider_id: providerId } },
      headers: csrfHeaders('DELETE', csrfToken),
    })),
    onSuccess: (write) => {
      markIfPending(queryClient, write);
      invalidateProviders(queryClient);
    },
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
    onSuccess: (write) => {
      markIfPending(queryClient, write);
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
    onSuccess: (write) => {
      markIfPending(queryClient, write);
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
      markApplyNeeded(queryClient);
      queryClient.setQueryData<RolesResponse>(queryKeys.roles, data);
      void queryClient.invalidateQueries({ queryKey: queryKeys.status });
    },
  });
}

/** The effective OMO configuration per role, with the saved-but-not-applied state (issue #346). Read-only. */
export function useOmoEffective() {
  return useQuery({
    queryKey: queryKeys.omoEffective,
    queryFn: ({ signal }) => unwrap<OmoEffectiveResponse>(api.GET('/api/v1/omo-effective', { signal })),
    retry: false,
  });
}

/** The operator settings file: its values, or the reason it is refused (the UI offers reset from there). */
export function useOmoSettings() {
  return useQuery({
    queryKey: queryKeys.omoSettings,
    queryFn: ({ signal }) => unwrap<OmoSettingsResponse>(api.GET('/api/v1/omo-settings', { signal })),
    retry: false,
  });
}

/**
 * Saves the operator settings (PUT). A save is pending until Apply restarts the runtime. `revision` is the one the
 * client loaded: a stale one is a 409 conflict, and the stored document is reloaded so the next save starts from it.
 */
export function useSaveOmoSettings(csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ revision, settings }: { revision: string; settings: Record<string, unknown> }) =>
      unwrap<OmoSettingsResponse>(api.PUT('/api/v1/omo-settings', {
        body: { revision, settings },
        headers: csrfHeaders('PUT', csrfToken),
      })),
    onSuccess: (data) => {
      markApplyNeeded(queryClient);
      queryClient.setQueryData<OmoSettingsResponse>(queryKeys.omoSettings, data);
      void queryClient.invalidateQueries({ queryKey: queryKeys.omoEffective });
      void queryClient.invalidateQueries({ queryKey: queryKeys.status });
    },
    onError: (error) => reloadOnConflict(queryClient, error),
  });
}

/** Removes the operator settings file (DELETE): the explicit reset that makes an invalid file startable again. */
export function useResetOmoSettings(csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (revision: string) => unwrap<OmoSettingsResponse>(api.DELETE('/api/v1/omo-settings', {
      body: { revision },
      headers: csrfHeaders('DELETE', csrfToken),
    })),
    onSuccess: (data) => {
      markApplyNeeded(queryClient);
      queryClient.setQueryData<OmoSettingsResponse>(queryKeys.omoSettings, data);
      void queryClient.invalidateQueries({ queryKey: queryKeys.omoEffective });
      void queryClient.invalidateQueries({ queryKey: queryKeys.status });
    },
    onError: (error) => reloadOnConflict(queryClient, error),
  });
}

/** A conflict means the file changed since it was read: reload the stored document and the effective view. */
function reloadOnConflict(queryClient: QueryClient, error: unknown) {
  if (error instanceof ApiError && error.code === 'conflict') {
    void queryClient.invalidateQueries({ queryKey: queryKeys.omoSettings });
    void queryClient.invalidateQueries({ queryKey: queryKeys.omoEffective });
  }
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
      markApplyNeeded(queryClient);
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
    onSuccess: (write) => {
      markIfPending(queryClient, write);
      invalidateProviders(queryClient);
    },
  });
}

// ---- MCP servers (issue #123). Every write refetches the list: the runtime connects a changed server within a few
// seconds, so the first refetch may still show the old status. An agent reaches a server added while the runtime runs
// only after a restart (issue #359): the write does not mark Apply needed, so the Apply bar stays hidden. Writes never
// change the provider list.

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

// ---- GitHub connect, onboarding (#124). The connect attempt and onboarding are polled while pending; the GitHub
// status is refetched when an attempt completes, so the connect panel and the onboarding form see the new state.

export function useGithub() {
  return useQuery({
    queryKey: queryKeys.github,
    queryFn: ({ signal }) => unwrap<GithubStatus>(api.GET('/api/v1/github', { signal })),
    retry: false,
  });
}

/** Starts a connect. Returns `connected` or a device code to show; the caller then polls the attempt. */
export function useStartGithubConnect(csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => unwrap<GithubConnect>(api.POST('/api/v1/github/connect', { headers: csrfHeaders('POST', csrfToken) })),
    onSuccess: (data) => {
      if (data.status === 'connected') {
        void queryClient.invalidateQueries({ queryKey: queryKeys.github });
      }
    },
  });
}

/** One connect attempt, polled every LIVE_POLL_MS while pending. A completed attempt refetches the GitHub status. */
export function useGithubAttempt(attemptId: string | null) {
  return useQuery({
    queryKey: ['github-attempt', attemptId],
    queryFn: ({ signal }) => unwrap<GithubAttempt>(api.GET('/api/v1/github/connect/{attempt}', {
      params: { path: { attempt: attemptId ?? '' } },
      signal,
    })),
    enabled: attemptId !== null,
    retry: false,
    refetchInterval: (state) => (state.state.data?.status === 'pending' ? LIVE_POLL_MS : false),
  });
}

export function useCancelGithubConnect(attemptId: string, csrfToken: string | null) {
  return useMutation({
    mutationFn: () => unwrap<GithubAttempt>(api.DELETE('/api/v1/github/connect/{attempt}', {
      params: { path: { attempt: attemptId } },
      headers: csrfHeaders('DELETE', csrfToken),
    })),
  });
}

/** Repositories the signed-in account can onboard. Loaded when the onboarding form opens. */
export function useGithubRepositories(enabled: boolean) {
  return useQuery({
    queryKey: ['github-repositories'],
    queryFn: ({ signal }) => unwrap<GithubRepositories>(api.GET('/api/v1/github/repositories', { signal })),
    enabled,
    retry: false,
  });
}

/** Projects of one owner, for the onboarding Project choice. Loaded once an owner is known. */
export function useGithubProjects(owner: string | null) {
  return useQuery({
    queryKey: ['github-projects', owner],
    queryFn: ({ signal }) => unwrap<GithubProjects>(api.GET('/api/v1/github/projects', {
      params: { query: { owner: owner ?? '' } },
      signal,
    })),
    enabled: owner !== null,
    retry: false,
  });
}

/** The latest onboarding record and its unit. Polled while a run is running. */
export function useOnboarding() {
  return useQuery({
    queryKey: queryKeys.onboarding,
    queryFn: ({ signal }) => unwrap<OnboardingState>(api.GET('/api/v1/onboarding', { signal })),
    refetchInterval: (state) => (state.state.data?.record?.status === 'running' ? LIVE_POLL_MS : false),
    retry: false,
  });
}

/** Starts onboarding for one repository (POST). The caller sends only the explicit consent it collected. */
export function useStartOnboarding(csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: Schemas['OnboardingIn']) =>
      unwrap<OnboardingLaunch>(api.POST('/api/v1/onboarding', { body, headers: csrfHeaders('POST', csrfToken) })),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: queryKeys.onboarding }),
  });
}

// ---- project detail, recovery, releases and settings (#124). Diagnostics are read-only; recovery is a POST that the
// UI polls while pending. Settings writes use revision compare-and-set (409 means reload).

/** Read-only diagnostics for one project (no confirmation: nothing changes). Loaded on demand. */
export function useDiagnostics(name: string, enabled: boolean) {
  return useQuery({
    queryKey: ['diagnostics', name],
    queryFn: ({ signal }) => unwrap<DiagnosticsResponse>(api.GET('/api/v1/projects/{name}/diagnostics', {
      params: { path: { name } },
      signal,
    })),
    enabled,
    retry: false,
  });
}

/** Recovery state for one project: the pending request and the latest result. Polled while a request is pending. */
export function useRecovery(name: string) {
  return useQuery({
    queryKey: ['recovery', name],
    queryFn: ({ signal }) => unwrap<RecoveryResponse>(api.GET('/api/v1/projects/{name}/recovery', {
      params: { path: { name } },
      signal,
    })),
    refetchInterval: (state) => (state.state.data?.pending ? LIVE_POLL_MS : false),
    retry: false,
  });
}

/** Requests recovery of one project (POST). The caller confirms first; the request is queued for the controller. */
export function useRequestRecovery(name: string, csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => unwrap<RecoveryRequestResponse>(api.POST('/api/v1/projects/{name}/recovery', {
      params: { path: { name } },
      headers: csrfHeaders('POST', csrfToken),
    })),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['recovery', name] });
      void queryClient.invalidateQueries({ queryKey: queryKeys.status });
    },
  });
}

/** Backlog of one project: a live GitHub read, so it is never cached across visits (503 github_unavailable). */
export function useBacklog(name: string) {
  return useQuery({
    queryKey: ['backlog', name],
    queryFn: ({ signal }) => unwrap<BacklogResponse>(api.GET('/api/v1/projects/{name}/backlog', {
      params: { path: { name } },
      signal,
    })),
    gcTime: 0,
    retry: false,
  });
}

/** Releases across projects: the pending proposal per project, read from the coordinator state. */
export function useReleases() {
  return useQuery({
    queryKey: queryKeys.releases,
    queryFn: ({ signal }) => unwrap<ReleasesResponse>(api.GET('/api/v1/releases', { signal })),
    retry: false,
  });
}

/** Previous GitHub releases of one project. Loaded on demand (a live GitHub read). */
export function useGithubReleases(name: string, enabled: boolean) {
  return useQuery({
    queryKey: ['github-releases', name],
    queryFn: ({ signal }) => unwrap<GithubReleasesResponse>(api.GET('/api/v1/projects/{name}/github-releases', {
      params: { path: { name } },
      signal,
    })),
    enabled,
    gcTime: 0,
    retry: false,
  });
}

export function useSettings() {
  return useQuery({
    queryKey: queryKeys.settings,
    queryFn: ({ signal }) => unwrap<SettingsResponse>(api.GET('/api/v1/settings', { signal })),
    retry: false,
  });
}

/** Partial settings change (PATCH with revision). Refetches settings and the project list on success. */
export function usePatchSettings(csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: Schemas['SettingsPatchIn']) =>
      unwrap<SettingsResponse>(api.PATCH('/api/v1/settings', { body, headers: csrfHeaders('PATCH', csrfToken) })),
    onSuccess: (data) => {
      markApplyNeeded(queryClient);
      queryClient.setQueryData<SettingsResponse>(queryKeys.settings, data);
      void queryClient.invalidateQueries({ queryKey: queryKeys.projects });
      void queryClient.invalidateQueries({ queryKey: queryKeys.status });
    },
  });
}

/** Full settings replacement (PUT with revision), used by the advanced JSON editor. */
export function useReplaceSettings(csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: Schemas['SettingsPutIn']) =>
      unwrap<SettingsResponse>(api.PUT('/api/v1/settings', { body, headers: csrfHeaders('PUT', csrfToken) })),
    onSuccess: (data) => {
      markApplyNeeded(queryClient);
      queryClient.setQueryData<SettingsResponse>(queryKeys.settings, data);
      void queryClient.invalidateQueries({ queryKey: queryKeys.projects });
      void queryClient.invalidateQueries({ queryKey: queryKeys.status });
    },
  });
}

/**
 * Starts an apply of pending changes (POST). The variable is the apply record key the operator saw before launching
 * (the baseline). The hook owns all side effects, so they run even if the bar unmounts while the request is in flight.
 * The mutation stays pending until a fresh status snapshot is in: the cached pre-launch status must not be read as
 * "no outcome". Progress comes from the status snapshot.
 */
export function useApply(csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    // The key lets every surface see an apply in flight (useIsMutating), so no second Apply can launch.
    mutationKey: ['apply'],
    mutationFn: (_launch: { baseline: string | null; seq: number }) =>
      unwrap<ApplyLaunch>(api.POST('/api/v1/apply', { headers: csrfHeaders('POST', csrfToken) })),
    onSuccess: (_result, { baseline, seq }) => {
      acceptApply(queryClient, baseline, seq);
      return queryClient.invalidateQueries({ queryKey: queryKeys.status });
    },
    onError: () => {
      // A refused launch (409 loaded unit, 503 no systemd-run): re-read what the controller is doing.
      void queryClient.invalidateQueries({ queryKey: queryKeys.status });
    },
  });
}

// ---- AutoController release lifecycle (#127 slice 3). The status is local; the available release is a live GitHub read.

export const UPDATES_STATUS_KEY = ['updates', 'status'] as const;

/**
 * Local update state (installed tag, rollback candidate, progress record). Polls every LIVE_POLL_MS while `pollWhile`
 * holds for the latest data. A failed poll keeps the last good data and the interval keeps going, so a short web
 * outage or restart resolves by itself.
 */
export function useUpdatesStatus(pollWhile: (data: UpdatesStatusResponse | undefined, updatedAt: number) => boolean) {
  return useQuery({
    queryKey: UPDATES_STATUS_KEY,
    queryFn: ({ signal }) => unwrap<UpdatesStatusResponse>(api.GET('/api/v1/updates/status', { signal })),
    refetchInterval: (query) => (pollWhile(query.state.data, query.state.dataUpdatedAt) ? LIVE_POLL_MS : false),
    retry: false,
  });
}

/** The latest published stable release. Not polled: it is a GitHub read the page asks for once per visit. */
export function useUpdatesAvailable() {
  return useQuery({
    queryKey: ['updates', 'available'],
    queryFn: ({ signal }) => unwrap<UpdatesAvailableResponse>(api.GET('/api/v1/updates/available', { signal })),
    retry: false,
  });
}

/** Starts `update --tag TAG` in the update unit. The caller passes the exact tag it showed and confirmed. */
export function useStartUpdate(csrfToken: string | null) {
  return useMutation({
    mutationFn: (tag: string) => unwrap<UpdateLaunch>(api.POST('/api/v1/updates/update', {
      body: { tag },
      headers: csrfHeaders('POST', csrfToken),
    })),
  });
}

/** Starts a rollback. `restore_state` is always sent explicitly; the caller sets it only from a confirmed choice. */
export function useStartRollback(csrfToken: string | null) {
  return useMutation({
    mutationFn: (restoreState: boolean) => unwrap<UpdateLaunch>(api.POST('/api/v1/updates/rollback', {
      body: { restore_state: restoreState },
      headers: csrfHeaders('POST', csrfToken),
    })),
  });
}

// ---- sessions, troubleshooting and logs (#125). Read-only: no action is taken from these hooks.

/** Every session query, so a live resync can invalidate the whole explorer in one call. */
export const SESSION_QUERY_ROOT = ['sessions'] as const;

/**
 * Session list for one project filter, paged by the runtime cursor ("load more" fetches the next page). Keys start with
 * SESSION_QUERY_ROOT, so a live notice can invalidate every page with one prefix.
 */
export function useSessionList(project: string | null) {
  return useHeld(useInfiniteQuery({
    queryKey: [...SESSION_QUERY_ROOT, 'list', project],
    queryFn: ({ signal, pageParam }) => unwrap<SessionListResponse>(api.GET('/api/v1/sessions', {
      params: { query: { project: project ?? undefined, cursor: pageParam ?? undefined, limit: 50 } },
      signal,
    })),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.cursor ?? undefined,
    retry: false,
  }), [...SESSION_QUERY_ROOT, 'list', project]);
}

/** One session with its child tree. 503 runtime_unavailable is an error, distinct from an empty result. */
export function useSessionDetail(id: string) {
  return useHeld(useQuery({
    queryKey: [...SESSION_QUERY_ROOT, 'detail', id],
    queryFn: ({ signal }) => unwrap<SessionDetailResponse>(api.GET('/api/v1/sessions/{session_id}', {
      params: { path: { session_id: id } },
      signal,
    })),
    retry: false,
  }), [...SESSION_QUERY_ROOT, 'detail', id]);
}

/** Messages of one session, paged by the runtime cursor ("load more"). */
export function useSessionMessages(id: string) {
  return useHeld(useInfiniteQuery({
    queryKey: [...SESSION_QUERY_ROOT, 'messages', id],
    queryFn: ({ signal, pageParam }) => unwrap<SessionMessagesResponse>(api.GET('/api/v1/sessions/{session_id}/messages', {
      params: { path: { session_id: id }, query: { cursor: pageParam ?? undefined, limit: 100 } },
      signal,
    })),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.cursor ?? undefined,
    retry: false,
  }), [...SESSION_QUERY_ROOT, 'messages', id]);
}

/** The changed files and patches of one session. */
export function useSessionDiff(id: string) {
  return useHeld(useQuery({
    queryKey: [...SESSION_QUERY_ROOT, 'diff', id],
    queryFn: ({ signal }) => unwrap<SessionDiffResponse>(api.GET('/api/v1/sessions/{session_id}/diff', {
      params: { path: { session_id: id } },
      signal,
    })),
    retry: false,
  }), [...SESSION_QUERY_ROOT, 'diff', id]);
}

/** Global troubleshooting: always 200, each section fault-isolated. Passive refresh only. */
export function useTroubleshooting() {
  return useQuery({
    queryKey: ['troubleshooting'],
    queryFn: ({ signal }) => unwrap<TroubleshootingResponse>(api.GET('/api/v1/troubleshooting', { signal })),
    refetchInterval: POLL_MS,
    retry: false,
  });
}

/** One unified log page. The caller builds the filter object; `older`/`after` are cursors from the previous page. */
export type LogQuery = {
  sources?: string;
  project?: string;
  severity?: string;
  /** Epoch seconds (the page converts the typed time). */
  since?: number;
  until?: number;
  older?: string;
  after?: string;
};

/** Log pages for one filter, paged back with the `older` cursor (\"load older\" fetches the next page). */
export function useLogPages(query: LogQuery) {
  return useInfiniteQuery({
    queryKey: ['logs', 'pages', query],
    queryFn: ({ signal, pageParam }) => unwrap<LogsResponse>(api.GET('/api/v1/logs', {
      params: { query: { ...query, older: pageParam ?? undefined, limit: 200 } },
      signal,
    })),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => (last.truncated && last.older ? last.older : undefined),
    retry: false,
  });
}

/**
 * The live tail (Follow live). The key is `['logs', 'follow', filter]`, so it does not change when the cursor moves.
 * `cursor` is read at fetch time (a ref the caller updates from each response), and `pace` is the polling interval,
 * which the caller sets (4 s, or a short delay while the last response was truncated). Without a cursor no request is
 * sent: a cursorless poll would be a full newest-first walk, not a tail.
 */
export function useLogFollow(
  filter: LogQuery,
  options: {
    cursor: () => string | undefined;
    pace: number | false;
    enabled: boolean;
    onData: (data: LogsResponse, filter: LogQuery) => void;
  },
) {
  const { cursor, onData } = options;
  return useQuery({
    enabled: options.enabled,
    queryKey: ['logs', 'follow', filter],
    queryFn: async ({ signal }) => {
      const after = cursor();
      if (after === undefined) {
        return null;
      }
      const data = await unwrap<LogsResponse>(api.GET('/api/v1/logs', {
        params: { query: { ...filter, after, limit: 200 } },
        signal,
      }));
      onData(data, filter);
      return data;
    },
    refetchInterval: options.pace,
    refetchIntervalInBackground: false,
    retry: false,
  });
}

// ---- memory browser (issue #137). Reads are server-side paged; a mutation refreshes the list and the open record.
// A 409 means the record changed since it was loaded, so the caller reloads it (the write is never replayed).

/** The filters of one list page. Undefined values are omitted from the request. */
export type MemoryQuery = {
  scope?: string;
  status?: MemoryStatus;
  q?: string;
  page: number;
  pageSize: number;
};

export const MEMORY_QUERY_ROOT = ['memory'] as const;

/** One page of knowledge records, paged and filtered on the server. */
export function useMemoryList(query: MemoryQuery) {
  return useHeld(useQuery({
    queryKey: [...MEMORY_QUERY_ROOT, 'list', query],
    queryFn: ({ signal }) => unwrap<MemoryListResponse>(api.GET('/api/v1/memory', {
      params: { query: { scope: query.scope, status: query.status, q: query.q, page: query.page,
        page_size: query.pageSize } },
      signal,
    })),
    // The previous page stays on screen while the next one loads, so paging does not flash empty.
    placeholderData: keepPreviousData,
    retry: false,
  }), [...MEMORY_QUERY_ROOT, 'list', query]);
}

/** One record in full. The drawer mounts it only while a record is selected. */
export function useMemoryDetail(scope: string, ident: number) {
  return useHeld(useQuery({
    queryKey: [...MEMORY_QUERY_ROOT, 'detail', scope, ident],
    queryFn: ({ signal }) => unwrap<MemoryDetailResponse>(api.GET('/api/v1/memory/{scope}/{ident}', {
      params: { path: { scope, ident } },
      signal,
    })),
    retry: false,
  }), [...MEMORY_QUERY_ROOT, 'detail', scope, ident]);
}

/** Saves the editable fields with the revision the record was loaded at (PATCH). Refreshes the list and the record. */
export function useUpdateMemory(scope: string, ident: number, csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: MemoryEdit) => unwrap<MemoryDetailResponse>(api.PATCH('/api/v1/memory/{scope}/{ident}', {
      params: { path: { scope, ident } },
      body,
      headers: csrfHeaders('PATCH', csrfToken),
    })),
    onSuccess: (data) => {
      queryClient.setQueryData<MemoryDetailResponse>([...MEMORY_QUERY_ROOT, 'detail', scope, ident], data);
      void queryClient.invalidateQueries({ queryKey: [...MEMORY_QUERY_ROOT, 'list'] });
    },
  });
}

/** Soft-deletes one record with the revision it was loaded at (DELETE). Refreshes the list; the caller closes the record. */
export function useDeleteMemory(scope: string, ident: number, csrfToken: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (revision: number) => unwrap<MemoryDeletedResponse>(api.DELETE('/api/v1/memory/{scope}/{ident}', {
      params: { path: { scope, ident } },
      body: { revision },
      headers: csrfHeaders('DELETE', csrfToken),
    })),
    // The record's detail is not removed from the cache here: the drawer is still observing it, and a refetch of a
    // deleted record would answer 404. The drawer closes and the next open loads it fresh.
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: [...MEMORY_QUERY_ROOT, 'list'] }),
  });
}
