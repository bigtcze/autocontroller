// A deliberately small validator for the advanced JSON editor: it checks a subset of JSON Schema (type, required,
// properties, additionalProperties, enum, minimum/maximum, minLength/maxLength, items). It is pure and side-effect
// free. It returns stable problem codes and typed parameters, never prose: the UI translates them (json.* in en.ts).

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

/** One problem. The parameters are typed per code so each translation gets exactly the values it interpolates. */
export type JsonProblem =
  | { code: 'type'; params: { expected: string; actual: string } }
  | { code: 'enum'; params: { options: string } }
  | { code: 'minimum' | 'maximum'; params: { limit: number } }
  | { code: 'minLength' | 'maxLength'; params: { limit: number } }
  | { code: 'required' | 'additionalProperty'; params?: undefined };

/** A problem at a JSON-pointer-like path ('' for the root). */
export type FieldError = JsonProblem & { path: string };

export type ParseResult =
  | { ok: true; value: unknown; errors: [] }
  | { ok: false; value: null; syntaxMessage: string };

export function parseJson(text: string): ParseResult {
  try {
    return { ok: true, value: JSON.parse(text), errors: [] };
  } catch (error) {
    return { ok: false, value: null, syntaxMessage: error instanceof SyntaxError ? error.message : '' };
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

/** Validates a parsed value. Returns every problem with its path. */
export function validateAgainstSchema(value: unknown, schema: JsonSchema, path = ''): FieldError[] {
  const errors: FieldError[] = [];
  const add = (problem: JsonProblem, where = path) => errors.push({ ...problem, path: where });

  if (schema.type && !matchesType(value, schema.type)) {
    add({ code: 'type', params: { expected: schema.type, actual: typeOf(value) } });
    return errors;
  }
  if (schema.enum && !schema.enum.some((option) => JSON.stringify(option) === JSON.stringify(value))) {
    add({ code: 'enum', params: { options: schema.enum.map((option) => JSON.stringify(option)).join(', ') } });
  }
  if (typeof value === 'number') {
    if (schema.minimum !== undefined && value < schema.minimum) add({ code: 'minimum', params: { limit: schema.minimum } });
    if (schema.maximum !== undefined && value > schema.maximum) add({ code: 'maximum', params: { limit: schema.maximum } });
  }
  if (typeof value === 'string') {
    if (schema.minLength !== undefined && value.length < schema.minLength) {
      add({ code: 'minLength', params: { limit: schema.minLength } });
    }
    if (schema.maxLength !== undefined && value.length > schema.maxLength) {
      add({ code: 'maxLength', params: { limit: schema.maxLength } });
    }
  }
  if (Array.isArray(value) && schema.items) {
    value.forEach((item, index) => errors.push(...validateAgainstSchema(item, schema.items!, `${path}/${index}`)));
  }
  if (value !== null && typeof value === 'object' && !Array.isArray(value)) {
    const record = value as Record<string, unknown>;
    for (const key of schema.required ?? []) {
      if (!(key in record)) add({ code: 'required' }, `${path}/${key}`);
    }
    for (const [key, child] of Object.entries(record)) {
      const childSchema = schema.properties?.[key];
      if (childSchema) {
        errors.push(...validateAgainstSchema(child, childSchema, `${path}/${key}`));
      } else if (schema.additionalProperties === false) {
        add({ code: 'additionalProperty' }, `${path}/${key}`);
      }
    }
  }
  return errors;
}
