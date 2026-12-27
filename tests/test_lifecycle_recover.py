"""Recovery of an interrupted version transition (issue #95 slice 4b).

A transition leaves updates/transition.json (phase staged or committing) and/or rollback/incoming.
`recover` (rollback --recover / update --recover) finishes or undoes it. A v1.0.0 leftover
rollback/swap is refused before anything is stopped; a leftover previous.old is tidied.

Built on tests/test_lifecycle_update.Base (real release archives, fake service, virtual clock).
Nothing touches systemctl, gh, the network or real HOME.
"""
from __future__ import annotations

import json
import os
from types import SimpleNamespace
from unittest import mock
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(TESTS))
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import lifecycle as lc  # noqa: E402
import lifecycle_base  # noqa: E402
import lifecycle_legacy  # noqa: E402
import lifecycle_program  # noqa: E402
import lifecycle_service  # noqa: E402
import lifecycle_snapshot  # noqa: E402
import lifecycle_units  # noqa: E402
import storage  # noqa: E402
from test_lifecycle_update import Base  # noqa: E402


class V1SwapGuardTest(Base):
    """A v1.0.0 leftover rollback/swap is refused before anything is stopped, and doctor reports it."""

    def leave_swap(self):
        swap = self.world.install / 'rollback' / 'swap'
        swap.mkdir(parents=True, mode=0o700)
        return swap

    def test_update_refused_while_swap_exists_and_nothing_stops(self):
        self.leave_swap()
        with self.assertRaisesRegex(lc.LifecycleError, 'rollback/swap exists'):
            self.update()
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_rollback_refused_while_swap_exists_and_nothing_stops(self):
        self.update()
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.service.verbs.clear()
        self.leave_swap()
        with self.assertRaisesRegex(lc.LifecycleError, 'rollback/swap exists'):
            self.rollback()
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.tag(), 'v1.1.0')

    def test_doctor_reports_leftover_swap_as_a_failure_naming_recover(self):
        self.leave_swap()
        unit_dir = Path(tempfile.mkdtemp(prefix='doctor-unit-'))
        self.addCleanup(shutil.rmtree, unit_dir, True)
        failures, _ = lc.diagnose(self.world.install, unit_dir=unit_dir, bin_dir=unit_dir)
        matching = [f for f in failures if 'rollback/swap exists' in f]
        self.assertEqual(len(matching), 1, failures)
        self.assertIn('rollback --recover', matching[0])


class RecoverTest(Base):
    """`recover` finishes or undoes a transition left by a crash. Starts at v1.1.0 with v1.0.0 kept."""

    def setUp(self):
        super().setUp()
        self.update()
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.service.verbs.clear()
        self.record = self.world.install / storage.TRANSITION_RECORD
        self.incoming = self.world.install / storage.ROLLBACK_INCOMING

    def write_record(self, phase: str, service_active: bool = True):
        self.record.parent.mkdir(mode=0o700, exist_ok=True)
        self.record.write_text(json.dumps({'id': 'x', 'action': 'rollback', 'from': 'v1.1.0', 'to': 'v1.0.0',
                                           'service_active': service_active, 'phase': phase,
                                           'created_at': 1}))

    def interrupt_rollback(self, *, tamper_incoming=None):
        """Crash after the snapshot and the install: incoming holds v1.1.0, the install already has v1.0.0,
        and the staged record is present."""
        install = self.world.install
        previous = install / 'rollback' / 'previous'
        prev_program, prev_absent = lifecycle_snapshot.snapshot_program(previous)
        lifecycle_snapshot.snapshot(install, self.incoming, lc.installed_program(install))
        if tamper_incoming:
            tamper_incoming(self.incoming)
        lifecycle_program.install_program_files(previous, install, prev_program, prev_absent)
        self.write_record('staged')
        self.assertEqual(self.world.tag(), 'v1.0.0')  # precondition: the interruption really happened
        return self.incoming

    def recover(self, **extra):
        kw = {'environ': {}, 'yes': True, 'ask': lambda prompt: 'y', 'drain_timeout': 60,
              'sleep': self.world.answering_sleep, 'clock': self.world.clock, 'check': lambda: True}
        kw.update(extra)
        return lc.recover(self.world.install, **kw)

    def test_recover_removes_the_request_of_the_transition_it_restores(self):
        # #127 V2 2d: an interrupted update's request never outlives its restore; the restored release must not carry it.
        self.interrupt_rollback()
        request = lifecycle_legacy.legacy_request_path(self.world.install)
        lifecycle_legacy.write_legacy_request(self.world.install, 'a1b2c3d4e5f60718', [
            {'name': 'alpha', 'execution_id': 1, 'session_id': 'ses_a', 'started_at': 1000.0}])
        self.assertTrue(request.exists(), 'precondition: the interrupted transition left a request')
        self.recover()
        self.assertFalse(request.exists(), 'recover removes the request before it restores the previous release')

    def test_staged_recover_restores_the_release_the_transition_replaced(self):
        self.interrupt_rollback()
        result = self.recover()
        self.assertIn('recovered', result)
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertEqual(self.world.text('autonomy-controller.py'), '# autonomy-controller.py two\n')
        self.assertFalse(self.incoming.exists())
        self.assertFalse(self.record.exists())
        self.assertIsNone(storage.transition_pending(self.world.install))
        self.assertEqual(self.history()[-1]['result'], 'recovered')

    def test_recover_with_service_running_stops_drains_and_restarts(self):
        self.interrupt_rollback()
        self.service.active = True
        self.recover()
        self.assertEqual(self.service.verbs, ['stop', 'start'])
        self.assertFalse((self.world.state_dir / lifecycle_service.DRAIN_REQUEST).exists())

    def test_recover_with_service_stopped_stops_idempotently_and_never_starts(self):
        self.interrupt_rollback()
        self.service.active = False
        self.write_record('staged', service_active=False)
        self.recover()
        self.assertEqual(self.service.verbs, ['stop'])

    def test_recover_without_record_or_incoming_refuses_before_stopping(self):
        with self.assertRaisesRegex(lc.LifecycleError, 'nothing to recover'):
            self.recover()
        self.assertEqual(self.service.verbs, [])

    def test_unreadable_record_refuses_before_stopping(self):
        self.interrupt_rollback()
        self.record.write_text('{not json')
        with self.assertRaisesRegex(lc.LifecycleError, 'unreadable'):
            self.recover()
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_unreadable_incoming_refuses_before_stopping_anything(self):
        self.interrupt_rollback()
        (self.incoming / lc.SNAPSHOT_RECORD).unlink()
        with self.assertRaisesRegex(lc.LifecycleError, 'no readable SNAPSHOT.json'):
            self.recover()
        self.assertEqual(self.service.verbs, [])
        self.assertTrue(self.incoming.exists())
        self.assertTrue(self.record.exists())

    def test_tampered_incoming_fails_manifest_keeps_record_and_leaves_service_stopped(self):
        def tamper(incoming):
            (incoming / 'autonomy-controller.py').write_text('# not the release\n')

        self.interrupt_rollback(tamper_incoming=tamper)
        self.service.active = True
        with self.assertRaisesRegex(lc.LifecycleError, 'fails MANIFEST verification'):
            self.recover()
        self.assertEqual(self.service.verbs, ['stop'])
        self.assertTrue(self.record.exists())

    def test_unhealthy_restored_tree_while_running_raises_and_leaves_service_stopped(self):
        self.interrupt_rollback()
        self.service.active = True
        before = len(self.history())
        with self.assertRaises(lc.LifecycleError) as ctx:
            self.recover(check=lambda: False)
        message = str(ctx.exception)
        self.assertIn('files were restored', message)
        self.assertIn('service is NOT running', message)
        self.assertFalse(self.service.active, 'an unhealthy restored tree must not be left running')
        self.assertTrue(self.record.exists(), 'the record is kept so a retry recovers again')
        self.assertEqual(len(self.history()), before, 'no recovered record is written on failure')

    def test_restored_tree_failing_its_check_while_stopped_raises(self):
        self.interrupt_rollback()
        self.service.active = False
        self.write_record('staged', service_active=False)
        with self.assertRaisesRegex(lc.LifecycleError, 'files were restored .*service is NOT running'):
            self.recover(check=lambda: False)
        self.assertNotIn('start', self.service.verbs)
        self.assertTrue(self.record.exists())

    def test_running_service_that_cannot_restart_raises_not_running(self):
        self.interrupt_rollback()
        self.service.active = True
        self.service.fail_start_for = {'v1.1.0'}
        with self.assertRaisesRegex(lc.LifecycleError, 'service is NOT running'):
            self.recover()
        self.assertFalse(self.service.active)

    def test_healthy_recovery_still_exits_zero_and_clears_the_record(self):
        self.interrupt_rollback()
        self.service.active = True
        result = self.recover(check=lambda: True)
        self.assertIn('service left running', result)
        self.assertTrue(self.service.active)
        self.assertFalse(self.incoming.exists())
        self.assertFalse(self.record.exists())

    def test_recover_is_idempotent_after_a_completed_recovery(self):
        self.interrupt_rollback()
        self.recover()
        with self.assertRaisesRegex(lc.LifecycleError, 'nothing to recover'):
            self.recover()
        self.assertEqual(self.world.tag(), 'v1.1.0')

    def test_recover_refused_inside_an_agent_session(self):
        self.interrupt_rollback()
        with self.assertRaisesRegex(lc.LifecycleError, 'refused inside an agent session'):
            self.recover(environ={'OPENCODE_SESSION_ID': 'ses_example'})
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_bare_incoming_recover_through_the_update_cli_alias_restores_the_tree(self):
        # onboarding.lifecycle_action is the CLI route for `update --recover`; the CLI tests cover the argument side.
        self.interrupt_rollback()
        self.record.unlink()
        import onboarding
        args = SimpleNamespace(recover=True, tag=None, yes=True, drain_timeout=60, health_seconds=2,
                               install_root=self.world.install)
        real = lc.recover
        seen = []
        # PATH and HOME are kept, so the suite's shims and temporary HOME still apply.
        env = {k: os.environ[k] for k in ('PATH', 'HOME') if k in os.environ}

        def spy(target, **kw):
            seen.append(target)
            return real(target, **kw, sleep=self.world.answering_sleep, clock=self.world.clock, check=lambda: True)
        with mock.patch.object(lc, 'recover', side_effect=spy), \
                mock.patch.dict(onboarding.os.environ, env, clear=True):
            self.assertIn('recovered', onboarding.lifecycle_action('update', args))
        self.assertEqual(seen, [self.world.install])
        self.assertEqual(self.world.tag(), 'v1.1.0')

    def test_bare_v1_incoming_without_record_is_restored(self):
        # An interrupted v1.0.0 updater leaves rollback/incoming with no record at all.
        self.interrupt_rollback()
        self.record.unlink()
        self.recover()
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertFalse(self.incoming.exists())
        self.assertEqual(self.history()[-1]['result'], 'recovered')

    def test_recover_restarts_the_web_unit_after_a_committed_recovery_and_warns_when_that_fails(self):
        # Item 2: a committed recovery restarts the web unit (as update and rollback do). A failure is a warning.
        # The release ships autocontroller-web.service (a manifested data file), so the gate sees it; an extra copy
        # would fail the manifest check.
        self.interrupt_rollback()
        restarts = []
        real_restart = lifecycle_units._try_restart_web
        self.addCleanup(setattr, lifecycle_units, '_try_restart_web', real_restart)
        lifecycle_units._try_restart_web = lambda: restarts.append(1) or 'web service restart failed (exit 5)'
        result = self.recover()
        self.assertEqual(restarts, [1], 'exactly one web restart after the committed recovery')
        self.assertIn('recovered the interrupted transition', result)
        self.assertIn('warning: web service restart failed (exit 5)', result)
        # A staged recovery restores the release the interrupted rollback replaced (v1.1.0); a failed restart keeps it.
        self.assertEqual(self.world.tag(), 'v1.1.0', 'a failed web restart does not undo the recovery')

    def test_committing_record_finishes_the_commit_without_restoring(self):
        # The install already is the target (v1.0.0). Incoming is still present: finish the store move.
        self.interrupt_rollback()
        self.write_record('committing')
        self.recover(check=lambda: True)
        self.assertEqual(self.world.tag(), 'v1.0.0', 'a committing record must not restore v1.1.0')
        self.assertFalse(self.incoming.exists())
        self.assertTrue((self.world.install / 'rollback' / 'previous' / 'VERSION').exists())
        self.assertFalse(self.record.exists())
        self.assertIsNone(storage.transition_pending(self.world.install))

    def test_committing_record_with_incoming_already_moved_only_clears_the_record(self):
        self.interrupt_rollback()
        self.write_record('committing')
        previous = self.world.install / 'rollback' / 'previous'
        shutil.rmtree(previous)
        self.incoming.rename(previous)
        self.recover(check=lambda: True)
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertFalse(self.record.exists())

    def test_committing_inactive_service_is_not_started_or_checked(self):
        self.interrupt_rollback()
        self.write_record('committing', service_active=False)
        self.service.active = False
        self.recover(check=lambda: False)
        self.assertEqual(self.service.verbs, [])
        self.assertFalse(self.record.exists())

    def test_leftover_previous_old_is_tidied_without_stopping(self):
        aside = self.world.install / 'rollback' / 'previous.old'
        aside.mkdir(parents=True, mode=0o700)
        result = self.recover()
        self.assertIn('removed the leftover previous.old', result)
        self.assertFalse(aside.exists())
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.history()[-1]['result'], 'recovered')

    def test_staged_recover_refuses_an_incompatible_schema_before_any_stop_and_keeps_leftovers(self):
        self.interrupt_rollback()
        self.write_record('staged')
        db = self.world.install / 'state' / storage.DB_NAME
        storage.create_database(db, origin='fresh')
        import sqlite3
        conn = sqlite3.connect(db)
        conn.execute('PRAGMA user_version = 1')
        conn.commit()
        conn.close()
        # The incoming snapshot's own storage.py must read controller.db: make it accept only schema 2.
        (self.incoming / 'storage.py').write_text('SCHEMA_READ_WRITE = (2,)\n', encoding='utf-8')
        self.service.verbs.clear()
        with self.assertRaisesRegex(lc.LifecycleError, 'recover refused: controller.db schema 1'):
            self.recover()
        self.assertEqual(self.service.verbs, [], 'nothing may be stopped')
        self.assertTrue(self.incoming.is_dir(), 'the incoming snapshot is kept')
        self.assertTrue(self.record.exists(), 'the transition record is kept')

    def test_leftover_v1_swap_is_refused_before_stopping(self):
        (self.world.install / 'rollback' / 'swap').mkdir(parents=True, mode=0o700)
        with self.assertRaisesRegex(lc.LifecycleError, 'rollback/swap exists'):
            self.recover()
        self.assertEqual(self.service.verbs, [])


class RecoverMutationAnchorTest(Base):
    """Keeps the committing branch observable: a crash after phase=committing must not restore the old tree."""

    def test_committing_branch_keeps_the_installed_target(self):
        self.update()
        record = self.world.install / storage.TRANSITION_RECORD
        record.parent.mkdir(mode=0o700, exist_ok=True)
        record.write_text(json.dumps({'id': 'x', 'action': 'update', 'from': 'v1.0.0', 'to': 'v1.1.0',
                                      'service_active': False, 'phase': 'committing', 'created_at': 1}))
        self.service.active = False
        lc.recover(self.world.install, environ={}, yes=True, ask=lambda p: 'y', drain_timeout=60,
                   sleep=self.world.answering_sleep, clock=self.world.clock)
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertFalse(record.exists())


class ProcessDeath(BaseException):
    """A simulated process death: not an Exception, so no cleanup runs."""


class NewOnlyFileTest(Base):
    """#127: an interrupted copy that added a file the previous release lacked leaves no leftover after undo.

    The installed release is v1.0.0 without native_agents.py. The update to v1.1.0 (which declares it) copies it in,
    and the copy is stopped with lifecycle's own copy seam, as a process death would stop it.
    """
    NEW_ONLY = 'native_agents.py'

    def setUp(self):
        super().setUp()
        self.install = self.world.install
        self.record = self.install / storage.TRANSITION_RECORD
        self.incoming = self.install / storage.ROLLBACK_INCOMING
        self.age_install_to_previous_release()
        self.service.verbs.clear()

    def age_install_to_previous_release(self):
        """Make the install an older release: no native_agents.py in its tree, its PROGRAM.json or its manifest."""
        (self.install / self.NEW_ONLY).unlink()
        doc = json.loads((self.install / 'PROGRAM.json').read_text())
        doc['executable'] = [n for n in doc['executable'] if n != self.NEW_ONLY]
        (self.install / 'PROGRAM.json').write_bytes(json.dumps(doc, sort_keys=True, separators=(',', ':')).encode() + b'\n')
        listed = {}
        for path in sorted(self.install.rglob('*')):
            rel = path.relative_to(self.install).as_posix()
            if path.is_file() and rel != 'MANIFEST.sha256' and not rel.startswith(('state/', 'rollback/', 'updates/')) \
                    and rel.split('/')[0] not in ('config.json',):
                listed[rel] = hashlib_sha256(path)
        (self.install / 'MANIFEST.sha256').write_text(''.join(f'{d}  {n}\n' for n, d in sorted(listed.items())))

    def stop_copy_after(self, name, death=OSError):
        """The copy dies just after `name` is copied (or before the first file when name is None).

        `death` is the exception class: OSError for a failure the update cleans up after, or a BaseException subclass
        for a process death, where no cleanup runs and the record is left behind."""
        real = lifecycle_base._copy

        def copy(source, dest, mode):
            if name is None:
                raise death('simulated death before the first program file')
            real(source, dest, mode)
            if Path(dest).name == name:
                raise death(f'simulated death just after {name}')
        return mock.patch.object(lifecycle_base, '_copy', side_effect=copy)

    def update_killed_after(self, name):
        """A process death: BaseException is not caught by the update's cleanup, so the record and the snapshot stay."""
        with self.stop_copy_after(name, death=ProcessDeath):
            with self.assertRaises(ProcessDeath):
                self.update()

    def recover(self, **extra):
        kw = {'environ': {}, 'yes': True, 'ask': lambda prompt: 'y', 'drain_timeout': 60,
              'sleep': self.world.answering_sleep, 'clock': self.world.clock, 'check': lambda: True}
        kw.update(extra)
        return lc.recover(self.install, **kw)

    def test_a_failed_update_that_added_a_new_only_file_removes_it_on_restore(self):
        # The failure happens inside _transition after the new-only file is copied and before PROGRAM.json is copied.
        # The in-process abort must restore the old tree and remove native_agents.py, using the recorded set.
        with self.stop_copy_after(self.NEW_ONLY):  # OSError: a failure the update itself restores from
            with self.assertRaises(OSError):
                self.update()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertFalse(self.record.exists(), 'a failed update clears its record after the restore')
        self.assertFalse((self.install / self.NEW_ONLY).exists(), 'the new-only file survived the restore')

    def test_recover_removes_a_leftover_new_only_file_after_the_old_program_json_is_back(self):
        # The old PROGRAM.json is restored, native_agents.py is still there, and recover is stopped before the prune.
        self.update_killed_after(self.NEW_ONLY)
        self.assertTrue(self.record.exists())
        self.assertNotIn(self.NEW_ONLY, lc.installed_program(self.install)['executable'],
                         'precondition: the install already reports the old set')
        # The record names the new set (before anything was stopped), so recover can remove what the copy added.
        self.assertIn(self.NEW_ONLY, json.loads(self.record.read_text())['programs']['executable'])
        calls = {'n': 0}

        def stop_before_prune(*args, **kw):
            calls['n'] += 1
            raise OSError('simulated death before the prune')
        with mock.patch.object(lifecycle_program, '_prune', side_effect=stop_before_prune):
            with self.assertRaises(OSError):
                self.recover()
        self.assertEqual(calls['n'], 1)
        self.assertTrue((self.install / self.NEW_ONLY).exists(), 'precondition: the leftover is still there')
        self.recover()
        self.assertFalse((self.install / self.NEW_ONLY).exists(), 'the second run removes the leftover')
        self.assertFalse(self.record.exists())
        self.assertFalse(self.incoming.exists())

    def test_a_record_without_the_programs_field_uses_the_fallback_set(self):
        self.update_killed_after(self.NEW_ONLY)
        doc = json.loads(self.record.read_text())
        doc.pop('programs')
        self.record.write_text(json.dumps(doc))
        self.recover()
        self.assertFalse((self.install / self.NEW_ONLY).exists(),
                         'the fallback (installed set plus this release) still removes the new-only file')
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_an_invalid_recorded_set_refuses_before_anything_is_stopped_or_removed(self):
        self.update_killed_after(self.NEW_ONLY)
        doc = json.loads(self.record.read_text())
        doc['programs']['executable'] = ['../escape.py'] + doc['programs']['executable']
        self.record.write_text(json.dumps(doc))
        self.service.verbs.clear()  # only what recover itself issues counts
        before = {p.relative_to(self.install).as_posix(): p.read_bytes()
                  for p in self.install.rglob('*') if p.is_file()}
        with self.assertRaises(lc.LifecycleError) as caught:
            self.recover()
        self.assertIn('nothing was stopped', str(caught.exception))
        self.assertIn('../escape.py', str(caught.exception))
        self.assertEqual(self.service.verbs, [], 'no systemctl verb was issued')
        after = {p.relative_to(self.install).as_posix(): p.read_bytes()
                 for p in self.install.rglob('*') if p.is_file()}
        self.assertEqual(after, before, 'nothing on the install changed')
        self.assertTrue(self.record.exists())


def hashlib_sha256(path: Path) -> str:
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest()


if __name__ == '__main__':
    unittest.main()
