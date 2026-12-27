import { Paper, Stack, Text, Title } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import { useModels, useProviders, useRoles, useSession } from '../api/queries';
import { ErrorState, EmptyState, LoadingState } from '../components/StateViews';
import { RoleSelector, type RoleName } from '../components/RoleSelector';
import { scopedModels } from '../components/modelUtils';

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

  if (roles.isPending || models.isPending || providers.isPending) {
    return <LoadingState />;
  }
  if (roles.isError) {
    return <ErrorState error={roles.error} onRetry={() => void roles.refetch()} />;
  }
  if (models.isError) {
    return <ErrorState error={models.error} onRetry={() => void models.refetch()} />;
  }
  if (providers.isError) {
    return <ErrorState error={providers.error} onRetry={() => void providers.refetch()} />;
  }

  // Only models of offered providers can be chosen; a stored value outside this list gets the warning in RoleSelector.
  const catalog = scopedModels(models.data.models, providers.data.providers);

  return (
    <Stack gap="lg">
      <Stack gap={2}>
        {embedded ? null : <Title order={2}>{t('agents.title')}</Title>}
        <Text size="sm" c="dimmed">{t('agents.intro')}</Text>
      </Stack>

      {catalog.length === 0 ? <EmptyState message={t('agents.catalogEmpty')} /> : null}

      {ROLES.map((role) => (
        <Paper key={role} withBorder p="md" radius="md">
          <RoleSelector role={role} label={t(`agents.roleName.${role}`)} description={t(`agents.roles.${role}`)}
            stored={roles.data.roles[role] ?? null} catalog={catalog} csrfToken={csrfToken} />
        </Paper>
      ))}
    </Stack>
  );
}
