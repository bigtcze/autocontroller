import { Alert, Anchor, Box, Group, Stack, Text, Title } from '@mantine/core';
import { Notice } from './Notice';
import { useTranslation } from 'react-i18next';
import type { Provider, ProviderConnection } from '../api/client';
import { useDisconnect } from '../api/queries';
import { errorText } from '../api/errors';
import { ConfirmButton } from './ConfirmButton';
import { ConnectOauthPanel } from './ConnectOauthPanel';
import { StatusLabel } from './StatusBadge';
import { ProviderMethodForm } from './ProviderMethodForm';
import { connectionNeedsAuth, envNames, isSupportedMethod, readConnectionStatus, safeHttpUrl } from './providerUtils';

/**
 * Connection state and connect actions for one provider. Credentials are never shown: a connection shows its label
 * and method only. Reusable by the setup wizard (#126).
 */
export function ProviderConnectionPanel({ provider, csrfToken }: { provider: Provider; csrfToken: string | null }) {
  const { t } = useTranslation();
  const disconnect = useDisconnect(provider.id, csrfToken);
  const methods = provider.methods.filter(isSupportedMethod);

  return (
    <Stack gap="md">
      <Title order={3}>{provider.name ?? provider.id}</Title>

      <Stack gap="xs">
        <Title order={4}>{t('providers.connections')}</Title>
        {provider.connections.length === 0 ? <Text size="sm" c="dimmed">{t('providers.noConnections')}</Text> : null}
        {provider.connections.map((connection) => (
          <ConnectionRow key={connection.id ?? connection.name ?? connection.type} connection={connection}
            onDisconnect={connection.id ? () => disconnect.mutate(connection.id!) : undefined}
            disconnecting={disconnect.isPending} />
        ))}
        {disconnect.isError ? <Notice tone="error">{errorText(disconnect.error, t)}</Notice> : null}
      </Stack>

      {methods.filter((m) => m.type === 'env').map((method) => (
        <Alert key={`env-${envNames(method).join(',')}`} variant="light" color="gray">
          {t('providers.envInfo', { names: envNames(method).join(', ') })}
        </Alert>
      ))}

      {/* Ids come from each method's position in the provider's full list, so two methods never share a DOM id. */}
      {provider.methods.map((method, index) => {
        if (!isSupportedMethod(method)) {
          return null;
        }
        if (method.type === 'oauth') {
          return <ConnectOauthPanel key={`m-${index}`} provider={provider} method={method} index={index} csrfToken={csrfToken} />;
        }
        if (method.type === 'key' || method.type === 'external') {
          return <ProviderMethodForm key={`m-${index}`} provider={provider} method={method} index={index} csrfToken={csrfToken} />;
        }
        return null;
      })}
    </Stack>
  );
}

function ConnectionRow({ connection, onDisconnect, disconnecting }: {
  connection: ProviderConnection;
  onDisconnect?: () => void;
  disconnecting: boolean;
}) {
  const { t } = useTranslation();
  const isEnv = connection.type === 'env';
  const status = readConnectionStatus(connection.status);
  const needsAuth = connectionNeedsAuth(connection);
  const link = safeHttpUrl(status?.url);
  return (
    <Group justify="space-between" wrap="nowrap" gap="sm" align="flex-start" maw="36rem">
      <Stack gap={2}>
        <Text size="sm" fw={500}>
          {isEnv ? t('providers.envConnection') : (connection.label ?? t('providers.credentialConnection'))}
        </Text>
        {!isEnv && connection.method ? <Text size="xs" c="dimmed">{connection.method}</Text> : null}
        {needsAuth ? (
          <Stack gap={2}>
            <Box><StatusLabel tone="attention">{t('providers.needsSignIn')}</StatusLabel></Box>
            {status?.message ? <Text size="xs">{status.message}</Text> : null}
            <Text size="xs" c="dimmed">{t('providers.needsSignInHint')}</Text>
            {link ? (
              <Anchor href={link} target="_blank" rel="noopener noreferrer" size="xs">{t('providers.needsSignInLink')}</Anchor>
            ) : null}
          </Stack>
        ) : null}
      </Stack>
      {onDisconnect ? (
        <ConfirmButton
          label={t('providers.disconnect')}
          title={t('providers.disconnectTitle')}
          body={t('providers.disconnectBody')}
          confirmLabel={t('providers.disconnectConfirm')}
          cancelLabel={t('providers.cancel')}
          onConfirm={onDisconnect}
          loading={disconnecting}
        />
      ) : null}
    </Group>
  );
}
