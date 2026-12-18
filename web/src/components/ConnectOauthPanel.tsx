import { useEffect, useState, type FormEvent } from 'react';
import { Anchor, Button, Stack, Text, TextInput, Title } from '@mantine/core';
import { useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { Notice } from './Notice';
import type { Provider, ProviderMethod, ProviderOauthStart } from '../api/client';
import { errorText } from '../api/errors';
import {
  invalidateProviders, oauthDeadlineMs, useCancelOauth, useCompleteOauth, useOauthStatus, useStartOauth,
} from '../api/queries';
import { ProviderFormFields } from './ProviderFormFields';
import { buildAnswer, formBlocker, initialAnswers, readFormFields, type FormAnswers, type FormValue } from './providerUtils';

/**
 * OAuth sign-in: start an attempt, show its link and instructions, poll until it is terminal (about every 2 s), and
 * finish with a pasted code or redirect URL when the server asks for one. Success is shown only once the server
 * reports `complete`. A device flow's user code is part of `instructions` and is shown as the server sent it.
 */
export function ConnectOauthPanel({ provider, method, index, csrfToken }: {
  provider: Provider;
  method: ProviderMethod;
  index: number;
  csrfToken: string | null;
}) {
  const { t } = useTranslation();
  const fields = readFormFields(method.form);
  const [answers, setAnswers] = useState<FormAnswers>(() => (fields ? initialAnswers(fields) : {}));
  const [attempt, setAttempt] = useState<ProviderOauthStart | null>(null);
  // The attempt's deadline (its expiry, or 15 minutes from the start when none is given). Polling stops at it, and a
  // timer marks the attempt expired then, so the panel does not wait on a poll that will never come.
  const [deadline, setDeadline] = useState<number | null>(null);
  const [timedOut, setTimedOut] = useState(false);
  const [paste, setPaste] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [completed, setCompleted] = useState(false);

  const start = useStartOauth(provider.id, csrfToken);
  const status = useOauthStatus(provider.id, attempt?.attempt_id ?? null, deadline);
  const complete = useCompleteOauth(provider.id, attempt?.attempt_id ?? '', csrfToken);
  const cancel = useCancelOauth(provider.id, attempt?.attempt_id ?? '', csrfToken);

  useEffect(() => {
    if (deadline === null) {
      return undefined;
    }
    let timer: ReturnType<typeof setTimeout> | undefined;
    // setTimeout is capped near 24 days and may fire early in practice, so the timer re-arms until the deadline passes.
    const check = () => {
      if (Date.now() >= deadline) {
        setTimedOut(true);
      } else {
        timer = setTimeout(check, Math.min(deadline - Date.now(), 60_000));
      }
    };
    check();
    return () => clearTimeout(timer);
  }, [deadline]);

  const terminal = status.data?.status;
  const queryClient = useQueryClient();
  useEffect(() => {
    if (terminal === 'complete') {
      // A device flow completes by polling alone, so the connection list is refreshed here too.
      setCompleted(true);
      setAttempt(null);
      setDeadline(null);
      invalidateProviders(queryClient);
    }
  }, [terminal, queryClient]);

  if (fields === null) {
    return <Notice tone="error">{t('providers.unsupportedForm')}</Notice>;
  }
  const blocker = formBlocker(fields, answers);

  const begin = () => {
    setError(null);
    setCompleted(false);
    start.mutate({ method: method.id ?? '', answer: buildAnswer(fields, answers) ?? null }, {
      onSuccess: (data) => {
        setTimedOut(false);
        setDeadline(oauthDeadlineMs(data.expires, Date.now()));
        setAttempt(data);
      },
      onError: (failure) => setError(errorText(failure, t)),
    });
  };

  const finish = (event: FormEvent) => {
    event.preventDefault();
    if (!attempt || paste.trim() === '') {
      return;
    }
    // The code is cleared only once the request settles, so a rejected code (422) stays in the field for correction.
    complete.mutate(paste.trim(), {
      onSuccess: () => {
        complete.reset();
        setPaste('');
        setError(null);
      },
      onError: (failure) => {
        complete.reset();
        setError(errorText(failure, t));
      },
    });
  };

  const stop = () => {
    if (!attempt) {
      return;
    }
    // The attempt is kept on failure, so the user can retry the cancel instead of losing track of a live attempt.
    cancel.mutate(undefined, {
      onSuccess: () => {
        setAttempt(null);
        setDeadline(null);
        setPaste('');
      },
      onError: (failure) => setError(errorText(failure, t)),
    });
  };

  const failureMessage = terminal === 'failed' ? (status.data?.message ?? '') : '';
  // Expired when the server says so, or the deadline has passed while the attempt is still pending (or unknown).
  const expired = terminal === 'expired' || (timedOut && (terminal === undefined || terminal === 'pending'));
  const pollFailed = status.isError;
  const waiting = attempt !== null && !expired && !pollFailed && terminal !== 'failed';

  return (
    <Stack gap="sm">
      <Title order={4} id={`method-oauth-${index}-title`}>{method.label ?? t('providers.oauthStart')}</Title>
      {error ? <Notice tone="error">{error}</Notice> : null}
      {completed ? <Notice tone="ok">{t('providers.oauthComplete')}</Notice> : null}
      {terminal === 'failed' ? <Notice tone="error">{t('providers.oauthFailed', { message: failureMessage })}</Notice> : null}
      {expired ? <Notice tone="warn">{t('providers.oauthExpired')}</Notice> : null}
      {pollFailed ? (
        <Stack gap="xs">
          <Notice tone="error">{errorText(status.error, t)}</Notice>
          <Button variant="default" style={{ alignSelf: 'flex-start' }} onClick={() => void status.refetch()}>
            {t('action.retry')}
          </Button>
        </Stack>
      ) : null}

      {attempt === null ? (
        <Stack gap="sm">
          {fields ? <ProviderFormFields fields={fields} answers={answers} disabled={start.isPending}
            onChange={(name: string, value: FormValue) => setAnswers((prev) => ({ ...prev, [name]: value }))} /> : null}
          <Button style={{ alignSelf: 'flex-start' }} onClick={begin} loading={start.isPending}
            disabled={blocker !== null || !method.id}>
            {t('providers.oauthStart')}
          </Button>
        </Stack>
      ) : (
        <Stack gap="sm">
          {attempt.url ? (
            <Anchor href={attempt.url} target="_blank" rel="noopener noreferrer">{t('providers.oauthOpen')}</Anchor>
          ) : null}
          {attempt.instructions ? <Text size="sm" style={{ whiteSpace: 'pre-line' }}>{attempt.instructions}</Text> : null}
          {waiting ? <Text size="sm" c="dimmed" role="status">{t('providers.oauthWaiting')}</Text> : null}
          {attempt.paste ? (
            <form onSubmit={finish} noValidate>
              <Stack gap="sm">
                <TextInput label={t('providers.oauthPasteLabel')} value={paste} autoComplete="off"
                  onChange={(event) => setPaste(event.currentTarget.value)} />
                <Button type="submit" loading={complete.isPending} disabled={paste.trim() === ''}>
                  {t('providers.oauthPasteSubmit')}
                </Button>
              </Stack>
            </form>
          ) : null}
          <Button variant="default" style={{ alignSelf: 'flex-start' }} onClick={stop} loading={cancel.isPending}>
            {t('providers.oauthCancel')}
          </Button>
        </Stack>
      )}
    </Stack>
  );
}
