import { useState } from 'react';
import { Button, Group, Stack, Text, TextInput } from '@mantine/core';
import { Notice } from './Notice';
import { useTranslation } from 'react-i18next';
import { errorText } from '../api/errors';
import { useDiscoverModels } from '../api/queries';

/**
 * A list editor for model ids. Discovery (OpenAI-compatible saved providers only) lists the endpoint's models; the
 * user chooses to add them. Nothing is added silently, and a failed discovery shows the runtime's detail.
 */
export function ModelIdsEditor({ models, onChange, compatibility, canDiscover, csrfToken, providerId }: {
  models: string[];
  onChange: (models: string[]) => void;
  compatibility: 'openai' | 'anthropic';
  canDiscover: boolean;
  csrfToken: string | null;
  providerId: string;
}) {
  const { t } = useTranslation();
  const [draft, setDraft] = useState('');
  const [discovered, setDiscovered] = useState<string[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const discover = useDiscoverModels(providerId, csrfToken);

  /** Adds ids in one update, so several additions never overwrite each other from a stale list. */
  const addAll = (ids: string[]) => {
    const next = [...models];
    for (const raw of ids) {
      const value = raw.trim();
      if (value !== '' && !next.includes(value)) {
        next.push(value);
      }
    }
    onChange(next);
  };
  const add = (id: string) => addAll([id]);

  const runDiscovery = () => {
    setError(null);
    discover.mutate(undefined, {
      onSuccess: (data) => setDiscovered(data.models),
      onError: (failure) => setError(errorText(failure, t)),
    });
  };

  const fresh = (discovered ?? []).filter((id) => !models.includes(id));

  return (
    <Stack gap="xs">
      <Text size="sm" fw={500}>{t('providers.models')}</Text>
      {models.length === 0 ? <Text size="sm" c="dimmed">{t('providers.modelEmpty')}</Text> : null}
      {models.map((id) => (
        <Group key={id} justify="space-between" wrap="nowrap" gap="xs">
          <Text size="sm" ff="monospace">{id}</Text>
          <Button size="compact-xs" variant="subtle" aria-label={t('providers.modelRemove', { id })}
            onClick={() => onChange(models.filter((m) => m !== id))}>
            ×
          </Button>
        </Group>
      ))}
      <Group gap="xs" align="flex-end" wrap="nowrap">
        <TextInput aria-label={t('providers.modelAdd')} placeholder={t('providers.modelPlaceholder')} value={draft} style={{ flex: 1 }}
          onChange={(event) => setDraft(event.currentTarget.value)}
          onKeyDown={(event) => {
            if (event.key === 'Enter') {
              event.preventDefault();
              add(draft);
              setDraft('');
            }
          }} />
        <Button variant="default" onClick={() => { add(draft); setDraft(''); }} disabled={draft.trim() === ''}>
          {t('providers.modelAdd')}
        </Button>
      </Group>
      {compatibility === 'anthropic' || !canDiscover ? (
        <Text size="xs" c="dimmed">{t('providers.discoverManual')}</Text>
      ) : (
        <Group gap="xs">
          <Button variant="default" size="xs" onClick={runDiscovery} loading={discover.isPending}>
            {t('providers.discover')}
          </Button>
          {fresh.length > 0 ? (
            <Button variant="light" size="xs" onClick={() => { addAll(fresh); setDiscovered(null); }}>
              {t('providers.discoverAdd')} ({fresh.length})
            </Button>
          ) : null}
        </Group>
      )}
      {error ? <Notice tone="error">{error}</Notice> : null}
    </Stack>
  );
}
