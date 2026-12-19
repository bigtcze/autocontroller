import { useEffect, useMemo, useState } from 'react';
import { Badge, Button, Checkbox, Code, Group, MultiSelect, Select, Stack, Table, Text, TextInput, Title } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { useLogs, useLogPages, useProjects, type LogQuery } from '../api/queries';
import { asDict, text } from '../api/readers';
import { EmptyState, ErrorState, LoadingState } from '../components/StateViews';
import { Notice } from '../components/Notice';

/** Follow-live interval: a modest poll for entries newer than the newest one shown. */
export const FOLLOW_MS = 4_000;
/** Client-side bound on the entries shown (newer entries and loaded older pages together). The newest are kept. */
export const BUFFER_MAX = 2_000;

/** A follow poll that reported `truncated` runs again after this delay, not after the full FOLLOW_MS (bounded, not a loop). */
export const FOLLOW_CATCHUP_MS = 250;

const SOURCES = ['controller', 'runtime', 'web', 'engram'] as const;
/** The accepted time form: `YYYY-MM-DD HH:MM` (local time), with an optional `:SS`. Parsed by Date, sent as epoch seconds. */
const TIME_TEXT = /^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?$/;

/**
 * Epoch seconds for a time typed in the filter, or null when it is not in the accepted form. The API takes absolute
 * epoch seconds (journalctl refuses a time with a cursor, so the server sends the bound itself).
 */
export function parseLogTime(value: string): number | null {
  const trimmed = value.trim();
  if (!TIME_TEXT.test(trimmed)) {
    return null;
  }
  const ms = Date.parse(trimmed.replace(' ', 'T'));
  return Number.isFinite(ms) ? Math.floor(ms / 1000) : null;
}

export type Entry = {
  cursor: string;
  time: number | null;
  source: string | null;
  level: string | null;
  message: string;
  truncated: boolean;
};

/** Rows of one API page as typed entries. A malformed row is dropped, never shown as data. */
export function toEntries(rows: unknown): Entry[] {
  if (!Array.isArray(rows)) {
    return [];
  }
  const out: Entry[] = [];
  for (const raw of rows) {
    const row = asDict(raw);
    const cursor = text(row?.cursor);
    if (!row || !cursor) {
      continue;
    }
    out.push({
      cursor,
      // The journal's realtime stamp is in microseconds.
      time: typeof row.time === 'number' && Number.isFinite(row.time) ? row.time : null,
      source: text(row.source),
      level: text(row.level),
      message: typeof row.message === 'string' ? row.message : '',
      truncated: row.truncated === true,
    });
  }
  return out;
}

/**
 * The entries to show: `fresh` (newest first) ahead of `older` (newest first), duplicates by cursor dropped (the first
 * occurrence wins), capped at BUFFER_MAX. Order is preserved; nothing is re-sorted by time.
 */
export function mergeEntries(fresh: Entry[], prev: Entry[], older: Entry[]): Entry[] {
  const seen = new Set<string>();
  const out: Entry[] = [];
  for (const entry of [...fresh, ...prev, ...older]) {
    if (!seen.has(entry.cursor)) {
      seen.add(entry.cursor);
      out.push(entry);
    }
  }
  return out.slice(0, BUFFER_MAX);
}

/** Filter fields as typed. `since`/`until` are the time text; an empty value means no bound. */
export type Filter = { sources: string[]; project: string | null; severity: string | null; since: string; until: string };

/**
 * The query the API takes, or null when a typed time is not in the accepted form (Apply then shows the hint). Empty
 * values are not sent; `since`/`until` are epoch seconds.
 */
export function buildQuery(filter: Filter): LogQuery | null {
  const query: LogQuery = {};
  // Every source selected is the same as no source filter. An empty selection never reaches here (Apply is disabled).
  if (filter.sources.length > 0 && filter.sources.length < SOURCES.length) {
    query.sources = filter.sources.join(',');
  }
  if (filter.project) {
    query.project = filter.project;
  }
  if (filter.severity) {
    query.severity = filter.severity;
  }
  if (filter.since.trim()) {
    const since = parseLogTime(filter.since);
    if (since === null) {
      return null;
    }
    query.since = since;
  }
  if (filter.until.trim()) {
    const until = parseLogTime(filter.until);
    if (until === null) {
      return null;
    }
    query.until = until;
  }
  return query;
}

/**
 * The unified log viewer, newest first.
 *  - Filters build the query; Apply runs it. Clear resets it.
 *  - "Load older" fetches the next page with the `older` cursor of the oldest shown page (infinite query).
 *  - "Follow live" polls with `after=<newest shown>` every FOLLOW_MS and prepends the new entries. The `after` query
 *    never carries `older`.
 *  - `available: false` shows the reason, not an error. Entries are plain text in a Code block.
 */
export function LogsPage() {
  const { t } = useTranslation();
  const projects = useProjects();
  const [sources, setSources] = useState<string[]>([...SOURCES]);
  const [project, setProject] = useState<string | null>(null);
  const [severity, setSeverity] = useState<string | null>(null);
  const [since, setSince] = useState('');
  const [until, setUntil] = useState('');
  const [invalid, setInvalid] = useState(false);
  const [applied, setApplied] = useState<LogQuery>({});
  const [follow, setFollow] = useState(false);
  const [newer, setNewer] = useState<Entry[]>([]);
  const [limitHit, setLimitHit] = useState(false);

  const pages = useLogPages(applied);
  const firstPage = pages.data?.pages[0];
  const unavailable = firstPage?.available === false;
  const reason = firstPage ? text(firstPage.reason) : null;
  const loaded = useMemo(
    () => (pages.data?.pages ?? []).filter((page) => page.available !== false).flatMap((page) => toEntries(page.items)),
    [pages.data],
  );

  // The follow cursor: the response's `newest` (the newest row the walk examined, which moves even when no entry
  // matched). Until a follow response exists, the newest entry shown is the start.
  const [followCursor, setFollowCursor] = useState<string | null>(null);
  const [followTruncated, setFollowTruncated] = useState(false);
  const startCursor = followCursor ?? newer[0]?.cursor ?? loaded[0]?.cursor ?? null;
  const follower = useLogs(
    { ...applied, after: startCursor ?? undefined },
    {
      enabled: follow && startCursor !== null,
      // A follow response that says more may exist polls again soon (bounded: one catch-up delay, not a loop).
      refetchInterval: follow && startCursor !== null ? (followTruncated ? FOLLOW_CATCHUP_MS : FOLLOW_MS) : false,
    },
  );

  // Once per follow poll result: prepend the entries it returned (order kept, duplicates by cursor dropped, capped at
  // BUFFER_MAX) and move the follow cursor to the response's `newest`, even when it returned no entries.
  useEffect(() => {
    if (!follow || follower.data?.available === false) {
      return;
    }
    const fetched = toEntries(follower.data?.items);
    const next = text(follower.data?.newest);
    if (next) {
      setFollowCursor(next);
    }
    setFollowTruncated(follower.data?.truncated === true);
    if (fetched.length > 0) {
      setNewer((prev) => mergeEntries(fetched, prev, loaded));
    }
    // Runs once per follow poll result; `loaded` is read at that moment.
  }, [follower.dataUpdatedAt]);

  const shown = useMemo(() => mergeEntries(newer, [], loaded), [newer, loaded]);

  // The list is capped: when the cap cuts entries, or Load older would go past it, the page says so.
  useEffect(() => {
    if (shown.length >= BUFFER_MAX) {
      setLimitHit(true);
    }
  }, [shown.length]);

  const apply = () => {
    const query = buildQuery({ sources, project, severity, since, until });
    if (sources.length === 0 || query === null) {
      setInvalid(sources.length > 0);
      return;
    }
    setInvalid(false);
    setNewer([]);
    setFollowCursor(null);
    setFollowTruncated(false);
    setLimitHit(false);
    setApplied(query);
  };

  const reset = () => {
    setSources([...SOURCES]);
    setProject(null);
    setSeverity(null);
    setSince('');
    setUntil('');
    setInvalid(false);
    setNewer([]);
    setFollowCursor(null);
    setFollowTruncated(false);
    setLimitHit(false);
    setApplied({});
  };

  const hasOlder = pages.hasNextPage === true;
  const loadOlderBlocked = hasOlder && shown.length >= BUFFER_MAX;

  return (
    <Stack gap="lg">
      <Stack gap={4}>
        <Title order={2}>{t('logs.title')}</Title>
        <Text size="sm" c="dimmed">{t('logs.intro')}</Text>
      </Stack>

      <Stack gap="sm">
        <Group align="flex-end" wrap="wrap">
          <MultiSelect aria-label={t('logs.sources')} label={t('logs.sources')} w={260} value={sources}
            data={[
              { value: 'controller', label: t('logs.sourceController') },
              { value: 'runtime', label: t('logs.sourceRuntime') },
              { value: 'web', label: t('logs.sourceWeb') },
              { value: 'engram', label: t('logs.sourceEngram') },
            ]}
            onChange={setSources} />
          <Select aria-label={t('logs.project')} label={t('logs.project')} clearable w={220}
            placeholder={t('logs.allProjects')} value={project}
            data={(projects.data?.projects ?? []).map((entry) => ({ value: entry.name, label: entry.name }))}
            onChange={setProject} />
          <Select aria-label={t('logs.severity')} label={t('logs.severity')} clearable w={200}
            placeholder={t('logs.severityAll')} value={severity}
            data={[
              { value: 'err', label: t('logs.severityErr') },
              { value: 'warning', label: t('logs.severityWarning') },
              { value: 'info', label: t('logs.severityInfo') },
            ]}
            onChange={setSeverity} />
          <TextInput aria-label={t('logs.since')} label={t('logs.since')} placeholder={t('logs.sincePlaceholder')}
            value={since} onChange={(event) => setSince(event.currentTarget.value)} w={200} />
          <TextInput aria-label={t('logs.until')} label={t('logs.until')} placeholder={t('logs.untilPlaceholder')}
            value={until} onChange={(event) => setUntil(event.currentTarget.value)} w={200} />
          <Button variant="default" onClick={apply} disabled={sources.length === 0}>{t('logs.apply')}</Button>
          <Button variant="subtle" onClick={reset}>{t('logs.clear')}</Button>
        </Group>
        <Text size="xs" c="dimmed">{t('logs.timeHint')}</Text>
        {sources.length === 0 ? <Notice tone="warn">{t('logs.noSources')}</Notice> : null}
        {invalid ? <Notice tone="error">{t('logs.invalidSince')}</Notice> : null}
        <Group gap="xs">
          <Checkbox label={t('logs.follow')} checked={follow} onChange={(event) => setFollow(event.currentTarget.checked)} />
          {follow ? <Text size="xs" c="dimmed">{t('logs.followHint')}</Text> : null}
          {newer.length > 0 ? <Badge variant="light">{t('logs.newEntries', { count: newer.length })}</Badge> : null}
        </Group>
        {follower.isError && follow ? <Notice tone="warn">{t('logs.followFailed')}</Notice> : null}
      </Stack>

      {pages.isPending ? <LoadingState /> : null}
      {pages.isError ? <ErrorState error={pages.error} onRetry={() => void pages.refetch()} /> : null}
      {unavailable ? (
        <Notice tone="warn">{t('logs.unavailable', { reason: reason ?? t('troubleshooting.unknownValue') })}</Notice>
      ) : null}

      {pages.data && !unavailable && shown.length === 0 ? <EmptyState message={t('logs.empty')} /> : null}
      {shown.length > 0 ? (
        <Table.ScrollContainer minWidth={760}>
          <Table verticalSpacing="xs">
            <Table.Thead>
              <Table.Tr>
                <Table.Th>{t('logs.colTime')}</Table.Th>
                <Table.Th>{t('logs.colSource')}</Table.Th>
                <Table.Th>{t('logs.colLevel')}</Table.Th>
                <Table.Th>{t('logs.colMessage')}</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {shown.map((entry) => (
                <Table.Tr key={entry.cursor}>
                  <Table.Td>
                    <Text size="xs" ff="monospace">
                      {entry.time !== null ? new Date(entry.time / 1000).toLocaleString() : t('logs.noTime')}
                    </Text>
                  </Table.Td>
                  <Table.Td><Text size="xs">{entry.source ?? ''}</Text></Table.Td>
                  <Table.Td><Text size="xs">{entry.level ?? t('logs.noLevel')}</Text></Table.Td>
                  <Table.Td>
                    <Code block style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{entry.message}</Code>
                    {entry.truncated ? <Text size="xs" c="orange">{t('logs.truncated')}</Text> : null}
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      ) : null}

      {hasOlder ? (
        <Group>
          <Button size="xs" variant="default" loading={pages.isFetchingNextPage} disabled={loadOlderBlocked}
            onClick={() => void pages.fetchNextPage()}>
            {t('logs.loadOlder')}
          </Button>
        </Group>
      ) : null}
      {limitHit ? <Notice tone="info">{t('logs.bufferFull', { count: BUFFER_MAX })}</Notice> : null}
    </Stack>
  );
}
