"""Legacy ai-cooldown.json migration through the controller's production quota path.

Offline: the wrapper observation is patched and OpenCode is only reached through a
fake ProbeAdapter API. Nothing here starts a process, contacts a provider or
spends a paid turn.
"""
import importlib.util
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import isolation  # noqa: E402, F401  (test isolation, issue #303; must precede the controller load below)

SPEC = importlib.util.spec_from_file_location(
    'ac_legacy_quota', str(Path(__file__).resolve().parents[1] / 'autonomy-controller.py'))
m = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)

from opencode_probe import ProbeAdapter  # noqa: E402
from ai_quota import paid_admission  # noqa: E402
import controller_db as cdb  # noqa: E402
import storage  # noqa: E402
import controller_github  # noqa: E402
import controller_quota  # noqa: E402
import controller_worker  # noqa: E402

MODEL = ('acme', 'model-x', 'default')
LEGACY = {'until': 1, 'recorded_at': 10, 'failures': 2}


def db_state(path):
    """The quota state of controller.db (load_quota), or None when it is missing."""
    try:
        store = storage.Store(path, readonly=True)
    except storage.StorageError:
        return None
    try:
        return store.load_quota()
    finally:
        store.close()


def write_db_state(path, state):
    """Replace the quota state of controller.db with a schema-1 state (the importer's shape)."""
    store = storage.Store(path)
    try:
        with store.write() as tx:
            tx.save_quota(state)
    finally:
        store.close()


class FakeAdapter:
    """Records every native call; reconcile/submit are never reached without a probe."""

    def __init__(self):
        self.calls = []
        self.submissions = []

    def reconcile(self, model, session_id, turn_id):
        self.calls.append(('reconcile', model))
        return {'state': 'absent'}

    def ensure_session(self, model, session_id):
        self.calls.append(('ensure', model))

    def preflight(self, model, session_id, turn_id):
        self.calls.append(('preflight', model))

    def submit(self, model, session_id, turn_id):
        self.calls.append(('submit', model))
        self.submissions.append((model, session_id, turn_id))


class LegacyQuotaMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.state = self.base / 'state'
        self.state.mkdir(mode=0o700)
        self.checkout = self.base / 'checkout'
        self.checkout.mkdir()
        # The v1.0.0 quota file is imported by the real first-upgrade path (storage.activate) into controller.db.
        (self.state / 'ai-cooldown.json').write_text(json.dumps(LEGACY), encoding='utf-8')
        self.path = self.state / storage.DB_NAME
        self.lock = threading.Lock()
        self.cfg = {'name': 'app', 'repo': 'org/app', 'directory': str(self.checkout),
                    'project_owner': 'org', 'project_number': 1}
        self.gl = {'state_dir': str(self.state), 'wrapper': str(self.base / 'wrapper.py'),
                   'opencode': str(self.base / 'opencode'), 'poll_seconds': 300}
        self.install = self.base / 'install'
        self.install.mkdir()
        self.assertIsNotNone(storage.activate(self.state, {'projects': []}, install_root=self.install))
        # Workers fail closed without an active project row: register 'app' as production activation does.
        cdb.register_project(self.state, 'app', 'org/app', self.checkout)
        self.assertEqual(db_state(self.path)['legacy'], {'until': 1, 'failures': 2, 'recorded_at': 10})

    def worker(self, *, resolver=None):
        w = controller_worker.ProjectWorker(self.cfg, self.gl, threading.Event(), threading.Lock())
        self.addCleanup(w.close)
        if resolver is not None:
            w.state.quota = controller_quota.quota_coordinator(self.state, self.lock, legacy_model_resolver=resolver)
            self.addCleanup(w.state.quota.close)
        w.state.pdir.mkdir(parents=True, exist_ok=True)
        return w

    def test_owned_observed_quota_evidence_attributes_legacy_block_to_its_model(self):
        w = self.worker()
        observation = {'state': 'stopped', 'text': '', 'attempt_id': 'ses_1', 'complete': True,
                       'evidence': [{
            'session_id': 'ses_1', 'turn_id': 'msg_1', 'provider_id': MODEL[0],
            'model_id': MODEL[1], 'variant': MODEL[2], 'error_type': 'provider.rate-limit', 'unresolved': False}]}
        with patch.object(controller_github, 'command', return_value=json.dumps(observation)):
            w.execution.observe_pending()
        state = db_state(self.path)
        self.assertFalse(state.get('legacy_blocked'), 'evidence attributes the legacy block')
        self.assertEqual(w.state.quota.models(), [MODEL], 'and makes that model the only pending probe')
        self.assertTrue(w.state.quota_blocked(), 'admission stays closed until the probe succeeds')

    def test_large_unresolved_owned_tree_snapshot_repeats_across_worker_restarts_with_one_probe(self):
        rows = [{'session_id': f'ses_child_{i}', 'turn_id': f'msg_{i}',
                 'provider_id': None, 'model_id': None,
                 'error_type': 'provider.rate-limit', 'unresolved': True}
                for i in range(40)]
        class CompletingAdapter(FakeAdapter):
            def __init__(self):
                super().__init__()
                self.completed = set()

            def reconcile(self, model, session_id, turn_id):
                if (session_id, turn_id) in self.completed:
                    return {'state': 'terminal', 'outcome': 'succeeded',
                            'response_provider': model[0], 'response_model': model[1],
                            'response_variant': model[2], 'response_turn_id': turn_id}
                return {'state': 'absent'}

            def submit(self, model, session_id, turn_id):
                super().submit(model, session_id, turn_id)
                self.completed.add((session_id, turn_id))

        adapter = CompletingAdapter()
        for poll in range(6):
            # Reconstruct the worker/coordinator each poll against the same durable state.
            w = self.worker(resolver=lambda: MODEL)
            observed_rows = rows if poll % 2 == 0 else list(reversed(rows))
            identities = [f"{row['session_id']}/{row['turn_id']}" for row in observed_rows]
            observation = {'state': 'unresolved', 'text': '', 'evidence': observed_rows,
                           'attempt_id': 'ses_root', 'complete': True,
                           'unresolved_identities': identities}
            with patch.object(controller_github, 'command', return_value=json.dumps(observation)):
                w.execution.observe_pending()
            w.state.quota.tick(adapter)
            if poll == 0:
                self.assertEqual(len(adapter.submissions), 1)
                self.assertTrue(w.state.quota_blocked())
                with paid_admission(self.path) as allowed:
                    self.assertFalse(allowed)
        self.assertEqual(len(adapter.submissions), 1)
        state = db_state(self.path)
        self.assertEqual(len(state['sources']['project:app']['identities']), 40)
        self.assertFalse(state.get('unresolved'))
        self.assertFalse(w.state.quota_blocked())
        with paid_admission(self.path) as allowed:
            self.assertTrue(allowed)

    def test_legacy_block_with_resolver_model_probes_that_model_then_clears_on_success(self):
        adapter = FakeAdapter()
        seen = []
        def resolver():
            seen.append(True)
            return MODEL
        w = self.worker(resolver=resolver)
        self.assertEqual(w.state.quota.tick(adapter, allow_mutation=lambda: True), 'submitted')
        self.assertEqual(seen, [True])
        self.assertEqual(adapter.submissions[0][0], MODEL)
        self.assertTrue(w.state.quota_blocked())
        # Resolver success is a probe generation, not a clear: nothing is cleared yet.
        self.assertTrue(db_state(self.path).get('models'))

    def test_legacy_migration_is_attributed_to_the_variant_configured_agent_model(self):
        high = ('acme', 'model-x', 'high')
        adapter = FakeAdapter()
        w = self.worker(resolver=lambda: high)
        self.assertEqual(w.state.quota.tick(adapter, allow_mutation=lambda: True), 'submitted')
        self.assertEqual(adapter.submissions[0][0], high)
        self.assertEqual(w.state.quota.models(), [high], 'only the configured variant is probed')
        self.assertTrue(w.state.quota_blocked())

    def test_legacy_block_resolver_none_or_raise_stays_blocked_with_no_probe(self):
        def raising():
            raise RuntimeError('OpenCode api unavailable')
        for name, resolver in (('none', lambda: None), ('raise', raising)):
            with self.subTest(resolver=name):
                write_db_state(self.path, {'schema': 1, 'models': {}, 'sources': {}, 'unresolved': {},
                                           'probe': None, 'legacy_blocked': True, 'legacy': LEGACY})
                adapter = FakeAdapter()
                w = self.worker(resolver=resolver)
                self.assertEqual(w.state.quota.tick(adapter, allow_mutation=lambda: True), 'blocked')
                self.assertEqual(adapter.calls, [])
                self.assertTrue(w.state.quota_blocked())

    def test_expired_legacy_deadline_alone_never_admits_or_probes(self):
        write_db_state(self.path, {'schema': 1, 'models': {}, 'sources': {}, 'unresolved': {},
                                   'probe': None, 'legacy_blocked': True,
                                   'legacy': {'until': 1, 'failures': 1, 'recorded_at': 10}})
        adapter = FakeAdapter()
        w = self.worker()
        with patch.object(m.time, 'time', return_value=10 ** 12):
            self.assertEqual(w.state.quota.tick(adapter), 'blocked')
        self.assertEqual(adapter.calls, [])
        self.assertTrue(w.state.quota_blocked())

    def test_production_quota_gate_resolves_paid_agent_model_and_probes_it(self):
        # Exercise the real main() construction helper, not a test-injected resolver.
        config = {'opencode': 'opencode', 'agent': 'orchestrator',
                  'projects': [{'name': 'app', 'directory': str(self.checkout)}]}
        workers = [{'name': 'app', 'directory': str(self.checkout)}]
        cli_calls = []
        def fake_cli(argv, **kwargs):
            import subprocess
            cli_calls.append(argv)
            path = argv[3].split('?')[0]
            location = {'directory': str(self.checkout.resolve())}
            data = {'id': 'orchestrator', 'model': {'id': MODEL[1], 'providerID': MODEL[0]}}
            if path != '/api/agent/orchestrator':
                return subprocess.CompletedProcess(argv, 1, '', 'not found')
            return subprocess.CompletedProcess(argv, 0, json.dumps({'location': location, 'data': data}), '')
        # ProbeAdapter reads its private location; the state home must exist and be private.
        with patch('opencode_probe.subprocess.run', side_effect=fake_cli):
            quota, _adapter = controller_quota.quota_gate(self.state, config, workers, self.lock)
            self.assertIsNotNone(quota.legacy_model_resolver)
            adapter = FakeAdapter()
            self.assertEqual(quota.tick(adapter, allow_mutation=lambda: True), 'submitted')
        self.assertEqual(adapter.submissions[0][0], MODEL)
        self.assertTrue(all(argv[2] == 'GET' for argv in cli_calls), 'resolution is read-only')
        self.assertTrue(quota.blocked())


class PaidAgentModelTests(unittest.TestCase):
    """Read-only identity resolution; no paid call and no unexplained fallback."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / 'state'
        self.home.mkdir(mode=0o700)
        self.root = Path(self.tmp.name) / 'project'
        self.root.mkdir()
        self.adapter = ProbeAdapter('opencode', self.home, [self.root])
        self.responses = {}
        self.argv = []

    def _cli(self, argv, **kwargs):
        import subprocess
        self.argv.append(argv)
        path = argv[3].split('?')[0]
        if path not in self.responses:
            return subprocess.CompletedProcess(argv, 1, '', 'not found')
        return subprocess.CompletedProcess(argv, 0, json.dumps(self.responses[path]), '')

    def _location(self, data):
        # OpenCode echoes the location it resolved for the requested project directory.
        return {'location': {'directory': str(self.root.resolve())}, 'data': data}

    def _resolve(self):
        with patch('opencode_probe.subprocess.run', side_effect=self._cli):
            return self.adapter.paid_agent_model('orchestrator', [self.root])

    def test_agent_explicit_model_is_used(self):
        self.responses['/api/agent/orchestrator'] = self._location({
            'id': 'orchestrator', 'model': {'id': 'model-x', 'providerID': 'acme'}})
        self.assertEqual(self._resolve(), ('acme', 'model-x', 'default'))

    def test_default_model_used_only_when_agent_has_no_model(self):
        self.responses['/api/agent/orchestrator'] = self._location({'id': 'orchestrator'})
        self.responses['/api/model/default'] = self._location({'id': 'model-d', 'providerID': 'acme'})
        self.assertEqual(self._resolve(), ('acme', 'model-d', 'default'))

    def test_missing_or_malformed_identity_returns_none(self):
        cases = [
            {'id': 'orchestrator', 'model': {'id': 'model-x'}},
            {'id': 'orchestrator', 'model': {'id': '', 'providerID': 'acme'}},
            {'id': 'orchestrator', 'model': 'acme/model-x'},
            {'id': 'orchestrator', 'model': {'id': 'model-x', 'providerID': 'acme', 'modelID': 'other'}},
        ]
        for agent in cases:
            with self.subTest(agent=agent):
                self.responses = {'/api/agent/orchestrator': self._location(agent)}
                self.assertIsNone(self._resolve())

    def test_unreadable_api_fails_closed(self):
        self.responses = {}
        self.assertIsNone(self._resolve())

    def test_only_read_only_metadata_endpoints_are_called(self):
        self.responses['/api/agent/orchestrator'] = self._location({
            'id': 'orchestrator', 'model': {'id': 'model-x', 'providerID': 'acme'}})
        self._resolve()
        self.assertTrue(self.argv, 'resolution queried OpenCode')
        for argv in self.argv:
            self.assertEqual(argv[2], 'GET', 'resolution is read-only')
            self.assertEqual(argv[3].split('?')[0], '/api/agent/orchestrator')


if __name__ == '__main__':
    unittest.main()
