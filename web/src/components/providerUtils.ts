import type { Provider, ProviderConnection, ProviderMethod } from '../api/client';

/** Methods the GUI can act on. Command methods never reach the client (the server omits them); unknown types are ignored. */
export const SUPPORTED_METHOD_TYPES = ['key', 'env', 'oauth', 'external'] as const;

/**
 * A connection's status is typed `unknown` in the generated schema. The runtime sends `{status, message?, url?}`; only a
 * string `status` is trusted, and a `message` or `url` is kept only when it is text.
 */
export type ConnectionStatus = { status: string; message?: string; url?: string };

export function readConnectionStatus(value: unknown): ConnectionStatus | null {
  if (!isRecord(value) || typeof value.status !== 'string') {
    return null;
  }
  return {
    status: value.status,
    message: typeof value.message === 'string' ? value.message : undefined,
    url: typeof value.url === 'string' ? value.url : undefined,
  };
}

/** A connection the runtime reports as needing a sign-in again. A connection with no readable status is usable. */
export function connectionNeedsAuth(connection: ProviderConnection): boolean {
  return readConnectionStatus(connection.status)?.status === 'needs_auth';
}

/** A provider is connected when at least one of its connections is usable. */
export function isConnected(provider: Provider): boolean {
  return provider.connections.some((connection) => !connectionNeedsAuth(connection));
}

/** Has connections, but every one of them needs a sign-in again. Such a provider is never shown as connected. */
export function needsSignIn(provider: Provider): boolean {
  return provider.connections.length > 0 && !isConnected(provider);
}

/** Only http and https links are rendered; anything else (javascript:, data:, relative) is not a link. */
export function safeHttpUrl(value: string | undefined): string | null {
  if (!value) {
    return null;
  }
  try {
    const url = new URL(value);
    return url.protocol === 'http:' || url.protocol === 'https:' ? url.href : null;
  } catch {
    return null;
  }
}

/** Connected first, then needs sign-in, then configured, then the rest; each group sorted by name. */
export function sortProviders(providers: Provider[]): Provider[] {
  const rank = (provider: Provider) => {
    if (isConnected(provider)) {
      return 0;
    }
    if (needsSignIn(provider)) {
      return 1;
    }
    return provider.configured ? 2 : 3;
  };
  return [...providers].sort((a, b) => rank(a) - rank(b) || (a.name ?? a.id).localeCompare(b.name ?? b.id));
}

/** Case-insensitive match on id, name and model ids. */
export function matchesQuery(provider: Provider, query: string): boolean {
  const needle = query.trim().toLowerCase();
  if (!needle) {
    return true;
  }
  return provider.id.toLowerCase().includes(needle) ||
    (provider.name ?? '').toLowerCase().includes(needle) ||
    provider.models.some((model) => model.toLowerCase().includes(needle));
}

/** Environment variable names of the env method, for the info note. */
export function envNames(method: ProviderMethod): string[] {
  return method.names ?? [];
}

export function isSupportedMethod(method: ProviderMethod): boolean {
  return (SUPPORTED_METHOD_TYPES as readonly string[]).includes(method.type);
}

// ---- Form schema helpers (pure; the GUI renders the subset in ProviderFormFields.tsx) ----
/**
 * The upstream form field subset the GUI can render (Form.* in the runtime's OpenAPI): text, select (a string with
 * options) and boolean. Other types are reported as unsupported and block submission; the server is never sent a
 * partial answer for them. Pure helpers here are side-effect free and shared with the tests.
 */
export type FormOption = { value: string; label: string };
export type FormValue = string | boolean;
export type FormAnswers = Record<string, FormValue>;

export type FormField = {
  key: string;
  type: string;
  title?: string;
  description?: string;
  required?: boolean;
  hidden?: boolean;
  when?: { key: string; op: 'eq' | 'neq'; value: unknown }[];
  default?: unknown;
  placeholder?: string;
  options?: FormOption[];
  custom?: boolean;
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/** Reads the untyped `form` of a method. A form that is not an array of objects with a key and type is unusable. */
export function readFormFields(form: unknown): FormField[] | null {
  if (form === undefined || form === null) {
    return [];
  }
  if (!Array.isArray(form) || !form.every((item) => isRecord(item) && typeof item.key === 'string' && typeof item.type === 'string')) {
    return null;
  }
  return form as FormField[];
}

/** Text, string-with-options (select) and boolean are supported; number, integer, multiselect and others are not. */
export function isSupportedField(field: FormField): boolean {
  return field.type === 'boolean' || field.type === 'string';
}

/** Whether every `when` condition holds for the current answers (all must hold). */
function conditionsHold(field: FormField, answers: FormAnswers): boolean {
  return (field.when ?? []).every((condition) => {
    const current = answers[condition.key];
    return condition.op === 'eq' ? current === condition.value : current !== condition.value;
  });
}

/** Fields the user sees and answers: not hidden, and their conditions hold. */
export function activeFields(fields: FormField[], answers: FormAnswers): FormField[] {
  return fields.filter((field) => !field.hidden && conditionsHold(field, answers));
}

/** The first problem that blocks submission, or null. Unsupported active fields and empty required ones block. */
export function formBlocker(fields: FormField[], answers: FormAnswers): 'unsupported' | 'required' | null {
  const active = activeFields(fields, answers);
  if (active.some((field) => !isSupportedField(field))) {
    return 'unsupported';
  }
  if (active.some((field) => field.required && !isFilled(answers[field.key]))) {
    return 'required';
  }
  return null;
}

function isFilled(value: FormValue | undefined): boolean {
  return typeof value === 'boolean' || (typeof value === 'string' && value.trim() !== '');
}

/** Initial answers from the field defaults (only strings and booleans are kept). */
export function initialAnswers(fields: FormField[]): FormAnswers {
  const answers: FormAnswers = {};
  for (const field of fields) {
    if (typeof field.default === 'string' || typeof field.default === 'boolean') {
      answers[field.key] = field.default;
    }
  }
  return answers;
}

/**
 * The `answer` body for the server: active supported fields with the user's values, trimmed, plus the defaults of hidden
 * fields. A hidden field is not shown, but its default is non-secret and the runtime may need it, so it is sent rather
 * than omitted. Undefined when there are no fields.
 */
export function buildAnswer(fields: FormField[], answers: FormAnswers): Record<string, FormValue> | undefined {
  if (fields.length === 0) {
    return undefined;
  }
  const answer: Record<string, FormValue> = {};
  for (const field of fields.filter((f) => f.hidden && (typeof f.default === 'string' || typeof f.default === 'boolean'))) {
    answer[field.key] = field.default as FormValue;
  }
  for (const field of activeFields(fields, answers)) {
    const value = answers[field.key];
    if (value !== undefined) {
      answer[field.key] = typeof value === 'string' ? value.trim() : value;
    }
  }
  return answer;
}

