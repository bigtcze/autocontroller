"""Release coordinator behaviour (design §3, spec §1a, scenarios 1-7) over the offline FakeGitHub.

`ProjectWorker` runs for real. Only the GitHub argv seam (`ctl.command` and `subprocess.run`)
is replaced by `e2e_github.patch_targets`, and `ProjectWorker.ai_text` is replaced by a counter that
returns scripted enums. No real OpenCode, GitHub, network or systemctl is ever touched.
"""
from __future__ import annotations


import copy
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import e2e_github as eg
import ai_quota
import github_api
import storage
from controller_db import read_quota
import managed_runtime  # noqa: E402
import release_policy  # noqa: E402
import controller_db as cdb
import controller_base  # noqa: E402
import controller_github  # noqa: E402
import controller_quota  # noqa: E402
import controller_state  # noqa: E402
import controller_execution  # noqa: E402
import controller_selection  # noqa: E402
import controller_release_decision  # noqa: E402
import controller_release_facts  # noqa: E402
import controller_release_publication  # noqa: E402
import controller_release_workflow  # noqa: E402
import controller_worker  # noqa: E402

# The same controller module object the fake raises from, so ControllerError classes match.
ctl = eg.ctl

REPO = 'example-owner/app'


def _close_worker(worker) -> None:
    """Close the handles a worker opened: its controller.db Store and its quota coordinator's Store.

    The quota coordinator closes its Store only at garbage collection, so a test that makes release decisions
    must close it here, or the connection outlives the test (ResourceWarning under -W error).
    """
    worker.close()


OWNER = 'example-owner'
PROJECT = f'{OWNER}/7'
OLD = 'b' * 40          # the released baseline commit
MAIN_A = 'a' * 40       # first candidate
MAIN_B = 'c' * 40       # later main
MAIN_C = 'e' * 40       # main after a second repair
RENOVATE = eg.RENOVATE_USER
VIEWER = {'login': 'example-controller', 'id': 8008, 'type': 'User'}
OWNER_USER = {'login': OWNER, 'type': 'User', 'id': 1001}
OTHER_USER = {'login': 'stranger', 'type': 'User', 'id': 9009}
VM_JOBS = ('vm (debian-12)', 'vm (debian-13)', 'vm (ubuntu-24.04)', 'vm (ubuntu-26.04)')


class CoordinatorHarness(unittest.TestCase):
    """A real ProjectWorker over a temporary FakeGitHub, with a counting ai_text."""

    def setUp(self):
        tmp = Path(tempfile.mkdtemp(prefix='coord-'))
        self.addCleanup(shutil.rmtree, tmp, True)
        self.store = eg.FakeGitHub(tmp / 'github.json')
        self.store.add_repo(REPO)
        self.store.add_project(REPO, OWNER, 7)
        self.store.set_viewer(REPO, login=VIEWER['login'], user_id=VIEWER['id'])
        self.store.set_labels(REPO, ('release-blocker',))
        self.checkout = tmp / 'checkout'
        self.checkout.mkdir()
        self.ai_calls: list[tuple[str, str]] = []
        self.ai_replies: list = []        # scripted decision and version replies: str to return, or Exception to raise
        self.notes_replies: list = []     # scripted release-notes replies; an empty queue uses a valid default
        self.ai_patch = mock.patch.object(controller_release_decision.ReleaseDecision, 'ai_text', autospec=True,
                                          side_effect=self._fake_ai)
        self.ai_patch.start()
        self.addCleanup(self.ai_patch.stop)
        cmd_fn, run_fn = eg.patch_targets(self.store)
        self.p_cmd = mock.patch.object(controller_github, 'command', side_effect=cmd_fn)
        self.p_run = mock.patch.object(ctl.subprocess, 'run', side_effect=run_fn)
        self.p_cmd.start(); self.p_run.start()
        self.addCleanup(self.p_cmd.stop); self.addCleanup(self.p_run.stop)
        cfg = {'name': 'app', 'repo': REPO, 'directory': str(self.checkout), 'project_owner': OWNER,
               'project_number': 7,
               'release': {'enabled': True, 'workflow': 'release.yml', 'maintenance_days': 14,
                           'maintenance_min_renovate_prs': 3, 'required_assets': []}}
        glob = {'state_dir': str(tmp / 'state'), 'wrapper': str(tmp / 'wrapper'),
                'opencode': str(tmp / 'oc'), 'poll_seconds': 300, 'ci_poll_seconds': 90,
                'update_repository': 'example-owner/controller'}
        self.worker = controller_worker.ProjectWorker(cfg, glob, threading.Event(), threading.Lock())
        cdb.assign_roles(cdb.register_project(tmp / 'state', 'app', REPO, self.checkout))  # production activates controller.db first
        self.addCleanup(_close_worker, self.worker)
        self.worker.state.project.project_id = 'PVT_7'
        self.worker.state.project.status_field_id = 'FLD_7'
        self.worker.state.project.options = {'backlog': 'OPT_7_0', 'in progress': 'OPT_7_1',
                                       'review': 'OPT_7_2', 'done': 'OPT_7_3'}
        # Quota and checkpoints are clean; no task checkpoint unless a test creates one.

    # --- AI seam ------------------------------------------------------------
    def _fake_ai(self, worker, prompt, title):
        self.ai_calls.append((prompt, title))
        if title == 'release notes':
            if not self.notes_replies:
                return eg.notes_reply(prompt)
            reply = self.notes_replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        if not self.ai_replies:
            raise AssertionError(f'unscripted ai_text call: {title}')
        reply = self.ai_replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def ai_count(self) -> int:
        return len(self.ai_calls)

    def _restart_configured(self, cfg=None):
        """A new worker over the same GitHub world and state, with the Project configuration setUp gives it.

        `cfg` is the configuration the new worker reads; it defaults to the current worker's.
        """
        _close_worker(self.worker)
        self.worker = controller_worker.ProjectWorker(self.worker.state.cfg if cfg is None else cfg, self.worker.state.global_cfg,
                                        threading.Event(), threading.Lock())
        self.addCleanup(_close_worker, self.worker)
        self.worker.state.project.project_id = 'PVT_7'
        self.worker.state.project.status_field_id = 'FLD_7'
        self.worker.state.project.options = {'backlog': 'OPT_7_0', 'in progress': 'OPT_7_1',
                                       'review': 'OPT_7_2', 'done': 'OPT_7_3'}

    def notes_calls(self) -> list[str]:
        """The prompts of the release-notes calls, in order."""
        return [prompt for prompt, title in self.ai_calls if title == 'release notes']

    # --- world helpers -----------------------------------------------------------
    def set_main(self, sha: str):
        self.store._txn(lambda d: d['repos'][REPO].__setitem__('main_sha', sha))

    def attribute_main(self, base_sha: str, head_sha: str, pr_numbers: list[int]):
        """Test-side: main after `base_sha` is one commit per PR (in order), ending at `head_sha`."""
        commits = [(_sha('commit', REPO, str(n)), [n]) for n in pr_numbers]
        if commits:
            commits[-1] = (head_sha, commits[-1][1])
        else:
            commits = [(head_sha, [])]
        self.store.add_commits_after(REPO, base_sha, commits)

    def set_baseline(self, tag: str = 'v1.2.4', *, days_ago: float = 20, sha: str = OLD):
        self.store.set_release(REPO, tag, days_ago=days_ago)
        self.store._txn(lambda d: d['repos'][REPO]['tags'].__setitem__(tag, sha))

    def merged_pr(self, *, title: str, renovate: bool, body: str = '', days_ago: float = 0.2) -> int:
        """A PR merged into main after the baseline. Renovate identity is the genuine bot account."""
        user = RENOVATE if renovate else {'login': 'example-dev', 'type': 'User', 'id': 3003}
        n = self.store.add_merged_pr(REPO, days_ago=days_ago, user=user, title=title)
        self.store._txn(lambda d: d['repos'][REPO]['prs'][str(n)].__setitem__('body', body))
        return n

    def green_run(self, sha: str):
        self.store._txn(lambda d: d['repos'][REPO]['runs'].append(
            {'id': 5000 + len(d['repos'][REPO]['runs']), 'run_number': len(d['repos'][REPO]['runs']) + 1,
             'run_attempt': 1, 'head_sha': sha, 'event': 'push', 'status': 'completed',
             'conclusion': 'success'}))

    def vm_run(self, sha: str, *, run_id: int, conclusion: str = 'success', jobs_ok: bool = True):
        def change(d):
            r = d['repos'][REPO]
            r.setdefault('wf_runs', {}).setdefault('vm-lifecycle.yml', []).append(
                {'id': run_id, 'head_sha': sha, 'path': '.github/workflows/vm-lifecycle.yml',
                 'status': 'completed', 'conclusion': conclusion, 'event': 'workflow_dispatch'})
            rows = [{'name': n, 'conclusion': 'success' if jobs_ok else 'failure', 'id': i}
                    for i, n in enumerate(VM_JOBS)]
            r.setdefault('run_jobs', {})[str(run_id)] = rows
        self.store._txn(change)

    def release_run(self, tag: str, sha: str, *, run_id: int, conclusion: str | None = 'failure', status: str = 'completed'):
        """A native release workflow run of the tag's push: the shape `release_workflow_failure` reads."""
        def change(d):
            r = d['repos'][REPO]
            r.setdefault('wf_runs', {}).setdefault('release.yml', []).append(
                {'id': run_id, 'head_sha': sha, 'head_branch': tag, 'event': 'push', 'status': status,
                 'conclusion': conclusion, 'path': '.github/workflows/release.yml'})
        self.store._txn(change)

    def owner_comment(self, issue: int, body: str, *, user=None, created_at=None, updated_at=None) -> int:
        u = user or OWNER_USER
        return self.store.add_owner_comment(REPO, issue, body, user_id=u['id'], login=u['login'],
                                            created_at=created_at, updated_at=updated_at)

    def approve(self, issue: int, tag: str, sha: str, **stamps) -> int:
        """Owner approval in the same-account model (design §3): a comment by the viewer's numeric id."""
        return self.store.add_owner_comment(REPO, issue, f'APPROVE FEATURE RELEASE {tag} {sha}',
                                            user_id=VIEWER['id'], login=VIEWER['login'], **stamps)

    def _technical_baseline(self, *, renovate_prs: int = 3, body: str = ''):
        # 20 days since the baseline and enough Renovate PRs: maintenance is eligible on facts.
        self.set_baseline(days_ago=20)
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        numbers = [self.merged_pr(title=RENOVATE_TITLE, renovate=True, body=body) for _ in range(renovate_prs)]
        # Each Renovate PR is its own commit on main after the baseline, so every commit is attributable.
        self.attribute_main(OLD, MAIN_A, numbers)


    def _publish_patch(self, decision: str):
        # Technical releases take the next patch from the baseline; the AI calls are the decision and the prepared patch's notes.
        self.ai_replies.append(decision)
        self.run_release()             # decision, then prepare the patch coordinator
        self.run_release()             # qualify: technical types skip product qualification
        self.run_release()             # publish: no approval step exists for a technical release

    def _expire_backoff(self):
        for key in cdb.read_retries(self.worker):
            kind, _, number = key.partition(':')
            with self.worker.state.db.write() as tx:
                tx.clear_retry(self.worker.state.name, kind, int(number))

    def state(self) -> dict:
        """The release state as the controller reads it (coordinator and decision parts, empty when absent)."""
        return self.worker.ticket.load_release_state()

    def coord(self) -> dict:
        return self.state().get('coordinator') or {}

    def run_release(self, ai_allowed: bool = True):
        """One release_step over the current Project items, as one_iteration would call it."""
        self.worker.release.release_step(self.worker.state.project.active_items(), ai_allowed=ai_allowed)

    def tag_commit(self, tag: str) -> str | None:
        """The commit a tag resolves to, through annotated tag objects (what GitHub's ref API reports)."""
        r = self.store.read()['repos'][REPO]
        return controller_github.tag_target(REPO, tag) if r['tags'].get(tag) is not None else None

    def mutations_to(self, fragment: str) -> list[list[str]]:
        return [m['argv'] for m in self.store.mutations() if any(fragment in a for a in m['argv'])]

    def label_creates(self) -> list[list[str]]:
        return [m['argv'] for m in self.store.mutations() if m['argv'][1:3] == ['label', 'create']]

    def publish_release(self, tag: str, *, assets=(), days_ago: float = 0, body: str | None = None):
        """The native workflow's release: its body carries the coordinator's persisted notes unless a test says otherwise."""
        notes = self.coord().get('notes', '') if body is None else body
        self.store.set_release(REPO, tag, assets=assets, days_ago=days_ago, body=notes)


def _sha(*parts: str) -> str:
    return eg._sha(*parts)


class FirstReleaseScenario(CoordinatorHarness):
    """Scenario 1: first release end-to-end, restart, zero AI on idle polls."""

    def test_merged_fork_pr_lets_feature_prepare_succeed_with_its_title_in_the_notes(self):
        # M1: a merged PR from a fork is read by the notes path (fork-tolerant), not by the strict reader that
        # raised and stalled the worker. The title reaches the notes sanitised.
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        n = self.merged_pr(title='feat: from a fork @maintainer\x07 ok', renovate=False)
        self.store._txn(lambda d: d['repos'][REPO]['prs'][str(n)]['head'].__setitem__('repo', {'full_name': 'example-fork/app'}))
        self.attribute_main(OLD, MAIN_A, [n])
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()                               # must not raise: decision, then prepare
        coord = self.coord()
        self.assertEqual((coord.get('type'), coord.get('phase')), ('FEATURE', 'qualify'),
                         'FEATURE prepare succeeds with a merged fork PR in scope')
        notes = coord.get('notes') or ''
        self.assertIn('feat: from a fork @\u200bmaintainer ok', notes, 'the fork PR title is in the notes, sanitised')
        self.assertNotIn('\x07', notes, 'control characters are removed from the title')
        self.assertNotIn(' @maintainer', notes, 'an @ mention is neutralised')

    def test_first_feature_release_publishes_after_owner_approval_with_zero_idle_ai(self):
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.assertEqual(self.ai_count(), 3, 'decision, version proposal and one notes call; then none while idle')
        coord = self.coord()
        self.assertEqual((coord['type'], coord['tag'], coord['phase']), ('FEATURE', 'v1.3.0', 'qualify'))
        # Qualification passes only with a successful vm run; this repo has none configured, so the
        # candidate moves straight to approval on the next pass.
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'approval')
        # Owner approval is required before publication. Idle polls make no AI call.
        self.run_release()
        self.run_release()
        self.assertEqual(self.ai_count(), 3, 'idle polls must not call AI (the notes call was made once, in prepare)')
        self.assertEqual(len(self.notes_calls()), 1, 'idle polls reuse the persisted notes for the unchanged candidate')
        self.assertEqual(self.coord()['phase'], 'approval')
        request_id = self.coord()['request']['id']
        # Restart: a fresh worker over the same state directory resumes without AI.
        self.worker = self._restart_worker()
        self.run_release()
        self.assertEqual(self.ai_count(), 3, 'restart must not call AI again (decision, version, one notes call)')
        self.assertEqual(len(self.notes_calls()), 1, 'a restart reuses the persisted notes, no second notes call')
        self.assertEqual(self.coord()['request']['id'], request_id, 'restart must not repost the request')
        # Owner approval lands and publish happens exactly once.
        self.approve(coord['number'], 'v1.3.0', MAIN_A)
        self.run_release()                      # approval observed: phase moves to publish
        self.assertEqual(self.coord()['phase'], 'publish')
        self.run_release()                      # publish pushes the annotated tag
        self.assertEqual(self.tag_commit('v1.3.0'), MAIN_A)
        # The native release workflow, not the controller, publishes the GitHub release for the tag.
        self.publish_release('v1.3.0', days_ago=0)
        self.run_release()                      # verify: release visible, coordinator closed
        self.run_release()                      # verify again must not push a second time
        self.assertEqual(len(self.mutations_to('refs')), 1, 'tag ref must be created exactly once')
        self.assertEqual(self.store.issue(REPO, coord['number'])['state'], 'closed')
        self.assertEqual(self.state(), {})

    def _restart_worker(self):
        cfg = self.worker.state.cfg
        w = controller_worker.ProjectWorker(cfg, self.worker.state.global_cfg, threading.Event(), threading.Lock())
        self.addCleanup(_close_worker, w)
        return w


class DeletedRequestRepost(CoordinatorHarness):
    """A deleted approval request is reposted once on the same Issue; the old id never anchors approval."""

    def test_deleted_request_is_reposted_once_and_the_new_id_replaces_the_old(self):
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.run_release()
        self.run_release()
        number = self.coord()['number']
        old_id = self.coord()['request']['id']
        # The owner-visible request is deleted from the Issue.
        self.store._txn(lambda d: d['repos'][REPO]['comments'].__setitem__(
            str(number), [c for c in d['repos'][REPO]['comments'].get(str(number), []) if c['id'] != old_id]))
        self.run_release()
        new = self.coord()['request']
        self.assertNotEqual(new['id'], old_id, 'the deleted request is replaced, not reused')
        self.assertEqual(new['tag'], 'v1.3.0')
        self.assertEqual(new['sha'], MAIN_A)
        self.assertEqual(len(self.mutations_to(f'issues/{number}/comments')), 2,
                         'exactly one repost: the original request plus one replacement')
        self.assertEqual(self.coord()['phase'], 'approval')
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'), 'the deleted request never approved anything')


class StaleRequestAfterReset(CoordinatorHarness):
    """Re-adoption: an approval given for a request is never counted for a later request of the same SHA."""

    def _to_approval(self):
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()          # decision + version
        self.run_release()          # qualify passes
        self.run_release()          # request posted, approval waiting
        self.assertEqual(self.coord()['phase'], 'approval')

    def test_approval_given_before_a_same_sha_reset_does_not_publish(self):
        self._to_approval()
        number = self.coord()['number']
        old_request = self.coord()['request']
        # The owner approves the first request.
        self.approve(number, 'v1.3.0', MAIN_A)
        # A same-SHA reset (for example a baseline change that returns to the same candidate) invalidates
        # the request. The reset generates a new request nonce, so the old request must never be re-adopted.
        state = self.state()
        self.worker.ticket.reset_coordinator(state['coordinator'], phase='approval')   # the production reset path
        self.worker.ticket.save_release_state(state)
        self.run_release()
        new_request = self.coord()['request']
        self.assertIsNotNone(new_request)
        self.assertNotEqual(new_request['id'], old_request['id'], 'a fresh request is posted after the reset')
        self.assertEqual(self.coord()['phase'], 'approval',
                         'the approval given to the old request does not count for the new one')
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'))


class ApprovalEdgeCases(CoordinatorHarness):
    """Spec §1a approval rules: only the verified viewer's exact, untouched, newer comment counts."""

    def _request_phase(self) -> dict:
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()          # decision + version
        self.run_release()          # qualify passes (no vm workflow in this repo)
        self.run_release()          # request posted, approval waiting
        self.assertEqual(self.coord()['phase'], 'approval')
        return self.coord()

    def _assert_still_waiting(self):
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'approval', 'invalid approval must not publish')
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'))

    def test_foreign_numeric_id_with_owner_login_is_not_approval(self):
        c = self._request_phase()
        self.owner_comment(c['number'], f'APPROVE FEATURE RELEASE v1.3.0 {MAIN_A}',
                           user={'login': OWNER, 'type': 'User', 'id': 1001})
        self._assert_still_waiting()

    def test_forged_request_by_other_id_does_not_anchor_approval(self):
        c = self._request_phase()
        # A foreign account posts the exact approval text: it must not count, so the candidate waits.
        self.owner_comment(c['number'], f'APPROVE FEATURE RELEASE v1.3.0 {MAIN_A}', user=OTHER_USER)
        self._assert_still_waiting()

    def test_approval_for_wrong_tag_is_rejected(self):
        c = self._request_phase()
        self.approve(c['number'], 'v1.3.1', MAIN_A)
        self._assert_still_waiting()

    def test_approval_for_wrong_sha_is_rejected(self):
        c = self._request_phase()
        self.approve(c['number'], 'v1.3.0', OLD)
        self._assert_still_waiting()

    def test_approval_older_than_request_is_stale(self):
        c = self._request_phase()
        self.approve(c['number'], 'v1.3.0', MAIN_A, created_at='2026-11-01T00:00:00Z',
                     updated_at='2026-11-01T00:00:00Z')
        self._assert_still_waiting()

    def test_edited_approval_never_counts(self):
        c = self._request_phase()
        self.approve(c['number'], 'v1.3.0', MAIN_A, created_at='2026-11-26T12:30:00Z',
                     updated_at='2026-11-26T12:31:00Z')
        self._assert_still_waiting()

    def test_release_step_with_a_retrying_issue_still_polls_approval_without_ai(self):
        """Calls release_step directly, skipping the open-work gate in one_iteration. A retrying Issue
        entry is present; approval polling must still make no AI call and keep its request."""
        c = self._request_phase()
        cdb.seed_retry(self.worker, 'issue:12', {'failures': 1, 'until': 9e12, 'reason': 'retry: x'})
        ai_before = self.ai_count()
        self.run_release()
        self.run_release()
        self.assertEqual(self.ai_count(), ai_before, 'approval polling must stay AI-free')
        self.assertEqual(self.coord()['phase'], 'approval')
        self.assertEqual(self.coord()['request']['id'], c['request']['id'])
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'))

    def test_identity_lookup_failure_fails_closed(self):
        self._request_phase()
        with mock.patch.object(controller_github, 'viewer', side_effect=ctl.ControllerError('identity down')):
            with self.assertRaises(ctl.ControllerError):
                self.run_release()
        self.assertEqual(self.coord()['phase'], 'approval')
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'))


class ResponseLossScenario(CoordinatorHarness):
    """Scenario 2: the coordinator Issue POST commits but its response is lost; no duplicate ticket."""

    def test_lost_issue_post_response_adopts_the_ticket_without_duplicating(self):
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.store.lose_response_for('repos/example-owner/app/issues')
        with self.assertRaises(ctl.ControllerError):
            self.run_release()
        # The ticket exists on GitHub, but the controller never saw its number. The persisted nonce is the
        # only link, and the state still says "create" so the next pass must recover, not POST again.
        created = [i for i in self.store.read()['repos'][REPO]['issues'].values()
                   if 'autocontroller-release-coordinator' in i['body']]
        self.assertEqual(len(created), 1)
        self.assertEqual(self.coord().get('phase'), 'create')
        self.assertIsNone(self.coord().get('number'))
        self.assertEqual(self.ai_count(), 1, 'the decision is cached; the lost POST must not replay AI')
        self.run_release()
        issues = [i for i in self.store.read()['repos'][REPO]['issues'].values()
                  if 'autocontroller-release-coordinator' in i['body']]
        self.assertEqual(len(issues), 1, 'recovery must adopt the existing ticket, not create a second one')
        self.assertEqual(self.coord()['number'], created[0]['number'])
        self.assertEqual(self.coord()['phase'], 'qualify')
        self.assertEqual(self.ai_count(), 3, 'exactly one decision, one version proposal and one notes call in total')


class NonceRecoveryScenario(CoordinatorHarness):
    """Coordinator nonce mismatch: one legitimate ticket is adopted and re-marked; two still fail closed."""

    def _ticket(self, nonce: str) -> int:
        return self.store.add_issue(
            REPO, title='Release coordination: FEATURE release',
            body=f'<!-- autocontroller-release-coordinator nonce={nonce} -->\nAutonomous FEATURE release coordination.',
            author=VIEWER, association='OWNER')

    def test_one_legitimate_ticket_with_another_nonce_is_adopted_and_remarked(self):
        number = self._ticket('0123456789abcdef0123456789abcdef')
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        # Local state was lost: the persisted coordinator is a fresh create-phase record with a new nonce.
        self.worker.ticket.save_release_state({'coordinator': {
            'number': None, 'nonce': 'fedcba9876543210fedcba9876543210', 'type': 'FEATURE', 'phase': 'create',
            'baseline': 'v1.2.4', 'candidate': MAIN_A, 'tag': None, 'version_scope': [],
            'qualification': {'sha': None, 'run_id': None, 'dispatched_at': None}, 'request': None}})
        self.ai_replies.append('v1.3.0')  # the coordinator is in prepare: only the version proposal is asked
        self.run_release()
        self.assertEqual(self.coord()['number'], number, 'the one legitimate ticket is adopted')
        body = self.store.issue(REPO, number)['body']
        self.assertIn('nonce=fedcba9876543210fedcba9876543210', body, 'its marker is rewritten to the persisted nonce')
        self.assertNotIn('nonce=0123456789abcdef', body)
        self.assertEqual(self.store.read()['repos'][REPO]['issues'][str(number)]['state'], 'open')

    def test_a_viewer_issue_that_only_quotes_the_marker_is_not_adopted_or_modified(self):
        # Coordinator discovery: the marker must be the FIRST body line and the title must start with
        # `Release coordination:`. An issue that quotes the marker elsewhere is someone else's work.
        quoted = self.store.add_issue(
            REPO, title='Question about the coordinator marker', body=(
                'Why does the release bot write <!-- autocontroller-release-coordinator nonce=abcdef -->?'),
            author=VIEWER, association='OWNER')
        titled_wrong = self.store.add_issue(
            REPO, title='Notes', body='<!-- autocontroller-release-coordinator nonce=abcdef -->\nnotes',
            author=VIEWER, association='OWNER')
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        created = self.coord()['number']
        self.assertNotIn(created, (quoted, titled_wrong), 'a quoted or mis-titled issue is never adopted')
        for number, before in ((quoted, 'Why does the release bot'), (titled_wrong, 'notes')):
            body = self.store.issue(REPO, number)['body']
            self.assertIn(before, body)
            self.assertNotIn(f'nonce={self.coord()["nonce"]}', body, 'it is never re-marked')
        self.assertEqual(self.store.read()['repos'][REPO]['issues'][str(quoted)]['state'], 'open')

    def test_two_legitimate_tickets_with_other_nonces_still_fail_closed(self):
        self._ticket('0123456789abcdef0123456789abcdef')
        self._ticket('11111111111111111111111111111111')
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.worker.ticket.save_release_state({'coordinator': {
            'number': None, 'nonce': 'fedcba9876543210fedcba9876543210', 'type': 'FEATURE', 'phase': 'create',
            'baseline': 'v1.2.4', 'candidate': MAIN_A, 'tag': None, 'version_scope': [],
            'qualification': {'sha': None, 'run_id': None, 'dispatched_at': None}, 'request': None}})
        with self.assertRaises(ctl.ControllerError):
            self.run_release()
        self.assertEqual(self.mutations_to('issues'), [], 'ambiguous tickets: no adoption, no write')


class DecisionCallIsToolless(unittest.TestCase):
    """M4/B1/M1: the release decision call runs a controller-owned, tool-less agent on a private server.

    A fake `opencode` executable records what it was run with. `debug agents` (the non-AI preflight)
    prints the listing named by FAKE_AGENTS. `run` records argv/env/cwd and answers NO_RELEASE, or starts
    a child that outlives it in FAKE_MODE=sleep. No model, network or real OpenCode is used.
    """

    FAKE = '''#!/usr/bin/env python3
import json, os, subprocess, sys, time
argv = sys.argv[1:]
if argv[:2] == ["api", "GET"]:
    path = argv[2]
    if path.startswith("/api/session/ses_1/message"):
        data = [{"id":"msg_idle", "type":"idle", "outcome":"failed",
                 "error":{"type":os.environ.get("FAKE_IDLE_TYPE", "provider.rate-limit")}},
                {"id":"msg_assistant", "type":"assistant",
                 "model":{"providerID":"acme", "id":"model-x"}}]
    elif path == "/api/session/ses_1":
        data = {"id":"ses_1", "location":{"directory":os.getcwd()}}
    else:
        sys.exit(2)
    sys.stdout.write(json.dumps({"data": data}))
    sys.exit(0)
if argv[:2] == ["debug", "agents"]:
    with open(os.environ["FAKE_AGENTS_RECORD"], "w", encoding="utf-8") as fh:
        json.dump({"argv": argv, "cwd": os.getcwd(), "env": dict(os.environ)}, fh)
    if os.environ.get("FAKE_AGENTS_MODE") == "hang":
        # Like `debug agents --standalone` starting a private server: a child that outlives the leader.
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        with open(os.environ["FAKE_AGENTS_RECORD"] + ".child", "w", encoding="utf-8") as fh:
            fh.write(str(child.pid))
        time.sleep(600)
    sys.stdout.write(open(os.environ["FAKE_AGENTS"], encoding="utf-8").read())
    sys.exit(0)
record = {"argv": argv, "cwd": os.getcwd(), "env": dict(os.environ)}
with open(os.environ["FAKE_RECORD"], "w", encoding="utf-8") as fh:
    json.dump(record, fh)
if os.environ.get("FAKE_MODE") == "sleep":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    with open(os.environ["FAKE_RECORD"] + ".child", "w", encoding="utf-8") as fh:
        fh.write(str(child.pid))
    time.sleep(600)
if os.environ.get("FAKE_MODE") == "quota":
    sys.stdout.write(json.dumps({"type":"error", "sessionID":"ses_1",
                                 "error":{"type":"provider.rate-limit"}}) + "\\n")
    sys.exit(1)
if os.environ.get("FAKE_MODE") == "generic":
    sys.stdout.write(json.dumps({"type":"error", "sessionID":"ses_1",
                                 "error":{"type":"provider.auth"}}) + "\\n")
    sys.exit(1)
if os.environ.get("FAKE_MODE") == "mixed":
    sys.stdout.write(json.dumps({"type":"error", "sessionID":"ses_1",
                                 "error":{"type":"provider.rate-limit"}}) + "\\n")
    sys.stdout.write(json.dumps({"type":"error", "sessionID":"ses_1",
                                 "error":{"type":"provider.auth"}}) + "\\n")
    sys.exit(1)
sys.stdout.write(json.dumps({"type":"text", "sessionID":"ses_1",
                            "part":{"type":"text", "text":"NO_RELEASE\\n"}}) + "\\n")
'''

    @staticmethod
    def _listing(*agents) -> str:
        """Rendering of `opencode debug agents --standalone` (a JSON array, rules in order)."""
        return json.dumps(list(agents), indent=2)

    @staticmethod
    def _agent(permissions, agent_id=None) -> dict:
        return {'id': agent_id or release_policy.DECISION_AGENT, 'name': agent_id or release_policy.DECISION_AGENT,
                'mode': 'primary', 'hidden': True, 'permissions': permissions}

    DENY_ALL = [{'action': '*', 'resource': '*', 'effect': 'allow'}, {'action': '*', 'resource': '*', 'effect': 'deny'}]

    def setUp(self):
        tmp = Path(tempfile.mkdtemp(prefix='decision-'))
        self.addCleanup(shutil.rmtree, tmp, True)
        self.tmp = tmp
        self.record = tmp / 'record.json'
        self.agents_record = tmp / 'agents-record.json'
        self.agents_out = tmp / 'agents.json'
        self.agents_out.write_text(self._listing(self._agent(self.DENY_ALL)), encoding='utf-8')
        self.fake = tmp / 'opencode'
        self.fake.write_text(self.FAKE, encoding='utf-8')
        self.fake.chmod(0o755)
        self.cfg = {'name': 'app', 'repo': REPO, 'directory': str(tmp / 'checkout'), 'project_owner': OWNER,
                    'project_number': 7, 'release': {'enabled': True}}
        # The state dir is a private location outside the shared temporary directory, so the
        # 'not under /tmp' check is real. It is created with a unique name and removed after the test.
        self.state = Path(tempfile.mkdtemp(prefix='autocontroller-state-', dir=str(Path.home())))
        self.addCleanup(shutil.rmtree, self.state, True)
        self.glob = {'state_dir': str(self.state), 'wrapper': str(tmp / 'wrapper'),
                     'opencode': str(self.fake), 'poll_seconds': 300, 'update_repository': 'example-owner/controller',
                     'release_decision_timeout_seconds': 30}
        self.worker = controller_worker.ProjectWorker(self.cfg, self.glob, threading.Event(), threading.Lock())
        cdb.assign_roles(cdb.register_project(self.state, 'app', REPO, self.cfg['directory']))  # production activates controller.db first
        self.addCleanup(_close_worker, self.worker)
        env = {'GH_TOKEN': 'ghp_secret', 'GITHUB_TOKEN': 'ghs_secret', 'GH_ENTERPRISE_TOKEN': 'x',
               'FAKE_RECORD': str(self.record), 'FAKE_AGENTS': str(self.agents_out),
               'FAKE_AGENTS_RECORD': str(self.agents_record),
               'OPENCODE_SESSION_ID': 'ses_1', 'AUTOCONTROLLER_X': '1',
               'AUTONOMY_Y': '2', 'OPENAI_API_KEY': 'provider-key', 'HOME': str(tmp / 'home'),
               'OPENCODE_PERMISSION': '{"*":"allow"}', 'OPENCODE_CONFIG': str(tmp / 'operator.json'),
               'OPENCODE_CONFIG_DIR': str(tmp / 'operator-dir')}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, mode: str = 'ok', timeout: int = 30) -> str:
        self.glob['release_decision_timeout_seconds'] = timeout
        self.worker.state.global_cfg = self.glob
        with mock.patch.dict(os.environ, {'FAKE_MODE': mode}):
            return self.worker.decision.ai_text('decide', 'release decision')

    def _record(self) -> dict:
        return json.loads(self.record.read_text(encoding='utf-8'))

    def test_the_call_uses_the_tool_less_agent_and_the_deny_config(self):
        self.assertEqual(self._run().strip(), 'NO_RELEASE')
        rec = self._record()
        self.assertIn('--agent', rec['argv'])
        self.assertEqual(rec['argv'][rec['argv'].index('--agent') + 1], release_policy.DECISION_AGENT)
        self.assertNotIn('--auto', rec['argv'], 'the call never auto-approves permissions')
        config = json.loads(rec['env']['OPENCODE_CONFIG_CONTENT'])
        self.assertEqual(config, release_policy.DECISION_AGENT_CONFIG)
        self.assertEqual(config['agents'][release_policy.DECISION_AGENT]['permissions'],
                         [{'action': '*', 'resource': '*', 'effect': 'deny'}])

    def test_the_call_attaches_to_a_private_standalone_server(self):
        # B1: a shared service does not see the inline agent config; the call must run its own server.
        self._run()
        argv = self._record()['argv']
        self.assertIn('--standalone', argv, 'the call runs a private server so the inline config is visible')
        self.assertEqual(argv[0], 'run')

    def test_github_tokens_are_stripped_and_gh_config_is_an_empty_scratch_dir(self):
        self._run()
        env = self._record()['env']
        for name in ('GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN'):
            self.assertNotIn(name, env, f'{name} must not reach the decision call')
        self.assertNotIn('AUTOCONTROLLER_X', env)
        self.assertNotIn('AUTONOMY_Y', env)
        self.assertNotIn('OPENCODE_SESSION_ID', env)
        # Operator overrides must not widen the tool-less decision agent.
        self.assertNotIn('OPENCODE_PERMISSION', env)
        self.assertEqual(env['OPENCODE_CONFIG_CONTENT'], json.dumps(release_policy.DECISION_AGENT_CONFIG, sort_keys=True),
                         'only the controller inline config is set')
        self.assertNotIn('OPENCODE_CONFIG', env)
        self.assertEqual(env['OPENAI_API_KEY'], 'provider-key', 'provider auth is kept')
        gh_dir = Path(env['GH_CONFIG_DIR'])
        self.assertNotEqual(gh_dir, self.tmp / 'home' / '.config' / 'gh')
        self.assertEqual(list(gh_dir.iterdir()) if gh_dir.exists() else [], [],
                         'GH_CONFIG_DIR is an empty directory')

    def test_project_config_and_claude_code_are_disabled_and_operator_config_dir_is_stripped(self):
        # M1: a world-writable cwd could inject project config. The call disables it and strips the dirs.
        self._run()
        env = self._record()['env']
        self.assertEqual(env.get('OPENCODE_DISABLE_PROJECT_CONFIG'), '1')
        self.assertEqual(env.get('OPENCODE_DISABLE_CLAUDE_CODE'), '1')
        self.assertNotIn('OPENCODE_CONFIG_DIR', env, 'an operator config directory is not read')

    def test_the_call_runs_in_a_private_0700_directory_under_the_state_dir(self):
        self._run()
        cwd = Path(self._record()['cwd'])
        # The isolated test HOME may itself live under the system temp dir, so check the parent chain
        # instead of a path prefix: the cwd is never a direct child of the shared temporary directory.
        self.assertNotEqual(cwd.parent.resolve(), Path(tempfile.gettempdir()).resolve(),
                            'the cwd is not in a shared temporary directory')
        self.assertTrue(str(cwd).startswith(str(self.worker.state.pdir)), 'the cwd is under the private project state dir')
        self.assertTrue(cwd.name.startswith('autocontroller-ai-'))
        self.assertFalse(cwd.exists(), 'the scratch directory is removed after the call')

    def test_the_scratch_directory_is_mode_0700(self):
        seen = {}
        real = ctl.subprocess.Popen

        def probe(argv, **kwargs):
            if argv[1:2] == ['run']:
                seen['mode'] = os.stat(kwargs['cwd']).st_mode & 0o777
            return real(argv, **kwargs)
        with mock.patch.object(ctl.subprocess, 'Popen', side_effect=probe):
            self._run()
        self.assertEqual(seen['mode'], 0o700)

    def test_timeout_kills_the_child_that_outlives_the_decision_call(self):
        with self.assertRaises(ctl.ControllerError):
            self._run(mode='sleep', timeout=1)
        child = int((self.record.parent / 'record.json.child').read_text(encoding='utf-8'))
        self.assertTrue(self._await_dead(child), 'the child of the decision call is killed with its process group')

    # --- #338: a release AI call killed by the controller's stop is not a failure ------------------------------

    # Both codes a SIGTERM'd child can report: Popen's -15, and the OpenCode CLI's shell-visible 143 (128 + 15).
    SIGTERM_EXITS = (-signal.SIGTERM, 128 + signal.SIGTERM)

    def _run_with_killed_child(self, *, returncode: int, stop_during_wait: bool):
        """Run the real ai_text with a child that exits with `returncode` (a SIGTERM kill, as a control-group stop does).

        With stop_during_wait, the controller's stop is set while the call waits for the child, as
        systemd's SIGTERM does; otherwise the child dies on its own with no stop. The Popen is a fake, so no
        real signal or timing is involved.
        """
        stop = self.worker.state.stop

        class KilledChild:
            pid = 4300

            def communicate(self, timeout=None):
                if stop_during_wait:
                    stop.set()
                return '', ''

        KilledChild.returncode = returncode
        self.worker.state.global_cfg = self.glob
        self.glob['release_decision_timeout_seconds'] = 30
        with mock.patch.object(controller_release_decision.subprocess, 'Popen', return_value=KilledChild()), \
             mock.patch.object(controller_release_decision.ReleaseDecision, 'ensure_decision_agent_preflight'), \
             mock.patch.object(controller_release_decision.ReleaseDecision, 'decision_model_ref',
                               return_value='acme/model-x'), \
             mock.patch.object(controller_release_decision.ReleaseDecision, '_decision_native_quota', return_value=None):
            return self.worker.decision.ai_text('decide', 'release decision')

    def test_a_release_ai_call_killed_by_the_stop_raises_stopped_not_a_failure(self):
        # Before the fix the child's exit became a ControllerError, which the callers record as release:0.
        for code in self.SIGTERM_EXITS:
            with self.subTest(returncode=code), self.assertRaises(github_api.Stopped):
                self._run_with_killed_child(returncode=code, stop_during_wait=True)

    def test_a_release_ai_child_failure_without_a_stop_is_still_a_controller_error(self):
        for code in self.SIGTERM_EXITS:
            with self.subTest(returncode=code), self.assertRaises(ctl.ControllerError):
                self._run_with_killed_child(returncode=code, stop_during_wait=False)

    def test_a_non_sigterm_child_failure_with_the_stop_set_is_still_a_controller_error(self):
        # A genuine failure (rc 1) is not a stop-kill, even when the stop is set during the call.
        with self.assertRaises(ctl.ControllerError):
            self._run_with_killed_child(returncode=1, stop_during_wait=True)

    def _preflight(self):
        """Run the real preflight inside a real decision scratch directory (gh-config lives there)."""
        with self.worker.decision.decision_scratch() as scratch:
            self.worker.decision.ensure_decision_agent_preflight(scratch)

    def test_a_stop_killed_preflight_raises_stopped_and_writes_no_refusal_notice(self):
        # #338: `debug agents` killed by the stop (143 from the CLI) must not write the "release decisions refused"
        # notice or back off release:0. Before the fix it did both.
        stop = self.worker.state.stop

        class KilledListing:
            pid = 4310

            def communicate(self, timeout=None):
                stop.set()
                return '', ''

        for code in self.SIGTERM_EXITS:
            KilledListing.returncode = code
            with self.subTest(returncode=code), \
                 mock.patch.object(controller_release_decision.subprocess, 'Popen', return_value=KilledListing()), \
                 mock.patch.object(self.worker.state, 'notice') as notice:
                with self.assertRaises(github_api.Stopped):
                    self._preflight()
                notice.assert_not_called()
            stop.clear()

    def test_a_preflight_failure_without_a_stop_still_writes_the_refusal_notice(self):
        # A genuine listing failure (rc 1, no stop) keeps today's notice and refusal.
        class FailedListing:
            pid = 4311
            returncode = 1

            def communicate(self, timeout=None):
                return '', ''

        with mock.patch.object(controller_release_decision.subprocess, 'Popen', return_value=FailedListing()), \
             mock.patch.object(self.worker.state, 'notice') as notice:
            with self.assertRaises(ctl.ControllerError):
                self._preflight()
        notice.assert_called_once()
        self.assertEqual(notice.call_args.args[0], 'release-decision-preflight')

    def test_a_stop_during_admission_raises_stopped_and_starts_no_child(self):
        # #338: the stop is already set when admission runs. Refused because of the stop: Stopped, not a refusal failure.
        self.worker.state.stop.set()
        with mock.patch.object(controller_release_decision.subprocess, 'Popen') as popen, \
             mock.patch.object(controller_release_decision.ReleaseDecision, 'ensure_decision_agent_preflight'), \
             mock.patch.object(controller_release_decision.ReleaseDecision, 'decision_model_ref',
                               return_value='acme/model-x'):
            with self.assertRaises(github_api.Stopped):
                self.worker.decision.ai_text('decide', 'release decision')
        popen.assert_not_called()

    def test_a_quota_refusal_at_admission_stays_a_controller_error(self):
        # Quota refusal (no stop): unchanged, still a ControllerError that backs off release:0.
        with mock.patch.object(controller_release_decision.subprocess, 'Popen') as popen, \
             mock.patch.object(controller_release_decision.ReleaseDecision, 'ensure_decision_agent_preflight'), \
             mock.patch.object(controller_release_decision.ReleaseDecision, 'decision_model_ref',
                               return_value='acme/model-x'), \
             mock.patch.object(controller_release_decision.ai_quota, 'paid_admission') as admission:
            admission.return_value.__enter__.return_value = False
            with self.assertRaises(ctl.ControllerError):
                self.worker.decision.ai_text('decide', 'release decision')
        popen.assert_not_called()

    def test_a_child_sigterm_just_before_the_stop_is_still_a_stop(self):
        # Signal ordering: the child exits -SIGTERM first; the controller's stop is set during the bounded grace wait.
        # The wait is replaced by an Event whose wait() sets the stop, so the ordering is deterministic (no timing).
        original_stop = self.worker.state.stop

        class LateStop(threading.Event):
            def wait(self_, timeout=None):
                self_.set()  # the controller's handler sets the stop while the grace wait runs
                return True

        class KilledChild:
            pid = 4302
            returncode = -signal.SIGTERM

            def communicate(self, timeout=None):
                return '', ''

        self.glob['release_decision_timeout_seconds'] = 30
        self.worker.state.global_cfg = self.glob
        late = LateStop()
        self.worker.state.stop = late
        self.addCleanup(setattr, self.worker.state, 'stop', original_stop)
        with mock.patch.object(controller_release_decision.subprocess, 'Popen', return_value=KilledChild()), \
             mock.patch.object(controller_release_decision.ReleaseDecision, 'ensure_decision_agent_preflight'), \
             mock.patch.object(controller_release_decision.ReleaseDecision, 'decision_model_ref',
                               return_value='acme/model-x'), \
             mock.patch.object(controller_release_decision.ReleaseDecision, '_decision_native_quota', return_value=None):
            with self.assertRaises(github_api.Stopped):
                self.worker.decision.ai_text('decide', 'release decision')
        self.assertTrue(late.is_set(), 'the stop arrived during the grace wait')

    def _release_decision_with_killed_child(self, *, stop_during_wait: bool):
        """The real caller (release_decision_for) over the real ai_text, with a -SIGTERM child (see above)."""
        stop = self.worker.state.stop

        class KilledChild:
            pid = 4301
            returncode = -signal.SIGTERM

            def communicate(self, timeout=None):
                if stop_during_wait:
                    stop.set()
                return '', ''

        facts = {'baseline': 'v1.2.3', 'unreleased': [], 'commits_ahead': 1}
        self.worker.state.global_cfg = self.glob
        self.glob['release_decision_timeout_seconds'] = 30
        with mock.patch.object(controller_release_decision.subprocess, 'Popen', return_value=KilledChild()), \
             mock.patch.object(controller_release_decision.ReleaseDecision, 'ensure_decision_agent_preflight'), \
             mock.patch.object(controller_release_decision.ReleaseDecision, 'decision_model_ref',
                               return_value='acme/model-x'), \
             mock.patch.object(controller_release_decision.ReleaseDecision, 'release_ai_pause', return_value=False), \
             mock.patch.object(controller_release_decision.ReleaseDecision, '_decision_native_quota', return_value=None):
            return self.worker.release.release_decision_for({}, facts, True)

    def test_release_decision_killed_by_the_stop_records_no_retry_and_no_ai_failure_state(self):
        # #338: the stop kills the decision child. The caller must not record release:0 (a >=10 min backoff that grows
        # with each repeat) nor any AI failure state, and the stop must propagate out of the worker.
        with self.assertRaises(github_api.Stopped):
            self._release_decision_with_killed_child(stop_during_wait=True)
        self.assertEqual(self.worker.state.retry_map().get('release:0'), None,
                         'a stop-killed release call records no retry')
        quota = read_quota(self.state / storage.DB_NAME, {})
        self.assertEqual((quota.get('models'), quota.get('sources')), ({}, {}),
                         'a stop-killed release call records no AI failure state')

    def test_release_decision_failure_without_a_stop_still_records_the_release_retry(self):
        # A genuine failure (no stop) keeps today's behaviour: one release:0 backoff, no replay.
        self.assertIsNone(self._release_decision_with_killed_child(stop_during_wait=False))
        self.assertIsNotNone(self.worker.state.retry_map().get('release:0'),
                             'a non-stop failure still records the release:0 retry')

    @staticmethod
    def _alive(pid: int) -> bool:
        try:
            with open(f'/proc/{pid}/stat', encoding='utf-8') as fh:
                return fh.read().split(')')[-1].split()[0] != 'Z'
        except OSError:
            return False

    @classmethod
    def _await_dead(cls, pid: int, timeout: float = 5.0) -> bool:
        """Poll until pid is gone or a zombie, up to `timeout` s (signal delivery is asynchronous under load).

        Returns False if the process is still alive at the deadline (after killing it, so no sleeper is left
        behind), so a missing group kill still fails.
        """
        deadline = time.monotonic() + timeout
        while cls._alive(pid):
            if time.monotonic() >= deadline:
                os.kill(pid, signal.SIGKILL)
                return False
            time.sleep(0.05)
        return True

    # --- preflight (M1): debug agents --standalone must show the deny-all agent --------------------------

    def _run_refused(self, listing: str) -> None:
        self.agents_out.write_text(listing, encoding='utf-8')
        with self.assertRaises(ctl.ControllerError):
            self._run()
        self.assertFalse(self.record.exists(), 'the decision call is not made when the preflight refuses')

    def test_preflight_present_and_denied_allows_the_decision(self):
        self.agents_out.write_text(self._listing(self._agent(self.DENY_ALL)), encoding='utf-8')
        self.assertEqual(self._run().strip(), 'NO_RELEASE')
        self.assertTrue(self.record.exists())
        preflight = self._agents_record()
        self.assertEqual(preflight['argv'], ['debug', 'agents', '--standalone'])
        self.assertEqual(preflight['env'].get('OPENCODE_DISABLE_PROJECT_CONFIG'), '1')
        self.assertTrue(str(preflight['cwd']).startswith(str(self.worker.state.pdir)),
                        'the preflight runs in the same private directory as the decision call')

    def test_trailing_bash_allow_after_deny_all_is_refused(self):
        # Minor 2: the last `*`/`*` rule is a deny, but a later rule re-allows a tool. Every rule after the
        # deny-all must also be a deny, so the decision is refused.
        rules = self.DENY_ALL + [{'action': 'bash', 'resource': 'rm -rf *', 'effect': 'allow'}]
        self._run_refused(self._listing(self._agent(rules)))

    def test_preflight_timeout_kills_the_whole_group_and_refuses_the_decision(self):
        # A hung `debug agents --standalone` that started a child: the timeout kills the group, not only the
        # leader, so the child is not orphaned. The decision is refused, not made.
        with mock.patch.dict(os.environ, {'FAKE_AGENTS_MODE': 'hang'}), \
                mock.patch.object(controller_release_decision, 'PREFLIGHT_TIMEOUT_SECONDS', 1):
            with self.assertRaises(ctl.ControllerError):
                self._run()
        self.assertFalse(self.record.exists(), 'the decision call is not made when the preflight times out')
        child = int(Path(str(self.agents_record) + '.child').read_text(encoding='utf-8'))
        self.assertTrue(self._await_dead(child), 'the preflight child is killed with its process group')

    def test_preflight_subagent_mode_refuses_the_decision(self):
        # The call runs the agent with `--agent`, so a listing that calls it a subagent is refused.
        agent = self._agent(self.DENY_ALL)
        agent['mode'] = 'subagent'
        self._run_refused(self._listing(agent))

    def test_preflight_missing_mode_refuses_the_decision(self):
        agent = self._agent(self.DENY_ALL)
        del agent['mode']
        self._run_refused(self._listing(agent))

    def test_preflight_missing_agent_refuses_the_decision(self):
        self._run_refused(self._listing(self._agent(self.DENY_ALL, agent_id='build')))

    def test_preflight_widened_last_star_allow_refuses_the_decision(self):
        widened = [{'action': '*', 'resource': '*', 'effect': 'deny'}, {'action': '*', 'resource': '*', 'effect': 'allow'}]
        self._run_refused(self._listing(self._agent(widened)))

    def test_preflight_unparsable_output_refuses_the_decision(self):
        self._run_refused('not json at all')

    def test_preflight_runs_before_every_decision_call_and_is_not_cached(self):
        # Minor 3: no per-process cache. The listing is read before each ai_text call, so a deny-all that is
        # removed between two decisions is refused on the second.
        calls = []
        real_popen = ctl.subprocess.Popen

        def counting_popen(argv, *a, **kw):
            if list(argv[1:]) == ['debug', 'agents', '--standalone']:
                calls.append(list(argv))
            return real_popen(argv, *a, **kw)

        with mock.patch.object(ctl.subprocess, 'Popen', side_effect=counting_popen):
            self._run()
            self.record.unlink()
            self._run()
        self.assertEqual(len(calls), 2, 'the preflight runs before each decision call')
        self.assertTrue(self.record.exists())
        self.agents_out.write_text(self._listing(self._agent(self.DENY_ALL[:1])), encoding='utf-8')
        self.record.unlink()
        with self.assertRaises(ctl.ControllerError):
            self._run()
        self.assertFalse(self.record.exists(), 'a no-longer-deny-all agent is refused on the next call')

    def _agents_record(self) -> dict:
        return json.loads(self.agents_record.read_text(encoding='utf-8'))


class NoPriorReleaseScenario(CoordinatorHarness):
    """First-ever release: no baseline, no tag. Initial version, owner approval, tag, native verify."""

    def test_first_feature_release_with_no_prior_release_publishes_v1_0_0_after_approval(self):
        # No set_baseline: the repository has never released. Its merged history is the whole scope.
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: first thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.0.0'])
        self.run_release()
        self.assertEqual(self.ai_count(), 3, "decision, version proposal and one notes call")
        self.assertIsNone(self.state().get('decision', {}).get('facts', {}).get('baseline'))
        self.assertEqual((self.coord()['type'], self.coord()['tag']), ('FEATURE', 'v1.0.0'))
        self.run_release()                       # qualify: no vm workflow configured here
        self.assertEqual(self.coord()['phase'], 'approval')
        self.run_release()                       # the request is posted for the exact candidate
        self.assertIsNotNone(self.coord()['request'])
        self.assertEqual(self.coord()['tag'], 'v1.0.0')
        self.assertEqual(self.ai_count(), 3, 'idle waiting makes no AI call, including with no baseline (one notes call)')
        self.approve(self.coord()['number'], 'v1.0.0', MAIN_A)
        self.run_release()                       # approval observed
        self.run_release()                       # publish: one annotated tag
        self.assertEqual(self.tag_commit('v1.0.0'), MAIN_A)
        self.assertEqual(len(self.mutations_to('refs')), 1, 'the first tag is pushed exactly once')
        number = self.coord()['number']
        self.publish_release('v1.0.0', days_ago=0)   # the native workflow publishes the release
        self.run_release()                       # verify
        self.assertEqual(self.store.issue(REPO, number)['state'], 'closed')
        self.assertEqual(self.state(), {})


class DecisionFactsScenario(CoordinatorHarness):
    """Facts edge cases: a large unreleased backlog is decided on all rows; advisory errors fail closed."""

    def test_more_than_one_hundred_unreleased_prs_still_get_a_decision_with_a_capped_list(self):
        self.set_baseline(days_ago=1)
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        for _ in range(101):
            self.merged_pr(title='feat: many', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.assertEqual(self.ai_count(), 3, 'a backlog over the row cap is decided, not stuck forever (one notes call)')
        self.assertEqual(self.ai_calls[0][1], 'release decision')
        prompt = self.ai_calls[0][0]
        start = prompt.index('{')
        facts = json.loads(prompt[start:prompt.rindex('}') + 1])
        self.assertEqual(len(facts['unreleased']), 100, 'only 100 rows reach the AI')
        self.assertEqual(facts['unreleased_total'], 101, 'the full count is still reported')

    def test_renovate_count_is_taken_over_every_row_not_only_the_sent_ones(self):
        # The gate needs every row to judge Renovate-only scope: a non-Renovate row beyond the first 100
        # must make a MAINTENANCE/HOTFIX outcome illegal even though the AI sees only 100 rows.
        self.set_baseline(days_ago=20)
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        for _ in range(100):
            self.merged_pr(title=RENOVATE_TITLE, renovate=True)
        self.merged_pr(title='feat: late human change', renovate=False)
        self.ai_replies.append('MAINTENANCE')
        self.run_release()
        self.assertIsNone(self.coord().get('type'), 'a non-Renovate row beyond 100 blocks a technical release')
        self.assertIsNone(self.store.tag(REPO, 'v1.2.5'))

    def test_unknown_ghsa_in_a_renovate_body_still_gets_a_decision_and_no_hotfix(self):
        # M2: an advisory id the global database does not know is not verified. The decision still happens and
        # the gate refuses HOTFIX (no verified high/critical advisory), instead of blocking releases forever.
        self.set_baseline(days_ago=20)
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title=RENOVATE_TITLE, renovate=True, body='Fixes GHSA-nope-0000-aaaa')
        self.ai_replies.append('HOTFIX')
        self.run_release()
        self.assertEqual(self.ai_count(), 1, 'the decision is made despite the unknown advisory')
        self.assertEqual(self.state()['decision']['outcome'], 'HOTFIX', 'the model answered HOTFIX')
        self.assertNotIn('coordinator', self.state(), 'the policy gate refuses HOTFIX: no coordinator is opened')
        self.assertIsNone(self.store.tag(REPO, 'v1.2.5'), 'no HOTFIX tag: the advisory is not verified')

    def test_advisory_rated_critical_later_on_the_same_main_gets_one_new_decision_and_hotfix(self):
        # Minor 1: an advisory the database does not know yet (unverified) is later rated critical while main has
        # NOT moved. The stored facts must not hide it: exactly one new decision, then the HOTFIX path.
        self.set_baseline(days_ago=20)
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        pr = self.merged_pr(title=RENOVATE_TITLE, renovate=True, body='Fixes CVE-2026-7777')
        self.attribute_main(OLD, MAIN_A, [pr])
        self.ai_replies.append('MAINTENANCE')
        self.run_release()                          # decision on the unverified advisory: MAINTENANCE stays
        self.assertEqual(self.ai_count(), 1, 'the decision only: no coordinator, so no notes yet')
        self.store.set_advisory('CVE-2026-7777', 'critical')   # the advisory is rated later; main is the same
        self.ai_replies.append('HOTFIX')
        self.run_release()                          # the stored advisory ids are verified again: one new decision
        decisions = [t for _, t in self.ai_calls if t == 'release decision']
        self.assertEqual(len(decisions), 2, 'one new decision on the changed advisory verdict')
        self.assertEqual(self.state()['decision']['outcome'], 'HOTFIX')
        self.assertEqual(self.coord().get('type'), 'HOTFIX', 'the HOTFIX path is taken without a main change')
        self.run_release()
        self.run_release()
        self.assertEqual(self.tag_commit('v1.2.5'), MAIN_A, 'the verified HOTFIX ships')
        self.assertEqual(sum(1 for _, t in self.ai_calls if t == 'release decision'), 2,
                         'no further decisions once the verdict is stable')

    def test_advisory_lookup_failure_makes_no_decision_and_no_ai_call(self):
        # M: a failed advisory lookup is "facts unavailable": no AI call, no persisted decision.
        self.set_baseline(days_ago=20)
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title=RENOVATE_TITLE, renovate=True, body='Security fix for CVE-2026-7777')
        real = self.store.run_gh

        def fail_advisory(argv, actor='controller', input=None):
            if any('advisories' in a for a in argv):
                raise ctl.ControllerError('Command rc=1: advisories: HTTP 503 Service Unavailable')
            return real(argv, actor=actor, input=input)

        with mock.patch.object(self.store, 'run_gh', side_effect=fail_advisory):
            self.run_release()
        self.assertEqual(self.ai_count(), 0, 'an unreadable advisory never reaches the decision')
        self.assertEqual(self.state(), {}, 'nothing is persisted while the facts are incomplete')
        self.assertIsNone(self.store.tag(REPO, 'v1.2.5'))


class ShaChangeWhileWaitingScenario(CoordinatorHarness):
    """Scenario 3: main moves to B while the A request waits. A's approval never publishes B."""

    def _to_approval_on(self, sha: str, tag: str = 'v1.3.0'):
        self.set_main(sha)
        self.green_run(sha)
        self.ai_replies.extend(['FEATURE', tag])
        self.run_release()          # decision + version
        self.run_release()          # qualify passes (no vm workflow configured)
        self.run_release()          # request for this exact tag/sha posted
        self.assertEqual(self.coord()['phase'], 'approval')
        self.assertEqual((self.coord()['candidate'], self.coord()['tag']), (sha, tag))

    def test_main_moving_during_wait_rejects_old_approval_and_publishes_new_sha_once(self):
        self.set_baseline()
        self.merged_pr(title='feat: thing', renovate=False)
        self._to_approval_on(MAIN_A)
        request_a = self.coord()['request']
        number = self.coord()['number']
        # The owner approves A's exact text while main is still A...
        # ...but main moves to B before the approval is observed.
        self.set_main(MAIN_B)
        self.green_run(MAIN_B)
        self.approve(number, 'v1.3.0', MAIN_A)
        self.run_release()
        self.assertEqual(self.coord()['candidate'], MAIN_B, 'the coordinator must re-anchor on the new main')
        self.assertEqual(self.coord()['phase'], 'qualify', 'a new candidate must requalify before approval')
        self.assertIsNone(self.coord()['request'], 'the A request must be dropped with the old candidate')
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'), 'A approval must never publish B')
        # Requalify, then post a fresh request for exactly B.
        self.run_release()
        self.run_release()
        request_b = self.coord()['request']
        self.assertIsNotNone(request_b)
        self.assertNotEqual(request_b['id'], request_a['id'])
        self.assertEqual((request_b['tag'], request_b['sha']), ('v1.3.0', MAIN_B))
        self.assertEqual(self.coord()['phase'], 'approval')
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'))
        # Only a fresh approval of B publishes, exactly once.
        self.approve(number, 'v1.3.0', MAIN_B)
        self.run_release()
        self.run_release()
        self.assertEqual(self.tag_commit('v1.3.0'), MAIN_B)
        self.assertEqual(len(self.mutations_to('refs')), 1, 'publish must push exactly one tag')


class RenovateAndMainBeforeTagScenario(CoordinatorHarness):
    """Scenario 4: main moves right before the tag push. The publish re-checks and never pushes a stale SHA."""

    def test_main_moving_right_before_the_tag_push_requalifies_instead_of_pushing_stale_sha(self):
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.run_release()
        self.run_release()
        number = self.coord()['number']
        self.approve(number, 'v1.3.0', MAIN_A)
        self.run_release()                     # approval observed; coordinator is at publish
        self.assertEqual(self.coord()['phase'], 'publish')
        # Main moves to B between approval and push, as a Renovate merge would do in the window.
        self.set_main(MAIN_B)
        self.green_run(MAIN_B)
        self.run_release()
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'), 'the stale A candidate must never be pushed')
        self.assertEqual(self.mutations_to('refs'), [], 'no tag ref may be created for A')
        self.assertEqual(self.coord()['candidate'], MAIN_B)
        self.assertEqual(self.coord()['phase'], 'qualify')

    def test_main_moving_inside_the_publish_pass_is_caught_by_the_publish_recheck(self):
        # Race: the coordinator reads main = A, then main becomes B before the push. Only the
        # publish-time re-check can stop a stale A tag, so the first read returns A and later reads B.
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.run_release()
        self.run_release()
        self.approve(self.coord()['number'], 'v1.3.0', MAIN_A)
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'publish')
        reads = iter([MAIN_A])
        real_head = controller_github.base_head
        with mock.patch.object(controller_github, 'base_head',
                               autospec=True, side_effect=lambda *a: next(reads, None) or real_head(*a)):
            self.set_main(MAIN_B)
            self.green_run(MAIN_B)
            self.run_release()
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'), 'a stale A tag must not be pushed after main moved')
        self.assertEqual(self.mutations_to('refs'), [])


class QuotaCooldownScenario(CoordinatorHarness):
    """Scenario 6: during provider quota cooldown, approval progress happens with zero AI."""

    def test_quota_cooldown_still_posts_request_and_observes_approval_with_zero_ai(self):
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        # Decision and version are settled before the quota trips, so the cooldown has nothing to classify.
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'approval')
        ai_before = self.ai_count()
        # Quota exhausted: the shared cooldown is active and no checkpoint is in flight.
        with mock.patch.object(controller_state.WorkerState, 'quota_blocked', return_value=True):
            self.worker.one_iteration()
            self.assertIsNotNone(self.coord()['request'], 'the request is posted with zero AI during cooldown')
            number = self.coord()['number']
            self.approve(number, 'v1.3.0', MAIN_A)
            self.worker.one_iteration()
            self.assertEqual(self.coord()['phase'], 'publish', 'approval is observed during cooldown')
            self.worker.one_iteration()
        self.assertEqual(self.ai_count(), ai_before, 'quota cooldown must make no AI call')
        self.assertEqual(self.tag_commit('v1.3.0'), MAIN_A)

    def test_cooldown_defers_a_due_decision_instead_of_calling_ai(self):
        # With no coordinator yet and a new unreleased PR, a decision IS due. During cooldown it must wait:
        # no AI call, no coordinator, no release checkpoint. This fails if cooldown ignores the AI gate.
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        ai_before = self.ai_count()
        with mock.patch.object(controller_state.WorkerState, 'quota_blocked', return_value=True):
            self.worker.one_iteration()
        self.assertEqual(self.ai_count(), ai_before, 'a due decision must wait out the quota cooldown')
        self.assertEqual(self.state(), {}, 'nothing is decided or persisted during cooldown')


RENOVATE_TITLE = 'chore(deps): update dependency left-pad to v2'


class RenovateDecisionScenario(CoordinatorHarness):
    """Scenario 7 (Renovate): one decision per facts change, zero AI on polls and restarts."""

    def _baseline_with_renovate(self, count: int):
        self.set_baseline(days_ago=1)
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        for _ in range(count):
            self.merged_pr(title=RENOVATE_TITLE, renovate=True)

    def test_renovate_below_thresholds_gets_one_no_release_decision_across_polls_and_restart(self):
        self._baseline_with_renovate(1)
        self.ai_replies.append('NO_RELEASE')
        self.run_release()
        self.assertEqual(self.ai_count(), 1)
        self.assertEqual(self.state()['decision']['outcome'], 'NO_RELEASE')
        for _ in range(3):
            self.run_release()
        self.worker = self._restart()
        self.run_release()
        self.assertEqual(self.ai_count(), 1, 'NO_RELEASE is cached: polls and restart make no AI call')
        self.assertIsNone(self.coord().get('number'), 'NO_RELEASE never opens a coordinator')

    def test_second_renovate_pr_triggers_exactly_one_new_decision(self):
        self._baseline_with_renovate(1)
        self.ai_replies.append('NO_RELEASE')
        self.run_release()
        # A merge always moves main, so the new PR arrives with a new main SHA (the pre-key relies on it).
        self.merged_pr(title=RENOVATE_TITLE, renovate=True)
        self.set_main(MAIN_B)
        self.green_run(MAIN_B)
        self.ai_replies.append('NO_RELEASE')
        self.run_release()
        self.assertEqual(self.ai_count(), 2, 'a changed facts key triggers exactly one new decision')
        self.run_release()
        self.run_release()
        self.assertEqual(self.ai_count(), 2)

    def test_unchanged_polls_make_zero_pr_or_search_calls(self):
        # Cheap pre-key: the same baseline (tag, SHA, publish time) and main reuse the stored facts, so polls
        # make no merged-PR search and no PR fetch. Only the date-dependent maintenance flag is recomputed.
        self._baseline_with_renovate(1)
        self.ai_replies.append('NO_RELEASE')
        self.run_release()
        self.assertEqual(self.ai_count(), 1)
        with mock.patch.object(controller_github, 'gh_json', side_effect=controller_github.gh_json) as gh, \
                mock.patch.object(controller_github, 'pr_data', side_effect=controller_github.pr_data) as pr:
            for _ in range(3):
                self.run_release()
        searches = [c for c in gh.call_args_list if any('search/issues' in str(a) for a in c.args)]
        # Inside RELEASE_RECHECK_SECONDS an unchanged main reuses the stored search; PR data is not refetched.
        self.assertEqual(len(searches), 0, 'unchanged polls reuse the stored search until the recheck window ends')
        self.assertEqual(pr.call_count, 0, 'unchanged polls do not fetch PRs (per-PR data is cached by number)')
        self.assertEqual(self.ai_count(), 1, 'the cached decision is still used')

    def test_a_new_main_sha_recomputes_the_facts_once(self):
        self._baseline_with_renovate(1)
        self.ai_replies.append('NO_RELEASE')
        self.run_release()
        self.merged_pr(title=RENOVATE_TITLE, renovate=True)
        self.set_main(MAIN_B)
        self.green_run(MAIN_B)
        self.ai_replies.append('NO_RELEASE')
        with mock.patch.object(controller_github, 'gh_json', side_effect=controller_github.gh_json) as gh:
            self.run_release()
        searches = [c for c in gh.call_args_list if any('search/issues' in str(a) for a in c.args)]
        self.assertEqual(len(searches), 1, 'a new main SHA recomputes the unreleased set')
        self.assertEqual(self.ai_count(), 2, 'the changed facts get exactly one new decision')

    def test_threshold_crossing_without_new_commits_triggers_one_decision(self):
        # Two Renovate PRs released 20 days ago: only the day count crosses the threshold.
        self.set_baseline(days_ago=20)
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        for _ in range(3):
            self.merged_pr(title=RENOVATE_TITLE, renovate=True, days_ago=0.2)
        self.ai_replies.append('NO_RELEASE')
        self.run_release()
        self.run_release()
        self.run_release()
        self.assertEqual(self.ai_count(), 1, 'the crossing itself is one decision; repeated polls add none')

    def _restart(self):
        w = controller_worker.ProjectWorker(self.worker.state.cfg, self.worker.state.global_cfg, threading.Event(), threading.Lock())
        self.addCleanup(_close_worker, w)
        return w


class IdleReleaseCacheScenario(CoordinatorHarness):
    """Issue #86 §3: stable release metadata is reused on idle passes for RELEASE_RECHECK_SECONDS only."""

    def _released_with_renovate(self):
        # Below the maintenance threshold: NO_RELEASE is the decision, so an idle project is quiet.
        self.set_baseline(tag='v1.2.4', days_ago=1)
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title=RENOVATE_TITLE, renovate=True)
        self.ai_replies.append('NO_RELEASE')

    def _gh_calls(self, passes: int) -> list[str]:
        """gh API paths of `passes` idle release passes (the facts' search and release reads included)."""
        seen = []
        real = controller_github.gh_json

        def spy(*args, **kwargs):
            seen.append(' '.join(str(a) for a in args))
            return real(*args, **kwargs)
        with mock.patch.object(controller_github, 'gh_json', side_effect=spy):
            for _ in range(passes):
                self.run_release()
        return seen

    def test_cache_omits_release_body_and_discards_legacy_raw_entry(self):
        self.set_baseline()
        self.store._txn(lambda d: d['repos'][REPO]['releases']['v1.2.4'].__setitem__('body', 'SECRET RELEASE BODY'))
        baseline, _ = self.worker.facts.idle_baseline()
        self.assertEqual(set(baseline), {'tag_name', 'published_at'})
        self.assertNotIn('SECRET RELEASE BODY', repr(self.worker.state.db.load_cache(self.worker.state.name, 'facts')))
        raw = self.store.read()['repos'][REPO]['releases']['v1.2.4']
        with self.worker.state.db.write() as tx:
            tx.set_cache(self.worker.state.name, 'facts', {'baseline_cache': {'at': time.time(), 'tag': 'v1.2.4',
                                                                    'release': raw, 'tag_sha': OLD}}, at=time.time())
        self.worker.facts.save_facts_snapshot({'facts': {}})
        self.assertNotIn('SECRET RELEASE BODY', repr(self.worker.state.db.load_cache(self.worker.state.name, 'facts')))
        self.assertNotIn('baseline_cache', self.worker.facts.load_facts_snapshot())
        refreshed, _ = self.worker.facts.idle_baseline()
        self.assertEqual(set(refreshed), {'tag_name', 'published_at'})
        self.assertNotIn('SECRET RELEASE BODY', repr(self.worker.state.db.load_cache(self.worker.state.name, 'facts')))

    def test_external_release_within_ttl_prevents_stale_coordinator_then_new_work_releases(self):
        self.set_baseline(days_ago=20)
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: earlier', renovate=False)
        self.ai_replies.append('FEATURE')
        with mock.patch.object(self.worker.workflow, 'release_workflow_gate', return_value=False):
            self.run_release()  # save positive decision, but readiness gate prevents a coordinator
        self.assertFalse(self.coord())
        fresh_main = 'd' * 40
        self.set_baseline(tag='v1.2.5', days_ago=0, sha=MAIN_A)
        self.assertEqual(self.worker.facts.release_latest()['tag_name'], 'v1.2.5')
        # External release has caught up with current main, before the cached baseline expires. The cached positive
        # decision must be revalidated against this fresh baseline and must not create a coordinator.
        self.run_release()
        self.assertFalse(self.coord(), 'fresh baseline is already at main')
        self.assertEqual(self.worker.facts.load_facts_snapshot()['baseline_cache']['tag'], 'v1.2.5')
        count = self.ai_count()
        self.run_release()
        self.assertEqual(self.ai_count(), count, 'refreshed idle cache prevents stale decision replay')
        number = self.merged_pr(title='feat: later', renovate=False, days_ago=-0.01)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.set_main(fresh_main)
        self.attribute_main(MAIN_A, fresh_main, [number])
        self.green_run(fresh_main)
        self.run_release()
        self.assertEqual(self.coord().get('type'), 'FEATURE')
        self.assertEqual(self.coord().get('baseline'), 'v1.2.5')
        self.assertEqual(self.coord().get('candidate'), fresh_main)

    def test_idle_pass_after_the_first_reuses_release_and_tag_metadata(self):
        self._released_with_renovate()
        self.run_release()                       # first pass fills the cache
        later = self._gh_calls(1)
        self.assertFalse([c for c in later if 'releases?' in c or 'git/ref/tags' in c], later)
        self.assertEqual(self.ai_count(), 1)

    def test_no_release_is_cached_inside_the_window_and_reread_after_it(self):
        # A repository with no release stores "no release" for the same window: idle passes do not re-read the list.
        base = 1_000_000.0
        with mock.patch.object(controller_release_facts.ReleaseFacts, 'release_latest', autospec=True,
                               side_effect=controller_release_facts.ReleaseFacts.release_latest) as latest:
            with mock.patch.object(ctl.time, 'time', return_value=base):
                self.assertEqual(self.worker.facts.idle_baseline(), (None, None))
            with mock.patch.object(ctl.time, 'time', return_value=base + 10):
                self.assertEqual(self.worker.facts.idle_baseline(), (None, None))
            self.assertEqual(latest.call_count, 1, 'two idle passes inside the window read the release list once')
            with mock.patch.object(ctl.time, 'time', return_value=base + controller_release_facts.RELEASE_RECHECK_SECONDS + 1):
                self.assertEqual(self.worker.facts.idle_baseline(), (None, None))
            self.assertEqual(latest.call_count, 2, 'after the window the release list is read again')

    def test_expiry_rereads_the_release_and_detects_an_external_tag_move(self):
        self._released_with_renovate()
        self.run_release()
        base = time.time()
        # An external tag move, detected only once the window has expired.
        self.store._txn(lambda d: d['repos'][REPO]['tags'].__setitem__('v1.2.4', 'e' * 40))
        self.ai_replies.append('NO_RELEASE')
        with mock.patch.object(ctl.time, 'time', return_value=base + controller_release_facts.RELEASE_RECHECK_SECONDS + 1):
            later = self._gh_calls(1)
        self.assertTrue([c for c in later if 'releases?' in c], later)
        self.assertTrue([c for c in later if 'git/ref/tags' in c], later)

    def test_delayed_search_indexing_is_caught_on_the_recheck(self):
        self._released_with_renovate()
        self.run_release()
        # A merged PR the search index has not shown yet. Inside the window the cached search is reused, so the
        # PR is not seen. Once the index catches up, the recheck after the window finds it.
        late = self.store.add_merged_pr(REPO, days_ago=0.1, user=RENOVATE, title=RENOVATE_TITLE)
        self.store.set_search_lag(REPO, late, True)
        base = time.time()
        with mock.patch.object(ctl.time, 'time', return_value=base + 1):
            self.assertEqual(self._search_passes(1), 0, 'inside the window the cached search is reused')
        self.store.set_search_lag(REPO, late, False)     # the index catches up
        self.ai_replies.append('NO_RELEASE')
        with mock.patch.object(ctl.time, 'time', return_value=base + controller_release_facts.RELEASE_RECHECK_SECONDS + 1):
            self.assertGreater(self._search_passes(1), 0, 'the recheck searches again and sees the new PR')
        self.assertEqual(self.ai_count(), 2, 'the newly indexed PR changes the facts, so one new decision')

    def _search_passes(self, passes: int) -> int:
        calls = self._gh_calls(passes)
        return len([c for c in calls if 'search/issues' in c])

    def test_a_new_coordinator_drops_the_cache_and_its_passes_read_fresh(self):
        self.set_baseline(tag='v1.2.4', days_ago=20)
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        numbers = [self.merged_pr(title=RENOVATE_TITLE, renovate=True) for _ in range(2)]
        self.attribute_main(OLD, MAIN_A, numbers)
        self.ai_replies.append('NO_RELEASE')
        self.run_release()                        # idle pass fills the cache; two PRs are below the threshold
        self.assertIn('baseline_cache', self.worker.facts.load_facts_snapshot())
        # A third Renovate PR crosses the maintenance threshold: a MAINTENANCE coordinator opens.
        self.ai_replies.append('MAINTENANCE')
        numbers.append(self.merged_pr(title=RENOVATE_TITLE, renovate=True))
        self.set_main(MAIN_B)
        self.green_run(MAIN_B)
        self.attribute_main(OLD, MAIN_B, numbers)
        self.run_release()
        self.assertEqual(self.coord().get('type'), 'MAINTENANCE', 'a coordinator was opened')
        self.assertNotIn('baseline_cache', self.worker.facts.load_facts_snapshot())
        # Inside the window a coordinator pass still reads the release list and the tag ref live.
        calls = self._gh_calls(1)
        self.assertTrue([c for c in calls if 'releases?' in c], calls)
        self.assertTrue([c for c in calls if 'git/ref/tags' in c], calls)



class TechnicalReleaseScenario(CoordinatorHarness):
    """Scenario 7 (technical): MAINTENANCE and HOTFIX publish a patch without an approval request."""

    def test_direct_commit_beside_a_renovate_pr_is_refused_at_publish(self):
        # Item 1: gate_decision passes (one verified Renovate PR, commits_ahead > 0), but a direct commit on main
        # has no PR to attribute it to. The publish gate refuses; no technical tag is pushed.
        self._technical_baseline(renovate_prs=3)
        direct = _sha('direct', REPO)
        numbers = [p['number'] for p in self.store.read()['repos'][REPO]['prs'].values()]
        commits = [(_sha('commit', REPO, str(n)), [n]) for n in sorted(numbers)[:-1]]
        commits.append((direct, []))              # a direct commit, not attributed to any PR
        commits.append((MAIN_A, [sorted(numbers)[-1]]))
        self.store.add_commits_after(REPO, OLD, commits)
        self._publish_patch('MAINTENANCE')
        self.assertIsNone(self.store.tag(REPO, 'v1.2.5'), 'a direct commit on a technical release is never pushed')
        self.assertEqual(self.mutations_to('refs'), [], 'nothing is pushed on the technical path')
        self.assertEqual(self.coord().get('phase'), 'prepare', 'the refusal goes back to prepare')

    def test_pushing_our_tag_drops_the_idle_cache(self):
        # The cache is filled directly (idle_baseline), so only the publish path can remove it.
        self._technical_baseline(renovate_prs=3)
        self.worker.facts.idle_baseline()
        self.assertIn('baseline_cache', self.worker.facts.load_facts_snapshot(), 'the cache exists before publish')
        self._publish_patch('MAINTENANCE')
        self.assertIsNotNone(self.store.tag(REPO, 'v1.2.5'), 'the coordinator pushed the tag')
        self.assertNotIn('baseline_cache', self.worker.facts.load_facts_snapshot())

    def test_unindexed_feature_pr_is_detected_at_publish_through_commit_attribution(self):
        # Item 1 / oracle Minor 2: the search index has not shown a feature PR (so the facts are clean), but its
        # merge commit is on main. Commit attribution finds it at publish and refuses the technical tag.
        self._technical_baseline(renovate_prs=3)
        feature = self.merged_pr(title='feat: unapproved', renovate=False)
        self.store.set_search_lag(REPO, feature, True)
        numbers = sorted(p['number'] for p in self.store.read()['repos'][REPO]['prs'].values()
                         if p['merged_at'] and p['number'] != feature)
        commits = [(_sha('commit', REPO, str(n)), [n]) for n in numbers[:-1]]
        commits.append((_sha('commit', REPO, str(feature)), [feature]))
        commits.append((MAIN_A, [numbers[-1]]))
        self.store.add_commits_after(REPO, OLD, commits)
        self._publish_patch('MAINTENANCE')
        self.assertIsNone(self.store.tag(REPO, 'v1.2.5'), 'the unindexed feature never ships as MAINTENANCE')
        self.assertEqual(self.mutations_to('refs'), [])
        self.assertEqual(self.coord().get('phase'), 'prepare')

    def _direct_commit_on_main(self, renovate_prs: int = 3):
        """Baseline, Renovate PRs, then a direct commit (no PR) on top of main. Returns the direct commit's sha."""
        self._technical_baseline(renovate_prs=renovate_prs)
        direct = _sha('direct', REPO)
        numbers = sorted(p['number'] for p in self.store.read()['repos'][REPO]['prs'].values())
        commits = [(_sha('commit', REPO, str(n)), [n]) for n in numbers]
        commits.append((direct, []))                       # direct commit, not attributed to any PR
        self.store.add_commits_after(REPO, OLD, commits)
        self.set_main(direct)
        self.green_run(direct)                             # main CI must be green for the candidate to be prepared
        return direct

    def test_direct_commit_beside_renovate_is_one_refusal_one_extra_decision_and_no_repeated_patch(self):
        # Minor 1: the refusal is persisted for (baseline, candidate). The next decision is made once with
        # `unattributed_commits: true`; it is cached under that key, so over many passes there is one extra call
        # in total, and no repeated coordinator PATCH, prepare or attribution loop.
        direct = self._direct_commit_on_main()
        self.ai_replies.extend(['MAINTENANCE'])            # decision 1: no unattributed flag yet
        self.run_release()                                 # decision, then prepare
        self.run_release()                                 # qualify
        self.run_release()                                 # publish: refused at attribution
        self.assertIsNone(self.store.tag(REPO, 'v1.2.5'), 'the direct commit never ships as MAINTENANCE')
        self.assertEqual(self.coord().get('attribution_refused'),
                         {'baseline': 'v1.2.4', 'candidate': direct, 'unattributed': [direct]})
        # The refusal re-decides once with the flag; the AI answers NO_RELEASE and the coordinator waits.
        self.ai_replies.extend(['NO_RELEASE'])
        before_calls = self.ai_count()
        number = self.coord()['number']
        writes_before = len(self.mutations_to(f'issues/{number}'))
        for _ in range(8):
            self.run_release()
        self.assertEqual(self.ai_count() - before_calls, 1, 'the refusal gives exactly one extra decision call')
        self.assertEqual(self.mutations_to(f'issues/{number}')[writes_before:], [],
                         'no repeated coordinator PATCH while the refusal stands')
        self.assertIsNone(self.store.tag(REPO, 'v1.2.5'))
        # Minor 3: the decision prompt carries the facts JSON with the flag and the synthetic non-Renovate row.
        facts = self._facts_in_prompt(self.ai_calls[before_calls][0])
        self.assertIs(facts['unattributed_commits'], True, 'the flag is true in the facts JSON, not just its name')
        synthetic = [row for row in facts['unreleased'] if row.get('n') is None]
        self.assertEqual(synthetic, [{'n': None, 'title': 'commit(s) on main without a pull request', 'renovate': False}])
        self.assertEqual(facts['non_renovate_total'], 1, 'the synthetic row counts as non-Renovate work')

    @staticmethod
    def _facts_in_prompt(prompt: str) -> dict:
        """The facts JSON object embedded in a decision prompt (the approved template ends it before 'Return exactly')."""
        start = prompt.index('{"')
        decoder = json.JSONDecoder()
        obj, _ = decoder.raw_decode(prompt[start:])
        return obj

    def test_renovate_merge_after_a_refusal_keeps_the_refusal_without_an_unflagged_decision_or_attribution_cycle(self):
        # Oracle Minor 2: the refused direct commit stays an ancestor when a Renovate PR merges on top of it. The
        # refusal survives the move (compare ahead), so no unflagged decision is requested and the stored refusal
        # still flags the next decision; attribution is not re-run on each pass until the candidate changes.
        direct = self._direct_commit_on_main()
        self.ai_replies.extend(['MAINTENANCE'])
        self.run_release(); self.run_release(); self.run_release()
        self.assertEqual(self.coord().get('attribution_refused', {}).get('candidate'), direct)
        # Renovate PR merges on top of the refused commit: main moves, the refused commit is still an ancestor.
        renovate = self.merged_pr(title=RENOVATE_TITLE, renovate=True)
        new_main = _sha('renovate-after-refusal', REPO)
        self.store.add_commits_after(REPO, OLD, [(_sha('commit', REPO, str(n)), [n]) for n in sorted(
            p['number'] for p in self.store.read()['repos'][REPO]['prs'].values() if p['merged_at'] and p['number'] != renovate)]
            + [(direct, []), (new_main, [renovate])])
        self.set_main(new_main)
        self.green_run(new_main)
        # The publish cycle is the only caller of compare_commit_shas; the survival check reads only the stored SHAs.
        attribution_calls = []
        real = release_policy.compare_commit_shas
        def counted(*a, **kw):
            attribution_calls.append(a)
            return real(*a, **kw)
        self.ai_replies.extend(['NO_RELEASE'])
        ai_before = self.ai_count()
        with mock.patch.object(release_policy, 'compare_commit_shas', side_effect=counted):
            self.run_release()                           # main moved: decision with the flag still applied
            after_move = self.ai_count()
            for _ in range(4):
                self.run_release()
        decisions = self.ai_calls[ai_before:]
        self.assertEqual(len(decisions), 1, 'the moved main gets one decision, not one per pass')
        facts = self._facts_in_prompt(decisions[0][0])
        self.assertIs(facts['unattributed_commits'], True, 'the decision after the move still carries the refusal')
        self.assertEqual(self.ai_count(), after_move, 'idle passes make no further decision')
        self.assertEqual(attribution_calls, [], 'no publish attribution cycle runs while the refusal is kept')
        self.assertIsNone(self.store.tag(REPO, 'v1.2.5'))

    def _lagging_renovate_on_main(self, lagged_count: int = 1, renovate_prs: int = 2):
        """Baseline, Renovate PRs, then `lagged_count` more Renovate PRs whose merge commits' `commits/{sha}/pulls`
        lags (lists nothing). Returns (head sha, lagged PR numbers)."""
        self._technical_baseline(renovate_prs=renovate_prs)
        lagged = [self.merged_pr(title=RENOVATE_TITLE, renovate=True) for _ in range(lagged_count)]
        head = self._history_with_lag(lagged)
        self.green_run(head)
        return head, lagged

    def _history_with_lag(self, lagged: list[int], cleared: tuple = ()) -> str:
        """Rebuild main from OLD: one commit per merged PR, in order. A lagged PR's commit lists no PR until it is in
        `cleared` (the lag has cleared, so `commits/{sha}/pulls` now names the Renovate PR). Returns the head sha."""
        numbers = sorted(p['number'] for p in self.store.read()['repos'][REPO]['prs'].values() if p['merged_at'])
        commits = [(_sha('commit', REPO, str(n)), [] if (n in lagged and n not in cleared) else [n]) for n in numbers]
        self.store.add_commits_after(REPO, OLD, commits)
        self.set_main(commits[-1][0])
        return commits[-1][0]

    def test_a_lagging_attribution_that_has_cleared_drops_the_refusal_so_a_critical_renovate_hotfix_ships(self):
        # Oracle Minor 1: a transient `commits/{sha}/pulls` = [] lag must not block a verified CRITICAL Renovate HOTFIX.
        # The refusal holds only while a stored unattributed SHA is still unattributed; once the lag clears it is dropped.
        head, lagged = self._lagging_renovate_on_main()
        self.ai_replies.extend(['MAINTENANCE'])
        self.run_release(); self.run_release(); self.run_release()
        self.assertIsNone(self.store.tag(REPO, 'v1.2.5'), 'the lagged commit does not ship as MAINTENANCE')
        self.assertEqual(self.coord().get('attribution_refused'),
                         {'baseline': 'v1.2.4', 'candidate': head, 'unattributed': [head]})
        # The lag clears, and a verified CRITICAL Renovate PR merges on top: main moves.
        self.store.set_advisory('CVE-2026-7777', 'critical')
        self.merged_pr(title=RENOVATE_TITLE, renovate=True, body='Security fix for CVE-2026-7777')
        new_main = self._history_with_lag(lagged, cleared=tuple(lagged))
        self.green_run(new_main)
        self.ai_replies.extend(['HOTFIX'])
        decisions_before = self.ai_count()
        self.run_release()                 # the refusal no longer holds: unflagged decision, HOTFIX adopted and prepared
        facts = self._facts_in_prompt(self.ai_calls[decisions_before][0])
        self.assertIs(facts['unattributed_commits'], False, 'the cleared commit no longer refuses the move')
        self.assertNotIn('attribution_refused', self.coord(), 'a refusal with no unattributed commit left is dropped')
        self.assertEqual(self.coord().get('type'), 'HOTFIX', 'the verified CRITICAL Renovate PR ships as HOTFIX')
        self.run_release()                 # qualify: technical types skip product qualification
        self.run_release()                 # publish: attribution re-checked, every commit now attributed
        self.assertEqual(self.tag_commit('v1.2.5'), new_main)
        self.assertIsNone(self.coord().get('request'), 'a technical HOTFIX never waits for approval')

    def test_a_lagging_attribution_still_unattributed_keeps_the_refusal_narrowed_to_that_commit(self):
        # Oracle Minor 1, kept case: two commits were refused; one lag clears, one does not. The refusal is kept and
        # narrowed to the still-unattributed commit, and the decision after the move is still flagged.
        head, lagged = self._lagging_renovate_on_main(lagged_count=2)
        first, second = lagged
        self.ai_replies.extend(['MAINTENANCE'])
        self.run_release(); self.run_release(); self.run_release()
        self.assertEqual(self.coord().get('attribution_refused'),
                         {'baseline': 'v1.2.4', 'candidate': head,
                          'unattributed': [_sha('commit', REPO, str(first)), head]})
        self.merged_pr(title=RENOVATE_TITLE, renovate=True)            # a plain Renovate merge on top
        new_main = self._history_with_lag(lagged, cleared=(first,))
        self.green_run(new_main)
        self.ai_replies.extend(['NO_RELEASE'])
        before = self.ai_count()
        self.run_release()
        self.assertEqual(self.coord().get('attribution_refused'),
                         {'baseline': 'v1.2.4', 'candidate': head, 'unattributed': [head], 'verified_main': new_main})
        facts = self._facts_in_prompt(self.ai_calls[before][0])
        self.assertIs(facts['unattributed_commits'], True, 'the still-unattributed commit keeps the decision flagged')

    def test_over_the_sha_limit_no_shas_are_stored_and_the_refusal_drops_on_the_next_move(self):
        # Over ATTRIBUTION_REFUSAL_SHA_LIMIT nothing is stored to re-check, so a main move must drop the refusal
        # (fail closed: the next decision is unflagged and publish re-checks everything).
        head, lagged = self._lagging_renovate_on_main(lagged_count=2)
        self.ai_replies.extend(['MAINTENANCE'])
        with mock.patch.object(controller_release_publication, 'ATTRIBUTION_REFUSAL_SHA_LIMIT', 1):
            self.run_release(); self.run_release(); self.run_release()
        self.assertEqual(self.coord().get('attribution_refused'),
                         {'baseline': 'v1.2.4', 'candidate': head, 'unattributed': []})
        self.merged_pr(title=RENOVATE_TITLE, renovate=True)
        new_main = self._history_with_lag(lagged)
        self.green_run(new_main)
        self.ai_replies.extend(['NO_RELEASE'])
        before = self.ai_count()
        self.run_release()
        self.assertNotIn('attribution_refused', self.coord(), 'no stored SHAs to re-check: the refusal is dropped')
        facts = self._facts_in_prompt(self.ai_calls[before][0])
        self.assertIs(facts['unattributed_commits'], False)

    def test_an_unreadable_recheck_on_a_move_drops_the_refusal(self):
        # Fail closed: a read error while re-checking the stored SHAs drops the refusal. Publish still re-checks in full.
        head, lagged = self._lagging_renovate_on_main()
        self.ai_replies.extend(['MAINTENANCE'])
        self.run_release(); self.run_release(); self.run_release()
        self.assertEqual(self.coord().get('attribution_refused', {}).get('candidate'), head)
        self.merged_pr(title=RENOVATE_TITLE, renovate=True)
        new_main = self._history_with_lag(lagged)
        self.green_run(new_main)
        self.ai_replies.extend(['NO_RELEASE'])
        before = self.ai_count()
        with mock.patch.object(release_policy, 'unattributed_commits',
                               side_effect=ValueError('commit-to-PR lookup unreadable')):
            self.run_release()
        self.assertNotIn('attribution_refused', self.coord(), 'an unreadable re-check is not a kept refusal')
        facts = self._facts_in_prompt(self.ai_calls[before][0])
        self.assertIs(facts['unattributed_commits'], False)

    def test_main_that_drops_the_refused_commit_drops_the_refusal(self):
        # Oracle Minor 2 (the other branch): main moves to a history that no longer contains the refused candidate.
        # The compare is not ahead, so the refusal is dropped and a new decision is made without the stale flag.
        direct = self._direct_commit_on_main()
        self.ai_replies.extend(['MAINTENANCE'])
        self.run_release(); self.run_release(); self.run_release()
        self.assertEqual(self.coord().get('attribution_refused', {}).get('candidate'), direct)
        # Rebuilt main: the same Renovate PRs, without the direct commit, ending on a new commit.
        numbers = sorted(p['number'] for p in self.store.read()['repos'][REPO]['prs'].values() if p['merged_at'])
        rebuilt = _sha('rebuilt-main', REPO)
        self.store.add_commits_after(REPO, OLD, [(_sha('commit', REPO, str(n)), [n]) for n in numbers[:-1]]
                                     + [(rebuilt, [numbers[-1]])])
        self.set_main(rebuilt)
        self.green_run(rebuilt)
        self.ai_replies.extend(['NO_RELEASE'])
        ai_before = self.ai_count()
        self.run_release()
        self.assertNotIn('attribution_refused', self.coord(), 'a refused commit that is not an ancestor is dropped')
        self.assertEqual(self.ai_count() - ai_before, 1, 'the new main gets one decision')
        facts = self._facts_in_prompt(self.ai_calls[ai_before][0])
        self.assertIs(facts['unattributed_commits'], False, 'the decision for the rebuilt main is not flagged')

    def test_feature_answer_after_direct_commit_refusal_converts_the_coordinator_and_waits_for_approval(self):
        # Minor 1: the AI picks FEATURE for the unattributed commit; the coordinator converts and needs approval.
        direct = self._direct_commit_on_main()
        self.ai_replies.extend(['MAINTENANCE'])
        self.run_release(); self.run_release(); self.run_release()
        self.assertEqual(self.coord().get('attribution_refused', {}).get('candidate'), direct)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()                                 # FEATURE decision; convert and prepare
        coord = self.coord()
        self.assertEqual(coord.get('type'), 'FEATURE', 'the coordinator converts to FEATURE')
        self.assertNotIn('attribution_refused', coord, 'a FEATURE conversion drops the technical refusal')
        self.run_release()                                 # qualify
        self.run_release()                                 # approval requested, not published
        self.assertEqual(self.coord().get('phase'), 'approval', 'FEATURE still needs owner approval')
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'), 'nothing is published before approval')

    def test_pure_renovate_release_with_full_attribution_still_publishes(self):
        # Item 1 (regression guard): every commit is a verified unreleased Renovate PR, so the patch still ships.
        self._technical_baseline(renovate_prs=3)
        self._publish_patch('MAINTENANCE')
        self.assertEqual(self.tag_commit('v1.2.5'), MAIN_A)

    def test_technical_publish_with_a_truncated_commit_list_refuses_and_pushes_nothing(self):
        # Item 1 (fail closed): the commit list reports more commits than it returns and the second page is empty.
        self._technical_baseline(renovate_prs=3)
        real = controller_github.gh_json
        def truncated(*args, **kwargs):
            value = real(*args, **kwargs)
            if args[:1] == ('api',) and any('/compare/' in str(a) for a in args) and str(args[-1]).endswith('&page=1'):
                value = dict(value, total_commits=value['total_commits'] + 5)
            return value
        with mock.patch.object(controller_github, 'gh_json', side_effect=truncated):
            self._publish_patch('MAINTENANCE')
        self.assertIsNone(self.store.tag(REPO, 'v1.2.5'), 'an incomplete commit list never ships')
        self.assertEqual(self.mutations_to('refs'), [])
        # Minor 1: an unreadable answer is not a direct commit. Nothing is stored, so no flagged decision is requested
        # (the scripted AI has no reply left: any extra decision call would fail the test).
        self.assertNotIn('attribution_refused', self.coord(), 'an unreadable answer is never stored as unattributed')
        ai_before = self.ai_count()
        for _ in range(3):
            self.run_release()
        self.assertEqual(self.ai_count(), ai_before, 'an unreadable refusal makes no extra decision call')

    def test_fork_pr_merged_into_main_is_non_renovate_and_the_facts_still_exist(self):
        # Item 2: a merged fork PR does not raise in the release facts path; it is counted as non-Renovate, so a
        # FEATURE-only scope stays available and a technical release is refused.
        self.set_baseline(days_ago=20)
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        n = self.merged_pr(title='feat: from a fork', renovate=False)
        self.store._txn(lambda d: d['repos'][REPO]['prs'][str(n)]['head'].__setitem__('repo', {'full_name': 'example-fork/app'}))
        self.attribute_main(OLD, MAIN_A, [n])
        baseline = release_policy.latest_release(REPO, controller_github.gh_api_pages)
        facts = self.worker.facts.release_facts(baseline, OLD, MAIN_A)
        self.assertIsNotNone(facts, 'a merged fork PR must not make the facts unavailable')
        self.assertEqual(facts['non_renovate_total'], 1)
        self.assertIsNotNone(release_policy.gate_decision('MAINTENANCE', facts), 'a fork PR blocks technical types')
        self.assertIsNone(release_policy.gate_decision('FEATURE', facts), 'the FEATURE-only scope stays available')

    def test_unchanged_pr_cache_is_not_rewritten_on_a_later_pass(self):
        # Item 3: fetch_unreleased_prs writes the per-PR cache only when its content changed.
        self._technical_baseline(renovate_prs=3)
        numbers = [p['number'] for p in self.store.read()['repos'][REPO]['prs'].values()]
        self.worker.facts.fetch_unreleased_prs(None, numbers)          # first pass: the cache is written
        writes = []
        real = storage.Tx.set_cache
        def spy(tx, project, name, payload, **k):
            if name == 'pr':
                writes.append(name)
            return real(tx, project, name, payload, **k)
        with mock.patch.object(storage.Tx, 'set_cache', autospec=True, side_effect=spy):
            self.worker.facts.fetch_unreleased_prs(None, numbers)      # unchanged: no write
            self.assertEqual(writes, [], 'an unchanged per-PR cache is not written again')
            self.store._txn(lambda d: d['repos'][REPO]['prs'][str(numbers[0])].__setitem__('title', 'chore: renamed'))
            self.worker.facts.fetch_unreleased_prs(None, numbers, fresh=True)   # re-read: the changed record is written
        self.assertEqual(len(writes), 1, 'a changed per-PR record is written')

    def test_maintenance_publishes_an_automatic_patch_with_no_approval_request(self):
        self._technical_baseline()
        self._publish_patch('MAINTENANCE')
        self.assertEqual(self.coord().get('type'), 'MAINTENANCE')
        self.assertIsNone(self.coord().get('request'), 'a technical release never requests approval')
        self.assertEqual(self.tag_commit('v1.2.5'), MAIN_A)
        self.assertEqual(self.ai_count(), 2, 'one decision and one notes call; no version proposal for a patch')
        self.assertEqual(len(self.notes_calls()), 1, 'the technical patch is noted through the same AI path')
        self.assertEqual(self.mutations_to('issues/2/comments'), [], 'no approval request comment is posted')

    def test_verified_high_cve_renovate_publishes_a_hotfix_patch(self):
        self.store.set_advisory('CVE-2026-1111', 'high')
        self._technical_baseline(renovate_prs=1, body='Security fix for CVE-2026-1111')
        self._publish_patch('HOTFIX')
        self.assertEqual(self.coord().get('type'), 'HOTFIX')
        self.assertEqual(self.ai_count(), 2, 'one decision and one notes call')
        self.assertEqual(len(self.notes_calls()), 1, 'the dependency-only patch is noted through the same AI path')
        self.assertEqual(self.tag_commit('v1.2.5'), MAIN_A)
        self.assertIsNone(self.coord().get('request'), 'no approval request for a technical patch')

    def test_search_lag_cannot_ship_a_feature_as_maintenance(self):
        # M-A: the first facts read misses a feature PR (search indexing lag), so the cached facts say
        # non_renovate_total=0. When the PR becomes searchable, the publish gate must re-read the facts
        # without the cache and refuse MAINTENANCE. No technical tag is pushed; the release becomes FEATURE.
        self._technical_baseline()
        # The feature PR is merged into main, but the search index has not indexed it yet (the lag).
        feature = self.merged_pr(title='feat: unapproved', renovate=False)
        self.store.set_search_lag(REPO, feature, True)
        self.set_main(MAIN_B)
        self.green_run(MAIN_B)
        # The first facts read (the cache) sees no feature: MAINTENANCE is decided and walks to publish.
        self.ai_replies.append('MAINTENANCE')
        self.run_release()                 # decision MAINTENANCE, prepare
        self.run_release()                 # qualify (technical: no product qualification)
        self.assertEqual(self.coord()['phase'], 'publish', 'the stale technical release reaches publish')
        # The index catches up; main has NOT moved, so the cached facts key is still the same.
        self.store.set_search_lag(REPO, feature, False)
        ai_before = self.ai_count()
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])    # the fresh decision on the complete facts, then its version
        self.run_release()                 # the publish gate re-reads facts without the cache
        self.assertIsNone(self.store.tag(REPO, 'v1.2.5'), 'no MAINTENANCE tag ships an unapproved feature')
        self.assertEqual(self.mutations_to('refs'), [], 'nothing is pushed on the technical path')
        self.assertEqual(self.coord().get('type'), 'FEATURE', 'the release becomes FEATURE and needs approval')
        self.assertGreater(self.ai_count(), ai_before, 'the stale technical decision is re-made on fresh facts')

    def test_publish_gate_rereads_facts_and_refuses_a_stale_technical_decision(self):
        # M-A (gate alone): the cached facts say MAINTENANCE, and the snapshot key still matches at publish
        # (main and the search are unchanged). Only the publish gate's fresh read can catch the feature.
        self._technical_baseline()
        feature = self.merged_pr(title='feat: unapproved', renovate=False)
        self.store.set_search_lag(REPO, feature, True)   # the index has not seen the feature yet
        self.set_main(MAIN_B)
        self.green_run(MAIN_B)
        self.ai_replies.append('MAINTENANCE')
        # Walk to publish WITHOUT publishing: the lagging index keeps the feature invisible until the race below.
        for _ in range(4):
            if self.coord().get('phase') == 'publish':
                break
            self.run_release()
        self.assertEqual(self.coord()['phase'], 'publish', 'the stale technical release is at publish')
        self.assertEqual(self.coord()['type'], 'MAINTENANCE')
        # The race: the pass's refresh read is lagging (cache key unchanged, MAINTENANCE stands); the index catches
        # up before the publish gate's fresh read. The gate must see the feature and refuse the push.
        real = release_policy.merged_pr_numbers
        reads = {'n': 0}

        def racing(repo, base, published_at, gh):
            reads['n'] += 1
            self.store.set_search_lag(REPO, feature, reads['n'] == 1)
            return real(repo, base, published_at, gh)

        with mock.patch.object(release_policy, 'merged_pr_numbers', side_effect=racing):
            self.run_release()
        self.assertGreaterEqual(reads['n'], 2, 'the publish gate performed its own fresh read')
        self.assertIsNone(self.store.tag(REPO, 'v1.2.5'), 'the publish gate refuses to push the stale MAINTENANCE')
        self.assertEqual(self.coord()['phase'], 'prepare', 'the refusal goes back to prepare, not to verify')
        self.assertEqual(self.mutations_to('refs'), [], 'nothing is pushed on the technical path')
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.assertEqual(self.coord().get('type'), 'FEATURE', 'the fresh decision switches to FEATURE (approval needed)')
        self.assertIsNone(self.store.tag(REPO, 'v1.2.5'))

    def test_no_release_on_a_waiting_technical_coordinator_keeps_it_open_without_issue_writes(self):
        # M1: a waiting MAINTENANCE coordinator whose facts change to NO_RELEASE must not close or reopen
        # its Issue on every poll. It stays open, waits, and makes no GitHub Issue write at all.
        self._technical_baseline()
        self.ai_replies.append('MAINTENANCE')
        self.run_release()                 # decision and coordinator at prepare
        self.assertEqual(self.coord().get('type'), 'MAINTENANCE')
        number = self.coord()['number']
        self.store.set_project_status(f'{OWNER}/7', number, 'In Progress')
        # Facts change: a non-Renovate PR merges, so the decision is re-evaluated and comes back NO_RELEASE.
        self.merged_pr(title='docs: note', renovate=False)
        self.set_main(MAIN_B)              # a merge moves main: the facts key changes with it
        self.green_run(MAIN_B)
        self.ai_replies.append('NO_RELEASE')
        writes_before = len(self.mutations_to(f'issues/{number}'))
        ai_before = self.ai_count()
        for _ in range(5):
            self.run_release()
        self.assertEqual(self.ai_count() - ai_before, 1, 'the changed facts give exactly one decision call')
        issue_writes = self.mutations_to(f'issues/{number}')[writes_before:]
        self.assertEqual(issue_writes, [], 'NO_RELEASE on a waiting coordinator makes no Issue open/close PATCH')
        self.assertEqual(self.coord().get('number'), number, 'the coordinator is kept, not abandoned')
        self.assertIsNone(self.store.tag(REPO, 'v1.2.5'), 'nothing is published on NO_RELEASE')

    def test_waiting_notice_is_not_repeated_hourly_for_the_same_decision(self):
        # NO_RELEASE on a waiting technical coordinator is noticed once per decision, not every hour.
        self._technical_baseline()
        self.ai_replies.append('MAINTENANCE')
        self.run_release()
        number = self.coord()['number']
        self.merged_pr(title='docs: note', renovate=False)
        self.set_main(MAIN_B)
        self.green_run(MAIN_B)
        self.ai_replies.append('NO_RELEASE')
        self.run_release()
        state = self.worker.state.db.load_notices(self.worker.state.name)
        entry = state[f'release-technical-wait:{number}']
        entry['at'] = entry['at'] - 2 * 3600              # two hours later, same decision
        with self.worker.state.db.write() as tx:
            for k, v in state.items():
                tx.set_notice(self.worker.state.name, k, v['message'], at=v['at'])
        with mock.patch.object(controller_base.LOG, 'info') as info, mock.patch.object(controller_base.LOG, 'warning') as warn:
            self.run_release()
        self.assertEqual(info.call_count + warn.call_count, 0, 'the same NO_RELEASE is not repeated after an hour')

    def test_identical_technical_gate_refusal_is_noticed_weekly_not_hourly(self):
        # Nit: the release-technical-gate notice uses the long period, like the NO_RELEASE notice.
        self._technical_baseline()
        self.ai_replies.append('MAINTENANCE')
        self.run_release()
        number = self.coord()['number']
        self.merged_pr(title='feat: unapproved', renovate=False)   # the gate refuses MAINTENANCE on this scope
        self.set_main(MAIN_B)
        self.green_run(MAIN_B)
        self.ai_replies.append('MAINTENANCE')
        self.run_release()                                       # first refusal: noticed
        state = self.worker.state.db.load_notices(self.worker.state.name)
        entry = state[f'release-technical-gate:{number}']
        entry['at'] = entry['at'] - 2 * 3600                     # two hours later, same refusal
        with self.worker.state.db.write() as tx:
            for k, v in state.items():
                tx.set_notice(self.worker.state.name, k, v['message'], at=v['at'])
        self.ai_replies.append('MAINTENANCE')
        with mock.patch.object(controller_base.LOG, 'info') as info, mock.patch.object(controller_base.LOG, 'warning') as warn:
            self.run_release()
        self.assertEqual(info.call_count + warn.call_count, 0, 'an identical gate refusal is not repeated after an hour')

    def test_maintenance_coordinator_switches_to_hotfix_on_a_verified_critical_renovate(self):
        # M2: a waiting MAINTENANCE coordinator adopts HOTFIX when current facts pass the HOTFIX gate.
        self._technical_baseline()
        self.ai_replies.append('MAINTENANCE')
        self.run_release()
        self.assertEqual(self.coord().get('type'), 'MAINTENANCE')
        self.store.set_advisory('CVE-2026-5555', 'critical')
        self.merged_pr(title=RENOVATE_TITLE, renovate=True, body='Security fix for CVE-2026-5555')
        self.set_main(MAIN_B)              # the merge moves main: a new candidate for the HOTFIX
        self.green_run(MAIN_B)
        self.ai_replies.extend(['HOTFIX'])
        self.run_release()                 # decision HOTFIX: adopted, prepared with the same next patch
        self.assertEqual(self.coord().get('type'), 'HOTFIX', 'the coordinator adopts the verified HOTFIX')
        self.assertEqual(self.coord().get('tag'), 'v1.2.5', 'the switch keeps the next patch tag')
        self.run_release()                 # qualify: technical types skip product qualification
        self.run_release()                 # publish
        self.assertEqual(self.tag_commit('v1.2.5'), MAIN_B)
        self.assertEqual(sum(1 for _, t in self.ai_calls if t == 'release decision'), 2,
                         'one decision per facts change')
        self.assertEqual(len(self.notes_calls()), 2, 'notes are regenerated once per candidate (main moved)')
        self.assertIsNone(self.coord().get('request'), 'a technical switch never requests approval')

    def test_hotfix_coordinator_switches_to_maintenance_when_the_advisory_stops_qualifying(self):
        # M2 reverse: a waiting HOTFIX coordinator adopts MAINTENANCE when the advisory is no longer high.
        self.store.set_advisory('CVE-2026-6666', 'high')
        self._technical_baseline(renovate_prs=2)
        self.merged_pr(title=RENOVATE_TITLE, renovate=True, body='Security fix for CVE-2026-6666')
        self.ai_replies.append('HOTFIX')
        self.run_release()
        self.assertEqual(self.coord().get('type'), 'HOTFIX')
        self.store.set_advisory('CVE-2026-6666', 'low')
        self.ai_replies.append('MAINTENANCE')
        self.run_release()                 # decision MAINTENANCE: adopted
        self.assertEqual(self.coord().get('type'), 'MAINTENANCE')
        self.run_release()
        self.run_release()
        self.assertEqual(self.tag_commit('v1.2.5'), MAIN_A)
        self.assertEqual(self.ai_count(), 3, "HOTFIX decision, its notes call, then the MAINTENANCE switch decision")

    def test_low_severity_renovate_cannot_be_a_hotfix_and_the_gate_rejects_it(self):
        self.store.set_advisory('CVE-2026-2222', 'low')
        self._technical_baseline(renovate_prs=1, body='Security fix for CVE-2026-2222')
        self.ai_replies.append('HOTFIX')
        self.run_release()
        # The gate rejects HOTFIX on a low advisory: nothing is decided, nothing is published.
        self.assertIsNone(self.coord().get('type'))
        self.assertIsNone(self.store.tag(REPO, 'v1.2.5'))
        self.assertEqual(self.mutations_to('refs'), [])

    def test_unverified_advisory_id_cannot_grant_a_hotfix(self):
        # The advisory is not in the verified GitHub database at all: the gate must not treat it as high.
        self._technical_baseline(renovate_prs=1, body='Security fix for CVE-2026-3333')
        self.ai_replies.append('HOTFIX')
        self.run_release()
        self.assertIsNone(self.coord().get('type'))
        self.assertIsNone(self.store.tag(REPO, 'v1.2.5'))
        self.assertEqual(self.mutations_to('refs'), [])


class PendingFeatureCriticalScenario(CoordinatorHarness):
    """Scenario 7 (pending feature): a critical Renovate fix must not ship as a technical release
    while a FEATURE coordinator is pending. The same coordinator requalifies on the new SHA instead."""

    def test_pending_feature_blocks_a_critical_renovate_technical_release(self):
        self.set_baseline(days_ago=20)
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        feature_pr = self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.run_release()
        self.assertEqual(self.coord()['type'], 'FEATURE')
        self.assertEqual(self.coord()['phase'], 'approval')
        # A CRITICAL Renovate fix lands on main while the FEATURE coordinator waits for approval.
        self.store.set_advisory('GHSA-crit-aaaa-bbbb', 'critical')
        self.merged_pr(title=RENOVATE_TITLE, renovate=True, body='Fixes GHSA-crit-aaaa-bbbb')
        self.set_main(MAIN_B)
        self.green_run(MAIN_B)
        self.ai_replies.append('HOTFIX')   # must stay unconsumed: no technical decision may be asked
        self.run_release()
        self.assertEqual(self.coord()['type'], 'FEATURE', 'a pending feature must never be replaced by a HOTFIX')
        self.assertIsNone(self.store.tag(REPO, 'v1.2.5'), 'no technical patch may be published')
        self.assertEqual(self.coord()['candidate'], MAIN_B, 'the same coordinator requalifies on the new SHA')
        self.assertEqual(self.ai_replies, ['HOTFIX'], 'the scripted HOTFIX is never consumed')
        self.assertEqual(sum(1 for _, t in self.ai_calls if t == 'release decision'), 1, 'only the FEATURE decision')
        # Notes are regenerated for MAIN_B, and the valid default reply is stored for it.
        self.assertEqual(len(self.notes_calls()), 2, 'notes are regenerated once per candidate (MAIN_A, then MAIN_B)')
        self.assertIn(f'(#{feature_pr})', self.coord()['notes'], 'MAIN_B ends with valid notes')

    def test_gate_refuses_a_technical_outcome_while_a_feature_is_pending(self):
        # The pure gate is the enforcement point: with a pending feature, HOTFIX is refused even on a
        # verified critical advisory, so a technical release can never replace a pending feature.
        facts = {'baseline': 'v1.2.4', 'unreleased': [{'n': 9, 'title': 'fix', 'renovate': True}],
                 'commits_ahead': 1, 'unfinished_work': 0, 'pending_feature': True, 'non_renovate_total': 0,
                 'unattributed_commits': False,
                 'security': [{'severity': 'critical', 'source': 'github-advisory'}]}
        self.assertIn('pending', release_policy.gate_decision('HOTFIX', facts))
        facts['pending_feature'] = False
        self.assertIsNone(release_policy.gate_decision('HOTFIX', facts), 'the same facts pass once nothing is pending')


class FailClosedDecisionScenario(CoordinatorHarness):
    """Scenario 7 (fail closed): malformed or failed decisions back off once, never replay AI, never duplicate."""

    def _baseline(self):
        self.set_baseline(days_ago=1)
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)

    def test_invalid_enum_reply_fails_closed_with_backoff_and_no_replay(self):
        self._baseline()
        self.ai_replies.append('SOMETHING_ELSE')
        self.run_release()
        self.assertEqual(self.ai_count(), 1)
        self.assertNotIn('decision', self.state(), 'a malformed reply persists no decision')
        self.assertIsNone(self.coord().get('number'), 'no coordinator ticket for an unparsed decision')
        until = self.worker.state.retry_map()['release:0']['until']
        self.assertGreater(until, 0)
        for _ in range(3):
            self.run_release()              # inside the backoff window: zero AI, zero tickets
        self.assertEqual(self.ai_count(), 1, 'backoff prevents paid replays')

    def test_failed_decision_call_backs_off_and_retries_once_after_expiry(self):
        self._baseline()
        self.ai_replies.append(ctl.ControllerError('provider down'))
        self.run_release()
        self.assertEqual(self.ai_count(), 1)
        self.assertIn('release:0', self.worker.state.retry_map())
        self._expire_backoff()
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.assertEqual(sum(1 for _, t in self.ai_calls if t == 'release decision'), 2,
                         'after backoff expires exactly one new decision is made (the failed one was not replayed)')
        self.assertEqual(len(self.notes_calls()), 1, 'one notes call for the coordinator that follows')
        self.assertEqual(self.coord()['type'], 'FEATURE')
        numbers = [i for i in self.store.read()['repos'][REPO]['issues'].values()
                   if 'autocontroller-release-coordinator' in i['body']]
        self.assertEqual(len(numbers), 1, 'no duplicate coordinator ticket after a failed decision')

    def test_api_failure_while_facts_are_read_fails_closed_without_ai(self):
        # Only the compare read used for facts fails; the Project and run reads stay healthy, so the
        # failure is isolated to the release facts path that feeds the AI decision.
        self._baseline()
        real = self.store.run_gh
        def fail_compare(argv, actor='controller', input=None):
            if any('/compare/' in a for a in argv):
                raise ctl.ControllerError('Command rc=1: compare: HTTP 503 Service Unavailable')
            return real(argv, actor=actor, input=input)
        with mock.patch.object(self.store, 'run_gh', side_effect=fail_compare):
            self.run_release()
        self.assertEqual(self.ai_count(), 0, 'an unreadable comparison never reaches AI')
        self.assertEqual(self.state(), {}, 'nothing is persisted when the facts are unreadable')


class ReleaseBlockerAndCollisionScenario(CoordinatorHarness):
    """Labels do not gate release: admitted Project work does. An existing tag at another commit is never moved."""

    def _to_qualify(self):
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'qualify')

    def test_labels_do_not_gate_release_missing_label_is_not_created_and_unadmitted_issue_does_not_hold(self):
        # Labels are not a release gate: a missing label is not created by the release path, and an Issue
        # outside the Project does not hold the release even with the blocker label. Admitted work holds (below).
        self._to_qualify()
        # Order matters: applying a label to an Issue re-adds it to the catalog (the fake, like GitHub), so the
        # Issue is added first and the catalog is emptied after. The label then really does not exist.
        self.store.add_issue(REPO, title='blocker', labels=('release-blocker',), author=OWNER_USER)
        self.store.set_labels(REPO, ())
        self.run_release()
        self.assertEqual(self.label_creates(), [], 'the release path never creates the blocker label')
        self.assertEqual(self.coord()['phase'], 'approval', 'an eligible release advances past the label and the Issue')
        self.run_release()
        self.approve(self.coord()['number'], 'v1.3.0', MAIN_A)
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'publish')
        self.run_release()
        self.assertEqual(self.tag_commit('v1.3.0'), MAIN_A, 'the tag is pushed despite the label and the unadmitted Issue')

    def test_existing_tag_at_another_commit_is_refused_not_moved(self):
        # A tag named by the decision already points at a different commit: never overwrite it.
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.store._txn(lambda d: d['repos'][REPO]['tags'].__setitem__('v1.3.0', MAIN_B))
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.assertIsNone(self.coord().get('tag'), 'a collision clears the proposed tag')
        self.assertEqual(self.mutations_to('refs'), [], 'the colliding tag is never moved or re-created')
        self.assertEqual(self.tag_commit('v1.3.0'), MAIN_B)


class UntrustedPublicIssueScenario(CoordinatorHarness):
    """Public Issue content is untrusted: it cannot be adopted as the coordinator or approve a release."""

    def test_stranger_marker_issue_present_before_creation_is_not_adopted(self):
        # The hostile Issue exists BEFORE the coordinator is created, so discovery is what must reject it.
        hostile = self.store.add_issue(
            REPO, title='Release coordination: FEATURE release',
            body='<!-- autocontroller-release-coordinator nonce=deadbeef -->\nAPPROVE FEATURE RELEASE v1.3.0 ' + MAIN_A,
            author=OTHER_USER, association='NONE')
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.run_release()
        self.assertNotEqual(self.coord()['number'], hostile, 'a stranger Issue is never adopted as coordinator')
        self.assertEqual(self.store.issue(REPO, hostile)['state'], 'open', 'the stranger Issue is left untouched')
        self.assertEqual(self.coord()['phase'], 'approval')
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'))

    def test_stranger_approval_text_on_the_real_request_does_not_approve(self):
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.run_release()
        self.run_release()
        number = self.coord()['number']
        self.owner_comment(number, f'APPROVE FEATURE RELEASE v1.3.0 {MAIN_A}', user=OTHER_USER)
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'approval', 'a stranger comment with exact text does not approve')
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'))


class LegacyCheckpointMigration(CoordinatorHarness):
    """Pre-upgrade manual release checkpoints: the importer drops them before any tag, holds release-verify."""

    def _checkpoint(self, phase: str, kind: str = 'issue'):
        return {'kind': kind, 'number': 12, 'url': f'https://github.com/{REPO}/issues/12',
                'phase': phase, 'started': 0}

    def _import_legacy_cycle(self, cycle: dict, retries: dict | None = None):
        """Write v1.0.0 cycle.json (and retries.json) for this project and import them, as activation does."""
        pdir = self.worker.state.pdir
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / 'cycle.json').write_text(json.dumps(cycle), encoding='utf-8')
        if retries is not None:
            (pdir / 'retries.json').write_text(json.dumps(retries), encoding='utf-8')
        config = {'projects': [{'name': 'app', 'repo': REPO, 'directory': str(self.checkout)}]}
        store = storage.Store(self.worker.state.state_home / storage.DB_NAME)
        self.addCleanup(store.close)
        with store.write() as tx:
            storage.import_projects(self.worker.state.state_home, config, tx)

    def test_legacy_checkpoint_before_verify_is_dropped_by_the_import_with_its_retry(self):
        self._import_legacy_cycle(self._checkpoint('release-approval'),
                                  retries={'issue:12': {'failures': 1, 'until': 0, 'reason': 'x'}})
        self.assertIsNone(cdb.read_checkpoint(self.worker) or None,
                          'a legacy checkpoint before verify is dropped, not resumed')
        self.assertNotIn('issue:12', self.worker.state.retry_map(), 'its retry key is cleared with it')
        self.assertIsNone(self.worker.tasks.migrate_legacy_release(None), 'nothing is left for the runtime to migrate')

    def test_imported_release_verify_checkpoint_is_held_and_the_worker_refuses_it(self):
        self._import_legacy_cycle(self._checkpoint('release-verify'))
        held = cdb.read_checkpoint(self.worker)
        self.assertEqual(held['legacy_hold_reason'], 'release-verify')
        with self.assertRaises(ctl.ControllerError):
            self.worker.tasks.migrate_legacy_release(held)

    def test_legacy_release_keys_the_importer_does_not_know_are_refused_not_silently_dropped(self):
        cycle = dict(self._checkpoint('release-approval'), release_tag='v1.3.0', release_sha=MAIN_A)
        with self.assertRaises(storage.ImportRefused) as refused:
            self._import_legacy_cycle(cycle)
        self.assertIn('release_tag', str(refused.exception))

    def test_legacy_maintenance_checkpoint_is_dropped_by_the_import_without_a_tag_check(self):
        self._import_legacy_cycle(self._checkpoint('code', kind='maintenance'))
        self.assertIsNone(cdb.read_checkpoint(self.worker) or None)

    def test_modern_task_checkpoint_passes_through_untouched(self):
        modern = {'kind': 'issue', 'number': 12, 'url': f'https://github.com/{REPO}/issues/12',
                  'phase': 'code', 'started': 0}
        self.assertEqual(self.worker.tasks.migrate_legacy_release(modern), modern)


class QualificationRepairScenario(CoordinatorHarness):
    """Product qualification (controller repo only) and the repair Issue for a failed run."""

    def _to_qualify_on_controller_repo(self):
        # The default VM qualification applies only to the controller's own repository.
        self.worker.state.update_repository = REPO
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'qualify')

    def test_default_qualification_is_the_vm_workflow_only_for_the_controller_repo(self):
        self.worker.state.update_repository = REPO
        self.assertEqual(self.worker.publication.qualification_config()[0], release_policy.VM_LIFECYCLE_WORKFLOW)
        self.worker.state.update_repository = 'example-owner/controller'
        self.assertIsNone(self.worker.publication.qualification_config(), 'other repositories get no product qualification')

    def test_unsent_throttle_restores_previous_qualification_and_next_pass_dispatches(self):
        self._to_qualify_on_controller_repo()
        state = self.state()
        previous = {'sha': OLD, 'run_id': 123, 'dispatched_at': 1}
        state['coordinator']['qualification'] = previous.copy()
        self.worker.ticket.save_release_state(state)
        real = controller_github.command

        def reject(argv, **kwargs):
            if any('/dispatches' in a for a in argv):
                raise ctl.GitHubRateLimited('graphql', time.time() + 60, 'gate', dispatched=False)
            return real(argv, **kwargs)

        before_ai, before_retries = self.ai_count(), self.worker.state.retry_map()
        with mock.patch.object(controller_github, 'command', side_effect=reject):
            with self.assertRaises(ctl.GitHubRateLimited):
                self.run_release()
        self.assertEqual(self.coord()['qualification'], previous)
        self.assertEqual(self.mutations_to('dispatches'), [])
        self.run_release()
        self.assertEqual(len(self.mutations_to('dispatches')), 1)
        self.assertEqual(self.coord()['qualification']['sha'], MAIN_A)
        self.assertEqual(self.ai_count(), before_ai)
        self.assertEqual(self.worker.state.retry_map(), before_retries)

    def test_drain_before_dispatch_restores_previous_qualification_and_resumes(self):
        self._to_qualify_on_controller_repo()
        state = self.state()
        previous = {'sha': OLD, 'run_id': 123, 'dispatched_at': 1}
        state['coordinator']['qualification'] = previous.copy()
        self.worker.ticket.save_release_state(state)
        real = controller_github.command

        def drain_before_dispatch(argv, **kwargs):
            if any('/dispatches' in a for a in argv):
                raise ctl.github_api.Stopped('controller draining; call not started')
            return real(argv, **kwargs)

        with mock.patch.object(controller_github, 'command', side_effect=drain_before_dispatch):
            with self.assertRaises(ctl.github_api.Stopped):
                self.run_release()
        self.assertEqual(self.coord()['qualification'], previous)
        self.assertEqual(self.mutations_to('dispatches'), [])
        self.run_release()
        self.assertEqual(len(self.mutations_to('dispatches')), 1)
        self.assertEqual(self.coord()['qualification']['sha'], MAIN_A)

    def test_sent_throttle_keeps_dispatch_marker_and_reconciles_without_second_post(self):
        self._to_qualify_on_controller_repo()
        real = controller_github.command

        def sent_then_throttled(argv, **kwargs):
            result = real(argv, **kwargs)
            if any('/dispatches' in a for a in argv):
                raise ctl.GitHubRateLimited('graphql', time.time() + 60, 'response unknown', dispatched=True)
            return result

        before_ai, before_retries = self.ai_count(), self.worker.state.retry_map()
        with mock.patch.object(controller_github, 'command', side_effect=sent_then_throttled):
            with self.assertRaises(ctl.GitHubRateLimited):
                self.run_release()
        self.assertEqual(len(self.mutations_to('dispatches')), 1)
        self.assertEqual(self.coord()['qualification']['sha'], MAIN_A)
        self.assertIsNotNone(self.coord()['qualification']['dispatched_at'])
        self.vm_run(MAIN_A, run_id=9009)
        self.run_release()
        self.assertEqual(self.coord()['qualification']['run_id'], 9009)
        self.assertEqual(self.coord()['phase'], 'approval')
        self.assertEqual(len(self.mutations_to('dispatches')), 1)
        self.assertEqual(self.ai_count(), before_ai)
        self.assertEqual(self.worker.state.retry_map(), before_retries)

    def _run_one_worker_pass(self):
        """One real ProjectWorker.run() pass, so its error handling (worker_pause / worker_success) runs."""
        self.worker._validated = True  # the checkout lies outside DEFAULT_ROOT; validate() is not under test here

        def one_pass():
            try:
                self.run_release()
            finally:
                self.worker.state.stop.set()
            return 0

        with mock.patch.object(self.worker, 'one_iteration', side_effect=one_pass):
            self.worker.run()

    def test_dispatch_with_empty_body_is_a_success_not_a_worker_failure(self):
        # GitHub answers the dispatch with an empty body; the call succeeded, so no backoff is recorded.
        self._to_qualify_on_controller_repo()
        self._run_one_worker_pass()
        self.assertEqual(self.worker.state.db.load_backoff(self.worker.state.name)['failures'], 0)
        self.assertEqual(len(self.mutations_to('dispatches')), 1)
        self.assertEqual(self.coord()['qualification']['sha'], MAIN_A)
        self.vm_run(MAIN_A, run_id=9101)
        self.run_release()
        self.assertEqual(self.coord()['qualification']['run_id'], 9101)
        self.assertEqual(self.coord()['phase'], 'approval')
        self.assertEqual(len(self.mutations_to('dispatches')), 1)

    def test_failed_dispatch_is_a_worker_failure_and_its_marker_stops_a_second_dispatch(self):
        # A generic failure (not a throttle or drain) is not success: backoff is recorded, the marker stays.
        self._to_qualify_on_controller_repo()
        self.store.fail_next('/dispatches', 1)  # HTTP 503: the request never applied
        self._run_one_worker_pass()
        backoff = self.worker.state.db.load_backoff(self.worker.state.name)
        self.assertEqual(backoff['failures'], 1)
        self.assertIn('HTTP 503', backoff['reason'])
        self.assertEqual(self.coord()['phase'], 'qualify')
        self.assertEqual(self.coord()['qualification']['sha'], MAIN_A)
        self.assertIsNotNone(self.coord()['qualification']['dispatched_at'])
        self.run_release()
        self.assertEqual(len(self.mutations_to('dispatches')), 1, 'the retained marker prevents a second dispatch')
        self.assertEqual(self.coord()['phase'], 'qualify')

    def test_failed_qualification_run_creates_one_repair_issue_and_never_redispatches(self):
        self._to_qualify_on_controller_repo()
        self.vm_run(MAIN_A, run_id=9001, conclusion='failure', jobs_ok=False)
        self.run_release()
        self.run_release()
        self.run_release()
        repairs = [i for i in self.store.read()['repos'][REPO]['issues'].values()
                   if 'autocontroller-release-qualification' in i['body']]
        self.assertEqual(len(repairs), 1, 'exactly one repair Issue for the failed run')
        self.assertEqual(self.mutations_to('dispatches'), [], 'a failed SHA is never re-dispatched')
        self.assertEqual(self.coord()['phase'], 'qualify')

    def test_repair_issue_is_searched_and_created_with_the_configured_blocker_label(self):
        # With a custom blocker_label the repair Issue must carry that label, so the repair is findable by it.
        # The search for an existing repair Issue must use the same label, not the canonical one.
        self.worker.state.release_cfg['blocker_label'] = 'ship-blocker'
        self.store.set_labels(REPO, ('release-blocker', 'ship-blocker'))
        self._to_qualify_on_controller_repo()
        self.vm_run(MAIN_A, run_id=9003, conclusion='failure', jobs_ok=False)
        viewer = controller_github.viewer()
        real_pages = controller_github.gh_api_pages
        seen = []

        def recording_pages(path, *a, **kw):
            seen.append(path)
            return real_pages(path, *a, **kw)
        with mock.patch.object(controller_github, 'gh_api_pages', side_effect=recording_pages):
            self.worker.workflow.ensure_repair_issue(viewer, MAIN_A, 9003, release_policy.VM_LIFECYCLE_WORKFLOW)
        searches = [p for p in seen if '/issues?state=all' in p and 'creator=' in p]
        self.assertEqual(len(searches), 1, 'the repair search runs once')
        self.assertIn('labels=ship-blocker', searches[0], 'the repair search uses the configured label')
        self.assertNotIn('labels=release-blocker', searches[0])
        creates = [m['argv'] for m in self.store.mutations()
                   if 'title=Release qualification failed' in ' '.join(m['argv'])]
        self.assertEqual(len(creates), 1, 'one repair Issue is created')
        self.assertIn('labels[]=ship-blocker', creates[0], 'the repair Issue carries the configured label')
        self.assertNotIn('labels[]=release-blocker', creates[0])
        repair = next(i for i in self.store.read()['repos'][REPO]['issues'].values()
                      if 'autocontroller-release-qualification' in i['body'])
        self.assertEqual([x['name'] for x in repair['labels']], ['ship-blocker'],
                         'the repair Issue carries the configured label, so the repair is findable by that label')

    def test_repair_issue_post_response_loss_does_not_duplicate(self):
        # The repair POST commits but its reply is lost. A second, direct repair call must adopt the
        # Issue by marker and creator id: it must make no second POST.
        self._to_qualify_on_controller_repo()
        self.vm_run(MAIN_A, run_id=9002, conclusion='failure', jobs_ok=False)
        self.store.lose_response_for('repos/example-owner/app/issues')
        viewer = controller_github.viewer()
        with self.assertRaises(ctl.ControllerError):
            self.worker.workflow.ensure_repair_issue(viewer, MAIN_A, 9002, release_policy.VM_LIFECYCLE_WORKFLOW)
        def repair_posts():
            return [a for a in self.mutations_to('repos/example-owner/app/issues')
                    if 'title=Release qualification failed' in a]
        self.assertEqual(len(repair_posts()), 1, 'the first call committed one repair Issue')
        self.worker.workflow.ensure_repair_issue(viewer, MAIN_A, 9002, release_policy.VM_LIFECYCLE_WORKFLOW)
        self.assertEqual(len(repair_posts()), 1, 'the retry must adopt by marker, not POST again')
        repairs = [i for i in self.store.read()['repos'][REPO]['issues'].values()
                   if 'autocontroller-release-qualification' in i['body']]
        self.assertEqual(len(repairs), 1)


class QualificationJobMismatchScenario(CoordinatorHarness):
    """Issue #248: a successful run without a configured job is reported once on the coordinator Issue, then resumes."""
    CONFIGURED = VM_JOBS + ('upgrade sources',)

    def _to_qualify(self):
        self.worker.state.release_cfg.update(qualification_workflow=release_policy.VM_LIFECYCLE_WORKFLOW,
                                       qualification_jobs=list(self.CONFIGURED))
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'qualify')

    def _mismatch_comments(self) -> list[dict]:
        comments = self.store.read()['repos'][REPO]['comments'].get(str(self.coord()['number']), [])
        return [c for c in comments if c['body'].startswith(controller_release_publication.ReleasePublication.QUALIFICATION_JOBS_MARKER)]

    def test_mismatch_is_reported_once_across_polls_restart_and_a_newer_run_then_resumes_after_correction(self):
        self._to_qualify()
        self.run_release()  # dispatches the qualification workflow for MAIN_A
        self.assertEqual(len(self.mutations_to('dispatches')), 1)
        self.vm_run(MAIN_A, run_id=9101)
        self.run_release()
        [comment] = self._mismatch_comments()
        body = comment['body']
        self.assertIn('the configured job `upgrade sources` does not appear in the run', body)
        self.assertIn('Available jobs: ' + ', '.join(f'`{n}`' for n in VM_JOBS) + '.', body)
        self.assertIn('actions/runs/9101', body)
        self.assertIn('`autocontroller apply`', body, 'the operator is told how a config correction takes effect')
        self.assertEqual(self.coord()['phase'], 'qualify')

        self.run_release()
        self._restart_configured()
        self.run_release()
        self.vm_run(MAIN_A, run_id=9102)  # a newer successful run with the same mismatch: a re-dispatch's result
        self.run_release()
        self.assertEqual(len(self._mismatch_comments()), 1, 'unchanged evidence never posts a second comment')
        self.assertEqual(self.coord()['phase'], 'qualify')
        self.assertEqual(len(self.mutations_to('dispatches')), 1)

        # The operator corrects config.json, which the controller reads once at startup. The corrected copy goes
        # to a new worker only; the live worker keeps the old list until that restart.
        corrected = copy.deepcopy(self.worker.state.cfg)
        corrected['release']['qualification_jobs'] = list(VM_JOBS)
        self._restart_configured(corrected)
        self.assertEqual(self.worker.publication.qualification_config(), (release_policy.VM_LIFECYCLE_WORKFLOW, VM_JOBS))
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'approval')
        self.assertEqual(self.coord()['qualification']['run_id'], 9102)
        self.assertEqual(len(self._mismatch_comments()), 1, 'the correction needs no reply and posts nothing')
        self.assertEqual(len(self.mutations_to('dispatches')), 1, 'the correction causes no re-dispatch')

    def test_the_same_marker_posted_by_another_account_does_not_suppress_the_real_comment(self):
        self._to_qualify()
        self.run_release()
        self.vm_run(MAIN_A, run_id=9101)
        self.run_release()
        [own] = self._mismatch_comments()

        def foreign(d):
            number = str(self.coord()['number'])
            comment = next(c for c in d['repos'][REPO]['comments'][number] if c['id'] == own['id'])
            comment['user'] = {'login': OTHER_USER['login'], 'type': 'User', 'id': OTHER_USER['id']}
        self.store._txn(foreign)
        self.run_release()
        authors = sorted(c['user']['id'] for c in self._mismatch_comments())
        self.assertEqual(authors, sorted([OTHER_USER['id'], VIEWER['id']]))


class PublishIdempotency(CoordinatorHarness):
    """A4: publish after a crash is idempotent. A tag on the candidate is verified, never re-pushed."""

    def _to_publish(self):
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.run_release()
        self.run_release()
        self.approve(self.coord()['number'], 'v1.3.0', MAIN_A)
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'publish')

    def test_workflow_breaking_during_publish_pushes_no_tag_and_admits_one_repair(self):
        # Approved, all gates green, phase publish: the native workflow is then removed. No tag may be pushed.
        self._to_publish()
        self.store.set_workflow(REPO, 'release.yml', removed=True)
        for _ in range(2):
            self.run_release()
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'), 'no tag while the native workflow is broken')
        self.assertEqual(self.mutations_to('refs'), [], 'no tag ref may be created')
        self.assertEqual(self.coord()['phase'], 'publish', 'the coordinator holds in publish')
        repairs = [i for i in self.store.read()['repos'][REPO]['issues'].values()
                   if 'autocontroller-release-workflow' in i['body']]
        self.assertEqual(len(repairs), 1, 'exactly one repair Issue')

    def test_tag_pushed_before_a_crash_reaches_verify_even_if_the_workflow_later_breaks(self):
        # The tag was pushed at the candidate; the process died before verify was saved. The workflow is then
        # removed. Publish's crash-recovery check runs before the gate, so the coordinator moves to verify.
        self._to_publish()
        self.store._txn(lambda d: d['repos'][REPO]['tags'].__setitem__('v1.3.0', MAIN_A))
        self.store.set_workflow(REPO, 'release.yml', removed=True)
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'verify', 'an already-pushed tag moves to verify without the gate')
        repairs = [i for i in self.store.read()['repos'][REPO]['issues'].values()
                   if 'autocontroller-release-workflow' in i['body']]
        self.assertEqual(repairs, [], 'no repair Issue for a tag that already exists')

    def test_crash_after_push_before_verify_recognises_the_existing_tag(self):
        self._to_publish()
        # The push succeeded, then the process died before the phase was persisted.
        self.store._txn(lambda d: d['repos'][REPO]['tags'].__setitem__('v1.3.0', MAIN_A))
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'verify')
        self.assertEqual(self.mutations_to('refs'), [], 'the existing tag is not pushed again')

    def test_crash_after_publish_before_restart_goes_straight_to_verify_for_feature(self):
        # M4: the tag was pushed at the candidate and the release published, then the process died before the
        # coordinator was closed. The baseline now names the new tag and main may have moved on. The restart
        # must verify and finish: no decision call, no second version, no reset.
        self._to_publish()
        number = self.coord()['number']
        self.store._txn(lambda d: d['repos'][REPO]['tags'].__setitem__('v1.3.0', MAIN_A))
        self.publish_release('v1.3.0', days_ago=0)
        self.set_main(MAIN_B)                    # main moved after the candidate was tagged
        self.green_run(MAIN_B)
        ai_before = self.ai_count()
        self.run_release()
        self.assertEqual(self.ai_count(), ai_before, 'no decision or version call after the publish')
        self.assertEqual(self.store.issue(REPO, number)['state'], 'closed', 'the coordinator is closed')
        self.assertEqual(self.state(), {}, 'the coordinator state is cleared')
        self.assertEqual(self.mutations_to('refs'), [], 'the published tag is not pushed again')

    def test_crash_after_publish_before_restart_finishes_a_technical_release_without_ai(self):
        # The same crash for a MAINTENANCE/HOTFIX coordinator: no refreshed decision, no new patch version.
        self.set_baseline(days_ago=20)
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        for _ in range(3):
            self.merged_pr(title=RENOVATE_TITLE, renovate=True)
        self.ai_replies.append('MAINTENANCE')
        self.run_release()
        self.assertEqual(self.coord()['type'], 'MAINTENANCE')
        self.assertEqual(self.coord()['tag'], 'v1.2.5')
        number = self.coord()['number']
        self.store._txn(lambda d: d['repos'][REPO]['tags'].__setitem__('v1.2.5', MAIN_A))
        self.publish_release('v1.2.5', days_ago=0)
        self.set_main(MAIN_B)
        self.green_run(MAIN_B)
        ai_before = self.ai_count()
        self.run_release()
        self.assertEqual(self.ai_count(), ai_before, 'no refreshed decision after the publish')
        self.assertEqual(self.store.issue(REPO, number)['state'], 'closed')
        self.assertEqual(self.state(), {})
        self.assertEqual(self.mutations_to('refs'), [], 'the published patch is not pushed again')

    def test_tag_pointing_elsewhere_at_publish_is_refused(self):
        self._to_publish()
        self.store._txn(lambda d: d['repos'][REPO]['tags'].__setitem__('v1.3.0', MAIN_B))
        with self.assertRaises(ctl.ControllerError):
            self.run_release()
        self.assertEqual(self.mutations_to('refs'), [], 'a foreign tag is never moved')


class StaleRetryScheduling(CoordinatorHarness):
    """M3: a retry entry blocks release only while it describes live work."""

    def _retry(self, key: str, **extra):
        entry = {'failures': 1, 'until': time.time() + 3600, 'reason': 'retry'}
        entry.update(extra)
        cdb.seed_retry(self.worker, key, entry)

    def _open_work(self):
        items = self.worker.state.project.active_items()
        prs = controller_github.renovate_prs(REPO)
        return self.worker.ticket.open_work(items, prs, self.worker.state.retry_map())

    def test_expired_renovate_retry_for_a_vanished_pr_does_not_block(self):
        self._retry('renovate:999')
        self.assertFalse(self._open_work(), 'renovate:999 has no open PR, so it describes no work')

    def test_expired_renovate_retry_for_an_open_pr_still_blocks(self):
        n = self.merged_pr(title=RENOVATE_TITLE, renovate=True, days_ago=0.2)
        self.store._txn(lambda d: d['repos'][REPO]['prs'][str(n)].update(state='open', merged_at=None))
        self._retry(f'renovate:{n}')
        self.assertTrue(self._open_work(), 'an open verified Renovate PR with a retry is live work')

    def test_expired_issue_retry_whose_project_item_is_done_does_not_block(self):
        number = self.store.add_issue(REPO, title='done ticket', body='', project=f'{OWNER}/7', status='Done')
        self._retry(f'issue:{number}')
        self.assertFalse(self._open_work(), 'a Done item with only an expired retry is not work')

    def test_the_hold_reason_is_noticed_once_and_names_the_work(self):
        number = self.store.add_issue(REPO, title='queued', body='', project=f'{OWNER}/7', status='Backlog')
        self.assertTrue(self._open_work())
        notices = self.worker.state.db.load_notices(self.worker.state.name)
        self.assertIn(f'project item #{number} is not finished', notices['release-held']['message'])
        before = self.worker.state.db.load_notices(self.worker.state.name)
        self._open_work()
        self.assertEqual(self.worker.state.db.load_notices(self.worker.state.name), before, 'an unchanged hold is not re-noticed')


class DevelopmentFirstScheduling(CoordinatorHarness):
    """Owner refinement of spec §1a: no release-decision AI while admitted development is unfinished.

    Three queued tickets run through the real `one_iteration`. Each completion merges a PR, a Renovate
    PR merges and the maintenance day threshold crosses, but a ticket is still open, so polls and
    restarts make zero decision calls. Only when the last ticket settles is the decision made, once,
    over the cumulative merged scope; polls and a restart then add nothing.
    """

    def _queue(self, title: str) -> int:
        return self.store.add_issue(REPO, title=title, body='', project=f'{OWNER}/7', status='Backlog')

    def _complete(self, number: int, title: str):
        """Ticket settles: its PR merges (main moves) and the Project item is Done."""
        self.merged_pr(title=title, renovate=False)
        self.store.set_project_status(f'{OWNER}/7', number, 'Done')
        self.green_run(self.next_main())

    def next_main(self) -> str:
        self._main_n = getattr(self, '_main_n', 0) + 1
        sha = _sha('main', str(self._main_n))
        self.set_main(sha)
        return sha

    def _release_decisions(self) -> list[str]:
        return [p for p, t in self.ai_calls if t == 'release decision']

    def _merged_numbers_in_decision(self, prompt: str) -> set[int]:
        start = prompt.index('{')
        facts = json.loads(prompt[start:prompt.rindex('}') + 1])
        return {row['n'] for row in facts['unreleased']}

    def _poll(self, times: int):
        """Real scheduler iterations. Queued tickets are not selected, so only the release gate runs."""
        for _ in range(times):
            self.worker.one_iteration()

    def _restart_worker(self):
        _close_worker(self.worker)
        self.worker = controller_worker.ProjectWorker(self.worker.state.cfg, self.worker.state.global_cfg,
                                        threading.Event(), threading.Lock())
        self.addCleanup(_close_worker, self.worker)
        self._stub_gates()
        self.worker.state.project.project_id = 'PVT_7'
        self.worker.state.project.status_field_id = 'FLD_7'
        self.worker.state.project.options = {'backlog': 'OPT_7_0', 'in progress': 'OPT_7_1',
                                       'review': 'OPT_7_2', 'done': 'OPT_7_3'}

    def _stub_gates(self):
        # Checkout, bootstrap, memory and the selector are not under test. Queued tickets stay queued.
        for owner, name, value in ((self.worker.checkout, 'checkout_neutral', True),
                            (self.worker, 'bootstrap_gate', False),
                            (self.worker.execution, 'memory_gate', None),
                            (self.worker.execution, 'ensure_unsafe_group_gone', None),
                            (self.worker.selection, 'select_next_issue', None)):
            patcher = mock.patch.object(owner, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_one_decision_after_the_last_ticket_settles_across_polls_and_restart(self):
        self._stub_gates()
        self.set_baseline(days_ago=20)
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        first, second, third = self._queue('dev one'), self._queue('dev two'), self._queue('dev three')
        self.ai_replies.extend(['NO_RELEASE'] * 3)   # scripted; the gate must never reach them early

        # Ticket one completes; a Renovate PR merges; maintenance crosses (baseline 20 days old).
        self.store.set_project_status(f'{OWNER}/7', first, 'Done')
        self.merged_pr(title='dev one', renovate=False)
        for _ in range(3):
            self.merged_pr(title=RENOVATE_TITLE, renovate=True, days_ago=0.2)
        self.green_run(self.next_main())
        self._poll(4)
        self.assertEqual(self._release_decisions(), [],
                         'a queued ticket blocks the decision: zero calls after an intermediate completion')

        # Ticket two settles too. Ticket three is still queued: still zero calls.
        self._complete(second, 'dev two')
        self._poll(4)
        self.assertEqual(self._release_decisions(), [], 'one queued ticket is still open: zero calls')

        # Last ticket settles: exactly one decision over the cumulative merged scope.
        self._complete(third, 'dev three')
        self._poll(1)
        decisions = self._release_decisions()
        self.assertEqual(len(decisions), 1, 'the last settle triggers exactly one decision')
        merged = self._merged_numbers_in_decision(decisions[0])
        all_merged = {n for n, p in self.store.read()['repos'][REPO]['prs'].items()
                      if p['state'] == 'closed' and p.get('merged_at')}
        self.assertEqual(merged, {int(n) for n in all_merged},
                         'the decision carries every merged PR since the baseline (cumulative scope)')

        # Polls and a restart add nothing: the cached decision is reused.
        self._poll(3)
        self._restart_worker()
        self._poll(3)
        self.assertEqual(len(self._release_decisions()), 1, 'polls and restart make no further decision call')


class DecisionQuotaEvidence(DecisionCallIsToolless):
    """Release-decision quota path: typed evidence only, fail closed otherwise."""

    def _quota_run(self):
        with self.assertRaises(ctl.ControllerError) as raised:
            self._run('quota')
        return raised.exception

    def _state(self) -> dict:
        return read_quota(self.state / storage.DB_NAME, {})

    def test_typed_quota_evidence_records_model_and_release_source(self):
        with mock.patch.object(controller_release_decision.ReleaseDecision, '_decision_native_quota',
                               return_value=('acme', 'model-x', 'default', 'ses_1/msg_1/provider.rate-limit')):
            self._quota_run()
        state = self._state()
        source = f'release-decision:{self.cfg["name"]}'
        self.assertIn(source, state.get('sources', {}))
        self.assertEqual(state['sources'][source]['reports'][0]['model'], ['acme', 'model-x', 'default'])
        self.assertTrue(self.worker.state.quota_blocked())

    def test_prose_containing_429_does_not_trip_quota(self):
        # Prose only, no typed error record: the path must not treat it as quota.
        self.assertFalse(controller_release_decision.ReleaseDecision._decision_quota_error(
            [{'type': 'text', 'part': {'type': 'text', 'text': 'HTTP 429 rate limit'}}]))
        self.assertFalse(self.worker.state.quota_blocked())

    def test_generic_typed_error_is_availability_evidence_and_names_its_type(self):
        # Any non-empty native type is an AI execution failure; a provider.auth error gates the shared AI like a quota.
        records = [{'type': 'error', 'sessionID': 'ses_1', 'error': {'type': 'provider.auth'}}]
        self.assertEqual(controller_release_decision.ReleaseDecision._decision_quota_error(records),
                         {'session_id': 'ses_1', 'error_type': 'provider.auth'})
        for error in ({}, {'type': ''}, {'type': 7}, 'provider.auth'):
            with self.subTest(error=error):
                self.assertIsNone(controller_release_decision.ReleaseDecision._decision_quota_error(
                    [{'type': 'error', 'sessionID': 'ses_1', 'error': error}]))

    def test_mixed_types_in_one_session_use_the_last_error(self):
        records = [{'type': 'error', 'sessionID': 'ses_1', 'error': {'type': 'provider.rate-limit'}},
                   {'type': 'error', 'sessionID': 'ses_1', 'error': {'type': 'provider.auth'}}]
        self.assertEqual(controller_release_decision.ReleaseDecision._decision_quota_error(records),
                         {'session_id': 'ses_1', 'error_type': 'provider.auth'})
        split = records[:1] + [{'type': 'error', 'sessionID': 'ses_2', 'error': {'type': 'provider.auth'}}]
        self.assertIsNone(controller_release_decision.ReleaseDecision._decision_quota_error(split), 'errors split across sessions are unattributable')

    def test_generic_release_failure_is_recorded_and_refused_with_its_type(self):
        source = f'release-decision:{self.cfg["name"]}'
        with mock.patch.dict(os.environ, {'FAKE_IDLE_TYPE': 'provider.auth'}):
            with self.assertRaises(ctl.ControllerError) as raised:
                self._run('generic')
        self.assertIn('provider.auth', str(raised.exception))
        self.assertNotIn('quota', str(raised.exception))
        self.assertIn(source, self._state().get('sources', {}))
        self.assertTrue(self.worker.state.quota_blocked())

    def test_mixed_release_types_use_the_last_error_for_native_verification(self):
        # provider.rate-limit then provider.auth in one session: the native idle row carries the last type.
        source = f'release-decision:{self.cfg["name"]}'
        with mock.patch.dict(os.environ, {'FAKE_IDLE_TYPE': 'provider.auth'}):
            with self.assertRaises(ctl.ControllerError) as raised:
                self._run('mixed')
        self.assertIn('provider.auth', str(raised.exception))
        self.assertIn(source, self._state().get('sources', {}))
        self.assertTrue(self.worker.state.quota_blocked())

    def test_native_type_mismatch_with_the_selected_error_is_not_attributed(self):
        # The native idle row must carry the exact selected type; a different native type is unverified (no model).
        source = f'release-decision:{self.cfg["name"]}'
        with mock.patch.dict(os.environ, {'FAKE_IDLE_TYPE': 'provider.rate-limit'}):
            with self.assertRaises(ctl.ControllerError):
                self._run('mixed')
        state = self._state()
        self.assertEqual(state.get('models', {}), {}, 'no model is attributed for the mismatched native type')
        self.assertIn(source, state.get('unresolved', {}))

    def test_non_default_session_variant_is_malformed_not_attributed_to_configured_default(self):
        source = f'release-decision:{self.cfg["name"]}'
        def api(scratch, path):
            if path.endswith('/message'):
                return {'data': [{'id': 'msg_idle', 'type': 'idle', 'outcome': 'failed',
                                  'error': {'type': 'provider.rate-limit'}}]}
            return {'data': {'id': 'ses_1', 'location': {'directory': str(scratch)},
                             'model': {'providerID': 'acme', 'id': 'model-x', 'variant': 'high'}}}

        with mock.patch.object(controller_release_decision.ReleaseDecision, '_decision_api', side_effect=api):
            self._quota_run()
        state = self._state()
        self.assertEqual(state['sources'][source]['malformed'], ['ses_1'])
        self.assertNotIn(source, state.get('unresolved', {}))

    def test_ai_text_persists_malformed_variant_and_resolver_cannot_clear_it(self):
        source = f'release-decision:{self.cfg["name"]}'
        def api(scratch, path):
            if path.endswith('/message'):
                return {'data': [{'id': 'msg_idle', 'type': 'idle', 'outcome': 'failed',
                                  'error': {'type': 'provider.rate-limit'}}]}
            return {'data': {'id': 'ses_1', 'location': {'directory': str(scratch)},
                             'model': {'providerID': 'acme', 'id': 'model-x', 'variant': '   '}}}

        with mock.patch.object(controller_release_decision.ReleaseDecision, '_decision_api', side_effect=api):
            self._quota_run()
        state = self._state()
        self.assertEqual(state['sources'][source]['malformed'], ['ses_1'])
        self.assertNotIn(source, state.get('unresolved', {}))

        resolver = ai_quota.QuotaCoordinator(
            self.state / storage.DB_NAME, threading.Lock(),
            release_model_resolver=lambda: ('acme', 'model-x', 'default'))
        resolver._resolve_legacy()
        self.assertTrue(resolver.blocked())
        self.assertEqual(resolver.models(), [])
        with ai_quota.paid_admission(self.state / storage.DB_NAME) as admitted:
            self.assertFalse(admitted)

    def test_non_default_native_variant_is_attributed_to_its_own_triple_not_the_configured_default(self):
        messages = [{'id': 'msg_idle', 'type': 'idle', 'outcome': 'failed',
                     'error': {'type': 'provider.rate-limit'}},
                    {'id': 'msg_assistant', 'type': 'assistant',
                     'model': {'providerID': 'acme', 'id': 'model-x', 'variant': 'high'}}]
        scratch = self.tmp / 'scratch'
        scratch.mkdir()
        def api(directory, path):
            if path.endswith('/message'):
                return {'data': messages}
            return {'data': {'id': 'ses_1', 'location': {'directory': str(scratch)}}}
        with mock.patch.object(controller_release_decision.ReleaseDecision, '_decision_api', side_effect=api):
            got = self.worker.decision._decision_native_quota(
                scratch, 'ses_1', 'provider.rate-limit', 'acme/model-x')
        self.assertIsNotNone(got)
        provider, model, variant, _terminal = got
        self.assertEqual((provider, model, variant), ('acme', 'model-x', 'high'))

    def test_session_fallback_attributes_only_the_pins_exact_triple(self):
        # No assistant row, so the session model is the only identity. The pin is parsed as OpenCode splits --model.
        scratch = self.tmp / 'scratch'
        scratch.mkdir()
        idle = [{'id': 'msg_idle', 'type': 'idle', 'outcome': 'failed', 'error': {'type': 'provider.rate-limit'}}]
        def fallback(pin, session_model):
            def api(directory, path):
                if path.endswith('/message'):
                    return {'data': idle}
                return {'data': {'id': 'ses_1', 'location': {'directory': str(scratch)}, 'model': session_model}}
            with mock.patch.object(controller_release_decision.ReleaseDecision, '_decision_api', side_effect=api):
                return self.worker.decision._decision_native_quota(scratch, 'ses_1', 'provider.rate-limit', pin)
        model = {'providerID': 'acme', 'id': 'model-x'}
        high = {'providerID': 'acme', 'id': 'model-x', 'variant': 'high'}
        malformed = controller_release_decision._MALFORMED_RELEASE_VARIANT
        cases = (
            ('acme/model-x#high', high, ('acme', 'model-x', 'high')),
            ('acme/vendor/model-x#high', {**high, 'id': 'vendor/model-x'}, ('acme', 'vendor/model-x', 'high')),
            ('acme/model-x', model, ('acme', 'model-x', 'default')),
            ('acme/model-x#high', model, None),
            ('acme/model-x#low', high, malformed),
            ('acme/model-x', high, malformed),
            (None, high, malformed),
        )
        for pin, session_model, want in cases:
            with self.subTest(pin=pin, session=session_model):
                got = fallback(pin, session_model)
                if want is None or want is malformed:
                    self.assertIs(got, want)
                else:
                    self.assertEqual(got[:3], want)

    def test_session_directory_mismatch_is_unresolved_with_no_model(self):
        # Native session location differs from the scratch directory: verification returns None.
        # A well-formed archived turn, so only the directory check can reject it.
        messages = [{'id': 'msg_idle', 'type': 'idle', 'outcome': 'failed', 'error': {'type': 'provider.rate-limit'}},
                    {'id': 'msg_assistant', 'type': 'assistant', 'model': {'providerID': 'acme', 'id': 'model-x'}}]
        def api(scratch, path):
            if path.endswith('/message'):
                return {'data': messages}
            return {'data': {'id': 'ses_1', 'location': {'directory': '/nonexistent/other'}}}
        with mock.patch.object(controller_release_decision.ReleaseDecision, '_decision_api', side_effect=api):
            self.assertIsNone(self.worker.decision._decision_native_quota(
                self.tmp / 'scratch', 'ses_1', 'provider.rate-limit', None))
        with mock.patch.object(controller_release_decision.ReleaseDecision, '_decision_native_quota', return_value=None):
            self._quota_run()
        state = self._state()
        self.assertFalse(state.get('models'), 'no model is inferred on a directory mismatch')
        self.assertIn(f'release-decision:{self.cfg["name"]}', state.get('unresolved', {}))
        self.assertTrue(self.worker.state.quota_blocked())


class ReleaseAiModelAndRoleGate(DecisionCallIsToolless):
    """#127: release AI calls pause without a paid call when no model may run them, never count a
    retry or failure, and always pass an operator-chosen model (never OpenCode's own default)."""

    def _argv(self) -> list:
        return self._record()['argv']

    def _model_arg(self):
        argv = self._argv()
        return argv[argv.index('--model') + 1] if '--model' in argv else None

    def _no_managed_model(self):
        # The managed config a fresh install writes has no default model (default_config_doc).
        return mock.patch.object(managed_runtime, 'read_managed_config',
                                 return_value=(None, {'mcp': {'servers': {}}}))

    def _managed_model(self, model):
        return mock.patch.object(managed_runtime, 'read_managed_config', return_value=(None, {'model': model}))

    def test_release_decision_model_is_passed_when_configured(self):
        self.glob['release_decision_model'] = 'acme/decider'
        self.assertEqual(self._run().strip(), 'NO_RELEASE')
        self.assertEqual(self._model_arg(), 'acme/decider')

    def test_unset_release_model_uses_the_orchestrator_role_model(self):
        self.glob.pop('release_decision_model', None)
        cdb.clear_roles(self.state / storage.DB_NAME)
        cdb.assign_roles(self.state / storage.DB_NAME, model='example-provider/orchestrator-pick',
                         roles=['orchestrator'])
        with self._no_managed_model():
            self.assertEqual(self._run().strip(), 'NO_RELEASE')
        self.assertEqual(self._model_arg(), 'example-provider/orchestrator-pick')

    def test_unset_release_model_falls_back_to_the_managed_default_without_an_orchestrator_row(self):
        self.glob.pop('release_decision_model', None)
        cdb.clear_roles(self.state / storage.DB_NAME)  # no orchestrator row: the managed default is the choice
        with self._managed_model('example-provider/managed-default'):
            self.assertEqual(self._run().strip(), 'NO_RELEASE')
        self.assertEqual(self._model_arg(), 'example-provider/managed-default')

    def test_no_usable_model_pauses_without_a_call_or_failure(self):
        # The no-usable-model branch of release_ai_pause, reached with the role check passing (roles_unassigned_reason
        # returns None) so only the model branch can pause. Through the real caller (release_decision_for, which is
        # the decision caller). The fake opencode would record any call, and a retry or failure would be a row.
        self.glob.pop('release_decision_model', None)
        cdb.clear_roles(self.state / storage.DB_NAME)
        cdb.assign_roles(self.state / storage.DB_NAME, model='example-provider/big', roles=['fixer'])
        facts = {'baseline': 'v1.2.3', 'unreleased': [], 'commits_ahead': 1}
        with self._no_managed_model(), \
                mock.patch.object(controller_state.WorkerState, 'roles_unassigned_reason', return_value=None), \
                mock.patch.object(controller_release_decision.ReleaseDecision, 'ai_text', side_effect=AssertionError('no paid call')) as ai:
            self.assertIsNone(self.worker.decision.decision_model_ref())
            self.assertTrue(self.worker.decision.release_ai_pause(), 'the model branch pauses the release calls')
            self.assertIsNone(self.worker.release.release_decision_for({}, facts, True))
        ai.assert_not_called()
        self.assertFalse(self.record.exists(), 'no decision call was made')
        self.assertFalse(self.worker.state.retry_map().get('release:0'), 'no retry or failure was counted')
        notice = self.worker.state.db.load_notices(self.worker.state.name).get('release-ai-model')
        self.assertIsNotNone(notice, 'the no-usable-model pause writes its notice')
        self.assertIn('no usable model', notice['message'])
        self.assertIn('release_decision_model', notice['message'])

    def test_unassigned_roles_pause_release_ai_without_a_call_or_failure(self):
        self.glob.pop('release_decision_model', None)
        cdb.clear_roles(self.state / storage.DB_NAME)
        self.assertTrue(self.worker.decision.release_ai_pause())
        self.assertFalse(self.record.exists(), 'no decision call was made')
        self.assertFalse(self.worker.state.retry_map().get('release:0'), 'no retry or failure was counted')

    def test_assigned_roles_do_not_pause_release_ai(self):
        self.glob['release_decision_model'] = 'acme/decider'
        cdb.assign_roles(self.state / storage.DB_NAME)
        self.assertFalse(self.worker.decision.release_ai_pause())

    def test_the_decision_caller_pauses_without_a_call_or_failure(self):
        # Caller 1 of 3: release_decision_for (the decision). Unassigned roles: no call, no retry, no failure.
        self.glob.pop('release_decision_model', None)
        cdb.clear_roles(self.state / storage.DB_NAME)
        facts = {'baseline': 'v1.2.3', 'unreleased': [], 'commits_ahead': 1}
        with mock.patch.object(controller_release_decision.ReleaseDecision, 'ai_text', side_effect=AssertionError('no paid call')) as ai:
            self.assertIsNone(self.worker.release.release_decision_for({}, facts, True))
        ai.assert_not_called()
        self.assertFalse(self.worker.state.retry_map().get('release:0'))

    def test_the_version_caller_pauses_without_a_call_or_failure(self):
        # Caller 2 of 3: choose_tag for a FEATURE with no configured target asks for a version proposal.
        self.glob.pop('release_decision_model', None)
        cdb.clear_roles(self.state / storage.DB_NAME)
        state = {'coordinator': {'type': 'FEATURE', 'number': None, 'tag': None, 'version_scope': []}}
        baseline = {'tag_name': 'v1.2.3'}
        prs = [{'number': 7, 'title': 'feat: x', 'author': {'login': 'example-owner'}, 'labels': []}]
        with mock.patch.object(controller_release_decision.ReleaseDecision, 'ai_text', side_effect=AssertionError('no paid call')) as ai:
            self.assertIsNone(self.worker.publication.choose_tag(state, baseline, True, prs=prs))
        ai.assert_not_called()
        self.assertFalse(self.worker.state.retry_map().get('release:0'))

    def test_the_notes_caller_pauses_without_a_call_or_failure(self):
        # Caller 3 of 3: generate_release_notes. The gate runs before the skill read and the evidence read.
        self.glob.pop('release_decision_model', None)
        cdb.clear_roles(self.state / storage.DB_NAME)
        coord = {'type': 'FEATURE', 'number': None, 'nonce': 'a' * 32, 'phase': 'create', 'baseline': 'v1.2.3',
                 'candidate': 'b' * 40, 'tag': 'v1.3.0', 'version_scope': [],
                 'qualification': {'sha': None, 'run_id': None, 'dispatched_at': None}, 'request': None}
        state = {'coordinator': coord}
        with mock.patch.object(controller_release_decision.ReleaseDecision, 'ai_text', side_effect=AssertionError('no paid call')) as ai, \
                mock.patch.object(controller_release_publication.ReleasePublication, 'release_notes_evidence', side_effect=AssertionError('read')):
            self.assertIsNone(self.worker.publication.generate_release_notes(state, 'v1.3.0', 'v1.2.3', [], True))
        ai.assert_not_called()
        self.assertFalse(self.worker.state.retry_map().get('release:0'))

    def test_verify_only_work_is_not_gated_by_release_ai_pause(self):
        # ai_allowed=False is the verify-only path: the callers return before the pause is even consulted.
        self.glob.pop('release_decision_model', None)
        cdb.clear_roles(self.state / storage.DB_NAME)
        with mock.patch.object(controller_release_decision.ReleaseDecision, 'release_ai_pause', side_effect=AssertionError('not consulted')):
            self.assertIsNone(self.worker.release.release_decision_for({}, {'baseline': 'v1', 'unreleased': [],
                                                                   'commits_ahead': 0}, False))


class ReleaseQuotaResolverModel(unittest.TestCase):
    """#127: an unresolved release-decision block clears through the same effective model a release call passes.

    The release resolver follows release_decision_ref (configured, else orchestrator row, else managed default) at
    resolution time, and the block still clears only after that model's own probe succeeds. The paid resolver is
    never the release resolver."""

    MODEL = ('example-provider', 'orchestrator-pick', 'default')

    def setUp(self):
        tmp = Path(tempfile.mkdtemp(prefix='release-resolver-'))
        self.addCleanup(shutil.rmtree, tmp, True)
        self.state = tmp / 'state'
        self.state.mkdir(mode=0o700)
        self.db = self.state / storage.DB_NAME
        cdb.ensure_db(self.db)
        self.managed = mock.patch.object(managed_runtime, 'read_managed_config',
                                         return_value=(None, {'mcp': {'servers': {}}}))
        self.managed_mock = self.managed.start()
        self.addCleanup(self.managed.stop)

    def _resolve(self, config):
        return controller_quota._release_model_resolver(self.state, config)()

    def test_unset_model_with_an_orchestrator_row_resolves_to_that_model(self):
        cdb.clear_roles(self.db)
        cdb.assign_roles(self.db, model='example-provider/orchestrator-pick', roles=['orchestrator'])
        self.assertEqual(self._resolve({}), self.MODEL)

    def test_model_ids_with_a_slash_resolve_for_roles_and_managed_defaults(self):
        cdb.clear_roles(self.db)
        cdb.assign_roles(self.db, model='example-provider/vendor/slashed-model', roles=['orchestrator'])
        self.assertEqual(self._resolve({}), ('example-provider', 'vendor/slashed-model', 'default'))
        cdb.clear_roles(self.db)
        self.managed_mock.return_value = (None, {'model': 'example-provider/vendor/managed-slash'})
        self.assertEqual(self._resolve({}), ('example-provider', 'vendor/managed-slash', 'default'))

    def test_managed_default_with_a_variant_resolves_to_the_exact_triple_the_call_runs(self):
        # `run --model provider/model#high` runs variant high of `model` (OpenCode splits it). The identity is that
        # triple, not the model `model#high` with the default variant. A slash in the model id still splits once.
        cdb.clear_roles(self.db)
        self.managed_mock.return_value = (None, {'model': 'example-provider/vendor/managed-pick#high'})
        self.assertEqual(self._resolve({}), ('example-provider', 'vendor/managed-pick', 'high'))

    def test_unset_model_with_no_orchestrator_row_resolves_to_the_managed_default(self):
        cdb.clear_roles(self.db)
        self.managed_mock.return_value = (None, {'model': 'example-provider/managed-default'})
        self.assertEqual(self._resolve({}), ('example-provider', 'managed-default', 'default'))

    def test_configured_model_wins_over_the_orchestrator_row(self):
        cdb.clear_roles(self.db)
        cdb.assign_roles(self.db, model='example-provider/orchestrator-pick', roles=['orchestrator'])
        self.assertEqual(self._resolve({'release_decision_model': 'acme/decider'}), ('acme', 'decider', 'default'))

    def test_no_readable_model_stays_blocked(self):
        # No orchestrator row and no managed default: the resolver answers None, so the block stays.
        cdb.clear_roles(self.db)
        self.assertIsNone(self._resolve({}))

    def test_unreadable_managed_config_stays_blocked(self):
        cdb.clear_roles(self.db)
        self.managed_mock.side_effect = managed_runtime.ManagedRuntimeError('managed config cannot be read')
        self.assertIsNone(self._resolve({}))

    def test_unreadable_database_stays_blocked(self):
        # A database that cannot be read has no role rows; with no managed default, the answer is None.
        self.db.write_bytes(b'not a sqlite database')
        self.assertIsNone(self._resolve({}))

    def test_unreadable_database_stays_blocked_even_with_a_managed_default(self):
        # The orchestrator row cannot be known, so a managed default must not stand in for it (the checked reader).
        self.db.write_bytes(b'not a sqlite database')
        self.managed_mock.return_value = (None, {'model': 'example-provider/managed-default'})
        self.assertIsNone(self._resolve({}))

    def test_schema_one_database_stays_blocked_even_with_a_managed_default(self):
        # A schema-1 database has no role table yet: the orchestrator row is unknown, so the block stays.
        import sqlite3
        self.db.unlink()
        conn = sqlite3.connect(self.db)
        conn.execute('CREATE TABLE unrelated (id INTEGER)')
        conn.commit()
        conn.close()
        self.managed_mock.return_value = (None, {'model': 'example-provider/managed-default'})
        self.assertIsNone(self._resolve({}))

    def test_the_resolved_model_is_read_at_resolution_time_not_captured_at_startup(self):
        cdb.clear_roles(self.db)
        resolver = controller_quota._release_model_resolver(self.state, {})
        self.assertIsNone(resolver())
        cdb.assign_roles(self.db, model='example-provider/late-pick', roles=['orchestrator'])
        self.assertEqual(resolver(), ('example-provider', 'late-pick', 'default'))

    def _assert_unresolved_release_block_clears_through_its_probe(self, expected):
        # End to end on the real coordinator: an unresolved release block resolves to the model the release call runs,
        # then needs that exact triple's own probe to succeed before admission opens.
        import threading
        from ai_quota import QuotaCoordinator
        now = [1000.0]
        coord = QuotaCoordinator(self.db, threading.Lock(), clock=lambda: now[0],
                                 session_id_factory=iter(f'ses_{i}' for i in range(1, 99)).__next__,
                                 turn_id_factory=iter(f'msg_{i}' for i in range(1, 99)).__next__,
                                 release_model_resolver=controller_quota._release_model_resolver(self.state, {}))
        self.addCleanup(coord.close)
        coord.report_unresolved('release-decision:app', 'ses_1', ['ses_1'])
        adapter = _ProbeAdapter()
        self.assertEqual(coord.tick(adapter), 'submitted')
        self.assertEqual({sub[0] for sub in adapter.submissions}, {expected})
        self.assertTrue(coord.blocked(), 'the resolved model is only a pending probe: admission stays closed')
        sub = adapter.submissions[-1]
        adapter.finish(sub, 'succeeded', response_provider=expected[0], response_model=expected[1],
                       response_variant=expected[2], response_turn_id=sub[2])
        self.assertEqual(coord.tick(adapter), 'cleared')
        self.assertFalse(coord.blocked())

    def test_the_unset_model_block_clears_only_after_that_models_probe(self):
        cdb.clear_roles(self.db)
        cdb.assign_roles(self.db, model='example-provider/orchestrator-pick', roles=['orchestrator'])
        self._assert_unresolved_release_block_clears_through_its_probe(self.MODEL)

    def test_a_hash_variant_managed_default_block_clears_only_through_the_exact_triple_probe(self):
        # The managed default `example-provider/orchestrator-pick#high` runs variant high of that model: the probe is
        # sent, and must succeed, on exactly ('example-provider', 'orchestrator-pick', 'high').
        cdb.clear_roles(self.db)
        self.managed_mock.return_value = (None, {'model': 'example-provider/orchestrator-pick#high'})
        self._assert_unresolved_release_block_clears_through_its_probe(
            ('example-provider', 'orchestrator-pick', 'high'))

    def test_the_paid_resolver_never_resolves_a_release_block(self):
        # The release resolver is separate from the paid one: a configured paid model is not used for release.
        from ai_quota import QuotaCoordinator
        import threading
        cdb.clear_roles(self.db)
        cdb.assign_roles(self.db, model='example-provider/orchestrator-pick', roles=['orchestrator'])
        coord = QuotaCoordinator(self.db, threading.Lock(),
                                 legacy_model_resolver=lambda: ('paid', 'agent-model', 'default'))
        self.addCleanup(coord.close)
        coord.report_unresolved('release-decision:app', 'ses_1', ['ses_1'])
        coord._resolve_legacy()
        self.assertTrue(coord.blocked())
        self.assertEqual(coord.models(), [], 'no paid model was attributed to the release block')


class _ProbeAdapter(object):
    """Minimal probe adapter for the coordinator's single-probe path (mirrors test_ai_quota.Adapter)."""

    def __init__(self):
        self.sessions = {}
        self.submissions = []

    def ensure_session(self, model, session_id):
        self.sessions.setdefault(session_id, {})

    def reconcile(self, model, session_id, turn_id):
        return self.sessions.get(session_id, {}).get(turn_id, {'state': 'absent'})

    def preflight(self, model, session_id, turn_id):
        return None

    def submit(self, model, session_id, turn_id):
        self.submissions.append((model, session_id, turn_id))
        self.sessions.setdefault(session_id, {})[turn_id] = {'state': 'active'}

    def finish(self, submission, outcome, **evidence):
        model, session_id, turn_id = submission
        self.sessions[session_id][turn_id] = {'state': 'terminal', 'outcome': outcome, **evidence}


class DecisionAgentMode(unittest.TestCase):
    """The decision agent is run with `opencode run --agent`, so it must be a primary agent, hidden from pickers."""

    def test_the_decision_agent_is_a_hidden_primary_agent(self):
        agent = release_policy.DECISION_AGENT_CONFIG['agents'][release_policy.DECISION_AGENT]
        self.assertEqual(agent['mode'], 'primary')
        self.assertIs(agent['hidden'], True)


class ReleaseVerifyAndBlockerLabelScenario(CoordinatorHarness):
    """Restored gates: `required_assets` before the coordinator closes, the configured blocker label at
    qualify and publish, and verify-only progress past open work through the real `one_iteration`."""

    def _stub_gates(self):
        # Checkout, bootstrap, memory and the selector are not under test. Queued work stays queued.
        for owner, name, value in ((self.worker.checkout, 'checkout_neutral', True),
                            (self.worker, 'bootstrap_gate', False),
                            (self.worker.execution, 'memory_gate', None),
                            (self.worker.execution, 'ensure_unsafe_group_gone', None),
                            (self.worker.selection, 'select_next_issue', None)):
            patcher = mock.patch.object(owner, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _feature_to_publish(self):
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()          # decision + version + prepare
        self.run_release()          # qualify passes (no blocker, no qualification workflow)
        self.run_release()          # approval request posted
        self.approve(self.coord()['number'], 'v1.3.0', MAIN_A)
        self.run_release()          # approval observed
        self.assertEqual(self.coord()['phase'], 'publish')

    def _push_tag(self):
        """publish -> verify: the tag is pushed at the candidate while the GitHub release is not yet published."""
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'verify')
        self.assertEqual(self.tag_commit('v1.3.0'), MAIN_A)

    def test_release_verify_waits_for_required_asset_then_completes(self):
        self.worker.state.release_cfg['required_assets'] = ['app.tar.gz']
        self._feature_to_publish()
        number = self.coord()['number']
        self._push_tag()
        self.publish_release('v1.3.0', assets=[], days_ago=0)  # published, but the asset is missing
        self.run_release()
        self.assertEqual(self.coord().get('phase'), 'verify', 'no completion while a required asset is missing')
        self.assertEqual(self.store.issue(REPO, number)['state'], 'open')
        notices = self.worker.state.db.load_notices(self.worker.state.name)
        self.assertIn('app.tar.gz', notices['release-assets:v1.3.0']['message'])
        self.publish_release('v1.3.0', assets=['app.tar.gz'], days_ago=0)  # the asset appears
        self.run_release()
        self.assertEqual(self.state(), {}, 'verification completes once the asset is present')
        self.assertEqual(self.store.issue(REPO, number)['state'], 'closed')

    def test_required_asset_template_substitutes_the_release_tag(self):
        self.worker.state.release_cfg['required_assets'] = ['autocontroller-{tag}.tar.gz', 'SHA256SUMS']
        self._feature_to_publish()
        self._push_tag()
        self.publish_release('v1.3.0', assets=['SHA256SUMS'], days_ago=0)  # the archive is still missing
        self.run_release()
        self.assertEqual(self.coord().get('phase'), 'verify', 'the per-tag archive is still expected')
        self.publish_release('v1.3.0', assets=['autocontroller-v1.3.0.tar.gz', 'SHA256SUMS'], days_ago=0)
        self.run_release()
        self.assertEqual(self.state(), {}, 'the substituted per-tag asset completes verification')

    def test_admitted_work_holds_the_tag_push_until_it_finishes(self):
        # Work admitted during approval and before the tag push holds it through the Kanban check, label or not.
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.run_release()
        self.run_release()
        self.approve(self.coord()['number'], 'v1.3.0', MAIN_A)
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'publish')
        admitted = self.store.add_issue(REPO, title='admitted during approval', body='', project=PROJECT,
                                        status='In Progress')
        self.run_release()
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'), 'no tag while the item is admitted')
        self.store.set_project_status(PROJECT, admitted, 'Done')
        self.run_release()
        self.assertEqual(self.tag_commit('v1.3.0'), MAIN_A)

    def test_verify_completes_through_one_iteration_while_unrelated_work_is_open(self):
        self._stub_gates()
        self._feature_to_publish()
        number = self.coord()['number']
        self._push_tag()
        self.publish_release('v1.3.0', assets=[], days_ago=0)  # published; nothing is required
        unrelated = self.store.add_issue(REPO, title='unrelated', body='', project=f'{OWNER}/7', status='In Progress')
        ai_before = self.ai_count()
        self.worker.one_iteration()
        self.assertEqual(self.ai_count(), ai_before, 'verification makes no AI call while work is open')
        self.assertEqual(self.store.issue(REPO, number)['state'], 'closed', 'the tagged coordinator closes')
        self.assertEqual(self.store.project_status(PROJECT, number), 'Done')
        self.assertEqual(self.state(), {})
        self.assertEqual(self.store.project_status(PROJECT, unrelated), 'In Progress', 'unrelated work is untouched')

    def test_verify_completes_through_one_iteration_while_quota_is_blocked_and_work_is_open(self):
        # The shared AI availability gate is closed. Verification is AI-free, so the tagged coordinator still closes.
        self._stub_gates()
        self._feature_to_publish()
        number = self.coord()['number']
        self._push_tag()
        self.publish_release('v1.3.0', assets=[], days_ago=0)
        unrelated = self.store.add_issue(REPO, title='unrelated', body='', project=f'{OWNER}/7', status='In Progress')
        ai_before = self.ai_count()
        with mock.patch.object(controller_state.WorkerState, 'quota_blocked', return_value=True):
            self.worker.one_iteration()
        self.assertEqual(self.ai_count(), ai_before, 'verification makes no AI call while quota is blocked')
        self.assertEqual(self.store.issue(REPO, number)['state'], 'closed', 'the tagged coordinator closes under a block')
        self.assertEqual(self.store.project_status(PROJECT, number), 'Done')
        self.assertEqual(self.store.project_status(PROJECT, unrelated), 'In Progress', 'unrelated work is untouched')

    def test_a_failing_verify_does_not_stop_development_selection_through_one_iteration(self):
        # The verify-only pass runs while work is open. A tag at the wrong commit is a ControllerError there;
        # it must be noticed and must not stop new development selection, nor close or move the coordinator.
        self._stub_gates_except_selection()
        self._feature_to_publish()
        number = self.coord()['number']
        self._push_tag()
        self.store.set_tag(REPO, 'v1.3.0', MAIN_B)              # the tag now points at another commit
        self.publish_release('v1.3.0', assets=[], days_ago=0)
        eligible = self.store.add_issue(REPO, title='next feature', body='', project=f'{OWNER}/7', status='Backlog')
        selections = []

        def scripted_selector(worker, prompt, kind, number, phase='code', timeout_seconds=None):
            # The OMO selection session: it answers with the eligible Issue, as a real selector would.
            if kind == 'selection':
                selections.append(prompt)
                return 0, f'AUTOCONTROLLER_SELECT_ISSUE #{eligible}\n'
            raise AssertionError(f'unexpected wrapper session {kind}')
        ai_before = self.ai_count()
        with mock.patch.object(controller_execution.Execution, 'run_wrapper', autospec=True, side_effect=scripted_selector):
            self.worker.one_iteration()
        self.assertEqual(len(selections), 1, 'development selection still runs while the verify fails')
        self.assertEqual(self.ai_count(), ai_before, 'no release decision call is made while work is open')
        self.assertEqual(self.coord().get('phase'), 'verify', 'the failed verify keeps the coordinator in verify')
        self.assertEqual(self.store.issue(REPO, number)['state'], 'open', 'the coordinator is not closed')
        self.assertEqual(self.store.project_status(PROJECT, eligible), 'In Progress', 'the selected Issue is started')
        notices = self.worker.state.db.load_notices(self.worker.state.name)
        self.assertIn('release verification failed; development continues', notices['release-verify']['message'])

    def _stub_gates_except_selection(self):
        # As _stub_gates, but the real selector runs (through a scripted run_wrapper) so a selection is observable.
        for owner, name, value in ((self.worker.checkout, 'checkout_neutral', True),
                            (self.worker, 'bootstrap_gate', False),
                            (self.worker.execution, 'memory_gate', None),
                            (self.worker.execution, 'ensure_unsafe_group_gone', None)):
            patcher = mock.patch.object(owner, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_qualify_and_approval_still_wait_while_unrelated_work_is_open(self):
        # Only verify may pass open work. qualify and approval have no open_work check of their own, so the
        # one_iteration gate is the only thing that holds them.
        self._stub_gates()
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()          # decision + version + prepare
        self.assertEqual(self.coord()['phase'], 'qualify')
        unrelated = self.store.add_issue(REPO, title='unrelated', body='', project=f'{OWNER}/7', status='In Progress')
        ai_before = self.ai_count()
        self.worker.one_iteration()
        self.assertEqual(self.coord()['phase'], 'qualify', 'qualify does not advance while work is open')
        self.assertEqual(self.mutations_to('issues/2/comments'), [], 'no approval request while work is open')
        self.assertEqual(self.ai_count(), ai_before, 'open work never reaches the release AI')
        # Work settles: approval may now run and posts its request.
        self.store.set_project_status(PROJECT, unrelated, 'Done')
        self.worker.one_iteration()
        self.assertEqual(self.coord()['phase'], 'approval')
        self.worker.one_iteration()  # the approval phase posts its request on the next pass
        self.assertIsNotNone(self.coord().get('request'), 'the approval request is posted once work is settled')

    def test_publish_phase_still_waits_while_unrelated_work_is_open(self):
        self._stub_gates()
        self._feature_to_publish()
        self.store.add_issue(REPO, title='unrelated', body='', project=f'{OWNER}/7', status='In Progress')
        ai_before = self.ai_count()
        self.worker.one_iteration()
        self.assertEqual(self.coord()['phase'], 'publish', 'only the verify phase may proceed past open work')
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'), 'no tag is pushed while work is open')
        self.assertEqual(self.ai_count(), ai_before, 'open work never reaches the release AI')

    # Issue #166: a pass that advances the coordinator returns the post-cycle delay, a wait on CI or the native
    # release returns the CI interval, and approval, reset and completed states return the idle interval.
    def test_feature_release_passes_poll_at_the_advancing_cadence_and_idle_while_awaiting_the_owner(self):
        self._stub_gates()
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        idle = self.worker.idle_poll_seconds()
        self.assertEqual(self.worker.one_iteration(), 15, 'decision and prepare: qualify is the next step')
        self.assertEqual(self.worker.one_iteration(), 15, 'qualify passes straight to approval')
        self.assertEqual(self.coord()['phase'], 'approval')
        self.assertEqual(self.worker.one_iteration(), idle, 'the pass that posts the request waits for the owner')
        self.assertEqual(self.worker.one_iteration(), idle, 'approval waiting stays at the idle interval')
        self.approve(self.coord()['number'], 'v1.3.0', MAIN_A)
        self.assertEqual(self.worker.one_iteration(), 15, 'approval observed: publish is the next step')
        self.assertEqual(self.worker.one_iteration(), 15, 'publish pushes the tag: verify is the next step')
        self.assertEqual(self.coord()['phase'], 'verify')
        self.assertEqual(self.worker.one_iteration(), 90, 'verify waits for the native release at the CI interval')
        self.publish_release('v1.3.0', days_ago=0)
        self.assertEqual(self.worker.one_iteration(), idle, 'completion clears the coordinator: idle again')
        self.assertEqual(self.state(), {})

    def test_technical_release_steps_advance_at_the_post_cycle_cadence(self):
        self._stub_gates()
        self._technical_baseline()
        self.ai_replies.append('MAINTENANCE')
        self.assertEqual(self.worker.one_iteration(), 15, 'decision and prepare: qualify is the next step')
        self.assertEqual(self.worker.one_iteration(), 15, 'technical qualify skips approval: publish is next')
        self.assertEqual(self.worker.one_iteration(), 15, 'publish pushes the patch tag: verify is next')
        self.assertEqual(self.tag_commit('v1.2.5'), MAIN_A)

    def test_waiting_on_candidate_ci_polls_at_the_ci_interval(self):
        self._stub_gates()
        self._technical_baseline()
        self.ai_replies.append('MAINTENANCE')
        self.assertEqual(self.worker.one_iteration(), 15, 'decision and prepare: qualify is the next step')
        self.store.add_push_run(REPO, MAIN_A, 'completed', 'failure')  # the newest required run failed: blocked, not waiting
        self.assertEqual(self.worker.one_iteration(), self.worker.idle_poll_seconds(), 'a failed required run waits at idle')
        self.assertEqual(self.coord()['phase'], 'qualify')
        self.store.add_push_run(REPO, MAIN_A, 'in_progress')          # the candidate's required run is still running
        self.assertEqual(self.worker.one_iteration(), 90, 'qualify waits for the required CI run')
        self.assertEqual(self.coord()['phase'], 'qualify')
        self.store.add_push_run(REPO, MAIN_A, 'completed', 'success')
        self.assertEqual(self.worker.one_iteration(), 15, 'green CI: qualify passes to publish')
        self.store.add_push_run(REPO, MAIN_A, 'in_progress')          # CI reruns before the publish recheck
        self.assertEqual(self.worker.one_iteration(), 90, 'publish waits for its CI recheck at the CI interval')
        self.assertEqual(self.coord()['phase'], 'publish')
        self.assertIsNone(self.store.tag(REPO, 'v1.2.5'), 'no tag is pushed while the recheck waits')

    def test_blocked_non_ci_wait_in_an_unchanged_phase_polls_at_the_idle_interval(self):
        # A disabled native workflow holds qualify for days; it is not a CI wait, so it must not poll at the CI cadence.
        self._stub_gates()
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.assertEqual(self.worker.one_iteration(), 15, 'decision and prepare: qualify is the next step')
        self.store.set_workflow(REPO, 'release.yml', state='disabled_manually')
        idle = self.worker.idle_poll_seconds()
        self.assertEqual(self.worker.one_iteration(), idle, 'a disabled workflow waits at the idle interval')
        self.assertEqual(self.coord()['phase'], 'qualify', 'the blocked wait does not advance or reset the coordinator')

    def test_main_moving_during_approval_resets_to_prepare_and_polls_at_the_idle_interval(self):
        self._stub_gates()
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        for _ in range(3):
            self.worker.one_iteration()                               # decision, qualify, request posted
        self.assertEqual(self.coord()['phase'], 'approval')
        idle = self.worker.idle_poll_seconds()
        self.set_main(MAIN_B)
        self.green_run(MAIN_B)
        self.assertEqual(self.worker.one_iteration(), idle, 'a reset back to prepare is not a forward step')
        self.assertEqual(self.coord()['candidate'], MAIN_B)
        self.assertEqual(self.coord()['phase'], 'qualify')

    # Issue #76: completion of a published release must be idempotent across crashes and API failures.
    def _to_published_verify(self):
        self._feature_to_publish()
        number = self.coord()['number']
        self._push_tag()
        self.publish_release('v1.3.0', days_ago=0)          # the native workflow published the release
        return number

    def _mark(self) -> int:
        return len(self.store.mutations())

    def _since(self, mark: int, fragment: str) -> list[list[str]]:
        """Mutations made after `mark` whose argv contains `fragment` (only this pass, not the whole run)."""
        return [m['argv'] for m in self.store.mutations()[mark:] if any(fragment in a for a in m['argv'])]

    def test_crash_after_issue_closed_before_board_and_persist_is_completed_without_reopening(self):
        number = self._to_published_verify()
        self.store.set_issue_state(REPO, number, 'closed', 'completed')   # the process died right after closing
        mark = self._mark()
        self.run_release()
        self.assertEqual(self._since(mark, 'state=open'), [], 'a coordinator closed as completed is never reopened')
        self.assertEqual(self.store.project_status(PROJECT, number), 'Done')
        self.assertEqual(self.store.issue(REPO, number)['state'], 'closed')
        self.assertEqual(self.state(), {})

    def test_crash_after_board_done_before_persist_is_completed_without_reopening_or_moving_the_board(self):
        number = self._to_published_verify()
        self.store.set_issue_state(REPO, number, 'closed', 'completed')
        self.store.set_project_status(PROJECT, number, 'Done')            # the board update landed, then the crash
        mark = self._mark()
        self.run_release()
        self.assertEqual(self._since(mark, 'state=open'), [], 'the Done coordinator is not reopened')
        self.assertEqual(self._since(mark, 'item-edit'), [], 'a Done coordinator is never moved back to In Progress')
        self.assertEqual(self.state(), {})

    def test_failed_board_update_keeps_completion_unpersisted_and_the_retry_does_not_reopen(self):
        number = self._to_published_verify()
        self.store.fail_next('item-edit', 1)
        with self.assertRaises(ctl.ControllerError):
            self.run_release()
        self.assertEqual(self.store.issue(REPO, number)['state'], 'closed', 'the issue is closed before the board write')
        self.assertEqual(self.coord().get('phase'), 'verify', 'completion is not persisted while the board is not Done')
        mark = self._mark()
        self.run_release()
        self.assertEqual(self._since(mark, 'state=open'), [], 'the retry never reopens the closed coordinator')
        self.assertEqual(self.store.project_status(PROJECT, number), 'Done')
        self.assertEqual(self.state(), {})

    def test_verify_before_the_release_is_published_never_admits_a_closed_coordinator(self):
        # The guard in coordinate_release: a verify pass that waits for the published release must not admit the
        # coordinator. Admission would reopen it and move its Done item back to In Progress.
        self._feature_to_publish()
        number = self.coord()['number']
        self._push_tag()                                                  # tag pushed; the release is not published
        self.store.set_issue_state(REPO, number, 'closed', 'completed')
        self.store.set_project_status(PROJECT, number, 'Done')
        mark = self._mark()
        self.run_release()
        self.assertEqual(self.coord().get('phase'), 'verify', 'the pass waits for the published release')
        self.assertEqual(self._since(mark, 'state=open'), [], 'verify never reopens a closed coordinator')
        self.assertEqual(self._since(mark, 'item-edit'), [], 'verify never moves the coordinator back to In Progress')
        self.assertEqual(self.store.issue(REPO, number)['state'], 'closed')
        self.publish_release('v1.3.0', days_ago=0)
        self.run_release()
        self.assertEqual(self._since(mark, 'state=open'), [], 'completion after publish does not reopen either')
        self.assertEqual(self.store.issue(REPO, number)['state_reason'], 'completed')
        self.assertEqual(self.store.project_status(PROJECT, number), 'Done')
        self.assertEqual(self.state(), {})

    def test_coordinator_closed_as_not_planned_is_reclosed_as_completed_without_reopening(self):
        number = self._to_published_verify()
        self.store.set_issue_state(REPO, number, 'closed', 'not_planned')
        mark = self._mark()
        self.run_release()
        self.assertEqual(self._since(mark, 'state=open'), [])
        self.assertEqual(len(self._since(mark, 'state_reason=completed')), 1)
        self.assertEqual(self.store.issue(REPO, number)['state_reason'], 'completed')
        self.assertEqual(self.state(), {})

    def test_absent_project_membership_is_readded_and_set_done_without_reopening_the_coordinator(self):
        number = self._to_published_verify()
        self.store.set_issue_state(REPO, number, 'closed', 'completed')
        self.store._txn(lambda d: d['projects'][PROJECT]['items'].pop(str(number)))   # not on the board any more
        mark = self._mark()
        self.run_release()
        self.assertEqual(self._since(mark, 'state=open'), [], 'membership is restored without reopening the issue')
        self.assertEqual(len(self._since(mark, 'item-add')), 1, 'the coordinator is added back to the Project')
        self.assertEqual(self.store.project_status(PROJECT, number), 'Done')
        self.assertEqual(self.state(), {})

    def test_board_without_a_done_column_keeps_completion_unpersisted_until_done_is_confirmed(self):
        number = self._to_published_verify()
        for name in ('done', 'completed', 'closed'):                       # set_status finds no terminal option
            self.worker.state.project.options.pop(name, None)
        self.run_release()
        self.assertEqual(self.store.issue(REPO, number)['state'], 'closed')
        self.assertEqual(self.store.project_status(PROJECT, number), 'In Progress', 'the board was not moved')
        self.assertEqual(self.coord().get('phase'), 'verify', 'no completion while the board is not confirmed Done')
        self.worker.state.project.options['done'] = 'OPT_7_3'
        self.run_release()
        self.assertEqual(self.store.project_status(PROJECT, number), 'Done')
        self.assertEqual(self.state(), {})


class ReleaseWorkflowRecovery(CoordinatorHarness):
    """Issue #193: a failed native release run admits one repair Issue; then the release resumes at the next free patch."""

    def _repairs(self, tag: str | None = None) -> list[dict]:
        return [i for i in self.store.read()['repos'][REPO]['issues'].values()
                if 'autocontroller-release-run' in i['body'] and (tag is None or f'tag={tag} ' in i['body'])]

    def _failed_feature_tag(self):
        """FEATURE v1.3.0 is pushed at MAIN_A and the coordinator is in verify."""
        ReleaseVerifyAndBlockerLabelScenario._feature_to_publish(self)
        ReleaseVerifyAndBlockerLabelScenario._push_tag(self)

    def _fail_run(self, tag: str, sha: str, run_id: int):
        """The native release run for the pushed tag fails; verify admits one repair and keeps the coordinator."""
        self.release_run(tag, sha, run_id=run_id)
        self.run_release()

    def _settle_repair(self, failed_tag: str, main_from: str, main_to: str, *, renovate: bool = False) -> int:
        """The repair merges (main moves) and its Project item is Done: verify steps back to prepare, pushing nothing.

        `renovate=True` moves main with a verified Renovate PR, which keeps a technical release eligible.
        """
        self.assertEqual(len(self._repairs(failed_tag)), 1)
        repair = self._repairs(failed_tag)[0]
        repair_pr = self.merged_pr(title=RENOVATE_TITLE if renovate else 'fix: release workflow', renovate=renovate)
        self.attribute_main(main_from, main_to, [repair_pr])
        self.green_run(main_to)
        self.store.set_project_status(PROJECT, repair['number'], 'Done')
        self.run_release()
        self.assertEqual((self.coord()['phase'], self.coord()['tag']), ('prepare', failed_tag), 'the failed tag is kept')
        return repair_pr

    def _resume_and_push(self, tag: str, sha: str):
        """From prepare: the recovered tag goes through FEATURE qualify, a fresh approval and publish, with no version call."""
        versions_before = sum(1 for _, title in self.ai_calls if title == 'version proposal')
        self.run_release()          # prepare: next free patch from the kept failed tag, regenerated notes
        self.assertEqual(sum(1 for _, title in self.ai_calls if title == 'version proposal'), versions_before,
                         'recovery takes the next free patch without asking for a version')
        self.assertEqual((self.coord()['phase'], self.coord()['tag']), ('qualify', tag))
        self.run_release()          # qualify: candidate CI passed, no product gate here
        self.run_release()          # approval request for this tag and SHA
        self.assertEqual(self.coord()['phase'], 'approval')
        self.assertIsNone(self.store.tag(REPO, tag), 'no tag before the owner approves the recovered SHA')
        self.approve(self.coord()['number'], tag, sha)
        self.run_release()          # approval observed
        self.run_release()          # publish pushes the annotated tag
        self.assertEqual(self.coord()['phase'], 'verify')
        self.assertEqual(self.tag_commit(tag), sha)

    def test_confirmed_failure_admits_one_repair_issue_that_survives_polls_and_restart(self):
        self._failed_feature_tag()
        self._fail_run('v1.3.0', MAIN_A, 7001)
        repairs = self._repairs('v1.3.0')
        self.assertEqual(len(repairs), 1, 'one repair Issue for the failed tag')
        self.assertIn('https://github.com/example-owner/app/actions/runs/7001', repairs[0]['body'])
        self.assertIn('release-blocker', [x['name'] for x in repairs[0]['labels']])
        self.assertEqual(self.store.project_status(PROJECT, repairs[0]['number']), 'Backlog', 'admitted as normal work')
        self.assertEqual((self.coord()['phase'], self.coord()['tag']), ('verify', 'v1.3.0'))
        self.assertEqual(self.store.issue(REPO, self.coord()['number'])['state'], 'open')
        self.run_release()
        self._restart_configured()
        self.run_release()          # a fresh worker over the same state sees the same failed run
        self.assertEqual(len(self.mutations_to('title=Release workflow failed')), 1, 'no duplicate repair POST')
        self.assertEqual(len(self._repairs('v1.3.0')), 1)
        self.assertEqual(self.coord()['phase'], 'verify')

    def test_main_moving_before_the_repair_settles_keeps_verify_and_a_rerun_success_completes_it(self):
        self._failed_feature_tag()
        unrelated = self.merged_pr(title='fix: unrelated', renovate=False)
        self.attribute_main(MAIN_A, MAIN_B, [unrelated])     # main moves, the repair is not merged or settled
        self.green_run(MAIN_B)
        self.release_run('v1.3.0', MAIN_A, run_id=7001)
        self.run_release()          # failure seen: repair admitted in Backlog, main moved to MAIN_B
        self.assertEqual(len(self._repairs('v1.3.0')), 1)
        self.assertEqual((self.coord()['phase'], self.coord()['tag']), ('verify', 'v1.3.0'),
                         'an unsettled repair keeps verify even though main moved')
        self.release_run('v1.3.0', MAIN_A, run_id=7002, conclusion='success')   # owner re-runs; success
        self.publish_release('v1.3.0', days_ago=0)
        self.run_release()
        self.assertEqual(self.state(), {}, 'the successful re-run completes verify normally')
        self.assertEqual(self.tag_commit('v1.3.0'), MAIN_A)
        self.assertEqual(self._repairs('v1.3.0')[0]['state'], 'open', 'the repair stays open until its own closure')

    def test_configured_target_version_that_failed_still_recovers_to_the_next_patch(self):
        self.worker.state.release_cfg['target_version'] = 'v1.3.0'     # a configured target naming the failed tag
        self._failed_feature_tag()
        self._fail_run('v1.3.0', MAIN_A, 7001)
        self._settle_repair('v1.3.0', MAIN_A, MAIN_B)
        self._resume_and_push('v1.3.1', MAIN_B)                   # the target is not re-chosen over the failed tag
        self.assertEqual(self.tag_commit('v1.3.0'), MAIN_A, 'the configured target never moves the failed tag')

    def test_pending_run_or_older_failure_superseded_by_a_newer_attempt_is_not_a_failure(self):
        self._failed_feature_tag()
        self.release_run('v1.3.0', MAIN_A, run_id=7001)
        self.release_run('v1.3.0', MAIN_A, run_id=7002, conclusion=None, status='in_progress')
        self.run_release()
        self.run_release()
        self.assertEqual(self._repairs(), [], 'a pending or superseded run admits no repair')
        self.assertEqual(self.mutations_to('title=Release workflow failed'), [])
        self.assertEqual((self.coord()['phase'], self.coord()['tag']), ('verify', 'v1.3.0'))
        self.assertEqual(self.tag_commit('v1.3.0'), MAIN_A)

    def test_unreadable_release_run_listing_is_not_a_failure_and_verify_keeps_waiting(self):
        self._failed_feature_tag()
        self.release_run('v1.3.0', MAIN_A, run_id=7001)     # would be a confirmed failure if it were readable
        real = controller_github.command

        def unreadable(argv, **kwargs):
            if any('actions/workflows/release.yml/runs' in a for a in argv):
                raise ctl.ControllerError('Command rc=1: gh: Server Error (HTTP 500)')
            return real(argv, **kwargs)

        with mock.patch.object(controller_github, 'command', side_effect=unreadable):
            self.run_release()
        self.assertEqual(self._repairs(), [], 'an unreadable listing creates no repair Issue')
        self.assertEqual((self.coord()['phase'], self.coord()['tag']), ('verify', 'v1.3.0'))
        self.assertEqual(self.tag_commit('v1.3.0'), MAIN_A)

    def test_merged_repair_resumes_at_the_next_free_patch_with_fresh_notes_and_approval(self):
        self._failed_feature_tag()
        self._fail_run('v1.3.0', MAIN_A, 7001)
        repair_pr = self._settle_repair('v1.3.0', MAIN_A, MAIN_B)
        self._resume_and_push('v1.3.1', MAIN_B)
        notes = self.coord()['notes']
        self.assertIn('compare/v1.2.4...v1.3.1', notes, 'the notes compare from the last published release')
        self.assertIn(f'#{repair_pr}', notes, 'the merged repair is in the notes scope')
        self.assertNotIn('v1.3.0', notes, 'the failed tag is not reused in the notes')
        self.assertEqual(len(self.notes_calls()), 2, 'notes are regenerated once for the recovered tag')
        self.assertEqual(self.coord()['type'], 'FEATURE', 'classification is preserved')
        self.publish_release('v1.3.1', days_ago=0)
        self.run_release()
        self.assertEqual(self.state(), {}, 'the recovered release completes')
        self.assertEqual(self.tag_commit('v1.3.0'), MAIN_A, 'the failed tag is never moved')
        self.assertEqual(len(self._repairs()), 1, 'no duplicate repair Issue')

    def test_repeated_failure_of_the_recovered_tag_moves_to_the_next_patch_without_duplicates(self):
        self._failed_feature_tag()
        self._fail_run('v1.3.0', MAIN_A, 7001)
        self._settle_repair('v1.3.0', MAIN_A, MAIN_B)
        self._resume_and_push('v1.3.1', MAIN_B)
        self._fail_run('v1.3.1', MAIN_B, 7101)
        self.assertEqual(len(self._repairs('v1.3.1')), 1, 'the recovered tag gets its own single repair')
        self._settle_repair('v1.3.1', MAIN_B, MAIN_C)
        self._resume_and_push('v1.3.2', MAIN_C)
        self.publish_release('v1.3.2', days_ago=0)
        self.run_release()
        self.assertEqual(self.state(), {})
        self.assertEqual([self.tag_commit(t) for t in ('v1.3.0', 'v1.3.1', 'v1.3.2')], [MAIN_A, MAIN_B, MAIN_C],
                         'every failed tag stays where it was; the next free patch carries the fix')
        self.assertEqual(len(self.mutations_to('title=Release workflow failed')), 2, 'one repair Issue per failed tag')

    def test_technical_failure_recovers_to_the_next_patch_at_the_moved_main_without_a_version_call(self):
        self._technical_baseline(renovate_prs=3)
        self._publish_patch('MAINTENANCE')                       # v1.2.5 pushed at MAIN_A
        self.assertEqual((self.coord()['phase'], self.coord()['tag']), ('verify', 'v1.2.5'))
        self._fail_run('v1.2.5', MAIN_A, 7001)
        self.assertEqual(len(self._repairs('v1.2.5')), 1, 'one repair Issue for the failed technical tag')
        self._settle_repair('v1.2.5', MAIN_A, MAIN_B, renovate=True)
        versions_before = sum(1 for _, title in self.ai_calls if title == 'version proposal')
        # Technical types re-decide when main moves (existing rule, refresh_technical_type): one decision reply.
        self.ai_replies.append('MAINTENANCE')
        self.run_release()          # prepare: the technical choice is the failed tag; recovery moves to v1.2.6
        self.run_release()          # qualify: technical types skip product qualification
        self.run_release()          # publish: no approval step exists for a technical release
        self.assertEqual(sum(1 for _, title in self.ai_calls if title == 'version proposal'), versions_before,
                         'recovery takes the next free patch without asking for a version')
        self.assertEqual(self.tag_commit('v1.2.6'), MAIN_B, 'the next free patch is pushed at the moved main')
        self.assertEqual(self.tag_commit('v1.2.5'), MAIN_A, 'the failed technical tag is never moved')
        self.assertEqual(len(self._repairs('v1.2.5')), 1, 'still exactly one repair Issue for v1.2.5')
        self.assertEqual(self.coord().get('type'), 'MAINTENANCE', 'classification is preserved')


class ReleaseDefaultAndValidation(CoordinatorHarness):
    """Release is enabled by default; only an explicit boolean false opts out. Malformed values are refused."""

    def _worker_with(self, release):
        cfg = dict(self.worker.state.cfg)
        if release is ...:
            cfg.pop('release', None)
        else:
            cfg['release'] = release
        w = controller_worker.ProjectWorker(cfg, self.worker.state.global_cfg, threading.Event(), threading.Lock())
        self.addCleanup(_close_worker, w)
        return w

    def test_absent_release_object_and_absent_enabled_key_are_enabled(self):
        self.assertTrue(self._worker_with(...).release.release_enabled(), 'no release object means enabled')
        self.assertTrue(self._worker_with({'workflow': 'release.yml'}).release.release_enabled(),
                        'a release object without enabled means enabled')
        self.assertTrue(self._worker_with({'enabled': True}).release.release_enabled())

    def test_explicit_false_opts_out_and_makes_no_github_calls(self):
        worker = self._worker_with({'enabled': False})
        self.assertFalse(worker.release.release_enabled())
        with mock.patch.object(controller_github, 'gh_json', side_effect=AssertionError('no GitHub call')), \
             mock.patch.object(controller_github, 'gh_api_pages', side_effect=AssertionError('no GitHub call')):
            worker.release.release_step([], ai_allowed=True)

    def test_own_repository_without_a_release_object_validates_with_the_default_label(self):
        # The controller's own repository has release enabled by default; with no release object the default
        # canonical blocker label applies, so the config is accepted.
        own = {'name': 'controller', 'repo': 'example-owner/controller', 'directory': '/home/example/repositories/controller',
               'project_owner': 'example-owner', 'project_number': 1}
        ctl.validate_config({'projects': [dict(own)], 'update_repository': 'example-owner/controller'})

    def test_validation_accepts_absent_release_and_rejects_malformed_values(self):
        base = {'name': 'demo', 'repo': 'example-owner/demo', 'directory': '/home/example/repositories/demo',
                'project_owner': 'example-owner', 'project_number': 1}
        ctl.validate_config({'projects': [dict(base)]})
        ctl.validate_config({'projects': [dict(base, release={'enabled': True})]})
        with self.assertRaises(ctl.ControllerError):
            ctl.validate_config({'projects': [dict(base, release={'enabled': 'yes'})]})
        with self.assertRaises(ctl.ControllerError):
            ctl.validate_config({'projects': [dict(base, release=['enabled'])]})
        with self.assertRaises(ctl.ControllerError):
            ctl.validate_config({'projects': [dict(base, release={'workflow': '../evil.yml'})]})


class ReleaseWorkflowReadiness(CoordinatorHarness):
    """A due release waits for a ready native release workflow. Definitive breakage admits ONE repair Issue;
    transient or unreadable answers only wait. No tag or approval request is ever made without readiness."""

    def setUp(self):
        super().setUp()
        # one_iteration reads the checkout branch: a real neutral checkout on main, as in production.
        subprocess.run(['git', '-c', 'init.defaultBranch=main', 'init', '-q', str(self.checkout)], check=True)
        subprocess.run(['git', '-C', str(self.checkout), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                        'commit', '-q', '--allow-empty', '-m', 'init'], check=True)

    def _due_feature(self):
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])

    def _repairs(self):
        return [i for i in self.store.read()['repos'][REPO]['issues'].values()
                if 'autocontroller-release-workflow' in i['body']]

    def _assert_blocked_without_release_writes(self):
        self.assertFalse(self.store.read()['repos'][REPO].get('dispatches'))
        self.assertIsNone(self.coord().get('number'), 'no coordinator Issue is created')
        writes = [a for a in self.mutations_to('issues/') if a[1] != 'project']
        self.assertEqual(writes, [], 'no coordinator or approval write (repair Issue POSTs are checked separately)')
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'), 'no tag is pushed')

    def _restart_worker(self):
        w = controller_worker.ProjectWorker(self.worker.state.cfg, self.worker.state.global_cfg, threading.Event(), threading.Lock())
        self.addCleanup(_close_worker, w)
        return w

    def test_compatible_workflow_lets_the_release_proceed_without_a_repair(self):
        self._due_feature()
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'qualify', 'release proceeds as before')
        self.assertEqual(self._repairs(), [], 'a compatible workflow never creates a repair Issue')
        self.assertEqual(self.mutations_to('actions/workflows'), [], 'the workflow is never written')

    def test_repair_issue_creates_the_missing_blocker_label_before_it_carries_it(self):
        # The release path no longer provisions the label, so the repair Issue that carries it must.
        self.store.set_labels(REPO, ())
        self._due_feature()
        self.store.set_workflow(REPO, 'release.yml', removed=True)
        self.run_release()
        self.assertEqual(self.store.read()['repos'][REPO]['labels'], ['release-blocker'], 'the label is created')
        repairs = self._repairs()
        self.assertEqual(len(repairs), 1, 'one repair Issue')
        self.assertEqual([x['name'] for x in repairs[0]['labels']], ['release-blocker'])

    def test_look_alike_blocker_label_stops_the_repair_without_creating_an_issue(self):
        # A look-alike label fails closed before the POST: no repair Issue, and the look-alike is never edited.
        self.store.set_labels(REPO, ('Release-Blocker',))
        self._due_feature()
        self.store.set_workflow(REPO, 'release.yml', removed=True)
        # The refusal is a ControllerError that reaches the worker loop, which backs off and retries.
        with self.assertRaises(ctl.ControllerError):
            self.run_release()
        self.assertEqual(self._repairs(), [], 'no repair Issue is created without the exact label')
        self.assertEqual(self.store.read()['repos'][REPO]['labels'], ['Release-Blocker'], 'the look-alike is untouched')
        self.assertEqual(self.label_creates(), [], 'the look-alike is never created')
        self.assertEqual(self.coord().get('number'), None, 'no coordinator Issue is created')

    def test_missing_workflow_admits_one_repair_and_never_creates_a_coordinator(self):
        self._due_feature()
        self.store.set_workflow(REPO, 'release.yml', removed=True)
        for _ in range(3):
            self.run_release()
        self._assert_blocked_without_release_writes()
        repairs = self._repairs()
        self.assertEqual(len(repairs), 1, 'exactly one repair Issue across repeated polls')
        self.assertEqual([x['name'] for x in repairs[0]['labels']], ['release-blocker'])
        project_items = self.store.read()['projects'][PROJECT]['items']
        self.assertIn(str(repairs[0]['number']), project_items, 'the repair Issue is admitted to the Project')

    def test_restart_keeps_exactly_one_repair_issue(self):
        self._due_feature()
        self.store.set_workflow(REPO, 'release.yml', removed=True)
        self.run_release()
        self.worker = self._restart_worker()
        self.run_release()
        self.worker = self._restart_worker()
        self.run_release()
        self.assertEqual(len(self._repairs()), 1, 'a restart reuses the same repair Issue by marker')

    def test_lost_repair_post_reply_does_not_duplicate(self):
        self._due_feature()
        self.store.set_workflow(REPO, 'release.yml', removed=True)
        self.store.lose_response_for('repos/example-owner/app/issues')
        # The POST commits, its reply is lost: the poll fails closed on that pass, then the next one adopts the Issue.
        with self.assertRaises(ctl.ControllerError):
            self.run_release()
        self.run_release()
        self.assertEqual(len(self._repairs()), 1, 'the retry adopts the Issue by marker, not a second POST')

    def test_invalid_release_workflow_filename_is_a_config_error_with_no_repair_issue(self):
        self._due_feature()
        self.worker.state.release_cfg['workflow'] = '../evil.yml'
        with self.assertRaises(ctl.ControllerError):
            self.run_release()
        self.assertEqual(self._repairs(), [], 'a config error never opens a repository repair Issue')

    def test_disabled_workflow_creates_no_repair_issue_and_release_waits(self):
        self._due_feature()
        self.store.set_workflow(REPO, 'release.yml', state='disabled_manually')
        for _ in range(3):
            self.run_release()
        self._assert_blocked_without_release_writes()
        self.assertEqual(self._repairs(), [], 'a disabled workflow is an owner setting: no repair Issue')

    def test_disabled_workflow_releases_automatically_once_it_is_active_again(self):
        self._due_feature()
        self.store.set_workflow(REPO, 'release.yml', state='disabled_manually')
        self.run_release()
        self._assert_blocked_without_release_writes()
        self.store.set_workflow(REPO, 'release.yml', state='active')
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'qualify', 'release proceeds without any manual unblocking')
        self.assertEqual(self._repairs(), [], 'no repair Issue was ever needed')

    # Finding 6: legacy "disabled release workflow" repair Issues (pre-#92 builds) are closed by the gate once the
    # workflow is ready or disabled. Only an exact marker + controller author + legacy disabled line matches.
    LEGACY_DISABLED_LINE = 'AUTOCONTROLLER_BLOCKED: release workflow disabled in repository settings'

    def _legacy_parked_for(self, n):
        """The parked copy of this Issue, as the storage import leaves it: an owned=0 task plus its retry entry."""
        parked = {'kind': 'issue', 'number': n, 'url': f'https://github.com/{REPO}/issues/{n}', 'phase': 'code',
                  'started': 1.0, 'review_feedback': 'old'}
        cdb.seed_parked(self.worker, parked)
        cdb.seed_retry(self.worker, f'issue:{n}', {'failures': 1, 'until': 0, 'reason': 'blocked: waiting'})  # as the importer stores a held entry

    def test_one_iteration_closes_the_legacy_disabled_hold_before_any_agent_run(self):
        """Finding 6 production path: the legacy Issue is closed by the one_iteration migration step, not by the
        release gate (which open work never reaches). No agent run, the parked record drops, other work proceeds."""
        self._due_feature()
        n = self._legacy_disabled_issue()           # release-blocker, controller author, Backlog on the Project
        self._legacy_parked_for(n)
        self.store.set_workflow(REPO, 'release.yml', state='disabled_manually')
        runs = []
        with mock.patch.object(controller_execution.Execution, 'run_wrapper', autospec=True,
                               side_effect=lambda *a, **k: runs.append(a) or (0, '')):
            self.worker.one_iteration()
        self.assertTrue(self._issue_closed(n), 'the legacy hold is closed in the one_iteration pass')
        self.assertEqual(self.store.project_status(PROJECT, n), 'Done')
        self.assertEqual(runs, [], 'no agent run is dispatched for the closed hold')
        self.assertFalse(cdb.read_checkpoint(self.worker), 'the restored checkpoint is dropped')
        self.assertNotIn(f'issue:{n}', cdb.read_retries(self.worker),
                         'the parked record goes with the closed Issue')
        self.assertTrue(cdb.read_runtime(self.worker).get('legacy_workflow_reconciled'))
        closes = [a for a in self.store.mutation_argvs(['gh', 'issue', 'close']) if str(n) in a]
        self.assertEqual(len(closes), 1, 'closed exactly once')
        self.assertEqual(closes[0][closes[0].index('--reason') + 1], 'completed', 'closed with reason completed')
        self.assertEqual(len(self.store.read()['repos'][REPO]['comments'].get(str(n), [])), 1,
                         'one fixed comment explains the closure')

    def test_quota_blocked_pass_reads_only_the_renovate_list_even_with_a_legacy_issue(self):
        # The step runs after the quota gate. A blocked pass reads only the open PR list (AI-free Renovate merges, #230).
        self._due_feature()
        self._legacy_disabled_issue()
        self.store.set_workflow(REPO, 'release.yml', state='disabled_manually')
        calls = []
        real_command = controller_github.command

        def counting_command(argv, **kwargs):
            if argv[:1] == ['gh']:
                calls.append(list(argv))
            return real_command(argv, **kwargs)
        with mock.patch.object(controller_state.WorkerState, 'quota_blocked', return_value=True), \
                mock.patch.object(controller_github, 'command', side_effect=counting_command), \
                mock.patch.object(controller_execution.Execution, 'run_wrapper', autospec=True,
                                  side_effect=AssertionError('no agent run on a blocked pass')):
            self.worker.one_iteration()
        self.assertEqual([[a for a in c if a.startswith('repos/')] for c in calls],
                         [[f'repos/{REPO}/pulls?state=open&per_page=100']], 'no legacy listing and no other call')
        self.assertFalse(cdb.read_runtime(self.worker).get('legacy_workflow_reconciled'),
                         'the step did not run, so no completion flag is written')

    def test_restored_legacy_checkpoint_for_a_closed_issue_is_dropped_without_a_paid_run(self):
        # B1 liveness: the reconcile closes the Issue before the legacy_restored check, which then drops the
        # checkpoint in the same pass, with no agent run.
        self._due_feature()
        n = self._legacy_disabled_issue()
        self._legacy_parked_for(n)
        self.store.set_workflow(REPO, 'release.yml', state='disabled_manually')
        runs = []
        with mock.patch.object(controller_execution.Execution, 'run_wrapper', autospec=True,
                               side_effect=lambda *a, **k: runs.append(a) or (0, '')):
            self.worker.one_iteration()
        self.assertTrue(self._issue_closed(n))
        self.assertEqual(runs, [], 'the restored checkpoint is dropped without a paid run')
        self.assertFalse(cdb.read_checkpoint(self.worker), 'the restored checkpoint is gone')

    def test_legacy_reconciliation_runs_even_when_release_is_disabled(self):
        # A legacy Issue is a selectable Backlog item whether or not release is enabled: the step must not depend
        # on release_cfg.enabled.
        self._due_feature()
        n = self._legacy_disabled_issue()
        self.worker.state.release_cfg['enabled'] = False
        with mock.patch.object(controller_execution.Execution, 'run_wrapper', autospec=True, return_value=(0, '')):
            self.worker.one_iteration()
        self.assertTrue(self._issue_closed(n), 'the legacy hold is closed even with release disabled')

    def test_completed_legacy_reconciliation_is_not_repeated_on_the_next_pass(self):
        self._due_feature()
        self._legacy_disabled_issue()
        with mock.patch.object(controller_execution.Execution, 'run_wrapper', autospec=True, return_value=(0, '')):
            self.worker.one_iteration()
        calls = []
        real = controller_github.gh_api_pages

        def counting(path, *a, **k):
            calls.append(path)
            return real(path, *a, **k)
        with mock.patch.object(controller_github, 'gh_api_pages', side_effect=counting), \
                mock.patch.object(controller_execution.Execution, 'run_wrapper', autospec=True, return_value=(0, '')):
            self.worker.one_iteration()
        self.assertFalse([p for p in calls if 'creator=' in p and 'release-blocker' in p],
                         'a completed reconciliation makes no legacy listing call on later passes')

    def test_failed_legacy_close_admits_nothing_and_the_next_pass_completes_it(self):
        self._due_feature()
        n = self._legacy_disabled_issue()
        self._legacy_parked_for(n)
        self.store.set_workflow(REPO, 'release.yml', state='disabled_manually')
        self.store.fail_next('issue close %d' % n)      # the first close attempt fails
        runs = []
        with mock.patch.object(controller_execution.Execution, 'run_wrapper', autospec=True,
                               side_effect=lambda *a, **k: runs.append(a) or (0, '')):
            with self.assertRaises(ctl.ControllerError):
                self.worker.one_iteration()
            self.assertFalse(cdb.read_runtime(self.worker).get('legacy_workflow_reconciled'),
                             'no completion flag after a failed close')
            self.assertFalse(self._issue_closed(n))
            self.assertEqual(self.store.project_status(PROJECT, n), 'Done',
                             'Done is set before the close, so a failed close is still retried')
            self.assertEqual(runs, [], 'a failed reconciliation admits no agent run and no selection')
            self.worker.one_iteration()
        self.assertTrue(self._issue_closed(n), 'the next pass completes the reconciliation')
        self.assertEqual(runs, [], 'still no agent run once it is closed')
        self.assertTrue(cdb.read_runtime(self.worker).get('legacy_workflow_reconciled'))

    def _legacy_disabled_issue(self, *, author=None, body_line=None, title='Release workflow needs repair'):
        marker = controller_release_workflow.ReleaseWorkflow.RELEASE_WORKFLOW_MARKER.format(wf='release.yml')
        body = (f"{marker}\nRelease is paused. The native release workflow `.github/workflows/release.yml` is "
                f"disabled. This is fixed by the repository owner re-enabling it.\n"
                f"{self.LEGACY_DISABLED_LINE if body_line is None else body_line}")
        return self.store.add_issue(REPO, title=title, body=body, project=PROJECT, status='Backlog',
                                    author=author or dict(VIEWER), labels=('release-blocker',))

    def _issue_closed(self, n):
        return self.store.issue(REPO, n)['state'] == 'closed'

    def test_settled_marker_on_a_closed_issue_is_released_and_the_project_moves_on(self):
        # M1: a settled wrapper marker must not keep a checkpoint for a closed Issue alive forever. The wrapper's
        # release (stubbed here, deleting the marker as the wrapper does) runs, then the checkpoint is dropped.
        self._due_feature()
        n = self.store.add_issue(REPO, title='feat: closed by hand', body='x', project=PROJECT, status='In Progress')
        self.store.set_issue_state(REPO, n, 'closed')
        cdb.seed_checkpoint(self.worker, {'kind': 'issue', 'number': n, 'url': f'https://github.com/{REPO}/issues/{n}',
                                                  'phase': 'code', 'started': 1.0})
        cdb.seed_marker(self.worker.state.state_home,self.worker.state.name,{'status': 'settled', 'session_id': 'ses-1', 'settled_message': 'msg-1'})
        released = []

        def release(worker, **kwargs):
            released.append(True)
            cdb.release_marker(worker.state.state_home,worker.state.name)
            return True
        runs = []
        with mock.patch.object(controller_execution.Execution, 'observe_pending',
                               return_value={'state': 'settled', 'evidence': [], 'text': ''}), \
                mock.patch.object(controller_execution.Execution, 'release_settled', autospec=True, side_effect=release), \
                mock.patch.object(controller_execution.Execution, 'run_wrapper', autospec=True,
                                  side_effect=lambda *a, **k: runs.append(a) or (0, '')):
            self.worker.one_iteration()
        self.assertEqual(released, [True], 'the settled marker is released through the wrapper once')
        self.assertFalse(cdb.read_checkpoint(self.worker), 'the checkpoint for the closed Issue is dropped')
        self.assertEqual(runs, [], 'no paid run')

    def _closed_hand_issue_with_checkpoint(self):
        self._due_feature()
        n = self.store.add_issue(REPO, title='feat: closed by hand', body='x', project=PROJECT, status='In Progress')
        self.store.set_issue_state(REPO, n, 'closed')
        cdb.seed_checkpoint(self.worker, {'kind': 'issue', 'number': n, 'url': f'https://github.com/{REPO}/issues/{n}',
                                                  'phase': 'code', 'started': 1.0})
        return n

    def test_refused_settled_release_on_a_closed_issue_backs_off(self):
        # Item 1: a refused release records a backoff (no 15 s polling) and an accurate notice. The backoff holds on
        # the next pass too: a persistent settled observation makes exactly one --release-settled call in two passes.
        n = self._closed_hand_issue_with_checkpoint()
        cdb.seed_marker(self.worker.state.state_home,self.worker.state.name,{'status': 'settled', 'session_id': 'ses-1', 'settled_message': 'msg-1'})
        releases = []
        real_command = controller_github.command

        def refuse_only_the_release(argv, **kwargs):
            if '--release-settled' in argv:
                releases.append(argv)
                raise ctl.ControllerError('root changed')
            return real_command(argv, **kwargs)
        with mock.patch.object(controller_execution.Execution, 'observe_pending',
                               return_value={'state': 'settled', 'evidence': [], 'text': ''}), \
                mock.patch.object(controller_github, 'command', side_effect=refuse_only_the_release), \
                mock.patch.object(controller_execution.Execution, 'retire_root', autospec=True,
                                  side_effect=AssertionError('a settled marker is never retired')), \
                mock.patch.object(controller_execution.Execution, 'run_wrapper', autospec=True,
                                  side_effect=AssertionError('no run on a refused release')):
            self.worker.one_iteration()
            self.worker.one_iteration()
        self.assertEqual(len(releases), 1, 'the refused release is attempted once while its backoff holds')
        entry = self.worker.state.retry_map().get(f'issue:{n}', {})
        self.assertGreater(float(entry.get('until', 0)), time.time() + 800, 'a retry is recorded with backoff')
        self.assertTrue(self.worker.state.has_marker(), 'the refused marker is kept')
        notices = self.worker.state.db.load_notices(self.worker.state.name)
        self.assertIn('backing off before the next attempt', notices['settled-release']['message'])
        self.assertNotIn('reconciling in the same root session', notices['settled-release']['message'])

    def test_stopped_marker_on_a_closed_issue_is_retired_and_the_checkpoint_dropped(self):
        # Item 3: a positively stopped root is retired through the wrapper; then the checkpoint drops with no paid run.
        self._closed_hand_issue_with_checkpoint()
        cdb.seed_marker(self.worker.state.state_home,self.worker.state.name,{'status': 'running', 'session_id': 'ses-1'})
        retired = []
        with mock.patch.object(controller_execution.Execution, 'observe_pending',
                               return_value={'state': 'stopped', 'evidence': [], 'text': ''}), \
                mock.patch.object(controller_execution.Execution, 'retire_root', autospec=True,
                                  side_effect=lambda w: (retired.append(True), cdb.release_marker(w.state.state_home,w.state.name))), \
                mock.patch.object(controller_execution.Execution, 'release_settled', autospec=True,
                                  side_effect=AssertionError('a stopped marker is never settled-released')), \
                mock.patch.object(controller_execution.Execution, 'run_wrapper', autospec=True,
                                  side_effect=AssertionError('no paid run')):
            self.worker.one_iteration()
        self.assertEqual(retired, [True], 'the stopped root is retired once')
        self.assertFalse(self.worker.state.has_marker(), 'no marker remains')
        self.assertFalse(cdb.read_checkpoint(self.worker), 'the checkpoint is dropped')

    def test_stopped_marker_retire_failure_keeps_the_marker_and_backs_off(self):
        # Item 3 failure path: a refused retirement keeps the marker and records a backoff.
        n = self._closed_hand_issue_with_checkpoint()
        cdb.seed_marker(self.worker.state.state_home,self.worker.state.name,{'status': 'running', 'session_id': 'ses-1'})
        with mock.patch.object(controller_execution.Execution, 'observe_pending',
                               return_value={'state': 'stopped', 'evidence': [], 'text': ''}), \
                mock.patch.object(controller_execution.Execution, 'retire_root', autospec=True,
                                  side_effect=ctl.ControllerError('sessions still active')), \
                mock.patch.object(controller_execution.Execution, 'run_wrapper', autospec=True,
                                  side_effect=AssertionError('no paid run')):
            self.worker.one_iteration()
        self.assertTrue(self.worker.state.has_marker(), 'the marker is kept when retirement is refused')
        self.assertGreater(float(self.worker.state.retry_map().get(f'issue:{n}', {}).get('until', 0)), time.time() + 800)

    def test_stopped_marker_is_never_settled_released_by_the_settled_guard(self):
        # Item 2: the settled_pending() guard. A stopped marker (status running) is not a settled marker, so
        # release_settled must never be called. Dropping the guard makes this test fail.
        self._closed_hand_issue_with_checkpoint()
        cdb.seed_marker(self.worker.state.state_home,self.worker.state.name,{'status': 'running', 'session_id': 'ses-1'})
        with mock.patch.object(controller_execution.Execution, 'observe_pending',
                               return_value={'state': 'stopped', 'evidence': [], 'text': ''}), \
                mock.patch.object(controller_execution.Execution, 'retire_root', autospec=True, return_value=None), \
                mock.patch.object(controller_execution.Execution, 'release_settled', autospec=True,
                                  side_effect=AssertionError('release_settled must not run for a stopped marker')):
            self.worker.one_iteration()

    def test_session_bearing_unstarted_marker_on_a_closed_issue_is_cleared_through_the_wrapper(self):
        # Item 2 (#99): an unstarted marker that names a session is cleared by the wrapper's verified path. The
        # checkpoint then drops with no paid run. Retirement is for stopped roots only, so retire_root never runs.
        self._closed_hand_issue_with_checkpoint()
        cdb.seed_marker(self.worker.state.state_home,self.worker.state.name,{'status': 'starting', 'session_id': 'ses-1', 'title': 'x'})
        cleared = []
        real_command = controller_github.command

        def clear_as_the_wrapper_does(argv, **kwargs):
            if '--clear-unstarted' in argv:
                cleared.append(argv)
                cdb.release_marker(self.worker.state.state_home,self.worker.state.name)
                return ''
            return real_command(argv, **kwargs)
        with mock.patch.object(controller_execution.Execution, 'observe_pending',
                               return_value={'state': 'unstarted', 'evidence': [], 'text': ''}), \
                mock.patch.object(controller_github, 'command', side_effect=clear_as_the_wrapper_does), \
                mock.patch.object(controller_execution.Execution, 'retire_root', autospec=True,
                                  side_effect=AssertionError('an unstarted marker is never retired')), \
                mock.patch.object(controller_execution.Execution, 'run_wrapper', autospec=True,
                                  side_effect=AssertionError('no paid run')):
            self.worker.one_iteration()
        self.assertEqual(len(cleared), 1, 'the wrapper clears the marker once')
        self.assertFalse(self.worker.state.has_marker())
        self.assertFalse(cdb.read_checkpoint(self.worker), 'the checkpoint for the closed Issue is dropped')

    def test_refused_unstarted_clear_on_a_closed_issue_keeps_the_marker_and_backs_off(self):
        n = self._closed_hand_issue_with_checkpoint()
        cdb.seed_marker(self.worker.state.state_home,self.worker.state.name,{'status': 'starting', 'session_id': 'ses-1', 'title': 'x'})
        attempts = []
        real_command = controller_github.command

        def refuse_the_clear(argv, **kwargs):
            if '--clear-unstarted' in argv:
                attempts.append(argv)
                raise ctl.ControllerError('Session may exist; refusing marker removal')
            return real_command(argv, **kwargs)
        with mock.patch.object(controller_execution.Execution, 'observe_pending',
                               return_value={'state': 'unstarted', 'evidence': [], 'text': ''}), \
                mock.patch.object(controller_github, 'command', side_effect=refuse_the_clear), \
                mock.patch.object(controller_execution.Execution, 'run_wrapper', autospec=True,
                                  side_effect=AssertionError('no paid run on a refused clear')):
            self.worker.one_iteration()
        self.assertEqual(len(attempts), 1, 'the wrapper clear is attempted once and refused')
        self.assertTrue(self.worker.state.has_marker(), 'the refused marker is kept')
        self.assertGreater(float(self.worker.state.retry_map().get(f'issue:{n}', {}).get('until', 0)), time.time() + 800)

    def test_active_marker_on_a_closed_issue_is_never_released(self):
        # M1 guard: only a settled marker is released. An active marker stops the pass before any release.
        self._due_feature()
        n = self.store.add_issue(REPO, title='feat: closed by hand', body='x', project=PROJECT, status='In Progress')
        self.store.set_issue_state(REPO, n, 'closed')
        cdb.seed_checkpoint(self.worker, {'kind': 'issue', 'number': n, 'url': f'https://github.com/{REPO}/issues/{n}',
                                                  'phase': 'code', 'started': 1.0})
        cdb.seed_marker(self.worker.state.state_home,self.worker.state.name,{'status': 'running', 'session_id': 'ses-1'})
        with mock.patch.object(controller_execution.Execution, 'observe_pending',
                               return_value={'state': 'active', 'evidence': [], 'text': ''}), \
                mock.patch.object(controller_execution.Execution, 'release_settled', autospec=True,
                                  side_effect=AssertionError('an active marker is never released')):
            self.worker.one_iteration()
        self.assertTrue(self.worker.state.has_marker())
        self.assertTrue(cdb.read_checkpoint(self.worker))

    def _identity_issue(self, body, *, author=None, title='Release workflow needs repair'):
        return self.store.add_issue(REPO, title=title, body=body, project=PROJECT, status='Backlog',
                                    author=author or dict(VIEWER), labels=('release-blocker',))

    def _legacy_body(self, *, wf='release.yml', marker_first=True, legacy_line=True):
        marker = controller_release_workflow.ReleaseWorkflow.RELEASE_WORKFLOW_MARKER.format(wf=wf)
        text = ['Release is paused. The native release workflow is disabled.']
        if legacy_line:
            text.append(self.LEGACY_DISABLED_LINE)
        lines = [marker, *text] if marker_first else ['Intro text.', marker, *text]
        return '\n'.join(lines)

    def _assert_reconcile_leaves_untouched(self, n, *, pull=False):
        """The real reconciliation must close nothing, comment nothing and move no item; its flag is still written."""
        self.worker.workflow.reconcile_legacy_workflow_issues()
        self.assertEqual(self.store.mutation_argvs(['gh', 'issue', 'close']), [], 'nothing is closed')
        self.assertEqual(self.store.read()['repos'][REPO]['comments'].get(str(n), []), [], 'nothing is commented')
        if pull:
            self.assertEqual(self.store.read()['repos'][REPO]['prs'][str(n)]['state'], 'open')
        else:
            self.assertFalse(self._issue_closed(n))
            self.assertEqual(self.store.project_status(PROJECT, n), 'Backlog', 'no Project item changes')
        self.assertTrue(cdb.read_runtime(self.worker).get('legacy_workflow_reconciled'),
                        'the one-time step still completes')

    def test_same_login_with_another_numeric_id_is_untouched(self):
        n = self._identity_issue(self._legacy_body(), author={'login': VIEWER['login'], 'type': 'User', 'id': 9999})
        self._assert_reconcile_leaves_untouched(n)

    def test_foreign_author_legacy_look_alike_is_untouched(self):
        n = self._identity_issue(self._legacy_body(), author={'login': 'mallory', 'type': 'User', 'id': 9999})
        self._assert_reconcile_leaves_untouched(n)

    def test_marker_on_a_non_first_line_is_untouched(self):
        n = self._identity_issue(self._legacy_body(marker_first=False))
        self._assert_reconcile_leaves_untouched(n)

    def test_marker_for_another_workflow_is_untouched(self):
        n = self._identity_issue(self._legacy_body(wf='ci.yml'))
        self._assert_reconcile_leaves_untouched(n)

    def test_pull_request_with_the_legacy_body_is_untouched(self):
        n = self.store.add_pr(REPO, title='Release workflow needs repair', body=self._legacy_body(),
                              head_sha='c' * 40, user=dict(VIEWER))
        self.store._txn(lambda d: d['repos'][REPO]['prs'][str(n)].__setitem__('labels', [{'name': 'release-blocker'}]))
        self.worker.workflow.reconcile_legacy_workflow_issues()
        self.assertEqual(self.store.mutation_argvs(['gh', 'issue', 'close']), [], 'a pull request is never closed')
        self.assertEqual(self.store.read()['repos'][REPO]['prs'][str(n)]['state'], 'open', 'the pull request stays open')
        self.assertEqual(self.store.read()['repos'][REPO]['comments'].get(str(n), []), [], 'nothing is commented')
        self.assertTrue(cdb.read_runtime(self.worker).get('legacy_workflow_reconciled'),
                        'the one-time step still completes')

    def test_current_broken_workflow_repair_issue_is_untouched(self):
        # The gate's own repair Issue for a missing workflow: right marker, no legacy line. It must stay open.
        self._due_feature()
        self.store.set_workflow(REPO, 'release.yml', removed=True)
        self.run_release()
        repairs = self._repairs()
        self.assertEqual(len(repairs), 1)
        self._assert_reconcile_leaves_untouched(repairs[0]['number'])

    def test_failed_legacy_listing_admits_nothing_and_closes_nothing(self):
        # The listing raises through one_iteration: no flag, nothing closed, no selection, no agent run.
        self._due_feature()
        n = self._legacy_disabled_issue()
        real_pages = controller_github.gh_api_pages

        def listing(path, *a, **k):
            if 'release-blocker' in path:
                raise ctl.ControllerError('legacy listing unavailable')
            return real_pages(path, *a, **k)
        runs = []
        with mock.patch.object(controller_github, 'gh_api_pages', side_effect=listing), \
                mock.patch.object(controller_selection.Selection, 'select_next_issue', side_effect=AssertionError('no selection')), \
                mock.patch.object(controller_execution.Execution, 'run_wrapper', autospec=True,
                                  side_effect=lambda *a, **k: runs.append(a) or (0, '')):
            with self.assertRaises(ctl.ControllerError):
                self.worker.one_iteration()
        self.assertFalse(cdb.read_runtime(self.worker).get('legacy_workflow_reconciled'), 'no flag after a failed listing')
        self.assertFalse(self._issue_closed(n))
        self.assertEqual(self.store.read()['repos'][REPO]['comments'].get(str(n), []), [])
        self.assertEqual(runs, [], 'no agent run')

    def test_deleted_registered_workflow_is_missing_not_disabled(self):
        # GitHub keeps the record of a workflow whose file was deleted, reporting state 'deleted'. That is a missing
        # file: one repair Issue asking for a PR that restores it, with no owner-settings BLOCKED instruction.
        self._due_feature()
        self.store.set_workflow(REPO, 'release.yml', state='deleted', removed=True)
        self.run_release()
        self.run_release()
        self._assert_blocked_without_release_writes()
        repairs = self._repairs()
        self.assertEqual(len(repairs), 1, 'exactly one repair Issue for the deleted workflow')
        self.assertNotIn('AUTOCONTROLLER_BLOCKED', repairs[0]['body'], 'a deleted file is fixed by a PR, not settings')
        self.assertIn('is not ready', repairs[0]['body'], 'the restore/reconcile variant is used')

    def test_incompatible_workflow_without_a_tag_push_trigger_admits_one_repair(self):
        self._due_feature()
        self.store.set_workflow(REPO, 'release.yml', content='on:\n  workflow_dispatch:\njobs: {}\n')
        self.run_release()
        self.run_release()
        self._assert_blocked_without_release_writes()
        self.assertEqual(len(self._repairs()), 1)

    def test_workflow_answer_without_a_state_field_is_malformed_not_disabled(self):
        # A malformed answer is unknown, never a definitive "disabled": no repair Issue, no coordinator.
        self._due_feature()
        self.store.set_workflow(REPO, 'release.yml', omit_state=True)
        self.run_release()
        self.run_release()
        self._assert_blocked_without_release_writes()
        self.assertEqual(self._repairs(), [], 'a missing state field is never a repair')

    def test_transient_workflow_error_never_creates_a_repair(self):
        self._due_feature()
        self.store.set_workflow(REPO, 'release.yml', fault='HTTP 503 Service Unavailable')
        self.run_release()
        self.run_release()
        self._assert_blocked_without_release_writes()
        self.assertEqual(self._repairs(), [], 'a transient read is never a repair')

    def test_repository_level_404_never_creates_a_repair(self):
        self._due_feature()
        self.store.set_workflow(REPO, 'release.yml', removed=True)
        self.store.set_repo_unreadable(REPO, True)
        self.run_release()
        self._assert_blocked_without_release_writes()
        self.assertEqual(self._repairs(), [], 'an unreadable repository is not proof the workflow is missing')


class ExistingCoordinatorWorkflowRepair(CoordinatorHarness):
    """A coordinator already waiting for approval holds when the workflow breaks, and resumes after the repair."""

    def test_waiting_coordinator_holds_on_missing_workflow_and_resumes_after_repair(self):
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.run_release()
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'approval')
        number = self.coord()['number']
        request_a = self.coord()['request']
        self.store.set_workflow(REPO, 'release.yml', removed=True)
        self.approve(number, 'v1.3.0', MAIN_A)
        self.run_release()
        self.run_release()
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'), 'a missing workflow never lets the tag through')
        self.assertEqual(self.coord()['number'], number, 'the same coordinator stays')
        self.assertEqual(self.coord()['phase'], 'approval', 'it holds in approval; no publish')
        repairs = [i for i in self.store.read()['repos'][REPO]['issues'].values()
                   if 'autocontroller-release-workflow' in i['body']]
        self.assertEqual(len(repairs), 1, 'one repair Issue for the broken workflow')
        # Repair merged and restored: main moves to B with green CI. The same coordinator requalifies and
        # then needs a fresh approval for B; the A approval never publishes B.
        self.store.set_workflow(REPO, 'release.yml', removed=False)
        self.store.set_issue_state(REPO, repairs[0]['number'], 'closed')
        self.store.set_project_status(PROJECT, repairs[0]['number'], 'Done')
        self.set_main(MAIN_B)
        self.green_run(MAIN_B)
        self.run_release()
        self.assertEqual(self.coord()['number'], number, 'the SAME coordinator resumes')
        self.assertEqual(self.coord()['candidate'], MAIN_B)
        self.assertNotEqual(self.coord()['request'], request_a)
        self.run_release()
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'approval')
        self.approve(number, 'v1.3.0', MAIN_B)
        self.run_release()
        self.run_release()
        self.assertEqual(self.tag_commit('v1.3.0'), MAIN_B, 'the resumed coordinator publishes B exactly once')
        self.assertEqual(len(self.mutations_to('refs')), 1)


class RequiredWorkflowGates(CoordinatorHarness):
    """Issue #73: a project's configured `required_workflow` gates every main-CI check. Here it is `ci.yml`
    and the project has NO `required.yml` runs at all, so any check still reading `required.yml` never passes."""

    def setUp(self):
        super().setUp()
        self.worker.state.cfg['required_workflow'] = 'ci.yml'

    def ci_run(self, sha: str, conclusion: str | None, *, status: str = 'completed'):
        rows = self.store.read()['repos'][REPO].get('wf_runs', {}).get('ci.yml', [])
        self.store.set_workflow_runs(REPO, 'ci.yml', rows + [
            {'id': 6000 + len(rows), 'run_number': len(rows) + 1, 'run_attempt': 1, 'head_sha': sha,
             'event': 'push', 'status': status, 'conclusion': conclusion}])

    def _feature_candidate(self):
        self.set_baseline()
        self.set_main(MAIN_A)
        self.ci_run(MAIN_A, 'success')
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])

    def test_decision_qualify_and_publish_gates_follow_the_configured_workflow(self):
        self._feature_candidate()
        self.run_release()                                   # release decision gate: ci.yml green
        self.assertEqual((self.coord().get('type'), self.coord().get('phase')), ('FEATURE', 'qualify'))
        self.run_release()                                   # qualification gate: ci.yml green, no product check
        self.assertEqual(self.coord().get('phase'), 'approval')
        self.run_release()                                   # approval request posted for MAIN_A
        self.approve(self.coord()['number'], 'v1.3.0', MAIN_A)
        self.run_release()                                   # approval observed
        self.assertEqual(self.coord()['phase'], 'publish')
        self.run_release()                                   # publish gate: ci.yml green on the candidate
        self.assertEqual(self.tag_commit('v1.3.0'), MAIN_A)
        self.assertEqual(len(self.mutations_to('refs')), 1)

    def test_a_green_required_yml_does_not_gate_and_a_red_ci_yml_holds_the_release(self):
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)                               # required.yml is green but is not this project's gate
        self.ci_run(MAIN_A, 'failure')
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.assertEqual(self.ai_count(), 0, 'no release decision while the configured ci.yml is red')
        self.assertFalse(self.coord())
        notices = self.worker.state.db.load_notices(self.worker.state.name)
        self.assertIn('ci.yml on main', notices['release-main-ci']['message'])

    def test_a_red_configured_workflow_at_publish_pushes_no_tag_and_names_the_workflow(self):
        self._feature_candidate()
        self.run_release()
        self.run_release()
        self.run_release()
        self.assertEqual(self.coord().get('phase'), 'approval')
        self.approve(self.coord()['number'], 'v1.3.0', MAIN_A)
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'publish')
        self.ci_run(MAIN_A, 'failure')                       # the newest ci.yml run on the candidate is red
        self.run_release()
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'), 'a red ci.yml at publish must never push the tag')
        self.assertEqual(self.mutations_to('refs'), [])
        self.assertEqual(self.coord()['phase'], 'publish')
        notices = self.worker.state.db.load_notices(self.worker.state.name)
        self.assertIn('ci.yml on candidate', notices['release-publish-ci']['message'])


class ReleaseNotesContentScenario(CoordinatorHarness):
    """Notes must carry meaningful content: no placeholder is persisted, published or verified as complete."""

    def test_prepare_with_commits_but_no_merged_pr_waits_with_no_notes_and_no_tag(self):
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.attribute_main(OLD, MAIN_A, [])          # a direct commit: ahead of the baseline, no PR
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()                            # decision + version, then prepare must wait
        self.assertEqual(self.coord()['phase'], 'prepare', 'no notes means no progress past prepare')
        ai_before = self.ai_count()
        self.run_release()                            # a later pass with the same empty scope waits again, with no AI call
        self.assertEqual(self.ai_count(), ai_before, 'an empty scope spends no version call')
        self.assertEqual(self.coord()['phase'], 'prepare', 'no notes means no progress past prepare')
        self.assertNotIn('notes', self.coord(), 'no placeholder notes are persisted')
        number = self.coord()['number']
        self.assertEqual([a for a in self.mutations_to('issues/%d' % number) if 'PATCH' in a], [],
                         'the coordinator body is not written with placeholder notes')
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'), 'no tag is ever pushed')
        self.assertEqual(self.mutations_to('refs'), [])
        notices = self.worker.state.db.load_notices(self.worker.state.name)
        self.assertIn('no merged PR is attributed', notices['release-notes:%d' % self.coord()['number']]['message'])

    def test_legacy_placeholder_notes_in_publish_push_no_tag_and_return_to_prepare(self):
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.run_release()
        self.run_release()
        self.approve(self.coord()['number'], 'v1.3.0', MAIN_A)
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'publish')
        number = self.coord()['number']
        state = self.state()
        state['coordinator']['notes'] = '# v1.3.0'     # placeholder persisted by an earlier release
        self.worker.ticket.save_release_state(state)
        requests_before = len(self.mutations_to('issues/%d/comments' % number))
        self.run_release()
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'), 'a placeholder never reaches the tag push')
        self.assertEqual(self.mutations_to('refs'), [])
        self.assertEqual(self.coord()['phase'], 'prepare', 'the notes are regenerated in prepare')
        self.assertEqual(self.store.issue(REPO, number)['state'], 'open')
        # The approval is bound to tag and SHA, so the same pass sequence continues with the existing approval.
        for _ in range(6):                      # prepare regenerates the notes, then qualify, approval and publish
            if self.store.tag(REPO, 'v1.3.0') is not None:
                break
            self.run_release()
        self.assertNotEqual(self.coord()['notes'], '# v1.3.0', 'the regenerated notes are meaningful')
        self.assertEqual(self.tag_commit('v1.3.0'), MAIN_A, 'the tag is pushed once the notes are regenerated')
        self.assertEqual(len(self.mutations_to('issues/%d/comments' % number)), requests_before,
                         'no new approval request is posted: the existing one is retained')

    def test_stale_notes_naming_no_scope_pr_are_refused_at_publish_and_regenerated(self):
        # Meaningful but stale: the notes reference a PR that is not in the release scope and miss the scope PR.
        # Only the full validator refuses this; a content-only check would push the tag.
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        pr = self.merged_pr(title='feat: thing', renovate=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.run_release()
        self.run_release()
        self.approve(self.coord()['number'], 'v1.3.0', MAIN_A)
        self.run_release()
        self.assertEqual(self.coord()['phase'], 'publish')
        state = self.state()
        state['coordinator']['notes'] = ('# v1.3.0\n\n## Fixes\n- Fixed something else (#999)\n\n'
                                         f'Full changelog: https://github.com/{REPO}/compare/v1.2.4...v1.3.0\n')
        self.worker.ticket.save_release_state(state)
        self.run_release()
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'), 'stale notes never reach the tag push')
        self.assertEqual(self.mutations_to('refs'), [], 'no tag ref is written for stale notes')
        self.assertEqual(self.coord()['phase'], 'prepare', 'stale notes return the coordinator to prepare')
        for _ in range(6):
            if self.store.tag(REPO, 'v1.3.0') is not None:
                break
            self.run_release()
        self.assertIn(f'(#{pr})', self.coord()['notes'], 'the regenerated notes reference the scope PR')
        self.assertNotIn('(#999)', self.coord()['notes'], 'the stale reference is gone')
        self.assertEqual(self.tag_commit('v1.3.0'), MAIN_A, 'the tag is pushed with the regenerated notes')


class PublishedBodyVerification(CoordinatorHarness):
    """Verify checks the published body against the PR scope of the persisted notes. A meaningful body is never
    overwritten; only an empty or placeholder body is repaired, once, after which a still-empty body waits."""

    def _to_verify(self, prs: int = 1):
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        numbers = [self.merged_pr(title=f'feat: thing {i}', renovate=False) for i in range(prs)]
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.run_release()
        self.run_release()
        self.run_release()
        self.approve(self.coord()['number'], 'v1.3.0', MAIN_A)
        self.run_release()
        self.run_release()                      # publish pushes the annotated tag
        self.assertEqual(self.coord()['phase'], 'verify')
        self.assertIsNotNone(self.coord().get('notes'))
        return numbers

    def _patches(self):
        return [a for a in self.mutations_to('releases/') if 'PATCH' in a]

    def _generated_style(self, numbers):
        return '\n'.join(f'* feat: thing by @example-dev in https://github.com/{REPO}/pull/{n}' for n in numbers)

    def test_generated_style_body_referencing_every_pr_completes_with_no_patch(self):
        numbers = self._to_verify(prs=2)
        number = self.coord()['number']
        self.publish_release('v1.3.0', body=self._generated_style(numbers))
        self.run_release()
        self.assertEqual(self.state(), {})
        self.assertEqual(self.store.issue(REPO, number)['state'], 'closed')
        self.assertEqual(self._patches(), [], 'a meaningful body is never rewritten')

    def _release_body(self) -> str:
        return self.store.read()['repos'][REPO]['releases']['v1.3.0']['body']

    def test_changelog_style_body_without_pr_refs_gets_one_append_and_completes(self):
        numbers = self._to_verify(prs=2)
        number = self.coord()['number']
        original = '## CHANGELOG\n- Reworked the parser\n- Fixed the lock order\n'
        self.publish_release('v1.3.0', body=original)
        self.run_release()
        self.assertEqual(len(self._patches()), 1, 'one append PATCH')
        self.assertTrue(self._release_body().startswith(original.rstrip()),
                        'the existing text is kept byte-for-byte as the prefix')
        for n in numbers:
            self.assertIn(f'(#{n})', self._release_body(), 'every missing note line is appended')
        self.assertEqual(self.store.issue(REPO, number)['state'], 'open', 'the append pass does not complete')
        self.run_release()
        self.assertEqual(self.store.issue(REPO, number)['state'], 'closed')
        self.assertEqual(len(self._patches()), 1, 'no second PATCH once every PR is referenced')

    def test_generated_style_body_missing_renovate_pr_appends_only_the_missing_line(self):
        # GitHub's generated notes exclude a Renovate PR: only that PR's line is appended, the rest is untouched.
        numbers = self._to_verify(prs=2)
        number = self.coord()['number']
        listed = numbers[0]
        generated = f'## What\'s Changed\n* feat: thing by @example-dev in https://github.com/{REPO}/pull/{listed}'
        self.publish_release('v1.3.0', body=generated)
        self.run_release()
        self.assertEqual(len(self._patches()), 1)
        appended = self._release_body()[len(generated):]
        self.assertTrue(self._release_body().startswith(generated), 'the generated text is the prefix')
        self.assertNotIn(f'(#{listed})', appended, 'a PR the body already references is not appended')
        self.assertIn(f'(#{numbers[1]})', appended, 'the missing PR line is appended')
        self.run_release()
        self.assertEqual(self.store.issue(REPO, number)['state'], 'closed')

    def test_failed_append_patch_is_retried_and_then_completes(self):
        self._to_verify(prs=2)
        number = self.coord()['number']
        self.publish_release('v1.3.0', body='## CHANGELOG\n- x\n')
        self.store._txn(lambda d: d['repos'][REPO]['releases']['v1.3.0'].__setitem__('fail_body_patches', 1))
        with self.assertRaises(ctl.ControllerError):
            self.run_release()
        self.assertNotIn('notes_reconciled', self.coord(), 'a failed append is not recorded as a repair')
        self.run_release()
        self.assertEqual(len(self._patches()), 2, 'the failed append was retried')
        self.run_release()
        self.assertEqual(self.store.issue(REPO, number)['state'], 'closed')

    def test_body_still_missing_a_pr_after_the_one_append_waits_with_a_warning(self):
        self._to_verify(prs=2)
        number = self.coord()['number']
        self.publish_release('v1.3.0', body='## CHANGELOG\n- x\n')
        self.run_release()                      # the one append
        self.store._txn(lambda d: d['repos'][REPO]['releases']['v1.3.0'].__setitem__('body', '## CHANGELOG\n- x\n'))
        self.run_release()
        self.run_release()
        self.assertEqual(len(self._patches()), 1, 'exactly one repair per tag, no loop')
        self.assertEqual(self.store.issue(REPO, number)['state'], 'open')
        notices = self.worker.state.db.load_notices(self.worker.state.name)
        self.assertIn('still incomplete', notices['release-notes-mismatch:v1.3.0']['message'])

    def test_placeholder_body_is_repaired_once_then_completes(self):
        self._to_verify()
        number = self.coord()['number']
        expected = self.coord()['notes']
        self.publish_release('v1.3.0', body='Release v1.3.0')       # the placeholder the issue reported
        self.run_release()
        self.assertEqual(len(self._patches()), 1, 'the placeholder body is edited once, by release id')
        self.assertEqual(self.store.issue(REPO, number)['state'], 'open', 'no completion in the repair pass')
        self.assertEqual(self.store.read()['repos'][REPO]['releases']['v1.3.0']['body'], expected)
        self.run_release()
        self.assertEqual(self.store.issue(REPO, number)['state'], 'closed')
        self.assertEqual(len(self._patches()), 1, 'no second PATCH once the body is meaningful')

    def test_editing_our_release_body_drops_the_idle_cache(self):
        # The PATCH path is a release mutation too: a cached baseline must not survive the edit.
        self._to_verify()
        self.publish_release('v1.3.0', body='Release v1.3.0')
        self.worker.facts.save_baseline_cache({'version': 1, 'at': time.time(), 'tag': 'v1.2.4',
                                         'release': {'tag_name': 'v1.2.4', 'published_at': '2026-11-16T00:00:00Z'},
                                         'tag_sha': OLD})
        self.assertIn('baseline_cache', self.worker.facts.load_facts_snapshot(), 'the cache exists before the edit')
        self.run_release()
        self.assertEqual(len(self._patches()), 1, 'the placeholder body was edited by release id')
        self.assertNotIn('baseline_cache', self.worker.facts.load_facts_snapshot())

    def test_failed_repair_patch_is_retried_and_then_completes(self):
        # B1: notes_reconciled is recorded only after the PATCH succeeds, so a transient failure never sticks.
        self._to_verify()
        number = self.coord()['number']
        self.publish_release('v1.3.0', body='')
        self.store._txn(lambda d: d['repos'][REPO]['releases']['v1.3.0'].__setitem__('fail_body_patches', 1))
        with self.assertRaises(ctl.ControllerError):
            self.run_release()                  # the PATCH fails and the pass raises; the worker retries later
        self.assertNotIn('notes_reconciled', self.coord(), 'a failed PATCH is not recorded as a repair')
        self.assertEqual(self.store.issue(REPO, number)['state'], 'open')
        self.run_release()                      # the next pass retries the PATCH, which now applies
        self.assertEqual(len(self._patches()), 2, 'the failed PATCH was retried, not skipped')
        self.run_release()
        self.assertEqual(self.store.issue(REPO, number)['state'], 'closed')

    def test_empty_body_that_stays_empty_after_an_accepted_repair_waits_without_looping(self):
        self._to_verify()
        number = self.coord()['number']
        self.publish_release('v1.3.0', body='')
        self.run_release()                      # repair accepted
        self.store._txn(lambda d: d['repos'][REPO]['releases']['v1.3.0'].__setitem__('body', ''))
        self.run_release()
        self.run_release()
        self.assertEqual(len(self._patches()), 1, 'exactly one repair per accepted repair, no loop')
        self.assertEqual(self.store.issue(REPO, number)['state'], 'open')

    def test_m4_shortcut_after_crash_with_placeholder_body_is_repaired_then_completes(self):
        # Crash after the release was published: the baseline already names the tag, so coordinate_release takes the
        # M4 shortcut straight to verify. The same rule applies there.
        self._to_verify()
        number = self.coord()['number']
        expected = self.coord()['notes']
        self.store.set_release(REPO, 'v1.3.0', body='Release v1.3.0', days_ago=0)
        self.store._txn(lambda d: d['repos'][REPO]['tags'].__setitem__('v1.3.0', MAIN_A))
        self.run_release()
        self.assertEqual(len(self._patches()), 1, 'the shortcut repairs the placeholder body')
        self.assertEqual(self.store.issue(REPO, number)['state'], 'open')
        self.run_release()
        self.assertEqual(self.store.issue(REPO, number)['state'], 'closed')
        self.assertEqual(self.store.read()['repos'][REPO]['releases']['v1.3.0']['body'], expected)

    def test_legacy_placeholder_expectation_fails_closed_without_any_write(self):
        self._to_verify()
        number = self.coord()['number']
        state = self.state()
        state['coordinator']['notes'] = '# v1.3.0'
        self.worker.ticket.save_release_state(state)
        self.publish_release('v1.3.0', body='# v1.3.0')
        before = len(self.store.mutations())
        self.run_release()
        self.assertEqual(len(self.store.mutations()), before, 'legacy state: no write of any kind')
        self.assertEqual(self.store.issue(REPO, number)['state'], 'open')
        self.assertEqual(self.coord()['phase'], 'verify')

    def test_legacy_notes_with_a_meaningful_published_body_complete_with_an_info_notice(self):
        self._to_verify()
        number = self.coord()['number']
        state = self.state()
        state['coordinator']['notes'] = '# v1.3.0'     # legacy persisted notes
        self.worker.ticket.save_release_state(state)
        self.publish_release('v1.3.0', body='## Highlights\n- Shipped the thing\n')
        self.run_release()
        self.assertEqual(self.store.issue(REPO, number)['state'], 'closed', 'a meaningful body completes')
        self.assertEqual(self._patches(), [], 'the published body is never edited for legacy notes')
        notices = self.worker.state.db.load_notices(self.worker.state.name)
        self.assertIn('completing with the published body', notices['release-notes-legacy:v1.3.0']['message'])


class ReleaseNotesScenario(CoordinatorHarness):
    """AI-authored notes: the skill and real evidence reach the prompt, the same notes are previewed, tagged and
    published, invalid or failed output waits with backoff (never a title list), and notes are not regenerated for an
    unchanged candidate."""

    def _to_prepare(self, *, feature: bool = True):
        self.set_baseline()
        self.set_main(MAIN_A)
        self.green_run(MAIN_A)
        issue = self.store.add_issue(REPO, title='Thing is slow', body='the thing is slow for big repos',
                                     project=PROJECT, status='Done')
        self.store.set_project_status(PROJECT, issue, 'Done')
        self.pr = self.merged_pr(title='feat: thing', renovate=False, body=f'Adds the thing.\n\nFixes #{issue}')
        if feature:
            self.ai_replies.extend(['FEATURE', 'v1.3.0'])

    def _tag_message(self, tag: str) -> str:
        """The annotated tag message the controller sent to GitHub (the git/tags POST body)."""
        posts = [m['argv'] for m in self.store.mutations() if 'git/tags' in ' '.join(m['argv'])]
        self.assertEqual(len(posts), 1, 'exactly one annotated tag object is created')
        message = next(a for a in posts[0] if a.startswith('message='))
        return message[len('message='):]

    def test_skill_and_real_evidence_reach_the_notes_prompt(self):
        self._to_prepare()
        self.store.set_compare_files(REPO, [{'filename': 'src/thing.py', 'status': 'modified', 'additions': 1,
                                             'deletions': 0, 'patch': '+SPEED_FIX = True'},
                                            {'filename': 'docs/shot.png', 'status': 'added', 'additions': 0,
                                             'deletions': 0}])
        self.store.set_tree(REPO, MAIN_A, {'README.md': 'Thing guide\n![shot](docs/shot.png)\n', 'docs/shot.png': 'PNG'})
        self.worker.state.release_cfg['required_assets'] = ['autocontroller-{tag}.tar.gz']
        self.run_release()
        self.run_release()
        prompt = self.notes_calls()[0]
        skill = (ctl.Path(ctl.__file__).resolve().parent / 'skills' / 'github-release' / 'SKILL.md').read_text(encoding='utf-8')
        self.assertIn(skill, prompt, 'the bundled skill text is embedded verbatim')
        self.assertIn('Adds the thing.', prompt, 'the PR body is evidence')
        self.assertIn('Thing is slow', prompt, 'the admitted Issue closed by the PR is evidence')
        self.assertIn('src/thing.py', prompt, 'the changed filename from the source diff is evidence')
        self.assertIn('+SPEED_FIX = True', prompt, 'the changed file patch from the source diff is evidence')
        evidence = json.loads(prompt[prompt.index('Evidence (JSON):') + len('Evidence (JSON):'):])
        self.assertEqual(evidence['checks']['main_ci'], 'passed', 'the required check state reaches the notes')
        self.assertEqual(evidence['release_assets'], ['autocontroller-v1.3.0.tar.gz'],
                         'the configured asset is expanded with the release tag')
        self.assertEqual([d['url'] for d in evidence['documentation']],
                         [f'https://github.com/{REPO}/blob/{MAIN_A}/README.md'],
                         'the README of the candidate is documentation evidence, at the candidate SHA')
        self.assertEqual([s['url'] for s in evidence['screenshots']],
                         [f'https://github.com/{REPO}/raw/{MAIN_A}/docs/shot.png'],
                         'an existing screenshot named by the README is evidence')

    def test_notes_with_a_fabricated_document_url_are_refused_and_retried(self):
        self._to_prepare(feature=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.store.set_tree(REPO, MAIN_A, {'README.md': 'Thing guide\n', 'docs/shot.png': 'PNG'})
        fabricated = (f'Intro.\n\nSee https://github.com/{REPO}/blob/{MAIN_A}/docs/invented.md for more.\n\n'
                      f'## Fixes\n- Fixed the thing (#{self.pr})\n')
        self.notes_replies.append(fabricated)
        self.run_release()
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'), 'a fabricated document URL never reaches a tag')
        self.assertNotIn('notes', self.coord())
        self.assertIn('release:0', self.worker.state.retry_map())

    def test_preview_tag_message_and_published_body_are_the_same_ai_notes(self):
        self._to_prepare()
        self.run_release()
        self.run_release()
        notes = self.coord()['notes']
        self.assertIn(notes, self.store.issue(REPO, self.coord()['number'])['body'],
                      'the coordinator Issue previews the stored notes')
        self.run_release()
        self.approve(self.coord()['number'], 'v1.3.0', MAIN_A)
        self.run_release()
        self.run_release()
        self.assertEqual(self._tag_message('v1.3.0'), notes, 'the annotated tag carries the same notes')
        self.publish_release('v1.3.0', body=notes)
        self.run_release()
        self.assertEqual(self.state(), {}, 'the published body that matches is accepted and the coordinator finishes')

    def test_invalid_notes_wait_with_backoff_publish_nothing_then_a_valid_reply_proceeds(self):
        self._to_prepare(feature=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.notes_replies.append('# v1.3.0\n\n## Fixes\n- Fixed it (#999)\n')   # a fabricated PR reference
        self.run_release()
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'), 'no tag for a fabricated reference')
        self.assertNotIn('notes', self.coord(), 'no notes are persisted')
        self.assertIn('release:0', self.worker.state.retry_map(), 'invalid notes back off')
        calls_before_wait = len(self.notes_calls())
        self.run_release()                     # inside the backoff window: no notes call, nothing stored
        self.assertEqual(len(self.notes_calls()), calls_before_wait, 'backoff blocks the notes call')
        self.assertNotIn('notes', self.coord(), 'no notes are persisted while backing off')
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'), 'no tag while backing off')
        self._expire_backoff()
        # An oversized reply is refused by the structural check first; the link check must not run on it at all.
        with mock.patch.object(release_policy, 'notes_link_errors', side_effect=AssertionError('link check ran')):
            self.notes_replies.append('Intro for this release.\n\n' + 'x' * (release_policy.NOTES_MAX_CHARS + 1) + '\n')
            self.run_release()
        self.assertNotIn('notes', self.coord(), 'an oversized reply is not persisted')
        self._expire_backoff()
        self.notes_replies.append(f'- Add the thing (#{self.pr})\n')   # a bare title list, no section heading
        self.run_release()
        self.assertEqual(self.notes_replies, [], 'the bare title list was asked for and consumed')
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'), 'no tag for a bare title list')
        self.assertNotIn('notes', self.coord(), 'no title list is persisted')
        self.assertIn('release:0', self.worker.state.retry_map(), 'a bare title list backs off too')
        self._expire_backoff()
        valid = f'Intro for this release.\n\n## Fixes\n- Fixed the thing (#{self.pr})\n'
        self.notes_replies.append(valid)
        with mock.patch.object(controller_state.WorkerState, 'quota_blocked', return_value=True):
            self.run_release()                 # backoff expired, but quota is blocked: no notes call
        self.assertEqual(len(self.notes_calls()), 3, 'a quota-blocked pass makes no notes call (calls so far: fabricated, oversized, bare list)')
        self.assertNotIn('notes', self.coord(), 'no notes are persisted while quota is blocked')
        self.assertEqual(self.notes_replies, [valid], 'the queued valid reply is not consumed while quota is blocked')
        self.run_release()                     # quota lifted: the next pass generates the notes
        self.assertEqual(len(self.notes_calls()), 4, 'one notes call per attempt, none replayed')
        self.assertIn(f'(#{self.pr})', self.coord()['notes'], 'the next valid reply is persisted')

    def test_changed_candidate_regenerates_the_notes(self):
        self._to_prepare()
        self.run_release()
        self.run_release()
        before = len(self.notes_calls())
        self.set_main(MAIN_B)
        self.green_run(MAIN_B)
        self.run_release()
        self.assertEqual(len(self.notes_calls()), before + 1, 'a new candidate regenerates the notes once')

    def test_a_feature_pr_indexed_after_the_notes_were_approved_regenerates_them_before_the_tag(self):
        # The FEATURE scope grows after the notes were generated and approved (search lag, issue #194): the notes must
        # never be tagged without the late PR, and the regenerated notes are the ones tagged.
        self._grown_scope_regenerates_once(target_version=None)

    def test_a_late_renovate_pr_on_a_feature_keeps_the_tag_and_the_approval_and_regenerates_once(self):
        # A late Renovate PR changes the full scope, so the notes regenerate; the version is kept, so no version call.
        self._grown_scope_regenerates_once(target_version=None, renovate=True)

    def test_a_grown_scope_with_a_configured_target_version_regenerates_once_without_a_version_call(self):
        # The same scope growth on the target_version path: choose_tag returns the configured tag, so no version call
        # is made, and the stored scope must still be set on that path or publish would loop.
        self._grown_scope_regenerates_once(target_version='v1.3.0')

    def _grown_scope_regenerates_once(self, *, target_version: str | None, renovate: bool = False):
        # `renovate=True` makes the late PR a Renovate PR: the notes regenerate, but the version and the tag are kept.
        if target_version:
            self.worker.state.release_cfg['target_version'] = target_version
        self._to_prepare()
        if renovate:
            late = self.merged_pr(title=RENOVATE_TITLE, renovate=True, days_ago=0.2)
        else:
            late = self.store.add_merged_pr(REPO, days_ago=0.2, user={'login': 'example-dev', 'type': 'User', 'id': 3003},
                                            title='feat: late feature')
        self.store.set_search_lag(REPO, late, True)
        self.run_release()
        self.run_release()
        first = self.coord()['notes']
        self.assertNotIn(f'(#{late})', first, 'the first notes are generated before the late PR is indexed')
        self.run_release()
        self.approve(self.coord()['number'], 'v1.3.0', MAIN_A)
        self.store.set_search_lag(REPO, late, False)     # the index catches up before the tag
        for _ in range(3):                               # approval moves to publish; publish sees the grown scope
            if self.coord()['phase'] == 'prepare':
                break
            self.run_release()
            self.assertIsNone(self.store.tag(REPO, 'v1.3.0'), 'no tag is pushed with the notes of the old scope')
        self.assertEqual(self.coord()['phase'], 'prepare', 'publish sends the grown scope back to prepare')
        self.assertEqual(len(self.notes_calls()), 1, 'publish only goes back to prepare; it makes no notes call')
        versions = sum(1 for _, title in self.ai_calls if title == 'version proposal')
        # A new non-Renovate PR asks for a version again on the AI path; a configured target or a late Renovate PR does not.
        asks_version = target_version is None and not renovate
        if asks_version:
            self.ai_replies.append('v1.3.0')
        self.run_release()                               # prepare: regeneration, then qualify
        version_calls = sum(1 for _, title in self.ai_calls if title == 'version proposal') - versions
        self.assertEqual(version_calls, 1 if asks_version else 0,
                         'only a new non-Renovate PR on the AI path asks for a version')
        self.assertEqual(len(self.notes_calls()), 2, 'exactly one regeneration, for the grown scope')
        self.assertIn(f'"number": {late}', self.notes_calls()[-1], 'the late PR reaches the notes prompt evidence')
        regenerated = self.coord()['notes']
        self.assertIn(f'(#{late})', regenerated, 'the stored notes name the late PR')
        for _ in range(6):                               # qualify, approval and publish, bounded
            if self.store.tag(REPO, 'v1.3.0') is not None:
                break
            self.run_release()
        self.assertEqual(self._tag_message('v1.3.0'), regenerated, 'the annotated tag carries the regenerated notes')
        self.assertIn(f'(#{late})', self._tag_message('v1.3.0'), 'the tagged notes name the late PR')
        self.assertEqual(len(self.notes_calls()), 2, 'no further notes call: the regenerated notes are reused')

    def test_a_late_renovate_pr_on_a_maintenance_release_regenerates_the_notes_before_the_tag(self):
        # A technical release whose notes were generated while a Renovate PR (a security fix) was not indexed yet: the
        # index catches up before publish. No tag may carry the old notes; the notes regenerate once, with no version
        # call (a technical tag is the next patch), and the regenerated notes are the ones tagged.
        self._technical_baseline(renovate_prs=3)
        self.green_run(MAIN_A)
        late = self.merged_pr(title=RENOVATE_TITLE, renovate=True, days_ago=0.2)
        self.attribute_main(OLD, MAIN_A, [int(n) for n in self.store.read()['repos'][REPO]['prs'] if int(n) != late] + [late])
        self.store.set_search_lag(REPO, late, True)
        self.ai_replies.append('MAINTENANCE')
        self.run_release()                               # decision, then prepare: the notes miss the late PR
        first = self.coord()['notes']
        self.assertNotIn(f'(#{late})', first, 'the first notes are generated before the late PR is indexed')
        self.run_release()                               # qualify (technical: no product qualification)
        self.assertEqual(self.coord()['phase'], 'publish', 'the stale technical notes reach publish')
        self.store.set_search_lag(REPO, late, False)     # the index catches up before the tag
        self.ai_replies.append('MAINTENANCE')            # the changed facts re-decide once (the existing publish gate)
        for _ in range(4):
            if self.coord()['phase'] == 'prepare':
                break
            self.run_release()
            self.assertIsNone(self.store.tag(REPO, 'v1.2.5'), 'no tag is pushed with the notes of the old scope')
        self.assertEqual(self.coord()['phase'], 'prepare', 'publish sends the grown scope back to prepare')
        self.assertEqual(len(self.notes_calls()), 1, 'publish only goes back to prepare; it makes no notes call')
        versions = sum(1 for _, title in self.ai_calls if title == 'version proposal')
        self.run_release()                               # prepare: exactly one regeneration, for the whole scope
        self.assertEqual(sum(1 for _, title in self.ai_calls if title == 'version proposal') - versions, 0,
                         'a technical release asks for no version')
        self.assertEqual(len(self.notes_calls()), 2, 'exactly one regeneration')
        self.assertIn(f'"number": {late}', self.notes_calls()[-1], 'the late PR reaches the notes prompt evidence')
        regenerated = self.coord()['notes']
        self.assertIn(f'(#{late})', regenerated, 'the stored notes name the late PR')
        for _ in range(6):
            if self.store.tag(REPO, 'v1.2.5') is not None:
                break
            self.run_release()
        self.assertEqual(self._tag_message('v1.2.5'), regenerated, 'the annotated tag carries the regenerated notes')
        self.assertEqual(len(self.notes_calls()), 2, 'no further notes call: the regenerated notes are reused')

    def test_a_rate_limit_during_the_notes_evidence_reads_does_not_pay_for_the_version_twice(self):
        # The version call is paid and its tag and scope are saved before the evidence reads. A rate limit there leaves
        # the saved tag, so the next pass does not ask for a version again.
        self._to_prepare()
        self.ai_replies.append('v1.3.0')
        def throttled(*args, **kwargs):
            raise ctl.GitHubRateLimited('graphql', time.time() + 60, 'evidence reads', dispatched=False)

        with mock.patch.object(controller_release_publication.ReleasePublication, 'release_notes_evidence', side_effect=throttled):
            with self.assertRaises(ctl.GitHubRateLimited):
                self.run_release()
        self.assertEqual(self.coord().get('tag'), 'v1.3.0', 'the tag chosen by the paid version call is saved')
        self.assertEqual(sum(1 for _, title in self.ai_calls if title == 'version proposal'), 1)
        self._expire_backoff()
        self.run_release()
        self.assertEqual(sum(1 for _, title in self.ai_calls if title == 'version proposal'), 1,
                         'the next pass reuses the saved version: no second version call')

    def test_a_persisted_coordinator_with_the_previous_scope_format_regenerates_once_and_publishes(self):
        # Pre-upgrade state: a FEATURE coordinator stored the non-Renovate numbers only (no Renovate PR in the scope).
        # The full scope is one list longer or different, so the notes regenerate once and publish without a loop.
        self._to_prepare()
        renovate = self.merged_pr(title=RENOVATE_TITLE, renovate=True, days_ago=0.2)   # in the scope from the start
        self.run_release()                               # prepare: the version and the notes (current format)
        self.run_release()                               # qualify
        self.assertEqual(len(self.notes_calls()), 1, 'the first pass generates the notes once')
        state = self.state()
        full = state['coordinator']['version_scope']
        self.assertIn(renovate, full, 'the Renovate PR is in the full scope')
        # The previous format stored the non-Renovate numbers only: the same scope without the Renovate PR.
        state['coordinator']['version_scope'] = [n for n in full if n != renovate]
        self.assertNotEqual(state['coordinator']['version_scope'], full, 'the old format differs from the full scope')
        self.worker.ticket.save_release_state(state)
        versions = sum(1 for _, title in self.ai_calls if title == 'version proposal')
        self.run_release()                               # the approval request is posted on the stored candidate
        self.approve(self.coord()['number'], 'v1.3.0', MAIN_A)   # the scope is checked at publish, after approval
        for _ in range(8):                               # publish sends the scope back to prepare; prepare regenerates
            if self.store.tag(REPO, 'v1.3.0') is not None:
                break
            self.run_release()
        self.assertEqual(len(self.notes_calls()), 2, 'the previous scope format regenerates the notes once')
        self.assertEqual(sum(1 for _, title in self.ai_calls if title == 'version proposal') - versions, 0,
                         'an unchanged non-Renovate scope keeps the version: no version call')
        self.assertIsNotNone(self.store.tag(REPO, 'v1.3.0'), 'the persisted coordinator publishes after one regeneration')
        self.assertEqual(len(self.notes_calls()), 2, 'no notes loop after the upgrade')

    def test_notes_saved_before_a_failed_coordinator_patch_are_reused_without_a_second_call(self):
        self._to_prepare()
        self.store.fail_next('--method PATCH', 1)   # the coordinator body PATCH fails once (the create POST is not hit)
        with self.assertRaises(ctl.ControllerError):
            self.run_release()
        self.assertEqual(len(self.notes_calls()), 1, 'the notes call was made once')
        self.assertIn('notes', self.coord(), 'generated notes are persisted before the PATCH')
        self.assertEqual(self.coord().get('phase'), 'prepare', 'the PATCH failed, so prepare is not complete')
        self.run_release()
        self.assertEqual(len(self.notes_calls()), 1, 'the next pass completes prepare with no second notes call')
        self.assertEqual(self.coord().get('phase'), 'qualify')

    def test_ai_failure_waits_with_backoff_and_never_falls_back_to_a_title_list(self):
        self._to_prepare(feature=False)
        self.ai_replies.extend(['FEATURE', 'v1.3.0'])
        self.notes_replies.append(ctl.ControllerError('provider down'))
        self.run_release()
        self.assertNotIn('notes', self.coord(), 'no title list is persisted after a failed call')
        self.assertIn('release:0', self.worker.state.retry_map())
        self.assertIsNone(self.store.tag(REPO, 'v1.3.0'))

