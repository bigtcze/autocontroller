"""Issue #92 S1: agent-reported obstacles are never terminal, and legacy parked/blocked holds migrate safely.

Offline: a temporary state directory, GitHub reads patched, no OpenCode, no network. Each test fails without the
change it covers (the parked/blocked machinery and the AUTOCONTROLLER_BLOCKED suspension it replaced).
"""
import importlib.util
import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('unified_recovery_controller', str(ROOT / 'autonomy-controller.py'))
m = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)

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
        self.worker = m.ProjectWorker({'name': 'alpha', 'repo': REPO, 'directory': checkout,
                                       'project_owner': 'example-owner', 'project_number': 1},
                                      {'state_dir': temp.name, 'poll_seconds': 300,
                                       'wrapper': '/tmp/guard', 'opencode': '/tmp/opencode'},
                                      threading.Event(), threading.Lock())
        # A fresh state directory has no pending wrapper marker, so the migration branch sees a clean checkout.
        self.assertFalse(self.worker.pending.exists())

    def write_retries(self, doc: dict):
        m.json_atomic(self.worker.retries_file, doc)

    def retries(self) -> dict:
        return json.loads(self.worker.retries_file.read_text(encoding='utf-8'))

    def checkpoint(self):
        return m.json_read(self.worker.cycle_state, None)


class LegacyParkedMigrationTests(UnifiedRecoveryBase):
    def test_parked_record_is_restored_as_the_cycle_checkpoint_with_its_pr_linkage(self):
        self.write_retries({'issue:12': legacy_parked()})
        self.worker.migrate_legacy_blockers()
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

    def test_second_pass_is_a_no_op(self):
        self.write_retries({'issue:12': legacy_parked()})
        self.worker.migrate_legacy_blockers()
        first_cp = self.checkpoint()
        first_retries = self.worker.retries_file.read_text(encoding='utf-8')
        self.worker.migrate_legacy_blockers()
        self.assertEqual(self.checkpoint(), first_cp)
        self.assertEqual(self.worker.retries_file.read_text(encoding='utf-8'), first_retries)

    def test_crash_between_checkpoint_save_and_record_rewrite_does_not_duplicate_work(self):
        """The checkpoint is durable but the parked copy was never dropped: the next pass only drops the copy."""
        self.write_retries({'issue:12': legacy_parked()})
        self.worker.save_checkpoint({'kind': 'issue', 'number': 12, 'url': URL, 'phase': 'code', 'pr_number': PR,
                                     'started': 7.0, 'review_feedback': 'restored earlier'})
        self.worker.migrate_legacy_blockers()
        self.assertNotIn('parked', self.retries()['issue:12'], 'the stale parked copy is dropped')
        cp = self.checkpoint()
        self.assertEqual(cp['started'], 7.0, 'the already-durable checkpoint is not replaced by a new restore')
        self.assertEqual(cp['review_feedback'], 'restored earlier')

    def test_same_task_checkpoint_only_drops_the_legacy_keys(self):
        cp = {'kind': 'issue', 'number': 12, 'url': URL, 'phase': 'ci', 'pr_number': PR, 'started': 2.0}
        self.worker.save_checkpoint(dict(cp))
        self.write_retries({'issue:12': legacy_parked()})
        self.worker.migrate_legacy_blockers()
        self.assertEqual(self.checkpoint()['phase'], 'ci', 'the existing checkpoint is kept, not replaced')
        self.assertNotIn('parked', self.retries()['issue:12'])

    def test_parked_record_is_kept_while_another_tasks_checkpoint_is_active(self):
        other = {'kind': 'issue', 'number': 99, 'url': 'https://github.com/example-owner/alpha/issues/99',
                 'phase': 'code', 'started': 3.0}
        self.worker.save_checkpoint(dict(other))
        self.write_retries({'issue:12': legacy_parked()})
        self.worker.migrate_legacy_blockers()
        self.assertEqual(self.checkpoint()['number'], 99, 'the other task keeps the checkout')
        entry = self.retries()['issue:12']
        self.assertIn('parked', entry, 'the parked copy is left untouched until it can be restored')
        self.assertEqual(entry['until'], 9e12, 'the wait keeps selection from admitting it')

    def test_parked_record_for_an_unrecognised_checkpoint_is_left_untouched(self):
        """Mismatched parked identity is not restored, and it is not silently hidden either (finding 5)."""
        bad = legacy_parked()
        bad['parked']['number'] = 13
        self.write_retries({'issue:12': bad})
        self.worker.migrate_legacy_blockers()
        self.assertNotIn('parked', self.retries()['issue:12'], 'the unusable parked copy is dropped')
        self.assertEqual(self.retries()['issue:12']['until'], 0, 'the Issue is due again through normal scheduling')
        self.assertIsNone(self.checkpoint())

    def test_unusable_parked_copy_is_dropped_so_the_issue_is_selectable_again(self):
        """Finding 5: a parked copy that can never be restored must not exclude the Issue forever."""
        malformed = legacy_parked()
        malformed['parked'] = 'not-a-dict'
        self.write_retries({'issue:12': malformed})
        self.worker.migrate_legacy_blockers()
        entry = self.retries()['issue:12']
        self.assertNotIn('parked', entry)
        self.assertEqual(entry['until'], 0)
        self.assertIsNone(self.checkpoint())

    def test_parked_record_is_not_restored_onto_a_dirty_or_non_base_checkout(self):
        """Finding 4: a restore needs a neutral checkout, as parking did. Otherwise the record is kept, not restored."""
        self.write_retries({'issue:12': legacy_parked()})
        with patch.object(self.worker, 'checkout_neutral', return_value=False):
            self.worker.migrate_legacy_blockers()
        self.assertIsNone(self.checkpoint(), 'no checkpoint is created on a dirty or non-base checkout')
        entry = self.retries()['issue:12']
        self.assertIn('parked', entry, 'the parked copy is kept for a later neutral pass')
        self.assertEqual(entry['until'], 9e12, 'the wait is kept: the Issue is not admitted over a dirty checkout')

    def test_blocked_only_record_is_made_due_and_keeps_the_rest(self):
        self.write_retries({'issue:12': {'failures': 2, 'until': 9e12, 'reason': 'blocked: x',
                                         'blocked': {'signature': 's', 'reason': 'x', 'checked_at': 1.0}}})
        self.worker.migrate_legacy_blockers()
        entry = self.retries()['issue:12']
        self.assertNotIn('blocked', entry)
        self.assertEqual(entry['failures'], 2)
        self.assertEqual(entry['until'], 0)
        self.assertIsNone(self.checkpoint(), 'a blocked-only record restores no checkpoint')

    def test_legacy_cycle_keys_are_dropped_and_saved(self):
        self.worker.save_checkpoint({'kind': 'issue', 'number': 12, 'url': URL, 'phase': 'code', 'started': 4.0,
                                     'settled_blocker': 'waiting', 'agent_blocked_reason': 'waiting'})
        self.worker.migrate_legacy_blockers()
        cp = self.checkpoint()
        self.assertNotIn('settled_blocker', cp)
        self.assertNotIn('agent_blocked_reason', cp)
        self.assertEqual(cp['number'], 12)

    def test_migration_never_selects_or_starts_work_or_calls_github(self):
        self.write_retries({'issue:12': legacy_parked()})
        with patch.object(m, 'gh_json', side_effect=AssertionError('no network')), \
                patch.object(m, 'gh_api_pages', side_effect=AssertionError('no network')):
            self.worker.migrate_legacy_blockers()
        self.assertEqual(self.checkpoint()['number'], 12)


class LegacyRestoredCheckpointTests(UnifiedRecoveryBase):
    """A checkpoint restored from a parked record is checked once against GitHub before any work resumes.

    Its work may already be gone (merged/closed PR, closed Issue). That case drops it with its retry entry, as the
    removed prune did, so normal scheduling continues. An ambiguous read raises and drops nothing.
    """

    def restore_and_cycle(self, *, issue_state='open', linked=None, pr=None, gh_error=None):
        self.write_retries({'issue:12': legacy_parked()})
        self.worker.migrate_legacy_blockers()
        seen = []

        def record_then_stop(*args, **kwargs):
            seen.append(self.checkpoint())
            return 1, ''

        with patch.object(m, 'issue_state', side_effect=gh_error or (lambda repo, number: issue_state)), \
                patch.object(m, 'linked_issue_pr', return_value=linked), \
                patch.object(m, 'pr_data', return_value=pr), \
                patch.object(m, 'renovate_prs', return_value=[]), \
                patch.object(self.worker, 'quota_blocked', return_value=False), \
                patch.object(self.worker, 'checkout_neutral', return_value=True), \
                patch.object(self.worker, 'run_wrapper', side_effect=record_then_stop):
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
        m.remember_agent_completion(checkpoint, 'code')
        self.assertEqual(checkpoint['agent_completed_phase'], 'code')
        self.assertNotIn('agent_blocked_reason', checkpoint)
        m.clear_agent_completion(checkpoint)
        self.assertNotIn('agent_completed_phase', checkpoint)

    def test_removed_blocker_surface_is_gone_from_the_controller(self):
        for name in ('BLOCKED_LINE', 'BLOCKED_RECHECK_SECONDS', 'blocked_reason', 'record_blocker',
                     'record_settled_blocker', 'recheck_blockers', 'restore_parked', 'drop_parked',
                     'prune_closed_holds', 'blocker_conditions', 'blockers_of'):
            self.assertFalse(hasattr(m, name), f'{name} must be removed')
        self.assertTrue(hasattr(m, 'remember_agent_completion'))
        self.assertTrue(hasattr(m, 'clear_agent_completion'))
        self.assertTrue(hasattr(m, '_is_gone'))
        self.assertTrue(hasattr(m.ProjectWorker, 'repo_readable'))


class PromptContractTests(unittest.TestCase):
    """No prompt may tell an agent to park itself with the removed marker."""

    def test_work_prompt_has_no_blocked_marker_and_keeps_the_recovery_rule(self):
        text = m.work_prompt('example-owner/alpha', 'issue', 12, URL, project_owner='example-owner', project_number=1)
        self.assertNotIn('AUTOCONTROLLER_BLOCKED', text)
        self.assertIn('investigate an alternative authorized approach', text)
        self.assertIn('the controller retries the same task automatically', text)
        self.assertIn('never request human action', text)

    def test_recovery_prompt_has_no_blocked_marker(self):
        spec = importlib.util.spec_from_file_location('unified_recovery_wrapper',
                                                      str(ROOT / 'opencode-project-safe.py'))
        wrapper = importlib.util.module_from_spec(spec)
        with patch.dict('os.environ', {'AUTONOMY_PROJECT_ROOT': str(ROOT), 'AUTONOMY_PROJECT_NAME': 'demo',
                                       'AUTONOMY_PENDING_MARKER': '/tmp/unified-recovery-marker.json',
                                       'AUTONOMY_OPENCODE': '/tmp/opencode'}):
            spec.loader.exec_module(wrapper)
        text = wrapper.recovery_prompt('nonce-1')
        self.assertNotIn('AUTOCONTROLLER_BLOCKED', text)
        self.assertIn('alternative authorized approach', text)
        self.assertIn('never request human approval', text)


if __name__ == '__main__':
    unittest.main()
