#!/usr/bin/env python3
"""Guest-side memory seed through the INSTALLED v1.1.1 modules. Runs as tester while the v1.1.1 controller is ready.

Uses installed memory.py and storage.py (never the checkout): memory.grant() obtains a session grant for the
example project (kind `issue`, not `selection`), the `record` CLI runs as a subprocess with the JSON payload on
stdin, and the grant is cleared with storage.Store.set_memory_grant(name, None).

Secrecy: the token is passed to the record subprocess in its argv only, inside this guest, and is never printed.
The output is the observation id, the status and the topic key (a hash of the lesson text, not a credential).
Refusals fail the step; there is no retry because an idle controller does not clear grants (memory-grant clearing
is only after an agent run or a settled release).

argv: <install root> <project name> <OWNER/REPO> <issue number>
"""
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path


def fail(message: str) -> None:
    print(f'seed_memory: {message}', file=sys.stderr)
    sys.exit(1)


def topic_key(trigger: str, lesson: str) -> str:
    # Same derivation as memory.operation('record') in v1.1.1 (memory.py l.355-357).
    return hashlib.sha256(re.sub(r'\W+', ' ', (trigger + ' ' + lesson).casefold()).strip().encode()).hexdigest()


def main() -> None:
    install, project, repo, number = sys.argv[1:5]
    install = Path(install)
    if not re.fullmatch(r'[a-z0-9-]+', project) or not re.fullmatch(r'[A-Za-z0-9._-]+/[A-Za-z0-9._-]+', repo):
        fail('project name or repository is malformed')
    if not number.isdigit() or int(number) < 1:
        fail('issue number must be a positive integer')
    sys.path.insert(0, str(install))
    import memory  # installed v1.1.1 module
    import storage  # installed v1.1.1 module

    state = install / 'state'
    pdir = state / 'projects' / project
    grant_path = pdir / 'memory-grant.json'
    token = None
    try:
        token = memory.grant(state, pdir, repo, 'issue', int(number), False)
        payload = {
            'title': 'Seed record for the upgrade scenario',
            'trigger': 'vmtest upgrade seed of a learning record',
            'lesson': 'a record written before the update must still be readable after it',
            'proof': 'the record command returned an id and the inspect query found it',
            'evidence': f'https://github.com/{repo}/issues/{int(number)}',
        }
        # The fields must pass the product's own validators before the subprocess is started.
        for field, limit in (('title', 120), ('trigger', 150), ('lesson', 300), ('proof', 250)):
            memory.clean(payload[field], limit)
        memory.evidence(payload['evidence'], repo)
        key = topic_key(payload['trigger'], payload['lesson'])
        proc = subprocess.run(
            [sys.executable, str(install / 'memory.py'), '--grant', str(grant_path), '--token', token, 'record'],
            input=json.dumps(payload).encode(), capture_output=True, timeout=120, check=False)
        if proc.returncode != 0:
            # The CLI's own refusal text names the rule and never echoes the token.
            fail(f'record refused (rc {proc.returncode}): {proc.stderr.decode("utf-8", "replace").strip()[-300:]}')
        answer = json.loads(proc.stdout.decode('utf-8'))
        if answer.get('status') != 'candidate' or not isinstance(answer.get('id'), int):
            fail('record did not acknowledge a candidate observation')
    finally:
        # Clear the grant this process created, whatever happened, so no live token remains in controller.db.
        store = storage.Store(state / storage.DB_NAME)
        try:
            with store.write() as tx:
                tx.set_memory_grant(project, None)
        finally:
            store.close()
    print(json.dumps({'id': answer['id'], 'status': answer['status'], 'topic_key': key}, sort_keys=True))


if __name__ == '__main__':
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:  # type and message only; never a token
        fail(f'{type(exc).__name__}: {exc}')
