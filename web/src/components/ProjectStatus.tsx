import { Anchor, Group, Stack, Text } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import type { ProjectSummary } from '../api/client';
import { githubUrl } from '../api/githubUrl';
import { ProjectState, StatusBadge } from './StatusBadge';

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
          {task?.phase ? <Text size="xs" c="dimmed">{task.phase}</Text> : null}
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
