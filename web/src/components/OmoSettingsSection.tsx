import { useState } from 'react';
import { Button, Group, Stack, Table, Text, TextInput, Title, Textarea, VisuallyHidden } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import type { OmoEffectiveResponse, OmoRoleRow, OmoSettingsResponse } from '../api/client';
import { errorText } from '../api/errors';
import { useOmoEffective, useOmoSettings, useResetOmoSettings, useSaveOmoSettings } from '../api/queries';
import { Notice } from './Notice';
import classes from '../theme/console.module.css';

/** The one role name list the server sends; the editor only shows the per-role fields it allows (omo_config). */
const ROLE_ORDER = ['orchestrator', 'oracle', 'fixer', 'designer', 'explorer'] as const;

/** The largest question timeout OMO accepts (omo_config QUESTION_TIMEOUT_MAX_MS). */
const QUESTION_TIMEOUT_MIN_MS = 60000;
const QUESTION_TIMEOUT_MAX_MS = 2147483647;
const TEMPERATURE_MIN = 0;
const TEMPERATURE_MAX = 2;

/** Hints go under their input, so the inputs of one row stay level. */
const HINT_BELOW: ('label' | 'input' | 'description' | 'error')[] = ['label', 'input', 'description', 'error'];

/** Comma-separated text to a list, or undefined when empty. The server validates every value (omo_config). */
function listOf(text: string): string[] | undefined {
  const items = text.split(',').map((item) => item.trim()).filter((item) => item.length > 0);
  return items.length > 0 ? items : undefined;
}

/** A number the operator typed, or null when it is not a finite number (checked here, before anything is sent). */
function numberOf(text: string): number | null {
  const value = Number(text.trim());
  return text.trim() !== '' && Number.isFinite(value) ? value : null;
}

/** An integer question timeout: 0 (off) or a millisecond count in OMO's range (omo_config validates it again). */
function timeoutOf(text: string): number | null {
  const value = numberOf(text);
  return value !== null && Number.isInteger(value) && (value === 0 || (value >= QUESTION_TIMEOUT_MIN_MS && value <= QUESTION_TIMEOUT_MAX_MS))
    ? value : null;
}

/**
 * OMO settings (issue #346): the effective configuration per role, the operator's saved values, and the invalid-file
 * reset. The server is the one validator (omo_config); the client checks numbers so a typo names its field before a
 * save. A save echoes the revision it loaded, so a concurrent save is a conflict, never a lost update. A saved value is
 * pending until Apply restarts the runtime, the same notice as the roles.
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
  const busy = save.isPending || reset.isPending;
  // Editing waits for the stored document: a save before it loads would send an empty document and erase it.
  const loaded = stored.isSuccess && current !== undefined;

  const draftFor = (role: string) => drafts[role] ?? {
    temperature: agents[role]?.temperature != null ? String(agents[role].temperature) : '',
    skills: Array.isArray(agents[role]?.skills) ? (agents[role].skills as string[]).join(', ') : '',
    mcps: Array.isArray(agents[role]?.mcps) ? (agents[role].mcps as string[]).join(', ') : '',
  };

  const setDraft = (role: string, field: 'temperature' | 'skills' | 'mcps', value: string) => {
    setDrafts((prev) => ({ ...prev, [role]: { ...draftFor(role), [field]: value } }));
  };

  const saveAll = () => {
    if (!loaded || current === undefined) {
      return;
    }
    setMessage(null);
    const nextAgents: Record<string, Record<string, unknown>> = {};
    for (const role of ROLE_ORDER) {
      const draft = draftFor(role);
      const entry: Record<string, unknown> = {};
      const temperature = draft.temperature.trim();
      if (temperature !== '') {
        const value = numberOf(temperature);
        if (value === null || value < TEMPERATURE_MIN || value > TEMPERATURE_MAX) {
          setMessage({ tone: 'error', text: t('omo.badNumber', { field: `agents.${role}.temperature`, min: TEMPERATURE_MIN, max: TEMPERATURE_MAX }) });
          return;
        }
        entry.temperature = value;
      }
      const skillList = listOf(draft.skills);
      if (skillList) {
        entry.skills = skillList;
      }
      // An empty field is "OMO default" (key omitted), except when the stored list is `[]`: that is "none" (only
      // ast_grep), a different and valid value that an unrelated save must keep (issue #346).
      const mcpList = listOf(draft.mcps);
      if (mcpList) {
        entry.mcps = mcpList;
      } else if (Array.isArray(agents[role]?.mcps) && (agents[role].mcps as unknown[]).length === 0 && draft.mcps.trim() === '') {
        entry.mcps = [];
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
      const value = timeoutOf(timeoutValue);
      if (value === null) {
        setMessage({ tone: 'error', text: t('omo.badTimeout', { min: QUESTION_TIMEOUT_MIN_MS, max: QUESTION_TIMEOUT_MAX_MS }) });
        return;
      }
      body.questionTimeoutMs = value;
    }
    save.mutate({ revision: current.revision, settings: body }, {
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
    if (!current) {
      return;
    }
    setMessage(null);
    reset.mutate(current.revision, {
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
        <Group gap="xs">
          <Button size="xs" variant="light" onClick={() => { void effective.refetch(); void stored.refetch(); }}>
            {t('omo.retry')}
          </Button>
        </Group>
      </Stack>
    );
  }
  if (!loaded) {
    return (
      <Stack gap="sm" component="section" aria-labelledby="omo-settings">
        <Title order={3} id="omo-settings">{t('omo.title')}</Title>
        <Text size="sm" c="dimmed" role="status">{t('omo.loading')}</Text>
      </Stack>
    );
  }
  const view: OmoEffectiveResponse | undefined = effective.data;
  // An invalid file hides the editor: the operator resets the file, then saves again (the reason shows once, below).
  const invalidReason = current.problem ?? null;
  const invalid = invalidReason !== null;

  return (
    <Stack gap="sm" component="section" aria-labelledby="omo-settings">
      <Stack gap={2}>
        <Title order={3} id="omo-settings">{t('omo.title')}</Title>
        <Text size="sm" c="dimmed">{t('omo.intro')}</Text>
      </Stack>

      {invalid ? (
        <Stack gap="xs">
          <Notice tone="error">{t('omo.invalidFile', { reason: invalidReason })}</Notice>
          <Group gap="xs">
            <Button size="xs" color="red" variant="light" onClick={resetFile} loading={reset.isPending} disabled={busy}>
              {t('omo.reset')}
            </Button>
          </Group>
        </Stack>
      ) : null}

      {!invalid && view?.problem ? <Notice tone="error">{t('omo.viewProblem', { reason: view.problem })}</Notice> : null}
      {view?.pending === true ? <Notice tone="warn">{t('omo.pending')}</Notice> : null}
      {view?.notice ? <Notice tone="warn">{view.notice}</Notice> : null}

      {view?.roles ? (
        <Table.ScrollContainer minWidth={800}>
          <Table striped withTableBorder withColumnBorders fz="sm">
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
                const row: OmoRoleRow | undefined = view.roles?.[role];
                return (
                  <Table.Tr key={role}>
                    <Table.Td>{t(`agents.roleName.${role}`)}</Table.Td>
                    <Table.Td>
                      {row?.model ?? t('omo.noModel')}
                      {row?.source === 'default' ? <Text size="xs" c="dimmed">{t('omo.fromDefault')}</Text> : null}
                      {row?.catalog_warning ? <Text size="xs" c="orange">{row.catalog_warning}</Text> : null}
                    </Table.Td>
                    <Table.Td>{row?.variant ?? t('omo.none')}</Table.Td>
                    <Table.Td>{row?.temperature ?? t('omo.omoDefault')}</Table.Td>
                    <Table.Td>{row?.skills?.join(', ') || t('omo.omoDefault')}</Table.Td>
                    <Table.Td>
                      {row?.mcps ? (row.mcps.join(', ') || t('omo.none')) : t('omo.omoDefault')}
                      {row?.mcp_warning ? <Text size="xs" c="orange">{row.mcp_warning}</Text> : null}
                    </Table.Td>
                  </Table.Tr>
                );
              })}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      ) : null}

      {view ? (
        <Text size="xs" c="dimmed">
          {t('omo.versions', {
            opencode: view.versions.opencode ?? t('omo.unknown'),
            omo: view.versions['oh-my-opencode-slim'] ?? t('omo.unknown'),
          })}
        </Text>
      ) : null}

      {invalid ? null : (
        <Stack gap="md">
          <Stack gap={2}>
            <Title order={4}>{t('omo.editTitle')}</Title>
            <Text size="xs" c="dimmed">{t('omo.mcps')}: {t('omo.mcpsHint')}</Text>
          </Stack>
          <Stack gap="md" className={classes.divided}>
            {ROLE_ORDER.map((role) => {
              const draft = draftFor(role);
              return (
                <Stack key={role} gap={4} role="group" aria-labelledby={`omo-edit-${role}`}>
                  <Title order={5} size="h4" c="dimmed" id={`omo-edit-${role}`}>{t(`agents.roleName.${role}`)}</Title>
                  <Group gap="sm" align="flex-start">
                    <TextInput label={t('omo.temperature')} w="7rem" value={draft.temperature} inputMode="decimal" disabled={busy}
                      onChange={(event) => setDraft(role, 'temperature', event.currentTarget.value)} />
                    <TextInput label={t('omo.skills')} flex="1 1 16rem" value={draft.skills} disabled={busy}
                      onChange={(event) => setDraft(role, 'skills', event.currentTarget.value)} />
                    {/* The hint is shown once above; each field still carries it for screen readers. */}
                    <TextInput label={t('omo.mcps')} flex="1 1 16rem" value={draft.mcps} inputWrapperOrder={HINT_BELOW}
                      description={<VisuallyHidden component="span">{t('omo.mcpsHint')}</VisuallyHidden>} disabled={busy}
                      onChange={(event) => setDraft(role, 'mcps', event.currentTarget.value)} />
                  </Group>
                </Stack>
              );
            })}
            <Group gap="sm" align="flex-start">
              <Textarea label={t('omo.disabledHooks')} flex="1 1 14rem" value={hooks ?? ((settings.disabled_hooks as string[] | undefined) ?? []).join(', ')}
                autosize minRows={1} disabled={busy} onChange={(event) => setHooks(event.currentTarget.value)} />
              <Textarea label={t('omo.disabledSkills')} flex="1 1 14rem" value={skills ?? ((settings.disabled_skills as string[] | undefined) ?? []).join(', ')}
                autosize minRows={1} disabled={busy} onChange={(event) => setSkills(event.currentTarget.value)} />
              <TextInput label={t('omo.questionTimeout')} flex="1 1 14rem" value={questionTimeout ?? String(settings.questionTimeoutMs ?? '')}
                inputMode="numeric" description={t('omo.questionTimeoutHint')} inputWrapperOrder={HINT_BELOW} disabled={busy}
                onChange={(event) => setQuestionTimeout(event.currentTarget.value)} />
            </Group>
          </Stack>
          <Group gap="xs">
            <Button size="xs" onClick={saveAll} loading={save.isPending} disabled={busy}>{t('omo.save')}</Button>
          </Group>
        </Stack>
      )}

      {message ? <Notice tone={message.tone === 'ok' ? 'ok' : 'error'}>{message.text}</Notice> : null}
    </Stack>
  );
}
