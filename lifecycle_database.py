"""The controller.db gate for lifecycle changes: the schema version check, fresh database
creation for a new install and the role write. `_create_fresh_database` takes lifecycle.lock without waiting, so it
never races an update or rollback. `open_current_store` and `write_role` do not take it: they refuse while lifecycle.lock
is held or a transition is pending, and the caller decides whether it holds the lock."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import sqlite3

import storage

import lifecycle_base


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
    with lifecycle_base.locked(target / lifecycle_base.LIFECYCLE_LOCK, blocking=False):
        if (state / storage.DB_NAME).exists():
            return  # another writer published it before this one took the lock
        if storage._legacy_present(state):
            raise lifecycle_base.LifecycleError(NO_DATABASE_YET)
        pending = storage.transition_pending(target, lock_held_by_caller=True)
        if pending is not None:
            message = f'controller.db cannot be created while {pending}; retry after it finishes'
            raise lifecycle_base.LifecycleError(message, public=message)
        if (state / (storage.DB_NAME + '-wal')).exists() or (state / (storage.DB_NAME + '-shm')).exists():
            raise lifecycle_base.LifecycleError('controller.db-wal/-shm exist without controller.db; start autocontroller to recover')
        config = _fresh_config(target)
        try:
            built = storage.activate(state, config, install_root=target, lock_held_by_caller=True)
        except storage.StorageError as exc:
            raise lifecycle_base.LifecycleError(f'controller.db could not be created: {exc}',
                                                public='controller.db could not be created; check the state directory and the '
                                                       'service log') from exc
        if built is not None:
            # Same as the controller's activation: register the config projects after the build. activate imports only
            # legacy JSON, so a fresh build has no config project rows yet. A failure is a refusal, not a traceback.
            store = storage.Store(state / storage.DB_NAME)
            try:
                with store.write() as tx:
                    storage.sync_projects(tx, config)
            except storage.StorageError as exc:
                raise lifecycle_base.LifecycleError(f'controller.db was created but its projects could not be registered: {exc}',
                                                    public='controller.db was created but its projects could not be registered; '
                                                           'check the service log') from exc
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
        message = f'config.json cannot be read: {exc.__class__.__name__}'
        raise lifecycle_base.LifecycleError(message, public=message) from exc
    if not isinstance(config, dict):
        raise lifecycle_base.LifecycleError('config.json must contain a JSON object')
    return config


def open_current_store(target: Path, *, what: str = 'roles') -> storage.Store:
    """The one schema gate for controller.db writes made from this checkout (roles, the model catalog). Never upgrades:
    only the controller's locked activation does. A missing database is created here for a fresh install (see
    _create_fresh_database); a schema other than the release's is refused with the user-facing message. The caller owns
    the returned store and closes it. Refuses while lifecycle.lock is held (an update, rollback, recover, uninstall or
    remove is changing the install): a write made then would race the transition's state copy or restore."""
    if lifecycle_base._lifecycle_lock_held(target / lifecycle_base.LIFECYCLE_LOCK):
        message = (f'{what} cannot be changed now: lifecycle.lock is held by an update, rollback or uninstall; '
                   'retry later')
        raise lifecycle_base.LifecycleError(message, public=message)
    lifecycle_base.refuse_while_transition_pending(target, what)
    db = target / 'state' / storage.DB_NAME
    if not db.exists():
        _create_fresh_database(target)
    found = current_schema_version(target)
    if found is None:
        raise lifecycle_base.LifecycleError(NO_DATABASE_YET, public=NO_DATABASE_YET)
    if found > storage.SCHEMA_VERSION:
        message = f'controller.db is at schema {found}; this release supports {storage.SCHEMA_VERSION}'
        raise lifecycle_base.LifecycleError(message, public=message)
    if found < storage.SCHEMA_VERSION:
        message = (f'controller.db is at schema {found}, not {storage.SCHEMA_VERSION}; '
                   f'start autocontroller once to upgrade it before changing {what}')
        raise lifecycle_base.LifecycleError(message, public=message)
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
        message = f'unknown role {role!r}'
        raise lifecycle_base.LifecycleError(message, public=message)
    store = open_current_store(target)
    try:
        with store.write() as tx:
            try:
                if check is not None:
                    check(tx)
                tx.set_role_model(role, model, variant)
            except ValueError as exc:
                # storage_models raises these with the caller's own role/model/variant text: authored, shown as written.
                raise lifecycle_base.LifecycleError(str(exc), public=str(exc)) from exc
    finally:
        store.close()


def target_schema_read_write(tree: Path) -> tuple[int, ...] | None:
    """The SCHEMA_READ_WRITE literal of a tree's storage.py, read with ast (never imported). None: JSON-only tree."""
    path = tree / 'storage.py'
    if not path.is_file():
        return None
    try:
        module = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    except (OSError, UnicodeDecodeError, SyntaxError, ValueError, TypeError, RecursionError, MemoryError) as exc:
        raise lifecycle_base.LifecycleError(f'target storage.py is unreadable; refusing before any stop: {exc}') from exc
    for node in module.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'SCHEMA_READ_WRITE'
                                                for t in node.targets):
            try:
                value = ast.literal_eval(node.value)
            except (ValueError, TypeError, SyntaxError, RecursionError, MemoryError) as exc:
                raise lifecycle_base.LifecycleError('target SCHEMA_READ_WRITE is not a literal; refusing before any stop') from exc
            if not (isinstance(value, tuple) and all(type(v) is int for v in value)):
                raise lifecycle_base.LifecycleError('target SCHEMA_READ_WRITE is not a tuple of integers; refusing before any stop')
            return value
    raise lifecycle_base.LifecycleError('target storage.py declares no SCHEMA_READ_WRITE; refusing before any stop')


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
        raise lifecycle_base.LifecycleError(f'controller.db unreadable ({exc}); refusing before any stop',
                                            public='controller.db is unreadable; refusing before any stop') from exc
    try:
        return int(conn.execute('PRAGMA user_version').fetchone()[0])
    except (sqlite3.Error, storage.StorageError, TypeError, ValueError) as exc:
        raise lifecycle_base.LifecycleError(f'controller.db unreadable ({exc}); refusing before any stop',
                                            public='controller.db is unreadable; refusing before any stop') from exc
    finally:
        conn.close()
