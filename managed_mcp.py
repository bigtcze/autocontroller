"""Shared plumbing for the controller's stdio MCP servers that call the managed OpenCode session API (issue #346).

The structural search server (ast_grep_tools.py) is the only controller MCP server left. Child-session status and
cancel are OMO's native `task_status`/`task_cancel` (oh-my-opencode-slim), which enforce the same parent and
directory boundary, so the controller no longer ships its own task server.

This module holds what the search server needs: a bounded client for the managed server's session API, the session
lookups with their refusal rules, the newline-delimited JSON-RPC layer, and the Refused/RuntimeFault error types.
Stdlib only.
"""
import base64
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import managed_runtime as mr

PROTOCOL_VERSION = '2025-11-25'
CALLER_META = 'ai.opencode/sessionID'
SESSION_ID_RE = re.compile(r'ses[A-Za-z0-9_]{1,128}')
HTTP_TIMEOUT = 5
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class Refused(Exception):
    """Outside this server's boundary: a refusal that reveals no session content."""


class RuntimeFault(Exception):
    """The managed API could not answer (down, unauthorized, malformed). Never reported as a session state."""


def _state_base():
    """The managed state dir, resolved like managed_runtime.state_dir but without creating or writing anything."""
    override = os.environ.get(mr.ENV_STATE)
    if override is None:
        return mr.ROOT / 'state' / 'runtime'
    if not os.path.isabs(override):
        raise RuntimeFault(f'{mr.ENV_STATE} must be an absolute path')
    return Path(override)


def _api(method, path, body=None):
    """One bounded request to the live managed server; returns (HTTP status, parsed JSON document)."""
    try:
        base = _state_base()
        record = mr._server_record(base)
        secret = mr._read_secret(base)
    except mr.ManagedRuntimeError as exc:
        raise RuntimeFault(str(exc)) from exc
    token = base64.b64encode(f'opencode:{secret}'.encode('utf-8')).decode('ascii')
    headers = {'Authorization': f'Basic {token}', 'User-Agent': mr.USER_AGENT}
    data = None
    if body is not None:
        data = json.dumps(body).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    request = urllib.request.Request(record['url'] + path, data=data, method=method, headers=headers)
    # mr._OPENER ignores proxy variables: the managed server is loopback only.
    try:
        with mr._OPENER.open(request, timeout=HTTP_TIMEOUT) as response:
            status, raw = response.status, response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read(MAX_RESPONSE_BYTES + 1)
    except (OSError, http.client.HTTPException) as exc:
        raise RuntimeFault(f'managed OpenCode API is unreachable: {exc}') from exc
    if len(raw) > MAX_RESPONSE_BYTES:
        raise RuntimeFault('managed OpenCode API response is too large')
    try:
        doc = json.loads(raw.decode('utf-8'))
    except ValueError as exc:
        raise RuntimeFault(f'managed OpenCode API returned malformed JSON (HTTP {status})') from exc
    return status, doc


def _data(status, doc, what):
    """The unwrapped `data` of a 200 answer; anything else is a runtime fault."""
    if status != 200 or not isinstance(doc, dict) or 'data' not in doc:
        raise RuntimeFault(f'unexpected managed OpenCode API answer for {what} (HTTP {status})')
    return doc['data']


def _session(session_id):
    """The session record, or None for OpenCode's tagged not-found (the only not-found shape)."""
    status, doc = _api('GET', f'/api/session/{urllib.parse.quote(session_id, safe="")}')
    if status == 404 and isinstance(doc, dict) and doc.get('_tag') == 'SessionNotFoundError':
        return None
    session = _data(status, doc, 'session')
    if not isinstance(session, dict) or session.get('id') != session_id:
        raise RuntimeFault('managed OpenCode API returned a different session')
    return session


def _directory(session):
    location = session.get('location')
    directory = location.get('directory') if isinstance(location, dict) else None
    return directory if isinstance(directory, str) and directory else None


def _text(text, *, error):
    return {'content': [{'type': 'text', 'text': text}], 'isError': error}


def _rpc_error(mid, code, message):
    return {'jsonrpc': '2.0', 'id': mid, 'error': {'code': code, 'message': message}}


def handle(message, *, tools, call, server_name):
    """The JSON-RPC response to one message, or None for a notification (no id, no reply)."""
    # Notifications carry no id. A message without a method is a client's reply to a request this server never
    # sends, so it is not answered either.
    if 'id' not in message or 'method' not in message:
        return None
    mid = message['id']
    params = message.get('params') or {}
    if not isinstance(params, dict):
        return _rpc_error(mid, -32602, 'params must be an object')
    method = message.get('method')
    if method == 'initialize':
        requested = params.get('protocolVersion')
        result = {'protocolVersion': requested if isinstance(requested, str) else PROTOCOL_VERSION,
                  'capabilities': {'tools': {}},
                  'serverInfo': {'name': server_name, 'version': '1'}}
    elif method == 'ping':
        result = {}
    elif method == 'tools/list':
        result = {'tools': tools}
    elif method == 'tools/call':
        if params.get('name') not in {tool['name'] for tool in tools}:
            return _rpc_error(mid, -32602, 'unknown tool')
        result = call(params)
    else:
        return _rpc_error(mid, -32601, f'method not found: {method}')
    return {'jsonrpc': '2.0', 'id': mid, 'result': result}


def serve(lines, out, respond):
    """Newline-delimited JSON-RPC over stdio; stdout carries only protocol messages. respond answers one message."""
    for line in lines:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError:
            response = {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': 'parse error'}}
        else:
            response = respond(message) if isinstance(message, dict) else _rpc_error(None, -32600, 'invalid request')
        if response is not None:
            out.write(json.dumps(response) + '\n')
            out.flush()


def main_stdio(respond):
    serve(sys.stdin, sys.stdout, respond)
    return 0
