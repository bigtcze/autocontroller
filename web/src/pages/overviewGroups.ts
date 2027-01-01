// Overview's grouping of the projects (issue #294): what needs attention, what is working now, and every other project.
// Pure, so the rules are tested without rendering. Words and tones come from components/activity.ts.
import type { ProjectSummary } from '../api/client';
import { codeEntry, splitActivity, type Activity, type Blocker } from '../components/activity';

/** Project states that need attention whatever the activity says. */
const ATTENTION_STATES = new Set(['RECOVERING', 'RECOVERY_FAILED', 'UNVERIFIED']);
/** Project states that count as work when there is no activity to say more. */
const WORKING_STATES = new Set(['RUNNING', 'VERIFYING']);
/** Waits that need a person to act; they sort before any other attention. */
const NEEDS_PERSON = new Set(['release_approval', 'awaiting_input']);

/**
 * One row. `blocker` is set for a background wait that needs attention (its own row); otherwise the row is the project's
 * primary activity. `waits` are quiet background waits listed on the row by label only. `release` marks the first row of
 * a project, the only one that shows its release phase.
 */
export type Item = {
  project: ProjectSummary;
  state: string;
  activity: Activity | null;
  blocker: Blocker | null;
  waits: Blocker[];
  release: boolean;
  /** Attention order: 0 needs a person, 1 danger or failed recovery, 2 other attention. Other rows use 0. */
  rank: number;
};

export type Overview = { attention: Item[]; current: Item[]; other: Item[] };

function isAttentionTone(code: string): boolean {
  const { tone } = codeEntry(code);
  return tone === 'attention' || tone === 'danger';
}

function rankOf(code: string, recoveryFailed: boolean): number {
  if (NEEDS_PERSON.has(code)) {
    return 0;
  }
  return recoveryFailed || codeEntry(code).tone === 'danger' ? 1 : 2;
}

/**
 * Sorts every project into attention, current work and other. The primary row needs attention when its activity tone is
 * attention or danger, or its state is recovering, recovery failed or unverified. Each background wait with such a tone is
 * one more attention row. Quiet waits stay on the primary row, or on the first attention row when the primary is idle
 * and not shown. A project whose primary is only idle, and that has an attention wait, is not repeated under other.
 */
export function groupProjects(projects: ProjectSummary[], stateOf: (project: ProjectSummary) => string): Overview {
  const attention: Item[] = [];
  const current: Item[] = [];
  const other: Item[] = [];
  for (const project of projects) {
    const state = stateOf(project);
    const activity = project.activity ?? null;
    const word = state.split(' ')[0];
    const recoveryFailed = word === 'RECOVERY_FAILED';
    const background = activity ? splitActivity(activity).background : [];
    const attentionWaits = background.filter((wait) => isAttentionTone(wait.code));
    const quiet = background.filter((wait) => !isAttentionTone(wait.code));
    const primaryAttention = ATTENTION_STATES.has(word) || (activity !== null && isAttentionTone(activity.code));
    const primaryWork = !primaryAttention
      && (activity ? codeEntry(activity.code).type === 'work' : WORKING_STATES.has(word));
    const primaryShown = primaryAttention || primaryWork;
    let first = true;
    const add = (list: Item[], item: Omit<Item, 'release'>) => {
      list.push({ ...item, release: first });
      first = false;
    };
    if (primaryAttention) {
      add(attention, { project, state, activity, blocker: null, waits: quiet, rank: rankOf(activity?.code ?? '', recoveryFailed) });
    } else if (primaryWork) {
      add(current, { project, state, activity, blocker: null, waits: quiet, rank: 0 });
    }
    attentionWaits.forEach((blocker, index) => {
      add(attention, {
        project, state, activity, blocker, waits: !primaryShown && index === 0 ? quiet : [], rank: rankOf(blocker.code, false),
      });
    });
    if (!primaryShown && attentionWaits.length === 0) {
      add(other, { project, state, activity, blocker: null, waits: quiet, rank: 0 });
    }
  }
  // Array sort is stable: within one rank the project order, and a project's primary before its waits, are kept.
  attention.sort((a, b) => a.rank - b.rank);
  return { attention, current, other };
}
