import { describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import { MantineProvider } from '@mantine/core';
import { I18nextProvider } from 'react-i18next';
import i18next from '../i18n';
import { ProjectState, StatusBadge } from './StatusBadge';

function renderWith(node: React.ReactNode) {
  return render(
    <MantineProvider>
      <I18nextProvider i18n={i18next}>{node}</I18nextProvider>
    </MantineProvider>,
  );
}

describe('health and project state badges (issue #322)', () => {
  it('shows only healthy as green; unhealthy and unknown never read as healthy', () => {
    const { unmount } = renderWith(<StatusBadge kind="health" value="unhealthy" />);
    expect(screen.getByText('Unhealthy')).toBeTruthy();
    expect(screen.queryByText('Healthy')).toBeNull();
    unmount();
    renderWith(<StatusBadge kind="health" value="unknown" />);
    expect(screen.getByText('Unknown')).toBeTruthy();
    expect(screen.queryByText('Healthy')).toBeNull();
  });

  it('labels UNVERIFIED and RECOVERY_FAILED distinctly from RUNNING', () => {
    renderWith(<><StatusBadge kind="project" value="UNVERIFIED" /><StatusBadge kind="project" value="RECOVERY_FAILED" /></>);
    expect(screen.getByText('Unverified')).toBeTruthy();
    expect(screen.getByText('Recovery failed')).toBeTruthy();
    expect(screen.queryByText('Running')).toBeNull();
  });

  it('makes a release awaiting approval prominent and leaves an idle project quiet', () => {
    renderWith(<><StatusBadge kind="release" value="approval" /><StatusBadge kind="project" value="IDLE" /></>);
    expect(screen.getByText('Awaiting approval').getAttribute('data-tone')).toBe('attention');
    expect(screen.getByText('Idle').getAttribute('data-tone')).toBe('idle');
  });

  it('treats an inherited object key (constructor, __proto__) as an unknown value, shown verbatim', () => {
    renderWith(<StatusBadge kind="unit" value="constructor" />);
    expect(screen.getByText('constructor')).toBeTruthy();
    expect(screen.queryByText('[object Object]')).toBeNull();
  });

  it('keeps an unknown backend value verbatim', () => {
    renderWith(<StatusBadge kind="release" value="something-new" />);
    expect(screen.getByText('something-new')).toBeTruthy();
  });

  it('shows the state as a status label and the detail whole beside it', () => {
    renderWith(<ProjectState value="RECOVERY_FAILED until 2026-05-14T09:00:00Z (infra down)" />);
    expect(screen.getByText('Recovery failed')).toBeTruthy();
    // The stamp reads as local time; the stored UTC value stays on the element.
    const stamp = screen.getByTitle('2026-05-14T09:00:00Z');
    expect(stamp.getAttribute('datetime')).toBe('2026-05-14T09:00:00Z');
    expect(stamp.textContent).toBe(new Date('2026-05-14T09:00:00Z').toLocaleString());
    expect(stamp.parentElement?.textContent).toBe(`until ${stamp.textContent} (infra down)`);
  });
});
