#!/usr/bin/env python3
"""Installed-controller lifecycle entry points (#158): `update` and `rollback` with their locked bodies
and version gates. Also the public facade: explicit re-exports of the lifecycle_* parts, the only module that callers
(onboarding, management, autonomy-controller, memory, managed_runtime) import. Every part is imported here at import
time, so an update cannot load code from a different release than the one running."""
from __future__ import annotations

import re
import time
from pathlib import Path

import release_policy as releases

# Eager: an update replaces the program files under the running process, so every part loads with this module.
import lifecycle_base
import lifecycle_liveness  # noqa: F401 (eager load, see the comment above)
import lifecycle_database  # noqa: F401 (eager load, see the comment above)
import lifecycle_program
import lifecycle_projects  # noqa: F401 (eager load, see the comment above)
import lifecycle_release
import lifecycle_service
import lifecycle_snapshot
import lifecycle_legacy
import lifecycle_project_recovery  # noqa: F401 (eager load, see the comment above)
import lifecycle_engram  # noqa: F401 (eager load, see the comment above)
import lifecycle_units
import lifecycle_diagnostics  # noqa: F401 (eager load, see the comment above)
import lifecycle_removal  # noqa: F401 (eager load, see the comment above)
import lifecycle_transition

# Explicit facade: the names callers outside the parts use, read from their owning part.
from lifecycle_base import (
    LIFECYCLE_LOCK, LifecycleError, ONBOARDING_LOCK, RECOVER_HINT, _lifecycle_lock_held, confirm, locked, operation,
    refuse_agent, refuse_while_transition_pending,
)
from lifecycle_liveness import STATUS_PROBE_SECONDS, guard_liveness, task_session  # noqa: F401 (management re-exports)
from lifecycle_database import open_current_store, write_role
from lifecycle_program import installed_program, installed_version
from lifecycle_projects import (
    _open_status_store, _project_views, _quota_blocked, canonical_repo, project_state, resolve_project, status_state,
)
from lifecycle_projects import database_state  # noqa: F401 (re-exported: management.status reads the database state through it)
from lifecycle_release import LiveGitHub
from lifecycle_service import (
    DEFAULT_DRAIN_TIMEOUT, RUNTIME_UNIT, WEB_UNIT, _stop_after_drain, _stop_unhealthy, activation_time, controller_lock_held,
    controller_running, needs_stop, process_start_ticks, systemctl, unit_state, verified,
)
from lifecycle_snapshot import SNAPSHOT_RECORD
from lifecycle_legacy import legacy_hold, legacy_request_pending, process_legacy_request
from lifecycle_project_recovery import (
    RECOVERY_POLL_SECONDS, RECOVERY_WAIT_SECONDS, read_recovery_request, read_recovery_result, recovery_paths,
    submit_project_recovery, write_recovery_result,
)
from lifecycle_engram import engram_diagnostics, engram_doctor_failures, engram_expected, engram_lines
from lifecycle_units import APPLY_UNIT, LOADED_UNIT_STATES, ONBOARDING_UNIT, UPDATE_UNIT, tree_units
from lifecycle_diagnostics import diagnose, project_diagnostics, status_lines
from lifecycle_removal import remove, uninstall
from lifecycle_transition import _recorded, read_action_record, recover

__all__ = [
    'APPLY_UNIT', 'DEFAULT_DRAIN_TIMEOUT', 'LIFECYCLE_LOCK', 'LOADED_UNIT_STATES', 'LifecycleError', 'LiveGitHub', 'activation_time',
    'ONBOARDING_LOCK', 'ONBOARDING_UNIT', 'RECOVERY_POLL_SECONDS', 'RECOVERY_WAIT_SECONDS', 'RECOVER_HINT',
    'RESTORE_STATE_CONFIRMATION', 'RUNTIME_UNIT', 'SNAPSHOT_RECORD', 'UPDATE_UNIT', 'V2_FLOOR_TAG', 'WEB_UNIT',
    '_lifecycle_lock_held', '_open_status_store', '_project_views', '_quota_blocked', '_recorded', '_stop_after_drain', '_stop_unhealthy',
    'canonical_repo', 'confirm', 'controller_lock_held', 'controller_running', 'diagnose', 'engram_diagnostics',
    'STATUS_PROBE_SECONDS', 'engram_doctor_failures', 'engram_expected', 'engram_lines', 'engram_pin_gate', 'guard_liveness',
    'installed_program', 'installed_version', 'legacy_hold', 'legacy_request_pending', 'locked', 'needs_stop',
    'open_current_store', 'operation', 'process_legacy_request', 'process_start_ticks', 'project_diagnostics',
    'project_state', 'read_action_record', 'read_recovery_request', 'read_recovery_result', 'recover', 'recovery_paths',
    'status_state',
    'refuse_agent', 'refuse_downgrade', 'refuse_while_transition_pending', 'remove', 'resolve_project', 'rollback',
    'status_lines', 'submit_project_recovery', 'systemctl', 'tree_units', 'uninstall', 'unit_state', 'update',
    'verified', 'write_recovery_result', 'write_role',
]

def refuse_downgrade(target: Path, tag: str):
    """Refuse a release older than the installed one; rollback is the supported way back.

    No VERSION file means a source checkout, which may take any release. A VERSION that
    exists but cannot be parsed is unknown, not absent, so it refuses too (fail closed).
    """
    if not (target / 'VERSION').exists() and not (target / 'VERSION').is_symlink():
        return
    installed = lifecycle_program.installed_version(target)
    if installed is None:
        raise lifecycle_base.LifecycleError('installed VERSION is unreadable; refusing to update until it is inspected')
    current = releases.version(installed)
    wanted = releases.version(tag)
    if current is None:
        raise lifecycle_base.LifecycleError(f'installed VERSION tag {installed!r} is not vX.Y.Z; refusing to update until it is inspected')
    if wanted is None:
        raise lifecycle_base.LifecycleError(f'{tag} is not a stable vX.Y.Z release')
    if wanted < current:
        raise lifecycle_base.LifecycleError(f'downgrade refused: {tag} is older than installed {installed}; '
                             'use `autocontroller rollback` to return to the previous release')


def _engram_version_tuple(tag):
    """(major, minor, patch) of an Engram tag 'vX.Y.Z', or None when it is not that form."""
    if not isinstance(tag, str) or not re.fullmatch(r'v\d+\.\d+\.\d+', tag):
        return None
    return tuple(map(int, tag[1:].split('.')))


def engram_pin_gate(target: Path, stage_src: Path, tag: str):
    """#127 V2 item 4: refuse before any stop when the active Engram is newer than the target release's pin.

    The active generation is state/memory/active.json (its `version`); the target pin is the STAGED release's
    runtime.lock.json. Both are read as plain JSON, nothing is imported or run. No active.json (a fresh or
    never-started install) is not a conflict. An unreadable active.json or lock refuses, fail closed: the
    installed Engram cannot be compared with the pin it would be replaced by.
    """
    active_path = target / 'state' / 'memory' / 'active.json'
    if not lifecycle_base._present(active_path):
        return
    active_doc = lifecycle_base._read_json(active_path)
    active_tag = active_doc.get('version') if isinstance(active_doc, dict) else None
    active = _engram_version_tuple(active_tag)
    if active is None:
        raise lifecycle_base.LifecycleError(f'state/memory/active.json names no readable Engram version ({active_tag!r}); '
                             'refusing to update until it is inspected')
    lock = lifecycle_base._read_json(stage_src / lifecycle_release.RUNTIME_LOCK) if lifecycle_base._present(stage_src / lifecycle_release.RUNTIME_LOCK) else None
    try:
        pinned_tag = lock['components']['engram']['tag']
    except (KeyError, TypeError):
        pinned_tag = None
    pin = _engram_version_tuple(pinned_tag)
    if pin is None:
        raise lifecycle_base.LifecycleError(f'{tag} runtime.lock.json has no readable Engram pin; refusing to update')
    if active > pin:
        raise lifecycle_base.LifecycleError(f'Engram {active_tag} is active but {tag} pins Engram {pinned_tag}; '
                             'the update would downgrade Engram, which the state may not read. Update to a '
                             'release that pins Engram >= ' + active_tag + ' instead')


def _rollback_engram_gate(target: Path, previous: Path, tag: str | None):
    """#127 R9: rollback without --restore-state keeps the active Engram, so the kept release must pin an Engram at least
    that new. The active generation is state/memory/active.json; the pin is the kept release's runtime.lock.json.
    No active.json is not a conflict. No runtime.lock.json (a release without a lock) is skipped. A lock that is present
    but unreadable, or names no Engram pin, refuses. Messages say rollback and suggest --restore-state only when the
    kept release has a state copy. Reads only, before any stop."""
    active_path = target / 'state' / 'memory' / 'active.json'
    if not lifecycle_base._present(active_path):
        return
    active_doc = lifecycle_base._read_json(active_path)
    active_tag = active_doc.get('version') if isinstance(active_doc, dict) else None
    active = _engram_version_tuple(active_tag)
    if active is None:
        raise lifecycle_base.LifecycleError(f'rollback refused: state/memory/active.json names no readable Engram version '
                             f'({active_tag!r}); nothing was stopped or changed')
    lock_path = previous / lifecycle_release.RUNTIME_LOCK
    if not lifecycle_base._present(lock_path):
        return
    lock = lifecycle_base._read_json(lock_path)
    try:
        pinned_tag = lock['components']['engram']['tag'] if isinstance(lock, dict) else None
    except (KeyError, TypeError):
        pinned_tag = None
    pin = _engram_version_tuple(pinned_tag)
    if pin is None:
        raise lifecycle_base.LifecycleError(f'rollback refused: the kept release {tag or "unknown"} has an unreadable runtime.lock.json '
                             f'(no Engram pin); nothing was stopped or changed')
    if active > pin:
        snap = lifecycle_base._read_json(previous / lifecycle_snapshot.SNAPSHOT_RECORD)
        hint = ''
        if isinstance(snap, dict) and snap.get('state_copy') is True:
            hint = ('; rerun with --restore-state to put that release\'s controller state back from its copy '
                    '(local work and data since the update are lost)')
        raise lifecycle_base.LifecycleError(f'rollback refused: Engram {active_tag} is active but the kept release {tag or "unknown"} '
                             f'pins Engram {pinned_tag}; the state may not be readable by that release; nothing was '
                             f'stopped or changed{hint}')


def _is_v2(tag: str | None) -> bool:
    """True for a V2 release tag (>= v2.0.0). The floor is enforced for every V2 target."""
    parsed = releases.version(tag)
    return parsed is not None and parsed >= (2, 0, 0)


def _refuse_below_v2_floor(target: Path, tag: str):
    """#127 V2: an installed release older than V2_FLOOR_TAG cannot take a V2 update; it must go through v1.1.x.

    Fail closed: when the target is V2 and the installed VERSION is missing or unreadable, the installed release cannot
    be established, so the update is refused (treated as pre-V2). For a v1.x target a missing VERSION is a source
    checkout that refuse_downgrade already decided, and is not refused here. Runs before any stop.
    """
    has_version = (target / 'VERSION').exists() or (target / 'VERSION').is_symlink()
    if not has_version and not _is_v2(tag):
        return
    installed = lifecycle_program.installed_version(target)
    current = releases.version(installed) if installed else None
    if current is None:
        raise lifecycle_base.LifecycleError('installed VERSION is unreadable; refusing to update until it is inspected')
    if current < releases.version(V2_FLOOR_TAG):
        raise lifecycle_base.LifecycleError(f'installed {installed} is older than {V2_FLOOR_TAG}; update to v1.1.x first '
                             f'(then to {tag})')


V2_FLOOR_TAG = 'v1.1.0'  # #127 V2: the first release that can take a V2 update; v1.0.x must go through v1.1.x first


def update(target: Path, repo: str, *, gh, tag: str | None = None, yes: bool = False, environ,
           ask=input, health_seconds: int = 30,
           check=None, sleep=time.sleep, clock=time.monotonic, ready_timeout: float = lifecycle_service.DEFAULT_READY_TIMEOUT,
           runtime_download=None, web_venv=lifecycle_release.provision_web_venv, unit_dir: Path | None = None,
           enforce_v2_floor: bool = False, retire_legacy_sessions: bool = False,
           record: bool = False) -> str:
    """Update target to a release. The service is stopped at once, with no drain (#338): a running session is
    interrupted, its checkpoint is kept, and the task is recovered by the new controller after the restart.
    `enforce_v2_floor` (the CLI's `update --install-root`) refuses an installed release
    older than V2_FLOOR_TAG before anything is stopped; the library default keeps the existing behaviour.

    #127 V2 2d: when the installed release predates V2 and a pending marker belongs to a V1.1 session, the update
    refuses before anything is stopped unless `retire_legacy_sessions` is set. With it, the affected projects are
    written into the transition (see _transition) and the V2 controller retires those markers at its first start."""
    lifecycle_base.refuse_agent(environ, 'update')
    lifecycle_base.refuse_checkout(target, 'update')
    lifecycle_base.confirm(('Update AutoController from the latest release' if tag is None else f'Update AutoController to {tag}')
            + (f'. {lifecycle_legacy.LEGACY_RETIRE_CONFIRMATION}' if retire_legacy_sessions else ''),
            yes=yes, ask=ask)
    with lifecycle_base.operation(target):
        if not record:
            return _update_locked(target, repo, gh=gh, tag=tag,
                                  health_seconds=health_seconds, check=check, sleep=sleep, clock=clock,
                                  ready_timeout=ready_timeout, runtime_download=runtime_download,
                                  web_venv=web_venv, unit_dir=unit_dir, enforce_v2_floor=enforce_v2_floor,
                                  retire_legacy_sessions=retire_legacy_sessions)
        return lifecycle_transition._recorded(target, 'update', tag, lambda: _update_locked(
            target, repo, gh=gh, tag=tag, health_seconds=health_seconds,
            check=check, sleep=sleep, clock=clock, ready_timeout=ready_timeout, runtime_download=runtime_download,
            web_venv=web_venv, unit_dir=unit_dir, enforce_v2_floor=enforce_v2_floor,
            retire_legacy_sessions=retire_legacy_sessions))


def _update_locked(target: Path, repo: str, *, gh, tag, health_seconds, check, sleep, clock,
                   ready_timeout, runtime_download, web_venv, unit_dir, enforce_v2_floor, retire_legacy_sessions) -> str:
    """The update under lifecycle.lock (taken by update). Returns the result line."""
    lifecycle_transition.check_history(target)
    done_note = lifecycle_snapshot._discard_done(target)
    lifecycle_transition.ensure_no_incoming(target)
    lifecycle_transition.ensure_no_swap(target)
    lifecycle_transition.ensure_no_record(target)
    staging = lifecycle_release.fresh_staging(target)
    stage = lifecycle_release.stage_release(gh, repo, staging, tag)
    before = lifecycle_program.installed_version(target)
    try:
        refuse_downgrade(target, stage['tag'])
        # #127 V2 item 4: the floor applies whenever the incoming release is V2, whichever CLI form is used. A
        # v1.x target keeps the library default, so the v1.0.0 -> v1.1.0 path still works.
        if enforce_v2_floor or _is_v2(stage['tag']):
            _refuse_below_v2_floor(target, stage['tag'])
        if before != stage['tag']:  # an identical release is a no-op below, never a pin conflict
            lifecycle_legacy._refuse_unusable_legacy_request(target, before)
            engram_pin_gate(target, stage['src'], stage['tag'])  # every update, before any stop (item 4)
    except lifecycle_base.LifecycleError:
        lifecycle_base._remove(staging)
        raise
    if before == stage['tag']:
        lifecycle_base._remove(staging)
        return f'already at {before}; nothing to do{done_note}'
    # The new release's own list decides what is installed; read and validated before any stop.
    try:
        new_program = lifecycle_program.program_set(stage['src'])
        # Runtime packages and the web venv are provisioned before any stop or program swap: a failure
        # changes nothing (NB2 gives the web venv the same failure semantics as the runtime packages).
        lifecycle_release.install_runtime_packages(target, stage, repo, gh, runtime_download)
        web_venv(target, stage)
    except lifecycle_base.LifecycleError:
        lifecycle_base._remove(staging)
        raise
    try:
        legacy = lifecycle_legacy._legacy_retirement_plan(target, before, stage['tag'], retire_legacy_sessions)
        warnings = lifecycle_transition._transition(target, 'update', stage['src'], new_program, from_tag=before, to_tag=stage['tag'],
                               drain_timeout=None, health_seconds=health_seconds, check=check,
                               sleep=sleep, clock=clock, ready_timeout=ready_timeout, unit_dir=unit_dir,
                               legacy_retire=legacy)
    finally:
        lifecycle_base._remove(staging)
    # After the committed transition: the units this release added are enabled. Their failures are warnings only,
    # because the controller update is complete.
    link_notes = ''.join(f'\nwarning: {w}' for w in (warnings or []))
    # #127 V2 2d item 3: `--yes` skips the confirmation, so the result itself must say what was not migrated.
    retired_note = (f'\nlegacy V1.1 session(s) retired for {", ".join(c["name"] for c in legacy)}: their personal '
                    'OpenCode session history is NOT migrated; the flag confirmed those sessions are stopped (one '
                    'left running could work on the same checkout); each task restarts in a new managed session '
                    'from its checkpoint' if legacy else '')
    migration_note = _v2_migration_note() if lifecycle_legacy._is_pre_v2(before) and _is_v2(stage['tag']) else ''
    return (f'updated {before or "unknown"} -> {stage["tag"]}{link_notes}{retired_note}{migration_note}'
            + lifecycle_units._web_restart_note(target) + done_note)


def _v2_migration_note() -> str:
    """#127 slice 2 step 3: what a v1.x -> V2 update keeps, converts and does not migrate. Printed on every such
    update, with or without --retire-legacy-sessions. It never claims the OMO import succeeded: the import runs at
    the first start and is skipped when its file is unreadable or a role is invalid. Read-only text."""
    return ('\nmigration to V2 (see docs/MIGRATION.md):'
            '\n  kept: projects, settings, checkpoints and memory.'
            '\n  role models and variants are imported from the OMO Slim config at the first start when that file is '
            'readable; a role whose model is not valid is skipped.'
            '\n  NOT migrated: provider sign-in, personal MCP servers and OpenCode session history.'
            '\n  your personal OpenCode and OMO configuration was not changed.'
            '\n  set up the web service with the one-time token in state/web/setup-token (its path only; the value is '
            'never printed here).'
            '\n  check the result with `autocontroller status`; it lists native roles that still have no model.')


RESTORE_STATE_CONFIRMATION = ('Roll back to the previous release and put back its controller state: local work and data '
                              'since the update (controller DB, memory, managed session history, config) is lost; '
                              'GitHub-side effects are not undone; web login is never restored')


def rollback(target: Path, *, yes: bool = False, environ, ask=input, drain_timeout: float = lifecycle_service.DEFAULT_DRAIN_TIMEOUT,
             health_seconds: int = 30, check=None, sleep=time.sleep, clock=time.monotonic,
             ready_timeout: float = lifecycle_service.DEFAULT_READY_TIMEOUT, unit_dir: Path | None = None,
             restore_state: bool = False, record: bool = False) -> str:
    """Roll back to the kept previous release.

    A previous release that reads the current controller.db is a program swap only: the current state is kept, and a
    copy of it is taken into incoming as for an update. A previous release that cannot read it is refused before any
    stop, unless `restore_state` (rollback --restore-state) puts the previous release's own state copy back with its
    program files. That copy is the only state a rollback can restore, and it loses everything since the update.
    """
    lifecycle_base.refuse_agent(environ, 'rollback')
    lifecycle_base.refuse_checkout(target, 'rollback')
    lifecycle_base.confirm('Roll back AutoController to the previous installed release' if not restore_state
            else RESTORE_STATE_CONFIRMATION, yes=yes, ask=ask)
    previous = target / 'rollback' / 'previous'
    if not previous.is_dir():
        raise lifecycle_base.LifecycleError('no previous release is kept; nothing to roll back to')
    with lifecycle_base.operation(target):
        if not record:
            return _rollback_locked(target, previous, drain_timeout=drain_timeout,
                                    health_seconds=health_seconds, check=check, sleep=sleep, clock=clock,
                                    ready_timeout=ready_timeout, unit_dir=unit_dir, restore_state=restore_state)
        return lifecycle_transition._recorded(target, 'rollback', lifecycle_program.installed_version(previous), lambda: _rollback_locked(
            target, previous, drain_timeout=drain_timeout, health_seconds=health_seconds, check=check,
            sleep=sleep, clock=clock, ready_timeout=ready_timeout, unit_dir=unit_dir, restore_state=restore_state))


def _rollback_locked(target: Path, previous: Path, *, drain_timeout, health_seconds, check, sleep, clock,
                     ready_timeout, unit_dir, restore_state) -> str:
    """The rollback under lifecycle.lock (taken by rollback). Returns the result line."""
    lifecycle_transition.check_history(target)
    done_note = lifecycle_snapshot._discard_done(target)
    lifecycle_transition.ensure_no_swap(target)
    before = lifecycle_program.installed_version(target)
    target_version = lifecycle_base._read_json(previous / 'VERSION')
    target_tag = target_version.get('tag') if isinstance(target_version, dict) else None
    # Every read that can refuse happens before the service is stopped.
    prev_program, prev_absent = lifecycle_snapshot.snapshot_program(previous)
    state_source = None
    if restore_state:
        state_source = lifecycle_snapshot._previous_state_copy(target, previous)
    else:
        # #127 R9: without --restore-state the state stays as it is, so the kept release must still read the active
        # Engram. Refused before any stop.
        _rollback_engram_gate(target, previous, target_tag)
    # #127 V2 2d: a leftover request is removed in _transition when a rollback to a release older than V2 commits, so a
    # refused or failed rollback keeps it (item 6), and so does a rollback to another V2 release.
    warnings = lifecycle_transition._transition(target, 'rollback', previous, prev_program, source_absent=prev_absent,
                           from_tag=before, to_tag=target_tag, drain_timeout=drain_timeout,
                           health_seconds=health_seconds, check=check, sleep=sleep, clock=clock,
                           ready_timeout=ready_timeout, unit_dir=unit_dir, state_source=state_source)
    return (f'rolled back {before or "unknown"} -> {target_tag or "unknown"}'
            + ''.join(f'\nwarning: {w}' for w in (warnings or [])) + lifecycle_units._web_restart_note(target) + done_note)
