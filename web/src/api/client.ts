// Typed client for the management API, built on openapi-fetch. Types come from web/src/api/schema.d.ts, generated
// from web/openapi.json (the FastAPI contract; see "API contract and generated types" in docs/WEB.md). Nothing here
// duplicates an API DTO: response and error aliases are derived from the generated components. The SSE stream
// (/api/v1/events) is not a request/response call and keeps its own EventSource transport in OverviewPage.

import createClient, { type Middleware } from 'openapi-fetch';
import type { components, paths } from './schema';

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly detail: string;
  readonly retryAfter: number | null;

  constructor(status: number, code: string, detail: string, retryAfter: number | null = null) {
    super(`${status} ${code}`);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.detail = detail;
    this.retryAfter = retryAfter;
  }
}

/** A failure before any HTTP response (offline, DNS, connection reset, timeout). */
export class NetworkError extends Error {
  constructor(cause: unknown) {
    super('network error');
    this.name = 'NetworkError';
    this.cause = cause;
  }
}

const TIMEOUT_MS = 15_000;
const SAFE = new Set(['GET', 'HEAD']);

/**
 * Credentials, cache policy and the timeout apply to every request. The timeout is merged with the request's own
 * signal (TanStack Query passes its `signal`), so either one aborts the fetch. The CSRF header is set per call
 * (see `csrfHeaders`), so a mutation never uses a token from a different session.
 */
const transport: Middleware = {
  onRequest({ request }) {
    const signal = AbortSignal.any([request.signal, AbortSignal.timeout(TIMEOUT_MS)]);
    const headers = new Headers(request.headers);
    headers.set('Accept', 'application/json');
    return new Request(request, { headers, signal, credentials: 'same-origin', cache: 'no-store' });
  },
};

/**
 * Headers for one mutation call. Every non-safe /api/v1 request must declare application/json (the server refuses
 * anything else with 415), including bodyless calls, where openapi-fetch would otherwise send no Content-Type. The
 * CSRF token is added when there is one. Safe methods get no extra headers.
 */
export function csrfHeaders(method: string, csrfToken: string | null | undefined): Record<string, string> {
  if (SAFE.has(method)) {
    return {};
  }
  return csrfToken
    ? { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken }
    : { 'Content-Type': 'application/json' };
}

// The generated paths carry the full /api/v1 prefix. The base is the page origin: same-origin in the browser, and an
// absolute URL for `new Request()` (which rejects relative URLs outside a browser, such as under jsdom in tests).
// `fetch` is looked up per call: openapi-fetch would otherwise keep the fetch that existed at import time.
export const api = createClient<paths>({
  baseUrl: globalThis.location?.origin ?? 'http://localhost',
  fetch: (request: Request) => globalThis.fetch(request),
});
api.use(transport);

/** Unwraps an openapi-fetch result: returns the data, or throws ApiError/NetworkError. */
export async function unwrap<T>(call: Promise<{ data?: T; error?: unknown; response: Response }>): Promise<T> {
  let result: { data?: T; error?: unknown; response: Response };
  try {
    result = await call;
  } catch (cause) {
    throw new NetworkError(cause);
  }
  const { data, error, response } = result;
  if (!response.ok) {
    const retryHeader = response.headers.get('Retry-After');
    const retryAfter = retryHeader && /^\d+$/.test(retryHeader) ? Number(retryHeader) : null;
    const { code, detail } = readError(error);
    throw new ApiError(response.status, code, detail, retryAfter);
  }
  return data as T;
}

/** Maps the {error, detail} body (ErrorOut) to its code and detail; anything else is the generic code. */
function readError(error: unknown): { code: string; detail: string } {
  const body = (error ?? {}) as { error?: unknown; detail?: unknown };
  return {
    code: typeof body.error === 'string' ? body.error : 'http_error',
    detail: typeof body.detail === 'string' ? body.detail : '',
  };
}

// ---- aliases derived from the generated contract (no handwritten DTOs)

export type Schemas = components['schemas'];
export type SessionState = Schemas['SessionOut'];
export type SetupState = Schemas['SetupStatusOut'];
export type CsrfResponse = Schemas['CsrfOut'];
export type StatusResponse = Schemas['StatusOut'];
export type ProjectSummary = Schemas['ProjectOut'];
export type ProjectsResponse = Schemas['ProjectsOut'];
export type EngramResponse = Schemas['EngramOut'];
export type RuntimeResponse = Schemas['RuntimeOut'];
export type Provider = Schemas['ProviderOut'];
export type ProviderMethod = Schemas['ProviderMethodOut'];
export type ProviderConnection = Schemas['ProviderConnectionOut'];
export type ProvidersResponse = Schemas['ProvidersOut'];
export type ProviderWrite = Schemas['ProviderWriteOut'];
export type ProviderOauthStart = Schemas['ProviderOauthOut'];
export type ProviderOauthState = Schemas['ProviderOauthStatusOut'];
export type ProviderConfigResponse = Schemas['ProviderConfigOut'];
export type ModelsResponse = Schemas['ModelsOut'];
export type CatalogModel = Schemas['CatalogModelOut'];
export type RolesResponse = Schemas['RolesOut'];
export type OmoSettingsResponse = Schemas['OperatorSettingsOut'];
export type OmoEffectiveResponse = Schemas['OmoEffectiveOut'];
export type OmoRoleRow = Schemas['OmoRoleRowOut'];
export type McpListResponse = Schemas['McpListOut'];
export type McpServer = Schemas['McpServerOut'];
export type McpWriteResponse = Schemas['McpWriteOut'];
export type McpToolsResponse = Schemas['McpToolsOut'];
export type McpTestResponse = Schemas['McpServerTestOut'];
export type McpConfigResponse = Schemas['McpConfigOut'];
export type GithubStatus = Schemas['GithubStatusOut'];
export type GithubConnect = Schemas['GithubConnectOut'];
export type GithubAttempt = Schemas['GithubAttemptOut'];
export type GithubRepositories = Schemas['GithubRepositoriesOut'];
export type GithubProjects = Schemas['GithubProjectsOut'];
export type OnboardingState = Schemas['OnboardingOut'];
export type OnboardingLaunch = Schemas['OnboardingLaunchOut'];
export type BacklogResponse = Schemas['BacklogOut'];
export type RecoveryResponse = Schemas['RecoveryOut'];
export type ReleasesResponse = Schemas['ReleasesOut'];
export type GithubReleasesResponse = Schemas['GithubReleasesOut'];
export type SettingsResponse = Schemas['SettingsOut'];
export type ApplyLaunch = Schemas['ApplyLaunchOut'];
export type UpdatesStatusResponse = Schemas['UpdatesStatusOut'];
export type UpdatesAvailableResponse = Schemas['UpdatesAvailableOut'];
export type UpdateLaunch = Schemas['UpdateLaunchOut'];
export type SessionView = Schemas['SessionOutView'];
export type SessionListResponse = Schemas['SessionListOut'];
export type SessionDetailResponse = Schemas['SessionDetailOut'];
export type SessionMessagesResponse = Schemas['SessionMessagesOut'];
export type SessionDiffResponse = Schemas['SessionDiffOut'];
export type TroubleshootingResponse = Schemas['TroubleshootingOut'];
export type LogsResponse = Schemas['UnifiedLogsOut'];
export type MemoryListResponse = Schemas['MemoryListOut'];
export type MemoryScope = Schemas['MemoryScopeOut'];
export type MemoryDetailResponse = Schemas['MemoryDetailOut'];
export type MemoryEdit = Schemas['MemoryEditIn'];
export type MemoryDeletedResponse = Schemas['MemoryDeletedOut'];
/** The status filter values the list accepts (the generated query type without null). */
export type MemoryStatus = NonNullable<NonNullable<paths['/api/v1/memory']['get']['parameters']['query']>['status']>;

// Diagnostics and the recovery request return open objects in the contract (no named schema), so their types come
// from the generated operation response, not from a handwritten shape.
type JsonResponse<Op> = Op extends { responses: { 200: { content: { 'application/json': infer B } } } } ? B : never;
export type DiagnosticsResponse = JsonResponse<paths['/api/v1/projects/{name}/diagnostics']['get']>;
export type RecoveryRequestResponse = JsonResponse<paths['/api/v1/projects/{name}/recovery']['post']>;
