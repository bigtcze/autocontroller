"""Real uvicorn web service over HTTP (issue #119, slice A): setup, login, CSRF, logout, password, headers, throttle.

Starts `python3 management.py serve --install-root <tmp>` on 127.0.0.1 with a free port. Needs the hash-pinned web
venv in this checkout: `python3 management.py web-env install` (network, once). Without it the tests FAIL with that
command; they never skip.
"""
import contextlib
import http.client
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import management as mgmt

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = 'correct horse battery'
NEW_PASSWORD = 'another long password'
START_TIMEOUT = 30
REQUEST_TIMEOUT = 10


FAKE_SYSTEMCTL_SHIM = r'''#!/usr/bin/env python3
"""systemctl shim for the web tests. `show` of the apply unit is answered from state/apply-unit.json (absent: not
loaded). Everything else goes to tests/fake_systemctl.py, which models the controller and runtime units only.
When $FAKE_SYSTEMCTL_DELAY_FILE exists, every call first sleeps for its seconds (B4: a slow dependency)."""
import json
import os
import subprocess
import sys
import time
APPLY_UNIT = 'autocontroller-apply.service'
# #127 slice 3: the web-started update unit reads its state from its own file (absent: not loaded), like apply.
UPDATE_UNIT = 'autocontroller-update.service'
DELAY_FILE = os.environ.get('FAKE_SYSTEMCTL_DELAY_FILE', '')
if DELAY_FILE and os.path.exists(DELAY_FILE):
    time.sleep(float(open(DELAY_FILE, encoding='utf-8').read().strip() or 0))
STATE_FILES = {APPLY_UNIT: 'FAKE_APPLY_UNIT_STATE', UPDATE_UNIT: 'FAKE_UPDATE_UNIT_STATE'}
unit_name = next((u for u in STATE_FILES if len(sys.argv) >= 4 and sys.argv[1:3] == ['--user', 'show']
                  and u in sys.argv[3:]), None)
if unit_name:
    path = os.environ[STATE_FILES[unit_name]]
    # An absent state file is a unit that is not loaded: the real manager's `show` exits 0 with ActiveState=inactive
    # (see tests/fake_systemctl.py). A present file answers as written, so an unreadable state stays testable.
    unit = json.load(open(path, encoding='utf-8')) if os.path.exists(path) else {
        'ActiveState': 'inactive', 'SubState': 'dead', 'MainPID': 0, 'NRestarts': 0}
    for key in (a[2:] for a in sys.argv[3:] if a.startswith('-p')):
        print(f'{key}={unit[key]}')
    sys.exit(0)
sys.exit(subprocess.run([sys.executable, os.environ['FAKE_SYSTEMCTL_IMPL'], *sys.argv[1:]]).returncode)
'''


def write_fake_systemctl(install_root: Path) -> None:
    """A `systemctl` shim on PATH for the web server (see FAKE_SYSTEMCTL_SHIM); tests never reach the real manager."""
    fake_bin = install_root / 'fake-bin'
    fake_bin.mkdir(mode=0o700, exist_ok=True)
    shim = fake_bin / 'systemctl'
    shim.write_text(FAKE_SYSTEMCTL_SHIM, encoding='utf-8')
    shim.chmod(0o700)
    state = install_root / 'systemctl-state.json'
    if not state.exists():
        state.write_text(json.dumps({'calls': [], 'faults': []}), encoding='utf-8')


FAKE_SYSTEMD_RUN = r'''#!/usr/bin/env python3
"""Fake `systemd-run` for the web tests: records argv to $FAKE_SYSTEMD_RUN_LOG; exit code from $FAKE_SYSTEMD_RUN_RC."""
import json
import os
import sys
with open(os.environ['FAKE_SYSTEMD_RUN_LOG'], 'a', encoding='utf-8') as log:
    log.write(json.dumps(sys.argv[1:]) + '\n')
sys.exit(int(os.environ.get('FAKE_SYSTEMD_RUN_RC', '0')))
'''


def write_fake_systemd_run(install_root: Path) -> None:
    """A `systemd-run` shim first on PATH (the web server's PATH). It only records argv; it never starts a unit."""
    shim = install_root / 'fake-bin' / 'systemd-run'
    shim.parent.mkdir(mode=0o700, exist_ok=True)
    shim.write_text(FAKE_SYSTEMD_RUN, encoding='utf-8')
    shim.chmod(0o700)


# A `journalctl` shim first on PATH for the web server. It records argv to a log, then answers from
# $FAKE_JOURNAL_FILE (JSON lines, one journal entry each) or, when $FAKE_JOURNAL_FAIL is set, exits with that code.
# It refuses any option it was not written to expect, so a bad argv shows up as a failure, not as a real read.
FAKE_JOURNALCTL = r'''#!/usr/bin/env python3
import json
import os
import sys
LOG = os.environ.get('FAKE_JOURNAL_LOG', '')
if LOG:
    with open(LOG, 'a', encoding='utf-8') as fh:
        fh.write(json.dumps(sys.argv[1:]) + '\n')
if os.environ.get('FAKE_JOURNAL_FAIL'):
    sys.exit(int(os.environ['FAKE_JOURNAL_FAIL']))
known = ('--user', '-o', 'json', '--no-pager', '--output-fields=', '--lines=', '--reverse',
         '--since=', '--until=', '--cursor=', '--after-cursor=')
MATCH = ('_SYSTEMD_USER_UNIT=', 'USER_UNIT=')
for arg in sys.argv[1:]:
    if not arg.startswith(known + MATCH) and arg not in ('json', '--user', '+'):
        print(f'fake journalctl: unexpected argument {arg!r}', file=sys.stderr)
        sys.exit(2)
# journalctl 'Please specify only one of --since=, --cursor=, --cursor-file=, and --after-cursor=' (exit 1): the real CLI
# refuses --since together with a cursor, so the shim does too.
if any(a.startswith('--since=') for a in sys.argv[1:]) and any(a.startswith(('--cursor=', '--after-cursor=')) for a in sys.argv[1:]):
    print('Please specify only one of --since=, --cursor=, --cursor-file=, and --after-cursor=', file=sys.stderr)
    sys.exit(1)
# Journal match semantics: matches on one field are ORed; different fields in a group are ANDed; `+` ORs the groups.
GROUPS = [[]]
for arg in sys.argv[1:]:
    if arg == '+':
        GROUPS.append([])
    elif arg.startswith(MATCH):
        GROUPS[-1].append(arg)
def keep(entry):
    groups = [g for g in GROUPS if g]
    if not groups:
        return True
    for group in groups:
        by_field = {}
        for match in group:
            field, value = match.split('=', 1)
            by_field.setdefault(field, set()).add(value)
        if all(entry.get(field) in values for field, values in by_field.items()):
            return True
    return False
path = os.environ.get('FAKE_JOURNAL_FILE', '')
if path and os.path.exists(path):
    lines = [line for line in open(path, encoding='utf-8').read().splitlines() if line.strip()]
    # Like journalctl --reverse: newest first (the fixture is written oldest first).
    if '--reverse' in sys.argv[1:]:
        lines.reverse()
    # Like journalctl: --cursor=C starts AT entry C (inclusive); --after-cursor=C starts after it.
    for arg in sys.argv[1:]:
        if arg.startswith('--cursor=') or arg.startswith('--after-cursor='):
            key = arg.split('=', 1)[1]
            ids = [json.loads(line).get('__CURSOR') for line in lines]
            if key in ids:
                start = ids.index(key)
                lines = lines[start:] if arg.startswith('--cursor=') else lines[start + 1:]
    # Like journalctl matches (applied before --lines): the unit attribution fields, as described above.
    lines = [line for line in lines if keep(json.loads(line))]
    # Like journalctl --since=@N / --until=@N (epoch seconds, inclusive): bounds against __REALTIME_TIMESTAMP (µs).
    for arg in sys.argv[1:]:
        if arg.startswith('--since=@'):
            bound = int(arg.split('@', 1)[1]) * 1_000_000
            lines = [line for line in lines if int(json.loads(line)['__REALTIME_TIMESTAMP']) >= bound]
        elif arg.startswith('--until=@'):
            bound = int(arg.split('@', 1)[1]) * 1_000_000
            lines = [line for line in lines if int(json.loads(line)['__REALTIME_TIMESTAMP']) <= bound]
    # Like journalctl --lines=N: at most N entries after the cursor/reverse handling.
    for arg in sys.argv[1:]:
        if arg.startswith('--lines='):
            lines = lines[:int(arg.split('=', 1)[1])]
    sys.stdout.write(''.join(line + '\n' for line in lines))
sys.exit(0)
'''


def write_fake_journalctl(install_root: Path) -> None:
    """A `journalctl` shim first on PATH for the web server (see FAKE_JOURNALCTL). Tests never read the real journal."""
    shim = install_root / 'fake-bin' / 'journalctl'
    shim.parent.mkdir(mode=0o700, exist_ok=True)
    shim.write_text(FAKE_JOURNALCTL, encoding='utf-8')
    shim.chmod(0o700)


FAKE_GH = r'''#!/usr/bin/env python3
"""gh stand-in for the web tests: answers the GitHub read routes from fixed JSON; anything else exits 4."""
import json, sys
args = sys.argv[1:]
import os
# The test toggles sign-out with a flag file in the install root (the server's gh inherits that path, not test state).
SIGNED_OUT = os.path.exists(os.path.join(os.environ.get('HOME', ''), 'gh-signed-out'))
if args[:2] == ['auth', 'status']:
    sys.exit(1 if SIGNED_OUT else 0)
if args[:2] == ['auth', 'login']:
    print('First copy your one-time code: WXYZ-9876')
    print('Open https://github.com/login/device in your browser')
    sys.exit(0)
if args[:2] == ['api', '-i']:
    print('HTTP/2.0 200 OK\r\nX-OAuth-Scopes: repo, project, workflow\r\n\r\n{}')
    sys.exit(0)
if args[:2] == ['api', 'user/repos?affiliation=owner,collaborator,organization_member&per_page=100']:
    print(json.dumps([{'full_name': 'example-owner/one', 'archived': False, 'private': False, 'default_branch': 'main',
                       'permissions': {'push': True, 'admin': False}}]))
    sys.exit(0)
if args[:2] == ['project', 'list']:
    # Like gh: closed Projects are listed only with --closed, but totalCount counts them either way.
    rows = [{'number': 3, 'title': 'Board', 'url': 'https://example.invalid/p/3', 'closed': False},
            {'number': 4, 'title': 'Old', 'url': 'https://example.invalid/p/4', 'closed': True},
            {'number': 5, 'title': 'Board 5', 'url': 'https://example.invalid/p/5', 'closed': False},
            {'number': 6, 'title': 'Board 6', 'url': 'https://example.invalid/p/6', 'closed': False}]
    print(json.dumps({'projects': [p for p in rows if '--closed' in args or not p['closed']], 'totalCount': len(rows)}))
    sys.exit(0)
if args[:2] == ['release', 'list']:
    print(json.dumps([{'tagName': 'v1.2.0', 'name': 'v1.2.0', 'publishedAt': '2026-01-02T00:00:00Z',
                       'isDraft': False, 'isPrerelease': False}]))
    sys.exit(0)
# #127 slice 3: the live release read. FAKE_GH_LATEST=fail is a GitHub outage (gh exits 1, as a real failure does).
if args[-1:] == ['repos/bigtcze/autocontroller/releases/latest']:
    if os.environ.get('FAKE_GH_LATEST') == 'fail':
        sys.stderr.write('fake gh (web tests): outage\n')
        sys.exit(1)
    print(json.dumps({'tag_name': 'v1.2.0', 'published_at': '2026-01-02T00:00:00Z', 'draft': False,
                      'prerelease': False, 'html_url': 'https://example.invalid/r/v1.2.0',
                      'body': 'Fixes.\n\nSee the changelog.'}))
    sys.exit(0)
# #278: the backlog reads GraphQL. FAKE_GH_BACKLOG=fail is a GitHub failure whose stderr carries a secret and a path.
if args[:2] == ['api', 'graphql'] and os.environ.get('FAKE_GH_BACKLOG') == 'fail':
    sys.stderr.write('fake gh (web tests): Authorization: Bearer sentinel-GH-BEARER-278 at /sentinel/private/path-278\n')
    sys.exit(1)
sys.stderr.write('fake gh (web tests): unsupported ' + ' '.join(args) + '\n')
sys.exit(4)
'''


def write_fake_gh(install_root: Path) -> None:
    """A `gh` shim first on PATH for the web server. It answers the GitHub read routes only and never reaches GitHub."""
    shim = install_root / 'fake-bin' / 'gh'
    shim.parent.mkdir(mode=0o700, exist_ok=True)
    shim.write_text(FAKE_GH, encoding='utf-8')
    shim.chmod(0o700)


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

    def __init__(self, install_root: Path, port: int, *, extra: dict | None = None, trusted=None, bind='127.0.0.1',
                 env_extra: dict | None = None):
        self.install_root = install_root
        self.port = port
        self.process = None
        self.extra = extra or {}
        self.trusted = trusted or []
        self.bind = bind
        self.env_extra = env_extra or {}

    def __enter__(self):
        config = {'web': {'bind': self.bind, 'port': self.port, 'trusted_proxies': self.trusted}, **self.extra}
        (self.install_root / 'config.json').write_text(json.dumps(config), encoding='utf-8')
        # Every unit query goes to the fake systemctl (first on PATH) and its state file, never the real user manager.
        env = {'PATH': f'{self.install_root / "fake-bin"}{os.pathsep}{os.environ.get("PATH", "")}',
               'HOME': str(self.install_root), 'PYTHONUNBUFFERED': '1',
               'FAKE_SYSTEMCTL_STATE': str(self.install_root / 'systemctl-state.json'),
               'FAKE_SYSTEMD_RUN_LOG': str(self.install_root / 'systemd-run.log'),
               'FAKE_SYSTEMCTL_IMPL': str(ROOT / 'tests' / 'fake_systemctl.py'),
               'FAKE_APPLY_UNIT_STATE': str(self.install_root / 'apply-unit.json'),
               'FAKE_UPDATE_UNIT_STATE': str(self.install_root / 'update-unit.json'),
               **self.env_extra}
        write_fake_systemctl(self.install_root)
        write_fake_systemd_run(self.install_root)
        write_fake_gh(self.install_root)
        write_fake_journalctl(self.install_root)
        env.setdefault('FAKE_JOURNAL_LOG', str(self.install_root / 'journalctl-argv.log'))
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


class WebTestBase(unittest.TestCase):
    """Shared by the HTTP test classes: the venv must exist (the tests fail, never skip) and one admin setup helper."""

    @classmethod
    def setUpClass(cls):
        venv = mgmt.web_venv_dir(ROOT)
        if not mgmt.python_of(venv).is_file():
            raise AssertionError(f'web venv missing; run: python3 {ROOT / "management.py"} web-env install')

    def fixture_install(self, *, trusted=None, bind='127.0.0.1', env_extra=None):
        root = Path(tempfile.mkdtemp(prefix='ac-web-b-'))
        self.addCleanup(shutil.rmtree, root, True)
        (root / 'state').mkdir(mode=0o700)
        project = {'name': 'example-project', 'repo': 'example-owner/example-project',
                   'directory': '/home/example/repositories/example-project', 'project_owner': 'example-owner',
                   'project_number': 1, 'enabled': True}
        extra = {'projects': [project], 'poll_seconds': 300, 'opencode': {'provider_api_key': 'fixture-secret'}}
        server = WebServer(root, free_port(), extra=extra, trusted=trusted or [], bind=bind, env_extra=env_extra)
        server.__enter__()
        self.addCleanup(server.close)
        return root, server

    def admin(self, root, server):
        """Completes first-run setup through the real token file; returns (session headers, CSRF token)."""
        token = (root / 'state' / 'web' / 'setup-token').read_text(encoding='utf-8').strip()
        status, headers, raw = server.request('POST', '/api/v1/setup', {'token': token, 'password': PASSWORD})
        self.assertEqual(status, 200, raw)
        return {'Cookie': f'{mgmt.SESSION_COOKIE}={cookie_of(headers)}'}, json.loads(raw)['csrf_token']


class WebServiceTests(WebTestBase):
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

    def test_health_is_minimal_and_setup_is_required_on_a_fresh_install(self):
        status, _, raw = self.server.request('GET', '/api/v1/health')
        self.assertEqual((status, json.loads(raw)), (200, {'status': 'ok'}))
        status, _, raw = self.server.request('GET', '/api/v1/setup')
        self.assertEqual(json.loads(raw), {'required': True})

    def test_wrong_setup_token_is_refused_and_right_token_creates_the_admin(self):
        status, _, _ = self.server.request('POST', '/api/v1/setup',
                                           {'token': 'wrong-token-value-0000', 'password': PASSWORD})
        self.assertEqual(status, 403)
        self.assertFalse((self.root / 'state' / 'web' / 'auth.json').exists())
        # NB10: a token shorter than 16 characters is rejected by validation before any token comparison.
        status, _, _ = self.server.request('POST', '/api/v1/setup', {'token': 'wrong', 'password': PASSWORD})
        self.assertEqual(status, 422)
        self.assertFalse((self.root / 'state' / 'web' / 'auth.json').exists())
        self.setup_admin()
        status, _, raw = self.server.request('POST', '/api/v1/setup',
                                             {'token': 'again-setup-token-0', 'password': PASSWORD})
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
        csp = headers.get('content-security-policy', '')
        self.assertIn("default-src 'self'", csp)
        self.assertIn("style-src 'self' 'unsafe-inline'", csp)
        self.assertNotIn("script-src", csp, 'scripts fall back to default-src self; no inline or eval allowed')
        self.assertNotIn('unsafe-eval', csp)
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


OPENAPI_COMMITTED = ROOT / 'web' / 'openapi.json'


class OpenApiContractTests(unittest.TestCase):
    """The committed web/openapi.json is the frontend's contract: it must equal a fresh export (drift), be
    deterministic, and carry no temp path or secret. The export needs the venv (FastAPI) and fails without it."""

    def test_committed_schema_matches_a_fresh_export_and_leaks_nothing(self):
        venv_python = mgmt.python_of(mgmt.web_venv_dir(ROOT))
        self.assertTrue(venv_python.is_file(), f'web venv missing; run: python3 {ROOT / "management.py"} web-env install')
        scratch = Path(tempfile.mkdtemp(prefix='ac-openapi-test-'))
        self.addCleanup(shutil.rmtree, scratch, True)
        runs = []
        for name in ('first.json', 'second.json'):
            out = scratch / name
            proc = subprocess.run([str(venv_python), str(ROOT / 'web_app.py'), '--export-openapi', str(out)],
                                  capture_output=True, text=True, timeout=120, check=False, cwd=str(ROOT))
            self.assertEqual(proc.returncode, 0, proc.stderr[-600:])
            runs.append(out.read_text(encoding='utf-8'))
        self.assertEqual(runs[0], runs[1], 'the export must be deterministic')
        self.assertEqual(runs[0], OPENAPI_COMMITTED.read_text(encoding='utf-8'),
                         'web/openapi.json is stale: run `mise run api` and commit the result')
        document = json.loads(runs[0])
        self.assertEqual(document['openapi'].split('.')[0], '3')
        self.assertIn('/api/v1/status', document['paths'])
        for forbidden in (str(scratch), 'ac-openapi-', 'setup-token', 'fixture-secret', str(Path.home())):
            self.assertNotIn(forbidden, runs[0], f'the schema must not contain {forbidden!r}')


class MemoryRouteTests(WebTestBase):
    """The memory browser's HTTP contract only: session, CSRF, scope validation and 503 without a store. Behaviour
    (pagination, isolation, edit, delete) is proven against the real Engram in test_real_runtime_e2e."""

    def test_mutations_need_the_csrf_header(self):
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        body = {'revision': 0, 'title': 'T', 'trigger': 'T', 'lesson': 'L'}
        status, _, raw = server.request('PATCH', '/api/v1/memory/shared/1', body, headers=headers)
        self.assertEqual(status, 403, raw)
        self.assertEqual(json.loads(raw)['error'], 'csrf_failed')
        status, _, raw = server.request('DELETE', '/api/v1/memory/shared/1', {'revision': 0}, headers=headers)
        self.assertEqual(status, 403, raw)
        self.assertEqual(json.loads(raw)['error'], 'csrf_failed')

    def test_unknown_or_malformed_scope_is_404_and_missing_store_is_503(self):
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        for path in ('/api/v1/memory/autocontroller-health/1', '/api/v1/memory/..%2Fetc/1',
                     '/api/v1/memory/autocontroller-repo-XYZ/1'):
            with self.subTest(path=path):
                status, _, raw = server.request('GET', path, headers=headers)
                self.assertEqual(status, 404, raw)
        status, _, raw = server.request('GET', '/api/v1/memory?scope=autocontroller-health', headers=headers)
        self.assertEqual(status, 404, raw)
        for path in ('/api/v1/memory?page=1000001', '/api/v1/memory/shared/9223372036854775808'):
            with self.subTest(path=path):
                status, _, raw = server.request('GET', path, headers=headers)
                self.assertEqual(status, 422, raw)
        status, _, raw = server.request('GET', '/api/v1/memory', headers=headers)
        self.assertEqual(status, 503, raw)
        self.assertEqual(json.loads(raw)['error'], 'memory_unavailable')


# Drives the real app through its ASGI interface inside the web venv (FastAPI lives there; httpx, which TestClient needs,
# is not in the pinned venv). The route's handler is replaced by one that raises, so the 500 path runs for real.
_UNHANDLED_DRIVER = r'''
import asyncio, io, json, sys
from pathlib import Path
from unittest import mock
sys.path.insert(0, sys.argv[1])
import management as mgmt
import web_app

INSTALL, PASSWORD, SECRET, PATH_TEXT = Path(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5]


async def call(app, method, path, headers=None, body=None):
    data = json.dumps(body).encode('utf-8') if body is not None else b''
    head = [(k.lower().encode('latin-1'), v.encode('latin-1')) for k, v in (headers or {}).items()]
    if body is not None:
        head.append((b'content-type', b'application/json'))
    scope = {'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1', 'method': method, 'scheme': 'http',
             'path': path, 'raw_path': path.encode('ascii'), 'query_string': b'', 'root_path': '', 'headers': head,
             'client': ('127.0.0.1', 40000), 'server': ('127.0.0.1', 8790)}
    pending = [{'type': 'http.request', 'body': data, 'more_body': False}]
    out = []

    async def receive():
        return pending.pop(0) if pending else {'type': 'http.disconnect'}

    async def send(message):
        out.append(message)

    await app(scope, receive, send)
    start = next(m for m in out if m['type'] == 'http.response.start')
    resp_headers = [(k.decode('latin-1').lower(), v.decode('latin-1')) for k, v in start['headers']]
    payload = b''.join(m.get('body', b'') for m in out if m['type'] == 'http.response.body')
    return start['status'], resp_headers, payload


async def main():
    app = web_app.create_app(INSTALL, mgmt.web_defaults())
    token = (INSTALL / 'state' / 'web' / 'setup-token').read_text(encoding='utf-8').strip()
    status, headers, _ = await call(app, 'POST', '/api/v1/setup', body={'token': token, 'password': PASSWORD})
    assert status == 200, status
    cookie = next(v.split(';', 1)[0] for k, v in headers
                  if k == 'set-cookie' and v.startswith(mgmt.SESSION_COOKIE + '='))

    def boom(*_args, **_kwargs):
        raise RuntimeError(f'{PATH_TEXT} api_key={SECRET} ' + 'x' * 900)  # longer than the diagnostic line

    captured = io.StringIO()
    real_stderr = sys.stderr
    sys.stderr = captured
    try:
        with mock.patch.object(mgmt, 'status', boom):
            status, _, body = await call(app, 'GET', '/api/v1/status', {'cookie': cookie})
    finally:
        sys.stderr = real_stderr
    print(json.dumps({'status': status, 'body': body.decode('utf-8', 'replace'), 'stderr': captured.getvalue()}))


asyncio.run(main())
'''

# #278: one request through the real ASGI app with one internal call replaced by a raising stub. argv: repo root,
# install root, password, `module.attr` target (or `module` and `attr` as "a.b"), exception class name, exception args.
_PROBE_DRIVER = r'''
import asyncio, io, json, sys
from pathlib import Path
from unittest import mock
sys.path.insert(0, sys.argv[1])
import management as mgmt
import web_app
import lifecycle, managed_runtime  # noqa: F401  (the patch target's module is imported before the stub)

# argv: [1] repo root, [2] install root, [3] password, [4] "module.attr", [5] exception class, [6] message, [7] path value,
# [8] request path. The message and path are the sentinel text the stub carries.
INSTALL, PASSWORD, TARGET, ERROR_NAME = Path(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5]
MESSAGE, PATH_VALUE, REQUEST_PATH = sys.argv[6], sys.argv[7], sys.argv[8]
MODULE_NAME, FUNC_NAME = TARGET.split('.', 1)
TARGET_MODULE = {'lifecycle': lifecycle, 'management': mgmt}[MODULE_NAME]


async def call(app, method, path, headers=None, body=None):
    data = json.dumps(body).encode('utf-8') if body is not None else b''
    head = [(k.lower().encode('latin-1'), v.encode('latin-1')) for k, v in (headers or {}).items()]
    if body is not None:
        head.append((b'content-type', b'application/json'))
    scope = {'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1', 'method': method, 'scheme': 'http',
             'path': path, 'raw_path': path.encode('ascii'), 'query_string': b'', 'root_path': '', 'headers': head,
             'client': ('127.0.0.1', 40000), 'server': ('127.0.0.1', 8790)}
    pending = [{'type': 'http.request', 'body': data, 'more_body': False}]
    out = []

    async def receive():
        return pending.pop(0) if pending else await asyncio.Event().wait()  # the client stays connected

    async def send(message):
        out.append(message)

    await app(scope, receive, send)
    start = next(m for m in out if m['type'] == 'http.response.start')
    resp_headers = [(k.decode('latin-1').lower(), v.decode('latin-1')) for k, v in start['headers']]
    payload = b''.join(m.get('body', b'') for m in out if m['type'] == 'http.response.body')
    return start['status'], resp_headers, payload


async def main():
    app = web_app.create_app(INSTALL, mgmt.web_defaults())
    token = (INSTALL / 'state' / 'web' / 'setup-token').read_text(encoding='utf-8').strip()
    status, headers, _ = await call(app, 'POST', '/api/v1/setup', body={'token': token, 'password': PASSWORD})
    assert status == 200, status
    cookie = next(v.split(';', 1)[0] for k, v in headers
                  if k == 'set-cookie' and v.startswith(mgmt.SESSION_COOKIE + '='))
    import builtins
    if ERROR_NAME == 'LifecycleError':  # a lifecycle refusal that wraps a foreign error and repeats its text
        cause = OSError(13, MESSAGE, PATH_VALUE)
        error = lifecycle.LifecycleError(f'cannot read the record: {cause}')
        error.__cause__ = cause
    else:
        error = getattr(builtins, ERROR_NAME)(13, MESSAGE, PATH_VALUE)

    def boom(*_args, **_kwargs):
        raise error

    def boom_stream(*_args, **_kwargs):  # fails after the first event, when the 200 has been sent
        yield {'type': 'first', 'sessionID': 'ses_first'}
        raise error

    if FUNC_NAME == 'session_events':
        boom = boom_stream
    captured = io.StringIO()
    real_stderr = sys.stderr
    sys.stderr = captured
    try:
        # The engram route reads the controller unit first: stub it so the probe never reaches the real systemctl.
        with mock.patch.object(TARGET_MODULE, FUNC_NAME, boom), mock.patch.object(mgmt, 'unit_state', return_value=None):
            status, _, body = await call(app, 'GET', REQUEST_PATH, {'cookie': cookie})
    finally:
        sys.stderr = real_stderr
    print(json.dumps({'status': status, 'body': body.decode('utf-8', 'replace'), 'stderr': captured.getvalue()}))


asyncio.run(main())
'''


class PublicErrorBoundaryTests(WebTestBase):
    """Issue #278: no raw internal or foreign exception text reaches a response; the status and code are unchanged.
    The sentinel secret and path are planted in the internal text. Each failure logs one redacted line on stderr."""

    SENTINEL = 'sentinel-SECRET-VALUE-278'
    PATH = '/sentinel/private/path-278'

    def assert_no_sentinels(self, raw: bytes):
        self.assertNotIn(self.SENTINEL.encode(), raw)
        self.assertNotIn(self.PATH.encode(), raw)

    def test_expected_refusals_keep_their_status_code_and_authored_text(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        status, _, raw = server.request('GET', '/api/v1/projects/no-such-project/backlog', headers=headers)
        self.assertEqual(status, 404, raw)
        body = json.loads(raw)
        self.assertEqual(body['error'], 'not_found')
        self.assertEqual(body['detail'], 'no-such-project is not a configured project; use its name or OWNER/REPO')
        self.assertNotIn('Traceback', raw.decode('utf-8'))
        status, _, raw = server.request('GET', '/api/v1/memory?page=1000001', headers=headers)
        self.assertEqual((status, json.loads(raw)['error']), (422, 'invalid_request'), raw)

    def test_an_unreadable_auth_store_is_a_503_with_fixed_text_and_a_redacted_log_line(self):
        root, server = self.fixture_install()
        self.admin(root, server)
        # Unreadable store: a directory where auth.json should be. The read fails with an OSError whose text names the
        # path; the service must refuse login with its auth_unavailable boundary and never show that text.
        auth = root / 'state' / 'web' / 'auth.json'
        auth.unlink()
        auth.mkdir()
        status, _, raw = server.request('POST', '/api/v1/login', {'password': PASSWORD})
        self.assertEqual(status, 503, raw)
        self.assertEqual(json.loads(raw)['error'], 'auth_unavailable')
        # The leaking text on base was the store's path and the OS error; neither may reach the body.
        self.assertNotIn(str(auth).encode('utf-8'), raw)
        self.assertNotIn(b'Is a directory', raw)
        self.assertNotIn(b'Errno', raw)
        self.assertIn('web error auth_unavailable', self.stop_and_read_stderr(server))

    def test_an_unhandled_exception_is_a_500_with_a_fixed_body_and_stderr_diagnostic(self):
        root = Path(tempfile.mkdtemp(prefix='ac-web-500-'))
        self.addCleanup(shutil.rmtree, root, True)
        (root / 'state').mkdir(mode=0o700)
        (root / 'config.json').write_text(json.dumps({'projects': []}), encoding='utf-8')
        proc = subprocess.run([str(mgmt.python_of(mgmt.web_venv_dir(ROOT))), '-I', '-c', _UNHANDLED_DRIVER,
                               str(ROOT), str(root), PASSWORD, self.SENTINEL, self.PATH],
                              capture_output=True, text=True, timeout=60, check=False,
                              env={'HOME': str(root), 'PATH': os.environ.get('PATH', '')})
        self.assertEqual(proc.returncode, 0, proc.stderr[-600:])
        result = json.loads(proc.stdout)
        self.assertEqual(result['status'], 500, result['body'])
        self.assertEqual(json.loads(result['body'])['error'], 'internal_error')
        self.assert_no_sentinels(result['body'].encode('utf-8'))
        # The operator's journal gets one line with the class names and the scrubbed text: the credential-shaped
        # value is masked. The internal path is kept there on purpose (operators need it); it never reaches the body.
        self.assertIn('web error internal_error', result['stderr'])
        self.assertIn('RuntimeError', result['stderr'])
        self.assertRegex(result['stderr'], r':\d+ boom\b', 'a long message never pushes the frames out')
        self.assertNotIn(self.SENTINEL, result['stderr'])

    def test_api_key_and_bearer_shapes_in_a_log_tail_are_masked_over_http(self):
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        logs = root / 'state' / 'projects' / 'example-project' / 'logs'
        logs.mkdir(parents=True)
        (logs / 'cycle.log').write_text('start\napi_key=sentinel-KEYVAL-278\nAuthorization: Bearer sentinel-BEARER-278\n'
                                        'end\n', encoding='utf-8')
        status, _, raw = server.request('GET', '/api/v1/projects/example-project/logs/cycle.log', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertNotIn(b'sentinel-KEYVAL-278', raw)
        self.assertNotIn(b'sentinel-BEARER-278', raw)
        self.assertIn(b'start', raw)
        self.assertIn(b'end', raw)

    def test_a_log_tail_without_a_session_is_refused_and_leaks_nothing(self):
        root, server = self.fixture_install()
        self.admin(root, server)
        logs = root / 'state' / 'projects' / 'example-project' / 'logs'
        logs.mkdir(parents=True)
        (logs / 'cycle.log').write_text('fixture-secret\n', encoding='utf-8')
        status, _, raw = server.request('GET', '/api/v1/projects/example-project/logs/cycle.log')
        self.assertEqual(status, 401, raw)
        self.assertNotIn(b'fixture-secret', raw)

    def test_a_runtime_secret_in_a_log_tail_is_masked_over_http_with_a_planted_runtime_record(self):
        # The runtime secret is the live runtime's password from its record. Plant that record in the fixture
        # install, then read the log over HTTP: the password must not show, the surrounding lines must.
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        logs = root / 'state' / 'projects' / 'example-project' / 'logs'
        logs.mkdir(parents=True)
        (logs / 'cycle.log').write_text('start\nthe runtime password is sentinel-RUNTIME-PW-278\nend\n', encoding='utf-8')
        self.plant_runtime_record(root, 'sentinel-RUNTIME-PW-278')
        status, _, raw = server.request('GET', '/api/v1/projects/example-project/logs/cycle.log', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertNotIn(b'sentinel-RUNTIME-PW-278', raw)
        self.assertIn(b'start', raw)
        self.assertIn(b'end', raw)

    def plant_runtime_record(self, root, value):
        """A live runtime record for this test process: runtime_base(root)/server.json (url, pid, start ticks) and the
        runtime_base(root)/secret file. management._runtime_secrets reads both through managed_runtime.live_endpoint,
        so the planted password is the runtime secret the log tail must mask."""
        import managed_runtime
        base = managed_runtime.runtime_base(root)
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        (base / 'server.json').write_text(json.dumps({'url': 'http://127.0.0.1:9', 'pid': os.getpid(),
                                                      'started': managed_runtime._start_ticks(os.getpid())}),
                                          encoding='utf-8')
        (base / 'secret').write_text(value, encoding='utf-8')
        (base / 'secret').chmod(0o600)

    def test_a_gh_backlog_failure_shows_a_fixed_503_and_logs_the_secret_scrubbed(self):
        # gh stderr carries a bearer credential and a path. The body is the fixed text; the journal line keeps
        # the class names and has the credential masked.
        root, server = self.fixture_install(env_extra={'FAKE_GH_BACKLOG': 'fail'})
        headers, _ = self.admin(root, server)
        status, _, raw = server.request('GET', '/api/v1/projects/example-project/backlog', headers=headers)
        self.assertEqual(status, 503, raw)
        self.assertEqual(json.loads(raw)['error'], 'github_unavailable')
        self.assert_no_sentinels(raw)
        self.assertNotIn(b'sentinel-GH-BEARER-278', raw)
        stderr = self.stop_and_read_stderr(server)
        self.assertIn('web error github_unavailable', stderr)
        self.assertNotIn('sentinel-GH-BEARER-278', stderr)

    def test_a_corrupt_auth_json_is_a_503_that_names_only_auth_json(self):
        # The corrupt store's detail names auth.json and no path.
        root, server = self.fixture_install()
        self.admin(root, server)
        auth = root / 'state' / 'web' / 'auth.json'
        auth.write_text('{not json ' + self.SENTINEL, encoding='utf-8')
        status, _, raw = server.request('POST', '/api/v1/login', {'password': PASSWORD})
        self.assertEqual(status, 503, raw)
        self.assertEqual(json.loads(raw)['error'], 'auth_unavailable')
        self.assertNotIn(str(auth).encode('utf-8'), raw)
        self.assertIn(b'auth.json', raw)
        self.assertNotIn(self.SENTINEL.encode(), raw)

    def test_an_oserror_on_the_engram_route_never_reaches_the_body(self):
        # An OSError from the Engram diagnostics read carries a path. The route maps it through the lifecycle
        # refusal, so the body must carry neither the path nor the OS text. Driven in the web venv (see run_asgi_probe).
        result = self.run_asgi_probe(mock_target=('lifecycle', 'engram_diagnostics'),
                                     error=OSError(13, 'Permission denied', self.PATH), path='/api/v1/engram')
        # The lifecycle refusal maps to 409 refused (management.engram -> _refusal); the body is its public text.
        self.assertEqual(result['status'], 409, result['body'])
        self.assertEqual(json.loads(result['body'])['error'], 'refused', result['body'])
        self.assert_no_sentinels(result['body'].encode('utf-8'))
        self.assertNotIn('Permission denied', result['body'])

    def test_a_lifecycle_refusal_that_wraps_a_foreign_error_shows_fixed_text_and_logs_it_scrubbed(self):
        result = self.run_asgi_probe(mock_target=('lifecycle', 'engram_diagnostics'), raise_as='LifecycleError',
                                     error=OSError(13, f'denied api_key={self.SENTINEL}', self.PATH), path='/api/v1/engram')
        self.assertEqual(result['status'], 409, result['body'])
        self.assertEqual(json.loads(result['body'])['error'], 'refused', result['body'])
        self.assert_no_sentinels(result['body'].encode('utf-8'))
        self.assertIn('web error refused', result['stderr'])
        self.assertIn('PermissionError', result['stderr'])
        self.assertNotIn(self.SENTINEL, result['stderr'])

    def test_a_settings_refusal_keeps_its_authored_integer_message(self):
        # "poll_seconds must be an integer" is authored text and must reach the browser unchanged, with the
        # 422 invalid_settings code. The request is a real PATCH of one field with a non-integer value.
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        status, _, raw = server.request('GET', '/api/v1/settings', headers=headers)
        self.assertEqual(status, 200, raw)
        revision = json.loads(raw)['revision']
        status, _, raw = server.request('PATCH', '/api/v1/settings',
                                        {'revision': revision, 'changes': {'poll_seconds': 'not-a-number'}},
                                        headers={**headers, 'X-CSRF-Token': csrf})
        self.assertEqual(status, 422, raw)
        doc = json.loads(raw)
        self.assertEqual(doc['error'], 'invalid_settings', raw)
        self.assertIn('poll_seconds must be an integer', doc['detail'], raw)

    def test_memory_validation_text_is_shown_not_only_the_code(self):
        # The authored memory validation text reaches the browser (not only the 422 code).
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        # `q` has no FastAPI bound, so a control character reaches memory.browse, which refuses it with its authored
        # InvalidRequest text. (page and page_size are bounded by FastAPI first, so they would not show the memory text.)
        status, _, raw = server.request('GET', '/api/v1/memory?q=bad%01text', headers=headers)
        self.assertEqual(status, 422, raw)
        doc = json.loads(raw)
        self.assertEqual(doc['error'], 'invalid_request')
        self.assertIn('search must be text of at most', doc['detail'], raw)

    def test_a_corrupt_catalog_row_refuses_a_role_write_with_fixed_text_and_is_logged(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        import storage
        path = root / 'state' / storage.DB_NAME
        storage.create_database(path, origin='fresh', now=1.0)
        with contextlib.closing(sqlite3.connect(path)) as db, db:
            db.execute("INSERT INTO model_catalog(provider, model, data, refreshed_at) VALUES ('groq', 'llama', '{bad', 1)")
        status, _, raw = server.request('PUT', '/api/v1/roles/oracle', {'model': 'groq/llama'},
                                        headers={**headers, 'X-CSRF-Token': csrf})
        self.assertEqual(status, 409, raw)
        self.assertEqual(json.loads(raw), {'error': 'refused', 'detail':
                                           'the model catalog entry is unreadable; refresh the model catalog'})
        stderr = self.stop_and_read_stderr(server)
        self.assertIn('web error refused', stderr)
        self.assertIn('JSONDecodeError', stderr)

    def test_a_missing_runtime_secret_never_shows_the_install_path(self):
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        self.plant_runtime_record(root, 'unused-value')
        (root / 'state' / 'runtime' / 'secret').unlink()
        for path, expected in (('/api/v1/runtime', 503), ('/api/v1/providers', 503), ('/api/v1/mcp', 200)):
            with self.subTest(path=path):
                status, _, raw = server.request('GET', path, headers=headers)
                self.assertEqual(status, expected, raw)
                self.assertIn(b'runtime secret is missing', raw)
                self.assertNotIn(str(root).encode(), raw)

    def test_a_corrupt_runtime_record_is_logged_by_the_runtime_route(self):
        # runtime_probe wraps the refusal of runtime_call: the real cause is two levels down and must still be logged.
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        self.plant_runtime_record(root, 'unused-value')
        (root / 'state' / 'runtime' / 'server.json').write_text('{bad', encoding='utf-8')
        status, _, raw = server.request('GET', '/api/v1/runtime', headers=headers)
        self.assertEqual(status, 503, raw)
        self.assertEqual(json.loads(raw)['detail'], 'the OpenCode runtime record (server.json) could not be read')
        stderr = self.stop_and_read_stderr(server)
        self.assertIn('web error runtime_unavailable', stderr)
        self.assertIn('JSONDecodeError', stderr)

    def test_a_stream_that_fails_after_it_started_ends_and_logs_one_scrubbed_line(self):
        result = self.run_asgi_probe(mock_target=('management', 'session_events'), path='/api/v1/sessions/events',
                                     error=OSError(13, f'denied api_key={self.SENTINEL}', self.PATH))
        self.assertEqual(result['status'], 200, result['body'])
        self.assertIn('ses_first', result['body'])
        self.assert_no_sentinels(result['body'].encode('utf-8'))
        self.assertIn('web error internal_error', result['stderr'])
        self.assertNotIn(self.SENTINEL, result['stderr'])

    def stop_and_read_stderr(self, server) -> str:
        """Stops the server and returns its stderr (the journal stand-in), read before WebServer.close() closes it."""
        proc = server.process
        proc.terminate()
        proc.wait(timeout=10)
        stderr = proc.stderr.read()
        server.close()
        return stderr

    def run_asgi_probe(self, *, mock_target, error, path, raise_as=None):
        """One ASGI request in the web venv, with `mock_target` (module, attr) raising `error`. Returns status, body,
        stderr. `raise_as='LifecycleError'` wraps `error` in a lifecycle refusal that repeats its text. The driver's argv is: repo, install root, password, "module.attr", exception class, message, path
        text, path value, request path."""
        root = Path(tempfile.mkdtemp(prefix='ac-web-probe-'))
        self.addCleanup(shutil.rmtree, root, True)
        (root / 'state').mkdir(mode=0o700)
        (root / 'config.json').write_text(json.dumps({'projects': []}), encoding='utf-8')
        module, attr = mock_target
        proc = subprocess.run([str(mgmt.python_of(mgmt.web_venv_dir(ROOT))), '-I', '-c', _PROBE_DRIVER,
                               str(ROOT), str(root), PASSWORD, f'{module}.{attr}', raise_as or type(error).__name__,
                               str(error.strerror), str(error.filename), path],
                              capture_output=True, text=True, timeout=60, check=False,
                              env={'HOME': str(root), 'PATH': os.environ.get('PATH', '')})
        self.assertEqual(proc.returncode, 0, proc.stderr[-600:])
        return json.loads(proc.stdout)


def _concrete(path: str) -> str:
    """Fill route parameters with safe sample values so the request reaches the auth check."""
    return (path.replace('{name}', 'example-project').replace('{file_name}', 'cycle.log').replace('{role}', 'oracle')
            .replace('{provider_id}', 'example-provider').replace('{attempt}', 'attempt-1')
            .replace('{credential}', 'cred-1').replace('{scope}', 'shared').replace('{ident}', '1'))


class SlicePlusWebTests(WebTestBase):
    """Slice B over real HTTP: fixture install, controller-stopped reads, proxy/SSE, independence, auth iteration."""

    def with_database(self, root):
        """A current-schema controller.db (the same creator the controller's activation uses). Roles need it."""
        import storage
        storage.create_database(root / 'state' / storage.DB_NAME, origin='fresh', now=1.0)
        return root / 'state' / storage.DB_NAME

    def test_advanced_provider_json_redacts_restores_and_refuses_a_stale_revision(self):
        """Advanced JSON with no runtime: the key is redacted on read, a placeholder restores it, an unrelated top-level
        key survives, and an old revision is a conflict. The managed file is read through the same path rule."""
        import managed_runtime
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        write = {**headers, 'X-CSRF-Token': csrf}
        config = managed_runtime.runtime_base(root) / 'config' / 'opencode.json'
        config.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        stored = {'$schema': 'https://opencode.ai/config.json', 'theme': 'keep-me',
                  'providers': {'local': {'name': 'Local', 'package': mgmt.COMPAT_PACKAGES['openai'],
                                          'settings': {'baseURL': 'http://127.0.0.1:1/v1', 'apiKey': 'sk-stored-123'},
                                          'models': {'m1': {'modelID': 'm1', 'name': 'm1'}}}}}
        config.write_text(json.dumps(stored), encoding='utf-8')

        status, _, raw = server.request('GET', '/api/v1/provider-config', headers=headers)
        self.assertEqual(status, 200, raw)
        view = json.loads(raw)
        self.assertNotIn(b'sk-stored-123', raw)
        self.assertEqual(view['providers']['local']['settings']['apiKey'], mgmt.REDACTED)
        revision = view['revision']

        # Offline, advanced JSON cannot check stored credentials, so a valid write is 503 and the file is unchanged.
        renamed = json.loads(json.dumps(view['providers']))
        renamed['local']['name'] = 'Renamed'
        before = config.read_bytes()
        status, _, raw = server.request('PUT', '/api/v1/provider-config',
                                        {'revision': revision, 'providers': renamed}, headers=write)
        self.assertEqual(status, 503, raw)
        self.assertEqual(json.loads(raw)['error'], 'runtime_unavailable')
        self.assertEqual(config.read_bytes(), before, 'a refused offline write must leave the file unchanged')

        # A stale revision is a conflict, checked before the runtime precondition.
        stale = server.request('PUT', '/api/v1/provider-config',
                               {'revision': 'stale', 'providers': renamed}, headers=write)
        self.assertEqual(stale[0], 409, stale[2])
        self.assertEqual(json.loads(stale[2])['error'], 'conflict')
        self.assertEqual(config.read_bytes(), before)

    def test_provider_key_during_a_pending_transition_is_409_busy_over_http(self):
        # #127 R4 (G3): the credential write is refused on the real route (SettingsBusy -> 409 busy), and nothing reaches
        # the runtime store.
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        (root / 'rollback' / 'incoming').mkdir(parents=True)
        status, _, raw = server.request('POST', '/api/v1/providers/groq/key', {'key': 'sk-pending-key'},
                                        headers={**headers, 'X-CSRF-Token': csrf})
        self.assertEqual(status, 409, raw)
        self.assertEqual(json.loads(raw)['error'], 'busy')
        self.assertNotIn(b'sk-pending-key', raw)

    def test_a_rejected_provider_key_is_never_echoed_back(self):
        """FastAPI's default 422 echoes the rejected input: a too-long submitted key must not come back in the body."""
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        marker = 'SECRETMARK' + 'x' * 9000
        status, _, raw = server.request('POST', '/api/v1/providers/groq/key', {'key': marker},
                                        headers={**headers, 'X-CSRF-Token': csrf})
        self.assertEqual(status, 422, raw)
        self.assertNotIn(b'SECRETMARK', raw)
        self.assertEqual(json.loads(raw)['error'], 'invalid_request')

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

    def test_engram_route_redacts_a_recorded_failure_that_carries_a_credential(self):
        """Issue #125: the Engram route is a managed diagnostic surface. memory.Runtime.record stores the failure text
        unredacted; the route must return it scrubbed (the message stays, the token value does not)."""
        import memory
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        recorder = memory.Runtime(root / 'state')
        recorder.record('starting')
        recorder.record('failed', failure=RuntimeError('engram did not start: token=sekret-value'))
        status, _, raw = server.request('GET', '/api/v1/engram', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertIn('engram did not start', json.loads(raw)['current_failure']['message'])
        self.assertNotIn('sekret-value', raw.decode())

    def test_corrupt_on_disk_values_read_as_unknown_not_as_a_server_error(self):
        """A health phase and a VERSION tag of the wrong type are unreadable values: 200 with unknown/null, never 500."""
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        memory = root / 'state' / 'memory'
        memory.mkdir(mode=0o700, parents=True)
        (memory / 'health.json').write_text('{"schema": 1, "phase": 7}', encoding='utf-8')
        (root / 'VERSION').write_text('{"tag": 3}', encoding='utf-8')
        config_path = root / 'config.json'
        config = json.loads(config_path.read_text(encoding='utf-8'))
        config['projects'][0]['repo'] = 3
        config_path.write_text(json.dumps(config), encoding='utf-8')
        status, _, raw = server.request('GET', '/api/v1/engram', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertIsNone(json.loads(raw)['phase'])
        status, _, raw = server.request('GET', '/api/v1/status', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['version'], 'unknown')
        status, _, raw = server.request('GET', '/api/v1/projects', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertIsNone(json.loads(raw)['projects'][0]['repo'])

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

    def test_roles_put_and_delete_round_trip_over_http_and_an_invalid_model_writes_nothing(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        db = self.with_database(root)
        self.seed_catalog(db, 'example-provider', 'big-model', variants=['high'])
        mutate = {**headers, 'X-CSRF-Token': csrf}
        status, _, raw = server.request('PUT', '/api/v1/roles/oracle', {'model': 'example-provider/big-model',
                                                                       'variant': 'high'}, headers=mutate)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['roles']['oracle'], {'model': 'example-provider/big-model', 'variant': 'high'})
        status, _, raw = server.request('GET', '/api/v1/roles', headers=headers)
        self.assertEqual(json.loads(raw)['roles']['oracle']['model'], 'example-provider/big-model')
        status, _, raw = server.request('DELETE', '/api/v1/roles/oracle',
                                        headers={**mutate, 'Content-Type': 'application/json'})
        self.assertEqual(status, 200, raw)
        self.assertIsNone(json.loads(raw)['roles']['oracle'])

        before = db.read_bytes()
        status, _, raw = server.request('PUT', '/api/v1/roles/oracle', {'model': 'not a model'}, headers=mutate)
        self.assertEqual(status, 409, raw)
        status, _, raw = server.request('PUT', '/api/v1/roles/not-a-role', {'model': 'example-provider/big-model'},
                                        headers=mutate)
        self.assertEqual(status, 409, raw)
        self.assertEqual(db.read_bytes(), before, 'a refused role write must not modify controller.db')

    def test_omo_settings_put_validates_saves_and_resets_over_http_and_an_invalid_value_writes_nothing(self):
        # Issue #346: the operator settings go through omo_config's allow-list only. A refused value leaves the file as
        # it was, a write needs the CSRF token, and reset removes the file so an invalid one can be replaced.
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        mutate = {**headers, 'X-CSRF-Token': csrf}
        path = root / 'state' / 'runtime' / 'omo-settings.json'
        status, _, raw = server.request('GET', '/api/v1/omo-settings', headers=headers)
        self.assertEqual(status, 200, raw)
        view = json.loads(raw)
        self.assertEqual({k: view[k] for k in ('settings', 'present', 'problem')},
                         {'settings': {}, 'present': False, 'problem': None})
        revision = view['revision']
        status, _, raw = server.request('PUT', '/api/v1/omo-settings',
                                        {'revision': revision, 'settings': {'disabled_skills': ['x']}}, headers=headers)
        self.assertEqual(status, 403, 'a write without the CSRF token is refused')
        status, _, raw = server.request('PUT', '/api/v1/omo-settings',
                                        {'revision': revision, 'settings': {'agents': {'oracle': {'temperature': 0.5}}}},
                                        headers=mutate)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['settings'], {'agents': {'oracle': {'temperature': 0.5}}})
        self.assertTrue(path.is_file())
        before = path.read_bytes()
        # A second save that still echoes the first revision is a conflict (409), and writes nothing.
        status, _, raw = server.request('PUT', '/api/v1/omo-settings',
                                        {'revision': revision, 'settings': {'disabled_skills': ['late']}}, headers=mutate)
        self.assertEqual(status, 409, raw)
        self.assertEqual(json.loads(raw)['error'], 'conflict')
        self.assertEqual(path.read_bytes(), before, 'a stale save writes nothing')
        current = json.loads(server.request('GET', '/api/v1/omo-settings', headers=headers)[2])['revision']
        status, _, raw = server.request('PUT', '/api/v1/omo-settings',
                                        {'revision': current, 'settings': {'agents': {'orchestrator': {'model': 'x/y'}}}},
                                        headers=mutate)
        self.assertEqual(status, 422, raw)
        self.assertEqual(json.loads(raw)['error'], 'invalid_settings')
        self.assertIn('agents.orchestrator.model', json.loads(raw)['detail'])
        self.assertEqual(path.read_bytes(), before, 'a refused value writes nothing')
        status, _, raw = server.request('DELETE', '/api/v1/omo-settings', {'revision': current}, headers=mutate)
        self.assertEqual(status, 200, raw)
        self.assertFalse(path.exists())
        self.assertFalse(json.loads(raw)['present'])
        # The effective view is a read: session only, the five roles, the version pair, and no secret.
        status, _, raw = server.request('GET', '/api/v1/omo-effective', headers=headers)
        self.assertEqual(status, 200, raw)
        effective = json.loads(raw)
        self.assertEqual(set(effective['roles']), {'orchestrator', 'oracle', 'fixer', 'designer', 'explorer'})
        self.assertEqual(set(effective['versions']), {'opencode', 'oh-my-opencode-slim'})
        self.assertIsNone(effective['problem'])
        self.assertNotIn('api_key', raw.decode('utf-8').lower())
        status, _, _ = server.request('GET', '/api/v1/omo-effective')
        self.assertEqual(status, 401, 'the effective view needs a session')

    def seed_catalog(self, db, provider, model, variants=()):
        """A catalog row as a refresh would store it (the role check reads only this table)."""
        import storage
        store = storage.Store(db)
        try:
            with store.write() as tx:
                tx.replace_model_catalog({(provider, model): {
                    'provider': provider, 'id': model, 'model_id': model, 'name': model, 'family': None,
                    'limit': {'context': 1000, 'input': None, 'output': 100}, 'capabilities': {},
                    'variants': list(variants), 'cost': None, 'status': 'active'}})
        finally:
            store.close()

    def test_roles_put_refuses_a_variant_the_model_does_not_list_over_http(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        db = self.with_database(root)
        self.seed_catalog(db, 'example-provider', 'big-model', variants=['high'])
        mutate = {**headers, 'X-CSRF-Token': csrf}
        before = db.read_bytes()
        status, _, raw = server.request('PUT', '/api/v1/roles/oracle',
                                        {'model': 'example-provider/big-model', 'variant': 'turbo'}, headers=mutate)
        self.assertEqual(status, 422, raw)
        self.assertEqual(json.loads(raw)['error'], 'invalid_settings')
        self.assertIn('supported: high', json.loads(raw)['detail'])
        self.assertEqual(db.read_bytes(), before, 'a refused variant writes nothing')

    def test_mcp_routes_need_a_session_and_csrf_for_mutations_and_refuse_a_reserved_name(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        status, _, raw = server.request('GET', '/api/v1/mcp')
        self.assertEqual(status, 401, raw)
        # No managed config yet: the route lists the default servers (exa, context7 and gh_grep), as a fresh install does.
        status, _, raw = server.request('GET', '/api/v1/mcp', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual(sorted(s['name'] for s in json.loads(raw)['servers']), ['context7', 'exa', 'gh_grep'])
        status, _, raw = server.request('PUT', '/api/v1/mcp/exa', {'type': 'local', 'command': ['x']}, headers=headers)
        self.assertEqual(status, 403, 'an MCP write is a mutation: the session alone is not enough')
        status, _, raw = server.request('DELETE', '/api/v1/mcp/exa',
                                        headers={**headers, 'Content-Type': 'application/json'})
        self.assertEqual(status, 403, raw)
        status, _, raw = server.request('PUT', '/api/v1/mcp-config', {'revision': 'x', 'mcp': {}}, headers=headers)
        self.assertEqual(status, 403, raw)
        # With CSRF the reserved name is refused as invalid settings (422), before anything is written.
        status, _, raw = server.request('PUT', '/api/v1/mcp/task', {'type': 'local', 'command': ['x']},
                                        headers={**headers, 'X-CSRF-Token': csrf})
        self.assertEqual(status, 422, raw)
        self.assertEqual(json.loads(raw)['error'], 'invalid_settings')

    def test_model_catalog_routes_require_a_session_and_csrf_and_refresh_needs_a_runtime(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        self.with_database(root)
        status, _, raw = server.request('GET', '/api/v1/models')
        self.assertEqual(status, 401, raw)
        status, _, raw = server.request('GET', '/api/v1/models', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['models'], [])
        status, _, raw = server.request('POST', '/api/v1/models/refresh', {}, headers=headers)
        self.assertEqual(status, 403, 'refresh is a mutation: the session alone is not enough')
        status, _, raw = server.request('POST', '/api/v1/models/refresh', {},
                                        headers={**headers, 'X-CSRF-Token': csrf})
        self.assertEqual(status, 503, 'no live runtime: refresh reports runtime_unavailable, never a stale success')
        self.assertEqual(json.loads(raw)['error'], 'runtime_unavailable')

        status, _, raw = server.request('PUT', '/api/v1/providers/example-provider/models/m',
                                        {'name': 'M'}, headers=headers)
        self.assertEqual(status, 403, 'a custom model write needs CSRF too')
        # Model ids may contain a slash (_model_id allows it): the path converter routes it to the handler, not a 404.
        import managed_runtime
        import management as mgmt
        config = managed_runtime.runtime_base(root) / 'config' / 'opencode.json'
        config.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        config.write_text(json.dumps({'providers': {'example-provider': {
            'name': 'E', 'package': mgmt.COMPAT_PACKAGES['openai'], 'settings': {'baseURL': 'https://a.example/v1'}}}}),
            encoding='utf-8')
        mutate = {**headers, 'X-CSRF-Token': csrf}
        slash = {'name': 'Qwen', 'limit': {'context': 1000, 'output': 100},
                 'capabilities': {'tools': True, 'temperature': True, 'input': ['text'], 'output': ['text']}}
        status, _, raw = server.request('PUT', '/api/v1/providers/example-provider/models/Qwen/Qwen2.5-7B', slash,
                                        headers=mutate)
        self.assertEqual(status, 200, raw)
        self.assertIn('Qwen/Qwen2.5-7B', json.loads(config.read_text(encoding='utf-8'))['providers']
                      ['example-provider']['models'])
        status, _, raw = server.request('DELETE', '/api/v1/providers/example-provider/models/Qwen/Qwen2.5-7B',
                                        headers={**mutate, 'Content-Type': 'application/json'})
        self.assertEqual(status, 200, raw)
        self.assertNotIn('Qwen/Qwen2.5-7B', json.loads(config.read_text(encoding='utf-8'))['providers']
                         ['example-provider'].get('models', {}))

    def test_stopped_upgrade_serves_pending_then_normal_over_http_without_a_500(self):
        """#301 acceptance over real HTTP: a populated schema-1 install that was upgraded but not started.

        Before activation GET status and GET projects answer 200 with pending_migration and the project as unknown (no 500,
        no silent empty list, no corruption claim). Then the controller's own locked activation migrates the same file
        in a separate process, and the same running server answers normal with the project and the role intact.
        """
        import controller_db
        import storage
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        db = root / 'state' / storage.DB_NAME
        controller_db.schema_one_database(db)
        config = json.loads((root / 'config.json').read_text(encoding='utf-8'))
        self.assertEqual([p['name'] for p in config['projects']], ['example-project'])

        status, _, raw = server.request('GET', '/api/v1/status', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['database']['state'], 'pending_migration')
        status, _, raw = server.request('GET', '/api/v1/projects', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual([(p['name'], p['state']) for p in json.loads(raw)['projects']],
                         [('example-project', 'unknown')])

        # The controller's own locked activation, in a separate process on the same install (as the unit runs it).
        code = ('import importlib.util, json, sys, pathlib\n'
                'from unittest import mock\n'
                'spec = importlib.util.spec_from_file_location("ctl", sys.argv[1])\n'
                'ctl = importlib.util.module_from_spec(spec); spec.loader.exec_module(ctl)\n'
                'root = pathlib.Path(sys.argv[2])\n'
                'config = json.loads((root / "config.json").read_text(encoding="utf-8"))\n'
                'with mock.patch.object(ctl, "restart_managed_runtime"):\n'
                '    ctl.activate_in_process(root / "state", config, root / "lifecycle.lock").close()\n')
        result = subprocess.run([sys.executable, '-c', code,
                                 str(ROOT / 'autonomy-controller.py'), str(root)],
                                cwd=str(ROOT), capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertEqual(sqlite3.connect(db).execute('PRAGMA user_version').fetchone()[0], storage.SCHEMA_VERSION)

        status, _, raw = server.request('GET', '/api/v1/status', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['database']['state'], 'normal')
        status, _, raw = server.request('GET', '/api/v1/projects', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual([p['name'] for p in json.loads(raw)['projects']], ['example-project'])
        self.assertNotIn('unknown', [p['state'] for p in json.loads(raw)['projects']])

    def test_roles_write_is_refused_for_a_schema_one_database_and_nothing_changes(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        db = self.with_database(root)
        import sqlite3
        conn = sqlite3.connect(db)
        conn.execute('PRAGMA user_version = 1')
        conn.commit()
        conn.close()
        before = db.read_bytes()
        status, _, raw = server.request('PUT', '/api/v1/roles/oracle', {'model': 'example-provider/big-model'},
                                        headers={**headers, 'X-CSRF-Token': csrf})
        self.assertEqual(status, 409, raw)
        self.assertIn('schema', json.loads(raw)['detail'])
        self.assertEqual(db.read_bytes(), before)
        # A catalog write over the same mismatched database is a 409 refusal too, never an unhandled 500 (B6). The custom
        # provider must exist in the managed config, so the request reaches the schema gate (not a 404 before it).
        import managed_runtime
        import management as mgmt
        config = managed_runtime.runtime_base(root) / 'config' / 'opencode.json'
        config.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        config.write_text(json.dumps({'providers': {'example-provider': {
            'name': 'E', 'package': mgmt.COMPAT_PACKAGES['openai'], 'settings': {'baseURL': 'https://a.example/v1'}}}}),
            encoding='utf-8')
        valid = {'name': 'M', 'limit': {'context': 1000, 'output': 100},
                 'capabilities': {'tools': True, 'temperature': True, 'input': ['text'], 'output': ['text']}}
        status, _, raw = server.request('PUT', '/api/v1/providers/example-provider/models/m', valid,
                                        headers={**headers, 'X-CSRF-Token': csrf})
        self.assertEqual(status, 409, raw)
        self.assertEqual(db.read_bytes(), before)

    def test_recovery_without_owned_work_is_409_and_nothing_is_written_while_the_controller_is_stopped(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        self.with_database(root)
        mutate = {**headers, 'X-CSRF-Token': csrf}
        status, _, raw = server.request('POST', '/api/v1/projects/example-project/recovery', {}, headers=mutate)
        self.assertEqual(status, 409, raw)
        self.assertIn('no unfinished work', json.loads(raw)['detail'])
        mailbox = root / 'state' / 'projects' / 'example-project'
        self.assertFalse(any(mailbox.rglob('*recovery*')) if mailbox.exists() else False,
                         'no recovery request is written when there is no owned task')
        status, _, raw = server.request('GET', '/api/v1/projects/example-project/recovery', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertIsNone(json.loads(raw)['pending'])

    def test_recovery_unknown_project_is_404_over_http(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        status, _, raw = server.request('POST', '/api/v1/projects/no-such-project/recovery', {},
                                        headers={**headers, 'X-CSRF-Token': csrf})
        self.assertEqual(status, 404, raw)

    def test_logs_list_and_tail_over_http_refuse_traversal_and_symlinks(self):
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        logs = root / 'state' / 'projects' / 'example-project' / 'logs'
        logs.mkdir(mode=0o700, parents=True)
        (logs / 'cycle-1.log').write_text('line one\nline two\n', encoding='utf-8')
        outside = root / 'outside-secret.txt'
        outside.write_text('do not serve me', encoding='utf-8')
        (logs / 'link.log').symlink_to(outside)

        status, _, raw = server.request('GET', '/api/v1/projects/example-project/logs', headers=headers)
        self.assertEqual(status, 200, raw)
        names = [entry['name'] for entry in json.loads(raw)['logs']]
        self.assertEqual(names, ['cycle-1.log'], 'symlinks are never listed')

        status, _, raw = server.request('GET', '/api/v1/projects/example-project/logs/cycle-1.log', headers=headers)
        self.assertEqual(status, 200)
        self.assertEqual(raw, b'line one\nline two\n')

        for bad in ('link.log', '..%2Foutside-secret.txt', '.hidden', 'cycle-1.log%00'):
            with self.subTest(file=bad):
                status, _, raw = server.request('GET', f'/api/v1/projects/example-project/logs/{bad}', headers=headers)
                self.assertIn(status, (404, 422), raw)
                self.assertNotIn(b'do not serve me', raw)

    def test_logout_ends_an_open_event_stream(self):
        # NB1: the stream re-checks the session each loop, so logout ends it within one poll (SSE_POLL_SECONDS = 2).
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        conn = http.client.HTTPConnection('127.0.0.1', server.port, timeout=REQUEST_TIMEOUT)
        try:
            conn.request('GET', '/api/v1/events', headers=headers)
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            first = b''
            while not first.endswith(b'\n\n'):
                line = response.fp.readline()
                if not line:
                    raise AssertionError('stream ended before its first event')
                first += line
            self.assertIn(b'event: status', first)
            status, _, raw = server.request('POST', '/api/v1/logout', {}, headers={**headers, 'X-CSRF-Token': csrf})
            self.assertEqual(status, 200, raw)
            # Within a few polls (SSE_POLL_SECONDS = 2) the stream must end: readline returns b'' at EOF.
            ended = False
            for _ in range(10):
                if not response.fp.readline():
                    ended = True
                    break
            self.assertTrue(ended, 'the stream must end after logout, not stay open')
        finally:
            conn.close()

    def test_sse_emits_a_new_status_event_after_a_change(self):
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        conn = http.client.HTTPConnection('127.0.0.1', server.port, timeout=REQUEST_TIMEOUT)
        try:
            conn.request('GET', '/api/v1/events', headers=headers)
            response = conn.getresponse()
            try:
                self.assertEqual(response.status, 200)

                def next_event():
                    data = b''
                    while True:
                        line = response.fp.readline()
                        if not line:
                            raise AssertionError(f'stream ended: {data!r}')
                        data += line
                        if data.endswith(b'\n\n') and b'event:' in data:
                            return data

                first = next_event()
                self.assertIn(b'event: status', first)
                # A change in the status snapshot (an apply record appears) must produce a new status event.
                (root / 'state' / 'apply.json').write_text(json.dumps(
                    {'schema': 1, 'status': 'applied', 'message': 'ok', 'at': 9}), encoding='utf-8')
                second = next_event()
                self.assertIn(b'"applied"', second)
            finally:
                response.close()
        finally:
            conn.close()

    def test_pending_config_and_roles_are_reported_in_status_over_http(self):
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        status, _, raw = server.request('GET', '/api/v1/status', headers=headers)
        self.assertEqual(status, 200, raw)
        pending = json.loads(raw)['pending']
        # No controller and no runtime running: nothing is pending, and nothing is guessed.
        self.assertEqual(pending, {'config': False, 'roles': False, 'providers': False})

        self.fake_controller(root)
        status, _, raw = server.request('GET', '/api/v1/status', headers=headers)
        pending = json.loads(raw)['pending']
        self.assertEqual(pending['config'], 'unknown', 'a marker without a digest is unknown, never guessed')

        marker = root / 'state' / 'ready.json'
        doc = json.loads(marker.read_text(encoding='utf-8'))
        doc['config_sha256'] = 'f' * 64
        marker.write_text(json.dumps(doc), encoding='utf-8')
        status, _, raw = server.request('GET', '/api/v1/status', headers=headers)
        self.assertEqual(json.loads(raw)['pending']['config'], True,
                         'a running controller that loaded a different config is pending')

        # A deeply nested marker or server record is unreadable, not a 500 (RecursionError is not a ValueError).
        marker.write_text('[' * 100000, encoding='utf-8')
        runtime = root / 'state' / 'runtime'
        runtime.mkdir(parents=True)
        (runtime / 'server.json').write_text('[' * 100000, encoding='utf-8')
        status, _, raw = server.request('GET', '/api/v1/status', headers=headers)
        self.assertEqual(status, 200, raw[:200])
        body = json.loads(raw)
        self.assertFalse(body['controller']['running'])
        self.assertFalse(body['runtime']['live'])

    def test_lifecycle_lock_held_is_409_busy_over_http_and_nothing_is_written(self):
        import fcntl
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        status, _, raw = server.request('GET', '/api/v1/settings', headers=headers)
        doc = json.loads(raw)
        before = (root / 'config.json').read_bytes()
        held = open(root / 'lifecycle.lock', 'a')
        self.addCleanup(held.close)
        fcntl.flock(held, fcntl.LOCK_EX)
        status, _, raw = server.request('PATCH', '/api/v1/settings', {'revision': doc['revision'],
                                                                      'changes': {'poll_seconds': 90}},
                                        headers={**headers, 'X-CSRF-Token': csrf})
        self.assertEqual(status, 409, raw)
        self.assertEqual(json.loads(raw)['error'], 'busy')
        self.assertEqual((root / 'config.json').read_bytes(), before)

    def test_apply_post_launches_the_transient_unit_with_the_expected_argv(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        mutate = {**headers, 'X-CSRF-Token': csrf}
        status, _, raw = server.request('POST', '/api/v1/apply', {}, headers=mutate)
        self.assertEqual(status, 202, raw)
        lines = (root / 'systemd-run.log').read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines), 1)
        argv = json.loads(lines[0])
        self.assertEqual(argv[:5], ['--user', '--unit=autocontroller-apply', '--collect', '--quiet', '--'])
        self.assertEqual(argv[5:], [mgmt.SYSTEM_PYTHON, str(root / 'onboarding.py'), 'apply', '--yes'])

    def test_apply_post_requires_csrf_and_a_session(self):
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        status, _, _ = server.request('POST', '/api/v1/apply', {}, headers=headers)
        self.assertEqual(status, 403)
        status, _, _ = server.request('POST', '/api/v1/apply', {}, headers={})
        self.assertEqual(status, 401)
        self.assertFalse((root / 'systemd-run.log').exists(), 'a refused request must not launch an apply')

    def test_apply_while_a_unit_is_loaded_is_409_and_launches_nothing(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        # The apply unit is loaded and activating (the shim answers `show` for it from this file).
        (root / 'apply-unit.json').write_text(json.dumps(
            {'ActiveState': 'activating', 'SubState': 'start', 'MainPID': 0, 'NRestarts': 0}), encoding='utf-8')
        status, _, raw = server.request('POST', '/api/v1/apply', {}, headers={**headers, 'X-CSRF-Token': csrf})
        self.assertEqual(status, 409, raw)
        self.assertEqual(json.loads(raw)['error'], 'busy')
        self.assertFalse((root / 'systemd-run.log').exists())

    def test_apply_while_lifecycle_lock_is_held_is_409_busy_and_launches_nothing(self):
        # A CLI apply holds lifecycle.lock with its unit inactive. A second apply must be refused, not queued behind it.
        import fcntl
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        held = open(root / 'lifecycle.lock', 'a')
        self.addCleanup(held.close)
        fcntl.flock(held, fcntl.LOCK_EX)
        status, _, raw = server.request('POST', '/api/v1/apply', {}, headers={**headers, 'X-CSRF-Token': csrf})
        self.assertEqual(status, 409, raw)
        self.assertEqual(json.loads(raw)['error'], 'busy')
        self.assertFalse((root / 'systemd-run.log').exists(), 'a refused apply must not launch a unit')

    def test_systemd_run_failure_is_503_not_a_server_error(self):
        root, server = self.fixture_install(env_extra={'FAKE_SYSTEMD_RUN_RC': '1'})
        headers, csrf = self.admin(root, server)
        status, _, raw = server.request('POST', '/api/v1/apply', {}, headers={**headers, 'X-CSRF-Token': csrf})
        self.assertEqual(status, 503, raw)
        self.assertEqual(json.loads(raw)['error'], 'runtime_unavailable')

    def test_health_answers_promptly_while_a_slow_status_call_is_in_flight(self):
        # B4: a hung dependency (systemctl sleeping 3 s) must not freeze the whole service.
        import threading
        scratch = Path(tempfile.mkdtemp(prefix='ac-web-delay-'))
        self.addCleanup(shutil.rmtree, scratch, True)
        delay = scratch / 'systemctl-delay'
        # Each `status` runs several systemctl calls; 2 s each keeps the whole /status inside the 10 s client timeout.
        delay.write_text('2', encoding='utf-8')
        # The shim reads the delay file on each call; the server is launched with its path in the environment.
        root, server = self.fixture_install(env_extra={'FAKE_SYSTEMCTL_DELAY_FILE': str(delay)})
        headers, _ = self.admin(root, server)
        result = {}

        def fetch_status():
            result['status'] = server.request('GET', '/api/v1/status', headers=headers)[0]

        worker = threading.Thread(target=fetch_status)
        worker.start()
        time.sleep(0.5)  # let /status reach the sleeping systemctl
        started = time.monotonic()
        health_status, _, _ = server.request('GET', '/api/v1/health')
        health_seconds = time.monotonic() - started
        self.assertTrue(worker.is_alive(), 'health must answer while /status is still in flight')
        worker.join(timeout=60)
        self.assertEqual(health_status, 200)
        self.assertLess(health_seconds, 1.0, 'health must not wait for the slow status call')
        self.assertEqual(result.get('status'), 200)

    def test_request_bodies_over_the_limit_are_refused_with_413_before_parsing(self):
        # B3: an unauthenticated route, a body far over BODY_MAX_BYTES; the limit applies before any handler runs.
        root, server = self.fixture_install()
        # The limit (web_app.BODY_MAX_BYTES, 1 MiB) is checked here without importing the venv-only adapter.
        oversized = b'{"password": "' + b'a' * (1024 * 1024 + 1) + b'"}'
        conn = http.client.HTTPConnection('127.0.0.1', server.port, timeout=REQUEST_TIMEOUT)
        try:
            conn.request('POST', '/api/v1/login', body=oversized, headers={'Content-Type': 'application/json'})
            response = conn.getresponse()
            raw = response.read()
        finally:
            conn.close()
        self.assertEqual(response.status, 413, raw)
        self.assertNotIn(b'invalid_credentials', raw)

    def test_status_reports_the_apply_record_over_http(self):
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        (root / 'state' / 'apply.json').write_text(json.dumps(
            {'schema': 1, 'status': 'failed', 'message': 'drain timed out', 'at': 5}), encoding='utf-8')
        status, _, raw = server.request('GET', '/api/v1/status', headers=headers)
        self.assertEqual(status, 200, raw)
        apply = json.loads(raw)['apply']
        self.assertEqual(apply['record']['status'], 'failed')
        # NB5: the apply transient unit's own state is reported next to the record. An absent state file is a unit that
        # is not loaded (the shim answers inactive, as the real manager does); an unreadable one reads as unknown.
        self.assertEqual(apply['unit'], {'state': 'inactive', 'sub': 'dead', 'restarts': 0})
        (root / 'apply-unit.json').write_text('{not json', encoding='utf-8')
        status, _, raw = server.request('GET', '/api/v1/status', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['apply']['unit'], {'state': 'unknown'})
        # Loaded and running: the shim answers `show` for the apply unit from apply-unit.json.
        (root / 'apply-unit.json').write_text(json.dumps({'ActiveState': 'active', 'SubState': 'running',
                                                          'MainPID': 4242, 'NRestarts': 0}), encoding='utf-8')
        status, _, raw = server.request('GET', '/api/v1/status', headers=headers)
        self.assertEqual(status, 200, raw)
        # lifecycle.unit_state parses NRestarts to an int; the status reports that typed value.
        self.assertEqual(json.loads(raw)['apply']['unit'], {'state': 'active', 'sub': 'running', 'restarts': 0})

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

    def test_settings_with_an_unusable_numeric_value_is_422_over_http_and_nothing_is_written(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        status, _, raw = server.request('GET', '/api/v1/settings', headers=headers)
        doc = json.loads(raw)
        before = (root / 'config.json').read_bytes()
        for bad in ('"soon"', 'Infinity', '-Infinity'):
            # The raw JSON token (not a string) reaches the body parser; a non-finite float must be a 422, not a 500.
            body = f'{{"revision": "{doc["revision"]}", "changes": {{"poll_seconds": {bad}}}}}'.encode('utf-8')
            conn = http.client.HTTPConnection('127.0.0.1', server.port, timeout=REQUEST_TIMEOUT)
            try:
                conn.request('PATCH', '/api/v1/settings', body=body,
                             headers={**headers, 'X-CSRF-Token': csrf, 'Content-Type': 'application/json'})
                response = conn.getresponse()
                status, raw = response.status, response.read()
            finally:
                conn.close()
            with self.subTest(value=bad):
                self.assertEqual(status, 422, raw)
                self.assertEqual(json.loads(raw)['error'], 'invalid_settings')
                self.assertEqual((root / 'config.json').read_bytes(), before)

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

    def test_gui_serves_only_files_inside_dist_and_never_the_secret_outside_it(self):
        # B4 / #279: web_app.gui serves install_root/web/dist. Containment is checked on the resolved path before any file
        # access. Traversal (raw, unnormalized), absolute paths, a sibling directory sharing the prefix and symlinks (file,
        # directory, loop, index.html) that leave dist must return index.html or the install page, never the secret.
        # Unknown API paths are JSON 404; with no dist the install page is served.
        root, server = self.fixture_install()
        (root / 'secret.txt').write_text('do not serve me', encoding='utf-8')
        dist = root / 'web' / 'dist'
        dist.mkdir(parents=True)
        (dist / 'index.html').write_text('<!doctype html>index', encoding='utf-8')
        (dist / 'app.js').write_text('console.log(1)', encoding='utf-8')
        (dist / 'assets').mkdir()
        (dist / 'assets' / 'x.js').write_text('console.log(2)', encoding='utf-8')
        (dist / 'alias.js').symlink_to(dist / 'app.js')
        (dist / 'escape.txt').symlink_to(root / 'secret.txt')
        (dist / 'linkdir').symlink_to(root)
        (dist / 'loop').symlink_to(dist / 'loop')
        sibling = root / 'web' / 'dist-other'
        sibling.mkdir()
        (sibling / 'leak.txt').write_text('do not serve me', encoding='utf-8')

        def raw_get(path):
            conn = http.client.HTTPConnection('127.0.0.1', server.port, timeout=REQUEST_TIMEOUT)
            try:
                conn.putrequest('GET', path, skip_host=False, skip_accept_encoding=True)
                conn.endheaders()
                response = conn.getresponse()
                return response.status, response.read()
            finally:
                conn.close()

        self.assertEqual(raw_get('/app.js'), (200, b'console.log(1)'))
        self.assertEqual(raw_get('/assets/x.js'), (200, b'console.log(2)'))
        self.assertEqual(raw_get('/alias.js'), (200, b'console.log(1)'))
        self.assertEqual(raw_get('/projects/example'), (200, b'<!doctype html>index'))
        status, body = raw_get('/')
        self.assertEqual((status, body), (200, b'<!doctype html>index'))
        for path in ('/../secret.txt', '/%2e%2e/secret.txt', '/..%2fsecret.txt', '/escape.txt', '/%00', '/a%00b.js',
                     '/' + 'a' * 300, '/' + str(root / 'secret.txt'), '/../dist-other/leak.txt',
                     '/linkdir/secret.txt', '/loop', '/loop/x.js'):
            with self.subTest(path=path):
                status, body = raw_get(path)
                self.assertEqual(status, 200)
                self.assertNotIn(b'do not serve me', body)
                self.assertEqual(body, b'<!doctype html>index')
        for path in ('/api', '/api/whatever', '/api/v1/unknown'):
            with self.subTest(path=path):
                status, body = raw_get(path)
                self.assertEqual(status, 404)
                self.assertEqual(json.loads(body)['error'], 'not_found')

        # index.html itself is a symlink out of dist: never the secret, and the install page as if index were missing.
        (dist / 'index.html').unlink()
        (dist / 'index.html').symlink_to(root / 'secret.txt')
        status, body = raw_get('/')
        self.assertEqual(status, 200)
        self.assertIn(b'not installed', body)
        self.assertNotIn(b'do not serve me', body)

        shutil.rmtree(dist)  # does not follow the symlinks inside dist
        status, body = raw_get('/')
        self.assertEqual(status, 200)
        self.assertIn(b'not installed', body)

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


class SessionStreamSlotTests(unittest.TestCase):
    """Issue #125 slice A, N3: the session stream cap is taken and released through one counter. The fifth open stream
    is refused, and a released slot frees exactly one place (a second release frees nothing). It runs the real
    web_app._SessionSlot in the private web venv, as the other venv-only checks do."""

    SCRIPT = (
        "import web_app\n"
        "streams = {'open': 0}\n"
        "slots = []\n"
        "for _ in range(web_app.SESSION_STREAMS_MAX):\n"
        "    streams['open'] += 1\n"
        "    slots.append(web_app._SessionSlot(streams))\n"
        "refused = streams['open'] >= web_app.SESSION_STREAMS_MAX\n"
        "slots[0].release()\n"
        "slots[0].release()\n"
        "print(refused, streams['open'], web_app.SESSION_STREAMS_MAX)\n"
        "import asyncio\n"
        "async def failing_send(message):\n"
        "    raise OSError('client went away before the headers')\n"
        "async def receive():\n"
        "    return {'type': 'http.disconnect'}\n"
        "streams['open'] = 1\n"
        "resp = web_app._SessionStreamResponse(iter([]), web_app._SessionSlot(streams), media_type='text/event-stream')\n"
        "try:\n"
        "    asyncio.run(resp({'type': 'http', 'method': 'GET', 'headers': []}, receive, failing_send))\n"
        "except OSError:\n"
        "    pass\n"
        "print('send-failed', streams['open'])\n"
        "# N2: a worker still in flight keeps the slot past the response's end; its completion frees exactly one place.\n"
        "streams['open'] = 1\n"
        "slot = web_app._SessionSlot(streams)\n"
        "slot.defer_release()\n"
        "async def ok_send(message):\n"
        "    return None\n"
        "async def body_stream():\n"
        "    yield b''\n"
        "resp = web_app._SessionStreamResponse(body_stream(), slot, media_type='text/event-stream')\n"
        "asyncio.run(resp({'type': 'http', 'method': 'GET', 'headers': []}, receive, ok_send))\n"
        "print('deferred-open', streams['open'])\n"
        "slot.release()\n"
        "slot.release()\n"
        "print('released', streams['open'])\n"
    )

    def test_the_fifth_stream_is_refused_and_a_released_slot_frees_exactly_one(self):
        venv_python = mgmt.python_of(mgmt.web_venv_dir(ROOT))
        self.assertTrue(venv_python.is_file(), f'web venv missing; run: python3 {ROOT / "management.py"} web-env install')
        proc = subprocess.run([str(venv_python), '-c', self.SCRIPT], capture_output=True, text=True, timeout=120,
                              check=False, cwd=str(ROOT))
        self.assertEqual(proc.returncode, 0, proc.stderr[-600:])
        first, second, deferred, released = proc.stdout.strip().splitlines()[:4]
        refused, open_after, cap = first.split()
        self.assertEqual(refused, 'True', 'the route refuses a stream once the cap is reached (429)')
        self.assertEqual(int(open_after), int(cap) - 1, 'a released slot frees one place; a second release frees none')
        self.assertEqual(second, 'send-failed 0', 'a send that raises before the body starts still releases the slot')
        self.assertEqual(deferred, 'deferred-open 1', 'a deferred slot survives the response end while its worker runs (N2)')
        self.assertEqual(released, 'released 0', 'the worker completion frees the slot exactly once')


class SessionLogRouteTests(WebTestBase):
    """Issue #125 slice A over HTTP without a runtime: auth on every new route, logs filters and refusals, the
    journal-unavailable path, and troubleshooting when the controller is stopped or failed. The journal is the fake
    shim (FAKE_JOURNAL_FILE); the real journal is never read."""

    NEW_ROUTES = ('/api/v1/sessions', '/api/v1/sessions/events', '/api/v1/sessions/ses_abcdefgh1234',
                  '/api/v1/sessions/ses_abcdefgh1234/messages', '/api/v1/sessions/ses_abcdefgh1234/diff',
                  '/api/v1/troubleshooting', '/api/v1/logs')

    def test_the_message_page_bounds_are_the_paging_contract(self):
        """Issue #289 slice 1: a message page is the newest 50 by default and at most 200; the API schema says so."""
        root, server, _ = self._server_with_journal()
        headers, _csrf = self.admin(root, server)
        status, _, raw = server.request('GET', '/api/v1/openapi.json', headers=headers)
        self.assertEqual(status, 200, raw)
        route = json.loads(raw)['paths']['/api/v1/sessions/{session_id}/messages']['get']
        limit = next(p for p in route['parameters'] if p['name'] == 'limit')
        self.assertEqual((limit['schema']['default'], limit['schema']['maximum']), (50, 200))

    def _journal(self, root, entries):
        """Writes the fake journal's JSON-lines answer; the shim reads FAKE_JOURNAL_FILE on every call."""
        path = root / 'journal.jsonl'
        path.write_text(''.join(json.dumps(e) + '\n' for e in entries), encoding='utf-8')
        return path

    def _server_with_journal(self, entries=(), env=None):
        """A web server whose journalctl shim answers from a fixture file written before it starts."""
        root, server = self.fixture_install(env_extra={'FAKE_JOURNAL_FILE': str(self._journal_path(entries)), **(env or {})})
        return root, server, None

    def _journal_path(self, entries):
        root = Path(tempfile.mkdtemp(prefix='ac-journal-'))
        self.addCleanup(shutil.rmtree, root, True)
        return self._journal(root, list(entries))

    def test_every_new_route_refuses_without_a_session(self):
        root, server = self.fixture_install()
        for path in self.NEW_ROUTES:
            with self.subTest(path=path):
                status, _, raw = server.request('GET', path)
                self.assertEqual(status, 401, raw)

    def test_logs_filters_and_redaction_and_newest_first(self):
        entries = [
            {'MESSAGE': 'example-project INFO token=abc123 started', 'PRIORITY': '6',
             '_SYSTEMD_USER_UNIT': 'autocontroller.service', '__CURSOR': 's=1;i=1', '__REALTIME_TIMESTAMP': '100'},
            {'MESSAGE': 'example-project ERROR ghp_abcdefghijklmnop failed', 'PRIORITY': '3',
             '_SYSTEMD_USER_UNIT': 'autocontroller.service', '__CURSOR': 's=1;i=2', '__REALTIME_TIMESTAMP': '200'},
            {'MESSAGE': 'opencode up', 'PRIORITY': '6', '_SYSTEMD_USER_UNIT': 'autocontroller-runtime.service',
             '__CURSOR': 's=1;i=3', '__REALTIME_TIMESTAMP': '300'},
            {'MESSAGE': 'engram: failed to start', 'PRIORITY': '3',
             '_SYSTEMD_USER_UNIT': 'autocontroller.service', '__CURSOR': 's=1;i=4', '__REALTIME_TIMESTAMP': '400'},
        ]
        root, server, _ = self._server_with_journal(entries)
        headers, _csrf = self.admin(root, server)
        status, _, raw = server.request('GET', '/api/v1/logs?limit=50', headers=headers)
        self.assertEqual(status, 200, raw)
        doc = json.loads(raw)
        self.assertTrue(doc['available'])
        self.assertEqual([i['cursor'] for i in doc['items']], ['s=1;i=4', 's=1;i=3', 's=1;i=2', 's=1;i=1'])
        self.assertNotIn('abc123', raw.decode())
        self.assertNotIn('ghp_abcdefghijklmnop', raw.decode())
        self.assertEqual({i['source'] for i in doc['items']}, {'controller', 'runtime', 'engram'})

        status, _, raw = server.request('GET', '/api/v1/logs?severity=err&sources=engram', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual([i['cursor'] for i in json.loads(raw)['items']], ['s=1;i=4'])

        status, _, raw = server.request('GET', '/api/v1/logs?project=example-project&sources=controller', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertTrue(all('example-project' in i['message'] for i in json.loads(raw)['items']))

    def test_after_is_a_forward_live_tail_and_severity_is_a_journal_filter(self):
        """Gap 2 follow-up: `after` returns the entries newer than the cursor, oldest first (no --reverse), and
        severity is filtered in Python over bounded batches, so an older match is never lost to a window."""
        entries = [{'MESSAGE': f'controller line {i}', 'PRIORITY': '3' if i in (2, 6) else '6',
                    '_SYSTEMD_USER_UNIT': 'autocontroller.service', '__CURSOR': f's=1;i={i}',
                    '__REALTIME_TIMESTAMP': str(100 * i)} for i in range(1, 8)]
        root, server, _ = self._server_with_journal(entries)
        headers, _csrf = self.admin(root, server)
        status, _, raw = server.request('GET', '/api/v1/logs?after=s%3D1%3Bi%3D3&limit=10', headers=headers)
        self.assertEqual(status, 200, raw)
        doc = json.loads(raw)
        self.assertEqual([i['cursor'] for i in doc['items']], [f's=1;i={i}' for i in range(7, 3, -1)],
                         'entries newer than the cursor, newest first like every other read')
        self.assertEqual((doc['newest'], doc['older']), ('s=1;i=7', 's=1;i=4'),
                         'newest is the newest returned entry (a live-tail cursor); older the oldest')
        status, _, raw = server.request('GET', '/api/v1/logs?severity=err&limit=10', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual([i['cursor'] for i in json.loads(raw)['items']], [f's=1;i={i}' for i in (6, 2)],
                         'the severity filter walks the batches: a match is never lost to a window')

    def test_older_paging_is_exclusive_of_its_boundary_entry(self):
        """Gap 2 regression: following `older` yields every entry exactly once, newest first. With `--cursor=` taken as
        inclusive (no boundary drop), page 2 would repeat page 1's last entry and this test fails."""
        entries = [{'MESSAGE': f'controller INFO line {i}', 'PRIORITY': '6',
                    '_SYSTEMD_USER_UNIT': 'autocontroller.service', '__CURSOR': f's=1;i={i}',
                    '__REALTIME_TIMESTAMP': str(100 * i)} for i in range(1, 8)]
        root, server, _ = self._server_with_journal(entries)
        headers, _csrf = self.admin(root, server)
        seen, pages, older = [], 0, None
        while True:
            query = 'limit=1' + ('' if older is None else f"&older={urllib.parse.quote(older, safe='')}")
            status, _, raw = server.request('GET', f'/api/v1/logs?{query}', headers=headers)
            self.assertEqual(status, 200, raw)
            doc = json.loads(raw)
            pages += 1
            self.assertLessEqual(pages, 10, 'the walk advances on every page (no stall at limit=1)')
            seen.extend(i['cursor'] for i in doc['items'])
            if not doc['truncated']:
                break
            older = doc['older']
        self.assertEqual(pages, 7, 'one entry per page, seven pages for seven entries, all at limit=1')
        self.assertEqual(seen, [f's=1;i={i}' for i in range(7, 0, -1)],
                         'every entry exactly once, newest first: no repeated boundary, no skipped entry')
        self.assertEqual(len(seen), 7, 'limit=1 advances on every page (the boundary drop never empties a page)')
        status, _, raw = server.request('GET', '/api/v1/logs?limit=3', headers=headers)
        first = json.loads(raw)
        self.assertEqual((first['newest'], first['older']), ('s=1;i=7', 's=1;i=5'),
                         'both cursors are on every page: newest for the live tail, older for history')

    def test_severity_finds_plain_error_lines_stored_as_priority_6(self):
        """B2 (a): units write plain stdout, so a Python ERROR line is stored at PRIORITY=6. Filtering by PRIORITY
        missed it. The LEVEL word must count, and the match must be found behind more than `limit` info lines."""
        entries = [{'MESSAGE': f'controller INFO line {i}', 'PRIORITY': '6',
                    '_SYSTEMD_USER_UNIT': 'autocontroller.service', '__CURSOR': f's=1;i={i}',
                    '__REALTIME_TIMESTAMP': str(100 * i)} for i in range(1, 8)]
        entries[1] = {**entries[1], 'MESSAGE': 'controller ERROR sync failed', '__CURSOR': 's=1;i=2'}
        root, server, _ = self._server_with_journal(entries)
        headers, _csrf = self.admin(root, server)
        status, _, raw = server.request('GET', '/api/v1/logs?severity=err&limit=1', headers=headers)
        self.assertEqual(status, 200, raw)
        doc = json.loads(raw)
        self.assertEqual([i['cursor'] for i in doc['items']], ['s=1;i=2'],
                         'the ERROR line at PRIORITY=6 is found behind newer info lines')
        self.assertTrue(doc['truncated'], 'older rows remain beyond the bounded walk')

    def test_user_manager_failure_is_attributed_by_user_unit(self):
        """B2 (b): a failed user-manager unit logs with _SYSTEMD_USER_UNIT=init.scope and USER_UNIT=<unit>. It must be
        attributed to the controller source, not dropped."""
        entries = [{'MESSAGE': 'Failed to start autocontroller.service', 'PRIORITY': '3',
                    '_SYSTEMD_USER_UNIT': 'init.scope', 'USER_UNIT': 'autocontroller.service',
                    '__CURSOR': 's=1;i=1', '__REALTIME_TIMESTAMP': '100'}]
        root, server, _ = self._server_with_journal(entries)
        headers, _csrf = self.admin(root, server)
        status, _, raw = server.request('GET', '/api/v1/logs?sources=controller&severity=err', headers=headers)
        self.assertEqual(status, 200, raw)
        items = json.loads(raw)['items']
        self.assertEqual([(i['cursor'], i['source']) for i in items], [('s=1;i=1', 'controller')],
                         'a user-manager failure is attributed by USER_UNIT')

    def test_filtered_paging_never_skips_or_repeats_a_match(self):
        """B2 (c): with severity filtering in Python over batches, following `older` yields every matching entry
        exactly once, newest first. Matches are sparse, so the walk crosses several batches."""
        entries = [{'MESSAGE': f'controller {"ERROR" if i % 5 == 0 else "INFO"} line {i}', 'PRIORITY': '6',
                    '_SYSTEMD_USER_UNIT': 'autocontroller.service', '__CURSOR': f's=1;i={i}',
                    '__REALTIME_TIMESTAMP': str(100 * i)} for i in range(1, 26)]
        root, server, _ = self._server_with_journal(entries)
        headers, _csrf = self.admin(root, server)
        seen, pages, older = [], 0, None
        while True:
            query = 'severity=err&limit=2' + ('' if older is None else f"&older={urllib.parse.quote(older, safe='')}")
            status, _, raw = server.request('GET', f'/api/v1/logs?{query}', headers=headers)
            self.assertEqual(status, 200, raw)
            doc = json.loads(raw)
            pages += 1
            self.assertLessEqual(pages, 20, 'the walk advances on every page')
            seen.extend(i['cursor'] for i in doc['items'])
            if not doc['truncated']:
                break
            older = doc['older']
        self.assertEqual(seen, [f's=1;i={i}' for i in (25, 20, 15, 10, 5)],
                         'every matching entry exactly once, newest first: no skip, no repeat')

    # K1 fixture: 450 controller entries. Entry i sits at realtime i*10 s; every 5th is an ERROR. A backward batch reads
    # 201 rows (i=450..250 first), so `since=1000` (i >= 100) falls inside the SECOND, cursor batch (i=249..49): the
    # bound must hold on a batch that carries a cursor, which is where a --since would make journalctl refuse.
    SINCE_ENTRIES = [{'MESSAGE': f'controller {"ERROR" if i % 5 == 0 else "INFO"} line {i}', 'PRIORITY': '6',
                      '_SYSTEMD_USER_UNIT': 'autocontroller.service', '__CURSOR': f's=1;i={i}',
                      '__REALTIME_TIMESTAMP': str(i * 10_000_000)} for i in range(1, 451)]

    def test_since_with_severity_walks_batches_without_a_cursor_clash(self):
        """K1: `since` is a bound, not a cursor, so it is never sent with a cursor batch. A severity walk that crosses
        batches with `since` returns the matches at or after the bound and stops there (before the fix, the cursor
        batch carried --since and journalctl refused the pair: available:false)."""
        root, server, _ = self._server_with_journal(self.SINCE_ENTRIES)
        headers, _csrf = self.admin(root, server)
        status, _, raw = server.request('GET', '/api/v1/logs?severity=err&limit=200&since=1000', headers=headers)
        self.assertEqual(status, 200, raw)
        doc = json.loads(raw)
        self.assertTrue(doc['available'], 'since with a cursor batch must not make journalctl refuse (available:false)')
        expected = [f's=1;i={i}' for i in range(450, 99, -1) if i % 5 == 0]
        self.assertEqual([i['cursor'] for i in doc['items']], expected,
                         'the ERRORs at or after the bound, newest first, across the batches')
        self.assertFalse(doc['truncated'], 'the bound ends the walk: no older page exists')
        # The batch size is max(limit, 200) + the probe row: 201 lines per batch, and the walk ran a cursor batch.
        argv_calls = [json.loads(line) for line in (root / 'journalctl-argv.log').read_text().splitlines()]
        self.assertTrue(any(a for a in argv_calls if '--lines=201' in a), 'a batch reads max(limit, 200) + 1 rows')
        self.assertTrue(any(any(a.startswith('--cursor=') for a in call) for call in argv_calls),
                        'the walk crossed into a cursor batch')
        self.assertTrue(all(not any(a.startswith('--since=') for a in call) or
                            not any(a.startswith('--cursor=') for a in call) for call in argv_calls),
                        'no journalctl call carries --since together with a cursor')

    def test_since_with_older_paging_stops_at_the_bound_with_no_skip_or_repeat(self):
        """K1: following `older` with `since` ends at the bound. Every entry at or after it comes back exactly once."""
        root, server, _ = self._server_with_journal(self.SINCE_ENTRIES)
        headers, _csrf = self.admin(root, server)
        seen, pages, older = [], 0, None
        while True:
            query = 'limit=150&since=1000' + ('' if older is None else f"&older={urllib.parse.quote(older, safe='')}")
            status, _, raw = server.request('GET', f'/api/v1/logs?{query}', headers=headers)
            self.assertEqual(status, 200, raw)
            doc = json.loads(raw)
            self.assertTrue(doc['available'], raw)
            pages += 1
            self.assertLessEqual(pages, 12, 'the walk advances and stops at the bound')
            seen.extend(i['cursor'] for i in doc['items'])
            if not doc['truncated']:
                break
            older = doc['older']
        self.assertEqual(seen, [f's=1;i={i}' for i in range(450, 99, -1)],
                         'every entry at or after the bound exactly once, newest first: no repeat, no skip')

    def test_since_with_after_is_a_forward_tail_that_never_sends_since(self):
        """K1: `after` is bounded by its cursor, so `since` is not sent with it (journalctl refuses the pair). The
        response is the forward tail, and the call is available."""
        root, server, _ = self._server_with_journal(self.SINCE_ENTRIES)
        headers, _csrf = self.admin(root, server)
        status, _, raw = server.request('GET', '/api/v1/logs?after=s%3D1%3Bi%3D448&since=4000&limit=10', headers=headers)
        self.assertEqual(status, 200, raw)
        doc = json.loads(raw)
        self.assertTrue(doc['available'], 'since with after must not make journalctl refuse')
        self.assertEqual([i['cursor'] for i in doc['items']], ['s=1;i=450', 's=1;i=449'],
                         'the entries newer than the cursor, newest first')

    def test_logs_refuse_bad_parameters_and_option_injection(self):
        root, server, _ = self._server_with_journal()
        headers, _csrf = self.admin(root, server)
        argv_log = root / 'journalctl-argv.log'
        # since/until are epoch-second integers: FastAPI refuses a non-integer as invalid_request (422) before the walk.
        refused = {'severity=bogus': 'invalid severity', 'sources=controller,nope': 'invalid sources',
                   'since=--output%3Dcat': 'invalid_request', 'until=x%20y': 'invalid_request',
                   'since=2026-12-19': 'invalid_request', 'since=-5': 'invalid since',
                   'since=1800000000&until=1700000000': 'invalid since: after until',
                   'older=--output%3Dcat': 'invalid older cursor', 'after=%3Brm': 'invalid after cursor',
                   'limit=0': 'invalid_request', 'limit=501': 'invalid_request',
                   'older=s%3D1%3Bi%3D1&after=s%3D1%3Bi%3D2': 'older and after cannot be combined'}
        for query, reason in refused.items():
            with self.subTest(query=query):
                status, _, raw = server.request('GET', f'/api/v1/logs?{query}', headers=headers)
                self.assertEqual(status, 422, raw)
                self.assertIn(reason, json.loads(raw)['detail'] + json.loads(raw)['error'])
        # Refused values never reach journalctl: the shim logs every call, and no call was made.
        self.assertFalse(argv_log.exists(), 'a refused parameter must never start journalctl')

    def test_journal_unavailable_is_reported_not_a_500(self):
        root, server, _ = self._server_with_journal(env={'FAKE_JOURNAL_FAIL': '1'})
        headers, _csrf = self.admin(root, server)
        status, _, raw = server.request('GET', '/api/v1/logs', headers=headers)
        self.assertEqual(status, 200, raw)
        doc = json.loads(raw)
        self.assertFalse(doc['available'])
        self.assertEqual(doc['reason'], 'journal unreadable')
        self.assertEqual(doc['items'], [])

    def test_troubleshooting_keeps_the_last_failure_and_logs_across_a_web_restart(self):
        """Gap 1 (issue #125 AC): controller failed at startup, Engram unavailable, runtime down. The route answers 200
        with the recorded startup failure (sanitized message and timestamp) and the error logs; a web restart on the
        same install root (a new process, a new login) returns the same evidence. The health file is written by the
        real memory.Runtime.record, so the fixture matches the production schema."""
        import memory
        self.journal_file = str(self._journal_path([
            {'MESSAGE': 'controller ERROR engram startup failed: token=sekret-value ghp_abcdefghijklmnop',
             'PRIORITY': '3', '_SYSTEMD_USER_UNIT': 'autocontroller.service', '__CURSOR': 's=9;i=1',
             '__REALTIME_TIMESTAMP': '1700000000000000'},
        ]))
        root, server = self.fixture_install(env_extra={'FAKE_JOURNAL_FILE': self.journal_file})
        # The controller unit is failed at startup, and Engram recorded that failure through the production writer.
        set_unit_state(root, active='failed', sub='failed', restarts=2)
        recorder = memory.Runtime(root / 'state')
        recorder.record('starting')
        recorder.record('failed', failure=RuntimeError('engram did not start: token=sekret-value'))

        headers, _csrf = self.admin(root, server)
        status, _, raw = server.request('GET', '/api/v1/troubleshooting', headers=headers)
        self.assertEqual(status, 200, raw)
        before = json.loads(raw)
        engram_before = before['engram']
        self.assertEqual(before['status']['controller']['unit']['state'], 'failed')
        self.assertEqual(before['runtime']['state'], 'unavailable')
        self.assertEqual(engram_before['state'], 'failed')
        # Engram is unavailable: no live process, no socket and no HTTP answer, so nothing was probed as healthy.
        self.assertEqual(engram_before['engram']['http'], 'not checked')
        self.assertEqual(engram_before['engram']['socket'], 'not checked')
        recorded = engram_before['current_failure']
        self.assertEqual(recorded['kind'], 'startup')
        self.assertIn('engram did not start', recorded['message'])
        self.assertIsNotNone(recorded['at'], 'the failure carries its timestamp')
        self.assertNotIn('sekret-value', raw.decode())
        self.assertTrue(any('engram startup failed' in i['message'] for i in before['logs']['items']), before['logs'])
        self.assertFalse(any('ghp_abcdefghijklmnop' in i['message'] for i in before['logs']['items']))

        # Restart the web service on the same install root (new process), then log in again: same evidence.
        port = server.port
        server.close()
        restarted = WebServer(root, port, extra={}, env_extra={'FAKE_JOURNAL_FILE': self.journal_file})
        restarted.__enter__()
        self.addCleanup(restarted.close)
        status, login_headers, raw = restarted.request('POST', '/api/v1/login', {'password': PASSWORD})
        self.assertEqual(status, 200, raw)
        session = {'Cookie': f'{mgmt.SESSION_COOKIE}={cookie_of(login_headers)}'}
        status, _, raw = restarted.request('GET', '/api/v1/troubleshooting', headers=session)
        self.assertEqual(status, 200, raw)
        after = json.loads(raw)
        self.assertEqual(after['engram']['state'], 'failed')
        # The recorded evidence is the message and its timestamp; age_seconds is derived from "now" and may tick.
        self.assertEqual({k: after['engram']['current_failure'][k] for k in ('kind', 'message', 'at')},
                         {k: recorded[k] for k in ('kind', 'message', 'at')})
        self.assertGreaterEqual(after['engram']['current_failure']['age_seconds'], recorded['age_seconds'])
        self.assertEqual(after['logs']['items'], before['logs']['items'])

    def test_troubleshooting_answers_when_the_controller_is_stopped_and_engram_is_unknown(self):
        root, server, _ = self._server_with_journal()
        headers, _csrf = self.admin(root, server)
        set_unit_state(root, active='failed', sub='failed', restarts=3)
        status, _, raw = server.request('GET', '/api/v1/troubleshooting', headers=headers)
        self.assertEqual(status, 200, raw)
        doc = json.loads(raw)
        self.assertEqual(doc['status']['controller']['unit']['state'], 'failed')
        self.assertIn('engram', doc)
        self.assertIn('components', doc)
        self.assertEqual(doc['runtime']['state'], 'unavailable')
        # A read never starts or tests a service: the controller stays failed after the call.
        status, _, raw = server.request('GET', '/api/v1/troubleshooting', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['status']['controller']['unit']['state'], 'failed')


class UpdateRouteTests(WebTestBase):
    """#127 slice 3 routes over real HTTP: the update and rollback launches (session, CSRF, validation, 409/503 mapping,
    exact argv) and the local status and the separate live release read. The fake systemd-run only records argv."""

    def launched(self, root):
        log = root / 'systemd-run.log'
        return [json.loads(line) for line in log.read_text(encoding='utf-8').splitlines()] if log.exists() else []

    def test_update_post_launches_the_exact_confirmed_tag_with_csrf_and_a_session(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        mutate = {**headers, 'X-CSRF-Token': csrf}
        self.assertEqual(server.request('POST', '/api/v1/updates/update', {'tag': 'v1.2.3'}, headers=headers)[0], 403)
        self.assertEqual(server.request('POST', '/api/v1/updates/update', {'tag': 'v1.2.3'}, headers={})[0], 401)
        self.assertEqual(self.launched(root), [], 'a refused request must not launch an update')
        status, _, raw = server.request('POST', '/api/v1/updates/update', {'tag': 'v1.2.3'}, headers=mutate)
        self.assertEqual(status, 202, raw)
        self.assertEqual(json.loads(raw), {'unit': 'autocontroller-update.service', 'started': True})
        [argv] = self.launched(root)
        # The PATH element carries the web server's PATH (the fixture's fake-bin first); its value is not pinned here.
        self.assertEqual(argv[:4], ['--user', '--unit=autocontroller-update', '--collect', '--quiet'])
        self.assertTrue(argv[4].startswith('--setenv=PATH='), argv[4])
        self.assertEqual(argv[5:], ['--', mgmt.SYSTEM_PYTHON, str(root / 'onboarding.py'), 'update', '--tag', 'v1.2.3',
                                    '--yes'])

    def keep_candidate(self, root, state_copy=True):
        """A kept rollback candidate (rollback/previous) with its state_copy flag, as an update leaves it."""
        previous = root / 'rollback' / 'previous'
        previous.mkdir(parents=True, exist_ok=True)
        (previous / 'SNAPSHOT.json').write_text(json.dumps({'state_copy': state_copy}), encoding='utf-8')

    def test_rollback_post_carries_restore_state_as_an_explicit_flag(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        self.keep_candidate(root, state_copy=True)
        mutate = {**headers, 'X-CSRF-Token': csrf}
        self.assertEqual(server.request('POST', '/api/v1/updates/rollback', {'restore_state': False},
                                        headers=headers)[0], 403)
        self.assertEqual(server.request('POST', '/api/v1/updates/rollback', {'restore_state': False}, headers={})[0], 401)
        status, _, raw = server.request('POST', '/api/v1/updates/rollback', {'restore_state': False}, headers=mutate)
        self.assertEqual(status, 202, raw)
        status, _, raw = server.request('POST', '/api/v1/updates/rollback', {'restore_state': True}, headers=mutate)
        self.assertEqual(status, 202, raw)
        plain, restore = [argv[argv.index('--') + 1:] for argv in self.launched(root)]
        self.assertEqual(plain[-2:], ['rollback', '--yes'])
        self.assertEqual(restore[-3:], ['rollback', '--yes', '--restore-state'])

    def test_a_rollback_with_no_candidate_is_409_refused_and_launches_nothing(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        status, _, raw = server.request('POST', '/api/v1/updates/rollback', {'restore_state': False},
                                        headers={**headers, 'X-CSRF-Token': csrf})
        self.assertEqual((status, json.loads(raw)['error']), (409, 'refused'), raw)
        self.assertIn('no previous release is kept', json.loads(raw)['detail'])
        self.assertEqual(self.launched(root), [])

    def test_invalid_tags_and_restore_state_are_422_and_launch_nothing(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        mutate = {**headers, 'X-CSRF-Token': csrf}
        for body in ({'tag': 'v1.2.3-rc1'}, {'tag': '-v1.2.3'}, {'tag': 'v1.2.3\n'}, {'tag': 'v1.2'}, {}, {'tag': None}):
            status, _, raw = server.request('POST', '/api/v1/updates/update', body, headers=mutate)
            self.assertEqual((status, json.loads(raw)['error']), (422, 'invalid_request'), body)
        for body in ({'restore_state': 'yes'}, {'restore_state': 1}, {}):
            status, _, raw = server.request('POST', '/api/v1/updates/rollback', body, headers=mutate)
            self.assertEqual((status, json.loads(raw)['error']), (422, 'invalid_request'), body)
        self.assertEqual(self.launched(root), [])

    def test_a_loaded_update_or_apply_unit_is_409_busy_and_launches_nothing(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        self.keep_candidate(root, state_copy=False)  # a candidate exists: the busy unit is what refuses the rollback
        mutate = {**headers, 'X-CSRF-Token': csrf}
        (root / 'update-unit.json').write_text(json.dumps(
            {'ActiveState': 'active', 'SubState': 'running', 'MainPID': 9, 'NRestarts': 0}), encoding='utf-8')
        status, _, raw = server.request('POST', '/api/v1/updates/rollback', {'restore_state': False}, headers=mutate)
        self.assertEqual((status, json.loads(raw)['error']), (409, 'busy'), raw)
        (root / 'update-unit.json').unlink()
        (root / 'apply-unit.json').write_text(json.dumps(
            {'ActiveState': 'activating', 'SubState': 'start', 'MainPID': 0, 'NRestarts': 0}), encoding='utf-8')
        status, _, raw = server.request('POST', '/api/v1/updates/update', {'tag': 'v1.2.3'}, headers=mutate)
        self.assertEqual((status, json.loads(raw)['error']), (409, 'busy'), raw)
        self.assertEqual(self.launched(root), [])

    def test_a_leftover_transition_record_is_409_refused_with_the_recover_hint(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        (root / 'updates').mkdir(mode=0o700)
        (root / 'updates' / 'transition.json').write_text('{}', encoding='utf-8')
        status, _, raw = server.request('POST', '/api/v1/updates/update', {'tag': 'v1.2.3'},
                                        headers={**headers, 'X-CSRF-Token': csrf})
        self.assertEqual((status, json.loads(raw)['error']), (409, 'refused'), raw)
        self.assertIn('--recover', json.loads(raw)['detail'])
        self.assertEqual(self.launched(root), [])

    def test_systemd_run_failure_is_503_not_a_server_error(self):
        root, server = self.fixture_install(env_extra={'FAKE_SYSTEMD_RUN_RC': '1'})
        headers, csrf = self.admin(root, server)
        status, _, raw = server.request('POST', '/api/v1/updates/update', {'tag': 'v1.2.3'},
                                        headers={**headers, 'X-CSRF-Token': csrf})
        self.assertEqual((status, json.loads(raw)['error']), (503, 'runtime_unavailable'), raw)

    def test_the_status_routes_need_a_session_and_report_local_state_without_github(self):
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        self.assertEqual(server.request('GET', '/api/v1/updates/status', headers={})[0], 401)
        self.assertEqual(server.request('GET', '/api/v1/updates/available', headers={})[0], 401)
        status, _, raw = server.request('GET', '/api/v1/updates/status', headers=headers)
        self.assertEqual(status, 200, raw)
        doc = json.loads(raw)
        self.assertEqual(set(doc), {'installed', 'rollback', 'update_unit', 'lock_held', 'transition_pending', 'record',
                                    'recovery'})
        self.assertIsNone(doc['record'])
        self.assertIn('web_unit', doc['rollback'], 'the rollback candidate reports whether its release has the web unit')

    def test_a_github_outage_is_reported_in_the_available_route_not_as_a_server_error(self):
        root, server = self.fixture_install(env_extra={'FAKE_GH_LATEST': 'fail'})
        headers, _ = self.admin(root, server)
        status, _, raw = server.request('GET', '/api/v1/updates/available', headers=headers)
        self.assertEqual(status, 200, raw)
        doc = json.loads(raw)
        self.assertIsNone(doc['available'], 'an outage is unavailable, never offered as up to date')
        self.assertTrue(doc['reason'])

    def test_a_published_newer_release_is_offered_with_its_notes_as_plain_text(self):
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        (root / 'VERSION').write_text(json.dumps({'tag': 'v1.1.0', 'commit': 'a' * 40}), encoding='utf-8')
        status, _, raw = server.request('GET', '/api/v1/updates/available', headers=headers)
        self.assertEqual(status, 200, raw)
        doc = json.loads(raw)
        self.assertEqual(doc['installed'], 'v1.1.0')
        self.assertEqual(doc['available']['tag'], 'v1.2.0')
        self.assertTrue(doc['available']['newer'])
        self.assertIn('Fixes.', doc['available']['notes'])


class GitHubRouteTests(WebTestBase):
    """#124 routes over real HTTP: session/CSRF gates, the onboarding launch, GitHub reads through the fake gh shim."""

    def test_onboarding_post_requires_csrf_and_a_session_and_launches_once(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        body = {'url': 'https://github.com/example-owner/one', 'add_ruleset': True, 'project_number': 3}
        self.assertEqual(server.request('POST', '/api/v1/onboarding', body, headers=headers)[0], 403)
        self.assertEqual(server.request('POST', '/api/v1/onboarding', body, headers={})[0], 401)
        self.assertFalse((root / 'systemd-run.log').exists(), 'a refused request must not launch an onboarding')
        import controller_db as cdb
        cdb.assign_roles(root / 'state' / 'controller.db')
        status, _, raw = server.request('POST', '/api/v1/onboarding', body, headers={**headers, 'X-CSRF-Token': csrf})
        self.assertEqual(status, 202, raw)
        argv = json.loads((root / 'systemd-run.log').read_text(encoding='utf-8').splitlines()[0])
        self.assertIn('--unit=autocontroller-onboarding', argv)
        expected = [mgmt.SYSTEM_PYTHON, str(root / 'onboarding.py'), 'add',
                    'https://github.com/example-owner/one', '--yes', '--add-ruleset', '--project-number', '3']
        self.assertEqual(argv[-len(expected):], expected)

    def test_onboarding_post_refuses_when_github_is_not_connected_and_connect_reports_connected(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        mutate = {**headers, 'X-CSRF-Token': csrf}
        status, _, raw = server.request('POST', '/api/v1/github/connect', {}, headers=mutate)
        self.assertEqual(status, 202, raw)
        self.assertEqual(json.loads(raw)['status'], 'connected')
        (root / 'gh-signed-out').write_text('signed out', encoding='utf-8')
        status, _, raw = server.request('POST', '/api/v1/onboarding', {'url': 'https://github.com/example-owner/one'},
                                        headers=mutate)
        self.assertEqual(status, 409, raw)
        self.assertFalse((root / 'systemd-run.log').exists(), 'a refused onboarding must not launch')

    def test_onboarding_post_refuses_a_non_github_url_without_launching(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        status, _, raw = server.request('POST', '/api/v1/onboarding', {'url': 'https://evil.example.com/a/b'},
                                        headers={**headers, 'X-CSRF-Token': csrf})
        self.assertEqual(status, 422, raw)
        self.assertEqual(json.loads(raw)['error'], 'invalid_request')
        self.assertFalse((root / 'systemd-run.log').exists())

    def test_onboarding_get_reads_the_record_and_is_session_gated(self):
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        self.assertEqual(server.request('GET', '/api/v1/onboarding', headers={})[0], 401)
        (root / 'state' / 'onboarding.json').write_text(json.dumps({'schema': 1, 'status': 'completed', 'repo': 'x/y'}),
                                                        encoding='utf-8')
        status, _, raw = server.request('GET', '/api/v1/onboarding', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['record']['status'], 'completed')

    def test_recorded_failure_text_is_redacted_on_every_status_route(self):
        import lifecycle
        import storage
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        name = 'example-project'
        # The credential crosses the 120-character cut of the views: masked after the cut, `sentin` would survive.
        crossing = 'p' * 99 + ' https://user:sentinel-CUT-278@example.invalid/x'
        storage.create_database(root / 'state' / storage.DB_NAME, origin='fresh', now=1.0)
        store = storage.Store(root / 'state' / storage.DB_NAME)
        try:
            with store.write() as tx:
                storage.sync_projects(tx, json.loads((root / 'config.json').read_text(encoding='utf-8')))
                tx.set_retry(name, 'selection', 0, failures=1, until=time.time() + 3600, reason=crossing)
                tx.set_backoff(name, failures=1, until=time.time() + 3600, reason=crossing)
                tx.set_notice(name, 'worker-error', 'gh failed: api_key=sentinel-NOTICE-278', at=time.time())
        finally:
            store.close()
        lifecycle.write_recovery_result(root / 'state', name, None, 'failed', 'failed: api_key=sentinel-RECOVERY-278')
        (root / 'state' / 'apply.json').write_text(json.dumps(
            {'schema': 1, 'status': 'failed', 'message': 'failed: api_key=sentinel-APPLY-278', 'at': 5}), encoding='utf-8')
        docs = {}
        for path in ('status', 'projects', f'projects/{name}/diagnostics', f'projects/{name}/recovery'):
            with self.subTest(path=path):
                status, _, raw = server.request('GET', f'/api/v1/{path}', headers=headers)
                self.assertEqual(status, 200, raw)
                self.assertNotIn(b'sentin', raw)
                self.assertIn(b'********', raw)
                docs[path] = json.loads(raw)
        self.assertEqual(docs['status']['apply']['record'],
                         {'schema': 1, 'status': 'failed', 'message': 'failed: api_key=********', 'at': 5})
        diag = docs[f'projects/{name}/diagnostics']
        self.assertEqual(diag['waiting']['task_retry']['key'], 'selection:0', 'only the failure text is redacted')
        self.assertIn('https://********', diag['waiting']['worker_backoff']['reason'])
        self.assertEqual(diag['progress']['newest_notice']['message'], 'gh failed: api_key=********')
        self.assertEqual(diag['recovery_request']['latest_result']['message'], 'failed: api_key=********')
        self.assertEqual(docs[f'projects/{name}/recovery']['result']['message'], 'failed: api_key=********')

    def test_onboarding_get_redacts_a_recorded_failure_that_carries_a_credential(self):
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        (root / 'state' / 'onboarding.json').write_text(json.dumps(
            {'schema': 1, 'status': 'failed', 'url': 'https://github.com/x/y', 'repo': None, 'at': 1.5,
             'message': 'gh failed: api_key=sentinel-ONBOARD-278'}), encoding='utf-8')
        status, _, raw = server.request('GET', '/api/v1/onboarding', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['record'], {'schema': 1, 'status': 'failed', 'url': 'https://github.com/x/y',
                                                     'repo': None, 'at': 1.5, 'message': 'gh failed: api_key=********'})

    def test_github_status_and_repository_and_project_reads_use_the_fake_gh(self):
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        status, _, raw = server.request('GET', '/api/v1/github', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertTrue(json.loads(raw)['ok'])
        status, _, raw = server.request('GET', '/api/v1/github/repositories', headers=headers)
        self.assertEqual(json.loads(raw)['repositories'][0]['repo'], 'example-owner/one')
        status, _, raw = server.request('GET', '/api/v1/github/projects?owner=example-owner', headers=headers)
        self.assertEqual(status, 200, raw)
        # Issue #326: gh counts the closed Project (4) in totalCount, so the list must be read with --closed to be complete.
        self.assertEqual([p['number'] for p in json.loads(raw)['projects']], [3, 5, 6])
        status, _, raw = server.request('GET', '/api/v1/github/projects?owner=bad%20owner', headers=headers)
        self.assertEqual(status, 422, raw)

    def test_github_connect_is_csrf_gated_and_a_token_refusal_is_409(self):
        root, server = self.fixture_install()
        headers, csrf = self.admin(root, server)
        (root / 'gh-signed-out').write_text('signed out', encoding='utf-8')
        self.assertEqual(server.request('POST', '/api/v1/github/connect', {}, headers=headers)[0], 403)
        status, _, raw = server.request('POST', '/api/v1/github/connect', {}, headers={**headers, 'X-CSRF-Token': csrf})
        self.assertEqual(status, 202, raw)
        attempt = json.loads(raw)['attempt_id']
        self.assertEqual(server.request('GET', f'/api/v1/github/connect/{attempt}', headers={})[0], 401)
        status, _, raw = server.request('GET', f'/api/v1/github/connect/{attempt}', headers=headers)
        self.assertEqual(status, 200, raw)
        # Mutations check the content type first (415), then CSRF (403): a DELETE without a token is refused either way.
        self.assertIn(server.request('DELETE', f'/api/v1/github/connect/{attempt}', headers=headers)[0], (403, 415))
        self.assertEqual(server.request('DELETE', f'/api/v1/github/connect/{attempt}', headers={**headers, 'Content-Type': 'application/json'})[0], 403)
        self.assertEqual(server.request('GET', '/api/v1/github/connect/unknownattempt', headers=headers)[0], 404)

    def test_backlog_releases_and_github_releases_routes_are_session_gated_and_404_unknown_projects(self):
        root, server = self.fixture_install()
        headers, _ = self.admin(root, server)
        self.assertEqual(server.request('GET', '/api/v1/releases', headers={})[0], 401)
        status, _, raw = server.request('GET', '/api/v1/releases', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertIn('releases', json.loads(raw))
        self.assertEqual(server.request('GET', '/api/v1/projects/no-such-project/backlog', headers=headers)[0], 404)
        self.assertEqual(server.request('GET', '/api/v1/projects/no-such-project/github-releases', headers=headers)[0], 404)


if __name__ == '__main__':
    unittest.main()
