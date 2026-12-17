import { useState, type FormEvent } from 'react';
import { Button, PasswordInput, Stack, TextInput, Title } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import type { Provider, ProviderMethod } from '../api/client';
import { errorText } from '../api/errors';
import { useConnectExternal, useConnectKey } from '../api/queries';
import { Notice } from './Notice';
import { ProviderFormFields } from './ProviderFormFields';
import { buildAnswer, formBlocker, initialAnswers, readFormFields, type FormAnswers, type FormValue } from './providerUtils';

/**
 * One form for the two methods that submit at once: an API key (`key`, a password input, cleared on every outcome) and
 * an external sign-in (`external`, for example an AWS profile). They share the fields, the answer and the submit shell.
 * The key is sent once, is never kept in React state after the submit, and the mutation is created with gcTime 0.
 * Reusable by the setup wizard (#126).
 */
export function ProviderMethodForm({ provider, method, index, csrfToken }: {
  provider: Provider;
  method: ProviderMethod;
  index: number;
  csrfToken: string | null;
}) {
  const { t } = useTranslation();
  const isKey = method.type === 'key';
  const keyConnect = useConnectKey(provider.id, csrfToken);
  const externalConnect = useConnectExternal(provider.id, csrfToken);
  const pending = isKey ? keyConnect.isPending : externalConnect.isPending;
  const fields = readFormFields(method.form);
  const [key, setKey] = useState('');
  const [label, setLabel] = useState('');
  const [answers, setAnswers] = useState<FormAnswers>(() => (fields ? initialAnswers(fields) : {}));
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const domId = `method-${method.type}-${index}`;

  if (fields === null) {
    return <Notice tone="error">{t('providers.unsupportedForm')}</Notice>;
  }

  const blocker = formBlocker(fields, answers);
  const canSubmit = (!isKey || key.trim() !== '') && blocker === null && (isKey || Boolean(method.id));

  const onOutcome = (succeeded: boolean, failure?: unknown) => {
    setMessage(succeeded ? t(isKey ? 'providers.keySaved' : 'providers.externalDone') : null);
    setError(succeeded ? null : errorText(failure, t));
  };

  const submit = (event?: FormEvent) => {
    event?.preventDefault();
    if (!canSubmit) {
      return;
    }
    const answer = buildAnswer(fields, answers) ?? null;
    setMessage(null);
    setError(null);
    if (isKey) {
      // The field is cleared before the request leaves, so the secret is not left in the DOM whatever the outcome.
      const secret = key.trim();
      setKey('');
      keyConnect.mutate({ key: secret, label: label.trim() || null, answer }, {
        onSuccess: () => { keyConnect.reset(); onOutcome(true); },
        onError: (failure) => { keyConnect.reset(); onOutcome(false, failure); },
      });
    } else {
      externalConnect.mutate({ method: method.id ?? '', answer }, {
        onSuccess: () => onOutcome(true),
        onError: (failure) => onOutcome(false, failure),
      });
    }
  };

  return (
    <form onSubmit={submit} noValidate aria-labelledby={`${domId}-title`}>
      <Stack gap="sm">
        <Title order={4} id={`${domId}-title`}>
          {isKey ? t('providers.connectKey') : (method.label ?? t('providers.externalConnect'))}
        </Title>
        {message ? <Notice tone="ok">{message}</Notice> : null}
        {error ? <Notice tone="error">{error}</Notice> : null}
        {isKey ? (
          <>
            <PasswordInput id={`${domId}-key`} label={t('providers.key')} value={key} autoComplete="off" required
              onChange={(event) => setKey(event.currentTarget.value)} />
            <TextInput id={`${domId}-label`} label={t('providers.keyLabel')} value={label}
              onChange={(event) => setLabel(event.currentTarget.value)} />
          </>
        ) : null}
        <ProviderFormFields fields={fields} answers={answers} disabled={pending}
          onChange={(name: string, value: FormValue) => setAnswers((prev) => ({ ...prev, [name]: value }))} />
        {blocker === 'unsupported' ? <Notice tone="error">{t('providers.unsupportedForm')}</Notice> : null}
        <Button type={isKey ? 'submit' : 'button'} onClick={isKey ? undefined : () => submit()}
          style={isKey ? undefined : { alignSelf: 'flex-start' }} loading={pending} disabled={!canSubmit}>
          {isKey ? t('providers.keySubmit') : t('providers.externalConnect')}
        </Button>
      </Stack>
    </form>
  );
}
