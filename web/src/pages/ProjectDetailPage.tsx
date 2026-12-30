import { useState } from 'react';
import { Anchor, Button, Group, Stack, Text } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { Link, useParams } from 'react-router';
import { errorText } from '../api/errors';
import { githubUrl } from '../api/githubUrl';
import { POLL_MS, useBacklog, useDiagnostics, useProjects, useRecovery, useRequestRecovery, useSession, useStatus } from '../api/queries';
import { ErrorState, LoadingState } from '../components/StateViews';
import { Notice } from '../components/Notice';
import { ConfirmButton } from '../components/ConfirmButton';
import { ProjectState, StatusBadge, StatusLabel } from '../components/StatusBadge';
import { Fact, Facts, PageHeader, Row, RowList, Section, Timestamp } from '../components/PageLayout';
import { phaseText } from '../components/ProjectStatus';

type BacklogItem = { number: number; title: string; url: string; status: string; task: unknown };

/**
 * One project: a read-only diagnosis, the recovery action (always behind a confirmation), and the live backlog. The
 * Diagnose button sends no confirmation because it changes nothing. Recovery is disabled only when it cannot run:
 * the project is disabled, there is no unfinished task, a request is already pending, or the controller is stopped.
 */
export function ProjectDetailPage() {
  const { t } = useTranslation();
  const { name = '' } = useParams();
  const session = useSession();
  const csrfToken = session.data?.csrf_token ?? null;
  const [diagnose, setDiagnose] = useState(false);
  const [notice, setNotice] = useState<{ tone: 'ok' | 'error'; text: string } | null>(null);
  const status = useStatus({ refetchInterval: POLL_MS });
  const projects = useProjects({ refetchInterval: POLL_MS });
  const recovery = useRecovery(name);
  const listed = projects.data?.projects.find((project) => project.name === name);
  const requestRecovery = useRequestRecovery(name, csrfToken);
  const diagnostics = useDiagnostics(name, diagnose);
  const backlog = useBacklog(name);
  // An errored status read shows no state from its retained data (TanStack keeps the last successful one).
  const snapshot = status.isError ? undefined : status.data;
  const projectState = snapshot?.projects[name];
  const enabled = listed?.enabled ?? false;
  const controllerRunning = snapshot?.controller.running === true;

  if (status.isPending || projects.isPending) {
    return <LoadingState />;
  }
  if (status.isError) {
    return <ErrorState error={status.error} onRetry={() => void status.refetch()} />;
  }
  if (projects.isError) {
    return <ErrorState error={projects.error} onRetry={() => void projects.refetch()} />;
  }
  // Checked before recovery: the backend 404s recovery for an unknown project, which is not found, not an error.
  if (!listed) {
    return <Notice tone="error">{t('error.notFound')}</Notice>;
  }
  if (recovery.isPending) {
    return <LoadingState />;
  }
  if (recovery.isError) {
    return <ErrorState error={recovery.error} onRetry={() => void recovery.refetch()} />;
  }

  const taskOpen = Boolean(listed?.task);
  const pending = recovery.data.pending !== null;
  const reasons = [
    !enabled && t('project.reasonDisabled'),
    enabled && !taskOpen && t('project.reasonNoTask'),
    pending && t('project.reasonPending'),
    !controllerRunning && t('project.reasonStopped'),
  ].filter(Boolean) as string[];
  const recoveryBlocked = reasons.length > 0;

  const onRecover = () => {
    setNotice(null);
    requestRecovery.mutate(undefined, {
      onSuccess: () => setNotice({ tone: 'ok', text: t('project.recoverRequested') }),
      onError: (failure) => setNotice({ tone: 'error', text: errorText(failure, t) }),
    });
  };

  const result = recovery.data.result as { status?: unknown; message?: unknown } | null;

  return (
    <Stack gap="lg">
      <PageHeader back={<Anchor component={Link} to="/projects" size="sm">{t('project.back')}</Anchor>} title={name}
        actions={(
          <>
            <Button size="xs" variant="default" onClick={() => setDiagnose(true)} loading={diagnostics.isFetching}>
              {t('project.diagnose')}
            </Button>
            <ConfirmButton label={t('project.recoverButton')} title={t('project.recoverTitle')}
              body={t('project.recoverBody')} confirmLabel={t('project.recoverConfirm')}
              cancelLabel={t('project.recoverCancel')} onConfirm={onRecover} loading={requestRecovery.isPending}
              disabled={recoveryBlocked} color="orange" />
          </>
        )} />
      {projectState !== undefined || recoveryBlocked ? (
        <Group justify="space-between" align="flex-start" gap="sm">
          {projectState !== undefined ? <ProjectState value={projectState} /> : null}
          {recoveryBlocked ? <Text size="xs" c="dimmed" ml="auto">{reasons.join(' ')}</Text> : null}
        </Group>
      ) : null}

      {notice ? <Notice tone={notice.tone}>{notice.text}</Notice> : null}
      {pending ? <Notice tone="info">{t('project.recoveryQueued')}</Notice> : null}
      {result ? (
        <Notice tone={result.status === 'failed' ? 'error' : 'ok'}>
          {t('project.recoverOutcome', { status: String(result.status ?? ''), message: String(result.message ?? '') })}
        </Notice>
      ) : null}

      {diagnose ? <DiagnosisView query={diagnostics} /> : null}

      <Section title={t('project.backlog')}>
        <Stack gap="sm">
          <Text size="xs" c="dimmed">{t('project.backlogIntro')}</Text>
          {backlog.isPending ? <LoadingState /> : null}
          {backlog.isError ? (
            <Stack gap="xs">
              <Notice tone="error">{errorText(backlog.error, t)}</Notice>
              <Group><Button size="xs" variant="default" onClick={() => void backlog.refetch()}>{t('action.retry')}</Button></Group>
            </Stack>
          ) : null}
          {backlog.data && backlog.data.items.length === 0 ? <Text size="sm" c="dimmed">{t('project.backlogEmpty')}</Text> : null}
          {backlog.data && backlog.data.items.length > 0 ? (
            <RowList>
              {(backlog.data.items as BacklogItem[]).map((item) => (
                <Row key={item.number} main={(
                  <>
                    {githubUrl(item.url) ? (
                      <Anchor href={githubUrl(item.url)} target="_blank" rel="noopener noreferrer" size="sm">#{item.number}</Anchor>
                    ) : <Text component="span" size="sm">#{item.number}</Text>}{' '}
                    <Text component="span" size="sm">{item.title}</Text>
                  </>
                )}>
                  {item.task ? <StatusLabel tone="active">{t('project.backlogTask')}</StatusLabel> : null}
                  <Text size="sm" c="dimmed">{item.status}</Text>
                </Row>
              ))}
            </RowList>
          ) : null}
        </Stack>
      </Section>
    </Stack>
  );
}

/** Friendly diagnosis render: state, task, session, waiting, problems and the next step. Read-only. */
function DiagnosisView({ query }: { query: ReturnType<typeof useDiagnostics> }) {
  const { t } = useTranslation();
  if (query.isPending) {
    return <LoadingState />;
  }
  if (query.isError) {
    return <ErrorState error={query.error} onRetry={() => void query.refetch()} />;
  }
  const data = query.data as Record<string, unknown>;
  const problems = Array.isArray(data.problems) ? data.problems.map(String) : [];
  const task = data.task as Record<string, unknown> | null | undefined;
  const execution = data.execution as Record<string, unknown> | null | undefined;
  const waiting = data.waiting as Record<string, unknown> | undefined;
  const waits = ([['task_retry', t('project.waitTaskRetry')], ['worker_backoff', t('project.waitWorkerBackoff')]] as const)
    .flatMap(([key, label]) => {
      const wait = waiting?.[key] as { until?: unknown } | null | undefined;
      return wait ? [{ key, label, until: String(wait.until ?? '') }] : [];
    });

  return (
    <Section title={t('project.diagnosisTitle')}>
      <Stack gap="sm">
        <Text size="xs" c="dimmed">{t('project.diagnosisNote')}</Text>
        <Facts>
          <Fact label={t('project.state')}><ProjectState value={String(data.state ?? '')} /></Fact>
          <Fact label={t('project.task')}>
            <Text size="sm">{task ? `#${String(task.number ?? '')} ${phaseText(String(task.phase ?? ''), t)}` : t('project.noTask')}</Text>
          </Fact>
          <Fact label={t('project.execution')}>
            {execution?.status ? <StatusBadge kind="execution" value={String(execution.status)} />
              : <Text size="sm">{t('project.noExecution')}</Text>}
          </Fact>
          <Fact label={t('project.waiting')}>
            {waits.length === 0 ? <Text size="sm">{t('project.noWaiting')}</Text> : waits.map((wait) => (
              <Text key={wait.key} size="sm">{wait.label}: <Timestamp value={wait.until} /></Text>
            ))}
          </Fact>
        </Facts>
        <Text size="sm"><b>{t('project.problems')}:</b> {problems.length ? problems.join('; ') : t('project.noProblems')}</Text>
        <Text size="sm"><b>{t('project.nextStep')}:</b> {String(data.next_step ?? '')}</Text>
        {(data.recovery_request as { pending?: unknown } | null | undefined)?.pending ? (
          <Notice tone="info">{t('project.recoveryQueued')}</Notice>
        ) : null}
      </Stack>
    </Section>
  );
}
