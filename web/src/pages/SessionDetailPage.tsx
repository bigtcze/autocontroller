import { useState } from 'react';
import { Anchor, Badge, Button, Code, Group, Paper, ScrollArea, Stack, Table, Text } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { Link, useParams } from 'react-router';
import { ApiError, type SessionView } from '../api/client';
import { useSessionDetail, useSessionDiff, useSessionMessages } from '../api/queries';
import { EmptyState, ErrorState, LoadingState } from '../components/StateViews';
import { Notice } from '../components/Notice';
import { useSessionLive } from '../api/sessionLive';
import type { TFunction } from 'i18next';
import { sessionFacts } from '../api/sessionView';
import { sessionStatus } from './sessionFormat';
import { Fact, Facts, LongValue, PageHeader, Section } from '../components/PageLayout';
import { StatusBadge } from '../components/StatusBadge';

/**
 * One session: its facts, association, the recursive child tree, messages (paged) and changed files. It holds the one
 * live stream of this view; a notice for this session refreshes its detail, messages and diff.
 */
export function SessionDetailPage() {
  const { t } = useTranslation();
  const { id = '' } = useParams();
  const live = useSessionLive();
  const detail = useSessionDetail(id);

  if (detail.isPending) {
    return <LoadingState />;
  }
  if (detail.error instanceof ApiError && detail.error.status === 404) {
    return <Notice tone="error">{t('sessions.notFound')}</Notice>;
  }
  if (detail.isError) {
    return <ErrorState error={detail.error} onRetry={() => void detail.refetch()} />;
  }
  const data = detail.data;
  return (
    <Stack gap="lg">
      <PageHeader back={<Anchor component={Link} to="/sessions" size="sm">{t('sessions.backToList')}</Anchor>}
        title={data.session.title ?? data.session.id ?? t('sessions.detailTitle')} />
      {live === 'paused' ? <Notice tone="warn">{t('sessions.pausedDetail')}</Notice> : null}
      {data.session.title_truncated ? <Notice tone="warn">{t('sessions.titleTruncated')}</Notice> : null}
      <SessionFacts session={data.session} t={t} association={[
        data.association === 'controller' ? t('sessions.associationController')
          : data.association === 'unknown' ? t('sessions.associationUnknown') : t('sessions.associationOther'),
        data.ticket !== null && data.ticket !== undefined ? t('sessions.ticket', { number: data.ticket }) : null,
        data.pr_number !== null && data.pr_number !== undefined ? t('sessions.pr', { number: data.pr_number }) : null,
      ].filter(Boolean).join(' · ')} />
      {data.session.id ? <SessionTree rootId={data.session.id} children={data.children}
        childrenTruncated={data.children_truncated} t={t} /> : null}
      <Messages id={id} t={t} />
      <Changes id={id} t={t} />
    </Stack>
  );
}

function SessionFacts({ session, association, t }: { session: SessionView; association: string; t: TFunction }) {
  const dash = t('sessions.notReported');
  const parent = session.parent_id;
  const facts = sessionFacts(session);
  return (
    <Facts>
      <Fact label={t('sessions.colStatus')}><StatusBadge kind="session" value={sessionStatus(session)} /></Fact>
      <Fact label={t('sessions.colRole')}><Text size="sm">{session.role ?? dash}</Text></Fact>
      <Fact label={t('sessions.colModel')}>
        <Text size="sm" ff="monospace">{facts.modelId ?? dash}</Text>
        {facts.modelVariant ? <Text size="xs" c="dimmed">{t('sessions.variant', { value: facts.modelVariant })}</Text> : null}
      </Fact>
      <Fact label={t('sessions.colAssociation')}><Text size="sm">{association}</Text></Fact>
      {parent ? (
        <Fact label={t('sessions.parent')}>
          <Text component="div" size="sm" ff="monospace" maw="16rem"><LongValue>{parent}</LongValue></Text>
        </Fact>
      ) : null}
    </Facts>
  );
}

/**
 * The child tree, nested by each node's parent_id. A seen-set guards against a cycle or a repeated id in the data, so
 * rendering always terminates. Text is always a text node.
 */
export function SessionTree({ rootId, children, childrenTruncated, t }: {
  rootId: string; children: SessionView[]; childrenTruncated: boolean; t: TFunction;
}) {
  const roots = buildTree(rootId, children);
  return (
    <Section title={t('sessions.hierarchy')}>
      <Stack gap="xs">
        {roots.length === 0 ? <EmptyState message={t('sessions.noChildren')} /> : null}
        <TreeList nodes={roots} t={t} />
        {childrenTruncated ? <Notice tone="warn">{t('sessions.childrenTruncated')}</Notice> : null}
      </Stack>
    </Section>
  );
}

type TreeNode = { session: SessionView; children: TreeNode[] };

/** The direct children of `rootId`, each with its own children, following parent_id. Each id is placed once. */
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

function TreeList({ nodes, t, nested = false }: { nodes: TreeNode[]; t: TFunction; nested?: boolean }) {
  if (nodes.length === 0) {
    return null;
  }
  return (
    <Stack gap="xs" component="ul" m={0} pl={nested ? 'sm' : 0} mt={nested ? 'xs' : 0}
      style={{ listStyle: 'none', borderInlineStart: nested ? '1px solid var(--ac-divider)' : undefined }}>
      {nodes.map((node) => (
        <li key={node.session.id ?? ''}>
          <Text size="sm">{t('sessions.treeItem', { role: node.session.role ?? t('sessions.notReported'),
            title: node.session.title ?? node.session.id ?? t('sessions.notReported') })}</Text>
          <Text size="xs" c="dimmed" ff="monospace">{sessionFacts(node.session).modelId ?? t('sessions.notReported')}</Text>
          <TreeList nodes={node.children} t={t} nested />
        </li>
      ))}
    </Stack>
  );
}

function Messages({ id, t }: { id: string; t: TFunction }) {
  const messages = useSessionMessages(id);
  const items = messages.data?.pages.flatMap((page) => page.items) ?? [];
  const truncated = messages.hasNextPage;
  if (messages.isPending) {
    return <LoadingState />;
  }
  if (messages.isError) {
    return <ErrorState error={messages.error} onRetry={() => void messages.refetch()} />;
  }
  return (
    <Section title={t('sessions.messages')}>
      <Stack gap="sm">
        {items.length === 0 ? <EmptyState message={t('sessions.noMessages')} /> : null}
        {items.map((message, index) => (
          <MessageView key={String(message.id ?? index)} message={message} t={t} />
        ))}
        {truncated ? <Notice tone="warn">{t('sessions.messagesTruncated')}</Notice> : null}
        {truncated ? (
          <Group>
            <Button size="xs" variant="default" loading={messages.isFetchingNextPage}
              onClick={() => void messages.fetchNextPage()}>{t('sessions.loadMore')}</Button>
          </Group>
        ) : null}
      </Stack>
    </Section>
  );
}

type Part = Record<string, unknown>;

/** One message: user text, or assistant parts (text, reasoning, tool input/output/error/status). Plain text only. */
function MessageView({ message, t }: { message: Record<string, unknown>; t: TFunction }) {
  const parts = Array.isArray(message.content) ? (message.content as Part[]) : [];
  const kind = typeof message.type === 'string' ? message.type : null;
  const error = message.error as { type?: unknown; message?: unknown } | null | undefined;
  return (
    <Paper withBorder p="sm" radius="md">
      <Stack gap="xs">
        <Group gap="xs">
          <Badge variant="light">{kind === 'user' ? t('sessions.user') : kind === 'assistant' ? t('sessions.assistant') : (kind ?? t('sessions.notReported'))}</Badge>
          {typeof message.finish === 'string' ? <Text size="xs" c="dimmed">{t('sessions.finish', { value: message.finish })}</Text> : null}
        </Group>
        {parts.map((part, index) => <PartView key={index} part={part} t={t} />)}
        {error ? (
          <Notice tone="error">{t('sessions.messageError', { type: String(error.type ?? ''), message: String(error.message ?? '') })}</Notice>
        ) : null}
      </Stack>
    </Paper>
  );
}

function PartView({ part, t }: { part: Part; t: TFunction }) {
  if (part.type === 'text' || part.type === 'reasoning') {
    const label = part.type === 'reasoning' ? t('sessions.reasoning') : t('sessions.text');
    return (
      <Stack gap={4}>
        <Text size="xs" c="dimmed">{label}</Text>
        <ScrollArea.Autosize mah={320}>
          <Code block style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{String(part.text ?? '')}</Code>
        </ScrollArea.Autosize>
        {part.truncated === true ? <Text size="xs" c="orange">{t('sessions.partTruncated')}</Text> : null}
      </Stack>
    );
  }
  if (part.type === 'tool') {
    return <ToolView part={part} t={t} />;
  }
  return null;
}

/** Tool part: status, input as pretty-printed JSON text, output and error as text. Long content scrolls. */
function ToolView({ part, t }: { part: Part; t: TFunction }) {
  const input = part.input === null || part.input === undefined ? '' : JSON.stringify(part.input, null, 2);
  const exit = typeof part.exit === 'number' ? part.exit : null;
  return (
    <Paper withBorder p="xs" radius="sm">
      <Stack gap={4}>
        <Group gap="xs">
          <Text size="sm" fw={600}>{t('sessions.toolName', { name: String(part.name ?? '') })}</Text>
          <Text size="xs" c="dimmed">{t('sessions.toolStatus', { status: String(part.status ?? t('sessions.notReported')) })}</Text>
          {exit !== null ? <Text size="xs" c="dimmed">{t('sessions.toolExit', { code: exit })}</Text> : null}
        </Group>
        {input ? (
          <>
            <Text size="xs" c="dimmed">{t('sessions.toolInput')}</Text>
            <ScrollArea.Autosize mah={240}>
              <Code block style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{input}</Code>
            </ScrollArea.Autosize>
          </>
        ) : null}
        {typeof part.output === 'string' && part.output !== '' ? (
          <>
            <Text size="xs" c="dimmed">{t('sessions.toolOutput')}</Text>
            <ScrollArea.Autosize mah={320}>
              <Code block style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{part.output}</Code>
            </ScrollArea.Autosize>
          </>
        ) : null}
        {part.output_truncated === true ? <Text size="xs" c="orange">{t('sessions.partTruncated')}</Text> : null}
        {typeof part.error === 'string' && part.error !== '' ? (
          <>
            <Text size="xs" c="red">{t('sessions.toolError')}</Text>
            <Code block bg="var(--ac-danger-bg)" style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{part.error}</Code>
          </>
        ) : null}
      </Stack>
    </Paper>
  );
}

/** Changed files with their patches. The patch is text inside a Code block; long patches scroll. */
function Changes({ id, t }: { id: string; t: TFunction }) {
  const diff = useSessionDiff(id);
  const [open, setOpen] = useState<string | null>(null);
  if (diff.isPending) {
    return <LoadingState />;
  }
  if (diff.isError) {
    return <ErrorState error={diff.error} onRetry={() => void diff.refetch()} />;
  }
  const files = diff.data.files;
  return (
    <Section title={t('sessions.diff')}>
      <Stack gap="sm">
        {files.length === 0 ? <EmptyState message={t('sessions.diffEmpty')} /> : null}
        {diff.data.truncated ? <Notice tone="warn">{t('sessions.diffTruncated')}</Notice> : null}
        <Table.ScrollContainer minWidth={480}>
          <Table verticalSpacing="xs">
            <Table.Tbody>
              {files.map((file, index) => {
                const name = typeof file.file === 'string' ? file.file : '';
                const key = name || String(index);
                return (
                  <Table.Tr key={key}>
                    <Table.Td>
                      <Button variant="subtle" size="xs" onClick={() => setOpen(open === key ? null : key)}>
                        <Text component="span" size="sm" ff="monospace">{name || t('sessions.notReported')}</Text>
                      </Button>
                      {open === key && typeof file.patch === 'string' ? (
                        <Stack gap={4} mt="xs">
                          <ScrollArea.Autosize mah={360}>
                            <Code block style={{ whiteSpace: 'pre', overflowWrap: 'normal' }}>{file.patch}</Code>
                          </ScrollArea.Autosize>
                          {file.patch_truncated === true ? <Text size="xs" c="orange">{t('sessions.patchTruncated')}</Text> : null}
                        </Stack>
                      ) : null}
                    </Table.Td>
                    <Table.Td><Text size="sm">{typeof file.additions === 'number' ? t('sessions.additions', { count: file.additions }) : t('sessions.notReported')}</Text></Table.Td>
                    <Table.Td><Text size="sm">{typeof file.deletions === 'number' ? t('sessions.deletions', { count: file.deletions }) : t('sessions.notReported')}</Text></Table.Td>
                    <Table.Td><Text size="sm" c="dimmed">{typeof file.status === 'string' ? file.status : ''}</Text></Table.Td>
                  </Table.Tr>
                );
              })}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      </Stack>
    </Section>
  );
}
