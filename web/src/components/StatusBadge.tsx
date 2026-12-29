import { Badge, Stack, Text } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import type { Translations } from '../i18n/en';

type Tone = 'green' | 'red' | 'yellow' | 'gray';
type StatusEntry = { tone: Tone; key: StatusKey };
type StatusKey = `status.${keyof Translations['status']}`;

// One table per backend value set (lifecycle.UNIT_ACTIVE_STATES, lifecycle.project_state, engram_diagnostics states).
// Anything not listed falls back to the raw backend value, so the UI never invents a state.
const UNIT: Record<string, StatusEntry> = {
  active: { tone: 'green', key: 'status.unitActive' },
  activating: { tone: 'yellow', key: 'status.unitActivating' },
  reloading: { tone: 'yellow', key: 'status.unitActivating' },
  refreshing: { tone: 'yellow', key: 'status.unitActivating' },
  deactivating: { tone: 'yellow', key: 'status.unitActivating' },
  maintenance: { tone: 'yellow', key: 'status.unitActivating' },
  inactive: { tone: 'gray', key: 'status.unitInactive' },
  failed: { tone: 'red', key: 'status.unitFailed' },
  unknown: { tone: 'gray', key: 'status.unknown' },
};

const PROJECT: Record<string, StatusEntry> = {
  RUNNING: { tone: 'green', key: 'status.projectRunning' },
  IDLE: { tone: 'gray', key: 'status.projectIdle' },
  DISABLED: { tone: 'gray', key: 'status.projectDisabled' },
  VERIFYING: { tone: 'yellow', key: 'status.projectVerifying' },
  RECOVERING: { tone: 'yellow', key: 'status.projectRecovering' },
  RECOVERY_FAILED: { tone: 'red', key: 'status.projectRecoveryFailed' },
  UNVERIFIED: { tone: 'yellow', key: 'status.projectUnverified' },
  WAITING: { tone: 'yellow', key: 'status.projectWaiting' },
  DUE: { tone: 'yellow', key: 'status.projectDue' },
  unknown: { tone: 'gray', key: 'status.unknown' },
};

const ENGRAM: Record<string, StatusEntry> = {
  healthy: { tone: 'green', key: 'status.engramHealthy' },
  starting: { tone: 'yellow', key: 'status.engramStarting' },
  retrying: { tone: 'yellow', key: 'status.engramRetrying' },
  unhealthy: { tone: 'red', key: 'status.engramUnhealthy' },
  failed: { tone: 'red', key: 'status.engramFailed' },
  stopped: { tone: 'gray', key: 'status.engramStopped' },
  unknown: { tone: 'gray', key: 'status.unknown' },
};

// The runtime's MCP server statuses (`GET mcp` status.status). `pending` and `needs_auth` are not failures.
const MCP: Record<string, StatusEntry> = {
  connected: { tone: 'green', key: 'status.mcpConnected' },
  pending: { tone: 'yellow', key: 'status.mcpPending' },
  disabled: { tone: 'gray', key: 'status.mcpDisabled' },
  failed: { tone: 'red', key: 'status.mcpFailed' },
  needs_auth: { tone: 'yellow', key: 'status.mcpNeedsAuth' },
};

// Controller and runtime health (status.health): green only for evidence of a live, responsive process.
const HEALTH: Record<string, StatusEntry> = {
  healthy: { tone: 'green', key: 'status.healthHealthy' },
  unhealthy: { tone: 'red', key: 'status.healthUnhealthy' },
  unknown: { tone: 'gray', key: 'status.healthUnknown' },
};

const TABLES = { unit: UNIT, project: PROJECT, engram: ENGRAM, mcp: MCP, health: HEALTH } as const;

export type StatusKind = keyof typeof TABLES;

/** True when StatusBadge shows a translated label for `value` (not the raw backend text). */
export function isKnownStatus(kind: StatusKind, value: string): boolean {
  return Object.hasOwn(TABLES[kind], value);
}

/**
 * A project state as code badge plus its detail (e.g. "WAITING until …", "(reason)"). The code is split off the
 * backend text; the detail is shown whole beside it, so every project view reads the state the same way.
 */
export function ProjectState({ value }: { value: string }) {
  const code = value.split(' ')[0];
  const detail = value.includes(' ') ? value.slice(value.indexOf(' ') + 1) : null;
  return (
    <Stack gap={2} align="flex-start">
      <StatusBadge kind="project" value={code} />
      {detail ? <Text size="xs" c="dimmed">{detail}</Text> : null}
    </Stack>
  );
}

/** A translated status label with a restrained colour. Unknown codes show the backend value verbatim. */
export function StatusBadge({ kind, value }: { kind: StatusKind; value: string }) {
  const { t } = useTranslation();
  const entry = TABLES[kind][value];
  // Project states can carry detail ("WAITING until …"); those are shown as-is in gray.
  return (
    <Badge color={entry?.tone ?? 'gray'} variant="light" radius="sm">
      {entry ? t(entry.key) : value}
    </Badge>
  );
}
