"""A fake managed OpenCode session API for offline tests of the controller's MCP servers (issue #346).

It runs in-process on 127.0.0.1 behind a real server.json and secret in a temporary runtime state dir: the session
GET, the message page, the active set and the interrupt POST. Every request is recorded. No real OpenCode, network or
personal state is used.
"""
import base64
import http.server
import json
import threading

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
        self.children = {}  # parent session id -> child rows served by GET /api/session?parentID=<id>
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
                if path == '/api/session' and 'parentID=' in self.path:
                    # The list read the runtime answers as a JSON array under `data` (not an object).
                    parent = self.path.split('parentID=')[1].split('&')[0]
                    return self._reply(200, {'data': fake.children.get(parent, [])})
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
