import { useState } from 'react';
import { Anchor, Group, Stack, Stepper, Text, useMantineTheme } from '@mantine/core';
import { useMediaQuery } from '@mantine/hooks';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';
import { useGithub, useModels, useOnboarding, useProjects, useProviders, useRoles, useSession, useStatus } from '../api/queries';
import { ErrorState, LoadingState } from '../components/StateViews';
import { GithubConnectPanel } from '../components/GithubConnectPanel';
import { OnboardingForm } from '../components/OnboardingForm';
import { Notice } from '../components/Notice';
import { PageHeader, Section } from '../components/PageLayout';
import { StatusLabel, type Tone } from '../components/StatusBadge';
import classes from '../theme/console.module.css';
import { isOfferedProvider, scopedModels } from '../components/modelUtils';
import { SETUP_STEPS, blockingSteps, firstIncompleteStep, isStepDone, type SetupFacts, type SetupStep } from '../components/setupSteps';
import { ProvidersPage } from './ProvidersPage';
import { ModelsPage } from './ModelsPage';
import { AgentsPage } from './AgentsPage';
import { McpServersPage } from './McpServersPage';

/**
 * First-run setup in one place. Each step renders the page or panel that owns it, so the wizard adds no logic of its
 * own. The active step is derived from server state on every load (nothing is stored), and any step can be reopened.
 */
export function SetupWizardPage() {
  const { t } = useTranslation();
  const theme = useMantineTheme();
  const narrow = useMediaQuery(`(max-width: ${theme.breakpoints.md})`);
  const session = useSession();
  const csrfToken = session.data?.csrf_token ?? null;
  const github = useGithub();
  const providers = useProviders();
  const models = useModels();
  const roles = useRoles();
  const projects = useProjects();
  const status = useStatus();
  const onboarding = useOnboarding();
  const [picked, setPicked] = useState<SetupStep | null>(null);

  const queries = [github, providers, models, roles, projects];
  if (queries.some((query) => query.isPending)) {
    return <LoadingState />;
  }
  const failed = queries.find((query) => query.isError);
  if (failed) {
    return <ErrorState error={failed.error} onRetry={() => void failed.refetch()} />;
  }

  const providerList = providers.data?.providers ?? [];
  const facts: SetupFacts = {
    githubOk: github.data?.ok === true,
    providerOffered: providerList.some(isOfferedProvider),
    scopedModelCount: scopedModels(models.data?.models ?? [], providerList).length,
    rolesAssigned: Object.values(roles.data?.roles ?? {}).filter((role) => role !== null && role !== undefined).length,
    projectCount: projects.data?.projects.length ?? 0,
  };
  const active = picked ?? firstIncompleteStep(facts);
  const blocking = blockingSteps(facts);
  const labels: Record<SetupStep, string> = {
    github: t('setupWizard.steps.github'),
    providers: t('setupWizard.steps.providers'),
    models: t('setupWizard.steps.models'),
    agents: t('setupWizard.steps.agents'),
    mcp: t('setupWizard.steps.mcp'),
    project: t('setupWizard.steps.project'),
    finish: t('setupWizard.steps.finish'),
  };
  // #301: on a stopped upgrade the models and agents reads are empty, so "To do" would contradict the pending notice.
  // A step with data (schema 3..7) that is done stays "Done"; a step that is not done reads "Pending migration".
  const pendingMigration = status.data?.database?.state === 'pending_migration';
  const stepStatus = (step: SetupStep) => {
    if (step === 'mcp') {
      return t('setupWizard.optional');
    }
    if (isStepDone(step, facts)) {
      return t('setupWizard.done');
    }
    if (pendingMigration && (step === 'models' || step === 'agents')) {
      return t('setupWizard.pendingMigration');
    }
    return t('setupWizard.toDo');
  };
  const stepTone: Tone = active !== 'mcp' && isStepDone(active, facts) ? 'ok'
    : pendingMigration && (active === 'models' || active === 'agents') ? 'attention' : 'idle';

  return (
    <Stack gap="lg">
      <PageHeader title={t('setupWizard.title')} description={t('setupWizard.intro')} />

      <Stepper active={SETUP_STEPS.indexOf(active)} onStepClick={(index) => setPicked(SETUP_STEPS[index] ?? null)}
        orientation={narrow ? 'vertical' : 'horizontal'} size="xs" allowNextStepsSelect
        // A short vertical list on a phone or tablet, so the step itself starts on the first screen.
        iconSize={narrow ? 26 : undefined} classNames={narrow ? { step: classes.compactStep } : undefined}>
        {SETUP_STEPS.map((step) => (
          <Stepper.Step key={step} label={labels[step]} description={stepStatus(step)} />
        ))}
      </Stepper>

      <Section title={labels[active]} meta={<StatusLabel tone={stepTone}>{stepStatus(active)}</StatusLabel>}>
        <Stack gap="md">
          {active === 'github' ? <GithubConnectPanel csrfToken={csrfToken} /> : null}
          {active === 'providers' ? <ProvidersPage embedded /> : null}
          {active === 'models' ? <ModelsPage embedded /> : null}
          {active === 'agents' ? <AgentsPage embedded /> : null}
          {active === 'mcp' ? (
            <Stack gap="md">
              <Text size="sm" c="dimmed">{t('setupWizard.mcpIntro')}</Text>
              <McpServersPage embedded />
            </Stack>
          ) : null}
          {active === 'project' ? (
            blocking.length > 0 ? (
              <Notice tone="info">
                {t('setupWizard.projectBlocked', { steps: blocking.map((step) => labels[step]).join(', ') })}
              </Notice>
            ) : (
              <OnboardingForm csrfToken={csrfToken} />
            )
          ) : null}
          {active === 'finish' ? (
            <Stack gap="sm">
              <Text size="sm">{t('setupWizard.finishProjects', { count: facts.projectCount })}</Text>
              <Text size="sm">
                {t('setupWizard.finishOnboarding', {
                  outcome: onboarding.data?.record?.status ? String(onboarding.data.record.status) : t('setupWizard.noRun'),
                })}
              </Text>
              <Text size="sm">
                {status.data?.controller.running ? t('setupWizard.controllerRunning') : t('setupWizard.controllerStopped')}
              </Text>
              <Group gap="xs">
                <Anchor component={Link} to="/" size="sm">{t('setupWizard.openOverview')}</Anchor>
                <Anchor component={Link} to="/projects" size="sm">{t('setupWizard.openProjects')}</Anchor>
              </Group>
            </Stack>
          ) : null}
        </Stack>
      </Section>
    </Stack>
  );
}
