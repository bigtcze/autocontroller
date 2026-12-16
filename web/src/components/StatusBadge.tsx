import { Badge } from '@mantine/core';
import { useTranslation } from 'react-i18next';

type Tone = 'green' | 'red' | 'yellow' | 'gray';

// Known backend values only (lifecycle.UNIT_ACTIVE_STATES, lifecycle.project_state, engram_diagnostics states).
// Anything else falls back to the raw value, so the UI never invents a state.
const UNIT_TONE: Record<string, Tone> = {
  active: 'green',
  activating: 'yellow',
  reloading: 'yellow',
  refreshing: 'yellow',
  deactivating: 'yellow',
  maintenance: 'yellow',
  inactive: 'gray',
  failed: 'red',
};

const UNIT_KEY: Record<string, 'status.unitActive' | 'status.unitActivating' | 'status.unitInactive' |
  'status.unitFailed' | 'status.unknown'> = {
  unknown: 'status.unknown',
  active: 'status.unitActive',
  activating: 'status.unitActivating',
  reloading: 'status.unitActivating',
  refreshing: 'status.unitActivating',
  deactivating: 'status.unitActivating',
  maintenance: 'status.unitActivating',
  inactive: 'status.unitInactive',
  failed: 'status.unitFailed',
};

const PROJECT_TONE: Record<string, Tone> = {
  unknown: 'gray',
  RUNNING: 'green',
  IDLE: 'gray',
  DISABLED: 'gray',
  VERIFYING: 'yellow',
  RECOVERING: 'yellow',
  DUE: 'yellow',
};

const PROJECT_KEY: Record<string, 'status.projectRunning' | 'status.projectIdle' | 'status.projectDisabled' |
  'status.projectVerifying' | 'status.projectRecovering' | 'status.projectDue' | 'status.unknown'> = {
  unknown: 'status.unknown',
  RUNNING: 'status.projectRunning',
  IDLE: 'status.projectIdle',
  DISABLED: 'status.projectDisabled',
  VERIFYING: 'status.projectVerifying',
  RECOVERING: 'status.projectRecovering',
  DUE: 'status.projectDue',
};

const ENGRAM_TONE: Record<string, Tone> = {
  healthy: 'green',
  starting: 'yellow',
  retrying: 'yellow',
  unhealthy: 'red',
  failed: 'red',
  stopped: 'gray',
  unknown: 'gray',
};

const ENGRAM_KEY: Record<string, 'status.engramHealthy' | 'status.engramStarting' | 'status.engramRetrying' |
  'status.engramUnhealthy' | 'status.engramFailed' | 'status.engramStopped' | 'status.unknown'> = {
  healthy: 'status.engramHealthy',
  starting: 'status.engramStarting',
  retrying: 'status.engramRetrying',
  unhealthy: 'status.engramUnhealthy',
  failed: 'status.engramFailed',
  stopped: 'status.engramStopped',
  unknown: 'status.unknown',
};

export type StatusKind = 'unit' | 'project' | 'engram';

/** A translated status label with a restrained colour. Unknown codes show the backend value verbatim. */
export function StatusBadge({ kind, value }: { kind: StatusKind; value: string }) {
  const { t } = useTranslation();
  const tone = (kind === 'unit' ? UNIT_TONE : kind === 'project' ? PROJECT_TONE : ENGRAM_TONE)[value];
  const key = (kind === 'unit' ? UNIT_KEY : kind === 'project' ? PROJECT_KEY : ENGRAM_KEY)[value];
  // Project states can carry detail ("WAITING until …"); those are shown as-is in gray.
  const label = key ? t(key) : value;
  return (
    <Badge color={tone ?? 'gray'} variant="light" radius="sm">
      {label}
    </Badge>
  );
}
