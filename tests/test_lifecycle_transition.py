"""Version-transition gates decided before the service is stopped (issue #95 slice 4b).

JSON-only targets and schema-incompatible targets are refused before any stop, for update and rollback.
A later SQLite-to-SQLite update and rollback on a database with data leave the database bytes untouched.

Built on tests/test_lifecycle_update.Base (real release archives, fake service, virtual clock).
Nothing touches systemctl, gh, the network or real HOME.
"""
from __future__ import annotations

import sys
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import lifecycle as lc  # noqa: E402
import lifecycle_database  # noqa: E402
import lifecycle_service  # noqa: E402
import lifecycle_snapshot  # noqa: E402
import storage  # noqa: E402
from test_lifecycle_update import Base  # noqa: E402


def sqlite_storage_source(schema_rw: tuple[int, ...]) -> str:
    """A target tree's storage.py for a focused test: the real literal shape, nothing else is imported."""
    return f'SCHEMA_READ_WRITE = {schema_rw!r}\n'


class TransitionGateTest(Base):
    """Refusals decided before any stop: the JSON-only rule and the schema rule."""

    def setUp(self):
        super().setUp()
        self.install = self.world.install
        self.db = self.install / 'state' / storage.DB_NAME

    def create_db(self, version: int = 1):
        storage.create_database(self.db, origin='fresh')
        if version != storage.SCHEMA_VERSION:
            import sqlite3
            conn = sqlite3.connect(self.db)
            conn.execute(f'PRAGMA user_version = {version}')
            conn.commit()
            conn.close()

    def write_target_storage(self, tree: Path, text: str):
        tree.mkdir(parents=True, exist_ok=True)
        (tree / 'storage.py').write_text(text, encoding='utf-8')

    def drop_storage_from_previous(self):
        """Make the kept previous release a JSON-only tree: no storage.py, and not in its recorded program set."""
        previous = self.install / 'rollback' / 'previous'
        program, absent = lifecycle_snapshot.snapshot_program(previous)
        program = {**program, 'executable': tuple(n for n in program['executable'] if n != 'storage.py')}
        (previous / 'storage.py').unlink(missing_ok=True)
        lifecycle_snapshot.write_program_record(previous, program, [n for n in absent if n != 'storage.py'])

    def test_json_only_rollback_target_is_refused_before_stop_once_db_exists(self):
        self.update()
        self.create_db()
        self.drop_storage_from_previous()
        self.service.verbs.clear()
        before = self.world.text('autonomy-controller.py')
        with self.assertRaisesRegex(lc.LifecycleError, 'rollback to a JSON-only release is unsupported once SQLite '
                                                       'state is authoritative'):
            self.rollback()
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.text('autonomy-controller.py'), before)
        self.assertFalse(self.record_path().exists())

    def publish_next(self, *, storage_text: str | None = None, drop_storage: bool = False):
        """Publish a newer v1.1.0 whose storage.py is storage_text, or absent when drop_storage is set."""
        commit = self.world._commit('next', storage_text=storage_text, drop_storage=drop_storage)
        self.world.gh.publish('v1.1.0', commit)

    def test_json_only_update_target_is_refused_through_update_before_stop(self):
        self.create_db()
        self.publish_next(drop_storage=True)
        before = (self.install / 'autonomy-controller.py').read_bytes()
        with self.assertRaisesRegex(lc.LifecycleError, 'update to a JSON-only release is unsupported'):
            self.update()
        self.assertEqual(self.service.verbs, [])
        self.assertEqual((self.install / 'autonomy-controller.py').read_bytes(), before)
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertFalse(self.record_path().exists())

    def test_json_only_rollback_is_allowed_while_controller_db_is_absent(self):
        self.update()
        self.drop_storage_from_previous()
        self.assertFalse(self.db.exists())
        self.assertIn('rolled back', self.rollback())
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def create_db_while_stopping(self):
        """Make controller.db appear between the pre-stop gate and the post-stop check (#338: plain update has no drain
        sleep, so the database is created by the controller stop itself)."""
        real_stop = lifecycle_service.stop_service

        def stop(*args, **kwargs):
            if not self.db.exists():
                self.create_db(version=1)
            return real_stop(*args, **kwargs)
        return unittest.mock.patch.object(lifecycle_service, 'stop_service', stop)

    def test_database_created_during_the_drain_refuses_after_stop_and_restarts_service(self):
        # Fix 1 defence: a controller.db that appears while the controller is stopping is re-checked after the stop.
        # Start at v1.0.0 with no database; the JSON-only v1.1.0 target passes the pre-stop gate.
        self.publish_next(drop_storage=True)
        with self.create_db_while_stopping():
            with self.assertRaisesRegex(lc.LifecycleError, 'update to a JSON-only release is unsupported'):
                self.update()
        self.assertEqual(self.service.verbs, ['stop', 'start'])
        self.assertTrue(self.service.active, 'the service was active before and must be restarted')
        self.assertFalse(self.record_path().exists(), 'the record must be removed on refusal')
        self.assertEqual(self.world.tag(), 'v1.0.0', 'the refused update leaves the installed release unchanged')

    def test_post_drain_refusal_reports_a_failed_restart(self):
        self.publish_next(drop_storage=True)
        self.service.fail_start_for.add('v1.0.0')  # the restart after the refusal does not come back
        try:
            with self.create_db_while_stopping():
                with self.assertRaisesRegex(lc.LifecycleError,
                                            r'service did not restart; run `autocontroller start`') as ctx:
                    self.update()
        finally:
            self.service.fail_start_for.discard('v1.0.0')
        self.assertIn('update to a JSON-only release is unsupported', str(ctx.exception))
        self.assertFalse(self.service.active)
        self.assertFalse(self.record_path().exists(), 'the record is removed even when the restart fails')

    def test_schema_refusal_for_rollback_happens_before_stop(self):
        self.update()
        self.create_db(version=1)
        previous = self.install / 'rollback' / 'previous'
        self.write_target_storage(previous, sqlite_storage_source((2,)))
        self.service.verbs.clear()
        with self.assertRaisesRegex(lc.LifecycleError, 'rollback refused: controller.db schema 1 is not'):
            self.rollback()
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.tag(), 'v1.1.0')

    def test_schema_refusal_for_update_happens_through_update_before_stop(self):
        self.create_db(version=1)
        self.publish_next(storage_text=sqlite_storage_source((2,)))
        before = (self.install / 'autonomy-controller.py').read_bytes()
        with self.assertRaisesRegex(lc.LifecycleError, 'update refused: controller.db schema 1'):
            self.update()
        self.assertEqual(self.service.verbs, [])
        self.assertEqual((self.install / 'autonomy-controller.py').read_bytes(), before)
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertFalse(self.record_path().exists())

    def test_leftover_transition_record_refuses_update_and_rollback_before_stop(self):
        self.update()
        self.record_path().parent.mkdir(mode=0o700, exist_ok=True)
        self.record_path().write_text('{"action": "update", "phase": "staged"}')
        self.service.verbs.clear()
        for call in (self.update, self.rollback):
            with self.subTest(call=call.__name__):
                with self.assertRaisesRegex(lc.LifecycleError, 'an earlier transition did not finish; recover it with '
                                                               '`onboarding.py update --recover --install-root'):
                    call()
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.tag(), 'v1.1.0')

    def test_corrupt_controller_db_refuses_before_stop_with_a_clear_reason(self):
        self.create_db(version=1)
        self.db.write_bytes(b'not a sqlite database' * 200)
        self.service.verbs.clear()
        with self.assertRaisesRegex(lc.LifecycleError, 'controller.db unreadable .*refusing before any stop'):
            self.update()
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_ast_read_of_a_hostile_target_refuses_as_a_lifecycle_error(self):
        # An unhashable tuple element makes literal_eval raise TypeError; the read must refuse, not crash.
        self.write_target_storage(self.world.src_repo, 'SCHEMA_READ_WRITE = ({[1]: 2},)\n')
        with self.assertRaisesRegex(lc.LifecycleError, 'not a literal|not a tuple of integers'):
            lifecycle_database.target_schema_read_write(self.world.src_repo)
        self.write_target_storage(self.world.src_repo, 'SCHEMA_READ_WRITE = (1,)\x00\n')
        with self.assertRaisesRegex(lc.LifecycleError, 'unreadable'):
            lifecycle_database.target_schema_read_write(self.world.src_repo)

    def test_target_storage_read_uses_ast_and_never_executes_the_target(self):
        marker = self.world.src_repo / 'executed.txt'
        self.write_target_storage(self.world.src_repo,
                                  f"open({str(marker)!r}, 'w').write('ran')\nSCHEMA_READ_WRITE = (1,)\n")
        self.assertEqual(lifecycle_database.target_schema_read_write(self.world.src_repo), (1,))
        self.assertFalse(marker.exists(), 'the target module must never be executed')

    def test_non_literal_target_schema_refuses(self):
        self.write_target_storage(self.world.src_repo, 'SCHEMA_READ_WRITE = tuple(range(1))\n')
        with self.assertRaisesRegex(lc.LifecycleError, 'not a literal'):
            lifecycle_database.target_schema_read_write(self.world.src_repo)

    def test_missing_schema_declaration_refuses(self):
        self.write_target_storage(self.world.src_repo, 'SCHEMA_VERSION = 1\n')
        with self.assertRaisesRegex(lc.LifecycleError, 'declares no SCHEMA_READ_WRITE'):
            lifecycle_database.target_schema_read_write(self.world.src_repo)

    def test_leftover_incoming_refuses_before_stop(self):
        (self.install / 'rollback' / 'incoming').mkdir(parents=True, mode=0o700)
        with self.assertRaisesRegex(lc.LifecycleError, 'rollback/incoming exists'):
            self.update()
        self.assertEqual(self.service.verbs, [])

    def record_path(self) -> Path:
        return self.install / storage.TRANSITION_RECORD


START_SERVICE = lifecycle_service.start_service  # the real function: Base.setUp replaces it with the fake service's


class StopFailureTest(Base):
    """#127 E: a failure while the transition stops the service (before anything is installed) leaves no record. When
    the service is no longer active it is started again first; when it is still active (a drain timeout) nothing is
    started. The original exception propagates unless the start also failed."""

    def setUp(self):
        super().setUp()
        self.record_path = self.world.install / storage.TRANSITION_RECORD

    def test_keyboard_interrupt_during_the_drain_leaves_no_record_and_starts_nothing(self):
        with unittest.mock.patch.object(lifecycle_service, '_stop_after_drain', side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                self.update()
        self.assertFalse(self.record_path.exists(), 'no record may stay after an interrupted stop')
        self.assertNotIn('start', self.service.verbs, 'the still-active service is not started by the interrupt')
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_runtime_stop_failure_after_a_controller_stop_starts_the_service_and_removes_the_record(self):
        # The controller stop succeeds, the runtime stop fails: the service is then down while the install is unchanged.
        real_stop = self.service.stop

        def stop_then_fail_runtime(units=None):
            real_stop(units)  # the controller is stopped
            raise lc.LifecycleError('systemctl stop of the runtime service failed; the service state is unknown, '
                                    'nothing replaced')

        with unittest.mock.patch.object(lifecycle_service, 'stop_service', side_effect=stop_then_fail_runtime):
            with self.assertRaisesRegex(lc.LifecycleError, 'runtime service failed'):
                self.update()
        self.assertIn('start', self.service.verbs, 'the service is started again')
        self.assertTrue(self.service.active)
        self.assertFalse(self.record_path.exists(), 'no record may stay')
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_failing_start_after_a_stop_failure_names_autocontroller_start(self):
        real_stop = self.service.stop

        def stop_then_fail_runtime(units=None):
            real_stop(units)
            raise lc.LifecycleError('systemctl stop of the runtime service failed')

        self.service.fail_start_for.add('v1.0.0')
        with unittest.mock.patch.object(lifecycle_service, 'stop_service', side_effect=stop_then_fail_runtime):
            with self.assertRaisesRegex(lc.LifecycleError, 'runtime service failed; service did not restart; run '
                                                           r'`autocontroller start`') as ctx:
                self.update()
        self.assertIsInstance(ctx.exception.__cause__, lc.LifecycleError)
        self.assertFalse(self.service.active)
        self.assertFalse(self.record_path.exists(), 'no record may stay')

    def test_a_start_that_times_out_after_a_stop_failure_still_removes_the_record(self):
        # The real start_service: a systemctl timeout raises inside it, and must read as a failed start.
        real_stop = self.service.stop

        def stop_then_fail_runtime(units=None):
            real_stop(units)
            raise lc.LifecycleError('systemctl stop of the runtime service failed')

        with unittest.mock.patch.object(lifecycle_service, 'stop_service', side_effect=stop_then_fail_runtime), \
                unittest.mock.patch.object(lifecycle_service, 'start_service', START_SERVICE), \
                unittest.mock.patch.object(lifecycle_service, 'systemctl', side_effect=lc.LifecycleError('systemctl start timed out')):
            with self.assertRaisesRegex(lc.LifecycleError, 'runtime service failed; service did not restart; run '
                                                           r'`autocontroller start`'):
                self.update()
        self.assertFalse(self.record_path.exists(), 'no record may stay')

    def test_empty_message_uses_the_exception_class_name(self):
        # A runtime stop that fails with an empty message, and a start that also fails: the refusal names the class.
        class SilentStopError(lc.LifecycleError):
            def __str__(self):
                return ''

        real_stop = self.service.stop

        def stop_then_silent_failure(units=None):
            real_stop(units)
            raise SilentStopError()

        self.service.fail_start_for.add('v1.0.0')
        with unittest.mock.patch.object(lifecycle_service, 'stop_service', side_effect=stop_then_silent_failure):
            with self.assertRaisesRegex(lc.LifecycleError, r'^SilentStopError; service did not restart; run '
                                                           r'`autocontroller start`'):
                self.update()
        self.assertFalse(self.record_path.exists())


class SqliteRoundTripTest(Base):
    """A later SQLite-to-SQLite update and rollback on data: lifecycle never changes the database bytes."""

    def test_update_then_rollback_leaves_database_bytes_untouched_and_both_commit(self):
        install = self.world.install
        db = install / 'state' / storage.DB_NAME
        storage.create_database(db, origin='fresh')
        before = db.read_bytes()
        self.assertIn('v1.0.0 -> v1.1.0', self.update())
        self.assertEqual(db.read_bytes(), before, 'lifecycle must not write controller.db on update')
        self.assertIn('rolled back', self.rollback())
        self.assertEqual(db.read_bytes(), before, 'lifecycle must not write controller.db on rollback')
        self.assertEqual(self.world.tag(), 'v1.0.0')


if __name__ == '__main__':
    unittest.main()
