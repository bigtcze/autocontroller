import { Stack } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { useModels, useProviders, useRoles, useSession, useStatus } from '../api/queries';
import { ErrorState, EmptyState, LoadingState } from '../components/StateViews';
import { RoleSelector, type RoleName } from '../components/RoleSelector';
import { OmoSettingsSection } from '../components/OmoSettingsSection';
import { scopedModels } from '../components/modelUtils';
import { PageHeader } from '../components/PageLayout';
import classes from '../theme/console.module.css';

/** The five native agent roles, in the order the controller lists them. */
const ROLES: RoleName[] = ['orchestrator', 'oracle', 'fixer', 'designer', 'explorer'];

/**
 * AI Agents: the model and reasoning effort for each native role, chosen from the catalog. Each role is saved on its
 * own. Changes take effect after Apply (or a runtime restart), the same pending notice the Overview shows.
 */
export function AgentsPage({ embedded = false }: { embedded?: boolean }) {
  const { t } = useTranslation();
  const session = useSession();
  const csrfToken = session.data?.csrf_token ?? null;
  const roles = useRoles();
  const models = useModels();
  const providers = useProviders();
  const status = useStatus();
  // #301: a stopped upgrade. Pending with no stored role means the roles were not read, not that they are unassigned.
  const pendingMigration = status.data?.database?.state === 'pending_migration';

  if (roles.isPending || models.isPending || providers.isPending || status.isPending) {
    return <LoadingState />;
  }
  if (roles.isError) {
    return <ErrorState error={roles.error} onRetry={() => roles.refetch()} />;
  }
  if (models.isError) {
    return <ErrorState error={models.error} onRetry={() => models.refetch()} />;
  }
  if (providers.isError) {
    return <ErrorState error={providers.error} onRetry={() => providers.refetch()} />;
  }

  // Only models of offered providers can be chosen; a stored value outside this list gets the warning in RoleSelector.
  const catalog = scopedModels(models.data.models, providers.data.providers);
  // Pending with no stored role: the roles were not read, so they are not shown as unassigned or editable (#301).
  // A schema the readers can read keeps its stored roles visible, whatever the state says.
  const storedRoles = ROLES.filter((role) => roles.data.roles[role] != null);
  const rolesPending = pendingMigration && storedRoles.length === 0;

  return (
    <Stack gap="lg">
      <PageHeader title={embedded ? undefined : t('agents.title')} description={t('agents.intro')} />

      {rolesPending ? <EmptyState message={t('agents.rolesPending')} /> : null}
      {!rolesPending && catalog.length === 0 ? (
        <EmptyState message={pendingMigration ? t('agents.catalogPending') : t('agents.catalogEmpty')} />
      ) : null}

      {rolesPending ? null : (
        <Stack gap="lg" className={classes.divided}>
          {ROLES.map((role) => (
            <RoleSelector key={role} role={role} label={t(`agents.roleName.${role}`)} description={t(`agents.roles.${role}`)}
              stored={roles.data.roles[role] ?? null} catalog={catalog} csrfToken={csrfToken} />
          ))}
        </Stack>
      )}

      {rolesPending ? null : <OmoSettingsSection csrfToken={csrfToken} />}
    </Stack>
  );
}
