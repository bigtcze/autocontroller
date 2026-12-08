"""E2E acceptance through the REAL safe wrapper (`opencode-project-safe.py`).

The controller's `run_wrapper` starts tests/e2e_real_wrapper.py, which runs the real wrapper code
unchanged. The wrapper talks to the fake OpenCode V2 CLI (tests/e2e_opencode.py). Only settle
timing is shortened (see the launcher's docstring). Every subprocess has a timeout.

Every test here runs with the memory runtime on (a stand-in Engram), so the controller issues
learning grants exactly as in production.
"""
import json

from test_e2e_controller import E2EBase, R, SHA_ISSUE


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
        return self.world.state / 'projects' / 'alpha' / 'cycle.pending'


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
                        'response_provider': model[0], 'response_turn_id': turn_id}
            return {'state': 'absent'}

        def ensure_session(self, model, session_id):
            self.ensure_calls.append((model, session_id))

        def preflight(self, model, session_id, turn_id):
            return None

        def submit(self, model, session_id, turn_id):
            self.submits.append((model, session_id, turn_id))

    def _select_and_trip_quota(self, *, child=False):
        self.world.add_project('alpha', R, 1)
        issue = self.gh.add_issue(R, title='Feature Q', body='q', project='example-owner/1', status='Backlog')
        failure = {'outcome': 'failed', 'error': {'type': 'provider.rate-limit', 'message': 'typed quota'}}
        code = {'output': 'coding handed off', 'root_final': {'outcome': 'succeeded', 'finish': 'stop'},
                'descendants': [{'title': 'builder', 'native_terminal': failure}]} if child else {
                    'output': 'OpenCode failed', 'rc': 78, 'native_terminal': failure}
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
        gate = json.loads((self.world.state / 'ai-cooldown.json').read_text())
        self.assertTrue(gate.get('models'), 'typed native failure, not prose, blocks the shared quota gate')
        self.assertTrue(self.world.opencode_sessions())

        worker = self.world.worker('alpha')
        probe = self.Probe(('fixture-provider', 'fixture-model'), 'turn-probe')
        self.assertEqual(worker.quota.tick(probe), 'submitted')
        self.assertEqual(len(probe.submits), 1)
        # A persisted probe can be reconciled after a controller restart; do not resend the paid turn.
        probe.terminal = True
        restarted = self.world.worker('alpha')
        self.assertEqual(restarted.quota.tick(probe), 'cleared')
        self.assertEqual(len(probe.submits), 1)
        self.assertFalse(restarted.quota_blocked())

        self.expire_retries('alpha')
        self.world.script_resume('alpha', 'code', [{}])
        self.drive('alpha', 1)
        self.assertFalse(marker.exists(), 'verified stopped root is recovered and released')
        self.assertEqual(len(self.sessions('selection')), 1, 'same checkpoint resumes without reselection')
        resumes = self.rows('resume')
        self.assertEqual([row['phase'] for row in resumes], ['selection', 'code'])
        self.assertEqual(resumes[-1]['session_id'], self.sessions('code')[0]['session_id'])
        self.assertEqual(self.gh.project_status('example-owner/1', issue), 'In Progress')

    def test_child_quota_blocks_other_workers_before_any_coding_recovery(self):
        self._select_and_trip_quota(child=True)
        worker = self.world.worker('alpha')
        self.assertEqual(worker.quota.models(), [('fixture-provider', 'fixture-model')])
        self.assertTrue(self.pending_marker().exists())
        self.assertEqual([row['phase'] for row in self.rows('resume')], ['selection'])
        self.world.add_project('beta', 'example-owner/beta', 2)
        self.gh.add_issue('example-owner/beta', title='Feature B', body='b',
                          project='example-owner/2', status='Backlog')
        self.world.script('beta', [{'output': 'AUTOCONTROLLER_NO_ACTION'}])
        self.drive('beta', 1)
        self.assertEqual([row['project'] for row in self.sessions()], ['alpha', 'alpha'])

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
        result = __import__('subprocess').run(
            [__import__('sys').executable, str(__import__('pathlib').Path(__file__).parent / 'e2e_real_wrapper.py'),
             '--observe-pending'], cwd=self.world.checkout('alpha'), env=self.world.worker('alpha').env(),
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
        self.world.worker('alpha').quota.report_failure(('fixture-provider', 'fixture-model'),
                                                        'project:beta', 'ses_beta/msg_idle')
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
        self.pending_marker().write_text(json.dumps({'status': 'running', 'session_id': root}), encoding='utf-8')
        self.drive('alpha', 1)
        self.assertFalse(self.pending_marker().exists())
        self.assertEqual(self.rows('resume'), [], 'deterministic settlement never sends a recovery prompt')
        self.assertTrue(self.world.worker('alpha').quota_blocked(), 'unrelated success cannot clear the gate')
        self.assertEqual(self.gh.project_status('example-owner/1', issue), 'In Progress')
