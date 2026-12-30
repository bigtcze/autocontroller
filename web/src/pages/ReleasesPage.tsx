import { useState } from 'react';
import { Anchor, Button, CopyButton, Group, Stack, Table, Text, Title } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';
import { errorText } from '../api/errors';
import { githubUrl } from '../api/githubUrl';
import { useGithubReleases, useReleases, useSession } from '../api/queries';
import { AutoControllerPanel } from '../components/AutoControllerPanel';
import { ErrorState, LoadingState } from '../components/StateViews';
import { Notice } from '../components/Notice';
import { Fact, Facts, LongValue, PageHeader, Section, Timestamp } from '../components/PageLayout';
import { StatusBadge, StatusLabel } from '../components/StatusBadge';
import classes from '../theme/console.module.css';

// The contract leaves these objects open, so the fields the page reads are named here (a view, not an API DTO).
type Release = {
  type?: string;
  phase?: string;
  number?: number;
  tag?: string;
  candidate?: string;
  baseline?: string;
  qualification?: { run_id?: number | string | null };
  version_scope: string[];
  notes: string;
  approval: { phrase: string } | null;
};
type ReleaseRow = { project: string; repo: string | null; release_enabled: boolean; decision: string | null; release: Release | null };
type HistoryItem = { tag?: string; published_at?: string; draft?: boolean; prerelease?: boolean };

/** Why release state is unavailable. A stopped upgrade is pending a migration, not a database that cannot be read (#301). */
function releaseUnavailableKey(database: string): 'releases.pendingMigration' | 'releases.notActivated' | 'releases.unavailable' {
  if (database === 'pending migration') return 'releases.pendingMigration';
  if (database === 'not activated yet') return 'releases.notActivated';
  return 'releases.unavailable';
}

const TYPE_LABEL = {
  MAINTENANCE: 'releases.typeMaintenance',
  HOTFIX: 'releases.typeHotfix',
  FEATURE: 'releases.typeFeature',
  NO_RELEASE: 'releases.typeNone',
} as const;

/**
 * Releases: each project's pending release proposal, its evidence and the owner's approval phrase. Approval is an
 * owner action on GitHub, so this page shows the exact phrase and the coordinator issue link, and never offers an
 * approve button. Previous GitHub releases load on demand, because they are a live GitHub read.
 */
export function ReleasesPage() {
  const { t } = useTranslation();
  const session = useSession();
  return (
    <Stack gap="xl">
      <PageHeader title={t('releases.title')} />
      <AutoControllerPanel csrfToken={session.data?.csrf_token ?? null} />
      <Section title={t('releases.projects')}>
        <ProjectReleases />
      </Section>
    </Stack>
  );
}

/** Each project's pending release proposal. Its own component, so a failed read never hides the AutoController panel. */
function ProjectReleases() {
  const { t } = useTranslation();
  const releases = useReleases();

  if (releases.isPending) {
    return <LoadingState />;
  }
  if (releases.isError) {
    return <ErrorState error={releases.error} onRetry={() => void releases.refetch()} />;
  }

  const rows = releases.data.releases as ReleaseRow[];
  const pending = rows.filter((row) => row.release !== null);

  return (
    <Stack gap="md">
      <Text size="sm" c="dimmed">{t('releases.intro')}</Text>
      {!releases.data.available ? <Notice tone="warn">{t(releaseUnavailableKey(releases.data.database))}</Notice> : null}
      {pending.length === 0 ? <Text c="dimmed" size="sm">{t('releases.empty')}</Text> : null}
      {pending.length > 0 ? (
        <Stack gap="xl" className={classes.divided}>
          {pending.map((row) => (
            <Stack key={row.project} gap="sm">
              <Group justify="space-between">
                <Anchor component={Link} to={`/projects/${encodeURIComponent(row.project)}`} fw={600}>{row.project}</Anchor>
                <StatusLabel tone={row.release_enabled ? 'ok' : 'idle'}>
                  {row.release_enabled ? t('releases.enabled') : t('releases.releaseOff')}
                </StatusLabel>
              </Group>
              <ReleaseDetails row={row} release={row.release ?? EMPTY_RELEASE} />
            </Stack>
          ))}
        </Stack>
      ) : null}
      <PreviousReleases rows={rows} />
    </Stack>
  );
}

/** The label of a release type or decision code, or null for a code this console does not know. */
function typeKey(code: string) {
  return Object.hasOwn(TYPE_LABEL, code) ? TYPE_LABEL[code as keyof typeof TYPE_LABEL] : null;
}

const EMPTY_RELEASE: Release = { version_scope: [], notes: '', approval: null };

function ReleaseDetails({ row, release }: { row: ReleaseRow; release: Release }) {
  const { t } = useTranslation();
  const repo = row.repo ?? '';
  const typeLabel = t(typeKey(release.type ?? '') ?? 'releases.typeNone');
  const decisionKey = typeKey(row.decision ?? '');
  const qualificationRun = release.qualification?.run_id;
  const coordinatorUrl = release.number ? githubUrl(`https://github.com/${repo}/issues/${release.number}`) : undefined;
  const runUrl = qualificationRun ? githubUrl(`https://github.com/${repo}/actions/runs/${qualificationRun}`) : undefined;
  return (
    <Stack gap="xs">
      <Group gap="sm">
        <Text size="sm" fw={600}>{typeLabel}</Text>
        {release.phase ? (
          <Group gap={4}>
            <Text size="sm" c="dimmed">{t('releases.phase')}:</Text>
            <StatusBadge kind="release" value={String(release.phase)} />
          </Group>
        ) : null}
      </Group>
      {row.decision ? (
        <Text size="sm">{t('releases.decision', { decision: decisionKey ? t(decisionKey) : row.decision })}</Text>
      ) : null}
      {release.tag || release.candidate || release.baseline || release.version_scope.length ? (
        <Facts>
          {release.tag ? <Fact label={t('releases.tag')}><Text size="sm" ff="monospace">{String(release.tag)}</Text></Fact> : null}
          {([['releases.candidate', release.candidate], ['releases.baseline', release.baseline]] as const).map(([label, value]) => (
            value ? (
              <Fact key={label} label={t(label)}>
                <Text component="div" size="sm" ff="monospace" maw="16rem"><LongValue>{String(value)}</LongValue></Text>
              </Fact>
            ) : null
          ))}
          {release.version_scope.length ? (
            <Fact label={t('releases.versionScope')}><Text size="sm">{release.version_scope.join(', ')}</Text></Fact>
          ) : null}
        </Facts>
      ) : null}
      {release.number || runUrl ? (
        <Group gap="md">
          {release.number ? (
            coordinatorUrl ? (
              <Anchor href={coordinatorUrl} target="_blank" rel="noopener noreferrer" size="sm">
                {t('releases.coordinator', { number: release.number })}
              </Anchor>
            ) : <Text size="sm">{t('releases.coordinator', { number: release.number })}</Text>
          ) : null}
          {runUrl ? (
            <Anchor href={runUrl} target="_blank" rel="noopener noreferrer" size="sm">{t('releases.qualification')}</Anchor>
          ) : null}
        </Group>
      ) : null}
      <Text size="sm" fw={600}>{t('releases.notes')}</Text>
      {release.notes ? (
        <Text component="pre" size="sm" maw="48rem" style={{ whiteSpace: 'pre-wrap', margin: 0 }}>{release.notes}</Text>
      ) : <Text size="sm" c="dimmed">{t('releases.noNotes')}</Text>}
      {release.approval ? (
        <Stack gap="xs" maw="48rem" className={classes.surface}>
          <Text size="sm" fw={600}>{t('releases.approval')}</Text>
          <Text size="sm">{t('releases.approvalIntro')}</Text>
          <Text ff="monospace" size="sm" style={{ wordBreak: 'break-all' }}>{release.approval.phrase}</Text>
          <Group gap="sm">
            <CopyButton value={release.approval.phrase}>
              {({ copied, copy }) => (
                <Button size="xs" variant="default" onClick={copy}>
                  {copied ? t('releases.copied') : t('releases.copyPhrase')}
                </Button>
              )}
            </CopyButton>
            {coordinatorUrl ? (
              <Anchor href={coordinatorUrl} target="_blank" rel="noopener noreferrer" size="sm">
                {t('releases.openIssue')}
              </Anchor>
            ) : null}
          </Group>
        </Stack>
      ) : null}
    </Stack>
  );
}

/** Previous GitHub releases of the listed projects, loaded only when the user asks for one project's history. */
function PreviousReleases({ rows }: { rows: ReleaseRow[] }) {
  const { t } = useTranslation();
  const [selected, setSelected] = useState<ReleaseRow | null>(null);
  const history = useGithubReleases(selected?.project ?? '', selected !== null);
  const historyItems = (history.data?.releases ?? []) as HistoryItem[];
  // The current published release: the first entry that is neither a draft nor a pre-release.
  const latest = historyItems.find((item) => !item.draft && !item.prerelease);
  if (rows.length === 0) {
    return null;
  }
  return (
    <Stack gap="sm">
      <Title order={4}>{t('releases.previous')}</Title>
      <Group gap="xs">
        {rows.map((row) => (
          <Button key={row.project} size="xs" variant={selected?.project === row.project ? 'filled' : 'default'}
            onClick={() => setSelected(row)}>
            {row.project}
          </Button>
        ))}
      </Group>
      {selected === null ? <Text size="sm" c="dimmed">{t('releases.loadPrevious')}</Text> : null}
      {history.isFetching ? <LoadingState /> : null}
      {history.isError ? <Notice tone="error">{errorText(history.error, t)}</Notice> : null}
      {history.data && historyItems.length === 0 ? <Text size="sm" c="dimmed">{t('releases.noPrevious')}</Text> : null}
      {latest ? <Text size="sm"><b>{t('releases.latest')}</b>: {latest.tag}</Text> : null}
      {historyItems.length > 0 ? (
        <Table verticalSpacing="xs" maw="40rem">
          <Table.Tbody>
            {historyItems.map((item) => {
              const tag = item.tag ?? '';
              const tagUrl = githubUrl(`https://github.com/${selected?.repo ?? ''}/releases/tag/${encodeURIComponent(tag)}`);
              return (
                <Table.Tr key={tag}>
                  <Table.Td>
                    {tagUrl ? (
                      <Anchor href={tagUrl} target="_blank" rel="noopener noreferrer" size="sm">{tag}</Anchor>
                    ) : <Text size="sm">{tag}</Text>}
                  </Table.Td>
                  <Table.Td><Text size="sm">{item.published_at ? <Timestamp value={item.published_at} /> : null}</Text></Table.Td>
                  <Table.Td>
                    {item.draft ? <StatusLabel tone="idle">{t('releases.draft')}</StatusLabel> : null}{' '}
                    {item.prerelease ? <StatusLabel tone="attention">{t('releases.prerelease')}</StatusLabel> : null}
                  </Table.Td>
                </Table.Tr>
              );
            })}
          </Table.Tbody>
        </Table>
      ) : null}
    </Stack>
  );
}
