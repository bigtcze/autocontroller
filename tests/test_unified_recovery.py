"""Issue #92 S1: agent-reported obstacles are never terminal, and legacy parked/blocked holds migrate safely.

Offline: a temporary state directory, GitHub reads patched, no OpenCode, no network. Each test fails without the
change it covers (the parked/blocked machinery and the AUTOCONTROLLER_BLOCKED suspension it replaced).
"""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import patch

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import agent_roles  # noqa: E402
import controller_parts  # noqa: E402
import controller_db as cdb
import storage
import wrapper_loader

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('unified_recovery_controller', str(ROOT / 'autonomy-controller.py'))
m = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)
import controller_github  # noqa: E402
import controller_protocol  # noqa: E402
import controller_tasks  # noqa: E402
import controller_worker  # noqa: E402

SHA = 'a' * 40
REPO = 'example-owner/alpha'
PR = 21
URL = 'https://github.com/example-owner/alpha/issues/12'


def legacy_parked(number: int = 12, reason: str = 'waiting on dependency') -> dict:
    """A record as the removed #50 machinery left it: parked checkpoint plus a blocked snapshot."""
    parked = {'kind': 'issue', 'number': number, 'url': f'https://github.com/example-owner/alpha/issues/{number}',
              'phase': 'code', 'pr_number': PR, 'started': 1.0, 'review_feedback': 'old feedback',
              'ready_sha': SHA, 'review_evidence': {'x': 1}, 'retry_same_task': True}
    return {'failures': 1, 'until': 9e12, 'reason': 'blocked: ' + reason,
            'blocked': {'signature': None, 'reason': reason, 'checked_at': 1.0}, 'parked': parked}


class UnifiedRecoveryBase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        # The checkout is its own subdirectory: controller state must never make it dirty.
        checkout = str(Path(temp.name) / 'checkout')
        subprocess.run(['git', '-c', 'init.defaultBranch=main', 'init', '-q', checkout], check=True)
        subprocess.run(['git', '-C', checkout, '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                        'commit', '-q', '--allow-empty', '-m', 'init'], check=True)
        self.config = {'projects': [{'name': 'alpha', 'repo': REPO, 'directory': checkout,
                                     'project_owner': 'example-owner', 'project_number': 1}]}
        self.db_path = cdb.assign_roles(cdb.register_project(Path(temp.name), 'alpha', REPO, checkout))
        self.worker = controller_worker.ProjectWorker({'name': 'alpha', 'repo': REPO, 'directory': checkout,
                                       'project_owner': 'example-owner', 'project_number': 1},
                                      {'state_dir': temp.name, 'poll_seconds': 300,
                                       'wrapper': '/tmp/guard', 'opencode': '/tmp/opencode'},
                                      threading.Event(), threading.Lock())
        self.addCleanup(lambda: self.worker.state._db and self.worker.state._db.close())
        # A fresh state directory has no pending wrapper marker, so the restore sees a clean checkout.
        self.assertFalse(self.worker.state.has_marker())

    def import_legacy(self, *, retries=None, cycle=None):
        """Write v1.0.0 files for this project and import them into controller.db, as activation does."""
        pdir = self.worker.state.pdir
        pdir.mkdir(parents=True, exist_ok=True)
        if retries is not None:
            (pdir / 'retries.json').write_text(json.dumps(retries), encoding='utf-8')
        if cycle is not None:
            (pdir / 'cycle.json').write_text(json.dumps(cycle), encoding='utf-8')
        store = storage.Store(self.db_path)
        try:
            with store.write() as tx:
                storage.import_projects(self.worker.state.state_home, self.config, tx)
        finally:
            store.close()

    def retries(self) -> dict:
        return cdb.read_retries(self.worker)

    def checkpoint(self):
        return cdb.read_checkpoint(self.worker) or None


class LegacyParkedMigrationTests(UnifiedRecoveryBase):
    def test_parked_record_is_restored_as_the_cycle_checkpoint_with_its_pr_linkage(self):
        self.import_legacy(retries={'issue:12': legacy_parked()})
        self.assertIsNone(self.checkpoint(), 'an imported parked task is not the owned checkpoint until restored')
        self.assertEqual(self.worker.tasks.restore_parked()['number'], 12)
        cp = self.checkpoint()
        self.assertEqual((cp['kind'], cp['number'], cp['pr_number'], cp['phase']), ('issue', 12, PR, 'code'))
        self.assertIn('obstacle', cp['review_feedback'])
        self.assertIn('same task', cp['review_feedback'])
        self.assertNotIn('ready_sha', cp, 'stale review evidence is never restored')
        self.assertNotIn('review_evidence', cp)
        entry = self.retries()['issue:12']
        self.assertNotIn('parked', entry)
        self.assertNotIn('blocked', entry)
        self.assertEqual(entry['until'], 0, 'the restored task is due now')

    def test_second_restore_is_a_no_op(self):
        self.import_legacy(retries={'issue:12': legacy_parked()})
        self.worker.tasks.restore_parked()
        first_cp = self.checkpoint()
        first_retries = self.retries()
        self.assertIsNone(self.worker.tasks.restore_parked())
        self.assertEqual(self.checkpoint(), first_cp)
        self.assertEqual(self.retries(), first_retries)

    def test_restore_never_replaces_an_already_restored_checkpoint(self):
        """The owned checkpoint is durable before a restore: the next pass must not replace it with the parked copy."""
        self.import_legacy(retries={'issue:12': legacy_parked()})
        self.assertEqual(self.worker.tasks.restore_parked()['number'], 12)
        cdb.seed_checkpoint(self.worker, {'kind': 'issue', 'number': 12, 'url': URL, 'phase': 'code', 'pr_number': PR,
                                          'review_feedback': 'restored earlier'})
        self.assertIsNone(self.worker.tasks.restore_parked(), 'an owned checkpoint blocks any second restore')
        cp = self.checkpoint()
        self.assertEqual(cp['review_feedback'], 'restored earlier', 'the already-durable checkpoint is not replaced')
        self.assertEqual(cp['pr_number'], PR)

    def test_same_task_checkpoint_only_drops_the_legacy_keys(self):
        cycle = {'kind': 'issue', 'number': 12, 'url': URL, 'phase': 'ci', 'pr_number': PR, 'started': 2.0}
        self.import_legacy(retries={'issue:12': legacy_parked()}, cycle=cycle)
        self.assertEqual(self.checkpoint()['phase'], 'ci', 'the existing checkpoint is kept, not replaced')
        self.assertNotIn('issue:12', self.worker.state.parked_keys(), 'the redundant parked copy is dropped by the import')
        self.assertNotIn('parked', self.retries()['issue:12'])

    def test_parked_record_is_kept_while_another_tasks_checkpoint_is_active(self):
        other = {'kind': 'issue', 'number': 99, 'url': 'https://github.com/example-owner/alpha/issues/99',
                 'phase': 'code', 'started': 3.0}
        self.import_legacy(retries={'issue:12': legacy_parked()}, cycle=other)
        self.assertIsNone(self.worker.tasks.restore_parked(), 'the other task keeps the checkout')
        self.assertEqual(self.checkpoint()['number'], 99)
        self.assertIn('issue:12', self.worker.state.parked_keys(),
                      'the parked copy is excluded from selection until it can be restored')

    def test_parked_record_for_an_unrecognised_checkpoint_is_left_untouched(self):
        """Mismatched parked identity is not restored, and it is not silently hidden either (finding 5)."""
        bad = legacy_parked()
        bad['parked']['number'] = 13
        self.import_legacy(retries={'issue:12': bad})
        self.assertNotIn('issue:12', self.worker.state.parked_keys(), 'the unusable parked copy is dropped')
        self.assertEqual(self.retries()['issue:12']['until'], 0, 'the Issue is due again through normal scheduling')
        self.assertIsNone(self.checkpoint())

    def test_unusable_parked_copy_is_dropped_so_the_issue_is_selectable_again(self):
        """Finding 5: a parked copy that can never be restored must not exclude the Issue forever."""
        malformed = legacy_parked()
        malformed['parked'] = 'not-a-dict'
        self.import_legacy(retries={'issue:12': malformed})
        entry = self.retries()['issue:12']
        self.assertNotIn('parked', entry)
        self.assertEqual(entry['until'], 0)
        self.assertNotIn('issue:12', self.worker.state.parked_keys())
        self.assertIsNone(self.checkpoint())

    def test_parked_record_is_not_restored_onto_a_dirty_or_non_base_checkout(self):
        """Finding 4: a restore needs a neutral checkout, as parking did. Otherwise the record is kept, not restored."""
        self.import_legacy(retries={'issue:12': legacy_parked()})
        with patch.object(self.worker.checkout, 'checkout_neutral', return_value=False):
            self.assertIsNone(self.worker.tasks.restore_parked())
        self.assertIsNone(self.checkpoint(), 'no checkpoint is created on a dirty or non-base checkout')
        self.assertIn('issue:12', self.worker.state.parked_keys(), 'the parked copy is kept for a later neutral pass')
        self.assertEqual(self.worker.tasks.restore_parked()['number'], 12)

    def test_blocked_only_record_is_made_due_and_keeps_the_rest(self):
        self.import_legacy(retries={'issue:12': {'failures': 2, 'until': 9e12, 'reason': 'blocked: x',
                                                 'blocked': {'signature': 's', 'reason': 'x', 'checked_at': 1.0}}})
        entry = self.retries()['issue:12']
        self.assertEqual(entry['failures'], 2)
        self.assertEqual(entry['until'], 0)
        self.assertNotIn('issue:12', self.worker.state.parked_keys())
        self.assertIsNone(self.checkpoint(), 'a blocked-only record restores no checkpoint')

    def test_legacy_cycle_keys_are_dropped_on_import(self):
        self.import_legacy(cycle={'kind': 'issue', 'number': 12, 'url': URL, 'phase': 'code', 'started': 4.0,
                                  'settled_blocker': 'waiting', 'agent_blocked_reason': 'waiting'})
        cp = self.checkpoint()
        self.assertNotIn('settled_blocker', cp)
        self.assertNotIn('agent_blocked_reason', cp)
        self.assertEqual(cp['number'], 12)

    def test_restore_never_selects_or_starts_work_or_calls_github(self):
        with patch.object(controller_github, 'gh_json', side_effect=AssertionError('no network')), \
                patch.object(controller_github, 'gh_api_pages', side_effect=AssertionError('no network')):
            self.import_legacy(retries={'issue:12': legacy_parked()})
            self.worker.tasks.restore_parked()
        self.assertEqual(self.checkpoint()['number'], 12)


class FocusedRecoveryTests(UnifiedRecoveryBase):
    """Focused 3a cases: legacy-hold refusal, fail-closed project row, grouped rollback, restore ordering."""

    def test_legacy_release_verify_hold_is_refused_and_never_dropped(self):
        """A held release-verify checkpoint may have pushed a tag: the worker refuses it and keeps it."""
        self.import_legacy(cycle={'kind': 'issue', 'number': 12, 'url': URL, 'phase': 'release-verify',
                                  'started': 4.0})
        held = self.checkpoint()
        self.assertEqual(held['legacy_hold_reason'], 'release-verify')
        with self.assertRaises(m.ControllerError) as raised:
            self.worker.tasks.migrate_legacy_release(dict(held))
        self.assertIn('a tag may already exist', str(raised.exception))
        self.assertEqual(self.checkpoint()['legacy_hold_reason'], 'release-verify',
                         'the refusal must leave the held checkpoint in place')

    def test_missing_active_project_row_fails_closed(self):
        """Without an active row the worker refuses to run; it never auto-creates one."""
        store = storage.Store(self.db_path)
        try:
            with store.write() as tx:
                tx.conn.execute('UPDATE projects SET removed_at = ? WHERE name = ?', (1.0, 'alpha'))
        finally:
            store.close()
        worker = controller_worker.ProjectWorker(dict(self.worker.state.cfg), self.worker.state.global_cfg, threading.Event(), threading.Lock())
        self.addCleanup(worker.close)
        with self.assertRaises(m.ControllerError) as raised:
            _ = worker.state.db
        self.assertIn('no active project row', str(raised.exception))
        self.assertIsNone(worker.state._db)

    def test_retry_with_finish_outcome_rolls_back_the_retry_when_the_finish_fails(self):
        """The retry set, recovery clear and task finish are one transaction: a finish failure keeps the retry unset.

        Mutation check: moving set_retry out of the transaction (or dropping finish_outcome from it) makes the retry
        entry survive the raised error and this test fails.
        """
        cdb.seed_checkpoint(self.worker, {'kind': 'issue', 'number': 12, 'url': URL, 'phase': 'code', 'started': 1.0})
        before = self.retries()
        with patch.object(storage.Tx, 'finish_task',
                          side_effect=storage.StorageError('injected finish failure')):
            with self.assertRaises(storage.StorageError):
                self.worker.state.retry('issue:12', 'injected', finish_outcome='completed')
        self.assertEqual(self.retries(), before, 'the retry must roll back with the failed finish')
        self.assertIsNotNone(self.checkpoint(), 'the owned task is still open after the failed finish')

    def test_retry_with_finish_outcome_commits_retry_and_finish_together(self):
        cdb.seed_checkpoint(self.worker, {'kind': 'issue', 'number': 12, 'url': URL, 'phase': 'code', 'started': 1.0})
        self.worker.state.retry('issue:12', 'injected', finish_outcome='completed')
        self.assertEqual(self.retries()['issue:12']['failures'], 1)
        self.assertIsNone(self.checkpoint(), 'the finish commits with the retry')

    def test_restore_parked_is_idempotent_and_needs_a_neutral_checkout(self):
        self.import_legacy(retries={'issue:12': legacy_parked()})
        with patch.object(self.worker.checkout, 'checkout_neutral', return_value=False):
            self.assertIsNone(self.worker.tasks.restore_parked(), 'a non-neutral checkout restores nothing')
        self.assertIsNone(self.checkpoint())
        self.assertEqual(self.worker.tasks.restore_parked()['number'], 12)
        self.assertIsNone(self.worker.tasks.restore_parked(), 'a second restore is a no-op')
        self.assertEqual(self.checkpoint()['number'], 12)
        self.assertTrue(self.checkpoint().get('legacy_restored'))


class LegacyRestoredCheckpointTests(UnifiedRecoveryBase):
    """A checkpoint restored from a parked record is checked once against GitHub before any work resumes.

    Its work may already be gone (merged/closed PR, closed Issue). That case drops it with its retry entry, as the
    removed prune did, so normal scheduling continues. An ambiguous read raises and drops nothing.
    """

    def restore_and_cycle(self, *, issue_state='open', linked=None, pr=None, gh_error=None):
        self.import_legacy(retries={'issue:12': legacy_parked()})
        self.assertEqual(self.worker.tasks.restore_parked()['number'], 12)
        seen = []

        def record_then_stop(*args, **kwargs):
            seen.append(self.checkpoint())
            return 1, ''

        with patch.object(controller_github, 'issue_state', side_effect=gh_error or (lambda repo, number: issue_state)), \
                patch.object(controller_github, 'linked_issue_pr', return_value=linked), \
                patch.object(controller_github, 'pr_data', return_value=pr), \
                patch.object(controller_github, 'renovate_prs', return_value=[]), \
                patch.object(self.worker.state, 'quota_blocked', return_value=False), \
                patch.object(self.worker.checkout, 'checkout_neutral', return_value=True), \
                patch.object(self.worker.execution, 'run_wrapper', side_effect=record_then_stop):
            self.worker._cycle('issue', 12, URL, None)
        return seen

    @staticmethod
    def pr(state='open', merged=False):
        return {'number': PR, 'state': state, 'merged_at': 'x' if merged else None, 'draft': False,
                'base': {'ref': 'main'}, 'head': {'sha': SHA}, 'html_url': 'u'}

    def test_restored_checkpoint_with_a_merged_linked_pr_is_dropped_not_raised(self):
        seen = self.restore_and_cycle(linked={'number': PR}, pr=self.pr('closed', merged=True))
        self.assertEqual(seen, [], 'no agent run starts for work that GitHub already finished')
        self.assertIsNone(self.checkpoint(), 'the stale checkpoint is dropped, so scheduling continues')
        self.assertNotIn('issue:12', self.retries(), 'the legacy retry entry is dropped with it')

    def test_restored_checkpoint_for_a_closed_issue_is_dropped(self):
        seen = self.restore_and_cycle(issue_state='closed')
        self.assertEqual(seen, [])
        self.assertIsNone(self.checkpoint())
        self.assertNotIn('issue:12', self.retries())

    def test_restored_checkpoint_whose_linked_pr_was_closed_unmerged_is_dropped(self):
        seen = self.restore_and_cycle(linked={'number': PR}, pr=self.pr('closed'))
        self.assertEqual(seen, [])
        self.assertIsNone(self.checkpoint())

    def test_still_open_work_resumes_and_the_restore_tag_is_cleared(self):
        seen = self.restore_and_cycle(linked={'number': PR}, pr=self.pr('open'))
        self.assertEqual(len(seen), 1, 'the open task reaches its agent pass')
        self.assertNotIn('legacy_restored', seen[0], 'the one-time check tag is cleared before the run')
        self.assertEqual(seen[0]['number'], 12)

    def test_ambiguous_github_read_raises_and_keeps_the_checkpoint_and_retry(self):
        with self.assertRaises(m.ControllerError):
            self.restore_and_cycle(gh_error=m.ControllerError('GitHub unavailable'))
        self.assertEqual(self.checkpoint()['number'], 12, 'an unverified restore is never dropped')
        self.assertIn('issue:12', self.retries())


class AgentObstacleNeverTerminalTests(UnifiedRecoveryBase):
    """An AUTOCONTROLLER_BLOCKED line in agent output is diagnostic context, not a suspended state.

    The end-to-end path (agent output through _cycle and one_iteration, with real retries and a rerun) is covered
    in test_e2e_settled_completion.py (AgentObstacleRetryE2ETests). These are the unit-level invariants.
    """

    def test_agent_completion_marker_no_longer_carries_an_obstacle_reason(self):
        checkpoint = {'kind': 'issue', 'number': 12, 'phase': 'code'}
        controller_tasks.remember_agent_completion(checkpoint, 'code')
        self.assertEqual(checkpoint['agent_completed_phase'], 'code')
        self.assertNotIn('agent_blocked_reason', checkpoint)
        controller_tasks.clear_agent_completion(checkpoint)
        self.assertNotIn('agent_completed_phase', checkpoint)

    def test_removed_blocker_surface_is_gone_from_the_controller(self):
        for name in ('BLOCKED_LINE', 'BLOCKED_RECHECK_SECONDS', 'blocked_reason', 'record_blocker',
                     'record_settled_blocker', 'recheck_blockers', 'restore_parked', 'drop_parked',
                     'prune_closed_holds', 'blocker_conditions', 'blockers_of'):
            self.assertFalse(controller_parts.defines(m, name), f'{name} must be removed')
        self.assertTrue(hasattr(controller_tasks, 'remember_agent_completion'))
        self.assertTrue(hasattr(controller_tasks, 'clear_agent_completion'))
        self.assertTrue(hasattr(controller_github, '_is_gone'))
        self.assertTrue(hasattr(controller_github, 'repo_readable'))


class V11PendingWorkAcceptanceTests(unittest.TestCase):
    """#127 slice 2 acceptance: a V1.1 install's pending work through the real activation path and the worker's
    checkpoint migration. Three projects, one checkpoint each, written as V1.1 `cycle.json` files:
    `code` survives unchanged; `release-approval` is dropped and reported in the import summary; `release-verify` is held and the
    worker refuses it (it may already have pushed a tag), so that worker stops.

    The legacy tree is imported by the activation build (`storage.activate`), which runs when controller.db does
    not exist yet, exactly as on the first start of a V1.1 install. Offline: no OpenCode, GitHub or network."""

    PROJECTS = {'code-app': 'code', 'approval-app': 'release-approval', 'verify-app': 'release-verify'}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'install'
        self.state = self.root / 'state'
        self.state.mkdir(parents=True, mode=0o700)
        self.lock = self.root / storage.LIFECYCLE_LOCK_NAME
        self.lock.write_text('')
        self.home = Path(tmp.name) / 'home'
        self.home.mkdir()
        self.checkouts = {}
        projects = []
        for name, phase in self.PROJECTS.items():
            checkout = Path(tmp.name) / f'{name}-checkout'
            subprocess.run(['git', '-c', 'init.defaultBranch=main', 'init', '-q', str(checkout)], check=True)
            self.checkouts[name] = checkout
            pdir = self.state / 'projects' / name
            pdir.mkdir(parents=True)
            cycle = {'kind': 'issue', 'number': 12, 'url': f'https://github.com/example-owner/{name}/issues/12',
                     'phase': phase, 'started': 1.0}
            (pdir / 'cycle.json').write_text(json.dumps(cycle), encoding='utf-8')
            (pdir / 'retries.json').write_text(json.dumps({'issue:12': {'failures': 1, 'until': 0, 'reason': 'x'}}),
                                               encoding='utf-8')
            projects.append({'name': name, 'repo': f'example-owner/{name}', 'directory': str(checkout)})
        self.config = {'projects': projects}
        patches = [mock.patch.dict(os.environ, {'HOME': str(self.home)}),
                   mock.patch.object(m, 'INSTALL_ROOT', self.root),
                   mock.patch.object(m, 'restart_managed_runtime')]
        for active in patches:
            active.start()
            self.addCleanup(active.stop)

    def activate(self):
        store = m.activate_in_process(self.state, self.config, self.lock)
        self.addCleanup(store.close)
        return store

    def worker(self, name):
        cfg = {'name': name, 'repo': f'example-owner/{name}', 'directory': str(self.checkouts[name]),
               'project_owner': 'example-owner', 'project_number': 1}
        w = controller_worker.ProjectWorker(cfg, {'state_dir': str(self.state), 'poll_seconds': 300,
                                  'wrapper': '/tmp/guard', 'opencode': '/tmp/opencode'},
                            threading.Event(), threading.Lock())
        self.addCleanup(lambda: w.state._db and w.state._db.close())
        return w

    def test_pending_v11_checkpoints_through_activation_and_the_worker_migration(self):
        # #127: the activation logs each import note as a warning, so the dropped release checkpoint is visible.
        with self.assertLogs('autonomous-dev', level='WARNING') as logs:
            store = self.activate()
        dropped_warnings = [line for line in logs.output if 'dropped legacy' in line]
        self.assertEqual(len(dropped_warnings), 1, logs.output)
        self.assertIn('controller.db import', dropped_warnings[0])
        self.assertIn('approval-app:', dropped_warnings[0])
        self.assertIn('release-approval', dropped_warnings[0])
        self.assertNotIn('code-app', dropped_warnings[0])
        with store.read() as conn:
            self.assertEqual(storage.user_version(conn), storage.SCHEMA_VERSION)
        # 1. The activation build imports the three checkpoints in their V1.1 phases.
        code_worker = self.worker('code-app')
        approval_worker = self.worker('approval-app')
        verify_worker = self.worker('verify-app')

        # 2. `code` survives the worker's migration unchanged (a plain pending coding checkpoint).
        code_cp = cdb.read_checkpoint(code_worker)
        self.assertEqual(code_cp['phase'], 'code')
        self.assertNotIn('legacy_hold_reason', code_cp)
        self.assertEqual(code_worker.tasks.migrate_legacy_release(dict(code_cp)), code_cp,
                         'a pending code checkpoint is not a release checkpoint: it passes through unchanged')
        self.assertEqual(cdb.read_checkpoint(code_worker), code_cp, 'and it is still stored unchanged')

        # 3. `release-approval` is dropped by the import (before any tag) and its retry is cleared with it.
        self.assertIsNone(cdb.read_checkpoint(approval_worker) or None,
                          'a release-approval checkpoint is dropped by the import, not resumed')
        self.assertNotIn('issue:12', approval_worker.state.retry_map(), 'its retry key is cleared with it')
        self.assertIsNone(approval_worker.tasks.migrate_legacy_release(None))
        # #127: the drop is reported once, through the activation's import summary, naming the project
        # and what was dropped. The summary is persisted in meta.import_summary, and only the approval project drops.
        with store.read() as conn:
            persisted = json.loads(conn.execute('SELECT import_summary FROM meta WHERE id = 1').fetchone()[0])
        self.assertEqual(persisted.get('dropped_legacy_release'), 1)
        dropped = [note for note in persisted['notes'] if 'dropped legacy' in note]
        self.assertEqual(len(dropped), 1, persisted['notes'])
        self.assertIn('approval-app:', dropped[0])
        self.assertIn('release-approval', dropped[0])
        self.assertIn('issue:12', dropped[0])
        self.assertIn('no tag was pushed', dropped[0])
        self.assertNotIn('code-app', ' '.join(dropped), 'only the dropped project is named')
        self.assertNotIn('verify-app', ' '.join(dropped), 'a held release-verify checkpoint is not a drop')

        # 4. `release-verify` is held by the import and the worker refuses it: the worker stops, the checkpoint kept.
        held = cdb.read_checkpoint(verify_worker)
        self.assertEqual(held['legacy_hold_reason'], 'release-verify')
        with self.assertRaises(m.ControllerError) as refused:
            verify_worker.tasks.migrate_legacy_release(dict(held))
        self.assertIn('a tag may already exist', str(refused.exception))
        self.assertEqual(cdb.read_checkpoint(verify_worker)['legacy_hold_reason'], 'release-verify',
                         'the refusal leaves the held checkpoint in place')

class PromptContractTests(unittest.TestCase):
    """No prompt may tell an agent to park itself with the removed marker."""

    def test_work_prompt_has_no_blocked_marker_and_keeps_the_recovery_rule(self):
        text = controller_protocol.work_prompt('example-owner/alpha', 'issue', 12, URL, project_owner='example-owner', project_number=1)
        self.assertNotIn('AUTOCONTROLLER_BLOCKED', text)
        self.assertIn('investigate an alternative authorized approach', text)
        self.assertIn('AUTOCONTROLLER_TASK_DEFERRED: until=', text)
        self.assertIn('Never use that line for actionable work', text)
        self.assertIn('never request human action', text)

    def test_recovery_prompt_keeps_resume_facts_and_never_repeats_a_canonical_rule(self):
        # Issue #371: the recovery prompt carries the resume facts only. Each standing rule is an agent_roles constant and
        # lives once in its append, so no constant's text may appear here. The AGENTS.md reading rule was removed from it.
        with patch.dict('os.environ', {'AUTONOMY_PHASE': 'code'}):
            text = ' '.join(self.load_wrapper().guards['guard_recovery'].recovery_prompt('nonce-1').split())
        rules = {k: v for k, v in vars(agent_roles).items() if k.isupper() and isinstance(v, str)}
        self.assertGreater(len(rules), 10)  # guards the derivation: a refactor must not silently empty it
        for name, rule in rules.items():
            with self.subTest(rule=name):
                self.assertNotIn(' '.join(rule.split()), text)
        self.assertIn('Ignore legacy autonomous orchestration policies', text)
        self.assertNotIn('Read AGENTS.md', text)

    def load_wrapper(self):
        return wrapper_loader.load_wrapper('unified_recovery_wrapper', AUTONOMY_PROJECT_ROOT=str(ROOT),
                                           AUTONOMY_PROJECT_NAME='demo',
                                           AUTONOMY_CONTROLLER_DB='/tmp/unified-recovery-controller.db',
                                           AUTONOMY_OPENCODE='/tmp/opencode')

    def test_unreadable_checkout_is_never_given_to_the_agent_as_a_rejection(self):
        # Issue #256: a Git read failure still fails the run closed, but it is not the agent's to resolve.
        wrapper = self.load_wrapper()
        recovery, settlement = wrapper.guards['guard_recovery'], wrapper.guards['guard_settlement']
        with patch.dict('os.environ', {'AUTONOMY_PHASE': 'code'}), \
                patch.object(wrapper.subprocess, 'check_output', side_effect=OSError('simulated')), \
                patch.object(settlement, 'quota_evidence', return_value=[]), \
                patch.object(recovery, 'resume_turn', return_value=False) as turn:
            with self.assertRaisesRegex(RuntimeError, 'not ready after recovery'):
                recovery.finish_recovery('ses_1', {})
        self.assertEqual(turn.call_args.args[3], '')

    def test_recovery_prompt_has_no_blocked_marker(self):
        text = self.load_wrapper().guards['guard_recovery'].recovery_prompt('nonce-1')
        self.assertNotIn('AUTOCONTROLLER_BLOCKED', text)
        self.assertIn('alternative authorized approach', text)
        self.assertIn('never request human approval', text)

    def test_recovery_nonce_without_a_trailing_newline_keeps_a_valid_deferral(self):
        # Issue #334 (finding 2): the recovery child's last line (the nonce) has no newline. The relayed output must
        # end that line, or the wrapper's next status line is glued to it and the valid deferral is missed.
        wrapper = self.load_wrapper()
        recovery = wrapper.guards['guard_recovery']
        nonce = 'PROJECT_RECOVERY_COMPLETE_' + '0' * 24
        deferral = 'AUTOCONTROLLER_TASK_DEFERRED: until=unknown reason=vendor outage'
        child = [sys.executable, '-c', 'import sys; sys.stdout.write(%r)' % (deferral + '\n' + nonce)]
        process = subprocess.Popen(child, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        relayed = io.StringIO()
        try:
            with contextlib.redirect_stdout(relayed):
                rc, _ = recovery._capture_process(process)
                # The wrapper's own next status line, written to the same stream after the relay (as resume_turn does).
                recovery.guard_api.log('Recovery turn returned; waiting for project sessions to settle')
        finally:
            process.stdout.close()
        self.assertEqual(rc, 0)
        # The controller reads the real stdout bytes, so check those, not the captured copy.
        self.assertEqual(controller_protocol.task_deferral(relayed.getvalue()), (None, 'vendor outage'),
                         'a wrapper status line must not glue onto the unterminated nonce')


if __name__ == '__main__':
    unittest.main()
