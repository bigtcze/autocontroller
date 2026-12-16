"""Issue #49: skip the redundant reconciliation turn only when completion is verified.

A clean root (outcome succeeded, last assistant message finish stop, no unfinished descendant) is
settled by the wrapper with no recovery turn. The controller then releases the marker only when its
own phase evidence is complete. Every other case keeps the existing same-root reconciliation.

Simulated only: the fake OpenCode store and its message/time fields (tests/e2e_opencode.py). Live
OpenCode V2 completion semantics are not verified here (not verified live).
"""
import json
import time
from datetime import datetime, timedelta, timezone

import controller_db as cdb

import e2e_world as ew
from e2e_world import git as e2e_git
from unittest.mock import patch
from test_e2e_active_sessions import ActiveSessionBase, WRAPPER_RC_BLOCKED, pr_action
from test_e2e_controller import R, SHA_ISSUE

ORACLE_APPROVE = {'title': 'review', 'agent': 'oracle', 'outcome': 'succeeded', 'snapshot_tree': 'head',
                  'final_text': 'ORACLE_REVIEW_OUTCOME: approve tree={tree}'}


class SettledBase(ActiveSessionBase):
    def verify_settled_final_message(self, text: str) -> None:
        """Issue #181: the wrapper's verified observation of the settled root, whose final message is `text`.

        The controller reads an external wait only from this verified text (observe_pending), never from the run log.
        The scripted wrapper answers --observe-pending from the `observe_pending` key of the controller.db marker row,
        so the seam writes that row through the controller's own store, keeping the marker's other fields."""
        marker = self.marker_row()
        (self.world.e2e / 'observe.json').write_text(json.dumps({
            'state': 'settled', 'evidence': [], 'text': text, 'head_before': marker.get('head_before'),
            'attempt_id': marker.get('session_id')}), encoding='utf-8')

    def marker_row(self) -> dict:
        """The alpha marker row of controller.db (read-only)."""
        import storage
        store = storage.Store(self.world.state / storage.DB_NAME, readonly=True)
        try:
            return dict(store.load_marker('alpha') or {})
        finally:
            store.close()

    def pushed_pr_branch(self, branch: str) -> tuple[str, str]:
        """A real commit on a feature branch pushed to the project's remote, with the checkout on it (issue #181).

        The wait binding needs the checkout HEAD to equal the live PR head, so the PR head must be a real SHA.
        Returns (head SHA, branch name). Uses only the harness's git helper; the agent harness is unchanged.
        """
        checkout = self.world.checkout('alpha')
        e2e_git(['switch', '-q', '-c', branch], cwd=checkout)
        e2e_git(['commit', '-q', '--allow-empty', '-m', 'feature work'], cwd=checkout)
        e2e_git(['push', '-q', '-u', 'origin', branch], cwd=checkout)
        head = e2e_git(['rev-parse', 'HEAD'], cwd=checkout).strip()
        return head, branch

    def resumes_into_any(self) -> list[dict]:
        return [r for r in self.log_rows() if r.get('kind') == 'resume']

    def resumes_into(self, sid: str) -> list[dict]:
        return [r for r in self.log_rows() if r.get('kind') == 'resume' and r['session_id'] == sid]

    def code_resumes(self) -> list[dict]:
        """Resumes into a code-phase root only (selection resumes are not a paid code turn)."""
        code_ids = {s['session_id'] for s in self.sessions('code')}
        return [r for r in self.log_rows() if r.get('kind') == 'resume' and r['session_id'] in code_ids]

    def paid_code_turns(self) -> int:
        """Code-phase paid turns: new code sessions plus same-root reconciliation resumes into them."""
        return len(self.sessions('code')) + len(self.code_resumes())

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
        save = ew.ctl.ProjectWorker.save_checkpoint

        def fail_ci(worker, checkpoint):
            if checkpoint.get('phase') == 'ci':
                raise RuntimeError('simulated crash before CI checkpoint')
            save(worker, checkpoint)

        with patch.object(ew.ctl.ProjectWorker, 'save_checkpoint', fail_ci):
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
        related_pr = ew.ctl.ProjectWorker.related_pr
        calls = 0

        def throttle_after_wrapper(worker, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise throttle
            return related_pr(worker, *args, **kwargs)

        with patch.object(ew.ctl.ProjectWorker, 'related_pr', throttle_after_wrapper):
            with self.assertRaises(ew.ctl.GitHubRateLimited):
                self.drive('alpha', 1)  # pre-wrapper lookup succeeds; settled evidence lookup throttles
        self.assertEqual(calls, 2)
        self.assertEqual(self.checkpoint().get('agent_completed_phase'), 'code')
        self.drive('alpha', 1)  # incomplete evidence clears marker, normal retry is scheduled
        self.assertNotIn('agent_completed_phase', self.checkpoint())
        self.assertEqual(self.code_resumes(), [], 'the paced retry does not reconcile in the same pass')
        self.expire_retries('alpha')  # the paced backoff is due
        self.drive('alpha', 1)  # same-root reconciliation, not evidence-only retry forever
        code = self.sessions('code')
        self.assertEqual(len(code), 1)
        self.assertEqual(len(self.resumes_into(code[0]['session_id'])), 1)

    def test_code_run_without_pr_keeps_the_marker_and_resumes_the_same_root_once(self):
        issue = self.add_backlog('Feature R5')
        self.selection_then_code(issue, self.finish_pr_code(issue, pr=False), resume_plans=[{}])
        # selection; coding (settled, evidence incomplete, marker kept, paced by backoff).
        self.drive('alpha', 2)
        self.assertEqual(self.code_resumes(), [], 'paced: no reconciliation before the backoff is due')
        self.expire_retries('alpha')
        self.drive('alpha', 1)  # the next pass reconciles the same root once
        code = self.sessions('code')
        self.assertEqual(len(code), 1, 'no new code session')
        self.assertEqual(len(self.resumes_into(code[0]['session_id'])), 1, 'one reconciliation into the same root')

    def test_draft_pr_without_an_oracle_approve_is_not_released(self):
        issue = self.add_backlog('Feature R6')
        step = self.finish_pr_code(issue, draft=True, descendants=[])
        self.selection_then_code(issue, step, resume_plans=[{}])
        self.drive('alpha', 2)  # selection; coding (settled, evidence incomplete, paced)
        self.expire_retries('alpha')
        self.drive('alpha', 1)  # same-root reconciliation once the backoff is due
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
        self.assertEqual(self.code_resumes(), [], 'paced: no reconciliation before the backoff is due')
        self.expire_retries('alpha')
        self.drive('alpha', 1)  # the backoff is due: exactly one reconciliation into the same root
        self.assertEqual(len(self.resumes_into(code[0]['session_id'])), 1)
        self.assertEqual(len(self.sessions('code')), 1)


class RepairFastPathTests(SettledBase):
    """B2: the repair phase's fast path (gate at the repair call site)."""

    def seed_repair_checkpoint(self, original_pr: int) -> None:
        self.world.worker('alpha').save_checkpoint({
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
        with patch.object(ew.ctl, 'repair_pr', side_effect=throttle):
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
        self.world.script_resume('alpha', 'selection', [{}])
        self.drive('alpha', 1)  # selection: the settled marker is kept (evidence incomplete: dirty checkout)
        # The same-root reconciliation cannot run on the dirty checkout (the pre-selection guard refuses it),
        # so this test proves only that the marker is kept and no second selection starts.
        self.assertEqual(self.marker_doc()['status'], 'settled', 'the settled marker is kept')
        self.assertEqual(len(self.sessions('selection')), 1, 'no second selection session')


class DirtyCheckoutTests(SettledBase):
    def test_dirty_checkout_with_complete_evidence_is_not_released(self):
        issue = self.add_backlog('Feature DC1')
        step = self.finish_pr_code(issue)
        step['dirty_file'] = 'stray.txt'
        self.selection_then_code(issue, step, resume_plans=[{}])
        self.drive('alpha', 2)  # selection; coding (settled, dirty checkout): paced, no same-pass reconciliation
        self.assertEqual(self.code_resumes(), [], 'paced: no reconciliation before the backoff is due')
        self.expire_retries('alpha')
        self.drive('alpha', 1)  # backoff due: same-root reconciliation once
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
            return patch.object(ew.ctl.ProjectWorker, 'review_evidence',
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
        with patch.object(ew.ctl.ProjectWorker, 'review_evidence', side_effect=throttle):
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
        self.assertEqual(self.paid_code_turns(), 1, 'the backoff prevents an immediate rerun')
        worker = self.world.worker('alpha')
        for key, entry in cdb.read_retries(worker).items():
            cdb.seed_retry(worker, key, {**entry, 'until': 0})
        self.world.script('alpha', [{'root_final': {'outcome': 'succeeded', 'finish': 'stop'},
                                     'output': 'continued the same task'}])
        self.drive('alpha', 1)
        self.assertEqual(self.paid_code_turns(), 2, 'the same task runs the agent again once due')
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
        self.assertGreaterEqual(self.paid_code_turns(), 2, 'the same Issue runs the agent again')
        self.assertEqual(self.gh.issue(R, issue)['state'], 'open', 'still not closed by the obstacle')
        self.assertNotEqual(self.gh.project_status('example-owner/1', issue), 'Done')


class ExternalWaitTests(SettledBase):
    """Issue #181 slice 1: a settled draft PR with a valid external wait line defers the task, not a paid loop.

    Fails on main: the draft PR was retried on the generic backoff, so the paid same-root reconciliation repeated
    and no `external-wait` outcome or explicit eligible time existed.
    """

    def wait_output(self, pr: int, head: str, until: str, reason: str) -> str:
        return ('coding blocked on an external prerequisite\n'
                f'AUTOCONTROLLER_EXTERNAL_WAIT: pr={pr} head={head} until={until} reason={reason}')

    def test_draft_pr_with_known_future_wait_defers_without_paid_loop_and_runs_backlog(self):
        issue = self.add_backlog('Feature wait main')
        other = self.add_backlog('Feature independent during wait')
        until_dt = datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(days=2)
        until = until_dt.strftime('%Y-%m-%dT%H:%MZ')
        self.world.script('alpha', [{'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue}])
        self.drive('alpha', 1)  # selection admits the task; the checkout is the task's own now
        # The PR-branch commit is made while the task owns the checkout, pushed, then opened as a draft at that real
        # head so the binding can match the checkout HEAD to the live PR head.
        head, branch = self.pushed_pr_branch('feature/wait-181')
        pr_number = self.gh.add_pr(R, title='Feature wait main', body=f'Closes #{issue}', head_sha=head,
                                   head_ref=branch, draft=True)
        output = self.wait_output(pr_number, head, until, 'upstream release v9 not yet published')
        self.world.script('alpha', [{'root_final': {'outcome': 'succeeded', 'finish': 'stop'}, 'descendants': [],
                                     'output': output}])
        self.world.script_resume('alpha', 'code', [{}])
        self.drive('alpha', 1)  # the coding pass settles; its wait is not read from the run log
        self.assertEqual(self.paid_code_turns(), 1, 'the first coding pass is the only paid code turn')
        # The wrapper's verified settled final message carries the wait line; the next due pass reads only that.
        self.verify_settled_final_message(output)
        self.expire_retries('alpha')  # the paced settled backoff is due; the verified pass reads the wait
        self.drive('alpha', 1)  # the settled marker is now verified: the deferral releases it AI-free
        self.assertEqual(self.paid_code_turns(), 1, 'the verified wait defers without a second paid turn')
        # The deferral itself releases the settled marker and finishes the task, before any later pass runs.
        self.assertFalse(self.pending_marker().exists(), 'the settled marker is released by the deferral')
        finished = self.world.worker('alpha').db.load_latest_finished_checkpoint('alpha', 'issue', issue)
        self.assertEqual(finished.get('outcome'), 'external-wait')
        self.assertTrue(self.world.worker('alpha').checkout_neutral(), 'the checkout is back on base')
        entry = cdb.read_retries(self.world.worker('alpha')).get(f'issue:{issue}', {})
        self.assertTrue(str(entry.get('reason', '')).startswith('external wait: '))
        # The explicit eligible time is the wait's own time, beyond the 4 h retry_max_seconds cap.
        self.assertAlmostEqual(entry['until'], until_dt.timestamp(), delta=60)
        self.assertGreater(entry['until'], time.time() + 14400)
        self.drive('alpha', 2)  # the wait is pending: no further paid session, even on later passes
        self.assertEqual(self.paid_code_turns(), 1, 'no further paid session before eligibility')
        owned = self.checkpoint() or {}
        self.assertFalse(owned.get('kind') == 'issue' and owned.get('number') == issue,
                         'the waiting task is no longer the owned task (selection may start for other work)')
        # An independent backlog task runs while the wait is pending: the selection picks it, not the waiting one.
        # Selection has its own ordinary backoff (not part of this slice); make only that due. The wait row is untouched.
        worker = self.world.worker('alpha')
        wait_until = cdb.read_retries(worker)[f'issue:{issue}']['until']
        for key, entry in cdb.read_retries(worker).items():
            if key.startswith('selection:'):
                cdb.seed_retry(worker, key, {**entry, 'until': 0})
        self.world.script('alpha', [{'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % other},
                                    {'root_final': {'outcome': 'succeeded', 'finish': 'stop'},
                                     'output': 'independent work done', 'descendants': []}])
        self.drive('alpha', 2)  # selection during the wait admits the backlog task; its code pass then runs
        self.assertEqual(cdb.read_retries(worker)[f'issue:{issue}']['until'], wait_until,
                         'the wait keeps its eligible time while the other task runs')
        owned = self.checkpoint() or {}
        self.assertEqual((owned.get('kind'), owned.get('number')), ('issue', other),
                         'the independent backlog task is the owned task during the wait')
        self.assertEqual(self.gh.project_status('example-owner/1', other), 'In Progress')
        self.assertEqual(len(self.sessions('code')), 2, 'the independent backlog task started its own code session')
        self.assertNotEqual(self.gh.project_status('example-owner/1', issue), 'Done',
                            'the waiting issue is still not Done')
        entry = cdb.read_retries(self.world.worker('alpha')).get(f'issue:{issue}', {})
        self.assertTrue(str(entry.get('reason', '')).startswith('external wait: '), 'the wait is still recorded')


class ExternalWaitSafetyTests(SettledBase):
    """Issue #181: a wait is handed off only from a clean, pushed checkout on the PR branch; otherwise ownership stays."""

    @staticmethod
    def wait_until() -> str:
        return (datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(days=2)).strftime('%Y-%m-%dT%H:%MZ')

    @staticmethod
    def wait_line(pr_number: int, head: str, until: str) -> str:
        return ('coding blocked\nAUTOCONTROLLER_EXTERNAL_WAIT: pr=%d head=%s until=%s reason=upstream pending'
                % (pr_number, head, until))

    @staticmethod
    def wait_step(output: str) -> dict:
        return {'root_final': {'outcome': 'succeeded', 'finish': 'stop'}, 'descendants': [], 'output': output}

    def drive_verified_wait(self, text: str) -> None:
        """Issue #181: the coding pass settles and is paced (no wait is read from its run output). The wrapper's
        verified settled final message then carries `text`, and the due pass reads only that and defers AI-free."""
        self.drive('alpha', 1)
        self.verify_settled_final_message(text)
        self.expire_retries('alpha')
        self.drive('alpha', 1)

    def start_wait_on_pr_branch(self, title: str):
        """Select the task, then make the PR branch and draft PR as the agent would. Returns (issue, pr, head, text)."""
        issue = self.add_backlog(title)
        self.world.script('alpha', [{'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue}])
        self.drive('alpha', 1)
        head, branch = self.pushed_pr_branch('feature/' + title.lower().replace(' ', '-'))
        pr_number = self.gh.add_pr(R, title=title, body=f'Closes #{issue}', head_sha=head,
                                   head_ref=branch, draft=True)
        text = self.wait_line(pr_number, head, self.wait_until())
        self.world.script('alpha', [self.wait_step(text)])
        self.world.script_resume('alpha', 'code', [{}])
        return issue, pr_number, head, text

    def test_unpushed_commit_keeps_ownership_and_is_not_reset(self):
        issue, pr_number, head, text = self.start_wait_on_pr_branch('Feature unpushed wait')
        checkout = self.world.checkout('alpha')
        e2e_git(['commit', '-q', '--allow-empty', '-m', 'local, unpushed'], cwd=checkout)
        local_head = e2e_git(['rev-parse', 'HEAD'], cwd=checkout).strip()
        self.drive_verified_wait(text)  # the verified wait is not safe to hand off with unpushed work
        self.assertIsNotNone(self.checkpoint(), 'ownership is kept')
        self.assertEqual(e2e_git(['rev-parse', 'HEAD'], cwd=checkout).strip(), local_head,
                         'the unpushed commit is not reset or discarded')
        self.assertNotEqual(self.world.worker('alpha').retry_map().get(f'issue:{issue}', {}).get('outcome'),
                            'external-wait')

    def test_dirty_checkout_keeps_ownership_and_the_dirty_file(self):
        issue, pr_number, head, text = self.start_wait_on_pr_branch('Feature dirty wait')
        checkout = self.world.checkout('alpha')
        stray = checkout / 'stray.txt'
        stray.write_text('uncommitted work\n', encoding='utf-8')
        self.drive_verified_wait(text)
        self.assertIsNotNone(self.checkpoint(), 'ownership is kept')
        self.assertTrue(stray.exists(), 'the uncommitted file is never discarded')
        self.assertEqual(stray.read_text(encoding='utf-8'), 'uncommitted work\n')

    def test_refused_marker_release_keeps_ownership_and_the_wait_row(self):
        issue, pr_number, head, text = self.start_wait_on_pr_branch('Feature refused release')
        with patch.object(ew.ctl.ProjectWorker, 'release_settled', return_value=False):
            self.drive_verified_wait(text)
        self.assertIsNotNone(self.checkpoint(), 'a refused release keeps ownership')
        self.assertTrue(self.pending_marker().exists(), 'the marker is kept when the wrapper refuses')

    def test_repairing_checkpoint_is_never_handed_off(self):
        issue, pr_number, head, text = self.start_wait_on_pr_branch('Feature repairing wait')
        worker = self.world.worker('alpha')
        checkpoint = worker.load_checkpoint()
        checkpoint['repairing'] = True
        worker.save_checkpoint(checkpoint)
        self.drive_verified_wait(text)
        self.assertIsNotNone(self.checkpoint(), 'a repairing checkpoint keeps its obligation')
        finished = self.world.worker('alpha').db.load_latest_finished_checkpoint('alpha', 'issue', issue) or {}
        self.assertNotEqual(finished.get('outcome'), 'external-wait', 'a repairing task is never handed off')

    def test_crash_after_persist_before_finish_converges_on_restart_without_duplicate_work(self):
        """Crash window: the wait row is persisted, but the process dies before the marker release / finish.

        The restart must converge: the same wait is completed once, no second paid coding turn runs, and the
        completion is idempotent (a second restart changes nothing more).
        """
        issue, pr_number, head, text = self.start_wait_on_pr_branch('Feature crash window')
        crashed = []

        def crash_before_finish(worker, key):
            crashed.append(key)
            raise RuntimeError('simulated crash after the wait row was persisted')

        self.drive('alpha', 1)  # the coding pass settles and is paced
        self.verify_settled_final_message(text)
        self.expire_retries('alpha')
        with patch.object(ew.ctl.ProjectWorker, 'complete_external_wait', crash_before_finish):
            with self.assertRaisesRegex(RuntimeError, 'simulated crash'):
                self.drive('alpha', 1)
        self.assertEqual(crashed, [f'issue:{issue}'], 'the crash happened in the completion window')
        worker = self.world.worker('alpha')
        entry = cdb.read_retries(worker)[f'issue:{issue}']
        self.assertTrue(str(entry.get('reason', '')).startswith('external wait: '), 'the wait row survived the crash')
        self.assertEqual(self.paid_code_turns(), 1, 'the crash did not start a second paid turn')

        # Restart: the idempotent path converges with the finish and no further paid turn.
        self.drive('alpha', 1)
        self.assertEqual(self.paid_code_turns(), 1, 'the restart does not repeat the paid coding turn')
        finished = self.world.worker('alpha').db.load_latest_finished_checkpoint('alpha', 'issue', issue) or {}
        self.assertEqual(finished.get('outcome'), 'external-wait', 'the restart completes the handoff once')
        self.assertFalse(self.pending_marker().exists(), 'the marker is released exactly once')
        # A second restart is a no-op: exactly one finished external-wait row for this issue, no new paid turn.
        self.drive('alpha', 1)
        self.assertEqual(self.paid_code_turns(), 1)
        conn = self.world.worker('alpha').db._conn()
        finished_rows = conn.execute(
            "SELECT COUNT(*) FROM tasks t JOIN projects p ON p.id = t.project_id "
            "WHERE p.name = 'alpha' AND t.kind = 'issue' AND t.number = ? AND t.outcome = 'external-wait'",
            (issue,)).fetchone()[0]
        self.assertEqual(finished_rows, 1, 'the handoff is finished exactly once across restarts')

    def test_wait_line_with_a_mismatched_head_takes_an_ordinary_bounded_retry(self):
        issue = self.add_backlog('Feature mismatched wait')
        self.world.script('alpha', [{'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue}])
        self.drive('alpha', 1)
        head, branch = self.pushed_pr_branch('feature/mismatched-wait')
        pr_number = self.gh.add_pr(R, title='mismatch', body=f'Closes #{issue}', head_sha=head,
                                   head_ref=branch, draft=True)
        stale = 'e' * 40  # a real-looking SHA that is not the live PR head
        text = self.wait_line(pr_number, stale, self.wait_until())
        self.world.script('alpha', [self.wait_step(text)])
        self.world.script_resume('alpha', 'code', [{}])
        self.drive_verified_wait(text)
        entry = cdb.read_retries(self.world.worker('alpha')).get(f'issue:{issue}', {})
        self.assertFalse(str(entry.get('reason', '')).startswith('external wait: '), 'a mismatched wait is not a wait')
        self.assertIn('invalid external wait outcome', str(entry.get('reason', '')))
        self.assertIsNotNone(self.checkpoint(), 'ownership is kept on an ordinary retry')

    def test_resume_after_deferral_is_a_code_task_with_feedback_and_keeps_unknown_time_negative(self):
        issue, pr_number, head, text = self.start_wait_on_pr_branch('Feature readmit keep')
        worker = self.world.worker('alpha')
        checkpoint = worker.load_checkpoint()
        checkpoint.update(review_negative_tree='c' * 40, review_negative_session='ses_negative')
        worker.save_checkpoint(checkpoint)
        self.drive_verified_wait(text)
        finished = worker.db.load_latest_finished_checkpoint('alpha', 'issue', issue)
        self.assertEqual(finished.get('outcome'), 'external-wait')
        resumed = worker.new_task_checkpoint('issue', issue, finished['url'])
        self.assertEqual(resumed['phase'], 'code', 'a normal code task is re-admitted')
        self.assertIn('deferred for an external wait', resumed.get('review_feedback', ''))
        self.assertEqual(resumed.get('review_negative_tree'), 'c' * 40,
                         'B4 is carried while the wait is still in force (fail closed)')

    def test_elapsed_known_time_on_the_same_reviewed_tree_drops_the_negative_binding(self):
        issue, pr_number, head, text = self.start_wait_on_pr_branch('Feature readmit drop')
        worker = self.world.worker('alpha')
        checkpoint = worker.load_checkpoint()
        checkpoint.update(review_negative_tree='c' * 40, review_negative_session='ses_negative')
        worker.save_checkpoint(checkpoint)
        self.drive_verified_wait(text)
        finished = worker.db.load_latest_finished_checkpoint('alpha', 'issue', issue)
        # The same wait, but its known time is now in the past: the binding covers this head and tree.
        elapsed = ew.ctl.external_wait_reason_text(pr_number, head, time.time() - 60, 'upstream pending')
        cdb.seed_retry(worker, f'issue:{issue}', {**cdb.read_retries(worker)[f'issue:{issue}'], 'reason': elapsed})
        with patch.object(ew.ctl.ProjectWorker, 'head_tree', return_value='c' * 40):
            resumed = worker.new_task_checkpoint('issue', issue, finished['url'])
        self.assertEqual(resumed['phase'], 'code')
        self.assertNotIn('review_negative_tree', resumed, 'the elapsed, same-tree binding drops B4')

    def test_candidate_head_changed_during_wait_ends_the_wait_early_without_ai(self):
        issue, pr_number, head, text = self.start_wait_on_pr_branch('Feature head moved')
        self.drive_verified_wait(text)  # the verified pass defers the wait
        self.assertEqual(self.paid_code_turns(), 1)
        self.gh.set_pr_head(R, pr_number, 'd' * 40)
        worker = self.world.worker('alpha')
        worker.reevaluate_external_waits()
        entry = cdb.read_retries(worker)[f'issue:{issue}']
        self.assertLessEqual(entry['until'], time.time() + 1, 'a changed head ends the wait early')
        self.assertEqual(self.paid_code_turns(), 1, 'ending the wait spends no AI turn by itself')

    def test_candidate_closed_during_wait_ends_the_wait_early_without_ai(self):
        issue = self.add_backlog('Feature closed during wait')
        self.world.script('alpha', [{'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue}])
        self.drive('alpha', 1)
        head, branch = self.pushed_pr_branch('feature/closed-wait')
        pr_number = self.gh.add_pr(R, title='closed', body=f'Closes #{issue}', head_sha=head,
                                   head_ref=branch, draft=True)
        text = self.wait_line(pr_number, head, self.wait_until())
        self.world.script('alpha', [self.wait_step(text)])
        self.world.script_resume('alpha', 'code', [{}])
        self.drive_verified_wait(text)
        self.assertEqual(self.paid_code_turns(), 1)
        self.gh.set_pr_closed(R, pr_number)
        worker = self.world.worker('alpha')
        worker.reevaluate_external_waits()
        entry = cdb.read_retries(worker)[f'issue:{issue}']
        self.assertLessEqual(entry['until'], time.time() + 1, 'a closed candidate ends the wait early')
        self.drive('alpha', 1)
        self.assertEqual(self.paid_code_turns(), 1, 'the early end does not spend an AI turn by itself')


if __name__ == '__main__':
    import unittest
    unittest.main()
