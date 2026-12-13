"""Real uvicorn web service over HTTP (issue #119, slice A): setup, login, CSRF, logout, password, headers, throttle.

Starts `python3 management.py serve --install-root <tmp>` on 127.0.0.1 with a free port. Needs the hash-pinned web
venv in this checkout: `python3 management.py web-env install` (network, once). Without it the tests FAIL with that
command; they never skip.
"""
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import management as mgmt

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = 'correct horse battery'
NEW_PASSWORD = 'another long password'
START_TIMEOUT = 30
REQUEST_TIMEOUT = 10


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


class WebServer:
    """One real `management.py serve` process bound to loopback, with a temporary install root."""

    def __init__(self, install_root: Path, port: int):
        self.install_root = install_root
        self.port = port
        self.process = None

    def __enter__(self):
        (self.install_root / 'config.json').write_text(
            json.dumps({'web': {'bind': '127.0.0.1', 'port': self.port, 'trusted_proxies': []}}), encoding='utf-8')
        env = {'PATH': os.environ.get('PATH', ''), 'HOME': str(self.install_root), 'PYTHONUNBUFFERED': '1'}
        self.process = subprocess.Popen(
            [sys.executable, str(ROOT / 'management.py'), 'serve', '--install-root', str(self.install_root)],
            cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise AssertionError(f'web service exited early: {self.process.stderr.read()[-600:]}')
            try:
                self.request('GET', '/api/v1/health')
                return self
            except OSError:
                time.sleep(0.1)
        self.close()
        raise AssertionError('web service did not start listening within 30 s')

    def __exit__(self, *exc):
        self.close()

    def close(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)
        if self.process is not None and self.process.stderr:
            self.process.stderr.close()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=REQUEST_TIMEOUT)
        try:
            data = None
            head = dict(headers or {})
            if body is not None:
                data = json.dumps(body).encode('utf-8')
                head.setdefault('Content-Type', 'application/json')
            conn.request(method, path, body=data, headers=head)
            response = conn.getresponse()
            raw = response.read()
            return response.status, {name.lower(): value for name, value in response.getheaders()}, raw
        finally:
            conn.close()


def cookie_of(headers: dict) -> str:
    for name, value in headers.items():
        if name.lower() == 'set-cookie' and value.startswith(mgmt.SESSION_COOKIE + '='):
            return value.split(';', 1)[0].split('=', 1)[1]
    raise AssertionError('no session cookie in response')


class WebServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        venv = mgmt.web_venv_dir(ROOT)
        if not mgmt.python_of(venv).is_file():
            raise AssertionError(f'web venv missing; run: python3 {ROOT / "management.py"} web-env install')

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='ac-web-'))
        self.server = WebServer(self.root, free_port())
        self.server.__enter__()
        self.addCleanup(self.cleanup_server)

    def cleanup_server(self):
        self.server.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def setup_admin(self) -> tuple:
        token = (self.root / 'state' / 'web' / 'setup-token').read_text(encoding='utf-8').strip()
        status, headers, raw = self.server.request('POST', '/api/v1/setup',
                                                   {'token': token, 'password': PASSWORD})
        self.assertEqual(status, 200, raw)
        return cookie_of(headers), json.loads(raw)['csrf_token']

    def test_protected_routes_refuse_requests_without_a_session(self):
        status, _, raw = self.server.request('GET', '/api/v1/session')
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(raw)['error'], 'unauthenticated')

    def test_health_is_minimal_and_setup_is_required_on_a_fresh_install(self):
        status, _, raw = self.server.request('GET', '/api/v1/health')
        self.assertEqual((status, json.loads(raw)), (200, {'status': 'ok'}))
        status, _, raw = self.server.request('GET', '/api/v1/setup')
        self.assertEqual(json.loads(raw), {'required': True})

    def test_wrong_setup_token_is_refused_and_right_token_creates_the_admin(self):
        status, _, _ = self.server.request('POST', '/api/v1/setup',
                                           {'token': 'wrong', 'password': PASSWORD})
        self.assertEqual(status, 403)
        self.assertFalse((self.root / 'state' / 'web' / 'auth.json').exists())
        self.setup_admin()
        status, _, raw = self.server.request('POST', '/api/v1/setup',
                                             {'token': 'again', 'password': PASSWORD})
        self.assertEqual(status, 409, raw)

    def test_login_session_csrf_and_logout(self):
        cookie, csrf = self.setup_admin()
        session_headers = {'Cookie': f'{mgmt.SESSION_COOKIE}={cookie}'}
        status, _, _ = self.server.request('GET', '/api/v1/session', headers=session_headers)
        self.assertEqual(status, 200)

        status, _, _ = self.server.request('POST', '/api/v1/logout', {}, headers=session_headers)
        self.assertEqual(status, 403, 'logout without X-CSRF-Token must be refused')
        status, _, _ = self.server.request('POST', '/api/v1/logout', {},
                                           headers={**session_headers, 'X-CSRF-Token': csrf})
        self.assertEqual(status, 200)
        status, _, _ = self.server.request('GET', '/api/v1/session', headers=session_headers)
        self.assertEqual(status, 401, 'logout must delete the server-side session')

        status, headers, _ = self.server.request('POST', '/api/v1/login', {'password': PASSWORD})
        self.assertEqual(status, 200)
        self.assertIn('HttpOnly', headers.get('set-cookie', ''))
        self.assertIn('SameSite=strict', headers.get('set-cookie', ''))
        self.assertNotIn('Secure', headers.get('set-cookie', ''), 'http origin must not get a Secure cookie')

    def test_wrong_password_is_refused_and_repeated_failures_are_throttled_over_http(self):
        self.setup_admin()
        for _ in range(mgmt.LOGIN_FAILURES):
            status, _, _ = self.server.request('POST', '/api/v1/login', {'password': 'wrong password here'})
            self.assertEqual(status, 401)
        status, headers, raw = self.server.request('POST', '/api/v1/login', {'password': PASSWORD})
        self.assertEqual(status, 429, raw)
        self.assertGreaterEqual(int(headers['retry-after']), 1)

    def test_csrf_is_required_for_password_change_and_other_sessions_are_revoked(self):
        cookie, csrf = self.setup_admin()
        session = {'Cookie': f'{mgmt.SESSION_COOKIE}={cookie}'}
        _, headers, raw = self.server.request('POST', '/api/v1/login', {'password': PASSWORD})
        other = cookie_of(headers)
        other_session = {'Cookie': f'{mgmt.SESSION_COOKIE}={other}'}

        body = {'current_password': PASSWORD, 'new_password': NEW_PASSWORD}
        status, _, _ = self.server.request('POST', '/api/v1/password', body, headers=session)
        self.assertEqual(status, 403)
        status, _, _ = self.server.request('POST', '/api/v1/password', body,
                                           headers={**session, 'X-CSRF-Token': csrf})
        self.assertEqual(status, 200)

        status, _, _ = self.server.request('GET', '/api/v1/session', headers=other_session)
        self.assertEqual(status, 401, 'password change must invalidate the other sessions')
        status, _, _ = self.server.request('GET', '/api/v1/session', headers=session)
        self.assertEqual(status, 200)
        status, _, _ = self.server.request('POST', '/api/v1/login', {'password': NEW_PASSWORD})
        self.assertEqual(status, 200)

    def test_security_headers_and_no_store_on_api_responses(self):
        status, headers, _ = self.server.request('GET', '/api/v1/health')
        self.assertEqual(status, 200)
        self.assertEqual(headers.get('x-content-type-options'), 'nosniff')
        self.assertEqual(headers.get('x-frame-options'), 'DENY')
        self.assertEqual(headers.get('referrer-policy'), 'same-origin')
        self.assertIn("default-src 'self'", headers.get('content-security-policy', ''))
        self.assertEqual(headers.get('cache-control'), 'no-store')
        self.assertNotIn('server', headers)

    def test_mutations_require_json_and_a_matching_origin(self):
        status, _, _ = self.server.request('POST', '/api/v1/login', None,
                                           headers={'Content-Type': 'text/plain'})
        self.assertEqual(status, 415)
        status, _, _ = self.server.request('POST', '/api/v1/login', {'password': PASSWORD},
                                           headers={'Origin': 'https://attacker.example.invalid'})
        self.assertEqual(status, 403)

    def test_openapi_schema_needs_a_session_and_docs_pages_are_not_the_schema(self):
        status, _, _ = self.server.request('GET', '/api/v1/openapi.json')
        self.assertEqual(status, 401)
        for path in ('/docs', '/redoc', '/openapi.json'):
            with self.subTest(path=path):
                status, _, raw = self.server.request('GET', path)
                self.assertNotIn(b'"openapi"', raw)
                self.assertNotIn(b'"paths"', raw)


if __name__ == '__main__':
    unittest.main()
