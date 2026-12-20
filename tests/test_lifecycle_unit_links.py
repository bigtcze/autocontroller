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
import lifecycle as lc  # noqa: E402
import storage  # noqa: E402
from test_lifecycle_update import Base  # noqa: E402

RUNTIME = lc.RUNTIME_UNIT
WEB = lc.WEB_UNIT
CONTROLLER = lc.UNIT
V1_1_CONTROLLER_ONLY = {'executable': (), 'data': (CONTROLLER,), 'dirs': ()}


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
        lc.start_service = logged_start
        lc.stop_service = logged_stop
        self.reload_failures: list[int] = []  # call numbers (1-based) of daemon-reload that must fail
        self.reload_calls = 0

        def logged_reload():
            self.reload_calls += 1
            self.events.append(('daemon-reload',))
            if self.reload_calls in self.reload_failures:
                raise lc.LifecycleError('systemctl daemon-reload failed; run it manually')
        lc._daemon_reload = logged_reload

    def update(self, **kw):
        kw.setdefault('unit_dir', self.unit_dir)
        kw.setdefault('web_venv', lambda target, stage: None)
        return super().update(**kw)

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
        calls = self.systemctl_calls(lambda: lc.start_service((CONTROLLER,)))
        self.assertEqual(calls, [CONTROLLER])

    def test_start_of_a_v2_tree_starts_the_runtime_unit_then_the_controller(self):
        calls = self.systemctl_calls(lambda: lc.start_service((CONTROLLER, RUNTIME)))
        self.assertEqual(calls, [RUNTIME, CONTROLLER])

    def test_stop_of_a_v1_1_x_tree_never_touches_a_runtime_unit_it_does_not_declare(self):
        calls = self.systemctl_calls(lambda: lc.stop_service((CONTROLLER,)))
        self.assertEqual(calls, [CONTROLLER])

    def test_stop_of_a_v2_tree_stops_the_controller_then_the_runtime(self):
        calls = self.systemctl_calls(lambda: lc.stop_service((CONTROLLER, RUNTIME)))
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

    def test_migration_starts_the_v1_1_x_tree_with_only_the_controller_when_the_transition_restores_it(self):
        self.make_v1_1_1_install()
        self.service.fail_start_for.add('v1.1.0')
        with self.assertRaisesRegex(lc.LifecycleError, 'failed its health check'):
            self.update()
        self.assertEqual(self.starts()[-1], (CONTROLLER,),
                         'the restored v1.1.x tree is verified with its own unit set: the controller only')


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


class NoUnitDirTest(UnitLinkBase):
    """The library default (unit_dir None) links nothing, as before this slice."""

    def test_update_without_a_unit_dir_creates_no_links_and_reloads_nothing(self):
        self.make_v1_1_1_install()
        self.update(unit_dir=None)
        self.assertEqual(os.listdir(self.unit_dir), [])
        self.assertEqual(self.reload_calls, 0)
        self.assertEqual(self.world.tag(), 'v1.1.0')


if __name__ == '__main__':
    unittest.main()
