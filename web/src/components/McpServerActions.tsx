import { Alert, Button, Group, Stack, Text, Title } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import type { McpServer } from '../api/client';
import { errorText } from '../api/errors';
import { useMcpTools, useProviderDetail, useTestMcp } from '../api/queries';
import { Notice } from './Notice';
import { ConnectOauthPanel } from './ConnectOauthPanel';
import { StatusBadge } from './StatusBadge';
import { stripToolPrefix } from './mcpForm';
import { statusValue } from './mcpStatus';

/**
 * Tools, test and sign-in for one server. Tools load on demand; a server that is not connected has none. Test connects
 * an enabled server now. A remote server that needs a sign-in gets the provider OAuth panel when its integration can
 * be loaded (see useProviderDetail); otherwise it shows a hint.
 */
export function McpServerActions({ server, csrfToken }: { server: McpServer; csrfToken: string | null }) {
  const { t } = useTranslation();
  const tools = useMcpTools(server.name);
  const test = useTestMcp(server.name, csrfToken);
  const disabled = server.entry?.disabled === true;
  const needsAuth = server.status?.status === 'needs_auth';
  const integrationId = server.integration_id ?? null;

  return (
    <Stack gap="md">
      <Title order={4}>{t('mcp.toolsTitle')}</Title>
      <Group>
        <Button size="xs" variant="default" onClick={() => tools.mutate(undefined)} loading={tools.isPending}>
          {t('mcp.tools')}
        </Button>
        <Button size="xs" variant="default" onClick={() => test.mutate(undefined)} loading={test.isPending}
          disabled={disabled}>
          {t('mcp.test')}
        </Button>
      </Group>
      {disabled ? <Text size="xs" c="dimmed">{t('mcp.testDisabled')}</Text> : null}
      {tools.isError ? <Notice tone="error">{errorText(tools.error, t)}</Notice> : null}
      {tools.isSuccess ? <ToolList name={server.name} tools={tools.data.tools} connected={tools.data.status?.status === 'connected'} /> : null}
      {test.isError ? <Notice tone="error">{errorText(test.error, t)}</Notice> : null}
      {test.isSuccess ? (
        <Stack gap="xs">
          <Text size="sm">{t('mcp.testResultLabel')}</Text>
          <StatusBadge kind="mcp" value={statusValue(test.data.status)} />
          {typeof test.data.status.error === 'string' && test.data.status.error !== '' ? (
            <Alert color="red" variant="light">{test.data.status.error}</Alert>
          ) : null}
        </Stack>
      ) : null}
      {needsAuth && integrationId ? (
        <OauthSignIn integrationId={integrationId} csrfToken={csrfToken} />
      ) : needsAuth ? (
        <Notice tone="warn">{t('mcp.oauthNoIntegration')}</Notice>
      ) : null}
    </Stack>
  );
}

function ToolList({ name, tools, connected }: { name: string; tools: string[]; connected: boolean }) {
  const { t } = useTranslation();
  if (!connected) {
    return <Text size="sm" c="dimmed">{t('mcp.toolsEmpty')}</Text>;
  }
  if (tools.length === 0) {
    return <Text size="sm" c="dimmed">{t('mcp.toolsNone')}</Text>;
  }
  return (
    <Stack gap={4} role="list" aria-label={t('mcp.toolsTitle')}>
      {tools.map((tool) => (
        <Text key={tool} role="listitem" size="sm" ff="monospace" title={tool}>{stripToolPrefix(tool, name)}</Text>
      ))}
    </Stack>
  );
}

/**
 * The provider OAuth panel for the MCP integration. The provider detail route does not hide MCP integrations, so the
 * same ConnectOauthPanel completes the sign-in. The integration is shown only once its detail has loaded.
 */
function OauthSignIn({ integrationId, csrfToken }: { integrationId: string; csrfToken: string | null }) {
  const { t } = useTranslation();
  const detail = useProviderDetail(integrationId, true);
  if (detail.isPending) {
    return null;
  }
  if (detail.isError) {
    return <Notice tone="error">{errorText(detail.error, t)}</Notice>;
  }
  const oauth = detail.data.methods.find((method) => method.type === 'oauth');
  if (!oauth) {
    return <Notice tone="warn">{t('mcp.oauthNoIntegration')}</Notice>;
  }
  return (
    <Stack gap="sm">
      <Notice tone="warn">{t('mcp.oauthNeeds')}</Notice>
      <ConnectOauthPanel provider={detail.data} method={oauth} index={0} csrfToken={csrfToken} />
    </Stack>
  );
}
