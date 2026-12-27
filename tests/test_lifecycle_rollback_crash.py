"""Crash at each step of the unified version transition; `recover` converges to a consistent install.

Each crash is injected into the real update/rollback by making one call raise (a BaseException, as a process
death would be, so no cleanup runs). The leftover is the one the code leaves: a record, incoming, or both.
Nothing touches systemctl, gh, the network or real HOME.
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import lifecycle as lc  # noqa: E402
import lifecycle_program  # noqa: E402
import lifecycle_service  # noqa: E402
import lifecycle_snapshot  # noqa: E402
import lifecycle_transition  # noqa: E402
import release_artifacts  # noqa: E402
import storage  # noqa: E402
from test_lifecycle_update import Base, program_state  # noqa: E402


class Boom(BaseException):
    """A simulated process death: not an Exception, so no `except Exception` cleanup runs."""


class TransitionCrashTest(Base):
    """Starts at v1.1.0 with v1.0.0 kept in rollback/previous. Each test crashes one step of a rollback."""

    def setUp(self):
        super().setUp()
        self.update()
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.install = self.world.install
        self.record = self.install / storage.TRANSITION_RECORD
        self.incoming = self.install / storage.ROLLBACK_INCOMING
        self.previous = self.install / 'rollback' / 'previous'
        self.service.verbs.clear()

    def recover(self, **extra):
        kw = {'environ': {}, 'yes': True, 'ask': lambda prompt: 'y', 'drain_timeout': 60,
              'sleep': self.world.answering_sleep, 'clock': self.world.clock, 'check': lambda: True}
        kw.update(extra)
        return lc.recover(self.install, **kw)

    def rollback(self):
        return lc.rollback(self.install, **self.world.rollback_kw())

    def crash_on_nth(self, owner, target, nth: int):
        """Raise Boom on the nth call of `target`, an attribute of the part `owner` that the code reads, then behave
        normally. The caller names the owner: a name's part is not implied by the name."""
        real = getattr(owner, target)
        seen = {'count': 0}

        def wrapper(*args, **kwargs):
            seen['count'] += 1
            if seen['count'] == nth:
                raise Boom(f'crash in {target}')
            return real(*args, **kwargs)
        return mock.patch.object(owner, target, side_effect=wrapper)

    def crash_on_write_of(self, phase: str):
        """Raise Boom on the write of a record carrying `phase`; earlier writes happen normally."""
        real = lifecycle_transition._write_transition

        def write(target, doc):
            if doc.get('phase') == phase:
                raise Boom(f'crash after writing phase={phase}')
            return real(target, doc)
        return mock.patch.object(lifecycle_transition, '_write_transition', side_effect=write)

    def names(self):
        program = lifecycle_program.current_program()
        return [*program['executable'], *program['data'], *program['dirs'], *release_artifacts.GENERATED_FILES]

    def assert_consistent_end(self, tag: str, *, staged: bool = False):
        self.assertEqual(self.world.tag(), tag)
        self.assertFalse(self.record.exists(), 'the record is removed by recover')
        self.assertFalse(self.incoming.exists(), 'incoming is removed or committed by recover')
        self.assertIsNone(storage.transition_pending(self.install))
        if staged:
            # A staged recover never consumes the kept previous store: it still holds the release before the rollback.
            self.assertTrue(self.previous.is_dir(), 'a staged recover never consumes the kept previous store')
            self.assertEqual(lc.installed_version(self.previous), 'v1.0.0')

    def test_kill_during_the_drain_recovers_to_previous_with_no_snapshot(self):
        # SIGKILL or power loss: no handler runs, so the staged record stays, with no snapshot and nothing installed.
        # The handler of the simulated crash removes the record, so the bytes on disk at that moment are put back.
        killed = {}

        def die(*args, **kwargs):
            killed['record'] = self.record.read_bytes()
            raise Boom('killed during the drain')

        with mock.patch.object(lifecycle_service, '_stop_after_drain', side_effect=die):
            with self.assertRaises(Boom):
                self.rollback()
        self.record.write_bytes(killed['record'])
        self.assertFalse(self.incoming.exists())
        self.assertIsNotNone(storage.transition_pending(self.install))
        self.recover()
        self.assert_consistent_end('v1.1.0', staged=True)

    def test_interrupt_during_the_drain_removes_the_record(self):
        # Record staged, nothing stopped yet, no snapshot. The tree must still be v1.1.0: nothing was installed.
        with mock.patch.object(lifecycle_service, '_stop_after_drain', side_effect=Boom('crash after record')):
            with self.assertRaises(Boom):
                self.rollback()
        # #127 E: a BaseException during the drain removes the record itself (nothing was stopped or installed), so
        # the controller is not left in candidate mode and recover has nothing to finish.
        self.assertFalse(self.record.exists())
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertEqual(self.service.verbs, [])
        self.assertIsNone(storage.transition_pending(self.install))
        self.assertTrue(self.previous.is_dir(), 'the kept previous store is untouched')
        self.assertEqual(lc.installed_version(self.previous), 'v1.0.0')

    def test_crash_after_snapshot_recovers_to_previous_version(self):
        # incoming holds v1.1.0; the install was not yet touched.
        with self.crash_on_nth(lifecycle_program, 'install_program_files', 1):
            with self.assertRaises(Boom):
                self.rollback()
        self.assertTrue(self.incoming.exists())
        self.recover()
        self.assert_consistent_end('v1.1.0', staged=True)

    def test_crash_after_install_recovers_to_previous_version(self):
        # Install already holds v1.0.0; the prune did not run. Restore from incoming, verify, clear.
        with self.crash_on_nth(lifecycle_program, '_prune', 1):
            with self.assertRaises(Boom):
                self.rollback()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.recover()
        self.assert_consistent_end('v1.1.0', staged=True)

    def test_crash_after_verify_before_commit_recovers_to_previous_version(self):
        # Health passed, but the process died before the committing record: staged record, incoming present.
        with self.crash_on_write_of('committing'):
            with self.assertRaises(Boom):
                self.rollback()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertTrue(self.record.exists())
        self.recover()
        self.assert_consistent_end('v1.1.0', staged=True)

    def test_crash_after_committing_record_converges_to_target(self):
        # phase=committing written, commit_swap not yet done. The target is installed: keep it, finish the store.
        with mock.patch.object(lifecycle_snapshot, 'commit_swap', side_effect=Boom('crash before commit_swap')):
            with self.assertRaises(Boom):
                self.rollback()
        self.assertIn('"phase": "committing"', self.record.read_text())
        self.recover()
        self.assert_consistent_end('v1.0.0')
        self.assertTrue((self.previous / 'VERSION').exists())

    def test_crash_inside_commit_swap_during_the_move_into_previous_converges(self):
        # Health passed and phase=committing is recorded; os.replace(incoming -> previous) dies after previous
        # was removed, so the release store is incomplete. Recover finishes the move.
        real_replace = os.replace

        def replace(src, dst, *args, **kwargs):
            if str(dst).endswith(os.path.join('rollback', 'previous')):
                raise Boom('crash inside commit_swap os.replace')
            return real_replace(src, dst, *args, **kwargs)
        with mock.patch.object(os, 'replace', side_effect=replace):
            with self.assertRaises(Boom):
                self.rollback()
        self.assertIn('"phase": "committing"', self.record.read_text())
        self.assertTrue(self.incoming.exists())
        self.recover()
        self.assert_consistent_end('v1.0.0')
        self.assertEqual(lc.installed_version(self.previous), 'v1.1.0')

    def test_crash_after_commit_swap_before_record_removed_converges_to_target(self):
        # commit_swap done (incoming is now previous); history and the record removal did not run.
        def crash_at_history(target, entry):
            raise Boom('crash after commit_swap, before history')
        with mock.patch.object(lifecycle_transition, 'append_history', side_effect=crash_at_history):
            with self.assertRaises(Boom):
                self.rollback()
        self.assertFalse(self.incoming.exists())
        self.assertTrue(self.record.exists())
        self.recover()
        self.assert_consistent_end('v1.0.0')

    def test_crash_during_restore_keeps_record_and_a_retry_converges(self):
        # Health fails; the restore step dies after abort_swap started. A retry from the record converges.
        with mock.patch.object(lifecycle_service, 'verified', return_value=False):
            with mock.patch.object(lifecycle_snapshot, 'abort_swap', side_effect=Boom('crash in restore')):
                with self.assertRaises(Boom):
                    self.rollback()
        self.assertTrue(self.record.exists())
        self.recover()
        self.assert_consistent_end('v1.1.0', staged=True)

    def test_recovery_history_records_from_and_to_of_the_interrupted_transition(self):
        with self.crash_on_nth(lifecycle_program, 'install_program_files', 1):
            with self.assertRaises(Boom):
                self.rollback()
        self.recover()
        entry = self.history()[-1]
        self.assertEqual(entry['result'], 'recovered')
        self.assertEqual(entry['from'], 'v1.1.0')
        self.assertEqual(entry['to'], 'v1.0.0')

    def test_exception_in_forward_step_restores_the_current_release_and_reraises(self):
        names = self.names()
        before = program_state(self.install, names)
        real = lifecycle_program._prune
        seen = {'count': 0}

        def prune(*args, **kwargs):
            seen['count'] += 1
            if seen['count'] == 1:
                raise RuntimeError('forward prune failed')
            return real(*args, **kwargs)
        with mock.patch.object(lifecycle_program, '_prune', side_effect=prune):
            with self.assertRaises(RuntimeError):
                self.rollback()
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertEqual(program_state(self.install, names), before)
        self.assertFalse(self.record.exists())
        self.assertFalse(self.incoming.exists())
        self.assertTrue(self.previous.is_dir(), 'the kept previous store is untouched by a failed rollback')
        self.assertEqual(lc.installed_version(self.previous), 'v1.0.0')
        self.assertEqual(seen['count'], 2, 'the forward prune runs once, then the exception-path restore prunes')
        self.assertEqual(self.history()[-1]['action'], 'update', 'a refused rollback records no rollback history')

    def test_failed_install_restarts_a_running_service_and_removes_the_record(self):
        # One-shot: abort_swap also calls install_program_files to restore, and that restore must succeed.
        self.service.active = True
        real = lifecycle_program.install_program_files
        calls = {'count': 0}

        def fail_once(*args, **kwargs):
            calls['count'] += 1
            if calls['count'] == 1:
                raise RuntimeError('disk full mid-install')
            return real(*args, **kwargs)
        with mock.patch.object(lifecycle_program, 'install_program_files', side_effect=fail_once):
            with self.assertRaises(RuntimeError):
                self.rollback()
        self.assertEqual(self.service.verbs[-1], 'start', 'a running service is started again after a failed install')
        self.assertTrue(self.service.active)
        self.assertFalse(self.record.exists())
        self.assertFalse(self.incoming.exists())
        self.assertEqual(self.world.tag(), 'v1.1.0')

    def test_failed_snapshot_restarts_a_running_service_and_removes_the_record(self):
        self.service.active = True
        with mock.patch.object(lifecycle_snapshot, 'snapshot', side_effect=RuntimeError('snapshot failed')):
            with self.assertRaises(RuntimeError):
                self.rollback()
        self.assertEqual(self.service.verbs[-1], 'start')
        self.assertFalse(self.record.exists())
        self.assertFalse(self.incoming.exists())
        self.assertEqual(self.world.tag(), 'v1.1.0')

    def test_failed_record_write_refuses_without_stopping_and_leaves_no_record(self):
        # A failed record write happens before stop: nothing is stopped, and no record stays behind.
        with mock.patch.object(lifecycle_transition, '_write_transition', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.rollback()
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.tag(), 'v1.1.0')


if __name__ == '__main__':
    unittest.main()
