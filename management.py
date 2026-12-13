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
import subprocess
import sys
import tempfile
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
GLOBAL_THROTTLE_KEY = '*'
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
        _run([str(python_of(stage)), '-m', 'pip', 'install', '--no-deps', '--require-hashes',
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


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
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

    def retry_after(self, key: str) -> int:
        """Seconds until the key may try again, 0 when allowed."""
        remaining = self._locked_until.get(key, 0.0) - self._clock()
        return math.ceil(remaining) if remaining > 0 else 0

    def failure(self, key: str):
        now = self._clock()
        times = [t for t in self._failures.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
        times.append(now)
        self._failures[key] = times
        if len(times) >= LOGIN_FAILURES:
            delay = min(LOGIN_LOCK_CAP_SECONDS, LOGIN_LOCK_BASE_SECONDS * 2 ** (len(times) - LOGIN_FAILURES))
            self._locked_until[key] = now + delay

    def success(self, key: str):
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

    def create(self) -> tuple:
        """(token, csrf_token). The token goes only into the HttpOnly cookie."""
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        now = self._clock()
        self._sessions[_digest(token)] = {'created': now, 'last_seen': now, 'csrf': csrf}
        return token, csrf

    def get(self, token):
        if not token:
            return None
        key = _digest(token)
        session = self._sessions.get(key)
        if session is None:
            return None
        now = self._clock()
        if now - session['last_seen'] > SESSION_IDLE_SECONDS or now - session['created'] > SESSION_ABSOLUTE_SECONDS:
            del self._sessions[key]
            return None
        session['last_seen'] = now
        return session

    def delete(self, token: str):
        self._sessions.pop(_digest(token), None)

    def revoke_others(self, keep_token: str):
        keep = _digest(keep_token)
        for key in [key for key in self._sessions if key != keep]:
            del self._sessions[key]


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
