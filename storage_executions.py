"""Execution persistence: execution rows and the wrapper's pending marker (one unreleased execution per project)."""
from __future__ import annotations

import sqlite3
import time
from typing import Any, Literal, TypedDict, cast

from storage_connection import MarkerExists, Reads, StorageError, Writes, _rowid

# The purposes that count as an unreleased owner-bearing marker (the wrapper's pending execution). A 'release-decision'
# row is an evidence record and is never a pending marker. Every marker read and the legacy retirement use this set.
MARKER_PURPOSES = ('task', 'release', 'legacy')
ExecutionStatus = Literal["starting", "running", "resuming", "adopted-active", "settled", "stopped", "unstarted"]


# The Marker loader builds a dynamic dict and casts, so mypy does not check its keys and values (docs/DEVELOPMENT.md).
class Marker(TypedDict, total=False):
    """The wrapper's pending marker (the cycle.pending shape). Absent keys are NULL columns.

    Types follow the wrapper's writes (guard_marker.py, which saves the marker). session_id is None on the create path before
    OpenCode allocates a session, and boot_id is None when /proc/sys/kernel/random/boot_id cannot be read. The wrapper
    never writes None to any other key. checkpointed_legacy is the exception to its bool type: the wrapper stores a
    timestamp there, and storage stores it as 1 (MARKER_BOOLEANS).
    """
    title: str
    requested_title: str
    session_id: str | None
    session_allocated: bool
    status: ExecutionStatus
    agent: str
    model: str
    pid: int
    boot_id: str | None
    head_before: str
    resume_attempts: int
    last_resume: float
    adopted_at: float
    checkpointed_at: float
    checkpointed_legacy: bool
    session_checkpointed_at: float
    settled_message: str
    settled_at: float
    started: float
    opencode: str


MARKER_FIELDS = {"title": "title", "requested_title": "requested_title", "session_id": "session_id",
                 "session_allocated": "session_allocated", "status": "status", "agent": "agent", "model": "model",
                 "pid": "pid", "boot_id": "boot_id", "head_before": "head_before",
                 "resume_attempts": "resume_attempts", "last_resume": "last_resume", "adopted_at": "adopted_at",
                 "checkpointed_at": "checkpointed_at", "checkpointed_legacy": "checkpointed_legacy",
                 "session_checkpointed_at": "session_checkpointed_at", "settled_message": "settled_message",
                 "settled_at": "settled_at", "started": "started_at", "opencode": "opencode"}
MARKER_BOOLEANS = ("session_allocated", "checkpointed_legacy")
_MARKER_KEY_OF = {column: key for key, column in MARKER_FIELDS.items()}


def _marker_columns(marker: Marker) -> dict[str, object]:
    """Marker dict (the wrapper's old cycle.pending shape) -> every execution column; absent keys become None."""
    unknown = set(marker) - set(MARKER_FIELDS)
    if unknown:
        raise ValueError(f"unknown marker keys: {sorted(unknown)}")
    columns: dict[str, object] = {column: None for column in MARKER_FIELDS.values()}
    for key, value in marker.items():
        if value is None:
            continue
        columns[MARKER_FIELDS[key]] = (1 if value else 0) if key in MARKER_BOOLEANS else value
    return columns


def _marker_view(row: dict[str, Any]) -> Marker:
    """An unreleased execution row (NULLs already omitted) -> the marker dict the wrapper and controller read."""
    marker: dict[str, Any] = {}
    for column, value in row.items():
        key = _MARKER_KEY_OF.get(column)
        if key is not None and not (key == "started" and value == 0.0):  # 0.0 = absent (see create_marker)
            marker[key] = bool(value) if key in MARKER_BOOLEANS else value
    return cast(Marker, marker)  # sqlite columns are dynamic; keys come from MARKER_FIELDS


class ExecutionReads(Reads):
    """Read operations of ``storage.Store`` on executions."""

    def load_execution(self, project: str) -> dict | None:
        """The current unreleased execution of ``project`` (at most one by schema), or None."""
        cursor = self._conn().execute(
            "SELECT e.* FROM executions e JOIN projects p ON p.id = e.project_id "
            "WHERE p.name = ? AND p.removed_at IS NULL AND e.released_at IS NULL "
            f"AND e.purpose IN {MARKER_PURPOSES}", (project,))
        row = cursor.fetchone()
        if row is None:
            return None
        names = [d[0] for d in cursor.description]
        return {k: v for k, v in zip(names, row, strict=True) if k != "project_id" and v is not None}

    def unreleased_executions(self) -> list[tuple[str | None, str | None]]:
        """(session_id, stored model) of every unreleased execution of every project not removed (disabled included).

        The availability retirement (issue #306) needs every outstanding execution, not only the enabled projects'.
        """
        return [(row[0], row[1]) for row in self._conn().execute(
            "SELECT e.session_id, e.model FROM executions e JOIN projects p ON p.id = e.project_id "
            "WHERE p.removed_at IS NULL AND e.released_at IS NULL")]

    def load_marker(self, project: str) -> Marker | None:
        """The wrapper's pending marker as the dict the wrapper and controller read (None when absent)."""
        row = self.load_execution(project)
        return None if row is None else _marker_view(row)


class ExecutionWrites(Writes):
    """Write operations of ``storage.Tx`` on executions."""

    def insert_execution(self, project: str, row: dict) -> int:
        """Insert an execution row. ``row`` uses column names (purpose, task_id|release_id, title, status, ...)."""
        pid = self._project_id(project)
        allowed = {"purpose", "task_id", "release_id", "title", "requested_title", "session_id",
                   "session_allocated", "status", "agent", "model", "opencode", "pid", "boot_id", "head_before",
                   "resume_attempts", "last_resume", "adopted_at", "checkpointed_at", "checkpointed_legacy",
                   "session_checkpointed_at", "settled_message", "settled_at", "started_at"}
        unknown = set(row) - allowed
        if unknown:
            raise ValueError(f"unknown execution fields: {sorted(unknown)}")
        data = {"project_id": pid, "started_at": time.time(), **row}
        cols = list(data)
        cur = self.conn.execute(f"INSERT INTO executions ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                                [data[c] for c in cols])
        return _rowid(cur)

    def create_marker(self, project: str, marker: Marker) -> int:
        """O_EXCL create: insert ``marker`` as the project's unreleased task execution.

        The owner is the project's owned unfinished task, read in this same transaction; without one nothing is
        inserted. A concurrent unreleased execution violates ``executions_one_unreleased`` and raises MarkerExists.
        """
        pid = self._project_id(project)
        owner = self.conn.execute("SELECT id FROM tasks WHERE project_id = ? AND owned = 1 AND finished_at IS NULL",
                                  (pid,)).fetchone()
        if owner is None:
            raise StorageError(f"no owned unfinished task for {project!r}; refusing a pending marker")
        columns = _marker_columns(marker)
        # NOT NULL column: an absent ``started`` is stored as the 0.0 sentinel and read back as absent (see _marker_view).
        columns["started_at"] = columns["started_at"] if columns["started_at"] is not None else 0.0
        row = {**columns, "project_id": pid, "purpose": "task", "task_id": int(owner[0])}
        cols = list(row)
        try:
            cur = self.conn.execute(f"INSERT INTO executions ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                                    [row[c] for c in cols])
        except sqlite3.IntegrityError as exc:
            if self._unreleased_exists(pid):
                raise MarkerExists(f"pending marker already exists for {project!r}") from exc
            raise StorageError(f"pending marker refused: {exc}") from exc
        return _rowid(cur)

    def marker_title(self, project: str) -> tuple[bool, str | None]:
        """(exists, title) of the project's unreleased execution, read inside this transaction."""
        pid = self._project_id(project)
        row = self.conn.execute("SELECT title FROM executions WHERE project_id = ? AND released_at IS NULL "
                                "AND purpose IN ('task', 'release', 'legacy')", (pid,)).fetchone()
        return (row is not None, None if row is None else row[0])

    def replace_marker(self, project: str, marker: Marker, *, expected_title: str | None = None) -> None:
        """Atomic replace: write every marker column of the project's unreleased execution (absent keys -> NULL).

        ``expected_title`` is the title of the marker the caller loaded (None = the legacy title-less marker). The
        write matches that row only, so a writer holding a stale view of a replaced marker raises instead of
        overwriting the newer one.
        """
        pid = self._project_id(project)
        columns = _marker_columns(marker)
        if columns["started_at"] is None:
            del columns["started_at"]  # NOT NULL: a marker without ``started`` keeps its stored start time
        assignments = ", ".join(f"{c} = ?" for c in columns)
        try:
            cur = self.conn.execute(
                f"UPDATE executions SET {assignments} WHERE project_id = ? AND released_at IS NULL "
                "AND purpose IN ('task', 'release', 'legacy') AND title IS ?",
                [*columns.values(), pid, expected_title])
        except sqlite3.IntegrityError as exc:
            raise StorageError(f"pending marker update refused: {exc}") from exc
        if cur.rowcount != 1:
            raise StorageError(f"no pending marker for {project!r}")

    def release_marker(self, project: str, *, now: float | None = None) -> None:
        """Unlink: release the project's unreleased execution (it stays as history)."""
        pid = self._project_id(project)
        cur = self.conn.execute("UPDATE executions SET released_at = ? WHERE project_id = ? AND released_at IS NULL "
                                "AND purpose IN ('task', 'release', 'legacy')",
                                (time.time() if now is None else float(now), pid))
        if cur.rowcount != 1:
            raise StorageError(f"no pending marker for {project!r}")

    def release_execution_matching(self, execution_id: int, session_id: str | None, started_at: float | None) -> str | None:
        """Release one unreleased execution by row id, only when its session id and start also match.

        Identity is the row id (unique for the life of the database), never a project name, so a project renamed
        after the identity was recorded still matches. Returns the owning project's name, or None when nothing matched.
        """
        row = self.conn.execute(
            "SELECT e.project_id, p.name, e.session_id, e.started_at FROM executions e "
            "JOIN projects p ON p.id = e.project_id WHERE e.id = ? AND e.released_at IS NULL "
            f"AND e.purpose IN {MARKER_PURPOSES}", (int(execution_id),)).fetchone()
        if row is None or row[2] != session_id or row[3] != started_at:
            return None
        self.conn.execute("UPDATE executions SET released_at = ? WHERE id = ?", (time.time(), int(execution_id)))
        return str(row[1])

    def _unreleased_exists(self, pid: int) -> bool:
        return self.conn.execute("SELECT 1 FROM executions WHERE project_id = ? AND released_at IS NULL",
                                 (pid,)).fetchone() is not None
