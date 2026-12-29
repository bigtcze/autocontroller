"""Shared SQLite controller state (issue #95). Standard library only.

One database per state directory: ``state/controller.db``. Owned by AutoController; no other
product writes it. File mode 0600; the state directory keeps its 0700 mode.

Connection contract (every connection): WAL journal (read-write only), ``foreign_keys=ON``,
``synchronous=FULL``, ``busy_timeout=5000``, ``isolation_level=None`` (autocommit) with explicit
``BEGIN IMMEDIATE`` for writes. A connection is never shared between threads: ``Store`` keeps one
connection per thread (``threading.local``). ``PRAGMA user_version`` is checked on every open
against ``SCHEMA_READ_WRITE``; an unknown or incompatible version raises ``StorageError`` and the
database is never recreated, cleared or migrated by a read-only open.

Lock order (documented, enforced by callers): the quota admission flock (``state/ai-quota.lock``)
is taken first, then a database transaction. No transaction is held while waiting for OpenCode,
GitHub, CI, a subprocess or a filesystem lifecycle operation.

This module is the public interface: callers import only ``storage``. It owns the version gate, the connections and the
write transaction (``Store``), and building, activating and gating the database. The other parts are:

- ``storage_connection``: errors, pragmas and the ``Reads``/``Writes`` bases; ``storage_schema``: DDL and migrations;
- ``storage_projects``, ``storage_tasks``, ``storage_executions``, ``storage_releases``, ``storage_quota`` and
  ``storage_models``: one domain each, with its shapes and its read and write operations;
- ``storage_transaction``: ``Tx``, all domains' writes in one unit of work; ``storage_import``: the legacy JSON import.

Imports go one way: this module imports the parts, and no part imports this module.
"""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import sqlite3
import stat
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from storage_connection import (
    BUSY_TIMEOUT_MS, DB_ENV, DB_NAME, ImportRefused, MarkerExists, StaleState, StorageBusy, StorageError,
    role_db_path, _apply_connection_pragmas, _ensure_private_file,
)
from storage_executions import (
    MARKER_BOOLEANS, MARKER_FIELDS, MARKER_PURPOSES, ExecutionReads, ExecutionStatus, Marker, _marker_view,
)
from storage_import import (
    CONFIG_FILE, COORDINATOR_KEYS, DECISION_OUTCOMES, LEGACY_CHECKPOINT_DROP, LEGACY_GLOBAL_FILES, LEGACY_PHASES,
    LEGACY_PROJECT_FILES, PROJECT_NAME_RE, RECOVERY_BUDGET_TEXT, RELEASE_TYPES, REPO_RE, RESTORE_DROP, RETRY_KINDS,
    REVIEW_MIGRATION_NOTE, TASK_KINDS, import_globals, import_legacy, import_projects, retire_legacy, _legacy_present,
)
from storage_models import (
    ROLES, ROLE_MODEL_RE, ROLE_VARIANT_RE, mark_role_import_owed, read_model_catalog, read_role_models,
    read_role_models_checked,
)
from storage_projects import Backoff, ProjectEntry, ProjectReads, sync_projects
from storage_quota import QuotaReads
from storage_releases import (
    AttributionRefusal, Qualification, ReleaseCoordinator, ReleasePhase, ReleaseReads, ReleaseType, Request,
)
from storage_schema import (
    EXECUTION_STATUS, MIGRATIONS, PHASES_RELEASE, PHASES_TASK, QUOTA_PROBE_PHASES, SCHEMA_VERSION, migrate,
    run_migration, user_version,
)
from storage_tasks import (
    BOOL_COLUMNS, CHECKPOINT_COLUMNS, CHECKPOINT_READ_ONLY, REQUIRED_CHECKPOINT_COLUMNS, REVIEW_EVIDENCE_KEY,
    REVIEW_NEGATIVE_KEYS, Checkpoint, Recovery, RecoveryEvidence, RetryEntry, ReviewEvidence, TaskKind, TaskPhase,
    TaskReads,
)
from storage_transaction import Tx

# The public names, whichever module defines them, and the two private helpers lifecycle.py uses.
__all__ = [
    "AttributionRefusal", "BOOL_COLUMNS", "BUSY_TIMEOUT_MS", "Backoff", "CHECKPOINT_COLUMNS", "CHECKPOINT_READ_ONLY",
    "CONFIG_FILE", "COORDINATOR_KEYS", "Checkpoint", "DB_ENV", "DB_NAME", "DECISION_OUTCOMES", "EXECUTION_STATUS",
    "ExecutionStatus", "ImportRefused", "LEGACY_CHECKPOINT_DROP", "LEGACY_GLOBAL_FILES", "LEGACY_PHASES",
    "LEGACY_PROJECT_FILES", "LIFECYCLE_LOCK_NAME", "MARKER_BOOLEANS", "MARKER_FIELDS", "MARKER_PURPOSES",
    "MIGRATIONS", "Marker", "MarkerExists", "PHASES_RELEASE", "PHASES_TASK", "PROJECT_NAME_RE", "ProjectEntry",
    "QUOTA_PROBE_PHASES", "Qualification", "RECOVERY_BUDGET_TEXT", "RELEASE_TYPES", "REPO_RE",
    "REQUIRED_CHECKPOINT_COLUMNS", "RESTORE_DROP", "RETRY_KINDS", "REVIEW_EVIDENCE_KEY", "REVIEW_MIGRATION_NOTE",
    "REVIEW_NEGATIVE_KEYS", "ROLES", "ROLE_MODEL_RE", "ROLE_VARIANT_RE", "ROLLBACK_INCOMING",
    "ROLLBACK_INCOMING_DONE", "Recovery", "RecoveryEvidence", "ReleaseCoordinator", "ReleasePhase", "ReleaseType",
    "Request", "RetryEntry", "ReviewEvidence", "SCHEMA_READ_WRITE", "SCHEMA_VERSION", "StaleState", "StorageBusy",
    "StorageError", "Store", "TASK_KINDS", "TRANSITION_RECORD", "TaskKind", "TaskPhase", "Tx", "_legacy_present",
    "_marker_view", "activate", "connect", "create_database", "dry_run_import", "import_globals", "import_legacy",
    "import_projects", "migrate", "migrate_existing", "read_model_catalog", "read_role_models",
    "read_role_models_checked", "remove_tree", "retire_legacy", "role_db_path", "run_migration", "sync_projects",
    "transition_pending", "user_version",
]

# Read by lifecycle with ``ast`` from a target tree (never imported): keep a plain literal tuple in this file.
SCHEMA_READ_WRITE = (1, 2, 3, 4, 5, 6, 7, 8)


def connect(path: str | os.PathLike[str], *, readonly: bool = False) -> sqlite3.Connection:
    """Open one connection with the contract pragmas and check the schema version.

    Never creates, migrates, recreates or clears a database. A missing file is an error for
    both modes (fresh databases are created only by ``create_database``).
    """
    path = Path(path)
    if not path.is_file():
        raise StorageError(f"no controller database at {path}")
    # check_same_thread=False only lets Store.close() close a per-thread connection from the owner thread's
    # shutdown; each connection is still used only by the thread that opened it (Store keeps them thread-local).
    if readonly:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=BUSY_TIMEOUT_MS / 1000,
                               check_same_thread=False)
    else:
        _ensure_private_file(path)
        conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000, check_same_thread=False)
    try:
        # The version gate runs before journal_mode=WAL, so an unknown or newer database is never modified.
        _apply_connection_pragmas(conn, readonly=False, wal=False)
        version = user_version(conn)
        if version not in SCHEMA_READ_WRITE:
            raise StorageError(f"database schema {version} is not readable/writable by this release "
                               f"(supports {list(SCHEMA_READ_WRITE)})")
        if not readonly:
            if conn.execute("PRAGMA journal_mode = WAL").fetchone()[0].lower() != "wal":
                raise StorageError("database refused WAL journal mode")
        else:
            conn.execute("PRAGMA query_only = 1")
    except sqlite3.DatabaseError as exc:
        conn.close()
        raise StorageError(f"cannot open controller database: {exc}") from exc
    except BaseException:
        conn.close()
        raise
    return conn


class Store(ProjectReads, TaskReads, ExecutionReads, ReleaseReads, QuotaReads):
    """Per-thread connections to one database. Never share a connection between threads."""

    def __init__(self, path: str | os.PathLike[str], *, readonly: bool = False) -> None:
        self.path = Path(path)
        self.readonly = readonly
        self._tls = threading.local()
        self._opened: list[sqlite3.Connection] = []  # every per-thread connection, for close()
        self._opened_lock = threading.Lock()
        # Open (and schema-check) in the constructing thread, so an incompatible database fails at startup.
        self._conn()

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._tls, "conn", None)
        if conn is None:
            conn = connect(self.path, readonly=self.readonly)
            self._tls.conn = conn
            with self._opened_lock:
                self._opened.append(conn)
        return conn

    def read(self) -> sqlite3.Connection:
        """Read-only view on this thread's connection (no BEGIN; autocommit reads are consistent)."""
        return self._conn()

    @contextmanager
    def write(self) -> Iterator[Tx]:
        """One short write transaction: BEGIN IMMEDIATE, commit on success, rollback on any error.

        Lock contention is bounded by busy_timeout at BEGIN; exhaustion raises StorageBusy and
        the caller backs off. Never call subprocess, network or lifecycle waits inside.
        """
        if self.readonly:
            raise StorageError("write attempted on a read-only store")
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise StorageBusy(f"controller database busy: {exc}") from exc
            raise StorageError(str(exc)) from exc
        tx = Tx(conn)
        try:
            yield tx
            conn.execute("COMMIT")
        except BaseException:
            # Covers a body error and a failed COMMIT alike: the connection must never stay mid-transaction.
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass  # no transaction is open (COMMIT already ended it) or the connection is unusable
            raise

    def close(self) -> None:
        """Close every per-thread connection this store opened. Callers must not use the store afterwards."""
        with self._opened_lock:
            opened, self._opened = self._opened, []
        for conn in opened:
            conn.close()
        self._tls = threading.local()


def migrate_existing(path: str | os.PathLike[str]) -> int:
    """Apply pending migrations to an existing writable database (the controller's activation path only).

    Returns the schema version the database had before this call (equal to SCHEMA_VERSION when it was already current).
    The controller's activation ignores it; the tests read it. Refuses a missing file, a newer schema, or one this release cannot read.
    Other data is left untouched. Below schema 2 the one-time role import is marked owed first, in its own transaction,
    so a failure in any later migration step or in the import itself leaves it owed for the next activation (issue #333).
    """
    conn = connect(path)  # version gate first: an unreadable or newer database is refused, never modified
    try:
        before = user_version(conn)
        if before < 2:
            conn.execute("BEGIN IMMEDIATE")
            try:
                mark_role_import_owed(conn)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        migrate(conn)
        return before
    finally:
        conn.close()


def create_database(path: str | os.PathLike[str], *, origin: str, now: float | None = None) -> None:
    """Create a brand-new database with the full migration chain and its meta row.

    Used for fresh installs and by the activation build (``controller.db.tmp``). Refuses to
    overwrite an existing file. ``origin`` is 'fresh' or 'v1-json'.
    """
    if origin not in ("fresh", "v1-json"):
        raise ValueError("origin must be 'fresh' or 'v1-json'")
    path = Path(path)
    if path.exists():
        raise StorageError(f"refusing to create over existing database {path}")
    _ensure_private_file(path)
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000)
    try:
        _apply_connection_pragmas(conn, readonly=False)
        migrate(conn)
        stamp = time.time() if now is None else float(now)
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("INSERT INTO meta(id, schema_version, created_at, origin) "
                         "VALUES (1, ?, ?, ?)", (SCHEMA_VERSION, stamp, origin))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def activate(state_dir: str | os.PathLike[str], config: dict[str, Any], *, install_root: str | os.PathLike[str],
             lock_held_by_caller: bool = False, owe_role_import: bool = False) -> dict[str, Any] | None:
    """Build and atomically publish ``controller.db`` from the legacy JSON (design D6 item 7).

    Returns None when ``controller.db`` already exists (no re-import). Raises StorageError while
    ``transition_pending(install_root)`` reports a transition, and refuses WAL/SHM files without a database.
    ``lock_held_by_caller``: the controller holds lifecycle.lock itself (see transition_pending).
    ``owe_role_import``: the controller's activation asks for the one-time OMO role import; it is recorded in the
    same transaction that publishes the file, so it survives a failure after publish (issue #333). Other callers
    (a fresh install built by ``lifecycle``) leave it unset: the import is skipped there.
    The build runs in a DELETE-journal temp file and is published only after integrity and FK checks pass.
    """
    state_dir = Path(state_dir)
    db = state_dir / DB_NAME
    tmp = state_dir / (DB_NAME + ".tmp")
    if db.exists():
        return None
    pending = transition_pending(install_root, lock_held_by_caller=lock_held_by_caller)
    if pending is not None:
        raise StorageError(f"activation refused: {pending}")
    if (state_dir / (DB_NAME + "-wal")).exists() or (state_dir / (DB_NAME + "-shm")).exists():
        raise StorageError("controller.db-wal/-shm exist without controller.db; refusing to activate")
    for stale in (tmp, *(state_dir / (DB_NAME + suffix) for suffix in (".tmp-journal", ".tmp-wal", ".tmp-shm"))):
        stale.unlink(missing_ok=True)
    origin = "v1-json" if _legacy_present(state_dir) else "fresh"
    _ensure_private_file(tmp)
    conn = sqlite3.connect(tmp, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
    try:
        _apply_connection_pragmas(conn, readonly=False, wal=False)
        conn.execute("PRAGMA journal_mode = DELETE")
        migrate(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            summary = import_legacy(state_dir, config, Tx(conn))
            conn.execute("INSERT INTO meta(id, schema_version, created_at, origin, import_summary) "
                         "VALUES (1, ?, ?, ?, ?)", (SCHEMA_VERSION, time.time(), origin,
                                                    json.dumps(summary, sort_keys=True, default=str)))
            if owe_role_import:
                mark_role_import_owed(conn)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise StorageError("integrity_check failed on the activation build")
        if conn.execute("PRAGMA foreign_key_check").fetchall():
            raise StorageError("foreign key violations on the activation build")
    except BaseException:
        conn.close()
        tmp.unlink(missing_ok=True)
        raise
    conn.close()
    fd = os.open(tmp, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, db)
    _fsync_dir(state_dir)
    return summary


def dry_run_import(state_dir: str | os.PathLike[str], config: dict[str, Any]) -> dict[str, Any]:
    """Validate the import in ``:memory:``: migrations and the whole import in one transaction. Writes no file."""
    conn = sqlite3.connect(":memory:", isolation_level=None)
    try:
        _apply_connection_pragmas(conn, readonly=False, wal=False)  # a memory database cannot use WAL
        migrate(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            summary = import_legacy(Path(state_dir), config, Tx(conn))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        problems = conn.execute("PRAGMA foreign_key_check").fetchall()
        if problems:
            raise StorageError(f"foreign key violations after dry-run import: {len(problems)}")
        return summary
    finally:
        conn.close()


# --- transition gate (D6 items 1, 9) -----------------------------------------------------------------
LIFECYCLE_LOCK_NAME = "lifecycle.lock"
TRANSITION_RECORD = Path("updates") / "transition.json"
ROLLBACK_INCOMING = Path("rollback") / "incoming"
# #127 R2: abort_swap renames incoming here before it deletes it, so a crash mid-deletion leaves no half-removed
# incoming. Leftover *done* is never a pending transition (transition_pending ignores it); lifecycle removes it.
ROLLBACK_INCOMING_DONE = Path("rollback") / "incoming.done"


def _grant_owner_rwx_below(directory: Path) -> None:
    """Add owner rwx to every REAL directory under directory, top-down, before each one is listed. Symlinks are never
    followed or changed; a link's target keeps its mode and contents."""
    st = directory.lstat()
    if not stat.S_ISDIR(st.st_mode):
        return  # a symlink (or anything not a directory) is left alone
    if stat.S_IMODE(st.st_mode) & 0o700 != 0o700:
        os.chmod(directory, stat.S_IMODE(st.st_mode) | 0o700)
    for child in directory.iterdir():
        _grant_owner_rwx_below(child)


def remove_tree(path: Path) -> None:
    """shutil.rmtree, except that a read-only real directory (a PermissionError) gets owner rwx first, so the tree
    can be deleted. Only on PermissionError: a second failure propagates. Never follows a symlink."""
    try:
        shutil.rmtree(path)
    except PermissionError:
        _grant_owner_rwx_below(path)
        shutil.rmtree(path)


def _lock_held(lock_path: Path) -> bool:
    """True only while another process holds an exclusive flock on ``lock_path`` (non-blocking probe)."""
    try:
        fd = os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False  # no lock file: nobody can hold it
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def transition_pending(install_root: str | os.PathLike[str], *, lock_held_by_caller: bool = False) -> str | None:
    """Reason a version transition is pending in ``install_root``, or None when activation may proceed.

    ``lock_held_by_caller``: the caller holds lifecycle.lock exclusively itself (controller activation), so the
    lock probe must not refuse on its own flock. Record and incoming are still checked.
    """
    root = Path(install_root)
    if (root / ROLLBACK_INCOMING).exists():
        return "rollback/incoming exists (interrupted update or rollback)"
    if (root / TRANSITION_RECORD).exists():
        return "updates/transition.json exists (transition not committed)"
    if not lock_held_by_caller and _lock_held(root / LIFECYCLE_LOCK_NAME):
        return "lifecycle.lock is held (updater, rollback or remove running)"
    return None
