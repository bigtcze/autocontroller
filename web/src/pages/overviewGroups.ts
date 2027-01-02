// Overview's grouping of the projects (issue #294): what needs attention, what is working now, and every other project.
// Pure, so the rules are tested without rendering. Words and tones come from components/activity.ts.
import type { ProjectSummary } from '../api/client';
import { codeEntry, showsState, splitActivity, type Activity, type Blocker } from '../components/activity';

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

export type Overview = {
  attention: Item[];
  current: Item[];
  other: Item[];
  /** Whether a primary row in attention is itself work (a blocked merge, a repair): the note then says "no other project". */
  attentionWorking: boolean;
  /** True when an enabled project's work is unknown: an unknown or unrecognised activity, or no activity with state unknown. */
  workUnknown: boolean;
};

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
 * one more attention row, and a pending release approval is one more (see below). Quiet waits stay on the primary row, or
 * move to the project's first attention row when the primary is idle and not shown. A project whose primary is only idle,
 * and that has an attention row, is not repeated under other. The first row of a project owns its release phase and tag.
 */
export function groupProjects(projects: ProjectSummary[], stateOf: (project: ProjectSummary) => string): Overview {
  const attention: Item[] = [];
  const current: Item[] = [];
  const other: Item[] = [];
  let attentionWorking = false;
  let workUnknown = false;
  for (const project of projects) {
    const state = stateOf(project);
    const activity = project.activity ?? null;
    if (project.enabled && (activity ? codeEntry(activity.code).tone === 'unknown' : state.split(' ')[0] === 'unknown')) {
      workUnknown = true;
    }
    const word = state.split(' ')[0];
    const recoveryFailed = word === 'RECOVERY_FAILED';
    const background = activity ? splitActivity(activity).background : [];
    const attentionWaits = background.filter((wait) => isAttentionTone(wait.code));
    const quiet = background.filter((wait) => !isAttentionTone(wait.code));
    const primaryAttention = ATTENTION_STATES.has(word) || (activity !== null && isAttentionTone(activity.code));
    const primaryWork = !primaryAttention
      && (activity ? codeEntry(activity.code).type === 'work' : WORKING_STATES.has(word));
    // A pending release approval is attention whatever the live activity says (a controller that is stopped, or an
    // activity that is unknown). It is decided before any row is added: its row is the project's first row, so it owns
    // the release phase and tag, and it counts as an attention row for the idle rule below.
    const approvalPending = project.enabled && project.release?.type === 'FEATURE' && project.release.phase === 'approval'
      && typeof project.release.number === 'number' && Boolean(project.repo);
    const approvalShown = (activity !== null && activity.code === 'release_approval')
      || attentionWaits.some((wait) => wait.code === 'release_approval');
    const approval: Blocker | null = approvalPending && !approvalShown
      ? {
        code: 'release_approval', kind: 'issue', number: project.release?.number ?? null, title: null, url: null,
        reason: null, since: null, until: null,
      }
      : null;
    // Only an idle primary that the state adds nothing to is left out, and only when an attention row says more. Any other
    // primary (a real wait, an unknown activity, a state that adds to it) stays under other projects.
    const omitted = (attentionWaits.length > 0 || approval !== null) && activity?.code === 'idle' && !showsState(state, activity);
    // When the primary is left out, its quiet waits move to the project's first attention row, so they are not lost.
    let quietLeft = omitted ? quiet : [];
    const takeQuiet = (): Blocker[] => {
      const waits = quietLeft;
      quietLeft = [];
      return waits;
    };
    let first = true;
    const add = (list: Item[], item: Omit<Item, 'release'>) => {
      list.push({ ...item, release: first });
      first = false;
    };
    if (approval) {
      add(attention, { project, state, activity, blocker: approval, waits: takeQuiet(), rank: 0 });
    }
    if (primaryAttention) {
      add(attention, { project, state, activity, blocker: null, waits: quiet, rank: rankOf(activity?.code ?? '', recoveryFailed) });
      if (activity && codeEntry(activity.code).type === 'work') attentionWorking = true;
    } else if (primaryWork) {
      add(current, { project, state, activity, blocker: null, waits: quiet, rank: 0 });
    } else if (!omitted) {
      add(other, { project, state, activity, blocker: null, waits: quiet, rank: 0 });
    }
    attentionWaits.forEach((blocker) => {
      add(attention, { project, state, activity, blocker, waits: takeQuiet(), rank: rankOf(blocker.code, false) });
    });
  }
  // Array sort is stable: within one rank the project order, and a project's primary before its waits, are kept.
  attention.sort((a, b) => a.rank - b.rank);
  return { attention, current, other, attentionWorking, workUnknown };
}
