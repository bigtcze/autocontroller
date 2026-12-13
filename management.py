#!/usr/bin/env python3
"""Management services for the optional web service (issue #119). Standard library only.

The web service runs FastAPI inside a private, hash-pinned venv (runtime/web-<sha12>/). Every security decision
lives here, stdlib only, so the system python3 and the tests can import it. web_app.py is a thin adapter.
"""
import argparse
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import shutil
import stat as stat_module
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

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
    'Content-Security-Policy': "default-src 'self'; frame-ancestors 'none'; base-uri 'none'",
    'X-Content-Type-Options': 'nosniff',
    'X-Frame-Options': 'DENY',
    'Referrer-Policy': 'same-origin',
}
_HOST_RE = re.compile(r'[A-Za-z0-9.-]{1,253}(:\d{1,5})?|\[[0-9A-Fa-f:.]{2,45}\](:\d{1,5})?')
_PIN_RE = re.compile(r'([A-Za-z0-9_.-]+)==([^\s\\]+)')


class ManagementError(Exception):
    """One clear refusal: the CLI prints it on stderr and exits nonzero."""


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
        raise ManagementError(f'{argv[0]} failed: {exc}{hint}') from exc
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
        raise ManagementError(f'web venv check failed: {exc}; fix: {fix_command(install_root)}') from exc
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
        raise ManagementError(f'web.trusted_proxies has an invalid entry: {exc}') from exc
    return out


def load_web_config(install_root: Path) -> dict:
    """Only the `web` section of config.json is read by the web service. Missing file means defaults."""
    path = install_root / 'config.json'
    try:
        raw = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return validate_web_config(None)
    except OSError as exc:
        raise ManagementError(f'cannot read {path}: {exc}') from exc
    try:
        config = json.loads(raw)
    except ValueError as exc:
        raise ManagementError(f'{path} is not valid JSON: {exc}') from exc
    if not isinstance(config, dict):
        raise ManagementError(f'{path} must contain a JSON object')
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
        raise AuthError('auth.json password record is corrupt') from exc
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
        raise AuthError(f'{path} is unreadable: {exc}') from exc
    corrupt = AuthError(f'{path} is corrupt: login and setup are refused; restore it, or to reset the password '
                        'delete it and restart the web service')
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
UNIT_PROPERTIES = ('ActiveState', 'SubState', 'MainPID', 'NRestarts')
UNIT_TIMEOUT = 10
RUNTIME_TIMEOUT = 5
LOG_TAIL_BYTES = 256 * 1024
LOG_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}')


def _json_file(path: Path):
    """A parsed JSON object from a regular, non-symlink file; None for anything else (never raises)."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        doc = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    return doc if isinstance(doc, dict) else None


def unit_state(unit: str) -> dict | None:
    """systemctl --user show for one unit. None when it cannot be read (the caller reports unknown, never stopped)."""
    argv = ['systemctl', '--user', 'show', unit, *(f'-p{p}' for p in UNIT_PROPERTIES)]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=UNIT_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    values = {}
    for line in proc.stdout.splitlines():
        key, sep, value = line.partition('=')
        if not sep or key not in UNIT_PROPERTIES or key in values:
            return None
        values[key] = value
    return values if set(values) == set(UNIT_PROPERTIES) else None


def _identity_alive(pid, started) -> bool:
    """The pid + start-ticks identity rule (same as lifecycle.controller_ready): both must match the live process."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        stat_text = Path(f'/proc/{pid}/stat').read_text(encoding='utf-8', errors='replace')
        ticks = int(stat_text[stat_text.rindex(')') + 2:].split()[19])
    except (OSError, ValueError, IndexError):
        return False
    return isinstance(started, int) and not isinstance(started, bool) and ticks == started


def pending_changes(install_root: Path, current_config_sha256: str, roles_now: str | None,
                    controller_marker: dict | None, runtime_record: dict | None) -> dict:
    """pending.config / pending.roles as true, false or 'unknown' (never guessed).

    config: the running controller loaded a config whose digest differs from the file now. Unknown when the
    controller is running but its marker has no digest (an older controller), or the file cannot be read.
    roles: the runtime is live and its served roles digest differs from the database now. Unknown when the
    runtime record has no digest or the database could not be read.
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
    return {'config': config, 'roles': roles}


def config_digest(install_root: Path) -> str | None:
    try:
        return hashlib.sha256((install_root / 'config.json').read_bytes()).hexdigest()
    except OSError:
        return None


def roles_digest(install_root: Path) -> str | None:
    """sha256 of the canonical role rows serve reads (same path rule and digest as managed_runtime._roles_digest)."""
    import storage
    try:
        rows = storage.read_role_models(storage.role_db_path(os.environ, install_root))
    except Exception:
        return None
    return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()


def _runtime_record(install_root: Path) -> dict | None:
    """The live managed server record (pid + start ticks checked), or None. Same path rule as managed_runtime."""
    import managed_runtime
    doc = _json_file(managed_runtime.runtime_base(install_root) / 'server.json')
    if doc is None or not _identity_alive(doc.get('pid'), doc.get('started')):
        return None
    return doc


def _controller_marker(install_root: Path) -> dict | None:
    doc = _json_file(install_root / 'state' / 'ready.json')
    return doc if doc is not None and _identity_alive(doc.get('pid'), doc.get('started')) else None


def status(install_root: Path, now: float | None = None) -> dict:
    """GET status: install version, controller/runtime/web unit state, pending changes, project summary.

    Reads only; a missing or unreadable piece is reported as unknown or null. Reuses lifecycle's project and drain
    views (no new state machine).
    """
    import lifecycle
    now = time.time() if now is None else now
    controller = _controller_marker(install_root)
    runtime = _runtime_record(install_root)
    units = {'controller': unit_state(UNIT_CONTROLLER), 'runtime': unit_state(UNIT_RUNTIME),
             'apply': unit_state(f'{APPLY_UNIT}.service')}
    pending = pending_changes(install_root, config_digest(install_root), roles_digest(install_root),
                              controller, runtime)
    summary = {}
    for project in projects(install_root, now):
        summary[project['name']] = project['state']
    return {
        'version': lifecycle.installed_version(install_root) or 'unknown',
        'controller': {'running': lifecycle.controller_running(install_root),
                       'unit': _unit_summary(units['controller'])},
        'runtime': {'live': runtime is not None, 'unit': _unit_summary(units['runtime'])},
        'web': {'unit': _unit_summary(unit_state(UNIT_WEB))},
        'drain': {'requested': (install_root / 'state' / 'drain.request').exists()},
        'pending': pending,
        'apply': {'record': _json_file(install_root / 'state' / 'apply.json'),
                  'unit': _unit_summary(units['apply'])},
        'projects': summary,
    }


def _unit_summary(values: dict | None) -> dict:
    if values is None:
        return {'state': 'unknown'}
    return {'state': values['ActiveState'], 'sub': values['SubState'], 'restarts': values['NRestarts']}


def projects(install_root: Path, now: float | None = None) -> list[dict]:
    """Configured projects with the derived lifecycle state (lifecycle.project_state). Unreadable DB => unknown."""
    import lifecycle
    import storage
    now = time.time() if now is None else now
    doc = _json_file(install_root / 'config.json')
    entries = doc.get('projects') if isinstance(doc, dict) else None
    if not isinstance(entries, list):
        return []
    store, _problem = lifecycle._open_status_store(install_root / 'state' / storage.DB_NAME)
    out = []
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
            state = lifecycle.project_state(lifecycle._project_views(store, name), now=now)
        out.append({'name': name, 'repo': entry.get('repo'), 'enabled': not disabled, 'state': state})
    if store is not None:
        store.close()
    return out


def _resolved_name(install_root: Path, name: str) -> str:
    """The configured project's name, or NotFound (404). Only the lookup is mapped; other failures stay as they are."""
    import lifecycle
    try:
        return lifecycle.resolve_project(install_root, name)['name']
    except lifecycle.LifecycleError as exc:
        raise NotFound(str(exc)) from exc


def project_diagnostics(install_root: Path, name: str, now: float | None = None) -> dict:
    """lifecycle.project_diagnostics (read-only). Unknown project => NotFound (404)."""
    import lifecycle
    _resolved_name(install_root, name)
    try:
        return lifecycle.project_diagnostics(install_root, name, now)
    except lifecycle.LifecycleError as exc:
        raise _refusal(exc) from exc


class NotFound(ManagementError):
    """Unknown project or resource: the adapter answers 404."""


class LifecycleRefusal(ManagementError):
    """A lifecycle refusal (LifecycleError from lifecycle.py): the adapter answers 409 with the message."""


def _refusal(exc):
    return LifecycleRefusal(str(exc))


def engram(install_root: Path) -> dict:
    """lifecycle.engram_diagnostics with the controller unit state (None when unreadable). Never starts Engram.

    The controller unit is the one lifecycle's engram_expected reads (a clean controller stop is not an Engram fault).
    """
    import lifecycle
    try:
        return lifecycle.engram_diagnostics(install_root, unit=unit_state(UNIT_CONTROLLER))
    except (lifecycle.LifecycleError, OSError) as exc:
        raise _refusal(exc) from exc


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
        if info.st_size > LOG_TAIL_BYTES:
            handle.seek(info.st_size - LOG_TAIL_BYTES)
        return handle.read(LOG_TAIL_BYTES)


def runtime_probe(install_root: Path) -> dict:
    """GET runtime: the live OpenCode server's /api/info version, over loopback with a 5 s timeout.

    server.json and the secret come from managed_runtime's public helper. Any failure is `runtime_unavailable`
    (the adapter answers 503). There is deliberately no passthrough of arbitrary OpenCode routes.
    """
    import managed_runtime
    try:
        url, password = managed_runtime.live_endpoint(install_root)
    except managed_runtime.ManagedRuntimeError as exc:
        raise RuntimeUnavailable(str(exc)) from exc
    except Exception as exc:
        raise RuntimeUnavailable(f'runtime record unreadable: {exc.__class__.__name__}') from exc
    import base64
    import urllib.error
    import urllib.request
    request = urllib.request.Request(url + '/api/info', headers={
        'Authorization': 'Basic ' + base64.b64encode(f'opencode:{password}'.encode('utf-8')).decode('ascii')})
    # An empty ProxyHandler: loopback must never be routed through an HTTP proxy from the environment.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=RUNTIME_TIMEOUT) as response:
            raw = response.read(64 * 1024)
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise RuntimeUnavailable(f'runtime did not answer: {exc.__class__.__name__}') from exc
    try:
        doc = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        raise RuntimeUnavailable('runtime answered with invalid JSON') from None
    version = doc.get('version') if isinstance(doc, dict) else None
    if not isinstance(version, str) or not version:
        raise RuntimeUnavailable('runtime answered without a version')
    return {'version': version, 'live': True}


class RuntimeUnavailable(ManagementError):
    """The OpenCode runtime cannot be reached: the adapter answers 503 runtime_unavailable."""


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


def _controller_module():
    """autonomy-controller.py loaded once, for its validate_config (the one config rule)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location('autocontroller_settings', PROGRAM_ROOT / 'autonomy-controller.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _is_credential(key) -> bool:
    import managed_runtime
    return managed_runtime.is_credential_env(str(key).upper())


def redact(value, key=None):
    """A copy with every non-empty credential-named string replaced by the placeholder (never the value)."""
    if isinstance(value, dict):
        return {k: redact(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, key) for v in value]
    if key is not None and isinstance(value, str) and value and _is_credential(key):
        return REDACTED
    return value


def _restore(incoming, current, key=None):
    """Put back the stored value wherever the client sent the placeholder. A placeholder with nothing stored is refused."""
    if isinstance(incoming, dict):
        base = current if isinstance(current, dict) else {}
        return {k: _restore(v, base.get(k), k) for k, v in incoming.items()}
    if isinstance(incoming, list):
        base = current if isinstance(current, list) else []
        return [_restore(v, base[i] if i < len(base) else None, key) for i, v in enumerate(incoming)]
    if incoming == REDACTED and key is not None and _is_credential(key):
        if not isinstance(current, str) or not current:
            raise SettingsError(f'{key} is redacted but has no stored value; send the real value')
        return current
    return incoming


# Top-level keys that the web settings path never writes: they belong to onboarding, install or the operator's
# runtime wiring (the same reason identity fields are refused).
PROTECTED_TOP_LEVEL = frozenset({'opencode', 'wrapper', 'state_dir'})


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
        raise SettingsError(str(exc)) from exc


def _deep_merge(base, changes):
    """Recursive merge for PATCH: objects merge key by key at any depth; lists and scalars are replaced."""
    if isinstance(changes, dict) and isinstance(base, dict):
        out = dict(base)
        for key, value in changes.items():
            out[key] = _deep_merge(base.get(key), value) if key in base else value
        return out
    return changes


def _merge(current: dict, changes: dict) -> dict:
    """Form (PATCH) merge: nested objects merge at any depth; a projects object is keyed by existing project name."""
    merged = json.loads(json.dumps(current))
    for key, value in changes.items():
        if key == 'projects':
            if not isinstance(value, dict):
                raise SettingsError('form projects must be an object keyed by project name')
            by_name = {p.get('name'): p for p in merged.get('projects', []) if isinstance(p, dict)}
            for name, fields in value.items():
                if name not in by_name:
                    raise SettingsError(f'unknown project {name!r}; projects cannot be added here')
                if not isinstance(fields, dict):
                    raise SettingsError(f'{name} fields must be an object')
                by_name[name].update(_deep_merge(by_name[name], fields))
        else:
            merged[key] = _deep_merge(merged.get(key), value) if key in merged else value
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


def put_settings(install_root: Path, revision: str, document) -> dict:
    return write_settings(install_root, revision, lambda current: document)


def patch_settings(install_root: Path, revision: str, changes) -> dict:
    if not isinstance(changes, dict):
        raise SettingsError('changes must be an object')
    return write_settings(install_root, revision, lambda current: _merge(current, changes))


# ---------------------------------------------------------------- roles and recovery (slice B)

def roles_list(install_root: Path) -> dict:
    """Every native role with its stored model/variant, or None for the runtime default. Read-only."""
    import native_agents
    import storage
    rows = storage.read_role_models(install_root / 'state' / storage.DB_NAME)
    out = {}
    for role in native_agents.ROLES:
        row = rows.get(role)
        out[role] = None if row is None else {'model': row['model'], 'variant': row['variant']}
    return {'roles': out, 'restart_hint': 'systemctl --user restart autocontroller-runtime.service'}


def roles_set(install_root: Path, role: str, model: str, variant=None) -> dict:
    """PUT roles/{role}. Same gate as `autocontroller roles set`. Refusals map to 409 in the adapter (LifecycleError)."""
    import lifecycle
    try:
        lifecycle.write_role(install_root, role, model, variant)
    except lifecycle.LifecycleError as exc:
        raise _refusal(exc) from exc
    return roles_list(install_root)


def roles_clear(install_root: Path, role: str) -> dict:
    """DELETE roles/{role}. Same gate as `autocontroller roles clear`."""
    import lifecycle
    try:
        lifecycle.write_role(install_root, role, None, None)
    except lifecycle.LifecycleError as exc:
        raise _refusal(exc) from exc
    return roles_list(install_root)


APPLY_UNIT = 'autocontroller-apply'
APPLY_LAUNCH_TIMEOUT = 30
# The system interpreter, not the web venv's: the apply runs stdlib-only, like the controller (the web unit's ExecStart).
SYSTEM_PYTHON = '/usr/bin/python3'


def apply_launch(install_root: Path) -> dict:
    """POST apply: start `onboarding.py apply --yes` in a transient user unit so it survives a web restart.

    A unit name that is already loaded means an apply is running (SettingsBusy => 409). A missing systemd-run is
    unavailable (RuntimeUnavailable => 503). The launch itself is bounded by APPLY_LAUNCH_TIMEOUT; the apply's own
    progress is read from state/apply.json by status.
    """
    unit = f'{APPLY_UNIT}.service'
    existing = unit_state(unit)
    if existing is not None and existing.get('ActiveState') in ('activating', 'active', 'deactivating', 'reloading'):
        raise ApplyBusy(f'an apply is already running ({unit} is {existing["ActiveState"]})')
    argv = ['systemd-run', '--user', f'--unit={APPLY_UNIT}', '--collect', '--quiet', '--',
            SYSTEM_PYTHON, str(install_root / 'onboarding.py'), 'apply', '--yes']
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=APPLY_LAUNCH_TIMEOUT, check=False)
    except FileNotFoundError as exc:
        raise RuntimeUnavailable('systemd-run is not available; run `autocontroller apply` from a terminal') from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeUnavailable(f'systemd-run did not complete: {exc.__class__.__name__}') from exc
    if proc.returncode != 0:
        # A name collision that appeared between the check and the launch is a busy apply, not a server fault.
        again = unit_state(unit)
        if again is not None and again.get('ActiveState') in ('activating', 'active', 'deactivating', 'reloading'):
            raise ApplyBusy('an apply is already running')
        raise RuntimeUnavailable(f'systemd-run refused the apply launch (exit {proc.returncode})')
    return {'unit': unit, 'started': True}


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
            'result': lifecycle.read_recovery_result(state, canonical)}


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
