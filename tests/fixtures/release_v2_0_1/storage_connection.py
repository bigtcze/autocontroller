"""Connection contract and transaction primitives shared by every storage module (issue #160).

Holds the storage errors, the database location, the pragmas every connection gets, and the two bases the domain
modules extend: ``Reads`` (operations on the calling thread's connection) and ``Writes`` (operations inside the one open
transaction). It imports no other storage module. ``storage.Store`` owns the connections and the write transaction: domain
modules never begin or end one, and only the ``read_*`` functions of ``storage_models`` open a connection, read-only.
"""
from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

DB_NAME = "controller.db"
DB_ENV = "AUTOCONTROLLER_DB"
BUSY_TIMEOUT_MS = 5000


class StorageError(RuntimeError):
    """Incompatible, corrupt or unreadable database. Never recovered by clearing state."""


class StorageBusy(StorageError):
    """Bounded lock contention exhausted. Callers back off; nothing is admitted on this error."""


class StaleState(StorageError):
    """A row revision changed since it was loaded. The caller reloads and retries its decision."""


class MarkerExists(StorageError):
    """The project already has an unreleased execution (its pending marker). Exactly one may exist."""


class ImportRefused(StorageError):
    """Malformed authoritative legacy input. Carries the path and a short reason."""

    def __init__(self, path: str | os.PathLike[str], reason: str):
        super().__init__(f"{path}: {reason}")
        self.path = str(path)
        self.reason = reason


def role_db_path(environ: Mapping[str, str], root: str | os.PathLike[str]) -> Path:
    """The controller database the managed runtime reads role rows from: AUTOCONTROLLER_DB when set (absolute),
    else <root>/state/controller.db. One rule shared by serve and the web digest, so they always read the same file.
    Raises ValueError for a relative override."""
    override = environ.get(DB_ENV)
    if override is None:
        return Path(root) / "state" / DB_NAME
    if not os.path.isabs(override):
        raise ValueError(f"{DB_ENV} must be an absolute path")
    return Path(override)


def _apply_connection_pragmas(conn: sqlite3.Connection, *, readonly: bool, wal: bool = True) -> None:
    """Connection contract pragmas. ``wal=False`` skips only the journal-mode switch (a memory or tmp build)."""
    conn.isolation_level = None  # autocommit; writes use explicit BEGIN IMMEDIATE
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = FULL")
    if readonly:
        conn.execute("PRAGMA query_only = 1")
    elif wal:
        if conn.execute("PRAGMA journal_mode = WAL").fetchone()[0].lower() != "wal":
            raise StorageError("database refused WAL journal mode")


def _ensure_private_file(path: Path) -> None:
    """Create the database file with mode 0600 before SQLite opens it (no world-readable window)."""
    if not path.exists():
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.close(fd)
    os.chmod(path, 0o600)


def _snapshot_read(conn: sqlite3.Connection, loader: Callable[[sqlite3.Connection], dict[str, Any]]) -> dict[str, Any]:
    """Run ``loader`` inside one deferred read transaction, so every table is read from the same snapshot.

    A deferred BEGIN takes no write lock, so this also works on a ``query_only`` connection. The
    transaction is always ended: COMMIT on success, ROLLBACK on any error.
    """
    conn.execute("BEGIN")
    try:
        result = loader(conn)
        conn.execute("COMMIT")
        return result
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass  # the transaction already ended, or the connection is unusable
        raise


def _rowid(cursor: sqlite3.Cursor) -> int:
    """The row id of the INSERT that produced ``cursor``. sqlite3 types it Optional; an INSERT always sets it."""
    if cursor.lastrowid is None:
        raise StorageError("INSERT did not report a row id")
    return int(cursor.lastrowid)


class Reads:
    """Base of the read operations. ``storage.Store`` supplies the per-thread connection."""

    def _conn(self) -> sqlite3.Connection:
        raise NotImplementedError


class Writes:
    """Base of the write operations: every one runs on ``conn``, inside the transaction ``Store.write`` opened."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def _project_id(self, name: str) -> int:
        row = self.conn.execute("SELECT id FROM projects WHERE name = ? AND removed_at IS NULL", (name,)).fetchone()
        if row is None:
            raise StorageError(f"unknown active project {name!r}")
        return int(row[0])
