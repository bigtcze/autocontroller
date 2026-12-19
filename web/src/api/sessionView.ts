import type { SessionView } from './client';

/**
 * Typed reads of the session envelope. The generated contract types `model`, `timing` and `tokens` as open maps of
 * unknown values, so each field is read here once. A value that is absent or of the wrong type reads as null, which the
 * UI shows as "not reported". Nothing is defaulted to zero or invented.
 */
export type SessionFacts = {
  modelId: string | null;
  modelVariant: string | null;
  created: number | null;
  busy: number | null;
  idle: number | null;
};

function num(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function text(value: unknown): string | null {
  return typeof value === 'string' && value !== '' ? value : null;
}

export function sessionFacts(session: SessionView): SessionFacts {
  const model = session.model as Record<string, unknown>;
  const timing = session.timing as Record<string, unknown>;
  return {
    modelId: text(model.id),
    modelVariant: text(model.variant),
    created: num(timing.created),
    busy: num(timing.busy),
    idle: num(timing.idle),
  };
}

export type TokenCounts = {
  input: number | null;
  output: number | null;
  reasoning: number | null;
  cacheRead: number | null;
  cacheWrite: number | null;
};

/** Tokens only when the runtime reported the block; null otherwise (the UI shows "not reported"). */
export function sessionTokens(session: SessionView): TokenCounts | null {
  if (!session.tokens) {
    return null;
  }
  const tokens = session.tokens as Record<string, unknown>;
  return {
    input: num(tokens.input),
    output: num(tokens.output),
    reasoning: num(tokens.reasoning),
    cacheRead: num(tokens.cache_read),
    cacheWrite: num(tokens.cache_write),
  };
}
