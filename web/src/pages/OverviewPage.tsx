import { useEffect, useState } from 'react';
import { Alert, Box, Button, Group, Loader, Paper, Stack, Text } from '@mantine/core';
import { useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';
import { engramObservation, startupView } from '../api/applyState';
import { POLL_MS, useEngram, useProjects, useRuntime, useStatus, queryKeys } from '../api/queries';
import { Fact, Facts, localTime, PageHeader, Row, RowList, Section } from '../components/PageLayout';
import { ProjectIdentity, ProjectStatus } from '../components/ProjectStatus';
import { EmptyState, ErrorState, LoadingState } from '../components/StateViews';
import { StatusBadge } from '../components/StatusBadge';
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

/**
 * Real controller state from the management API: the projects and their current work first, the system facts after.
 * No metrics are invented; each separately read value shows its own error.
 */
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
  // During an Apply restart, Engram still starting (not failed, not past the bound) is a waiting line (#288).
  const startup = startupView(snapshot, engramObservation(engram));
  const engramWaiting = startup.kind === 'starting' && startup.notReady.includes('engram');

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

  const loader = <Loader size="xs" role="status" aria-label={t('status.loading')} />;
  const unavailable = <Text size="sm" c="dimmed">{t('overview.unavailable')}</Text>;
  const restart = snapshot?.runtime.last_restart;

  return (
    <Stack gap="xl">
      <PageHeader title={t('overview.title')} actions={(
        <Button size="xs" variant="default" onClick={refreshAll}>{t('overview.refresh')}</Button>
      )} meta={live || updatedAt ? (
        <Group gap="xs">
          {live ? <Text size="xs" fw={600} c="var(--ac-ok)">{t('overview.live')}</Text> : null}
          {updatedAt ? (
            <Text size="xs" c="dimmed">{t('overview.lastUpdated', { time: updatedAt.toLocaleTimeString() })}</Text>
          ) : null}
        </Group>
      ) : null} />

      {status.isPending ? <LoadingState /> : null}
      {status.isError ? <ErrorState error={status.error} onRetry={() => void status.refetch()} /> : null}

      <Section title={t('overview.projects')}>
        {projects.isPending ? <LoadingState /> : null}
        {projects.isError ? <Box mt="sm"><ErrorState error={projects.error} onRetry={() => void projects.refetch()} /></Box> : null}
        {projectRows && projectRows.projects.length === 0 ? (
          <Stack gap="sm" align="flex-start">
            <EmptyState message={t('overview.noProjects')} />
            <Paper withBorder p="md" radius="md" maw="32rem">
              <Text size="sm" fw={600}>{t('overview.finishSetupTitle')}</Text>
              <Text size="sm" c="dimmed" mb="sm">{t('overview.finishSetupBody')}</Text>
              <Button component={Link} to="/setup" size="xs">{t('overview.finishSetup')}</Button>
            </Paper>
          </Stack>
        ) : null}
        {projectRows && projectRows.projects.length > 0 ? (
          <RowList>
            {projectRows.projects.map((project) => (
              <Row key={project.name} main={<ProjectIdentity project={project} />}>
                <ProjectStatus project={project} state={projectState(snapshot, project)} />
              </Row>
            ))}
          </RowList>
        ) : null}
      </Section>

      <Section title={t('overview.system')}>
        {/* Messages follow the facts, so a problem never widens or reorders them. */}
        <Stack gap="sm" mt="sm">
          <Facts>
            {snapshot ? (
              <>
                <Fact label={t('overview.controller')}>
                  <UnitHealth unit={snapshot.controller.unit} health={snapshot.controller.health} />
                </Fact>
                <Fact label={t('overview.runtime')}>
                  <UnitHealth unit={snapshot.runtime.unit} health={snapshot.runtime.health} />
                </Fact>
                <Fact label={t('overview.web')}>
                  <StatusBadge kind="unit" value={snapshot.web.unit.state} />
                </Fact>
              </>
            ) : null}
            <Fact label={t('overview.engram')}>
              {engram.isPending ? loader : null}
              {engram.isError ? unavailable : null}
              {engramData ? <StatusBadge kind="engram" value={engramData.state} /> : null}
            </Fact>
            {snapshot ? (
              <Fact label={t('overview.version')}>
                <Text size="sm" ff="monospace">{snapshot.version}</Text>
              </Fact>
            ) : null}
            <Fact label={t('overview.runtimeVersion')}>
              {runtime.isPending ? loader : null}
              {runtime.isError ? unavailable : null}
              {runtimeData ? <Text size="sm" ff="monospace">{runtimeData.version}</Text> : null}
            </Fact>
          </Facts>
          {restart ? (
            <Alert color="orange" variant="light" role="status">
              {t('overview.restartNotice', { time: localTime(restart.at), count: restart.restarts })}
            </Alert>
          ) : null}
          {/* While an Apply restart has Engram still starting, its problems are the expected downtime: a waiting line,
              not a red alert. The bound and real failures keep the alert (see startupView). */}
          {engramWaiting ? (
            <Alert color="blue" variant="light" role="status">{t('restart.engramStarting')}</Alert>
          ) : engramData && engramData.problems.length > 0 ? (
            <Alert color="red" variant="light" role="status" title={t('overview.engram')}>
              {engramData.problems.map((problem) => <Text key={problem} size="sm">{problem}</Text>)}
            </Alert>
          ) : null}
          {engram.isError ? (
            <ErrorState title={t('overview.engram')} error={engram.error} onRetry={() => void engram.refetch()} />
          ) : null}
          {runtime.isError ? (
            <ErrorState title={t('overview.runtimeVersion')} error={runtime.error} onRetry={() => void runtime.refetch()} />
          ) : null}
        </Stack>
      </Section>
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
