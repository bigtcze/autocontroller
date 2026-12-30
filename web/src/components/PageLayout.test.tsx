import { afterEach, describe, expect, it, vi } from 'vitest';
import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { renderApp } from '../test/render';
import { LongValue } from './PageLayout';

// jsdom has no layout, so the widths the component measures are set here.
function widths(scroll: number, client: number) {
  vi.spyOn(Element.prototype, 'scrollWidth', 'get').mockReturnValue(scroll);
  vi.spyOn(Element.prototype, 'clientWidth', 'get').mockReturnValue(client);
}

describe('LongValue', () => {
  afterEach(() => vi.restoreAllMocks());

  it('offers no toggle when the value fits', () => {
    widths(100, 100);
    renderApp(<LongValue>owner/repo</LongValue>);
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('shows and hides a clipped value from the keyboard, and reports the state', async () => {
    widths(400, 100);
    renderApp(<LongValue>owner/a-very-long-repository-name</LongValue>);
    screen.getByRole('button', { name: 'Show full value' }).focus();
    await userEvent.keyboard('{Enter}');
    expect(screen.getByRole('button', { name: 'Show less' }).getAttribute('aria-expanded')).toBe('true');
    await userEvent.keyboard('{Enter}');
    expect(screen.getByRole('button', { name: 'Show full value' }).getAttribute('aria-expanded')).toBe('false');
  });
});
