"""#127 V2 sub-slice 2c: state restore on failed qualification, rollback --restore-state, and the recover rules.

Built on tests/test_lifecycle_update.Base (real release archives, FakeService, virtual clock). Nothing touches systemctl,
the network, the real HOME or the real user unit dir. Copy contents and exclusions are covered by test_state_copy.py.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import lifecycle as lc  # noqa: E402
import lifecycle_base  # noqa: E402
import lifecycle_database  # noqa: E402
import lifecycle_program  # noqa: E402
import lifecycle_snapshot  # noqa: E402
import shutil  # noqa: E402
import storage  # noqa: E402
from test_lifecycle_update import Base  # noqa: E402


def tree_snapshot(root: Path) -> dict:
    """Every entry under root (path -> kind and content or link target), without following symlinks. A refusal that
    changed nothing leaves this equal to the snapshot taken before it."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            rel = path.relative_to(root).as_posix()
            if path.is_symlink():
                out[rel] = ('link', os.readlink(path))
            elif path.is_dir():
                out[rel] = ('dir',)
            else:
                out[rel] = ('file', path.read_bytes())
    return out


class StateBase(Base):
    """A v1.0.0 install with controller state; helpers to set the database schema and read it back."""

    def setUp(self):
        super().setUp()
        install = self.world.install
        self.db = install / 'state' / storage.DB_NAME
        storage.create_database(self.db, origin='fresh')
        (install / 'state' / 'marker.json').write_text('{"before": true}\n', encoding='utf-8')
        self.service.verbs.clear()

    def set_schema(self, version: int):
        conn = sqlite3.connect(self.db)
        conn.execute(f'PRAGMA user_version = {version}')
        conn.commit()
        conn.close()

    def db_version(self) -> int:
        return lifecycle_database.current_schema_version(self.world.install)

    def previous(self) -> Path:
        return self.world.install / 'rollback' / 'previous'

    def write_previous_storage(self, schema_rw: tuple[int, ...]):
        """The previous release reads only these schemas (its storage.py is what the gate reads)."""
        (self.previous() / 'storage.py').write_text(f'SCHEMA_READ_WRITE = {schema_rw!r}\n', encoding='utf-8')

    def marker(self) -> str:
        return (self.world.install / 'state' / 'marker.json').read_text(encoding='utf-8')


class TransitionGuardsTest(StateBase):
    """Decisions 2 and 3: the copy's space is checked before any stop, and an unknown link refuses before install."""

    def test_insufficient_space_refuses_before_any_stop_and_changes_nothing(self):
        import state_copy as sc
        before_tag = self.world.tag()
        with unittest.mock.patch.object(sc, '_disk_free', return_value=0):
            with self.assertRaisesRegex(lc.LifecycleError, 'refused before any stop: .*not enough free space'):
                self.update()
        self.assertEqual(self.service.verbs, [], 'nothing may be stopped')
        self.assertEqual(self.world.tag(), before_tag)
        self.assertEqual(self.marker(), '{"before": true}\n')
        self.assertFalse((self.world.install / storage.ROLLBACK_INCOMING).exists())

    def test_symlink_in_state_refuses_before_install_and_restores_the_service(self):
        (self.world.install / 'state' / 'stray-link').symlink_to(self.world.install / 'config.json')
        before_tag = self.world.tag()
        with self.assertRaisesRegex(lc.LifecycleError, 'is a symlink'):
            self.update()
        self.assertEqual(self.world.tag(), before_tag, 'the program files were not replaced')
        self.assertFalse((self.world.install / storage.ROLLBACK_INCOMING).exists())
        self.assertTrue(self.service.active, 'the service that ran is started again')


class FailedQualificationRestoresStateTest(StateBase):
    """A failed qualification restores the state from the complete copy before the restore verification."""

    def test_failed_health_restores_state_before_restore_verification(self):
        seen = {}

        def check():
            if self.world.tag() == 'v1.1.0':
                # The new release fails its check. Its own run has already changed the state the copy holds.
                self.set_schema(9)
                (self.world.install / 'state' / 'marker.json').write_text('{"before": false}\n', encoding='utf-8')
                return False
            # The restore verification: the state must be the copied state, not the mutated one.
            seen['version'] = self.db_version()
            seen['marker'] = self.marker()
            return True

        with self.assertRaisesRegex(lc.LifecycleError, 'restored and running'):
            self.update(check=check)  # the one update from v1.0.0: its copy holds the state before the new code ran
        self.assertEqual(seen['version'], storage.SCHEMA_VERSION, 'the database is back at the copied schema')
        self.assertEqual(seen['marker'], '{"before": true}\n')
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertTrue(self.service.active)


class UnrestorableCopyTest(StateBase):
    """An unrestorable copy after a failed qualification leaves the service stopped and the record kept."""

    def test_incomplete_copy_after_failed_qualification_keeps_record_and_stops_service(self):
        def check():
            if self.world.tag() == 'v1.1.0':
                # The copy is damaged before the restore: COMPLETE is there but a listed file is gone.
                (self.world.install / 'rollback' / 'incoming' / 'STATE' / 'marker.json').unlink()
                return False
            return True

        with self.assertRaisesRegex(lc.LifecycleError, 'could not be restored from the copy'):
            self.update(check=check)
        self.assertFalse(self.service.active, 'the service stays stopped')
        self.assertTrue((self.world.install / storage.TRANSITION_RECORD).exists(), 'the record is kept for recover')

    def test_unreadable_snapshot_after_failed_qualification_names_the_reason_and_keeps_the_record(self):
        # L3: the failed-health path reads the incoming snapshot's state fields. A malformed record must raise a
        # LifecycleError that names the failed update and its reason, and says the service stayed stopped.
        def check():
            if self.world.tag() == 'v1.1.0':
                record = self.world.install / storage.ROLLBACK_INCOMING / lc.SNAPSHOT_RECORD
                doc = json.loads(record.read_text(encoding='utf-8'))
                doc['state_copy'] = 'yes'  # not a bool: snapshot_state refuses it
                record.write_text(json.dumps(doc), encoding='utf-8')
                return False
            return True

        with self.assertRaisesRegex(lc.LifecycleError, r'failed update \(--check failed\), and its snapshot could not be '
                                                      r'read') as ctx:
            self.update(check=check)
        self.assertIn('service was left stopped', str(ctx.exception))
        self.assertFalse(self.service.active)
        self.assertTrue((self.world.install / storage.TRANSITION_RECORD).exists(), 'the record is kept for recover')

    def test_rollback_restore_state_refused_pre_stop_when_snapshot_claims_a_copy_it_lacks(self):
        self.set_schema(1)
        self.update()
        self.service.verbs.clear()
        self.set_schema(2)
        self.write_previous_storage((1,))
        (self.previous() / 'STATE' / 'COMPLETE').unlink()
        with self.assertRaisesRegex(lc.LifecycleError, 'not complete'):
            self.rollback(restore_state=True)
        self.assertEqual(self.service.verbs, [], 'nothing may be stopped')
        self.assertEqual(self.world.tag(), 'v1.1.0')


class FailedUpdateRemovesCreatedDatabaseTest(StateBase):
    """A database the failed new release created after the copy is removed by the restore."""

    def test_failed_update_removes_a_database_the_new_release_created(self):
        created = self.world.install / 'state' / 'created-by-new-release.db'

        def check():
            if self.world.tag() == 'v1.1.0':
                storage.create_database(created, origin='fresh')
                return False
            return True

        with self.assertRaisesRegex(lc.LifecycleError, 'restored and running'):
            self.update(check=check)
        self.assertFalse(created.exists(), 'a database created after the copy is removed')
        self.assertEqual(self.world.tag(), 'v1.0.0')


class SameSchemaRollbackTest(StateBase):
    """A previous release that reads the current schema swaps the program files only; state is kept."""

    def test_same_schema_rollback_keeps_current_state(self):
        self.update()
        (self.world.install / 'state' / 'marker.json').write_text('{"after_update": true}\n', encoding='utf-8')
        self.rollback()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertEqual(self.marker(), '{"after_update": true}\n',
                         'a rollback without --restore-state never changes the state')


class CrossSchemaRollbackTest(StateBase):
    """A previous release that cannot read the current schema is refused unless --restore-state is given."""

    def setUp(self):
        super().setUp()
        self.set_schema(1)  # the previous release's own schema: its state copy holds schema 1
        self.update()
        self.service.verbs.clear()
        self.set_schema(2)  # the current release migrated the database
        self.write_previous_storage((1,))
        self.assertEqual(self.db_version(), 2)

    def test_a_refused_rollback_keeps_a_leftover_legacy_request(self):
        # #127 V2 2d item 6: the request is removed only once the rollback passes its refusals, so a refusal keeps it.
        import lifecycle_legacy
        lifecycle_legacy.write_legacy_request(self.world.install, 'a1b2c3d4e5f60718', [
            {'name': 'alpha', 'execution_id': 1, 'session_id': 'ses_a', 'started_at': 1000.0}])
        with self.assertRaisesRegex(lc.LifecycleError, 'rollback refused: controller.db schema 2'):
            self.rollback()
        self.assertTrue((self.world.state_dir / lifecycle_legacy.LEGACY_RETIRE_REQUEST).exists(),
                        'a refused rollback must leave the request in place')

    def test_refused_without_flag_and_the_message_names_the_flag(self):
        with self.assertRaisesRegex(lc.LifecycleError, 'rollback refused: controller.db schema 2') as ctx:
            self.rollback()
        self.assertIn('--restore-state', str(ctx.exception))
        self.assertEqual(self.service.verbs, [], 'nothing may be stopped')
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertEqual(self.db_version(), 2)

    def test_with_flag_restores_the_previous_state_and_program(self):
        self.rollback(restore_state=True)
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertEqual(self.db_version(), 1, 'the previous release\'s database is back')
        self.assertEqual(self.marker(), '{"before": true}\n')

    def test_with_flag_refused_before_any_stop_when_previous_kept_no_copy(self):
        doc_path = self.previous() / lc.SNAPSHOT_RECORD
        doc = json.loads(doc_path.read_text(encoding='utf-8'))
        for key in ('state_copy', 'state_created_at', 'state_db_schema'):
            doc.pop(key, None)  # the older record form: no state copy
        doc_path.write_text(json.dumps(doc), encoding='utf-8')
        with self.assertRaisesRegex(lc.LifecycleError, 'kept no controller state copy'):
            self.rollback(restore_state=True)
        self.assertEqual(self.service.verbs, [], 'nothing may be stopped')
        self.assertEqual(self.world.tag(), 'v1.1.0')

    def test_without_flag_the_refusal_says_no_copy_when_previous_kept_none(self):
        doc_path = self.previous() / lc.SNAPSHOT_RECORD
        doc = json.loads(doc_path.read_text(encoding='utf-8'))
        doc['state_copy'] = False
        doc_path.write_text(json.dumps(doc), encoding='utf-8')
        with self.assertRaisesRegex(lc.LifecycleError, 'cannot apply') as ctx:
            self.rollback()
        self.assertIn('--restore-state', str(ctx.exception))
        self.assertEqual(self.service.verbs, [])


class FailedRollbackRestoresCurrentStateTest(StateBase):
    """A rollback --restore-state whose restored release fails its check gets the current state back."""

    def test_failed_restore_state_rollback_restores_the_current_state(self):
        self.set_schema(1)
        self.update()
        self.service.verbs.clear()
        self.set_schema(2)
        self.write_previous_storage((1,))
        with self.assertRaisesRegex(lc.LifecycleError, 'rollback to v1.0.0 failed its health check'):
            self.rollback(restore_state=True, check=lambda: False)
        self.assertEqual(self.db_version(), 2, 'the current state is back after the failed rollback')
        self.assertEqual(self.world.tag(), 'v1.1.0')


class RecoverStateRulesTest(StateBase):
    """A staged transition restores a complete copy with the program files; an incomplete one is refused
    (#127 R1), never discarded."""

    def setUp(self):
        super().setUp()
        self.update()
        self.service.verbs.clear()
        self.record = self.world.install / storage.TRANSITION_RECORD
        self.incoming = self.world.install / storage.ROLLBACK_INCOMING

    def interrupt_rollback_after_install(self):
        """Crash after the copy and the install: incoming holds v1.1.0 and its state copy; the install has v1.0.0."""
        install = self.world.install
        prev_program, prev_absent = lifecycle_snapshot.snapshot_program(self.previous())
        sc = lifecycle_snapshot._state_copy_module()
        lifecycle_snapshot.snapshot(install, self.incoming, lc.installed_program(install), state_entries=sc.plan(install))
        lifecycle_program.install_program_files(self.previous(), install, prev_program, prev_absent)
        self.record.parent.mkdir(mode=0o700, exist_ok=True)
        self.record.write_text(json.dumps({'id': 'x', 'action': 'rollback', 'from': 'v1.1.0', 'to': 'v1.0.0',
                                           'service_active': True, 'phase': 'staged', 'created_at': 1}))
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def recover(self):
        return lc.recover(self.world.install, environ={}, yes=True, ask=lambda prompt: 'y', drain_timeout=60,
                          sleep=self.world.answering_sleep, clock=self.world.clock, check=lambda: True)

    def test_staged_with_complete_copy_restores_state_and_program_files(self):
        self.interrupt_rollback_after_install()
        (self.world.install / 'state' / 'marker.json').write_text('{"half_written": true}\n', encoding='utf-8')
        self.assertIn('recovered', self.recover())
        # A staged rollback recovers to the tree it was undoing (v1.1.0), with its state copy put back.
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertEqual(self.marker(), '{"before": true}\n', 'a complete copy restores the state')
        self.assertFalse(self.incoming.exists())
        self.assertFalse(self.record.exists())

    def test_staged_with_incomplete_copy_refuses_before_any_stop(self):
        # #127 R1: a flagged snapshot whose copy is incomplete is refused, never discarded. Nothing is stopped or changed.
        self.interrupt_rollback_after_install()
        (self.incoming / 'STATE' / 'COMPLETE').unlink()
        (self.world.install / 'state' / 'marker.json').write_text('{"half_written": true}\n', encoding='utf-8')
        with self.assertRaisesRegex(lc.LifecycleError, 'records a state copy but the copy at .* is not complete') as ctx:
            self.recover()
        self.assertIn('nothing was stopped or changed', str(ctx.exception))
        self.assertIn(str(self.incoming / 'STATE'), str(ctx.exception), 'the message names the copy path')
        self.assertEqual(self.service.verbs, [], 'nothing may be stopped')
        self.assertEqual(self.world.tag(), 'v1.0.0', 'the install still holds the interrupted rollback')
        self.assertEqual(self.marker(), '{"half_written": true}\n', 'the state is untouched')
        self.assertTrue(self.incoming.exists(), 'incoming is kept for the operator')
        self.assertTrue(self.record.exists(), 'the transition record is kept')

    def test_cross_schema_complete_copy_is_restored_by_recover_not_refused(self):
        # H2: the copy holds schema 1 (taken before the migration). The live DB is at a schema no release reads, so a
        # gate on the live DB refuses; recover must gate the copy instead and restore it with the program files.
        self.set_schema(1)
        self.interrupt_rollback_after_install()
        self.set_schema(99)
        self.assertEqual(self.db_version(), 99)
        self.assertIn('recovered', self.recover())
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertEqual(self.db_version(), 1, 'the copied schema is back before the service starts')

    def test_recover_gates_the_copy_database_not_the_snapshot_record(self):
        # N2: the gate reads the copy's own controller.db. A SNAPSHOT that claims a readable schema over a copy whose
        # database is schema 99 (which no release reads) is refused; so is a copy database that cannot be read at all.
        self.set_schema(99)
        self.interrupt_rollback_after_install()  # the snapshot records state_db_schema 99 from the live DB
        copy_db = self.incoming / 'STATE' / 'controller.db'
        self.assertEqual(sqlite3.connect(copy_db).execute('PRAGMA user_version').fetchone()[0], 99)
        doc_path = self.incoming / lc.SNAPSHOT_RECORD
        doc = json.loads(doc_path.read_text(encoding='utf-8'))
        doc['state_db_schema'] = 1  # the record now disagrees with the copy
        doc_path.write_text(json.dumps(doc), encoding='utf-8')
        with self.assertRaisesRegex(lc.LifecycleError, "recover refused: the state copy's controller.db is schema 99 "
                                                      "but its snapshot records 1"):
            self.recover()
        self.assertEqual(self.service.verbs, [], 'nothing may be stopped')
        self.assertTrue(self.record.exists() and self.incoming.exists())
        copy_db.write_bytes(b'not a database')  # an unreadable copy database
        with self.assertRaisesRegex(lc.LifecycleError, "cannot read the state copy's controller.db"):
            self.recover()
        self.assertEqual(self.service.verbs, [], 'nothing may be stopped')
        copy_db.unlink()  # the manifest still lists controller.db, while the snapshot records schema 1
        # #127 G1: the copy is missing a file its manifest lists, so the preflight refuses before any stop, naming it.
        # (The gate's own "absent" message is reached only when the manifest omits controller.db.)
        with self.assertRaisesRegex(lc.LifecycleError, 'records a state copy but the copy at .* is not complete') as ctx:
            self.recover()
        self.assertIn('controller.db', str(ctx.exception))
        self.assertEqual(self.service.verbs, [], 'nothing may be stopped')

    def test_recover_refuses_a_copy_whose_manifest_omits_controller_db_while_the_snapshot_records_a_schema(self):
        # G: the copy's MANIFEST omits controller.db (from files and dbs, and the file is removed), so the copy is
        # complete by its own list, but the snapshot records a schema. The gate reads the copy's database: it is
        # absent, which refuses before any stop. This is the one case where the "absent" message is reached.
        self.set_schema(1)
        self.interrupt_rollback_after_install()
        copy = self.incoming / 'STATE'
        manifest_path = copy / lifecycle_snapshot._state_copy_module().MANIFEST
        doc = json.loads(manifest_path.read_text(encoding='utf-8'))
        doc['files'] = [rec for rec in doc['files'] if rec['path'] != 'controller.db']
        doc['dbs'] = [name for name in doc['dbs'] if name != 'controller.db']
        manifest_path.write_text(json.dumps(doc), encoding='utf-8')
        (copy / 'controller.db').unlink()
        with self.assertRaisesRegex(lc.LifecycleError, "recover refused: the state copy's controller.db is absent but "
                                                       "its snapshot records 1"):
            self.recover()
        self.assertEqual(self.service.verbs, [], 'nothing may be stopped')
        self.assertTrue(self.record.exists() and self.incoming.exists())

    def test_bare_incoming_without_a_record_restores_program_files_only(self):
        # M2: no transition record: the leftover incoming is program files only. Its state copy is never restored.
        prev_program, prev_absent = lifecycle_snapshot.snapshot_program(self.previous())
        lifecycle_snapshot.snapshot(self.world.install, self.incoming, lc.installed_program(self.world.install),
                    state_entries=lifecycle_snapshot._state_copy_module().plan(self.world.install))
        lifecycle_program.install_program_files(self.previous(), self.world.install, prev_program, prev_absent)
        (self.world.install / 'state' / 'marker.json').write_text('{"half_written": true}\n', encoding='utf-8')
        self.assertIn('recovered', self.recover())
        self.assertEqual(self.marker(), '{"half_written": true}\n', 'a bare incoming never restores state')

    def test_recover_refuses_a_loaded_transient_unit_before_any_stop(self):
        # M3: recover stops the controller, so a web-started apply or onboarding run refuses it first.
        self.interrupt_rollback_after_install()
        self.world.transient_states[f'{lc.APPLY_UNIT}.service'] = 'active'
        self.service.verbs.clear()
        with self.assertRaisesRegex(lc.LifecycleError, 'recover refused: autocontroller-apply.service is active'):
            self.recover()
        self.assertEqual(self.service.verbs, [], 'nothing may be stopped')
        self.assertTrue(self.record.exists(), 'the transition record is kept')
        self.assertTrue(self.incoming.exists(), 'the snapshot is kept')

    def test_committing_never_restores_state(self):
        self.record.parent.mkdir(mode=0o700, exist_ok=True)
        self.record.write_text(json.dumps({'id': 'x', 'action': 'update', 'from': 'v1.0.0', 'to': 'v1.1.0',
                                           'service_active': False, 'phase': 'committing', 'created_at': 1}))
        self.service.active = False
        (self.world.install / 'state' / 'marker.json').write_text('{"after_update": true}\n', encoding='utf-8')
        lc.recover(self.world.install, environ={}, yes=True, ask=lambda prompt: 'y', drain_timeout=60,
                   sleep=self.world.answering_sleep, clock=self.world.clock)
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertEqual(self.marker(), '{"after_update": true}\n', 'a committed transition keeps the state it produced')
        self.assertFalse(self.record.exists())


class PreStopCopyCheckRecoverTest(StateBase):
    """#127 G1: recover refuses before any stop when a copied file is gone from an otherwise complete copy, or when a
    restore destination passes through a symlink. Nothing is stopped, and the install, the incoming copy and the
    record are left exactly as they were."""

    def setUp(self):
        super().setUp()
        self.update()
        self.service.verbs.clear()
        self.record = self.world.install / storage.TRANSITION_RECORD
        self.incoming = self.world.install / storage.ROLLBACK_INCOMING

    def recover(self):
        return lc.recover(self.world.install, environ={}, yes=True, ask=lambda prompt: 'y', drain_timeout=60,
                          sleep=self.world.answering_sleep, clock=self.world.clock, check=lambda: True)

    def test_missing_copied_file_refuses_before_any_stop_and_changes_nothing(self):
        RecoverStateRulesTest.interrupt_rollback_after_install(self)
        (self.incoming / 'STATE' / 'marker.json').unlink()  # COMPLETE and the manifest are intact; one file is gone
        before = tree_snapshot(self.world.install)
        with self.assertRaisesRegex(lc.LifecycleError, 'records a state copy but the copy at .* is not complete') as ctx:
            self.recover()
        self.assertIn('marker.json', str(ctx.exception))
        self.assertEqual(self.service.verbs, [], 'nothing may be stopped')
        self.assertEqual(tree_snapshot(self.world.install), before,
                         'incoming, the record, the state and the program files are untouched')

    def test_destination_behind_a_symlink_refuses_before_any_stop_and_changes_nothing(self):
        RecoverStateRulesTest.interrupt_rollback_after_install(self)
        marker = self.world.install / 'state' / 'marker.json'
        with tempfile.TemporaryDirectory() as outside_dir:
            outside = Path(outside_dir) / 'elsewhere.json'
            outside.write_text('outside the install\n', encoding='utf-8')
            marker.unlink()
            marker.symlink_to(outside)
            before = tree_snapshot(self.world.install)
            with self.assertRaisesRegex(lc.LifecycleError, 'cannot be restored into the install') as ctx:
                self.recover()
            self.assertIn('symlink', str(ctx.exception))
            self.assertEqual(self.service.verbs, [], 'nothing may be stopped')
            self.assertEqual(tree_snapshot(self.world.install), before)
            self.assertEqual(outside.read_text(encoding='utf-8'), 'outside the install\n')


class PreStopCopyCheckRollbackTest(StateBase):
    """#127 G1: rollback --restore-state refuses before any stop on the same two conditions as recover."""

    def setUp(self):
        super().setUp()
        self.set_schema(1)
        self.update()
        self.service.verbs.clear()
        self.set_schema(2)
        self.write_previous_storage((1,))

    def test_missing_copied_file_refuses_before_any_stop_and_changes_nothing(self):
        (self.previous() / 'STATE' / 'marker.json').unlink()  # the previous release's copy: one file gone
        before = tree_snapshot(self.world.install)
        with self.assertRaisesRegex(lc.LifecycleError, 'records a state copy but the copy at .* is not complete'):
            self.rollback(restore_state=True)
        self.assertEqual(self.service.verbs, [], 'nothing may be stopped')
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertEqual(tree_snapshot(self.world.install), before,
                         'the previous release, the state and the program files are untouched')

    def test_destination_behind_a_symlink_refuses_before_any_stop_and_changes_nothing(self):
        marker = self.world.install / 'state' / 'marker.json'
        with tempfile.TemporaryDirectory() as outside_dir:
            outside = Path(outside_dir) / 'elsewhere.json'
            outside.write_text('outside the install\n', encoding='utf-8')
            marker.unlink()
            marker.symlink_to(outside)
            before = tree_snapshot(self.world.install)
            with self.assertRaisesRegex(lc.LifecycleError, 'cannot be restored into the install') as ctx:
                self.rollback(restore_state=True)
            self.assertIn('symlink', str(ctx.exception))
            self.assertEqual(self.service.verbs, [], 'nothing may be stopped')
            self.assertEqual(self.world.tag(), 'v1.1.0')
            self.assertEqual(tree_snapshot(self.world.install), before)
            self.assertEqual(outside.read_text(encoding='utf-8'), 'outside the install\n')


class ThirdPartyLinkRecoverTest(StateBase):
    """#127 B2: a third-party file that became a symlink after the copy does not block recover, and an OSError during
    the restore is re-raised as the lifecycle's own refusal, with the recovery text."""

    def setUp(self):
        super().setUp()
        self.update()
        self.service.verbs.clear()
        self.record = self.world.install / storage.TRANSITION_RECORD
        self.incoming = self.world.install / storage.ROLLBACK_INCOMING
        self.marker_dir = self.world.install / 'state' / 'runtime' / 'home'
        self.marker_dir.mkdir(parents=True)
        (self.marker_dir / 'tool.txt').write_text('copied\n', encoding='utf-8')

    def recover(self):
        return lc.recover(self.world.install, environ={}, yes=True, ask=lambda prompt: 'y', drain_timeout=60,
                          sleep=self.world.answering_sleep, clock=self.world.clock, check=lambda: True)

    def test_recover_completes_when_a_third_party_file_became_a_symlink(self):
        RecoverStateRulesTest.interrupt_rollback_after_install(self)
        # The interrupted rollback's snapshot holds the third-party tool file; it is now a link to an outside file.
        outside = self.world.install.parent / 'outside.txt'
        outside.write_text('outside\n', encoding='utf-8')
        (self.marker_dir / 'tool.txt').unlink(missing_ok=True)
        os.symlink(outside, self.marker_dir / 'tool.txt')
        self.assertIn('recovered', self.recover())
        self.assertFalse((self.marker_dir / 'tool.txt').is_symlink())
        self.assertEqual((self.marker_dir / 'tool.txt').read_text(encoding='utf-8'), 'copied\n')
        self.assertEqual(outside.read_text(encoding='utf-8'), 'outside\n', 'the link target is never touched')
        self.assertFalse(self.record.exists())

    def test_os_error_during_restore_is_a_lifecycle_error_with_the_recovery_text(self):
        RecoverStateRulesTest.interrupt_rollback_after_install(self)
        import state_copy as sc
        with unittest.mock.patch.object(sc, 'restore', side_effect=PermissionError(13, 'denied', 'x')):
            with self.assertRaisesRegex(lc.LifecycleError, 'recover could not restore the controller state') as ctx:
                self.recover()
        self.assertIn('transition record kept', str(ctx.exception))
        self.assertIn('denied', str(ctx.exception))
        self.assertFalse(self.service.active, 'the service stays stopped')
        self.assertTrue(self.record.exists(), 'the record is kept for recover')


class ReadOnlyDirectoryRemovalTest(StateBase):
    """#127 A: a read-only (0555) non-empty directory must not block deletion. A failed update restores and restarts the
    service; a second update deletes rollback/previous; recover deletes a leftover incoming.done holding one. A symlink
    to a directory outside the tree keeps its target's mode and contents. A failing discard warns and recover completes.
    Cleanup restores the owner permission on every 0555 directory before the temporary tree is removed."""

    def setUp(self):
        super().setUp()
        self.addCleanup(self._restore_modes)
        self.record = self.world.install / storage.TRANSITION_RECORD
        self.incoming = self.world.install / storage.ROLLBACK_INCOMING

    def _restore_modes(self):
        for dirpath, _dirnames, _filenames in os.walk(self.world.install.parent, followlinks=False):
            if not os.path.islink(dirpath):
                os.chmod(dirpath, 0o700)

    def recover(self):
        return lc.recover(self.world.install, environ={}, yes=True, ask=lambda prompt: 'y', drain_timeout=60,
                          sleep=self.world.answering_sleep, clock=self.world.clock, check=lambda: True)

    def read_only_tree(self, under: Path):
        """A non-empty 0555 directory with a file and a subdirectory, both read-only as well."""
        d = under / 'readonly-tree'
        (d / 'sub').mkdir(parents=True)
        (d / 'sub' / 'leaf.txt').write_text('leaf\n', encoding='utf-8')
        (d / 'top.txt').write_text('top\n', encoding='utf-8')
        os.chmod(d / 'sub', 0o555)
        os.chmod(d, 0o555)
        return d

    def test_failed_update_restores_and_restarts_with_a_read_only_tree_in_the_copy(self):
        # (1) the failed update's restore must delete the new release's read-only leftovers without blocking
        # the service restart.
        self.read_only_tree(self.world.install / 'state' / 'extra')

        def check():
            return self.world.tag() != 'v1.1.0'  # the new release fails its check

        with self.assertRaisesRegex(lc.LifecycleError, 'restored and running'):
            self.update(check=check)
        self.assertTrue((self.world.install / 'state' / 'extra' / 'readonly-tree').is_dir(),
                        'the read-only tree is back, restored from the copy')
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertTrue(self.service.active, 'the service is started again')

    def test_a_later_transition_deletes_a_read_only_rollback_previous(self):
        # (2) the fixture publishes only v1.0.0 and v1.1.0, so the "second transition" is a rollback. Its commit_swap
        # must delete the old rollback/previous, which holds a read-only tree, instead of failing on it.
        self.update()  # v1.0.0 -> v1.1.0: rollback/previous is the v1.0.0 snapshot
        self.read_only_tree(self.world.install / 'rollback' / 'previous')
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.rollback()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertFalse((self.world.install / 'rollback' / 'previous' / 'readonly-tree').exists())

    def test_recover_deletes_a_leftover_incoming_done_holding_a_read_only_tree(self):
        # (3) a leftover incoming.done with a read-only tree inside is deleted by recover, which then has nothing to do.
        done = self.world.install / 'rollback' / 'incoming.done'
        self.read_only_tree(done)
        self.service.verbs.clear()
        with self.assertRaisesRegex(lc.LifecycleError, 'nothing to recover'):
            self.recover()
        self.assertFalse(done.exists(), 'the read-only leftover is deleted before recover refuses')
        self.assertEqual(self.service.verbs, [], 'nothing is stopped')

    def test_a_symlink_inside_a_leftover_done_keeps_its_target_mode_and_contents(self):
        outside = self.world.install.parent / 'outside-dir'
        outside.mkdir()
        (outside / 'keep.txt').write_text('outside\n', encoding='utf-8')
        os.chmod(outside, 0o555)
        done = self.world.install / 'rollback' / 'incoming.done'
        done.mkdir(parents=True)
        os.symlink(outside, done / 'link-out')
        # With no record and no incoming, recover discards the leftover first, then refuses: only the discard is asserted.
        with self.assertRaisesRegex(lc.LifecycleError, 'nothing to recover'):
            self.recover()
        self.assertFalse(done.exists(), 'the leftover done directory is removed')
        self.assertEqual(outside.stat().st_mode & 0o777, 0o555, 'the link target keeps its mode')
        self.assertEqual((outside / 'keep.txt').read_text(encoding='utf-8'), 'outside\n')

    def test_a_discard_that_still_fails_warns_and_the_rollback_completes(self):
        self.update()  # v1.0.0 -> v1.1.0: a previous release exists, so a rollback can complete
        self.service.verbs.clear()
        done = self.world.install / 'rollback' / 'incoming.done'
        done.mkdir(parents=True)
        (done / 'leftover').write_text('x', encoding='utf-8')
        real_remove = lifecycle_base._remove

        def failing_remove(path):
            if Path(path) == done:
                raise OSError(16, 'device busy', str(path))
            return real_remove(path)

        with unittest.mock.patch.object(lifecycle_base, '_remove', side_effect=failing_remove):
            text = self.rollback()
        self.assertIn('rolled back', text)
        self.assertIn('warning: rollback/incoming.done could not be deleted (', text)
        self.assertIn('delete it by hand', text)
        self.assertTrue(done.exists(), 'the leftover stays for the operator')

    def test_recover_with_a_failing_discard_warns_and_still_completes(self):
        # A real interrupted rollback (staged record, incoming in place) plus a leftover done that cannot be deleted.
        # recover completes: the warning is appended to its result, and the done directory stays for the operator.
        self.update()  # v1.0.0 -> v1.1.0: rollback/previous exists so the interrupted rollback below has its snapshot
        self.service.verbs.clear()
        RecoverStateRulesTest.interrupt_rollback_after_install(self)
        done = self.world.install / 'rollback' / 'incoming.done'
        done.mkdir(parents=True)
        (done / 'leftover').write_text('x', encoding='utf-8')
        real_remove = lifecycle_base._remove
        calls = []

        def failing_discard_only(path):
            # Only the first removal of incoming.done fails: _discard_done at the top of recover. abort_swap's own
            # removal of the same path is strict (unchanged), so the second call is the real one.
            if Path(path) == done and not calls:
                calls.append(path)
                raise OSError(16, 'device busy', str(path))
            return real_remove(path)

        with unittest.mock.patch.object(lifecycle_base, '_remove', side_effect=failing_discard_only):
            text = self.recover()
        self.assertEqual(len(calls), 1, 'the discard was the call that failed')
        self.assertIn('recovered the interrupted transition', text)
        self.assertIn('warning: rollback/incoming.done could not be deleted (', text)
        self.assertIn('delete it by hand', text)
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertFalse((self.world.install / storage.TRANSITION_RECORD).exists())
        self.assertFalse(done.exists(), 'abort_swap removes the done directory strictly, as before')


class IncomingDeletionCrashTest(StateBase):
    """#127 R2: abort_swap renames incoming to rollback/incoming.done before it deletes it. A crash during that deletion
    leaves a half-deleted incoming.done with the record still staged; the next recover finishes it, and a second
    recover reports nothing to recover. A leftover incoming.done alone is not a pending transition."""

    def setUp(self):
        super().setUp()
        self.set_schema(1)
        self.update()  # v1.0.0 -> v1.1.0: the previous release (v1.0.0) keeps a state copy of schema 1
        self.set_schema(2)
        self.write_previous_storage((1,))
        self.service.verbs.clear()
        self.record = self.world.install / storage.TRANSITION_RECORD
        self.incoming = self.world.install / storage.ROLLBACK_INCOMING
        self.done = self.world.install / 'rollback' / 'incoming.done'  # the literal path the fix must use

    def recover(self):
        return lc.recover(self.world.install, environ={}, yes=True, ask=lambda prompt: 'y', drain_timeout=60,
                          sleep=self.world.answering_sleep, clock=self.world.clock, check=lambda: True)

    def failed_restore_state_rollback_crashing_in_deletion(self, damage):
        """rollback --restore-state whose restored release fails its check. The restore runs, then abort_swap's
        deletion of incoming.done crashes after `damage` has removed something from it (crash injected)."""
        real_rmtree = shutil.rmtree

        def rmtree(path, *args, **kwargs):
            if Path(path).name == 'incoming.done':
                damage(Path(path))
                raise OSError('injected crash while deleting rollback/incoming.done')
            return real_rmtree(path, *args, **kwargs)

        def check():
            return self.world.tag() != 'v1.0.0'  # the rolled-back release fails its check

        with unittest.mock.patch.object(shutil, 'rmtree', side_effect=rmtree):
            with self.assertRaises(OSError):
                self.rollback(restore_state=True, check=check)
        self.assertTrue(self.record.exists(), 'the record is kept by the crash')
        self.assertFalse(self.incoming.exists(), 'incoming was renamed before its deletion')
        self.assertTrue(self.done.exists(), 'the half-deleted incoming.done is left for recover')

    def test_snapshot_gone_during_deletion_recovers_and_second_recover_reports_nothing(self):
        def drop_snapshot_record(done: Path):
            (done / lc.SNAPSHOT_RECORD).unlink()

        self.failed_restore_state_rollback_crashing_in_deletion(drop_snapshot_record)
        self.assertIn('recovered', self.recover())
        self.assertEqual(self.world.tag(), 'v1.1.0', 'the tree is the one the interrupted rollback was undoing')
        self.assertFalse(self.done.exists(), 'recover removes the leftover incoming.done')
        self.assertFalse(self.record.exists())
        with self.assertRaisesRegex(lc.LifecycleError, 'nothing to recover'):
            self.recover()

    def test_program_file_gone_during_deletion_recovers_and_second_recover_reports_nothing(self):
        def drop_program_file(done: Path):
            (done / 'storage.py').unlink()

        self.failed_restore_state_rollback_crashing_in_deletion(drop_program_file)
        self.assertIn('recovered', self.recover())
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertFalse(self.done.exists())
        self.assertFalse(self.record.exists())
        with self.assertRaisesRegex(lc.LifecycleError, 'nothing to recover'):
            self.recover()

    def test_leftover_incoming_done_is_not_pending_and_next_update_removes_it(self):
        self.done.mkdir(parents=True)
        (self.done / 'leftover').write_text('x', encoding='utf-8')
        self.assertIsNone(storage.transition_pending(self.world.install),
                          'incoming.done alone is not a pending transition')
        # Under the lock, before anything else, the next rollback discards the leftover. The rollback itself is allowed
        # to proceed or refuse; only the discard is asserted here.
        try:
            self.rollback()
        except lc.LifecycleError:
            pass
        self.assertFalse(self.done.exists(), 'the next rollback removes a leftover incoming.done')


if __name__ == '__main__':
    unittest.main()
