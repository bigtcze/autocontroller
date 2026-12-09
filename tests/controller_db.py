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
