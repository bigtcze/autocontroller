"""Task persistence: the owned task's checkpoint and review evidence, parked tasks, retries, Issue blockers and recovery."""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Literal, Required, TypedDict, cast

from storage_connection import Reads, StaleState, StorageError, Writes, _rowid

# mypy checks the RetryEntry and Recovery loaders. The Checkpoint loader builds a dynamic dict and casts, so its keys and
# values are not checked (docs/DEVELOPMENT.md, "Type checking").
TaskPhase = Literal["selection", "code", "repair", "ci", "merge", "postmerge"]
TaskKind = Literal["selection", "issue", "renovate", "maintenance"]


class ReviewEvidence(TypedDict):
    sha: str | None
    tree: str | None
    session: str | None
    root: str | None
    outcome: str | None


class Checkpoint(TypedDict, total=False):
    """The owned task's checkpoint. Keys are optional: an absent key is a cleared column (save_checkpoint).

    The identity keys kind, number, url and phase are required by the write path at runtime, not by this type,
    because an empty checkpoint (no owned task) is a valid read result.
    """
    kind: TaskKind
    number: int
    url: str
    phase: TaskPhase
    pr_number: int
    repairing: bool
    retry_same_task: bool
    review_feedback: str
    agent_completed_phase: str
    ready_sha: str
    merge_commit: str
    decision: Literal["issue", "none"]
    chosen_issue: int
    selection_head: str
    selection_snapshot: str
    diverged_head: str
    review_missing_head: str
    bootstrap_ci_sha: str
    bootstrap_ci_since: float
    bootstrap_main_sha: str
    bootstrap_main_since: float
    ci_wait_sha: str
    ci_wait_since: float
    ci_assess_after: float
    ci_assessing: bool
    ci_wait_findings: str
    legacy_restored: bool
    legacy_review_resume: bool
    started: float
    outcome: str
    legacy_hold_reason: str
    review_evidence: ReviewEvidence
    review_negative_tree: str
    review_negative_session: str
    review_negative_body: str
    review_negative_seen_body: str
    revision: int


class RetryEntry(TypedDict):
    failures: int
    until: float
    reason: str
    hold_settled: bool
    deferred: bool


class RecoveryEvidence(TypedDict):
    head: str | None
    status: str | None


class Recovery(TypedDict, total=False):
    """controller.recovery. The import writer omits ``task``; set_recovery ignores it, so it is optional here."""
    task: str
    phase: Required[TaskPhase]
    evidence: RecoveryEvidence | None
    count: Required[int]
    fresh_root_due: Literal["timeout", "budget"] | None


CHECKPOINT_COLUMNS = {
    "kind": "kind", "number": "number", "url": "url", "phase": "phase",
    "pr_number": "pr_number", "repairing": "repairing", "retry_same_task": "retry_same_task",
    "review_feedback": "review_feedback", "agent_completed_phase": "agent_completed_phase",
    "ready_sha": "ready_sha", "merge_commit": "merge_commit", "decision": "decision",
    "chosen_issue": "chosen_issue", "selection_head": "selection_head",
    "selection_snapshot": "selection_snapshot", "diverged_head": "diverged_head",
    "review_missing_head": "review_missing_head", "bootstrap_ci_sha": "bootstrap_ci_sha",
    "bootstrap_ci_since": "bootstrap_ci_since", "bootstrap_main_sha": "bootstrap_main_sha",
    "bootstrap_main_since": "bootstrap_main_since", "ci_wait_sha": "ci_wait_sha",
    "ci_wait_since": "ci_wait_since", "ci_assess_after": "ci_assess_after",
    "ci_assessing": "ci_assessing", "ci_wait_findings": "ci_wait_findings", "legacy_restored": "legacy_restored",
    "legacy_review_resume": "legacy_review_resume", "started": "started_at", "outcome": "outcome",
    "legacy_hold_reason": "legacy_hold_reason",
}
# NOT NULL identity columns: a checkpoint replace must keep them (refused, never written as NULL).
REQUIRED_CHECKPOINT_COLUMNS = ("kind", "number", "url", "phase")
# Keys the controller reads or drops but never writes; accepted by clear, rejected on save, never stored.
CHECKPOINT_READ_ONLY = frozenset({"reviewed_sha", "reviewed_at", "settled_blocker", "agent_blocked_reason"})
# Review evidence lives in task_evidence: ``review_evidence`` -> type 'review'; ``review_negative_*`` -> 'review_negative'.
REVIEW_EVIDENCE_KEY = "review_evidence"
REVIEW_NEGATIVE_KEYS = {"review_negative_tree": "tree", "review_negative_session": "session",
                        "review_negative_body": "body_hash", "review_negative_seen_body": "seen_body_hash"}
BOOL_COLUMNS = frozenset({"repairing", "retry_same_task", "legacy_restored", "legacy_review_resume", "ci_assessing"})


def _task_checkpoint(conn: sqlite3.Connection, task_id: int) -> Checkpoint:
    """The checkpoint dict of one task row (owned or parked), read on ``conn`` so a transaction sees its own writes."""
    cursor = conn.execute("SELECT t.* FROM tasks t WHERE t.id = ?", (task_id,))
    names = [d[0] for d in cursor.description]
    data = dict(zip(names, cursor.fetchone(), strict=True))
    out: dict[str, Any] = {}  # sqlite row values are dynamic; cast to Checkpoint once, below
    for key, column in CHECKPOINT_COLUMNS.items():
        value = data.get(column)
        if value is None:
            continue
        out[key] = bool(value) if column in ("repairing", "retry_same_task", "legacy_restored",
                                             "legacy_review_resume", "ci_assessing") else value
    for kind, sha, tree, session, root, outcome, body_hash, seen_body in conn.execute(
            "SELECT type, sha, tree, session, root, outcome, body_hash, seen_body_hash FROM task_evidence "
            "WHERE task_id = ?", (data["id"],)):
        if kind == "review":
            out[REVIEW_EVIDENCE_KEY] = {"sha": sha, "tree": tree, "session": session, "root": root,
                                        "outcome": outcome}
        else:
            for key, value in (("review_negative_tree", tree), ("review_negative_session", session),
                               ("review_negative_body", body_hash),
                               ("review_negative_seen_body", seen_body)):
                if value is not None:
                    out[key] = value
    out["revision"] = data["revision"]
    return cast(Checkpoint, out)


class TaskReads(Reads):
    """Read operations of ``storage.Store`` on tasks, retries, blockers and recovery."""

    def load_latest_finished_checkpoint(self, project: str, kind: str, number: int) -> Checkpoint:
        """The newest finished task of this subject, whatever its outcome, as a checkpoint dict (empty when none)."""
        conn = self._conn()
        row = conn.execute("SELECT t.id, t.outcome FROM tasks t JOIN projects p ON p.id = t.project_id "
                           "WHERE p.name = ? AND p.removed_at IS NULL AND t.kind = ? AND t.number = ? "
                           "AND t.finished_at IS NOT NULL ORDER BY t.finished_at DESC, t.id DESC LIMIT 1",
                           (project, kind, number)).fetchone()
        if row is None:
            return {}
        out = _task_checkpoint(conn, int(row[0]))
        out["outcome"] = row[1]
        return out

    def load_checkpoint(self, project: str) -> Checkpoint:
        """The owned unfinished task as a controller checkpoint dict (empty when none)."""
        conn = self._conn()
        row = conn.execute("SELECT t.* FROM tasks t JOIN projects p ON p.id = t.project_id "
                           "WHERE p.name = ? AND p.removed_at IS NULL AND t.owned = 1 AND t.finished_at IS NULL", (project,)).fetchone()
        if row is None:
            return {}
        return _task_checkpoint(conn, int(row[0]))

    def load_progress(self, project: str) -> tuple[float | None, str | None, int | None]:
        """The owned task's progress columns (since, history JSON, stalled-window count); all None when none."""
        row = self._conn().execute(
            "SELECT t.progress_since, t.progress_history, t.progress_stalls FROM tasks t "
            "JOIN projects p ON p.id = t.project_id WHERE p.name = ? AND p.removed_at IS NULL AND t.owned = 1 "
            "AND t.finished_at IS NULL", (project,)).fetchone()
        return (None, None, None) if row is None else (row[0], row[1], row[2])

    def parked_head(self, project: str) -> tuple[str, int, str | None] | None:
        """(kind, number, progress_history) of the parked task restore takes next; None when none.

        Imported parked rows come first, oldest first, as before. A stall hand-off (issue #349, ``progress_history``
        set) is taken only when its retry is due, and then the one with the earliest retry deadline, so a task that
        stalls again cannot starve the others. A stall row that is not yet due is never taken.
        """
        rows = self._conn().execute(
            "SELECT t.id, t.kind, t.number, t.progress_history, r.until FROM tasks t JOIN projects p ON p.id = t.project_id "
            "LEFT JOIN retries r ON r.project_id = t.project_id AND r.kind = t.kind AND r.number = t.number "
            "WHERE p.name = ? AND p.removed_at IS NULL AND t.owned = 0 AND t.finished_at IS NULL ORDER BY t.id",
            (project,)).fetchall()
        legacy = [row for row in rows if row[3] is None]
        if legacy:
            row = legacy[0]
            return (row[1], int(row[2]), None)
        now = time.time()
        due = [row for row in rows if row[4] is None or float(row[4]) <= now]
        if not due:
            return None
        row = min(due, key=lambda r: (0.0 if r[4] is None else float(r[4]), r[0]))
        return (row[1], int(row[2]), row[3])

    def parked_subjects(self, project: str) -> set[tuple[str, int]]:
        """(kind, number) of the unfinished parked tasks (owned=0, imported or stall-parked) of ``project``."""
        rows = self._conn().execute(
            "SELECT t.kind, t.number FROM tasks t JOIN projects p ON p.id = t.project_id "
            "WHERE p.name = ? AND p.removed_at IS NULL AND t.owned = 0 AND t.finished_at IS NULL", (project,)).fetchall()
        return {(kind, int(number)) for kind, number in rows}

    def load_retries(self, project: str) -> dict[str, RetryEntry]:
        """Retry entries keyed the way the controller keys them: ``kind:number``."""
        rows = self._conn().execute("SELECT r.kind, r.number, r.failures, r.until, r.reason, r.hold_settled, r.deferred "
                                    "FROM retries r JOIN projects p ON p.id = r.project_id WHERE p.name = ? AND p.removed_at IS NULL",
                                    (project,)).fetchall()
        return {f"{kind}:{number}": {"failures": failures, "until": until, "reason": reason,
                                     "hold_settled": bool(hold), "deferred": bool(deferred)}
                for kind, number, failures, until, reason, hold, deferred in rows}

    def load_blockers(self, project: str) -> dict:
        """Human-input blocker rows keyed by Issue number (issue #150); ``comment_ids`` is a list of ints."""
        rows = self._conn().execute(
            "SELECT b.number, b.awaiting, b.blocker, b.needed, b.nonce, b.published, b.facts, b.comment_ids, b.cursor "
            "FROM issue_blockers b JOIN projects p ON p.id = b.project_id WHERE p.name = ? AND p.removed_at IS NULL",
            (project,)).fetchall()
        return {number: {"awaiting": bool(awaiting), "blocker": blocker, "needed": needed, "nonce": nonce,
                         "published": published, "facts": facts, "comment_ids": json.loads(comment_ids), "cursor": cursor}
                for number, awaiting, blocker, needed, nonce, published, facts, comment_ids, cursor in rows}

    def load_recovery(self, project: str) -> Recovery | None:
        """The recovery record of the owned unfinished task in ``controller.recovery`` shape, or None."""
        row = self._conn().execute(
            "SELECT t.kind, t.number, r.phase, r.evidence_head, r.evidence_status, r.count, r.fresh_root_due "
            "FROM task_recovery r JOIN tasks t ON t.id = r.task_id JOIN projects p ON p.id = t.project_id "
            "WHERE p.name = ? AND p.removed_at IS NULL AND t.owned = 1 AND t.finished_at IS NULL", (project,)).fetchone()
        if row is None:
            return None
        kind, number, phase, head, status, count, due = row
        record: Recovery = {"task": f"{kind}:{number}", "phase": phase,
                            "evidence": {"head": head, "status": status}, "count": count}
        if due is not None:
            record["fresh_root_due"] = due
        return record


class TaskWrites(Writes):
    """Write operations of ``storage.Tx`` on tasks, retries, blockers and recovery."""

    def save_checkpoint(self, project: str, checkpoint: Checkpoint, *, expected_revision: int | None = None,
                        owned: bool = True) -> int:
        """Replace the owned task's checkpoint, like the controller's whole-dict ``save_checkpoint``.

        Every checkpoint column not present in ``checkpoint`` is cleared. Unknown keys raise ValueError.
        Creates the owned task when none exists (``expected_revision`` None or 0); otherwise the stored revision
        must equal ``expected_revision`` or StaleState is raised. Returns the new revision.
        """
        known = set(CHECKPOINT_COLUMNS) | {REVIEW_EVIDENCE_KEY} | set(REVIEW_NEGATIVE_KEYS)
        unknown = set(checkpoint) - known
        if unknown:
            raise ValueError(f"unknown checkpoint keys: {sorted(unknown)}")
        pid = self._project_id(project)
        now = time.time()
        # owned=False inserts an imported parked task (never the owned slot); it is never matched as the owned row.
        row = None if not owned else self.conn.execute(
            "SELECT id, revision FROM tasks WHERE project_id = ? AND owned = 1 AND finished_at IS NULL",
            (pid,)).fetchone()
        values: dict[str, object] = {}
        for key, column in CHECKPOINT_COLUMNS.items():
            value = checkpoint.get(key)
            if key in BOOL_COLUMNS and value is not None:
                value = 1 if value else 0
            values[column] = value
        if row is None:
            if expected_revision not in (None, 0):
                raise StaleState("no owned task to update")
            if "kind" not in values or "number" not in values or "url" not in values or "phase" not in values:
                raise ValueError("a new checkpoint needs kind, number, url and phase")
            if values.get("started_at") is None:
                values["started_at"] = now
            cols = ["project_id", "owned", "updated_at", "revision"] + list(values)
            args = [pid, 1 if owned else 0, now, 0] + list(values.values())
            task_id = _rowid(self.conn.execute(
                f"INSERT INTO tasks ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", args))
            self._write_task_evidence(task_id, checkpoint)
            return 0
        task_id, revision = int(row[0]), int(row[1])
        if expected_revision is not None and expected_revision != revision:
            raise StaleState(f"checkpoint revision {revision} != expected {expected_revision}")
        for required in REQUIRED_CHECKPOINT_COLUMNS:
            if values.get(required) is None:
                raise ValueError(f"checkpoint must keep {required!r}")
        values.pop("started_at", None)  # the task's start time is fixed once recorded
        assignments = ", ".join(f"{column} = ?" for column in values)
        self.conn.execute(f"UPDATE tasks SET {assignments}, updated_at = ?, revision = revision + 1 "
                          f"WHERE id = ?", [*values.values(), now, task_id])
        self._write_task_evidence(task_id, checkpoint)
        return revision + 1

    def _write_task_evidence(self, task_id: int, checkpoint: Checkpoint) -> None:
        """Replace the task's review evidence rows from the checkpoint (absent keys clear their row)."""
        self.conn.execute("DELETE FROM task_evidence WHERE task_id = ?", (task_id,))
        evidence = checkpoint.get(REVIEW_EVIDENCE_KEY)
        if evidence is not None and not isinstance(evidence, dict):
            raise ValueError("review_evidence must be an object")
        if isinstance(evidence, dict):
            self.conn.execute("INSERT INTO task_evidence (task_id, type, sha, tree, session, root, outcome) "
                              "VALUES (?, 'review', ?, ?, ?, ?, ?)",
                              (task_id, evidence.get("sha"), evidence.get("tree"), evidence.get("session"),
                               evidence.get("root"), evidence.get("outcome")))
        if any(key in checkpoint for key in REVIEW_NEGATIVE_KEYS):
            cols = {column: checkpoint.get(key) for key, column in REVIEW_NEGATIVE_KEYS.items()}
            self.conn.execute("INSERT INTO task_evidence (task_id, type, tree, session, body_hash, seen_body_hash) "
                              "VALUES (?, 'review_negative', ?, ?, ?, ?)",
                              (task_id, cols["tree"], cols["session"], cols["body_hash"], cols["seen_body_hash"]))

    def clear_checkpoint_keys(self, project: str, keys: list[str]) -> None:
        """Drop keys from the owned task, matching ``checkpoint.pop(key)``: stored values become NULL."""
        unknown = set(keys) - set(CHECKPOINT_COLUMNS) - CHECKPOINT_READ_ONLY
        if unknown:
            raise ValueError(f"unknown checkpoint keys: {sorted(unknown)}")
        columns = [CHECKPOINT_COLUMNS[k] for k in keys if k in CHECKPOINT_COLUMNS]
        if not columns:
            return
        pid = self._project_id(project)
        assignments = ", ".join(f"{c} = NULL" for c in columns)
        self.conn.execute(f"UPDATE tasks SET {assignments}, updated_at = ?, revision = revision + 1 "
                          f"WHERE project_id = ? AND owned = 1 AND finished_at IS NULL", (time.time(), pid))

    def park_task(self, project: str) -> None:
        """Hand the owned task off to the parked slot (owned=0). Its checkpoint and progress columns stay as they are."""
        pid = self._project_id(project)
        cur = self.conn.execute("UPDATE tasks SET owned = 0, updated_at = ?, revision = revision + 1 "
                                "WHERE project_id = ? AND owned = 1 AND finished_at IS NULL", (time.time(), pid))
        if cur.rowcount != 1:
            raise StorageError(f"no owned unfinished task to park for {project!r}")

    def save_progress(self, project: str, since: float | None, history: str | None, stalls: int | None) -> None:
        """Write the owned task's progress columns only (never a whole-dict checkpoint, which would clear them)."""
        pid = self._project_id(project)
        self.conn.execute("UPDATE tasks SET progress_since = ?, progress_history = ?, progress_stalls = ? "
                          "WHERE project_id = ? AND owned = 1 AND finished_at IS NULL", (since, history, stalls, pid))

    def set_legacy_hold(self, project: str, reason: str | None) -> None:
        """Set or clear ``legacy_hold_reason`` on the owned unfinished task (worker refuses it while set)."""
        pid = self._project_id(project)
        self.conn.execute("UPDATE tasks SET legacy_hold_reason = ?, updated_at = ?, revision = revision + 1 "
                          "WHERE project_id = ? AND owned = 1 AND finished_at IS NULL",
                          (reason, time.time(), pid))

    def promote_parked(self, project: str, kind: str, number: int) -> Checkpoint | None:
        """Promote the parked task ``kind``/``number`` (owned=0) to the owned slot; None when it cannot be promoted.

        Refuses (returns None) while the project already has an owned unfinished task. The parked row was stored as a
        restorable checkpoint at import or hand-off, so promotion only changes ownership.
        """
        pid = self._project_id(project)
        if self.conn.execute("SELECT 1 FROM tasks WHERE project_id = ? AND owned = 1 AND finished_at IS NULL",
                             (pid,)).fetchone() is not None:
            return None
        row = self.conn.execute("SELECT id FROM tasks WHERE project_id = ? AND owned = 0 AND finished_at IS NULL "
                                "AND kind = ? AND number = ?", (pid, kind, number)).fetchone()
        if row is None:
            return None
        self.conn.execute("UPDATE tasks SET owned = 1, updated_at = ?, revision = revision + 1 WHERE id = ?",
                          (time.time(), int(row[0])))
        return _task_checkpoint(self.conn, int(row[0]))

    def finish_task(self, project: str, outcome: str) -> None:
        """Mark the owned task finished and release its one-owned slot."""
        pid = self._project_id(project)
        now = time.time()
        cur = self.conn.execute("UPDATE tasks SET finished_at = ?, outcome = ?, updated_at = ?, "
                                "revision = revision + 1 WHERE project_id = ? AND owned = 1 "
                                "AND finished_at IS NULL", (now, outcome, now, pid))
        if cur.rowcount != 1:
            raise StorageError(f"no owned unfinished task for {project!r}")

    def set_retry(self, project: str, kind: str, number: int, *, failures: int, until: float,
                  reason: str = "", hold_settled: bool = False, deferred: bool = False) -> None:
        pid = self._project_id(project)
        self.conn.execute(
            "INSERT INTO retries (project_id, kind, number, failures, until, reason, hold_settled, deferred) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(project_id, kind, number) DO UPDATE SET "
            "failures = excluded.failures, until = excluded.until, reason = excluded.reason, "
            "hold_settled = excluded.hold_settled, deferred = excluded.deferred",
            (pid, kind, number, failures, until, reason[:500], 1 if hold_settled else 0, 1 if deferred else 0))

    def clear_retry(self, project: str, kind: str, number: int) -> None:
        pid = self._project_id(project)
        self.conn.execute("DELETE FROM retries WHERE project_id = ? AND kind = ? AND number = ?",
                          (pid, kind, number))

    def save_blocker(self, project: str, number: int, fields: dict) -> None:
        """Write only the given columns of one blocker row (issue #150), creating the row when absent (as set_runtime)."""
        allowed = {"awaiting", "blocker", "needed", "nonce", "published", "facts", "comment_ids", "cursor"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown blocker fields: {sorted(unknown)}")
        values = {}
        for key, value in fields.items():
            if key == "comment_ids":
                value = json.dumps([int(c) for c in value])
            elif key == "awaiting":
                value = 1 if value else 0
            elif key in ("blocker", "needed"):
                value = str(value)[:600]
            values[key] = value
        pid = self._project_id(project)
        self.conn.execute("INSERT OR IGNORE INTO issue_blockers (project_id, number) VALUES (?, ?)", (pid, number))
        if values:
            assignments = ", ".join(f"{c} = ?" for c in values)
            self.conn.execute(f"UPDATE issue_blockers SET {assignments} WHERE project_id = ? AND number = ?",
                              [*values.values(), pid, number])

    def clear_blocker(self, project: str, number: int) -> None:
        pid = self._project_id(project)
        self.conn.execute("DELETE FROM issue_blockers WHERE project_id = ? AND number = ?", (pid, number))

    def prune_blockers(self, project: str, keep: list[int]) -> None:
        """Drop blocker rows for Issues outside ``keep`` (no longer on the active board)."""
        pid = self._project_id(project)
        self.conn.execute(f"DELETE FROM issue_blockers WHERE project_id = ? AND number NOT IN "
                          f"({','.join('?' * len(keep))})", [pid, *keep])

    def set_recovery(self, project: str, record: Recovery | None) -> None:
        """Store the recovery record ``{task, phase, evidence:{head,status}, count}``; None clears it."""
        if record is None:
            self.clear_recovery(project)
            return
        pid = self._project_id(project)
        row = self.conn.execute("SELECT id FROM tasks WHERE project_id = ? AND owned = 1 AND finished_at IS NULL",
                                (pid,)).fetchone()
        if row is None:
            raise StorageError("recovery record without an owned task")
        evidence: RecoveryEvidence = record.get("evidence") or {"head": None, "status": None}
        self.conn.execute(
            "INSERT INTO task_recovery (task_id, phase, evidence_head, evidence_status, count, fresh_root_due) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(task_id) DO UPDATE SET phase = excluded.phase, "
            "evidence_head = excluded.evidence_head, evidence_status = excluded.evidence_status, "
            "count = excluded.count, fresh_root_due = excluded.fresh_root_due",
            (int(row[0]), record["phase"], evidence.get("head"), evidence.get("status"), int(record.get("count", 0)),
             record.get("fresh_root_due")))

    def clear_recovery(self, project: str) -> None:
        pid = self._project_id(project)
        self.conn.execute("DELETE FROM task_recovery WHERE task_id IN (SELECT id FROM tasks "
                          "WHERE project_id = ? AND owned = 1 AND finished_at IS NULL)", (pid,))
