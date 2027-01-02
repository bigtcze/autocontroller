// Rows of the Overview sections (issue #294): attention, current work and other projects. The words, tones and links come
// from the shared status block (ProjectStatus.tsx, activity.ts), the same as Projects and project detail. Overview adds
// only the arrangement: the review link, one release badge per project, and the quiet waits as one label line.
import { Anchor, Group, Stack, Text } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';
import classes from '../theme/console.module.css';
import { codeEntry, showsState, splitActivity, type Blocker } from '../components/activity';
import { ActivityLabel, Current, Deadline, Elapsed, TaskOnly, WaitLabels, WorkLine, useNow } from '../components/ProjectStatus';
import { Row } from '../components/PageLayout';
import { ProjectState, StatusBadge } from '../components/StatusBadge';
import type { Item } from './overviewGroups';

const detailPath = (name: string) => `/projects/${encodeURIComponent(name)}`;

/**
 * The release phase badge and tag, shown once on a project's first row. On a release_approval row the row's own label is
 * already "Awaiting approval", so the phase badge is left out and only the tag is shown.
 */
function Release({ item }: { item: Item }) {
  const release = item.project.release;
  if (!item.release || !release?.phase) {
    return null;
  }
  const approvalRow = item.blocker?.code === 'release_approval' || item.activity?.code === 'release_approval';
  return (
    <Group gap="xs">
      {approvalRow ? null : <StatusBadge kind="release" value={release.phase} />}
      {release.tag ? <Text span size="xs" c="dimmed" ff="monospace">{release.tag}</Text> : null}
    </Group>
  );
}

/** Links to the release page while the project waits for a release approval. */
function ReviewApproval({ code }: { code: string }) {
  const { t } = useTranslation();
  return code === 'release_approval' ? (
    <Anchor component={Link} to="/releases" size="xs">{t('overview.reviewApproval')}</Anchor>
  ) : null;
}

/** One attention background wait as its own row: its label, elapsed time, work, reason and deadline. */
function BlockerRow({ blocker, repo }: { blocker: Blocker; repo: string | null }) {
  const now = useNow();
  return (
    <>
      <Group gap="xs">
        <ActivityLabel code={blocker.code} />
        <Elapsed since={blocker.since} now={now} />
      </Group>
      <WorkLine work={{ kind: blocker.kind ?? null, number: blocker.number || null, title: blocker.title ?? null,
        url: blocker.url ?? null }} repo={repo} />
      {blocker.reason ? <Text size="xs" className={classes.wrap} lineClamp={2}>{blocker.reason}</Text> : null}
      <Deadline code={blocker.code} until={blocker.until} now={now} />
    </>
  );
}

/**
 * A row of the attention or current-work section. An attention background wait is its own row (`item.blocker`). Otherwise
 * the row is the project's primary activity with the shared status block, and its quiet waits as one label line. Without
 * an activity, only the owned task is known (TaskOnly), as on Projects.
 */
export function ActivityRow({ item }: { item: Item }) {
  const now = useNow();
  const { project, activity, blocker } = item;
  const name = <Anchor component={Link} to={detailPath(project.name)} size="sm" fw={600}>{project.name}</Anchor>;
  if (blocker) {
    return (
      <Row main={name}>
        <Stack gap={4} miw={0} className={classes.activity}>
          <BlockerRow blocker={blocker} repo={project.repo} />
          <ReviewApproval code={blocker.code} />
          <WaitLabels items={item.waits} project={project} />
          <Release item={item} />
        </Stack>
      </Row>
    );
  }
  if (!activity) {
    return (
      <Row main={name}>
        <Stack gap={4} miw={0} className={classes.activity}>
          <ProjectState value={item.state} />
          <TaskOnly project={project} />
          <Release item={item} />
        </Stack>
      </Row>
    );
  }
  return (
    <Row main={name}>
      <Stack gap={4} miw={0} className={classes.activity} data-testid="project-activity">
        {showsState(item.state, activity) ? <ProjectState value={item.state} /> : null}
        <Current project={project} activity={activity} full={false} now={now} waits={item.waits} labels />
        <ReviewApproval code={activity.code} />
        <Release item={item} />
      </Stack>
    </Row>
  );
}

/** A project that is not in attention or working: one compact line. A wait adds its ticket, deadline and reason clamped. */
export function OtherRow({ item }: { item: Item }) {
  const now = useNow();
  const { project, activity } = item;
  const waiting = activity !== null && codeEntry(activity.code).type === 'wait';
  const parts = activity && waiting ? splitActivity(activity) : null;
  return (
    <Row main={<Anchor component={Link} to={detailPath(project.name)} size="sm" fw={600}>{project.name}</Anchor>}>
      <Group gap="sm" miw={0} className={classes.activity}>
        {showsState(item.state, activity) ? <ProjectState value={item.state} /> : null}
        {activity ? <ActivityLabel code={activity.code} /> : <TaskOnly project={project} />}
        {parts ? (
          <>
            <WorkLine work={parts.work} url={parts.url} repo={project.repo} />
            <Deadline code={activity!.code} until={parts.until} now={now} />
            {parts.reason ? <Text size="xs" c="dimmed" className={classes.wrap} lineClamp={1}>{parts.reason}</Text> : null}
          </>
        ) : null}
        <WaitLabels items={item.waits} project={project} />
        <Release item={item} />
      </Group>
    </Row>
  );
}
