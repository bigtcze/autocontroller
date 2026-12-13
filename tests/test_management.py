"""Offline unit tests for management.py: proxy resolution, admin auth, setup token, throttle, web config, venv.

Temporary directories only; no network. The web venv check needs runtime/web-<sha12>/ in the checkout (see
tests/test_web_service.py for the fix command); these tests use a missing venv on purpose and do not skip.
"""
import ipaddress
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import management as mgmt

ROOT = Path(__file__).resolve().parents[1]
TRUSTED = [ipaddress.ip_network('10.0.0.0/8')]
PASSWORD = 'correct horse battery'


class ProxyResolutionTests(unittest.TestCase):
    def test_untrusted_peer_ignores_all_forwarded_headers(self):
        headers = {'host': 'internal.example.invalid:8790', 'x-forwarded-for': '198.51.100.9',
                   'x-forwarded-proto': 'https', 'x-forwarded-host': 'evil.example.invalid'}
        self.assertEqual(mgmt.resolve_request('192.0.2.10', headers, TRUSTED),
                         ('192.0.2.10', 'http', 'internal.example.invalid:8790'))

    def test_trusted_peer_uses_rightmost_untrusted_hop_and_forwarded_scheme_and_host(self):
        headers = {'host': 'internal.example.invalid:8790', 'x-forwarded-for': '203.0.113.7, 10.0.0.9',
                   'x-forwarded-proto': 'HTTPS', 'x-forwarded-host': 'panel.example.invalid'}
        self.assertEqual(mgmt.resolve_request('10.0.0.5', headers, TRUSTED),
                         ('203.0.113.7', 'https', 'panel.example.invalid'))

    def test_forged_leftmost_entry_is_not_taken_when_a_trusted_hop_is_appended(self):
        # The client prepends a fake address; only the entry added by the trusted proxy counts.
        headers = {'host': 'h', 'x-forwarded-for': '1.2.3.4, 198.51.100.9'}
        self.assertEqual(mgmt.resolve_request('10.0.0.5', headers, TRUSTED)[0], '198.51.100.9')

    def test_malformed_forwarded_values_from_a_trusted_peer_are_refused(self):
        for headers in ({'host': 'h', 'x-forwarded-proto': 'javascript'},
                        {'host': 'h', 'x-forwarded-for': 'not-an-ip'},
                        {'host': 'h', 'x-forwarded-host': 'a b'}):
            with self.subTest(headers=headers), self.assertRaises(mgmt.ProxyHeaderError):
                mgmt.resolve_request('10.0.0.5', headers, TRUSTED)


class PasswordHashTests(unittest.TestCase):
    def test_scrypt_record_verifies_only_the_right_password(self):
        record = mgmt.hash_password(PASSWORD)
        self.assertEqual(record['alg'], 'scrypt')
        self.assertTrue(mgmt.check_password(PASSWORD, record))
        self.assertFalse(mgmt.check_password(PASSWORD + 'x', record))

    def test_malformed_record_is_corrupt_not_a_wrong_password(self):
        with self.assertRaises(mgmt.AuthError):
            mgmt.check_password(PASSWORD, {'alg': 'md5', 'salt': 'zz', 'hash': 'zz', 'n': 1, 'r': 1, 'p': 1})

    def test_password_length_bounds(self):
        with self.assertRaises(mgmt.ManagementError):
            mgmt.validate_password('x' * (mgmt.PASSWORD_MIN - 1))
        with self.assertRaises(mgmt.ManagementError):
            mgmt.validate_password('x' * (mgmt.PASSWORD_MAX + 1))


class SetupAndAuthStoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='ac-mgmt-'))
        self.state = self.dir / 'state' / 'web'

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_setup_token_is_created_once_with_private_mode_and_is_one_time(self):
        path = mgmt.ensure_setup_token(self.state)
        token = path.read_text(encoding='utf-8').strip()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(mgmt.ensure_setup_token(self.state), path)
        self.assertEqual(path.read_text(encoding='utf-8').strip(), token)

        mgmt.create_admin(self.state, PASSWORD, token)
        self.assertFalse(path.exists())
        self.assertTrue(mgmt.verify_login(self.state, PASSWORD))
        self.assertEqual((self.state / 'auth.json').stat().st_mode & 0o777, 0o600)

    def test_wrong_token_is_refused_and_creates_nothing(self):
        mgmt.ensure_setup_token(self.state)
        with self.assertRaises(mgmt.SetupTokenError):
            mgmt.create_admin(self.state, PASSWORD, 'wrong-token')
        self.assertFalse((self.state / 'auth.json').exists())

    def test_setup_is_refused_once_an_admin_exists_and_no_token_is_regenerated(self):
        token = mgmt.ensure_setup_token(self.state).read_text(encoding='utf-8').strip()
        mgmt.create_admin(self.state, PASSWORD, token)
        self.assertIsNone(mgmt.ensure_setup_token(self.state))
        with self.assertRaises(mgmt.SetupError) as refused:
            mgmt.create_admin(self.state, PASSWORD, token)
        self.assertNotIsInstance(refused.exception, mgmt.SetupTokenError)

    def test_corrupt_auth_fails_closed_and_does_not_regenerate_a_setup_token(self):
        self.state.mkdir(parents=True)
        (self.state / 'auth.json').write_text('{not json', encoding='utf-8')
        with self.assertRaises(mgmt.AuthError):
            mgmt.read_auth(self.state)
        with self.assertRaises(mgmt.AuthError):
            mgmt.ensure_setup_token(self.state)
        self.assertFalse((self.state / 'setup-token').exists())

    def test_password_change_requires_the_current_password(self):
        token = mgmt.ensure_setup_token(self.state).read_text(encoding='utf-8').strip()
        mgmt.create_admin(self.state, PASSWORD, token)
        self.assertFalse(mgmt.change_password(self.state, 'wrong password here', 'another long password'))
        self.assertTrue(mgmt.change_password(self.state, PASSWORD, 'another long password'))
        self.assertTrue(mgmt.verify_login(self.state, 'another long password'))


class LoginThrottleTests(unittest.TestCase):
    def test_five_failures_lock_the_key_with_retry_after_until_it_expires(self):
        now = [1000.0]
        throttle = mgmt.LoginThrottle(clock=lambda: now[0])
        for _ in range(mgmt.LOGIN_FAILURES):
            self.assertEqual(throttle.retry_after('198.51.100.9'), 0)
            throttle.failure('198.51.100.9')
        self.assertEqual(throttle.retry_after('198.51.100.9'), mgmt.LOGIN_LOCK_BASE_SECONDS)
        self.assertEqual(throttle.retry_after('203.0.113.1'), 0)
        now[0] += mgmt.LOGIN_LOCK_BASE_SECONDS
        self.assertEqual(throttle.retry_after('198.51.100.9'), 0)

    def test_lock_delay_doubles_and_is_capped(self):
        now = [0.0]
        throttle = mgmt.LoginThrottle(clock=lambda: now[0])
        for _ in range(20):
            throttle.failure('k')
        self.assertEqual(throttle.retry_after('k'), mgmt.LOGIN_LOCK_CAP_SECONDS)

    def test_success_resets_the_key(self):
        throttle = mgmt.LoginThrottle(clock=lambda: 0.0)
        for _ in range(mgmt.LOGIN_FAILURES):
            throttle.failure('k')
        throttle.success('k')
        self.assertEqual(throttle.retry_after('k'), 0)


class SessionStoreTests(unittest.TestCase):
    def test_idle_and_absolute_timeouts_expire_sessions(self):
        now = [0.0]
        store = mgmt.SessionStore(clock=lambda: now[0])
        token, _ = store.create()
        now[0] += mgmt.SESSION_IDLE_SECONDS - 1
        self.assertIsNotNone(store.get(token))
        now[0] += mgmt.SESSION_IDLE_SECONDS + 1
        self.assertIsNone(store.get(token))
        token, _ = store.create()
        now[0] = 0.0 + mgmt.SESSION_ABSOLUTE_SECONDS + 1
        self.assertIsNone(store.get(token))

    def test_revoke_others_keeps_only_the_given_session(self):
        store = mgmt.SessionStore()
        keep, _ = store.create()
        other, _ = store.create()
        store.revoke_others(keep)
        self.assertIsNotNone(store.get(keep))
        self.assertIsNone(store.get(other))


class WebConfigTests(unittest.TestCase):
    def test_absent_section_means_the_documented_defaults(self):
        self.assertEqual(mgmt.validate_web_config(None),
                         {'bind': '0.0.0.0', 'port': 8790, 'trusted_proxies': []})

    def test_valid_sections_pass_and_are_completed_with_defaults(self):
        self.assertEqual(mgmt.validate_web_config({'port': 9000, 'trusted_proxies': ['10.0.0.0/8', '::1']}),
                         {'bind': '0.0.0.0', 'port': 9000, 'trusted_proxies': ['10.0.0.0/8', '::1']})

    def test_invalid_sections_are_refused(self):
        bad = [{'bind': 'example.invalid'}, {'port': 0}, {'port': 65536}, {'port': True}, {'port': '8790'},
               {'trusted_proxies': 'localhost'}, {'trusted_proxies': ['not-a-cidr']}, {'unknown': 1}, [], 'x']
        for web in bad:
            with self.subTest(web=web), self.assertRaises(mgmt.ManagementError):
                mgmt.validate_web_config(web)

    def test_controller_validate_config_uses_the_same_web_rule(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('controller_web_cfg', ROOT / 'autonomy-controller.py')
        controller = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(controller)
        config = json.loads((ROOT / 'config.example.json').read_text(encoding='utf-8'))
        config['projects'] = [{'name': 'example-project', 'repo': 'example-owner/example-project',
                               'directory': '/home/example/repositories/example-project',
                               'project_owner': 'example-owner', 'project_number': 1}]
        controller.validate_config(config)
        config['web'] = {'port': 70000}
        with self.assertRaisesRegex(controller.ControllerError, 'web.port'):
            controller.validate_config(config)
        config['web'] = {'port': 8790}
        config['projects'] = []
        with self.assertRaisesRegex(controller.ControllerError, 'No enabled projects'):
            controller.validate_config(config)
        controller.validate_config(config, require_projects=False)


class WebVenvTests(unittest.TestCase):
    def test_missing_venv_fails_with_the_fix_command_and_nothing_is_created(self):
        install_root = Path(tempfile.mkdtemp(prefix='ac-mgmt-root-'))
        try:
            with self.assertRaises(mgmt.ManagementError) as refused:
                mgmt.verify_web_venv(mgmt.web_venv_dir(install_root), install_root)
            message = str(refused.exception)
            self.assertIn('web venv is missing', message)
            self.assertIn('web-env install --target', message)
            self.assertFalse((install_root / 'runtime').exists())
        finally:
            shutil.rmtree(install_root, ignore_errors=True)

    def test_venv_name_is_keyed_by_the_requirements_digest(self):
        import hashlib
        digest = hashlib.sha256((ROOT / 'web-requirements.txt').read_bytes()).hexdigest()[:12]
        self.assertEqual(mgmt.web_venv_dir(Path('/x')).name, f'web-{digest}')

    def test_requirements_pin_the_web_stack_exactly(self):
        pins = mgmt.requirements_pins()
        for name, version in {'fastapi': '0.168.0', 'uvicorn': '0.56.0', 'starlette': '1.10.0'}.items():
            self.assertEqual(pins.get(name), version)


def _project(name='example-project'):
    return {'name': name, 'repo': 'example-owner/example-project', 'directory': '/home/example/repositories/example',
            'project_owner': 'example-owner', 'project_number': 1, 'enabled': True}


class SettingsTests(unittest.TestCase):
    """The one settings write path: redaction, placeholder restore, identity refusal, unknown fields, CAS, locks."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='ac-settings-'))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.config = {'poll_seconds': 300, 'agent': 'orchestrator', 'x_future_key': {'kept': True},
                       'web': {'bind': '0.0.0.0', 'port': 8790, 'trusted_proxies': []},
                       'opencode': {'provider_api_key': 'real-secret-value', 'region': 'eu'},
                       'projects': [_project()]}
        self.write(self.config)

    def write(self, doc):
        path = self.root / 'config.json'
        path.write_text(json.dumps(doc, sort_keys=True, indent=2) + '\n', encoding='utf-8')
        return mgmt.config_revision(path.read_bytes())

    def read_disk(self):
        return json.loads((self.root / 'config.json').read_text(encoding='utf-8'))

    def test_read_redacts_credentials_and_keeps_other_values(self):
        doc = mgmt.read_settings(self.root)
        self.assertEqual(doc['config']['opencode'], {'provider_api_key': mgmt.REDACTED, 'region': 'eu'})
        self.assertEqual(doc['config']['x_future_key'], {'kept': True})
        self.assertNotIn('real-secret-value', json.dumps(doc))

    def test_put_with_placeholder_keeps_the_stored_credential(self):
        current = mgmt.read_settings(self.root)
        body = json.loads(json.dumps(current['config']))
        body['poll_seconds'] = 120
        mgmt.put_settings(self.root, current['revision'], body)
        disk = self.read_disk()
        self.assertEqual(disk['opencode']['provider_api_key'], 'real-secret-value')
        self.assertEqual(disk['poll_seconds'], 120)

    def test_unknown_fields_are_preserved_on_patch(self):
        current = mgmt.read_settings(self.root)
        mgmt.patch_settings(self.root, current['revision'], {'poll_seconds': 90})
        self.assertEqual(self.read_disk()['x_future_key'], {'kept': True})

    def test_patch_merges_nested_objects_and_per_project_fields(self):
        current = mgmt.read_settings(self.root)
        mgmt.patch_settings(self.root, current['revision'],
                            {'web': {'port': 9000}, 'projects': {'example-project': {'required_check': 'ci'}}})
        disk = self.read_disk()
        self.assertEqual(disk['web'], {'bind': '0.0.0.0', 'port': 9000, 'trusted_proxies': []})
        self.assertEqual(disk['projects'][0]['required_check'], 'ci')

    def test_identity_and_project_add_remove_are_refused_and_nothing_is_written(self):
        current = mgmt.read_settings(self.root)
        before = (self.root / 'config.json').read_bytes()
        bad = [
            {'projects': {'example-project': {'repo': 'other/repo'}}},
            {'projects': {'example-project': {'directory': '/elsewhere'}}},
            {'projects': {'example-project': {'project_number': 2}}},
            {'projects': {'unknown-project': {'required_check': 'ci'}}},
        ]
        for changes in bad:
            with self.subTest(changes=changes), self.assertRaises(mgmt.SettingsError):
                mgmt.patch_settings(self.root, current['revision'], changes)
        self.assertEqual((self.root / 'config.json').read_bytes(), before)

    def test_put_removing_a_project_is_refused(self):
        current = mgmt.read_settings(self.root)
        body = json.loads(json.dumps(current['config']))
        body['projects'] = []
        with self.assertRaises(mgmt.SettingsError):
            mgmt.put_settings(self.root, current['revision'], body)
        self.assertEqual(len(self.read_disk()['projects']), 1)

    def test_invalid_document_writes_nothing(self):
        current = mgmt.read_settings(self.root)
        before = (self.root / 'config.json').read_bytes()
        with self.assertRaises(mgmt.SettingsError):
            mgmt.patch_settings(self.root, current['revision'], {'web': {'port': 70000}})
        with self.assertRaises(mgmt.SettingsError):
            mgmt.patch_settings(self.root, current['revision'], {'update_repository': 'not a repo'})
        self.assertEqual((self.root / 'config.json').read_bytes(), before)

    def test_stale_revision_is_a_conflict_and_nothing_is_written(self):
        current = mgmt.read_settings(self.root)
        self.write({**self.config, 'poll_seconds': 999})
        before = (self.root / 'config.json').read_bytes()
        with self.assertRaises(mgmt.SettingsConflict):
            mgmt.patch_settings(self.root, current['revision'], {'poll_seconds': 90})
        self.assertEqual((self.root / 'config.json').read_bytes(), before)

    def test_held_lifecycle_lock_is_busy_and_nothing_is_written(self):
        import fcntl
        current = mgmt.read_settings(self.root)
        before = (self.root / 'config.json').read_bytes()
        held = open(self.root / 'lifecycle.lock', 'a')
        self.addCleanup(held.close)
        fcntl.flock(held, fcntl.LOCK_EX)
        with self.assertRaises(mgmt.SettingsBusy):
            mgmt.patch_settings(self.root, current['revision'], {'poll_seconds': 90})
        self.assertEqual((self.root / 'config.json').read_bytes(), before)

    def test_held_onboarding_lock_is_busy_and_nothing_is_written(self):
        import fcntl
        current = mgmt.read_settings(self.root)
        before = (self.root / 'config.json').read_bytes()
        held = open(self.root / 'onboarding.lock', 'a')
        self.addCleanup(held.close)
        fcntl.flock(held, fcntl.LOCK_EX)
        with self.assertRaises(mgmt.SettingsBusy):
            mgmt.patch_settings(self.root, current['revision'], {'poll_seconds': 90})
        self.assertEqual((self.root / 'config.json').read_bytes(), before)

    def test_redacted_placeholder_without_a_stored_value_is_refused(self):
        self.write({**self.config, 'opencode': {'provider_api_key': ''}})
        current = mgmt.read_settings(self.root)
        with self.assertRaises(mgmt.SettingsError):
            mgmt.patch_settings(self.root, current['revision'], {'opencode': {'provider_api_key': mgmt.REDACTED}})


class PendingChangesTests(unittest.TestCase):
    """pending.config / pending.roles: true, false or 'unknown'; never guessed from missing evidence."""

    def pending(self, **kw):
        base = dict(current_config_sha256='c' * 64, roles_now='r' * 64, controller_marker=None, runtime_record=None)
        base.update(kw)
        return mgmt.pending_changes(Path('/x'), **base)

    def test_no_running_controller_or_runtime_means_nothing_pending(self):
        self.assertEqual(self.pending(), {'config': False, 'roles': False})

    def test_matching_digests_are_not_pending(self):
        self.assertEqual(self.pending(controller_marker={'config_sha256': 'c' * 64},
                                      runtime_record={'roles_sha256': 'r' * 64}), {'config': False, 'roles': False})

    def test_differing_digests_are_pending(self):
        self.assertEqual(self.pending(controller_marker={'config_sha256': 'x' * 64},
                                      runtime_record={'roles_sha256': 'y' * 64}), {'config': True, 'roles': True})

    def test_missing_evidence_is_unknown_not_guessed(self):
        self.assertEqual(self.pending(controller_marker={}, runtime_record={}),
                         {'config': 'unknown', 'roles': 'unknown'})
        self.assertEqual(self.pending(current_config_sha256=None, roles_now=None),
                         {'config': 'unknown', 'roles': False})
        self.assertEqual(self.pending(runtime_record={'roles_sha256': 'r' * 64}, roles_now=None),
                         {'config': False, 'roles': 'unknown'})


if __name__ == '__main__':
    unittest.main()
