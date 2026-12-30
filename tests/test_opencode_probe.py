import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import isolation  # noqa: E402, F401  (test isolation, issue #303)
from ai_quota import UNKNOWN_PENDING_SOURCE
import opencode_probe as op
from opencode_probe import DENY_ALL, PROBE_AGENT, PROBE_METADATA_KEY, PROBE_SYSTEM, PROBE_TEXT, PROBE_TITLE, ProbeAdapter


MODEL = ('openai', 'model-y', 'default')
SESSION_ID = 'ses_probe'
TURN_ID = 'msg_probe'


class ProbeAdapterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.home = base / 'state'
        self.home.mkdir(mode=0o700)
        self.root = base / 'project'
        self.root.mkdir()
        self.adapter = ProbeAdapter('opencode', self.home, [self.root])
        self.location = {'directory': str(self.adapter.location)}
        self.session = None
        self.active = {}
        self.messages = []
        self.inbox = []
        self.events = []
        # The durable replay is synchronized (ends with log.synced) unless a test models a partial replay.
        self.synced = True
        self.prompts = []
        self.config_overlays = []
        self.plugin_override = None
        self.plugin_drop = None
        self.mcp = []
        # The live probe agent's step limit: the managed config's value unless a test overrides it.
        self.steps = op.PROBE_AGENT_CONFIG[PROBE_AGENT]['steps']
        self.error_session = SESSION_ID
        # OpenCode's Model.Info: each variant has its own overlays, merged into that variant's requests.
        self.model = {'providerID': MODEL[0], 'id': MODEL[1], 'modelID': 'provider-model-y',
                      'variants': [{'id': 'high', 'settings': {}, 'headers': {}, 'body': {}}]}
        # Effective provider route per location directory; absent directories use the probe route.
        self.probe_provider = {'id': 'openai', 'name': 'OpenAI', 'activation': 'auto', 'package': 'openai',
                               'integrationID': 'openai', 'settings': {}, 'headers': {}, 'body': {}}
        self.project_providers = {}
        # Effective model rows per project directory (merged provider + model overlays, as OpenCode lists them).
        self.project_models = {}
        # The probe location's own /api/model rows; None means the single self.model row.
        self.probe_models = None
        self.probe_integrations = {
            'openai': {'id': 'openai', 'connections': [{'type': 'credential', 'id': 'cred-example'}]}}
        self.project_integrations = {}
        p = patch('opencode_probe.subprocess.run', side_effect=self.cli)
        p.start()
        self.addCleanup(p.stop)

    def cli(self, argv, **kwargs):
        self.assertEqual(argv[:2], ['opencode', 'api'])
        self.assertEqual(kwargs['cwd'], self.adapter.location)
        method, url = argv[2:4]
        payload = json.loads(argv[5]) if len(argv) == 6 else None
        path = urlsplit(url).path
        directory = parse_qs(urlsplit(url).query).get('location[directory]', [None])[0]
        if path == '/api/provider/openai' and directory != self.location['directory']:
            # A project location: its own effective route; no override means the same route as the probe.
            provider = self.project_providers.get(directory, self.probe_provider)
            response = {'location': {'directory': directory}, 'data': provider}
            return subprocess.CompletedProcess(argv, 0, json.dumps(response), '')
        if path.startswith('/api/integration/'):
            integration_id = path.rsplit('/', 1)[-1]
            integrations = (self.probe_integrations if directory == self.location['directory']
                            else self.project_integrations.get(directory, self.probe_integrations))
            if integration_id not in integrations:
                self.fail(f'unmodelled integration request: {integration_id}')
            response = {'location': {'directory': directory}, 'data': integrations[integration_id]}
            return subprocess.CompletedProcess(argv, 0, json.dumps(response), '')
        if path == '/api/model' and directory != self.location['directory']:
            # A project location: its effective model rows; no model overlay means the probe's own row.
            rows = self.project_models.get(directory, [self.model])
            response = {'location': {'directory': directory}, 'data': rows}
            return subprocess.CompletedProcess(argv, 0, json.dumps(response), '')
        if path in {'/api/config', '/api/plugin', '/api/mcp', '/api/agent', '/api/model', '/api/provider/openai'}:
            self.assertEqual(parse_qs(urlsplit(url).query), {'location[directory]': [self.location['directory']]})
            # Real binary (pinned 2.5.1): the probe location has no opencode.json; the probe agent comes from the
            # managed inline config, and the built-in plugins and the managed task MCP are listed.
            # The real server lists every built-in plugin (about 110). The probe needs its required set and the model's
            # provider plugins present, and only `opencode.` builtin ids; the fake lists exactly those.
            names = set(op.REQUIRED_PLUGINS) | ProbeAdapter._provider_plugins(MODEL)
            plugins = [{'id': name, 'source': {'type': 'builtin'}, 'state': {'status': 'active'}, 'features': {}}
                       for name in sorted(names)]
            # The controller background-shell plugin (issue #314), loaded by its exact path under the install root.
            if self.plugin_drop != op.CONTROLLER_PLUGIN_ID:
                plugins.append({'id': op.CONTROLLER_PLUGIN_ID,
                                'source': {'type': 'local',
                                           'path': op.controller_plugin_path(Path(op.__file__).resolve().parent)},
                                'state': {'status': 'active'}, 'features': {'server': True}})
            # The agent roles plugin (issue #346): oh-my-opencode-slim, loaded by its exact installed tree.
            if self.plugin_drop != op.OMO_PLUGIN_ID:
                plugins.append({'id': op.OMO_PLUGIN_ID,
                                'source': {'type': 'local',
                                           'path': op.omo_plugin_path(Path(op.__file__).resolve().parent)},
                                'state': {'status': 'active'}, 'features': {'server': True, 'tui': True}})
            if self.plugin_override is not None:
                plugins.append(self.plugin_override)
            result = {
                # The real location lists only the managed state config document (outside the location and checkouts).
                '/api/config': [*self.config_overlays,
                                {'type': 'document', 'path': str(self.adapter.state_home / 'config' / 'opencode.json'),
                                 'info': {'$schema': 'https://opencode.ai/config.json'}}],
                '/api/plugin': plugins,
                '/api/mcp': self.mcp if self.mcp else [{'name': 'ast_grep', 'status': {'status': 'connected'}}],
                '/api/agent': [{'id': PROBE_AGENT, 'name': PROBE_AGENT, 'system': PROBE_SYSTEM, 'mode': 'primary',
                                'steps': self.steps,
                                'permissions': [{'action': '*', 'resource': '*', 'effect': 'allow'},
                                                {'action': 'read', 'resource': '*.env', 'effect': 'ask'},
                                                {'action': '*', 'resource': '*', 'effect': 'allow'},
                                                *DENY_ALL]}],
                '/api/model': self.probe_models if self.probe_models is not None else [self.model],
                '/api/provider/openai': self.probe_provider,
            }[path]
            response = result if path == '/api/config' else {'location': self.location, 'data': result}
            if path == '/api/config':
                response = result
        elif path == '/api/session/active':
            response = {'data': self.active}
        elif path == '/api/session' and method == 'POST':
            self.assertIsNone(self.session, 'existing session is reused')
            self.session = dict(payload)
            response = {'data': self.session}
        elif path == f'/api/session/{SESSION_ID}':
            if self.session is None:
                return subprocess.CompletedProcess(argv, 1, json.dumps({'_tag': 'SessionNotFoundError',
                                                                         'sessionID': self.error_session}), 'HTTP 404')
            response = {'data': self.session}
        elif path == f'/api/session/{SESSION_ID}/message':
            response = {'data': self.messages, 'cursor': {}}
        elif path == f'/api/session/{SESSION_ID}/inbox':
            response = {'data': self.inbox}
        elif path == f'/api/experimental/session/{SESSION_ID}/log':
            self.assertEqual(parse_qs(urlsplit(url).query), {'follow': ['false']})
            marker = {'type': 'log.synced', 'aggregateID': SESSION_ID}
            if self.events:
                marker['seq'] = self.events[-1]['durable']['seq']
            rows = [*self.events, marker] if self.synced else list(self.events)
            sse = ''.join(f'data: {json.dumps(row)}\n\n' for row in rows)
            return subprocess.CompletedProcess(argv, 0, sse, '')
        elif path == f'/api/session/{SESSION_ID}/model' and method == 'POST':
            self.session['model'] = payload['model']
            return subprocess.CompletedProcess(argv, 0, '', '')
        elif path == f'/api/session/{SESSION_ID}/prompt' and method == 'POST':
            self.prompts.append(payload)
            self.inbox.append({'type': 'user', 'id': payload['id'], 'sessionID': SESSION_ID,
                               'delivery': payload['delivery'], 'payload': {'text': payload['text']}})
            response = {'data': self.inbox[-1]}
        else:
            self.fail(f'unmodelled API request: {method} {url}')
        return subprocess.CompletedProcess(argv, 0, json.dumps(response), '')

    def ensure(self):
        self.adapter.ensure_session(MODEL, SESSION_ID)

    def reconcile(self, turn=TURN_ID):
        return self.adapter.reconcile(MODEL, SESSION_ID, turn)

    def event(self, kind, **payload):
        self.events.append({'type': f'session.{kind}', 'data': {'sessionID': SESSION_ID, **payload},
                            'durable': {'aggregateID': SESSION_ID, 'seq': len(self.events) + 1}})

    def finish(self, outcome='succeeded', error=None):
        self.ensure()
        self.event('inbox.enqueued', inboxID=TURN_ID)
        self.event('execution.started')
        self.event('inbox.delivered', inboxID=TURN_ID)
        self.event(f'execution.{outcome}', **({'error': error} if error else {}))
        self.session['outcome'] = outcome
        self.messages = [{'id': 'msg_idle', 'type': 'idle', 'outcome': outcome},
                         {'id': 'msg_answer', 'type': 'assistant', 'model': self.model, 'finish': 'stop',
                          'time': {'completed': 2}, 'content': [{'type': 'text', 'text': 'OK'}]},
                         {'id': TURN_ID, 'type': 'user', 'text': PROBE_TEXT}]

    def test_create_and_submit_one_neutral_turn_with_native_envelopes(self):
        self.assertEqual(self.reconcile()['state'], 'missing')
        self.ensure()
        self.ensure()
        self.assertEqual(self.session['title'], PROBE_TITLE)
        self.assertEqual(self.session['agent'], PROBE_AGENT)
        self.assertEqual(self.session['metadata'], {PROBE_METADATA_KEY: True})
        self.assertEqual(self.session['permissions'], DENY_ALL)
        self.assertEqual(self.reconcile()['state'], 'absent')
        self.adapter.submit(MODEL, SESSION_ID, TURN_ID)
        self.assertEqual(self.prompts, [{'id': TURN_ID, 'text': 'Reply OK.', 'delivery': 'queue', 'resume': True}])
        self.assertEqual(self.reconcile()['state'], 'active')
        with self.assertRaises(RuntimeError):
            self.adapter.submit(MODEL, SESSION_ID, TURN_ID)
        self.assertEqual(len(self.prompts), 1)

    def test_active_retry_wins_over_stale_succeeded_outcome(self):
        self.finish()
        self.active = {SESSION_ID: {'type': 'running'}}
        self.assertEqual(self.reconcile()['state'], 'active')
        self.assertIsNone(self.reconcile()['response_turn_id'])

    def test_empty_active_list_does_not_override_an_unreleased_claim(self):
        self.finish()
        self.event('execution.started')
        self.assertEqual(self.reconcile()['state'], 'active')
        self.event('execution.interrupted', reason='shutdown')
        self.assertEqual(self.reconcile()['state'], 'active')

    def test_missing_current_user_message_is_uncertain_not_recreated(self):
        self.finish()
        self.messages.pop()
        self.assertEqual(self.reconcile()['state'], 'uncertain')

    def test_newest_turn_quota_error_is_terminal_quota(self):
        self.finish('failed', {'type': 'provider.rate-limit', 'status': 429})
        got = self.reconcile()
        self.assertEqual((got['state'], got['outcome']), ('terminal', 'quota'))

    def test_failed_execution_with_other_typed_error_is_other_with_typed_diagnostic(self):
        self.finish('failed', {'type': 'provider.auth', 'message': 'key sk-secret-123 rejected'})
        got = self.reconcile()
        self.assertEqual((got['state'], got['outcome']), ('terminal', 'other'))
        self.assertEqual(self.adapter.diagnostic, 'probe failed: provider.auth')
        self.assertNotIn('sk-secret', self.adapter.diagnostic)

    def test_failed_execution_with_unrecognized_type_is_other_with_generic_diagnostic(self):
        self.finish('failed', {'type': 'bad type with spaces and secret-text'})
        got = self.reconcile()
        self.assertEqual((got['state'], got['outcome']), ('terminal', 'other'))
        self.assertEqual(self.adapter.diagnostic, 'probe failed: unrecognized error')
        self.assertNotIn('secret', self.adapter.diagnostic)

    def test_failed_execution_with_overlong_type_is_other_with_generic_diagnostic(self):
        self.finish('failed', {'type': 'x' * 65})
        self.assertEqual(self.reconcile()['outcome'], 'other')
        self.assertEqual(self.adapter.diagnostic, 'probe failed: unrecognized error')

    def test_failed_execution_with_missing_type_is_other_not_uncertain(self):
        self.finish('failed', {'status': 500})
        got = self.reconcile()
        self.assertEqual((got['state'], got['outcome']), ('terminal', 'other'))
        self.assertEqual(self.adapter.diagnostic, 'probe failed: unrecognized error')

    def test_failed_execution_with_non_string_type_is_other_not_uncertain(self):
        self.finish('failed', {'type': 404})
        got = self.reconcile()
        self.assertEqual((got['state'], got['outcome']), ('terminal', 'other'))
        self.assertEqual(self.adapter.diagnostic, 'probe failed: unrecognized error')

    def test_rate_limit_is_quota_and_reports_its_typed_reason(self):
        self.finish('failed', {'type': 'provider.rate-limit', 'status': 429})
        self.assertEqual(self.reconcile()['outcome'], 'quota')
        self.assertEqual(self.adapter.diagnostic, 'probe failed: provider.rate-limit')

    def test_success_clears_the_diagnostic(self):
        self.finish('failed', {'type': 'provider.auth'})
        self.reconcile()
        self.assertEqual(self.adapter.diagnostic, 'probe failed: provider.auth')
        # A later reconcile of a successful turn clears the earlier failure reason: the success path never
        # leaves a stale diagnostic behind. The failed log is replaced by a clean successful turn.
        self.events, self.messages, self.inbox, self.prompts = [], [], [], []
        self.finish()
        self.assertEqual(self.reconcile()['state'], 'terminal')
        self.assertIsNone(self.adapter.diagnostic)

    def test_old_quota_message_does_not_classify_current_failure(self):
        self.finish('failed', {'type': 'transport', 'status': 503})
        self.messages.append({'type': 'idle', 'id': 'msg_old', 'outcome': 'failed',
                              'error': {'type': 'provider.rate-limit'}})
        self.assertEqual(self.reconcile()['outcome'], 'other')

    def test_success_requires_current_model_and_fresh_text(self):
        self.finish()
        got = self.reconcile()
        self.assertEqual(got, {'state': 'terminal', 'outcome': 'succeeded', 'response_model': MODEL[1],
                               'response_provider': MODEL[0], 'response_variant': MODEL[2],
                               'response_turn_id': TURN_ID})
        self.messages[1]['content'] = []
        self.assertEqual(self.reconcile()['state'], 'uncertain')

    def test_unrelated_model_or_missing_completion_never_succeeds(self):
        self.finish()
        self.messages[1]['model'] = {'providerID': 'other', 'id': MODEL[1]}
        self.assertEqual(self.reconcile()['state'], 'uncertain')
        self.messages[1]['model'] = self.model
        self.messages[1].pop('time')
        self.assertEqual(self.reconcile()['state'], 'uncertain')

    def test_stale_success_does_not_settle_a_later_turn(self):
        self.finish()
        self.event('inbox.enqueued', inboxID='msg_later')
        self.assertEqual(self.reconcile()['state'], 'uncertain')
        self.assertEqual(self.reconcile('msg_later')['state'], 'uncertain')
        self.event('execution.started')
        self.event('inbox.delivered', inboxID='msg_later')
        self.event('execution.succeeded')
        self.assertEqual(self.reconcile()['state'], 'uncertain')
        self.assertEqual(self.reconcile('msg_later')['state'], 'uncertain')

    def test_missing_requires_exact_native_not_found_identity(self):
        self.error_session = 'ses_other'
        with self.assertRaises(RuntimeError):
            self.reconcile()

    def test_session_outside_private_location_is_rejected(self):
        self.ensure()
        self.session['location'] = {'directory': str(self.root)}
        with self.assertRaises(RuntimeError):
            self.reconcile()

    def test_symlink_probe_location_is_rejected(self):
        self.adapter.location.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(RuntimeError):
            self.reconcile()

    def test_config_preflight_writes_no_location_file_and_rejects_checkout_sources(self):
        # The pinned binary does not load a location opencode.json; the probe agent is in the managed inline config.
        self.ensure()
        self.assertFalse((self.adapter.location / 'opencode.json').exists())
        self.assertEqual(op.PROBE_AGENT_CONFIG[PROBE_AGENT]['permissions'], DENY_ALL)
        self.config_overlays = [{'type': 'document', 'path': str(self.root / 'opencode.json'), 'info': {}}]
        with self.assertRaises(RuntimeError):
            self.ensure()

    def test_live_probe_agent_must_match_the_configured_step_limit(self):
        # Issue #304: a live agent with one step gets the prefill; validation reads the managed config's limit.
        self.assertGreater(op.PROBE_AGENT_CONFIG[PROBE_AGENT]['steps'], 1)
        self.ensure()
        for steps in (1, None):
            with self.subTest(steps=steps):
                self.steps = steps
                with self.assertRaisesRegex(RuntimeError, 'does not match expected system and permissions'):
                    self.ensure()

    def test_controller_plugin_lookalikes_and_a_missing_plugin_are_refused(self):
        exact = {'id': op.CONTROLLER_PLUGIN_ID,
                 'source': {'type': 'local', 'path': op.controller_plugin_path(Path(op.__file__).resolve().parent)},
                 'state': {'status': 'active'}, 'features': {'server': True}}
        lookalikes = {
            'same id at another path': {**exact, 'source': {'type': 'local', 'path': '/tmp/elsewhere/background-shell'}},
            'same id from a package': {**exact, 'source': {'type': 'package'}},
            'same id not active': {**exact, 'state': {'status': 'error'}},
            'similar id at the exact path': {**exact, 'id': 'autocontroller.background-shell.copy'},
        }
        for name, row in lookalikes.items():
            with self.subTest(name):
                # The exact plugin is dropped, so the lookalike is the only controller-id row, and it must be refused.
                self.plugin_drop = op.CONTROLLER_PLUGIN_ID
                self.plugin_override = row
                with self.assertRaises(RuntimeError):
                    self.ensure()
        # Missing entirely: with no controller row at all, the probe refuses (fail closed).
        self.plugin_override = None
        self.plugin_drop = op.CONTROLLER_PLUGIN_ID
        with self.assertRaisesRegex(RuntimeError, 'background-shell plugin is missing'):
            self.ensure()
        self.plugin_drop = None

    def test_omo_plugin_lookalikes_and_a_missing_plugin_are_refused(self):
        # The agent roles plugin (issue #346) is admitted only by its exact id, exact installed tree and active state.
        exact = {'id': op.OMO_PLUGIN_ID,
                 'source': {'type': 'local', 'path': op.omo_plugin_path(Path(op.__file__).resolve().parent)},
                 'state': {'status': 'active'}, 'features': {'server': True, 'tui': True}}
        lookalikes = {
            'same id at another path': {**exact, 'source': {'type': 'local', 'path': '/tmp/elsewhere/omo'}},
            'same id from a package': {**exact, 'source': {'type': 'package'}},
            'same id not active': {**exact, 'state': {'status': 'error'}},
            'same id at a tampered version path': {**exact, 'source': {'type': 'local', 'path': exact['source']['path'] + '-old'}},
        }
        for name, row in lookalikes.items():
            with self.subTest(name):
                self.plugin_drop = op.OMO_PLUGIN_ID
                self.plugin_override = row
                with self.assertRaisesRegex(RuntimeError, 'Agent roles plugin'):
                    self.ensure()
        # Missing entirely: fail closed before any session is created.
        self.plugin_override = None
        self.plugin_drop = op.OMO_PLUGIN_ID
        with self.assertRaisesRegex(RuntimeError, 'Agent roles plugin'):
            self.ensure()
        self.plugin_drop = None

    def test_runtime_plugin_inventory_rejects_external_plugin_and_mcp(self):
        self.plugin_override = {'id': 'external', 'source': {'type': 'package'}, 'state': {'status': 'active'}}
        with self.assertRaises(RuntimeError):
            self.ensure()
        self.plugin_override = None
        # The managed ast_grep server must still be present: an operator's servers alone do not satisfy the probe.
        self.mcp = [{'name': 'exa', 'status': {'status': 'connected'}}]
        with self.assertRaisesRegex(RuntimeError, 'lacks the managed ast_grep server'):
            self.ensure()

    def test_operator_mcp_servers_beside_the_managed_ast_grep_server_are_allowed(self):
        # Issue #123: Exa and Context7 (and custom servers) may be configured; issue #141: an unreachable Grep.app
        # (failed) beside them does not refuse the probe either.
        self.mcp = [{'name': 'ast_grep', 'status': {'status': 'connected'}},
                    {'name': 'exa', 'status': {'status': 'failed'}},
                    {'name': 'context7', 'status': {'status': 'connected'}},
                    {'name': 'gh_grep', 'status': {'status': 'failed'}}]
        self.ensure()

    def _omo_slim_global(self):
        # Example OMO Slim global overlay: inherited plugin, agents, MCP, policies and permissions.
        return {'type': 'document', 'path': '/home/example/.config/opencode/opencode.json', 'info': {
            'plugins': ['oh-my-opencode-slim'],
            'agents': {'orchestrator': {'model': 'openai/model-y'}, 'builder': {'steps': 20}},
            'mcp': {'context7': {'type': 'remote', 'url': 'https://example.invalid/mcp'}},
            'policies': [{'id': 'example-policy'}],
            'permissions': [{'action': 'read', 'resource': '*', 'effect': 'allow'}],
            'instructions': ['example instructions'],
        }}

    def test_omo_slim_global_overlay_proceeds_when_effective_runtime_is_isolated(self):
        # The probe's own config removes inherited plugins; the effective runtime
        # (not the outer file) decides isolation. Example data only.
        self.config_overlays = [self._omo_slim_global()]
        self.ensure()
        self.assertIsNotNone(self.session)
        self.assertEqual(self.reconcile()['state'], 'absent')

    def test_omo_slim_global_overlay_is_refused_when_effective_runtime_is_not_isolated(self):
        self.config_overlays = [self._omo_slim_global()]
        self.plugin_override = {'id': 'oh-my-opencode-slim', 'source': {'type': 'package'},
                                'state': {'status': 'active'}}
        with self.assertRaises(RuntimeError):
            self.ensure()
        # The refusal names the agent roles plugin on purpose (issue #346 item 7: an actionable message), and it must
        # not echo the plugin's source path or the outer overlay's content.
        self.assertEqual(self.adapter.diagnostic,
                         'Agent roles plugin (oh-my-opencode-slim) is missing, inactive or not the exact install tree')
        self.assertNotIn('package', self.adapter.diagnostic)

    def test_path_less_config_document_is_accepted_and_malformed_one_is_refused(self):
        # OpenCode v2.4.4 Config.Document.path is optional (Console, well-known and
        # OPENCODE_CONFIG_CONTENT documents). Benign path-less content must not block the gate (M1).
        self.config_overlays = [{'type': 'document', 'info': {'model': 'openai/model-y'}}]
        self.ensure()
        self.assertIsNotNone(self.session)
        self.assertEqual(self.reconcile()['state'], 'absent')
        # A path-less document with a malformed overridable value is still refused by the outer check.
        self.session = None
        self.config_overlays = [{'type': 'document', 'info': {'plugins': 'oh-my-opencode-slim'}}]
        with self.assertRaises(RuntimeError):
            self.ensure()
        self.assertEqual(self.adapter.diagnostic, 'Cannot verify OpenCode plugins')
        self.assertIsNone(self.session)

    def test_relative_or_non_string_config_path_is_still_refused(self):
        self.config_overlays = [{'type': 'document', 'path': 'opencode.json', 'info': {}}]
        with self.assertRaises(RuntimeError):
            self.ensure()
        self.assertEqual(self.adapter.diagnostic, 'Cannot verify probe configuration path')
        for bad_path in (7, None):  # a present null is not an absent (path-less) key
            self.config_overlays = [{'type': 'document', 'path': bad_path, 'info': {}}]
            with self.assertRaises(RuntimeError):
                self.ensure()
            self.assertEqual(self.adapter.diagnostic, 'Cannot verify probe configuration path')

    def test_existing_durable_turn_cannot_be_submitted_again(self):
        self.finish()
        with self.assertRaises(RuntimeError):
            self.adapter.submit(MODEL, SESSION_ID, TURN_ID)
        self.assertEqual(self.prompts, [])

    def finish_empty(self, outcome='succeeded', error=None, busy=1, idle=2):
        """A completed probe whose synchronized replay is empty (issue #305); only the session and rows remain."""
        self.ensure()
        self.session.update(outcome=outcome, time={'busy': busy, 'idle': idle})
        idle_row = {'id': 'msg_idle', 'type': 'idle', 'outcome': outcome}
        if error:
            idle_row['error'] = error
        self.messages = [idle_row,
                         {'id': 'msg_answer', 'type': 'assistant', 'model': self.model, 'finish': 'stop',
                          'time': {'completed': 2}, 'content': [{'type': 'text', 'text': 'OK'}]},
                         {'id': TURN_ID, 'type': 'user', 'text': PROBE_TEXT}]

    def test_empty_replay_completed_probe_is_terminal_succeeded(self):
        # Regression (issue #305): an empty synchronized replay used to stay uncertain forever.
        self.finish_empty()
        self.assertEqual(self.reconcile(), {'state': 'terminal', 'outcome': 'succeeded', 'response_model': MODEL[1],
                                            'response_provider': MODEL[0], 'response_variant': MODEL[2],
                                            'response_turn_id': TURN_ID})

    def test_empty_replay_failed_probe_uses_the_idle_row_error_type(self):
        self.finish_empty('failed', {'type': 'provider.rate-limit', 'status': 429})
        got = self.reconcile()
        self.assertEqual((got['state'], got['outcome']), ('terminal', 'quota'))
        self.assertEqual(self.adapter.diagnostic, 'probe failed: provider.rate-limit')

    def test_empty_replay_failed_probe_without_typed_error_is_other(self):
        self.finish_empty('failed', {'message': 'no type'})
        got = self.reconcile()
        self.assertEqual((got['state'], got['outcome']), ('terminal', 'other'))
        self.assertEqual(self.adapter.diagnostic, 'probe failed: unrecognized error')

    def test_empty_replay_interrupted_probe_is_terminal_interrupted(self):
        self.finish_empty('interrupted')
        self.assertEqual(self.reconcile()['outcome'], 'interrupted')

    def test_empty_replay_shutdown_claim_stays_active(self):
        # A shutdown interrupt writes no idle row and keeps the claim: busy is set, idle and outcome are not.
        self.ensure()
        self.session.update(time={'busy': 1})
        self.messages = [{'id': TURN_ID, 'type': 'user', 'text': PROBE_TEXT}]
        self.assertEqual(self.reconcile()['state'], 'active')

    def test_empty_replay_without_any_execution_is_absent_only_when_untouched(self):
        self.ensure()
        self.messages = []
        self.assertEqual(self.reconcile()['state'], 'absent')
        self.messages = [{'id': 'msg_model', 'type': 'model.selected'}]
        self.assertEqual(self.reconcile()['state'], 'absent')

    def test_empty_replay_ambiguous_evidence_is_uncertain(self):
        cases = {
            'turn row without execution': lambda: (
                self.ensure(), self.messages.__setitem__(slice(None), [{'id': TURN_ID, 'type': 'user',
                                                                        'text': PROBE_TEXT}])),
            'idle row without execution': lambda: (
                self.ensure(), self.messages.__setitem__(slice(None), [{'id': 'msg_idle', 'type': 'idle',
                                                                        'outcome': 'succeeded'}])),
            'busy after idle': lambda: self.finish_empty(busy=5, idle=2),
            'idle without busy': lambda: (self.finish_empty(), self.session['time'].pop('busy')),
            'non-positive timestamp': lambda: self.finish_empty(busy=0),
            'unknown outcome': lambda: self.finish_empty('exploded'),
            'other model': lambda: (self.finish_empty(), self.session.update(model={'providerID': 'other',
                                                                                  'id': MODEL[1]})),
            'duplicate idle rows': lambda: (self.finish_empty(),
                                            self.messages.insert(1, {'id': 'msg_old', 'type': 'idle',
                                                                     'outcome': 'succeeded'})),
            'newest idle disagrees with session': lambda: (self.finish_empty(),
                                                           self.messages[0].update(outcome='failed')),
            'wrong probe text': lambda: (self.finish_empty(), self.messages[2].update(text='Something else')),
            'wrong turn id': lambda: (self.finish_empty(), self.messages[2].update(id='msg_other')),
            'no completed assistant answer': lambda: (self.finish_empty(), self.messages[1].pop('time')),
            'empty assistant text': lambda: (self.finish_empty(), self.messages[1].update(content=[])),
            # An interrupted terminal is still a turn claim: identity is checked before the outcome is trusted.
            'interrupted with wrong turn id': lambda: (self.finish_empty('interrupted'),
                                                       self.messages[2].update(id='msg_other')),
            'interrupted with wrong probe text': lambda: (self.finish_empty('interrupted'),
                                                          self.messages[2].update(text='Something else')),
            'interrupted without the user row': lambda: (self.finish_empty('interrupted'), self.messages.pop()),
        }
        for name, arrange in cases.items():
            with self.subTest(case=name):
                self.session = None
                arrange()
                self.assertEqual(self.reconcile()['state'], 'uncertain')
                self.assertIsNone(self.reconcile()['response_turn_id'])

    def test_unsynchronized_empty_log_never_reaches_the_empty_replay_fallback(self):
        # A replay without its log.synced marker is not proof of no events: it must fail closed even when the
        # session and messages look exactly like a completed probe (which would otherwise be a false success).
        self.finish_empty()
        self.synced = False
        with self.assertRaisesRegex(RuntimeError, 'did not synchronize'):
            self.reconcile()

    def test_empty_replay_is_only_a_fallback_for_a_synchronized_empty_log(self):
        # A populated log is still judged by its own events: an extra unmatched event keeps the strict checks.
        self.finish_empty()
        self.event('inbox.enqueued', inboxID='msg_later')
        self.assertEqual(self.reconcile()['state'], 'uncertain')

    def _project_route(self, name, **overrides):
        """A project with its own effective route for the same provider ID (example data only).

        The project is registered as an enabled project root, as production does.
        """
        directory = self.root / name
        directory.mkdir(exist_ok=True)
        self.project_providers[str(directory)] = {**self.probe_provider, **overrides}
        self.adapter.project_roots = [*self.adapter.project_roots, directory.resolve()]
        return str(directory)

    def test_identical_project_route_is_not_refused(self):
        self._project_route('alpha')
        self.adapter.route_scope = None
        self.ensure()
        self.assertIsNotNone(self.session)
        self.assertIsNone(self.adapter.diagnostic)

    def test_project_different_selected_credential_is_refused(self):
        alpha = self._project_route('alpha')
        self.project_integrations[alpha] = {
            'openai': {'id': 'openai', 'connections': [{'type': 'credential', 'id': 'another-credential'}]}}
        self.adapter.route_scope = None
        with self.assertRaises(RuntimeError):
            self.ensure()
        self.assertEqual(self.adapter.diagnostic, 'Provider route differs from a project location')
        self.assertIsNone(self.session)

    def test_selected_env_connection_identity_includes_name_and_type(self):
        alpha = self._project_route('alpha')
        self.probe_integrations = {'openai': {'id': 'openai', 'connections': [
            {'type': 'env', 'name': 'OPENAI_KEY'}, {'type': 'env', 'name': 'OPENAI_FALLBACK'}]}}
        self.project_integrations[alpha] = {'openai': {'id': 'openai', 'connections': [
            {'type': 'env', 'name': 'OPENAI_FALLBACK'}, {'type': 'env', 'name': 'OPENAI_KEY'}]}}
        self.adapter.route_scope = None
        with self.assertRaises(RuntimeError):
            self.ensure()
        self.assertEqual(self.adapter.diagnostic, 'Provider route differs from a project location')
        self.assertIsNone(self.session)

    def test_missing_or_invalid_selected_connection_identity_is_refused(self):
        alpha = self._project_route('alpha')
        for connections in (None, [{}], [{'type': 'credential'}], [{'type': 'unknown'}]):
            with self.subTest(connections=connections):
                self.project_integrations[alpha] = {'openai': {'id': 'openai', 'connections': connections}}
                with self.assertRaises(RuntimeError):
                    self.ensure()
                self.assertEqual(self.adapter.diagnostic, 'Integration connection identity cannot be verified')
                self.assertIsNone(self.session)

    def test_project_base_url_override_with_same_provider_id_is_refused(self):
        # Same provider/model ID, but the project routes it to another endpoint: never clear through it.
        self._project_route('alpha', settings={'baseURL': 'https://example.invalid/v1'})
        self.adapter.route_scope = None
        with self.assertRaises(RuntimeError):
            self.ensure()
        self.assertEqual(self.adapter.diagnostic, 'Provider route differs from a project location')
        self.assertIsNone(self.session, 'no probe session is created on a differing route')

    def test_project_provider_model_id_override_with_same_catalog_id_is_refused(self):
        alpha = self._project_route('alpha')
        self.project_models[alpha] = [{**self.model, 'modelID': 'different-provider-model'}]
        self.adapter.route_scope = None
        with self.assertRaises(RuntimeError):
            self.ensure()
        self.assertEqual(self.adapter.diagnostic, 'Provider route differs from a project location')
        self.assertIsNone(self.session)

    def test_project_model_route_requires_nonempty_model_id(self):
        alpha = self._project_route('alpha')
        self.project_models[alpha] = [{key: value for key, value in self.model.items() if key != 'modelID'}]
        self.adapter.route_scope = None
        with self.assertRaises(RuntimeError):
            self.ensure()
        self.assertEqual(self.adapter.diagnostic, 'Model route identity cannot be verified')
        self.assertIsNone(self.session)

    def test_probe_success_with_non_default_response_variant_is_uncertain(self):
        self.finish()
        self.messages[1]['model'] = {**self.model, 'variant': 'high'}
        result = self.reconcile()
        self.assertEqual(result['state'], 'uncertain')
        self.assertIsNone(result['response_turn_id'])

    def test_explicit_default_probe_response_variant_is_accepted(self):
        self.finish()
        self.messages[1]['model'] = {**self.model, 'variant': 'default'}
        result = self.reconcile()
        self.assertEqual(result['state'], 'terminal')
        self.assertEqual(result['outcome'], 'succeeded')

    def test_probe_model_identity_rejects_non_default_or_malformed_variant(self):
        self.assertFalse(self.adapter._model_matches({**self.model, 'variant': 'high'}, MODEL))
        self.assertFalse(self.adapter._model_matches({**self.model, 'variant': 17}, MODEL))
        self.assertTrue(self.adapter._model_matches({**self.model, 'variant': 'default'}, MODEL))
        self.assertTrue(self.adapter._model_matches(self.model, MODEL))

    def test_paid_agent_model_keeps_exact_variant_and_rejects_malformed_variant(self):
        self.assertEqual(self.adapter._explicit_model({'providerID': 'openai', 'id': 'model-y', 'variant': 'high'}),
                         ('openai', 'model-y', 'high'))
        self.assertIsNone(self.adapter._explicit_model({'providerID': 'openai', 'id': 'model-y', 'variant': 7}))
        self.assertIsNone(self.adapter._explicit_model({'providerID': 'openai', 'id': 'model-y', 'variant': '  '}))
        self.assertEqual(self.adapter._explicit_model({'providerID': 'openai', 'id': 'model-y', 'variant': 'default'}), MODEL)
        self.assertEqual(self.adapter._explicit_model({'providerID': 'openai', 'id': 'model-y'}), MODEL)

    def test_non_default_variant_is_sent_and_cleared_only_by_its_exact_variant(self):
        high = ('openai', 'model-y', 'high')
        self.assertEqual(self.adapter._model_ref(high), {'providerID': 'openai', 'id': 'model-y', 'variant': 'high'})
        self.finish()
        high_ref = {**self.model, 'variant': 'high'}
        self.session['model'] = high_ref
        self.messages[1]['model'] = high_ref
        got = self.adapter.reconcile(high, SESSION_ID, TURN_ID)
        self.assertEqual((got['state'], got['response_variant']), ('terminal', 'high'))
        # The same evidence never clears the default variant of that model.
        self.assertEqual(self.adapter.reconcile(MODEL, SESSION_ID, TURN_ID)['state'], 'uncertain')

    def test_project_variant_override_is_refused_even_when_model_entry_matches(self):
        # Model and provider identical; only the high variant's own baseURL differs (oracle B1).
        alpha = self._project_route('alpha')
        self.project_models[alpha] = [{**self.model, 'variants': [
            {'id': 'high', 'settings': {'baseURL': 'https://example.invalid/v1'}, 'headers': {}, 'body': {}}]}]
        self.model = {**self.model, 'variants': [{'id': 'high', 'settings': {}, 'headers': {}, 'body': {}}]}
        self.adapter.route_scope = None
        with self.assertRaises(RuntimeError):
            self.adapter.ensure_session(('openai', 'model-y', 'high'), SESSION_ID)
        self.assertEqual(self.adapter.diagnostic, 'Provider route differs from a project location')
        self.assertIsNone(self.session)

    def test_missing_variant_is_refused_before_any_session_is_created(self):
        self.model = {**self.model, 'variants': []}
        with self.assertRaises(RuntimeError):
            self.adapter.ensure_session(('openai', 'model-y', 'high'), SESSION_ID)
        self.assertEqual(self.adapter.diagnostic, 'Model route identity cannot be verified')
        self.assertIsNone(self.session)

    def test_duplicate_probe_model_rows_for_one_provider_and_id_are_refused(self):
        # Two rows for the same provider/id: which model entry applies is ambiguous (fail closed).
        self.probe_models = [dict(self.model), dict(self.model)]
        with self.assertRaises(RuntimeError):
            self.adapter.ensure_session(MODEL, SESSION_ID)
        self.assertEqual(self.adapter.diagnostic, 'Model route identity cannot be verified')
        self.assertIsNone(self.session)

    def test_duplicate_variant_entries_are_refused_before_any_session_is_created(self):
        # Two entries with the same id are ambiguous overlays for one variant (fail closed).
        self.model = {**self.model, 'variants': [
            {'id': 'high', 'settings': {}, 'headers': {}, 'body': {}},
            {'id': 'high', 'settings': {'baseURL': 'https://example.invalid/v1'}, 'headers': {}, 'body': {}}]}
        with self.assertRaises(RuntimeError):
            self.adapter.ensure_session(('openai', 'model-y', 'high'), SESSION_ID)
        self.assertEqual(self.adapter.diagnostic, 'Model route identity cannot be verified')
        self.assertIsNone(self.session)

    def test_project_model_level_base_url_override_with_same_provider_id_is_refused(self):
        # Provider route identical; the project's model entry alone routes model-y to another endpoint.
        # Previously accepted: only GET /api/provider was compared (oracle B1).
        alpha = self._project_route('alpha')
        self.project_models[alpha] = [{**self.model, 'package': 'openai',
                                       'settings': {'baseURL': 'https://example.invalid/v1'},
                                       'headers': {}, 'body': {}}]
        self.adapter.route_scope = None
        with self.assertRaises(RuntimeError):
            self.ensure()
        self.assertEqual(self.adapter.diagnostic, 'Provider route differs from a project location')
        self.assertIsNone(self.session)

    def test_identical_project_model_entry_is_not_refused(self):
        alpha = self._project_route('alpha')
        self.project_models[alpha] = [dict(self.model)]
        self.adapter.route_scope = None
        self.ensure()
        self.assertIsNotNone(self.session)

    def test_missing_project_model_entry_is_refused(self):
        alpha = self._project_route('alpha')
        self.project_models[alpha] = []
        self.adapter.route_scope = None
        with self.assertRaises(RuntimeError):
            self.ensure()
        self.assertEqual(self.adapter.diagnostic, 'Model route identity cannot be verified')
        self.assertIsNone(self.session)

    def test_ambiguous_project_model_entry_is_refused(self):
        alpha = self._project_route('alpha')
        self.project_models[alpha] = [dict(self.model), dict(self.model)]
        self.adapter.route_scope = None
        with self.assertRaises(RuntimeError):
            self.ensure()
        self.assertEqual(self.adapter.diagnostic, 'Model route identity cannot be verified')
        self.assertIsNone(self.session)

    def test_unreadable_project_route_is_refused(self):
        alpha = self._project_route('alpha')
        real = self.cli

        def unreadable(argv, **kwargs):
            url = argv[3]
            if '/api/provider/openai' in url and parse_qs(urlsplit(url).query).get(
                    'location[directory]') == [alpha]:
                return subprocess.CompletedProcess(argv, 1, '', 'HTTP 503')
            return real(argv, **kwargs)
        with patch('opencode_probe.subprocess.run', side_effect=unreadable):
            self.adapter.route_scope = None
            with self.assertRaises(RuntimeError):
                self.ensure()
        self.assertEqual(self.adapter.diagnostic, 'OpenCode probe API request failed')
        self.assertIsNone(self.session)

    def test_unrelated_project_override_does_not_block_evidence_from_another_project(self):
        # Evidence came only from project:beta; project:alpha overrides the same provider ID.
        beta = self._project_route('beta')
        self._project_route('alpha', settings={'baseURL': 'https://example.invalid/v1'})
        self.adapter.project_sources = {'project:beta': Path(beta)}
        self.adapter.route_scope = lambda model: ['project:beta']
        self.ensure()
        self.assertIsNotNone(self.session)
        self.assertIsNone(self.adapter.diagnostic)

    def test_evidence_project_override_is_refused_even_when_other_projects_match(self):
        beta = self._project_route('beta', settings={'baseURL': 'https://example.invalid/v1'})
        self._project_route('alpha')
        self.adapter.project_sources = {'project:beta': Path(beta)}
        self.adapter.route_scope = lambda model: ['project:beta']
        with self.assertRaises(RuntimeError):
            self.ensure()
        self.assertEqual(self.adapter.diagnostic, 'Provider route differs from a project location')
        self.assertIsNone(self.session)

    def test_evidence_from_a_project_no_longer_enabled_is_refused_until_reenabled(self):
        # The slot's project has no root (removed or disabled): the probe refuses, and re-enabling it restores the root.
        self.adapter.route_scope = lambda model: ['project:gone']
        self.adapter.project_sources = {}
        with self.assertRaises(RuntimeError):
            self.ensure()
        self.assertEqual(self.adapter.diagnostic, 'Provider route scope is unavailable')
        self.assertIsNone(self.session)
        beta = self._project_route('gone')
        self.adapter.project_sources = {'project:gone': Path(beta)}
        self.ensure()
        self.assertIsNotNone(self.session)

    def test_mixed_unknown_and_known_scope_refuses_missing_disabled_project(self):
        beta = self._project_route('beta')
        self.adapter.project_sources = {'project:beta': Path(beta)}
        self.adapter.route_scope = lambda model: ['project:alpha', UNKNOWN_PENDING_SOURCE]
        with self.assertRaises(RuntimeError):
            self.ensure()
        self.assertEqual(self.adapter.diagnostic, 'Provider route scope is unavailable')
        self.assertIsNone(self.session)

    def test_mixed_unknown_and_known_scope_probes_known_and_enabled_roots(self):
        alpha = self._project_route('alpha')
        beta = self._project_route('beta')
        self.adapter.project_sources = {'project:alpha': Path(alpha)}
        self.adapter.project_roots.append(Path(beta))
        self.adapter.route_scope = lambda model: ['project:alpha', UNKNOWN_PENDING_SOURCE]
        self.ensure()
        self.assertIsNotNone(self.session)
        self.assertIsNone(self.adapter.diagnostic)

    def test_release_only_evidence_needs_no_project_comparison(self):
        # Release-decision evidence has no project scope; the standalone route is not compared.
        self._project_route('alpha', settings={'baseURL': 'https://example.invalid/v1'})
        self.adapter.route_scope = lambda model: []
        self.ensure()
        self.assertIsNotNone(self.session)


if __name__ == '__main__':
    unittest.main()
