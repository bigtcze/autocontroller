import type { SessionView } from './client';
import { num, text } from './readers';

/**
 * Typed reads of the session envelope. The generated contract types `model`, `timing` and `tokens` as open maps of
 * unknown values, so each field is read here once. A value that is absent or of the wrong type reads as null, which the
 * UI shows as "not reported". Nothing is defaulted to zero or invented. Primitive readers live in ./readers.
 */
export type SessionFacts = {
  modelId: string | null;
  modelVariant: string | null;
  created: number | null;
  busy: number | null;
  idle: number | null;
};

export function sessionFacts(session: SessionView): SessionFacts {
  const model = (session.model ?? {}) as Record<string, unknown>;
  const timing = (session.timing ?? {}) as Record<string, unknown>;
  return {
    modelId: text(model.id),
    modelVariant: text(model.variant),
    created: num(timing.created),
    busy: num(timing.busy),
    idle: num(timing.idle),
  };
}

/**
 * Active or finished, from the envelope alone (no extra backend call). A session is active when `timing.idle` is
 * absent, or when it went busy after it last went idle (`busy > idle`: a new turn started). Otherwise it is finished
 * and shows its outcome. The list and detail pages label the state, so a running session is never shown as finished.
 */
export type SessionState = 'active' | 'finished';

export function sessionState(session: SessionView): SessionState {
  const { busy, idle } = sessionFacts(session);
  return idle === null || (busy !== null && busy > idle) ? 'active' : 'finished';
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
