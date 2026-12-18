import { useState } from 'react';
import { Button, Checkbox, Group, MultiSelect, SegmentedControl, Select, Stack, Text, TextInput } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import type { CatalogModel, Schemas } from '../api/client';
import { errorText } from '../api/errors';
import { useDeleteProviderModel, useSaveProviderModel } from '../api/queries';
import { catalogRef, modelOptions } from './modelUtils';
import { ConfirmButton } from './ConfirmButton';
import { JsonEditor } from './JsonEditor';
import { Notice } from './Notice';
import { draftFromModel, draftProblems, emptyDraft, MODALITIES, MODEL_SCHEMA, modelBody,
  type DraftProblem, type ModelDraft } from './modelForm';

/**
 * Add, edit or remove one model of a custom provider. Two modes: a custom model with its own metadata, or an alias that
 * copies a catalog model's metadata (the source is always chosen explicitly). The same PUT body as the advanced JSON.
 * Known (catalog) models are read-only here; they come from the runtime. Reusable by the setup wizard (#126).
 */
export function ModelEditor({ providerId, compatibility, catalog, existing, csrfToken, onDone }: {
  providerId: string;
  compatibility: 'openai' | 'anthropic';
  catalog: CatalogModel[];
  existing: CatalogModel | null;
  csrfToken: string | null;
  onDone?: () => void;
}) {
  const { t } = useTranslation();
  const [draft, setDraft] = useState<ModelDraft>(() => (existing ? draftFromModel(existing) : emptyDraft()));
  const [advancedOk, setAdvancedOk] = useState(true);
  const [advancedValue, setAdvancedValue] = useState<unknown>(undefined);
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [problems, setProblems] = useState<DraftProblem[]>([]);
  const [message, setMessage] = useState<{ tone: 'ok' | 'info' | 'error'; text: string } | null>(null);
  const save = useSaveProviderModel(providerId, csrfToken);
  const remove = useDeleteProviderModel(providerId, csrfToken);
  const isAlias = draft.mode === 'alias';
  const set = <K extends keyof ModelDraft>(key: K, value: ModelDraft[K]) => setDraft((d) => ({ ...d, [key]: value }));

  const problemText: Record<DraftProblem, string> = {
    modelId: t('models.validationRequired'),
    name: t('models.validationRequired'),
    aliasOf: t('models.validationAliasSource'),
    context: t('models.validationPositive'),
    input: t('models.validationPositive'),
    output: t('models.validationPositive'),
    limitMissing: t('models.validationPositive'),
    modalities: t('models.validationModalities'),
    efforts: t('models.validationEfforts'),
    cache: t('models.validationCacheBoth'),
    price: t('models.validationPrice'),
  };

  const submit = () => {
    setMessage(null);
    const found = draftProblems(draft, compatibility);
    setProblems(found);
    if (found.length > 0) {
      return;
    }
    // The advanced JSON, when it was edited and is valid, is what is sent; otherwise the form state is.
    const body = advancedOpen && advancedOk && advancedValue !== undefined
      ? (advancedValue as Schemas['ProviderModelIn'])
      : modelBody(draft, compatibility);
    save.mutate({ modelId: draft.modelId.trim(), body }, {
      onSuccess: (write) => {
        setMessage(write.pending_apply === true ? { tone: 'info', text: t('models.savedPendingApply') } : { tone: 'ok', text: t('models.saved') });
        onDone?.();
      },
      onError: (failure) => setMessage({ tone: 'error', text: errorText(failure, t) }),
    });
  };

  const removeModel = () => {
    if (!existing) {
      return;
    }
    setMessage(null);
    remove.mutate(existing.id, {
      onSuccess: (write) => {
        setMessage(write.pending_apply === true ? { tone: 'info', text: t('models.removedPendingApply') } : { tone: 'ok', text: t('models.removed') });
        onDone?.();
      },
      // 409 refused: a role or the default model still uses the model; the server's detail names it.
      onError: (failure) => setMessage({ tone: 'error', text: errorText(failure, t) }),
    });
  };

  const aliasOptions = modelOptions(catalog.filter((m) => m.provider !== providerId));
  const aliasSource = catalog.find((m) => catalogRef(m) === draft.aliasOf) ?? null;
  const modalityData = MODALITIES.map((m) => ({ value: m, label: m }));

  return (
    <form noValidate onSubmit={(event) => { event.preventDefault(); submit(); }}>
      <Stack gap="md">
        <Text size="sm" c="dimmed">{t('models.customOnly')}</Text>
      <Text size="xs" c="dimmed">
        {compatibility === 'openai' ? t('models.discoveryHintOpenai') : t('models.discoveryHintManual')}
      </Text>

        <SegmentedControl aria-label={t('models.mode')} value={draft.mode} disabled={existing !== null}
          onChange={(value) => set('mode', value === 'alias' ? 'alias' : 'custom')}
          data={[{ value: 'custom', label: t('models.modeCustom') }, { value: 'alias', label: t('models.modeAlias') }]} />

        <TextInput label={t('models.modelId')} description={t('models.modelIdHint')} value={draft.modelId} required
          disabled={existing !== null} onChange={(event) => set('modelId', event.currentTarget.value)} />

        {isAlias ? (
          <Select label={t('models.aliasSource')} description={t('models.aliasSourceHint')} searchable
            value={draft.aliasOf} data={aliasOptions} onChange={(value) => set('aliasOf', value)} />
        ) : null}

        <TextInput label={t('models.modelName')} value={draft.name} required={!isAlias}
          placeholder={isAlias ? (aliasSource?.name ?? '') : undefined}
          onChange={(event) => set('name', event.currentTarget.value)} />

        {!isAlias ? (
          <>
            <Group grow align="flex-start">
              <TextInput label={t('models.limitContext')} inputMode="numeric" value={draft.context}
                onChange={(event) => set('context', event.currentTarget.value)} />
              <TextInput label={t('models.limitOutput')} inputMode="numeric" value={draft.output}
                onChange={(event) => set('output', event.currentTarget.value)} />
              <TextInput label={t('models.limitInput')} inputMode="numeric" value={draft.input}
                onChange={(event) => set('input', event.currentTarget.value)} />
            </Group>
            <Group>
              <Checkbox label={t('models.capTools')} checked={draft.tools}
                onChange={(event) => set('tools', event.currentTarget.checked)} />
              <Checkbox label={t('models.capTemperature')} checked={draft.temperature}
                onChange={(event) => set('temperature', event.currentTarget.checked)} />
            </Group>
            <Group grow align="flex-start">
              <MultiSelect label={t('models.inputModes')} data={modalityData} value={draft.inputModes}
                onChange={(value) => set('inputModes', value)} />
              <MultiSelect label={t('models.outputModes')} data={modalityData} value={draft.outputModes}
                onChange={(value) => set('outputModes', value)} />
            </Group>
            {compatibility === 'openai' ? (
              <TextInput label={t('models.reasoningEfforts')} description={t('models.reasoningEffortsHint')}
                value={draft.reasoningEfforts} onChange={(event) => set('reasoningEfforts', event.currentTarget.value)} />
            ) : (
              <Text size="xs" c="dimmed">{t('models.reasoningEffortsManual')}</Text>
            )}
            <Text size="sm" fw={500}>{t('models.priceOptional')}</Text>
            <Group grow align="flex-start">
              <TextInput label={t('models.costInput')} inputMode="decimal" value={draft.costInput}
                onChange={(event) => set('costInput', event.currentTarget.value)} />
              <TextInput label={t('models.costOutput')} inputMode="decimal" value={draft.costOutput}
                onChange={(event) => set('costOutput', event.currentTarget.value)} />
              <TextInput label={t('models.costCacheRead')} inputMode="decimal" value={draft.costCacheRead}
                onChange={(event) => set('costCacheRead', event.currentTarget.value)} />
              <TextInput label={t('models.costCacheWrite')} inputMode="decimal" value={draft.costCacheWrite}
                onChange={(event) => set('costCacheWrite', event.currentTarget.value)} />
            </Group>
            <Text size="xs" c="dimmed">{t('models.cacheHint')}</Text>
          </>
        ) : null}

        {problems.length > 0 ? (
          <Notice tone="error">
            <Stack gap={2}>
              {[...new Set(problems)].map((p) => <Text key={p} size="sm">{problemText[p]}</Text>)}
            </Stack>
          </Notice>
        ) : null}
        {message ? <Notice tone={message.tone === 'error' ? 'error' : message.tone === 'info' ? 'info' : 'ok'}>{message.text}</Notice> : null}

        <Group justify="space-between">
          <Button type="submit" loading={save.isPending}>{t('models.save')}</Button>
          {existing ? (
            <ConfirmButton label={t('models.remove')} title={t('models.removeTitle')} body={t('models.removeBody')}
              confirmLabel={t('models.removeConfirm')} cancelLabel={t('providers.cancel')} loading={remove.isPending}
              onConfirm={removeModel} />
          ) : null}
        </Group>

        <Stack gap="xs">
          <Button variant="subtle" size="compact-sm" onClick={() => setAdvancedOpen((open) => !open)} aria-expanded={advancedOpen}>
            {t('models.advanced')}
          </Button>
          {advancedOpen ? (
            <>
              <Text size="xs" c="dimmed">{t('models.advancedHint')}</Text>
              <JsonEditor key={advancedKey(draft)} label={t('models.advanced')} initialText={JSON.stringify(modelBody(draft, compatibility), null, 2)}
                schema={MODEL_SCHEMA} onValidChange={(value) => { setAdvancedOk(true); setAdvancedValue(value); }}
                onInvalid={() => { setAdvancedOk(false); setAdvancedValue(undefined); }} />
            </>
          ) : null}
        </Stack>
      </Stack>
    </form>
  );
}

/** Remounts the advanced editor when the form changes mode or model, so it never shows a stale body. */
function advancedKey(draft: ModelDraft): string {
  return `${draft.mode}:${draft.modelId}:${draft.aliasOf ?? ''}`;
}
