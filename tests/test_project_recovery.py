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

import controller_db as cdb
import lifecycle as lc
import onboarding

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('recovery_controller', str(ROOT / 'autonomy-controller.py'))
m = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)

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
        cdb.register_project(self.state, NAME, REPO, self.checkout)
        cdb.register_project(self.state, 'beta', 'example-owner/beta', self.base / 'beta')
        self.worker = m.ProjectWorker({'name': NAME, 'repo': REPO, 'directory': str(self.checkout),
                                       'project_owner': 'example-owner', 'project_number': 1},
                                      {'state_dir': str(self.state), 'poll_seconds': 300,
                                       'wrapper': '/tmp/guard', 'opencode': '/tmp/opencode'},
                                      threading.Event(), threading.Lock())
        self.addCleanup(self.worker.close)
        self.worker.reconcile_legacy_workflow_issues = lambda: None
        self.started = NOW - 500
        cdb.seed_checkpoint(self.worker, {'kind': 'issue', 'number': 7, 'started': self.started, 'phase': 'code',
                                          'url': f'https://github.com/{REPO}/issues/7'})

    def submit(self, now=NOW):
        return lc.submit_project_recovery(self.target, NAME, now=now)

    def request_path(self):
        return self.state / 'projects' / NAME / lc.RECOVERY_REQUEST

    def result(self):
        return lc._read_recovery_result(self.state, NAME)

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
             patch.object(self.worker, 'observe_pending', return_value={'state': observed, 'evidence': [], 'text': ''}), \
             patch.object(self.worker, 'quota_blocked', return_value=False):
            self.worker.process_recovery_request()
        return calls

    def test_running_group_is_stopped_then_interrupted_retired_and_resumed_same_task(self):
        # A real short-lived process group stands in for the wrapper's guard; it must be gone afterwards.
        guard = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)', 'opencode-project-safe'],
                                 start_new_session=True)
        self.addCleanup(lambda: (guard.kill(), guard.wait()))
        self.seed_live_marker(guard.pid)
        cdb.seed_retry(self.worker, 'issue:7', {'failures': 3, 'until': NOW + 900, 'reason': 'OpenCode exit 1'})
        with self.worker.db.write() as tx:
            tx.set_backoff(NAME, failures=2, until=NOW + 300, reason='infra down')
        cdb.seed_recovery(self.worker, {'task': 'issue:7', 'phase': 'code', 'evidence': None, 'count': 2,
                                        'fresh_root_due': 'budget'})
        self.submit()
        calls = self.run_request()
        self.assertEqual(calls, ['--interrupt-owned', '--retire-timed-out-root'])
        self.assertIsNotNone(guard.wait(timeout=60), 'the guard process group was terminated')
        self.assertIsNone(cdb.read_marker(self.state, NAME), 'the marker is released only after a verified retire')
        cp = cdb.read_checkpoint(self.worker)
        self.assertEqual((cp['kind'], cp['number'], cp['started']), ('issue', 7, self.started))
        self.assertTrue(cp['retry_same_task'])
        self.assertEqual(self.retries(), {}, 'the task retry entry is cleared')
        self.assertEqual(self.worker.worker_ready(), 0, 'the local worker backoff is cleared')
        self.assertIsNone(self.worker.recovery_record(), 'the obsolete fresh-root/budget record is cleared')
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
        self.assertFalse(self.worker.has_marker())
        # Next pass: the retained checkpoint is still the owned task, so the worker resumes it, not another task.
        self.assertEqual(cdb.read_checkpoint(self.worker)['retry_same_task'], True)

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
                with self.worker.db.write() as tx:
                    tx.set_backoff(NAME, failures=2, until=time.time() + 3600, reason='infra down')
                self.submit()
                self.assertEqual(self.run_request(**case), expected_calls, 'the wrapper calls made, in order')
                self.assertEqual(self.result()['status'], 'failed')
                self.assertIn('checkpoint and marker kept', self.result()['message'])
                self.assertTrue(self.worker.has_marker(), 'the marker is retained when the stop is not verified')
                self.assertEqual(cdb.read_checkpoint(self.worker)['number'], 7)
                self.assertGreater(self.worker.worker_ready(), 0, 'backoff is not cleared by a failed recovery')
                self.assertFalse(self.request_path().exists())
                cdb.release_marker(self.state, NAME)  # isolate the next subtest's marker

    def test_settled_work_is_left_to_reconciliation_and_clears_only_local_retry_and_backoff(self):
        # A selection run (number 0) is unfinished work too, so it is recoverable (fix 4) and settled path (fix 5).
        cdb.clear_checkpoint(self.worker)
        cdb.seed_checkpoint(self.worker, {'kind': 'selection', 'number': 0, 'started': self.started, 'phase': 'selection',
                                          'url': ''})
        self.seed_live_marker(0, status='settled')
        cdb.seed_retry(self.worker, 'selection:0', {'failures': 1, 'until': NOW + 600, 'reason': 'x'})
        with self.worker.db.write() as tx:
            tx.set_backoff(NAME, failures=2, until=time.time() + 3600, reason='infra down')
        self.submit()
        calls = self.run_request(observed='settled')
        self.assertEqual(calls, [], 'settled work is never interrupted or retired')
        self.assertEqual(self.result()['status'], 'completed')
        self.assertIn('reconciliation takes over', self.result()['message'])
        self.assertEqual(self.retries(), {}, 'the local task retry is cleared so reconciliation is not delayed')
        self.assertEqual(self.worker.worker_ready(), 0, 'the local worker backoff is cleared')
        self.assertTrue(self.worker.has_marker(), 'the marker is left to reconciliation')
        self.assertFalse(cdb.read_checkpoint(self.worker).get('retry_same_task'),
                         'the settled path does not set retry_same_task')

    def test_isolation_other_project_marker_retries_and_request_untouched(self):
        cdb.seed_checkpoint(self.worker, {'kind': 'issue', 'number': 7, 'started': self.started, 'phase': 'code',
                                          'url': ''})
        beta = m.ProjectWorker({'name': 'beta', 'repo': 'example-owner/beta', 'directory': str(self.base / 'beta'),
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
        self.assertFalse((self.state / 'projects' / 'beta' / lc.RECOVERY_REQUEST).exists())


class WrapperInterruptionTests(RecoveryBase):
    """run_wrapper: a request stops the group through the normal termination path and unwinds without failure handling."""

    def test_request_during_run_stops_the_group_and_raises_without_retry_or_handoff(self):
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], start_new_session=True)
        self.addCleanup(lambda: (child.kill(), child.wait()))

        class Proc:
            pid = child.pid

            def poll(self_inner):
                return child.poll()

            def wait(self_inner, timeout=None):
                return child.wait(timeout=timeout)

        self.submit()  # the request exists while the wrapper runs
        with patch.object(m.subprocess, 'Popen', return_value=Proc()), \
             patch.object(self.worker, 'memory_gate'), patch.object(self.worker, 'env', return_value={}), \
             patch.object(self.worker, 'quota_blocked', return_value=False), \
             patch.object(self.worker, 'drain_group'), patch.object(self.worker, 'retry') as retry, \
             patch.object(self.worker, 'request_fresh_root') as fresh, \
             patch.object(self.worker, 'recovery_request_pending', return_value=True):
            with self.assertRaises(m.RecoveryInterrupted):
                self.worker.run_wrapper('PROMPT', 'issue', 7)
        retry.assert_not_called()
        fresh.assert_not_called()
        self.assertIsNotNone(child.wait(timeout=60), 'the wrapper group was terminated')


if __name__ == '__main__':
    unittest.main()
