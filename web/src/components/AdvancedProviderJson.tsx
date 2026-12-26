import { useState } from 'react';
import { Accordion, Button, Stack, Text } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { useQueryClient } from '@tanstack/react-query';
import { ApiError } from '../api/client';
import { errorText } from '../api/errors';
import { Notice } from './Notice';
import { queryKeys, useProviderConfig, useSaveProviderConfig } from '../api/queries';
import { markIfPending } from '../api/applyState';
import { JsonEditor } from './JsonEditor';
import type { JsonSchema } from './jsonSchema';

/**
 * The providers object as JSON. Only the minimal shape the GUI relies on is checked here (an object of objects); the
 * server validates the full document. Loaded only when the disclosure opens.
 */
const PROVIDERS_SCHEMA: JsonSchema = { type: 'object' };

/** Advanced JSON for the provider configuration. A stale revision is a conflict; a runtime outage is a 503. */
export function AdvancedProviderJson({ csrfToken }: { csrfToken: string | null }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const config = useProviderConfig(open);
  const save = useSaveProviderConfig(csrfToken);
  const queryClient = useQueryClient();
  const [draft, setDraft] = useState<unknown>(undefined);
  // 'pending' is a save that waits for apply; true is an applied save.
  const [saved, setSaved] = useState<boolean | 'pending'>(false);
  const [error, setError] = useState<string | null>(null);
  const [conflict, setConflict] = useState(false);

  const loaded = config.data;
  const initialText = loaded ? JSON.stringify(loaded.providers, null, 2) : '';

  const submit = () => {
    if (!loaded || draft === undefined) {
      return;
    }
    setSaved(false);
    setError(null);
    setConflict(false);
    save.mutate({ revision: loaded.revision, providers: draft as Record<string, unknown> }, {
      onSuccess: (write) => {
        markIfPending(queryClient, write);
        setSaved(write.pending_apply === true ? 'pending' : true);
        setDraft(undefined);
      },
      onError: (failure) => {
        setError(errorText(failure, t));
        // A 409 means the document changed elsewhere. Reload it: the new revision remounts the editor with the
        // server's text, so the user sees the current document and saves again deliberately.
        if (failure instanceof ApiError && failure.status === 409) {
          setConflict(true);
          void queryClient.invalidateQueries({ queryKey: queryKeys.providerConfig });
        }
      },
    });
  };

  return (
    <Accordion variant="contained" onChange={(value) => setOpen(value === 'advanced')}>
      <Accordion.Item value="advanced">
        <Accordion.Control>{t('providers.advanced')}</Accordion.Control>
        <Accordion.Panel>
          <Stack gap="sm">
            <Text size="sm" c="dimmed">{t('providers.advancedIntro')}</Text>
            {config.isPending && open ? <Text size="sm">{t('providers.advancedLoading')}</Text> : null}
            {config.isError ? <Notice tone="error">{errorText(config.error, t)}</Notice> : null}
            {saved === 'pending' ? <Notice tone="info">{t('providers.advancedPendingApply')}</Notice> : null}
            {saved === true ? <Notice tone="ok">{t('providers.advancedSaved')}</Notice> : null}
            {error ? <Notice tone="error">{error}</Notice> : null}
            {conflict ? <Notice tone="warn">{t('providers.advancedReloaded')}</Notice> : null}
            {loaded ? (
              <>
                <JsonEditor key={loaded.revision} label={t('providers.advanced')} initialText={initialText}
                  schema={PROVIDERS_SCHEMA} onValidChange={(value) => setDraft(value)}
                  onInvalid={() => setDraft(undefined)} />
                <Button style={{ alignSelf: 'flex-start' }} onClick={submit} loading={save.isPending} disabled={draft === undefined}>
                  {t('providers.advancedSave')}
                </Button>
              </>
            ) : null}
          </Stack>
        </Accordion.Panel>
      </Accordion.Item>
    </Accordion>
  );
}
