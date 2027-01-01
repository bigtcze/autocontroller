"""A tiny stdio MCP server for the real-runtime MCP test (issue #123). Offline: it answers only the test's tool.

Speaks newline-delimited JSON-RPC 2.0 (the MCP stdio transport): initialize, tools/list and tools/call for one tool,
`echo_fixture`, which returns its text argument. Any other method is an error. It reads stdin until EOF and never
opens a network connection.
"""
import json
import sys
import time

TOOL = {'name': 'echo_fixture', 'description': 'Returns its text argument (test fixture).',
        'inputSchema': {'type': 'object', 'properties': {'text': {'type': 'string'}}, 'required': ['text']}}
# One resource (issue #359): the resource tools read it by server and URI. Its text is the fixed marker below.
RESOURCE = {'uri': 'fixture://doc', 'name': 'fixture-doc', 'mimeType': 'text/plain'}
RESOURCE_TEXT = 'RESOURCE-FIXTURE-359'


def reply(request):
    method = request.get('method')
    if method == 'initialize':
        result = {'protocolVersion': '2025-06-18', 'capabilities': {'tools': {}, 'resources': {}},
                  'serverInfo': {'name': 'mcp-stdio-fixture', 'version': '1'}}
    elif method == 'tools/list':
        result = {'tools': [TOOL]}
    elif method == 'resources/list':
        result = {'resources': [RESOURCE]}
    elif method == 'resources/templates/list':
        result = {'resourceTemplates': []}
    elif method == 'resources/read' and request.get('params', {}).get('uri') == RESOURCE['uri']:
        result = {'contents': [{'uri': RESOURCE['uri'], 'mimeType': 'text/plain', 'text': RESOURCE_TEXT}]}
    elif method == 'tools/call' and request.get('params', {}).get('name') == TOOL['name']:
        text = str(request['params'].get('arguments', {}).get('text', ''))
        result = {'content': [{'type': 'text', 'text': text}], 'isError': False}
    else:
        return {'jsonrpc': '2.0', 'id': request.get('id'), 'error': {'code': -32601, 'message': 'not in fixture'}}
    return {'jsonrpc': '2.0', 'id': request.get('id'), 'result': result}


def main():
    # An optional argument `--initialize-delay SECONDS` makes the handshake slow, deterministically (connect timing).
    delay = float(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[1] == '--initialize-delay' else 0.0
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except ValueError:
            continue
        if 'id' not in request:  # notifications (e.g. notifications/initialized) get no reply
            continue
        if request.get('method') == 'initialize' and delay:
            time.sleep(delay)
        sys.stdout.write(json.dumps(reply(request)) + '\n')
        sys.stdout.flush()


if __name__ == '__main__':
    main()
