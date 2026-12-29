import { useEffect, useState, type ReactNode } from 'react';
import { Box, Group, Paper, SimpleGrid, Stack, Table, Text, Title, Button, Badge } from '@mantine/core';
import { useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';
import { POLL_MS, useEngram, useProjects, useRuntime, useStatus, queryKeys } from '../api/queries';
import { EmptyState, ErrorState, LoadingState } from '../components/StateViews';
import { ProjectState, StatusBadge, isKnownStatus } from '../components/StatusBadge';
import type { ProjectSummary, StatusResponse } from '../api/client';

/**
 * A real status snapshot has a controller object; an error object (e.g. {error: 'status_unavailable'}) does not.
 * The SSE payload is the generated StatusOut (see api/client.ts); the check only rejects the error object.
 */
function isStatusResponse(value: unknown): value is StatusResponse {
  return typeof value === 'object' && value !== null && 'controller' in value &&
    typeof (value as { controller: unknown }).controller === 'object';
}

/**
 * Live project state comes from the status snapshot (same lifecycle value); /projects is the fallback. Callers pass
 * undefined for an errored query: TanStack keeps the last successful `data` on error, which would show a stale Running.
 */
function projectState(status: StatusResponse | undefined, project: ProjectSummary): string {
  return status?.projects[project.name] ?? project.state;
}

/** Real controller state from the management API. No metrics are invented; each card shows its own error. */
export function OverviewPage() {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const [live, setLive] = useState(false);
  // Status and projects poll on every view, as does Engram. The runtime card does not poll: it loads once per view and
  // Refresh reloads it. The live stream also pushes status, but `live` stays true through a silent stream (open, no
  // events), so polling cannot be switched off on it without freezing the status.
  const status = useStatus({ refetchInterval: POLL_MS });
  const projects = useProjects({ refetchInterval: POLL_MS });
  const engram = useEngram();
  const runtime = useRuntime();
  const updatedAt = status.dataUpdatedAt ? new Date(status.dataUpdatedAt) : null;
  // TanStack keeps the last successful data after an error. An errored read shows nothing from it.
  const snapshot = status.isError ? undefined : status.data;
  const projectRows = projects.isError ? undefined : projects.data;
  // Engram and the runtime version are their own queries; an errored one shows its error, never its retained data.
  const engramData = engram.isError ? undefined : engram.data;
  const runtimeData = runtime.isError ? undefined : runtime.data;

  // Live refresh: the SSE stream pushes status snapshots. A snapshot is cached only if it is a status response;
  // an error snapshot (status_unavailable) marks the stream not live and refetches, so ErrorState shows instead.
  useEffect(() => {
    if (typeof EventSource === 'undefined') {
      return;
    }
    const source = new EventSource('/api/v1/events');
    source.addEventListener('status', (event) => {
      const snapshot: unknown = JSON.parse((event as MessageEvent).data);
      if (isStatusResponse(snapshot)) {
        queryClient.setQueryData<StatusResponse>(queryKeys.status, snapshot);
        setLive(true);
      } else {
        setLive(false);
        void queryClient.invalidateQueries({ queryKey: queryKeys.status });
      }
    });
    source.onerror = () => setLive(false);
    return () => source.close();
  }, [queryClient]);

  const refreshAll = () => {
    void status.refetch();
    void projects.refetch();
    void engram.refetch();
    void runtime.refetch();
  };

  return (
    <Stack gap="lg">
      <Group justify="space-between" align="center">
        <Title order={2}>{t('overview.title')}</Title>
        <Group gap="xs">
          {live ? <Badge color="green" variant="light">{t('overview.live')}</Badge> : null}
          {updatedAt ? (
            <Text size="xs" c="dimmed">{t('overview.lastUpdated', { time: updatedAt.toLocaleTimeString() })}</Text>
          ) : null}
          <Button size="xs" variant="default" onClick={refreshAll}>{t('overview.refresh')}</Button>
        </Group>
      </Group>

      {status.isPending ? <LoadingState /> : null}
      {status.isError ? <ErrorState error={status.error} onRetry={() => void status.refetch()} /> : null}

      {snapshot ? (
        <>
          <SimpleGrid cols={{ base: 1, sm: 2, lg: 4 }} spacing="md">
            <StatCard title={t('overview.controller')}>
              <UnitHealth unit={snapshot.controller.unit} health={snapshot.controller.health} />
            </StatCard>
            <StatCard title={t('overview.runtime')}>
              <UnitHealth unit={snapshot.runtime.unit} health={snapshot.runtime.health} />
              {snapshot.runtime.last_restart ? (
                <Text size="xs" c="yellow.8" w="100%">
                  {t('overview.restartNotice', {
                    time: snapshot.runtime.last_restart.at,
                    count: snapshot.runtime.last_restart.restarts,
                  })}
                </Text>
              ) : null}
            </StatCard>
            <StatCard title={t('overview.web')}>
              <StatusBadge kind="unit" value={snapshot.web.unit.state} />
            </StatCard>
            <StatCard title={t('overview.version')}>
              <Text size="sm" ff="monospace">{snapshot.version}</Text>
            </StatCard>
          </SimpleGrid>
        </>
      ) : null}

      <SimpleGrid cols={{ base: 1, lg: 2 }} spacing="md">
        <Paper withBorder p="md" radius="md">
          <Title order={4} mb="sm">{t('overview.projects')}</Title>
          {projects.isPending ? <LoadingState /> : null}
          {projects.isError ? <ErrorState error={projects.error} onRetry={() => void projects.refetch()} /> : null}
          {projectRows && projectRows.projects.length === 0 ? (
            <Stack gap="sm" align="flex-start">
              <EmptyState message={t('overview.noProjects')} />
              <Paper withBorder p="md" radius="md" w="100%">
                <Text size="sm" fw={600}>{t('overview.finishSetupTitle')}</Text>
                <Text size="sm" c="dimmed" mb="sm">{t('overview.finishSetupBody')}</Text>
                <Button component={Link} to="/setup" size="xs">{t('overview.finishSetup')}</Button>
              </Paper>
            </Stack>
          ) : null}
          {projectRows && projectRows.projects.length > 0 ? (
            <Table.ScrollContainer minWidth={320}>
              <Table verticalSpacing="xs" striped={false} highlightOnHover>
                <Table.Tbody>
                  {projectRows.projects.map((project) => {
                    const state = projectState(snapshot, project);
                    return (
                      <Table.Tr key={project.name}>
                        <Table.Td><Text size="sm" fw={500}>{project.name}</Text></Table.Td>
                        <Table.Td><Text size="sm" ff="monospace" c="dimmed">{project.repo ?? t('overview.noRepo')}</Text></Table.Td>
                        <Table.Td>
                          {/* A known state keeps its label width in a narrow column (no "R…"). Raw text such as
                              "WAITING until …" may still truncate, as it does everywhere else. */}
                          <Box miw={isKnownStatus('project', state) ? 'max-content' : undefined}>
                            <ProjectState value={state} />
                          </Box>
                        </Table.Td>
                      </Table.Tr>
                    );
                  })}
                </Table.Tbody>
              </Table>
            </Table.ScrollContainer>
          ) : null}
        </Paper>

        <Paper withBorder p="md" radius="md">
          <Title order={4} mb="sm">{t('overview.engram')}</Title>
          {engram.isPending ? <LoadingState /> : null}
          {engram.isError ? <ErrorState error={engram.error} onRetry={() => void engram.refetch()} /> : null}
          {engramData ? (
            <Stack gap="xs">
              <Group gap="xs"><StatusBadge kind="engram" value={engramData.state} /></Group>
              {engramData.problems.map((problem) => (
                <Text key={problem} size="sm" c="red">{problem}</Text>
              ))}
            </Stack>
          ) : null}
        </Paper>
      </SimpleGrid>

      <Paper withBorder p="md" radius="md">
        <Title order={4} mb="sm">{t('overview.runtime')}</Title>
        {runtime.isPending ? <LoadingState /> : null}
        {runtime.isError ? <ErrorState error={runtime.error} onRetry={() => void runtime.refetch()} /> : null}
        {runtimeData ? <Text size="sm" ff="monospace">{runtimeData.version}</Text> : null}
      </Paper>
    </Stack>
  );
}

/**
 * A unit's state plus its health. The unit badge shows while the unit is not active (its state is the news); once it is
 * active the health badge shows, so an active unit with an unresponsive runtime reads Unhealthy, never Active.
 */
function UnitHealth({ unit, health }: { unit: StatusResponse['controller']['unit']; health: 'healthy' | 'unhealthy' | 'unknown' }) {
  return unit.state === 'active' ? <StatusBadge kind="health" value={health} /> : <StatusBadge kind="unit" value={unit.state} />;
}

function StatCard({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Paper withBorder p="md" radius="md">
      <Text size="xs" c="dimmed" tt="uppercase" fw={600}>{title}</Text>
      <Group gap="xs" mt={4} align="center">{children}</Group>
    </Paper>
  );
}
