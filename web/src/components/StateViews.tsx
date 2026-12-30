import { useEffect, useRef } from 'react';
import { Alert, Button, Center, Loader, Stack, Text } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { ApiError } from '../api/client';
import { errorText } from '../api/errors';
import { useRestartingNow } from '../api/applyState';
import { LIVE_POLL_MS } from '../api/queries';

/** The runtime-backed and memory reads an Apply restart makes answer 503 until the service is ready. */
export const STARTUP_CODES = new Set(['runtime_unavailable', 'runtime_not_ready', 'memory_unavailable']);

export function LoadingState() {
  const { t } = useTranslation();
  return (
    <Center py="xl" role="status">
      <Loader size="sm" aria-label={t('status.loading')} />
    </Center>
  );
}

export function EmptyState({ message }: { message: string }) {
  return (
    <Text c="dimmed" size="sm" py="md">
      {message}
    </Text>
  );
}

/** Calls `recheck` every LIVE_POLL_MS while `active` holds, so a view re-reads by itself until it is ready. */
export function useRecheckWhile(active: boolean, recheck?: () => void) {
  const recheckRef = useRef(recheck);
  recheckRef.current = recheck;
  useEffect(() => {
    if (!active) {
      return undefined;
    }
    const timer = setInterval(() => recheckRef.current?.(), LIVE_POLL_MS);
    return () => clearInterval(timer);
  }, [active]);
}

/**
 * True while an Apply restart makes a startup failure a wait: `startupFailure` (the caller's read failed because a
 * service is not ready yet) during a restart. While it is true, `onRetry` runs every LIVE_POLL_MS. Otherwise false, and
 * the caller shows its normal error.
 */
export function useRestartWait(startupFailure: boolean, onRetry?: () => void): boolean {
  const waiting = useRestartingNow() && startupFailure;
  useRecheckWhile(waiting, onRetry);
  return waiting;
}

/** The startup wait for a read's error: a runtime or memory 503 that clears once the service is ready. */
export function useStartupWait(error: unknown, onRetry?: () => void): boolean {
  return useRestartWait(error instanceof ApiError && STARTUP_CODES.has(error.code), onRetry);
}

/**
 * The error a query should keep showing. TanStack resets an errored query with no data to pending (error null) for
 * each refetch, so a recheck would drop a startup wait to a bare loader and unmount its recheck. While the query
 * refetches, the last startup error is held; any other error shows as is.
 */
export function useStartupError(query: {
  error: unknown; isError: boolean; isFetching: boolean; data: unknown;
}): unknown {
  const kept = useRef<unknown>(null);
  if (query.isError) {
    kept.current = query.error instanceof ApiError && STARTUP_CODES.has(query.error.code) ? query.error : null;
    return query.error;
  }
  // `isFetching`, not `isRefetching`: a refetch of an errored query with no data resets to pending, which makes
  // isRefetching false for the whole request. Only a fetch with no data to show holds the wait.
  if (query.isFetching && query.data === undefined) {
    return kept.current;
  }
  kept.current = null;
  return null;
}

/**
 * Error with a retry action. Shows the translated, actionable message for the failure.
 *
 * While an Apply restarts the services, a startup failure (runtime or memory not ready yet) shows a waiting message
 * and re-reads by itself (useStartupWait). Any other error, a failed Apply, or a restart past its bound shows the normal
 * alert, unchanged.
 */
export function ErrorState({ error, onRetry, title }: { error: unknown; onRetry?: () => void; title?: string }) {
  const { t } = useTranslation();
  const waiting = useStartupWait(error, onRetry);

  if (waiting && error instanceof ApiError) {
    const key = error.code === 'memory_unavailable' ? 'restart.memoryStarting' : 'restart.runtimeStarting';
    return (
      <Center py="xl" role="status">
        <Stack gap="xs" align="center">
          <Loader size="sm" aria-label={t('status.loading')} />
          <Text size="sm" c="dimmed" ta="center">{t(key)}</Text>
        </Stack>
      </Center>
    );
  }

  return (
    <Alert color="red" variant="light" title={title ?? t('error.title')} role="alert">
      <Stack gap="xs" align="flex-start">
        <Text size="sm">{errorText(error, t)}</Text>
        {onRetry && (
          <Button size="xs" variant="default" onClick={onRetry}>
            {t('action.retry')}
          </Button>
        )}
      </Stack>
    </Alert>
  );
}
