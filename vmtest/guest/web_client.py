#!/usr/bin/env python3
"""Stdlib-only web API client for the disposable VM. Runs inside the guest as tester, never on the host.

Secrets stay in this process. The admin password is read from stdin (one line) and never from argv. The setup
token is read from its 0600 file in the controller state directory. The session cookie and CSRF token are kept in
memory only. Output is JSON with HTTP status codes and non-secret fields; errors name an API error code, never a
submitted value.

  setup    --token-file PATH                    stdin: new admin password. POST /setup, then GET /session
  get      --path /api/v1/updates/available     GET with a session (allowlisted paths only)
  update   --tag vX.Y.Z                         POST /updates/update
  rollback                                      POST /updates/rollback with restore_state false
  poll     --deadline S --action A --since T    GET /updates/status until this launch's record is terminal and the
                                                transient unit is not loaded; signs in again after a restart
"""
from __future__ import annotations

import argparse
import http.client
import json
import sys
import time

HOST = '127.0.0.1'
PORT = 8790              # autocontroller-web.service default (management.web_defaults)
API = '/api/v1'
COOKIE = 'autocontroller_session'  # management.SESSION_COOKIE
TERMINAL = ('completed', 'failed', 'interrupted')
UNIT_LOADED = ('activating', 'active', 'deactivating', 'reloading')  # lifecycle.LOADED_UNIT_STATES
GET_ALLOWLIST = ('/api/v1/updates/available', '/api/v1/updates/status', '/api/v1/session')
MIN_PASSWORD = 12        # management.PASSWORD_MIN
POLL_INTERVAL = 5
# Connection refused, reset or closed: the web unit is restarting (an update or rollback restarts it).
RESTART_ERRORS = (ConnectionError, OSError, http.client.HTTPException)


class ClientError(Exception):
    """A refusal or unexpected answer. The message names a status or an API error code, never a secret."""


def _code(body) -> str:
    value = body.get('error') if isinstance(body, dict) else None
    return value if isinstance(value, str) and len(value) <= 64 else ''


def read_password() -> str:
    text = sys.stdin.read()
    if text.endswith('\n'):
        text = text[:-1]
    if len(text) < MIN_PASSWORD:
        raise ClientError('password on stdin is shorter than the minimum')
    return text


class Session:
    def __init__(self):
        self.cookie: str | None = None
        self.csrf: str | None = None

    def request(self, method: str, path: str, body: dict | None = None) -> tuple[int, object]:
        conn = http.client.HTTPConnection(HOST, PORT, timeout=30)
        try:
            headers = {'Accept': 'application/json'}
            if self.cookie:
                headers['Cookie'] = f'{COOKIE}={self.cookie}'
            if method != 'GET' and self.csrf:
                headers['X-CSRF-Token'] = self.csrf
            data = None
            if body is not None:
                data = json.dumps(body).encode('utf-8')
                headers['Content-Type'] = 'application/json'
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            set_cookie = resp.getheader('Set-Cookie') or ''
            if set_cookie.startswith(f'{COOKIE}='):
                self.cookie = set_cookie.split(';', 1)[0].split('=', 1)[1]
            try:
                parsed = json.loads(raw.decode('utf-8')) if raw else None
            except ValueError as exc:
                raise ClientError(f'HTTP {resp.status} with a non-JSON body') from exc
            return resp.status, parsed
        finally:
            conn.close()

    def sign_in(self, password: str) -> None:
        status, body = self.request('POST', f'{API}/login', {'password': password})
        if status != 200 or not isinstance(body, dict) or not isinstance(body.get('csrf_token'), str):
            raise ClientError(f'sign-in refused: HTTP {status} {_code(body)}'.strip())
        self.csrf = body['csrf_token']


def emit(data: dict) -> None:
    sys.stdout.write(json.dumps(data, sort_keys=True) + '\n')


def cmd_setup(token_file: str) -> dict:
    password = read_password()
    with open(token_file, encoding='utf-8') as stream:
        token = stream.read().strip()
    session = Session()
    status, body = session.request('POST', f'{API}/setup', {'token': token, 'password': password})
    if status != 200:
        raise ClientError(f'setup refused: HTTP {status} {_code(body)}'.strip())
    session.csrf = body['csrf_token']
    status, body = session.request('GET', f'{API}/session')
    return {'setup': 200, 'session_status': status, 'authenticated': bool(isinstance(body, dict)
                                                                        and body.get('authenticated') is True)}


def cmd_get(path: str) -> dict:
    if path not in GET_ALLOWLIST:
        raise ClientError(f'path not allowed: {path}')
    session = Session()
    session.sign_in(read_password())
    status, body = session.request('GET', path)
    return {'http': status, 'body': body if status == 200 else _code(body)}


def cmd_post(path: str, body: dict) -> dict:
    session = Session()
    session.sign_in(read_password())
    status, answer = session.request('POST', path, body)
    return {'http': status, 'body': answer if status == 202 else _code(answer)}


def cmd_poll(deadline_seconds: float, action: str, since: float) -> dict:
    """Terminal only for THIS launch: a record whose action is `action` and whose start time is not before `since`
    (the guest clock read before the POST). A record from an earlier run, or another action, is not terminal, and
    neither is a transient unit that is still loaded."""
    password = read_password()
    session = Session()
    deadline = time.monotonic() + deadline_seconds
    observations: list[str] = []
    while True:
        try:
            if session.cookie is None:
                try:
                    session.sign_in(password)
                except ClientError as exc:
                    # A refusal while the web unit is still starting is retried inside the bound.
                    observations.append(f'sign-in-pending: {str(exc)[:80]}')
                    raise ConnectionError('sign-in not yet possible') from exc
            status, body = session.request('GET', f'{API}/updates/status')
            if status == 401:
                session.cookie = None
                observations.append('signed-out')
            elif status == 200 and isinstance(body, dict):
                record = body.get('record') or {}
                state = (body.get('update_unit') or {}).get('state')
                observations.append(f'unit={state} record={record.get("status")} action={record.get("action")}')
                started = record.get('started')
                this_launch = (record.get('action') == action and isinstance(started, (int, float))
                               and not isinstance(started, bool) and started >= since)
                if (this_launch and record.get('status') in TERMINAL and state not in UNIT_LOADED
                        and not body.get('lock_held') and not body.get('transition_pending')):
                    return {'terminal': True, 'installed': body.get('installed'),
                            'record': record.get('status'), 'observations': observations[-200:]}
            else:
                raise ClientError(f'status read refused: HTTP {status} {_code(body)}'.strip())
        except RESTART_ERRORS:
            session.cookie = None
            observations.append('web-unreachable')
        if time.monotonic() >= deadline:
            return {'terminal': False, 'observations': observations[-200:]}
        time.sleep(POLL_INTERVAL)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='web_client.py')
    sub = parser.add_subparsers(dest='cmd', required=True)
    setup_p = sub.add_parser('setup')
    setup_p.add_argument('--token-file', required=True)
    get_p = sub.add_parser('get')
    get_p.add_argument('--path', required=True)
    update_p = sub.add_parser('update')
    update_p.add_argument('--tag', required=True)
    sub.add_parser('rollback')
    poll_p = sub.add_parser('poll')
    poll_p.add_argument('--deadline', type=float, required=True)
    poll_p.add_argument('--action', choices=('update', 'rollback'), required=True)
    poll_p.add_argument('--since', type=float, required=True)
    args = parser.parse_args(argv)
    try:
        if args.cmd == 'setup':
            result = cmd_setup(args.token_file)
        elif args.cmd == 'get':
            result = cmd_get(args.path)
        elif args.cmd == 'update':
            result = cmd_post(f'{API}/updates/update', {'tag': args.tag})
        elif args.cmd == 'rollback':
            result = cmd_post(f'{API}/updates/rollback', {'restore_state': False})
        else:
            result = cmd_poll(args.deadline, args.action, args.since)
    except (ClientError, OSError, http.client.HTTPException) as exc:
        # Only the exception class and a fixed message: no body, header or value is echoed.
        sys.stderr.write(f'web_client {args.cmd} failed: {type(exc).__name__}: {str(exc)[:200]}\n')
        return 1
    emit(result)
    return 0


if __name__ == '__main__':
    sys.exit(main())
