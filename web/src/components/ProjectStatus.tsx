import { useEffect, useState } from 'react';
import { Anchor, Group, Stack, Text } from '@mantine/core';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';
import type { ProjectSummary } from '../api/client';
import { githubUrl } from '../api/githubUrl';
import classes from '../theme/console.module.css';
import {
  describeCode, showsState, splitActivity, taskWork, workHref, workLabel, type Activity, type Blocker, type Work,
} from './activity';
import { LongValue, Timestamp } from './PageLayout';
import { ProjectState, StatusBadge, StatusLabel } from './StatusBadge';

// The controller's task phases (storage_schema.PHASES_TASK).
const PHASES = ['selection', 'code', 'repair', 'ci', 'merge', 'postmerge'] as const;
/** Background waits shown in a list row; project detail shows them all. */
const ROW_WAITS = 3;
const external = { target: '_blank', rel: 'noopener noreferrer' } as const;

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

/** The current time, refreshed so that elapsed and remaining times move while the data does not change. */
export function useNow(): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 30_000);
    return () => clearInterval(timer);
  }, []);
  return now;
}

function duration(milliseconds: number, t: TFunction): string {
  const minutes = Math.floor(milliseconds / 60_000);
  if (minutes < 1) {
    return t('activity.underMinute');
  }
  if (minutes < 60) {
    return t('activity.minutes', { minutes });
  }
  const hours = Math.floor(minutes / 60);
  if (hours < 24) {
    return minutes % 60 ? t('activity.hours', { hours, minutes: minutes % 60 }) : t('activity.wholeHours', { hours });
  }
  return t('activity.days', { days: Math.floor(hours / 24), hours: hours % 24 });
}

/** "for 12 min", from the start the server recorded. Nothing when it is unknown. */
export function Elapsed({ since, now }: { since: string | null | undefined; now: number }) {
  const { t } = useTranslation();
  const start = since ? Date.parse(since) : Number.NaN;
  return Number.isNaN(start) ? null : (
    <Text span size="xs" c="dimmed">{t('activity.elapsed', { duration: duration(Math.max(0, now - start), t) })}</Text>
  );
}

/** The next retry or deadline, with the time left while it is still ahead. */
export function Deadline({ code, until, now }: { code: string; until: string | null | undefined; now: number }) {
  const { t } = useTranslation();
  if (!until) {
    return null;
  }
  const kind = describeCode(code, t).deadline ?? 'until';
  const left = Date.parse(until) - now;
  return (
    <Text size="xs" c="dimmed">
      {t(`activity.deadline.${kind}`)} <Timestamp value={until} />
      {left > 0 ? ` (${t('activity.remaining', { duration: duration(left, t) })})` : null}
    </Text>
  );
}

/**
 * What a work item is and where it lives: "Issue #7" or "Renovate PR #12", its title, and for an Issue the pull request
 * opened for it. A URL that is a workflow run is named as one.
 */
export function WorkLine({ work, url, repo, pr }: { work: Work | null; url?: string | null; repo: string | null | undefined;
  pr?: number | null }) {
  const { t } = useTranslation();
  const label = work ? workLabel(work.kind, work.number, t) : null;
  const href = work ? workHref({ ...work, url: work.url ?? url ?? null }, repo) : githubUrl(url);
  const run = href?.includes('/actions/runs/') ? href : undefined;
  const prHref = pr && repo ? githubUrl(`https://github.com/${repo}/pull/${pr}`) : undefined;
  if (!label && !work?.title && !href && !prHref) {
    return null;
  }
  return (
    <Group gap="xs" align="baseline" miw={0} style={{ rowGap: 0 }}>
      {label ? (href && !run
        ? <Anchor href={href} {...external} size="sm" fw={600}>{label}</Anchor>
        : <Text size="sm" fw={600}>{label}</Text>) : null}
      {work?.title ? <Text size="sm" miw={0} className={classes.wrap}>{work.title}</Text> : null}
      {prHref ? <Anchor href={prHref} {...external} size="sm">{t('projects.pr', { number: Number(pr) })}</Anchor> : null}
      {run ? <Anchor href={run} {...external} size="sm">{t('activity.run')}</Anchor> : null}
      {!label && href && !run ? <Anchor href={href} {...external} size="sm">{t('activity.openGithub')}</Anchor> : null}
    </Group>
  );
}

/** The activity as one label. The diagnosis view uses it too, so a state is never named two ways. */
export function ActivityLabel({ code }: { code: string }) {
  const { t } = useTranslation();
  const entry = describeCode(code, t);
  return <StatusLabel tone={entry.tone}>{entry.label}</StatusLabel>;
}

/** Waits that are not the current step. Quieter than active work: no tinted label, set off by a dashed rule. */
export function Background({ items, project, full, now }: { items: Blocker[]; project: ProjectSummary; full: boolean; now: number }) {
  const { t } = useTranslation();
  const shown = full ? items : items.slice(0, ROW_WAITS);
  return (
    <div className={classes.background}>
      <Text size="xs" c="dimmed" fw={600}>{t('activity.background')}</Text>
      <ul aria-label={t('activity.background')}>
        {shown.map((item, index) => {
          const entry = describeCode(item.code, t);
          return (
            <li key={`${item.code}:${item.kind}:${item.number}:${index}`}>
              <Group gap="xs" align="baseline">
                <Text size="xs" fw={600}>{entry.label}</Text>
                <Elapsed since={item.since} now={now} />
              </Group>
              <WorkLine work={{ kind: item.kind ?? null, number: item.number || null, title: item.title ?? null,
                url: item.url ?? null }} repo={project.repo} />
              {item.reason ? (
                <Text size="xs" c="dimmed" className={classes.wrap} lineClamp={full ? undefined : 2}>{item.reason}</Text>
              ) : null}
              <Deadline code={item.code} until={item.until} now={now} />
            </li>
          );
        })}
      </ul>
      {shown.length < items.length ? (
        <Anchor component={Link} to={`/projects/${encodeURIComponent(project.name)}`} size="xs">
          {t('activity.more', { count: items.length - shown.length })}
        </Anchor>
      ) : null}
    </div>
  );
}

/** Quiet background waits as one label line that links to the project. Overview shows these; the project page lists each. */
export function WaitLabels({ items, project }: { items: Blocker[]; project: ProjectSummary }) {
  const { t } = useTranslation();
  if (items.length === 0) {
    return null;
  }
  const labels = items.map((item) => describeCode(item.code, t).label);
  return (
    <Anchor component={Link} to={`/projects/${encodeURIComponent(project.name)}`} size="xs" c="dimmed">
      {`${t('activity.background')}: ${labels.join(', ')}`}
    </Anchor>
  );
}

/**
 * The current step of a project: what it is, what it is about, why it waits and for how long. `waits` replaces the
 * activity's own background list (Overview passes only the quiet waits, since attention waits are rows of their own);
 * `labels` shows them as one short line instead of the full list.
 */
export function Current({ project, activity, full, now, waits, labels = false }: { project: ProjectSummary; activity: Activity;
  full: boolean; now: number; waits?: Blocker[]; labels?: boolean }) {
  const { t } = useTranslation();
  const entry = describeCode(activity.code, t);
  const { work, reason, since, until, url, background: own } = splitActivity(activity);
  const background = waits ?? own;
  const { task } = project;
  // The pull request of an Issue task, only beside that same Issue.
  const pr = task?.kind === 'issue' && work?.kind === 'issue' && work.number === task.number ? task.pr_number : null;
  return (
    <>
      <Stack gap={2} miw={0}>
        <Group gap="xs">
          <ActivityLabel code={activity.code} />
          <Elapsed since={since} now={now} />
        </Group>
        <WorkLine work={work} url={url} repo={project.repo} pr={pr} />
        {entry.note ? <Text size="xs" c="dimmed">{entry.note}</Text> : null}
        {reason ? (
          <Text size="xs" className={classes.wrap} lineClamp={full ? undefined : 3}>{reason}</Text>
        ) : null}
        <Deadline code={activity.code} until={until} now={now} />
        {activity.evidence === 'state' && entry.type === 'work' ? (
          <Text size="xs" c="dimmed">{t('activity.fromState')}</Text>
        ) : null}
        {activity.session_id ? (
          <Anchor component={Link} to={`/sessions/${encodeURIComponent(activity.session_id)}`} size="xs">
            {t('activity.session')}
          </Anchor>
        ) : null}
      </Stack>
      {background.length > 0 ? (labels
        ? <WaitLabels items={background} project={project} />
        : <Background items={background} project={project} full={full} now={now} />) : null}
    </>
  );
}

/** Without an activity (disabled project, unreadable store) only the owned task is known. */
export function TaskOnly({ project }: { project: ProjectSummary }) {
  const { t } = useTranslation();
  const { task } = project;
  const work = taskWork(task);
  return (
    <>
      <WorkLine work={work} repo={project.repo} pr={work?.kind === 'issue' ? task?.pr_number : null} />
      {task?.phase ? <Text size="xs" c="dimmed">{phaseText(task.phase, t)}</Text> : null}
    </>
  );
}

/**
 * The status of a project, the same on Overview, Projects and project detail: its current activity (or, without one, the
 * owned task), a project state that adds to it, and a pending release. The background waits are shown by `Current`
 * within the activity; `full` shows every wait and whole reasons.
 */
export function ProjectStatus({ project, state, full = false }: { project: ProjectSummary; state: string; full?: boolean }) {
  const { activity, release } = project;
  const now = useNow();
  return (
    <Stack gap={6} align="stretch" className={classes.activity} data-testid="project-activity">
      {showsState(state, activity) ? <ProjectState value={state} /> : null}
      {activity ? <Current project={project} activity={activity} full={full} now={now} /> : <TaskOnly project={project} />}
      {release?.phase ? (
        <Group gap="xs">
          <StatusBadge kind="release" value={release.phase} />
          {release.tag ? <Text size="xs" c="dimmed" ff="monospace">{release.tag}</Text> : null}
        </Group>
      ) : null}
    </Stack>
  );
}
