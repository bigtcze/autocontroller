"""Test helpers for controller.db fixtures: create, seed and read the quota and GitHub budget state.

Every helper opens and closes its own connection, so tests never leak a database handle.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import storage  # noqa: E402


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


def seed_checkpoint(worker, cp: dict) -> None:
    """Replace the owned task's checkpoint of ``worker`` (creates the owned task when none exists; phase defaults to code)."""
    cp = {"phase": "code", **cp}
    with worker.db.write() as tx:
        tx.save_checkpoint(worker.name, cp)


def seed_recovery(worker, record: dict) -> None:
    """Store the recovery record ``{task, phase, evidence, count, fresh_root_due}`` on the owned task of ``worker``."""
    with worker.db.write() as tx:
        tx.set_recovery(worker.name, dict(record))


def read_checkpoint(worker) -> dict:
    """The owned task's checkpoint of ``worker`` ({} when none)."""
    return worker.db.load_checkpoint(worker.name)


def seed_retry(worker, key: str, entry: dict) -> None:
    """Set retry ``key`` (``kind:number``) for ``worker`` from a dict with failures, until and reason."""
    kind, _, number = key.partition(":")
    with worker.db.write() as tx:
        tx.set_retry(worker.name, kind, int(number), failures=int(entry.get("failures", 1)),
                     until=float(entry.get("until", 0)), reason=str(entry.get("reason", "")),
                     hold_settled=bool(entry.get("hold_settled", False)))


def read_retries(worker) -> dict:
    """The retry map of ``worker`` keyed ``kind:number``."""
    return worker.db.load_retries(worker.name)


def seed_release(worker, coord: dict) -> None:
    """Persist the release coordinator dict of ``worker`` (controller shape)."""
    with worker.db.write() as tx:
        tx.save_release(worker.name, dict(coord))


def read_release(worker) -> dict:
    """The coordinator dict of ``worker`` ({} when no release is open)."""
    return worker.db.load_release(worker.name) or {}


def seed_runtime(worker, fields: dict) -> None:
    """Set project_runtime columns (unsafe group, bootstrap, selector idle, legacy flag, memory) for ``worker``."""
    with worker.db.write() as tx:
        tx.set_runtime(worker.name, dict(fields))


def read_runtime(worker) -> dict:
    """The non-empty project_runtime columns of ``worker``."""
    return worker.db.load_runtime(worker.name)


def seed_parked(worker, cp: dict) -> None:
    """Insert an imported parked task (owned=0) for ``worker``, the way the storage import stores a parked copy."""
    with worker.db.write() as tx:
        tx.save_checkpoint(worker.name, dict(cp), owned=False)


def clear_checkpoint(worker) -> None:
    """Retire the owned task of ``worker`` (the old cycle-file unlink): no owned checkpoint remains afterwards."""
    worker.finish_checkpoint("test-reset")
