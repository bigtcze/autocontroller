import { useState, type FormEvent } from 'react';
import { Button, Group, PasswordInput, Select, Stack, Text, TextInput, Title } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { ApiError, type Provider, type Schemas } from '../api/client';
import { errorText } from '../api/errors';
import { Notice } from './Notice';
import { useDeleteProvider, useSaveProvider, useConnectKey } from '../api/queries';
import { ConfirmButton } from './ConfirmButton';
import { ModelIdsEditor } from './ModelIdsEditor';
import { markIfPending } from '../api/applyState';
import { useQueryClient } from '@tanstack/react-query';

/** Slug rule for a custom provider id (the same rule the server enforces). */
export const PROVIDER_ID_PATTERN = /^[a-z0-9][a-z0-9-]{0,62}$/;

/** A friendly name becomes a lowercase slug id; the user may edit it afterwards. */
export function slugify(name: string): string {
  return name.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 63);
}

/**
 * The PUT body for a custom provider. It carries only the friendly name, compatibility, endpoint and model ids. No
 * package, npm or SDK field is ever sent. `keep_credentials` is included only when the user confirms it.
 */
export function customProviderBody(input: {
  name: string;
  compatibility: 'openai' | 'anthropic';
  baseUrl: string;
  models: string[];
}, keepCredentials: boolean): Schemas['ProviderPutIn'] {
  return {
    name: input.name.trim(),
    compatibility: input.compatibility,
    base_url: input.baseUrl.trim(),
    models: input.models.map((id) => id.trim()).filter((id) => id !== ''),
    ...(keepCredentials ? { keep_credentials: true } : {}),
  };
}

/** Known-provider endpoint override body. `keep_credentials` is included only when the user confirmed it. */
export function knownProviderBody(baseUrl: string, clear: boolean, keepCredentials: boolean): Schemas['ProviderPutIn'] {
  return {
    ...(clear ? { clear_base_url: true } : { base_url: baseUrl.trim() }),
    ...(keepCredentials ? { keep_credentials: true } : {}),
  };
}

/**
 * Create or edit a custom provider, or override a known provider's endpoint. The config is saved first (PUT), then the
 * optional API key is stored (POST key). A key failure after a successful save is reported as a partial failure. A
 * save that waits for apply stores no key. onCreated runs after a new provider is saved, so the page can select it and
 * leave create mode.
 */
export function CustomProviderForm({ providerId, existing, csrfToken, onCreated }: {
  providerId: string;
  existing: Provider | null;
  csrfToken: string | null;
  onCreated?: (id: string) => void;
}) {
  const { t } = useTranslation();
  // True only after a refused save that had a typed key: the key was not kept, so the confirm path must say so.
  const [keyDropped, setKeyDropped] = useState(false);
  const [name, setName] = useState(existing?.name ?? '');
  const [id, setId] = useState(providerId);
  const [compatibility, setCompatibility] = useState<'openai' | 'anthropic'>(
    existing?.compatibility === 'anthropic' ? 'anthropic' : 'openai',
  );
  const [baseUrl, setBaseUrl] = useState(existing?.base_url ?? '');
  const [models, setModels] = useState<string[]>(existing?.models ?? []);
  const [apiKey, setApiKey] = useState('');
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [needsKeepCredentials, setNeedsKeepCredentials] = useState(false);
  // 'pending' while the controller runs (apply applies it), 'not-reloaded' when the runtime was not live, else none.
  const [reloadNote, setReloadNote] = useState<'pending' | 'not-reloaded' | null>(null);
  // A new provider saved while the controller runs is stored but not in the runtime catalog until Apply. The form
  // stays on it, and submit is disabled so a second create cannot silently change an entry the user cannot see.
  const [deferredCreate, setDeferredCreate] = useState(false);

  const queryClient = useQueryClient();
  const save = useSaveProvider(id, csrfToken);
  const storeKey = useConnectKey(id, csrfToken);
  const remove = useDeleteProvider(id, csrfToken);
  const idValid = PROVIDER_ID_PATTERN.test(id);
  const isCustom = existing === null || existing.custom;

  const send = (keepCredentials: boolean) => {
    setMessage(null);
    setError(null);
    setNeedsKeepCredentials(false);
    setReloadNote(null);
    const body = isCustom
      ? customProviderBody({ name, compatibility, baseUrl, models }, keepCredentials)
      : knownProviderBody(baseUrl, baseUrl.trim() === '', keepCredentials);
    // The key leaves the field now and is kept only in this closure for the request that needs it; it is never held in
    // component state. A refused save therefore cannot resend it. The confirm path sends no key, and the page says so.
    const key = apiKey.trim();
    setApiKey('');
    // Only the confirm path can be the one that dropped a key; a fresh submit starts clean.
    const dropped = keepCredentials && keyDropped;
    if (!keepCredentials) {
      setKeyDropped(false);
    }
    save.mutate(body, {
      onSuccess: (write) => {
        markIfPending(queryClient, write);
        // A save that waits for apply is not live yet, so a key for a new provider cannot be bound now: the runtime
        // does not know the provider. The key is dropped (never stored) and the user enters it after apply.
        setReloadNote(write.pending_apply === true ? 'pending' : write.reloaded ? null : 'not-reloaded');
        if (write.pending_apply === true && key !== '') {
          setKeyDropped(true);
          setMessage(t('providers.savedKeyNotStoredPending'));
        } else if (key !== '') {
          storeKey.mutate({ key }, {
            onSuccess: () => {
              storeKey.reset();
              setMessage(t('providers.saved'));
            },
            onError: (failure) => {
              storeKey.reset();
              setError(t('providers.partialKey', { detail: errorText(failure, t) }));
            },
          });
        } else if (dropped) {
          setKeyDropped(true);
          setMessage(t('providers.savedKeyNotStored'));
        } else {
          setMessage(t('providers.saved'));
        }
        if (existing === null && write.pending_apply === true) {
          // Keep the form mounted so the notice above stays visible; the page does not select the provider yet.
          setDeferredCreate(true);
        } else if (existing === null) {
          onCreated?.(id);
        }
      },
      onError: (failure) => {
        // Only the credential-routing refusal is offered as an explicit confirmation; any other 409 is a plain error.
        if (failure instanceof ApiError && failure.status === 409 && failure.code === 'credentials_would_move' && !keepCredentials) {
          setError(failure.detail);
          setNeedsKeepCredentials(true);
          // The typed key was already cleared and is not resent on confirm; record only that it was dropped.
          setKeyDropped(key !== '');
          return;
        }
        setError(errorText(failure, t));
      },
    });
  };

  const submit = (event: FormEvent) => {
    event.preventDefault();
    send(false);
  };

  return (
    <form onSubmit={submit} noValidate aria-labelledby="custom-provider-title">
      <Stack gap="md">
        <Title order={3} id="custom-provider-title">
          {isCustom ? t('providers.customTitle') : (existing?.name ?? id)}
        </Title>
        {isCustom ? <Text size="sm" c="dimmed">{t('providers.customIntro')}</Text> : null}
        {message ? <Notice tone="ok">{message}</Notice> : null}
        {reloadNote === 'pending' ? <Notice tone="info">{t('providers.savedPendingApply')}</Notice> : null}
        {reloadNote === 'not-reloaded' ? <Notice tone="info">{t('providers.savedNotReloaded')}</Notice> : null}
        {error ? <Notice tone="error">{error}</Notice> : null}
        {needsKeepCredentials ? (
          <Notice tone="warn">
            <Stack gap="xs">
              <Text size="sm" fw={500}>{t('providers.keepCredentialsTitle')}</Text>
              <Text size="sm">{t('providers.keepCredentialsBody')}</Text>
              {keyDropped ? <Text size="sm">{t('providers.keyDroppedNote')}</Text> : null}
              <Button size="xs" color="orange" onClick={() => send(true)}>{t('providers.keepCredentialsConfirm')}</Button>
            </Stack>
          </Notice>
        ) : null}

        {isCustom ? (
          <>
            <TextInput label={t('providers.customName')} value={name} required
              onChange={(event) => {
                const next = event.currentTarget.value;
                setName(next);
                if (existing === null) {
                  setId(slugify(next));
                }
              }} />
            <TextInput label={t('providers.customId')} description={t('providers.customIdHint')} value={id}
              required error={id !== '' && !idValid ? t('providers.customIdHint') : undefined}
              onChange={(event) => setId(event.currentTarget.value)} disabled={existing !== null} />
            <Select label={t('providers.compatibility')} value={compatibility} allowDeselect={false}
              data={[
                { value: 'openai', label: t('providers.compatOpenai') },
                { value: 'anthropic', label: t('providers.compatAnthropic') },
              ]}
              onChange={(value) => setCompatibility(value === 'anthropic' ? 'anthropic' : 'openai')} />
          </>
        ) : null}

        <TextInput label={t('providers.endpoint')} value={baseUrl} type="url"
          description={isCustom ? undefined : t('providers.baseUrlOverride')}
          onChange={(event) => setBaseUrl(event.currentTarget.value)} />

        {isCustom ? (
          <ModelIdsEditor models={models} onChange={setModels} compatibility={compatibility}
            canDiscover={existing !== null && compatibility === 'openai'} csrfToken={csrfToken} providerId={id} />
        ) : null}

        {isCustom ? (
          <PasswordInput label={t('providers.apiKeyOptional')} description={t('providers.apiKeyHint')} value={apiKey}
            autoComplete="off" onChange={(event) => setApiKey(event.currentTarget.value)} />
        ) : null}

        <Group justify="space-between">
          <Button type="submit" loading={save.isPending || storeKey.isPending}
            disabled={deferredCreate || (isCustom && (!idValid || name.trim() === ''))}>
            {t('providers.saveProvider')}
          </Button>
          {existing ? (
            <ConfirmButton
              label={isCustom ? t('providers.deleteProvider') : t('providers.baseUrlClear')}
              title={t('providers.deleteTitle')}
              body={isCustom ? t('providers.deleteBody') : t('providers.deleteOverrideBody')}
              confirmLabel={t('providers.deleteConfirm')}
              cancelLabel={t('providers.cancel')}
              loading={remove.isPending}
              onConfirm={() => remove.mutate(undefined, {
                onSuccess: (removed) => {
                  markIfPending(queryClient, removed);
                  setMessage(removed.pending_apply === true ? t('providers.deletedPendingApply') : t('providers.deleted'));
                },
                onError: (failure) => setError(errorText(failure, t)),
              })}
            />
          ) : null}
        </Group>
      </Stack>
    </form>
  );
}
