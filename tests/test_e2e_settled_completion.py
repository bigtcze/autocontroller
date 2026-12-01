"""Issue #49: skip the redundant reconciliation turn only when completion is verified.

A clean root (outcome succeeded, last assistant message finish stop, no unfinished descendant) is
settled by the wrapper with no recovery turn. The controller then releases the marker only when its
own phase evidence is complete. Every other case keeps the existing same-root reconciliation.

Simulated only: the fake OpenCode store and its message/time fields (tests/e2e_opencode.py). Live
OpenCode V2 completion semantics are not verified here (issue #22).
"""
import json

from test_e2e_active_sessions import ActiveSessionBase, WRAPPER_RC_BLOCKED, pr_action
from test_e2e_controller import R, SHA_ISSUE

ORACLE_APPROVE = {'title': 'review', 'agent': 'oracle', 'outcome': 'succeeded', 'snapshot_tree': 'head',
                  'final_text': 'ORACLE_REVIEW_OUTCOME: approve tree={tree}'}


class SettledBase(ActiveSessionBase):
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


class ObjectiveBlockerTests(SettledBase):
    def test_objective_blocker_with_no_pr_is_released_and_recorded_as_blocked(self):
        issue = self.add_backlog('Feature B1')
        step = self.finish_pr_code(issue, pr=False, output='AUTOCONTROLLER_BLOCKED: waiting for external credentials')
        self.selection_then_code(issue, step)
        self.drive('alpha', 2)
        code = self.sessions('code')
        self.assertEqual(self.resumes_into(code[0]['session_id']), [], 'no paid reconciliation for a blocker')
        self.assertFalse(self.pending_marker().exists(), 'the marker is released')
        self.assertIsNotNone(json.loads(self.world.worker('alpha').retries_file.read_text())[f'issue:{issue}'].get('blocked'))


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


class MemoryGrantCleanupTests(SettledBase):
    def test_memory_grant_is_removed_after_a_verified_release(self):
        issue = self.add_backlog('Feature M1')
        self.selection_then_code(issue, self.finish_pr_code(issue))
        grant = self.world.worker('alpha').pdir / 'memory-grant.json'
        self.drive('alpha', 1)  # selection
        grant.write_text('{}', encoding='utf-8')  # the grant written for the coding session
        self.drive('alpha', 1)  # coding settles, the controller releases the marker and the grant
        self.assertFalse(self.pending_marker().exists())
        self.assertFalse(grant.exists(), 'the memory grant is removed with the released marker')


if __name__ == '__main__':
    import unittest
    unittest.main()
