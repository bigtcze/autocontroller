"""Shared SQLite state (issue #95 slice 1): schema constraints, unit-of-work semantics, round trips, crash safety.

Offline and deterministic: temporary directories only, no GitHub, OpenCode or network.
"""
from __future__ import annotations

import os
import signal
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import storage  # noqa: E402

REPO = "example-owner/demo"
CHECKOUT = "/home/example/demo"


def new_db(test: unittest.TestCase) -> Path:
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    path = Path(tmp.name) / storage.DB_NAME
    storage.create_database(path, origin="fresh", now=1.0)
    return path


def seeded_store(test: unittest.TestCase) -> storage.Store:
    path = new_db(test)
    store = storage.Store(path)
    test.addCleanup(store.close)
    with store.write() as tx:
        tx.upsert_project({"name": "demo", "repo": REPO, "checkout": CHECKOUT})
    return store


def _reap(proc: subprocess.Popen) -> None:
    """Kill a child still running and close its pipes (no leaked fds or zombies)."""
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=30)
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            stream.close()


def issue_checkpoint(**extra) -> dict:
    base = {"kind": "issue", "number": 7, "url": "https://github.com/example-owner/demo/issues/7",
            "phase": "code", "started": 1.0}
    base.update(extra)
    return base


class SchemaConstraintTests(unittest.TestCase):
    def setUp(self):
        self.path = new_db(self)
        self.conn = storage.connect(self.path)
        self.addCleanup(self.conn.close)
        self.conn.execute(f"INSERT INTO projects(name, repo, checkout, registered_at) VALUES "
                          f"('a', '{REPO}', '{CHECKOUT}', 0)")
        self.conn.execute("INSERT INTO projects(name, repo, checkout, registered_at) VALUES "
                          "('b', 'example-owner/other', '/home/example/other', 0)")

    def expect_rejected(self, sql: str, args=()):
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(sql, args)

    def test_duplicate_owned_task_is_rejected(self):
        self.conn.execute("INSERT INTO tasks(project_id, kind, number, url, phase, started_at, updated_at) "
                          "VALUES (1, 'issue', 1, 'u', 'code', 0, 0)")
        self.expect_rejected("INSERT INTO tasks(project_id, kind, number, url, phase, started_at, updated_at) "
                             "VALUES (1, 'issue', 2, 'u', 'code', 0, 0)")

    def test_second_unreleased_execution_is_rejected(self):
        self.conn.execute("INSERT INTO executions(project_id, purpose, title, status, started_at) "
                          "VALUES (1, 'legacy', 't1', 'starting', 0)")
        self.expect_rejected("INSERT INTO executions(project_id, purpose, title, status, started_at) "
                             "VALUES (1, 'legacy', 't2', 'starting', 0)")

    def test_execution_referencing_another_projects_task_is_rejected(self):
        self.conn.execute("INSERT INTO tasks(project_id, kind, number, url, phase, started_at, updated_at) "
                          "VALUES (2, 'issue', 3, 'u', 'code', 0, 0)")
        self.expect_rejected("INSERT INTO executions(project_id, purpose, task_id, title, status, started_at) "
                             "VALUES (1, 'task', 1, 't', 'starting', 0)")

    def test_invalid_phase_and_kind_are_rejected(self):
        self.expect_rejected("INSERT INTO tasks(project_id, kind, number, url, phase, started_at, updated_at) "
                             "VALUES (1, 'issue', 1, 'u', 'bogus', 0, 0)")
        self.expect_rejected("INSERT INTO tasks(project_id, kind, number, url, phase, started_at, updated_at) "
                             "VALUES (1, 'release', 1, 'u', 'code', 0, 0)")

    def test_duplicate_probe_is_rejected(self):
        self.conn.execute("INSERT INTO quota_probe(id, provider, model, variant, generation, session_id, turn_id, "
                          "due_at, phase) VALUES (1, 'p', 'm', 'v', 1, 's', 't', 0, 'observe')")
        self.expect_rejected("INSERT INTO quota_probe(id, provider, model, variant, generation, session_id, turn_id, "
                             "due_at, phase) VALUES (2, 'p', 'm', 'v', 1, 's', 't', 0, 'observe')")

    def test_duplicate_unfinished_release_is_rejected(self):
        self.conn.execute("INSERT INTO releases(project_id, type, phase, nonce, created_at) "
                          "VALUES (1, 'FEATURE', 'prepare', 'n1', 0)")
        self.expect_rejected("INSERT INTO releases(project_id, type, phase, nonce, created_at) "
                             "VALUES (1, 'FEATURE', 'prepare', 'n2', 0)")

    def test_release_cannot_finish_before_verify(self):
        self.expect_rejected("INSERT INTO releases(project_id, type, phase, nonce, created_at, finished_at) "
                             "VALUES (1, 'FEATURE', 'prepare', 'n', 0, 1)")


class UnitOfWorkTests(unittest.TestCase):
    def test_failed_commit_rolls_back_and_leaves_no_open_transaction(self):
        store = seeded_store(self)
        real = store._conn()

        class FailingCommit:
            """Delegates everything to the real connection, but COMMIT raises once."""

            def __init__(self, inner):
                self._inner = inner
                self.commit_attempts = 0

            def execute(self, sql, *args):
                if sql.strip().upper() == "COMMIT":
                    self.commit_attempts += 1
                    raise sqlite3.OperationalError("injected commit failure")
                return self._inner.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        proxy = FailingCommit(real)
        store._tls.conn = proxy
        with self.assertRaises(sqlite3.OperationalError):
            with store.write() as tx:
                tx.save_checkpoint("demo", issue_checkpoint())
        store._tls.conn = real
        self.assertEqual(proxy.commit_attempts, 1)
        self.assertFalse(real.in_transaction, "connection left mid-transaction after a failed COMMIT")
        self.assertEqual(store.load_checkpoint("demo"), {}, "failed COMMIT must not leave a partial write")
        with store.write() as tx:
            tx.save_checkpoint("demo", issue_checkpoint())
        self.assertEqual(store.load_checkpoint("demo")["number"], 7)

    def test_failed_write_rolls_back_everything(self):
        store = seeded_store(self)
        with self.assertRaises(RuntimeError):
            with store.write() as tx:
                tx.save_checkpoint("demo", issue_checkpoint())
                raise RuntimeError("boom")
        self.assertEqual(store.load_checkpoint("demo"), {})

    def test_read_only_store_refuses_writes(self):
        path = new_db(self)
        store = storage.Store(path, readonly=True)
        self.addCleanup(store.close)
        with self.assertRaises(storage.StorageError):
            with store.write():
                pass

    def test_missing_database_is_refused_not_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(storage.StorageError):
                storage.connect(Path(tmp) / storage.DB_NAME)
            self.assertFalse((Path(tmp) / storage.DB_NAME).exists())

    def test_unknown_schema_version_is_refused(self):
        path = new_db(self)
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA user_version = 99")
        conn.commit()
        conn.close()
        with self.assertRaises(storage.StorageError):
            storage.connect(path)

    def test_database_file_is_private(self):
        path = new_db(self)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class CheckpointTests(unittest.TestCase):
    def test_round_trip_over_every_controller_key(self):
        store = seeded_store(self)
        checkpoint = issue_checkpoint(
            pr_number=12, repairing=True, retry_same_task=True, review_feedback="fb",
            agent_completed_phase="code", ready_sha="a" * 40, merge_commit="b" * 40,
            decision="issue", chosen_issue=7, selection_head="c" * 40, diverged_head="d" * 40,
            review_missing_head="e" * 40, bootstrap_ci_sha="f" * 40, bootstrap_ci_since=2.0,
            bootstrap_main_sha="0" * 40, bootstrap_main_since=3.0, legacy_restored=True,
            legacy_review_resume=False,
            review_evidence={"sha": "a" * 40, "tree": "t" * 40, "session": "ses_1", "root": "r", "outcome": "approve"},
            review_negative_tree="t" * 40, review_negative_session="ses_2",
            review_negative_body="h1", review_negative_seen_body="h2",
            ci_wait_sha="a" * 40, ci_wait_since=4.0, ci_assess_after=5.0, ci_assessing=True,
            ci_wait_findings="2026-12-10T00:00:00Z legacy: legitimate")
        with store.write() as tx:
            tx.save_checkpoint("demo", checkpoint)
        loaded = store.load_checkpoint("demo")
        revision = loaded.pop("revision")
        self.assertEqual(revision, 0)
        self.assertEqual(loaded, checkpoint)

    def test_non_dict_review_evidence_raises_and_writes_nothing(self):
        store = seeded_store(self)
        with self.assertRaises(ValueError):
            with store.write() as tx:
                tx.save_checkpoint("demo", issue_checkpoint(review_evidence="not-a-dict"))
        self.assertEqual(store.load_checkpoint("demo"), {})
        self.assertEqual(store.read().execute("SELECT count(*) FROM tasks").fetchone(), (0,))

    def test_unknown_key_is_rejected(self):
        store = seeded_store(self)
        with self.assertRaises(ValueError):
            with store.write() as tx:
                tx.save_checkpoint("demo", issue_checkpoint(surprise=1))

    def test_keys_the_controller_never_writes_are_rejected_on_save(self):
        """reviewed_sha/reviewed_at/settled_blocker/agent_blocked_reason are read or dropped, never written."""
        store = seeded_store(self)
        for key in ("reviewed_sha", "reviewed_at", "settled_blocker", "agent_blocked_reason"):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    with store.write() as tx:
                        tx.save_checkpoint("demo", issue_checkpoint(**{key: "x"}))
        self.assertEqual(store.load_checkpoint("demo"), {}, "a rejected save must write nothing")

    def test_stale_revision_is_rejected_and_nothing_is_written(self):
        store = seeded_store(self)
        with store.write() as tx:
            loaded_rev = tx.save_checkpoint("demo", issue_checkpoint())
        with store.write() as tx:
            tx.save_checkpoint("demo", issue_checkpoint(phase="ci"), expected_revision=loaded_rev)
        with self.assertRaises(storage.StaleState):
            with store.write() as tx:
                tx.save_checkpoint("demo", issue_checkpoint(phase="merge"), expected_revision=loaded_rev)
        self.assertEqual(store.load_checkpoint("demo")["phase"], "ci")

    def test_replace_without_identity_columns_is_refused(self):
        store = seeded_store(self)
        with store.write() as tx:
            tx.save_checkpoint("demo", issue_checkpoint())
        with self.assertRaises(ValueError):
            with store.write() as tx:
                tx.save_checkpoint("demo", {"phase": "ci", "kind": "issue"}, expected_revision=0)

    def test_latest_finished_checkpoint_is_the_newest_row_of_the_subject_only(self):
        store = seeded_store(self)
        with store.write() as tx:
            tx.save_checkpoint("demo", issue_checkpoint(pr_number=21, ci_wait_sha="a" * 40))
            tx.finish_task("demo", "ci-wait-blocked")
        self.assertEqual(store.load_latest_finished_checkpoint("demo", "issue", 7)["outcome"], "ci-wait-blocked")
        with store.write() as tx:
            tx.save_checkpoint("demo", issue_checkpoint(pr_number=21))
            tx.finish_task("demo", "merged")
        # A later finish with another outcome must hide the older blocked row (no stale seed).
        self.assertEqual(store.load_latest_finished_checkpoint("demo", "issue", 7)["outcome"], "merged")
        self.assertEqual(store.load_latest_finished_checkpoint("demo", "issue", 99), {})

    def test_finish_task_frees_the_owned_slot(self):
        store = seeded_store(self)
        with store.write() as tx:
            tx.save_checkpoint("demo", issue_checkpoint())
        with store.write() as tx:
            tx.finish_task("demo", "merged")
        with store.write() as tx:
            tx.save_checkpoint("demo", issue_checkpoint(number=8, url="u8"))
        self.assertEqual(store.load_checkpoint("demo")["number"], 8)


class StoreReadTests(unittest.TestCase):
    def test_store_reads_return_controller_shapes(self):
        store = seeded_store(self)
        with store.write() as tx:
            tx.save_checkpoint("demo", issue_checkpoint())
        with store.write() as tx:
            tx.set_recovery("demo", {"task": "issue:7", "phase": "code",
                                     "evidence": {"head": "a", "status": "x"}, "count": 1})
        self.assertEqual(store.load_recovery("demo"),
                         {"task": "issue:7", "phase": "code", "evidence": {"head": "a", "status": "x"}, "count": 1})
        with store.write() as tx:
            tx.insert_execution("demo", {"purpose": "task", "task_id": 1, "title": "t1", "status": "running", "pid": 4})
        execution = store.load_execution("demo")
        self.assertEqual((execution["title"], execution["status"], execution["pid"]), ("t1", "running", 4))
        with store.write() as tx:
            tx.set_notice("demo", "k", "msg", at=2.0)
        self.assertEqual(store.load_notices("demo"), {"k": {"message": "msg", "at": 2.0}})
        with store.write() as tx:
            tx.set_backoff("demo", failures=1, until=3.0, reason="r")
        self.assertEqual(store.load_backoff("demo"), {"failures": 1, "until": 3.0, "reason": "r"})
        with store.write() as tx:
            tx.set_runtime("demo", {"bootstrap_issue": 5})
        self.assertEqual(store.load_runtime("demo")["bootstrap_issue"], 5)
        with store.write() as tx:
            tx.set_cache("demo", "facts", {"a": 1}, at=1.0)
        self.assertEqual(store.load_cache("demo", "facts"), {"a": 1})
        grant = {"token": "t", "repo": REPO, "kind": "issue", "number": 7, "used": 0, "queries": ["q"],
                 "returned": [], "records": 0, "feedback": 0}
        with store.write() as tx:
            tx.set_memory_grant("demo", grant)
        self.assertEqual(store.load_memory_grant("demo"), grant)

    def test_store_quota_and_budget_reads_need_no_write_transaction(self):
        store = seeded_store(self)
        with store.write() as tx:
            tx.save_budget({"resources": {}, "cooldowns": {}, "failures": {}, "counters": {}})
        self.assertEqual(store.load_budget(), {"resources": {}, "cooldowns": {}, "failures": {}, "counters": {}})
        self.assertEqual(store.load_quota()["schema"], 1)


class RetryAndRuntimeTests(unittest.TestCase):
    def test_retry_set_get_clear(self):
        store = seeded_store(self)
        with store.write() as tx:
            tx.set_retry("demo", "issue", 7, failures=2, until=9.0, reason="x", hold_settled=True)
        self.assertEqual(store.load_retries("demo"), {"issue:7": {"failures": 2, "until": 9.0, "reason": "x",
                                                                 "hold_settled": True, "deferred": False}})
        with store.write() as tx:
            tx.set_retry("demo", "issue", 7, failures=1, until=99.0, reason="deferred: vendor", deferred=True)
        self.assertEqual(store.load_retries("demo")["issue:7"]["deferred"], True)
        with store.write() as tx:
            tx.set_retry("demo", "issue", 7, failures=2, until=9.0, reason="x")  # an ordinary retry resets it
        self.assertEqual(store.load_retries("demo")["issue:7"]["deferred"], False)
        with store.write() as tx:
            tx.clear_retry("demo", "issue", 7)
        self.assertEqual(store.load_retries("demo"), {})

    def test_unknown_execution_field_is_rejected(self):
        store = seeded_store(self)
        with self.assertRaises(ValueError):
            with store.write() as tx:
                tx.insert_execution("demo", {"purpose": "legacy", "title": "t", "status": "starting",
                                             "bogus": 1})


class CoordinatorTests(unittest.TestCase):
    def coord(self, **overrides) -> dict:
        base = {"type": "FEATURE", "phase": "approval", "number": 1, "nonce": "n", "baseline": "v1.0.0",
                "candidate": "aaa", "tag": None,
                "qualification": {"sha": "aaa", "run_id": 9, "dispatched_at": 5.0},
                "request": {"id": 3, "created_at": 6.0, "tag": "v1.1.0", "sha": "aaa"}, "request_nonce": "rn",
                "attribution_refused": {"baseline": "v1.0.0", "candidate": "aaa", "unattributed": ["x"],
                                        "verified_main": "aaa"}}
        base.update(overrides)
        return base

    def test_candidate_change_clears_dependent_evidence_in_the_same_transaction(self):
        store = seeded_store(self)
        with store.write() as tx:
            tx.save_release("demo", self.coord(), scope=[10, 11])
        with store.write() as tx:
            tx.save_release("demo", self.coord(candidate="bbb"))
        release = store.load_release("demo")
        self.assertEqual(release["candidate"], "bbb")
        self.assertEqual(release["qualification"], {"sha": None, "run_id": None, "dispatched_at": None})
        self.assertIsNone(release["request"], "the request is cleared, as reset_coordinator clears it")
        self.assertNotIn("attribution_refused", release)

    def test_minimal_coordinator_round_trips_unchanged_with_absent_keys_absent(self):
        """Absent keys stay absent: code tests ``"x" in coord`` and compares exact dicts."""
        store = seeded_store(self)
        minimal = {"type": "MAINTENANCE", "phase": "prepare", "number": None, "nonce": "n",
                   "baseline": "v1.0.0", "candidate": "aaa", "tag": None, "version_scope": [],
                   "qualification": {"sha": None, "run_id": None, "dispatched_at": None}, "request": None}
        with store.write() as tx:
            tx.save_release("demo", minimal)
        back = store.load_release("demo")
        self.assertEqual({k: v for k, v in back.items() if k != "revision"}, minimal)
        for key in ("notes", "notes_reconciled", "attribution_refused", "request_nonce"):
            self.assertNotIn(key, back, f"{key} was never set, so it must stay absent")

    def test_version_scope_round_trips_so_the_version_cache_can_match(self):
        """The stored release scope (every release PR) round-trips sorted, so the notes freshness check can compare it."""
        store = seeded_store(self)
        with store.write() as tx:
            tx.save_release("demo", self.coord(version_scope=[12, 10]))
        self.assertEqual(store.load_release("demo")["version_scope"], [10, 12])

    def test_request_created_at_round_trips_verbatim_as_github_text(self):
        store = seeded_store(self)
        stamp = "2026-12-09T10:15:30Z"
        with store.write() as tx:
            tx.save_release("demo", self.coord(request={"id": 3, "created_at": stamp, "tag": "v1.1.0", "sha": "aaa"}))
        self.assertEqual(store.load_release("demo")["request"]["created_at"], stamp)

    def test_refusal_naming_new_candidate_survives_the_move(self):
        store = seeded_store(self)
        with store.write() as tx:
            tx.save_release("demo", self.coord())
        refusal = {"baseline": "v1.0.0", "candidate": "ccc", "unattributed": [], "verified_main": "ccc"}
        with store.write() as tx:
            tx.save_release("demo", self.coord(candidate="ccc", attribution_refused=refusal))
        self.assertEqual(store.load_release("demo")["attribution_refused"]["candidate"], "ccc")

    def test_refusal_kept_by_verified_main_survives_a_move_in_one_save(self):
        """reset_coordinator(candidate=main, keep_refusal=True) moves the candidate to verified_main and stores both
        in one save. The refusal must survive that single save, not only one naming the candidate.

        Mutation check: comparing keep_refusal to refusal["candidate"] alone drops the refusal here.
        """
        store = seeded_store(self)
        with store.write() as tx:
            tx.save_release("demo", self.coord())
        refusal = {"baseline": "v1.0.0", "candidate": "aaa", "unattributed": ["x"], "verified_main": "ddd"}
        with store.write() as tx:
            tx.save_release("demo", self.coord(candidate="ddd", attribution_refused=refusal))
        kept = store.load_release("demo")["attribution_refused"]
        self.assertEqual(kept["verified_main"], "ddd")
        self.assertEqual(kept["candidate"], "aaa")

    def test_stale_release_revision_is_rejected(self):
        store = seeded_store(self)
        with store.write() as tx:
            rev = tx.save_release("demo", self.coord())
        with store.write() as tx:
            tx.save_release("demo", self.coord(phase="publish"), expected_revision=rev)
        with self.assertRaises(storage.StaleState):
            with store.write() as tx:
                tx.save_release("demo", self.coord(phase="verify"), expected_revision=rev)


class SyncProjectsTests(unittest.TestCase):
    """sync_projects skips disabled entries: no directory is needed and no active row is renamed for them."""

    def setUp(self):
        self.db = new_db(self)
        self.store = storage.Store(self.db)
        self.addCleanup(self.store.close)
        self.checkout = str(Path(self.db.parent) / 'checkout')

    def sync(self, projects):
        with self.store.write() as tx:
            return storage.sync_projects(tx, {"projects": projects})

    def names(self):
        return sorted((p["name"], p["repo"]) for p in self.store.load_projects() if p["removed_at"] is None)

    def test_disabled_entry_without_a_directory_does_not_raise_and_registers_nothing(self):
        # Without the skip this raises KeyError on entry["directory"].
        count = self.sync([{"name": "off", "repo": "org/off", "enabled": False}])
        self.assertEqual(count, 0)
        self.assertEqual(self.names(), [])

    def test_disabled_entry_sharing_a_repo_with_an_enabled_one_does_not_rename_it(self):
        self.sync([{"name": "alpha", "repo": "org/shared", "directory": self.checkout}])
        self.sync([{"name": "beta", "repo": "org/shared", "directory": self.checkout, "enabled": False}])
        self.assertEqual(self.names(), [("alpha", "org/shared")],
                         "a disabled entry must not rename the enabled row that shares its repo")

    def test_enabled_entry_still_renames_by_repo(self):
        """The rename path is unchanged for enabled entries (regression guard for the skip)."""
        self.sync([{"name": "old", "repo": "org/moved", "directory": self.checkout}])
        self.sync([{"name": "new", "repo": "org/moved", "directory": self.checkout}])
        self.assertEqual(self.names(), [("new", "org/moved")])


class RoundTripTests(unittest.TestCase):
    def test_quota_state_round_trips_exactly(self):
        store = seeded_store(self)
        state = {"schema": 1,
                 "models": {'["p","m","v"]': {"generation": 2, "cleared": 1, "pending_sources": ["src-a"]}},
                 "sources": {"src-a": {"attempt": "att1", "identities": {"id1": ["p", "m", "v"], "id2": None},
                                       "malformed": ["id2"]},
                             "rep-b": {"reports": [{"model": ["p", "m", "v"], "terminal_id": "t1"}],
                                       "seen": ["fp1"]}},
                 "unresolved": {"src-a": ["id2"]},
                 "probe": {"model": ["p", "m", "v"], "generation": 2, "session_id": "s1", "turn_id": "t1",
                           "due_at": 3.0, "phase": "observe", "submit_intent": 0, "failures": 2},
                 "legacy_blocked": False}
        with store.write() as tx:
            tx.save_quota(state)
        with store.write() as tx:
            self.assertEqual(tx.load_quota(), state)

    def test_loaded_quota_passes_the_public_validator(self):
        """The loaded dict must be accepted by ai_quota.validate_state as-is (not only equal to the input)."""
        import ai_quota
        store = seeded_store(self)
        state = {"schema": 1,
                 "models": {'["p","m","v"]': {"generation": 2, "cleared": 1, "pending_sources": ["src-a"]}},
                 "sources": {"src-a": {"attempt": "att1", "identities": {"id1": ["p", "m", "v"], "id2": None},
                                       "malformed": ["id2"]}},
                 "unresolved": {"src-a": ["id2"]},
                 "probe": {"model": ["p", "m", "v"], "generation": 2, "session_id": "s1", "turn_id": "t1",
                           "due_at": 3.0, "phase": "observe", "submit_intent": 0, "failures": 2},
                 "legacy_blocked": False}
        with store.write() as tx:
            tx.save_quota(state)
        loaded = store.load_quota()
        validated = ai_quota.validate_state(loaded, legacy_ok=False)
        self.assertEqual(validated, loaded)
        self.assertEqual(loaded, state)

    def test_loaded_legacy_quota_passes_the_public_validator(self):
        import ai_quota
        store = seeded_store(self)
        state = {"schema": 1, "models": {'["p","m","v"]': {"generation": 2, "cleared": 1, "pending_sources": []}},
                 "sources": {"src-a": {"attempt": "att1", "identities": {"id1": ["p", "m", "v"]}, "malformed": []}},
                 "unresolved": {}, "probe": None,
                 "legacy_blocked": True, "legacy": {"until": 5.0, "failures": 2, "recorded_at": 4.0}}
        with store.write() as tx:
            tx.save_quota(state)
        loaded = store.load_quota()
        self.assertEqual(ai_quota.validate_state(loaded, legacy_ok=False), loaded)
        self.assertTrue(ai_quota.is_blocked(loaded))

    def test_legacy_quota_round_trips_and_second_save_replaces(self):
        store = seeded_store(self)
        # The controller always stores pending_sources (empty for a non-pending record), so the fixture does too.
        state = {"schema": 1, "models": {'["p","m","v"]': {"generation": 2, "cleared": 1, "pending_sources": []}},
                 "sources": {"src-a": {"attempt": "att1", "identities": {"id1": ["p", "m", "v"]}, "malformed": []}},
                 "unresolved": {}, "probe": None,
                 "legacy_blocked": True, "legacy": {"until": 5.0, "failures": 2, "recorded_at": 4.0}}
        with store.write() as tx:
            tx.save_quota(state)
        with store.write() as tx:
            tx.save_quota(state)
        with store.write() as tx:
            self.assertEqual(tx.load_quota(), state)

    def test_quota_legacy_flag_must_match_record(self):
        store = seeded_store(self)
        with self.assertRaises(ValueError):
            with store.write() as tx:
                tx.save_quota({"schema": 1, "models": {}, "sources": {}, "unresolved": {}, "probe": None,
                               "legacy_blocked": False, "legacy": {"until": 1, "failures": 0, "recorded_at": 0}})

    def test_github_budget_snapshot_round_trips_exactly(self):
        store = seeded_store(self)
        snapshot = {"resources": {"core": {"limit": 5000, "remaining": 4000, "reset": 9.0, "observed_at": 8.0}},
                    "cooldowns": {"search": {"until": 10.0, "reason": "secondary"}},
                    "failures": {"core": 2},
                    "counters": {"demo": {"11": {"cli": 1, "http": 2, "no_headers": 0, "points": 3}}}}
        with store.write() as tx:
            tx.save_budget(snapshot)
        with store.write() as tx:
            self.assertEqual(tx.load_budget(), snapshot)

    def test_github_budget_saved_at_round_trips_and_is_optional(self):
        store = seeded_store(self)
        with store.write() as tx:
            tx.save_budget({"resources": {}, "cooldowns": {}, "failures": {}, "counters": {}, "saved_at": 1234.5})
        self.assertEqual(store.load_budget()["saved_at"], 1234.5)
        with store.write() as tx:
            tx.save_budget({"resources": {}, "cooldowns": {}, "failures": {}, "counters": {}})
        self.assertNotIn("saved_at", store.load_budget())

    def test_invalid_budget_snapshot_leaves_previous_rows(self):
        store = seeded_store(self)
        good = {"resources": {"core": {"limit": 5000, "remaining": 4000, "reset": 9.0, "observed_at": 8.0}},
                "cooldowns": {}, "failures": {}, "counters": {}}
        bad = {"resources": {"core": {"limit": 5000, "remaining": 1, "reset": 9.0, "observed_at": 8.0},
                             "search": {"limit": 30}},  # second entry lacks remaining and observed_at
               "cooldowns": {}, "failures": {}, "counters": {}}
        with store.write() as tx:
            tx.save_budget(good)
        with store.write() as tx:
            with self.assertRaises(ValueError):
                tx.save_budget(bad)
            # The import caller catches this and still commits, so the rows must be untouched.
        with store.write() as tx:
            self.assertEqual(tx.load_budget(), good)

    def test_memory_counters_accumulate(self):
        store = seeded_store(self)
        with store.write() as tx:
            tx.add_memory_counters({"queries": 2})
        with store.write() as tx:
            tx.add_memory_counters({"queries": 3, "records": 1})
        self.assertEqual(store.load_memory_counters(), {"queries": 5, "records": 1})

    def test_memory_grant_round_trips(self):
        store = seeded_store(self)
        grant = {"token": "tok", "repo": REPO, "kind": "issue", "number": 7, "used": 1,
                 "queries": ["q"], "returned": ["r"], "records": 2, "feedback": 0}
        with store.write() as tx:
            tx.set_memory_grant("demo", grant)
        self.assertEqual(store.read().execute("SELECT token, used FROM memory_grants").fetchone(), ("tok", 1))


class ConcurrencyTests(unittest.TestCase):
    INCREMENTS = 25

    def read_modify_write(self, store: storage.Store) -> None:
        with store.write() as tx:
            (value,) = tx.conn.execute("SELECT value FROM memory_counters WHERE name = 'rmw'").fetchone() or (0,)
            time.sleep(0)  # widen the window a lost update would need
            tx.conn.execute("INSERT INTO memory_counters(name, value) VALUES ('rmw', ?) "
                            "ON CONFLICT(name) DO UPDATE SET value = excluded.value", (value + 1,))

    def test_negative_control_deferred_begin_loses_updates(self):
        """Without BEGIN IMMEDIATE the same read-modify-write workload does not reach the expected total.

        This shows the workload is a real race, so the positive threads test is meaningful. Deterministic
        enough: the assertion is that the broken variant is short of the total, which holds for any schedule
        that interleaves at all; the total is only ever asserted for the unit of work.
        """
        store = seeded_store(self)
        with store.write() as tx:
            tx.conn.execute("INSERT INTO memory_counters(name, value) VALUES ('rmw', 0)")
        errors = []
        path = store.path

        def deferred_worker():
            conn = sqlite3.connect(path, isolation_level=None, timeout=0.5)  # used and closed on this thread only
            try:
                for _ in range(self.INCREMENTS):
                    conn.execute("BEGIN")  # deferred: the read takes a shared lock, the write upgrades later
                    (value,) = conn.execute("SELECT value FROM memory_counters WHERE name = 'rmw'").fetchone()
                    time.sleep(0)
                    conn.execute("UPDATE memory_counters SET value = ? WHERE name = 'rmw'", (value + 1,))
                    conn.execute("COMMIT")
            except sqlite3.Error as exc:
                errors.append((getattr(exc, "sqlite_errorcode", None), str(exc)))
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            finally:
                conn.close()

        threads = [threading.Thread(target=deferred_worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        total = store.load_memory_counters()["rmw"]
        busy = [code for code, _ in errors if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)]
        # The control must show the race: lost updates (total short of N) or a BUSY/LOCKED error, nothing else.
        self.assertTrue(total < 4 * self.INCREMENTS or busy,
                        f"deferred control unexpectedly safe: total={total}, errors={errors}")

    def test_threads_do_not_lose_updates(self):
        store = seeded_store(self)
        errors = []

        def worker():
            try:
                for _ in range(self.INCREMENTS):
                    self.read_modify_write(store)
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(errors, [])
        self.assertEqual(store.load_memory_counters()["rmw"], 4 * self.INCREMENTS)

    def test_subprocesses_do_not_lose_updates(self):
        store = seeded_store(self)
        script = (
            "import sys, time; sys.path.insert(0, sys.argv[1]); import storage\n"
            "store = storage.Store(sys.argv[2])\n"
            "for _ in range(int(sys.argv[3])):\n"
            "    with store.write() as tx:\n"
            "        (value,) = tx.conn.execute(\"SELECT value FROM memory_counters WHERE name = 'rmw'\").fetchone() or (0,)\n"
            "        time.sleep(0)\n"
            "        tx.conn.execute(\"INSERT INTO memory_counters(name, value) VALUES ('rmw', ?) \"\n"
            "                        \"ON CONFLICT(name) DO UPDATE SET value = excluded.value\", (value + 1,))\n"
            "store.close()\n")
        procs = [subprocess.Popen([sys.executable, "-c", script, str(ROOT), str(store.path),
                                   str(self.INCREMENTS)], stderr=subprocess.PIPE)
                 for _ in range(2)]
        # The parent also increments while the children run, so the total covers three writers.
        for _ in range(self.INCREMENTS):
            self.read_modify_write(store)
        for proc in procs:
            self.addCleanup(_reap, proc)
            _, err = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, err.decode(errors="replace"))
        self.assertEqual(store.load_memory_counters()["rmw"], 3 * self.INCREMENTS)


class CrashTests(unittest.TestCase):
    def test_kill_inside_open_write_then_reopen_leaves_no_partial_row(self):
        path = new_db(self)
        script = (
            "import sys, time; sys.path.insert(0, sys.argv[1]); import storage\n"
            "store = storage.Store(sys.argv[2])\n"
            "with store.write() as tx:\n"
            "    tx.upsert_project({'name': 'ghost', 'repo': 'example-owner/ghost', 'checkout': '/home/example/ghost'})\n"
            "    print('inside', flush=True)\n"
            "    time.sleep(60)\n")
        proc = subprocess.Popen([sys.executable, "-c", script, str(ROOT), str(path)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(_reap, proc)
        self.assertEqual(proc.stdout.readline().strip(), b"inside")
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=30)

        store = storage.Store(path)
        self.addCleanup(store.close)
        self.assertEqual(store.read().execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(store.load_projects(), [])
        with store.write() as tx:
            tx.upsert_project({"name": "demo", "repo": REPO, "checkout": CHECKOUT})
        self.assertEqual([p["name"] for p in store.load_projects()], ["demo"])


class PruneTests(unittest.TestCase):
    def test_prune_removes_finished_work_and_keeps_unfinished(self):
        store = seeded_store(self)
        with store.write() as tx:
            tx.save_checkpoint("demo", issue_checkpoint())
        with store.write() as tx:
            tx.finish_task("demo", "merged")
        with store.write() as tx:
            tx.save_checkpoint("demo", issue_checkpoint(number=8, url="u8"))
        with store.write() as tx:
            tx.save_release("demo", {"type": "FEATURE", "phase": "verify", "nonce": "n", "baseline": "v1",
                                     "candidate": "a", "tag": "v2"})
        with store.write() as tx:
            tx.finish_release("demo")
        with store.write() as tx:
            counts = tx.prune_finished(older_than=time.time() + 60)
        self.assertEqual(counts["tasks"], 1)
        self.assertEqual(counts["releases"], 1)
        rows = store.read().execute("SELECT number, finished_at IS NULL FROM tasks").fetchall()
        self.assertEqual(rows, [(8, 1)])


def drop_schema_seven(conn):
    """The project_runtime shape of a database created before schema 7 (and the quota_models shape before schema 8)."""
    conn.execute("ALTER TABLE project_runtime DROP COLUMN standard_issue")
    conn.execute("ALTER TABLE project_runtime DROP COLUMN standard_target")
    drop_schema_eight(conn)


def drop_schema_eight(conn):
    """The quota_models shape of a database created before schema 8 (issue #306 retirement columns)."""
    for column in ("retired_generation", "retired_reason", "retired_at"):
        conn.execute(f"ALTER TABLE quota_models DROP COLUMN {column}")
    drop_schema_nine(conn)


def drop_schema_nine(conn):
    """The tasks progress columns of a database created before schema 9 (issue #349)."""
    for column in ("progress_mark", "progress_since", "progress_history", "progress_stalls"):
        conn.execute(f"ALTER TABLE tasks DROP COLUMN {column}")


class RoleModelTests(unittest.TestCase):
    def _schema_one_db(self) -> Path:
        path = new_db(self)
        conn = sqlite3.connect(path)
        conn.execute("DROP TABLE model_catalog")  # schema 4 tables: a database created before schema 2
        conn.execute("DROP TABLE model_aliases")
        conn.execute("DROP TABLE role_models")
        conn.execute("ALTER TABLE retries DROP COLUMN deferred")  # a database created before schema 3
        conn.execute("ALTER TABLE quota_probe DROP COLUMN failures")  # a database created before schema 5
        conn.execute("ALTER TABLE tasks DROP COLUMN selection_snapshot")  # a database created before schema 6
        conn.execute("DROP TABLE issue_blockers")  # a database created before schema 6
        drop_schema_seven(conn)
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
        conn.close()
        return path

    def test_fresh_database_has_the_role_table_and_reads_empty(self):
        path = new_db(self)
        self.assertEqual(storage.user_version(storage.connect(path, readonly=True)), storage.SCHEMA_VERSION)
        self.assertEqual(storage.read_role_models(path), {})

    def test_schema_one_database_reads_empty_and_is_not_modified_by_a_read(self):
        path = self._schema_one_db()
        self.assertEqual(storage.read_role_models(path), {})
        conn = sqlite3.connect(path)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
        conn.close()

    def test_missing_database_reads_empty_and_is_not_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / storage.DB_NAME
            self.assertEqual(storage.read_role_models(path), {})
            self.assertFalse(path.exists())

    def test_set_and_clear_round_trip_through_a_transaction(self):
        path = new_db(self)
        store = storage.Store(path)
        self.addCleanup(store.close)
        with store.write() as tx:
            tx.set_role_model("oracle", "openai/gpt-5", "high")
            tx.set_role_model("fixer", "openai/gpt-5-mini")
        self.assertEqual(storage.read_role_models(path), {
            "oracle": {"model": "openai/gpt-5", "variant": "high"},
            "fixer": {"model": "openai/gpt-5-mini", "variant": None},
        })
        with store.write() as tx:
            tx.set_role_model("oracle", None)
        self.assertNotIn("oracle", storage.read_role_models(path))

    def test_invalid_role_model_and_variant_are_refused(self):
        path = new_db(self)
        store = storage.Store(path)
        self.addCleanup(store.close)
        for role, model, variant in (("general", "openai/gpt-5", None), ("fixer", "gpt-5", None),
                                     ("fixer", "a/b", "x" * 33), ("fixer", "a/b", "bad variant")):
            with self.subTest(role=role, model=model, variant=variant):
                with self.assertRaises(ValueError):
                    with store.write() as tx:
                        tx.set_role_model(role, model, variant)
        self.assertEqual(storage.read_role_models(path), {})

    def test_activation_path_upgrades_schema_one_in_place_and_keeps_data(self):
        path = self._schema_one_db()
        conn = sqlite3.connect(path)
        conn.execute("UPDATE meta SET origin = 'fresh' WHERE id = 1")
        conn.commit()
        conn.close()
        self.assertEqual(storage.migrate_existing(path), 1, "the upgrade reports the schema it started from")
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], storage.SCHEMA_VERSION)
        self.assertEqual(conn.execute("SELECT origin FROM meta").fetchone()[0], "fresh")
        self.assertEqual(storage.read_role_models(path), {})
        self.assertEqual(storage.migrate_existing(path), storage.SCHEMA_VERSION, "a current database is not upgraded again")

    def test_schema_two_database_upgrades_in_place_and_keeps_retries_as_not_deferred(self):
        path = new_db(self)
        store = storage.Store(path)
        self.addCleanup(store.close)
        with store.write() as tx:
            tx.upsert_project({"name": "demo", "repo": REPO, "checkout": CHECKOUT})
            tx.set_retry("demo", "issue", 7, failures=3, until=42.0, reason="old")
        store.close()
        conn = sqlite3.connect(path)
        conn.execute("DROP TABLE model_catalog")
        conn.execute("DROP TABLE model_aliases")
        conn.execute("ALTER TABLE retries DROP COLUMN deferred")
        conn.execute("ALTER TABLE quota_probe DROP COLUMN failures")  # a database created before schema 5
        conn.execute("ALTER TABLE tasks DROP COLUMN selection_snapshot")  # a database created before schema 6
        conn.execute("DROP TABLE issue_blockers")  # a database created before schema 6
        drop_schema_seven(conn)
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
        conn.close()
        self.assertEqual(storage.migrate_existing(path), 2)
        store = storage.Store(path, readonly=True)
        self.addCleanup(store.close)
        self.assertEqual(store.load_retries("demo"), {"issue:7": {"failures": 3, "until": 42.0, "reason": "old",
                                                                  "hold_settled": False, "deferred": False}})

    def test_schema_three_database_upgrades_to_the_catalog_and_keeps_role_rows(self):
        # Issue #122: schema 4 adds the model catalog and alias tables; an existing role row survives the upgrade.
        path = new_db(self)
        store = storage.Store(path)
        self.addCleanup(store.close)
        with store.write() as tx:
            tx.set_role_model("oracle", "openai/gpt-5", "high")
        store.close()
        conn = sqlite3.connect(path)
        conn.execute("DROP TABLE model_catalog")
        conn.execute("DROP TABLE model_aliases")
        conn.execute("ALTER TABLE quota_probe DROP COLUMN failures")  # a database created before schema 5
        conn.execute("ALTER TABLE tasks DROP COLUMN selection_snapshot")  # a database created before schema 6
        conn.execute("DROP TABLE issue_blockers")  # a database created before schema 6
        drop_schema_seven(conn)
        conn.execute("PRAGMA user_version = 3")
        conn.commit()
        conn.close()
        self.assertEqual(storage.migrate_existing(path), 3)
        self.assertEqual(storage.read_role_models(path), {"oracle": {"model": "openai/gpt-5", "variant": "high"}})
        self.assertEqual(storage.read_model_catalog(path), {})
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], storage.SCHEMA_VERSION)

    def test_schema_four_database_upgrades_and_keeps_the_probe_row_with_zero_failures(self):
        path = new_db(self)
        store = storage.Store(path)
        self.addCleanup(store.close)
        with store.write() as tx:
            tx.save_quota({"schema": 1, "models": {'["p","m","v"]': {"generation": 2, "cleared": 1,
                                                                     "pending_sources": ["src-a"]}},
                           "sources": {}, "unresolved": {},
                           "probe": {"model": ["p", "m", "v"], "generation": 2, "session_id": "s1",
                                     "turn_id": "t1", "due_at": 3.0, "phase": "retry-wait",
                                     "submit_intent": 0, "failures": 2},
                           "legacy_blocked": False})
        store.close()
        conn = sqlite3.connect(path)
        conn.execute("ALTER TABLE quota_probe DROP COLUMN failures")  # the schema 4 shape
        conn.execute("ALTER TABLE tasks DROP COLUMN selection_snapshot")  # a database created before schema 6
        conn.execute("DROP TABLE issue_blockers")  # a database created before schema 6
        drop_schema_seven(conn)
        conn.execute("PRAGMA user_version = 4")
        conn.commit()
        conn.close()
        # A read-only open of the unmigrated schema 4 database reads the probe with zero failures.
        readonly = storage.Store(path, readonly=True)
        self.addCleanup(readonly.close)
        self.assertEqual(readonly.load_quota()["probe"]["failures"], 0)
        readonly.close()
        self.assertEqual(storage.migrate_existing(path), 4)
        store = storage.Store(path, readonly=True)
        self.addCleanup(store.close)
        probe = store.load_quota()["probe"]
        self.assertEqual((probe["session_id"], probe["turn_id"], probe["due_at"], probe["phase"]),
                         ("s1", "t1", 3.0, "retry-wait"))
        self.assertEqual(probe["failures"], 0)

    def test_schema_seven_database_upgrades_and_keeps_pending_and_cleared_models(self):
        # Issue #306: schema 8 adds the retirement columns; a v7 pending block and a cleared one survive unchanged.
        path = new_db(self)
        store = storage.Store(path)
        self.addCleanup(store.close)
        pending = ["provider", "model-a", "default"]
        cleared = ["provider", "model-b", "default"]
        KEY_PENDING = json.dumps(pending, separators=(",", ":"))
        KEY_CLEARED = json.dumps(cleared, separators=(",", ":"))
        with store.write() as tx:
            tx.save_quota({"schema": 1, "models": {
                KEY_PENDING: {"generation": 2, "cleared": 1, "pending_sources": ["project:alpha"]},
                KEY_CLEARED: {"generation": 1, "cleared": 1, "pending_sources": []}},
                "sources": {}, "unresolved": {}, "probe": None, "legacy_blocked": False})
        store.close()
        conn = sqlite3.connect(path)
        drop_schema_eight(conn)
        conn.execute("PRAGMA user_version = 7")
        conn.commit()
        conn.close()
        # Read-only on v7 (no retirement columns) reads every row as never retired.
        readonly = storage.Store(path, readonly=True)
        self.addCleanup(readonly.close)
        self.assertNotIn("retired", readonly.load_quota()["models"][KEY_PENDING])
        readonly.close()
        self.assertEqual(storage.migrate_existing(path), 7)
        upgraded = storage.Store(path, readonly=True)
        self.addCleanup(upgraded.close)
        models = upgraded.load_quota()["models"]
        self.assertEqual(models[KEY_PENDING], {"generation": 2, "cleared": 1,
                                                        "pending_sources": ["project:alpha"]})
        self.assertEqual(models[KEY_CLEARED], {"generation": 1, "cleared": 1, "pending_sources": []})
        self.assertEqual(storage.user_version(sqlite3.connect(path)), storage.SCHEMA_VERSION)

    def test_schema_five_makes_only_an_unsent_observe_probe_idle(self):
        cases = (("observe", 0, "idle", 0.0), ("pending-submit", 1, "pending-submit", 9.0),
                 ("retry-wait", 1, "retry-wait", 9.0), ("technical-wait", 1, "technical-wait", 9.0))
        for phase, intent, expected_phase, expected_due in cases:
            with self.subTest(phase=phase):
                path = new_db(self)
                conn = sqlite3.connect(path)
                conn.execute("ALTER TABLE quota_probe DROP COLUMN failures")  # the schema 4 shape
                conn.execute("ALTER TABLE tasks DROP COLUMN selection_snapshot")  # a database created before schema 6
                conn.execute("DROP TABLE issue_blockers")  # a database created before schema 6
                drop_schema_seven(conn)
                conn.execute("INSERT INTO quota_probe VALUES (1, 'p', 'm', 'v', 1, 's-old', 't-old', 9.0, ?, ?)",
                             (phase, intent))
                conn.execute("PRAGMA user_version = 4")
                conn.commit()
                conn.close()
                self.assertEqual(storage.migrate_existing(path), 4)
                store = storage.Store(path, readonly=True)
                self.addCleanup(store.close)
                probe = store.load_quota()["probe"]
                self.assertEqual((probe["phase"], probe["due_at"], probe["submit_intent"]),
                                 (expected_phase, expected_due, intent))
                self.assertEqual((probe["session_id"], probe["turn_id"], probe["failures"]), ("s-old", "t-old", 0))

    def test_model_catalog_replace_keeps_custom_rows_and_put_delete_track_aliases(self):
        path = new_db(self)
        store = storage.Store(path)
        self.addCleanup(store.close)
        runtime = {("openai", "gpt-5"): {"name": "GPT-5", "variants": ["high"]}}
        custom = {"name": "Local", "variants": []}
        with store.write() as tx:
            tx.replace_model_catalog(runtime)
            tx.put_model("local", "fast", custom)
            tx.put_model("local", "fast-alias", {"name": "Alias"}, alias_of=("openai", "gpt-5"))
        rows = storage.read_model_catalog(path)
        self.assertEqual(set(rows), {("openai", "gpt-5"), ("local", "fast"), ("local", "fast-alias")})
        self.assertIsNotNone(rows[("openai", "gpt-5")]["refreshed_at"])
        self.assertEqual(rows[("local", "fast-alias")]["alias_of"], "openai/gpt-5")
        self.assertIsNone(rows[("local", "fast")]["alias_of"])
        # A refresh replaces every catalog row with its listing and never touches model_aliases: the alias record
        # survives, so the alias still shows its source once its own row is in the listing.
        with store.write() as tx:
            tx.replace_model_catalog({("openai", "gpt-4"): {"name": "GPT-4", "variants": []},
                                      ("local", "fast-alias"): {"name": "Alias"}})
        rows = storage.read_model_catalog(path)
        self.assertEqual(set(rows), {("openai", "gpt-4"), ("local", "fast-alias")})
        self.assertEqual(rows[("local", "fast-alias")]["alias_of"], "openai/gpt-5")
        with store.write() as tx:
            tx.delete_model("local", "fast-alias")
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM model_aliases").fetchone()[0], 0)

    def test_migrate_existing_refuses_a_newer_schema_without_modifying_it(self):
        path = new_db(self)
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA user_version = 99")
        conn.commit()
        conn.close()
        with self.assertRaises(storage.StorageError):
            storage.migrate_existing(path)
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 99)


class BlockerTableTests(unittest.TestCase):
    """Schema 6 (issue #150): the human-input blocker table round-trips, merges partial writes and prunes."""

    def setUp(self):
        self.path = new_db(self)
        store = storage.Store(self.path)
        self.addCleanup(store.close)
        with store.write() as tx:
            tx.upsert_project({"name": "demo", "repo": REPO, "checkout": CHECKOUT})
        self.store = store

    def test_row_round_trips_and_partial_writes_keep_stored_values(self):
        with self.store.write() as tx:
            tx.save_blocker("demo", 80, {"awaiting": 1, "blocker": "conflict", "needed": "input", "nonce": "n1",
                                         "published": None, "facts": "digest", "comment_ids": [], "cursor": 5})
        with self.store.write() as tx:
            tx.save_blocker("demo", 80, {"published": "n1", "comment_ids": [901]})
        row = self.store.load_blockers("demo")[80]
        self.assertEqual(row, {"awaiting": True, "blocker": "conflict", "needed": "input", "nonce": "n1",
                               "published": "n1", "facts": "digest", "comment_ids": [901], "cursor": 5})

    def test_facts_is_never_null_and_the_snapshot_column_exists(self):
        """facts is NOT NULL (empty when there is no snapshot), and tasks.selection_snapshot is a nullable TEXT column."""
        with self.store.write() as tx:
            tx.save_blocker("demo", 81, {"awaiting": 1, "nonce": "n2"})
        self.assertEqual(self.store.load_blockers("demo")[81]["facts"], "")
        conn = sqlite3.connect(self.path)
        self.addCleanup(conn.close)
        cols = {row[1]: (row[2], row[3]) for row in conn.execute("PRAGMA table_info(issue_blockers)")}
        self.assertEqual(cols["facts"], ("TEXT", 1))
        task_cols = {row[1]: (row[2], row[3]) for row in conn.execute("PRAGMA table_info(tasks)")}
        self.assertEqual(task_cols["selection_snapshot"], ("TEXT", 0))
        with self.assertRaises(sqlite3.IntegrityError):
            with self.store.write() as tx:
                tx.conn.execute("UPDATE issue_blockers SET facts = NULL WHERE number = 81")

    def test_prune_keeps_listed_issues_and_empty_keep_clears_the_project(self):
        with self.store.write() as tx:
            tx.save_blocker("demo", 80, {"awaiting": 1, "nonce": "a"})
            tx.save_blocker("demo", 81, {"awaiting": 1, "nonce": "b"})
        with self.store.write() as tx:
            tx.prune_blockers("demo", [81])
        self.assertEqual(sorted(self.store.load_blockers("demo")), [81])
        with self.store.write() as tx:
            tx.prune_blockers("demo", [])
        self.assertEqual(self.store.load_blockers("demo"), {})

    def test_schema_five_database_migrates_to_six_with_an_empty_table(self):
        path = new_db(self)
        conn = sqlite3.connect(path)
        conn.execute("ALTER TABLE tasks DROP COLUMN selection_snapshot")  # a database created before schema 6
        conn.execute("DROP TABLE issue_blockers")  # a database created before schema 6
        drop_schema_seven(conn)
        conn.execute("PRAGMA user_version = 5")
        conn.commit()
        conn.close()
        self.assertEqual(storage.migrate_existing(path), 5)
        task_cols = {row[1] for row in sqlite3.connect(path).execute("PRAGMA table_info(tasks)")}
        self.assertIn("selection_snapshot", task_cols)  # the upgrade adds the snapshot column
        store = storage.Store(path, readonly=True)
        self.addCleanup(store.close)
        self.assertEqual(store.load_blockers("demo"), {})
        self.assertEqual(storage.user_version(sqlite3.connect(path)), storage.SCHEMA_VERSION)

    def test_schema_six_database_upgrades_and_keeps_the_bootstrap_proof(self):
        path = new_db(self)
        store = storage.Store(path)
        self.addCleanup(store.close)
        proof = {"bootstrap_issue": 5, "bootstrap_version": "1", "bootstrap_commit": "b" * 40}
        with store.write() as tx:
            tx.upsert_project({"name": "demo", "repo": REPO, "checkout": CHECKOUT})
            tx.set_runtime("demo", proof)
        store.close()
        conn = sqlite3.connect(path)
        drop_schema_seven(conn)
        conn.execute("PRAGMA user_version = 6")
        conn.commit()
        conn.close()
        self.assertEqual(storage.migrate_existing(path), 6)
        store = storage.Store(path, readonly=True)
        self.addCleanup(store.close)
        runtime = store.load_runtime("demo")
        self.assertEqual({key: runtime[key] for key in proof}, proof)
        self.assertEqual((runtime.get("standard_issue"), runtime.get("standard_target")), (None, None))


if __name__ == "__main__":
    unittest.main()
