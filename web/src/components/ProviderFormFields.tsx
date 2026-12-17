import { Checkbox, Select, Stack, TextInput } from '@mantine/core';
import { activeFields, isSupportedField, type FormAnswers, type FormField, type FormValue } from './providerUtils';

/** Renders the active, supported fields. Unsupported active fields get a visible note; the caller blocks submission. */
export function ProviderFormFields({ fields, answers, onChange, disabled }: {
  fields: FormField[];
  answers: FormAnswers;
  onChange: (key: string, value: FormValue) => void;
  disabled?: boolean;
}) {
  const active = activeFields(fields, answers);
  return (
    <Stack gap="sm">
      {active.map((field) => {
        const label = field.title ?? field.key;
        const description = field.description;
        if (field.type === 'boolean') {
          return (
            <Checkbox key={field.key} label={label} description={description} disabled={disabled}
              checked={answers[field.key] === true}
              onChange={(event) => onChange(field.key, event.currentTarget.checked)} />
          );
        }
        // A select is only offered for fixed options; a `custom` select accepts any text, so it stays a text input.
        if (isSupportedField(field) && field.options && field.options.length > 0 && !field.custom) {
          return (
            <Select key={field.key} label={label} description={description} required={field.required}
              disabled={disabled} data={field.options.map((o) => ({ value: o.value, label: o.label }))}
              value={typeof answers[field.key] === 'string' ? (answers[field.key] as string) : null}
              onChange={(value) => onChange(field.key, value ?? '')} />
          );
        }
        if (isSupportedField(field)) {
          return (
            <TextInput key={field.key} label={label} description={description} required={field.required}
              disabled={disabled} placeholder={field.placeholder}
              value={typeof answers[field.key] === 'string' ? (answers[field.key] as string) : ''}
              onChange={(event) => onChange(field.key, event.currentTarget.value)} />
          );
        }
        // Unsupported fields are reported once, by the form that owns the submit (ProviderMethodForm).
        return null;
      })}
    </Stack>
  );
}
