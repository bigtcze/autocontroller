import { useState } from 'react';
import { Anchor, Button, Checkbox, Group, Modal, Stack, Text } from '@mantine/core';
import { useQueryClient } from '@tanstack/react-query';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import { ApiError, type UpdatesStatusResponse } from '../api/client';
import { errorText } from '../api/errors';
import { githubUrl } from '../api/githubUrl';
import {
  UPDATES_STATUS_KEY, useStartRollback, useStartUpdate, useUpdatesAvailable, useUpdatesStatus,
} from '../api/queries';
import {
  type ProgressRecord, actionsDisabled, availabilityKind, canOfferUpdate, launchOutcome, progressState, rollbackState,
  runIsLive, type AvailableRelease, type LaunchOutcome,
} from '../api/updatesView';
import { ErrorState, LoadingState } from './StateViews';
import { Notice } from './Notice';
import { Fact, Facts, Section, localTime } from './PageLayout';
import { StatusBadge } from './StatusBadge';

/** The launch this page started: the record seen before it, and the time of the last status read before the 202. */
type Launch = { before: ProgressRecord | null; since: number };

/**
 * The launch error the user sees. A 409 carries its reason from the server (a refused launch names what to fix), so
 * that reason is shown as is. Anything else uses the shared mapping.
 */
function launchErrorText(error: unknown, t: TFunction): string {
  if (error instanceof ApiError && error.status === 409 && error.detail) {
    return error.detail;
  }
  return errorText(error, t);
}

/**
 * AutoController release lifecycle on the Releases page (#127 slice 3): the installed release, the latest published
 * release, the rollback candidate and the progress of the last update or rollback. Both actions run on the server in
 * a transient unit; this panel only starts them and reads their progress back.
 */
export function AutoControllerPanel({ csrfToken }: { csrfToken: string | null }) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const [launch, setLaunch] = useState<Launch | null>(null);
  const [pendingUpdate, setPendingUpdate] = useState<string | null>(null);
  const [rollbackOpen, setRollbackOpen] = useState(false);
  const [restoreState, setRestoreState] = useState(false);
  const status = useUpdatesStatus((data, updatedAt) => (
    launch ? launchOutcome(launch.before, updatedAt > launch.since, data) === 'waiting' : runIsLive(data)
  ));
  const available = useUpdatesAvailable();
  const startUpdate = useStartUpdate(csrfToken);
  const startRollback = useStartRollback(csrfToken);

  const outcome: LaunchOutcome | null = launch ? launchOutcome(launch.before, status.dataUpdatedAt > launch.since, status.data) : null;
  const inFlight = startUpdate.isPending || startRollback.isPending || outcome === 'waiting';
  const disabled = actionsDisabled(status.data, inFlight);

  /**
   * After a 202: cancel any read that started before the launch, remember when the last status read finished, then read
   * again. Only a read that completes after that time can show this run. Its record counts only when it differs from
   * the one seen before the launch.
   */
  async function afterLaunch(before: ProgressRecord | null) {
    await queryClient.cancelQueries({ queryKey: UPDATES_STATUS_KEY });
    const since = queryClient.getQueryState(UPDATES_STATUS_KEY)?.dataUpdatedAt ?? 0;
    setLaunch({ before, since });
    void queryClient.invalidateQueries({ queryKey: UPDATES_STATUS_KEY });
  }

  const before = (status.data?.record ?? null) as ProgressRecord | null;
  const release = canOfferUpdate(available.data);
  const rollback = rollbackState(status.data);
  const kind = availabilityKind(available.data);
  const installedTag = (status.data?.installed as { tag?: string | null } | undefined)?.tag ?? null;

  if (status.isPending) {
    return <LoadingState />;
  }
  if (status.isError && !status.data) {
    return <ErrorState error={status.error} onRetry={() => void status.refetch()} />;
  }

  return (
    <Section title={t('autocontroller.title')}>
      <Stack gap="sm">
        <Text size="sm" c="dimmed">{t('autocontroller.intro')}</Text>
        {status.isError ? <Notice tone="warn">{t('autocontroller.pollingLost')}</Notice> : null}

        <Facts>
          <Fact label={t('autocontroller.installed')}>
            <Text size="sm" ff={installedTag ? 'monospace' : undefined}>{installedTag ?? t('autocontroller.notInstalled')}</Text>
          </Fact>
          <Fact label={t('autocontroller.rollbackCandidate')}>
            <Text size="sm" ff={rollback.available ? 'monospace' : undefined}>
              {rollback.available ? rollback.tag ?? '' : t('autocontroller.rollbackNone')}
            </Text>
            <Text size="xs" c="dimmed">
              {status.data?.rollback && (status.data.rollback as { state_copy?: boolean }).state_copy
                ? t('autocontroller.stateCopy')
                : t('autocontroller.noStateCopy')}
            </Text>
          </Fact>
        </Facts>

        {kind === 'loading' && !available.isError ? <Text size="sm" c="dimmed">{t('autocontroller.checking')}</Text> : null}
        {kind === 'unavailable' ? (
          <Notice tone="warn">
            {t('autocontroller.couldNotCheck', { reason: available.data?.reason ?? errorText(available.error, t) })}
          </Notice>
        ) : null}
        {available.isError && !available.data ? (
          <Notice tone="warn">{t('autocontroller.couldNotCheck', { reason: errorText(available.error, t) })}</Notice>
        ) : null}
        {kind === 'current' && release === null && available.data?.available ? (
          <Text size="sm">{t('autocontroller.upToDate', { tag: String((available.data.available as AvailableRelease).tag) })}</Text>
        ) : null}
        {kind === 'unknown' ? (
          <Notice tone="warn">
            {t('autocontroller.unknownNewer', { tag: String((available.data?.available as AvailableRelease | undefined)?.tag ?? '') })}
          </Notice>
        ) : null}
        {release ? <AvailableDetails release={release} /> : null}

        <Group gap="sm">
          {release ? (
            <Button size="xs" disabled={disabled} onClick={() => setPendingUpdate(release.tag)}>
              {t('autocontroller.update', { tag: release.tag })}
            </Button>
          ) : null}
          <Button size="xs" variant="default" color="red" disabled={disabled || !rollback.available}
            onClick={() => { setRestoreState(false); setRollbackOpen(true); }}>
            {t('autocontroller.rollback')}
          </Button>
        </Group>
        {disabled && !inFlight ? <Text size="sm" c="dimmed">{t('autocontroller.unavailableAction')}</Text> : null}
        {startUpdate.isError ? <Notice tone="error">{launchErrorText(startUpdate.error, t)}</Notice> : null}
        {startRollback.isError ? <Notice tone="error">{launchErrorText(startRollback.error, t)}</Notice> : null}
        {outcome === 'waiting' ? <Notice tone="info">{t('autocontroller.started')}</Notice> : null}

        <ProgressView status={status.data} outcome={outcome} />

        <Modal opened={pendingUpdate !== null} onClose={() => setPendingUpdate(null)} centered
          title={t('autocontroller.updateTitle', { tag: pendingUpdate ?? '' })}>
          <Stack gap="md">
            <Text size="sm">{t('autocontroller.updateBody', { tag: pendingUpdate ?? '' })}</Text>
            <Group justify="flex-end">
              <Button variant="default" onClick={() => setPendingUpdate(null)}>{t('autocontroller.cancel')}</Button>
              <Button onClick={() => {
                // The dialog's tag is captured when it opened: a refetch of the latest release cannot change it.
                const tag = pendingUpdate;
                setPendingUpdate(null);
                if (tag === null) {
                  return;
                }
                startUpdate.mutate(tag, { onSuccess: () => void afterLaunch(before) });
              }}>
                {t('autocontroller.confirm')}
              </Button>
            </Group>
          </Stack>
        </Modal>

        <Modal opened={rollbackOpen} onClose={() => setRollbackOpen(false)} centered title={t('autocontroller.rollbackTitle')}>
          <Stack gap="md">
            <Text size="sm">{t('autocontroller.rollbackBody', { tag: rollback.tag ?? '' })}</Text>
            {rollback.webUnitAbsent ? (
              <Notice tone="warn">{t('autocontroller.rollbackWebUnitWarning', { tag: rollback.tag ?? '' })}</Notice>
            ) : null}
            {rollback.restoreStatePossible ? (
              <Checkbox checked={restoreState} onChange={(event) => setRestoreState(event.currentTarget.checked)}
                label={t('autocontroller.restoreState')} description={t('autocontroller.restoreStateHelp')} />
            ) : null}
            <Group justify="flex-end">
              <Button variant="default" onClick={() => setRollbackOpen(false)}>{t('autocontroller.cancel')}</Button>
              <Button color="red" onClick={() => {
                setRollbackOpen(false);
                // restore_state is sent only when the server offers it and the user chose it in this dialog.
                startRollback.mutate(rollback.restoreStatePossible && restoreState, { onSuccess: () => void afterLaunch(before) });
              }}>
                {t('autocontroller.confirm')}
              </Button>
            </Group>
          </Stack>
        </Modal>
      </Stack>
    </Section>
  );
}

/** The available release: its tag, publish time, a GitHub link when it is one, and its notes as plain text. */
function AvailableDetails({ release }: { release: AvailableRelease }) {
  const { t } = useTranslation();
  const url = githubUrl(release.url);
  return (
    <Stack gap="xs">
      <Text size="sm">{t('autocontroller.newer', { tag: release.tag })}</Text>
      {release.published_at ? <Text size="sm" c="dimmed">{t('autocontroller.publishedAt', { time: localTime(release.published_at) })}</Text> : null}
      {url ? <Anchor href={url} target="_blank" rel="noopener noreferrer" size="sm">{t('autocontroller.openRelease')}</Anchor> : null}
      <Text size="sm" fw={600}>{t('autocontroller.notes')}</Text>
      {release.notes ? (
        <Text component="pre" size="sm" maw="48rem" style={{ whiteSpace: 'pre-wrap', margin: 0 }}>{release.notes}</Text>
      ) : <Text size="sm" c="dimmed">{t('autocontroller.noNotes')}</Text>}
    </Stack>
  );
}

/**
 * The last progress record. During a launch this shows only this run's result (see launchOutcome): while the run is
 * waiting it shows "running", and a run that ended without a new record says so and points to the server logs.
 */
function ProgressView({ status, outcome }: { status: UpdatesStatusResponse | undefined; outcome: LaunchOutcome | null }) {
  const { t } = useTranslation();
  if (!status) {
    return null;
  }
  const record = status.record as ProgressRecord | null;
  if (outcome === 'gone') {
    return <Notice tone="warn">{t('autocontroller.progressGone')}</Notice>;
  }
  if (outcome === 'waiting') {
    return <StatusBadge kind="progress" value="running" />;
  }
  const state = progressState(record);
  return (
    <Stack gap="xs">
      <Text size="sm" fw={600}>{t('autocontroller.progress')}</Text>
      {state === null ? <Text size="sm" c="dimmed">{t('autocontroller.progressNone')}</Text> : (
        <>
          <Group gap="sm">
            <Text size="sm">
              {t('autocontroller.action')}: {record?.action === 'rollback' ? t('autocontroller.actionRollback') : t('autocontroller.actionUpdate')}
            </Text>
            <StatusBadge kind="progress" value={state} />
          </Group>
          {record?.from || record?.to ? (
            <Text size="sm">{t('autocontroller.from')}: {record?.from ?? ''} · {t('autocontroller.to')}: {record?.to ?? ''}</Text>
          ) : null}
          {record?.message ? <Text component="pre" size="sm" style={{ whiteSpace: 'pre-wrap', margin: 0 }}>{record.message}</Text> : null}
        </>
      )}
      {status.transition_pending ? <Notice tone="warn">{t('autocontroller.progressTransition')}</Notice> : null}
      {status.recovery ? <Text size="sm"><b>{t('autocontroller.recovery')}</b>: {status.recovery}</Text> : null}
      {runIsLive(status) ? null : <Text size="sm" c="dimmed">{t('autocontroller.progressUnit')}</Text>}
    </Stack>
  );
}
