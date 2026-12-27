"""#127 V2 item 3 (sub-slice 2b): unit coherence around a version transition.

The units a tree declares come from its program set (tree_units). A transition links the units the NEW tree declares
into the user unit dir after the program swap (the controller unit is installed by install.sh and never linked here),
runs daemon-reload before the verified start, starts and checks the new tree's units, and removes the links it created
when the transition is restored. After a committed transition a newly linked unit is enabled, and failures are
warnings. Recover removes the links an interrupted transition recorded.

Built on tests/test_lifecycle_update.Base (real release archives, FakeService, virtual clock). Nothing touches systemctl,
the network, real HOME or the real user unit dir: every test passes a temp unit_dir, and daemon-reload and enable are
recorded, never run.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(TESTS))
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import lifecycle as lc  # noqa: E402
import lifecycle_service  # noqa: E402
import lifecycle_units  # noqa: E402
import storage  # noqa: E402
from test_lifecycle_update import Base, RESTART_HELPER  # noqa: E402

RUNTIME = lc.RUNTIME_UNIT
WEB = lc.WEB_UNIT
CONTROLLER = lifecycle_service.UNIT
V1_1_CONTROLLER_ONLY = {'executable': (), 'data': (CONTROLLER,), 'dirs': ()}
# Captured at import, before any Base.setUp replaces it with the recorder: the G5 tests need the real verb choice.
REAL_ENABLE_NEW_UNITS = lifecycle_units._enable_new_units


class UnitLinkBase(Base):
    """Base plus a temp user unit dir, and a log of daemon-reload and start/stop calls in order."""

    def setUp(self):
        super().setUp()
        self.unit_dir = Path(tempfile.mkdtemp(prefix='unit-dir-'))
        self.addCleanup(shutil.rmtree, self.unit_dir, True)
        self.events: list[tuple] = []
        real_start, real_stop = self.service.start, self.service.stop

        def logged_start(units=None):
            self.events.append(('start', None if units is None else tuple(units)))
            return real_start(units)

        def logged_stop(units=None):
            self.events.append(('stop', None if units is None else tuple(units)))
            return real_stop(units)
        lifecycle_service.start_service = logged_start
        lifecycle_service.stop_service = logged_stop
        self.reload_failures: list[int] = []  # call numbers (1-based) of daemon-reload that must fail
        self.reload_calls = 0

        def logged_reload():
            self.reload_calls += 1
            self.events.append(('daemon-reload',))
            if self.reload_calls in self.reload_failures:
                raise lc.LifecycleError('systemctl daemon-reload failed; run it manually')
        lifecycle_units._daemon_reload = logged_reload

    def update(self, **kw):
        kw.setdefault('unit_dir', self.unit_dir)
        kw.setdefault('web_venv', lambda target, stage: None)
        return super().update(**kw)

    def rollback(self, **kw):
        # The CLI always passes the real user unit dir to rollback (onboarding.lifecycle_action), so the fixture does too.
        kw.setdefault('unit_dir', self.unit_dir)
        return super().rollback(**kw)

    def link(self, unit: str) -> Path:
        return self.unit_dir / unit

    def starts(self):
        return [e[1] for e in self.events if e[0] == 'start']

    def make_v1_1_1_install(self):
        """Install a real v1.1.1-shaped release: its program set declares only the controller unit.

        Built the way World builds every release: its own commit, its own archive, its own manifest. The committed
        release_artifacts.py lists only autocontroller.service among the unit files, and the runtime and web unit files
        are not committed, so a transition to a V2 tree must link them. Nothing is edited in an installed tree.
        """
        legacy = self.world._commit('legacy-v1.1.1', controller_only_units=True)
        self.world.install_version('v1.0.0', legacy)
        self.assertEqual(lc.tree_units(lc.installed_program(self.world.install)), (CONTROLLER,))


class TreeUnitsTest(unittest.TestCase):
    """tree_units follows the program set: a unit is part of a tree only when its program set lists it."""

    def test_only_the_controller_unit_is_declared_by_a_v1_1_x_program_set(self):
        self.assertEqual(lc.tree_units(V1_1_CONTROLLER_ONLY), (CONTROLLER,))

    def test_runtime_and_web_units_are_declared_only_when_listed(self):
        self.assertEqual(lc.tree_units({'executable': (), 'data': (CONTROLLER, RUNTIME), 'dirs': ()}),
                         (CONTROLLER, RUNTIME))
        self.assertEqual(lc.tree_units({'executable': (), 'data': (CONTROLLER, RUNTIME, WEB), 'dirs': ()}),
                         (CONTROLLER, RUNTIME, WEB))


class StartStopFollowTheTreeTest(unittest.TestCase):
    """start_service and stop_service issue systemctl for the runtime unit only when the tree declares it."""

    def systemctl_calls(self, fn, *args):
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv[-1])
            return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')
        with mock.patch.object(subprocess, 'run', side_effect=fake_run):
            fn(*args)
        return calls

    def test_start_of_a_v1_1_x_tree_starts_only_the_controller(self):
        calls = self.systemctl_calls(lambda: lifecycle_service.start_service((CONTROLLER,)))
        self.assertEqual(calls, [CONTROLLER])

    def test_start_of_a_v2_tree_starts_the_runtime_unit_then_the_controller(self):
        calls = self.systemctl_calls(lambda: lifecycle_service.start_service((CONTROLLER, RUNTIME)))
        self.assertEqual(calls, [RUNTIME, CONTROLLER])

    def test_stop_of_a_v1_1_x_tree_never_touches_a_runtime_unit_it_does_not_declare(self):
        calls = self.systemctl_calls(lambda: lifecycle_service.stop_service((CONTROLLER,)))
        self.assertEqual(calls, [CONTROLLER])

    def test_stop_of_a_v2_tree_stops_the_controller_then_the_runtime(self):
        calls = self.systemctl_calls(lambda: lifecycle_service.stop_service((CONTROLLER, RUNTIME)))
        self.assertEqual(calls, [CONTROLLER, RUNTIME])


class MigrationTest(UnitLinkBase):
    """A v1.1.x-shaped install (no runtime unit in its program set) migrates to a V2 tree."""

    def test_migration_creates_the_missing_links_reloads_before_start_and_enables_the_runtime_after_commit(self):
        self.make_v1_1_1_install()
        self.assertFalse(self.link(RUNTIME).is_symlink())
        self.assertFalse(self.link(WEB).is_symlink())

        self.update()

        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertTrue(self.link(RUNTIME).is_symlink())
        self.assertEqual(Path(os.readlink(self.link(RUNTIME))), self.world.install / RUNTIME)
        self.assertTrue(self.link(WEB).is_symlink())
        self.assertEqual(Path(os.readlink(self.link(WEB))), self.world.install / WEB)
        first_reload = self.events.index(('daemon-reload',))
        first_start = next(i for i, e in enumerate(self.events) if e[0] == 'start')
        self.assertLess(first_reload, first_start, 'daemon-reload runs before the verified start')
        self.assertIn(RUNTIME, self.starts()[-1], 'the migrated tree starts its runtime unit')
        self.assertIn(CONTROLLER, self.starts()[-1])
        self.assertEqual(self.enabled_units, [RUNTIME], 'the runtime unit is enabled after the commit')
        self.assertEqual(self.history()[-1]['result'], 'ok')

    def test_inactive_service_enables_the_runtime_unit_without_starting_it(self):
        # #127 R7: the record says the service was not active, so the runtime unit is enabled without --now. The
        # warning names the command actually used, and the unit is not started by the enable.
        self.make_v1_1_1_install()
        self.service.active = False
        self.update()
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertEqual(self.enable_verbs, [('enable', RUNTIME)],
                         'an inactive service is enabled without --now')
        self.assertEqual(self.enabled_units, [RUNTIME])

    def test_active_service_still_enables_the_runtime_unit_with_now(self):
        self.make_v1_1_1_install()
        self.update()
        self.assertEqual(self.enable_verbs, [('enable --now', RUNTIME)])

    def test_migration_starts_the_v1_1_x_tree_with_only_the_controller_when_the_transition_restores_it(self):
        self.make_v1_1_1_install()
        self.service.fail_start_for.add('v1.1.0')
        with self.assertRaisesRegex(lc.LifecycleError, 'failed its health check'):
            self.update()
        self.assertEqual(self.starts()[-1], (CONTROLLER,),
                         'the restored v1.1.x tree is verified with its own unit set: the controller only')


class EnableCrashTest(UnitLinkBase):
    """#127 F: units are enabled after commit_swap and before history and the record go. A process death (a
    BaseException) in the enable step leaves the record in phase committing; recover enables the unit again and clears
    the record. The phase marks the commit as done, so recover does not restore the old tree."""

    class Boom(BaseException):
        """A simulated process death: not an Exception, so no cleanup runs."""

    def setUp(self):
        super().setUp()
        self.record = self.world.install / storage.TRANSITION_RECORD
        self.incoming = self.world.install / storage.ROLLBACK_INCOMING

    def recover(self):
        return lc.recover(self.world.install, yes=True, environ={}, drain_timeout=60, health_seconds=2,
                          sleep=self.world.answering_sleep, clock=self.world.clock, check=lambda: True,
                          ask=lambda prompt: 'y', unit_dir=self.unit_dir)

    def test_crash_in_the_enable_step_leaves_committing_and_recover_enables_and_clears(self):
        self.make_v1_1_1_install()
        self.service.verbs.clear()
        self.enable_verbs.clear()

        def die(names, *, service_active=True):
            raise self.Boom('crash while enabling the new units')

        with mock.patch.object(lifecycle_units, '_enable_new_units', side_effect=die):
            with self.assertRaises(self.Boom):
                self.update()
        self.assertTrue(self.record.exists(), 'the record stays for recover')
        self.assertIn('"phase": "committing"', self.record.read_text(encoding='utf-8'))
        self.assertFalse(self.incoming.exists(), 'commit_swap already ran')
        history_file = self.world.install / 'updates' / 'history.json'
        crashed_history = json.loads(history_file.read_text(encoding='utf-8')) if history_file.exists() else []
        self.assertFalse(any(entry.get('result') == 'ok' for entry in crashed_history),
                         'history is appended only after the enable step')
        self.assertEqual(self.enable_verbs, [], 'nothing was enabled by the crashed run')

        self.recover()
        self.assertIn(('enable --now', RUNTIME), self.enable_verbs, 'recover enables the new unit')
        self.assertFalse(self.record.exists(), 'recover clears the record')
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertEqual(self.history()[-1]['result'], 'recovered')


class FailedHealthTest(UnitLinkBase):
    """A failed health check restores the old tree, removes the links this transition created, then reloads again."""

    def test_failed_health_removes_created_links_reloads_again_and_leaves_the_restored_units_as_declared(self):
        self.make_v1_1_1_install()
        self.service.fail_start_for.add('v1.1.0')
        with self.assertRaisesRegex(lc.LifecycleError, 'failed its health check'):
            self.update()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertFalse(self.link(RUNTIME).is_symlink(), 'the link this transition created is removed')
        self.assertFalse(self.link(WEB).is_symlink())
        self.assertEqual(self.reload_calls, 2, 'daemon-reload runs again after the links are removed')
        self.assertEqual(self.history()[-1]['result'], 'rolled_back')
        self.assertEqual(self.enabled_units, [], 'a rolled-back transition enables nothing')


class ForeignLinkTest(UnitLinkBase):
    """A file or link this install does not own at a unit path refuses before anything is stopped."""

    def test_foreign_file_at_the_runtime_path_refuses_before_stop_and_changes_nothing(self):
        self.make_v1_1_1_install()
        self.unit_dir.mkdir(exist_ok=True)
        self.link(RUNTIME).write_text('someone else\n', encoding='utf-8')
        with self.assertRaisesRegex(lc.LifecycleError, 'is not this install; refusing to replace it'):
            self.update()
        self.assertEqual(self.service.verbs, [], 'refused before any stop')
        self.assertEqual(self.events, [])
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertFalse(self.link(RUNTIME).is_symlink())
        self.assertEqual(self.link(RUNTIME).read_text(), 'someone else\n')

    def test_foreign_symlink_at_the_web_path_is_never_replaced(self):
        self.make_v1_1_1_install()
        self.unit_dir.mkdir(exist_ok=True)
        elsewhere = self.world.install.parent / 'other-web.service'
        elsewhere.write_text('[Unit]\n', encoding='utf-8')
        os.symlink(elsewhere, self.link(WEB))
        with self.assertRaisesRegex(lc.LifecycleError, 'is not this install'):
            self.update()
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(Path(os.readlink(self.link(WEB))), elsewhere, 'the foreign link is left as it was')
        self.assertEqual(self.world.tag(), 'v1.0.0')


class ForeignControllerUnitTest(UnitLinkBase):
    """#127 R8: the controller unit (autocontroller.service) at unit_dir must be absent or this install's. A foreign
    one refuses before any stop, in update, rollback and recover. An absent one is allowed."""

    def foreign_controller_unit(self):
        self.unit_dir.mkdir(exist_ok=True)
        elsewhere = self.world.install.parent / 'other-controller.service'
        elsewhere.write_text('[Unit]\n', encoding='utf-8')
        os.symlink(elsewhere, self.unit_dir / lifecycle_service.UNIT)
        return elsewhere

    def test_update_refuses_a_foreign_controller_unit_before_any_stop(self):
        self.make_v1_1_1_install()
        elsewhere = self.foreign_controller_unit()
        with self.assertRaisesRegex(lc.LifecycleError, 'is not this install'):
            self.update()
        self.assertEqual(self.service.verbs, [], 'refused before any stop')
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertEqual(Path(os.readlink(self.link(lifecycle_service.UNIT))), elsewhere, 'the foreign link is left as it was')

    def test_rollback_refuses_a_foreign_controller_unit_before_any_stop(self):
        self.update()
        self.service.verbs.clear()
        self.foreign_controller_unit()
        with self.assertRaisesRegex(lc.LifecycleError, 'is not this install'):
            self.rollback()
        self.assertEqual(self.service.verbs, [], 'refused before any stop')
        self.assertEqual(self.world.tag(), 'v1.1.0')

    def test_recover_refuses_a_foreign_controller_unit_before_any_stop(self):
        # A staged transition: the record and incoming exist, and the controller unit at unit_dir belongs to another
        # install. Recover refuses before stopping, and keeps the record and incoming.
        self.make_v1_1_1_install()
        self.update()
        self.service.verbs.clear()
        self.foreign_controller_unit()
        install = self.world.install
        record = install / storage.TRANSITION_RECORD
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(json.dumps({'id': 'x', 'action': 'update', 'from': 'v1.0.0', 'to': 'v1.1.0',
                                      'service_active': True, 'phase': 'committing', 'created_at': 1}))
        with self.assertRaisesRegex(lc.LifecycleError, 'is not this install'):
            lc.recover(install, environ={}, yes=True, ask=lambda prompt: 'y', drain_timeout=60,
                       sleep=self.world.answering_sleep, clock=self.world.clock, check=lambda: True,
                       unit_dir=self.unit_dir)
        self.assertEqual(self.service.verbs, [], 'refused before any stop')
        self.assertTrue(record.exists(), 'the record is kept')

    def test_absent_controller_unit_is_allowed(self):
        self.make_v1_1_1_install()
        self.unit_dir.mkdir(exist_ok=True)
        self.assertFalse(self.link(lifecycle_service.UNIT).exists() or self.link(lifecycle_service.UNIT).is_symlink())
        self.update()
        self.assertEqual(self.world.tag(), 'v1.1.0')


class DaemonReloadFailureTest(UnitLinkBase):
    """A daemon-reload failure is a transition failure and goes to the restore path."""

    def test_daemon_reload_failure_restores_the_old_tree_and_removes_the_links(self):
        self.make_v1_1_1_install()
        self.reload_failures = [1]
        with self.assertRaisesRegex(lc.LifecycleError, 'daemon-reload failed'):
            self.update()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertFalse(self.link(RUNTIME).is_symlink(), 'links created before the failed reload are removed')
        self.assertFalse(self.link(WEB).is_symlink())
        self.assertNotIn(('start', (CONTROLLER, RUNTIME)), self.events, 'the new units are never started')
        self.assertIn(('start', (CONTROLLER,)), self.events, 'the old tree is started again, with its own units')


class RecoverLinksTest(UnitLinkBase):
    """Recover removes the links an interrupted transition recorded, and only those that still point into this install.

    setUp installs a v1.1.x-shaped legacy tree. interrupt_with_links then runs a real update to the V2 tree and leaves
    the state of a crash: the install holds V2, rollback/incoming holds the legacy tree, and a staged record names the
    links the transition created. recover restores the legacy tree, which declares no runtime or web unit, so the
    recorded links are not needed and are removed.
    """

    def setUp(self):
        super().setUp()
        self.unit_dir.mkdir(exist_ok=True)
        self.record = self.world.install / storage.TRANSITION_RECORD
        self.incoming = self.world.install / storage.ROLLBACK_INCOMING
        self.make_v1_1_1_install()  # the tree recover restores: its program set declares only the controller unit

    def interrupt_with_links(self, links):
        """A crash in an update from the legacy tree to the V2 tree, after the swap and the link creation.

        The install holds the new V2 tree and rollback/incoming holds the legacy tree the transition replaced (the
        snapshot). recover restores incoming, so the tree it brings back is the legacy one, which declares no runtime or
        web unit. The links the record names are therefore the ones the restored tree does not need.
        """
        self.update()  # legacy -> V2: the install now holds the V2 tree
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.service.verbs.clear()
        self.events.clear()
        install = self.world.install
        # rollback/incoming is the legacy tree the transition replaced, copied from the snapshot the update kept.
        shutil.rmtree(self.incoming, ignore_errors=True)
        shutil.copytree(install / 'rollback' / 'previous', self.incoming)
        for unit in links:
            if not self.link(unit).is_symlink():
                os.symlink(install / unit, self.link(unit))
        self.record.parent.mkdir(mode=0o700, exist_ok=True)
        self.record.write_text(json.dumps({'id': 'x', 'action': 'update', 'from': 'v1.0.0', 'to': 'v1.1.0',
                                           'service_active': True, 'phase': 'staged', 'created_at': 1,
                                           'links': list(links)}))
        self.assertEqual(self.world.tag(), 'v1.1.0')  # precondition: the install holds the new V2 tree, as in a crash

    def recover(self):
        return lc.recover(self.world.install, yes=True, environ={}, drain_timeout=60, health_seconds=2,
                          sleep=self.world.answering_sleep, clock=self.world.clock, check=lambda: True,
                          ask=lambda prompt: 'y', unit_dir=self.unit_dir)

    def test_recover_removes_the_recorded_links_the_restored_tree_does_not_need(self):
        self.interrupt_with_links([RUNTIME, WEB])
        self.recover()
        self.assertFalse(self.link(RUNTIME).is_symlink(), 'a recorded link is removed by recover')
        self.assertFalse(self.link(WEB).is_symlink())
        self.assertFalse(self.record.exists())
        self.assertGreaterEqual(self.reload_calls, 1, 'recover reloads systemd after removing the links')

    def test_recover_leaves_a_recorded_path_that_is_now_foreign_alone(self):
        self.interrupt_with_links([])
        self.link(RUNTIME).unlink()  # the update's own link: replaced below by a foreign regular file
        self.link(RUNTIME).write_text('someone else\n', encoding='utf-8')
        self.record.write_text(json.dumps({'id': 'x', 'action': 'update', 'from': 'v1.0.0', 'to': 'v1.1.0',
                                           'service_active': True, 'phase': 'staged', 'created_at': 1,
                                           'links': [RUNTIME]}))
        self.recover()
        self.assertEqual(self.link(RUNTIME).read_text(), 'someone else\n')


class RecoverEnableVerbTest(UnitLinkBase):
    """#127 G5: recover's committing branch enables the runtime unit it links. With the service inactive the record says
    so, and the enable is `enable` without --now and nothing is started. With the service active it is `enable --now`.
    The real _enable_new_units runs here (the Base recorder would hide the verb); subprocess.run is recorded, not run.
    """

    def setUp(self):
        super().setUp()
        self.unit_dir.mkdir(exist_ok=True)
        self.make_v1_1_1_install()
        self.update()  # legacy -> V2: a completed transition, so rollback/incoming is gone
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertFalse((self.world.install / storage.ROLLBACK_INCOMING).exists())
        self.record = self.world.install / storage.TRANSITION_RECORD
        lifecycle_units._enable_new_units = REAL_ENABLE_NEW_UNITS  # Base.setUp restores the real function at teardown
        self.service.verbs.clear()
        self.events.clear()

    def write_committing(self, service_active: bool):
        self.record.parent.mkdir(mode=0o700, exist_ok=True)
        self.record.write_text(json.dumps({'id': 'x', 'action': 'update', 'from': 'v1.0.0', 'to': 'v1.1.0',
                                           'service_active': service_active, 'phase': 'committing', 'created_at': 1,
                                           'links': [RUNTIME]}))

    def recover_recording_systemctl(self):
        calls: list[list[str]] = []

        def fake_run(argv, **kw):
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')
        with mock.patch.object(subprocess, 'run', side_effect=fake_run):
            result = lc.recover(self.world.install, yes=True, environ={}, drain_timeout=60, health_seconds=2,
                                sleep=self.world.answering_sleep, clock=self.world.clock, check=lambda: True,
                                ask=lambda prompt: 'y', unit_dir=self.unit_dir)
        return result, calls

    def test_inactive_service_enables_the_runtime_unit_without_now_and_starts_nothing(self):
        self.service.active = False
        self.write_committing(service_active=False)
        result, calls = self.recover_recording_systemctl()
        self.assertEqual([c for c in calls if 'enable' in c], [['systemctl', '--user', 'enable', RUNTIME]],
                         'an inactive service is enabled without --now')
        self.assertFalse(any('--now' in c or 'start' in c for c in calls), calls)
        self.assertEqual(self.service.verbs, [], 'nothing is started or stopped for an inactive service')
        self.assertEqual(self.starts(), [])
        self.assertIn('service left stopped', result)
        self.assertFalse(self.record.exists())

    def test_active_service_enables_the_runtime_unit_with_now(self):
        self.service.active = True
        self.write_committing(service_active=True)
        result, calls = self.recover_recording_systemctl()
        self.assertIn(['systemctl', '--user', 'enable', '--now', RUNTIME], calls)
        self.assertFalse([c for c in calls if 'enable' in c and '--now' not in c], calls)
        self.assertIn('service left running', result)
        self.assertFalse(self.record.exists())


class NoUnitDirTest(UnitLinkBase):
    """The library default (unit_dir None) links nothing, as before this slice."""

    def test_update_without_a_unit_dir_creates_no_links_and_reloads_nothing(self):
        self.make_v1_1_1_install()
        self.update(unit_dir=None)
        self.assertEqual(os.listdir(self.unit_dir), [])
        self.assertEqual(self.reload_calls, 0)
        self.assertEqual(self.world.tag(), 'v1.1.0')


class SimulatedCrash(BaseException):
    """A process death between two steps: not an error the transition handles, so nothing below it runs."""


class CommittedRollbackTest(UnitLinkBase):
    """#127: a committed rollback to a tree that does not declare the runtime or web unit retires those units.

    Migrating to V2 creates both unit links. The enablement that `systemctl --user enable` leaves in default.target.wants
    is written by hand here, as systemd writes it (the enable itself is recorded, never run). The rollback restores the
    v1.1.x tree, which declares only the controller unit. The units it does not declare are stopped, their wants link
    and then their unit link are removed, and daemon-reload runs once after that. Only the controller is started.
    """

    def setUp(self):
        super().setUp()
        self.wants = self.unit_dir / 'default.target.wants'
        self.stop_codes: dict[str, int] = {}  # unit -> exit code of its `stop` (default 0)
        real_systemctl = lifecycle_service.systemctl
        self.addCleanup(setattr, lifecycle_service, 'systemctl', real_systemctl)

        def fake_systemctl(*verb, timeout=120, unit=lifecycle_service.UNIT):
            self.events.append(('systemctl', verb[0], unit, os.path.lexists(self.link(unit))))
            return self.stop_codes.get(unit, 0) if verb == ('stop',) else 0
        lifecycle_service.systemctl = fake_systemctl

    def enable_by_hand(self, unit: str, through_unit_link: bool = True):
        self.wants.mkdir(parents=True, exist_ok=True)
        os.symlink(self.link(unit) if through_unit_link else self.world.install / unit, self.wants / unit)

    def migrate_to_v2(self):
        self.make_v1_1_1_install()
        self.update()
        self.assertEqual(self.world.tag(), 'v1.1.0')
        for unit in (RUNTIME, WEB):
            self.enable_by_hand(unit)
        self.events.clear()

    def roll_back(self, unit_dir=True):
        extra = {'unit_dir': self.unit_dir} if unit_dir else {}
        return lc.rollback(self.world.install, **self.world.rollback_kw(**extra))

    def stops(self):
        return [e for e in self.events if e[0] == 'systemctl' and e[1] == 'stop']

    def recover(self):
        return lc.recover(self.world.install, yes=True, environ={}, drain_timeout=60, health_seconds=2,
                          sleep=self.world.answering_sleep, clock=self.world.clock, check=lambda: True,
                          ask=lambda prompt: 'y', unit_dir=self.unit_dir)

    def crash_after_commit(self):
        """The rollback commits, then the process dies before the unit cleanup starts."""
        with mock.patch.object(lifecycle_units, '_retire_undeclared_units', side_effect=SimulatedCrash):
            with self.assertRaises(SimulatedCrash):
                self.roll_back()
        self.assertEqual(self.world.tag(), 'v1.0.0', 'the rollback is committed')
        self.assertTrue((self.world.install / storage.TRANSITION_RECORD).exists(), 'the record is kept for recover')

    def assert_retired(self, units=(RUNTIME, WEB)):
        for unit in units:
            self.assertFalse(self.link(unit).is_symlink(), f'{unit}: unit link removed')
            self.assertFalse((self.wants / unit).is_symlink(), f'{unit}: enablement link removed')

    def test_committed_rollback_to_a_v1_1_x_tree_removes_the_units_it_does_not_declare(self):
        self.migrate_to_v2()
        unlinks: list[str] = []
        real_unlink = Path.unlink

        def recording_unlink(path, missing_ok=False):
            if path.parent in (self.unit_dir, self.wants):
                unlinks.append(path.relative_to(self.unit_dir).as_posix())
            real_unlink(path, missing_ok=missing_ok)

        with mock.patch.object(Path, 'unlink', recording_unlink):
            result = self.roll_back()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertNotIn('warning', result)
        self.assert_retired()
        for unit in (RUNTIME, WEB):
            self.assertLess(unlinks.index(f'default.target.wants/{unit}'), unlinks.index(unit),
                            f'{unit}: the wants link goes before the unit link')
        stops = self.stops()
        self.assertEqual(sorted(e[2] for e in stops), sorted([RUNTIME, WEB]))
        self.assertTrue(all(e[3] for e in stops), 'each unit is stopped while its unit link still exists')
        last_stop = max(i for i, e in enumerate(self.events) if e[0] == 'systemctl')
        self.assertGreater(max(i for i, e in enumerate(self.events) if e == ('daemon-reload',)), last_stop,
                           'daemon-reload follows the removal')
        self.assertTrue(self.starts())
        for units in self.starts():
            self.assertEqual(units, (CONTROLLER,), 'only the controller unit is started')
        self.assertFalse([e for e in self.events if e[0] == 'systemctl' and e[1] == 'start'])
        self.assertEqual(self.history()[-1]['result'], 'ok')

    def test_committed_rollback_to_v1_1_x_does_not_try_restart_the_retired_web_unit(self):
        # #127 R11: the web unit is retired by this rollback, so the web restart note must neither restart it nor warn
        # about it. The fixture stubs _try_restart_web; this test restores the real helper and records every systemctl
        # call it makes, so a try-restart of the retired unit would be seen.
        self.migrate_to_v2()
        lifecycle_units._try_restart_web = RESTART_HELPER
        argv_calls: list[list[str]] = []

        def fake_run(argv, **kw):
            argv_calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')

        with mock.patch.object(subprocess, 'run', side_effect=fake_run):
            result = self.roll_back()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assert_retired()
        restarts = [argv for argv in argv_calls if argv[1:3] == ['--user', 'try-restart']]
        self.assertEqual(restarts, [], 'no web try-restart after a rollback that retired the web unit')
        self.assertNotIn('web service restart failed', result)
        self.assertNotIn('try-restart', result)

    def test_v2_to_v2_rollback_keeps_both_units_linked_and_stops_neither(self):
        self.update()  # the World's v1.0.0 (both units declared) to v1.1.0 (both declared): links created
        for unit in (RUNTIME, WEB):
            self.enable_by_hand(unit)
        self.events.clear()
        self.roll_back()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertTrue(self.link(RUNTIME).is_symlink())
        self.assertTrue(self.link(WEB).is_symlink())
        self.assertTrue((self.wants / RUNTIME).is_symlink())
        self.assertTrue((self.wants / WEB).is_symlink())
        self.assertEqual([e for e in self.events if e[0] == 'systemctl'], [], 'no unit is stopped through the helper')
        self.assertEqual(self.history()[-1]['result'], 'ok')

    def test_foreign_unit_link_and_foreign_enablement_link_are_never_touched(self):
        self.migrate_to_v2()
        elsewhere = self.world.install.parent / 'elsewhere.service'
        elsewhere.write_text('[Unit]\n', encoding='utf-8')
        os.unlink(self.link(RUNTIME))
        os.symlink(elsewhere, self.link(RUNTIME))  # a foreign unit link: the runtime unit's wants link resolves through it
        os.unlink(self.wants / WEB)
        os.symlink(elsewhere, self.wants / WEB)  # a foreign enablement link; the web unit link is still ours
        self.roll_back()
        self.assertEqual(os.readlink(self.link(RUNTIME)), str(elsewhere))
        self.assertEqual(os.readlink(self.wants / WEB), str(elsewhere))
        self.assertEqual([e[2] for e in self.stops()], [WEB], 'only the unit with an owned link is stopped')
        self.assertFalse(self.link(WEB).is_symlink(), 'the web unit link is ours and goes')
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_a_failed_stop_still_removes_the_links_warns_and_the_rollback_stays_committed(self):
        result = self.roll_back_with_failed_runtime_stop('active')
        self.assertIn(f'warning: systemctl --user stop {RUNTIME} failed', result)
        self.assertIn('run it by hand', result)

    def test_a_failed_stop_of_a_unit_whose_state_is_unreadable_warns(self):
        self.assertIn(f'warning: systemctl --user stop {RUNTIME} failed',
                      self.roll_back_with_failed_runtime_stop('unreadable'))

    def test_a_failed_stop_of_a_unit_that_is_not_running_is_no_warning(self):
        # Real systemd: the transition stopped the runtime and its unit file is gone, so the unit is not loaded any more
        # and `stop` exits 5 with nothing running (seen in the VM upgrade scenario).
        self.assertNotIn('warning', self.roll_back_with_failed_runtime_stop('inactive'))

    def roll_back_with_failed_runtime_stop(self, state: str) -> str:
        self.migrate_to_v2()
        self.stop_codes[RUNTIME] = 5
        real_state = lifecycle_service.unit_state

        def fake_state(unit=lifecycle_service.UNIT, timeout=120):
            if unit != RUNTIME:
                return real_state(unit, timeout)
            if state == 'unreadable':
                raise lc.LifecycleError('systemctl show failed')
            return {'ActiveState': state, 'SubState': 'running' if state == 'active' else 'dead', 'MainPID': 0,
                    'NRestarts': 0}
        with mock.patch.object(lifecycle_service, 'unit_state', fake_state):
            result = self.roll_back()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assert_retired()
        self.assertEqual(self.history()[-1]['result'], 'ok')
        return result

    def test_a_failed_daemon_reload_after_the_removal_warns_and_the_rollback_stays_committed(self):
        self.migrate_to_v2()

        def reload_fails_once_the_units_are_gone():
            self.events.append(('daemon-reload',))
            if not os.path.lexists(self.link(RUNTIME)):
                raise lc.LifecycleError('systemctl daemon-reload failed; run it manually')
        lifecycle_units._daemon_reload = reload_fails_once_the_units_are_gone
        result = self.roll_back()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertIn('warning: systemctl --user daemon-reload failed', result)
        self.assert_retired()
        self.assertEqual(self.history()[-1]['result'], 'ok')

    def test_a_crash_after_commit_is_finished_by_recover(self):
        self.migrate_to_v2()
        self.crash_after_commit()
        self.assertTrue(self.link(RUNTIME).is_symlink(), 'the crash left the links in place')
        self.events.clear()
        result = self.recover()
        self.assertNotIn('warning', result)
        self.assert_retired()
        self.assertEqual([e[2] for e in self.stops()], [RUNTIME, WEB])
        self.assertFalse((self.world.install / storage.TRANSITION_RECORD).exists())
        self.assertEqual(self.history()[-1]['result'], 'recovered')

    def test_recover_finishes_a_cleanup_with_one_unit_half_removed(self):
        self.migrate_to_v2()
        self.crash_after_commit()
        os.unlink(self.wants / RUNTIME)  # the crash came between RUNTIME's wants link and its unit link
        self.recover()
        self.assert_retired()
        self.assertFalse((self.world.install / storage.TRANSITION_RECORD).exists())

    def test_recover_finishes_a_unit_whose_unit_link_is_gone_but_whose_enablement_link_is_still_ours(self):
        self.migrate_to_v2()
        self.crash_after_commit()
        os.unlink(self.wants / RUNTIME)
        os.unlink(self.link(RUNTIME))
        os.symlink(self.world.install / RUNTIME, self.wants / RUNTIME)  # ours: it resolves into this install
        self.events.clear()
        self.recover()
        self.assertFalse((self.wants / RUNTIME).is_symlink())
        self.assertIn(RUNTIME, [e[2] for e in self.stops()], 'a unit with an owned enablement link is stopped')
        self.assertFalse(self.link(WEB).is_symlink())

    def test_a_rollback_without_a_unit_dir_changes_no_unit_link_and_runs_no_systemctl(self):
        self.migrate_to_v2()
        result = self.roll_back(unit_dir=False)
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertNotIn('warning', result)
        self.assertTrue(self.link(RUNTIME).is_symlink())
        self.assertTrue(self.link(WEB).is_symlink())
        self.assertTrue((self.wants / RUNTIME).is_symlink())
        self.assertEqual([e for e in self.events if e[0] in ('systemctl', 'daemon-reload')], [])


if __name__ == '__main__':
    unittest.main()
