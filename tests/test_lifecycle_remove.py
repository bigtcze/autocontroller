"""Offline tests for `remove`: guard-before-prompt, in-flight refusal, atomic config, local-data safety.

Checkouts are real git repos under a temporary `repositories` root, with a bare local upstream.
systemctl and the service are stand-ins; no network, real HOME or real service is touched.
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
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import controller_db as cdb  # noqa: E402
import lifecycle as lc  # noqa: E402
import lifecycle_base  # noqa: E402
import lifecycle_removal  # noqa: E402
import lifecycle_service  # noqa: E402
import storage  # noqa: E402
from test_lifecycle_update import World, FakeService  # noqa: E402

GIT_ENV = {'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.invalid',
           'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.invalid',
           'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
           'PATH': os.environ.get('PATH', '/usr/bin:/bin')}
REPO = 'example-owner/demo'


def git(cwd, *args) -> str:
    return subprocess.run(['git', *args], cwd=str(cwd), env=GIT_ENV, capture_output=True, text=True,
                          check=True, timeout=120).stdout.strip()


class RemoveBase(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.addCleanup(self.world.cleanup)
        self.base = Path(tempfile.mkdtemp(prefix='remove-root-'))
        self.addCleanup(lambda: shutil.rmtree(self.base, ignore_errors=True))
        self.repositories = self.base / 'repositories'
        self.repositories.mkdir()
        self.upstream = self.base / 'upstream.git'
        git(self.base, 'init', '-q', '--bare', str(self.upstream))
        self.checkout = self.repositories / 'demo-1234'
        self.make_checkout()
        self.calls: list[tuple] = []
        self.order: list[str] = []  # the systemctl stop order, as the real stop_service issues it
        self.service = FakeService(self.world.install)
        # The service-state names are read by lifecycle_service's own functions: patch the owner.
        saved = {n: getattr(lifecycle_service, n) for n in ('systemctl', 'service_active', 'unit_state', 'stop_service',
                                                            'start_service')}
        self.addCleanup(lambda: [setattr(lifecycle_service, n, v) for n, v in saved.items()])
        self.real_stop_service = saved['stop_service']
        self.real_start_service = saved['start_service']
        lifecycle_service.service_active = self.service.is_active
        lifecycle_service.unit_state = self.service.unit_state  # N1: no fixture may reach the real systemctl show
        lifecycle_service.stop_service = self.service.stop
        lifecycle_service.start_service = self.service.start
        lifecycle_service.systemctl = self.fake_systemctl
        self.write_config([self.project()])
        self.pdir = self.world.install / 'state' / 'projects' / 'demo-1234'
        self.pdir.mkdir(parents=True)
        (self.world.install / 'state' / 'memory').mkdir(parents=True)
        self.db = cdb.register_project(self.world.install / 'state', 'demo-1234', REPO, self.checkout)
        cdb.seed_memory_counters(self.world.install / 'state', {'search_total': 1})

    def seed_task(self, checkpoint=None, marker=None):
        """Seed the owned task (and an unreleased execution) of demo-1234 in controller.db."""
        store = storage.Store(self.db)
        self.addCleanup(store.close)
        worker = SimpleNamespace(name='demo-1234', db=store)
        if checkpoint is not None:
            cdb.seed_checkpoint(worker, {'url': '', 'kind': 'issue', 'number': 1, **checkpoint})
        if marker is not None:
            cdb.seed_marker(self.world.install / 'state', 'demo-1234', marker)

    def project_row(self):
        store = storage.Store(self.db, readonly=True)
        try:
            return next(p for p in store.load_projects() if p['name'] == 'demo-1234')
        finally:
            store.close()

    def fake_systemctl(self, *verb, timeout=120, unit=lifecycle_service.UNIT):
        self.calls.append(verb)
        if verb == ('disable', '--now'):
            self.service.active = False
        if verb in (('stop',), ('start',)):
            # The real stop_service and start_service issue these for the controller and the runtime unit; record each.
            self.order.append(f'{verb[0]}-{"controller" if unit == lifecycle_service.UNIT else "runtime"}')
        return 0

    def make_checkout(self, *, push=True):
        git(self.repositories, 'init', '-q', '-b', 'main', str(self.checkout))
        git(self.checkout, 'remote', 'add', 'origin', f'https://github.com/{REPO}.git')
        (self.checkout / 'a.txt').write_text('a\n')
        git(self.checkout, 'add', '-A')
        git(self.checkout, 'commit', '-q', '-m', 'init')
        if push:
            git(self.checkout, 'config', 'url.' + str(self.upstream) + '.insteadOf', f'https://github.com/{REPO}.git')
            git(self.checkout, 'push', '-q', '-u', 'origin', 'main')

    def project(self, **extra):
        return {'name': 'demo-1234', 'enabled': True, 'repo': REPO, 'directory': str(self.checkout), **extra}

    def write_config(self, projects):
        (self.world.install / 'config.json').write_text(json.dumps({'projects': projects}) + '\n')

    def config(self):
        return json.loads((self.world.install / 'config.json').read_text())

    def remove(self, repo=REPO, *, environ=None, ask=lambda prompt: 'y', **kw):
        prompts: list[str] = []

        def recording_ask(prompt):
            prompts.append(prompt)
            return ask(prompt)
        kw.setdefault('yes', True)
        kw.setdefault('drain_timeout', 60)
        kw.setdefault('sleep', self.world.answering_sleep)
        kw.setdefault('clock', self.world.clock)
        kw.setdefault('repositories', self.repositories)
        result = lc.remove(self.world.install, repo, environ=environ or {}, ask=recording_ask, **kw)
        return result, prompts


class GuardAndParseTest(RemoveBase):
    def test_agent_session_refuses_before_any_prompt(self):
        prompts = []
        with self.assertRaisesRegex(lc.LifecycleError, 'agent session'):
            lc.remove(self.world.install, REPO, environ={'AUTONOMY_OPENCODE': '/x'}, yes=False,
                      ask=lambda p: prompts.append(p) or 'y', repositories=self.repositories)
        self.assertEqual(prompts, [])
        self.assertEqual(len(self.config()['projects']), 1)

    def test_repo_match_is_case_insensitive(self):
        result, _ = self.remove('https://GITHUB.com/Example-Owner/DEMO.git', delete_local_data=False)
        self.assertEqual(self.config()['projects'], [])
        self.assertIn('removed example-owner/demo', result.lower())

    def test_unknown_repository_refuses_without_change(self):
        with self.assertRaisesRegex(lc.LifecycleError, 'is not configured'):
            self.remove('example-owner/other')
        self.assertEqual(len(self.config()['projects']), 1)

    def test_bad_repo_argument_refuses(self):
        for bad in ('not a repo', 'https://example.com/a/b', 'owner/..'):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(lc.LifecycleError, 'expected a GitHub repository'):
                    self.remove(bad)

    def test_duplicate_repo_entries_refuse(self):
        self.write_config([self.project(), self.project(name='demo-5678')])
        with self.assertRaisesRegex(lc.LifecycleError, 'more than once'):
            self.remove()

    def test_unsafe_project_name_refuses(self):
        self.write_config([self.project(name='../escape')])
        with self.assertRaisesRegex(lc.LifecycleError, 'project name is unsafe'):
            self.remove()

    def test_declined_confirmation_changes_nothing(self):
        with self.assertRaisesRegex(lc.LifecycleError, 'cancelled'):
            self.remove(yes=False, ask=lambda p: 'n')
        self.assertEqual(len(self.config()['projects']), 1)
        self.assertEqual(self.calls, [])


class InFlightTest(RemoveBase):
    def test_unfinished_task_refuses_without_force(self):
        self.seed_task(checkpoint={'phase': 'ci'})
        with self.assertRaisesRegex(lc.LifecycleError, 'in-flight cycle.*unfinished task'):
            self.remove()
        self.assertEqual(len(self.config()['projects']), 1)
        self.assertEqual(self.calls, [])
        self.assertTrue(self.service.active)

    def test_wrapper_execution_refuses_without_force(self):
        # The marker is an unreleased execution: it refuses even when no checkpoint is left.
        self.seed_task(marker={'title': 'demo issue 1', 'status': 'running'})
        with self.assertRaisesRegex(lc.LifecycleError, 'in-flight cycle.*wrapper execution'):
            self.remove()
        self.assertEqual(len(self.config()['projects']), 1)

    def test_force_removes_and_keeps_the_rows(self):
        self.seed_task(checkpoint={'phase': 'ci'}, marker={'title': 'demo issue 1', 'status': 'running'})
        self.remove(force=True)
        self.assertEqual(self.config()['projects'], [])
        self.assertIsNone(self.project_row()['removed_at'])
        store = storage.Store(self.db, readonly=True)
        try:
            self.assertEqual(store.load_checkpoint('demo-1234').get('phase'), 'ci')
            self.assertIsNotNone(store.load_marker('demo-1234'))
        finally:
            store.close()

    def test_a_parked_task_does_not_block_forced_local_data_deletion(self):
        with mock.patch.object(lifecycle_removal, 'in_flight', return_value=['parked task']):
            with self.assertRaisesRegex(lc.LifecycleError, 'parked task'):
                self.remove(delete_local_data=True)
            self.assertIn('deleted checkout', self.remove(force=True, delete_local_data=True)[0])

    def test_force_cannot_combine_with_local_data_deletion(self):
        self.seed_task(checkpoint={'phase': 'ci'})
        with self.assertRaisesRegex(lc.LifecycleError, 'cannot run while a cycle is in flight'):
            self.remove(force=True, delete_local_data=True)
        self.assertTrue(self.checkout.exists())


class InFlightWithoutDbTest(RemoveBase):
    """Before activation the legacy cycle files still guard removal; controller.db does not exist yet."""

    def test_legacy_cycle_file_refuses_without_a_database(self):
        (self.pdir / 'cycle.pending').write_text('')
        (self.world.install / 'state' / storage.DB_NAME).unlink()
        self.assertEqual(lifecycle_removal.in_flight(self.world.install / 'state', 'demo-1234'), ['cycle.pending'])

    def test_removal_without_a_database_never_creates_one(self):
        (self.world.install / 'state' / storage.DB_NAME).unlink()
        self.remove(delete_local_data=True)
        self.assertFalse((self.world.install / 'state' / storage.DB_NAME).exists())


class ConfigAndServiceTest(RemoveBase):
    def test_last_project_disables_service_now(self):
        self.remove()
        self.assertIn(('disable', '--now'), self.calls)
        self.assertFalse(self.service.active)

    def test_other_projects_remaining_restarts_instead_of_disabling(self):
        self.write_config([self.project(), self.project(name='other-9999', repo='example-owner/other')])
        self.remove()
        self.assertEqual([p['name'] for p in self.config()['projects']], ['other-9999'])
        self.assertNotIn(('disable', '--now'), self.calls)
        self.assertIn('start', self.service.verbs)
        self.assertTrue(self.service.active)

    def test_inactive_service_is_stopped_idempotently_but_never_started_when_projects_remain(self):
        # S4: stop is always issued (idempotent); an inactive service is never started by remove.
        self.write_config([self.project(), self.project(name='other-9999', repo='example-owner/other')])
        self.service.active = False
        self.remove()
        self.assertNotIn('start', self.service.verbs)

    def test_running_service_is_drained_before_config_write(self):
        seen = {}
        original = self.service.stop

        def spy(units=None):
            seen['request_existed_at_stop'] = (self.world.state_dir / lifecycle_service.DRAIN_REQUEST).exists()
            original(units)
        lifecycle_service.stop_service = spy
        self.remove()
        self.assertTrue(seen['request_existed_at_stop'])
        self.assertFalse((self.world.state_dir / lifecycle_service.DRAIN_REQUEST).exists())

    def test_config_write_failure_restores_service_and_keeps_config(self):
        original = lifecycle_base._write_json

        def failing(path, value):
            # Only the config write fails; the drain request must still be written so the stop happens.
            if Path(path).name == 'config.json':
                raise OSError('disk full')
            return original(path, value)
        lifecycle_base._write_json = failing
        try:
            with self.assertRaises(OSError):
                self.remove()
        finally:
            lifecycle_base._write_json = original
        self.assertEqual(len(self.config()['projects']), 1)
        self.assertEqual(self.service.verbs, ['stop', 'start'])
        self.assertTrue(self.service.active)

    def test_config_is_written_atomically_without_temp_leftovers(self):
        self.write_config([self.project(), self.project(name='other-9999', repo='example-owner/other')])
        self.remove()
        self.assertFalse((self.world.install / '.config.json.tmp').exists())
        json.loads((self.world.install / 'config.json').read_text())


class PendingTransitionRefusalTest(RemoveBase):
    """#127 D: remove is a settings write, so a pending transition refuses it before anything is stopped or written."""

    def test_remove_refuses_while_a_transition_is_pending_and_changes_nothing(self):
        self.write_config([self.project(), self.project(name='other-9999', repo='example-owner/other')])
        (self.world.install / 'rollback' / 'incoming').mkdir(parents=True)
        config_before = (self.world.install / 'config.json').read_bytes()
        with self.assertRaisesRegex(lc.LifecycleError, 'the project list cannot be changed now: rollback/incoming exists'
                                                       ) as ctx:
            self.remove()
        self.assertIn('--recover', str(ctx.exception), 'the message names the recover command')
        self.assertEqual((self.world.install / 'config.json').read_bytes(), config_before,
                         'config.json is byte-identical')
        self.assertEqual(self.service.verbs, [], 'nothing is stopped')
        self.assertEqual(self.calls, [], 'no unit is disabled')
        self.assertTrue(self.service.active, 'the service keeps running')


class KeepByDefaultTest(RemoveBase):
    def test_default_keeps_checkout_state_and_memory(self):
        cdb.seed_memory_grant(self.world.install / 'state', 'demo-1234',
                              {'token': 'tok-keep', 'repo': REPO, 'kind': 'issue', 'number': 1, 'used': 0,
                               'queries': [], 'returned': [], 'records': 0, 'feedback': 0})
        result, _ = self.remove()
        self.assertTrue(self.checkout.is_dir())
        self.assertTrue((self.checkout / '.git').is_dir())
        self.assertTrue(self.pdir.is_dir())
        self.assertEqual(cdb.read_memory_counters(self.world.install / 'state'), {'search_total': 1})
        self.assertIsNotNone(cdb.read_memory_grant(self.world.install / 'state', 'demo-1234'))
        self.assertIn('kept checkout', result)
        self.assertIn('memory and GitHub state kept', result)


class DeleteLocalDataTest(RemoveBase):
    def test_clean_pushed_checkout_is_deleted_with_its_state_only(self):
        other = self.world.install / 'state' / 'projects' / 'other-9999'
        other.mkdir(parents=True)
        self.remove(delete_local_data=True)
        self.assertFalse(self.checkout.exists())
        self.assertFalse(self.pdir.exists())
        self.assertTrue(other.is_dir())
        self.assertEqual(cdb.read_memory_counters(self.world.install / 'state'), {'search_total': 1})

    def test_delete_local_data_marks_the_project_row_removed(self):
        self.remove(delete_local_data=True)
        self.assertIsNotNone(self.project_row()['removed_at'])

    def test_uncommitted_change_refuses_and_keeps_checkout(self):
        (self.checkout / 'a.txt').write_text('dirty\n')
        with self.assertRaisesRegex(lc.LifecycleError, 'uncommitted'):
            self.remove(delete_local_data=True)
        self.assertTrue(self.checkout.exists())
        self.assertEqual(len(self.config()['projects']), 1)

    def test_untracked_file_refuses(self):
        (self.checkout / 'new.txt').write_text('x')
        with self.assertRaisesRegex(lc.LifecycleError, 'uncommitted'):
            self.remove(delete_local_data=True)

    def test_unpushed_commit_refuses(self):
        (self.checkout / 'b.txt').write_text('b\n')
        git(self.checkout, 'add', '-A')
        git(self.checkout, 'commit', '-q', '-m', 'local only')
        with self.assertRaisesRegex(lc.LifecycleError, 'not pushed'):
            self.remove(delete_local_data=True)
        self.assertTrue(self.checkout.exists())

    def test_no_upstream_refuses(self):
        git(self.checkout, 'branch', '--unset-upstream')
        with self.assertRaisesRegex(lc.LifecycleError, 'no upstream'):
            self.remove(delete_local_data=True)
        self.assertTrue(self.checkout.exists())

    def test_checkout_outside_repositories_refuses(self):
        outside = self.base / 'elsewhere'
        shutil.move(str(self.checkout), str(outside))
        self.write_config([self.project(directory=str(outside))])
        with self.assertRaisesRegex(lc.LifecycleError, 'not directly under'):
            self.remove(delete_local_data=True)
        self.assertTrue(outside.is_dir())

    def test_symlinked_checkout_refuses(self):
        link = self.repositories / 'linked'
        link.symlink_to(self.checkout)
        self.write_config([self.project(directory=str(link))])
        with self.assertRaisesRegex(lc.LifecycleError, 'missing or a link'):
            self.remove(delete_local_data=True)
        self.assertTrue(self.checkout.is_dir())

    def test_relative_directory_refuses(self):
        self.write_config([self.project(directory='demo-1234')])
        with self.assertRaisesRegex(lc.LifecycleError, 'not absolute'):
            self.remove(delete_local_data=True)

    def test_origin_mismatch_refuses(self):
        git(self.checkout, 'remote', 'set-url', 'origin', 'https://github.com/example-owner/other.git')
        with self.assertRaisesRegex(lc.LifecycleError, 'origin does not match'):
            self.remove(delete_local_data=True)
        self.assertTrue(self.checkout.is_dir())

    def test_stash_refuses(self):
        (self.checkout / 'a.txt').write_text('stash me\n')
        git(self.checkout, 'stash', 'push', '-q')
        with self.assertRaisesRegex(lc.LifecycleError, 'stashed'):
            self.remove(delete_local_data=True)

    def test_delete_refusal_happens_before_any_service_or_config_change(self):
        (self.checkout / 'a.txt').write_text('dirty\n')
        with self.assertRaises(lc.LifecycleError):
            self.remove(delete_local_data=True)
        self.assertEqual(self.calls, [])
        self.assertTrue(self.service.active)
        self.assertEqual(len(self.config()['projects']), 1)

    # B4: a deletable checkout must hold nothing that exists only locally.
    def test_unpushed_local_branch_refuses(self):
        git(self.checkout, 'branch', 'feature')
        git(self.checkout, 'checkout', '-q', 'feature')
        (self.checkout / 'f.txt').write_text('f\n')
        git(self.checkout, 'add', '-A')
        git(self.checkout, 'commit', '-q', '-m', 'feature work')
        git(self.checkout, 'checkout', '-q', 'main')
        with self.assertRaisesRegex(lc.LifecycleError, 'local branch|commits no remote'):
            self.remove(delete_local_data=True)
        self.assertTrue(self.checkout.is_dir())
        self.assertEqual(len(self.config()['projects']), 1)

    def test_tracked_branch_with_unpushed_commit_refuses(self):
        # B4: a branch WITH upstream still refuses when it holds a commit no remote has. The
        # no-upstream check cannot catch this one, so only the branches-not-remotes check can.
        git(self.checkout, 'checkout', '-q', '-b', 'topic')
        (self.checkout / 't.txt').write_text('t1\n')
        git(self.checkout, 'add', '-A')
        git(self.checkout, 'commit', '-q', '-m', 'topic pushed')
        git(self.checkout, 'push', '-q', '-u', 'origin', 'topic')
        (self.checkout / 't.txt').write_text('t2\n')
        git(self.checkout, 'commit', '-qam', 'topic local only')
        git(self.checkout, 'checkout', '-q', 'main')
        with self.assertRaisesRegex(lc.LifecycleError, 'commits no remote has'):
            self.remove(delete_local_data=True)
        self.assertTrue(self.checkout.is_dir())
        self.assertEqual(len(self.config()['projects']), 1)

    def test_local_branch_without_upstream_refuses(self):
        git(self.checkout, 'branch', 'orphan')
        with self.assertRaisesRegex(lc.LifecycleError, 'local branch orphan has no upstream'):
            self.remove(delete_local_data=True)
        self.assertTrue(self.checkout.is_dir())

    def test_linked_worktree_refuses(self):
        other = self.base / 'linked-worktree'
        git(self.checkout, 'worktree', 'add', '-q', '--detach', str(other), 'main')
        with self.assertRaisesRegex(lc.LifecycleError, 'linked worktrees'):
            self.remove(delete_local_data=True)
        self.assertTrue(self.checkout.is_dir())
        self.assertTrue(other.is_dir())

    def test_pushed_branches_only_still_deletes(self):
        git(self.checkout, 'push', '-q', 'origin', 'main:refs/heads/shipped')
        git(self.checkout, 'fetch', '-q', 'origin')
        self.remove(delete_local_data=True)
        self.assertFalse(self.checkout.exists())


class MarkBeforeDeleteTest(RemoveBase):
    """Item 4: removed_at is written before the checkout and state are deleted, and a failed write deletes nothing."""

    def test_failed_row_mark_deletes_nothing_and_restarts_the_service(self):
        def failing_mark(db, name):
            raise storage.StorageBusy('controller database busy: test mark')
        with mock.patch.object(lifecycle_removal, '_mark_project_removed', side_effect=failing_mark):
            with self.assertRaises(storage.StorageBusy):
                self.remove(delete_local_data=True)
        self.assertTrue(self.checkout.is_dir(), 'nothing may be deleted when the mark fails')
        self.assertTrue(self.pdir.is_dir(), 'state/projects must survive a failed mark')
        self.assertEqual(len(self.config()['projects']), 1, 'config must not be written')
        self.assertTrue(self.service.active, 'the service must be restarted when it was active')
        self.assertIsNone(self.project_row()['removed_at'])

    def test_mark_happens_before_the_checkout_is_deleted(self):
        order = []
        real_rmtree = shutil.rmtree
        real_mark = lifecycle_removal._mark_project_removed

        def recording_mark(db, name):
            order.append(('mark', name))
            return real_mark(db, name)

        def recording_rmtree(path, *a, **kw):
            order.append(('rmtree', Path(path)))
            return real_rmtree(path, *a, **kw)
        with mock.patch.object(lifecycle_removal, '_mark_project_removed', side_effect=recording_mark), \
             mock.patch.object(shutil, 'rmtree', side_effect=recording_rmtree):
            self.remove(delete_local_data=True)
        self.assertEqual(order[0], ('mark', 'demo-1234'), 'the row is marked before anything is deleted')
        self.assertIn(('rmtree', self.checkout), order[1:], 'the checkout is deleted after the mark')
        self.assertIsNotNone(self.project_row()['removed_at'])


class ForcedRemovalInterruptTest(RemoveBase):
    """#328: a forced removal interrupts the owned session (wrapper --interrupt-owned) between the controller stop and
    the runtime stop. Without a marker nothing is called; an unconfirmed interrupt refuses with nothing changed."""

    def setUp(self):
        super().setUp()
        self.wrapper_calls: list[tuple] = []
        self.wrapper_rc = 0
        self.wrapper_raise = None

        def fake_run(argv, **kw):
            self.wrapper_calls.append((argv, kw))
            self.order.append('interrupt')
            if self.wrapper_raise is not None:
                raise self.wrapper_raise
            return subprocess.CompletedProcess(argv, self.wrapper_rc, stdout='', stderr='interrupt refused')
        patcher = mock.patch.object(lifecycle_removal.subprocess, 'run', side_effect=fake_run)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The product stop and start run for real (#328 review): RemoveBase swapped them for FakeService, whose own copy
        # of the ordering would keep passing if the hook call were deleted from lifecycle_service.stop_service.
        # Only the process boundary is faked: systemctl (recorded by fake_systemctl) and unit_state (FakeService).
        lifecycle_service.stop_service = self.real_stop_service
        lifecycle_service.start_service = self.real_start_service

    def marker_row(self):
        store = storage.Store(self.db, readonly=True)
        try:
            return store.load_marker('demo-1234')
        finally:
            store.close()

    def test_forced_removal_with_a_marker_interrupts_between_the_controller_and_runtime_stop(self):
        self.seed_task(marker={'title': 'demo issue 1', 'status': 'running'})
        self.remove(force=True)
        self.assertEqual(self.order, ['stop-controller', 'interrupt', 'stop-runtime'])
        self.assertEqual(len(self.wrapper_calls), 1)
        argv, kw = self.wrapper_calls[0]
        self.assertEqual(argv[1:], [str(self.world.install / 'opencode-project-safe.py'), '--interrupt-owned'])
        self.assertEqual(kw['cwd'], str(self.checkout))
        self.assertEqual(kw['timeout'], lifecycle_removal.INTERRUPT_TIMEOUT)
        self.assertEqual(kw['env']['AUTONOMY_PROJECT_ROOT'], str(self.checkout))
        self.assertEqual(kw['env']['AUTONOMY_PROJECT_NAME'], 'demo-1234')
        self.assertEqual(kw['env']['AUTONOMY_OPENCODE'], str(self.world.install / 'managed_runtime.py'))
        self.assertEqual(kw['env']['AUTONOMY_CONTROLLER_DB'], str(self.db))
        self.assertEqual(self.config()['projects'], [])

    def test_a_home_relative_directory_is_resolved_as_the_controller_resolves_it(self):
        # controller_state resolves cfg['directory'] with expanduser().resolve(); the wrapper gets the resolved path.
        self.write_config([self.project(directory='~/repositories/demo-1234')])
        self.seed_task(marker={'title': 'demo issue 1', 'status': 'running'})
        with mock.patch.dict(os.environ, {'HOME': str(self.base)}):
            self.remove(force=True)
        argv, kw = self.wrapper_calls[0]
        self.assertEqual(kw['cwd'], str(self.checkout))
        self.assertEqual(kw['env']['AUTONOMY_PROJECT_ROOT'], str(self.checkout))

    def test_without_a_marker_no_wrapper_call_is_made(self):
        self.seed_task(checkpoint={'phase': 'ci'})  # an unfinished task with no execution row is not a session
        self.remove(force=True)
        self.assertEqual(self.wrapper_calls, [])
        self.assertEqual(self.config()['projects'], [])

    def test_unconfirmed_interrupt_refuses_with_nothing_changed_and_restores_the_service(self):
        # rc 2 (refused) and a timeout are the two ways the interrupt is not confirmed; both must refuse the same way.
        cases = (
            ('rc', {'wrapper_rc': 2}, 'did not confirm'),
            ('timeout', {'wrapper_raise': subprocess.TimeoutExpired(['x'], lifecycle_removal.INTERRUPT_TIMEOUT)},
             'could not be interrupted'),
        )
        for label, setup, message in cases:
            with self.subTest(failure=label):
                self.wrapper_rc = setup.get('wrapper_rc', 0)
                self.wrapper_raise = setup.get('wrapper_raise')
                self.seed_task(marker={'title': 'demo issue 1', 'status': 'running'})
                config_before = (self.world.install / 'config.json').read_bytes()
                with self.assertRaisesRegex(lc.LifecycleError, message) as ctx:
                    self.remove(force=True)
                self.assertIn('autocontroller start', str(ctx.exception))
                self.assertEqual((self.world.install / 'config.json').read_bytes(), config_before)
                self.assertIsNone(self.project_row()['removed_at'], 'the rows are not marked removed')
                self.assertIsNotNone(self.marker_row(), 'the marker is kept')
                self.assertNotIn('stop-runtime', self.order, 'the runtime is not stopped')
                self.assertNotIn(('disable', '--now'), self.calls, 'no unit is disabled')
                # The real start_service ran after the refused stop: the runtime first, then the controller.
                self.assertEqual(self.order, ['stop-controller', 'interrupt', 'start-runtime', 'start-controller'])
                self.assertTrue(self.service.active, 'the previously active service is started again')
                self.order.clear()
                self.wrapper_rc, self.wrapper_raise = 0, None

    def test_unreadable_controller_db_under_force_refuses_and_restores_the_service(self):
        # The marker is read after the controller stop (the drain may have created one), so an unreadable database is
        # decided there: no wrapper call, the runtime is not stopped, and the service is started again.
        (self.world.install / 'state' / storage.DB_NAME).write_bytes(b'not a sqlite database')
        with self.assertRaisesRegex(lc.LifecycleError, 'controller.db is unreadable'):
            self.remove(force=True)
        self.assertEqual(self.wrapper_calls, [])
        self.assertEqual(self.order, ['stop-controller', 'start-runtime', 'start-controller'],
                         'the runtime is never stopped; the service is started again')
        self.assertTrue(self.service.active, 'the previously active service is started again')
        self.assertEqual(len(self.config()['projects']), 1)

    def test_marker_appearing_during_the_drain_is_interrupted_before_the_runtime_stop(self):
        def marker_appears(seconds):
            self.seed_task(marker={'title': 'demo issue 1', 'status': 'running'})
        self.world.on_sleep = marker_appears
        try:
            self.remove(force=True)
        finally:
            self.world.on_sleep = None
        self.assertEqual(len(self.wrapper_calls), 1)
        self.assertEqual(self.config()['projects'], [])

    def test_without_force_a_marker_appearing_during_the_drain_is_refused_and_never_interrupted(self):
        def marker_appears(seconds):
            self.seed_task(marker={'title': 'demo issue 1', 'status': 'running'})
        self.world.on_sleep = marker_appears
        try:
            with self.assertRaisesRegex(lc.LifecycleError, 'started an in-flight cycle while draining'):
                self.remove()
        finally:
            self.world.on_sleep = None
        self.assertEqual(self.wrapper_calls, [])
        self.assertTrue(self.service.active)


class RecheckAfterDrainTest(RemoveBase):
    """B5: the drain runs between confirmation and the config write; a change during it must refuse."""

    def test_cycle_appearing_during_drain_refuses_restarts_and_keeps_config(self):
        def cycle_appears(seconds):
            self.seed_task(checkpoint={'phase': 'ci'})
        self.world.on_sleep = cycle_appears
        try:
            with self.assertRaisesRegex(lc.LifecycleError, 'in-flight cycle while draining'):
                self.remove()
        finally:
            self.world.on_sleep = None
        self.assertEqual(self.calls, [], 'no disable or systemctl call may happen on refusal')
        self.assertTrue(self.service.active, 'the service must be restarted when it was active')
        self.assertEqual(len(self.config()['projects']), 1)

    def test_unpushed_commit_appearing_during_drain_refuses_before_config_write(self):
        def commit_appears(seconds):
            if not getattr(self, '_committed', False):
                self._committed = True
                (self.checkout / 'late.txt').write_text('late\n')
                git(self.checkout, 'add', '-A')
                git(self.checkout, 'commit', '-q', '-m', 'late')
        self.world.on_sleep = commit_appears
        try:
            with self.assertRaisesRegex(lc.LifecycleError, 'not pushed'):
                self.remove(delete_local_data=True)
        finally:
            self.world.on_sleep = None
        self.assertEqual(len(self.config()['projects']), 1)
        self.assertTrue(self.checkout.is_dir())
        self.assertTrue(self.service.active)

    def test_no_recheck_change_still_removes(self):
        self.remove()
        self.assertEqual(self.config()['projects'], [])

    def test_force_delete_local_data_refuses_a_cycle_that_starts_during_the_drain(self):
        # NIT: --force keeps cycle files, but --delete-local-data must still refuse a cycle that appears
        # while draining. Before the fix the post-drain re-check was skipped under --force.
        def cycle_appears(seconds):
            self.seed_task(checkpoint={'phase': 'ci'})
        self.world.on_sleep = cycle_appears
        try:
            with self.assertRaisesRegex(lc.LifecycleError, 'in-flight cycle while draining'):
                self.remove(force=True, delete_local_data=True)
        finally:
            self.world.on_sleep = None
        self.assertEqual(len(self.config()['projects']), 1, 'config must not be written')
        self.assertTrue(self.checkout.is_dir(), 'the checkout must not be deleted')
        self.assertTrue(self.service.active, 'the service must be restarted when it was active')
        self.assertEqual(self.project_row()['removed_at'], None, 'the rows are not marked removed')

    def test_force_delete_local_data_refuses_a_marker_that_starts_during_the_drain_without_interrupting(self):
        # #328: the marker is the case the interrupt would act on. Under --delete-local-data the re-check refuses it, and
        # the hook does not run first, so no wrapper call is made and the checkout is kept. Only the wrapper call is
        # recorded; git (the checkout check) runs for real.
        def marker_appears(seconds):
            self.seed_task(marker={'title': 'demo issue 1', 'status': 'running'})
        real_run = subprocess.run
        wrapper_calls: list[list] = []

        def spy(argv, *a, **kw):
            if '--interrupt-owned' in argv:
                wrapper_calls.append(list(argv))
                return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')
            return real_run(argv, *a, **kw)
        self.world.on_sleep = marker_appears
        try:
            with mock.patch.object(lifecycle_removal.subprocess, 'run', side_effect=spy):
                with self.assertRaisesRegex(lc.LifecycleError, 'in-flight cycle while draining'):
                    self.remove(force=True, delete_local_data=True)
        finally:
            self.world.on_sleep = None
        self.assertEqual(wrapper_calls, [], 'a marker is refused, never interrupted, under --delete-local-data')
        self.assertTrue(self.checkout.is_dir(), 'the checkout is kept')
        self.assertEqual(len(self.config()['projects']), 1, 'config must not be written')

    def test_force_without_local_data_still_removes_under_a_cycle_that_starts_during_the_drain(self):
        # The post-drain refusal is scoped to --delete-local-data; plain --force keeps its documented behaviour.
        def cycle_appears(seconds):
            self.seed_task(checkpoint={'phase': 'ci'})
        self.world.on_sleep = cycle_appears
        try:
            self.remove(force=True)
        finally:
            self.world.on_sleep = None
        self.assertEqual(self.config()['projects'], [])


if __name__ == '__main__':
    unittest.main()
