"""The project recovery channel (state/recovery request and result files) and
`submit_project_recovery`. This part only writes the request and reads the result: the controller alone stops the owned
execution, and the caller holds no lock while it waits."""
from __future__ import annotations

import json
import os
import re
import secrets
import stat
import time
from pathlib import Path
import sqlite3

import storage

import lifecycle_base
import lifecycle_projects


# ---- project recovery mailbox (issue #135 slice 2) ----------------------------------------
# state/projects/<name>/recovery.request is written by the submitter (exclusive create, 0600) and consumed by the
# project's worker. recovery.result is written atomically by the worker. No controller.db schema change.
# Clients never signal processes or mutate sessions or the database: only the running controller acts on a request.
RECOVERY_REQUEST = 'recovery.request'


RECOVERY_RESULT = 'recovery.result'


RECOVERY_MAX_BYTES = 4096


RECOVERY_RESULT_MAX_BYTES = 4096


RECOVERY_STATUSES = ('in-progress', 'completed', 'failed', 'rejected')


# Every task kind the controller owns. `selection` uses number 0; it is still unfinished work and recoverable.
RECOVERY_TASK_KINDS = ('selection', 'issue', 'renovate', 'maintenance')


RECOVERY_WAIT_SECONDS = 60.0


RECOVERY_POLL_SECONDS = 1.0


RECOVERY_REQUEST_KEYS = ('schema', 'nonce', 'requested_at', 'task', 'execution')


RECOVERY_TASK_KEYS = ('kind', 'number', 'started')


RECOVERY_EXECUTION_KEYS = ('session_id', 'title', 'started')


RECOVERY_REASON_LIMIT = 300


NONCE = re.compile(r'[0-9a-f]{32}')


def recovery_paths(state_dir: Path, name: str) -> tuple[Path, Path]:
    """(request, result) paths of one project under the controller's state directory. The name is validated first."""
    if not lifecycle_projects.PROJECT_NAME.fullmatch(name):
        raise lifecycle_base.LifecycleError('configured project name is unsafe')
    folder = state_dir / 'projects' / name
    return folder / RECOVERY_REQUEST, folder / RECOVERY_RESULT


def _recovery_request_problem(raw: bytes) -> tuple[dict | None, str | None]:
    """(request, None) for a strictly valid request body; (None, reason) otherwise. Never raises.

    Every reason is a literal, authored string, so no caller ever shows text taken from an exception. The raise-based
    validator and the reader both use this, so they cannot disagree on a reason.
    """
    if len(raw) > RECOVERY_MAX_BYTES or not raw:
        return None, 'recovery request has an invalid size'
    try:
        doc = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None, 'recovery request is not valid JSON'
    if not isinstance(doc, dict) or set(doc) != set(RECOVERY_REQUEST_KEYS) or doc.get('schema') != 1:
        return None, 'recovery request has an unexpected shape'
    if not isinstance(doc['nonce'], str) or not NONCE.fullmatch(doc['nonce']):
        return None, 'recovery request nonce is malformed'
    stamp = doc['requested_at']
    if not isinstance(stamp, (int, float)) or isinstance(stamp, bool) or stamp <= 0:
        return None, 'recovery request time is malformed'
    task = doc['task']
    if not isinstance(task, dict) or set(task) != set(RECOVERY_TASK_KEYS):
        return None, 'recovery request task binding is malformed'
    if task['kind'] not in RECOVERY_TASK_KINDS:
        return None, 'recovery request task kind is not recoverable'
    if not isinstance(task['number'], int) or isinstance(task['number'], bool) or task['number'] < 0 \
            or not isinstance(task['started'], (int, float)) or isinstance(task['started'], bool):
        return None, 'recovery request task binding is malformed'
    execution = doc['execution']
    if execution is not None and (not isinstance(execution, dict) or set(execution) != set(RECOVERY_EXECUTION_KEYS)):
        return None, 'recovery request execution binding is malformed'
    if execution is not None:
        if not isinstance(execution['session_id'], (str, type(None))) or not isinstance(execution['title'], (str, type(None))) \
                or not isinstance(execution['started'], (int, float, type(None))) or isinstance(execution['started'], bool):
            return None, 'recovery request execution binding is malformed'
    return doc, None


def validate_recovery_request(raw: bytes) -> dict:
    """Strict shape check of a request file. Raises LifecycleError with a bounded, secret-free reason.

    Only the keys the worker binds to are accepted; anything else is malformed. The task identity is the
    checkpoint's kind, number and started value, so a re-created task with the same number never matches.
    """
    doc, problem = _recovery_request_problem(raw)
    if doc is None:
        raise lifecycle_base.LifecycleError(problem)
    return doc


def read_recovery_request(state_dir: Path, name: str) -> tuple[dict | None, str | None]:
    """(request, None) for a strictly valid request file; (None, reason) otherwise. Shared by submit, diagnostics and
    the controller. Never follows a symlink, never reads more than RECOVERY_MAX_BYTES, never raises."""
    request_path, _ = recovery_paths(state_dir, name)
    try:
        st = os.lstat(request_path)
    except FileNotFoundError:
        return None, 'request vanished'
    except OSError:
        return None, 'request unreadable'
    if not stat.S_ISREG(st.st_mode):
        return None, 'request is not a regular file'
    if st.st_size <= 0 or st.st_size > RECOVERY_MAX_BYTES:
        return None, 'recovery request has an invalid size'
    try:
        fd = os.open(request_path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as handle:
            raw = handle.read(RECOVERY_MAX_BYTES + 1)
    except OSError:
        return None, 'request unreadable'
    # The reason comes back as data from the shared helper, not from a caught exception (see _recovery_request_problem).
    return _recovery_request_problem(raw)


def write_recovery_result(state_dir: Path, name: str, nonce: str | None, status: str, message: str, *,
                          now: float | None = None):
    """Atomically replace recovery.result (tmp + rename, 0600). Status and message are validated and bounded.

    Only the running controller calls this for an outcome; it is shared so both sides agree on the file format.
    """
    if status not in RECOVERY_STATUSES:
        raise lifecycle_base.LifecycleError('unknown recovery status')
    _, result = recovery_paths(state_dir, name)
    result.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    doc = {'schema': 1, 'nonce': nonce, 'status': status, 'message': str(message)[:RECOVERY_REASON_LIMIT],
           'at': time.time() if now is None else float(now)}
    tmp = result.with_name(f'.{result.name}.tmp')
    tmp.unlink(missing_ok=True)
    lifecycle_base._write_exclusive(tmp, doc)
    os.replace(tmp, result)


def read_recovery_result(state_dir: Path, name: str) -> dict | None:
    """The latest recovery outcome, or None. Never follows a symlink; reads at most RECOVERY_RESULT_MAX_BYTES + 1 and
    treats an oversize file as absent."""
    _, result = recovery_paths(state_dir, name)
    if not lifecycle_base._no_symlink_file(result):
        return None
    try:
        fd = os.open(result, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as handle:
            raw = handle.read(RECOVERY_RESULT_MAX_BYTES + 1)
    except OSError:
        return None
    if len(raw) > RECOVERY_RESULT_MAX_BYTES:
        return None
    doc = lifecycle_base._read_json_bytes(raw)
    if not isinstance(doc, dict):
        return None
    stamp = doc.get('at')
    # Message and status are shown as stored (bounded when written); the time is rendered like the other stamps.
    return {**doc, 'at': lifecycle_projects._iso_utc(float(stamp)) if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) else None}


def _recovery_request_summary(state_dir: Path, name: str, now: float) -> dict:
    """Bounded, secret-free view of a pending request; a malformed file is reported as such, never executed."""
    doc, _ = read_recovery_request(state_dir, name)
    if doc is None:
        return {'nonce': None, 'valid': False, **lifecycle_projects._age(None, now)}
    return {'nonce': doc['nonce'], 'valid': True, 'task': doc['task'], 'execution': doc['execution'],
            **lifecycle_projects._age(doc['requested_at'], now)}


def submit_project_recovery(target: Path, project: str, *, now: float | None = None) -> dict:
    """Submit one project-scoped recovery request. The running controller alone executes it.

    Refuses a disabled project, a project without unfinished work (no owned checkpoint and no pending marker),
    an unsafe or symlinked mailbox, and a second request while one is pending (exclusive create). The binding
    (task kind/number/started and, when a marker exists, its session_id/title/started) is read here and re-checked
    by the controller before any action.
    """
    entry = lifecycle_projects.resolve_project(target, project)
    name = entry['name']
    if not entry.get('enabled', True):
        raise lifecycle_base.LifecycleError(f'{name} is disabled; enable it before requesting recovery')
    store, problem = lifecycle_projects._open_status_store(target / 'state' / storage.DB_NAME)
    if store is None:
        raise lifecycle_base.LifecycleError(f'controller.db is {problem}; no recovery can be bound to a task')
    try:
        checkpoint = store.load_checkpoint(name)
        marker = store.load_marker(name)
    except (storage.StorageError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        raise lifecycle_base.LifecycleError('controller.db is unreadable; no recovery can be bound to a task',
                                            public='controller.db is unreadable; no recovery can be bound to a task') \
            from exc
    finally:
        store.close()
    if not checkpoint:
        raise lifecycle_base.LifecycleError(f'{name} has no unfinished work to recover (no owned task)')
    if not isinstance(checkpoint.get('started'), (int, float)) or isinstance(checkpoint.get('started'), bool):
        raise lifecycle_base.LifecycleError(f'{name} task has no start time; its binding cannot be verified')
    execution = None
    if marker is not None:
        execution = {'session_id': marker.get('session_id'), 'title': marker.get('title'),
                     'started': marker.get('started')}
    request = {'schema': 1, 'nonce': secrets.token_hex(16), 'requested_at': time.time() if now is None else float(now),
               'task': {'kind': checkpoint.get('kind'), 'number': checkpoint.get('number'),
                        'started': checkpoint.get('started')},
               'execution': execution}
    try:
        validate_recovery_request((json.dumps(request, sort_keys=True) + '\n').encode('utf-8'))
    except lifecycle_base.LifecycleError as exc:
        raise lifecycle_base.LifecycleError(f'{name} task binding cannot be submitted: {exc}',
                                            public=f'{name} task binding cannot be submitted; retry later') from exc
    state_dir = target / 'state'
    request_path, _ = recovery_paths(state_dir, name)
    folder = request_path.parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not lifecycle_base._no_symlink_file(request_path) or not lifecycle_base._no_symlink_file(folder / RECOVERY_RESULT):
        raise lifecycle_base.LifecycleError('recovery mailbox is not a regular file; refusing to use it')
    # Publish atomically: a private temp file in the same folder, then os.link (fails if the request exists). The
    # controller never sees a partial request.
    tmp = folder / f'.{RECOVERY_REQUEST}.{request["nonce"]}.tmp'
    lifecycle_base._write_exclusive(tmp, request)
    try:
        os.link(tmp, request_path)
    except FileExistsError as exc:
        raise lifecycle_base.LifecycleError(f'{name} already has a pending recovery request; wait for its outcome',
                                            public=f'{name} already has a pending recovery request; wait for its outcome') \
            from exc
    finally:
        tmp.unlink(missing_ok=True)
    return {'project': name, 'nonce': request['nonce'], 'requested_at': request['requested_at'],
            'task': request['task'], 'execution': execution}
