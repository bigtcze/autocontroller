import { Badge, Group, Stack, Switch, Text, UnstyledButton } from '@mantine/core';
import { useTranslation } from 'react-i18next';
import type { McpServer } from '../api/client';
import { EmptyState } from './StateViews';
import { Notice } from './Notice';
import { StatusBadge, StatusLabel } from './StatusBadge';
import { DEFAULT_SERVERS, statusValue } from './mcpStatus';
import classes from '../theme/console.module.css';

/**
 * Every configured MCP server: name, type, the Default and Legacy badges, the runtime status with its error, and a
 * per-server enable switch. A legacy entry is read only. Each row is a button, so the list is keyboard reachable and
 * the selected server is announced with aria-pressed.
 */
export function McpServerList({ servers, selectedName, onSelect, onToggle, togglingName, runtimeError, runtimeStarting = false }: {
  servers: McpServer[];
  selectedName: string | null;
  onSelect: (server: McpServer) => void;
  onToggle: (server: McpServer, enabled: boolean) => void;
  togglingName: string | null;
  runtimeError: string | null;
  runtimeStarting?: boolean;
}) {
  const { t } = useTranslation();
  return (
    <Stack gap="sm">
      {runtimeStarting ? <Notice tone="info">{t('restart.runtimeStarting')}</Notice> : null}
      {runtimeError ? <Notice tone="warn">{t('mcp.runtimeError', { message: runtimeError })}</Notice> : null}
      {servers.length === 0 ? <EmptyState message={t('mcp.empty')} /> : null}
      <Stack gap={4} role="group" aria-label={t('mcp.list')}>
        {servers.map((server) => {
          const disabled = server.entry?.disabled === true;
          const type = server.entry?.type === 'remote' ? t('mcp.typeRemote') : t('mcp.typeLocal');
          return (
            <Group key={`${server.source}-${server.name}`} gap="xs" wrap="nowrap" align="flex-start"
              className={classes.choice} data-selected={server.name === selectedName || undefined}>
              <UnstyledButton onClick={() => onSelect(server)} aria-pressed={server.name === selectedName}
                style={{ flex: 1, minWidth: 0 }}>
                <Group gap="xs" wrap="wrap">
                  <Text size="sm" fw={500} ff="monospace">{server.name}</Text>
                  <Text size="xs" c="dimmed">{type}</Text>
                  {server.source === 'native' && DEFAULT_SERVERS.has(server.name) ? (
                    <Badge color="gray" size="sm">{t('mcp.defaultBadge')}</Badge>
                  ) : null}
                  {server.source === 'legacy' ? <Badge color="gray" variant="outline" size="sm">{t('mcp.legacyBadge')}</Badge> : null}
                </Group>
                <Group gap="sm" mt={4}>
                  <StatusBadge kind="mcp" value={server.status ? statusValue(server.status) : 'unknown'} />
                  {disabled ? <StatusLabel tone="idle">{t('mcp.disabledBadge')}</StatusLabel> : null}
                </Group>
                {typeof server.status?.error === 'string' && server.status.error !== '' ? (
                  <Text size="xs" c="red" mt={4} style={{ wordBreak: 'break-word' }}>
                    {t('mcp.errorLabel', { message: server.status.error })}
                  </Text>
                ) : null}
                {server.source === 'legacy' ? <Text size="xs" c="dimmed" mt={4}>{t('mcp.legacyNote')}</Text> : null}
              </UnstyledButton>
              {server.source === 'native' ? (
                <Switch size="sm" aria-label={`${t('mcp.enabledToggle')}: ${server.name}`} checked={!disabled}
                  disabled={togglingName === server.name}
                  onChange={(event) => onToggle(server, event.currentTarget.checked)} />
              ) : null}
            </Group>
          );
        })}
      </Stack>
    </Stack>
  );
}
