import { Navigate, Route, Routes } from 'react-router';
import { Center, Loader } from '@mantine/core';
import { useSession, useSetupState } from './api/queries';
import { ErrorState } from './components/StateViews';
import { AppLayout, NAV_ITEMS } from './components/AppLayout';
import { AuthPage } from './pages/AuthPage';
import { OverviewPage } from './pages/OverviewPage';
import { PlaceholderPage } from './pages/PlaceholderPage';
import { PasswordPage } from './pages/PasswordPage';
import { ProvidersPage } from './pages/ProvidersPage';
import { ModelsPage } from './pages/ModelsPage';
import { AgentsPage } from './pages/AgentsPage';
import { McpServersPage } from './pages/McpServersPage';
import { ProjectsPage } from './pages/ProjectsPage';
import { ProjectDetailPage } from './pages/ProjectDetailPage';
import { ReleasesPage } from './pages/ReleasesPage';
import { SettingsPage } from './pages/SettingsPage';
import { SessionsPage } from './pages/SessionsPage';
import { SessionDetailPage } from './pages/SessionDetailPage';
import { TroubleshootingPage } from './pages/TroubleshootingPage';
import { LogsPage } from './pages/LogsPage';
import { MemoryPage } from './pages/MemoryPage';
import { SetupWizardPage } from './pages/SetupWizardPage';

/** Nav paths that have their own route above; every other nav path is a placeholder. */
const IMPLEMENTED = new Set(['/', '/setup', '/projects', '/sessions', '/ai-providers', '/ai-agents', '/models', '/mcp-servers',
  '/logs', '/memory', '/troubleshooting', '/releases', '/settings']);

/**
 * Gate: first run shows setup, a signed-out user sees login, and only a live session reaches the console.
 * A session or setup check that fails (network, 503) shows an error with retry rather than a login form.
 */
export function App() {
  const setup = useSetupState();
  const session = useSession();

  if (setup.isPending || session.isPending) {
    return (
      <Center mih="100vh">
        <Loader size="sm" />
      </Center>
    );
  }
  if (setup.isError) {
    return <Center mih="100vh" p="md"><ErrorState error={setup.error} onRetry={() => void setup.refetch()} /></Center>;
  }
  if (session.isError) {
    return <Center mih="100vh" p="md"><ErrorState error={session.error} onRetry={() => void session.refetch()} /></Center>;
  }

  if (setup.data?.required) {
    return <AuthPage mode="setup" />;
  }
  if (!session.data) {
    return <AuthPage mode="login" />;
  }

  return (
    <Routes>
      <Route element={<AppLayout />}>
        <Route index element={<OverviewPage />} />
        <Route path="setup" element={<SetupWizardPage />} />
        <Route path="account/password" element={<PasswordPage />} />
        <Route path="ai-providers" element={<ProvidersPage />} />
        <Route path="ai-agents" element={<AgentsPage />} />
        <Route path="models" element={<ModelsPage />} />
        <Route path="mcp-servers" element={<McpServersPage />} />
        <Route path="projects" element={<ProjectsPage />} />
        <Route path="projects/:name" element={<ProjectDetailPage />} />
        <Route path="releases" element={<ReleasesPage />} />
        <Route path="sessions" element={<SessionsPage />} />
        <Route path="sessions/:id" element={<SessionDetailPage />} />
        <Route path="troubleshooting" element={<TroubleshootingPage />} />
        <Route path="logs" element={<LogsPage />} />
        <Route path="memory" element={<MemoryPage />} />
        <Route path="settings" element={<SettingsPage />} />
        {NAV_ITEMS.filter((item) => !IMPLEMENTED.has(item.path)).map((item) => (
          <Route key={item.path} path={item.path.slice(1)} element={<PlaceholderPage labelKey={item.labelKey} />} />
        ))}
        <Route path="*" element={<Navigate to="/" replace />} />
      </Route>
    </Routes>
  );
}
