import { useMemo, useState } from 'react';
import { Badge, Button, Drawer, Group, Paper, Select, Stack, Table, Text, TextInput, Title, UnstyledButton } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { errorText } from '../api/errors';
import { useModels, useProviders, useRefreshModels, useSession, useStatus } from '../api/queries';
import { ApiError, type CatalogModel } from '../api/client';
import { ErrorState, EmptyState, LoadingState } from '../components/StateViews';
import { Notice } from '../components/Notice';
import { displayValue, formatFlag, formatModalities, lastRefreshedAt, matchesModel, scopedModels } from '../components/modelUtils';
import { ModelEditor } from '../components/ModelEditor';

/**
 * A refresh that found the runtime down (runtime_unavailable) or reachable but still loading its model list
 * (runtime_not_ready, #301). Both are 503 and both leave the stored catalog unchanged.
 */
function runtimeDown(error: unknown): boolean {
  return error instanceof ApiError && (error.code === 'runtime_unavailable' || error.code === 'runtime_not_ready');
}

/**
 * Models: the persisted catalog for the configured providers, searchable and filterable, with a refresh action. The
 * catalog is stored in the database and GET /api/v1/models serves it without the runtime, but the page also needs
 * GET /api/v1/providers (the offered providers), which needs the running runtime: with the runtime stopped the page
 * shows the providers error and no table. A refresh that finds the runtime down or not ready says so and keeps the
 * stored catalog. Custom models of custom providers can be added, edited and removed from here.
 */
export function ModelsPage({ embedded = false }: { embedded?: boolean }) {
  const { t } = useTranslation();
  const session = useSession();
  const csrfToken = session.data?.csrf_token ?? null;
  const status = useStatus();
  // #301: a stopped upgrade. The empty catalog is not "connect a provider"; refresh is refused until the migration.
  const pendingMigration = status.data?.database?.state === 'pending_migration';
  const models = useModels();
  const providers = useProviders();
  const refresh = useRefreshModels(csrfToken);
  const [providerFilter, setProviderFilter] = useState<string | null>(null);
  const [query, setQuery] = useState('');
  // The open editor: a custom provider, and the model being edited (null when adding a new one).
  const [editing, setEditing] = useState<{ provider: string; model: CatalogModel | null } | null>(null);

  const scoped = useMemo(
    () => scopedModels(models.data?.models ?? [], providers.data?.providers ?? []),
    [models.data, providers.data],
  );
  const visible = useMemo(
    () => scoped.filter((m) => (providerFilter === null || m.provider === providerFilter) && matchesModel(m, query)),
    [scoped, providerFilter, query],
  );
  const providerOptions = useMemo(
    () => [...new Set(scoped.map((m) => m.provider))].sort().map((id) => ({ value: id, label: id })),
    [scoped],
  );
  const refreshed = lastRefreshedAt(models.data?.models ?? []);
  const unknown = t('models.unknown');
  const customProviders = (providers.data?.providers ?? []).filter((p) => p.custom);
  const editingProvider = editing ? (providers.data?.providers ?? []).find((p) => p.id === editing.provider) ?? null : null;

  return (
    <Stack gap="lg">
      <Group justify="space-between" align="flex-start">
        <Stack gap={2}>
          {embedded ? null : <Title order={2}>{t('models.title')}</Title>}
          <Text size="sm" c="dimmed">{t('models.intro')}</Text>
        </Stack>
        <Stack gap={4} align="flex-end">
          <Group gap="xs">
            {customProviders.length > 0 ? (
              <Select aria-label={t('models.addCustom')} placeholder={t('models.addCustom')} w={200} value={null}
                data={customProviders.map((p) => ({ value: p.id, label: p.name ?? p.id }))}
                onChange={(value) => value && setEditing({ provider: value, model: null })} />
            ) : null}
            {/* Refused by the server while the database is pending (docs/WEB.md), so it is not offered (#301). */}
            <Button size="xs" variant="default" onClick={() => refresh.mutate(undefined)} loading={refresh.isPending}
              disabled={pendingMigration}>
              {t('models.refresh')}
            </Button>
          </Group>
          <Text size="xs" c="dimmed">
            {refreshed ? t('models.lastRefreshed', { time: refreshed.toLocaleString() }) : t('models.neverRefreshed')}
          </Text>
        </Stack>
      </Group>

      {refresh.isSuccess ? <Notice tone="ok">{t('models.refreshed')}</Notice> : null}
      {refresh.isError && runtimeDown(refresh.error) ? <Notice tone="warn">{t('models.refreshUnavailable')}</Notice> : null}
      {refresh.isError && !runtimeDown(refresh.error) ? <Notice tone="error">{errorText(refresh.error, t)}</Notice> : null}

      {models.isPending || providers.isPending ? <LoadingState /> : null}
      {models.isError ? <ErrorState error={models.error} onRetry={() => void models.refetch()} /> : null}
      {providers.isError ? <ErrorState error={providers.error} onRetry={() => void providers.refetch()} /> : null}

      {models.data && providers.data && models.data.models.length === 0 ? (
        <EmptyState message={pendingMigration ? t('models.catalogPending') : t('models.catalogEmpty')} />
      ) : null}

      {models.data && providers.data && models.data.models.length > 0 ? (
        <>
          <Group align="flex-end" wrap="wrap">
            <TextInput type="search" label={t('models.search')} value={query} style={{ flex: 1, minWidth: 220 }}
              onChange={(event) => setQuery(event.currentTarget.value)} />
            <Select label={t('models.allProviders')} aria-label={t('models.allProviders')} clearable
              value={providerFilter} data={providerOptions} onChange={setProviderFilter} w={220} />
          </Group>

          {visible.length === 0 ? <EmptyState message={t('models.empty')} /> : (
            <Paper withBorder radius="md">
              <Table.ScrollContainer minWidth={760}>
                <Table verticalSpacing="sm">
                  <Table.Thead>
                    <Table.Tr>
                      <Table.Th>{t('models.modelId')}</Table.Th>
                      <Table.Th>{t('models.context')}</Table.Th>
                      <Table.Th>{t('models.input')}</Table.Th>
                      <Table.Th>{t('models.output')}</Table.Th>
                      <Table.Th>{t('models.tools')}</Table.Th>
                      <Table.Th>{t('models.temperature')}</Table.Th>
                      <Table.Th>{t('models.modalities')}</Table.Th>
                      <Table.Th>{t('models.variants')}</Table.Th>
                      <Table.Th>{t('models.price')}</Table.Th>
                      <Table.Th>{t('models.structured')}</Table.Th>
                    </Table.Tr>
                  </Table.Thead>
                  <Table.Tbody>
                    {visible.map((model) => (
                      <ModelRow key={`${model.provider}/${model.id}`} model={model} unknown={unknown}
                        onEdit={model.status === 'custom' ? () => setEditing({ provider: model.provider, model }) : null} />
                    ))}
                  </Table.Tbody>
                </Table>
              </Table.ScrollContainer>
            </Paper>
          )}
        </>
      ) : null}

      <Drawer opened={editing !== null && editingProvider !== null} onClose={() => setEditing(null)} position="right"
        size="lg" title={editing?.model ? t('models.editCustom') : t('models.addCustom')}>
        {editing && editingProvider ? (
          <ModelEditor key={`${editing.provider}:${editing.model?.id ?? 'new'}`} providerId={editing.provider}
            compatibility={editingProvider.compatibility === 'anthropic' ? 'anthropic' : 'openai'}
            catalog={models.data?.models ?? []} existing={editing.model} csrfToken={csrfToken}
            onDone={() => setEditing(null)} />
        ) : null}
      </Drawer>
    </Stack>
  );
}

function ModelRow({ model, unknown, onEdit }: { model: CatalogModel; unknown: string; onEdit: (() => void) | null }) {
  const { t } = useTranslation();
  const flags = { yes: t('models.yes'), no: t('models.no'), unknown };
  const price = model.cost;
  return (
    <Table.Tr>
      <Table.Td>
        {onEdit ? (
          <UnstyledButton onClick={onEdit} aria-label={`${t('models.editCustom')}: ${model.provider}/${model.id}`}>
            <Text size="sm" fw={500} ff="monospace" td="underline">{model.provider}/{model.id}</Text>
          </UnstyledButton>
        ) : (
          <Text size="sm" fw={500} ff="monospace">{model.provider}/{model.id}</Text>
        )}
        <Text size="xs" c="dimmed">{model.name}</Text>
        {model.status === 'custom' ? <Badge size="xs" variant="light">{t('models.custom')}</Badge> : null}
      </Table.Td>
      <Table.Td><Text size="sm">{displayValue(model.limit.context, unknown)}</Text></Table.Td>
      <Table.Td><Text size="sm">{displayValue(model.limit.input, unknown)}</Text></Table.Td>
      <Table.Td><Text size="sm">{displayValue(model.limit.output, unknown)}</Text></Table.Td>
      <Table.Td><Text size="sm">{formatFlag(model.capabilities.tools, flags)}</Text></Table.Td>
      <Table.Td><Text size="sm">{formatFlag(model.capabilities.temperature, flags)}</Text></Table.Td>
      <Table.Td>
        <Text size="sm">{t('models.inputModalities')}: {formatModalities(model.capabilities.input, unknown)}</Text>
        <Text size="sm">{t('models.outputModalities')}: {formatModalities(model.capabilities.output, unknown)}</Text>
      </Table.Td>
      <Table.Td>
        <Text size="sm">{model.variants.length > 0 ? model.variants.join(', ') : t('models.noVariants')}</Text>
      </Table.Td>
      <Table.Td>
        <Text size="sm">{t('models.priceInput')}: {displayValue(price?.input, unknown)}</Text>
        <Text size="sm">{t('models.priceOutput')}: {displayValue(price?.output, unknown)}</Text>
        <Text size="xs" c="dimmed">
          {t('models.priceCache')}: {displayValue(price?.cache_read, unknown)} / {displayValue(price?.cache_write, unknown)}
        </Text>
      </Table.Td>
      <Table.Td><Text size="sm">{formatFlag(model.capabilities.structured_output, flags)}</Text></Table.Td>
    </Table.Tr>
  );
}
