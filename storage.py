"""Shared SQLite controller state (issue #95, slice 1). Standard library only.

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

Migrations are ordered ``(version, sql)`` pairs in ``MIGRATIONS``. Each runs in one transaction
together with its ``user_version`` bump. There is no migration framework.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal, Required, TypedDict, cast

LOG = logging.getLogger("autocontroller.storage")

DB_NAME = "controller.db"
# The purposes that count as an unreleased owner-bearing marker (the wrapper's pending execution). A 'release-decision'
# row is an evidence record and is never a pending marker. Every marker read and the legacy retirement use this set.
MARKER_PURPOSES = ('task', 'release', 'legacy')
DB_ENV = "AUTOCONTROLLER_DB"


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
SCHEMA_VERSION = 6
# Read by lifecycle with ``ast`` from a target tree (never imported): keep a plain literal tuple.
SCHEMA_READ_WRITE = (1, 2, 3, 4, 5, 6)
BUSY_TIMEOUT_MS = 5000

PHASES_TASK = ("selection", "code", "repair", "ci", "merge", "postmerge")
PHASES_RELEASE = ("create", "prepare", "qualify", "approval", "publish", "verify")
EXECUTION_STATUS = ("starting", "running", "resuming", "adopted-active", "settled", "stopped", "unstarted")
QUOTA_PROBE_PHASES = ("observe", "pending-submit", "retry-wait", "technical-wait", "idle")
ROLES = ("orchestrator", "fixer", "oracle", "designer", "explorer")
ROLE_MODEL_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.:/-]+")
ROLE_VARIANT_RE = re.compile(r"[A-Za-z0-9_.-]{1,32}")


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


_CHECK_PHASE_TASK = ",".join(repr(p) for p in PHASES_TASK)
_CHECK_PHASE_RELEASE = ",".join(repr(p) for p in PHASES_RELEASE)
_CHECK_EXECUTION_STATUS = ",".join(repr(p) for p in EXECUTION_STATUS)
_CHECK_PROBE_PHASE = ",".join(repr(p) for p in QUOTA_PROBE_PHASES)

_SCHEMA_V1 = f"""
CREATE TABLE meta (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  schema_version INTEGER NOT NULL,
  created_at REAL NOT NULL,
  origin TEXT NOT NULL CHECK (origin IN ('fresh', 'v1-json')),
  import_summary TEXT NOT NULL DEFAULT '{{}}'
);

CREATE TABLE projects (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 64),
  repo TEXT NOT NULL CHECK (repo LIKE '%/%'),
  repo_id INTEGER,
  checkout TEXT NOT NULL,
  board_owner TEXT,
  board_number INTEGER,
  registered_at REAL NOT NULL,
  removed_at REAL
);
CREATE UNIQUE INDEX projects_active_name ON projects(name) WHERE removed_at IS NULL;
CREATE UNIQUE INDEX projects_active_repo ON projects(lower(repo)) WHERE removed_at IS NULL;
CREATE UNIQUE INDEX projects_active_checkout ON projects(checkout) WHERE removed_at IS NULL;

CREATE TABLE tasks (
  id INTEGER PRIMARY KEY,
  project_id INTEGER NOT NULL REFERENCES projects(id),
  kind TEXT NOT NULL CHECK (kind IN ('selection', 'issue', 'renovate', 'maintenance')),
  number INTEGER NOT NULL CHECK (number >= 0),
  url TEXT NOT NULL,
  phase TEXT NOT NULL CHECK (phase IN ({_CHECK_PHASE_TASK})),
  owned INTEGER NOT NULL DEFAULT 1 CHECK (owned IN (0, 1)),
  pr_number INTEGER,
  repairing INTEGER CHECK (repairing IN (0, 1)),
  retry_same_task INTEGER CHECK (retry_same_task IN (0, 1)),
  review_feedback TEXT,
  agent_completed_phase TEXT,
  ready_sha TEXT,
  merge_commit TEXT,
  decision TEXT CHECK (decision IN ('issue', 'none')),
  chosen_issue INTEGER,
  selection_head TEXT,
  diverged_head TEXT,
  review_missing_head TEXT,
  bootstrap_ci_sha TEXT,
  bootstrap_ci_since REAL,
  bootstrap_main_sha TEXT,
  bootstrap_main_since REAL,
  ci_wait_sha TEXT,
  ci_wait_since REAL,
  ci_assess_after REAL,
  ci_assessing INTEGER CHECK (ci_assessing IN (0, 1)),
  ci_wait_findings TEXT,
  legacy_restored INTEGER CHECK (legacy_restored IN (0, 1)),
  legacy_review_resume INTEGER CHECK (legacy_review_resume IN (0, 1)),
  legacy_hold_reason TEXT,
  started_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  finished_at REAL,
  outcome TEXT,
  revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
  CHECK (kind <> 'selection' OR number = 0)
);
-- One currently owned unfinished task per project. Imported parked work (owned=0) is not counted.
CREATE UNIQUE INDEX tasks_one_owned ON tasks(project_id) WHERE owned = 1 AND finished_at IS NULL;
CREATE UNIQUE INDEX tasks_subject ON tasks(project_id, kind, number) WHERE finished_at IS NULL;
-- Composite key used by same-project foreign keys from executions.
CREATE UNIQUE INDEX tasks_project_id_key ON tasks(id, project_id);

CREATE TABLE task_evidence (
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  type TEXT NOT NULL CHECK (type IN ('review', 'review_negative')),
  sha TEXT,
  tree TEXT,
  session TEXT,
  root TEXT,
  outcome TEXT,
  body_hash TEXT,
  seen_body_hash TEXT,
  observed_at REAL,
  PRIMARY KEY (task_id, type)
);

CREATE TABLE retries (
  project_id INTEGER NOT NULL REFERENCES projects(id),
  kind TEXT NOT NULL CHECK (kind IN ('selection', 'issue', 'renovate', 'maintenance', 'release')),
  number INTEGER NOT NULL CHECK (number >= 0),
  failures INTEGER NOT NULL CHECK (failures >= 0),
  until REAL NOT NULL,
  reason TEXT NOT NULL DEFAULT '' CHECK (length(reason) <= 500),
  hold_settled INTEGER NOT NULL DEFAULT 0 CHECK (hold_settled IN (0, 1)),
  PRIMARY KEY (project_id, kind, number)
);

CREATE TABLE task_recovery (
  task_id INTEGER PRIMARY KEY REFERENCES tasks(id),
  phase TEXT NOT NULL CHECK (phase IN ({_CHECK_PHASE_TASK})),
  evidence_head TEXT,
  evidence_status TEXT,
  count INTEGER NOT NULL DEFAULT 0 CHECK (count >= 0),
  fresh_root_due TEXT CHECK (fresh_root_due IN ('timeout', 'budget'))
);

CREATE TABLE executions (
  id INTEGER PRIMARY KEY,
  project_id INTEGER NOT NULL REFERENCES projects(id),
  purpose TEXT NOT NULL CHECK (purpose IN ('task', 'release', 'release-decision', 'legacy')),
  task_id INTEGER,
  release_id INTEGER,
  title TEXT UNIQUE,
  requested_title TEXT,
  session_id TEXT UNIQUE,
  session_allocated INTEGER CHECK (session_allocated IN (0, 1)),
  status TEXT NOT NULL CHECK (status IN ({_CHECK_EXECUTION_STATUS})),
  agent TEXT,
  model TEXT,
  opencode TEXT,
  pid INTEGER,
  boot_id TEXT,
  head_before TEXT,
  resume_attempts INTEGER CHECK (resume_attempts IS NULL OR resume_attempts >= 0),
  last_resume REAL,
  adopted_at REAL,
  checkpointed_at REAL,
  checkpointed_legacy INTEGER CHECK (checkpointed_legacy IN (0, 1)),
  session_checkpointed_at REAL,
  settled_message TEXT,
  settled_at REAL,
  started_at REAL NOT NULL,
  released_at REAL,
  -- Exactly one owner, chosen by purpose. Owners are same-project (composite FK below).
  CHECK (
    (purpose = 'task' AND task_id IS NOT NULL AND release_id IS NULL) OR
    (purpose = 'release' AND release_id IS NOT NULL AND task_id IS NULL) OR
    (purpose = 'release-decision' AND task_id IS NULL AND release_id IS NULL) OR
    (purpose = 'legacy' AND task_id IS NULL AND release_id IS NULL)
  ),
  FOREIGN KEY (task_id, project_id) REFERENCES tasks(id, project_id),
  FOREIGN KEY (release_id, project_id) REFERENCES releases(id, project_id)
);
-- One unreleased checkout-writing execution per project (cycle.pending replacement).
CREATE UNIQUE INDEX executions_one_unreleased ON executions(project_id)
  WHERE released_at IS NULL AND purpose IN ('task', 'release', 'legacy');

CREATE TABLE memory_grants (
  project_id INTEGER PRIMARY KEY REFERENCES projects(id),
  kind TEXT NOT NULL CHECK (kind IN ('selection', 'issue', 'renovate', 'maintenance', 'release')),
  number INTEGER NOT NULL CHECK (number >= 0),
  repo TEXT NOT NULL,
  token TEXT NOT NULL,
  used INTEGER NOT NULL DEFAULT 0 CHECK (used >= 0),
  queries TEXT NOT NULL DEFAULT '[]',
  returned TEXT NOT NULL DEFAULT '[]',
  records INTEGER NOT NULL DEFAULT 0 CHECK (records >= 0),
  feedback INTEGER NOT NULL DEFAULT 0 CHECK (feedback >= 0)
);

CREATE TABLE project_runtime (
  project_id INTEGER PRIMARY KEY REFERENCES projects(id),
  backoff_failures INTEGER NOT NULL DEFAULT 0 CHECK (backoff_failures >= 0),
  backoff_until REAL NOT NULL DEFAULT 0,
  backoff_reason TEXT NOT NULL DEFAULT '',
  unsafe_pgid INTEGER,
  unsafe_boot_id TEXT,
  memory_interrupt_pending INTEGER NOT NULL DEFAULT 0 CHECK (memory_interrupt_pending IN (0, 1)),
  bootstrap_issue INTEGER,
  bootstrap_version TEXT,
  bootstrap_commit TEXT,
  legacy_workflow_reconciled INTEGER NOT NULL DEFAULT 0 CHECK (legacy_workflow_reconciled IN (0, 1)),
  selector_signature TEXT,
  selector_review_after REAL
);

CREATE TABLE notices (
  project_id INTEGER NOT NULL REFERENCES projects(id),
  key TEXT NOT NULL,
  message TEXT NOT NULL,
  at REAL NOT NULL,
  PRIMARY KEY (project_id, key)
);

CREATE TABLE releases (
  id INTEGER PRIMARY KEY,
  project_id INTEGER NOT NULL REFERENCES projects(id),
  type TEXT NOT NULL CHECK (type IN ('FEATURE', 'HOTFIX', 'MAINTENANCE')),
  phase TEXT NOT NULL CHECK (phase IN ({_CHECK_PHASE_RELEASE})),
  number INTEGER CHECK (number IS NULL OR number > 0),
  nonce TEXT NOT NULL,
  request_nonce TEXT,
  baseline TEXT,
  candidate TEXT,
  tag TEXT,
  notes TEXT,
  notes_reconciled TEXT,
  created_at REAL NOT NULL,
  finished_at REAL,
  revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
  -- A published tag identity is immutable (enforced by the write path; the tag never changes once set).
  CHECK (finished_at IS NULL OR phase = 'verify')
);
CREATE UNIQUE INDEX releases_one_unfinished ON releases(project_id) WHERE finished_at IS NULL;
CREATE UNIQUE INDEX releases_project_id_key ON releases(id, project_id);

CREATE TABLE release_scope (
  release_id INTEGER NOT NULL REFERENCES releases(id),
  pr_number INTEGER NOT NULL CHECK (pr_number > 0),
  PRIMARY KEY (release_id, pr_number)
);

CREATE TABLE release_evidence (
  release_id INTEGER NOT NULL REFERENCES releases(id),
  kind TEXT NOT NULL CHECK (kind IN ('qualification', 'request', 'attribution_refusal')),
  sha TEXT,
  run_id INTEGER,
  dispatched_at REAL,
  comment_id INTEGER,
  author_id INTEGER,
  created_at TEXT,
  tag TEXT,
  baseline TEXT,
  candidate TEXT,
  verified_main TEXT,
  unattributed TEXT,
  PRIMARY KEY (release_id, kind)
);

CREATE TABLE release_decisions (
  project_id INTEGER PRIMARY KEY REFERENCES projects(id),
  facts_key TEXT NOT NULL,
  outcome TEXT NOT NULL CHECK (outcome IN ('NO_RELEASE', 'FEATURE', 'HOTFIX', 'MAINTENANCE')),
  facts TEXT NOT NULL
);

CREATE TABLE release_cache (
  project_id INTEGER NOT NULL REFERENCES projects(id),
  name TEXT NOT NULL CHECK (name IN ('facts', 'pr')),
  payload TEXT NOT NULL,
  updated_at REAL NOT NULL,
  PRIMARY KEY (project_id, name)
);

CREATE TABLE quota_models (
  provider TEXT NOT NULL,
  model TEXT NOT NULL,
  variant TEXT NOT NULL,
  generation INTEGER NOT NULL CHECK (generation >= 0),
  cleared INTEGER NOT NULL CHECK (cleared >= 0),
  CHECK (cleared <= generation),
  PRIMARY KEY (provider, model, variant)
);

CREATE TABLE quota_pending_sources (
  provider TEXT NOT NULL,
  model TEXT NOT NULL,
  variant TEXT NOT NULL,
  source TEXT NOT NULL,
  PRIMARY KEY (provider, model, variant, source),
  FOREIGN KEY (provider, model, variant) REFERENCES quota_models(provider, model, variant)
);

CREATE TABLE quota_sources (
  source_id TEXT PRIMARY KEY CHECK (source_id <> ''),
  attempt TEXT
);

CREATE TABLE quota_identities (
  source_id TEXT NOT NULL REFERENCES quota_sources(source_id),
  identity TEXT NOT NULL CHECK (identity <> ''),
  provider TEXT,
  model TEXT,
  variant TEXT,
  CHECK ((provider IS NULL AND model IS NULL AND variant IS NULL) OR
         (provider IS NOT NULL AND model IS NOT NULL AND variant IS NOT NULL)),
  PRIMARY KEY (source_id, identity)
);

CREATE TABLE quota_malformed (
  source_id TEXT NOT NULL REFERENCES quota_sources(source_id),
  identity TEXT NOT NULL CHECK (identity <> ''),
  PRIMARY KEY (source_id, identity)
);

CREATE TABLE quota_unresolved (
  source_id TEXT NOT NULL REFERENCES quota_sources(source_id),
  identity TEXT NOT NULL CHECK (identity <> ''),
  PRIMARY KEY (source_id, identity)
);

CREATE TABLE quota_reports (
  source_id TEXT NOT NULL REFERENCES quota_sources(source_id),
  provider TEXT NOT NULL,
  model TEXT NOT NULL,
  variant TEXT NOT NULL,
  terminal_id TEXT NOT NULL CHECK (terminal_id <> ''),
  PRIMARY KEY (source_id, provider, model, variant, terminal_id)
);

CREATE TABLE quota_seen (
  source_id TEXT NOT NULL REFERENCES quota_sources(source_id),
  seq INTEGER NOT NULL CHECK (seq >= 0),
  fingerprint TEXT NOT NULL,
  PRIMARY KEY (source_id, seq)
);

CREATE TABLE quota_probe (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  provider TEXT NOT NULL,
  model TEXT NOT NULL,
  variant TEXT NOT NULL,
  generation INTEGER NOT NULL CHECK (generation >= 0),
  session_id TEXT NOT NULL CHECK (session_id <> ''),
  turn_id TEXT NOT NULL CHECK (turn_id <> ''),
  due_at REAL NOT NULL,
  phase TEXT NOT NULL CHECK (phase IN ({_CHECK_PROBE_PHASE})),
  submit_intent INTEGER NOT NULL DEFAULT 0 CHECK (submit_intent IN (0, 1))
);

CREATE TABLE quota_legacy (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  until REAL NOT NULL,
  failures INTEGER NOT NULL CHECK (failures >= 0),
  recorded_at REAL NOT NULL
);

CREATE TABLE github_budget (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  saved_at REAL NOT NULL
);

CREATE TABLE github_resources (
  name TEXT PRIMARY KEY CHECK (name <> ''),
  limit_value INTEGER,
  remaining INTEGER,
  reset_at REAL,
  observed_at REAL NOT NULL
);

CREATE TABLE github_cooldowns (
  name TEXT PRIMARY KEY,
  until REAL NOT NULL,
  reason TEXT NOT NULL
);

CREATE TABLE github_failures (
  name TEXT PRIMARY KEY,
  count INTEGER NOT NULL CHECK (count >= 0)
);

CREATE TABLE github_usage (
  project TEXT NOT NULL,
  hour INTEGER NOT NULL CHECK (hour >= 0),
  field TEXT NOT NULL CHECK (field IN ('cli', 'http', 'no_headers', 'points')),
  count INTEGER NOT NULL CHECK (count >= 0),
  PRIMARY KEY (project, hour, field)
);

CREATE TABLE memory_counters (
  name TEXT PRIMARY KEY,
  value INTEGER NOT NULL CHECK (value >= 0)
);
"""

# Schema 2 (issue #118): the per-role OpenCode model and reasoning variant. Absent row = runtime default.
_SCHEMA_V2 = """
CREATE TABLE role_models (
  role TEXT PRIMARY KEY CHECK (role IN ('orchestrator', 'fixer', 'oracle', 'designer', 'explorer')),
  model TEXT NOT NULL,
  variant TEXT,
  updated_at REAL NOT NULL
);
"""

# Schema 3: a retry entry may be a deferred external dependency (agent-reported, with a known or unknown deadline).
_SCHEMA_V3 = """
ALTER TABLE retries ADD COLUMN deferred INTEGER NOT NULL DEFAULT 0 CHECK (deferred IN (0, 1));
"""

# Schema 4 (issue #122): the persisted model catalog (normalized, non-secret metadata of every model the runtime
# lists, plus custom models) and the alias rows that record which model a custom alias copied its metadata from.
_SCHEMA_V4 = """
CREATE TABLE model_catalog (
  provider TEXT NOT NULL,
  model TEXT NOT NULL,
  data TEXT NOT NULL,
  refreshed_at REAL NOT NULL,
  PRIMARY KEY (provider, model)
);
CREATE TABLE model_aliases (
  provider TEXT NOT NULL,
  model TEXT NOT NULL,
  source_provider TEXT NOT NULL,
  source_model TEXT NOT NULL,
  updated_at REAL NOT NULL,
  PRIMARY KEY (provider, model)
);
"""

# Schema 5 (issue #152): consecutive confirmed probe failures, indexing the capped retry backoff. A row that waits to
# submit without an intent has sent nothing under its turn, but earlier releases kept the previous attempt's session in
# it: it becomes idle, so the next attempt starts with new identities.
_SCHEMA_V5 = """
ALTER TABLE quota_probe ADD COLUMN failures INTEGER NOT NULL DEFAULT 0 CHECK (failures >= 0);
UPDATE quota_probe SET phase = 'idle', due_at = 0 WHERE phase = 'observe' AND submit_intent = 0;
"""

# Schema 6 (issue #150): a selector-reported human-input blocker per Issue. ``awaiting`` 1 means the blocker is waiting;
# ``published`` is the nonce whose controller comment is recorded in ``comment_ids``; ``cursor`` is the last comment ID
# already examined; ``facts`` is the Issue facts at that time. Both come from ``tasks.selection_snapshot``, taken before the selector ran.
_SCHEMA_V6 = """
ALTER TABLE tasks ADD COLUMN selection_snapshot TEXT;
CREATE TABLE issue_blockers (
  project_id INTEGER NOT NULL REFERENCES projects(id),
  number INTEGER NOT NULL CHECK (number > 0),
  awaiting INTEGER NOT NULL DEFAULT 0 CHECK (awaiting IN (0, 1)),
  blocker TEXT NOT NULL DEFAULT '' CHECK (length(blocker) <= 600),
  needed TEXT NOT NULL DEFAULT '' CHECK (length(needed) <= 600),
  nonce TEXT,
  published TEXT,
  facts TEXT NOT NULL DEFAULT '',
  comment_ids TEXT NOT NULL DEFAULT '[]',
  cursor INTEGER NOT NULL DEFAULT 0 CHECK (cursor >= 0),
  PRIMARY KEY (project_id, number)
);
"""

# Ordered migrations. Each entry runs in one transaction with its user_version bump.
MIGRATIONS = [(1, _SCHEMA_V1), (2, _SCHEMA_V2), (3, _SCHEMA_V3), (4, _SCHEMA_V4), (5, _SCHEMA_V5), (6, _SCHEMA_V6)]


def _statements(sql: str) -> list[str]:
    """Split a migration script into complete statements (comments are kept with their statement)."""
    statements, buffer = [], ""
    for line in sql.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statements.append(buffer.strip())
            buffer = ""
    if buffer.strip():
        raise StorageError("migration script ends inside a statement")
    return statements


def run_migration(conn: sqlite3.Connection, number: int, sql: str) -> None:
    """Apply one migration inside the caller's open transaction, bumping user_version with it."""
    for statement in _statements(sql):
        conn.execute(statement)
    conn.execute(f"PRAGMA user_version = {int(number)}")


def migrate(conn: sqlite3.Connection) -> None:
    """Apply pending migrations, each in its own BEGIN IMMEDIATE transaction."""
    version = user_version(conn)
    if version > max(number for number, _ in MIGRATIONS):
        raise StorageError(f"database schema {version} is newer than this release")
    for number, sql in MIGRATIONS:
        if number <= version:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            run_migration(conn, number, sql)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise


def user_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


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


# --- typed shapes exchanged with the controller (issue #153) ---------------------------------------------------
# Checked: signatures, consumers, and the RetryEntry, Recovery, Backoff and ReleaseCoordinator loaders. The Checkpoint
# and Marker loaders and the legacy imports build dynamic dicts and cast, so mypy does not check their keys or values.
# autonomy-controller.py's use is not checked yet.
TaskPhase = Literal["selection", "code", "repair", "ci", "merge", "postmerge"]
TaskKind = Literal["selection", "issue", "renovate", "maintenance"]
ReleasePhase = Literal["create", "prepare", "qualify", "approval", "publish", "verify"]
ReleaseType = Literal["FEATURE", "HOTFIX", "MAINTENANCE"]
ExecutionStatus = Literal["starting", "running", "resuming", "adopted-active", "settled", "stopped", "unstarted"]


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


class Backoff(TypedDict):
    failures: int
    until: float
    reason: str


class Marker(TypedDict, total=False):
    """The wrapper's pending marker (the cycle.pending shape). Absent keys are NULL columns.

    Types follow the wrapper's writes (opencode-project-safe.py). session_id is None on the create path before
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


class Qualification(TypedDict):
    sha: str | None
    run_id: int | None
    dispatched_at: float | None


class Request(TypedDict, total=False):
    id: int | None
    created_at: str | None
    tag: str | None
    sha: str | None
    author_id: int | None  # the writer stores it; load_release does not read it back (no controller writes it)


class AttributionRefusal(TypedDict, total=False):
    baseline: str | None
    candidate: str | None
    unattributed: list[str]
    verified_main: str | None


class ReleaseCoordinator(TypedDict, total=False):
    """The controller's release coordinator. type, phase, number, nonce and tag are always written (tag/number None
    until set); every other key is optional, and an unset column is an absent key."""
    type: Required[ReleaseType]
    phase: Required[ReleasePhase]
    number: Required[int | None]
    nonce: Required[str]
    tag: Required[str | None]
    revision: int
    request_nonce: str | None
    baseline: str | None
    candidate: str | None
    notes: str
    notes_reconciled: str
    qualification: Qualification
    request: Request | None
    attribution_refused: AttributionRefusal
    version_scope: list[int]


class ProjectEntry(TypedDict, total=False):
    """A project row as upsert_project writes it. name, repo and checkout are required by the writer."""
    name: Required[str]
    repo: Required[str]
    checkout: Required[str]
    board_owner: str | None
    board_number: int | None


class Store:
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

    def load_latest_finished_checkpoint(self, project: str, kind: str, number: int) -> Checkpoint:
        """The newest finished task of this subject, whatever its outcome, as a checkpoint dict (empty when none)."""
        conn = self._conn()
        row = conn.execute("SELECT t.id, t.outcome FROM tasks t JOIN projects p ON p.id = t.project_id "
                           "WHERE p.name = ? AND p.removed_at IS NULL AND t.kind = ? AND t.number = ? "
                           "AND t.finished_at IS NOT NULL ORDER BY t.finished_at DESC, t.id DESC LIMIT 1",
                           (project, kind, number)).fetchone()
        if row is None:
            return {}
        out = self._task_checkpoint(conn, int(row[0]))
        out["outcome"] = row[1]
        return out

    def load_checkpoint(self, project: str) -> Checkpoint:
        """The owned unfinished task as a controller checkpoint dict (empty when none)."""
        conn = self._conn()
        row = conn.execute("SELECT t.* FROM tasks t JOIN projects p ON p.id = t.project_id "
                           "WHERE p.name = ? AND p.removed_at IS NULL AND t.owned = 1 AND t.finished_at IS NULL", (project,)).fetchone()
        if row is None:
            return {}
        return self._task_checkpoint(conn, int(row[0]))

    @staticmethod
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

    def parked_subjects(self, project: str) -> set[tuple[str, int]]:
        """(kind, number) of the unfinished imported parked tasks (owned=0) of ``project``."""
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

    def load_release(self, project: str) -> ReleaseCoordinator | None:
        """The unfinished release for ``project`` in the controller's coordinator shape, or None."""
        conn = self._conn()
        row = conn.execute("SELECT r.id, r.type, r.phase, r.number, r.nonce, r.request_nonce, r.baseline, "
                           "r.candidate, r.tag, r.notes, r.notes_reconciled, r.revision FROM releases r "
                           "JOIN projects p ON p.id = r.project_id WHERE p.name = ? AND p.removed_at IS NULL AND r.finished_at IS NULL",
                           (project,)).fetchone()
        if row is None:
            return None
        rid = row[0]
        # Only keys the controller set come back: an unset column is an absent key, never None (code tests "x" in coord).
        # The controller always writes number and tag (None until set); its other keys are optional.
        # Typed: the literal below is checked against ReleaseCoordinator and the refusal against AttributionRefusal.
        # Only keys the controller set come back: an unset column is an absent key, never None (code tests "x" in coord).
        coord: ReleaseCoordinator = {"type": row[1], "phase": row[2], "number": row[3], "nonce": row[4],
                                    "tag": row[8], "revision": row[11]}
        if row[5] is not None:
            coord["request_nonce"] = row[5]
        if row[6] is not None:
            coord["baseline"] = row[6]
        if row[7] is not None:
            coord["candidate"] = row[7]
        if row[9] is not None:
            coord["notes"] = row[9]
        if row[10] is not None:
            coord["notes_reconciled"] = row[10]
        # The controller creates every coordinator with qualification and request (f8d38da:2319), so both are always returned.
        coord["qualification"] = {"sha": None, "run_id": None, "dispatched_at": None}
        coord["request"] = None
        coord["version_scope"] = [int(n) for (n,) in conn.execute(
            "SELECT pr_number FROM release_scope WHERE release_id = ? ORDER BY pr_number", (rid,))]
        for kind, sha, run_id, dispatched, comment, _author, created, tag, base, cand, verified, unattr in conn.execute(
                "SELECT kind, sha, run_id, dispatched_at, comment_id, author_id, created_at, tag, baseline, candidate, "
                "verified_main, unattributed FROM release_evidence WHERE release_id = ?", (rid,)):
            if kind == "qualification":
                coord["qualification"] = {"sha": sha, "run_id": run_id, "dispatched_at": dispatched}
            elif kind == "request":
                coord["request"] = {"id": comment, "created_at": created, "tag": tag, "sha": sha}
            else:
                refusal: AttributionRefusal = {"baseline": base, "candidate": cand,
                                               "unattributed": json.loads(unattr) if unattr else []}
                if verified is not None:  # the controller sets verified_main only when it verified one
                    refusal["verified_main"] = verified
                coord["attribution_refused"] = refusal
        return coord

    def load_decision(self, project: str) -> dict | None:
        row = self._conn().execute("SELECT d.facts_key, d.outcome, d.facts FROM release_decisions d "
                                   "JOIN projects p ON p.id = d.project_id WHERE p.name = ? AND p.removed_at IS NULL", (project,)).fetchone()
        if row is None:
            return None
        return {"key": row[0], "outcome": row[1], "facts": json.loads(row[2])}

    def load_memory_counters(self) -> dict:
        return dict(self._conn().execute("SELECT name, value FROM memory_counters").fetchall())

    def load_projects(self) -> list[dict]:
        return [{"name": n, "repo": r, "checkout": c, "removed_at": rm}
                for n, r, c, rm in self._conn().execute(
                    "SELECT name, repo, checkout, removed_at FROM projects ORDER BY name")]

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

    def load_marker(self, project: str) -> Marker | None:
        """The wrapper's pending marker as the dict the wrapper and controller read (None when absent)."""
        row = self.load_execution(project)
        return None if row is None else _marker_view(row)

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

    def load_cache(self, project: str, name: str) -> Any:
        """A cached payload (``facts`` or ``pr``) as stored, or None."""
        row = self._conn().execute(
            "SELECT c.payload FROM release_cache c JOIN projects p ON p.id = c.project_id "
            "WHERE p.name = ? AND p.removed_at IS NULL AND c.name = ?", (project, name)).fetchone()
        return None if row is None else json.loads(row[0])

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

    def load_quota(self) -> dict:
        """The quota state in the ``ai_quota._validate_state`` shape, read as one consistent snapshot."""
        return _snapshot_read(self._conn(), _load_quota)

    def load_budget(self) -> dict:
        """The GitHub budget snapshot in the ``Budget._flush`` shape, read as one consistent snapshot.

        ``saved_at`` is absent until the first flush.
        """
        return _snapshot_read(self._conn(), _load_budget)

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


def _triple(model: Any) -> tuple[str, str, str]:
    """(provider_id, model_id, variant) as non-empty strings, matching ai_quota's model validation."""
    if (not isinstance(model, (list, tuple)) or len(model) != 3 or
            not all(isinstance(part, str) and part.strip() for part in model)):
        raise ValueError("model must be an explicit (provider_id, model_id, variant) triple")
    return model[0], model[1], model[2]


def _model_key(model: Any) -> str:
    """Same key text ai_quota uses for a model triple (compact JSON list)."""
    return json.dumps(list(model), ensure_ascii=False, separators=(",", ":"))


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


def _load_quota(conn: sqlite3.Connection) -> dict:
    q = conn.execute
    models = {}
    for provider, model, variant, generation, cleared in q("SELECT * FROM quota_models ORDER BY rowid"):
        models[_model_key((provider, model, variant))] = {
            "generation": generation, "cleared": cleared,
            "pending_sources": [r[0] for r in q("SELECT source FROM quota_pending_sources WHERE provider=? AND "
                                                "model=? AND variant=? ORDER BY source", (provider, model, variant))]}
    sources = {}
    for source_id, attempt in q("SELECT source_id, attempt FROM quota_sources ORDER BY source_id"):
        if attempt is not None:
            identities = {identity: None if p is None else [p, m, v] for identity, p, m, v in q(
                "SELECT identity, provider, model, variant FROM quota_identities WHERE source_id=? ORDER BY identity",
                (source_id,))}
            malformed = [identity for (identity,) in q(
                "SELECT identity FROM quota_malformed WHERE source_id=? ORDER BY identity", (source_id,))]
            sources[source_id] = {"attempt": attempt, "identities": identities, "malformed": malformed}
        else:
            reports = [{"model": list((p, m, v)), "terminal_id": t} for p, m, v, t in q(
                "SELECT provider, model, variant, terminal_id FROM quota_reports WHERE source_id=? ORDER BY rowid",
                (source_id,))]
            seen = [f for (f,) in q("SELECT fingerprint FROM quota_seen WHERE source_id=? ORDER BY seq", (source_id,))]
            sources[source_id] = {"reports": reports, "seen": seen}
    unresolved: dict[str, list[str]] = {}
    for source_id, identity in q("SELECT source_id, identity FROM quota_unresolved ORDER BY source_id, identity"):
        unresolved.setdefault(source_id, []).append(identity)
    probe = None
    # Schema 1-4 read-only opens have no ``failures`` column: those rows read as 0 consecutive failures.
    has_failures = any(column[1] == "failures" for column in q("PRAGMA table_info(quota_probe)"))
    failures_sql = "failures" if has_failures else "0"
    row = q("SELECT provider, model, variant, generation, session_id, turn_id, due_at, phase, submit_intent, "
            f"{failures_sql} FROM quota_probe WHERE id = 1").fetchone()
    if row is not None:
        p, m, v, gen, session, turn, due, phase, intent, failures = row
        probe = {"model": [p, m, v], "generation": gen, "session_id": session, "turn_id": turn,
                 "due_at": due, "phase": phase, "submit_intent": intent, "failures": failures}
    state = {"schema": 1, "models": models, "sources": sources, "unresolved": unresolved,
             "probe": probe, "legacy_blocked": False}
    legacy = q("SELECT until, failures, recorded_at FROM quota_legacy WHERE id = 1").fetchone()
    if legacy is not None:
        state["legacy_blocked"] = True
        state["legacy"] = {"until": legacy[0], "failures": legacy[1], "recorded_at": legacy[2]}
    return state


def _load_budget(conn: sqlite3.Connection) -> dict:
    q = conn.execute
    resources = {n: {"limit": lim, "remaining": rem, "reset": reset, "observed_at": obs}
                 for n, lim, rem, reset, obs in q("SELECT name, limit_value, remaining, reset_at, observed_at "
                                                   "FROM github_resources ORDER BY name")}
    cooldowns = {n: {"until": u, "reason": r} for n, u, r in q("SELECT name, until, reason FROM github_cooldowns")}
    failures = {n: c for n, c in q("SELECT name, count FROM github_failures")}
    counters: dict = {}
    for project, hour, field, count in q("SELECT project, hour, field, count FROM github_usage"):
        counters.setdefault(project, {}).setdefault(str(hour), {})[field] = count
    saved = q("SELECT saved_at FROM github_budget WHERE id = 1").fetchone()
    snapshot = {"resources": resources, "cooldowns": cooldowns, "failures": failures, "counters": counters}
    if saved is not None:
        snapshot["saved_at"] = saved[0]
    return snapshot


# Quota tables in child-first order for replace-all writes.
_QUOTA_CHILD_FIRST = ("quota_seen", "quota_unresolved", "quota_malformed", "quota_identities", "quota_reports",
                      "quota_sources",
                      "quota_pending_sources", "quota_models", "quota_probe", "quota_legacy")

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


def _rowid(cursor: sqlite3.Cursor) -> int:
    """The row id of the INSERT that produced ``cursor``. sqlite3 types it Optional; an INSERT always sets it."""
    if cursor.lastrowid is None:
        raise StorageError("INSERT did not report a row id")
    return int(cursor.lastrowid)


class Tx:
    """Typed operations inside one BEGIN IMMEDIATE transaction. Each op is a dict adapter over typed columns."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def _project_id(self, name: str) -> int:
        row = self.conn.execute("SELECT id FROM projects WHERE name = ? AND removed_at IS NULL", (name,)).fetchone()
        if row is None:
            raise StorageError(f"unknown active project {name!r}")
        return int(row[0])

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

    def set_legacy_hold(self, project: str, reason: str | None) -> None:
        """Set or clear ``legacy_hold_reason`` on the owned unfinished task (worker refuses it while set)."""
        pid = self._project_id(project)
        self.conn.execute("UPDATE tasks SET legacy_hold_reason = ?, updated_at = ?, revision = revision + 1 "
                          "WHERE project_id = ? AND owned = 1 AND finished_at IS NULL",
                          (reason, time.time(), pid))

    def promote_parked(self, project: str) -> Checkpoint | None:
        """Promote the oldest unfinished parked task (owned=0) to the owned slot; None when there is nothing to promote.

        Refuses (returns None) while the project already has an owned unfinished task. The parked row was stored as a
        restorable checkpoint at import, so promotion only changes ownership.
        """
        pid = self._project_id(project)
        if self.conn.execute("SELECT 1 FROM tasks WHERE project_id = ? AND owned = 1 AND finished_at IS NULL",
                             (pid,)).fetchone() is not None:
            return None
        row = self.conn.execute("SELECT id FROM tasks WHERE project_id = ? AND owned = 0 AND finished_at IS NULL "
                                "ORDER BY id LIMIT 1", (pid,)).fetchone()
        if row is None:
            return None
        self.conn.execute("UPDATE tasks SET owned = 1, updated_at = ?, revision = revision + 1 WHERE id = ?",
                          (time.time(), int(row[0])))
        return Store._task_checkpoint(self.conn, int(row[0]))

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

    # --- executions -------------------------------------------------------------------------------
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

    # --- the wrapper's pending marker: one unreleased execution per project -------------------------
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

    # --- retries / notices / runtime ----------------------------------------------------------------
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
        """Set project_runtime columns (unsafe group, bootstrap, selector idle, legacy workflow flag, memory)."""
        allowed = {"unsafe_pgid", "unsafe_boot_id", "memory_interrupt_pending", "bootstrap_issue",
                   "bootstrap_version", "bootstrap_commit", "legacy_workflow_reconciled",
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

    # --- release coordinator --------------------------------------------------------------------------
    def save_release(self, project: str, coord: ReleaseCoordinator, *, expected_revision: int | None = None,
                     scope: list[int] | None = None) -> int:
        """Write the unfinished release for ``project``. A candidate change resets dependent evidence in this txn.

        ``coord`` uses the controller's keys (type, phase, number, nonce, baseline, candidate, tag, notes,
        notes_reconciled, request_nonce, request, qualification, attribution_refused). Setting a different
        ``candidate`` clears qualification, request, request_nonce and any attribution refusal that did not name
        the new candidate, in the same transaction.
        """
        pid = self._project_id(project)
        now = time.time()
        row = self.conn.execute("SELECT id, revision, candidate FROM releases "
                                "WHERE project_id = ? AND finished_at IS NULL", (pid,)).fetchone()
        if scope is None and "version_scope" in coord:
            scope = list(coord["version_scope"])  # the controller's key; persisted with the coordinator
        if row is None:
            cur = self.conn.execute(
                "INSERT INTO releases (project_id, type, phase, number, nonce, request_nonce, baseline, candidate, "
                "tag, notes, notes_reconciled, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (pid, coord["type"], coord["phase"], coord.get("number"), coord["nonce"],
                 coord.get("request_nonce"), coord.get("baseline"), coord.get("candidate"), coord.get("tag"),
                 coord.get("notes"), coord.get("notes_reconciled"), now))
            release_id = _rowid(cur)
            self._write_release_evidence(release_id, coord)
            self._write_scope(release_id, scope)
            return 0
        release_id, revision, old_candidate = int(row[0]), int(row[1]), row[2]
        if expected_revision is not None and expected_revision != revision:
            raise StaleState(f"release revision {revision} != expected {expected_revision}")
        if old_candidate is not None and coord.get("candidate") != old_candidate:
            # Candidate moved: qualification/request evidence and refusals naming another candidate are stale.
            self.conn.execute("DELETE FROM release_evidence WHERE release_id = ? AND kind IN ('qualification', 'request')",
                              (release_id,))
            refusal = coord.get("attribution_refused")
            keep_refusal = isinstance(refusal, dict) and coord.get("candidate") in (
                refusal.get("candidate"), refusal.get("verified_main"))
            if not keep_refusal:
                self.conn.execute("DELETE FROM release_evidence WHERE release_id = ? AND kind = 'attribution_refusal'",
                                  (release_id,))
            coord = {**coord, "qualification": {"sha": None, "run_id": None, "dispatched_at": None},
                     "request": None, "request_nonce": None}
            if not keep_refusal:
                coord.pop("attribution_refused", None)
        self.conn.execute(
            "UPDATE releases SET type = ?, phase = ?, number = ?, nonce = ?, request_nonce = ?, baseline = ?, "
            "candidate = ?, tag = ?, notes = ?, notes_reconciled = ?, revision = revision + 1 WHERE id = ?",
            (coord["type"], coord["phase"], coord.get("number"), coord["nonce"], coord.get("request_nonce"),
             coord.get("baseline"), coord.get("candidate"), coord.get("tag"), coord.get("notes"),
             coord.get("notes_reconciled"), release_id))
        self._write_release_evidence(release_id, coord)
        if scope is not None:
            self._write_scope(release_id, scope)
        return revision + 1

    def _write_release_evidence(self, release_id: int, coord: ReleaseCoordinator) -> None:
        self.conn.execute("DELETE FROM release_evidence WHERE release_id = ?", (release_id,))
        qual: Qualification = coord.get("qualification") or {"sha": None, "run_id": None, "dispatched_at": None}
        if qual.get("sha") or qual.get("run_id") or qual.get("dispatched_at"):
            self.conn.execute("INSERT INTO release_evidence (release_id, kind, sha, run_id, dispatched_at) "
                              "VALUES (?, 'qualification', ?, ?, ?)",
                              (release_id, qual.get("sha"), qual.get("run_id"), qual.get("dispatched_at")))
        req = coord.get("request")
        if isinstance(req, dict):
            self.conn.execute("INSERT INTO release_evidence (release_id, kind, sha, comment_id, author_id, created_at, tag) "
                              "VALUES (?, 'request', ?, ?, ?, ?, ?)",
                              (release_id, req.get("sha"), req.get("id"), req.get("author_id"),
                               req.get("created_at"), req.get("tag")))
        refusal = coord.get("attribution_refused")
        if isinstance(refusal, dict):
            unattributed = refusal.get("unattributed")
            self.conn.execute("INSERT INTO release_evidence (release_id, kind, baseline, candidate, verified_main, "
                              "unattributed) VALUES (?, 'attribution_refusal', ?, ?, ?, ?)",
                              (release_id, refusal.get("baseline"), refusal.get("candidate"),
                               refusal.get("verified_main"),
                               json.dumps(unattributed) if unattributed is not None else None))

    def _write_scope(self, release_id: int, scope: list[int] | None) -> None:
        if scope is None:
            return
        self.conn.execute("DELETE FROM release_scope WHERE release_id = ?", (release_id,))
        self.conn.executemany("INSERT INTO release_scope (release_id, pr_number) VALUES (?, ?)",
                              [(release_id, int(n)) for n in scope])

    def finish_release(self, project: str) -> None:
        pid = self._project_id(project)
        self.conn.execute("UPDATE releases SET finished_at = ?, revision = revision + 1 "
                          "WHERE project_id = ? AND finished_at IS NULL", (time.time(), pid))

    def set_decision(self, project: str, *, facts_key: str, outcome: str, facts: dict) -> None:
        pid = self._project_id(project)
        self.conn.execute("INSERT INTO release_decisions (project_id, facts_key, outcome, facts) VALUES (?, ?, ?, ?) "
                          "ON CONFLICT(project_id) DO UPDATE SET facts_key = excluded.facts_key, "
                          "outcome = excluded.outcome, facts = excluded.facts",
                          (pid, facts_key, outcome, json.dumps(facts, sort_keys=True)))

    def clear_decision(self, project: str) -> None:
        pid = self._project_id(project)
        self.conn.execute("DELETE FROM release_decisions WHERE project_id = ?", (pid,))

    def set_cache(self, project: str, name: str, payload: Any, *, at: float) -> None:
        pid = self._project_id(project)
        self.conn.execute("INSERT INTO release_cache (project_id, name, payload, updated_at) VALUES (?, ?, ?, ?) "
                          "ON CONFLICT(project_id, name) DO UPDATE SET payload = excluded.payload, "
                          "updated_at = excluded.updated_at",
                          (pid, name, json.dumps(payload, sort_keys=True), float(at)))

    # --- memory ---------------------------------------------------------------------------------------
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

    # --- quota (ai_quota._validate_state shape, replace-all in this transaction) ----------------------
    def set_role_model(self, role: str, model: str | None, variant: str | None = None) -> None:
        """Set (or, with ``model`` None, clear) the model and reasoning variant of one native agent role."""
        if role not in ROLES:
            raise ValueError(f"unknown role {role!r}")
        if model is None:
            self.conn.execute("DELETE FROM role_models WHERE role = ?", (role,))
            return
        if not ROLE_MODEL_RE.fullmatch(model):
            raise ValueError(f"model must be provider/model: {model!r}")
        if variant is not None and not ROLE_VARIANT_RE.fullmatch(variant):
            raise ValueError(f"invalid variant {variant!r}")
        self.conn.execute("INSERT INTO role_models(role, model, variant, updated_at) VALUES (?, ?, ?, ?) "
                          "ON CONFLICT(role) DO UPDATE SET model = excluded.model, variant = excluded.variant, "
                          "updated_at = excluded.updated_at", (role, model, variant, time.time()))

    def model_entry(self, provider: str, model: str) -> dict | None:
        """The persisted normalized metadata of one catalog model (None when the catalog has no such row)."""
        row = self.conn.execute("SELECT data FROM model_catalog WHERE provider = ? AND model = ?",
                                (provider, model)).fetchone()
        return None if row is None else json.loads(row[0])

    def replace_model_catalog(self, rows: dict) -> None:
        """Replace the whole catalog with the rows of one refresh (the managed custom models and the runtime listing,
        built by the caller). model_aliases is never touched here: an alias record is dropped only by its own model's
        delete or replacement, or its provider's removal.

        rows: {(provider, model): normalized metadata}."""
        self.conn.execute("DELETE FROM model_catalog")
        now = time.time()
        for (provider, model), data in rows.items():
            self.conn.execute("INSERT INTO model_catalog(provider, model, data, refreshed_at) VALUES (?, ?, ?, ?)",
                              (provider, model, json.dumps(data, sort_keys=True), now))

    def put_model(self, provider: str, model: str, data: dict[str, Any],
                  alias_of: tuple[str, str] | None = None) -> None:
        """Store one custom model's normalized metadata. alias_of=(source_provider, source_model) records the copy."""
        self.conn.execute("INSERT INTO model_catalog(provider, model, data, refreshed_at) VALUES (?, ?, ?, ?) "
                          "ON CONFLICT(provider, model) DO UPDATE SET data = excluded.data, "
                          "refreshed_at = excluded.refreshed_at",
                          (provider, model, json.dumps(data, sort_keys=True), time.time()))
        if alias_of is None:
            self.conn.execute("DELETE FROM model_aliases WHERE provider = ? AND model = ?", (provider, model))
            return
        self.conn.execute("INSERT INTO model_aliases(provider, model, source_provider, source_model, updated_at) "
                          "VALUES (?, ?, ?, ?, ?) ON CONFLICT(provider, model) DO UPDATE SET "
                          "source_provider = excluded.source_provider, source_model = excluded.source_model, "
                          "updated_at = excluded.updated_at",
                          (provider, model, alias_of[0], alias_of[1], time.time()))

    def delete_model(self, provider: str, model: str) -> None:
        """Forget one model's catalog row and its alias record (the managed config entry is removed by the caller)."""
        self.conn.execute("DELETE FROM model_catalog WHERE provider = ? AND model = ?", (provider, model))
        self.conn.execute("DELETE FROM model_aliases WHERE provider = ? AND model = ?", (provider, model))

    def delete_provider_models(self, provider: str) -> None:
        """Forget every catalog row and alias record of one removed provider."""
        self.conn.execute("DELETE FROM model_catalog WHERE provider = ?", (provider,))
        self.conn.execute("DELETE FROM model_aliases WHERE provider = ?", (provider,))

    def save_quota(self, state: dict) -> None:
        """Replace the quota state. Refuses shapes the typed tables cannot hold exactly (ValueError)."""
        if not isinstance(state, dict) or state.get("schema") != 1:
            raise ValueError("quota state must have schema 1")
        allowed = {"schema", "models", "sources", "unresolved", "probe", "legacy_blocked", "legacy"}
        if set(state) - allowed:
            raise ValueError(f"unknown quota fields: {sorted(set(state) - allowed)}")
        models, sources = state.get("models", {}), state.get("sources", {})
        unresolved = state.get("unresolved", {})
        for table in _QUOTA_CHILD_FIRST:
            self.conn.execute(f"DELETE FROM {table}")
        for key, record in models.items():
            provider, model, variant = _triple(json.loads(key))
            if set(record) - {"generation", "cleared", "pending_sources"}:
                raise ValueError("unknown quota model fields")
            self.conn.execute("INSERT INTO quota_models VALUES (?, ?, ?, ?, ?)",
                              (provider, model, variant, record["generation"], record["cleared"]))
            for source in record.get("pending_sources", []):
                self.conn.execute("INSERT INTO quota_pending_sources VALUES (?, ?, ?, ?)",
                                  (provider, model, variant, source))
        for source_id, value in sources.items():
            if "attempt" in value:
                if set(value) - {"attempt", "identities", "malformed"} or not value["attempt"]:
                    raise ValueError("project quota source must carry only attempt, identities, malformed")
                self.conn.execute("INSERT INTO quota_sources VALUES (?, ?)", (source_id, value["attempt"]))
                # ``identities`` and ``malformed`` are independent sets, stored exactly as ai_quota writes them.
                for identity, model in value["identities"].items():
                    parts = (None, None, None) if model is None else tuple(model)
                    self.conn.execute("INSERT INTO quota_identities VALUES (?, ?, ?, ?, ?)",
                                      (source_id, identity, *parts))
                for identity in value.get("malformed", []):
                    self.conn.execute("INSERT INTO quota_malformed VALUES (?, ?)", (source_id, identity))
            else:
                if set(value) != {"reports", "seen"}:
                    raise ValueError("report quota source must carry only reports and seen")
                self.conn.execute("INSERT INTO quota_sources VALUES (?, NULL)", (source_id,))
                for row in value["reports"]:
                    provider, model, variant = _triple(row["model"])
                    self.conn.execute("INSERT INTO quota_reports VALUES (?, ?, ?, ?, ?)",
                                      (source_id, provider, model, variant, row["terminal_id"]))
                for seq, fingerprint in enumerate(value["seen"]):
                    self.conn.execute("INSERT INTO quota_seen VALUES (?, ?, ?)", (source_id, seq, fingerprint))
        for source_id, identities in unresolved.items():
            if source_id not in sources:
                raise ValueError(f"unresolved quota source {source_id!r} has no source record")
            for identity in identities:
                self.conn.execute("INSERT INTO quota_unresolved VALUES (?, ?)", (source_id, identity))
        probe = state.get("probe")
        if probe is not None:
            if set(probe) - {"model", "generation", "session_id", "turn_id", "due_at", "phase", "submit_intent",
                             "failures"}:
                raise ValueError("unknown quota probe fields")
            provider, model, variant = _triple(probe["model"])
            self.conn.execute("INSERT INTO quota_probe (id, provider, model, variant, generation, session_id, turn_id, "
                              "due_at, phase, submit_intent, failures) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                              (provider, model, variant, probe["generation"], probe["session_id"],
                               probe["turn_id"], probe["due_at"], probe["phase"],
                               int(probe.get("submit_intent", 0)), int(probe.get("failures", 0))))
        blocked = bool(state.get("legacy_blocked"))
        if blocked != ("legacy" in state):
            raise ValueError("legacy_blocked must match the presence of the legacy record")
        if blocked:
            legacy = state["legacy"]
            if not isinstance(legacy, dict) or set(legacy) != {"until", "failures", "recorded_at"}:
                raise ValueError("legacy quota record must be {until, failures, recorded_at}")
            self.conn.execute("INSERT INTO quota_legacy VALUES (1, ?, ?, ?)",
                              (legacy["until"], legacy["failures"], legacy["recorded_at"]))

    def load_quota(self) -> dict:
        """Quota state inside this transaction: used by read-modify-write (``save_quota`` after it)."""
        return _load_quota(self.conn)

    def load_budget(self) -> dict:
        """GitHub budget snapshot inside this transaction (read-modify-write counterpart of ``Store.load_budget``)."""
        return _load_budget(self.conn)

    # --- github budget snapshot (github_api.Budget._flush shape, including saved_at) ----------------
    def save_budget(self, snapshot: dict) -> None:
        """Replace the GitHub budget tables, including the ``saved_at`` singleton when the snapshot carries one.

        The whole snapshot is validated and converted before the first DELETE, so a bad snapshot raises
        ValueError and leaves the previous rows untouched (no partial rows).
        """
        if not isinstance(snapshot, dict):
            raise ValueError("github budget snapshot must be an object")
        try:
            saved = None if "saved_at" not in snapshot else float(snapshot["saved_at"])
            resources = [(name, res.get("limit"), res["remaining"], res.get("reset"), res["observed_at"])
                         for name, res in snapshot.get("resources", {}).items()]
            cooldowns = [(name, cooldown["until"], cooldown["reason"])
                         for name, cooldown in snapshot.get("cooldowns", {}).items()]
            failures = [(name, int(count)) for name, count in snapshot.get("failures", {}).items()]
            usage = [(project, int(hour), field, int(count))
                     for project, hours in snapshot.get("counters", {}).items()
                     for hour, buckets in hours.items()
                     for field, count in buckets.items()]
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"malformed github budget snapshot: {exc}") from exc
        for table in ("github_budget", "github_usage", "github_failures", "github_cooldowns", "github_resources"):
            self.conn.execute(f"DELETE FROM {table}")
        if saved is not None:
            self.conn.execute("INSERT INTO github_budget VALUES (1, ?)", (saved,))
        self.conn.executemany("INSERT INTO github_resources VALUES (?, ?, ?, ?, ?)", resources)
        self.conn.executemany("INSERT INTO github_cooldowns VALUES (?, ?, ?)", cooldowns)
        self.conn.executemany("INSERT INTO github_failures VALUES (?, ?)", failures)
        self.conn.executemany("INSERT INTO github_usage VALUES (?, ?, ?, ?)", usage)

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

    def add_memory_counters(self, increments: dict) -> None:
        """Add to named counters (same semantics as memory.update_metrics: missing counters start at zero)."""
        for name, amount in increments.items():
            self.conn.execute("INSERT INTO memory_counters (name, value) VALUES (?, ?) "
                              "ON CONFLICT(name) DO UPDATE SET value = value + excluded.value",
                              (str(name), max(0, int(amount))))


# --- v1.0.0 / main JSON import (issue #95). Authoritative files refuse; cache files drop with a note. ---
REVIEW_MIGRATION_NOTE = ("Migrated from the former standalone review stage. Reconcile the "
                         "current PR and any previous reviewer findings in its history/"
                         "session logs. Perform a fresh independent `oracle` review "
                         "inside the main orchestrator workflow, resolving real blockers "
                         "through `fixer` before returning.")
LEGACY_CHECKPOINT_DROP = ("settled_blocker", "agent_blocked_reason", "reviewed_sha", "reviewed_at")
RESTORE_DROP = ("ready_sha", "review_evidence", "retry_same_task", "agent_completed_phase")
TASK_KINDS = ("selection", "issue", "renovate", "maintenance")
RETRY_KINDS = TASK_KINDS + ("release",)
LEGACY_PHASES = ("review", "release-approval", "release-publish", "release-verify")


def _read_json_auth(path: Path, expected: type = dict) -> Any:
    """An authoritative legacy JSON file: None when absent; ImportRefused on a symlink, bad JSON or wrong type."""
    path = Path(path)
    if not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink() or not path.is_file():
        raise ImportRefused(path, "not a regular file")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ImportRefused(path, f"unreadable or invalid JSON ({type(exc).__name__})") from exc
    if not isinstance(data, expected):
        raise ImportRefused(path, f"expected a JSON {expected.__name__}")
    return data


def _read_json_cache(path: Path, notes: list[str], expected: type = dict) -> Any:
    """A cache JSON file: None when absent; malformed or wrong-typed content is dropped with a note."""
    path = Path(path)
    if not path.exists() and not path.is_symlink():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        data = None
    if not isinstance(data, expected) or path.is_symlink():
        notes.append(f"dropped malformed cache {path.name}")
        return None
    return data


def _import_checkpoint(project: str, pdir: Path, tx: "Tx", summary: dict, *, pending: bool,
                       retries: dict, orphan: bool = False) -> tuple[Checkpoint | None, str | None]:
    """Import cycle.json (authoritative). Returns (checkpoint, retry key to clear from retries.json or None).

    ``retries`` is the already-read retries.json (authoritative); the caller applies the clear key to it.
    """
    path = pdir / "cycle.json"
    cp = _read_json_auth(path)  # parsed legacy JSON: dynamic until the checks below validate its keys
    if cp is None:
        return None, None
    if not isinstance(cp.get("kind"), str) or not isinstance(cp.get("phase"), str):
        raise ImportRefused(path, "checkpoint needs string kind and phase")
    if isinstance(cp.get("number"), bool) or not isinstance(cp.get("number"), int):
        raise ImportRefused(path, "checkpoint number must be an integer")
    if not isinstance(cp.get("url"), str):
        raise ImportRefused(path, "checkpoint url must be a string")
    cp = {k: v for k, v in cp.items() if k not in LEGACY_CHECKPOINT_DROP}
    unknown = set(cp) - set(CHECKPOINT_COLUMNS) - {REVIEW_EVIDENCE_KEY} - set(REVIEW_NEGATIVE_KEYS)
    if unknown:
        raise ImportRefused(path, f"unknown checkpoint keys {sorted(unknown)}")
    clear_key = f"{cp['kind']}:{cp['number']}"
    if cp["phase"] == "release-verify":
        # A tag may already exist: kept as 'code' with a hold the worker refuses, whatever the kind.
        cp["phase"] = "code"
        cp["legacy_hold_reason"] = "release-verify"
        summary["release_verify_holds"] = summary.get("release_verify_holds", 0) + 1
    elif cp["kind"] == "maintenance" or cp["phase"] in ("release-approval", "release-publish"):
        # #127: no tag was pushed before release-verify, so the checkpoint and its retry are dropped
        # without resuming. The drop is reported once per activation through the import summary's notes (the channel
        # every other import drop uses, read back from meta.import_summary), naming the project and what was dropped.
        # The legacy file is left in place; the import never mutates the source state directory.
        summary["dropped_legacy_release"] = summary.get("dropped_legacy_release", 0) + 1
        summary["notes"].append(f"{project}: dropped legacy {cp['kind']} checkpoint in phase {cp['phase']} "
                                f"({cp['kind']}:{cp['number']}) and its retry; no tag was pushed, nothing resumes")
        return None, clear_key
    if cp["phase"] == "review":
        # migrate_legacy_review: fresh independent review in code phase; keep bounded feedback.
        old = str(cp.get("review_feedback") or "").strip()
        cp["phase"] = "code"
        cp["retry_same_task"] = True
        cp["legacy_review_resume"] = pending
        cp["review_feedback"] = (old + "\n" + REVIEW_MIGRATION_NOTE).strip()[-6000:]
        summary["migrated_review"] = summary.get("migrated_review", 0) + 1
        entry = retries.get(clear_key)
        reason = str(entry.get("reason", "")) if isinstance(entry, dict) else ""
        review_clear = clear_key if reason.startswith("Independent review") else None
    else:
        review_clear = None
    # cp is parsed legacy JSON. Above: unknown keys are refused and kind, phase, number and url are type-checked. Other
    # values are not validated here; save_checkpoint's column and CHECK constraints are the remaining guard.
    tx.save_checkpoint(project, cast(Checkpoint, cp), owned=not orphan)
    return cast(Checkpoint, cp), review_clear


def _import_retries(project: str, pdir: Path, checkpoint: Checkpoint | None, tx: "Tx", summary: dict,
                    clear_keys: list[str]) -> None:
    """Import retries.json (authoritative). Parked/blocked reconciliation follows migrate_legacy_blockers."""
    path = pdir / "retries.json"
    retries = _read_json_auth(path)
    if retries is None:
        return
    for key in clear_keys:
        retries.pop(key, None)
    cp_key = (checkpoint.get("kind"), checkpoint.get("number")) if checkpoint else None
    for key, entry in retries.items():
        kind, sep, raw = str(key).partition(":")
        if not sep or kind not in RETRY_KINDS or not raw.isdigit() or not isinstance(entry, dict):
            raise ImportRefused(path, f"retry key {key!r} is not kind:number")
        number = int(raw)
        if kind == "release" and number != 0:
            raise ImportRefused(path, f"retry key {key!r}: release entries use release:0")
        failures = entry.get("failures", 0)
        until = entry.get("until", 0)
        if isinstance(failures, bool) or not isinstance(failures, int) or failures < 0:
            raise ImportRefused(path, f"retry {key!r}: failures must be a non-negative integer")
        if isinstance(until, bool) or not isinstance(until, (int, float)):
            raise ImportRefused(path, f"retry {key!r}: until must be a number")
        reason = str(entry.get("reason", ""))[:500]
        hold = bool(entry.get("hold_settled", False))
        held = "parked" in entry or "blocked" in entry
        if "parked" in entry:
            parked = entry["parked"]
            if not isinstance(parked, dict) or (parked.get("kind"), parked.get("number")) != (kind, number):
                # Unusable copy: drop it and make the work due again (migrate_legacy_blockers).
                summary["dropped_parked"] = summary.get("dropped_parked", 0) + 1
                summary.setdefault("notes", []).append(f"{key}: unusable legacy parked copy dropped")
            elif cp_key == (kind, number):
                # Same task as the current checkpoint: the copy is redundant and dropped.
                summary["dropped_parked"] = summary.get("dropped_parked", 0) + 1
            else:
                # parked is parsed legacy JSON (dynamic). The key check below is the guard; the cast is its result.
                restored: dict[str, Any] = {k: v for k, v in parked.items() if k not in RESTORE_DROP and k not in
                                            ("settled_blocker", "agent_blocked_reason")}
                restored["phase"] = "code"
                restored["legacy_restored"] = True
                raw_blocked = entry.get("blocked")
                blocked = raw_blocked if isinstance(raw_blocked, dict) else {}
                reason_text = str(blocked.get("reason") or "")[:300]
                restored["review_feedback"] = (
                    "The previous run reported an obstacle" + (f": {reason_text}" if reason_text else "") + ". "
                    "Continue the same task on the same PR and investigate an alternative authorized "
                    "approach if the obstacle still applies.")
                unknown = set(restored) - set(CHECKPOINT_COLUMNS) - {REVIEW_EVIDENCE_KEY} - set(REVIEW_NEGATIVE_KEYS)
                if unknown:
                    raise ImportRefused(path, f"parked {key!r}: unknown keys {sorted(unknown)}")
                # Only the keys are checked just above; the values are parsed legacy JSON and are not type-checked here.
                tx.save_checkpoint(project, cast(Checkpoint, restored), owned=False)
                summary["parked_imported"] = summary.get("parked_imported", 0) + 1
        if held:
            # Parked/blocked entries are dropped to a plain retry with until=0 (migrate_legacy_blockers).
            until = 0
            summary["held_until_zero"] = summary.get("held_until_zero", 0) + 1
        tx.set_retry(project, kind, number, failures=failures, until=float(until), reason=reason,
                     hold_settled=hold)


RECOVERY_BUDGET_TEXT = "recovery attempts without progress\n"  # ControllerState.BUDGET_FLAG_TEXT in v1.0.0 and main
RELEASE_TYPES = ("FEATURE", "HOTFIX", "MAINTENANCE")
DECISION_OUTCOMES = ("NO_RELEASE", "FEATURE", "HOTFIX", "MAINTENANCE")
COORDINATOR_KEYS = frozenset({"type", "phase", "number", "nonce", "request_nonce", "baseline", "candidate", "tag",
                              "notes", "notes_reconciled", "version_scope", "request", "qualification",
                              "attribution_refused"})


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _import_recovery(project: str, pdir: Path, tx: "Tx", summary: dict) -> None:
    """Import recovery.json (authoritative) onto the owned task it names. fresh-root-due maps to budget/timeout."""
    path = pdir / "recovery.json"
    flag = pdir / "fresh-root-due"
    due: Literal["budget", "timeout"] | None = None
    if flag.is_file() and not flag.is_symlink():
        due = "budget" if flag.read_text(encoding="utf-8") == RECOVERY_BUDGET_TEXT else "timeout"
    record = _read_json_auth(path)
    if record is None:
        if due is not None:
            summary["notes"].append(f"{project}: fresh-root-due without recovery.json dropped")
        return
    task, phase = record.get("task"), record.get("phase")
    evidence, count = record.get("evidence"), record.get("count", 0)
    if not isinstance(task, str) or ":" not in task:
        raise ImportRefused(path, "recovery task must be 'kind:number'")
    if phase not in PHASES_TASK:
        raise ImportRefused(path, "recovery phase is not a task phase")
    if evidence is not None and not (isinstance(evidence, dict) and set(evidence) <= {"head", "status"}
                                     and all(v is None or isinstance(v, str) for v in evidence.values())):
        raise ImportRefused(path, "recovery evidence must be {head, status} or null")
    if not _is_int(count) or count < 0:
        raise ImportRefused(path, "recovery count must be a non-negative integer")
    owned = tx.conn.execute("SELECT t.kind, t.number FROM tasks t JOIN projects p ON p.id = t.project_id "
                            "WHERE p.name = ? AND t.owned = 1 AND t.finished_at IS NULL", (project,)).fetchone()
    if owned is None or f"{owned[0]}:{owned[1]}" != task:
        summary["notes"].append(f"{project}: recovery for {task} has no matching task; dropped")
        return
    # phase, evidence and count were validated above; the payload is built from that validated set.
    tx.set_recovery(project, cast(Recovery, {"phase": phase, "evidence": evidence, "count": count,
                                              "fresh_root_due": due}))
    summary["recovery"] = summary.get("recovery", 0) + 1


def _import_release(project: str, pdir: Path, tx: "Tx", summary: dict) -> None:
    """Import release.json (authoritative): the coordinator via save_release and the decision via set_decision."""
    path = pdir / "release.json"
    state = _read_json_auth(path)
    if state is None:
        return
    if set(state) - {"coordinator", "decision"}:
        raise ImportRefused(path, f"unknown release.json keys {sorted(set(state) - {'coordinator', 'decision'})}")
    decision = state.get("decision")
    if decision is not None:
        if (not isinstance(decision, dict) or set(decision) != {"key", "outcome", "facts"}
                or not isinstance(decision["key"], str) or decision["outcome"] not in DECISION_OUTCOMES
                or not isinstance(decision["facts"], dict)):
            raise ImportRefused(path, "decision must be {key, outcome, facts}")
        tx.set_decision(project, facts_key=decision["key"], outcome=decision["outcome"], facts=decision["facts"])
        summary["decisions"] = summary.get("decisions", 0) + 1
    coord = state.get("coordinator")
    if coord is None:
        return
    if not isinstance(coord, dict) or set(coord) - COORDINATOR_KEYS:
        raise ImportRefused(path, "coordinator must be an object with known keys")
    if (coord.get("type") not in RELEASE_TYPES or coord.get("phase") not in PHASES_RELEASE
            or not isinstance(coord.get("nonce"), str) or not coord["nonce"]):
        raise ImportRefused(path, "coordinator needs type, phase and nonce")
    number = coord.get("number")
    if number is not None and (not _is_int(number) or number <= 0):
        raise ImportRefused(path, "coordinator number must be a positive integer or null")
    scope = coord.get("version_scope", [])
    if not isinstance(scope, list) or any(not _is_int(n) or n <= 0 for n in scope):
        raise ImportRefused(path, "version_scope must be a list of positive integers")
    request = coord.get("request")
    if request is not None and (not isinstance(request, dict) or not isinstance(request.get("created_at"), str)):
        raise ImportRefused(path, "request needs created_at as ISO text")
    body = {k: v for k, v in coord.items() if k != "version_scope"}
    # Checked above: known keys only; type, phase and a non-empty nonce; number null or a positive integer; version_scope;
    # request (when present) with created_at text. Not checked: tag and the other optional keys. An absent tag or number
    # is stored as NULL, although ReleaseCoordinator declares tag and number Required.
    tx.save_release(project, cast(ReleaseCoordinator, body), scope=scope)
    summary["releases"] = summary.get("releases", 0) + 1


def _import_runtime(project: str, pdir: Path, tx: "Tx", summary: dict) -> None:
    """Import runtime files: bootstrap/unsafe/grant (authoritative), flags, and caches (malformed dropped)."""
    fields: dict = {}
    bootstrap = _read_json_auth(pdir / "bootstrap-complete.json")
    if bootstrap is not None:
        commit = bootstrap.get("commit")
        if (not _is_int(bootstrap.get("issue")) or not isinstance(bootstrap.get("version"), str)
                or not isinstance(commit, str) or len(commit) != 40
                or any(c not in "0123456789abcdef" for c in commit)):
            raise ImportRefused(pdir / "bootstrap-complete.json", "needs issue int, version str, 40-hex commit")
        fields.update(bootstrap_issue=bootstrap["issue"], bootstrap_version=bootstrap["version"],
                      bootstrap_commit=commit)
    unsafe = _read_json_auth(pdir / "unsafe-group.json")
    if unsafe is not None:
        if not _is_int(unsafe.get("pgid")) or not isinstance(unsafe.get("boot_id"), str):
            raise ImportRefused(pdir / "unsafe-group.json", "needs pgid int and boot_id str")
        fields.update(unsafe_pgid=unsafe["pgid"], unsafe_boot_id=unsafe["boot_id"])
    if (pdir / "memory-interrupt-pending").exists():
        fields["memory_interrupt_pending"] = 1
    if (pdir / "legacy-workflow-issues-reconciled").exists():
        fields["legacy_workflow_reconciled"] = 1
    grant = _read_json_auth(pdir / "memory-grant.json")
    if grant is not None:
        tx.set_memory_grant(project, _grant_from_legacy(pdir / "memory-grant.json", grant, project))
        summary["grants"] = summary.get("grants", 0) + 1
    notes = summary["notes"]
    idle = _read_json_cache(pdir / "selector-idle.json", notes)
    if isinstance(idle, dict) and isinstance(idle.get("signature"), dict) and _is_float_like(idle.get("review_after")):
        fields.update(selector_signature=json.dumps(idle["signature"], sort_keys=True),
                      selector_review_after=float(idle["review_after"]))
    if fields:
        tx.set_runtime(project, fields)
    backoff = _read_json_cache(pdir / "worker-backoff.json", notes)
    if isinstance(backoff, dict) and _is_int(backoff.get("failures")) and _is_float_like(backoff.get("until")):
        tx.set_backoff(project, failures=backoff["failures"], until=float(backoff["until"]),
                       reason=str(backoff.get("reason", ""))[:400])
    notices = _read_json_cache(pdir / "notices.json", notes)
    if isinstance(notices, dict):
        for key, record in notices.items():
            if (isinstance(record, dict) and isinstance(record.get("message"), str)
                    and _is_float_like(record.get("at"))):
                tx.set_notice(project, str(key), record["message"], at=float(record["at"]))
    for cache, name in (("release-facts.json", "facts"), ("release-pr-cache.json", "pr")):
        payload = _read_json_cache(pdir / cache, notes)
        if payload is not None:
            tx.set_cache(project, name, payload, at=(pdir / cache).stat().st_mtime)


def _is_float_like(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _grant_from_legacy(path: Path, grant: dict, project: str) -> dict:
    """Validate memory-grant.json (authoritative); the token is kept verbatim."""
    required = {"token": str, "repo": str, "kind": str, "number": int}
    for key, kind in required.items():
        if not isinstance(grant.get(key), kind) or isinstance(grant.get(key), bool):
            raise ImportRefused(path, f"memory grant {key} is missing or malformed")
    if grant["kind"] not in RETRY_KINDS or not grant["token"]:
        raise ImportRefused(path, "memory grant kind or token is invalid")
    return {"token": grant["token"], "repo": grant["repo"], "kind": grant["kind"], "number": grant["number"],
            "used": grant.get("used", 0), "queries": grant.get("queries", []),
            "returned": grant.get("returned", []), "records": grant.get("records", 0),
            "feedback": grant.get("feedback", 0)}


def import_globals(state_dir: Path, tx: "Tx", summary: dict) -> None:
    """Import state-wide files: AI quota (authoritative), GitHub budget and memory counters (cache, dropped if bad)."""
    state_dir = Path(state_dir)
    quota_path = state_dir / "ai-cooldown.json"
    raw = _read_json_auth(quota_path, expected=object)
    if raw is not None:
        import ai_quota  # lazy: ai_quota imports storage, so a module-level import here would be a cycle
        if isinstance(raw, dict) and raw.get("schema") != 1 and "reason" in raw:
            # v1.0.0 quota_pause writes a human-readable reason; quota_legacy has no column for it.
            raw = {k: v for k, v in raw.items() if k != "reason"}
            summary["notes"].append("ai-cooldown.json: legacy 'reason' dropped (no storage column)")
        try:
            state = ai_quota.validate_state(raw, legacy_ok=True)
            # A pending record from before pending_sources existed has no trustworthy scope. The JSON gate kept
            # that obligation as the unknown scope (ai_quota._bump_generation); a relational row cannot tell
            # "absent" from "empty", so import it as the explicit unknown scope to keep the fail-closed rule.
            for record in state.get("models", {}).values():
                if "pending_sources" not in record and ai_quota._pending(record):
                    record["pending_sources"] = [ai_quota.UNKNOWN_PENDING_SOURCE]
            probe = state.get("probe")
            if probe is not None and probe.get("phase") == "observe" and not probe.get("submit_intent"):
                # Same rule as the schema 5 migration: nothing was sent, so the next attempt gets new identities.
                probe.update(phase="idle", due_at=0.0)
            tx.save_quota(state)
        except ValueError as exc:
            raise ImportRefused(quota_path, f"quota state refused: {exc}") from exc
        summary["quota"] = "legacy" if state.get("legacy_blocked") and "legacy" in state else "current"
    notes = summary["notes"]
    budget = _read_json_cache(state_dir / "github-api.json", notes)
    if isinstance(budget, dict):
        try:
            tx.save_budget(budget)
            summary["budget"] = True
        except (KeyError, TypeError, ValueError, AttributeError):
            notes.append("dropped malformed cache github-api.json")
    counters = _read_json_cache(state_dir / "memory" / "metrics.json", notes)
    if isinstance(counters, dict):
        if all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in counters.values()):
            tx.add_memory_counters({str(k): v for k, v in counters.items()})
            summary["memory_counters"] = len(counters)
        else:
            notes.append("dropped malformed cache memory/metrics.json")


def _legacy_present(state_dir: Path) -> bool:
    """True when any v1.0.0 / main authoritative or cache file exists under the state directory."""
    names = ("ai-cooldown.json", "github-api.json", "memory/metrics.json")
    if any((state_dir / name).exists() for name in names):
        return True
    root = state_dir / "projects"
    return root.is_dir() and any(p.is_dir() for p in root.iterdir())


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def activate(state_dir: str | os.PathLike[str], config: dict[str, Any], *, install_root: str | os.PathLike[str],
             lock_held_by_caller: bool = False) -> dict[str, Any] | None:
    """Build and atomically publish ``controller.db`` from the legacy JSON (design D6 item 7).

    Returns None when ``controller.db`` already exists (no re-import). Raises StorageError while
    ``transition_pending(install_root)`` reports a transition, and refuses WAL/SHM files without a database.
    ``lock_held_by_caller``: the controller holds lifecycle.lock itself (see transition_pending).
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


# Legacy per-project files (v1.0.0 / main). Retirement deletes only these names; anything else is logged and kept.
LEGACY_PROJECT_FILES = frozenset({
    "cycle.json", "cycle.pending", "retries.json", "recovery.json", "github-cache.json", "worker-backoff.json",
    "notices.json", "unsafe-group.json", "release.json", "release-facts.json", "release-pr-cache.json",
    "selector-idle.json", "bootstrap-complete.json", "memory-grant.json", "memory-interrupt-pending",
    "legacy-workflow-issues-reconciled", "fresh-root-due",
})
LEGACY_GLOBAL_FILES = frozenset({"ai-cooldown.json", "github-api.json", "memory/metrics.json"})


def retire_legacy(state_dir: str | os.PathLike[str]) -> list[str]:
    """Delete the known legacy JSON files and nothing else. Unknown files are logged and kept. Returns deleted paths.

    Called by the controller only after a successful activation (or on startup of an already-active database), never
    before the database is published. Project directories are never removed.
    """
    state_dir = Path(state_dir)
    deleted: list[str] = []
    logged: list[str] = []
    for name in sorted(LEGACY_GLOBAL_FILES):
        path = state_dir / name
        if path.is_file() and not path.is_symlink():
            path.unlink()
            deleted.append(str(path))
    root = state_dir / "projects"
    for pdir in sorted(root.iterdir()) if root.is_dir() else []:
        if not pdir.is_dir() or pdir.is_symlink():
            continue
        for path in sorted(pdir.iterdir()):
            if path.name in LEGACY_PROJECT_FILES and path.is_file() and not path.is_symlink():
                path.unlink()
                deleted.append(str(path))
            elif path.name not in LEGACY_PROJECT_FILES and not path.name.startswith(DB_NAME):
                logged.append(str(path))
    for kept in logged:
        LOG.warning("retire_legacy: keeping unknown file %s", kept)
    return deleted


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


def import_legacy(state_dir: Path, config: dict, tx: "Tx") -> dict:
    """Import all v1.0.0 / main JSON state (projects, then globals). Returns counts and notes; never tokens."""
    summary = import_projects(state_dir, config, tx)
    import_globals(state_dir, tx, summary)
    return summary


def sync_projects(tx: "Tx", config: dict) -> int:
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


PROJECT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")  # same rule as validate_config in v1.0.0
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")  # same rule as validate_config (OWNER/REPOSITORY)


CONFIG_FILE = "config.json"


def _config_projects(config: dict) -> tuple[dict, list[str]]:
    """Config entries to register, plus notes for disabled entries that were not registered.

    Returns (name -> (entry, checkout) for every registered entry, notes). Enabled entries are strict: malformed or
    duplicate input refuses with ImportRefused. A disabled entry that is well-formed (name, repo, directory) and
    clashes with nothing registered before it (name, repo case-insensitive, resolved checkout) is registered as an
    active row, so its legacy state resumes when it is re-enabled. Any other disabled entry is skipped with a note;
    its state directory then follows the orphan path. Never a bare KeyError or IntegrityError.
    """
    found: dict = {}
    repos: dict = {}
    checkouts: dict = {}
    notes: list[str] = []
    projects = config.get("projects", [])
    if not isinstance(projects, list):
        raise ImportRefused(CONFIG_FILE, "projects is not a list")
    # Enabled entries are registered first, so a disabled entry can never clash with one by being seen first.
    def is_enabled(item: tuple[int, Any]) -> bool:
        return not isinstance(item[1], dict) or bool(item[1].get("enabled", True))
    ordered = sorted(enumerate(projects), key=lambda item: not is_enabled(item))
    for index, entry in ordered:
        if not isinstance(entry, dict):
            raise ImportRefused(CONFIG_FILE, f"projects[{index}] is not an object")
        enabled = entry.get("enabled", True)
        missing = [key for key in ("name", "repo", "directory") if not entry.get(key)]
        if enabled:
            if missing:
                raise ImportRefused(CONFIG_FILE, f"projects[{index}] is enabled but lacks {', '.join(missing)}")
            name, repo = str(entry["name"]), str(entry["repo"])
            checkout = str(Path(str(entry["directory"])).expanduser().resolve())
            if name in found:
                raise ImportRefused(CONFIG_FILE, f"project name {name!r} is enabled more than once")
            if repo.lower() in repos:
                raise ImportRefused(CONFIG_FILE, f"repository {repo!r} is enabled for more than one project")
            if checkout in checkouts:
                raise ImportRefused(CONFIG_FILE, f"checkout {checkout!r} is enabled for more than one project")
        else:
            if missing:
                notes.append(f"config.json projects[{index}]: disabled and lacks {', '.join(missing)}; not registered")
                continue
            if not isinstance(entry["name"], str) or not PROJECT_NAME_RE.fullmatch(entry["name"]):
                notes.append(f"config.json projects[{index}]: disabled and its name is not a valid project name; "
                             "not registered")
                continue
            if not isinstance(entry["repo"], str) or not REPO_RE.fullmatch(entry["repo"]):
                notes.append(f"config.json projects[{index}] ({entry['name']}): disabled and its repo is not "
                             "OWNER/REPOSITORY; not registered")
                continue
            name, repo = entry["name"], entry["repo"]
            try:
                checkout = str(Path(str(entry["directory"])).expanduser().resolve())
            except (OSError, RuntimeError, ValueError):
                notes.append(f"config.json projects[{index}] ({name}): disabled with an unusable directory; not registered")
                continue
            if name in found:
                notes.append(f"config.json projects[{index}] ({name}): disabled; name already registered; not registered")
                continue
            if repo.lower() in repos:
                notes.append(f"config.json projects[{index}] ({name}): disabled; repository {repo!r} already registered "
                             f"for {repos[repo.lower()]!r}; not registered")
                continue
            if checkout in checkouts:
                notes.append(f"config.json projects[{index}] ({name}): disabled; checkout {checkout!r} already registered "
                             f"for {checkouts[checkout]!r}; not registered")
                continue
        found[name] = (entry, checkout)
        repos[repo.lower()] = name
        checkouts[checkout] = name
    return found, notes


def import_projects(state_dir: Path, config: dict, tx: "Tx") -> dict:
    """Import every ``state_dir/projects/<name>`` directory into ``tx``. Returns a summary (counts, notes; no tokens).

    Authoritative malformed files raise ImportRefused naming the path. Enabled config projects are imported active;
    disabled entries are not imported (their state directories are orphans). A directory whose name is not in
    config is imported with a placeholder repo and retired.
    """
    state_dir = Path(state_dir)
    summary: dict = {"projects": 0, "orphans": 0, "notes": []}
    registered, skip_notes = _config_projects(config)
    summary["notes"].extend(skip_notes)
    entries = {name: entry for name, (entry, _checkout) in registered.items()}
    root = state_dir / "projects"
    names = sorted(p.name for p in root.iterdir() if p.is_dir() and not p.is_symlink()) if root.is_dir() else []
    for name, (entry, checkout) in registered.items():
        try:
            tx.upsert_project({"name": name, "repo": str(entry["repo"]), "checkout": checkout,
                               "board_owner": entry.get("project_owner"), "board_number": entry.get("project_number")})
        except sqlite3.IntegrityError as exc:  # backstop: a schema CHECK or UNIQUE the validation above did not cover
            raise ImportRefused(CONFIG_FILE, f"project {name!r} cannot be registered: {exc}") from exc
        summary["projects"] += 1
    for name in names:
        pdir = root / name
        orphan = name not in entries
        if orphan and not PROJECT_NAME_RE.fullmatch(name):
            summary["notes"].append(f"{name[:80]}: state directory name is not a valid project name; skipped")
            continue
        if orphan:
            tx.upsert_project({"name": name, "repo": f"unknown/{name}", "checkout": str(pdir)})
            summary["orphans"] += 1
            summary["notes"].append(f"{name}: state directory not in config; imported and retired")
        pending = (pdir / "cycle.pending").exists()
        retries_before = _read_json_auth(pdir / "retries.json") or {}
        checkpoint, review_clear = _import_checkpoint(name, pdir, tx, summary, pending=pending,
                                                      retries=retries_before, orphan=orphan)
        clear_keys = [review_clear] if review_clear else []
        _import_retries(name, pdir, checkpoint, tx, summary, clear_keys)
        _import_marker(name, pdir, checkpoint, tx, summary, orphan=orphan)
        _import_release(name, pdir, tx, summary)
        _import_recovery(name, pdir, tx, summary)
        _import_runtime(name, pdir, tx, summary)
        if orphan:
            tx.retire_project(name)
    return summary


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


def _import_marker(project: str, pdir: Path, checkpoint: Checkpoint | None, tx: "Tx", summary: dict,
                   *, orphan: bool = False) -> None:
    """Import cycle.pending (authoritative wrapper marker) as one unreleased execution row."""
    path = pdir / "cycle.pending"
    marker = _read_json_auth(path)
    if marker is None:
        return
    row: dict = {}
    for source, column in MARKER_FIELDS.items():
        if source in marker and marker[source] is not None:
            row[column] = marker[source]
    if row.get("status") not in EXECUTION_STATUS:
        raise ImportRefused(path, f"marker status {row.get('status')!r} is not a known execution status")
    for column in ("session_allocated", "checkpointed_legacy"):
        if column in row:
            row[column] = 1 if row[column] else 0
    for column in ("pid", "resume_attempts"):
        if column in row and (isinstance(row[column], bool) or not isinstance(row[column], int)):
            raise ImportRefused(path, f"marker {column} must be an integer")
    # A v1.0.0 cycle.pending may lack a title: it stays NULL (absent), and the wrapper's title-less branch handles it.
    if not row.get("title"):
        row.pop("title", None)
    row["started_at"] = row.get("started_at") or 0.0
    task = None
    if checkpoint is not None and not orphan:
        task = tx.conn.execute("SELECT t.id FROM tasks t JOIN projects p ON p.id = t.project_id "
                               "WHERE p.name = ? AND p.removed_at IS NULL AND t.owned = 1 "
                               "AND t.finished_at IS NULL", (project,)).fetchone()
    if task is not None:
        row.update(purpose="task", task_id=int(task[0]))
    else:
        row["purpose"] = "legacy"
    tx.insert_execution(project, row)
    summary["markers"] = summary.get("markers", 0) + 1


def migrate_existing(path: str | os.PathLike[str]) -> int:
    """Apply pending migrations to an existing writable database (the controller's activation path only).

    Returns the schema version the database had before this call (equal to SCHEMA_VERSION when it was already current),
    so the caller can tell which upgrade ran. Refuses a missing file, a newer schema, or one this release cannot read.
    Other data is left untouched.
    """
    conn = connect(path)  # version gate first: an unreadable or newer database is refused, never modified
    try:
        before = user_version(conn)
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


def read_role_models(path: str | os.PathLike[str]) -> dict[str, dict[str, str | None]]:
    """{role: {"model": ..., "variant": ... or None}} from a read-only open. {} when the database is missing,
    still schema 1 (no table) or unreadable: the runtime works before the controller has ever activated it."""
    path = Path(path)
    if not path.is_file():
        return {}
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=BUSY_TIMEOUT_MS / 1000)
    except sqlite3.Error:
        return {}
    try:
        present = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'role_models'").fetchone()
        if present is None:
            return {}
        rows = conn.execute("SELECT role, model, variant FROM role_models").fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return {role: {"model": model, "variant": variant} for role, model, variant in rows}


def read_role_models_checked(path: str | os.PathLike[str]) -> dict[str, dict[str, str | None]] | None:
    """Like read_role_models, but None when the rows cannot be known: the database is missing, unreadable, or still
    schema 1 (no role_models table, so the import has not run). An empty dict means the table exists and has no rows.
    Read-only; used by status, which must not report every role unassigned for a database it could not read."""
    path = Path(path)
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=BUSY_TIMEOUT_MS / 1000)
    except sqlite3.Error:
        return None
    try:
        present = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'role_models'").fetchone()
        if present is None:
            return None
        rows = conn.execute("SELECT role, model, variant FROM role_models").fetchall()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return {role: {"model": model, "variant": variant} for role, model, variant in rows}


def read_model_catalog(path: str | os.PathLike[str]) -> dict[tuple[str, str], dict[str, Any]]:
    """{(provider, model): normalized metadata + "refreshed_at"} from a read-only open. {} when the database is missing,
    below schema 4 (no table) or unreadable: the catalog is empty until the runtime has been refreshed."""
    path = Path(path)
    if not path.is_file():
        return {}
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=BUSY_TIMEOUT_MS / 1000)
    except sqlite3.Error:
        return {}
    try:
        present = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'model_catalog'").fetchone()
        if present is None:
            return {}
        rows = conn.execute(
            "SELECT c.provider, c.model, c.data, c.refreshed_at, a.source_provider, a.source_model "
            "FROM model_catalog c LEFT JOIN model_aliases a ON a.provider = c.provider AND a.model = c.model"
        ).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    out = {}
    for provider, model, data, refreshed_at, src_provider, src_model in rows:
        try:
            alias_of = f"{src_provider}/{src_model}" if src_provider is not None else None
            out[(provider, model)] = {**json.loads(data), "alias_of": alias_of, "refreshed_at": refreshed_at}
        except ValueError:
            continue
    return out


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
