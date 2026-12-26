"""Project registry and per-project runtime state: projects, notices, worker backoff, runtime flags and memory grants.

The global memory counters are here too: they belong to the same memory feature as the grants.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Required, TypedDict

from storage_connection import Reads, StorageError, Writes, _rowid


class ProjectEntry(TypedDict, total=False):
    """A project row as upsert_project writes it. name, repo and checkout are required by the writer."""
    name: Required[str]
    repo: Required[str]
    checkout: Required[str]
    board_owner: str | None
    board_number: int | None


class Backoff(TypedDict):
    failures: int
    until: float
    reason: str


class ProjectReads(Reads):
    """Read operations of ``storage.Store`` on projects and their runtime state."""

    def load_projects(self) -> list[dict]:
        return [{"name": n, "repo": r, "checkout": c, "removed_at": rm}
                for n, r, c, rm in self._conn().execute(
                    "SELECT name, repo, checkout, removed_at FROM projects ORDER BY name")]

    def load_notices(self, project: str) -> dict:
        """Notices keyed as the controller keys them: ``{key: {message, at}}``."""
        return {key: {"message": message, "at": at} for key, message, at in self._conn().execute(
            "SELECT n.key, n.message, n.at FROM notices n JOIN projects p ON p.id = n.project_id "
            "WHERE p.name = ? AND p.removed_at IS NULL", (project,))}

    def load_backoff(self, project: str) -> Backoff:
        """Worker backoff in the controller's ``{failures, until, reason}`` shape (zeros when none)."""
        row = self._conn().execute(
            "SELECT r.backoff_failures, r.backoff_until, r.backoff_reason FROM project_runtime r "
            "JOIN projects p ON p.id = r.project_id WHERE p.name = ? AND p.removed_at IS NULL", (project,)).fetchone()
        if row is None:
            return {"failures": 0, "until": 0.0, "reason": ""}
        return {"failures": row[0], "until": row[1], "reason": row[2]}

    def load_runtime(self, project: str) -> dict:
        """Remaining project_runtime columns (unsafe group, bootstrap, selector idle, legacy flag, memory)."""
        cursor = self._conn().execute(
            "SELECT r.* FROM project_runtime r JOIN projects p ON p.id = r.project_id WHERE p.name = ? AND p.removed_at IS NULL", (project,))
        row = cursor.fetchone()
        if row is None:
            return {}
        names = [d[0] for d in cursor.description]
        skip = {"project_id", "backoff_failures", "backoff_until", "backoff_reason"}
        return {k: v for k, v in zip(names, row, strict=True) if k not in skip and v is not None}

    def load_memory_grant(self, project: str) -> dict | None:
        """The memory grant ``{token, repo, kind, number, used, queries, returned, records, feedback}``, or None."""
        row = self._conn().execute(
            "SELECT g.kind, g.number, g.repo, g.token, g.used, g.queries, g.returned, g.records, g.feedback "
            "FROM memory_grants g JOIN projects p ON p.id = g.project_id WHERE p.name = ? AND p.removed_at IS NULL", (project,)).fetchone()
        if row is None:
            return None
        kind, number, repo, token, used, queries, returned, records, feedback = row
        return {"token": token, "repo": repo, "kind": kind, "number": number, "used": used,
                "queries": json.loads(queries), "returned": json.loads(returned),
                "records": records, "feedback": feedback}

    def load_memory_counters(self) -> dict:
        return dict(self._conn().execute("SELECT name, value FROM memory_counters").fetchall())


class ProjectWrites(Writes):
    """Write operations of ``storage.Tx`` on projects and their runtime state."""

    def upsert_project(self, entry: ProjectEntry, *, now: float | None = None) -> int:
        """Register or refresh an active project from a config entry (name, repo, checkout, board fields)."""
        name, repo, checkout = str(entry["name"]), str(entry["repo"]), str(entry["checkout"])
        stamp = time.time() if now is None else float(now)
        row = self.conn.execute("SELECT id FROM projects WHERE name = ? AND removed_at IS NULL", (name,)).fetchone()
        if row is None:
            cur = self.conn.execute(
                "INSERT INTO projects (name, repo, checkout, board_owner, board_number, registered_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (name, repo, checkout, entry.get("board_owner"), entry.get("board_number"), stamp))
            return _rowid(cur)
        self.conn.execute("UPDATE projects SET repo = ?, checkout = ?, board_owner = ?, board_number = ? "
                          "WHERE id = ?", (repo, checkout, entry.get("board_owner"), entry.get("board_number"),
                                           int(row[0])))
        return int(row[0])

    def retire_project(self, name: str, *, now: float | None = None) -> None:
        """Mark an active project removed (kept for history; its owned work is not touched here)."""
        self.conn.execute("UPDATE projects SET removed_at = ? WHERE name = ? AND removed_at IS NULL",
                          (time.time() if now is None else float(now), name))

    def set_notice(self, project: str, key: str, message: str, *, at: float) -> None:
        pid = self._project_id(project)
        self.conn.execute("INSERT INTO notices (project_id, key, message, at) VALUES (?, ?, ?, ?) "
                          "ON CONFLICT(project_id, key) DO UPDATE SET message = excluded.message, at = excluded.at",
                          (pid, key, message, float(at)))

    def set_backoff(self, project: str, *, failures: int, until: float, reason: str) -> None:
        pid = self._project_id(project)
        self.conn.execute("INSERT INTO project_runtime (project_id, backoff_failures, backoff_until, backoff_reason) "
                          "VALUES (?, ?, ?, ?) ON CONFLICT(project_id) DO UPDATE SET "
                          "backoff_failures = excluded.backoff_failures, backoff_until = excluded.backoff_until, "
                          "backoff_reason = excluded.backoff_reason", (pid, failures, until, reason[:400]))

    def set_runtime(self, project: str, fields: dict) -> None:
        """Set project_runtime columns (unsafe group, bootstrap, standard upgrade, selector idle, legacy workflow flag, memory)."""
        allowed = {"unsafe_pgid", "unsafe_boot_id", "memory_interrupt_pending", "bootstrap_issue",
                   "bootstrap_version", "bootstrap_commit", "standard_issue", "standard_target",
                   "legacy_workflow_reconciled",
                   "selector_signature", "selector_review_after"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown runtime fields: {sorted(unknown)}")
        pid = self._project_id(project)
        self.conn.execute("INSERT OR IGNORE INTO project_runtime (project_id) VALUES (?)", (pid,))
        if fields:
            assignments = ", ".join(f"{c} = ?" for c in fields)
            self.conn.execute(f"UPDATE project_runtime SET {assignments} WHERE project_id = ?",
                              [*fields.values(), pid])

    def set_memory_grant(self, project: str, grant: dict | None) -> None:
        """Store the grant ``{token, repo, kind, number, used, queries, returned, records, feedback}``; None clears."""
        pid = self._project_id(project)
        if grant is None:
            self.conn.execute("DELETE FROM memory_grants WHERE project_id = ?", (pid,))
            return
        self.conn.execute(
            "INSERT INTO memory_grants (project_id, kind, number, repo, token, used, queries, returned, records, feedback) "
            "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET kind = excluded.kind, "
            "number = excluded.number, repo = excluded.repo, token = excluded.token, used = excluded.used, "
            "queries = excluded.queries, returned = excluded.returned, records = excluded.records, "
            "feedback = excluded.feedback",
            (pid, grant["kind"], int(grant["number"]), grant["repo"], grant["token"], int(grant.get("used", 0)),
             json.dumps(grant.get("queries", [])), json.dumps(grant.get("returned", [])),
             int(grant.get("records", 0)), int(grant.get("feedback", 0))))

    def add_memory_counters(self, increments: dict) -> None:
        """Add to named counters (same semantics as memory.update_metrics: missing counters start at zero)."""
        for name, amount in increments.items():
            self.conn.execute("INSERT INTO memory_counters (name, value) VALUES (?, ?) "
                              "ON CONFLICT(name) DO UPDATE SET value = value + excluded.value",
                              (str(name), max(0, int(amount))))


def sync_projects(tx: ProjectWrites, config: dict) -> int:
    """Register every config project in ``tx`` by name and repo. Returns the number of projects synced.

    Rename-safe: a config project whose repo matches an active row under another name renames that row.
    Never moves a row to another repository: a config name already active for another repo is refused.
    Active rows absent from the config are left alone (they are retired only by import or remove).
    """
    count = 0
    for entry in config.get("projects", []):
        if not entry.get("enabled", True):  # disabled entries (controller rule) are not registered: no directory, no rename
            continue
        name, repo = str(entry["name"]), str(entry["repo"])
        checkout = str(Path(entry["directory"]).expanduser().resolve())
        by_name = tx.conn.execute("SELECT repo FROM projects WHERE name = ? AND removed_at IS NULL", (name,)).fetchone()
        if by_name is not None and by_name[0].lower() != repo.lower():
            raise StorageError(f"project {name!r} is registered for another repository; refusing to move it")
        if by_name is None:
            by_repo = tx.conn.execute("SELECT id FROM projects WHERE lower(repo) = lower(?) AND removed_at IS NULL",
                                      (repo,)).fetchone()
            if by_repo is not None:
                tx.conn.execute("UPDATE projects SET name = ? WHERE id = ?", (name, int(by_repo[0])))
        tx.upsert_project({**entry, "name": name, "repo": repo, "checkout": checkout})
        count += 1
    return count
