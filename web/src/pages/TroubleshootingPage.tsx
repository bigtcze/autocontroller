import type { ReactNode } from 'react';
import { Anchor, Badge, Group, Paper, SimpleGrid, Stack, Table, Text, Title } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';
import type { TFunction } from 'i18next';
import type { TroubleshootingResponse } from '../api/client';
import type { Dict } from '../api/readers';
import { useTroubleshooting } from '../api/queries';
import { asDict, bool, num, text } from '../api/readers';
import { recoveryResult, retryAttempt, sectionFailed } from '../api/troubleshootingView';
import { ProjectState, StatusBadge } from '../components/StatusBadge';
import { Notice } from '../components/Notice';
import { LoadingState } from '../components/StateViews';

/**
 * Global troubleshooting: a passive, read-only status page. Each section comes from its own part of the document and
 * shows its own error marker when that part failed. Nothing here tests, starts, repairs or restarts anything: there
 * are no action buttons. Missing or unreadable values are shown as unknown, never as a guessed value.
 */
export function TroubleshootingPage() {
  const { t } = useTranslation();
  const query = useTroubleshooting();
  // A failed refresh shows only the error, never the last good document's states (TanStack keeps its data on error).
  const doc = query.isError ? undefined : query.data;

  return (
    <Stack gap="lg">
      <Group justify="space-between" align="flex-start">
        <Stack gap={4}>
          <Title order={2}>{t('troubleshooting.title')}</Title>
          <Text size="sm" c="dimmed">{t('troubleshooting.intro')}</Text>
        </Stack>
        {doc ? (
          <Text size="xs" c="dimmed">
            {t('troubleshooting.generatedAt', { time: new Date(doc.generated_at * 1000).toLocaleTimeString() })}
          </Text>
        ) : null}
      </Group>

      {query.isPending ? <LoadingState /> : null}
      {query.isError ? <Notice tone="error">{t('troubleshooting.sectionFailed')}</Notice> : null}

      {doc ? <Sections doc={doc} t={t} /> : null}
    </Stack>
  );
}

function Sections({ doc, t }: { doc: TroubleshootingResponse; t: TFunction }) {
  return (
    <SimpleGrid cols={{ base: 1, lg: 2 }} spacing="md">
      <ControllerSection section={doc.controller} status={doc.status} t={t} />
      <RuntimeSection section={doc.runtime} t={t} />
      <WebSection status={doc.status} t={t} />
      <EngramSection section={doc.engram} t={t} />
      <ComponentsSection section={doc.components} t={t} />
      <PendingSection status={doc.status} t={t} />
      <ProjectsSection section={doc.projects} t={t} />
      <LogsSection section={doc.logs} t={t} />
    </SimpleGrid>
  );
}

/** A panel with a title. A failed section shows its error marker instead of its body. */
function Panel({ title, failed, children }: { title: string; failed: boolean; children: ReactNode }) {
  const { t } = useTranslation();
  return (
    <Paper withBorder p="md" radius="md">
      <Group justify="space-between" mb="sm">
        <Title order={4}>{title}</Title>
        {failed ? <Badge color="red" variant="light">{t('troubleshooting.sectionFailedMarker')}</Badge> : null}
      </Group>
      {failed ? <Text size="sm" c="dimmed">{t('troubleshooting.sectionFailed')}</Text> : children}
    </Paper>
  );
}

/** A label/value row. A null value shows the translated "missing" text, never a guessed value. */
function Row({ label, value, mono = false, t }: { label: string; value: string | null; mono?: boolean; t: TFunction }) {
  return (
    <Group gap="xs" wrap="nowrap" align="flex-start">
      <Text size="sm" c="dimmed" w={150} style={{ flexShrink: 0 }}>{label}</Text>
      <Text size="sm" ff={mono ? 'monospace' : undefined} style={{ overflowWrap: 'anywhere' }}>
        {value ?? t('troubleshooting.dataMissing')}
      </Text>
    </Group>
  );
}

function unitText(unit: Dict | null): { state: string | null; sub: string | null; restarts: number | null } {
  return {
    state: text(unit?.state),
    sub: text(unit?.sub),
    restarts: num(unit?.restarts),
  };
}

function ControllerSection({ section, status, t }: { section: unknown; status: unknown; t: TFunction }) {
  const controller = asDict(asDict(status)?.controller);
  const unit = asDict(asDict(controller?.unit) ?? asDict(asDict(section)?.unit));
  const failed = sectionFailed(section) && controller === null;
  const info = unitText(unit);
  const running = bool(controller?.running);
  return (
    <Panel title={t('troubleshooting.controller')} failed={failed}>
      <Stack gap="xs">
        <Row label={t('troubleshooting.running')} value={running === null ? null : running ? t('troubleshooting.running') : t('troubleshooting.notRunning')} t={t} />
        <Group gap="xs" wrap="nowrap"><Text size="sm" c="dimmed" w={150}>{t('troubleshooting.unit')}</Text>
          {info.state ? <StatusBadge kind="unit" value={info.state} /> : <Text size="sm">{t('troubleshooting.dataMissing')}</Text>}
        </Group>
        <Row label={t('troubleshooting.sub')} value={info.sub} t={t} />
        <Row label={t('troubleshooting.restarts')} value={info.restarts === null ? null : String(info.restarts)} t={t} />
      </Stack>
    </Panel>
  );
}

function RuntimeSection({ section, t }: { section: unknown; t: TFunction }) {
  const runtime = asDict(section);
  const failed = sectionFailed(section);
  const live = runtime?.state === 'live';
  return (
    <Panel title={t('troubleshooting.runtime')} failed={failed}>
      <Stack gap="xs">
        <Group gap="xs" wrap="nowrap">
          <Badge color={live ? 'green' : 'red'} variant="light">
            {live ? t('troubleshooting.live') : t('troubleshooting.unavailable')}
          </Badge>
        </Group>
        <Row label={t('troubleshooting.version')} value={text(runtime?.version)} mono t={t} />
        {!live && runtime ? <Row label={t('troubleshooting.reason')} value={text(runtime.reason)} t={t} /> : null}
      </Stack>
    </Panel>
  );
}

function WebSection({ status, t }: { status: unknown; t: TFunction }) {
  const web = asDict(asDict(status)?.web);
  const unit = asDict(web?.unit);
  const info = unitText(unit);
  return (
    <Panel title={t('troubleshooting.web')} failed={web === null}>
      <Stack gap="xs">
        <Group gap="xs" wrap="nowrap"><Text size="sm" c="dimmed" w={150}>{t('troubleshooting.unit')}</Text>
          {info.state ? <StatusBadge kind="unit" value={info.state} /> : <Text size="sm">{t('troubleshooting.dataMissing')}</Text>}
        </Group>
        <Row label={t('troubleshooting.sub')} value={info.sub} t={t} />
      </Stack>
    </Panel>
  );
}

function EngramSection({ section, t }: { section: unknown; t: TFunction }) {
  const engram = asDict(section);
  const failed = sectionFailed(section);
  const engine = asDict(engram?.engram);
  const version = asDict(engram?.version);
  const probe = asDict(engram?.probe);
  const current = asDict(engram?.current_failure);
  const historical = asDict(engram?.historical_failure);
  const evidence = text(engram?.evidence);
  const probeStale = bool(probe?.stale) === true;
  const probeAge = num(probe?.age_seconds);
  const stateValue = text(engram?.state);
  return (
    <Panel title={t('troubleshooting.engram')} failed={failed}>
      {engram ? (
        <Stack gap="xs">
          <Group gap="xs" wrap="nowrap">
            <Text size="sm" c="dimmed" w={150}>{t('troubleshooting.engramState')}</Text>
            {stateValue ? <StatusBadge kind="engram" value={stateValue} /> : <Text size="sm">{t('troubleshooting.dataMissing')}</Text>}
          </Group>
          <Row label={t('troubleshooting.engramCause')} value={text(engram.cause)} t={t} />
          <Row label={t('troubleshooting.engramProcess')} value={text(engine?.process)} t={t} />
          <Row label={t('troubleshooting.engramSocket')} value={text(engine?.socket)} t={t} />
          <Row label={t('troubleshooting.engramHttp')} value={text(engine?.http)} t={t} />
          <Row label={t('troubleshooting.engramProbe')} value={text(probe?.result)} t={t} />
          {probeAge !== null ? (
            <Text size="sm" c="dimmed">{t('troubleshooting.engramProbeAge', { age: t('troubleshooting.ageSeconds', { value: probeAge }) })}</Text>
          ) : null}
          {probeStale ? (
            <Notice tone="warn">{t('troubleshooting.stale', {
              age: probeAge === null ? t('troubleshooting.unknownValue') : t('troubleshooting.ageSeconds', { value: probeAge }),
            })}</Notice>
          ) : null}
          <Row label={t('troubleshooting.engramActive')} value={text(version?.active)} mono t={t} />
          <Row label={t('troubleshooting.engramPinned')} value={text(version?.pinned)} mono t={t} />
          <Row label={t('troubleshooting.engramDatabase')} value={
            num(engine?.database_bytes) !== null ? t('troubleshooting.engramDatabaseBytes', { bytes: String(num(engine?.database_bytes)) }) : t('troubleshooting.engramNoDatabase')
          } t={t} />
          <Row label={t('troubleshooting.engramMarker')} value={text(engram.failure_marker)} t={t} />
          <Row label={t('troubleshooting.engramRetry')} value={retryText(engram.retry, t)} t={t} />
          {current ? (
            <Notice tone="error">
              {t('troubleshooting.engramCurrentFailure', { detail: failureText(current, t) })}
            </Notice>
          ) : null}
          {historical ? (
            <Notice tone="warn">
              {t('troubleshooting.engramHistoricalFailure', { detail: failureText(historical, t) })}
            </Notice>
          ) : null}
          {evidence === 'historical' ? <Notice tone="info">{t('troubleshooting.engramEvidenceHistorical')}</Notice> : null}
          {evidence === 'unknown' || evidence === null ? <Notice tone="info">{t('troubleshooting.engramEvidenceUnknown')}</Notice> : null}
          <Problems list={engram.problems} t={t} />
          <Row label={t('troubleshooting.engramNextStep')} value={text(engram.next_step)} t={t} />
        </Stack>
      ) : null}
    </Panel>
  );
}

/** "<kind> — <message> (at <time>)" for a recorded failure; the time is omitted when the stamp is missing. */
function failureText(failure: Dict, t: TFunction): string {
  const stamp = text(failure.at);
  return t('troubleshooting.failureDetail', { kind: text(failure.kind) ?? t('troubleshooting.unknownValue'),
    message: text(failure.message) ?? t('troubleshooting.unknownValue') })
    + (stamp ? t('troubleshooting.engramFailureAt', { time: stamp }) : '');
}

/** The Engram retry state: "attempt N of M" while retrying, "Not retrying" when the backend reports null. */
function retryText(value: unknown, t: TFunction): string {
  const retry = retryAttempt(value);
  return retry ? t('troubleshooting.engramRetryAttempt', { attempt: retry.attempt, attempts: retry.attempts })
    : t('troubleshooting.engramNotRetrying');
}

function Problems({ list, t }: { list: unknown; t: TFunction }) {
  const items = Array.isArray(list) ? list.filter((item): item is string => typeof item === 'string') : [];
  if (items.length === 0) {
    return null;
  }
  return (
    <Stack gap={2}>
      <Text size="sm" c="dimmed">{t('troubleshooting.engramProblems')}</Text>
      {items.map((item, index) => <Text key={index} size="sm" c="red" style={{ overflowWrap: 'anywhere' }}>{item}</Text>)}
    </Stack>
  );
}

function ComponentsSection({ section, t }: { section: unknown; t: TFunction }) {
  const components = asDict(section);
  const rows = components ? Object.entries(components) : [];
  return (
    <Panel title={t('troubleshooting.components')} failed={sectionFailed(section)}>
      {rows.length === 0 ? <Text size="sm" c="dimmed">{t('troubleshooting.dataMissing')}</Text> : null}
      <Stack gap="xs">
        {rows.map(([name, value]) => (
          <Row key={name} label={name} value={text(asDict(value)?.version)} mono t={t} />
        ))}
      </Stack>
    </Panel>
  );
}

function PendingSection({ status, t }: { status: unknown; t: TFunction }) {
  const doc = asDict(status);
  const failed = sectionFailed(status);
  const pending = asDict(doc?.pending);
  const apply = asDict(doc?.apply);
  const applyRecord = asDict(apply?.record);
  const applyUnit = asDict(apply?.unit);
  const pendingLabel = (value: unknown) => (value === true ? t('troubleshooting.pendingYes')
    : value === false ? t('troubleshooting.pendingNone') : t('troubleshooting.unknownValue'));
  return (
    <Panel title={t('troubleshooting.pending')} failed={failed}>
      <Stack gap="xs">
        <Row label={t('troubleshooting.pendingConfig')} value={pending ? pendingLabel(pending.config) : null} t={t} />
        <Row label={t('troubleshooting.pendingRoles')} value={pending ? pendingLabel(pending.roles) : null} t={t} />
        <Row label={t('troubleshooting.pendingProviders')} value={pending ? pendingLabel(pending.providers) : null} t={t} />
        <Row label={t('troubleshooting.applyUnit')} value={text(applyUnit?.state)} t={t} />
        <Row label={t('troubleshooting.applyRecord')} value={applyRecord ? (text(applyRecord.status) ?? t('troubleshooting.dataMissing')) : t('troubleshooting.applyNone')} t={t} />
      </Stack>
    </Panel>
  );
}

function ProjectsSection({ section, t }: { section: unknown; t: TFunction }) {
  const failed = sectionFailed(section);
  const rows = Array.isArray(section) ? section : [];
  return (
    <Panel title={t('troubleshooting.projects')} failed={failed}>
      {!failed && rows.length === 0 ? <Text size="sm" c="dimmed">{t('troubleshooting.projectsEmpty')}</Text> : null}
      {!failed && rows.length > 0 ? (
        <Table.ScrollContainer minWidth={320}>
          <Table verticalSpacing="xs">
            <Table.Tbody>
              {rows.map((entry, index) => {
                const row = asDict(entry) ?? {};
                const name = text(row.name) ?? t('troubleshooting.dataMissing');
                const recovery = asDict(row.recovery);
                const result = recoveryResult(recovery?.latest_result);
                const recoveryText = recovery === null || sectionFailed(recovery) ? t('troubleshooting.dataMissing')
                  : [recovery.pending === true ? t('troubleshooting.projectRecoveryPending') : null,
                    result ? t('troubleshooting.projectRecoveryResult', {
                      status: result.status, time: result.at ?? t('troubleshooting.unknownValue'), message: result.message,
                    }) : t('troubleshooting.projectRecoveryNone')].filter(Boolean).join(t('troubleshooting.separator'));
                return (
                  <Table.Tr key={`${name}-${index}`}>
                    <Table.Td><Text size="sm" fw={500}>{name}</Text></Table.Td>
                    <Table.Td>
                      {text(row.state) ? <ProjectState value={text(row.state) ?? ''} /> : <Text size="sm">{t('troubleshooting.dataMissing')}</Text>}
                    </Table.Td>
                    <Table.Td><Text size="sm" c="dimmed" style={{ overflowWrap: 'anywhere' }}>{recoveryText}</Text></Table.Td>
                    <Table.Td>
                      {text(row.name) ? (
                        <Anchor component={Link} to={`/projects/${encodeURIComponent(text(row.name) ?? '')}`} size="sm">
                          {t('troubleshooting.projectOpen')}
                        </Anchor>
                      ) : null}
                    </Table.Td>
                  </Table.Tr>
                );
              })}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      ) : null}
    </Panel>
  );
}

function LogsSection({ section, t }: { section: unknown; t: TFunction }) {
  const logs = asDict(section);
  const failed = sectionFailed(section);
  const available = bool(logs?.available);
  const items = Array.isArray(logs?.items) ? logs.items : [];
  return (
    <Panel title={t('troubleshooting.logs')} failed={failed}>
      <Stack gap="xs">
        {available === false ? (
          <Notice tone="warn">{t('troubleshooting.logsUnavailable', { reason: text(logs?.reason) ?? t('troubleshooting.unknownValue') })}</Notice>
        ) : null}
        {available === true && items.length === 0 ? <Text size="sm" c="dimmed">{t('troubleshooting.logsEmpty')}</Text> : null}
        {available === true ? <Text size="sm" c="dimmed">{t('troubleshooting.logsAvailable')}</Text> : null}
        {available === true && logs?.truncated === true ? <Text size="sm" c="dimmed">{t('troubleshooting.logsMore')}</Text> : null}
        {items.slice(0, 20).map((entry, index) => {
          const row = asDict(entry) ?? {};
          return (
            <Text key={index} size="xs" ff="monospace" style={{ overflowWrap: 'anywhere', whiteSpace: 'pre-wrap' }}>
              {text(row.source) ?? ''} {text(row.level) ?? ''} {text(row.message) ?? ''}
            </Text>
          );
        })}
        <Anchor component={Link} to="/logs" size="sm">{t('troubleshooting.logsOpen')}</Anchor>
      </Stack>
    </Panel>
  );
}
