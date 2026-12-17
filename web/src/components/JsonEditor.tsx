import { useMemo, useState } from 'react';
import { Alert, Stack, Textarea, Text } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { parseJson, validateAgainstSchema, type FieldError, type JsonSchema } from './jsonSchema';

type Problem = { key: string; message: string };

/** The messages for the current text: a syntax error, or every schema problem. Empty when the text is valid. */
function problemsFor(text: string, schema: JsonSchema, t: TFunction): Problem[] {
  const parsed = parseJson(text);
  if (!parsed.ok) {
    return [{ key: 'syntax', message: t('json.invalidSyntax', { message: parsed.syntaxMessage }) }];
  }
  return validateAgainstSchema(parsed.value, schema).map((error) => ({
    key: `${error.path}:${error.code}`,
    message: t('json.invalidValue', { path: error.path || '/', message: problemText(error, t) }),
  }));
}

/** One literal key per problem code, so a missing or misspelt translation is a compile error. */
function problemText(problem: FieldError, t: TFunction): string {
  switch (problem.code) {
    case 'type': return t('json.problem.type', problem.params);
    case 'enum': return t('json.problem.enum', problem.params);
    case 'minimum': return t('json.problem.minimum', problem.params);
    case 'maximum': return t('json.problem.maximum', problem.params);
    case 'minLength': return t('json.problem.minLength', problem.params);
    case 'maxLength': return t('json.problem.maxLength', problem.params);
    case 'required': return t('json.problem.required');
    case 'additionalProperty': return t('json.problem.additionalProperty');
  }
}

/**
 * Reusable advanced JSON editor: edits raw JSON text, validates it against a schema on every change and shows
 * field-level errors. It does not save anything itself; `onValidChange` receives only a valid parsed value.
 */
export function JsonEditor({ label, initialText, schema, onValidChange, onInvalid }: {
  label: string;
  initialText: string;
  schema: JsonSchema;
  onValidChange?: (value: unknown) => void;
  /** Called when an edit leaves the text invalid, so a caller never keeps an earlier valid value as current. */
  onInvalid?: () => void;
}) {
  const { t } = useTranslation();
  const [text, setText] = useState(initialText);
  // Problems are derived from the text on every render, so the initial text is checked too.
  const errors = useMemo<Problem[]>(() => problemsFor(text, schema, t), [text, schema, t]);

  const change = (next: string) => {
    setText(next);
    const parsed = parseJson(next);
    if (parsed.ok && validateAgainstSchema(parsed.value, schema).length === 0) {
      onValidChange?.(parsed.value);
    } else {
      onInvalid?.();
    }
  };

  return (
    <Stack gap="xs">
      <Textarea label={label} value={text} onChange={(event) => change(event.currentTarget.value)} autosize minRows={8}
        styles={{ input: { fontFamily: 'var(--mantine-font-family-monospace)', fontSize: 13 } }}
        error={errors.length > 0} aria-invalid={errors.length > 0} />
      {errors.length > 0 ? (
        <Alert color="red" variant="light" role="alert">
          <Stack gap={2}>
            {errors.map((error) => (
              <Text key={error.key} size="sm">{error.message}</Text>
            ))}
          </Stack>
        </Alert>
      ) : (
        <Text size="xs" c="dimmed">{t('json.valid')}</Text>
      )}
    </Stack>
  );
}
