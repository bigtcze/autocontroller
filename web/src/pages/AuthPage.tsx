import { useState, type FormEvent } from 'react';
import { Alert, Button, Card, Center, Stack, Text, TextInput, PasswordInput, Title } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router';
import { useLogin, useSetup } from '../api/queries';
import { errorText } from '../api/errors';
import { MIN_PASSWORD } from '../api/limits';

/** First-run setup (token + new password) or login. Both are needed before the console is reachable. */
export function AuthPage({ mode }: { mode: 'setup' | 'login' }) {
  const { t } = useTranslation();
  return (
    <Center mih="100vh" p="md">
      <Stack gap="sm" w="100%" maw={420}>
        <Text fw={600} size="sm" c="dimmed" ta="center">{t('app.name')}</Text>
        <Card withBorder padding="lg" radius="md">
          {mode === 'setup' ? <SetupForm /> : <LoginForm />}
        </Card>
      </Stack>
    </Center>
  );
}

function LoginForm() {
  const { t } = useTranslation();
  const login = useLogin();
  const [password, setPassword] = useState('');
  const [error, setError] = useState<string | null>(null);

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (!password) {
      setError(t('error.passwordRequired'));
      return;
    }
    setError(null);
    login.mutate(password, {
      onError: (failure) => setError(errorText(failure, t)),
    });
  };

  return (
    <form onSubmit={submit} noValidate aria-labelledby="auth-title">
      <Stack gap="md">
        <Title order={2} id="auth-title">{t('login.title')}</Title>
        <Text c="dimmed" size="sm">{t('login.intro')}</Text>
        {error && <Alert color="red" variant="light" role="alert">{error}</Alert>}
        <PasswordInput label={t('login.password')} value={password} autoComplete="current-password"
          onChange={(event) => setPassword(event.currentTarget.value)} required />
        <Button type="submit" loading={login.isPending}>{t('login.submit')}</Button>
      </Stack>
    </form>
  );
}

function SetupForm() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const setup = useSetup();
  const [token, setToken] = useState('');
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [error, setError] = useState<string | null>(null);

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (!token.trim()) {
      setError(t('error.tokenRequired'));
      return;
    }
    if (password.length < MIN_PASSWORD) {
      setError(t('error.passwordTooShort', { min: MIN_PASSWORD }));
      return;
    }
    if (password !== confirm) {
      setError(t('error.passwordMismatch'));
      return;
    }
    setError(null);
    // mutateAsync, not mutate: the success of setup unmounts this form, which drops per-call mutate callbacks. The
    // first-run landing is the wizard (#126). An install that already has projects but no web admin also reaches this
    // form and is sent to the wizard, which then opens on Finish.
    setup.mutateAsync({ token: token.trim(), password }).then(
      () => navigate('/setup'),
      (failure: unknown) => setError(errorText(failure, t)),
    );
  };

  return (
    <form onSubmit={submit} noValidate aria-labelledby="auth-title">
      <Stack gap="md">
        <Title order={2} id="auth-title">{t('setup.title')}</Title>
        <Text c="dimmed" size="sm">{t('setup.intro')}</Text>
        {error && <Alert color="red" variant="light" role="alert">{error}</Alert>}
        <TextInput label={t('setup.token')} description={t('setup.tokenHint')} value={token}
          autoComplete="off" onChange={(event) => setToken(event.currentTarget.value)} required />
        <PasswordInput label={t('setup.password')} description={t('setup.passwordHint', { min: MIN_PASSWORD })} value={password}
          autoComplete="new-password" onChange={(event) => setPassword(event.currentTarget.value)} required />
        <PasswordInput label={t('setup.confirm')} value={confirm} autoComplete="new-password"
          onChange={(event) => setConfirm(event.currentTarget.value)} required />
        <Button type="submit" loading={setup.isPending}>{t('setup.submit')}</Button>
      </Stack>
    </form>
  );
}
