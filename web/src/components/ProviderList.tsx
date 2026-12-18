import { useMemo, useState } from 'react';
import { Badge, Checkbox, Group, Stack, Text, TextInput, UnstyledButton } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import type { Provider } from '../api/client';
import { isConnected, matchesQuery, needsSignIn, sortProviders } from './providerUtils';
import { EmptyState } from './StateViews';

/**
 * Searchable provider list, connected and configured providers first. Each row is a button, so the list is keyboard
 * reachable and the selected provider is announced with aria-pressed. Reusable by the setup wizard (#126).
 */
export function ProviderList({ providers, selectedId, onSelect }: {
  providers: Provider[];
  selectedId: string | null;
  onSelect: (id: string) => void;
}) {
  const { t } = useTranslation();
  const [query, setQuery] = useState('');
  const [connectedOnly, setConnectedOnly] = useState(false);

  const visible = useMemo(
    () => sortProviders(providers).filter((p) => (!connectedOnly || isConnected(p)) && matchesQuery(p, query)),
    [providers, query, connectedOnly],
  );

  return (
    <Stack gap="sm">
      <TextInput type="search" label={t('providers.search')} value={query}
        onChange={(event) => setQuery(event.currentTarget.value)} />
      <Checkbox label={t('providers.filterConnected')} checked={connectedOnly}
        onChange={(event) => setConnectedOnly(event.currentTarget.checked)} />
      {visible.length === 0 ? <EmptyState message={t('providers.empty')} /> : null}
      <Stack gap={4} role="group" aria-label={t('providers.list')}>
        {visible.map((provider) => (
          <UnstyledButton key={provider.id} onClick={() => onSelect(provider.id)}
            aria-pressed={provider.id === selectedId} p="xs"
            style={{ borderRadius: 6, background: provider.id === selectedId ? 'var(--mantine-color-default-hover)' : undefined }}>
            <Group justify="space-between" wrap="nowrap" gap="xs">
              <Text size="sm" fw={500} lineClamp={1}>{provider.name ?? provider.id}</Text>
              <Group gap={4} wrap="nowrap">
                {isConnected(provider) ? <Badge color="green" variant="light" size="sm">{t('providers.connected')}</Badge> : null}
                {needsSignIn(provider) ? <Badge color="yellow" variant="light" size="sm">{t('providers.needsSignIn')}</Badge> : null}
                {!isConnected(provider) && !needsSignIn(provider) && provider.configured ? (
                  <Badge color="blue" variant="light" size="sm">{t('providers.configured')}</Badge>
                ) : null}
                {provider.custom ? <Badge color="gray" variant="light" size="sm">{t('providers.custom')}</Badge> : null}
              </Group>
            </Group>
            <Text size="xs" c="dimmed" ff="monospace" lineClamp={1}>{provider.id}</Text>
          </UnstyledButton>
        ))}
      </Stack>
    </Stack>
  );
}
