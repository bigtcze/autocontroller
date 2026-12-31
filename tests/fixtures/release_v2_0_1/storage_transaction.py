"""``Tx``: every domain's write operations in one unit of work, plus the pruning that crosses domains."""
from __future__ import annotations

from storage_executions import ExecutionWrites
from storage_models import ModelWrites
from storage_projects import ProjectWrites
from storage_quota import QuotaWrites
from storage_releases import ReleaseWrites
from storage_tasks import TaskWrites


class Tx(ProjectWrites, TaskWrites, ExecutionWrites, ReleaseWrites, QuotaWrites, ModelWrites):
    """Typed operations inside one BEGIN IMMEDIATE transaction. Each op is a dict adapter over typed columns.

    All domains share the one connection and transaction ``storage.Store.write`` opened, so a caller can combine
    operations of several domains atomically. No operation commits or rolls back.
    """

    def prune_finished(self, *, older_than: float) -> dict:
        """Delete finished tasks/releases (and their child rows) finished before ``older_than``.

        Never touches unfinished work, owned tasks, unreleased executions, or release/quota gate evidence that
        belongs to an unfinished release. Returns the number of deleted rows per table.
        """
        counts = {}
        old_tasks = "SELECT id FROM tasks WHERE finished_at IS NOT NULL AND finished_at < ?"
        old_releases = "SELECT id FROM releases WHERE finished_at IS NOT NULL AND finished_at < ?"
        steps = [
            ("executions", "DELETE FROM executions WHERE released_at IS NOT NULL AND released_at < ? AND ("
                           "task_id IN (" + old_tasks + ") OR release_id IN (" + old_releases + "))",
             (older_than, older_than, older_than)),
            ("task_evidence", "DELETE FROM task_evidence WHERE task_id IN (" + old_tasks + ")", (older_than,)),
            ("task_recovery", "DELETE FROM task_recovery WHERE task_id IN (" + old_tasks + ")", (older_than,)),
            ("release_scope", "DELETE FROM release_scope WHERE release_id IN (" + old_releases + ")", (older_than,)),
            ("release_evidence", "DELETE FROM release_evidence WHERE release_id IN (" + old_releases + ")", (older_than,)),
            ("releases", "DELETE FROM releases WHERE finished_at IS NOT NULL AND finished_at < ?", (older_than,)),
            ("tasks", "DELETE FROM tasks WHERE finished_at IS NOT NULL AND finished_at < ? AND id NOT IN "
                      "(SELECT task_id FROM executions WHERE task_id IS NOT NULL AND released_at IS NULL)",
             (older_than,)),
        ]
        for table, sql, args in steps:
            counts[table] = self.conn.execute(sql, args).rowcount
        return counts
