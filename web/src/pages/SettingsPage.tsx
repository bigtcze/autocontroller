import { useEffect, useState } from 'react';
import { Accordion, Button, Group, NumberInput, Select, Stack, Switch, Text, TextInput, Title } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { useQueryClient } from '@tanstack/react-query';
import { ApiError } from '../api/client';
import { errorText } from '../api/errors';
import { queryKeys, useReplaceSettings, usePatchSettings, useSession, useSettings } from '../api/queries';
import { ErrorState, LoadingState } from '../components/StateViews';
import { Notice } from '../components/Notice';
import { ApplyBar } from '../components/ApplyBar';
import { JsonEditor } from '../components/JsonEditor';
import { GithubConnectPanel } from '../components/GithubConnectPanel';
import type { JsonSchema } from '../components/jsonSchema';
import {
  GLOBAL_FIELDS, IDENTITY_FIELDS, PROJECT_FIELDS, RELEASE_FIELDS, WEB_FIELDS, changedFields, initialValues,
  type FieldId, type FieldSpec, type FormValues,
} from '../components/settingsFields';

type Config = Record<string, unknown> & { projects?: Array<Record<string, unknown>> };

/**
 * Settings: friendly forms for the global keys, the web service and each project, with the advanced JSON for the whole
 * configuration. Every form saves only the fields it changed (PATCH with the revision). A 409 reloads the settings; a
 * 422 shows the controller's message on the form. Changes take effect after Apply.
 */
export function SettingsPage() {
  const { t } = useTranslation();
  const session = useSession();
  const csrfToken = session.data?.csrf_token ?? null;
  const settings = useSettings();
  const [changed, setChanged] = useState(false);

  if (settings.isPending) {
    return <LoadingState />;
  }
  if (settings.isError) {
    return <ErrorState error={settings.error} onRetry={() => void settings.refetch()} />;
  }

  const config = settings.data.config as Config;
  const projects = config.projects ?? [];

  return (
    <Stack gap="lg">
      <Title order={2}>{t('settings.title')}</Title>
      <Text size="sm" c="dimmed">{t('settings.intro')}</Text>
      <ApplyBar csrfToken={csrfToken} changed={changed} onApplied={() => setChanged(false)} />
      <Accordion variant="contained" defaultValue="general">
        <Accordion.Item value="github">
          <Accordion.Control>{t('github.title')}</Accordion.Control>
          <Accordion.Panel>
            <GithubConnectPanel csrfToken={csrfToken} />
          </Accordion.Panel>
        </Accordion.Item>
        <Accordion.Item value="general">
          <Accordion.Control>{t('settings.general')}</Accordion.Control>
          <Accordion.Panel>
            <SettingsForm fields={GLOBAL_FIELDS} source={config} csrfToken={csrfToken} onSaved={() => setChanged(true)} />
          </Accordion.Panel>
        </Accordion.Item>
        <Accordion.Item value="web">
          <Accordion.Control>{t('settings.web')}</Accordion.Control>
          <Accordion.Panel>
            <Stack gap="sm">
              <Text size="sm" c="dimmed">{t('settings.webNote')}</Text>
              <SettingsForm fields={WEB_FIELDS} source={config} csrfToken={csrfToken} onSaved={() => setChanged(true)} />
            </Stack>
          </Accordion.Panel>
        </Accordion.Item>
        {projects.map((project) => {
          const name = String(project.name ?? '');
          return (
            <Accordion.Item key={name} value={`project-${name}`}>
              <Accordion.Control>{t('settings.project', { name })}</Accordion.Control>
              <Accordion.Panel>
                <Stack gap="md">
                  <SettingsForm fields={PROJECT_FIELDS} source={project} csrfToken={csrfToken}
                    onSaved={() => setChanged(true)} projectName={name} />
                  <SettingsForm fields={RELEASE_FIELDS} source={project} csrfToken={csrfToken}
                    onSaved={() => setChanged(true)} projectName={name} />
                  <Text size="sm" fw={600}>{t('settings.identity')}</Text>
                  <SettingsForm fields={IDENTITY_FIELDS} source={project} csrfToken={csrfToken} readOnly />
                </Stack>
              </Accordion.Panel>
            </Accordion.Item>
          );
        })}
        <Accordion.Item value="advanced">
          <Accordion.Control>{t('settings.advanced')}</Accordion.Control>
          <Accordion.Panel>
            <AdvancedSettings revision={settings.data.revision} config={config} csrfToken={csrfToken}
              onSaved={() => setChanged(true)} />
          </Accordion.Panel>
        </Accordion.Item>
      </Accordion>
    </Stack>
  );
}

/**
 * One friendly form over a set of fields. `projectName` scopes the PATCH to that project; otherwise the change goes to
 * the root (or the web object, through its nested path). Fields the user did not touch are never sent.
 */
function SettingsForm({ fields, source, csrfToken, onSaved, projectName, readOnly = false }: {
  fields: FieldSpec[];
  source: Record<string, unknown>;
  csrfToken: string | null;
  onSaved?: () => void;
  projectName?: string;
  readOnly?: boolean;
}) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const settings = useSettings();
  const patch = usePatchSettings(csrfToken);
  const initial = initialValues(fields, source);
  const [values, setValues] = useState<FormValues>(initial);
  const [notice, setNotice] = useState<{ tone: 'ok' | 'info' | 'warn' | 'error'; text: string } | null>(null);
  const sourceKey = JSON.stringify(source);

  // A reload (after a save or a 409) brings new stored values: the draft resets to them, so no stale value survives.
  useEffect(() => {
    setValues(initialValues(fields, source));
  }, [sourceKey]);

  const set = (id: FieldId, value: string | number | boolean) => setValues((current) => ({ ...current, [id]: value }));

  const save = () => {
    const changes = changedFields(fields, values, initial);
    setNotice(null);
    if (Object.keys(changes).length === 0) {
      setNotice({ tone: 'info', text: t('settings.nothingToSave') });
      return;
    }
    const body = projectName ? { projects: { [projectName]: changes } } : changes;
    patch.mutate({ revision: settings.data?.revision ?? '', changes: body }, {
      onSuccess: () => {
        setNotice({ tone: 'ok', text: t('settings.saved') });
        onSaved?.();
      },
      onError: (failure) => {
        if (failure instanceof ApiError && failure.status === 409) {
          void queryClient.invalidateQueries({ queryKey: queryKeys.settings });
          setNotice({ tone: 'warn', text: t('settings.reloaded') });
        } else {
          // A 422 names the field problem; it stays on this form, and the Save button stays available to retry.
          setNotice({ tone: 'error', text: errorText(failure, t) });
        }
      },
    });
  };

  return (
    <Stack gap="sm">
      {notice ? <Notice tone={notice.tone}>{notice.text}</Notice> : null}
      {fields.map((field) => (
        <FieldInput key={field.id} field={field} value={values[field.id]} onChange={(value) => set(field.id, value)}
          readOnly={readOnly || field.kind === 'readonly'} />
      ))}
      {!readOnly ? (
        <Group>
          <Button size="xs" onClick={save} loading={patch.isPending}>{t('settings.save')}</Button>
        </Group>
      ) : null}
    </Stack>
  );
}

/** One input for one field spec, labelled and explained by its help text. */
function FieldInput({ field, value, onChange, readOnly }: {
  field: FieldSpec;
  value: string | number | boolean;
  onChange: (value: string | number | boolean) => void;
  readOnly: boolean;
}) {
  const { t } = useTranslation();
  const copy = t(`settings.fields.${field.id}.label` as never) as string;
  const help = t(`settings.fields.${field.id}.help` as never) as string;
  if (field.kind === 'bool') {
    return <Switch label={copy} description={help} checked={value === true} disabled={readOnly}
      onChange={(event) => onChange(event.currentTarget.checked)} />;
  }
  if (field.kind === 'number') {
    return <NumberInput label={copy} description={help} value={value === '' ? '' : Number(value)} min={field.min}
      max={field.max} disabled={readOnly} onChange={(next) => onChange(typeof next === 'number' ? next : '')} />;
  }
  if (field.kind === 'select') {
    return <Select label={copy} description={help} data={field.options ?? []} value={String(value)} disabled={readOnly}
      onChange={(next) => onChange(next ?? '')} allowDeselect={false} />;
  }
  return <TextInput label={copy} description={help} value={String(value)} disabled={readOnly}
    onChange={(event) => onChange(event.currentTarget.value)} />;
}

/** The whole configuration as JSON. Saved with the revision it was read at; a 409 reloads it. */
function AdvancedSettings({ revision, config, csrfToken, onSaved }: {
  revision: string;
  config: Config;
  csrfToken: string | null;
  onSaved: () => void;
}) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const replace = useReplaceSettings(csrfToken);
  const [draft, setDraft] = useState<unknown>(undefined);
  const [notice, setNotice] = useState<{ tone: 'ok' | 'warn' | 'error'; text: string } | null>(null);
  const schema: JsonSchema = { type: 'object' };

  const submit = () => {
    if (draft === undefined) {
      return;
    }
    setNotice(null);
    replace.mutate({ revision, config: draft as Record<string, unknown> }, {
      onSuccess: () => {
        setDraft(undefined);
        setNotice({ tone: 'ok', text: t('settings.advancedSaved') });
        onSaved();
      },
      onError: (failure) => {
        if (failure instanceof ApiError && failure.status === 409) {
          void queryClient.invalidateQueries({ queryKey: queryKeys.settings });
          setNotice({ tone: 'warn', text: t('settings.reloaded') });
        } else {
          setNotice({ tone: 'error', text: errorText(failure, t) });
        }
      },
    });
  };

  return (
    <Stack gap="sm">
      <Text size="sm" c="dimmed">{t('settings.advancedIntro')}</Text>
      {notice ? <Notice tone={notice.tone}>{notice.text}</Notice> : null}
      <JsonEditor key={revision} label={t('settings.advanced')} initialText={JSON.stringify(config, null, 2)}
        schema={schema} onValidChange={(value) => setDraft(value)} onInvalid={() => setDraft(undefined)} />
      <Button style={{ alignSelf: 'flex-start' }} onClick={submit} loading={replace.isPending} disabled={draft === undefined}>
        {t('settings.advancedSave')}
      </Button>
    </Stack>
  );
}
