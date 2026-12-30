import { useState } from 'react';
import { Button, Group, Stack, Table, Text, TextInput, Title, Textarea } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import type { OmoEffectiveResponse, OmoSettingsResponse } from '../api/client';
import { errorText } from '../api/errors';
import { useOmoEffective, useOmoSettings, useResetOmoSettings, useSaveOmoSettings } from '../api/queries';
import { Notice } from './Notice';

/** The one role name list the server sends; the editor only shows the per-role fields it allows (omo_config). */
const ROLE_ORDER = ['orchestrator', 'oracle', 'fixer', 'designer', 'explorer'] as const;

/** One role's effective row, as omo_effective reports it (the generated type is a loose map, so it is named here). */
type EffectiveRow = {
  model: string | null;
  variant: string | null;
  source: string;
  temperature: number | null;
  skills: string[] | null;
  mcps: string[] | null;
  catalog_warning: string | null;
};

/** Comma-separated text to a list, or undefined when empty. The server validates every value (omo_config). */
function listOf(text: string): string[] | undefined {
  const items = text.split(',').map((item) => item.trim()).filter((item) => item.length > 0);
  return items.length > 0 ? items : undefined;
}

/**
 * OMO settings (issue #346): the effective configuration per role, the operator's saved values, and the invalid-file
 * reset. The server is the one validator (omo_config); a refused value is shown with its reason and nothing is saved.
 * A saved value is pending until Apply restarts the runtime, the same notice as the roles.
 */
export function OmoSettingsSection({ csrfToken }: { csrfToken: string | null }) {
  const { t } = useTranslation();
  const effective = useOmoEffective();
  const stored = useOmoSettings();
  const save = useSaveOmoSettings(csrfToken);
  const reset = useResetOmoSettings(csrfToken);
  const [message, setMessage] = useState<{ tone: 'ok' | 'error'; text: string } | null>(null);
  const [drafts, setDrafts] = useState<Record<string, { temperature: string; skills: string; mcps: string }>>({});
  const [hooks, setHooks] = useState<string | null>(null);
  const [skills, setSkills] = useState<string | null>(null);
  const [questionTimeout, setQuestionTimeout] = useState<string | null>(null);

  const fail = (error: unknown) => setMessage({ tone: 'error', text: errorText(error, t) });
  const current: OmoSettingsResponse | undefined = stored.data;
  const settings = (current?.settings ?? {}) as Record<string, unknown>;
  const agents = (settings.agents ?? {}) as Record<string, Record<string, unknown>>;

  const draftFor = (role: string) => drafts[role] ?? {
    temperature: agents[role]?.temperature != null ? String(agents[role].temperature) : '',
    skills: Array.isArray(agents[role]?.skills) ? (agents[role].skills as string[]).join(', ') : '',
    mcps: Array.isArray(agents[role]?.mcps) ? (agents[role].mcps as string[]).join(', ') : '',
  };

  const setDraft = (role: string, field: 'temperature' | 'skills' | 'mcps', value: string) => {
    setDrafts((prev) => ({ ...prev, [role]: { ...draftFor(role), [field]: value } }));
  };

  const saveAll = () => {
    setMessage(null);
    const nextAgents: Record<string, Record<string, unknown>> = {};
    for (const role of ROLE_ORDER) {
      const draft = draftFor(role);
      const entry: Record<string, unknown> = {};
      const temperature = draft.temperature.trim();
      if (temperature !== '') {
        entry.temperature = Number(temperature);
      }
      const skillList = listOf(draft.skills);
      if (skillList) {
        entry.skills = skillList;
      }
      const mcpList = listOf(draft.mcps);
      if (mcpList) {
        entry.mcps = mcpList;
      }
      if (Object.keys(entry).length > 0) {
        nextAgents[role] = entry;
      }
    }
    const body: Record<string, unknown> = {};
    if (Object.keys(nextAgents).length > 0) {
      body.agents = nextAgents;
    }
    const hookList = listOf(hooks ?? ((settings.disabled_hooks as string[] | undefined) ?? []).join(', '));
    if (hookList) {
      body.disabled_hooks = hookList;
    }
    const skillList = listOf(skills ?? ((settings.disabled_skills as string[] | undefined) ?? []).join(', '));
    if (skillList) {
      body.disabled_skills = skillList;
    }
    const timeoutValue = (questionTimeout ?? String(settings.questionTimeoutMs ?? '')).trim();
    if (timeoutValue !== '') {
      body.questionTimeoutMs = Number(timeoutValue);
    }
    save.mutate(body, {
      onSuccess: () => {
        setDrafts({});
        setHooks(null);
        setSkills(null);
        setQuestionTimeout(null);
        setMessage({ tone: 'ok', text: t('omo.saved') });
      },
      onError: fail,
    });
  };

  const resetFile = () => {
    setMessage(null);
    reset.mutate(undefined, {
      onSuccess: () => {
        setDrafts({});
        setMessage({ tone: 'ok', text: t('omo.resetDone') });
      },
      onError: fail,
    });
  };

  if (effective.isError || stored.isError) {
    return (
      <Stack gap="sm" component="section" aria-labelledby="omo-settings">
        <Title order={3} id="omo-settings">{t('omo.title')}</Title>
        <Notice tone="error">{t('omo.unavailable')}</Notice>
      </Stack>
    );
  }
  const view: OmoEffectiveResponse | undefined = effective.data;

  return (
    <Stack gap="sm" component="section" aria-labelledby="omo-settings">
      <Stack gap={2}>
        <Title order={3} id="omo-settings">{t('omo.title')}</Title>
        <Text size="sm" c="dimmed">{t('omo.intro')}</Text>
      </Stack>

      {current?.problem ? (
        <Stack gap="xs">
          <Notice tone="error">{t('omo.invalidFile', { reason: current.problem })}</Notice>
          <Group gap="xs">
            <Button size="xs" color="red" variant="light" onClick={resetFile} loading={reset.isPending}>
              {t('omo.reset')}
            </Button>
          </Group>
        </Stack>
      ) : null}

      {view?.problem && !current?.problem ? <Notice tone="error">{t('omo.invalidFile', { reason: view.problem })}</Notice> : null}
      {view?.pending === true ? <Notice tone="warn">{t('omo.pending')}</Notice> : null}

      {view?.roles ? (
        <div style={{ overflowX: 'auto' }}>
          <Table striped withTableBorder withColumnBorders fz="sm" miw="36rem">
            <Table.Thead>
              <Table.Tr>
                <Table.Th>{t('omo.role')}</Table.Th>
                <Table.Th>{t('omo.model')}</Table.Th>
                <Table.Th>{t('omo.variant')}</Table.Th>
                <Table.Th>{t('omo.temperature')}</Table.Th>
                <Table.Th>{t('omo.skills')}</Table.Th>
                <Table.Th>{t('omo.mcps')}</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {ROLE_ORDER.map((role) => {
                const row = view.roles?.[role] as EffectiveRow | undefined;
                return (
                  <Table.Tr key={role}>
                    <Table.Td>{role}</Table.Td>
                    <Table.Td>
                      {row?.model ?? t('omo.noModel')}
                      {row?.source === 'default' ? <Text size="xs" c="dimmed">{t('omo.fromDefault')}</Text> : null}
                      {row?.catalog_warning ? <Text size="xs" c="orange">{row.catalog_warning}</Text> : null}
                    </Table.Td>
                    <Table.Td>{row?.variant ?? t('omo.none')}</Table.Td>
                    <Table.Td>{row?.temperature ?? t('omo.none')}</Table.Td>
                    <Table.Td>{row?.skills?.join(', ') || t('omo.none')}</Table.Td>
                    <Table.Td>{row?.mcps?.join(', ') || t('omo.none')}</Table.Td>
                  </Table.Tr>
                );
              })}
            </Table.Tbody>
          </Table>
        </div>
      ) : null}

      {view ? (
        <Text size="xs" c="dimmed">
          {t('omo.versions', {
            opencode: view.versions.opencode ?? t('omo.unknown'),
            omo: view.versions['oh-my-opencode-slim'] ?? t('omo.unknown'),
          })}
        </Text>
      ) : null}

      {current?.problem ? null : (
        <Stack gap="sm">
          <Text fw={600} size="sm">{t('omo.editTitle')}</Text>
          {ROLE_ORDER.map((role) => {
            const draft = draftFor(role);
            return (
              <Group key={role} gap="sm" align="flex-start" grow>
                <Text size="sm" w="6.5rem" pt="xs">{role}</Text>
                <TextInput label={t('omo.temperature')} value={draft.temperature} inputMode="decimal"
                  onChange={(event) => setDraft(role, 'temperature', event.currentTarget.value)} />
                <TextInput label={t('omo.skills')} value={draft.skills}
                  onChange={(event) => setDraft(role, 'skills', event.currentTarget.value)} />
                <TextInput label={t('omo.mcps')} value={draft.mcps} description={t('omo.mcpsHint')}
                  onChange={(event) => setDraft(role, 'mcps', event.currentTarget.value)} />
              </Group>
            );
          })}
          <Group gap="sm" align="flex-start" grow>
            <Textarea label={t('omo.disabledHooks')} value={hooks ?? ((settings.disabled_hooks as string[] | undefined) ?? []).join(', ')}
              autosize minRows={1} onChange={(event) => setHooks(event.currentTarget.value)} />
            <Textarea label={t('omo.disabledSkills')} value={skills ?? ((settings.disabled_skills as string[] | undefined) ?? []).join(', ')}
              autosize minRows={1} onChange={(event) => setSkills(event.currentTarget.value)} />
            <TextInput label={t('omo.questionTimeout')} value={questionTimeout ?? String(settings.questionTimeoutMs ?? '')}
              inputMode="numeric" description={t('omo.questionTimeoutHint')}
              onChange={(event) => setQuestionTimeout(event.currentTarget.value)} />
          </Group>
          <Group gap="xs">
            <Button size="xs" onClick={saveAll} loading={save.isPending}>{t('omo.save')}</Button>
          </Group>
        </Stack>
      )}

      {message ? <Notice tone={message.tone === 'ok' ? 'ok' : 'error'}>{message.text}</Notice> : null}
    </Stack>
  );
}
