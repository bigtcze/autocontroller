import { useState } from 'react';
import { Button, Group, Select, Stack, Text } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import type { CatalogModel, RolesResponse } from '../api/client';
import { errorText } from '../api/errors';
import { useClearRole, useSaveRole } from '../api/queries';
import { markApplyNeeded } from '../api/applyState';
import { useQueryClient } from '@tanstack/react-query';
import { catalogRef, modelOptions } from './modelUtils';
import { Notice } from './Notice';

export type RoleName = 'orchestrator' | 'oracle' | 'fixer' | 'designer' | 'explorer';

/** The stored value of one role, as the server reports it. null is the runtime default. */
export type StoredRole = { model: string; variant?: string | null } | null;

/**
 * One native role: its model (searchable, grouped by provider) and reasoning effort, limited to that model's catalog
 * variants. "Default" is null. A stored model that is no longer in the catalog is shown with a warning and kept as it
 * is; nothing is changed silently. Reusable by the setup wizard (#126): it needs only the catalog, the role's stored
 * value and the CSRF token.
 */
export function RoleSelector({ role, label, description, stored, catalog, csrfToken }: {
  role: RoleName;
  label: string;
  description: string;
  stored: StoredRole;
  catalog: CatalogModel[];
  csrfToken: string | null;
}) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const save = useSaveRole(csrfToken);
  const clear = useClearRole(csrfToken);
  const [model, setModel] = useState<string | null>(stored?.model ?? null);
  const [variant, setVariant] = useState<string | null>(stored?.variant ?? null);
  const [message, setMessage] = useState<{ tone: 'ok' | 'error'; text: string } | null>(null);

  const selected = catalog.find((m) => catalogRef(m) === model) ?? null;
  const unknownStored = stored !== null && !catalog.some((m) => catalogRef(m) === stored.model);
  const variants = selected?.variants ?? [];
  const dirty = (model ?? null) !== (stored?.model ?? null) || (variant ?? null) !== (stored?.variant ?? null);

  const applyResult = (data: RolesResponse, text: string) => {
    // A role write always changes what the runtime serves after Apply, so the Apply bar is needed.
    markApplyNeeded(queryClient);
    const next = data.roles[role] ?? null;
    setModel(next?.model ?? null);
    setVariant(next?.variant ?? null);
    setMessage({ tone: 'ok', text });
  };
  const fail = (error: unknown) => setMessage({ tone: 'error', text: errorText(error, t) });

  const saveRole = () => {
    setMessage(null);
    if (model === null) {
      return;
    }
    save.mutate({ role, body: { model, variant } }, {
      onSuccess: (data) => applyResult(data, t('agents.saved')),
      // A 422 invalid_settings names the supported variants; the detail is shown as the runtime's own text.
      onError: fail,
    });
  };

  const useDefault = () => {
    setMessage(null);
    clear.mutate(role, {
      onSuccess: (data) => applyResult(data, t('agents.cleared')),
      onError: fail,
    });
  };

  return (
    <Stack gap="sm" component="section" aria-labelledby={`role-${role}`}>
      <Group justify="space-between" align="flex-start">
        <Stack gap={2}>
          <Text fw={600} id={`role-${role}`}>{label}</Text>
          <Text size="sm" c="dimmed">{description}</Text>
        </Stack>
        <Text size="xs" c="dimmed">
          {stored ? t('agents.current', { model: stored.model }) : t('agents.usingDefault')}
        </Text>
      </Group>

      {unknownStored ? <Notice tone="warn">{t('agents.storedMissing')}</Notice> : null}

      <Select label={t('agents.model')} placeholder={t('agents.modelPlaceholder')} searchable
        value={model} data={modelOptions(catalog)} onChange={(value) => { setModel(value); setVariant(null); }}
        nothingFoundMessage={t('models.empty')} />

      {selected && variants.length === 0 ? <Text size="xs" c="dimmed">{t('agents.noVariants')}</Text> : null}
      <Select label={t('agents.effort')} value={variant ?? ''} allowDeselect={false} disabled={!selected}
        data={[{ value: '', label: t('agents.effortDefault') }, ...variants.map((id) => ({ value: id, label: id }))]}
        onChange={(value) => setVariant(value === null || value === '' ? null : value)} />

      <Group gap="xs">
        <Button size="xs" onClick={saveRole} loading={save.isPending} disabled={model === null || !dirty}>
          {t('agents.save')}
        </Button>
        <Button size="xs" variant="default" onClick={useDefault} loading={clear.isPending}
          disabled={stored === null && model === null}>
          {t('agents.useDefault')}
        </Button>
      </Group>

      {message ? <Notice tone={message.tone === 'ok' ? 'ok' : 'error'}>{message.text}</Notice> : null}
    </Stack>
  );
}
