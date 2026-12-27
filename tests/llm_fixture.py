"""Deterministic local OpenAI-compatible chat-completions fixture for the real-runtime E2E suite.

The real, unmodified pinned OpenCode is configured with an `@ai-sdk/openai-compatible` provider whose
baseURL points here. Only the MODEL is simulated: each tool-capable request consumes the next scripted
step; requests without tools (OpenCode's title generation) get a fixed title and consume nothing.

Step forms (JSON-compatible dicts):
  {'text': 'DONE'}                                  streamed assistant text, finish_reason=stop
  {'tool': 'shell', 'args': {...}}                  one streamed tool call, finish_reason=tool_calls
  {'error': 429, 'body': {...}}                     HTTP error with a JSON body (provider failure/quota)
  {'hold': True, 'text': '...'}                     stream a first chunk, then hold the response open
                                                    until release() or the client disconnects (interrupt)
  {'text': 'RECOVERED {NONCE}'}                     `{NONCE}` becomes the wrapper's recovery nonce from the request
Every received request is recorded (method, path, parsed body) for assertions. Bound to 127.0.0.1 only.
"""
from __future__ import annotations

import http.server
import json
import re
import threading

TITLE = 'Fixture title'
NONCE = re.compile(r'PROJECT_RECOVERY_COMPLETE_[0-9a-f]{24}')
QUOTA_BODY = {'error': {'message': 'You exceeded your current quota.', 'type': 'insufficient_quota',
                        'code': 'insufficient_quota'}}
# Providers without assistant-prefill support answer a request that ends with an assistant message with HTTP 400.
PREFILL_BODY = {'error': {'message': 'This model does not support assistant message prefill.',
                          'type': 'invalid_request_error'}}


class LLMFixture:
    def __init__(self, steps=()):
        self.steps = list(steps)
        self.lanes: dict[str, list] = {}
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        self.held = threading.Event()
        self._release = threading.Event()
        fixture = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def do_GET(self):
                fixture._record('GET', self.path, None)
                self._json(200, {'object': 'list', 'data': [{'id': 'fixture', 'object': 'model'}]})

            def do_POST(self):
                length = int(self.headers.get('content-length') or 0)
                try:
                    body = json.loads(self.rfile.read(length) or b'{}')
                except ValueError:
                    body = {}
                if (body.get('messages') or [{}])[-1].get('role') == 'assistant':
                    # A prefill is refused before any scripted step is consumed, as a real provider would refuse it.
                    fixture._record('POST', self.path, body, {'error': 400})
                    self._json(400, PREFILL_BODY)
                    return
                step = dict(fixture._next(body))
                nonce = NONCE.search(json.dumps(body))
                if nonce and 'text' in step:
                    step['text'] = step['text'].replace('{NONCE}', nonce.group(0))
                fixture._record('POST', self.path, body, step)
                if 'error' in step:
                    self._json(int(step['error']), step.get('body') or {'error': {'message': 'fixture failure'}})
                    return
                self.send_response(200)
                self.send_header('content-type', 'text/event-stream')
                self.send_header('cache-control', 'no-cache')
                self.send_header('connection', 'close')
                self.end_headers()
                self.close_connection = True
                try:
                    self._stream(step, len(fixture.requests))
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def _json(self, status, doc):
                data = json.dumps(doc).encode()
                self.send_response(status)
                self.send_header('content-type', 'application/json')
                self.send_header('content-length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _chunk(self, choice, usage=None):
                doc = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0, 'model': 'fixture',
                       'choices': [choice]}
                if usage:
                    doc['usage'] = usage
                self.wfile.write(b'data: ' + json.dumps(doc).encode() + b'\n\n')
                self.wfile.flush()

            def _stream(self, step, serial):
                if 'tool' in step:
                    call = {'index': 0, 'id': f'call_{serial}', 'type': 'function',
                            'function': {'name': step['tool'], 'arguments': json.dumps(step.get('args') or {})}}
                    self._chunk({'index': 0, 'delta': {'role': 'assistant', 'tool_calls': [call]}})
                    self._chunk({'index': 0, 'delta': {}, 'finish_reason': 'tool_calls'})
                else:
                    self._chunk({'index': 0, 'delta': {'role': 'assistant', 'content': step.get('text', '')}})
                    if step.get('hold'):
                        fixture.held.set()
                        while not fixture._release.wait(0.2):
                            # A zero-length comment probes the socket so a client disconnect ends the hold.
                            self.wfile.write(b': hold\n\n')
                            self.wfile.flush()
                    self._chunk({'index': 0, 'delta': {}, 'finish_reason': 'stop'},
                                {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2})
                self.wfile.write(b'data: [DONE]\n\n')
                self.wfile.flush()

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f'http://127.0.0.1:{self.server.server_address[1]}/v1'

    def _next(self, body) -> dict:
        if not body.get('tools'):
            return {'text': TITLE, 'title': True}
        messages = json.dumps(body.get('messages') or [])
        with self.lock:
            # Lanes are keyed by a marker from the agent's own system prompt, so parallel child sessions
            # consume their own steps in a fixed order instead of racing one shared queue.
            for marker, queue in self.lanes.items():
                if marker in messages and queue:
                    return queue.pop(0)
            return self.steps.pop(0) if self.steps else {'text': 'DONE'}

    def _record(self, method, path, body, step=None):
        with self.lock:
            self.requests.append({'method': method, 'path': path, 'body': body, 'step': step})

    def script(self, *steps):
        with self.lock:
            self.steps = list(steps)
            self.held.clear()
            self._release.clear()

    def script_lane(self, marker, *steps):
        """Steps for the agent requests whose messages contain `marker` (e.g. 'You are Fixer')."""
        with self.lock:
            self.lanes[marker] = list(steps)

    def release(self):
        self._release.set()

    def agent_requests(self, marker=None) -> list[dict]:
        """Tool-capable (agent) chat requests, excluding title generation; optionally only those containing marker."""
        with self.lock:
            found = [r for r in self.requests if r['method'] == 'POST' and (r['body'] or {}).get('tools')]
        if marker is None:
            return found
        return [r for r in found if marker in json.dumps(r['body'].get('messages') or [])]

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self._release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=10)


def provider_config(base_url: str) -> dict:
    """The managed-runtime opencode.json provider block that points the real runtime at the fixture.

    Two models: `fixture` (the managed default) and `fixture-alt`, which role rows select in the real-runtime
    E2E. Both declare reasoning variants, so an agent `variant` reaches the request as reasoning_effort.
    """
    def model(model_id):
        return {'modelID': model_id, 'name': model_id,
                'capabilities': {'tools': True, 'input': ['text'], 'output': ['text']},
                'limit': {'context': 100000, 'output': 1000},
                'variants': [{'id': 'high', 'settings': {'reasoningEffort': 'high'}},
                             {'id': 'low', 'settings': {'reasoningEffort': 'low'}}]}
    return {
        '$schema': 'https://opencode.ai/config.json',
        'model': 'fixture/fixture',
        'providers': {'fixture': {
            'name': 'Fixture', 'package': 'aisdk:@ai-sdk/openai-compatible',
            'settings': {'baseURL': base_url, 'apiKey': 'fixture-not-a-secret'},
            'models': {'fixture': model('fixture'), 'fixture-alt': model('fixture-alt')}}},
        'permissions': [{'action': '*', 'resource': '*', 'effect': 'allow'}],
    }
