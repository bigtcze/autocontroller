"""Objective external blockers (issue #50): park only when safe, recheck on GitHub facts only."""
import importlib.util
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('blocked_controller', str(ROOT / 'autonomy-controller.py'))
m = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)
WSPEC = importlib.util.spec_from_file_location('blocked_wrapper', str(ROOT / 'opencode-project-safe.py'))
wrapper = importlib.util.module_from_spec(WSPEC)
with patch.dict('os.environ', {'AUTONOMY_PROJECT_ROOT': str(ROOT), 'AUTONOMY_PROJECT_NAME': 'demo',
                                'AUTONOMY_PENDING_MARKER': '/tmp/blocked-test-marker.json',
                                'AUTONOMY_OPENCODE': '/tmp/opencode'}):
    WSPEC.loader.exec_module(wrapper)  # reads AUTONOMY_* at import, like tests/e2e_real_wrapper.py

SHA = 'a' * 40
NEW_SHA = 'c' * 40
BLOCKED_OUT = 'work done\nAUTOCONTROLLER_BLOCKED: missing deploy credential'


def issue(n, status='Backlog'):
    return {'item_id': f'ITEM{n}', 'number': n, 'title': f'Task {n}',
            'url': f'https://github.com/org/repo/issues/{n}', 'status': status, 'priority': 'P3'}


def draft_pr(number=21, draft=True):
    return {'number': number, 'state': 'open', 'draft': draft, 'merged_at': None,
            'head': {'sha': SHA}, 'base': {'ref': 'main'}}


class BlockedTaskBase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.worker = m.ProjectWorker({'name': 'demo', 'repo': 'org/repo',
                                       'directory': '/home/example/repositories/repo', 'project_owner': 'org',
                                       'project_number': 2},
                                      {'state_dir': temp.name, 'poll_seconds': 300,
                                       'wrapper': '/tmp/guard', 'opencode': '/tmp/opencode'},
                                      threading.Event(), threading.Lock())
        w = self.worker
        self.base = {'sha': SHA}
        self.pr = None
        for name in ('ensure_unsafe_group_gone',):
            p = patch.object(w, name, return_value=True)
            p.start()
            self.addCleanup(p.stop)
        for name, value in (('checkout_neutral', True), ('quota_until', 0)):
            p = patch.object(w, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        # GitHub facts: base head, related PR and blockers come from the fake state below.
        p = patch.object(m, 'gh_json', side_effect=self.fake_gh_json)
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(m, 'blockers_of', side_effect=lambda repo, n: list(self.blockers))
        p.start()
        self.addCleanup(p.stop)
        self.blockers = []
        p = patch.object(w, 'related_pr', side_effect=lambda *a: dict(self.pr) if self.pr else None)
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(m, 'renovate_prs', return_value=[])
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(w, 'check_maintenance', return_value=None)
        p.start()
        self.addCleanup(p.stop)
        self.board = [issue(11)]

    def fake_gh_json(self, *args, **kw):
        if args[:2] == ('api', 'repos/org/repo/branches/main'):
            return {'commit': {'sha': self.base['sha']}}
        if args[:2] == ('api', 'repos/org/repo/issues/11'):
            return {'number': 11, 'state': 'open', 'labels': [], 'milestone': None, 'assignees': [],
                    'issue_dependencies_summary': None, 'sub_issues_summary': None}
        if args[:2] == ('api', 'repos/org/repo/issues/12'):
            return {'number': 12, 'state': 'open', 'labels': [], 'milestone': None, 'assignees': [],
                    'issue_dependencies_summary': None, 'sub_issues_summary': None}
        raise AssertionError(f'unexpected gh call {args}')

    def iterate(self, board=None):
        w = self.worker
        with patch.object(w.project, 'items', return_value=board if board is not None else self.board):
            return w.one_iteration()

class BlockedReasonParsing(unittest.TestCase):
    def test_last_marker_line_wins(self):
        out = 'AUTOCONTROLLER_BLOCKED: first\nnoise\nAUTOCONTROLLER_BLOCKED: second reason'
        self.assertEqual(m.blocked_reason(out), 'second reason')

    def test_marker_survives_wrapper_settlement_lines_after_agent_message(self):
        # The wrapper prints [autonomy-guard] lines after the agent output; the marker still counts.
        out = 'agent text\nAUTOCONTROLLER_BLOCKED: missing token\n[autonomy-guard] CLI returned; waiting'
        self.assertEqual(m.blocked_reason(out), 'missing token')

    def test_none_without_marker(self):
        self.assertIsNone(m.blocked_reason('all good, ORACLE_REVIEW_OUTCOME: approve'))

    def test_malformed_markers_are_ignored(self):
        self.assertIsNone(m.blocked_reason('AUTOCONTROLLER_BLOCKED:\n'))
        self.assertIsNone(m.blocked_reason('AUTOCONTROLLER_BLOCKED:   '))
        self.assertIsNone(m.blocked_reason('  AUTOCONTROLLER_BLOCKED: indented is not the contract'))
        self.assertIsNone(m.blocked_reason('quote: AUTOCONTROLLER_BLOCKED: mid-line'))


class ParkingAndIndependence(BlockedTaskBase):
    def test_draft_pr_with_marker_parks_and_independent_issue_runs(self):
        w = self.worker
        self.pr = draft_pr()
        with patch.object(w, 'run_wrapper', return_value=(0, BLOCKED_OUT)) as run:
            m.json_atomic(w.cycle_state, {'kind': 'issue', 'number': 11, 'url': self.board[0]['url'],
                                          'phase': 'code', 'started': time.time()})
            w._cycle('issue', 11, self.board[0]['url'], None)
        self.assertFalse(w.cycle_state.exists())
        entry = w.retry_map()['issue:11']
        self.assertIn('blocked', entry)
        self.assertIn('parked', entry)
        self.assertAlmostEqual(entry['until'] - time.time(), m.BLOCKED_RECHECK_SECONDS, delta=60)
        run.assert_called_once()

        # Unchanged conditions: no agent for #11; an independent Issue is selected instead.
        board = [issue(11), issue(12)]
        with patch.object(w, 'run_wrapper', return_value=(0, 'AUTOCONTROLLER_SELECT_ISSUE #12')) as sel, \
             patch.object(m, 'issue_state', return_value='open'), \
             patch.object(w.project, 'set_status'):
            self.iterate(board)
        self.assertEqual(sel.call_count, 1)
        self.assertIn('Task 12', sel.call_args.args[0])
        self.assertEqual(m.json_read(w.cycle_state)['number'], 12)

    def test_parked_issue_is_excluded_from_selection(self):
        w = self.worker
        self.pr = draft_pr()
        with patch.object(w, 'run_wrapper', return_value=(0, BLOCKED_OUT)):
            m.json_atomic(w.cycle_state, {'kind': 'issue', 'number': 11, 'url': self.board[0]['url'],
                                          'phase': 'code', 'started': time.time()})
            w._cycle('issue', 11, self.board[0]['url'], None)
        with patch.object(w, 'run_wrapper') as run, patch.object(w, 'select_next_issue') as select:
            self.iterate([issue(11)])
        run.assert_not_called()
        select.assert_not_called()


class UnchangedConditions(BlockedTaskBase):
    def test_unchanged_conditions_make_no_agent_calls_over_time(self):
        w = self.worker
        self.pr = draft_pr()
        with patch.object(w, 'run_wrapper', return_value=(0, BLOCKED_OUT)):
            m.json_atomic(w.cycle_state, {'kind': 'issue', 'number': 11, 'url': self.board[0]['url'],
                                          'phase': 'code', 'started': time.time()})
            w._cycle('issue', 11, self.board[0]['url'], None)
        later = time.time()
        with patch.object(w, 'run_wrapper') as run:
            for _ in range(3):
                # Re-evaluate every interval, but the conditions are unchanged: no paid work.
                later += w.interval + 5
                with patch.object(m.time, 'time', return_value=later):
                    self.iterate([issue(11)])
        run.assert_not_called()
        self.assertIn('blocked', w.retry_map()['issue:11'])


class ChangedConditions(BlockedTaskBase):
    def park(self):
        w = self.worker
        self.pr = draft_pr()
        m.json_atomic(w.cycle_state, {'kind': 'issue', 'number': 11, 'url': self.board[0]['url'],
                                      'phase': 'code', 'started': time.time()})
        with patch.object(w, 'run_wrapper', return_value=(0, BLOCKED_OUT)):
            w._cycle('issue', 11, self.board[0]['url'], None)

    def test_changed_base_resumes_same_task_and_runs_agent_once(self):
        w = self.worker
        self.park()
        self.base['sha'] = NEW_SHA
        # Base moved: the recheck clears the wait immediately (no daily delay).
        with patch.object(m.time, 'time', return_value=time.time() + w.interval + 5):
            w.recheck_blockers()
        self.assertEqual(w.retry_map()['issue:11']['until'], 0)
        self.assertEqual(w.retry_map()['issue:11']['blocked']['reason'], 'missing deploy credential')

        # Re-entering selection: OMO picks #11 again, then the parked checkpoint is restored and one coding run starts.
        calls = []
        def fake_run(prompt, kind, number, **kw):
            calls.append((kind, number, prompt))
            return (0, 'AUTOCONTROLLER_SELECT_ISSUE #11') if kind == 'selection' else (0, 'done, PR ready')
        with patch.object(w, 'run_wrapper', side_effect=fake_run), \
             patch.object(w.project, 'set_status'), \
             patch.object(m, 'issue_state', return_value='open'):
            self.pr = draft_pr(draft=False)
            self.iterate([issue(11)])  # selection restores the parked checkpoint
            self.iterate([issue(11)])  # the restored checkpoint runs its one coding pass
        coding = [c for c in calls if c[0] == 'issue']
        self.assertEqual(len(coding), 1)
        self.assertIn('Objective blocker conditions changed', coding[0][2])
        self.assertEqual(m.json_read(w.cycle_state)['phase'], 'ci')

    def test_blocker_state_change_is_detected(self):
        w = self.worker
        self.park()
        self.blockers = [{'number': 99, 'state': 'open'}]
        with patch.object(m.time, 'time', return_value=time.time() + w.interval + 5):
            w.recheck_blockers()
        self.assertEqual(w.retry_map()['issue:11']['until'], 0)

    def test_restored_checkpoint_keeps_exact_linkage(self):
        w = self.worker
        self.park()
        self.base['sha'] = NEW_SHA
        with patch.object(m.time, 'time', return_value=time.time() + w.interval + 5):
            w.recheck_blockers()
        restored = w.restore_parked('issue', 11, self.board[0]['url'])
        self.assertEqual((restored['kind'], restored['number'], restored['url']),
                         ('issue', 11, self.board[0]['url']))
        self.assertEqual(restored['phase'], 'code')
        self.assertIn('conditions changed', restored['review_feedback'])
        # The recorded reason survives the change-driven wake and reaches the resume prompt.
        self.assertIn('missing deploy credential', restored['review_feedback'])
        self.assertNotIn('re-evaluate the recorded blocker ;', restored['review_feedback'])
        # Woken entries keep their reason but are never judged as still blocked again.
        self.assertEqual(w.retry_map()['issue:11']['until'], 0)
        self.assertEqual(w.retry_map()['issue:11']['blocked']['reason'], 'missing deploy credential')
        # Pure read: nothing is saved or dropped until the caller does it.
        self.assertIn('parked', w.retry_map()['issue:11'])
        self.assertFalse(w.cycle_state.exists())


class UnsafeCheckout(BlockedTaskBase):
    def test_dirty_checkout_retains_checkpoint_and_makes_no_calls(self):
        w = self.worker
        self.pr = draft_pr()
        m.json_atomic(w.cycle_state, {'kind': 'issue', 'number': 11, 'url': self.board[0]['url'],
                                      'phase': 'code', 'started': time.time()})
        with patch.object(w, 'checkout_neutral', return_value=False), \
             patch.object(w, 'run_wrapper', return_value=(0, BLOCKED_OUT)):
            w._cycle('issue', 11, self.board[0]['url'], None)
        self.assertEqual(m.json_read(w.cycle_state)['number'], 11)
        entry = w.retry_map()['issue:11']
        self.assertIn('blocked', entry)
        self.assertNotIn('parked', entry)

        with patch.object(w, 'run_wrapper') as run, patch.object(w, 'select_next_issue') as select:
            self.iterate([issue(11), issue(12)])
        run.assert_not_called()
        select.assert_not_called()

    def test_pending_session_retains_checkpoint(self):
        w = self.worker
        self.pr = draft_pr()
        m.json_atomic(w.cycle_state, {'kind': 'issue', 'number': 11, 'url': self.board[0]['url'],
                                      'phase': 'code', 'started': time.time()})
        m.json_atomic(w.pending, {'status': 'resuming', 'session_id': 'ses-demo'})
        with patch.object(w, 'run_wrapper', return_value=(0, BLOCKED_OUT)):
            w._cycle('issue', 11, self.board[0]['url'], None)
        self.assertEqual(m.json_read(w.cycle_state)['number'], 11)
        self.assertNotIn('parked', w.retry_map()['issue:11'])

    def test_unsafe_task_resumes_agent_after_change(self):
        w = self.worker
        self.pr = draft_pr()
        m.json_atomic(w.cycle_state, {'kind': 'issue', 'number': 11, 'url': self.board[0]['url'],
                                      'phase': 'code', 'started': time.time()})
        with patch.object(w, 'checkout_neutral', return_value=False), \
             patch.object(w, 'run_wrapper', return_value=(0, BLOCKED_OUT)):
            w._cycle('issue', 11, self.board[0]['url'], None)
        self.base['sha'] = NEW_SHA
        with patch.object(m.time, 'time', return_value=time.time() + w.interval + 5):
            w.recheck_blockers()
        with patch.object(w, 'run_wrapper', return_value=(0, 'ok')) as run:
            w._cycle('issue', 11, self.board[0]['url'], None)
        run.assert_called_once()


class RedMainRepairNeverParked(BlockedTaskBase):
    def test_repair_phase_with_marker_is_retained_not_parked(self):
        w = self.worker
        m.json_atomic(w.cycle_state, {'kind': 'issue', 'number': 11, 'url': self.board[0]['url'],
                                      'phase': 'repair', 'pr_number': 30, 'started': time.time()})
        self.pr = {'number': 30, 'state': 'merged', 'draft': False, 'merged_at': 'x',
                   'head': {'sha': SHA}, 'base': {'ref': 'main'}}
        with patch.object(w, 'run_wrapper', return_value=(0, BLOCKED_OUT)), \
             patch.object(m, 'repair_pr', return_value=None):
            w._cycle('issue', 11, self.board[0]['url'], None)
        self.assertEqual(m.json_read(w.cycle_state)['phase'], 'repair')
        self.assertNotIn('parked', w.retry_map()['issue:11'])

    def test_repairing_checkpoint_with_marker_is_retained(self):
        w = self.worker
        m.json_atomic(w.cycle_state, {'kind': 'issue', 'number': 11, 'url': self.board[0]['url'],
                                      'phase': 'code', 'repairing': True, 'pr_number': 30,
                                      'started': time.time()})
        self.pr = draft_pr(30)
        with patch.object(w, 'run_wrapper', return_value=(0, BLOCKED_OUT)):
            w._cycle('issue', 11, self.board[0]['url'], None)
        self.assertTrue(w.cycle_state.exists())
        self.assertNotIn('parked', w.retry_map()['issue:11'])


class ActionablePathUnchanged(BlockedTaskBase):
    def test_no_marker_on_draft_pr_uses_generic_retry(self):
        w = self.worker
        self.pr = draft_pr()
        m.json_atomic(w.cycle_state, {'kind': 'issue', 'number': 11, 'url': self.board[0]['url'],
                                      'phase': 'code', 'started': time.time()})
        with patch.object(w, 'run_wrapper', return_value=(0, 'done, still draft')):
            w._cycle('issue', 11, self.board[0]['url'], None)
        entry = w.retry_map()['issue:11']
        self.assertNotIn('blocked', entry)
        self.assertEqual(entry['reason'], 'PR is draft / review not complete')

    def test_marker_with_open_non_draft_pr_proceeds_to_ci(self):
        w = self.worker
        self.pr = draft_pr(draft=False)
        m.json_atomic(w.cycle_state, {'kind': 'issue', 'number': 11, 'url': self.board[0]['url'],
                                      'phase': 'code', 'started': time.time()})
        with patch.object(w, 'run_wrapper', return_value=(0, BLOCKED_OUT)), \
             patch.object(w, 'review_gate', return_value=True):
            w._cycle('issue', 11, self.board[0]['url'], None)
        self.assertEqual(m.json_read(w.cycle_state)['phase'], 'ci')
        self.assertNotIn('blocked', w.retry_map().get('issue:11', {}))


class ReleaseGateUnchanged(BlockedTaskBase):
    def test_release_approval_polls_without_ai_despite_other_blocked_entry(self):
        w = self.worker
        m.json_atomic(w.retries_file, {'issue:12': {'failures': 1, 'until': time.time() + 86400,
                                                    'reason': 'blocked: x',
                                                    'blocked': {'signature': 's', 'reason': 'x',
                                                                'checked_at': 0}}})
        m.json_atomic(w.cycle_state, {'kind': 'issue', 'number': 11, 'url': self.board[0]['url'],
                                      'phase': 'release-approval', 'release_tag': 'v2.0.0',
                                      'release_sha': SHA, 'started': time.time()})
        with patch.object(w, 'publish_release_cycle') as publish, patch.object(w, 'run_wrapper') as run:
            self.iterate([issue(11)])
        publish.assert_called_once()
        run.assert_not_called()

    def test_work_prompt_keeps_release_approval_wording(self):
        prompt = m.work_prompt('org/repo', 'issue', 11, 'https://github.com/org/repo/issues/11',
                               project_owner='org', project_number=2)
        self.assertIn('skip a requested feature release approval', prompt)


class RecheckFailureIsolated(BlockedTaskBase):
    """B1: one failing GitHub read must not stall unrelated active work."""

    def park(self):
        w = self.worker
        self.pr = draft_pr()
        m.json_atomic(w.cycle_state, {'kind': 'issue', 'number': 11, 'url': self.board[0]['url'],
                                      'phase': 'code', 'started': time.time()})
        with patch.object(w, 'run_wrapper', return_value=(0, BLOCKED_OUT)):
            w._cycle('issue', 11, self.board[0]['url'], None)

    def test_failing_github_read_keeps_wait_and_ci_task_still_runs(self):
        w = self.worker
        self.park()
        # The parked Issue's blockers endpoint now fails (for example a deleted Issue).
        def broken(repo, n):
            raise m.ControllerError('blocked_by endpoint 404')
        # An independent task in the ci phase on a non-parked Issue must still be reached.
        w.save_checkpoint({'kind': 'issue', 'number': 12, 'url': issue(12)['url'], 'phase': 'ci',
                           'pr_number': 33, 'started': time.time()})
        self.pr = None
        with patch.object(m, 'blockers_of', side_effect=broken), \
             patch.object(m.time, 'time', return_value=time.time() + w.interval + 5), \
             patch.object(w, 'related_pr', side_effect=lambda kind, n, cp: draft_pr(33, draft=False) if n == 12 else None), \
             patch.object(m, 'pr_ci_state', return_value='pending') as ci, \
             patch.object(w, 'review_gate', return_value=False), \
             patch.object(w, 'checkout_state', return_value=('main', False)):
            w.recheck_blockers()  # must not raise
            self.assertIn('blocked', w.retry_map()['issue:11'])
            self.assertNotEqual(w.retry_map()['issue:11']['until'], 0)
            w._cycle('issue', 12, issue(12)['url'], None)
        ci.assert_called_once()

    def test_non_controller_error_in_recheck_keeps_wait_and_unrelated_work_runs(self):
        # A malformed GitHub blocker list raises TypeError/KeyError, not ControllerError.
        w = self.worker
        self.park()
        w.save_checkpoint({'kind': 'issue', 'number': 12, 'url': issue(12)['url'], 'phase': 'ci',
                           'pr_number': 33, 'started': time.time()})
        self.pr = None
        with patch.object(m, 'blockers_of', return_value=[{'number': None, 'state': 'open'}, {'number': 3, 'state': 'open'}]), \
             patch.object(m.time, 'time', return_value=time.time() + w.interval + 5), \
             patch.object(w, 'related_pr', side_effect=lambda kind, n, cp: draft_pr(33, draft=False) if n == 12 else None), \
             patch.object(m, 'pr_ci_state', return_value='pending') as ci, \
             patch.object(w, 'review_gate', return_value=False), \
             patch.object(w, 'checkout_state', return_value=('main', False)), \
             patch.object(w, 'notice') as notice:
            w.recheck_blockers()  # must not raise
            entry = w.retry_map()['issue:11']
            self.assertNotEqual(entry['until'], 0)
            self.assertIn('blocked', entry)
            self.assertTrue(any(c.args[0] == 'blocked-recheck:issue:11' for c in notice.call_args_list))
            w._cycle('issue', 12, issue(12)['url'], None)
        ci.assert_called_once()

    def test_release_approval_still_reaches_publish_despite_failed_recheck(self):
        w = self.worker
        self.park()
        m.json_atomic(w.cycle_state, {'kind': 'issue', 'number': 12, 'url': issue(12)['url'],
                                      'phase': 'release-approval', 'release_tag': 'v2.0.0',
                                      'release_sha': SHA, 'started': time.time()})
        with patch.object(m, 'blockers_of', side_effect=m.ControllerError('boom')), \
             patch.object(m.time, 'time', return_value=time.time() + w.interval + 5), \
             patch.object(w, 'publish_release_cycle') as publish, patch.object(w, 'run_wrapper') as run:
            w.recheck_blockers()
            w.one_iteration()
        publish.assert_called_once()
        run.assert_not_called()


class RecordFailureNoRerun(BlockedTaskBase):
    """N1: a GitHub failure while recording the blocker must not cause an agent rerun."""

    def test_github_error_during_record_produces_no_agent_rerun(self):
        w = self.worker
        self.pr = draft_pr()
        m.json_atomic(w.cycle_state, {'kind': 'issue', 'number': 11, 'url': self.board[0]['url'],
                                      'phase': 'code', 'started': time.time()})
        with patch.object(w, 'run_wrapper', return_value=(0, BLOCKED_OUT)), \
             patch.object(m, 'blockers_of', side_effect=m.ControllerError('network down')):
            w._cycle('issue', 11, self.board[0]['url'], None)
        entry = w.retry_map()['issue:11']
        self.assertIn('blocked', entry)
        self.assertIsNone(entry['blocked']['signature'])
        self.assertGreater(entry['until'], time.time() + m.BLOCKED_RECHECK_SECONDS - 120)
        with patch.object(w, 'run_wrapper') as run:
            self.iterate([issue(11)])
        run.assert_not_called()

    def test_missing_baseline_is_stored_not_treated_as_change(self):
        w = self.worker
        self.pr = draft_pr()
        m.json_atomic(w.cycle_state, {'kind': 'issue', 'number': 11, 'url': self.board[0]['url'],
                                      'phase': 'code', 'started': time.time()})
        with patch.object(w, 'run_wrapper', return_value=(0, BLOCKED_OUT)), \
             patch.object(m, 'blockers_of', side_effect=m.ControllerError('network down')):
            w._cycle('issue', 11, self.board[0]['url'], None)
        with patch.object(m.time, 'time', return_value=time.time() + w.interval + 5):
            w.recheck_blockers()
        entry = w.retry_map()['issue:11']
        self.assertIsNotNone(entry['blocked']['signature'])
        self.assertIn('blocked', entry)
        self.assertNotEqual(entry['until'], 0)


class RestoreCrashAndMaintenance(BlockedTaskBase):
    """N2/N3/N7: crash between save and drop, stale maintenance tag, bootstrap retention."""

    def park(self):
        w = self.worker
        self.pr = draft_pr()
        m.json_atomic(w.cycle_state, {'kind': 'issue', 'number': 11, 'url': self.board[0]['url'],
                                      'phase': 'code', 'started': time.time()})
        with patch.object(w, 'run_wrapper', return_value=(0, BLOCKED_OUT)):
            w._cycle('issue', 11, self.board[0]['url'], None)

    def test_crash_after_checkpoint_save_before_drop_does_not_duplicate_work(self):
        w = self.worker
        self.park()
        self.base['sha'] = NEW_SHA
        with patch.object(m.time, 'time', return_value=time.time() + w.interval + 5):
            w.recheck_blockers()
        # Simulate the crash: the checkpoint is persisted, the drop of `parked` fails.
        with patch.object(w, 'drop_parked', side_effect=OSError('crash')):
            with self.assertRaises(OSError):
                w._cycle('issue', 11, self.board[0]['url'], None)
        self.assertEqual(m.json_read(w.cycle_state)['number'], 11)
        self.assertIn('parked', w.retry_map()['issue:11'])
        # After restart the checkpoint is the single source of truth: one coding run, no duplicate.
        with patch.object(w, 'run_wrapper', return_value=(0, 'done, PR ready')) as run:
            self.pr = draft_pr(draft=False)
            w._cycle('issue', 11, self.board[0]['url'], None)
        run.assert_called_once()

    def test_stale_maintenance_tag_is_not_resumed(self):
        w = self.worker
        m.json_atomic(w.retries_file, {'maintenance:0': {'failures': 1, 'until': 0, 'reason': 'blocked: x',
                                                          'blocked': {'signature': 's', 'reason': 'x',
                                                                      'checked_at': 0},
                                                          'parked': {'kind': 'maintenance', 'number': 0,
                                                                     'url': 'v1.0.0', 'release_tag': 'v1.0.0',
                                                                     'phase': 'code', 'started': 0}}})
        self.assertIsNone(w.restore_parked('maintenance', 0, 'v1.1.0'))
        restored = w.restore_parked('maintenance', 0, 'v1.0.0')
        self.assertEqual(restored['release_tag'], 'v1.0.0')

    def test_bootstrap_task_with_marker_is_retained_not_parked(self):
        w = self.worker
        w.bootstrap_issue = 11
        self.pr = draft_pr()
        m.json_atomic(w.cycle_state, {'kind': 'issue', 'number': 11, 'url': self.board[0]['url'],
                                      'phase': 'code', 'started': time.time()})
        with patch.object(w, 'bootstrap_is_complete', return_value=False), \
             patch.object(w, 'run_wrapper', return_value=(0, BLOCKED_OUT)):
            w._cycle('issue', 11, self.board[0]['url'], None)
        self.assertTrue(w.cycle_state.exists())
        self.assertNotIn('parked', w.retry_map()['issue:11'])

    def test_renovate_park_and_restore_through_one_iteration(self):
        w = self.worker
        pr = {'number': 40, 'html_url': 'https://github.com/org/repo/pull/40', 'state': 'open',
              'draft': True, 'merged_at': None, 'head': {'sha': SHA}, 'base': {'ref': 'main'},
              'user': {'login': 'renovate[bot]'}}
        renovate = {'number': 40, 'state': 'open', 'draft': True, 'merged_at': None,
                    'head': {'sha': SHA}, 'base': {'ref': 'main'}}
        m.json_atomic(w.cycle_state, {'kind': 'renovate', 'number': 40, 'url': pr['html_url'],
                                      'phase': 'code', 'started': time.time()})
        with patch.object(m, 'renovate_prs', return_value=[pr]), \
             patch.object(w, 'related_pr', side_effect=lambda *a: dict(renovate)), \
             patch.object(m, 'is_renovate', return_value=True), \
             patch.object(w, 'run_wrapper', return_value=(0, BLOCKED_OUT)):
            w._cycle('renovate', 40, pr['html_url'], None)
        self.assertFalse(w.cycle_state.exists())
        self.assertIn('parked', w.retry_map()['renovate:40'])
        # Changed base: the next iteration restores the parked Renovate checkpoint and runs the agent once.
        self.base['sha'] = NEW_SHA
        calls = []
        def fake_run(prompt, kind, number, **kw):
            calls.append((kind, number))
            return (0, 'done, ready')
        with patch.object(m, 'renovate_prs', return_value=[pr]), \
             patch.object(w, 'related_pr', side_effect=lambda *a: dict(renovate)), \
             patch.object(m, 'is_renovate', return_value=True), \
             patch.object(w, 'run_wrapper', side_effect=fake_run), \
             patch.object(m.time, 'time', return_value=time.time() + w.interval + 5):
            w.recheck_blockers()
            w.one_iteration()
        self.assertEqual(calls, [('renovate', 40)])


class PromptContract(unittest.TestCase):
    def test_work_prompt_carries_autonomy_and_blocker_contract(self):
        prompt = m.work_prompt('org/repo', 'issue', 11, 'https://github.com/org/repo/issues/11',
                               project_owner='org', project_number=2)
        self.assertIn('AUTOCONTROLLER_BLOCKED: <concise objective prerequisite>', prompt)
        self.assertIn('Never ask a human for clarification', prompt)
        self.assertIn('never wait for owner comments', prompt)

    def test_recovery_prompt_mentions_blocker_marker(self):
        self.assertIn('AUTOCONTROLLER_BLOCKED: <reason>', wrapper.recovery_prompt('NONCE-X'))


if __name__ == '__main__':
    unittest.main()
