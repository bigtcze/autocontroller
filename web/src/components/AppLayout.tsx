import { ActionIcon, Alert, AppShell, Box, Group, Menu, NavLink, ScrollArea, SegmentedControl, Stack, Text,
  useMantineColorScheme, VisuallyHidden } from '@mantine/core';
import { useDisclosure } from '@mantine/hooks';
import { useQueryClient } from '@tanstack/react-query';
import { useEffect, useRef, type Ref } from 'react';
import {
  Activity, Bot, Boxes, Brain, Cable, Cpu, FolderKanban, KeyRound, LayoutDashboard, LogOut, Monitor, Moon, Package,
  PanelLeftClose, PanelLeftOpen, Rocket, ScrollText, Settings, Stethoscope, Sun, UserRound, type LucideIcon,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Link, Outlet, useLocation } from 'react-router';
import { errorText } from '../api/errors';
import { POLL_MS, useLogout, useSession, useStatus } from '../api/queries';
import { ApplyBarHost } from './ApplyBar';
import { Notice } from './Notice';
import classes from '../theme/console.module.css';

type NavItem = { path: string; labelKey: 'nav.overview' | 'nav.setup' | 'nav.projects' | 'nav.sessions' | 'nav.aiAgents' |
  'nav.aiProviders' | 'nav.models' | 'nav.mcpServers' | 'nav.logs' | 'nav.memory' | 'nav.troubleshooting' |
  'nav.releases' | 'nav.settings'; icon: LucideIcon };
type NavGroup = { labelKey: 'nav.groupWork' | 'nav.groupConfiguration' | 'nav.groupDiagnostics'; items: NavItem[] };

// The sections of the console, grouped by operator task. Every entry has its own page; Setup can always be reopened.
const NAV_GROUPS: NavGroup[] = [
  { labelKey: 'nav.groupWork', items: [
    { path: '/', labelKey: 'nav.overview', icon: LayoutDashboard },
    { path: '/projects', labelKey: 'nav.projects', icon: FolderKanban },
    { path: '/sessions', labelKey: 'nav.sessions', icon: Activity },
    { path: '/releases', labelKey: 'nav.releases', icon: Package },
  ] },
  { labelKey: 'nav.groupConfiguration', items: [
    { path: '/ai-agents', labelKey: 'nav.aiAgents', icon: Bot },
    { path: '/ai-providers', labelKey: 'nav.aiProviders', icon: Cable },
    { path: '/models', labelKey: 'nav.models', icon: Cpu },
    { path: '/mcp-servers', labelKey: 'nav.mcpServers', icon: Boxes },
    { path: '/settings', labelKey: 'nav.settings', icon: Settings },
    { path: '/setup', labelKey: 'nav.setup', icon: Rocket },
  ] },
  { labelKey: 'nav.groupDiagnostics', items: [
    { path: '/logs', labelKey: 'nav.logs', icon: ScrollText },
    { path: '/memory', labelKey: 'nav.memory', icon: Brain },
    { path: '/troubleshooting', labelKey: 'nav.troubleshooting', icon: Stethoscope },
  ] },
];

export const NAV_ITEMS: NavItem[] = NAV_GROUPS.flatMap((group) => group.items);

const NAV_ID = 'console-navigation';

export function AppLayout() {
  const { t } = useTranslation();
  const location = useLocation();
  const [mobileOpened, mobileHandlers] = useDisclosure();
  const [desktopOpened, desktopHandlers] = useDisclosure(true);
  const phoneToggle = useRef<HTMLButtonElement>(null);
  // Escape closes the phone menu and returns focus to its toggle. An open header menu or dialog takes Escape itself.
  const closeMobile = mobileHandlers.close;
  useEffect(() => {
    if (!mobileOpened) {
      return;
    }
    const onKeyDown = (event: KeyboardEvent) => {
      const inPopup = event.target instanceof Element
        && event.target.closest('[role="menu"], [role="dialog"], [aria-haspopup][aria-expanded="true"]') !== null;
      if (event.key === 'Escape' && !inPopup) {
        closeMobile();
        phoneToggle.current?.focus();
      }
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [mobileOpened, closeMobile]);
  const session = useSession();
  const logout = useLogout(session.data?.csrf_token ?? null);
  // #301: the status poll runs on every view, so the notice clears on its own once the controller has migrated.
  const status = useStatus({ refetchInterval: POLL_MS });
  const dbState = status.data?.database?.state;
  const pendingMigration = dbState === 'pending_migration';
  // The views that were empty or unknown while pending (roles, models, releases, settings, catalog...) do not poll, so when
  // the database leaves pending they are refetched once, here, not left stale until a reload (#301).
  const queryClient = useQueryClient();
  const wasPending = useRef(false);
  useEffect(() => {
    if (pendingMigration) {
      wasPending.current = true;
    } else if (wasPending.current && dbState !== undefined) {
      wasPending.current = false;
      void queryClient.invalidateQueries({ predicate: (query) => !['session', 'setup'].includes(String(query.queryKey[0])) });
    }
  }, [pendingMigration, dbState, queryClient]);
  // A failed activation exits 70 and systemd restarts the controller unit after a delay, so it is not running and not
  // simply starting (#301). The unit fields are the ones StatusOut reports; the failure is shown only while pending.
  const unit = status.data?.controller?.unit;
  const migrationFailed = pendingMigration && unit !== undefined
    && (unit.state === 'failed' || (unit.state === 'activating' && unit.sub === 'auto-restart'));

  return (
    <AppShell
      header={{ height: 52 }}
      navbar={{ width: 224, breakpoint: 'sm', collapsed: { mobile: !mobileOpened, desktop: !desktopOpened } }}
      padding={{ base: 'md', sm: 'xl' }}
    >
      <AppShell.Header className={classes.header}>
        <Group h="100%" px="sm" justify="space-between" wrap="nowrap">
          <Group gap="xs" wrap="nowrap">
            <Box hiddenFrom="sm">
              <SidebarToggle ref={phoneToggle} opened={mobileOpened} onToggle={mobileHandlers.toggle} />
            </Box>
            <Box visibleFrom="sm">
              <SidebarToggle opened={desktopOpened} onToggle={desktopHandlers.toggle} />
            </Box>
            <Text fw={600} size="sm">{t('app.name')}</Text>
          </Group>
          <Group gap="xs" wrap="nowrap">
            <ThemeSwitch />
            <AccountMenu onSignOut={() => logout.mutate()} signingOut={logout.isPending} />
          </Group>
        </Group>
      </AppShell.Header>

      <AppShell.Navbar id={NAV_ID} aria-label={t('nav.sidebarLabel')} className={classes.navbar}
        data-mobile-hidden={!mobileOpened || undefined} data-desktop-hidden={!desktopOpened || undefined}>
        <ScrollArea p="xs">
          <Stack gap="md" pt={4}>
            {NAV_GROUPS.map((group) => (
              <div key={group.labelKey} role="group" aria-labelledby={`${NAV_ID}-${group.labelKey}`}>
                <Text component="div" id={`${NAV_ID}-${group.labelKey}`} className={classes.navHeading}>
                  {t(group.labelKey)}
                </Text>
                {group.items.map((item) => {
                  const Icon = item.icon;
                  const exact = location.pathname === item.path;
                  const active = exact || (item.path !== '/' && location.pathname.startsWith(`${item.path}/`));
                  // A detail page keeps its section marked, but only the section's own page is the current page.
                  return (
                    <NavLink key={item.path} component={Link} to={item.path} label={t(item.labelKey)} active={active}
                      aria-current={exact ? 'page' : active ? 'true' : undefined} className={classes.navLink}
                      classNames={{ section: classes.navSection }}
                      leftSection={<Icon size={15} aria-hidden="true" />} onClick={mobileHandlers.close} />
                  );
                })}
              </div>
            ))}
          </Stack>
        </ScrollArea>
      </AppShell.Navbar>

      <AppShell.Main>
        <div className={classes.page}>
          {logout.isError ? (
            <Alert color="red" variant="light" role="alert" mb="md">{errorText(logout.error, t)}</Alert>
          ) : null}
          {migrationFailed ? <Box mb="md"><Notice tone="error">{t('app.migrationFailed')}</Notice></Box> : null}
          {pendingMigration && !migrationFailed ? <Box mb="md"><Notice tone="warn">{t('app.pendingMigration')}</Notice></Box> : null}
          <ApplyBarHost>
            <Outlet />
          </ApplyBarHost>
        </div>
      </AppShell.Main>
    </AppShell>
  );
}

/** Shows or hides the sidebar. The icon and the accessible name say what pressing it does. */
function SidebarToggle({ opened, onToggle, ref }: { opened: boolean; onToggle: () => void; ref?: Ref<HTMLButtonElement> }) {
  const { t } = useTranslation();
  const label = opened ? t('nav.hideSidebar') : t('nav.showSidebar');
  const Icon = opened ? PanelLeftClose : PanelLeftOpen;
  return (
    <ActionIcon ref={ref} variant="subtle" color="gray" size="lg" onClick={onToggle} aria-label={label} title={label}
      aria-expanded={opened} aria-controls={NAV_ID}>
      <Icon size={18} aria-hidden="true" />
    </ActionIcon>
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
        <SegmentedControl size="xs" bg="var(--ac-hover)" aria-label={t('theme.label')} value={colorScheme} onChange={choose}
          data={options.map((option) => ({
            value: option.value,
            label: (
              <Box component="span" display="flex" py={3} title={option.label}>
                <option.icon size={14} aria-hidden="true" />
                <VisuallyHidden>{option.label}</VisuallyHidden>
              </Box>
            ),
          }))} />
      </Box>
      <Menu position="bottom-end" withinPortal>
        <Menu.Target>
          <ActionIcon variant="subtle" color="gray" size="lg" hiddenFrom="sm" aria-label={t('theme.label')}>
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
        <ActionIcon variant="subtle" color="gray" size="lg" aria-label={t('action.account')} loading={signingOut}>
          <UserRound size={16} aria-hidden="true" />
        </ActionIcon>
      </Menu.Target>
      <Menu.Dropdown>
        <Menu.Item component={Link} to="/account/password" leftSection={<KeyRound size={14} aria-hidden="true" />}>
          {t('action.changePassword')}
        </Menu.Item>
        <Menu.Divider />
        <Menu.Item c="var(--ac-danger)" leftSection={<LogOut size={14} aria-hidden="true" />} onClick={onSignOut}>
          {t('action.signOut')}
        </Menu.Item>
      </Menu.Dropdown>
    </Menu>
  );
}
