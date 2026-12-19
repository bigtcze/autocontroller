import { useState } from 'react';
import { Button, Checkbox, Select, Stack, Text } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { errorText } from '../api/errors';
import { useGithubProjects, useGithubRepositories, useOnboarding, useStartOnboarding } from '../api/queries';
import { Notice } from './Notice';
import { LoadingState } from './StateViews';

const NEW_PROJECT = 'new';

/**
 * Adds one repository: pick it, pick or create its Project, optionally add the ruleset, confirm what setup does, then
 * start it. The latest run is polled until it leaves `running`. Standalone for reuse by the setup wizard (#126).
 */
export function OnboardingForm({ csrfToken }: { csrfToken: string | null }) {
  const { t } = useTranslation();
  const repositories = useGithubRepositories(true);
  const [repo, setRepo] = useState<string | null>(null);
  const owner = repo ? repo.split('/')[0] : null;
  const projects = useGithubProjects(owner);
  const [projectChoice, setProjectChoice] = useState<string>(NEW_PROJECT);
  const [addRuleset, setAddRuleset] = useState(false);
  const [consent, setConsent] = useState(false);
  const onboarding = useOnboarding();
  const start = useStartOnboarding(csrfToken);
  const [launched, setLaunched] = useState(false);

  if (repositories.isPending) {
    return <LoadingState />;
  }

  const repoOptions = (repositories.data?.repositories ?? []).map((item) => ({
    value: String(item.repo),
    label: item.configured === true ? `${String(item.repo)} (${t('onboarding.repoConfigured')})` : String(item.repo),
    disabled: item.configured === true,
  }));
  const projectOptions = [
    { value: NEW_PROJECT, label: t('onboarding.projectNew') },
    ...(projects.data?.projects ?? []).map((project) => ({
      value: String(project.number),
      label: `${String(project.title)} (#${String(project.number)})`,
    })),
  ];
  const canSubmit = repo !== null && consent && !start.isPending;

  const submit = () => {
    if (!repo) {
      return;
    }
    setLaunched(false);
    start.mutate({
      url: `https://github.com/${repo}`,
      add_ruleset: addRuleset,
      project_number: projectChoice === NEW_PROJECT ? null : Number(projectChoice),
    }, {
      onSuccess: () => {
        setLaunched(true);
        setConsent(false);
      },
    });
  };

  const record = onboarding.data?.record ?? null;

  return (
    <Stack gap="md">
      <Text size="sm" c="dimmed">{t('onboarding.intro')}</Text>
      {repositories.isError ? <Notice tone="error">{errorText(repositories.error, t)}</Notice> : null}
      <Select label={t('onboarding.repo')} placeholder={t('onboarding.repoSearch')} searchable data={repoOptions}
        value={repo} onChange={(value) => { setRepo(value); setProjectChoice(NEW_PROJECT); }}
        nothingFoundMessage={t('onboarding.repoSearch')} />
      {repo ? (
        <Select label={t('onboarding.project')} data={projectOptions} value={projectChoice}
          onChange={(value) => setProjectChoice(value ?? NEW_PROJECT)} allowDeselect={false} />
      ) : null}
      {projects.isError ? <Notice tone="error">{errorText(projects.error, t)}</Notice> : null}
      <Text size="sm" c="dimmed">{t('onboarding.projectHint')}</Text>
      <Checkbox label={t('onboarding.ruleset')} description={t('onboarding.rulesetHint')} checked={addRuleset}
        onChange={(event) => setAddRuleset(event.currentTarget.checked)} />
      <Stack gap={4}>
        <Text size="sm" fw={600}>{t('onboarding.consentTitle')}</Text>
        <Text size="sm">{t('onboarding.consentClone')}</Text>
        <Text size="sm">{t('onboarding.consentProject')}</Text>
        <Text size="sm">{t('onboarding.consentImport')}</Text>
        <Text size="sm">{t('onboarding.consentBootstrap')}</Text>
        <Text size="sm">{t('onboarding.consentAi')}</Text>
        <Text size="sm">{t('onboarding.consentCosts')}</Text>
      </Stack>
      <Checkbox label={t('onboarding.consentCheck')} checked={consent}
        onChange={(event) => setConsent(event.currentTarget.checked)} />
      {start.isError ? <Notice tone="error">{errorText(start.error, t)}</Notice> : null}
      {launched ? <Notice tone="info">{t('onboarding.running', { repo: repo ?? '' })}</Notice> : null}
      {record ? <OnboardingOutcome record={record} /> : null}
      <Button style={{ alignSelf: 'flex-start' }} onClick={submit} disabled={!canSubmit} loading={start.isPending}>
        {t('onboarding.submit')}
      </Button>
    </Stack>
  );
}

/** The latest onboarding run: running, completed or failed, with the controller's message. */
function OnboardingOutcome({ record }: { record: { status?: unknown; message?: unknown; repo?: unknown } }) {
  const { t } = useTranslation();
  const repo = String(record.repo ?? '');
  if (record.status === 'running') {
    return <Notice tone="info">{t('onboarding.running', { repo })}</Notice>;
  }
  if (record.status === 'completed') {
    return <Notice tone="ok">{t('onboarding.completed', { repo })}</Notice>;
  }
  if (record.status === 'failed') {
    return <Notice tone="error">{t('onboarding.failed', { message: String(record.message ?? '') })}</Notice>;
  }
  return null;
}
