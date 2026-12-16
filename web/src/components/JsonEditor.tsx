import { useState } from 'react';
import { Alert, Stack, Textarea, Text } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { parseJson, validateAgainstSchema, type FieldError, type JsonSchema } from './jsonSchema';

/**
 * Reusable advanced JSON editor: edits raw JSON text, validates it against a schema on every change and shows
 * field-level errors. It does not save anything itself; `onValidChange` receives only a valid parsed value.
 */
export function JsonEditor({ label, initialText, schema, onValidChange }: {
  label: string;
  initialText: string;
  schema: JsonSchema;
  onValidChange?: (value: unknown) => void;
}) {
  const { t } = useTranslation();
  const [text, setText] = useState(initialText);
  const [errors, setErrors] = useState<FieldError[]>([]);

  const change = (next: string) => {
    setText(next);
    const parsed = parseJson(next);
    if (!parsed.ok) {
      setErrors(parsed.errors.map((error) => ({ path: '', message: t('json.invalidSyntax', { message: error.message }) })));
      return;
    }
    const found = validateAgainstSchema(parsed.value, schema);
    setErrors(found.map((error) => ({ path: error.path, message: t('json.invalidValue', { path: error.path || '/', message: error.message }) })));
    if (found.length === 0) {
      onValidChange?.(parsed.value);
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
              <Text key={error.path + error.message} size="sm">{error.message}</Text>
            ))}
          </Stack>
        </Alert>
      ) : (
        <Text size="xs" c="dimmed">{t('json.valid')}</Text>
      )}
    </Stack>
  );
}
