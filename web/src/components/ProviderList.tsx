import { useMemo, useState } from 'react';
import { Badge, Checkbox, Group, Stack, Text, TextInput, UnstyledButton } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import type { Provider } from '../api/client';
import { isConnected, matchesQuery, needsSignIn, sortProviders } from './providerUtils';
import { EmptyState } from './StateViews';
import { StatusLabel } from './StatusBadge';
import classes from '../theme/console.module.css';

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
            aria-pressed={provider.id === selectedId} className={`${classes.choice} ${classes.focus}`}
            data-selected={provider.id === selectedId || undefined}>
            <Group justify="space-between" gap="xs">
              <Text size="sm" fw={500} lineClamp={1}>{provider.name ?? provider.id}</Text>
              <Group gap="xs" wrap="nowrap">
                {isConnected(provider) ? <StatusLabel tone="ok">{t('providers.connected')}</StatusLabel> : null}
                {needsSignIn(provider) ? <StatusLabel tone="attention">{t('providers.needsSignIn')}</StatusLabel> : null}
                {!isConnected(provider) && !needsSignIn(provider) && provider.configured ? (
                  <StatusLabel tone="idle">{t('providers.configured')}</StatusLabel>
                ) : null}
                {provider.custom ? <Badge color="gray" size="sm">{t('providers.custom')}</Badge> : null}
              </Group>
            </Group>
            <Text size="xs" c="dimmed" ff="monospace" lineClamp={1}>{provider.id}</Text>
          </UnstyledButton>
        ))}
      </Stack>
    </Stack>
  );
}
