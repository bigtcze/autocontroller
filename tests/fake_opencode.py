#!/usr/bin/env python3
"""Deterministic stand-in for the OpenCode V2 CLI used by onboarding preflight tests.

Answers only the read-only API contract onboarding uses. Every invocation is
appended to $FAKE_OPENCODE_LOG so tests can prove no AI session was started.
`run` (a paid model session) is always refused.
"""
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # the checkout's native_agents definitions
import native_agents  # noqa: E402

ROLES = native_agents.ROLES
# The pinned runtime version (runtime.lock.json), so the read-only preflight accepts this stand-in.
VERSION = '2.5.1'


def main(argv):
    log = os.environ.get('FAKE_OPENCODE_LOG')
    if log:
        with open(log, 'a', encoding='utf-8') as stream:
            stream.write(json.dumps(argv) + '\n')
    if argv[:3] == ['api', 'GET', '/api/info']:
        print(json.dumps({'data': {'version': VERSION}}))
        return 0
    if len(argv) == 3 and argv[:2] == ['api', 'GET']:
        # The location query (`?location[directory]=...`) selects the project; the stand-in serves the same
        # role for every location: the verifier's warm-up list read, then one definition per native role.
        path = argv[2].split('?', 1)[0]
        if path == '/api/agent':
            print(json.dumps({'data': []}))
            return 0
        if path.startswith('/api/agent/') and path.rsplit('/', 1)[1] in ROLES:
            role = path.rsplit('/', 1)[1]
            want = native_agents.derived_agents({})[role]  # the same definitions the controller verifies against
            print(json.dumps({'data': {'mode': want['mode'], 'system': want['prompt'], 'model': {}}}))
            return 0
    if argv[:1] == ['run']:
        sys.stderr.write('fake opencode: model sessions are refused in onboarding tests\n')
        return 3
    sys.stderr.write(f'fake opencode: unsupported invocation: {" ".join(argv)}\n')
    return 4


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
