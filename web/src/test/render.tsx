import type { ReactElement } from 'react';
import { vi } from 'vitest';
import { render } from '@testing-library/react';
import { MantineProvider } from '@mantine/core';
import { QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { createQueryClient } from '../api/queryClient';
import { theme } from '../theme/theme';
import { colorSchemeManager } from '../theme/colorScheme';

/** Renders with the real providers (Mantine, a fresh QueryClient, a memory router). Only fetch is mocked. */
export function renderApp(ui: ReactElement, path = '/', options: { persistColorScheme?: boolean } = {}) {
  const queryClient = createQueryClient();
  // Forced light unless the test exercises the real color-scheme manager (persistence).
  const colorProps = options.persistColorScheme
    ? { colorSchemeManager, defaultColorScheme: 'light' as const }
    : { forceColorScheme: 'light' as const };
  return render(
    <MantineProvider theme={theme} {...colorProps}>
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={[path]}>{ui}</MemoryRouter>
      </QueryClientProvider>
    </MantineProvider>,
  );
}

/** A minimal fetch double keyed by "METHOD /api/v1/path"; unknown routes fail the test loudly. */
export function mockApi(routes: Record<string, () => Response | Promise<Response>>) {
  const calls: { key: string; init?: RequestInit }[] = [];
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), 'http://localhost');
    const key = `${init?.method ?? 'GET'} ${url.pathname}`;
    calls.push({ key, init });
    const handler = routes[key];
    if (!handler) {
      throw new Error(`unmocked request: ${key}`);
    }
    return handler();
  });
  vi.stubGlobal('fetch', fetchMock);
  return { calls, fetchMock };
}

export function json(body: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json', ...headers } });
}

export function apiError(status: number, error: string, headers: Record<string, string> = {}): Response {
  return json({ error, detail: '' }, status, headers);
}
