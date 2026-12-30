import { useEffect, useState, type FormEvent, type ReactNode } from 'react';
import { Anchor, Badge, Button, Drawer, Group, Modal, Pagination, Paper, Select, Stack, Table, Text, TextInput,
  Title, UnstyledButton } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { ApiError, type MemoryDetailResponse, type MemoryEdit, type MemoryScope } from '../api/client';
import { errorText } from '../api/errors';
import { githubUrl } from '../api/githubUrl';
import { asDict, text } from '../api/readers';
import { useDeleteMemory, useMemoryDetail, useMemoryList, useSession, useUpdateMemory, type MemoryQuery } from '../api/queries';
import { EmptyState, ErrorState, LoadingState } from '../components/StateViews';
import { Notice, type NoticeTone } from '../components/Notice';

const ALL = 'all';
/** The shared scope id (issue #137). Its records have no proof, and its label is "Shared knowledge". */
const SHARED_SCOPE = 'autocontroller-shared';
const STATUSES = ['candidate', 'confirmed', 'shared', 'retired'] as const;
const PAGE_SIZES = [10, 25, 50, 100];
/** Byte limits the server enforces (memory.py EDIT_LIMITS). Client checks are hints; the server is authoritative. */
const LIMITS = { title: 120, trigger: 150, lesson: 300, proof: 250 } as const;
const SEARCH_MAX_BYTES = 200;
const STATUS_COLOR: Record<string, string> = { candidate: 'yellow', confirmed: 'green', shared: 'blue', retired: 'gray' };

type Editable = keyof typeof LIMITS;

function bytes(value: string): number {
  return new TextEncoder().encode(value).length;
}

function statusLabel(status: string, t: TFunction): string {
  switch (status) {
    case 'candidate': return t('memory.statusCandidate');
    case 'confirmed': return t('memory.statusConfirmed');
    case 'shared': return t('memory.statusShared');
    case 'retired': return t('memory.statusRetired');
    default: return t('memory.statusUnknown');
  }
}

/** The scope's display name: shared knowledge, the repository, "Unknown repository", with "(removed)" for a removed project. */
function scopeText(id: string, scopes: MemoryScope[], t: TFunction): string {
  if (id === SHARED_SCOPE) {
    return t('memory.sharedScope');
  }
  const found = scopes.find((scope) => scope.id === id);
  const base = found?.repo ?? t('memory.unknownRepository');
  return found?.removed ? t('memory.removedScope', { label: base }) : base;
}

/**
 * A stored timestamp as local text. A missing value shows the "not reported" text; a string that does not parse, or a
 * non-string value, is shown as it was stored rather than guessed.
 */
function formatTime(value: unknown, fallback: string): string {
  const raw = text(value);
  if (raw !== null) {
    const date = new Date(raw);
    return Number.isNaN(date.getTime()) ? raw : date.toLocaleString();
  }
  return value === null || value === undefined || value === '' ? fallback : plainValue(value);
}

/** A stored value as plain text. Anything that is not a string is shown as JSON text, never interpreted. */
function plainValue(value: unknown): string {
  return typeof value === 'string' ? value : (JSON.stringify(value) ?? '');
}

/**
 * The text for a failed memory call. A 422 carries the server's own validation message (for example a credential-like
 * or path-like field), so it is shown as is; every other failure maps through the shared error text.
 */
function failureText(error: unknown, t: TFunction): string {
  if (error instanceof ApiError && error.status === 422 && error.detail) {
    return error.detail;
  }
  return errorText(error, t);
}

/**
 * Memory: the knowledge records the agents can search. Filters and pages are server-side, so the total is the real
 * count. A row opens its record in a drawer, where the record can be edited (with its revision) or soft-deleted after a
 * confirmation. Nothing here creates a record or changes many at once.
 */
export function MemoryPage() {
  const { t } = useTranslation();
  const session = useSession();
  const csrfToken = session.data?.csrf_token ?? null;
  const [scope, setScope] = useState(ALL);
  const [status, setStatus] = useState(ALL);
  const [search, setSearch] = useState('');
  const [appliedSearch, setAppliedSearch] = useState('');
  const [searchTooLong, setSearchTooLong] = useState(false);
  const [pageSize, setPageSize] = useState(25);
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState<{ scope: string; ident: number } | null>(null);
  const [notice, setNotice] = useState<{ tone: NoticeTone; text: string } | null>(null);

  const query: MemoryQuery = {
    scope: scope === ALL ? undefined : scope,
    status: status === ALL ? undefined : (status as MemoryQuery['status']),
    q: appliedSearch || undefined,
    page,
    pageSize,
  };
  const list = useMemoryList(query);
  // An errored list shows only its error: TanStack keeps the last page's rows, and their status badges would stay green.
  const listData = list.isError ? undefined : list.data;
  const scopes = listData?.scopes ?? [];
  const total = listData?.total ?? 0;
  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  const items = listData?.items ?? [];
  const filtersActive = scope !== ALL || status !== ALL || appliedSearch !== '';

  // A removed record can leave the current page past the end: go to the last page that exists.
  useEffect(() => {
    if (listData && page > totalPages) {
      setPage(totalPages);
    }
  }, [listData, page, totalPages]);

  function submitSearch(event: FormEvent) {
    event.preventDefault();
    const value = search.trim();
    const tooLong = bytes(value) > SEARCH_MAX_BYTES;
    setSearchTooLong(tooLong);
    if (tooLong) {
      return;
    }
    setAppliedSearch(value);
    setPage(1);
  }

  const scopeOptions = [{ value: ALL, label: t('memory.allScopes') },
    ...scopes.map((item) => ({ value: item.id, label: scopeText(item.id, scopes, t) }))];
  const statusOptions = [{ value: ALL, label: t('memory.allStatuses') },
    ...STATUSES.map((value) => ({ value, label: statusLabel(value, t) }))];
  const from = (page - 1) * pageSize + 1;

  return (
    <Stack gap="lg">
      <Stack gap={2}>
        <Title order={2}>{t('memory.title')}</Title>
        <Text size="sm" c="dimmed">{t('memory.intro')}</Text>
      </Stack>

      {notice ? <Notice tone={notice.tone}>{notice.text}</Notice> : null}

      <Group align="flex-end" wrap="wrap">
        <Select label={t('memory.scope')} data={scopeOptions} value={scope} allowDeselect={false} w={240}
          onChange={(value) => { setScope(value ?? ALL); setPage(1); }} />
        <Select label={t('memory.status')} data={statusOptions} value={status} allowDeselect={false} w={180}
          onChange={(value) => { setStatus(value ?? ALL); setPage(1); }} />
        <Select label={t('memory.pageSize')} data={PAGE_SIZES.map((n) => ({ value: String(n), label: String(n) }))}
          value={String(pageSize)} allowDeselect={false} w={110}
          onChange={(value) => { setPageSize(Number(value ?? 25)); setPage(1); }} />
        <form onSubmit={submitSearch} style={{ maxWidth: '100%' }}>
          <Group align="flex-end" gap="xs" wrap="nowrap">
            <TextInput label={t('memory.search')} value={search} w={260} miw={0}
              error={searchTooLong ? t('memory.searchTooLong') : undefined}
              onChange={(event) => { setSearch(event.currentTarget.value); setSearchTooLong(false); }} />
            <Button type="submit" variant="default" flex="none">{t('memory.searchSubmit')}</Button>
          </Group>
        </form>
      </Group>

      {list.isPending && !listData ? <LoadingState /> : null}
      {list.isError ? <ErrorState error={list.error} onRetry={() => void list.refetch()} /> : null}

      {listData && items.length === 0 ? (
        <EmptyState message={filtersActive ? t('memory.noMatches') : t('memory.empty')} />
      ) : null}

      {items.length > 0 ? (
        <>
          <Paper withBorder radius="md">
            <Table.ScrollContainer minWidth={640}>
              <Table verticalSpacing="sm">
                <Table.Thead>
                  <Table.Tr>
                    <Table.Th>{t('memory.colTitle')}</Table.Th>
                    <Table.Th>{t('memory.colScope')}</Table.Th>
                    <Table.Th>{t('memory.colStatus')}</Table.Th>
                    <Table.Th>{t('memory.colUpdated')}</Table.Th>
                    <Table.Th>{t('memory.colCreated')}</Table.Th>
                  </Table.Tr>
                </Table.Thead>
                <Table.Tbody>
                  {items.map((item) => (
                    <Table.Tr key={`${item.scope}/${item.id}`}>
                      <Table.Td>
                        <UnstyledButton onClick={() => setSelected({ scope: item.scope, ident: item.id })}>
                          <Text size="sm" fw={500}>{item.title || t('memory.untitled')}</Text>
                        </UnstyledButton>
                      </Table.Td>
                      <Table.Td><Text size="sm">{scopeText(item.scope, scopes, t)}</Text></Table.Td>
                      <Table.Td>
                        <Badge color={STATUS_COLOR[item.status] ?? 'grape'} variant="light">
                          {statusLabel(item.status, t)}
                        </Badge>
                      </Table.Td>
                      <Table.Td><Text size="sm">{formatTime(item.updated_at, t('memory.notReported'))}</Text></Table.Td>
                      <Table.Td><Text size="sm">{formatTime(item.created_at, t('memory.notReported'))}</Text></Table.Td>
                    </Table.Tr>
                  ))}
                </Table.Tbody>
              </Table>
            </Table.ScrollContainer>
          </Paper>
          <Group justify="space-between" align="center" wrap="wrap">
            <Text size="sm" c="dimmed">
              {t('memory.range', { from, to: from + items.length - 1, total })}
            </Text>
            <Pagination total={totalPages} value={Math.min(page, totalPages)} onChange={setPage} hideWithOnePage />
          </Group>
        </>
      ) : null}

      <Drawer opened={selected !== null} onClose={() => setSelected(null)} position="right" size="lg"
        title={t('memory.record')}>
        {selected ? (
          <MemoryRecord key={`${selected.scope}:${selected.ident}`} scope={selected.scope} ident={selected.ident}
            scopeName={scopeText(selected.scope, scopes, t)} csrfToken={csrfToken}
            onDeleted={() => {
              setSelected(null);
              setNotice({ tone: 'ok', text: t('memory.deleted') });
            }} />
        ) : null}
      </Drawer>
    </Stack>
  );
}

/** One record: its detail, then either the read-only view or the edit form. Mounted per record. */
function MemoryRecord({ scope, ident, scopeName, csrfToken, onDeleted }: {
  scope: string; ident: number; scopeName: string; csrfToken: string | null; onDeleted: () => void;
}) {
  const { t } = useTranslation();
  const detail = useMemoryDetail(scope, ident);
  const [editing, setEditing] = useState(false);
  const [saved, setSaved] = useState(false);

  if (detail.isPending) {
    return <LoadingState />;
  }
  if (detail.isError || !detail.data) {
    return <ErrorState error={detail.error} onRetry={() => void detail.refetch()} />;
  }
  const record = detail.data;

  return (
    <Stack gap="md">
      {saved ? <Notice tone="ok">{t('memory.saved')}</Notice> : null}
      {editing ? (
        <MemoryEditForm key={`${record.id}:${record.revision}`} record={record} scopeName={scopeName}
          csrfToken={csrfToken} onReload={() => void detail.refetch()}
          onCancel={() => setEditing(false)}
          onSaved={() => { setEditing(false); setSaved(true); }} />
      ) : (
        <MemoryReadView record={record} scopeName={scopeName} csrfToken={csrfToken}
          onEdit={() => { setSaved(false); setEditing(true); }} onDeleted={onDeleted}
          onReload={() => void detail.refetch()} />
      )}
    </Stack>
  );
}

function MemoryReadView({ record, scopeName, csrfToken, onEdit, onDeleted, onReload }: {
  record: MemoryDetailResponse; scopeName: string; csrfToken: string | null; onEdit: () => void;
  onDeleted: () => void; onReload: () => void;
}) {
  const { t } = useTranslation();
  const [confirming, setConfirming] = useState(false);
  const remove = useDeleteMemory(record.scope, record.id, csrfToken);
  const notReported = t('memory.notReported');

  return (
    <Stack gap="md">
      <Stack gap={2}>
        <Title order={3}>{record.title || t('memory.untitled')}</Title>
        <Text size="sm" c="dimmed">{scopeName}</Text>
      </Stack>
      <Group gap="xs">
        <Badge color={STATUS_COLOR[record.status] ?? 'grape'} variant="light">{statusLabel(record.status, t)}</Badge>
      </Group>

      <Labelled label={t('memory.trigger')}><Text size="sm">{record.trigger || notReported}</Text></Labelled>
      <Labelled label={t('memory.lesson')}><Text size="sm">{record.lesson || notReported}</Text></Labelled>
      {record.proof ? <Labelled label={t('memory.proof')}><Text size="sm">{record.proof}</Text></Labelled> : null}

      <Labelled label={t('memory.evidence')}>
        {record.evidence.length === 0 ? <Text size="sm" c="dimmed">{t('memory.noEvidence')}</Text> : (
          <Stack gap={4}>{record.evidence.map((value, index) => <EvidenceItem key={index} value={value} />)}</Stack>
        )}
      </Labelled>
      <Labelled label={t('memory.origins')}>
        {record.origins.length === 0 ? <Text size="sm" c="dimmed">{t('memory.noOrigins')}</Text> : (
          <Stack gap={4}>{record.origins.map((value, index) => <Text key={index} size="sm">{plainValue(value)}</Text>)}</Stack>
        )}
      </Labelled>
      <Labelled label={t('memory.confirmations')}>
        {record.confirmations.length === 0 ? <Text size="sm" c="dimmed">{t('memory.noConfirmations')}</Text> : (
          <Stack gap="xs">{record.confirmations.map((value, index) => <Confirmation key={index} value={value} />)}</Stack>
        )}
      </Labelled>

      <Stack gap={2}>
        <Text size="xs" c="dimmed">{t('memory.key')}: <Text component="span" size="xs" ff="monospace">{record.key || notReported}</Text></Text>
        <Text size="xs" c="dimmed">{t('memory.created')}: {formatTime(record.created_at, notReported)}</Text>
        <Text size="xs" c="dimmed">{t('memory.updated')}: {formatTime(record.updated_at, notReported)}</Text>
        <Text size="xs" c="dimmed">{t('memory.revision')}: {record.revision}</Text>
      </Stack>

      <Group justify="flex-end">
        <Button variant="default" onClick={onEdit}>{t('memory.edit')}</Button>
        <Button color="red" variant="default" onClick={() => { remove.reset(); setConfirming(true); }}>
          {t('memory.delete')}
        </Button>
      </Group>

      <Modal opened={confirming} onClose={() => setConfirming(false)} title={t('memory.deleteTitle')} centered>
        <Stack gap="md">
          <Text size="sm"><Text component="span" fw={600}>{record.title || t('memory.untitled')}</Text></Text>
          <Text size="sm" c="dimmed">{scopeName}</Text>
          <Text size="sm">{t('memory.deleteBody')}</Text>
          {remove.isError ? (
            remove.error instanceof ApiError && remove.error.status === 409 ? (
              <Notice tone="warn">
                <Stack gap="xs" align="flex-start">
                  <Text size="sm">{t('memory.conflict')}</Text>
                  <Button size="xs" variant="default" onClick={() => { setConfirming(false); onReload(); }}>
                    {t('memory.reload')}
                  </Button>
                </Stack>
              </Notice>
            ) : <Notice tone="error">{failureText(remove.error, t)}</Notice>
          ) : null}
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setConfirming(false)}>{t('memory.deleteCancel')}</Button>
            <Button color="red" loading={remove.isPending} onClick={() => remove.mutate(record.revision, {
              onSuccess: () => { setConfirming(false); onDeleted(); },
            })}>
              {t('memory.deleteConfirm')}
            </Button>
          </Group>
        </Stack>
      </Modal>
    </Stack>
  );
}

function MemoryEditForm({ record, scopeName, csrfToken, onCancel, onSaved, onReload }: {
  record: MemoryDetailResponse; scopeName: string; csrfToken: string | null; onCancel: () => void;
  onSaved: () => void; onReload: () => void;
}) {
  const { t } = useTranslation();
  const update = useUpdateMemory(record.scope, record.id, csrfToken);
  const shared = record.scope === SHARED_SCOPE;
  const [values, setValues] = useState<Record<Editable, string>>({
    title: record.title ?? '', trigger: record.trigger ?? '', lesson: record.lesson ?? '', proof: record.proof ?? '',
  });
  const [errors, setErrors] = useState<Partial<Record<Editable, string>>>({});

  function validate(): Partial<Record<Editable, string>> {
    const found: Partial<Record<Editable, string>> = {};
    for (const name of ['title', 'trigger', 'lesson'] as const) {
      const value = values[name].trim();
      if (value === '') {
        found[name] = t('memory.required');
      } else if (bytes(value) > LIMITS[name]) {
        found[name] = t('memory.tooLong', { limit: LIMITS[name] });
      }
    }
    if (!shared) {
      const proof = values.proof.trim();
      if (record.proof && proof === '') {
        // The server refuses an empty proof, so a proof that exists cannot be removed here.
        found.proof = t('memory.proofCannotClear');
      } else if (bytes(proof) > LIMITS.proof) {
        found.proof = t('memory.tooLong', { limit: LIMITS.proof });
      }
    }
    return found;
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    const found = validate();
    setErrors(found);
    if (Object.keys(found).length > 0) {
      return;
    }
    const body: MemoryEdit = {
      revision: record.revision,
      title: values.title.trim(),
      trigger: values.trigger.trim(),
      lesson: values.lesson.trim(),
    };
    // Proof is sent only for a repository record and only when there is one; an unset proof stays unset.
    if (!shared && values.proof.trim() !== '') {
      body.proof = values.proof.trim();
    }
    update.mutate(body, { onSuccess: () => onSaved() });
  }

  const setField = (name: Editable) => (value: string) => setValues((current) => ({ ...current, [name]: value }));

  return (
    <form onSubmit={submit}>
      <Stack gap="md">
        <Text size="sm" c="dimmed">{scopeName}</Text>
        {update.isError ? (
          update.error instanceof ApiError && update.error.status === 409 ? (
            <Notice tone="warn">
              <Stack gap="xs" align="flex-start">
                <Text size="sm">{t('memory.conflict')}</Text>
                <Button size="xs" variant="default" onClick={onReload}>{t('memory.reload')}</Button>
              </Stack>
            </Notice>
          ) : <Notice tone="error">{failureText(update.error, t)}</Notice>
        ) : null}

        <TextInput label={t('memory.fieldTitle')} description={t('memory.limitHint', { limit: LIMITS.title })}
          value={values.title} error={errors.title} onChange={(event) => setField('title')(event.currentTarget.value)} />
        <TextInput label={t('memory.fieldTrigger')} description={t('memory.limitHint', { limit: LIMITS.trigger })}
          value={values.trigger} error={errors.trigger}
          onChange={(event) => setField('trigger')(event.currentTarget.value)} />
        <TextInput label={t('memory.fieldLesson')} description={t('memory.limitHint', { limit: LIMITS.lesson })}
          value={values.lesson} error={errors.lesson}
          onChange={(event) => setField('lesson')(event.currentTarget.value)} />
        {shared ? null : (
          <TextInput label={t('memory.fieldProof')} description={t('memory.limitHint', { limit: LIMITS.proof })}
            value={values.proof} error={errors.proof}
            onChange={(event) => setField('proof')(event.currentTarget.value)} />
        )}

        <Group justify="flex-end">
          <Button variant="default" onClick={onCancel}>{t('memory.cancelEdit')}</Button>
          <Button type="submit" loading={update.isPending}>{t('memory.save')}</Button>
        </Group>
      </Stack>
    </form>
  );
}

function Labelled({ label, children }: { label: string; children: ReactNode }) {
  return (
    <Stack gap={4}>
      <Text size="xs" c="dimmed" fw={600}>{label}</Text>
      {children}
    </Stack>
  );
}

/** Evidence is a link only when it is a GitHub https URL (githubUrl); any other value is plain text. */
function EvidenceItem({ value }: { value: unknown }) {
  const href = githubUrl(value);
  if (href) {
    return <Anchor href={href} target="_blank" rel="noopener noreferrer" size="sm" style={{ wordBreak: 'break-all' }}>{href}</Anchor>;
  }
  return <Text size="sm" style={{ wordBreak: 'break-all' }}>{plainValue(value)}</Text>;
}

function Confirmation({ value }: { value: unknown }) {
  const { t } = useTranslation();
  const row = asDict(value);
  if (!row) {
    return <Text size="sm">{plainValue(value)}</Text>;
  }
  return (
    <Paper withBorder p="xs" radius="sm">
      <Stack gap={4}>
        <Text size="sm">{t('memory.confTask')}: {plainValue(row.task)}</Text>
        <Text size="sm">{t('memory.confResult')}: {plainValue(row.result)}</Text>
        <Group gap={4} wrap="nowrap" align="flex-start">
          <Text size="sm">{t('memory.confEvidence')}:</Text>
          <EvidenceItem value={row.evidence} />
        </Group>
        <Text size="sm">{t('memory.confReason')}: {plainValue(row.reason)}</Text>
      </Stack>
    </Paper>
  );
}
