#!/usr/bin/env python3
"""Installed-controller lifecycle primitives: agent guard, locks, program-file swap.

Safety invariants (logical guards, not a sandbox):
- Controller-spawned agent sessions carry AUTONOMY_* markers. Refuse lifecycle
  changes while any is present so an agent cannot upgrade or remove its controller.
- Only names in a validated program set (the release's PROGRAM.json, a snapshot record, or the
  installed tree's own lists) are ever written or removed.
- Writes are staged next to the destination and atomically replaced.
"""
from __future__ import annotations

import ast
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import ai_quota
import release_artifacts as ra
import release_policy as releases
import sqlite3

import storage

ROOT = Path(__file__).resolve().parent
AGENT_ENV_PREFIX = 'AUTONOMY_'
AGENT_ENV_NAMES = ('AUTOCONTROLLER_LEARNING_INSTRUCTIONS',)
LIFECYCLE_LOCK = 'lifecycle.lock'
ONBOARDING_LOCK = 'onboarding.lock'


class LifecycleError(Exception):
    """One clear refusal line; the CLI exits nonzero."""


# OPENCODE_SESSION_ID is set in every OpenCode session, including ones an agent runs in, so its
# presence refuses even without an AUTONOMY_* marker. Operators run these commands from a plain
# terminal (no OpenCode session), never from inside one.
AGENT_SESSION_VAR = 'OPENCODE_SESSION_ID'


def agent_markers(environ) -> list[str]:
    names = [k for k in environ if k.startswith(AGENT_ENV_PREFIX) or k in AGENT_ENV_NAMES]
    if AGENT_SESSION_VAR in environ:
        names.append(AGENT_SESSION_VAR)
    return sorted(names)


NO_DATABASE_YET = 'no controller.db yet; run autocontroller once to activate it'


def _create_fresh_database(target: Path) -> None:
    """Build controller.db for a fresh install from the web or CLI, before the controller's first start (#126 B1).

    Uses the controller's activation build (storage.activate: the same atomic publish and integrity checks, origin
    'fresh'). The one-time OMO role import is skipped: the roles are set explicitly here. Refuses, with the reason, when
    a database is not what a fresh install looks like: legacy v1 JSON state (the controller must import it), WAL/SHM
    leftovers, or a pending update/rollback. Takes lifecycle.lock exclusively and never waits for it.
    """
    state = target / 'state'
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Take lifecycle.lock first and run every check under it: an updater or rollback cannot start between a check and
    # the build. The lock is taken without waiting; the checks use lock_held_by_caller because this process holds it.
    with locked(target / LIFECYCLE_LOCK, blocking=False):
        if (state / storage.DB_NAME).exists():
            return  # another writer published it before this one took the lock
        if storage._legacy_present(state):
            raise LifecycleError(NO_DATABASE_YET)
        pending = storage.transition_pending(target, lock_held_by_caller=True)
        if pending is not None:
            raise LifecycleError(f'controller.db cannot be created while {pending}; retry after it finishes')
        if (state / (storage.DB_NAME + '-wal')).exists() or (state / (storage.DB_NAME + '-shm')).exists():
            raise LifecycleError('controller.db-wal/-shm exist without controller.db; start autocontroller to recover')
        config = _fresh_config(target)
        try:
            built = storage.activate(state, config, install_root=target, lock_held_by_caller=True)
        except storage.StorageError as exc:
            raise LifecycleError(f'controller.db could not be created: {exc}') from exc
        if built is not None:
            # Same as the controller's activation: register the config projects after the build. activate imports only
            # legacy JSON, so a fresh build has no config project rows yet. A failure is a refusal, not a traceback.
            store = storage.Store(state / storage.DB_NAME)
            try:
                with store.write() as tx:
                    storage.sync_projects(tx, config)
            except storage.StorageError as exc:
                raise LifecycleError(f'controller.db was created but its projects could not be registered: {exc}') from exc
            finally:
                store.close()


def _fresh_config(target: Path) -> dict:
    """The config.json the controller would load (a JSON object), or {} when the file is absent. Refuses otherwise."""
    config_path = target / 'config.json'
    if not config_path.is_file() or config_path.is_symlink():
        return {}
    try:
        config = json.loads(config_path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise LifecycleError(f'config.json cannot be read: {exc.__class__.__name__}') from exc
    if not isinstance(config, dict):
        raise LifecycleError('config.json must contain a JSON object')
    return config


def refuse_while_transition_pending(target: Path, what: str):
    """#127 R4: refuse a settings or database write while a version transition is pending (the one shared check).

    storage.transition_pending is the reason source: a rollback/incoming or an updates/transition.json means the
    install is mid-transition, and a write now would race the state copy or its restore. A leftover incoming.done is
    not pending. Raises LifecycleError naming the pending reason and the recover command. Reads only."""
    reason = storage.transition_pending(target)
    if reason and not reason.startswith('lifecycle.lock'):
        # The lock case is refused by each caller's own lock check (with its own wording); this check is the transition.
        raise LifecycleError(f'{what} cannot be changed now: {reason}; ' + RECOVER_HINT)


def open_current_store(target: Path, *, what: str = 'roles') -> storage.Store:
    """The one schema gate for controller.db writes made from this checkout (roles, the model catalog). Never upgrades:
    only the controller's locked activation does. A missing database is created here for a fresh install (see
    _create_fresh_database); a schema other than the release's is refused with the user-facing message. The caller owns
    the returned store and closes it. Refuses while lifecycle.lock is held (an update, rollback, recover, uninstall or
    remove is changing the install): a write made then would race the transition's state copy or restore (decision 1)."""
    if _lifecycle_lock_held(target / LIFECYCLE_LOCK):
        raise LifecycleError(f'{what} cannot be changed now: lifecycle.lock is held by an update, rollback or '
                             'uninstall; retry later')
    refuse_while_transition_pending(target, what)
    db = target / 'state' / storage.DB_NAME
    if not db.exists():
        _create_fresh_database(target)
    found = current_schema_version(target)
    if found is None:
        raise LifecycleError(NO_DATABASE_YET)
    if found > storage.SCHEMA_VERSION:
        raise LifecycleError(f'controller.db is at schema {found}; this release supports {storage.SCHEMA_VERSION}')
    if found < storage.SCHEMA_VERSION:
        raise LifecycleError(f'controller.db is at schema {found}, not {storage.SCHEMA_VERSION}; '
                             f'start autocontroller once to upgrade it before changing {what}')
    return storage.Store(db)


def write_role(target: Path, role: str, model, variant=None, check=None) -> None:
    """The single role write gate, shared by `autocontroller roles` and the web API. model None clears the role.

    Creates a missing database for a fresh install (see _create_fresh_database). Refuses a schema other than the
    release's: it never upgrades here, since only the controller's locked activation upgrades it and imports the OMO
    roles (issue #118). Also refuses an unknown role or a malformed model/variant.
    check(tx), when given, runs inside the same write transaction before the row is set. A ValueError it raises refuses
    the write as LifecycleError; any other exception it raises (e.g. a ProviderRefusal) also rolls the transaction back
    and propagates unchanged to the caller.
    Raises LifecycleError with the user-facing message. Callers own the agent-session refusal (refuse_agent).
    """
    import native_agents
    if role not in native_agents.ROLES:
        raise LifecycleError(f'unknown role {role!r}')
    store = open_current_store(target)
    try:
        with store.write() as tx:
            try:
                if check is not None:
                    check(tx)
                tx.set_role_model(role, model, variant)
            except ValueError as exc:
                raise LifecycleError(str(exc)) from exc
    finally:
        store.close()


def refuse_agent(environ, action: str):
    markers = agent_markers(environ)
    if markers:
        raise LifecycleError(f'{action} refused inside an agent session ({", ".join(markers)} set); '
                             'run it from a normal terminal, not inside an OpenCode session')


def confirm(action: str, *, yes: bool, ask=input):
    """Interactive confirmation; --yes skips it. Anything but y/yes cancels with no change."""
    if yes:
        return
    try:
        answer = ask(f'{action}? [y/N] ')
    except EOFError:  # no terminal input: never assume consent
        answer = ''
    if answer.strip().lower() not in ('y', 'yes'):
        raise LifecycleError(f'{action} cancelled; nothing changed')


@contextmanager
def locked(path: Path, *, blocking: bool):
    """flock on a sidecar file. Non-blocking callers fail at once if another operation holds it."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open('a') as handle:
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        try:
            fcntl.flock(handle, flags)
        except BlockingIOError as exc:
            raise LifecycleError(f'{path.name} is held by another operation; retry later') from exc
        yield


def _copy(source: Path, dest: Path, mode: int):
    tmp = dest.with_name(f'.{dest.name}.tmp')
    shutil.copyfile(source, tmp)
    os.chmod(tmp, mode)
    os.replace(tmp, dest)


def _remove(path: Path):
    if path.is_dir() and not path.is_symlink():
        storage.remove_tree(path)
    else:
        path.unlink(missing_ok=True)


def refuse_checkout(target: Path, action: str):
    """Refuse update, rollback or uninstall when the target is a git working tree (install.sh run in place).

    A checkout keeps its own web/ sources and node_modules beside the program files. Those operations replace or
    remove the whole declared program dirs, so on a checkout they would delete or overwrite the source tree.
    Refused before the confirmation and before any stop; a release install goes to its own install root.
    """
    if _present(target / '.git'):
        raise LifecycleError(f'{action} refused: {target} is a git checkout (.git is present), and {action} replaces '
                             'the program dirs including web/. Install a release into a separate install root with '
                             'install.sh, then run it there; nothing was changed')


# ---- program sets ------------------------------------------------------------------
# A tree's program set comes from its OWN PROGRAM.json (or, for a source install without one, its own
# release_artifacts.py lists), and a snapshot's from its SNAPSHOT.json; never the running code's.
# An update installs exactly what the verified release declares; a rollback restores exactly
# the set its snapshot held (names a newer release added are removed, dropped ones restored).
# 'runtime' is the managed pinned-package directory (OpenCode, Engram, ast-grep) (installed by `managed_runtime.py runtime install`),
# not a program file: a release must never declare it.
PROTECTED_NAMES = frozenset({'config.json', 'state', 'updates', 'rollback', 'runtime', 'VERSION', 'MANIFEST.sha256',
                             'PROGRAM.json', 'SNAPSHOT.json', LIFECYCLE_LOCK, ONBOARDING_LOCK})


def current_program() -> dict:
    return {'executable': tuple(ra.EXECUTABLE_PROGRAM_FILES), 'data': tuple(ra.DATA_PROGRAM_FILES),
            'dirs': tuple(ra.DATA_PROGRAM_DIRS)}


def program_names(program: dict) -> list[str]:
    return [*program['executable'], *program['data'], *program['dirs']]


def _safe_program_name(value) -> str:
    """A plain single path component: no absolute, backslash, empty or traversal part, no '/', not a protected name.

    N6: a program name is one entry directly in the tree, never a nested path, so '/' is refused outright.
    """
    if not isinstance(value, str) or not value or '\\' in value or '/' in value or value.startswith('/'):
        raise LifecycleError(f'release declares an unsafe program name: {value!r}')
    if any(part in ('', '.', '..') for part in value.split('/')):
        raise LifecycleError(f'release declares an unsafe program name: {value!r}')
    if value.split('/')[0] in PROTECTED_NAMES:
        raise LifecycleError(f'release declares a protected name: {value}')
    return value


PROGRAM_JSON_SCHEMAS = (1, 2)  # 1: v1.0.0 to v1.1.1 releases; 2: V2 releases (same three lists)


def _program_from_release_json(doc, origin: str) -> dict:
    """Validate a release's PROGRAM.json document (schema 1 or 2, three lists) into a program set."""
    if (not isinstance(doc, dict) or doc.get('schema') not in PROGRAM_JSON_SCHEMAS
            or set(doc) != {'schema', 'executable', 'data', 'dirs'}):
        raise LifecycleError(f'{origin} PROGRAM.json is not schema 1 or 2 with exactly executable/data/dirs')
    for kind in ('executable', 'data', 'dirs'):
        if not isinstance(doc[kind], list):
            raise LifecycleError(f'{origin} PROGRAM.json {kind} is not a list')
    return {kind: tuple(_safe_program_name(n) for n in doc[kind]) for kind in ('executable', 'data', 'dirs')}


def _program_from_lists(lists: dict) -> dict:
    """Validate the three program lists parsed from a source file (never from an imported module)."""
    return {kind: tuple(_safe_program_name(n) for n in lists[key]) for key, kind in ra.PROGRAM_KINDS.items()}


def _check_program(program: dict, origin: str) -> dict:
    names = program_names(program)
    if len(set(names)) != len(names):
        raise LifecycleError(f'{origin} program lists repeat a name')
    if 'release_artifacts.py' not in program['executable']:
        raise LifecycleError(f'{origin} program lists must include release_artifacts.py')
    return program


def _read_program_json(path: Path, origin: str) -> dict:
    """Read and validate an existing regular PROGRAM.json (already checked by the caller) into a program set.

    Read with json; nothing is imported or executed. `origin` ('release' or 'installed') labels every refusal.
    """
    try:
        doc = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise LifecycleError(f'{origin} PROGRAM.json is unreadable: {type(exc).__name__}') from exc
    return _check_program(_program_from_release_json(doc, origin), origin)


def staged_program(tree: Path) -> dict:
    """N6: the program set of a STAGED (incoming) release: its PROGRAM.json is required and must be valid.

    Read with json from the verified tree. No code is imported or executed. Refuses if missing or invalid.
    """
    path = tree / 'PROGRAM.json'
    if path.is_symlink() or not path.is_file():
        raise LifecycleError('release has no PROGRAM.json; refusing it')
    return _read_program_json(path, 'release')


def installed_program(tree: Path) -> dict:
    """N6 hybrid rule for the INSTALLED tree (the code already running as this user).

    Use PROGRAM.json if present. Otherwise parse the installed release_artifacts.py with ast (literal lists
    only; nothing is imported or executed). If neither gives a valid set, refuse. Presence of the declared
    files is not checked here; program_set does that for an incoming release.
    """
    path = tree / 'PROGRAM.json'
    if path.exists() or path.is_symlink():
        if path.is_symlink() or not path.is_file():
            raise LifecycleError('installed PROGRAM.json is not a regular file; refusing')
        return _read_program_json(path, 'installed')
    source = tree / 'release_artifacts.py'
    if source.is_symlink() or not source.is_file():
        raise LifecycleError('installed tree has no PROGRAM.json and no release_artifacts.py; refusing')
    try:
        lists = ra.program_lists_from_source(source.read_bytes(), source.name)
    except (OSError, ValueError) as exc:
        raise LifecycleError(f'cannot read program lists from the installed {source.name}: {exc}') from exc
    return _check_program(_program_from_lists(lists), 'installed')


def program_set(tree: Path) -> dict:
    """The program set of an incoming (staged) release, plus its presence checks.

    The release must carry a valid PROGRAM.json (staged_program). Every declared name must be present in
    the tree (files as regular files, directories as real directories). Anything else refuses before any
    change is made. The installed tree uses installed_program directly and has no presence requirement.
    """
    program = staged_program(tree)
    for name in program['executable'] + program['data']:
        if (tree / name).is_symlink() or not (tree / name).is_file():
            raise LifecycleError(f'release is missing program file: {name}')
    for name in program['dirs']:
        if (tree / name).is_symlink() or not (tree / name).is_dir():
            raise LifecycleError(f'release is missing program directory: {name}')
    return program


def install_program_files(source: Path, target: Path, program: dict | None = None, absent=()):
    """Copy the program set (default: this code's own) from source into target with install.sh's modes.

    Names in `absent` (recorded as missing by a snapshot) are removed from target instead of copied.
    Generated VERSION/MANIFEST.sha256 follow the source: copied when present, removed when
    absent, so a source checkout never keeps a stale release version.
    """
    program = program or current_program()
    absent = set(absent)
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in program['executable']:
        if name in absent:
            _remove(target / name)
        else:
            _copy(source / name, target / name, 0o700)
    for name in program['data']:
        if name in absent:
            _remove(target / name)
        else:
            _copy(source / name, target / name, 0o600)
    # Generated files (VERSION, MANIFEST.sha256, PROGRAM.json) follow the source byte-for-byte.
    for name in ra.GENERATED_FILES:
        if (source / name).is_file():
            _copy(source / name, target / name, 0o600)
        else:
            (target / name).unlink(missing_ok=True)
    for name in program['dirs']:
        if name in absent:
            _remove(target / name)
            continue
        staged = target / f'.{name}.new'
        if staged.exists() or staged.is_symlink():
            _remove(staged)
        shutil.copytree(source / name, staged, symlinks=False)
        if (target / name).exists() or (target / name).is_symlink():
            _remove(target / name)
        os.replace(staged, target / name)


# ---- graceful drain and service control ---------------------------------------
# Same file names as autonomy-controller.py (DRAIN_REQUEST/DRAIN_READY/CONTROLLER_READY); tests pin them.
DRAIN_REQUEST = 'drain.request'
DRAIN_READY = 'drain.ready'
CONTROLLER_READY = 'ready.json'
# The controller holds LOCK_EX on this file for its whole process life, from start to the end of shutdown.
CONTROLLER_LOCK = 'controller.lock'
DRAIN_POLL_SECONDS = 1.0
DEFAULT_DRAIN_TIMEOUT = 3600
DEFAULT_READY_TIMEOUT = 180
UNIT = 'autocontroller.service'


def _write_json(path: Path, value):
    tmp = path.with_name(f'.{path.name}.tmp')
    tmp.write_text(json.dumps(value, sort_keys=True) + '\n', encoding='utf-8')
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, RecursionError):  # a deeply nested document is unreadable
        return None


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists but owned by someone else: still alive
    return True


def _lifecycle_lock_held(lock: Path) -> bool:
    """Read-only probe: True only while an operation holds lifecycle.lock. Never creates the file.

    Mirrors autonomy-controller.lifecycle_lock_held: a missing file is not held.
    """
    try:
        fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def drain_ready(state_dir: Path, nonce: str, *, alive=pid_alive) -> bool:
    """True only when drain.ready echoes OUR nonce and names a live positive integer pid.

    A ready file from an earlier drain carries another nonce; a dead pid is a leftover
    from a crashed controller. Neither proves the current controller has parked.
    """
    doc = _read_json(state_dir / DRAIN_READY)
    if not isinstance(doc, dict) or doc.get('nonce') != nonce:
        return False
    pid = doc.get('pid')
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    return alive(pid)


def process_start_ticks(pid: int) -> int | None:
    """Field 22 (starttime, clock ticks since boot) of /proc/<pid>/stat. None when unreadable.

    comm (field 2) is wrapped in parentheses and may contain spaces or parentheses, so fields are
    counted from after the LAST ')'.
    """
    try:
        stat = Path(f'/proc/{pid}/stat').read_text(encoding='utf-8', errors='replace')
        fields = stat[stat.rindex(')') + 2:].split()
        return int(fields[19])
    except (OSError, ValueError, IndexError):
        return None


def controller_ready(state_dir: Path, pid: int) -> bool:
    """True only when ready.json names THIS pid and the start ticks of its current process.

    A marker from an earlier process (other pid, or same pid reused after a restart, which changes
    starttime) is stale. Missing, unreadable or unknown-schema markers are not ready. Fail closed: any
    exception while reading the marker (for example RecursionError on a deeply nested document) is not ready.
    """
    try:
        return _marker_matches(state_dir, pid)
    except Exception:
        return False


def _marker_matches(state_dir: Path, pid: int) -> bool:
    doc = _read_json(state_dir / CONTROLLER_READY)
    if not isinstance(doc, dict) or doc.get('schema') != 1:
        return False
    marker_pid = doc.get('pid')
    started = doc.get('started')
    if not isinstance(marker_pid, int) or isinstance(marker_pid, bool) or marker_pid <= 0 or marker_pid != pid:
        return False
    if not isinstance(started, int) or isinstance(started, bool):
        return False
    current = process_start_ticks(pid)
    return current is not None and started == current


def wait_drained(state_dir: Path, nonce: str, *, timeout: float, alive=pid_alive,
                 sleep=time.sleep, clock=time.monotonic, poll: float = DRAIN_POLL_SECONDS):
    deadline = clock() + timeout
    while not drain_ready(state_dir, nonce, alive=alive):
        if clock() >= deadline:
            raise LifecycleError(f'controller did not drain within {timeout:g}s; service left running, nothing replaced')
        sleep(poll)


@contextmanager
def drain(state_dir: Path, *, timeout: float = DEFAULT_DRAIN_TIMEOUT, **kwargs):
    """Request a graceful drain and yield once every worker has parked.

    The request is withdrawn on every exit path (success, timeout, error in the body),
    so a failed update can never leave workers parked by a stale request.
    """
    nonce = secrets.token_hex(16)
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    request = state_dir / DRAIN_REQUEST
    try:
        _write_json(request, {'nonce': nonce, 'requested_at': time.time()})
        wait_drained(state_dir, nonce, timeout=timeout, **kwargs)
        yield nonce
    finally:
        request.unlink(missing_ok=True)
        (state_dir / DRAIN_READY).unlink(missing_ok=True)


def systemctl(*verb: str, timeout: int = 120, unit: str = UNIT) -> int:
    """Run `systemctl --user <verb> <unit>` (the controller unit by default); returns the exit code."""
    try:
        return subprocess.run(['systemctl', '--user', *verb, unit], capture_output=True,
                              timeout=timeout, check=False).returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LifecycleError(f'systemctl {" ".join(verb)} failed: {exc}') from exc


# N1: the unit is read with `show`, not `is-active`. `activating` is also systemd's auto-restart wait
# after a crash (Restart=on-failure), so a state word alone cannot say the controller is up. Each
# decision uses the full property set, parsed once per call. Unreadable output raises; it never
# reads as healthy or as stopped.
SHOW_PROPERTIES = ('ActiveState', 'SubState', 'MainPID', 'NRestarts')
UNIT_ACTIVE_STATES = frozenset({'active', 'activating', 'reloading', 'deactivating', 'inactive', 'failed',
                                'maintenance', 'refreshing'})


def unit_state(unit: str = UNIT, timeout: float = 120) -> dict:
    """Parse `systemctl --user show` for the unit (the controller by default). Raises LifecycleError on any unreadable
    or unknown value, or when systemctl does not answer within `timeout` seconds."""
    argv = ['systemctl', '--user', 'show', unit, *(f'-p{p}' for p in SHOW_PROPERTIES)]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LifecycleError(f'systemctl show failed: {exc}') from exc
    if proc.returncode != 0:
        raise LifecycleError(f'systemctl show exited {proc.returncode}; the unit state is unknown')
    values: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        key, sep, value = line.partition('=')
        if not sep or key not in SHOW_PROPERTIES or key in values:
            raise LifecycleError('systemctl show returned an unexpected line; the unit state is unknown')
        values[key] = value
    if set(values) != set(SHOW_PROPERTIES):
        raise LifecycleError('systemctl show did not return every expected property; the unit state is unknown')
    if values['ActiveState'] not in UNIT_ACTIVE_STATES or not values['SubState']:
        raise LifecycleError(f'unknown unit ActiveState {values["ActiveState"]!r}; the unit state is unknown')
    try:
        pid, restarts = int(values['MainPID']), int(values['NRestarts'])
    except ValueError as exc:
        raise LifecycleError('systemctl show returned a non-numeric MainPID or NRestarts') from exc
    if pid < 0 or restarts < 0:
        raise LifecycleError('systemctl show returned a negative MainPID or NRestarts')
    return {'ActiveState': values['ActiveState'], 'SubState': values['SubState'], 'MainPID': pid,
            'NRestarts': restarts}


def needs_stop(state: dict) -> bool:
    """Anything but a clean inactive/failed unit must be stopped, including activating (auto-restart wait)."""
    return state['ActiveState'] not in ('inactive', 'failed')


def can_drain(state: dict) -> bool:
    """Drain only a unit that is really running a controller process. Otherwise stop it without waiting."""
    return state['ActiveState'] == 'active' and state['SubState'] == 'running' and state['MainPID'] > 0


def service_active() -> bool:
    """Whether the unit must be stopped. Unreadable state raises, so callers never guess."""
    return needs_stop(unit_state())


def stop_service(units=None):
    """Stop the controller, then the managed runtime (issue #118). Both are stopped on every transition.

    The controller stop is strict: any failure raises. The runtime stop is always issued too, but a failure there is
    tolerated when the runtime unit reads as inactive, because `systemctl stop` on a unit that does not exist (an
    interrupted copy stopped before its link was created) fails with nothing running. A runtime unit that is still
    active or activating, or whose state cannot be read, raises. `units` (see tree_units) limits the runtime stop to
    a tree that declares that unit; None keeps the V2 default.
    """
    if systemctl('stop') != 0:
        raise LifecycleError('systemctl stop failed; the service state is unknown, nothing replaced')
    if units is not None and RUNTIME_UNIT not in units:
        return  # a v1.1.x tree has no runtime unit, so there is no runtime service to stop
    if systemctl('stop', unit=RUNTIME_UNIT) == 0:
        return
    try:
        still_running = needs_stop(unit_state(RUNTIME_UNIT))
    except LifecycleError as exc:
        raise LifecycleError('systemctl stop of the runtime service failed and its state is unreadable '
                             f'({exc}); the service state is unknown, nothing replaced') from exc
    if still_running:
        raise LifecycleError('systemctl stop of the runtime service failed; the service state is unknown, nothing replaced')


def start_service(units=None) -> bool:
    """Start the managed runtime first, then the controller. False when either start fails.

    #127 V2 (2b): `units` is the unit set of the tree being started (see tree_units). None keeps the V2 default
    (runtime, then controller) for callers that have no tree, such as the controller's own remove/start paths.
    A systemctl that cannot run or times out is a failed start too, never an exception: a caller that is undoing a
    transition must still finish its cleanup.
    """
    try:
        if units is not None and RUNTIME_UNIT not in units:
            return systemctl('start') == 0  # a tree without the runtime unit (v1.1.x) starts only the controller
        return systemctl('start', unit=RUNTIME_UNIT) == 0 and systemctl('start') == 0
    except LifecycleError:
        return False


# ---- release download, verification and staging ---------------------------------
# Trust chain: each asset's GitHub API digest -> SHA256SUMS -> archive -> MANIFEST.
# The tag commit resolved from GitHub must equal the archive's VERSION commit.
GH_TIMEOUT = 240
_CONTROLLER = None


def controller():
    """The installed controller module, loaded once: tag_target and gh_json live there."""
    global _CONTROLLER
    if _CONTROLLER is None:
        spec = importlib.util.spec_from_file_location('controller', ROOT / 'autonomy-controller.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _CONTROLLER = module
    return _CONTROLLER


def _artifact(call, *args):
    try:
        return call(*args)
    except ra.ArtifactError as exc:
        raise LifecycleError(str(exc)) from exc


class LiveGitHub:
    """Real gh calls. Tests pass a stand-in with the same three methods, so no network is used."""

    def release(self, repo: str, tag: str | None = None) -> dict:
        """Published stable release: latest unless a tag is named. Drafts and prereleases refuse."""
        path = f'repos/{repo}/releases/tags/{tag}' if tag else f'repos/{repo}/releases/latest'
        data = controller().gh_json('api', '--method', 'GET', path)
        if not isinstance(data, dict) or data.get('draft') or data.get('prerelease') or not data.get('published_at'):
            raise LifecycleError('update source is not a published stable release')
        if not isinstance(data.get('tag_name'), str) or not releases.version(data['tag_name']):
            raise LifecycleError('update source has no stable vX.Y.Z tag')
        return data

    def download(self, repo: str, tag: str, name: str, dest: Path):
        controller().command(['gh', 'release', 'download', tag, '--repo', repo, '--dir', str(dest),
                              '--pattern', name], timeout=GH_TIMEOUT)

    def tag_target(self, repo: str, tag: str) -> str | None:
        return controller().tag_target(repo, tag)


def _asset_sha256(asset: dict) -> str:
    digest = str(asset.get('digest') or '')
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
        raise LifecycleError(f'release asset {asset.get("name")!r} has no sha256 digest')
    return digest[len('sha256:'):]


def download_release(gh, repo: str, release: dict, staging: Path) -> Path:
    """Fetch the archive and SHA256SUMS into staging/dist; each must match its API digest."""
    tag = release['tag_name']
    archive = ra.ARCHIVE_NAME.format(tag=tag)
    assets = {a.get('name'): a for a in release.get('assets') or [] if isinstance(a, dict)}
    dist = staging / 'dist'
    dist.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in (archive, 'SHA256SUMS'):
        if name not in assets:
            raise LifecycleError(f'release {tag} has no {name} asset')
        expected = _asset_sha256(assets[name])
        gh.download(repo, tag, name, dist)
        path = dist / name
        if path.is_symlink() or not path.is_file():
            raise LifecycleError(f'{name} was not downloaded as a regular file')
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise LifecycleError(f'{name} does not match its release digest')
    return dist


def verify_extracted(src: Path, tag: str, commit: str):
    """Re-verify the extracted tree on disk: no links, manifest over every file, VERSION, required files."""
    files: dict[str, bytes] = {}
    for path in sorted(src.rglob('*')):
        if path.is_symlink():
            raise LifecycleError(f'extracted tree contains a link: {path.name}')
        if path.is_file():
            files[path.relative_to(src).as_posix()] = path.read_bytes()
    # N3: presence of the program files is checked by program_set against the release's OWN list
    # (update reads it after this). This code's list is not the release's list, so no check here.
    _artifact(ra.verify_manifest, files)
    if _read_json(src / 'VERSION') != {'commit': commit, 'tag': tag}:
        raise LifecycleError('extracted VERSION does not match the tag commit')


def stage_release(gh, repo: str, staging: Path, tag: str | None = None) -> dict:
    """Download, verify and extract the update source into staging/src. Returns tag, commit, src."""
    release = gh.release(repo, tag)
    name = release['tag_name']
    dist = download_release(gh, repo, release, staging)
    commit = gh.tag_target(repo, name)
    if not commit:
        raise LifecycleError(f'tag {name} does not exist in {repo}')
    _artifact(ra.verify, dist, name, commit)
    src = staging / 'src'
    _artifact(ra.safe_extract, dist / ra.ARCHIVE_NAME.format(tag=name), src)
    verify_extracted(src, name, commit)
    return {'tag': name, 'commit': commit, 'src': src, 'dist': dist, 'release': release}


# ---- managed runtime packages (issue #117) ----------------------------------------
# A release that carries runtime.lock.json pins OpenCode, Engram and ast-grep archives as release assets. Each is
# fetched and checked here, then installed by the staged tree's own managed_runtime.py under the install root, before
# any stop.
RUNTIME_LOCK = 'runtime.lock.json'
RUNTIME_UNIT = 'autocontroller-runtime.service'
WEB_UNIT = 'autocontroller-web.service'
RUNTIME_INSTALL_TIMEOUT = 900
SHA256_HEX = re.compile(r'[0-9a-f]{64}')


def _runtime_pins(doc) -> list[dict]:
    """The pinned archives of a release's lock: asset name, lock SHA256, size and pinned URL. Refuses anything else."""
    components = doc.get('components') if isinstance(doc, dict) else None
    if not isinstance(components, dict) or not components:
        raise LifecycleError(f'release {RUNTIME_LOCK} has no components')
    pins = []
    for name in sorted(components):
        comp = components[name]
        if not isinstance(comp, dict):
            raise LifecycleError(f'release {RUNTIME_LOCK} has an invalid {name} entry')
        pin = {'name': name, 'asset': comp.get('asset'), 'sha256': comp.get('archive_sha256'),
               'size': comp.get('archive_size'), 'url': comp.get('url')}
        asset = pin['asset']
        if not (isinstance(asset, str) and asset and '/' not in asset and asset not in ('.', '..')
                and isinstance(pin['sha256'], str) and SHA256_HEX.fullmatch(pin['sha256'])
                and type(pin['size']) is int and pin['size'] > 0 and isinstance(pin['url'], str)):
            raise LifecycleError(f'release {RUNTIME_LOCK} has an invalid {name} entry')
        pins.append(pin)
    return pins


def _fetch_runtime_archive(gh, repo: str, tag: str, pin: dict, assets: dict, dist: Path, download):
    """One pinned archive into dist: the release asset when the release has it, else its pinned URL.

    A release asset must also match its GitHub digest. Either way the bytes must match the lock's SHA256 and size.
    """
    asset = pin['asset']
    if asset in assets:
        expected = _asset_sha256(assets[asset])
        gh.download(repo, tag, asset, dist)
        path = dist / asset
        if path.is_symlink() or not path.is_file():
            raise LifecycleError(f'{asset} was not downloaded as a regular file')
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise LifecycleError(f'{asset} does not match its release digest')
    else:
        import managed_runtime  # the bounded HTTPS reader that `runtime install` itself uses
        if download is None:
            download = managed_runtime._default_download
        try:
            data = download(pin['url'], pin['size'])
        except managed_runtime.ManagedRuntimeError as exc:  # a failed fetch: refuse before any change
            raise LifecycleError(f'{asset} is not in release {tag} and its pinned download failed: {exc}') from exc
    if len(data) != pin['size'] or hashlib.sha256(data).hexdigest() != pin['sha256']:
        raise LifecycleError(f'{asset} does not match {RUNTIME_LOCK}')
    path = dist / asset
    if path.is_symlink():
        path.unlink()
    path.write_bytes(data)


def install_runtime_packages(target: Path, stage: dict, repo: str, gh, download=None):
    """Install the staged release's pinned runtime packages under target/runtime. No lock means nothing to install.

    The staged tree's managed_runtime.py does the installing: its lock and licenses come from the staged tree and its
    packages go under target. Every archive is fetched and checked first. Any failure raises here, before any stop or
    program swap. Older package directories stay until prune_runtime_packages runs after a committed transition.
    """
    src, dist = stage['src'], stage['dist']
    if not _present(src / RUNTIME_LOCK):
        return
    pins = _runtime_pins(_read_json(src / RUNTIME_LOCK))
    assets = {a.get('name'): a for a in (stage['release'].get('assets') or []) if isinstance(a, dict)}
    for pin in pins:
        _fetch_runtime_archive(gh, repo, stage['tag'], pin, assets, dist, download)
    command = [sys.executable, str(src / 'managed_runtime.py'), 'runtime', 'install',
               '--archives', str(dist), '--target', str(target)]
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=RUNTIME_INSTALL_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LifecycleError(f'runtime install did not finish: {exc}; nothing changed') from exc
    if proc.returncode != 0:
        lines = (proc.stderr or proc.stdout).strip().splitlines()
        reason = lines[-1] if lines else f'exit {proc.returncode}'
        raise LifecycleError(f'runtime install failed: {reason}; nothing changed')


WEB_VENV_TIMEOUT = 900


def provision_web_venv(target: Path, stage: dict):
    """Build the web venv of the STAGED release under target/runtime, before any stop or swap (NB2).

    The staged tree's management.py owns the venv build (hash-pinned pip, verification, atomic rename), so it runs
    from the staged tree in a subprocess; the running code is not involved. Any failure raises here, with nothing
    changed, the same as install_runtime_packages. An absent staged web requirement (older release) builds nothing.
    """
    src = stage['src']
    if not _present(src / 'management.py') or not _present(src / 'web-requirements.txt'):
        return
    command = [sys.executable, str(src / 'management.py'), 'web-env', 'install', '--target', str(target)]
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=WEB_VENV_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LifecycleError(f'web venv build did not finish: {exc}; nothing changed') from exc
    if proc.returncode != 0:
        lines = (proc.stderr or proc.stdout).strip().splitlines()
        reason = lines[-1] if lines else f'exit {proc.returncode}'
        raise LifecycleError(f'web venv build failed: {reason}; nothing changed')


MANAGED_UNITS = (UNIT, RUNTIME_UNIT, WEB_UNIT)  # the units a V2 release may declare; UNIT is always declared
# Transient user units the web service launches (management.py). A loaded one is a running apply or onboarding, which
# writes state under the install root, so a transition must refuse before it stops anything (decision 1).
APPLY_UNIT = 'autocontroller-apply'
ONBOARDING_UNIT = 'autocontroller-onboarding'
# #127 slice 3: the web-started update or rollback (`onboarding.py update|rollback --yes`). It is deliberately NOT in
# TRANSIENT_UNITS: the transition's own gate (ensure_no_transient_unit) runs inside this unit and must not refuse itself.
# Launches of apply and onboarding refuse while it is loaded (management._transient_launch).
UPDATE_UNIT = 'autocontroller-update'
TRANSIENT_UNITS = (APPLY_UNIT, ONBOARDING_UNIT)
LOADED_UNIT_STATES = ('activating', 'active', 'deactivating', 'reloading')


def tree_units(program: dict) -> tuple[str, ...]:
    """The unit files a program set declares, in start order. A v1.1.x program set declares only the controller unit.

    The controller unit is always part of a program set. The runtime and web units are optional: they belong to the
    set only when it lists them (V2 releases) and are never assumed for an older tree.
    """
    declared = set(program_names(program))
    return tuple(unit for unit in MANAGED_UNITS if unit in declared)


class UnitLinkConflict(LifecycleError):
    """A unit path in the user unit dir is held by a file or link this install does not own (item 3, never replaced)."""


def plan_unit_links(unit_dir: Path, target: Path, units) -> list[str]:
    """Read-only pre-stop check: for each unit the new tree declares, the link path must be free or already ours.

    A foreign file or link at a declared unit's path refuses here, before anything is stopped (item 3). Returns the
    unit names that still need a link. Never creates or changes anything.
    """
    missing = []
    for unit in units:
        link = unit_dir / unit
        if link.is_symlink() or link.exists():
            if not _owned_link(link, target):
                raise UnitLinkConflict(f'{link} exists and is not this install; refusing to replace it '
                                       '(move it aside, then update again)')
        else:
            missing.append(unit)
    return missing


def refuse_foreign_controller_unit(unit_dir: Path | None, target: Path):
    """#127 R8: `update --install-root DIR` (and rollback and recover) read the user unit dir of the running install. The
    controller unit (autocontroller.service) at unit_dir must be absent or a link into `target`. A file or a link owned
    by another install refuses before anything is stopped. Reads only; an absent link is allowed."""
    if unit_dir is None:
        return
    link = unit_dir / UNIT
    if link.is_symlink() or link.exists():
        if not _owned_link(link, target):
            raise UnitLinkConflict(f'{link} exists and is not this install ({target}); refusing before any stop; move it '
                                   'aside or run the update from the install that owns it')


def create_unit_links(unit_dir: Path, target: Path, units) -> list[str]:
    """Create the missing user unit links for `units` (plan_unit_links first). Returns the links this call created.

    Only links that did not exist are created; an existing owned link is left as it is. A failure part way removes
    what this call created and raises, so the caller never has to undo a half-built set.
    """
    created: list[str] = []
    try:
        unit_dir.mkdir(parents=True, exist_ok=True)
        for unit in plan_unit_links(unit_dir, target, units):
            os.symlink(target / unit, unit_dir / unit)
            created.append(unit)
    except OSError as exc:
        remove_unit_links(unit_dir, target, created)
        raise LifecycleError(f'could not create the unit link under {unit_dir}: {exc}') from exc
    return created


def remove_unit_links(unit_dir: Path, target: Path, names) -> None:
    """Remove the named links, but only where they are still a link into this install (never a foreign entry)."""
    for unit in names:
        link = unit_dir / unit
        if _owned_link(link, target):
            link.unlink()


WANTS_DIR = 'default.target.wants'  # where `systemctl --user enable` links a unit for the user's default target


def _owned_wants_link(wants: Path, unit_dir: Path, unit: str, target: Path) -> bool:
    """An enablement link is ours when it resolves into this install. Once its unit link is gone it dangles, and it is
    still ours when it names this install's own unit path (the path `enable` was given), exactly."""
    if _owned_link(wants, target):
        return True
    if os.path.lexists(unit_dir / unit) or not wants.is_symlink():
        return False  # a unit link that is present decides for the enablement link through it, never this fallback
    return os.readlink(wants) in (str(unit_dir / unit), str(target / unit))


def _retire_undeclared_units(unit_dir: Path, target: Path) -> list[str]:
    """#127: after a committed transition, retire the runtime and web units the INSTALLED tree does not declare.

    A rollback to a v1.1.x tree leaves no program file for those units, so their links would dangle and their
    processes would run deleted code. For each such unit with a link of ours (its unit link, or its enablement link in
    default.target.wants): stop it, remove the enablement link, then the unit link. The enablement link goes first
    because it may resolve through the unit link. One daemon-reload runs after any removal. Foreign files and links are
    never touched. Failures are warnings that name the command to run by hand; they never fail the committed transition.
    A rerun finishes a half-done retirement, since a unit whose unit link is gone but whose enablement link is ours is
    still handled.
    """
    try:
        declared = tree_units(installed_program(target))
    except LifecycleError as exc:
        return [f'the runtime and web unit links were not checked ({exc}); check them by hand: '
                f'ls -l {unit_dir} {unit_dir / WANTS_DIR}']
    warnings: list[str] = []
    removed = False
    for unit in (RUNTIME_UNIT, WEB_UNIT):
        if unit in declared:
            continue
        link = unit_dir / unit
        wants = unit_dir / WANTS_DIR / unit
        unit_ours = _owned_link(link, target)
        wants_ours = _owned_wants_link(wants, unit_dir, unit, target)
        if not unit_ours and not wants_ours:
            continue
        try:
            # The transition already stopped the runtime, and a stopped unit whose file is gone is no longer loaded, so
            # `stop` fails with nothing running. As in stop_service, only a unit that may still run is reported.
            stopped = systemctl('stop', unit=unit) == 0 or not needs_stop(unit_state(unit))
        except LifecycleError:
            stopped = False
        if not stopped:
            warnings.append(f'systemctl --user stop {unit} failed; the unit may still be running the old code; '
                            f'run it by hand: systemctl --user stop {unit}')
        for path, ours in ((wants, wants_ours), (link, unit_ours)):
            if not ours:
                continue
            try:
                path.unlink()
                removed = True
            except OSError as exc:
                warnings.append(f'could not remove {path} ({exc}); remove it by hand: rm {path}')
    if removed:
        try:
            _daemon_reload()
        except LifecycleError:
            warnings.append('systemctl --user daemon-reload failed; run it by hand: systemctl --user daemon-reload')
    return warnings


def ensure_web_unit_link(unit_dir: Path, target: Path) -> tuple[str | None, bool]:
    """Link the web unit into the user unit directory when the install lacks it (install.sh's link). Never replaces
    a file or link that is not ours. Returns (warning, created): a warning for the caller or None, and whether this
    call created the link (so the caller can load and enable a unit that was not installed before)."""
    link = unit_dir / WEB_UNIT
    if link.is_symlink() or link.exists():
        if _owned_link(link, target):
            return None, False
        return f'{link} exists and is not this install; left unchanged', False
    if not _present(target / WEB_UNIT):
        return None, False
    try:
        unit_dir.mkdir(parents=True, exist_ok=True)
        os.symlink(target / WEB_UNIT, link)
    except OSError as exc:
        return f'web unit link could not be created: {exc}', False
    return None, True


def _enable_new_web_unit() -> list[str]:
    """After a new web unit link: daemon-reload, then enable --now. Each failure is a warning, never an error (item 3).

    Without this a release that adds the web service to an existing install leaves the unit linked but not loaded,
    so it would not start until the operator runs the commands by hand."""
    warnings = []
    for argv in (['systemctl', '--user', 'daemon-reload'],
                 ['systemctl', '--user', 'enable', '--now', WEB_UNIT]):
        try:
            code = subprocess.run(argv, capture_output=True, timeout=120, check=False).returncode
        except (OSError, subprocess.TimeoutExpired) as exc:
            warnings.append(f'{" ".join(argv)} failed: {exc}; run: systemctl --user enable --now {WEB_UNIT}')
            break
        if code != 0:
            warnings.append(f'{" ".join(argv)} failed (exit {code}); run: systemctl --user enable --now {WEB_UNIT}')
            break
    return warnings


def _web_restart_note(target: Path) -> str:
    """After a committed transition, restart the web unit when this install has one. Returns the warning lines
    (each prefixed by a newline) for the caller's result, or '' when there is nothing to say. Never raises."""
    if not _present(target / WEB_UNIT):  # an install without the web unit has nothing to restart
        return ''
    warning = _try_restart_web()
    return f'\nwarning: {warning}' if warning else ''


def _try_restart_web():
    """systemctl --user try-restart of the web unit: a warning when it fails, never an error (NB2)."""
    try:
        code = subprocess.run(['systemctl', '--user', 'try-restart', WEB_UNIT], capture_output=True,
                              timeout=120, check=False).returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f'web service restart failed: {exc}; run systemctl --user restart {WEB_UNIT}'
    if code != 0:
        return f'web service restart failed (exit {code}); run systemctl --user restart {WEB_UNIT}'
    return None


def _package_names(lock) -> set[str]:
    """The runtime/ directory names a lock's components resolve to (managed_runtime.package_dir's naming)."""
    components = lock.get('components') if isinstance(lock, dict) else None
    if not isinstance(components, dict) or not components:
        raise ValueError(f'{RUNTIME_LOCK} has no components')
    names = set()
    for name, comp in components.items():
        version, digest = (comp.get('version'), comp.get('binary_sha256')) if isinstance(comp, dict) else (None, None)
        if not (isinstance(version, str) and version and isinstance(digest, str) and SHA256_HEX.fullmatch(digest)):
            raise ValueError(f'{RUNTIME_LOCK} has an invalid {name} entry')
        names.add(f'{name}-{version}-{digest[:12]}')
    return names


def prune_runtime_packages(target: Path):
    """Remove runtime/ package directories that neither the active nor the rollback snapshot still uses.

    Keeps what the install's runtime.lock.json names and, when the rollback snapshot carries a lock, what that names
    (a snapshot without one needs no packages). Fails closed: a missing, unreadable or invalid lock where one is
    required removes nothing. Only real directories named opencode-*, engram-* or ast-grep-* are candidates; anything
    else under runtime/ is left alone. Called after a committed transition, so any failure here is skipped, never raised.
    """
    try:
        keep = _package_names(_read_json(target / RUNTIME_LOCK))
        previous = target / 'rollback' / 'previous' / RUNTIME_LOCK
        if _present(previous):
            keep |= _package_names(_read_json(previous))
        runtime = target / 'runtime'
        if not runtime.is_dir() or runtime.is_symlink():
            return
        for entry in runtime.iterdir():
            if entry.name.startswith(('opencode-', 'engram-', 'ast-grep-')) and entry.name not in keep \
                    and entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
    except (OSError, ValueError):
        return


def fresh_staging(target: Path) -> Path:
    """A new 0700 staging directory under the install's updates/ area, emptied first."""
    staging = target / 'updates' / 'staging'
    _remove(staging)
    staging.mkdir(mode=0o700, parents=True)
    return staging


# ---- snapshot (rollback store) and history ----------------------------------------

SNAPSHOT_RECORD = 'SNAPSHOT.json'


def snapshot(target: Path, dest: Path, program: dict | None = None, state_entries=None):
    """Copy the installed program set into dest, replacing any older snapshot.

    `program` is the set the install was built from (default: this code's own). Files the set
    names but the install lacks are recorded as absent, so a rollback can restore that absence
    instead of refusing. SNAPSHOT.json records the set and the absent names; it is the only
    authority a rollback uses to decide what to restore and what to remove. The release's own
    PROGRAM.json (generated, MANIFEST-covered) is copied unchanged, like VERSION and MANIFEST.sha256.

    `state_entries` (state_copy.plan output, decision 2c-2) adds the controller state copy as STATE/ inside the
    snapshot. It is written before SNAPSHOT.json, so a snapshot that holds a state copy is never half-written.
    """
    program = program or current_program()
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + '.new')
    _remove(tmp)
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
                _copy(src, tmp / name, 0o700 if name in program['executable'] else 0o600)
        # The release's own generated files (VERSION, MANIFEST.sha256, PROGRAM.json) are kept unchanged.
        for name in ra.GENERATED_FILES:
            if (target / name).is_file():
                _copy(target / name, tmp / name, 0o600)
        state = None
        if state_entries is not None:
            sc = _state_copy_module()
            try:
                sc.write_copy(state_entries, tmp / sc.STATE_COPY)
            except sc.StateCopyError as exc:
                raise LifecycleError(f'state copy failed: {exc}') from exc
            state = {'state_copy': True, 'state_created_at': int(time.time()),
                     'state_db_schema': current_schema_version(target)}
        write_program_record(tmp, program, absent, state)
    except BaseException:
        _remove(tmp)
        raise
    _remove(dest)
    os.replace(tmp, dest)


def write_program_record(snap: Path, program: dict, absent, state: dict | None = None) -> None:
    """The one writer of SNAPSHOT.json: the set a snapshot holds, the names it recorded as absent, and whether it
    holds a state copy (decision 2c-5). A record without the state fields (older snapshots) means no state copy."""
    doc = {'absent': sorted(absent), 'program': {k: list(v) for k, v in program.items()},
           'state_copy': False, 'state_created_at': None, 'state_db_schema': None}
    doc.update(state or {})
    _write_json(snap / SNAPSHOT_RECORD, doc)


def _state_copy_module():
    """The state_copy module, imported only where a state copy is taken or restored (crash safety, decision 2c-7).

    It is imported lazily on purpose: a tree whose lifecycle.py is new but whose state_copy.py is missing or stale
    (an interrupted install_program_files) must still run recover's program-file restore. Only a state restore
    needs it, and when it cannot be imported that restore refuses, before any service is started.
    """
    try:
        import state_copy as module
    except ImportError as exc:
        raise LifecycleError('state_copy.py is missing or unreadable in this install, so the controller state copy '
                             f'cannot be taken or restored ({exc}); program files were not changed by this step') from exc
    return module


def snapshot_state(snap: Path) -> dict:
    """The state fields of a snapshot's SNAPSHOT.json. Older records have none: state_copy False. Malformed refuses."""
    doc = _read_json(snap / SNAPSHOT_RECORD)
    if not isinstance(doc, dict):
        raise LifecycleError(f'{snap.name} has no readable {SNAPSHOT_RECORD}')
    flag = doc.get('state_copy', False)
    schema = doc.get('state_db_schema')
    if type(flag) is not bool or not (schema is None or type(schema) is int):
        raise LifecycleError(f'{snap.name} {SNAPSHOT_RECORD} has malformed state fields; refusing to restore it')
    if flag and not (snap / _state_copy_module().STATE_COPY).is_dir():
        raise LifecycleError(f'{snap.name} records a state copy but holds none; refusing to restore it')
    return {'state_copy': flag, 'state_db_schema': schema, 'state_created_at': doc.get('state_created_at')}


def snapshot_program(snap: Path) -> tuple[dict, list[str]]:
    """Read the program set and absent names recorded in a snapshot's SNAPSHOT.json.

    The recorded set is the authority; the snapshot's own release_artifacts.py is not re-imported.
    Unreadable, malformed or unsafe records refuse before anything is restored.
    """
    doc = _read_json(snap / SNAPSHOT_RECORD)
    if not isinstance(doc, dict) or not isinstance(doc.get('program'), dict) or not isinstance(doc.get('absent'), list):
        raise LifecycleError(f'{snap.name} has no readable {SNAPSHOT_RECORD}; refusing to restore it')
    raw = doc['program']
    if set(raw) != {'executable', 'data', 'dirs'} or not all(isinstance(raw[k], list) for k in raw):
        raise LifecycleError(f'{snap.name} {SNAPSHOT_RECORD} has a malformed program set')
    program = {k: tuple(_safe_program_name(n) for n in raw[k]) for k in ('executable', 'data', 'dirs')}
    names = program_names(program)
    if len(set(names)) != len(names):
        raise LifecycleError(f'{snap.name} {SNAPSHOT_RECORD} repeats a program name')
    absent = [_safe_program_name(n) for n in doc['absent']]
    if not set(absent) <= set(names):
        raise LifecycleError(f'{snap.name} records an absent name outside its program set')
    return program, absent


def _prune(target: Path, old: dict, keep: dict):
    """Remove names the old set installed but the kept set no longer declares (never a kept name)."""
    keep_names = set(program_names(keep))
    for name in program_names(old):
        if name not in keep_names:
            _remove(target / name)


# Two-phase swap used by _transition. The pre-swap files go to rollback/incoming; only commit_swap
# (after health passes) moves them to rollback/previous. abort_swap restores incoming.

RECOVER_HINT = ('recover it with `onboarding.py update --recover --install-root <install>` from the extracted, verified '
                'release that the interrupted update was installing (for a rollback, the release being left); '
                'see OPERATIONS.md, "Recovering an interrupted update"')


def ensure_no_incoming(target: Path):
    """Refuse before anything is stopped: a leftover incoming snapshot is not ours to restore."""
    incoming = target / 'rollback' / 'incoming'
    if incoming.exists() or incoming.is_symlink():
        raise LifecycleError('rollback/incoming exists: an earlier transition did not finish; ' + RECOVER_HINT)


def ensure_no_swap(target: Path):
    """A leftover v1.0.0 rollback/swap is the only copy of the release that rollback replaced. Refuse, never overwrite."""
    swap = target / 'rollback' / 'swap'
    if swap.exists() or swap.is_symlink():
        raise LifecycleError('rollback/swap exists: a v1.0.0 rollback did not finish; resolve it with the installed '
                             "release's `autocontroller rollback --recover` before updating or rolling back")


def ensure_no_record(target: Path):
    """An unfinished transition (updates/transition.json) is refused before anything is stopped."""
    if _present(target / storage.TRANSITION_RECORD):
        raise LifecycleError('an earlier transition did not finish; ' + RECOVER_HINT)


def target_schema_read_write(tree: Path) -> tuple[int, ...] | None:
    """The SCHEMA_READ_WRITE literal of a tree's storage.py, read with ast (never imported). None: JSON-only tree."""
    path = tree / 'storage.py'
    if not path.is_file():
        return None
    try:
        module = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    except (OSError, UnicodeDecodeError, SyntaxError, ValueError, TypeError, RecursionError, MemoryError) as exc:
        raise LifecycleError(f'target storage.py is unreadable; refusing before any stop: {exc}') from exc
    for node in module.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'SCHEMA_READ_WRITE'
                                                for t in node.targets):
            try:
                value = ast.literal_eval(node.value)
            except (ValueError, TypeError, SyntaxError, RecursionError, MemoryError) as exc:
                raise LifecycleError('target SCHEMA_READ_WRITE is not a literal; refusing before any stop') from exc
            if not (isinstance(value, tuple) and all(type(v) is int for v in value)):
                raise LifecycleError('target SCHEMA_READ_WRITE is not a tuple of integers; refusing before any stop')
            return value
    raise LifecycleError('target storage.py declares no SCHEMA_READ_WRITE; refusing before any stop')


def current_schema_version(target: Path) -> int | None:
    """user_version of state/controller.db, read-only. None when no database exists yet."""
    db = target / 'state' / storage.DB_NAME
    if not db.exists():
        return None
    return _db_user_version(db)


def _db_user_version(db: Path) -> int:
    """user_version of a SQLite file, read-only. Raw open: storage.connect would refuse a version this code cannot read,
    and the refusal must name the range instead. Unreadable refuses (LifecycleError)."""
    # Raw read-only open: storage.connect would refuse a version this code cannot read, and the
    # refusal must name the target's range instead.
    try:
        conn = sqlite3.connect(f'{db.resolve().as_uri()}?mode=ro', uri=True,
                               timeout=storage.BUSY_TIMEOUT_MS / 1000)
    except sqlite3.Error as exc:
        raise LifecycleError(f'controller.db unreadable ({exc}); refusing before any stop') from exc
    try:
        return int(conn.execute('PRAGMA user_version').fetchone()[0])
    except (sqlite3.Error, storage.StorageError, TypeError, ValueError) as exc:
        raise LifecycleError(f'controller.db unreadable ({exc}); refusing before any stop') from exc
    finally:
        conn.close()


def ensure_transition_allowed(target: Path, tree: Path, verb: str, *, state_replaced: bool = False):
    """Every refusal that can be decided before the service is stopped (D4, D6 items 9 and 14).

    `verb` is 'update' or 'rollback', used in the JSON-only refusal wording. Reads only; never writes.
    `state_replaced` is rollback --restore-state: the previous release's state copy replaces controller.db (decision 6).
    """
    ensure_no_incoming(target)
    ensure_no_swap(target)
    ensure_no_record(target)
    ensure_no_transient_unit(verb)
    ensure_database_compatible(target, tree, verb, state_replaced=state_replaced)


def ensure_no_transient_unit(verb: str):
    """Refuse before any stop while an apply or onboarding run is loaded (decision 1).

    Both write under the install root, so stopping the controller under them would leave a half-written state and a
    copy taken mid-write. An unreadable unit state refuses too (fail closed): it cannot be shown idle.
    """
    for unit in TRANSIENT_UNITS:
        state = unit_state(f'{unit}.service')
        if state['ActiveState'] in LOADED_UNIT_STATES:
            raise LifecycleError(f'{verb} refused: {unit}.service is {state["ActiveState"]} (a web-started apply or '
                                 'onboarding is writing state); wait for it to finish, then retry; nothing was stopped')


def ensure_database_compatible(target: Path, tree: Path, verb: str, *, state_replaced: bool = False):
    """The controller.db part of the gate: a JSON-only target or an unreadable schema refuses (D6 items 9, 14).

    Run before the stop and again after the drain (the drain can take minutes, and activation can publish a database).
    With `state_replaced` (rollback --restore-state) the previous copy replaces controller.db, so the live schema is not
    read; the JSON-only refusal still applies.
    """
    if not (target / 'state' / storage.DB_NAME).exists():
        return  # no SQLite state yet: a JSON-only target is allowed (D6 item 14)
    allowed = target_schema_read_write(tree)
    if allowed is None:
        raise LifecycleError(f'{verb} to a JSON-only release is unsupported once SQLite state is authoritative')
    if state_replaced:
        return
    version = current_schema_version(target)
    if version not in allowed:
        hint = _restore_state_hint(tree) if verb == 'rollback' else ''
        raise LifecycleError(f'{verb} refused: controller.db schema {version} is not readable/writable by the target '
                             f'(supports {list(allowed)}); nothing was stopped{hint}')


def _restore_state_hint(previous: Path) -> str:
    """The refusal's pointer to rollback --restore-state, naming whether the previous release kept a state copy."""
    doc = _read_json(previous / SNAPSHOT_RECORD)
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
    doc = _read_json(snap / SNAPSHOT_RECORD)
    if not isinstance(doc, dict):
        raise LifecycleError(f'{refusal}: {snap.name} has no readable {SNAPSHOT_RECORD}; nothing was stopped or changed')
    flag = doc.get('state_copy', False)
    if type(flag) is not bool:
        raise LifecycleError(f'{refusal}: {snap.name} {SNAPSHOT_RECORD} has malformed state fields; nothing was stopped '
                             'or changed')
    if not flag:
        return None
    sc = _state_copy_module()
    copy = snap / sc.STATE_COPY
    try:
        records = sc.read_complete(copy)
        sc.check_copy_files(copy, records)
    except (sc.StateCopyError, OSError) as exc:
        raise LifecycleError(f'{refusal}: {snap.name} records a state copy but the copy at {copy} is not complete '
                             f'({exc}); nothing was stopped or changed') from exc
    try:
        sc.check_destinations(target, records)
    except (sc.StateCopyError, OSError) as exc:
        raise LifecycleError(f'{refusal}: {snap.name} records a state copy at {copy} that cannot be restored into the '
                             f'install ({exc}); nothing was stopped or changed') from exc
    return copy


def _previous_state_copy(target: Path, previous: Path) -> Path:
    """The previous release's state copy for rollback --restore-state. Refused unless complete; nothing is stopped."""
    refusal = 'rollback --restore-state refused'
    copy = _checked_state_copy(target, previous, refusal)
    if copy is None:
        raise LifecycleError(f'{refusal}: the previous release kept no controller state copy; nothing was stopped or '
                             'changed')
    return copy


def _complete_state_copy(target: Path, snap: Path) -> Path | None:
    """The state copy a snapshot holds when it is complete, else None (no copy was taken). A flagged snapshot whose copy
    is missing or incomplete refuses (#127 R1): recover must not discard the copy and leave the state alone, so the
    refusal happens before anything is stopped. Malformed state fields and an unreadable record refuse too."""
    return _checked_state_copy(target, snap, 'recover refused')


def commit_swap(target: Path):
    rollback = target / 'rollback'
    _remove(rollback / 'previous')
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
        raise LifecycleError(f'{failure} ({exc})') from exc


def restore_state_from_incoming(target: Path, reason: str, action: str):
    """Restore the controller state from the incoming copy, after a failed qualification (decision 2c-4).

    Refuses (raising) without changing anything when the copy is unreadable or incomplete, or when state_copy cannot
    be imported. The caller then leaves incoming and the record in place for recover, and does not start the service.
    """
    restore_state_copy(target, target / 'rollback' / 'incoming' / _state_copy_module().STATE_COPY,
                       f'failed {action} ({reason}) and its state could not be restored from the copy; the service was '
                       'left stopped and the transition record kept; after fixing the copy, ' + RECOVER_HINT)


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
    attempted_names = _union_program(attempted, installed_program(target))
    install_program_files(incoming, target, old, absent)
    _prune(target, attempted_names, old)
    # #127 R2: incoming is renamed before it is deleted. A crash mid-deletion then leaves a whole incoming.done, which
    # is not a pending transition: _discard_done removes it at the next update, rollback or recover, under the lock.
    done = target / storage.ROLLBACK_INCOMING_DONE
    _remove(done)
    os.replace(incoming, done)
    _remove(done)


def _discard_done(target: Path) -> str:
    """Remove a leftover rollback/incoming.done (#127 R2). Called under lifecycle.lock, before any free-space check or
    refusal that reads the rollback area. The live incoming is never touched here. Returns '' when it is gone, or a
    warning when it could not be deleted: a leftover done directory is not a pending transition, so it never refuses
    the operation (A). The caller appends the warning to its result."""
    try:
        _remove(target / storage.ROLLBACK_INCOMING_DONE)
    except OSError as exc:
        return (f'\nwarning: rollback/incoming.done could not be deleted ({exc}); delete it by hand')
    return ''


def _union_program(*programs: dict) -> dict:
    """The union of program sets, kind by kind, in first-seen order (names only feed deletion, so no duplicates)."""
    out = {}
    for kind in ('executable', 'data', 'dirs'):
        seen: dict[str, None] = {}
        for program in programs:
            for name in program[kind]:
                seen[name] = None
        out[kind] = tuple(seen)
    return out


def installed_version(tree: Path) -> str | None:
    """The tag recorded in a tree's VERSION file (installed, snapshot or previous store)."""
    doc = _read_json(tree / 'VERSION')
    return doc.get('tag') if isinstance(doc, dict) else None


def refuse_downgrade(target: Path, tag: str):
    """Refuse a release older than the installed one; rollback is the supported way back.

    No VERSION file means a source checkout, which may take any release. A VERSION that
    exists but cannot be parsed is unknown, not absent, so it refuses too (fail closed).
    """
    if not (target / 'VERSION').exists() and not (target / 'VERSION').is_symlink():
        return
    installed = installed_version(target)
    if installed is None:
        raise LifecycleError('installed VERSION is unreadable; refusing to update until it is inspected')
    current = releases.version(installed)
    wanted = releases.version(tag)
    if current is None:
        raise LifecycleError(f'installed VERSION tag {installed!r} is not vX.Y.Z; refusing to update until it is inspected')
    if wanted is None:
        raise LifecycleError(f'{tag} is not a stable vX.Y.Z release')
    if wanted < current:
        raise LifecycleError(f'downgrade refused: {tag} is older than installed {installed}; '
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
    if not _present(active_path):
        return
    active_doc = _read_json(active_path)
    active_tag = active_doc.get('version') if isinstance(active_doc, dict) else None
    active = _engram_version_tuple(active_tag)
    if active is None:
        raise LifecycleError(f'state/memory/active.json names no readable Engram version ({active_tag!r}); '
                             'refusing to update until it is inspected')
    lock = _read_json(stage_src / RUNTIME_LOCK) if _present(stage_src / RUNTIME_LOCK) else None
    try:
        pinned_tag = lock['components']['engram']['tag']
    except (KeyError, TypeError):
        pinned_tag = None
    pin = _engram_version_tuple(pinned_tag)
    if pin is None:
        raise LifecycleError(f'{tag} runtime.lock.json has no readable Engram pin; refusing to update')
    if active > pin:
        raise LifecycleError(f'Engram {active_tag} is active but {tag} pins Engram {pinned_tag}; '
                             'the update would downgrade Engram, which the state may not read. Update to a '
                             'release that pins Engram >= ' + active_tag + ' instead')


def _rollback_engram_gate(target: Path, previous: Path, tag: str | None):
    """#127 R9: rollback without --restore-state keeps the active Engram, so the kept release must pin an Engram at least
    that new. The active generation is state/memory/active.json; the pin is the kept release's runtime.lock.json.
    No active.json is not a conflict. No runtime.lock.json (a release without a lock) is skipped. A lock that is present
    but unreadable, or names no Engram pin, refuses. Messages say rollback and suggest --restore-state only when the
    kept release has a state copy. Reads only, before any stop."""
    active_path = target / 'state' / 'memory' / 'active.json'
    if not _present(active_path):
        return
    active_doc = _read_json(active_path)
    active_tag = active_doc.get('version') if isinstance(active_doc, dict) else None
    active = _engram_version_tuple(active_tag)
    if active is None:
        raise LifecycleError(f'rollback refused: state/memory/active.json names no readable Engram version '
                             f'({active_tag!r}); nothing was stopped or changed')
    lock_path = previous / RUNTIME_LOCK
    if not _present(lock_path):
        return
    lock = _read_json(lock_path)
    try:
        pinned_tag = lock['components']['engram']['tag'] if isinstance(lock, dict) else None
    except (KeyError, TypeError):
        pinned_tag = None
    pin = _engram_version_tuple(pinned_tag)
    if pin is None:
        raise LifecycleError(f'rollback refused: the kept release {tag or "unknown"} has an unreadable runtime.lock.json '
                             f'(no Engram pin); nothing was stopped or changed')
    if active > pin:
        snap = _read_json(previous / SNAPSHOT_RECORD)
        hint = ''
        if isinstance(snap, dict) and snap.get('state_copy') is True:
            hint = ('; rerun with --restore-state to put that release\'s controller state back from its copy '
                    '(local work and data since the update are lost)')
        raise LifecycleError(f'rollback refused: Engram {active_tag} is active but the kept release {tag or "unknown"} '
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
    installed = installed_version(target)
    current = releases.version(installed) if installed else None
    if current is None:
        raise LifecycleError('installed VERSION is unreadable; refusing to update until it is inspected')
    if current < releases.version(V2_FLOOR_TAG):
        raise LifecycleError(f'installed {installed} is older than {V2_FLOOR_TAG}; update to v1.1.x first '
                             f'(then to {tag})')


def healthy(*, check, seconds: int, sleep=time.sleep, clock=time.monotonic, ready=None,
            ready_timeout: float = DEFAULT_READY_TIMEOUT, reasons: list | None = None) -> bool:
    """Run `--check`, then require the SAME controller process to stay up for `seconds`.

    N1: every poll must read active/running with the same nonzero MainPID and the same NRestarts as
    the first poll after start. An auto-restart (a new PID, a higher counter, or a state flip to
    activating) fails the window. Polling is 1s so a crash is seen quickly.
    R1: any unreadable state, including the first read, is a failed check, not an exception. The caller
    then stops the new code and restores the previous release; a raise would skip abort_swap.
    Readiness: the controller process must also publish state/ready.json for its own pid and start
    ticks (see controller_ready). That is startup readiness only, not proof of continuous task progress.
    It passes once readiness was observed AND `seconds` elapsed; it fails when readiness is not observed
    within max(seconds, ready_timeout). Readiness must persist: once observed, every later poll (including
    the final one before returning True) must still see it, so a marker withdrawn during the window fails
    it. A probe that raises counts as not ready. The reason for a failure is appended to `reasons`.
    """
    def fail(reason: str) -> bool:
        if reasons is not None:
            reasons.append(reason)
        return False

    if not check():
        return fail('--check failed')
    ready = ready or (lambda pid: False)
    try:
        first = unit_state()
        if not can_drain(first):
            return fail('service not running after start')
        pid = first['MainPID']

        def ready_now() -> bool:
            try:
                return bool(ready(pid))
            except Exception:
                return False
        start = clock()
        window_end = start + seconds
        bound = start + max(seconds, ready_timeout)
        is_ready = False
        while True:
            now_t = clock()
            if is_ready:
                if not ready_now():
                    return fail(f'controller pid {pid} withdrew startup readiness during the health window')
            elif ready_now():
                is_ready = True
            if is_ready and now_t >= window_end:
                return True
            if not is_ready and now_t >= bound:
                return fail(f'controller pid {pid} did not publish startup readiness (state/ready.json) '
                            f'within {max(seconds, ready_timeout):g}s')
            sleep(1.0)
            now = unit_state()
            if not can_drain(now) or now['MainPID'] != first['MainPID'] or now['NRestarts'] != first['NRestarts']:
                return fail('controller process changed during the health window (MainPID/NRestarts)')
    except LifecycleError:
        return fail('systemctl state unreadable')


def enabled_project_count(target: Path) -> int | None:
    """Projects the controller would run (enabled defaults to true, as in the controller). None: unreadable."""
    doc = _read_json(target / 'config.json')
    if not isinstance(doc, dict) or not isinstance(doc.get('projects'), list):
        return None
    return sum(1 for p in doc['projects'] if isinstance(p, dict) and p.get('enabled', True))


def _py_compile_installed(target: Path) -> bool:
    """Compile every installed executable .py file (the installed set). Any failure, or an unreadable set, is False."""
    try:
        program = installed_program(target)
    except LifecycleError:
        return False
    for name in program['executable']:
        if not name.endswith('.py'):
            continue
        path = target / name
        if path.is_symlink() or not path.is_file():
            return False
        try:
            proc = subprocess.run([sys.executable, '-m', 'py_compile', str(path)],
                                  capture_output=True, timeout=120, check=False, cwd=str(target))
        except (OSError, subprocess.TimeoutExpired):
            return False
        if proc.returncode != 0:
            return False
    return True


def run_check(target: Path) -> bool:
    """`autonomy-controller.py --check` of the installed copy, against that install's own config.

    S7: with zero enabled projects the controller's --check refuses by design (there is nothing to
    check). The minimal check then is `py_compile` of each installed executable .py file, run with
    the installed set. An unreadable config still runs the full check, which fails closed.
    """
    if enabled_project_count(target) == 0:
        return _py_compile_installed(target)
    try:
        proc = subprocess.run([sys.executable, str(target / 'autonomy-controller.py'), '--check',
                               '--config', str(target / 'config.json')],
                              capture_output=True, timeout=300, check=False, cwd=str(target))
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def start_and_verify(target: Path, *, seconds: int, check=None, sleep=time.sleep, clock=time.monotonic,
                     ready_timeout: float = DEFAULT_READY_TIMEOUT, reasons: list | None = None,
                     units=None) -> bool:
    if not start_service(units):
        if reasons is not None:
            reasons.append('service did not start')
        return False
    return healthy(check=check or (lambda: run_check(target)), seconds=seconds, sleep=sleep, clock=clock,
                   ready=lambda pid: controller_ready(target / 'state', pid), ready_timeout=ready_timeout,
                   reasons=reasons)


def verified(target: Path, *, active: bool, health_seconds: int, check=None, sleep=time.sleep,
             clock=time.monotonic, ready_timeout: float = DEFAULT_READY_TIMEOUT,
             reasons: list | None = None, units=None) -> bool:
    """Active services must start and stay up; inactive ones are only checked, never started.

    `units` is the unit set of the tree being verified (see tree_units): the start follows that set."""
    if active:
        return start_and_verify(target, seconds=health_seconds, check=check, sleep=sleep, clock=clock,
                                ready_timeout=ready_timeout, reasons=reasons, units=units)
    ok = (check or (lambda: run_check(target)))()
    if not ok and reasons is not None:
        reasons.append('--check failed')
    return ok


# ---- orchestration ------------------------------------------------------------------
# Drain covers only the stop: the request is withdrawn before the new service starts,
# otherwise the new workers would see the request and park at boot.

@contextmanager
def operation(target: Path):
    """lifecycle.lock waits for another update/rollback; onboarding.lock fails fast if onboarding runs."""
    with locked(target / LIFECYCLE_LOCK, blocking=True), locked(target / ONBOARDING_LOCK, blocking=False):
        yield


def _stop_after_drain(target: Path, timeout: float, sleep=time.sleep, clock=time.monotonic, units=None):
    """Drain running workers, then stop the unit. Returns whether it was running (so it is restarted).

    S4: `stop` is always issued, even when the unit reads as inactive. A unit that is starting or
    reloading can read as not running yet still hold files open, so the stop is never skipped.
    `units` is the unit set of the tree that is running now (see tree_units); None keeps the V2 default.
    """
    state = unit_state()
    active = needs_stop(state)
    if can_drain(state):
        # N1: only a really running controller is drained. activating (auto-restart wait) or a unit
        # with no MainPID has no workers to park, so waiting for them would only stall for the timeout.
        with drain(target / 'state', timeout=timeout, sleep=sleep, clock=clock):
            stop_service(units)
    else:
        stop_service(units)
    _forget_readiness(target)
    return active


def _stop_unhealthy(target: Path, units=None):
    """A failed start may leave the NEW code running. Stop it before old files are restored.

    N1: stop is always issued (idempotent), never gated on a state read, so an auto-restarting or
    activating unit is stopped too. No drain: an unhealthy tree has already failed its checks.
    `units` is the unit set of the tree that was started (see tree_units).
    """
    stop_service(units)
    _forget_readiness(target)


def _forget_readiness(target: Path):
    """Stale invalidation: a stopped controller can never be ready. Harmless if the marker is absent."""
    (target / 'state' / CONTROLLER_READY).unlink(missing_ok=True)


TRANSITION_RESULTS = {'update': ('rolled_back', 'rollback_unhealthy'),
                      'rollback': ('failed_restored', 'failed_unhealthy')}


def _write_transition(target: Path, doc: dict):
    path = target / storage.TRANSITION_RECORD
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write_json(path, doc)


def _transition(target: Path, action: str, source_tree: Path, source_program: dict, *, source_absent=(),
                from_tag: str | None, to_tag: str | None, drain_timeout: float, health_seconds: int, check,
                sleep, clock, ready_timeout: float, unit_dir: Path | None = None, state_source: Path | None = None,
                legacy_retire: list[dict] | None = None):
    """The one version transition used by update and rollback (D4 steps 1-8).

    #127 V2 2d: `legacy_retire` (candidates from _legacy_retirement_plan) is written as the legacy-retire request
    after the snapshot and before the install, under the transition id. Every abort removes it, so a failed or
    restored transition never leaves a request for the old release's controller state.

    Preconditions, then the record (staged), stop, snapshot into rollback/incoming, install and prune,
    verify. Success: record committing, commit_swap (incoming becomes previous), history, remove record.
    Failure: stop, abort_swap (restore incoming), verify the restore, history, remove record, raise.

    #127 V2 (item 3): `unit_dir` is the user unit directory of this install. With it, the units the NEW tree declares
    are linked there (a foreign file at a declared unit path refuses before any stop), `daemon-reload` runs after
    the program swap, and the verified start follows the new tree's unit set. The links this transition creates are
    recorded in the transition record, so a failure or an interrupted recover removes exactly those. None (the
    library default) links nothing, as before.
    """
    ensure_transition_allowed(target, source_tree, action, state_replaced=state_source is not None)
    current = installed_program(target)
    # Decision 2c-3: the copy's size and the free space are checked before anything is stopped. Reads only.
    sc = _state_copy_module()
    try:
        state_plan = sc.plan(target)
        sc.ensure_space(target, state_plan)
    except sc.StateCopyError as exc:
        raise LifecycleError(f'{action} refused before any stop: {exc}') from exc
    new_units = tree_units(source_program)
    old_units = tree_units(current)
    # #127 R8: a controller unit that another install owns refuses before anything is stopped.
    refuse_foreign_controller_unit(unit_dir, target)
    # Pre-stop: a foreign file or link at a unit path this tree declares refuses before anything is stopped (item 3).
    # The controller unit is linked by install.sh and never by a transition, so only the other declared units are linked.
    link_units = tuple(unit for unit in new_units if unit != UNIT)
    pending_links = plan_unit_links(unit_dir, target, link_units) if unit_dir is not None else []
    # The planned links are recorded before anything is stopped or created, so a crash at any later point leaves
    # recover the names to remove. remove_unit_links only removes an entry that still points into this install.
    # The incoming program set is recorded too: an interrupted copy can leave PROGRAM.json naming the old set, and
    # recover prunes from the recorded set, not from the install (#127).
    doc = {'id': secrets.token_hex(8), 'action': action, 'from': from_tag, 'to': to_tag,
           'service_active': needs_stop(unit_state()), 'phase': 'staged', 'created_at': int(time.time()),
           'links': pending_links, 'programs': _record_program(source_program)}
    record = target / storage.TRANSITION_RECORD
    _write_transition(target, doc)
    try:
        active = _stop_after_drain(target, drain_timeout, sleep, clock, units=old_units)
    except BaseException as exc:
        # #127 E: the record goes whatever stopped the drain or the stop (KeyboardInterrupt included), so the controller
        # never sits in candidate mode. A stop that failed part way can leave the service stopped while the install is
        # unchanged: when the controller is no longer active, it is started again before the record is removed.
        was_active = bool(doc['service_active'])
        if was_active:
            try:
                still_active = unit_state()['ActiveState'] == 'active'
            except LifecycleError:
                still_active = False  # unreadable: the start is issued, as the service may be down
            if not still_active:
                started = start_service(old_units)
                _remove(record)
                if not started:
                    reason = str(exc) or exc.__class__.__name__
                    raise LifecycleError(f'{reason}; service did not restart; run `autocontroller start`') from exc
                raise
        _remove(record)
        raise
    try:
        # The drain can take minutes: a controller.db or a JSON-only/schema change that appeared meanwhile must
        # refuse now, after the stop, with the service restored as it was. Our own record is not a refusal here.
        ensure_database_compatible(target, source_tree, action, state_replaced=state_source is not None)
        if action == 'update':
            _refuse_unconfirmed_legacy_markers(target, from_tag, legacy_retire)
    except Exception as exc:
        if active and not start_service(old_units):
            _remove(record)
            raise LifecycleError(f'{exc}; service did not restart; run `autocontroller start`') from exc
        _remove(record)
        raise
    created_links: list[str] = []
    state_touched = False  # set once a previous state copy starts to replace the live state (rollback --restore-state)
    try:
        # Decision 2c-2: taken after the drain and stop, so the databases are quiescent. A plan that fails now (a
        # special file, an unknown link) refuses before install, and the service is restored by the except below.
        try:
            post_stop = sc.plan(target)
        except sc.StateCopyError as exc:
            raise LifecycleError(f'{action} refused after the stop: {exc}') from exc
        snapshot(target, target / storage.ROLLBACK_INCOMING, current, state_entries=post_stop)
        if legacy_retire:
            # After the snapshot: the V1.1 copy never holds this request. Removed again by every abort below.
            write_legacy_request(target, doc['id'], legacy_retire)
        install_program_files(source_tree, target, source_program, source_absent)
        if state_source is not None:
            # Decision 6: the previous release's state comes back with its program files. The current state is already
            # in incoming, so a failure here is undone from that copy.
            state_touched = True
            restore_state_copy(target, state_source, 'rollback --restore-state could not put the previous state back')
        _prune(target, current, source_program)
        if unit_dir is not None:
            # The new tree's links, then daemon-reload so systemd sees them before the verified start.
            created_links = create_unit_links(unit_dir, target, link_units)
            _daemon_reload()
    except Exception:
        # Restore the state first (only when it was replaced), then incoming (a no-op when the snapshot never
        # completed), then start a service that ran. A state restore that fails keeps incoming and the record for
        # recover and does not start the service. The record goes only after both, so a failed restore leaves it.
        # Links this transition planned go too (only where they still point into this install).
        if unit_dir is not None:
            remove_unit_links(unit_dir, target, pending_links)
        _drop_legacy_request_below_v2(target, from_tag)
        if state_touched:
            restore_state_from_incoming(target, 'the transition failed during install', action)
        abort_swap(target, source_program)
        if unit_dir is not None:
            _reload_quietly()
        if active:
            start_service(old_units)
        _remove(record)
        raise
    reasons: list[str] = []
    ok = verified(target, active=active, health_seconds=health_seconds, check=check, sleep=sleep, clock=clock,
                  ready_timeout=ready_timeout, reasons=reasons, units=new_units)
    if ok:
        # #127 F: the phase is committing from here. Units are enabled before history and the record go, so a crash
        # while enabling leaves the record for recover, which enables them again (recover reads the record's links).
        _write_transition(target, {**doc, 'phase': 'committing', 'links': created_links})  # links actually created; programs kept
        commit_swap(target)
        if action == 'rollback':
            _drop_legacy_request_below_v2(target, to_tag)
        # #127: units the installed tree no longer declares are retired before the record goes, so a crash here is
        # finished by recover. Their warnings never fail the committed transition (see _retire_undeclared_units).
        retired = _retire_undeclared_units(unit_dir, target) if unit_dir is not None else []
        enabled = _enable_new_units(created_links, service_active=active) if unit_dir is not None else []
        append_history(target, {'action': action, 'from': from_tag, 'to': to_tag, 'result': 'ok'})
        _remove(record)
        prune_runtime_packages(target)
        return (retired + enabled) if unit_dir is not None else []
    reason = '; '.join(reasons) or 'health check failed'
    _stop_unhealthy(target, units=new_units)
    _drop_legacy_request_below_v2(target, from_tag)
    try:
        has_copy = _incoming_has_state_copy(target)
    except LifecycleError as exc:
        raise LifecycleError(f'failed {action} ({reason}), and its snapshot could not be read ({exc}); the service '
                             'was left stopped and the transition record kept; after fixing the snapshot, '
                             + RECOVER_HINT) from exc
    if has_copy:
        # Decision 2c-4: the controller state is put back from the copy before the program files are. The copy lives
        # in rollback/incoming, which abort_swap deletes, so this runs first. A failure keeps incoming and the record
        # for recover, and the service stays stopped: a migrated database must never run with the old program files.
        restore_state_from_incoming(target, reason, action)
    abort_swap(target, source_program)
    # The units of the restored tree: a v1.1.x tree restored after a failed migration has no runtime unit to start.
    restored_units = tree_units(installed_program(target))
    if unit_dir is not None:
        remove_unit_links(unit_dir, target, pending_links)  # links this transition created go with the new tree
        _reload_quietly()
    restore_reasons: list[str] = []
    restored = verified(target, active=active, health_seconds=health_seconds, check=check, sleep=sleep,
                        clock=clock, ready_timeout=ready_timeout, reasons=restore_reasons, units=restored_units)
    restore_reason = '; '.join(restore_reasons) or 'restore health check failed'
    entry = {'action': action, 'from': from_tag, 'to': to_tag,
             'result': TRANSITION_RESULTS[action][0 if restored else 1], 'reason': reason}
    if not restored:
        entry['restore_reason'] = restore_reason
    append_history(target, entry)
    _remove(record)
    if action == 'update':
        if active:
            state = 'restored and running' if restored else 'restored but NOT healthy; inspect the service'
        else:
            state = ('restored (service was stopped and is not started; its check passes)' if restored
                     else 'restored but its check FAILS; inspect the install')
        if not restored:
            state += f' ({restore_reason})'
        raise LifecycleError(f'update to {to_tag} failed its health check ({reason}); '
                             f'previous {from_tag or "version"} {state}')
    outcome = ('the current release was restored' if restored else
               f'the current release was restored but NOT healthy ({restore_reason})')
    raise LifecycleError(f'rollback to {to_tag} failed its health check ({reason}); {outcome}')


V2_FLOOR_TAG = 'v1.1.0'  # #127 V2: the first release that can take a V2 update; v1.0.x must go through v1.1.x first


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
        raise LifecycleError(
            f'pending V1.1 session(s) for {listed} run in your personal OpenCode, which V2 cannot observe or '
            'interrupt, and their session history is not migrated. A session may still be running in the personal '
            'OpenCode service even after its controller stops: stop it there before you rerun with '
            '--retire-legacy-sessions, which confirms that those sessions are stopped. Each task then restarts in a new '
            'managed session from its checkpoint. Nothing was changed.')
    return candidates


def _refuse_unconfirmed_legacy_markers(target: Path, before: str | None, confirmed: list[dict] | None) -> None:
    """The check of _legacy_retirement_plan again, after the drain and stop (#127 V2 2d).

    A cycle that started after the plan can leave a pending V1.1 marker behind when the drain stops the controller. V2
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
        raise LifecycleError(
            f'update refused after the stop: V1.1 session(s) for {listed} became pending while the controller drained. '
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
        raise LifecycleError(
            f'update refused: the legacy retirement request is unusable ({problem}). The installed release was not '
            'changed and nothing was stopped. An update would replace the previous release that the remedy needs. '
            + LEGACY_RETIRE_REMEDY)


def update(target: Path, repo: str, *, gh, tag: str | None = None, yes: bool = False, environ,
           ask=input, drain_timeout: float = DEFAULT_DRAIN_TIMEOUT, health_seconds: int = 30,
           check=None, sleep=time.sleep, clock=time.monotonic, ready_timeout: float = DEFAULT_READY_TIMEOUT,
           runtime_download=None, web_venv=provision_web_venv, unit_dir: Path | None = None,
           enforce_v2_floor: bool = False, retire_legacy_sessions: bool = False,
           record: bool = False) -> str:
    """Update target to a release. `enforce_v2_floor` (the CLI's `update --install-root`) refuses an installed release
    older than V2_FLOOR_TAG before anything is stopped; the library default keeps the existing behaviour.

    #127 V2 2d: when the installed release predates V2 and a pending marker belongs to a V1.1 session, the update
    refuses before anything is stopped unless `retire_legacy_sessions` is set. With it, the affected projects are
    written into the transition (see _transition) and the V2 controller retires those markers at its first start."""
    refuse_agent(environ, 'update')
    refuse_checkout(target, 'update')
    confirm(('Update AutoController from the latest release' if tag is None else f'Update AutoController to {tag}')
            + (f'. {LEGACY_RETIRE_CONFIRMATION}' if retire_legacy_sessions else ''),
            yes=yes, ask=ask)
    with operation(target):
        if not record:
            return _update_locked(target, repo, gh=gh, tag=tag, drain_timeout=drain_timeout,
                                  health_seconds=health_seconds, check=check, sleep=sleep, clock=clock,
                                  ready_timeout=ready_timeout, runtime_download=runtime_download,
                                  web_venv=web_venv, unit_dir=unit_dir, enforce_v2_floor=enforce_v2_floor,
                                  retire_legacy_sessions=retire_legacy_sessions)
        return _recorded(target, 'update', tag, lambda: _update_locked(
            target, repo, gh=gh, tag=tag, drain_timeout=drain_timeout, health_seconds=health_seconds,
            check=check, sleep=sleep, clock=clock, ready_timeout=ready_timeout, runtime_download=runtime_download,
            web_venv=web_venv, unit_dir=unit_dir, enforce_v2_floor=enforce_v2_floor,
            retire_legacy_sessions=retire_legacy_sessions))


def _recorded(target: Path, action: str, to_tag: str | None, run):
    """Run one update or rollback under lifecycle.lock with its progress record (#127 slice 3).

    The `running` write comes before `run` changes anything: if it cannot be written, the refusal is raised here and
    nothing is stopped. The final write cannot change the outcome. A successful `run` stays a success: if its
    `completed` write fails, the result is returned with a warning appended, because the install already changed. A
    failing run stays a failure: the original exception is re-raised unchanged even when its `failed` write fails.
    """
    from_tag = installed_version(target)
    started = time.time()
    write_action_record(target, action, 'running', from_tag=from_tag, to_tag=to_tag,
                        message=f'{action} is running', started=started)
    try:
        message = run()
    except BaseException as exc:
        try:
            write_action_record(target, action, 'failed', from_tag=from_tag, to_tag=to_tag,
                                message=str(exc) or exc.__class__.__name__, started=started, finished=time.time())
        except (OSError, LifecycleError):
            pass  # the original failure is what the caller must see; the 'running' record still shows the run
        raise
    try:
        # The tag on disk after the run is the outcome: a plain update names no tag up front (tag is None).
        installed = installed_version(target) or to_tag
        write_action_record(target, action, 'completed', from_tag=from_tag, to_tag=installed, message=message,
                            started=started, finished=time.time())
    except (OSError, LifecycleError) as exc:
        return f'{message}\nwarning: the progress record could not be updated ({exc.__class__.__name__}); the result above is the outcome'
    return message


def _update_locked(target: Path, repo: str, *, gh, tag, drain_timeout, health_seconds, check, sleep, clock,
                   ready_timeout, runtime_download, web_venv, unit_dir, enforce_v2_floor, retire_legacy_sessions) -> str:
    """The update under lifecycle.lock (taken by update). Returns the result line."""
    check_history(target)
    done_note = _discard_done(target)
    ensure_no_incoming(target)
    ensure_no_swap(target)
    ensure_no_record(target)
    staging = fresh_staging(target)
    stage = stage_release(gh, repo, staging, tag)
    before = installed_version(target)
    try:
        refuse_downgrade(target, stage['tag'])
        # #127 V2 item 4: the floor applies whenever the incoming release is V2, whichever CLI form is used. A
        # v1.x target keeps the library default, so the v1.0.0 -> v1.1.0 path still works.
        if enforce_v2_floor or _is_v2(stage['tag']):
            _refuse_below_v2_floor(target, stage['tag'])
        if before != stage['tag']:  # an identical release is a no-op below, never a pin conflict
            _refuse_unusable_legacy_request(target, before)
            engram_pin_gate(target, stage['src'], stage['tag'])  # every update, before any stop (item 4)
    except LifecycleError:
        _remove(staging)
        raise
    if before == stage['tag']:
        _remove(staging)
        return f'already at {before}; nothing to do{done_note}'
    # The new release's own list decides what is installed; read and validated before any stop.
    try:
        new_program = program_set(stage['src'])
        # Runtime packages and the web venv are provisioned before any stop or program swap: a failure
        # changes nothing (NB2 gives the web venv the same failure semantics as the runtime packages).
        install_runtime_packages(target, stage, repo, gh, runtime_download)
        web_venv(target, stage)
    except LifecycleError:
        _remove(staging)
        raise
    try:
        legacy = _legacy_retirement_plan(target, before, stage['tag'], retire_legacy_sessions)
        warnings = _transition(target, 'update', stage['src'], new_program, from_tag=before, to_tag=stage['tag'],
                               drain_timeout=drain_timeout, health_seconds=health_seconds, check=check,
                               sleep=sleep, clock=clock, ready_timeout=ready_timeout, unit_dir=unit_dir,
                               legacy_retire=legacy)
    finally:
        _remove(staging)
    # After the committed transition: the units this release added are enabled. Their failures are warnings only,
    # because the controller update is complete.
    link_notes = ''.join(f'\nwarning: {w}' for w in (warnings or []))
    # #127 V2 2d item 3: `--yes` skips the confirmation, so the result itself must say what was not migrated.
    retired_note = (f'\nlegacy V1.1 session(s) retired for {", ".join(c["name"] for c in legacy)}: their personal '
                    'OpenCode session history is NOT migrated; the flag confirmed those sessions are stopped (one '
                    'left running could work on the same checkout); each task restarts in a new managed session '
                    'from its checkpoint' if legacy else '')
    migration_note = _v2_migration_note() if _is_pre_v2(before) and _is_v2(stage['tag']) else ''
    return (f'updated {before or "unknown"} -> {stage["tag"]}{link_notes}{retired_note}{migration_note}'
            + _web_restart_note(target) + done_note)


def _is_pre_v2(tag: str | None) -> bool:
    """True for an installed release older than V2 (a v1.x tag). An unknown installed tag is not a v1.x release."""
    parsed = releases.version(tag)
    return parsed is not None and parsed < (2, 0, 0)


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


def rollback(target: Path, *, yes: bool = False, environ, ask=input, drain_timeout: float = DEFAULT_DRAIN_TIMEOUT,
             health_seconds: int = 30, check=None, sleep=time.sleep, clock=time.monotonic,
             ready_timeout: float = DEFAULT_READY_TIMEOUT, unit_dir: Path | None = None,
             restore_state: bool = False, record: bool = False) -> str:
    """Roll back to the kept previous release (decision 6).

    A previous release that reads the current controller.db is a program swap only: the current state is kept, and a
    copy of it is taken into incoming as for an update. A previous release that cannot read it is refused before any
    stop, unless `restore_state` (rollback --restore-state) puts the previous release's own state copy back with its
    program files. That copy is the only state a rollback can restore, and it loses everything since the update.
    """
    refuse_agent(environ, 'rollback')
    refuse_checkout(target, 'rollback')
    confirm('Roll back AutoController to the previous installed release' if not restore_state
            else RESTORE_STATE_CONFIRMATION, yes=yes, ask=ask)
    previous = target / 'rollback' / 'previous'
    if not previous.is_dir():
        raise LifecycleError('no previous release is kept; nothing to roll back to')
    with operation(target):
        if not record:
            return _rollback_locked(target, previous, drain_timeout=drain_timeout,
                                    health_seconds=health_seconds, check=check, sleep=sleep, clock=clock,
                                    ready_timeout=ready_timeout, unit_dir=unit_dir, restore_state=restore_state)
        return _recorded(target, 'rollback', installed_version(previous), lambda: _rollback_locked(
            target, previous, drain_timeout=drain_timeout, health_seconds=health_seconds, check=check,
            sleep=sleep, clock=clock, ready_timeout=ready_timeout, unit_dir=unit_dir, restore_state=restore_state))


def _rollback_locked(target: Path, previous: Path, *, drain_timeout, health_seconds, check, sleep, clock,
                     ready_timeout, unit_dir, restore_state) -> str:
    """The rollback under lifecycle.lock (taken by rollback). Returns the result line."""
    check_history(target)
    done_note = _discard_done(target)
    ensure_no_swap(target)
    before = installed_version(target)
    target_version = _read_json(previous / 'VERSION')
    target_tag = target_version.get('tag') if isinstance(target_version, dict) else None
    # Every read that can refuse happens before the service is stopped.
    prev_program, prev_absent = snapshot_program(previous)
    state_source = None
    if restore_state:
        state_source = _previous_state_copy(target, previous)
    else:
        # #127 R9: without --restore-state the state stays as it is, so the kept release must still read the active
        # Engram. Refused before any stop.
        _rollback_engram_gate(target, previous, target_tag)
    # #127 V2 2d: a leftover request is removed in _transition when a rollback to a release older than V2 commits, so a
    # refused or failed rollback keeps it (item 6), and so does a rollback to another V2 release.
    warnings = _transition(target, 'rollback', previous, prev_program, source_absent=prev_absent,
                           from_tag=before, to_tag=target_tag, drain_timeout=drain_timeout,
                           health_seconds=health_seconds, check=check, sleep=sleep, clock=clock,
                           ready_timeout=ready_timeout, unit_dir=unit_dir, state_source=state_source)
    return (f'rolled back {before or "unknown"} -> {target_tag or "unknown"}'
            + ''.join(f'\nwarning: {w}' for w in (warnings or [])) + _web_restart_note(target) + done_note)


def _present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


# #127 slice 3: the progress record of a web-started update or rollback. It lives under updates/, which no state copy,
# restore, program swap or prune touches, so it survives both. Written by the CLI action only (never by the web).
ACTION_RECORD = Path('updates') / 'action.json'
ACTION_RECORD_SCHEMA = 1


def write_action_record(target: Path, action: str, status: str, *, from_tag: str | None, to_tag: str | None,
                        message: str, started: float, finished: float | None = None):
    """updates/action.json, atomically, 0600: action, tags, status, times and one message line. The message is the
    result or failure text, which can name install paths and gh stderr, so the web reads it only through
    management.updates_status, which redacts it (no secret reaches the browser)."""
    path = target / ACTION_RECORD
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write_json(path, {'schema': ACTION_RECORD_SCHEMA, 'action': action, 'status': status, 'from': from_tag,
                       'to': to_tag, 'message': str(message)[:2000], 'started': started, 'finished': finished})


def read_action_record(target: Path) -> dict | None:
    """The progress record, or None when absent or unreadable (a status read never raises for it)."""
    doc = _read_json(target / ACTION_RECORD)
    return doc if isinstance(doc, dict) and doc.get('schema') == ACTION_RECORD_SCHEMA else None


def _record_program(program: dict) -> dict:
    """The incoming program set as the transition record stores it: the PROGRAM.json lists, by kind."""
    return {kind: list(program[kind]) for kind in ('executable', 'data', 'dirs')}


def _program_from_record(doc: dict) -> dict | None:
    """The program set a transition record names, validated with the PROGRAM.json rules (#127).

    None for a record without the field (older records, and a bare v1.0.0 rollback/incoming has no record at all).
    A present field that is not a valid set refuses. Names drive deletion, so nothing is read past these checks.
    """
    if 'programs' not in doc:
        return None
    raw = doc['programs']
    if not isinstance(raw, dict):
        raise LifecycleError('updates/transition.json programs is not a program set; nothing was stopped')
    # The same validator as PROGRAM.json: schema, exact keys, list types, safe names, then the duplicate and
    # release_artifacts.py checks. The record's set is wrapped as a schema-2 document so no second validator exists.
    doc_like = {'schema': PROGRAM_JSON_SCHEMAS[-1], **raw}
    try:
        return _check_program(_program_from_release_json(doc_like, 'transition record'), 'transition record')
    except LifecycleError as exc:
        raise LifecycleError(f'updates/transition.json programs is invalid ({exc}); nothing was stopped') from exc


def _read_record(target: Path) -> dict | None:
    """The transition record, or None when absent. A present but unreadable record refuses (fail closed)."""
    path = target / storage.TRANSITION_RECORD
    if not _present(path):
        return None
    doc = _read_json(path)
    if (not isinstance(doc, dict) or doc.get('action') not in TRANSITION_RESULTS
            or doc.get('phase') not in ('staged', 'committing')):
        raise LifecycleError('updates/transition.json is unreadable or has an unknown action/phase; '
                             'inspect it before recovering')
    return doc


def recover(target: Path, *, yes: bool = False, environ, ask=input, drain_timeout: float = DEFAULT_DRAIN_TIMEOUT,
            health_seconds: int = 30, check=None, sleep=time.sleep, clock=time.monotonic,
            ready_timeout: float = DEFAULT_READY_TIMEOUT, unit_dir: Path | None = None) -> str:
    """Finish or undo an interrupted version transition (`rollback --recover` or `update --recover`).

    staged (a record in phase staged, or a bare v1.0.0 rollback/incoming): restore incoming, verify, clear the record.
    committing: the install already is the target. Finish the store move (incoming -> previous) if it is still
    pending, verify only when the service was active, then clear the record.
    A leftover v1.0.0 previous.old is deleted. A leftover rollback/swap is refused (v1.0.0 shape).
    Each step is idempotent: a crash at any point is finished by the next call.
    """
    refuse_agent(environ, 'recover')
    refuse_checkout(target, 'recover')
    confirm('Recover the interrupted version transition', yes=yes, ask=ask)
    record_path = target / storage.TRANSITION_RECORD
    incoming = target / storage.ROLLBACK_INCOMING
    aside = target / 'rollback' / 'previous.old'
    with operation(target):
        done_note = _discard_done(target)
        ensure_no_swap(target)
        doc = _read_record(target)
        if doc is None and not _present(incoming):
            if not _present(aside):
                raise LifecycleError('nothing to recover: no transition record, rollback/incoming or previous.old')
            version = installed_version(target)
            _remove(aside)
            append_history(target, {'action': 'rollback', 'from': version, 'to': version, 'result': 'recovered'})
            return 'removed the leftover previous.old; the transition had already completed' + done_note
        # #127 R8: a controller unit that another install owns refuses before anything is changed or stopped, in both the
        # committing and the staged branch.
        refuse_foreign_controller_unit(unit_dir, target)
        if doc is not None and doc['phase'] == 'committing':
            # Changes no program file. Verification and any start happen only for a service that was active.
            active = bool(doc.get('service_active'))
            if _present(incoming):
                commit_swap(target)
            if doc['action'] == 'rollback':
                _drop_legacy_request_below_v2(target, installed_version(target))
            if active:
                reasons: list[str] = []
                if not verified(target, active=True, units=tree_units(installed_program(target)),
                                health_seconds=health_seconds, check=check, sleep=sleep,
                                clock=clock, ready_timeout=ready_timeout, reasons=reasons):
                    _stop_unhealthy(target, units=tree_units(installed_program(target)))
                    raise LifecycleError('the committed transition is NOT healthy and the service is NOT running '
                                         f'({"; ".join(reasons) or "health check failed"}); '
                                         'transition record kept; inspect before retrying')
            # A crash after commit may have skipped the enable of the units this transition linked (item 3).
            # #127: a crash after commit_swap skipped the retirement of the units the installed tree does not declare.
            enable_notes = ''
            if unit_dir is not None:
                enable_notes += ''.join(f'\nwarning: {w}' for w in _retire_undeclared_units(unit_dir, target))
            if unit_dir is not None and doc.get('links'):
                enable_notes += ''.join(f'\nwarning: {w}' for w in _enable_new_units(doc['links'],
                                                                                   service_active=active))
            record_path.unlink(missing_ok=True)
            _remove(aside)
            append_history(target, {'action': doc['action'], 'from': doc.get('from'),
                                    'to': installed_version(target), 'result': 'recovered'})
            return ('finished the committed transition; service left ' + ('running' if active else 'stopped')
                    + enable_notes + _web_restart_note(target) + done_note)
        # staged: the install may hold a partial set; incoming is the only copy of what it replaced.
        from_tag = doc.get('from') if doc else installed_version(incoming)
        state_copy = None
        # #127: the set this transition installed comes from its record. A record without it, or a bare v1.0.0 incoming
        # with no record, falls back to the install's own set and this release's (validated before anything stops).
        recorded = _program_from_record(doc) if doc is not None else None
        attempted = recorded if recorded is not None else _union_program(installed_program(target), current_program())
        if _present(incoming):
            snapshot_program(incoming)  # every read that can refuse happens before the service is stopped
            installed_program(target)
            # Decision 7 (verifier M2): only a transition record makes a state restore possible. A bare incoming (a
            # v1.0.0 leftover) is program files only. Its state is never restored, so the live DB is gated as before.
            if doc is not None:
                # H2: a complete copy is restored with the program files, so the gate is the copy's database (its
                # schema, read from the snapshot record), not the live one. Without a copy the live database is gated.
                state_copy = _complete_state_copy(target, incoming)
            if state_copy is not None:
                # N2: the gate reads the copy's own controller.db, not the schema the snapshot recorded (which is
                # only what the live database said when the copy was taken). A disagreement, or a copy database that
                # cannot be read, refuses before anything is stopped.
                recorded = snapshot_state(incoming)['state_db_schema']
                copy_db = state_copy / storage.DB_NAME
                actual = None  # no controller.db in the copy (a fresh install copied before any database existed)
                if copy_db.exists():
                    try:
                        actual = _db_user_version(copy_db)
                    except LifecycleError as exc:
                        raise LifecycleError(f'recover refused: cannot read the state copy\'s controller.db ({exc}); '
                                             'nothing was stopped') from exc
                if actual != recorded:
                    raise LifecycleError(f'recover refused: the state copy\'s controller.db is '
                                         f'{"absent" if actual is None else f"schema {actual}"} but its snapshot records '
                                         f'{recorded}; nothing was stopped')
                if actual is not None:
                    allowed = target_schema_read_write(incoming)
                    if allowed is None or actual not in allowed:
                        raise LifecycleError(f'recover refused: the incoming release cannot read the state copy\'s '
                                             f'controller.db schema {actual}; nothing was stopped')
            else:
                ensure_database_compatible(target, incoming, 'recover')
        # Decision 1 (verifier M3): recover stops the controller, so a loaded apply or onboarding run refuses first.
        ensure_no_transient_unit('recover')
        # The units to stop are the install's own and the recorded set's: a copy may have started either. A unit the
        # copy has not yet linked reads as inactive, and stop_service tolerates that (see stop_service).
        held_units = tree_units(_union_program(installed_program(target), attempted))
        was_active = _stop_after_drain(target, drain_timeout, sleep, clock, units=held_units)
        # The record says whether the service ran before the transition; a crash may have stopped it since.
        active = bool(doc['service_active']) if doc else was_active
        _drop_legacy_request_below_v2(target, from_tag)  # from_tag is the release this restores
        if state_copy is not None:
            # Before abort_swap: the copy lives in incoming, which abort_swap removes. A failure keeps incoming and the
            # record and leaves the service stopped, as for a failed update restore.
            restore_state_copy(target, state_copy, 'recover could not restore the controller state from the copy; the '
                                                   'service was left stopped and the transition record kept')
        abort_swap(target, attempted)
        problems = manifest_problems(target)
        if problems:
            raise LifecycleError('tree fails MANIFEST verification (service left stopped); transition record kept: '
                                 + '; '.join(problems[:3]))
        # Links the interrupted transition created (named in its record) belong to the tree being removed (item 3).
        # Only links still pointing into this install are removed. The restored tree's own units start below.
        restored_units = tree_units(installed_program(target))
        if unit_dir is not None and doc is not None and doc.get('links'):
            remove_unit_links(unit_dir, target, [n for n in doc['links'] if n not in restored_units])
            _reload_quietly()
        reasons = []
        ok = verified(target, active=active, health_seconds=health_seconds, check=check, sleep=sleep, clock=clock,
                      ready_timeout=ready_timeout, reasons=reasons, units=restored_units)
        if not ok:
            reason = '; '.join(reasons) or 'health check failed'
            _stop_unhealthy(target, units=restored_units)
            raise LifecycleError('recovered files were restored (transition record kept) but the service is NOT '
                                 f'running: the tree failed its health check ({reason}); inspect before retrying')
        record_path.unlink(missing_ok=True)
        _remove(aside)
        # The record names the interrupted transition (from -> to); a bare incoming has only its snapshot's version.
        append_history(target, {'action': doc['action'] if doc else 'update', 'from': from_tag,
                                'to': doc.get('to') if doc else installed_version(target), 'result': 'recovered'})
    return ('recovered the interrupted transition; service left ' + ('running' if active else 'stopped')
            + _web_restart_note(target) + done_note)


def check_history(target: Path):
    """Refuse before any change when history is unreadable: a record must never be lost after a swap."""
    path = target / 'updates' / 'history.json'
    if path.exists() and not isinstance(_read_json(path), list):
        raise LifecycleError('updates/history.json is unreadable; refusing to overwrite it')


def append_history(target: Path, entry: dict):
    """Append one record to updates/history.json."""
    path = target / 'updates' / 'history.json'
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_history(target)
    history = _read_json(path) if path.exists() else []
    history.append({**entry, 'at': int(time.time())})
    _write_json(path, history)


# ---- uninstall ----------------------------------------------------------------------
# Removes only what install.sh and the lifecycle commands create: program files, the unit
# and CLI links when they point into this install, updates/, rollback/ and lifecycle.lock.
# config.json, state/ and checkouts are kept unless --purge (which never skips its typed word).

PURGE_WORD = 'purge'


def _owned_link(link: Path, target: Path) -> bool:
    """True only for a symlink whose destination lies inside the install root."""
    if not link.is_symlink():
        return False
    try:
        dest = Path(os.readlink(link))
    except OSError:
        return False
    if not dest.is_absolute():
        dest = link.parent / dest
    return dest.resolve().is_relative_to(target.resolve())


def _daemon_reload():
    try:
        code = subprocess.run(['systemctl', '--user', 'daemon-reload'], capture_output=True,
                              timeout=120, check=False).returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LifecycleError(f'systemctl daemon-reload failed: {exc}') from exc
    if code != 0:
        raise LifecycleError('systemctl daemon-reload failed; run it manually')


def _reload_quietly():
    """daemon-reload on the restore path: a failure is reported but never hides the error that caused the restore.

    The unit files were restored with the program files, so a reload that fails here leaves systemd with stale
    unit definitions; the caller's error names the cause and the operator runs `systemctl --user daemon-reload`."""
    try:
        _daemon_reload()
    except LifecycleError:
        pass


def _enable_new_units(names, *, service_active: bool = True) -> list[str]:
    """After a committed transition: enable each unit this transition linked, so it persists across reboot (item 3).

    #127 R7: `--now` starts the unit, so it is used only when the service was active before the transition. A service
    the record says was not active is enabled without `--now` (it stays stopped). The warning names the command used.
    Each failure is a warning naming the manual command, never an error: the controller update is complete. The web
    unit keeps its own enable step (_enable_new_web_unit, always `enable --now`) and is not enabled twice."""
    warnings: list[str] = []
    verb = ['enable', '--now'] if service_active else ['enable']
    for unit in names:
        if unit == WEB_UNIT:
            warnings.extend(_enable_new_web_unit())
            continue
        command = ' '.join(['systemctl', '--user', *verb, unit])
        try:
            code = subprocess.run(['systemctl', '--user', *verb, unit], capture_output=True,
                                  timeout=120, check=False).returncode
        except (OSError, subprocess.TimeoutExpired) as exc:
            warnings.append(f'{command} failed: {exc}; run it by hand')
            continue
        if code != 0:
            warnings.append(f'{command} failed (exit {code}); run it by hand')
    return warnings


def uninstall(target: Path, *, unit_dir: Path, bin_dir: Path, environ, yes: bool = False, purge: bool = False,
              ask=input, drain_timeout: float = DEFAULT_DRAIN_TIMEOUT, sleep=time.sleep,
              clock=time.monotonic) -> str:
    refuse_agent(environ, 'uninstall')
    refuse_checkout(target, 'uninstall')
    if purge:
        # --yes never bypasses this: the operator must type the word, or nothing changes.
        try:
            typed = ask(f'Type {PURGE_WORD} to also delete config.json and state/: ')
        except EOFError:
            typed = ''
        if typed.strip() != PURGE_WORD:
            raise LifecycleError('purge not confirmed; nothing changed')
    confirm('Uninstall AutoController program files', yes=yes, ask=ask)
    with operation(target):
        _stop_after_drain(target, drain_timeout, sleep, clock)
        if systemctl('disable') != 0:
            raise LifecycleError('systemctl disable failed; program files left in place')
        if _owned_link(unit_dir / RUNTIME_UNIT, target) and systemctl('disable', '--now', unit=RUNTIME_UNIT) != 0:
            raise LifecycleError('systemctl disable --now of the runtime service failed; program files left in place')
        if _owned_link(unit_dir / WEB_UNIT, target) and systemctl('disable', '--now', unit=WEB_UNIT) != 0:
            raise LifecycleError('systemctl disable --now of the web service failed; program files left in place')
        for link in (unit_dir / UNIT, unit_dir / RUNTIME_UNIT, unit_dir / WEB_UNIT, bin_dir / 'autocontroller'):
            if _owned_link(link, target):
                link.unlink()
        for name in ra.EXECUTABLE_PROGRAM_FILES + ra.DATA_PROGRAM_FILES + ra.GENERATED_FILES:
            (target / name).unlink(missing_ok=True)
        for name in ra.DATA_PROGRAM_DIRS + ('updates', 'rollback', 'runtime'):
            _remove(target / name)
        if purge:
            (target / 'config.json').unlink(missing_ok=True)
            _remove(target / 'state')
        _daemon_reload()
    # Removed last: lifecycle.lock is only meaningful while the operation above holds it.
    (target / LIFECYCLE_LOCK).unlink(missing_ok=True)
    kept = ['checkouts under ~/repositories'] if purge else ['config.json', 'state/', 'checkouts under ~/repositories']
    return ('uninstalled program files; kept: ' + ', '.join(kept) +
            '. To reinstall: bash install.sh from a checkout, then autocontroller add')


# ---- install integrity, status and doctor (read-only) ----------------------------------
# Nothing here creates, locks or writes a file. updates/, rollback/ and lifecycle.lock are
# managed install-root entries: status reports them, doctor flags only interrupted leftovers.

def _digest(path: Path) -> str | None:
    if path.is_symlink() or not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def manifest_problems(target: Path) -> list[str]:
    """Release installs: every file in MANIFEST.sha256 must still match. Extra files are ignored.

    A source checkout has no MANIFEST.sha256 and yields no problems here.
    """
    manifest = target / 'MANIFEST.sha256'
    if not manifest.exists() and not manifest.is_symlink():
        return []
    if manifest.is_symlink() or not manifest.is_file():
        return ['MANIFEST.sha256 is not a regular file']
    try:
        text = manifest.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        return ['MANIFEST.sha256 is unreadable']
    listed: dict[str, str] = {}
    for line in text.splitlines():
        match = re.fullmatch(r'([0-9a-f]{64})  (.+)', line)
        if not match:
            return ['MANIFEST.sha256 has a malformed line']
        listed[match.group(2)] = match.group(1)
    problems = []
    # The verified tree's OWN program set (N6): never this running release's lists. Unreadable is a problem and
    # fails closed for the coverage and directory checks, but the digest checks still run over the manifest.
    try:
        own_program = installed_program(target)
    except LifecycleError as exc:
        problems.append(str(exc))
        own_program = {'executable': (), 'data': (), 'dirs': ()}
    installed = _installed_names(target, listed, own_program)
    for name, digest in sorted(listed.items()):
        if Path(name).is_absolute() or '..' in Path(name).parts:
            problems.append(f'manifest names an unsafe path: {name}')
        elif name in installed and _digest(target / name) != digest:
            problems.append(f'modified or missing: {name}')
    # Files only: program directories are covered by the manifest entries inside them (see _installed_names).
    for name in own_program['executable'] + own_program['data']:
        if name not in listed:
            problems.append(f'program file not covered by manifest: {name}')
    for name in sorted(_dir_files(target) - set(listed)):
        problems.append(f'unexpected file in installed program directory: {name}')
    return problems


def _dir_files(target: Path) -> set[str]:
    """Every file or link under the installed program directories (skills/, standards/, tests/)."""
    found: set[str] = set()
    for name in ra.DATA_PROGRAM_DIRS:
        base = target / name
        if base.is_symlink():
            found.add(name)  # a link where a program directory belongs is never expected
            continue
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            links = [d for d in dirnames if (Path(dirpath) / d).is_symlink()]
            for leaf in filenames + links:
                found.add((Path(dirpath) / leaf).relative_to(target).as_posix())
    return found


def _installed_names(target: Path, listed: dict[str, str], own: dict) -> set[str]:
    """The installed set: program files, manifest entries inside program directories, and files found there."""
    names = set(own['executable'] + own['data'])
    names |= {n for n in listed if n.split('/', 1)[0] in own['dirs']}
    names |= _dir_files(target)
    # Generated release files (VERSION, PROGRAM.json) are installed too: a listed one must still match.
    names |= {n for n in listed if n in ra.GENERATED_FILES}
    return names


def diagnose(target: Path, *, unit_dir: Path, bin_dir: Path) -> tuple[list[str], list[str]]:
    """Return (failures, warnings) for the installed copy. Read-only.

    Failures: modified program files, a dangling link into this install, an interrupted
    rollback/incoming (updates are refused until it is inspected).
    Warnings: missing or foreign links, interrupted staged directories, a leftover drain
    request (workers park while it exists), a recorded memory failure.
    """
    failures = manifest_problems(target)
    warnings: list[str] = []
    links = [('unit link', unit_dir / UNIT), ('CLI link', bin_dir / 'autocontroller')]
    if (target / RUNTIME_UNIT).exists() or (unit_dir / RUNTIME_UNIT).is_symlink():
        # Only a release that ships the runtime unit is expected to link it (older trees have none).
        links.insert(1, ('runtime unit link', unit_dir / RUNTIME_UNIT))
    for label, link in links:
        if link.is_symlink() and not link.exists():
            (failures if _owned_link(link, target) else warnings).append(f'{label} is dangling: {link}')
        elif link.is_symlink() and not _owned_link(link, target):
            warnings.append(f'{label} points outside this install (left alone): {link}')
        elif not link.is_symlink():
            warnings.append(f'{label} is missing: {link}')
    for name in ra.DATA_PROGRAM_DIRS:
        if (target / f'.{name}.new').exists():
            warnings.append(f'interrupted install left .{name}.new; reinstall or remove it')
    if (target / 'rollback' / 'incoming').exists() or (target / 'rollback' / 'incoming').is_symlink():
        failures.append('rollback/incoming exists: an earlier transition did not finish; ' + RECOVER_HINT)
    if (target / 'rollback' / 'swap').exists() or (target / 'rollback' / 'swap').is_symlink():
        failures.append('rollback/swap exists (v1.0.0 leftover): resolve it with the installed release\'s '
                        '`autocontroller rollback --recover` before updating or rolling back')
    aside = target / 'rollback' / 'previous.old'
    if aside.exists() or aside.is_symlink():
        # A leftover aside copy with no swap: the rollback finished, only the old store was not removed.
        # `rollback --recover` deletes it; it changes no program file, so it is a warning.
        warnings.append('rollback/previous.old is left over from an interrupted rollback; '
                        'run `autocontroller rollback --recover` to remove it')
    request = target / 'state' / DRAIN_REQUEST
    if os.path.lexists(request):
        # S2: a request counts only while its updater holds lifecycle.lock. Without the lock it is
        # stale: the controller ignores it, and a human must remove it.
        if _lifecycle_lock_held(target / LIFECYCLE_LOCK):
            warnings.append('state/drain.request exists and an update holds lifecycle.lock: workers are draining')
        else:
            failures.append(f'stale state/drain.request (no operation holds lifecycle.lock): '
                            f'remove it with: rm {request}')
    if (target / 'state' / 'memory' / 'failure').exists():
        warnings.append('memory failure marker recorded (state/memory/failure); memory is blocked')
    warnings.extend(legacy_request_lines(target))  # #127 V2 2d: pending until the V2 controller's next start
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
    return failures, []


GITHUB_API_STALE_SECONDS = 900


def _iso_utc(stamp: float) -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(stamp))


def _store_view(store: storage.Store, loader: str, *args):
    """One status view read through an open read-only Store; None when unreadable."""
    try:
        return getattr(store, loader)(*args)
    except (storage.StorageError, sqlite3.Error, ValueError, TypeError, KeyError):
        return None


def _status_store_load(db_path: Path, loader: str):
    """Read one status view from controller.db with a read-only connection; None when missing or unreadable.

    Never creates, migrates or writes the database: status readers must not change state.
    """
    try:
        store = storage.Store(db_path, readonly=True)
    except (storage.StorageError, sqlite3.Error, OSError):
        return None
    try:
        return _store_view(store, loader)
    finally:
        store.close()


def github_api_lines(db_path: Path, now: float | None = None) -> list[str]:
    """Read-only GitHub budget view from controller.db. No API call; stale or missing data is said so."""
    return budget_lines(_status_store_load(Path(db_path), 'load_budget'), now)


def budget_lines(data, now: float | None = None) -> list[str]:
    """Format a loaded GitHub budget snapshot (None when unreadable) for status."""
    if not isinstance(data, dict):
        return ['github api: unknown (no state recorded yet)']
    now = time.time() if now is None else now
    saved = data.get('saved_at')
    age = now - float(saved) if isinstance(saved, (int, float)) else None
    freshness = 'unknown' if age is None else ('stale' if age > GITHUB_API_STALE_SECONDS else 'fresh')
    lines = [f'github api state: {freshness}' + (f' (saved {int(age)}s ago)' if age is not None else '')]
    resources = data.get('resources') if isinstance(data.get('resources'), dict) else {}
    for name in ('core', 'graphql', 'search'):
        obs = resources.get(name) if isinstance(resources.get(name), dict) else {}
        reset = obs.get('reset')
        # controller.db stores epoch times as REAL; show whole seconds as before (1900, not 1900.0).
        if isinstance(reset, float) and reset.is_integer():
            reset = int(reset)
        observed = obs.get('observed_at')
        seen = _iso_utc(float(observed)) if isinstance(observed, (int, float)) else 'unknown'
        resource_age = now - float(observed) if isinstance(observed, (int, float)) else None
        note = ' (unknown freshness)' if resource_age is None else (
            ' (stale)' if resource_age > GITHUB_API_STALE_SECONDS else '')
        lines.append(f'github {name}{note}: remaining {obs.get("remaining", "unknown")}/{obs.get("limit", "unknown")}'
                     f', reset {reset if reset is not None else "unknown"}, observed {seen}')
    cooldowns = data.get('cooldowns') if isinstance(data.get('cooldowns'), dict) else {}
    for name, entry in sorted(cooldowns.items()):
        until = float(entry.get('until', 0)) if isinstance(entry, dict) else 0
        if until > now:
            lines.append(f'github cooldown {name}: until {time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(until))}')
    hour = int(now // 3600)
    counters = data.get('counters') if isinstance(data.get('counters'), dict) else {}
    for project, buckets in sorted(counters.items()):
        if not isinstance(buckets, dict):
            continue
        cur = [b for b in (buckets.get(str(h)) for h in (hour - 1, hour)) if isinstance(b, dict)]
        totals = {k: sum(int(b.get(k, 0)) for b in cur) for k in ('cli', 'http', 'no_headers')}
        # A zero point count is only meaningful once GraphQL points were recorded; before that it is unmeasured.
        points = ('not measured' if not any('points' in b for b in cur)
                  else str(sum(int(b.get('points', 0)) for b in cur)))
        note = '' if freshness == 'fresh' else ' (stale)'
        lines.append(f'project {project} current and previous UTC hour{note}: gh CLI invocations {totals["cli"]}; '
                     f'HTTP requests (measured) {totals["http"]} (partial); invocations without headers {totals["no_headers"]}; '
                     f'GraphQL points (reported by GitHub for controller queries) {points} (partial)')
    return lines


STATUS_REASON_LIMIT = 120
VERIFY_PHASES = ('ci', 'merge', 'postmerge')
RECOVERY_STATUS_PHASES = ('code', 'repair')
# Fixed, secret-free reason for a checkpoint held only by the shared AI availability gate (no detail is exposed).
QUOTA_WAIT_REASON = 'availability probe pending'


def _disabled_projects(target: Path) -> set[str]:
    """Names of projects whose config entry says `enabled: false`. Unreadable config disables nothing here."""
    doc = _read_json(target / 'config.json')
    if not isinstance(doc, dict) or not isinstance(doc.get('projects'), list):
        return set()
    # Any falsy value disables, exactly as the controller's worker gate (`if not p.get("enabled", True)`) does.
    return {p['name'] for p in doc['projects']
            if isinstance(p, dict) and not p.get('enabled', True) and isinstance(p.get('name'), str)}


def _quota_blocked(store: storage.Store) -> bool:
    """Read-only mirror of the controller's shared AI availability gate: True when controller.db blocks paid work.

    Reuses ai_quota's own predicate, so the rule is not duplicated. Unreadable state is not a block
    here (status reads never fail the command); the controller itself stays the authority.
    """
    raw = _store_view(store, 'load_quota')
    if raw is None:
        return False
    try:
        return bool(ai_quota.is_blocked(ai_quota.validate_state(raw)))
    except Exception:
        return False


def _project_views(store: storage.Store, name: str) -> dict:
    """The per-project inputs of project_state, all read through the one status Store."""
    return {'checkpoint': store.load_checkpoint(name), 'marker': store.load_marker(name),
            'retries': store.load_retries(name), 'recovery': store.load_recovery(name)}


def _open_status_store(db_path: Path):
    """(Store, None) for a readable controller.db, else (None, 'not activated yet' | 'unreadable')."""
    if not db_path.is_file():
        return None, 'not activated yet'
    try:
        store = storage.Store(db_path, readonly=True)
    except (storage.StorageError, sqlite3.Error, OSError):
        return None, 'unreadable'
    if _store_view(store, 'load_projects') is None:
        store.close()
        return None, 'unreadable'
    return store, None


def _db_status_lines(target: Path, disabled: set[str]) -> list[str]:
    """Project and GitHub budget lines from ONE read-only Store. Legacy JSON is never read here."""
    store, problem = _open_status_store(target / 'state' / storage.DB_NAME)
    if store is None:
        return [f'project state: controller.db {problem}', *budget_lines(None)]
    try:
        names = [p['name'] for p in _store_view(store, 'load_projects') if p['removed_at'] is None]
        quota_blocked = _quota_blocked(store)
        lines = []
        for name in names:
            views = _project_views(store, name)
            checkpoint = views['checkpoint']
            phase = checkpoint.get('phase', 'unknown') if checkpoint else 'idle'
            pending = ' (wrapper execution pending)' if views['marker'] is not None else ''
            lines.append(f'project {name}: phase {phase}{pending}')
            lines.append(f'project {name}: state '
                         f'{project_state(views, disabled=name in disabled, quota_blocked=quota_blocked)}')
        if not names:
            lines.append('projects: none with state')
        lines.extend(budget_lines(_store_view(store, 'load_budget')))
        return lines
    except (storage.StorageError, sqlite3.Error, ValueError, TypeError, KeyError):
        return ['project state: controller.db unreadable', *budget_lines(None)]
    finally:
        store.close()


def project_state(views: dict, *, disabled: bool = False, quota_blocked: bool = False, now: float | None = None) -> str:
    """One derived execution state per project, computed from existing files only (no persisted state machine).

    Decision order: DISABLED, then RUNNING (a present wrapper marker: an admitted run whose settlement the controller
    has not yet reconciled; the marker is not proof that OpenCode is live), then WAITING (a retry in the future), then
    VERIFYING (ci/merge/postmerge), then WAITING for the shared AI availability check (code/repair only), then RECOVERING
    (code/repair with recovery evidence), then DUE (code/repair with no retry, block or marker: the next pass
    reconciles it), else IDLE. The retry reason is bounded and secret-free; the quota reason is a fixed string.
    """
    if disabled:
        return 'DISABLED'
    now = time.time() if now is None else now
    checkpoint = views.get('checkpoint') if isinstance(views.get('checkpoint'), dict) else {}
    phase = checkpoint.get('phase')
    if views.get('marker') is not None:
        # The wrapper's unreleased execution: settlement is not reconciled yet.
        return 'RUNNING'
    retries = views.get('retries') if isinstance(views.get('retries'), dict) else {}
    key = f"{checkpoint.get('kind')}:{checkpoint.get('number')}" if checkpoint else 'selection:0'
    entry = retries.get(key) if isinstance(retries.get(key), dict) else None
    if entry is not None:
        try:
            until = float(entry.get('until', 0))
        except (TypeError, ValueError):
            until = 0.0
        if until > now:
            reason = str(entry.get('reason') or 'retry scheduled')[:STATUS_REASON_LIMIT]
            when = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(until))
            return f'WAITING until {when} ({reason})'
    if phase in VERIFY_PHASES:
        # ci/merge/postmerge reconcile through a block: no agent session starts there.
        return 'VERIFYING'
    if quota_blocked and phase in RECOVERY_STATUS_PHASES:
        # code/repair never start a paid run while the shared quota is blocked.
        return f'WAITING for the shared AI availability check ({QUOTA_WAIT_REASON})'
    if phase in RECOVERY_STATUS_PHASES and (entry is not None or views.get('recovery')):
        return 'RECOVERING'
    if phase is None:
        return 'IDLE'
    if phase in RECOVERY_STATUS_PHASES and entry is None:
        # Due: no retry, no block and no marker. The next controller pass reconciles it; nothing is in flight.
        return 'DUE'
    return 'RUNNING'


def _agents_status_line(target: Path) -> str:
    """One line for the native roles that have no model, or '' when every role is assigned.

    Read-only, and it never raises: an unreadable managed config or database, or a database still at schema 1
    (the import has not run), says unknown instead of listing every role as unassigned.
    """
    try:
        import management  # lazy: management imports lifecycle at module level
        import native_agents  # lazy: a tree without native_agents.py must still load lifecycle (update recovery)
        rows = storage.read_role_models_checked(target / 'state' / storage.DB_NAME)
        _raw, doc = management._read_managed(target)
        if rows is None:
            return 'native agents: unknown (controller.db is missing, unreadable or not yet upgraded)'
        missing = native_agents.unassigned_roles(rows, doc)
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
    lines = [f'version: {installed_version(target) or "unknown"}',
             f'service: {service}']
    rollback = _read_json(target / 'rollback' / 'previous' / 'VERSION')
    kept = rollback.get('tag') if isinstance(rollback, dict) else None
    lines.append(f'previous kept for rollback: {kept or "none"}')
    if (target / 'rollback' / 'incoming').exists():
        lines.append('rollback/incoming: present (an earlier transition did not finish; ' + RECOVER_HINT + ')')
    reason = storage.transition_pending(target)
    if reason:
        lines.append(f'transition: awaiting commit/recovery ({reason})')
        doc = _read_json(target / storage.TRANSITION_RECORD)
        if isinstance(doc, dict):
            lines.append(f'transition record: action={doc.get("action")} phase={doc.get("phase")} '
                         f'from={doc.get("from")} to={doc.get("to")}')
    lines.extend(legacy_request_lines(target))
    lines.extend(_db_status_lines(target, _disabled_projects(target)))
    agents = _agents_status_line(target)
    if agents:
        lines.append(agents)
    drain = [n for n in (DRAIN_REQUEST, DRAIN_READY) if (target / 'state' / n).exists()]
    lines.append(f'drain files: {", ".join(drain) or "none"}')
    failure = target / 'state' / 'memory' / 'failure'
    lines.append(f'memory failure marker: {"present" if failure.exists() else "none"}')
    try:
        lines.extend(engram_lines(engram_diagnostics(target, unit=unit)))
    except (OSError, ValueError, TypeError, KeyError):
        lines.append('engram: unknown (diagnostics could not be read)')  # status reports; it never fails
    history = _read_json(target / 'updates' / 'history.json')
    last = history[-1] if isinstance(history, list) and history else None
    if isinstance(last, dict):
        lines.append(f'last update: {last.get("action")} {last.get("from")} -> {last.get("to")} ({last.get("result")})')
    else:
        lines.append('last update: none recorded')
    return lines


# ---- Engram backend diagnostics (read-only; issue #136) -----------------------------------
# One dict per install: the contract the CLI renders and the V2 management API will expose.
# Reads state/memory only (health.json, failure marker, active.json, the pinned lock, file sizes), /proc, a bounded
# socket connect and GET /health. Never starts Engram, calls probe/register/save/search, writes or unlinks a file,
# or opens controller.db. Unknown or unreadable evidence is reported as unknown, never inferred.
ENGRAM_SCHEMA = 1
ENGRAM_PROBE_PERIOD_SECONDS = 30
ENGRAM_STALE_SECONDS = 3 * ENGRAM_PROBE_PERIOD_SECONDS  # the controller runs a functional probe every 30 s
ENGRAM_IO_TIMEOUT_SECONDS = 1.0
ENGRAM_GENERATION = re.compile(r'gen-[a-f0-9]{16}')
ENGRAM_HEALTHY_STATES = ('healthy', 'starting', 'retrying')


def _process_is(identity) -> bool:
    """True only when the recorded pid still has the recorded start ticks (same pid after reuse is not the process)."""
    if not isinstance(identity, dict):
        return False
    pid, ticks = identity.get('pid'), identity.get('start_ticks')
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or not isinstance(ticks, int) or isinstance(ticks, bool):
        return False
    return process_start_ticks(pid) == ticks


def _engram_child_runs(identity, binary: Path) -> bool:
    """The recorded Engram child is alive and its command line names the active generation's binary. Read-only."""
    if not _process_is(identity):
        return False
    try:
        cmdline = Path(f'/proc/{identity["pid"]}/cmdline').read_bytes()
    except OSError:
        return False
    return str(binary).encode() in cmdline.replace(b'\0', b' ')


def _socket_state(sock: Path) -> str:
    """Bounded connect to the Engram socket. Connecting sends nothing and creates no file."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(ENGRAM_IO_TIMEOUT_SECONDS)
            s.connect(str(sock))
    except FileNotFoundError:
        return 'absent'
    except ConnectionRefusedError:
        return 'refused (no listener; a stale socket file or another owner)'
    except socket.timeout:
        return 'timeout'
    except OSError as exc:
        return f'unavailable ({type(exc).__name__})'
    return 'listening'


def _failure_marker(path: Path, transient_tag: str) -> str:
    try:
        text = path.read_text(encoding='utf-8', errors='replace')
    except FileNotFoundError:
        return 'absent'
    except OSError:
        return 'unreadable'
    return 'transient' if text == transient_tag else 'untagged'


def _failure_view(failure, now: float) -> dict | None:
    """Bounded, ISO-timed view of a recorded Engram failure; None when absent or malformed."""
    if not isinstance(failure, dict):
        return None
    message = str(failure.get('message') or '')[:STATUS_REASON_LIMIT]
    return {'kind': failure.get('kind'), 'message': message, **_age(failure.get('at'), now)}


ENGRAM_MAX_STAMP = 1e11  # epoch seconds; keeps time.gmtime/_iso_utc safe for any stamp that is accepted


def _stamp(value) -> float | None:
    """A recorded epoch stamp, or None when absent, non-numeric, non-finite or out of range (treated as unknown)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not (0 < value < ENGRAM_MAX_STAMP):  # also rejects NaN and infinities
        return None
    return float(value)


def _sanitized_record(record, schema: int) -> dict | None:
    """The health record with every field the reader uses validated. A corrupt field reads as unknown, never a crash."""
    if not isinstance(record, dict) or record.get('schema') != schema:
        return None
    out = dict(record)
    for key in ('controller', 'engram', 'retry', 'probe', 'last_failure'):
        if not isinstance(out.get(key), dict):
            out[key] = None
    for key in ('controller', 'engram'):
        identity = out[key]
        if identity is not None and not isinstance(identity.get('pid'), int):
            out[key] = None
    if out['probe'] is not None:
        out['probe'] = {**out['probe'], 'at': _stamp(out['probe'].get('at'))}
    if out['last_failure'] is not None:
        at = _stamp(out['last_failure'].get('at'))
        out['last_failure'] = None if at is None else {**out['last_failure'], 'at': at}
    return out


def engram_diagnostics(target: Path, *, unit: dict | None = None, now: float | None = None) -> dict:
    """Engram backend diagnostics. `unit` is lifecycle.unit_state() or None when it could not be read (unknown).

    The derived `state` is one of healthy, starting, retrying, stopped, failed, unhealthy or unknown. Evidence from an
    earlier run is labelled historical; the controller's identity is checked by pid and start ticks, never pid alone.
    """
    import memory as learning  # lazy: diagnostics must not load Engram code it never runs
    now = time.time() if now is None else now
    root = target / 'state' / 'memory'
    record = _sanitized_record(_read_json(root / learning.HEALTH_FILE), learning.HEALTH_SCHEMA)
    unit_state_name = unit.get('ActiveState') if isinstance(unit, dict) else None
    active = _read_json(root / 'active.json')
    active = active if isinstance(active, dict) else {}
    generation = active.get('generation')
    folder = root / generation if isinstance(generation, str) and ENGRAM_GENERATION.fullmatch(generation) else None
    try:
        db_bytes = os.stat(folder / 'data' / 'engram.db').st_size if folder else None
    except OSError:
        db_bytes = None
    try:
        pinned_tag = learning.pinned_identity()[0]
    except learning.MemoryError:
        pinned_tag = None
    marker = _failure_marker(root / 'failure', learning.TRANSIENT)
    phase = record.get('phase') if record else None
    controller = record.get('controller') if record else None
    controller_alive = _process_is(controller)
    if record is None:
        evidence = 'unknown'
    else:
        evidence = 'current' if controller_alive else 'historical'
    probe = record.get('probe') if record else None
    probe = probe if isinstance(probe, dict) else {}
    probe_age = now - probe['at'] if isinstance(probe.get('at'), (int, float)) else None
    probe_stale = controller_alive and (probe_age is None or probe_age > ENGRAM_STALE_SECONDS)
    live = record is not None and controller_alive and phase == 'running'
    engram = record.get('engram') if record else None
    child = 'not checked' if not live else ('running' if folder and _engram_child_runs(engram, folder / 'engram') else 'not running')
    socket_path = learning.socket_path()
    socket_state = _socket_state(socket_path) if live else 'not checked'
    http = 'not checked'
    if live and socket_state == 'listening':
        try:
            learning.Backend(socket_path, timeout=ENGRAM_IO_TIMEOUT_SECONDS).health()
            http = 'ok'
        except (learning.MemoryError, OSError, ValueError) as exc:
            http = f'bad ({learning.describe(exc)})'
    last = _failure_view(record.get('last_failure') if record else None, now)
    # A failure is current while its phase says so; after a new start (phase starting/running/stopped) it is historical.
    current = last if phase in ('failed', 'retrying') else None
    historical = last if current is None else None
    problems: list[str] = []
    notes: list[str] = []
    stale_stop = False  # a clean record from an earlier run while the unit is not inactive (see the stopped branch)
    if record is None:
        state = 'unknown'
        problems.append('no readable Engram health record (state/memory/health.json)')
    elif phase == 'stopped' and marker in ('absent', 'transient') and (controller_alive or unit_state_name == 'inactive'):
        # A clean stop is clean only while the controller shuts down (still alive) or its unit is cleanly inactive.
        # A transient marker left by a stop during recovery is a note, not a failure: the next start clears it.
        state = 'stopped'
        if marker == 'transient':
            notes.append('a transient failure marker was left by a stop during recovery; the next start clears it')
    elif phase == 'stopped' and marker in ('absent', 'transient'):
        # A clean record from an earlier run while the unit is not inactive (or not known): the controller may be
        # failing or starting before it records Engram. Never reported as an intentional stop.
        stale_stop = True
        if unit_state_name == 'failed':
            state = 'failed'
            problems.append('last Engram record is a clean stop from an earlier run, but the controller unit is failed')
        else:
            state = 'unknown'
            problems.append(f'last Engram record is a clean stop from an earlier run, but the controller unit is '
                            f'{unit_state_name or "unknown"}; the controller may be failing or starting before Engram startup')
    elif phase == 'starting' and controller_alive:
        state = 'starting'
    elif phase == 'retrying' and controller_alive:
        state = 'retrying'
    elif controller_alive and phase == 'failed':
        state = 'failed'
    elif controller_alive and phase == 'running':
        if child != 'running':
            problems.append(f'Engram child process is {child}')
        if socket_state != 'listening':
            problems.append(f'Engram socket: {socket_state}')
        if http not in ('ok', 'not checked'):
            problems.append(f'Engram HTTP health: {http}')
        if probe.get('result') != 'ok':
            problems.append(f'last functional probe: {probe.get("result") or "unknown"}')
        if probe_stale:
            problems.append('functional probe is stale')
        if marker != 'absent':
            problems.append(f'failure marker: {marker}')
        state = 'unhealthy' if problems else 'healthy'
    elif controller_alive:
        state = 'unknown'
        problems.append(f'unrecognized Engram phase {phase!r}')
    else:
        state = 'failed'
        if phase in ('starting', 'retrying', 'running'):
            problems.append('controller exited without a clean stop record (crash or kill)')
        elif phase != 'failed':
            problems.append(f'Engram stopped in an unexpected state: phase {phase!r}, marker {marker}')
        if marker != 'absent':
            problems.append(f'failure marker: {marker}')
    if state == 'failed' and current is not None:
        cause = f'{current.get("kind")} failure: {current.get("message")}'
    elif state == 'stopped':
        cause = 'controller stopped cleanly; Engram is controller-managed'
    elif state == 'retrying':
        cause = 'transient Engram failure; bounded recovery in progress'
    elif state == 'starting':
        cause = 'controller is starting Engram'
    elif problems:
        cause = problems[0]
    elif state == 'healthy':
        cause = 'none'
    else:
        cause = 'unknown (no current failure is recorded)'
    if state in ('healthy', 'starting'):
        next_step = 'no action'
    elif state == 'retrying':
        next_step = 'no action: recovery is bounded; if it does not clear, run autocontroller logs'
    elif state == 'stopped':
        next_step = 'no action: start the controller with autocontroller start'
    elif state == 'failed':
        next_step = 'run autocontroller logs for the cause, fix it, then autocontroller start; never delete state/memory'
    elif state == 'unhealthy':
        next_step = 'run autocontroller logs; if Engram stays unhealthy: autocontroller stop, then autocontroller start; never delete state/memory'
    elif stale_stop:
        next_step = 'run autocontroller logs to see whether the controller is failing or starting'
    else:
        next_step = 'run autocontroller doctor and autocontroller logs; the controller has not recorded Engram health yet'
    return {
        'schema': ENGRAM_SCHEMA, 'generated_at': _iso_utc(now), 'state': state, 'cause': cause,
        'problems': problems, 'notes': notes, 'next_step': next_step, 'evidence': evidence, 'phase': phase,
        'controller': {'running': controller_alive, 'pid': controller.get('pid') if isinstance(controller, dict) else None},
        'unit': {'active_state': unit.get('ActiveState') if unit else None},
        'engram': {'process': child, 'pid': engram.get('pid') if isinstance(engram, dict) else None,
                   'socket': socket_state, 'http': http,
                   'generation': generation if folder else None, 'database_bytes': db_bytes},
        'version': {'active': active.get('version'), 'pinned': pinned_tag,
                    'match': None if pinned_tag is None or not isinstance(active.get('version'), str)
                    else active.get('version') == pinned_tag},
        'probe': {'result': probe.get('result'), 'at': _iso_utc(probe['at']) if probe_age is not None else None,
                  'age_seconds': int(probe_age) if probe_age is not None else None, 'stale': probe_stale},
        'failure_marker': marker,
        'current_failure': current,
        'historical_failure': historical,
        'retry': record.get('retry') if record and phase == 'retrying' else None,
    }


def engram_expected(unit: dict | None) -> bool:
    """The controller is expected to run Engram unless its unit is cleanly inactive. Unknown unit state fails closed."""
    return unit is None or unit.get('ActiveState') != 'inactive'


def engram_doctor_failures(d: dict, *, expected: bool) -> list[str]:
    """Doctor failures for Engram. A clean controller stop is never a failure; a recorded failure is never an intentional stop."""
    if d['state'] in ENGRAM_HEALTHY_STATES:
        return []
    if expected or d['state'] == 'failed':
        return [f'Engram backend is not running healthily (state {d["state"]}): {d["cause"]}']
    return []


def _engram_failure_text(d: dict) -> str:
    current, historical = d['current_failure'], d['historical_failure']
    if current is not None:
        return f'{current["kind"]} at {current["at"]}: {current["message"]}'
    if historical is not None:
        return f'none current; historical {historical["kind"]} at {historical["at"]}: {historical["message"]}'
    return 'none recorded'


def _or_unknown(value) -> str:
    return 'unknown' if value is None else str(value)


def engram_lines(d: dict, *, detail: bool = False) -> list[str]:
    """Human-readable Engram lines rendered from engram_diagnostics; no state is inferred here.

    `detail` adds the operator evidence (process and ownership, socket, HTTP, database, versions, failure marker,
    retry) that `doctor` and `memory` need. `status` keeps the concise form. Unknown or unchecked values are explicit.
    """
    lines = [f'engram: {d["state"]} ({d["cause"]})']
    if d['evidence'] == 'historical':
        lines.append('engram evidence: historical (the controller is not running)')
    elif d['evidence'] == 'unknown':
        lines.append('engram evidence: unknown (no readable health record)')
    probe = d['probe']
    if probe['at'] is None:
        lines.append('engram last functional probe: none recorded')
    else:
        stale = ' (stale)' if probe['stale'] else ''
        lines.append(f'engram last functional probe: {probe["result"] or "unknown"} at {probe["at"]} ({probe["age_seconds"]}s ago){stale}')
    lines.append(f'engram last failure: {_engram_failure_text(d)}')
    if detail:
        eng = d['engram']
        ver = d['version']
        match = 'unknown' if ver['match'] is None else ('yes' if ver['match'] else 'no')
        pid = _or_unknown(eng['pid'])
        lines.append(f'engram process: {eng["process"]} (pid {pid}; ownership checked by pid, start ticks and generation binary)')
        lines.append(f'engram socket: {eng["socket"]}; HTTP health: {eng["http"]}')
        lines.append(f'engram database: '
                     f'{"unknown" if eng["database_bytes"] is None else str(eng["database_bytes"]) + " bytes"}'
                     f' (generation {_or_unknown(eng["generation"])})')
        lines.append(f'engram version: active {_or_unknown(ver["active"])}, pinned {_or_unknown(ver["pinned"])}, match {match}')
        lines.append(f'engram failure marker: {d["failure_marker"]}')
        if d['retry'] is not None:
            lines.append(f'engram retry: attempt {d["retry"].get("attempt")} of {d["retry"].get("attempts")}')
    lines.extend(f'engram note: {n}' for n in d['notes'])
    lines.extend(f'engram problem: {p}' for p in d['problems'])
    lines.append(f'engram next step: {d["next_step"]}')
    return lines


# ---- per-project diagnostics (read-only; issue #135 slice 1) ------------------------------
# One dict per project: the shape the V2 management API will expose; the CLI only renders it.
# Never creates, migrates or writes controller.db, never calls GitHub, AI or OpenCode, never signals a process.
DIAGNOSTICS_SCHEMA = 1
GUARD_PROCESS_MARK = b'opencode-project-safe'
BOOT_ID_FILE = Path('/proc/sys/kernel/random/boot_id')
GUARD_ASSESSMENT = {
    'live': 'guard process is running: wrapper activity observed (OpenCode sessions not queried)',
    'not running': 'unresolved execution: pending marker only; not proof of live OpenCode execution, may be stale',
    'unknown': 'unknown: guard process liveness could not be read',
}


def resolve_project(target: Path, value) -> dict:
    """The configured entry named by project NAME or by its repository (OWNER/REPO or GitHub URL). Unknown refuses."""
    doc = _read_json(target / 'config.json')
    if not isinstance(doc, dict) or not isinstance(doc.get('projects'), list):
        raise LifecycleError('config.json is unreadable; no project can be resolved')
    text = str(value).strip()
    try:
        repo = canonical_repo(text).lower()
    except LifecycleError:
        repo = None
    found = [p for p in doc['projects'] if isinstance(p, dict) and (
        p.get('name') == text or (repo is not None and str(p.get('repo', '')).lower() == repo))]
    if len(found) != 1:
        raise LifecycleError(f'{text} is not a configured project; use its name or OWNER/REPO')
    if not isinstance(found[0].get('name'), str) or not PROJECT_NAME.fullmatch(found[0]['name']):
        raise LifecycleError('configured project name is unsafe')
    return found[0]


def _age(stamp, now: float) -> dict:
    """{at, age_seconds} for an epoch stamp that has passed; both None when absent or non-positive."""
    if not isinstance(stamp, (int, float)) or isinstance(stamp, bool) or stamp <= 0:
        return {'at': None, 'age_seconds': None}
    return {'at': _iso_utc(float(stamp)), 'age_seconds': max(0, int(now - float(stamp)))}


def _pending_wait(stamp, now: float, **fields):
    """{until, remaining_seconds, ...} while the epoch ``stamp`` lies in the future; None otherwise."""
    try:
        until = float(stamp)
    except (TypeError, ValueError):
        return None
    if until <= now:
        return None
    return {'until': _iso_utc(until), 'remaining_seconds': int(until - now), **fields}


def guard_liveness(marker: dict) -> str:
    """Read-only mirror of the wrapper's previous_guard_alive: 'live', 'not running' or 'unknown'.

    Same checks in the same order: pid, then boot_id, then the guard's own command line in /proc. Never signals.
    """
    pid = marker.get('pid')
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return 'unknown'
    marker_boot = marker.get('boot_id')
    try:
        this_boot = BOOT_ID_FILE.read_text(encoding='utf-8').strip()
    except OSError:
        this_boot = None
    if marker_boot and this_boot is None:
        return 'unknown'  # the boot cannot be compared, so the pid may belong to an earlier boot
    if marker_boot and marker_boot != this_boot:
        return 'not running'  # a guard from an earlier boot is not running now
    try:
        cmdline = Path(f'/proc/{pid}/cmdline').read_bytes()
    except FileNotFoundError:
        return 'not running'
    except OSError:
        return 'unknown'
    return 'live' if GUARD_PROCESS_MARK in cmdline.replace(b'\0', b' ') else 'not running'


def _legacy_child_evidence(marker: dict, proc: Path = Path('/proc')) -> tuple[str, int | None]:
    """(verdict, pid): 'live' when a local process has an argv element equal to the marker's session id or title.

    The pid is the process that decided a 'live' or 'unknown' verdict, or None when the scan itself could not run.

    A v1.1.x guard starts `opencode run --session <id> --title <title>` as an ordinary child (the session id is always
    its own argv element; `--session=` is refused). A guard killed with SIGKILL leaves that child running, and
    guard_liveness, which checks only the guard pid, says 'not running'. This read-only /proc scan catches the local
    child. It matches both the recorded session id and the recorded title, since a fresh start knows only the title.
    It never signals. It does NOT prove the session stopped: the v1.1.x sessions run in the shared personal OpenCode
    service (/api/session/active), which may keep working on the checkout with no local process at all, so only the
    operator's explicit --retire-legacy-sessions confirms that. A process that has exited is skipped. An entry that
    cannot be read is skipped only when /proc/<pid> belongs to another uid; otherwise it is 'unknown' (fail closed).
    Personal OpenCode is never contacted.
    """
    needles = {str(v) for v in (marker.get('session_id'), marker.get('title')) if v}
    if not needles:
        return 'unknown', None  # nothing to match: the child cannot be ruled out
    me = os.getpid()
    try:
        # os.listdir order is not guaranteed: scan in ascending pid order so the reported pid is the same on every filesystem.
        pids = sorted(int(entry) for entry in os.listdir(proc) if entry.isdigit())
    except OSError:
        return 'unknown', None
    for pid in pids:
        if pid == me:
            continue
        entry = str(pid)
        try:
            raw = (proc / entry / 'cmdline').read_bytes()
        except FileNotFoundError:
            continue  # exited between the listing and the read
        except ProcessLookupError:
            continue  # the process exited (ESRCH) between the listing and the read
        except PermissionError:
            owner = _proc_owner(proc / entry)
            if owner == 'gone':
                continue  # exited between the read and the owner check
            if owner is not None and owner != os.getuid():
                continue  # a process of another user (hidepid): not our child, so not ours to rule out
            return 'unknown', pid  # our own uid, or an owner that cannot be read: fail closed
        except OSError:
            return 'unknown', pid
        # A complete argv element: the NUL-separated fields of the command line, never a substring of one of them.
        argv = {field.decode('utf-8', 'surrogateescape') for field in raw.split(b'\0')}
        if needles & argv:
            return 'live', pid
    return 'not running', None


def _guard_cause(marker: dict, verdict: str) -> str:
    """G3: the reason a guard verdict is not 'not running', for the operator's log line."""
    if verdict == 'not running':
        return ''
    pid = marker.get('pid')
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        # N4: the marker records no guard pid, so guard_liveness cannot check one. Say that, not 'pid None'.
        return 'its marker records no guard pid, so the guard cannot be checked'
    if verdict == 'live':
        return f'its guard pid {pid} is running'
    return f'its guard pid {pid} cannot be checked (boot id or /proc unreadable)'


def _child_cause(marker: dict, verdict: str, pid: int | None, proc: Path = Path('/proc')) -> str:
    """G3: the reason a local child scan is not 'not running', naming the pid and what matched it. Read-only."""
    if verdict == 'live':
        argv = _argv_of(pid, proc) if pid is not None else set()
        kinds = [k for k, v in (('session id', marker.get('session_id')), ('title', marker.get('title')))
                 if v and str(v) in argv]
        return (f'a local process (pid {pid}) names its {" and ".join(kinds) or "session"}; '
                f'its guard pid {marker.get("pid")} is not running')
    if pid is None:  # the scan itself could not run: /proc unreadable, or no session id or title recorded
        return (f'the local process scan could not run (/proc unreadable, or no session id or title recorded); '
                f'its guard pid {marker.get("pid")} is not running')
    return f'the /proc entry of pid {pid} cannot be read; its guard pid {marker.get("pid")} is not running'


def _argv_of(pid: int, proc: Path = Path('/proc')) -> set[str]:
    """The argv elements of one process, or an empty set when unreadable. Read-only."""
    try:
        return {f.decode('utf-8', 'surrogateescape') for f in (proc / str(pid) / 'cmdline').read_bytes().split(b'\0')}
    except OSError:
        return set()


def _proc_owner(entry: Path):
    """The uid owning /proc/<pid>; 'gone' when the process has exited; None when the owner cannot be read."""
    try:
        return entry.stat().st_uid
    except FileNotFoundError:
        return 'gone'
    except ProcessLookupError:
        return 'gone'
    except OSError:
        return None


def _next_step(problems: list[str], task, retry_wait, backoff_wait, quota_blocked: bool, recovery,
               pending_request: bool = False) -> str:
    """One deterministic action line, from the first matching condition."""
    if problems:
        return NEXT_STEP_BY_PROBLEM.get(problems[0], 'see problems above')
    if pending_request:
        return 'no action: a recovery request is pending; the running controller processes it on its next pass'
    if retry_wait:
        return f'no action: task retry waits until {retry_wait["until"]}'
    if backoff_wait:
        return f'no action: worker backs off until {backoff_wait["until"]}'
    if quota_blocked and task and task.get('phase') in RECOVERY_STATUS_PHASES:
        return 'no action: waiting for the shared AI availability check'
    if recovery:
        return 'no action: a recovery record exists; the controller resumes it on its next pass'
    if task is None:
        return 'no action: no unfinished task; the controller selects work on its next pass'
    return 'no action: the controller reconciles the unfinished task on its next pass'


NEXT_STEP_BY_PROBLEM = {
    'controller.db unreadable': 'run autocontroller doctor; the controller remains the authority for state',
    'project disabled with unfinished work': 're-enable it in config.json or remove it with autocontroller remove',
    'pending marker without a live guard process': 'no live guard; the controller reconciles the marker on its next pass, do not release it by hand',
    'pending marker: guard liveness unknown': 'check /proc for the guard pid before acting',
    'unsafe process group recorded': 'the controller clears it once the group is gone; no new task starts until then',
    'memory interrupt pending': 'the controller applies the memory interrupt on its next pass',
    'live drain request': 'wait for the update or rollback to finish; the drain is withdrawn afterwards',
    'malformed recovery request': 'the controller rejects and removes it on its next pass; resubmit with autocontroller recover',
}


def _unavailable(base: dict, problem: str) -> dict:
    """Fill the full diagnostics shape when controller.db is missing or unreadable: every key present, evidence unknown.

    ``problem`` is 'not activated yet' (no problem: nothing is activated) or 'unreadable' (a doctor problem).
    """
    unknown = f'unknown (controller.db {problem})'
    absent = problem == 'not activated yet'
    base.update(
        state='unknown', controller_db=problem, problems=[] if absent else ['controller.db unreadable'],
        task=None, execution={'pending': None, 'reason': unknown},
        waiting={'task_retry': None, 'worker_backoff': None, 'shared_ai_quota_blocked': None, 'reason': unknown},
        unsafe_process_group=None, memory_interrupt_pending=None,
        recovery_request={'pending': None, 'request': None, 'latest_result': None},
        progress={'task_started': _age(None, 0), 'marker_last_resume': _age(None, 0),
                  'marker_checkpointed': _age(None, 0), 'marker_settled': _age(None, 0),
                  'newest_notice': None, 'reason': unknown},
        recovery=None,
    )
    base['next_step'] = ('no controller.db yet; start autocontroller once to activate it' if absent
                         else NEXT_STEP_BY_PROBLEM['controller.db unreadable'])
    return base


def project_diagnostics(target: Path, project: str, now: float | None = None) -> dict:
    """Read-only structured diagnostics for one configured project. Raises LifecycleError for an unknown project.

    Sources: config.json (enabled flag), controller.db through one read-only Store (task, execution, retries,
    backoff, recovery, notices, runtime, quota). OpenCode sessions are never queried; a guard process is only
    checked through /proc. Unreadable evidence is reported as None or 'unknown', never inferred.
    """
    now = time.time() if now is None else now
    entry = resolve_project(target, project)
    name = entry['name']
    disabled = not entry.get('enabled', True)
    drain_requested = (target / 'state' / DRAIN_REQUEST).exists()
    drain_live = drain_requested and _lifecycle_lock_held(target / LIFECYCLE_LOCK)
    base = {'schema': DIAGNOSTICS_SCHEMA, 'project': {'name': name, 'repo': entry.get('repo'), 'enabled': not disabled},
            'opencode': 'not queried by diagnostics', 'generated_at': _iso_utc(now),
            'drain': {'requested': drain_requested, 'live': drain_live, 'scope': 'install-wide'}}
    store, problem = _open_status_store(target / 'state' / storage.DB_NAME)
    if store is None:
        return _unavailable(base, problem)
    try:
        views = _project_views(store, name)
        quota_blocked = _quota_blocked(store)
        runtime = store.load_runtime(name)
        backoff = store.load_backoff(name)
        notices = store.load_notices(name)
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
                                                          reason=str(retry.get('reason') or '')[:STATUS_REASON_LIMIT])
    backoff_wait = _pending_wait(backoff.get('until'), now, failures=backoff.get('failures'),
                                 reason=str(backoff.get('reason') or '')[:STATUS_REASON_LIMIT])
    marker = views['marker']
    execution = {'pending': False}
    if marker is not None:
        guard = guard_liveness(marker)
        execution = {'pending': True, 'status': marker.get('status'), 'title': marker.get('title'),
                     'session_id': marker.get('session_id'), 'resume_attempts': marker.get('resume_attempts'),
                     'started': _age(marker.get('started'), now), 'last_resume': _age(marker.get('last_resume'), now),
                     'guard': guard, 'assessment': GUARD_ASSESSMENT[guard]}
    recovery = views['recovery']
    progress = {'task_started': _age(checkpoint.get('started'), now) if checkpoint else _age(None, now),
                'marker_last_resume': _age(marker.get('last_resume') if marker else None, now),
                'marker_checkpointed': _age(marker.get('checkpointed_at') if marker else None, now),
                'marker_settled': _age(marker.get('settled_at') if marker else None, now),
                'newest_notice': None}
    if notices:
        newest = max(notices.values(), key=lambda n: float(n.get('at') or 0))
        progress['newest_notice'] = {'message': str(newest.get('message', ''))[:STATUS_REASON_LIMIT],
                                     **_age(newest.get('at'), now)}
    problems = []
    if disabled and (task is not None or marker is not None):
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
    request_path, _ = recovery_paths(state_dir, name)
    pending_request = None  # None: no pending request file
    if _no_symlink_file(request_path) and request_path.exists():
        pending_request = {'pending': True, 'requested': _recovery_request_summary(state_dir, name, now)}
    recovery_request = {'pending': pending_request is not None,
                        'request': pending_request['requested'] if pending_request else None,
                        'latest_result': read_recovery_result(state_dir, name)}
    if pending_request is not None and not pending_request['requested']['valid']:
        problems.append('malformed recovery request')
    base.update({
        'state': project_state(views, disabled=disabled, quota_blocked=quota_blocked, now=now),
        'recovery_request': recovery_request,
        'controller_db': 'readable', 'task': task,
        'execution': execution,
        'waiting': {'task_retry': retry_wait, 'worker_backoff': backoff_wait,
                    'shared_ai_quota_blocked': bool(quota_blocked and task and task.get('phase') in RECOVERY_STATUS_PHASES)},
        'unsafe_process_group': ({'pgid': runtime.get('unsafe_pgid'), 'boot_id': runtime.get('unsafe_boot_id')}
                                 if runtime.get('unsafe_pgid') else None),
        'memory_interrupt_pending': bool(runtime.get('memory_interrupt_pending')),
        'progress': progress,
        'recovery': None if recovery is None else {'count': recovery.get('count'),
                                                    'fresh_root_due': recovery.get('fresh_root_due'),
                                                    'phase': recovery.get('phase'), 'task': recovery.get('task')},
        'problems': problems,
    })
    base['next_step'] = _next_step(problems, task, retry_wait, backoff_wait, quota_blocked, recovery,
                                   pending_request=pending_request is not None)
    return base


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
    if not PROJECT_NAME.fullmatch(name):
        raise LifecycleError('configured project name is unsafe')
    folder = state_dir / 'projects' / name
    return folder / RECOVERY_REQUEST, folder / RECOVERY_RESULT


def _no_symlink_file(path: Path) -> bool:
    """True when path is a regular, non-symlink file (or absent). Anything else refuses the mailbox."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return stat.S_ISREG(mode)


def validate_recovery_request(raw: bytes) -> dict:
    """Strict shape check of a request file. Raises LifecycleError with a bounded, secret-free reason.

    Only the keys the worker binds to are accepted; anything else is malformed. The task identity is the
    checkpoint's kind, number and started value, so a re-created task with the same number never matches.
    """
    if len(raw) > RECOVERY_MAX_BYTES or not raw:
        raise LifecycleError('recovery request has an invalid size')
    try:
        doc = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise LifecycleError('recovery request is not valid JSON') from exc
    if not isinstance(doc, dict) or set(doc) != set(RECOVERY_REQUEST_KEYS) or doc.get('schema') != 1:
        raise LifecycleError('recovery request has an unexpected shape')
    if not isinstance(doc['nonce'], str) or not NONCE.fullmatch(doc['nonce']):
        raise LifecycleError('recovery request nonce is malformed')
    stamp = doc['requested_at']
    if not isinstance(stamp, (int, float)) or isinstance(stamp, bool) or stamp <= 0:
        raise LifecycleError('recovery request time is malformed')
    task = doc['task']
    if not isinstance(task, dict) or set(task) != set(RECOVERY_TASK_KEYS):
        raise LifecycleError('recovery request task binding is malformed')
    if task['kind'] not in RECOVERY_TASK_KINDS:
        raise LifecycleError('recovery request task kind is not recoverable')
    if not isinstance(task['number'], int) or isinstance(task['number'], bool) or task['number'] < 0 \
            or not isinstance(task['started'], (int, float)) or isinstance(task['started'], bool):
        raise LifecycleError('recovery request task binding is malformed')
    execution = doc['execution']
    if execution is not None and (not isinstance(execution, dict) or set(execution) != set(RECOVERY_EXECUTION_KEYS)):
        raise LifecycleError('recovery request execution binding is malformed')
    if execution is not None:
        if not isinstance(execution['session_id'], (str, type(None))) or not isinstance(execution['title'], (str, type(None))) \
                or not isinstance(execution['started'], (int, float, type(None))) or isinstance(execution['started'], bool):
            raise LifecycleError('recovery request execution binding is malformed')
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
    try:
        return validate_recovery_request(raw), None
    except LifecycleError as exc:
        return None, str(exc)


def _write_exclusive(path: Path, value: dict):
    """Create path atomically-exclusively with mode 0600; refuses an existing file or a symlink (O_NOFOLLOW)."""
    data = (json.dumps(value, sort_keys=True) + '\n').encode('utf-8')
    # FileExistsError propagates untouched: the file belongs to someone else and must not be removed here.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        # Only a file this call created (the descriptor was open) is removed after a failed write.
        path.unlink(missing_ok=True)
        raise


def write_recovery_result(state_dir: Path, name: str, nonce: str | None, status: str, message: str, *,
                          now: float | None = None):
    """Atomically replace recovery.result (tmp + rename, 0600). Status and message are validated and bounded.

    Only the running controller calls this for an outcome; it is shared so both sides agree on the file format.
    """
    if status not in RECOVERY_STATUSES:
        raise LifecycleError('unknown recovery status')
    _, result = recovery_paths(state_dir, name)
    result.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    doc = {'schema': 1, 'nonce': nonce, 'status': status, 'message': str(message)[:RECOVERY_REASON_LIMIT],
           'at': time.time() if now is None else float(now)}
    tmp = result.with_name(f'.{result.name}.tmp')
    tmp.unlink(missing_ok=True)
    _write_exclusive(tmp, doc)
    os.replace(tmp, result)


def read_recovery_result(state_dir: Path, name: str) -> dict | None:
    """The latest recovery outcome, or None. Never follows a symlink; reads at most RECOVERY_RESULT_MAX_BYTES + 1 and
    treats an oversize file as absent."""
    _, result = recovery_paths(state_dir, name)
    if not _no_symlink_file(result):
        return None
    try:
        fd = os.open(result, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as handle:
            raw = handle.read(RECOVERY_RESULT_MAX_BYTES + 1)
    except OSError:
        return None
    if len(raw) > RECOVERY_RESULT_MAX_BYTES:
        return None
    doc = _read_json_bytes(raw)
    if not isinstance(doc, dict):
        return None
    stamp = doc.get('at')
    # Message and status are shown as stored (bounded when written); the time is rendered like the other stamps.
    return {**doc, 'at': _iso_utc(float(stamp)) if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) else None}


def _recovery_request_summary(state_dir: Path, name: str, now: float) -> dict:
    """Bounded, secret-free view of a pending request; a malformed file is reported as such, never executed."""
    doc, _ = read_recovery_request(state_dir, name)
    if doc is None:
        return {'nonce': None, 'valid': False, **_age(None, now)}
    return {'nonce': doc['nonce'], 'valid': True, 'task': doc['task'], 'execution': doc['execution'],
            **_age(doc['requested_at'], now)}


def _read_json_bytes(raw: bytes):
    try:
        return json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None


def controller_lock_held(target: Path) -> bool:
    """True while a controller process holds state/controller.lock, or when that cannot be decided.

    The lock covers the whole process life, including startup before ready.json exists and shutdown after it is
    removed, so it answers where the ready marker cannot. A missing file means no controller has run in this state
    dir. Any other probe failure is treated as held (fail closed).
    """
    lock = target / 'state' / CONTROLLER_LOCK
    try:
        if not os.path.lexists(lock):
            return False
        if lock.is_symlink() or not lock.is_file() or not os.access(lock, os.R_OK):
            return True
        return _lifecycle_lock_held(lock)
    except Exception:
        return True


def controller_running(target: Path) -> bool:
    """True only when ready.json names a live controller process (the existing pid + start-ticks rule). Never raises."""
    doc = _read_json(target / 'state' / CONTROLLER_READY)
    if not isinstance(doc, dict):
        return False
    pid = doc.get('pid')
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    return controller_ready(target / 'state', pid)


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
    store, problem = _open_status_store(db)
    if store is None:
        raise LifecycleError('controller.db unreadable (its project state cannot be read); cannot tell whether a V1.1 '
                             'session is pending; refusing before any stop')
    try:
        names = [p['name'] for p in _store_view(store, 'load_projects') if p['removed_at'] is None]
        found = []
        for name in names:
            row = store.load_execution(name)
            if row is None:
                continue
            found.append({'name': name, 'execution_id': row.get('id'), 'session_id': row.get('session_id'),
                          'started_at': row.get('started_at'), 'title': row.get('title')})  # title: refusal label only
        return found
    except (storage.StorageError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        raise LifecycleError(f'controller.db unreadable ({exc}); cannot tell whether a V1.1 session is pending; '
                             'refusing before any stop') from exc
    finally:
        store.close()


def legacy_request_path(target: Path) -> Path:
    return target / 'state' / LEGACY_RETIRE_REQUEST


def validate_legacy_request(raw: bytes) -> dict:
    """Strict shape of a legacy-retire request. LifecycleError with a bounded, secret-free reason otherwise."""
    if not raw or len(raw) > LEGACY_RETIRE_MAX_BYTES:
        raise LifecycleError('legacy retire request has an invalid size')
    try:
        doc = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise LifecycleError('legacy retire request is not valid JSON') from exc
    if not isinstance(doc, dict) or set(doc) != set(LEGACY_RETIRE_KEYS) or doc.get('schema') != 1:
        raise LifecycleError('legacy retire request has an unexpected shape')
    if not isinstance(doc['transition_id'], str) or not re.fullmatch(r'[0-9a-f]{16}', doc['transition_id']):
        raise LifecycleError('legacy retire request transition id is malformed')
    projects = doc['projects']
    if not isinstance(projects, list) or not projects:
        raise LifecycleError('legacy retire request names no project')
    for entry in projects:
        if not isinstance(entry, dict) or set(entry) != set(LEGACY_RETIRE_PROJECT_KEYS):
            raise LifecycleError('legacy retire request project entry is malformed')
        if not isinstance(entry['name'], str) or not PROJECT_NAME.fullmatch(entry['name']):
            raise LifecycleError('legacy retire request project name is unsafe')
        if not isinstance(entry['execution_id'], int) or isinstance(entry['execution_id'], bool):
            raise LifecycleError('legacy retire request execution id is malformed')
        if not isinstance(entry['session_id'], (str, type(None))):
            raise LifecycleError('legacy retire request session id is malformed')
        started = entry['started_at']
        if not isinstance(started, (int, float)) or isinstance(started, bool):
            raise LifecycleError('legacy retire request start time is malformed')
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
    if not _no_symlink_file(path):
        raise LifecycleError('state/legacy-retire.request is not a regular file; refusing to use it')
    _write_exclusive(path, doc)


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
        raise LifecycleError(f'legacy retire request is unusable ({problem}); refusing to start with it present')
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
            verdict = guard_liveness(marker)
            cause = _guard_cause(marker, verdict)
            if verdict == 'not running':
                # #127 V2 2d item 5: a SIGKILLed guard leaves its OpenCode child running; that child is live too.
                verdict, child_pid = _legacy_child_evidence(marker, proc)
                cause = _child_cause(marker, verdict, child_pid, proc)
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
        if not _no_symlink_file(path):
            raise LifecycleError('state/legacy-retire.request is not a regular file; refusing to rewrite it')
        # #127 V2 2d item 10: the tmp is created exclusively and without following a link (the existing private-file
        # helper), then renamed over the request. A leftover tmp from an earlier crash is removed only when it is a file.
        tmp = path.with_name(f'.{path.name}.tmp')
        if tmp.is_symlink() or tmp.is_file():
            tmp.unlink()
        _write_exclusive(tmp, dict(request, projects=pending))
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
    except LifecycleError as exc:
        return None, str(exc)


def submit_project_recovery(target: Path, project: str, *, now: float | None = None) -> dict:
    """Submit one project-scoped recovery request. The running controller alone executes it.

    Refuses a disabled project, a project without unfinished work (no owned checkpoint and no pending marker),
    an unsafe or symlinked mailbox, and a second request while one is pending (exclusive create). The binding
    (task kind/number/started and, when a marker exists, its session_id/title/started) is read here and re-checked
    by the controller before any action.
    """
    entry = resolve_project(target, project)
    name = entry['name']
    if not entry.get('enabled', True):
        raise LifecycleError(f'{name} is disabled; enable it before requesting recovery')
    store, problem = _open_status_store(target / 'state' / storage.DB_NAME)
    if store is None:
        raise LifecycleError(f'controller.db is {problem}; no recovery can be bound to a task')
    try:
        checkpoint = store.load_checkpoint(name)
        marker = store.load_marker(name)
    except (storage.StorageError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        raise LifecycleError('controller.db is unreadable; no recovery can be bound to a task') from exc
    finally:
        store.close()
    if not checkpoint:
        raise LifecycleError(f'{name} has no unfinished work to recover (no owned task)')
    if not isinstance(checkpoint.get('started'), (int, float)) or isinstance(checkpoint.get('started'), bool):
        raise LifecycleError(f'{name} task has no start time; its binding cannot be verified')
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
    except LifecycleError as exc:
        raise LifecycleError(f'{name} task binding cannot be submitted: {exc}') from exc
    state_dir = target / 'state'
    request_path, _ = recovery_paths(state_dir, name)
    folder = request_path.parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not _no_symlink_file(request_path) or not _no_symlink_file(folder / RECOVERY_RESULT):
        raise LifecycleError('recovery mailbox is not a regular file; refusing to use it')
    # Publish atomically: a private temp file in the same folder, then os.link (fails if the request exists). The
    # controller never sees a partial request.
    tmp = folder / f'.{RECOVERY_REQUEST}.{request["nonce"]}.tmp'
    _write_exclusive(tmp, request)
    try:
        os.link(tmp, request_path)
    except FileExistsError as exc:
        raise LifecycleError(f'{name} already has a pending recovery request; wait for its outcome') from exc
    finally:
        tmp.unlink(missing_ok=True)
    return {'project': name, 'nonce': request['nonce'], 'requested_at': request['requested_at'],
            'task': request['task'], 'execution': execution}


# ---- remove one project -------------------------------------------------------------------
# Removes one entry from config.json. Memory, GitHub state and the checkout are kept unless
# --delete-local-data, which deletes only a clean, fully pushed managed clone directly under
# ~/repositories plus state/projects/<name>. state/memory is never touched.

REMOVE_REPO = re.compile(r'(?:https://github\.com/)?([A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+?)(?:\.git)?/?', re.I)
PROJECT_NAME = storage.PROJECT_NAME_RE  # #127 V2 2d item 9: one rule, the controller's validate_config rule
LOCAL_GIT_TIMEOUT = 120


def canonical_repo(value) -> str:
    """OWNER/REPOSITORY from a GitHub URL or the short form. Anything else refuses."""
    match = REMOVE_REPO.fullmatch(str(value).strip())
    if not match or match.group(1).split('/')[1] in ('.', '..'):
        raise LifecycleError('expected a GitHub repository URL or OWNER/REPOSITORY')
    return match.group(1)


def _same_repo(url: str, repo: str) -> bool:
    try:
        return canonical_repo(url).lower() == repo.lower()
    except LifecycleError:
        return False


def _config(target: Path) -> dict:
    doc = _read_json(target / 'config.json')
    if not isinstance(doc, dict) or not isinstance(doc.get('projects'), list):
        raise LifecycleError('config.json is unreadable; refusing to change it')
    return doc


def _project(doc: dict, repo: str) -> dict:
    found = [p for p in doc['projects'] if isinstance(p, dict) and str(p.get('repo', '')).lower() == repo.lower()]
    if not found:
        raise LifecycleError(f'{repo} is not configured')
    if len(found) > 1:
        raise LifecycleError(f'{repo} is configured more than once; refusing to guess which to remove')
    name = found[0].get('name')
    if not isinstance(name, str) or not PROJECT_NAME.fullmatch(name) or '..' in name:
        raise LifecycleError('configured project name is unsafe; refusing to touch its state')
    return found[0]


def in_flight(state: Path, name: str) -> list[str]:
    """Unfinished work that removal would strand: an owned unfinished task or an unreleased execution.

    Without controller.db the legacy cycle files are still authoritative (fail-closed guard, nothing is persisted).
    """
    db = state / storage.DB_NAME
    if not db.exists() and not db.is_symlink():
        pdir = state / 'projects' / name
        # Pre-activation only: the legacy files stay authoritative until controller.db exists.
        return [n for n in ('cycle.json', 'cycle.pending') if (pdir / n).exists() or (pdir / n).is_symlink()]
    try:
        store = storage.Store(db, readonly=True)
    except (storage.StorageError, sqlite3.Error, OSError):
        return ['controller.db unreadable']
    try:
        busy = []
        if store.load_checkpoint(name):
            busy.append('unfinished task')
        if store.load_marker(name) is not None:
            busy.append('wrapper execution')
        return busy
    except (storage.StorageError, sqlite3.Error, ValueError, TypeError, KeyError):
        return ['controller.db unreadable']
    finally:
        store.close()


def _git_out(checkout: Path, *args: str) -> str:
    try:
        proc = subprocess.run(['git', '-C', str(checkout), *args], capture_output=True, text=True,
                              timeout=LOCAL_GIT_TIMEOUT, check=False,
                              env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LifecycleError(f'git {args[0]} failed: {exc}') from exc
    if proc.returncode != 0:
        raise LifecycleError(f'git {args[0]} failed in checkout; refusing to delete it')
    return proc.stdout


def check_deletable(directory, repo: str, repositories: Path):
    """Refuse unless the checkout is a clean, fully pushed, managed clone directly under repositories.

    Runs before any change. Upstream state comes from the last fetch, so it is only as current
    as the local remote-tracking ref; no network is used.
    """
    if not isinstance(directory, str) or not Path(directory).is_absolute():
        raise LifecycleError('configured checkout path is not absolute; refusing to delete it')
    path = Path(directory)
    if path.is_symlink() or not path.is_dir():
        raise LifecycleError(f'checkout {path} is missing or a link; refusing to delete it')
    if path.parent.resolve() != repositories.resolve():
        raise LifecycleError(f'checkout is not directly under {repositories}; refusing to delete it')
    if (path / '.git').is_symlink() or not (path / '.git').is_dir():
        raise LifecycleError('checkout is not a git repository; refusing to delete it')
    origins = [v.strip() for v in _git_out(path, 'config', '--get-all', 'remote.origin.url').splitlines() if v.strip()]
    if len(origins) != 1 or not _same_repo(origins[0], repo):
        raise LifecycleError('checkout origin does not match the configured repository; refusing to delete it')
    if _git_out(path, 'status', '--porcelain', '--ignored').strip():
        raise LifecycleError('checkout has uncommitted, untracked or ignored files; refusing to delete it')
    if _git_out(path, 'stash', 'list').strip():
        raise LifecycleError('checkout has stashed changes; refusing to delete it')
    try:
        _git_out(path, 'rev-parse', '--abbrev-ref', '@{u}')
    except LifecycleError as exc:
        raise LifecycleError('checkout has no upstream branch; refusing to delete it') from exc
    if _git_out(path, 'rev-list', '--count', '@{u}..HEAD').strip() != '0':
        raise LifecycleError('checkout has commits not pushed to its upstream; refusing to delete it')
    # Every local branch, not only HEAD: a branch without upstream, or with commits no remote has,
    # would be destroyed with the checkout.
    branches = _git_out(path, 'for-each-ref', '--format=%(refname:short)%09%(upstream)', 'refs/heads/')
    for line in branches.splitlines():
        name, _, upstream = line.partition('\t')
        if not upstream.strip():
            raise LifecycleError(f'local branch {name} has no upstream; refusing to delete it')
    if _git_out(path, 'log', '--branches', '--not', '--remotes', '--oneline').strip():
        raise LifecycleError('a local branch has commits no remote has; refusing to delete it')
    # Linked worktrees live outside this checkout and would be left dangling when it is deleted.
    worktrees = [l[len('worktree '):] for l in _git_out(path, 'worktree', 'list', '--porcelain').splitlines()
                 if l.startswith('worktree ')]
    if [Path(w).resolve() for w in worktrees] != [path.resolve()]:
        raise LifecycleError('checkout has linked worktrees; refusing to delete it')


def _mark_project_removed(db: Path, name: str) -> float:
    """Set removed_at on the project's active row. Returns the stamp so a later failure can undo exactly this write."""
    stamp = time.time()
    store = storage.Store(db)
    try:
        with store.write() as tx:
            tx.conn.execute("UPDATE projects SET removed_at = ? WHERE name = ? AND removed_at IS NULL", (stamp, name))
    finally:
        store.close()
    return stamp


def _unmark_project_removed(db: Path, name: str, stamp: float):
    """Undo _mark_project_removed (only the row carrying that stamp)."""
    store = storage.Store(db)
    try:
        with store.write() as tx:
            tx.conn.execute("UPDATE projects SET removed_at = NULL WHERE name = ? AND removed_at = ?", (name, stamp))
    finally:
        store.close()


def remove(target: Path, repo_arg: str, *, environ, yes: bool = False, force: bool = False,
           delete_local_data: bool = False, ask=input, repositories: Path | None = None,
           drain_timeout: float = DEFAULT_DRAIN_TIMEOUT, sleep=time.sleep, clock=time.monotonic) -> str:
    refuse_agent(environ, 'remove')
    repo = canonical_repo(repo_arg)
    root = repositories if repositories is not None else Path.home() / 'repositories'
    with operation(target):
        refuse_while_transition_pending(target, 'the project list')  # #127 D: a pending transition blocks any settings write
        doc = _config(target)
        entry = _project(doc, repo)
        name = entry['name']
        busy = in_flight(target / 'state', name)
        if busy and not force:
            raise LifecycleError(f'{repo} has an in-flight cycle ({", ".join(busy)}); let it finish or use --force')
        if busy and delete_local_data:
            # Deleting state/projects/<name> would destroy the cycle files that --force keeps.
            raise LifecycleError('--delete-local-data cannot run while a cycle is in flight')
        directory = entry.get('directory')
        if delete_local_data:
            check_deletable(directory, repo, root)
        confirm(f'Remove {repo} from AutoController' + (' and delete its local checkout' if delete_local_data else ''),
                yes=yes, ask=ask)
        was_active = _stop_after_drain(target, drain_timeout, sleep, clock)
        # B5: the drain may have taken minutes. A cycle or an unpushed commit that appeared after
        # confirmation must refuse now, before any config write, and the service comes back.
        try:
            # --force keeps a cycle's files, but never lets --delete-local-data remove the checkout under one:
            # the post-drain re-check therefore runs whenever local data would be deleted, even with --force.
            if (not force or delete_local_data) and in_flight(target / 'state', name):
                raise LifecycleError(f'{repo} started an in-flight cycle while draining; nothing was changed')
            if delete_local_data:
                check_deletable(directory, repo, root)
        except LifecycleError as exc:
            if was_active and not start_service():
                raise LifecycleError(f'{exc}; the service did not restart, run autocontroller start') from exc
            raise
        db = target / 'state' / storage.DB_NAME
        marked = None
        try:
            if delete_local_data and db.is_file():  # never create controller.db here: an un-activated install has no rows
                # Marked before any deletion: if this write fails, the checkout and state directory are still intact.
                marked = _mark_project_removed(db, name)
            doc['projects'] = [p for p in doc['projects'] if p is not entry]
            _write_json(target / 'config.json', doc)
        except BaseException:
            # The old config is still in place: undo the row mark, bring the service back as it was, then raise.
            if marked is not None:
                _unmark_project_removed(db, name, marked)
            if was_active:
                start_service()
            raise
        if doc['projects']:
            if was_active and not start_service():
                raise LifecycleError(f'{repo} removed from config, but the service did not restart; run autocontroller start')
        elif systemctl('disable', '--now') != 0:
            raise LifecycleError(f'{repo} removed from config, but systemctl disable --now failed')
        if delete_local_data:
            shutil.rmtree(Path(directory))
            _remove(target / 'state' / 'projects' / name)
    if delete_local_data:
        return (f'removed {repo}; deleted checkout {directory}, state/projects/{name} and its controller.db rows '
                f'(marked removed); memory and GitHub state kept')
    return (f'removed {repo}; kept checkout {directory}, state/projects/{name} and controller.db rows; '
            f'memory and GitHub state kept')
