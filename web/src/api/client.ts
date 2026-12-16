// Tiny fetch wrapper for the management API. It is not a generated client (see Issue #154): it sends JSON, keeps
// same-origin credentials, adds the CSRF header on mutations and maps {error, detail} responses to ApiError.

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

/** A failure before any HTTP response (offline, DNS, connection reset). */
export class NetworkError extends Error {
  constructor(cause: unknown) {
    super('network error');
    this.name = 'NetworkError';
    this.cause = cause;
  }
}

const API = '/api/v1';
const TIMEOUT_MS = 15_000;
const SAFE = new Set(['GET', 'HEAD']);

export type ApiRequest = {
  method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE';
  body?: unknown;
  csrfToken?: string | null;
  signal?: AbortSignal;
};

export async function apiFetch<T>(path: string, options: ApiRequest = {}): Promise<T> {
  const method = options.method ?? 'GET';
  const headers: Record<string, string> = { Accept: 'application/json' };
  if (options.body !== undefined) {
    headers['Content-Type'] = 'application/json';
  }
  if (!SAFE.has(method) && options.csrfToken) {
    headers['X-CSRF-Token'] = options.csrfToken;
  }
  const timeout = AbortSignal.timeout(TIMEOUT_MS);
  const signal = options.signal ? AbortSignal.any([options.signal, timeout]) : timeout;

  let response: Response;
  try {
    response = await fetch(`${API}${path}`, {
      method,
      headers,
      credentials: 'same-origin',
      cache: 'no-store',
      signal,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
    });
  } catch (cause) {
    throw new NetworkError(cause);
  }

  if (!response.ok) {
    const retryHeader = response.headers.get('Retry-After');
    const retryAfter = retryHeader && /^\d+$/.test(retryHeader) ? Number(retryHeader) : null;
    const { code, detail } = await readError(response);
    throw new ApiError(response.status, code, detail, retryAfter);
  }
  return (await response.json()) as T;
}

async function readError(response: Response): Promise<{ code: string; detail: string }> {
  try {
    const body = (await response.json()) as { error?: unknown; detail?: unknown };
    return {
      code: typeof body.error === 'string' ? body.error : 'http_error',
      detail: typeof body.detail === 'string' ? body.detail : '',
    };
  } catch {
    return { code: 'http_error', detail: '' };
  }
}

// ---- response shapes (mirrors management.py / web_app.py; only the fields the GUI reads)

export type SessionState = { authenticated: boolean; csrf_token: string };
export type SetupState = { required: boolean };
export type CsrfResponse = { csrf_token: string };

export type UnitSummary = { state: string; sub?: string; restarts?: number };

export type StatusResponse = {
  version: string;
  controller: { running: boolean; unit: UnitSummary };
  runtime: { live: boolean; unit: UnitSummary };
  web: { unit: UnitSummary };
  drain: { requested: boolean };
  pending: { config: boolean | 'unknown'; roles: boolean | 'unknown' };
  apply: { record: unknown; unit: UnitSummary };
  projects: Record<string, string>;
};

export type ProjectSummary = { name: string; repo: string | null; enabled: boolean; state: string };
export type ProjectsResponse = { projects: ProjectSummary[] };

export type EngramResponse = {
  state: string;
  cause?: string | null;
  problems: string[];
  notes: string[];
  next_step?: string | null;
  evidence: string;
  phase?: string | null;
};

export type RuntimeResponse = { version: string; live: boolean };
