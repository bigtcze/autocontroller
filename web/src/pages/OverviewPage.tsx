import { useEffect, useMemo, useState } from 'react';
import { Alert, Anchor, Box, Button, Group, Loader, Paper, Stack, Text } from '@mantine/core';
import { useQueryClient } from '@tanstack/react-query';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';
import { engramObservation, restartWithinWait, useStartupView } from '../api/applyState';
import { POLL_MS, useEngram, useProjects, useRuntime, useStatus, queryKeys } from '../api/queries';
import { Fact, localTime, PageHeader, RowList, Section } from '../components/PageLayout';
import { EmptyState, ErrorState, LoadingState } from '../components/StateViews';
import { StatusBadge, statusLabel } from '../components/StatusBadge';
import type { ProjectSummary, StatusResponse } from '../api/client';
import classes from '../theme/console.module.css';
import { ActivityRow, OtherRow } from './OverviewRows';
import { groupProjects, type Item } from './overviewGroups';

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
 * A stable key for an attention row: the project, plus the wait it shows. A project's primary and each of its attention
 * waits are different rows, so the wait's own identity (code, kind, number) tells them apart.
 */
function attentionKey(item: Item): string {
  const wait = item.blocker;
  return wait
    ? `attention:${item.project.name}:${wait.code}:${wait.kind ?? ''}:${wait.number ?? ''}`
    : `attention:${item.project.name}:primary`;
}

type Service = 'controller' | 'runtime' | 'web' | 'engram';
type Degraded = { service: Service; state: string };
const SERVICE_NAME: Record<Service, (t: TFunction) => string> = {
  controller: (t) => t('overview.controller'),
  runtime: (t) => t('overview.runtime'),
  web: (t) => t('overview.web'),
  engram: (t) => t('overview.engram'),
};

/**
 * Real controller state and what needs attention first: the attention items, the current work, the other projects, then
 * the services in one line. No metrics are invented; each separately read value shows its own error.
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
  const projectsPending = projects.isPending;
  // Engram and the runtime version are their own queries; an errored one shows its error, never its retained data.
  const engramData = engram.isError ? undefined : engram.data;
  const runtimeData = runtime.isError ? undefined : runtime.data;
  // During an Apply restart, the services not ready yet are expected downtime (#288): a waiting line, not a red alert.
  const startup = useStartupView(snapshot, engramObservation(engram));
  // Inside a restart's server wait, a stopped controller, runtime or Engram is expected downtime (an Apply stops them in
  // turn). A failed unit or Engram state is always listed, even when it is in startup.notReady.
  const inRestartWindow = restartWithinWait(snapshot);
  // Joined to a string so the degraded memo below sees the same value on every render, not a new array each time.
  const expectedKey = startup.kind === 'starting' ? startup.notReady.join(',') : '';
  const restart = snapshot?.runtime.last_restart;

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

  // Services that are not healthy now. Only a current read counts: an errored query shows its error and never a retained
  // value. A service listed as expected downtime (Apply restart, #288) is not degraded.
  // A controller that is inactive is normal on a fresh install with no projects (INSTALLATION.md): it is not degraded while
  // the projects are loading, or when none are configured. With projects configured, or when the projects read failed,
  // an inactive controller means work is stopped and is degraded. A failed or unhealthy unit is degraded in every case.
  // A clean Engram stop is not degraded: the controller entry already reports it.
  const degraded = useMemo<Degraded[]>(() => {
    const expected = expectedKey ? expectedKey.split(',') : [];
    const freshInstall = projectRows !== undefined && projectRows.projects.length === 0;
    const list: Degraded[] = [];
    if (snapshot) {
      for (const [service, unit] of [['controller', snapshot.controller], ['runtime', snapshot.runtime]] as const) {
        // Inside a restart's window a stop, a stop in progress or a not-yet-healthy start is expected. A failed unit and
        // a crash loop (auto-restart) are always listed, and so is a unit that is expected downtime but has failed.
        const crashLoop = unit.unit.state === 'activating' && unit.unit.sub === 'auto-restart';
        if (inRestartWindow && !crashLoop && unit.unit.state !== 'failed') continue;
        if (expected.includes(service) && unit.unit.state !== 'failed') continue;
        if (unit.unit.state === 'inactive' && service === 'controller') {
          if (!freshInstall && !projectsPending) list.push({ service, state: statusLabel('unit', 'inactive', t) });
        } else if (unit.unit.state === 'activating' && unit.unit.sub?.startsWith('start')) {
          // An ordinary start (the unit is starting, not failing): not degraded.
        } else if (unit.unit.state !== 'active') list.push({ service, state: statusLabel('unit', unit.unit.state, t) });
        else if (unit.health !== 'healthy') list.push({ service, state: statusLabel('health', unit.health, t) });
      }
      if (snapshot.web.unit.state !== 'active') {
        list.push({ service: 'web', state: statusLabel('unit', snapshot.web.unit.state, t) });
      }
    }
    // A fresh install has no Engram health record yet: Engram reports unknown with evidence unknown. That is normal while the
    // controller is not running and no project is configured (or none are loaded yet); it is listed in every other case.
    const controllerStopped = !snapshot || snapshot.controller.unit.state === 'inactive';
    const freshEngram = engramData?.state === 'unknown' && engramData.evidence === 'unknown';
    const engramNotYetInstalled = freshEngram && controllerStopped && (freshInstall || projectsPending);
    // Inside a restart's window Engram is expected downtime unless it failed; outside it, only a failed Engram is listed
    // when it is expected. Engram unknown is the stale clean stop of a unit that is still stopping, so it is not listed.
    const engramFailed = engramData?.state === 'failed';
    const engramExpected = !engramFailed && (expected.includes('engram') || inRestartWindow);
    if (engramData && !engramExpected && !engramNotYetInstalled
      && (!['healthy', 'starting', 'stopped'].includes(engramData.state) || engramData.problems.length > 0)) {
      list.push({ service: 'engram', state: statusLabel('engram', engramData.state, t) });
    }
    return list;
  }, [snapshot, engramData, expectedKey, inRestartWindow, projectRows, projectsPending, t]);

  const grouped = useMemo(() => (projectRows
    ? groupProjects(projectRows.projects, (project) => projectState(snapshot, project)) : null), [projectRows, snapshot]);
  const firstRun = projectRows !== undefined && projectRows.projects.length === 0;

  const loader = <Loader size="xs" role="status" aria-label={t('status.loading')} />;
  const unavailable = <Text size="sm" c="dimmed">{t('overview.unavailable')}</Text>;

  return (
    <Stack gap="lg">
      <PageHeader title={t('overview.title')} actions={(
        <Button size="xs" variant="default" onClick={refreshAll}>{t('overview.refresh')}</Button>
      )} meta={(
        // The slot is always reserved, so Live and the time coming and going never move the header.
        <Group gap="xs" wrap="nowrap" className={classes.meta}>
          <Text span size="xs" fw={600} c="var(--ac-ok)" className={classes.liveSlot}
            style={{ visibility: live ? 'visible' : 'hidden' }} aria-hidden={live ? undefined : true}>
            {t('overview.live')}
          </Text>
          <Text span size="xs" c="dimmed" className={classes.updatedSlot}>
            {updatedAt ? t('overview.lastUpdated', { time: updatedAt.toLocaleTimeString() }) : '\u00a0'}
          </Text>
        </Group>
      )} />

      {status.isPending ? <LoadingState /> : null}
      {status.isError ? <ErrorState error={status.error} onRetry={() => status.refetch()} /> : null}

      {degraded.length > 0 ? (
        <Alert color="red" variant="light" role="alert" title={t('overview.degradedTitle')}>
          <Stack gap="xs">
            <ul className={classes.plainList}>
              {degraded.map((item) => (
                <li key={item.service}>{t('overview.degradedUnit', { service: SERVICE_NAME[item.service](t), state: item.state })}</li>
              ))}
            </ul>
            {engramData && degraded.some((item) => item.service === 'engram')
              ? engramData.problems.map((problem) => <Text key={problem} size="sm">{problem}</Text>) : null}
            <Group gap="md">
              <Anchor component={Link} to="/troubleshooting" size="sm">{t('overview.openTroubleshooting')}</Anchor>
              <Anchor component={Link} to="/logs" size="sm">{t('overview.openLogs')}</Anchor>
            </Group>
          </Stack>
        </Alert>
      ) : null}

      {projects.isPending ? <LoadingState /> : null}
      {projects.isError ? <ErrorState error={projects.error} onRetry={() => projects.refetch()} /> : null}
      {firstRun ? (
        <Stack gap="sm" align="flex-start">
          <EmptyState message={t('overview.noProjects')} />
          <Paper withBorder p="md" radius="md" maw="32rem">
            <Text size="sm" fw={600}>{t('overview.finishSetupTitle')}</Text>
            <Text size="sm" c="dimmed" mb="sm">{t('overview.finishSetupBody')}</Text>
            <Button component={Link} to="/setup" size="xs">{t('overview.finishSetup')}</Button>
          </Paper>
        </Stack>
      ) : null}

      {grouped && grouped.attention.length > 0 ? (
        <Section title={t('overview.attention')}>
          <RowList>
            {grouped.attention.map((item: Item) => (
              <ActivityRow key={attentionKey(item)} item={item} />
            ))}
          </RowList>
        </Section>
      ) : null}

      {grouped && !firstRun ? (
        <Section title={t('overview.current')}>
          {grouped.current.length > 0 ? (
            <RowList>
              {grouped.current.map((item) => (
                <ActivityRow key={`current:${item.project.name}`} item={item} />
              ))}
            </RowList>
          ) : (
            <Text size="sm" c="dimmed" mt="sm">
              {grouped.workUnknown ? t('overview.currentUnknown')
                : grouped.attentionWorking ? t('overview.noCurrentAttention') : t('overview.noCurrent')}
            </Text>
          )}
        </Section>
      ) : null}

      {grouped && grouped.other.length > 0 ? (
        <Section title={t('overview.others')}>
          <RowList>
            {grouped.other.map((item) => <OtherRow key={`other:${item.project.name}`} item={item} />)}
          </RowList>
        </Section>
      ) : null}

      <Section title={t('overview.system')}>
        {/* A single quiet line: services, then versions. Messages follow it, so a problem never reorders it. */}
        <Box component="dl" className={classes.strip}>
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
              <Text span size="sm" ff="monospace">{snapshot.version}</Text>
            </Fact>
          ) : null}
          <Fact label={t('overview.runtimeVersion')}>
            {runtime.isPending ? loader : null}
            {runtime.isError ? unavailable : null}
            {runtimeData ? <Text span size="sm" ff="monospace">{runtimeData.version}</Text> : null}
          </Fact>
        </Box>
        <Anchor component={Link} to="/troubleshooting" size="xs">{t('overview.openTroubleshooting')}</Anchor>
        <Stack gap="sm" mt="sm">
          {restart ? (
            <Alert color="orange" variant="light" role="status">
              {t('overview.restartNotice', { time: localTime(restart.at), count: restart.restarts })}
            </Alert>
          ) : null}
          {/* Engram still starting after an Apply restart: a waiting line, not a red alert (#288). */}
          {expectedKey.split(',').includes('engram') ? (
            <Alert color="blue" variant="light" role="status">{t('restart.engramStarting')}</Alert>
          ) : null}
          {engram.isError ? (
            <ErrorState title={t('overview.engram')} error={engram.error} onRetry={() => engram.refetch()} />
          ) : null}
          {runtime.isError ? (
            <ErrorState title={t('overview.runtimeVersion')} error={runtime.error} onRetry={() => runtime.refetch()} />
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
