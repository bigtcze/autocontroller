"""Independent oracle review evidence gate (issue #48) over the real ProjectWorker.

Only the GitHub and OpenCode seams are replaced: the git-tree lookup, the wrapper listing call
(`--oracle-reviews`) and the gh/CI reads. The controller's own gate, routing and merge code run
unmodified. The gate reads only the session structure and the single final ORACLE_REVIEW_OUTCOME line;
the review's depth and content are not inspected. The listing candidates below are native OpenCode
metadata only.
"""
import hashlib
import importlib.util
import json
import subprocess
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import controller_db as cdb

import project_board_lookup

spec = importlib.util.spec_from_file_location('review_gate_controller', str(Path(__file__).resolve().parents[1] / 'autonomy-controller.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
import controller_github  # noqa: E402
import controller_worker  # noqa: E402

SHA = 'a' * 40          # reviewed PR head
NEW = 'b' * 40          # later head (fixer correction)
TREE1 = '1' * 40
TREE2 = '2' * 40
URL = 'https://github.com/org/demo/issues/68'
REAL_RUN = subprocess.run


def outcome_line(verdict, tree):
    return f'ORACLE_REVIEW_OUTCOME: {verdict} tree={tree}'


def cand(verdict=None, tree=TREE1, **overrides):
    """A listing candidate. `verdict` must be explicit ('approve' or 'changes') when the oracle emitted a line;
    None models a session that emitted no outcome line. No default-positive outcome."""
    lines = [outcome_line(verdict, tree)] if verdict else []
    base = {'root': 'ses_root', 'session': 'ses_oracle', 'created': 1, 'idle': 2, 'outcome': 'succeeded',
            'active': False, 'trees': [TREE1], 'snapshot_complete': True, 'oracle_only': True,
            'final_finish': 'stop', 'outcome_lines': lines, 'last_line': lines[-1] if lines else None}
    base.update(overrides)
    return base


class ReviewGate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.w = controller_worker.ProjectWorker({'name': 'demo', 'repo': 'org/demo', 'directory': str(root / 'repo'),
                                  'project_owner': 'org', 'project_number': 2},
                                 {'state_dir': str(root / 'state'), 'opencode': 'oc', 'wrapper': 'wrapper'},
                                 threading.Event(), threading.Lock())
        cdb.assign_roles(cdb.register_project(root / 'state', 'demo', 'org/demo', root / 'repo'))
        self.addCleanup(lambda: self.w.state._db and self.w.state._db.close())
        self.w.state.pdir.mkdir(parents=True)
        # The merge path reads the operator's identity from this checkout (dco.operator_identity). A real repo with
        # an explicit local identity: the test environment has no global one.
        subprocess.run(['git', 'init', '-q', str(root / 'repo')], check=True)
        subprocess.run(['git', '-C', str(root / 'repo'), 'config', 'user.name', 'Example Operator'], check=True)
        subprocess.run(['git', '-C', str(root / 'repo'), 'config', 'user.email', 'operator@example.invalid'], check=True)
        self.pr = {'number': 94, 'state': 'open', 'base': {'ref': 'main'}, 'head': {'sha': SHA},
                   'body': 'original', 'draft': False}
        self.trees = {SHA: TREE1, NEW: TREE2}
        self.candidates = []
        self.merges = []
        self.lookups = []
        self.prompts = []
        self.on_agent = lambda: None
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.related_pr_stub = patch.object(self.w.gates, 'related_pr', side_effect=lambda *a: dict(self.pr))
        self.related_pr_stub.start()
        self.related_pr_active = True
        self.addCleanup(self.stop_related_pr_stub)
        stack.enter_context(patch.object(controller_github, 'pr_data', side_effect=lambda *a: dict(self.pr)))
        stack.enter_context(patch.object(self.w.checkout, 'checkout_state', return_value=('main', False)))
        stack.enter_context(patch.object(self.w.checkout, 'checkout_problem', return_value=''))
        stack.enter_context(patch.object(controller_github, 'command', side_effect=self._command))
        stack.enter_context(patch.object(controller_github, 'pr_ci_state', return_value='passed'))
        stack.enter_context(patch.object(controller_github, 'issue_state', return_value='closed'))
        stack.enter_context(patch.object(controller_github, 'main_ci_state', return_value='passed'))
        stack.enter_context(patch.object(self.w.state.project, 'active_items', return_value=[]))
        stack.enter_context(patch.object(m.GitHubProject, 'item', new=project_board_lookup.item_from_active))
        stack.enter_context(patch.object(controller_github, 'gh_json', side_effect=self._gh_json))
        # The PR commit list ends at the current head, whichever PR (the original or the repair) the path names.
        stack.enter_context(patch.object(controller_github, 'gh_api_pages', side_effect=lambda path, **kw: [
            {'sha': self._head_of(path), 'commit': {'message': 'feat: change'}}]))
        stack.enter_context(patch.object(m.subprocess, 'run', side_effect=self._run))
        stack.enter_context(patch.object(self.w.execution, 'run_wrapper', side_effect=self._agent))

    # ----- seams ---------------------------------------------------------------
    def _command(self, argv, **kwargs):
        if argv[:3] == ['gh', 'pr', 'merge']:
            self.merges.append(argv)
            self.pr.update(state='closed', merged_at='2026-11-26T12:00:00Z', merge_commit_sha='m' * 40)
            stored = getattr(self, 'pr_store', {}).get(int(argv[3]))
            if stored is not None:
                stored.update(state='closed', merged_at='2026-11-26T12:00:00Z', merge_commit_sha='m' * 40)
        return ''

    def _head_of(self, path):
        number = int(path.split('/pulls/')[1].split('/')[0])
        pr = getattr(self, 'pr_store', {}).get(number) or self.pr
        return pr['head']['sha']

    def _gh_json(self, *args, timeout=180):
        if args[:2] == ('api', 'graphql') and any('viewerMergeBodyText' in a for a in args):
            return {'data': {'repository': {'pullRequest': {'viewerMergeBodyText': 'Default body\n'}}}}
        path = args[1]
        head = path.rsplit('/', 1)[-1]
        if path.startswith('repos/org/demo/git/commits/') and head in self.trees:
            return {'tree': {'sha': self.trees[head]}}
        raise AssertionError(f'unmodelled gh_json call: {args}')

    def _run(self, argv, *args, **kwargs):
        if '--oracle-reviews' in argv:
            self.lookups.append(list(argv[2:]))
            payload = {'kind': 'issue', 'number': 68, 'candidates': list(self.candidates)}
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload), '')
        return REAL_RUN(argv, *args, **kwargs)

    def _agent(self, prompt, *args, **kwargs):
        self.prompts.append(prompt)
        self.on_agent()
        return 0, 'agent pass'

    # ----- helpers -------------------------------------------------------------
    def checkpoint(self, phase, **extra):
        cp = {'kind': 'issue', 'number': 68, 'url': URL, 'phase': phase, 'pr_number': 94,
              'retry_same_task': True, **extra}
        self.w.state.save_checkpoint(cp)
        return cp

    def cp(self):
        return cdb.read_checkpoint(self.w) or None

    def cycle(self):
        self.w._cycle('issue', 68, URL, None)

    def finish(self):
        for _ in range(8):
            if not cdb.read_checkpoint(self.w):
                return
            self.cycle()
        self.fail('checkpoint did not complete')

    def stored(self, sha=SHA, tree=TREE1, outcome='approve'):
        return {'sha': sha, 'tree': tree, 'session': 'ses_oracle', 'root': 'ses_root', 'outcome': outcome}

    # ----- (a) green CI without evidence ----------------------------------------
    def test_a_green_ci_without_review_evidence_never_reaches_ready_or_merge(self):
        self.candidates = []
        self.checkpoint('ci')
        self.cycle()
        cp = self.cp()
        self.assertEqual(cp['phase'], 'code')
        self.assertNotIn('ready_sha', cp)
        self.assertNotIn('review_evidence', cp)
        self.assertEqual(self.merges, [])
        self.assertIn('oracle', cp['review_feedback'])
        self.assertIn('evidence', cp['review_feedback'])
        self.assertIn('issue:68', self.w.state.retry_map())
        self.assertEqual(len(self.lookups), 1)

    # ----- (b) stale evidence for an old head ------------------------------------
    def test_b_evidence_for_old_head_is_not_reused_after_head_change(self):
        self.candidates = [cand('approve')]  # oracle reviewed TREE1 only
        self.checkpoint('ci', review_evidence=self.stored(SHA, TREE1))
        self.pr['head']['sha'] = NEW  # tree TREE2
        self.cycle()
        cp = self.cp()
        self.assertEqual(cp['phase'], 'code')
        self.assertEqual(len(self.lookups), 1, 'a new head requires a fresh lookup')
        self.assertNotIn('review_evidence', cp)
        self.assertEqual(self.merges, [])

    # ----- (c) rejected candidates ------------------------------------------------
    def test_c_non_successful_incomplete_or_foreign_tree_candidates_are_rejected(self):
        variants = {
            'interrupted': dict(outcome='interrupted'),
            'failed': dict(outcome='failed'),
            'no_outcome_while_running': dict(outcome=None),
            'other_tree': dict(trees=[TREE2]),
            'mixed_trees': dict(trees=sorted([TREE1, TREE2])),
            'incomplete_snapshot': dict(snapshot_complete=False),
            'still_active': dict(active=True),
            'not_idle': dict(idle=None),
        }
        for name, override in variants.items():
            with self.subTest(variant=name):
                self.pr['head']['sha'] = SHA
                self.candidates = [cand(**override)]
                self.checkpoint('ci')
                self.cycle()
                self.assertEqual(self.cp()['phase'], 'code')
                self.assertNotIn('review_evidence', self.cp())
                self.assertEqual(self.merges, [])

    def test_mixed_tree_turn_is_refused_and_asks_for_a_new_review_turn(self):
        # Live (N1), issue #367: a session turn whose snapshots accumulate [old tree, head tree] must never count as
        # a review of the head tree alone. The reason and feedback are turn-scoped: a NEW review turn of the head tree.
        self.pr['head']['sha'] = SHA  # head tree is TREE1
        self.candidates = [cand(session='ses_continued', trees=[TREE2, TREE1])]
        self.checkpoint('ci')
        self.cycle()
        cp = self.cp()
        self.assertNotIn('review_evidence', cp, 'a mixed-tree turn is never accepted')
        self.assertEqual(cp['phase'], 'code')
        self.assertEqual(self.merges, [])
        reason = self.w.state.retry_map()['issue:68']['reason']
        self.assertIn('ses_continued', reason)
        self.assertIn('saw 1 other tree(s)', reason)
        self.assertIn('start a NEW review turn on the head tree', reason)
        self.assertIn('a NEW review turn', cp['review_feedback'])

    def test_c_wrapper_listing_failure_keeps_checkpoint_and_does_not_route_to_code(self):
        self.checkpoint('ci')
        with patch.object(m.subprocess, 'run', return_value=subprocess.CompletedProcess([], 2, '', 'api down')):
            with self.assertRaises(m.ControllerError):
                self.cycle()
        self.assertEqual(self.cp()['phase'], 'ci')
        self.assertEqual(self.merges, [])

    # ----- (d) successful reviewed candidate ---------------------------------------
    def test_d_successful_reviewed_candidate_reaches_merge_with_exact_head(self):
        self.candidates = [cand('approve', session='ses_old', idle=2), cand('approve', session='ses_new', idle=9)]
        self.checkpoint('ci')
        self.cycle()
        cp = self.cp()
        self.assertEqual(cp['phase'], 'merge')
        self.assertEqual(cp['ready_sha'], SHA)
        self.assertEqual(cp['review_evidence']['session'], 'ses_new', 'latest completed candidate wins')
        self.assertEqual(cp['review_evidence']['sha'], SHA)
        self.finish()
        self.assertEqual(len(self.merges), 1)
        self.assertIn('--match-head-commit', self.merges[0])
        self.assertEqual(self.merges[0][self.merges[0].index('--match-head-commit') + 1], SHA)
        self.assertEqual(self.lookups, [['--oracle-reviews', 'issue', '68', TREE1]])

    # ----- (e) description-only and identical-tree commits -------------------------
    def test_e_description_only_edit_at_same_head_needs_no_new_lookup(self):
        self.candidates = []  # no oracle at all: the stored evidence alone must suffice
        self.checkpoint('ci', review_evidence=self.stored(SHA, TREE1))
        self.pr['body'] = 'corrected wording only'
        self.finish()
        self.assertEqual(self.lookups, [])
        self.assertEqual(len(self.merges), 1)

    def test_e_new_commit_with_identical_tree_is_accepted_by_existing_review(self):
        self.trees[NEW] = TREE1  # same git tree, new commit
        self.pr['head']['sha'] = NEW
        self.candidates = [cand('approve')]
        self.checkpoint('ci', review_evidence=self.stored(SHA, TREE1))
        self.finish()
        self.assertEqual(len(self.lookups), 1)
        self.assertEqual(self.merges[0][-1], NEW)

    # ----- (n) outcome contract (issue #48 / #53) -------------------------------------
    def test_n_negative_review_blocks_merge_then_fixer_commit_and_new_approve_merges_exact_sha(self):
        # Completed negative review on the head tree: no merge, back to code with the negative feedback.
        self.candidates = [cand('changes', session='ses_negative')]
        self.checkpoint('ci')
        self.cycle()
        cp = self.cp()
        self.assertEqual(cp['phase'], 'code')
        self.assertEqual(self.merges, [])
        self.assertEqual(cp['review_negative_tree'], TREE1)
        self.assertEqual(cp['review_negative_session'], 'ses_negative')
        self.assertIn('requested changes', cp['review_feedback'])
        self.assertIn('You decide the resolution of the legitimate blocking findings', cp['review_feedback'])
        self.assertIn('ses_negative', cp['review_feedback'])
        self.assertIn(SHA[:12], cp['review_feedback'], 'the feedback names the reviewed head')
        self.assertIn('NEW review turn', cp['review_feedback'])
        # Fixer commit: new head tree, then a new oracle review turn approves that tree.
        self.trees[NEW] = TREE2
        self.pr['head']['sha'] = NEW
        self.candidates = [cand('changes', session='ses_negative'),
                           cand('approve', tree=TREE2, session='ses_new_approve', trees=[TREE2], idle=9)]
        self.checkpoint('code', review_negative_tree=TREE1, review_negative_session='ses_negative')
        self.finish()
        self.assertEqual(len(self.merges), 1)
        self.assertEqual(self.merges[0][-1], NEW)

    def test_n_description_only_correction_on_same_tree_merges_on_newer_approve_without_commit(self):
        # B4: negative review of TREE1 through the real route (its PR body hash is stored), then the description
        # is corrected at the same head and the oracle re-reviews the same tree. The changed body is accepted.
        self.candidates = [cand('changes', session='ses_negative', idle=2)]
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.cp()['phase'], 'code')
        self.assertEqual(self.merges, [])
        self.pr['body'] = 'corrected wording only'
        self.candidates = [cand('changes', session='ses_negative', idle=2),
                           cand('approve', session='ses_correction_approve', idle=9)]
        self.finish()
        self.assertEqual(len(self.merges), 1)
        self.assertEqual(self.merges[0][-1], SHA, 'no artificial commit: the same head SHA merges')

    def test_b5_description_edit_seen_on_a_repeat_of_the_same_negative_does_not_move_the_binding(self):
        # B5: negative ses_neg observed with body A. The description is corrected to B, but no new oracle runs,
        # so ses_neg is still the newest session on the same tree. That repeat must not raise the false
        # "nothing changed" BLOCKER and must not move the binding to B. A new approve must then merge.
        self.candidates = [cand('changes', session='ses_neg', idle=2)]
        self.checkpoint('ci')
        self.cycle()  # negative observed with body A
        self.assertEqual(self.cp()['review_negative_body'], hashlib.sha256(b'original').hexdigest())
        self.pr['body'] = 'corrected description B'
        self.w.state.clear_retry('issue:68')
        # Back at ci with the negative bookkeeping intact (only the phase moves, as the real loop does).
        cp = self.cp()
        cp['phase'] = 'ci'
        self.w.state.save_checkpoint(cp)
        self.cycle()  # ses_neg is still the newest session on the same tree
        cp = self.cp()
        self.assertEqual(cp['review_negative_body'], hashlib.sha256(b'original').hexdigest(),
                         'the binding stays at the first observed body, not the corrected one')
        self.assertEqual(cp['phase'], 'code')
        self.assertIn('NEW review turn', cp['review_feedback'])
        self.assertIn('PR description changed', cp['review_feedback'])
        self.assertEqual(self.merges, [])
        notices = self.w.state.db.load_notices(self.w.state.name)
        self.assertNotIn('review-negative:issue:68', notices, 'a changed description must not raise the BLOCKER')
        self.assertLess(self.w.state.retry_map()['issue:68']['until'] - m.time.time(), 3000,
                        'a changed description uses the normal short retry, not the hourly one')
        # A new approve session on the same tree, same head SHA, must merge: the description did change.
        self.w.state.clear_retry('issue:68')
        self.candidates = [cand('changes', session='ses_neg', idle=2),
                           cand('approve', session='ses_new_approve', idle=9)]
        self.finish()
        self.assertEqual(len(self.merges), 1)
        self.assertEqual(self.merges[0][-1], SHA, 'no commit: the same head SHA merges after the description change')

    def test_b6_repeat_of_negative_after_description_change_becomes_hourly_blocker_not_flat_600s(self):
        # B6: negative with body A, the body changes to B (described_changed, 600 s). Then the same negative
        # comes back again with nothing changed since that sighting: it must be the hourly BLOCKER, not a flat
        # 600 s paid pass forever. A later new approve on the same tree still merges (binding A != B).
        self.candidates = [cand('changes', session='ses_neg', idle=2)]
        self.checkpoint('ci')
        self.cycle()  # first sighting, body A
        self.pr['body'] = 'corrected description B'
        cp = self.cp()
        cp['phase'] = 'ci'
        self.w.state.save_checkpoint(cp)
        self.w.state.clear_retry('issue:68')
        self.cycle()  # described_changed: body B seen, no BLOCKER
        self.assertNotIn('review-negative:issue:68', self.w.state.db.load_notices(self.w.state.name))
        cp = self.cp()
        cp['phase'] = 'ci'
        self.w.state.save_checkpoint(cp)  # the agent did nothing; the code→ci transition cleared the retry
        self.w.state.clear_retry('issue:68')
        self.cycle()  # same negative, body still B: nothing changed since the last sighting
        notices = self.w.state.db.load_notices(self.w.state.name)
        self.assertIn('BLOCKER', notices['review-negative:issue:68']['message'])
        self.assertGreater(self.w.state.retry_map()['issue:68']['until'] - m.time.time(), 3000,
                           'the repeat must wait an hour, not the flat 600 s')
        self.assertEqual(self.cp()['review_negative_body'], hashlib.sha256(b'original').hexdigest(),
                         'the binding stays at the first observed body A')
        # A new approve on the same tree now merges, because the description changed since the negative (A != B).
        self.w.state.clear_retry('issue:68')
        self.candidates = [cand('changes', session='ses_neg', idle=2),
                           cand('approve', session='ses_new_approve', idle=9)]
        self.finish()
        self.assertEqual(self.merges[-1][-1], SHA)

    def test_b7_new_session_negative_on_a_corrected_description_is_routed_then_a_fresh_repeat_blocks(self):
        # B7 two-pass: ses1 negative on A; description becomes B (described_changed, no BLOCKER); a NEW ses2 says
        # changes on (T, B): that is a real review of the correction, so it routes at 600 s with no BLOCKER and binds
        # B. A fresh ses3 on the unchanged (T, B) is then the repeat over unchanged evidence: the hourly BLOCKER.
        self.candidates = [cand('changes', session='ses1', idle=2)]
        self.checkpoint('ci')
        self.cycle()  # ses1 negative on A, 600 s
        self.assertLess(self.w.state.retry_map()['issue:68']['until'] - m.time.time(), 3000)
        self.pr['body'] = 'corrected description B'
        cp = self.cp()
        cp['phase'] = 'ci'
        self.w.state.save_checkpoint(cp)
        self.w.state.clear_retry('issue:68')
        self.cycle()  # ses1 still newest, body B observed: described_changed, no BLOCKER
        self.assertNotIn('review-negative:issue:68', self.w.state.db.load_notices(self.w.state.name))
        self.candidates = [cand('changes', session='ses2', idle=9)]  # a NEW oracle reviews (T, B) and says changes
        cp = self.cp()
        cp['phase'] = 'ci'
        self.w.state.save_checkpoint(cp)
        self.w.state.clear_retry('issue:68')
        self.cycle()
        self.assertNotIn('review-negative:issue:68', self.w.state.db.load_notices(self.w.state.name), 'a new session reviewing the correction is not a repeat')
        self.assertLess(self.w.state.retry_map()['issue:68']['until'] - m.time.time(), 3000, 'routes at the short retry')
        self.assertEqual(self.cp()['review_negative_session'], 'ses2')
        self.assertEqual(self.cp()['review_negative_body'], hashlib.sha256(b'corrected description B').hexdigest(),
                         'a new session binds the body it reviewed')
        self.candidates = [cand('changes', session='ses2', idle=9), cand('changes', session='ses3', idle=12)]
        cp = self.cp()
        cp['phase'] = 'ci'
        self.w.state.save_checkpoint(cp)
        self.w.state.clear_retry('issue:68')
        self.cycle()  # ses3 is a fresh session on the unchanged (T, B): the repeat over unchanged evidence
        notices = self.w.state.db.load_notices(self.w.state.name)
        self.assertIn('BLOCKER', notices['review-negative:issue:68']['message'])
        self.assertGreater(self.w.state.retry_map()['issue:68']['until'] - m.time.time(), 3000)
        self.assertEqual(self.merges, [])

    def test_b6_fresh_changes_session_on_unchanged_tree_and_description_is_hourly_blocker(self):
        # A fresh oracle session re-reviews unchanged evidence and says changes again: #48 forbids a paid pass
        # on unchanged evidence, so this is the hourly BLOCKER, even though the session id is new.
        self.candidates = [cand('changes', session='ses_first', idle=2)]
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.cp()['phase'], 'code')
        cp = self.cp()
        cp['phase'] = 'ci'
        self.w.state.save_checkpoint(cp)
        self.w.state.clear_retry('issue:68')
        self.candidates = [cand('changes', session='ses_first', idle=2),
                           cand('changes', session='ses_fresh', idle=9)]
        self.cycle()
        notices = self.w.state.db.load_notices(self.w.state.name)
        self.assertIn('BLOCKER', notices['review-negative:issue:68']['message'])
        self.assertGreater(self.w.state.retry_map()['issue:68']['until'] - m.time.time(), 3000)
        self.assertEqual(self.cp()['review_negative_session'], 'ses_fresh')
        self.assertEqual(self.merges, [])

    def test_b6_negative_then_description_change_then_new_session_is_routed_not_blocked_then_repeat_blocks(self):
        # Negative (ses_neg, body A) -> description changed to B -> a NEW oracle session says changes again on the
        # same tree: that is a real new review of the changed description, so it routes normally (not a BLOCKER).
        # The next sighting of that same new session with nothing changed is the hourly BLOCKER.
        self.candidates = [cand('changes', session='ses_neg', idle=2)]
        self.checkpoint('ci')
        self.cycle()
        self.pr['body'] = 'corrected description B'
        self.candidates = [cand('changes', session='ses_neg', idle=2),
                           cand('changes', session='ses_after_edit', idle=9)]
        cp = self.cp()
        cp['phase'] = 'ci'
        self.w.state.save_checkpoint(cp)
        self.w.state.clear_retry('issue:68')
        self.cycle()
        cp = self.cp()
        self.assertEqual(cp['review_negative_session'], 'ses_after_edit')
        self.assertEqual(cp['phase'], 'code')
        self.assertNotIn('review-negative:issue:68', self.w.state.db.load_notices(self.w.state.name), 'a new session after a change is not a BLOCKER')
        self.assertLess(self.w.state.retry_map()['issue:68']['until'] - m.time.time(), 3000,
                        'a real change routes with the normal short retry')
        cp['phase'] = 'ci'
        self.w.state.save_checkpoint(cp)
        self.w.state.clear_retry('issue:68')
        self.cycle()  # the same new session again, nothing changed since: BLOCKER
        notices = self.w.state.db.load_notices(self.w.state.name)
        self.assertIn('BLOCKER', notices['review-negative:issue:68']['message'])
        self.assertGreater(self.w.state.retry_map()['issue:68']['until'] - m.time.time(), 3000)
        self.assertEqual(self.merges, [])

    def test_n_reapproval_of_same_tree_with_unchanged_description_is_not_accepted(self):
        # B4: negative review of TREE1, the description is NOT changed, and a newer approve covers TREE1.
        # That approve is refused: nothing changed since the negative review.
        self.candidates = [cand('changes', session='ses_negative', idle=2)]
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.cp()['phase'], 'code')
        self.candidates = [cand('changes', session='ses_negative', idle=2),
                           cand('approve', session='ses_unchanged_approve', idle=9)]
        self.cycle()  # code: agent pass makes no change -> ci
        self.cycle()  # ci: review_gate refuses the approve -> code with the BLOCKER-style retry
        self.assertEqual(self.merges, [], 'an approve on an unchanged tree and description must not merge')
        cp = self.cp()
        self.assertEqual(cp['phase'], 'code')
        self.assertNotIn('review_evidence', cp)
        self.assertIn('approve after a negative review of the same tree with no code or description change',
                      self.w.state.retry_map()['issue:68']['reason'])
        feedback = ' '.join(cp['review_feedback'].split())
        self.assertIn('must be addressed by a code or PR description change before a new oracle review', feedback)
        self.assertIn('a re-approval of the unchanged tree and description is not accepted', feedback)
        self.assertNotIn('needs no extra review', feedback)

    def test_n_repeated_same_negative_session_on_unchanged_tree_is_blocker_with_hourly_retry(self):
        self.candidates = [cand('changes', session='ses_negative')]
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.cp()['phase'], 'code')
        # The agent pass made no change: the head tree is still TREE1 and the latest result is the same session.
        cp = self.cp()
        cp['phase'] = 'ci'
        self.w.state.save_checkpoint(cp)
        self.cycle()
        retry = self.w.state.retry_map()['issue:68']
        self.assertGreater(retry['until'] - m.time.time(), 3000, 'a repeat of the same negative session waits an hour')
        notices = self.w.state.db.load_notices(self.w.state.name)
        self.assertIn('BLOCKER', notices['review-negative:issue:68']['message'])
        self.assertEqual(self.merges, [])

    def test_n_missing_duplicate_malformed_wrong_tree_or_non_stop_outcome_never_merges(self):
        variants = {
            'missing_line': dict(outcome_lines=[]),
            'duplicate_lines': dict(outcome_lines=[outcome_line('approve', TREE1), outcome_line('approve', TREE1)]),
            'malformed_line': dict(outcome_lines=['ORACLE_REVIEW_OUTCOME: approve tree=' + TREE1 + ' extra']),
            'uppercase_hex': dict(outcome_lines=['ORACLE_REVIEW_OUTCOME: approve tree=' + 'A' * 40]),
            'wrong_tree': dict(outcome_lines=[outcome_line('approve', TREE2)]),
            'non_stop_finish': dict(final_finish='length'),
            'no_finish': dict(final_finish=None),
        }
        for name, override in variants.items():
            with self.subTest(variant=name):
                cdb.clear_checkpoint(self.w)
                self.candidates = [cand('approve', **override)]
                self.checkpoint('ci')
                self.cycle()
                cp = self.cp()
                self.assertNotIn('review_evidence', cp)
                self.assertNotEqual(cp['phase'], 'merge')
                self.assertEqual(self.merges, [])

    # ----- format-only defects (issue #171): one clarification of the same session per head ----------------------
    def test_format_only_defect_offers_one_clarification_then_a_restated_approve_merges_the_exact_sha(self):
        # Observed live defect: the oracle wrote `VERDICT: APPROVE` (no outcome line). Its snapshot is the head tree.
        self.candidates = [cand(None, session='ses_format', trees=[TREE1], outcome_lines=[], last_line='VERDICT: APPROVE')]
        self.checkpoint('ci')
        self.cycle()
        cp = self.cp()
        self.assertEqual(cp['phase'], 'code')
        self.assertNotIn('review_evidence', cp)
        self.assertEqual(self.merges, [])
        feedback = ' '.join(cp['review_feedback'].split())
        self.assertIn('Continue oracle session ses_format', feedback)
        self.assertIn(TREE1[:12], feedback)
        self.assertIn('restated as the final outcome line', feedback)
        self.assertIn('Do not ask it to re-review', feedback)
        self.assertIn('PR comments are never approval', feedback)
        # Zero lines may also be a consultation or partial review: restating is allowed only for a session briefed as
        # the FINAL review of this tree and completed; otherwise a NEW session is required, never a restatement.
        self.assertIn('ONLY IF that session was briefed as the FINAL review of this exact tree and completed it', feedback)
        self.assertIn('If it was a consultation or did not complete a full final review of this tree', feedback)
        self.assertIn('a NEW review turn is required', feedback)
        self.assertEqual(self.w.state.db.load_notices(self.w.state.name).get('review-missing:issue:68'), None)
        # The agent continues the same session: it restates its verdict as the contract line, on the same tree.
        self.candidates = [cand('approve', session='ses_format', trees=[TREE1])]
        cp['phase'] = 'ci'
        self.w.state.save_checkpoint(cp)
        self.w.state.clear_retry('issue:68')
        self.finish()
        self.assertEqual(len(self.merges), 1)
        self.assertEqual(self.merges[0][-1], SHA, 'the restated approve merges the exact head SHA, no new commit')

    def test_commit_sha_as_tree_is_a_format_only_defect_and_is_offered_one_clarification(self):
        # Observed live defect: the oracle wrote the commit SHA where the tree belongs; its snapshot is the head tree.
        self.candidates = [cand(None, session='ses_sha', trees=[TREE1],
                                outcome_lines=[f'ORACLE_REVIEW_OUTCOME: approve tree={SHA}'],
                                last_line=f'ORACLE_REVIEW_OUTCOME: approve tree={SHA}')]
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.merges, [])
        self.assertNotIn('review_evidence', self.cp())
        self.assertIn('Continue oracle session ses_sha', ' '.join(self.cp()['review_feedback'].split()))

    def test_repeat_format_only_defect_at_the_same_head_gets_no_offer_and_the_hourly_blocker(self):
        self.candidates = [cand(None, session='ses_format', trees=[TREE1], outcome_lines=[], last_line='VERDICT: APPROVE')]
        self.checkpoint('ci')
        self.cycle()  # first observation: the one clarification is offered
        cp = self.cp()
        cp['phase'] = 'ci'
        self.w.state.save_checkpoint(cp)
        self.w.state.clear_retry('issue:68')
        self.cycle()  # the same head, still format-defective: no second offer
        cp = self.cp()
        feedback = ' '.join(cp['review_feedback'].split())
        self.assertNotIn('Continue oracle session', feedback)
        self.assertIn('A format-only clarification is offered only on the first missing-evidence observation at a head', feedback)
        self.assertIn('a NEW review turn is required, not a clarification', feedback)
        self.assertIn('BLOCKER', self.w.state.db.load_notices(self.w.state.name)['review-missing:issue:68']['message'])
        self.assertGreater(self.w.state.retry_map()['issue:68']['until'] - m.time.time(), 3000)
        self.assertEqual(self.merges, [])

    def test_format_only_defect_after_a_missing_review_at_the_same_head_gets_no_offer(self):
        # B2: review_missing_head is set by every missing-evidence route, so a first "no review yet" observation at
        # head H also counts as the first observation at H. A later format-only session at H must not claim an offer.
        self.candidates = []
        self.checkpoint('ci')
        self.cycle()  # no oracle session at all: a plain missing-evidence route at this head
        self.assertEqual(self.cp().get('review_missing_head'), SHA)
        self.candidates = [cand(None, session='ses_format', trees=[TREE1], outcome_lines=[], last_line='VERDICT: APPROVE')]
        cp = self.cp()
        cp['phase'] = 'ci'
        self.w.state.save_checkpoint(cp)
        self.w.state.clear_retry('issue:68')
        self.cycle()
        feedback = ' '.join(self.cp()['review_feedback'].split())
        self.assertNotIn('Continue oracle session', feedback)
        self.assertNotIn('Format-only clarification (not a finding)', feedback, 'no offer was made at this head')
        self.assertNotIn('already offered', feedback, 'the note must not claim an offer that never happened')
        self.assertIn('a NEW review turn is required, not a clarification', feedback)
        self.assertEqual(self.merges, [])

    def test_format_only_clarification_on_a_new_head_is_offered_again(self):
        # The offer is bounded per head (review_missing_head), not forever: a new head starts a new first observation.
        self.candidates = [cand(None, session='ses_format', trees=[TREE1], outcome_lines=[], last_line='VERDICT: APPROVE')]
        self.checkpoint('ci')
        self.cycle()
        self.assertIn('Continue oracle session ses_format', ' '.join(self.cp()['review_feedback'].split()))
        self.candidates = [cand(None, session='ses_format_b', trees=[TREE2], outcome_lines=[], last_line='VERDICT: APPROVE')]
        self.pr['head']['sha'] = NEW
        cp = self.cp()
        cp['phase'] = 'ci'
        self.w.state.save_checkpoint(cp)
        self.w.state.clear_retry('issue:68')
        self.cycle()
        self.assertIn('Continue oracle session ses_format_b', ' '.join(self.cp()['review_feedback'].split()))

    def test_format_only_defects_that_are_not_clarifiable_get_no_offer(self):
        # Fail closed: duplicate lines, non-stop finish, an incomplete snapshot, a failed or running newest session,
        # and a turn whose snapshots saw non-equivalent other trees is never offered a clarification.
        variants = {
            'duplicate_lines': dict(outcome_lines=[outcome_line('approve', TREE1), outcome_line('approve', TREE1)]),
            'non_stop_finish': dict(final_finish='length'),
            'incomplete_snapshot': dict(snapshot_complete=False),
            'failed': dict(outcome='failed'),
            'running': dict(active=True, idle=None),
            'continued_across_trees': dict(trees=[TREE2, TREE1]),
        }
        for name, override in variants.items():
            with self.subTest(variant=name):
                cdb.clear_checkpoint(self.w)
                self.w.state.clear_retry('issue:68')
                self.candidates = [cand(None, session='ses_x', **dict(dict(outcome_lines=[], last_line='VERDICT: APPROVE'),
                                                                       **override))]
                self.checkpoint('ci')
                self.cycle()
                feedback = ' '.join(self.cp()['review_feedback'].split())
                self.assertNotIn('Continue oracle session', feedback)
                self.assertEqual(self.merges, [])

    def test_n_outcome_line_followed_by_other_text_is_not_the_last_line_and_never_merges(self):
        # The contract says the line ENDS the final message. A valid line followed by more text is refused.
        self.candidates = [cand('approve', last_line='thanks, done')]
        self.checkpoint('ci')
        self.cycle()
        cp = self.cp()
        self.assertNotIn('review_evidence', cp)
        self.assertEqual(self.merges, [])
        self.assertIn('not its last line', self.w.state.retry_map()['issue:68']['reason'])

    def test_n_stored_approve_does_not_survive_an_agent_pass_that_adds_a_newer_changes_on_the_same_tree(self):
        # B1: stored approve (ses_ok) on TREE1; PR CI fails, so the task goes to code; the agent pass adds a newer
        # oracle `changes` session on the same tree. The stored approve must not carry the merge.
        self.candidates = [cand('approve', session='ses_ok', idle=2)]
        self.checkpoint('ci', review_evidence=self.stored(SHA, TREE1, 'approve'))
        self.checkpoint_ci_state = 'failed'
        ci_patch = patch.object(controller_github, 'pr_ci_state', side_effect=lambda *a, **k: self.checkpoint_ci_state)
        ci_patch.start()
        self.addCleanup(ci_patch.stop)

        def agent_adds_changes():
            self.candidates = [cand('approve', session='ses_ok', idle=2),
                               cand('changes', session='ses_newer_changes', idle=9)]
            self.checkpoint_ci_state = 'passed'
        self.on_agent = agent_adds_changes
        # ci (CI failed) -> code -> agent pass adds changes -> the gate routes the negative review back to code.
        for _ in range(3):
            self.cycle()
            if (self.cp() or {}).get('review_negative_session'):
                break
        self.assertEqual(self.merges, [], 'a newer changes on the same tree must block merge')
        cp = self.cp()
        self.assertEqual(cp['phase'], 'code')
        self.assertEqual(cp.get('review_negative_session'), 'ses_newer_changes')
        self.assertNotIn('review_evidence', cp)

    def test_ci_rerun_on_unchanged_tree_keeps_the_existing_approve_without_a_new_review(self):
        # Transient CI failure, tree unchanged: the agent pass adds no oracle session and no commit. The stored approve
        # of this exact tree is still valid, so the task proceeds to merge with no new paid review.
        self.candidates = [cand('approve', session='ses_ok', idle=2)]
        self.checkpoint('ci', review_evidence=self.stored(SHA, TREE1, 'approve'))
        self.checkpoint_ci_state = 'failed'
        ci_patch = patch.object(controller_github, 'pr_ci_state', side_effect=lambda *a, **k: self.checkpoint_ci_state)
        ci_patch.start()
        self.addCleanup(ci_patch.stop)

        def ci_recovers_on_rerun():
            self.checkpoint_ci_state = 'passed'
        self.on_agent = ci_recovers_on_rerun
        self.cycle()  # ci: failed -> code (no agent pass yet)
        self.assertEqual(self.cp()['phase'], 'code')
        self.assertIn('no new oracle review is needed', self.cp()['review_feedback'])
        self.assertEqual(self.lookups, [], 'routing to code does not look up a new review')
        self.w.state.clear_retry('issue:68')
        self.finish()  # code: agent pass (no commit, no new session); ci passes; merge
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(len(self.merges), 1)
        self.assertEqual(self.merges[0][-1], SHA, 'the exact tree that the existing approve covers merges')

    # ----- (B3) the newest oracle session covering the head tree decides ----------------
    def test_b3_older_fresh_approve_loses_to_newer_continued_changes_on_the_head_tree(self):
        # (a) an older fresh approve, then a newer CONTINUED session (trees [T2, T1]) that ends in changes for T1.
        self.candidates = [cand('approve', session='ses_fresh', idle=2),
                           cand('changes', session='ses_continued', idle=9, trees=[TREE2, TREE1])]
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.merges, [], 'a newer negative on the head tree must block the older approve')
        cp = self.cp()
        self.assertEqual(cp['phase'], 'code')
        self.assertEqual(cp.get('review_negative_session'), 'ses_continued')
        self.assertNotIn('review_evidence', cp)

    def test_b3_older_fresh_approve_loses_to_newer_failed_session_on_the_head_tree(self):
        # (b) an older fresh approve, then a newer session on the head tree whose outcome is failed.
        self.candidates = [cand('approve', session='ses_fresh', idle=2),
                           cand('approve', session='ses_failed', idle=9, outcome='failed')]
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.merges, [])
        cp = self.cp()
        self.assertNotIn('review_evidence', cp)
        self.assertEqual(cp['phase'], 'code')
        reason = self.w.state.retry_map()['issue:68']['reason']
        self.assertIn('ses_failed', reason)
        self.assertIn('outcome failed', reason)

    def test_b3_older_continued_changes_loses_to_newer_fresh_approve_and_merges(self):
        # (c) an older continued changes, then a newer fresh approve on the head tree: the approve decides.
        self.candidates = [cand('changes', session='ses_continued_old', idle=2, trees=[TREE2, TREE1]),
                           cand('approve', session='ses_fresh_new', idle=9)]
        self.checkpoint('ci')
        self.finish()
        self.assertEqual(len(self.merges), 1)
        self.assertEqual(self.merges[0][-1], SHA)

    def test_b3_newer_session_still_running_on_the_head_tree_blocks_merge(self):
        # (d) an older fresh approve, then a newer oracle on the head tree that is still active or not idle.
        variants = {
            'active': dict(active=True, idle=9),
            'not_idle': dict(idle=None),
            'inactive_without_idle_time': dict(active=False, idle=0),
        }
        for name, override in variants.items():
            with self.subTest(variant=name):
                cdb.clear_checkpoint(self.w)
                self.w.state.clear_retry('issue:68')
                self.candidates = [cand('approve', session='ses_fresh', idle=2),
                                   cand('approve', session='ses_running', **override)]
                self.checkpoint('ci')
                self.cycle()
                self.assertEqual(self.merges, [])
                self.assertNotIn('review_evidence', self.cp())
                self.assertIn('ses_running', self.w.state.retry_map()['issue:68']['reason'])

    # ----- (f) restart and legacy checkpoints -------------------------------------
    def test_f_restart_with_stored_evidence_for_current_head_skips_lookup(self):
        self.candidates = []  # sessions cleaned up: stored evidence is the only proof
        self.checkpoint('ci', review_evidence=self.stored(SHA, TREE1))
        self.finish()
        self.assertEqual(self.lookups, [])
        self.assertEqual(len(self.merges), 1)

    def test_f_legacy_merge_checkpoint_without_evidence_fails_closed_without_ai_or_lookup(self):
        self.candidates = [cand('approve')]  # an accepted candidate exists but is not consulted at merge
        self.checkpoint('merge', ready_sha=SHA)
        self.cycle()
        cp = self.cp()
        self.assertEqual(cp['phase'], 'code')
        self.assertNotIn('ready_sha', cp)
        self.assertEqual(self.merges, [])
        self.assertEqual(self.lookups, [])
        self.assertIn('evidence', cp['review_feedback'])

    # ----- (g) repeated missing evidence -----------------------------------------
    def test_g_repeated_missing_evidence_at_same_head_is_blocker_with_hourly_retry(self):
        self.candidates = []
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.cp().get('review_missing_head'), SHA)
        first = self.w.state.retry_map()['issue:68']['until'] - m.time.time()
        self.assertLess(first, 3000, 'first miss uses the short retry')
        cp = self.cp()
        cp['phase'] = 'ci'
        self.w.state.save_checkpoint(cp)
        self.cycle()
        retry = self.w.state.retry_map()['issue:68']
        self.assertGreater(retry['until'] - m.time.time(), 3000, 'repeat at the same head waits an hour')
        notices = self.w.state.db.load_notices(self.w.state.name)
        self.assertIn('BLOCKER', notices['review-missing:issue:68']['message'])
        self.assertEqual(self.merges, [])
        self.assertEqual(len(self.lookups), 2)

    # ----- (B2) red-main repair PR without evidence must not deadlock ---------------
    def repair_setup(self):
        """Renovate repair checkpoint at ci (issue #48 review B2).

        The repair PR (pr_number, open, head SHA) is what `related_pr` pins in ci. The original Renovate
        PR (number 68 here, merged) is what the `code` branch would fall back to: the bug path.
        """
        # The original Renovate PR is a genuine verified bot PR (so the code-branch identity guard passes
        # and the reaching of the "already merged" raise is the only thing that could fail).
        renovate_repo = {'full_name': 'org/demo'}
        original = {'number': 68, 'state': 'closed', 'merged_at': '2026-11-26T11:00:00Z',
                    'base': {'ref': 'main', 'repo': renovate_repo}, 'draft': False,
                    'user': {'login': 'renovate[bot]', 'type': 'Bot', 'id': 29139614},
                    'head': {'sha': 'c' * 40, 'repo': renovate_repo}}
        # The repair PR is agent-authored and must live in this repository (not a fork) for the identity guard.
        self.pr_store = {68: original, 94: dict(self.pr, number=94, head={'sha': SHA, 'repo': renovate_repo})}
        # setUp stubs related_pr with a fixed PR; this test needs the real rule (repair pin in ci).
        # patch.object on an instance sets an attribute; stopping it restores the class method.
        self.stop_related_pr_stub()
        pr_stub = patch.object(controller_github, 'pr_data', side_effect=lambda repo, n: dict(self.pr_store[int(n)]))
        pr_stub.start()
        self.addCleanup(pr_stub.stop)
        cp = {'kind': 'renovate', 'number': 68, 'url': 'https://github.com/org/demo/pull/68',
              'phase': 'ci', 'pr_number': 94, 'repairing': True, 'retry_same_task': True,
              'started': m.time.time()}
        self.w.state.save_checkpoint(cp)

    def stop_related_pr_stub(self):
        if self.related_pr_active:
            self.related_pr_stub.stop()
            self.related_pr_active = False

    def cycle_renovate(self):
        self.w._cycle('renovate', 68, 'https://github.com/org/demo/pull/68', None)

    def test_b2_repair_checkpoint_without_evidence_returns_to_agent_on_repair_pr(self):
        self.candidates = []
        self.repair_setup()
        self.cycle_renovate()  # missing evidence: returns to code; must not raise "already merged"
        cp = self.cp()
        self.assertEqual(cp['phase'], 'code', 'missing evidence on a repair checkpoint returns to the agent')
        self.assertIn('evidence', cp['review_feedback'])
        self.assertEqual(self.prompts, [], 'no AI call in the cycle that detects the missing review')
        self.assertEqual(self.merges, [])
        self.cycle_renovate()  # code: the agent works the repair PR, not the merged original
        self.assertEqual(len(self.prompts), 1)
        self.assertIn('Continue the existing repair PR #94 for the red main', ' '.join(self.prompts[0].split()))
        cp = self.cp()
        self.assertEqual((cp['phase'], cp['pr_number'], cp['repairing']), ('ci', 94, True))
        self.cycle_renovate()  # still no review of the same head: a repeat is a BLOCKER with the hourly retry
        self.assertEqual(self.cp()['phase'], 'code')
        notices = self.w.state.db.load_notices(self.w.state.name)
        self.assertIn('BLOCKER', notices['review-missing:renovate:68']['message'])
        self.assertGreater(self.w.state.retry_map()['renovate:68']['until'] - m.time.time(), 3000,
                           'the hourly retry applies to a repeated missing repair review')
        self.assertEqual(self.merges, [])

    def test_agent_handled_renovate_pr_without_oracle_evidence_is_never_merged_on_green_ci(self):
        # Once an agent worked on a Renovate task it needs the exact-tree native oracle gate: green CI alone must not
        # merge it, in ci or in merge. Only an untouched original candidate is exempt (issue #230, test_e2e_controller).
        self.candidates = []
        self.repair_setup()
        self.w.state.save_checkpoint({'kind': 'renovate', 'number': 68, 'url': 'https://github.com/org/demo/pull/68',
                                'phase': 'ci', 'pr_number': 68, 'retry_same_task': True, 'started': m.time.time()})
        self.pr_store[68] = dict(self.pr_store[68], state='open', merged_at=None, merge_commit_sha=None,
                                 head={'sha': SHA, 'repo': {'full_name': 'org/demo'}})
        self.cycle_renovate()
        self.assertEqual(self.cp()['phase'], 'code')
        self.assertNotIn('ready_sha', self.cp())
        self.assertEqual(self.merges, [])
        self.assertEqual(self.prompts, [], 'the detecting cycle makes no agent call')
        self.w.state.save_checkpoint({'kind': 'renovate', 'number': 68, 'url': 'https://github.com/org/demo/pull/68',
                                'phase': 'merge', 'pr_number': 68, 'ready_sha': SHA, 'retry_same_task': True,
                                'started': m.time.time()})
        self.cycle_renovate()
        self.assertEqual(self.cp()['phase'], 'code')
        self.assertEqual(self.merges, [])

    def test_b2_repair_negative_review_returns_to_agent_then_merges_the_fixed_repair_head(self):
        self.candidates = [cand('changes')]
        self.repair_setup()
        self.on_agent = lambda: self.pr_store[94]['head'].update(sha=NEW)  # the agent pushes a fix to the repair PR
        self.cycle_renovate()  # negative review of the repair head: returns to code with findings
        cp = self.cp()
        self.assertEqual(cp['phase'], 'code')
        self.assertIn('requested changes', cp['review_feedback'])
        self.cycle_renovate()  # code: agent fixes the repair PR (head moves) and it returns to ci
        self.assertEqual(len(self.prompts), 1)
        self.assertIn('Continue the existing repair PR #94 for the red main', ' '.join(self.prompts[0].split()))
        self.assertEqual(self.cp()['phase'], 'ci')
        self.candidates = [cand('approve', tree=TREE2, session='ses_on_tree2', trees=[TREE2])]
        self.cycle_renovate()  # a fresh approve of the fixed tree stores evidence and proceeds to merge
        self.assertEqual((self.cp()['phase'], self.cp()['ready_sha']), ('merge', NEW))
        self.cycle_renovate()
        self.assertEqual(len(self.merges), 1)
        self.assertEqual(self.merges[0][3], '94')
        self.assertEqual(self.merges[0][-1], NEW, 'merge pins the exact fixed repair head')
        self.assertEqual(len(self.prompts), 1, 'no AI call on the way to merge')

    def test_b2_repair_checkpoint_proceeds_once_evidence_appears(self):
        self.candidates = []
        self.repair_setup()
        self.cycle_renovate()  # missing evidence: returns to code
        self.assertEqual(self.cp()['phase'], 'code')
        self.cycle_renovate()  # agent pass on the repair PR (no new commit here)
        self.assertEqual(self.cp()['phase'], 'ci')
        # A completed oracle review of the repair PR head now exists; the retry window is cleared.
        self.candidates = [cand('approve')]
        self.w.state.clear_retry('renovate:68')
        self.cycle_renovate()
        cp = self.cp()
        self.assertEqual(cp['review_evidence']['sha'], SHA, 'the next cycle stores evidence for the head')
        self.assertEqual(cp['phase'], 'merge', 'with evidence and green CI the repair proceeds to merge')
        self.assertEqual(cp['ready_sha'], SHA)
        self.cycle_renovate()  # merge phase: the exact pinned head is merged
        # The post-merge read in the controller sees the repair PR merged in the store.
        self.assertEqual(len(self.merges), 1)
        self.assertEqual(self.merges[0][3], '94', 'the repair PR is the one merged')
        self.assertEqual(self.merges[0][-2:], ['--match-head-commit', SHA], 'merge pins the exact reviewed head')
        self.assertEqual(len(self.prompts), 1, 'only the repair agent pass; no AI call on the way to merge')

    # ----- (h) negative completed review, fixer correction, new tree ---------------
    def test_h_review_of_old_tree_is_invalid_after_fixer_changes_the_tree(self):
        # The old review is recorded for TREE1 (its outcome is never judged here).
        self.candidates = [cand('approve', session='ses_on_tree1', trees=[TREE1])]
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.cp()['phase'], 'merge')
        # The fixer pushes a correction: the head moves to TREE2 while the merge is pending.
        self.pr['head']['sha'] = NEW
        self.cycle()
        cp = self.cp()
        self.assertEqual(cp['phase'], 'code')
        self.assertNotIn('review_evidence', cp)
        self.assertEqual(self.merges, [])
        # Agent pass for the correction; then the ci gate finds no review of TREE2 and returns to code.
        self.cycle()
        self.assertEqual(self.cp()['phase'], 'ci')
        self.cycle()
        self.assertEqual(self.cp()['phase'], 'code')
        self.assertEqual(self.merges, [])
        self.assertEqual(self.lookups[-1], ['--oracle-reviews', 'issue', '68', TREE2])
        # Only a review of the new tree satisfies the gate.
        self.candidates = [cand('approve', tree=TREE2, session='ses_on_tree2', trees=[TREE2])]
        self.finish()
        self.assertEqual(len(self.merges), 1)
        self.assertEqual(self.merges[0][-1], NEW)

    # ----- invalidation points -----------------------------------------------------
    def test_divergence_routing_drops_stored_evidence(self):
        self.candidates = []
        self.checkpoint('ci', review_evidence=self.stored(SHA, TREE1))
        self.pr['mergeable_state'] = 'behind'
        self.cycle()
        cp = self.cp()
        self.assertEqual(cp['phase'], 'code')
        self.assertNotIn('review_evidence', cp)
        self.assertEqual(self.lookups, [])

    def test_head_change_at_merge_drops_evidence_and_ready_sha(self):
        self.checkpoint('merge', ready_sha=SHA, review_evidence=self.stored(SHA, TREE1))
        self.pr['head']['sha'] = NEW
        self.cycle()
        cp = self.cp()
        self.assertEqual(cp['phase'], 'code')
        self.assertNotIn('review_evidence', cp)
        self.assertNotIn('ready_sha', cp)
        self.assertEqual(self.merges, [])

    def test_coding_prompt_asks_for_final_oracle_review_on_the_exact_head_tree(self):
        self.candidates = []
        self.checkpoint('code')
        self.cycle()
        self.assertTrue(self.prompts)
        self.assertIn('exact final PR head', self.prompts[0].replace('\n', ' '))
        self.assertIn('`oracle`', self.prompts[0])
        flat = ' '.join(self.prompts[0].split())
        self.assertIn('The first review of the task is a NEW `oracle` subagent session', flat)
        self.assertIn('counts only when its own snapshot is the final tree alone', flat)

    # ----- snapshot trees verified by the wrapper (git-ignored extras only) -------------
    def test_equivalent_snapshot_tree_is_accepted_as_head_tree_for_approve(self):
        # Live case: the snapshot differs from the head tree only by Git-ignored files, so approve merges.
        self.candidates = [cand('approve', trees=[TREE2], tree_checks={TREE2: {'result': 'equivalent', 'reason': 'x'}})]
        self.checkpoint('ci')
        self.finish()
        self.assertEqual(len(self.merges), 1)
        self.assertEqual(self.merges[0][-1], SHA)

    def test_different_snapshot_tree_never_counts_for_approve(self):
        self.candidates = [cand('approve', trees=[TREE2], tree_checks={TREE2: {'result': 'different', 'reason': 'x'}})]
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.merges, [])
        self.assertNotIn('review_evidence', self.cp())

    def test_newer_unverifiable_candidate_does_not_let_an_older_approve_through(self):
        self.candidates = [cand('approve', session='ses_old', idle=2),
                           cand('approve', session='ses_unknown', idle=9, trees=[TREE2],
                                tree_checks={TREE2: {'result': 'unverifiable', 'reason': 'no store'}})]
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.merges, [])
        self.assertNotIn('review_evidence', self.cp())
        self.assertIn('ses_unknown', self.w.state.retry_map()['issue:68']['reason'])

    def test_continued_session_with_a_different_other_tree_cannot_approve(self):
        self.candidates = [cand('approve', session='ses_continued', idle=9, trees=[TREE1, TREE2],
                                tree_checks={TREE2: {'result': 'different', 'reason': 'x'}})]
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.merges, [])
        self.assertNotIn('review_evidence', self.cp())

    def test_changes_from_an_equivalent_snapshot_tree_is_negative_evidence(self):
        self.candidates = [cand('changes', session='ses_neg', trees=[TREE2],
                                tree_checks={TREE2: {'result': 'equivalent', 'reason': 'x'}})]
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.cp()['phase'], 'code')
        self.assertEqual(self.cp()['review_negative_session'], 'ses_neg')
        self.assertEqual(self.merges, [])

    # ----- issue #367: review turns of one oracle session ---------------------------
    # A turn is one candidate (session + turn). Turn t1 reviewed TREE1 and said changes (superseded by t2); turn t2, a
    # resumed correction of the same session on the head tree TREE2 alone, approves. Only the turn's own snapshots decide.
    def test_changes_then_resumed_fix_approve_on_same_session_merges_the_exact_head_sha(self):
        self.pr['head']['sha'] = NEW  # head tree is TREE2
        self.candidates = [
            cand('approve', session='ses_turns', turn='t2', superseded=False, trees=[TREE2], tree=TREE2),
            cand('changes', session='ses_turns', turn='t1', superseded=True, trees=[TREE1], tree=TREE1, idle=1),
        ]
        self.checkpoint('ci')
        self.finish()
        self.assertEqual(len(self.merges), 1, 'the resumed turn approves the corrected head')
        argv = self.merges[0]
        self.assertEqual(argv[argv.index('--match-head-commit') + 1], NEW, 'the merge is pinned to the exact approved SHA')

    def test_superseded_turn_approval_of_the_head_tree_is_not_accepted(self):
        # A later turn on the same session exists (no reply yet, or a changed request): the earlier turn's approve on
        # the head tree does not cover the head any more. It is refused; only a NEW review turn can approve.
        self.candidates = [cand('approve', session='ses_turns', turn='t1', superseded=True, trees=[TREE1], tree=TREE1)]
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.merges, [])
        self.assertNotIn('review_evidence', self.cp())
        self.assertIn('has a later turn', self.w.state.retry_map()['issue:68']['reason'])

    def test_a_listed_interrupted_turn_with_an_idle_time_does_not_block_a_later_approve(self):
        # Issue #367 item 2, gate side: the listing gives an interrupted turn 1 on the head tree its creation time as
        # `idle` (see test_oracle_reviews). The gate then ranks turn 1 as finished, and the later approving turn 2 wins.
        # This does not prove the listing fix by itself; that is test_an_interrupted_superseded_turn_without_completion_time.
        self.candidates = [
            cand('approve', session='ses_turns', turn='t2', superseded=False, trees=[TREE1], tree=TREE1, idle=30),
            cand(None, session='ses_turns', turn='t1', superseded=True, trees=[TREE1], tree=TREE1, idle=20,
                 active=False, outcome='incomplete'),
        ]
        self.checkpoint('ci')
        self.finish()
        self.assertEqual(len(self.merges), 1, 'the later approving turn merges; the interrupted one does not block it')
        argv = self.merges[0]
        self.assertEqual(argv[argv.index('--match-head-commit') + 1], SHA)

    def test_a_newer_turn_with_no_snapshot_tree_fails_closed_over_an_older_approve(self):
        # Issue #367 item 3: a newer candidate with no snapshot trees at all (another session interrupted before any
        # complete snapshot) may be a review of this head the listing cannot attribute. It must not be outranked.
        self.candidates = [cand('approve', session='ses_old', idle=2, trees=[TREE1]),
                           cand(None, session='ses_empty', idle=9, trees=[], tree=None, outcome='incomplete',
                                snapshot_complete=False, outcome_lines=[], last_line=None)]
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.merges, [], 'an older approve does not merge over a newer tree-less session')
        self.assertNotIn('review_evidence', self.cp())
        self.assertIn('no snapshot tree to judge', self.w.state.retry_map()['issue:68']['reason'])

    def test_a_newer_treeless_turn_does_not_hide_a_negative_and_a_later_same_body_approve_is_refused(self):
        # A resume interrupted before its first complete snapshot leaves a newer turn with no tree. It blocks an older
        # approve, but it must not discard a completed `changes`: the findings route and the body stays bound.
        self.candidates = [cand('changes', session='ses_turns', turn='t1', superseded=True, idle=2, trees=[TREE1]),
                           cand(None, session='ses_turns', turn='t2', superseded=False, idle=9, trees=[], tree=None,
                                outcome='interrupted', snapshot_complete=False, outcome_lines=[], last_line=None)]
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.cp()['review_negative_session'], 'ses_turns@t1')
        self.assertIn('You decide the resolution of the legitimate blocking findings', self.cp()['review_feedback'])
        self.w.state.clear_retry('issue:68')
        self.candidates = [cand('approve', session='ses_new', idle=12, trees=[TREE1], tree=TREE1)]
        self.checkpoint('ci', **{k: v for k, v in self.cp().items() if k.startswith('review_negative_')})
        self.cycle()
        self.assertEqual(self.merges, [], 'an approve over the unchanged tree and description is refused')
        self.assertIn('approve after a negative review', self.w.state.retry_map()['issue:68']['reason'])

    def test_a_session_that_ran_as_another_agent_cannot_approve(self):
        # A fixer resumed as oracle would otherwise approve its own work from a clean latest turn.
        self.candidates = [cand('approve', session='ses_fix', turn='t2', superseded=False, oracle_only=False,
                                trees=[TREE1], tree=TREE1)]
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.merges, [])
        self.assertNotIn('review_evidence', self.cp())
        self.assertIn('also ran as another agent', self.cp()['review_feedback'])

    def test_changes_from_a_session_that_ran_as_another_agent_binds_and_asks_for_a_new_session(self):
        self.candidates = [cand('changes', session='ses_fix', oracle_only=False, trees=[TREE1], tree=TREE1)]
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.cp()['review_negative_session'], 'ses_fix')
        self.assertIn('do not resume it', self.cp()['review_feedback'])

    def test_a_resumed_unanswered_turn_with_the_previous_idle_time_still_blocks_a_later_started_approve(self):
        # The resumed turn started after the other approve finished, but its session still shows the older idle time.
        self.candidates = [cand('approve', session='ses_good', idle=30, created=20, trees=[TREE1], tree=TREE1),
                           cand(None, session='ses_resumed', idle=10, created=40, trees=[], tree=None,
                                snapshot_complete=False, outcome_lines=[], last_line=None)]
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.merges, [])
        self.assertIn('no snapshot tree to judge', self.w.state.retry_map()['issue:68']['reason'])

    def test_an_idle_less_treeless_inactive_session_created_before_a_good_approve_does_not_block_it(self):
        # Issue #367 item 2: an inactive, tree-less session with no idle time used to rank as running forever. Ordered by
        # its creation time, it is older than the approving session, so the approve wins and merges.
        self.candidates = [
            cand('approve', session='ses_good', idle=30, created=20, trees=[TREE1], tree=TREE1),
            cand(None, session='ses_stale', idle=None, created=5, trees=[], tree=None, outcome='incomplete',
                 active=False, snapshot_complete=False, outcome_lines=[], last_line=None),
        ]
        self.checkpoint('ci')
        self.finish()
        self.assertEqual(len(self.merges), 1, 'an older tree-less session does not block the newer approve')
        argv = self.merges[0]
        self.assertEqual(argv[argv.index('--match-head-commit') + 1], SHA)

    def test_an_idle_less_treeless_inactive_session_created_after_the_approve_still_blocks(self):
        # The same session created AFTER the approve finished is newer: it is not outranked, so the gate refuses the approve.
        self.candidates = [
            cand('approve', session='ses_good', idle=30, created=20, trees=[TREE1], tree=TREE1),
            cand(None, session='ses_late', idle=None, created=35, trees=[], tree=None, outcome='incomplete',
                 active=False, snapshot_complete=False, outcome_lines=[], last_line=None),
        ]
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.merges, [], 'a newer tree-less session still blocks the older approve')
        self.assertIn('no snapshot tree to judge', self.w.state.retry_map()['issue:68']['reason'])

    def test_a_legacy_plain_negative_binding_is_rebound_by_a_turn_negative_and_blocks_a_later_same_body_approve(self):
        # Issue #367 item 1: a checkpoint written before the turn identity holds the plain session `ses` and body A. The
        # first turn-bearing negative (ses@t2) on the changed body B is a new review: it rebinds to B. A later approve on
        # the same tree with body B is then refused by B4 (the binding matches it), not accepted as the old negative.
        self.pr['body'] = 'description B'
        self.checkpoint('ci', review_negative_tree=TREE1, review_negative_session='ses',
                        review_negative_body=hashlib.sha256(b'description A').hexdigest(),
                        review_negative_seen_body=hashlib.sha256(b'description A').hexdigest())
        self.candidates = [cand('changes', session='ses', turn='t2', superseded=False, trees=[TREE1], tree=TREE1)]
        self.cycle()
        self.assertEqual(self.cp()['review_negative_session'], 'ses@t2')
        self.assertEqual(self.cp()['review_negative_body'], hashlib.sha256(b'description B').hexdigest(),
                         'the turn-bearing negative rebinds to the body it reviewed')
        self.w.state.clear_retry('issue:68')
        self.candidates = [cand('approve', session='ses2', idle=9, trees=[TREE1], tree=TREE1)]
        # Carry over the binding the gate itself wrote.
        self.checkpoint('ci', **{k: v for k, v in self.cp().items() if k.startswith('review_negative_')})
        self.cycle()
        self.assertEqual(self.merges, [], 'an approve with the rebound body B on the same tree is refused')
        self.assertIn('approve after a negative review', self.w.state.retry_map()['issue:68']['reason'])
        self.assertNotIn('review_evidence', self.cp())

    def test_approve_is_refused_when_the_tree_changed_since_the_approval(self):
        # The approved turn saw TREE1; the PR head is now TREE2 and no turn covers it. The stored approve of TREE1 is
        # stale and never merges the new head.
        self.pr['head']['sha'] = NEW
        self.checkpoint('ci', review_evidence=self.stored(SHA, TREE1))
        self.candidates = [cand('approve', session='ses_old', turn='t1', trees=[TREE1], tree=TREE1)]
        self.cycle()
        self.assertEqual(self.merges, [])
        self.assertNotIn('review_evidence', self.cp())

    def test_superseded_changes_on_the_head_tree_beats_an_older_approve(self):
        # An older turn approved the head tree, then a later superseded turn of another session said changes on the
        # same head tree. The newer covering turn decides: its negative evidence stands and blocks the merge.
        self.candidates = [cand('approve', session='ses_old', idle=2, trees=[TREE1]),
                           cand('changes', session='ses_new', turn='t9', superseded=True, idle=9, trees=[TREE1],
                                tree=TREE1)]
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.merges, [])
        self.assertEqual(self.cp()['review_negative_session'], 'ses_new@t9')

    def test_same_session_re_review_of_a_corrected_description_is_a_new_review(self):
        # A changes verdict on TREE1 with description A. The description is corrected to B and the same session runs a
        # new turn that says changes again. The stored binding is per session@turn, so the new turn is a NEW review: it
        # is routed with the corrected-description wording, not as the unchanged repeat BLOCKER.
        self.pr['body'] = 'description A'
        self.candidates = [cand('changes', session='ses_neg', turn='t1', superseded=True, trees=[TREE1], tree=TREE1)]
        self.checkpoint('ci')
        self.cycle()
        first = self.cp()['review_negative_session']
        self.assertEqual(first, 'ses_neg@t1')
        self.pr['body'] = 'description B'
        self.candidates = [cand('changes', session='ses_neg', turn='t2', superseded=False, trees=[TREE1], tree=TREE1)]
        # The first route parks the task in `code` with a 600 s retry. A later CI pass of the gate re-runs it: the
        # test moves it back to `ci` and clears that retry, exactly as the scheduler would after the agent's pass.
        self.w.state.clear_retry('issue:68')
        self.checkpoint('ci', review_negative_tree=TREE1, review_negative_session='ses_neg@t1',
                        review_negative_body=self.cp()['review_negative_body'],
                        review_negative_seen_body=self.cp()['review_negative_seen_body'])
        self.cycle()
        self.assertEqual(self.cp()['review_negative_session'], 'ses_neg@t2')
        # A new turn of the same session is a new review: the orchestrator resolves its findings (the description-changed wording
        # is for a re-sighting of the SAME review, not for a new turn).
        self.assertIn('You decide the resolution of the legitimate blocking findings', self.cp()['review_feedback'])
        self.assertIn('session ses_neg', self.cp()['review_feedback'], 'the feedback still names the plain session ID')

    def test_a_new_session_approve_of_the_new_tree_merges_after_an_older_sessions_negative_on_another_tree(self):
        # Issue #367: an older session said changes on TREE1. The head moves to TREE2 and the older session cannot cover it
        # (its snapshot is another tree), so the gate waits for evidence. A NEW session approves TREE2 and the merge is
        # pinned to the exact new head SHA. The older negative never covers TREE2.
        self.pr['head']['sha'] = NEW  # head tree is TREE2
        # The old session's snapshot is TREE1, a different tree from the head: its tree check says so.
        old = cand('changes', session='ses_old', trees=[TREE1], tree=TREE1,
                   tree_checks={TREE1: {'result': 'different', 'reason': 'different tree'}})
        self.candidates = [old]
        self.checkpoint('ci')
        self.cycle()
        self.assertEqual(self.merges, [], 'the old session on TREE1 never merges the head')
        self.assertNotIn('review_evidence', self.cp(), 'no covering review of TREE2 yet')
        self.assertIn('no oracle session covers head tree', self.w.state.retry_map()['issue:68']['reason'])
        # The resume of ses_old failed; a NEW session reviews TREE2 and approves it.
        new = cand('approve', session='ses_new', trees=[TREE2], tree=TREE2)
        self.candidates = [old, new]
        self.w.state.clear_retry('issue:68')
        self.checkpoint('ci')
        self.finish()
        self.assertEqual(len(self.merges), 1, 'the NEW session approve of the new tree merges')
        argv = self.merges[0]
        self.assertEqual(argv[argv.index('--match-head-commit') + 1], NEW, 'pinned to the exact new head SHA')


if __name__ == '__main__':
    unittest.main()
