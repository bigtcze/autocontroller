"""Read-only reports for status and doctor: `diagnose`, `status_lines` and
`project_diagnostics`. Takes no lock; it reads lifecycle.lock only to tell a live operation from a stale request."""
from __future__ import annotations

import os
import time
from pathlib import Path
import sqlite3

import release_artifacts as ra
import storage

import lifecycle_base
import lifecycle_engram
import lifecycle_legacy
import lifecycle_liveness
import lifecycle_program
import lifecycle_project_recovery
import lifecycle_projects
import lifecycle_service
import lifecycle_units


# ---- install integrity, status and doctor (read-only) ----------------------------------
# Nothing here creates, locks or writes a file. updates/, rollback/ and lifecycle.lock are
# managed install-root entries: status reports them, doctor flags only interrupted leftovers.

def diagnose(target: Path, *, unit_dir: Path, bin_dir: Path) -> tuple[list[str], list[str]]:
    """Return (failures, warnings) for the installed copy. Read-only.

    Failures: modified program files, a dangling link into this install, an interrupted
    rollback/incoming (updates are refused until it is inspected).
    Warnings: missing or foreign links, interrupted staged directories, a leftover drain
    request (workers park while it exists), a recorded memory failure.
    """
    failures = lifecycle_program.manifest_problems(target)
    warnings: list[str] = []
    links = [('unit link', unit_dir / lifecycle_service.UNIT), ('CLI link', bin_dir / 'autocontroller')]
    if (target / lifecycle_service.RUNTIME_UNIT).exists() or (unit_dir / lifecycle_service.RUNTIME_UNIT).is_symlink():
        # Only a release that ships the runtime unit is expected to link it (older trees have none).
        links.insert(1, ('runtime unit link', unit_dir / lifecycle_service.RUNTIME_UNIT))
    for label, link in links:
        if link.is_symlink() and not link.exists():
            (failures if lifecycle_units._owned_link(link, target) else warnings).append(f'{label} is dangling: {link}')
        elif link.is_symlink() and not lifecycle_units._owned_link(link, target):
            warnings.append(f'{label} points outside this install (left alone): {link}')
        elif not link.is_symlink():
            warnings.append(f'{label} is missing: {link}')
    for name in ra.DATA_PROGRAM_DIRS:
        if (target / f'.{name}.new').exists():
            warnings.append(f'interrupted install left .{name}.new; reinstall or remove it')
    if (target / 'rollback' / 'incoming').exists() or (target / 'rollback' / 'incoming').is_symlink():
        failures.append('rollback/incoming exists: an earlier transition did not finish; ' + lifecycle_base.RECOVER_HINT)
    if (target / 'rollback' / 'swap').exists() or (target / 'rollback' / 'swap').is_symlink():
        failures.append('rollback/swap exists (v1.0.0 leftover): resolve it with the installed release\'s '
                        '`autocontroller rollback --recover` before updating or rolling back')
    aside = target / 'rollback' / 'previous.old'
    if aside.exists() or aside.is_symlink():
        # A leftover aside copy with no swap: the rollback finished, only the old store was not removed.
        # `rollback --recover` deletes it; it changes no program file, so it is a warning.
        warnings.append('rollback/previous.old is left over from an interrupted rollback; '
                        'run `autocontroller rollback --recover` to remove it')
    request = target / 'state' / lifecycle_service.DRAIN_REQUEST
    if os.path.lexists(request):
        # S2: a request counts only while its updater holds lifecycle.lock. Without the lock it is
        # stale: the controller ignores it, and a human must remove it.
        if lifecycle_base._lifecycle_lock_held(target / lifecycle_base.LIFECYCLE_LOCK):
            warnings.append('state/drain.request exists and an operation holds lifecycle.lock: workers are draining')
        else:
            failures.append(f'stale state/drain.request (no operation holds lifecycle.lock): '
                            f'remove it with: rm {request}')
    if (target / 'state' / 'memory' / 'failure').exists():
        warnings.append('memory failure marker recorded (state/memory/failure); memory is blocked')
    warnings.extend(lifecycle_legacy.legacy_request_lines(target))  # #127 V2 2d: pending until the V2 controller's next start
    db_failures, db_warnings = _db_problems(target)
    failures.extend(db_failures)
    warnings.extend(db_warnings)
    reason = storage.transition_pending(target)
    if reason:
        warnings.append(f'transition: awaiting commit/recovery ({reason})')
    return failures, warnings


def _db_problems(target: Path) -> tuple[list[str], list[str]]:
    """controller.db checks for doctor: read-only quick_check and schema gate. Never writes or creates the file."""
    db = target / 'state' / storage.DB_NAME
    if not db.is_file():
        return [], ['controller.db not activated yet']
    try:
        store = storage.Store(db, readonly=True)
    except (storage.StorageError, sqlite3.Error, OSError) as exc:
        return [f'controller.db cannot be opened read-only: {exc}'], []
    try:
        conn = store.read()
        check = conn.execute('PRAGMA quick_check').fetchone()
        version = storage.user_version(conn)
    except sqlite3.Error as exc:
        return [f'controller.db quick_check failed: {exc}'], []
    finally:
        store.close()
    failures = []
    if not (check and check[0] == 'ok'):
        failures.append(f'controller.db quick_check failed: {check[0] if check else "no result"}')
    if version not in storage.SCHEMA_READ_WRITE:
        failures.append(f'controller.db schema {version} is not in this release\'s readable set '
                        f'{list(storage.SCHEMA_READ_WRITE)}')
    warnings = []
    if version < storage.SCHEMA_VERSION:
        # A stopped upgraded install, at any older schema the readers can or cannot read: a warning, never a failure (#301).
        # The controller's next start migrates it.
        warnings.append(f'controller.db pending migration (schema {version}, release schema {storage.SCHEMA_VERSION}): '
                        'run `autocontroller start` to migrate it')
    return failures, warnings


def _agents_status_line(target: Path) -> str:
    """One line for the native roles that have no model, or '' when every role is assigned.

    Read-only, and it never raises: an unreadable managed config or database, or a database still at schema 1
    (the import has not run), says unknown instead of listing every role as unassigned.
    """
    try:
        import management  # lazy: management imports lifecycle at module level
        import agent_roles  # lazy: a tree without agent_roles.py must still load lifecycle (update recovery)
        rows = storage.read_role_models_checked(target / 'state' / storage.DB_NAME)
        _raw, doc = management._read_managed(target)
        if rows is None and lifecycle_projects.database_state(target / 'state' / storage.DB_NAME) == 'pending_migration':
            return 'native agents: unknown (controller.db pending migration; autocontroller start imports the roles)'
        if rows is None:
            return 'native agents: unknown (controller.db is missing, unreadable or not yet upgraded)'
        missing = agent_roles.unassigned_roles(rows, doc)
    except Exception:  # status reports; it never fails on a source it cannot read
        return 'native agents: unknown (the managed config or controller.db could not be read)'
    if not missing:
        return ''
    return (f'native agents without a model: {", ".join(missing)} '
            '(assign with `autocontroller roles set ROLE MODEL`, or set a default "model" in the managed config)')


def status_lines(target: Path, *, active: bool | None, unit: dict | None = None) -> list[str]:
    """Human-readable status. Read-only: takes the service state from the caller.

    `active` is None when the unit state could not be read: the service line then says unknown.
    `unit` is the parsed unit state (or None) for the Engram section; it is never required.
    """
    service = 'unknown' if active is None else ('active' if active else 'not active')
    lines = [f'version: {lifecycle_program.installed_version(target) or "unknown"}',
             f'service: {service}']
    rollback = lifecycle_base._read_json(target / 'rollback' / 'previous' / 'VERSION')
    kept = rollback.get('tag') if isinstance(rollback, dict) else None
    lines.append(f'previous kept for rollback: {kept or "none"}')
    if (target / 'rollback' / 'incoming').exists():
        lines.append('rollback/incoming: present (an earlier transition did not finish; ' + lifecycle_base.RECOVER_HINT + ')')
    reason = storage.transition_pending(target)
    if reason:
        lines.append(f'transition: awaiting commit/recovery ({reason})')
        doc = lifecycle_base._read_json(target / storage.TRANSITION_RECORD)
        if isinstance(doc, dict):
            lines.append(f'transition record: action={doc.get("action")} phase={doc.get("phase")} '
                         f'from={doc.get("from")} to={doc.get("to")}')
    lines.extend(lifecycle_legacy.legacy_request_lines(target))
    lines.extend(lifecycle_projects._db_status_lines(target, lifecycle_projects._disabled_projects(target)))
    agents = _agents_status_line(target)
    if agents:
        lines.append(agents)
    drain = [n for n in (lifecycle_service.DRAIN_REQUEST, lifecycle_service.DRAIN_READY) if (target / 'state' / n).exists()]
    lines.append(f'drain files: {", ".join(drain) or "none"}')
    failure = target / 'state' / 'memory' / 'failure'
    lines.append(f'memory failure marker: {"present" if failure.exists() else "none"}')
    try:
        lines.extend(lifecycle_engram.engram_lines(lifecycle_engram.engram_diagnostics(target, unit=unit)))
    except (OSError, ValueError, TypeError, KeyError):
        lines.append('engram: unknown (diagnostics could not be read)')  # status reports; it never fails
    history = lifecycle_base._read_json(target / 'updates' / 'history.json')
    last = history[-1] if isinstance(history, list) and history else None
    if isinstance(last, dict):
        lines.append(f'last update: {last.get("action")} {last.get("from")} -> {last.get("to")} ({last.get("result")})')
    else:
        lines.append('last update: none recorded')
    return lines


# ---- per-project diagnostics (read-only; issue #135 slice 1) ------------------------------
# One dict per project: the shape the V2 management API will expose; the CLI only renders it.
# Never creates, migrates or writes controller.db, never calls GitHub, AI or OpenCode, never signals a process.
DIAGNOSTICS_SCHEMA = 1


GUARD_ASSESSMENT = {
    'live': 'guard process is running: wrapper activity observed (the state reads the runtime session separately)',
    'not running': 'unresolved execution: pending marker only; not proof of live OpenCode execution, may be stale',
    'unknown': 'unknown: guard process liveness could not be read',
}


def _pending_wait(stamp, now: float, **fields):
    """{until, remaining_seconds, ...} while the epoch ``stamp`` lies in the future; None otherwise."""
    try:
        until = float(stamp)
    except (TypeError, ValueError):
        return None
    if until <= now:
        return None
    return {'until': lifecycle_projects._iso_utc(until), 'remaining_seconds': int(until - now), **fields}


def _next_step(problems: list[str], task, retry_wait, backoff_wait, quota_blocked: bool, recovery,
               pending_request: bool = False, parked=()) -> str:
    """One deterministic action line, from the first matching condition."""
    if problems:
        return NEXT_STEP_BY_PROBLEM.get(problems[0], 'see problems above')
    if pending_request:
        return 'no action: a recovery request is pending; the running controller processes it on its next pass'
    if retry_wait:
        return f'no action: task retry waits until {retry_wait["until"]}'
    if backoff_wait:
        held = f'; parked {"; ".join(parked)}' if parked else ''
        return f'no action: worker backs off until {backoff_wait["until"]}{held}'
    if quota_blocked and task and task.get('phase') in lifecycle_projects.RECOVERY_STATUS_PHASES:
        return 'no action: waiting for the shared AI availability check'
    if recovery:
        return 'no action: a recovery record exists; the controller resumes it on its next pass'
    if task is None and parked:
        return f'no action: parked {"; ".join(parked)}; it resumes when its retry is due and the checkout is clean'
    if task is None:
        return 'no action: no unfinished task; the controller selects work when nothing holds it'
    return 'no action: the controller reconciles the unfinished task on its next pass'


NEXT_STEP_BY_PROBLEM = {
    'controller.db unreadable': 'run autocontroller doctor; the controller remains the authority for state',
    'project disabled with unfinished work': 're-enable it in config.json or remove it with autocontroller remove',
    'pending marker without a live guard process': 'no live guard; the controller reconciles the marker on its next pass, do not release it by hand',
    'pending marker: guard liveness unknown': 'check /proc for the guard pid before acting',
    'unsafe process group recorded': 'the controller clears it once the group is gone; no new task starts until then',
    'memory interrupt pending': 'the controller applies the memory interrupt on its next pass',
    'live drain request': 'wait for the rollback, recover, remove or uninstall to finish; the drain is withdrawn afterwards',
    'malformed recovery request': 'the controller rejects and removes it on its next pass; resubmit with autocontroller recover',
}


def _unavailable(base: dict, problem: str) -> dict:
    """Fill the full diagnostics shape when controller.db is missing, pending a migration or unreadable: every key
    present, evidence unknown.

    ``problem`` is 'not activated yet' (no problem: nothing is activated), 'pending migration' (no problem: a stopped
    upgrade that is not migrated yet, #301) or 'unreadable' (a doctor problem).
    """
    unknown = f'unknown (controller.db {problem})'
    absent = problem == 'not activated yet'
    pending = problem == 'pending migration'
    base.update(
        state='unknown', controller_db=problem,
        problems=[] if absent or pending else ['controller.db unreadable'],
        task=None, execution={'pending': None, 'reason': unknown},
        waiting={'task_retry': None, 'worker_backoff': None, 'shared_ai_quota_blocked': None, 'reason': unknown},
        unsafe_process_group=None, memory_interrupt_pending=None,
        recovery_request={'pending': None, 'request': None, 'latest_result': None},
        progress={'task_started': lifecycle_projects._age(None, 0), 'marker_last_resume': lifecycle_projects._age(None, 0),
                  'marker_checkpointed': lifecycle_projects._age(None, 0), 'marker_settled': lifecycle_projects._age(None, 0),
                  'newest_notice': None, 'reason': unknown},
        recovery=None,
    )
    if pending:  # #301: an upgraded install that has not started yet; not corruption
        base['next_step'] = 'controller.db is pending migration; run `autocontroller start` to migrate it'
    else:
        base['next_step'] = ('no controller.db yet; start autocontroller once to activate it' if absent
                             else NEXT_STEP_BY_PROBLEM['controller.db unreadable'])
    return base


def project_diagnostics(target: Path, project: str, now: float | None = None, *, scrub=str,
                        deadline: float | None = None) -> dict:
    """Read-only structured diagnostics for one configured project. Raises LifecycleError for an unknown project.

    Sources: config.json (enabled flag), controller.db through one read-only Store (task, execution, retries,
    backoff, recovery, notices, runtime, quota). The state reads the runtime's active-session list (read-only, bounded); a guard process is only
    checked through /proc. Unreadable evidence is reported as None or 'unknown', never inferred. Recorded failure text
    (retry and backoff reasons, the newest notice, the recovery result) goes through `scrub` before it is cut.
    """
    now = time.time() if now is None else now
    entry = lifecycle_projects.resolve_project(target, project)
    name = entry['name']
    disabled = not entry.get('enabled', True)
    drain_requested = (target / 'state' / lifecycle_service.DRAIN_REQUEST).exists()
    drain_live = drain_requested and lifecycle_base._lifecycle_lock_held(target / lifecycle_base.LIFECYCLE_LOCK)
    base = {'schema': DIAGNOSTICS_SCHEMA, 'project': {'name': name, 'repo': entry.get('repo'), 'enabled': not disabled},
            'opencode': 'state read from the runtime active-session list (read-only)', 'generated_at': lifecycle_projects._iso_utc(now),
            'drain': {'requested': drain_requested, 'live': drain_live, 'scope': 'install-wide'}}
    store, problem = lifecycle_projects._open_status_store(target / 'state' / storage.DB_NAME)
    if store is None:
        return _unavailable(base, problem)
    try:
        views = lifecycle_projects._project_views(store, name)
        quota_blocked = lifecycle_projects._quota_blocked(store)
        runtime = store.load_runtime(name)
        backoff = store.load_backoff(name)
        notices = store.load_notices(name)
        parked = store.parked_subjects(name)
    except (storage.StorageError, sqlite3.Error, ValueError, TypeError, KeyError):
        return _unavailable(base, 'unreadable')
    finally:
        store.close()
    checkpoint = views['checkpoint'] or None
    task = None if checkpoint is None else {k: checkpoint.get(k) for k in ('kind', 'number', 'url', 'phase', 'pr_number')}
    key = f"{checkpoint.get('kind')}:{checkpoint.get('number')}" if checkpoint else 'selection:0'
    retry = views['retries'].get(key)
    retry_wait = None if retry is None else _pending_wait(retry.get('until'), now, key=key,
                                                          failures=retry.get('failures'),
                                                          reason=scrub(str(retry.get('reason') or ''))[:lifecycle_projects.STATUS_REASON_LIMIT])
    backoff_wait = _pending_wait(backoff.get('until'), now, failures=backoff.get('failures'),
                                 reason=scrub(str(backoff.get('reason') or ''))[:lifecycle_projects.STATUS_REASON_LIMIT])
    marker = views['marker']
    execution = {'pending': False}
    if marker is not None:
        guard = lifecycle_liveness.guard_liveness(marker)
        execution = {'pending': True, 'status': marker.get('status'), 'title': marker.get('title'),
                     'session_id': marker.get('session_id'), 'resume_attempts': marker.get('resume_attempts'),
                     'started': lifecycle_projects._age(marker.get('started'), now), 'last_resume': lifecycle_projects._age(marker.get('last_resume'), now),
                     'guard': guard, 'assessment': GUARD_ASSESSMENT[guard]}
    recovery = views['recovery']
    progress = {'task_started': lifecycle_projects._age(checkpoint.get('started'), now) if checkpoint else lifecycle_projects._age(None, now),
                'marker_last_resume': lifecycle_projects._age(marker.get('last_resume') if marker else None, now),
                'marker_checkpointed': lifecycle_projects._age(marker.get('checkpointed_at') if marker else None, now),
                'marker_settled': lifecycle_projects._age(marker.get('settled_at') if marker else None, now),
                'newest_notice': None}
    if notices:
        newest = max(notices.values(), key=lambda n: float(n.get('at') or 0))
        progress['newest_notice'] = {'message': scrub(str(newest.get('message', '')))[:lifecycle_projects.STATUS_REASON_LIMIT],
                                     **lifecycle_projects._age(newest.get('at'), now)}
    problems = []
    if disabled and (task is not None or marker is not None or parked):
        problems.append('project disabled with unfinished work')
    if marker is not None and execution['guard'] == 'not running':
        problems.append('pending marker without a live guard process')
    if marker is not None and execution['guard'] == 'unknown':
        problems.append('pending marker: guard liveness unknown')
    if runtime.get('unsafe_pgid'):
        problems.append('unsafe process group recorded')
    if runtime.get('memory_interrupt_pending'):
        problems.append('memory interrupt pending')
    if drain_live:
        problems.append('live drain request')

    state_dir = target / 'state'
    request_path, _ = lifecycle_project_recovery.recovery_paths(state_dir, name)
    pending_request = None  # None: no pending request file
    if lifecycle_base._no_symlink_file(request_path) and request_path.exists():
        pending_request = {'pending': True, 'requested': lifecycle_project_recovery._recovery_request_summary(state_dir, name, now)}
    latest_result = lifecycle_project_recovery.read_recovery_result(state_dir, name)
    if latest_result is not None:
        latest_result = {**latest_result, 'message': scrub(str(latest_result.get('message') or ''))}
    recovery_request = {'pending': pending_request is not None,
                        'request': pending_request['requested'] if pending_request else None,
                        'latest_result': latest_result}
    if pending_request is not None and not pending_request['requested']['valid']:
        problems.append('malformed recovery request')
    base.update({
        'state': lifecycle_projects.status_state(views, target, disabled=disabled, quota_blocked=quota_blocked,
                                                 now=now, scrub=scrub, deadline=deadline),
        'recovery_request': recovery_request,
        'controller_db': 'readable', 'task': task,
        'execution': execution,
        'waiting': {'task_retry': retry_wait, 'worker_backoff': backoff_wait,
                    'shared_ai_quota_blocked': bool(quota_blocked and task and task.get('phase') in lifecycle_projects.RECOVERY_STATUS_PHASES)},
        'unsafe_process_group': ({'pgid': runtime.get('unsafe_pgid'), 'boot_id': runtime.get('unsafe_boot_id')}
                                 if runtime.get('unsafe_pgid') else None),
        'memory_interrupt_pending': bool(runtime.get('memory_interrupt_pending')),
        'progress': progress,
        'recovery': None if recovery is None else {'count': recovery.get('count'),
                                                    'fresh_root_due': recovery.get('fresh_root_due'),
                                                    'phase': recovery.get('phase'), 'task': recovery.get('task')},
        'problems': problems,
    })
    parked_lines = []
    for kind, number in sorted(parked):
        key = f'{kind}:{number}'
        reason = scrub(str((views['retries'].get(key) or {}).get('reason') or ''))[:lifecycle_projects.STATUS_REASON_LIMIT]
        parked_lines.append(f'{key} ({reason})' if reason else key)
    base['next_step'] = _next_step(problems, task, retry_wait, backoff_wait, quota_blocked, recovery,
                                   pending_request=pending_request is not None, parked=parked_lines)
    return base
