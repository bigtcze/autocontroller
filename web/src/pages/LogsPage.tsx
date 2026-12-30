import { memo, useEffect, useMemo, useRef, useState } from 'react';
import { Button, Checkbox, Code, Group, MultiSelect, Select, Stack, Table, Text, TextInput } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { useLogFollow, useLogPages, useProjects, type LogQuery } from '../api/queries';
import { asDict, text } from '../api/readers';
import type { LogsResponse } from '../api/client';
import { EmptyState, ErrorState, LoadingState } from '../components/StateViews';
import { Notice } from '../components/Notice';
import { PageHeader } from '../components/PageLayout';
import { StatusLabel } from '../components/StatusBadge';

/** Follow-live interval: a modest poll for entries newer than the newest one shown. */
export const FOLLOW_MS = 4_000;
/** Client-side bound on the entries shown (newer entries and loaded older pages together). The newest are kept. */
export const BUFFER_MAX = 2_000;

/** A follow poll that reported `truncated` runs again after this delay, not after the full FOLLOW_MS (bounded, not a loop). */
export const FOLLOW_CATCHUP_MS = 250;

const SOURCES = ['controller', 'runtime', 'web', 'engram'] as const;
/** The accepted time form: `YYYY-MM-DD HH:MM` (local time), with an optional `:SS`. Parsed by Date, sent as epoch seconds. */
const TIME_TEXT = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?$/;

/**
 * Epoch seconds for a time typed in the filter, or null when it is not in the accepted form. The API takes absolute
 * epoch seconds (journalctl refuses a time with a cursor, so the server sends the bound itself).
 */
export function parseLogTime(value: string): number | null {
  const trimmed = value.trim();
  const match = TIME_TEXT.exec(trimmed);
  if (!match) {
    return null;
  }
  const [, year, month, day, hour, minute, second = '0'] = match;
  const date = new Date(Number(year), Number(month) - 1, Number(day), Number(hour), Number(minute), Number(second));
  // Date rolls an impossible value over (2026-02-31 becomes March 3, 24:00 the next day): reject unless the parts read back.
  const readBack = [date.getFullYear(), date.getMonth() + 1, date.getDate(), date.getHours(), date.getMinutes(),
    date.getSeconds()];
  const typed = [year, month, day, hour, minute, second].map(Number);
  if (readBack.some((part, index) => part !== typed[index])) {
    return null;
  }
  return Math.floor(date.getTime() / 1000);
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
 * occurrence wins), capped at `limit` (BUFFER_MAX unless a test injects a smaller cap). Order is preserved; nothing is
 * re-sorted by time.
 */
export function mergeEntries(fresh: Entry[], prev: Entry[], older: Entry[], limit = BUFFER_MAX): Entry[] {
  const seen = new Set<string>();
  const out: Entry[] = [];
  for (const entry of [...fresh, ...prev, ...older]) {
    if (!seen.has(entry.cursor)) {
      seen.add(entry.cursor);
      out.push(entry);
    }
  }
  return out.slice(0, limit);
}

/** A stable identity for a query: two objects with the same fields are the same filter. */
export function filterKey(query: LogQuery): string {
  return JSON.stringify(query);
}

/** The newest row the first page examined (set even when no row matched), or null. */
function firstNewest(page: LogsResponse | undefined): string | null {
  return page?.available === false ? null : text(page?.newest);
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
 * The rows of the log table. Memoized: a filter keystroke or a limit change re-renders the page, not every row.
 */
const LogTable = memo(function LogTable({ entries }: { entries: Entry[] }) {
  const { t } = useTranslation();
  return (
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
          {entries.map((entry) => (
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
  );
});

/**
 * The unified log viewer, newest first.
 *  - Filters build the query; Apply runs it. Clear resets it.
 *  - "Load older" fetches the next page with the `older` cursor of the oldest shown page (infinite query).
 *  - "Follow live" polls with `after=<follow cursor>` every FOLLOW_MS (250 ms while truncated) and prepends the new
 *    entries. The cursor moves with each response's `newest` and is held in a ref, so the poll key stays stable.
 *    The `after` query never carries `older`.
 *  - `available: false` shows the reason, not an error. Entries are plain text in a Code block.
 *  - `bufferMax` is the cap on shown entries; the route uses the default, tests inject a small one.
 */
export function LogsPage({ bufferMax = BUFFER_MAX }: { bufferMax?: number }) {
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

  // The follow cursor lives in a ref, not in the query key: a new cursor must not start a fetch. It starts at the
  // newest entry shown and moves to each follow response's `newest` (the newest row the walk examined, which moves
  // even when no entry matched). Apply and Clear reset it.
  const followCursor = useRef<string | null>(null);
  // The filter the page shows. A follow response for another filter (a request still in flight from before Apply)
  // is ignored: it must not move the cursor or add rows.
  const appliedRef = useRef<LogQuery>(applied);
  // Whether the last follow response was truncated: it sets the pace (a short catch-up delay). A state value, so a
  // change re-renders the page and the new pace takes effect.
  const [catchUp, setCatchUp] = useState(false);
  const latestLoaded = useRef<Entry[]>([]);
  latestLoaded.current = loaded;
  const latestShown = useRef<Entry[]>([]);
  latestShown.current = newer.length > 0 ? newer : loaded;
  // Follow starts from the follow cursor, else the newest entry shown, else the first page's `newest` (the examined
  // position, so a filter with no matches yet still follows). With none of these a cursorless poll would be a full walk,
  // so Follow waits.
  const followStart = followCursor.current ?? latestShown.current[0]?.cursor ?? firstNewest(firstPage) ?? null;
  const follower = useLogFollow(applied, {
    enabled: follow && followStart !== null,
    // A truncated response means more rows may exist: poll again after the short catch-up delay, not the full interval.
    pace: catchUp ? FOLLOW_CATCHUP_MS : FOLLOW_MS,
    // Until a follow response has set the cursor, the start is the newest entry shown, else the first page's `newest`.
    cursor: () => followCursor.current ?? latestShown.current[0]?.cursor ?? firstNewest(firstPage) ?? undefined,
    onData: (data, filter) => {
      if (filterKey(filter) !== filterKey(appliedRef.current) || data.available === false) {
        return;
      }
      const next = text(data.newest);
      if (next) {
        followCursor.current = next;
      }
      setCatchUp(data.truncated === true);
      const fetched = toEntries(data.items);
      if (fetched.length > 0) {
        setNewer((prev) => mergeEntries(fetched, prev, latestLoaded.current, bufferMax));
      }
    },
  });

  const shown = useMemo(() => mergeEntries(newer, [], loaded, bufferMax), [newer, loaded, bufferMax]);

  // The list is capped: when the cap cuts entries, or Load older would go past it, the page says so.
  useEffect(() => {
    if (shown.length >= bufferMax) {
      setLimitHit(true);
    }
  }, [shown.length, bufferMax]);

  const apply = () => {
    const query = buildQuery({ sources, project, severity, since, until });
    if (sources.length === 0 || query === null) {
      setInvalid(sources.length > 0);
      return;
    }
    setInvalid(false);
    setNewer([]);
    followCursor.current = null;
    setCatchUp(false);
    setLimitHit(false);
    appliedRef.current = query;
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
    followCursor.current = null;
    setCatchUp(false);
    setLimitHit(false);
    const cleared: LogQuery = {};
    appliedRef.current = cleared;
    setApplied(cleared);
  };

  const hasOlder = pages.hasNextPage === true;
  const loadOlderBlocked = hasOlder && shown.length >= bufferMax;

  return (
    <Stack gap="lg">
      <PageHeader title={t('logs.title')} description={t('logs.intro')} />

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
          <Checkbox
            label={t('logs.follow')}
            checked={follow}
            onChange={(event) => {
              setFollow(event.currentTarget.checked);
              if (!event.currentTarget.checked) {
                setCatchUp(false);
              }
            }}
          />
          {follow ? <Text size="xs" c="dimmed">{t('logs.followHint')}</Text> : null}
          {newer.length > 0 ? <StatusLabel tone="active">{t('logs.newEntries', { count: newer.length })}</StatusLabel> : null}
        </Group>
        {follower.isError && follow ? <Notice tone="warn">{t('logs.followFailed')}</Notice> : null}
      </Stack>

      {pages.isPending ? <LoadingState /> : null}
      {pages.isError ? <ErrorState error={pages.error} onRetry={() => void pages.refetch()} /> : null}
      {unavailable ? (
        <Notice tone="warn">{t('logs.unavailable', { reason: reason ?? t('troubleshooting.unknownValue') })}</Notice>
      ) : null}

      {pages.data && !unavailable && shown.length === 0 ? <EmptyState message={t('logs.empty')} /> : null}
      {shown.length > 0 ? <LogTable entries={shown} /> : null}

      {hasOlder ? (
        <Group>
          <Button size="xs" variant="default" loading={pages.isFetchingNextPage} disabled={loadOlderBlocked}
            onClick={() => void pages.fetchNextPage()}>
            {t('logs.loadOlder')}
          </Button>
        </Group>
      ) : null}
      {limitHit ? <Notice tone="info">{t('logs.bufferFull', { count: bufferMax })}</Notice> : null}
    </Stack>
  );
}
