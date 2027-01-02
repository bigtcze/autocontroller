// The one mapping of `GET projects` activity (issue #357) to words and tone. Overview, Projects, project detail and
// the diagnosis view all read it through ProjectStatus, so they never describe the same project differently.
import type { TFunction } from 'i18next';
import type { ProjectSummary, Schemas } from '../api/client';
import { githubUrl } from '../api/githubUrl';
import { en, type Translations } from '../i18n/en';
import type { Tone } from './StatusBadge';

export type Activity = Schemas['ActivityOut'];
export type Blocker = Schemas['ActivityBlockerOut'];
export type ActivityCode = keyof Translations['activity']['code'];

/** What a deadline means for a code: a retry, the end of a hold, or simply "until". */
type Deadline = 'retry' | 'hold' | 'resume' | 'until';

/** `work` codes are the project's current step; `wait` codes are something that holds it (controller_activity.py). */
type Entry = { tone: Tone; type: 'work' | 'wait' | 'idle'; deadline?: Deadline };

const CODES: Record<ActivityCode, Entry> = {
  idle: { tone: 'idle', type: 'idle' },
  unknown: { tone: 'unknown', type: 'idle' },
  selecting: { tone: 'active', type: 'work' },
  renovate_agent: { tone: 'active', type: 'work' },
  renovate_pr_checks: { tone: 'active', type: 'work' },
  renovate_merge: { tone: 'active', type: 'work' },
  renovate_merge_blocked: { tone: 'attention', type: 'work' },
  renovate_main_ci: { tone: 'active', type: 'work' },
  task_implementation: { tone: 'active', type: 'work' },
  task_delegated: { tone: 'active', type: 'work' },
  task_oracle_review: { tone: 'active', type: 'work' },
  task_local_tests: { tone: 'active', type: 'work' },
  task_ci_assessment: { tone: 'active', type: 'work' },
  task_repair: { tone: 'active', type: 'work' },
  task_pr_checks: { tone: 'active', type: 'work' },
  task_merge: { tone: 'active', type: 'work' },
  task_merge_blocked: { tone: 'attention', type: 'work' },
  task_postmerge: { tone: 'active', type: 'work' },
  renovate_ci_hold: { tone: 'waiting', type: 'wait', deadline: 'hold' },
  awaiting_input: { tone: 'attention', type: 'wait' },
  backlog_unchanged: { tone: 'waiting', type: 'wait' },
  deferred_external: { tone: 'waiting', type: 'wait', deadline: 'retry' },
  worker_backoff: { tone: 'attention', type: 'wait', deadline: 'retry' },
  github_rate_limit: { tone: 'attention', type: 'wait', deadline: 'resume' },
  ai_unavailable: { tone: 'attention', type: 'wait' },
  competing_service: { tone: 'attention', type: 'wait' },
  legacy_checkpoint: { tone: 'attention', type: 'wait' },
  bootstrap_blocked: { tone: 'danger', type: 'wait' },
  draining: { tone: 'waiting', type: 'wait' },
  task_retry: { tone: 'waiting', type: 'wait', deadline: 'retry' },
  release_held: { tone: 'waiting', type: 'wait' },
  release_main_ci: { tone: 'waiting', type: 'wait' },
  release_qualify_pending: { tone: 'waiting', type: 'wait' },
  release_qualify_failed: { tone: 'danger', type: 'wait' },
  release_approval: { tone: 'attention', type: 'wait' },
  release_tag_collision: { tone: 'attention', type: 'wait' },
  release_policy_rejected: { tone: 'attention', type: 'wait' },
  release_retry: { tone: 'waiting', type: 'wait', deadline: 'retry' },
  release_workflow_failed: { tone: 'danger', type: 'wait' },
  release_waiting: { tone: 'waiting', type: 'wait' },
  standard_held: { tone: 'waiting', type: 'wait' },
};

function knownCode(code: string): code is ActivityCode {
  return Object.hasOwn(CODES, code);
}

/** The tone and type of a code without words. A code this console does not know is unknown, never idle. */
export function codeEntry(code: string): Entry {
  return knownCode(code) ? CODES[code] : { tone: 'unknown', type: 'idle' };
}

/** The words and tone of a code. A code this console does not know is named as such, never guessed or read as idle. */
export function describeCode(code: string, t: TFunction): Entry & { label: string; note: string | null } {
  if (!knownCode(code)) {
    return { tone: 'unknown', type: 'idle', label: t('activity.unrecognised', { code }), note: null };
  }
  const note = Object.hasOwn(en.activity.note, code) ? t(`activity.note.${code as keyof typeof en.activity.note}`) : null;
  return { ...CODES[code], label: t(`activity.code.${code}`), note };
}

// Project states that the activity already says more precisely.
const SUBSUMED = ['RUNNING', 'VERIFYING', 'DUE', 'unknown'];

/**
 * Whether the project state label adds to the activity. Recovery, verification problems and "disabled" always do. IDLE
 * never does beside an activity: it would contradict a hold or an unknown. With no activity, the state is all there is.
 */
export function showsState(state: string, activity: Activity | null | undefined): boolean {
  if (!activity) {
    return true;
  }
  const code = state.split(' ')[0];
  if (code === 'IDLE') {
    return false;
  }
  if (activity.code === 'unknown') {
    return code !== 'unknown';
  }
  if (code === 'WAITING') {
    return !knownCode(activity.code) || CODES[activity.code].type === 'work';
  }
  return !SUBSUMED.includes(code);
}

/** Every wait the activity names, primary or background, once each. */
export function waitCodes(activity: Activity | null | undefined): string[] {
  const codes = activity ? [activity.code, ...(activity.blockers ?? []).map((item) => item.code)] : [];
  return [...new Set(codes)].filter((code) => knownCode(code) && CODES[code].type === 'wait');
}

/** A work item: what it is, and its number only when it is a real one. */
export type Work = { kind: string | null; number: number | null; title: string | null; url: string | null };

export function toWork(source: { kind?: string | null; number?: number | null; title?: string | null; url?: string | null }
  | null | undefined): Work | null {
  if (!source) {
    return null;
  }
  const number = typeof source.number === 'number' && source.number > 0 ? source.number : null;
  return { kind: source.kind ?? null, number, title: source.title ?? null, url: source.url ?? null };
}

/** "Issue #7" or "Renovate PR #12"; never "#0", and a Renovate item is never called an Issue. */
export function workLabel(kind: string | null | undefined, number: number | null | undefined, t: TFunction): string | null {
  const real = typeof number === 'number' && number > 0 ? number : null;
  if (kind === 'renovate') {
    return real ? t('activity.renovatePr', { number: real }) : t('activity.renovate');
  }
  if (!real || kind === 'selection') {
    return null;
  }
  return kind === 'issue' ? t('projects.ticket', { number: real }) : `#${real}`;
}

/** The GitHub link of a work item. Without a server URL it is built from the repository; a foreign URL is no link. */
export function workHref(work: Work, repo: string | null | undefined): string | undefined {
  if (work.url) {
    return githubUrl(work.url);
  }
  const path = work.kind === 'issue' ? 'issues' : work.kind === 'renovate' ? 'pull' : null;
  return repo && path && work.number ? githubUrl(`https://github.com/${repo}/${path}/${work.number}`) : undefined;
}

/**
 * The activity split into the primary item and the other waits. A primary wait is also listed in `blockers`: that entry
 * supplies the link and text the primary lacks and is not repeated below.
 */
export function splitActivity(activity: Activity): { work: Work | null; reason: string | null; since: string | null;
  until: string | null; url: string | null; background: Blocker[] } {
  const blockers = activity.blockers ?? [];
  const work = toWork(activity.work);
  const index = knownCode(activity.code) && CODES[activity.code].type === 'wait'
    ? blockers.findIndex((item) => item.code === activity.code
      && (!item.kind || (item.kind === work?.kind && (item.number || null) === work?.number)))
    : -1;
  const own = index >= 0 ? blockers[index] : null;
  return {
    work: work ?? (own?.title ? { kind: null, number: null, title: own.title, url: null } : null),
    reason: activity.reason ?? own?.reason ?? null,
    since: activity.since ?? own?.since ?? null,
    until: activity.until ?? own?.until ?? null,
    url: work?.url ?? own?.url ?? null,
    background: blockers.filter((_, position) => position !== index),
  };
}

/** The owned task as a work item, used only when the server sends no activity. */
export function taskWork(task: ProjectSummary['task']): Work | null {
  return task?.kind === 'issue' || task?.kind === 'renovate' ? toWork(task) : null;
}
