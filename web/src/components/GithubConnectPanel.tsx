import { useEffect, useRef, useState } from 'react';
import { Anchor, Button, CopyButton, Group, Stack, Text } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { useQueryClient } from '@tanstack/react-query';
import { errorText } from '../api/errors';
import { githubUrl } from '../api/githubUrl';
import { queryKeys, useCancelGithubConnect, useGithub, useGithubAttempt, useStartGithubConnect } from '../api/queries';
import { ErrorState, LoadingState } from './StateViews';
import { Notice } from './Notice';

type Device = { attemptId: string; code: string; url: string };
type Finished = (result: string, message: string | null) => void;

/**
 * GitHub sign-in for the console: the account state, and the device-code flow when it is not connected. The device
 * code is shown with copy and an "open GitHub" link; the attempt is polled until it leaves `pending`. Standalone for
 * reuse by the setup wizard (#126): it needs only the CSRF token.
 */
export function GithubConnectPanel({ csrfToken }: { csrfToken: string | null }) {
  const { t } = useTranslation();
  const github = useGithub();
  const start = useStartGithubConnect(csrfToken);
  const [device, setDevice] = useState<Device | null>(null);
  const [outcome, setOutcome] = useState<{ tone: 'error' | 'info'; text: string } | null>(null);

  if (github.isPending) {
    return <LoadingState />;
  }
  if (github.isError) {
    return <ErrorState error={github.error} onRetry={() => void github.refetch()} />;
  }
  const status = github.data;

  const connect = () => {
    setOutcome(null);
    start.mutate(undefined, {
      onSuccess: (data) => {
        if (data.attempt_id && data.code && data.url) {
          setDevice({ attemptId: data.attempt_id, code: data.code, url: data.url });
        }
      },
      onError: (failure) => setOutcome({ tone: 'error', text: errorText(failure, t) }),
    });
  };

  const finished: Finished = (result, message) => {
    setDevice(null);
    if (result === 'failed') {
      setOutcome({ tone: 'error', text: t('github.failed', { message: message ?? '' }) });
    } else if (result === 'expired') {
      setOutcome({ tone: 'error', text: t('github.expired') });
    } else if (result === 'cancelled') {
      setOutcome({ tone: 'info', text: t('github.cancelled') });
    }
  };

  return (
    <Stack gap="md">
      <Text size="sm" c="dimmed">{t('github.intro')}</Text>
      {status.token_env ? <Notice tone="warn">{t('github.tokenEnv')}</Notice> : null}
      {status.logged_in && status.ok ? <Notice tone="ok">{t('github.connected')}</Notice> : null}
      {status.logged_in && !status.ok ? (
        <Notice tone="warn">{t('github.missingScopes', { scopes: status.missing_scopes.join(', ') })}</Notice>
      ) : null}
      {!status.logged_in ? <Text size="sm">{t('github.notConnected')}</Text> : null}
      {outcome ? <Notice tone={outcome.tone}>{outcome.text}</Notice> : null}
      {start.isError ? <Notice tone="error">{errorText(start.error, t)}</Notice> : null}
      {device ? <DeviceCodeStep key={device.attemptId} {...device} csrfToken={csrfToken} onFinished={finished} /> : null}
      {!device && !status.ok && !status.token_env ? (
        <Group>
          <Button onClick={connect} loading={start.isPending}>{t('github.connect')}</Button>
        </Group>
      ) : null}
    </Stack>
  );
}

/** The pending device sign-in: the code, copy, the GitHub link, polling and cancel. */
function DeviceCodeStep({ attemptId, code, url, csrfToken, onFinished }: Device & {
  csrfToken: string | null;
  onFinished: Finished;
}) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const attempt = useGithubAttempt(attemptId);
  const cancel = useCancelGithubConnect(attemptId, csrfToken);
  const [cancelError, setCancelError] = useState<string | null>(null);
  const result = attempt.data?.status;
  const message = attempt.data?.message ?? null;
  // Kept in a ref so the effect reads the latest callback without re-running on each render.
  const finishedRef = useRef(onFinished);
  finishedRef.current = onFinished;

  // The GitHub status is refetched here, once the attempt has left `pending`. The poll query itself stays read-only.
  useEffect(() => {
    if (result && result !== 'pending') {
      if (result === 'completed') {
        void queryClient.invalidateQueries({ queryKey: queryKeys.github });
      }
      finishedRef.current(result, message);
    }
  }, [result, message, queryClient]);

  return (
    <Stack gap="sm">
      <Text size="sm">{t('github.codeHint')}</Text>
      <Text fz="xl" fw={700} ff="monospace" style={{ letterSpacing: '0.15em' }} aria-label={t('github.codeLabel')}>
        {code}
      </Text>
      <Group gap="sm">
        <CopyButton value={code}>
          {({ copied, copy }) => (
            <Button size="xs" variant="default" onClick={copy}>{copied ? t('github.copied') : t('github.copyCode')}</Button>
          )}
        </CopyButton>
        {githubUrl(url) ? (
          <Anchor href={githubUrl(url)} target="_blank" rel="noopener noreferrer" size="sm">{t('github.openGithub')}</Anchor>
        ) : null}
      </Group>
      <Text size="sm" c="dimmed">{t('github.waiting')}</Text>
      {attempt.isError ? <Notice tone="error">{errorText(attempt.error, t)}</Notice> : null}
      {cancelError ? <Notice tone="error">{cancelError}</Notice> : null}
      <Group>
        <Button size="xs" variant="default" loading={cancel.isPending}
          onClick={() => {
            setCancelError(null);
            cancel.mutate(undefined, {
              onSuccess: () => onFinished('cancelled', null),
              onError: (failure) => setCancelError(errorText(failure, t)),
            });
          }}>
          {t('github.cancel')}
        </Button>
      </Group>
    </Stack>
  );
}
