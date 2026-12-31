"""The controller.db schema: closed value sets, the DDL of every schema version, and the migration runner.

Migrations are ordered ``(version, sql)`` pairs in ``MIGRATIONS``. Each runs in one transaction together with its
``user_version`` bump, except the upgrade from schema 1 (see ``migrate``). There is no migration framework. A released
migration is never edited; a schema change appends one and updates ``SCHEMA_VERSION`` here and the ``SCHEMA_READ_WRITE``
literal in ``storage.py``.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable

from storage_connection import StorageError

SCHEMA_VERSION = 9

PHASES_TASK = ("selection", "code", "repair", "ci", "merge", "postmerge")
PHASES_RELEASE = ("create", "prepare", "qualify", "approval", "publish", "verify")
EXECUTION_STATUS = ("starting", "running", "resuming", "adopted-active", "settled", "stopped", "unstarted")
QUOTA_PROBE_PHASES = ("observe", "pending-submit", "retry-wait", "technical-wait", "idle")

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

# Schema 7 (issue #129): the Golden Standard upgrade Issue of a project and the version it targets. Separate from the
# ``bootstrap_*`` proof, which stays valid across standard versions.
_SCHEMA_V7 = """
ALTER TABLE project_runtime ADD COLUMN standard_issue INTEGER;
ALTER TABLE project_runtime ADD COLUMN standard_target INTEGER;
"""

# Schema 8 (issue #306): a model block retired because the effective configuration no longer requires it. The retired
# generation is kept apart from ``cleared``: a retirement is not a probe success and never marks the model as tested.
# The reason literal is frozen here; ai_quota.RETIRED_REASON must match it.
_SCHEMA_V8 = """
ALTER TABLE quota_models ADD COLUMN retired_generation INTEGER CHECK (retired_generation IS NULL OR retired_generation >= 0);
ALTER TABLE quota_models ADD COLUMN retired_reason TEXT CHECK (retired_reason IS NULL OR
  retired_reason = 'required-models-excluded');
ALTER TABLE quota_models ADD COLUMN retired_at REAL;
"""

# Schema 9 (issue #349): the owned task's progress checkpoint, kept across polls and restarts. ``progress_since`` is when
# the last NEW mark was seen (or the window restarted), ``progress_history`` a bounded JSON list of seen marks (a stall
# hand-off sets it, which is how restore tells a stall-parked row from an imported one), and ``progress_stalls`` the count
# of consecutive stalled windows. All nullable: no existing row changes.
_SCHEMA_V9 = """
ALTER TABLE tasks ADD COLUMN progress_since REAL;
ALTER TABLE tasks ADD COLUMN progress_history TEXT;
ALTER TABLE tasks ADD COLUMN progress_stalls INTEGER CHECK (progress_stalls IS NULL OR progress_stalls >= 0);
"""

# Ordered migrations. Each entry runs in one transaction with its user_version bump.
MIGRATIONS = [(1, _SCHEMA_V1), (2, _SCHEMA_V2), (3, _SCHEMA_V3), (4, _SCHEMA_V4), (5, _SCHEMA_V5), (6, _SCHEMA_V6),
              (7, _SCHEMA_V7), (8, _SCHEMA_V8), (9, _SCHEMA_V9)]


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


def migrate(conn: sqlite3.Connection, *, schema_one_work: Callable[[sqlite3.Connection], None] | None = None) -> None:
    """Apply pending migrations, each in its own BEGIN IMMEDIATE transaction.

    The exception is an upgrade from schema 1 given ``schema_one_work``: every pending migration and that callback run in
    one transaction, so the callback's writes (the one-time OMO role import, issue #333) commit with the upgrade or not at
    all. A failure anywhere leaves the database at schema 1, exactly as it was before the start.
    """
    version = user_version(conn)
    if version > max(number for number, _ in MIGRATIONS):
        raise StorageError(f"database schema {version} is newer than this release")
    pending = [(number, sql) for number, sql in MIGRATIONS if number > version]
    one_batch = schema_one_work is not None and version < 2
    batches = [pending] if one_batch and pending else [[step] for step in pending]
    for batch in batches:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for number, sql in batch:
                run_migration(conn, number, sql)
            if schema_one_work is not None and one_batch:
                schema_one_work(conn)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise


def user_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])
