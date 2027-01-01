"""E2E acceptance (offline, deterministic): real ProjectWorker over stand-ins.

Service doubles (see docs/E2E_TESTING.md): fake GitHub (e2e_github), scripted
OMO/OpenCode wrapper (e2e_agent), stand-in Engram (e2e_engram_standin). The
controller's real helpers run unmodified; only the gh/subprocess seams and the
wrapper executable are replaced.
"""
import json
import os
import shutil
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import e2e_github as eg
import e2e_world as ew
import storage
from controller_db import ensure_db, read_quota
import controller_db as cdb
import controller_github  # noqa: E402
import controller_state  # noqa: E402
import controller_activity  # noqa: E402
import controller_release  # noqa: E402
import controller_release_decision  # noqa: E402
import controller_worker  # noqa: E402

R = 'example-owner/alpha'
SHA_ISSUE = 'c1' * 20
SHA_RENOVATE = 'd1' * 20
RENOVATE_HEAD = 'e1' * 20
SHA_FIX = 'f2' * 20
REPAIR_SHA = 'a3' * 20
# Reads of the one-time legacy reconciliation on the first completed pass: `gh api user` and the release-blocker listing.
LEGACY_RECONCILE_READS = 2


def sha(seed: str) -> str:
    return (seed * 40)[:40]


class E2EBase(unittest.TestCase):
    # Subclasses set True to run the controller through the REAL safe wrapper (see World).
    real_wrapper = False

    def record_codes(self, name: str = 'alpha') -> list[str]:
        """The codes of the activity record the last pass published (the file the status reader reads)."""
        path = self.world.state / 'projects' / name / controller_activity.FILE
        return [item['code'] for item in json.loads(path.read_text(encoding='utf-8'))['items']]

    def setUp(self):
        # Defense in depth: remove ambient controller/OpenCode/Engram variables for the whole test,
        # restored on cleanup. Installed first, so anything the test sets later (for example a leak
        # in its body) is still removed when a worker runs, by the wrapper below.
        ambient = ew.ambient_env_removed()
        ambient.__enter__()
        self.addCleanup(ambient.__exit__, None, None, None)
        self.tmp = Path(tempfile.mkdtemp(prefix='e2e-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.tmp.chmod(0o700)
        # Guard before anything else: no helper ordering may resolve the production
        # memory socket (/run/user/<uid>/autocontroller-memory). The whole test sees a
        # private socket path; the per-helper patches below only narrow it further.
        self.sock_guard = ew.guard_memory_socket(self.tmp)
        self.addCleanup(self.sock_guard.stop)
        self.external_guard = ew.guard_external_access()
        self.addCleanup(self.external_guard.stop)
        self.world = ew.World(self.tmp, real_wrapper=self.real_wrapper)
        self.addCleanup(self.world.close_workers)
        self.gh = self.world.gh
        self.transport = self.world.transport()
        self.transport.__enter__()
        self.addCleanup(self.transport.__exit__, None, None, None)

    def drive(self, name: str, iterations: int) -> list:
        worker = self.world.worker(name)
        return [worker.one_iteration() for _ in range(iterations)]

    def restart(self, name: str = 'alpha'):
        """A new ProjectWorker instance over the same state directory (process restart)."""
        return self.world.worker(name)

    @staticmethod
    def _reviewed(output: str, pr: int, *, repo: str = R) -> dict:
        """A scripted session whose native oracle reviewed the PR head (issue #48 evidence, explicit)."""
        return {'output': output,
                'oracle_review': {'kind': 'renovate', 'number': pr, 'repo': repo, 'pr': pr,
                                  'session': f'ses_oracle_{pr}', 'outcome': 'approve'}}

    def step_until(self, phase: str, name: str = 'alpha', limit: int = 6):
        """Fresh worker per iteration (a restart each time) until the checkpoint reaches `phase`."""
        for _ in range(limit):
            cp = self.checkpoint(name)
            if cp and cp.get('phase') == phase:
                return
            self.restart(name).one_iteration()
        self.assertEqual((self.checkpoint(name) or {}).get('phase'), phase)

    def sessions(self, phase=None):
        return self.world.sessions(phase)

    def expire_retries(self, name: str):
        """Make every persisted backoff due now, so the next iteration runs immediately."""
        worker = self.world.worker(name)
        for key, entry in cdb.read_retries(worker).items():
            cdb.seed_retry(worker, key, {**entry, 'until': 0})

    def checkpoint(self, name: str = 'alpha') -> dict | None:
        return cdb.read_checkpoint(self.world.worker(name)) or None

    def merges(self) -> list[list[str]]:
        return self.gh.mutation_argvs(['gh', 'pr', 'merge'])

    def run_concurrently(self, iterations: dict[str, int]) -> list[BaseException]:
        """One thread and one ProjectWorker per project; each runs its own iteration count."""
        errors: list[BaseException] = []
        workers = {name: self.world.worker(name) for name in iterations}

        def run(name: str):
            try:
                for _ in range(iterations[name]):
                    workers[name].one_iteration()
            except BaseException as exc:  # reported to the test, never swallowed
                errors.append(exc)

        threads = [threading.Thread(target=run, args=(name,), name=f'worker-{name}') for name in iterations]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(300)
        if any(thread.is_alive() for thread in threads):
            errors.append(TimeoutError('a project worker thread did not finish'))
        return errors


class MemorySocketGuardTests(E2EBase):
    """Item A: no E2E test can resolve the production memory socket, whatever the helper order."""

    def test_socket_path_is_private_for_the_whole_test(self):
        import memory as learning
        resolved = str(learning.socket_path())
        self.assertFalse(resolved.startswith('/run/user/'), resolved)
        self.assertTrue(resolved.startswith(str(self.tmp)), resolved)

    def test_runtime_constructed_before_any_helper_uses_only_the_private_socket(self):
        import memory as learning
        runtime = learning.Runtime(self.world.state)
        self.addCleanup(lambda: runtime.sock.unlink(missing_ok=True))
        self.assertTrue(str(runtime.sock).startswith(str(self.tmp)), runtime.sock)
        self.assertFalse(str(runtime.sock).startswith('/run/user/'))

    def test_connect_to_a_run_user_socket_is_refused_before_any_io(self):
        import socket
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(5)
            with self.assertRaises(ew._ForbiddenConnect):
                # Built from the running UID so any /run/user/<uid> path is exercised, not only 1000.
                sock.connect(f'/run/user/{os.getuid()}/autocontroller-memory/engram.sock')

    def test_engram_has_no_download_path_and_network_fetch_is_refused(self):
        import memory as learning
        import urllib.request
        self.assertFalse(hasattr(learning.Runtime, 'download'))
        self.assertFalse(hasattr(learning.Runtime, 'latest'))
        with self.assertRaises(ew._ForbiddenConnect):
            urllib.request.urlopen('https://example.invalid/engram', timeout=1)

    def _learning_session(self):
        """A pdir with a real memory grant row and the exact instruction text memory.instruction() writes."""
        import memory as learning
        state = self.world.state
        pdir = state / 'projects' / 'alpha'
        pdir.mkdir(parents=True, exist_ok=True)
        (state / 'memory').mkdir(parents=True, exist_ok=True)
        cdb.register_project(state, 'alpha', R, self.tmp / 'repositories' / 'alpha')
        token = 'tok-' + 'a' * 16
        cdb.seed_memory_grant(state, 'alpha', {'token': token, 'kind': 'issue', 'repo': R, 'number': 1, 'used': 0,
                                               'queries': [], 'records': 0, 'feedback': 0, 'returned': []})
        return pdir, learning.instruction(pdir, token)

    def test_agent_memory_ops_refuse_a_missing_or_production_socket(self):
        """The agent refuses an unset or /run/user socket before any launcher runs.

        The launcher carries the same guard (see MemoryCliLauncherTests), so both layers refuse.
        """
        import os
        import e2e_agent as agent
        pdir, instructions = self._learning_session()
        for value in (None, '', f'/run/user/{os.getuid()}/autocontroller-memory/engram.sock'):
            env = {'AUTOCONTROLLER_LEARNING_INSTRUCTIONS': instructions}
            with unittest.mock.patch.dict(os.environ, env, clear=False):
                if value is None:
                    os.environ.pop('E2E_ENGRAM_SOCKET', None)
                else:
                    os.environ['E2E_ENGRAM_SOCKET'] = value
                with self.assertRaises(RuntimeError, msg=f'socket={value!r}'):
                    agent.run_memory_ops(pdir, [{'action': 'search', 'arg': 'x'}])

    def test_memory_cli_launcher_refuses_a_missing_or_production_socket_and_runs_nothing(self):
        import os
        import subprocess
        import sys
        launcher = ew.TESTS / 'e2e_memory_cli.py'
        pdir, instructions = self._learning_session()
        grant = str(pdir / 'memory-grant.json')
        token = instructions.split('--token ', 1)[1].split()[0]
        cases = [
            {'E2E_MEMORY_ROOT': str(self.tmp)},  # socket unset
            {'E2E_MEMORY_ROOT': str(self.tmp), 'E2E_ENGRAM_SOCKET': ''},
            {'E2E_MEMORY_ROOT': str(self.tmp),
             'E2E_ENGRAM_SOCKET': f'/run/user/{os.getuid()}/autocontroller-memory/engram.sock'},
        ]
        for extra in cases:
            env = {k: v for k, v in os.environ.items() if not k.startswith(('E2E_', 'AUTOCONTROLLER_'))}
            env.update(extra)
            proc = subprocess.run([sys.executable, str(launcher), '--grant', grant, '--token', token,
                                   'search', 'x'], env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 3, (extra, proc.stdout, proc.stderr))
            self.assertIn('launcher refused', proc.stderr)
            self.assertEqual(proc.stdout, '', 'a refused launcher never prints a memory result')


class SchedulerHappyPathTests(E2EBase):
    def test_renovate_first_then_backlog_issue_with_exact_sha_merge(self):
        self.world.add_project('alpha', R, 1)
        issue = self.gh.add_issue(R, title='Feature A', body='Implement A', project='example-owner/1',
                                  status='Backlog')
        renovate = self.gh.add_pr(R, title='Bump dep', body='', head_sha=RENOVATE_HEAD,
                                  head_ref='renovate/dep', user=ew.eg.RENOVATE_USER)
        # Fork PR impersonating Renovate: must never reach an agent.
        self.gh.add_pr(R, title='Fork bump', body='', head_sha='f' * 40, head_repo='example-fork/alpha',
                       head_ref='renovate/fork', user=ew.eg.RENOVATE_USER)
        self.world.script('alpha', [
            # The Renovate head was reviewed by a native oracle before the controller reaches CI.
            {'output': 'Orchestrator: renovate verified',
             'oracle_review': {'kind': 'renovate', 'number': renovate, 'repo': R, 'pr': renovate,
                               'session': 'ses_oracle_renovate', 'outcome': 'approve'}},  # renovate code session
            {'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue},  # OMO selection
            {'actions': [{'gh': ['gh', 'pr', 'create', '--repo', R, '--title', 'Feature A',
                                 '--body', f'Closes #{issue}', '--head-sha', SHA_ISSUE]}],
             'oracle_review': {'kind': 'issue', 'number': issue, 'repo': R, 'pr': None,
                               'session': 'ses_oracle_issue', 'outcome': 'approve'},
             'output': 'Orchestrator: fixer completed; oracle reviewed'},
        ])
        drive = self.drive
        # Renovate: code session, then CI pending (no AI, no merge), pass, merge, main green.
        drive('alpha', 1)
        self.assertEqual([s['phase'] for s in self.sessions()], ['code'])
        self.gh.set_checks(R, renovate, RENOVATE_HEAD, [{'name': 'required', 'bucket': 'pending'}])
        drive('alpha', 2)
        self.assertEqual(len(self.sessions()), 1)
        self.assertEqual(self.gh.pr(R, renovate)['state'], 'open')
        self.gh.set_checks(R, renovate, RENOVATE_HEAD, [{'name': 'required', 'bucket': 'pass'}])
        drive('alpha', 2)  # ci -> merge, merge
        self.assertEqual(self.gh.pr(R, renovate)['state'], 'closed')
        merge_sha = self.gh.pr(R, renovate)['merge_commit_sha']
        self.gh.set_run(R, merge_sha, 'queued')
        drive('alpha', 1)  # postmerge pending
        self.assertTrue(cdb.read_checkpoint(self.world.worker('alpha')))
        self.gh.set_run(R, merge_sha, 'completed', 'success')
        drive('alpha', 1)  # postmerge green -> complete
        self.assertFalse(cdb.read_checkpoint(self.world.worker('alpha')))

        # Backlog Issue: selection (1 AI), coding (1 AI), CI pending, pass, merge, green main.
        drive('alpha', 1)  # selection -> In Progress
        self.assertEqual(self.gh.project_status('example-owner/1', issue), 'In Progress')
        drive('alpha', 1)  # coding session opens the linked PR
        pr = next(p for p in self.gh.read()['repos'][R]['prs'].values()
                  if p['state'] == 'open' and p['head']['sha'] == SHA_ISSUE)
        self.gh.set_checks(R, pr['number'], SHA_ISSUE, [{'name': 'required', 'bucket': 'pending'}])
        drive('alpha', 1)
        self.assertEqual(self.gh.issue(R, issue)['state'], 'open')
        self.gh.set_checks(R, pr['number'], SHA_ISSUE, [{'name': 'required', 'bucket': 'pass'}])
        drive('alpha', 2)
        merged = self.gh.pr(R, pr['number'])
        self.assertEqual(merged['state'], 'closed')
        self.gh.set_run(R, merged['merge_commit_sha'], 'completed', 'success')
        drive('alpha', 1)

        self.assertEqual(self.gh.issue(R, issue)['state'], 'closed')
        self.assertEqual(self.gh.project_status('example-owner/1', issue), 'Done')
        self.assertFalse(cdb.read_checkpoint(self.world.worker('alpha')))
        # Exactly three AI sessions: renovate code, one selection, one issue coding.
        self.assertEqual([s['phase'] for s in self.sessions()], ['code', 'selection', 'code'])
        merges = self.gh.mutation_argvs(['gh', 'pr', 'merge'])
        self.assertEqual(len(merges), 2)
        for argv in merges:
            self.assertIn('--match-head-commit', argv)
        self.assertEqual(merges[1][-1], SHA_ISSUE)
        self.assertEqual(merges[0][-1], RENOVATE_HEAD)

    def test_leaked_learning_env_never_reaches_a_selection_session(self):
        """Regression: an ambient AUTOCONTROLLER_LEARNING_INSTRUCTIONS must not grant learning.

        ProjectWorker.env() copies os.environ. A shell that is itself inside an OpenCode session
        can export AUTOCONTROLLER_LEARNING_INSTRUCTIONS. The leak is set here in the test body,
        after setUp, so only the per-iteration removal in World.worker keeps it out of the
        selection session. This test fails without that removal.
        """
        self.world.add_project('alpha', R, 1)
        issue = self.gh.add_issue(R, title='Feature A', body='Implement A', project='example-owner/1',
                                  status='Backlog')
        self.world.script('alpha', [
            {'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue},
            {'output': 'coding done'},
        ])
        os.environ['AUTOCONTROLLER_LEARNING_INSTRUCTIONS'] = 'leak'
        self.addCleanup(os.environ.pop, 'AUTOCONTROLLER_LEARNING_INSTRUCTIONS', None)
        self.drive('alpha', 2)
        selection, code = self.sessions()
        self.assertEqual(selection['phase'], 'selection')
        self.assertFalse(selection['learning_instructions'],
                         'a leaked env value must not give the selection session a learning grant')

    def test_native_omo_contract_in_every_coding_prompt(self):
        """The coding prompt uses the native OMO roles and invents no custom verdict."""
        self.world.add_project('alpha', R, 1)
        issue = self.gh.add_issue(R, title='Feature A', body='Implement A', project='example-owner/1',
                                  status='Backlog')
        self.world.script('alpha', [
            {'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue},
            {'output': 'coding done'},
        ])
        self.drive('alpha', 2)
        selection, code = self.sessions()
        for session in (selection, code):
            self.assertEqual(session['agent'], 'orchestrator')
            self.assertEqual(session['title'].split()[0], 'alpha')
        self.assertIn('fixer', code['prompt'])
        self.assertIn('oracle', code['prompt'])
        self.assertNotRegex(code['prompt'], r'(?i)verdict\s*[:=]|REVIEW_?VERDICT|APPROVE_?TOKEN')
        self.assertFalse(selection['learning_instructions'], 'selection never gets a learning grant')


class FollowUpAdmissionTests(E2EBase):
    """Follow-up Issues for an authorized task (issue #36): project identity and offered board only.

    SIMULATED: the scripted agent double never runs `gh project item-add`. Here the test
    itself performs the admission the work prompt asks the orchestrator to make. The live
    agent's behaviour is NOT proven by these tests; prompt-contract coverage lives in
    tests/test_native_roles.py.
    """

    def test_each_project_coding_prompt_names_only_its_own_project(self):
        self.world.add_project('alpha', R, 1)
        beta = 'example-owner/beta'
        self.world.add_project('beta', beta, 2)
        issue_a = self.gh.add_issue(R, title='Alpha task', body='a', project='example-owner/1', status='Backlog')
        issue_b = self.gh.add_issue(beta, title='Beta task', body='b', project='example-owner/2', status='Backlog')
        self.world.script('alpha', [{'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue_a}, {'output': 'alpha done'}])
        self.world.script('beta', [{'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue_b}, {'output': 'beta done'}])
        self.drive('alpha', 2)
        self.drive('beta', 2)

        code = {s['project']: s['prompt'] for s in self.sessions('code')}
        self.assertEqual(set(code), {'alpha', 'beta'})
        alpha, beta_prompt = code['alpha'], code['beta']
        self.assertIn('owner `example-owner`, number 1', alpha)
        self.assertNotIn('item-add 2 ', alpha)
        self.assertNotIn(beta, alpha)
        self.assertIn('owner `example-owner`, number 2', beta_prompt)
        self.assertNotIn('item-add 1 ', beta_prompt)
        self.assertNotIn(R, beta_prompt)

    def test_admitted_follow_up_is_offered_on_next_selection_and_unadmitted_issues_are_not(self):
        """SIMULATED: the admission is seeded by the test, not made by a live agent.

        The admitted follow-up is placed in the Project by the test, standing in for the
        orchestrator's `item-add`. A same-account Issue without Project membership and an
        outsider Issue (association NONE) are also on the world. One selection must offer only
        the admitted follow-up. The live agent's behaviour is NOT proven here; prompt-contract
        coverage lives in tests/test_native_roles.py.
        """
        self.world.add_project('alpha', R, 1)
        follow_up = self.gh.add_issue(R, title='Follow-up: cleanup', body='Found while fixing A.',
                                      project='example-owner/1', status='Backlog')
        unadmitted = self.gh.add_issue(R, title='Unrelated idea', body='x')
        outsider = self.gh.add_issue(R, title='Outsider request', body='please do X', association='NONE',
                                     author={'login': 'example-outsider', 'type': 'User', 'id': 9009})
        self.world.script('alpha', [{'output': 'AUTOCONTROLLER_NO_ACTION'}])
        self.drive('alpha', 1)

        prompt = self.sessions('selection')[0]['prompt']
        self.assertIn(self.gh.issue(R, follow_up)['html_url'], prompt)
        self.assertNotIn(self.gh.issue(R, unadmitted)['html_url'], prompt)
        self.assertNotIn(self.gh.issue(R, outsider)['html_url'], prompt)
        self.assertFalse([a for a in self.gh.mutation_argvs() if 'item-add' in a])


class ReviewAndCiGateTests(E2EBase):
    """Scenario 2: draft/review, pending/failed CI, exact-SHA merge, red main, repair PR."""

    def test_draft_pending_and_failed_ci_block_merge_until_exact_green_head_then_main_red_repairs(self):
        self.world.add_project('alpha', R, 1)
        renovate = self.gh.add_pr(R, title='Bump dep', body='', head_sha=RENOVATE_HEAD,
                                  head_ref='renovate/dep', user=ew.eg.RENOVATE_USER, draft=True)
        drive = self.drive
        self.world.script('alpha', [
            {'output': 'session 1: left PR as draft'},
            {'actions': [{'gh': ['gh', 'pr', 'ready', str(renovate), '--repo', R]}],
             'oracle_review': {'kind': 'renovate', 'number': renovate, 'repo': R, 'pr': renovate,
                               'session': 'ses_oracle_ready', 'outcome': 'approve'},
             'output': 'session 2: oracle approved; marked ready'},
            # The corrective session pushes SHA_FIX; a fresh oracle review of that head is required too.
            {'actions': [{'gh': ['gh', 'pr', 'sync', str(renovate), '--repo', R, '--head-sha', SHA_FIX]}],
             'oracle_review': {'kind': 'renovate', 'number': renovate, 'repo': R, 'pr': renovate,
                               'session': 'ses_oracle_fix', 'outcome': 'approve'},
             'output': 'session 3: fixer pushed correction'},
            {'actions': [{'gh': ['gh', 'pr', 'create', '--repo', R, '--title', 'Repair main',
                                 '--body', f'Autocontroller-Repair-For: #{renovate}\nfix main',
                                 '--head-sha', REPAIR_SHA]}],
             'oracle_review': {'kind': 'renovate', 'number': renovate, 'repo': R, 'pr': None,
                               'session': 'ses_oracle_repair', 'outcome': 'approve'},
             'output': 'repair session: repair PR opened'},
        ])

        # 1. Draft PR: the agent runs once, the PR stays draft, nothing merges.
        drive('alpha', 1)
        self.assertEqual(self.gh.pr(R, renovate)['draft'], True)
        self.assertEqual(self.checkpoint()['phase'], 'code')
        self.assertEqual(self.merges(), [])

        # 2. Ready for review, but CI has not reported a required check: no merge.
        self.expire_retries('alpha')
        drive('alpha', 1)
        self.assertEqual(len(self.sessions('code')), 2)
        self.assertFalse(self.gh.pr(R, renovate)['draft'])
        self.gh.set_checks(R, renovate, RENOVATE_HEAD, [{'name': 'required', 'bucket': 'pending'}])
        drive('alpha', 3)
        self.assertEqual(self.checkpoint()['phase'], 'ci')
        self.assertEqual(len(self.sessions()), 2, 'pending CI must not start an AI session')
        self.assertEqual(self.merges(), [])

        # 3. Required check fails: back to code with feedback, still no merge.
        self.gh.set_checks(R, renovate, RENOVATE_HEAD, [{'name': 'required', 'bucket': 'fail'}])
        drive('alpha', 1)
        self.assertEqual(self.checkpoint()['phase'], 'code')
        self.assertEqual(self.merges(), [])

        # 4. Corrective session pushes a new head; the OLD green/red state must not apply.
        self.expire_retries('alpha')
        self.gh.set_checks(R, renovate, SHA_FIX, [{'name': 'required', 'bucket': 'pass'}])
        drive('alpha', 2)
        self.assertEqual(self.gh.pr(R, renovate)['head']['sha'], SHA_FIX)
        self.assertEqual(self.merges(), [])
        self.assertEqual(len(self.sessions('code')), 3)

        # 5. Exact head green: merge pinned to that SHA with branch-protected squash.
        drive('alpha', 2)
        merged = self.gh.pr(R, renovate)
        self.assertEqual(merged['state'], 'closed')
        self.assertEqual(self.merges()[-1][-1], SHA_FIX)
        self.assertIn('--match-head-commit', self.merges()[-1])

        # 6. Merged main commit is red: a repair task, never Done or merge-as-is.
        self.gh.set_run(R, merged['merge_commit_sha'], 'completed', 'failure')
        drive('alpha', 1)
        self.assertEqual(self.checkpoint()['phase'], 'repair')
        self.expire_retries('alpha')

        # 7. Repair session opens a protected repair PR; it is gated like any other PR.
        drive('alpha', 1)
        repair = next(p for p in self.gh.read()['repos'][R]['prs'].values()
                      if p['head']['sha'] == REPAIR_SHA)
        self.assertEqual(self.checkpoint()['pr_number'], repair['number'])
        self.assertEqual(self.checkpoint()['phase'], 'ci')
        self.assertEqual(len(self.merges()), 1, 'repair PR must not be merged before CI')
        self.gh.set_checks(R, repair['number'], REPAIR_SHA, [{'name': 'required', 'bucket': 'pass'}])
        drive('alpha', 2)
        self.assertEqual(self.gh.pr(R, repair['number'])['state'], 'closed')
        self.assertEqual(self.merges()[-1][-1], REPAIR_SHA)

        # 8. Main CI on the repair merge is green; the original task completes exactly once.
        self.gh.set_run(R, self.gh.pr(R, repair['number'])['merge_commit_sha'], 'completed', 'success')
        drive('alpha', 1)
        self.assertIsNone(self.checkpoint())
        self.assertEqual([s['phase'] for s in self.sessions()],
                         ['code', 'code', 'code', 'repair'])
        self.assertEqual(len(self.merges()), 2)


class KnownFailureRecurrenceTests(E2EBase):
    """Scenario 3: a known failure recurs; a lesson from another task is searched and confirmed."""

    def setUp(self):
        super().setUp()
        self.runtime = self.world.start_engram()
        self.addCleanup(self.world.stop_engram)

    def memory_results(self) -> list[dict]:
        """Every learning-CLI outcome the fake agent produced, in order."""
        path = self.world.e2e / 'invocations.jsonl'
        rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line]
        return [r for r in rows if r.get('kind') == 'memory']

    def test_recurring_failure_reuses_lesson_and_shared_promotion_needs_independent_repo(self):
        self.world.add_project('alpha', R, 1)
        second = 'example-owner/beta'
        self.world.add_project('beta', second, 2)
        issue_a = self.gh.add_issue(R, title='Alpha bug', body='x', project='example-owner/1', status='Backlog')
        issue_b = self.gh.add_issue(second, title='Beta bug', body='y', project='example-owner/2', status='Backlog')
        # Cross-repo reuse only travels through the shared scope, which requires
        # transferable=True and a generalized lesson that does not name its source.
        lesson = {'title': 'Verify cwd before edits', 'trigger': 'working directory mismatch before edit',
                  'lesson': 'Verify the working directory before modifying files.',
                  'proof': 'Reproduced the wrong cwd and verified the corrected path.',
                  'evidence': f'https://github.com/{R}/pull/9', 'transferable': True}
        self.world.script('alpha', [
            {'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue_a},
            {'memory': [
                {'action': 'search', 'arg': 'working directory mismatch'},
                {'action': 'record', 'arg': lesson},
                # A different query, so the grant's query cache does not hide the candidate.
                {'action': 'search', 'arg': 'cwd mismatch'},
                # Self-confirmation by the origin task must be refused.
                {'action': 'feedback', 'arg': {'id': '$first_returned', 'scope': 'local', 'result': 'confirmed',
                                               'evidence': f'https://github.com/{R}/pull/10',
                                               'reason': 'Self-check of my own lesson.'}},
            ], 'output': 'failed once, recorded lesson'},
        ])
        self.world.script('beta', [
            {'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue_b},
            {'memory': [
                {'action': 'search', 'arg': 'working directory mismatch'},
                {'action': 'feedback', 'arg': {'id': '$first_returned', 'scope': 'shared', 'result': 'confirmed',
                                               'evidence': f'https://github.com/{second}/pull/3',
                                               'reason': 'Reproduced the same cwd mismatch and verified the fix.'}},
            ], 'output': 'same failure in beta'},
        ])
        self.drive('alpha', 2)
        alpha_ops = self.memory_results()[0]['results']
        self.assertTrue(alpha_ops[1]['ok'])
        self.assertEqual(alpha_ops[1]['result']['status'], 'candidate')
        self.assertTrue(alpha_ops[2]['ok'])
        self.assertEqual(alpha_ops[2]['result'][0]['id'], alpha_ops[1]['result']['id'])
        self.assertFalse(alpha_ops[3]['ok'], 'origin task must not confirm its own lesson')

        self.drive('beta', 2)
        beta_ops = self.memory_results()[1]['results']
        self.assertTrue(beta_ops[0]['ok'])
        self.assertEqual(beta_ops[0]['result'][0]['lesson'], lesson['lesson'])
        self.assertNotIn('proof', beta_ops[0]['result'][0], 'shared search must not reveal proof text')
        self.assertTrue(beta_ops[1]['ok'], beta_ops[1])
        self.assertEqual(beta_ops[1]['result']['status'], 'shared',
                         'a single independent repo promotes shared scope, not confirmed local')

        # Only one session per repo ran, so no extra AI sessions were started for memory.
        self.assertEqual([s['phase'] for s in self.sessions()], ['selection', 'code', 'selection', 'code'])
        # Learning is granted to coding sessions and never to selection.
        for session in self.sessions():
            self.assertEqual(session['learning_instructions'], session['phase'] != 'selection')

    def test_same_repo_task_cannot_reach_shared_copy_so_no_same_repo_shared_promotion(self):
        """A second task in the same repository cannot confirm the shared copy of a lesson.

        Why this holds, from memory.operation(): `search` visits the local scope first, then the
        shared scope, and skips any entry whose key was already returned (`seen`). So a same-repo
        task that finds the lesson locally never receives the shared copy. Feedback with
        `scope: shared` then requires a `[shared, id]` pair in the session's `returned` list, which
        is never added, so it is refused ('Feedback requires a result returned in this session').
        The shared row therefore keeps its `candidate` status.

        This does NOT exercise the origin rule in memory.py (a shared confirmation promotes to
        `shared` only when some origin is in another repository). That branch is reached only when
        a different repository's task can see the shared copy; it is not covered by this test.
        """
        self.world.add_project('alpha', R, 1)
        issue_a = self.gh.add_issue(R, title='Alpha bug one', body='x', project='example-owner/1', status='Backlog')
        issue_c = self.gh.add_issue(R, title='Alpha bug two', body='z', project='example-owner/1', status='Backlog')
        lesson = {'title': 'Verify cwd before edits', 'trigger': 'working directory mismatch before edit',
                  'lesson': 'Verify the working directory before modifying files.',
                  'proof': 'Reproduced the wrong cwd and verified the corrected path.',
                  'evidence': f'https://github.com/{R}/pull/9', 'transferable': True}
        self.world.script('alpha', [
            {'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue_a},
            {'memory': [{'action': 'search', 'arg': 'working directory mismatch'},
                        {'action': 'record', 'arg': lesson}], 'output': 'recorded lesson'},
            {'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue_c},
            {'memory': [{'action': 'search', 'arg': 'working directory mismatch'},
                        {'action': 'feedback', 'arg': {'id': '$first_returned', 'scope': 'shared',
                                                       'result': 'confirmed',
                                                       'evidence': f'https://github.com/{R}/pull/11',
                                                       'reason': 'Reproduced the same cwd mismatch in this repo.'}}],
             'output': 'same repo, second task'},
        ])
        self.drive('alpha', 4)
        rows = [json.loads(line) for line in (self.world.e2e / 'invocations.jsonl').read_text(encoding='utf-8').splitlines()
                if line]
        ops = [r for r in rows if r.get('kind') == 'memory']
        second = ops[1]['results']
        # The search returned the lesson from the LOCAL scope (same repository). A feedback that
        # names scope 'shared' for it is not a returned pair, so it is refused before any promotion.
        self.assertTrue(second[0]['ok'])
        self.assertEqual(second[0]['result'][0]['scope'], 'local')
        self.assertFalse(second[1]['ok'], 'the shared-scope feedback is not a returned pair and is refused')
        # The same-repo search never reached the shared copy: its stored row is still a candidate.
        import memory as learning
        grant = {'repo': R, 'kind': 'issue', 'number': 99, 'used': 0, 'queries': [], 'records': 0,
                 'feedback': 0, 'returned': []}
        found = learning.operation(self.world.runtime.api, grant, 'search', 'working directory mismatch')
        self.assertTrue(found, 'the lesson is still visible to its own repository')
        self.assertEqual(found[0]['scope'], 'local')
        self.assertNotEqual(found[0]['status'], 'shared', 'same-repo activity never promotes to shared')
        # Read the shared copy straight from the stand-in store, by the same key record() computes.
        import hashlib
        import re
        key = hashlib.sha256(re.sub(r'\W+', ' ', (lesson['trigger'] + ' ' + lesson['lesson']).casefold())
                             .strip().encode()).hexdigest()
        shared_hits = [r for r in self.world.runtime.api.search(learning.SHARED, key)
                       if r.get('topic_key') == key]
        self.assertEqual(len(shared_hits), 1, 'the shared copy exists in the stand-in store')
        _, shared_entry = self.world.runtime.api.get(learning.SHARED, shared_hits[0]['id'])
        self.assertEqual(shared_entry['status'], 'candidate', 'the shared row stays a candidate')


class CiFailureBackoffTests(E2EBase):
    """Scenario 3 (backoff half): a repeating required-CI failure respects the persistent window."""

    def test_repeated_required_ci_failure_backs_off_across_restarts_then_retries_once(self):
        self.world.add_project('alpha', R, 1)
        pr = self.gh.add_pr(R, title='Ready', body='', head_sha=SHA_FIX, head_ref='renovate/ready',
                            user=ew.eg.RENOVATE_USER)
        self.gh.set_checks(R, pr, SHA_FIX, [{'name': 'required', 'bucket': 'fail'}])
        self.world.script('alpha', [self._reviewed('renovate verified', pr), {'output': 'fixer fixed'}])
        self.restart().one_iteration()  # code session 1
        self.restart().one_iteration()  # ci: required failed -> back to code, retry window opens
        self.assertEqual(self.checkpoint()['phase'], 'code')
        self.assertEqual(len(self.sessions('code')), 1)
        key = f'renovate:{pr}'
        window = cdb.read_retries(self.restart())[key]
        self.assertGreater(window['until'], 0)

        # Inside the window, neither a live worker nor a restarted worker starts an AI session.
        for _ in range(3):
            self.restart().one_iteration()
        self.assertEqual(len(self.sessions()), 1, 'the backoff window blocks new AI sessions')
        self.assertEqual(cdb.read_retries(self.restart())[key]['until'], window['until'],
                         'the window is persisted, not reset by restarts')

        # Window expires: exactly one new session runs, then the window is set again.
        self.expire_retries('alpha')
        self.restart().one_iteration()
        self.assertEqual(len(self.sessions('code')), 2, 'exactly one new session after expiry')
        self.assertEqual(self.checkpoint()['phase'], 'ci')
        self.assertEqual(self.merges(), [], 'a failing CI never merges')


class MidFlowEngramTests(E2EBase):
    """Scenario 6 (mid-flow): Engram dies while a task waits at ci; restart keeps the checkpoint."""

    def setUp(self):
        super().setUp()
        self.world.start_engram()
        self.addCleanup(self.world.stop_engram)

    def test_engram_death_at_ci_fails_closed_then_startup_restart_completes_without_repeating_ai(self):
        import memory as learning
        self.world.add_project('alpha', R, 1)
        pr = self.gh.add_pr(R, title='Ready', body='', head_sha=SHA_FIX, head_ref='renovate/ready',
                            user=ew.eg.RENOVATE_USER)
        self.gh.set_checks(R, pr, SHA_FIX, [{'name': 'required', 'bucket': 'pass'}])
        self.world.script('alpha', [self._reviewed('renovate verified', pr)])
        self.step_until('ci')  # code session done; the task waits at the merge gate
        sessions_before = len(self.sessions())
        grant = {'repo': R, 'kind': 'renovate', 'number': pr, 'used': 0, 'queries': [], 'records': 0,
                 'feedback': 0, 'returned': []}
        entry = {'title': 'Verify cwd before edits', 'trigger': 'working directory mismatch',
                 'lesson': 'Verify the working directory before modifying files.',
                 'proof': 'Reproduced the wrong cwd and verified the corrected path.',
                 'evidence': f'https://github.com/{R}/pull/{pr}', 'transferable': False}
        first = learning.operation(self.world.runtime.api, grant, 'record', entry)

        # Engram dies. The next iteration fails closed before the merge call.
        self.world.runtime.proc.kill()
        self.world.runtime.proc.wait(timeout=15)
        with self.assertRaises(learning.MemoryError):
            self.restart().one_iteration()
        self.assertTrue(self.world.runtime.failed.exists(), 'the failure marker is recorded')
        self.assertEqual(self.merges(), [], 'no merge while memory is down')
        self.assertEqual(self.checkpoint()['phase'], 'ci', 'the checkpoint is preserved')
        self.assertEqual(len(self.sessions()), sessions_before)

        # Restart through the real startup path: it validates the store, clears the failure
        # marker and starts Engram again on the same data directory.
        self.world.restart_engram_via_startup()
        self.assertFalse(self.world.runtime.failed.exists(), 'startup clears the failure marker')
        found = learning.operation(self.world.runtime.api,
                                   dict(grant, queries=[], returned=[], used=0), 'search', 'working directory')
        self.assertEqual([r['id'] for r in found], [first['id']], 'learned entry persisted across the restart')
        # The CLI path, as a session uses it, must work after the restart too: the launcher needs
        # E2E_MEMORY_ROOT and E2E_ENGRAM_SOCKET republished by the restart, not only the runtime.
        import e2e_agent as agent
        pdir = self.world.state / 'projects' / 'alpha'
        pdir.mkdir(parents=True, exist_ok=True)
        # The same grant creation the controller uses, and the instruction text a session gets.
        token = learning.grant(self.world.state, pdir, R, 'renovate', pr, pending=False)
        script, grant_arg, session_token = agent.learning_grant_from_instructions(learning.instruction(pdir, token))
        cli = agent.memory_cli(script, grant_arg, session_token, 'search', 'working directory',
                               os.environ['E2E_ENGRAM_SOCKET'])
        self.assertTrue(cli['ok'], f"CLI search after restart failed: {cli.get('error')}")
        self.assertEqual([r['id'] for r in cli['result']], [first['id']])

        # The new worker continues the same task: merge, postmerge, complete. No AI work repeats.
        self.step_until('postmerge')
        self.assertEqual(len(self.merges()), 1)
        self.gh.set_run(R, self.gh.pr(R, pr)['merge_commit_sha'], 'completed', 'success')
        self.restart().one_iteration()
        self.assertIsNone(self.checkpoint())
        self.assertEqual(len(self.merges()), 1)
        self.assertEqual(len(self.sessions()), sessions_before, 'no AI work repeated after restart')


class MemoryScopeTests(E2EBase):
    """Scenario 4 (memory half): per-repo scope isolation and search budgets, through the real operation()."""

    def setUp(self):
        super().setUp()
        self.world.start_engram()
        self.addCleanup(self.world.stop_engram)

    @staticmethod
    def _grant(repo: str, number: int) -> dict:
        return {'repo': repo, 'kind': 'issue', 'number': number, 'used': 0, 'queries': [], 'records': 0,
                'feedback': 0, 'returned': [], 'token': 'x'}

    def _record(self, repo: str, number: int, title: str, lesson: str, transferable: bool) -> dict:
        import memory as learning
        entry = {'title': title, 'trigger': 'cwd mismatch ' + title, 'lesson': lesson,
                 'proof': 'Reproduced and verified the fix in this repository.',
                 'evidence': f'https://github.com/{repo}/pull/{number}', 'transferable': transferable}
        return learning.operation(self.world.runtime.api, self._grant(repo, number), 'record', entry)

    def test_local_lesson_never_reaches_another_repo_and_budgets_hold(self):
        import memory as learning
        alpha, beta = R, 'example-owner/beta'
        local = self._record(alpha, 9, 'Alpha local only', 'Alpha-only checkout detail lesson.', False)
        self.assertEqual(local['status'], 'candidate')
        for i in range(6):  # several shared lessons, to exercise the 3-result cap
            self._record(alpha, 20 + i, f'Shared generalized {i}',
                         f'Generic cwd verification lesson number {i}.', True)

        beta_grant = self._grant(beta, 1)
        found = learning.operation(self.world.runtime.api, beta_grant, 'search', 'cwd mismatch')
        self.assertNotIn(local['id'], [r['id'] for r in found], 'a local lesson must never be returned to beta')
        self.assertTrue(all(r['scope'] == 'shared' for r in found), 'beta sees only shared-scope results')
        self.assertLessEqual(len(found), 3)
        self.assertLessEqual(len(json.dumps(found, ensure_ascii=False).encode()), 750)
        self.assertNotIn('proof', found[0] if found else {}, 'shared search must not reveal proof text')

        # Per-grant byte budget: keep searching with distinct queries until the grant is spent.
        for i in range(10):
            learning.operation(self.world.runtime.api, beta_grant, 'search', f'cwd mismatch variant {i}')
        self.assertLessEqual(beta_grant['used'], 2000, 'the per-grant byte budget is 2000')
        self.assertLessEqual(len(beta_grant['queries']), 8, 'query budget is 8 per grant')

    def test_byte_budget_is_what_empties_the_search_once_the_grant_is_spent(self):
        # Minor 1: fresh lessons per query, so only the byte budget (not the query cap) can empty it.
        import memory as learning
        for i in range(12):
            self._record(R, 40 + i, f'Budget lesson {i}', f'Budget filler lesson {i} about cwd mismatch.', True)
        grant = self._grant('example-owner/beta', 2)
        empty_at = None
        for i in range(8):  # the 8-query cap is never reached with distinct queries below the byte cap
            found = learning.operation(self.world.runtime.api, grant, 'search', f'cwd budget query {i}')
            if found == [] and empty_at is None:
                empty_at = i
                used_at_empty = grant['used']
        self.assertIsNotNone(empty_at, 'the grant must run out before the query cap')
        self.assertLess(empty_at, 8, 'query cap (8) was not the limiting factor')
        # Each result is capped by min(750, 2000 - used): once the grant is nearly spent, nothing fits.
        # The first empty result is therefore reached with used within one maximum result of the cap.
        self.assertGreater(used_at_empty, 2000 - 750, 'empty because the byte budget is nearly spent')
        self.assertLessEqual(used_at_empty, 2000)

    def test_each_repo_grant_only_sees_its_own_local_scope(self):
        import memory as learning
        alpha_hit = self._record(R, 30, 'Alpha scoped', 'Alpha scoped lesson about cwd.', False)
        beta_repo = 'example-owner/beta'
        beta_hit = self._record(beta_repo, 31, 'Beta scoped', 'Beta scoped lesson about cwd.', False)
        alpha_found = learning.operation(self.world.runtime.api, self._grant(R, 32), 'search', 'cwd')
        beta_found = learning.operation(self.world.runtime.api, self._grant(beta_repo, 33), 'search', 'cwd')
        self.assertIn(alpha_hit['id'], [r['id'] for r in alpha_found])
        self.assertNotIn(beta_hit['id'], [r['id'] for r in alpha_found])
        self.assertIn(beta_hit['id'], [r['id'] for r in beta_found])
        self.assertNotIn(alpha_hit['id'], [r['id'] for r in beta_found])


class MemoryOutageTests(E2EBase):
    """Scenario 6 (memory half): a dead Engram fails closed; records survive a restart."""

    def setUp(self):
        super().setUp()
        self.world.start_engram()
        self.addCleanup(self.world.stop_engram)

    def test_engram_process_death_blocks_new_work_before_any_ai_session(self):
        import memory as learning
        self.world.add_project('alpha', R, 1)
        self.gh.add_issue(R, title='Feature M', body='m', project='example-owner/1', status='Backlog')
        runtime = self.world.runtime
        runtime.proc.kill()
        runtime.proc.wait(timeout=15)
        with self.assertRaises(learning.MemoryError):
            self.world.worker('alpha').one_iteration()
        self.assertTrue(runtime.failed.exists(), 'the failure is recorded for the next startup')
        self.assertEqual(self.sessions(), [], 'no AI session may start while memory is down')
        self.assertEqual(self.gh.mutations(), [])

    def test_learning_survives_engram_restart_from_the_sqlite_store(self):
        import memory as learning
        self.world.add_project('alpha', R, 1)
        grant = {'repo': R, 'kind': 'issue', 'number': 1, 'used': 0, 'queries': [], 'records': 0,
                 'feedback': 0, 'returned': []}
        entry = {'title': 'Verify cwd before edits', 'trigger': 'working directory mismatch',
                 'lesson': 'Verify the working directory before modifying files.',
                 'proof': 'Reproduced the wrong cwd and verified the corrected path.',
                 'evidence': f'https://github.com/{R}/pull/9', 'transferable': False}
        first = learning.operation(self.world.runtime.api, grant, 'record', entry)
        self.world.stop_engram()
        self.world.start_engram()
        found = learning.operation(self.world.runtime.api, dict(grant, number=2, queries=[], returned=[]),
                                   'search', 'working directory')
        self.assertEqual([r['id'] for r in found], [first['id']])
        self.assertEqual(found[0]['lesson'], entry['lesson'])


class IdleBoardTests(E2EBase):
    """Minor 2: a truly idle project (no work anywhere) costs zero AI sessions and zero mutations."""

    ITERATIONS = 4

    def _assert_fully_idle(self):
        self.expire_retries('alpha')
        self.drive('alpha', self.ITERATIONS)
        self.assertEqual(self.sessions(), [], 'an idle board must never start an AI session')
        self.assertEqual(self.gh.mutations(), [], 'an idle board must never mutate GitHub')
        self.assertIsNone(self.checkpoint(), 'an idle board leaves no checkpoint behind')

    def test_empty_board_makes_no_session_and_no_mutation_over_several_iterations(self):
        self.world.add_project('alpha', R, 1)
        self._assert_fully_idle()

    def test_all_terminal_board_makes_no_session_and_no_mutation(self):
        self.world.add_project('alpha', R, 1)
        self.gh.add_issue(R, title='Shipped feature', body='done', project='example-owner/1', status='Done')
        self.gh.add_issue(R, title='Dropped idea', body='no', project='example-owner/1', status='Done')
        self._assert_fully_idle()


class IdleReadCostTests(E2EBase):
    """Cost of one idle pass does not grow with the Done history on the board (issue #86 budget)."""

    def _gh_calls_of_one_pass(self) -> list:
        """gh CLI invocations of one `one_iteration` pass (the seams used by ProjectWorker)."""
        calls = []
        fake_command, fake_run = controller_github.command, ew.ctl.subprocess.run

        def command(argv, **kwargs):
            if argv[:1] == ['gh']:
                calls.append(list(argv))
            return fake_command(argv, **kwargs)

        def run(argv, *args, **kwargs):
            if list(argv)[:1] == ['gh']:
                calls.append(list(argv))
            return fake_run(argv, *args, **kwargs)

        with unittest.mock.patch.object(controller_github, 'command', new=command), \
             unittest.mock.patch.object(ew.ctl.subprocess, 'run', new=run):
            self.expire_retries('alpha')
            self.world.worker('alpha').one_iteration()
        return calls

    def _released_project(self, *, renovate_pr: bool = False):
        self.world.add_project('alpha', R, 1, release={'enabled': True, 'required_assets': []})
        self.gh.add_done_issues(R, 'example-owner/1', 2500)
        self.gh.set_release(R, 'v1.2.4', days_ago=1)
        self.gh.set_tag(R, 'v1.2.4', 'd0' * 20)
        self.gh._txn(lambda d: d['repos'][R].__setitem__('main_sha', 'a' * 40))
        self.gh.add_push_run(R, 'a' * 40, 'completed', 'success')
        if renovate_pr:
            self.gh.add_merged_pr(R, days_ago=0.2, user=ew.eg.RENOVATE_USER, title='chore(deps): bump')

    def test_idle_released_project_first_pass_makes_eight_gh_calls(self):
        # Eight steady-state reads, plus the two one-time legacy reconciliation reads (`gh api user` and the
        # release-blocker listing) that run on the first completed pass only; see test_release_coordinator.py.
        self._released_project()
        self.assertEqual(len(self._gh_calls_of_one_pass()), 8 + LEGACY_RECONCILE_READS)

    def test_idle_released_project_later_pass_makes_four_gh_calls(self):
        # The release list, tag ref and merged-PR search are reused inside RELEASE_RECHECK_SECONDS. What remains
        # is what must stay fresh: the active items, the Renovate PR list, main and main's CI run.
        self._released_project()
        self._gh_calls_of_one_pass()
        self.assertEqual(len(self._gh_calls_of_one_pass()), 4)

    def test_release_decision_preflight_refusal_makes_nine_gh_calls(self):
        # Hermetic setup blocks opencode before a NO_RELEASE decision executes; count only preparation.
        self._released_project(renovate_pr=True)
        self.assertEqual(len(self._gh_calls_of_one_pass()), 9 + LEGACY_RECONCILE_READS)

    def test_active_ci_verification_pass_makes_three_gh_calls(self):
        self.world.add_project('alpha', R, 1)
        pr = self.gh.add_pr(R, title='Ready', body='', head_sha=SHA_FIX, head_ref='renovate/ready',
                            user=ew.eg.RENOVATE_USER)
        self.world.script('alpha', [self._reviewed('renovate verified', pr)])
        self.step_until('ci')
        self.gh.set_checks(R, pr, SHA_FIX, [{'name': 'required', 'bucket': 'pending'}])
        worker = self.world.worker('alpha')
        before = cdb.read_checkpoint(worker)
        self.assertEqual(len(self._gh_calls_of_one_pass()), 3)
        # Compare the same checkpoint: the first pass records review evidence that saves a later lookup.
        cdb.seed_checkpoint(worker, {k: v for k, v in before.items() if k != 'revision'})
        self.gh.add_done_issues(R, 'example-owner/1', 2500)
        self.assertEqual(len(self._gh_calls_of_one_pass()), 3)

    def test_idle_released_pass_on_a_2500_done_board_makes_exactly_five_gh_calls(self):
        # Steady state: the one-time legacy reconciliation has already completed, so its reads are not part of the
        # per-pass budget. Its own cost is tested through the real one_iteration path.
        self.world.add_project('alpha', R, 1, release={'enabled': True, 'required_assets': []})
        self.gh.add_done_issues(R, 'example-owner/1', 2500)
        # The one-time reconciliation is recorded in project_runtime (the controller reads that field).
        cdb.seed_runtime(self.world.worker('alpha'), {'legacy_workflow_reconciled': 1})
        calls = self._gh_calls_of_one_pass()
        self.assertEqual(len(calls), 5, [' '.join(c[1:4]) for c in calls])
        self.assertEqual(self.gh.mutations(), [])
        self.assertEqual(self.sessions(), [])


class ReleaseWhileBugWorkTests(E2EBase):
    """Scenario 3, full claim, through the real `one_iteration` and the scripted work session.

    A FEATURE coordinator waits for approval on SHA A. A new bug Issue is admitted and the worker
    runs its normal work session while the request is pending: the scripted agent opens the PR and
    the controller merges it. That merge moves main from A to B. The A approval is then rejected, a
    fresh request for B is posted on the SAME coordinator, and B's approval publishes exactly once.
    """

    RELEASE = {'enabled': True, 'required_assets': []}
    SHA_A = 'a1' * 20
    BUG_SHA = 'c3' * 20
    VIEWER_ID = 8008

    def _ai(self, replies):
        calls, pending = [], list(replies)
        def fake_ai(worker, prompt, title):
            calls.append(title)
            if title == 'release notes':
                return eg.notes_reply(prompt)
            if not pending:
                raise AssertionError(f'unscripted ai_text call: {title}')
            return pending.pop(0)
        patch = unittest.mock.patch.object(controller_release_decision.ReleaseDecision, 'ai_text', autospec=True, side_effect=fake_ai)
        patch.start()
        self.addCleanup(patch.stop)
        return calls

    def _coord(self) -> dict:
        return cdb.read_release(self.world.worker('alpha'))

    def _main(self) -> str:
        return self.gh.read()['repos'][R]['main_sha']

    def test_work_session_runs_while_request_is_pending_and_approval_for_b_publishes_once(self):
        self.world.add_project('alpha', R, 1, release=self.RELEASE)
        self.gh.set_release(R, 'v1.2.4', days_ago=1)
        self.gh.set_tag(R, 'v1.2.4', 'd0' * 20)
        self.gh._txn(lambda d: d['repos'][R].__setitem__('main_sha', self.SHA_A))
        self.gh.add_push_run(R, self.SHA_A, 'completed', 'success')
        self.gh.add_merged_pr(R, days_ago=0.2, user={'login': 'example-dev', 'type': 'User', 'id': 3003},
                              title='feat: thing')
        ai = self._ai(['FEATURE', 'v1.3.0'])

        # Decision and version, then the request is posted on SHA A and waits.
        self.drive('alpha', 3)
        coord = self._coord()
        self.assertEqual((coord.get('type'), coord.get('phase'), coord.get('candidate')),
                         ('FEATURE', 'approval', self.SHA_A))
        number, request_a = coord['number'], coord['request']['id']
        ai_before_work = len(ai)
        # Contract: release_step never runs while engineering work (a non-coordinator item) is open.
        open_release_calls = []
        real_release_step = controller_release.ReleaseCoordinator.release_step
        def spy_release_step(worker, items, ai_allowed=True):
            if any(i['number'] != number and i['status'] != 'Done' for i in items):
                open_release_calls.append([i['number'] for i in items])
            return real_release_step(worker, items, ai_allowed=ai_allowed)
        self.enterContext(unittest.mock.patch.object(controller_release.ReleaseCoordinator, 'release_step', spy_release_step))

        # A new bug Issue is admitted. The next iterations run the normal work session.
        bug = self.gh.add_issue(R, title='Bug: crash', body='Fix the crash', project='example-owner/1',
                                status='Backlog')
        self.world.script('alpha', [
            {'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % bug},
            {'actions': [{'gh': ['gh', 'pr', 'create', '--repo', R, '--title', 'Fix crash',
                                 '--body', f'Closes #{bug}', '--head-sha', self.BUG_SHA]}],
             'oracle_review': {'kind': 'issue', 'number': bug, 'repo': R, 'pr': None,
                               'session': 'ses_oracle_bug', 'outcome': 'approve'},
             'output': 'Orchestrator: fixer completed; oracle reviewed'},
        ])
        self.drive('alpha', 1)
        self.assertIn('release_held', self.record_codes())  # issue #357: the open bug holds the release
        self.drive('alpha', 1)
        self.assertTrue(self.sessions('code'), 'the bug work session must run while the request is pending')

        self.assertEqual(self._coord()['request']['id'], request_a, 'the pending request is untouched by the work')
        self.assertEqual(self._coord()['phase'], 'approval', 'the approval wait does not block the work')
        self.assertEqual(len(ai), ai_before_work, 'the work session is the scripted agent, not a release AI call')
        self.assertEqual(open_release_calls, [], 'release is suspended while engineering work is open')


        # The bug PR passes its gate and merges. That merge is the main move from A to B.
        pr = next(p for p in self.gh.read()['repos'][R]['prs'].values()
                  if p['state'] == 'open' and p['head']['sha'] == self.BUG_SHA)
        self.gh.set_checks(R, pr['number'], self.BUG_SHA, [{'name': 'required', 'bucket': 'pass'}])
        self.drive('alpha', 2)
        self.assertEqual(self.gh.pr(R, pr['number'])['state'], 'closed', 'the bug PR merged while A waited')
        sha_b = self._main()
        self.assertNotEqual(sha_b, self.SHA_A, 'the merge moved main off A')
        self.gh.add_push_run(R, sha_b, 'completed', 'success')

        # The A approval is now stale: the coordinator requalifies on B and posts a fresh request.
        self.gh.add_owner_comment(R, number, f'APPROVE FEATURE RELEASE v1.3.0 {self.SHA_A}',
                                  user_id=self.VIEWER_ID, login='example-controller')
        # Requalification walks prepare -> qualify -> approval, one pass each, then posts a fresh request.
        for _ in range(6):
            done = self._coord().get('candidate') == sha_b and (self._coord().get('request') or {}).get('sha') == sha_b
            if done and self._coord().get('phase') == 'approval':
                break
            self.drive('alpha', 1)
        coord = self._coord()
        self.assertEqual(coord['number'], number, 'the same coordinator is requalified, not replaced')
        self.assertEqual(coord['candidate'], sha_b)
        self.assertNotEqual(coord['request']['id'], request_a, 'a fresh request for B is posted')
        self.assertEqual(coord['phase'], 'approval')
        self.assertIsNone(self.gh.tag(R, 'v1.3.0'), 'the A approval must not publish')

        # B is approved by the viewer's numeric id: publish exactly once.
        self.gh.add_owner_comment(R, number, f'APPROVE FEATURE RELEASE v1.3.0 {sha_b}',
                                  user_id=self.VIEWER_ID, login='example-controller')
        self.drive('alpha', 2)
        # The tag is annotated: the ref holds the tag object, so peel it to the commit it names.
        self.assertEqual(eg.FakeGitHub._tag_commit(self.gh.read()['repos'][R], 'v1.3.0'), sha_b)
        # One publish = one tag object plus one ref write. A second publish would add a second pair.
        tag_objects = [a for a in self.gh.mutation_argvs() if 'git/tags' in ' '.join(a)]
        ref_writes = [a for a in self.gh.mutation_argvs() if 'git/refs' in ' '.join(a)]
        self.assertEqual((len(tag_objects), len(ref_writes)), (1, 1), 'B publishes exactly once')


class ConcurrentProjectsTests(E2EBase):
    """Scenario 4: two independent projects run concurrently without crossing state."""

    def test_two_projects_keep_separate_checkpoints_and_never_cross_merge(self):
        self.world.add_project('alpha', R, 1)
        beta = 'example-owner/beta'
        self.world.add_project('beta', beta, 2)
        pa = self.gh.add_pr(R, title='A bump', body='', head_sha='a1' * 20, head_ref='renovate/a',
                            user=ew.eg.RENOVATE_USER)
        pb = self.gh.add_pr(beta, title='B bump', body='', head_sha='b1' * 20, head_ref='renovate/b',
                            user=ew.eg.RENOVATE_USER)
        self.world.script('alpha', [self._reviewed('alpha renovate verified', pa, repo=R)])
        self.world.script('beta', [self._reviewed('beta renovate verified', pb, repo=beta)])
        # Hold alpha's CI pending while beta's is green: beta must not inherit alpha's state.
        self.gh.set_checks(R, pa, 'a1' * 20, [{'name': 'required', 'bucket': 'pending'}])
        self.gh.set_checks(beta, pb, 'b1' * 20, [{'name': 'required', 'bucket': 'pass'}])

        # Each project runs on its own thread with its own worker, against the shared
        # fake GitHub and quota lock. Iterations within one project stay sequential.
        errors = self.run_concurrently({'alpha': 3, 'beta': 4})
        self.assertEqual(errors, [])

        self.assertEqual(self.gh.pr(R, pa)['state'], 'open', 'alpha stays unmerged while its CI is pending')
        self.assertEqual(self.gh.pr(beta, pb)['state'], 'closed')
        merges = self.gh.mutation_argvs(['gh', 'pr', 'merge'])
        self.assertEqual([m[m.index('--repo') + 1] for m in merges], [beta])
        # Each project keeps only its own checkpoint: alpha still waits on CI, beta waits on main CI.
        self.assertEqual(self.checkpoint('alpha')['phase'], 'ci')
        self.assertEqual(self.checkpoint('alpha')['pr_number'], pa)
        self.assertEqual(self.checkpoint('beta')['phase'], 'postmerge')
        self.assertEqual(self.checkpoint('beta')['pr_number'], pb)
        self.assertEqual({s['project'] for s in self.sessions('code')}, {'alpha', 'beta'})


class IdleAndSelectionTests(E2EBase):
    """Scenario 5: an idle backlog and an OMO NO_ACTION decision cost no further AI sessions."""

    def test_no_action_decision_stops_ai_until_the_board_changes(self):
        self.world.add_project('alpha', R, 1)
        issue = self.gh.add_issue(R, title='Vague idea', body='tbd', project='example-owner/1', status='Backlog')
        self.world.script('alpha', [{'output': 'AUTOCONTROLLER_NO_ACTION'}])
        self.drive('alpha', 1)
        self.assertEqual(len(self.sessions('selection')), 1)
        self.assertEqual(self.gh.mutations(), [])
        self.assertIsNone(self.checkpoint())

        # Unchanged board: idle polling must not start a second selection.
        self.expire_retries('alpha')
        self.drive('alpha', 3)
        self.assertEqual(len(self.sessions()), 1, 'idle board must not start an AI session')

        # A real change to the board wakes triage exactly once; with no script left the fake fails loudly.
        self.gh.set_project_status('example-owner/1', issue, 'Review')
        self.world.script('alpha', [{'output': 'AUTOCONTROLLER_NO_ACTION'}])
        self.drive('alpha', 1)
        self.assertEqual(len(self.sessions('selection')), 2)


class OutageTests(E2EBase):
    """Scenario 6: GitHub outage fails closed; restart keeps the persisted decision."""

    def test_outage_after_selection_keeps_decision_and_restart_does_not_reselect(self):
        self.world.add_project('alpha', R, 1)
        issue = self.gh.add_issue(R, title='Feature Z', body='z', project='example-owner/1', status='Backlog')
        # Selection succeeds; then the outage starts before the controller can claim the Issue.
        self.world.script('alpha', [{'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue,
                                     'outage_after': True}])
        with self.assertRaises(ew.ctl.ControllerError):
            self.world.worker('alpha').one_iteration()  # claim needs GitHub, which is now down
        self.assertEqual(self.checkpoint()['decision'], 'issue', 'decision persisted before GitHub is needed')
        self.assertEqual(self.gh.project_status('example-owner/1', issue), 'Backlog')
        self.assertEqual(len(self.sessions('selection')), 1)

        # The outage stays up: iterations raise (run() would back off); no AI or mutation occurs.
        for _ in range(2):
            self.expire_retries('alpha')
            with self.assertRaises(ew.ctl.ControllerError):
                self.world.worker('alpha').one_iteration()
        self.assertEqual(len(self.sessions('selection')), 1, 'outage must not trigger another paid selection')
        self.assertEqual(len(self.sessions('code')), 0)

        # Restart: clear the outage; the persisted decision is applied, not recomputed.
        self.gh.set_outage(False)
        self.expire_retries('alpha')
        self.drive('alpha', 1)
        self.assertEqual(len(self.sessions('selection')), 1, 'no duplicate paid selection after restart')
        self.assertEqual(self.gh.project_status('example-owner/1', issue), 'In Progress')

    def test_outage_before_any_ai_session_fails_closed_with_no_mutations(self):
        self.world.add_project('alpha', R, 1)
        self.gh.add_issue(R, title='Feature Q', body='q', project='example-owner/1', status='Backlog')
        self.gh.set_outage(True)
        with self.assertRaises(ew.ctl.ControllerError):
            self.world.worker('alpha').one_iteration()
        self.gh.set_outage(False)
        self.assertEqual(self.sessions(), [])
        self.assertEqual(self.gh.mutations(), [])
        self.assertIsNone(self.checkpoint())


class CheckpointAndQuotaTests(E2EBase):
    """A pre-session wrapper exit is ordinary failure, not native quota evidence."""

    def test_prose_429_does_not_pause_other_projects(self):
        self.world.add_project('alpha', R, 1)
        beta = 'example-owner/beta'
        self.world.add_project('beta', beta, 2)
        self.gh.add_issue(R, title='Feature A', body='a', project='example-owner/1', status='Backlog')
        self.gh.add_issue(beta, title='Feature B', body='b', project='example-owner/2', status='Backlog')
        self.world.script('alpha', [{'output': 'HTTP 429 quota exceeded', 'rc': 1}])
        self.world.script('beta', [{'output': 'AUTOCONTROLLER_NO_ACTION'}])
        self.drive('alpha', 1)
        self.assertFalse(self.world.worker('alpha').state.quota_blocked())
        self.drive('beta', 1)
        self.assertEqual([s['project'] for s in self.sessions()], ['alpha', 'beta'])

    def test_unstarted_coding_recovers_same_task_without_quota_gate(self):
        self.world.add_project('alpha', R, 1)
        issue = self.gh.add_issue(R, title='Feature Q', body='q', project='example-owner/1', status='Backlog')
        marker_row = lambda: cdb.read_marker(self.world.state, 'alpha')
        self.world.script('alpha', [
            {'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue},
            {'output': 'CLI failed before creating a session; HTTP 429 mentioned in log',
             'rc': 1, 'marker': 'starting'},
        ])
        self.drive('alpha', 2)
        self.assertIsNotNone(marker_row(), 'the failed dispatch retains its marker until it is verified')
        checkpoint = self.checkpoint()
        self.assertEqual((checkpoint['kind'], checkpoint['number']), ('issue', issue))
        self.assertFalse(self.world.worker('alpha').state.quota_blocked())
        first_code = self.sessions('code')[0]

        # During ordinary error backoff, even a verified unstarted marker must not re-admit the task.
        self.drive('alpha', 1)
        self.assertEqual(len(self.sessions()), 2)
        self.assertIsNone(marker_row(), 'the wrapper verified that the prior attempt never became a session')
        clears = [json.loads(line) for line in (self.world.e2e / 'invocations.jsonl').read_text().splitlines()
                  if '"kind": "clear_unstarted"' in line]
        self.assertEqual([c['rc'] for c in clears], [0])
        self.expire_retries('alpha')
        self.world.script('alpha', [{'output': 'coding done'}])
        self.drive('alpha', 1)
        code = self.sessions('code')
        self.assertEqual(len(code), 2, 'exactly one resumed coding session')
        self.assertEqual(code[1]['prompt'], first_code['prompt'], 'resume reuses the same task prompt')
        self.assertEqual(len(self.sessions('selection')), 1, 'quota recovery never reselects work')
        self.assertEqual(self.gh.project_status('example-owner/1', issue), 'In Progress')


class CrashRecoveryTests(E2EBase):
    """Scenario 7: a lost merge response, then restarts at ci and postmerge, never duplicate work."""

    def _lose_merge_response(self):
        """Apply `gh pr merge` in the fake GitHub, then raise as if the response was lost."""
        original = self.gh.run_gh

        def lossy(argv, actor='controller', input=None):
            if argv[1:3] == ['pr', 'merge'] and actor == 'controller' and not getattr(self, '_lost', False):
                self._lost = True
                original(argv, actor=actor, input=input)  # GitHub accepted and applied the merge
                raise ew.ctl.ControllerError(f'Command rc=1: {argv}: connection reset after merge')
            return original(argv, actor=actor, input=input)

        self.gh.run_gh = lossy
        self.addCleanup(setattr, self.gh, 'run_gh', original)

    def _ready_pr(self) -> int:
        self.world.add_project('alpha', R, 1)
        return self.gh.add_pr(R, title='Ready', body='', head_sha=SHA_FIX, head_ref='renovate/ready',
                              user=ew.eg.RENOVATE_USER)

    def test_lost_merge_response_then_restart_completes_without_second_merge(self):
        pr = self._ready_pr()
        self.gh.set_checks(R, pr, SHA_FIX, [{'name': 'required', 'bucket': 'pass'}])
        self.world.script('alpha', [self._reviewed('renovate verified', pr)])
        self.step_until('ci')
        self._lose_merge_response()
        with self.assertRaises(ew.ctl.ControllerError):
            for _ in range(3):
                self.restart().one_iteration()  # the merge call is applied, then its response is lost
        self.assertEqual(self.gh.pr(R, pr)['state'], 'closed', 'GitHub applied the merge')
        self.assertEqual(self.checkpoint()['phase'], 'merge', 'the checkpoint still says merge')

        merge_sha = self.gh.pr(R, pr)['merge_commit_sha']
        self.gh.set_run(R, merge_sha, 'completed', 'success')
        self.restart().one_iteration()  # restart: merged PR is recognised, no second merge
        self.assertEqual(self.checkpoint()['phase'], 'postmerge')
        self.restart().one_iteration()  # restart again: postmerge green -> complete
        self.assertIsNone(self.checkpoint())
        self.assertEqual(len(self.merges()), 1, 'exactly one successful merge in total')
        self.assertEqual(len(self.sessions()), 1, 'no extra AI session after the lost response')

    def test_throttled_merge_response_preserves_checkpoint_and_reconciles_once(self):
        pr = self._ready_pr()
        self.gh.set_checks(R, pr, SHA_FIX, [{'name': 'required', 'bucket': 'pass'}])
        self.world.script('alpha', [self._reviewed('renovate verified', pr)])
        self.step_until('merge')
        checkpoint = self.checkpoint()
        worker = self.restart()
        clock = [1_000.0]
        attempts = []
        fake_command = controller_github.command
        api = ew.ctl.github_api

        def runner(argv, **kwargs):
            if argv[:3] == ['gh', 'api', 'rate_limit']:
                return ew.ctl.subprocess.CompletedProcess(argv, 0,
                    '{"resources":{"core":{"limit":5000,"remaining":4000,"reset":2000},'
                    '"graphql":{"limit":5000,"remaining":4000,"reset":2000}}}', '')
            if argv[:3] != ['gh', 'pr', 'merge']:
                return ew.ctl.subprocess.run(argv, **kwargs)
            attempts.append(argv)
            fake_command(argv)  # GitHub applied the write, but gh did not confirm it.
            return ew.ctl.subprocess.CompletedProcess(argv, 1, '',
                '* Request to https://api.github.com/graphql\n< HTTP/2.0 429 Too Many Requests\n'
                '< Retry-After: 60\n* Request took 2ms\n')

        def command(argv, **kwargs):
            if argv[:3] == ['gh', 'pr', 'merge']:
                rc, out, error = controller_github.gh_call(argv, **kwargs)
                self.fail(f'expected a typed GitHub throttle, got rc={rc}: {out} {error}')
            return fake_command(argv, **kwargs)

        budget = api.Budget(clock=lambda: clock[0], runner=runner)
        state = ensure_db(self.world.state / storage.DB_NAME)
        budget_store = storage.Store(state)
        self.addCleanup(budget_store.close)
        budget.configure(budget_store, stop=worker.state.stop)
        with unittest.mock.patch.object(api, 'API', budget), unittest.mock.patch.object(controller_github, 'command', command):
            with self.assertRaises(ew.ctl.GitHubRateLimited) as caught:
                worker.one_iteration()
        self.assertTrue(caught.exception.dispatched)
        self.assertEqual(self.checkpoint(), checkpoint)
        self.assertEqual(cdb.read_retries(worker), {})
        self.assertEqual(worker.state.db.load_backoff('alpha')['failures'], 0)
        # A GitHub rate limit must not write any AI quota state into controller.db: the quota stays the empty open state.
        quota = read_quota(worker.state.state_home / storage.DB_NAME, {}) or {}
        self.assertFalse(quota.get("legacy_blocked"))
        self.assertEqual(quota.get("models"), {})
        self.assertEqual(quota.get("sources"), {})
        self.assertEqual(quota.get("unresolved"), {})
        self.assertIsNone(quota.get("probe"))

        worker = self.restart()
        restored = api.Budget(clock=lambda: clock[0], runner=runner)
        restored_store = storage.Store(state)
        self.addCleanup(restored_store.close)
        restored.configure(restored_store, stop=worker.state.stop)
        self.assertEqual(restored.cooldowns['secondary']['until'], 1_060.0)
        clock[0] = 1_061.0
        merge_sha = self.gh.pr(R, pr)['merge_commit_sha']
        self.gh.set_run(R, merge_sha, 'completed', 'success')
        with unittest.mock.patch.object(api, 'API', restored), unittest.mock.patch.object(controller_github, 'command', command):
            worker.one_iteration()
            self.assertEqual(self.checkpoint()['phase'], 'postmerge')
            worker.one_iteration()
        self.assertIsNone(self.checkpoint())
        self.assertEqual(len(attempts), 1)
        self.assertEqual(len(self.merges()), 1)
        self.assertEqual(len(self.sessions()), 1)

    def test_restart_at_ci_and_postmerge_never_duplicates_ai_or_merge(self):
        pr = self._ready_pr()
        self.world.script('alpha', [self._reviewed('renovate verified', pr)])
        self.step_until('ci')
        self.gh.set_checks(R, pr, SHA_FIX, [{'name': 'required', 'bucket': 'pending'}])
        self.restart().one_iteration()  # restart at ci: still pending, no AI, no merge
        self.assertEqual(self.checkpoint()['phase'], 'ci')
        self.assertEqual(self.merges(), [])

        self.gh.set_checks(R, pr, SHA_FIX, [{'name': 'required', 'bucket': 'pass'}])
        self.step_until('postmerge')  # ci -> merge (one merge) -> postmerge
        self.assertEqual(len(self.merges()), 1)
        merge_sha = self.gh.pr(R, pr)['merge_commit_sha']
        self.gh.set_run(R, merge_sha, 'queued')
        self.restart().one_iteration()  # restart at postmerge: pending main CI, no duplicate merge
        self.assertEqual(self.checkpoint()['phase'], 'postmerge')
        self.assertEqual(len(self.merges()), 1)
        self.gh.set_run(R, merge_sha, 'completed', 'success')
        self.restart().one_iteration()
        self.assertIsNone(self.checkpoint())
        self.assertEqual(len(self.merges()), 1)
        self.assertEqual(len(self.sessions()), 1, 'restarts never start a second AI session')


class RenovateDeterministicMergeTests(E2EBase):
    """Issue #230: the untouched original Renovate PR merges or waits with no agent; everything else keeps review."""

    GREEN = [{'name': 'required', 'bucket': 'pass'}, {'name': 'renovate/stability-days', 'bucket': 'pass'}]
    PENDING = [{'name': 'required', 'bucket': 'pass'}, {'name': 'renovate/stability-days', 'bucket': 'pending'}]
    PENDING_CI = [{'name': 'required', 'bucket': 'pending'}]  # CI still running: the backlog holds briefly (issue #340)
    FAILED = [{'name': 'required', 'bucket': 'fail'}]

    def setUp(self):
        super().setUp()
        self.world.add_project('alpha', R, 1)
        # Git gives GIT_COMMITTER_* precedence over config; the offline runner exports them, so clear them here so the
        # checkout's own operator identity is the one signed off.
        env=unittest.mock.patch.dict(os.environ)
        env.start();self.addCleanup(env.stop)
        for key in ('GIT_COMMITTER_NAME','GIT_COMMITTER_EMAIL','GIT_AUTHOR_NAME','GIT_AUTHOR_EMAIL'):
            os.environ.pop(key,None)

    def _original(self, rows, *, head=RENOVATE_HEAD, ref='renovate/dep', **kwargs) -> int:
        kwargs.setdefault('commits', [eg.renovate_commit(head)])
        kwargs.setdefault('user', eg.RENOVATE_USER)
        pr = self.gh.add_pr(R, title='Bump dep', body='', head_sha=head, head_ref=ref, **kwargs)
        if rows is not None:
            self.gh.set_checks(R, pr, head, rows)
        return pr

    def _route(self, pr: int) -> str:
        return self.restart().gates.renovate_route(pr, controller_github.gh_json('api', f'repos/{R}/pulls/{pr}'))

    def _blocked(self):
        return unittest.mock.patch.object(controller_state.WorkerState, 'quota_blocked', return_value=True)

    def _finish_green_main(self, pr: int):
        self.gh.set_run(R, self.gh.pr(R, pr)['merge_commit_sha'], 'completed', 'success')
        self.restart().one_iteration()
        self.assertIsNone(self.checkpoint())

    def test_green_original_pr_merges_at_the_verified_sha_with_zero_agent_calls(self):
        pr = self._original(self.GREEN)
        self.drive('alpha', 1)
        self.assertEqual(self.checkpoint()['phase'], 'postmerge')
        self.assertNotIn('review_evidence', self.checkpoint(), 'no Oracle approval is invented')
        self.drive('alpha', 1)  # main CI still queued: ownership is kept
        self.assertEqual(self.checkpoint()['phase'], 'postmerge')
        self._finish_green_main(pr)
        self.assertEqual([m[-2:] for m in self.merges()], [['--match-head-commit', RENOVATE_HEAD]])
        self.assertIn('--squash', self.merges()[0])
        self.assertNotIn('--admin', self.merges()[0])
        self.assertEqual(self.sessions(), [])

    def test_pending_missing_or_protected_pr_waits_without_agent_merge_or_task_ownership(self):
        pr = self._original(None)
        for rows, state in ((None, None), (self.PENDING, None), ([{'name': 'other', 'bucket': 'pass'}], None),
                            (self.GREEN, 'blocked'), (self.GREEN, 'unknown'), (self.GREEN, ''),
                            (self.GREEN, 'some-new-state')):
            with self.subTest(rows=rows, state=state):
                if rows is not None:
                    self.gh.set_checks(R, pr, RENOVATE_HEAD, rows)
                if state is not None:
                    self.gh.set_mergeable_state(R, pr, state)
                self.restart().one_iteration()
                with unittest.mock.patch.object(ew.ctl.time, 'time', return_value=ew.ctl.time.time() + 7200):
                    self.restart().one_iteration()  # no hourly CI-wait assessment either
                self.assertIsNone(self.checkpoint())
                self.assertEqual((self.merges(), self.sessions()), ([], []))
        self.gh.set_mergeable_state(R, pr, 'clean')
        self.restart().one_iteration()
        self.assertEqual(len(self.merges()), 1, 'it merges once GitHub permits it')
        self.assertEqual(self.sessions(), [])

    def test_waiting_pr_does_not_hold_the_backlog(self):
        self._original(self.PENDING)
        issue = self.gh.add_issue(R, title='Feature', body='x', project='example-owner/1', status='Backlog')
        self.world.script('alpha', [{'output': f'AUTOCONTROLLER_SELECT_ISSUE #{issue}'}])
        self.drive('alpha', 1)
        self.assertEqual((self.checkpoint()['kind'], self.checkpoint()['number']), ('issue', issue))

    def _backlog(self) -> int:
        return self.gh.add_issue(R, title='Feature', body='x', project='example-owner/1', status='Backlog')

    def _clock(self) -> list:
        """A fake clock for the CI hold window and the retry gates (issue #340). Advance it with `now[0] += seconds`.

        `time.monotonic` drives the hold window; `time.time` (retry deadlines, `until`) runs on the same timeline.
        """
        now = [1000.0]
        epoch = 1_800_000_000.0
        for name, read in (('monotonic', lambda: now[0]), ('time', lambda: now[0] + epoch)):
            patcher = unittest.mock.patch.object(ew.ctl.time, name, read)
            patcher.start()
            self.addCleanup(patcher.stop)
        return now

    def _deliver_on(self, worker, pr: int):
        """Finish the delivery of `pr` on the same worker: the CI window lives on that instance (issue #358)."""
        self.gh.set_run(R, self.gh.pr(R, pr)['merge_commit_sha'], 'completed', 'success')
        worker.one_iteration()
        self.assertIsNone(self.checkpoint())

    def test_pending_renovate_ci_holds_the_backlog_then_merges_when_green(self):
        pr = self._original(None)  # the required check has not been reported yet
        self._backlog()
        worker = self.world.worker('alpha')
        now = self._clock()
        delay = worker.one_iteration()
        self.assertIsNone(self.checkpoint(), 'no Issue is selected while the Renovate CI runs')
        self.assertEqual(self.sessions(), [])
        self.assertGreater(delay, 0)
        self.assertLessEqual(delay, controller_worker.RENOVATE_CI_WAIT_SECONDS)
        now[0] += 60
        self.gh.set_checks(R, pr, RENOVATE_HEAD, self.GREEN)
        worker.one_iteration()
        self.assertEqual((self.checkpoint()['number'], self.checkpoint()['phase']), (pr, 'postmerge'))
        self.assertEqual(len(self.merges()), 1)
        self.assertEqual(self.sessions(), [], 'the Renovate PR merged without an agent or a selection')

    def test_pending_renovate_window_is_bounded_and_not_reset_by_new_heads_or_polls(self):
        pr = self._original(self.PENDING_CI)
        issue = self._backlog()
        self.world.script('alpha', [{'output': f'AUTOCONTROLLER_SELECT_ISSUE #{issue}'}])
        worker = self.world.worker('alpha')
        now = self._clock()
        limit = controller_worker.RENOVATE_CI_WAIT_SECONDS
        worker.one_iteration()  # the window starts
        now[0] += limit / 2
        self.gh.set_head(R, pr, SHA_RENOVATE, [eg.renovate_commit(SHA_RENOVATE)])
        self.gh.set_checks(R, pr, SHA_RENOVATE, self.PENDING_CI)
        worker.one_iteration()  # a new head and a poll do not extend the window
        self.assertIsNone(self.checkpoint())
        now[0] += limit / 2 + 1
        worker.one_iteration()  # the limit has passed: backlog work proceeds
        self.assertEqual((self.checkpoint()['kind'], self.checkpoint()['number']), ('issue', issue))
        self.assertEqual(len(self.sessions('selection')), 1)

    def test_ready_renovate_pr_merges_ahead_of_a_pending_one_without_waiting(self):
        self._original(self.PENDING_CI)
        ready = self._original(self.GREEN)
        self._backlog()
        self.drive('alpha', 1)
        self.assertEqual((self.checkpoint()['number'], self.checkpoint()['phase']), (ready, 'postmerge'))
        self.assertEqual(len(self.merges()), 1)

    def test_mergeable_renovate_pr_wins_over_an_earlier_agent_pr(self):
        self._original(self.FAILED)  # listed first, needs the repair workflow
        ready = self._original(self.GREEN)
        self.drive('alpha', 1)
        self.assertEqual((self.checkpoint()['number'], self.checkpoint()['phase']), (ready, 'postmerge'))
        self.assertEqual((self.sessions(), len(self.merges())), ([], 1))

    def test_unstarted_selection_resumes_as_a_renovate_merge_first(self):
        ready = self._original(self.GREEN)
        self._backlog()
        cdb.seed_checkpoint(self.restart(), {'kind': 'selection', 'number': 0, 'url': f'https://github.com/{R}',
                                             'phase': 'selection', 'started': 0.0})
        cdb.seed_retry(self.restart(), 'selection:0', {'failures': 1, 'until': 0, 'reason': 'orchestrator selection exited 1'})
        self.drive('alpha', 1)
        self.assertEqual((self.checkpoint()['number'], self.checkpoint()['phase']), (ready, 'postmerge'))
        self.assertEqual((self.sessions('selection'), len(self.merges())), ([], 1))
        self.assertNotIn('selection:0', cdb.read_retries(self.restart()), 'the replaced selection leaves no retry behind (#340)')

    def test_paused_selection_does_not_rescan_renovate_prs_on_every_pass(self):
        # Issue #340: a paused selection keeps its checkpoint and retries every 15 s. The merge-only Renovate
        # scan in that resume path must be paced, or each pass lists every PR and reads its state again.
        self._original(self.PENDING)  # a stability-days wait: no hold, so the selection path runs
        self._backlog()
        self._clock()
        worker = self.world.worker('alpha')
        cdb.seed_checkpoint(worker, {'kind': 'selection', 'number': 0, 'url': f'https://github.com/{R}',
                                     'phase': 'selection', 'started': 0.0})
        real = controller_github.renovate_prs
        with unittest.mock.patch.object(controller_worker.controller_github, 'renovate_prs', side_effect=real) as scan, \
                unittest.mock.patch.object(controller_state.WorkerState, 'roles_unassigned_reason',
                                           return_value='no role is assigned'):
            worker.one_iteration()
            worker.one_iteration()  # the same fake instant: the scan is not due again
        self.assertEqual(scan.call_count, 1, 'an immediate second pass must not rescan the Renovate PRs')
        self.assertEqual(self.checkpoint()['kind'], 'selection', 'the paused selection keeps its checkpoint')

    def test_repeatedly_deferred_agent_pr_cannot_starve_the_backlog_past_the_window(self):
        # Issue #340: a permanently pending PR and a failed PR whose agent defers for 20 minutes at a time must
        # not keep re-arming the CI window. The backlog Issue has to be selected within one window of the first hold.
        self._original(self.PENDING_CI)
        failed = self._original(self.FAILED)
        issue = self._backlog()
        # The first script is the failed PR's agent turn (it defers); the second is the backlog selection.
        self.world.script('alpha', [{'output': 'fixing'}, {'output': f'AUTOCONTROLLER_SELECT_ISSUE #{issue}'}])
        worker = self.world.worker('alpha')
        now = self._clock()
        limit = controller_worker.RENOVATE_CI_WAIT_SECONDS
        deferral = 1200
        start = now[0]
        selected_at = None
        for _ in range(limit // 60 + 10):  # enough passes to cover the window and a little margin
            cycled = len(self.sessions('code'))
            worker.one_iteration()
            if self.sessions('selection'):
                selected_at = now[0] - start  # backlog selection has started
                break
            if len(self.sessions('code')) > cycled:
                # The agent turn deferred: hand the checkpoint off and keep the deferral for 20 minutes (as defer_task does).
                self.restart().state.finish_checkpoint('agent-exit-handoff')
                cdb.seed_retry(worker, f'renovate:{failed}',
                               {'failures': 1, 'until': ew.ctl.time.time() + deferral, 'reason': 'deferred: vendor'})
            now[0] += 60
        self.assertIsNotNone(selected_at, 'the backlog was starved by the deferring agent PR')
        self.assertLessEqual(selected_at, limit + deferral,
                             'the backlog waits at most one bounded window plus one deferral')

    def test_each_successful_renovate_delivery_renews_the_ci_wait_for_pending_prs(self):
        # Issue #358 (Tendo): B waits for CI from minute 0 and A is delivered at minute 21. The original window would end at
        # minute 30, but the delivery renews it to minute 51, so B's refresh and poll at minute 30 still hold the backlog.
        # B turns green at minute 36 and is delivered first. A second pending PR then gets a window from that delivery.
        pr_b = self._original(self.PENDING_CI)
        issue = self._backlog()
        self.world.script('alpha', [{'output': f'AUTOCONTROLLER_SELECT_ISSUE #{issue}'}])
        worker = self.world.worker('alpha')
        now = self._clock()
        worker.one_iteration()  # minute 0: the first hold starts
        now[0] += 15 * 60
        pr_a = self._original(self.GREEN, head=SHA_FIX, ref='renovate/a')
        worker.one_iteration()  # minute 15: the merge alone does not renew the window
        now[0] += 6 * 60
        self._deliver_on(worker, pr_a)  # minute 21: the verified delivery renews it
        now[0] += 9 * 60
        self.gh.set_head(R, pr_b, SHA_RENOVATE, [eg.renovate_commit(SHA_RENOVATE)])
        self.gh.set_checks(R, pr_b, SHA_RENOVATE, self.PENDING_CI)
        worker.one_iteration()  # minute 30: the pre-delivery window would have ended here
        self.assertIsNone(self.checkpoint(), 'the minute-21 delivery keeps the backlog held past minute 30')
        now[0] += 6 * 60
        self.gh.set_checks(R, pr_b, SHA_RENOVATE, self.GREEN)
        worker.one_iteration()  # minute 36: the eligible PR takes priority over the backlog
        self.assertEqual((self.checkpoint()['number'], self.checkpoint()['phase']), (pr_b, 'postmerge'))
        self.assertEqual(self.sessions('selection'), [])
        self._deliver_on(worker, pr_b)  # minute 36: a second delivery
        self._original(self.PENDING_CI, head=REPAIR_SHA, ref='renovate/c')
        now[0] += 14 * 60
        worker.one_iteration()  # minute 50: the second window is still open
        self.assertIsNone(self.checkpoint())
        now[0] += 10 * 60
        worker.one_iteration()  # minute 60: past the first window's end (51), so only a second renewal holds it
        self.assertIsNone(self.checkpoint())
        now[0] += 6 * 60
        worker.one_iteration()  # minute 66: the second window ends with no further delivery
        self.assertEqual((self.checkpoint()['kind'], self.checkpoint()['number']), ('issue', issue))

    def test_without_another_delivery_the_ci_wait_expires_at_minute_51_and_an_empty_backlog_keeps_it(self):
        # Issue #358: a minute-21 delivery ends its window at minute 51 despite polls and head refreshes. A poll with no
        # backlog (minute 25) keeps the live window, so the Issue that returns then waits for minute 51, not a new window.
        pr_b = self._original(self.PENDING_CI)
        issue = self._backlog()
        self.world.script('alpha', [{'output': f'AUTOCONTROLLER_SELECT_ISSUE #{issue}'}])
        worker = self.world.worker('alpha')
        now = self._clock()
        worker.one_iteration()  # minute 0: the first hold starts
        now[0] += 15 * 60
        pr_a = self._original(self.GREEN, head=SHA_FIX, ref='renovate/a')
        worker.one_iteration()  # minute 15: the merge alone does not start the window
        now[0] += 6 * 60
        self._deliver_on(worker, pr_a)  # minute 21: the verified delivery starts it
        now[0] += 4 * 60
        self.gh.set_project_status('example-owner/1', issue, 'Done')
        worker.one_iteration()  # minute 25: no backlog, so the live window is kept
        self.gh.set_project_status('example-owner/1', issue, 'Backlog')
        now[0] += 15 * 60
        self.gh.set_head(R, pr_b, SHA_RENOVATE, [eg.renovate_commit(SHA_RENOVATE)])
        self.gh.set_checks(R, pr_b, SHA_RENOVATE, self.PENDING_CI)
        worker.one_iteration()  # minute 40: a refresh and a poll do not renew the window
        self.assertIsNone(self.checkpoint(), 'the backlog waits for the minute-21 window, not a new one')
        now[0] += 9 * 60
        worker.one_iteration()  # minute 49: a merge-time window (ends at 45) would have expired already
        self.assertIsNone(self.checkpoint())
        now[0] += 2 * 60
        worker.one_iteration()  # minute 51: the window expires and the backlog Issue is selected
        self.assertEqual((self.checkpoint()['kind'], self.checkpoint()['number']), ('issue', issue))

    def test_an_expired_window_is_not_restarted_by_a_different_pending_pr(self):
        # Issue #358: a delivery opens a window; PR X is pending inside it. After expiry X closes and a different PR Y is
        # pending on the next pass. The window does not restart for Y, so selection proceeds at once.
        pr = self._original(self.GREEN)
        issue = self._backlog()
        self.world.script('alpha', [{'output': f'AUTOCONTROLLER_SELECT_ISSUE #{issue}'}])
        worker = self.world.worker('alpha')
        now = self._clock()
        worker.one_iteration()  # minute 0: the merge
        self._deliver_on(worker, pr)  # minute 0: delivery, the window runs to minute 30
        pr_x = self._original(self.PENDING_CI, head=SHA_RENOVATE, ref='renovate/x')
        now[0] += 5 * 60
        worker.one_iteration()  # minute 5: X is pending, so the live window holds the backlog
        self.assertIsNone(self.checkpoint())
        self.assertEqual(self.sessions('selection'), [])
        now[0] += 26 * 60
        self.gh._txn(lambda d: d['repos'][R]['prs'][str(pr_x)].__setitem__('state', 'closed'))
        self._original(self.PENDING_CI, head=sha('c5'), ref='renovate/y')
        worker.one_iteration()  # minute 31: the window has expired; Y does not restart it
        self.assertEqual((self.checkpoint()['kind'], self.checkpoint()['number']), ('issue', issue))
        self.assertEqual(len(self.sessions('selection')), 1)

    def test_a_window_is_not_restarted_when_no_scan_completes_inside_it(self):
        # Issue #358: a delivery at minute 21 opens a window to minute 51. The PR listing is rate limited from minute 22
        # to minute 54, so no scan completes inside the window. X is still pending at minute 55: the expired window is not
        # restarted, and the backlog proceeds at once.
        self._original(self.PENDING_CI)
        issue = self._backlog()
        self.world.script('alpha', [{'output': f'AUTOCONTROLLER_SELECT_ISSUE #{issue}'}])
        worker = self.world.worker('alpha')
        now = self._clock()
        worker.one_iteration()  # minute 0: X is pending and starts the first window to minute 30
        self.assertIsNone(self.checkpoint())
        now[0] += 21 * 60
        pr_g = self._original(self.GREEN, head=SHA_FIX, ref='renovate/g')
        worker.one_iteration()  # minute 21: G merges
        self._deliver_on(worker, pr_g)  # minute 21: the delivery renews the window to minute 51
        limited = ew.ctl.GitHubRateLimited('graphql', ew.ctl.time.time() + 600)
        with unittest.mock.patch.object(controller_github, 'renovate_prs', side_effect=limited):
            now[0] += 60
            with self.assertRaises(ew.ctl.GitHubRateLimited):
                worker.one_iteration()  # minute 22: the PR listing is rate limited
            now[0] += 32 * 60
            with self.assertRaises(ew.ctl.GitHubRateLimited):
                worker.one_iteration()  # minute 54: still rate limited; no scan completes inside the window
        now[0] += 60
        worker.one_iteration()  # minute 55: X is pending; the window ran out at minute 51 and is not restarted
        self.assertIsNotNone(self.checkpoint(), 'a window restarted at minute 55 holds the backlog')
        self.assertEqual((self.checkpoint()['kind'], self.checkpoint()['number']), ('issue', issue))
        self.assertEqual(len(self.sessions('selection')), 1)

    def test_an_idle_poll_with_nothing_pending_ends_an_expired_window(self):
        # Issue #358: an unchanged idle poll with no Renovate PR pending ends an expired window. A different PR that turns
        # pending later, with a board change, then gets its own full wait rather than the stale expired deadline.
        issue = self._backlog()
        self.world.script('alpha', [{'output': 'AUTOCONTROLLER_NO_ACTION'}])
        worker = self.world.worker('alpha')
        now = self._clock()
        worker.one_iteration()  # minute 0: the backlog is triaged to no action, which stores the idle state
        green = self._original(self.GREEN)
        worker.one_iteration()  # minute 0: the merge
        self._deliver_on(worker, green)  # minute 0: delivery, the window runs to minute 30
        now[0] += 31 * 60
        self.expire_retries('alpha')
        worker.one_iteration()  # minute 31: unchanged idle poll, nothing pending: the expired window ends
        self.assertEqual(len(self.sessions('selection')), 1)
        self._original(self.PENDING_CI, head=sha('c5'), ref='renovate/y')
        self.gh.set_project_status('example-owner/1', issue, 'Review')
        self.world.script('alpha', [{'output': f'AUTOCONTROLLER_SELECT_ISSUE #{issue}'}])
        self.expire_retries('alpha')
        worker.one_iteration()  # minute 31: a board change wakes triage; Y is pending and gets a full wait
        self.assertIsNone(self.checkpoint(), 'Y holds the backlog for its own full window')
        now[0] += 30 * 60
        worker.one_iteration()  # minute 61: Y's window has ended, so the backlog proceeds
        self.assertEqual((self.checkpoint()['kind'], self.checkpoint()['number']), ('issue', issue))

    def test_an_idle_poll_with_a_pending_pr_keeps_an_expired_window(self):
        # Issue #358: an unchanged idle poll with a Renovate PR still pending leaves an expired window in place. When the
        # board then changes, the backlog proceeds at once, because the window has already run out.
        issue = self._backlog()
        self.world.script('alpha', [{'output': 'AUTOCONTROLLER_NO_ACTION'}])
        worker = self.world.worker('alpha')
        now = self._clock()
        worker.one_iteration()  # minute 0: the backlog is triaged to no action, which stores the idle state
        green = self._original(self.GREEN)
        worker.one_iteration()  # minute 0: the merge
        self._deliver_on(worker, green)  # minute 0: delivery, the window runs to minute 30
        self._original(self.PENDING_CI, head=SHA_RENOVATE, ref='renovate/x')
        now[0] += 31 * 60
        self.expire_retries('alpha')
        worker.one_iteration()  # minute 31: X is pending on an unchanged idle poll; the expired window is kept
        self.assertEqual(len(self.sessions('selection')), 1)
        self.gh.set_project_status('example-owner/1', issue, 'Review')
        self.world.script('alpha', [{'output': f'AUTOCONTROLLER_SELECT_ISSUE #{issue}'}])
        self.expire_retries('alpha')
        worker.one_iteration()  # minute 31: the board changes; X is still pending, but its window has run out
        self.assertIsNotNone(self.checkpoint(), 'a new window held the backlog for the still-pending PR')
        self.assertEqual((self.checkpoint()['kind'], self.checkpoint()['number']), ('issue', issue))

    def test_an_empty_backlog_poll_with_a_pending_pr_keeps_an_expired_window(self):
        # Issue #358: an empty-backlog poll must not give a still-pending PR a new wait. When an Issue arrives, it is
        # selected at once, because the window has already run out.
        green = self._original(self.GREEN)
        worker = self.world.worker('alpha')
        now = self._clock()
        worker.one_iteration()  # minute 0: the merge, with no backlog Issue
        self._deliver_on(worker, green)  # minute 0: delivery, the window runs to minute 30
        self._original(self.PENDING_CI, head=SHA_RENOVATE, ref='renovate/x')
        now[0] += 31 * 60
        worker.one_iteration()  # minute 31: empty backlog with X pending; the expired window is kept
        issue = self._backlog()
        self.world.script('alpha', [{'output': f'AUTOCONTROLLER_SELECT_ISSUE #{issue}'}])
        self.expire_retries('alpha')
        worker.one_iteration()  # minute 31: the Issue arrives while X is still pending
        self.assertIsNotNone(self.checkpoint(), 'a new window held the backlog for the still-pending PR')
        self.assertEqual((self.checkpoint()['kind'], self.checkpoint()['number']), ('issue', issue))

    def test_selection_ends_the_window_so_a_later_pending_pr_gets_a_full_one(self):
        # Issue #340/#358: backlog selection that proceeds inside a live window ends it. The late PR turns pending inside the
        # old window (minute 26), so only the selection clear separates it from the old deadline: after selection, minute 31
        # must hold the backlog for a full new window. Without the clear, the old window would expire at minute 30 and
        # selection would proceed at minute 31 while the late PR is still pending.
        pr = self._original(self.GREEN)
        issue = self._backlog()
        self.world.script('alpha', [{'output': f'AUTOCONTROLLER_SELECT_ISSUE #{issue}'}])
        worker = self.world.worker('alpha')
        now = self._clock()
        worker.one_iteration()  # minute 0: the merge
        self._deliver_on(worker, pr)  # minute 0: delivery, the window runs to minute 30
        now[0] += 25 * 60
        worker.one_iteration()  # minute 25: no PR is pending, so selection proceeds inside the live window
        self.assertEqual((self.checkpoint()['kind'], self.checkpoint()['number']), ('issue', issue))
        self.restart().state.finish_checkpoint('agent-exit-handoff')
        self._original(self.PENDING_CI, head=sha('b4'), ref='renovate/late')
        now[0] += 60
        worker.one_iteration()  # minute 26: the late PR is pending inside the old window; the selection clear must hold it
        now[0] += 5 * 60
        worker.one_iteration()  # minute 31: past the old minute-30 deadline, which selection ended
        self.assertIsNone(self.checkpoint(), 'a full new window holds the backlog for the late pending PR')
        self.assertEqual(len(self.sessions('selection')), 1)

    def test_renovate_routes_separate_a_ci_wait_from_a_time_or_protection_wait(self):
        self.assertEqual(self._route(self._original(self.PENDING_CI)), 'pending')
        self.assertEqual(self._route(self._original(self.PENDING)), 'wait', 'stability days is a time gate')
        blocked = self._original(self.GREEN)
        self.gh.set_mergeable_state(R, blocked, 'blocked')
        self.assertEqual(self._route(blocked), 'wait', 'protection with green CI is not a CI wait')

    def test_only_the_proven_original_green_candidate_routes_to_merge(self):
        self.assertEqual(self._route(self._original(self.GREEN)), 'merge')
        renovate, human = eg.renovate_commit(RENOVATE_HEAD), eg.pushed_commit(SHA_FIX)
        web_edit = {**eg.renovate_commit(SHA_FIX), 'author': human['author']}
        cases = {
            'failed CI': {'rows': self.FAILED},
            'draft': {'draft': True},
            'agent or human commit on top': {'head': SHA_FIX, 'commits': [renovate, human]},
            'signed web edit on top': {'head': SHA_FIX, 'commits': [renovate, web_edit]},
            'signed web edit alone': {'head': SHA_FIX, 'commits': [web_edit]},
            'spoofed author email': {'commits': [eg.pushed_commit(RENOVATE_HEAD, eg.RENOVATE_USER)]},
            'commit list is not the head': {'commits': [eg.renovate_commit(SHA_FIX)]},
            'merge commit': {'commits': [{**renovate, 'parents': [{'sha': '1' * 40}, {'sha': '2' * 40}]}]},
            'unreadable signature': {'commits': [{**renovate, 'commit': {}}]},
            'human PR author': {'user': {'login': 'renovate[bot]', 'type': 'User', 'id': 3003}},
            'fork head': {'head_repo': 'example-fork/alpha'},
            'onboarding PR': {'ref': 'renovate/configure'},
        }
        for name, case in cases.items():
            with self.subTest(name):
                self.assertEqual(self._route(self._original(case.pop('rows', self.GREEN), **case)), 'agent')
        with self.subTest('retry entry of an agent task without a finished row'):
            pr = self._original(self.GREEN)
            cdb.seed_retry(self.restart(), f'renovate:{pr}', {'failures': 1, 'until': 0, 'reason': 'OpenCode exit 1'})
            self.assertEqual(self._route(pr), 'agent')
        for state in ('unstable', 'has_hooks'):
            with self.subTest(state):
                pr = self._original(self.GREEN)
                self.gh.set_mergeable_state(R, pr, state)
                self.assertEqual(self._route(pr), 'merge')
        for state in ('dirty', 'behind'):
            with self.subTest(state):
                pr = self._original(self.GREEN)
                self.gh.set_mergeable_state(R, pr, state)
                self.assertEqual(self._route(pr), 'agent')

    def test_failed_pr_enters_the_agent_workflow_and_turning_green_never_skips_review(self):
        pr = self._original(self.FAILED)
        self.world.script('alpha', [{'output': 'looked at CI, no review'}])
        self.drive('alpha', 1)
        self.assertEqual(len(self.sessions('code')), 1)
        self.gh.set_checks(R, pr, RENOVATE_HEAD, self.GREEN)
        self.drive('alpha', 1)  # ci: green, but no Oracle evidence
        self.assertEqual(self.checkpoint()['phase'], 'code')
        self.assertIn('evidence', self.checkpoint()['review_feedback'])
        # Even after the task is handed off, the PR stays in the normal workflow.
        self.restart().state.finish_checkpoint('agent-exit-handoff')
        self.assertEqual(self._route(pr), 'agent')
        self.assertEqual(self.merges(), [])

    def test_change_before_the_merge_call_drops_the_stale_decision(self):
        real_cycle = controller_worker.ProjectWorker._cycle
        pr = self._original(self.GREEN)

        def run(change):
            def cycle(worker, *args, **kwargs):
                change()  # after selection found it mergeable, before the merge phase reads it
                return real_cycle(worker, *args, **kwargs)
            with unittest.mock.patch.object(controller_worker.ProjectWorker, '_cycle', cycle):
                self.restart().one_iteration()
            self.assertIsNone(self.checkpoint())
            self.assertEqual((self.merges(), self.sessions()), ([], []))

        run(lambda: self.gh.set_mergeable_state(R, pr, 'unknown'))  # the base moved
        self.gh.set_mergeable_state(R, pr, 'clean')
        run(lambda: self.gh.set_checks(R, pr, RENOVATE_HEAD, self.PENDING))
        self.gh.set_checks(R, pr, RENOVATE_HEAD, self.GREEN)
        run(lambda: self.gh.set_head(R, pr, SHA_RENOVATE, [eg.renovate_commit(SHA_RENOVATE)]))  # Renovate rebased
        self.restart().one_iteration()
        self.assertEqual(self.merges(), [], 'the old green result does not count for the new head')
        self.gh.set_checks(R, pr, SHA_RENOVATE, self.GREEN)
        run(lambda: self.gh.set_head(R, pr, SHA_FIX, [eg.renovate_commit(SHA_RENOVATE), eg.pushed_commit(SHA_FIX)]))
        self.gh.set_checks(R, pr, SHA_FIX, self.GREEN)
        self.assertEqual(self._route(pr), 'agent')
        self.gh.set_head(R, pr, SHA_RENOVATE, [eg.renovate_commit(SHA_RENOVATE)])
        self.restart().one_iteration()
        self.assertEqual([m[-1] for m in self.merges()], [SHA_RENOVATE])

    def test_change_during_the_merge_call_is_refused_by_github_and_starts_over(self):
        original = self.gh.run_gh
        self.addCleanup(setattr, self.gh, 'run_gh', original)
        pr = self._original(self.GREEN)
        changes = [lambda: self.gh.set_mergeable_state(R, pr, 'blocked'),
                   lambda: self.gh.set_head(R, pr, SHA_FIX, [eg.renovate_commit(SHA_FIX)])]
        for change in changes:
            def racing(argv, actor='controller', input=None, change=change):
                if argv[:3] == ['gh', 'pr', 'merge']:
                    change()
                return original(argv, actor=actor, input=input)
            self.gh.run_gh = racing
            self.restart().one_iteration()
            self.gh.run_gh = original
            self.assertEqual(self.gh.pr(R, pr)['state'], 'open')
            self.assertIsNone(self.checkpoint())
            self.gh.set_mergeable_state(R, pr, 'clean')
        self.assertEqual(self.sessions(), [])

    def test_lost_merge_response_is_recovered_without_a_second_merge(self):
        pr = self._original(self.GREEN)
        original = self.gh.run_gh
        self.addCleanup(setattr, self.gh, 'run_gh', original)

        def lossy(argv, actor='controller', input=None):
            out = original(argv, actor=actor, input=input)
            if argv[:3] == ['gh', 'pr', 'merge']:
                raise ew.ctl.ControllerError('connection reset after merge')
            return out
        self.gh.run_gh = lossy
        with self.assertRaises(ew.ctl.ControllerError):
            self.restart().one_iteration()
        self.assertEqual(self.checkpoint()['phase'], 'merge')
        self.restart().one_iteration()
        self.assertEqual(self.checkpoint()['phase'], 'postmerge')
        self._finish_green_main(pr)
        self.assertEqual((len(self.merges()), self.sessions()), (1, []))

    def test_quota_block_still_merges_the_original_and_holds_the_failed_pr(self):
        failed = self._original(self.FAILED, head=SHA_FIX)
        pr = self._original(self.GREEN)
        with self._blocked():
            self.restart().one_iteration()
            self.assertEqual((self.checkpoint()['number'], self.checkpoint()['phase']), (pr, 'postmerge'))
            self._finish_green_main(pr)
            self.restart().one_iteration()
            self.assertIsNone(self.checkpoint(), 'the failed PR does not take ownership while no agent can run')
            self.assertEqual(self.sessions(), [])
        self.world.script('alpha', [{'output': 'fixing'}])
        self.drive('alpha', 1)
        self.assertEqual(len(self.sessions('code')), 1)
        self.assertEqual(self.checkpoint()['number'], failed)

    def test_red_main_after_a_deterministic_merge_uses_the_reviewed_repair_workflow(self):
        pr = self._original(self.GREEN)
        self.drive('alpha', 1)
        self.gh.set_run(R, self.gh.pr(R, pr)['merge_commit_sha'], 'completed', 'failure')
        self.drive('alpha', 1)
        self.assertEqual(self.checkpoint()['phase'], 'repair')
        self.expire_retries('alpha')
        self.world.script('alpha', [{'actions': [{'gh': ['gh', 'pr', 'create', '--repo', R, '--title', 'Repair main',
                                                         '--body', f'Autocontroller-Repair-For: #{pr}\nfix main',
                                                         '--head-sha', REPAIR_SHA]}],
                                     'output': 'repair PR opened, no review'}])
        self.drive('alpha', 1)
        self.assertEqual([s['phase'] for s in self.sessions()], ['repair'])
        repair = self.checkpoint()['pr_number']
        self.assertNotEqual(repair, pr)
        self.gh.set_checks(R, repair, REPAIR_SHA, self.GREEN)
        self.drive('alpha', 1)
        self.assertEqual(self.checkpoint()['phase'], 'code', 'a green repair PR still needs Oracle evidence')
        self.assertEqual(len(self.merges()), 1)

    OPERATOR_LINE = 'Signed-off-by: Example Operator <operator@example.invalid>'
    SQUASH_DEFAULT = 'Github default squash body.\n\nCo-authored-by: Ann <ann@example.invalid>\n'

    def _merge_body(self, pr: int) -> str:
        """The stored merge message without its title subject: the body the controller sent on stdin."""
        sha = self.gh.pr(R, pr)['merge_commit_sha']
        return self.gh.read()['repos'][R]['merge_messages'][sha]['message'].partition('\n\n')[2]

    def test_squash_merge_carries_the_operator_sign_off_once_and_keeps_co_authored_by(self):
        pr = self._original(self.GREEN, default_body=self.SQUASH_DEFAULT)
        self.world.projects['alpha']['merge_method'] = 'squash'
        self.drive('alpha', 1)
        merge = self.merges()[0]
        self.assertIn('--squash', merge)
        self.assertIn('--body-file', merge)
        self.assertEqual(merge[-2:], ['--match-head-commit', RENOVATE_HEAD])
        self.assertEqual(self._merge_body(pr), self.SQUASH_DEFAULT + self.OPERATOR_LINE + '\n')
        self.assertEqual(self._merge_body(pr).count(self.OPERATOR_LINE), 1)


class ActivityRecordThroughOneIterationTests(E2EBase):
    """Issue #357 defect 10: the real worker's pass publishes the activity record that the reader sees, with no mocked
    `_cycle`. The record is read from the state directory the way project_activity reads it."""

    GREEN = RenovateDeterministicMergeTests.GREEN
    PENDING = RenovateDeterministicMergeTests.PENDING
    PENDING_CI = RenovateDeterministicMergeTests.PENDING_CI
    _original = RenovateDeterministicMergeTests._original
    _finish_green_main = RenovateDeterministicMergeTests._finish_green_main

    def setUp(self):
        super().setUp()
        self.world.add_project('alpha', R, 1)
        env = unittest.mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for key in ('GIT_COMMITTER_NAME', 'GIT_COMMITTER_EMAIL', 'GIT_AUTHOR_NAME', 'GIT_AUTHOR_EMAIL'):
            os.environ.pop(key, None)

    def test_standalone_renovate_pr_through_merge_and_pending_then_green_main_ci(self):
        pr = self._original(self.GREEN)
        self.drive('alpha', 1)
        self.assertEqual(self.checkpoint()['phase'], 'postmerge')
        self.drive('alpha', 1)  # main CI still queued: the pass after the merge names it
        self.assertIn('renovate_main_ci', self.record_codes())
        self.assertNotIn('renovate_merge_blocked', self.record_codes())  # it merged: nothing refused it
        self._finish_green_main(pr)
        self.assertNotIn('renovate_main_ci', self.record_codes())
        self.assertIsNone(self.checkpoint())

    def test_pending_renovate_pr_with_no_backlog_is_named_not_idle(self):
        pr = self._original(self.PENDING_CI)
        self.drive('alpha', 1)
        self.assertNotIn('idle', self.record_codes())
        self.assertIn('renovate_pr_checks', self.record_codes())
        self.assertEqual(self.gh.pr(R, pr)['state'], 'open')

class QuotaBlockedReconcileTests(E2EBase):
    """The shared AI availability gate is closed. Checkpoints in ci/merge/postmerge still reconcile (no agent session);
    a code checkpoint never starts a paid run. The block is the `quota_blocked` seam: a restart builds a new
    worker, so the patch is class-wide for the duration of each `with` block."""

    def _blocked(self):
        return unittest.mock.patch.object(controller_state.WorkerState, 'quota_blocked', return_value=True)

    def _ready_pr(self) -> int:
        self.world.add_project('alpha', R, 1)
        return self.gh.add_pr(R, title='Ready', body='', head_sha=SHA_FIX, head_ref='renovate/ready',
                              user=ew.eg.RENOVATE_USER)

    def test_blocked_ci_checkpoint_with_passed_check_merges_exact_sha_then_postmerge_completes_without_ai(self):
        pr = self._ready_pr()
        self.world.script('alpha', [self._reviewed('renovate verified', pr)])
        self.step_until('ci')
        self.gh.set_checks(R, pr, SHA_FIX, [{'name': 'required', 'bucket': 'pass'}])
        sessions_before = len(self.sessions())
        with self._blocked():
            self.step_until('postmerge')  # ci -> merge -> postmerge while the quota is blocked
            self.assertEqual(len(self.merges()), 1, 'the exact-SHA merge runs while the quota is blocked')
            self.assertIn(SHA_FIX, self.merges()[0], 'the merge is pinned to the checked head SHA')
            merge_sha = self.gh.pr(R, pr)['merge_commit_sha']
            self.gh.set_run(R, merge_sha, 'completed', 'success')
            self.restart().one_iteration()  # green main CI completes the task
        self.assertIsNone(self.checkpoint(), 'green main CI completes the task')
        self.assertEqual(len(self.merges()), 1)
        self.assertEqual(len(self.sessions()), sessions_before, 'no paid call while the quota is blocked')

    def test_blocked_ci_checkpoint_with_failed_check_returns_to_code_then_agent_runs_after_gate_clears(self):
        pr = self._ready_pr()
        self.world.script('alpha', [self._reviewed('renovate verified', pr)])
        self.step_until('ci')
        self.gh.set_checks(R, pr, SHA_FIX, [{'name': 'required', 'bucket': 'fail'}])
        sessions_before = len(self.sessions())
        with self._blocked():
            self.restart().one_iteration()  # ci sees the failed required check
            checkpoint = self.checkpoint()
            self.assertEqual(checkpoint['phase'], 'code', 'a failed required check returns the task to code')
            self.assertIn('Required PR CI failed', checkpoint.get('review_feedback', ''))
            self.assertEqual(len(self.sessions()), sessions_before, 'no paid call while the quota is blocked')
            self.restart().one_iteration()  # code under the block: no agent session
            self.assertEqual(len(self.sessions()), sessions_before, 'code never starts a paid run while blocked')
        # Gate clears: the retry backoff expires and the quota is free, so the agent runs with the feedback.
        self.expire_retries('alpha')
        self.world.script('alpha', [{'output': 'coding done'}])
        self.drive('alpha', 1)
        self.assertGreater(len(self.sessions()), sessions_before, 'the agent runs once the gate clears')
        self.assertEqual(self.sessions()[-1]['phase'], 'code')

    def test_blocked_code_checkpoint_makes_no_paid_call(self):
        self.world.add_project('alpha', R, 1)
        issue = self.gh.add_issue(R, title='Feature C', body='c', project='example-owner/1', status='Backlog')
        self.world.script('alpha', [{'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue}])
        self.drive('alpha', 1)
        self.assertEqual(self.checkpoint()['phase'], 'code')
        sessions_before = len(self.sessions())
        self.world.script('alpha', [{'output': 'coding done'}])
        with self._blocked():
            self.drive('alpha', 2)
        self.assertEqual(len(self.sessions()), sessions_before, 'a code checkpoint never starts a paid run while blocked')
        self.assertEqual(self.checkpoint()['phase'], 'code')


class FakeChecksExitCodeTests(E2EBase):
    """Minor 4: the fake `gh pr checks` uses the real exit codes (8 pending, 1 fail, 0 pass).

    Exercised through the fake store: the same `checks_result` that `run_fn` routes to, then the
    controller's real `pr_ci_state` reading the result (its `subprocess.run` seam is replaced).
    """

    ARGV = ['gh', 'pr', 'checks', '{n}', '--repo', R, '--json', 'name,bucket,workflow']

    def test_controller_reads_pending_failed_and_passed_from_the_fake(self):
        self.world.add_project('alpha', R, 1)
        pr = self.gh.add_pr(R, title='t', body='b', head_sha=SHA_FIX)
        argv = [a.replace('{n}', str(pr)) for a in self.ARGV]
        cases = [('pending', 8, 'pending'), ('fail', 1, 'failed'), ('pass', 0, 'passed')]
        for bucket, code, state in cases:
            self.gh.set_checks(R, pr, SHA_FIX, [{'name': 'required', 'bucket': bucket}])
            done = ew.eg.checks_result(self.gh, list(argv))
            self.assertEqual(done.returncode, code, f'gh pr checks exit for {bucket}')
            with unittest.mock.patch.object(ew.ctl.subprocess, 'run', return_value=done):
                self.assertEqual(controller_github.pr_ci_state(R, pr), state, f'controller state for {bucket}')


class WorkerRunLoopOutageTests(E2EBase):
    """M3: the real ProjectWorker.run() loop under a GitHub outage, with a stop event.

    The loop must back off persistently (worker-backoff.json grows and survives), start no AI
    session, and stop cleanly when the stop event is set. Delays are kept to the 1 s floor.
    """

    def test_outage_backs_off_persistently_without_ai_and_stops_cleanly(self):
        self.world.add_project('alpha', R, 1)
        self.gh.add_issue(R, title='Feature Q', body='q', project='example-owner/1', status='Backlog')
        cfg = dict(self.world.projects['alpha'])
        gcfg = self.world.global_cfg()
        gcfg.update(retry_max_seconds=2, poll_seconds=1)
        stop = threading.Event()
        worker = controller_worker.ProjectWorker(cfg, gcfg, stop, self.world.quota_lock)
        self.world._workers.append(worker)  # closed by world.close_workers in cleanup
        # run() validates the checkout once before its first iteration. The E2E checkouts live in
        # the temp tree (outside DEFAULT_ROOT), so validation is skipped here on purpose and the
        # outage alone must drive every failure. Checkout validation is tested elsewhere.
        worker._validated = True
        self.gh.set_outage(True)

        thread = threading.Thread(target=worker.run, name='worker-alpha', daemon=True)
        thread.start()
        try:
            deadline = __import__('time').monotonic() + 60
            seen = []
            while __import__('time').monotonic() < deadline and len(seen) < 3:
                state = worker.state.db.load_backoff('alpha')
                if state['failures'] and (not seen or state['failures'] > seen[-1]):
                    seen.append(state['failures'])
                __import__('time').sleep(0.2)
            self.assertGreaterEqual(len(seen), 2, f'backoff must grow across retries, saw {seen}')
            self.assertEqual(seen, sorted(seen), 'the failure count only grows during an outage')
            self.assertGreater(worker.state.db.load_backoff('alpha')['failures'], 0,
                               'the backoff is persisted in controller.db while GitHub is down')
            self.assertEqual(self.sessions(), [], 'no AI session starts during the outage')
        finally:
            stop.set()
            thread.join(30)
        self.assertFalse(thread.is_alive(), 'the worker thread stops cleanly when the stop event is set')
        self.assertEqual(self.sessions(), [], 'stopping never starts an AI session')
        self.assertEqual(self.gh.mutations(), [], 'an outage produces no GitHub mutation')


class LearningGrantInstructionTests(unittest.TestCase):
    """The scripted agent reads the grant from the learning instruction text; no E2E world is needed."""

    def test_instruction_with_quoted_paths_and_double_quoted_form_parse(self):
        import e2e_agent as agent
        import memory
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "it's root"  # a space and an apostrophe: shlex.quote emits composite quoting
            pdir = Path(tmp) / 'my projects' / "o'brien"
            with unittest.mock.patch.object(memory, 'ROOT', root):
                text = memory.instruction(pdir, 'tok123')
            self.assertEqual(agent.learning_grant_from_instructions(text),
                             (root / 'memory.py', str(pdir / 'memory-grant.json'), 'tok123'))
        self.assertEqual(agent.learning_grant_from_instructions(
            'python3 "/x y/memory.py" --grant "/p q/memory-grant.json" --token T search "k"'),
            (Path('/x y/memory.py'), '/p q/memory-grant.json', 'T'))

    def test_malformed_instruction_text_returns_none(self):
        import e2e_agent as agent
        malformed = {
            'no command': 'memory.py --grant g --token t',
            'no arguments': 'python3',
            'missing token': 'python3 /m/memory.py --grant g --token',
            'wrong flag': 'python3 /m/memory.py --grant g --tok t',
            'unclosed quote': "python3 '/m/memory.py --grant g --token t",
            # A long run of "" that cannot match: the old regex backtracked exponentially on this shape.
            'quote run': 'python3 ' + '""' * 40 + ' --grant g',
        }
        for name, text in malformed.items():
            with self.subTest(name):
                self.assertIsNone(agent.learning_grant_from_instructions(text))


if __name__ == '__main__':
    unittest.main()
