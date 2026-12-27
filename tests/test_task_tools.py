"""Offline tests for task_tools: the MCP handshake and tool list, the parent/child and project boundary,
status and cancel semantics, and runtime errors kept apart from session states.

A fake managed OpenCode session API runs in-process on 127.0.0.1 behind a real server.json and secret in a
temporary runtime state dir. No real OpenCode, network or personal state is used.
"""
import base64
import http.server
import io
import json
import os
import shutil
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import managed_runtime as mr
import task_tools

CALLER = 'ses_callerAAAA'
CHILD = 'ses_childBBBB'
FOREIGN_PARENT_CHILD = 'ses_otherCCCC'
OTHER_PROJECT_CHILD = 'ses_projectDDDD'
PROJECT = '/home/example/project'
SECRET = 'fake-secret-for-tests'


def session(sid, parent=None, directory=PROJECT, **extra):
    doc = {'id': sid, 'projectID': 'prj_example', 'title': sid, 'location': {'directory': directory},
           'time': {'created': 1, 'busy': 2}}
    if parent is not None:
        doc['parentID'] = parent
    doc.update(extra)
    return doc


class FakeApi:
    """Session API double: GET session/messages/active, POST interrupt. Every request is recorded."""

    def __init__(self):
        self.sessions = {}
        self.active = set()
        self.messages = {}
        self.requests = []
        self.fail_active = False
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, status, doc):
                data = json.dumps(doc).encode()
                self.send_response(status)
                self.send_header('content-type', 'application/json')
                self.send_header('content-length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _auth_ok(self):
                token = base64.b64encode(f'opencode:{SECRET}'.encode()).decode()
                return self.headers.get('Authorization') == f'Basic {token}'

            def do_GET(self):
                fake.requests.append(('GET', self.path))
                if not self._auth_ok():
                    return self._reply(401, {'error': 'unauthorized'})
                path = self.path.split('?')[0]
                if path == '/api/session/active':
                    if fake.fail_active:
                        return self._reply(500, {'error': 'boom'})
                    return self._reply(200, {'data': {sid: {'type': 'running'} for sid in fake.active}})
                parts = path.split('/')
                if len(parts) == 5 and parts[3] and parts[4] == 'message':
                    return self._reply(200, {'data': fake.messages.get(parts[3], []), 'cursor': {}})
                if len(parts) == 4 and parts[3] in fake.sessions:
                    return self._reply(200, {'data': fake.sessions[parts[3]]})
                if len(parts) == 4:
                    return self._reply(404, {'_tag': 'SessionNotFoundError', 'sessionID': parts[3]})
                self._reply(404, {'error': 'not found'})

            def do_POST(self):
                fake.requests.append(('POST', self.path))
                if not self._auth_ok():
                    return self._reply(401, {'error': 'unauthorized'})
                parts = self.path.split('/')
                if len(parts) == 5 and parts[4] == 'interrupt' and parts[3] in fake.sessions:
                    sid = parts[3]
                    interrupted = sid in fake.active
                    if interrupted:
                        fake.active.discard(sid)
                        fake.sessions[sid]['outcome'] = 'interrupted'
                        fake.sessions[sid]['time']['idle'] = 3
                    return self._reply(200, {'interrupted': interrupted})
                self._reply(405, {'error': 'method not allowed here'})

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self):
        return f'http://127.0.0.1:{self.server.server_address[1]}'

    def start(self):
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class TaskToolsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='task-tools-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = self.tmp / 'state'
        self.state.mkdir(mode=0o700)
        self.env = mock.patch.dict(os.environ, {mr.ENV_STATE: str(self.state)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.api = FakeApi()
        self.api.start()
        self.addCleanup(self.api.stop)
        self.api.sessions = {
            CALLER: session(CALLER),
            CHILD: session(CHILD, parent=CALLER),
            FOREIGN_PARENT_CHILD: session(FOREIGN_PARENT_CHILD, parent='ses_someoneEEEE'),
            OTHER_PROJECT_CHILD: session(OTHER_PROJECT_CHILD, parent=CALLER, directory='/home/example/other'),
        }
        self.point_at(self.api.url)

    def point_at(self, url):
        """Write server.json and the secret for a live managed server (pid = this test process)."""
        (self.state / 'secret').write_text(SECRET + '\n', encoding='utf-8')
        (self.state / 'server.json').write_text(json.dumps({
            'url': url, 'pid': os.getpid(), 'started': mr._start_ticks(os.getpid()), 'version': '2.5.1',
        }), encoding='utf-8')

    def call(self, name, sessionID, caller=CALLER):
        meta = {} if caller is None else {task_tools.CALLER_META: caller, 'progressToken': 2}
        response = task_tools.handle({'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call',
                                      'params': {'name': name, 'arguments': {'sessionID': sessionID},
                                                 '_meta': meta}})
        result = response['result']
        text = result['content'][0]['text']
        return result['isError'], (text if result['isError'] else json.loads(text))

    def test_handshake_and_tool_list_are_stdio_jsonrpc(self):
        lines = [
            json.dumps({'jsonrpc': '2.0', 'id': 'server-discover', 'method': 'server/discover', 'params': {}}),
            json.dumps({'jsonrpc': '2.0', 'id': 0, 'method': 'initialize',
                        'params': {'protocolVersion': '2025-11-25', 'capabilities': {}}}),
            json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}),
            json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}),
        ]
        out = io.StringIO()
        task_tools.serve(io.StringIO('\n'.join(lines) + '\n'), out)
        replies = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([r['id'] for r in replies], ['server-discover', 0, 1])
        self.assertIn('error', replies[0])
        self.assertEqual(replies[1]['result']['capabilities'], {'tools': {}})
        self.assertEqual(replies[1]['result']['protocolVersion'], '2025-11-25')
        self.assertEqual([t['name'] for t in replies[2]['result']['tools']], ['status', 'cancel'])

    def test_allowed_child_reports_running_then_completed(self):
        self.api.active.add(CHILD)
        self.api.messages[CHILD] = [
            {'type': 'assistant', 'content': [{'type': 'text', 'text': 'working on it'}]},
            {'type': 'user', 'text': 'go'},
        ]
        is_error, doc = self.call('status', CHILD)
        self.assertFalse(is_error)
        self.assertEqual((doc['state'], doc['outcome'], doc['lastText']), ('running', None, 'working on it'))

        self.api.active.discard(CHILD)
        self.api.sessions[CHILD]['outcome'] = 'succeeded'
        self.api.sessions[CHILD]['time']['idle'] = 4
        is_error, doc = self.call('status', CHILD)
        self.assertFalse(is_error)
        self.assertEqual((doc['state'], doc['outcome']), ('completed', 'succeeded'))

    def test_foreign_parent_and_other_project_are_refused_without_content(self):
        self.api.messages[FOREIGN_PARENT_CHILD] = [{'type': 'assistant', 'content': [
            {'type': 'text', 'text': 'SECRET-FOREIGN-CONTENT'}]}]
        self.api.messages[OTHER_PROJECT_CHILD] = [{'type': 'assistant', 'content': [
            {'type': 'text', 'text': 'SECRET-OTHER-PROJECT'}]}]
        for target in (FOREIGN_PARENT_CHILD, OTHER_PROJECT_CHILD, 'ses_doesnotexist0000'):
            for tool in ('status', 'cancel'):
                with self.subTest(tool=tool, target=target):
                    is_error, text = self.call(tool, target)
                    self.assertTrue(is_error)
                    self.assertTrue(text.startswith('refused:'))
                    self.assertNotIn('SECRET', text)
        # Refused targets get only the session lookup: no message read, no interrupt.
        for target in (FOREIGN_PARENT_CHILD, OTHER_PROJECT_CHILD):
            touched = {(method, path.split('?')[0]) for method, path in self.api.requests
                       if target in path}
            self.assertEqual(touched, {('GET', f'/api/session/{target}')})

    def test_missing_caller_identity_is_refused_before_any_request(self):
        is_error, text = self.call('status', CHILD, caller=None)
        self.assertTrue(is_error)
        self.assertIn('no calling session identity', text)
        self.assertEqual(self.api.requests, [])

    def test_cancel_interrupts_only_running_child_and_never_deletes(self):
        self.api.active.add(CHILD)
        is_error, doc = self.call('cancel', CHILD)
        self.assertFalse(is_error)
        self.assertEqual((doc['state'], doc['interrupted']), ('running', True))
        self.assertEqual(self.api.sessions[CHILD]['outcome'], 'interrupted')
        self.assertIn(('POST', f'/api/session/{CHILD}/interrupt'), self.api.requests)

        self.api.requests.clear()
        is_error, doc = self.call('cancel', CHILD)
        self.assertFalse(is_error)
        self.assertEqual((doc['state'], doc['interrupted']), ('interrupted', False))
        self.assertFalse(any(method == 'POST' for method, _p in self.api.requests))
        # Only read and interrupt requests were ever made: no delete, revert or rollback is reachable.
        self.assertTrue(all(method in ('GET', 'POST') for method, _p in self.api.requests))
        self.assertIn(CHILD, self.api.sessions)

    def test_runtime_errors_are_tool_errors_not_session_states(self):
        self.api.active.add(CHILD)
        self.api.fail_active = True
        is_error, text = self.call('status', CHILD)
        self.assertTrue(is_error)
        self.assertTrue(text.startswith('runtime error:'))
        self.api.fail_active = False

        self.point_at(self._closed_url())
        is_error, text = self.call('status', CHILD)
        self.assertTrue(is_error)
        self.assertIn('unreachable', text)

    def _closed_url(self):
        probe = socket.socket()
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
        probe.close()
        return f'http://127.0.0.1:{port}'


if __name__ == '__main__':
    unittest.main()
