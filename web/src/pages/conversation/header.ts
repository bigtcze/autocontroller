import type { TFunction } from 'i18next';
import type { SessionView } from '../../api/client';

/**
 * The header title: the project and the activity. A selection session keeps the visible "Issue #0" designation of
 * controller_selection.py and says it is selecting work; an issue or renovate activity names its number. Without a
 * known activity the title is the session's own title (the guarded title is never shown as raw text here).
 */
export function headerTitle(session: SessionView, t: TFunction): string {
  const activity = session.activity as { kind?: unknown; number?: unknown } | null | undefined;
  const project = session.project ?? '';
  if (activity && activity.kind === 'selection') {
    return t('sessions.sessionTitleSelection', { project });
  }
  if (activity && typeof activity.number === 'number' && (activity.kind === 'issue' || activity.kind === 'renovate')) {
    const label = activity.kind === 'renovate' ? t('sessions.renovateWork') : t('sessions.issueWork');
    return t('sessions.sessionTitle', { project, activity: `${label} #${activity.number}` });
  }
  return session.title ?? session.id ?? t('sessions.detailTitle');
}

/** The Issue number a header links to (issue activity only). Selection #0 and renovate are never links. */
export function activityIssue(session: SessionView): number | null {
  const activity = session.activity as { kind?: unknown; number?: unknown } | null | undefined;
  return activity && activity.kind === 'issue' && typeof activity.number === 'number' ? activity.number : null;
}
