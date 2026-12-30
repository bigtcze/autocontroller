import { useEffect, useRef, useState } from 'react';
import { Alert, Button, Center, Loader, Stack, Text } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { ApiError } from '../api/client';
import { errorText } from '../api/errors';
import { useStartupWaiting } from '../api/applyState';
import { LIVE_POLL_MS, STARTUP_CODES } from '../api/queries';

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

/**
 * Calls `recheck` every LIVE_POLL_MS while `active` holds, so a view re-reads by itself until it is ready. The caller's
 * `recheck` is a refetch, which TanStack cancels by default: a slow answer would be aborted every 2 s and never arrive.
 * So this hook never runs a recheck while a previous one is still in flight, and callers need no option of their own.
 */
export function useRecheckWhile(active: boolean, recheck?: () => Promise<unknown> | void) {
  const recheckRef = useRef(recheck);
  recheckRef.current = recheck;
  const inFlight = useRef(false);
  useEffect(() => {
    if (!active) {
      return undefined;
    }
    const timer = setInterval(() => {
      // A recheck is skipped while a previous one is in flight: the refetch is not cancelled by the next tick.
      if (inFlight.current) {
        return;
      }
      inFlight.current = true;
      void Promise.resolve(recheckRef.current?.()).finally(() => {
        inFlight.current = false;
      });
    }, LIVE_POLL_MS);
    return () => clearInterval(timer);
  }, [active]);
}

/**
 * True while a startup failure with `code` is an Apply restart the view should wait for (see startupWaiting). `code`
 * is null when the failure is not a startup code. While it is true, `onRetry` runs every LIVE_POLL_MS. Otherwise false,
 * and the caller shows its normal error.
 */
export function useRestartWait(code: string | null, onRetry?: () => Promise<unknown> | void): boolean {
  const waiting = useStartupWaiting(code);
  useRecheckWhile(waiting, onRetry);
  // When the wait ends (the services report ready), the page still holds the old 503 until one more read answers. That
  // read runs at once, and the waiting line stays until it settles, so the page never flashes its error in between.
  const [previous, setPrevious] = useState(waiting);
  const [settling, setSettling] = useState(false);
  // State adjusted during render (not in an effect), so the paint that drops the wait still shows the waiting line.
  // With no startup code left (the read succeeded, or failed for another reason) there is nothing to settle.
  if (previous !== waiting) {
    setPrevious(waiting);
    setSettling(previous && code !== null);
  } else if (settling && code === null) {
    setSettling(false);
  }
  const recheckRef = useRef(onRetry);
  recheckRef.current = onRetry;
  useEffect(() => {
    if (!settling) {
      return undefined;
    }
    let current = true;
    // Twice: with no data, refetch() joins a request already in flight, which may have been refused before the services
    // were ready. The second read starts after it. A page that loaded on the first one has unmounted this by then.
    void Promise.resolve(recheckRef.current?.())
      .then(() => (current ? recheckRef.current?.() : undefined))
      .finally(() => {
        if (current) {
          setSettling(false);
        }
      });
    return () => {
      current = false;
    };
  }, [settling]);
  return waiting || (settling && code !== null);
}

/** The startup wait for a read's error: a runtime or memory 503 that clears once the service is ready. */
export function useStartupWait(error: unknown, onRetry?: () => Promise<unknown> | void): boolean {
  return useRestartWait(error instanceof ApiError && STARTUP_CODES.has(error.code) ? error.code : null, onRetry);
}

/**
 * Error with a retry action. Shows the translated, actionable message for the failure.
 *
 * While an Apply restarts the services, a startup failure (runtime or memory not ready yet) shows a waiting message
 * and re-reads by itself (useStartupWait). Any other error, a failed Apply, or a restart past its bound shows the normal
 * alert, unchanged.
 */
export function ErrorState({ error, onRetry, title }: {
  error: unknown; onRetry?: () => Promise<unknown> | void; title?: string;
}) {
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
          <Button size="xs" variant="default" onClick={() => void onRetry()}>
            {t('action.retry')}
          </Button>
        )}
      </Stack>
    </Alert>
  );
}
