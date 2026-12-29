import { ActionIcon, Alert, AppShell, Box, Burger, Group, Menu, NavLink, ScrollArea, SegmentedControl, Text,
  useMantineColorScheme } from '@mantine/core';
import { useDisclosure } from '@mantine/hooks';
import {
  Activity, Bot, Boxes, Brain, Cable, Cpu, FolderKanban, KeyRound, LayoutDashboard, LogOut, Monitor, Moon, Package,
  Rocket, ScrollText, Settings, Stethoscope, Sun, UserRound, type LucideIcon,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Link, Outlet, useLocation } from 'react-router';
import { errorText } from '../api/errors';
import { POLL_MS, useLogout, useSession, useStatus } from '../api/queries';
import { ApplyBarHost } from './ApplyBar';
import { Notice } from './Notice';

type NavItem = { path: string; labelKey: 'nav.overview' | 'nav.setup' | 'nav.projects' | 'nav.sessions' | 'nav.aiAgents' |
  'nav.aiProviders' | 'nav.models' | 'nav.mcpServers' | 'nav.logs' | 'nav.memory' | 'nav.troubleshooting' |
  'nav.releases' | 'nav.settings'; icon: LucideIcon };

// The thirteen sections of the console, in order. Every entry has its own page; Setup can always be reopened.
export const NAV_ITEMS: NavItem[] = [
  { path: '/', labelKey: 'nav.overview', icon: LayoutDashboard },
  { path: '/setup', labelKey: 'nav.setup', icon: Rocket },
  { path: '/projects', labelKey: 'nav.projects', icon: FolderKanban },
  { path: '/sessions', labelKey: 'nav.sessions', icon: Activity },
  { path: '/ai-agents', labelKey: 'nav.aiAgents', icon: Bot },
  { path: '/ai-providers', labelKey: 'nav.aiProviders', icon: Cable },
  { path: '/models', labelKey: 'nav.models', icon: Cpu },
  { path: '/mcp-servers', labelKey: 'nav.mcpServers', icon: Boxes },
  { path: '/logs', labelKey: 'nav.logs', icon: ScrollText },
  { path: '/memory', labelKey: 'nav.memory', icon: Brain },
  { path: '/troubleshooting', labelKey: 'nav.troubleshooting', icon: Stethoscope },
  { path: '/releases', labelKey: 'nav.releases', icon: Package },
  { path: '/settings', labelKey: 'nav.settings', icon: Settings },
];

export function AppLayout() {
  const { t } = useTranslation();
  const location = useLocation();
  const [mobileOpened, mobileHandlers] = useDisclosure();
  const [desktopOpened, desktopHandlers] = useDisclosure(true);
  const session = useSession();
  const logout = useLogout(session.data?.csrf_token ?? null);
  // #301: the status poll runs on every view, so the notice clears on its own once the controller has migrated.
  const status = useStatus({ refetchInterval: POLL_MS });
  const pendingMigration = status.data?.database?.state === 'pending_migration';

  return (
    <AppShell
      header={{ height: 52 }}
      navbar={{ width: 232, breakpoint: 'sm', collapsed: { mobile: !mobileOpened, desktop: !desktopOpened } }}
      padding="md"
    >
      <AppShell.Header>
        <Group h="100%" px="md" justify="space-between" wrap="nowrap">
          <Group gap="xs" wrap="nowrap">
            <Burger opened={mobileOpened} onClick={mobileHandlers.toggle} hiddenFrom="sm" size="sm"
              aria-label={t('nav.toggleSidebar')} />
            <Burger opened={desktopOpened} onClick={desktopHandlers.toggle} visibleFrom="sm" size="sm"
              aria-label={t('nav.toggleSidebar')} />
            <Text fw={600} size="sm">{t('app.name')}</Text>
          </Group>
          <Group gap="xs" wrap="nowrap">
            <ThemeSwitch />
            <AccountMenu onSignOut={() => logout.mutate()} signingOut={logout.isPending} />
          </Group>
        </Group>
      </AppShell.Header>

      <AppShell.Navbar aria-label={t('nav.sidebarLabel')}>
        <ScrollArea p="xs">
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            const active = item.path === '/' ? location.pathname === '/' : location.pathname.startsWith(item.path);
            return (
              <NavLink key={item.path} component={Link} to={item.path} label={t(item.labelKey)} active={active}
                leftSection={<Icon size={16} aria-hidden="true" />} onClick={mobileHandlers.close} />
            );
          })}
        </ScrollArea>
      </AppShell.Navbar>

      <AppShell.Main>
        {logout.isError ? (
          <Alert color="red" variant="light" role="alert" mb="md">{errorText(logout.error, t)}</Alert>
        ) : null}
        {pendingMigration ? <Box mb="md"><Notice tone="warn">{t('app.pendingMigration')}</Notice></Box> : null}
        <ApplyBarHost>
          <Outlet />
        </ApplyBarHost>
      </AppShell.Main>
    </AppShell>
  );
}

type ColorChoice = 'light' | 'dark' | 'auto';

/** Full segmented control on wide screens; a compact icon menu on phones, so the header never overflows. */
function ThemeSwitch() {
  const { t } = useTranslation();
  const { colorScheme, setColorScheme } = useMantineColorScheme();
  const choose = (value: string) => setColorScheme(value as ColorChoice);
  const options: { value: ColorChoice; label: string; icon: LucideIcon }[] = [
    { value: 'light', label: t('theme.light'), icon: Sun },
    { value: 'dark', label: t('theme.dark'), icon: Moon },
    { value: 'auto', label: t('theme.system'), icon: Monitor },
  ];
  const Current = options.find((option) => option.value === colorScheme)?.icon ?? Monitor;
  return (
    <>
      <Box visibleFrom="sm">
        <SegmentedControl size="xs" aria-label={t('theme.label')} value={colorScheme} onChange={choose}
          data={options.map((option) => ({ value: option.value, label: option.label }))} />
      </Box>
      <Menu position="bottom-end" withinPortal>
        <Menu.Target>
          <ActionIcon variant="default" size="lg" hiddenFrom="sm" aria-label={t('theme.label')}>
            <Current size={16} aria-hidden="true" />
          </ActionIcon>
        </Menu.Target>
        <Menu.Dropdown>
          <Menu.Label>{t('theme.label')}</Menu.Label>
          {options.map((option) => (
            <Menu.Item key={option.value} leftSection={<option.icon size={14} aria-hidden="true" />}
              onClick={() => choose(option.value)}
              fw={colorScheme === option.value ? 700 : 400}>
              {option.label}
            </Menu.Item>
          ))}
        </Menu.Dropdown>
      </Menu>
    </>
  );
}

/** Account actions: change password and sign out. One menu for both, so the header stays compact on phones. */
function AccountMenu({ onSignOut, signingOut }: { onSignOut: () => void; signingOut: boolean }) {
  const { t } = useTranslation();
  return (
    <Menu position="bottom-end" withinPortal>
      <Menu.Target>
        <ActionIcon variant="default" size="lg" aria-label={t('action.account')} loading={signingOut}>
          <UserRound size={16} aria-hidden="true" />
        </ActionIcon>
      </Menu.Target>
      <Menu.Dropdown>
        <Menu.Item component={Link} to="/account/password" leftSection={<KeyRound size={14} aria-hidden="true" />}>
          {t('action.changePassword')}
        </Menu.Item>
        <Menu.Divider />
        <Menu.Item color="red" leftSection={<LogOut size={14} aria-hidden="true" />} onClick={onSignOut}>
          {t('action.signOut')}
        </Menu.Item>
      </Menu.Dropdown>
    </Menu>
  );
}
