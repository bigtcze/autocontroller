import type { ReactNode } from 'react';
import { Stack, Text } from '@mantine/core';
import type { TFunction } from 'i18next';
import { CircleHelp, CirclePlay, CircleX, Clock, TriangleAlert, type LucideIcon } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import type { Translations } from '../i18n/en';
import { Timestamp } from './PageLayout';
import classes from '../theme/console.module.css';

/** `ok` and `idle` are routine and stay quiet (a dot and text); the others are prominent and carry an icon. `waiting`
 * is a deliberate wait and `unknown` is missing evidence: both are outlined, so neither reads as idle. */
export type Tone = 'ok' | 'idle' | 'active' | 'waiting' | 'unknown' | 'attention' | 'danger';
const ICONS: Partial<Record<Tone, LucideIcon>> = {
  active: CirclePlay, waiting: Clock, unknown: CircleHelp, attention: TriangleAlert, danger: CircleX,
};
type StatusEntry = { tone: Tone; key: StatusKey };
type Label = 'Running' | 'Completed' | 'Failed' | 'Interrupted' | 'Unknown';
type StatusKey = `status.${keyof Translations['status']}` | `autocontroller.progress${Label}`
  | `memory.status${'Candidate' | 'Confirmed' | 'Shared' | 'Retired' | 'Unknown'}`;

// One table per backend value set (lifecycle.UNIT_ACTIVE_STATES, lifecycle.project_state, engram_diagnostics states).
// Anything not listed falls back to the raw backend value, so the UI never invents a state.
const UNIT: Record<string, StatusEntry> = {
  active: { tone: 'ok', key: 'status.unitActive' },
  activating: { tone: 'active', key: 'status.unitActivating' },
  reloading: { tone: 'active', key: 'status.unitActivating' },
  refreshing: { tone: 'active', key: 'status.unitActivating' },
  deactivating: { tone: 'active', key: 'status.unitActivating' },
  maintenance: { tone: 'active', key: 'status.unitActivating' },
  inactive: { tone: 'idle', key: 'status.unitInactive' },
  failed: { tone: 'danger', key: 'status.unitFailed' },
  unknown: { tone: 'idle', key: 'status.unknown' },
};

const PROJECT: Record<string, StatusEntry> = {
  RUNNING: { tone: 'active', key: 'status.projectRunning' },
  IDLE: { tone: 'idle', key: 'status.projectIdle' },
  DISABLED: { tone: 'idle', key: 'status.projectDisabled' },
  VERIFYING: { tone: 'active', key: 'status.projectVerifying' },
  RECOVERING: { tone: 'attention', key: 'status.projectRecovering' },
  RECOVERY_FAILED: { tone: 'danger', key: 'status.projectRecoveryFailed' },
  UNVERIFIED: { tone: 'attention', key: 'status.projectUnverified' },
  WAITING: { tone: 'attention', key: 'status.projectWaiting' },
  DUE: { tone: 'idle', key: 'status.projectDue' },
  unknown: { tone: 'unknown', key: 'status.unknown' },
};

const ENGRAM: Record<string, StatusEntry> = {
  healthy: { tone: 'ok', key: 'status.engramHealthy' },
  starting: { tone: 'active', key: 'status.engramStarting' },
  retrying: { tone: 'attention', key: 'status.engramRetrying' },
  unhealthy: { tone: 'danger', key: 'status.engramUnhealthy' },
  failed: { tone: 'danger', key: 'status.engramFailed' },
  stopped: { tone: 'idle', key: 'status.engramStopped' },
  unknown: { tone: 'idle', key: 'status.unknown' },
};

// The runtime's MCP server statuses (`GET mcp` status.status). `pending` and `needs_auth` are not failures.
const MCP: Record<string, StatusEntry> = {
  connected: { tone: 'ok', key: 'status.mcpConnected' },
  pending: { tone: 'active', key: 'status.mcpPending' },
  disabled: { tone: 'idle', key: 'status.mcpDisabled' },
  failed: { tone: 'danger', key: 'status.mcpFailed' },
  needs_auth: { tone: 'attention', key: 'status.mcpNeedsAuth' },
  unknown: { tone: 'idle', key: 'status.unknown' },
};

// A session: `active` while it runs, else the outcome the runtime reported, else `finished`.
const SESSION: Record<string, StatusEntry> = {
  active: { tone: 'active', key: 'status.sessionActive' },
  finished: { tone: 'idle', key: 'status.sessionFinished' },
  succeeded: { tone: 'ok', key: 'status.sessionSucceeded' },
  failed: { tone: 'danger', key: 'status.sessionFailed' },
  interrupted: { tone: 'attention', key: 'status.sessionInterrupted' },
};

// The controller's session execution states (storage_schema.EXECUTION_STATUS).
const EXECUTION: Record<string, StatusEntry> = {
  starting: { tone: 'active', key: 'status.executionStarting' },
  running: { tone: 'active', key: 'status.executionRunning' },
  resuming: { tone: 'active', key: 'status.executionResuming' },
  'adopted-active': { tone: 'active', key: 'status.executionAdopted' },
  settled: { tone: 'idle', key: 'status.executionSettled' },
  stopped: { tone: 'idle', key: 'status.executionStopped' },
  unstarted: { tone: 'idle', key: 'status.executionUnstarted' },
};

const MEMORY: Record<string, StatusEntry> = {
  candidate: { tone: 'idle', key: 'memory.statusCandidate' },
  confirmed: { tone: 'ok', key: 'memory.statusConfirmed' },
  shared: { tone: 'ok', key: 'memory.statusShared' },
  retired: { tone: 'idle', key: 'memory.statusRetired' },
  unknown: { tone: 'idle', key: 'memory.statusUnknown' },
};

// The last AutoController update or rollback (api/updatesView.progressState).
const PROGRESS: Record<string, StatusEntry> = {
  running: { tone: 'active', key: 'autocontroller.progressRunning' },
  completed: { tone: 'ok', key: 'autocontroller.progressCompleted' },
  failed: { tone: 'danger', key: 'autocontroller.progressFailed' },
  interrupted: { tone: 'attention', key: 'autocontroller.progressInterrupted' },
  unknown: { tone: 'idle', key: 'autocontroller.progressUnknown' },
};

// Controller and runtime health (status.health): green only for evidence of a live, responsive process.
const HEALTH: Record<string, StatusEntry> = {
  healthy: { tone: 'ok', key: 'status.healthHealthy' },
  unhealthy: { tone: 'danger', key: 'status.healthUnhealthy' },
  unknown: { tone: 'idle', key: 'status.healthUnknown' },
};

// The release coordinator's persisted phases (controller_release.py).
const RELEASE: Record<string, StatusEntry> = {
  create: { tone: 'active', key: 'status.releaseCreate' },
  prepare: { tone: 'active', key: 'status.releasePrepare' },
  qualify: { tone: 'active', key: 'status.releaseQualify' },
  approval: { tone: 'attention', key: 'status.releaseApproval' },
  publish: { tone: 'active', key: 'status.releasePublish' },
  verify: { tone: 'active', key: 'status.releaseVerify' },
};

const TABLES = {
  unit: UNIT, project: PROJECT, engram: ENGRAM, mcp: MCP, health: HEALTH, release: RELEASE, session: SESSION,
  execution: EXECUTION, memory: MEMORY, progress: PROGRESS,
} as const;

export type StatusKind = keyof typeof TABLES;

/** The table entry for a backend value: own keys only, so `constructor` or `__proto__` is an unknown value. */
function entryOf(kind: StatusKind, value: string): StatusEntry | undefined {
  const table: Record<string, StatusEntry> = TABLES[kind];
  return Object.hasOwn(table, value) ? table[value] : undefined;
}

const STAMP = /(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)/;

/**
 * A project state as code label plus its detail (e.g. "WAITING until …", "(reason)"). The code is split off the
 * backend text; the detail is shown whole beside it (its UTC stamps as local time), so every project view reads the
 * state the same way.
 */
export function ProjectState({ value }: { value: string }) {
  const code = value.split(' ')[0];
  const detail = value.includes(' ') ? value.slice(value.indexOf(' ') + 1) : null;
  return (
    <Stack gap={2} align="flex-start">
      <StatusBadge kind="project" value={code} />
      {detail ? (
        <Text size="xs" c="dimmed" maw="24rem">
          {detail.split(STAMP).map((part, index) => (index % 2 ? <Timestamp key={index} value={part} /> : part))}
        </Text>
      ) : null}
    </Stack>
  );
}

/** One status label: the words and the dot or icon carry the meaning, colour only adds to it. Use `StatusBadge` for
 * a backend value set; this is for a state the page derives itself. */
export function StatusLabel({ tone, raw, children }: { tone: Tone; raw?: boolean; children: ReactNode }) {
  const Icon = ICONS[tone];
  return (
    <span className={classes.status} data-tone={tone} data-raw={raw || undefined}>
      {Icon ? <Icon size={13} aria-hidden="true" /> : <span className={classes.dot} aria-hidden="true" />}
      {children}
    </span>
  );
}

/** The translated label for a backend value, from the same table as `StatusBadge`. Unknown codes return the value. */
export function statusLabel(kind: StatusKind, value: string, t: TFunction): string {
  const entry = entryOf(kind, value);
  return entry ? t(entry.key) : value;
}

/** A translated status label for a backend value. Unknown codes show the backend value verbatim. */
export function StatusBadge({ kind, value }: { kind: StatusKind; value: string }) {
  const { t } = useTranslation();
  const entry = entryOf(kind, value);
  return <StatusLabel tone={entry?.tone ?? 'idle'} raw={!entry}>{entry ? t(entry.key) : value}</StatusLabel>;
}
