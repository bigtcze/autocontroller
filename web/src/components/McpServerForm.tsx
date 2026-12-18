import { useState, type FormEvent } from 'react';
import { ActionIcon, Button, Group, NumberInput, Select, Stack, Switch, Text, TextInput, Textarea, Title } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { ApiError, type McpServer } from '../api/client';
import { errorText } from '../api/errors';
import { useDeleteMcp, useSaveMcp } from '../api/queries';
import { ConfirmButton } from './ConfirmButton';
import { Notice } from './Notice';
import { entryFromDraft, hasStoredKey, draftProblems, keyHeaderFor, MCP_RESERVED, REDACTED, visibleHeaders,
  type KeyAction, type KeyValue, type McpDraft, type McpProblem } from './mcpForm';

type Props = {
  /** The server being edited, or null for a new one. */
  existing: McpServer | null;
  csrfToken: string | null;
  onSaved?: (name: string) => void;
  onDeleted?: () => void;
};

/** The form's entry for a stored server (or an empty new one). Stored placeholders come back as they were shown. */
function draftFrom(existing: McpServer | null): McpDraft {
  const entry = (existing?.entry ?? {}) as Record<string, unknown>;
  const env = (entry.environment ?? {}) as Record<string, unknown>;
  return {
    name: existing?.name ?? '',
    type: entry.type === 'remote' ? 'remote' : 'local',
    commandText: Array.isArray(entry.command) ? entry.command.map(String).join('\n') : '',
    environment: Object.entries(env).map(([key, value]) => ({ key, value: String(value) })),
    url: typeof entry.url === 'string' ? entry.url : '',
    headers: visibleHeaders(existing?.name ?? '', (entry.headers ?? {}) as Record<string, unknown>),
    useOauth: entry.oauth !== undefined && entry.oauth !== false,
    timeoutText: typeof entry.timeout === 'number' ? String(entry.timeout) : '',
    codemode: entry.codemode !== false,
    disabled: entry.disabled === true,
    keyAction: 'keep' as KeyAction,
    // The stored key is never shown: the field stays empty and the note says a key is stored.
    apiKey: '',
  };
}

/**
 * Add or edit one native MCP server. The form sends the whole entry: keys the form does not own (protocol, pool, the
 * OAuth object) come from the stored entry, and stored secrets go back as the placeholder, which the server restores.
 * Local commands are one argument per line (no shell splitting). The Exa / Context7 key helper writes one header.
 */
export function McpServerForm({ existing, csrfToken, onSaved, onDeleted }: Props) {
  const { t } = useTranslation();
  const isNew = existing === null;
  const [draft, setDraft] = useState<McpDraft>(() => draftFrom(existing));
  const [problems, setProblems] = useState<McpProblem[]>([]);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const save = useSaveMcp(csrfToken);
  const remove = useDeleteMcp(csrfToken);
  const storedEntry = (existing?.entry ?? null) as Record<string, unknown> | null;
  const keyHeader = keyHeaderFor(draft.name);
  const keyStored = existing !== null && hasStoredKey(existing.name, (storedEntry?.headers ?? {}) as Record<string, unknown>);
  const set = <K extends keyof McpDraft>(key: K, value: McpDraft[K]) => setDraft((d) => ({ ...d, [key]: value }));

  const problemText: Record<McpProblem, string> = {
    name: t('mcp.nameInvalid'),
    task: t('mcp.nameInvalid'),
    command: t('mcp.commandRequired'),
    url: t('mcp.urlInvalid'),
    timeout: t('mcp.timeoutInvalid'),
  };

  const submit = (event: FormEvent) => {
    event.preventDefault();
    setMessage(null);
    setError(null);
    const found = draftProblems(draft, isNew);
    setProblems(found);
    if (found.length > 0) {
      return;
    }
    const name = isNew ? draft.name : existing.name;
    const entry = entryFromDraft(name, draft, storedEntry);
    save.mutate({ name, entry }, {
      onSuccess: (written) => {
        setMessage(t('mcp.saved'));
        set('apiKey', '');
        set('keyAction', 'keep');
        onSaved?.(written.name);
      },
      onError: (failure) => {
        if (failure instanceof ApiError && failure.status === 422) {
          // The server's message names the field and never echoes a secret; it is shown as is.
          setError(failure.detail || errorText(failure, t));
          return;
        }
        setError(errorText(failure, t));
      },
    });
  };

  return (
    <form onSubmit={submit} noValidate aria-labelledby="mcp-form-title">
      <Stack gap="md">
        <Title order={3} id="mcp-form-title">{isNew ? t('mcp.newTitle') : t('mcp.editTitle', { name: existing.name })}</Title>
        {message ? <Notice tone="ok">{message}</Notice> : null}
        {error ? <Notice tone="error">{error}</Notice> : null}

        {isNew ? (
          <TextInput label={t('mcp.name')} description={t('mcp.nameHint')} value={draft.name} required autoComplete="off"
            error={problems.includes('task') ? t('mcp.nameInvalid') : problems.includes('name') ? problemText.name : undefined}
            onChange={(event) => set('name', event.currentTarget.value)} />
        ) : null}

        <Select label={t('mcp.type')} value={draft.type} allowDeselect={false}
          data={[{ value: 'local', label: t('mcp.typeLocal') }, { value: 'remote', label: t('mcp.typeRemote') }]}
          onChange={(value) => set('type', value === 'remote' ? 'remote' : 'local')} />

        {draft.type === 'local' ? (
          <>
            <Textarea label={t('mcp.command')} description={t('mcp.commandHint')} value={draft.commandText} autosize minRows={2}
              required error={problems.includes('command') ? problemText.command : undefined}
              onChange={(event) => set('commandText', event.currentTarget.value)} />
            <KeyValueRows label={t('mcp.environment')} hint={t('mcp.environmentHint')} rows={draft.environment}
              onChange={(rows) => set('environment', rows)} />
          </>
        ) : (
          <>
            <TextInput label={t('mcp.url')} value={draft.url} type="url" required autoComplete="off"
              error={problems.includes('url') ? problemText.url : undefined}
              onChange={(event) => set('url', event.currentTarget.value)} />
            {keyHeader ? (
              <KeyHelper name={draft.name} stored={keyStored} action={draft.keyAction} apiKey={draft.apiKey}
                onAction={(action) => set('keyAction', action)} onKey={(value) => set('apiKey', value)} />
            ) : null}
            <KeyValueRows label={t('mcp.headers')} hint={t('mcp.headersHint')} rows={draft.headers}
              onChange={(rows) => set('headers', rows)} />
            <Switch label={t('mcp.useOauth')} description={t('mcp.useOauthHint')} checked={draft.useOauth}
              onChange={(event) => set('useOauth', event.currentTarget.checked)} />
          </>
        )}

        <NumberInput label={t('mcp.timeout')} value={draft.timeoutText === '' ? '' : Number(draft.timeoutText)}
          min={1} allowNegative={false} allowDecimal={false}
          error={problems.includes('timeout') ? problemText.timeout : undefined}
          onChange={(value) => set('timeoutText', value === '' ? '' : String(value))} />
        <Switch label={t('mcp.codemode')} description={t('mcp.codemodeHint')} checked={draft.codemode}
          onChange={(event) => set('codemode', event.currentTarget.checked)} />
        <Switch label={t('mcp.disabled')} description={t('mcp.disabledHint')} checked={draft.disabled}
          onChange={(event) => set('disabled', event.currentTarget.checked)} />

        <Group justify="space-between">
          <Button type="submit" loading={save.isPending} disabled={draft.name === MCP_RESERVED && isNew}>
            {t('mcp.save')}
          </Button>
          {existing && existing.source === 'native' ? (
            <ConfirmButton
              label={t('mcp.delete')}
              title={t('mcp.deleteTitle')}
              body={t('mcp.deleteBody')}
              confirmLabel={t('mcp.deleteConfirm')}
              cancelLabel={t('mcp.cancel')}
              loading={remove.isPending}
              onConfirm={() => remove.mutate(existing.name, {
                onSuccess: () => onDeleted?.(),
                onError: (failure) => setError(errorText(failure, t)),
              })}
            />
          ) : null}
        </Group>
      </Stack>
    </form>
  );
}

/**
 * The key helper: the key stays out of view. A stored key shows only "key stored" and the placeholder; typing a new
 * key replaces it, and removing deletes the header. Both servers work without a key (rate limited).
 */
function KeyHelper({ name, stored, action, apiKey, onAction, onKey }: {
  name: string;
  stored: boolean;
  action: KeyAction;
  apiKey: string;
  onAction: (action: KeyAction) => void;
  onKey: (value: string) => void;
}) {
  const { t } = useTranslation();
  const header = keyHeaderFor(name)?.header ?? '';
  return (
    <Stack gap="xs" role="group" aria-label={t('mcp.keyTitle')}>
      <Text size="sm" fw={500}>{t('mcp.keyTitle')}</Text>
      <Text size="xs" c="dimmed">{t('mcp.keyHelp')}</Text>
      <Text size="xs" c="dimmed">{header}</Text>
      <Text size="sm">{stored && action !== 'remove' ? t('mcp.keyStored') : t('mcp.keyNone')}</Text>
      {action === 'remove' ? <Text size="xs">{t('mcp.keyRemoved')}</Text> : null}
      <TextInput type="password" label={t('mcp.keyNew')} value={apiKey} autoComplete="off"
        placeholder={stored ? REDACTED : ''}
        onChange={(event) => {
          onKey(event.currentTarget.value);
          onAction(event.currentTarget.value.trim() === '' ? 'keep' : 'set');
        }} />
      {stored ? (
        <Button size="xs" variant="default" style={{ alignSelf: 'flex-start' }}
          onClick={() => { onKey(''); onAction('remove'); }}>
          {t('mcp.keyRemove')}
        </Button>
      ) : null}
    </Stack>
  );
}

/** Key/value rows (environment, headers). Values of a stored credential-named header keep their placeholder. */
function KeyValueRows({ label, hint, rows, onChange }: {
  label: string;
  hint: string;
  rows: KeyValue[];
  onChange: (rows: KeyValue[]) => void;
}) {
  const { t } = useTranslation();
  const update = (index: number, patch: Partial<KeyValue>) =>
    onChange(rows.map((row, i) => (i === index ? { ...row, ...patch } : row)));
  return (
    <Stack gap="xs" role="group" aria-label={label}>
      <Text size="sm" fw={500}>{label}</Text>
      <Text size="xs" c="dimmed">{hint}</Text>
      {rows.map((row, index) => (
        <Group key={index} gap="xs" wrap="nowrap" align="flex-end">
          <TextInput aria-label={`${label} ${t('mcp.key')} ${index + 1}`} placeholder={t('mcp.key')} value={row.key}
            style={{ flex: 1 }} autoComplete="off" onChange={(event) => update(index, { key: event.currentTarget.value })} />
          <TextInput aria-label={`${label} ${t('mcp.value')} ${index + 1}`} placeholder={t('mcp.value')} value={row.value}
            style={{ flex: 1 }} autoComplete="off" onChange={(event) => update(index, { value: event.currentTarget.value })} />
          <ActionIcon variant="default" size="lg" aria-label={t('mcp.removeRow', { index: index + 1 })}
            onClick={() => onChange(rows.filter((_, i) => i !== index))}>
            ×
          </ActionIcon>
        </Group>
      ))}
      <Button size="xs" variant="default" style={{ alignSelf: 'flex-start' }}
        onClick={() => onChange([...rows, { key: '', value: '' }])}>
        {t('mcp.addRow')}
      </Button>
    </Stack>
  );
}
