"""Rollback snapshot and state copy: the snapshot record, the state copy and restore through
state_copy.py, and the commit and abort of the program swap. Does not own the transition record; lifecycle_transition
sequences it under `operation` (update and rollback call it; recover calls the swap helpers directly)."""
from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

import release_artifacts as ra
import storage

import lifecycle_base
import lifecycle_database
import lifecycle_program


# ---- snapshot (rollback store), state copy and swap commit or abort ---------------

SNAPSHOT_RECORD = 'SNAPSHOT.json'


def snapshot(target: Path, dest: Path, program: dict | None = None, state_entries=None):
    """Copy the installed program set into dest, replacing any older snapshot.

    `program` is the set the install was built from (default: this code's own). Files the set
    names but the install lacks are recorded as absent, so a rollback can restore that absence
    instead of refusing. SNAPSHOT.json records the set and the absent names; it is the only
    authority a rollback uses to decide what to restore and what to remove. The release's own
    PROGRAM.json (generated, MANIFEST-covered) is copied unchanged, like VERSION and MANIFEST.sha256.

    `state_entries` (state_copy.plan output) adds the controller state copy as STATE/ inside the
    snapshot. It is written before SNAPSHOT.json, so a snapshot that holds a state copy is never half-written.
    """
    program = program or lifecycle_program.current_program()
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + '.new')
    lifecycle_base._remove(tmp)
    tmp.mkdir(mode=0o700)
    try:
        absent = []
        for name in program['executable'] + program['data'] + program['dirs']:
            src = target / name
            if not (src.exists() or src.is_symlink()):
                absent.append(name)
                continue
            if name in program['dirs']:
                shutil.copytree(src, tmp / name, symlinks=False)
            else:
                lifecycle_base._copy(src, tmp / name, 0o700 if name in program['executable'] else 0o600)
        # The release's own generated files (VERSION, MANIFEST.sha256, PROGRAM.json) are kept unchanged.
        for name in ra.GENERATED_FILES:
            if (target / name).is_file():
                lifecycle_base._copy(target / name, tmp / name, 0o600)
        state = None
        if state_entries is not None:
            sc = _state_copy_module()
            try:
                sc.write_copy(state_entries, tmp / sc.STATE_COPY)
            except sc.StateCopyError as exc:
                raise lifecycle_base.LifecycleError(f'state copy failed: {exc}') from exc
            state = {'state_copy': True, 'state_created_at': int(time.time()),
                     'state_db_schema': lifecycle_database.current_schema_version(target)}
        write_program_record(tmp, program, absent, state)
    except BaseException:
        lifecycle_base._remove(tmp)
        raise
    lifecycle_base._remove(dest)
    os.replace(tmp, dest)


def write_program_record(snap: Path, program: dict, absent, state: dict | None = None) -> None:
    """The one writer of SNAPSHOT.json: the set a snapshot holds, the names it recorded as absent, and whether it
    holds a state copy. A record without the state fields (older snapshots) means no state copy."""
    doc = {'absent': sorted(absent), 'program': {k: list(v) for k, v in program.items()},
           'state_copy': False, 'state_created_at': None, 'state_db_schema': None}
    doc.update(state or {})
    lifecycle_base._write_json(snap / SNAPSHOT_RECORD, doc)


def _state_copy_module():
    """The state_copy module, imported only where a state copy is taken or restored (crash safety).

    It is imported lazily on purpose: a tree whose lifecycle.py is new but whose state_copy.py is missing or stale
    (an interrupted install_program_files) must still run recover's program-file restore. Only a state restore
    needs it, and when it cannot be imported that restore refuses, before any service is started.
    """
    try:
        import state_copy as module
    except ImportError as exc:
        raise lifecycle_base.LifecycleError('state_copy.py is missing or unreadable in this install, so the controller state copy '
                             f'cannot be taken or restored ({exc}); program files were not changed by this step') from exc
    return module


def snapshot_state(snap: Path) -> dict:
    """The state fields of a snapshot's SNAPSHOT.json. Older records have none: state_copy False. Malformed refuses."""
    doc = lifecycle_base._read_json(snap / SNAPSHOT_RECORD)
    if not isinstance(doc, dict):
        raise lifecycle_base.LifecycleError(f'{snap.name} has no readable {SNAPSHOT_RECORD}')
    flag = doc.get('state_copy', False)
    schema = doc.get('state_db_schema')
    if type(flag) is not bool or not (schema is None or type(schema) is int):
        raise lifecycle_base.LifecycleError(f'{snap.name} {SNAPSHOT_RECORD} has malformed state fields; refusing to restore it')
    if flag and not (snap / _state_copy_module().STATE_COPY).is_dir():
        raise lifecycle_base.LifecycleError(f'{snap.name} records a state copy but holds none; refusing to restore it')
    return {'state_copy': flag, 'state_db_schema': schema, 'state_created_at': doc.get('state_created_at')}


def snapshot_program(snap: Path) -> tuple[dict, list[str]]:
    """Read the program set and absent names recorded in a snapshot's SNAPSHOT.json.

    The recorded set is the authority; the snapshot's own release_artifacts.py is not re-imported.
    Unreadable, malformed or unsafe records refuse before anything is restored.
    """
    doc = lifecycle_base._read_json(snap / SNAPSHOT_RECORD)
    if not isinstance(doc, dict) or not isinstance(doc.get('program'), dict) or not isinstance(doc.get('absent'), list):
        raise lifecycle_base.LifecycleError(f'{snap.name} has no readable {SNAPSHOT_RECORD}; refusing to restore it')
    raw = doc['program']
    if set(raw) != {'executable', 'data', 'dirs'} or not all(isinstance(raw[k], list) for k in raw):
        raise lifecycle_base.LifecycleError(f'{snap.name} {SNAPSHOT_RECORD} has a malformed program set')
    program = {k: tuple(lifecycle_program._safe_program_name(n) for n in raw[k]) for k in ('executable', 'data', 'dirs')}
    names = lifecycle_program.program_names(program)
    if len(set(names)) != len(names):
        raise lifecycle_base.LifecycleError(f'{snap.name} {SNAPSHOT_RECORD} repeats a program name')
    absent = [lifecycle_program._safe_program_name(n) for n in doc['absent']]
    if not set(absent) <= set(names):
        raise lifecycle_base.LifecycleError(f'{snap.name} records an absent name outside its program set')
    return program, absent


def _restore_state_hint(previous: Path) -> str:
    """The refusal's pointer to rollback --restore-state, naming whether the previous release kept a state copy."""
    doc = lifecycle_base._read_json(previous / SNAPSHOT_RECORD)
    if isinstance(doc, dict) and doc.get('state_copy') is True:
        return (' (rerun with --restore-state to put the previous release\'s controller state back from its copy; '
                'local work and data since the update are lost)')
    return ' (the previous release kept no controller state copy, so --restore-state cannot apply)'


def _checked_state_copy(target: Path, snap: Path, refusal: str) -> Path | None:
    """The one presence check for a snapshot's state copy (#127 R1, G1), shared by recover and rollback --restore-state.

    Returns None when the snapshot took no copy (state_copy false or absent). A flagged snapshot must hold a complete
    copy whose every listed file is still present, and whose destinations in the install are not behind a symlink:
    otherwise the restore would refuse only after the service was stopped. A missing or incomplete copy refuses, naming
    the copy path, before anything is stopped. An unreadable SNAPSHOT.json or malformed state fields refuse too.
    `refusal` prefixes every message (the command that refused).
    """
    doc = lifecycle_base._read_json(snap / SNAPSHOT_RECORD)
    if not isinstance(doc, dict):
        raise lifecycle_base.LifecycleError(f'{refusal}: {snap.name} has no readable {SNAPSHOT_RECORD}; nothing was stopped or changed')
    flag = doc.get('state_copy', False)
    if type(flag) is not bool:
        raise lifecycle_base.LifecycleError(f'{refusal}: {snap.name} {SNAPSHOT_RECORD} has malformed state fields; nothing was stopped '
                             'or changed')
    if not flag:
        return None
    sc = _state_copy_module()
    copy = snap / sc.STATE_COPY
    try:
        records = sc.read_complete(copy)
        sc.check_copy_files(copy, records)
    except (sc.StateCopyError, OSError) as exc:
        raise lifecycle_base.LifecycleError(f'{refusal}: {snap.name} records a state copy but the copy at {copy} is not complete '
                             f'({exc}); nothing was stopped or changed') from exc
    try:
        sc.check_destinations(target, records)
    except (sc.StateCopyError, OSError) as exc:
        raise lifecycle_base.LifecycleError(f'{refusal}: {snap.name} records a state copy at {copy} that cannot be restored into the '
                             f'install ({exc}); nothing was stopped or changed') from exc
    return copy


def _previous_state_copy(target: Path, previous: Path) -> Path:
    """The previous release's state copy for rollback --restore-state. Refused unless complete; nothing is stopped."""
    refusal = 'rollback --restore-state refused'
    copy = _checked_state_copy(target, previous, refusal)
    if copy is None:
        raise lifecycle_base.LifecycleError(f'{refusal}: the previous release kept no controller state copy; nothing was stopped or '
                             'changed')
    return copy


def _complete_state_copy(target: Path, snap: Path) -> Path | None:
    """The state copy a snapshot holds when it is complete, else None (no copy was taken). A flagged snapshot whose copy
    is missing or incomplete refuses (#127 R1): recover must not discard the copy and leave the state alone, so the
    refusal happens before anything is stopped. Malformed state fields and an unreadable record refuse too."""
    return _checked_state_copy(target, snap, 'recover refused')


# Two-phase swap used by _transition. The pre-swap files go to rollback/incoming; only commit_swap
# (after health passes) moves them to rollback/previous. abort_swap restores incoming.
def commit_swap(target: Path):
    rollback = target / 'rollback'
    lifecycle_base._remove(rollback / 'previous')
    os.replace(rollback / 'incoming', rollback / 'previous')


def _incoming_has_state_copy(target: Path) -> bool:
    """True when rollback/incoming holds a state copy (a snapshot taken by this code). Older snapshots: False."""
    incoming = target / 'rollback' / 'incoming'
    if not (incoming / SNAPSHOT_RECORD).is_file():
        return False
    return bool(snapshot_state(incoming)['state_copy'])


def restore_state_copy(target: Path, copy: Path, failure: str):
    """Put a complete state copy back over the install's state (state_copy.restore). A StateCopyError is re-raised as a
    LifecycleError that starts with `failure`, so the caller's refusal names what failed and what was left."""
    sc = _state_copy_module()
    try:
        sc.restore(target, copy)
    except (sc.StateCopyError, OSError) as exc:
        raise lifecycle_base.LifecycleError(f'{failure} ({exc})') from exc


def restore_state_from_incoming(target: Path, reason: str, action: str):
    """Restore the controller state from the incoming copy, after a failed qualification.

    Refuses (raising) without changing anything when the copy is unreadable or incomplete, or when state_copy cannot
    be imported. The caller then leaves incoming and the record in place for recover, and does not start the service.
    """
    restore_state_copy(target, target / 'rollback' / 'incoming' / _state_copy_module().STATE_COPY,
                       f'failed {action} ({reason}) and its state could not be restored from the copy; the service was '
                       'left stopped and the transition record kept; after fixing the copy, ' + lifecycle_base.RECOVER_HINT)


def abort_swap(target: Path, attempted: dict):
    """Restore incoming, then remove what the failed attempt installed that the restored set does not keep.

    `attempted` is the incoming release's program set, never read back from the install: a copy stopped before
    PROGRAM.json is copied still reports the old set. The names removed are the union of `attempted` and the
    install's own set, minus the restored set, so a name from either side goes. _prune never removes a kept name.
    """
    incoming = target / 'rollback' / 'incoming'
    if not incoming.exists():
        return
    old, absent = snapshot_program(incoming)
    attempted_names = lifecycle_program._union_program(attempted, lifecycle_program.installed_program(target))
    lifecycle_program.install_program_files(incoming, target, old, absent)
    lifecycle_program._prune(target, attempted_names, old)
    # #127 R2: incoming is renamed before it is deleted. A crash mid-deletion then leaves a whole incoming.done, which
    # is not a pending transition: _discard_done removes it at the next update, rollback or recover, under the lock.
    done = target / storage.ROLLBACK_INCOMING_DONE
    lifecycle_base._remove(done)
    os.replace(incoming, done)
    lifecycle_base._remove(done)


def _discard_done(target: Path) -> str:
    """Remove a leftover rollback/incoming.done (#127 R2). Called under lifecycle.lock, before any free-space check or
    refusal that reads the rollback area. The live incoming is never touched here. Returns '' when it is gone, or a
    warning when it could not be deleted: a leftover done directory is not a pending transition, so it never refuses
    the operation (A). The caller appends the warning to its result."""
    try:
        lifecycle_base._remove(target / storage.ROLLBACK_INCOMING_DONE)
    except OSError as exc:
        return (f'\nwarning: rollback/incoming.done could not be deleted ({exc}); delete it by hand')
    return ''
