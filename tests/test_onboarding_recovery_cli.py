"""CLI routes for `update --recover` / `rollback --recover` and `--install-root` (issue #95 slice 4b, D6 item 15).

The argument side is driven through onboarding.main with lifecycle.recover mocked, so the target is asserted
without touching any install. One end-to-end case runs the real recovery against a temp install and checks
that the fixed target, not the checkout, is changed. Nothing touches systemctl, gh, the network or real HOME.
"""
from __future__ import annotations

import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / 'tests'
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(TESTS))
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import lifecycle as lc  # noqa: E402
import lifecycle_base  # noqa: E402
import lifecycle_program  # noqa: E402
import lifecycle_snapshot  # noqa: E402
import storage  # noqa: E402
import onboarding  # noqa: E402
from test_lifecycle_update import Base  # noqa: E402


def run_main(*argv: str):
    """Run onboarding.main with argv and an agent-free environment; returns (stdout, exception or None).

    PATH and HOME are kept: without them a subprocess finds the host systemctl through the default path, and
    Path.home() is the real home, so the suite's shims and temporary HOME would not apply.
    """
    out = io.StringIO()
    env = {k: os.environ[k] for k in ('PATH', 'HOME') if k in os.environ}
    with mock.patch.object(sys, 'argv', ['autocontroller', *argv]), \
            mock.patch.dict(onboarding.os.environ, env, clear=True), redirect_stdout(out):
        try:
            onboarding.main()
        except SystemExit as exc:
            return out.getvalue(), exc
        except Exception as exc:  # noqa: BLE001 - the caller asserts the exact refusal
            return out.getvalue(), exc
    return out.getvalue(), None


class ArgumentRoutingTest(Base):
    """lifecycle.recover is mocked: the target and the refusals are asserted, nothing is recovered."""

    def mocked_recover(self):
        return mock.patch.object(lc, 'recover', return_value='recovered the interrupted transition; service left stopped')

    def test_update_recover_passes_the_default_root_when_no_install_root_is_given(self):
        with self.mocked_recover() as recover:
            _, exc = run_main('update', '--recover', '--yes')
        self.assertIsNone(exc)
        recover.assert_called_once()
        self.assertEqual(recover.call_args.args[0], onboarding.ROOT)

    def test_rollback_recover_passes_the_install_root_to_recover(self):
        with self.mocked_recover() as recover:
            _, exc = run_main('rollback', '--recover', '--yes', '--install-root', str(self.world.install))
        self.assertIsNone(exc)
        self.assertEqual(recover.call_args.args[0], self.world.install.resolve())

    def test_install_root_is_resolved_before_recover(self):
        dotted = self.world.install / '.' / '..' / self.world.install.name
        with self.mocked_recover() as recover:
            _, exc = run_main('update', '--recover', '--yes', '--install-root', str(dotted))
        self.assertIsNone(exc)
        self.assertEqual(recover.call_args.args[0], self.world.install.resolve())

    def test_update_install_root_targets_that_install_and_enforces_the_v2_floor(self):
        # #127 V2: `update --install-root DIR` is a valid route; the target is DIR and the floor is enforced.
        with mock.patch.object(lc, 'update', return_value='updated v1.1.0 -> v1.2.0') as update, \
                mock.patch.object(onboarding, 'unit_and_bin_dirs',
                                  lambda: (Path('/nonexistent/unit'), Path('/nonexistent/bin'))):
            out, exc = run_main('update', '--yes', '--install-root', str(self.world.install))
        self.assertIsNone(exc)
        self.assertEqual(update.call_args.args[0], self.world.install.resolve())
        self.assertTrue(update.call_args.kwargs['enforce_v2_floor'])
        self.assertIn('updated v1.1.0 -> v1.2.0', out)

    def test_plain_update_keeps_the_library_default_and_does_not_enforce_the_floor(self):
        with mock.patch.object(lc, 'update', return_value='updated') as update, \
                mock.patch.object(onboarding, 'unit_and_bin_dirs',
                                  lambda: (Path('/nonexistent/unit'), Path('/nonexistent/bin'))):
            run_main('update', '--yes')
        self.assertIs(update.call_args.kwargs['enforce_v2_floor'], False)

    def test_retire_legacy_sessions_flag_reaches_update_and_defaults_off(self):
        with mock.patch.object(lc, 'update', return_value='updated') as update, \
                mock.patch.object(onboarding, 'unit_and_bin_dirs',
                                  lambda: (Path('/nonexistent/unit'), Path('/nonexistent/bin'))):
            run_main('update', '--yes', '--retire-legacy-sessions')
            run_main('update', '--yes')
        self.assertIs(update.call_args_list[0].kwargs['retire_legacy_sessions'], True)
        self.assertIs(update.call_args_list[1].kwargs['retire_legacy_sessions'], False)

    def test_retire_legacy_sessions_help_says_the_flag_confirms_the_sessions_are_stopped(self):
        # #127 V2 2d (E1): the operator reads the help before the flag, so it must state the stop requirement.
        out, exc = run_main('update', '--help')
        self.assertIsInstance(exc, SystemExit)
        self.assertEqual(exc.code, 0)
        self.assertIn('STOPPED', out)
        self.assertIn('--retire-legacy-sessions', out)

    def test_retire_legacy_sessions_is_refused_for_any_other_action(self):
        with mock.patch.object(lc, 'rollback', return_value='rolled back') as rollback:
            _, exc = run_main('rollback', '--yes', '--retire-legacy-sessions')
        self.assertIsInstance(exc, ValueError)
        rollback.assert_not_called()

    def test_install_root_with_a_non_transition_action_is_refused(self):
        with self.mocked_recover() as recover:
            _, exc = run_main('status', '--install-root', str(self.world.install))
        self.assertIsInstance(exc, ValueError)
        recover.assert_not_called()

    def test_install_root_must_name_an_install_directory(self):
        empty = self.world.install.parent / 'not-an-install'
        empty.mkdir()
        with self.mocked_recover() as recover:
            _, exc = run_main('update', '--recover', '--install-root', str(empty))
        self.assertIsInstance(exc, SystemExit)
        self.assertIsNotNone(exc.code)
        recover.assert_not_called()

    def test_install_root_missing_directory_is_refused(self):
        with self.mocked_recover() as recover:
            _, exc = run_main('update', '--recover', '--install-root', str(self.world.install.parent / 'missing'))
        self.assertIsInstance(exc, SystemExit)
        recover.assert_not_called()

    def test_tag_together_with_recover_is_refused_before_any_lifecycle_call(self):
        with self.mocked_recover() as recover:
            _, exc = run_main('update', '--recover', '--tag', 'v1.1.0')
        self.assertIsInstance(exc, ValueError)
        self.assertIn('--tag does not apply to --recover', str(exc))
        recover.assert_not_called()


class EndToEndInstallRootTest(Base):
    """A real recovery of a bare v1.0.0 incoming, invoked through onboarding.main --install-root.

    Derives from Base (not RecoverTest, whose tests would be inherited here). Borrows only the interruption helper.
    """

    def setUp(self):
        super().setUp()
        self.update()
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.service.verbs.clear()
        self.incoming = self.world.install / storage.ROLLBACK_INCOMING

    def test_main_with_install_root_recovers_the_named_install(self):
        # A bare v1.0.0 incoming (no record): the install holds v1.0.0 and incoming holds the v1.1.0 snapshot.
        install = self.world.install
        previous = install / 'rollback' / 'previous'
        prev_program, prev_absent = lifecycle_snapshot.snapshot_program(previous)
        lifecycle_snapshot.snapshot(install, self.incoming, lc.installed_program(install))
        lifecycle_program.install_program_files(previous, install, prev_program, prev_absent)
        self.assertEqual(self.world.tag(), 'v1.0.0')
        real = lc.recover

        def fixed(target, **kw):
            return real(target, **kw, sleep=self.world.answering_sleep, clock=self.world.clock, check=lambda: True)
        with mock.patch.object(lc, 'recover', side_effect=fixed):
            out, exc = run_main('update', '--recover', '--yes', '--install-root', str(self.world.install))
        self.assertIsNone(exc)
        self.assertIn('recovered', out)
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertFalse(self.incoming.exists())


class Interrupted(BaseException):
    """A simulated process death during an update: not an Exception, so no cleanup runs."""


class InterruptedUpdateRouteTest(Base):
    """#127: an update killed partway through the program copy is recovered through onboarding.py --install-root.

    The update runs under the real transition code from v1.0.0 to v1.1.0. The process dies just after one program
    file is copied into the install. The install then holds files from both releases, and its VERSION may name either
    one; recovery reads the transition record and the snapshot, not VERSION. Recovery runs through onboarding.main, as
    the documented route does. This checkout's onboarding.py stands in for the extracted release.
    """

    def setUp(self):
        super().setUp()
        self.install = self.world.install
        self.record = self.install / storage.TRANSITION_RECORD
        self.incoming = self.install / storage.ROLLBACK_INCOMING
        self.unit_dir = self.install.parent / 'units'
        self.unit_dir.mkdir(mode=0o700)
        self.bin_dir = self.install.parent / 'bin'
        self.bin_dir.mkdir(mode=0o700)
        self.service.verbs.clear()

    def die_just_after_copy_of(self, name: str):
        real = lifecycle_base._copy
        armed = {'on': True}

        def copy(source, dest, mode):
            real(source, dest, mode)
            if armed['on'] and Path(dest).parent.resolve() == self.install.resolve() and Path(dest).name == name:
                armed['on'] = False
                raise Interrupted(f'process died just after {name} was copied')
        return mock.patch.object(lifecycle_base, '_copy', side_effect=copy)

    def interrupted_update(self, name: str):
        with self.die_just_after_copy_of(name):
            with self.assertRaises(Interrupted):
                self.update()
        self.assertTrue(self.record.exists(), 'the staged record is kept for recovery')
        self.assertTrue(self.incoming.exists(), 'the v1.0.0 snapshot is kept in rollback/incoming')

    def recover_through_onboarding(self):
        real = lc.recover

        def fixed(target, **kw):
            return real(target, **kw, sleep=self.world.answering_sleep, clock=self.world.clock, check=lambda: True)
        with mock.patch.object(lc, 'recover', side_effect=fixed), \
                mock.patch.object(onboarding, 'unit_and_bin_dirs', lambda: (self.unit_dir, self.bin_dir)):
            return run_main('update', '--recover', '--yes', '--install-root', str(self.install))

    def assert_recovered_to_v1_0_0(self, out, exc):
        self.assertIsNone(exc, out)
        self.assertIn('recovered', out)
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertIn('one', self.world.text('onboarding.py'), 'the replaced onboarding.py is put back')
        self.assertIn('one', self.world.text('lifecycle.py'), 'the replaced lifecycle.py is put back')
        self.assertFalse(self.record.exists())
        self.assertFalse(self.incoming.exists())
        self.assertIsNone(storage.transition_pending(self.install))

    def test_killed_just_after_onboarding_py_is_recovered_through_the_route(self):
        self.interrupted_update('onboarding.py')
        self.assertIn('two', self.world.text('onboarding.py'), 'the new onboarding.py reached the install')
        self.assertIn('one', self.world.text('lifecycle.py'), 'lifecycle.py is not copied yet')
        self.assertEqual(self.world.tag(), 'v1.0.0', 'VERSION is copied after the executables, so it still reads v1.0.0')
        out, exc = self.recover_through_onboarding()
        self.assert_recovered_to_v1_0_0(out, exc)

    def test_killed_just_after_lifecycle_py_is_recovered_through_the_route(self):
        self.interrupted_update('lifecycle.py')
        self.assertIn('two', self.world.text('onboarding.py'))
        self.assertIn('two', self.world.text('lifecycle.py'), 'the new lifecycle.py reached the install')
        self.assertEqual(self.world.tag(), 'v1.0.0')
        out, exc = self.recover_through_onboarding()
        self.assert_recovered_to_v1_0_0(out, exc)

    def test_a_second_run_of_the_route_finds_nothing_to_recover(self):
        self.interrupted_update('lifecycle.py')
        out, exc = self.recover_through_onboarding()
        self.assertIsNone(exc, out)
        out, exc = self.recover_through_onboarding()
        self.assertIsNotNone(exc, 'a completed recovery is not repeated')
        self.assertIn('nothing to recover', str(exc))
        self.assertEqual(self.world.tag(), 'v1.0.0')


if __name__ == '__main__':
    unittest.main()
