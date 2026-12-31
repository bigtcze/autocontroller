"""Test helpers for controller.db fixtures: create, seed and read the quota and GitHub budget state.

Every helper opens and closes its own connection, so tests never leak a database handle.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import storage  # noqa: E402


def schema_one_database(path) -> Path:
    """A real schema-1 database (a populated v1.1.x-shaped install): create the current one, then drop what later schemas add.

    Each later schema's column or table is removed, and user_version is set to 1, so the file is the schema a stopped
    upgraded install keeps until the controller migrates it (#301).
    """
    path = Path(path)
    storage.create_database(path, origin="v1-json", now=1.0)
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE model_catalog")  # schema 4 tables: absent before schema 2
    conn.execute("DROP TABLE model_aliases")
    conn.execute("DROP TABLE role_models")
    conn.execute("ALTER TABLE retries DROP COLUMN deferred")  # a database created before schema 3
    conn.execute("ALTER TABLE quota_probe DROP COLUMN failures")  # a database created before schema 5
    conn.execute("ALTER TABLE tasks DROP COLUMN selection_snapshot")  # a database created before schema 6
    conn.execute("DROP TABLE issue_blockers")  # a database created before schema 6
    conn.execute("ALTER TABLE project_runtime DROP COLUMN standard_issue")  # a database created before schema 7
    conn.execute("ALTER TABLE project_runtime DROP COLUMN standard_target")
    for column in ("retired_generation", "retired_reason", "retired_at"):  # a database created before schema 8
        conn.execute(f"ALTER TABLE quota_models DROP COLUMN {column}")
    for column in ("progress_mark", "progress_since", "progress_history", "progress_stalls"):  # before schema 9 (#349)
        conn.execute(f"ALTER TABLE tasks DROP COLUMN {column}")
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()
    return path


def ensure_db(path) -> Path:
    """Create a fresh controller.db at ``path`` (parents included) unless one already exists."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        storage.create_database(path, origin="fresh")
    return path


def seed_quota(path, state: dict) -> None:
    """Replace the quota state with ``state`` (schema-1 shape, as save_quota expects)."""
    store = storage.Store(ensure_db(path))
    try:
        with store.write() as tx:
            tx.save_quota(state)
    finally:
        store.close()


def assign_roles(path, model: str = 'example-provider/big', roles=None) -> Path:
    """Give each native role (all five by default) a model in controller.db, the rows the runtime reads."""
    import agent_roles
    path = ensure_db(path)
    store = storage.Store(path)
    try:
        with store.write() as tx:
            for role in roles or agent_roles.ROLES:
                tx.set_role_model(role, model, None)
    finally:
        store.close()
    return path


def clear_roles(path) -> Path:
    """Clear the model of every native role in controller.db (the unassigned world; the store's own write path)."""
    import agent_roles
    path = ensure_db(path)
    store = storage.Store(path)
    try:
        with store.write() as tx:
            for role in agent_roles.ROLES:
                tx.set_role_model(role, None, None)
    finally:
        store.close()
    return path


def read_quota(path, default=None):
    """The quota state (load_quota), or ``default`` when controller.db is missing."""
    try:
        store = storage.Store(Path(path), readonly=True)
    except storage.StorageError:
        return default
    try:
        return store.load_quota()
    finally:
        store.close()


def seed_budget(path, snapshot: dict) -> None:
    """Replace the GitHub budget snapshot in controller.db (created on first use)."""
    store = storage.Store(ensure_db(path))
    try:
        with store.write() as tx:
            tx.save_budget(snapshot)
    finally:
        store.close()


def read_budget(path, default=None):
    """The GitHub budget snapshot (load_budget), or ``default`` when controller.db is missing."""
    try:
        store = storage.Store(Path(path), readonly=True)
    except storage.StorageError:
        return default
    try:
        return store.load_budget()
    finally:
        store.close()


def seed_memory_grant(state_home, project: str, grant: dict | None) -> None:
    """Set the memory grant row of ``project`` (None clears it). The project must be registered."""
    store = storage.Store(ensure_db(Path(state_home) / storage.DB_NAME))
    try:
        with store.write() as tx:
            tx.set_memory_grant(project, None if grant is None else dict(grant))
    finally:
        store.close()


def read_memory_grant(state_home, project: str, default=None):
    """The memory grant row of ``project`` (load_memory_grant), or ``default`` when absent or controller.db is missing."""
    try:
        store = storage.Store(Path(state_home) / storage.DB_NAME, readonly=True)
    except storage.StorageError:
        return default
    try:
        grant = store.load_memory_grant(project)
    finally:
        store.close()
    return default if grant is None else grant


def seed_memory_counters(state_home, increments: dict) -> None:
    """Add to the operational memory counters in controller.db (created on first use)."""
    store = storage.Store(ensure_db(Path(state_home) / storage.DB_NAME))
    try:
        with store.write() as tx:
            tx.add_memory_counters(dict(increments))
    finally:
        store.close()


def read_memory_counters(state_home, default=None):
    """The operational memory counters (load_memory_counters), or ``default`` when controller.db is missing."""
    try:
        store = storage.Store(Path(state_home) / storage.DB_NAME, readonly=True)
    except storage.StorageError:
        return default
    try:
        return store.load_memory_counters()
    finally:
        store.close()


def ensure_owned_task(state_home, project: str) -> None:
    """Create the owned unfinished task of ``project`` when none exists (the wrapper's marker needs one)."""
    store = storage.Store(ensure_db(Path(state_home) / storage.DB_NAME))
    try:
        with store.write() as tx:
            if not tx.conn.execute("SELECT 1 FROM tasks t JOIN projects p ON p.id = t.project_id "
                                   "WHERE p.name = ? AND t.owned = 1 AND t.finished_at IS NULL", (project,)).fetchone():
                tx.save_checkpoint(project, {"kind": "issue", "number": 1, "url": "", "phase": "code"})
    finally:
        store.close()


def seed_marker(state_home, project: str, marker: dict) -> None:
    """Set the pending marker of ``project`` (the wrapper's old cycle.pending dict) in controller.db.

    The marker is the project's unreleased execution, so it needs an owned unfinished task: one is created when absent.
    An existing marker is replaced whole, as the wrapper's atomic replace does. A seed without a title stays
    title-less (the v1 legacy shape); only the wrapper's exclusive create requires a title.
    """
    store = storage.Store(ensure_db(Path(state_home) / storage.DB_NAME))
    try:
        with store.write() as tx:
            if not tx.conn.execute("SELECT 1 FROM tasks t JOIN projects p ON p.id = t.project_id "
                                   "WHERE p.name = ? AND t.owned = 1 AND t.finished_at IS NULL", (project,)).fetchone():
                tx.save_checkpoint(project, {"kind": "issue", "number": 1, "url": "", "phase": "code"})
        with store.write() as tx:
            exists, title = tx.marker_title(project)
            if not exists:
                tx.create_marker(project, dict(marker))
            else:
                tx.replace_marker(project, dict(marker), expected_title=title)
    finally:
        store.close()


def release_marker(state_home, project: str) -> None:
    """Release (unlink) the pending marker of ``project``; no-op when absent."""
    store = storage.Store(ensure_db(Path(state_home) / storage.DB_NAME))
    try:
        if store.load_marker(project) is not None:
            with store.write() as tx:
                tx.release_marker(project)
    finally:
        store.close()


def read_marker(state_home, project: str, default=None):
    """The pending marker of ``project`` as the wrapper reads it (None when absent or controller.db is missing)."""
    try:
        store = storage.Store(Path(state_home) / storage.DB_NAME, readonly=True)
    except storage.StorageError:
        return default
    try:
        marker = store.load_marker(project)
    finally:
        store.close()
    return default if marker is None else marker


def register_project(state_home, name: str, repo: str, checkout) -> Path:
    """Create controller.db under ``state_home`` and register ``name`` (an active row), as production activation does.

    Workers fail closed without an active project row, so every worker test registers its project first.
    """
    state_home = Path(state_home)
    db = ensure_db(state_home / storage.DB_NAME)
    store = storage.Store(db)
    try:
        with store.write() as tx:
            storage.sync_projects(tx, {"projects": [{"name": name, "repo": repo, "directory": str(checkout)}]})
    finally:
        store.close()
    return db


def _state(worker):
    """The WorkerState of a ProjectWorker; a plain (name, db) stand-in is its own state."""
    return getattr(worker, "state", worker)


def seed_checkpoint(worker, cp: dict) -> None:
    """Replace the owned task's checkpoint of ``worker`` (creates the owned task when none exists; phase defaults to code)."""
    cp = {"phase": "code", **cp}
    with _state(worker).db.write() as tx:
        tx.save_checkpoint(_state(worker).name, cp)


def seed_recovery(worker, record: dict) -> None:
    """Store the recovery record ``{task, phase, evidence, count, fresh_root_due}`` on the owned task of ``worker``."""
    with _state(worker).db.write() as tx:
        tx.set_recovery(_state(worker).name, dict(record))


def read_checkpoint(worker) -> dict:
    """The owned task's checkpoint of ``worker`` ({} when none)."""
    return _state(worker).db.load_checkpoint(_state(worker).name)


def seed_retry(worker, key: str, entry: dict) -> None:
    """Set retry ``key`` (``kind:number``) for ``worker`` from a dict with failures, until and reason."""
    kind, _, number = key.partition(":")
    with _state(worker).db.write() as tx:
        tx.set_retry(_state(worker).name, kind, int(number), failures=int(entry.get("failures", 1)),
                     until=float(entry.get("until", 0)), reason=str(entry.get("reason", "")),
                     hold_settled=bool(entry.get("hold_settled", False)))


def read_retries(worker) -> dict:
    """The retry map of ``worker`` keyed ``kind:number``."""
    return _state(worker).db.load_retries(_state(worker).name)


def seed_release(worker, coord: dict) -> None:
    """Persist the release coordinator dict of ``worker`` (controller shape)."""
    with _state(worker).db.write() as tx:
        tx.save_release(_state(worker).name, dict(coord))


def read_release(worker) -> dict:
    """The coordinator dict of ``worker`` ({} when no release is open)."""
    return _state(worker).db.load_release(_state(worker).name) or {}


def seed_runtime(worker, fields: dict) -> None:
    """Set project_runtime columns (unsafe group, bootstrap, selector idle, legacy flag, memory) for ``worker``."""
    with _state(worker).db.write() as tx:
        tx.set_runtime(_state(worker).name, dict(fields))


def read_runtime(worker) -> dict:
    """The non-empty project_runtime columns of ``worker``."""
    return _state(worker).db.load_runtime(_state(worker).name)


def seed_parked(worker, cp: dict) -> None:
    """Insert an imported parked task (owned=0) for ``worker``, the way the storage import stores a parked copy."""
    with _state(worker).db.write() as tx:
        tx.save_checkpoint(_state(worker).name, dict(cp), owned=False)


def clear_checkpoint(worker) -> None:
    """Retire the owned task of ``worker`` (the old cycle-file unlink): no owned checkpoint remains afterwards."""
    _state(worker).finish_checkpoint("test-reset")
