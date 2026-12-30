"""Active-session recovery through the REAL safe wrapper and the real controller (issue #21).

The fake OpenCode V2 (tests/e2e_opencode.py) models owned root and descendant sessions with an
evolving active state: every `GET /api/session/active` reports the current active set and then
advances each session's remaining active lifetime by one poll. Polls are the only clock, so the
ordering of wrapper polls, recovery turns and interrupts is deterministic.

Simulated: OpenCode V2 active-session semantics, descendant lifetimes, interrupts, API faults.
Not simulated (not verified live): real OpenCode server timing, real subagent durations, real
interrupt delivery. See docs/E2E_TESTING.md.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import e2e_world as ew
from test_e2e_real_wrapper import RealWrapperBase
from test_e2e_controller import R, SHA_ISSUE
from e2e_world import git as e2e_git
import storage  # noqa: E402
import controller_db as cdb  # noqa: E402

WRAPPER_RC_BLOCKED = 78
WRAPPER_RC_REFUSED_CHECKPOINT = 2


def pr_action(issue: int) -> dict:
    """The coding session's PR, linked to its Issue exactly as the controller expects."""
    return {'gh': ['gh', 'pr', 'create', '--repo', R, '--title', 'Feature', '--body', f'Closes #{issue}',
                   '--head-sha', SHA_ISSUE]}


class ActiveSessionBase(RealWrapperBase):
    """Helpers shared by the active-session tests (all offline, every subprocess has a timeout)."""

    def setUp(self):
        super().setUp()
        self.world.add_project('alpha', R, 1)
        self.checkout = str(self.world.checkout('alpha'))

    # ----- invocation log (in order, across every row kind) ---------------------------------
    def log_rows(self) -> list[dict]:
        path = self.world.e2e / 'invocations.jsonl'
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line]

    def polls_containing(self, sid: str) -> list[int]:
        """Indexes in the ordered log of every active poll whose active set contained `sid`."""
        return [i for i, r in enumerate(self.log_rows()) if r.get('kind') == 'active_poll' and sid in r['ids']]

    def roots(self, title_part: str | None = None) -> list[dict]:
        """Parentless fake sessions (optionally filtered by a title substring)."""
        out = []
        for session in self.world.opencode_sessions().values():
            if session.get('parentID'):
                continue
            if title_part is None or title_part in (session.get('title') or ''):
                out.append(session)
        return out

    def finish_explore_execution(self):
        from e2e_opencode import _execution

        _execution(self.world.e2e, self.world_child_id('explore'), 'succeeded')

    def world_child_id(self, title: str) -> str:
        """The id of the one fake session with this title (descendant titles are unique per test)."""
        matches = [s['id'] for s in self.world.opencode_sessions().values() if s.get('title') == title]
        self.assertEqual(len(matches), 1, f'exactly one session titled {title!r}')
        return matches[0]

    def marker_doc(self) -> dict:
        return json.loads(self.pending_marker().read_text(encoding='utf-8'))

    def wrapper_log_text(self) -> str:
        """Text of the latest cycle log."""
        logs = sorted((self.world.state / 'projects' / 'alpha' / 'logs').glob('*.log'))
        return logs[-1].read_text(encoding='utf-8') if logs else ''

    def cycle_log_text(self, title_part: str) -> str:
        """Text of the one cycle log that started a guarded cycle whose title contains `title_part`."""
        logs = sorted((self.world.state / 'projects' / 'alpha' / 'logs').glob('*.log'))
        matches = [p.read_text(encoding='utf-8') for p in logs
                   if f'Starting guarded V2 cycle: alpha {title_part}' in p.read_text(encoding='utf-8')]
        self.assertEqual(len(matches), 1, f'exactly one cycle log for {title_part!r}')
        return matches[0]

    def add_backlog(self, title: str) -> int:
        return self.gh.add_issue(R, title=title, body=title, project='example-owner/1', status='Backlog')

    def open_pr(self) -> dict:
        return next(p for p in self.gh.read()['repos'][R]['prs'].values()
                    if p['state'] == 'open' and p['head']['sha'] == SHA_ISSUE)

    # ----- the REAL wrapper, invoked directly (refusals, --checkpoint, --interrupt-owned) ----
    def direct(self, *argv: str, timeout: int = 60, quota: bool = False, short_drain: bool = False) -> tuple[int, str]:
        # The controller saves the owned task before every wrapper run (owner rule); mirror that here.
        cdb.ensure_owned_task(self.world.state, 'alpha')
        env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(self.tmp),
               'AUTONOMY_PROJECT_ROOT': self.checkout, 'AUTONOMY_PROJECT_NAME': 'alpha',
               'AUTONOMY_CONTROLLER_DB': str(self.world.state / storage.DB_NAME),
               'AUTONOMY_OPENCODE': str(self.world.opencode), 'AUTONOMY_PHASE': 'code'}
        if quota:
            env['AUTONOMY_QUOTA_STATE'] = str(self.world.state / storage.DB_NAME)
        if short_drain:  # only for a test that expects the drain to fail; see tests/e2e_real_wrapper.py
            env['AUTONOMY_E2E_SHORT_DRAIN'] = '1'
        proc = subprocess.run([sys.executable, str(ew.REAL_WRAPPER), *argv], cwd=self.checkout, env=env,
                              capture_output=True, text=True, timeout=timeout, check=False)
        return proc.returncode, proc.stdout + proc.stderr

    def seed_marker(self, session_id: str | None, *, title: str = 'alpha code #1 [guard:1-1]',
                    status: str = 'running') -> None:
        """A pending marker as a previous guard left it (its pid is not alive)."""
        path = self.pending_marker()
        path.parent.mkdir(parents=True, exist_ok=True)
        marker = {'status': status, 'title': title, 'pid': 0, 'boot_id': None, 'opencode': 'v2',
                  'agent': 'orchestrator'}
        if session_id:
            marker['session_id'] = session_id
        path.write_text(json.dumps(marker, sort_keys=True), encoding='utf-8')

    def seed_root(self, sid: str, *, title: str = 'alpha code #1 [guard:1-1]', active_polls: int = 0,
                  ignore_interrupts: bool = False) -> None:
        self.world.seed_opencode_session(sid, title=title, directory=self.checkout,
                                         active_polls=active_polls, ignore_interrupts=ignore_interrupts)

    def seed_child(self, sid: str, parent: str, *, active_polls: int = 0, title: str = 'subagent') -> None:
        self.world.seed_opencode_session(sid, title=title, directory=self.checkout, parent=parent,
                                         active_polls=active_polls)

    def seed_job(self, job_id: str, session_id: str, *, owner: str | None = None, ignore_cancel: bool = False) -> None:
        """A listed background job; `owner` is its `sessionID` (default: the session that lists it)."""
        job = {'id': job_id, 'sessionID': owner or session_id, 'kind': 'shell', 'status': 'running'}
        if ignore_cancel:
            job['ignore_cancel'] = True
        self.world.opencode_store(lambda doc: doc.setdefault('jobs', {}).setdefault(session_id, []).append(job))

    def cancelled_jobs(self) -> list[str]:
        return [r['job_id'] for r in self.log_rows() if r.get('kind') == 'job_cancel']


class DescendantSettleTests(ActiveSessionBase):
    def test_active_descendants_settle_then_recovery_turns_reconcile_in_the_same_root(self):
        issue = self.add_backlog('Feature A')
        self.world.script('alpha', [
            {'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue},
            # The root and its nested subagents stay active for several wrapper polls after the CLI returns.
            {'root_active_polls': 2, 'output': 'coding handed off to subagents',
             'descendants': [{'title': 'explore', 'active_polls': 3,
                              'children': [{'title': 'deep', 'active_polls': 1}]}]},
        ])
        # Recovery turn 1 finishes the PR and spawns a late subagent; turn 2 has no further work.
        self.world.script_resume('alpha', 'code', [
            {'actions': [pr_action(issue)], 'descendants': [{'title': 'late', 'active_polls': 2},
                                                            {'title': 'review', 'agent': 'oracle',
                                                             'outcome': 'succeeded', 'snapshot_tree': 'head', 'final_text': 'ORACLE_REVIEW_OUTCOME: approve tree={tree}'}]},
            {},
        ])
        self.drive('alpha', 1)  # selection
        self.drive('alpha', 1)  # coding through the real wrapper; settle + two recovery turns

        code = self.sessions('code')
        self.assertEqual(len(code), 1)
        root = code[0]['session_id']
        self.assertEqual(len(self.roots('alpha issue #')), 1, 'no second root session for the task')

        resumes = [i for i, r in enumerate(self.log_rows()) if r.get('kind') == 'resume' and r['session_id'] == root]
        self.assertEqual(len(resumes), 2, 'one recovery turn, plus exactly one more for the descendant that spawned in it')

        # The resume happens only after every descendant went inactive (ordering in the log).
        explore = next(s['id'] for s in self.world.opencode_sessions().values() if s.get('title') == 'explore')
        deep = next(s['id'] for s in self.world.opencode_sessions().values() if s.get('title') == 'deep')
        late = next(s['id'] for s in self.world.opencode_sessions().values() if s.get('title') == 'late')
        self.assertLess(max(self.polls_containing(explore)), resumes[0], 'explore settled before turn 1')
        self.assertLess(max(self.polls_containing(deep)), resumes[0], 'nested subagent settled before turn 1')
        self.assertLess(max(self.polls_containing(late)), resumes[1], 'late subagent settled before turn 2')
        self.assertGreater(min(self.polls_containing(late)), resumes[0], 'late subagent only exists after turn 1')

        # The PR flow then continues in the controller: CI pending, then exact-SHA merge.
        pr = self.open_pr()
        self.assertEqual(self.checkpoint()['phase'], 'ci')
        self.gh.set_checks(R, pr['number'], SHA_ISSUE, [{'name': 'required', 'bucket': 'pending'}])
        self.drive('alpha', 1)
        self.gh.set_checks(R, pr['number'], SHA_ISSUE, [{'name': 'required', 'bucket': 'pass'}])
        self.drive('alpha', 2)
        self.assertEqual(self.merges()[0][-1], SHA_ISSUE)
        merged = self.gh.pr(R, pr['number'])
        self.gh.set_run(R, merged['merge_commit_sha'], 'completed', 'success')
        self.drive('alpha', 1)
        self.assertIsNone(self.checkpoint())
        self.assertFalse(self.pending_marker().exists(), 'the marker is removed only after verified completion')


class InterruptionRestartTests(ActiveSessionBase):
    def test_timeout_kills_wrapper_inside_settle_then_restart_adopts_the_same_root_and_only_then_selects_next(self):
        first = self.add_backlog('Feature B')
        second = self.add_backlog('Feature C')
        self.world.script('alpha', [
            {'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % first},
            # The root and a subagent never go inactive on their own: the wrapper is still inside its
            # settle loop when the short cycle timeout SIGTERMs it.
            {'root_active_polls': -1, 'output': 'coding handed off',
             'descendants': [{'title': 'explore', 'active_polls': -1}]},
            {'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % second},
        ])
        self.world.script_resume('alpha', 'code', [
            {'actions': [pr_action(first)],
             'descendants': [{'title': 'review', 'agent': 'oracle', 'outcome': 'succeeded', 'snapshot_tree': 'head', 'final_text': 'ORACLE_REVIEW_OUTCOME: approve tree={tree}'}]}])
        self.world.cycle_timeout_seconds = 4

        self.drive('alpha', 1)  # selection -> In Progress
        self.drive('alpha', 1)  # coding: killed by the cycle timeout while settling (rc 124 path)
        self.world.cycle_timeout_seconds = 60

        # The kill really happened inside the wrapper's settle loop: the killed cycle's log (the first
        # cycle log; the restart writes a later one) shows the wrapper polling active sessions.
        killed_log = self.cycle_log_text('issue #')
        self.assertIn('Still active:', killed_log, 'the wrapper was settling when it was killed')
        self.assertNotIn('Adopted interrupted', killed_log)
        root = self.marker_doc()['session_id']
        self.assertEqual(self.marker_doc()['status'], 'running', 'the checkpointed marker survives the kill')
        self.assertEqual(self.checkpoint()['kind'], 'issue')
        self.assertEqual(self.checkpoint()['number'], first)
        retry = cdb.read_retries(self.world.worker('alpha'))
        self.assertIn('OpenCode exit 124', retry[f'issue:{first}']['reason'])
        self.assertEqual(self.world.opencode_sessions()[root]['active_polls'], -1, 'the root is still active')

        # Inside the retry backoff: no new selection, no second task, despite the other Backlog Issue.
        self.drive('alpha', 2)
        self.assertEqual(len(self.sessions('selection')), 1)
        self.assertEqual(len(self.sessions('code')), 1)
        self.assertEqual(len(self.roots('alpha issue #')), 1)

        # The surviving work finishes: after a few polls the root and subagent go inactive.
        self.world.set_active_polls(root, 2)
        self.world.set_active_polls(self.world_child_id('explore'), 3)

        # A restarted worker only observes the existing native execution until the subagent drains.
        self.expire_retries('alpha')
        self.drive('alpha', 1)
        self.assertFalse([r for r in self.log_rows() if r.get('kind') == 'resume' and r['session_id'] == root])
        self.finish_explore_execution()
        self.drive('alpha', 3)
        self.assertIn('Resuming interrupted root session: ' + root, self.wrapper_log_text())
        self.assertEqual(len(self.roots('alpha issue #')), 1, 'no duplicate root')
        self.assertEqual(len(self.sessions('code')), 1, 'no second coding session')
        resumes = [i for i, r in enumerate(self.log_rows()) if r.get('kind') == 'resume' and r['session_id'] == root]
        self.assertEqual(len(resumes), 1)
        self.assertLess(max(self.polls_containing(self.world_child_id('explore'))), resumes[0],
                        'resume waits for the subagent')
        self.assertEqual(self.checkpoint()['phase'], 'ci')

        # Still in CI: the next Backlog Issue is NOT selected until this task verifiably completes.
        pr = self.open_pr()
        self.gh.set_checks(R, pr['number'], SHA_ISSUE, [{'name': 'required', 'bucket': 'pending'}])
        self.drive('alpha', 1)
        self.assertEqual(len(self.sessions('selection')), 1, 'no new selection while CI is pending')
        self.gh.set_checks(R, pr['number'], SHA_ISSUE, [{'name': 'required', 'bucket': 'pass'}])
        self.drive('alpha', 2)
        self.assertEqual(self.merges()[0][-1], SHA_ISSUE)
        merged = self.gh.pr(R, pr['number'])
        self.gh.set_run(R, merged['merge_commit_sha'], 'completed', 'success')
        self.drive('alpha', 1)
        self.assertIsNone(self.checkpoint())
        self.assertFalse(self.pending_marker().exists())

        self.drive('alpha', 1)  # only now: the next Backlog Issue is selected
        selections = self.sessions('selection')
        self.assertEqual(len(selections), 2)
        merge_row = max(i for i, r in enumerate(self.log_rows()) if r.get('kind') == 'resume' and r['session_id'] == root)
        second_row = [i for i, r in enumerate(self.log_rows()) if r.get('kind') == 'session'
                      and r['session_id'] == selections[1]['session_id']][0]
        self.assertGreater(second_row, merge_row, 'the next task starts only after verified completion')
        self.assertEqual(self.gh.project_status('example-owner/1', second), 'In Progress')


class OperatorStopWhileBusyTests(ActiveSessionBase):
    """#338: a plain update or apply stops the controller while a session is busy. The stop is the controller's
    SIGTERM handler (autonomy-controller.py `stop_signal`), which sets the worker's stop event. The busy wrapper is
    stopped promptly, its checkpoint is kept, nothing is counted as a failure, and the next controller resumes the
    same root to completion."""

    def test_stop_while_busy_keeps_checkpoint_and_the_restarted_controller_resumes_the_same_root(self):
        import threading
        issue = self.add_backlog('Feature S')
        self.world.script('alpha', [
            {'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue},
            # The root and a subagent never go inactive on their own: the wrapper stays in its settle loop.
            {'root_active_polls': -1, 'output': 'coding handed off',
             'descendants': [{'title': 'explore', 'active_polls': -1}]},
        ])
        self.world.script_resume('alpha', 'code', [
            {'actions': [pr_action(issue)],
             'descendants': [{'title': 'review', 'agent': 'oracle', 'outcome': 'succeeded', 'snapshot_tree': 'head',
                              'final_text': 'ORACLE_REVIEW_OUTCOME: approve tree={tree}'}]}])
        self.drive('alpha', 1)  # selection -> In Progress

        # The coding turn runs in the controller's worker thread, as it does in production.
        log_before_stop = len(self.log_rows())  # rows after this index are what the stop itself produced
        stopped_worker = self.world.worker('alpha')
        errors = []

        def coding():
            try:
                stopped_worker.one_iteration()
            except BaseException as exc:  # reported by the assertions below, never swallowed silently
                errors.append(exc)
        thread = threading.Thread(target=coding, name='alpha-coding')
        thread.start()
        root = None
        for _ in range(600):  # wait until the root is busy AND its coding session is logged (bounded)
            roots = [r for r in self.roots('alpha issue #') if r.get('active_polls') == -1]
            logged = [r for r in self.log_rows()[log_before_stop:] if r.get('kind') == 'session'
                      and r.get('phase') == 'code']
            if roots and logged:
                root = roots[0]['id']
                break
            time.sleep(0.05)
        self.assertIsNotNone(root, 'the coding root must be busy, and logged, before the stop')
        self.assertEqual(logged[0]['session_id'], root, 'the logged coding session is the busy root')

        # SIGTERM equivalent: the controller's stop event, set while the session is still busy.
        stop_at = time.monotonic()
        self.world.stop.set()
        thread.join(timeout=60)
        stop_took = time.monotonic() - stop_at
        self.assertFalse(thread.is_alive(), 'the worker returns after the stop')
        self.assertEqual(errors, [])
        # (a) the stop completes without waiting for the session to finish. The session never ends on its own here,
        # so the worker can only return through the stop path. The bound is the wrapper's 30 s SIGTERM grace, not a
        # tight latency target: a shared host can be slow, and a real stop measured well under 2 s.
        self.assertLess(stop_took, 30, f'a busy stop took {stop_took:.1f}s')
        # The wrapper's memory-interrupt step (interrupt_memory_session -> --interrupt-owned) ends the owned tree after
        # the stop, so the root is interrupted, not left busy. Only the owned root and its subagent are interrupted.
        interrupted = [r['session_id'] for r in self.log_rows() if r.get('kind') == 'interrupt']
        self.assertIn(root, interrupted, 'the owned root is interrupted by the stop')
        self.assertEqual(self.world.opencode_sessions()[root]['active_polls'], 0)

        # (b) the checkpoint and marker are kept; nothing is counted as a failure, backoff, retry or handoff.
        self.assertEqual(self.checkpoint()['kind'], 'issue')
        self.assertEqual(self.checkpoint()['number'], issue)
        self.assertEqual(self.marker_doc()['session_id'], root, 'the marker still names the same root')
        self.assertEqual(cdb.read_retries(self.world.worker('alpha')), {},
                         'a stop is not a failure: no retry or backoff is recorded')
        self.assertEqual(self.checkpoint().get('retry_same_task'), None)
        self.assertEqual(self.marker_doc().get('resume_attempts', 0), 0,
                         'no recovery turn was admitted for the stopped run')
        after_stop = self.log_rows()[log_before_stop:]
        self.assertFalse([r for r in after_stop if r.get('kind') == 'resume'],
                         'no recovery turn ran during the stop')
        self.assertEqual(len(self.sessions('code')), 1, 'no second coding session (no handoff, no fresh root)')
        self.assertEqual(len(self.roots('alpha issue #')), 1, 'no fresh root was created')

        # (c) a new controller (new stop event, as a restarted process has) resumes the same root to completion.
        self.world.stop = threading.Event()
        self.world.set_active_polls(root, 2)
        self.world.set_active_polls(self.world_child_id('explore'), 2)
        self.expire_retries('alpha')
        self.drive('alpha', 1)  # the restarted worker only observes the native execution until the subagent drains
        self.finish_explore_execution()
        self.drive('alpha', 3)
        self.assertIn('Resuming interrupted root session: ' + root, self.wrapper_log_text())
        self.assertEqual(len(self.roots('alpha issue #')), 1, 'the restarted controller reuses the same root')
        self.assertEqual(len(self.sessions('code')), 1, 'no second coding session after the restart')
        resumes = [r for r in self.log_rows() if r.get('kind') == 'resume' and r['session_id'] == root]
        self.assertEqual(len(resumes), 1, 'the task resumes exactly once')
        self.assertEqual(self.checkpoint()['phase'], 'ci')


class ApiOutageTests(ActiveSessionBase):
    def test_unallocated_marker_retries_exact_id_after_rejected_create(self):
        import secrets
        sid = 'ses_' + secrets.token_hex(16)
        title = 'alpha code #1 [guard:alloc-1]'
        self.seed_marker(sid, title=title, status='starting')
        marker = self.marker_doc()
        marker.update(session_allocated=False, requested_title='alpha code #1')
        self.pending_marker().write_text(json.dumps(marker), encoding='utf-8')
        self.world.set_fault(path='/api/session', fail=1)
        rc, out = self.direct('run', '--auto', '--title', 'x', 'PROMPT', quota=True)
        self.assertEqual(rc, WRAPPER_RC_BLOCKED, out)
        self.assertTrue(self.pending_marker().exists(), 'failed POST never clears allocation marker')
        self.assertFalse(self.world.opencode_sessions())
        self.world.set_fault()
        self.world.script('alpha', [{'output': 'fresh allocation retry'}])
        rc, out = self.direct('run', '--auto', '--title', 'x', 'PROMPT', quota=True)
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.world.opencode_sessions()), 1)
        self.assertEqual(next(iter(self.world.opencode_sessions())), sid)
        self.assertEqual(len([row for row in self.log_rows() if row.get('kind') == 'session']), 1)

    def test_absent_preallocation_admission_refreshes_the_attempt_start(self):
        # Issue #163 (B1): an absent preallocation (no root yet) is POSTed and admitted as the attempt's first turn, so
        # its start is `started` now, not the stale start of the marker it retries.
        import secrets
        sid = 'ses_' + secrets.token_hex(16)
        title = 'alpha code #1 [guard:absent-1]'
        self.seed_marker(sid, title=title, status='starting')
        marker = self.marker_doc()
        marker.update(session_allocated=False, requested_title='alpha code #1', started=time.time() - 20000)
        self.pending_marker().write_text(json.dumps(marker), encoding='utf-8')
        self.world.script('alpha', [{'output': 'fresh preallocated attempt'}])
        before = time.time()
        rc, out = self.direct('run', '--auto', '--title', 'x', 'PROMPT', quota=True)
        self.assertEqual(rc, 0, out)
        admitted = [r for r in self.log_rows() if r.get('kind') == 'session']
        self.assertEqual(len(admitted), 1, 'the retried preallocation runs once')
        self.assertEqual(admitted[0]['session_id'], sid, 'on the preallocated ID, not a new root')
        self.assertIsNotNone(admitted[0].get('marker_started'))
        self.assertGreaterEqual(admitted[0]['marker_started'], before,
                                'the attempt start is the admission time, not the stale allocation start')
        self.assertFalse(self.pending_marker().exists(), 'the verified completion releases the marker')

    def test_unallocated_marker_adopts_committed_exact_allocation_after_lost_post_response(self):
        import secrets
        sid = 'ses_' + secrets.token_hex(16)
        title = 'alpha code #1 [guard:alloc-2]'
        self.world.script('alpha', [{'output': 'resumed allocation'}])
        self.world.opencode_store(lambda doc: doc.setdefault('faults', {}).__setitem__('post_commit_response', True))
        rc, out = self.direct('run', '--auto', '--title', 'x', 'PROMPT', quota=True)
        self.assertEqual(rc, WRAPPER_RC_BLOCKED, out)
        marker = self.marker_doc()
        sid = marker['session_id']
        title = marker['title']
        self.assertFalse(marker['session_allocated'])
        self.assertEqual(len(self.world.opencode_sessions()), 1, 'POST committed despite lost response')
        self.world.opencode_store(lambda doc: doc.get('faults', {}).pop('post_commit_response', None))
        rc, out = self.direct('run', '--auto', '--title', 'x', 'PROMPT', quota=True)
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.world.opencode_sessions()), 1)
        session = self.world.opencode_sessions()[sid]
        self.assertEqual(session['title'], title)
        self.assertEqual(session['metadata']['autocontroller'], {'project': 'alpha', 'root': True})
        self.assertFalse(self.pending_marker().exists(), 'successful same-ID task completion releases the marker')

    def test_unrelated_or_ambiguous_404_never_clears_preallocation_marker(self):
        import secrets
        for response in ({'message': 'HTTP 404 unrelated'},
                         {'_tag': 'SessionNotFoundError', 'sessionID': 'ses_other'}):
            with self.subTest(response=response):
                sid = 'ses_' + secrets.token_hex(16)
                title = 'alpha code #1 [guard:404]'
                self.seed_marker(sid, title=title, status='starting')
                marker = self.marker_doc()
                marker.update(session_allocated=False, requested_title='alpha code #1')
                self.pending_marker().write_text(json.dumps(marker), encoding='utf-8')
                self.world.opencode_store(lambda doc, r=response: doc.setdefault('faults', {}).__setitem__('not_found_response', r))
                rc, out = self.direct('run', '--auto', '--title', 'x', 'PROMPT', quota=True)
                self.assertEqual(rc, WRAPPER_RC_BLOCKED, out)
                self.assertTrue(self.pending_marker().exists())
                self.assertFalse(self.world.opencode_sessions())
                self.world.opencode_store(lambda doc: doc.get('faults', {}).pop('not_found_response', None))

    def test_closed_code_mode_child_shutdown_is_stopped_only_with_positive_self_marker(self):
        import e2e_opencode as op
        root, child = 'ses_closed_root', 'ses_closed_child'
        self.seed_marker(root, status='running')
        self.seed_root(root)
        self.seed_child(child, root)
        op._execution(self.world.e2e, root, 'started')
        op._execution(self.world.e2e, root, 'interrupted', reason='user')
        op._execution(self.world.e2e, child, 'started')
        op._execution(self.world.e2e, child, 'interrupted', reason='shutdown')
        def evidence(doc):
            doc['sessions'][child]['metadata'] = {'codemodeAgent': {
                'childID': child, 'structured': False, 'closed': True}}
        self.world.opencode_store(evidence)
        rc, out = self.direct('--observe-pending', quota=True)
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(out)['state'], 'stopped')
        self.assertTrue(self.pending_marker().exists(), 'closure never treats child closure as root success')

    def test_closed_child_still_requires_inactive_empty_unfinished_subtree(self):
        import e2e_opencode as op
        for case in ('unmarked', 'malformed', 'active', 'inbox', 'job', 'foreign'):
            with self.subTest(case=case):
                root, child = 'ses_tree_root', 'ses_tree_child'
                self.seed_marker(root, status='running')
                self.seed_root(root)
                self.seed_child(child, root, active_polls=-1 if case == 'active' else 0)
                op._execution(self.world.e2e, root, 'started')
                op._execution(self.world.e2e, root, 'interrupted', reason='user')
                op._execution(self.world.e2e, child, 'started')
                op._execution(self.world.e2e, child, 'interrupted', reason='shutdown')
                def evidence(doc, case=case, child=child):
                    if case not in {'unmarked', 'malformed'}:
                        doc['sessions'][child]['metadata'] = {'codemodeAgent': {
                            'childID': child, 'structured': False, 'closed': True}}
                    elif case == 'malformed':
                        doc['sessions'][child]['metadata'] = {'codemodeAgent': {
                            'childID': 'ses_someone_else', 'structured': False, 'closed': True}}
                    if case == 'inbox': doc.setdefault('inbox', {})[child] = [{'id': 'pending'}]
                    if case == 'job': doc.setdefault('jobs', {})[child] = [{'id': 'unfinished', 'sessionID': child}]
                self.world.opencode_store(evidence)
                if case == 'foreign':
                    self.world.seed_opencode_session('ses_foreign', title='foreign', directory=self.checkout,
                                                     active_polls=-1)
                rc, out = self.direct('--observe-pending', quota=True)
                self.assertEqual(rc, 2 if case == 'foreign' else 0, out)
                if case == 'foreign':
                    self.assertIn('Foreign active project session', out)
                    self.assertTrue(self.pending_marker().exists())
                elif case in {'unmarked', 'malformed'}:
                    self.assertEqual(json.loads(out)['state'], 'active')
                elif case == 'active':
                    self.assertEqual(json.loads(out)['state'], 'active')
                else:
                    self.assertEqual(json.loads(out)['state'], 'unresolved')
                self.assertTrue(self.pending_marker().exists())
                self.world.opencode_store(lambda doc, child=child: (doc.get('inbox', {}).pop(child, None),
                                                       doc.get('jobs', {}).pop(child, None)))
                if case == 'foreign':
                    self.world.opencode_store(lambda doc: doc['sessions'].pop('ses_foreign', None))

    def test_api_down_during_settle_exits_78_keeps_the_marker_then_the_same_root_resumes(self):
        self.seed_marker('ses_outage_root', status='running')
        self.seed_root('ses_outage_root', active_polls=1)
        # Path-scoped fault: the first /api/session/active poll (recovery adoption) passes and reports
        # the root active, consuming its last lifetime poll; the next poll (the settle loop) fails.
        self.world.set_fault(path='/api/session/active', skip=1, fail=1)
        rc, out = self.direct('run', '--auto', '--title', 'x', 'PROMPT')
        self.assertEqual(rc, WRAPPER_RC_BLOCKED, out)
        marker = self.marker_doc()
        self.assertEqual(marker['session_id'], 'ses_outage_root')
        self.assertEqual(self.world.opencode_sessions()['ses_outage_root']['active_polls'], 0,
                         'the first poll reported the root active and consumed its last lifetime poll')
        self.assertFalse(self.world.sessions('code'), 'no new work was started')

        # API back: the same root is resumed once and the marker is removed.
        self.world.set_fault()
        self.world.script_resume('alpha', 'code', [{}])
        rc, out = self.direct('run', '--auto', '--title', 'x', 'PROMPT')
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.pending_marker().exists())
        self.assertEqual(len([r for r in self.log_rows() if r.get('kind') == 'resume'
                              and r['session_id'] == 'ses_outage_root']), 1)

    def test_controller_keeps_checkpoint_and_starts_no_work_while_the_api_is_down(self):
        issue = self.add_backlog('Feature E')
        self.world.script('alpha', [
            {'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue},
            # The root never goes inactive on its own, so the cycle timeout kills the wrapper mid-settle.
            {'root_active_polls': -1, 'output': 'coding handed off'},
            {'output': 'AUTOCONTROLLER_SELECT_ISSUE #999'},
        ])
        self.world.script_resume('alpha', 'code', [{'actions': [pr_action(issue)]}])
        self.world.cycle_timeout_seconds = 4
        self.drive('alpha', 1)  # selection
        self.drive('alpha', 1)  # coding: killed mid-cycle, the marker records the root
        self.world.cycle_timeout_seconds = 60
        root = self.marker_doc()['session_id']
        self.assertEqual(self.checkpoint()['kind'], 'issue')

        # The API goes down, and the retry backoff expires: the controller runs the wrapper again.
        self.world.set_fault(path=None, fail=-1)
        before = len(self.log_rows())
        try:
            self.expire_retries('alpha')
            self.drive('alpha', 3)
        finally:
            self.world.set_fault()
        new_rows = self.log_rows()[before:]
        self.assertEqual(len(self.sessions('selection')), 1, 'no selection while the API is down')
        self.assertEqual(len(self.sessions('code')), 1, 'no new coding session while the API is down')
        self.assertFalse([r for r in new_rows if r.get('kind') in ('session', 'resume')], 'no session or resume turn')
        self.assertEqual(self.checkpoint()['kind'], 'issue', 'the checkpoint is preserved')
        self.assertEqual(self.marker_doc()['session_id'], root, 'the pending marker still names the same root')

    def test_interrupt_owned_with_api_down_fails_closed_and_keeps_the_marker(self):
        self.seed_marker('ses_api_root', status='running')
        self.seed_root('ses_api_root', active_polls=-1)
        self.world.set_fault(path=None, fail=-1)
        try:
            rc, out = self.direct('--interrupt-owned')
        finally:
            self.world.set_fault()
        self.assertEqual(rc, 2, out)
        self.assertIn('INTERRUPT NOT VERIFIED', out)
        self.assertFalse([r for r in self.log_rows() if r.get('kind') == 'interrupt'], 'nothing was interrupted')
        self.assertEqual(self.marker_doc()['session_id'], 'ses_api_root', 'the marker still names the owned root')
        self.assertTrue(self.pending_marker().exists(), 'the pending marker is kept for a later retry')


class ClearUnstartedTests(ActiveSessionBase):
    """`--clear-unstarted` on a session-bearing marker (issue #99): cleared only when nothing ever started."""

    def seed_owned_root(self, sid: str) -> None:
        """An allocated root as the guard creates it: the checkout, the marker title and the ownership metadata."""
        self.seed_root(sid)
        self.world.opencode_store(lambda doc: doc['sessions'][sid].update(
            metadata={'autocontroller': {'project': 'alpha', 'root': True}}))

    def test_allocated_owned_root_with_no_execution_is_cleared(self):
        # A guarded run whose `opencode run` failed before any execution leaves status `running`.
        self.seed_marker('ses_unstarted', status='running')
        self.seed_owned_root('ses_unstarted')
        rc, out = self.direct('--clear-unstarted', quota=True)
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.pending_marker().exists(), 'the unstarted marker is removed')

    def test_reuse_admission_refreshes_the_attempt_start_of_an_unstarted_allocation(self):
        # Issue #163: the verified unstarted reuse admits the attempt's first turn, so its start is `started` now,
        # not the allocation's old start (which would expire the new attempt at once).
        import secrets
        sid = 'ses_' + secrets.token_hex(16)
        title = 'alpha code #1 [guard:1-1]'  # the title seed_owned_root gives its root; the marker must match it
        self.seed_marker(sid, title=title, status='running')
        marker = self.marker_doc()
        marker.update(session_allocated=True, started=time.time() - 20000)
        self.pending_marker().write_text(json.dumps(marker), encoding='utf-8')
        self.seed_owned_root(sid)
        self.world.script('alpha', [{'output': 'reused the original prompt'}])
        before = time.time()
        rc, out = self.direct('run', '--auto', '--title', 'x', 'PROMPT', quota=True)
        self.assertEqual(rc, 0, out)
        admitted = [r for r in self.log_rows() if r.get('kind') == 'session']
        self.assertEqual(len(admitted), 1, 'the reuse admission runs the original root once')
        self.assertEqual(admitted[0]['session_id'], sid, 'and starts no new root')
        self.assertIsNotNone(admitted[0].get('marker_started'))
        self.assertGreaterEqual(admitted[0]['marker_started'], before,
                                'the attempt start is the admission time, not the allocation start')
        self.assertFalse(self.pending_marker().exists(), 'the verified completion releases the marker')

    def test_owned_root_with_a_started_execution_is_preserved(self):
        import e2e_opencode as op
        self.seed_marker('ses_started', status='running')
        self.seed_owned_root('ses_started')
        op._execution(self.world.e2e, 'ses_started', 'started')
        op._execution(self.world.e2e, 'ses_started', 'failed', reason='scripted-exit')
        rc, out = self.direct('--clear-unstarted', quota=True)
        self.assertEqual(rc, 2, out)
        self.assertIn('UNSTARTED QUOTA MARKER PRESERVED', out)
        self.assertTrue(self.pending_marker().exists(), 'a root that ever executed keeps its marker')

    def test_duplicate_title_root_that_ran_to_success_is_preserved(self):
        # The marker names an unstarted root, but a second root with the same guard title has run to success.
        import e2e_opencode as op
        self.seed_marker('ses_unstarted', status='running')
        self.seed_owned_root('ses_unstarted')
        self.seed_owned_root('ses_duplicate')
        op._execution(self.world.e2e, 'ses_duplicate', 'started')
        op._execution(self.world.e2e, 'ses_duplicate', 'succeeded')
        rc, out = self.direct('--clear-unstarted', quota=True)
        self.assertEqual(rc, 2, out)
        self.assertIn('UNSTARTED QUOTA MARKER PRESERVED', out)
        self.assertTrue(self.pending_marker().exists(), 'an ambiguous title keeps the marker')

    def test_owned_root_without_ownership_metadata_is_preserved(self):
        # An unmarked root at the marker's exact id is not proven to be ours, so the marker is kept.
        self.seed_marker('ses_foreign_root', status='running')
        self.seed_root('ses_foreign_root')
        rc, out = self.direct('--clear-unstarted', quota=True)
        self.assertEqual(rc, 2, out)
        self.assertIn('UNSTARTED QUOTA MARKER PRESERVED', out)
        self.assertTrue(self.pending_marker().exists(), 'a root without the owner metadata keeps the marker')


class InterruptOwnedTests(ActiveSessionBase):
    def test_interrupts_owned_root_then_descendants_never_the_foreign_root(self):
        self.seed_marker('ses_owned')
        self.seed_root('ses_owned', active_polls=-1)
        self.seed_child('ses_owned_child', 'ses_owned', active_polls=-1)
        self.seed_child('ses_owned_grandchild', 'ses_owned_child', active_polls=-1)
        self.world.seed_opencode_session('ses_foreign', title='someone else', directory=self.checkout,
                                         active_polls=-1)
        # Each owned interrupt takes 0.7 s, so the first drain round takes about 2.1 s, longer than the 2 s deadline of
        # the short-drain opt-in. A successful drain must finish under the product deadline, whatever the host speed.
        self.world.opencode.write_text(f'#!/bin/sh\ncase "$*" in */interrupt) sleep 0.7;; esac\n'
                                       f'exec {sys.executable} {ew.FAKE_OPENCODE} "$@"\n', encoding='utf-8')
        rc, out = self.direct('--interrupt-owned')
        self.assertEqual(rc, 0, out)
        interrupts = [r['session_id'] for r in self.log_rows() if r.get('kind') == 'interrupt']
        self.assertEqual(interrupts[0], 'ses_owned', 'the root is interrupted first')
        self.assertEqual(set(interrupts), {'ses_owned', 'ses_owned_child', 'ses_owned_grandchild'})
        self.assertNotIn('ses_foreign', interrupts)

    def test_forced_removal_helper_interrupts_the_owned_root_through_the_real_wrapper(self):
        # #328: lifecycle_removal.interrupt_owned_for_removal builds the env and argv the controller uses. Run it with the
        # real launcher as the install's wrapper: the owned root is interrupted and the foreign session is not.
        import lifecycle_removal
        self.seed_marker('ses_removed')
        self.seed_root('ses_removed', active_polls=-1)
        self.world.seed_opencode_session('ses_foreign', title='someone else', directory=self.checkout,
                                         active_polls=-1)
        install = self.tmp / 'install'
        (install / 'state').mkdir(parents=True)
        # The install's wrapper is the real one (the launcher that loads it by path); the managed launcher is the world's
        # OpenCode shim. The helper derives both from the install directory, as it does in production.
        install.joinpath('opencode-project-safe.py').symlink_to(ew.REAL_WRAPPER)
        install.joinpath('managed_runtime.py').symlink_to(self.world.opencode)
        (install / 'state' / storage.DB_NAME).symlink_to(self.world.state / storage.DB_NAME)
        env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(self.tmp)}
        lifecycle_removal.interrupt_owned_for_removal(install, 'example-owner/alpha',
                                                      {'directory': self.checkout}, 'alpha', environ=env)
        interrupts = [r['session_id'] for r in self.log_rows() if r.get('kind') == 'interrupt']
        self.assertIn('ses_removed', interrupts)
        self.assertNotIn('ses_foreign', interrupts)

    def test_ignored_interrupt_is_not_verified_and_exits_non_zero(self):
        self.seed_marker('ses_stubborn')
        self.seed_root('ses_stubborn', active_polls=-1, ignore_interrupts=True)
        rc, out = self.direct('--interrupt-owned', timeout=60, short_drain=True)
        self.assertEqual(rc, 2, out)
        self.assertIn('did not drain', out)

    # Issue #133: background jobs of the owned tree are cancelled, and an owned tree that stopped with a job left
    # behind is not proven drained until that job is gone.
    def seed_stopped_tree(self, root: str, child: str) -> None:
        """A root and child that both ran and were interrupted by the user: stopped, with no active lifetime."""
        import e2e_opencode as op
        self.seed_marker(root)
        self.seed_root(root)
        self.seed_child(child, root)
        op._execution(self.world.e2e, root, 'started')
        op._execution(self.world.e2e, root, 'interrupted', reason='user')
        op._execution(self.world.e2e, child, 'started')
        op._execution(self.world.e2e, child, 'interrupted', reason='user')

    def cancelled_inbox_items(self) -> list[str]:
        return [r['item_id'] for r in self.log_rows() if r.get('kind') == 'inbox_cancel']

    def test_orphaned_job_on_a_stopped_owned_tree_is_cancelled_and_unblocks_observation(self):
        # A stopped root whose background job is still listed. Cancelling it queues a cancellation notice in the
        # child's inbox and wakes the child; the drain must cancel the notice and leave the child inactive.
        self.seed_stopped_tree('ses_orphan_root', 'ses_orphan_child')
        self.seed_job('job_orphan', 'ses_orphan_child')
        rc, out = self.direct('--observe-pending', quota=True)
        self.assertEqual((rc, json.loads(out)['state']), (0, 'unresolved'), 'the stale job blocks observation')
        rc, out = self.direct('--interrupt-owned')
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.cancelled_jobs(), ['job_orphan'])
        self.assertEqual(self.cancelled_inbox_items(), ['notice_job_orphan'], 'the cancellation notice is cancelled')
        self.assertEqual(self.world.opencode_sessions()['ses_orphan_child']['active_polls'], 0,
                         'the woken owner is interrupted, not left active')
        self.assertFalse(self.world.opencode_store(lambda doc: doc.get('inbox', {}).get('ses_orphan_child')),
                         'no notice is left in the owned inbox')
        rc, out = self.direct('--observe-pending', quota=True)
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(out)['state'], 'stopped', 'the drained tree is observed as stopped')
        self.assertTrue(self.pending_marker().exists(), 'the marker is kept for recovery')

    def test_job_that_survives_cancel_fails_closed_and_keeps_the_marker(self):
        self.seed_stopped_tree('ses_stuck_root', 'ses_stuck_child')
        self.seed_job('job_stuck', 'ses_stuck_child', ignore_cancel=True)
        rc, out = self.direct('--interrupt-owned', short_drain=True)
        self.assertEqual(rc, 2, out)
        self.assertIn('INTERRUPT NOT VERIFIED', out)
        self.assertIn('did not drain', out)
        self.assertTrue(self.pending_marker().exists(), 'the marker is kept for a later retry')

    def test_failed_job_cancel_fails_closed_and_keeps_the_marker(self):
        self.seed_stopped_tree('ses_cancel_fail_root', 'ses_cancel_fail_child')
        self.seed_job('job_cancel_fail', 'ses_cancel_fail_child')
        self.world.set_fault(path_contains='/cancel', fail=-1)
        try:
            rc, out = self.direct('--interrupt-owned')
        finally:
            self.world.set_fault()
        self.assertEqual(rc, 2, out)
        self.assertIn('INTERRUPT NOT VERIFIED', out)
        self.assertEqual(self.cancelled_jobs(), [], 'no cancellation was recorded')
        self.assertTrue(self.pending_marker().exists(), 'the marker is kept for a later retry')

    def test_foreign_session_and_its_jobs_are_never_interrupted_or_cancelled(self):
        self.seed_stopped_tree('ses_iso_root', 'ses_iso_child')
        self.seed_job('job_owned', 'ses_iso_child')
        self.world.seed_opencode_session('ses_foreign', title='someone else', directory=self.checkout,
                                         active_polls=-1)
        self.seed_job('job_foreign', 'ses_foreign')
        self.world.opencode_store(lambda doc: doc.setdefault('inbox', {}).setdefault('ses_foreign', []).append(
            {'id': 'foreign_notice', 'type': 'synthetic'}))
        rc, out = self.direct('--interrupt-owned')
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.cancelled_jobs(), ['job_owned'], 'only the owned job is cancelled')
        self.assertEqual(self.cancelled_inbox_items(), ['notice_job_owned'], 'only the owned notice is cancelled')
        self.assertFalse([r for r in self.log_rows() if r.get('kind') == 'interrupt' and r['session_id'] == 'ses_foreign'])
        foreign_jobs = self.world.opencode_store(lambda doc: doc['jobs']['ses_foreign'])
        self.assertEqual([j['id'] for j in foreign_jobs], ['job_foreign'], 'the foreign job is still listed')
        foreign_inbox = self.world.opencode_store(lambda doc: doc['inbox']['ses_foreign'])
        self.assertEqual([i['id'] for i in foreign_inbox], ['foreign_notice'], 'the foreign inbox item is untouched')
        self.assertEqual(self.world.opencode_sessions()['ses_foreign']['active_polls'], -1, 'the foreign session is still active')

    def test_job_listed_under_the_owned_tree_with_a_foreign_owner_fails_closed(self):
        self.seed_stopped_tree('ses_misfiled_root', 'ses_misfiled_child')
        self.seed_job('job_misfiled', 'ses_misfiled_child', owner='ses_someone_else')
        rc, out = self.direct('--interrupt-owned')
        self.assertEqual(rc, 2, out)
        self.assertIn('outside the owned tree', out)
        self.assertEqual(self.cancelled_jobs(), [], 'a job whose owner is not in the owned tree is never cancelled')
        self.assertTrue(self.pending_marker().exists())


class FreshRootAfterRecoveryTimeoutTests(ActiveSessionBase):
    """Issue #85: a timed-out recovery root is retired (interrupted and proven inactive), then a fresh
    root starts for the same task. The old root session is kept, never deleted."""

    class _FreshRootRequest:
        """The fresh-root request of the owned task, read from controller.db (task_recovery.fresh_root_due)."""
        def __init__(self, worker):
            self.worker = worker

        def exists(self):
            return self.worker.budget.fresh_root_due() is not None

    def fresh_flag(self):
        return self._FreshRootRequest(self.world.worker('alpha'))

    def script_task(self, issue: int):
        self.world.script('alpha', [
            {'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue},
            # The coding root and a subagent never go inactive: the cycle timeout kills the wrapper.
            {'root_active_polls': -1, 'output': 'coding handed off',
             'descendants': [{'title': 'explore', 'active_polls': -1}]},
            # The fresh root finishes the task.
            {'output': 'fresh root finished', 'actions': [pr_action(issue)]},
        ])

    def time_out_initial_and_recovery_runs(self) -> str:
        """A timeout only requests retirement once a recovery turn was actually admitted."""
        self.world.cycle_timeout_seconds = 4
        self.drive('alpha', 1)
        root = self.marker_doc()['session_id']
        self.assertFalse(self.fresh_flag().exists(), 'an initial-run timeout is a plain retry')
        self.expire_retries('alpha')
        # The initial attempt's 4 s budget has passed, but the restored attempt is still owned and inside its budget:
        # observe it under a budget it has not exceeded (the deadline itself is covered by PendingDeadlineTests).
        self.world.cycle_timeout_seconds = 60
        self.drive('alpha', 1)
        self.assertFalse(self.fresh_flag().exists(), 'restored active work is observed, not retried')
        self.assertFalse(any(row.get('kind') == 'resume' and row['session_id'] == root for row in self.log_rows()))
        self.world.set_active_polls(root, 0)
        self.world.set_active_polls(self.world_child_id('explore'), 0)
        self.finish_explore_execution()
        self.world.script_resume('alpha', 'code', [{'root_active_polls': -1}])
        # The recovery turn starts only after the wrapper's pre-resume work (~1.1 s unloaded: verify_v2_service,
        # recovery, verify_native_agents). The 4 s budget above kills the initial run; this drive must reach the
        # resume and then hit its deadline, so it gets a budget with margin. The deadline is still real: the
        # recovery root stays active, so the wrapper is killed at 10 s.
        self.world.cycle_timeout_seconds = 10
        self.drive('alpha', 1)
        self.assertTrue(self.fresh_flag().exists(), 'an admitted recovery timeout requests a fresh root')
        self.assertEqual(self.marker_doc()['session_id'], root)
        self.assertEqual(self.world.opencode_sessions()[root]['active_polls'], -1)
        self.expire_retries('alpha')
        return root

    def terminal_recovery(self, root):
        import e2e_opencode as op

        self.world.set_active_polls(root, 0)
        op._execution(self.world.e2e, root, 'interrupted', reason='user')

    def test_recovery_timeout_retires_the_old_root_then_starts_a_fresh_root_for_the_same_task(self):
        issue = self.add_backlog('Feature E')
        self.script_task(issue)

        # Dirty feature-branch checkout owned by the task: one modified tracked file, uncommitted.
        self.world.cycle_timeout_seconds = 4
        self.drive('alpha', 1)  # selection -> In Progress, checkpoint created
        checkpoint_before = self.checkpoint()
        e2e_git(['switch', '-q', '-c', 'feature/e-work'], cwd=self.checkout)
        branch_before = e2e_git(['branch', '--show-current'], cwd=self.checkout).strip()
        tracked = Path(self.checkout) / 'README.md'
        dirty_text = 'uncommitted work for issue #85\n'
        tracked.write_text(dirty_text, encoding='utf-8')
        self.assertTrue(e2e_git(['status', '--porcelain'], cwd=self.checkout).strip(), 'checkout is dirty')

        old_root = self.time_out_initial_and_recovery_runs()
        self.terminal_recovery(old_root)
        self.world.cycle_timeout_seconds = 60
        with self.assertLogs('autonomous-dev', level='INFO') as logs:
            self.drive('alpha', 1)  # retire the positively stopped root, then start a fresh root
        self.assertIn('timed-out project recovery marker retired before fresh admission', '\n'.join(logs.output))

        # The dirty checkout, its branch and the checkpoint survive the retire and the fresh root.
        self.assertEqual(tracked.read_text(encoding='utf-8'), dirty_text, 'uncommitted content survives')
        self.assertEqual(e2e_git(['branch', '--show-current'], cwd=self.checkout).strip(), branch_before)
        checkpoint_after = self.checkpoint()
        # The fresh root's scripted step opens the PR, so the same drive advances the phase to 'ci'.
        # Identity fields must not change; phase is asserted only as the normal code -> ci progression.
        for field in ('kind', 'number', 'url'):
            self.assertEqual(checkpoint_after[field], checkpoint_before[field], field)
        self.assertEqual(checkpoint_before['phase'], 'code')
        self.assertEqual(checkpoint_after['phase'], 'ci')

        rows = self.log_rows()
        interrupts = [r for r in rows if r.get('kind') == 'interrupt']
        self.assertFalse(interrupts, 'a positively stopped root needs no controller interruption')
        code = self.sessions('code')
        self.assertEqual(len(code), 2, 'exactly one fresh coding root after the initial and the recovery run')
        fresh = code[1]
        self.assertIn('#%d' % issue, fresh['prompt'], 'the fresh root carries the same task')
        self.assertNotEqual(fresh['session_id'], old_root)
        fresh_index = next(i for i, row in enumerate(rows) if row.get('kind') == 'session'
                           and row['session_id'] == fresh['session_id'])
        self.assertNotIn(old_root, rows[fresh_index - 1].get('ids', []), 'old root is inactive before fresh admission')
        self.assertIn(old_root, self.world.opencode_sessions(), 'the old session is kept, never deleted')
        self.assertFalse(self.fresh_flag().exists(), 'the flag is consumed by the retire step')
        self.assertEqual(self.checkpoint()['number'], issue)

    def test_undrained_old_root_blocks_the_fresh_root_until_it_drains(self):
        issue = self.add_backlog('Feature F')
        self.script_task(issue)

        self.drive('alpha', 1)  # selection
        root = self.time_out_initial_and_recovery_runs()
        self.world.cycle_timeout_seconds = 60
        self.drive('alpha', 1)  # observation defers retirement while the root is active
        self.assertTrue(self.fresh_flag().exists(), 'flag kept while the old root is not verified inactive')
        self.assertEqual(self.marker_doc()['session_id'], root, 'marker kept')
        self.assertEqual(len(self.sessions('code')), 1, 'no fresh root while the old root is active')
        self.assertEqual(self.world.opencode_sessions()[root]['active_polls'], -1)
        self.assertFalse(any(row.get('kind') == 'interrupt' for row in self.log_rows()))

        # An empty active snapshot still cannot prove the previously started recovery turn stopped.
        self.world.set_active_polls(root, 0)
        self.drive('alpha', 1)
        self.assertTrue(self.fresh_flag().exists())
        self.assertEqual(len(self.sessions('code')), 1)
        self.terminal_recovery(root)
        self.expire_retries('alpha')
        self.drive('alpha', 1)
        self.assertEqual(len(self.sessions('code')), 2, 'the fresh root starts once the old root drained')
        self.assertFalse(self.fresh_flag().exists())

    def test_flag_without_a_marker_or_active_root_starts_exactly_one_fresh_root(self):
        issue = self.add_backlog('Feature G')
        self.script_task(issue)

        self.world.cycle_timeout_seconds = 4
        self.drive('alpha', 1)  # selection
        self.drive('alpha', 1)  # initial coding run killed; marker and checkpoint kept
        root = self.marker_doc()['session_id']
        self.world.set_active_polls(root, 0)
        self.world.set_active_polls(self.world_child_id('explore'), 0)
        self.pending_marker().unlink()
        self.world.worker('alpha').budget.request_fresh_root('timeout')
        self.expire_retries('alpha')

        self.world.cycle_timeout_seconds = 60
        self.drive('alpha', 1)  # no marker to retire: the flag is consumed, one fresh root starts
        self.assertFalse(self.fresh_flag().exists())
        self.assertEqual(len(self.sessions('code')), 2)
        self.assertEqual(len(self.roots('alpha issue #')), 2)


class PendingDeadlineTests(ActiveSessionBase):
    """Issue #163 slice A: an owned pending attempt past its wall-clock budget is stopped and its root retired."""

    def seed_expired_attempt(self, issue: int, *, started_ago: float, ignore_interrupts: bool = False) -> str:
        """An owned, still-active root whose guard is gone (dead pid) and whose attempt started `started_ago` s ago."""
        import e2e_opencode as op
        sid = 'ses_deadline_root'
        title = f'alpha issue #{issue} [guard:dl-1]'
        self.seed_root(sid, title=title, active_polls=-1, ignore_interrupts=ignore_interrupts)
        op._execution(self.world.e2e, sid, 'started')
        dead = subprocess.Popen([sys.executable, '-c', 'pass'])
        dead.wait()
        started = time.time() - started_ago
        cdb.seed_checkpoint(self.world.worker('alpha'), {'kind': 'issue', 'number': issue, 'url': '',
                                                         'phase': 'code', 'started': started})
        cdb.seed_marker(self.world.state, 'alpha', {'title': title, 'status': 'running', 'session_id': sid,
                                                    'pid': dead.pid, 'boot_id': None, 'opencode': 'v2',
                                                    'started': started})
        return sid

    def test_expired_attempt_is_interrupted_retired_and_the_same_task_gets_one_fresh_root(self):
        issue = self.add_backlog('Feature P')
        root = self.seed_expired_attempt(issue, started_ago=20000)
        self.seed_job('job_deadline', root)  # issue #314: the deadline also ends a still-running background shell
        self.world.script('alpha', [{'output': 'fresh root finished', 'actions': [pr_action(issue)]}])
        self.drive('alpha', 1)  # deadline: interrupt, re-observe (stopped), retire, same-task retry
        self.assertEqual([r['session_id'] for r in self.log_rows() if r.get('kind') == 'interrupt'], [root])
        self.assertEqual(self.cancelled_jobs(), ['job_deadline'])
        self.assertFalse(self.pending_marker().exists(), 'the retired attempt marker is released')
        self.assertEqual(self.checkpoint()['number'], issue)
        self.assertTrue(self.checkpoint()['retry_same_task'])
        retry = cdb.read_retries(self.world.worker('alpha'))[f'issue:{issue}']
        self.assertIn('deadline', retry['reason'])
        self.assertFalse(self.sessions('code'), 'no new root is started at expiry')

        self.drive('alpha', 1)  # still inside the retry backoff
        self.assertFalse(self.sessions('code'))

        self.expire_retries('alpha')
        self.drive('alpha', 1)
        code = self.sessions('code')
        self.assertEqual(len(code), 1, 'exactly one fresh root for the same task')
        self.assertNotEqual(code[0]['session_id'], root)
        self.assertIn('#%d' % issue, code[0]['prompt'])
        self.assertEqual(len(self.roots(f'alpha issue #{issue}')), 2, 'the old root is kept, never deleted')
        self.assertEqual(self.checkpoint()['phase'], 'ci')

    def test_ignored_interrupt_keeps_the_attempt_and_starts_no_new_root(self):
        issue = self.add_backlog('Feature Q')
        self.seed_expired_attempt(issue, started_ago=20000, ignore_interrupts=True)
        worker = self.world.worker('alpha')
        # The world's worker strips AUTONOMY_* from os.environ around each iteration, so the opt-in is added to this
        # worker's wrapper environment instead (every wrapper call uses self.env()).
        worker_env = worker.state.env
        with patch.object(worker.state, 'env', lambda: {**worker_env(), 'AUTONOMY_E2E_SHORT_DRAIN': '1'}), \
             patch.object(worker.execution, 'retire_root', wraps=worker.execution.retire_root) as retire, \
             self.assertRaises(ew.ctl.ControllerError):
            worker.one_iteration()
        retire.assert_not_called()  # retirement is never attempted without a verified interrupt
        self.assertTrue(self.pending_marker().exists(), 'the marker is kept when the interrupt is not verified')
        self.assertEqual(self.checkpoint()['number'], issue)
        self.assertFalse(self.checkpoint().get('retry_same_task'))
        self.assertEqual(cdb.read_retries(self.world.worker('alpha')), {}, 'no retry is recorded')
        self.assertFalse(self.sessions('code'), 'no new root is started')


class ModelStallSnapshotTests(ActiveSessionBase):
    """Issue #162: the real read-only `--stall-snapshot` (shape, failures, and foreground work in any owned session)."""

    def seed_log(self, sid: str, events: list[dict]) -> None:
        def change(doc):
            doc.setdefault('event_logs', {})[sid] = events
        self.world.opencode_store(change)

    def snapshot(self) -> tuple[int, dict | None, str]:
        rc, out = self.direct('--stall-snapshot')
        try:
            return rc, json.loads(out.strip().splitlines()[0]), out
        except (ValueError, IndexError):
            return rc, None, out

    def test_snapshot_lists_owned_sessions_jobs_and_busy_flags_when_idle(self):
        self.seed_marker('ses_snap_root')
        self.seed_root('ses_snap_root', active_polls=-1)
        self.seed_child('ses_snap_child', 'ses_snap_root', active_polls=-1)
        self.seed_log('ses_snap_root', [])
        self.seed_log('ses_snap_child', [])
        rc, doc, out = self.snapshot()
        self.assertEqual(rc, 0, out)
        self.assertEqual(doc['root'], 'ses_snap_root')
        self.assertEqual(set(doc['sessions']), {'ses_snap_root', 'ses_snap_child'})
        self.assertEqual(doc['busy'], {'ses_snap_root': False, 'ses_snap_child': False})
        self.assertEqual(doc['jobs'], [])

    def test_open_tool_in_a_sibling_session_reports_busy_without_any_background_job(self):
        # The owned child runs a foreground tool that started before the controller's stream baseline. Foreground
        # tools are not background jobs, so only the durable log shows it.
        self.seed_marker('ses_busy_root')
        self.seed_root('ses_busy_root', active_polls=-1)
        self.seed_child('ses_busy_child', 'ses_busy_root', active_polls=-1)
        self.seed_log('ses_busy_root', [])
        self.seed_log('ses_busy_child', [{'type': 'session.tool.called', 'data': {'sessionID': 'ses_busy_child',
                                                                                 'id': 'tool-1'},
                                          'seq': 1, 'version': 1}])
        rc, doc, out = self.snapshot()
        self.assertEqual(rc, 0, out)
        self.assertEqual(doc['busy'], {'ses_busy_root': False, 'ses_busy_child': True})
        self.assertEqual(doc['jobs'], [])

    def test_finished_tool_is_not_busy(self):
        self.seed_marker('ses_done_root')
        self.seed_root('ses_done_root', active_polls=-1)
        self.seed_log('ses_done_root', [
            {'type': 'session.tool.called', 'data': {'sessionID': 'ses_done_root', 'id': 't9'}, 'seq': 1, 'version': 1},
            {'type': 'session.tool.success', 'data': {'sessionID': 'ses_done_root', 'id': 't9'}, 'seq': 2, 'version': 1}])
        rc, doc, out = self.snapshot()
        self.assertEqual(rc, 0, out)
        self.assertEqual(doc['busy'], {'ses_done_root': False})

    def test_no_marker_fails_closed_with_rc_2(self):
        rc, doc, out = self.snapshot()
        self.assertEqual(rc, 2, out)
        self.assertIsNone(doc)
        self.assertIn('STALL SNAPSHOT FAILED', out)

    def test_marker_without_session_id_fails_closed_with_rc_2(self):
        self.seed_marker(None)
        rc, doc, out = self.snapshot()
        self.assertEqual(rc, 2, out)
        self.assertIsNone(doc)
        self.assertIn('STALL SNAPSHOT FAILED', out)

    def test_log_without_synced_watermark_fails_closed_with_rc_2(self):
        self.seed_marker('ses_unsynced_root')
        self.seed_root('ses_unsynced_root', active_polls=-1)
        self.seed_log('ses_unsynced_root', [])
        self.world.opencode_store(lambda doc: doc.setdefault('event_logs_unsynced', []).append('ses_unsynced_root'))
        rc, doc, out = self.snapshot()
        self.assertEqual(rc, 2, out)
        self.assertIsNone(doc)
        self.assertIn('STALL SNAPSHOT FAILED', out)

    def test_listed_background_job_is_projected_to_its_id_kind_status_and_session(self):
        self.seed_marker('ses_jobs_root')
        self.seed_root('ses_jobs_root', active_polls=-1)
        self.seed_log('ses_jobs_root', [])
        job = {'id': 'job_snap', 'sessionID': 'ses_jobs_root', 'kind': 'shell', 'status': 'running'}
        self.world.opencode_store(lambda doc: doc.setdefault('jobs', {}).setdefault('ses_jobs_root', []).append(job))
        rc, doc, out = self.snapshot()
        self.assertEqual(rc, 0, out)
        self.assertEqual(doc['jobs'], [{'id': 'job_snap', 'kind': 'shell', 'status': 'running',
                                        'sessionID': 'ses_jobs_root'}])


class PreviousGuardTests(ActiveSessionBase):
    def test_live_previous_guard_refuses_recovery_and_preserves_the_marker(self):
        # A live process whose cmdline contains the wrapper's name: the previous guard is still running.
        guard = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', 'opencode-project-safe'])
        self.addCleanup(lambda: (guard.kill(), guard.wait(timeout=10)))
        self.seed_marker('ses_prev')
        marker = self.marker_doc()
        marker['pid'] = guard.pid
        self.pending_marker().write_text(json.dumps(marker), encoding='utf-8')
        self.seed_root('ses_prev', active_polls=0)
        rc, out = self.direct('run', '--auto', '--title', 'x', 'PROMPT')
        self.assertEqual(rc, WRAPPER_RC_BLOCKED, out)
        self.assertIn('Previous guard process is still running', out)
        self.assertEqual(self.marker_doc()['session_id'], 'ses_prev')
        self.assertFalse([r for r in self.log_rows() if r.get('kind') == 'resume'], 'no resume turn')


class ForeignAndAmbiguousTests(ActiveSessionBase):
    def test_foreign_active_root_in_project_dir_refuses_a_new_run_and_is_never_interrupted(self):
        foreign = 'ses_foreign_root'
        self.world.seed_opencode_session(foreign, title='someone else', directory=self.checkout, active_polls=-1)
        issue = self.add_backlog('Feature D')
        self.world.script('alpha', [{'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue}])

        rc, out = self.direct('run', '--auto', '--agent', 'orchestrator', '--title', 'x', 'PROMPT')
        self.assertEqual(rc, WRAPPER_RC_BLOCKED)
        self.assertIn('Active project sessions', out)
        self.assertEqual(len(self.world.opencode_sessions()), 1, 'only the foreign session exists; none created')
        self.assertFalse(self.pending_marker().exists(), 'no marker is written for a refused run')
        self.assertFalse([r for r in self.log_rows() if r.get('kind') == 'interrupt'], 'foreign is never interrupted')

    def test_foreign_root_alongside_the_adopted_root_is_refused_by_settle_and_keeps_the_marker(self):
        # The owned root and a foreign root are both active in the project dir before the run starts;
        # settle sees two roots and refuses. (The foreign root is seeded up front, not mid-settle.)
        self.seed_marker('ses_owned_root', status='running')
        self.seed_root('ses_owned_root', active_polls=-1)
        self.world.seed_opencode_session('ses_intruder', title='intruder', directory=self.checkout, active_polls=-1)
        rc, out = self.direct('run', '--auto', '--title', 'x', 'PROMPT')
        self.assertEqual(rc, WRAPPER_RC_BLOCKED)
        self.assertIn('Unexpected concurrent project root session', out)
        self.assertEqual(json.loads(self.pending_marker().read_text())['session_id'], 'ses_owned_root')
        self.assertFalse([r for r in self.log_rows() if r.get('kind') == 'interrupt'])

    def test_pending_marker_whose_root_differs_from_the_active_root_is_refused(self):
        self.seed_marker('ses_recorded_root')
        self.seed_root('ses_recorded_root', active_polls=0)
        self.seed_root('ses_other_root', title='other', active_polls=-1)
        rc, out = self.direct('run', '--auto', '--title', 'x', 'PROMPT')
        self.assertEqual(rc, WRAPPER_RC_BLOCKED)
        self.assertIn('belongs to different root session(s): ses_other_root', out)
        self.assertEqual(json.loads(self.pending_marker().read_text())['session_id'], 'ses_recorded_root')

    def test_duplicate_title_roots_are_ambiguous_and_refused_by_checkpoint(self):
        self.seed_marker(None, title='alpha issue #9 [guard:1-2]')
        self.seed_root('ses_dup_a', title='alpha issue #9 [guard:1-2]')
        self.seed_root('ses_dup_b', title='alpha issue #9 [guard:1-2]')
        rc, out = self.direct('--checkpoint')
        self.assertEqual(rc, WRAPPER_RC_REFUSED_CHECKPOINT)
        self.assertIn('ambiguous', out)
        self.assertNotIn('session_id', self.marker_doc(), 'an ambiguous title is never checkpointed')

    def test_legacy_marker_with_two_active_roots_is_refused_by_recovery(self):
        legacy = {'status': 'running', 'pid': 0, 'boot_id': None, 'opencode': 'v2', 'agent': 'orchestrator'}
        self.pending_marker().parent.mkdir(parents=True, exist_ok=True)
        self.pending_marker().write_text(json.dumps(legacy), encoding='utf-8')
        self.seed_root('ses_legacy_a', title='one', active_polls=-1)
        self.seed_root('ses_legacy_b', title='two', active_polls=-1)
        rc, out = self.direct('run', '--auto', '--title', 'x', 'PROMPT')
        self.assertEqual(rc, WRAPPER_RC_BLOCKED)
        self.assertIn('Legacy pending marker is ambiguous', out)
        self.assertNotIn('session_id', self.marker_doc())

    def test_active_session_in_another_directory_does_not_block_a_new_run(self):
        # No pending marker, so the run's pre-check must consult the active set. The only active
        # session is outside the project checkout, so the real wrapper must run the task normally.
        other_dir = str(self.tmp / 'elsewhere')
        self.world.seed_opencode_session('ses_elsewhere', title='elsewhere', directory=other_dir, active_polls=-1)
        self.world.script('alpha', [{'output': 'AUTOCONTROLLER_NO_ACTION'}])
        self.world.script_resume('alpha', 'code', [{}])
        rc, out = self.direct('run', '--auto', '--title', 'x', 'PROMPT')
        self.assertEqual(rc, 0, out)
        self.assertNotIn('Active project sessions', out)
        self.assertEqual(len(self.sessions('code')), 1, 'the new run started its own root')
        self.assertFalse([r for r in self.log_rows() if r.get('kind') == 'interrupt'], 'the other session is untouched')

    def test_checkpoint_with_single_active_root_checkpoints_it(self):
        self.seed_marker(None, title='alpha issue #7 [guard:1-3]')
        self.seed_root('ses_single', title='alpha issue #7 [guard:1-3]', active_polls=-1)
        rc, out = self.direct('--checkpoint')
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.marker_doc()['session_id'], 'ses_single')
