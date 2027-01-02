#!/usr/bin/env python3
"""Management services for the optional web service (issue #119). Standard library only.

The web service runs FastAPI inside a private, hash-pinned venv (runtime/web-<sha12>/). Every security decision
lives here, stdlib only, so the system python3 and the tests can import it. web_app.py is a thin adapter.
"""
import argparse
import contextlib
import hashlib
import hmac
import http.client
import ipaddress
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import stat as stat_module
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import lifecycle

PROGRAM_ROOT = Path(__file__).resolve().parent
REQUIREMENTS = PROGRAM_ROOT / 'web-requirements.txt'
PIP_TIMEOUT = 900
VENV_TIMEOUT = 300
VERIFY_TIMEOUT = 60
WEB_CONFIG_KEYS = ('bind', 'port', 'trusted_proxies')
SESSION_COOKIE = 'autocontroller_session'
SESSION_IDLE_SECONDS = 8 * 3600
SESSION_ABSOLUTE_SECONDS = 7 * 24 * 3600
PASSWORD_MIN = 12
PASSWORD_MAX = 1024
SCRYPT_N = 2 ** 15
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_MAXMEM = 64 * 1024 * 1024
LOGIN_FAILURES = 5
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_LOCK_BASE_SECONDS = 60
LOGIN_LOCK_CAP_SECONDS = 15 * 60
# The global key bounds total guessing across all clients. It is much higher than the per-client limit, so one remote
# attacker rotating nothing but failures cannot lock the administrator out (per-client lockout still applies).
GLOBAL_THROTTLE_KEY = '*'
GLOBAL_LOGIN_FAILURES = 100
GLOBAL_LOGIN_WINDOW_SECONDS = 15 * 60
SECURITY_HEADERS = {
    # style-src allows inline styles only: Mantine injects <style> and style attributes at runtime. Scripts stay
    # 'self' (no inline or eval), and nothing is loaded from a remote origin (fonts are self-hosted).
    'Content-Security-Policy': "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; "
                               "base-uri 'none'",
    'X-Content-Type-Options': 'nosniff',
    'X-Frame-Options': 'DENY',
    'Referrer-Policy': 'same-origin',
}
_HOST_RE = re.compile(r'[A-Za-z0-9.-]{1,253}(:\d{1,5})?|\[[0-9A-Fa-f:.]{2,45}\](:\d{1,5})?')
_PIN_RE = re.compile(r'([A-Za-z0-9_.-]+)==([^\s\\]+)')


class ManagementError(Exception):
    """One clear refusal: the CLI prints it on stderr and exits nonzero.

    `detail` is the authored text the web layer may show. It defaults to the message; a raise site whose message
    embeds foreign text (OSError, sqlite3, JSON, subprocess, gh output) passes a clean `detail` and chains the original
    with `from exc`, so the web layer never reads str(exc)."""

    def __init__(self, message='', *, detail=None):
        super().__init__(message)
        self.detail = str(message) if detail is None else detail


class AuthError(ManagementError):
    """auth.json is unreadable or corrupt. Fail closed: no login and no setup until an operator intervenes."""


class SetupError(ManagementError):
    """Setup refused: an admin already exists, or the setup token is missing or wrong."""


class SetupTokenError(SetupError):
    """The setup token is missing or does not match. Counts as a failed attempt for the throttle."""


def fix_command(install_root: Path) -> str:
    return f'python3 {PROGRAM_ROOT / "management.py"} web-env install --target {install_root}'


# ---------------------------------------------------------------- web venv

def requirements_pins() -> dict:
    pins = {}
    for line in REQUIREMENTS.read_text(encoding='utf-8').splitlines():
        match = _PIN_RE.match(line)
        if match:
            pins[match.group(1)] = match.group(2)
    return pins


def web_venv_dir(install_root: Path) -> Path:
    digest = hashlib.sha256(REQUIREMENTS.read_bytes()).hexdigest()[:12]
    return install_root / 'runtime' / f'web-{digest}'


def python_of(venv: Path) -> Path:
    return venv / 'bin' / 'python'


def _run(argv: list, timeout: int, hint: str = ''):
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ManagementError(f'{argv[0]} failed: {exc}{hint}',
                              detail=f'{argv[0]} failed ({exc.__class__.__name__}){hint}') from exc
    if done.returncode != 0:
        tail = (done.stderr or done.stdout).strip()[-600:]
        raise ManagementError(f'{" ".join(argv[1:4])} exited {done.returncode}: {tail}{hint}')


# Checked in isolated mode (-I): only the venv's own fastapi and uvicorn may satisfy the check.
_VERIFY_CODE = (
    'import importlib.metadata as md, json, sys\n'
    'import fastapi, uvicorn\n'
    'for name, want in json.loads(sys.argv[1]).items():\n'
    '    got = md.version(name)\n'
    '    if got != want:\n'
    '        sys.exit(f"{name} {got} != pinned {want}")\n'
)


def verify_web_venv(venv: Path, install_root: Path):
    """Raise ManagementError (with the fix command) unless venv imports the pinned fastapi and uvicorn."""
    pins = {name: version for name, version in requirements_pins().items() if name in ('fastapi', 'uvicorn')}
    python = python_of(venv)
    if not python.is_file():
        raise ManagementError(f'web venv is missing: {venv}; fix: {fix_command(install_root)}')
    try:
        done = subprocess.run([str(python), '-I', '-c', _VERIFY_CODE, json.dumps(pins)],
                              capture_output=True, text=True, timeout=VERIFY_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ManagementError(f'web venv check failed: {exc}; fix: {fix_command(install_root)}',
                              detail=f'web venv check failed ({exc.__class__.__name__}); fix: '
                                     f'{fix_command(install_root)}') from exc
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip()[-300:] or 'no output'
        raise ManagementError(f'web venv {venv} does not match web-requirements.txt ({detail}); '
                              f'fix: {fix_command(install_root)}')


def install_web_venv(install_root: Path) -> Path:
    """Idempotent. Builds into a .stage-web-* sibling, verifies, then renames; failures leave nothing behind."""
    venv = web_venv_dir(install_root)
    try:
        verify_web_venv(venv, install_root)
        return venv
    except ManagementError:
        pass
    runtime = venv.parent
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix='.stage-web-', dir=runtime))
    try:
        _run([sys.executable, '-m', 'venv', str(stage)], VENV_TIMEOUT,
             hint='; on Debian/Ubuntu install python3-venv (apt-get install python3-venv)')
        _run([str(python_of(stage)), '-m', 'pip', 'install', '--isolated', '--no-deps', '--require-hashes',
              '--only-binary=:all:', '--no-cache-dir', '--disable-pip-version-check',
              '-r', str(REQUIREMENTS)], PIP_TIMEOUT)
        verify_web_venv(stage, install_root)
        # A venv that failed verification is replaced; a stale directory must not block the rename.
        if venv.is_dir() and not venv.is_symlink():
            shutil.rmtree(venv)
        os.rename(stage, venv)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return venv


# ---------------------------------------------------------------- config

def web_defaults() -> dict:
    return {'bind': '0.0.0.0', 'port': 8790, 'trusted_proxies': []}


def validate_web_config(web) -> dict:
    """The one rule for the `web` section of config.json. None (absent) means the defaults."""
    if web is None:
        return web_defaults()
    if not isinstance(web, dict):
        raise ManagementError('web must be an object')
    unknown = sorted(set(web) - set(WEB_CONFIG_KEYS))
    if unknown:
        raise ManagementError(f'web has unknown keys: {", ".join(unknown)}')
    out = {**web_defaults(), **web}
    if not isinstance(out['bind'], str):
        raise ManagementError('web.bind must be an IP address literal')
    try:
        ipaddress.ip_address(out['bind'])
    except ValueError as exc:
        raise ManagementError('web.bind must be an IP address literal') from exc
    port = out['port']
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ManagementError('web.port must be an integer 1-65535')
    proxies = out['trusted_proxies']
    if not isinstance(proxies, list) or not all(isinstance(item, str) for item in proxies):
        raise ManagementError('web.trusted_proxies must be a list of IP or CIDR strings')
    try:
        for item in proxies:
            ipaddress.ip_network(item, strict=False)
    except ValueError as exc:
        raise ManagementError(f'web.trusted_proxies has an invalid entry: {exc}',
                              detail='web.trusted_proxies has an invalid entry; use IP or CIDR strings') from exc
    return out


def load_web_config(install_root: Path) -> dict:
    """Only the `web` section of config.json is read by the web service. Missing file means defaults."""
    path = install_root / 'config.json'
    try:
        raw = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return validate_web_config(None)
    except OSError as exc:
        raise ManagementError(f'cannot read {path}: {exc}',
                              detail=f'{path.name} cannot be read; fix the file by hand, then restart the web service') from exc
    try:
        config = json.loads(raw)
    except ValueError as exc:
        raise ManagementError(f'{path} is not valid JSON: {exc}',
                              detail=f'{path.name} is not valid JSON; fix the file by hand, then restart the web service') from exc
    if not isinstance(config, dict):
        raise ManagementError(f'{path} must contain a JSON object',
                              detail=f'{path.name} must contain a JSON object; fix the file by hand, then restart the web service')
    return validate_web_config(config.get('web'))


# ---------------------------------------------------------------- proxy resolution (pure)

class ProxyHeaderError(ManagementError):
    """Forwarded headers from a trusted proxy are malformed: the request is refused, not guessed."""


def is_trusted(address: str, trusted) -> bool:
    try:
        addr = ipaddress.ip_address(address)
    except ValueError:
        return False
    return any(addr in network for network in trusted)


def resolve_request(peer: str, headers: dict, trusted) -> tuple:
    """(client_ip, scheme, host) for one request. Forwarded headers count only when the direct peer is trusted.

    headers: lowercase header names. trusted: ip_network objects. X-Forwarded-For is walked right to left and the
    first untrusted hop is the client; if every hop is trusted the direct peer is used.
    """
    host = headers.get('host', '')
    if not is_trusted(peer, trusted):
        return peer, 'http', host
    client = peer
    forwarded_for = headers.get('x-forwarded-for')
    if forwarded_for is not None:
        for hop in reversed([item.strip() for item in forwarded_for.split(',')]):
            try:
                hop_addr = str(ipaddress.ip_address(hop))
            except ValueError as exc:
                raise ProxyHeaderError('invalid X-Forwarded-For entry') from exc
            if not is_trusted(hop_addr, trusted):
                client = hop_addr
                break
    scheme = 'http'
    proto = headers.get('x-forwarded-proto')
    if proto is not None:
        scheme = proto.strip().lower()
        if scheme not in ('http', 'https'):
            raise ProxyHeaderError('invalid X-Forwarded-Proto')
    forwarded_host = headers.get('x-forwarded-host')
    if forwarded_host is not None:
        forwarded_host = forwarded_host.strip()
        if not _HOST_RE.fullmatch(forwarded_host):
            raise ProxyHeaderError('invalid X-Forwarded-Host')
        host = forwarded_host
    return client, scheme, host


# ---------------------------------------------------------------- admin auth store

def _now() -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


# X2: each scrypt call uses about 32 MiB, and the sync login/setup/password handlers run on a 40-thread pool. Without
# a bound, concurrent unauthenticated requests could hold about 1.3 GiB at once. Two concurrent derivations keep the
# peak near 64 MiB; a request waits for a slot rather than failing.
SCRYPT_CONCURRENCY = 2
_SCRYPT_SLOTS = threading.BoundedSemaphore(SCRYPT_CONCURRENCY)


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
    with _SCRYPT_SLOTS:
        return hashlib.scrypt(password.encode('utf-8'), salt=salt, n=n, r=r, p=p, maxmem=SCRYPT_MAXMEM, dklen=dklen)


def validate_password(password) -> str:
    if not isinstance(password, str) or not PASSWORD_MIN <= len(password) <= PASSWORD_MAX:
        raise ManagementError(f'password must be {PASSWORD_MIN}-{PASSWORD_MAX} characters')
    return password


def hash_password(password: str) -> dict:
    salt = secrets.token_bytes(16)
    return {'alg': 'scrypt', 'n': SCRYPT_N, 'r': SCRYPT_R, 'p': SCRYPT_P, 'salt': salt.hex(),
            'hash': _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P, 32).hex()}


def check_password(password: str, record: dict) -> bool:
    """Constant-time comparison. A malformed record is a corrupt store and raises AuthError."""
    try:
        if record.get('alg') != 'scrypt':
            raise ValueError('unknown algorithm')
        salt = bytes.fromhex(record['salt'])
        want = bytes.fromhex(record['hash'])
        got = _scrypt(password, salt, int(record['n']), int(record['r']), int(record['p']), len(want))
    except (KeyError, TypeError, ValueError) as exc:
        raise AuthError('auth.json password record is corrupt', detail='auth.json password record is corrupt') from exc
    if not isinstance(password, str) or len(password) > PASSWORD_MAX:
        return False
    return hmac.compare_digest(got, want)


def web_state_dir(install_root: Path) -> Path:
    return install_root / 'state' / 'web'


def _write_private(path: Path, text: str, *, exclusive: bool = False):
    """Atomic 0600 write (mkstemp creates the temporary file 0600). exclusive=True raises FileExistsError if present."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        if exclusive:
            os.link(tmp, path)
        else:
            os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def read_auth(state: Path):
    """The auth document, None when no admin exists. Corrupt or unreadable data raises AuthError (fail closed)."""
    path = state / 'auth.json'
    try:
        raw = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise AuthError(f'{path} is unreadable: {exc}',
                        detail=f'auth.json is unreadable ({exc.__class__.__name__}); restore it, or to reset the '
                               'password, delete it and restart the web service') from exc
    corrupt = AuthError(f'{path} is corrupt: login and setup are refused; restore it, or to reset the password '
                        'delete it and restart the web service',
                        detail='auth.json is corrupt: login and setup are refused; restore it, or to reset the '
                               'password, delete it and restart the web service')
    try:
        doc = json.loads(raw)
    except ValueError as exc:
        raise corrupt from exc
    if not isinstance(doc, dict) or doc.get('schema') != 1 or not isinstance(doc.get('password'), dict):
        raise corrupt
    return doc


def ensure_setup_token(state: Path):
    """Creates the one-time setup token when no admin exists. Returns its path (never the value), or None."""
    if read_auth(state) is not None:
        return None
    path = state / 'setup-token'
    if not path.exists():
        try:
            _write_private(path, secrets.token_urlsafe(24) + '\n', exclusive=True)
        except FileExistsError:
            pass
    return path


def create_admin(state: Path, password: str, token: str):
    """Setup: the one-time token must match; auth.json is created exclusively, then the token is deleted."""
    if read_auth(state) is not None:
        raise SetupError('an admin already exists')
    token_path = state / 'setup-token'
    try:
        stored = token_path.read_text(encoding='utf-8').strip()
    except FileNotFoundError:
        raise SetupTokenError('no setup token is pending; restart the web service to generate one') from None
    if not stored:
        # An empty token file must never match an empty submitted token.
        raise SetupTokenError('the stored setup token is empty; restart the web service to generate one')
    if not hmac.compare_digest(stored.encode('utf-8'), str(token).encode('utf-8')):
        raise SetupTokenError('invalid setup token')
    doc = {'schema': 1, 'password': hash_password(validate_password(password)), 'changed_at': _now()}
    try:
        _write_private(state / 'auth.json', json.dumps(doc, sort_keys=True) + '\n', exclusive=True)
    except FileExistsError:
        raise SetupError('an admin already exists') from None
    token_path.unlink(missing_ok=True)


def verify_login(state: Path, password: str) -> bool:
    doc = read_auth(state)
    if doc is None:
        return False
    return check_password(password, doc['password'])


def change_password(state: Path, current: str, new: str) -> bool:
    """Returns False on a wrong current password. The caller then revokes the other sessions."""
    doc = read_auth(state)
    if doc is None or not check_password(current, doc['password']):
        return False
    doc['password'] = hash_password(validate_password(new))
    doc['changed_at'] = _now()
    _write_private(state / 'auth.json', json.dumps(doc, sort_keys=True) + '\n')
    return True


# ---------------------------------------------------------------- login throttle (in memory)

class LoginThrottle:
    """Failed logins per key (resolved client IP, and one global key). Not persisted: a restart resets it."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._failures = {}
        self._locked_until = {}
        # Requests run in a threadpool (B4): the check-then-update sequences must not interleave.
        self._lock = threading.Lock()

    def retry_after(self, key: str) -> int:
        """Seconds until the key may try again, 0 when allowed."""
        with self._lock:
            remaining = self._locked_until.get(key, 0.0) - self._clock()
        return math.ceil(remaining) if remaining > 0 else 0

    def failure(self, key: str):
        with self._lock:
            now = self._clock()
            if key == GLOBAL_THROTTLE_KEY:
                limit, window = GLOBAL_LOGIN_FAILURES, GLOBAL_LOGIN_WINDOW_SECONDS
            else:
                limit, window = LOGIN_FAILURES, LOGIN_WINDOW_SECONDS
            times = [t for t in self._failures.get(key, []) if now - t < window]
            times.append(now)
            self._failures[key] = times
            if len(times) >= limit:
                if key == GLOBAL_THROTTLE_KEY:
                    # The global key is a fixed ceiling, not an escalating lockout for everyone.
                    delay = LOGIN_LOCK_BASE_SECONDS
                else:
                    delay = min(LOGIN_LOCK_CAP_SECONDS, LOGIN_LOCK_BASE_SECONDS * 2 ** (len(times) - limit))
                self._locked_until[key] = now + delay

    def success(self, key: str):
        # A successful login clears only the client's own key. The global key is a ceiling that expires by window.
        if key == GLOBAL_THROTTLE_KEY:
            return
        with self._lock:
            self._failures.pop(key, None)
            self._locked_until.pop(key, None)


# ---------------------------------------------------------------- sessions (in memory)

def _digest(token: str) -> str:
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


class SessionStore:
    """Server-side sessions keyed by sha256(token). A web restart drops them (documented)."""

    def __init__(self, clock=time.time):
        self._clock = clock
        self._sessions = {}
        self._lock = threading.Lock()

    def create(self) -> tuple:
        """(token, csrf_token). The token goes only into the HttpOnly cookie."""
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        with self._lock:
            now = self._clock()
            self._sessions[_digest(token)] = {'created': now, 'last_seen': now, 'csrf': csrf}
        return token, csrf

    def get(self, token):
        if not token:
            return None
        key = _digest(token)
        with self._lock:
            session = self._sessions.get(key)
            if session is None:
                return None
            now = self._clock()
            if now - session['last_seen'] > SESSION_IDLE_SECONDS or now - session['created'] > SESSION_ABSOLUTE_SECONDS:
                self._sessions.pop(key, None)
                return None
            session['last_seen'] = now
            return session

    def alive(self, token) -> bool:
        """True while the session still exists and is inside both lifetimes. Used by the event stream each loop.

        Read-only with respect to activity: it never updates last_seen, so an open stream cannot keep an idle
        session alive past SESSION_IDLE_SECONDS. An expired session is removed, as in get()."""
        if not token:
            return False
        key = _digest(token)
        with self._lock:
            session = self._sessions.get(key)
            if session is None:
                return False
            now = self._clock()
            if now - session['last_seen'] > SESSION_IDLE_SECONDS or now - session['created'] > SESSION_ABSOLUTE_SECONDS:
                self._sessions.pop(key, None)
                return False
            return True

    def delete(self, token: str):
        with self._lock:
            self._sessions.pop(_digest(token), None)

    def revoke_others(self, keep_token: str):
        keep = _digest(keep_token)
        with self._lock:
            for key in [key for key in self._sessions if key != keep]:
                del self._sessions[key]


# ---------------------------------------------------------------- read-only status (slice B)
# Every function below reads the install root only. lifecycle, storage and managed_runtime are imported lazily so
# this module stays cheap to import (the system python3 and the auth tests import it).

UNIT_CONTROLLER = 'autocontroller.service'
UNIT_RUNTIME = 'autocontroller-runtime.service'
UNIT_WEB = 'autocontroller-web.service'
UNIT_TIMEOUT = 10
RUNTIME_TIMEOUT = 5
LOG_TAIL_BYTES = 256 * 1024
# Bytes read before a cut window, only to learn whether a PEM block is open at its start (never returned).
LOG_LOOKBACK_BYTES = 64 * 1024
_LOG_TRUNCATED = b'[... log window truncated; no complete line available ...]\n'
LOG_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}')


def _json_file(path: Path):
    """A parsed JSON object from a regular, non-symlink file; None for anything else (never raises)."""
    import managed_runtime
    return managed_runtime.read_json_object(path)


def unit_state(unit: str, timeout: float = UNIT_TIMEOUT) -> dict | None:
    """lifecycle.unit_state with a bounded wait. None when it cannot be read (the caller reports unknown, never stopped)."""
    import lifecycle
    try:
        return lifecycle.unit_state(unit, timeout=timeout)
    except lifecycle.LifecycleError:
        return None


def pending_changes(current_config_sha256: str | None, roles_now: str | None,
                    controller_marker: dict | None, runtime_record: dict | None,
                    providers_now: str | None, providers_loaded: dict | None) -> dict:
    """pending.config / pending.roles / pending.providers as true, false or 'unknown' (never guessed).

    config: the running controller loaded a config whose digest differs from the file now. Unknown when the
    controller is running but its marker has no digest (an older controller), or the file cannot be read.
    roles: the runtime is live and its served roles digest differs from the database now. Unknown when the
    runtime record has no digest or the database could not be read.
    providers: see pending_providers.
    """
    if current_config_sha256 is None:
        config = 'unknown'
    elif controller_marker is None:
        config = False
    else:
        loaded = controller_marker.get('config_sha256')
        config = 'unknown' if not isinstance(loaded, str) else loaded != current_config_sha256
    if runtime_record is None:
        roles = False
    else:
        served = runtime_record.get('roles_sha256')
        roles = 'unknown' if not isinstance(served, str) or roles_now is None else served != roles_now
    return {'config': config, 'roles': roles,
            'providers': pending_providers(providers_now, runtime_record, providers_loaded)}


def pending_providers(providers_now: str | None, runtime_record: dict | None, providers_loaded: dict | None):
    """pending.providers, owned by managed_runtime (the controller's rule too); see managed_runtime.pending_providers."""
    import managed_runtime
    return managed_runtime.pending_providers(providers_now, runtime_record, providers_loaded)


def config_digest(install_root: Path) -> str | None:
    try:
        return hashlib.sha256((install_root / 'config.json').read_bytes()).hexdigest()
    except OSError:
        return None


def roles_digest(install_root: Path) -> str | None:
    """sha256 of the canonical role rows serve reads (managed_runtime's digest over the same path rule)."""
    import managed_runtime
    import storage
    try:
        rows = storage.read_role_models(storage.role_db_path(os.environ, install_root))
    except Exception:
        return None
    return managed_runtime.served_roles_digest(install_root, rows)


def _runtime_record(install_root: Path) -> dict | None:
    """The live managed server record, or None. Liveness is managed_runtime's own rule (pid + start ticks)."""
    import managed_runtime
    try:
        return managed_runtime.live_server_record(install_root)
    except managed_runtime.ManagedRuntimeError:
        return None


# A heartbeat older than this means the controller loop is not progressing. The loop's waits are constants, not measured
# bounds: Engram recovery waits RECOVERY_DELAY_SECONDS between RECOVERY_ATTEMPTS checks, and each request waits up to
# REQUEST_TIMEOUT_SECONDS (memory.py); the shared quota tick is throttled to QUOTA_POLL_SECONDS (controller_base.py).
# The threshold is a judgement with margin above those waits, not a proven bound.
CONTROLLER_HEARTBEAT_STALE_SECONDS = 300
RESTART_NOTICE_SECONDS = 24 * 3600
# How long an apply record may say it is in progress (applying) or still starting (applied) before the web UI stops
# waiting. Worst valid Apply of a running controller (onboarding._apply_under_lock, lifecycle_service defaults:
# health_seconds 30, ready_timeout 180). Each systemctl call has its own timeout (120 s), --check 300 s:
#   stop: unit_state 120 + controller stop 120 + runtime stop 120            = 360 s
#   start: runtime start 120 + controller start 120                          = 240 s
#   healthy: --check 300 + unit_state 120                                    = 420 s
#   readiness: polls until max(30, 180) = 180 s, a last poll may add 1 + 120 = ~301 s
# Total about 1,321 s. `applying` is 1,500 s: that covers the sum with margin for slower systemd. The one path with no
# total bound is the py_compile fallback of --check (120 s per file, zero enabled projects).
# `applied` is written after the controller's readiness was observed; 300 s covers only the runtime's own readiness,
# which verified() does not wait for.
APPLY_WAIT_SECONDS = {'applying': 1500, 'applied': 300}
APPLY_EXPIRED_SECONDS = 3600


def _apply_wait(record: dict | None, now: float) -> str | None:
    """'pending' while an apply record is inside its wait bound, 'expired' for a recent one past it, else None.

    Computed here with the server clock from the record's `at`, so the web needs no clock of its own and a reload keeps
    the same bound. A missing, malformed, future or old record, or a failed one, has no wait (None).
    """
    if not isinstance(record, dict) or record.get('status') not in APPLY_WAIT_SECONDS:
        return None
    at = record.get('at')
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        return None
    age = now - at
    if age < 0:
        return None
    if age <= APPLY_WAIT_SECONDS[record['status']]:
        return 'pending'
    return 'expired' if age <= APPLY_EXPIRED_SECONDS else None


def _health(value: bool | None) -> str:
    """healthy / unhealthy / unknown: missing or unreadable evidence is never healthy."""
    return 'unknown' if value is None else 'healthy' if value else 'unhealthy'


def _controller_health(install_root: Path) -> str:
    """Healthy only when the controller process is live and its heartbeat (ready.json mtime) is fresh.

    The clock is read after the stat: the controller may touch the heartbeat during these reads, and a clock read before
    them would make a fresh heartbeat look like the future (a negative age, which is unknown, not healthy).
    """
    import lifecycle
    if not lifecycle.controller_running(install_root):
        return 'unknown'  # not running: no live evidence either way; the unit state carries that
    try:
        mtime = (install_root / 'state' / 'ready.json').stat().st_mtime
    except OSError:
        return 'unknown'
    age = time.time() - mtime
    return _health(age <= CONTROLLER_HEARTBEAT_STALE_SECONDS) if age >= 0 else 'unknown'


def _runtime_health(install_root: Path, record: dict | None) -> str:
    """Healthy only when the live server record is present AND its /api/info answers within the short probe timeout."""
    if record is None:
        return 'unknown'
    try:
        runtime_probe(install_root, timeout=RUNTIME_PROBE_TIMEOUT)
    except ManagementError:
        return 'unhealthy'
    return 'healthy'


# Per socket read, not a strict overall limit: a runtime that trickles bytes can run longer.
RUNTIME_PROBE_TIMEOUT = 2


def _runtime_restart(install_root: Path, restarts, now: float) -> dict | None:
    """The runtime's automatic restart within RESTART_NOTICE_SECONDS, from its activation time; None on any doubt."""
    if not isinstance(restarts, int) or isinstance(restarts, bool) or restarts <= 0:
        return None
    import lifecycle
    try:
        activated = lifecycle.activation_time(UNIT_RUNTIME)
    except lifecycle.LifecycleError:
        return None
    if activated is None:
        return None
    age = now - activated
    if age < 0 or age > RESTART_NOTICE_SECONDS:
        return None
    return {'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(activated)), 'restarts': restarts}


def _controller_marker(install_root: Path) -> dict | None:
    """ready.json while lifecycle says the controller it names is live (pid + start ticks), else None."""
    import lifecycle
    return _json_file(install_root / 'state' / 'ready.json') if lifecycle.controller_running(install_root) else None


def status(install_root: Path, now: float | None = None, probe_deadline: float | None = None) -> dict:
    """GET status: install version, controller/runtime/web unit state, pending changes, project summary.

    Reads only; a missing or unreadable piece is reported as unknown or null. Reuses lifecycle's project and drain
    views (no new state machine).
    """
    import managed_runtime
    import lifecycle
    import storage
    controller = _controller_marker(install_root)
    runtime = _runtime_record(install_root)
    units = {'controller': unit_state(UNIT_CONTROLLER), 'runtime': unit_state(UNIT_RUNTIME),
             'apply': unit_state(f'{APPLY_UNIT}.service')}
    pending = pending_changes(config_digest(install_root), roles_digest(install_root),
                              controller, runtime, _providers_now(install_root),
                              _json_file(install_root / 'state' / managed_runtime.PROVIDERS_LOADED))
    # A failed apply records its raw failure text, so the record is redacted at this read boundary.
    apply_record = _scrub_value(_json_file(install_root / 'state' / 'apply.json'), _runtime_secrets(install_root))
    # Read after the record: one written during the reads above would otherwise look like the future and get no wait.
    now = time.time() if now is None else now
    summary = {}
    # One overall time budget for every project's activity probe in this read; it is not multiplied per project.
    # The troubleshooting document passes its own deadline so its sections share one budget.
    deadline = probe_deadline if probe_deadline is not None else time.monotonic() + lifecycle.STATUS_PROBE_SECONDS
    for project in projects(install_root, now, deadline):
        summary[project['name']] = project['state']
    return {
        'version': _text(lifecycle.installed_version(install_root)) or 'unknown',
        'controller': {'running': lifecycle.controller_running(install_root),
                       'health': _controller_health(install_root),
                       'unit': _unit_summary(units['controller'])},
        'runtime': {'live': runtime is not None, 'health': _runtime_health(install_root, runtime),
                    'last_restart': _runtime_restart(install_root, (units['runtime'] or {}).get('NRestarts'), now),
                    'unit': _unit_summary(units['runtime'])},
        'web': {'unit': _unit_summary(unit_state(UNIT_WEB))},
        'drain': {'requested': (install_root / 'state' / 'drain.request').exists()},
        'pending': pending,
        'apply': {'record': apply_record, 'unit': _unit_summary(units['apply']),
                  'wait': _apply_wait(apply_record, now)},
        'projects': summary,
        # One explicit database state (#301): a pending migration is not a corrupt database, and says what to do.
        'database': {'state': lifecycle.database_state(install_root / 'state' / storage.DB_NAME)},
    }


def _text(value) -> str | None:
    """A value from an unvalidated file, kept only when it is a string (anything else reads as unknown/null)."""
    return value if isinstance(value, str) else None


def _unit_summary(values: dict | None) -> dict:
    if values is None:
        return {'state': 'unknown'}
    return {'state': values['ActiveState'], 'sub': values['SubState'], 'restarts': values['NRestarts']}


def projects(install_root: Path, now: float | None = None, deadline: float | None = None,
             sessions: bool = False) -> list[dict]:
    """Configured projects with the derived lifecycle state (lifecycle.project_state).

    An unreadable database, or a schema older than the reader gate (#301: pending migration), lists each project as
    unknown rather than failing or returning an empty list. A readable older schema shows its real states.

    `deadline` is one monotonic instant for every project's activity probe in this read (see lifecycle.status_state).
    Without one, this call gets its own single budget, still shared by all its projects.
    `sessions` enables the runtime session evidence of each pending marker. Only GET projects asks
    for it: status() and the troubleshooting document keep it off, so they make no runtime activity read.
    """
    import lifecycle
    import storage
    now = time.time() if now is None else now
    if deadline is None:
        deadline = time.monotonic() + lifecycle.STATUS_PROBE_SECONDS
    doc = _json_file(install_root / 'config.json')
    entries = doc.get('projects') if isinstance(doc, dict) else None
    if not isinstance(entries, list):
        return []
    store, _problem = lifecycle._open_status_store(install_root / 'state' / storage.DB_NAME)
    scrub = _failure_scrub(install_root)
    quota_blocked = lifecycle._quota_blocked(store) if store is not None else False
    drain = _drain_requested(install_root)
    out = []
    try:
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get('name'), str):
                continue
            name = entry['name']
            disabled = not entry.get('enabled', True)
            if disabled:
                state = 'DISABLED'
            elif store is None:
                state = 'unknown'
            else:
                state = lifecycle.status_state(lifecycle._project_views(store, name), install_root,
                                               quota_blocked=quota_blocked, now=now, scrub=scrub, deadline=deadline)
            task = _store_read(store, 'load_checkpoint', name) if store is not None and not disabled else None
            release = _store_read(store, 'load_release', name) if store is not None else None
            activity = _project_activity_view(store, install_root, name, task, now, drain, scrub,
                                              deadline if sessions else None) if store is not None and not disabled else None
            out.append({'name': name, 'repo': _text(entry.get('repo')), 'enabled': not disabled, 'state': state,
                        'task': _task_view(task) if task else None,
                        'release': _release_summary(release) if release else None,
                        'activity': activity})
    finally:
        if store is not None:
            store.close()
    return out


def _resolved_name(install_root: Path, name: str) -> str:
    """The configured project's name, or NotFound (404). Only the lookup is mapped; other failures stay as they are."""
    import lifecycle
    try:
        return lifecycle.resolve_project(install_root, name)['name']
    except lifecycle.LifecycleError as exc:
        raise NotFound(str(exc), detail=public_text(exc, 'no such project')) from exc


def project_diagnostics(install_root: Path, name: str, now: float | None = None, deadline: float | None = None) -> dict:
    """lifecycle.project_diagnostics (read-only). Unknown project => NotFound (404). `deadline`: see lifecycle.status_state."""
    import lifecycle
    _resolved_name(install_root, name)
    try:
        return lifecycle.project_diagnostics(install_root, name, now, scrub=_failure_scrub(install_root), deadline=deadline)
    except lifecycle.LifecycleError as exc:
        raise _refusal(exc) from exc


class NotFound(ManagementError):
    """Unknown project or resource: the adapter answers 404."""


class LifecycleRefusal(ManagementError):
    """A lifecycle refusal (LifecycleError from lifecycle.py): the adapter answers 409 with the message."""


def _refusal(exc):
    """A lifecycle refusal for the web: its public text (see public_text), never its raw cause chain."""
    return LifecycleRefusal(str(exc), detail=public_text(exc, 'the operation was refused; see the service log'))


def _authored_classes() -> tuple:
    """The lower-layer classes whose own message is authored text. Anything else (OSError, sqlite3, gh output, a
    ValueError, a bare class from elsewhere) is never shown: GhCommandFailed carries gh's stderr with no cause."""
    import controller_base
    import managed_runtime
    return (lifecycle.LifecycleError, managed_runtime.ManagedRuntimeError, controller_base.ControllerError)


def public_text(exc: BaseException, fallback: str) -> str:
    """Public text for a lower-layer refusal. Fails closed, in this order:
    1. an explicit `public` attribute wins (any class that sets one);
    2. the exception's own message, scrubbed, only for an authored class (_authored_classes), only when it has no
       cause and no unsuppressed context, and only when it is not GhCommandFailed (gh stderr, no cause);
    3. the caller's fixed fallback."""
    import controller_base
    explicit = getattr(exc, 'public', None)
    if isinstance(explicit, str) and explicit:
        return explicit
    if isinstance(exc, controller_base.GhCommandFailed) or not isinstance(exc, _authored_classes()):
        return fallback
    if exc.__cause__ is None and (exc.__context__ is None or exc.__suppress_context__):
        text = _redact_text(str(exc), (), limit=500)
        if text:
            return text
    return fallback


def engram(install_root: Path) -> dict:
    """lifecycle.engram_diagnostics with the controller unit state (None when unreadable). Never starts Engram.

    The controller unit is the one lifecycle's engram_expected reads (a clean controller stop is not an Engram fault).
    The document is scrubbed here, once, with the runtime secrets: the recorded failure text is written unredacted by
    memory.Runtime.record, and this route is a managed diagnostic surface (issue #125).
    """
    import lifecycle
    try:
        doc = lifecycle.engram_diagnostics(install_root, unit=unit_state(UNIT_CONTROLLER))
    except (lifecycle.LifecycleError, OSError) as exc:
        raise _refusal(exc) from exc
    # `phase` is copied from the health file, which lifecycle does not type-check: a non-string reads as unknown.
    doc = {**doc, 'phase': _text(doc.get('phase'))}
    return _scrub_value(doc, _runtime_secrets(install_root))


class MemoryUnavailable(ManagementError):
    """The memory store or Engram cannot serve the request now: the adapter answers 503 memory_unavailable."""


class MemoryConflict(ManagementError):
    """The learning changed since it was loaded, or Engram refused the write as a conflict: the adapter answers 409."""


def _memory_scope(scope: str) -> str:
    import memory
    if not memory.valid_scope(scope):
        raise NotFound('unknown memory scope')
    return scope


def _memory_call(fn, *args, **kwargs):
    """Run one memory operation and map its failures. Engram's 4xx answers stay refusals; outages and integrity
    failures fail closed as memory_unavailable. Nothing here starts Engram or writes outside the memory layer."""
    import memory
    try:
        return fn(*args, **kwargs)
    except memory.Refused as exc:
        if exc.status == 404:
            raise NotFound('no such learning in this scope') from exc
        if exc.status == 409:
            raise MemoryConflict('learning changed since it was loaded; reload and retry') from exc
        # Engram's 4xx text is not shown: the status and a fixed, actionable message are.
        raise ManagementError(f'Engram refused the memory request (HTTP {exc.status})',
                              detail=f'Engram refused the memory request (HTTP {exc.status}); check the request and retry') \
            from exc
    except memory.StoreUnavailable as exc:
        # Every StoreUnavailable message in memory.py is authored and actionable (it names the file or the command), so
        # it is public as written; the cause chain is not.
        raise MemoryUnavailable(str(exc), detail=str(exc)) from exc
    except memory.MemoryError as exc:
        raise MemoryUnavailable('Engram is unavailable or refused the memory request',
                                detail='Engram is unavailable or refused the memory request; retry later') from exc


def _memory_validation(exc: ValueError) -> ManagementError:
    """A 422 for a memory call's ValueError. Only memory.InvalidRequest (authored validation text) is shown; any other
    ValueError (for example a JSON or Unicode decoding error) keeps its 422 with a fixed message."""
    import memory
    if isinstance(exc, memory.InvalidRequest):
        return ManagementError(str(exc), detail=str(exc))
    # The message names the class so it differs from the public detail: the service log keeps the cause, the body does not.
    return ManagementError(f'memory request rejected ({exc.__class__.__name__})',
                           detail='the request could not be processed')


def _scope_labels(install_root: Path) -> dict:
    """scope id -> {repo, removed} for every repository in config.json and controller.db (removed projects included).
    Read-only; an unreadable config or database leaves the labels unknown rather than failing the page."""
    import memory
    import storage
    labels: dict = {}
    doc = _json_file(install_root / 'config.json')
    for entry in (doc.get('projects') if isinstance(doc, dict) else None) or []:
        if isinstance(entry, dict) and isinstance(entry.get('repo'), str):
            labels.setdefault(memory.scope(entry['repo']), {'repo': entry['repo'], 'removed': False})
    try:
        store = storage.Store(install_root / 'state' / storage.DB_NAME, readonly=True)
        try:
            for row in store.load_projects():
                if isinstance(row.get('repo'), str):
                    labels.setdefault(memory.scope(row['repo']),
                                      {'repo': row['repo'], 'removed': row.get('removed_at') is not None})
        finally:
            store.close()
    except (storage.StorageError, sqlite3.Error):
        pass
    return labels


def _scope_views(labels: dict, scopes: list) -> list[dict]:
    import memory
    views = []
    for scope in scopes:
        if scope == memory.SHARED:
            views.append({'id': scope, 'label': 'shared', 'repo': None, 'removed': False})
            continue
        known = labels.get(scope)
        views.append({'id': scope, 'label': known['repo'] if known else 'unknown repository',
                      'repo': known['repo'] if known else None, 'removed': known['removed'] if known else False})
    return views


def memory_browse(install_root: Path, *, scope=None, status=None, q=None, page=1, page_size=25) -> dict:
    """One page of knowledge records (read-only). `scope` None means every present scope."""
    import memory
    if scope is not None:
        scope = _memory_scope(scope)
    try:
        result = _memory_call(memory.browse, install_root / 'state', scope=scope, status=status, query=q,
                              page=page, page_size=page_size)
    except ValueError as exc:
        raise _memory_validation(exc) from exc
    labels = _scope_labels(install_root)
    by_scope = {view['id']: view['label'] for view in _scope_views(labels, result['scopes'])}
    for item in result['items']:
        item['repo'] = by_scope[item['scope']]
    result['scopes'] = _scope_views(labels, result['scopes'])
    return result


def memory_detail(install_root: Path, scope: str, ident: int) -> dict:
    import memory
    scope = _memory_scope(scope)
    try:
        found = _memory_call(memory.detail, install_root / 'state', scope, ident)
    except ValueError as exc:
        raise _memory_validation(exc) from exc
    if found is None:
        raise NotFound('no such learning in this scope')
    return found


def memory_update(install_root: Path, scope: str, ident: int, body: dict) -> dict:
    import memory
    scope = _memory_scope(scope)
    try:
        return _memory_call(memory.update, install_root / 'state', scope, ident, body)
    except ValueError as exc:
        raise _memory_validation(exc) from exc


def memory_delete(install_root: Path, scope: str, ident: int, revision: int) -> dict:
    import memory
    scope = _memory_scope(scope)
    try:
        return _memory_call(memory.delete, install_root / 'state', scope, ident, revision)
    except ValueError as exc:
        raise _memory_validation(exc) from exc


def _log_folder(install_root: Path, name: str) -> Path | None:
    """state/projects/<canonical name>/logs, or None when the project or its folders are symlinks or missing."""
    canonical = _resolved_name(install_root, name)
    base = install_root / 'state' / 'projects'
    project = base / canonical
    folder = project / 'logs'
    if any(part.is_symlink() for part in (base, project, folder)) or not folder.is_dir():
        return None
    return folder


def project_logs(install_root: Path, name: str) -> list[dict]:
    """Cycle log names, sizes and mtimes from state/projects/<name>/logs (regular files only, no symlinks)."""
    folder = _log_folder(install_root, name)
    if folder is None:
        return []
    out = []
    for entry in sorted(folder.iterdir()):
        if not LOG_NAME.fullmatch(entry.name) or entry.is_symlink() or not entry.is_file():
            continue
        info = entry.stat()
        out.append({'name': entry.name, 'size': info.st_size, 'mtime': int(info.st_mtime)})
    return out


def project_log_tail(install_root: Path, name: str, file_name: str) -> bytes:
    """The last LOG_TAIL_BYTES of one cycle log. Strict name, no symlinks, regular files only; else NotFound."""
    if not LOG_NAME.fullmatch(file_name):
        raise NotFound('no such log')
    folder = _log_folder(install_root, name)
    if folder is None:
        raise NotFound('no such log')
    path = folder / file_name
    if path.is_symlink() or not path.is_file():
        raise NotFound('no such log')
    # O_NOFOLLOW closes the race where the entry is swapped for a symlink after the check above; fstat confirms the
    # opened object is a regular file before any byte is read.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise NotFound('no such log') from exc
    with os.fdopen(fd, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if not stat_module.S_ISREG(info.st_mode):
            raise NotFound('no such log')
        cut = info.st_size > LOG_TAIL_BYTES
        start = info.st_size - LOG_TAIL_BYTES if cut else 0
        # The look-back is read through the same descriptor, only to learn whether a PEM block is open at the window's
        # start. Its text is never returned.
        look = min(LOG_LOOKBACK_BYTES, start)
        handle.seek(start - look)
        data = handle.read(look + LOG_TAIL_BYTES)
    return _redacted_tail(data[look:], cut, _runtime_secrets(install_root), lookback=data[:look])


def _redacted_tail(raw: bytes, cut: bool, secrets_list=(), lookback: bytes = b'') -> bytes:
    """The log window as redacted text, bounded by LOG_TAIL_BYTES. docs/SECURITY.md: log responses are redacted.

    A window that starts inside the file (`cut`) may begin inside a secret or a PEM body, so its first partial line is
    dropped (a window with no newline is only a marker). PEM state at the window's start is read from `lookback` (the
    bytes just before the window, never returned), so a body that began before the cut is masked up to its END. A
    file that is not cut is scrubbed whole and keeps its ordinary lines (no look-back PEM handling).
    Scrubbing runs before the final cut, so masking that lengthens text cannot push the newest lines out."""
    window = raw.decode('utf-8', errors='replace')
    if not cut:
        return _bounded_tail(_redact_text(window, secrets_list, limit=_NO_CUT))
    newline = window.find('\n')
    if newline == -1:
        # No line boundary: the window is one fragment that may be a secret's middle. Return only the marker.
        return _LOG_TRUNCATED
    context = lookback.decode('utf-8', errors='replace')
    full = context + window
    kept = len(context) + newline + 1
    text = _mask_pem_window(full, kept)
    return _bounded_tail(_redact_text(text, secrets_list, limit=_NO_CUT))


def _mask_pem_window(full: str, kept: int) -> str:
    """full[kept:], with PEM bodies masked so none of their text is shown.

    A BEGIN that starts before `kept` (including one split by the cut) leaves the block open at `kept`: everything up to
    its END is masked, or the rest of the text when no END follows. An END in the kept text that comes before any BEGIN
    there means the body began before the window: everything up to that END is masked. A BEGIN further back than the
    look-back, with no END in the window, is a known limit (the body cannot be recognised as PEM)."""
    events = sorted([(m.start(), 'b', m.end()) for m in _PEM_BEGIN.finditer(full)]
                    + [(m.start(), 'e', m.end()) for m in _PEM_END.finditer(full)])
    open_at_kept = False
    after = []
    for pos, kind, end in events:
        if pos < kept:
            open_at_kept = kind == 'b'
        else:
            after.append((kind, end))
    if open_at_kept:
        ends = [end for kind, end in after if kind == 'e']
        if not ends:
            return REDACTED
        return REDACTED + '\n' + full[ends[0]:]
    if after and after[0][0] == 'e':
        return REDACTED + '\n' + full[after[0][1]:]
    return full[kept:]


def _bounded_tail(text: str) -> bytes:
    """The newest LOG_TAIL_BYTES of `text`, cut on a line boundary (the partial first line is dropped)."""
    data = text.encode('utf-8')
    if len(data) <= LOG_TAIL_BYTES:
        return data
    tail = data[-LOG_TAIL_BYTES:].decode('utf-8', errors='ignore')
    newline = tail.find('\n')
    if newline == -1:
        return _LOG_TRUNCATED
    return tail[newline + 1:].encode('utf-8')


def _budget_left(deadline: float, clock) -> float:
    """Seconds left before `deadline` (at least a tiny positive value, so a helper fails fast instead of waiting)."""
    return max(0.01, deadline - clock())


def runtime_probe(install_root: Path, *, timeout: float = RUNTIME_TIMEOUT) -> dict:
    """GET runtime: the live OpenCode server's /api/info version (the same loopback helper as the providers)."""
    try:
        doc = runtime_call(install_root, 'GET', '/api/info', timeout=min(timeout, RUNTIME_TIMEOUT))
    except ManagementError as exc:
        # The status route's contract: any failure of the live server, including a runtime 4xx or 404, is 503.
        raise RuntimeUnavailable(str(exc), detail=exc.detail) from exc
    version = doc.get('version') if isinstance(doc, dict) else None
    if not isinstance(version, str) or not version:
        raise RuntimeUnavailable('runtime answered without a version')
    return {'version': version, 'live': True}


class RuntimeUnavailable(ManagementError):
    """The OpenCode runtime cannot be reached: the adapter answers 503 runtime_unavailable."""


class RuntimeAnswerTooLarge(RuntimeUnavailable):
    """The runtime answered with more bytes than the request's cap. Session message pages retry with a smaller limit."""


class RuntimeNotReady(RuntimeUnavailable):
    """The runtime answers, but its catalog is not loaded yet (a cold start). The adapter answers 503 runtime_not_ready.

    A subclass of RuntimeUnavailable, so every existing `except RuntimeUnavailable` still refuses; only the public code
    and the web text differ. Reporting this as "not reachable" would be a false runtime diagnosis (#301).
    """


class ProviderError(ManagementError):
    """A provider request was refused (runtime 4xx or model discovery failed). The adapter answers 422 provider_error."""


# Ids that address an existing integration: the pinned catalog has a dotted id (wafer.ai), so dots are allowed.
PROVIDER_ID = re.compile(r'[a-z0-9][a-z0-9._-]{0,62}')
# A new custom provider id is a strict slug: it is also a config key and a runtime integration id.
NEW_PROVIDER_ID = re.compile(r'[a-z0-9][a-z0-9-]{0,62}')
OPAQUE_ID = re.compile(r'[A-Za-z0-9_-]{1,128}')
COMPAT_PACKAGES = {'openai': '@opencode/ai/providers/openai-compatible',
                   'anthropic': '@opencode/ai/providers/anthropic-compatible'}
LEGACY_PACKAGES = {'aisdk:@ai-sdk/openai-compatible': 'openai'}


def _provider_id(value: str, pattern=PROVIDER_ID) -> str:
    """Path parameters reach runtime URLs only after this check (no traversal, query or encoded characters)."""
    if not isinstance(value, str) or '..' in value or not pattern.fullmatch(value):
        if pattern is NEW_PROVIDER_ID:
            raise ManagementError('a new provider id must be 1-63 characters of a-z, 0-9 and hyphens')
        raise ManagementError('provider id must be 1-63 characters of a-z, 0-9, dots, underscores and hyphens')
    return value


def managed_config_path(install_root: Path) -> Path:
    import managed_runtime
    return managed_runtime.runtime_base(install_root) / 'config' / 'opencode.json'


def _managed_providers(install_root: Path) -> dict:
    """The managed config's `providers` object ({} when absent). Unreadable or malformed config => ProviderError."""
    return _read_managed(install_root)[1].get('providers') or {}


def _compat_of(entry: dict) -> str | None:
    package = entry.get('package')
    if not isinstance(package, str):
        return None
    if package in LEGACY_PACKAGES:
        return LEGACY_PACKAGES[package]
    return next((name for name, value in COMPAT_PACKAGES.items() if value == package), None)


def _provider_view(integration: dict, entry: dict | None) -> dict:
    """One provider as the GUI sees it: nonsecret description, connections without values, managed-config summary."""
    methods = []
    raw_methods = integration.get('methods') or []
    raw_connections = integration.get('connections') or []
    if not isinstance(raw_methods, list) or not isinstance(raw_connections, list):
        raise RuntimeUnavailable('runtime integration methods or connections are malformed')
    for method in raw_methods:
        if not isinstance(method, dict) or method.get('type') == 'command':
            continue  # command methods are not in the pinned catalog and are not supported by the GUI
        methods.append({k: method[k] for k in ('id', 'type', 'label', 'form', 'names') if k in method})
    connections = []
    for conn in raw_connections:
        if not isinstance(conn, dict):
            continue
        view = {'type': conn.get('type'), 'id': conn.get('id'), 'label': conn.get('label'),
                'method': conn.get('method'), 'name': conn.get('name'), 'status': conn.get('status')}
        connections.append({k: v for k, v in view.items() if v is not None})
    # entry is a validated on-disk entry (see _read_managed) or None: its shape is already known.
    settings = entry.get('settings', {}) if entry else {}
    base_url = settings.get('baseURL')
    models = (entry.get('models') or {}) if entry else {}
    return {'id': integration.get('id'), 'name': integration.get('name'), 'methods': methods,
            'connections': connections, 'configured': entry is not None,
            'custom': _is_custom(entry),
            'compatibility': _compat_of(entry) if entry else None,
            'base_url': _mask_url(base_url) if isinstance(base_url, str) else None,
            'models': sorted(models)}


def _catalog_items(install_root: Path) -> list:
    """The runtime integration catalog's items. A 404 or an empty list is the cold start, never "no providers": the
    catalog is cold for a moment after the runtime starts. The runtime answered, so both raise RuntimeNotReady (#301),
    not "not reachable". A runtime that does not answer still raises RuntimeUnavailable from runtime_call."""
    try:
        catalog = runtime_call(install_root, 'GET', '/api/integration')
    except NotFound as exc:
        raise RuntimeNotReady('the runtime provider catalog is not ready yet; retry') from exc
    items = catalog.get('data') if isinstance(catalog, dict) else None
    if not isinstance(items, list):
        raise RuntimeUnavailable('runtime integration list is malformed')
    if not items:
        raise RuntimeNotReady('the runtime provider catalog is not ready yet; retry')
    return items


def providers_list(install_root: Path) -> dict:
    """GET providers: every runtime integration with its methods and connections (never credential values)."""
    items = _catalog_items(install_root)
    managed = _managed_providers(install_root)
    # Remote MCP servers register as integrations too (metadata.source == 'mcp'): they belong to the MCP API.
    return {'providers': [_provider_view(item, managed.get(item.get('id')))
                          for item in items if isinstance(item, dict) and isinstance(item.get('id'), str)
                          and not _is_mcp_integration(item)]}


def _is_mcp_integration(item: dict) -> bool:
    metadata = item.get('metadata')
    return isinstance(metadata, dict) and metadata.get('source') == 'mcp'


def provider_get(install_root: Path, provider_id: str) -> dict:
    provider_id = _provider_id(provider_id)
    doc = runtime_call(install_root, 'GET', f'/api/integration/{provider_id}')
    item = doc.get('data') if isinstance(doc, dict) else None
    if not isinstance(item, dict):
        raise RuntimeUnavailable('runtime integration answer is malformed')
    return _provider_view(item, _managed_providers(install_root).get(provider_id))


LABEL_MAX = 128


def _label(value):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > LABEL_MAX:
        raise ManagementError(f'label must be text of at most {LABEL_MAX} characters')
    return value


def _answer(value):
    """Form answers (field key -> value) pass through unchanged; the runtime validates each field."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ManagementError('answer must be an object of form field values')
    return value


def provider_connect_key(install_root: Path, provider_id: str, key: str, label=None, answer=None) -> dict:
    """Bind an API key natively. Surrounding whitespace (a pasted trailing newline) is stripped first. The key goes only
    into the runtime request body: never echoed, logged or stored here, and any runtime message that repeats it is
    scrubbed before it is raised."""
    provider_id = _provider_id(provider_id)
    if not isinstance(key, str) or not 1 <= len(key) <= 8192:
        raise ManagementError('key must be 1-8192 characters')
    key = key.strip()
    if not key:
        raise ManagementError('key must be 1-8192 characters')
    # #127 R4 (G3): the runtime's credential store is inside the state copy, so a credential written during a pending
    # transition would be reverted by recover. Refused before the runtime is called.
    _refuse_transition_pending(install_root)
    body = {'key': key, 'label': _label(label), 'answer': _answer(answer)}
    try:
        runtime_call(install_root, 'POST', f'/api/integration/{provider_id}/connect/key',
                     {k: v for k, v in body.items() if v is not None})
    except ManagementError as exc:
        message = str(exc).replace(key, REDACTED)
        raise exc.__class__(message, detail=exc.detail.replace(key, REDACTED)) from None
    return {'status': 'connected'}


def provider_oauth_start(install_root: Path, provider_id: str, method: str, label=None, answer=None) -> dict:
    _refuse_transition_pending(install_root)  # #127 R4 (G3): starts a credential write; see provider_connect_key
    doc = _connect_request(install_root, provider_id, method, label, answer, 'oauth')
    data = doc.get('data') if isinstance(doc, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get('attemptID'), str):
        raise RuntimeUnavailable('runtime authorization answer is malformed')
    return {'attempt_id': data['attemptID'], 'url': data.get('url'), 'instructions': data.get('instructions'),
            'mode': data.get('mode'), 'paste': bool(data.get('paste')),
            'expires': data['time'].get('expires') if isinstance(data.get('time'), dict) else None}


def _attempt_path(provider_id: str, attempt: str) -> str:
    if not isinstance(attempt, str) or not OPAQUE_ID.fullmatch(attempt):
        raise ManagementError('attempt id is malformed')
    return f'/api/integration/{_provider_id(provider_id)}/connect/oauth/{attempt}'


def provider_oauth_status(install_root: Path, provider_id: str, attempt: str) -> dict:
    doc = runtime_call(install_root, 'GET', _attempt_path(provider_id, attempt))
    data = doc.get('data') if isinstance(doc, dict) else None
    if not isinstance(data, dict):
        raise RuntimeUnavailable('runtime authorization status is malformed')
    failure = data.get('message') if data.get('status') == 'failed' else None
    message = _redact_text(failure, _runtime_secrets(install_root)) if isinstance(failure, str) else None
    return {'status': data.get('status'), 'message': message}


def provider_oauth_complete(install_root: Path, provider_id: str, attempt: str, code: str) -> dict:
    """Finish an authorization with the pasted code or the full redirect URL (remote VM paste flow)."""
    if not isinstance(code, str) or not 1 <= len(code) <= 4096:
        raise ManagementError('code must be the pasted code or redirect URL (at most 4096 characters)')
    _refuse_transition_pending(install_root)  # #127 R4 (G3): completing writes the credential; see provider_connect_key
    try:
        runtime_call(install_root, 'POST', _attempt_path(provider_id, attempt) + '/complete', {'code': code})
    except ManagementError as exc:
        # A runtime message that repeats the pasted code, or a value parsed from a pasted redirect URL, is scrubbed.
        message = str(exc).replace(code, REDACTED)
        detail = exc.detail.replace(code, REDACTED)
        for secret in _pasted_values(code):
            message = message.replace(secret, REDACTED)
            detail = detail.replace(secret, REDACTED)
        raise exc.__class__(message, detail=detail) from None
    return {'status': 'completed'}


def _pasted_values(pasted: str) -> list[str]:
    """Each non-empty query value and the fragment of a pasted redirect URL: the parts a runtime message may echo.
    A fragment is often a bare token (no `key=value`), so it is returned whole, not split. A value under 4 characters
    other than the code itself is skipped: it is no secret, and masking it would garble the message."""
    import urllib.parse
    try:
        parts = urllib.parse.urlsplit(pasted.strip())
        values = [value for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=False)
                  if key == 'code' or len(value) >= 4]
    except ValueError:
        return []
    return [*values, parts.fragment] if len(parts.fragment) >= 4 else values


def provider_oauth_cancel(install_root: Path, provider_id: str, attempt: str) -> dict:
    runtime_call(install_root, 'DELETE', _attempt_path(provider_id, attempt))
    return {'status': 'cancelled'}


def _connect_request(install_root: Path, provider_id: str, method: str, label, answer, route: str):
    """The shared body of an oauth or external connect: the method id, label and form answers, sent to the runtime."""
    provider_id = _provider_id(provider_id)
    if not isinstance(method, str) or not 1 <= len(method) <= 128:
        raise ManagementError('method must be a method id of this provider')
    body = {'methodID': method, 'label': _label(label), 'answer': _answer(answer)}
    return runtime_call(install_root, 'POST', f'/api/integration/{provider_id}/connect/{route}',
                        {k: v for k, v in body.items() if v is not None})


def provider_connect_external(install_root: Path, provider_id: str, method: str, label=None, answer=None) -> dict:
    _refuse_transition_pending(install_root)  # #127 R4 (G3): writes a credential; see provider_connect_key
    _connect_request(install_root, provider_id, method, label, answer, 'external')
    return {'status': 'connected'}


def provider_disconnect(install_root: Path, provider_id: str, credential: str) -> dict:
    """Delete one credential, only when it belongs to this provider's connections (unknown => NotFound)."""
    provider_id = _provider_id(provider_id)
    if not isinstance(credential, str) or not OPAQUE_ID.fullmatch(credential):
        raise NotFound('no such connection')
    _refuse_transition_pending(install_root)  # #127 R4 (G3): deletes a credential; see provider_connect_key
    # Ownership comes from the credential store. An environment connection id is not in it, so it is a NotFound.
    if credential not in _stored_credentials(install_root, provider_id):
        raise NotFound('no such connection for this provider')
    runtime_call(install_root, 'DELETE', f'/api/credential/{credential}')
    return {'status': 'disconnected'}


PROVIDER_LOCK = threading.Lock()
RELOAD_WAIT_SECONDS = 5
RELOAD_POLL_SECONDS = 0.25


def _read_managed(install_root: Path):
    """(raw bytes or None, document). The document is the managed config object; a missing file is an empty object."""
    import managed_runtime
    try:
        raw, doc = managed_runtime.read_managed_config(Path(install_root))
    except managed_runtime.ManagedRuntimeError as exc:
        raise ProviderError(str(exc), detail=public_text(
            exc, 'the managed OpenCode config cannot be read; check opencode.json by hand')) from exc
    providers = doc.get('providers', {})
    if not isinstance(providers, dict):
        raise ProviderError('managed config providers must be a JSON object')
    for pid, entry in providers.items():
        _entry_shape(pid, entry, lambda message: ProviderError(f'{message}; fix opencode.json by hand'))
    return raw, doc


def _refuse_transition_pending(install_root: Path) -> None:
    """#127 R4: a settings write is refused while a version transition is pending (409 busy, before any change)."""
    import lifecycle
    try:
        lifecycle.refuse_while_transition_pending(install_root, 'settings')
    except lifecycle.LifecycleError as exc:
        # The transition reason is authored (it names the pending step and the recover command): public as written.
        raise SettingsBusy(str(exc), detail=public_text(exc, 'a version transition is pending; run recover first')) \
            from exc


def _check_writable(install_root: Path, expected_raw, document=None) -> None:
    """The preconditions of any managed write: lifecycle.lock free, the file unchanged since it was read, and (when
    given) the prospective document passes the serve-time rules. Callers run it before any side effect."""
    import lifecycle
    import managed_runtime
    if lifecycle._lifecycle_lock_held(install_root / lifecycle.LIFECYCLE_LOCK):
        raise SettingsBusy('an update, rollback or uninstall holds lifecycle.lock; retry later')
    _refuse_transition_pending(install_root)
    path = managed_config_path(install_root)
    current = path.read_bytes() if path.exists() else None
    if current != expected_raw:
        raise SettingsConflict('the managed OpenCode config changed since it was read; reload and retry')
    if document is not None:
        try:
            managed_runtime.check_config_doc(document, path.name)
        except managed_runtime.ManagedRuntimeError as exc:
            raise ProviderError(str(exc), detail=public_text(
                exc, 'the managed OpenCode config would not pass the runtime check; fix opencode.json by hand')) from exc


def _write_managed(install_root: Path, document: dict, *, expected_raw) -> None:
    """Atomic 0600 write, after the same refusals managed_runtime applies at serve time, and only if the file is
    unchanged since it was read (a concurrent edit is a refusal, never a lost update)."""
    _check_writable(install_root, expected_raw, document)
    path = managed_config_path(install_root)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write_private(path, json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + '\n')




def _providers_now(install_root: Path) -> str | None:
    """sha256 of the managed opencode.json now (the file the runtime reads at start and on reload)."""
    import managed_runtime
    return managed_runtime.providers_digest(install_root)


def _apply_saved(install_root: Path, provider_id: str | None = None, present: bool = True) -> dict:
    """After a provider write: hot reload only when the controller is stopped; otherwise the change waits for apply.

    The controller process is running whenever it holds state/controller.lock, which covers startup before ready.json
    exists and shutdown after it is removed. Any such process may still run sessions, so a reload now would change the
    runtime under it. Those saves persist only: pending_apply is true and reloaded is false. Apply is the only path
    that restarts the runtime. A controller that cannot be decided (see lifecycle.controller_lock_held) also defers.
    A stopped controller with a live runtime is reloaded at once, and a successful reload records the digest the
    runtime now serves in providers-loaded.json, bound to the server's pid and start ticks. That record is the only
    evidence pending.providers uses after a reload: the server started earlier served the older file. A record for a
    server that has since restarted is ignored, because that restart loaded the file through serve.
    """
    import managed_runtime
    import lifecycle
    if lifecycle.controller_running(install_root) or lifecycle.controller_lock_held(install_root):
        return {'reloaded': False, 'pending_apply': True}
    # The digest is read before the reload, so an edit that lands during the reload is recorded as not loaded: the
    # result is a false "pending" (the safe direction), never a false clear.
    digest = _providers_now(install_root)
    reloaded = _reload(install_root, provider_id, present)
    if reloaded:
        runtime = _runtime_record(install_root)
        if runtime is not None and digest is not None:
            _write_private(install_root / 'state' / managed_runtime.PROVIDERS_LOADED, json.dumps({
                'pid': runtime['pid'], 'started': runtime['started'], 'providers_sha256': digest,
            }, sort_keys=True) + '\n')
    return {'reloaded': reloaded, 'pending_apply': False}


def _reload(install_root: Path, provider_id: str | None = None, present: bool = True) -> bool:
    """POST location/reload when the runtime is live; with provider_id, poll (bounded) until it appears or vanishes.

    False (not an error) when the runtime is not live: the file takes effect at the next start. A timeout is False,
    never success."""
    try:
        runtime_call(install_root, 'POST', '/api/location/reload')
    except RuntimeUnavailable:
        return False
    if provider_id is None:
        return True
    deadline = time.monotonic() + RELOAD_WAIT_SECONDS
    while True:
        try:
            runtime_call(install_root, 'GET', f'/api/integration/{provider_id}')
            seen = True
        except NotFound:
            seen = False
        except RuntimeUnavailable:
            return False
        if seen == present:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(RELOAD_POLL_SECONDS)


@contextlib.contextmanager
def _provider_write_lock():
    """One provider write at a time; a concurrent write is refused busy, never queued (the file CAS is the backstop)."""
    if not PROVIDER_LOCK.acquire(blocking=False):
        raise SettingsBusy('another provider change is in progress; retry later')
    try:
        yield
    finally:
        PROVIDER_LOCK.release()


def _base_url(value) -> str:
    """http or https with a host; no spaces, control characters, query or fragment, and no embedded credentials.
    Plain http stays allowed for LAN and local model servers, so a stored key may travel unencrypted. Never echoed."""
    import urllib.parse
    if (not isinstance(value, str) or len(value) > 2048 or not value.isascii()
            or re.search(r'[\s\x00-\x1f\x7f?#]', value)):
        raise ManagementError('base_url must be an http(s) URL of at most 2048 characters, with no spaces, '
                              'query or fragment')
    try:
        parts = urllib.parse.urlsplit(value)
        port = parts.port  # raises ValueError for a malformed or out-of-range port
    except ValueError:
        raise ManagementError('base_url is not a valid URL') from None
    # Any '@' in the netloc is userinfo, empty or not (`https://@h/v1` included): refused with the credentials message.
    if (parts.scheme not in ('http', 'https') or not parts.hostname or '@' in parts.netloc or parts.username
            or parts.password or (port is not None and not 0 < port < 65536)):
        raise ManagementError('base_url must be an http(s) URL with a host and no embedded credentials')
    return value.rstrip('/')


def _split_endpoint(value):
    """urlsplit of a stored endpoint, or None when it cannot be read safely. A credential-like part outside the
    netloc (`user:pw@host`, `host?key=…` without `//`) cannot be told apart from the rest, so it is unreadable too."""
    import urllib.parse
    if not isinstance(value, str):
        return None
    try:
        parts = urllib.parse.urlsplit(value)
        _port = parts.port  # raises ValueError for a malformed or out-of-range port
    except ValueError:
        return None
    if not parts.netloc and any(ch in value for ch in '@?#'):
        return None
    return parts


def _mask_url(value) -> str:
    """A display copy of a stored endpoint: userinfo becomes ********@, a query ?******** and a fragment #********.
    Never raises; a value that cannot be parsed is the placeholder for the whole value."""
    import urllib.parse
    parts = _split_endpoint(value)
    if parts is None:
        return REDACTED
    netloc = parts.netloc
    if '@' in netloc:
        netloc = REDACTED + '@' + netloc.rpartition('@')[2]
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path,
                                    REDACTED if parts.query else '', REDACTED if parts.fragment else ''))


def _url_carries_secret(value) -> bool:
    """A stored endpoint with userinfo or a query may hold a credential. Unreadable counts as holding one (fail closed),
    and so does any non-string value: a list or an object under baseURL is never judged safe."""
    if not isinstance(value, str):
        return value not in (None, '', {}, [])
    parts = _split_endpoint(value)
    return parts is None or bool(parts.username or parts.password or parts.query or parts.fragment or '@' in parts.netloc)


def _model_id(value) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 128 or any(ch.isspace() for ch in value):
        raise ManagementError('model ids must be 1-128 characters without spaces')
    return value


def _catalog_ids(install_root: Path) -> set[str]:
    """Every id in the warm runtime catalog. A per-id NotFound is never read as "not a known provider" (see
    _claim_new_id)."""
    return {item['id'] for item in _catalog_items(install_root)
            if isinstance(item, dict) and isinstance(item.get('id'), str)}


def _claim_new_id(install_root: Path, provider_id: str) -> None:
    """A custom entry under an id with no stored entry: the id must be a new, valid custom id, not a catalog one."""
    _provider_id(provider_id, NEW_PROVIDER_ID)
    if provider_id in _catalog_ids(install_root):
        raise ProviderRefusal(f'{provider_id} is a known provider: only its endpoint can be overridden here')


def _references(install_root: Path, doc: dict, provider_id: str, models=None) -> list[str]:
    """Where a provider (or some of its model ids) is still used: role rows and the managed top-level model keys."""
    import storage
    found = []

    def hit(model_ref):
        provider, _, model = model_ref.partition('/')
        return provider == provider_id and (models is None or model in models)

    # The same database rule as serve and roles_digest (AUTOCONTROLLER_DB when set, else state/controller.db).
    for role, row in storage.read_role_models(storage.role_db_path(os.environ, install_root)).items():
        if isinstance(row, dict) and isinstance(row.get('model'), str) and hit(row['model']):
            found.append(f'the {role} role')
    for key in ('model', 'small_model'):
        value = doc.get(key)
        if isinstance(value, dict):
            value = f'{value.get("providerID", "")}/{value.get("modelID", "")}'
        if isinstance(value, str) and hit(value):
            found.append(f'the default {key} setting')
    # The controller's release decision model lives in config.json. A missing file names no model; an unreadable one
    # cannot be checked, so the removal is refused rather than allowed.
    config_path = install_root / 'config.json'
    if config_path.is_symlink():
        raise ProviderRefusal(f'config.json is a symlink, so references to {provider_id} cannot be checked')
    try:
        controller_config = json.loads(config_path.read_bytes().decode('utf-8'))
    except FileNotFoundError:
        controller_config = {}
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ProviderRefusal(f'config.json is unreadable, so references to {provider_id} cannot be checked: '
                              f'{exc.__class__.__name__}') from exc
    if not isinstance(controller_config, dict):
        raise ProviderRefusal('config.json must be a JSON object, so references to '
                              f'{provider_id} cannot be checked')
    release = controller_config.get('release_decision_model')
    if isinstance(release, str) and hit(release):
        found.append('the release decision model setting')
    return found


def _refuse_if_referenced(install_root: Path, doc: dict, provider_id: str, models=None) -> None:
    found = _references(install_root, doc, provider_id, models)
    if found:
        what = f'model ids of {provider_id}' if models is not None else provider_id
        raise ProviderRefusal(f'{what} is still used by {", ".join(sorted(found))}; change those first')


def _custom_entry(install_root: Path, doc: dict, provider_id: str, current, body: dict) -> dict:
    entry = dict(current or {})
    if current is not None and not _is_custom(current):
        raise ProviderRefusal(f'{provider_id} is a known provider: only its endpoint can be overridden here')
    name = body.get('name') or entry.get('name')
    if not isinstance(name, str) or not 1 <= len(name) <= LABEL_MAX:
        raise ManagementError(f'name is required (at most {LABEL_MAX} characters)')
    entry['name'] = name
    compat = body.get('compatibility')
    if compat is not None and compat not in COMPAT_PACKAGES:
        raise ManagementError('compatibility must be openai or anthropic')
    if compat is not None and _compat_of(entry) != compat:
        entry['package'] = COMPAT_PACKAGES[compat]
    settings = dict(entry.get('settings') or {})
    if body.get('base_url') is not None:
        settings['baseURL'] = _base_url(body['base_url'])
    if 'baseURL' not in settings:
        raise ManagementError('base_url is required for a custom provider')
    entry['settings'] = settings
    if body.get('models') is not None:
        if not isinstance(body['models'], list):
            raise ManagementError('models must be a list of model ids')
        ids = [_model_id(m) for m in body['models']]
        if len(set(ids)) != len(ids):
            raise ManagementError('model ids must be unique')
        old = entry.get('models') or {}
        removed = set(old) - set(ids)
        if removed:
            _refuse_if_referenced(install_root, doc, provider_id, removed)
        entry['models'] = {m: old[m] if m in old else {'modelID': m, 'name': m} for m in ids}
    return entry


def _override_entry(current, body: dict):
    """A known provider accepts only settings.baseURL (never a package, name or models). None means no entry left."""
    if any(body.get(k) is not None for k in ('name', 'compatibility', 'models')):
        raise ProviderRefusal('a known provider accepts only an endpoint override (base_url)')
    entry = dict(current or {})
    settings = dict(entry.get('settings') or {})
    if body.get('clear_base_url'):
        settings.pop('baseURL', None)
    elif body.get('base_url') is not None:
        settings['baseURL'] = _base_url(body['base_url'])
    if settings:
        entry['settings'] = settings
    else:
        entry.pop('settings', None)
    return entry or None


def provider_put(install_root: Path, provider_id: str, body: dict) -> dict:
    """PUT providers/{id}: create or update a custom provider or a known provider's endpoint override.

    Config only. Credentials are bound afterwards through POST providers/{id}/key, so the config is always saved
    first (a key is never bound to a provider the runtime does not know yet)."""
    provider_id = _provider_id(provider_id)
    with _provider_write_lock():
        raw, doc = _read_managed(install_root)
        providers = dict(doc.get('providers') or {})
        current = providers.get(provider_id)
        custom = body.get('compatibility') is not None or _is_custom(current)
        if custom:
            if current is None:
                _claim_new_id(install_root, provider_id)
            entry = _custom_entry(install_root, doc, provider_id, current, body)
        else:
            if current is None and provider_id not in _catalog_ids(install_root):
                raise NotFound(f'no provider named {provider_id}; choose a compatibility type to create a custom one')
            entry = _override_entry(current, body)
        if (_routing(current) != _routing(entry) and not body.get('keep_credentials')
                and _holds_secret(install_root, provider_id, current)):
            raise CredentialsWouldMove(f'changing the endpoint or compatibility of {provider_id} would send its stored '
                                       'credentials elsewhere; confirm with keep_credentials or disconnect first')
        if entry is None:
            providers.pop(provider_id, None)
        else:
            # The entry being written is the only one whose base URL is checked here; the rest of the file is untouched.
            _check_base_urls(provider_id, entry, ManagementError)
            providers[provider_id] = entry
        # Model ids the save removes lose their catalog rows and alias records. The gate opens before the file write
        # (a refused database changes nothing); removing the whole entry is provider_delete's purge, not this one.
        removed = _removed_model_ids(current, entry) if custom and entry is not None else []
        store = _purge_store(install_root, bool(removed))
        try:
            _write_managed(install_root, {**doc, 'providers': providers}, expected_raw=raw)
            if store is not None:
                with store.write() as tx:
                    _delete_removed_models(tx, {provider_id: removed})
        finally:
            if store is not None:
                store.close()
        if custom:
            applied = _apply_saved(install_root, provider_id, present=entry is not None)
        else:
            applied = _apply_saved(install_root)
    return {'configured': entry is not None, **applied}


def _routing(entry) -> dict:
    """Everything that can decide where a stored credential is sent: the real entry minus its name and model list.
    Compared on real values in memory only; a missing entry is {}."""
    return {k: v for k, v in (entry or {}).items() if k not in ('name', 'models')}


def _holds_secret(install_root: Path, provider_id: str, entry) -> bool:
    """The one rule for "this provider holds a secret": a credential-named config value that is set (numbers and
    booleans count too), or a stored runtime credential. Environment connections are not checked: the server env is an
    allow-list (managed_runtime.SERVER_ENV_ALLOW) and drops every credential-named variable, so an env connection
    never carries a stored key. Fail closed: no live runtime or a malformed answer counts as holding."""
    if _has_credential_value(entry):
        return True
    try:
        return bool(_stored_credentials(install_root, provider_id))
    except RuntimeUnavailable:
        return True


def _has_credential_value(value, key=None, secret=False) -> bool:
    """True when a credential-named key (inherited into objects and lists) holds any value other than an empty one.
    A settings.baseURL with userinfo or a query counts too: a hand-written endpoint can carry the token there."""
    if key == 'baseURL' and _url_carries_secret(value):
        return True  # at any depth: provider, model or settings level
    secret = secret or (key is not None and _is_credential(key))
    if isinstance(value, dict):
        return any(_has_credential_value(v, k, secret) for k, v in value.items())
    if isinstance(value, list):
        return any(_has_credential_value(v, key, secret) for v in value)
    return secret and value not in (None, '', {}, [])


def provider_delete(install_root: Path, provider_id: str) -> dict:
    """DELETE providers/{id}: a custom provider (refused while referenced) also loses its credentials; an endpoint
    override only loses settings.baseURL."""
    provider_id = _provider_id(provider_id)
    with _provider_write_lock():
        raw, doc = _read_managed(install_root)
        providers = dict(doc.get('providers') or {})
        current = providers.get(provider_id)
        if current is None:
            raise NotFound(f'no managed configuration for {provider_id}')
        is_custom = _is_custom(current)
        credentials = []
        if is_custom:
            _refuse_if_referenced(install_root, doc, provider_id)
            # Without a live runtime the credentials cannot be listed, so the removal is refused (RuntimeUnavailable).
            credentials = _stored_credentials(install_root, provider_id)
        entry = None if is_custom else _override_entry(current, {'clear_base_url': True})
        if not is_custom and _holds_secret(install_root, provider_id, current):
            # Clearing the endpoint is a routing change. DELETE has no body to confirm it; PUT with clear_base_url does.
            raise CredentialsWouldMove(f'clearing the endpoint of {provider_id} would send its stored credentials elsewhere; '
                                       'clear the endpoint in the provider form and confirm keeping credentials, or disconnect first')
        if entry is None:
            providers.pop(provider_id)
        else:
            providers[provider_id] = entry
        # Every precondition, including the serve-time document rules, passes before a credential is destroyed.
        document = {**doc, 'providers': providers}
        _check_writable(install_root, raw, document)
        # A removed custom provider's catalog rows and alias records go too; the schema gate runs before any change.
        # The gate opens before any credential is destroyed, so a database refusal leaves credentials and config alone.
        # With no controller.db there are no catalog rows to purge (every catalog write needs the database).
        store = _purge_store(install_root, is_custom)
        try:
            for credential in credentials:
                try:
                    runtime_call(install_root, 'DELETE', f'/api/credential/{credential}')
                except NotFound:
                    pass
            _write_managed(install_root, document, expected_raw=raw)
            if store is not None:
                with store.write() as tx:
                    tx.delete_provider_models(provider_id)
        finally:
            if store is not None:
                store.close()
        # A removed custom provider must disappear from the catalog; an endpoint override leaves the known provider.
        if is_custom:
            applied = _apply_saved(install_root, provider_id, present=False)
        else:
            applied = _apply_saved(install_root)
    return {'removed': True, 'credentials_removed': len(credentials), **applied}


# ---------------------------------------------------------------- custom models (issue #122)

_MODEL_NAME_MAX = 128
_TEXT_MODALITIES = ('text', 'image', 'pdf', 'audio', 'video')
_EFFORT_RE = re.compile(r'[a-z][a-z0-9_-]{0,31}')


def _custom_provider_entry(install_root: Path, provider_id: str, doc: dict) -> dict:
    """The managed entry of a custom provider. Known providers have no package and take no model writes (their models
    come from the runtime catalog); a missing entry is NotFound."""
    entry = (doc.get('providers') or {}).get(provider_id)
    if entry is None:
        raise NotFound(f'no managed configuration for {provider_id}')
    if not _is_custom(entry):
        raise ProviderRefusal(f'{provider_id} is a known provider: its models come from the runtime catalog')
    return entry


def _positive_int(value, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ManagementError(f'{field} must be a positive whole number')
    return value


def _non_negative(value, field: str):
    if value is None:
        return None
    # NaN and Infinity compare as numbers but are not prices; json would serialize them as non-JSON tokens.
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ManagementError(f'{field} must be a finite number of zero or more')
    return value


def _capabilities_body(body: dict) -> dict:
    """The capabilities a custom model declares. Only the four keys the runtime reads; an unknown modality is refused."""
    caps = body.get('capabilities')
    if not isinstance(caps, dict):
        raise ManagementError('capabilities must be an object with tools, temperature, input and output')
    for key in caps:
        if key not in ('tools', 'temperature', 'input', 'output'):
            raise ManagementError(f'unknown capability {key!r}')
    for key in ('tools', 'temperature'):
        if not isinstance(caps.get(key), bool):
            raise ManagementError(f'capabilities.{key} must be true or false')
    for key in ('input', 'output'):
        mods = caps.get(key)
        if not isinstance(mods, list) or not mods or any(m not in _TEXT_MODALITIES for m in mods):
            raise ManagementError(f'capabilities.{key} must list one or more of {", ".join(_TEXT_MODALITIES)}')
    return {k: caps[k] for k in ('tools', 'temperature', 'input', 'output')}


def _custom_model_entry(entry: dict, model_id: str, body: dict) -> dict:
    """The managed model entry for a custom model (shape verified against the pinned runtime: modelID, name, limit,
    cost as a list, capabilities and a variants ARRAY). Reasoning efforts are written only for openai-compatible
    providers; an object map or a capabilities.reasoning key makes the runtime drop the whole provider."""
    name = body.get('name') or model_id
    if not isinstance(name, str) or not 1 <= len(name) <= _MODEL_NAME_MAX:
        raise ManagementError(f'name must be 1-{_MODEL_NAME_MAX} characters')
    limit = body.get('limit')
    if not isinstance(limit, dict):
        raise ManagementError('limit must be an object with context and output')
    if set(limit) - {'context', 'input', 'output'}:
        raise ManagementError('limit accepts context, input and output only')
    if limit.get('input') is not None:
        _positive_int(limit['input'], 'limit.input')
    out_limit = {'context': _positive_int(limit.get('context'), 'limit.context'),
                 'output': _positive_int(limit.get('output'), 'limit.output')}
    if limit.get('input') is not None:
        out_limit['input'] = limit['input']
    entry_model = {'modelID': model_id, 'name': name, 'limit': out_limit,
                   'capabilities': _capabilities_body(body)}
    cost = body.get('cost')
    if cost is not None:
        if not isinstance(cost, dict) or set(cost) - {'input', 'output', 'cache_read', 'cache_write'}:
            raise ManagementError('cost accepts input, output, cache_read and cache_write')
        price = {'input': _non_negative(cost.get('input'), 'cost.input'),
                 'output': _non_negative(cost.get('output'), 'cost.output')}
        if price['input'] is None or price['output'] is None:
            raise ManagementError('cost needs input and output prices')
        # Verified on the pinned runtime: a cost entry without `cache` is accepted and the runtime fills the cache
        # prices with 0. Only the cache prices the user gave are written; none is invented here.
        read = _non_negative(cost.get('cache_read'), 'cost.cache_read')
        write = _non_negative(cost.get('cache_write'), 'cost.cache_write')
        if (read is None) != (write is None):
            raise ManagementError('cache_read and cache_write are given together or not at all')
        if read is not None:
            price['cache'] = {'read': read, 'write': write}
        entry_model['cost'] = [price]
    efforts = body.get('reasoning_efforts')
    if efforts:
        if _compat_of(entry) != 'openai':
            raise ManagementError('reasoning efforts are written only for openai-compatible providers')
        if not isinstance(efforts, list) or len(efforts) > 16:
            raise ManagementError('reasoning_efforts must be a list of up to 16 effort names')
        ids = []
        for effort in efforts:
            if not isinstance(effort, str) or not _EFFORT_RE.fullmatch(effort):
                raise ManagementError('reasoning efforts are lowercase names such as low, medium or high')
            ids.append(effort)
        if len(set(ids)) != len(ids):
            raise ManagementError('reasoning efforts must be unique')
        entry_model['variants'] = [{'id': e, 'settings': {'reasoningEffort': e}} for e in ids]
    return entry_model


def provider_model_put(install_root: Path, provider_id: str, model_id: str, body: dict) -> dict:
    """PUT providers/{id}/models/{model_id}: add or change one model of a custom provider, or copy a catalog model's
    metadata with `alias_of` ('provider/model', which must already be in the persisted catalog). The variants of an
    alias are not copied. Writes the managed config, then applies it like any provider write."""
    provider_id = _provider_id(provider_id)
    model_id = _model_id(model_id)
    with _provider_write_lock():
        raw, doc = _read_managed(install_root)
        entry = _custom_provider_entry(install_root, provider_id, doc)
        models = dict(entry.get('models') or {})
        alias_of = body.get('alias_of')
        if alias_of is not None:
            entry_model, source = _alias_model_entry(install_root, provider_id, model_id, alias_of, body)
        else:
            entry_model, source = _custom_model_entry(entry, model_id, body), None
        models[model_id] = entry_model
        entry = {**entry, 'models': models}
        document = {**doc, 'providers': {**doc.get('providers', {}), provider_id: entry}}
        _check_base_urls(provider_id, entry, ManagementError)
        # The catalog gate runs before the file write, so a database that cannot take the row leaves nothing changed.
        store = _catalog_store(install_root)
        try:
            _write_managed(install_root, document, expected_raw=raw)
            with store.write() as tx:
                tx.put_model(provider_id, model_id, _catalog_row(provider_id, model_id, entry_model), alias_of=source)
        finally:
            store.close()
        applied = _apply_saved(install_root, provider_id, present=True)
    return {'configured': True, **applied}


def _alias_model_entry(install_root: Path, provider_id: str, model_id: str, alias_of, body: dict):
    """The alias's managed entry: the source model's limit, capabilities and cost under the alias's own modelID."""
    import storage
    if not isinstance(alias_of, str) or '/' not in alias_of:
        raise ManagementError("alias_of must be 'provider/model'")
    source_provider, _, source_model = alias_of.partition('/')
    source = storage.read_model_catalog(install_root / 'state' / storage.DB_NAME).get((source_provider, source_model))
    if source is None:
        raise ProviderRefusal(f'{alias_of} is not in the model catalog: refresh the catalog first')
    limit = source.get('limit') or {}
    caps = source.get('capabilities') or {}
    if not isinstance(caps.get('tools'), bool) or not isinstance(caps.get('temperature'), bool):
        # The managed config needs real booleans; an unknown value is refused, never written as false.
        raise ProviderRefusal(f'{alias_of} does not report tools and temperature support: add the model by hand')
    if not isinstance(limit.get('context'), int) or not isinstance(limit.get('output'), int):
        raise ProviderRefusal(f'{alias_of} does not report its context and output limits: add the model by hand')
    # The modalities are copied exactly; a source that does not report them is refused, never given a guessed ['text'].
    inputs, outputs = caps.get('input'), caps.get('output')
    if not isinstance(inputs, list) or not inputs or not isinstance(outputs, list) or not outputs:
        raise ProviderRefusal(f'{alias_of} does not report its input and output modalities: add the model by hand')
    entry_model = {'modelID': model_id, 'name': body.get('name') or source.get('name') or model_id,
                   'limit': {k: limit[k] for k in ('context', 'input', 'output') if isinstance(limit.get(k), int)},
                   'capabilities': {'tools': caps['tools'], 'temperature': caps['temperature'],
                                    'input': list(inputs), 'output': list(outputs)}}
    src_cost = source.get('cost') or {}
    # A cost entry is copied only when the catalog knows both base prices; cache prices the catalog knows are copied too.
    if isinstance(src_cost.get('input'), (int, float)) and isinstance(src_cost.get('output'), (int, float)):
        price = {'input': src_cost['input'], 'output': src_cost['output']}
        if isinstance(src_cost.get('cache_read'), (int, float)) and isinstance(src_cost.get('cache_write'), (int, float)):
            price['cache'] = {'read': src_cost['cache_read'], 'write': src_cost['cache_write']}
        entry_model['cost'] = [price]
    return entry_model, (source_provider, source_model)


def _catalog_store(install_root: Path):
    """The controller.db store for a catalog write; the schema gate runs here, before any file is written. A missing or
    mismatched database is a refusal (409), like every other lifecycle refusal the adapter maps."""
    import lifecycle
    try:
        return lifecycle.open_current_store(install_root, what='the model catalog')
    except lifecycle.LifecycleError as exc:
        raise _refusal(exc) from exc


def _removed_model_ids(old, new) -> list[str]:
    """Model ids that a custom provider entry loses when it changes from `old` to `new` (both may be None)."""
    if not _is_custom(old):
        return []
    kept = set(((new or {}).get('models') or {}).keys()) if isinstance(new, dict) else set()
    return sorted(set((old.get('models') or {}).keys()) - kept)


def _purge_store(install_root: Path, wanted: bool):
    """The catalog store for a purge that is needed (`wanted`), or None. Without a controller.db there are no catalog
    rows or alias records to purge, so no gate runs (every catalog write needs the database)."""
    import storage
    if not wanted or not (install_root / 'state' / storage.DB_NAME).exists():
        return None
    return _catalog_store(install_root)


def _delete_removed_models(tx, removed_models: dict) -> None:
    """Inside an open catalog write: drop the rows and alias records of {provider: [model ids]} a custom provider no
    longer declares. Callers open the gate before the managed-config write and run this in the same unit of work."""
    for pid, ids in removed_models.items():
        for model_id in ids:
            tx.delete_model(pid, model_id)


def _catalog_row(provider_id: str, model_id: str, entry_model: dict) -> dict:
    """The catalog row of one managed custom model: the managed entry read as a runtime row and normalized by the same
    function as a refresh, so both produce one shape. Variants are exactly what was written; the runtime may add
    defaults, which appear after the next refresh. A cost with no `cache` keeps its cache prices null (see
    _normalize_model: the runtime's own zero is not used for a model the user declared)."""
    # Advanced JSON is shape-checked only for its top level, so a hand-written model may lack these keys: read them
    # with .get (the normalizer already treats a missing or odd value as unknown) rather than fail the refresh.
    as_runtime = {'providerID': provider_id, 'id': model_id, 'modelID': entry_model.get('modelID'),
                  'name': entry_model.get('name'), 'limit': entry_model.get('limit'),
                  'capabilities': entry_model.get('capabilities'), 'variants': entry_model.get('variants') or [],
                  'cost': entry_model.get('cost') or []}
    return {**_normalize_model(as_runtime), 'status': 'custom'}


def provider_model_delete(install_root: Path, provider_id: str, model_id: str) -> dict:
    """DELETE providers/{id}/models/{model_id}: remove one model of a custom provider. Refused while a role or the
    default model still uses it; its catalog row and alias record go with it."""
    provider_id = _provider_id(provider_id)
    model_id = _model_id(model_id)
    with _provider_write_lock():
        raw, doc = _read_managed(install_root)
        entry = _custom_provider_entry(install_root, provider_id, doc)
        models = dict(entry.get('models') or {})
        if model_id not in models:
            raise NotFound(f'no model {model_id} under {provider_id}')
        _refuse_if_referenced(install_root, doc, provider_id, {model_id})
        del models[model_id]
        entry = {**entry, 'models': models}
        document = {**doc, 'providers': {**doc.get('providers', {}), provider_id: entry}}
        _check_base_urls(provider_id, entry, ManagementError)
        store = _catalog_store(install_root)
        try:
            _write_managed(install_root, document, expected_raw=raw)
            with store.write() as tx:
                tx.delete_model(provider_id, model_id)
        finally:
            store.close()
        applied = _apply_saved(install_root, provider_id, present=True)
    return {'removed': True, **applied}


def _stored_credentials(install_root: Path, provider_id: str) -> list[str]:
    """The ids of the runtime's stored credentials for one provider: the authoritative store, so it does not depend on
    the integration catalog being warm. Only ids leave this function; values are read server-side and dropped.
    A down runtime or a malformed answer raises RuntimeUnavailable (fail closed for callers)."""
    doc = runtime_call(install_root, 'GET', '/api/credential')
    items = doc.get('data') if isinstance(doc, dict) else None
    if not isinstance(items, list):
        raise RuntimeUnavailable('runtime credential list is malformed')
    return [item['id'] for item in items
            if isinstance(item, dict) and item.get('integrationID') == provider_id and isinstance(item.get('id'), str)]


def _active_key(install_root: Path, provider_id: str):
    """The active stored key for a provider, read server-side only. Never returned or logged."""
    try:
        doc = runtime_call(install_root, 'GET', '/api/credential')
    except RuntimeUnavailable:
        return None  # discovery then falls back to the endpoint key in the managed config, if any
    items = doc.get('data') if isinstance(doc, dict) else None
    for item in items or []:
        if isinstance(item, dict) and item.get('integrationID') == provider_id and item.get('active') is True:
            value = item.get('value')
            if isinstance(value, dict) and value.get('type') == 'key' and isinstance(value.get('key'), str):
                return value['key']
    return None


DISCOVER_TIMEOUT = 10
DISCOVER_MAX_BYTES = 2 * 1024 * 1024


class _Redirected(Exception):
    """Internal: the endpoint tried to redirect the model list request."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: the Authorization header must never follow the request to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise _Redirected(newurl)


def provider_models_discover(install_root: Path, provider_id: str) -> dict:
    """GET <base_url>/models for an openai-compatible custom provider. Non-billable: no chat request is ever sent."""
    import urllib.error
    provider_id = _provider_id(provider_id)
    _raw, doc = _read_managed(install_root)
    entry = (doc.get('providers') or {}).get(provider_id)
    if not isinstance(entry, dict) or _compat_of(entry) != 'openai':
        raise ProviderError('model discovery works for openai-compatible custom providers; enter model ids manually')
    settings = entry.get('settings') if isinstance(entry.get('settings'), dict) else {}
    # The stored base URL may be hand-written and invalid: refuse it as a ProviderError, never a 500.
    try:
        base = _base_url(settings.get('baseURL'))
    except ManagementError as exc:
        # The base URL rule's messages are authored (they name the rule): the inner reason is the public detail.
        raise ProviderError(f'the stored base URL cannot be used for model discovery: {exc}',
                            detail=f'the stored base URL cannot be used for model discovery: {exc.detail}') from None
    key = (_active_key(install_root, provider_id) or settings.get('apiKey') or '')
    key = key.strip() if isinstance(key, str) else ''
    headers = {'Accept': 'application/json'}
    if key:
        if not (key.isascii() and key.isprintable()):
            # The message never contains the key.
            raise ProviderError('the stored key contains characters that cannot be sent in an HTTP header; re-enter it')
        headers['Authorization'] = 'Bearer ' + key
    try:
        request = urllib.request.Request(base + '/models', headers=headers)
    except ValueError:
        raise ProviderError('the base URL cannot be used for a model list request') from None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=DISCOVER_TIMEOUT) as response:
            raw = response.read(DISCOVER_MAX_BYTES + 1)
    except _Redirected:
        raise ProviderError('the endpoint redirected the model list request; use the final URL as base_url') from None
    except urllib.error.HTTPError as exc:
        raise ProviderError(f'the endpoint answered HTTP {exc.code} to the model list request') from None
    except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError, ValueError) as exc:
        raise ProviderError(f'the endpoint did not answer the model list request: {exc.__class__.__name__}') from None
    if len(raw) > DISCOVER_MAX_BYTES:
        raise ProviderError('the model list is too large')
    try:
        listing = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ProviderError('the endpoint model list is not JSON') from None
    items = listing.get('data') if isinstance(listing, dict) else None
    if not isinstance(items, list):
        raise ProviderError('the endpoint model list has no data array')
    ids = {item['id'] for item in items if isinstance(item, dict) and isinstance(item.get('id'), str)}
    return {'models': sorted(i for i in ids if 1 <= len(i) <= 128)}


def provider_config_read(install_root: Path) -> dict:
    """GET provider-config: the managed config's providers object with secrets redacted, and the file revision."""
    raw, doc = _read_managed(install_root)
    return {'revision': config_revision(raw or b''), 'providers': redact(doc.get('providers') or {})}


def _entry_shape(pid: str, entry, error) -> None:
    """The structural shape of a provider entry, used on disk (ProviderError) and for advanced JSON (SettingsError).
    It guards against 500s and never judges a stored value's contents: a hand-written baseURL is checked by _base_url
    only when the entry is written (see _check_base_urls), so one odd value cannot lock out the whole page."""
    if not isinstance(entry, dict):
        raise error(f'{pid} must be an object')
    if 'name' in entry and not isinstance(entry['name'], str):
        raise error(f'{pid} name must be text')
    if 'settings' in entry and not isinstance(entry['settings'], dict):
        raise error(f'{pid} settings must be an object')
    if 'models' in entry and not (isinstance(entry['models'], dict)
                                  and all(isinstance(m, dict) for m in entry['models'].values())):
        raise error(f'{pid} models must be an object of model objects')


def _check_base_urls(pid: str, entry, error) -> None:
    """A base URL that is being written must be a valid endpoint (the same rule the form applies)."""
    settings = entry.get('settings') if isinstance(entry, dict) else None
    if isinstance(settings, dict) and 'baseURL' in settings:
        try:
            _base_url(settings['baseURL'])
        except ManagementError as exc:
            # The base URL rule's own messages are authored (they name the rule), so their text is public as written.
            raise error(f'{pid} baseURL is invalid: {exc}') from None


def _validate_entry(install_root: Path, pid: str, entry, stored) -> None:
    """Advanced-JSON checks beyond the shape: package allow-list, and no custom package on a catalog id."""
    _entry_shape(pid, entry, SettingsError)
    if entry != stored:
        # Only an entry being written is checked against the base URL rule; untouched entries are left as they are.
        _check_base_urls(pid, entry, SettingsError)
    package = entry.get('package')
    if package is not None:
        if not isinstance(package, str):
            raise SettingsError(f'{pid} package must be text')
        if package != (stored or {}).get('package') and not (
                package in COMPAT_PACKAGES.values() or package in LEGACY_PACKAGES):
            raise SettingsError(f'{pid} package is not an allowed compatibility package')
        if not _is_custom(stored) and package != (stored or {}).get('package'):
            # Gaining a package turns an entry custom: only a new, non-catalog id may do that.
            try:
                _claim_new_id(install_root, pid)
            except ProviderRefusal as exc:
                raise SettingsError(str(exc), detail=exc.detail) from None
            except RuntimeUnavailable:
                raise SettingsError(f'{pid}: cannot verify the catalog while the runtime is down') from None


def provider_config_write(install_root: Path, revision: str, providers) -> dict:
    """PUT provider-config: only the providers key is replaced; other top-level keys survive. CAS on the file.

    Removing an entry, or changing its routing (package or any setting, see _routing), is refused while it holds a
    secret. The form's keep_credentials confirmation does not exist here, so the provider form or DELETE is the way
    to do that."""
    if not isinstance(revision, str) or not revision:
        raise SettingsError('revision is required')
    if not isinstance(providers, dict) or not all(isinstance(v, dict) for v in providers.values()):
        raise SettingsError('providers must be an object of provider objects keyed by provider id')
    for pid in providers:
        _provider_id(pid)
    with _provider_write_lock():
        raw, doc = _read_managed(install_root)
        if config_revision(raw or b'') != revision:
            raise SettingsConflict('the managed OpenCode config changed since it was read; reload and retry')
        # Stored credentials are known only to the running runtime, so an advanced-JSON write needs it live.
        try:
            runtime_probe(install_root)
        except RuntimeUnavailable:
            raise RuntimeUnavailable('advanced provider JSON needs the running runtime to check stored credentials') from None
        current = doc.get('providers') or {}
        restored = _restore(providers, current)
        # The secret check runs first, so a changed entry that holds a credential is refused as read-only, whatever else
        # is wrong with it.
        for pid in set(current) | set(restored):
            old, new = current.get(pid), restored.get(pid)
            if old != new and _holds_secret(install_root, pid, old):
                raise SettingsError(f'{pid} holds credentials: edit it with the provider form, or disconnect it first')
        for pid, entry in restored.items():
            _validate_entry(install_root, pid, entry, current.get(pid))
        for pid, old in current.items():
            if _is_custom(old):
                if pid not in restored:
                    _refuse_if_referenced(install_root, doc, pid)
                kept = (restored.get(pid) or {}).get('models') or {}
                removed = set(old.get('models') or {}) - set(kept)
                if removed and pid in restored:
                    _refuse_if_referenced(install_root, doc, pid, removed)
        # Providers the advanced JSON removes lose their catalog rows and alias records; the schema gate runs before the
        # file write, so a refused database changes nothing. No database means no rows to purge.
        removed = sorted(pid for pid, old in current.items() if _is_custom(old) and pid not in restored)
        # A kept custom provider may lose model ids: those models' rows and alias records go in the same transaction
        # (the shared _delete_removed_models), after the file is written, like the removed providers above.
        removed_models = {pid: _removed_model_ids(old, restored.get(pid)) for pid, old in current.items()
                          if _is_custom(old) and pid in restored}
        removed_models = {pid: ids for pid, ids in removed_models.items() if ids}
        touched = removed or removed_models
        store = _purge_store(install_root, bool(touched))
        try:
            _write_managed(install_root, {**doc, 'providers': restored}, expected_raw=raw)
            if store is not None:
                with store.write() as tx:
                    for pid in removed:
                        tx.delete_provider_models(pid)
                    _delete_removed_models(tx, removed_models)
        finally:
            if store is not None:
                store.close()
        applied = _apply_saved(install_root)
        new_raw = managed_config_path(install_root).read_bytes()
    return {'revision': config_revision(new_raw), 'providers': redact(restored), **applied}


class ProviderRefusal(ManagementError):
    """A provider write would break a role or the default model that still uses it. The adapter answers 409 refused."""


class CredentialsWouldMove(ProviderRefusal):
    """A change would send a stored credential to another endpoint or protocol. The adapter answers 409
    `credentials_would_move`, the only refusal the GUI can confirm with keep_credentials."""


RUNTIME_MAX_BYTES = 2 * 1024 * 1024
RUNTIME_REQUEST_TIMEOUT = 15
_RUNTIME_PATH = re.compile(r'/api/[A-Za-z0-9/_.{}-]{1,200}')
# An encoded query (urlencode output, e.g. location[directory]=...): no raw spaces, quotes or fragment characters.
_RUNTIME_QUERY = re.compile(r'[A-Za-z0-9_.%=&+~-]{0,1024}')


def runtime_call(install_root: Path, method: str, path: str, body=None, timeout: float = RUNTIME_REQUEST_TIMEOUT,
                 query: str = '', max_bytes: int = RUNTIME_MAX_BYTES):
    """One request to the live loopback OpenCode server. Never logs or echoes the request body or the secret.

    `query` is an already encoded query string (without the `?`), e.g. urllib.parse.urlencode output.

    Errors: no live server, connection failure or 5xx => RuntimeUnavailable (503); 404 => NotFound; any other 4xx
    => ProviderError carrying the runtime's own `message`. Empty success bodies return None.
    """
    import base64
    import urllib.error
    import urllib.request
    import managed_runtime
    if not _RUNTIME_PATH.fullmatch(path) or '..' in path:
        raise ManagementError('invalid runtime path')
    if not _RUNTIME_QUERY.fullmatch(query):
        raise ManagementError('invalid runtime query')
    try:
        url, password = managed_runtime.live_endpoint(install_root)
    except managed_runtime.ManagedRuntimeError as exc:
        # The message equals the detail: a stopped runtime is an ordinary state polled every few seconds, not a fault,
        # so it writes no journal line (log_worthy). An unreadable record keeps its cause in the chain for the operator.
        detail = public_text(exc, 'the OpenCode runtime record (server.json) could not be read')
        raise RuntimeUnavailable(detail, detail=detail) from exc
    except Exception as exc:
        raise RuntimeUnavailable(f'runtime record unreadable: {exc.__class__.__name__}') from exc
    headers = {'Authorization': 'Basic ' + base64.b64encode(f'opencode:{password}'.encode('utf-8')).decode('ascii')}
    data = None
    if body is not None:
        data = json.dumps(body).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    target = url + path + ('?' + query if query else '')
    request = urllib.request.Request(target, data=data, method=method, headers=headers)
    # An empty ProxyHandler: loopback must never be routed through an HTTP proxy from the environment.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(max_bytes + 1)
    except urllib.error.HTTPError as exc:
        # The submitted key or code is masked before the message is cut, so no part of it can survive at the cut.
        sent = [body[k] for k in ('key', 'code') if isinstance(body, dict) and isinstance(body.get(k), str)]
        raise _runtime_http_error(exc, (password, *sent, *(v for s in sent for v in _pasted_values(s)))) from None
    except (urllib.error.URLError, OSError, TimeoutError, http.client.HTTPException) as exc:
        # HTTPException (IncompleteRead, BadStatusLine) is not an OSError: a runtime killed mid-answer raises it.
        raise RuntimeUnavailable(f'runtime did not answer: {exc.__class__.__name__}') from None
    if len(raw) > max_bytes:
        raise RuntimeAnswerTooLarge('runtime answer is too large')
    if not raw:
        return None
    try:
        return json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise RuntimeUnavailable('runtime answered with invalid JSON') from None


def _runtime_http_error(exc, secrets=()):
    """Map one runtime HTTP error to the management refusal. The body is read bounded and only its message is kept."""
    if exc.code >= 500:
        return RuntimeUnavailable(f'runtime failed with HTTP {exc.code}')
    if exc.code == 404:
        return NotFound('the runtime has no such provider, connection or attempt')
    message = ''
    try:
        doc = json.loads(exc.read(64 * 1024).decode('utf-8'))
        if isinstance(doc, dict) and isinstance(doc.get('message'), str):
            message = _redact_text(doc['message'], secrets, limit=500)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        pass
    text = message or f'runtime refused the request (HTTP {exc.code})'
    return ProviderError(text, detail=text)


# ---------------------------------------------------------------- sessions (issue #125, slice A)
# Read-only views of OpenCode sessions through runtime_call. Scope: a session is exposed only when its directory is
# inside a configured project directory; anything else is NotFound. Unknown shapes normalize to None, never a crash.

SESSION_PAGE_DEFAULT = 50
SESSION_PAGE_MAX = 200
# Content caps (UTF-8 bytes, applied after redaction): prose and reasoning are kept whole up to 256 KiB; tool output,
# tool input strings, patches and shell text up to 64 KiB. SESSION_SCRUB_BYTES is the generic cap of _scrub_value.
SESSION_TEXT_BYTES = 256 * 1024
SESSION_TOOL_BYTES = 64 * 1024
SESSION_SCRUB_BYTES = 4000
SESSION_MESSAGES_DEFAULT = 50
SESSION_MESSAGES_MAX = 200
# A message page is much larger than a list page: the runtime answer is read up to this many bytes, and a page that
# still exceeds it is requested again with a smaller limit (the cursor stays the same, so paging remains correct).
RUNTIME_MESSAGES_MAX_BYTES = 8 * 1024 * 1024
SESSION_CHILD_MAX = 50
SESSION_ID = re.compile(r'ses_[A-Za-z0-9]{6,64}')
SESSION_ROLES = frozenset({'orchestrator', 'fixer', 'oracle', 'designer', 'explorer'})
SESSION_CURSOR = re.compile(r'[A-Za-z0-9_=-]{1,512}')
SESSION_FILTER_LIMIT = 200


def _session_id(value) -> str:
    if not isinstance(value, str) or not SESSION_ID.fullmatch(value):
        raise NotFound('no such session')
    return value


_NO_CUT = 1 << 30


def _cap(value, secrets=(), limit: int = SESSION_TEXT_BYTES):
    """Redact first (so a secret cannot straddle the cut), then cap by UTF-8 bytes; (value, truncated)."""
    if not isinstance(value, str):
        return None, False
    # The whole value is scrubbed before the cut (every pattern is linear), so no secret prefix survives a window edge.
    clean = _redact_text(value, secrets, limit=_NO_CUT)
    raw = clean.encode('utf-8')
    if len(raw) <= limit:
        return clean, False
    return raw[:limit].decode('utf-8', 'ignore'), True


def _runtime_secrets(install_root: Path) -> tuple:
    """The live runtime's password, for redaction only. Empty when the runtime record cannot be read."""
    import managed_runtime
    try:
        return (managed_runtime.live_endpoint(install_root)[1],)
    except Exception:
        return ()


def _failure_scrub(install_root: Path):
    """The redaction for recorded failure text (gh, git and OS errors) that lifecycle's project views show."""
    secrets = _runtime_secrets(install_root)
    return lambda text: _redact_text(text, secrets)


def _project_entries(install_root: Path) -> list:
    """The configured project entries (config.json), or an empty list when the file is missing or malformed."""
    doc = _json_file(install_root / 'config.json')
    entries = doc.get('projects') if isinstance(doc, dict) else None
    return entries if isinstance(entries, list) else []


def _in_scope(install_root: Path, directory, entries: list | None = None) -> str | None:
    """The configured project name whose directory contains `directory`, or None (out of scope).

    Both sides are resolved with realpath (symlinks and `..` are followed; `~` is expanded in the config), and the
    containment test compares whole path components, so `/a/proj2` is never inside `/a/proj`. A caller that checks many
    rows passes `entries` (from _project_entries) so config.json is read once."""
    if not isinstance(directory, str) or not os.path.isabs(directory):
        return None
    target = os.path.realpath(directory)
    for entry in (_project_entries(install_root) if entries is None else entries):
        if not isinstance(entry, dict) or not isinstance(entry.get('directory'), str):
            continue
        expanded = os.path.expanduser(entry['directory'])
        if not os.path.isabs(expanded):
            continue
        root = os.path.realpath(expanded)
        if target == root or target.startswith(root.rstrip(os.sep) + os.sep):
            return entry.get('name') if isinstance(entry.get('name'), str) else None
    return None


def _session_directory(doc: dict):
    location = doc.get('location')
    if isinstance(location, dict) and isinstance(location.get('directory'), str):
        return location['directory']
    return doc.get('directory') if isinstance(doc.get('directory'), str) else None


def _normalize_session(doc: dict, project: str, secrets=()) -> dict:
    """One OpenCode session envelope (pinned 2.5.1 shape) as the API view. Missing or odd fields are None."""
    time_doc = doc.get('time') if isinstance(doc.get('time'), dict) else {}
    tokens = doc.get('tokens') if isinstance(doc.get('tokens'), dict) else {}
    cache = tokens.get('cache') if isinstance(tokens.get('cache'), dict) else {}
    model = doc.get('model') if isinstance(doc.get('model'), dict) else {}
    title, title_cut = _cap(doc.get('title'), secrets, 500)
    # The controller's guarded title: "<project> <kind> #<n> [guard:<a>-<b>]". Parsed only from a configured project.
    # Only an Issue title carries a ticket (issue #357): a Renovate PR number or a selection is never shown as one.
    ticket = None
    match = re.search(r'^\S+ issue #(\d+)\s+\[guard:\d+-\d+\]$', title or '')
    if match:
        ticket = int(match.group(1))
    cost = doc.get('cost')
    return {
        'id': doc.get('id') if isinstance(doc.get('id'), str) else None,
        'parent_id': doc.get('parentID') if isinstance(doc.get('parentID'), str) else None,
        'project': project,
        'directory': _session_directory(doc),
        'title': title, 'title_truncated': title_cut,
        'role': doc.get('agent') if isinstance(doc.get('agent'), str) and doc.get('agent') in SESSION_ROLES else None,
        'model': {'id': _cap(model.get('id'), secrets, 200)[0], 'provider': _cap(model.get('providerID'), secrets, 200)[0],
                  'variant': _cap(model.get('variant'), secrets, 100)[0]},
        'outcome': _cap(doc.get('outcome'), secrets, 100)[0],
        'timing': {'created': _int_or_none(time_doc.get('created')), 'updated': _int_or_none(time_doc.get('updated')),
                   'busy': _int_or_none(time_doc.get('busy')), 'idle': _int_or_none(time_doc.get('idle'))},
        # Tokens and cost only when the runtime reports them (a zero-token session still reports zeros).
        'tokens': None if not tokens else {'input': _int_or_none(tokens.get('input')),
                                           'output': _int_or_none(tokens.get('output')),
                                           'reasoning': _int_or_none(tokens.get('reasoning')),
                                           'cache_read': _int_or_none(cache.get('read')),
                                           'cache_write': _int_or_none(cache.get('write'))},
        'cost': cost if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None,
        'ticket': ticket,
        'activity': _activity_view(title, project),
    }


def _session_doc(install_root: Path, session_id: str) -> dict:
    """The session envelope when it is in scope; NotFound otherwise (out of scope and unknown look the same)."""
    raw = runtime_call(install_root, 'GET', f'/api/session/{session_id}', timeout=RUNTIME_TIMEOUT)
    doc = raw.get('data') if isinstance(raw, dict) else None
    if not isinstance(doc, dict) or _in_scope(install_root, _session_directory(doc)) is None:
        raise NotFound('no such session')
    return doc


def _is_ticket_root(title: str | None, project: str, checkpoint: dict) -> bool:
    """True when the session's title is the controller's guarded root for the checkpoint: exactly
    "<project> <kind> #<number> [guard:<a>-<b>]" (controller_execution.py `--title`, opencode-project-safe.py
    `_root_title_pattern`). The project name and kind must match, not only the number, so another project's
    same-numbered root is not claimed."""
    number = _int_or_none(checkpoint.get('number'))
    kind = checkpoint.get('kind')
    if not isinstance(title, str) or number is None or not isinstance(kind, str) or not kind:
        return False
    expected = re.compile(r'^' + re.escape(project) + ' ' + re.escape(kind) + r' #' + str(number)
                          + r' \[guard:\d+-\d+\]$')
    return expected.fullmatch(title) is not None


def _association(install_root: Path, project: str, session_id: str, title: str | None) -> dict:
    """The controller's own link to a session. `state` is 'controller' when the session is this project's root
    for the checkpoint's ticket (its title names the checkpoint number) or the pending marker's session, 'other'
    when it is not, and 'unknown' when the store cannot be read (never reported as 'other')."""
    store, _problem = _open_store(install_root)
    if store is None:
        return {'state': 'unknown', 'pr_number': None}
    try:
        checkpoint, checkpoint_ok = _store_result(store, 'load_checkpoint', project)
        marker, marker_ok = _store_result(store, 'load_marker', project)
    finally:
        store.close()
    # A failed read is unknown, never other. A missing marker (None with ok) is a normal state: no pending work.
    if not (checkpoint_ok and marker_ok):
        return {'state': 'unknown', 'pr_number': None}
    checkpoint = checkpoint if isinstance(checkpoint, dict) else {}
    marker_session = marker.get('session_id') if isinstance(marker, dict) else None
    pr_number = _int_or_none(checkpoint.get('pr_number'))
    return {'state': 'controller' if marker_session == session_id or _is_ticket_root(title, project, checkpoint)
            else 'other', 'pr_number': pr_number}


def session_list(install_root: Path, *, project: str | None = None, cursor: str | None = None,
                 limit: int = SESSION_PAGE_DEFAULT) -> dict:
    """GET sessions: configured-project sessions only, cursor-paginated. Runtime down => RuntimeUnavailable.

    The runtime lists every session of its own; out-of-scope rows are dropped here, so a page can hold fewer
    than `limit` items. `cursor` continues the runtime's own listing.
    """
    if not 1 <= limit <= SESSION_PAGE_MAX:
        raise ManagementError(f'limit must be 1..{SESSION_PAGE_MAX}')
    if cursor is not None and not SESSION_CURSOR.fullmatch(cursor):
        raise ManagementError('invalid cursor')
    wanted = None
    if project is not None:
        wanted = _project_entry(install_root, project)['name']
    params = {'limit': limit, **({'cursor': cursor} if cursor else {})}
    doc = runtime_call(install_root, 'GET', '/api/session', timeout=RUNTIME_TIMEOUT,
                       query=urllib.parse.urlencode(params))
    rows = doc.get('data') if isinstance(doc, dict) and isinstance(doc.get('data'), list) else []
    secrets = _runtime_secrets(install_root)
    entries = _project_entries(install_root)  # read once for the whole page, as _session_descendants does
    items = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        project_name = _in_scope(install_root, _session_directory(row), entries)
        if project_name is None or (wanted is not None and project_name != wanted):
            continue
        items.append(_normalize_session(row, project_name, secrets))
    nxt = doc.get('cursor', {}).get('next') if isinstance(doc, dict) and isinstance(doc.get('cursor'), dict) else None
    return {'items': items, 'cursor': nxt if isinstance(nxt, str) else None,
            'truncated': isinstance(nxt, str)}


SESSION_DEPTH_MAX = 5
# Wall-clock budget for the whole child walk. Each listing gets the time left (capped at RUNTIME_TIMEOUT), so one detail
# request cannot wait minutes on a slow runtime.
SESSION_WALK_SECONDS = 8


def _session_descendants(install_root: Path, project: str, root_id: str, secrets) -> tuple[list, bool]:
    """Breadth-first walk of the child tree below `root_id`, bounded in size, depth and time, and in scope.

    Each node is one runtime listing (`parentID`). At most SESSION_CHILD_MAX descendants and SESSION_DEPTH_MAX levels
    are returned, and the walk stops when SESSION_WALK_SECONDS is used up. Each of these sets the truncated flag: a cap
    or the budget that is hit, a full listing page (which may hide more), a node whose listing failed (it is skipped),
    and a row listed under a parent it does not name. A row outside the project is dropped silently and never expanded
    (fail closed); it must not leak, so it does not change the flag. A seen-set stops cycles and repeated IDs. Each item
    carries its own `parent_id`. RuntimeUnavailable propagates; any other listing failure only skips that node.
    """
    items: list = []
    truncated = False
    seen = {root_id}
    frontier = [root_id]
    entries = _project_entries(install_root)
    deadline = time.monotonic() + SESSION_WALK_SECONDS
    for depth in range(SESSION_DEPTH_MAX):
        if not frontier:
            break
        next_frontier = []
        for parent in frontier:
            room = SESSION_CHILD_MAX - len(items)
            if room <= 0:
                return items, True
            budget = deadline - time.monotonic()
            if budget <= 0:
                return items, True
            try:
                raw = runtime_call(install_root, 'GET', '/api/session', timeout=min(RUNTIME_TIMEOUT, budget),
                                   query=urllib.parse.urlencode({'parentID': parent, 'limit': room}))
            except RuntimeUnavailable:
                raise
            except ManagementError:
                # One node's listing failed (not found, or refused by the runtime): skip that node, keep the walk.
                truncated = True
                continue
            rows = raw.get('data') if isinstance(raw, dict) and isinstance(raw.get('data'), list) else []
            if len(rows) >= room:
                # A full page may hide more children; the list is then shown as truncated, never as complete.
                truncated = True
            for row in rows:
                if not isinstance(row, dict) or _in_scope(install_root, _session_directory(row), entries) != project:
                    continue
                child_id = row.get('id')
                if not isinstance(child_id, str) or not SESSION_ID.fullmatch(child_id):
                    continue
                # The item must sit under the parent it was listed under, so the GUI tree matches the walk.
                if row.get('parentID') != parent:
                    truncated = True
                    continue
                if child_id in seen:
                    continue
                seen.add(child_id)
                items.append(_normalize_session(row, project, secrets))
                next_frontier.append(child_id)
        frontier = next_frontier
        if depth == SESSION_DEPTH_MAX - 1 and frontier:
            # Nodes exist at the last allowed level, and their children are not listed. The flag is conservative: it is
            # set even when those nodes have no children, so "truncated" means "may continue below the depth cap".
            truncated = True
    return items, truncated


def session_detail(install_root: Path, session_id: str) -> dict:
    """GET sessions/{id}: one in-scope session, its pr/ticket association and a bounded child tree."""
    sid = _session_id(session_id)
    doc = _session_doc(install_root, sid)
    project = _in_scope(install_root, _session_directory(doc))
    secrets = _runtime_secrets(install_root)
    view = _normalize_session(doc, project, secrets)
    child_items, children_truncated = _session_descendants(install_root, project, sid, secrets)
    association = _association(install_root, project, sid, doc.get('title') if isinstance(doc.get('title'), str) else None)
    return {'session': view, 'children': child_items,
            'children_truncated': children_truncated,
            'association': association['state'], 'pr_number': association['pr_number'],
            'ticket': view['ticket']}


_MESSAGE_TYPES = frozenset({'user', 'assistant', 'synthetic', 'system', 'skill', 'shell', 'compaction', 'idle',
                            'agent-switched', 'model-switched', 'location-switched'})
_TOOL_STATUSES = frozenset({'streaming', 'running', 'completed', 'error'})
_FILE_DIFF_STATUSES = frozenset({'added', 'deleted', 'modified'})
_DIFF_FILES_MAX = 50


def _scrub_str(value, secrets=(), limit: int = 200):
    """A redacted, capped string, or None. Used for every short field (names, ids, statuses, paths)."""
    return _cap(value, secrets, limit)[0]


def _one_of(value, allowed: frozenset):
    """The value when it is a string in `allowed`, else None. A non-string (even an unhashable one) never reaches the
    membership test."""
    return value if isinstance(value, str) and value in allowed else None


def _diff_file(row, secrets=()) -> dict | None:
    """One per-file diff from a tool's state.metadata (`files`): the FileDiff shape, redacted and bounded."""
    if not isinstance(row, dict):
        return None
    patch, patch_cut = _cap(row.get('patch'), secrets, SESSION_TOOL_BYTES)
    status = _one_of(row.get('status'), _FILE_DIFF_STATUSES)
    return {'file': _scrub_str(row.get('file'), secrets, 500), 'status': status,
            'additions': _int_or_none(row.get('additions')), 'deletions': _int_or_none(row.get('deletions')),
            'patch': patch, 'patch_truncated': patch_cut}


def _tool_part(part: dict, secrets=(), children=frozenset()) -> dict:
    """A tool call: its id, name, status, input, output, error, exit, file names and per-file diffs. Raw metadata is
    never passed through; only the named fields below leave the server (all redacted and bounded). A child session id
    is shown only when `children` (the page's verified children of this session, see `_child_session_ids`) holds it."""
    state = part.get('state') if isinstance(part.get('state'), dict) else {}
    status = _one_of(state.get('status'), _TOOL_STATUSES)
    # The streaming input is the raw, still-incomplete JSON string: it is not exposed. Other states keep the object.
    raw_input = state.get('input')
    input_doc = raw_input if isinstance(raw_input, dict) else None
    input_cut: list = []
    input_out = None if input_doc is None else _scrub_value(input_doc, secrets, SESSION_TOOL_BYTES, input_cut)
    content = state.get('content') if isinstance(state.get('content'), list) else []
    text_parts = [p for p in content if isinstance(p, dict) and isinstance(p.get('text'), str)]
    output, output_cut = _cap('\n'.join(p['text'] for p in text_parts), secrets, SESSION_TOOL_BYTES)
    file_names = [_scrub_str(p.get('name'), secrets, 500) for p in content
                  if isinstance(p, dict) and p.get('type') == 'file']
    error = state.get('error')
    message = error.get('message') if isinstance(error, dict) else error
    error_text, error_cut = _cap(message, secrets, 1000)
    metadata = state.get('metadata') if isinstance(state.get('metadata'), dict) else {}
    diffs_raw = metadata.get('files') if isinstance(metadata.get('files'), list) else []
    diffs = [d for d in (_diff_file(row, secrets) for row in diffs_raw[:_DIFF_FILES_MAX]) if d is not None]
    child = metadata.get('sessionID')
    return {'type': 'tool', 'id': _scrub_str(part.get('id'), secrets, 200),
            'name': _scrub_str(part.get('name'), secrets, 200), 'status': status,
            'input': input_out, 'input_truncated': bool(input_cut),
            'output': output, 'output_truncated': output_cut,
            'files': file_names, 'diffs': diffs, 'diffs_truncated': len(diffs_raw) > _DIFF_FILES_MAX,
            'error': error_text, 'error_truncated': error_cut,
            'exit': _int_or_none(metadata.get('exit')),
            'child_session_id': child if isinstance(child, str) and child in children else None}


def _normalize_part(part: dict, secrets=(), children=frozenset()) -> dict:
    """One content part. Text and reasoning keep their text (redacted, capped); a reasoning part says whether it
    completed. Tool parts keep the fields of `_tool_part`. Unknown kinds keep only their type."""
    kind = part.get('type') if isinstance(part.get('type'), str) else None
    if kind == 'text':
        text, cut = _cap(part.get('text'), secrets, SESSION_TEXT_BYTES)
        return {'type': 'text', 'text': text, 'truncated': cut}
    if kind == 'reasoning':
        text, cut = _cap(part.get('text'), secrets, SESSION_TEXT_BYTES)
        time_doc = part.get('time') if isinstance(part.get('time'), dict) else {}
        return {'type': 'reasoning', 'text': text, 'truncated': cut,
                'completed': _int_or_none(time_doc.get('completed')) is not None}
    if kind == 'tool':
        return _tool_part(part, secrets, children)
    return {'type': kind}


def _scrub_value(value, secrets=(), limit: int = SESSION_SCRUB_BYTES, cut: list | None = None):
    """A JSON value with every string redacted (tool input is shown as-is, so its strings must be scrubbed). Each string
    is redacted, then capped at `limit` UTF-8 bytes. Past 100 entries the rest is dropped and a '(truncated)' marker
    says so. Every cut (a string or a collection) appends True to `cut` when it is given, so a caller can flag it."""
    if isinstance(value, str):
        text, was_cut = _cap(value, secrets, limit)
        if was_cut and cut is not None:
            cut.append(True)
        return text
    if isinstance(value, dict):
        if len(value) > 100 and cut is not None:
            cut.append(True)
        out = {str(k)[:200]: (REDACTED if _is_credential_key(k) and v is not None
                              else _scrub_value(v, secrets, limit, cut))
               for k, v in list(value.items())[:100]}
        if len(value) > 100:
            out['(truncated)'] = True
        return out
    if isinstance(value, list):
        if len(value) > 100 and cut is not None:
            cut.append(True)
        out = [_scrub_value(v, secrets, limit, cut) for v in value[:100]]
        return out + ['(truncated)'] if len(value) > 100 else out
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return None


def _named(rows, secrets=(), limit: int = 200) -> list:
    """Names of up to 50 attachment-like rows (objects with a `name`), redacted; a non-list is an empty list."""
    if not isinstance(rows, list):
        return []
    return [_scrub_str(r.get('name'), secrets, limit) for r in rows[:50] if isinstance(r, dict)]


_TOKEN_CHARS = frozenset('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-./+=~:@%')


def _hold_back_token(text: str) -> str:
    """The text without its trailing unfinished credential-shaped run (ASCII letters, digits and `_-./+=~:@%`). Only that
    run is held back; prose (including non-ASCII) before it is kept, so the live text still grows. A backward scan, so
    the cost is linear in the text (a regex search would be quadratic on a long run that ends in another character)."""
    end = len(text)
    while end > 0 and text[end - 1] in _TOKEN_CHARS:
        end -= 1
    return text[:end]


def _unterminated_assignment(text: str) -> int | None:
    """Where the first credential assignment whose quoted value is still open at the end of the text starts (`password:
    "hunter`), or None. It is the masker's own value scan (`_credential_values`): an unclosed quoted value runs to the end
    of the text, so the live text from its key on is held until the value closes or the message completes."""
    for match, _end, closed in _credential_values(text):
        if not closed:
            return match.start('pre')
    return None


def _hold_back_live(text: str) -> str:
    """The live text without what may still become a secret: an unterminated quoted credential assignment (from its key
    on), then the trailing unfinished credential-shaped run. Completed text is never passed through this."""
    cut = _unterminated_assignment(text)
    return _hold_back_token(text if cut is None else text[:cut])


def _activity_view(title, project: str) -> dict | None:
    """The controller's activity in a guarded title: "<project> <kind> #<n> [guard:a-b]" (controller_execution.py
    `--title`, opencode-project-safe.py guard). Parsed only for this session's configured project. `kind` is the
    controller's activity kind (issue, renovate, selection); None for any other title."""
    if not isinstance(title, str) or not isinstance(project, str):
        return None
    match = re.fullmatch(re.escape(project) + r' (issue|renovate|selection) #(\d+) \[guard:\d+-\d+\]', title)
    if match is None:
        return None
    return {'kind': match.group(1), 'number': int(match.group(2))}


def _normalize_message(doc: dict, secrets=(), children=frozenset(), *, live_candidate: bool = False) -> dict:
    """One runtime message as the API view, for every runtime type the transcript needs. Unknown types keep only
    `type: null` and no content, so a newer runtime cannot put unrecognised payloads on the wire. `children` is the
    page's verified child session ids (see `_verified_children`). `live_candidate` is True only for a message that may
    still be streaming (the newest page, with no `idle` record after it): only then is its live text held back."""
    kind = doc.get('type') if isinstance(doc.get('type'), str) and doc.get('type') in _MESSAGE_TYPES else None
    time_doc = doc.get('time') if isinstance(doc.get('time'), dict) else {}
    model = doc.get('model') if isinstance(doc.get('model'), dict) else {}
    parts = doc.get('content') if isinstance(doc.get('content'), list) else []
    content: list = []
    # `finish` and `error` are on every message (null when the type has none), as before the transcript view.
    extra: dict = {'finish': None, 'error': None}
    if kind == 'user':
        text, cut = _cap(doc.get('text'), secrets, SESSION_TEXT_BYTES)
        content = [{'type': 'text', 'text': text, 'truncated': cut}]
        files = doc.get('files') if isinstance(doc.get('files'), list) else []
        extra['attachments'] = _named(files, secrets, 500)
        extra['agents'] = _named(doc.get('agents'), secrets, 200)
        extra['skills'] = _named(doc.get('skills'), secrets, 200)
    elif kind == 'assistant':
        # A message still streaming (no time.completed) has its live text in the last text part. That part's trailing
        # run of credential-shaped characters may be the start of a token, so it is held back until the message completes.
        # An unfinished message with a later `idle` record (an interrupted or aborted turn) is not live: its text is final.
        live = live_candidate and _int_or_none(time_doc.get('completed')) is None
        parts = [p for p in parts[:100] if isinstance(p, dict)]
        # Held back only when the live text is the message's LAST part: a finished text followed by a running tool
        # (or any later part) is complete, so its final word is not cut.
        last = len(parts) - 1
        if live and last >= 0 and parts[last].get('type') == 'text' and isinstance(parts[last].get('text'), str):
            parts[last] = {**parts[last], 'text': _hold_back_live(parts[last]['text'])}
        content = [_normalize_part(p, secrets, children) for p in parts]
        extra['finish'] = _scrub_str(doc.get('finish'), secrets, 100)
        extra['error'] = _error_view(doc.get('error'), secrets)
        extra['retry'] = _retry_view(doc.get('retry'), secrets)
        extra['cost'] = _number_or_none(doc.get('cost'))
    elif kind in ('synthetic', 'system', 'skill'):
        text, cut = _cap(doc.get('text'), secrets, SESSION_TEXT_BYTES)
        content = [{'type': 'text', 'text': text, 'truncated': cut}]
        extra['description'] = _scrub_str(doc.get('description'), secrets, 500)
        if kind == 'skill':
            extra['name'] = _scrub_str(doc.get('name'), secrets, 200)
    elif kind == 'shell':
        output = doc.get('output') if isinstance(doc.get('output'), dict) else None
        text = output.get('output') if output is not None else None
        out, cut = _cap(text, secrets, SESSION_TOOL_BYTES)
        content = [{'type': 'text', 'text': out, 'truncated': cut}]
        extra['command'], command_cut = _cap(doc.get('command'), secrets, SESSION_TOOL_BYTES)
        extra['status'] = _scrub_str(doc.get('status'), secrets, 100)
        extra['exit'] = _int_or_none(doc.get('exit'))
        extra['command_truncated'] = command_cut
    elif kind == 'compaction':
        extra['status'] = _scrub_str(doc.get('status'), secrets, 100)
        extra['reason'] = _scrub_str(doc.get('reason'), secrets, 100)
        summary, cut = _cap(doc.get('summary'), secrets, SESSION_TEXT_BYTES)
        content = [{'type': 'text', 'text': summary, 'truncated': cut}] if summary is not None else []
        extra['error'] = _error_view(doc.get('error'), secrets)
    elif kind == 'idle':
        extra['outcome'] = _scrub_str(doc.get('outcome'), secrets, 100)
        extra['error'] = _error_view(doc.get('error'), secrets)
    elif kind in ('agent-switched', 'model-switched', 'location-switched'):
        # Type only: the switch's own fields (agent names, model refs, paths) are not needed for the transcript.
        pass
    return {'id': _scrub_str(doc.get('id'), secrets, 200), 'type': kind,
            'role': doc.get('agent') if isinstance(doc.get('agent'), str) and doc.get('agent') in SESSION_ROLES else None,
            'model': {'id': _scrub_str(model.get('id'), secrets, 200), 'variant': _scrub_str(model.get('variant'), secrets, 100)},
            'time': {'created': _int_or_none(time_doc.get('created')), 'completed': _int_or_none(time_doc.get('completed'))},
            'content': content, **extra}


def _error_view(error, secrets=()) -> dict | None:
    """A structured session error (type, status, message), redacted and bounded; None when absent or not an object."""
    if not isinstance(error, dict):
        return None
    message, cut = _cap(error.get('message'), secrets, 1000)
    return {'type': _scrub_str(error.get('type'), secrets, 200), 'status': _int_or_none(error.get('status')),
            'message': message, 'message_truncated': cut}


def _retry_view(retry, secrets=()) -> dict | None:
    if not isinstance(retry, dict):
        return None
    return {'attempt': _int_or_none(retry.get('attempt')), 'at': _int_or_none(retry.get('at')),
            'error': _error_view(retry.get('error'), secrets)}


def _number_or_none(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _child_candidates(rows: list) -> set:
    """The child session ids that tool parts in this page name (`state.metadata.sessionID`), well-formed only."""
    found = set()
    for row in rows:
        for part in (row.get('content') if isinstance(row, dict) and isinstance(row.get('content'), list) else []):
            state = part.get('state') if isinstance(part, dict) and isinstance(part.get('state'), dict) else {}
            metadata = state.get('metadata') if isinstance(state.get('metadata'), dict) else {}
            child = metadata.get('sessionID')
            if isinstance(child, str) and SESSION_ID.fullmatch(child):
                found.add(child)
    return found


def _verified_children(install_root: Path, sid: str, project: str, candidates: set) -> frozenset:
    """The candidates that are children of `sid` in this project. One bounded `parentID` listing, run only when the page
    names a child. A failed listing, or an id not in it (or out of scope), yields no child: fail closed."""
    if not candidates:
        return frozenset()
    try:
        raw = runtime_call(install_root, 'GET', '/api/session', timeout=RUNTIME_TIMEOUT,
                           query=urllib.parse.urlencode({'parentID': sid, 'limit': 200}))
    except ManagementError:
        return frozenset()
    rows = raw.get('data') if isinstance(raw, dict) and isinstance(raw.get('data'), list) else []
    entries = _project_entries(install_root)
    listed = {row['id'] for row in rows
              if isinstance(row, dict) and row.get('parentID') == sid and isinstance(row.get('id'), str)
              and SESSION_ID.fullmatch(row['id'])
              and _in_scope(install_root, _session_directory(row), entries) == project}
    return frozenset(candidates & listed)


def session_messages(install_root: Path, session_id: str, *, cursor: str | None = None,
                     limit: int = SESSION_MESSAGES_DEFAULT) -> dict:
    """One page of messages, oldest first. Without a cursor it is the newest `limit` messages; with a cursor it is the
    page of older messages before that cursor (the runtime's cursor carries its own order, so `order` is never sent
    with it). `cursor` in the result is the token for the next older page, or None when there is none."""
    sid = _session_id(session_id)
    project = _in_scope(install_root, _session_directory(_session_doc(install_root, sid)))
    if not 1 <= limit <= SESSION_MESSAGES_MAX:
        raise ManagementError(f'limit must be 1..{SESSION_MESSAGES_MAX}')
    if cursor is not None and not SESSION_CURSOR.fullmatch(cursor):
        raise ManagementError('invalid cursor')
    secrets = _runtime_secrets(install_root)
    size = limit
    while True:
        params = {'limit': size, **({'cursor': cursor} if cursor else {'order': 'desc'})}
        try:
            doc = runtime_call(install_root, 'GET', f'/api/session/{sid}/message', timeout=RUNTIME_TIMEOUT,
                               query=urllib.parse.urlencode(params), max_bytes=RUNTIME_MESSAGES_MAX_BYTES)
            break
        except RuntimeAnswerTooLarge:
            # An oversized answer is retried with half the rows; the cursor is unchanged, so no row is skipped or repeated.
            if size == 1:
                raise
            size = max(1, size // 2)
    rows = doc.get('data') if isinstance(doc, dict) and isinstance(doc.get('data'), list) else []
    nxt = doc.get('cursor', {}).get('next') if isinstance(doc, dict) and isinstance(doc.get('cursor'), dict) else None
    # The runtime lists newest first; the API returns the page oldest first, as the transcript reads.
    children = _verified_children(install_root, sid, project, _child_candidates(rows))
    # The live hold-back is for the newest page only. Rows are newest first: an `idle` record at a smaller index is newer
    # than the row, so that row's turn has ended (an interrupted message has no completion but is not live).
    # `newer_idle[i]` is True when a row with a smaller index (newer) is an `idle` record.
    newer_idle = []
    seen_idle = False
    for r in rows:
        newer_idle.append(seen_idle)
        if isinstance(r, dict) and r.get('type') == 'idle':
            seen_idle = True
    items = [_normalize_message(r, secrets, children, live_candidate=not cursor and not newer_idle[index])
             for index, r in reversed(list(enumerate(rows))) if isinstance(r, dict)]
    # The runtime sets `next` on every non-empty page. It is the next OLDER page only when this page was full: a short
    # page is the last one, so the cursor is null there and `truncated` is false.
    nxt_token = nxt if isinstance(nxt, str) and len(rows) >= size else None
    return {'items': items, 'cursor': nxt_token, 'truncated': nxt_token is not None}


# The runtime sends `: heartbeat` about every 15 s on an idle /api/event. The read timeout sits above that, so an idle but
# healthy stream never times out. A timeout is a broken stream: a timed-out HTTP response cannot be read again.
SESSION_EVENT_IDLE_SECONDS = 20
SESSION_SCOPE_CACHE_MAX = 512  # per connection: bounded memory on a long-lived stream


def session_events(install_root: Path, still_open, max_seconds: float):
    """Live notifications for in-scope sessions over one connection to the runtime's /api/event. Nothing is stored.

    Yields {'type': 'connected'} first, then {'type': <runtime event type>, 'sessionID': <id>} for in-scope sessions
    only, and None for each heartbeat comment (web_app forwards it as `: keepalive`, so an idle browser stream stays
    open). {'type': 'unavailable'} comes before the generator ends when the runtime cannot be reached, its stream ends,
    or no line arrives within SESSION_EVENT_IDLE_SECONDS (a timed-out response is never read again). Heartbeats also
    re-check `still_open()` and `max_seconds` about every 15 s on an idle stream.
    Ends when `still_open()` turns False or after `max_seconds`.
    """
    import base64
    import managed_runtime
    try:
        url, password = managed_runtime.live_endpoint(install_root)
    except Exception:
        yield {'type': 'unavailable'}
        return
    token = base64.b64encode(f'opencode:{password}'.encode('utf-8')).decode('ascii')
    request = urllib.request.Request(url + '/api/event', headers={'Authorization': 'Basic ' + token,
                                                                  'Accept': 'text/event-stream'})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        response = opener.open(request, timeout=SESSION_EVENT_IDLE_SECONDS)
    except (urllib.error.URLError, OSError, ValueError):
        yield {'type': 'unavailable'}
        return
    started = time.monotonic()
    scope: dict[str, bool] = {}  # this connection's scope verdicts only: never shared, never persisted
    yield {'type': 'connected'}
    with response:
        while still_open() and time.monotonic() - started < max_seconds:
            try:
                line = response.readline()
            except OSError:  # includes TimeoutError: no line within SESSION_EVENT_IDLE_SECONDS, so the stream is broken
                yield {'type': 'unavailable'}
                return
            if not line:
                yield {'type': 'unavailable'}
                return
            if line.startswith(b':'):
                yield None  # a heartbeat comment: web_app forwards it as `: keepalive`, so the browser sees the stream alive
                continue
            if not line.startswith(b'data:'):
                continue
            try:
                event = json.loads(line[5:].decode('utf-8'))
            except (UnicodeDecodeError, ValueError, RecursionError):
                continue
            data = event.get('data') if isinstance(event, dict) else None
            sid = data.get('sessionID') if isinstance(data, dict) else None
            kind = event.get('type') if isinstance(event, dict) else None
            if not isinstance(sid, str) or not SESSION_ID.fullmatch(sid) or not isinstance(kind, str):
                continue
            # Scope decisions are cached for this one connection only (local, never shared or persisted), so a busy
            # stream does not make one runtime call per event. Only definitive answers are cached: an in-scope session
            # or a not-found/out-of-scope one. A failed lookup ends the stream as unavailable and caches nothing, so an
            # unknown session is never forwarded. Past SESSION_SCOPE_CACHE_MAX ids, lookups simply run again.
            if sid in scope:
                verdict = scope[sid]
            else:
                try:
                    _session_doc(install_root, sid)
                    verdict = True
                except NotFound:
                    verdict = False
                except Exception:
                    # Fail closed: any other failure of the scope lookup (runtime, 4xx, bad shape) ends the stream.
                    yield {'type': 'unavailable'}
                    return
                if len(scope) < SESSION_SCOPE_CACHE_MAX:
                    scope[sid] = verdict
            if verdict:
                yield {'type': kind[:80], 'sessionID': sid}


def session_diff(install_root: Path, session_id: str) -> dict:
    sid = _session_id(session_id)
    _session_doc(install_root, sid)
    doc = runtime_call(install_root, 'GET', f'/api/session/{sid}/diff', timeout=RUNTIME_TIMEOUT)
    rows = doc.get('data') if isinstance(doc, dict) and isinstance(doc.get('data'), list) else []
    secrets = _runtime_secrets(install_root)
    files = []
    for row in rows[:200]:
        if not isinstance(row, dict):
            continue
        patch, cut = _cap(row.get('patch'), secrets, 64 * 1024)
        files.append({'file': _cap(row.get('file'), secrets, 500)[0], 'status': _cap(row.get('status'), secrets, 100)[0],
                      'additions': _int_or_none(row.get('additions')), 'deletions': _int_or_none(row.get('deletions')),
                      'patch': patch, 'patch_truncated': cut})
    return {'files': files, 'truncated': len(rows) > 200}


# ---------------------------------------------------------------- unified logs and troubleshooting (issue #125, slice A)
# Read-only. journalctl runs as a fixed argv (never a shell); every filter is validated before argv is built, so no
# value can become an option. Stdout is bounded and the call has a timeout; failure is `available: false`, not a 500.

LOG_UNITS = {'controller': UNIT_CONTROLLER, 'runtime': UNIT_RUNTIME, 'web': UNIT_WEB}
LOG_SOURCES = frozenset({'controller', 'runtime', 'web', 'engram'})
LOG_LIMIT_DEFAULT = 200
LOG_LIMIT_MAX = 500
LOG_MESSAGE_BYTES = 2000
LOG_STDOUT_BYTES = 4 * 1024 * 1024
LOG_TIMEOUT = 10  # per journalctl call
LOG_WALK_SECONDS = 12  # one deadline for the whole multi-batch walk (capped by the caller's remaining budget)
LOG_BATCHES = 5  # severity/project filtering reads at most this many journalctl batches per response
LOG_BATCH_MIN_ROWS = 200  # rows per batch: sparse filters walk fewer batches (max(limit, 200) + the probe row)
LOG_SEVERITY = {'emerg': 0, 'alert': 1, 'crit': 2, 'err': 3, 'error': 3, 'warning': 4, 'warn': 4,
                'notice': 5, 'info': 6, 'debug': 7}
LOG_EPOCH_MIN = 0  # 1970-01-01; since/until are integer epoch seconds (see logs_read)
LOG_EPOCH_MAX = 4_102_444_800  # 2100-01-01
LOG_CURSOR = re.compile(r's=[0-9a-f]{1,64};[ -~]{0,512}')
_LOG_WORD = re.compile(r'\b(EMERG|ALERT|CRITICAL|CRIT|ERROR|ERR|WARNING|WARN|NOTICE|INFO|DEBUG)\b')


def _log_severity_filter(value) -> int | None:
    """The numeric PRIORITY ceiling for `severity=<name>` (entries at or above it in severity)."""
    if value is None:
        return None
    if not isinstance(value, str) or value.lower() not in LOG_SEVERITY:
        raise ManagementError('invalid severity')
    return LOG_SEVERITY[value.lower()]


def _log_level(entry: dict) -> tuple[int | None, str | None]:
    """(PRIORITY, LEVEL word) of one journal entry; each is None when absent or unreadable."""
    priority = entry.get('PRIORITY')
    try:
        number = int(priority) if priority is not None else None
    except (TypeError, ValueError):
        number = None
    word = None
    message = entry.get('MESSAGE') if isinstance(entry.get('MESSAGE'), str) else ''
    match = _LOG_WORD.search(message)
    if match:
        word = match.group(1)
    return number, word


def _log_entry_view(entry: dict, source: str, secrets) -> dict | None:
    """One journal entry in the API shape. Redacted and capped. None for a malformed row."""
    cursor = entry.get('__CURSOR')
    if not isinstance(cursor, str):
        return None
    number, word = _log_level(entry)
    raw_message = entry.get('MESSAGE')
    if isinstance(raw_message, list):
        raw_message = bytes(raw_message).decode('utf-8', 'replace') if all(isinstance(b, int) for b in raw_message) else ''
    message, cut = _cap(raw_message if isinstance(raw_message, str) else '', secrets, LOG_MESSAGE_BYTES)
    try:
        realtime = int(entry.get('__REALTIME_TIMESTAMP'))
    except (TypeError, ValueError):
        realtime = None
    return {'cursor': cursor, 'time': realtime, 'source': source, 'priority': number, 'level': word,
            'message': message, 'truncated': cut}


def _log_rank(view: dict) -> int | None:
    """Severity rank (0 most severe). The Python LEVEL word wins: units write plain stdout/stderr, so journald stores
    their ERROR lines and tracebacks as PRIORITY=6 (info). PRIORITY is the fallback when no word is present."""
    if view['level'] is not None:
        word = view['level'].lower()
        return LOG_SEVERITY.get('crit' if word == 'critical' else word)
    return view['priority']


def _log_matches(view: dict, *, severity_max: int | None, project: str | None) -> bool:
    """Severity by _log_rank. Project: the configured name as a whole word in the message (the controller prefixes
    its lines with the project name)."""
    if severity_max is not None:
        rank = _log_rank(view)
        if rank is None or rank > severity_max:
            return False
    if project is not None and not re.search(r'(?<![A-Za-z0-9_.-])' + re.escape(project) + r'(?![A-Za-z0-9_.-])',
                                             view['message']):
        return False
    return True


def _journal_argv(units: list[str], *, since: str | None, until: str | None, after: str | None,
                  older: str | None, limit: int) -> list[str]:
    """One fixed argv. `older` starts at that cursor walking newest-first (paging back); `after` continues forward
    (live tail). Every value is validated by the caller and passed as one `--name=value` token, never a separate word.

    Severity is never passed to journalctl: units write plain stdout/stderr, so their ERROR lines carry PRIORITY=6.
    Severity and project are filtered in Python over bounded batches (logs_read)."""
    # The attribution fields are listed because --output-fields limits what is printed. USER_UNIT is set for user-manager
    # failures (`_SYSTEMD_USER_UNIT=init.scope` with `USER_UNIT=<unit>`), which _SYSTEMD_USER_UNIT alone misses.
    argv = ['journalctl', '--user', '-o', 'json', '--no-pager',
            '--output-fields=MESSAGE,PRIORITY,__REALTIME_TIMESTAMP,_SYSTEMD_USER_UNIT,USER_UNIT', f'--lines={limit}']
    # A live tail (`after`) reads forward: the entries newer than the cursor, oldest first, as journalctl defines
    # --after-cursor. Paging back (`older`, or no cursor) reads newest first.
    if after is None:
        argv.append('--reverse')
    # journalctl refuses --since together with any cursor (exit 1), so --since is sent only on a batch with no cursor.
    # The caller stops a walk at the `since` bound itself (every batch), so the cursor batches never need it.
    if since is not None and older is None and after is None:
        argv.append(f'--since=@{since}')
    if until is not None:
        argv.append(f'--until=@{until}')
    if older is not None:
        argv.append(f'--cursor={older}')
    if after is not None:
        argv.append(f'--after-cursor={after}')
    # Matches go last (positional words). Matches on one field are ORed; `+` (its own word) ORs the two groups, so a
    # unit matches on either attribution field: (_SYSTEMD_USER_UNIT is a unit) OR (USER_UNIT is a unit).
    argv += [f'_SYSTEMD_USER_UNIT={unit}' for unit in units]
    argv.append('+')
    argv += [f'USER_UNIT={unit}' for unit in units]
    return argv


def _run_journal(argv: list[str], *, timeout: float | None = None) -> tuple[list | None, str | None]:
    """(entries, None) on success; (None, reason) when journalctl is missing, times out, overflows or fails.

    Stdout is read with selectors against the remaining deadline (a silent child cannot block past LOG_TIMEOUT), and
    past LOG_STDOUT_BYTES the process is killed. A timeout or cap kill is never an empty success.
    """
    import selectors
    import shutil
    if shutil.which(argv[0]) is None:
        return None, 'journalctl not found'
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    except OSError:
        return None, 'journal could not be started'
    chunks, size = [], 0
    deadline = time.monotonic() + (LOG_TIMEOUT if timeout is None else timeout)
    selector = selectors.DefaultSelector()
    try:
        selector.register(proc.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _kill_and_reap(proc)
                return None, 'journal read timed out'
            if not selector.select(remaining):
                continue  # nothing yet: the deadline check above decides
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                break
            size += len(chunk)
            if size > LOG_STDOUT_BYTES:
                _kill_and_reap(proc)
                return None, 'journal output too large'
            chunks.append(chunk)
        try:
            code = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            _kill_and_reap(proc)
            return None, 'journal read timed out'
    finally:
        selector.close()
        if proc.poll() is None:
            _kill_and_reap(proc)
        _close_pipe(proc)
    if code != 0:
        return None, 'journal unreadable'
    entries = []
    for line in b''.join(chunks).decode('utf-8', 'replace').splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries, None


def logs_read(install_root: Path, *, sources=None, project=None, severity=None, since=None, until=None,
              after=None, older=None, limit: int = LOG_LIMIT_DEFAULT, budget: float | None = None) -> dict:
    """GET logs: always newest first, filtered and bounded. Sources: controller, runtime, web, engram.

    `older` (the oldest returned entry) pages back; `newest` (the newest returned entry) is the `after` cursor for a live
    tail. `after` reads forward in journal order and is reversed here, so the items never change order.
    """
    if not 1 <= limit <= LOG_LIMIT_MAX:
        raise ManagementError(f'limit must be 1..{LOG_LIMIT_MAX}')
    wanted = set(LOG_SOURCES if sources is None else sources)
    if not wanted <= LOG_SOURCES or not wanted:
        raise ManagementError('invalid sources')
    # since/until are absolute epoch seconds (the GUI converts its time inputs). Digits only, a sane range: they reach
    # journalctl as `--since=@<n>`, and the walk compares them with __REALTIME_TIMESTAMP (microseconds).
    for name, value in (('since', since), ('until', until)):
        if value is not None and not (isinstance(value, int) and not isinstance(value, bool)
                                      and LOG_EPOCH_MIN <= value <= LOG_EPOCH_MAX):
            raise ManagementError(f'invalid {name}')
    if since is not None and until is not None and since > until:
        raise ManagementError('invalid since: after until')
    for name, value in (('older', older), ('after', after)):
        if value is not None and (not isinstance(value, str) or not LOG_CURSOR.fullmatch(value)):
            raise ManagementError(f'invalid {name} cursor')
    if older is not None and after is not None:
        raise ManagementError('older and after cannot be combined')
    severity_max = _log_severity_filter(severity)
    canonical = None if project is None else _project_entry(install_root, project)['name']
    units = sorted({LOG_UNITS[s] for s in wanted if s in LOG_UNITS} | ({UNIT_CONTROLLER} if 'engram' in wanted else set()))
    secrets = _runtime_secrets(install_root)
    # Severity and project are filtered here, so a page can be short of matches in one batch. Batches are read in a
    # bounded walk: up to LOG_BATCHES reads, each continuing from the last raw row scanned. Each batch reads one probe
    # row beyond its share, and `older` drops its boundary row, so the walk never repeats or skips an entry.
    # One walk, one direction. `after` walks forward (journal order); otherwise backward from `older` (or the newest
    # row). Each batch reads `limit` rows plus one: the probe that shows more rows exist. `older` adds the boundary row
    # (`--cursor=` starts AT it), so it reads one more. The walk continues from the last row it examined, so no row is
    # examined twice and no match is skipped. At most LOG_BATCHES batches run.
    forward = after is not None
    cursor = after if forward else older
    # Batch size: at least 200 rows (N4), so a sparse filter walks fewer batches; the probe row is one more.
    per_batch = max(limit, LOG_BATCH_MIN_ROWS)
    # `since` is a bound, not a cursor: a backward walk stops at the first row older than it (every batch, not only
    # the first), so a cursor batch never needs --since (journalctl refuses the pair).
    since_us = None if since is None or forward else since * 1_000_000
    walk_deadline = time.monotonic() + (LOG_WALK_SECONDS if budget is None else min(LOG_WALK_SECONDS, budget))
    found, examined, truncated = [], [], True
    succeeded = False
    for _ in range(LOG_BATCHES):
        read = per_batch + (2 if cursor is not None and not forward else 1)
        left = walk_deadline - time.monotonic()
        if left <= 0 and succeeded:
            break  # the walk's time is up after a good batch: return what there is, honestly truncated
        raw, problem = _run_journal(_journal_argv(units, since=since, until=until, after=cursor if forward else None,
                                                  older=None if forward else cursor, limit=read),
                                    timeout=min(LOG_TIMEOUT, max(left, 0.01)))
        if raw is None:
            if not succeeded:
                return {'available': False, 'reason': problem, 'items': [], 'older': None, 'newest': None,
                        'truncated': False}
            break  # a later batch failed or timed out: keep the earlier batches, truncated
        succeeded = True
        exhausted = len(raw) < read  # a short batch: the journal has no further rows in this direction
        rows = raw
        if not forward and cursor is not None and rows and rows[0].get('__CURSOR') == cursor:
            rows = rows[1:]  # the boundary row was examined by the previous batch
        done = False
        for index, row in enumerate(rows):
            if since_us is not None and _realtime_us(row) is not None and _realtime_us(row) < since_us:
                exhausted, rows, done = True, rows[:index], False  # older than the bound: the walk is over
                break
            if isinstance(row.get('__CURSOR'), str):
                examined.append(row['__CURSOR'])
            source = _log_source(row, wanted)
            view = None if source is None else _log_entry_view(row, source, secrets)
            if view is not None and _log_matches(view, severity_max=severity_max, project=canonical):
                found.append(view)
            if len(found) == limit:
                truncated = index + 1 < len(rows) or not exhausted
                done = True
                break
        if done:
            break
        if exhausted:
            truncated = False
            break
        next_cursor = rows[-1].get('__CURSOR') if rows else None
        if not isinstance(next_cursor, str):
            break  # cannot continue honestly: truncated stays True
        cursor = next_cursor
    if forward:
        found.reverse()  # the forward walk collected oldest first; every page is returned newest first
    newest = examined[-1] if forward and examined else (examined[0] if examined else None)
    oldest = examined[0] if forward and examined else (examined[-1] if examined else None)
    return {'available': True, 'reason': None, 'items': found, 'older': oldest, 'newest': newest,
            'truncated': truncated}


def _realtime_us(row: dict) -> int | None:
    """The journal's realtime stamp in microseconds, or None when absent or unreadable."""
    try:
        return int(row.get('__REALTIME_TIMESTAMP'))
    except (TypeError, ValueError):
        return None


def _log_source(entry: dict, wanted: set) -> str | None:
    """The source of one entry: the controller unit's Engram lines are source `engram`; other units keep their name.
    A user-manager failure (`_SYSTEMD_USER_UNIT=init.scope`) is attributed by USER_UNIT."""
    unit = entry.get('_SYSTEMD_USER_UNIT')
    if unit == 'init.scope' and isinstance(entry.get('USER_UNIT'), str):
        unit = entry['USER_UNIT']
    if unit == UNIT_CONTROLLER:
        message = entry.get('MESSAGE') if isinstance(entry.get('MESSAGE'), str) else ''
        if 'engram' in message.lower():
            return 'engram' if 'engram' in wanted else None
        return 'controller' if 'controller' in wanted else None
    for name, value in LOG_UNITS.items():
        if unit == value:
            return name if name in wanted else None
    return None


TROUBLESHOOTING_BUDGET = 12  # seconds for the whole document; a section not started in time is skipped, not waited for


def troubleshooting(install_root: Path, now: float | None = None, *, clock=time.monotonic) -> dict:
    """GET troubleshooting: fault-isolated sections. Each piece is its own try; a failure is unknown, never a 500.

    The whole document has TROUBLESHOOTING_BUDGET seconds. A section that cannot start before the deadline is reported
    as skipped; timeout-taking helpers get the time left (min of their own timeout and the remainder). The budget bounds
    section starts and the journal/runtime calls that take a timeout; a unit-state read inside a section is not bounded
    by it separately.

    Passive: reads status, Engram diagnostics, the lock and per-project diagnostics. Never writes, tests or starts.
    """
    import managed_runtime
    now = time.time() if now is None else now
    out = {'generated_at': int(now)}
    deadline = clock() + TROUBLESHOOTING_BUDGET

    def section(name, fn):
        if clock() >= deadline:
            out[name] = {'state': 'unknown', 'reason': 'skipped: troubleshooting time budget exhausted'}
            return
        try:
            out[name] = fn()
        except Exception as exc:
            out[name] = {'state': 'unknown', 'reason': exc.__class__.__name__}

    # One activity-probe deadline for the whole document: status, projects and every project's diagnostics share it, and
    # it never runs past the page's own remaining budget (the web client aborts the request at 15 s).
    import lifecycle
    # The probes compare against time.monotonic(), so the page's remaining budget is converted to that clock here.
    probe_deadline = time.monotonic() + min(lifecycle.STATUS_PROBE_SECONDS, _budget_left(deadline, clock))
    section('status', lambda: status(install_root, now, probe_deadline))
    section('engram', lambda: engram(install_root))

    def versions():
        lock = managed_runtime.load_lock(install_root)
        return {name: {'version': comp.get('version')} for name, comp in lock.get('components', {}).items()
                if isinstance(comp, dict)}

    section('components', versions)

    def runtime_section():
        try:
            return {'state': 'live', **runtime_probe(install_root, timeout=_budget_left(deadline, clock))}
        except RuntimeUnavailable as exc:
            return {'state': 'unavailable', 'reason': _redact_text(exc.detail, _runtime_secrets(install_root), limit=200)}

    section('runtime', runtime_section)
    section('controller', lambda: {'unit': _unit_summary(unit_state(UNIT_CONTROLLER))})

    def project_rows():
        rows = []
        for entry in projects(install_root, now, probe_deadline):
            name = entry['name']
            row = {'name': name, 'state': entry['state']}
            try:
                diag = project_diagnostics(install_root, name, now, probe_deadline)
                row['recovery'] = {'pending': diag.get('recovery_request', {}).get('pending'),
                                   'latest_result': diag.get('recovery_request', {}).get('latest_result')}
            except ManagementError as exc:
                row['recovery'] = {'state': 'unknown', 'reason': _redact_text(exc.detail, _runtime_secrets(install_root), limit=200)}
            rows.append(row)
        return rows

    section('projects', project_rows)

    def latest_errors():
        logs = logs_read(install_root, severity='err', limit=20, budget=_budget_left(deadline, clock))
        # `truncated`: more errors may exist beyond the bounded walk (the batch cap or the walk deadline stopped it).
        return {'available': logs['available'], 'reason': logs['reason'], 'items': logs['items'],
                'truncated': logs['truncated']}

    section('logs', latest_errors)
    # The boundary: every text field of the document passes the one shared scrubber (credential-named keys masked).
    return _scrub_value(out, _runtime_secrets(install_root))


# ---------------------------------------------------------------- settings (slice B)
# One write path for the form (PATCH) and the advanced JSON (PUT): load under the locks, restore redacted
# placeholders from the current document, refuse identity and project add/remove, validate, then CAS-write.

REDACTED = '********'
IDENTITY_FIELDS = frozenset({'name', 'repo', 'directory', 'project_owner', 'project_number', 'bootstrap_issue',
                             'standard_version'})


class SettingsError(ManagementError):
    """A refused settings write (invalid document, identity change, placeholder without a stored value)."""


class SettingsConflict(SettingsError):
    """config.json changed since the revision the client read (409 conflict)."""


class SettingsBusy(SettingsError):
    """onboarding.lock or lifecycle.lock is held by another operation (409 busy)."""


class ApplyBusy(SettingsBusy):
    """An apply transient unit is already loaded or running (409 busy)."""


def config_revision(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


_CONTROLLER = None


def _controller_module():
    """autonomy-controller.py loaded once, for its validate_config (the one config rule).

    Cached: its controller_*.py parts stay in sys.modules, so loading the file again after an update would pair a new
    entry point with the old parts in a web process that has not restarted.
    """
    global _CONTROLLER
    if _CONTROLLER is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location('autocontroller_settings', PROGRAM_ROOT / 'autonomy-controller.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _CONTROLLER = module
    return _CONTROLLER


CREDENTIAL_WORDS = frozenset({'KEY', 'APIKEY', 'AUTH', 'AUTHORIZATION', 'BEARER', 'COOKIE', 'PASSPHRASE', 'PWD',
                              'SECRET', 'TOKEN', 'PASSWORD'})


def _key_name(key) -> str:
    """A key in one comparable form: camelCase split, non-alphanumerics to '_', upper case (`tokenValue` -> TOKEN_VALUE)."""
    return re.sub(r'[^A-Za-z0-9]+', '_', re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', str(key))).strip('_').upper()


def _is_credential(key) -> bool:
    """Credential-named keys in camelCase, snake_case or header form (apiKey, api_key, x-api-key, Authorization, Set-Cookie).

    The managed runtime's env rule (substring: `credentials`, `privateKey`, `X_API_KEY`), or the LAST word of the name
    in CREDENTIAL_WORDS (`passphrase`, `Set-Cookie`), or a name ending in APIKEY. Narrow on purpose: `keyLabel`,
    `authMode`, `cookie_dir`, `private_repos` and `keyboard` stay visible."""
    import managed_runtime
    name = _key_name(key)
    return (managed_runtime.is_credential_env(name) or name.rsplit('_', 1)[-1] in CREDENTIAL_WORDS
            or name.endswith('APIKEY'))


_USAGE_COUNT_KEY = re.compile(r'(?:^|_)TOKENS$|TOKEN_(?:COUNT|BUDGET)')


def _is_credential_key(key) -> bool:
    """Diagnostics (tool input, the text scrub): `_is_credential` (the same substring rule) minus usage counts such as
    `tokens`, `max_tokens`, `token_count` and `token_budget`. Provider and MCP code keep `_is_credential` unchanged."""
    return _is_credential(key) and _USAGE_COUNT_KEY.search(_key_name(key)) is None


def _is_custom(entry) -> bool:
    """A custom provider: a managed entry with its own npm/compatibility package. Known providers have no package."""
    return isinstance(entry, dict) and isinstance(entry.get('package'), str)


def redact(value, key=None, secret=False):
    """A copy where every non-empty string under a credential-named key is the placeholder, never the value.
    Objects and lists under such a key are walked with the flag inherited, so their non-string leaves stay visible.

    Every `baseURL` key, at any depth (provider, model or settings), is masked as well: its userinfo, query and fragment
    become placeholders (_mask_url). A non-string value there is a placeholder too, because it can carry a credential."""
    secret = secret or (key is not None and _is_credential(key))
    if key == 'baseURL' and value not in (None, '', {}, []):
        return _mask_url(value) if isinstance(value, str) else REDACTED
    if isinstance(value, dict):
        return {k: redact(v, k, secret) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, key, secret) for v in value]
    if secret and isinstance(value, str) and value:
        return REDACTED
    return value


def _restore(incoming, current, key=None, secret=False):
    """Put back the stored leaf wherever the client sent the placeholder (the same inherited flag as redact). A
    placeholder with no stored string is refused.

    List placeholders restore by position: element i takes the stored element i."""
    secret = secret or (key is not None and _is_credential(key))
    if incoming == REDACTED and secret:
        if not (isinstance(current, str) and current):
            raise SettingsError(f'{key} is redacted but has no stored value; send the real value')
        return current
    if key == 'baseURL' and current not in (None, '', {}, []) and incoming == redact({'baseURL': current})['baseURL']:
        # The masked display value came back unchanged (at any depth, and for a non-string stored value too): keep the
        # stored endpoint as it is.
        return current
    if isinstance(incoming, dict):
        base = current if isinstance(current, dict) else {}
        return {k: _restore(v, base.get(k), k, secret) for k, v in incoming.items()}
    if isinstance(incoming, list):
        base = current if isinstance(current, list) else []
        return [_restore(v, base[i] if i < len(base) else None, key, secret) for i, v in enumerate(incoming)]
    return incoming


# Top-level keys that the web settings path never writes: they belong to onboarding, install or the operator's
# runtime wiring (the same reason identity fields are refused).
PROTECTED_TOP_LEVEL = frozenset({'opencode', 'wrapper', 'state_dir', 'update_repository'})


def _enabled_count(projects_list) -> int:
    return sum(1 for p in projects_list if isinstance(p, dict) and p.get('enabled', True))


def _check_projects(current: dict, new: dict):
    """Project names may not be added or removed, and identity fields may not change (onboarding owns those)."""
    for key in sorted(PROTECTED_TOP_LEVEL):
        if (key in new) != (key in current) or new.get(key) != current.get(key):
            raise SettingsError(f'{key} cannot be changed through settings; edit config.json as the operator')
    old_list = current.get('projects') if isinstance(current.get('projects'), list) else []
    new_list = new.get('projects')
    if not isinstance(new_list, list):
        raise SettingsError('projects must be a list')
    if _enabled_count(old_list) > 0 and _enabled_count(new_list) == 0:
        raise SettingsError('the write would leave zero enabled projects; disable a project with the CLI instead')
    old_by_name = {p.get('name'): p for p in old_list if isinstance(p, dict)}
    new_names = [p.get('name') if isinstance(p, dict) else None for p in new_list]
    if sorted(map(str, new_names)) != sorted(map(str, old_by_name)):
        raise SettingsError('projects cannot be added or removed here; use `autocontroller add` or `remove`')
    for entry in new_list:
        old = old_by_name[entry.get('name')]
        for field in IDENTITY_FIELDS:
            # Presence and value both count: dropping bootstrap_issue or standard_version disables the bootstrap gate.
            if (field in entry) != (field in old) or entry.get(field) != old.get(field):
                raise SettingsError(f'{entry["name"]}.{field} is a project identity field and cannot be changed here')


def _validated(install_root: Path, config) -> None:
    controller = _controller_module()
    try:
        controller.validate_config(config, require_projects=False)
    except controller.ControllerError as exc:
        # validate_config's messages are authored (they name the rejected field); public as written. A message that
        # wraps a web-section error keeps that error's authored detail (controller_config passes it as `public`).
        raise SettingsError(str(exc), detail=public_text(exc, 'settings are invalid')) from exc
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        # A value the controller's validation does not type-check must still be a refusal (422), never a 500.
        raise SettingsError(f'settings are invalid: {exc.__class__.__name__}') from exc


def _refuse_nulls(value, path: str, anywhere: bool = False):
    """A null inside a list is never stored (the controller would pass None on), so it is refused at any depth.

    anywhere=True (a value a PATCH replaces wholesale) also refuses a null object member at any depth; PUT checks
    object members against the stored document instead (_refuse_new_nulls)."""
    if isinstance(value, list):
        for i, item in enumerate(value):
            if item is None:
                raise SettingsError(f'{path}[{i}] cannot be null; remove the item instead')
            _refuse_nulls(item, f'{path}[{i}]', anywhere)
    elif isinstance(value, dict):
        for key, item in value.items():
            if anywhere and item is None:
                raise SettingsError(f'{path}.{key} cannot be null; set a value instead')
            _refuse_nulls(item, f'{path}.{key}', anywhere)


def _deep_merge(base, changes, path: str = ''):
    """PATCH merge (JSON merge-patch shape). Objects merge key by key at any depth; lists and scalars are replaced.

    A null deletes its key only when the stored value is a string, number or list and the key is not under `web`
    (the controller's default then applies). Anywhere else it is refused (422), because a removed bool or object
    flips its meaning (enabled, release.enabled), and a removed web.bind widens the listen address."""
    if not isinstance(changes, dict):
        _refuse_nulls(changes, path, anywhere=True)
        return changes
    out = dict(base) if isinstance(base, dict) else {}
    for key, value in changes.items():
        here = f'{path}.{key}' if path else key
        if value is None:
            stored = out.get(key)
            numeric = isinstance(stored, (int, float)) and not isinstance(stored, bool)
            under_web = here == 'web' or here.startswith('web.')
            if key not in out or not (isinstance(stored, (str, list)) or numeric) or under_web:
                raise SettingsError(f'{here} cannot be cleared; set a value instead')
            out.pop(key)
        else:
            out[key] = _deep_merge(out.get(key), value, here)
    return out


def _merge(current: dict, changes: dict) -> dict:
    """Form (PATCH) merge: nested objects merge at any depth; a projects object is keyed by existing project name."""
    merged = json.loads(json.dumps(current))
    for key, value in changes.items():
        if key == 'projects':
            if not isinstance(value, dict):
                raise SettingsError('form projects must be an object keyed by project name')
            projects = merged.get('projects')
            if not isinstance(projects, list):
                raise SettingsError('projects must be a list in the stored config')
            index = {p.get('name'): i for i, p in enumerate(projects) if isinstance(p, dict)}
            for name, fields in value.items():
                if name not in index:
                    raise SettingsError(f'unknown project {name!r}; projects cannot be added here')
                if not isinstance(fields, dict):
                    raise SettingsError(f'{name} fields must be an object')
                # Replaced in place (not updated): a null field must drop its key. Identity fields are refused later by
                # _check_projects, which sees the dropped key as a change.
                projects[index[name]] = _deep_merge(projects[index[name]], fields, f'projects.{name}')
        else:
            merged = _deep_merge(merged, {key: value})
    return merged


def read_settings(install_root: Path) -> dict:
    """{revision, config} with credential values redacted. Missing or unreadable config.json => SettingsError."""
    path = install_root / 'config.json'
    try:
        raw = path.read_bytes()
        config = json.loads(raw.decode('utf-8'))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise SettingsError(f'config.json is unreadable: {exc.__class__.__name__}') from exc
    if not isinstance(config, dict):
        raise SettingsError('config.json must be a JSON object')
    return {'revision': config_revision(raw), 'config': redact(config)}


def write_settings(install_root: Path, revision: str, build) -> dict:
    """The one write path. build(current_config) returns the new document (PUT: the body; PATCH: _merge).

    Order: refuse while lifecycle.lock is held, take onboarding.lock without waiting, check the revision, restore
    placeholders, check identity and projects, validate, then atomically replace config.json (0600).
    """
    import lifecycle
    if not isinstance(revision, str) or not revision:
        raise SettingsError('revision is required')
    path = install_root / 'config.json'
    if lifecycle._lifecycle_lock_held(install_root / lifecycle.LIFECYCLE_LOCK):
        raise SettingsBusy('an update, rollback or uninstall holds lifecycle.lock; retry later')
    _refuse_transition_pending(install_root)
    try:
        with lifecycle.locked(install_root / lifecycle.ONBOARDING_LOCK, blocking=False):
            raw = path.read_bytes()
            if config_revision(raw) != revision:
                raise SettingsConflict('config.json changed since it was read; reload and retry')
            current = json.loads(raw.decode('utf-8'))
            if not isinstance(current, dict):
                raise SettingsError('config.json must be a JSON object')
            new = build(current)
            if not isinstance(new, dict):
                raise SettingsError('settings must be a JSON object')
            restored = _restore(new, current)
            _check_projects(current, restored)
            _validated(install_root, restored)
            text = json.dumps(restored, ensure_ascii=False, indent=2, sort_keys=True) + '\n'
            _write_private(path, text)
    except lifecycle.LifecycleError as exc:
        raise SettingsBusy('onboarding is running; retry later') from exc
    return {'revision': config_revision(text.encode('utf-8')), 'config': redact(restored)}


def _refuse_new_nulls(incoming, current, path: str = ''):
    """PUT (Advanced JSON): a null is stored only where the current document already holds a null at that path (a key
    present with value null). A null inside a list is always refused. Existing nulls round-trip."""
    if isinstance(incoming, list):
        # Lists are matched by position (as the controller reads them): a dict element is checked against the stored
        # element at the same index, and a null element is refused outright.
        _refuse_nulls(incoming, path)
        base = current if isinstance(current, list) else []
        for i, item in enumerate(incoming):
            _refuse_new_nulls(item, base[i] if i < len(base) else None, f'{path}[{i}]')
        return
    if not isinstance(incoming, dict):
        return
    base = current if isinstance(current, dict) else {}
    for key, value in incoming.items():
        here = f'{path}.{key}' if path else key
        if value is None and not (key in base and base[key] is None):
            raise SettingsError(f'{here} cannot be null; set a value instead')
        _refuse_new_nulls(value, base.get(key), here)


def put_settings(install_root: Path, revision: str, document) -> dict:
    def build(current):
        _refuse_new_nulls(document, current)
        return document
    return write_settings(install_root, revision, build)


def patch_settings(install_root: Path, revision: str, changes) -> dict:
    if not isinstance(changes, dict):
        raise SettingsError('changes must be an object')
    return write_settings(install_root, revision, lambda current: _merge(current, changes))


# ---------------------------------------------------------------- roles and recovery (slice B)

# ---------------------------------------------------------------- MCP servers (issue #123)
# Native `mcp.servers.<name>` entries of the managed config. The runtime watches the file and reconnects a changed
# server without a restart, so MCP writes never call /api/location/reload and never change providers_digest.

MCP_NAME = re.compile(r'[a-z0-9][a-z0-9_-]{0,62}')
# A new server may not take the prefix of a built-in tool or permission action: the background-shell plugin matches a
# tool key by its server prefix (#359).
_MCP_BUILTIN_PREFIXES = frozenset({'artifact', 'automation', 'external', 'generate', 'machine', 'opencode', 'request'})


def _mcp_reserved() -> frozenset:
    """The MCP server names the managed runtime owns (managed_runtime.MANAGED_MCP_NAMES, single-sourced)."""
    import managed_runtime
    return managed_runtime.MANAGED_MCP_NAMES
MCP_KEYS = frozenset({'type', 'command', 'cwd', 'environment', 'url', 'headers', 'identity', 'oauth', 'timeout',
                      'disabled', 'codemode', 'pool', 'protocol'})
MCP_OAUTH_KEYS = frozenset({'client_id', 'client_secret', 'scope', 'redirect_uri', 'callback_port',
                            'auth_server_metadata_url'})
MCP_TIMEOUT_KEYS = frozenset({'startup', 'catalog', 'execution'})
MCP_PROTOCOLS = frozenset({'legacy', 'auto', '2026-07-28'})
# Keys of the managed `mcp` object that are runtime settings, never legacy flat servers: `servers` holds the native
# entries and `timeout` is the runtime's own timeout (a number or an object of the MCP_TIMEOUT_KEYS).
MCP_SETTING_KEYS = frozenset({'servers', 'timeout'})
# Entry sections whose every value is a secret, whatever its key name: shown as the placeholder, restored by key.
MCP_VALUE_SECTIONS = ('headers', 'environment')
# Bounded waits for the runtime's MCP status (a cold location, or a connect that has not settled yet).
MCP_STATUS_POLL_SECONDS = 0.5
MCP_STATUS_DEADLINE_SECONDS = 10.0
# The web client aborts a request after 15 s (web/src/api/client.ts). The deadline is counted from the start of a test
# (connect included). A blocked connect takes up to RUNTIME_TIMEOUT, and the status GET that follows it up to another
# RUNTIME_TIMEOUT, so a test ends within about 2 * RUNTIME_TIMEOUT (10 s); the deadline only stops further polls.
MCP_TEST_DEADLINE_SECONDS = 4.0


class McpError(SettingsError):
    """A refused MCP server entry (invalid shape, name or secret placement). The adapter answers 422 invalid_settings."""


def _mcp_string_map(value, field: str) -> None:
    if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        raise McpError(f'{field} must be an object of text values')


def _mcp_url(value, field: str = 'url') -> None:
    parts = _split_endpoint(value) if isinstance(value, str) and value.isascii() and len(value) <= 2048 else None
    if parts is None or parts.scheme not in ('http', 'https') or not parts.hostname:
        raise McpError(f'{field} must be an absolute http or https URL')
    if any(ch.isspace() for ch in value):
        raise McpError(f'{field} must not contain spaces')
    if parts.username or parts.password:
        hint = ': send them in headers' if field == 'url' else ''
        raise McpError(f'{field} must not carry credentials{hint}')


def _mcp_timeout(value) -> None:
    def positive(number) -> bool:
        return isinstance(number, (int, float)) and not isinstance(number, bool) and number > 0
    if positive(value):
        return
    if not (isinstance(value, dict) and value and set(value) <= MCP_TIMEOUT_KEYS
            and all(positive(v) for v in value.values())):
        raise McpError('timeout must be a positive number, or an object with startup, catalog and execution '
                       '(each a positive number)')


def _mcp_oauth(value) -> None:
    if value is False:
        return
    if not (isinstance(value, dict) and set(value) <= MCP_OAUTH_KEYS):
        raise McpError('oauth must be false or an object with keys client_id, client_secret, scope, redirect_uri, '
                       'callback_port and auth_server_metadata_url')
    for key, item in value.items():
        if key == 'callback_port':
            if not (isinstance(item, int) and not isinstance(item, bool) and 1 <= item <= 65535):
                raise McpError('oauth callback_port must be an integer from 1 to 65535')
        elif key == 'auth_server_metadata_url':
            _mcp_url(item, 'oauth auth_server_metadata_url')
        elif not (isinstance(item, str) and 0 < len(item) <= 512):
            raise McpError(f'oauth {key} must be text of at most 512 characters')


def _mcp_entry(name: str, entry) -> dict:
    """Validate one native MCP entry. Shared by the single-server write and the advanced JSON write."""
    if not isinstance(entry, dict):
        raise McpError(f'{name} must be an object')
    if 'enabled' in entry:
        raise McpError(f'{name}: use "disabled" (true or false); OpenCode ignores the native "enabled" key')
    unknown = set(entry) - MCP_KEYS
    if unknown:
        raise McpError(f'{name} has unsupported keys: {", ".join(sorted(unknown))}')
    kind = entry.get('type')
    if kind == 'local':
        command = entry.get('command')
        if (not isinstance(command, list) or not command or len(command) > 64
                or not all(isinstance(part, str) and part for part in command)):
            raise McpError(f'{name}: a local server needs a command: a non-empty list of non-empty text values')
        if {'url', 'headers', 'oauth', 'identity'} & set(entry):
            raise McpError(f'{name}: url, headers, oauth and identity belong to remote servers only')
        if 'environment' in entry:
            _mcp_string_map(entry['environment'], f'{name} environment')
        if 'cwd' in entry and not (isinstance(entry['cwd'], str) and entry['cwd']):
            raise McpError(f'{name}: cwd must be a non-empty text value')
    elif kind == 'remote':
        if 'url' not in entry:
            raise McpError(f'{name}: a remote server needs a url')
        _mcp_url(entry['url'])
        if {'command', 'environment', 'cwd'} & set(entry):
            raise McpError(f'{name}: command, environment and cwd belong to local servers only')
        if 'headers' in entry:
            _mcp_string_map(entry['headers'], f'{name} headers')
        if 'oauth' in entry:
            _mcp_oauth(entry['oauth'])
        if 'identity' in entry and not (isinstance(entry['identity'], str) and entry['identity']):
            raise McpError(f'{name}: identity must be the text id of an identities entry')
    else:
        raise McpError(f'{name}: type must be "local" or "remote"')
    if 'timeout' in entry:
        _mcp_timeout(entry['timeout'])
    for flag in ('disabled', 'codemode', 'pool'):
        if flag in entry and not isinstance(entry[flag], bool):
            raise McpError(f'{name}: {flag} must be true or false')
    if 'protocol' in entry and entry['protocol'] not in MCP_PROTOCOLS:
        raise McpError(f'{name}: protocol must be one of legacy, auto or 2026-07-28')
    return entry


def _mcp_name(value) -> str:
    if value in _mcp_reserved():
        raise McpError(f'the name "{value}" is reserved for a managed MCP server')
    if not isinstance(value, str) or not MCP_NAME.fullmatch(value):
        raise McpError('a server name is 1-63 characters of a-z, 0-9, hyphens and underscores')
    return value


def _mcp_new_name(value) -> str:
    """The name rule for a server being added. An existing server is not re-checked, so the install keeps starting."""
    _mcp_name(value)
    if value.partition('_')[0] in _MCP_BUILTIN_PREFIXES:
        raise McpError(f'the name "{value}" is reserved: it is the prefix of a built-in tool')
    return value


def _mcp_servers(doc: dict) -> dict:
    """The native `mcp.servers` object of a managed document. A malformed mcp block is a ProviderError (on disk)."""
    mcp = doc.get('mcp')
    if mcp is None:
        return {}
    if not isinstance(mcp, dict):
        raise ProviderError('managed config mcp must be a JSON object')
    servers = mcp.get('servers', {})
    if not isinstance(servers, dict):
        raise ProviderError('managed config mcp.servers must be a JSON object')
    return servers


def _mcp_integration_id(name: str, entry: dict) -> str | None:
    """The runtime's id for a remote server: `mcp_` + the first 16 hex of sha1(name, NUL, url). None for a local one."""
    if not isinstance(entry, dict) or entry.get('type') != 'remote' or not isinstance(entry.get('url'), str):
        return None
    digest = hashlib.sha1((name + '\x00' + entry['url']).encode('utf-8')).hexdigest()
    return 'mcp_' + digest[:16]


def _mcp_display(entry: dict) -> dict:
    """The display copy of one entry: credential values and URL userinfo, query and fragment become placeholders.
    Every header and environment value is a placeholder whatever its key name (a PAT or a custom header is a secret)."""
    shown = redact(entry)
    for section in MCP_VALUE_SECTIONS:
        if section in entry:
            shown[section] = redact(entry[section], section, True)
    if isinstance(entry.get('url'), str):
        shown['url'] = _mask_url(entry['url'])
    oauth = entry.get('oauth')
    if isinstance(oauth, dict) and isinstance(oauth.get('auth_server_metadata_url'), str):
        shown['oauth'] = {**shown['oauth'], 'auth_server_metadata_url': _mask_url(oauth['auth_server_metadata_url'])}
    return shown


def _mcp_view(name: str, entry: dict, status) -> dict:
    """One server as the GUI sees it: the redacted entry, its runtime status (or None), and the integration id."""
    view = {'name': name, 'source': 'native', 'entry': _mcp_display(entry) if isinstance(entry, dict) else None,
            'status': status}
    integration = _mcp_integration_id(name, entry)
    if integration is not None:
        view['integration_id'] = integration
    return view


def _mcp_legacy_view(name: str, entry, status) -> dict:
    """A legacy flat `mcp.<name>` entry, read only: it stays in the file and is edited in advanced JSON."""
    return {'name': name, 'source': 'legacy', 'entry': _mcp_display(entry) if isinstance(entry, dict) else None,
            'status': status}


def _mcp_runtime_rows(install_root: Path, deadline: float) -> dict:
    """GET /api/mcp for the management location, polled while cold (an empty answer) until `deadline` (a
    time.monotonic() value). Keyed by server name.

    The runtime's rows carry `status` objects. A runtime that is down is RuntimeUnavailable (the caller keeps the
    config view with status None); a cold location that never fills is RuntimeUnavailable too, so the caller says so."""
    query = _mcp_query(install_root)
    while True:
        doc = runtime_call(install_root, 'GET', '/api/mcp', query=query, timeout=RUNTIME_TIMEOUT)
        rows = doc.get('data') if isinstance(doc, dict) else None
        if not isinstance(rows, list):
            raise RuntimeUnavailable('runtime MCP list is malformed')
        if rows:
            return {row['name']: row for row in rows if isinstance(row, dict) and isinstance(row.get('name'), str)}
        if time.monotonic() >= deadline:
            raise RuntimeUnavailable('the runtime MCP list is not ready yet; retry')
        time.sleep(MCP_STATUS_POLL_SECONDS)


def _mcp_status_of(row, entry=None):
    """The runtime's status object for one server row, or None when no row is known. `entry` is the stored server:
    its secret values are removed from the runtime's error text, which a failed connect can echo."""
    if not isinstance(row, dict):
        return None
    status = row.get('status')
    if isinstance(status, dict):
        status = {k: status[k] for k in ('status', 'error') if k in status}
        if isinstance(status.get('error'), str):
            status['error'] = _redact_text(status['error'], _mcp_secret_values(entry))
        return status
    return None


def _url_secrets(url: str) -> list:
    """The userinfo, query and fragment of one stored URL (raw and percent-decoded), and the whole URL."""
    parts = _split_endpoint(url)
    if parts is None:
        return []
    values = [p for p in (parts.password, parts.username, parts.query, parts.fragment) if p]
    values.extend(urllib.parse.unquote(p) for p in (parts.query, parts.fragment) if p)
    values.append(url)
    return values


def _mcp_secret_values(entry) -> list:
    """Every stored value that must not show in a runtime message: header, environment and OAuth values, and the URL's
    userinfo, query and fragment parts. Values shorter than 4 characters are skipped (too generic to be a secret)."""
    values = []
    if isinstance(entry, dict):
        for section in ('headers', 'environment', 'oauth'):
            if isinstance(entry.get(section), dict):
                values.extend(v for v in entry[section].values() if isinstance(v, str))
        if isinstance(entry.get('url'), str):
            values.extend(_url_secrets(entry['url']))
        oauth = entry.get('oauth')
        if isinstance(oauth, dict) and isinstance(oauth.get('auth_server_metadata_url'), str):
            values.extend(_url_secrets(oauth['auth_server_metadata_url']))
    return [v for v in values if len(v) >= 4]


_TOKEN_PATTERNS = (
    re.compile(r'gh[pousr]_[A-Za-z0-9]{8,}'),
    re.compile(r'github_pat_[A-Za-z0-9_]{8,}'),
    re.compile(r'\bsk-[A-Za-z0-9_-]{8,}'),
    re.compile(r'\bAKIA[0-9A-Z]{16}\b'),
    # Linear: the scheme and the userinfo are bounded, so no start position scans far.
    re.compile(r'(?i)\b([a-z][a-z0-9+.-]{0,31}://)[^\s/@]{1,256}@'),
)
# Assignments and JSON pairs: `password=x`, `api_key: x`, `"apiKey": "x"`, `tokenValue=x`, `GITHUB_TOKEN=abc`. A key is
# bounded and starts at a word boundary, so the scan is linear. Only a credential key (the `_is_credential` rule, minus
# usage counts) has its value replaced; any other key leaves its value in the text for the scan to continue into.
# The key is the whole run of key characters, matched possessively (no backtracking into it), so the scan is linear at
# any key length. Only the credential predicate decides whether the value that follows is masked.
_ASSIGN_KEY = re.compile(r'(?i)(?P<pre>(?<![A-Za-z0-9_-])(?:\\{1,15})?["\']?(?P<key>[A-Za-z0-9_-]++)(?:\\{1,15})?["\']?\s*+[=:]\s*)')
# An escaped quote opens a value inside serialized JSON: `\"abc def\"` (n backslashes, then the quote). The closer is the
# same quote after a backslash run of k with k % (2n+2) == n. One closer pattern per (quote, n), searched from the opener:
# the lookbehind pins the start of a run, and the run is matched whole, so each search is linear.
_ESCAPED_OPEN = re.compile(r'(\\{1,15})(["\'])')
_ESCAPED_CLOSER = {(q, n): re.compile(r'(?<!\\)\\(?:\\{' + str(2 * n + 2) + r'})*+\\{' + str(n - 1) + '}' + q
                   if n > 1 else r'(?<!\\)\\(?:\\{4})*+' + q)
                   for q in '"\'' for n in range(1, 16)}
# Unquoted: a first token (an apostrophe inside a word is content), then more words on the same line, stopping before a
# following `name=` assignment. Every repeat is possessive, so the match is linear.
_WORD = r"""(?:[^\s,;&'"}]|(?<=[A-Za-z0-9])'(?=[A-Za-z0-9]))"""
_DELIMITER_RUN = re.compile(r'[,;&}]++')
# The pair that ends a delimiter run's value: `name=` (no colon) and a value character, so `name=` alone or `name=` before
# whitespace or a line break does not count.
_PAIR_AFTER_DELIMITER = re.compile(r'[A-Za-z0-9_-]++=(?=[^=\s])')
# The indentation of a key's line: leading spaces/tabs and `- ` list markers (possessive, so the match is linear).
_LINE_INDENT = re.compile(r'[ \t]*+(?:-[ \t]++)*+')
# A YAML block scalar header after `key:`: up to two tags/anchors, `|` or `>`, indicators, an optional short comment, then
# the end of the line (or of the text). Its content is the following lines that are blank or indented deeper than the
# key's line.
_BLOCK_HEADER = re.compile(r'(?:[!&]\S{0,64}[ \t]+){0,2}[|>][0-9+-]{0,2}(?:[ \t]+#[^\r\n]{0,200}+)?[ \t]*+(?=\r?\n|\Z)')
_UNQUOTED = re.compile(_WORD + r"++(?:[^\S\r\n]++(?![A-Za-z0-9_-]++=)" + _WORD + r"++)*+")
# Quoted values: a backslash escapes the next character; in a `'` value an apostrophe between two alphanumerics is
# content. Group 1 is the closing quote, so it is None when the value runs to the end of the text (unterminated).
_QUOTED_ANY = {'"': re.compile(r'"(?:[^"\\]|\\.?)*+(")?', re.S),
               "'": re.compile(r"'(?:[^'\\]|\\.?|(?<=[A-Za-z0-9])'(?=[A-Za-z0-9]))*+(')?", re.S)}
_TRIPLE = {'"': re.compile(r'"""(?:[^"\\]|\\.?|"(?!""))*+(""")?', re.S),
           "'": re.compile(r"'''(?:[^'\\]|\\.?|'(?!''))*+(''')?", re.S)}
_SAME_LINE_QUOTED = {'"': re.compile(r'"[^"\n]*"'), "'": re.compile(r"'[^'\n]*'")}
_APOSTROPHE_OUTSIDE_WORD = re.compile(r"(?<![A-Za-z0-9])'|'(?![A-Za-z0-9])")
# A PEM block runs from BEGIN to its END; a BEGIN without an END masks to the end of the input (fail closed). Each search
# resumes where the last one ended, so the total work is linear however many BEGIN lines there are.
_PEM_BEGIN = re.compile(r'-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----')
_PEM_END = re.compile(r'-----END [A-Z ]{0,40}PRIVATE KEY-----')


def _mask_pem(text: str) -> str:
    out, pos = [], 0
    while True:
        begin = _PEM_BEGIN.search(text, pos)
        if begin is None:
            break
        out.append(text[pos:begin.start()])
        out.append(REDACTED)
        end = _PEM_END.search(text, begin.end())
        if end is None:
            pos = len(text)
            break
        pos = end.end()
    out.append(text[pos:])
    return ''.join(out)


def _closes_outer_string(text: str, at: int, width: int = 1) -> bool:
    """True when the quote run at `at` (`width` characters: 1 for a single quote, 3 for a triple) may close a string
    that opened on its line (`input("Password: ")`, a triple-quoted code string, `grep "password=" f`).

    Only the current line is looked at. A run followed by a letter or digit is never a closer. Otherwise the line before
    it decides: it must hold an odd number of that quote (an apostrophe inside a word is not counted; a triple is
    counted as one string)."""
    after = text[at + width:at + width + 1]
    if after.isalnum():
        return False
    before = text[text.rfind('\n', 0, at) + 1:at]
    if width == 3:
        count = before.count(text[at] * 3)
    elif text[at] == '"':
        count = before.count('"')
    else:
        count = len(_APOSTROPHE_OUTSIDE_WORD.findall(before))
    return count % 2 == 1


def _closes_escaped_string(text: str, at: int, level: int, quote: str) -> bool:
    """True when the escaped opener at `at` (`level` backslashes, then `quote`) closes an enclosing serialized string
    (`{"cmd": "grep \\"token=\\" f"}`), so it is not a value. Used only for a value with no closer. The character after
    the opener must not be alphanumeric, and the physical line before the opener must hold an odd number of the same
    escaped quote."""
    if text[at + level + 1:at + level + 2].isalnum():
        return False
    escaped = '\\' * level + quote
    before = text[text.rfind('\n', 0, at) + 1:at]
    return before.count(escaped) % 2 == 1


def _escaped_value_span(text: str, at: int, opener):
    """(end, closed) of a value that opens with the escaped quote `opener` (`\\"abc def\\"`), or None when it encloses a
    serialized string. Without a closer it runs to the end of the text (fail closed). The closer search is one regex
    search, so the cost is linear."""
    level = len(opener.group(1))
    quote = opener.group(2)
    closer = _ESCAPED_CLOSER[quote, level].search(text, opener.end())
    if closer is not None:
        return closer.end(), True
    if _closes_escaped_string(text, at, level, quote):
        return None
    return len(text), False


def _block_span(text: str, at: int, key_start: int):
    """(end, True) of the YAML block scalar whose header starts at `at` (`secret: |`), or None when `at` is not a header.
    Its content is the following lines that are blank or indented deeper than the key's line (its leading whitespace and
    `- ` list markers; the text before the key on that line does not count). Trailing blank lines are not part of the
    span. Each line is read once."""
    header = _BLOCK_HEADER.match(text, at)
    if header is None:
        return None
    line_start = text.rfind('\n', 0, key_start) + 1
    column = _LINE_INDENT.match(text, line_start).end() - line_start
    end = pos = header.end()
    while pos < len(text):
        newline = text.find('\n', pos)
        line_end = len(text) if newline == -1 else newline
        line = text[pos:line_end].rstrip('\r')
        if line.strip(' \t'):
            if len(line) - len(line.lstrip(' \t')) <= column:
                break
            end = pos + len(line)
        if newline == -1:
            break
        pos = newline + 1
    return end, True


def _value_span(text: str, at: int, key_start: int):
    """(end, closed) of the credential value that starts at `at`, or None when it is not a value. An unclosed value runs
    to the end of the text (fail closed): `closed` is False. Each search is possessive, so the cost is linear."""
    opener = _ESCAPED_OPEN.match(text, at)
    if opener is not None:
        # An escaped opener is never an unquoted value: an enclosing serialized string is not a value at all (None).
        return _escaped_value_span(text, at, opener)
    quote = text[at:at + 1]
    if quote not in ('"', "'"):
        block = _block_span(text, at, key_start)
        if block is not None:
            return block
        run = _DELIMITER_RUN.match(text, at)
        if run is not None:
            # `password=;QUJD==`: the delimiters and the words after them are the value. Not when another assignment
            # follows (`password=&user=alice` keeps its pair), nor when no value character follows (`password=, next`).
            if _PAIR_AFTER_DELIMITER.match(text, run.end()) is not None:
                return None
            match = _UNQUOTED.match(text, run.end())
            return None if match is None else (match.end(), True)
        match = _UNQUOTED.match(text, at)
        return None if match is None else (match.end(), True)
    width = 3 if text.startswith(quote * 3, at) else 1
    match = (_TRIPLE if width == 3 else _QUOTED_ANY)[quote].match(text, at)
    closed = match.group(1) is not None
    if (not closed or '\n' in match.group()) and _closes_outer_string(text, at, width):
        # A quoted run that the enclosing-string check would hide is still a value when it closes on its own line, as on
        # main (`password='!S3CRET'x`, `"password="!S3CRET\"`). Width 1 only: a triple's `""` would match there.
        same_line = width == 1 and _SAME_LINE_QUOTED[quote].match(text, at)
        if not same_line:
            return None
        return same_line.end(), True
    return match.end(), closed


def _credential_values(text: str):
    """(key match, end, closed) for each credential assignment's value. A key whose value starts inside an earlier
    unquoted value is that value's content (`password=a token: x`: the first value already covers `token: x`), so it
    is skipped. The exception: such a key is still evaluated when its value is an escaped opener or a block header
    (`password: foo token: \\"abc\\"`, `password: foo secret: |`). Any other key is evaluated, even inside an earlier quoted
    value, so a key that hides in a quoted value is masked too (`token: "abc\\npassword="x"`). Overlapping spans are
    merged by the caller."""
    unquoted_end = block_end = 0
    for match in _ASSIGN_KEY.finditer(text):
        at = match.end()
        escaped = _ESCAPED_OPEN.match(text, at)
        block = _BLOCK_HEADER.match(text, at)
        # A key inside an unquoted value is that value's content, unless it opens an escaped quote or a block (those are
        # evaluated even there: `password: foo token: \"abc\"`, `password: foo secret: |`).
        if at < unquoted_end and escaped is None and block is None:
            continue
        if not _is_credential_key(match.group('key')):
            continue
        if at < block_end and block is not None:
            # A header inside an earlier block's content is deeper than that block's key, so its own content ends no later
            # than the block does: its span is already masked, and it is not scanned again (keeps the scan linear).
            yield match, block_end, True
            continue
        span = _value_span(text, at, match.start('key'))
        if span is None:
            continue
        end, closed = span
        if block is not None:
            block_end = end
        elif escaped is None and text[at:at + 1] not in ('"', "'"):
            unquoted_end = end
        yield match, end, closed


def _mask_assignments(text: str) -> str:
    out, pos = [], 0
    for match, end, _closed in _credential_values(text):
        if match.end() > pos:
            out.append(text[pos:match.end()])
            out.append(REDACTED)
        pos = max(pos, end)
    out.append(text[pos:])
    return ''.join(out)


def _redact_text(text: str, secrets_list=(), *, limit: int = 500) -> str:
    """Text with stored secret values, credential-shaped tokens, bearer/basic credentials and URL userinfo removed.

    One helper for every new surface (logs, session text, troubleshooting). The runtime-error caller keeps its 500-char
    cut; `limit` lets the log and session callers choose their own cap. Non-strings are never returned as-is.
    """
    text = str(text)
    for value in sorted((v for v in secrets_list if isinstance(v, str) and len(v) >= 4), key=len, reverse=True):
        text = text.replace(value, REDACTED)
    text = _mask_pem(text)
    for pattern in _TOKEN_PATTERNS:
        if pattern.groups == 1:
            text = pattern.sub(lambda m: m.group(1) + REDACTED + '@', text)
        else:
            text = pattern.sub(REDACTED, text)
    # Bearer/Basic run before the assignment scan: `Authorization: Bearer x` is one credential, masked whole.
    text = re.sub(r'(?i)(bearer|basic)\s+[A-Za-z0-9._~+/=-]+', r'\1 ' + REDACTED, text)
    text = _mask_assignments(text)
    return text[:limit]


def _scrubbed_runtime_error(exc: ProviderError, entry) -> ProviderError:
    """A runtime refusal with the stored secret values removed: a failed connect can echo a header or URL in its text."""
    return ProviderError(_redact_text(str(exc), _mcp_secret_values(entry)),
                         detail=_redact_text(exc.detail, _mcp_secret_values(entry)))


def mcp_list(install_root: Path) -> dict:
    """GET mcp: the managed servers (native first, then legacy), with runtime status when the runtime is live.

    The config is always listed. A runtime that is down gives status None and `runtime_error` (never a guess)."""
    raw, doc = _read_managed(install_root)
    native = _mcp_servers(doc)
    mcp = doc.get('mcp') if isinstance(doc.get('mcp'), dict) else {}
    legacy = {k: mcp[k] for k in _mcp_legacy_names(mcp)}
    runtime_error = None
    try:
        rows = _mcp_runtime_rows(install_root, time.monotonic() + MCP_STATUS_DEADLINE_SECONDS)
    except RuntimeUnavailable as exc:
        rows, runtime_error = {}, exc.detail
    servers = []
    for name in sorted(native):
        if name in _mcp_reserved():
            continue
        servers.append(_mcp_view(name, native[name], _mcp_status_of(rows.get(name), native[name])))
    for name in sorted(legacy):
        servers.append(_mcp_legacy_view(name, legacy[name], _mcp_status_of(rows.get(name), legacy[name])))
    return {'revision': config_revision(raw or b''), 'servers': servers, 'runtime_error': runtime_error}


def _mcp_restore_entry(name: str, body, current):
    """The entry a write stores: placeholders restored from the stored entry, by key. Header and environment values
    restore by their own key whatever the name. A url that came back as its masked display is the stored url; a url
    that still holds the placeholder otherwise is refused (it would store asterisks)."""
    if not isinstance(body, dict):
        raise McpError(f'{name} must be an object')
    stored_entry = current if isinstance(current, dict) else {}
    restored = _restore(body, stored_entry)
    for section in MCP_VALUE_SECTIONS:
        if isinstance(body.get(section), dict):
            base = stored_entry.get(section) if isinstance(stored_entry.get(section), dict) else {}
            restored[section] = {k: _restore(v, base.get(k), k, True) for k, v in body[section].items()}
    if 'url' in body:
        restored['url'] = _restore_url(name, body['url'], stored_entry.get('url'))
    oauth = body.get('oauth')
    if isinstance(oauth, dict) and 'auth_server_metadata_url' in oauth:
        stored_oauth = stored_entry.get('oauth') if isinstance(stored_entry.get('oauth'), dict) else {}
        restored['oauth']['auth_server_metadata_url'] = _restore_url(
            name, oauth['auth_server_metadata_url'], stored_oauth.get('auth_server_metadata_url'),
            'oauth auth_server_metadata_url')
    return restored


def _restore_url(name: str, value, stored, field: str = 'url'):
    """A URL that came back as its masked display is the stored URL. One that still holds the placeholder otherwise is
    refused: it would store asterisks."""
    if not isinstance(value, str):
        return value
    if isinstance(stored, str) and value == _mask_url(stored):
        return stored
    if REDACTED in value:
        raise McpError(f'{name}: {field} still shows the placeholder {REDACTED}; re-enter the full URL')
    return value


def _mcp_display_config(mcp: dict) -> dict:
    """The `mcp` object for display: every native and legacy entry through _mcp_display (secrets and URL parts masked).
    The runtime's `timeout` setting is not a server: it passes through unchanged."""
    shown = {}
    for key, value in mcp.items():
        if key == 'timeout':
            shown[key] = value
        elif key == 'servers':
            # A non-object entry is refused on write, so it shows as a placeholder whatever its key name.
            shown[key] = ({k: (_mcp_display(v) if isinstance(v, dict) else redact(v, k, True)) for k, v in value.items()}
                          if isinstance(value, dict) else redact(value, key, True))
        else:
            shown[key] = _mcp_display(value) if isinstance(value, dict) else redact(value, key, True)
    return shown


def mcp_put(install_root: Path, name: str, body) -> dict:
    """PUT mcp/{name}: create or replace one native server. Every other key and every legacy entry survives."""
    if name in _mcp_reserved():
        raise McpError(f'the name "{name}" is reserved for a managed MCP server')
    with _provider_write_lock():
        raw, doc = _read_managed(install_root)
        servers = dict(_mcp_servers(doc))
        current = servers.get(name)
        if current is None:
            _mcp_new_name(name)
            mcp = doc.get('mcp') if isinstance(doc.get('mcp'), dict) else {}
            if name in _mcp_legacy_names(mcp):
                raise McpError(f'{name} is a legacy entry: edit it in advanced JSON')
        entry = _mcp_entry(name, _mcp_restore_entry(name, body, current))
        servers[name] = entry
        _write_managed(install_root, {**doc, 'mcp': {**(doc.get('mcp') or {}), 'servers': servers}}, expected_raw=raw)
    return {'name': name, 'entry': _mcp_display(entry), 'integration_id': _mcp_integration_id(name, entry)}


def mcp_delete(install_root: Path, name: str) -> dict:
    """DELETE mcp/{name}: remove one native server. A legacy, reserved or absent name is NotFound."""
    with _provider_write_lock():
        raw, doc = _read_managed(install_root)
        servers = dict(_mcp_servers(doc))
        if name in _mcp_reserved() or name not in servers:
            raise NotFound(f'no MCP server named {name}')
        del servers[name]
        _write_managed(install_root, {**doc, 'mcp': {**(doc.get('mcp') or {}), 'servers': servers}}, expected_raw=raw)
    return {'deleted': True}


def mcp_config_read(install_root: Path) -> dict:
    """GET mcp-config: the managed `mcp` object for the advanced JSON, secrets and URL parts masked, plus the revision.
    An absent file shows the fresh-install defaults (_read_managed); a file without an `mcp` key shows none."""
    raw, doc = _read_managed(install_root)
    mcp = doc.get('mcp') if isinstance(doc.get('mcp'), dict) else {}
    return {'revision': config_revision(raw or b''), 'mcp': _mcp_display_config(mcp)}


def mcp_config_write(install_root: Path, revision: str, mcp) -> dict:
    """PUT mcp-config: replace the whole `mcp` object (advanced JSON). CAS on the file; other top-level keys survive.

    Native entries restore and validate like PUT mcp/{name}. Legacy flat entries restore their placeholders (a masked
    url is the stored url) and stay otherwise as written. `timeout` is the runtime's setting: validated, not a server."""
    if not isinstance(revision, str) or not revision:
        raise SettingsError('revision is required')
    if not isinstance(mcp, dict):
        raise SettingsError('mcp must be a JSON object')
    with _provider_write_lock():
        raw, doc = _read_managed(install_root)
        if config_revision(raw or b'') != revision:
            raise SettingsConflict('the managed OpenCode config changed since it was read; reload and retry')
        current = doc.get('mcp') if isinstance(doc.get('mcp'), dict) else {}
        servers = mcp.get('servers', {})
        if not isinstance(servers, dict):
            raise SettingsError('mcp.servers must be a JSON object')
        reserved = _mcp_reserved()
        if reserved & (set(servers) | set(mcp)):
            raise SettingsError(f'mcp names {" and ".join(sorted(reserved))} are reserved for managed MCP servers')
        current_servers = current.get('servers') if isinstance(current.get('servers'), dict) else {}
        restored_servers = {}
        for name, entry in servers.items():
            if name not in current_servers:
                _mcp_new_name(name)
            restored_servers[name] = _mcp_entry(name, _mcp_restore_entry(name, entry, current_servers.get(name)))
        out = {'servers': restored_servers}
        for key, value in mcp.items():
            if key == 'servers':
                continue
            if key == 'timeout':
                _mcp_timeout(value)
                out[key] = value
            elif isinstance(value, dict):
                if key not in current:
                    _mcp_new_name(key)
                out[key] = _mcp_restore_entry(key, value, current.get(key))
            else:
                raise SettingsError(f'legacy mcp entry {key} must be an object')
        _write_managed(install_root, {**doc, 'mcp': out}, expected_raw=raw)
        new_raw = managed_config_path(install_root).read_bytes()
    return {'revision': config_revision(new_raw), 'mcp': _mcp_display_config(out)}


MCP_TOOL_PREFIX = re.compile(r'[^a-zA-Z0-9_-]')
MCP_SESSION_DENY = [{'action': 'execute', 'resource': '*', 'effect': 'deny'}]


def _mcp_dir(install_root: Path) -> Path:
    """The management location for MCP reads and connects: a private directory under the web state, never a project."""
    location = web_state_dir(install_root) / 'mcp'
    location.mkdir(mode=0o700, parents=True, exist_ok=True)
    return location


def _mcp_query(install_root: Path) -> str:
    """The encoded `location[directory]` query every MCP runtime call carries (the same location for all of them)."""
    return urllib.parse.urlencode({'location[directory]': str(_mcp_dir(install_root))})


def _mcp_owner(label: str, names) -> str | None:
    """The server a tool label belongs to: the longest server name whose runtime prefix the label starts with.

    The runtime prefixes a tool with its server name after replacing every character outside a-z, A-Z, 0-9, _ and -
    with an underscore. Labels with no known prefix belong to no server.
    Overlapping names are attributed to the longest match: with `gh` and `gh_grep`, `gh_grep_searchGitHub` is `gh_grep`'s."""
    best = None
    for name in names:
        prefix = MCP_TOOL_PREFIX.sub('_', name) + '_'
        if label.startswith(prefix) and (best is None or len(name) > len(best)):
            best = name
    return best


def _mcp_legacy_names(mcp: dict) -> set:
    """The flat `mcp.<name>` server entries: every key except the runtime settings and the reserved task server."""
    return {k for k in mcp if k not in MCP_SETTING_KEYS and k not in _mcp_reserved()}


def _mcp_entry_of(doc: dict, name: str):
    """The stored entry for a server name: a native server first, then a legacy flat entry (None when absent).
    A native entry that is not an object is refused (McpError): it cannot be read, tested or listed as a server."""
    native = _mcp_servers(doc)
    if name in native:
        if not isinstance(native[name], dict):
            raise McpError(f'{name} must be an object: fix it in advanced JSON')
        return native[name]
    mcp = doc.get('mcp') if isinstance(doc.get('mcp'), dict) else {}
    return mcp.get(name) if name in _mcp_legacy_names(mcp) else None


def _mcp_known_names(doc: dict) -> set:
    """Every configured server name: native servers and legacy entries (the reserved task server is excluded)."""
    mcp = doc.get('mcp') if isinstance(doc.get('mcp'), dict) else {}
    return (set(_mcp_servers(doc)) | _mcp_legacy_names(mcp)) - _mcp_reserved()


def _mcp_tool_labels(install_root: Path, session_id: str, location_query: str) -> list:
    usage = runtime_call(install_root, 'GET', f'/api/experimental/session/{session_id}/context/usage',
                         query=location_query)
    data = usage.get('data') if isinstance(usage, dict) else None
    prompt = data.get('prompt') if isinstance(data, dict) else None
    listed = prompt.get('tools') if isinstance(prompt, dict) else None
    if not isinstance(listed, list):
        raise RuntimeUnavailable('runtime tool list is malformed')
    return [item['label'] for item in listed if isinstance(item, dict) and isinstance(item.get('label'), str)]


def mcp_tools(install_root: Path, name: str) -> dict:
    """GET mcp/{name}/tools: the tools one server exposes, read from a throwaway session that is always deleted.

    The session uses the read-only explorer agent with `execute` denied, so no tool runs. A server that is not
    connected has no tools: the answer is an empty list with its status."""
    raw, doc = _read_managed(install_root)
    if name not in _mcp_known_names(doc):
        raise NotFound(f'no MCP server named {name}')
    entry = _mcp_entry_of(doc, name)
    status = _mcp_status_of(_mcp_runtime_rows(install_root, time.monotonic() + MCP_STATUS_DEADLINE_SECONDS).get(name),
                            entry)
    if not status or status.get('status') != 'connected':
        return {'name': name, 'status': status, 'tools': []}
    location = _mcp_dir(install_root)
    query = _mcp_query(install_root)
    session_id = 'ses_' + secrets.token_hex(16)
    body = {'id': session_id, 'title': 'mcp tools', 'location': {'directory': str(location)},
            'agent': 'explorer', 'permissions': MCP_SESSION_DENY}
    try:
        runtime_call(install_root, 'POST', '/api/session', body, query=query)
        labels = _mcp_tool_labels(install_root, session_id, query)
    except ProviderError as exc:
        raise _scrubbed_runtime_error(exc, entry) from None
    finally:
        try:
            runtime_call(install_root, 'DELETE', f'/api/session/{session_id}', query=query)
        except (RuntimeUnavailable, NotFound, ProviderError):
            pass  # the throwaway session is best-effort removed; a leftover holds no state the operator uses
    known = _mcp_known_names(doc)
    tools = sorted({label for label in labels if _mcp_owner(label, known) == name})
    return {'name': name, 'status': status, 'tools': tools}


def mcp_test(install_root: Path, name: str) -> dict:
    """POST mcp/{name}/test: ask the runtime to connect one enabled server now and report its status after a bounded
    poll. A disabled server is refused. The runtime reports `pending` while a connect is in flight (the statuses are
    connected, pending, disabled, failed and needs_auth). A poll that never settles returns the last real status, or
    `{'status': 'pending'}` when the runtime has reported none: a pending answer is never success.

    Any RuntimeUnavailable from the connect call (a connect that blocks past RUNTIME_TIMEOUT, a 5xx or a refused
    connection) is left to the status poll below. A runtime that is down still fails the poll with a 503."""
    raw, doc = _read_managed(install_root)
    servers = _mcp_servers(doc)
    if name not in servers or name in _mcp_reserved():
        raise NotFound(f'no MCP server named {name}')
    entry = _mcp_entry_of(doc, name)
    if entry.get('disabled') is True:
        raise McpError(f'{name} is disabled: enable it before testing')
    deadline = time.monotonic() + MCP_TEST_DEADLINE_SECONDS
    try:
        runtime_call(install_root, 'POST', f'/api/experimental/mcp/{name}/connect', {}, timeout=RUNTIME_TIMEOUT,
                     query=_mcp_query(install_root))
    except ProviderError as exc:
        raise _scrubbed_runtime_error(exc, entry) from None
    except RuntimeUnavailable:
        pass  # a connect still in flight past RUNTIME_TIMEOUT: the status poll below reports it (or fails if down)
    while True:
        status = _mcp_status_of(_mcp_runtime_rows(install_root, deadline).get(name), entry)
        settled = status is not None and status.get('status') not in (None, 'pending')
        if settled or time.monotonic() >= deadline:
            return {'name': name, 'status': status or {'status': 'pending'}}
        time.sleep(MCP_STATUS_POLL_SECONDS)


def roles_list(install_root: Path) -> dict:
    """Every native role with its stored model/variant, or None for the runtime default. Read-only."""
    import agent_roles
    import storage
    rows = storage.read_role_models(install_root / 'state' / storage.DB_NAME)
    out = {}
    for role in agent_roles.ROLES:
        row = rows.get(role)
        out[role] = None if row is None else {'model': row['model'], 'variant': row['variant']}
    return {'roles': out, 'restart_hint': 'systemctl --user restart autocontroller-runtime.service'}


def roles_set(install_root: Path, role: str, model: str, variant=None) -> dict:
    """PUT roles/{role}. Same gate as `autocontroller roles set`, plus the model must be in the persisted catalog and a
    variant must be one of that model's catalog variants. Refusals map to 409 in the adapter (LifecycleError)."""
    import lifecycle
    check = None
    if model is not None:
        def check(tx):
            _check_catalog_model(tx, model, variant)
    try:
        lifecycle.write_role(install_root, role, model, variant, check=check)
    except lifecycle.LifecycleError as exc:
        raise _refusal(exc) from exc
    return roles_list(install_root)


def _check_catalog_model(tx, model: str, variant) -> None:
    """A role may name only a model in the persisted catalog (refresh first), and a variant only one it lists. Runs in
    the role write's transaction, so the schema gate has already passed. Raises ProviderRefusal (409)."""
    provider, _, model_id = model.partition('/')
    unreadable = 'the model catalog entry is unreadable; refresh the model catalog'
    try:
        entry = tx.model_entry(provider, model_id)
    except ValueError as exc:  # the stored row is not JSON: the parser's text is not for the browser
        raise ProviderRefusal(f'model catalog entry {model}: {exc.__class__.__name__}', detail=unreadable) from exc
    if entry is not None and not isinstance(entry, dict):
        raise ProviderRefusal(f'model catalog entry {model} is not an object', detail=unreadable)
    if entry is None:
        raise ProviderRefusal(f'{model} is not in the model catalog: refresh the catalog or pick a known model')
    if variant is None:
        return
    supported = entry.get('variants') or []
    if variant not in supported:
        listed = ', '.join(supported) if supported else 'none'
        # A bad value in the request (422 invalid_settings), not a state conflict: the message names the supported ids.
        raise SettingsError(f'{model} has no reasoning variant {variant!r}; supported: {listed}')


# ---------------------------------------------------------------- model catalog (issue #122)

MODEL_LIST_PATH = '/api/model'
_CAPABILITY_MODALITIES = ('text', 'audio', 'image', 'video', 'pdf')


def _number_or_none(value):
    """A finite runtime number, or None (NaN and Infinity are not values the catalog keeps)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value


def _int_or_none(value):
    """A whole-number limit, or None. The web model types limits as integers, so a fractional or boolean value is
    unknown rather than a value that would make GET models fail."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _dict_or_empty(value) -> dict:
    """A JSON object, or {} for any other type (a wrong-typed value is unknown, not an error)."""
    return value if isinstance(value, dict) else {}


def _list_or_empty(value) -> list:
    """A JSON array, or [] for any other type (a wrong-typed value is unknown, not an error)."""
    return value if isinstance(value, list) else []


def _normalize_model(row: dict) -> dict | None:
    """One runtime /api/model row as the non-secret metadata the catalog keeps. Settings, headers and request bodies
    are never copied. Unknown fields stay null rather than guessed. None for a row without a provider and model id."""
    provider, model_id = row.get('providerID'), row.get('id')
    if not isinstance(provider, str) or not isinstance(model_id, str):
        return None
    # Every field is read with its type checked: a wrong-typed value (from the runtime, or a hand-written advanced-JSON
    # model) is unknown, never an error, so one odd entry cannot fail a whole refresh.
    caps = _dict_or_empty(row.get('capabilities'))
    limit = _dict_or_empty(row.get('limit'))
    variants = [v['id'] for v in _list_or_empty(row.get('variants'))
                if isinstance(v, dict) and isinstance(v.get('id'), str)]
    costs = _list_or_empty(row.get('cost'))
    base_cost = next((c for c in costs if isinstance(c, dict) and 'tier' not in c), None)
    cache = _dict_or_empty((base_cost or {}).get('cache'))
    model_name = row.get('modelID')
    return {
        'provider': provider, 'id': model_id,
        'model_id': model_name if isinstance(model_name, str) and model_name else model_id,
        'name': row.get('name') if isinstance(row.get('name'), str) else model_id,
        'family': row.get('family') if isinstance(row.get('family'), str) else None,
        'limit': {'context': _int_or_none(limit.get('context')), 'input': _int_or_none(limit.get('input')),
                  'output': _int_or_none(limit.get('output'))},
        'capabilities': {
            'tools': caps['tools'] if isinstance(caps.get('tools'), bool) else None,
            'temperature': caps['temperature'] if isinstance(caps.get('temperature'), bool) else None,
            'input': [m for m in _list_or_empty(caps.get('input')) if m in _CAPABILITY_MODALITIES],
            'output': [m for m in _list_or_empty(caps.get('output')) if m in _CAPABILITY_MODALITIES],
            # The runtime does not report structured output; null is "unknown", never a guessed false.
            'structured_output': None,
            'reasoning': bool(variants),
        },
        'variants': variants,
        'cost': {'input': _number_or_none((base_cost or {}).get('input')),
                 'output': _number_or_none((base_cost or {}).get('output')),
                 'cache_read': _number_or_none(cache.get('read')),
                 'cache_write': _number_or_none(cache.get('write'))}
        if base_cost else None,
        'status': row.get('status') if isinstance(row.get('status'), str) else None,
    }


def models_list(install_root: Path) -> dict:
    """GET models: the persisted catalog, read-only, with each row's refresh time. Works with the runtime stopped."""
    import storage
    rows = storage.read_model_catalog(install_root / 'state' / storage.DB_NAME)
    return {'models': [rows[key] for key in sorted(rows)], 'source': 'cache'}


def models_refresh(install_root: Path) -> dict:
    """POST models/refresh: read the live runtime's model list and replace the persisted catalog atomically.

    A reachable runtime whose model list is not loaded yet (a 404 or an empty list) is RuntimeNotReady (runtime_not_ready,
    #301). A runtime that does not answer, or a malformed list, is RuntimeUnavailable. Both leave the catalog untouched.
    Only model_catalog is written; the managed config and the roles are not changed."""
    import managed_runtime
    try:
        doc = runtime_call(install_root, 'GET', MODEL_LIST_PATH)
    except NotFound as exc:
        raise RuntimeNotReady('the runtime model catalog is not ready yet; retry') from exc
    items = doc.get('data') if isinstance(doc, dict) else None
    if not isinstance(items, list):
        raise RuntimeUnavailable('runtime model list is malformed')
    if not items:
        raise RuntimeNotReady('the runtime model catalog is not ready yet; retry')
    # The managed config is read and the catalog replaced under the provider write lock, so a provider write cannot
    # change the declared models between the read and the replace. The runtime GET above stays outside the lock.
    with _provider_write_lock():
        _, doc = _read_managed(install_root)
        managed = doc.get('providers') or {}
        # A saved provider change the live runtime does not serve yet (pending apply) leaves the runtime listing stale:
        # it still has the models and providers that were just removed. Storing that listing would bring them back as
        # selectable models, so the refresh waits for apply (the same pending notion GET status reports). A pending
        # state that cannot be decided is refused too (fail closed).
        pending = pending_providers(_providers_now(install_root), _runtime_record(install_root),
                                    _json_file(install_root / 'state' / managed_runtime.PROVIDERS_LOADED))
        if pending is not False:
            raise ProviderRefusal('provider changes are pending apply: apply them first, then refresh the catalog')
        rows = {}
        for item in items:
            normalized = _normalize_model(item) if isinstance(item, dict) else None
            if normalized is None:
                continue
            # A declared model of a managed custom provider is stored from its managed entry below, never from the
            # runtime row; an undeclared model of a managed custom provider is not a catalog model (the config is
            # authoritative), so a stale runtime row of a removed model is dropped here.
            entry = managed.get(normalized['provider'])
            if _is_custom(entry) and normalized['id'] not in (entry.get('models') or {}):
                continue
            rows[(normalized['provider'], normalized['id'])] = normalized
        # The managed config is authoritative for the declared models of a custom provider: each gets its row from its
        # managed entry (status 'custom', declared metadata), whether or not the runtime lists it. Only the variants
        # come from the runtime, when it lists the model; otherwise the declared variants stand.
        for pid, entry in managed.items():
            if not _is_custom(entry):
                continue
            for model_id, declared in (entry.get('models') or {}).items():
                row = _catalog_row(pid, model_id, declared)
                listed = rows.get((pid, model_id))
                if listed is not None:
                    row['variants'] = listed['variants']
                    row['capabilities']['reasoning'] = bool(listed['variants'])
                rows[(pid, model_id)] = row
        store = _catalog_store(install_root)
        try:
            with store.write() as tx:
                tx.replace_model_catalog(rows)
        finally:
            store.close()
    return {'refreshed': len(rows), 'source': 'runtime'}


def roles_clear(install_root: Path, role: str) -> dict:
    """DELETE roles/{role}. Same gate as `autocontroller roles clear`."""
    import lifecycle
    try:
        lifecycle.write_role(install_root, role, None, None)
    except lifecycle.LifecycleError as exc:
        raise _refusal(exc) from exc
    return roles_list(install_root)


# ---------------------------------------------------------------- OMO operator settings (issue #346)

def _operator_path(install_root: Path) -> Path:
    import managed_runtime
    import omo_config
    return managed_runtime.runtime_base(install_root) / omo_config.OPERATOR_FILE


def _operator_kind(path: Path) -> str | None:
    """What is at the operator settings path, without following a link: None (absent), 'symlink', 'directory', 'file'
    or 'other' (a FIFO, socket or device). Only 'file' is read or replaced; the others are refused or removed."""
    if path.is_symlink():
        return 'symlink'
    if not path.exists():
        return None
    if path.is_dir():
        return 'directory'
    return 'file' if path.is_file() else 'other'


def _operator_revision(install_root: Path) -> str:
    """The revision a save or reset must echo: the sha256 of the file's bytes (sha256 of nothing when it is absent).
    A path that is not a regular file has a fixed marker in place of its bytes, so it is revisioned too, and never read."""
    path = _operator_path(install_root)
    kind = _operator_kind(path)
    if kind is None:
        raw = b''
    elif kind == 'file':
        try:
            raw = path.read_bytes()
        except OSError:
            raw = b'\0unreadable'
    else:
        raw = b'\0' + kind.encode('ascii')
    return config_revision(raw)


def _read_operator_checked(install_root: Path) -> dict:
    """The operator settings the runtime reads (omo_config.read_operator, the one reader), or SettingsError naming why.
    The error's detail is the authored text (no path): omo_config keeps the path for serve's own log."""
    import managed_runtime
    import omo_config
    try:
        return omo_config.read_operator(managed_runtime.runtime_base(install_root))
    except omo_config.OperatorSettingsError as exc:
        raise SettingsError(str(exc), detail=exc.detail) from exc


def _remove_operator_path(path: Path, kind: str | None) -> None:
    """Remove whatever is at the operator settings path, never following it. A symlink, FIFO or file is unlinked (the
    link itself, not its target); an empty directory is removed with rmdir. A non-empty directory is refused, not
    recursed into, and a failure is a SettingsError with authored text (the reset reports it honestly)."""
    if kind is None:
        return
    try:
        if kind == 'directory':
            path.rmdir()
        else:
            path.unlink()
    except OSError as exc:
        raise SettingsError('operator settings path could not be removed; check the path by hand') from exc


def _write_operator(install_root: Path, revision: str, document: dict | None) -> None:
    """Replace or remove the operator settings file under the write gates; document None removes it (reset).

    Order, as write_settings: lifecycle.lock held refuses, a pending transition refuses, then the onboarding lock is
    taken without waiting. Under that lock the revision the client read is checked (a stale one is a conflict, so two
    saves never lose an update), the document is validated, and only then is anything written. A refused value or a
    conflict leaves the file as it was. A directory, FIFO or symlink is never followed: a reset removes a symlink or a
    FIFO with unlink, and a directory is refused by name (SettingsError) so nothing is deleted recursively.
    """
    import lifecycle
    import omo_config
    if not isinstance(revision, str) or not revision:
        raise SettingsError('revision is required')
    if document is not None:
        try:
            document = omo_config.validate_operator(document)
        except omo_config.OperatorSettingsError as exc:
            raise SettingsError(str(exc), detail=exc.detail) from exc
    if lifecycle._lifecycle_lock_held(install_root / lifecycle.LIFECYCLE_LOCK):
        raise SettingsBusy('an update, rollback or uninstall holds lifecycle.lock; retry later')
    _refuse_transition_pending(install_root)
    path = _operator_path(install_root)
    try:
        with lifecycle.locked(install_root / lifecycle.ONBOARDING_LOCK, blocking=False):
            if _operator_revision(install_root) != revision:
                raise SettingsConflict('operator settings changed since they were read; reload and retry')
            kind = _operator_kind(path)
            if document is None:
                _remove_operator_path(path, kind)
                return
            if kind not in (None, 'file'):
                # A symlink, directory or FIFO is never replaced by a save: only a reset removes it.
                raise SettingsError(f'operator settings path is {_OPERATOR_KIND_TEXT[kind]}; reset it to remove the path')
            _write_private(path, json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + '\n')
    except lifecycle.LifecycleError as exc:
        raise SettingsBusy('onboarding is running; retry later') from exc


_OPERATOR_KIND_TEXT = {'symlink': 'a symbolic link', 'directory': 'a directory', 'other': 'not a regular file'}


def operator_settings_read(install_root: Path) -> dict:
    """GET the operator settings file: its values when valid, and the reason it is refused when it is not.

    `problem` is the authored reason the runtime refuses to start on this file (no path in it). `revision` is what a save
    or reset must echo. Read-only: a symlink, directory or FIFO is reported, never followed or read.
    """
    revision = _operator_revision(install_root)
    kind = _operator_kind(_operator_path(install_root))
    if kind is None:
        return {'settings': {}, 'present': False, 'problem': None, 'revision': revision}
    if kind != 'file':
        return {'settings': None, 'present': True, 'revision': revision,
                'problem': f'operator settings path is {_OPERATOR_KIND_TEXT[kind]}; reset it to remove the path'}
    try:
        settings = _read_operator_checked(install_root)
    except SettingsError as exc:
        return {'settings': None, 'present': True, 'problem': exc.detail, 'revision': revision}
    return {'settings': settings, 'present': True, 'problem': None, 'revision': revision}


def operator_settings_put(install_root: Path, revision: str, document) -> dict:
    """PUT the operator settings: CAS on the file bytes, validated by omo_config, then saved. Nothing is written on a
    refusal. A save is pending until Apply restarts the runtime (roles_sha256 folds the file in; see pending_changes)."""
    if not isinstance(document, dict):
        raise SettingsError('operator settings must be a JSON object')
    _write_operator(install_root, revision, document)
    return operator_settings_read(install_root)


def operator_settings_reset(install_root: Path, revision: str) -> dict:
    """Remove the operator settings path (the explicit reset that makes an invalid file startable again). CAS on the
    revision the client read. A non-empty directory is refused; a file, symlink, FIFO or empty directory is removed."""
    _write_operator(install_root, revision, None)
    if _operator_kind(_operator_path(install_root)) is not None:
        raise SettingsError('operator settings could not be removed; check the path by hand')
    return operator_settings_read(install_root)


def _role_db_readable(db: Path) -> bool:
    """False only when the controller database file exists and cannot be read as SQLite (read-only). A missing file is
    readable: the runtime then has no role rows, the same as serve reads it. Never creates or writes the file."""
    import sqlite3
    if not db.is_file():
        return True
    try:
        conn = sqlite3.connect(f'{db.resolve().as_uri()}?mode=ro', uri=True, timeout=1)
    except sqlite3.Error:
        return False
    try:
        conn.execute('SELECT name FROM sqlite_master LIMIT 1').fetchall()
    except sqlite3.Error:
        return False
    finally:
        conn.close()
    return True


def omo_effective(install_root: Path) -> dict:
    """The effective OMO configuration per role, from the one generator (omo_config.generated_doc), plus the installed
    version pair. Read-only, and no secret is in it. The saved global settings are GET omo-settings, not repeated here.

    Each role: its model and variant (the stored row, or the managed default with no variant, `source` says which),
    temperature, skills, mcps (the operator's list as typed, or None: OMO's default applies) and its warning. A None
    temperature, skills or mcps means OMO's default applies. `pending` is whether the saved file differs from what the
    live runtime was started with (the same rule as pending.roles). A database that cannot be read, or a file that
    refuses to load, has no roles: its reason is returned as `problem`.
    """
    import agent_roles
    import managed_runtime
    import omo_config
    import storage
    versions = _omo_versions(install_root)
    db = storage.role_db_path(os.environ, install_root)
    if not _role_db_readable(db):
        # A database that cannot be read is a problem, never a view of empty rows (every role would read as the managed
        # default, which is not what the runtime has). A missing file is not this case: it has no rows.
        return _omo_view_problem(versions, 'the role models could not be read from the controller database; check its state')
    rows = storage.read_role_models(db)
    catalog = _persisted_catalog(install_root)
    try:
        operator = _read_operator_checked(install_root)
        configured = set(_mcp_servers(_read_managed(install_root)[1]))
    except (SettingsError, ProviderError) as exc:
        return _omo_view_problem(versions, exc.detail)
    default_model = managed_runtime._managed_default_model(install_root)
    if default_model is not None:
        try:
            default_ref, default_variant = agent_roles.split_default_model(default_model)
        except ValueError:
            # The runtime refuses to start on this value (managed_runtime._check_config), with the same fixed reason. The
            # value itself is not echoed: it is operator-edited text, and the reason is what the operator must fix.
            return _omo_view_problem(versions, 'the managed default model is not provider/model[#variant]; fix opencode.json')
    doc = omo_config.generated_doc(rows, operator, default_model)
    notes = omo_config.mcp_warnings(operator, configured)
    roles = {}
    for role in agent_roles.ROLES:
        entry = doc['agents'][role]
        row = rows.get(role)
        if row is not None and row.get('model') is not None:
            model = {'model': row['model'], 'variant': row.get('variant'), 'source': 'role'}
        elif default_model:
            model = {'model': default_ref, 'variant': default_variant, 'source': 'default'}
        else:
            model = {'model': None, 'variant': None, 'source': 'none'}
        roles[role] = {**model, 'temperature': entry.get('temperature'), 'skills': entry.get('skills'),
                       'mcps': entry.get('mcps'),
                       'catalog_warning': _catalog_warning(catalog, model['model'], model['variant']),
                       'mcp_warning': ' '.join(notes.get(role, [])) or None}
    return {'roles': roles, 'versions': versions, 'problem': None,
            'pending': _operator_pending(install_root)}


def _omo_view_problem(versions: dict, problem: str) -> dict:
    """The effective view when no roles can be shown: the reason, and the version pair that is still known."""
    return {'roles': None, 'versions': versions, 'problem': problem, 'pending': None}


def _persisted_catalog(install_root: Path) -> dict:
    """The persisted model catalog ({(provider, model): metadata}), read-only. Empty when it is missing or unreadable."""
    import storage
    try:
        return storage.read_model_catalog(install_root / 'state' / storage.DB_NAME)
    except Exception:
        return {}


def _catalog_warning(catalog: dict, model, variant) -> str | None:
    """A warning when a stored role's model is not in the catalog, or its variant is not one the model lists.

    Never changes the stored role: the warning is shown and the row is kept as it is (the role write gate runs only on
    a write). None when there is no stored model (the managed default) or the catalog is empty (not yet refreshed).
    """
    if model is None or not catalog:
        return None
    provider, _, model_id = model.partition('/')
    entry = catalog.get((provider, model_id))
    if entry is None:
        return f'{model} is not in the model catalog; refresh the catalog or pick a known model'
    if variant is not None and variant not in (entry.get('variants') or []):
        return f'{model} does not list the reasoning variant {variant!r}; pick a supported one'
    return None


def _omo_versions(install_root: Path) -> dict:
    """The installed version pair from runtime.lock.json (opencode and oh-my-opencode-slim). Never raises."""
    import managed_runtime
    try:
        lock = managed_runtime.load_lock(install_root)
    except Exception:
        return {'opencode': None, 'oh-my-opencode-slim': None}
    components = lock.get('components') or {}
    return {name: (components.get(name) or {}).get('version') for name in ('opencode', 'oh-my-opencode-slim')}


def _operator_pending(install_root: Path) -> bool | str:
    """Whether the saved operator settings differ from what the live runtime was started with: True, False, or
    'unknown'. The same rule as pending.roles: roles_digest folds the file in, and pending_changes compares it."""
    return pending_changes(None, roles_digest(install_root), None, _runtime_record(install_root), None, None)['roles']


GITHUB_REQUIRED_SCOPES = frozenset({'repo', 'project', 'workflow'})


def github_scopes(headers: str) -> set[str]:
    """Scope names from the header block of `gh api -i user` (x-oauth-scopes). Names only: never the token."""
    scope_line = next((line for line in headers.splitlines() if line.lower().startswith('x-oauth-scopes:')), '')
    return {v.strip() for v in scope_line.partition(':')[2].split(',') if v.strip()}


APPLY_UNIT = lifecycle.APPLY_UNIT
# #127 slice 3: one web-started write at a time. Every transient launch checks the others before it starts.
_EXCLUSIVE_TRANSIENT_UNITS = (lifecycle.APPLY_UNIT, lifecycle.ONBOARDING_UNIT, lifecycle.UPDATE_UNIT)
UPDATE_UNIT = lifecycle.UPDATE_UNIT
# The web client gives up at 15 s. Each launch takes one WEB_BUDGET_SECONDS deadline (set by its caller) across its
# pre-checks, unit reads and systemd-run, so the request's worst case stays under the client budget.
WEB_BUDGET_SECONDS = 13
# The system interpreter, not the web venv's: the apply runs stdlib-only, like the controller (the web unit's ExecStart).
SYSTEM_PYTHON = '/usr/bin/python3'


ONBOARDING_RECORD = 'onboarding.json'
# v1.1.1's rule exactly (onboarding.repo_url used re.I): the scheme and host are case-insensitive, and `.GIT` is a suffix.
_GITHUB_REPO_URL = re.compile(r'https://github\.com/([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9_.-]+?)(?:\.git)?/?', re.I)


def repo_url_parts(value) -> str:
    """The one GitHub repository URL rule (S9; onboarding.repo_url delegates here). Returns 'OWNER/REPO' or raises
    ManagementError. `.` and `..` are never a repository name."""
    match = _GITHUB_REPO_URL.fullmatch(value.strip()) if isinstance(value, str) else None
    if not match or match[2] in ('.', '..'):
        raise ManagementError('url must be a GitHub repository URL, e.g. https://github.com/owner/repository')
    return f'{match[1]}/{match[2]}'
ONBOARDING_UNIT = lifecycle.ONBOARDING_UNIT
_LOADED_STATES = lifecycle.LOADED_UNIT_STATES


def _transient_launch(unit_base: str, command: list[str], busy_label: str, *, deadline: float,
                      env_path: str | None = None) -> dict:
    """Start `command` in a transient user unit (survives a web restart). A loaded unit name is busy (ApplyBusy => 409);
    a missing or failing systemd-run is unavailable (RuntimeUnavailable => 503). Every bounded step (the unit reads and
    systemd-run) takes what is left of `deadline` (a time.monotonic() instant), so the caller's whole request is bounded.
    env_path (onboarding only) is passed as --setenv=PATH so gh, opencode and git resolve as in the web unit."""
    unit = f'{unit_base}.service'
    left = lambda: max(0.1, deadline - time.monotonic())
    existing = unit_state(unit, timeout=min(UNIT_TIMEOUT, left()))
    if existing is not None and existing.get('ActiveState') in _LOADED_STATES:
        raise ApplyBusy(f'{busy_label} is already running ({unit} is {existing["ActiveState"]})')
    # #127 slice 3: the web-started update or rollback unit excludes apply and onboarding, in both directions. A launch
    # of either one refuses while the update unit is loaded; the update launch refuses while apply or onboarding is
    # loaded. An unreadable state refuses (fail closed). Apply and onboarding keep their own exclusion as before.
    for other in _EXCLUSIVE_TRANSIENT_UNITS:
        if other == unit_base:  # bare names on both sides: a unit is never refused by its own check
            continue
        if unit_base != UPDATE_UNIT and other != UPDATE_UNIT:
            continue
        state = unit_state(f'{other}.service', timeout=min(UNIT_TIMEOUT, left()))
        if state is None:
            raise ApplyBusy(f'{busy_label} refused: the state of {other}.service cannot be read')
        if state.get('ActiveState') in _LOADED_STATES:
            raise ApplyBusy(f'{busy_label} refused: {other}.service is {state["ActiveState"]}; retry when it has finished')
    setenv = [f'--setenv=PATH={env_path}'] if env_path else []
    argv = ['systemd-run', '--user', f'--unit={unit_base}', '--collect', '--quiet', *setenv, '--', *command]
    timeout = left()
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError as exc:
        raise RuntimeUnavailable('systemd-run is not available; run the command from a terminal') from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeUnavailable(f'systemd-run did not complete: {exc.__class__.__name__}') from exc
    if proc.returncode != 0:
        # A name collision that appeared between the check and the launch is a busy run, not a server fault.
        again = unit_state(unit, timeout=min(UNIT_TIMEOUT, left()))
        if again is not None and again.get('ActiveState') in _LOADED_STATES:
            raise ApplyBusy(f'{busy_label} is already running')
        raise RuntimeUnavailable(f'systemd-run refused the {busy_label} launch (exit {proc.returncode})')
    return {'unit': unit, 'started': True}


def apply_launch(install_root: Path) -> dict:
    """POST apply: start `onboarding.py apply --yes` in a transient user unit so it survives a web restart.
    #127 R4: refused (409 busy) while a version transition is pending, before the unit starts. A CLI apply holds
    lifecycle.lock while it runs and its unit is inactive, so the unit check alone would accept a second apply that
    would queue behind it. The lock is probed without waiting, so the refusal is immediate and nothing is written."""
    if lifecycle._lifecycle_lock_held(install_root / lifecycle.LIFECYCLE_LOCK):
        raise SettingsBusy('an apply, update, rollback or uninstall holds lifecycle.lock; retry later')
    _refuse_transition_pending(install_root)
    return _transient_launch(APPLY_UNIT, [SYSTEM_PYTHON, str(install_root / 'onboarding.py'), 'apply', '--yes'], 'an apply',
                             deadline=time.monotonic() + WEB_BUDGET_SECONDS)


# A stable release tag, the only tag the web may ask for. It is validated here and passed as one argv element.
_STABLE_TAG = re.compile(r'v(\d+)\.(\d+)\.(\d+)')


def _update_preflight(install_root: Path) -> None:
    """Refuse (409) before any update or rollback unit starts. Reads only: the operation's own locks are taken by the
    CLI, so this is the fast refusal the operator sees in the GUI. Covers the lifecycle and onboarding locks and a
    leftover transition record (updates/transition.json). The transient units are checked by _transient_launch, which
    is bounded by its own deadline. Non-blocking probes only, so nothing here can wait, and nothing is created: the
    lock probes never make a lock file (a missing file is not held)."""
    import storage
    if lifecycle._lifecycle_lock_held(install_root / lifecycle.LIFECYCLE_LOCK):
        raise SettingsBusy('an update, rollback or uninstall holds lifecycle.lock; retry later')
    if lifecycle._lifecycle_lock_held(install_root / lifecycle.ONBOARDING_LOCK):
        raise SettingsBusy('an onboarding or settings write holds onboarding.lock; retry later')
    if (install_root / storage.TRANSITION_RECORD).exists() or (install_root / storage.TRANSITION_RECORD).is_symlink():
        raise LifecycleRefusal('an earlier update or rollback did not finish; ' + lifecycle.RECOVER_HINT)


def _rollback_candidate_preflight(install_root: Path, restore_state: bool) -> None:
    """Refuse (409) a rollback that the CLI would refuse anyway, before any unit starts. Without this the CLI fails
    before operation() and writes no progress record, so the GUI would report a started run that never recorded
    anything. Reads only: the kept candidate's presence, and for restore_state its SNAPSHOT.json state_copy flag."""
    import lifecycle
    previous = install_root / 'rollback' / 'previous'
    if not previous.is_dir():
        raise LifecycleRefusal('no previous release is kept; nothing to roll back to')
    if restore_state:
        doc = _json_file(previous / lifecycle.SNAPSHOT_RECORD)
        if not isinstance(doc, dict) or doc.get('state_copy') is not True:
            raise LifecycleRefusal('rollback --restore-state refused: the previous release kept no controller state '
                                   'copy; nothing was stopped')


def update_launch(install_root: Path, tag: str | None) -> dict:
    """POST update: start `onboarding.py update --yes [--tag TAG]` in the transient update unit (#127 slice 3).

    `tag` is the exact stable vX.Y.Z release the user saw and confirmed; it is validated here and passed as one argv
    element. None is refused: the GUI always names the tag it showed, so the installed tag is never guessed."""
    if not isinstance(tag, str) or not _STABLE_TAG.fullmatch(tag):
        raise ManagementError('tag must be a stable vX.Y.Z release')
    deadline = time.monotonic() + WEB_BUDGET_SECONDS
    _update_preflight(install_root)
    argv = [SYSTEM_PYTHON, str(install_root / 'onboarding.py'), 'update', '--tag', tag, '--yes']
    return _transient_launch(UPDATE_UNIT, argv, 'an update', env_path=os.environ.get('PATH', ''), deadline=deadline)


def rollback_launch(install_root: Path, restore_state: bool) -> dict:
    """POST rollback: start `onboarding.py rollback --yes [--restore-state]` in the transient update unit (#127 slice 3).

    `restore_state` is an explicit boolean from the confirmed dialog; it is never inferred."""
    if restore_state is not True and restore_state is not False:
        raise ManagementError('restore_state must be a boolean')
    deadline = time.monotonic() + WEB_BUDGET_SECONDS
    _update_preflight(install_root)
    _rollback_candidate_preflight(install_root, restore_state)
    argv = [SYSTEM_PYTHON, str(install_root / 'onboarding.py'), 'rollback', '--yes']
    if restore_state:
        argv.append('--restore-state')
    return _transient_launch(UPDATE_UNIT, argv, 'a rollback', env_path=os.environ.get('PATH', ''), deadline=deadline)


_NOTES_LIMIT = 4000  # release notes shown in the GUI: plain text, bounded
_UPDATE_RECORD_STATES = ('running', 'completed', 'failed')


def _update_unit_read(timeout: float) -> dict | None:
    """The update unit's state, or None when it cannot be read (the caller reports unknown)."""
    return unit_state(f'{UPDATE_UNIT}.service', timeout=timeout)


def _redacted_record(install_root: Path, record: dict) -> dict:
    """The progress record for the browser. Its message is the raw result or failure text (paths, gh stderr), so it is
    scrubbed here, at the read boundary, with the same secret list the other status surfaces use."""
    secrets = _runtime_secrets(install_root)
    clean = {key: record.get(key) for key in ('action', 'status', 'from', 'to', 'started', 'finished')}
    clean['message'] = _redact_text(_text(record.get('message')) or '', secrets, limit=2000)
    return clean


def _update_record_view(install_root: Path, unit: dict | None, locked: bool, transition: bool) -> dict | None:
    """The last progress record as the browser sees it. Only the CLI writes the record, so this never changes it.

    A record at `running` is live while the update unit is loaded, a lock is held (the short window before the unit
    reports) or a transition is pending. Otherwise it depends on the unit read: a unit that was read and is not loaded
    means the run is over without a final record, so the record shows as `interrupted`. A unit that could not be read
    (`unit` is None) proves nothing either way, so the record shows as `unknown`, never as `interrupted`."""
    import lifecycle
    raw = lifecycle.read_action_record(install_root)
    if raw is None:
        return None
    view = _redacted_record(install_root, raw)
    if view.get('status') not in _UPDATE_RECORD_STATES:
        view['status'] = 'unknown'
    if view['status'] == 'running':
        loaded = unit is not None and unit.get('ActiveState') in _LOADED_STATES
        if not loaded and not locked and not transition:
            view['status'] = 'unknown' if unit is None else 'interrupted'
    return view


def _candidate_web_unit(previous: Path) -> bool | None:
    """Whether the kept previous release declares the web unit, read from its own program set (#127 F5).

    True or False when the program set reads; None when it cannot be read, so the caller claims neither."""
    import lifecycle
    try:
        return lifecycle.WEB_UNIT in lifecycle.tree_units(lifecycle.installed_program(previous))
    except (lifecycle.LifecycleError, OSError, ValueError):
        return None


def updates_status(install_root: Path, now: float | None = None) -> dict:
    """GET updates/status: the local side of the AutoController release lifecycle (#127 slice 3). Reads only.

    Every piece is read on its own: an unreadable part is reported as unknown or null and never hides the others. No
    GitHub call here (see updates_available), so a GitHub outage cannot hide the installed version, the rollback candidate
    or the progress of a run. The progress `record` is the one the CLI wrote under lifecycle.lock (see
    lifecycle._recorded); a refused launch never writes it (management._update_preflight runs before any unit starts).
    """
    import lifecycle
    import storage
    installed = _text(lifecycle.installed_version(install_root))
    previous = install_root / 'rollback' / 'previous'
    previous_tag = _text(lifecycle.installed_version(previous)) if previous.is_dir() else None
    snapshot = _json_file(previous / lifecycle.SNAPSHOT_RECORD) if previous.is_dir() else None
    state_copy = snapshot.get('state_copy') is True if isinstance(snapshot, dict) else False
    locked = lifecycle._lifecycle_lock_held(install_root / lifecycle.LIFECYCLE_LOCK)
    transition = (install_root / storage.TRANSITION_RECORD).exists() or (install_root / storage.TRANSITION_RECORD).is_symlink()
    unit = _update_unit_read(min(UNIT_TIMEOUT, max(0.1, WEB_BUDGET_SECONDS - 1)))  # None: unreadable, reported unknown
    record = _update_record_view(install_root, unit, locked, transition)
    interrupted = record is not None and record.get('status') == 'interrupted'
    if transition:
        # #127: the shared recovery text; the GUI never runs it. The command is run on the server, not in the browser.
        recovery = 'on the server, ' + lifecycle.RECOVER_HINT + '; the GUI does not run it'
    elif interrupted:
        # The final record was not written, so the outcome is unknown: the run may have succeeded or failed.
        recovery = ('the outcome of the last update or rollback could not be confirmed; check the installed version '
                    'shown above and the service')
    else:
        recovery = None
    return {
        'installed': {'tag': installed},
        'rollback': {'available': previous.is_dir(), 'tag': previous_tag, 'state_copy': state_copy,
                     'restore_state_possible': state_copy and previous.is_dir(),
                     'web_unit': _candidate_web_unit(previous) if previous.is_dir() else None},
        'update_unit': {'state': 'unknown' if unit is None else (_text(unit.get('ActiveState')) or 'unknown')},
        'lock_held': locked,
        'transition_pending': transition,
        'record': record,
        'recovery': recovery,
    }


def updates_available(install_root: Path) -> dict:
    """GET updates/available: the latest published stable AutoController release (#127 slice 3). A live GitHub read.

    Separate from updates_status so a GitHub outage never hides the local state. Bounded by the management gh timeout
    (GH_CALL_TIMEOUT per call). Failure is `available: null` with `reason` (unavailable), never "up to date": the caller
    cannot tell an unknown answer from "no newer release" otherwise. Notes are untrusted text: plain, bounded, scrubbed.
    """
    import lifecycle
    import release_policy as releases
    repo = _update_repo(install_root)
    installed = _text(lifecycle.installed_version(install_root))
    if repo is None:
        return {'installed': installed, 'available': None, 'reason': 'update_repository in config.json is not OWNER/REPOSITORY'}
    try:
        data = _gh_json(['api', '--method', 'GET', f'repos/{repo}/releases/latest'])
    except GitHubError as exc:
        return {'installed': installed, 'available': None, 'reason': exc.detail}
    if (not isinstance(data, dict) or data.get('draft') or data.get('prerelease') or not data.get('published_at')
            or not isinstance(data.get('tag_name'), str) or not releases.version(data['tag_name'])):
        return {'installed': installed, 'available': None, 'reason': 'the latest GitHub release is not a published stable vX.Y.Z release'}
    tag = data['tag_name']
    newer = None
    if installed and releases.version(installed):
        newer = releases.version(tag) > releases.version(installed)
    notes = _redact_text(_text(data.get('body')) or '', _runtime_secrets(install_root), limit=_NOTES_LIMIT)
    return {'installed': installed, 'available': {
        'tag': tag, 'published_at': _text(data.get('published_at')), 'url': _text(data.get('html_url')),
        'notes': notes, 'newer': newer}, 'reason': None}


_UPDATE_REPO_DEFAULT = 'bigtcze/autocontroller'  # onboarding.py's default for an absent update_repository


def _update_repo(install_root: Path) -> str | None:
    """The update source (config.json `update_repository`, default as onboarding.py) as OWNER/REPOSITORY, or None when
    the configured value is not one. None refuses the live read (fail closed): it never silently checks another repo."""
    doc = _json_file(install_root / 'config.json')
    repo = doc.get('update_repository', _UPDATE_REPO_DEFAULT) if isinstance(doc, dict) else _UPDATE_REPO_DEFAULT
    if not isinstance(repo, str) or not re.fullmatch(
            r'[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*', repo):  # the rule of `onboarding.py update`
        return None
    return repo


def _onboarding_agents_gate(install_root: Path) -> None:
    """Refuse while a native role has no model and the managed config names no default model.

    An unset role falls back to the managed config's top-level `model` (RUNTIME.md). With neither, a role has no model,
    and onboarding (which restarts the runtime and then the controller) must not start autonomous work. Reads only.
    """
    import agent_roles
    import storage
    rows = storage.read_role_models(install_root / 'state' / storage.DB_NAME)
    _raw, doc = _read_managed(install_root)
    if agent_roles.normalise_default_model(doc.get('model')) is not None:
        return
    unassigned = agent_roles.unassigned_roles(rows, doc)
    if unassigned:
        raise LifecycleRefusal(
            f'AI agents are not assigned: no model for {", ".join(unassigned)}. Assign each of these roles in the '
            'setup wizard (Agents step) or with `autocontroller roles set ROLE MODEL`, or set a default "model" in '
            'state/runtime/config/opencode.json; then retry.')


def onboarding_launch(install_root: Path, url: str, add_ruleset: bool = False, project_number: int | None = None) -> dict:
    """POST onboarding: start `onboarding.py add --yes URL` (plus the consent flags) in a transient user unit.

    The URL is validated here (a GitHub repository URL, never a shell string) and passed as one argv element. Consent is
    explicit: --yes skips only the intro prompt; --add-ruleset is needed for a ruleset (see onboarding.ensure_required_check).
    Refused (409) before any unit starts while the native agents are unassigned (see _onboarding_agents_gate).
    """
    import lifecycle
    # One deadline for the whole request: the GitHub status (up to two bounded gh calls), the unit read and systemd-run.
    deadline = time.monotonic() + WEB_BUDGET_SECONDS
    repo = repo_url_parts(url)
    if lifecycle._lifecycle_lock_held(install_root / lifecycle.LIFECYCLE_LOCK):
        raise SettingsBusy('an update, rollback or uninstall holds lifecycle.lock; retry later')
    _refuse_transition_pending(install_root)  # #127 R4: onboarding writes config.json and controller.db
    try:
        # Probe only: take and release onboarding.lock so `add` cannot fail on it after the record is started.
        with lifecycle.locked(install_root / lifecycle.ONBOARDING_LOCK, blocking=False):
            pass
    except lifecycle.LifecycleError as exc:
        raise SettingsBusy('an onboarding or settings write holds onboarding.lock; retry later') from exc
    _onboarding_agents_gate(install_root)
    if not github_status()['ok']:
        raise GitHubRefusal('connect GitHub first (the sign-in must grant repo, project and workflow scopes)')
    argv = [SYSTEM_PYTHON, str(install_root / 'onboarding.py'), 'add', f'https://github.com/{repo}', '--yes']
    if add_ruleset:
        argv.append('--add-ruleset')
    if project_number is not None:
        argv += ['--project-number', str(int(project_number))]
    return _transient_launch(ONBOARDING_UNIT, argv, 'an onboarding', env_path=os.environ.get('PATH', ''),
                             deadline=deadline)


GH_BINARY = 'gh'
GH_HOST = 'github.com'
GH_DEVICE_URL = 'https://github.com/login/device'
GH_CALL_TIMEOUT = 4  # one status read is at most two calls (auth status, api -i user): 8 s
GH_CODE_DEADLINE = 5  # the connect POST waits at most this long for gh's code and URL
GH_REAP_SECONDS = 1  # bounded wait after kill; a child that ignores SIGKILL is abandoned
GH_ATTEMPT_SECONDS = 900
GH_RETAIN_SECONDS = 600  # a finished attempt keeps its status this long, then is pruned (item 4)
GH_SCOPES = 'repo,project,workflow'
# One limit for every owner Project list (github_projects and onboarding.project_for). A list longer than this is
# refused as truncated, never silently cut short.
PROJECT_LIST_LIMIT = 1000
_GH_CODE = re.compile(r'\b([A-Z0-9]{4}-[A-Z0-9]{4})\b')
_GH_URL = re.compile(r'https?://\S+')
_GH_ATTEMPTS: dict = {}
_GH_ATTEMPTS_LOCK = threading.Lock()


class GitHubError(ManagementError):
    """gh could not answer usefully (missing, failing, or unexpected device output): the adapter answers 503."""


class GitHubRefusal(ManagementError):
    """A GitHub sign-in the controller will not start (for example a temporary token in the environment): 409."""


def _gh(args: list[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run([GH_BINARY, *args], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              timeout=GH_CALL_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitHubError(f'gh did not complete: {exc.__class__.__name__}') from exc


def _token_in_environment() -> bool:
    return any(os.environ.get(name) for name in ('GH_TOKEN', 'GITHUB_TOKEN'))


def _kill_and_reap(proc: subprocess.Popen):
    """Kill a gh child and reap it, so no zombie is left. Bounded: a child that ignores SIGKILL is abandoned."""
    proc.kill()
    try:
        proc.wait(timeout=GH_REAP_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    _close_pipe(proc)


def github_status() -> dict:
    """GET github: gh login state for github.com, scope names and the required scopes still missing. Never a token."""
    required = sorted(GITHUB_REQUIRED_SCOPES)
    if _token_in_environment() or _gh(['auth', 'status', '--hostname', GH_HOST]).returncode:
        return {'logged_in': False, 'token_env': _token_in_environment(), 'scopes': [],
                'required_scopes': required, 'missing_scopes': required, 'ok': False}
    answer = _gh(['api', '-i', 'user'])
    if answer.returncode:
        raise GitHubError('gh could not read the signed-in account')
    scopes = github_scopes(answer.stdout)
    missing = sorted(GITHUB_REQUIRED_SCOPES - scopes)
    return {'logged_in': True, 'token_env': False, 'scopes': sorted(scopes), 'required_scopes': required,
            'missing_scopes': missing, 'ok': not missing}


def _pump_device_output(entry: dict):
    """Reads gh's output to EOF (so gh never blocks on a full pipe). Keeps only the one-time code and the URL.

    `ready` is set as soon as both are captured, so the POST does not wait for EOF (S1).
    """
    try:
        for line in entry['proc'].stdout:
            bad = False
            with _GH_ATTEMPTS_LOCK:
                if entry['state'] != 'pending':
                    continue
                if entry['code'] is None and (match := _GH_CODE.search(line)):
                    entry['code'] = match.group(1)
                if entry['url'] is None and (found := _GH_URL.search(line)):
                    entry['url'] = found.group(0).rstrip('.,')
                    if entry['url'] != GH_DEVICE_URL:
                        entry.update(state='failed', finished=time.time(),
                                     message='gh printed an unexpected verification URL')
                        bad = True
                if entry['code'] and entry['url']:
                    entry['ready'].set()
            if bad:
                _kill_and_reap(entry['proc'])
                return
    except (OSError, ValueError):
        pass
    finally:
        entry['ready'].set()


def _settle(entry: dict):
    """Move a pending attempt to its end state if gh has exited or its deadline passed. Caller holds the lock.

    Returns the process to kill (outside the lock) for an expired attempt, else None.
    """
    if entry['state'] != 'pending':
        return None
    rc = entry['proc'].poll()
    if rc is not None:
        entry.update(state='completed' if rc == 0 else 'failed', finished=time.time(),
                     message=None if rc == 0 else 'GitHub sign-in was not completed')
        return None
    if time.time() > entry['deadline']:
        entry.update(state='expired', finished=time.time(), message='the sign-in expired; start it again')
        return entry['proc']
    return None


def _sweep_attempts() -> list:
    """Settle every pending attempt, so one nobody polls cannot wedge reconnects (B3), and prune finished attempts
    older than GH_RETAIN_SECONDS (item 4). Returns processes to kill or close (outside the lock). Caller holds the lock."""
    doomed = [_settle(entry) for entry in _GH_ATTEMPTS.values()]
    now = time.time()
    for key in [k for k, v in _GH_ATTEMPTS.items() if v['state'] != 'pending' and now - v['finished'] > GH_RETAIN_SECONDS]:
        _close_pipe(_GH_ATTEMPTS.pop(key)['proc'])
    return [proc for proc in doomed if proc is not None]


def _close_pipe(proc: subprocess.Popen):
    """Close a finished process's stdout pipe, so the descriptor is not held for the life of the service."""
    if proc.stdout is not None and not proc.stdout.closed:
        proc.stdout.close()


def github_connect_start() -> dict:
    """POST github/connect: start the gh device flow (`gh auth login --web`, non-interactive) and return its code and URL.

    One sign-in at a time. A temporary GH_TOKEN/GITHUB_TOKEN refuses it, as onboarding does. Only the code and the
    GitHub device URL are kept from gh's output; nothing is logged.
    """
    if _token_in_environment():
        raise GitHubRefusal('unset GH_TOKEN/GITHUB_TOKEN first: the background service needs the persistent gh login')
    status = github_status()  # the one status read of this request
    if status['ok']:
        return {'status': 'connected'}
    # Signed in with some scopes: `auth refresh` adds the missing ones through the same device flow as login (B2).
    args = (['auth', 'refresh', '--hostname', GH_HOST, '--scopes', GH_SCOPES] if status['logged_in']
            else ['auth', 'login', '--hostname', GH_HOST, '--git-protocol', 'https', '--web', '--scopes', GH_SCOPES])
    with _GH_ATTEMPTS_LOCK:
        stale = _sweep_attempts()  # B3: an attempt nobody polls is settled before the busy check
        busy = any(v['state'] == 'pending' for v in _GH_ATTEMPTS.values())
        if not busy:
            entry = _spawn_device_flow(args)
            attempt = secrets.token_urlsafe(16)
            _GH_ATTEMPTS[attempt] = entry
    for proc in stale:
        _kill_and_reap(proc)
    if busy:
        raise SettingsBusy('a GitHub sign-in is already in progress; cancel it or wait for it to finish')
    threading.Thread(target=_pump_device_output, args=(entry,), daemon=True).start()
    entry['ready'].wait(GH_CODE_DEADLINE)
    kill = None
    with _GH_ATTEMPTS_LOCK:
        if entry['state'] == 'pending' and (entry['code'] is None or entry['url'] is None):
            entry.update(state='failed', finished=time.time(), message='gh did not print a device code')
            kill = entry['proc']
        failed, message = entry['state'] != 'pending', entry['message']
    if kill is not None:
        _kill_and_reap(kill)
    if failed:
        raise GitHubError(message or 'gh did not print a device code')
    return {'status': 'pending', 'attempt_id': attempt, 'code': entry['code'], 'url': entry['url'],
            'expires': int(entry['deadline'])}


def _spawn_device_flow(args: list[str]) -> dict:
    """Start a gh device command (login or refresh) with its output piped. Caller holds the lock."""
    try:
        proc = subprocess.Popen([GH_BINARY, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
    except OSError as exc:
        raise GitHubError(f'gh could not start: {exc.__class__.__name__}') from exc
    return {'proc': proc, 'state': 'pending', 'code': None, 'url': None, 'message': None, 'finished': None,
            'ready': threading.Event(), 'deadline': time.time() + GH_ATTEMPT_SECONDS}


def _gh_attempt(attempt: str) -> dict:
    if not isinstance(attempt, str) or not OPAQUE_ID.fullmatch(attempt):
        raise ManagementError('attempt id is malformed')
    with _GH_ATTEMPTS_LOCK:
        entry = _GH_ATTEMPTS.get(attempt)
    if entry is None:
        raise NotFound('unknown GitHub sign-in attempt')
    return entry


def github_connect_status(attempt: str) -> dict:
    """GET github/connect/{attempt}: pending, completed, failed, expired or cancelled. The login is verified by github_status."""
    entry = _gh_attempt(attempt)
    with _GH_ATTEMPTS_LOCK:
        kill = _settle(entry)
        out = {'status': entry['state'], 'message': entry['message']}
    if kill is not None:
        _kill_and_reap(kill)  # N1: kill and reap outside the lock
    return out


def github_connect_cancel(attempt: str) -> dict:
    """DELETE github/connect/{attempt}: stop a pending gh sign-in. A finished attempt keeps its status."""
    entry = _gh_attempt(attempt)
    with _GH_ATTEMPTS_LOCK:
        pending = entry['state'] == 'pending'
        if pending:
            entry.update(state='cancelled', finished=time.time(), message='cancelled')
    if pending:
        _kill_and_reap(entry['proc'])
    return {'status': entry['state']}


def github_repositories(install_root: Path) -> dict:
    """GET github/repositories: pushable, unarchived repositories the account reaches (owner, collaborator, org member).

    One page of 100 from `gh api user/repos` (bounded: one call under GH_CALL_TIMEOUT). Accounts with more than 100
    matching repositories see only the first page; the response does not say so. `configured` is true when config.json
    already has the repository.
    """
    data = _gh_json(['api', 'user/repos?affiliation=owner,collaborator,organization_member&per_page=100'])
    if not isinstance(data, list):
        raise GitHubError('gh returned an unexpected repository list')
    doc = _json_file(install_root / 'config.json')
    entries = doc.get('projects') if isinstance(doc, dict) and isinstance(doc.get('projects'), list) else []
    configured = {e['repo'].lower() for e in entries if isinstance(e, dict) and isinstance(e.get('repo'), str)}
    rows = []
    for item in data:
        if not isinstance(item, dict) or item.get('archived'):
            continue
        name = item.get('full_name')
        perms = item.get('permissions') if isinstance(item.get('permissions'), dict) else {}
        if not isinstance(name, str) or not _GH_REPO.fullmatch(name) or not (perms.get('push') or perms.get('admin')):
            continue
        rows.append({'repo': name, 'default_branch': _text(item.get('default_branch')), 'private': bool(item.get('private')),
                     'admin': bool(perms.get('admin')), 'configured': name.lower() in configured})
    return {'repositories': rows}


_GH_REPO = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+')
_GH_OWNER = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}')


def github_projects(owner: str) -> dict:
    """GET github/projects?owner=: the owner's open Projects (number, title, url). Read-only."""
    if not isinstance(owner, str) or not _GH_OWNER.fullmatch(owner):
        raise ManagementError('owner must be a GitHub login')
    # --closed: gh's totalCount counts closed Projects, so without it a complete list looks truncated (issue #326).
    data = _gh_json(['project', 'list', '--owner', owner, '--format', 'json', '--limit', str(PROJECT_LIST_LIMIT), '--closed'])
    rows = data.get('projects') if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise GitHubError('gh returned an unexpected Project list')
    if data.get('totalCount', len(rows)) > len(rows):
        raise GitHubError('the Project list is truncated; refusing an incomplete selection')
    out = [{'number': p.get('number'), 'title': _text(p.get('title')), 'url': _text(p.get('url'))}
           for p in rows if isinstance(p, dict) and not p.get('closed') and isinstance(p.get('number'), int)]
    return {'owner': owner, 'projects': out}


def _gh_json(args: list[str]):
    answer = _gh(args)
    if answer.returncode:
        raise GitHubError(f'gh {args[0]} {args[1] if len(args) > 1 else ""} failed (exit {answer.returncode})')
    try:
        return json.loads(answer.stdout)
    except ValueError as exc:
        raise GitHubError('gh returned invalid JSON') from exc


def project_backlog(install_root: Path, name: str) -> dict:
    """GET projects/{name}/backlog: the controller's view of the project's active items (the Project's item list).

    Read-only; the items come from the same GraphQL-backed reader the controller uses. A GitHub failure is a 503.
    """
    entry = _project_entry(install_root, _resolved_name(install_root, name))
    controller = _controller_module()
    # active_items needs only the owner and number (no ensure_metadata). Its GraphQL paging calls gh through the
    # controller's _graphql with the controller's own 240 s timeout, not GH_CALL_TIMEOUT, so this route is NOT bounded
    # under 15 s and can be slow on a large board (documented in docs/WEB.md; the controller takes no timeout argument).
    try:
        project = controller.GitHubProject(entry['repo'], str(entry['project_owner']), int(entry['project_number']))
        active = project.active_items()
    except controller.ControllerError as exc:
        # The controller's text can carry gh's stderr; the web shows a fixed, actionable line and the cause stays here.
        raise GitHubError(f'the project backlog could not be read: {exc}',
                          detail='the project backlog could not be read from GitHub; check gh sign-in and the '
                                 'project on the GitHub page, then retry') from exc
    task = _current_task(install_root, entry['name'])  # one store read for every item
    items = [{'number': i.get('number'), 'title': _text(i.get('title')), 'url': _text(i.get('url')),
              'status': _text(i.get('status')),
              'task': _task_view(task) if task and task.get('number') == i.get('number') else None}
             for i in active]
    return {'project': entry['name'], 'items': items}


def _task_view(task: dict) -> dict:
    # A selection has no Issue yet: its checkpoint number (0 or null) is never shown (issue #357: never Issue #0).
    number = None if task.get('kind') == 'selection' else task.get('number')
    return {'kind': task.get('kind'), 'number': number, 'phase': task.get('phase'),
            'url': _text(task.get('url')), 'pr_number': task.get('pr_number')}


def _drain_requested(install_root: Path) -> bool:
    """A live drain request (controller_activation.drain_requested). Read-only; a failure reads as no drain."""
    import controller_activation
    import controller_base
    try:
        return bool(controller_activation.drain_requested(install_root / 'state'))
    except (OSError, ValueError, controller_base.ControllerError):
        return False


def _project_activity_view(store, install_root: Path, name: str, task: dict | None, now: float,
                           drain: bool, scrub=str, deadline: float | None = None) -> dict:
    """GET projects `activity`: one view from the worker's live record and the controller.db facts this read already
    opens. The runtime session evidence is read only when `deadline` is given (GET projects passes the shared status
    deadline; status() never does) and only for a pending marker of an owned task. Never raises."""
    import project_activity
    import lifecycle
    marker = _store_read(store, 'load_marker', name)
    session = None
    if deadline is not None and marker is not None and task:
        session = lifecycle.task_session(marker, install_root, deadline=deadline)
    views = {'record': project_activity.live_record(install_root / 'state', name),
             'checkpoint': task, 'drain': drain, 'scrub': scrub,
             'release': _store_read(store, 'load_release', name),
             'retries': _store_read(store, 'load_retries', name) or {},
             'backoff': _store_read(store, 'load_backoff', name) or {},
             'blockers': _store_read(store, 'load_blockers', name) or {},
             'cooldowns': _github_cooldowns(store),
             'quota_blocked': lifecycle._quota_blocked(store),
             'marker': marker is not None,
             'session': session}
    try:
        return project_activity.project_activity(views, now=now)
    except Exception:  # a malformed record or fact must never fail GET projects; the view is unknown instead
        return {'code': 'unknown', 'evidence': 'state', 'work': None, 'since': None, 'until': None,
                'reason': None, 'session_id': None, 'blockers': []}


def _github_cooldowns(store) -> dict:
    """The shared GitHub cooldowns from controller.db's budget record. Empty when unreadable."""
    doc = _store_read(store, 'load_budget') or {}
    cooldowns = doc.get('cooldowns') if isinstance(doc, dict) else None
    return cooldowns if isinstance(cooldowns, dict) else {}


def _current_task(install_root: Path, name: str) -> dict:
    """The owned unfinished checkpoint of one project ({} when none or no readable store). Read-only."""
    store, _problem = _open_store(install_root)
    if store is None:
        return {}
    try:
        return _store_read(store, 'load_checkpoint', name) or {}
    finally:
        store.close()


def _project_entry(install_root: Path, name: str) -> dict:
    doc = _json_file(install_root / 'config.json') or {}
    for entry in doc.get('projects') or []:
        if isinstance(entry, dict) and entry.get('name') == name:
            return entry
    raise NotFound(f'unknown project {name!r}')


RELEASE_NOTES_LIMIT = 20000


def releases_list(install_root: Path) -> dict:
    """GET releases: per project, the unfinished release (proposal, evidence, approval state), the release decision
    and whether releases are enabled. Read-only; nothing here posts an approval."""
    doc = _json_file(install_root / 'config.json')
    entries = doc.get('projects') if isinstance(doc, dict) and isinstance(doc.get('projects'), list) else []
    configs = [e for e in entries if isinstance(e, dict) and isinstance(e.get('name'), str)]
    store, problem = _open_store(install_root)
    if store is None:
        # No readable controller.db: every project is listed with no release state. `database` says why, so the page
        # does not claim "cannot be read" for a stopped upgrade that is only pending a migration (#301).
        return {'releases': [_release_row(e, None, None) for e in configs], 'available': False, 'database': problem}
    try:
        rows = [_release_row(e, _store_read(store, 'load_release', e['name']),
                             _store_read(store, 'load_decision', e['name'])) for e in configs]
    finally:
        store.close()
    return {'releases': rows, 'available': True, 'database': 'normal'}


def _store_result(store, loader: str, *args) -> tuple:
    """(value, ok): ok is False when the read failed (a corrupt row or a database error), so a caller can tell a failed
    read from a missing value. Never raises for those errors."""
    import sqlite3
    import storage
    try:
        return getattr(store, loader)(*args), True
    except (storage.StorageError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
        return None, False


def _store_read(store, loader: str, *args):
    """One read through an open Store; None when the value is missing or unreadable (a corrupt row is null, never a
    500). Use _store_result where a failed read must not look like a missing value."""
    return _store_result(store, loader, *args)[0]


def _release_row(entry: dict, current: dict | None, decision: dict | None) -> dict:
    return {'project': entry['name'], 'repo': _text(entry.get('repo')), 'enabled': bool(entry.get('enabled', True)),
            'release_enabled': _release_enabled(entry), 'release': _release_view(current) if current else None,
            'decision': decision.get('outcome') if isinstance(decision, dict) else None}


def _release_enabled(entry: dict) -> bool:
    release = entry.get('release')
    return bool(release.get('enabled', True)) if isinstance(release, dict) else True


def _release_summary(coord: dict) -> dict:
    """The short release view for /status and /projects polling (N2). The full view is in GET releases."""
    return {'type': coord.get('type'), 'phase': coord.get('phase'), 'tag': coord.get('tag'), 'number': coord.get('number')}


def _release_view(coord: dict) -> dict:
    """One unfinished release: its identity, the qualification and request evidence, the release PRs in scope and notes.

    The approval block is display only. It appears for a FEATURE release in the approval phase with a persisted
    request; the phrase is the one the owner would post, and nothing here posts it.
    """
    import release_policy
    qual = coord.get('qualification') if isinstance(coord.get('qualification'), dict) else {}
    request = coord.get('request') if isinstance(coord.get('request'), dict) else None
    tag = _text(coord.get('tag')) or _text(request.get('tag') if request else None)
    # The controller binds approval to the candidate SHA (controller_release_publication.py). With no candidate there is no phrase
    # the controller would accept, so approval is null (item 9): the qualification SHA is never used for it.
    sha = _text(coord.get('candidate'))
    approval = None
    if coord.get('type') == 'FEATURE' and coord.get('phase') == 'approval' and request is not None and tag and sha:
        approval = {'tag': tag, 'sha': sha, 'phrase': f'{release_policy.APPROVAL_RESPONSE} {tag} {sha}'}
    notes = _text(coord.get('notes')) or ''
    return {'type': coord.get('type'), 'phase': coord.get('phase'), 'number': coord.get('number'), 'tag': coord.get('tag'),
            'candidate': coord.get('candidate'), 'baseline': coord.get('baseline'),
            'qualification': {'sha': qual.get('sha'), 'run_id': qual.get('run_id')},
            'request': request is not None, 'version_scope': list(coord.get('version_scope') or []),
            'notes': notes[:RELEASE_NOTES_LIMIT], 'approval': approval}


def _open_store(install_root: Path):
    import lifecycle
    import storage
    return lifecycle._open_status_store(install_root / 'state' / storage.DB_NAME)


def project_github_releases(install_root: Path, name: str) -> dict:
    """GET projects/{name}/github-releases: the published GitHub releases of the project's repo (tag, name, date, draft).

    gh only, read-only. The repository comes from config; nothing is fetched for an unknown project.
    """
    entry = _project_entry(install_root, _resolved_name(install_root, name))
    repo = entry.get('repo')
    if not isinstance(repo, str) or not _GH_REPO.fullmatch(repo):
        raise ManagementError('the project has no valid repository')
    data = _gh_json(['release', 'list', '--repo', repo, '--limit', '30', '--json', 'tagName,name,publishedAt,isDraft,isPrerelease'])
    rows = [{'tag': _text(r.get('tagName')), 'name': _text(r.get('name')), 'published_at': _text(r.get('publishedAt')),
             'draft': bool(r.get('isDraft')), 'prerelease': bool(r.get('isPrerelease'))}
            for r in data if isinstance(r, dict)]
    return {'project': entry['name'], 'releases': rows}


def onboarding_status(install_root: Path) -> dict:
    """GET onboarding: the last add record (state/onboarding.json) and the transient unit's state. Read-only.
    A failed add records its raw failure text (gh stderr, OS errors), so the record is redacted at this read boundary."""
    record = _scrub_value(_json_file(install_root / 'state' / ONBOARDING_RECORD), _runtime_secrets(install_root))
    unit = unit_state(f'{ONBOARDING_UNIT}.service')
    return {'record': record, 'unit': _unit_summary(unit)}


def recovery_submit(install_root: Path, name: str) -> dict:
    """POST projects/{name}/recovery. Unknown project => NotFound; lifecycle refusals => LifecycleError (409)."""
    import lifecycle
    _resolved_name(install_root, name)
    try:
        return lifecycle.submit_project_recovery(install_root, name)
    except lifecycle.LifecycleError as exc:
        raise _refusal(exc) from exc


def recovery_status(install_root: Path, name: str) -> dict:
    """GET projects/{name}/recovery: the latest outcome and the pending request summary. Read-only."""
    import lifecycle
    canonical = _resolved_name(install_root, name)
    state = install_root / 'state'
    request, problem = lifecycle.read_recovery_request(state, canonical)
    summary = None
    if request is not None:
        summary = {'nonce': request.get('nonce'), 'requested_at': request.get('requested_at'),
                   'task': request.get('task'), 'execution': request.get('execution')}
    return {'project': canonical, 'pending': summary, 'pending_problem': problem,
            'result': _scrub_value(lifecycle.read_recovery_result(state, canonical), _runtime_secrets(install_root))}


# ---------------------------------------------------------------- web error contract

# One mapping from management refusal to (HTTP status, stable code). Most specific class first: the first isinstance
# match wins, so each subclass that must not fall into its base's row is listed above it. Any other ManagementError is
# a 422 invalid_request. docs/WEB.md ("Error contract") documents the same table.
_PUBLIC_ERRORS = (
    (AuthError, 503, 'auth_unavailable'),
    (SetupTokenError, 403, 'invalid_setup_token'),
    (SetupError, 409, 'already_configured'),
    (ProxyHeaderError, 400, 'bad_forwarded_headers'),
    (NotFound, 404, 'not_found'),
    (MemoryUnavailable, 503, 'memory_unavailable'),
    (MemoryConflict, 409, 'conflict'),
    (SettingsConflict, 409, 'conflict'),
    (SettingsBusy, 409, 'busy'),
    (RuntimeNotReady, 503, 'runtime_not_ready'),  # before RuntimeUnavailable: the first isinstance match wins
    (RuntimeUnavailable, 503, 'runtime_unavailable'),
    (ProviderError, 422, 'provider_error'),
    (CredentialsWouldMove, 409, 'credentials_would_move'),
    (ProviderRefusal, 409, 'refused'),
    (SettingsError, 422, 'invalid_settings'),
    (GitHubRefusal, 409, 'refused'),
    (GitHubError, 503, 'github_unavailable'),
    (LifecycleRefusal, 409, 'refused'),
)


def public_error(exc: ManagementError) -> tuple[int, str, str]:
    """(status, code, public detail) for one refusal. The detail is the exception's authored `detail`, never str(exc)."""
    for cls, status, code in _PUBLIC_ERRORS:
        if isinstance(exc, cls):
            return status, code, exc.detail
    return 422, 'invalid_request', exc.detail


def error_chain(exc: BaseException) -> list[BaseException]:
    """The exception, then its causes in order (an unsuppressed context counts as a cause). Bounded, cycle-safe."""
    chain: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and len(chain) < 8 and not any(current is seen for seen in chain):
        chain.append(current)
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return chain


def log_worthy(exc: BaseException, detail: str, status: int, always: bool = False) -> bool:
    """Whether a mapped refusal writes a diagnostic line to the service log. Ordinary authored refusals (an unknown
    project, a validation message, a stopped runtime polled every few seconds) write nothing. A line is written when:
    - `always` (an unhandled failure), or
    - the response text is not the exception's own message (the message carries more than is shown: a wrapper), or
    - the status is 5xx and any cause in the chain carries text the public detail does not already contain."""
    if always:
        return True
    if str(exc) != detail:
        return True
    if status < 500:
        return False
    # A cause's own text must be new to the reader (a cause with no message is named by its class instead).
    return any((str(cause) or cause.__class__.__name__) not in detail for cause in error_chain(exc)[1:])


# ---------------------------------------------------------------- CLI

def serve(install_root: Path):
    """Replaces this process with this program's own venv python running web_app.py. Refuses (nonzero) before exec.

    The venv always belongs to the program that runs (PROGRAM_ROOT); install_root supplies config.json and state/.
    """
    venv = web_venv_dir(PROGRAM_ROOT)
    verify_web_venv(venv, PROGRAM_ROOT)
    load_web_config(install_root)
    python = str(python_of(venv))
    os.execv(python, [python, str(PROGRAM_ROOT / 'web_app.py'), '--install-root', str(install_root)])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='AutoController web service management (stdlib only).')
    commands = parser.add_subparsers(dest='command', required=True)
    env = commands.add_parser('web-env', help='private web venv')
    actions = env.add_subparsers(dest='action', required=True)
    for action in ('install', 'verify'):
        sub = actions.add_parser(action)
        sub.add_argument('--target', type=Path, default=PROGRAM_ROOT,
                         help='install root whose runtime/ holds the venv (default: this checkout/install)')
    serve_cmd = commands.add_parser('serve', help='run the web service (replaces this process)')
    serve_cmd.add_argument('--install-root', type=Path, default=PROGRAM_ROOT)
    args = parser.parse_args(argv)
    try:
        if args.command == 'serve':
            serve(args.install_root.resolve())
            return 0
        root = args.target.resolve()
        if args.action == 'install':
            venv = install_web_venv(root)
        else:
            venv = web_venv_dir(root)
            verify_web_venv(venv, root)
        print(f'web venv ok: {venv}')
    except ManagementError as exc:
        print(f'management: {exc}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
