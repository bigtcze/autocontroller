#!/usr/bin/env python3
"""FAKE OpenCode V2 CLI for the offline E2E suite (used only by the real safe wrapper).

`World(real_wrapper=True)` sets AUTONOMY_OPENCODE to a shim that execs this file with
sys.executable. The real `opencode-project-safe.py` (started via tests/e2e_real_wrapper.py) then
talks to it exactly as it would talk to OpenCode V2:

- `api GET /api/info` -> {"data": {"version": <pinned lock version>}}
- `api GET /api/agent[/<role>]?location...` -> the five native roles as `native_agents.derived_agents({})`
  defines them (the wrapper verifies them before every guarded run)
- `api GET /api/session/active` -> {"data": {<id>: {...}}}: the sessions whose active lifetime is
  not over. Each call reports the current set and then advances every lifetime by one poll under
  the same lock (`active_polls`: N > 0 = active for N more polls, -1 = active until interrupted,
  0 = inactive). Every call is logged as an `active_poll` row with the ids it returned.
- `api GET /api/session` -> list of sessions
- `api GET /api/session/<id>` -> session, or exit 1 with "404" on stderr when unknown
- `api POST /api/session/<id>/interrupt` -> {"data": {"ok": true}} and logs an `interrupt` row; the
  session becomes inactive unless flagged `ignore_interrupts`, and an open execution (last event
  `session.execution.started`) gets a `session.execution.interrupted` terminal with reason "user". Unknown id -> exit 1 with "404".
- `api GET /api/experimental/job?sessionID=<id>&descendants=true` -> the store's `jobs[<id>]` list (one entry per job,
  each with its `sessionID`, as OpenCode serves it).
- `api POST /api/experimental/job/<id>/cancel` -> empty body, exit 0 (OpenCode's 204). The job is removed from the
  store, a cancellation notice (`background-result`, state `cancelled`) is queued in the owner's inbox, the owner is
  woken (active until interrupted) and a `job_cancel` row is logged. A job flagged `ignore_cancel` stays listed.
  Unknown id -> no-op.
- `api GET /api/session/<id>/inbox` -> the store's `inbox[<id>]` items (the queued notices).
- `api DELETE /api/session/<id>/inbox/<itemID>` -> empty body, exit 0 (OpenCode's 204). Removes the item and logs an
  `inbox_cancel` row; unknown or already-removed items are a no-op. Unknown session -> exit 1 with "404".
- any `api` call may fail (exit 1, stderr "API unavailable") while the store's `faults.api` says so:
  `{'path': P or null, 'path_contains': S, 'skip': K, 'fail': N}` (N = -1: until cleared); `path_contains`
  matches every path containing S (used for the message pages of any session).
- Optional step key `root_final` = {'outcome', 'finish'} (issue #49): applied after the step's actions and late
  descendants. The root gets outcome, busy/idle times and two messages, newest first: an `idle` marker, then the
  assistant final answer (finish, time.completed, text = the step output). Without it the root has no outcome,
  time or messages, so the controller reconciles it in the same root as before.
- `run --title T [--auto] [--agent A] [--model M] PROMPT` -> creates a root session titled T (the
  wrapper's unique `[guard:...]` title) and performs the project's next scripted step through the
  same `perform_step` engine as the scripted-wrapper mode. A step with `unstarted_quota` prints the
  quota text and exits 1 WITHOUT creating a session. Optional step keys: `root_active_polls`
  (root's active lifetime, polls) and `descendants` (nested `{title, active_polls, children}` under
  the root, same directory). The run itself is not delayed: a test that needs the controller to
  kill the wrapper mid-settle scripts `active_polls: -1` instead, so the wrapper's own settle loop
  is the thing that is running when the cycle timeout fires.
- `run --session ID [--agent A] [--model M] PROMPT` -> recovery turn normally: logs a `resume` record,
  applies the next scripted resume plan for (project, phase), and prints the completion nonce. With
  `AUTONOMY_QUOTA_STATE`, a preallocated session with no native execution log is instead a fresh
  stable root (`session` record); any session with execution history remains a true recovery turn.
- Opt-in `native_terminal` step/descendant fixture rows model native execution terminal state, typed
  assistant/idle messages and errors. Legacy successful roots continue to have no synthetic rows.

Every invocation is logged in `<state>/e2e/invocations.jsonl` (sessions with kind `session`,
recovery turns with kind `resume`, active polls with kind `active_poll`, interrupts with kind
`interrupt`). Session state lives in `<state>/e2e/opencode.json` under a flock. Any unmodelled
form: stderr, exit 97. It never reaches a real service.

Simulated only: the active-session lifetimes are poll counts, not OpenCode's real timing; interrupts
take effect instantly; descendant spawning is scripted. Live OpenCode behaviour is not verified here.
"""
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import sys
import time
import urllib.parse
from urllib.parse import unquote

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import e2e_agent as agent  # noqa: E402  (shared step engine and invocation log)
sys.path.insert(0, str(HERE.parent))
import native_agents  # noqa: E402  (the role definitions the real wrapper verifies)

VERSION = json.loads((HERE.parent / 'runtime.lock.json').read_text(encoding='utf-8'))['components']['opencode']['version']

STORE = 'opencode.json'
LOCK = 'opencode.lock'
NONCE = re.compile(r'PROJECT_RECOVERY_COMPLETE_[0-9a-f]{24}')
VALUE_FLAGS = ('--title', '--agent', '--model', '--session')
BOOL_FLAGS = ('--auto',)
UNMODELLED_RC = 97


class Unmodelled(Exception):
    pass


def _locked(root: Path, change=None):
    """Read the session store under one exclusive lock; apply `change(doc)` and persist if given."""
    with (root / LOCK).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = root / STORE
        doc = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {'sessions': {}}
        result = change(doc) if change else doc
        if change:
            tmp = root / (STORE + '.tmp')
            tmp.write_text(json.dumps(doc, sort_keys=True), encoding='utf-8')
            tmp.replace(path)
    return result


def emit(data) -> int:
    print(json.dumps({'data': data}))
    return 0


def _fault_matches(fault: dict, path: str) -> bool:
    """`path` exact, or `path_contains` a substring (used to fail every message page of any session)."""
    if fault.get('path_contains') is not None:
        return fault['path_contains'] in path
    return fault.get('path') in (None, path)


def _consume_api_fault(root: Path, path: str) -> bool:
    """`faults.api` = {'path': P or null, 'skip': K, 'fail': N}, persisted in the store.

    Calls whose path equals P (every call when P is null) first pass K times, then fail N times
    (N = -1: fail until the fault is cleared by removing the key). A failing call exits 1 with
    stderr, like an unreachable OpenCode server.
    """
    def change(doc):
        fault = doc.get('faults', {}).get('api')
        if not fault or not _fault_matches(fault, path):
            return False
        if int(fault.get('skip', 0)) > 0:
            fault['skip'] = int(fault['skip']) - 1
            return False
        fail = int(fault.get('fail', 0))
        if fail == 0:
            return False
        if fail > 0:
            fault['fail'] = fail - 1
        return True
    return _locked(root, change)


def _active_poll(root: Path) -> dict:
    """One GET /api/session/active: report the active set, then advance each lifetime by one poll.

    `active_polls` = N > 0: reports active for N more polls. -1: active until interrupted.
    0 or absent: inactive. Report and decrement happen under one lock, so the state evolves
    deterministically with the number of polls, never with wall-clock time.
    """
    def change(doc):
        active = {}
        for sid, session in doc['sessions'].items():
            lifetime = int(session.get('active_polls', 0))
            if lifetime != 0:
                active[sid] = {'status': 'busy'}
            if lifetime > 0:
                session['active_polls'] = lifetime - 1
        return active
    active = _locked(root, change)
    agent.log_invocation(root, {'kind': 'active_poll', 'ids': sorted(active), 'at': time.time()})
    return active


def role_rows() -> dict:
    """The role rows the wrapper verifies against: the controller database it runs with (AUTONOMY_CONTROLLER_DB)."""
    db = os.environ.get('AUTONOMY_CONTROLLER_DB')
    if not db:
        return {}
    # Imported here: the storage package is ~11 ms of import per fake API call, and only this path reads it.
    import storage  # noqa: E402  (the role rows the wrapper verifies against)
    return storage.read_role_models(db)


def served_model(want: dict) -> dict:
    """The `model` OpenCode serves for a role definition: provider, model and variant; {} when no model is assigned."""
    if want.get('model') is None:
        return {}
    provider, _, model_id = want['model'].partition('/')
    return {'providerID': provider, 'id': model_id, 'variant': want.get('variant')}


def api(root: Path, args: list[str]) -> int:
    if len(args) < 3:
        raise Unmodelled(f'api form {args}')
    method, path = args[1], args[2]
    payload = None
    if len(args) > 3:
        if len(args) != 5 or args[3] != '--data':
            raise Unmodelled(f'api form {args}')
        try:
            payload = json.loads(args[4])
        except json.JSONDecodeError as exc:
            raise Unmodelled('invalid api --data JSON') from exc
    if (method, path) == ('GET', '/api/event'):
        # The controller's model-stall monitor: an empty stream that ends at once (a disconnect). Modelled before the
        # fault check so that it never consumes a scripted API fault.
        return 0
    if _consume_api_fault(root, path):
        print(f'fake OpenCode V2: API unavailable: {method} {path}', file=sys.stderr)
        return 1
    if (method, path) == ('GET', '/api/info'):
        return emit({'version': VERSION})
    if method == 'GET' and path.split('?', 1)[0] == '/api/agent':
        return emit([])
    match = re.fullmatch(r'/api/agent/([a-z]+)(?:\?\S*)?', path)
    if method == 'GET' and match and match.group(1) in native_agents.ROLES:
        want = native_agents.derived_agents(role_rows())[match.group(1)]
        return emit({'id': match.group(1), 'mode': want['mode'], 'system': want['prompt'], 'model': served_model(want)})
    if (method, path) == ('GET', '/api/session/active'):
        return emit(_active_poll(root))
    if (method, path) == ('GET', '/api/session'):
        return emit(list(_locked(root)['sessions'].values()))
    if method == 'POST' and path == '/api/session':
        if not isinstance(payload, dict) or not isinstance(payload.get('id'), str):
            raise Unmodelled('POST /api/session requires an allocated id')
        sid = payload['id']
        if sid in _locked(root)['sessions']:
            # Native Session.create is idempotent for a caller-supplied ID.
            return emit(_locked(root)['sessions'][sid])
        location = payload.get('location') or {}
        directory = location.get('directory') if isinstance(location, dict) else None
        if not isinstance(directory, str):
            raise Unmodelled('POST /api/session requires location.directory')
        _new_session(root, sid, str(payload.get('title', '')), None, directory, 0)
        def update(doc):
            session = doc['sessions'][sid]
            for key in ('agent', 'model', 'metadata', 'permissions'):
                if key in payload:
                    session[key] = payload[key]
        _locked(root, update)
        if _locked(root).get('faults', {}).get('post_commit_response'):
            print('fake OpenCode V2: response lost after session commit', file=sys.stderr)
            return 1
        return emit(_locked(root)['sessions'][sid])
    match = re.fullmatch(r'/api/experimental/job\?sessionID=([^&]+)&descendants=true', path)
    if method == 'GET' and match:
        sid = unquote(match.group(1))
        sessions = _locked(root)['sessions']
        if sid not in sessions:
            print(f'session {sid} not found: 404', file=sys.stderr)
            return 1
        return emit(_locked(root).get('jobs', {}).get(sid, []))
    match = re.fullmatch(r'/api/experimental/job/([^/]+)/cancel', path)
    if method == 'POST' and match:
        # 204 No Content (empty body). As in OpenCode's shell notifier, cancelling a running job queues a
        # cancellation notice in its owner's inbox and wakes the owner (modelled as active until interrupted).
        # Cancelling an unknown or already-removed job is a no-op. A job flagged `ignore_cancel` stays listed.
        job_id = unquote(match.group(1))

        def cancel(doc):
            for session_id, jobs in doc.get('jobs', {}).items():
                for job in jobs:
                    if job.get('id') == job_id and not job.get('ignore_cancel'):
                        jobs.remove(job)
                        doc.setdefault('inbox', {}).setdefault(session_id, []).append(
                            {'id': 'notice_' + job_id, 'type': 'synthetic', 'kind': 'background-result',
                             'state': 'cancelled', 'jobID': job_id})
                        doc['sessions'][session_id]['active_polls'] = -1
                        return session_id
            return None
        session_id = _locked(root, cancel)
        if session_id is not None:
            agent.log_invocation(root, {'kind': 'job_cancel', 'job_id': job_id, 'session_id': session_id,
                                        'at': time.time()})
        return 0
    match = re.fullmatch(r'/api/session/([^/]+)/inbox/([^/]+)', path)
    if method == 'DELETE' and match:
        # 204 No Content. Unknown or already-delivered items are a no-op, as in OpenCode.
        sid, item_id = unquote(match.group(1)), unquote(match.group(2))

        def remove(doc):
            items = doc.get('inbox', {}).get(sid, [])
            found = [item for item in items if item.get('id') == item_id]
            for item in found:
                items.remove(item)
            return bool(found)
        if sid not in _locked(root)['sessions']:
            print(f'session {sid} not found: 404', file=sys.stderr)
            return 1
        if _locked(root, remove):
            agent.log_invocation(root, {'kind': 'inbox_cancel', 'session_id': sid, 'item_id': item_id,
                                        'at': time.time()})
        return 0
    match = re.fullmatch(r'/api/session/([^/]+)/inbox', path)
    if method == 'GET' and match:
        sid = unquote(match.group(1))
        if sid not in _locked(root)['sessions']:
            print(f'session {sid} not found: 404', file=sys.stderr)
            return 1
        return emit(_locked(root).get('inbox', {}).get(sid, []))
    match = re.fullmatch(r'/api/experimental/session/([^/]+)/log\?follow=false', path)
    if method == 'GET' and match:
        sid = unquote(match.group(1))
        if sid not in _locked(root)['sessions']:
            print(f'session {sid} not found: 404', file=sys.stderr)
            return 1
        return _session_log(root, sid)
    if method == 'GET' and path.startswith('/api/session?'):
        return _list_page(root, path)
    match = re.fullmatch(r'/api/session/([^/?]+)/message(?:\?(\S+))?', path)
    if method == 'GET' and match:
        return _message_page(root, unquote(match.group(1)), urllib.parse.parse_qs(match.group(2) or '', keep_blank_values=True))
    match = re.fullmatch(r'/api/session/([^/]+)', path)
    if method == 'GET' and match:
        sid = unquote(match.group(1))
        session = _locked(root)['sessions'].get(sid)
        if session is None:
            fault = _locked(root).get('faults', {}).get('not_found_response')
            response = fault if isinstance(fault, dict) else {'_tag': 'SessionNotFoundError', 'sessionID': sid}
            print(json.dumps(response))
            return 1
        return emit(session)
    match = re.fullmatch(r'/api/session/([^/]+)/interrupt', path)
    if method == 'POST' and match:
        sid = unquote(match.group(1))

        def change(doc):
            session = doc['sessions'].get(sid)
            if session is None:
                return False
            if not session.get('ignore_interrupts'):
                session['active_polls'] = 0  # interrupted: inactive from the next poll on
                # As OpenCode does, an interrupt ends an open execution with a terminal event (reason "user").
                events = doc.setdefault('event_logs', {}).setdefault(sid, [])
                if events and events[-1].get('type') == 'session.execution.started':
                    events.append({'type': 'session.execution.interrupted', 'data': {'sessionID': sid, 'reason': 'user'},
                                   'seq': len(events) + 1, 'version': 1})
            return True
        if not _locked(root, change):
            print(f'session {sid} not found: 404', file=sys.stderr)
            return 1
        agent.log_invocation(root, {'kind': 'interrupt', 'session_id': sid, 'at': time.time()})
        return emit({'ok': True})
    raise Unmodelled(f'api {method} {path}')


def parse_run(args: list[str]) -> tuple[dict, str]:
    opts: dict = {'title': None, 'agent': None, 'model': None, 'session': None}
    positional: list[str] = []
    index = 0
    while index < len(args):
        value = args[index]
        if value in BOOL_FLAGS:
            index += 1
            continue
        if value in VALUE_FLAGS:
            if index + 1 >= len(args):
                raise Unmodelled(f'missing value for {value}')
            opts[value[2:]] = args[index + 1]
            index += 2
            continue
        if value.startswith('-'):
            raise Unmodelled(f'flag {value}')
        positional.append(value)
        index += 1
    if len(positional) != 1:
        raise Unmodelled('run needs exactly one prompt')
    return opts, positional[0]


def learning_present(prompt: str) -> bool:
    text = os.environ.get('AUTOCONTROLLER_LEARNING_INSTRUCTIONS', '')
    return bool(text) and text in prompt


def _append_event(folder: Path, sid: str, typ: str, data: dict | None = None) -> None:
    def change(doc):
        rows = doc.setdefault('event_logs', {}).setdefault(sid, [])
        rows.append({'type': typ, 'data': data or {}, 'seq': len(rows) + 1, 'version': 1})
    _locked(folder, change)


def _execution(folder: Path, sid: str, state: str, **data) -> None:
    _append_event(folder, sid, f'session.execution.{state}', {'sessionID': sid, **data})


def _new_session(folder: Path, sid: str, title: str, parent: str | None, directory: str,
                 active_polls: int, ignore_interrupts: bool = False) -> None:
    """The one owner of the session record format in the store (tests seed through this too)."""
    session = {'id': sid, 'title': title, 'parentID': parent, 'agent': None,
               'location': {'directory': directory}, 'active_polls': active_polls}
    if ignore_interrupts:
        session['ignore_interrupts'] = True
    _locked(folder, lambda doc: doc['sessions'].__setitem__(sid, session))


def _spawn(folder: Path, directory: str, parent: str, specs: list[dict]) -> None:
    """Descendant specs: {'title', 'active_polls', 'children', 'agent', 'outcome', 'snapshot_tree', 'final_text', 'finish'}.

    `final_text` is the text of the newest assistant message (the oracle's own final message); `finish` defaults
    to 'stop'. `idle_after_root` = True makes the session idle one hour after spawn, i.e. after the root's final
    answer of any test, so the controller must reconcile (issue #49).

    `agent`/`outcome` are recorded on the session (outcome is absent while it runs, as in OpenCode).
    `snapshot_tree` = 'head' gives the spawned session one assistant message whose snapshot is the git
    tree of the current PR head (resolved from the fake GitHub store); a literal 40-hex value is used as is.
    Without it the session has no messages.
    """
    for spec in specs:
        sid = 'ses_' + secrets.token_hex(12)
        _new_session(folder, sid, spec.get('title', 'subagent'), parent, directory,
                     int(spec.get('active_polls', 0)))

        def change(doc, sid=sid, spec=spec):
            session = doc['sessions'][sid]
            session['agent'] = spec.get('agent')
            if spec.get('outcome'):
                session['outcome'] = spec['outcome']
            # idle_after_root: idle one hour in the future, so it is later than any root final answer of the test.
            idle_at = time.time() + (3600 if spec.get('idle_after_root') else 0)
            session['time'] = {'created': time.time(), 'idle': idle_at if not spec.get('active_polls') else None}
            if spec.get('snapshot_tree') is not None:
                tree = _resolve_snapshot_tree(folder, spec['snapshot_tree'])
                message = {'type': 'assistant', 'agent': spec.get('agent'), 'finish': spec.get('finish', 'stop'),
                           'snapshot': {'start': tree, 'end': tree, 'files': []}, 'content': []}
                # final_text is the oracle's own final message text (the outcome line lives here). Absent means
                # no outcome line: no default-positive outcome.
                if spec.get('final_text') is not None:
                    # '{tree}' is replaced by the snapshot's own tree, so a line names the tree it really reviewed.
                    text = spec['final_text'].replace('{tree}', tree)
                    message['content'] = [{'type': 'text', 'text': text}]
                doc.setdefault('messages', {})[sid] = [message]
        _locked(folder, change)
        if spec.get('native_terminal'):
            _execution(folder, sid, 'started')
            _finish_native_execution(folder, sid, {'native_terminal': spec['native_terminal']})
        elif spec.get('outcome'):
            _execution(folder, sid, 'started')
            _execution(folder, sid, spec['outcome'])
        _spawn(folder, directory, sid, spec.get('children', []))


def _resolve_snapshot_tree(folder: Path, value: str) -> str:
    """'head' -> tree of the PR head the scripted GitHub currently holds; otherwise a literal tree."""
    if value != 'head':
        return value
    from e2e_github import FakeGitHub, tree_of
    store = FakeGitHub(folder / 'github.json')
    heads = [pr['head']['sha'] for repo in store.read()['repos'].values() for pr in repo['prs'].values()
             if pr['state'] == 'open']
    if len(heads) != 1:
        raise Unmodelled(f"snapshot_tree 'head' needs exactly one open PR head, found {len(heads)}")
    return tree_of(heads[0])


def _list_page(root: Path, path: str) -> int:
    """GET /api/session?<query>: parentID (incl. the literal `null`), directory, search prefix, limit, cursor."""
    query = urllib.parse.parse_qs(path.split('?', 1)[1], keep_blank_values=True)
    limit = int(query.get('limit', ['100'])[0])
    parent_filter = query.get('parentID', [None])[0]
    directory = query.get('directory', [None])[0]
    search = query.get('search', [None])[0]
    start = int(query.get('cursor', ['0'])[0])

    rows = sorted(_locked(root, lambda doc: list(doc['sessions'].values())), key=lambda s: s['id'])
    selected = []
    for session in rows:
        if parent_filter is not None:
            if parent_filter == 'null' and session.get('parentID') is not None:
                continue
            if parent_filter != 'null' and session.get('parentID') != parent_filter:
                continue
        if directory is not None and session_dir(session) != directory:
            continue
        if search is not None and not session.get('title', '').startswith(search):
            continue
        selected.append(session)
    page = selected[start:start + limit]
    nxt = start + limit if start + limit < len(selected) else None
    return _envelope(page, cursor={'previous': None, 'next': None if nxt is None else str(nxt)})


def _envelope(data, *, cursor) -> int:
    print(json.dumps({'data': data, 'cursor': cursor}))
    return 0


def _session_log(root: Path, sid: str) -> int:
    """Finite durable SSE snapshot: ordered events followed by their synced watermark."""
    doc = _locked(root)
    rows = doc.get('event_logs', {}).get(sid, [])
    events = []
    for index, row in enumerate(rows, 1):
        event = dict(row)
        event.setdefault('aggregateID', sid)
        event.setdefault('seq', index)
        event.setdefault('version', 1)
        events.append(event)
    events = [{'type': event.get('type'), 'data': event.get('data'),
               'durable': {'aggregateID': sid, 'seq': event['seq'], 'version': event['version']}}
              for event in events]
    last = events[-1]['durable'] if events else {'seq': 0, 'version': 1}
    # A store flag (event_logs_unsynced) lists sessions whose log never reaches its synced watermark.
    if sid not in doc.get('event_logs_unsynced', []):
        events.append({'type': 'log.synced', 'aggregateID': sid, 'seq': last['seq'],
                       'version': last['version']})
    output = ''.join('data: ' + json.dumps(event, separators=(',', ':')) + '\n\n' for event in events)
    print(output, end='')
    return 0


def session_dir(session: dict) -> str | None:
    return (session.get('location') or {}).get('directory')


def _message_page(root: Path, sid: str, query: dict) -> int:
    """GET /api/session/<id>/message?type&limit&cursor: newest-first; `type` filters BEFORE pagination.

    Accepts the query the wrapper sends (`type=assistant&limit=200`, then the same type with a cursor).
    An unknown `type` is refused, like the real API's enum.
    """
    if sid not in _locked(root)['sessions']:
        print(f'session {sid} not found: 404', file=sys.stderr)
        return 1
    message_type = query.get('type', [None])[0]
    if message_type is not None and message_type not in MESSAGE_TYPES:
        print(f'invalid message type {message_type!r}: 400', file=sys.stderr)
        return 1
    limit = int(query.get('limit', ['50'])[0])
    start = int(query.get('cursor', ['0'])[0])
    messages = list(reversed(_locked(root).get('messages', {}).get(sid, [])))
    if message_type is not None:
        messages = [m for m in messages if m.get('type') == message_type]
    page = messages[start:start + limit]
    nxt = start + limit if start + limit < len(messages) else None
    return _envelope(page, cursor={'previous': None, 'next': None if nxt is None else str(nxt)})


# The message `type` enum from the OpenCode V2 OpenAPI document (GET /api/session/{sessionID}/message).
MESSAGE_TYPES = frozenset({'agent-switched', 'model-switched', 'location-switched', 'user', 'synthetic', 'system',
                           'skill', 'shell', 'assistant', 'compaction', 'idle'})


def _marker_started(controller_db: str | None, project: str) -> float | None:
    """The project's pending marker `started`, read from the controller DB the wrapper writes (test-only)."""
    if not controller_db:
        return None
    import controller_db as cdb  # test-only: the same DB the wrapper writes
    marker = cdb.read_marker(Path(controller_db).resolve().parent, project)
    return None if marker is None else marker.get('started')


def run_new(folder: Path, opts: dict, prompt: str, allocated_sid: str | None = None) -> int:
    title = opts['title']
    if not title:
        raise Unmodelled('run without --title')
    project = os.environ['AUTONOMY_PROJECT_NAME']
    phase = os.environ.get('AUTONOMY_PHASE', 'code')
    step = agent.pop_step(folder, project)
    if step is None:
        print(f'UNSCRIPTED AI SESSION for project {project} phase {phase}', file=sys.stderr)
        return UNMODELLED_RC
    if step.get('unstarted_quota'):
        # Quota is hit before execution starts. Legacy calls have no session; quota-state mode
        # leaves its already allocated stable root with no execution log for observe-pending.
        agent.log_invocation(folder, {'kind': 'attempt', 'via': 'real_wrapper', 'project': project,
                                      'phase': phase, 'title': title})
        print(step.get('output', 'HTTP 429: quota reached'))
        return int(step.get('rc', 1))
    sid = allocated_sid or 'ses_' + secrets.token_hex(12)
    directory = str(Path.cwd().resolve())
    if sid not in _locked(folder)['sessions']:
        _new_session(folder, sid, title, None, directory, int(step.get('root_active_polls', 0)))
    else:
        def update(doc):
            doc['sessions'][sid]['active_polls'] = int(step.get('root_active_polls', 0))
            doc['sessions'][sid]['title'] = title
        _locked(folder, update)
    # _new_session stores agent None; keep the requested agent on the root record as before.
    _locked(folder, lambda doc: doc['sessions'][sid].__setitem__('agent', opts['agent']))
    # Descendants that carry a snapshot_tree review the head the step itself creates, so they
    # are spawned after the step's GitHub actions (a real subagent runs after the PR exists).
    if os.environ.get('AUTONOMY_QUOTA_STATE') or step.get('native_terminal'):
        _execution(folder, sid, 'started')
    early, late = _split_descendants(step.get('descendants', []))
    _spawn(folder, directory, sid, early)
    agent.log_invocation(folder, {
        'kind': 'session', 'via': 'real_wrapper', 'session_id': sid, 'project': project,
        'phase': phase, 'agent': opts['agent'], 'title': title, 'prompt': prompt,
        'argv': sys.argv[1:], 'learning_instructions': learning_present(prompt),
        'env': {k: os.environ.get(k) for k in agent.ENV_KEYS}, 'pid': os.getpid(), 'at': time.time(),
        # The pending marker's `started` as the admitted run sees it (the wrapper wrote it before this run spawned).
        'marker_started': _marker_started(os.environ.get('AUTONOMY_CONTROLLER_DB'), project),
    })
    # Read before the step prints: a checkpoint newer than this value is this run's (see decision_split in e2e_agent).
    checkpointed_before = (agent.read_marker_row(project) or {}).get('session_checkpointed_at') if step.get('decision_split') else None
    rc = agent.perform_step(folder, agent.marker_project_dir(project), project, step, title, None,
                            checkpointed_before=checkpointed_before)
    _spawn(folder, directory, sid, late)
    if step.get('root_final'):
        _finish_root(folder, sid, step)
        if os.environ.get('AUTONOMY_QUOTA_STATE'):
            _execution(folder, sid, 'succeeded')
    elif step.get('native_terminal'):
        _finish_native_execution(folder, sid, step)
    elif os.environ.get('AUTONOMY_QUOTA_STATE'):
        _execution(folder, sid, 'failed' if rc else 'succeeded', reason='scripted-exit')
    return rc


def _finish_native_execution(folder: Path, sid: str, step: dict) -> None:
    """Opt-in realistic native terminal fixture; ordinary legacy roots remain event-free."""
    terminal = step['native_terminal']
    now = time.time()
    error = terminal.get('error', {'type': 'provider.rate-limit', 'message': 'fixture quota'})
    terminal_at_ms = int(now * 1000)
    if terminal.get('stale'):
        terminal_at_ms = int((now - 3600) * 1000)
    model = terminal.get('model', {'providerID': 'fixture-provider', 'id': 'fixture-model'})
    # `turn` names this terminal's turn; each real turn has its own message id, so a recovery turn that fails again
    # is a new identity. Without it the id stays the session's (the legacy fixture, unchanged).
    turn = terminal.get('turn', sid)
    _execution(folder, sid, 'failed' if terminal.get('outcome') == 'failed' else 'succeeded',
               reason=terminal.get('reason'), error=error)
    message = {'id': 'msg_native_' + turn, 'type': 'assistant', 'model': model, 'finish': 'error',
               'time': {'created': now - 0.001, 'completed': now}, 'content': [], 'error': error}
    idle = {'id': 'msg_idle_' + turn, 'type': 'idle', 'outcome': terminal.get('outcome', 'failed'),
            'error': error, 'time': {'created': terminal_at_ms}}
    def change(doc):
        session = doc['sessions'][sid]
        session['outcome'] = terminal.get('outcome', 'failed')
        session['time'] = {'created': now - 1, 'busy': now - 0.5, 'idle': now}
        # API order is newest first: idle marker followed by assistant turn content.
        doc.setdefault('messages', {})[sid] = [message, idle]
    _locked(folder, change)


def _finish_root(folder: Path, sid: str, step: dict) -> None:
    """Record a clean root finish (`root_final`): outcome, busy/idle times, and the newest messages.

    Newest first, as the API serves them: an `idle` marker, then the assistant final answer whose
    text is the step output. `root_final` = {'outcome', 'finish'}. Each finish gets a fresh message id (a turn's
    own identity, as a real turn has), so a stale `settled_message` from an earlier turn of the same root is caught.
    """
    final = step['root_final']
    now = time.time()

    def change(doc):
        # A per-session counter in the store keeps every finish's id unique and deterministic.
        turn = doc.setdefault('finishes', {}).get(sid, 0) + 1
        doc['finishes'][sid] = turn
        message = {'id': f'msg_final_{sid}_{turn}', 'type': 'assistant', 'finish': final.get('finish', 'stop'),
                   'time': {'completed': now}, 'content': [{'type': 'text', 'text': str(step.get('output', ''))}]}
        idle = {'id': f'msg_idle_{sid}_{turn}', 'type': 'idle', 'time': {'created': now + 0.001}}
        session = doc['sessions'][sid]
        session['outcome'] = final.get('outcome', 'succeeded')
        session['time'] = {'created': now, 'busy': now, 'idle': now + 0.002}
        doc.setdefault('messages', {})[sid] = [message, idle]
    _locked(folder, change)


def _split_descendants(specs: list[dict]) -> tuple[list[dict], list[dict]]:
    """Specs that name a snapshot_tree are 'late' (spawned after the step's actions); others are 'early'."""
    late = [s for s in specs if s.get('snapshot_tree') is not None]
    early = [s for s in specs if s.get('snapshot_tree') is None]
    return early, late


def _pop_resume_plan(folder: Path, project: str, phase: str) -> dict:
    """Next scripted recovery-turn plan for a project AND phase (store key `resume`).

    Keyed by phase because every wrapper `run` (selection included) ends with its own recovery
    turn; a plan for the coding session must never be consumed by the selection turn.
    Empty = today's behaviour.
    """
    def change(doc):
        plans = doc.setdefault('resume', {}).get(project, {}).get(phase, [])
        return plans.pop(0) if plans else {}
    return _locked(folder, change)


def run_resume(folder: Path, opts: dict, prompt: str) -> int:
    sid = opts['session']
    session = _locked(folder)['sessions'].get(sid)
    if session is None:
        print(f'session {sid} not found: 404', file=sys.stderr)
        return 1
    project = os.environ.get('AUTONOMY_PROJECT_NAME', '')
    phase = os.environ.get('AUTONOMY_PHASE', 'code')
    agent.log_invocation(folder, {
        'kind': 'resume', 'via': 'real_wrapper', 'session_id': sid, 'agent': opts['agent'],
        'phase': phase, 'learning_instructions': learning_present(prompt), 'prompt': prompt, 'at': time.time(),
    })
    plan = _pop_resume_plan(folder, project, phase)
    if 'root_active_polls' in plan:
        lifetime = int(plan['root_active_polls'])
        _execution(folder, sid, 'started')
        _locked(folder, lambda doc: doc['sessions'][sid].update(active_polls=lifetime))
    # Optional: this recovery turn ends with a native terminal on the root (a failed turn, a success or a stop),
    # written exactly as a real execution ends. Plans without the key behave as before.
    if plan.get('native_terminal'):
        _execution(folder, sid, 'started')
    # Descendants spawned during this recovery turn belong to the SAME root session. Specs with a
    # snapshot_tree review the head this turn creates, so they are spawned after its actions.
    early, late = _split_descendants(plan.get('descendants', []))
    _spawn(folder, session['location']['directory'], sid, early)
    # The recovery turn finishes the work: its scripted GitHub actions (e.g. the PR) apply here.
    pdir = agent.marker_project_dir(project)
    agent.perform_step(folder, pdir, project, {'actions': plan.get('actions', []), 'git': plan.get('git', [])}, session['title'], None)
    _spawn(folder, session['location']['directory'], sid, late)
    if plan.get('native_terminal'):
        _finish_native_execution(folder, sid, {'native_terminal': plan['native_terminal']})
    if plan.get('hang'):
        time.sleep(60)  # the client process outlives its finished turn; the controller's deadline must stop it
    nonces = NONCE.findall(prompt)
    if len(nonces) != 1:
        raise Unmodelled('recovery prompt must carry exactly one completion nonce')
    if plan.get('root_final'):
        # The recovery turn settles the root, as a real finished turn does: its subagents are idle, and its final
        # message (also printed) is the plan's output followed by the completion nonce.
        text = f"{plan.get('output', '')}\n{nonces[0]}"
        _execution(folder, sid, 'started')

        def idle_children(doc):
            for child in doc['sessions'].values():
                if child.get('parentID') == sid and not child.get('active_polls'):
                    child['time']['idle'] = child['time'].get('idle') or time.time()
        _locked(folder, idle_children)
        _finish_root(folder, sid, {**plan, 'output': text})
        _execution(folder, sid, 'succeeded')
        print(text)
        return 0
    print(nonces[0])
    return 0


def main(argv: list[str]) -> int:
    try:
        folder = agent.e2e_dir(os.environ['AUTONOMY_CONTROLLER_DB'])
        if argv[:1] == ['api']:
            return api(folder, argv)
        if argv[:1] == ['run']:
            opts, prompt = parse_run(argv[1:])
            if opts['session']:
                sid = opts['session']
                session = _locked(folder)['sessions'].get(sid)
                # AUTONOMY_QUOTA_STATE opts into preallocated stable-root dispatch. Legacy tests
                # retain their historic resume behavior and rows.
                if (os.environ.get('AUTONOMY_QUOTA_STATE') and session is not None
                        and not _locked(folder).get('event_logs', {}).get(sid)):
                    return run_new(folder, opts, prompt, allocated_sid=sid)
                return run_resume(folder, opts, prompt)
            return run_new(folder, opts, prompt)
        raise Unmodelled(f'top-level form {argv[:3]}')
    except Unmodelled as exc:
        print(f'fake OpenCode V2: unmodelled form: {exc}', file=sys.stderr)
        return UNMODELLED_RC


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
