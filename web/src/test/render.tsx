import type { ReactElement } from 'react';
import { vi } from 'vitest';
import { render, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MantineProvider } from '@mantine/core';
import { QueryClientProvider, type QueryClient } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { createQueryClient } from '../api/queryClient';
import { cssVariablesResolver, theme } from '../theme/theme';
import { colorSchemeManager } from '../theme/colorScheme';

let latestQueryClient: QueryClient | undefined;

/** The QueryClient of the most recent renderApp, so a test can inspect the mutation cache. */
export function lastQueryClient(): QueryClient | undefined {
  return latestQueryClient;
}

/** Renders with the real providers (Mantine, a fresh QueryClient, a memory router). Only fetch is mocked. */
export function renderApp(ui: ReactElement, path = '/', options: { persistColorScheme?: boolean } = {}) {
  const queryClient = createQueryClient();
  latestQueryClient = queryClient;
  // Forced light unless the test exercises the real color-scheme manager (persistence).
  const colorProps = options.persistColorScheme
    ? { colorSchemeManager, defaultColorScheme: 'light' as const }
    : { forceColorScheme: 'light' as const };
  // env="test" turns off Mantine transitions and portals, so dropdown content (menus, selects) is mounted and visible
  // in jsdom as soon as it opens, without waiting for an open transition.
  return render(
    <MantineProvider theme={theme} cssVariablesResolver={cssVariablesResolver} env="test" {...colorProps}>
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={[path]}>{ui}</MemoryRouter>
      </QueryClientProvider>
    </MantineProvider>,
  );
}

/** One recorded request: "METHOD /api/v1/path", the body text, the headers, and the full URL with its query string. */
export type RecordedCall = { key: string; body: string; headers: Headers; url: string };

/** A minimal fetch double keyed by "METHOD /api/v1/path"; unknown routes fail the test loudly. */
export function mockApi(routes: Record<string, () => Response | Promise<Response>>) {
  const calls: RecordedCall[] = [];
  const fetchMock = vi.fn(async (request: Request) => {
    const url = new URL(request.url);
    const key = `${request.method} ${url.pathname}`;
    // Reading a body is asynchronous; only requests that carry one pay for it, so reads keep their timing.
    const body = request.body ? await request.clone().text() : '';
    calls.push({ key, body, headers: request.headers, url: request.url });
    const handler = routes[key];
    if (!handler) {
      throw new Error(`unmocked request: ${key}`);
    }
    return handler();
  });
  vi.stubGlobal('fetch', fetchMock);
  return { calls, fetchMock };
}

/**
 * Opens a Mantine Select and returns its own listbox. Options are read from that listbox, not from the whole page:
 * a page can hold several open-capable selects (one per agent role) that share option labels, so a global role query
 * would match more than one option.
 */
export async function openSelect(combobox: HTMLElement): Promise<HTMLElement> {
  await userEvent.click(combobox);
  const listId = combobox.getAttribute('aria-controls');
  const list = listId ? document.getElementById(listId) : null;
  if (!list) {
    throw new Error('the select dropdown did not open');
  }
  return list;
}

/**
 * Opens a Mantine Select and clicks the option whose label is this text. The lookup stays inside the select's own
 * listbox (see openSelect) so that identically labelled options in other selects on the page are not matched.
 */
export async function pickOption(combobox: HTMLElement, option: string) {
  const list = await openSelect(combobox);
  await userEvent.click(within(list).getByText(option));
}

export function json(body: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json', ...headers } });
}

export function apiError(status: number, error: string, headers: Record<string, string> = {}): Response {
  return json({ error, detail: '' }, status, headers);
}
