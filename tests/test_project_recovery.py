"""Issue #135 slice 2: operator `recover <project>` mailbox, controller processing and its interruption path.

Offline: temporary state directories, patched wrapper subprocess calls (--interrupt-owned / --retire-timed-out-root /
--observe-pending), GitHub reads patched, no OpenCode. The one real process group is a short-lived `sleep` child.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import controller_db as cdb
import lifecycle as lc
import lifecycle_project_recovery
import management as mgmt
import onboarding

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('recovery_controller', str(ROOT / 'autonomy-controller.py'))
m = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)
import controller_activation  # noqa: E402
import controller_base  # noqa: E402
import controller_github  # noqa: E402
import controller_stall  # noqa: E402
import controller_worker  # noqa: E402

REPO = 'example-owner/alpha'
NAME = 'alpha'
NOW = 1_000_000.0


def boot_id() -> str:
    return Path('/proc/sys/kernel/random/boot_id').read_text(encoding='utf-8').strip()


class RecoveryBase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='recovery-test-')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.target = self.base / 'install'
        self.target.mkdir(mode=0o700)
        self.state = self.target / 'state'
        self.checkout = self.base / 'checkout'
        self.checkout.mkdir()
        (self.target / 'config.json').write_text(json.dumps({'projects': [
            {'name': NAME, 'repo': REPO, 'enabled': True, 'directory': str(self.checkout)},
            {'name': 'beta', 'repo': 'example-owner/beta', 'enabled': True, 'directory': str(self.base / 'beta')},
        ]}), encoding='utf-8')
        cdb.assign_roles(cdb.register_project(self.state, NAME, REPO, self.checkout))
        cdb.register_project(self.state, 'beta', 'example-owner/beta', self.base / 'beta')
        self.worker = controller_worker.ProjectWorker({'name': NAME, 'repo': REPO, 'directory': str(self.checkout),
                                       'project_owner': 'example-owner', 'project_number': 1},
                                      {'state_dir': str(self.state), 'poll_seconds': 300,
                                       'wrapper': '/tmp/guard', 'opencode': '/tmp/opencode'},
                                      threading.Event(), threading.Lock())
        self.addCleanup(self.worker.close)
        self.worker.workflow.reconcile_legacy_workflow_issues = lambda: None
        # Tests here replace subprocess.Popen, which the hook's Git calls share. test_dco.py and test_regressions.py cover it.
        self.worker.checkout.ensure_commit_hook = lambda: None
        # No model-stall probe (no OpenCode event stream) unless a test resets the throttle.
        self.worker.stall.stall_next = float('inf')
        self.started = NOW - 500
        cdb.seed_checkpoint(self.worker, {'kind': 'issue', 'number': 7, 'started': self.started, 'phase': 'code',
                                          'url': f'https://github.com/{REPO}/issues/7'})

    def submit(self, now=NOW):
        return lc.submit_project_recovery(self.target, NAME, now=now)

    def request_path(self):
        return self.state / 'projects' / NAME / lifecycle_project_recovery.RECOVERY_REQUEST

    def result(self):
        return lc.read_recovery_result(self.state, NAME)

    def retries(self):
        return cdb.read_retries(self.worker)


class SubmitAndDiagnosticsTests(RecoveryBase):
    def test_refusals_disabled_no_work_duplicate_and_request_shape(self):
        # No unfinished work: refused with a clear message, nothing written.
        cdb.clear_checkpoint(self.worker)
        with self.assertRaisesRegex(lc.LifecycleError, 'no unfinished work'):
            self.submit()
        self.assertFalse(self.request_path().exists())
        # A pending marker alone (no owned task is impossible for a marker) is unfinished work: restore a task first.
        cdb.seed_checkpoint(self.worker, {'kind': 'issue', 'number': 7, 'started': self.started, 'phase': 'code',
                                          'url': ''})
        # Disabled project: refused even with unfinished work.
        (self.target / 'config.json').write_text(json.dumps({'projects': [
            {'name': NAME, 'repo': REPO, 'enabled': False}]}), encoding='utf-8')
        with self.assertRaisesRegex(lc.LifecycleError, 'is disabled'):
            self.submit()
        (self.target / 'config.json').write_text(json.dumps({'projects': [
            {'name': NAME, 'repo': REPO, 'enabled': True}]}), encoding='utf-8')
        # Accepted once; the request is private (0600), bound to the task, and a duplicate is refused atomically.
        submitted = self.submit()
        self.assertEqual(submitted['task'], {'kind': 'issue', 'number': 7, 'started': self.started})
        self.assertEqual(os.stat(self.request_path()).st_mode & 0o777, 0o600)
        with self.assertRaisesRegex(lc.LifecycleError, 'already has a pending recovery request'):
            self.submit(now=NOW + 1)
        self.assertEqual(json.loads(self.request_path().read_text())['nonce'], submitted['nonce'],
                         'a refused duplicate never removes or replaces the pending request')
        # A symlinked request is never followed: the mailbox refuses it.
        self.request_path().unlink()
        decoy = self.base / 'decoy.json'
        decoy.write_text('{}')
        self.request_path().symlink_to(decoy)
        with self.assertRaisesRegex(lc.LifecycleError, 'not a regular file'):
            self.submit()
        self.assertEqual(decoy.read_text(), '{}')

    def test_diagnostics_show_pending_request_and_latest_result(self):
        self.submit()
        d = lc.project_diagnostics(self.target, NAME, now=NOW + 10)
        self.assertTrue(d['recovery_request']['pending'])
        self.assertTrue(d['recovery_request']['request']['valid'])
        self.assertEqual(d['recovery_request']['request']['age_seconds'], 10)
        self.assertIn('recovery request is pending', d['next_step'])
        text = '\n'.join(onboarding.project_lines(d))
        self.assertIn('recovery request: pending', text)
        # The controller's final outcome replaces it in the rendered view, and the pending request is gone.
        lc.write_recovery_result(self.state, NAME, 'a' * 32, 'completed', 'resumed; the task resumes on the next pass')
        self.request_path().unlink()
        d = lc.project_diagnostics(self.target, NAME, now=NOW + 11)
        self.assertFalse(d['recovery_request']['pending'])
        self.assertEqual(d['recovery_request']['latest_result']['status'], 'completed')
        text = '\n'.join(onboarding.project_lines(d))
        self.assertIn('recovery result: completed', text)

    def test_rejected_request_reason_reaches_recovery_status_unchanged(self):
        # The reader returns each reason as literal data, and the validator raises the same text. The management status
        # exposes it as pending_problem, so a rejected request is reported with its own reason, not a different one.
        good = {'schema': 1, 'nonce': 'a' * 32, 'requested_at': NOW,
                'task': {'kind': 'issue', 'number': 7, 'started': self.started}, 'execution': None}
        cases = {
            'recovery request is not valid JSON': b'{',
            'recovery request has an unexpected shape': json.dumps({**good, 'extra': 1}).encode('utf-8'),
            'recovery request nonce is malformed': json.dumps({**good, 'nonce': 'XYZ'}).encode('utf-8'),
            'recovery request task kind is not recoverable':
                json.dumps({**good, 'task': {**good['task'], 'kind': 'bogus'}}).encode('utf-8'),
        }
        self.request_path().parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        for reason, raw in cases.items():
            with self.subTest(reason=reason):
                self.request_path().write_bytes(raw)
                self.assertEqual(lc.read_recovery_request(self.state, NAME), (None, reason))
                with self.assertRaises(lc.LifecycleError) as ctx:
                    lifecycle_project_recovery.validate_recovery_request(raw)
                self.assertEqual(str(ctx.exception), reason)
                status = mgmt.recovery_status(self.target, NAME)
                self.assertIsNone(status['pending'])
                self.assertEqual(status['pending_problem'], reason)
        # A symlinked request and an absent one keep their own reasons.
        self.request_path().unlink()
        decoy = self.base / 'decoy-request.json'
        decoy.write_bytes(cases['recovery request is not valid JSON'])
        self.request_path().symlink_to(decoy)
        self.assertEqual(mgmt.recovery_status(self.target, NAME)['pending_problem'], 'request is not a regular file')
        self.request_path().unlink()
        self.assertEqual(mgmt.recovery_status(self.target, NAME)['pending_problem'], 'request vanished')

    def test_cli_refuses_inside_an_agent_session_and_without_confirmation(self):
        with self.assertRaisesRegex(lc.LifecycleError, 'refused inside an agent session'):
            onboarding.recover_action(NAME, yes=True, environ={'OPENCODE_SESSION_ID': 'ses-x'})
        with patch.object(onboarding, 'ROOT', self.target):
            with self.assertRaisesRegex(lc.LifecycleError, 'cancelled'):
                onboarding.recover_action(NAME, environ={}, ask=lambda _: 'n')
        self.assertFalse(self.request_path().exists(), 'a cancelled confirmation submits nothing')


class ProcessingTests(RecoveryBase):
    """Processing through the worker with the wrapper's subprocess calls patched (no OpenCode, no GitHub)."""

    def seed_live_marker(self, pid, *, status='running', **extra):
        marker = {'title': 'alpha issue #7', 'status': status, 'session_id': 'ses-1', 'pid': pid,
                  'boot_id': boot_id(), 'started': self.started + 1, **extra}
        cdb.seed_marker(self.state, NAME, marker)
        return marker

    def run_request(self, *, interrupt_rc=0, retire_rc=0, observed='stopped'):
        """Process the pending request with the wrapper stubbed: rc per call, observe_pending state."""
        calls = []

        def fake_run(argv, **kwargs):
            flag = argv[-1]
            calls.append(flag)
            rc = {'--interrupt-owned': interrupt_rc, '--retire-timed-out-root': retire_rc}.get(flag, 0)
            if flag == '--retire-timed-out-root' and rc == 0:
                cdb.release_marker(self.state, NAME)  # the wrapper releases the marker only after a verified retire
            return subprocess.CompletedProcess(argv, rc, '', 'not verified' if rc else '')

        with patch.object(m.subprocess, 'run', side_effect=fake_run), \
             patch.object(self.worker.execution, 'observe_pending', return_value={'state': observed, 'evidence': [], 'text': ''}), \
             patch.object(self.worker.state, 'quota_blocked', return_value=False):
            self.worker.requests.process_recovery_request()
        return calls

    def test_running_group_is_stopped_then_interrupted_retired_and_resumed_same_task(self):
        # A foreign live group (same mark, but not this project's environment) is never signalled: fail closed.
        foreign = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)', 'opencode-project-safe'],
                                   start_new_session=True)
        self.addCleanup(lambda: (foreign.kill(), foreign.wait()))
        self.seed_live_marker(foreign.pid)
        self.submit()
        self.assertEqual(self.run_request(), [], 'an unowned group never reaches the wrapper')
        self.assertIsNone(foreign.poll(), 'the foreign group was not signalled')
        self.assertEqual(self.result()['status'], 'failed')
        self.assertIn('guard ownership not verified', self.result()['message'])
        self.assertFalse(self.request_path().exists(), 'the failed request is consumed')
        cdb.release_marker(self.state, NAME)
        # A real short-lived process group stands in for the wrapper's guard, with this project's environment and cwd.
        guard = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)', 'opencode-project-safe'],
                                 start_new_session=True, cwd=self.checkout,
                                 env={**os.environ, 'AUTONOMY_PROJECT_NAME': NAME})
        self.addCleanup(lambda: (guard.kill(), guard.wait()))
        self.seed_live_marker(guard.pid, session_id='ses-owned', title='alpha issue #7 owned')
        self.submit()
        cdb.seed_retry(self.worker, 'issue:7', {'failures': 3, 'until': NOW + 900, 'reason': 'OpenCode exit 1'})
        with self.worker.state.db.write() as tx:
            tx.set_backoff(NAME, failures=2, until=NOW + 300, reason='infra down')
        cdb.seed_recovery(self.worker, {'task': 'issue:7', 'phase': 'code', 'evidence': None, 'count': 2,
                                        'fresh_root_due': 'budget'})
        calls = self.run_request()
        self.assertEqual(calls, ['--interrupt-owned', '--retire-timed-out-root'])
        self.assertIsNotNone(guard.wait(timeout=60), 'the guard process group was terminated')
        self.assertIsNone(cdb.read_marker(self.state, NAME), 'the marker is released only after a verified retire')
        cp = cdb.read_checkpoint(self.worker)
        self.assertEqual((cp['kind'], cp['number'], cp['started']), ('issue', 7, self.started))
        self.assertTrue(cp['retry_same_task'])
        self.assertEqual(self.retries(), {}, 'the task retry entry is cleared')
        self.assertEqual(self.worker.state.worker_ready(), 0, 'the local worker backoff is cleared')
        self.assertIsNone(self.worker.budget.recovery_record(), 'the obsolete fresh-root/budget record is cleared')
        self.assertEqual(self.result()['status'], 'completed')
        self.assertFalse(self.request_path().exists())

    def test_stale_marker_with_dead_guard_resumes_the_same_task(self):
        dead = subprocess.Popen([sys.executable, '-c', 'pass'])
        dead.wait()
        self.seed_live_marker(dead.pid)
        cdb.seed_retry(self.worker, 'issue:7', {'failures': 1, 'until': NOW + 600, 'reason': 'x'})
        self.submit()
        calls = self.run_request()
        self.assertEqual(calls, ['--interrupt-owned', '--retire-timed-out-root'],
                         'a dead guard still goes through the wrapper verification, never a bare release')
        self.assertEqual(self.result()['status'], 'completed')
        self.assertEqual(cdb.read_checkpoint(self.worker)['number'], 7)
        self.assertFalse(self.worker.state.has_marker())
        # Next pass: the retained checkpoint is still the owned task, so the worker resumes it, not another task.
        self.assertEqual(cdb.read_checkpoint(self.worker)['retry_same_task'], True)

    def test_request_without_execution_never_kills_a_run_that_started_later(self):
        # Submitted while no marker existed (execution: null). A run starts inside run_wrapper; the loop must not kill
        # it, the run exits normally, and the request is rejected honestly when processed.
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(2)'], start_new_session=True)
        self.addCleanup(lambda: (child.kill(), child.wait()))
        cdb.release_marker(self.state, NAME)
        submit = self.submit

        class Proc:
            """The wrapper stand-in: the request is submitted on the first poll, then its marker is created."""
            pid = child.pid
            seeded = False

            def poll(self_inner):
                if not self_inner.seeded:
                    self_inner.seeded = True
                    submit()
                    cdb.seed_marker(self.state, NAME, {'title': 'alpha issue #7 late', 'status': 'running',
                                                       'session_id': 'ses-late', 'pid': child.pid,
                                                       'boot_id': boot_id(), 'started': self.started + 1})
                return child.poll()

            def wait(self_inner, timeout=None):
                return child.wait(timeout=timeout)

        with patch.object(m.subprocess, 'Popen', return_value=Proc()), \
             patch.object(self.worker.execution, 'memory_gate'), patch.object(self.worker.state, 'env', return_value={}), \
             patch.object(self.worker.state, 'quota_blocked', return_value=False), \
             patch.object(self.worker.execution, 'drain_group'), patch.object(self.worker.state, 'retry') as retry, \
             patch.object(self.worker.budget, 'request_fresh_root') as fresh:
            rc, _ = self.worker.execution.run_wrapper('PROMPT', 'issue', 7)
        self.assertEqual(rc, 0, 'the run was not stopped by the request')
        self.assertEqual(child.wait(timeout=60), 0, 'the running group ended normally, not by a signal')
        retry.assert_not_called()
        fresh.assert_not_called()
        self.assertTrue(self.request_path().exists(), 'the request is still pending for processing')
        with patch.object(m.subprocess, 'run') as run_call, patch.object(self.worker.state, 'quota_blocked', return_value=False):
            self.worker.requests.process_recovery_request()
        run_call.assert_not_called()
        self.assertEqual(self.result()['status'], 'rejected')
        self.assertIn('a new run started after the request', self.result()['message'])
        self.assertIn('nothing was interrupted', self.result()['message'])
        self.assertFalse(self.request_path().exists())

    def test_duplicate_and_changed_task_are_rejected_without_interrupt(self):
        self.submit()
        # The task was re-created with the same number: the binding no longer matches.
        cdb.clear_checkpoint(self.worker)
        cdb.seed_checkpoint(self.worker, {'kind': 'issue', 'number': 7, 'started': self.started + 99, 'phase': 'code',
                                          'url': ''})
        calls = self.run_request()
        self.assertEqual(calls, [], 'a rejected request never calls the wrapper')
        self.assertEqual(self.result()['status'], 'rejected')
        self.assertIn('re-created', self.result()['message'])
        self.assertFalse(self.request_path().exists())
        self.assertEqual(cdb.read_checkpoint(self.worker)['started'], self.started + 99, 'the new task is untouched')

    def test_unverified_interrupt_or_retire_keeps_marker_checkpoint_and_backoff(self):
        # A dead guard pid with the current boot id passes the stop step, so the wrapper calls are really reached.
        dead = subprocess.Popen([sys.executable, '-c', 'pass'])
        dead.wait()
        cases = (({'interrupt_rc': 2}, ['--interrupt-owned']),
                 ({'retire_rc': 2}, ['--interrupt-owned', '--retire-timed-out-root']))
        for index, (case, expected_calls) in enumerate(cases):
            with self.subTest(case=case):
                self.seed_live_marker(dead.pid, title=f'alpha issue #7 try {index}', session_id=f'ses-fail-{index}')
                with self.worker.state.db.write() as tx:
                    tx.set_backoff(NAME, failures=2, until=time.time() + 3600, reason='infra down')
                self.submit()
                self.assertEqual(self.run_request(**case), expected_calls, 'the wrapper calls made, in order')
                self.assertEqual(self.result()['status'], 'failed')
                self.assertIn('checkpoint and marker kept', self.result()['message'])
                self.assertTrue(self.worker.state.has_marker(), 'the marker is retained when the stop is not verified')
                self.assertEqual(cdb.read_checkpoint(self.worker)['number'], 7)
                self.assertGreater(self.worker.state.worker_ready(), 0, 'backoff is not cleared by a failed recovery')
                self.assertFalse(self.request_path().exists())
                cdb.release_marker(self.state, NAME)  # isolate the next subtest's marker

    def test_settled_work_is_left_to_reconciliation_and_clears_only_local_retry_and_backoff(self):
        # A selection run (number 0) is unfinished work too, so it is recoverable (fix 4) and settled path (fix 5).
        cdb.clear_checkpoint(self.worker)
        cdb.seed_checkpoint(self.worker, {'kind': 'selection', 'number': 0, 'started': self.started, 'phase': 'selection',
                                          'url': ''})
        self.seed_live_marker(0, status='settled')
        cdb.seed_retry(self.worker, 'selection:0', {'failures': 1, 'until': NOW + 600, 'reason': 'x'})
        with self.worker.state.db.write() as tx:
            tx.set_backoff(NAME, failures=2, until=time.time() + 3600, reason='infra down')
        self.submit()
        calls = self.run_request(observed='settled')
        self.assertEqual(calls, [], 'settled work is never interrupted or retired')
        self.assertEqual(self.result()['status'], 'completed')
        self.assertIn('reconciliation takes over', self.result()['message'])
        self.assertEqual(self.retries(), {}, 'the local task retry is cleared so reconciliation is not delayed')
        self.assertEqual(self.worker.state.worker_ready(), 0, 'the local worker backoff is cleared')
        self.assertTrue(self.worker.state.has_marker(), 'the marker is left to reconciliation')
        self.assertFalse(cdb.read_checkpoint(self.worker).get('retry_same_task'),
                         'the settled path does not set retry_same_task')

    def test_unstarted_marker_with_preallocated_session_is_cleared_and_resumed(self):
        dead = subprocess.Popen([sys.executable, '-c', 'pass'])
        dead.wait()
        self.seed_live_marker(dead.pid, status='starting', session_id='ses-prealloc')
        self.submit()

        def clear(argv, **kwargs):
            calls.append(argv[-1])
            if argv[-1] == '--clear-unstarted':
                cdb.release_marker(self.state, NAME)
            return subprocess.CompletedProcess(argv, 0, '', '')

        calls = []
        with patch.object(m.subprocess, 'run', side_effect=clear), \
             patch.object(self.worker.execution, 'observe_pending', return_value={'state': 'unstarted', 'evidence': [], 'text': ''}), \
             patch.object(self.worker.state, 'quota_blocked', return_value=False):
            self.worker.requests.process_recovery_request()
        self.assertEqual(calls, ['--clear-unstarted'], 'no interrupt or retire for a root that never started')
        self.assertEqual(self.result()['status'], 'completed')
        self.assertFalse(self.worker.state.has_marker())
        self.assertTrue(cdb.read_checkpoint(self.worker)['retry_same_task'])

    def test_unreadable_gates_never_turn_a_done_recovery_into_failed(self):
        dead = subprocess.Popen([sys.executable, '-c', 'pass'])
        dead.wait()
        self.seed_live_marker(dead.pid)
        self.submit()
        with patch.object(self.worker.requests, 'honest_outcome_message', wraps=self.worker.requests.honest_outcome_message), \
             patch.object(m.subprocess, 'run', side_effect=lambda argv, **kw: (
                 cdb.release_marker(self.state, NAME) if argv[-1] == '--retire-timed-out-root' else None,
                 subprocess.CompletedProcess(argv, 0, '', ''))[1]), \
             patch.object(self.worker.execution, 'observe_pending', return_value={'state': 'stopped', 'evidence': [], 'text': ''}), \
             patch.object(self.worker.state, 'quota_blocked', side_effect=ValueError('invalid quota state')):
            self.worker.requests.process_recovery_request()
        self.assertEqual(self.result()['status'], 'completed')
        self.assertIn('shared gates could not be read', self.result()['message'])
        self.assertTrue(cdb.read_checkpoint(self.worker)['retry_same_task'])

    def test_checkpoint_update_failure_after_retire_is_reported_honestly(self):
        dead = subprocess.Popen([sys.executable, '-c', 'pass'])
        dead.wait()
        self.seed_live_marker(dead.pid)
        self.submit()
        with patch.object(self.worker.state, 'load_checkpoint', side_effect=[cdb.read_checkpoint(self.worker),
                                                                      m.storage.StorageError('disk I/O error')]):
            self.run_request()
        self.assertEqual(self.result()['status'], 'failed')
        self.assertIn('checkpoint update failed', self.result()['message'])
        self.assertNotIn('checkpoint and marker kept', self.result()['message'])

    def test_stopping_controller_leaves_the_request_pending(self):
        self.submit()
        self.worker.state.stop.set()
        with patch.object(m.subprocess, 'run') as run_call:
            self.worker.requests.process_recovery_request()
        run_call.assert_not_called()
        self.assertTrue(self.request_path().exists())
        self.assertIsNone(self.result())

    def test_isolation_other_project_marker_retries_and_request_untouched(self):
        cdb.seed_checkpoint(self.worker, {'kind': 'issue', 'number': 7, 'started': self.started, 'phase': 'code',
                                          'url': ''})
        beta = controller_worker.ProjectWorker({'name': 'beta', 'repo': 'example-owner/beta', 'directory': str(self.base / 'beta'),
                                'project_owner': 'example-owner', 'project_number': 1},
                               {'state_dir': str(self.state), 'poll_seconds': 300, 'wrapper': '/tmp/guard',
                                'opencode': '/tmp/opencode'}, threading.Event(), threading.Lock())
        self.addCleanup(beta.close)
        cdb.seed_checkpoint(beta, {'kind': 'issue', 'number': 9, 'started': 1.0, 'phase': 'code', 'url': ''})
        cdb.seed_marker(self.state, 'beta', {'title': 'beta issue #9', 'status': 'running', 'session_id': 'ses-b',
                                             'pid': 0, 'started': 2.0})
        cdb.seed_retry(beta, 'issue:9', {'failures': 1, 'until': NOW + 600, 'reason': 'beta'})
        before_beta = (cdb.read_marker(self.state, 'beta'), cdb.read_retries(beta))
        self.submit()
        self.run_request()
        self.assertEqual((cdb.read_marker(self.state, 'beta'), cdb.read_retries(beta)), before_beta)
        self.assertFalse((self.state / 'projects' / 'beta' / lifecycle_project_recovery.RECOVERY_REQUEST).exists())


class PendingDeadlineUnitTests(RecoveryBase):
    """Issue #163 slice A: the pending-attempt deadline reads the marker's identity, not adoption or poll fields."""

    def run_deadline(self, marker_extra, calls, *, observed=('stopped',), run_rc=0):
        now = time.time()
        dead = subprocess.Popen([sys.executable, '-c', 'pass'])
        dead.wait()  # a guard that is gone: the stop step passes without signalling anything
        marker = {'title': 'alpha issue #7 dl', 'status': 'running', 'session_id': 'ses-dl', 'pid': dead.pid,
                  'boot_id': None, 'opencode': 'v2', 'started': now - 20000, **marker_extra}
        cdb.seed_marker(self.state, NAME, marker)

        def fake_run(argv, **kwargs):
            calls.append(argv[-1])
            if argv[-1] == '--retire-timed-out-root' and run_rc == 0:
                cdb.release_marker(self.state, NAME)
            return subprocess.CompletedProcess(argv, run_rc, '', '')

        states = iter(observed)
        with patch.object(m.subprocess, 'run', side_effect=fake_run), \
             patch.object(self.worker.execution, 'observe_pending', side_effect=lambda: {'state': next(states), 'evidence': [], 'text': ''}), \
             patch.object(self.worker.state, 'quota_blocked', return_value=False):
            self.assertEqual(self.worker.execution.enforce_pending_deadline(), controller_base.QUOTA_POLL_SECONDS)
        return calls

    def test_recovery_turn_start_is_the_attempt_start_not_the_original_started(self):
        # A recovery turn admitted just now is a new attempt with a fresh budget, even though `started` is old.
        calls = []
        self.run_deadline({'last_resume': time.time()}, calls)
        self.assertEqual(calls, [], 'a still-valid recovery attempt is never interrupted')
        self.assertFalse(self.worker.state.retry_map(), 'no retry is recorded for a valid attempt')

    def test_completion_that_wins_the_race_is_reconciled_not_retired(self):
        calls = []
        self.run_deadline({}, calls, observed=('settled',))
        self.assertEqual(calls, ['--interrupt-owned'], 'a settled re-observation is never retired')
        self.assertTrue(self.worker.state.has_marker(), 'the marker is left to reconciliation')
        self.assertFalse(self.worker.state.retry_map(), 'no timeout retry is recorded')

    def test_invalid_start_fails_closed_without_interrupting(self):
        calls = []
        self.run_deadline({'started': None}, calls)
        self.assertEqual(calls, [])
        self.assertTrue(self.worker.state.has_marker())

    def test_retired_root_whose_resume_record_fails_reports_the_retirement_honestly(self):
        # The root is verifiably retired; only the same-task resume record fails. The outcome must not claim the
        # checkpoint and marker were retained (the marker is released by the retirement).
        calls = []
        with patch.object(self.worker.state, 'save_checkpoint', side_effect=m.storage.StorageError('disk I/O error')):
            with self.assertRaises(controller_base.RecoveryStateUpdateFailed) as ctx:
                self.run_deadline({}, calls, run_rc=0)
        self.assertIn('owned root retired', str(ctx.exception))
        self.assertNotIn('retained', str(ctx.exception))
        self.assertEqual(calls, ['--interrupt-owned', '--retire-timed-out-root'])


class ModelStallRecoveryTests(RecoveryBase):
    """Issue #162: a verified model stall uses the deadline's scoped stop/retire tail, exactly once, with a reason."""

    REASON = 'model request msg-1 in ses-dl idle 900s over http threshold 900s; owned root stopped and retired'

    def seed_pending(self, extra=None):
        cdb.seed_marker(self.state, NAME, {'title': 'alpha issue #7 st', 'status': 'running', 'session_id': 'ses-dl',
                                           'pid': 0, 'boot_id': None, 'opencode': 'v2', 'started': time.time() - 60,
                                           **(extra or {})})

    def run_stall(self, *, reason=REASON, observed=('stopped',), run_rc=0, interrupt_rc=0):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv[-1])
            if argv[-1] == '--retire-timed-out-root' and run_rc == 0:
                cdb.release_marker(self.state, NAME)
            rc = interrupt_rc if argv[-1] == '--interrupt-owned' else run_rc
            return subprocess.CompletedProcess(argv, rc, '', '')

        states = iter(observed)
        self.seed_pending()
        with patch.object(m.subprocess, 'run', side_effect=fake_run), \
             patch.object(self.worker.stall, 'stall_check', return_value=reason), \
             patch.object(self.worker.execution, 'observe_pending', side_effect=lambda: {'state': next(states), 'evidence': [], 'text': ''}), \
             patch.object(self.worker.state, 'quota_blocked', return_value=False), \
             patch.object(self.worker.execution, 'terminate_guard_group', return_value=None):
            self.assertEqual(self.worker.execution.enforce_pending_deadline(), controller_base.QUOTA_POLL_SECONDS)
        return calls

    def test_verified_stall_interrupts_retires_and_records_one_retry_with_the_reason(self):
        calls = self.run_stall()
        self.assertEqual(calls, ['--interrupt-owned', '--retire-timed-out-root'])
        self.assertFalse(self.worker.state.has_marker(), 'the verified retirement released the marker')
        self.assertEqual(list(self.retries()), ['issue:7'])
        self.assertIn('model request msg-1', self.retries()['issue:7']['reason'])
        self.assertTrue(cdb.read_checkpoint(self.worker).get('retry_same_task'))

    def test_no_stall_means_nothing_is_interrupted(self):
        self.seed_pending()
        with patch.object(m.subprocess, 'run') as run, patch.object(self.worker.stall, 'stall_check', return_value=None), \
             patch.object(self.worker.state, 'quota_blocked', return_value=False):
            self.assertEqual(self.worker.execution.enforce_pending_deadline(), controller_base.QUOTA_POLL_SECONDS)
        run.assert_not_called()
        self.assertTrue(self.worker.state.has_marker())

    def test_settled_reobservation_wins_over_a_stall(self):
        calls = self.run_stall(observed=('settled',))
        self.assertEqual(calls, ['--interrupt-owned'], 'a settled re-observation is never retired')
        self.assertTrue(self.worker.state.has_marker())
        self.assertFalse(self.retries())

    def test_unverified_interrupt_raises_and_keeps_the_marker(self):
        with self.assertRaises(m.ControllerError):
            self.run_stall(interrupt_rc=2)
        self.assertTrue(self.worker.state.has_marker())
        self.assertFalse(self.retries())

    def test_deadline_still_enforced_and_wins_over_a_stall(self):
        self.seed_pending({'started': time.time() - 20000})
        calls = []
        with patch.object(m.subprocess, 'run', side_effect=lambda argv, **k: calls.append(argv[-1]) or
                          subprocess.CompletedProcess(argv, 2, '', '')), \
             patch.object(self.worker.stall, 'stall_check') as stall, \
             patch.object(self.worker.execution, 'terminate_guard_group', return_value='guard pid unknown'), \
             patch.object(self.worker.state, 'quota_blocked', return_value=False):
            with self.assertRaises(m.ControllerError):
                self.worker.execution.enforce_pending_deadline()
        stall.assert_not_called()
        self.assertEqual(calls, [])

    def test_stall_check_fails_open_when_the_wrapper_snapshot_fails(self):
        self.seed_pending()
        self.worker.stall.stall_next = 0.0
        self.worker.stall.stall = None
        fake_monitor = type('FakeMonitor', (), {})()
        fake_monitor.ensure = lambda: None
        fake_monitor.stale_sessions = lambda: {'ses-dl'}
        fake_monitor.candidate = lambda owned, threshold_for: ('ses-dl', 'msg-1', 999.0, 'http', 900)
        fake_monitor.clock = lambda: 0.0
        fake_monitor.generation = 1
        fake_monitor.close = lambda: None
        with patch.object(controller_stall, 'ModelStallMonitor', return_value=fake_monitor), \
             patch.object(controller_github, 'command', side_effect=m.ControllerError('wrapper snapshot unavailable')) as command:
            self.assertIsNone(self.worker.stall.stall_check())
        # The gate passed, so the snapshot really ran exactly once; a stub signature mismatch would skip it silently.
        command.assert_called_once()
        self.assertEqual(command.call_args.args[0][-1], '--stall-snapshot')

    def stub_monitor(self, *candidates):
        """A monitor whose candidate() answers come from `candidates` in order (None = nothing stalled)."""
        answers = iter(candidates)
        monitor = type('FakeMonitor', (), {})()
        monitor.ensure = lambda: None
        monitor.stale_sessions = lambda: {'ses-dl'}
        monitor.prune = lambda owned_ids, since: None
        monitor.clock = lambda: 0.0
        monitor.candidate = lambda owned, threshold_for: next(answers)
        monitor.generation = 1
        monitor.close = lambda: None
        return monitor

    def snapshot(self, jobs=()):
        import json as _json
        return _json.dumps({'root': 'ses-dl', 'sessions': ['ses-dl'], 'jobs': list(jobs), 'busy': {'ses-dl': False}})

    def check_with(self, monitor, command_result):
        self.seed_pending()
        self.worker.stall.stall_next = 0.0
        self.worker.stall.stall = None
        with patch.object(controller_stall, 'ModelStallMonitor', return_value=monitor), \
             patch.object(controller_github, 'command', side_effect=command_result):
            return self.worker.stall.stall_check()

    def test_stall_check_returns_the_reason_only_when_the_reobservation_still_matches(self):
        candidate = ('ses-dl', 'msg-1', 999.0, 'http', 900)
        reason = self.check_with(self.stub_monitor(candidate, candidate), [self.snapshot()])
        self.assertIn('model request msg-1 in ses-dl', reason)
        self.assertIn('owned root stopped and retired', reason)

    def test_progress_or_a_new_request_after_the_snapshot_means_no_stall(self):
        candidate = ('ses-dl', 'msg-1', 999.0, 'http', 900)
        newer = ('ses-dl', 'msg-2', 999.0, 'http', 900)
        self.assertIsNone(self.check_with(self.stub_monitor(candidate, None), [self.snapshot()]))
        self.assertIsNone(self.check_with(self.stub_monitor(candidate, newer), [self.snapshot()]))

    def test_running_shell_job_blocks_recovery_but_a_finished_subagent_does_not(self):
        candidate = ('ses-dl', 'msg-1', 999.0, 'http', 900)
        running = {'id': 'job-1', 'kind': 'shell', 'status': 'running', 'sessionID': 'ses-dl'}
        self.assertIsNone(self.check_with(self.stub_monitor(candidate, candidate),
                                          [self.snapshot([running])]))
        missing = {'id': 'job-2', 'kind': 'shell', 'sessionID': 'ses-dl'}
        self.assertIsNone(self.check_with(self.stub_monitor(candidate, candidate),
                                          [self.snapshot([missing])]), 'a job with no status is not finished')
        subagent = {'id': 'job-3', 'kind': 'subagent', 'status': 'running', 'sessionID': 'ses-dl'}
        self.assertIsNotNone(self.check_with(self.stub_monitor(candidate, candidate),
                                             [self.snapshot([subagent])]))

    def test_stall_provider_unwraps_the_envelope_quotes_the_id_and_caches_per_connection(self):
        self.seed_pending()
        calls = []

        def fake_command(argv, **kwargs):
            calls.append(argv[-1])
            return json.dumps({'data': {'id': 'a/b c', 'settings': {'transport': 'websocket'}}})

        self.worker.stall.stall = type('M', (), {'generation': 1, 'close': lambda self: None})()
        with patch.object(controller_github, 'command', side_effect=fake_command):
            first = self.worker.stall.stall_provider('a/b c')
            second = self.worker.stall.stall_provider('a/b c')
            self.worker.stall.stall.generation = 2  # a new stream: the provider cache is dropped
            third = self.worker.stall.stall_provider('a/b c')
        self.assertEqual(first, ('websocket', 1860))
        self.assertEqual(second, first)
        self.assertEqual(third, first)
        self.assertEqual(calls, ['/api/provider/a%2Fb%20c', '/api/provider/a%2Fb%20c'],
                         'URL-quoted; one lookup per connection, not per check')

    def test_foreground_work_in_any_owned_session_blocks_recovery_and_a_missing_busy_flag_fails_closed(self):
        candidate = ('ses-dl', 'msg-1', 999.0, 'http', 900)
        busy = json.dumps({'root': 'ses-dl', 'sessions': ['ses-dl', 'ses-child'], 'jobs': [],
                           'busy': {'ses-dl': False, 'ses-child': True}})
        self.assertIsNone(self.check_with(self.stub_monitor(candidate, candidate), [busy]),
                          'an open tool in a sibling owned session is legitimate work')
        no_flag = json.dumps({'root': 'ses-dl', 'sessions': ['ses-dl'], 'jobs': []})
        self.assertIsNone(self.check_with(self.stub_monitor(candidate, candidate), [no_flag]),
                          'a snapshot without the busy map is malformed and fails closed')

    def test_releasing_the_marker_closes_the_stall_monitor_through_stall_check(self):
        # S3: a monitor started for an owned execution must not outlive its marker.
        self.seed_pending()
        previous = type('FakeMonitor', (), {})()
        previous.ensure = lambda: None
        previous.stale_sessions = lambda: set()
        previous.generation = 1
        closed = []
        previous.close = lambda: closed.append(True)
        self.worker.stall.stall = previous
        self.worker.stall.stall_next = 0.0
        cdb.release_marker(self.state, NAME)  # the owned execution ended
        self.assertFalse(self.worker.state.has_marker())
        self.assertIsNone(self.worker.stall.stall_check())
        self.assertEqual(closed, [True], 'the previous monitor was closed')
        self.assertIsNone(self.worker.stall.stall, 'no monitor outlives the marker')

    def real_monitor_with(self, frames, clock):
        """A real ModelStallMonitor (fake clock, no subprocess) fed SSE frames, the way the reader thread would."""
        monitor = controller_stall.ModelStallMonitor(['unused'], cwd=self.checkout, env={}, clock=clock)
        monitor.ensure = lambda: None  # no stream process: the frames are fed directly
        monitor.connected = True
        monitor.broken = False
        monitor.last_line = clock()
        for frame in frames:
            monitor.feed(frame)
        return monitor

    def heartbeat_for(self, monitor, clock, seconds):
        """Advance the fake clock with a heartbeat every 15 s, the way a live stream stays non-silent."""
        while seconds > 0:
            step = min(15, seconds)
            clock.now += step
            seconds -= step
            monitor.feed(': heartbeat\n')

    def test_a_stalled_subagent_is_recovered_after_the_root_step_ended(self):
        # N1: the root's step has ended, so only the child (a background subagent) has an open request. The gate must
        # see the child on its own; the snapshot lists both sessions and the reason names the child.
        class Clock:
            now = 1000.0

            def __call__(self):
                return self.now

        clock = Clock()
        step = {'model': {'providerID': 'openai', 'id': 'gpt'}}
        frames = [
            'data: ' + json.dumps({'type': 'server.connected', 'data': {}}) + '\n',
            'data: ' + json.dumps({'type': 'session.step.started', 'data': {
                'sessionID': 'ses-dl', 'assistantMessageID': 'msg-root', **step}}) + '\n',
            'data: ' + json.dumps({'type': 'session.step.ended', 'data': {'sessionID': 'ses-dl'}}) + '\n',
            'data: ' + json.dumps({'type': 'session.step.started', 'data': {
                'sessionID': 'ses-child', 'assistantMessageID': 'msg-child', **step}}) + '\n',
        ]
        monitor = self.real_monitor_with(frames, clock)
        self.heartbeat_for(monitor, clock, 1000)
        self.assertEqual(monitor.stale_sessions(), {'ses-child'})
        self.seed_pending()
        self.worker.stall.stall_next = 0.0
        self.worker.stall.stall = None
        snapshot = json.dumps({'root': 'ses-dl', 'sessions': ['ses-dl', 'ses-child'], 'jobs': [],
                               'busy': {'ses-dl': False, 'ses-child': False}})
        provider = json.dumps({'data': {'id': 'openai', 'settings': {}}})  # a real provider record (envelope)

        def route(argv, **kwargs):
            # The provider lookup and the wrapper snapshot are different commands: answer each as the real one would.
            return snapshot if argv[-1] == '--stall-snapshot' else provider

        with patch.object(controller_stall, 'ModelStallMonitor', return_value=monitor), \
             patch.object(controller_github, 'command', side_effect=route) as command:
            reason = self.worker.stall.stall_check()
        self.assertIsNotNone(reason, 'the stalled child must not be hidden by the finished root step')
        self.assertIn('msg-child in ses-child', reason)
        snapshots = [c for c in command.call_args_list if c.args[0][-1] == '--stall-snapshot']
        self.assertEqual(len(snapshots), 1, 'exactly one wrapper snapshot for this connection')

    def test_a_foreign_stale_session_costs_one_snapshot_per_connection(self):
        # N1 (b): a stale session the snapshot does not own is remembered as foreign; the next checks on the same
        # connection stop before the snapshot, and a new connection re-judges it.
        class Clock:
            now = 1000.0

            def __call__(self):
                return self.now

        clock = Clock()
        frames = [
            'data: ' + json.dumps({'type': 'server.connected', 'data': {}}) + '\n',
            'data: ' + json.dumps({'type': 'session.step.started', 'data': {
                'sessionID': 'ses-other', 'assistantMessageID': 'msg-o',
                'model': {'providerID': 'openai', 'id': 'gpt'}}}) + '\n',
        ]
        monitor = self.real_monitor_with(frames, clock)
        self.heartbeat_for(monitor, clock, 1000)
        self.seed_pending()
        self.worker.stall.stall_next = 0.0
        self.worker.stall.stall = monitor
        snapshot = json.dumps({'root': 'ses-dl', 'sessions': ['ses-dl'], 'jobs': [],
                               'busy': {'ses-dl': False}})
        with patch.object(controller_github, 'command', return_value=snapshot) as command, \
             patch.object(controller_stall, 'ModelStallMonitor', return_value=monitor):
            self.assertIsNone(self.worker.stall.stall_check())
            self.worker.stall.stall_next = 0.0
            self.assertIsNone(self.worker.stall.stall_check())
            self.worker.stall.stall_next = 0.0
            self.assertIsNone(self.worker.stall.stall_check())
            snapshots = [c for c in command.call_args_list if c.args[0][-1] == '--stall-snapshot']
            self.assertEqual(len(snapshots), 1, 'a foreign stale session triggers one snapshot per connection')
            self.assertEqual(self.worker.stall.stall_foreign, {'ses-other'})
            # A new connection re-judges the foreign session: exactly one more snapshot, then none again.
            monitor.generation += 1
            self.worker.stall.stall_next = 0.0
            self.assertIsNone(self.worker.stall.stall_check())
            self.worker.stall.stall_next = 0.0
            self.assertIsNone(self.worker.stall.stall_check())
        snapshots = [c for c in command.call_args_list if c.args[0][-1] == '--stall-snapshot']
        self.assertEqual(len(snapshots), 2, 'exactly two snapshots: one per connection')

    def test_stall_check_is_throttled_to_the_quota_poll_interval(self):
        self.seed_pending()
        self.worker.stall.stall_next = float('inf')
        with patch.object(controller_stall, 'ModelStallMonitor') as monitor:
            self.assertIsNone(self.worker.stall.stall_check())
        monitor.assert_not_called()


class WrapperInterruptionTests(RecoveryBase):
    """run_wrapper: a request stops the group through the normal termination path and unwinds without failure handling."""

    def test_request_during_run_stops_the_group_and_raises_without_retry_or_handoff(self):
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], start_new_session=True)
        self.addCleanup(lambda: (child.kill(), child.wait()))

        submit = self.submit

        class Proc:
            pid = child.pid
            submitted = False

            def poll(self_inner):
                if not self_inner.submitted:
                    self_inner.submitted = True
                    submit()  # the request arrives while the wrapper runs (no marker: binds to "no execution")
                return child.poll()

            def wait(self_inner, timeout=None):
                return child.wait(timeout=timeout)

        with patch.object(m.subprocess, 'Popen', return_value=Proc()), \
             patch.object(self.worker.execution, 'memory_gate'), patch.object(self.worker.state, 'env', return_value={}), \
             patch.object(self.worker.state, 'quota_blocked', return_value=False), \
             patch.object(self.worker.execution, 'drain_group'), patch.object(self.worker.state, 'retry') as retry, \
             patch.object(self.worker.budget, 'request_fresh_root') as fresh:
            with self.assertRaises(controller_base.RecoveryInterrupted):
                self.worker.execution.run_wrapper('PROMPT', 'issue', 7)
        retry.assert_not_called()
        fresh.assert_not_called()
        self.assertIsNotNone(child.wait(timeout=60), 'the wrapper group was terminated')

    def test_verified_stall_during_run_stops_the_group_and_records_one_retry(self):
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], start_new_session=True)
        self.addCleanup(lambda: (child.kill(), child.wait()))
        dead = subprocess.Popen([sys.executable, '-c', 'pass'])
        dead.wait()  # a guard that is gone: the stop step passes without signalling anything
        cdb.seed_marker(self.state, NAME, {'title': 'alpha issue #7 rw', 'status': 'running', 'session_id': 'ses-rw',
                                           'pid': dead.pid, 'boot_id': None, 'opencode': 'v2', 'started': time.time()})

        class Proc:
            pid = child.pid

            def poll(self_inner):
                return child.poll()

            def wait(self_inner, timeout=None):
                return child.wait(timeout=timeout)

        def fake_run(argv, **kwargs):
            if argv[-1] == '--retire-timed-out-root':
                cdb.release_marker(self.state, NAME)
            return subprocess.CompletedProcess(argv, 0, '', '')

        with patch.object(m.subprocess, 'Popen', return_value=Proc()), \
             patch.object(m.subprocess, 'run', side_effect=fake_run) as run, \
             patch.object(self.worker.execution, 'memory_gate'), patch.object(self.worker.state, 'env', return_value={}), \
             patch.object(self.worker.state, 'quota_blocked', return_value=False), \
             patch.object(self.worker.execution, 'drain_group'), patch.object(self.worker.state, 'retry') as retry, \
             patch.object(self.worker.budget, 'request_fresh_root') as fresh, \
             patch.object(self.worker.stall, 'stall_check', return_value='model request msg-1 in ses-rw idle 900s'), \
             patch.object(self.worker.execution, 'observe_pending', return_value={'state': 'stopped', 'evidence': [], 'text': ''}):
            with self.assertRaises(controller_base.StallRecovered):
                self.worker.execution.run_wrapper('PROMPT', 'issue', 7, timeout_seconds=60)
        self.assertIsNotNone(child.wait(timeout=60), 'the wrapper group was stopped')
        wrapper_calls = [c.args[0][-1] for c in run.call_args_list if c.args[0][1:2] == [self.worker.state.wrapper]]
        self.assertEqual(wrapper_calls, ['--interrupt-owned', '--retire-timed-out-root'])
        fresh.assert_not_called()
        # The tail records the single retry itself; run_wrapper's caller adds no second one.
        retry.assert_called_once()
        self.assertIn('model request msg-1', retry.call_args.args[1])

    def run_stall_during_kill_wait(self, *, stop=False, drain=False):
        """A verified stall is decided, then a stop or drain arrives while the group is being killed (S7).

        The fake process's wait() delivers the stop or drain at the moment the kill wait begins, so the guard is hit
        deterministically with no real 30 s delay.
        """
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], start_new_session=True)
        self.addCleanup(lambda: (child.kill(), child.wait()))
        dead = subprocess.Popen([sys.executable, '-c', 'pass'])
        dead.wait()
        cdb.seed_marker(self.state, NAME, {'title': 'alpha issue #7 kw', 'status': 'running', 'session_id': 'ses-kw',
                                           'pid': dead.pid, 'boot_id': None, 'opencode': 'v2', 'started': time.time()})
        # The stop or drain arrives only inside the kill wait, after the stall decision: no real signal or lock file.
        arrived = []
        drain_live = {'on': False}

        class Proc:
            pid = child.pid

            def poll(self_inner):
                return None  # the group is still running when the stall is decided

            def wait(self_inner, timeout=None):
                if not arrived:
                    arrived.append(True)
                    if stop:
                        self.worker.state.stop.set()
                    if drain:
                        drain_live['on'] = True
                    raise subprocess.TimeoutExpired('wrapper', timeout)  # the first kill wait: SIGTERM ignored
                return child.wait(timeout=timeout)

        self.addCleanup(self.worker.state.stop.clear)
        def spawn(*args, **kwargs):
            # Popen runs only after the pre-dispatch gate, so a drain is not yet live there (it would return 75).
            return Proc()

        with patch.object(m.subprocess, 'Popen', side_effect=spawn), \
             patch.object(m.subprocess, 'run') as run, \
             patch.object(controller_activation, 'drain_requested', side_effect=lambda *a, **k: drain_live['on']), \
             patch.object(self.worker.execution, 'memory_gate'), patch.object(self.worker.state, 'env', return_value={}), \
             patch.object(self.worker.state, 'quota_blocked', return_value=False), \
             patch.object(self.worker.execution, 'drain_group'), patch.object(self.worker.state, 'retry') as retry, \
             patch.object(self.worker.budget, 'request_fresh_root') as fresh, \
             patch.object(self.worker.stall, 'stall_check', return_value='model request msg-1 in ses-kw idle 900s'), \
             patch.object(self.worker.execution, 'stop_and_retire_pending') as tail:
            try:
                rc, _ = self.worker.execution.run_wrapper('PROMPT', 'issue', 7, timeout_seconds=60)
            except controller_base.StallRecovered as exc:
                # Without the S7 guard the stall is recovered: the assertions below then name the wrong behaviour.
                self.fail(f'a stop or drain during the kill wait must not be recovered as a stall: {exc}')
        return rc, run, retry, fresh, tail, dead

    def assert_stall_suppressed(self, rc, run, retry, fresh, tail):
        self.assertEqual(rc, 124)
        wrapper_calls = [c.args[0][-1] for c in run.call_args_list if c.args[0][1:2] == [self.worker.state.wrapper]]
        self.assertNotIn('--interrupt-owned', wrapper_calls)
        self.assertNotIn('--retire-timed-out-root', wrapper_calls)
        tail.assert_not_called()
        retry.assert_not_called()
        self.assertTrue(self.worker.state.has_marker(), 'the marker is kept for the next pass')
        # `fresh` is deliberately not asserted here: the ordinary stopped path may request a fresh root for a
        # recovery that a drain (not the stop event) ended. That is existing behaviour, outside the stall guard.
        self.assertIsNotNone(fresh)

    def test_stop_during_the_stall_kill_wait_is_not_recovered(self):
        rc, run, retry, fresh, tail, _ = self.run_stall_during_kill_wait(stop=True)
        self.assert_stall_suppressed(rc, run, retry, fresh, tail)

    def test_drain_during_the_stall_kill_wait_is_not_recovered(self):
        rc, run, retry, fresh, tail, _ = self.run_stall_during_kill_wait(drain=True)
        self.assert_stall_suppressed(rc, run, retry, fresh, tail)

    def test_pending_request_starts_no_new_run(self):
        self.submit()
        with patch.object(m.subprocess, 'Popen') as popen, patch.object(self.worker.execution, 'memory_gate'), \
             patch.object(self.worker.state, 'quota_blocked', return_value=False), \
             patch.object(self.worker.state, 'retry') as retry:
            with self.assertRaises(controller_base.RecoveryInterrupted):
                self.worker.execution.run_wrapper('PROMPT', 'issue', 7)
        popen.assert_not_called()
        retry.assert_not_called()

    def test_transient_check_failure_is_retried_during_the_run(self):
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], start_new_session=True)
        self.addCleanup(lambda: (child.kill(), child.wait()))
        submit = self.submit

        class Proc:
            pid = child.pid
            submitted = False

            def poll(self_inner):
                if not self_inner.submitted:
                    self_inner.submitted = True
                    submit()
                return child.poll()

            def wait(self_inner, timeout=None):
                return child.wait(timeout=timeout)

        real = self.worker.mailbox.recovery_binding_matches
        outcomes = iter([m.storage.StorageError('database is locked')])

        def flaky(request):
            for exc in outcomes:
                raise exc
            return real(request)

        with patch.object(m.subprocess, 'Popen', return_value=Proc()), \
             patch.object(self.worker.execution, 'memory_gate'), patch.object(self.worker.state, 'env', return_value={}), \
             patch.object(self.worker.state, 'quota_blocked', return_value=False), \
             patch.object(self.worker.execution, 'drain_group'), \
             patch.object(self.worker.mailbox, 'recovery_binding_matches', side_effect=flaky):
            with self.assertRaises(controller_base.RecoveryInterrupted):
                self.worker.execution.run_wrapper('PROMPT', 'issue', 7, timeout_seconds=60)
        self.assertIsNotNone(child.wait(timeout=60), 'a failed check was retried, so the group was still stopped')

    def test_unremovable_entry_is_reported_once_and_never_spins(self):
        # A directory at recovery.request cannot be unlinked: one rejected result, then it is ignored until it changes.
        self.request_path().parent.mkdir(parents=True, exist_ok=True)
        self.request_path().mkdir()
        self.assertTrue(self.worker.mailbox.recovery_request_pending())
        self.worker.requests.process_recovery_request()
        self.assertTrue(self.request_path().is_dir(), 'the directory is left in place')
        first = self.result()
        self.assertEqual(first['status'], 'rejected')
        self.assertFalse(self.worker.mailbox.recovery_request_pending(), 'the same unremovable entry is not pending again')
        # A second pass does not reprocess it: the recorded result is untouched.
        with patch.object(self.worker.mailbox, 'write_recovery_result') as write, \
             patch.object(self.worker.mailbox, 'read_recovery_request') as read:
            if self.worker.mailbox.recovery_request_pending():
                self.worker.requests.process_recovery_request()
        write.assert_not_called()
        read.assert_not_called()
        self.assertEqual(self.result(), first)
        # _idle_wait does not return early for it: with a short bound it sleeps for the whole wait.
        started = time.monotonic()
        self.worker._idle_wait(1)
        self.assertGreaterEqual(time.monotonic() - started, 0.9, '_idle_wait does not wake on a stuck entry')

    def test_run_processes_a_recovery_interruption_on_the_next_pass_without_backoff(self):
        # RecoveryInterrupted leads to the next loop pass, which processes the request; no pause, no backoff, no retry.
        stop = self.worker.state.stop
        calls = []

        def interrupted_once():
            calls.append('iteration')
            self.submit()  # the operator request arrives while the wrapper runs
            raise controller_base.RecoveryInterrupted('operator recovery request')

        def process(*_a, **_k):
            calls.append('process')
            stop.set()

        with patch.object(self.worker, 'validate'), \
             patch.object(self.worker.state, 'worker_ready', return_value=0), \
             patch.object(self.worker, 'one_iteration', side_effect=interrupted_once), \
             patch.object(self.worker.requests, 'process_recovery_request', side_effect=process), \
             patch.object(self.worker.state, 'worker_pause') as pause, \
             patch.object(self.worker, '_idle_wait', side_effect=lambda s: calls.append(('wait', s))):
            self.worker.run()
        pause.assert_not_called()
        self.assertEqual(calls, ['iteration', 'process'], 'the request is processed on the next pass, with no wait')
        self.assertEqual(self.worker.state.db.load_backoff(NAME)['failures'], 0)
        self.assertEqual(self.retries(), {})


if __name__ == '__main__':
    unittest.main()
