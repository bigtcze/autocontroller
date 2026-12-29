"""The V1.1 session retirement request: write, validate, process and read the request file, and
the legacy hold. The controller processes it under lifecycle.lock, before any worker starts. Does not own the update
that asks for it (lifecycle.py)."""
from __future__ import annotations

import json
import os
import re
import stat
import time
from pathlib import Path
import sqlite3

import release_policy as releases
import storage

import lifecycle_base
import lifecycle_liveness
import lifecycle_projects


def _legacy_retirement_plan(target: Path, before: str | None, to_tag: str, retire: bool) -> list[dict] | None:
    """Decide, before any stop, whether a V1.1 session must be retired (#127 V2 2d).

    Only a migration from a release below V2 (`before` is v1.x) can leave a session in the operator's personal
    OpenCode. None: nothing to retire. Pending markers without the flag refuse, naming every project and the flag,
    and nothing is changed. With the flag, the candidates are returned for the transition to record.
    """
    if not before or not before.startswith('v1.'):
        return None
    candidates = legacy_marker_candidates(target)
    if not candidates:
        return None
    if not retire:
        listed = ', '.join(f"{c['name']} (session {c['session_id'] or 'title ' + str(c.get('title') or 'unknown')})"
                           for c in candidates)
        raise lifecycle_base.LifecycleError(
            f'pending V1.1 session(s) for {listed} run in your personal OpenCode, which V2 cannot observe or '
            'interrupt, and their session history is not migrated. A session may still be running in the personal '
            'OpenCode service even after its controller stops: stop it there before you rerun with '
            '--retire-legacy-sessions, which confirms that those sessions are stopped. Each task then restarts in a new '
            'managed session from its checkpoint. Nothing was changed.')
    return candidates


def _refuse_unconfirmed_legacy_markers(target: Path, before: str | None, confirmed: list[dict] | None) -> None:
    """The check of _legacy_retirement_plan again, after the controller stop (#127 V2 2d).

    A cycle that started after the plan can leave a pending V1.1 marker behind when the update stops the controller. V2
    could never observe or finish that session. The operator did not confirm that it is stopped, so it is refused and
    not added to the request. The identity is the one the request records: a marker that changed since counts as new.
    """
    if not before or not before.startswith('v1.'):
        return
    keys = ('execution_id', 'session_id', 'started_at')
    known = {tuple(c[k] for k in keys) for c in confirmed or ()}
    new = [c for c in legacy_marker_candidates(target) if tuple(c[k] for k in keys) not in known]
    if new:
        listed = ', '.join(f"{c['name']} (session {c['session_id'] or 'title ' + str(c.get('title') or 'unknown')})"
                           for c in new)
        raise lifecycle_base.LifecycleError(
            f'update refused after the stop: V1.1 session(s) for {listed} became pending while the update was stopping the controller. '
            'The installed release was not changed. Rerun the update when those tasks have finished, or stop those '
            'sessions in your personal OpenCode and rerun with --retire-legacy-sessions.')


def _refuse_unusable_legacy_request(target: Path, before: str | None) -> None:
    """Refuse an update while V2 is installed and the retire request is unusable (#236).

    The remedy rolls back to the kept V1.1 release. A committed update would replace that release, so the update is
    refused before anything is stopped. A valid request does not block the update.
    """
    if _is_pre_v2(before):
        return
    _request, problem = read_legacy_request(target)
    if problem is not None:
        raise lifecycle_base.LifecycleError(
            f'update refused: the legacy retirement request is unusable ({problem}). The installed release was not '
            'changed and nothing was stopped. An update would replace the previous release that the remedy needs. '
            + LEGACY_RETIRE_REMEDY)


def _is_pre_v2(tag: str | None) -> bool:
    """True for an installed release older than V2 (a v1.x tag). An unknown installed tag is not a v1.x release."""
    parsed = releases.version(tag)
    return parsed is not None and parsed < (2, 0, 0)


# ---- V1.1 legacy session retirement (#127 V2, sub-slice 2d) ------------------------------------
# A pending marker written by a V1.1.x controller runs its session in the operator's personal OpenCode. The V2 managed
# runtime cannot see that session, so it can neither observe nor interrupt it. The update therefore names each such
# marker in a request file (identity recorded at detection). The V2 controller releases only a marker that still has
# exactly that identity, and only when its guard process is not live. Nothing contacts the personal OpenCode.
LEGACY_RETIRE_REQUEST = 'legacy-retire.request'


LEGACY_RETIRE_MAX_BYTES = 65536


LEGACY_RETIRE_REASON = 'legacy V1.1 session retired at V2 migration; task restarts in a new session'


LEGACY_RETIRE_CONFIRMATION = ('pending V1.1 work is retired: its personal OpenCode session history is NOT migrated and '
                              'V2 never contacts that session. This flag confirms that those sessions are stopped; a '
                              'session left running could work on the same checkout alongside the new one. Each task '
                              'restarts in a new managed session from its checkpoint, branch and pull request state')


LEGACY_RETIRE_KEYS = ('schema', 'transition_id', 'projects')


LEGACY_RETIRE_PROJECT_KEYS = ('name', 'execution_id', 'session_id', 'started_at')


LEGACY_RETIRE_REMEDY = ('Remedy: docs/OPERATIONS.md, "Ordered steps" '
                        '(stop first, then rollback --restore-state and update)')


def legacy_marker_candidates(target: Path) -> list[dict]:
    """Projects whose unreleased execution is a pre-V2 marker, read-only from controller.db. Empty when none.

    Every unreleased row counts, enabled or not: a legacy session is retired whether or not its project runs. An
    unreadable database is not guessed at: it raises LifecycleError so the caller refuses before any stop.
    """
    db = target / 'state' / storage.DB_NAME
    if not db.is_file():
        return []
    # allow_pending: the V1.1 markers live in the schema-1 shape, and this runs before anything is stopped.
    store, problem = lifecycle_projects._open_status_store(db, allow_pending=True)
    if store is None:
        raise lifecycle_base.LifecycleError('controller.db unreadable (its project state cannot be read); cannot tell whether a V1.1 '
                             'session is pending; refusing before any stop')
    try:
        names = [p['name'] for p in lifecycle_projects._store_view(store, 'load_projects') if p['removed_at'] is None]
        found = []
        for name in names:
            row = store.load_execution(name)
            if row is None:
                continue
            found.append({'name': name, 'execution_id': row.get('id'), 'session_id': row.get('session_id'),
                          'started_at': row.get('started_at'), 'title': row.get('title')})  # title: refusal label only
        return found
    except (storage.StorageError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        raise lifecycle_base.LifecycleError(f'controller.db unreadable ({exc}); cannot tell whether a V1.1 session is pending; '
                             'refusing before any stop') from exc
    finally:
        store.close()


def legacy_request_path(target: Path) -> Path:
    return target / 'state' / LEGACY_RETIRE_REQUEST


def validate_legacy_request(raw: bytes) -> dict:
    """Strict shape of a legacy-retire request. LifecycleError with a bounded, secret-free reason otherwise."""
    if not raw or len(raw) > LEGACY_RETIRE_MAX_BYTES:
        raise lifecycle_base.LifecycleError('legacy retire request has an invalid size')
    try:
        doc = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise lifecycle_base.LifecycleError('legacy retire request is not valid JSON') from exc
    if not isinstance(doc, dict) or set(doc) != set(LEGACY_RETIRE_KEYS) or doc.get('schema') != 1:
        raise lifecycle_base.LifecycleError('legacy retire request has an unexpected shape')
    if not isinstance(doc['transition_id'], str) or not re.fullmatch(r'[0-9a-f]{16}', doc['transition_id']):
        raise lifecycle_base.LifecycleError('legacy retire request transition id is malformed')
    projects = doc['projects']
    if not isinstance(projects, list) or not projects:
        raise lifecycle_base.LifecycleError('legacy retire request names no project')
    for entry in projects:
        if not isinstance(entry, dict) or set(entry) != set(LEGACY_RETIRE_PROJECT_KEYS):
            raise lifecycle_base.LifecycleError('legacy retire request project entry is malformed')
        if not isinstance(entry['name'], str) or not lifecycle_projects.PROJECT_NAME.fullmatch(entry['name']):
            raise lifecycle_base.LifecycleError('legacy retire request project name is unsafe')
        if not isinstance(entry['execution_id'], int) or isinstance(entry['execution_id'], bool):
            raise lifecycle_base.LifecycleError('legacy retire request execution id is malformed')
        if not isinstance(entry['session_id'], (str, type(None))):
            raise lifecycle_base.LifecycleError('legacy retire request session id is malformed')
        started = entry['started_at']
        if not isinstance(started, (int, float)) or isinstance(started, bool):
            raise lifecycle_base.LifecycleError('legacy retire request start time is malformed')
    return doc


def write_legacy_request(target: Path, transition_id: str, candidates: list[dict]) -> None:
    """Create the request file exclusively, mode 0600, refusing a symlink or an existing file (never overwritten)."""
    if not candidates:
        return
    # The request keeps only the identity fields (the strict schema); the title is for the refusal's label alone.
    projects = [{k: c[k] for k in LEGACY_RETIRE_PROJECT_KEYS} for c in candidates]
    doc = {'schema': 1, 'transition_id': transition_id, 'projects': projects}
    validate_legacy_request((json.dumps(doc, sort_keys=True) + '\n').encode('utf-8'))
    path = legacy_request_path(target)
    if not lifecycle_base._no_symlink_file(path):
        raise lifecycle_base.LifecycleError('state/legacy-retire.request is not a regular file; refusing to use it')
    lifecycle_base._write_exclusive(path, doc)


def remove_legacy_request(target: Path) -> None:
    """Remove the request file (only a regular file; a symlink is removed as an entry, never followed)."""
    path = legacy_request_path(target)
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)


def _drop_legacy_request_below_v2(target: Path, tag: str | None) -> None:
    """Remove the request when `tag`, the release a transition leaves installed, is older than V2.

    Only a V2 controller processes a request. An older release ignores it, and a leftover one would block the exclusive
    write of a later V2 update. Under V2 the request belongs to the pending markers in controller.db: without it their
    projects can never continue. So a V2 release that stays, or comes back, keeps it (an unknown tag does too).
    """
    if _is_pre_v2(tag):
        remove_legacy_request(target)


def _execution_marker(store: storage.Store, execution_id: int) -> dict:
    """The marker dict of one unreleased execution row, found by its id (never by project name)."""
    cursor = store.read().execute("SELECT * FROM executions WHERE id = ?", (int(execution_id),))
    names = [d[0] for d in cursor.description]
    row = cursor.fetchone()
    return storage._marker_view({k: v for k, v in zip(names, row, strict=True) if v is not None and k != 'project_id'})


def process_legacy_request(state_dir: Path, proc: Path = Path('/proc')) -> list[str]:
    """Retire the V1.1 markers the request names. Called by the V2 controller under lifecycle.lock, before any worker.

    Never contacts OpenCode and never reads a session's history. Per entry, in the order the request names them:
    - the unreleased execution must still have the identity recorded at detection (row id, session id, start), else
      the entry is skipped and logged: a stale request is harmless;
    - the recorded guard must not be live (guard_liveness); 'live' or 'unknown' keeps the entry and the request, so a
      later start retries it (fail closed);
    - otherwise the row is released and the checkpoint task's retry records LEGACY_RETIRE_REASON, in one transaction.
    The request file is removed only when every entry is settled (released or skipped). Returns log lines.
    """
    target = state_dir.parent
    request, problem = read_legacy_request(target)
    if problem is not None:
        raise lifecycle_base.LifecycleError(f'legacy retire request is unusable ({problem}); refusing to start with it present')
    if request is None:
        return []
    lines: list[str] = []
    pending = []
    store = storage.Store(state_dir / storage.DB_NAME)
    try:
        for entry in request['projects']:
            name = entry['name']  # a log label only: the identity is the row id, so a renamed project still matches
            row = store.read().execute(
                "SELECT e.id, e.session_id, e.started_at, e.project_id, p.name FROM executions e "
                "JOIN projects p ON p.id = e.project_id WHERE e.id = ? AND e.released_at IS NULL "
                f"AND e.purpose IN {storage.MARKER_PURPOSES}",
                (entry['execution_id'],)).fetchone()
            if row is None or (row[1], row[2]) != (entry['session_id'], entry['started_at']):
                lines.append(f'legacy retire skipped for {name}: the pending execution no longer matches the request')
                continue
            project = str(row[4])
            marker = _execution_marker(store, entry['execution_id'])
            verdict = lifecycle_liveness.guard_liveness(marker)
            cause = lifecycle_liveness._guard_cause(marker, verdict)
            if verdict == 'not running':
                # #127 V2 2d item 5: a SIGKILLed guard leaves its OpenCode child running; that child is live too.
                verdict, child_pid = lifecycle_liveness._legacy_child_evidence(marker, proc)
                cause = lifecycle_liveness._child_cause(marker, verdict, child_pid, proc)
            if verdict != 'not running':
                # G3: the line names what kept the entry (the guard pid, or a local process or unreadable /proc entry),
                # so the operator can find the reason in the controller log and on the host.
                lines.append(f'legacy retire kept for {name}: {cause}; the request is retried at the next start')
                pending.append(entry)
                continue
            checkpoint = store.load_checkpoint(project)
            with store.write() as tx:
                released = tx.release_execution_matching(entry['execution_id'], entry['session_id'], entry['started_at'])
                if released is None:  # changed between the read and this write: treated as a skip, never released
                    pending.append(entry)
                    lines.append(f'legacy retire kept for {name}: the execution changed during processing')
                    continue
                if checkpoint and checkpoint.get('kind') and checkpoint.get('number') is not None:
                    tx.set_retry(released, checkpoint['kind'], int(checkpoint['number']), failures=1,
                                 until=time.time(), reason=LEGACY_RETIRE_REASON)
            lines.append(f'legacy V1.1 session retired for {name}; the checkpoint is kept and the task restarts')
    finally:
        store.close()
    if pending:
        # Rewrite only the entries still pending: atomic (tmp then replace), private (0600), and never a symlink target.
        path = legacy_request_path(target)
        if not lifecycle_base._no_symlink_file(path):
            raise lifecycle_base.LifecycleError('state/legacy-retire.request is not a regular file; refusing to rewrite it')
        # #127 V2 2d item 10: the tmp is created exclusively and without following a link (the existing private-file
        # helper), then renamed over the request. A leftover tmp from an earlier crash is removed only when it is a file.
        tmp = path.with_name(f'.{path.name}.tmp')
        if tmp.is_symlink() or tmp.is_file():
            tmp.unlink()
        lifecycle_base._write_exclusive(tmp, dict(request, projects=pending))
        os.replace(tmp, path)
    else:
        remove_legacy_request(target)
    return lines


def legacy_request_pending(target: Path) -> bool:
    """True when a request file exists in any form (readable or not). Only a missing file is not pending.

    A symlink or other unreadable entry counts as pending, so the caller goes on to the fail-closed read in legacy_hold.
    """
    path = legacy_request_path(target)
    return path.exists() or path.is_symlink()


def legacy_hold(target: Path, store: storage.Store, project: str) -> str | None:
    """Why a project's worker must not run the normal pending path (#127 V2 2d), or None.

    A V1.1 marker is held while the request names its identity (row id, session id, start). The match is by identity,
    never by name, so a renamed project is still held. A request that cannot be read is held too (fail closed): the
    V2 controller refuses to start with it present, and the managed runtime must not observe a V1.1 root meanwhile.
    """
    request, problem = read_legacy_request(target)
    if problem is not None:
        return f'legacy retire request unusable ({problem}); project {project} waits'
    if request is None:
        return None
    row = store.read().execute(
        "SELECT e.id, e.session_id, e.started_at FROM executions e JOIN projects p ON p.id = e.project_id "
        "WHERE p.name = ? AND p.removed_at IS NULL AND e.released_at IS NULL "
        f"AND e.purpose IN {storage.MARKER_PURPOSES}", (project,)).fetchone()
    if row is None:
        return None
    for entry in request['projects']:
        if (entry['execution_id'], entry['session_id'], entry['started_at']) == row:
            return f'legacy V1.1 session of {project} is named by the pending retirement request; project waits'
    return None


def legacy_request_lines(target: Path) -> list[str]:
    """Status lines for a pending legacy-retire request: read-only, empty when none. The V2 controller processes it."""
    request, problem = read_legacy_request(target)
    if problem is not None:
        return [f'legacy V1.1 retirement: request unusable ({problem}); the controller refuses to start with it present. '
                + LEGACY_RETIRE_REMEDY]
    if request is None:
        return []
    names = ', '.join(p['name'] for p in request['projects'])
    return [f'legacy V1.1 retirement: pending for {names} (transition {request["transition_id"]}); the V2 controller '
            'releases each marker at its next start unless its guard or a local child is still running. The kept reason '
            'is in the controller log ("legacy retire kept for <project>"); see docs/OPERATIONS.md, "Ordered steps"']


def read_legacy_request(target: Path) -> tuple[dict | None, str | None]:
    """(request, None), (None, None) when absent, or (None, reason) when present but not valid. Never follows a link."""
    path = legacy_request_path(target)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, None
    except OSError:
        return None, 'request unreadable'
    if not stat.S_ISREG(st.st_mode):
        return None, 'request is not a regular file'
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as handle:
            raw = handle.read(LEGACY_RETIRE_MAX_BYTES + 1)
    except OSError:
        return None, 'request unreadable'
    try:
        return validate_legacy_request(raw), None
    except lifecycle_base.LifecycleError as exc:
        return None, str(exc)
