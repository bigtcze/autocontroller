import { useState, type FormEvent } from 'react';
import { Alert, Button, PasswordInput, Stack } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { usePasswordChange, useSession } from '../api/queries';
import { errorText } from '../api/errors';
import { MIN_PASSWORD } from '../api/limits';
import { PageHeader } from '../components/PageLayout';

export function PasswordPage() {
  const { t } = useTranslation();
  const session = useSession();
  const change = usePasswordChange(session.data?.csrf_token ?? null);
  const [current, setCurrent] = useState('');
  const [next, setNext] = useState('');
  const [confirm, setConfirm] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState(false);

  const submit = (event: FormEvent) => {
    event.preventDefault();
    setDone(false);
    if (!current) {
      setError(t('error.passwordRequired'));
      return;
    }
    if (next.length < MIN_PASSWORD) {
      setError(t('error.passwordTooShort', { min: MIN_PASSWORD }));
      return;
    }
    if (next !== confirm) {
      setError(t('error.passwordMismatch'));
      return;
    }
    setError(null);
    change.mutate({ current_password: current, new_password: next }, {
      onSuccess: () => {
        setDone(true);
        setCurrent('');
        setNext('');
        setConfirm('');
      },
      onError: (failure) => setError(errorText(failure, t)),
    });
  };

  return (
    <Stack gap="lg">
      <PageHeader title={t('password.title')} />
      <form onSubmit={submit} noValidate aria-label={t('password.title')} style={{ maxWidth: '28rem' }}>
        <Stack gap="md">
          {error && <Alert color="red" variant="light" role="alert">{error}</Alert>}
          {done && <Alert color="green" variant="light" role="status">{t('password.done')}</Alert>}
          <PasswordInput label={t('password.current')} value={current} autoComplete="current-password"
            onChange={(event) => setCurrent(event.currentTarget.value)} required />
          <PasswordInput label={t('password.next')} description={t('setup.passwordHint', { min: MIN_PASSWORD })} value={next}
            autoComplete="new-password"
            onChange={(event) => setNext(event.currentTarget.value)} required />
          <PasswordInput label={t('password.confirm')} value={confirm} autoComplete="new-password"
            onChange={(event) => setConfirm(event.currentTarget.value)} required />
          <Button type="submit" loading={change.isPending} style={{ alignSelf: 'flex-start' }}>{t('action.changePassword')}</Button>
        </Stack>
      </form>
    </Stack>
  );
}
