"""Issue #49: skip the redundant reconciliation turn only when completion is verified.

A clean root (outcome succeeded, last assistant message finish stop, no unfinished descendant) is
settled by the wrapper with no recovery turn. The controller then releases the marker only when its
own phase evidence is complete. Every other case keeps the existing same-root reconciliation.

Simulated only: the fake OpenCode store and its message/time fields (tests/e2e_opencode.py). Live
OpenCode V2 completion semantics are not verified here (not verified live).
"""
import json
import time

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import controller_db as cdb

import e2e_world as ew
from test_e2e_active_sessions import ActiveSessionBase, WRAPPER_RC_BLOCKED, pr_action
from test_e2e_controller import R, SHA_ISSUE
import controller_github  # noqa: E402
import controller_state  # noqa: E402
import controller_gates  # noqa: E402

# The prompt prefix that names the rejection reason (asserted here and by the moved RejectionReasonTests).
REJECTED_PREFIX = 'This phase is NOT accepted yet. Unsatisfied at the last check: '

ORACLE_APPROVE = {'title': 'review', 'agent': 'oracle', 'outcome': 'succeeded', 'snapshot_tree': 'head',
                  'final_text': 'ORACLE_REVIEW_OUTCOME: approve tree={tree}'}


class SettledBase(ActiveSessionBase):
    def resumes_into_any(self) -> list[dict]:
        return [r for r in self.log_rows() if r.get('kind') == 'resume']

    def resumes_into(self, sid: str) -> list[dict]:
        return [r for r in self.log_rows() if r.get('kind') == 'resume' and r['session_id'] == sid]

    def release_direct(self) -> tuple[int, str]:
        return self.direct('--release-settled')

    def selection_then_code(self, issue: int, code_step: dict, *, resume_plans=()):
        self.world.script('alpha', [{'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue}, code_step])
        if resume_plans:
            self.world.script_resume('alpha', 'code', list(resume_plans))

    def finish_pr_code(self, issue: int, *, pr: bool = True, draft: bool = False, output: str = 'coding done',
                       descendants=(ORACLE_APPROVE,)) -> dict:
        # Without a PR there is no head for a snapshot_tree oracle to review, so no descendants are spawned.
        step = {'root_final': {'outcome': 'succeeded', 'finish': 'stop'}, 'output': output,
                'descendants': list(descendants) if pr else []}
        if pr:
            action = pr_action(issue)
            if draft:
                action = {'gh': action['gh'] + ['--draft']}
            step['actions'] = [action]
        return step


class NormalCompletionTests(SettledBase):
    def test_crash_before_ci_checkpoint_keeps_completed_phase_evidence(self):
        from unittest.mock import patch

        issue = self.add_backlog('Feature checkpoint crash window')
        self.selection_then_code(issue, self.finish_pr_code(issue), resume_plans=[{}])
        self.drive('alpha', 1)
        save = controller_state.WorkerState.save_checkpoint

        def fail_ci(worker, checkpoint):
            if checkpoint.get('phase') == 'ci':
                raise RuntimeError('simulated crash before CI checkpoint')
            save(worker, checkpoint)

        with patch.object(controller_state.WorkerState, 'save_checkpoint', fail_ci):
            with self.assertRaisesRegex(RuntimeError, 'simulated crash'):
                self.drive('alpha', 1)
        checkpoint = self.checkpoint()
        self.assertEqual(checkpoint.get('agent_completed_phase'), 'code')
        self.assertEqual(checkpoint.get('phase'), 'code')
        self.assertFalse(self.pending_marker().exists(), 'the wrapper marker was released before the crash')

        self.drive('alpha', 1)
        self.assertEqual(len(self.sessions('code')), 1, 'completion evidence avoids a second wrapper run')
        self.assertEqual(self.checkpoint().get('phase'), 'ci')

    def test_clean_code_run_skips_the_recovery_turn_and_merges_after_verified_evidence(self):
        issue = self.add_backlog('Feature S1')
        self.selection_then_code(issue, self.finish_pr_code(issue))
        self.drive('alpha', 1)  # selection
        self.drive('alpha', 1)  # coding: root_final, PR, oracle approve; settled, no resume; then the controller gate
        code = self.sessions('code')
        self.assertEqual(len(code), 1)
        self.assertEqual(self.resumes_into(code[0]['session_id']), [], 'no reconciliation turn for a clean run')
        self.assertFalse(self.pending_marker().exists(), 'the controller released the settled marker')
        self.assertEqual(self.checkpoint()['phase'], 'ci', 'evidence complete -> the controller advances to ci')
        pr = self.open_pr()
        self.gh.set_checks(R, pr['number'], SHA_ISSUE, [{'name': 'required', 'bucket': 'pass'}])
        self.drive('alpha', 2)
        self.assertEqual(self.merges()[0][-1], SHA_ISSUE)

    def test_clean_selection_skips_the_recovery_turn_and_moves_the_issue_to_in_progress(self):
        issue = self.add_backlog('Feature S2')
        self.world.script('alpha', [{'root_final': {'outcome': 'succeeded', 'finish': 'stop'},
                                     'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue}])
        self.drive('alpha', 1)
        selection = self.sessions('selection')
        self.assertEqual(len(selection), 1)
        self.assertEqual(self.resumes_into(selection[0]['session_id']), [], 'no reconciliation for a clean selection')
        self.assertEqual(self.gh.project_status('example-owner/1', issue), 'In Progress')
        self.assertFalse(self.pending_marker().exists(), 'a verified selection releases its marker')


class ReconciliationFallbackTests(SettledBase):
    def test_pending_descendant_after_the_cli_returned_reconciles_once_in_the_same_root(self):
        issue = self.add_backlog('Feature R1')
        self.world.script('alpha', [
            {'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue},
            {'root_final': {'outcome': 'succeeded', 'finish': 'stop'}, 'output': 'coding handed off',
             'actions': [pr_action(issue)],
             'descendants': [ORACLE_APPROVE, {'title': 'late', 'active_polls': 2}]},
        ])
        self.world.script_resume('alpha', 'code', [{}])
        self.drive('alpha', 1)
        self.drive('alpha', 1)
        code = self.sessions('code')
        root = code[0]['session_id']
        self.assertEqual(len(self.resumes_into(root)), 1, 'exactly one reconciliation turn')
        self.assertEqual(len(self.roots('alpha issue #')), 1, 'no second root session')
        self.assertFalse(self.pending_marker().exists(), 'the reconciled cycle completed and removed its marker')

    def test_descendant_idle_after_the_root_final_message_reconciles_in_the_same_root(self):
        issue = self.add_backlog('Feature R2')
        self.world.script('alpha', [
            {'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue},
            self.finish_pr_code(issue, descendants=[dict(ORACLE_APPROVE, idle_after_root=True)]),
        ])
        self.world.script_resume('alpha', 'code', [{}])
        self.drive('alpha', 2)
        root = self.sessions('code')[0]['session_id']
        self.assertEqual(len(self.resumes_into(root)), 1, 'a late descendant forces one reconciliation turn')
        self.assertEqual(len(self.roots('alpha issue #')), 1)

    def test_failed_root_outcome_reconciles_in_the_same_root(self):
        issue = self.add_backlog('Feature R3')
        step = self.finish_pr_code(issue)
        step['root_final'] = {'outcome': 'failed', 'finish': 'stop'}
        self.selection_then_code(issue, step, resume_plans=[{}])
        self.drive('alpha', 2)
        root = self.sessions('code')[0]['session_id']
        self.assertEqual(len(self.resumes_into(root)), 1)

    def test_non_stop_finish_reconciles_in_the_same_root(self):
        issue = self.add_backlog('Feature R4')
        step = self.finish_pr_code(issue)
        step['root_final'] = {'outcome': 'succeeded', 'finish': 'length'}
        self.selection_then_code(issue, step, resume_plans=[{}])
        self.drive('alpha', 2)
        root = self.sessions('code')[0]['session_id']
        self.assertEqual(len(self.resumes_into(root)), 1)

    def test_incomplete_evidence_retry_clears_completion_marker_before_reconciliation(self):
        from unittest.mock import patch

        issue = self.add_backlog('Feature retry incomplete evidence')
        self.selection_then_code(issue, self.finish_pr_code(issue, pr=False), resume_plans=[{}])
        self.drive('alpha', 1)  # selection
        throttle = ew.ctl.GitHubRateLimited('core', time.time() + 60, 'primary')
        related_pr = controller_gates.Gates.related_pr
        calls = 0

        def throttle_after_wrapper(worker, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise throttle
            return related_pr(worker, *args, **kwargs)

        with patch.object(controller_gates.Gates, 'related_pr', throttle_after_wrapper):
            with self.assertRaises(ew.ctl.GitHubRateLimited):
                self.drive('alpha', 1)  # pre-wrapper lookup succeeds; settled evidence lookup throttles
        self.assertEqual(calls, 2)
        self.assertEqual(self.checkpoint().get('agent_completed_phase'), 'code')
        self.drive('alpha', 1)  # incomplete evidence clears marker, normal retry is scheduled
        self.assertNotIn('agent_completed_phase', self.checkpoint())
        self.drive('alpha', 1)  # same-root reconciliation, not evidence-only retry forever
        code = self.sessions('code')
        self.assertEqual(len(code), 1)
        self.assertEqual(len(self.resumes_into(code[0]['session_id'])), 1)

    def test_code_run_without_pr_keeps_the_marker_and_resumes_the_same_root_once(self):
        issue = self.add_backlog('Feature R5')
        self.selection_then_code(issue, self.finish_pr_code(issue, pr=False), resume_plans=[{}])
        # selection; coding (settled, evidence incomplete, marker kept); next pass reconciles the same root.
        self.drive('alpha', 3)
        code = self.sessions('code')
        self.assertEqual(len(code), 1, 'no new code session')
        self.assertEqual(len(self.resumes_into(code[0]['session_id'])), 1, 'one reconciliation into the same root')

    def test_draft_pr_without_an_oracle_approve_is_not_released(self):
        issue = self.add_backlog('Feature R6')
        step = self.finish_pr_code(issue, draft=True, descendants=[])
        self.selection_then_code(issue, step, resume_plans=[{}])
        self.drive('alpha', 3)  # selection; coding (settled, evidence incomplete); same-root reconciliation
        code = self.sessions('code')
        self.assertEqual(len(code), 1, 'no new code session')
        self.assertEqual(len(self.resumes_into(code[0]['session_id'])), 1, 'one reconciliation into the same root')

    def test_selection_root_final_without_a_decision_reconciles_without_a_second_selection(self):
        self.add_backlog('Feature R7')
        self.world.script('alpha', [{'root_final': {'outcome': 'succeeded', 'finish': 'stop'},
                                     'output': 'triage notes, no decision marker'}])
        self.world.script_resume('alpha', 'selection', [{}])
        self.drive('alpha', 2)
        selection = self.sessions('selection')
        self.assertEqual(len(selection), 1, 'no second selection session')
        self.assertEqual(len(self.resumes_into(selection[0]['session_id'])), 1)


class ApiFailureTests(SettledBase):
    def test_api_fault_during_the_completion_probe_keeps_the_marker_then_reconciles_once(self):
        # A clean coding run whose completion probe hits a message-API outage: exit 78, marker kept.
        self.world.script('alpha', [{'root_final': {'outcome': 'succeeded', 'finish': 'stop'}, 'output': 'done'}])
        self.world.set_fault(path_contains='/message', fail=-1)
        try:
            rc, out = self.direct('run', '--auto', '--title', 'x', 'PROMPT')
        finally:
            self.world.set_fault()
        self.assertEqual(rc, WRAPPER_RC_BLOCKED, out)
        marker = self.marker_doc()
        self.assertEqual(marker['status'], 'running', 'a failed probe never writes the settled status')
        root = marker['session_id']

        # API back: the same root is reconciled once and the marker removed.
        self.world.script_resume('alpha', 'code', [{}])
        rc, out = self.direct('run', '--auto', '--title', 'x', 'PROMPT')
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.pending_marker().exists())
        self.assertEqual(len(self.resumes_into(root)), 1)


class CrashRestartTests(SettledBase):
    def test_settled_marker_left_behind_reconciles_the_same_root_once_on_the_next_run(self):
        self.seed_marker('ses_crash_root', status='settled')
        marker = self.marker_doc()
        marker['settled_message'] = 'msg_final_ses_crash_root'
        self.pending_marker().write_text(json.dumps(marker), encoding='utf-8')
        self.seed_root('ses_crash_root', active_polls=0)
        self.world.opencode_store(lambda doc: doc['sessions']['ses_crash_root'].update(
            {'outcome': 'succeeded', 'time': {'created': 1, 'busy': 1, 'idle': 2}}))
        self.world.script_resume('alpha', 'code', [{}])
        rc, out = self.direct('run', '--auto', '--title', 'x', 'PROMPT')
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.resumes_into('ses_crash_root')), 1, 'the same root is reconciled once')
        self.assertFalse(self.pending_marker().exists())


class ReleaseRefusalTests(SettledBase):
    def seed_settled(self, *, status: str = 'settled', message: str = 'msg_final_ses_rel') -> None:
        self.seed_marker('ses_rel', status=status)
        marker = self.marker_doc()
        marker['settled_message'] = message
        self.pending_marker().write_text(json.dumps(marker), encoding='utf-8')
        self.seed_root('ses_rel', active_polls=0)
        self.world.opencode_store(lambda doc: doc['sessions']['ses_rel'].update(
            {'outcome': 'succeeded', 'time': {'created': 1, 'busy': 1, 'idle': 2}}))
        self.world.opencode_store(lambda doc: doc.setdefault('messages', {}).__setitem__('ses_rel', [
            {'id': 'msg_final_ses_rel', 'type': 'assistant', 'finish': 'stop', 'time': {'completed': 1.5}, 'content': []}]))

    def test_wrong_status_is_refused_and_the_marker_is_kept(self):
        self.seed_settled(status='running')
        rc, out = self.release_direct()
        self.assertEqual(rc, 2, out)
        self.assertTrue(self.pending_marker().exists())

    def test_root_changed_after_settle_is_refused_and_the_marker_is_kept(self):
        self.seed_settled(message='msg_old_final')
        rc, out = self.release_direct()
        self.assertEqual(rc, 2, out)
        self.assertIn('changed since settle', out)
        self.assertTrue(self.pending_marker().exists())

    def test_active_session_is_refused_and_the_marker_is_kept(self):
        self.seed_settled()
        self.world.set_active_polls('ses_rel', -1)
        rc, out = self.release_direct()
        self.assertEqual(rc, 2, out)
        self.assertTrue(self.pending_marker().exists())

    def test_matching_settled_root_is_released(self):
        self.seed_settled()
        rc, out = self.release_direct()
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.pending_marker().exists())


class UnpushedWorkTests(SettledBase):
    """B1: a local commit ahead of the approved, pushed head must never be released by the fast path."""

    def test_local_commit_after_the_approved_head_is_not_released_and_reconciles_once(self):
        issue = self.add_backlog('Feature U1')
        step = self.finish_pr_code(issue)
        step['local_commit'] = 'agent committed after the approved head, not pushed'
        self.selection_then_code(issue, step, resume_plans=[{}])
        self.drive('alpha', 2)  # selection; coding (settled, evidence incomplete: unpushed commit) keeps the marker
        self.assertTrue(self.pending_marker().exists(), 'the settled marker is kept')
        self.assertEqual(self.marker_doc()['status'], 'settled')
        code = self.sessions('code')
        self.assertEqual(len(code), 1, 'no second code session')
        self.drive('alpha', 1)  # next pass: exactly one reconciliation into the same root
        self.assertEqual(len(self.resumes_into(code[0]['session_id'])), 1)
        self.assertEqual(len(self.sessions('code')), 1)


class RepairFastPathTests(SettledBase):
    """B2: the repair phase's fast path (gate at the repair call site)."""

    def seed_repair_checkpoint(self, original_pr: int) -> None:
        self.world.worker('alpha').state.save_checkpoint({
            'kind': 'issue', 'number': 1, 'url': 'https://github.com/example-owner/alpha/issues/1',
            'phase': 'repair', 'pr_number': original_pr, 'repairing': True,
            'review_feedback': 'Fix failing main CI', 'retry_same_task': True})

    def test_approved_repair_pr_is_released_without_a_reconciliation_turn(self):
        original = self.gh.add_pr(R, title='Bump dep', body='', head_sha=SHA_ISSUE, head_ref='renovate/dep',
                                  user={'login': 'renovate[bot]', 'type': 'Bot', 'id': 1}, draft=False)
        # A repair runs after the original PR merged red main, so the repair PR is the single open head.
        self.gh.set_pr_merged(R, original)
        self.seed_repair_checkpoint(original)
        repair_sha = 'a3' * 20
        self.world.script('alpha', [{
            'actions': [{'gh': ['gh', 'pr', 'create', '--repo', R, '--title', 'Repair main',
                                 '--body', f'Autocontroller-Repair-For: #{original}\nfix main',
                                 '--head-sha', repair_sha]}],
            'root_final': {'outcome': 'succeeded', 'finish': 'stop'},
            'descendants': [ORACLE_APPROVE],
            'output': 'repair opened'}])
        self.drive('alpha', 1)
        repair_pr = next(p for p in self.gh.read()['repos'][R]['prs'].values() if p['head']['sha'] == repair_sha)
        self.assertEqual(self.resumes_into_any(), [], 'no reconciliation turn for an approved repair')
        self.assertFalse(self.pending_marker().exists(), 'the settled marker is released')
        cp = self.checkpoint()
        self.assertEqual((cp['phase'], cp['pr_number'], cp['repairing']), ('ci', repair_pr['number'], True))

    def test_rejected_repair_names_the_reason_and_advances_without_it(self):
        original = self.gh.add_pr(R, title='Bump dep', body='', head_sha=SHA_ISSUE, head_ref='renovate/dep',
                                  user={'login': 'renovate[bot]', 'type': 'Bot', 'id': 1}, draft=False)
        self.gh.set_pr_merged(R, original)
        self.seed_repair_checkpoint(original)
        self.world.script('alpha', [{
            'actions': [{'gh': ['gh', 'pr', 'create', '--repo', R, '--title', 'Repair main',
                                '--body', f'Autocontroller-Repair-For: #{original}', '--head-sha', 'a5' * 20]}],
            'git': [['checkout', '-q', '--detach']],
            'root_final': {'outcome': 'succeeded', 'finish': 'stop'},
            'descendants': [ORACLE_APPROVE], 'output': 'repair opened'}])
        self.world.script_resume('alpha', 'repair', [{'git': [['switch', '-q', 'main']]}])
        self.drive('alpha', 2)
        prompts = [r['prompt'] for r in self.resumes_into_any()]
        self.assertEqual(len(prompts), 1)
        self.assertIn(REJECTED_PREFIX + 'HEAD is detached', prompts[0])
        cp = self.checkpoint()
        self.assertEqual((cp['phase'], cp['repairing']), ('ci', True))
        self.assertNotIn('review_feedback', cp, 'a resolved rejection is not kept')

    def test_throttled_repair_evidence_resumes_without_a_second_wrapper(self):
        from unittest.mock import patch

        original = self.gh.add_pr(R, title='Bump dep', body='', head_sha=SHA_ISSUE, head_ref='renovate/dep',
                                  user={'login': 'renovate[bot]', 'type': 'Bot', 'id': 1}, draft=False)
        self.gh.set_pr_merged(R, original)
        self.seed_repair_checkpoint(original)
        repair_sha = 'a4' * 20
        self.world.script('alpha', [{'actions': [{'gh': ['gh', 'pr', 'create', '--repo', R, '--title', 'Repair main',
                                                       '--body', f'Autocontroller-Repair-For: #{original}',
                                                       '--head-sha', repair_sha]}],
                                    'root_final': {'outcome': 'succeeded', 'finish': 'stop'},
                                    'descendants': [ORACLE_APPROVE], 'output': 'repair opened'}])
        throttle = ew.ctl.GitHubRateLimited('core', time.time() + 60, 'primary')
        with patch.object(controller_github, 'repair_pr', side_effect=throttle):
            with self.assertRaises(ew.ctl.GitHubRateLimited):
                self.drive('alpha', 1)
        cp = self.checkpoint()
        self.assertEqual(cp.get('agent_completed_phase'), 'repair')
        self.assertNotIn('agent_completed_tail', cp, 'arbitrary wrapper output is not persisted')
        sessions = len(self.sessions())
        self.drive('alpha', 1)
        self.assertEqual(len(self.sessions()), sessions, 'repair evidence retry does not relaunch the wrapper')
        self.assertFalse(self.pending_marker().exists(), 'settled repair marker is released after evidence')
        self.assertEqual(self.checkpoint()['phase'], 'ci')


    def test_repair_with_an_obstacle_and_no_repair_pr_keeps_the_checkpoint_and_retries(self):
        original = self.gh.add_pr(R, title='Bump dep', body='', head_sha=SHA_ISSUE, head_ref='renovate/dep',
                                  user={'login': 'renovate[bot]', 'type': 'Bot', 'id': 1}, draft=False)
        self.seed_repair_checkpoint(original)
        self.world.script('alpha', [{
            'root_final': {'outcome': 'succeeded', 'finish': 'stop'},
            'output': 'AUTOCONTROLLER_BLOCKED: repair needs a deploy credential'}])
        self.world.script_resume('alpha', 'repair', [{}])
        self.drive('alpha', 2)  # repair with an obstacle (evidence incomplete); same-root reconciliation
        cp = self.checkpoint()
        self.assertIsNotNone(cp, 'the repair checkpoint is kept (main is still red)')
        self.assertTrue(cp.get('repairing'), 'the checkpoint is still the repair')
        self.assertEqual(cp['pr_number'], original)
        self.assertNotIn('agent_blocked_reason', cp)
        self.assertNotIn('settled_blocker', cp)
        entry = cdb.read_retries(self.world.worker('alpha'))['issue:1']
        self.assertNotIn('parked', entry)
        self.assertNotIn('blocked', entry)
        self.assertGreater(entry['until'], time.time(), 'the generic repair retry backoff applies')


class SelectionChangesTests(SettledBase):
    """B2: a selection that moves HEAD or dirties the checkout must not release the marker."""

    def test_selection_that_commits_keeps_the_marker_and_reconciles_the_same_root_once(self):
        issue = self.add_backlog('Feature SC1')
        self.world.script('alpha', [{'root_final': {'outcome': 'succeeded', 'finish': 'stop'},
                                     'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue,
                                     'local_commit': 'selection committed something'}])
        self.world.script_resume('alpha', 'selection', [{}])
        self.drive('alpha', 2)
        selection = self.sessions('selection')
        self.assertEqual(len(selection), 1, 'no second selection session')
        self.assertEqual(len(self.resumes_into(selection[0]['session_id'])), 1, 'one reconciliation, same root')

    def test_selection_that_dirties_the_checkout_keeps_the_marker_and_reconciles_once(self):
        issue = self.add_backlog('Feature SC2')
        self.world.script('alpha', [{'root_final': {'outcome': 'succeeded', 'finish': 'stop'},
                                     'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue,
                                     'dirty_file': 'stray.txt'}])
        self.world.script_resume('alpha', 'selection', [{'root_final': {'outcome': 'succeeded', 'finish': 'stop'},
                                                         'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue}])
        self.drive('alpha', 1)  # selection: evidence is incomplete on a dirty checkout, so the settled marker is kept
        self.assertEqual(self.marker_doc()['status'], 'settled', 'the settled marker is kept')
        self.assertEqual(len(self.sessions('selection')), 1, 'no second selection session')
        self.assertEqual(len(self.resumes_into_any()), 0, 'no recovery turn in the pass that made the change')
        self.drive('alpha', 1)  # next pass: one recovery turn on the same root applies the decision and releases the marker
        self.assertEqual(len(self.resumes_into_any()), 1, 'one recovery turn, on the same root')
        self.assertFalse(self.pending_marker().exists(), 'the marker is released once the decision applies')
        self.assertEqual(len(self.sessions('selection')), 1, 'no second selection session')
        self.assertEqual(self.gh.project_status('example-owner/1', issue), 'In Progress')


class SelectionDecisionLogTests(SettledBase):
    """Issue #334: the wrapper's live checkpoint line must not split the selector's decision line in the shared log."""

    def test_decision_split_by_the_live_checkpoint_line_still_applies_once(self):
        issue = self.add_backlog('Feature DS1')
        # First run of the selection: the child writes straight to the shared log, so the wrapper's live checkpoint
        # line can land between the decision text and its newline (opencode-project-safe.py, the polling loop).
        self.world.script('alpha', [{'root_final': {'outcome': 'succeeded', 'finish': 'stop'},
                                     'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue,
                                     'decision_split': True}])
        # Every live root lookup fails until the child has written its decision text (the child clears this gate).
        self.world.set_fault(path_contains='parentID=null', fail=-1)
        self.drive('alpha', 1)
        self.world.set_fault()
        # The child's own wait is bounded and its failure goes to the run log, not this test. Name that cause here, so
        # a missing wait() entry is not reported only as a decision that did not apply.
        self.assertTrue((self.world.e2e / 'child-wait-entered').exists(),
                        'the wrapper never entered wait() on the decision child (the child wait timed out)')
        self.assertNotIn('selection:0', self.world.worker('alpha').state.retry_map(),
                         'the split decision line must not be read as a missing decision')
        self.assertEqual(self.gh.project_status('example-owner/1', issue), 'In Progress')
        self.assertEqual(len(self.sessions('selection')), 1)

    def test_decision_with_no_trailing_newline_before_the_wrapper_status_line_still_applies(self):
        issue = self.add_backlog('Feature DS2')
        # The child's last output ends without a newline; the wrapper's post-exit status line must not glue onto it.
        self.world.script('alpha', [{'root_final': {'outcome': 'succeeded', 'finish': 'stop'},
                                     'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue,
                                     'decision_unterminated': True}])
        # Every live root lookup fails until the child exits, so the root is checkpointed only on the post-exit path
        # (opencode-project-safe.py, after process.wait()). That path's status line must not glue onto the unterminated
        # decision line. Deterministic: the fault is cleared by the wrapper when wait() returns (until_child_exit).
        self.world.set_fault(path_contains='parentID=null', fail=-1, until_child_exit=True)
        self.drive('alpha', 1)
        self.world.set_fault()
        self.assertNotIn('selection:0', self.world.worker('alpha').state.retry_map(),
                         'an unterminated decision line must not be read as a missing decision')
        self.assertEqual(self.gh.project_status('example-owner/1', issue), 'In Progress')


class DirtyCheckoutTests(SettledBase):
    def test_dirty_checkout_with_complete_evidence_is_not_released(self):
        issue = self.add_backlog('Feature DC1')
        step = self.finish_pr_code(issue)
        step['dirty_file'] = 'stray.txt'
        self.selection_then_code(issue, step, resume_plans=[{}])
        self.drive('alpha', 3)  # selection; coding (settled, dirty checkout); same-root reconciliation
        code = self.sessions('code')
        self.assertEqual(len(code), 1)
        self.assertEqual(len(self.resumes_into(code[0]['session_id'])), 1)


class ReleaseDetachedTests(SettledBase):
    def test_release_on_a_detached_checkout_is_refused_and_the_marker_is_kept(self):
        self.seed_marker('ses_det', status='settled')
        marker = self.marker_doc()
        marker['settled_message'] = 'msg_final_ses_det'
        self.pending_marker().write_text(json.dumps(marker), encoding='utf-8')
        self.seed_root('ses_det', active_polls=0)
        self.world.opencode_store(lambda doc: doc['sessions']['ses_det'].update(
            {'outcome': 'succeeded', 'time': {'created': 1, 'busy': 1, 'idle': 2}}))
        self.world.opencode_store(lambda doc: doc.setdefault('messages', {}).__setitem__('ses_det', [
            {'id': 'msg_final_ses_det', 'type': 'assistant', 'finish': 'stop', 'time': {'completed': 1.5}, 'content': []}]))
        checkout = self.world.checkout('alpha')
        import subprocess
        subprocess.run(['git', '-C', str(checkout), 'checkout', '-q', '--detach'], check=True, timeout=60)
        rc, out = self.release_direct()
        self.assertEqual(rc, 2, out)
        self.assertTrue(self.pending_marker().exists(), 'the settled marker is kept')


class EvidenceFaultTests(SettledBase):
    """A failure raised inside the evidence check keeps the marker and starts no session.

    Both run a real settled coding pass through `drive` -> `_cycle` -> `code_evidence_complete` ->
    `review_evidence`. The fault is injected at that evidence seam (the GitHub commit read, or the
    `--oracle-reviews` subprocess), not at the fake HTTP layer: the fake GitHub has only a global outage
    switch, and a path-scoped OpenCode fault hits the wrapper's own early reads first.
    """

    def _evidence_fault_pass(self, *, patch_target):
        """A selection, then one coding pass whose evidence check raises through the real `_cycle`.

        Returns (raised, marker_status, checkpoint_before, checkpoint_after, new_sessions, new_resumes).
        The coding pass itself is the settled pass: the wrapper verifies normal completion and defers the
        release to the controller, so the fault lands in `review_evidence` on that same pass.
        """
        issue = self.add_backlog('Feature EF')
        self.selection_then_code(issue, self.finish_pr_code(issue, descendants=[]), resume_plans=[{}])
        self.drive('alpha', 1)  # selection
        before = self.checkpoint()
        sessions_before = len(self.sessions())
        resumes_before = len([r for r in self.log_rows() if r.get('kind') == 'resume'])
        rows_before = len(self.log_rows())
        raised = None
        with patch_target():
            try:
                self.drive('alpha', 1)  # coding pass: settled, evidence check raises
            except ew.ctl.ControllerError as exc:
                raised = exc
        self.assertIsNotNone(raised, 'the evidence-check failure surfaces out of the pass')
        new_rows = self.log_rows()[rows_before:]
        return {
            'marker': self.marker_doc().get('status') if self.pending_marker().exists() else None,
            'cp_before': before, 'cp_after': self.checkpoint(),
            'new_sessions': len(self.sessions()) - sessions_before,
            'new_resumes': len([r for r in new_rows if r.get('kind') == 'resume']),
            'resumes_total_before': resumes_before,
        }

    def test_github_evidence_read_raising_keeps_the_settled_marker_and_no_resume(self):
        # End to end: the real pass runs `_cycle` -> `code_evidence_complete` -> `review_evidence`, which raises.
        # The GitHub read in `review_evidence` is the fault seam (the fake GitHub's global outage would fail the
        # top-of-cycle reads first, so it is not used here).
        from unittest.mock import patch

        def fault():
            return patch.object(controller_gates.Gates, 'review_evidence',
                                side_effect=ew.ctl.ControllerError('GitHub commit read failed'))
        r = self._evidence_fault_pass(patch_target=fault)
        self.assertEqual(r['marker'], 'settled', 'the settled marker is kept')
        self.assertEqual(r['cp_after'].get('agent_completed_phase'), 'code', 'completed wrapper phase is retained')
        # revision is DB bookkeeping: the completed-phase write it records is asserted above.
        self.assertEqual({k: v for k, v in r['cp_after'].items() if k not in ('agent_completed_phase', 'revision')},
                         {k: v for k, v in r['cp_before'].items() if k != 'revision'})
        self.assertEqual(r['new_resumes'], 0, 'no resume or reconciliation turn started in that pass')
        self.assertEqual(r['new_sessions'], 1, 'only the scripted coding session ran; no extra session')

    def test_throttled_evidence_read_resumes_without_relaunching_completed_wrapper(self):
        from unittest.mock import patch

        issue = self.add_backlog('Feature EF retry')
        self.selection_then_code(issue, self.finish_pr_code(issue), resume_plans=[{}])
        self.drive('alpha', 1)
        sessions_before = len(self.sessions())
        resumes_before = len([r for r in self.log_rows() if r.get('kind') == 'resume'])
        throttle = ew.ctl.GitHubRateLimited('core', time.time() + 60, 'primary')
        with patch.object(controller_gates.Gates, 'review_evidence', side_effect=throttle):
            with self.assertRaises(ew.ctl.GitHubRateLimited):
                self.drive('alpha', 1)
        self.assertEqual(len(self.sessions()), sessions_before + 1, 'one wrapper run completed')
        checkpoint = self.checkpoint()
        self.assertEqual(checkpoint.get('agent_completed_phase'), 'code')
        self.assertEqual(self.marker_doc().get('status'), 'settled')
        self.pending_marker().unlink()  # crash window after release, before checkpoint flush

        self.drive('alpha', 1)
        self.assertEqual(len(self.sessions()), sessions_before + 1, 'resumption must not start another wrapper')
        self.assertEqual(len([r for r in self.log_rows() if r.get('kind') == 'resume']),
                         resumes_before, 'no paid recovery turn is needed')
        self.assertEqual(self.checkpoint()['phase'], 'ci', 'evidence reconciles on resumption')
        self.assertFalse(self.pending_marker().exists(), 'the reconciled settled marker is released')

    def test_oracle_review_listing_failure_keeps_the_settled_marker_and_no_resume(self):
        # End to end: the `--oracle-reviews` subprocess fails (the OpenCode listing seam), with the real `_cycle`
        # and the real `review_evidence` raising on the non-zero exit.
        from unittest.mock import patch
        import subprocess as real_subprocess

        real_run = real_subprocess.run

        def fake_run(argv, *args, **kwargs):
            if isinstance(argv, (list, tuple)) and '--oracle-reviews' in argv:
                return real_subprocess.CompletedProcess(argv, 1, stdout='', stderr='OpenCode review listing down')
            return real_run(argv, *args, **kwargs)

        def fault():
            return patch.object(ew.ctl.subprocess, 'run', side_effect=fake_run)
        r = self._evidence_fault_pass(patch_target=fault)
        self.assertEqual(r['marker'], 'settled', 'the settled marker is kept')
        self.assertEqual(r['cp_after'].get('agent_completed_phase'), 'code', 'completed wrapper phase is retained')
        # revision is DB bookkeeping: the completed-phase write it records is asserted above.
        self.assertEqual({k: v for k, v in r['cp_after'].items() if k not in ('agent_completed_phase', 'revision')},
                         {k: v for k, v in r['cp_before'].items() if k != 'revision'})
        self.assertEqual(r['new_resumes'], 0, 'no resume or reconciliation turn started in that pass')
        self.assertEqual(r['new_sessions'], 1, 'only the scripted coding session ran; no extra session')


class MemoryGrantCleanupTests(SettledBase):
    def test_memory_grant_is_removed_after_a_verified_release(self):
        issue = self.add_backlog('Feature M1')
        self.selection_then_code(issue, self.finish_pr_code(issue))
        self.drive('alpha', 1)  # selection
        cdb.seed_memory_grant(self.world.state, 'alpha', {'token': 'tok-settled', 'repo': R, 'kind': 'issue',
                                                          'number': issue, 'used': 0, 'queries': [], 'returned': [],
                                                          'records': 0, 'feedback': 0})  # the grant of the coding session
        self.drive('alpha', 1)  # coding settles, the controller releases the marker and the grant
        self.assertFalse(self.pending_marker().exists())
        self.assertIsNone(cdb.read_memory_grant(self.world.state, 'alpha'),
                          'the memory grant is removed with the released marker')


class AgentObstacleRetryE2ETests(SettledBase):
    """Issue #92 S1: an agent-reported obstacle is never terminal or suspended.

    A draft PR (or no PR) with an AUTOCONTROLLER_BLOCKED line keeps the checkpoint and takes the generic retry
    backoff; once due, the same task runs again. Fails without the change, where the obstacle parked the task.
    """

    def test_draft_pr_with_an_obstacle_keeps_the_task_and_reruns_it_when_due(self):
        issue = self.add_backlog('Feature obstacle draft')
        obstacle = 'coding partly done\nAUTOCONTROLLER_BLOCKED: missing deploy credential'
        self.selection_then_code(issue, self.finish_pr_code(issue, draft=True, descendants=[], output=obstacle),
                                 resume_plans=[{}])
        self.drive('alpha', 3)  # selection; coding (draft, evidence incomplete); same-root reconciliation
        code = self.sessions('code')
        self.assertEqual(len(code), 1, 'one coding session')
        cp = self.checkpoint()
        self.assertIsNotNone(cp, 'the checkpoint is kept')
        self.assertEqual(cp['phase'], 'code', 'not advanced, parked or completed')
        self.assertIn('alternative authorized approach', cp.get('review_feedback', ''))
        entry = cdb.read_retries(self.world.worker('alpha'))[f'issue:{issue}']
        self.assertGreater(entry['until'], time.time(), 'the generic backoff applies')
        self.assertNotIn('parked', entry)
        self.assertNotIn('blocked', entry)
        self.drive('alpha', 1)
        self.assertEqual(len(self.sessions('code')), 1, 'the backoff prevents an immediate rerun')
        worker = self.world.worker('alpha')
        for key, entry in cdb.read_retries(worker).items():
            cdb.seed_retry(worker, key, {**entry, 'until': 0})
        self.world.script('alpha', [{'root_final': {'outcome': 'succeeded', 'finish': 'stop'},
                                     'output': 'continued the same task'}])
        self.drive('alpha', 1)
        self.assertEqual(len(self.sessions('code')), 2, 'the same task runs the agent again once due')
        self.assertIsNotNone(self.checkpoint(), 'still the same unfinished task')

    def test_no_pr_with_an_obstacle_is_a_normal_backoff_and_the_same_issue_runs_again(self):
        issue = self.add_backlog('Feature obstacle no PR')
        obstacle = 'AUTOCONTROLLER_BLOCKED: waiting for external credentials'
        self.selection_then_code(issue, self.finish_pr_code(issue, pr=False, output=obstacle), resume_plans=[{}])
        self.drive('alpha', 3)  # selection; coding (no PR, evidence incomplete); same-root reconciliation
        self.assertEqual(len(self.sessions('code')), 1, 'the obstacle never starts a second code session')
        retries = cdb.read_retries(self.world.worker('alpha'))
        entry = retries[f'issue:{issue}']
        # Not suspended: no parked or blocked record, only a normal generic backoff.
        self.assertNotIn('parked', entry)
        self.assertNotIn('blocked', entry)
        self.assertGreater(entry['until'], time.time(), 'the generic backoff applies')
        # Not completed: the Issue stays open and its Project item is not Done.
        self.assertEqual(self.gh.issue(R, issue)['state'], 'open')
        self.assertNotEqual(self.gh.project_status('example-owner/1', issue), 'Done')
        # The backoff expires: the same Issue is eligible again and gets another agent run.
        for value in retries.values():
            value['until'] = 0
        for key, entry in retries.items():
            cdb.seed_retry(self.world.worker('alpha'), key, entry)
        self.world.script('alpha', [{'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue},
                                    {'root_final': {'outcome': 'succeeded', 'finish': 'stop'},
                                     'output': 'continued the same task'}])
        self.drive('alpha', 2)
        self.assertGreaterEqual(len(self.sessions('code')), 2, 'the same Issue runs the agent again')
        self.assertEqual(self.gh.issue(R, issue)['state'], 'open', 'still not closed by the obstacle')
        self.assertNotEqual(self.gh.project_status('example-owner/1', issue), 'Done')


class SelectionRecoveryTurn(SettledBase):
    """Issue #150: a selection whose root needs a recovery turn (a late subagent). The blocker line is read from the
    settled final message of that turn, and a recovery turn that gives no valid decision is backed off, not repeated.
    """
    FINAL = {'outcome': 'succeeded', 'finish': 'stop'}

    def blocked_line(self, issue: int) -> str:
        return f'AUTOCONTROLLER_ISSUE_BLOCKED #{issue} blocker=Spec conflicts with the schema needed=Pick the schema'

    def late_selection(self, output: str, *later_steps: dict, recovery: dict | None = None):
        """The first selector run ends with a late subagent; its recovery turn settles with `output` as the final message.

        `recovery` overrides the recovery turn's plan (for example its finish reason or its final message).
        """
        self.world.script('alpha', [{'root_final': self.FINAL, 'output': output,
                                     'descendants': [{'title': 'late', 'active_polls': 2, 'outcome': 'succeeded'}]}, *later_steps])
        self.world.script_resume('alpha', 'selection', [{'root_final': self.FINAL, 'output': output, **(recovery or {})}])

    def comments_on(self, issue: int) -> list:
        return self.gh.read()['repos'][R]['comments'].get(str(issue), [])

    def test_recovery_turn_blocker_is_posted_once_for_no_action(self):
        blocked = self.add_backlog('Blocked')
        self.late_selection(self.blocked_line(blocked) + '\nAUTOCONTROLLER_NO_ACTION')
        self.drive('alpha', 2)
        self.assertEqual(len(self.sessions('selection')), 1, 'one paid selection')
        self.assertEqual(len(self.resumes_into_any()), 1, 'the late subagent forced one recovery turn')
        self.assertEqual(len(self.comments_on(blocked)), 1, 'the blocker is posted once')
        self.assertTrue(self.worker_rows('alpha')[blocked]['awaiting'])

    def test_recovery_turn_blocker_is_posted_once_beside_a_selection(self):
        blocked = self.add_backlog('Blocked')
        chosen = self.add_backlog('Good')
        self.late_selection(self.blocked_line(blocked) + f'\nAUTOCONTROLLER_SELECT_ISSUE #{chosen}',
                            self.finish_pr_code(chosen))
        self.drive('alpha', 2)
        self.assertEqual(len(self.sessions('selection')), 1, 'one paid selection')
        self.assertEqual(len(self.resumes_into_any()), 1, 'the late subagent forced one recovery turn')
        self.assertEqual(len(self.comments_on(blocked)), 1, 'the blocker is posted once')
        self.assertTrue(self.worker_rows('alpha')[blocked]['awaiting'])
        self.assertEqual(len(self.sessions('code')), 1, 'the selected Issue starts')

    def test_blocker_from_a_later_resumed_pass_is_posted_once(self):
        """The first run settles without a decision; the next pass resumes the same root, which then reports."""
        blocked = self.add_backlog('Blocked')
        self.world.script('alpha', [{'root_final': self.FINAL, 'output': 'still thinking'}])
        self.world.script_resume('alpha', 'selection', [
            {'root_final': self.FINAL, 'output': self.blocked_line(blocked) + '\nAUTOCONTROLLER_NO_ACTION'}])
        self.drive('alpha', 3)
        self.assertEqual(len(self.sessions('selection')), 1, 'one paid selection')
        self.assertEqual(len(self.resumes_into_any()), 1, 'one recovery turn')
        self.assertEqual(len(self.comments_on(blocked)), 1, 'the blocker is posted once')
        self.assertTrue(self.worker_rows('alpha')[blocked]['awaiting'])

    def test_settled_recovery_without_a_decision_backs_off_and_buys_no_more_turns(self):
        blocked = self.add_backlog('Blocked')
        self.late_selection('I could not decide')  # settles without any decision line
        self.drive('alpha', 1)
        self.assertEqual(len(self.resumes_into_any()), 1, 'one recovery turn')
        retry = cdb.read_retries(self.world.worker('alpha'))
        self.assertIn('selection:0', retry, 'a missing decision is retried with backoff')
        self.assertEqual(self.worker_rows('alpha'), {}, 'nothing is saved without a decision')
        self.assertFalse(self.pending_marker().exists(), 'the next attempt is a fresh selection')
        turns = len(self.sessions('selection'))
        self.drive('alpha', 3)  # passes before the backoff is due
        self.assertEqual(len(self.sessions('selection')), turns, 'no further model turn before the backoff is due')
        self.assertEqual(len(self.resumes_into_any()), 1, 'and no further recovery turn')
        self.assertEqual(self.comments_on(blocked), [])

    def test_unsettled_recovery_turn_with_a_blocker_line_retries_no_action_instead_of_idling(self):
        """Issue #249: a recovery turn cut off by `finish: length` releases its marker. Its run log still has a blocker line,
        so NO_ACTION is retried with the backoff, and no 24-hour idle state is stored. No blocker is posted from the log.
        """
        blocked = self.add_backlog('Blocked')
        self.late_selection(self.blocked_line(blocked) + '\nAUTOCONTROLLER_NO_ACTION',
                            recovery={'root_final': {'outcome': 'succeeded', 'finish': 'length'}})
        self.drive('alpha', 2)
        self.assertEqual(len(self.sessions('selection')), 1, 'one paid selection')
        self.assertEqual(len(self.resumes_into_any()), 1, 'one recovery turn')
        self.assertEqual(self.comments_on(blocked), [], 'a blocker from the log is never posted')
        self.assertEqual(self.worker_rows('alpha'), {}, 'no blocker row is saved')
        worker = self.world.worker('alpha')
        self.assertIn('selection:0', cdb.read_retries(worker), 'the selection is retried with the backoff')
        self.assertFalse(cdb.read_runtime(worker).get('selector_review_after'), 'no 24-hour idle state')
        self.assertFalse(self.pending_marker().exists(), 'the unsettled marker was released')
        turns = len(self.sessions('selection'))
        self.drive('alpha', 3)  # passes before the backoff is due buy no model turn
        self.assertEqual(len(self.sessions('selection')), turns)
        self.assertEqual(len(self.resumes_into_any()), 1)
        self.expire_retries('alpha')
        self.world.script('alpha', [{'root_final': self.FINAL,
                                     'output': self.blocked_line(blocked) + '\nAUTOCONTROLLER_NO_ACTION'}])
        self.drive('alpha', 1)  # the fresh selection settles and its blocker is posted once
        self.assertEqual(len(self.sessions('selection')), turns + 1, 'a fresh selection runs once due')
        self.assertEqual(len(self.comments_on(blocked)), 1, 'the blocker is posted once')
        self.assertTrue(self.worker_rows('alpha')[blocked]['awaiting'])

    def test_blocker_missing_from_the_settled_recovery_message_is_noticed_and_the_decision_applies(self):
        """Issue #249: the first message names a blocker, the settled recovery message does not. A notice is recorded,
        nothing is posted, and the NO_ACTION decision applies as before.
        """
        blocked = self.add_backlog('Blocked')
        self.late_selection(self.blocked_line(blocked) + '\nAUTOCONTROLLER_NO_ACTION',
                            recovery={'output': 'AUTOCONTROLLER_NO_ACTION'})
        self.drive('alpha', 2)
        worker = self.world.worker('alpha')
        notice = worker.state.db.load_notices('alpha').get('selection-blocker-unconfirmed')
        self.assertIsNotNone(notice, 'the unconfirmed blocker is noticed')
        self.assertIn('blocker', notice['message'])
        self.assertEqual(len(self.sessions('selection')), 1, 'one paid selection')
        self.assertEqual(self.comments_on(blocked), [], 'nothing is posted')
        self.assertEqual(self.worker_rows('alpha'), {}, 'no blocker row is saved')
        self.assertTrue(cdb.read_runtime(worker).get('selector_review_after'), 'the NO_ACTION decision applies')
        self.assertNotIn('selection:0', cdb.read_retries(worker))
        self.assertFalse(self.pending_marker().exists(), 'the settled marker is released')

    def worker_rows(self, name: str) -> dict:
        return self.world.worker(name).state.db.load_blockers(name)


if __name__ == '__main__':
    import unittest
    unittest.main()
