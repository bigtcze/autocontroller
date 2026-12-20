// Pure helpers for the MCP server form: the draft, its validation and the whole entry the form sends. No React here,
// so the rules (name, command lines, kept unknown keys, placeholders, the key header) are unit-testable.

export const MCP_NAME_PATTERN = /^[a-z0-9][a-z0-9_-]{0,62}$/;
// The names the managed runtime owns (managed_runtime.MANAGED_MCP_NAMES): the API refuses them too.
export const MCP_RESERVED: ReadonlySet<string> = new Set(['task', 'ast_grep']);
export const REDACTED = '********';

/** Keys the form owns. Every other key of a stored entry (protocol, pool, oauth object, ...) is carried over as is. */
const FORM_KEYS = new Set(['type', 'command', 'environment', 'url', 'headers', 'oauth', 'timeout', 'disabled', 'codemode']);

export type KeyValue = { key: string; value: string };

/**
 * What the Exa / Context7 key field does on save: `keep` leaves the stored header (its placeholder restores the value),
 * `set` writes a new key, `remove` deletes the header.
 */
export type KeyAction = 'keep' | 'set' | 'remove';

export type McpDraft = {
  name: string;
  type: 'local' | 'remote';
  /** One argument per line; each line is trimmed and kept whole (no shell splitting). */
  commandText: string;
  environment: KeyValue[];
  url: string;
  headers: KeyValue[];
  useOauth: boolean;
  /** Numeric milliseconds. Empty keeps an object timeout from advanced JSON, and drops a number. */
  timeoutText: string;
  codemode: boolean;
  disabled: boolean;
  keyAction: KeyAction;
  apiKey: string;
};

export type McpProblem = 'name' | 'task' | 'command' | 'url' | 'timeout';

/** The header that carries the key for the two default servers, or null for any other server. */
export function keyHeaderFor(name: string): { header: string; bearer: boolean } | null {
  if (name === 'exa') {
    return { header: 'x-api-key', bearer: false };
  }
  if (name === 'context7') {
    return { header: 'Authorization', bearer: true };
  }
  return null;
}

/** Command text to argv: one non-empty trimmed line per argument. Nothing is split on spaces or quotes. */
export function commandLines(text: string): string[] {
  return text.split(/\r?\n/).map((line) => line.trim()).filter((line) => line !== '');
}

/** The header a key action writes: `x-api-key: <key>` for exa, `Authorization: Bearer <key>` for context7. */
function keyHeaderValue(bearer: boolean, key: string): string {
  return bearer ? `Bearer ${key}` : key;
}

function pairsToObject(pairs: KeyValue[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const { key, value } of pairs) {
    const trimmed = key.trim();
    if (trimmed !== '') {
      out[trimmed] = value;
    }
  }
  return out;
}

/** The headers the generic rows show: the stored headers, minus the key header that the key field owns. */
export function visibleHeaders(name: string, stored: Record<string, unknown> | undefined): KeyValue[] {
  const owned = keyHeaderFor(name)?.header.toLowerCase();
  return Object.entries(stored ?? {})
    .filter(([key]) => key.toLowerCase() !== owned)
    .map(([key, value]) => ({ key, value: String(value) }));
}

/**
 * The draft for a stored server (or an empty new one). Stored placeholders come back as they were shown. A missing
 * `oauth` key means the runtime auto-detects OAuth, so the switch starts on; only `oauth: false` starts it off.
 */
export function draftFromEntry(name: string, stored: Record<string, unknown> | null): McpDraft {
  const entry = stored ?? {};
  const env = (entry.environment ?? {}) as Record<string, unknown>;
  return {
    name,
    type: entry.type === 'remote' ? 'remote' : 'local',
    commandText: Array.isArray(entry.command) ? entry.command.map(String).join('\n') : '',
    environment: Object.entries(env).map(([key, value]) => ({ key, value: String(value) })),
    url: typeof entry.url === 'string' ? entry.url : '',
    headers: visibleHeaders(name, (entry.headers ?? {}) as Record<string, unknown>),
    useOauth: entry.oauth !== false,
    timeoutText: typeof entry.timeout === 'number' ? String(entry.timeout) : '',
    codemode: entry.codemode !== false,
    disabled: entry.disabled === true,
    keyAction: 'keep',
    // The stored key is never shown: the field stays empty and the note says a key is stored.
    apiKey: '',
  };
}

/** Whether a stored entry holds the key header (its value is then the placeholder). */
export function hasStoredKey(name: string, stored: Record<string, unknown> | undefined): boolean {
  const owned = keyHeaderFor(name)?.header.toLowerCase();
  return owned !== undefined && Object.keys(stored ?? {}).some((key) => key.toLowerCase() === owned);
}

/**
 * Form values to the whole entry for PUT. Keys the form does not own are kept from `base` (the stored entry as shown,
 * placeholders included), so the server restores secrets and unknown keys survive an edit.
 */
export function entryFromDraft(name: string, draft: McpDraft, base: Record<string, unknown> | null): Record<string, unknown> {
  const entry: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(base ?? {})) {
    if (!FORM_KEYS.has(key)) {
      entry[key] = value;
    }
  }
  entry.type = draft.type;
  if (draft.type === 'local') {
    entry.command = commandLines(draft.commandText);
    const environment = pairsToObject(draft.environment);
    if (Object.keys(environment).length > 0) {
      entry.environment = environment;
    }
  } else {
    entry.url = draft.url.trim();
    const headers = pairsToObject(draft.headers);
    applyKeyAction(name, draft, base, headers);
    if (Object.keys(headers).length > 0) {
      entry.headers = headers;
    }
    // OAuth is `false` when off. An object (advanced JSON only) is kept when it was already there.
    const storedOauth = base?.oauth;
    if (!draft.useOauth) {
      entry.oauth = false;
    } else if (storedOauth !== undefined && storedOauth !== false) {
      entry.oauth = storedOauth;
    }
  }
  const timeout = timeoutFor(draft, base);
  if (timeout !== undefined) {
    entry.timeout = timeout;
  }
  if (draft.disabled) {
    entry.disabled = true;
  }
  if (!draft.codemode) {
    entry.codemode = false;
  }
  return entry;
}

function applyKeyAction(name: string, draft: McpDraft, base: Record<string, unknown> | null, headers: Record<string, string>) {
  const owned = keyHeaderFor(name);
  if (!owned || draft.type !== 'remote') {
    return;
  }
  const storedHeaders = (base?.headers ?? {}) as Record<string, unknown>;
  const storedKey = Object.entries(storedHeaders).find(([key]) => key.toLowerCase() === owned.header.toLowerCase());
  if (draft.keyAction === 'set' && draft.apiKey.trim() !== '') {
    headers[owned.header] = keyHeaderValue(owned.bearer, draft.apiKey.trim());
  } else if (draft.keyAction === 'remove') {
    delete headers[owned.header];
  } else if (storedKey) {
    // keep: the stored placeholder goes back unchanged, so the server restores the stored value.
    headers[storedKey[0]] = String(storedKey[1]);
  }
}

/** The timeout to send: a number from the field, the object from advanced JSON when the field is empty, else none. */
function timeoutFor(draft: McpDraft, base: Record<string, unknown> | null): unknown {
  const text = draft.timeoutText.trim();
  if (text !== '') {
    return Number(text);
  }
  const stored = base?.timeout;
  return typeof stored === 'object' && stored !== null ? stored : undefined;
}

/** Problems that block a save. A stored name was validated when it was created, so only a new server checks it. */
export function draftProblems(draft: McpDraft, isNew: boolean): McpProblem[] {
  const found: McpProblem[] = [];
  if (isNew) {
    if (MCP_RESERVED.has(draft.name)) {
      found.push('task');
    } else if (!MCP_NAME_PATTERN.test(draft.name)) {
      found.push('name');
    }
  }
  if (draft.type === 'local' && commandLines(draft.commandText).length === 0) {
    found.push('command');
  }
  if (draft.type === 'remote' && !isMaskedUrl(draft.url.trim()) && !isHttpUrl(draft.url.trim())) {
    found.push('url');
  }
  const timeout = draft.timeoutText.trim();
  if (timeout !== '' && !(Number.isFinite(Number(timeout)) && Number(timeout) > 0)) {
    found.push('timeout');
  }
  return found;
}

/** An absolute http or https URL with no userinfo. The server checks the same and is the authority. */
export function isHttpUrl(text: string): boolean {
  try {
    const url = new URL(text);
    return (url.protocol === 'http:' || url.protocol === 'https:') && url.hostname !== '' && !url.username && !url.password;
  } catch {
    return false;
  }
}

/**
 * A URL the server masked (`********@`, `?********`, `#********`). It came from the server and is sent back unchanged,
 * which the server maps to the stored URL, so the client must not reject it as malformed.
 */
export function isMaskedUrl(text: string): boolean {
  return text.includes(REDACTED);
}

/** The tool name without the runtime's `<server>_` prefix (the server name's non-[A-Za-z0-9_-] characters become `_`). */
export function stripToolPrefix(tool: string, server: string): string {
  const prefix = `${server.replace(/[^a-zA-Z0-9_-]/g, '_')}_`;
  return tool.startsWith(prefix) ? tool.slice(prefix.length) : tool;
}

/** The enable toggle's body: the displayed entry with `disabled` flipped, the rest unchanged so placeholders restore. */
export function toggledEntry(entry: Record<string, unknown>, disabled: boolean): Record<string, unknown> {
  const next = { ...entry };
  if (disabled) {
    next.disabled = true;
  } else {
    delete next.disabled;
  }
  return next;
}
