"""Offline unit tests for management.py: proxy resolution, admin auth, setup token, throttle, web config, venv.

Temporary directories only; no network. The web venv check needs runtime/web-<sha12>/ in the checkout (see
tests/test_web_service.py for the fix command); these tests use a missing venv on purpose and do not skip.
"""
import ipaddress
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import managed_runtime as mr
import storage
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


class ScryptConcurrencyTests(unittest.TestCase):
    """X2: concurrent scrypt derivations are bounded, so unauthenticated requests cannot multiply the memory use."""

    def test_concurrent_scrypt_calls_never_exceed_the_bound(self):
        import threading
        in_flight = 0
        peak = 0
        lock = threading.Lock()
        release = threading.Event()
        entered = threading.Semaphore(0)

        def fake_scrypt(password, **kw):
            nonlocal in_flight, peak
            with lock:
                in_flight += 1
                peak = max(peak, in_flight)
            entered.release()
            release.wait(10)  # held until the test has seen every admitted caller
            with lock:
                in_flight -= 1
            return b'\x00' * 32

        workers = 6
        threads = [threading.Thread(target=mgmt._scrypt, args=('pw', b'salt', 2, 1, 1, 32)) for _ in range(workers)]
        with mock.patch.object(mgmt.hashlib, 'scrypt', side_effect=fake_scrypt):
            for t in threads:
                t.start()
            # Exactly SCRYPT_CONCURRENCY callers reach the derivation; the rest wait on the semaphore.
            for _ in range(mgmt.SCRYPT_CONCURRENCY):
                self.assertTrue(entered.acquire(timeout=10), 'a permitted derivation never started')
            self.assertFalse(entered.acquire(timeout=0.3), 'a third derivation started while two were in flight')
            release.set()
            for t in threads:
                t.join(10)
        self.assertFalse(any(t.is_alive() for t in threads), 'waiting callers must still finish')
        self.assertEqual(peak, mgmt.SCRYPT_CONCURRENCY)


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

    def test_empty_stored_token_never_matches_an_empty_submission(self):
        # NB10: an empty setup-token file must refuse, even when the submitted token is empty too.
        path = mgmt.ensure_setup_token(self.state)
        path.write_text('\n', encoding='utf-8')
        for submitted in ('', ' ', '\n'):
            with self.subTest(submitted=repr(submitted)), self.assertRaises(mgmt.SetupTokenError):
                mgmt.create_admin(self.state, PASSWORD, submitted)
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

    def test_global_key_allows_many_more_failures_than_one_client_and_is_not_cleared_by_a_success(self):
        # NB3: one remote attacker's failures lock only that client; the global ceiling is far higher.
        now = [0.0]
        throttle = mgmt.LoginThrottle(clock=lambda: now[0])
        for _ in range(mgmt.LOGIN_FAILURES):
            throttle.failure('198.51.100.9')
        self.assertGreater(throttle.retry_after('198.51.100.9'), 0)
        self.assertEqual(throttle.retry_after(mgmt.GLOBAL_THROTTLE_KEY), 0,
                         'five failures from one client must not trip the global key')
        for _ in range(mgmt.GLOBAL_LOGIN_FAILURES - 1):
            throttle.failure(mgmt.GLOBAL_THROTTLE_KEY)
        self.assertEqual(throttle.retry_after(mgmt.GLOBAL_THROTTLE_KEY), 0, 'below the global ceiling nothing is locked')
        throttle.failure(mgmt.GLOBAL_THROTTLE_KEY)
        self.assertGreater(throttle.retry_after(mgmt.GLOBAL_THROTTLE_KEY), 0, 'the global ceiling locks')
        throttle.success(mgmt.GLOBAL_THROTTLE_KEY)
        self.assertGreater(throttle.retry_after(mgmt.GLOBAL_THROTTLE_KEY), 0,
                           'a successful login must not clear the global ceiling')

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

    def test_event_stream_liveness_does_not_extend_the_idle_timeout(self):
        # SSE calls alive() every poll. Polling must not count as activity, or an open stream would keep an idle
        # session alive forever. get() (a real request) does count, which is the contrast this test also shows.
        now = [0.0]
        store = mgmt.SessionStore(clock=lambda: now[0])
        token, _ = store.create()
        step = mgmt.SESSION_IDLE_SECONDS / 4
        for _ in range(4):  # an open stream polling alive() across the whole idle window
            now[0] += step
            self.assertTrue(store.alive(token))
        now[0] += 1
        self.assertFalse(store.alive(token), 'polling alone must let an idle session expire')
        self.assertIsNone(store.get(token))

        now = [0.0]
        store = mgmt.SessionStore(clock=lambda: now[0])
        token, _ = store.create()
        for _ in range(4):  # real requests keep the session alive across the same window
            now[0] += step
            self.assertIsNotNone(store.get(token))
        now[0] += step
        self.assertIsNotNone(store.get(token), 'an active session stays alive')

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
        for name, version in {'fastapi': '0.168.1', 'uvicorn': '0.58.0', 'starlette': '1.10.0'}.items():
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

    def test_put_dropping_a_bootstrap_identity_field_is_refused_and_file_unchanged(self):
        # Dropping bootstrap_issue/standard_version disables the bootstrap gate, so presence counts, not only value.
        self.write({**self.config, 'projects': [{**_project(), 'bootstrap_issue': 7, 'standard_version': '1.0.0'}]})
        current = mgmt.read_settings(self.root)
        before = (self.root / 'config.json').read_bytes()
        body = json.loads(json.dumps(current['config']))
        del body['projects'][0]['bootstrap_issue']
        with self.assertRaises(mgmt.SettingsError):
            mgmt.put_settings(self.root, current['revision'], body)
        self.assertEqual((self.root / 'config.json').read_bytes(), before)

    def test_put_dropping_an_identity_field_on_a_disabled_project_is_refused(self):
        self.write({**self.config, 'projects': [{**_project(), 'enabled': False, 'bootstrap_issue': 7,
                                                'standard_version': '1.0.0'}]})
        current = mgmt.read_settings(self.root)
        before = (self.root / 'config.json').read_bytes()
        body = json.loads(json.dumps(current['config']))
        del body['projects'][0]['standard_version']
        with self.assertRaises(mgmt.SettingsError):
            mgmt.put_settings(self.root, current['revision'], body)
        self.assertEqual((self.root / 'config.json').read_bytes(), before)

    def test_protected_top_level_keys_are_refused_and_nothing_is_written(self):
        current = mgmt.read_settings(self.root)
        before = (self.root / 'config.json').read_bytes()
        for changes in ({'opencode': {'region': 'us'}}, {'wrapper': {'x': 1}}, {'state_dir': '/elsewhere'},
                        {'update_repository': 'attacker/autocontroller'}):
            with self.subTest(changes=changes), self.assertRaisesRegex(mgmt.SettingsError, 'cannot be changed'):
                mgmt.patch_settings(self.root, current['revision'], changes)
        self.assertEqual((self.root / 'config.json').read_bytes(), before)

    def test_a_write_that_leaves_zero_enabled_projects_is_refused(self):
        current = mgmt.read_settings(self.root)
        before = (self.root / 'config.json').read_bytes()
        with self.assertRaises(mgmt.SettingsError):
            mgmt.patch_settings(self.root, current['revision'],
                                {'projects': {'example-project': {'enabled': False}}})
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

    def test_patch_of_a_nested_release_key_keeps_its_siblings_and_replaces_lists(self):
        release = {'enabled': True, 'workflow': 'release-main.yml', 'required_assets': ['a.tar.gz', 'b.tar.gz']}
        self.write({**self.config, 'projects': [{**_project(), 'release': release}]})
        current = mgmt.read_settings(self.root)
        mgmt.patch_settings(self.root, current['revision'],
                            {'projects': {'example-project': {'release': {'maintenance_days': 7,
                                                                           'required_assets': ['c.tar.gz']}}}})
        saved = self.read_disk()['projects'][0]['release']
        self.assertEqual(saved, {'enabled': True, 'workflow': 'release-main.yml', 'maintenance_days': 7,
                                 'required_assets': ['c.tar.gz']})

    def test_redacted_placeholder_without_a_stored_value_is_refused(self):
        self.write({**self.config, 'opencode': {'provider_api_key': ''}})
        current = mgmt.read_settings(self.root)
        with self.assertRaises(mgmt.SettingsError):
            mgmt.patch_settings(self.root, current['revision'], {'opencode': {'provider_api_key': mgmt.REDACTED}})

    def test_numeric_settings_the_controller_reads_are_type_and_range_checked(self):
        # B1: a value the controller cannot run with is a SettingsError (422), never a bare ValueError/TypeError (500).
        current = mgmt.read_settings(self.root)
        before = (self.root / 'config.json').read_bytes()
        release = {'enabled': True}
        bad = [{'poll_seconds': 'soon'}, {'poll_seconds': True}, {'poll_seconds': None}, {'poll_seconds': 0},
               {'retry_max_seconds': -5}, {'drain_timeout_seconds': -1}, {'log_keep_count': 'x'},
               {'poll_seconds': float('inf')}, {'release_decision_timeout_seconds': float('-inf')},
               {'projects': {'example-project': {'release': {**release, 'maintenance_days': 'abc'}}}},
               {'projects': {'example-project': {'release': {**release, 'maintenance_days': 0}}}}]
        for changes in bad:
            with self.subTest(changes=changes), self.assertRaises(mgmt.SettingsError):
                mgmt.patch_settings(self.root, current['revision'], changes)
        self.assertEqual((self.root / 'config.json').read_bytes(), before)


class ProjectLogTests(unittest.TestCase):
    """NB9: logs come from the canonical project folder; symlinked project or logs folders are refused."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='ac-logs-'))
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / 'config.json').write_text(json.dumps({'projects': [_project()]}), encoding='utf-8')
        self.outside = self.root / 'outside'
        self.outside.mkdir()
        (self.outside / 'cycle-1.log').write_text('secret outside the state tree', encoding='utf-8')

    def test_logs_list_and_tail_read_the_canonical_name_folder(self):
        logs = self.root / 'state' / 'projects' / 'example-project' / 'logs'
        logs.mkdir(parents=True)
        (logs / 'cycle-1.log').write_text('line one\n', encoding='utf-8')
        self.assertEqual([e['name'] for e in mgmt.project_logs(self.root, 'example-project')], ['cycle-1.log'])
        # The lookup is by configured name; the repository spelling resolves to the same canonical folder.
        self.assertEqual([e['name'] for e in mgmt.project_logs(self.root, 'example-owner/example-project')],
                         ['cycle-1.log'])
        self.assertEqual(mgmt.project_log_tail(self.root, 'example-project', 'cycle-1.log'), b'line one\n')

    def test_symlinked_project_folder_is_refused_by_both_functions(self):
        projects = self.root / 'state' / 'projects'
        projects.mkdir(parents=True)
        (projects / 'example-project').symlink_to(self.outside, target_is_directory=True)
        self.assertEqual(mgmt.project_logs(self.root, 'example-project'), [])
        with self.assertRaises(mgmt.NotFound):
            mgmt.project_log_tail(self.root, 'example-project', 'cycle-1.log')

    def test_symlinked_logs_folder_is_refused_by_both_functions(self):
        project = self.root / 'state' / 'projects' / 'example-project'
        project.mkdir(parents=True)
        (project / 'logs').symlink_to(self.outside, target_is_directory=True)
        self.assertEqual(mgmt.project_logs(self.root, 'example-project'), [])
        with self.assertRaises(mgmt.NotFound):
            mgmt.project_log_tail(self.root, 'example-project', 'cycle-1.log')

    def test_a_log_file_swapped_for_a_symlink_is_not_read(self):
        logs = self.root / 'state' / 'projects' / 'example-project' / 'logs'
        logs.mkdir(parents=True)
        (logs / 'cycle-1.log').symlink_to(self.outside / 'cycle-1.log')
        with self.assertRaises(mgmt.NotFound):
            mgmt.project_log_tail(self.root, 'example-project', 'cycle-1.log')

    def test_swap_after_the_symlink_check_is_refused_by_o_nofollow(self):
        # The race path: the entry looks like a regular file at the is_symlink() check, then is a symlink when opened.
        # The check is simulated (no timing race): is_symlink reports False, so the only guard left is O_NOFOLLOW.
        from unittest import mock
        logs = self.root / 'state' / 'projects' / 'example-project' / 'logs'
        logs.mkdir(parents=True)
        target = self.outside / 'cycle-1.log'
        target.write_text('secret outside the install\n', encoding='utf-8')
        (logs / 'cycle-1.log').symlink_to(target)
        real_is_symlink = Path.is_symlink
        real_is_file = Path.is_file

        def checked_clean(self_path):
            if self_path.name == 'cycle-1.log':
                return False  # the check passes, as it would before the swap
            return real_is_symlink(self_path)

        with mock.patch.object(Path, 'is_symlink', checked_clean), \
             mock.patch.object(Path, 'is_file', lambda self_path: True if self_path.name == 'cycle-1.log'
                               else real_is_file(self_path)):
            with self.assertRaises(mgmt.NotFound):
                mgmt.project_log_tail(self.root, 'example-project', 'cycle-1.log')


class PendingChangesTests(unittest.TestCase):
    """pending.config / pending.roles: true, false or 'unknown'; never guessed from missing evidence."""

    def pending(self, **kw):
        base = dict(current_config_sha256='c' * 64, roles_now='r' * 64, controller_marker=None, runtime_record=None)
        base.update(kw)
        return mgmt.pending_changes(**base)

    def test_no_running_controller_or_runtime_means_nothing_pending(self):
        self.assertEqual(self.pending(), {'config': False, 'roles': False})

    def test_roles_digest_reads_the_database_the_served_rows_come_from(self):
        # Item 7: roles_digest honours AUTOCONTROLLER_DB exactly as serve does (one rule, storage.role_db_path),
        # so the digest describes the rows the runtime was started with, not a file it never reads.
        root = Path(tempfile.mkdtemp(prefix='ac-roles-'))
        self.addCleanup(shutil.rmtree, root, True)
        override = root / 'elsewhere' / 'override.db'
        override.parent.mkdir()
        storage.create_database(override, origin='fresh')
        store = storage.Store(override)
        self.addCleanup(store.close)
        with store.write() as tx:
            tx.set_role_model('oracle', 'openai/gpt-5', 'high')
        with mock.patch.dict(os.environ, {'AUTOCONTROLLER_DB': str(override)}):
            served = mr._role_models(os.environ, root)
            self.assertEqual(served, {'oracle': {'model': 'openai/gpt-5', 'variant': 'high'}})
            self.assertEqual(mgmt.roles_digest(root), mr.roles_digest(served))
        # Without the override the default <root>/state/controller.db is read instead. It does not exist here, so the
        # served rows are empty ({}), and the digest is the digest of {} rather than the override's rows.
        with mock.patch.dict(os.environ, {}):
            os.environ.pop('AUTOCONTROLLER_DB', None)
            self.assertEqual(mgmt.roles_digest(root), mr.roles_digest({}))
            self.assertNotEqual(mgmt.roles_digest(root), mr.roles_digest(served))

    def test_relative_database_override_is_refused_by_both_readers(self):
        root = Path(tempfile.mkdtemp(prefix='ac-roles-rel-'))
        self.addCleanup(shutil.rmtree, root, True)
        with mock.patch.dict(os.environ, {'AUTOCONTROLLER_DB': 'relative.db'}):
            self.assertIsNone(mgmt.roles_digest(root), 'the web digest must not read a relative override')
            with self.assertRaises(ValueError):
                storage.role_db_path(os.environ, root)
            with self.assertRaises(mr.ManagedRuntimeError):
                mr._role_models(os.environ, root)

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


class ApplyOperationTests(unittest.TestCase):
    """`autocontroller apply` (onboarding.apply_action): every systemctl and health step is patched, never a real unit."""

    def setUp(self):
        import onboarding
        self.onboarding = onboarding
        self.root = Path(tempfile.mkdtemp(prefix='ac-apply-'))
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / 'state').mkdir(mode=0o700)
        self.record = self.root / 'state' / 'apply.json'
        self.calls = []

    def run_apply(self, *, running, runtime_active, verified_ok=True, drain_raises=None):
        from unittest import mock
        import lifecycle
        calls = self.calls

        def fake_systemctl(*verb, timeout=120, unit=lifecycle.UNIT):
            calls.append(('systemctl', verb, unit))
            return 0

        def fake_verified(target, *, active, health_seconds, **kw):
            calls.append(('verified', active))
            if not verified_ok:
                kw.get('reasons', []).append('--check failed')
            return verified_ok

        def fake_stop_after_drain(target, timeout, sleep=None, clock=None):
            # The real helper drains then stops; the drain failure surfaces from it, so the stub raises from here.
            calls.append(('stop_after_drain', timeout))
            if drain_raises:
                raise drain_raises
            return True

        runtime = {'ActiveState': 'active' if runtime_active else 'inactive', 'SubState': 'running',
                   'MainPID': 1, 'NRestarts': 0}
        with mock.patch.object(self.onboarding, 'ROOT', self.root), \
             mock.patch.object(self.onboarding.lifecycle, 'agent_markers', return_value=[]), \
             mock.patch.object(self.onboarding.lifecycle, 'controller_running', return_value=running), \
             mock.patch.object(self.onboarding.lifecycle, 'unit_state', lambda unit=lifecycle.UNIT: runtime), \
             mock.patch.object(self.onboarding.lifecycle, 'systemctl', fake_systemctl), \
             mock.patch.object(self.onboarding.lifecycle, 'verified', fake_verified), \
             mock.patch.object(self.onboarding.lifecycle, '_stop_after_drain', fake_stop_after_drain), \
             mock.patch.object(self.onboarding.lifecycle, 'stop_service', lambda: calls.append(('stop_service',))), \
             mock.patch.object(self.onboarding.lifecycle, '_stop_unhealthy', lambda t: calls.append(('unhealthy',))):
            try:
                message = self.onboarding.apply_action(yes=True, environ={}, clock=lambda: 100.0,
                                                       sleep=lambda s: None)
            except Exception as exc:  # the failure record is asserted by the caller
                return exc
            return message

    def test_running_controller_is_drained_stopped_and_restarted_then_recorded_applied(self):
        import json as _json
        message = self.run_apply(running=True, runtime_active=True)
        self.assertIsInstance(message, str)
        self.assertIn('restarted and verified', message)
        self.assertIn(('verified', True), self.calls)
        self.assertEqual(_json.loads(self.record.read_text(encoding='utf-8'))['status'], 'applied')

    def test_stopped_controller_restarts_only_an_active_runtime(self):
        message = self.run_apply(running=False, runtime_active=True)
        self.assertIn('config applies at its next start', message)
        restarts = [c for c in self.calls if c[0] == 'systemctl' and c[1] == ('restart',)]
        self.assertEqual(len(restarts), 1)
        self.assertEqual(restarts[0][2], 'autocontroller-runtime.service')
        self.assertFalse([c for c in self.calls if c[0] in ('stop_after_drain', 'verified')],
                         'no drain, stop or controller start when the controller is not running')

    def test_stopped_controller_with_an_inactive_runtime_changes_nothing(self):
        message = self.run_apply(running=False, runtime_active=False)
        self.assertIn('the runtime is inactive', message)
        self.assertEqual(self.calls, [])

    def test_lock_failure_does_not_overwrite_another_applies_in_progress_record(self):
        # Item 8: a lock failure before this process wrote `applying` only re-raises. The in-progress record of the
        # apply that holds the lock must stay exactly as it is.
        import contextlib
        import json as _json
        from unittest import mock
        import lifecycle

        in_progress = {'schema': 1, 'status': 'applying', 'message': 'applying', 'at': 50.0}
        self.record.write_text(_json.dumps(in_progress), encoding='utf-8')

        @contextlib.contextmanager
        def refusing_operation(target):
            raise lifecycle.LifecycleError('lifecycle.lock is held by another operation')
            yield  # pragma: no cover

        with mock.patch.object(self.onboarding.lifecycle, 'operation', refusing_operation), \
             mock.patch.object(self.onboarding, 'ROOT', self.root), \
             mock.patch.object(self.onboarding.lifecycle, 'agent_markers', return_value=[]):
            with self.assertRaisesRegex(lifecycle.LifecycleError, 'lifecycle.lock is held'):
                self.onboarding.apply_action(yes=True, environ={}, clock=lambda: 100.0, sleep=lambda s: None)
        self.assertEqual(_json.loads(self.record.read_text(encoding='utf-8')), in_progress,
                         'a refused second apply must not overwrite the first apply record')

    def test_failure_after_this_apply_wrote_applying_is_recorded_as_failed(self):
        # Item 8 keeps the other half: once this process wrote `applying`, its failure is recorded.
        import contextlib
        import json as _json
        from unittest import mock
        import lifecycle

        @contextlib.contextmanager
        def operation_then_fail(target):
            yield

        def fail_under_lock(**kw):
            raise lifecycle.LifecycleError('drain timed out')

        with mock.patch.object(self.onboarding.lifecycle, 'operation', operation_then_fail), \
             mock.patch.object(self.onboarding, 'ROOT', self.root), \
             mock.patch.object(self.onboarding.lifecycle, 'agent_markers', return_value=[]), \
             mock.patch.object(self.onboarding, '_apply_under_lock', side_effect=fail_under_lock):
            with self.assertRaisesRegex(lifecycle.LifecycleError, 'drain timed out'):
                self.onboarding.apply_action(yes=True, environ={}, clock=lambda: 100.0, sleep=lambda s: None)
        record = _json.loads(self.record.read_text(encoding='utf-8'))
        self.assertEqual(record['status'], 'failed')
        self.assertIn('drain timed out', record['message'])

    def test_unexpected_exception_is_recorded_as_failed_and_reraised(self):
        # NB5: any BaseException, not only LifecycleError/OSError, is recorded as failed before it propagates.
        import json as _json
        result = self.run_apply(running=True, runtime_active=True,
                                drain_raises=RuntimeError('unexpected bug in the drain path'))
        self.assertIsInstance(result, RuntimeError)
        record = _json.loads(self.record.read_text(encoding='utf-8'))
        self.assertEqual(record['status'], 'failed')
        self.assertIn('unexpected bug', record['message'])

    def test_failed_health_check_records_failed_and_stops_the_services(self):
        import json as _json
        result = self.run_apply(running=True, runtime_active=True, verified_ok=False)
        self.assertIsInstance(result, Exception)
        self.assertIn('not healthy', str(result))
        record = _json.loads(self.record.read_text(encoding='utf-8'))
        self.assertEqual(record['status'], 'failed')
        self.assertIn('not healthy', record['message'])
        self.assertIn(('unhealthy',), self.calls)

    def test_drain_timeout_records_failed_with_the_lifecycle_message(self):
        import json as _json
        import lifecycle
        result = self.run_apply(running=True, runtime_active=True,
                                drain_raises=lifecycle.LifecycleError('controller did not drain'))
        self.assertIsInstance(result, lifecycle.LifecycleError)
        record = _json.loads(self.record.read_text(encoding='utf-8'))
        self.assertEqual(record['status'], 'failed')
        self.assertIn('did not drain', record['message'])

    def test_apply_record_is_private_and_schema_versioned(self):
        import stat
        self.run_apply(running=False, runtime_active=False)
        self.assertEqual(stat.S_IMODE(self.record.stat().st_mode), 0o600)
        import json as _json
        doc = _json.loads(self.record.read_text(encoding='utf-8'))
        self.assertEqual(set(doc), {'schema', 'status', 'message', 'at'})
        self.assertEqual(doc['schema'], 1)


class ApplyLaunchTests(unittest.TestCase):
    """The launch timeout is bounded (argv, busy and unavailable are checked over HTTP in test_web_service)."""

    def test_systemd_run_timeout_is_unavailable_not_a_hang(self):
        import subprocess
        from unittest import mock
        root = Path(tempfile.mkdtemp(prefix='ac-apply-launch-'))
        self.addCleanup(shutil.rmtree, root, True)
        seen = {}

        def timed_out(argv, **kw):
            seen['timeout'] = kw.get('timeout')
            raise subprocess.TimeoutExpired('systemd-run', kw.get('timeout'))

        with mock.patch.object(mgmt, 'unit_state', return_value=None), \
             mock.patch.object(mgmt.subprocess, 'run', side_effect=timed_out):
            with self.assertRaises(mgmt.RuntimeUnavailable):
                mgmt.apply_launch(root)
        self.assertEqual(seen['timeout'], mgmt.APPLY_LAUNCH_TIMEOUT)
        self.assertGreater(mgmt.APPLY_LAUNCH_TIMEOUT, 0)

    def test_missing_systemd_run_is_unavailable_not_a_crash(self):
        from unittest import mock
        root = Path(tempfile.mkdtemp(prefix='ac-apply-launch-'))
        self.addCleanup(shutil.rmtree, root, True)
        with mock.patch.object(mgmt, 'unit_state', return_value=None), \
             mock.patch.object(mgmt.subprocess, 'run', side_effect=FileNotFoundError('systemd-run')):
            with self.assertRaises(mgmt.RuntimeUnavailable):
                mgmt.apply_launch(root)


if __name__ == '__main__':
    unittest.main()
