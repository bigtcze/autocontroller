import { useState, type ReactNode } from 'react';
import { Anchor, Button, Drawer, Group, Stack, Text } from '@mantine/core';
import type { Dict } from '../api/readers';
import { useTranslation } from 'react-i18next';
import { Link, useParams } from 'react-router';
import { ApiError, type SessionView } from '../api/client';
import { useSessionDetail, useSessionDiff } from '../api/queries';
import { EmptyState, ErrorState, LoadingState } from '../components/StateViews';
import { Notice } from '../components/Notice';
import { useSessionLive, type LiveState } from '../api/sessionLive';
import { useTranscript, useTranscriptStore } from '../api/transcript';
import type { TFunction } from 'i18next';
import { sessionFacts, sessionState, sessionTokens } from '../api/sessionView';
import { sessionStatus } from './sessionFormat';
import { Fact, Facts, LongValue, Section } from '../components/PageLayout';
import { StatusBadge } from '../components/StatusBadge';
import { ConversationView } from './conversation/ConversationView';
import { headerTitle } from './conversation/header';
import { githubUrl } from '../api/githubUrl';
import { useProjects } from '../api/queries';
import classes from '../theme/conversation.module.css';
import { relativePath } from './conversation/context';

/**
 * One session: a compact header (back, parent, title, status, role and model), the conversation directly below it, and
 * the changes and the child tree opened from the header. The detail and the transcript refresh on the session's live
 * notices; the transcript store holds the messages and reads older pages on demand.
 */
/** One session page. Keyed by the session id, so a child session opens fresh (no open drawer, no stale state). */
export function SessionDetailPage() {
  const { id = '' } = useParams();
  return <SessionPage key={id} />;
}

function SessionPage() {
  const { t } = useTranslation();
  const { id = '' } = useParams();
  const [drawer, setDrawer] = useState<'changes' | 'tree' | null>(null);
  const store = useTranscriptStore(id);
  const transcript = useTranscript(store);
  const live = useSessionLive({
    onSessionNotice: (sessionID) => {
      if (sessionID === id) {
        store.refresh();
      }
    },
    onResync: () => store.refresh(),
  });
  const detail = useSessionDetail(id);
  const projects = useProjects();

  if (detail.isPending) {
    return <LoadingState />;
  }
  if (detail.error instanceof ApiError && detail.error.status === 404) {
    return <Notice tone="error">{t('sessions.notFound')}</Notice>;
  }
  // A failed refresh with detail already on screen keeps the view mounted (open rows and drawers stay) and shows a notice.
  // The full-page error is only for a read that has no data to show.
  if (detail.isError && detail.data === undefined) {
    return <ErrorState error={detail.error} onRetry={() => detail.refetch()} />;
  }
  const data = detail.data;
  if (data === undefined) {
    return <LoadingState />;
  }
  const session = data.session;
  const roots = data.children;
  const repo = repoFor(projects.data?.projects ?? [], session.project ?? '');
  return (
    <Stack gap="sm" className={classes.root} style={{ height: 'calc(100dvh - 84px - 32px)', minHeight: 420 }}>
      <Header session={session} t={t} live={live} association={data.association} ticket={data.ticket}
        prNumber={data.pr_number} repo={repo} drawers={<DrawerButtons id={id} children={roots}
          childrenTruncated={data.children_truncated} setOpen={setDrawer} t={t} />} />
      {live === 'paused' ? <Notice tone="warn">{t('sessions.pausedDetail')}</Notice> : null}
      {detail.isError ? <Notice tone="warn">{t('sessions.refreshFailed')}</Notice> : null}
      {session.title_truncated ? <Notice tone="warn">{t('sessions.titleTruncated')}</Notice> : null}
      <ChangesAndTree key={id} id={id} session={session} children={roots} childrenTruncated={data.children_truncated}
        open={drawer} setOpen={setDrawer} t={t} />
      {transcript.loading && transcript.items.length === 0 ? <LoadingState /> : null}
      {transcript.error && transcript.items.length === 0 ? <ErrorState error={transcript.error} onRetry={() => store.refresh()} /> : null}
      {transcript.items.length === 0 && !transcript.loading && !transcript.error ? (
        <EmptyState message={t('sessions.noMessages')} />
      ) : null}
      {transcript.items.length > 0 || transcript.loading ? (
        <ConversationView key={id} snapshot={transcript} onLoadEarlier={() => void store.loadOlder()}
          directory={session.directory ?? null} active={sessionState(session) === 'active'} t={t} />
      ) : null}
    </Stack>
  );
}

/** The controller's link state as a readable label (the API value is an enum: controller, other or unknown). */
function associationLabel(association: string, t: TFunction): string {
  if (association === 'controller') return t('sessions.associationController');
  if (association === 'other') return t('sessions.associationOther');
  return t('sessions.associationUnknown');
}

/** The header's Changes and Session tree controls: shown only when there is something to open. */
function DrawerButtons({ id, children, childrenTruncated, setOpen, t }: {
  id: string; children: SessionView[]; childrenTruncated: boolean; setOpen: (value: 'changes' | 'tree' | null) => void; t: TFunction;
}) {
  const files = useSessionDiff(id).data?.files ?? [];
  // A listing that failed (or was cut) with no child rows has no tree to open: the notice is shown here, on the page.
  const listingHidden = children.length === 0 && childrenTruncated;
  return (
    <Stack gap={4}>
      <Group gap="xs">
        {files.length > 0 ? <Button size="compact-xs" variant="default" onClick={() => setOpen('changes')}>{t('sessions.changes', { count: files.length })}</Button> : null}
        {children.length > 0 ? <Button size="compact-xs" variant="default" onClick={() => setOpen('tree')}>{t('sessions.hierarchy')}</Button> : null}
      </Group>
      {listingHidden ? <Notice tone="warn">{t('sessions.childrenTruncated')}</Notice> : null}
    </Stack>
  );
}

function Header({ session, t, live, association, ticket, prNumber, repo, drawers }: {
  session: SessionView; t: TFunction; live: LiveState; association: string; ticket: number | null | undefined;
  prNumber: number | null | undefined; repo: string | null; drawers: ReactNode;
}) {
  const facts = sessionFacts(session);
  const finished = sessionStatus(session) !== 'active';
  return (
    <Stack gap={4} pb="xs" style={{ borderBottom: '1px solid var(--ac-divider)' }}>
      <Group gap="xs" wrap="wrap">
        <Anchor component={Link} to="/sessions" size="sm">{t('sessions.backToList')}</Anchor>
        {session.parent_id ? <Anchor component={Link} to={`/sessions/${encodeURIComponent(session.parent_id)}`} size="sm">{t('sessions.parent')}</Anchor> : null}
      </Group>
      <Group justify="space-between" gap="sm" wrap="nowrap" align="flex-start">
        <Text fw={600} size="md" style={{ overflowWrap: 'anywhere' }}>{headerTitle(session, t)}</Text>
        <Group gap="xs" wrap="nowrap">
          <StatusBadge kind="session" value={sessionStatus(session)} />
          <LiveBadge live={live} finished={finished} t={t} />
        </Group>
      </Group>
      <Group gap="xs" wrap="wrap">
        {ticket !== null && ticket !== undefined ? (
          repo ? <Anchor href={githubUrl(`https://github.com/${repo}/issues/${ticket}`)} target="_blank" rel="noopener noreferrer" size="sm">{t('sessions.ticket', { number: ticket })}</Anchor>
            : <Text size="sm">{t('sessions.ticket', { number: ticket })}</Text>
        ) : null}
        {prNumber !== null && prNumber !== undefined ? <Text size="sm">{t('sessions.pr', { number: prNumber })}</Text> : null}
        {ticket === null || ticket === undefined ? <Text size="sm" c="dimmed">{associationLabel(association, t)}</Text> : null}
        {drawers}
      </Group>
      {session.role || facts.modelId ? (
        <Group gap="xs" wrap="wrap">
          {session.role ? <Text size="xs" c="dimmed">{session.role}</Text> : null}
          {facts.modelId ? <Text size="xs" c="dimmed" ff="monospace">{facts.modelId}</Text> : null}
        </Group>
      ) : null}
      <Details session={session} t={t} association={association} ticket={ticket} prNumber={prNumber} repo={repo} />
    </Stack>
  );
}

/** The repository of a configured project, or null (the same rule as the list: a plain owner/name only). */
function repoFor(projects: { name: string; repo?: string | null }[], name: string): string | null {
  const match = projects.find((entry) => entry.name === name);
  return typeof match?.repo === 'string' && /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(match.repo) ? match.repo : null;
}

function LiveBadge({ live, finished, t }: { live: LiveState; finished: boolean; t: TFunction }) {
  if (live === 'paused') {
    return <Text size="xs" c="orange">{t('sessions.streamDisconnected')}</Text>;
  }
  if (finished) {
    return <Text size="xs" c="dimmed">{t('sessions.streamFinished')}</Text>;
  }
  return <Text size="xs" c={live === 'live' ? 'green' : 'dimmed'}>{live === 'live' ? t('sessions.streamLive') : t('status.loading')}</Text>;
}

/** The reported token counts of a session, or "not reported" (the same wording as the list). */
function usage(session: SessionView, t: TFunction): string {
  const tokens = sessionTokens(session);
  if (!tokens) {
    return t('sessions.notReported');
  }
  const value = (n: number | null) => (n === null ? t('sessions.notReported') : String(n));
  return t('sessions.tokens', {
    input: value(tokens.input), output: value(tokens.output), reasoning: value(tokens.reasoning),
    read: value(tokens.cacheRead), write: value(tokens.cacheWrite),
  });
}

/** Raw guard title, ids, directory and the tokens and cost: kept accessible, not on the first screen. */
function Details({ session, t, association, ticket, prNumber, repo }: {
  session: SessionView; t: TFunction; association: string; ticket: number | null | undefined;
  prNumber: number | null | undefined; repo: string | null;
}) {
  const facts = sessionFacts(session);
  const ticketHref = repo && ticket !== null && ticket !== undefined
    ? githubUrl(`https://github.com/${repo}/issues/${ticket}`) : undefined;
  return (
    <details>
      <summary><Text component="span" size="xs" c="dimmed">{t('sessions.details')}</Text></summary>
      <Facts>
        <Fact label={t('sessions.colAssociation')}>
          <Text size="sm">{associationLabel(association, t)}</Text>
          {ticket !== null && ticket !== undefined ? (
            ticketHref ? <Anchor href={ticketHref} target="_blank" rel="noopener noreferrer" size="sm">{t('sessions.ticket', { number: ticket })}</Anchor>
              : <Text size="sm">{t('sessions.ticket', { number: ticket })}</Text>
          ) : null}
          {prNumber !== null && prNumber !== undefined ? <Text size="sm">{t('sessions.pr', { number: prNumber })}</Text> : null}
        </Fact>
        <Fact label={t('sessions.colStatus')}><StatusBadge kind="session" value={sessionStatus(session)} /></Fact>
        <Fact label={t('sessions.colModel')}>
          <Text size="sm" ff="monospace">{facts.modelId ?? t('sessions.notReported')}</Text>
          {facts.modelVariant ? <Text size="xs" c="dimmed">{t('sessions.variant', { value: facts.modelVariant })}</Text> : null}
        </Fact>
        {session.parent_id ? (
          <Fact label={t('sessions.parent')}>
            <Text component="div" size="sm" ff="monospace" maw="16rem"><LongValue>{session.parent_id}</LongValue></Text>
          </Fact>
        ) : null}
        {session.title ? (
          <Fact label={t('sessions.detailsTitle')}><Text size="xs" ff="monospace"><LongValue>{session.title}</LongValue></Text></Fact>
        ) : null}
        {session.id ? (
          <Fact label={t('sessions.detailsRaw')}><Text size="xs" ff="monospace"><LongValue>{session.id}</LongValue></Text></Fact>
        ) : null}
        <Fact label={t('sessions.tokensLabel')}>
          <Text size="xs">{usage(session, t)}</Text>
        </Fact>
        <Fact label={t('sessions.costLabel')}>
          <Text size="xs">{typeof session.cost === 'number' ? t('sessions.cost', { cost: session.cost }) : t('sessions.notReported')}</Text>
        </Fact>
        {session.directory ? (
          <Fact label={t('sessions.directory')}><Text size="xs" ff="monospace"><LongValue>{session.directory}</LongValue></Text></Fact>
        ) : null}
      </Facts>
    </details>
  );
}

/** The changed files (in a drawer) and the child tree (in a drawer): both open from the header, not below it. */
function ChangesAndTree({ id, session, children, childrenTruncated, open, setOpen, t }: {
  id: string; session: SessionView; children: SessionView[]; childrenTruncated: boolean;
  open: 'changes' | 'tree' | null; setOpen: (value: 'changes' | 'tree' | null) => void; t: TFunction;
}) {
  const diff = useSessionDiff(id);
  const files = diff.data?.files ?? [];
  return (
    <>
      <Drawer opened={open === 'changes'} onClose={() => setOpen(null)} position="right" size="lg" title={t('sessions.changesTitle')}>
        <ChangedFiles files={files as Dict[]} truncated={diff.data?.truncated ?? false} directory={session.directory ?? null} t={t} />
      </Drawer>
      <Drawer opened={open === 'tree'} onClose={() => setOpen(null)} position="right" size="md" title={t('sessions.hierarchy')}>
        <Section title={t('sessions.hierarchy')}>
          <Stack gap="xs">
            <TreeList nodes={buildTree(session.id ?? '', children)} t={t} />
            {childrenTruncated ? <Notice tone="warn">{t('sessions.childrenTruncated')}</Notice> : null}
          </Stack>
        </Section>
      </Drawer>
    </>
  );
}

/** Changed files: each row opens its patch (coloured +/- lines, first lines then "Show all"). */
function ChangedFiles({ files, truncated, directory, t }: {
  files: Dict[]; truncated: boolean; directory: string | null; t: TFunction;
}) {
  const [open, setOpen] = useState<string | null>(null);
  return (
    <Stack gap="sm">
      {files.length === 0 ? <EmptyState message={t('sessions.diffEmpty')} /> : null}
      {truncated ? <Notice tone="warn">{t('sessions.diffTruncated')}</Notice> : null}
      {files.map((file, index) => {
        const name = typeof file.file === 'string' ? file.file : '';
        const key = name || String(index);
        return (
          <Stack gap={4} key={key}>
            <Group gap="xs" wrap="nowrap">
              <Button variant="subtle" size="compact-sm" aria-expanded={open === key}
                onClick={() => setOpen(open === key ? null : key)}>
                <Text component="span" size="sm" ff="monospace">{name ? relativePath(name, directory) : t('sessions.notReported')}</Text>
              </Button>
              <Text size="xs" c="dimmed">
                {typeof file.additions === 'number' ? t('sessions.additions', { count: file.additions }) : t('sessions.notReported')}{' '}
                {typeof file.deletions === 'number' ? t('sessions.deletions', { count: file.deletions }) : t('sessions.notReported')}
              </Text>
            </Group>
            {open === key && typeof file.patch === 'string' ? <PatchView patch={file.patch} truncated={file.patch_truncated === true} t={t} /> : null}
          </Stack>
        );
      })}
    </Stack>
  );
}

function PatchView({ patch, truncated, t }: { patch: string; truncated: boolean; t: TFunction }) {
  const lines = patch.split('\n');
  const [all, setAll] = useState(false);
  const shown = all ? lines : lines.slice(0, 48);
  return (
    <div className={classes.codeBlock}>
      <pre className={classes.pre}>{shown.map((line, index) => (
        <div key={index} className={line.startsWith('+') ? classes.diffAdd : line.startsWith('-') ? classes.diffDel : undefined}>{line || ' '}</div>
      ))}</pre>
      {!all && lines.length > 48 ? <Button size="compact-xs" variant="subtle" className={classes.showAll} onClick={() => setAll(true)}>{t('sessions.showAll')}</Button> : null}
      {truncated ? <Text size="xs" c="orange">{t('sessions.patchTruncated')}</Text> : null}
    </div>
  );
}

export function buildTree(rootId: string, children: SessionView[]): TreeNode[] {
  const byParent = new Map<string, SessionView[]>();
  for (const child of children) {
    if (child.parent_id) {
      byParent.set(child.parent_id, [...(byParent.get(child.parent_id) ?? []), child]);
    }
  }
  const placed = new Set<string>([rootId]);
  const grow = (parent: string): TreeNode[] => (byParent.get(parent) ?? []).flatMap((session) => {
    if (!session.id || placed.has(session.id)) {
      return [];
    }
    placed.add(session.id);
    return [{ session, children: grow(session.id) }];
  });
  return grow(rootId);
}

type TreeNode = { session: SessionView; children: TreeNode[] };

function TreeList({ nodes, t, nested = false }: { nodes: TreeNode[]; t: TFunction; nested?: boolean }) {
  if (nodes.length === 0) {
    return null;
  }
  return (
    <Stack gap="xs" component="ul" m={0} pl={nested ? 'sm' : 0} mt={nested ? 'xs' : 0}
      style={{ listStyle: 'none', borderInlineStart: nested ? '1px solid var(--ac-divider)' : undefined }}>
      {nodes.map((node) => (
        <li key={node.session.id ?? ''}>
          <Anchor component={Link} to={`/sessions/${encodeURIComponent(node.session.id ?? '')}`} size="sm">
            {t('sessions.treeItem', { role: node.session.role ?? t('sessions.notReported'),
              title: node.session.title ?? node.session.id ?? t('sessions.notReported') })}
          </Anchor>
          <TreeList nodes={node.children} t={t} nested />
        </li>
      ))}
    </Stack>
  );
}
