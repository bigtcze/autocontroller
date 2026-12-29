import { useState } from 'react';
import { Anchor, Button, Group, Stack, Table, Text, Title } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { Link, useParams } from 'react-router';
import { errorText } from '../api/errors';
import { githubUrl } from '../api/githubUrl';
import { POLL_MS, useBacklog, useDiagnostics, useProjects, useRecovery, useRequestRecovery, useSession, useStatus } from '../api/queries';
import { ErrorState, LoadingState } from '../components/StateViews';
import { Notice } from '../components/Notice';
import { ConfirmButton } from '../components/ConfirmButton';
import { ProjectState } from '../components/StatusBadge';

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
      <Anchor component={Link} to="/projects" size="sm">{t('project.back')}</Anchor>
      <Group justify="space-between" align="flex-start">
        <Stack gap={4}>
          <Title order={2}>{name}</Title>
          {projectState !== undefined ? <ProjectState value={projectState} /> : null}
        </Stack>
        <Group gap="xs">
          <Button size="xs" variant="default" onClick={() => setDiagnose(true)} loading={diagnostics.isFetching}>
            {t('project.diagnose')}
          </Button>
          <ConfirmButton label={t('project.recoverButton')} title={t('project.recoverTitle')}
            body={t('project.recoverBody')} confirmLabel={t('project.recoverConfirm')}
            cancelLabel={t('project.recoverCancel')} onConfirm={onRecover} loading={requestRecovery.isPending}
            disabled={recoveryBlocked} color="orange" />
        </Group>
      </Group>

      {notice ? <Notice tone={notice.tone}>{notice.text}</Notice> : null}
      {recoveryBlocked ? (
        <Text size="sm" c="dimmed">{reasons.join(' ')}</Text>
      ) : null}
      {pending ? <Notice tone="info">{t('project.recoveryQueued')}</Notice> : null}
      {result ? (
        <Notice tone={result.status === 'failed' ? 'error' : 'ok'}>
          {t('project.recoverOutcome', { status: String(result.status ?? ''), message: String(result.message ?? '') })}
        </Notice>
      ) : null}

      {diagnose ? <DiagnosisView name={name} query={diagnostics} /> : null}

      <Stack gap="sm">
        <Title order={3}>{t('project.backlog')}</Title>
        <Text size="sm" c="dimmed">{t('project.backlogIntro')}</Text>
        {backlog.isPending ? <LoadingState /> : null}
        {backlog.isError ? (
          <Stack gap="xs">
            <Notice tone="error">{errorText(backlog.error, t)}</Notice>
            <Group><Button size="xs" variant="default" onClick={() => void backlog.refetch()}>{t('action.retry')}</Button></Group>
          </Stack>
        ) : null}
        {backlog.data && backlog.data.items.length === 0 ? <Text size="sm" c="dimmed">{t('project.backlogEmpty')}</Text> : null}
        {backlog.data && backlog.data.items.length > 0 ? (
          <Table verticalSpacing="sm">
            <Table.Tbody>
              {(backlog.data.items as BacklogItem[]).map((item) => (
                <Table.Tr key={item.number}>
                  <Table.Td>
                    {githubUrl(item.url) ? (
                      <Anchor href={githubUrl(item.url)} target="_blank" rel="noopener noreferrer" size="sm">#{item.number}</Anchor>
                    ) : <Text component="span" size="sm">#{item.number}</Text>}{' '}
                    <Text component="span" size="sm">{item.title}</Text>
                  </Table.Td>
                  <Table.Td><Text size="sm" c="dimmed">{item.status}</Text></Table.Td>
                  <Table.Td>{item.task ? <Text size="sm">{t('project.backlogTask')}</Text> : null}</Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        ) : null}
      </Stack>
    </Stack>
  );
}

/** Friendly diagnosis render: state, task, session, waiting, problems and the next step. Read-only. */
function DiagnosisView({ name, query }: { name: string; query: ReturnType<typeof useDiagnostics> }) {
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
  const waits = [
    waiting?.task_retry ? `${t('project.waitTaskRetry')}: ${String((waiting.task_retry as { until?: unknown }).until ?? '')}` : null,
    waiting?.worker_backoff ? `${t('project.waitWorkerBackoff')}: ${String((waiting.worker_backoff as { until?: unknown }).until ?? '')}` : null,
  ].filter((text): text is string => text !== null);

  return (
    <Stack gap="sm" aria-label={t('project.diagnosisTitle')}>
      <Title order={3}>{t('project.diagnosisTitle')}</Title>
      <Text size="sm" c="dimmed">{t('project.diagnosisNote')}</Text>
      <Text size="sm"><b>{t('project.state')}:</b> {String(data.state ?? '')}</Text>
      <Text size="sm"><b>{t('project.task')}:</b> {task ? `#${String(task.number ?? '')} ${String(task.phase ?? '')}` : t('project.noTask')}</Text>
      <Text size="sm"><b>{t('project.execution')}:</b> {execution ? String(execution.status ?? '') : t('project.noExecution')}</Text>
      <Text size="sm"><b>{t('project.waiting')}:</b> {waits.length ? waits.join('; ') : t('project.noWaiting')}</Text>
      <Text size="sm"><b>{t('project.problems')}:</b> {problems.length ? problems.join('; ') : t('project.noProblems')}</Text>
      <Text size="sm"><b>{t('project.nextStep')}:</b> {String(data.next_step ?? '')}</Text>
      {data.recovery_request ? <Notice tone="info">{t('project.recoveryQueued')}</Notice> : null}
      <Text size="xs" c="dimmed">{name}</Text>
    </Stack>
  );
}
