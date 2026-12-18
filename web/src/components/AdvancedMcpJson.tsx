import { useState } from 'react';
import { Accordion, Button, Stack, Text } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { useQueryClient } from '@tanstack/react-query';
import { ApiError } from '../api/client';
import { errorText } from '../api/errors';
import { Notice } from './Notice';
import { queryKeys, useMcpConfig, useSaveMcpConfig } from '../api/queries';
import { JsonEditor } from './JsonEditor';
import type { JsonSchema } from './jsonSchema';

/** The mcp object as JSON. Only the shape the GUI relies on is checked here; the server validates the rest. */
const MCP_SCHEMA: JsonSchema = { type: 'object' };

/**
 * Advanced JSON for the whole `mcp` object (native and legacy entries). Loaded only when the disclosure opens. Saves
 * use the revision the document was read at; a 409 reloads it, so the user reviews the current document and saves again.
 */
export function AdvancedMcpJson({ csrfToken }: { csrfToken: string | null }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const config = useMcpConfig(open);
  const save = useSaveMcpConfig(csrfToken);
  const queryClient = useQueryClient();
  const [draft, setDraft] = useState<unknown>(undefined);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [conflict, setConflict] = useState(false);

  const loaded = config.data;
  const initialText = loaded ? JSON.stringify(loaded.mcp, null, 2) : '';

  const submit = () => {
    if (!loaded || draft === undefined) {
      return;
    }
    setSaved(false);
    setError(null);
    setConflict(false);
    save.mutate({ revision: loaded.revision, mcp: draft as Record<string, unknown> }, {
      onSuccess: () => {
        setSaved(true);
        setDraft(undefined);
      },
      onError: (failure) => {
        setError(errorText(failure, t));
        // A 409 means the document changed elsewhere: reload it, so the editor remounts with the current text.
        if (failure instanceof ApiError && failure.status === 409) {
          setConflict(true);
          void queryClient.invalidateQueries({ queryKey: queryKeys.mcpConfig });
        }
      },
    });
  };

  return (
    <Accordion variant="contained" onChange={(value) => setOpen(value === 'advanced')}>
      <Accordion.Item value="advanced">
        <Accordion.Control>{t('mcp.advancedTitle')}</Accordion.Control>
        <Accordion.Panel>
          <Stack gap="sm">
            <Text size="sm" c="dimmed">{t('mcp.advancedIntro')}</Text>
            {config.isPending && open ? <Text size="sm">{t('status.loading')}</Text> : null}
            {config.isError ? <Notice tone="error">{errorText(config.error, t)}</Notice> : null}
            {saved ? <Notice tone="ok">{t('mcp.advancedSaved')}</Notice> : null}
            {error ? <Notice tone="error">{error}</Notice> : null}
            {conflict ? <Notice tone="warn">{t('mcp.advancedReloaded')}</Notice> : null}
            {loaded ? (
              <>
                <JsonEditor key={loaded.revision} label={t('mcp.advancedTitle')} initialText={initialText}
                  schema={MCP_SCHEMA} onValidChange={(value) => setDraft(value)}
                  onInvalid={() => setDraft(undefined)} />
                <Button style={{ alignSelf: 'flex-start' }} onClick={submit} loading={save.isPending}
                  disabled={draft === undefined}>
                  {t('mcp.advancedSave')}
                </Button>
              </>
            ) : null}
          </Stack>
        </Accordion.Panel>
      </Accordion.Item>
    </Accordion>
  );
}
