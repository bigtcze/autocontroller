import { useEffect, useState } from 'react';
import { Button, Group } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { errorText } from '../api/errors';
import { LIVE_POLL_MS, useApply, useStatus } from '../api/queries';
import { Notice } from './Notice';

/** Longest wait for an apply to clear the controller's pending flags before the notice stops watching. */
const APPLY_WAIT_MS = 10 * 60_000;

/** True when any pending flag (config, roles, providers) still reports a change to apply. */
export function anyPending(pending: Record<string, unknown> | undefined): boolean {
  return Object.values(pending ?? {}).some((value) => value === true);
}

/**
 * Apply for changes made outside the controller's current state. Shows the notice and Apply button while changes are
 * pending, then watches the status until the controller has taken them. Shared by Projects and Settings.
 */
export function ApplyBar({ csrfToken, changed, onApplied }: {
  csrfToken: string | null;
  changed: boolean;
  onApplied: () => void;
}) {
  const { t } = useTranslation();
  const apply = useApply(csrfToken);
  const [waiting, setWaiting] = useState(false);
  const [finished, setFinished] = useState(false);
  const status = useStatus({ refetchInterval: waiting ? LIVE_POLL_MS : false });
  const pending = anyPending(status.data?.pending);

  useEffect(() => {
    if (waiting && !pending) {
      setWaiting(false);
      setFinished(true);
    }
  }, [waiting, pending]);

  useEffect(() => {
    if (!waiting) {
      return undefined;
    }
    const timer = setTimeout(() => setWaiting(false), APPLY_WAIT_MS);
    return () => clearTimeout(timer);
  }, [waiting]);

  const needed = (changed || pending) && !waiting;

  return (
    <>
      {waiting ? <Notice tone="info">{t('projects.apply.running')}</Notice> : null}
      {needed ? (
        <Group justify="space-between">
          <Notice tone="warn">{t('projects.apply.needed')}</Notice>
          <Button size="xs" loading={apply.isPending} onClick={() => apply.mutate(undefined, {
            onSuccess: () => { setFinished(false); setWaiting(true); onApplied(); },
          })}>
            {t('projects.apply.button')}
          </Button>
        </Group>
      ) : null}
      {finished && !needed && !waiting ? <Notice tone="ok">{t('projects.apply.done')}</Notice> : null}
      {apply.isError ? <Notice tone="error">{errorText(apply.error, t)}</Notice> : null}
    </>
  );
}
