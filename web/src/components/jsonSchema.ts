// A deliberately small validator for the advanced JSON editor: it checks a subset of JSON Schema (type, required,
// properties, additionalProperties, enum, minimum/maximum, minLength/maxLength, items). It is pure and side-effect
// free; callers pass a schema object and receive field-level messages (no exceptions for bad input).

export type JsonSchema = {
  type?: 'object' | 'array' | 'string' | 'number' | 'integer' | 'boolean' | 'null';
  required?: string[];
  properties?: Record<string, JsonSchema>;
  additionalProperties?: boolean;
  items?: JsonSchema;
  enum?: unknown[];
  minimum?: number;
  maximum?: number;
  minLength?: number;
  maxLength?: number;
};

export type FieldError = { path: string; message: string };

export type ParseResult =
  | { ok: true; value: unknown; errors: [] }
  | { ok: false; value: null; errors: [FieldError] };

export function parseJson(text: string): ParseResult {
  try {
    return { ok: true, value: JSON.parse(text), errors: [] };
  } catch (error) {
    const message = error instanceof SyntaxError ? error.message : 'invalid JSON';
    return { ok: false, value: null, errors: [{ path: '', message }] };
  }
}

function typeOf(value: unknown): string {
  if (value === null) return 'null';
  if (Array.isArray(value)) return 'array';
  return typeof value;
}

function matchesType(value: unknown, type: NonNullable<JsonSchema['type']>): boolean {
  if (type === 'integer') return typeof value === 'number' && Number.isInteger(value);
  return typeOf(value) === type;
}

/** Validates a parsed value. Returns every problem with its JSON-pointer-like path ('' for the root). */
export function validateAgainstSchema(value: unknown, schema: JsonSchema, path = ''): FieldError[] {
  const errors: FieldError[] = [];
  const at = (message: string, where = path) => errors.push({ path: where, message });

  if (schema.type && !matchesType(value, schema.type)) {
    at(`expected ${schema.type}, got ${typeOf(value)}`);
    return errors;
  }
  if (schema.enum && !schema.enum.some((option) => JSON.stringify(option) === JSON.stringify(value))) {
    at(`must be one of ${schema.enum.map((option) => JSON.stringify(option)).join(', ')}`);
  }
  if (typeof value === 'number') {
    if (schema.minimum !== undefined && value < schema.minimum) at(`must be at least ${schema.minimum}`);
    if (schema.maximum !== undefined && value > schema.maximum) at(`must be at most ${schema.maximum}`);
  }
  if (typeof value === 'string') {
    if (schema.minLength !== undefined && value.length < schema.minLength) at(`must be at least ${schema.minLength} characters`);
    if (schema.maxLength !== undefined && value.length > schema.maxLength) at(`must be at most ${schema.maxLength} characters`);
  }
  if (Array.isArray(value) && schema.items) {
    value.forEach((item, index) => errors.push(...validateAgainstSchema(item, schema.items!, `${path}/${index}`)));
  }
  if (value !== null && typeof value === 'object' && !Array.isArray(value)) {
    const record = value as Record<string, unknown>;
    for (const key of schema.required ?? []) {
      if (!(key in record)) at(`is required`, `${path}/${key}`);
    }
    for (const [key, child] of Object.entries(record)) {
      const childSchema = schema.properties?.[key];
      if (childSchema) {
        errors.push(...validateAgainstSchema(child, childSchema, `${path}/${key}`));
      } else if (schema.additionalProperties === false) {
        at('is not allowed here', `${path}/${key}`);
      }
    }
  }
  return errors;
}
