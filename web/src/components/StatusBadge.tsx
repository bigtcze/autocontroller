import { Stack, Text } from '@mantine/core';
import { CirclePlay, CircleX, TriangleAlert, type LucideIcon } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import type { Translations } from '../i18n/en';
import classes from '../theme/console.module.css';

/** `ok` and `idle` are routine and stay quiet (a dot and text); the others are prominent and carry an icon. */
type Tone = 'ok' | 'idle' | 'active' | 'attention' | 'danger';
const ICONS: Partial<Record<Tone, LucideIcon>> = { active: CirclePlay, attention: TriangleAlert, danger: CircleX };
type StatusEntry = { tone: Tone; key: StatusKey };
type StatusKey = `status.${keyof Translations['status']}`;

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
  unknown: { tone: 'idle', key: 'status.unknown' },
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

const TABLES = { unit: UNIT, project: PROJECT, engram: ENGRAM, mcp: MCP, health: HEALTH, release: RELEASE } as const;

export type StatusKind = keyof typeof TABLES;

/**
 * A project state as code label plus its detail (e.g. "WAITING until …", "(reason)"). The code is split off the
 * backend text; the detail is shown whole beside it, so every project view reads the state the same way.
 */
export function ProjectState({ value }: { value: string }) {
  const code = value.split(' ')[0];
  const detail = value.includes(' ') ? value.slice(value.indexOf(' ') + 1) : null;
  return (
    <Stack gap={2} align="flex-start">
      <StatusBadge kind="project" value={code} />
      {detail ? <Text size="xs" c="dimmed" maw="24rem">{detail}</Text> : null}
    </Stack>
  );
}

/** A translated status label; the words and the dot or icon carry the meaning, colour only adds to it. Unknown codes
 * show the backend value verbatim. */
export function StatusBadge({ kind, value }: { kind: StatusKind; value: string }) {
  const { t } = useTranslation();
  const entry = TABLES[kind][value];
  const tone = entry?.tone ?? 'idle';
  const Icon = ICONS[tone];
  return (
    <span className={classes.status} data-tone={tone} data-raw={entry ? undefined : true}>
      {Icon ? <Icon size={13} aria-hidden="true" /> : <span className={classes.dot} aria-hidden="true" />}
      {entry ? t(entry.key) : value}
    </span>
  );
}
