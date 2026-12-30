import { useState } from 'react';
import { Button, Divider, Drawer, Grid, Stack, Text, useMantineTheme } from '@mantine/core';
import { useMediaQuery } from '@mantine/hooks';
import { useTranslation } from 'react-i18next';
import { useSession, useProviders } from '../api/queries';
import { ErrorState, LoadingState } from '../components/StateViews';
import { ProviderList } from '../components/ProviderList';
import { ProviderConnectionPanel } from '../components/ProviderConnectionPanel';
import { CustomProviderForm } from '../components/ProviderConfigForm';
import { AdvancedProviderJson } from '../components/AdvancedProviderJson';
import { ApplyBar, useApplyCover } from '../components/ApplyBar';
import { PageHeader } from '../components/PageLayout';

/**
 * AI Providers: the runtime's provider catalog with connection state, connect actions and the custom provider form.
 * A 503 (runtime down or still loading) shows a retryable error, never an empty list.
 */
export function ProvidersPage({ embedded = false }: { embedded?: boolean }) {
  const { t } = useTranslation();
  const session = useSession();
  const csrfToken = session.data?.csrf_token ?? null;
  const providers = useProviders();
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const theme = useMantineTheme();
  const narrow = useMediaQuery(`(max-width: ${theme.breakpoints.sm})`);
  const [drawerOpen, setDrawerOpen] = useState(false);
  // The drawer is rendered only when the list loaded (see the branches below). Covering the layout bar while the page
  // shows an error would leave no Apply bar at all.
  useApplyCover(narrow === true && drawerOpen && providers.isSuccess);

  if (providers.isPending) {
    return <LoadingState />;
  }
  if (providers.isError) {
    return <ErrorState error={providers.error} onRetry={() => void providers.refetch()} />;
  }

  const list = providers.data.providers;
  const selected = list.find((p) => p.id === selectedId) ?? null;

  // The form stays mounted after a save, so its success or partial-failure message is not lost to a page switch.
  const detail = adding ? (
    // After a create, the page selects the new provider and leaves create mode, so a second save edits it instead of
    // creating an orphan with another id.
    <CustomProviderForm key="new" providerId="" existing={null} csrfToken={csrfToken}
      onCreated={(id) => { setSelectedId(id); setAdding(false); }} />
  ) : selected ? (
    <Stack gap="xl">
      <ProviderConnectionPanel key={selected.id} provider={selected} csrfToken={csrfToken} />
      <CustomProviderForm key={`edit-${selected.id}`} providerId={selected.id} existing={selected} csrfToken={csrfToken} />
      <AdvancedProviderJson csrfToken={csrfToken} />
    </Stack>
  ) : (
    <Text c="dimmed" size="sm">{t('providers.select')}</Text>
  );

  const header = (
    <PageHeader title={embedded ? undefined : t('providers.title')} description={t('providers.intro')} actions={(
      <Button size="xs" variant="default" onClick={() => { setAdding(true); setSelectedId(null); setDrawerOpen(false); }}>
        {t('providers.customTitle')}
      </Button>
    )} />
  );

  const listPane = (
    <ProviderList providers={list} selectedId={selectedId} onSelect={(id) => {
      setSelectedId(id);
      setAdding(false);
      setDrawerOpen(false);
    }} />
  );

  if (narrow) {
    return (
      <Stack gap="md">
        {header}
        {listPane}
        <Drawer opened={drawerOpen} onClose={() => setDrawerOpen(false)} position="right" size="100%">
          {/* The full-screen drawer covers the layout bar, so its own Apply bar is the one Apply control on screen.
              It sticks at the top of the drawer body, so a save from the bottom of a long form stays in view. */}
          <Stack gap="md">
            <ApplyBar stickyTop={0} />
            {detail}
          </Stack>
        </Drawer>
        <Divider />
        {selected || adding ? <Button onClick={() => setDrawerOpen(true)}>{t('providers.connections')}</Button> : null}
      </Stack>
    );
  }

  return (
    <Stack gap="lg">
      {header}
      <Grid gap="xl">
        <Grid.Col span={{ base: 12, md: 4 }}>{listPane}</Grid.Col>
        <Grid.Col span={{ base: 12, md: 8 }}>{detail}</Grid.Col>
      </Grid>
    </Stack>
  );
}
