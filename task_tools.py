#!/usr/bin/env python3
"""Read-only `status` and interrupt-only `cancel` for native OpenCode child sessions (issue #118).

A stdio MCP server that the managed OpenCode loads as the `task` server (`mcp.task`, `codemode` false), so
the model sees `task_status` and `task_cancel`. Native delegation is the `subagent` tool; children deliver
their own results as `<background-result>` messages. These tools only inspect or interrupt a child.

Each request is one bounded read or one interrupt against the managed server's session API: no polling,
no job registry and no state of its own. The caller is the MCP request's `_meta["ai.opencode/sessionID"]`.
A session is served only when its `parentID` is the caller and it lives in the caller's directory. Sessions
are never deleted, reverted or rolled back here. Stdlib only.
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
SERVER_NAME = 'autocontroller-task'
CALLER_META = 'ai.opencode/sessionID'
SESSION_ID_RE = re.compile(r'ses[A-Za-z0-9_]{1,128}')
HTTP_TIMEOUT = 5
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MESSAGE_PAGE = 20
MAX_TEXT = 4000
NOT_CHILD = 'not a child of this session in this project'
TERMINAL_STATES = {'succeeded': 'completed', 'failed': 'failed', 'interrupted': 'interrupted'}


class Refused(Exception):
    """Outside this tool's boundary: a refusal that reveals no session content."""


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


def _child(caller_id, target_id):
    """The target session, only when it is a direct child of the caller in the caller's directory."""
    caller = _session(caller_id)
    if caller is None:
        raise Refused('the calling session was not found')
    target = _session(target_id)
    # Not-found and foreign sessions get the same answer, so a caller cannot probe other sessions.
    if target is None or target.get('parentID') != caller_id or _directory(target) is None \
            or _directory(target) != _directory(caller):
        raise Refused(NOT_CHILD)
    return target


def _is_running(session_id):
    status, doc = _api('GET', '/api/session/active')
    active = _data(status, doc, 'active sessions')
    if not isinstance(active, dict):
        raise RuntimeFault('managed OpenCode API returned an invalid active-session set')
    return session_id in active


def _state(target, running):
    """(state, outcome). An idle session without an outcome is completed; anything unknown fails closed."""
    if running:
        return 'running', None
    outcome = target.get('outcome')
    if isinstance(outcome, str) and outcome in TERMINAL_STATES:
        return TERMINAL_STATES[outcome], outcome
    times = target.get('time')
    idle = times.get('idle') if isinstance(times, dict) else None
    if outcome is None and isinstance(idle, (int, float)) and not isinstance(idle, bool) and idle > 0:
        return 'completed', None
    raise RuntimeFault('child session state is unresolved: not active, no outcome')


def _last_result(session_id):
    """Newest assistant text and newest error among the latest messages (the API returns newest first)."""
    status, doc = _api('GET', f'/api/session/{urllib.parse.quote(session_id, safe="")}'
                              f'/message?order=desc&limit={MESSAGE_PAGE}')
    messages = _data(status, doc, 'messages')
    if not isinstance(messages, list):
        raise RuntimeFault('managed OpenCode API returned an invalid message page')
    text = error = None
    for message in messages:
        if not isinstance(message, dict):
            continue
        if text is None and message.get('type') == 'assistant' and isinstance(message.get('content'), list):
            texts = [part['text'] for part in message['content']
                     if isinstance(part, dict) and part.get('type') == 'text' and isinstance(part.get('text'), str)]
            if texts:
                text = '\n'.join(texts).strip()
        if error is None and isinstance(message.get('error'), dict):
            error = message['error']
        if text is not None and error is not None:
            break
    return text, error


def _error_summary(error):
    """Type, message and status only: a provider error body may echo request content, so it is not reported."""
    summary = {}
    for key in ('type', 'message', 'status'):
        value = error.get(key)
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            summary[key] = str(value)[:MAX_TEXT]
    return summary


def _caller_and_target(meta, arguments):
    caller_id = meta.get(CALLER_META) if isinstance(meta, dict) else None
    if not isinstance(caller_id, str) or not SESSION_ID_RE.fullmatch(caller_id):
        raise Refused('the request carries no calling session identity')
    target_id = arguments.get('sessionID') if isinstance(arguments, dict) else None
    if not isinstance(target_id, str) or not SESSION_ID_RE.fullmatch(target_id):
        raise Refused('sessionID must be a session ID string')
    return caller_id, target_id


def tool_status(caller_id, target_id):
    # The active set is read before the target: a session not active here has already finished, so the later
    # target read is final. The reverse order could see a stale busy snapshot and report a false runtime error.
    running = _is_running(target_id)
    target = _child(caller_id, target_id)
    state, outcome = _state(target, running)
    text, error = _last_result(target_id)
    result = {'sessionID': target_id, 'state': state, 'outcome': outcome}
    if text is not None:
        result['lastText'] = text[:MAX_TEXT]
        result['truncated'] = len(text) > MAX_TEXT
    if error is not None and state in ('failed', 'interrupted'):
        result['error'] = _error_summary(error)
    return result


def tool_cancel(caller_id, target_id):
    running = _is_running(target_id)
    target = _child(caller_id, target_id)
    state, _outcome = _state(target, running)
    if state != 'running':
        return {'sessionID': target_id, 'state': state, 'interrupted': False,
                'note': 'session is not running; nothing was interrupted'}
    status, doc = _api('POST', f'/api/session/{urllib.parse.quote(target_id, safe="")}/interrupt')
    if status != 200 or not isinstance(doc, dict) or not isinstance(doc.get('interrupted'), bool):
        raise RuntimeFault(f'unexpected managed OpenCode API answer for interrupt (HTTP {status})')
    note = ('interrupt sent; the session ends as interrupted and is kept, nothing is deleted or rolled back'
            if doc['interrupted'] else 'session stopped before the interrupt arrived; nothing was interrupted')
    return {'sessionID': target_id, 'state': state, 'interrupted': doc['interrupted'], 'note': note}


TOOLS = [
    {'name': 'status',
     'description': 'Status and last assistant text of a child session you started with `subagent`. '
                    'Read-only; same parent and same project only.',
     'inputSchema': {'type': 'object', 'properties': {'sessionID': {'type': 'string'}},
                     'required': ['sessionID'], 'additionalProperties': False}},
    {'name': 'cancel',
     'description': 'Interrupt a running child session you started with `subagent`. Keeps the session and '
                    'its changes; nothing is deleted or rolled back. Same boundary as status.',
     'inputSchema': {'type': 'object', 'properties': {'sessionID': {'type': 'string'}},
                     'required': ['sessionID'], 'additionalProperties': False}},
]


def _text(text, *, error):
    return {'content': [{'type': 'text', 'text': text}], 'isError': error}


def _call(params):
    try:
        arguments = params.get('arguments')
        caller_id, target_id = _caller_and_target(params.get('_meta'), arguments)
        if params['name'] == 'status':
            payload = tool_status(caller_id, target_id)
        else:
            payload = tool_cancel(caller_id, target_id)
    except Refused as exc:
        return _text(f'refused: {exc}', error=True)
    except RuntimeFault as exc:
        return _text(f'runtime error: {exc}', error=True)
    except Exception as exc:  # fail closed: a bug is a tool error, never a session state
        return _text(f'runtime error: internal {type(exc).__name__}', error=True)
    return _text(json.dumps(payload, sort_keys=True), error=False)


def _rpc_error(mid, code, message):
    return {'jsonrpc': '2.0', 'id': mid, 'error': {'code': code, 'message': message}}


def handle(message, *, tools=TOOLS, call=_call, server_name=SERVER_NAME):
    """The JSON-RPC response to one message, or None for a notification (no id, no reply).

    tools and call (and the server name) let another stdio tool server reuse this protocol layer.
    """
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


def serve(lines, out, respond=handle):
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


def main() -> int:
    serve(sys.stdin, sys.stdout)
    return 0


if __name__ == '__main__':
    sys.exit(main())
