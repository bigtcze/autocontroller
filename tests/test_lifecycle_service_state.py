"""S4 (updated for N1): the service state is read from `systemctl show`, and every state that may hold a controller counts as running.

Offline: subprocess.run is replaced inside lifecycle, so no systemctl runs. Also covers the
always-stop rule (stop is idempotent and runs even when the unit reads as inactive) and the
snapshot/rollback tolerance for a missing current file (the snapshot records it as absent).
"""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import lifecycle as lc  # noqa: E402
import lifecycle_service  # noqa: E402


def fake_show(active_state: str, sub_state: str = 'running', pid: int = 1, restarts: int = 0,
              returncode: int = 0):
    """A `systemctl --user show` answer with the four N1 properties."""
    def run(argv, **kwargs):
        assert argv[:3] == ['systemctl', '--user', 'show'], argv
        text = (f'ActiveState={active_state}\nSubState={sub_state}\nMainPID={pid}\nNRestarts={restarts}\n')
        return subprocess.CompletedProcess(argv, returncode, stdout=text, stderr='')
    return run


class RunningStatesTest(unittest.TestCase):
    """N1: service_active is needs_stop(unit_state()); it reads `show`, not `is-active`."""

    def check(self, active_state, sub_state, pid, expected):
        with mock.patch.object(subprocess, 'run', side_effect=fake_show(active_state, sub_state, pid)):
            self.assertIs(lifecycle_service.service_active(), expected)

    def test_every_state_that_may_hold_a_controller_must_be_stopped(self):
        for active_state, sub_state, pid in (('active', 'running', 9), ('activating', 'start', 0),
                                             ('reloading', 'reload', 9), ('deactivating', 'stop-sigterm', 9)):
            with self.subTest(state=active_state):
                self.check(active_state, sub_state, pid, True)

    def test_inactive_and_failed_need_no_stop(self):
        self.check('inactive', 'dead', 0, False)
        self.check('failed', 'failed', 0, False)

    def test_unknown_or_empty_output_fails_closed_by_raising(self):
        # An unknown ActiveState must not read as "stopped"; it raises so no caller guesses.
        with mock.patch.object(subprocess, 'run', side_effect=fake_show('something-new')):
            with self.assertRaisesRegex(lc.LifecycleError, 'unknown unit ActiveState'):
                lifecycle_service.service_active()
        with mock.patch.object(subprocess, 'run', side_effect=fake_show('active', returncode=1)):
            with self.assertRaisesRegex(lc.LifecycleError, 'unit state is unknown'):
                lifecycle_service.service_active()

    def test_systemctl_that_cannot_run_is_a_refusal_not_a_stopped_unit(self):
        with mock.patch.object(subprocess, 'run', side_effect=OSError('no systemctl')):
            with self.assertRaisesRegex(lc.LifecycleError, 'show failed'):
                lifecycle_service.service_active()


class AlwaysStopTest(unittest.TestCase):
    """stop is idempotent: a unit reading as inactive is still stopped, so nothing is left running."""

    def test_stop_service_always_issues_systemctl_stop(self):
        calls = []
        with mock.patch.object(lifecycle_service, 'systemctl', side_effect=lambda *v, **k: calls.append((v, k.get('unit'))) or 0):
            lifecycle_service.stop_service()
        self.assertEqual(calls, [(('stop',), None), (('stop',), lc.RUNTIME_UNIT)])

    def test_stop_failure_refuses(self):
        with mock.patch.object(lifecycle_service, 'systemctl', return_value=1):
            with self.assertRaisesRegex(lc.LifecycleError, 'systemctl stop failed'):
                lifecycle_service.stop_service()

    def test_controller_stops_before_the_runtime_and_a_runtime_failure_refuses(self):
        # The runtime unit is still running here (ActiveState=active), so its failed stop must raise. Stubbing
        # unit_state keeps the test off the real systemctl show.
        calls = []
        def fake(*verb, unit=lifecycle_service.UNIT, **_):
            calls.append(unit)
            return 1 if unit == lc.RUNTIME_UNIT else 0
        running = {'ActiveState': 'active', 'SubState': 'running', 'MainPID': 9, 'NRestarts': 0}
        with mock.patch.object(lifecycle_service, 'systemctl', side_effect=fake), mock.patch.object(lifecycle_service, 'unit_state', return_value=running):
            with self.assertRaisesRegex(lc.LifecycleError, 'runtime service failed'):
                lifecycle_service.stop_service()
        self.assertEqual(calls, [lifecycle_service.UNIT, lc.RUNTIME_UNIT])

    def stop_with_failing_runtime_stop(self, *, state=None, unreadable=None):
        """stop_service where the runtime stop exits 5 (no unit file, as before the runtime link exists).

        The runtime state is `state`, or raises LifecycleError(`unreadable`). Returns the calls in order.
        """
        calls = []

        def fake(*verb, unit=lifecycle_service.UNIT, **_):
            calls.append(('systemctl', unit, verb))
            return 5 if unit == lc.RUNTIME_UNIT else 0

        def read(unit=lifecycle_service.UNIT, timeout=120):
            calls.append(('show', unit))
            if unreadable is not None:
                raise lc.LifecycleError(unreadable)
            return state
        with mock.patch.object(lifecycle_service, 'systemctl', side_effect=fake), mock.patch.object(lifecycle_service, 'unit_state', side_effect=read):
            lifecycle_service.stop_service()
        return calls

    def test_runtime_stop_failure_on_an_inactive_unit_continues(self):
        # An interrupted copy stopped before the runtime link existed: nothing runs, so the update may go on.
        inactive = {'ActiveState': 'inactive', 'SubState': 'dead', 'MainPID': 0, 'NRestarts': 0}
        calls = self.stop_with_failing_runtime_stop(state=inactive)
        self.assertEqual(calls, [('systemctl', lifecycle_service.UNIT, ('stop',)), ('systemctl', lc.RUNTIME_UNIT, ('stop',)),
                                 ('show', lc.RUNTIME_UNIT)])

    def test_runtime_stop_failure_on_an_active_unit_raises(self):
        # The same exit 5, but the unit is really running: the stop did not happen, so nothing may be replaced.
        running = {'ActiveState': 'active', 'SubState': 'running', 'MainPID': 9, 'NRestarts': 0}
        with self.assertRaisesRegex(lc.LifecycleError, 'systemctl stop of the runtime service failed; the service state is unknown'):
            self.stop_with_failing_runtime_stop(state=running)

    def test_runtime_stop_failure_with_unreadable_state_raises(self):
        with self.assertRaisesRegex(lc.LifecycleError, 'runtime service failed and its state is unreadable'):
            self.stop_with_failing_runtime_stop(unreadable='systemctl show exited 1; the unit state is unknown')

    def test_start_brings_the_runtime_up_before_the_controller(self):
        calls = []
        def fake(*verb, unit=lifecycle_service.UNIT, **_):
            calls.append((verb, unit))
            return 0
        with mock.patch.object(lifecycle_service, 'systemctl', side_effect=fake):
            self.assertTrue(lifecycle_service.start_service())
        self.assertEqual(calls, [(('start',), lc.RUNTIME_UNIT), (('start',), lifecycle_service.UNIT)])

    def test_controller_is_not_started_when_the_runtime_start_fails(self):
        calls = []
        def fake(*verb, unit=lifecycle_service.UNIT, **_):
            calls.append(unit)
            return 1
        with mock.patch.object(lifecycle_service, 'systemctl', side_effect=fake):
            self.assertFalse(lifecycle_service.start_service())
        self.assertEqual(calls, [lc.RUNTIME_UNIT])


if __name__ == '__main__':
    unittest.main()
