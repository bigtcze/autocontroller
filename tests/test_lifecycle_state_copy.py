"""#127 V2 sub-slice 2c: update-safety state copy, restore on failed qualification, rollback --restore-state, recover rules.

Built on tests/test_lifecycle_update.Base (real release archives, FakeService, virtual clock). Nothing touches systemctl,
the network, the real HOME or the real user unit dir.
"""
from __future__ import annotations

import json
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
import storage  # noqa: E402
from test_lifecycle_update import Base  # noqa: E402


class TransientUnitAndLockRefusalTest(Base):
    """A loaded apply/onboarding unit and a held lifecycle.lock refuse before anything is stopped."""

    def assert_nothing_stopped(self):
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_loaded_apply_unit_refuses_update_before_any_stop(self):
        self.world.transient_states[f'{lc.APPLY_UNIT}.service'] = 'active'
        with self.assertRaisesRegex(lc.LifecycleError, 'autocontroller-apply.service is active'):
            self.update()
        self.assert_nothing_stopped()

    def test_loaded_onboarding_unit_refuses_rollback_before_any_stop(self):
        self.update()  # a previous release now exists for rollback
        self.service.verbs.clear()
        self.world.transient_states[f'{lc.ONBOARDING_UNIT}.service'] = 'activating'
        with self.assertRaisesRegex(lc.LifecycleError, 'autocontroller-onboarding.service is activating'):
            self.rollback()
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.tag(), 'v1.1.0')

    def test_unreadable_transient_unit_state_refuses_fail_closed(self):
        def unreadable(unit=lifecycle_service.UNIT, timeout=120):
            if unit != lifecycle_service.UNIT:
                raise lc.LifecycleError('systemctl show exited 1; the unit state is unknown')
            return self.service.unit_state()
        lifecycle_service.unit_state = unreadable  # read by lifecycle_service's own functions
        with self.assertRaisesRegex(lc.LifecycleError, 'unit state is unknown'):
            self.update()
        self.assert_nothing_stopped()

    def test_inactive_transient_units_do_not_block_update(self):
        self.update()
        self.assertEqual(self.world.tag(), 'v1.1.0')

    def test_open_current_store_refuses_while_lifecycle_lock_is_held(self):
        with lc.locked(self.world.install / lc.LIFECYCLE_LOCK, blocking=True):
            with self.assertRaisesRegex(lc.LifecycleError, 'lifecycle.lock is held'):
                lc.open_current_store(self.world.install, what='roles')

    def test_open_current_store_refuses_while_a_transition_is_pending(self):
        # #127 R4: a leftover rollback/incoming (or a transition record) refuses a controller.db write before the open.
        (self.world.install / 'rollback' / 'incoming').mkdir(parents=True, exist_ok=True)
        with self.assertRaisesRegex(lc.LifecycleError, 'roles cannot be changed now: rollback/incoming exists') as ctx:
            lc.open_current_store(self.world.install, what='roles')
        self.assertIn('--recover', str(ctx.exception), 'the refusal names the recover command')

    def test_open_current_store_refuses_on_a_transition_record(self):
        # The database must already exist: a missing one takes the create path, which has its own transition refusal
        # (controller.db cannot be created while updates/transition.json exists), and that would pass without R4.
        store = lc.open_current_store(self.world.install, what='roles')
        store.close()
        (self.world.install / 'updates').mkdir(parents=True, exist_ok=True)
        (self.world.install / 'updates' / 'transition.json').write_text('{"phase": "staged"}', encoding='utf-8')
        with self.assertRaisesRegex(lc.LifecycleError, 'updates/transition.json exists'):
            lc.open_current_store(self.world.install, what='roles')

    def test_open_current_store_is_not_refused_by_a_leftover_incoming_done(self):
        (self.world.install / 'rollback' / 'incoming.done').mkdir(parents=True, exist_ok=True)
        store = lc.open_current_store(self.world.install, what='roles')
        store.close()

    def test_open_current_store_is_not_refused_when_no_lock_is_held(self):
        # No lock held: the call takes the create path for a fresh target and returns an open store.
        store = lc.open_current_store(self.world.install, what='roles')
        try:
            self.assertIsNotNone(store)
        finally:
            store.close()
        self.assertTrue((self.world.install / 'state' / storage.DB_NAME).is_file())


class InterruptedSwapCrashSafetyTest(Base):
    """Crash case: an interrupted install_program_files can leave a tree with a new lifecycle.py and a
    missing or old state_copy.py. recover must still restore the program files; a state restore that needs the
    missing module must refuse before any service starts."""

    def setUp(self):
        super().setUp()
        self.update()
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.service.verbs.clear()
        self.record = self.world.install / storage.TRANSITION_RECORD
        self.incoming = self.world.install / storage.ROLLBACK_INCOMING

    def interrupt_rollback_with_state_module_missing(self):
        """The crash: incoming holds v1.1.0, the install already has v1.0.0, and the installed state_copy.py is gone."""
        install = self.world.install
        previous = install / 'rollback' / 'previous'
        prev_program, prev_absent = lifecycle_snapshot.snapshot_program(previous)
        lifecycle_snapshot.snapshot(install, self.incoming, lc.installed_program(install))
        lifecycle_program.install_program_files(previous, install, prev_program, prev_absent)
        (install / 'state_copy.py').unlink()
        self.record.parent.mkdir(mode=0o700, exist_ok=True)
        self.record.write_text(json.dumps({'id': 'x', 'action': 'rollback', 'from': 'v1.1.0', 'to': 'v1.0.0',
                                           'service_active': True, 'phase': 'staged', 'created_at': 1}))
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def recover(self):
        return lc.recover(self.world.install, environ={}, yes=True, ask=lambda prompt: 'y', drain_timeout=60,
                          sleep=self.world.answering_sleep, clock=self.world.clock, check=lambda: True)

    def test_recover_restores_program_files_when_state_copy_module_is_missing(self):
        self.interrupt_rollback_with_state_module_missing()
        # The test process already has state_copy loaded from the checkout. Make it unimportable here, the way a
        # tree without the file would see it: a plain ImportError at the point of use, never a cached module.
        with mock.patch.dict(sys.modules, {'state_copy': None}):
            result = self.recover()
        self.assertIn('recovered', result)
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertFalse(self.incoming.exists())
        self.assertFalse(self.record.exists())

    def test_lifecycle_imports_from_a_tree_without_state_copy_py(self):
        # The real crash condition: a new lifecycle.py in a tree whose state_copy.py is missing. A module-level import
        # would make the whole controller (and recover) fail to load. Run in a fresh interpreter from such a tree.
        import subprocess
        import tempfile as tf
        with tf.TemporaryDirectory(prefix='crash-tree-') as tmp:
            tree = Path(tmp)
            for name in ('lifecycle.py', *(p.name for p in ROOT.glob('lifecycle_*.py')),
                         *(p.name for p in ROOT.glob('storage*.py')), 'release_artifacts.py', 'release_policy.py',
                         'github_api.py', 'ai_quota.py'):
                (tree / name).write_bytes((ROOT / name).read_bytes())
            self.assertFalse((tree / 'state_copy.py').exists())
            proc = subprocess.run([sys.executable, '-c', 'import lifecycle; print("import-ok")'], cwd=tree,
                                  capture_output=True, text=True, timeout=60, env={'PATH': '/usr/bin:/bin'})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('import-ok', proc.stdout)

    def test_missing_state_copy_module_refuses_naming_it_and_leaves_no_partial_store(self):
        install = self.world.install
        dest = install / 'rollback' / 'probe-store'
        with mock.patch.dict(sys.modules, {'state_copy': None}):
            with self.assertRaisesRegex(lc.LifecycleError, 'state_copy.py is missing or unreadable'):
                lifecycle_snapshot.snapshot(install, dest, state_entries=[])
        self.assertFalse(dest.exists())
        self.assertFalse((dest.with_name(dest.name + '.new')).exists())


if __name__ == '__main__':
    unittest.main()
