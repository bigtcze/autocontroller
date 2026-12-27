"""E2E acceptance through the REAL safe wrapper (`opencode-project-safe.py`).

The controller's `run_wrapper` starts tests/e2e_real_wrapper.py, which runs the real wrapper code
unchanged. The wrapper talks to the fake OpenCode V2 CLI (tests/e2e_opencode.py). Only settle
timing is shortened (see the launcher's docstring). Every subprocess has a timeout.

Every test here runs with the memory runtime on (a stand-in Engram), so the controller issues
learning grants exactly as in production.
"""
import json
import subprocess
import sys
import secrets
from pathlib import Path
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import e2e_world as ew
import wrapper_loader

from test_e2e_controller import E2EBase, R, SHA_ISSUE
import storage  # noqa: E402
from controller_db import read_quota, seed_quota  # noqa: E402
import controller_db as cdb  # noqa: E402


class MarkerRow:
    """The pending marker of one project, as the old ``cycle.pending`` file API (exists/read_text/write_text/unlink).

    Every operation goes through controller.db; ``parent`` is the project's harness folder for legacy callers.
    """

    def __init__(self, state_home, project):
        self.state_home = Path(state_home)
        self.project = project
        self.parent = self.state_home / 'projects' / project

    def exists(self) -> bool:
        return cdb.read_marker(self.state_home, self.project) is not None

    def read_text(self, encoding=None) -> str:
        marker = cdb.read_marker(self.state_home, self.project)
        if marker is None:
            raise FileNotFoundError(f'no pending marker for {self.project}')
        return json.dumps(marker)

    def write_text(self, text: str, encoding=None) -> int:
        cdb.seed_marker(self.state_home, self.project, json.loads(text))
        return len(text)

    def unlink(self, missing_ok: bool = False) -> None:
        if self.exists():
            cdb.release_marker(self.state_home, self.project)
        elif not missing_ok:
            raise FileNotFoundError(f'no pending marker for {self.project}')

    def __str__(self) -> str:
        return str(self.state_home / storage.DB_NAME)


class RealWrapperBase(E2EBase):
    real_wrapper = True

    def setUp(self):
        super().setUp()
        self.world.start_engram()
        self.addCleanup(self.world.stop_engram)

    def rows(self, kind: str) -> list[dict]:
        path = self.world.e2e / 'invocations.jsonl'
        if not path.exists():
            return []
        parsed = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line]
        return [r for r in parsed if r.get('kind') == kind]

    def pending_marker(self):
        """The project's pending marker as a small file-like view over controller.db (the marker is a DB row)."""
        return MarkerRow(self.world.state, 'alpha')



class RealWrapperHappyPathTests(RealWrapperBase):
    def test_backlog_issue_through_the_real_wrapper_resumes_once_and_merges_exact_sha(self):
        self.world.add_project('alpha', R, 1)
        issue = self.gh.add_issue(R, title='Feature A', body='Implement A', project='example-owner/1',
                                  status='Backlog')
        self.world.script('alpha', [
            {'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue},
            # The coding session opens the PR, and its real `oracle` subagent reviews that exact head tree.
            {'actions': [{'gh': ['gh', 'pr', 'create', '--repo', R, '--title', 'Feature A',
                                 '--body', f'Closes #{issue}', '--head-sha', SHA_ISSUE]}],
             'descendants': [{'title': 'review', 'agent': 'oracle', 'outcome': 'succeeded',
                              'snapshot_tree': 'head',
                              'final_text': 'Reviewed.\nORACLE_REVIEW_OUTCOME: approve tree={tree}'}],
             'output': 'fixer completed; oracle reviewed'},
        ])
        self.drive('alpha', 1)  # selection -> In Progress
        self.assertEqual(self.gh.project_status('example-owner/1', issue), 'In Progress')
        self.drive('alpha', 1)  # coding session through the real wrapper opens the PR
        pr = next(p for p in self.gh.read()['repos'][R]['prs'].values()
                  if p['state'] == 'open' and p['head']['sha'] == SHA_ISSUE)
        self.gh.set_checks(R, pr['number'], SHA_ISSUE, [{'name': 'required', 'bucket': 'pending'}])
        self.drive('alpha', 1)
        self.gh.set_checks(R, pr['number'], SHA_ISSUE, [{'name': 'required', 'bucket': 'pass'}])
        self.drive('alpha', 2)  # exact-head green -> merge
        merged = self.gh.pr(R, pr['number'])
        self.assertEqual(merged['state'], 'closed')
        self.gh.set_run(R, merged['merge_commit_sha'], 'completed', 'success')
        self.drive('alpha', 1)

        self.assertIsNone(self.checkpoint())
        self.assertFalse(self.pending_marker().exists(), 'the wrapper marker is gone after completion')

        # One real-wrapper coding session with a guard title; one recovery turn into THAT session.
        code = self.sessions('code')
        self.assertEqual(len(code), 1)
        self.assertIn('[guard:', code[0]['title'])
        # The wrapper's `run` always ends with one recovery turn into its own session (selection too).
        resumes = self.rows('resume')
        code_resumes = [r for r in resumes if r['session_id'] == code[0]['session_id']]
        self.assertEqual(len(code_resumes), 1, 'exactly one resume turn into the coding session')
        self.assertEqual(code_resumes[0]['agent'], code[0]['agent'])
        self.assertEqual(code_resumes[0]['agent'], 'orchestrator')
        self.assertEqual(len(resumes), len(self.sessions()), 'one recovery turn per real-wrapper session')

        merges = self.merges()
        self.assertEqual(len(merges), 1)
        self.assertIn('--match-head-commit', merges[0])
        self.assertEqual(merges[0][-1], SHA_ISSUE)

    def test_learning_instructions_reach_the_coding_env_and_recovery_prompt_but_never_selection(self):
        self.world.add_project('alpha', R, 1)
        issue = self.gh.add_issue(R, title='Feature L', body='l', project='example-owner/1', status='Backlog')
        self.world.script('alpha', [
            {'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % issue},
            {'output': 'coding done'},
        ])
        self.drive('alpha', 2)
        selection, code = self.sessions()
        self.assertEqual(selection['phase'], 'selection')
        # `learning_instructions` is computed inside the fake OpenCode process from the env the
        # real wrapper passed on, so it proves the session env path, not only the controller's.
        self.assertFalse(selection['learning_instructions'], 'selection never gets a learning grant')
        self.assertTrue(code['learning_instructions'], 'the coding session env carries the grant')
        self.assertIn('Passive learning', code['prompt'], 'the coding prompt carries the learning instruction')
        self.assertEqual(selection['env']['AUTONOMY_PHASE'], 'selection')
        self.assertEqual(code['env']['AUTONOMY_PHASE'], 'code')
        # Each recovery prompt is built from the same env as its session: the coding recovery keeps
        # the grant, the selection recovery never gets one.
        by_id = {r['session_id']: r for r in self.rows('resume')}
        self.assertTrue(by_id[code['session_id']]['learning_instructions'],
                        'the coding recovery prompt carries the learning grant')
        self.assertFalse(by_id[selection['session_id']]['learning_instructions'],
                         'the selection recovery prompt never carries a learning grant')


class RealWrapperNativeQuotaTests(RealWrapperBase):
    class Probe:
        def __init__(self, model, turn_id, *, terminal=False):
            self.model, self.turn_id, self.terminal = model, turn_id, terminal
            self.submits = []
            self.ensure_calls = []

        def reconcile(self, model, session_id, turn_id):
            self.ensure_calls.append((model, session_id, turn_id))
            if self.terminal:
                return {'state': 'terminal', 'outcome': 'succeeded', 'response_model': model[1],
                        'response_provider': model[0], 'response_variant': model[2],
                        'response_turn_id': turn_id}
            return {'state': 'absent'}

        def ensure_session(self, model, session_id):
            self.ensure_calls.append((model, session_id))

        def preflight(self, model, session_id, turn_id):
            return None

        def submit(self, model, session_id, turn_id):
            self.submits.append((model, session_id, turn_id))

    def _select_and_trip_quota(self, *, child=False, terminal_model='default'):
        self.world.add_project('alpha', R, 1)
        issue = self.gh.add_issue(R, title='Feature Q', body='q', project='example-owner/1', status='Backlog')
        failure = {'outcome': 'failed', 'error': {'type': 'provider.rate-limit', 'message': 'typed quota'}}
        native = {'outcome': 'failed', 'error': failure['error']}
        if terminal_model != 'default':
            native['model'] = terminal_model
        code = {'output': 'coding handed off', 'root_final': {'outcome': 'succeeded', 'finish': 'stop'},
                'descendants': [{'title': 'builder', 'native_terminal': native}]} if child else {
                    'output': 'OpenCode failed', 'rc': 78, 'native_terminal': native}
        self.world.script('alpha', [{'output': f'AUTOCONTROLLER_SELECT_ISSUE #{issue}'}, code])
        self.drive('alpha', 2)
        return issue

    def test_native_quota_retains_task_until_verified_probe_then_recovers_same_root(self):
        issue = self._select_and_trip_quota()
        marker = self.pending_marker()
        self.assertTrue(marker.exists(), 'native stopped quota keeps the wrapper-owned root')
        checkpoint = self.checkpoint()
        self.assertEqual((checkpoint['kind'], checkpoint['number']), ('issue', issue))
        self.assertTrue(checkpoint.get('retry_same_task'))
        self.assertEqual(len(self.sessions('selection')), 1)
        self.assertEqual(len(self.sessions('code')), 1)
        gate = read_quota(self.world.state / storage.DB_NAME)
        self.assertTrue(gate.get('models'), 'typed native failure, not prose, blocks the shared quota gate')
        self.assertTrue(self.world.opencode_sessions())

        worker = self.world.worker('alpha')
        probe = self.Probe(('fixture-provider', 'fixture-model', 'default'), 'turn-probe')
        self.assertEqual(worker.state.quota.tick(probe), 'submitted')
        self.assertEqual(len(probe.submits), 1)
        # A persisted probe can be reconciled after a controller restart; do not resend the paid turn.
        probe.terminal = True
        restarted = self.world.worker('alpha')
        self.assertEqual(restarted.state.quota.tick(probe), 'cleared')
        self.assertEqual(len(probe.submits), 1)
        self.assertFalse(restarted.state.quota_blocked())

        self.expire_retries('alpha')
        self.world.script_resume('alpha', 'code', [{}])
        self.drive('alpha', 1)
        self.assertFalse(marker.exists(), 'verified stopped root is recovered and released')
        self.assertEqual(len(self.sessions('selection')), 1, 'same checkpoint resumes without reselection')
        resumes = self.rows('resume')
        self.assertEqual([row['phase'] for row in resumes], ['selection', 'code'])
        self.assertEqual(resumes[-1]['session_id'], self.sessions('code')[0]['session_id'])
        self.assertEqual(self.gh.project_status('example-owner/1', issue), 'In Progress')

    def test_malformed_native_variant_is_fail_closed_and_default_probe_cannot_recover(self):
        issue = self._select_and_trip_quota(terminal_model={"providerID": "fixture-provider",
                                                           "id": "fixture-model", "variant": "  "})
        worker = self.world.worker('alpha')
        self.assertTrue(worker.state.quota_blocked())
        state = read_quota(self.world.state / storage.DB_NAME)
        source = state['sources']['project:alpha']
        self.assertTrue(source['malformed'])
        self.assertIn('ses_', source['malformed'][0])
        probe = self.Probe(('fixture-provider', 'fixture-model', 'default'), 'turn-default', terminal=True)
        self.assertEqual(worker.state.quota.tick(probe), 'blocked')
        self.assertEqual(probe.submits, [], 'a malformed variant is never probed or cleared')
        restarted = self.world.worker('alpha')
        self.assertTrue(restarted.state.quota_blocked())
        self.assertEqual(restarted.state.quota.tick(probe), 'blocked')
        self.assertFalse([row for row in self.rows('resume') if row['phase'] == 'code'])
        self.assertEqual(self.gh.project_status('example-owner/1', issue), 'In Progress')

    def test_non_default_native_variant_is_probed_and_cleared_only_by_its_exact_triple(self):
        issue = self._select_and_trip_quota(terminal_model={"providerID": "fixture-provider",
                                                           "id": "fixture-model", "variant": "high"})
        worker = self.world.worker('alpha')
        self.assertTrue(worker.state.quota_blocked())
        gate = read_quota(self.world.state / storage.DB_NAME)
        attributed = [row for source in gate['sources'].values() for row in source.get('identities', {}).values()]
        self.assertIn(['fixture-provider', 'fixture-model', 'high'], attributed)
        probe = self.Probe(('fixture-provider', 'fixture-model', 'high'), 'turn-high')
        self.assertEqual(worker.state.quota.tick(probe), 'submitted')
        self.assertEqual(len(probe.submits), 1)
        probe.terminal = True
        self.assertEqual(worker.state.quota.tick(probe), 'cleared')
        self.assertFalse(self.world.worker('alpha').state.quota_blocked())
        self.expire_retries('alpha')
        self.world.script_resume('alpha', 'code', [{}])
        self.drive('alpha', 1)
        self.assertEqual(self.gh.project_status('example-owner/1', issue), 'In Progress')

    def test_model_less_native_quota_probe_resolves_then_real_wrapper_recovers_once(self):
        issue = self._select_and_trip_quota(terminal_model={})
        worker = self.world.worker('alpha')
        self.assertTrue(worker.state.quota_blocked())
        self.assertEqual(len([row for row in self.rows('resume') if row['phase'] == 'code']), 0)

        worker.state.quota.legacy_model_resolver = lambda: None
        worker.state.quota._resolve_legacy()
        self.assertTrue(worker.state.quota_blocked(), 'resolver None keeps admission closed')

        worker.state.quota.legacy_model_resolver = lambda: ('fixture-provider', 'fixture-model', 'default')
        worker.state.quota._resolve_legacy()
        probe = self.Probe(('fixture-provider', 'fixture-model', 'default'), 'turn-resolved')
        self.assertEqual(worker.state.quota.tick(probe), 'submitted')
        self.assertTrue(worker.state.quota_blocked(), 'probe is pending, so gate is not prematurely open')
        probe.terminal = True
        self.assertEqual(worker.state.quota.tick(probe), 'cleared')
        self.assertFalse(worker.state.quota_blocked())
        # The resolver model, not a guess, is what the native terminal was attributed to.
        gate = read_quota(self.world.state / storage.DB_NAME)
        attributed = [row for source in gate['sources'].values() for row in source.get('identities', {}).values()]
        self.assertIn(['fixture-provider', 'fixture-model', 'default'], attributed)

        self.expire_retries('alpha')
        self.world.script_resume('alpha', 'code', [{}])
        worker.one_iteration()
        code = self.sessions('code')[0]
        resumes = [row for row in self.rows('resume') if row['session_id'] == code['session_id']]
        self.assertEqual(len(resumes), 1)
        self.assertEqual(len(self.sessions('code')), 1)
        self.assertFalse(self.pending_marker().exists())
        self.assertEqual(self.gh.project_status('example-owner/1', issue), 'In Progress')

    def test_absent_preallocation_retries_same_id_under_real_scheduler(self):
        issue = self._select_and_trip_quota()
        worker = self.world.worker('alpha')
        self.assertTrue(worker.state.quota_blocked())
        self.assertTrue(self.pending_marker().exists())
        marker = json.loads(self.pending_marker().read_text())
        # Simulate wrapper death after durable marker commit but before the POST.
        marker.update(status='starting', session_allocated=False,
                      session_id='ses_' + secrets.token_hex(16),
                      title='alpha code #1 [guard:absent-test]')
        self.pending_marker().write_text(json.dumps(marker), encoding='utf-8')
        self.expire_retries('alpha')
        self.drive('alpha', 1)
        self.assertTrue(self.pending_marker().exists(), 'blocked quota preserves the exact preallocation marker')
        self.assertEqual(json.loads(self.pending_marker().read_text())['session_id'], marker['session_id'])
        self.assertEqual(len([s for s in self.world.opencode_sessions().values() if not s.get('parentID')]), 2,
                         'only the prior selection root exists; no speculative duplicate allocation')

        probe = self.Probe(('fixture-provider', 'fixture-model', 'default'), 'turn-probe')
        worker = self.world.worker('alpha')
        self.assertEqual(worker.state.quota.tick(probe), 'submitted')
        self.assertTrue(worker.state.quota_blocked())
        probe.terminal = True
        self.assertEqual(worker.state.quota.tick(probe), 'cleared')
        self.expire_retries('alpha')
        self.world.script('alpha', [{'output': 'retry same preallocated prompt'}])
        worker = self.world.worker('alpha')
        worker.one_iteration()
        roots = [s for s in self.world.opencode_sessions().values() if not s.get('parentID')]
        allocated = [s for s in roots if s['id'] == marker['session_id']]
        self.assertEqual(len(allocated), 1)
        self.assertEqual(len(roots), 3, 'one selection root plus exactly one retried coding root')
        self.assertEqual(allocated[0]['title'], marker['title'])
        # The original quota-tripped coding root is a different ID; only the retry uses the preserved ID.
        self.assertEqual(len([s for s in self.sessions('code') if s['session_id'] == marker['session_id']]), 1)
        self.assertFalse(self.pending_marker().exists())
        self.assertEqual(self.gh.project_status('example-owner/1', issue), 'In Progress')

    def test_child_quota_blocks_other_workers_before_any_coding_recovery(self):
        self._select_and_trip_quota(child=True)
        worker = self.world.worker('alpha')
        self.assertEqual(worker.state.quota.models(), [('fixture-provider', 'fixture-model', 'default')])
        self.assertTrue(self.pending_marker().exists())
        self.assertEqual([row['phase'] for row in self.rows('resume')], ['selection'])
        self.world.add_project('beta', 'example-owner/beta', 2)
        self.gh.add_issue('example-owner/beta', title='Feature B', body='b',
                          project='example-owner/2', status='Backlog')
        self.world.script('beta', [{'output': 'AUTOCONTROLLER_NO_ACTION'}])
        self.drive('beta', 1)
        self.assertEqual([row['project'] for row in self.sessions()], ['alpha', 'alpha'])

    def test_same_root_recovery_requires_all_exact_reported_quota_evidence(self):
        self._select_and_trip_quota()
        worker = self.world.worker('alpha')
        probe = self.Probe(('fixture-provider', 'fixture-model', 'default'), 'turn-probe')
        self.assertEqual(worker.state.quota.tick(probe), 'submitted')
        probe.terminal = True
        self.assertEqual(worker.state.quota.tick(probe), 'cleared')
        # Removing the project snapshot after a successful global probe must not
        # authorize the wrapper to resume a prior paid root on a default-open gate.
        gate = self.world.state / storage.DB_NAME
        state = read_quota(gate)
        state['sources'].pop('project:alpha')
        state['unresolved'].pop('project:alpha', None)
        state['models'] = {}
        state['probe'] = None
        seed_quota(gate, state)
        self.expire_retries('alpha')
        env = self.world.worker('alpha').state.env()
        rc = subprocess.run([sys.executable, str(ew.REAL_WRAPPER),
                             'run', '--auto', '--title', 'same', 'PROMPT'],
                            cwd=self.world.checkout('alpha'), env=env,
                            capture_output=True, text=True, timeout=60)
        self.assertNotEqual(rc.returncode, 0, rc.stdout + rc.stderr)
        self.assertFalse(self.rows('resume')[1:], 'missing current attempt evidence cannot admit a resume')
        self.assertTrue(self.pending_marker().exists())

    def test_empty_active_snapshot_still_holds_on_durable_started_event(self):
        self.world.add_project('alpha', R, 1)
        root = 'ses_started_fixture'
        self.world.seed_opencode_session(root, title='started [guard:test]', directory=str(self.world.checkout('alpha')))
        self.world.opencode_store(lambda doc: doc.setdefault('event_logs', {}).update({
            root: [{'type': 'session.execution.started', 'data': {'sessionID': root}, 'seq': 1, 'version': 1}]}))
        marker = self.pending_marker()
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({'status': 'running', 'session_id': root,
                                      'title': 'started [guard:test]', 'started': 1}), encoding='utf-8')
        result = subprocess.run(
            [sys.executable, str(Path(__file__).parent / 'e2e_real_wrapper.py'),
             '--observe-pending'], cwd=self.world.checkout('alpha'), env=self.world.worker('alpha').state.env(),
            text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertEqual(json.loads(result.stdout)['state'], 'active')

    def test_restored_selection_with_active_child_settles_without_new_paid_turn(self):
        import e2e_opencode as op

        self.world.add_project('alpha', R, 1)
        issue = self.gh.add_issue(R, title='Feature A', body='a', project='example-owner/1', status='Backlog')
        self.world.script('alpha', [{'output': 'Selection needs reconciliation',
                                     'root_final': {'outcome': 'succeeded', 'finish': 'stop'}}])
        self.drive('alpha', 1)
        root = self.sessions('selection')[0]['session_id']
        child = 'ses_restored_child'
        self.world.seed_opencode_session(child, title='worker', directory=str(self.world.checkout('alpha')),
                                         parent=root, active_polls=-1)
        op._execution(self.world.e2e, child, 'started')
        self.world.worker('alpha').state.quota.report_failures('project:beta', [{"model": ('fixture-provider', 'fixture-model', 'default'), "terminal_id": 'ses_beta/msg_idle'}])
        self.drive('alpha', 1)
        self.assertTrue(self.pending_marker().exists(), 'active descendant prevents recovery admission')
        self.assertEqual(self.rows('resume'), [])

        self.world.set_active_polls(child, 0)
        def finish_child(doc):
            doc['sessions'][child].update(outcome='succeeded', time={'idle': 1})
        self.world.opencode_store(finish_child)
        op._execution(self.world.e2e, child, 'succeeded')
        op._execution(self.world.e2e, root, 'started')
        op._finish_root(self.world.e2e, root, {'root_final': {'outcome': 'succeeded', 'finish': 'stop'},
                                               'output': f'AUTOCONTROLLER_SELECT_ISSUE #{issue}'})
        op._execution(self.world.e2e, root, 'succeeded')
        # This marker was written before the restarted turn completed, not after its final response.
        cdb.seed_marker(self.world.state, 'alpha', {'status': 'running', 'session_id': root})
        self.drive('alpha', 1)
        self.assertFalse(self.pending_marker().exists())
        self.assertEqual(self.rows('resume'), [], 'deterministic settlement never sends a recovery prompt')
        self.assertTrue(self.world.worker('alpha').state.quota_blocked(), 'unrelated success cannot clear the gate')
        self.assertEqual(self.gh.project_status('example-owner/1', issue), 'In Progress')


class AiFailureCallerTests(RealWrapperBase):
    """Issue #152 item 4 through the REAL callers: one_iteration (selection and code) and _cycle (repair).

    Only the agent is the fake OpenCode. run_wrapper, the wrapper, the coordinator, the probe and each caller's rc branch
    run unmodified. A recovery turn that fails again is a native terminal with its own turn id (the fake's `turn` key).
    """

    AUTH = {'type': 'provider.auth', 'message': 'bad key'}
    MODEL = ('fixture-provider', 'fixture-model', 'default')

    def _fail_turn(self, turn):
        return {'outcome': 'failed', 'error': self.AUTH, 'turn': turn}

    def _probe_success(self):
        """The availability check: a submitted probe is verified successful, so the gate opens for this model."""
        worker = self.world.worker('alpha')
        probe = RealWrapperNativeQuotaTests.Probe(self.MODEL, 'turn-probe')
        self.assertEqual(worker.state.quota.tick(probe), 'submitted')
        probe.terminal = True
        self.assertEqual(worker.state.quota.tick(probe), 'cleared')
        self.assertFalse(self.world.worker('alpha').state.quota_blocked())

    def _retry_entry(self, key='issue:1'):
        return self.world.worker('alpha').state.retry_map().get(key)

    def _count(self):
        return int((self.world.worker('alpha').budget.recovery_record() or {}).get('count', 0))

    def test_code_phase_first_failure_costs_nothing_then_repeat_after_probe_is_one_retry(self):
        self.world.add_project('alpha', R, 1)
        issue = self.gh.add_issue(R, title='Feature A', body='a', project='example-owner/1', status='Backlog')
        self.world.script('alpha', [
            {'output': f'AUTOCONTROLLER_SELECT_ISSUE #{issue}'},
            {'output': 'OpenCode failed', 'rc': 78, 'native_terminal': self._fail_turn('msg_first')}])
        self.drive('alpha', 2)  # selection, then the code run whose root fails with provider.auth
        root = self.sessions('code')[0]['session_id']

        # First failure: the gate closes, but the failure costs nothing.
        self.assertTrue(self.world.worker('alpha').state.quota_blocked())
        self.assertIsNone(self._retry_entry(), 'the first failure records no retry')
        self.assertEqual(self._count(), 0, 'the first failure is not counted')
        self.assertTrue(self.pending_marker().exists(), 'the marker is kept')
        self.assertEqual(json.loads(self.pending_marker().read_text())['session_id'], root)
        self.assertTrue(self.checkpoint().get('retry_same_task'), 'the checkpoint is kept for the same root')

        # The availability check succeeds; the same root is resumed and fails again with a new turn.
        self._probe_success()
        self.expire_retries('alpha')
        self.world.script_resume('alpha', 'code', [{'native_terminal': self._fail_turn('msg_second')}])
        code_sessions_before = len(self.sessions('code'))
        self.drive('alpha', 1)

        retry = self._retry_entry()
        self.assertIsNotNone(retry, 'the repeat records exactly one retry')
        self.assertEqual(retry['failures'], 1)
        self.assertEqual(self._count(), 1, 'the repeat is one counted recovery attempt')
        self.assertEqual(json.loads(self.pending_marker().read_text())['session_id'], root, 'same marker and root')
        self.assertEqual(len(self.sessions('code')), code_sessions_before, 'no handoff: no new session')
        self.assertEqual(self.checkpoint()['kind'], 'issue')
        self.assertTrue(self.world.worker('alpha').state.quota_blocked(), 'the gate is closed again for the new failure')

        # Before the retry's until, one_iteration admits nothing.
        resumes_before = len(self.rows('resume'))
        self.world.script_resume('alpha', 'code', [{}])
        self.drive('alpha', 1)
        self.assertEqual(len(self.rows('resume')), resumes_before, 'no admission before the retry until')

        # The second availability check succeeds; after the retry's until, the same root resumes.
        self._probe_success()
        self.expire_retries('alpha')
        self.world.script_resume('alpha', 'code', [{}])
        self.drive('alpha', 1)
        self.assertEqual(len(self.rows('resume')), resumes_before + 1, 'after expiry the same root resumes once')
        self.assertEqual(self.rows('resume')[-1]['session_id'], root)

    def test_repeat_that_ends_by_the_cycle_deadline_is_exactly_one_retry(self):
        self.world.add_project('alpha', R, 1)
        issue = self.gh.add_issue(R, title='Feature T', body='t', project='example-owner/1', status='Backlog')
        self.world.script('alpha', [
            {'output': f'AUTOCONTROLLER_SELECT_ISSUE #{issue}'},
            {'output': 'OpenCode failed', 'rc': 78, 'native_terminal': self._fail_turn('msg_first')}])
        self.drive('alpha', 2)
        root = self.sessions('code')[0]['session_id']
        self.assertIsNone(self._retry_entry(f'issue:{issue}'))

        self._probe_success()
        self.expire_retries('alpha')
        # The resumed turn fails natively, but its client process hangs until the real cycle deadline stops it.
        self.world.script_resume('alpha', 'code', [{'native_terminal': self._fail_turn('msg_second'), 'hang': True}])
        self.world.cycle_timeout_seconds = 10
        self.drive('alpha', 1)
        self.world.cycle_timeout_seconds = 60

        self.assertEqual([row['session_id'] for row in self.rows('resume') if row['phase'] == 'code'], [root])
        retry = self._retry_entry(f'issue:{issue}')
        self.assertIsNotNone(retry, 'the repeat that timed out records a retry')
        self.assertIn('OpenCode exit 124', retry['reason'])
        self.assertEqual(retry['failures'], 1)
        self.assertEqual(self._count(), 1, 'the repeat is one counted recovery attempt')
        self.assertEqual(json.loads(self.pending_marker().read_text())['session_id'], root, 'the marker is kept')
        self.assertEqual(self.checkpoint()['number'], issue)
        self.assertTrue(self.world.worker('alpha').state.quota_blocked(), 'the new failure closes the gate again')

    def test_selection_first_failure_costs_nothing_and_repeat_is_exactly_one_retry(self):
        self.world.add_project('alpha', R, 1)
        issue = self.gh.add_issue(R, title='Feature S', body='s', project='example-owner/1', status='Backlog')
        self.world.script('alpha', [{'output': 'selection failed', 'rc': 78,
                                     'native_terminal': self._fail_turn('msg_sel_first')}])
        self.drive('alpha', 1)
        self.assertIsNone(self._retry_entry('selection:0'), 'the first selection failure records no retry')
        self.assertEqual(self._count(), 0)
        self.assertTrue(self.pending_marker().exists())

        self._probe_success()
        self.expire_retries('alpha')
        self.world.script_resume('alpha', 'selection', [{'native_terminal': self._fail_turn('msg_sel_second')}])
        self.drive('alpha', 1)
        retry = self._retry_entry('selection:0')
        self.assertIsNotNone(retry, 'the repeated selection failure records one retry')
        self.assertEqual(retry['failures'], 1)
        # Selection is not a budgeted recovery phase (RECOVERY_PHASES is code and repair), so it writes no count.
        self.assertEqual(self._count(), 0, 'selection is not a counted recovery phase')
        self.assertEqual(self.gh.project_status('example-owner/1', issue), 'Backlog', 'selection never got a task')


class AiFailureRepairCallerTests(RealWrapperBase):
    """Issue #152 item 4c: the repair caller (_cycle, phase repair) records one retry for a repeat, none for a first failure.

    A seeded `repair` checkpoint reaches the real repair branch with no GitHub reads stubbed; the fake agent answers the
    repair run, and the caller's own rc rule (`if not self.wrapper_failed(): self.retry(...)`) runs unmodified.
    """

    AUTH = {'type': 'provider.auth', 'message': 'bad key'}
    MODEL = ('fixture-provider', 'fixture-model', 'default')

    def _fail_turn(self, turn):
        return {'outcome': 'failed', 'error': self.AUTH, 'turn': turn}

    def _seed_repair(self, pr_number):
        worker = self.world.worker('alpha')
        cdb.seed_checkpoint(worker, {'kind': 'issue', 'number': 5, 'url': 'https://github.com/example-owner/alpha/issues/5',
                                     'phase': 'repair', 'pr_number': pr_number, 'repairing': True,
                                     'retry_same_task': True, 'started': 1.0})

    def _probe_success(self):
        worker = self.world.worker('alpha')
        probe = RealWrapperNativeQuotaTests.Probe(self.MODEL, 'turn-probe')
        self.assertEqual(worker.state.quota.tick(probe), 'submitted')
        probe.terminal = True
        self.assertEqual(worker.state.quota.tick(probe), 'cleared')
        self.assertFalse(self.world.worker('alpha').state.quota_blocked())

    def _count(self):
        return int((self.world.worker('alpha').budget.recovery_record() or {}).get('count', 0))

    def test_repair_first_failure_costs_nothing_and_repeat_is_exactly_one_retry(self):
        self.world.add_project('alpha', R, 1)
        pr = self.gh.add_pr(R, title='Repair main', body='Autocontroller-Repair-For: #5', head_sha='a' * 40,
                            head_ref='autocontroller/repair-5', user='example-owner')
        self._seed_repair(pr)
        self.world.script('alpha', [{'output': 'repair failed', 'rc': 78,
                                     'native_terminal': self._fail_turn('msg_rep_first')}])
        self.drive('alpha', 1)  # the real _cycle repair branch: the repair run fails with provider.auth
        self.assertIsNone(self.world.worker('alpha').state.retry_map().get('issue:5'),
                          'the first repair failure records no retry')
        self.assertEqual(self._count(), 0, 'the first repair failure is not counted')
        self.assertTrue(self.pending_marker().exists(), 'the repair marker is kept')
        self.assertEqual(self.checkpoint()['phase'], 'repair', 'the repair checkpoint is kept')

        self._probe_success()
        self.expire_retries('alpha')
        self.world.script_resume('alpha', 'repair', [{'native_terminal': self._fail_turn('msg_rep_second')}])
        self.drive('alpha', 1)
        retry = self.world.worker('alpha').state.retry_map().get('issue:5')
        self.assertIsNotNone(retry, 'the repeated repair failure records one retry')
        self.assertEqual(retry['failures'], 1)
        self.assertEqual(self._count(), 1, 'the repeat is one counted repair attempt')
        self.assertEqual(self.checkpoint()['phase'], 'repair', 'the repair checkpoint is kept')


class PreAdmissionEvidenceRereadTests(RealWrapperBase):
    """Fresh native rows must name exactly the observed identities before any paid spawn."""

    def _wrapper(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)  # guard modules bound to tmp are dropped by wrapper_loader, never reused
        return wrapper_loader.load_wrapper('preadmission_wrapper', AUTONOMY_PROJECT_ROOT=tmp.name,
                                           AUTONOMY_PROJECT_NAME='repo',
                                           AUTONOMY_CONTROLLER_DB=tmp.name + '/controller.db',
                                           AUTONOMY_OPENCODE='/bin/true')

    @staticmethod
    def _row(session, turn, provider=None, model=None):
        return {'session_id': session, 'turn_id': turn, 'provider_id': provider, 'model_id': model}

    def test_unchanged_observed_set_is_admitted_and_late_native_change_fails_closed(self):
        mod = self._wrapper()
        observed = {'ses_a/msg_1': ('p', 'm', 'default')}
        self.assertTrue(mod.guards['guard_admission'].quota_evidence_unchanged(observed, [self._row('ses_a', 'msg_1', 'p', 'm')]))
        # A structured failure recorded after observation must refuse the spawn.
        self.assertFalse(mod.guards['guard_admission'].quota_evidence_unchanged(
            observed, [self._row('ses_a', 'msg_1', 'p', 'm'), self._row('ses_b', 'msg_2', 'p', 'm')]))
        # Evidence that disappears from the tree is also a change.
        self.assertFalse(mod.guards['guard_admission'].quota_evidence_unchanged(observed, []))

    def test_new_native_model_for_an_unresolved_identity_fails_closed(self):
        mod = self._wrapper()
        observed = {'ses_a/msg_1': None}
        self.assertFalse(mod.guards['guard_admission'].quota_evidence_unchanged(observed, [self._row('ses_a', 'msg_1', 'p', 'm')]))
        self.assertTrue(mod.guards['guard_admission'].quota_evidence_unchanged(observed, [self._row('ses_a', 'msg_1')]))

    def test_late_native_model_or_variant_change_fails_closed(self):
        mod = self._wrapper()
        observed = {'ses_a/msg_1': ('p', 'm', 'default')}
        self.assertFalse(mod.guards['guard_admission'].quota_evidence_unchanged(
            observed, [{**self._row('ses_a', 'msg_1', 'p', 'm'), 'variant': 'high'}]))
        self.assertFalse(mod.guards['guard_admission'].quota_evidence_unchanged(
            observed, [{**self._row('ses_a', 'msg_1', 'p', 'm'), 'variant': 17}]))
        self.assertFalse(mod.guards['guard_admission'].quota_evidence_unchanged(
            observed, [{**self._row('ses_a', 'msg_1', 'p', 'other')}]))

    def test_gate_attributed_identity_with_model_less_native_rows_is_still_unchanged(self):
        mod = self._wrapper()
        observed = {'ses_a/msg_1': ('p', 'm', 'default')}
        self.assertTrue(mod.guards['guard_admission'].quota_evidence_unchanged(observed, [self._row('ses_a', 'msg_1')]))
