import type { CatalogModel, Schemas } from '../api/client';
import type { JsonSchema } from './jsonSchema';

export type ModelMode = 'custom' | 'alias';

/** The form state of one custom or alias model. Numbers stay strings until they are validated. */
export type ModelDraft = {
  mode: ModelMode;
  modelId: string;
  name: string;
  aliasOf: string | null;
  context: string;
  input: string;
  output: string;
  tools: boolean;
  temperature: boolean;
  inputModes: string[];
  outputModes: string[];
  reasoningEfforts: string;
  costInput: string;
  costOutput: string;
  costCacheRead: string;
  costCacheWrite: string;
};

/** The server's modality list for capabilities.input and output (management._TEXT_MODALITIES). */
export const MODALITIES = ['text', 'image', 'pdf', 'audio', 'video'] as const;

/** Mirrors management._MODEL_NAME_MAX and the id rule (_model_id: 1-128 characters, no spaces). */
export const MODEL_NAME_MAX = 128;
export const MODEL_ID_MAX = 128;

/** Mirrors management._EFFORT_RE: lowercase, starts with a letter, up to 32 characters. */
const EFFORT_RE = /^[a-z][a-z0-9_-]{0,31}$/;

export function emptyDraft(): ModelDraft {
  return {
    mode: 'custom', modelId: '', name: '', aliasOf: null, context: '', input: '', output: '', tools: false,
    temperature: false, inputModes: ['text'], outputModes: ['text'], reasoningEfforts: '', costInput: '',
    costOutput: '', costCacheRead: '', costCacheWrite: '',
  };
}

/**
 * The form state of a stored model. An alias (a row with `alias_of`) opens in alias mode with its source preselected;
 * only its name is editable there. A custom model's variants are the reasoning efforts it was written with. A value the
 * catalog does not report is left blank, so saving the form never invents one.
 */
export function draftFromModel(model: CatalogModel): ModelDraft {
  if (model.alias_of) {
    return { ...emptyDraft(), mode: 'alias', modelId: model.id, name: model.name, aliasOf: model.alias_of };
  }
  const text = (value: number | null | undefined) => (typeof value === 'number' ? String(value) : '');
  const modalities = (value: unknown) => (Array.isArray(value) ? value.filter((m): m is string => typeof m === 'string') : []);
  return {
    ...emptyDraft(),
    mode: 'custom',
    modelId: model.id,
    name: model.name,
    context: text(model.limit.context),
    input: text(model.limit.input),
    output: text(model.limit.output),
    tools: model.capabilities.tools === true,
    temperature: model.capabilities.temperature === true,
    inputModes: modalities(model.capabilities.input),
    outputModes: modalities(model.capabilities.output),
    reasoningEfforts: model.variants.join(', '),
    costInput: text(model.cost?.input),
    costOutput: text(model.cost?.output),
    costCacheRead: text(model.cost?.cache_read),
    costCacheWrite: text(model.cost?.cache_write),
  };
}

/**
 * A whole number of at least 1 (the server's _positive_int). Blank is "not given" and returns null. Only plain digits
 * are accepted, and the value must be a safe integer: exponent forms, hex, and values beyond 2^53 are refused.
 */
export function parsePositiveInt(text: string): number | null | 'invalid' {
  const trimmed = text.trim();
  if (trimmed === '') {
    return null;
  }
  const value = Number(trimmed);
  return /^\d+$/.test(trimmed) && Number.isSafeInteger(value) && value >= 1 ? value : 'invalid';
}

/**
 * A price of zero or more (the server's _non_negative). Blank is "not given". The text must be a decimal literal:
 * digits with an optional leading-dot or trailing-dot fraction and an optional exponent (`.5`, `1e3`, `1.5e-2`). Hex,
 * binary and octal forms, signs and digit separators are refused, so `Number()` accepting them does not matter. The
 * value must be finite and not negative.
 */
export function parsePrice(text: string): number | null | 'invalid' {
  const trimmed = text.trim();
  if (trimmed === '') {
    return null;
  }
  if (!/^(\d+\.?\d*|\.\d+)(e[+-]?\d+)?$/i.test(trimmed)) {
    return 'invalid';
  }
  const value = Number(trimmed);
  return Number.isFinite(value) && value >= 0 ? value : 'invalid';
}

export type DraftProblem = 'modelId' | 'name' | 'aliasOf' | 'context' | 'input' | 'output' | 'modalities' | 'efforts'
  | 'cache' | 'price' | 'limitMissing';

/**
 * Client-side checks that mirror the server's rules, so the common mistakes are caught before a request. The server
 * still validates everything; a rejection there is shown as the server's message.
 */
export function draftProblems(draft: ModelDraft, providerCompat: 'openai' | 'anthropic'): DraftProblem[] {
  const problems: DraftProblem[] = [];
  if (draft.modelId.trim() === '' || draft.modelId.length > MODEL_ID_MAX || /\s/.test(draft.modelId)) {
    problems.push('modelId');
  }
  if (draft.mode === 'alias') {
    if (draft.aliasOf === null) {
      problems.push('aliasOf');
    }
    return problems;
  }
  if (draft.name.trim() === '' || draft.name.trim().length > MODEL_NAME_MAX) {
    problems.push('name');
  }
  const context = parsePositiveInt(draft.context);
  if (context === null) {
    problems.push('limitMissing');
  } else if (context === 'invalid') {
    problems.push('context');
  }
  const output = parsePositiveInt(draft.output);
  if (output === null) {
    problems.push('limitMissing');
  } else if (output === 'invalid') {
    problems.push('output');
  }
  if (parsePositiveInt(draft.input) === 'invalid') {
    problems.push('input');
  }
  if (draft.inputModes.length === 0 || draft.outputModes.length === 0) {
    problems.push('modalities');
  }
  const efforts = effortList(draft.reasoningEfforts);
  if (efforts.length > 0 && providerCompat !== 'openai') {
    problems.push('efforts');
  } else if (efforts.some((e) => !EFFORT_RE.test(e)) || new Set(efforts).size !== efforts.length || efforts.length > 16) {
    problems.push('efforts');
  }
  const [read, write] = [parsePrice(draft.costCacheRead), parsePrice(draft.costCacheWrite)];
  if (read === 'invalid' || write === 'invalid' || parsePrice(draft.costInput) === 'invalid'
    || parsePrice(draft.costOutput) === 'invalid') {
    problems.push('price');
  }
  if ((read === null) !== (write === null)) {
    problems.push('cache');
  }
  const priceGiven = draft.costInput.trim() !== '' || draft.costOutput.trim() !== '';
  if (priceGiven && (draft.costInput.trim() === '' || draft.costOutput.trim() === '')) {
    problems.push('price');
  }
  return problems;
}

/** Comma- or space-separated effort names, trimmed, without empties. */
export function effortList(text: string): string[] {
  return text.split(/[\s,]+/).map((e) => e.trim()).filter((e) => e !== '');
}

/**
 * The PUT body for one draft: `{alias_of, name?}` for an alias, or the full custom body. Numbers are parsed here, so the
 * body carries numbers, never strings. Only the fields the server accepts are sent.
 */
export function modelBody(draft: ModelDraft, providerCompat: 'openai' | 'anthropic'): Schemas['ProviderModelIn'] {
  if (draft.mode === 'alias') {
    return { alias_of: draft.aliasOf ?? '', ...(draft.name.trim() ? { name: draft.name.trim() } : {}) };
  }
  const context = parsePositiveInt(draft.context);
  const output = parsePositiveInt(draft.output);
  const input = parsePositiveInt(draft.input);
  const limit: Schemas['ModelLimitIn'] = {
    context: typeof context === 'number' ? context : null,
    output: typeof output === 'number' ? output : null,
    ...(typeof input === 'number' ? { input } : {}),
  };
  const body: Schemas['ProviderModelIn'] = {
    name: draft.name.trim(),
    limit,
    capabilities: { tools: draft.tools, temperature: draft.temperature, input: draft.inputModes, output: draft.outputModes },
  };
  const costInput = parsePrice(draft.costInput);
  const costOutput = parsePrice(draft.costOutput);
  if (typeof costInput === 'number' && typeof costOutput === 'number') {
    const read = parsePrice(draft.costCacheRead);
    const write = parsePrice(draft.costCacheWrite);
    body.cost = {
      input: costInput,
      output: costOutput,
      ...(typeof read === 'number' && typeof write === 'number' ? { cache_read: read, cache_write: write } : {}),
    };
  }
  const efforts = effortList(draft.reasoningEfforts);
  if (efforts.length > 0 && providerCompat === 'openai') {
    body.reasoning_efforts = efforts;
  }
  return body;
}

/** Advanced JSON schema: the ProviderModelIn fields the GUI relies on. The server validates the full body. */
export const MODEL_SCHEMA: JsonSchema = {
  type: 'object',
  additionalProperties: false,
  properties: {
    name: { type: 'string', maxLength: MODEL_NAME_MAX },
    alias_of: { type: 'string' },
    limit: {
      type: 'object',
      additionalProperties: false,
      properties: {
        context: { type: 'integer', minimum: 1 },
        input: { type: 'integer', minimum: 1 },
        output: { type: 'integer', minimum: 1 },
      },
    },
    capabilities: {
      type: 'object',
      additionalProperties: false,
      properties: {
        tools: { type: 'boolean' },
        temperature: { type: 'boolean' },
        input: { type: 'array', items: { type: 'string', enum: [...MODALITIES] } },
        output: { type: 'array', items: { type: 'string', enum: [...MODALITIES] } },
      },
    },
    cost: {
      type: 'object',
      additionalProperties: false,
      properties: {
        input: { type: 'number', minimum: 0 },
        output: { type: 'number', minimum: 0 },
        cache_read: { type: 'number', minimum: 0 },
        cache_write: { type: 'number', minimum: 0 },
      },
    },
    reasoning_efforts: { type: 'array', items: { type: 'string' } },
  },
};
