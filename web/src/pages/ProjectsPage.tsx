import { useState } from 'react';
import { Anchor, Button, Group, Modal, Stack, Text } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';
import { useQueryClient } from '@tanstack/react-query';
import type { ProjectSummary } from '../api/client';
import { failureNotice } from '../api/failureNotice';
import { POLL_MS, useGithub, useProjects, usePatchSettings, useSession, useSettings } from '../api/queries';
import { ErrorState, LoadingState } from '../components/StateViews';
import { Notice } from '../components/Notice';
import { LongValue, PageHeader, Row, RowList } from '../components/PageLayout';
import { ProjectStatus } from '../components/ProjectStatus';
import { GithubConnectPanel } from '../components/GithubConnectPanel';
import { OnboardingForm } from '../components/OnboardingForm';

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
  const projects = useProjects({ refetchInterval: POLL_MS });
  const settings = useSettings();
  const patch = usePatchSettings(csrfToken);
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
        setNotice({ tone: 'ok', text: t('projects.saved') });
      },
      onError: (failure) => setNotice(failureNotice(failure, queryClient, t('projects.conflict'), t)),
    });
  };

  const rows = projects.data.projects;

  return (
    <Stack gap="md">
      <PageHeader title={t('projects.title')} description={t('projects.intro')}
        actions={<Button size="xs" onClick={() => setAdding(true)}>{t('projects.add')}</Button>} />
      {notice ? <Notice tone={notice.tone}>{notice.text}</Notice> : null}
      {patch.isPending ? <Text size="sm">{t('status.loading')}</Text> : null}
      {rows.length === 0 ? (
        <Text c="dimmed" size="sm">{t('projects.empty')}</Text>
      ) : (
        <RowList>
          {rows.map((project) => (
            <ProjectRow key={project.name} project={project} disabled={patch.isPending || settings.isFetching}
              onToggle={() => togglePaused(project)} />
          ))}
        </RowList>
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
  const detail = `/projects/${encodeURIComponent(project.name)}`;
  return (
    <Row main={(
      <Stack gap={0}>
        <Anchor component={Link} to={detail} size="sm" fw={600} c="var(--mantine-color-text)">{project.name}</Anchor>
        <Text size="xs" c="dimmed" ff="monospace" component="div">
          <LongValue>{project.repo || t('overview.noRepo')}</LongValue>
        </Text>
      </Stack>
    )}>
      <ProjectStatus project={project} state={project.state} />
      <Group gap="sm" wrap="nowrap" ml="auto" w={{ sm: '10rem' }} justify="flex-end">
        <Button size="xs" variant="default" disabled={disabled} onClick={onToggle}>
          {project.enabled ? t('projects.pause') : t('projects.resume')}
        </Button>
        <Anchor component={Link} to={detail} size="sm">{t('projects.details')}</Anchor>
      </Group>
    </Row>
  );
}
