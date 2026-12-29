import { useState } from 'react';
import { Anchor, Badge, Button, Group, Select, Stack, Table, Text, Title } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';
import { ApiError, type SessionView } from '../api/client';
import { sessionFacts, sessionTokens } from '../api/sessionView';
import { formatTime, stateLabel } from './sessionFormat';
import type { TFunction } from 'i18next';
import { useProjects, useSessionList } from '../api/queries';
import { useSessionLive } from '../api/sessionLive';
import { githubUrl } from '../api/githubUrl';
import { EmptyState, ErrorState, LoadingState } from '../components/StateViews';
import { Notice } from '../components/Notice';


/** A value the runtime reported, or the translated "not reported" text. Never an invented value. */
function reported(value: string | number | null | undefined, t: TFunction): string {
  return value === null || value === undefined || value === '' ? t('sessions.notReported') : String(value);
}

/**
 * Sessions list: the configured projects' sessions with association, role, model and outcome. Tokens and cost show only
 * when reported. The live stream refreshes rows; a paused stream says so. A 503 runtime error is not an empty list.
 */
export function SessionsPage() {
  const { t } = useTranslation();
  const projects = useProjects();
  const [project, setProject] = useState<string | null>(null);
  const live = useSessionLive();
  const list = useSessionList(project);

  const pages = list.data?.pages ?? [];
  const items = pages.flatMap((page) => page.items);
  const runtimeDown = list.error instanceof ApiError
    && (list.error.code === 'runtime_unavailable' || list.error.code === 'runtime_not_ready');

  return (
    <Stack gap="lg">
      <Group justify="space-between" align="flex-end">
        <Stack gap={4}>
          <Title order={2}>{t('sessions.title')}</Title>
          <Text size="sm" c="dimmed">{t('sessions.intro')}</Text>
        </Stack>
        <Badge color={live === 'live' ? 'green' : live === 'paused' ? 'orange' : 'gray'} variant="light">
          {live === 'live' ? t('sessions.live') : live === 'paused' ? t('sessions.pausedBadge') : t('status.loading')}
        </Badge>
      </Group>

      {live === 'paused' ? <Notice tone="warn">{t('sessions.paused')}</Notice> : null}

      <Select aria-label={t('sessions.filterProject')} label={t('sessions.filterProject')} clearable
        placeholder={t('sessions.allProjects')} w={260} value={project}
        data={(projects.data?.projects ?? []).map((entry) => ({ value: entry.name, label: entry.name }))}
        onChange={(value) => setProject(value)} />

      {list.isPending ? <LoadingState /> : null}
      {runtimeDown ? <Notice tone="error">{t('sessions.runtimeDown')}</Notice> : null}
      {list.isError && !runtimeDown ? <ErrorState error={list.error} onRetry={() => void list.refetch()} /> : null}

      {list.data && items.length === 0 ? <EmptyState message={t('sessions.empty')} /> : null}
      {items.length > 0 ? (
        <Table.ScrollContainer minWidth={900}>
          <Table verticalSpacing="xs" highlightOnHover>
            <Table.Thead>
              <Table.Tr>
                <Table.Th>{t('sessions.colSession')}</Table.Th>
                <Table.Th>{t('sessions.colRole')}</Table.Th>
                <Table.Th>{t('sessions.colModel')}</Table.Th>
                <Table.Th>{t('sessions.colOutcome')}</Table.Th>
                <Table.Th>{t('sessions.colTiming')}</Table.Th>
                <Table.Th>{t('sessions.colUsage')}</Table.Th>
                <Table.Th>{t('sessions.colAssociation')}</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {items.map((session) => (
                <SessionRow key={session.id ?? session.title ?? ''} session={session} t={t}
                  repo={repoFor(projects.data?.projects ?? [], session.project)} />
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      ) : null}

      {list.hasNextPage ? (
        <Group>
          <Button size="xs" variant="default" loading={list.isFetchingNextPage}
            onClick={() => void list.fetchNextPage()}>{t('sessions.loadMore')}</Button>
        </Group>
      ) : null}
    </Stack>
  );
}

/** The repository of a configured project, or null. Used only to build a GitHub link through githubUrl. */
function repoFor(projects: { name: string; repo?: string | null }[], name: string): string | null {
  const match = projects.find((entry) => entry.name === name);
  return typeof match?.repo === 'string' && /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(match.repo) ? match.repo : null;
}

function SessionRow({ session, t, repo }: { session: SessionView; t: TFunction; repo: string | null }) {
  const facts = sessionFacts(session);
  const tokens = sessionTokens(session);
  const model = facts.modelId === null ? null
    : facts.modelVariant === null ? facts.modelId
    : t('sessions.modelVariant', { model: facts.modelId, variant: facts.modelVariant });
  const timing = formatTime(facts.created);
  const busySince = formatTime(facts.busy);
  const outcome = stateLabel(session, t);
  const usage = tokens
    ? t('sessions.tokens', {
      input: reported(tokens.input, t), output: reported(tokens.output, t),
      reasoning: reported(tokens.reasoning, t), read: reported(tokens.cacheRead, t),
      write: reported(tokens.cacheWrite, t),
    })
    : t('sessions.notReported');
  const cost = typeof session.cost === 'number' ? t('sessions.cost', { cost: session.cost }) : t('sessions.notReported');
  return (
    <Table.Tr>
      <Table.Td>
        {session.id ? (
          <Anchor component={Link} to={`/sessions/${encodeURIComponent(session.id)}`} size="sm">
            {session.title ?? session.id}
          </Anchor>
        ) : <Text size="sm">{t('sessions.notReported')}</Text>}
        <Text size="xs" c="dimmed">{session.project}</Text>
      </Table.Td>
      <Table.Td><Text size="sm">{reported(session.role, t)}</Text></Table.Td>
      <Table.Td><Text size="sm" ff="monospace">{model ?? t('sessions.notReported')}</Text></Table.Td>
      <Table.Td>
        <Group gap="xs">
          {outcome.active ? <Badge color="blue" variant="light">{outcome.text}</Badge> : <Text size="sm">{outcome.text}</Text>}
        </Group>
      </Table.Td>
      <Table.Td>
        <Text size="sm">{timing ? t('sessions.created', { time: timing }) : t('sessions.notReported')}</Text>
        {busySince ? <Text size="xs" c="dimmed">{t('sessions.busySince', { time: busySince })}</Text> : null}
      </Table.Td>
      <Table.Td>
        <Text size="sm">{usage}</Text>
        <Text size="sm">{cost}</Text>
      </Table.Td>
      <Table.Td>
        {session.ticket !== null && session.ticket !== undefined ? (
          <IssueLink number={session.ticket} repo={repo} label={t('sessions.ticket', { number: session.ticket })} />
        ) : <Text size="sm">{t('sessions.noAssociation')}</Text>}
      </Table.Td>
    </Table.Tr>
  );
}

/**
 * A ticket number as a GitHub link. The URL is built from the configured repository and checked by githubUrl, so a
 * link appears only for an https github.com address; otherwise the number is plain text.
 */
function IssueLink({ number, repo, label }: { number: number; repo: string | null; label: string }) {
  const href = repo ? githubUrl(`https://github.com/${repo}/issues/${number}`) : undefined;
  return href ? (
    <Anchor href={href} target="_blank" rel="noopener noreferrer" size="sm">{label}</Anchor>
  ) : <Text size="sm">{label}</Text>;
}
