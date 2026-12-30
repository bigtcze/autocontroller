import { Anchor, Group, Stack, Text } from '@mantine/core';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';
import type { ProjectSummary } from '../api/client';
import { githubUrl } from '../api/githubUrl';
import { LongValue } from './PageLayout';
import { ProjectState, StatusBadge } from './StatusBadge';

// The controller's task phases (storage_schema.PHASES_TASK).
const PHASES = ['selection', 'code', 'repair', 'ci', 'merge', 'postmerge'] as const;

/** A task phase in words; a phase this console does not know is shown as the backend wrote it. */
export function phaseText(phase: string, t: TFunction): string {
  const known = PHASES.find((entry) => entry === phase);
  return known ? t(`projects.phases.${known}`) : phase;
}

/** The name column of a project row: a link to the project, then its repository. */
export function ProjectIdentity({ project }: { project: ProjectSummary }) {
  const { t } = useTranslation();
  return (
    <Stack gap={0}>
      <Anchor component={Link} to={`/projects/${encodeURIComponent(project.name)}`} size="sm" fw={600}>
        {project.name}
      </Anchor>
      <Text size="xs" c="dimmed" ff="monospace" component="div">
        <LongValue>{project.repo || t('overview.noRepo')}</LongValue>
      </Text>
    </Stack>
  );
}

/**
 * The status column of a project row: its state, then the ticket and pull request being worked on and a pending
 * release. Nothing is shown for work that does not exist.
 */
export function ProjectStatus({ project, state }: { project: ProjectSummary; state: string }) {
  const { t } = useTranslation();
  const { task, release } = project;
  const ticketUrl = githubUrl(task?.url);
  const pr = task?.pr_number;
  const prUrl = pr ? githubUrl(`https://github.com/${project.repo ?? ''}/pull/${pr}`) : undefined;
  const ticket = typeof task?.number === 'number' ? t('projects.ticket', { number: task.number }) : null;
  const external = { target: '_blank', rel: 'noopener noreferrer', size: 'sm' } as const;
  return (
    <Stack gap={4} align="flex-start" w={{ base: '100%', sm: '18rem' }}>
      <ProjectState value={state} />
      {ticket || task?.phase || (pr && prUrl) ? (
        <Group gap="xs">
          {ticket ? (ticketUrl ? <Anchor href={ticketUrl} {...external}>{ticket}</Anchor> : <Text size="sm">{ticket}</Text>) : null}
          {pr && prUrl ? <Anchor href={prUrl} {...external}>{t('projects.pr', { number: pr })}</Anchor> : null}
          {task?.phase ? <Text size="xs" c="dimmed">{phaseText(task.phase, t)}</Text> : null}
        </Group>
      ) : null}
      {release?.phase ? (
        <Group gap="xs">
          <StatusBadge kind="release" value={release.phase} />
          {release.tag ? <Text size="xs" c="dimmed" ff="monospace">{release.tag}</Text> : null}
        </Group>
      ) : null}
    </Stack>
  );
}
