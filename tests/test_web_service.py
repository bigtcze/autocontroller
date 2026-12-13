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


def write_fake_systemctl(install_root: Path) -> None:
    """A `systemctl` shim on PATH for the web server: it runs tests/fake_systemctl.py against a state file.

    The state file starts as an inactive controller unit. Tests change it through `set_unit_state`, never through
    the real user manager.
    """
    fake_bin = install_root / 'fake-bin'
    fake_bin.mkdir(mode=0o700, exist_ok=True)
    shim = fake_bin / 'systemctl'
    shim.write_text(f'#!/bin/sh\nexec {sys.executable} {ROOT / "tests" / "fake_systemctl.py"} "$@"\n', encoding='utf-8')
    shim.chmod(0o700)
    state = install_root / 'systemctl-state.json'
    if not state.exists():
        state.write_text(json.dumps({'calls': [], 'faults': []}), encoding='utf-8')


def set_unit_state(install_root: Path, *, active: str, sub: str, pid: int = 0, restarts: int = 0) -> None:
    """Script the fake controller unit's `show` result (the only unit state the web server reads)."""
    path = install_root / 'systemctl-state.json'
    data = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {'calls': [], 'faults': []}
    data['unit'] = {'ActiveState': active, 'SubState': sub, 'MainPID': pid, 'NRestarts': restarts}
    data['active'] = active == 'active'
    path.write_text(json.dumps(data), encoding='utf-8')


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


class WebServer:
    """One real `management.py serve` process bound to loopback, with a temporary install root."""

    def __init__(self, install_root: Path, port: int, *, extra: dict | None = None, trusted=None, bind='127.0.0.1'):
        self.install_root = install_root
        self.port = port
        self.process = None
        self.extra = extra or {}
        self.trusted = trusted or []
        self.bind = bind

    def __enter__(self):
        config = {'web': {'bind': self.bind, 'port': self.port, 'trusted_proxies': self.trusted}, **self.extra}
        (self.install_root / 'config.json').write_text(json.dumps(config), encoding='utf-8')
        # Every unit query goes to the fake systemctl (first on PATH) and its state file, never the real user manager.
        env = {'PATH': f'{self.install_root / "fake-bin"}{os.pathsep}{os.environ.get("PATH", "")}',
               'HOME': str(self.install_root), 'PYTHONUNBUFFERED': '1',
               'FAKE_SYSTEMCTL_STATE': str(self.install_root / 'systemctl-state.json')}
        write_fake_systemctl(self.install_root)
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


_ROUTE_LISTING = r'''
import json, sys
sys.path.insert(0, sys.argv[1])
import web_app, management as mgmt
from pathlib import Path
app = web_app.create_app(Path(sys.argv[2]), mgmt.web_defaults())
out = []
for route in app.routes:
    path = getattr(route, 'path', '')
    if path.startswith('/api/v1/'):
        for method in sorted(getattr(route, 'methods', ()) - {'HEAD', 'OPTIONS'}):
            out.append([method, path])
print(json.dumps(out))
'''


def _app_routes(install_root: Path):
    """(method, path) for every /api/v1 route of the real app, built by the venv python (FastAPI lives there).

    Runs in a subprocess with a timeout; the test fails (never skips) if the listing cannot be produced.
    """
    venv_python = mgmt.python_of(mgmt.web_venv_dir(ROOT))
    proc = subprocess.run([str(venv_python), '-I', '-c', _ROUTE_LISTING, str(ROOT), str(install_root)],
                          capture_output=True, text=True, timeout=60, check=False)
    if proc.returncode != 0:
        raise AssertionError(f'route listing failed: {proc.stderr[-600:]}')
    return [tuple(item) for item in json.loads(proc.stdout)]


def _concrete(path: str) -> str:
    """Fill route parameters with safe sample values so the request reaches the auth check."""
    return path.replace('{name}', 'example-project').replace('{file_name}', 'cycle.log').replace('{role}', 'oracle')


class SlicePlusWebTests(unittest.TestCase):
    """Slice B over real HTTP: fixture install, controller-stopped reads, proxy/SSE, independence, auth iteration."""

    @classmethod
    def setUpClass(cls):
        venv = mgmt.web_venv_dir(ROOT)
        if not mgmt.python_of(venv).is_file():
            raise AssertionError(f'web venv missing; run: python3 {ROOT / "management.py"} web-env install')

    def fixture_install(self, *, trusted=None, bind='127.0.0.1'):
        root = Path(tempfile.mkdtemp(prefix='ac-web-b-'))
        self.addCleanup(shutil.rmtree, root, True)
        (root / 'state').mkdir(mode=0o700)
        project = {'name': 'example-project', 'repo': 'example-owner/example-project',
                   'directory': '/home/example/repositories/example-project', 'project_owner': 'example-owner',
                   'project_number': 1, 'enabled': True}
        extra = {'projects': [project], 'poll_seconds': 300, 'opencode': {'provider_api_key': 'fixture-secret'}}
        server = WebServer(root, free_port(), extra=extra, trusted=trusted or [], bind=bind)
        server.__enter__()
        self.addCleanup(server.close)
        return root, server

    def admin(self, root, server):
        token = (root / 'state' / 'web' / 'setup-token').read_text(encoding='utf-8').strip()
        status, headers, raw = server.request('POST', '/api/v1/setup', {'token': token, 'password': PASSWORD})
        self.assertEqual(status, 200, raw)
        return {'Cookie': f'{mgmt.SESSION_COOKIE}={cookie_of(headers)}'}, json.loads(raw)['csrf_token']

    def test_every_api_route_refuses_requests_without_a_session(self):
        root, server = self.fixture_install()
        routes = _app_routes(root)
        self.assertTrue(routes, 'the app exposes API routes')
        public = {('GET', '/api/v1/health'), ('GET', '/api/v1/setup'), ('POST', '/api/v1/setup'),
                  ('POST', '/api/v1/login')}
        for method, path in routes:
            if (method, path) in public:
                continue
            with self.subTest(method=method, path=path):
                status, _, _ = server.request(method, _concrete(path), body={} if method != 'GET' else None,
                                              headers={'Content-Type': 'application/json'})
                self.assertEqual(status, 401, f'{method} {path} must need a session')

    def test_controller_stopped_reads_work_and_runtime_is_503(self):
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        for path in ('/api/v1/status', '/api/v1/projects', '/api/v1/projects/example-project/diagnostics',
                     '/api/v1/projects/example-project/logs', '/api/v1/engram', '/api/v1/roles',
                     '/api/v1/settings', '/api/v1/projects/example-project/recovery'):
            with self.subTest(path=path):
                status, _, raw = server.request('GET', path, headers=headers)
                self.assertEqual(status, 200, raw)
        status, _, raw = server.request('GET', '/api/v1/runtime', headers=headers)
        self.assertEqual(status, 503, raw)
        self.assertEqual(json.loads(raw)['error'], 'runtime_unavailable')

    def fake_controller(self, root):
        """A live stand-in for the controller process: a sleeping child whose identity ready.json records.

        Returns the Popen. The test kills it to model a controller failure; the web service must report and keep serving.
        """
        proc = subprocess.Popen([sys.executable, '-c', 'import time\ntime.sleep(600)'])
        # Cleanups run last-in first-out: the kill must be registered after the wait so it runs first.
        self.addCleanup(proc.wait)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        # Field 22 (starttime) after the last ')', the same rule as lifecycle.process_start_ticks.
        ticks = int(Path(f'/proc/{proc.pid}/stat').read_text().rsplit(')', 1)[1].split()[19])
        (root / 'state').mkdir(exist_ok=True)
        (root / 'state' / 'ready.json').write_text(json.dumps(
            {'schema': 1, 'pid': proc.pid, 'started': ticks, 'config_sha256': None}), encoding='utf-8')
        set_unit_state(root, active='active', sub='running', pid=proc.pid)
        return proc

    def test_controller_failure_and_restart_keep_the_same_session(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        proc = self.fake_controller(root)
        status, _, raw = server.request('GET', '/api/v1/status', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertTrue(json.loads(raw)['controller']['running'])

        proc.kill()
        proc.wait()
        set_unit_state(root, active='activating', sub='auto-restart', pid=0, restarts=1)
        status, _, raw = server.request('GET', '/api/v1/status', headers=headers)
        self.assertEqual(status, 200, 'a dead controller is reported, not an error for the panel')
        self.assertFalse(json.loads(raw)['controller']['running'])

        self.fake_controller(root)
        set_unit_state(root, active='active', sub='running', pid=0, restarts=1)
        status, _, raw = server.request('GET', '/api/v1/status', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertTrue(json.loads(raw)['controller']['running'])
        # The same browser session still works after the controller restarted; CSRF unchanged.
        status, _, _ = server.request('GET', '/api/v1/session', headers=headers)
        self.assertEqual(status, 200)

    def test_engram_unavailable_is_reported_without_failing_the_panel(self):
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        memory = root / 'state' / 'memory'
        memory.mkdir(mode=0o700, parents=True)
        (memory / 'health.json').write_text('{not json', encoding='utf-8')
        status, _, raw = server.request('GET', '/api/v1/engram', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertIn(json.loads(raw).get('state'), ('unknown', 'stopped', 'failed', 'unhealthy', 'retrying'))
        status, _, raw = server.request('GET', '/api/v1/status', headers=headers)
        self.assertEqual(status, 200, raw)

    def test_web_restart_leaves_a_fake_controller_and_its_checkpoint_untouched(self):
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        proc = self.fake_controller(root)
        import storage
        db = root / 'state' / storage.DB_NAME
        storage.create_database(db, origin='fresh', now=1.0)
        db_before = db.read_bytes()
        ready_before = (root / 'state' / 'ready.json').read_bytes()

        server.close()
        status_code = server.process.poll() if server.process else None
        self.assertIsNotNone(status_code, 'the web service stopped')
        self.assertIsNone(proc.poll(), 'stopping the web service must not stop the controller')
        self.assertEqual(db.read_bytes(), db_before, 'the web service must not write controller.db')
        self.assertEqual((root / 'state' / 'ready.json').read_bytes(), ready_before)

        restarted = WebServer(root, free_port(), extra={'projects': [], 'poll_seconds': 300})
        restarted.__enter__()
        self.addCleanup(restarted.close)
        self.assertIsNone(proc.poll(), 'the controller process is still alive after the web restart')
        status, _, raw = restarted.request('GET', '/api/v1/status', headers=headers)
        self.assertEqual(status, 401, 'the restart keeps the store but a new process needs a fresh login')
        self.assertEqual(db.read_bytes(), db_before)

    def test_settings_form_and_json_writes_agree_and_redact_over_http(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        status, _, raw = server.request('GET', '/api/v1/settings', headers=headers)
        self.assertEqual(status, 200)
        doc = json.loads(raw)
        self.assertEqual(doc['config']['opencode']['provider_api_key'], mgmt.REDACTED)
        self.assertNotIn(b'fixture-secret', raw)
        mutate = {**headers, 'X-CSRF-Token': csrf}
        status, _, raw = server.request('PATCH', '/api/v1/settings',
                                        {'revision': doc['revision'], 'changes': {'poll_seconds': 90}}, headers=mutate)
        self.assertEqual(status, 200, raw)
        after_patch = json.loads(raw)
        status, _, raw = server.request('PUT', '/api/v1/settings',
                                        {'revision': after_patch['revision'], 'config': {
                                            **after_patch['config'], 'poll_seconds': 60}}, headers=mutate)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads((root / 'config.json').read_text(encoding='utf-8'))['poll_seconds'], 60)
        self.assertEqual(json.loads((root / 'config.json').read_text(encoding='utf-8'))['opencode']['provider_api_key'],
                         'fixture-secret', 'a redacted placeholder must keep the stored credential')

    def test_stale_settings_revision_is_409_over_http(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        status, _, raw = server.request('GET', '/api/v1/settings', headers=headers)
        revision = json.loads(raw)['revision']
        (root / 'config.json').write_text(json.dumps({'projects': [], 'poll_seconds': 1}), encoding='utf-8')
        status, _, raw = server.request('PATCH', '/api/v1/settings', {'revision': revision, 'changes': {'poll_seconds': 2}},
                                        headers={**headers, 'X-CSRF-Token': csrf})
        self.assertEqual(status, 409, raw)

    def test_reverse_proxy_from_a_trusted_peer_gives_secure_cookie_origin_and_sse(self):
        """Default bind (0.0.0.0) + a stdlib streaming proxy adding X-Forwarded-* from a trusted loopback peer.

        The app sees the peer 127.0.0.1 (trusted), resolves https + the panel host, sets a Secure cookie, accepts
        the matching Origin and rejects a foreign one, and delivers the first SSE event through the proxy.
        """
        import threading
        import http.server
        # The app listens on the default bind (0.0.0.0) and trusts only the loopback peer the proxy connects from.
        root, server = self.fixture_install(trusted=['127.0.0.1/32'], bind='0.0.0.0')
        proxy_port = free_port()
        upstream = ('127.0.0.1', server.port)

        class Proxy(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def _forward(self):
                conn = http.client.HTTPConnection(*upstream, timeout=REQUEST_TIMEOUT)
                try:
                    length = int(self.headers.get('Content-Length') or 0)
                    body = self.rfile.read(length) if length else None
                    headers = {k: v for k, v in self.headers.items() if k.lower() not in ('host', 'connection')}
                    headers['X-Forwarded-For'] = '198.51.100.20'
                    headers['X-Forwarded-Proto'] = 'https'
                    headers['X-Forwarded-Host'] = 'panel.example.invalid'
                    conn.request(self.command, self.path, body=body, headers=headers)
                    response = conn.getresponse()
                    try:
                        self.send_response(response.status)
                        for name, value in response.getheaders():
                            if name.lower() not in ('connection', 'transfer-encoding', 'content-length'):
                                self.send_header(name, value)
                        self.send_header('Connection', 'close')
                        self.end_headers()
                        while True:
                            chunk = response.read1(4096) if hasattr(response, 'read1') else response.read(4096)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            self.wfile.flush()
                    finally:
                        response.close()
                finally:
                    conn.close()

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _forward

        httpd = http.server.ThreadingHTTPServer(('127.0.0.1', proxy_port), Proxy)
        httpd.daemon_threads = True
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

        def proxied(method, path, body=None, headers=None):
            conn = http.client.HTTPConnection('127.0.0.1', proxy_port, timeout=REQUEST_TIMEOUT)
            try:
                data = json.dumps(body).encode('utf-8') if body is not None else None
                head = {'Content-Type': 'application/json', 'Host': 'panel.example.invalid', **(headers or {})}
                conn.request(method, path, body=data, headers=head)
                response = conn.getresponse()
                raw = response.read()
                return response.status, {k.lower(): v for k, v in response.getheaders()}, raw
            finally:
                conn.close()

        # Fresh install: setup through the proxy gives a Secure cookie because the resolved scheme is https.
        token = (root / 'state' / 'web' / 'setup-token').read_text(encoding='utf-8').strip()
        status, headers, raw = proxied('POST', '/api/v1/setup', {'token': token, 'password': PASSWORD})
        self.assertEqual(status, 200, raw)
        cookie_header = headers.get('set-cookie', '')
        self.assertIn('Secure', cookie_header)
        self.assertIn('HttpOnly', cookie_header)
        self.assertIn('SameSite=strict', cookie_header)
        cookie = cookie_of({'set-cookie': cookie_header})
        csrf = json.loads(raw)['csrf_token']
        session = {'Cookie': f'{mgmt.SESSION_COOKIE}={cookie}'}

        # Origin: the resolved external origin is accepted; a foreign origin is refused.
        status, _, raw = proxied('PATCH', '/api/v1/settings', {'revision': 'x', 'changes': {}},
                                 headers={**session, 'X-CSRF-Token': csrf, 'Origin': 'https://attacker.example.invalid'})
        self.assertEqual(status, 403, raw)
        status, _, raw = proxied('GET', '/api/v1/settings', headers=session)
        self.assertEqual(status, 200, raw)
        revision = json.loads(raw)['revision']
        status, _, raw = proxied('PATCH', '/api/v1/settings', {'revision': revision, 'changes': {'poll_seconds': 77}},
                                 headers={**session, 'X-CSRF-Token': csrf, 'Origin': 'https://panel.example.invalid'})
        self.assertEqual(status, 200, raw)

        # SSE: the first status event arrives through the proxy (read the stream until the event line).
        conn = http.client.HTTPConnection('127.0.0.1', proxy_port, timeout=REQUEST_TIMEOUT)
        try:
            conn.request('GET', '/api/v1/events', headers={**session, 'Host': 'panel.example.invalid'})
            response = conn.getresponse()
            try:
                self.assertEqual(response.status, 200)
                self.assertTrue(response.getheader('content-type', '').startswith('text/event-stream'))
                self.assertEqual(response.getheader('cache-control'), 'no-cache')
                self.assertEqual(response.getheader('x-accel-buffering'), 'no')
                first = b''
                while b'\n\n' not in first:
                    line = response.fp.readline()
                    if not line:
                        break
                    first += line
                self.assertIn(b'event: status', first, first)
            finally:
                response.close()
        finally:
            conn.close()

    def test_untrusted_peer_forwarded_headers_are_ignored(self):
        """A direct request from an untrusted peer with forged X-Forwarded-* gets an insecure cookie and the real host."""
        root, server = self.fixture_install()
        token = (root / 'state' / 'web' / 'setup-token').read_text(encoding='utf-8').strip()
        status, headers, raw = server.request('POST', '/api/v1/setup', {'token': token, 'password': PASSWORD},
                                              headers={'X-Forwarded-Proto': 'https',
                                                       'X-Forwarded-Host': 'panel.example.invalid',
                                                       'X-Forwarded-For': '203.0.113.5'})
        self.assertEqual(status, 200, raw)
        self.assertNotIn('Secure', headers.get('set-cookie', ''), 'forged proto must not make the cookie Secure')

    def test_unit_files_are_independent_of_each_other(self):
        web = (ROOT / 'autocontroller-web.service').read_text(encoding='utf-8')
        for directive in ('Requires=', 'Requisite=', 'BindsTo=', 'PartOf=', 'After=', 'Wants='):
            self.assertNotIn(directive, web, f'the web unit must not declare {directive}')
        for unit in ('autocontroller.service', 'autocontroller-runtime.service'):
            text = (ROOT / unit).read_text(encoding='utf-8')
            self.assertNotIn('autocontroller-web', text, f'{unit} must not reference the web unit')


if __name__ == '__main__':
    unittest.main()
