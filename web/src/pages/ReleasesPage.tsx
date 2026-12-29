import { useState } from 'react';
import { Anchor, Badge, Button, CopyButton, Group, Stack, Table, Text, Title } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';
import { errorText } from '../api/errors';
import { githubUrl } from '../api/githubUrl';
import { useGithubReleases, useReleases, useSession } from '../api/queries';
import { AutoControllerPanel } from '../components/AutoControllerPanel';
import { ErrorState, LoadingState } from '../components/StateViews';
import { Notice } from '../components/Notice';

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
    <Stack gap="md">
      <Title order={2}>{t('releases.title')}</Title>
      <AutoControllerPanel csrfToken={session.data?.csrf_token ?? null} />
      <ProjectReleases />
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
      {pending.map((row) => (
        <Stack key={row.project} gap="sm" p="md" style={{ border: '1px solid var(--mantine-color-default-border)', borderRadius: 8 }}>
          <Group justify="space-between">
            <Anchor component={Link} to={`/projects/${encodeURIComponent(row.project)}`} fw={600}>{row.project}</Anchor>
            <Badge variant="light" color={row.release_enabled ? 'green' : 'gray'}>
              {row.release_enabled ? t('releases.enabled') : t('releases.releaseOff')}
            </Badge>
          </Group>
          <ReleaseDetails row={row} release={row.release ?? EMPTY_RELEASE} />
        </Stack>
      ))}
      <PreviousReleases rows={rows} />
    </Stack>
  );
}

const EMPTY_RELEASE: Release = { version_scope: [], notes: '', approval: null };

function ReleaseDetails({ row, release }: { row: ReleaseRow; release: Release }) {
  const { t } = useTranslation();
  const repo = row.repo ?? '';
  const typeLabel = release.type && release.type in TYPE_LABEL ? t(TYPE_LABEL[release.type as keyof typeof TYPE_LABEL]) : t('releases.typeNone');
  const qualificationRun = release.qualification?.run_id;
  const coordinatorUrl = release.number ? githubUrl(`https://github.com/${repo}/issues/${release.number}`) : undefined;
  const runUrl = qualificationRun ? githubUrl(`https://github.com/${repo}/actions/runs/${qualificationRun}`) : undefined;
  return (
    <Stack gap="xs">
      <Text size="sm"><b>{typeLabel}</b>{' · '}{t('releases.phase')}: {String(release.phase ?? '')}</Text>
      <Text size="sm">{t('releases.decision', { decision: row.decision ?? '' })}</Text>
      {release.number ? (
        coordinatorUrl ? (
          <Anchor href={coordinatorUrl} target="_blank" rel="noopener noreferrer" size="sm">
            {t('releases.coordinator', { number: release.number })}
          </Anchor>
        ) : <Text size="sm">{t('releases.coordinator', { number: release.number })}</Text>
      ) : null}
      {release.tag ? <Text size="sm">{t('releases.tag')}: {String(release.tag)}</Text> : null}
      {release.candidate ? <Text size="sm">{t('releases.candidate')}: {String(release.candidate)}</Text> : null}
      {release.baseline ? <Text size="sm">{t('releases.baseline')}: {String(release.baseline)}</Text> : null}
      {runUrl ? (
        <Anchor href={runUrl} target="_blank" rel="noopener noreferrer" size="sm">{t('releases.qualification')}</Anchor>
      ) : null}
      {release.version_scope.length ? (
        <Text size="sm">{t('releases.versionScope')}: {release.version_scope.join(', ')}</Text>
      ) : null}
      <Text size="sm" fw={600}>{t('releases.notes')}</Text>
      {release.notes ? (
        <Text component="pre" size="sm" style={{ whiteSpace: 'pre-wrap', margin: 0 }}>{release.notes}</Text>
      ) : <Text size="sm" c="dimmed">{t('releases.noNotes')}</Text>}
      {release.approval ? (
        <Stack gap="xs" p="sm" style={{ background: 'var(--mantine-color-default-hover)', borderRadius: 6 }}>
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
      <Title order={3}>{t('releases.previous')}</Title>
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
        <Table verticalSpacing="xs">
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
                  <Table.Td><Text size="sm">{item.published_at ?? ''}</Text></Table.Td>
                  <Table.Td>
                    {item.draft ? <Badge variant="light" color="gray">{t('releases.draft')}</Badge> : null}{' '}
                    {item.prerelease ? <Badge variant="light" color="yellow">{t('releases.prerelease')}</Badge> : null}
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
