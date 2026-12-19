import { useState } from 'react';
import { Anchor, Button, Group, Modal, Stack, Table, Text, Title } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';
import { useQueryClient } from '@tanstack/react-query';
import { ApiError, type ProjectSummary } from '../api/client';
import { errorText } from '../api/errors';
import { queryKeys, useGithub, useProjects, usePatchSettings, useSession, useSettings } from '../api/queries';
import { ErrorState, LoadingState } from '../components/StateViews';
import { Notice } from '../components/Notice';
import { StatusBadge } from '../components/StatusBadge';
import { ApplyBar } from '../components/ApplyBar';
import { GithubConnectPanel } from '../components/GithubConnectPanel';
import { OnboardingForm } from '../components/OnboardingForm';

/** The task and release fields the list reads. The contract leaves them open, so only what the page shows is named. */
type TaskView = { number?: number; url?: string; pr_number?: number | null };
type ReleaseView = { phase?: string };

/**
 * Projects: the managed repositories with live state, the current ticket and pull request, the release phase and a
 * pause/resume switch. A pause writes the enabled flag with the settings revision; Apply then applies it. Add project
 * opens the onboarding form. Diagnose and Recovery live on the project detail page, not here.
 */
export function ProjectsPage() {
  const { t } = useTranslation();
  const session = useSession();
  const csrfToken = session.data?.csrf_token ?? null;
  const queryClient = useQueryClient();
  const projects = useProjects();
  const settings = useSettings();
  const patch = usePatchSettings(csrfToken);
  const [changed, setChanged] = useState(false);
  const [notice, setNotice] = useState<{ tone: 'ok' | 'warn' | 'error'; text: string } | null>(null);
  const [adding, setAdding] = useState(false);
  const github = useGithub();

  if (projects.isPending || settings.isPending) {
    return <LoadingState />;
  }
  if (projects.isError) {
    return <ErrorState error={projects.error} onRetry={() => void projects.refetch()} />;
  }
  if (settings.isError) {
    return <ErrorState error={settings.error} onRetry={() => void settings.refetch()} />;
  }

  const togglePaused = (project: ProjectSummary) => {
    setNotice(null);
    patch.mutate({
      revision: settings.data.revision,
      changes: { projects: { [project.name]: { enabled: !project.enabled } } },
    }, {
      onSuccess: () => {
        setChanged(true);
        setNotice({ tone: 'ok', text: t('projects.saved') });
      },
      onError: (failure) => {
        if (failure instanceof ApiError && failure.status === 409) {
          void queryClient.invalidateQueries({ queryKey: queryKeys.settings });
          setNotice({ tone: 'warn', text: t('projects.conflict') });
        } else {
          setNotice({ tone: 'error', text: errorText(failure, t) });
        }
      },
    });
  };

  const rows = projects.data.projects;

  return (
    <Stack gap="md">
      <Group justify="space-between">
        <Title order={2}>{t('projects.title')}</Title>
        <Button size="xs" onClick={() => setAdding(true)}>{t('projects.add')}</Button>
      </Group>
      <Text size="sm" c="dimmed">{t('projects.intro')}</Text>
      <ApplyBar csrfToken={csrfToken} changed={changed} onApplied={() => setChanged(false)} />
      {notice ? <Notice tone={notice.tone}>{notice.text}</Notice> : null}
      {patch.isPending ? <Text size="sm">{t('status.loading')}</Text> : null}
      {rows.length === 0 ? (
        <Text c="dimmed" size="sm">{t('projects.empty')}</Text>
      ) : (
        <Table.ScrollContainer minWidth={640}>
          <Table verticalSpacing="sm">
            <Table.Thead>
              <Table.Tr>
                <Table.Th>{t('projects.colName')}</Table.Th>
                <Table.Th>{t('projects.colState')}</Table.Th>
                <Table.Th>{t('projects.colTicket')}</Table.Th>
                <Table.Th>{t('projects.colRelease')}</Table.Th>
                <Table.Th>{t('projects.colAction')}</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {rows.map((project) => (
                <ProjectRow key={project.name} project={project} disabled={patch.isPending || settings.isFetching}
                  onToggle={() => togglePaused(project)} />
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}
      <Modal opened={adding} onClose={() => setAdding(false)} title={t('onboarding.title')} size="lg" centered>
        {github.data?.ok ? (
          <OnboardingForm csrfToken={csrfToken} />
        ) : (
          <Stack gap="md">
            <Notice tone="info">{t('onboarding.needsConnect')}</Notice>
            <GithubConnectPanel csrfToken={csrfToken} />
          </Stack>
        )}
      </Modal>
    </Stack>
  );
}

function ProjectRow({ project, disabled, onToggle }: { project: ProjectSummary; disabled: boolean; onToggle: () => void }) {
  const { t } = useTranslation();
  const task = project.task as TaskView | null;
  const release = project.release as ReleaseView | null;
  const repo = project.repo ?? '';
  return (
    <Table.Tr>
      <Table.Td>
        <Anchor component={Link} to={`/projects/${encodeURIComponent(project.name)}`} fw={600}>{project.name}</Anchor>
        <Text size="xs" c="dimmed">{repo || t('overview.noRepo')}</Text>
      </Table.Td>
      <Table.Td><StatusBadge kind="project" value={project.state} /></Table.Td>
      <Table.Td>
        <Stack gap={2}>
          {task?.number !== undefined && task.url ? (
            <Anchor href={task.url} target="_blank" rel="noopener noreferrer" size="sm">
              {t('projects.ticket', { number: task.number })}
            </Anchor>
          ) : <Text size="sm" c="dimmed">{t('projects.none')}</Text>}
          {task?.pr_number && repo ? (
            <Anchor href={`https://github.com/${repo}/pull/${task.pr_number}`} target="_blank" rel="noopener noreferrer" size="sm">
              {t('projects.pr', { number: task.pr_number })}
            </Anchor>
          ) : null}
        </Stack>
      </Table.Td>
      <Table.Td><Text size="sm">{release?.phase ?? t('projects.none')}</Text></Table.Td>
      <Table.Td>
        <Button size="xs" variant="default" disabled={disabled} onClick={onToggle}>
          {project.enabled ? t('projects.pause') : t('projects.resume')}
        </Button>
      </Table.Td>
    </Table.Tr>
  );
}
