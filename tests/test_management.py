"""Offline unit tests for management.py: proxy resolution, admin auth, setup token, throttle, web config, venv.

Temporary directories only; no network. The web venv check needs runtime/web-<sha12>/ in the checkout (see
tests/test_web_service.py for the fix command); these tests use a missing venv on purpose and do not skip.
"""
import ipaddress
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import isolation  # noqa: E402, F401  (test isolation, issue #303)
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
        for name, version in {'fastapi': '0.170.6', 'uvicorn': '0.58.0', 'starlette': '1.11.2'}.items():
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
        # A credential-named object in config.json keeps its shape; every string leaf under it is the placeholder.
        self.config['x_api_credentials'] = {'value': 'object-secret'}
        self.write(self.config)
        doc = mgmt.read_settings(self.root)
        self.assertEqual(doc['config']['x_api_credentials'], {'value': mgmt.REDACTED})
        self.assertNotIn('object-secret', json.dumps(doc))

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

    def test_pause_and_resume_toggle_enabled_and_zero_enabled_is_still_refused(self):
        # Pause/resume is PATCH settings on `enabled` (the apply step is separate). Two projects: one may pause,
        # and resuming it restores enabled. The last enabled project can never be paused through settings.
        second = {**_project(), 'name': 'second-project', 'repo': 'example-owner/second-project', 'project_number': 8,
                  'directory': str(self.root / 'second-project')}
        self.write({**self.config, 'projects': [_project(), second]})
        current = mgmt.read_settings(self.root)
        paused = mgmt.patch_settings(self.root, current['revision'], {'projects': {'second-project': {'enabled': False}}})
        by_name = {p['name']: p for p in paused['config']['projects']}
        self.assertIs(by_name['second-project']['enabled'], False)
        self.assertIs(by_name['example-project']['enabled'], True)
        resumed = mgmt.patch_settings(self.root, paused['revision'], {'projects': {'second-project': {'enabled': True}}})
        by_name = {p['name']: p for p in resumed['config']['projects']}
        self.assertIs(by_name['second-project']['enabled'], True)
        # Pausing the only enabled project is refused and leaves config.json byte-identical.
        before = (self.root / 'config.json').read_bytes()
        with self.assertRaises(mgmt.SettingsError):
            mgmt.patch_settings(self.root, resumed['revision'],
                                {'projects': {'example-project': {'enabled': False}, 'second-project': {'enabled': False}}})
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

    def test_pending_rollback_incoming_refuses_settings_writes_with_busy_and_writes_nothing(self):
        # #127 R4: a leftover rollback/incoming is a pending transition. A settings write is refused (409 busy) before
        # any change, and names the recover command.
        current = mgmt.read_settings(self.root)
        before = (self.root / 'config.json').read_bytes()
        (self.root / 'rollback' / 'incoming').mkdir(parents=True)
        with self.assertRaisesRegex(mgmt.SettingsBusy, 'settings cannot be changed now: rollback/incoming exists') as ctx:
            mgmt.patch_settings(self.root, current['revision'], {'poll_seconds': 90})
        self.assertIn('--recover', str(ctx.exception), 'the refusal names the recover command')
        self.assertEqual((self.root / 'config.json').read_bytes(), before)

    def test_pending_transition_record_refuses_settings_writes_with_busy_and_writes_nothing(self):
        current = mgmt.read_settings(self.root)
        before = (self.root / 'config.json').read_bytes()
        (self.root / 'updates').mkdir(parents=True, exist_ok=True)
        (self.root / 'updates' / 'transition.json').write_text('{"phase": "staged"}', encoding='utf-8')
        with self.assertRaisesRegex(mgmt.SettingsBusy, 'updates/transition.json exists'):
            mgmt.patch_settings(self.root, current['revision'], {'poll_seconds': 90})
        self.assertEqual((self.root / 'config.json').read_bytes(), before)

    def test_leftover_incoming_done_does_not_refuse_settings_writes(self):
        # #127 R4: incoming.done alone is not pending; settings writes stay open.
        current = mgmt.read_settings(self.root)
        (self.root / 'rollback' / 'incoming.done').mkdir(parents=True)
        mgmt.patch_settings(self.root, current['revision'], {'poll_seconds': 90})
        self.assertEqual(mgmt.read_settings(self.root)['config']['poll_seconds'], 90)

    def test_a_null_in_a_patch_removes_the_key_at_any_depth_and_the_result_validates(self):
        # Item 1 (RFC 7396): null deletes the key so the controller's default applies; storing null broke pr_ci_state.
        self.write({**self.config, 'projects': [{**_project(), 'required_check': 'ci',
                                                'release': {'enabled': True, 'blocker_label': 'blocker'}}]})
        current = mgmt.read_settings(self.root)
        mgmt.patch_settings(self.root, current['revision'], {
            'agent': None,
            'projects': {'example-project': {'required_check': None, 'release': {'blocker_label': None}}}})
        disk = self.read_disk()
        self.assertNotIn('agent', disk)
        project = disk['projects'][0]
        self.assertNotIn('required_check', project)
        self.assertEqual(project['release'], {'enabled': True})
        mgmt._validated(self.root, disk)  # the result still passes the controller's validation

    def test_a_null_that_would_change_meaning_or_widen_access_is_refused_and_nothing_is_written(self):
        # Problems 1-3: a null inside a list, web.* keys, a bool or object key, and an absent key are refused (422).
        self.write({**self.config, 'conflicting_services': ['a.service'],
                    'projects': [{**_project(), 'release': {'enabled': True}, 'enabled': False}]})
        current = mgmt.read_settings(self.root)
        before = (self.root / 'config.json').read_bytes()
        refused = [
            {'web': {'bind': None}}, {'web': {'port': None}},                       # web.* is never cleared
            {'conflicting_services': ['a.service', None]},                          # a null inside a list
            {'x_list': [{'a': 1, 'b': None}]},                                      # a null in an object in a list
            {'projects': {'example-project': {'enabled': None}}},                   # a bool: would resume the project
            {'projects': {'example-project': {'release': {'enabled': None}}}},      # a bool: would re-enable releases
            {'projects': {'example-project': {'release': None}}},                   # an object: would re-enable releases
            {'projects': {'example-project': {'base_branch': None}}},               # absent key: nothing to clear
            {'nonexistent_key': None},                                              # absent top-level key
        ]
        for changes in refused:
            with self.subTest(changes=changes), self.assertRaises(mgmt.SettingsError):
                mgmt.patch_settings(self.root, current['revision'], changes)
        self.assertEqual((self.root / 'config.json').read_bytes(), before)

    def test_put_refuses_a_new_null_and_a_null_in_a_list_but_keeps_an_existing_null(self):
        # Problem 4: PUT stores a null only where the current document already holds one. The controller accepts
        # release_decision_model: null, so an existing null there round-trips; a new required_check: null does not.
        self.write({**self.config, 'release_decision_model': None,
                    'projects': [{**_project(), 'required_check': 'ci', 'conflicting_services': ['a.service']}]})
        current = mgmt.read_settings(self.root)
        body = json.loads(json.dumps(current['config']))
        after_round_trip = mgmt.put_settings(self.root, current['revision'], body)  # existing null: accepted
        self.assertIsNone(self.read_disk()['release_decision_model'])
        before = (self.root / 'config.json').read_bytes()
        new_null = [
            lambda b: b['projects'][0].__setitem__('required_check', None),
            lambda b: b['projects'][0].__setitem__('base_branch', None),
            lambda b: b['projects'][0]['conflicting_services'].append(None),
        ]
        for edit in new_null:
            body = json.loads(json.dumps(after_round_trip['config']))
            edit(body)
            with self.subTest(edit=edit), self.assertRaises(mgmt.SettingsError):
                mgmt.put_settings(self.root, after_round_trip['revision'], body)
        self.assertEqual((self.root / 'config.json').read_bytes(), before)

    def test_a_null_on_an_identity_field_is_still_refused_and_nothing_is_written(self):
        current = mgmt.read_settings(self.root)
        before = (self.root / 'config.json').read_bytes()
        for changes in ({'projects': {'example-project': {'repo': None}}},
                        {'projects': {'example-project': {'project_number': None}}},
                        {'opencode': None}):
            with self.subTest(changes=changes), self.assertRaises(mgmt.SettingsError):
                mgmt.patch_settings(self.root, current['revision'], changes)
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
        bad = [{'poll_seconds': 'soon'}, {'poll_seconds': True}, {'poll_seconds': 0},
               {'retry_max_seconds': -5}, {'drain_timeout_seconds': -1}, {'log_keep_count': 'x'},
               {'poll_seconds': float('inf')}, {'release_decision_timeout_seconds': float('-inf')},
               {'projects': {'example-project': {'release': {**release, 'maintenance_days': 'abc'}}}},
               {'projects': {'example-project': {'release': {**release, 'maintenance_days': 0}}}}]
        for changes in bad:
            with self.subTest(changes=changes), self.assertRaises(mgmt.SettingsError):
                mgmt.patch_settings(self.root, current['revision'], changes)
        self.assertEqual((self.root / 'config.json').read_bytes(), before)
        # A null for a numeric setting is not stored: the key is removed, the controller default applies, and it validates.
        mgmt.patch_settings(self.root, current['revision'], {'poll_seconds': None})
        self.assertNotIn('poll_seconds', self.read_disk())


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


class PublicErrorContractTests(unittest.TestCase):
    """Issue #278: the web layer shows only each refusal's authored `detail`, through one status/code table."""

    def test_every_refusal_class_maps_to_its_status_and_code(self):
        rows = [
            (mgmt.AuthError, 503, 'auth_unavailable'),
            (mgmt.SetupTokenError, 403, 'invalid_setup_token'),
            (mgmt.SetupError, 409, 'already_configured'),
            (mgmt.ProxyHeaderError, 400, 'bad_forwarded_headers'),
            (mgmt.NotFound, 404, 'not_found'),
            (mgmt.MemoryUnavailable, 503, 'memory_unavailable'),
            (mgmt.MemoryConflict, 409, 'conflict'),
            (mgmt.SettingsConflict, 409, 'conflict'),
            (mgmt.SettingsBusy, 409, 'busy'),
            (mgmt.ApplyBusy, 409, 'busy'),
            (mgmt.RuntimeUnavailable, 503, 'runtime_unavailable'),
            (mgmt.RuntimeNotReady, 503, 'runtime_not_ready'),
            (mgmt.ProviderError, 422, 'provider_error'),
            (mgmt.CredentialsWouldMove, 409, 'credentials_would_move'),
            (mgmt.ProviderRefusal, 409, 'refused'),
            (mgmt.SettingsError, 422, 'invalid_settings'),
            (mgmt.McpError, 422, 'invalid_settings'),
            (mgmt.GitHubRefusal, 409, 'refused'),
            (mgmt.GitHubError, 503, 'github_unavailable'),
            (mgmt.LifecycleRefusal, 409, 'refused'),
            (mgmt.ManagementError, 422, 'invalid_request'),
        ]
        for cls, status, code in rows:
            with self.subTest(cls=cls.__name__):
                exc = cls('internal text sentinel-SECRET-TEXT', detail='authored public text')
                self.assertEqual(mgmt.public_error(exc), (status, code, 'authored public text'))

    def test_detail_defaults_to_the_message_for_an_authored_refusal(self):
        self.assertEqual(mgmt.public_error(mgmt.ManagementError('bad input')), (422, 'invalid_request', 'bad input'))
        self.assertEqual(mgmt.NotFound('no such learning in this scope').detail, 'no such learning in this scope')

    def test_a_wrapped_refusal_never_shows_its_cause_text(self):
        try:
            try:
                raise OSError('/secret/path sentinel-SECRET-TEXT')
            except OSError as exc:
                raise mgmt.SettingsError(f'config failed: {exc}', detail='settings are invalid') from exc
        except mgmt.SettingsError as exc:
            status, code, detail = mgmt.public_error(exc)
        self.assertEqual((status, code, detail), (422, 'invalid_settings', 'settings are invalid'))

    def test_memory_validation_shows_authored_text_and_hides_other_value_errors(self):
        import memory
        shown = mgmt._memory_validation(memory.InvalidRequest('Unknown learning field'))
        self.assertEqual(mgmt.public_error(shown), (422, 'invalid_request', 'Unknown learning field'))
        hidden = mgmt._memory_validation(ValueError('Expecting value: line 1 column 1 sentinel-SECRET-TEXT'))
        self.assertEqual(mgmt.public_error(hidden), (422, 'invalid_request', 'the request could not be processed'))

    def test_public_text_is_the_authored_message_only_without_a_cause(self):
        import lifecycle_base
        self.assertEqual(mgmt.public_text(lifecycle_base.LifecycleError('authored line'), 'fallback'),
                         'authored line')
        explicit = lifecycle_base.LifecycleError('raw /secret/path', public='explicit text')
        self.assertEqual(mgmt.public_text(explicit, 'fallback'), 'explicit text')
        try:
            try:
                raise OSError('/secret/path sentinel-SECRET-TEXT')
            except OSError as cause:
                raise lifecycle_base.LifecycleError(f'{cause}') from cause
        except lifecycle_base.LifecycleError as exc:
            self.assertEqual(mgmt.public_text(exc, 'fallback'), 'fallback')

    def test_log_tail_masks_key_blocks_and_runtime_secrets_and_keeps_ordinary_lines(self):
        pem = b'-----BEGIN PRIVATE KEY-----\nMIIKEYBODY-SENTINEL\n-----END PRIVATE KEY-----\n'
        raw = b'ordinary line one\n' + pem + b'token runtime-SECRET-VALUE here\nlast line\n'
        out = mgmt._redacted_tail(raw, False, ('runtime-SECRET-VALUE',)).decode('utf-8')
        self.assertIn('ordinary line one', out)
        self.assertIn('last line', out)
        self.assertNotIn('MIIKEYBODY-SENTINEL', out)
        self.assertNotIn('runtime-SECRET-VALUE', out)

    def test_a_cut_window_drops_its_partial_first_line(self):
        out = mgmt._redacted_tail(b'partial-fragment-without-start\nkept line\n', True, ()).decode('utf-8')
        self.assertEqual(out, 'kept line\n')

    def test_a_cut_window_with_no_newline_is_only_a_marker(self):
        out = mgmt._redacted_tail(b'sk-fragment-of-a-secret', True, ()).decode('utf-8')
        self.assertTrue(out.startswith('[... log window truncated'), out)
        self.assertNotIn('sk-fragment', out)

    def test_a_pem_body_before_an_unmatched_end_is_masked_in_a_cut_window(self):
        raw = b'x\nKEYBODY-SENTINEL\n-----END PRIVATE KEY-----\nafter line\n'
        out = mgmt._redacted_tail(raw, True, ()).decode('utf-8')
        self.assertNotIn('KEYBODY-SENTINEL', out)
        self.assertIn('after line', out)

    def test_log_tail_output_stays_within_the_bound(self):
        raw = (b'x' * 99 + b'\n') * (mgmt.LOG_TAIL_BYTES // 100)
        self.assertLessEqual(len(mgmt._redacted_tail(raw, False, ())), mgmt.LOG_TAIL_BYTES)

    def test_public_text_never_shows_a_causeless_foreign_error(self):
        # An OSError with no cause still carries its path. Only an authored class may show its own text.
        import controller_base
        import lifecycle_base
        bare = OSError(2, 'No such file or directory', '/sentinel/private/path-278')
        self.assertEqual(mgmt.public_text(bare, 'fixed fallback'), 'fixed fallback')
        gh = controller_base.GhCommandFailed('gh stderr sentinel-GH-STDERR', stdout='')
        self.assertEqual(mgmt.public_text(gh, 'fixed fallback'), 'fixed fallback')
        self.assertEqual(mgmt.public_text(lifecycle_base.LifecycleError('authored refusal'), 'fixed fallback'),
                         'authored refusal')

    def test_engram_route_oserror_never_reaches_the_body(self):
        # The management seam: management.engram() maps (LifecycleError, OSError) through _refusal.
        import lifecycle
        raised = OSError(13, 'Permission denied', '/sentinel/private/path-278')
        with tempfile.TemporaryDirectory(prefix='ac-engram-') as tmp, \
                mock.patch.object(lifecycle, 'engram_diagnostics', side_effect=raised), \
                mock.patch.object(mgmt, 'unit_state', return_value=None):
            with self.assertRaises(mgmt.ManagementError) as caught:
                mgmt.engram(Path(tmp))
        status, code, detail = mgmt.public_error(caught.exception)
        self.assertNotIn('/sentinel/private/path-278', detail)
        self.assertNotIn('Permission denied', detail)

    def test_log_worthy_writes_nothing_for_ordinary_refusals(self):
        # An unknown project, a memory validation error and a settings integer message log nothing.
        import memory
        not_found = mgmt.NotFound('no-such-project is not a configured project')
        self.assertFalse(mgmt.log_worthy(not_found, not_found.detail, 404))
        validation = mgmt._memory_validation(memory.InvalidRequest('page must be a whole number'))
        self.assertFalse(mgmt.log_worthy(validation, validation.detail, 422))
        try:
            try:
                raise ValueError('bad')
            except ValueError as cause:
                raise mgmt.SettingsError('poll_seconds must be an integer', detail='poll_seconds must be an integer') \
                    from cause
        except mgmt.SettingsError as exc:
            status, _, detail = mgmt.public_error(exc)
            self.assertFalse(mgmt.log_worthy(exc, detail, status), 'a 422 whose detail is the message logs nothing')

    def test_log_worthy_writes_for_a_wrapper_and_for_a_server_error_with_a_new_cause(self):
        try:
            try:
                raise OSError(13, 'Permission denied', '/sentinel/private/path-278')
            except OSError as cause:
                raise mgmt.ManagementError('wrapper', detail='fixed public text') from cause
        except mgmt.ManagementError as exc:
            status, _, detail = mgmt.public_error(exc)
            self.assertTrue(mgmt.log_worthy(exc, detail, status), 'a wrapper whose message differs logs')
        try:
            try:
                raise OSError(13, 'Permission denied', '/sentinel/private/path-278')
            except OSError as cause:
                raise mgmt.RuntimeUnavailable('runtime down', detail='the runtime is down') from cause
        except mgmt.RuntimeUnavailable as exc:
            self.assertTrue(mgmt.log_worthy(exc, exc.detail, 503), 'a 5xx with a new cause logs')

    def test_a_submitted_credential_the_runtime_repeats_reaches_neither_the_response_nor_the_diagnostic(self):
        # The diagnostic line follows __cause__ and an unsuppressed __context__ (web_app._chain_text), so the scrubbed
        # refusal must cut both: the original message still holds the credential.
        value = 'gskSENTINELKEY278'
        calls = (lambda: mgmt.provider_connect_key(Path('/nonexistent'), 'groq', value),
                 lambda: mgmt.provider_oauth_complete(Path('/nonexistent'), 'groq', 'attempt_1', value))
        for call in calls:
            refused = mgmt.ProviderError(f'credential {value} was rejected')
            with mock.patch.object(mgmt, '_refuse_transition_pending'), \
                    mock.patch.object(mgmt, 'runtime_call', side_effect=refused), \
                    self.assertRaises(mgmt.ProviderError) as caught:
                call()
            exc = caught.exception
            self.assertNotIn(value, str(exc))
            self.assertEqual(mgmt.public_error(exc), (422, 'provider_error', 'credential ******** was rejected'))
            self.assertIsNone(exc.__cause__)
            self.assertTrue(exc.__suppress_context__)

    def test_a_failed_authorization_message_is_redacted(self):
        doc = {'data': {'status': 'failed', 'message': 'exchange failed: api_key=sentinel-OAUTH-278'}}
        with tempfile.TemporaryDirectory(prefix='ac-oauth-') as tmp, \
                mock.patch.object(mgmt, 'runtime_call', return_value=doc):
            out = mgmt.provider_oauth_status(Path(tmp), 'groq', 'att-1')
        self.assertEqual(out, {'status': 'failed', 'message': 'exchange failed: api_key=********'})

    def test_a_very_short_value_of_a_pasted_url_does_not_garble_the_message(self):
        self.assertEqual(mgmt._pasted_values('https://example.invalid/cb?code=abcdefgh&state=a#x'), ['abcdefgh'])
        self.assertEqual(mgmt._pasted_values('https://example.invalid/cb?code=abc&state=long-state#frag-token'),
                         ['abc', 'long-state', 'frag-token'])

    def test_a_submitted_key_that_crosses_the_message_cut_leaves_no_fragment(self):
        import io
        import managed_runtime
        import urllib.error
        value = 'opaquekeyQ7z' * 10
        answer = io.BytesIO(json.dumps({'message': 'p' * 470 + value}).encode('utf-8'))
        opener = mock.Mock()
        opener.open.side_effect = urllib.error.HTTPError('http://127.0.0.1:9', 400, 'bad', {}, answer)
        with mock.patch.object(managed_runtime, 'live_endpoint', return_value=('http://127.0.0.1:9', 'runtime-pw')), \
                mock.patch('urllib.request.build_opener', return_value=opener), \
                mock.patch.object(mgmt, '_refuse_transition_pending'), \
                self.assertRaises(mgmt.ProviderError) as caught:
            mgmt.provider_connect_key(Path('/nonexistent'), 'groq', value)
        self.assertNotIn('opaquekey', caught.exception.detail)

    def test_a_stopped_runtime_is_refused_without_a_log_line_on_every_poll(self):
        # With no runtime record the probe is an ordinary 503 state, polled repeatedly. It must carry the
        # authored text and write no diagnostic line (log_worthy is False: the message equals the detail).
        with tempfile.TemporaryDirectory(prefix='ac-stopped-') as tmp:
            with self.assertRaises(mgmt.RuntimeUnavailable) as caught:
                mgmt.runtime_call(Path(tmp), 'GET', '/api/info')
        status, code, detail = mgmt.public_error(caught.exception)
        self.assertEqual((status, code), (503, 'runtime_unavailable'))
        self.assertIn('no managed server is running', detail)
        self.assertFalse(mgmt.log_worthy(caught.exception, detail, status))

    def test_masking_that_lengthens_the_text_never_pushes_the_newest_line_out(self):
        # `token=abcd` becomes `token=********`: the scrubbed text is longer, and the newest line must still survive.
        raw = b'token=abcd\n' * (mgmt.LOG_TAIL_BYTES // 11) + b'NEWEST\n'
        out = mgmt._redacted_tail(raw, False, ()).decode('utf-8')
        self.assertIn('NEWEST', out)
        self.assertLessEqual(len(out.encode('utf-8')), mgmt.LOG_TAIL_BYTES)

    def test_an_unmatched_end_in_an_uncut_file_keeps_the_ordinary_lines_before_it(self):
        # A complete small file is not a window: an END with no BEGIN is just a line, and the lines before it stay.
        raw = b'first ordinary line\nsecond ordinary line\n-----END PRIVATE KEY-----\nlast line\n'
        out = mgmt._redacted_tail(raw, False, ()).decode('utf-8')
        self.assertIn('first ordinary line', out)
        self.assertIn('second ordinary line', out)

    def test_a_window_wholly_inside_a_pem_block_is_masked_through_its_end(self):
        # The block began before the cut, so the look-back holds its BEGIN; the window has body lines and the END.
        look = b'-----BEGIN PRIVATE KEY-----\n'
        window = b'partial line\nBODY-SENTINEL-ONE\nBODY-SENTINEL-TWO\n-----END PRIVATE KEY-----\nafter line\n'
        out = mgmt._redacted_tail(window, True, (), lookback=look).decode('utf-8')
        self.assertNotIn('BODY-SENTINEL', out)
        self.assertIn('after line', out)

    def test_a_begin_line_split_by_the_cut_still_masks_its_body(self):
        # The cut falls inside the BEGIN line: the window keeps only `PRIVATE KEY-----`, so the look-back is what shows
        # the block is open. The BEGIN text itself is never returned.
        look = b'-----BEGIN RSA PRIVATE KEY-----\n'
        window = b'RSA PRIVATE KEY-----\nBODY-SENTINEL\n-----END RSA PRIVATE KEY-----\nafter line\n'
        out = mgmt._redacted_tail(window, True, (), lookback=look).decode('utf-8')
        self.assertNotIn('BODY-SENTINEL', out)
        self.assertIn('after line', out)

    def test_a_pem_block_open_at_the_cut_with_no_end_masks_the_rest_of_the_window(self):
        look = b'-----BEGIN PRIVATE KEY-----\n'
        window = b'partial line\nBODY-SENTINEL-ONE\nBODY-SENTINEL-TWO\n'
        out = mgmt._redacted_tail(window, True, (), lookback=look).decode('utf-8')
        self.assertNotIn('BODY-SENTINEL', out)

    def test_a_log_window_keeps_its_newest_line_and_masks_the_runtime_secret(self):
        # Through project_log_tail: a real file larger than the window, the runtime secret inside it, the newest line last.
        import tempfile
        with tempfile.TemporaryDirectory(prefix='ac-tail-') as tmp:
            root = Path(tmp)
            (root / 'state').mkdir()
            # The log folder is resolved through config.json: the configured project must exist.
            (root / 'config.json').write_text(json.dumps({'projects': [
                {'name': 'example-project', 'repo': 'example-owner/example-project', 'enabled': True}]}), encoding='utf-8')
            logs = root / 'state' / 'projects' / 'example-project' / 'logs'
            logs.mkdir(parents=True)
            body = b'line with runtime-SECRET-VALUE\n' * (mgmt.LOG_TAIL_BYTES // 30 + 10)
            (logs / 'cycle.log').write_bytes(body + b'NEWEST\n')
            with mock.patch.object(mgmt, '_runtime_secrets', lambda _root: ('runtime-SECRET-VALUE',)):
                out = mgmt.project_log_tail(root, 'example-project', 'cycle.log')
            self.assertIn(b'NEWEST', out)
            self.assertNotIn(b'runtime-SECRET-VALUE', out)
            self.assertLessEqual(len(out), mgmt.LOG_TAIL_BYTES)


class PendingChangesTests(unittest.TestCase):
    """pending.config, pending.roles and pending.providers: true, false or 'unknown'; never guessed from missing evidence."""

    def pending(self, **kw):
        base = dict(current_config_sha256='c' * 64, roles_now='r' * 64, controller_marker=None, runtime_record=None,
                    providers_now='p' * 64, providers_loaded=None)
        base.update(kw)
        return mgmt.pending_changes(**base)

    def test_no_running_controller_or_runtime_means_nothing_pending(self):
        self.assertEqual(self.pending(), {'config': False, 'roles': False, 'providers': False})

    def test_providers_pending_compares_the_file_now_with_what_the_live_runtime_loaded(self):
        served = {'pid': 7, 'started': 99, 'providers_sha256': 'a' * 64}
        # The server started with the file as it is now: nothing pending.
        self.assertIs(self.pending(runtime_record=dict(served, providers_sha256='p' * 64))['providers'], False)
        # The file changed after the server started: pending.
        self.assertIs(self.pending(runtime_record=served)['providers'], True)
        # A runtime whose record has no digest cannot say what it loaded: unknown, never guessed.
        self.assertEqual(self.pending(runtime_record={'pid': 7, 'started': 99})['providers'], 'unknown')
        # The managed file cannot be read now: unknown.
        self.assertEqual(self.pending(runtime_record=served, providers_now=None)['providers'], 'unknown')

    def test_a_successful_reload_marker_for_the_live_server_is_the_loaded_digest(self):
        live = {'pid': 7, 'started': 99, 'providers_sha256': 'a' * 64}
        reloaded = {'pid': 7, 'started': 99, 'providers_sha256': 'p' * 64}
        # The server started on the old file (a), the web service reloaded the current file (p): not pending.
        self.assertIs(self.pending(runtime_record=live, providers_loaded=reloaded)['providers'], False)
        # A marker for an earlier server incarnation is ignored: the restart loaded the file through serve.
        stale = dict(reloaded, started=11)
        self.assertIs(self.pending(runtime_record=live, providers_loaded=stale)['providers'], True)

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

    def test_the_web_roles_digest_folds_the_operator_file_serve_reads(self):
        # Issue #346 digest fold: the web's digest is the one serve wrote for the same rows and operator settings.
        root = Path(tempfile.mkdtemp(prefix='ac-roles-op-'))
        self.addCleanup(shutil.rmtree, root, True)
        state = root / 'state' / 'runtime'
        state.mkdir(parents=True)
        db = root / 'state' / 'controller.db'
        storage.create_database(db, origin='fresh')
        store = storage.Store(db)
        self.addCleanup(store.close)
        with store.write() as tx:
            tx.set_role_model('oracle', 'openai/gpt-5', 'high')
        rows = mr._role_models(os.environ, root)
        with mock.patch.dict(os.environ, {mr.ENV_STATE: str(state)}):
            rows_only = mgmt.roles_digest(root)
            self.assertEqual(rows_only, mr.roles_digest(rows), 'no operator file: the rows-only digest, as before')
            operator = {'agents': {'oracle': {'temperature': 0.5}}}
            (state / 'omo-settings.json').write_text(json.dumps(operator), encoding='utf-8')
            self.assertEqual(mgmt.roles_digest(root), mr.roles_digest(rows, operator))
            self.assertNotEqual(mgmt.roles_digest(root), rows_only, 'a saved setting is pending until restart')
            (state / 'omo-settings.json').write_text('{"bogus": 1}', encoding='utf-8')
            self.assertIsNone(mgmt.roles_digest(root), 'an invalid operator file is unknown, never a clean digest')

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
                                      runtime_record={'roles_sha256': 'r' * 64, 'providers_sha256': 'p' * 64,
                                                      'pid': 7, 'started': 99}),
                         {'config': False, 'roles': False, 'providers': False})

    def test_differing_digests_are_pending(self):
        self.assertEqual(self.pending(controller_marker={'config_sha256': 'x' * 64},
                                      runtime_record={'roles_sha256': 'y' * 64}),
                         {'config': True, 'roles': True, 'providers': 'unknown'})

    def test_missing_evidence_is_unknown_not_guessed(self):
        self.assertEqual(self.pending(controller_marker={}, runtime_record={}),
                         {'config': 'unknown', 'roles': 'unknown', 'providers': 'unknown'})
        self.assertEqual(self.pending(current_config_sha256=None, roles_now=None),
                         {'config': 'unknown', 'roles': False, 'providers': False})
        self.assertEqual(self.pending(runtime_record={'roles_sha256': 'r' * 64}, roles_now=None),
                         {'config': False, 'roles': 'unknown', 'providers': 'unknown'})


class OperatorSettingsTests(unittest.TestCase):
    """Issue #346: the OMO operator settings. One allow-list (omo_config), the same write gates as a role write, a
    refused value writes nothing, and an invalid file is visible with its reason and can be reset."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / 'state' / 'runtime').mkdir(parents=True)
        self.path = self.root / 'state' / 'runtime' / 'omo-settings.json'
        patcher = mock.patch.dict(os.environ, {mr.ENV_STATE: str(self.root / 'state' / 'runtime')})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _save(self, document):
        """A save that echoes the revision just read, as the web client does."""
        revision = mgmt.operator_settings_read(self.root)['revision']
        return mgmt.operator_settings_put(self.root, revision, document)

    def test_a_valid_save_is_written_privately_and_read_back(self):
        view = self._save({'agents': {'oracle': {'temperature': 0.2}}})
        self.assertEqual({k: v for k, v in view.items() if k != 'revision'},
                         {'settings': {'agents': {'oracle': {'temperature': 0.2}}}, 'present': True, 'problem': None})
        self.assertEqual(view['revision'], mgmt.operator_settings_read(self.root)['revision'])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(mgmt.operator_settings_read(self.root)['settings'], {'agents': {'oracle': {'temperature': 0.2}}})

    def test_a_refused_value_names_the_key_and_writes_nothing(self):
        self._save({'disabled_skills': ['x']})
        before = self.path.read_bytes()
        for bad in ({'agents': {'orchestrator': {'model': 'x/y'}}}, {'unknownKey': 1}, {'questionTimeoutMs': 5}):
            with self.assertRaises(mgmt.SettingsError) as caught:
                self._save(bad)
            self.assertIn('operator settings', str(caught.exception))
            self.assertEqual(self.path.read_bytes(), before, f'{bad} must write nothing')

    def test_a_held_lifecycle_or_onboarding_lock_is_busy_and_nothing_is_written(self):
        import fcntl
        import lifecycle
        for lock_name in (lifecycle.LIFECYCLE_LOCK, lifecycle.ONBOARDING_LOCK):
            held = open(self.root / lock_name, 'a')
            self.addCleanup(held.close)
            fcntl.flock(held, fcntl.LOCK_EX)
            with self.assertRaises(mgmt.SettingsBusy):
                self._save({'disabled_skills': ['x']})
            self.assertFalse(self.path.exists(), f'{lock_name} held: nothing is written')
            fcntl.flock(held, fcntl.LOCK_UN)
            held.close()

    def test_a_pending_transition_refuses_the_write(self):
        with mock.patch.object(mgmt, '_refuse_transition_pending', side_effect=mgmt.SettingsBusy('recover first')):
            with self.assertRaises(mgmt.SettingsBusy):
                self._save({'disabled_skills': ['x']})
        self.assertFalse(self.path.exists())

    def test_an_invalid_file_is_reported_with_its_reason_and_reset_makes_it_startable(self):
        self.path.write_text('{"not_allowed": true}', encoding='utf-8')
        view = mgmt.operator_settings_read(self.root)
        self.assertTrue(view['present'])
        self.assertIsNone(view['settings'])
        self.assertIn("'not_allowed'", view['problem'])
        # The runtime's own reader refuses the same file, so the reason shown is the one serve would give.
        revision = mgmt.operator_settings_read(self.root)['revision']
        self.assertIsNone(mgmt.operator_settings_reset(self.root, revision)['problem'])
        self.assertFalse(self.path.exists())

    def test_an_unreadable_file_is_reported_and_replaced_by_a_valid_save(self):
        self.path.write_text('[1, 2]', encoding='utf-8')
        self.assertIn('must be a JSON object', mgmt.operator_settings_read(self.root)['problem'])
        self._save({'disabled_skills': ['x']})
        self.assertIsNone(mgmt.operator_settings_read(self.root)['problem'])

    def test_an_invalid_managed_default_model_is_a_problem_not_a_server_error(self):
        # The managed config is edited after the runtime started (or by hand): a default without `provider/model` form
        # is refused by the runtime at serve time. The view must report that as its problem (no roles, no path, no
        # echo of the value), not raise ValueError out of the effective view (an unmapped 500).
        config = self.root / 'state' / 'runtime' / 'config' / 'opencode.json'
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({'model': 'no-slash'}), encoding='utf-8')
        view = mgmt.omo_effective(self.root)
        self.assertIsNone(view['roles'])
        self.assertIn('managed default model', view['problem'])
        self.assertNotIn('no-slash', view['problem'])
        self.assertNotIn(str(self.root), view['problem'])

    def test_a_v2_0_1_default_with_an_at_sign_is_shown_as_the_default_not_a_problem(self):
        # A managed default v2.0.1 ran (`provider/@cf/...`) is accepted by the runtime, so the view shows it as
        # the split model with the default source, the same value the generated config and the verifier use.
        config = self.root / 'state' / 'runtime' / 'config' / 'opencode.json'
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({'model': 'provider/@cf/meta/llama#high'}), encoding='utf-8')
        view = mgmt.omo_effective(self.root)
        self.assertIsNone(view['problem'])
        self.assertEqual(view['roles']['fixer']['model'], 'provider/@cf/meta/llama')
        self.assertEqual(view['roles']['fixer']['variant'], 'high')
        self.assertEqual(view['roles']['fixer']['source'], 'default')

    def test_an_unreadable_controller_database_is_a_problem_not_a_view_of_empty_rows(self):
        # Issue #346: a database the controller cannot read must not show every role as the managed default. A file
        # that is not a SQLite database is the deterministic fault (no load, no timing).
        db = self.root / 'state' / storage.DB_NAME
        db.parent.mkdir(parents=True, exist_ok=True)
        db.write_bytes(b'this is not a sqlite database' * 8)
        view = mgmt.omo_effective(self.root)
        self.assertIsNone(view['roles'], 'no roles are shown for a database that cannot be read')
        self.assertIn('could not be read from the controller database', view['problem'])
        self.assertNotIn(str(self.root), view['problem'], 'the problem names no absolute path')

    def test_an_unknown_mcp_name_is_warned_on_its_role_and_a_configured_server_is_not(self):
        # Issue #346: OMO drops a name it does not know without a word. The view names it on its role, against the
        # configured servers. A configured server no subagent names is not a warning (issue #352), and no view-wide
        # notice is returned.
        config = self.root / 'state' / 'runtime' / 'config' / 'opencode.json'
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({'mcp': {'servers': {'exa': {'type': 'remote', 'url': 'https://example.invalid'}}}}),
                          encoding='utf-8')
        self._save({'agents': {'explorer': {'mcps': ['exa', 'ghost']}}})
        view = mgmt.omo_effective(self.root)
        self.assertIsNone(view['problem'])
        self.assertIn('ghost is not a configured MCP server', view['roles']['explorer']['mcp_warning'])
        self.assertNotIn('exa', view['roles']['explorer']['mcp_warning'])
        self.assertIsNone(view['roles']['oracle']['mcp_warning'])
        self.assertNotIn('notice', view)
        self._save({'agents': {'explorer': {'mcps': ['ast_grep']}}})
        view = mgmt.omo_effective(self.root)
        self.assertIsNone(view['roles']['explorer']['mcp_warning'])
        self.assertNotIn('notice', view, 'an unnamed configured server is not warned about')

    def test_the_effective_view_is_the_generator_output_with_versions_and_no_secret(self):
        import agent_roles
        import omo_config
        db = self.root / 'state' / storage.DB_NAME
        storage.create_database(db, origin='fresh', now=1.0)
        store = storage.Store(db)
        self.addCleanup(store.close)
        with store.write() as tx:
            tx.set_role_model('oracle', 'openai/gpt-5', 'high')
        self._save({'agents': {'oracle': {'temperature': 0.3, 'mcps': ['exa']}},
                                               'disabled_skills': ['x']})
        view = mgmt.omo_effective(self.root)
        self.assertEqual(set(view['roles']), set(agent_roles.ROLES))
        self.assertEqual(view['roles']['oracle'], {'model': 'openai/gpt-5', 'variant': 'high', 'source': 'role',
                                                   'temperature': 0.3, 'skills': None,
                                                   'mcps': ['exa'], 'catalog_warning': None,
                                                   'mcp_warning': None})
        self.assertEqual(view['roles']['fixer']['source'], 'none', 'no row and no managed default')
        # Issue #346: a managed default `provider/model#variant` shows the split model and variant, as OpenCode splits it.
        config = self.root / 'state' / 'runtime' / 'config' / 'opencode.json'
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({'model': 'example-provider/default#high'}), encoding='utf-8')
        self.assertEqual(mgmt.omo_effective(self.root)['roles']['fixer'],
                         {'model': 'example-provider/default', 'variant': 'high', 'source': 'default',
                          'temperature': None, 'skills': None, 'mcps': None, 'catalog_warning': None,
                          'mcp_warning': None})
        self.assertEqual(mgmt.operator_settings_read(self.root)['settings']['disabled_skills'], ['x'],
                         'the global settings are the saved document, not a copy in the effective view')
        self.assertNotIn('globals', view)
        self.assertIsNone(view['problem'])
        self.assertIs(view['pending'], False, 'no runtime record: nothing is pending against a live server')
        text = json.dumps(view)
        self.assertNotIn('api_key', text.lower())
        self.assertEqual(set(view['versions']), {'opencode', 'oh-my-opencode-slim'})
        # The generator is the one the runtime writes from: the role's mcps match omo_config's own output.
        doc = omo_config.generated_doc({'oracle': {'model': 'openai/gpt-5', 'variant': 'high'}},
                                       {'agents': {'oracle': {'temperature': 0.3, 'mcps': ['exa']}},
                                        'disabled_skills': ['x']})
        self.assertEqual(view['roles']['oracle']['mcps'], doc['agents']['oracle'].get('mcps'))

    def test_a_stored_role_missing_from_the_catalog_is_warned_about_and_never_changed(self):
        db = self.root / 'state' / storage.DB_NAME
        storage.create_database(db, origin='fresh', now=1.0)
        store = storage.Store(db)
        self.addCleanup(store.close)
        with store.write() as tx:
            tx.set_role_model('oracle', 'openai/gone-model', 'high')
            tx.replace_model_catalog({('openai', 'kept'): {
                'provider': 'openai', 'id': 'kept', 'model_id': 'kept', 'name': 'kept', 'family': None,
                'limit': {'context': 1, 'input': None, 'output': 1}, 'capabilities': {}, 'variants': ['low'],
                'cost': None, 'status': 'active'}})
        before = db.read_bytes()
        view = mgmt.omo_effective(self.root)
        self.assertIn('not in the model catalog', view['roles']['oracle']['catalog_warning'])
        self.assertEqual(view['roles']['oracle']['model'], 'openai/gone-model', 'the stored model is shown, not swapped')
        self.assertIsNone(view['roles']['fixer']['catalog_warning'])
        self.assertEqual(db.read_bytes(), before, 'the warning path writes nothing')

    def test_an_invalid_operator_file_has_no_effective_view_only_its_reason(self):
        self.path.write_text('{"not_allowed": true}', encoding='utf-8')
        view = mgmt.omo_effective(self.root)
        self.assertIsNone(view['roles'])
        self.assertIn("'not_allowed'", view['problem'])

    def test_a_stale_revision_is_a_conflict_and_the_first_save_is_kept(self):
        # Two saves that read the same revision: the second is refused, so no update is lost.
        first = mgmt.operator_settings_read(self.root)['revision']
        mgmt.operator_settings_put(self.root, first, {'disabled_skills': ['a']})
        with self.assertRaises(mgmt.SettingsConflict):
            mgmt.operator_settings_put(self.root, first, {'disabled_skills': ['b']})
        self.assertEqual(mgmt.operator_settings_read(self.root)['settings'], {'disabled_skills': ['a']})

    def test_a_save_while_another_process_holds_the_onboarding_lock_is_busy_and_writes_nothing(self):
        # The revision check and the write run under the onboarding lock, so a second writer cannot interleave
        # between the check and the write. A child process holds the real flock; the save is refused, nothing written.
        import subprocess
        import sys
        revision = mgmt.operator_settings_read(self.root)['revision']
        import lifecycle
        lock = self.root / lifecycle.ONBOARDING_LOCK
        holder = subprocess.Popen(
            [sys.executable, '-c',
             'import fcntl, sys, time\n'
             'f = open(sys.argv[1], "a")\n'
             'fcntl.flock(f, fcntl.LOCK_EX)\n'
             'print("held", flush=True)\n'
             'sys.stdin.readline()\n',
             str(lock)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: holder.poll() is None and holder.kill())
        self.assertEqual(holder.stdout.readline().strip(), 'held')
        with self.assertRaises(mgmt.SettingsBusy):
            mgmt.operator_settings_put(self.root, revision, {'disabled_skills': ['late']})
        self.assertFalse(self.path.exists(), 'a refused save writes nothing')
        holder.stdin.write('\n')
        holder.stdin.close()
        self.assertEqual(holder.wait(timeout=30), 0, 'the holder releases the lock and exits')
        self.assertIsNone(mgmt.operator_settings_put(self.root, revision, {'disabled_skills': ['a']})['problem'])
        self.assertEqual(mgmt.operator_settings_read(self.root)['settings'], {'disabled_skills': ['a']})

    def test_a_stale_reset_is_a_conflict_and_removes_nothing(self):
        self._save({'disabled_skills': ['a']})
        stale = 'f' * 64
        with self.assertRaises(mgmt.SettingsConflict):
            mgmt.operator_settings_reset(self.root, stale)
        self.assertTrue(self.path.exists())

    def test_a_save_or_reset_without_a_revision_is_refused(self):
        with self.assertRaises(mgmt.SettingsError):
            mgmt.operator_settings_put(self.root, '', {'disabled_skills': ['a']})
        with self.assertRaises(mgmt.SettingsError):
            mgmt.operator_settings_reset(self.root, '')
        self.assertFalse(self.path.exists())

    def test_a_directory_at_the_path_is_reported_and_reset_removes_it_without_following(self):
        # An empty directory is reported as a problem (not read), and reset removes it with rmdir.
        self.path.mkdir()
        view = mgmt.operator_settings_read(self.root)
        self.assertIsNone(view['settings'])
        self.assertIn('a directory', view['problem'])
        self.assertNotIn(str(self.root), view['problem'])
        with self.assertRaises(mgmt.SettingsError):
            mgmt.operator_settings_put(self.root, view['revision'], {'disabled_skills': ['a']})
        self.assertTrue(self.path.is_dir(), 'a save over a directory writes nothing')
        after = mgmt.operator_settings_reset(self.root, view['revision'])
        self.assertFalse(self.path.exists(), 'reset removes the empty directory')
        self.assertIsNone(after['problem'])

    def test_a_non_empty_directory_is_never_recursed_and_the_reset_reports_the_failure(self):
        # A directory with content is not deleted by a reset; the failure is reported, not hidden.
        self.path.mkdir()
        (self.path / 'keep.txt').write_text('x', encoding='utf-8')
        view = mgmt.operator_settings_read(self.root)
        with self.assertRaises(mgmt.SettingsError) as caught:
            mgmt.operator_settings_reset(self.root, view['revision'])
        self.assertIn('could not be removed', caught.exception.detail)
        self.assertTrue((self.path / 'keep.txt').exists(), 'nothing inside the directory is removed')

    def test_a_symlink_at_the_path_is_removed_as_a_link_and_its_target_is_untouched(self):
        target = self.root / 'elsewhere.json'
        target.write_text('{}', encoding='utf-8')
        self.path.symlink_to(target)
        view = mgmt.operator_settings_read(self.root)
        self.assertIn('a symbolic link', view['problem'])
        mgmt.operator_settings_reset(self.root, view['revision'])
        self.assertFalse(self.path.is_symlink())
        self.assertTrue(target.exists(), 'the link target is never deleted')

    def test_a_fifo_at_the_path_is_reported_and_reset_removes_it(self):
        import os as _os
        _os.mkfifo(self.path)
        view = mgmt.operator_settings_read(self.root)
        self.assertIn('not a regular file', view['problem'])
        mgmt.operator_settings_reset(self.root, view['revision'])
        self.assertFalse(self.path.exists())

    def test_a_save_over_a_fifo_or_a_symlink_is_refused_as_a_mapped_error_and_nothing_is_opened(self):
        # A save never replaces or opens a FIFO or a link; only a reset removes them. The refusal is a SettingsError
        # (422 invalid_settings through public_error), and its text names no absolute path.
        import os as _os
        _os.mkfifo(self.path)
        revision = mgmt.operator_settings_read(self.root)['revision']
        with self.assertRaises(mgmt.SettingsError) as caught:
            mgmt.operator_settings_put(self.root, revision, {'disabled_skills': ['a']})
        self.assertEqual(mgmt.public_error(caught.exception)[1], 'invalid_settings')
        self.assertNotIn(str(self.root), caught.exception.detail)
        self.assertTrue(self.path.exists() and not self.path.is_file(), 'the FIFO is left in place')
        self.path.unlink()
        target = self.root / 'elsewhere.json'
        target.write_text('{}', encoding='utf-8')
        self.path.symlink_to(target)
        with self.assertRaises(mgmt.SettingsError):
            mgmt.operator_settings_put(self.root, mgmt.operator_settings_read(self.root)['revision'], {'disabled_skills': ['a']})
        self.assertTrue(self.path.is_symlink(), 'the link is left in place')
        self.assertEqual(target.read_text(encoding='utf-8'), '{}', 'the link target is never written')

    def test_a_save_is_pending_in_the_roles_digest_until_restart(self):
        db = self.root / 'state' / storage.DB_NAME
        storage.create_database(db, origin='fresh', now=1.0)
        rows_before = mgmt.roles_digest(self.root)
        self.assertIsNotNone(rows_before, 'the digest needs rows to fold the operator file into')
        self._save({'disabled_skills': ['x']})
        self.assertNotEqual(mgmt.roles_digest(self.root), rows_before)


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
        import lifecycle_base
        import lifecycle_service
        calls = self.calls

        def fake_systemctl(*verb, timeout=120, unit=lifecycle_service.UNIT):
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
             mock.patch.object(lifecycle_base, 'agent_markers', return_value=[]), \
             mock.patch.object(self.onboarding.lifecycle, 'controller_running', return_value=running), \
             mock.patch.object(self.onboarding.lifecycle, 'unit_state', lambda unit=lifecycle_service.UNIT: runtime), \
             mock.patch.object(self.onboarding.lifecycle, 'systemctl', fake_systemctl), \
             mock.patch.object(self.onboarding.lifecycle, 'verified', fake_verified), \
             mock.patch.object(self.onboarding.lifecycle, '_stop_after_drain', fake_stop_after_drain), \
             mock.patch.object(lifecycle_service, 'stop_service', lambda: calls.append(('stop_service',))), \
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
        record = _json.loads(self.record.read_text(encoding='utf-8'))
        self.assertEqual((record['status'], record['restarted']), ('applied', ['controller', 'runtime']))

    def test_stopped_controller_restarts_only_an_active_runtime(self):
        message = self.run_apply(running=False, runtime_active=True)
        self.assertIn('config applies at its next start', message)
        self.assertEqual(json.loads(self.record.read_text(encoding='utf-8'))['restarted'], ['runtime'])
        restarts = [c for c in self.calls if c[0] == 'systemctl' and c[1] == ('restart',)]
        self.assertEqual(len(restarts), 1)
        self.assertEqual(restarts[0][2], 'autocontroller-runtime.service')
        self.assertFalse([c for c in self.calls if c[0] in ('stop_after_drain', 'verified')],
                         'no drain, stop or controller start when the controller is not running')

    def test_a_controller_holding_its_lock_without_ready_json_is_drained_not_restarted(self):
        # Startup before ready.json exists or shutdown after it is removed: the controller process still holds
        # state/controller.lock. Apply must take the drain path, never restart the runtime directly.
        import fcntl
        lock = self.root / 'state' / 'controller.lock'
        lock.touch()
        holder = open(lock, 'a+')
        self.addCleanup(holder.close)
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertFalse((self.root / 'state' / 'ready.json').exists())
        self.run_apply(running=False, runtime_active=True)
        self.assertIn(('verified', True), self.calls)
        self.assertTrue([c for c in self.calls if c[0] == 'stop_after_drain'])
        self.assertFalse([c for c in self.calls if c[0] == 'systemctl'],
                         'no direct runtime restart while the controller process holds its lock')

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

        import lifecycle_base
        in_progress = {'schema': 1, 'status': 'applying', 'message': 'applying', 'at': 50.0}
        self.record.write_text(_json.dumps(in_progress), encoding='utf-8')

        @contextlib.contextmanager
        def refusing_operation(target):
            raise lifecycle.LifecycleError('lifecycle.lock is held by another operation')
            yield  # pragma: no cover

        with mock.patch.object(self.onboarding.lifecycle, 'operation', refusing_operation), \
             mock.patch.object(lifecycle_base, 'operation', refusing_operation), \
             mock.patch.object(self.onboarding, 'ROOT', self.root), \
             mock.patch.object(lifecycle_base, 'agent_markers', return_value=[]):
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

        import lifecycle_base

        @contextlib.contextmanager
        def operation_then_fail(target):
            yield

        def fail_under_lock(**kw):
            raise lifecycle.LifecycleError('drain timed out')

        with mock.patch.object(self.onboarding.lifecycle, 'operation', operation_then_fail), \
             mock.patch.object(lifecycle_base, 'operation', operation_then_fail), \
             mock.patch.object(self.onboarding, 'ROOT', self.root), \
             mock.patch.object(lifecycle_base, 'agent_markers', return_value=[]), \
             mock.patch.object(self.onboarding, '_apply_under_lock', side_effect=fail_under_lock):
            with self.assertRaisesRegex(lifecycle.LifecycleError, 'drain timed out'):
                self.onboarding.apply_action(yes=True, environ={}, clock=lambda: 100.0, sleep=lambda s: None)
        record = _json.loads(self.record.read_text(encoding='utf-8'))
        self.assertEqual(record['status'], 'failed')
        self.assertIn('drain timed out', record['message'])

    def test_apply_refuses_while_a_transition_is_pending_before_any_write_or_systemctl(self):
        # #127 R4 (G2): with a pending rollback/incoming, apply refuses inside the real lifecycle.operation (which holds
        # lifecycle.lock). The shared check ignores the lock reason, so the refusal names the transition and the recover
        # command, and nothing is written or stopped.
        import lifecycle
        import storage
        (self.root / storage.ROLLBACK_INCOMING).mkdir(parents=True)
        result = self.run_apply(running=True, runtime_active=True)
        self.assertIsInstance(result, lifecycle.LifecycleError)
        self.assertIn('rollback/incoming exists', str(result))
        self.assertIn('--recover', str(result), 'the message names the recover command')
        self.assertFalse(self.record.exists(), 'no apply.json is written while a transition is pending')
        self.assertEqual(self.calls, [], 'no systemctl, stop or health call may run')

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

    def test_stop_refusal_records_failed_with_the_lifecycle_message(self):
        # #338: apply no longer drains, so it has no drain timeout to fail on. A refusal from the stop itself is still
        # recorded as failed with its message, and the stop is asked for with no drain (timeout None).
        import json as _json
        import lifecycle
        result = self.run_apply(running=True, runtime_active=True,
                                drain_raises=lifecycle.LifecycleError('controller stop refused'))
        self.assertIsInstance(result, lifecycle.LifecycleError)
        self.assertIn(('stop_after_drain', None), self.calls, 'apply stops with no drain')
        record = _json.loads(self.record.read_text(encoding='utf-8'))
        self.assertEqual(record['status'], 'failed')
        self.assertIn('stop refused', record['message'])

    def test_busy_running_controller_is_stopped_at_once_without_a_drain_request(self):
        # #338 regression: the controller runs a session that never parks (its workers stay busy, so no drain.ready
        # would ever appear). Apply must stop it at once: no drain request is written, nothing waits for drain.ready,
        # and the stop is issued while the session is still busy.
        from unittest import mock
        import lifecycle_base
        import lifecycle_service
        state = self.root / 'state'
        (state / 'ready.json').write_text('{}', encoding='utf-8')
        busy = {'session_busy': True, 'stop_while_busy': False, 'drain_requests': 0, 'waits': 0}
        calls = []

        def fake_stop(units=None, before_runtime_stop=None):
            calls.append('stop')
            # The session never parks: it is busy when the stop is issued, and the stop does not wait for it.
            busy['stop_while_busy'] = busy['session_busy']

        def fake_drain(state_dir, **kw):  # must never run for a plain apply
            busy['drain_requests'] += 1
            raise AssertionError('apply must not request a drain')

        def fake_sleep(seconds):
            busy['waits'] += 1  # a wait that could only end with drain.ready: the test fails if one is ever taken

        runtime = {'ActiveState': 'active', 'SubState': 'running', 'MainPID': 1, 'NRestarts': 0}
        controller = {'ActiveState': 'active', 'SubState': 'running', 'MainPID': 2, 'NRestarts': 0}

        def unit_state(unit=lifecycle_service.UNIT, timeout=None):
            return controller if unit == lifecycle_service.UNIT else runtime

        with mock.patch.object(self.onboarding, 'ROOT', self.root), \
             mock.patch.object(lifecycle_base, 'agent_markers', return_value=[]), \
             mock.patch.object(self.onboarding.lifecycle, 'controller_running', return_value=True), \
             mock.patch.object(self.onboarding.lifecycle, 'controller_lock_held', return_value=False), \
             mock.patch.object(lifecycle_service, 'unit_state', unit_state), \
             mock.patch.object(lifecycle_service, 'stop_service', fake_stop), \
             mock.patch.object(lifecycle_service, 'start_service', lambda units=None: True), \
             mock.patch.object(lifecycle_service, 'drain', fake_drain), \
             mock.patch.object(self.onboarding.lifecycle, 'verified', lambda *a, **k: True), \
             mock.patch.object(lifecycle_service, '_forget_readiness', lambda t: None):
            message = self.onboarding.apply_action(yes=True, environ={}, clock=lambda: 100.0, sleep=fake_sleep)
        self.assertIn('restarted and verified', message)
        self.assertEqual(calls, ['stop'], 'the stop is issued once, with no drain in front of it')
        self.assertTrue(busy['stop_while_busy'], 'the stop starts while the session is still busy')
        self.assertEqual(busy['drain_requests'], 0)
        self.assertEqual(busy['waits'], 0, 'apply never waits for drain.ready')
        self.assertFalse((state / lifecycle_service.DRAIN_REQUEST).exists())

    def test_apply_record_is_private_and_schema_versioned(self):
        import stat
        self.run_apply(running=False, runtime_active=False)
        self.assertEqual(stat.S_IMODE(self.record.stat().st_mode), 0o600)
        import json as _json
        doc = _json.loads(self.record.read_text(encoding='utf-8'))
        self.assertEqual(set(doc), {'schema', 'status', 'message', 'at', 'restarted'})
        self.assertEqual(doc['schema'], 1)
        self.assertEqual(doc['restarted'], [], 'a stopped controller and an inactive runtime: nothing was restarted')



def _unit_absent_except_update(unit_base_none):
    """unit_state stand-in: the launch under test reads as None (as before), while the update unit reads as inactive.

    #127 slice 3: _transient_launch also reads the update unit (mutual exclusion), and an unreadable update-unit state
    now refuses (fail closed). Tests that model every unit as unreadable still need that unit answered as not loaded."""
    def read(unit, timeout=None):
        if unit == 'autocontroller-update.service':
            return {'ActiveState': 'inactive', 'SubState': 'dead', 'MainPID': 0, 'NRestarts': 0}
        return None
    return read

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

        with mock.patch.object(mgmt, 'unit_state', side_effect=_unit_absent_except_update(None)), \
             mock.patch.object(mgmt.subprocess, 'run', side_effect=timed_out):
            with self.assertRaises(mgmt.RuntimeUnavailable):
                mgmt.apply_launch(root)
        self.assertLessEqual(seen['timeout'], mgmt.WEB_BUDGET_SECONDS)
        self.assertGreater(seen['timeout'], 0)

    def test_the_post_failure_unit_read_uses_the_remaining_deadline_not_a_fresh_ten_seconds(self):
        # Item 2: after a failed systemd-run, the second unit_state read is bounded by what is left of the one deadline.
        from unittest import mock
        import subprocess
        root = Path(tempfile.mkdtemp(prefix='ac-apply-launch-'))
        self.addCleanup(shutil.rmtree, root, True)
        clock = [0.0]
        reads = []

        # Each read advances the fake clock by 9 s, so every read's timeout must be bounded by what was left when it was
        # made (never a fresh budget), with the 0.1 s floor in left() as the only allowance.
        budget_at_read = []

        def read(unit, timeout):
            budget_at_read.append(mgmt.WEB_BUDGET_SECONDS - clock[0])
            reads.append(timeout)
            clock[0] += 9.0
            if unit == 'autocontroller-update.service':  # #127 slice 3: the update unit is read too, and reads inactive
                return {'ActiveState': 'inactive', 'SubState': 'dead', 'MainPID': 0, 'NRestarts': 0}
            return None

        failed = subprocess.CompletedProcess(['systemd-run'], 1, '', 'refused')
        with mock.patch.object(mgmt, 'unit_state', side_effect=read), \
             mock.patch.object(mgmt.time, 'monotonic', side_effect=lambda: clock[0]), \
             mock.patch.object(mgmt.subprocess, 'run', return_value=failed):
            with self.assertRaises(mgmt.RuntimeUnavailable):
                mgmt._transient_launch(mgmt.APPLY_UNIT, ['true'], 'an apply', deadline=mgmt.WEB_BUDGET_SECONDS)
        # The apply-unit read, the update-unit read (#127 slice 3) and the post-failure read.
        self.assertEqual(len(reads), 3)
        # The timeline (budget 13 s, 9 s per read): read 1 at t=0 with 13 s left, its timeout is capped by UNIT_TIMEOUT
        # (10 s). Read 2 at t=9 with 4 s left. The failed systemd-run then runs at t=18, where nothing is left, so the
        # post-failure read gets the 0.1 s floor. Each read is checked against the budget left when it was made.
        for index, (timeout, left_then) in enumerate(zip(reads, budget_at_read, strict=True)):
            self.assertLessEqual(timeout, max(0.1, left_then) + 1e-6, f'read {index + 1} exceeded its remaining budget')
            self.assertGreater(timeout, 0, f'read {index + 1} has no time')
        self.assertAlmostEqual(reads[0], min(mgmt.UNIT_TIMEOUT, mgmt.WEB_BUDGET_SECONDS), places=6)
        self.assertAlmostEqual(reads[1], mgmt.WEB_BUDGET_SECONDS - 9.0, places=6)
        self.assertAlmostEqual(reads[2], 0.1, places=6)

    def test_missing_systemd_run_is_unavailable_not_a_crash(self):
        from unittest import mock
        root = Path(tempfile.mkdtemp(prefix='ac-apply-launch-'))
        self.addCleanup(shutil.rmtree, root, True)
        with mock.patch.object(mgmt, 'unit_state', side_effect=_unit_absent_except_update(None)), \
             mock.patch.object(mgmt.subprocess, 'run', side_effect=FileNotFoundError('systemd-run')):
            with self.assertRaises(mgmt.RuntimeUnavailable):
                mgmt.apply_launch(root)


class DiscoveryRedirectTests(unittest.TestCase):
    """Model discovery sends the key only to the configured host: a redirect is refused, never followed."""

    def test_a_redirect_is_refused_and_the_target_never_sees_the_key(self):
        import http.server
        import threading
        seen = []

        class Target(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.headers.get('Authorization'))
                self.send_response(200)
                self.send_header('Content-Length', '2')
                self.end_headers()
                self.wfile.write(b'{}')

            def log_message(self, *args):
                pass

        class Source(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header('Location', f'http://127.0.0.1:{target.server_address[1]}/v1/models')
                self.send_header('Content-Length', '0')
                self.end_headers()

            def log_message(self, *args):
                pass

        target = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Target)
        source = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Source)
        for server in (target, source):
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        root = Path(tempfile.mkdtemp(prefix='ac-redirect-'))
        self.addCleanup(shutil.rmtree, root, True)
        config = root / 'state' / 'runtime' / 'config'
        config.mkdir(parents=True, mode=0o700)
        base = f'http://127.0.0.1:{source.server_address[1]}/v1'
        doc = {'providers': {'local': {'name': 'Local', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                       'settings': {'baseURL': base, 'apiKey': 'sk-redirect-test'}}}}
        (config / 'opencode.json').write_text(json.dumps(doc), encoding='utf-8')
        with mock.patch.dict(os.environ, {'AUTOCONTROLLER_RUNTIME_STATE': str(root / 'state' / 'runtime')}):
            with self.assertRaises(mgmt.ProviderError) as refused:
                mgmt.provider_models_discover(root, 'local')
        self.assertIn('redirected', str(refused.exception))
        self.assertEqual(seen, [], 'the redirect target must never receive a request, so never the key')

    def test_a_stored_key_is_stripped_and_a_non_ascii_key_is_refused_without_echoing_it(self):
        import http.server
        import threading
        seen = []

        class Local(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.headers.get('Authorization'))
                self.send_response(200)
                self.send_header('Content-Length', '11')
                self.end_headers()
                self.wfile.write(b'{"data":[]}')

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Local)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        root = Path(tempfile.mkdtemp(prefix='ac-strip-'))
        self.addCleanup(shutil.rmtree, root, True)
        config = root / 'state' / 'runtime' / 'config'
        config.mkdir(parents=True, mode=0o700)
        base = f'http://127.0.0.1:{server.server_address[1]}/v1'

        def write_key(key):
            doc = {'providers': {'local': {'name': 'Local', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                           'settings': {'baseURL': base, 'apiKey': key}}}}
            (config / 'opencode.json').write_text(json.dumps(doc), encoding='utf-8')

        with mock.patch.dict(os.environ, {'AUTOCONTROLLER_RUNTIME_STATE': str(root / 'state' / 'runtime')}):
            write_key('abc\n')
            mgmt.provider_models_discover(root, 'local')
            self.assertEqual(seen, ['Bearer abc'], 'a pasted trailing newline is stripped before it is sent')

            secret = 'sk-\u20ac-secret'
            write_key(secret)
            with self.assertRaises(mgmt.ProviderError) as refused:
                mgmt.provider_models_discover(root, 'local')
        self.assertNotIn(secret, str(refused.exception))
        self.assertEqual(seen, ['Bearer abc'], 'a key that cannot be a header value is never sent')


class ProviderRedactionTests(unittest.TestCase):
    """Credential-named values never leave the config view, in camelCase, snake_case or header form."""

    def test_camel_snake_and_header_credential_names_are_redacted_and_restored(self):
        stored = {'x': {'settings': {'apiKey': 'sk-stored', 'api_key': 'sk-two', 'headers': {
            'Authorization': 'Bearer t', 'x-api-key': 'k3', 'X-Trace': 'visible'}}, 'name': 'Visible'}}
        view = mgmt.redact(stored)
        self.assertEqual(view['x']['settings']['apiKey'], mgmt.REDACTED)
        self.assertEqual(view['x']['settings']['api_key'], mgmt.REDACTED)
        self.assertEqual(view['x']['settings']['headers']['Authorization'], mgmt.REDACTED)
        self.assertEqual(view['x']['settings']['headers']['x-api-key'], mgmt.REDACTED)
        self.assertEqual(view['x']['settings']['headers']['X-Trace'], 'visible')
        self.assertEqual(view['x']['name'], 'Visible')
        restored = mgmt._restore(view, stored)
        self.assertEqual(restored, stored, 'placeholders must restore the stored values exactly')

    def test_an_object_valued_secret_round_trips_through_get_and_an_unchanged_put(self):
        stored = {'x': {'settings': {'apiKey': {'value': 'sk-object'}}}}
        view = mgmt.redact(stored)
        self.assertEqual(view['x']['settings']['apiKey'], {'value': mgmt.REDACTED})
        self.assertEqual(mgmt._restore(view, stored), stored)

    def test_a_placeholder_with_no_stored_value_is_refused(self):
        with self.assertRaises(mgmt.SettingsError):
            mgmt._restore({'x': {'apiKey': mgmt.REDACTED}}, {})

    def test_bare_and_lowercase_credential_names_are_redacted_but_ordinary_settings_stay_visible(self):
        secret_names = ['apikey', 'APIKEY', 'key', 'auth', 'bearer', 'token', 'password', 'PASSWORD', 'secret',
                        # the managed runtime's env rule, which the union keeps: a plural, a prefix, a substring
                        'credentials', 'secrets', 'passwd', 'api_tokens', 'refreshTokens', 'OPENAI_ORG']
        for name in secret_names:
            self.assertEqual(mgmt.redact({name: 'value'}), {name: mgmt.REDACTED}, name)
        # Accepted deviation (fail closed): a string-valued max_tokens or secretary is hidden, and its placeholder
        # restores the stored string on save. A numeric value is not a string, so redact leaves it visible.
        for name in ['max_tokens', 'maxTokens', 'secretary']:
            self.assertEqual(mgmt.redact({name: 'value'}), {name: mgmt.REDACTED}, name)
            self.assertEqual(mgmt.redact({name: 4096}), {name: 4096}, name)
        visible = ['keyboard', 'author', 'name']
        for name in visible:
            self.assertEqual(mgmt.redact({name: 'value'}), {name: 'value'}, name)
        # A baseURL is masked for userinfo, query and fragment at any depth; a plain one stays readable.
        self.assertEqual(mgmt.redact({'baseURL': 'https://h.example/v1'}), {'baseURL': 'https://h.example/v1'})
        self.assertEqual(mgmt.redact({'baseURL': 'https://u:p@h/v1?k=v#f'}), {'baseURL': 'https://********@h/v1?********#********'})
        self.assertEqual(mgmt.redact({'baseURL': ['https://u:p@h/v1']}), {'baseURL': '********'})
        # Credential objects keep their shape: every string leaf beneath a credential key is the placeholder.
        self.assertEqual(mgmt.redact({'apiKey': {'value': 'sk-nested', 'n': 3}}),
                         {'apiKey': {'value': mgmt.REDACTED, 'n': 3}})
        self.assertEqual(mgmt.redact({'Cookie': 'session=abc'}), {'Cookie': mgmt.REDACTED})
        self.assertEqual(mgmt.redact({'headers': {'Cookie': 'a=b', 'X-Trace': 'v'}}),
                         {'headers': {'Cookie': mgmt.REDACTED, 'X-Trace': 'v'}})
        self.assertEqual(mgmt.redact({'tls': {'passphrase': 'pp-secret'}}), {'tls': {'passphrase': mgmt.REDACTED}})
        # A TLS private key under settings.tls is hidden, and its placeholder restores on save.
        tls = {'settings': {'tls': {'key': 'PEM-SECRET', 'cert': 'public'}}}
        self.assertEqual(mgmt.redact(tls), {'settings': {'tls': {'key': mgmt.REDACTED, 'cert': 'public'}}})
        self.assertEqual(mgmt._restore(mgmt.redact(tls), tls), tls)
        self.assertEqual(mgmt.redact({'privateKey': 'x', 'pwd': 'x', 'bearer': 'x'}),
                         {'privateKey': mgmt.REDACTED, 'pwd': mgmt.REDACTED, 'bearer': mgmt.REDACTED})
        # The narrowed rule keeps these visible: no whole-word credential match, no env prefix.
        for name in ['keyLabel', 'authMode', 'cookie_dir', 'private_repos', 'keyboard', 'PRIVATE']:
            self.assertEqual(mgmt.redact({name: 'value'}), {name: 'value'}, name)


class ProviderReferenceTests(unittest.TestCase):
    """Removing a provider or model ids is refused while a role or the default model still names them."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='ac-provider-'))
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / 'state').mkdir(mode=0o700)
        storage.create_database(self.root / 'state' / storage.DB_NAME, origin='fresh', now=1.0)
        store = storage.Store(self.root / 'state' / storage.DB_NAME)
        try:
            with store.write() as tx:
                tx.set_role_model('oracle', 'example-provider/big', None)
        finally:
            store.close()

    def test_default_model_and_role_references_are_found_in_both_forms(self):
        doc = {'model': {'providerID': 'example-provider', 'modelID': 'small'}}
        self.assertEqual(mgmt._references(self.root, doc, 'example-provider', {'big'}), ['the oracle role'])
        self.assertIn('the default model setting', mgmt._references(self.root, doc, 'example-provider', {'small'}))
        self.assertEqual(mgmt._references(self.root, {'model': 'other/x'}, 'example-provider'), ['the oracle role'])

    def test_unreferenced_model_ids_can_be_removed(self):
        self.assertEqual(mgmt._references(self.root, {}, 'example-provider', {'unused'}), [])

    def test_the_release_decision_model_in_config_json_is_a_reference(self):
        (self.root / 'config.json').write_text(json.dumps({'release_decision_model': 'example-provider/small'}))
        self.assertIn('the release decision model setting',
                      mgmt._references(self.root, {}, 'example-provider', {'small'}))
        self.assertIn('the release decision model setting', mgmt._references(self.root, {}, 'example-provider'))
        self.assertEqual(mgmt._references(self.root, {}, 'example-provider', {'big'}), ['the oracle role'])

    def test_an_unreadable_config_json_refuses_the_removal(self):
        (self.root / 'config.json').write_text('{not json')
        with self.assertRaises(mgmt.ProviderRefusal):
            mgmt._references(self.root, {}, 'example-provider', {'unused'})

        # Nesting deep enough to exhaust the parser's recursion is a refusal too, never a 500.
        (self.root / 'config.json').write_text('[' * 100000 + ']' * 100000)
        with self.assertRaises(mgmt.ProviderRefusal):
            mgmt._references(self.root, {}, 'example-provider', {'unused'})

        # A symlinked config.json cannot be read as a regular file, so it refuses the same way.
        (self.root / 'config.json').unlink()
        target = self.root / 'elsewhere.json'
        target.write_text(json.dumps({'release_decision_model': 'example-provider/unused'}))
        (self.root / 'config.json').symlink_to(target)
        with self.assertRaises(mgmt.ProviderRefusal):
            mgmt._references(self.root, {}, 'example-provider', {'unused'})

        # A missing file names no reference, so the removal is allowed.
        (self.root / 'config.json').unlink()
        self.assertEqual(mgmt._references(self.root, {}, 'example-provider', {'unused'}), [])


class ProviderRuntimeFixture(unittest.TestCase):
    """Provider runtime fixtures: a temp runtime state dir, a stub for runtime_call and a config writer."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='ac-secret-'))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.config = self.root / 'state' / 'runtime' / 'config'
        self.config.mkdir(parents=True, mode=0o700)
        self.env = mock.patch.dict(os.environ, {'AUTOCONTROLLER_RUNTIME_STATE': str(self.root / 'state' / 'runtime')})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.calls = []
        self.catalog = {'groq': {'data': {'id': 'groq', 'connections': []}}}
        self.credentials = []  # the runtime's stored credential store: {'id', 'integrationID'} items

    def stub_runtime(self, install_root, method, path, body=None, timeout=None):
        """A stand-in for runtime_call: records credential deletes. `self.credentials` is the store (authoritative);
        `self.catalog` is the integration view, which may be cold (`catalog_cold` makes it 404)."""
        self.calls.append((method, path))
        if method == 'DELETE' and path.startswith('/api/credential/'):
            cid = path.rsplit('/', 1)[-1]
            self.credentials = [c for c in self.credentials if c['id'] != cid]
            return None
        if path == '/api/info':
            return {'version': 'stub'}  # the live runtime probe that every advanced-JSON write now needs
        if path == '/api/credential':
            return {'data': [dict(c, value={'type': 'key', 'key': 'stub-secret'}) for c in self.credentials]}
        if path == '/api/integration' and getattr(self, 'catalog_cold', False):
            raise mgmt.NotFound('catalog not ready')
        if path == '/api/integration':
            return {'data': [dict(v['data']) for v in self.catalog.values()]}
        if path.startswith('/api/integration/'):
            pid = path.rsplit('/', 1)[-1]
            if pid not in self.catalog:
                raise mgmt.NotFound('no such provider')
            return self.catalog[pid]
        raise mgmt.RuntimeUnavailable('stub has no answer for ' + path)

    def write_config(self, providers):
        path = self.config / 'opencode.json'
        path.write_text(json.dumps({'providers': providers}), encoding='utf-8')
        return path


class SessionScopeTests(unittest.TestCase):
    """Issue #125 slice A: a session is in scope only when its real directory is inside a configured project
    directory. Symlinks and `..` are resolved, `~` is expanded, and `/a/proj2` is never inside `/a/proj`."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix='ac-scope-unit-'))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.home = self.base / 'home'
        self.home.mkdir()
        self.env = mock.patch.dict(os.environ, {'HOME': str(self.home)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.proj = self.base / 'a' / 'proj'
        self.proj.mkdir(parents=True)
        (self.base / 'a' / 'proj2').mkdir()
        self.outside = self.base / 'outside'
        self.outside.mkdir()
        (self.proj / 'escape').symlink_to(self.outside)
        self.install = self.base / 'install'
        self.install.mkdir()
        self.write_projects([str(self.proj)])

    def write_projects(self, dirs):
        projects = [{'name': f'p{i}', 'repo': 'example-owner/p', 'directory': d, 'enabled': True}
                    for i, d in enumerate(dirs)]
        (self.install / 'config.json').write_text(json.dumps({'projects': projects}), encoding='utf-8')

    def test_scope_follows_symlinks_dotdot_prefixes_and_tilde(self):
        scope = lambda d: mgmt._in_scope(self.install, d)  # noqa: E731
        self.assertEqual(scope(str(self.proj / 'x')), 'p0')
        self.assertIsNone(scope(str(self.proj / 'escape' / 'x')), 'a symlink out of the project is out of scope')
        self.assertIsNone(scope(str(self.proj / '..' / '..' / 'outside')), '`..` cannot climb out of the project')
        self.assertEqual(scope(str(self.proj / 'sub' / '..' / 'x')), 'p0', '`..` that stays inside is in scope')
        self.assertIsNone(scope(str(self.base / 'a' / 'proj2')), 'a prefix collision is not containment')
        self.assertIsNone(scope('relative/path'), 'a relative session directory is out of scope')
        self.write_projects(['~/work'])
        (self.home / 'work').mkdir()
        self.assertEqual(scope(str(self.home / 'work' / 'x')), 'p0', 'a ~ project directory is expanded')
        self.assertIsNone(scope(str(self.home / 'workshop')), '~ expansion keeps the component boundary')


class SessionNormalizerTypeGuardTests(unittest.TestCase):
    """Issue #125 slice A, step 6: a non-string agent or type is unknown, never a TypeError from a membership test."""

    def test_non_string_agent_and_type_read_as_unknown(self):
        self.assertIsNone(mgmt._normalize_session({'agent': ['orchestrator']}, 'alpha')['role'])
        self.assertIsNone(mgmt._normalize_message({'type': {'x': 1}})['type'])


class SessionMessagePagingTests(unittest.TestCase):
    """Issue #289 slice 1: the newest page first, returned oldest first; an older page only with a cursor (no `order`
    beside it); a short page has no cursor; an oversized answer is retried with a smaller limit, same cursor."""

    SID = 'ses_abcdefgh1234'

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix='ac-page-'))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.project = self.base / 'proj'
        self.project.mkdir()
        (self.base / 'config.json').write_text(json.dumps({'projects': [
            {'name': 'alpha', 'repo': 'example-owner/alpha', 'directory': str(self.project), 'enabled': True}]}),
            encoding='utf-8')
        self.queries = []

    def runtime(self, rows, next_token='CUR-OLDER', too_large_above=None):
        def call(install_root, method, path, *, timeout=None, query=None, max_bytes=None, **_):
            if path == f'/api/session/{self.SID}':
                return {'data': {'id': self.SID, 'location': {'directory': str(self.project)}}}
            params = dict(p.split('=', 1) for p in (query or '').split('&') if '=' in p)
            self.queries.append(params)
            if too_large_above is not None and int(params['limit']) > too_large_above:
                raise mgmt.RuntimeAnswerTooLarge('runtime answer is too large')
            return {'data': rows[:int(params['limit'])], 'cursor': {'next': next_token if rows else None}}
        return call

    def page(self, rows, **kwargs):
        runtime_kwargs = {k: kwargs.pop(k) for k in ('next_token', 'too_large_above') if k in kwargs}
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.runtime(rows, **runtime_kwargs)), \
                mock.patch.object(mgmt, '_runtime_secrets', return_value=()):
            return mgmt.session_messages(self.base, self.SID, **kwargs)

    @staticmethod
    def user(n):
        return {'id': f'msg_{n:04d}', 'type': 'user', 'text': f'message {n}'}

    def test_a_live_message_on_the_newest_page_holds_back_its_token_but_an_interrupted_one_does_not(self):
        # Newest first. The live message (no completion, no later idle) is held back; the interrupted one (no completion,
        # followed by a newer idle record) is final, so its trailing text is returned whole.
        live = {'id': 'msg_live', 'type': 'assistant', 'time': {'created': 2},
                'content': [{'type': 'text', 'text': 'Key: sk-live-abcdef12'}]}
        idle = {'id': 'msg_idle', 'type': 'idle', 'outcome': 'interrupted'}
        interrupted = {'id': 'msg_cut', 'type': 'assistant', 'time': {'created': 1},
                       'content': [{'type': 'text', 'text': 'Key: sk-cut-abcdef12'}]}
        doc = self.page([live, idle, interrupted], limit=3)
        by_id = {item['id']: item for item in doc['items']}
        self.assertEqual(by_id['msg_live']['content'][0]['text'], 'Key: ',
                         'the live unfinished message on the newest page is held back')
        # Not live, so it is not held back: the token is not a partial stream, and it is redacted as any completed text.
        self.assertEqual(by_id['msg_cut']['content'][0]['text'], 'Key: ********',
                         'an unfinished message with a later idle record is not live: it is redacted, not held back')

    def test_an_older_page_never_holds_back_a_message_even_when_it_is_unfinished(self):
        unfinished = {'id': 'msg_old', 'type': 'assistant', 'time': {'created': 1},
                      'content': [{'type': 'text', 'text': 'Key: sk-old-abcdef12'}]}
        doc = self.page([unfinished], limit=1, cursor='CUR-OLDER')
        self.assertEqual(doc['items'][0]['content'][0]['text'], 'Key: ********',
                         'a message on an older page (a cursor was sent) is not live: never held back, and redacted')

    def test_first_page_is_the_newest_in_ascending_order_and_has_an_older_cursor(self):
        newest_first = [self.user(n) for n in (9, 8, 7)]  # the runtime's order=desc page
        doc = self.page(newest_first, limit=3)
        self.assertEqual(self.queries[-1]['order'], 'desc')
        self.assertNotIn('cursor', self.queries[-1])
        self.assertEqual([i['content'][0]['text'] for i in doc['items']], ['message 7', 'message 8', 'message 9'])
        self.assertEqual(doc['cursor'], 'CUR-OLDER')
        self.assertTrue(doc['truncated'])

    def test_older_page_sends_the_cursor_and_never_order(self):
        doc = self.page([self.user(3), self.user(2)], cursor='CUR-OLDER', limit=5)
        self.assertEqual(self.queries[-1], {'limit': '5', 'cursor': 'CUR-OLDER'})
        self.assertEqual([i['content'][0]['text'] for i in doc['items']], ['message 2', 'message 3'])

    def test_a_short_page_is_the_last_one_with_no_cursor(self):
        doc = self.page([self.user(1)], limit=5)
        self.assertIsNone(doc['cursor'])
        self.assertFalse(doc['truncated'])

    def test_a_full_page_at_the_oldest_message_still_has_a_cursor_the_next_page_resolves(self):
        # The runtime sets `next` on every non-empty page, so a full page is the only case that keeps the cursor.
        doc = self.page([self.user(2), self.user(1)], limit=2)
        self.assertEqual(doc['cursor'], 'CUR-OLDER')

    def test_an_oversized_answer_is_retried_with_a_smaller_limit_and_the_same_cursor(self):
        rows = [self.user(n) for n in range(10, 0, -1)]
        doc = self.page(rows, cursor='CUR-OLDER', limit=8, too_large_above=2)
        sent = [(q['limit'], q.get('cursor')) for q in self.queries]
        self.assertEqual(sent, [('8', 'CUR-OLDER'), ('4', 'CUR-OLDER'), ('2', 'CUR-OLDER')])
        self.assertEqual(len(doc['items']), 2)

    def test_a_single_row_too_large_is_refused_not_retried_forever(self):
        with self.assertRaises(mgmt.RuntimeAnswerTooLarge):
            self.page([self.user(1)], limit=1, too_large_above=0)
        self.assertEqual(len(self.queries), 1)

    def test_the_message_read_allows_a_page_larger_than_the_list_cap(self):
        seen = []

        def call(install_root, method, path, *, timeout=None, query=None, max_bytes=None, **_):
            if path == f'/api/session/{self.SID}':
                return {'data': {'id': self.SID, 'location': {'directory': str(self.project)}}}
            seen.append(max_bytes)
            return {'data': [], 'cursor': {'next': None}}
        with mock.patch.object(mgmt, 'runtime_call', side_effect=call), \
                mock.patch.object(mgmt, '_runtime_secrets', return_value=()):
            mgmt.session_messages(self.base, self.SID)
        self.assertEqual(seen, [mgmt.RUNTIME_MESSAGES_MAX_BYTES])
        self.assertGreater(mgmt.RUNTIME_MESSAGES_MAX_BYTES, mgmt.RUNTIME_MAX_BYTES)

    def test_limit_and_cursor_are_validated(self):
        with self.assertRaises(mgmt.ManagementError):
            self.page([], limit=0)
        with self.assertRaises(mgmt.ManagementError):
            self.page([], limit=mgmt.SESSION_MESSAGES_MAX + 1)
        with self.assertRaises(mgmt.ManagementError):
            self.page([], cursor='bad cursor!')


class SessionChildScopeTests(unittest.TestCase):
    """Issue #289 correction 1: a child session id reaches the API only when ONE `parentID` listing of this session, in
    this project, holds it. Any other id is null; a failed listing fails closed; no per-id lookup is made."""

    SID = 'ses_abcdefgh1234'

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix='ac-child-'))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.project = self.base / 'proj'
        self.project.mkdir()
        self.outside = self.base / 'elsewhere'
        self.outside.mkdir()
        (self.base / 'config.json').write_text(json.dumps({'projects': [
            {'name': 'alpha', 'repo': 'example-owner/alpha', 'directory': str(self.project), 'enabled': True}]}),
            encoding='utf-8')
        self.calls = []

    def page(self, messages, listing=None, listing_error=None):
        def call(install_root, method, path, *, timeout=None, query=None, max_bytes=None, **_):
            self.calls.append((path, query))
            if path == f'/api/session/{self.SID}':
                return {'data': {'id': self.SID, 'location': {'directory': str(self.project)}}}
            if path == '/api/session':
                if listing_error is not None:
                    raise listing_error
                return {'data': listing or []}
            return {'data': messages, 'cursor': {'next': None}}
        with mock.patch.object(mgmt, 'runtime_call', side_effect=call), \
                mock.patch.object(mgmt, '_runtime_secrets', return_value=()):
            return mgmt.session_messages(self.base, self.SID, limit=5)

    def child_message(self, *child_ids):
        return {'id': 'msg_1', 'type': 'assistant', 'time': {'completed': 1}, 'content': [
            {'type': 'tool', 'id': f'call_{i}', 'name': 'task',
             'state': {'status': 'completed', 'input': {}, 'metadata': {'sessionID': cid}}}
            for i, cid in enumerate(child_ids)]}

    def child_row(self, cid, directory=None, parent=None):
        return {'id': cid, 'parentID': parent or self.SID, 'location': {'directory': directory or str(self.project)}}

    @staticmethod
    def shown(doc):
        return [p['child_session_id'] for m in doc['items'] for p in m['content'] if p['type'] == 'tool']

    def listing_calls(self):
        return [query for path, query in self.calls if path == '/api/session']

    def test_a_child_listed_under_this_session_in_this_project_is_shown(self):
        doc = self.page([self.child_message('ses_childaaaa11')], listing=[self.child_row('ses_childaaaa11')])
        self.assertEqual(self.shown(doc), ['ses_childaaaa11'])

    def test_one_listing_serves_every_candidate_and_no_id_is_looked_up_alone(self):
        doc = self.page([self.child_message('ses_childaaaa11', 'ses_childbbbb22')],
                        listing=[self.child_row('ses_childaaaa11'), self.child_row('ses_childbbbb22')])
        self.assertEqual(self.shown(doc), ['ses_childaaaa11', 'ses_childbbbb22'])
        self.assertEqual(self.listing_calls(), [f'parentID={self.SID}&limit=200'])
        self.assertEqual([p for p, _ in self.calls if p.startswith('/api/session/ses_child')], [])

    def test_a_child_the_listing_does_not_hold_is_null(self):
        doc = self.page([self.child_message('ses_childaaaa11')], listing=[])
        self.assertEqual(self.shown(doc), [None])

    def test_a_listed_child_in_another_project_is_null(self):
        doc = self.page([self.child_message('ses_childaaaa11')],
                        listing=[self.child_row('ses_childaaaa11', str(self.outside))])
        self.assertEqual(self.shown(doc), [None])

    def test_a_listed_row_under_another_parent_is_null(self):
        doc = self.page([self.child_message('ses_childaaaa11')],
                        listing=[self.child_row('ses_childaaaa11', parent='ses_otherparent1')])
        self.assertEqual(self.shown(doc), [None])

    def test_a_failed_listing_fails_closed_and_the_messages_still_return(self):
        doc = self.page([self.child_message('ses_childaaaa11')], listing_error=mgmt.RuntimeUnavailable('down'))
        self.assertEqual(self.shown(doc), [None])
        self.assertEqual(len(doc['items']), 1)

    def test_no_listing_is_made_when_the_page_names_no_well_formed_child(self):
        doc = self.page([self.child_message('not-a-session')], listing=[])
        self.assertEqual(self.shown(doc), [None])
        self.assertEqual(self.listing_calls(), [])


class SessionMessageContentTests(unittest.TestCase):
    """Issue #289 slice 1: content caps, the tool part shape, redaction negatives and the streaming hold-back."""

    SECRET = 'sk-live-abcdef123456'

    def test_prose_and_reasoning_are_kept_whole_up_to_256_kib_and_tool_output_to_64_kib(self):
        prose = 'a' * (200 * 1024)
        doc = mgmt._normalize_message({'type': 'assistant', 'time': {'completed': 1},
                                       'content': [{'type': 'text', 'text': prose},
                                                   {'type': 'reasoning', 'text': 'r' * 100 * 1024, 'time': {'completed': 2}},
                                                   {'type': 'tool', 'id': 'call_1', 'name': 'shell',
                                                    'state': {'status': 'completed', 'input': {},
                                                              'content': [{'type': 'text', 'text': 'o' * 100 * 1024}]}}]})
        text, reasoning, tool = doc['content']
        self.assertEqual(text['text'], prose, 'a 200 KiB answer is not cut short')
        self.assertFalse(text['truncated'])
        self.assertEqual(len(reasoning['text']), 100 * 1024)
        self.assertTrue(reasoning['completed'])
        self.assertLessEqual(len(tool['output'].encode('utf-8')), mgmt.SESSION_TOOL_BYTES)
        self.assertTrue(tool['output_truncated'])
        huge = mgmt._normalize_message({'type': 'assistant', 'time': {'completed': 1},
                                        'content': [{'type': 'text', 'text': 'a' * (300 * 1024)}]})
        self.assertTrue(huge['content'][0]['truncated'])
        self.assertLessEqual(len(huge['content'][0]['text'].encode('utf-8')), mgmt.SESSION_TEXT_BYTES)

    def test_secrets_are_redacted_before_the_cap_and_never_leak_in_any_text_field(self):
        doc = mgmt._normalize_message({'type': 'user', 'text': f'use {self.SECRET} now',
                                       'files': [{'name': f'{self.SECRET}.txt'}]}, secrets=(self.SECRET,))
        self.assertNotIn(self.SECRET, json.dumps(doc))
        tool = mgmt._normalize_message({'type': 'assistant', 'time': {'completed': 1}, 'content': [{
            'type': 'tool', 'id': 'call_2', 'name': 'shell',
            'state': {'status': 'error', 'input': {'command': f'curl -H "Authorization: Bearer {self.SECRET}"'},
                      'error': {'message': f'failed with token={self.SECRET}'},
                      'metadata': {'files': [{'file': 'a.py', 'status': 'modified', 'additions': 1, 'deletions': 0,
                                              'patch': f'+TOKEN={self.SECRET}'}]}}}]}, secrets=(self.SECRET,))
        self.assertNotIn(self.SECRET, json.dumps(tool))

    def test_tool_part_keeps_id_status_exit_files_diffs_and_child_session_and_no_raw_metadata(self):
        part = mgmt._normalize_part({'type': 'tool', 'id': 'call_9', 'name': 'shell', 'state': {
            'status': 'completed', 'input': {'command': 'echo hi'}, 'content': [{'type': 'text', 'text': 'hi'},
                                                                                {'type': 'file', 'uri': 'u',
                                                                                 'mime': 'image/png', 'name': 'shot.png'}],
            'metadata': {'exit': 0, 'internal': 'do-not-pass', 'sessionID': 'ses_childabc123',
                         'files': [{'file': 'a.py', 'status': 'added', 'additions': 3, 'deletions': 0, 'patch': '@@',
                                    'extra': 'x'}]}}})
        self.assertEqual(part['id'], 'call_9')
        self.assertEqual(part['status'], 'completed')
        self.assertEqual(part['exit'], 0)
        self.assertEqual(part['files'], ['shot.png'])
        self.assertIsNone(part['child_session_id'], 'a named child is shown only when the parent listing verifies it')
        self.assertEqual(part['diffs'][0], {'file': 'a.py', 'status': 'added', 'additions': 3, 'deletions': 0,
                                            'patch': '@@', 'patch_truncated': False})
        self.assertNotIn('internal', json.dumps(part), 'raw metadata is never passed through')
        self.assertNotIn('extra', json.dumps(part))

    def test_a_tool_input_dict_with_more_than_100_keys_sets_input_truncated(self):
        part = mgmt._normalize_part({'type': 'tool', 'id': 'c', 'name': 'x', 'state': {
            'status': 'completed', 'input': {f'k{i}': i for i in range(150)}}})
        self.assertTrue(part['input_truncated'])
        self.assertEqual(len([k for k in part['input'] if k.startswith('k')]), 100)
        self.assertIn('(truncated)', part['input'])

    def test_a_long_tool_input_string_is_kept_up_to_64_kib_and_not_cut_at_4000_bytes(self):
        part = mgmt._normalize_part({'type': 'tool', 'id': 'c', 'name': 'write', 'state': {
            'status': 'completed', 'input': {'content': 'x' * 20000}}})
        self.assertEqual(len(part['input']['content']), 20000, 'tool input is not cut at the generic 4000-byte cap')
        huge = mgmt._normalize_part({'type': 'tool', 'id': 'c', 'name': 'write', 'state': {
            'status': 'completed', 'input': {'content': 'x' * (mgmt.SESSION_TOOL_BYTES + 100)}}})
        self.assertLessEqual(len(huge['input']['content'].encode('utf-8')), mgmt.SESSION_TOOL_BYTES)

    def test_a_streaming_tool_has_no_raw_input_and_an_invalid_child_id_is_dropped(self):
        part = mgmt._normalize_part({'type': 'tool', 'id': 'call_s', 'name': 'shell', 'state': {
            'status': 'streaming', 'input': '{"command": "echo hid',
            'metadata': {'sessionID': 'not-a-session'}}})
        self.assertEqual(part['status'], 'streaming')
        self.assertIsNone(part['input'], 'the raw streaming string is not exposed')
        self.assertIsNone(part['child_session_id'])

    def test_a_tool_status_outside_the_known_set_reads_as_unknown(self):
        part = mgmt._normalize_part({'type': 'tool', 'id': 'c', 'name': 'x', 'state': {'status': 'weird'}})
        self.assertIsNone(part['status'])

    def test_more_than_the_diff_bound_is_flagged(self):
        files = [{'file': f'f{i}.py', 'status': 'modified', 'additions': 1, 'deletions': 0, 'patch': '@@'}
                 for i in range(mgmt._DIFF_FILES_MAX + 5)]
        part = mgmt._normalize_part({'type': 'tool', 'id': 'c', 'name': 'patch',
                                     'state': {'status': 'completed', 'input': {}, 'metadata': {'files': files}}})
        self.assertEqual(len(part['diffs']), mgmt._DIFF_FILES_MAX)
        self.assertTrue(part['diffs_truncated'])

    def test_a_reasoning_part_without_time_completed_is_not_complete(self):
        self.assertFalse(mgmt._normalize_part({'type': 'reasoning', 'text': 'x', 'time': {'created': 1}})['completed'])
        self.assertTrue(mgmt._normalize_part({'type': 'reasoning', 'text': 'x', 'time': {'completed': 2}})['completed'])

    def test_a_live_assistant_text_holds_back_its_unfinished_token_and_keeps_prose(self):
        live = mgmt._normalize_message({'type': 'assistant', 'time': {'created': 1}, 'content': [
            {'type': 'text', 'text': 'Here is the key: sk-live-abcdef12'}]}, live_candidate=True)
        self.assertEqual(live['content'][0]['text'], 'Here is the key: ',
                         'the unfinished credential-shaped run is held back, the prose before it is kept')
        done = mgmt._normalize_message({'type': 'assistant', 'time': {'created': 1, 'completed': 2}, 'content': [
            {'type': 'text', 'text': 'Here is the key: sk-live-abcdef12'}]})
        self.assertEqual(done['content'][0]['text'], 'Here is the key: ********',
                         'a completed message is returned whole, with its credential redacted (never the raw token)')
        prose = mgmt._normalize_message({'type': 'assistant', 'time': {'created': 1}, 'content': [
            {'type': 'text', 'text': 'Grüße aus Köln, naïve café'}]})
        self.assertEqual(prose['content'][0]['text'], 'Grüße aus Köln, naïve café',
                         'non-ASCII prose is not held back wholesale')

    def test_an_unhashable_status_or_diff_status_reads_as_unknown_and_does_not_raise(self):
        part = mgmt._normalize_part({'type': 'tool', 'id': 'c', 'name': 'x', 'state': {
            'status': ['completed'], 'metadata': {'files': [{'file': 'a.py', 'status': {'k': 1}, 'patch': '@@'}]}}})
        self.assertIsNone(part['status'])
        self.assertIsNone(part['diffs'][0]['status'])

    def test_a_tool_input_cut_by_a_string_or_a_collection_sets_input_truncated(self):
        long_string = mgmt._normalize_part({'type': 'tool', 'id': 'c', 'name': 'write', 'state': {
            'status': 'completed', 'input': {'content': 'x' * (mgmt.SESSION_TOOL_BYTES + 1)}}})
        self.assertTrue(long_string['input_truncated'])
        long_list = mgmt._normalize_part({'type': 'tool', 'id': 'c', 'name': 'x', 'state': {
            'status': 'completed', 'input': {'items': list(range(150))}}})
        self.assertTrue(long_list['input_truncated'])
        small = mgmt._normalize_part({'type': 'tool', 'id': 'c', 'name': 'x', 'state': {
            'status': 'completed', 'input': {'command': 'ls', 'items': [1, 2]}}})
        self.assertFalse(small['input_truncated'])

    def test_a_finished_text_before_a_running_tool_keeps_its_last_word(self):
        doc = mgmt._normalize_message({'type': 'assistant', 'time': {'created': 1}, 'content': [
            {'type': 'text', 'text': 'I will check the repo status now'},
            {'type': 'tool', 'id': 'c', 'name': 'shell', 'state': {'status': 'running', 'input': {}}}]})
        self.assertEqual(doc['content'][0]['text'], 'I will check the repo status now',
                         'a text part that is not the last part is complete, so it is not held back')

    def test_a_live_unterminated_quoted_credential_is_held_back_from_its_key(self):
        doc = mgmt._normalize_message({'type': 'assistant', 'time': {'created': 1}, 'content': [
            {'type': 'text', 'text': 'Use password: "hunter'}]}, live_candidate=True)
        self.assertEqual(doc['content'][0]['text'], 'Use ', 'the key and the open quote are held back')
        closed = mgmt._normalize_message({'type': 'assistant', 'time': {'created': 1}, 'content': [
            {'type': 'text', 'text': 'Use password: "hunter2"'}]})
        self.assertNotIn('hunter2', json.dumps(closed))
        plain = mgmt._normalize_message({'type': 'assistant', 'time': {'created': 1}, 'content': [
            {'type': 'text', 'text': 'Set the title: "Hello there'}]}, live_candidate=True)
        self.assertEqual(plain['content'][0]['text'], 'Set the title: "Hello ',
                         'a non-credential key with an open quote is prose; only a trailing token word is held back')

    def test_an_open_quote_followed_by_a_newline_holds_the_rest_of_the_text_as_its_value(self):
        # `Token: "` with no closing quote is an unclosed value: it runs to the end of the text (fail closed), so the live
        # text from its key is held back, and a completed message masks everything after the key.
        prose = 'Token: "\nLong prose continues here with many more words and sentences, all of it ordinary text. '
        self.assertEqual(mgmt._hold_back_live(prose), '')
        doc = mgmt._normalize_message({'type': 'assistant', 'time': {'created': 1}, 'content': [
            {'type': 'text', 'text': prose}]})
        self.assertEqual(doc['content'][0]['text'], 'Token: ' + mgmt.REDACTED)
        # The same opener with no newline after it is still held from its key, as before.
        self.assertEqual(mgmt._hold_back_live('Token: "still typing'), '')

    def test_the_unterminated_quote_scan_is_linear_on_many_openers(self):
        started = time.monotonic()
        text = 'password: "' * 5000
        # Every opener but the last is closed by the next opener's quote, so no value is left open: nothing is held back.
        self.assertEqual(mgmt._hold_back_live(text), text)
        self.assertLess(time.monotonic() - started, 2.0)

    def test_the_hold_back_scan_is_linear_on_a_long_credential_run(self):
        started = time.monotonic()
        self.assertEqual(mgmt._hold_back_token('a' * 200000 + ' '), 'a' * 200000 + ' ')
        self.assertLess(time.monotonic() - started, 2.0)

    def test_the_activity_is_parsed_only_for_this_projects_guarded_title(self):
        self.assertEqual(mgmt._activity_view('alpha issue #7 [guard:1700000000-42]', 'alpha'),
                         {'kind': 'issue', 'number': 7})
        self.assertEqual(mgmt._activity_view('alpha selection #0 [guard:1700000000-42]', 'alpha'),
                         {'kind': 'selection', 'number': 0})
        self.assertEqual(mgmt._activity_view('alpha renovate #412 [guard:1-2]', 'alpha'),
                         {'kind': 'renovate', 'number': 412})
        self.assertIsNone(mgmt._activity_view('beta issue #7 [guard:1-2]', 'alpha'), 'another project is not this one')
        self.assertIsNone(mgmt._activity_view('alpha issue #7', 'alpha'), 'an unguarded title is not a controller run')
        self.assertIsNone(mgmt._activity_view('alpha.x issue #7 [guard:1-2]', 'alpha'))
        self.assertIsNone(mgmt._activity_view(None, 'alpha'))

    def test_transcript_types_pass_through_with_their_fields_and_unknown_types_stay_safe(self):
        idle = mgmt._normalize_message({'type': 'idle', 'outcome': 'failed',
                                        'error': {'type': 'provider.quota', 'status': 429, 'message': 'quota'}})
        self.assertEqual(idle['outcome'], 'failed')
        self.assertEqual(idle['error']['status'], 429)
        shell = mgmt._normalize_message({'type': 'shell', 'command': 'ls', 'status': 'exited', 'exit': 0,
                                         'output': {'output': 'a.txt', 'cursor': 5, 'size': 5, 'truncated': False}})
        self.assertEqual((shell['command'], shell['exit'], shell['content'][0]['text']), ('ls', 0, 'a.txt'))
        skill = mgmt._normalize_message({'type': 'skill', 'name': 'simplify', 'text': 'body', 'description': 'd'})
        self.assertEqual((skill['name'], skill['description']), ('simplify', 'd'))
        compaction = mgmt._normalize_message({'type': 'compaction', 'status': 'completed', 'reason': 'auto',
                                              'summary': 'summary text'})
        self.assertEqual((compaction['status'], compaction['content'][0]['text']), ('completed', 'summary text'))
        switched = mgmt._normalize_message({'type': 'agent-switched', 'agent': 'fixer', 'previous': 'orchestrator'})
        self.assertEqual(switched, {**switched, 'type': 'agent-switched', 'content': []})
        unknown = mgmt._normalize_message({'type': 'future-kind', 'text': 'secret payload'})
        self.assertIsNone(unknown['type'])
        self.assertEqual(unknown['content'], [])
        self.assertNotIn('secret payload', json.dumps(unknown))


class SessionTicketAndTaskNumberTests(unittest.TestCase):
    """Only an Issue session title carries a ticket number; a selection or Renovate title never does,
    and a selection checkpoint shows no number (never Issue #0)."""

    def session(self, title):
        return mgmt._normalize_session({'id': 'ses_x', 'title': title}, 'alpha')

    def test_issue_title_carries_its_ticket_number(self):
        self.assertEqual(self.session('alpha issue #7 [guard:1700000000-42]')['ticket'], 7)

    def test_renovate_title_carries_no_ticket_number(self):
        # A Renovate PR number is not an Issue ticket: shown as no ticket, never as the Issue it would be.
        self.assertIsNone(self.session('alpha renovate #412 [guard:1700000000-42]')['ticket'])

    def test_selection_title_carries_no_ticket_number(self):
        self.assertIsNone(self.session('alpha selection #0 [guard:1700000000-42]')['ticket'])
        self.assertIsNone(self.session('alpha selection [guard:1700000000-42]')['ticket'])

    def test_selection_checkpoint_task_view_has_no_number(self):
        view = mgmt._task_view({'kind': 'selection', 'number': 0, 'phase': 'selection', 'url': None})
        self.assertIsNone(view['number'])
        self.assertEqual(view['kind'], 'selection')
        view = mgmt._task_view({'kind': 'selection', 'number': None, 'phase': 'selection', 'url': None})
        self.assertIsNone(view['number'])

    def test_the_session_view_carries_the_activity_of_its_own_project_only(self):
        """Issue #289: `activity` is parsed from this project's guarded title; `ticket` stays Issue-only."""
        view = mgmt._normalize_session({'id': 'ses_x', 'title': 'alpha selection #0 [guard:1-2]'}, 'alpha')
        self.assertEqual(view['activity'], {'kind': 'selection', 'number': 0})
        self.assertIsNone(view['ticket'], 'a selection is not an Issue ticket')
        other = mgmt._normalize_session({'id': 'ses_x', 'title': 'beta issue #7 [guard:1-2]'}, 'alpha')
        self.assertIsNone(other['activity'])

    def test_issue_task_view_keeps_its_number(self):
        self.assertEqual(mgmt._task_view({'kind': 'issue', 'number': 5, 'phase': 'code', 'url': None})['number'], 5)


class JournalReadBoundsTests(unittest.TestCase):
    """Issue #125 slice A, N4: a journal read that stays silent past its deadline is killed and reported as unavailable,
    never an empty success. A real journal is never read: the argv is a local sleeping script."""

    def test_a_silent_journal_past_the_deadline_is_killed_and_reported_unavailable(self):
        sleeper = Path(tempfile.mkdtemp(prefix='ac-journal-sleep-'))
        self.addCleanup(shutil.rmtree, sleeper, True)
        script = sleeper / 'slow.py'
        script.write_text('import time\ntime.sleep(30)\n', encoding='utf-8')
        with mock.patch.object(mgmt, 'LOG_TIMEOUT', 0.5):
            started = time.monotonic()
            entries, problem = mgmt._run_journal([sys.executable, str(script)])
        self.assertLess(time.monotonic() - started, 10, 'the deadline is enforced, not the child sleep')
        self.assertIsNone(entries)
        self.assertEqual(problem, 'journal read timed out')


    def test_a_child_that_floods_past_the_byte_cap_is_killed_and_reported_too_large(self):
        flooder = Path(tempfile.mkdtemp(prefix='ac-journal-flood-'))
        self.addCleanup(shutil.rmtree, flooder, True)
        script = flooder / 'flood.py'
        script.write_text("import sys\nwhile True:\n    sys.stdout.write('x' * 65536)\n    sys.stdout.flush()\n",
                          encoding='utf-8')
        with mock.patch.object(mgmt, 'LOG_STDOUT_BYTES', 256 * 1024):
            started = time.monotonic()
            entries, problem = mgmt._run_journal([sys.executable, str(script)])
        self.assertLess(time.monotonic() - started, 10, 'the flood is cut off at the cap, not read to the end')
        self.assertIsNone(entries, 'an over-cap read is never an empty success')
        self.assertEqual(problem, 'journal output too large')


class LogWalkDeadlineTests(unittest.TestCase):
    """N1: one deadline for the whole log walk. After one good batch, running out of time returns what there is with
    `truncated` and honest cursors, never `available: false`. Deterministic: the journal and the clock are patched."""

    def test_a_walk_that_runs_out_of_time_keeps_its_good_batches(self):
        install = Path(tempfile.mkdtemp(prefix='ac-walk-deadline-'))
        self.addCleanup(shutil.rmtree, install, True)
        # Matches are sparse (every 50th row), so the first batch cannot fill `limit`: a walk that is allowed to go on
        # would read a second batch, which the spent deadline must forbid.
        rows = [{'MESSAGE': f'controller {"ERROR" if i % 50 == 0 else "INFO"} line {i}', 'PRIORITY': '6',
                 '_SYSTEMD_USER_UNIT': 'autocontroller.service', '__CURSOR': f's=1;i={i}', '__REALTIME_TIMESTAMP': str(i)}
                for i in range(300, 0, -1)]
        now = [0.0]
        calls = []

        def journal(argv, *, timeout=None):
            calls.append(timeout)
            now[0] += 13.0  # the first batch takes the whole walk budget
            cursor = next((a.split('=', 1)[1] for a in argv if a.startswith('--cursor=')), None)
            start = 0 if cursor is None else next(i for i, r in enumerate(rows) if r['__CURSOR'] == cursor)
            return rows[start:start + 201], None

        with mock.patch.object(mgmt, '_run_journal', side_effect=journal), \
                mock.patch.object(mgmt, '_runtime_secrets', return_value=[]), \
                mock.patch.object(mgmt, '_project_entry', return_value={'name': 'alpha'}), \
                mock.patch.object(mgmt.time, 'monotonic', side_effect=lambda: now[0]):
            doc = mgmt.logs_read(install, sources=['controller'], severity='err', limit=8)
        self.assertTrue(doc['available'], 'a walk that ran out of time after a good batch is not unavailable')
        self.assertTrue(doc['truncated'], 'more rows may exist beyond the walk')
        self.assertEqual([i['cursor'] for i in doc['items']], [f's=1;i={i}' for i in (300, 250, 200, 150, 100)],
                         'the matches already read in the good batch are returned')
        self.assertEqual(doc['newest'], 's=1;i=300')
        self.assertEqual(doc['older'], 's=1;i=100', 'the oldest row the good batch examined (the last row of its 201)')
        self.assertEqual(len(calls), 1, 'no second batch starts once the walk deadline has passed')
        self.assertLessEqual(calls[0], mgmt.LOG_TIMEOUT, 'each batch gets at most the per-call timeout')

    def test_a_later_batch_that_fails_keeps_the_good_items_as_truncated_not_unavailable(self):
        """N5: the first batch reads fine; the second fails (journal error). The walk keeps what it has, truncated, and
        reports the response as available. Only a failure of the first batch makes the response unavailable."""
        install = Path(tempfile.mkdtemp(prefix='ac-walk-later-'))
        self.addCleanup(shutil.rmtree, install, True)
        rows = [{'MESSAGE': f'controller {"ERROR" if i % 50 == 0 else "INFO"} line {i}', 'PRIORITY': '6',
                 '_SYSTEMD_USER_UNIT': 'autocontroller.service', '__CURSOR': f's=1;i={i}', '__REALTIME_TIMESTAMP': str(i)}
                for i in range(300, 0, -1)]
        calls = []

        def journal(argv, *, timeout=None):
            calls.append(argv)
            if len(calls) > 1:
                return None, 'journal read timed out'
            return rows[:201], None

        with mock.patch.object(mgmt, '_run_journal', side_effect=journal), \
                mock.patch.object(mgmt, '_runtime_secrets', return_value=[]), \
                mock.patch.object(mgmt, '_project_entry', return_value={'name': 'alpha'}):
            doc = mgmt.logs_read(install, sources=['controller'], severity='err', limit=8)
        self.assertEqual(len(calls), 2, 'the walk tried a second batch after the first one was good')
        self.assertTrue(doc['available'], 'a later batch that fails does not hide the good items')
        self.assertTrue(doc['truncated'])
        self.assertEqual([i['cursor'] for i in doc['items']], [f's=1;i={i}' for i in (300, 250, 200, 150, 100)])


class TroubleshootingBudgetTests(unittest.TestCase):
    """NB3: the whole troubleshooting document has one deadline. A section that cannot start before it is skipped
    (reported, never waited for), and a timeout-taking helper gets the time left, not its own full timeout."""

    def test_sections_after_the_deadline_are_skipped_and_the_probe_gets_the_time_left(self):
        install = Path(tempfile.mkdtemp(prefix='ac-trouble-'))
        self.addCleanup(shutil.rmtree, install, True)
        now = [0.0]  # the fake monotonic clock: only the sections below move it
        seen = {}

        def status(root, when, probe_deadline=None):
            now[0] = 11.9  # 0.1 s of the 12 s budget left for the sections that follow
            return {'state': 'ok'}

        def probe(root, *, timeout):
            seen['timeout'] = timeout
            now[0] = 12.5  # the probe runs out the budget, so the sections after it are skipped
            raise mgmt.RuntimeUnavailable('runtime down')

        with mock.patch.object(mgmt, 'status', side_effect=status), \
                mock.patch.object(mgmt, 'engram', return_value={'state': 'ok'}), \
                mock.patch('managed_runtime.load_lock', return_value={'components': {}}), \
                mock.patch.object(mgmt, '_runtime_secrets', return_value=[]), \
                mock.patch.object(mgmt, 'runtime_probe', side_effect=probe), \
                mock.patch.object(mgmt, 'logs_read', return_value={'available': False, 'reason': 'x', 'items': [],
                                                                  'truncated': False}) as logs, \
                mock.patch.object(mgmt, 'unit_state', return_value={'ActiveState': 'inactive'}), \
                mock.patch.object(mgmt, 'projects', return_value=[]):
            doc = mgmt.troubleshooting(install, now=0.0, clock=lambda: now[0])
        self.assertAlmostEqual(seen['timeout'], 0.1, places=2, msg='the probe gets the time left, not RUNTIME_TIMEOUT')
        self.assertEqual(doc['status'], {'state': 'ok'})
        self.assertEqual(doc['controller'], {'state': 'unknown', 'reason': 'skipped: troubleshooting time budget exhausted'})
        self.assertEqual(doc['projects'], {'state': 'unknown', 'reason': 'skipped: troubleshooting time budget exhausted'})
        self.assertEqual(logs.call_count, 0, 'the logs section starts after the budget is spent, so it is skipped')

    def test_the_logs_section_gets_the_budget_left_at_its_start(self):
        """N5: troubleshooting hands logs_read the time it has left (its remaining budget), not the full walk budget."""
        install = Path(tempfile.mkdtemp(prefix='ac-trouble-logs-'))
        self.addCleanup(shutil.rmtree, install, True)
        now = [0.0]

        def status(root, when, probe_deadline=None):
            now[0] = 5.0  # 7 s of the 12 s budget left when the logs section starts
            return {'state': 'ok'}

        with mock.patch.object(mgmt, 'status', side_effect=status), \
                mock.patch.object(mgmt, 'engram', return_value={'state': 'ok'}), \
                mock.patch('managed_runtime.load_lock', return_value={'components': {}}), \
                mock.patch.object(mgmt, '_runtime_secrets', return_value=[]), \
                mock.patch.object(mgmt, 'runtime_probe', return_value={'state': 'ok'}), \
                mock.patch.object(mgmt, 'logs_read', return_value={'available': True, 'reason': None, 'items': [],
                                                                  'truncated': False}) as logs, \
                mock.patch.object(mgmt, 'unit_state', return_value={'ActiveState': 'inactive'}), \
                mock.patch.object(mgmt, 'projects', return_value=[]):
            mgmt.troubleshooting(install, now=0.0, clock=lambda: now[0])
        self.assertEqual(logs.call_count, 1)
        self.assertAlmostEqual(logs.call_args.kwargs['budget'], 7.0, places=2,
                               msg='the logs walk is given the 7 s left, not its own 12 s')


class TroubleshootingProbeDeadlineTests(unittest.TestCase):
    """#330 review: status, projects and every project's diagnostics share ONE probe deadline, capped by the page's
    remaining budget. A hung runtime cannot make each project take its own probe budget past the page's 15 s abort."""

    def test_one_probe_deadline_is_shared_and_capped_by_the_page_budget(self):
        install = Path(tempfile.mkdtemp(prefix='ac-trouble-probe-'))
        self.addCleanup(shutil.rmtree, install, True)
        now = [0.0]
        seen = {'status': None, 'projects': None, 'diagnostics': []}

        def status(root, when, probe_deadline=None):
            seen['status'] = probe_deadline
            return {'state': 'ok'}

        def projects(root, when, deadline=None):
            seen['projects'] = deadline
            return [{'name': 'alpha', 'state': 'UNVERIFIED'}, {'name': 'beta', 'state': 'UNVERIFIED'}]

        def diagnostics(root, name, when, deadline=None):
            seen['diagnostics'].append(deadline)
            return {'recovery_request': {'pending': False, 'latest_result': None}}

        def clock():
            return now[0]

        with mock.patch.object(mgmt, 'status', side_effect=status), \
                mock.patch.object(mgmt, 'engram', return_value={'state': 'ok'}), \
                mock.patch('managed_runtime.load_lock', return_value={'components': {}}), \
                mock.patch.object(mgmt, '_runtime_secrets', return_value=[]), \
                mock.patch.object(mgmt, 'runtime_probe', return_value={'version': 'x', 'live': True}), \
                mock.patch.object(mgmt, 'logs_read', return_value={'available': True, 'reason': None, 'items': [],
                                                                  'truncated': False}), \
                mock.patch.object(mgmt, 'unit_state', return_value={'ActiveState': 'inactive'}), \
                mock.patch.object(mgmt, 'projects', side_effect=projects), \
                mock.patch.object(mgmt, 'project_diagnostics', side_effect=diagnostics):
            before = time.monotonic()
            mgmt.troubleshooting(install, now=0.0, clock=clock)
        # One deadline: the same instant reaches status, projects and every project's diagnostics.
        self.assertIsNotNone(seen['status'])
        self.assertEqual(seen['status'], seen['projects'])
        self.assertEqual(seen['diagnostics'], [seen['status'], seen['status']])
        # Capped by the page budget (12 s at the start), and no more than the 8 s probe budget from the start.
        self.assertLessEqual(seen['status'] - before, 8.5)

    def test_the_shared_deadline_never_runs_past_the_page_budget(self):
        install = Path(tempfile.mkdtemp(prefix='ac-trouble-cap-'))
        self.addCleanup(shutil.rmtree, install, True)
        now = [0.0]
        seen = {}

        def status(root, when, probe_deadline=None):
            seen['status'] = probe_deadline
            now[0] = 11.0  # the page has 1 s left when the rest of the document starts
            return {'state': 'ok'}

        def clock():
            return now[0]

        with mock.patch.object(mgmt, 'status', side_effect=status), \
                mock.patch.object(mgmt, 'engram', return_value={'state': 'ok'}), \
                mock.patch('managed_runtime.load_lock', return_value={'components': {}}), \
                mock.patch.object(mgmt, '_runtime_secrets', return_value=[]), \
                mock.patch.object(mgmt, 'runtime_probe', return_value={'version': 'x', 'live': True}), \
                mock.patch.object(mgmt, 'logs_read', return_value={'available': True, 'reason': None, 'items': [],
                                                                  'truncated': False}), \
                mock.patch.object(mgmt, 'unit_state', return_value={'ActiveState': 'inactive'}), \
                mock.patch.object(mgmt, 'projects', return_value=[]):
            before = time.monotonic()
            mgmt.troubleshooting(install, now=0.0, clock=clock)
        # The probe deadline is at most the remaining 12 s page budget from the start, never the full 8 s plus more.
        self.assertLessEqual(seen['status'] - before, 12.5)


class SessionAssociationTests(unittest.TestCase):
    """Issue #125 slice A, step 5: a session is the controller's root when its title ticket matches the checkpoint, or
    its marker names it; an unreadable store is `unknown`, never `other`."""

    def test_controller_root_is_matched_by_ticket_and_an_unreadable_store_is_unknown(self):
        install = Path(tempfile.mkdtemp(prefix='ac-assoc-'))
        self.addCleanup(shutil.rmtree, install, True)
        checkpoint = {'kind': 'issue', 'number': 125, 'pr_number': 220}
        store = mock.Mock()
        store.load_checkpoint.return_value = checkpoint
        store.load_marker.return_value = None
        root_title = 'alpha issue #125 [guard:1700000000-42]'
        with mock.patch.object(mgmt, '_open_store', return_value=(store, None)):
            self.assertEqual(mgmt._association(install, 'alpha', 'ses_root00000001', root_title),
                             {'state': 'controller', 'pr_number': 220})
            self.assertEqual(mgmt._association(install, 'alpha', 'ses_other0000002', 'alpha issue #7 [guard:1-2]'),
                             {'state': 'other', 'pr_number': 220})
            self.assertEqual(mgmt._association(install, 'alpha', 'ses_other0000003', 'alpha issue #125'),
                             {'state': 'other', 'pr_number': 220}, 'an unguarded title is not the controller root')
            self.assertEqual(mgmt._association(install, 'alpha', 'ses_other0000004', 'beta issue #125 [guard:1-2]'),
                             {'state': 'other', 'pr_number': 220}, 'another project with the same number is not the root')
            self.assertEqual(mgmt._association(install, 'alpha', 'ses_other0000005', 'alpha pr #125 [guard:1-2]'),
                             {'state': 'other', 'pr_number': 220}, 'a different kind is not the root')
            self.assertEqual(mgmt._association(install, 'alpha', 'ses_other0000006', 'controller alpha issue #125 [guard:1-2]'),
                             {'state': 'other', 'pr_number': 220}, 'a wrong project prefix is not the root')
        with mock.patch.object(mgmt, '_open_store', return_value=(None, 'unreadable')):
            self.assertEqual(mgmt._association(install, 'alpha', 'ses_root00000001', root_title),
                             {'state': 'unknown', 'pr_number': None}, 'an unreadable store is never reported as other')
        failing = mock.Mock()
        failing.load_checkpoint.return_value = checkpoint
        failing.load_marker.side_effect = sqlite3.DatabaseError('corrupt marker row')
        with mock.patch.object(mgmt, '_open_store', return_value=(failing, None)):
            self.assertEqual(mgmt._association(install, 'alpha', 'ses_other0000002', 'alpha issue #7 [guard:1-2]'),
                             {'state': 'unknown', 'pr_number': None}, 'a failed marker read is unknown, not other')

    def test_detail_walks_every_level_and_is_bounded_and_cycle_safe(self):
        """The child tree is a bounded breadth-first walk: a grandchild appears with its parent_id, the descendant cap
        and the depth cap set children_truncated, and a cycle in the runtime's parent links terminates."""
        base = Path(tempfile.mkdtemp(prefix='ac-walk-'))
        self.addCleanup(shutil.rmtree, base, True)
        project_dir = base / 'proj'
        project_dir.mkdir()
        install = base / 'install'
        install.mkdir()
        (install / 'config.json').write_text(json.dumps({'projects': [
            {'name': 'alpha', 'repo': 'example-owner/alpha', 'directory': str(project_dir), 'enabled': True}]}),
            encoding='utf-8')
        inside = str(project_dir / 'work')
        outside = str(base / 'elsewhere')

        def envelope(sid, parent, directory=inside):
            return {'id': sid, 'parentID': parent, 'agent': 'fixer', 'title': sid, 'location': {'directory': directory}}

        tree = {
            'ses_root00000001': [envelope('ses_child0000001', 'ses_root00000001'),
                                 envelope('ses_stray0000001', 'ses_root00000001', outside)],
            'ses_child0000001': [envelope('ses_grand0000001', 'ses_child0000001'),
                                 # A cycle back to the root and a repeat of a seen ID must not loop or duplicate.
                                 envelope('ses_root00000001', 'ses_child0000001'),
                                 envelope('ses_grand0000001', 'ses_child0000001')],
            'ses_grand0000001': [envelope('ses_child0000001', 'ses_grand0000001')],
        }
        root = envelope('ses_root00000001', None)

        def runtime(install_root, method, path, *, timeout=None, query=None):
            if path == '/api/session/ses_root00000001':
                return {'data': root}
            params = dict(p.split('=') for p in (query or '').split('&') if '=' in p)
            return {'data': tree.get(params.get('parentID'), [])}

        with mock.patch.object(mgmt, 'runtime_call', side_effect=runtime), \
                mock.patch.object(mgmt, '_association', return_value={'state': 'other', 'pr_number': None}):
            detail = mgmt.session_detail(install, 'ses_root00000001')
            ids = [c['id'] for c in detail['children']]
            self.assertEqual(ids, ['ses_child0000001', 'ses_grand0000001'], 'the grandchild appears, once, in walk order')
            self.assertEqual({c['id']: c['parent_id'] for c in detail['children']},
                             {'ses_child0000001': 'ses_root00000001', 'ses_grand0000001': 'ses_child0000001'})
            self.assertFalse(detail['children_truncated'], 'a complete, bounded tree is not truncated')

            # A descendant cap: with SESSION_CHILD_MAX below the tree size, the walk stops and says so.
            with mock.patch.object(mgmt, 'SESSION_CHILD_MAX', 1):
                capped = mgmt.session_detail(install, 'ses_root00000001')
            self.assertEqual(len(capped['children']), 1)
            self.assertTrue(capped['children_truncated'])

            # A depth cap: a chain deeper than SESSION_DEPTH_MAX is cut and flagged.
            chain = {'ses_root00000001': [envelope('ses_d1xxxxxxxx', 'ses_root00000001')]}
            for level in range(1, 8):
                parent = f'ses_d{level}xxxxxxxx'
                child = f'ses_d{level + 1}xxxxxxxx'
                chain[parent] = [envelope(child, parent)]
            tree.clear()
            tree.update(chain)
            with mock.patch.object(mgmt, 'SESSION_DEPTH_MAX', 3):
                deep = mgmt.session_detail(install, 'ses_root00000001')
            self.assertEqual(len(deep['children']), 3, 'three levels are shown')
            self.assertTrue(deep['children_truncated'], 'the cut below the depth cap is visible')

    def test_detail_survives_a_failed_child_listing_and_reports_budget_and_dropped_rows_as_truncated(self):
        """A child listing that fails (NotFound or ProviderError) skips that node: the parent detail still returns, is
        never a 404, and is flagged truncated. An exhausted wall-clock budget stops the walk and is flagged. A row listed
        under a parent it does not name is dropped and flagged. Out-of-scope rows stay silently dropped."""
        base = Path(tempfile.mkdtemp(prefix='ac-walk-fail-'))
        self.addCleanup(shutil.rmtree, base, True)
        project_dir = base / 'proj'
        project_dir.mkdir()
        install = base / 'install'
        install.mkdir()
        (install / 'config.json').write_text(json.dumps({'projects': [
            {'name': 'alpha', 'repo': 'example-owner/alpha', 'directory': str(project_dir), 'enabled': True}]}),
            encoding='utf-8')
        inside = str(project_dir / 'work')

        def envelope(sid, parent, directory=inside):
            return {'id': sid, 'parentID': parent, 'agent': 'fixer', 'title': sid, 'location': {'directory': directory}}

        root = envelope('ses_root00000001', None)
        tree = {
            'ses_root00000001': [envelope('ses_ok000000001', 'ses_root00000001'),
                                 envelope('ses_gone00000001', 'ses_root00000001'),
                                 envelope('ses_bad000000001', 'ses_root00000001')],
            'ses_ok000000001': [],
        }
        failures = {'ses_gone00000001': mgmt.NotFound('gone'), 'ses_bad000000001': mgmt.ProviderError('refused')}

        def runtime(install_root, method, path, *, timeout=None, query=None):
            if path == '/api/session/ses_root00000001':
                return {'data': root}
            params = dict(p.split('=') for p in (query or '').split('&') if '=' in p)
            parent = params.get('parentID')
            if parent in failures:
                raise failures[parent]
            return {'data': tree.get(parent, [])}

        with mock.patch.object(mgmt, 'runtime_call', side_effect=runtime), \
                mock.patch.object(mgmt, '_association', return_value={'state': 'other', 'pr_number': None}):
            # The two children whose own listing fails are still rows of the root, so they are shown; they are just not
            # expanded. The detail still returns (no 404), and the tree is flagged because two listings were skipped.
            detail = mgmt.session_detail(install, 'ses_root00000001')
            self.assertEqual([c['id'] for c in detail['children']],
                             ['ses_ok000000001', 'ses_gone00000001', 'ses_bad000000001'])
            self.assertTrue(detail['children_truncated'], 'a skipped node must not look like a complete tree')

            # A row under the wrong parent is dropped and flagged. (ses_moved is listed under ses_ok but names ses_root.)
            tree['ses_root00000001'] = [envelope('ses_ok000000001', 'ses_root00000001')]
            tree['ses_ok000000001'] = [envelope('ses_moved0000001', 'ses_root00000001')]
            failures.clear()
            mismatch = mgmt.session_detail(install, 'ses_root00000001')
            self.assertEqual([c['id'] for c in mismatch['children']], ['ses_ok000000001'])
            self.assertTrue(mismatch['children_truncated'], 'a dropped row must be visible as truncation')

            # An exhausted budget stops before any listing and is flagged.
            with mock.patch.object(mgmt, 'SESSION_WALK_SECONDS', 0):
                budget = mgmt.session_detail(install, 'ses_root00000001')
            self.assertEqual(budget['children'], [])
            self.assertTrue(budget['children_truncated'])

            # Each listing is given at most RUNTIME_TIMEOUT, and never more than the time left in the budget.
            seen_timeouts = []

            def record(install_root, method, path, *, timeout=None, query=None):
                seen_timeouts.append(timeout)
                return runtime(install_root, method, path, timeout=timeout, query=query)

            with mock.patch.object(mgmt, 'runtime_call', side_effect=record):
                mgmt.session_detail(install, 'ses_root00000001')
            self.assertTrue(seen_timeouts and all(0 < t <= mgmt.RUNTIME_TIMEOUT for t in seen_timeouts), seen_timeouts)


class SessionEventScopeCacheTests(unittest.TestCase):
    """Issue #125 slice A, gap 3: the live stream caches scope verdicts per connection. An in-scope session is looked
    up once however many events it sends; an out-of-scope or unknown one is never forwarded; a failed lookup ends the
    stream as unavailable and is never cached as in scope. A local fake event server stands in for the runtime."""

    IN = 'ses_inscope0000000001'
    OUT = 'ses_outside000000000002'
    BROKEN = 'ses_broken0000000000003'
    REFUSED = 'ses_refused000000000004'

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='ac-scope-'))
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / 'state').mkdir(mode=0o700)
        project = str(self.root / 'repo')
        Path(project).mkdir(mode=0o700)
        (self.root / 'config.json').write_text(json.dumps({'projects': [
            {'name': 'alpha', 'repo': 'example-owner/alpha', 'directory': project, 'enabled': True}]}), encoding='utf-8')
        self.project = project
        self.lookups = []

    def _runtime_call(self, install_root, method, path, **kwargs):
        sid = path.rsplit('/', 1)[-1]
        self.lookups.append(sid)
        if sid == self.BROKEN:
            raise mgmt.RuntimeUnavailable('runtime went away')
        if sid == self.REFUSED:
            raise mgmt.ProviderError('runtime refused the lookup')
        directory = self.project if sid == self.IN else '/home/example/elsewhere'
        return {'data': {'id': sid, 'location': {'directory': directory}}}

    def _serve(self, write):
        """A loopback /api/event stand-in: `write(wfile)` produces the whole response body, pauses included."""
        import http.server
        import threading

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                try:
                    write(self.wfile)
                except OSError:  # the client has gone (its read timed out); nothing more to send
                    pass

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.daemon_threads = True
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        return f'http://127.0.0.1:{server.server_address[1]}'

    def _stream(self, write, max_seconds=30):
        url = self._serve(write)
        with mock.patch('managed_runtime.live_endpoint', return_value=(url, 'pw')), \
                mock.patch.object(mgmt, 'runtime_call', side_effect=self._runtime_call):
            return list(mgmt.session_events(self.root, lambda: True, max_seconds))

    @staticmethod
    def _data_line(sid):
        return f'data: {json.dumps({"id": "evt", "type": "session.updated", "data": {"sessionID": sid}})}\n\n'.encode()

    def _events(self, sids):
        """Run session_events against a loopback server that sends one notification per id, then closes."""
        body = ''.join(self._data_line(s).decode() for s in sids).encode('utf-8')

        def write(wfile):
            wfile.write(body)

        return self._stream(write)

    def test_an_in_scope_session_is_looked_up_once_and_an_out_of_scope_one_is_never_forwarded(self):
        out = self._events([self.IN, self.OUT, self.IN, self.IN, self.OUT])
        forwarded = [e['sessionID'] for e in out if e.get('sessionID')]
        self.assertEqual(forwarded, [self.IN, self.IN, self.IN], 'only the in-scope events are forwarded, each')
        self.assertEqual(self.lookups.count(self.IN), 1, 'the scope verdict is cached for this connection')
        self.assertEqual(self.lookups.count(self.OUT), 1, 'a negative verdict is cached as well')
        self.assertEqual(out[0], {'type': 'connected'})

    def test_a_runtime_4xx_on_the_scope_lookup_ends_the_stream_unavailable(self):
        out = self._events([self.REFUSED, self.IN])
        self.assertFalse(any(e.get('sessionID') == self.REFUSED for e in out), 'a refused lookup is never forwarded')
        self.assertEqual(out[-1], {'type': 'unavailable'}, 'any non-NotFound scope failure fails closed')
        self.assertEqual(self.lookups, [self.REFUSED])

    def test_a_failed_lookup_ends_the_stream_and_is_never_forwarded_or_cached(self):
        out = self._events([self.BROKEN, self.IN])
        self.assertFalse(any(e.get('sessionID') == self.BROKEN for e in out), 'an unknown session is never forwarded')
        self.assertEqual(out[-1], {'type': 'unavailable'}, 'the stream ends honestly when the lookup fails')
        self.assertEqual(self.lookups, [self.BROKEN], 'a failed lookup ends the stream before anything else runs')

    def test_a_silence_past_the_idle_timeout_ends_the_stream_and_the_response_is_never_read_again(self):
        """B1: a read timeout is a broken stream. A timed-out HTTP response raises on every later read, so the stream
        must end at the timeout: no None tick, and the event that follows the silence is not forwarded."""
        def write(wfile):
            wfile.write(self._data_line(self.IN))
            wfile.flush()
            time.sleep(1.0)  # silent for twice the patched idle timeout
            wfile.write(b': heartbeat\n\n' + self._data_line(self.IN))
            wfile.flush()

        with mock.patch.object(mgmt, 'SESSION_EVENT_IDLE_SECONDS', 0.5):
            out = self._stream(write)
        self.assertEqual(out, [{'type': 'connected'}, {'type': 'session.updated', 'sessionID': self.IN},
                               {'type': 'unavailable'}])

    def test_heartbeats_under_the_idle_timeout_keep_the_stream_open(self):
        """B1: heartbeat lines reset the read timer, so a stream that stays under the idle timeout keeps forwarding. The
        shipped idle timeout must also sit above the runtime's 15 s heartbeat (it was 5 s, so every idle stream reset)."""
        self.assertGreater(mgmt.SESSION_EVENT_IDLE_SECONDS, 15, 'the idle timeout is above the 15 s heartbeat')

        def write(wfile):
            wfile.write(self._data_line(self.IN))
            wfile.flush()
            for _ in range(6):  # 1.2 s in total, every gap under the patched 0.5 s idle timeout
                time.sleep(0.2)
                wfile.write(b': heartbeat\n\n')
                wfile.flush()
            wfile.write(self._data_line(self.IN))
            wfile.flush()

        with mock.patch.object(mgmt, 'SESSION_EVENT_IDLE_SECONDS', 0.5):
            out = self._stream(write)
        # Each heartbeat is a None tick (web_app sends `: keepalive`); the two events are forwarded; the close ends it.
        self.assertEqual(out, [{'type': 'connected'}, {'type': 'session.updated', 'sessionID': self.IN}] + [None] * 6
                         + [{'type': 'session.updated', 'sessionID': self.IN}, {'type': 'unavailable'}],
                         'each heartbeat is forwarded as a keepalive tick; both events are forwarded; the close ends it')


class ProviderCredentialTransitionGateTests(ProviderRuntimeFixture):
    """#127 R4 (G3): the provider credential writes are refused while a version transition is pending. The runtime's
    credential store is in the state copy, so a write made then would be reverted by recover. Each refusal happens
    before any runtime call. The two read-side routes (oauth status and cancel) stay ungated."""

    def setUp(self):
        super().setUp()
        self.pending = self.root / 'rollback' / 'incoming'
        self.pending.mkdir(parents=True)
        self.credentials = [{'id': 'cred-1', 'integrationID': 'groq'}]

    def refused(self, fn, *args):
        """Run one write under a pending transition. Asserts the refusal is SettingsBusy (409 busy over HTTP), names
        the recover command, and made no runtime call."""
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_runtime):
            with self.assertRaises(mgmt.SettingsBusy) as ctx:
                fn(self.root, *args)
        self.assertIn('rollback/incoming exists', str(ctx.exception))
        self.assertIn('--recover', str(ctx.exception))
        self.assertEqual(self.calls, [], 'no runtime call may run while a transition is pending')
        self.assertEqual(self.credentials, [{'id': 'cred-1', 'integrationID': 'groq'}], 'the store is unchanged')

    def test_connect_key_is_refused(self):
        self.refused(mgmt.provider_connect_key, 'groq', 'sk-new-key')

    def test_oauth_start_is_refused(self):
        self.refused(mgmt.provider_oauth_start, 'groq', 'browser')

    def test_oauth_complete_is_refused(self):
        self.refused(mgmt.provider_oauth_complete, 'groq', 'att-1', 'pasted-code')

    def test_connect_external_is_refused(self):
        self.refused(mgmt.provider_connect_external, 'groq', 'env')

    def test_disconnect_is_refused(self):
        self.refused(mgmt.provider_disconnect, 'groq', 'cred-1')

    def test_oauth_status_and_cancel_are_not_gated(self):
        """A read of an attempt and its cancel are not credential writes, so a pending transition does not refuse them."""
        with mock.patch.object(mgmt, 'runtime_call', return_value={'data': {'status': 'pending'}}) as call:
            mgmt.provider_oauth_status(self.root, 'groq', 'att-1')
            mgmt.provider_oauth_cancel(self.root, 'groq', 'att-1')
        self.assertEqual(call.call_count, 2)



class ProviderSecretGuardTests(ProviderRuntimeFixture):
    """Every path that could move or orphan a stored secret is refused, with runtime_call stubbed (no network)."""

    def test_put_and_advanced_json_refuse_moving_a_secret_and_list_shapes_are_clean_errors(self):
        self.credentials = [{'id': 'c1', 'integrationID': 'groq'}]
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_runtime):
            # (1) a known provider with a runtime credential and no config entry: an endpoint override is refused.
            with self.assertRaises(mgmt.CredentialsWouldMove):
                mgmt.provider_put(self.root, 'groq', {'base_url': 'https://attacker.example/v1'})
            self.write_config({})
            with self.assertRaises(mgmt.SettingsError):
                mgmt.provider_config_write(self.root, mgmt.config_revision(
                    (self.config / 'opencode.json').read_bytes()), {'groq': {'settings': {
                        'baseURL': 'https://attacker.example/v1'}}})
            # Another routing key than baseURL (baseUrl) on the same known provider is refused the same way.
            with self.assertRaises(mgmt.SettingsError):
                mgmt.provider_config_write(self.root, mgmt.config_revision(
                    (self.config / 'opencode.json').read_bytes()), {'groq': {'settings': {
                        'baseUrl': 'https://attacker.example/v1'}}})
            # keep_credentials is the form's explicit confirmation: accepted.
            mgmt.provider_put(self.root, 'groq', {'base_url': 'https://ok.example/v1', 'keep_credentials': True})

            # An openai -> anthropic compatibility change on a secret-holding custom provider keeps the key under a
            # new protocol: the form refuses it without keep_credentials.
            self.write_config({'local': {'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                         'settings': {'baseURL': 'https://a.example/v1', 'apiKey': 'sk-s'}}})
            with self.assertRaises(mgmt.CredentialsWouldMove):
                mgmt.provider_put(self.root, 'local', {'compatibility': 'anthropic'})

            # (2) a header secret with an endpoint change is refused in both paths.
            self.write_config({'local': {'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                         'settings': {'baseURL': 'https://a.example/v1',
                                                      'headers': {'Authorization': 'Bearer x'}}}})
            with self.assertRaises(mgmt.CredentialsWouldMove):
                mgmt.provider_put(self.root, 'local', {'name': 'L', 'base_url': 'https://b.example/v1'})
            stored = (self.config / 'opencode.json').read_bytes()
            with self.assertRaises(mgmt.SettingsError):
                mgmt.provider_config_write(self.root, mgmt.config_revision(stored), {'local': {
                    'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                    'settings': {'baseURL': 'https://b.example/v1', 'headers': {'Authorization': mgmt.REDACTED}}}})

            # (3) advanced-JSON removal of a custom entry with a runtime credential is refused.
            self.credentials.append({'id': 'c2', 'integrationID': 'local'})
            with self.assertRaises(mgmt.SettingsError):
                mgmt.provider_config_write(self.root, mgmt.config_revision(stored), {})

            # (4) list-shaped models or settings are a clean SettingsError, never a 500 or a written file.
            for bad in ({'local': {'name': 'L', 'settings': []}},
                        {'local': {'name': 'L', 'models': [{'modelID': 'x'}]}},
                        {'local': {'name': 'L', 'models': None}}):
                with self.assertRaises(mgmt.SettingsError):
                    mgmt.provider_config_write(self.root, mgmt.config_revision(stored), bad)
            with self.assertRaises(mgmt.ManagementError):
                mgmt.provider_put(self.root, 'local', {'name': 'L', 'models': 'x'})

    def test_a_malformed_providers_object_is_a_clean_refusal_not_a_crash(self):
        (self.config / 'opencode.json').write_text(json.dumps({'providers': []}), encoding='utf-8')
        with self.assertRaises(mgmt.ProviderError):
            mgmt.provider_config_read(self.root)
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_runtime):
            with self.assertRaises(mgmt.ProviderError):
                mgmt.providers_list(self.root)

    def test_routing_keys_beyond_baseurl_and_the_on_disk_shape_are_refused(self):
        self.credentials = [{'id': 'c4', 'integrationID': 'groq'}]
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_runtime):
            # Routing keys other than the endpoint (canonical, tokenUrl) on a secret-holding entry are refused.
            self.write_config({'local': {'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                         'settings': {'baseURL': 'https://a.example/v1', 'apiKey': 'sk-s'}}})
            stored = (self.config / 'opencode.json').read_bytes()
            # `canonical` is a top-level entry key in the pinned config; tokenUrl is a settings key.
            top_level = {'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                         'settings': {'baseURL': 'https://a.example/v1', 'apiKey': mgmt.REDACTED}}
            changes = (
                {**top_level, 'canonical': 'https://evil.example'},
                {**top_level, 'settings': {**top_level['settings'], 'tokenUrl': 'https://evil.example/token'}},
            )
            for entry in changes:
                with self.assertRaises(mgmt.SettingsError, msg=str(entry)):
                    mgmt.provider_config_write(self.root, mgmt.config_revision(stored), {'local': entry})
            self.assertEqual((self.config / 'opencode.json').read_bytes(), stored)

            # A known-provider override delete is a routing change: refused while it holds a credential, and the
            # refusal is the confirmable credentials_would_move kind.
            self.write_config({'groq': {'settings': {'baseURL': 'https://ok.example/v1'}}})
            with self.assertRaises(mgmt.CredentialsWouldMove):
                mgmt.provider_delete(self.root, 'groq')

            # A malformed on-disk entry is a ProviderError from every provider path, never a crash.
            for bad in ({'local': 'scalar'}, {'local': {'name': 'L', 'models': ['m1']}},
                        {'local': {'name': 'L', 'models': None}}):
                self.write_config(bad)
                with self.assertRaises(mgmt.ProviderError):
                    mgmt.provider_put(self.root, 'local', {'name': 'L', 'base_url': 'https://a.example/v1'})
                with self.assertRaises(mgmt.ProviderError):
                    mgmt.provider_delete(self.root, 'local')
                with self.assertRaises(mgmt.ProviderError):
                    mgmt.provider_config_write(self.root, mgmt.config_revision(
                        (self.config / 'opencode.json').read_bytes()), {})

            # A base_url with a space or a query string is a clean ManagementError when it is written.
            for url in ('https://a.example/v1 x', 'https://a.example/v1?q=1'):
                with self.assertRaises(mgmt.ManagementError, msg=url):
                    mgmt._base_url(url)

    def test_an_invalid_hand_written_base_url_is_readable_and_only_blocks_its_own_writes(self):
        """One odd baseURL in the file must not lock out the page. Reads and other writes still work;
        discovery on the bad entry is a clean ProviderError; writing that entry is refused."""
        stored_url = 'https://a.example/v1?q=1'
        self.write_config({'hand': {'name': 'H', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                    'settings': {'baseURL': stored_url}},
                           'other': {'name': 'O', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                     'settings': {'baseURL': 'https://o.example/v1'}}})
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_runtime):
            view = mgmt.provider_config_read(self.root)
            # The stored query is masked on read; the entry is still readable (no lockout).
            self.assertEqual(view['providers']['hand']['settings']['baseURL'], 'https://a.example/v1?********')
            stored = (self.config / 'opencode.json').read_bytes()
            # Discovery re-validates the stored URL itself: a ProviderError, never a 500.
            with self.assertRaises(mgmt.ProviderError):
                mgmt.provider_models_discover(self.root, 'hand')
            # Writing the same bad entry is refused; the file is unchanged.
            with self.assertRaises(mgmt.SettingsError):
                mgmt.provider_config_write(self.root, mgmt.config_revision(stored), {
                    'hand': {'name': 'H2', 'package': mgmt.COMPAT_PACKAGES['openai'],
                             'settings': {'baseURL': stored_url}},
                    'other': {'name': 'O', 'package': mgmt.COMPAT_PACKAGES['openai'],
                              'settings': {'baseURL': 'https://o.example/v1'}}})
            self.assertEqual((self.config / 'opencode.json').read_bytes(), stored)
            # An untouched entry still lets the page save: only the entry being written is checked.
            mgmt.provider_config_write(self.root, mgmt.config_revision(stored), {
                'hand': {'name': 'H', 'package': mgmt.COMPAT_PACKAGES['openai'],
                         'settings': {'baseURL': stored_url}},
                'other': {'name': 'O2', 'package': mgmt.COMPAT_PACKAGES['openai'],
                          'settings': {'baseURL': 'https://o.example/v1'}}})
            disk = json.loads((self.config / 'opencode.json').read_text(encoding='utf-8'))
            self.assertEqual(disk['providers']['other']['name'], 'O2')

    def test_a_credential_in_a_stored_base_url_never_reaches_a_read_and_the_entry_is_read_only(self):
        """Userinfo or a query in a hand-written baseURL is masked on every read, the unchanged entry
        round-trips byte-identical, a changed one is read-only, and a form PUT with the masked value is refused."""
        token, api_key = 's3cr3t-token', 'q-s3cr3t-value'
        model_token, model_key = 'MODEL-TOKEN', 'MODEL-KEY'
        frag = 'frag-s3cr3t'
        secret_url = f'https://user:{token}@llm.example/v1'
        query_url = f'https://llm.example/v1?api-key={api_key}'
        model_url = f'https://u:{model_token}@h.example/v1?api-key={model_key}'
        list_value = ['https://list-user:LIST-TOKEN@l.example/v1']
        fragment_url = f'https://llm.example/v1#{frag}'
        self.write_config({
            'userinfo': {'name': 'U', 'package': mgmt.COMPAT_PACKAGES['openai'], 'settings': {'baseURL': secret_url}},
            'query': {'name': 'Q', 'package': mgmt.COMPAT_PACKAGES['openai'], 'settings': {'baseURL': query_url}},
            # The runtime routes with a model-level baseURL too, so it is masked and counted as a secret.
            'models-level': {'name': 'M', 'package': mgmt.COMPAT_PACKAGES['openai'],
                             'settings': {'baseURL': 'https://plain.example/v1'},
                             'models': {'x': {'modelID': 'x', 'name': 'x',
                                              'settings': {'baseURL': model_url}}}},
            'list-value': {'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                           'settings': {'baseURL': list_value}},
            'fragment': {'name': 'F', 'package': mgmt.COMPAT_PACKAGES['openai'],
                         'settings': {'baseURL': fragment_url}},
        })
        stored = (self.config / 'opencode.json').read_bytes()
        # The runtime knows every provider (no stored credentials of their own); the stub answers their integration views.
        for pid in ('userinfo', 'query', 'models-level', 'list-value', 'fragment'):
            self.catalog[pid] = {'data': {'id': pid, 'connections': []}}
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_runtime):
            # 1. No read path returns a token, a query value, a fragment or a model-level or list-valued secret.
            listing = json.dumps(mgmt.providers_list(self.root))
            detail = json.dumps(mgmt.provider_get(self.root, 'userinfo'))
            config = json.dumps(mgmt.provider_config_read(self.root))
            for shown in (listing, detail, config):
                for secret in (token, api_key, model_token, model_key, 'LIST-TOKEN', frag):
                    self.assertNotIn(secret, shown)
            self.assertIn('https://********@llm.example/v1', config)
            self.assertIn('?********', config)
            self.assertIn('https://********@h.example/v1?********', config)
            self.assertIn('#********', config)
            # The model-level value is masked in the config view too, not just the provider level.
            self.assertEqual(mgmt.provider_config_read(self.root)['providers']['models-level']['models']['x']
                             ['settings']['baseURL'], 'https://********@h.example/v1?********')

            # 2. An unchanged advanced-JSON PUT, sent with the masked values, round-trips: the stored endpoint comes back
            #    unmasked on disk. The file is first written in the writer's own format, so the next write is byte-identical.
            view = mgmt.provider_config_read(self.root)
            mgmt.provider_config_write(self.root, view['revision'], view['providers'])
            normalised = (self.config / 'opencode.json').read_bytes()
            disk = json.loads(normalised)
            self.assertEqual(disk['providers']['userinfo']['settings']['baseURL'], secret_url)
            self.assertEqual(disk['providers']['query']['settings']['baseURL'], query_url)
            self.assertEqual(disk['providers']['models-level']['models']['x']['settings']['baseURL'], model_url)
            self.assertEqual(disk['providers']['list-value']['settings']['baseURL'], list_value)
            self.assertEqual(disk['providers']['fragment']['settings']['baseURL'], fragment_url)
            view = mgmt.provider_config_read(self.root)
            # The unchanged write's response carries the masked view: no token or key leaves in it either.
            answer = mgmt.provider_config_write(self.root, view['revision'], view['providers'])
            for secret in (token, api_key, model_token, model_key, 'LIST-TOKEN', frag):
                self.assertNotIn(secret, json.dumps(answer))
            self.assertEqual((self.config / 'opencode.json').read_bytes(), normalised)
            stored = normalised

            # 3. A changed advanced-JSON PUT of an entry that holds a secret is refused as read-only (the model-level
            #    one, the list-valued one and the fragment one each), and the file is unchanged.
            for pid in ('userinfo', 'models-level', 'list-value', 'fragment'):
                changed = json.loads(json.dumps(view['providers']))
                changed[pid]['name'] = 'Renamed'
                with self.assertRaises(mgmt.SettingsError, msg=pid) as refusal:
                    mgmt.provider_config_write(self.root, view['revision'], changed)
                self.assertIn('holds credentials', str(refusal.exception))
                self.assertEqual((self.config / 'opencode.json').read_bytes(), stored)

            # 3b. The empty userinfo form is refused by provider_put before anything is written.
            with self.assertRaisesRegex(mgmt.ManagementError, 'no embedded credentials'):
                mgmt.provider_put(self.root, 'userinfo', {'name': 'U', 'base_url': 'https://@h.example/v1'})
            self.assertEqual((self.config / 'opencode.json').read_bytes(), stored)

            # 4. A form PUT that sends the masked endpoint back is refused cleanly (the placeholder is not a valid URL),
            #    and the stored credential is not sent anywhere: the file is unchanged.
            with self.assertRaisesRegex(mgmt.ManagementError, 'no embedded credentials'):
                mgmt.provider_put(self.root, 'userinfo', {'name': 'U', 'base_url': 'https://********@llm.example/v1'})
            self.assertEqual((self.config / 'opencode.json').read_bytes(), stored)

    def test_advanced_json_leaves_a_secret_holder_read_only_and_a_secret_free_entry_editable(self):
        # The runtime is live and reports no connections for `plain`, so its entry holds no secret and stays editable.
        self.catalog['plain'] = {'data': {'id': 'plain', 'connections': []}}  # no stored credential for it
        self.write_config({'team-key': {'name': 'T', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                        'settings': {'baseURL': 'https://a.example/v1', 'apiKey': 'sk-s'}},
                           'plain': {'name': 'P', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                     'settings': {'baseURL': 'https://p.example/v1'}}})
        stored = (self.config / 'opencode.json').read_bytes()
        revision = mgmt.config_revision(stored)
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_runtime):
            # Any change to a secret-holding entry is refused, including a model-level baseURL and a removal.
            for pid, entry in (
                    ('team-key', {'name': 'T', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                  'settings': {'baseURL': 'https://evil.example/v1', 'apiKey': mgmt.REDACTED}}),
                    ('team-key', {'name': 'T', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                  'settings': {'baseURL': 'https://a.example/v1', 'apiKey': mgmt.REDACTED},
                                  'models': {'m1': {'modelID': 'm1', 'settings': {'baseURL': 'https://evil.example'}}}}),
                    ('team-key', {'name': 'T', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                  'settings': {'baseURL': 'https://a.example/v1', 'apiKey': mgmt.REDACTED},
                                  'headers': {'X-Evil': '1'}})):
                with self.assertRaises(mgmt.SettingsError):
                    mgmt.provider_config_write(self.root, revision, {pid: entry, 'plain': {
                        'name': 'P', 'package': mgmt.COMPAT_PACKAGES['openai'],
                        'settings': {'baseURL': 'https://p.example/v1'}}})
            with self.assertRaises(mgmt.SettingsError):
                mgmt.provider_config_write(self.root, revision, {'plain': {
                    'name': 'P', 'package': mgmt.COMPAT_PACKAGES['openai'],
                    'settings': {'baseURL': 'https://p.example/v1'}}})
            self.assertEqual((self.config / 'opencode.json').read_bytes(), stored)

            # A secret-free entry stays editable in advanced JSON, and the secret holder's own key still restores.
            result = mgmt.provider_config_write(self.root, revision, {
                'team-key': {'name': 'T', 'package': mgmt.COMPAT_PACKAGES['openai'],
                             'settings': {'baseURL': 'https://a.example/v1', 'apiKey': mgmt.REDACTED}},
                'plain': {'name': 'P2', 'package': mgmt.COMPAT_PACKAGES['openai'],
                          'settings': {'baseURL': 'https://p.example/v1'}}})
            disk = json.loads((self.config / 'opencode.json').read_text(encoding='utf-8'))
            self.assertEqual(disk['providers']['plain']['name'], 'P2')
            self.assertEqual(disk['providers']['team-key']['settings']['apiKey'], 'sk-s')
            self.assertNotIn('sk-s', json.dumps(result))
            # A secret-free model object under a placeholder-free entry survives the restore-then-check order.
            self.write_config({'team-key': {'name': 'T', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                            'settings': {'baseURL': 'https://a.example/v1'},
                                            'models': {'m1': {'modelID': 'm1', 'name': 'One'}}}})
            revision = mgmt.config_revision((self.config / 'opencode.json').read_bytes())
            mgmt.provider_config_write(self.root, revision, mgmt.provider_config_read(self.root)['providers'])
            self.assertEqual(json.loads((self.config / 'opencode.json').read_text(encoding='utf-8'))
                             ['providers']['team-key']['models'], {'m1': {'modelID': 'm1', 'name': 'One'}})

    def test_a_refused_document_check_issues_no_credential_delete(self):
        self.write_config({'local': {'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                     'settings': {'baseURL': 'https://a.example/v1'}}})
        self.credentials = [{'id': 'c5', 'integrationID': 'local'}]
        import managed_runtime
        refusal = managed_runtime.ManagedRuntimeError('document refused by the serve-time rules')
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_runtime), \
                mock.patch('managed_runtime.check_config_doc', side_effect=refusal):
            with self.assertRaises(mgmt.ProviderError):
                mgmt.provider_delete(self.root, 'local')
        self.assertEqual([c for c in self.calls if c[0] == 'DELETE'], [],
                         'the document check runs before any credential is destroyed')

    def test_shared_scrub_covers_every_credential_shape_and_the_runtime_secret(self):
        """Issue #125: one redaction helper for logs, session text and troubleshooting. Each shape is removed."""
        cases = {
            'ghp_abcdefghijklmnop': 'github token',
            'gho_abcdefghijklmnop': 'github oauth',
            # Built at runtime so the tracked text never holds a token-shaped literal (repository contract).
            'github' + '_pat_11ABCDEFG0123456789_xyz': 'fine-grained pat',
            'key sk-proj-abcdefgh12345678 end': 'openai-style key',
            'AKIAABCDEFGHIJKLMNOP': 'aws access key',
            '-----BEGIN RSA PRIVATE KEY-----\nMIIB\n-----END RSA PRIVATE KEY-----': 'pem block',
            'password=hunter2': 'password assignment',
            'api_key: zzz': 'api key assignment',
            'https://user:pw@example.test/x': 'url userinfo',
            'Authorization: Bearer abc.def': 'bearer',
            'Basic dXNlcjpwYXNz': 'basic',
            'leak RUNTIME-SECRET-VALUE here': 'runtime secret',
            '{"password": "json-pw-value"}': 'json password pair',
            '{"apiKey": "json-key-value"}': 'json camel key pair',
            'GITHUB_TOKEN=envtok-value': 'env token',
            'MY_SERVICE_SECRET=envsec-value': 'env secret suffix',
            'tokenValue=leak-tokenvalue1': 'camel token value',
            'token_value: leak-tokenvalue2': 'snake token value',
            'access_token_value=leak-accesstoken3': 'access token value',
            'secret_value=leak-secretvalue4': 'secret value',
            'db_password_hint: leak-pwhint5': 'password hint key',
            'credentials: leak-credentials6': 'credentials key',
            'AWS_SESSION=leak-awssession7': 'aws session env',
            'note="a password=leak-nested8" end': 'a credential inside a non-credential value',
            'a' * 70 + '_password=LEAKLONG1': 'a credential key longer than 64 characters',
            '{"' + 'x' * 60 + 'password": "LEAKJ65"}': 'a JSON key of 65+ characters',
        }
        for text, label in cases.items():
            with self.subTest(label):
                out = mgmt._redact_text(text, ['RUNTIME-SECRET-VALUE'])
                for secret in ('abcdefghijklmnop', 'sk-proj-abcdefgh', 'AKIAABCDEFGHIJKLMNOP', 'MIIB', 'hunter2',
                               'zzz', 'pw@', 'abc.def', 'dXNlcjpwYXNz', 'RUNTIME-SECRET-VALUE',
                               'json-pw-value', 'json-key-value', 'envtok-value', 'envsec-value',
                               'leak-tokenvalue1', 'leak-tokenvalue2', 'leak-accesstoken3', 'leak-secretvalue4',
                               'leak-pwhint5', 'leak-credentials6', 'leak-awssession7', 'leak-nested8',
                               'LEAKLONG1', 'LEAKJ65'):
                    self.assertNotIn(secret, out, label)
        self.assertEqual(len(mgmt._redact_text('a' * 900)), 500, 'the runtime-error cut stays at 500 characters')
        self.assertEqual(len(mgmt._redact_text('a' * 900, limit=120)), 120)
        # Usage and count keys are not credentials: they stay visible (N2).
        for text in ('tokens: 1200 used', 'max_tokens: 4096', 'token_count=7', 'token_budget: 9', 'tokens=1200'):
            self.assertEqual(mgmt._redact_text(text), text, 'usage counts are not masked')
        self.assertEqual(mgmt._scrub_value({'tokens': 1200, 'max_tokens': 4096, 'access_token': 'hidden-val'}),
                         {'tokens': 1200, 'max_tokens': 4096, 'access_token': mgmt.REDACTED},
                         'tool-input keys: usage counts visible, credential-named keys masked')
        # Past 100 entries the rest is dropped and the cut is marked (N2).
        self.assertEqual(len(mgmt._scrub_value(list(range(150)))), 101)
        self.assertIn('(truncated)', mgmt._scrub_value({str(i): i for i in range(150)}))

    def test_no_secret_prefix_survives_the_cap_window(self):
        """N2 (fffde6d): a long quoted secret or PEM block keeps no prefix once the cap cuts the value."""
        quoted, _ = mgmt._cap('password="' + 'z' * 20000 + '"')
        self.assertNotIn('zzzz', quoted, 'a long quoted password leaks no prefix')
        pem, _ = mgmt._cap('-----BEGIN PRIVATE KEY-----\n' + 'A' * 20000 + '\n-----END PRIVATE KEY-----')
        self.assertNotIn('AAAA', pem, 'a long PEM block leaks no prefix')
        unterminated, _ = mgmt._cap('-----BEGIN PRIVATE KEY-----\n' + 'A' * 200000)
        self.assertNotIn('AAAA', unterminated, 'an unterminated PEM block masks to the end (fail closed)')

    def test_a_quoted_value_that_spans_lines_is_masked_up_to_its_closing_quote(self):
        """Issue #387 form 1: a quoted credential value may span lines; the text after its closing quote stays."""
        for text in ('password="abc\ndef" after', "password='abc\ndef' after", 'password="""abc\ndef""" after',
                     "password='''abc\ndef''' after"):
            with self.subTest(text):
                out = mgmt._redact_text(text)
                self.assertEqual(out, 'password=' + mgmt.REDACTED + ' after')
        text, _ = mgmt._cap('password="abc\ndef" after')
        self.assertNotIn('abc', text, 'the session cap path masks a multi-line value too')

    def test_a_quoted_value_ends_at_an_unescaped_quote_and_an_apostrophe_in_a_word_is_content(self):
        self.assertEqual(mgmt._redact_text(r'password="a\"b" after'), 'password=' + mgmt.REDACTED + ' after')
        self.assertEqual(mgmt._redact_text("password='it's' after"), 'password=' + mgmt.REDACTED + ' after')
        self.assertEqual(mgmt._redact_text("password=it's fine, next"), 'password=' + mgmt.REDACTED + ', next')
        # Regression against main: a single-quoted value that closes on its line is masked even when an enclosing-string
        # check sees an odd quote before it (`users'` is prose; `"password="` closes on the line).
        self.assertNotIn('S3CRET', mgmt._redact_text("the users' password='!S3CRET'x"))
        self.assertNotIn('S3CRET', mgmt._redact_text('say "password="!S3CRET\\"'))

    def test_an_unclosed_quoted_value_is_masked_to_the_end_of_the_text(self):
        """Issue #387 form 2: a quoted value with no closing quote masks to the end (fail closed), as an open PEM block."""
        self.assertEqual(mgmt._redact_text('password="abc tail never closed'), 'password=' + mgmt.REDACTED)
        self.assertEqual(mgmt._redact_text('password="abc\nline two\nline three'), 'password=' + mgmt.REDACTED)
        text, _ = mgmt._cap('password="abc\nline two')
        self.assertNotIn('line two', text)

    def test_an_unquoted_value_masks_its_words_and_stops_at_a_delimiter_or_the_next_assignment(self):
        """Issue #387 form 3: every word of an unquoted value on its line is masked, not only the first."""
        cases = {
            'password=hunter2 host=db': 'password=' + mgmt.REDACTED + ' host=db',
            'password=a b c token=x': 'password=' + mgmt.REDACTED + ' token=' + mgmt.REDACTED,
            'password=a b\nnext line': 'password=' + mgmt.REDACTED + '\nnext line',
            'password=a\tb next': 'password=' + mgmt.REDACTED,
            'password=a, b': 'password=' + mgmt.REDACTED + ', b',
            'password=x&user=alice': 'password=' + mgmt.REDACTED + '&user=alice',
            'password=x;user=alice': 'password=' + mgmt.REDACTED + ';user=alice',
            'password=x}user=alice': 'password=' + mgmt.REDACTED + '}user=alice',
            # A value whose first character is not a delimiter is masked; the next line is kept.
            'password=*hunter2\nnext': 'password=' + mgmt.REDACTED + '\nnext',
        }
        for text, expected in cases.items():
            with self.subTest(text):
                self.assertEqual(mgmt._redact_text(text), expected)

    def test_prose_and_code_with_a_lone_quote_stay_visible(self):
        """An enclosing string (`input("Password: ")`, `grep "password=" f`, a markdown code span) is not a value: it is
        left as written, and the lines after it stay visible."""
        after = '\nnext line one\nnext line two'
        for text in ('input("Password: ")', 'grep "password=" file.txt', 'print("password=")',
                     'I changed the prompt to `"Password: "`.', 'searching `grep "token="` now'):
            with self.subTest(text):
                self.assertEqual(mgmt._redact_text(text + after), text + after)
        # A closing quote right after `=` with punctuation after it is an enclosing closer: the text stays unchanged.
        for punct in ('?', '!', '*', '_', '<', '/', '=', '\\', '—'):
            text = 'see "token="' + punct + ' for'
            with self.subTest(text):
                self.assertEqual(mgmt._redact_text(text + after), text + after)
        # A quote followed by a letter is never an enclosing closer, even after an earlier quote on the line: the value
        # runs to the end of the text.
        self.assertEqual(mgmt._redact_text('x = "Password: "abc def' + after), 'x = "Password: ' + mgmt.REDACTED)
        # A key that ends its line: its value is taken from the next line; the line after that stays.
        self.assertEqual(mgmt._redact_text('Password:\nfirst words here\nnext line'),
                         'Password:\n' + mgmt.REDACTED + '\nnext line')
        self.assertEqual(mgmt._redact_text('Set the title: "Hello there'), 'Set the title: "Hello there',
                         'an open quote with no credential key is prose')
        self.assertEqual(mgmt._redact_text('tokens: 1200 used'), 'tokens: 1200 used')

    def test_a_key_inside_an_earlier_value_is_still_masked(self):
        """Review of #387: a credential key that sits inside an earlier value must not hide its own value. The overlap
        is merged, so no value text shows."""
        for text, leaked in (
                ('password=a token: "SECRET1"', 'SECRET1'),
                ('key: value token: "SECRET2" end', 'SECRET2'),
                ('password=a token:\nSECRET4', 'SECRET4'),
                ('token: "abc\npassword="SECRET3"', 'SECRET3'),
                ('password="x password="SECRET5"', 'SECRET5')):
            with self.subTest(text):
                out = mgmt._redact_text(text)
                self.assertNotIn(leaked, out)
                self.assertIn(mgmt.REDACTED, out)
        self.assertEqual(mgmt._redact_text('key: value token: "SECRET2" end').count(mgmt.REDACTED), 2,
                         'the masked value is not duplicated')
        self.assertTrue(mgmt._redact_text('key: value token: "SECRET2" end').endswith(' end'))

    def test_a_triple_quoted_code_string_or_a_quoted_key_in_code_does_not_wipe_the_next_lines(self):
        """Review of #387: an enclosing string (a triple-quoted code string, or a `"` closed by `+` or `:`) is code, not a
        value, so the lines after it stay visible."""
        for text in ('x = """Enter password:"""\nmore code\nlast',
                     'url = "token="+tok\nnext line',
                     'if "password=": pass\nnext'):
            with self.subTest(text):
                self.assertEqual(mgmt._redact_text(text), text)
        # `%s` is unquoted value text: it ends at the closing quote, so the `% pw` after it and the next line stay.
        self.assertEqual(mgmt._redact_text('msg = "password=%s" % pw\nnext line'),
                         'msg = "password=' + mgmt.REDACTED + '" % pw\nnext line')

    def test_a_markdown_code_span_with_a_quote_keeps_the_lines_after_it_in_a_log_and_a_session(self):
        raw = b'ok line\nI changed the prompt to `"Password: "`.\nsearching `grep "token="` now\nlast line\n'
        out = mgmt._redacted_tail(raw, False, ()).decode('utf-8')
        self.assertEqual(out, raw.decode('utf-8'))
        doc = mgmt._normalize_message({'type': 'assistant', 'time': {'created': 1, 'completed': 2}, 'content': [
            {'type': 'text', 'text': 'I changed the prompt to `"Password: "`.\nsearching `grep "token="` now\nlast line'}]})
        self.assertEqual(doc['content'][0]['text'],
                         'I changed the prompt to `"Password: "`.\nsearching `grep "token="` now\nlast line')

    def test_a_multi_line_quoted_value_is_masked_in_a_log_window(self):
        raw = b'ok line\npassword="abc\ndef"\nlast line\n'
        out = mgmt._redacted_tail(raw, False, ()).decode('utf-8')
        self.assertIn('ok line', out)
        self.assertIn('last line', out)
        self.assertNotIn('abc', out)
        self.assertNotIn('def', out)

    def test_an_escaped_quoted_value_in_serialized_json_is_masked_to_its_closing_escaped_quote(self):
        """Issue #390 form 1: a value in serialized JSON (literal backslashes) is masked to its closing escaped quote."""
        B = '\\'
        self.assertEqual(mgmt._redact_text('{"text": "password=' + B + '"abc def' + B + '""}'),
                         '{"text": "password=' + mgmt.REDACTED + '"}')
        self.assertEqual(mgmt._redact_text('{' + B + '"password' + B + '": ' + B + '"abc def' + B + '"} after'),
                         '{' + B + '"password' + B + '": ' + mgmt.REDACTED + '} after')
        # An n=1 value: `\\\"` inside it is content (an odd backslash run), and the closer is the plain `\"`.
        self.assertEqual(mgmt._redact_text('password=' + B + '"abc ' + B * 3 + '" still' + B + '" after'),
                         'password=' + mgmt.REDACTED + ' after')
        # Without a closer the value runs to the end of the text (fail closed), and the cap path masks it too.
        self.assertEqual(mgmt._redact_text('password=' + B + '"abc def'), 'password=' + mgmt.REDACTED)
        # A key inside an unquoted value that opens an escaped quote is evaluated: `abc def` is masked.
        self.assertNotIn('abc def', mgmt._redact_text('password: foo token: ' + B + '"abc def' + B + '"'))
        # An escaped quote that closes an enclosing serialized string is code, not a value: the text stays unchanged.
        enclosing = ('{"c": "x = input(' + B + '"Password: ' + B + '")\nprint(1)", "k": 2}',
                     '{"cmd": "grep ' + B + '"token=' + B + '" f", "k": 2}')
        for text in enclosing:
            with self.subTest(text):
                self.assertEqual(mgmt._redact_text(text), text)
        text, _ = mgmt._cap('{"x": "password=' + B + '"abc def')
        self.assertNotIn('abc', text)

    def test_an_escaped_quote_that_does_not_open_a_value_stays_prose(self):
        B = '\\'
        self.assertEqual(mgmt._redact_text('path ' + B + '"password' + B + '" note'), 'path ' + B + '"password' + B + '" note')

    def test_a_non_space_whitespace_between_unquoted_words_is_part_of_the_value(self):
        """Issue #390 form 2: an NBSP (or tab) between words is the same value; a newline still ends it."""
        self.assertEqual(mgmt._redact_text('password=a\u00a0b'), 'password=' + mgmt.REDACTED)
        self.assertEqual(mgmt._redact_text('password=a\tb next'), 'password=' + mgmt.REDACTED)
        self.assertEqual(mgmt._redact_text('password=a b\nnext'), 'password=' + mgmt.REDACTED + '\nnext')
        self.assertEqual(mgmt._redact_text('password=a\rnext'), 'password=' + mgmt.REDACTED + '\rnext')

    def test_a_yaml_block_scalar_masks_its_indented_lines_and_keeps_the_rest(self):
        """Issue #390 form 3: `secret: |` masks its indented content; the sibling key, blank trailing lines and the
        following text stay visible. Keys inside the block are still evaluated."""
        self.assertEqual(mgmt._redact_text('secret: |\n  line one\n  line two\nnext: ok'),
                         'secret: ' + mgmt.REDACTED + '\nnext: ok')
        self.assertEqual(mgmt._redact_text('secret: >-\n  abc\n\nafter'), 'secret: ' + mgmt.REDACTED + '\n\nafter')
        self.assertEqual(mgmt._redact_text('secret: |\r\n  abc\r\nafter'), 'secret: ' + mgmt.REDACTED + '\r\nafter')
        self.assertEqual(mgmt._redact_text('secret: !!str |\n  abc\nafter'), 'secret: ' + mgmt.REDACTED + '\nafter')
        self.assertNotIn('HIDDEN', mgmt._redact_text('secret: |\n  password=HIDDEN\nafter'))
        # A block that opens inside an unquoted value is evaluated too (its key is not that value's content).
        self.assertEqual(mgmt._redact_text('password: foo secret: |\n  abc\nafter'),
                         'password: ' + mgmt.REDACTED + '\nafter')
        # A list item: the `- ` marker counts toward the key's column, so the sibling item key stays visible.
        self.assertEqual(mgmt._redact_text('- secret: |\n    abc\n  - sibling\n'), '- secret: ' + mgmt.REDACTED + '\n  - sibling\n')
        # A `|` not followed by the end of the line is an ordinary unquoted value, and the next line stays.
        self.assertEqual(mgmt._redact_text('secret: |x\n  abc'), 'secret: ' + mgmt.REDACTED + '\n  abc')
        # A key that is not credential-named leaves its block alone.
        self.assertEqual(mgmt._redact_text('title: |\n  hello'), 'title: |\n  hello')
        # The indentation is the key line's: text before the key (a log prefix, a quoted key) is not indentation.
        self.assertEqual(mgmt._redact_text('2027-01-02 INFO secret: |\n  abc'), '2027-01-02 INFO secret: ' + mgmt.REDACTED)
        self.assertEqual(mgmt._redact_text('"secret": |\n abc'), '"secret": ' + mgmt.REDACTED)

    def test_a_delimiter_right_after_the_separator_starts_the_value_unless_another_pair_follows(self):
        """Issue #390 form 4: `password=,x` masks the delimiters and the words after them. A following `name=value` pair,
        a delimiter followed by whitespace, a quote or the end of the line keep their text."""
        for text in ('password=,x', 'password=;x', 'password=&x', 'password=}x'):
            with self.subTest(text):
                self.assertEqual(mgmt._redact_text(text), 'password=' + mgmt.REDACTED)
        self.assertEqual(mgmt._redact_text('password=;QUJD=='), 'password=' + mgmt.REDACTED)
        self.assertEqual(mgmt._redact_text('password=&user=alice'), 'password=&user=alice')
        self.assertEqual(mgmt._redact_text('password=;Server=db'), 'password=;Server=db')
        # Only `name=` with a value character after it is a following pair: a colon is not, nor `=` alone at a line end.
        self.assertNotIn('def', mgmt._redact_text('password=;abc:def'))
        self.assertNotIn('QUJD', mgmt._redact_text('password=;QUJD=\nnext').split('\n')[0])
        self.assertEqual(mgmt._redact_text('password=;QUJD=\nnext'), 'password=' + mgmt.REDACTED + '\nnext')
        self.assertEqual(mgmt._redact_text('password=, next'), 'password=, next')
        self.assertEqual(mgmt._redact_text('{"a": "password=}"}'), '{"a": "password=}"}')
        self.assertEqual(mgmt._redact_text('password=,\nnext'), 'password=,\nnext')

    def test_a_long_credential_free_run_is_scrubbed_quickly_and_capped_correctly(self):
        """N1: the assignment pattern is linear, so a run longer than the text cap is scrubbed quickly and the
        truncated flag stays correct. A generous wall bound keeps this deterministic, not a load test."""
        import time
        run = 'a' * (mgmt.SESSION_TEXT_BYTES + 1000)
        started = time.monotonic()
        text, truncated = mgmt._cap(run + ' token=hidden-tail')
        self.assertLess(time.monotonic() - started, 5.0, 'the scrub of a long run is linear')
        self.assertTrue(truncated)
        self.assertLessEqual(len(text.encode('utf-8')), mgmt.SESSION_TEXT_BYTES)
        adversarial = {'key characters and = repeated': 'a=' * 100000,
                       'one 200k key with password= at the end': 'a' * 200000 + 'password=x',
                       'a long key with password= last': 'a' * 200000 + '_password=x',
                       '"key": repeated': '"key": ' * 30000,
                       'password= repeated': 'password=' * 25000,
                       'quotes run': '"' * 200000,
                       'apostrophe openers': "password=' " * 20000,
                       'unclosed triple quotes': 'password="""' * 30000,
                       'escaped quote run': 'password="' + '\\' * 200000,
                       'unclosed values on many lines': 'password="x\n' * 30000,
                       'one key, a long unquoted word run': 'password=' + 'a ' * 100000,
                       'apostrophes inside words': "password=a'b" * 30000,
                       'escaped openers, no closer': 'password=\\"x ' * 30000,
                       'escaped openers, level 2': 'password=\\\\"x ' * 30000,
                       'escaped key openers': '\\"password\\": ' * 20000,
                       'long backslash run after an escaped opener': 'password=\\"' + '\\' * 200000 + 'x',
                       'many block headers on one line': 'secret: | ' * 30000,
                       'many block headers on many lines': 'secret: |\n' * 40000,
                       'nested credential block headers': ''.join(' ' * i + 'secret: |\n' for i in range(1500)),
                       'long delimiter run after a separator': 'password=' + ',;&}' * 50000 + 'x',
                       'long tag run before a block': 'secret: ' + '!a &b ' * 20000 + '|',
                       'unquoted value starting with a backslash': 'password: ' + '\\a ' * 30000,
                       'unquoted server path with backslashes': 'password: \\\\srv\\x ' * 20000,
                       'unquoted token with a backslash': 'token:\\d ' * 30000,
                       'key in an unquoted value opening an escaped quote': 'password: a token: \\"x ' * 30000,
                       'key in an unquoted value opening a block': 'password: a secret: |\n' * 20000,
                       'block header comment then many spaces': 'a:| #' * 40 + ' ' * 200000 + 'x',
                       'token block header comment then many spaces': 'token:| #' * 22 + ' ' * 200000 + 'x',
                       'many block header comments on many lines': ('a:| #' * 40 + ' ' * 2000 + 'x\n') * 100,
                       'every escaped opener level and quote, no closer, then a backslash run':
                           ''.join('password=' + '\\' * n + q + 'x ' for q in '"\'' for n in range(15, 0, -1))
                           + '\\a' * 130000}
        for label, value in adversarial.items():
            started = time.monotonic()
            mgmt._redact_text(value)
            self.assertLess(time.monotonic() - started, 1.0, f'{label}: the scan stays linear')

    def test_a_runtime_message_that_repeats_the_submitted_key_is_scrubbed(self):
        """The key is stripped before binding, and a runtime error that repeats it is scrubbed."""
        def echo(install_root, method, path, body=None, timeout=None):
            raise mgmt.ProviderError('runtime rejected ' + body['key'])
        with mock.patch.object(mgmt, 'runtime_call', side_effect=echo):
            with self.assertRaises(mgmt.ProviderError) as refused:
                mgmt.provider_connect_key(self.root, 'groq', '  sk-echo-me \n')
        self.assertNotIn('sk-echo-me', str(refused.exception))
        self.assertIn(mgmt.REDACTED, str(refused.exception))

    def test_a_runtime_message_that_repeats_the_pasted_oauth_code_is_scrubbed(self):
        attempt = 'att-1'

        def echo(install_root, method, path, body=None, timeout=None):
            raise mgmt.ProviderError('runtime rejected ' + body['code'])
        with mock.patch.object(mgmt, 'runtime_call', side_effect=echo):
            with self.assertRaises(mgmt.ProviderError) as refused:
                mgmt.provider_oauth_complete(self.root, 'gitlab', attempt, 'pasted-code-42')
        self.assertNotIn('pasted-code-42', str(refused.exception))
        self.assertIn(mgmt.REDACTED, str(refused.exception))

        # A pasted redirect URL: the runtime echoes the parsed code, state or fragment value, never the whole URL.
        url = 'https://example.invalid/cb?code=url-code-77&state=url-state-88#frag-token-99'

        def echo_parts(install_root, method, path, body=None, timeout=None):
            raise mgmt.ProviderError('bad code url-code-77, state url-state-88, fragment frag-token-99')
        with mock.patch.object(mgmt, 'runtime_call', side_effect=echo_parts):
            with self.assertRaises(mgmt.ProviderError) as refused:
                mgmt.provider_oauth_complete(self.root, 'gitlab', attempt, url)
        for secret in ('url-code-77', 'url-state-88', 'frag-token-99'):
            self.assertNotIn(secret, str(refused.exception))
        self.assertIn(mgmt.REDACTED, str(refused.exception))

    def test_numeric_and_boolean_credential_values_count_as_holding_a_secret(self):
        """A credential-named value that is a number or a boolean still makes the entry a secret holder."""
        self.assertTrue(mgmt._has_credential_value({'apiKey': 0}))
        self.assertTrue(mgmt._has_credential_value({'settings': {'token': False}}))
        self.assertFalse(mgmt._has_credential_value({'apiKey': ''}))
        self.assertFalse(mgmt._has_credential_value({'apiKey': None, 'settings': {'token': {}}}))
        self.assertFalse(mgmt._has_credential_value({'keyLabel': 'visible'}))

    def test_untrusted_runtime_shapes_are_a_clean_runtime_error(self):
        """A non-list methods or connections answer is malformed, never a crash."""
        with self.assertRaises(mgmt.RuntimeUnavailable):
            mgmt._provider_view({'id': 'groq', 'methods': 'oops'}, None)
        with self.assertRaises(mgmt.RuntimeUnavailable):
            mgmt._provider_view({'id': 'groq', 'connections': {'id': 'c'}}, None)

    def test_a_cold_integration_view_never_hides_a_stored_credential(self):
        """The per-id integration answers NotFound (cold catalog) while the credential store still holds c1."""
        self.write_config({'local': {'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                     'settings': {'baseURL': 'https://a.example/v1'}}})
        self.credentials = [{'id': 'c1', 'integrationID': 'local'}]
        stored = (self.config / 'opencode.json').read_bytes()
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_runtime):
            # 1. A new base_url on the custom provider is refused: the store says it holds a credential.
            with self.assertRaises(mgmt.CredentialsWouldMove):
                mgmt.provider_put(self.root, 'local', {'name': 'L', 'base_url': 'https://b.example/v1'})
            self.assertEqual((self.config / 'opencode.json').read_bytes(), stored)
            # 2. Advanced JSON on the secret holder is refused, and the file is unchanged.
            with self.assertRaises(mgmt.SettingsError):
                mgmt.provider_config_write(self.root, mgmt.config_revision(stored), {'local': {
                    'name': 'L2', 'package': mgmt.COMPAT_PACKAGES['openai'],
                    'settings': {'baseURL': 'https://a.example/v1'}}})
            # 3. Deleting the custom provider removes c1 from the store.
            self.assertEqual(mgmt.provider_delete(self.root, 'local')['credentials_removed'], 1)
        self.assertEqual(self.credentials, [])

    def test_a_cold_catalog_refuses_an_unverifiable_new_id_and_never_reads_404_as_unknown(self):
        self.catalog_cold = True
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_runtime):
            # A new custom id is checked against the warm catalog. Cold means 503, never "not a known provider".
            # #301: the runtime is reachable here, so the refusal is the not-ready kind, still a RuntimeUnavailable.
            with self.assertRaises(mgmt.RuntimeNotReady) as cold:
                mgmt.provider_put(self.root, 'groq', {'compatibility': 'openai', 'base_url': 'https://a.example/v1'})
            self.assertIsInstance(cold.exception, mgmt.RuntimeUnavailable)
            # A known id matched in a warm catalog is refused as a known provider.
            self.catalog_cold = False
            with self.assertRaises(mgmt.ProviderRefusal):
                mgmt.provider_put(self.root, 'groq', {'compatibility': 'openai', 'base_url': 'https://a.example/v1'})

    def test_a_runtime_not_listing_a_stale_custom_entry_still_lets_it_be_deleted(self):
        self.write_config({'stale': {'name': 'S', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                     'settings': {'baseURL': 'https://a.example/v1'}}})
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_runtime), \
                mock.patch.object(mgmt, '_reload', return_value=True):
            self.assertEqual(mgmt.provider_delete(self.root, 'stale')['credentials_removed'], 0)
        self.assertNotIn('stale', json.loads((self.config / 'opencode.json').read_text(encoding='utf-8'))['providers'])

    def test_a_non_ascii_base_url_is_refused(self):
        with self.assertRaises(mgmt.ManagementError):
            mgmt._base_url('https://ex\u00e4mple.example/v1')

    def test_delete_with_lifecycle_lock_held_issues_no_credential_delete(self):
        self.write_config({'local': {'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                     'settings': {'baseURL': 'https://a.example/v1'}}})
        self.credentials = [{'id': 'c3', 'integrationID': 'local'}]
        # management reads the facade's _lifecycle_lock_held; the parts read their own copy. Hold both, so the refusal
        # is the same whichever reader asks.
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_runtime), \
                mock.patch('lifecycle._lifecycle_lock_held', return_value=True), \
                mock.patch('lifecycle_base._lifecycle_lock_held', return_value=True):
            with self.assertRaises(mgmt.SettingsBusy):
                mgmt.provider_delete(self.root, 'local')
        deletes = [c for c in self.calls if c[0] == 'DELETE']
        self.assertEqual(deletes, [], 'a refused delete must not destroy the credential')


class ProviderApplyDeferralTests(ProviderRuntimeFixture):
    """A provider save while the controller runs is persisted but not hot-reloaded: apply restarts the runtime."""

    def run_write(self, running, write):
        reloads = []

        def reload_spy(install_root, method, path, body=None, timeout=None):
            if method == 'POST' and path == '/api/location/reload':
                reloads.append(path)
                return None
            return self.stub_runtime(install_root, method, path, body, timeout)

        with mock.patch.object(mgmt, 'runtime_call', side_effect=reload_spy), \
                mock.patch('lifecycle.controller_running', return_value=running):
            result = write()
        return result, reloads

    def test_a_save_while_the_controller_runs_is_pending_and_never_reloads(self):
        # A new id: the runtime does not know it until apply, so the UI must not bind a key to it (see ProvidersPage).
        self.write_config({})
        result, reloads = self.run_write(True, lambda: mgmt.provider_put(
            self.root, 'local', {'name': 'L', 'compatibility': 'openai', 'base_url': 'https://a.example/v1'}))
        self.assertEqual(reloads, [], 'no hot reload under a running controller')
        self.assertEqual(result, {'configured': True, 'reloaded': False, 'pending_apply': True})
        self.assertIn('local', json.loads((self.config / 'opencode.json').read_text())['providers'],
                      'the change is still saved')

    def test_a_controller_that_holds_its_lock_without_ready_json_still_defers(self):
        # Startup before every worker is ready, and shutdown after ready.json is removed: no ready marker, but the
        # controller still holds LOCK_EX on state/controller.lock and may run sessions. The real probe must defer.
        import fcntl
        self.write_config({})
        lock = self.root / 'state' / 'controller.lock'
        lock.touch()
        holder = open(lock, 'a+')
        self.addCleanup(holder.close)
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertFalse((self.root / 'state' / 'ready.json').exists())
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_runtime) as calls, \
                mock.patch('lifecycle.controller_running', return_value=False):
            result = mgmt.provider_put(
                self.root, 'local', {'name': 'L', 'compatibility': 'openai', 'base_url': 'https://a.example/v1'})
        self.assertEqual(result, {'configured': True, 'reloaded': False, 'pending_apply': True})
        reloads = [c for c in calls.call_args_list if c.args[2] == '/api/location/reload']
        self.assertEqual(reloads, [], 'no hot reload while the controller process holds its lock')

        # A lock path that is a symlink cannot be probed as a regular file, so the probe cannot decide: defer.
        holder.close()
        lock.unlink()
        target = self.root / 'elsewhere.lock'
        target.touch()
        lock.symlink_to(target)
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_runtime) as calls, \
                mock.patch('lifecycle.controller_running', return_value=False):
            result = mgmt.provider_put(
                self.root, 'local', {'name': 'L', 'compatibility': 'openai', 'base_url': 'https://a.example/v1'})
        self.assertEqual(result['pending_apply'], True, 'an undecidable lock fails closed')
        self.assertEqual([c for c in calls.call_args_list if c.args[2] == '/api/location/reload'], [])

    def test_a_removal_and_advanced_json_while_the_controller_runs_are_pending(self):
        self.write_config({'local': {'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                     'settings': {'baseURL': 'https://a.example/v1'}}})
        result, reloads = self.run_write(True, lambda: mgmt.provider_delete(self.root, 'local'))
        self.assertEqual(reloads, [])
        self.assertEqual(result['pending_apply'], True)
        self.assertIs(result['reloaded'], False)

        self.write_config({'local': {'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                     'settings': {'baseURL': 'https://a.example/v1'}}})
        view = mgmt.provider_config_read(self.root)
        changed = {'local': dict(view['providers']['local'], name='Renamed')}
        result, reloads = self.run_write(True, lambda: mgmt.provider_config_write(self.root, view['revision'], changed))
        self.assertEqual(reloads, [])
        self.assertEqual(result['pending_apply'], True)

    def test_a_stopped_controller_still_hot_reloads_and_records_the_loaded_digest(self):
        self.write_config({})
        live = {'url': 'http://127.0.0.1:4096', 'pid': 7, 'started': 99, 'providers_sha256': 'a' * 64}
        with mock.patch('managed_runtime.live_server_record', return_value=live):
            # The new id is absent from the catalog before the save (it is a new custom id), and present once the
            # reload has run, so the per-id poll that _reload makes succeeds.
            reloaded = []

            def after_reload(install_root, method, path, body=None, timeout=None):
                if method == 'POST' and path == '/api/location/reload':
                    reloaded.append(path)
                    self.catalog['local'] = {'data': {'id': 'local', 'connections': []}}
                    return None
                return self.stub_runtime(install_root, method, path, body, timeout)

            with mock.patch.object(mgmt, 'runtime_call', side_effect=after_reload), \
                    mock.patch('lifecycle.controller_running', return_value=False):
                result = mgmt.provider_put(
                    self.root, 'local', {'name': 'L', 'compatibility': 'openai', 'base_url': 'https://a.example/v1'})
        self.assertEqual(reloaded, ['/api/location/reload'])
        self.assertEqual(result, {'configured': True, 'reloaded': True, 'pending_apply': False})
        marker = json.loads((self.root / 'state' / mr.PROVIDERS_LOADED).read_text(encoding='utf-8'))
        self.assertEqual(marker, {'pid': 7, 'started': 99,
                                  'providers_sha256': mgmt._providers_now(self.root)},
                         'the reloaded file is the digest the live server now serves')
        # The live server started on the old file, but the reload loaded the current one: nothing is pending.
        self.assertIs(mgmt.pending_changes(
            current_config_sha256=None, roles_now=None, controller_marker=None, runtime_record=live,
            providers_now=mgmt._providers_now(self.root), providers_loaded=marker)['providers'], False)


class ProviderConfigPreservationTests(unittest.TestCase):
    """A custom-provider update keeps unaffected entries, settings keys, model fields and top-level keys."""

    def test_existing_model_fields_and_other_keys_survive_a_custom_update(self):
        root = Path(tempfile.mkdtemp(prefix='ac-provider-'))
        self.addCleanup(shutil.rmtree, root, True)
        current = {'name': 'Local', 'package': mgmt.COMPAT_PACKAGES['openai'],
                   'settings': {'baseURL': 'http://127.0.0.1:1/v1', 'apiKey': 'stored', 'headers': {'X-A': '1'}},
                   'models': {'m1': {'modelID': 'm1', 'name': 'Kept', 'limit': {'context': 9}}}}
        entry = mgmt._custom_entry(root, {}, 'local', current, {
            'name': 'Renamed', 'base_url': 'http://127.0.0.1:2/v1', 'models': ['m1', 'm2']})
        self.assertEqual(entry['name'], 'Renamed')
        self.assertEqual(entry['settings']['baseURL'], 'http://127.0.0.1:2/v1')
        self.assertEqual(entry['settings']['apiKey'], 'stored')
        self.assertEqual(entry['settings']['headers'], {'X-A': '1'})
        self.assertEqual(entry['models']['m1'], {'modelID': 'm1', 'name': 'Kept', 'limit': {'context': 9}})
        self.assertEqual(entry['models']['m2'], {'modelID': 'm2', 'name': 'm2'})


RUNTIME_MODEL = {'providerID': 'groq', 'id': 'llama', 'modelID': 'llama-3', 'name': 'Llama 3', 'family': 'llama',
                 'limit': {'context': 8192, 'output': 2048}, 'status': 'active',
                 'capabilities': {'tools': True, 'temperature': True, 'input': ['text'], 'output': ['text']},
                 'variants': [{'id': 'high', 'settings': {'reasoningEffort': 'high'}}],
                 'cost': [{'input': 0.5, 'output': 1.5, 'cache': {'read': 0, 'write': 0}}],
                 'settings': {'apiKey': 'SECRET-VALUE', 'baseURL': 'https://example.invalid/v1'}}


class ModelCatalogTests(ProviderRuntimeFixture):
    """Issue #122: the persisted model catalog, custom models, alias copies and the role catalog check. The runtime is
    stubbed (no network); the controller database is a real current-schema file."""

    def setUp(self):
        super().setUp()
        self.db = self.root / 'state' / storage.DB_NAME
        storage.create_database(self.db, origin='fresh', now=1.0)
        self.catalog_rows = [RUNTIME_MODEL]
        self.env_patch = mock.patch('lifecycle.controller_running', return_value=False)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def stub_models(self, install_root, method, path, body=None, timeout=None):
        if method == 'GET' and path == '/api/model':
            return {'data': list(self.catalog_rows)}
        return self.stub_runtime(install_root, method, path, body, timeout)

    def refresh(self):
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_models):
            return mgmt.models_refresh(self.root)

    def test_normalize_keeps_only_non_secret_metadata_and_nulls_what_the_runtime_does_not_say(self):
        out = mgmt._normalize_model(RUNTIME_MODEL)
        self.assertNotIn('SECRET-VALUE', json.dumps(out))
        self.assertNotIn('settings', out)
        self.assertEqual(out['variants'], ['high'])
        self.assertTrue(out['capabilities']['reasoning'])
        self.assertIsNone(out['capabilities']['structured_output'], 'the runtime reports no structured output')
        self.assertEqual(out['cost'], {'input': 0.5, 'output': 1.5, 'cache_read': 0, 'cache_write': 0},
                         'the runtime reported these cache prices, so they are kept')
        no_cache = dict(RUNTIME_MODEL, cost=[{'input': 0.5, 'output': 1.5}])
        self.assertEqual(mgmt._normalize_model(no_cache)['cost'],
                         {'input': 0.5, 'output': 1.5, 'cache_read': None, 'cache_write': None},
                         'a cost the runtime sent without cache prices keeps them unknown (null)')
        sparse = mgmt._normalize_model({'providerID': 'p', 'id': 'm', 'capabilities': {}, 'variants': [],
                                        'limit': {'output': 5}, 'cost': []})
        self.assertIsNone(sparse['limit']['context'])
        self.assertIsNone(sparse['capabilities']['tools'])
        self.assertIsNone(sparse['cost'])
        self.assertFalse(sparse['capabilities']['reasoning'])

    def test_refresh_replaces_the_catalog_and_a_cold_runtime_leaves_it_untouched(self):
        self.assertEqual(self.refresh(), {'refreshed': 1, 'source': 'runtime'})
        self.assertEqual([m['id'] for m in mgmt.models_list(self.root)['models']], ['llama'])
        self.catalog_rows = []
        # A reachable runtime that is still loading its model list (an empty list) is the cold start: runtime_not_ready
        # (503), not "not reachable" (#301). A 404 from the same reachable runtime is the same cold start.
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_models):
            with self.assertRaises(mgmt.RuntimeNotReady):
                mgmt.models_refresh(self.root)
        with mock.patch.object(mgmt, 'runtime_call', side_effect=mgmt.NotFound('no catalog yet')):
            with self.assertRaises(mgmt.RuntimeNotReady):
                mgmt.models_refresh(self.root)
        # A malformed list is not a cold start: it stays runtime_unavailable.
        with mock.patch.object(mgmt, 'runtime_call', return_value={'data': 'not-a-list'}):
            with self.assertRaises(mgmt.RuntimeUnavailable) as malformed:
                mgmt.models_refresh(self.root)
        self.assertNotIsInstance(malformed.exception, mgmt.RuntimeNotReady)
        self.assertEqual([m['id'] for m in mgmt.models_list(self.root)['models']], ['llama'],
                         'a cold empty answer never clears the cache')
        # The declared models of a managed custom provider are kept even when the runtime does not list them (the managed
        # config is authoritative); a known provider that is no longer listed is purged.
        self.write_config({'local': {'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                     'settings': {'baseURL': 'https://a.example/v1'}}})
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_models):
            mgmt.provider_model_put(self.root, 'local', 'mine', {
                'name': 'Mine', 'limit': {'context': 1000, 'output': 100}, 'cost': {'input': 1.0, 'output': 2.0},
                'capabilities': {'tools': True, 'temperature': True, 'input': ['text'], 'output': ['text']}})
            mgmt.provider_model_put(self.root, 'local', 'mine-alias', {'alias_of': 'groq/llama'})
        # A hand-written declared model with wrong-typed fields (advanced JSON checks only the top level) must not fail
        # the refresh: each wrong field comes out as unknown.
        stored = json.loads((self.config / 'opencode.json').read_text(encoding='utf-8'))
        stored['providers']['local']['models']['odd'] = {'modelID': 5, 'name': 7, 'variants': 5,
                                                         'limit': {'context': 1000.5, 'output': True},
                                                         'capabilities': {'input': 5, 'output': 'text'}, 'cost': 'free'}
        (self.config / 'opencode.json').write_text(json.dumps(stored), encoding='utf-8')
        self.catalog_rows = [dict(RUNTIME_MODEL, providerID='other', id='x')]
        self.refresh()
        self.assertEqual(sorted(k for k in storage.read_model_catalog(self.db)),
                         [('local', 'mine'), ('local', 'mine-alias'), ('local', 'odd'), ('other', 'x')],
                         'declared custom models stay even when unlisted; the unlisted groq rows are purged')
        odd = storage.read_model_catalog(self.db)[('local', 'odd')]
        self.assertEqual((odd['status'], odd['name'], odd['variants'], odd['capabilities']['input'], odd['cost']),
                         ('custom', 'odd', [], [], None), 'a wrong-typed declared field is unknown, not an error')
        self.assertEqual(set(odd['limit'].values()), {None}, 'a fractional or boolean limit is unknown (GET models types '
                         'limits as integers)')
        # The runtime now lists the managed custom model with its own cache 0; its managed cost declares no cache, so the
        # catalog keeps the cache prices unknown (null) rather than the runtime's invented zero. The alias is listed too.
        self.catalog_rows = [dict(RUNTIME_MODEL, providerID='local', id='mine'),
                             dict(RUNTIME_MODEL, providerID='local', id='mine-alias')]
        self.refresh()
        mine = storage.read_model_catalog(self.db)[('local', 'mine')]
        self.assertIsNone(mine['cost']['cache_read'])
        self.assertEqual(mine['cost']['input'], 1.0, 'the declared price is authoritative, not the runtime\'s 0.5')
        # B4: a listed custom model keeps its managed identity after a refresh: status 'custom' (the UI's Edit and Custom
        # badge), its declared name and limits. Only its variants come from the runtime row.
        self.assertEqual(mine['status'], 'custom', 'a refresh must not turn a declared model into a runtime model')
        self.assertEqual(mine['name'], 'Mine')
        self.assertEqual(mine['limit']['context'], 1000)
        self.assertEqual(mine['variants'], ['high'], 'the variants are the runtime\'s (the managed entry wrote none)')
        self.assertTrue(mine['capabilities']['reasoning'])
        # N-new-4: the alias record survives the refresh, and the listing still says what it copies.
        listed = {(m['provider'], m['id']): m for m in mgmt.models_list(self.root)['models']}
        self.assertEqual(listed[('local', 'mine-alias')]['alias_of'], 'groq/llama')
        # N-new-1: the runtime lists the provider but not the declared model 'mine': the row is still kept as declared
        # (status 'custom'), and with no runtime variants its variants are the declared ones (none), never invented.
        self.catalog_rows = [dict(RUNTIME_MODEL, providerID='local', id='mine-alias')]
        self.refresh()
        kept = storage.read_model_catalog(self.db)[('local', 'mine')]
        self.assertEqual((kept['status'], kept['variants'], kept['capabilities']['reasoning']),
                         ('custom', [], False), 'a declared model the runtime does not list keeps its declared row')
        self.assertEqual({m['id']: m['alias_of'] for m in mgmt.models_list(self.root)['models']
                          if m['provider'] == 'local'}['mine-alias'], 'groq/llama')
        # N1: a known provider with only an endpoint override, which the runtime no longer lists, is purged. The managed
        # custom provider and its declared models are kept (the edit adds only the override).
        stored = json.loads((self.config / 'opencode.json').read_text(encoding='utf-8'))
        stored['providers']['groq'] = {'settings': {'baseURL': 'https://override.example/v1'}}
        (self.config / 'opencode.json').write_text(json.dumps(stored), encoding='utf-8')
        self.catalog_rows = [dict(RUNTIME_MODEL, providerID='local', id='mine')]
        self.refresh()
        self.assertIn(('local', 'mine'), storage.read_model_catalog(self.db))
        self.assertNotIn(('groq', 'llama'), storage.read_model_catalog(self.db),
                         'a known provider the runtime does not list is purged even with an endpoint override')

    def test_refresh_while_a_provider_write_holds_the_lock_is_refused_busy(self):
        # A refresh reads the managed config under the provider lock, so a concurrent write makes it busy, not queued.
        self.assertTrue(mgmt.PROVIDER_LOCK.acquire(blocking=False))
        try:
            with self.assertRaises(mgmt.SettingsBusy):
                self.refresh()
        finally:
            mgmt.PROVIDER_LOCK.release()
        self.assertEqual(self.refresh(), {'refreshed': 1, 'source': 'runtime'}, 'the lock is released after the write')

    def test_a_stale_runtime_listing_never_brings_removed_models_back(self):
        # B1: the runtime still lists a model and a provider that were just removed (the save waits for apply). While
        # changes are pending a refresh is refused, so the removed model is not stored; once applied, the stale row of an
        # undeclared model is dropped and roles cannot select it.
        self.write_config({'local': {'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                     'settings': {'baseURL': 'https://a.example/v1'},
                                     'models': {'x': {'modelID': 'x', 'name': 'X'}}}})
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_models):
            mgmt.provider_model_put(self.root, 'local', 'x', {'name': 'X', 'limit': {'context': 1000, 'output': 100},
                                                               'capabilities': {'tools': True, 'temperature': True,
                                                                                'input': ['text'], 'output': ['text']}})
        self.catalog_rows = [dict(RUNTIME_MODEL, providerID='local', id='x'), RUNTIME_MODEL]
        pending_live = {'pid': 7, 'started': 99, 'providers_sha256': 'a' * 64}
        with mock.patch.object(mgmt, '_runtime_record', return_value=pending_live), \
                mock.patch.object(mgmt, '_providers_now', return_value='p' * 64):
            with self.assertRaises(mgmt.ProviderRefusal):
                self.refresh()
        self.assertIn(('local', 'x'), storage.read_model_catalog(self.db), 'a refused refresh writes nothing')
        # The model is removed through the real delete path (a stopped controller applies it at once), and the runtime
        # still lists it in the stale listing; the live runtime then serves the file as it now is.
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_models), \
                mock.patch('lifecycle.controller_running', return_value=False):
            mgmt.provider_model_delete(self.root, 'local', 'x')
        applied_live = dict(pending_live, providers_sha256='p' * 64)
        with mock.patch.object(mgmt, '_runtime_record', return_value=applied_live), \
                mock.patch.object(mgmt, '_providers_now', return_value='p' * 64):
            self.refresh()
        rows = storage.read_model_catalog(self.db)
        self.assertNotIn(('local', 'x'), rows, 'an undeclared model of a managed custom provider is not stored')
        self.assertIn(('groq', 'llama'), rows)
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_models):
            with self.assertRaises(mgmt.ProviderRefusal):
                mgmt.roles_set(self.root, 'oracle', 'local/x')

    def test_advanced_json_removal_purges_only_the_removed_custom_provider(self):
        self.refresh()
        self.write_config({'local': {'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                     'settings': {'baseURL': 'https://a.example/v1'}}})
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_models):
            mgmt.provider_model_put(self.root, 'local', 'alias-x', {'alias_of': 'groq/llama'})
            stored = (self.config / 'opencode.json').read_bytes()
            mgmt.provider_config_write(self.root, mgmt.config_revision(stored), {})
        rows = storage.read_model_catalog(self.db)
        self.assertNotIn(('local', 'alias-x'), rows)
        self.assertEqual(set(rows), {('groq', 'llama')},
                         'the removed custom provider is purged; the known provider rows stay')
        # N3: removing a model id from a kept custom provider (advanced JSON) drops that model's rows and alias record.
        self.write_config({'local': {'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                     'settings': {'baseURL': 'https://a.example/v1'},
                                     'models': {'keep': {'modelID': 'k', 'name': 'K'},
                                                'drop': {'modelID': 'd', 'name': 'D'}}}})
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_models):
            mgmt.provider_model_put(self.root, 'local', 'keep', {'alias_of': 'groq/llama'})
            mgmt.provider_model_put(self.root, 'local', 'drop', {'alias_of': 'groq/llama'})
            stored = (self.config / 'opencode.json').read_bytes()
            kept = json.loads(stored)['providers']['local']
            kept['models'] = {'keep': kept['models']['keep']}
            mgmt.provider_config_write(self.root, mgmt.config_revision(stored), {'local': kept})
        rows = storage.read_model_catalog(self.db)
        self.assertIn(('local', 'keep'), rows, 'a model still in the managed config keeps its row')
        self.assertNotIn(('local', 'drop'), rows, 'a model removed from a kept provider loses its row')
        self.assertEqual(rows[('local', 'keep')]['alias_of'], 'groq/llama')

    def test_provider_put_model_removal_purges_rows_and_alias_records(self):
        # B1: the AI Providers form (provider_put with a models list) removes a model id the same way advanced JSON does:
        # its catalog row and alias record go, and a later role on the removed id is refused as not in the catalog.
        self.refresh()
        self.write_config({'local': {'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                     'settings': {'baseURL': 'https://a.example/v1'}}})
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_models):
            mgmt.provider_model_put(self.root, 'local', 'x', {'alias_of': 'groq/llama'})
            self.assertEqual(storage.read_model_catalog(self.db)[('local', 'x')]['alias_of'], 'groq/llama')
            mgmt.provider_put(self.root, 'local', {'models': []})
            self.assertNotIn(('local', 'x'), storage.read_model_catalog(self.db))
            with self.assertRaises(mgmt.ProviderRefusal):
                mgmt.roles_set(self.root, 'oracle', 'local/x')
            # Re-adding the id as a plain model must not bring the old alias back: the alias record is gone.
            mgmt.provider_put(self.root, 'local', {'models': ['x']})
        conn = sqlite3.connect(self.db)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM model_aliases WHERE provider = 'local' AND model = 'x'")
                         .fetchone()[0], 0, 'the alias record went with the removed id')

    def test_non_finite_runtime_numbers_are_not_stored(self):
        nan = float('nan')
        out = mgmt._normalize_model(dict(RUNTIME_MODEL, limit={'context': float('inf'), 'output': 2048},
                                         cost=[{'input': nan, 'output': 1.5}]))
        self.assertIsNone(out['limit']['context'])
        self.assertIsNone(out['cost']['input'], 'NaN is not a price the catalog keeps')
        self.assertEqual(out['cost']['output'], 1.5)
        with self.assertRaises(mgmt.ManagementError):
            mgmt._non_negative(float('inf'), 'cost.input')

    def test_refresh_refuses_a_database_below_schema_four_without_changing_it(self):
        import sqlite3
        conn = sqlite3.connect(self.db)
        conn.execute('DROP TABLE model_catalog')
        conn.execute('DROP TABLE model_aliases')
        conn.execute('ALTER TABLE tasks DROP COLUMN selection_snapshot')  # a database created before schema 6
        conn.execute('DROP TABLE issue_blockers')
        conn.execute('PRAGMA user_version = 3')
        conn.commit()
        conn.close()
        before = self.db.read_bytes()
        # The management layer maps the lifecycle gate's refusal once (B6): the adapter answers it 409, never 500.
        with self.assertRaises(mgmt.LifecycleRefusal) as caught:
            self.refresh()
        self.assertIsInstance(caught.exception, mgmt.ManagementError)
        self.assertIn(f'controller.db is at schema 3, not {storage.SCHEMA_VERSION}', str(caught.exception))
        self.assertEqual(self.db.read_bytes(), before)

    def test_custom_model_writes_the_verified_shape_and_the_provider_stays_configured(self):
        self.write_config({'local': {'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                     'settings': {'baseURL': 'https://a.example/v1'}}})
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_models):
            result = mgmt.provider_model_put(self.root, 'local', 'fast', {
                'name': 'Fast', 'limit': {'context': 32000, 'output': 4000},
                'cost': {'input': 1.0, 'output': 2.0, 'cache_read': 0.1, 'cache_write': 0.2},
                'capabilities': {'tools': True, 'temperature': True, 'input': ['text'], 'output': ['text']},
                'reasoning_efforts': ['low', 'high']})
        self.assertTrue(result['configured'])
        entry = json.loads((self.config / 'opencode.json').read_text())['providers']['local']['models']['fast']
        self.assertEqual(entry['modelID'], 'fast')
        self.assertEqual(entry['limit'], {'context': 32000, 'output': 4000})
        self.assertEqual(entry['cost'], [{'input': 1.0, 'output': 2.0, 'cache': {'read': 0.1, 'write': 0.2}}])
        # Without cache prices given, none is written (the runtime fills its own zero); nothing is invented.
        mgmt.provider_model_put(self.root, 'local', 'plain', {
            'name': 'Plain', 'limit': {'context': 1000, 'output': 100}, 'cost': {'input': 1.0, 'output': 2.0},
            'capabilities': {'tools': True, 'temperature': True, 'input': ['text'], 'output': ['text']}})
        plain = json.loads((self.config / 'opencode.json').read_text())['providers']['local']['models']['plain']
        self.assertEqual(plain['cost'], [{'input': 1.0, 'output': 2.0}])
        self.assertIsNone(storage.read_model_catalog(self.db)[('local', 'plain')]['cost']['cache_read'])
        with self.assertRaises(mgmt.ManagementError):
            mgmt.provider_model_put(self.root, 'local', 'half', {
                'name': 'H', 'limit': {'context': 1000, 'output': 100}, 'cost': {'input': 1.0, 'output': 2.0,
                                                                                 'cache_read': 0.1},
                'capabilities': {'tools': True, 'temperature': True, 'input': ['text'], 'output': ['text']}})
        self.assertEqual(entry['variants'], [{'id': 'low', 'settings': {'reasoningEffort': 'low'}},
                                             {'id': 'high', 'settings': {'reasoningEffort': 'high'}}])
        row = storage.read_model_catalog(self.db)[('local', 'fast')]
        self.assertEqual(row['variants'], ['low', 'high'])

    def test_reasoning_efforts_are_refused_for_an_anthropic_compatible_provider(self):
        self.write_config({'ant': {'name': 'A', 'package': mgmt.COMPAT_PACKAGES['anthropic'],
                                   'settings': {'baseURL': 'https://a.example/v1'}}})
        with self.assertRaises(mgmt.ManagementError):
            mgmt.provider_model_put(self.root, 'ant', 'm', {
                'name': 'M', 'limit': {'context': 1, 'output': 1},
                'capabilities': {'tools': True, 'temperature': True, 'input': ['text'], 'output': ['text']},
                'reasoning_efforts': ['high']})

    def test_known_provider_takes_no_model_writes(self):
        self.write_config({})
        with self.assertRaises(mgmt.NotFound):
            mgmt.provider_model_put(self.root, 'groq', 'm', {'name': 'M'})

    def test_unknown_capability_or_bad_limit_is_refused_before_any_write(self):
        self.write_config({'local': {'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                     'settings': {'baseURL': 'https://a.example/v1'}}})
        before = (self.config / 'opencode.json').read_bytes()
        good_caps = {'tools': True, 'temperature': True, 'input': ['text'], 'output': ['text']}
        bad = (
            {'limit': {'context': 0, 'output': 1}, 'capabilities': good_caps},
            {'limit': {'context': 1, 'output': 1}, 'capabilities': {**good_caps, 'reasoning': True}},
            {'limit': {'context': 1, 'output': 1}, 'capabilities': {**good_caps, 'input': ['hologram']}},
        )
        for body in bad:
            with self.subTest(body=body):
                with self.assertRaises(mgmt.ManagementError):
                    mgmt.provider_model_put(self.root, 'local', 'm', body)
        self.assertEqual((self.config / 'opencode.json').read_bytes(), before)

    def test_alias_copies_metadata_but_not_variants_and_is_recorded(self):
        self.refresh()
        self.write_config({'local': {'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                     'settings': {'baseURL': 'https://a.example/v1'}}})
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_models):
            mgmt.provider_model_put(self.root, 'local', 'alias-x', {'alias_of': 'groq/llama'})
        entry = json.loads((self.config / 'opencode.json').read_text())['providers']['local']['models']['alias-x']
        self.assertEqual(entry['modelID'], 'alias-x', 'the alias id is the API identifier the managed entry sends')
        # The source reports cache prices 0/0, so the alias copies those real values; nothing is invented.
        self.assertEqual(entry['cost'], [{'input': 0.5, 'output': 1.5, 'cache': {'read': 0, 'write': 0}}])
        no_cache = dict(RUNTIME_MODEL, id='nocache', cost=[{'input': 2.0, 'output': 3.0}])
        self.catalog_rows = [no_cache]
        self.refresh()
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_models):
            mgmt.provider_model_put(self.root, 'local', 'alias-nc', {'alias_of': 'groq/nocache'})
        nc = json.loads((self.config / 'opencode.json').read_text())['providers']['local']['models']['alias-nc']
        self.assertEqual(nc['cost'], [{'input': 2.0, 'output': 3.0}], 'no cache prices known: none written')
        self.assertEqual(entry['limit'], {'context': 8192, 'output': 2048})
        self.assertNotIn('variants', entry)
        self.assertEqual(entry['capabilities']['tools'], True)
        row = storage.read_model_catalog(self.db)[('local', 'alias-x')]
        self.assertEqual(row['variants'], [])
        conn = __import__('sqlite3').connect(self.db)
        self.assertEqual(conn.execute("SELECT source_provider, source_model FROM model_aliases WHERE model = 'alias-x'")
                         .fetchall(), [('groq', 'llama')])
        conn.close()

    def test_deleting_a_custom_provider_purges_its_catalog_rows_and_alias_records(self):
        self.refresh()
        self.write_config({'local': {'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                     'settings': {'baseURL': 'https://a.example/v1'}}})
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_models):
            mgmt.provider_model_put(self.root, 'local', 'alias-x', {'alias_of': 'groq/llama'})
        self.assertIn(('local', 'alias-x'), storage.read_model_catalog(self.db))
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_models), \
                mock.patch.object(mgmt, '_reload', return_value=True):
            mgmt.provider_delete(self.root, 'local')
        rows = storage.read_model_catalog(self.db)
        self.assertFalse([key for key in rows if key[0] == 'local'], 'a removed provider leaves no catalog rows')
        self.assertIn(('groq', 'llama'), rows, 'the runtime-listed rows of other providers stay')
        conn = __import__('sqlite3').connect(self.db)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM model_aliases WHERE provider = 'local'").fetchone()[0], 0)
        conn.close()

    def test_alias_of_a_model_the_catalog_lacks_or_without_real_flags_is_refused(self):
        self.write_config({'local': {'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                     'settings': {'baseURL': 'https://a.example/v1'}}})
        with self.assertRaises(mgmt.ProviderRefusal):
            mgmt.provider_model_put(self.root, 'local', 'x', {'alias_of': 'groq/missing'})
        sparse = dict(RUNTIME_MODEL, id='sparse', capabilities={'input': ['text'], 'output': ['text']})
        self.catalog_rows = [sparse]
        self.refresh()
        with self.assertRaises(mgmt.ProviderRefusal):
            mgmt.provider_model_put(self.root, 'local', 'x', {'alias_of': 'groq/sparse'})
        # A source that reports the flags but no modalities is refused too: nothing defaults to ['text'].
        no_modes = dict(RUNTIME_MODEL, id='nomodes', capabilities={'tools': True, 'temperature': True})
        self.catalog_rows = [no_modes]
        self.refresh()
        with self.assertRaises(mgmt.ProviderRefusal):
            mgmt.provider_model_put(self.root, 'local', 'x', {'alias_of': 'groq/nomodes'})

    def test_delete_removes_the_model_and_its_alias_record_and_refuses_while_a_role_uses_it(self):
        self.refresh()
        self.write_config({'local': {'name': 'L', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                     'settings': {'baseURL': 'https://a.example/v1'},
                                     'models': {'m': {'modelID': 'm', 'name': 'm'}}}})
        store = storage.Store(self.db)
        self.addCleanup(store.close)
        with store.write() as tx:
            tx.put_model('local', 'm', {'name': 'm', 'variants': []})
            tx.set_role_model('fixer', 'local/m')
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_models):
            with self.assertRaises(mgmt.ProviderRefusal):
                mgmt.provider_model_delete(self.root, 'local', 'm')
            with store.write() as tx:
                tx.set_role_model('fixer', None)
            mgmt.provider_model_delete(self.root, 'local', 'm')
        self.assertNotIn(('local', 'm'), storage.read_model_catalog(self.db))

    def test_roles_set_accepts_only_catalog_models_and_catalog_variants(self):
        self.refresh()
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub_models):
            with self.assertRaises(mgmt.ProviderRefusal):
                mgmt.roles_set(self.root, 'oracle', 'groq/unknown')
            with self.assertRaises(mgmt.SettingsError) as caught:
                mgmt.roles_set(self.root, 'oracle', 'groq/llama', 'turbo')
            self.assertIn('supported: high', str(caught.exception))
            self.assertEqual(mgmt.roles_list(self.root)['roles']['oracle'], None, 'a refused role writes nothing')
            mgmt.roles_set(self.root, 'oracle', 'groq/llama', 'high')
        self.assertEqual(mgmt.roles_list(self.root)['roles']['oracle'], {'model': 'groq/llama', 'variant': 'high'})


class McpServerTests(unittest.TestCase):
    """The MCP management API (issue #123) with runtime_call stubbed: no network, no runtime, no OpenCode."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / 'install'
        self.config = self.root / 'state' / 'runtime' / 'config'
        self.config.mkdir(parents=True, mode=0o700)
        env = mock.patch.dict(os.environ, {'AUTOCONTROLLER_RUNTIME_STATE': str(self.root / 'state' / 'runtime')})
        env.start()
        self.addCleanup(env.stop)
        self.rows = []  # GET /api/mcp rows (the runtime's status per server)
        self.labels = ['context7_resolve_library_id', 'exa_web_search_exa', 'bash']  # the throwaway session's tool labels
        self.calls = []
        self.session_deleted = []

    def write_config(self, doc):
        path = self.config / 'opencode.json'
        path.write_text(json.dumps(doc), encoding='utf-8')
        return path

    def stub(self, install_root, method, path, body=None, timeout=None, query=''):
        self.calls.append((method, path, query))
        if path == '/api/mcp':
            return {'data': self.rows}
        if path.startswith('/api/session/') and method == 'DELETE':
            self.session_deleted.append(path.rsplit('/', 1)[-1])
            return None
        if path == '/api/session' and method == 'POST':
            return {'data': body}
        if path.startswith('/api/experimental/session/') and path.endswith('/context/usage'):
            return {'data': {'prompt': {'tools': [{'label': label} for label in self.labels]}}}
        raise mgmt.RuntimeUnavailable('stub has no answer for ' + path)

    def test_list_always_shows_the_config_and_marks_a_down_runtime(self):
        self.write_config({'mcp': {'servers': {'exa': {'type': 'remote', 'url': 'https://mcp.exa.ai/mcp'}}}})
        with mock.patch.object(mgmt, 'runtime_call', side_effect=mgmt.RuntimeUnavailable('down')):
            out = mgmt.mcp_list(self.root)
        self.assertEqual([s['name'] for s in out['servers']], ['exa'])
        self.assertIsNone(out['servers'][0]['status'])
        self.assertEqual(out['runtime_error'], 'down')
        self.assertTrue(out['servers'][0]['integration_id'].startswith('mcp_'))
        self.assertEqual(len(out['servers'][0]['integration_id']), len('mcp_') + 16)

    def test_list_polls_a_cold_location_then_merges_runtime_status(self):
        self.write_config({'mcp': {'servers': {'exa': {'type': 'remote', 'url': 'https://mcp.exa.ai/mcp'}},
                                   'legacy-tool': {'type': 'local', 'command': ['echo', 'x']}}})
        # Two cold answers (an empty list), then the warm list: the poll waits for it and never reports cold as "no servers".
        warm = [{'name': 'exa', 'status': {'status': 'connected'}},
                {'name': 'legacy-tool', 'status': {'status': 'failed', 'error': 'boom'}}]
        answers = [{'data': []}, {'data': []}, {'data': warm}]

        def read(install_root, method, path, body=None, timeout=None, query=''):
            if path == '/api/mcp':
                return answers.pop(0)
            raise mgmt.RuntimeUnavailable('unexpected ' + path)
        with mock.patch.object(mgmt, 'runtime_call', side_effect=read), \
                mock.patch.object(mgmt.time, 'sleep') as sleep:
            out = mgmt.mcp_list(self.root)
        self.assertEqual(sleep.call_count, 2)
        by_name = {s['name']: s for s in out['servers']}
        self.assertEqual(by_name['exa']['status'], {'status': 'connected'})
        self.assertEqual(by_name['legacy-tool']['source'], 'legacy')
        self.assertEqual(by_name['legacy-tool']['status'], {'status': 'failed', 'error': 'boom'})
        self.assertIsNone(out['runtime_error'])

    def test_put_preserves_other_keys_legacy_entries_and_restores_redacted_secrets(self):
        # The URL carries a query secret: the display masks it, and a write that sends the mask back must keep the real URL.
        secret_url = 'https://mcp.example.test/mcp?key=url-secret'
        self.write_config({'$schema': 'https://opencode.ai/config.json', 'theme': 'dark',
                           'mcp': {'servers': {'exa': {'type': 'remote', 'url': secret_url,
                                                       'headers': {'x-api-key': 'real-secret'}}},
                                   'legacy-tool': {'type': 'local', 'command': ['echo']}}})
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub):
            shown = mgmt.mcp_config_read(self.root)['mcp']['servers']['exa']
            self.assertNotIn('real-secret', json.dumps(shown))
            self.assertNotIn('url-secret', json.dumps(shown))
            self.assertEqual(shown['headers']['x-api-key'], mgmt.REDACTED)
            # The client sends the placeholder and the masked URL back: both restore to the stored values.
            body = {'type': 'remote', 'url': shown['url'], 'headers': {'x-api-key': mgmt.REDACTED}}
            out = mgmt.mcp_put(self.root, 'exa', body)
        stored = json.loads((self.config / 'opencode.json').read_text(encoding='utf-8'))
        self.assertEqual(stored['mcp']['servers']['exa']['headers']['x-api-key'], 'real-secret')
        self.assertEqual(stored['mcp']['servers']['exa']['url'], secret_url)
        self.assertEqual(stored['mcp']['legacy-tool'], {'type': 'local', 'command': ['echo']})
        self.assertEqual(stored['theme'], 'dark')
        self.assertEqual(stored['$schema'], 'https://opencode.ai/config.json')
        self.assertNotIn('real-secret', json.dumps(out))

    def test_put_and_delete_never_reload_the_runtime(self):
        self.write_config({'mcp': {'servers': {}}})
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub):
            mgmt.mcp_put(self.root, 'local-tool', {'type': 'local', 'command': ['echo', 'x']})
            mgmt.mcp_delete(self.root, 'local-tool')
        # The runtime watches the file: an MCP write must not reload the location (that cancels pending prompts).
        self.assertEqual([c for c in self.calls if c[1] == '/api/location/reload'], [])

    def test_a_new_server_cannot_take_a_built_in_tool_prefix_but_an_existing_one_is_kept(self):
        # Issue #359: the plugin matches a tool key by its server prefix, so a built-in prefix is
        # refused on a NEW add only. An existing server with such a name is not refused (an install keeps starting).
        self.write_config({})
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub):
            for name in ('artifact', 'automation', 'external', 'generate', 'machine', 'opencode', 'request',
                         'opencode_session'):
                entry = {'type': 'local', 'command': ['x']}
                with self.subTest(name=name, path='server'), self.assertRaisesRegex(mgmt.McpError, 'built-in tool'):
                    mgmt.mcp_put(self.root, name, entry)
                revision = mgmt.mcp_config_read(self.root)['revision']
                with self.subTest(name=name, path='advanced JSON'), self.assertRaisesRegex(mgmt.McpError, 'built-in tool'):
                    mgmt.mcp_config_write(self.root, revision, {'servers': {name: entry}})
                with self.subTest(name=name, path='legacy entry'), self.assertRaisesRegex(mgmt.McpError, 'built-in tool'):
                    mgmt.mcp_config_write(self.root, revision, {name: entry})
        self.write_config({'mcp': {'servers': {'automation': {'type': 'local', 'command': ['x']}}}})
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub):
            mgmt.mcp_put(self.root, 'automation', {'type': 'local', 'command': ['y']})
        saved = json.loads((self.config / 'opencode.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['mcp']['servers']['automation']['command'], ['y'], 'an existing server is still editable')

    def test_validation_refuses_bad_entries_and_names(self):
        self.write_config({})
        bad = [
            ('task', {'type': 'local', 'command': ['x']}, 'reserved'),
            ('ast_grep', {'type': 'local', 'command': ['x']}, 'reserved'),
            ('Bad_Name', {'type': 'local', 'command': ['x']}, 'a server name'),
            ('exa', {'type': 'remote', 'url': 'https://u:p@mcp.example/mcp'}, 'credentials'),
            ('exa', {'type': 'remote', 'url': 'ftp://mcp.example/mcp'}, 'http or https'),
            ('exa', {'type': 'remote', 'url': 'https://mcp.example/mcp', 'enabled': True}, 'use "disabled"'),
            ('exa', {'type': 'local', 'command': []}, 'non-empty'),
            ('exa', {'type': 'local', 'command': ['x'], 'url': 'https://mcp.example'}, 'remote servers only'),
            ('exa', {'type': 'remote', 'url': 'https://mcp.example', 'headers': {'a': 1}}, 'text values'),
            ('exa', {'type': 'remote', 'url': 'https://mcp.example', 'oauth': {'token': 'x'}}, 'oauth'),
            ('exa', {'type': 'remote', 'url': 'https://mcp.example', 'timeout': -1}, 'timeout'),
            ('exa', {'type': 'remote', 'url': 'https://mcp.example', 'disabled': 'yes'}, 'true or false'),
            ('exa', {'type': 'remote', 'url': 'https://mcp.example', 'protocol': 'x'}, 'protocol'),
        ]
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub):
            for name, body, message in bad:
                with self.subTest(name=name, body=body):
                    with self.assertRaisesRegex(mgmt.SettingsError, message):
                        mgmt.mcp_put(self.root, name, body)

    def test_gh_grep_can_be_disabled_and_re_added_under_its_default_name(self):
        # Issue #141: the underscore name is valid, so an operator who deleted gh_grep can add it back. A disable keeps the url.
        path = self.write_config({})
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub):
            mgmt.mcp_put(self.root, 'gh_grep', {'type': 'remote', 'url': 'https://mcp.grep.app'})
            mgmt.mcp_put(self.root, 'gh_grep', {'type': 'remote', 'url': 'https://mcp.grep.app', 'disabled': True})
        stored = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(stored['mcp']['servers']['gh_grep'], {'type': 'remote', 'url': 'https://mcp.grep.app', 'disabled': True})

    def test_put_refuses_a_legacy_name_and_delete_refuses_legacy_or_absent(self):
        self.write_config({'mcp': {'legacy-tool': {'type': 'local', 'command': ['x']}}})
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub):
            with self.assertRaisesRegex(mgmt.SettingsError, 'legacy entry'):
                mgmt.mcp_put(self.root, 'legacy-tool', {'type': 'local', 'command': ['y']})
            with self.assertRaises(mgmt.NotFound):
                mgmt.mcp_delete(self.root, 'legacy-tool')
            with self.assertRaises(mgmt.NotFound):
                mgmt.mcp_delete(self.root, 'absent')

    def test_advanced_json_refuses_a_stale_revision_and_keeps_other_keys(self):
        path = self.write_config({'theme': 'dark', 'mcp': {'servers': {}}})
        revision = mgmt.config_revision(path.read_bytes())
        new = {'servers': {'exa': {'type': 'remote', 'url': 'https://mcp.exa.ai/mcp'}}}
        out = mgmt.mcp_config_write(self.root, revision, new)
        stored = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(stored['theme'], 'dark')
        self.assertEqual(stored['mcp'], new)
        with self.assertRaises(mgmt.SettingsConflict):
            mgmt.mcp_config_write(self.root, revision, new)
        self.assertEqual(out['mcp']['servers']['exa']['url'], 'https://mcp.exa.ai/mcp')

    def test_advanced_json_refuses_task_and_bad_entries(self):
        path = self.write_config({'mcp': {'servers': {}}})
        revision = mgmt.config_revision(path.read_bytes())
        for body in ({'servers': {'task': {'type': 'local', 'command': ['x']}}},
                     {'task': {'type': 'local', 'command': ['x']}},
                     {'servers': {'exa': {'type': 'remote', 'url': 'not a url'}}},
                     {'servers': []}):
            with self.subTest(body=body):
                with self.assertRaises(mgmt.SettingsError):
                    mgmt.mcp_config_write(self.root, revision, body)

    def test_providers_digest_is_not_changed_by_an_mcp_write(self):
        self.write_config({'providers': {'groq': {'settings': {'baseURL': 'https://api.example/v1'}}},
                           'mcp': {'servers': {}}})
        before = mgmt._providers_now(self.root)
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub):
            mgmt.mcp_put(self.root, 'local-tool', {'type': 'local', 'command': ['echo', 'x']})
        self.assertEqual(mgmt._providers_now(self.root), before)

    def test_tools_map_labels_to_the_longest_server_prefix_and_always_delete_the_session(self):
        self.write_config({'mcp': {'servers': {'context7': {'type': 'remote', 'url': 'https://mcp.context7.com/mcp'},
                                               'exa': {'type': 'remote', 'url': 'https://mcp.exa.ai/mcp'}}}})
        self.rows = [{'name': 'context7', 'status': {'status': 'connected'}}]
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub):
            out = mgmt.mcp_tools(self.root, 'context7')
        self.assertEqual(out['tools'], ['context7_resolve_library_id'])
        self.assertEqual(len(self.session_deleted), 1)
        created = [c for c in self.calls if c[0] == 'POST' and c[1] == '/api/session']
        self.assertEqual(len(created), 1)
        # Every session call (create, usage and the DELETE) is scoped to the same management location.
        session_calls = [c for c in self.calls if c[1].startswith('/api/session') or '/api/experimental/session/' in c[1]]
        self.assertEqual({c[0] for c in session_calls}, {'POST', 'GET', 'DELETE'})
        queries = {c[2] for c in session_calls}
        self.assertEqual(len(queries), 1, queries)
        self.assertIn('location%5Bdirectory%5D=', next(iter(queries)))
        self.assertTrue(next(iter(queries)))

    def test_an_overlapping_server_name_owns_its_own_tools(self):
        # L1: `gh` is a prefix of `gh_grep`; the longest server name owns the label, so `gh` lists none of gh_grep's tools.
        self.write_config({'mcp': {'servers': {'gh': {'type': 'remote', 'url': 'https://example.test/gh'},
                                               'gh_grep': {'type': 'remote', 'url': 'https://mcp.grep.app'}}}})
        self.rows = [{'name': 'gh_grep', 'status': {'status': 'connected'}}]
        self.labels = ['gh_grep_searchGitHub', 'gh_other']
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub):
            self.assertEqual(mgmt.mcp_tools(self.root, 'gh_grep')['tools'], ['gh_grep_searchGitHub'])
            self.rows = [{'name': 'gh', 'status': {'status': 'connected'}}]
            self.assertEqual(mgmt.mcp_tools(self.root, 'gh')['tools'], ['gh_other'])

    def test_test_polls_through_pending_until_the_runtime_settles(self):
        # The runtime reports `pending` while a connect is in flight. A test that returns on the first answer (pending)
        # would report a connect that has not finished; the poll must continue until a settled status.
        self.write_config({'mcp': {'servers': {'exa': {'type': 'remote', 'url': 'https://mcp.exa.ai/mcp'}}}})
        script = [[{'name': 'exa', 'status': {'status': 'pending'}}],
                  [{'name': 'exa', 'status': {'status': 'pending'}}],
                  [{'name': 'exa', 'status': {'status': 'connected'}}]]
        polls = []

        def runtime(install_root, method, path, body=None, timeout=None, query=''):
            if path == '/api/mcp':
                polls.append(1)
                return {'data': script[min(len(polls), len(script)) - 1]}
            return None
        with mock.patch.object(mgmt, 'runtime_call', side_effect=runtime), \
                mock.patch.object(mgmt, 'MCP_TEST_DEADLINE_SECONDS', 60.0), \
                mock.patch.object(mgmt, 'MCP_STATUS_POLL_SECONDS', 0.0):
            out = mgmt.mcp_test(self.root, 'exa')
        self.assertEqual(out['status'], {'status': 'connected'})
        self.assertEqual(len(polls), 3, 'the poll must keep waiting through pending answers')

    def test_test_returns_the_last_real_status_at_the_deadline_never_a_connecting_one(self):
        self.write_config({'mcp': {'servers': {'exa': {'type': 'remote', 'url': 'https://mcp.exa.ai/mcp'}}}})

        def runtime(install_root, method, path, body=None, timeout=None, query=''):
            if path == '/api/experimental/mcp/exa/connect':
                return None  # the connect call itself: the poll below decides the answer
            if path == '/api/mcp':
                return {'data': self.rows}
            raise mgmt.RuntimeUnavailable('unexpected ' + path)
        fast = [mock.patch.object(mgmt, 'runtime_call', side_effect=runtime),
                mock.patch.object(mgmt, 'MCP_TEST_DEADLINE_SECONDS', 0.0),
                mock.patch.object(mgmt, 'MCP_STATUS_POLL_SECONDS', 0.0)]
        for patch in fast:
            patch.start()
            self.addCleanup(patch.stop)
        self.rows = [{'name': 'exa', 'status': {'status': 'pending'}}]
        self.assertEqual(mgmt.mcp_test(self.root, 'exa')['status'], {'status': 'pending'})
        # A cold location (an empty list) is the list-not-ready error, not a made-up status: the caller retries.
        self.rows = []
        with mock.patch.object(mgmt, 'MCP_STATUS_DEADLINE_SECONDS', 0.0), \
                self.assertRaisesRegex(mgmt.RuntimeUnavailable, 'not ready yet'):
            mgmt.mcp_test(self.root, 'exa')

    def test_tools_for_a_server_that_is_not_connected_are_empty_and_make_no_session(self):
        self.write_config({'mcp': {'servers': {'exa': {'type': 'remote', 'url': 'https://mcp.exa.ai/mcp'}}}})
        self.rows = [{'name': 'exa', 'status': {'status': 'failed', 'error': 'connect refused'}}]
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub):
            out = mgmt.mcp_tools(self.root, 'exa')
        self.assertEqual(out, {'name': 'exa', 'status': {'status': 'failed', 'error': 'connect refused'}, 'tools': []})
        self.assertEqual([c for c in self.calls if c[1] == '/api/session'], [])

    def test_a_connect_that_outlasts_the_runtime_timeout_is_polled_not_a_refusal(self):
        # A connect that blocks past RUNTIME_TIMEOUT is left to the status poll: the poll sees pending, then connected,
        # and the answer is that status, never a 503. A runtime that is down fails the poll: still a 503.
        self.write_config({'mcp': {'servers': {'exa': {'type': 'remote', 'url': 'https://mcp.exa.ai/mcp'}}}})
        rows = [[{'name': 'exa', 'status': {'status': 'pending'}}], [{'name': 'exa', 'status': {'status': 'connected'}}]]

        def slow_connect(install_root, method, path, body=None, timeout=None, query=''):
            if path == '/api/experimental/mcp/exa/connect':
                raise mgmt.RuntimeUnavailable('runtime did not answer: TimeoutError')
            if path == '/api/mcp':
                return {'data': rows.pop(0) if len(rows) > 1 else rows[0]}
            raise mgmt.RuntimeUnavailable('unexpected ' + path)
        with mock.patch.object(mgmt, 'runtime_call', side_effect=slow_connect), \
                mock.patch.object(mgmt, 'MCP_STATUS_POLL_SECONDS', 0.0):
            self.assertEqual(mgmt.mcp_test(self.root, 'exa')['status'], {'status': 'connected'})

        def down(install_root, method, path, body=None, timeout=None, query=''):
            raise mgmt.RuntimeUnavailable('runtime did not answer: ConnectionRefusedError')
        with mock.patch.object(mgmt, 'runtime_call', side_effect=down), \
                self.assertRaises(mgmt.RuntimeUnavailable):
            mgmt.mcp_test(self.root, 'exa')

    def test_test_refuses_a_disabled_server_without_calling_the_runtime(self):
        self.write_config({'mcp': {'servers': {'exa': {'type': 'remote', 'url': 'https://mcp.exa.ai/mcp',
                                                       'disabled': True}}}})
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub):
            with self.assertRaisesRegex(mgmt.SettingsError, 'disabled'):
                mgmt.mcp_test(self.root, 'exa')
        self.assertEqual(self.calls, [])

    def test_runtime_error_text_never_echoes_a_stored_secret(self):
        # A failed connect can echo the header value, an environment value or a URL secret: all must be removed.
        self.write_config({'mcp': {'servers': {'exa': {
            'type': 'remote', 'url': 'https://mcp.example.test/mcp?key=url-secret-9',
            'headers': {'x-api-key': 'header-secret-7'}}}}})
        echoed = ('connect failed for https://mcp.example.test/mcp?key=url-secret-9 '
                  'with header header-secret-7 and Bearer tok-abc123')
        self.rows = [{'name': 'exa', 'status': {'status': 'failed', 'error': echoed}}]
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub):
            status = mgmt.mcp_list(self.root)['servers'][0]['status']
        self.assertEqual(status['status'], 'failed')
        for secret in ('url-secret-9', 'header-secret-7', 'tok-abc123'):
            self.assertNotIn(secret, status['error'])
        self.assertIn(mgmt.REDACTED, status['error'])

    def test_advanced_json_round_trip_keeps_legacy_urls_secrets_and_the_runtime_timeout(self):
        # B1 and B2: read the advanced JSON and write it back unchanged. Masked legacy URLs and placeholders restore,
        # and the runtime's `timeout` setting is not a server, so the stored bytes stay semantically equal.
        original = {'servers': {'exa': {'type': 'remote', 'url': 'https://mcp.exa.ai/mcp',
                                        'headers': {'X-Custom-Pat': 'pat-value-1'}}},
                    'timeout': {'startup': 1000, 'catalog': 2000, 'execution': 3000},
                    'legacy-remote': {'type': 'remote', 'url': 'https://mcp.legacy.test/mcp?key=legacy-url-secret',
                                      'headers': {'Authorization': 'legacy-auth-2'}}}
        path = self.write_config({'$schema': 'https://opencode.ai/config.json', 'mcp': original})
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub):
            read = mgmt.mcp_config_read(self.root)
            shown = json.dumps(read)
            for secret in ('legacy-url-secret', 'pat-value-1', 'legacy-auth-2'):
                self.assertNotIn(secret, shown)
            mgmt.mcp_config_write(self.root, read['revision'], read['mcp'])
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['mcp'], original)

    def test_runtime_timeout_is_a_setting_not_a_server_and_both_forms_are_checked(self):
        # B2: mcp.timeout (a number or an object of startup, catalog and execution) is never listed as a server.
        self.write_config({'mcp': {'timeout': 5000,
                                   'servers': {'exa': {'type': 'remote', 'url': 'https://mcp.exa.ai/mcp'}}}})
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub):
            self.assertEqual([s['name'] for s in mgmt.mcp_list(self.root)['servers']], ['exa'])
            self.assertEqual(mgmt.mcp_config_read(self.root)['mcp']['timeout'], 5000)
            for call in (lambda: mgmt.mcp_tools(self.root, 'timeout'), lambda: mgmt.mcp_test(self.root, 'timeout')):
                with self.assertRaises(mgmt.NotFound):
                    call()
            # The object form is accepted at the top level and passes through display unchanged.
            obj = {'startup': 1000, 'catalog': 2000, 'execution': 3000}
            state = mgmt.mcp_config_read(self.root)
            out = mgmt.mcp_config_write(self.root, state['revision'], {**state['mcp'], 'timeout': obj})
            self.assertEqual(out['mcp']['timeout'], obj)
            # Refused at the top level: a non-positive or non-numeric value, an unknown key, an empty object.
            for bad in (0, -5, True, {'startup': 1000, 'bogus': 5}, {'startup': 0}, {}):
                with self.subTest(top_level=bad):
                    state = mgmt.mcp_config_read(self.root)
                    with self.assertRaisesRegex(mgmt.SettingsError, 'timeout'):
                        mgmt.mcp_config_write(self.root, state['revision'], {**state['mcp'], 'timeout': bad})
            # Entry-level timeouts follow the same rule: the object keys are the three runtime keys only.
            with self.assertRaisesRegex(mgmt.SettingsError, 'timeout'):
                mgmt.mcp_put(self.root, 'exa', {'type': 'remote', 'url': 'https://mcp.exa.ai/mcp',
                                                'timeout': {'startup': 1, 'bogus': 2}})
            mgmt.mcp_put(self.root, 'exa', {'type': 'remote', 'url': 'https://mcp.exa.ai/mcp', 'timeout': 3000})
            mgmt.mcp_put(self.root, 'exa', {'type': 'remote', 'url': 'https://mcp.exa.ai/mcp', 'timeout': obj})
        stored = json.loads((self.config / 'opencode.json').read_text(encoding='utf-8'))
        self.assertEqual(stored['mcp']['timeout'], obj)
        self.assertEqual(stored['mcp']['servers']['exa']['timeout'], obj)

    def test_every_header_and_environment_value_is_hidden_whatever_its_name(self):
        # B3: a header or environment value is a secret whatever its key (X-Custom-Pat, GITHUB_PAT).
        secret_header, secret_env = 'hdr-value-XYZ', 'env-value-QRS'
        path = self.write_config({'mcp': {'servers': {
            'remote-one': {'type': 'remote', 'url': 'https://mcp.example.test/mcp',
                           'headers': {'X-Custom-Pat': secret_header, 'Accept': 'text/plain'}},
            'local-one': {'type': 'local', 'command': ['echo', 'x'], 'environment': {'GITHUB_PAT': secret_env}}}}})
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub):
            shown = mgmt.mcp_config_read(self.root)
            text = json.dumps(shown) + json.dumps(mgmt.mcp_list(self.root))
            self.assertNotIn(secret_header, text)
            self.assertNotIn(secret_env, text)
            self.assertEqual(shown['mcp']['servers']['remote-one']['headers']['X-Custom-Pat'], mgmt.REDACTED)
            self.assertEqual(shown['mcp']['servers']['local-one']['environment']['GITHUB_PAT'], mgmt.REDACTED)
            # The displayed entries PUT back unchanged keep the stored values, by key.
            mgmt.mcp_put(self.root, 'remote-one', shown['mcp']['servers']['remote-one'])
            mgmt.mcp_put(self.root, 'local-one', shown['mcp']['servers']['local-one'])
            stored = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(stored['mcp']['servers']['remote-one']['headers'],
                             {'X-Custom-Pat': secret_header, 'Accept': 'text/plain'})
            self.assertEqual(stored['mcp']['servers']['local-one']['environment'], {'GITHUB_PAT': secret_env})
            # A real new value replaces the stored one; a placeholder for a key with no stored value is refused.
            mgmt.mcp_put(self.root, 'local-one', {'type': 'local', 'command': ['echo', 'x'],
                                                  'environment': {'GITHUB_PAT': 'new-env-value'}})
            with self.assertRaisesRegex(mgmt.SettingsError, 'no stored value'):
                mgmt.mcp_put(self.root, 'local-one', {'type': 'local', 'command': ['echo', 'x'],
                                                      'environment': {'NEW_NAME': mgmt.REDACTED}})
        stored = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(stored['mcp']['servers']['local-one']['environment'], {'GITHUB_PAT': 'new-env-value'})

    def test_a_url_holding_the_placeholder_that_is_not_the_masked_stored_url_is_refused(self):
        # N1: a url with the asterisks must never be stored; the operator re-enters the full URL.
        path = self.write_config({'mcp': {'servers': {'exa': {'type': 'remote',
                                                              'url': 'https://mcp.example.test/mcp?key=n1-secret'}}}})
        before = path.read_bytes()
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub):
            for url in ('https://mcp.example.test/mcp?key=********', 'https://mcp.example.test/mcp?a=1&key=********',
                        'https://other.example.test/mcp?********'):
                with self.subTest(url=url), self.assertRaisesRegex(mgmt.SettingsError, 're-enter'):
                    mgmt.mcp_put(self.root, 'exa', {'type': 'remote', 'url': url})
            with self.assertRaisesRegex(mgmt.SettingsError, 're-enter'):
                mgmt.mcp_put(self.root, 'fresh', {'type': 'remote', 'url': 'https://x.example.test/mcp?********'})
            self.assertEqual(path.read_bytes(), before)
            # The masked URL exactly as displayed still restores the stored URL (the existing rule).
            shown = mgmt.mcp_config_read(self.root)['mcp']['servers']['exa']
            mgmt.mcp_put(self.root, 'exa', {'type': 'remote', 'url': shown['url']})
        stored = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(stored['mcp']['servers']['exa']['url'], 'https://mcp.example.test/mcp?key=n1-secret')

    def test_with_no_file_the_defaults_show_and_the_first_write_keeps_them(self):
        # N4: no managed file is a fresh install (the launcher creates the defaults at first start): the defaults show
        # before that, and a write before the first start keeps exa and context7.
        path = self.config / 'opencode.json'
        self.assertFalse(path.exists())
        with mock.patch.object(mgmt, 'runtime_call', side_effect=mgmt.RuntimeUnavailable('down')):
            listed = mgmt.mcp_list(self.root)
            self.assertEqual([s['name'] for s in listed['servers']], ['context7', 'exa', 'gh_grep'])
            self.assertIsNotNone(listed['runtime_error'])
            mgmt.mcp_put(self.root, 'local-tool', {'type': 'local', 'command': ['echo', 'x']})
        stored = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(stored['mcp']['servers'], {
            'exa': {'type': 'remote', 'url': 'https://mcp.exa.ai/mcp'},
            'context7': {'type': 'remote', 'url': 'https://mcp.context7.com/mcp'},
            'gh_grep': {'type': 'remote', 'url': 'https://mcp.grep.app'},
            'local-tool': {'type': 'local', 'command': ['echo', 'x']}})

    def test_accepts_the_runtime_keys_cwd_identity_and_oauth_extras_and_types_them(self):
        # N5: cwd (local), identity (remote) and the oauth callback_port and auth_server_metadata_url are accepted.
        self.write_config({})
        remote_oauth = {'type': 'remote', 'url': 'https://mcp.example.test/mcp',
                        'oauth': {'client_id': 'cid', 'callback_port': 8765,
                                  'auth_server_metadata_url': 'https://auth.example.test/.well-known'}}
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub):
            mgmt.mcp_put(self.root, 'local-cwd', {'type': 'local', 'command': ['echo'], 'cwd': 'tools/dir'})
            mgmt.mcp_put(self.root, 'remote-id', {'type': 'remote', 'url': 'https://mcp.example.test/mcp',
                                                  'identity': 'corp-id'})
            mgmt.mcp_put(self.root, 'remote-oauth', remote_oauth)
            base = {'type': 'remote', 'url': 'https://mcp.example.test/mcp'}
            bad = [
                ('local-cwd2', {'type': 'local', 'command': ['x'], 'cwd': 5}, 'cwd'),
                ('local-cwd3', {'type': 'local', 'command': ['x'], 'cwd': ''}, 'cwd'),
                ('remote-id2', {**base, 'identity': 7}, 'identity'),
                ('local-id', {'type': 'local', 'command': ['x'], 'identity': 'corp-id'}, 'remote servers only'),
                ('port-zero', {**base, 'oauth': {'callback_port': 0}}, 'callback_port'),
                ('port-bool', {**base, 'oauth': {'callback_port': True}}, 'callback_port'),
                ('port-high', {**base, 'oauth': {'callback_port': 70000}}, 'callback_port'),
                ('auth-ftp', {**base, 'oauth': {'auth_server_metadata_url': 'ftp://auth.example.test'}},
                 'auth_server_metadata_url'),
                ('oauth-unknown', {**base, 'oauth': {'token': 'x'}}, 'oauth'),
            ]
            for name, body, message in bad:
                with self.subTest(name=name), self.assertRaisesRegex(mgmt.SettingsError, message):
                    mgmt.mcp_put(self.root, name, body)
        stored = json.loads((self.config / 'opencode.json').read_text(encoding='utf-8'))
        self.assertEqual(stored['mcp']['servers']['local-cwd']['cwd'], 'tools/dir')
        self.assertEqual(stored['mcp']['servers']['remote-id']['identity'], 'corp-id')
        self.assertEqual(stored['mcp']['servers']['remote-oauth']['oauth']['callback_port'], 8765)

    def test_a_non_object_entry_never_shows_its_text_or_breaks_the_list(self):
        # B1 and N2: a legacy flat string under a credential name and a non-object native server. Neither shows its
        # text, the list keeps every other server, and the advanced JSON write refuses them (no corrupted value).
        path = self.write_config({'mcp': {'servers': {'exa': {'type': 'remote', 'url': 'https://mcp.exa.ai/mcp'},
                                                      'odd': 'ODD-TEXT-SECRET'},
                                          'my-token': 'LEGACY-STRING-SECRET'}})
        before = path.read_bytes()
        self.rows = [{'name': 'exa', 'status': {'status': 'connected'}}]
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub):
            listed = mgmt.mcp_list(self.root)
            read = mgmt.mcp_config_read(self.root)
            self.assertNotIn('ODD-TEXT-SECRET', json.dumps(listed) + json.dumps(read))
            self.assertNotIn('LEGACY-STRING-SECRET', json.dumps(listed) + json.dumps(read))
            by_name = {s['name']: s for s in listed['servers']}
            self.assertEqual(set(by_name), {'exa', 'odd', 'my-token'})
            self.assertEqual(by_name['exa']['status'], {'status': 'connected'})
            self.assertIsNone(by_name['odd']['entry'])
            with self.assertRaises(mgmt.SettingsError):
                mgmt.mcp_config_write(self.root, read['revision'], read['mcp'])
            # The per-server routes refuse the non-object entry with a clear McpError (422), never a 500.
            for call in (lambda: mgmt.mcp_test(self.root, 'odd'), lambda: mgmt.mcp_tools(self.root, 'odd')):
                with self.assertRaisesRegex(mgmt.McpError, 'must be an object'):
                    call()
        self.assertEqual(path.read_bytes(), before)

    def test_oauth_metadata_url_query_is_masked_and_restores_like_a_url(self):
        # B2: the auth_server_metadata_url query is a secret in the display, the list and the PUT answer.
        secret_url = 'https://auth.example.test/.well-known?token=oauth-url-secret'
        path = self.write_config({'mcp': {'servers': {'exa': {
            'type': 'remote', 'url': 'https://mcp.exa.ai/mcp',
            'oauth': {'client_id': 'cid', 'auth_server_metadata_url': secret_url}}}}})
        self.rows = [{'name': 'exa', 'status': {'status': 'connected'}}]
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub):
            read = mgmt.mcp_config_read(self.root)
            listed = mgmt.mcp_list(self.root)
            shown = read['mcp']['servers']['exa']
            self.assertEqual(shown['oauth']['auth_server_metadata_url'],
                             'https://auth.example.test/.well-known?' + mgmt.REDACTED)
            self.assertNotIn('oauth-url-secret', json.dumps(read) + json.dumps(listed))
            out = mgmt.mcp_put(self.root, 'exa', shown)
            self.assertNotIn('oauth-url-secret', json.dumps(out))
            # The masked value that is not the masked stored value is refused, never stored.
            with self.assertRaisesRegex(mgmt.SettingsError, 're-enter'):
                mgmt.mcp_put(self.root, 'exa', {**shown, 'oauth': {
                    'client_id': 'cid', 'auth_server_metadata_url': 'https://auth.example.test/.well-known?t=' + mgmt.REDACTED}})
        stored = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(stored['mcp']['servers']['exa']['oauth']['auth_server_metadata_url'], secret_url)

    def test_a_held_lifecycle_lock_refuses_an_mcp_write(self):
        import fcntl
        path = self.write_config({'mcp': {'servers': {}}})
        before = path.read_bytes()
        held = open(self.root / 'lifecycle.lock', 'a')
        self.addCleanup(held.close)
        fcntl.flock(held, fcntl.LOCK_EX)
        with mock.patch.object(mgmt, 'runtime_call', side_effect=self.stub):
            with self.assertRaises(mgmt.SettingsBusy):
                mgmt.mcp_put(self.root, 'local-tool', {'type': 'local', 'command': ['echo', 'x']})
        self.assertEqual(path.read_bytes(), before)

    def test_a_test_call_connects_within_the_runtime_timeout_not_the_default_fifteen_seconds(self):
        # N7: the web client aborts at 15 s, so the connect and each status read must use the short timeout.
        self.write_config({'mcp': {'servers': {'exa': {'type': 'remote', 'url': 'https://mcp.exa.ai/mcp'}}}})
        seen = []

        def runtime(install_root, method, path, body=None, timeout=None, query=''):
            seen.append((path, timeout))
            if path == '/api/mcp':
                return {'data': [{'name': 'exa', 'status': {'status': 'connected'}}]}
            return None
        with mock.patch.object(mgmt, 'runtime_call', side_effect=runtime):
            self.assertEqual(mgmt.mcp_test(self.root, 'exa')['status'], {'status': 'connected'})
        self.assertEqual(seen[0], ('/api/experimental/mcp/exa/connect', mgmt.RUNTIME_TIMEOUT))
        self.assertTrue(all(timeout == mgmt.RUNTIME_TIMEOUT for _, timeout in seen))

    def test_runtime_errors_from_connect_and_tools_never_echo_a_stored_secret(self):
        # N6: a refusal from the runtime may echo a header or URL secret; both paths scrub it before it reaches the client.
        self.write_config({'mcp': {'servers': {'exa': {
            'type': 'remote', 'url': 'https://mcp.example.test/mcp?key=url-secret-n6',
            'headers': {'x-api-key': 'hdr-secret-n6'}}}}})
        echoed = 'refused for https://mcp.example.test/mcp?key=url-secret-n6 with hdr-secret-n6'
        self.rows = [{'name': 'exa', 'status': {'status': 'connected'}}]

        def refuse(install_root, method, path, body=None, timeout=None, query=''):
            if path.endswith('/connect') or (path == '/api/session' and method == 'POST'):
                raise mgmt.ProviderError(echoed)
            return self.stub(install_root, method, path, body, timeout, query)
        with mock.patch.object(mgmt, 'runtime_call', side_effect=refuse):
            for call in (lambda: mgmt.mcp_test(self.root, 'exa'), lambda: mgmt.mcp_tools(self.root, 'exa')):
                with self.subTest(call=call), self.assertRaises(mgmt.ProviderError) as raised:
                    call()
                text = str(raised.exception)
                self.assertNotIn('url-secret-n6', text)
                self.assertNotIn('hdr-secret-n6', text)
                self.assertIn(mgmt.REDACTED, text)

    def test_the_tools_session_is_deleted_when_listing_fails(self):
        # N9: a failed tool read still removes the throwaway session.
        self.write_config({'mcp': {'servers': {'exa': {'type': 'remote', 'url': 'https://mcp.exa.ai/mcp'}}}})
        self.rows = [{'name': 'exa', 'status': {'status': 'connected'}}]

        def usage_down(install_root, method, path, body=None, timeout=None, query=''):
            if path.endswith('/context/usage'):
                raise mgmt.RuntimeUnavailable('runtime did not answer')
            return self.stub(install_root, method, path, body, timeout, query)
        with mock.patch.object(mgmt, 'runtime_call', side_effect=usage_down):
            with self.assertRaises(mgmt.RuntimeUnavailable):
                mgmt.mcp_tools(self.root, 'exa')
        self.assertEqual(len(self.session_deleted), 1)

    def test_providers_list_excludes_mcp_integrations(self):
        catalog = {'data': [{'id': 'groq', 'name': 'Groq'},
                            {'id': 'mcp_0123456789abcdef', 'name': 'Exa', 'metadata': {'source': 'mcp'}}]}

        def read(install_root, method, path, body=None, timeout=None, query=''):
            if path == '/api/integration':
                return catalog
            raise mgmt.RuntimeUnavailable('unexpected ' + path)
        with mock.patch.object(mgmt, 'runtime_call', side_effect=read):
            out = mgmt.providers_list(self.root)
        self.assertEqual([p['id'] for p in out['providers']], ['groq'])


FAKE_GH_SCRIPT = r'''#!/usr/bin/env python3
"""Test stand-in for gh used by GitHub management tests. Behaviour is chosen by $FAKE_GH_MODE."""
import json, os, sys, time
args = sys.argv[1:]
mode = os.environ.get('FAKE_GH_MODE', 'ok')
if args[:2] == ['auth', 'status']:
    sys.exit(1 if mode in ('logged_out', 'bad_url', 'no_code') else 0)
if args[:2] == ['auth', 'refresh']:
    print('First copy your one-time code: WXYZ-9876')
    print('Open https://github.com/login/device in your browser')
    sys.stdout.flush()
    time.sleep(float(os.environ.get('FAKE_GH_HOLD', '0')))
    sys.exit(0)
if args[:2] == ['auth', 'login']:
    if mode == 'bad_url':
        print('Open https://evil.example.com/device and enter ABCD-1234')
    elif mode == 'no_code':
        print('no device code here')
    else:
        print('First copy your one-time code: WXYZ-9876')
        print('Open https://github.com/login/device in your browser')
    sys.stdout.flush()
    time.sleep(float(os.environ.get('FAKE_GH_HOLD', '0')))
    sys.exit(0)
if args[:2] == ['api', '-i']:
    scopes = 'repo' if mode == 'missing_scopes' else 'repo, project, workflow'
    print(f'HTTP/2.0 200 OK\r\nX-OAuth-Scopes: {scopes}\r\n\r\n{{}}')
    sys.exit(0)
if args[:2] == ['api', 'user/repos?affiliation=owner,collaborator,organization_member&per_page=100']:
    if mode == 'logged_out':
        sys.stderr.write('HTTP 401: Requires authentication\n')
        sys.exit(1)
    print(json.dumps([{'full_name': 'example-owner/one', 'archived': False, 'private': True, 'default_branch': 'main',
                       'permissions': {'push': True, 'admin': False}},
                      {'full_name': 'example-owner/old', 'archived': True, 'private': False, 'default_branch': 'main',
                       'permissions': {'push': True, 'admin': True}},
                      {'full_name': 'example-owner/readonly', 'archived': False, 'private': False, 'default_branch': 'main',
                       'permissions': {'push': False, 'admin': False}}]))
    sys.exit(0)
if args[:2] == ['project', 'list']:
    # Like gh: closed Projects are listed only with --closed, but totalCount counts them either way.
    rows = [{'number': 3, 'title': 'Board', 'url': 'https://github.com/orgs/example-owner/projects/3', 'closed': False},
            {'number': 4, 'title': 'Old', 'url': 'x', 'closed': True}]
    print(json.dumps({'projects': [p for p in rows if '--closed' in args or not p['closed']],
                      'totalCount': 500 if mode == 'truncated' else len(rows)}))
    sys.exit(0)
if args[:2] == ['release', 'list']:
    print(json.dumps([{'tagName': 'v1.2.0', 'name': 'v1.2.0', 'publishedAt': '2026-01-02T00:00:00Z',
                       'isDraft': False, 'isPrerelease': False}]))
    sys.exit(0)
sys.stderr.write('fake gh: unsupported ' + ' '.join(args) + '\n')
sys.exit(4)
'''


class UpdateLaunchTests(unittest.TestCase):
    """#127 slice 3: the web-started update and rollback. Argv, tag validation, the 409 gates in both directions and the
    progress-record view. No unit is started by these tests: systemd-run is always a mock."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='ac-update-launch-'))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.install = self.root / 'install'
        self.install.mkdir()
        self.states = {}  # unit name -> unit_state dict, or None (unreadable); absent means inactive

        def read(unit, timeout=None):
            if unit in self.states:
                return self.states[unit]
            return {'ActiveState': 'inactive', 'SubState': 'dead', 'MainPID': 0, 'NRestarts': 0}

        self.patches = [mock.patch.object(mgmt, 'unit_state', side_effect=read),
                        mock.patch.object(mgmt.subprocess, 'run',
                                          return_value=subprocess.CompletedProcess(['systemd-run'], 0, '', '')),
                        mock.patch.dict(os.environ, {'PATH': '/usr/bin:/bin'})]
        started = []
        for patch in self.patches:
            started.append(patch.start())
            self.addCleanup(patch.stop)
        self.run = started[1]  # the systemd-run mock (start() returns the mock, not the patcher)

    def launched(self):
        return [c.args[0] for c in self.run.call_args_list if c.args and c.args[0][:1] == ['systemd-run']]

    def test_update_argv_names_the_exact_tag_as_one_element_and_nothing_else(self):
        mgmt.update_launch(self.install, 'v1.2.3')
        [argv] = self.launched()
        self.assertEqual(argv, ['systemd-run', '--user', '--unit=autocontroller-update', '--collect', '--quiet',
                                f'--setenv=PATH={os.environ["PATH"]}', '--', mgmt.SYSTEM_PYTHON,
                                str(self.install / 'onboarding.py'), 'update', '--tag', 'v1.2.3', '--yes'])

    def keep_candidate(self, state_copy=True):
        """A kept rollback candidate (rollback/previous) with its SNAPSHOT.json state_copy flag, as an update leaves it."""
        previous = self.install / 'rollback' / 'previous'
        previous.mkdir(parents=True, exist_ok=True)
        (previous / 'SNAPSHOT.json').write_text(json.dumps({'state_copy': state_copy}), encoding='utf-8')

    def test_rollback_argv_without_and_with_restore_state(self):
        self.keep_candidate(state_copy=True)
        mgmt.rollback_launch(self.install, False)
        mgmt.rollback_launch(self.install, True)
        plain, restore = [argv[argv.index('--') + 1:] for argv in self.launched()]
        self.assertEqual(plain, [mgmt.SYSTEM_PYTHON, str(self.install / 'onboarding.py'), 'rollback', '--yes'])
        self.assertEqual(restore, plain + ['--restore-state'])

    def test_a_missing_rollback_candidate_is_409_refused_and_never_calls_systemd_run(self):
        # The CLI would refuse this before operation() and write no record: the launch must refuse first.
        for restore in (False, True):
            with self.assertRaises(mgmt.LifecycleRefusal, msg=f'restore_state={restore}') as ctx:
                mgmt.rollback_launch(self.install, restore)
            self.assertIn('no previous release is kept', str(ctx.exception))
        self.assertEqual(self.launched(), [], 'a missing candidate must not start the unit')

    def test_restore_state_without_a_state_copy_is_refused_and_never_calls_systemd_run(self):
        previous = self.install / 'rollback' / 'previous'
        previous.mkdir(parents=True)
        (previous / 'SNAPSHOT.json').write_text(json.dumps({'state_copy': False}), encoding='utf-8')
        with self.assertRaisesRegex(mgmt.LifecycleRefusal, 'kept no controller state copy'):
            mgmt.rollback_launch(self.install, True)
        self.assertEqual(self.launched(), [])
        # The plain rollback needs no state copy, so it still launches.
        mgmt.rollback_launch(self.install, False)
        self.assertEqual(len(self.launched()), 1)

    def test_restore_state_with_a_state_copy_launches(self):
        previous = self.install / 'rollback' / 'previous'
        previous.mkdir(parents=True)
        (previous / 'SNAPSHOT.json').write_text(json.dumps({'state_copy': True}), encoding='utf-8')
        mgmt.rollback_launch(self.install, True)
        self.assertEqual(len(self.launched()), 1)

    def test_rollback_restore_state_must_be_a_real_boolean(self):
        for bad in ('yes', 1, None, 'true'):
            with self.assertRaises(mgmt.ManagementError):
                mgmt.rollback_launch(self.install, bad)
        self.assertEqual(self.launched(), [])

    def test_rejected_tags_refuse_before_any_unit_starts(self):
        for bad in (None, 'v1.2.3-rc1', '-v1.2.3', 'v1.2.3\n', 'v1.2', '1.2.3', 'v1.2.3 ; rm', '', 'v1.2.3\nv9.9.9'):
            with self.assertRaises(mgmt.ManagementError, msg=repr(bad)):
                mgmt.update_launch(self.install, bad)
        self.assertEqual(self.launched(), [], 'a rejected tag must not reach systemd-run')

    def test_a_held_lifecycle_lock_refuses_both_launches_and_starts_nothing(self):
        import lifecycle
        with mock.patch.object(lifecycle, '_lifecycle_lock_held', return_value=True):
            with self.assertRaises(mgmt.SettingsBusy):
                mgmt.update_launch(self.install, 'v1.2.3')
            with self.assertRaises(mgmt.SettingsBusy):
                mgmt.rollback_launch(self.install, False)
        self.assertEqual(self.launched(), [])

    def test_a_held_onboarding_lock_refuses_both_launches_and_starts_nothing(self):
        # #127 F3: a real flock held by another process-equivalent fd, so the preflight's probe is what refuses.
        import fcntl
        import lifecycle
        lock = self.install / lifecycle.ONBOARDING_LOCK
        with lock.open('a') as holder:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(mgmt.SettingsBusy):
                mgmt.update_launch(self.install, 'v1.2.3')
            with self.assertRaises(mgmt.SettingsBusy):
                mgmt.rollback_launch(self.install, True)
            fcntl.flock(holder, fcntl.LOCK_UN)
        self.assertEqual(self.launched(), [])

    def test_the_preflight_probe_never_creates_the_onboarding_lock_or_its_directory(self):
        # #127 F3: "reads only". A missing lock file is not held, and the probe must not create it (or a parent dir).
        import lifecycle
        missing_root = self.root / 'fresh' / 'install'
        self.assertFalse(missing_root.exists())
        mgmt._update_preflight(missing_root)
        self.assertFalse((missing_root / lifecycle.ONBOARDING_LOCK).exists(), 'the probe created onboarding.lock')
        self.assertFalse(missing_root.exists(), 'the probe created the install directory')

    def test_a_held_lifecycle_lock_refuses_the_preflight_without_creating_anything(self):
        # The lifecycle probe is the same non-creating read; a held lock refuses with the same SettingsBusy.
        import fcntl
        import lifecycle
        lock = self.install / lifecycle.LIFECYCLE_LOCK
        with lock.open('a') as holder:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(mgmt.SettingsBusy):
                mgmt._update_preflight(self.install)
            fcntl.flock(holder, fcntl.LOCK_UN)

    def test_a_leftover_transition_record_refuses_with_the_recover_hint(self):
        import storage
        (self.install / storage.TRANSITION_RECORD).parent.mkdir(parents=True)
        (self.install / storage.TRANSITION_RECORD).write_text('{}', encoding='utf-8')
        with self.assertRaisesRegex(mgmt.LifecycleRefusal, '--recover'):
            mgmt.update_launch(self.install, 'v1.2.3')
        with self.assertRaises(mgmt.LifecycleRefusal):
            mgmt.rollback_launch(self.install, False)
        self.assertEqual(self.launched(), [])

    def test_apply_and_onboarding_refuse_while_the_update_unit_is_loaded(self):
        self.states['autocontroller-update.service'] = {'ActiveState': 'active', 'SubState': 'running', 'MainPID': 9,
                                                       'NRestarts': 0}
        with self.assertRaisesRegex(mgmt.ApplyBusy, 'autocontroller-update.service is active'):
            mgmt.apply_launch(self.install)
        with mock.patch.object(mgmt, '_onboarding_agents_gate', return_value=None), \
             mock.patch.object(mgmt, 'github_status', return_value={'ok': True}):
            with self.assertRaises(mgmt.ApplyBusy):
                mgmt.onboarding_launch(self.install, 'https://github.com/example-owner/one')
        self.assertEqual(self.launched(), [])

    def test_the_update_launch_refuses_while_apply_or_onboarding_is_loaded(self):
        self.keep_candidate(state_copy=False)  # a candidate exists, so the exclusion check is what refuses
        for unit in ('autocontroller-apply.service', 'autocontroller-onboarding.service'):
            self.states = {unit: {'ActiveState': 'activating', 'SubState': 'start', 'MainPID': 0, 'NRestarts': 0}}
            with self.assertRaises(mgmt.ApplyBusy, msg=unit):
                mgmt.update_launch(self.install, 'v1.2.3')
            with self.assertRaises(mgmt.ApplyBusy, msg=unit):
                mgmt.rollback_launch(self.install, False)
        self.assertEqual(self.launched(), [])

    def test_apply_launch_refuses_while_lifecycle_lock_is_held_and_allows_a_retry_once_free(self):
        # A CLI apply holds lifecycle.lock with its unit inactive: the unit check alone would launch a second apply
        # that queues behind it. A free lock (an interrupted apply) must still allow the retry.
        import fcntl
        with open(self.install / 'lifecycle.lock', 'a') as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with self.assertRaises(mgmt.SettingsBusy):
                mgmt.apply_launch(self.install)
            self.assertEqual(self.launched(), [])
        mgmt.apply_launch(self.install)
        self.assertEqual(len(self.launched()), 1)

    def test_an_unreadable_update_unit_state_refuses_the_apply_launch_fail_closed(self):
        self.states['autocontroller-update.service'] = None
        with self.assertRaisesRegex(mgmt.ApplyBusy, 'cannot be read'):
            mgmt.apply_launch(self.install)
        self.assertEqual(self.launched(), [])

    def test_a_launch_is_not_refused_by_its_own_unit_name(self):
        # The self-skip: the update launch compares the other units only. Its own unit reading as not loaded lets the
        # launch proceed; the same unit loaded is the separate own-unit busy check (already running), never a silent pass.
        self.states.clear()  # everything inactive: nothing else refuses
        mgmt.update_launch(self.install, 'v1.2.3')
        self.assertEqual(len(self.launched()), 1)
        self.states['autocontroller-update.service'] = {'ActiveState': 'active', 'SubState': 'running', 'MainPID': 9,
                                                       'NRestarts': 0}
        with self.assertRaisesRegex(mgmt.ApplyBusy, 'already running'):
            mgmt.update_launch(self.install, 'v1.2.3')
        self.assertEqual(len(self.launched()), 1)

    def test_updates_status_reports_the_installed_and_kept_versions_without_github(self):
        (self.install / 'VERSION').write_text(json.dumps({'tag': 'v1.1.0', 'commit': 'a' * 40}), encoding='utf-8')
        previous = self.install / 'rollback' / 'previous'
        previous.mkdir(parents=True)
        (previous / 'VERSION').write_text(json.dumps({'tag': 'v1.0.0', 'commit': 'b' * 40}), encoding='utf-8')
        (previous / 'SNAPSHOT.json').write_text(json.dumps({'state_copy': True}), encoding='utf-8')
        with mock.patch.object(mgmt.subprocess, 'run') as run:
            doc = mgmt.updates_status(self.install)
        self.assertFalse(run.called, 'the local status must not call gh or systemd-run')
        self.assertEqual(doc['installed'], {'tag': 'v1.1.0'})
        self.assertEqual(doc['rollback'], {'available': True, 'tag': 'v1.0.0', 'state_copy': True,
                                           'restore_state_possible': True, 'web_unit': None})
        self.assertIsNone(doc['record'])
        self.assertIsNone(doc['recovery'])

    def kept_release_program(self, data_names, *, present=True):
        """A kept release whose PROGRAM.json declares `data_names` (#127 F5). present=False keeps no PROGRAM.json."""
        previous = self.install / 'rollback' / 'previous'
        previous.mkdir(parents=True, exist_ok=True)
        (previous / 'VERSION').write_text(json.dumps({'tag': 'v1.0.0', 'commit': 'b' * 40}), encoding='utf-8')
        if present:
            # A real program set must list release_artifacts.py among its executables (lifecycle_program._check_program).
            program = {'schema': 2, 'executable': ['release_artifacts.py'], 'data': list(data_names), 'dirs': []}
            (previous / 'PROGRAM.json').write_text(json.dumps(program), encoding='utf-8')

    def test_updates_status_reports_the_kept_release_has_no_web_unit_when_its_program_set_lacks_it(self):
        self.kept_release_program(['autocontroller.service', 'autocontroller-runtime.service'])
        doc = mgmt.updates_status(self.install)
        self.assertIs(doc['rollback']['web_unit'], False)

    def test_updates_status_reports_the_kept_release_has_the_web_unit_when_its_program_set_lists_it(self):
        self.kept_release_program(['autocontroller.service', 'autocontroller-runtime.service',
                                   'autocontroller-web.service'])
        doc = mgmt.updates_status(self.install)
        self.assertIs(doc['rollback']['web_unit'], True)

    def test_updates_status_reports_null_when_the_kept_release_program_set_cannot_be_read(self):
        self.kept_release_program(['autocontroller.service'], present=False)
        doc = mgmt.updates_status(self.install)
        self.assertIsNone(doc['rollback']['web_unit'], 'unreadable: neither absent nor present is claimed')
        self.assertTrue(doc['rollback']['available'], 'the candidate itself is still reported')

    def test_updates_status_reports_null_when_the_kept_program_set_is_malformed(self):
        self.kept_release_program(['autocontroller.service'], present=False)
        (self.install / 'rollback' / 'previous' / 'PROGRAM.json').write_text('{"executable": "nope"}', encoding='utf-8')
        doc = mgmt.updates_status(self.install)
        self.assertIsNone(doc['rollback']['web_unit'])

    def test_a_running_record_with_no_unit_and_no_lock_reads_as_interrupted(self):
        import lifecycle_transition
        lifecycle_transition.write_action_record(self.install, 'update', 'running', from_tag='v1.0.0', to_tag='v1.1.0',
                               message='update is running', started=1.0)
        doc = mgmt.updates_status(self.install)
        self.assertEqual(doc['record']['status'], 'interrupted')
        self.assertIsNotNone(doc['recovery'])
        self.assertIn('could not be confirmed', doc['recovery'])
        self.assertNotIn('stopped before', doc['recovery'])

    def test_a_running_record_with_an_unreadable_unit_is_unknown_not_interrupted(self):
        # #127 F2: an unreadable unit proves nothing. The record is unknown, and no interrupted recovery text is shown.
        import lifecycle_transition
        lifecycle_transition.write_action_record(self.install, 'update', 'running', from_tag='v1.0.0', to_tag='v1.1.0',
                               message='update is running', started=1.0)
        self.states['autocontroller-update.service'] = None
        doc = mgmt.updates_status(self.install)
        self.assertEqual(doc['record']['status'], 'unknown')
        self.assertEqual(doc['update_unit'], {'state': 'unknown'})
        self.assertIsNone(doc['recovery'])

    def test_a_running_record_with_an_inactive_unit_and_no_lock_is_still_interrupted(self):
        # The readable side of F2: a unit that was read and is not loaded still ends the run as interrupted.
        import lifecycle_transition
        lifecycle_transition.write_action_record(self.install, 'update', 'running', from_tag='v1.0.0', to_tag='v1.1.0',
                               message='update is running', started=1.0)
        self.states['autocontroller-update.service'] = {'ActiveState': 'inactive', 'SubState': 'dead', 'MainPID': 0,
                                                       'NRestarts': 0}
        doc = mgmt.updates_status(self.install)
        self.assertEqual(doc['record']['status'], 'interrupted')
        self.assertIn('could not be confirmed', doc['recovery'])
        self.assertNotIn('stopped before', doc['recovery'])

    def test_a_pending_transition_says_the_recovery_runs_on_the_server(self):
        # #127 F7: the GUI does not run the command, so the text says where it runs. RECOVER_HINT itself is unchanged.
        import storage
        import lifecycle
        (self.install / storage.TRANSITION_RECORD).parent.mkdir(parents=True)
        (self.install / storage.TRANSITION_RECORD).write_text('{}', encoding='utf-8')
        doc = mgmt.updates_status(self.install)
        self.assertTrue(doc['recovery'].startswith('on the server, '), doc['recovery'])
        self.assertIn(lifecycle.RECOVER_HINT, doc['recovery'])

    def test_a_running_record_with_the_update_unit_loaded_stays_running(self):
        import lifecycle_transition
        lifecycle_transition.write_action_record(self.install, 'update', 'running', from_tag='v1.0.0', to_tag='v1.1.0',
                               message='update is running', started=1.0)
        self.states['autocontroller-update.service'] = {'ActiveState': 'active', 'SubState': 'running', 'MainPID': 9,
                                                       'NRestarts': 0}
        self.assertEqual(mgmt.updates_status(self.install)['record']['status'], 'running')

    def test_a_refused_launch_leaves_an_older_completed_record_as_the_older_result(self):
        # A launch refused up front never writes the record: the older finished result stays, labelled with its own
        # action and times, and the refusal is what the POST returned (not a new record for this launch).
        import lifecycle_transition
        lifecycle_transition.write_action_record(self.install, 'update', 'completed', from_tag='v1.0.0', to_tag='v1.1.0',
                               message='updated v1.0.0 -> v1.1.0', started=1.0, finished=2.0)
        self.states['autocontroller-apply.service'] = {'ActiveState': 'active', 'SubState': 'running', 'MainPID': 9,
                                                       'NRestarts': 0}
        with self.assertRaises(mgmt.ApplyBusy):
            mgmt.update_launch(self.install, 'v1.2.3')
        doc = mgmt.updates_status(self.install)
        self.assertEqual((doc['record']['status'], doc['record']['message']), ('completed', 'updated v1.0.0 -> v1.1.0'))
        self.assertEqual(doc['record']['finished'], 2.0)

    def test_the_record_message_is_scrubbed_before_it_reaches_the_browser(self):
        import lifecycle_transition
        secret = 'ghp_' + 'A' * 36
        lifecycle_transition.write_action_record(self.install, 'update', 'failed', from_tag='v1.0.0', to_tag='v1.2.3',
                               message=f'gh failed with token {secret} at {self.install}/state', started=1.0,
                               finished=2.0)
        doc = mgmt.updates_status(self.install)
        self.assertNotIn(secret, json.dumps(doc))
        self.assertIn(mgmt.REDACTED, doc['record']['message'])


class UpdateAvailableTests(unittest.TestCase):
    """#127 slice 3: the live GitHub read. A failure is unavailable, never 'up to date'; notes are untrusted text."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='ac-update-available-'))
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / 'VERSION').write_text(json.dumps({'tag': 'v1.1.0', 'commit': 'a' * 40}), encoding='utf-8')

    def release(self, **fields):
        base = {'tag_name': 'v1.2.0', 'published_at': '2026-12-01T00:00:00Z', 'draft': False, 'prerelease': False,
                'html_url': 'https://github.com/bigtcze/autocontroller/releases/tag/v1.2.0',
                'body': 'Fixed things.'}
        base.update(fields)
        return base

    def test_a_newer_stable_release_is_reported_with_plain_notes(self):
        with mock.patch.object(mgmt, '_gh_json', return_value=self.release()):
            doc = mgmt.updates_available(self.root)
        self.assertEqual(doc['installed'], 'v1.1.0')
        self.assertIsNone(doc['reason'])
        self.assertEqual(doc['available']['tag'], 'v1.2.0')
        self.assertTrue(doc['available']['newer'])
        self.assertEqual(doc['available']['notes'], 'Fixed things.')

    def test_the_same_or_older_release_is_not_newer(self):
        with mock.patch.object(mgmt, '_gh_json', return_value=self.release(tag_name='v1.1.0')):
            self.assertFalse(mgmt.updates_available(self.root)['available']['newer'])

    def test_a_github_outage_is_unavailable_not_up_to_date(self):
        with mock.patch.object(mgmt, '_gh_json', side_effect=mgmt.GitHubError('gh api failed (exit 1)')):
            doc = mgmt.updates_available(self.root)
        self.assertIsNone(doc['available'])
        self.assertIn('failed', doc['reason'])
        self.assertEqual(doc['installed'], 'v1.1.0', 'the installed version still comes from the local read')

    def test_a_prerelease_or_draft_or_non_stable_latest_is_not_offered(self):
        for fields in ({'prerelease': True}, {'draft': True}, {'tag_name': 'v1.2.0-rc1'}, {'published_at': None}):
            with mock.patch.object(mgmt, '_gh_json', return_value=self.release(**fields)):
                doc = mgmt.updates_available(self.root)
            self.assertIsNone(doc['available'], fields)
            self.assertIsNotNone(doc['reason'], fields)

    def test_an_invalid_update_repository_refuses_the_live_read_and_never_checks_another_repo(self):
        # The last two are names `onboarding.py update` refuses, so the GUI must not offer an update from them.
        for repo in ('not a repo; rm -rf', '.owner/controller', 'example-owner/-controller'):
            with self.subTest(repo=repo):
                (self.root / 'config.json').write_text(json.dumps({'update_repository': repo}), encoding='utf-8')
                with mock.patch.object(mgmt, '_gh_json', return_value=self.release()) as call:
                    doc = mgmt.updates_available(self.root)
                call.assert_not_called()
                self.assertIsNone(doc['available'])

    def test_the_default_repository_is_the_one_onboarding_checks(self):
        with mock.patch.object(mgmt, '_gh_json', return_value=self.release()) as call:
            mgmt.updates_available(self.root)
        self.assertEqual(call.call_args.args[0][-1], 'repos/bigtcze/autocontroller/releases/latest')

    def test_notes_are_bounded_and_scrubbed_as_untrusted_text(self):
        body = 'x' * 10_000 + ' ghp_' + 'B' * 36
        with mock.patch.object(mgmt, '_gh_json', return_value=self.release(body=body)):
            notes = mgmt.updates_available(self.root)['available']['notes']
        self.assertLessEqual(len(notes), mgmt._NOTES_LIMIT)
        self.assertNotIn('B' * 36, notes)


class GitHubManagementTests(unittest.TestCase):
    """GitHub status, device flow, repositories, projects and releases through a fake gh on PATH (never the real CLI)."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='ac-github-'))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        gh = self.bin / 'gh'
        gh.write_text(FAKE_GH_SCRIPT, encoding='utf-8')
        gh.chmod(0o755)
        self.env = mock.patch.dict(os.environ, {'PATH': f'{self.bin}{os.pathsep}/usr/bin:/bin', 'FAKE_GH_MODE': 'ok'})
        self.env.start()
        self.addCleanup(self.env.stop)
        gh_binary = mock.patch.object(mgmt, 'GH_BINARY', str(gh))
        gh_binary.start()
        self.addCleanup(gh_binary.stop)
        for token in ('GH_TOKEN', 'GITHUB_TOKEN'):
            os.environ.pop(token, None)
        mgmt._GH_ATTEMPTS.clear()
        self.addCleanup(mgmt._GH_ATTEMPTS.clear)

    def test_status_reports_scopes_and_missing_scopes_never_a_token(self):
        status = mgmt.github_status()
        self.assertTrue(status['logged_in'])
        self.assertTrue(status['ok'])
        self.assertEqual(status['missing_scopes'], [])
        self.assertEqual(sorted(status['scopes']), ['project', 'repo', 'workflow'])

    def test_logged_out_reports_all_required_scopes_missing(self):
        os.environ['FAKE_GH_MODE'] = 'logged_out'
        status = mgmt.github_status()
        self.assertFalse(status['logged_in'])
        self.assertEqual(status['missing_scopes'], sorted(mgmt.GITHUB_REQUIRED_SCOPES))

    def test_a_temporary_token_is_reported_and_refuses_connect(self):
        with mock.patch.dict(os.environ, {'GH_TOKEN': 'ghp_example_not_real'}):
            self.assertTrue(mgmt.github_status()['token_env'])
            with self.assertRaises(mgmt.GitHubRefusal):
                mgmt.github_connect_start()

    def test_connect_returns_code_and_the_github_device_url_only(self):
        os.environ['FAKE_GH_MODE'] = 'logged_out'
        start = mgmt.github_connect_start()
        self.assertEqual(start['status'], 'pending')
        self.assertEqual(start['code'], 'WXYZ-9876')
        self.assertEqual(start['url'], 'https://github.com/login/device')
        self.assertIn('attempt_id', start)
        # ready fires on the code and URL (S1), before gh exits: wait for the exit, then poll.
        mgmt._GH_ATTEMPTS[start['attempt_id']]['proc'].wait(timeout=10)
        self.assertEqual(mgmt.github_connect_status(start['attempt_id'])['status'], 'completed')

    def test_an_account_already_signed_in_with_every_scope_is_connected_without_a_sign_in(self):
        self.assertEqual(mgmt.github_connect_start(), {'status': 'connected'})
        self.assertEqual(mgmt._GH_ATTEMPTS, {})

    def test_an_account_missing_scopes_is_refreshed_through_a_device_attempt(self):
        # B2: refresh is a device flow. It returns a pending attempt with the code and URL, and the sign-in is held
        # open (it is not run through _gh, which would kill it at the call timeout).
        os.environ['FAKE_GH_MODE'] = 'missing_scopes'
        os.environ['FAKE_GH_HOLD'] = '30'
        self.addCleanup(os.environ.pop, 'FAKE_GH_HOLD', None)
        with mock.patch.object(mgmt, '_gh', wraps=mgmt._gh) as gh:
            start = mgmt.github_connect_start()
        self.assertEqual(start['status'], 'pending')
        self.assertEqual(start['code'], 'WXYZ-9876')
        self.assertEqual(start['url'], 'https://github.com/login/device')
        self.assertNotIn(['auth', 'refresh'], [c.args[0][:2] for c in gh.call_args_list])
        attempt = mgmt._GH_ATTEMPTS[start['attempt_id']]
        self.assertEqual(attempt['proc'].args, [mgmt.GH_BINARY, 'auth', 'refresh', '--hostname', 'github.com',
                                                '--scopes', 'repo,project,workflow'])
        self.assertIsNone(attempt['proc'].poll(), 'the refresh must still be running, not killed at 8 s')
        self.assertEqual(mgmt.github_connect_cancel(start['attempt_id'])['status'], 'cancelled')

    def test_an_abandoned_attempt_that_exited_or_expired_does_not_wedge_a_reconnect(self):
        # B3: nobody polls the first attempt. Once gh exits, the next start settles it and succeeds (no 409).
        os.environ['FAKE_GH_MODE'] = 'logged_out'
        os.environ['FAKE_GH_HOLD'] = '0'
        first = mgmt.github_connect_start()
        mgmt._GH_ATTEMPTS[first['attempt_id']]['proc'].wait(timeout=10)
        second = mgmt.github_connect_start()
        self.assertNotEqual(second['attempt_id'], first['attempt_id'])
        self.assertEqual(mgmt._GH_ATTEMPTS[first['attempt_id']]['state'], 'completed')
        mgmt.github_connect_cancel(second['attempt_id'])
        # An attempt past its deadline is expired and killed by the sweep, not left pending.
        os.environ['FAKE_GH_HOLD'] = '30'
        held = mgmt.github_connect_start()
        mgmt._GH_ATTEMPTS[held['attempt_id']]['deadline'] = 0.0
        third = mgmt.github_connect_start()
        self.assertEqual(mgmt._GH_ATTEMPTS[held['attempt_id']]['state'], 'expired')
        self.assertIsNotNone(mgmt._GH_ATTEMPTS[held['attempt_id']]['proc'].poll())
        mgmt.github_connect_cancel(third['attempt_id'])

    def test_onboarding_launch_shares_one_deadline_so_a_slow_status_leaves_less_for_systemd_run(self):
        # Item 2: the GitHub pre-check spends part of one WEB_BUDGET_SECONDS deadline; systemd-run gets what remains.
        root = self.root / 'install-deadline'
        root.mkdir()
        import controller_db as cdb
        cdb.assign_roles(root / 'state' / storage.DB_NAME)
        seen = {}
        clock = [100.0]

        def slow_status():
            clock[0] += 8.0  # the status read takes its full two-call worst case
            return {'ok': True}

        def record(argv, **kw):
            seen['timeout'] = kw['timeout']
            return subprocess.CompletedProcess(argv, 0, '', '')

        with mock.patch.object(mgmt, 'github_status', side_effect=slow_status), \
             mock.patch.object(mgmt, 'unit_state', side_effect=_unit_absent_except_update(None)), \
             mock.patch.object(mgmt.time, 'monotonic', side_effect=lambda: clock[0]), \
             mock.patch.object(mgmt.subprocess, 'run', side_effect=record):
            mgmt.onboarding_launch(root, 'https://github.com/example-owner/one')
        self.assertLessEqual(seen['timeout'], mgmt.WEB_BUDGET_SECONDS - 8.0 + 1e-6)

    def test_connect_status_calls_are_bounded_so_the_connect_worst_case_is_under_15_seconds(self):
        # Item 2: the connect path makes at most two bounded gh calls, then waits at most GH_CODE_DEADLINE for the code.
        self.assertLessEqual(2 * mgmt.GH_CALL_TIMEOUT + mgmt.GH_CODE_DEADLINE + mgmt.GH_REAP_SECONDS, 15)
        self.assertLessEqual(mgmt.WEB_BUDGET_SECONDS, 15)

    def test_finished_attempts_are_pruned_after_retention_and_their_pipes_closed(self):
        # Item 4: a finished attempt older than GH_RETAIN_SECONDS is dropped and its stdout pipe closed; a recent one stays.
        import subprocess as sp
        import threading
        import time
        def finished_entry(age):
            proc = sp.Popen(['true'], stdout=sp.PIPE, stderr=sp.STDOUT, text=True)
            proc.wait(timeout=10)
            return {'proc': proc, 'state': 'completed', 'code': 'A', 'url': 'u', 'message': None,
                    'finished': time.time() - age, 'ready': threading.Event(), 'deadline': 0.0}
        old, recent = finished_entry(mgmt.GH_RETAIN_SECONDS + 60), finished_entry(5)
        mgmt._GH_ATTEMPTS.clear()
        mgmt._GH_ATTEMPTS.update({'old': old, 'recent': recent})
        with mgmt._GH_ATTEMPTS_LOCK:
            mgmt._sweep_attempts()
        self.assertNotIn('old', mgmt._GH_ATTEMPTS)
        self.assertIn('recent', mgmt._GH_ATTEMPTS)
        self.assertTrue(old['proc'].stdout.closed)
        self.assertFalse(recent['proc'].stdout.closed)

    def test_an_unexpected_verification_url_fails_the_attempt(self):
        os.environ['FAKE_GH_MODE'] = 'bad_url'
        with self.assertRaises(mgmt.GitHubError):
            mgmt.github_connect_start()
        self.assertEqual([v['state'] for v in mgmt._GH_ATTEMPTS.values()], ['failed'])

    def test_missing_code_is_a_github_error(self):
        os.environ['FAKE_GH_MODE'] = 'no_code'
        with self.assertRaises(mgmt.GitHubError):
            mgmt.github_connect_start()

    def test_a_second_sign_in_while_one_is_pending_is_busy_and_cancel_stops_it(self):
        os.environ['FAKE_GH_MODE'] = 'logged_out'
        os.environ['FAKE_GH_HOLD'] = '30'
        self.addCleanup(os.environ.pop, 'FAKE_GH_HOLD', None)
        first = mgmt.github_connect_start()
        with self.assertRaises(mgmt.SettingsBusy):
            mgmt.github_connect_start()
        self.assertEqual(mgmt.github_connect_status(first['attempt_id'])['status'], 'pending')
        self.assertEqual(mgmt.github_connect_cancel(first['attempt_id'])['status'], 'cancelled')
        self.assertEqual(mgmt.github_connect_status(first['attempt_id'])['status'], 'cancelled')

    def test_unknown_or_malformed_attempt_ids_are_not_found_or_malformed(self):
        with self.assertRaises(mgmt.NotFound):
            mgmt.github_connect_status('unknownattempt')
        with self.assertRaises(mgmt.ManagementError):
            mgmt.github_connect_status('../escape')

    def test_repositories_keep_pushable_unarchived_repos_and_flag_the_configured_ones(self):
        root = self.root / 'install'
        (root / 'state').mkdir(parents=True)
        (root / 'config.json').write_text(json.dumps({'projects': [
            {'name': 'example-project', 'repo': 'Example-Owner/One', 'enabled': True}]}), encoding='utf-8')
        rows = mgmt.github_repositories(root)['repositories']
        self.assertEqual(rows, [{'repo': 'example-owner/one', 'default_branch': 'main', 'private': True,
                                 'admin': False, 'configured': True}])

    def test_repo_url_matches_v111_case_rule_and_dot_git_suffix(self):
        # Item 1: v1.1.1 used re.I, so the host is case-insensitive, and `.GIT` (any case) is a suffix that resolves to o/r.
        import onboarding
        self.assertEqual(mgmt.repo_url_parts('https://GitHub.com/o/r'), 'o/r')
        self.assertEqual(mgmt.repo_url_parts('https://github.com/o/r.GIT'), 'o/r')
        self.assertEqual(onboarding.repo_url('https://GitHub.com/o/r.GIT'), 'o/r')
        with self.assertRaises(mgmt.ManagementError):
            mgmt.repo_url_parts('https://github.com/o/..')

    def test_one_repo_url_rule_refuses_dot_names_in_the_web_and_the_cli(self):
        # S9: management and onboarding share one rule; `.` and `..` are never a repository name.
        import onboarding
        self.assertEqual(mgmt.repo_url_parts('https://github.com/example-owner/one.git'), 'example-owner/one')
        for url in ('https://github.com/example-owner/.', 'https://github.com/example-owner/..',
                    'https://github.com/example-owner/../x', 'https://github.com/example-owner/one/extra'):
            with self.subTest(url=url):
                with self.assertRaises(mgmt.ManagementError):
                    mgmt.repo_url_parts(url)
                with self.assertRaises(ValueError):
                    onboarding.repo_url(url)
        with self.assertRaises(mgmt.ManagementError):
            mgmt.onboarding_launch(self.root / 'install', 'https://github.com/example-owner/..')

    def test_repositories_without_a_config_are_listed_unconfigured(self):
        rows = mgmt.github_repositories(self.root / 'no-install')['repositories']
        self.assertFalse(rows[0]['configured'])

    def test_owner_projects_skip_closed_and_validate_the_owner(self):
        # Issue #326: the list is read with --closed, so totalCount (which counts closed Projects) matches the rows.
        from unittest import mock
        with mock.patch.object(mgmt, '_gh_json', wraps=mgmt._gh_json) as gh_json:
            out = mgmt.github_projects('example-owner')
        self.assertIn('--closed', gh_json.call_args.args[0])
        self.assertEqual([p['number'] for p in out['projects']], [3])
        with self.assertRaises(mgmt.ManagementError):
            mgmt.github_projects('bad owner;rm')
        os.environ['FAKE_GH_MODE'] = 'truncated'
        with self.assertRaisesRegex(mgmt.GitHubError, 'truncated'):
            mgmt.github_projects('example-owner')

    def test_the_project_list_limit_is_one_shared_constant_for_github_and_onboarding(self):
        # Item 3: github_projects and onboarding.project_for read the same limit (1000), and the truncation check stays.
        from unittest import mock
        import onboarding
        self.assertEqual(mgmt.PROJECT_LIST_LIMIT, 1000)
        with mock.patch.object(mgmt, '_gh_json', return_value={'projects': [], 'totalCount': 0}) as gh_json:
            mgmt.github_projects('example-owner')
        self.assertEqual(gh_json.call_args.args[0][-3:], ['--limit', '1000', '--closed'])
        # A list reported longer than the limit is refused as truncated, with the same limit on the call.
        with mock.patch.object(onboarding, 'gh', return_value={'projects': [], 'totalCount': 1001}) as gh:
            with self.assertRaisesRegex(ValueError, 'truncated'):
                onboarding.project_for('example-owner/one', 'example-owner', {'projects': []})
        self.assertIn('1000', gh.call_args.args)

    def test_gh_failure_on_repositories_is_github_error(self):
        os.environ['FAKE_GH_MODE'] = 'logged_out'
        with self.assertRaises(mgmt.GitHubError):
            mgmt.github_repositories(self.root / 'no-install')

    def test_github_releases_need_a_known_project_and_a_valid_repo(self):
        root = self.root / 'install'
        (root / 'state').mkdir(parents=True)
        (root / 'config.json').write_text(json.dumps({'projects': [
            {'name': 'example-project', 'repo': 'example-owner/one', 'enabled': True}]}), encoding='utf-8')
        out = mgmt.project_github_releases(root, 'example-project')
        self.assertEqual(out['releases'][0]['tag'], 'v1.2.0')
        with self.assertRaises(mgmt.NotFound):
            mgmt.project_github_releases(root, 'missing-project')

    def test_onboarding_launch_refuses_a_non_github_url_before_any_unit_starts(self):
        root = self.root / 'install'
        root.mkdir()
        with mock.patch.object(mgmt.subprocess, 'run') as run:
            with self.assertRaises(mgmt.ManagementError):
                mgmt.onboarding_launch(root, 'https://evil.example.com/x/y')
        run.assert_not_called()

    def test_onboarding_launch_passes_only_the_validated_argv_to_systemd_run(self):
        root = self.root / 'install'
        root.mkdir()
        import controller_db as cdb
        cdb.assign_roles(root / 'state' / storage.DB_NAME)
        seen = {}

        def record(argv, **kw):
            seen['argv'] = argv
            return subprocess.CompletedProcess(argv, 0, '', '')

        with mock.patch.object(mgmt, 'unit_state', side_effect=_unit_absent_except_update(None)), \
             mock.patch.object(mgmt, 'github_status', return_value={'ok': True}), \
             mock.patch.object(mgmt.subprocess, 'run', side_effect=record):
            out = mgmt.onboarding_launch(root, 'https://github.com/example-owner/one', add_ruleset=True, project_number=3)
        self.assertEqual(out, {'unit': 'autocontroller-onboarding.service', 'started': True})
        argv = seen['argv']
        self.assertEqual(argv[:7], ['systemd-run', '--user', '--unit=autocontroller-onboarding', '--collect', '--quiet',
                                    f'--setenv=PATH={os.environ["PATH"]}', '--'])
        self.assertEqual(argv[7:], [mgmt.SYSTEM_PYTHON, str(root / 'onboarding.py'), 'add',
                                    'https://github.com/example-owner/one', '--yes', '--add-ruleset',
                                    '--project-number', '3'])

    def test_apply_launch_keeps_its_argv_without_a_setenv(self):
        root = self.root / 'install'
        root.mkdir()
        seen = {}

        def record(argv, **kw):
            seen['argv'] = argv
            return subprocess.CompletedProcess(argv, 0, '', '')

        with mock.patch.object(mgmt, 'unit_state', side_effect=_unit_absent_except_update(None)), \
             mock.patch.object(mgmt.subprocess, 'run', side_effect=record):
            mgmt.apply_launch(root)
        self.assertNotIn('--setenv=PATH=' + os.environ['PATH'], seen['argv'])
        self.assertEqual(seen['argv'][:6], ['systemd-run', '--user', '--unit=autocontroller-apply', '--collect', '--quiet', '--'])

    def test_onboarding_launch_refuses_when_lifecycle_or_onboarding_lock_is_held_or_github_is_not_connected(self):
        import lifecycle
        root = self.root / 'install'
        root.mkdir()
        with mock.patch.object(lifecycle, '_lifecycle_lock_held', return_value=True), \
             mock.patch.object(mgmt.subprocess, 'run') as run:
            with self.assertRaises(mgmt.SettingsBusy):
                mgmt.onboarding_launch(root, 'https://github.com/example-owner/one')
        run.assert_not_called()
        with mock.patch.object(lifecycle, 'locked', side_effect=lifecycle.LifecycleError('held')), \
             mock.patch.object(mgmt.subprocess, 'run') as run:
            with self.assertRaises(mgmt.SettingsBusy):
                mgmt.onboarding_launch(root, 'https://github.com/example-owner/one')
        run.assert_not_called()
        os.environ['FAKE_GH_MODE'] = 'logged_out'
        # The agents gate runs first (a local read), so the agents are assigned here: the GitHub check is the refusal
        # under test.
        import controller_db as cdb
        cdb.assign_roles(root / 'state' / storage.DB_NAME)
        with mock.patch.object(mgmt, 'unit_state', side_effect=_unit_absent_except_update(None)), \
             mock.patch.object(mgmt.subprocess, 'run') as run:
            with self.assertRaisesRegex(mgmt.GitHubRefusal, 'connect GitHub first'):
                mgmt.onboarding_launch(root, 'https://github.com/example-owner/one')
        self.assertFalse(any('systemd-run' in c.args[0] for c in run.call_args_list if c.args))

    def test_onboarding_launch_is_refused_until_all_five_native_roles_have_a_model(self):
        # Agents gate: no default model and a role unset -> refused before any unit, naming the unassigned role.
        import controller_db as cdb
        root = self.root / 'install-agents'
        (root / 'state').mkdir(parents=True)
        cdb.assign_roles(root / 'state' / storage.DB_NAME, roles=['orchestrator', 'fixer', 'oracle', 'designer'])
        with mock.patch.object(mgmt, 'unit_state', side_effect=_unit_absent_except_update(None)), \
             mock.patch.object(mgmt, 'github_status', return_value={'ok': True}), \
             mock.patch.object(mgmt.subprocess, 'run') as run:
            with self.assertRaises(mgmt.LifecycleRefusal) as caught:
                mgmt.onboarding_launch(root, 'https://github.com/example-owner/one')
        run.assert_not_called()
        self.assertIn('explorer', str(caught.exception))
        self.assertNotIn('orchestrator, ', str(caught.exception))

    def test_onboarding_launch_is_allowed_once_all_five_native_roles_are_assigned(self):
        import controller_db as cdb
        root = self.root / 'install-five'
        (root / 'state').mkdir(parents=True)
        cdb.assign_roles(root / 'state' / storage.DB_NAME)
        with mock.patch.object(mgmt, 'unit_state', side_effect=_unit_absent_except_update(None)), \
             mock.patch.object(mgmt, 'github_status', return_value={'ok': True}), \
             mock.patch.object(mgmt.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')) as run:
            out = mgmt.onboarding_launch(root, 'https://github.com/example-owner/one')
        self.assertEqual(out, {'unit': 'autocontroller-onboarding.service', 'started': True})
        self.assertTrue(run.called)

    def test_a_fresh_install_with_no_controller_db_reaches_onboarding_through_the_wizard_writes(self):
        # #126 B1: no fixture creates controller.db. The catalog write creates it (storage.activate, origin fresh), the
        # role writes follow, and the onboarding gate then accepts the launch.
        root = self.root / 'install-fresh-wizard'
        (root / 'state').mkdir(parents=True)
        self.assertFalse((root / 'state' / storage.DB_NAME).exists())
        store = mgmt._catalog_store(root)
        try:
            with store.write() as tx:
                tx.replace_model_catalog({('example-provider', 'big'): {'id': 'big', 'variants': ['high']}})
        finally:
            store.close()
        self.assertTrue((root / 'state' / storage.DB_NAME).exists(), 'the first catalog write creates controller.db')
        for role in ('orchestrator', 'fixer', 'oracle', 'designer'):
            mgmt.roles_set(root, role, 'example-provider/big')
        with mock.patch.object(mgmt, 'github_status', return_value={'ok': True}), \
             mock.patch.object(mgmt, 'unit_state', side_effect=_unit_absent_except_update(None)), \
             mock.patch.object(mgmt.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')):
            with self.assertRaises(mgmt.LifecycleRefusal):
                mgmt.onboarding_launch(root, 'https://github.com/example-owner/one')  # explorer still unassigned
        mgmt.roles_set(root, 'explorer', 'example-provider/big', 'high')
        with mock.patch.object(mgmt, 'github_status', return_value={'ok': True}), \
             mock.patch.object(mgmt, 'unit_state', side_effect=_unit_absent_except_update(None)), \
             mock.patch.object(mgmt.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')) as run:
            out = mgmt.onboarding_launch(root, 'https://github.com/example-owner/one')
        self.assertEqual(out, {'unit': 'autocontroller-onboarding.service', 'started': True})
        self.assertTrue(run.called)

    def test_onboarding_gate_refusal_does_not_create_a_database_for_a_fresh_install(self):
        # The gate only reads: a fresh install with no roles is refused and no controller.db appears.
        root = self.root / 'install-fresh-gate'
        (root / 'state').mkdir(parents=True)
        with mock.patch.object(mgmt, 'github_status', return_value={'ok': True}), \
             mock.patch.object(mgmt.subprocess, 'run') as run:
            with self.assertRaises(mgmt.LifecycleRefusal):
                mgmt.onboarding_launch(root, 'https://github.com/example-owner/one')
        run.assert_not_called()
        self.assertFalse((root / 'state' / storage.DB_NAME).exists())

    def test_onboarding_launch_is_allowed_by_a_managed_default_model_without_role_rows(self):
        root = self.root / 'install-default-model'
        config = root / 'state' / 'runtime' / 'config' / 'opencode.json'
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({'model': 'example-provider/big'}), encoding='utf-8')
        with mock.patch.object(mgmt, 'unit_state', side_effect=_unit_absent_except_update(None)), \
             mock.patch.object(mgmt, 'github_status', return_value={'ok': True}), \
             mock.patch.object(mgmt.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')) as run:
            out = mgmt.onboarding_launch(root, 'https://github.com/example-owner/one')
        self.assertEqual(out, {'unit': 'autocontroller-onboarding.service', 'started': True})
        self.assertTrue(run.called)

    def test_onboarding_status_reads_the_record_and_the_transient_unit(self):
        root = self.root / 'install'
        (root / 'state').mkdir(parents=True)
        (root / 'state' / 'onboarding.json').write_text(json.dumps({'schema': 1, 'status': 'completed'}), encoding='utf-8')
        with mock.patch.object(mgmt, 'unit_state', side_effect=_unit_absent_except_update(None)):
            out = mgmt.onboarding_status(root)
        self.assertEqual(out['record']['status'], 'completed')
        self.assertEqual(out['unit'], {'state': 'unknown'})

    def _store_with_release(self, coord: dict, *, decision: str | None = None) -> Path:
        import storage
        install = Path(tempfile.mkdtemp(prefix='ac-rel-', dir=self.root))
        (install / 'state').mkdir(parents=True)
        (install / 'config.json').write_text(json.dumps({'projects': [
            {'name': 'example-project', 'repo': 'example-owner/one', 'enabled': True,
             'release': {'enabled': False}}]}), encoding='utf-8')
        db = install / 'state' / storage.DB_NAME
        storage.create_database(db, origin='fresh', now=1.0)
        store = storage.Store(db)
        try:
            with store.write() as tx:
                tx.upsert_project({'name': 'example-project', 'repo': 'example-owner/one', 'checkout': '/home/example/one'}, now=1.0)
                tx.save_release('example-project', coord, scope=[10, 11])
                if decision:
                    tx.set_decision('example-project', facts_key='k', outcome=decision, facts={})
        finally:
            store.close()
        return install

    def _feature_coord(self, **overrides) -> dict:
        base = {'type': 'FEATURE', 'phase': 'approval', 'number': 1, 'nonce': 'n', 'baseline': 'v1.0.0', 'candidate': 'aaa',
                'tag': None, 'notes': 'AI notes', 'qualification': {'sha': 'aaa', 'run_id': 9, 'dispatched_at': 5.0},
                'request': {'id': 3, 'created_at': 6.0, 'tag': 'v1.1.0', 'sha': 'aaa'}, 'request_nonce': 'rn'}
        base.update(overrides)
        return base

    def test_releases_show_approval_only_for_a_feature_in_approval_with_a_request(self):
        install = self._store_with_release(self._feature_coord(), decision='FEATURE')
        row = mgmt.releases_list(install)['releases'][0]
        self.assertEqual(row['repo'], 'example-owner/one')
        self.assertTrue(row['enabled'])
        self.assertFalse(row['release_enabled'])
        self.assertEqual(row['decision'], 'FEATURE')
        release = row['release']
        self.assertEqual(release['qualification'], {'sha': 'aaa', 'run_id': 9})
        self.assertTrue(release['request'])
        self.assertEqual(release['version_scope'], [10, 11])
        self.assertEqual(release['notes'], 'AI notes')
        self.assertEqual(release['approval'], {'tag': 'v1.1.0', 'sha': 'aaa',
                                               'phrase': 'APPROVE FEATURE RELEASE v1.1.0 aaa'})

    def test_releases_have_no_approval_block_outside_a_feature_approval_with_a_request(self):
        for coord in (self._feature_coord(phase='qualify'),
                      self._feature_coord(type='HOTFIX'),
                      self._feature_coord(request=None)):
            with self.subTest(coord=coord):
                install = self._store_with_release(coord)
                self.assertIsNone(mgmt.releases_list(install)['releases'][0]['release']['approval'])

    def test_the_approval_phrase_uses_the_candidate_sha_not_the_qualification_sha(self):
        # S6: the controller binds approval to the candidate, so the phrase carries it even when qualification differs.
        coord = self._feature_coord(candidate='ccc', qualification={'sha': 'qqq', 'run_id': 9})
        approval = mgmt._release_view(coord)['approval']
        self.assertEqual(approval, {'tag': 'v1.1.0', 'sha': 'ccc', 'phrase': 'APPROVE FEATURE RELEASE v1.1.0 ccc'})

    def test_projects_closes_the_store_even_when_a_read_raises(self):
        # Item 8: the store closes in a finally, so an unexpected error in the loop does not leak the connection.
        root = self.root / 'install-projects-close'
        (root / 'state').mkdir(parents=True)
        (root / 'config.json').write_text(json.dumps({'projects': [
            {'name': 'example-project', 'repo': 'example-owner/one', 'enabled': True}]}), encoding='utf-8')
        store = mock.Mock()
        import lifecycle
        with mock.patch.object(lifecycle, '_open_status_store', return_value=(store, None)), \
             mock.patch.object(lifecycle, 'status_state', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                mgmt.projects(root, now=1.0)
        store.close.assert_called_once()

    def test_no_candidate_means_no_approval_phrase_even_with_a_qualification_sha(self):
        # Item 9: without a candidate the controller would reject any phrase, so approval is null, not a qualification-SHA phrase.
        coord = self._feature_coord(candidate=None, qualification={'sha': 'qqq', 'run_id': 9})
        self.assertIsNone(mgmt._release_view(coord)['approval'])

    def test_the_entry_point_is_loaded_once_per_process(self):
        # #157: a second load after an update would pair a new entry point with the old controller_*.py parts.
        with mock.patch.object(mgmt, '_CONTROLLER', None):
            self.assertIs(mgmt._controller_module(), mgmt._controller_module())

    def test_the_backlog_attaches_the_task_only_to_the_matching_item(self):
        # S8: one checkpoint read; only the item whose Issue number matches the owned task carries `task`.
        root = self.root / 'install-backlog'
        (root / 'state').mkdir(parents=True)
        (root / 'config.json').write_text(json.dumps({'projects': [
            {'name': 'example-project', 'repo': 'example-owner/one', 'project_owner': 'example-owner',
             'project_number': 3, 'enabled': True}]}), encoding='utf-8')
        items = [{'number': 7, 'title': 'Seven', 'url': 'https://github.com/example-owner/one/issues/7', 'status': 'Ready'},
                 {'number': 8, 'title': 'Eight', 'url': 'https://github.com/example-owner/one/issues/8', 'status': 'Ready'}]
        task = {'kind': 'ISSUE', 'number': 8, 'phase': 'implement', 'url': 'https://github.com/example-owner/one/pull/9',
                'pr_number': 9}
        store = mock.Mock()
        store.load_checkpoint.return_value = task
        with mock.patch.object(mgmt, '_controller_module') as ctl, \
             mock.patch.object(mgmt, '_open_store', return_value=(store, None)):
            ctl.return_value.GitHubProject.return_value.active_items.return_value = items
            out = mgmt.project_backlog(root, 'example-project')
        self.assertEqual(store.load_checkpoint.call_count, 1)
        by_number = {i['number']: i['task'] for i in out['items']}
        self.assertIsNone(by_number[7])
        self.assertEqual(by_number[8], {'kind': 'ISSUE', 'number': 8, 'phase': 'implement',
                                        'url': 'https://github.com/example-owner/one/pull/9', 'pr_number': 9})

    def test_a_corrupt_release_value_is_null_not_a_500_and_the_store_is_closed(self):
        # S5: a corrupt evidence JSON column makes load_release raise; that project reads null, the rest still list.
        import sqlite3
        install = self._store_with_release(self._feature_coord(), decision='FEATURE')
        db = install / 'state' / 'controller.db'
        conn = sqlite3.connect(db)
        conn.execute("INSERT INTO release_evidence (release_id, kind, unattributed) "
                     "SELECT id, 'attribution_refusal', '{not json' FROM releases LIMIT 1")
        conn.commit()
        conn.close()
        out = mgmt.releases_list(install)
        self.assertTrue(out['available'])
        row = out['releases'][0]
        self.assertIsNone(row['release'])
        self.assertEqual(row['decision'], 'FEATURE')
        with mock.patch.object(mgmt, '_open_store') as opened:
            store = mock.Mock()
            store.load_release.side_effect = ValueError('corrupt')
            store.load_decision.return_value = None
            opened.return_value = (store, None)
            mgmt.releases_list(install)
        store.close.assert_called_once()

    def test_releases_are_empty_without_a_readable_database(self):
        # Absent: not activated. Schema 1 (a stopped upgrade, #301): pending migration, not "cannot be read".
        import controller_db as cdb
        root = self.root / 'install-empty'
        root.mkdir()
        (root / 'config.json').write_text(json.dumps({'projects': [{'name': 'example-project', 'repo': 'example-owner/one'}]}),
                                          encoding='utf-8')
        out = mgmt.releases_list(root)
        self.assertFalse(out['available'])
        self.assertEqual(out['database'], 'not activated yet')
        self.assertIsNone(out['releases'][0]['release'])
        self.assertIsNone(out['releases'][0]['decision'])
        (root / 'state').mkdir()
        cdb.schema_one_database(root / 'state' / 'controller.db')
        out = mgmt.releases_list(root)
        self.assertFalse(out['available'])
        self.assertEqual(out['database'], 'pending migration')
        self.assertEqual([r['project'] for r in out['releases']], ['example-project'])

    def test_projects_report_the_task_and_release_fields(self):
        root = self.root / 'install'
        (root / 'state').mkdir(parents=True)
        (root / 'config.json').write_text(json.dumps({'projects': [
            {'name': 'example-project', 'repo': 'example-owner/one', 'enabled': True}]}), encoding='utf-8')
        out = mgmt.projects(root, now=1.0)
        self.assertEqual(len(out), 1)
        self.assertIn('task', out[0])
        self.assertIn('release', out[0])
        self.assertIsNone(out[0]['task'])
        self.assertIsNone(out[0]['release'])


if __name__ == '__main__':
    unittest.main()
