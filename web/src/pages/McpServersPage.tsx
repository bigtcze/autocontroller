import { useState } from 'react';
import { Button, Divider, Drawer, Grid, Stack, Text, Title, useMantineTheme } from '@mantine/core';
import { useMediaQuery } from '@mantine/hooks';
import { useTranslation } from 'react-i18next';
import { useMcp, useSaveMcp, useSession } from '../api/queries';
import type { McpServer } from '../api/client';
import { errorText } from '../api/errors';
import { ErrorState, LoadingState, useRestartWait } from '../components/StateViews';
import { Notice } from '../components/Notice';
import { McpServerList } from '../components/McpServerList';
import { McpServerForm } from '../components/McpServerForm';
import { McpServerActions } from '../components/McpServerActions';
import { AdvancedMcpJson } from '../components/AdvancedMcpJson';
import { toggledEntry } from '../components/mcpForm';
import { PageHeader } from '../components/PageLayout';

/**
 * MCP Servers: the managed servers with their real runtime status, a per-server enable switch, a friendly add/edit
 * form, tools and test, and advanced JSON for the whole object. A runtime outage still shows the configuration, with
 * a warning. Changes reach the runtime within a few seconds, so the list refetches after each write.
 */
export function McpServersPage({ embedded = false }: { embedded?: boolean }) {
  const { t } = useTranslation();
  const session = useSession();
  const csrfToken = session.data?.csrf_token ?? null;
  const mcp = useMcp();
  const toggle = useSaveMcp(csrfToken);
  const [selectedName, setSelectedName] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [toggleError, setToggleError] = useState<string | null>(null);
  const theme = useMantineTheme();
  const narrow = useMediaQuery(`(max-width: ${theme.breakpoints.sm})`);
  const [drawerOpen, setDrawerOpen] = useState(false);
  // A runtime_error in a 200 answer during an Apply restart re-reads by itself until the runtime answers.
  const runtimeWaiting = useRestartWait(mcp.data?.runtime_error ? 'runtime_unavailable' : null, () => void mcp.refetch());

  if (mcp.isPending) {
    return <LoadingState />;
  }
  if (mcp.isError) {
    return <ErrorState error={mcp.error} onRetry={() => void mcp.refetch()} />;
  }

  const servers = mcp.data.servers;
  const selected: McpServer | null = servers.find((s) => s.name === selectedName && s.source === 'native') ?? null;
  const legacySelected = servers.find((s) => s.name === selectedName && s.source === 'legacy') ?? null;

  // Toggle sends the displayed entry with `disabled` flipped. Placeholders stay in it, so the server restores them.
  const onToggle = (server: McpServer, enabled: boolean) => {
    if (!server.entry) {
      return;
    }
    setToggleError(null);
    setNotice(null);
    toggle.mutate({ name: server.name, entry: toggledEntry(server.entry, !enabled) as Record<string, unknown> }, {
      onSuccess: () => setNotice(t('mcp.saved')),
      onError: (failure: unknown) => setToggleError(errorText(failure, t)),
    });
  };

  const detail = adding ? (
    <McpServerForm key="new" existing={null} csrfToken={csrfToken}
      onSaved={(name) => { setSelectedName(name); setAdding(false); setNotice(t('mcp.saved')); }} />
  ) : selected ? (
    <Stack gap="xl">
      <McpServerForm key={`edit-${selected.name}`} existing={selected} csrfToken={csrfToken}
        onDeleted={() => { setSelectedName(null); setNotice(t('mcp.deleted')); }} />
      <McpServerActions key={`actions-${selected.name}`} server={selected} csrfToken={csrfToken} />
      <AdvancedMcpJson csrfToken={csrfToken} />
    </Stack>
  ) : legacySelected ? (
    <Stack gap="md">
      <Title order={3}>{legacySelected.name}</Title>
      <Text size="sm" c="dimmed">{t('mcp.legacyNote')}</Text>
      <AdvancedMcpJson csrfToken={csrfToken} />
    </Stack>
  ) : (
    <Stack gap="xl">
      <Text c="dimmed" size="sm">{t('mcp.select')}</Text>
      <AdvancedMcpJson csrfToken={csrfToken} />
    </Stack>
  );

  const header = (
    <PageHeader title={embedded ? undefined : t('mcp.title')} description={t('mcp.intro')} actions={(
      <>
        <Button size="xs" variant="default" onClick={() => { void mcp.refetch(); }} loading={mcp.isRefetching}>
          {t('mcp.refresh')}
        </Button>
        <Button size="xs" onClick={() => { setAdding(true); setSelectedName(null); setDrawerOpen(false); }}>
          {t('mcp.add')}
        </Button>
      </>
    )} />
  );

  const listPane = (
    <Stack gap="md">
      {notice ? <Notice tone="ok">{notice}</Notice> : null}
      {toggleError ? <Notice tone="error">{toggleError}</Notice> : null}
      <McpServerList servers={servers} selectedName={selectedName}
        runtimeError={mcp.data.runtime_error ? (runtimeWaiting ? null : mcp.data.runtime_error) : null}
        runtimeStarting={runtimeWaiting}
        togglingName={toggle.isPending ? (toggle.variables?.name ?? null) : null}
        onSelect={(server) => { setSelectedName(server.name); setAdding(false); setNotice(null); setDrawerOpen(false); }}
        onToggle={onToggle} />
    </Stack>
  );

  if (narrow) {
    return (
      <Stack gap="md">
        {header}
        {listPane}
        <Drawer opened={drawerOpen} onClose={() => setDrawerOpen(false)} position="right" size="100%">
          {detail}
        </Drawer>
        <Divider />
        {selected || adding ? <Button onClick={() => setDrawerOpen(true)}>{t('mcp.edit')}</Button> : null}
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
