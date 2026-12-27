"""Import of v1.0.0 JSON state into the SQLite store (issue #95). Offline; temporary directories only."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import storage  # noqa: E402

REPO = "example-owner/demo"
CHECKOUT = "/home/example/demo"


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")


class ImportSmokeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"
        self.pdir = self.state / "projects" / "demo"
        self.config = {"projects": [{"name": "demo", "repo": REPO, "directory": CHECKOUT,
                                    "project_owner": "example-owner", "project_number": 1, "enabled": True}]}
        self.db = Path(tmp.name) / storage.DB_NAME
        storage.create_database(self.db, origin="v1-json", now=1.0)
        self.store = storage.Store(self.db)
        self.addCleanup(self.store.close)

    def run_import(self) -> dict:
        with self.store.write() as tx:
            return storage.import_projects(self.state, self.config, tx)

    def test_checkpoint_parked_record_and_marker_are_imported(self):
        checkpoint = {"kind": "issue", "number": 7, "url": "https://github.com/example-owner/demo/issues/7",
                      "phase": "code", "started": 1.0, "legacy_restored": False}
        _write(self.pdir / "cycle.json", checkpoint)
        _write(self.pdir / "cycle.pending", {"status": "running", "pid": 4, "session_id": "ses_1",
                                             "started": 2.0})
        # A parked copy for issue 9 while issue 7 is the current checkpoint: restored later, not dropped.
        parked = {"kind": "issue", "number": 9, "url": "https://github.com/example-owner/demo/issues/9",
                  "phase": "code", "started": 3.0, "ready_sha": "abc"}
        _write(self.pdir / "retries.json", {"issue:9": {"failures": 1, "until": 5.0, "reason": "blocked: x",
                                                        "blocked": {"reason": "x"}, "parked": parked}})
        summary = self.run_import()
        self.assertEqual(summary["projects"], 1)
        self.assertEqual(self.store.load_checkpoint("demo")["number"], 7)
        self.assertEqual(self.store.load_execution("demo")["status"], "running")
        self.assertEqual(self.store.load_execution("demo")["purpose"], "task")
        self.assertEqual(self.store.load_retries("demo")["issue:9"]["until"], 0)

    def test_malformed_authoritative_cycle_refuses_with_path(self):
        _write(self.pdir / "cycle.json", "{not json")
        with self.assertRaises(storage.ImportRefused) as ctx:
            self.run_import()
        self.assertIn("cycle.json", ctx.exception.path)

    def issue_checkpoint(self, number: int = 7) -> dict:
        return {"kind": "issue", "number": number, "url": f"https://github.com/{REPO}/issues/{number}",
                "phase": "code", "started": 1.0}

    def test_maintenance_in_release_verify_becomes_a_hold(self):
        _write(self.pdir / "cycle.json", {"kind": "maintenance", "number": 5, "url": "u", "phase": "release-verify",
                                          "started": 1.0})
        self.run_import()
        loaded = self.store.load_checkpoint("demo")
        self.assertEqual(loaded["legacy_hold_reason"], "release-verify")
        self.assertEqual(loaded["phase"], "code")

    def test_orphan_rows_exist_but_are_not_loadable_by_name(self):
        orphan = self.state / "projects" / "gamma"
        _write(orphan / "cycle.json", {"kind": "issue", "number": 3, "url": "u", "phase": "code", "started": 1.0})
        _write(orphan / "cycle.pending", {"status": "running", "started": 2.0, "title": "gamma issue 3"})
        _write(orphan / "retries.json", {"issue:4": {"failures": 1, "until": 0, "reason": "x"}})
        summary = self.run_import()
        self.assertEqual(summary["orphans"], 1)
        self.assertEqual(self.store.load_checkpoint("gamma"), {})
        self.assertEqual(self.store.load_retries("gamma"), {})
        self.assertIsNone(self.store.load_execution("gamma"))
        rows = self.store.read().execute(
            "SELECT COUNT(*) FROM tasks t JOIN projects p ON p.id = t.project_id WHERE p.name = 'gamma'").fetchone()[0]
        self.assertEqual(rows, 1)
        self.assertEqual(self.store.read().execute(
            "SELECT COUNT(*) FROM tasks t JOIN projects p ON p.id = t.project_id "
            "WHERE p.name = 'gamma' AND t.owned = 1").fetchone()[0], 0)

    def test_title_less_cycle_pending_imports_without_a_title(self):
        # A v1.0.0 marker may lack a title: it imports as an absent title, never an invented legacy:<project> one.
        _write(self.pdir / "cycle.json", {"kind": "issue", "number": 7, "url": "u", "phase": "code", "started": 1.0})
        _write(self.pdir / "cycle.pending", {"status": "running", "pid": 4, "session_id": "ses_1", "started": 2.0})
        self.run_import()
        marker = self.store.load_marker("demo")
        self.assertEqual(marker["status"], "running")
        self.assertEqual(marker["session_id"], "ses_1")
        self.assertNotIn("title", marker)
        self.assertNotIn("title", self.store.load_execution("demo"))

    def test_release_verify_hold_loads_and_survives_save(self):
        _write(self.pdir / "cycle.json", {"kind": "issue", "number": 3, "url": "u", "phase": "release-verify",
                                          "started": 1.0})
        self.run_import()
        loaded = self.store.load_checkpoint("demo")
        self.assertEqual(loaded["legacy_hold_reason"], "release-verify")
        self.assertEqual(loaded["phase"], "code")
        with self.store.write() as tx:
            tx.save_checkpoint("demo", {k: v for k, v in loaded.items() if k != "revision"},
                               expected_revision=loaded["revision"])
        self.assertEqual(self.store.load_checkpoint("demo")["legacy_hold_reason"], "release-verify")

    def test_recovery_budget_flag_is_attached_to_the_matching_task(self):
        _write(self.pdir / "cycle.json", self.issue_checkpoint(7))
        _write(self.pdir / "recovery.json", {"task": "issue:7", "phase": "code",
                                             "evidence": {"head": "a1", "status": "s1"}, "count": 2})
        (self.pdir / "fresh-root-due").write_text(storage.RECOVERY_BUDGET_TEXT, encoding="utf-8")
        self.run_import()
        recovery = self.store.load_recovery("demo")
        self.assertEqual(recovery["count"], 2)
        self.assertEqual(recovery["fresh_root_due"], "budget")

    def test_orphan_recovery_is_dropped_with_a_note(self):
        _write(self.pdir / "cycle.json", self.issue_checkpoint(7))
        _write(self.pdir / "recovery.json", {"task": "issue:99", "phase": "code",
                                             "evidence": None, "count": 1})
        summary = self.run_import()
        self.assertIsNone(self.store.load_recovery("demo"))
        self.assertTrue(any("issue:99" in note for note in summary["notes"]))

    def test_feature_coordinator_in_approval_round_trips(self):
        created = "2026-12-01T10:00:00Z"
        coord = {"type": "FEATURE", "phase": "approval", "number": 12, "nonce": "n1", "request_nonce": "rn",
                 "baseline": "v1.0.0", "candidate": "c0ffee", "tag": "v1.1.0", "notes": None,
                 "notes_reconciled": None,
                 "qualification": {"sha": "c0ffee", "run_id": 9, "dispatched_at": 5.0},
                 "request": {"id": 3, "created_at": created, "tag": "v1.1.0", "sha": "c0ffee"},
                 "version_scope": [10, 11]}
        _write(self.pdir / "release.json", {"coordinator": coord, "decision": None})
        self.run_import()
        release = self.store.load_release("demo")
        self.assertEqual((release["type"], release["phase"], release["number"]), ("FEATURE", "approval", 12))
        self.assertEqual(release["request"], {"id": 3, "created_at": created, "tag": "v1.1.0", "sha": "c0ffee"})
        self.assertEqual(release["tag"], "v1.1.0")

    def test_malformed_release_json_refuses(self):
        _write(self.pdir / "release.json", {"coordinator": {"type": "BOGUS", "phase": "approval", "nonce": "n"}})
        with self.assertRaises(storage.ImportRefused) as ctx:
            self.run_import()
        self.assertIn("release.json", ctx.exception.path)

    def test_runtime_flags_and_grant_token_are_kept(self):
        _write(self.pdir / "cycle.json", self.issue_checkpoint(7))
        (self.pdir / "memory-interrupt-pending").touch()
        (self.pdir / "legacy-workflow-issues-reconciled").write_text('{"reconciled": true}', encoding="utf-8")
        _write(self.pdir / "memory-grant.json", {"token": "tok-verbatim", "repo": REPO, "kind": "issue",
                                                 "number": 7, "used": 3, "queries": ["q"], "returned": [],
                                                 "records": 0, "feedback": 0})
        self.run_import()
        runtime = self.store.load_runtime("demo")
        self.assertEqual((runtime["memory_interrupt_pending"], runtime["legacy_workflow_reconciled"]), (1, 1))
        grant = self.store.load_memory_grant("demo")
        self.assertEqual(grant["token"], "tok-verbatim")
        self.assertEqual(grant["used"], 3)

    def test_legacy_restored_flag_round_trips_through_save_and_load(self):
        restored = {**self.issue_checkpoint(9), "legacy_restored": True, "review_feedback": "obstacle"}
        with self.store.write() as tx:
            tx.upsert_project({"name": "demo", "repo": REPO, "checkout": CHECKOUT})
            tx.save_checkpoint("demo", restored)
        loaded = self.store.load_checkpoint("demo")
        self.assertIs(loaded["legacy_restored"], True)
        self.assertEqual(loaded["review_feedback"], "obstacle")

    def test_malformed_notices_are_dropped_and_import_succeeds(self):
        _write(self.pdir / "cycle.json", self.issue_checkpoint(7))
        _write(self.pdir / "notices.json", "[not an object")
        summary = self.run_import()
        self.assertEqual(self.store.load_notices("demo"), {})
        self.assertTrue(any("notices.json" in note for note in summary["notes"]))
        self.assertEqual(self.store.load_checkpoint("demo")["number"], 7)


class DisabledConfigEntryImportTests(unittest.TestCase):
    """Fix 2 (rework): a well-formed disabled entry registers active so its legacy work resumes on re-enable.

    A disabled entry that is malformed or clashes with an already-registered entry is not registered: its state
    directory follows the orphan path (unowned, retired) and the skip is noted. Enabled entries stay strict.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"
        (self.state / "projects" / "a").mkdir(parents=True)
        self.active = {"name": "a", "repo": REPO, "directory": CHECKOUT, "project_owner": "example-owner",
                       "project_number": 1, "enabled": True}
        self.db = Path(tmp.name) / storage.DB_NAME
        storage.create_database(self.db, origin="v1-json", now=1.0)
        self.store = storage.Store(self.db)
        self.addCleanup(self.store.close)

    def run_import(self, projects):
        with self.store.write() as tx:
            return storage.import_projects(self.state, {"projects": projects}, tx)

    def row(self, name):
        return next((p for p in self.store.load_projects() if p["name"] == name), None)

    def test_well_formed_disabled_project_imports_active(self):
        summary = self.run_import([self.active, {"name": "b", "repo": "example-owner/b",
                                                 "directory": "/home/example/b", "enabled": False}])
        self.assertEqual(summary["projects"], 2)
        self.assertIsNone(self.row("b")["removed_at"])

    def test_disabled_entry_without_directory_is_orphaned_retired_and_noted(self):
        (self.state / "projects" / "b").mkdir()
        summary = self.run_import([self.active, {"name": "b", "repo": "example-owner/b", "enabled": False}])
        self.assertEqual(self.row("a")["repo"], REPO)
        self.assertIsNone(self.row("a")["removed_at"])
        self.assertIsNotNone(self.row("b")["removed_at"], "the state directory is an orphan, retired")
        self.assertEqual(summary["orphans"], 1)
        self.assertTrue(any("config.json projects[1]" in n and "not registered" in n for n in summary["notes"]))

    def test_disabled_entry_duplicating_an_enabled_repo_is_orphaned_retired_and_noted(self):
        (self.state / "projects" / "a-old").mkdir()
        summary = self.run_import([self.active, {"name": "a-old", "repo": REPO.upper(),
                                                 "directory": "/home/example/a-old", "enabled": False}])
        self.assertEqual(self.row("a")["checkout"], CHECKOUT)
        self.assertIsNone(self.row("a")["removed_at"])
        self.assertIsNotNone(self.row("a-old")["removed_at"])
        self.assertEqual(summary["orphans"], 1)
        self.assertTrue(any("already registered" in n and "a-old" in n for n in summary["notes"]))

    def test_disabled_entry_duplicating_an_enabled_checkout_is_orphaned_retired_and_noted(self):
        (self.state / "projects" / "b").mkdir()
        summary = self.run_import([self.active, {"name": "b", "repo": "example-owner/b",
                                                 "directory": CHECKOUT, "enabled": False}])
        self.assertEqual(self.row("a")["checkout"], CHECKOUT)
        self.assertIsNone(self.row("a")["removed_at"])
        self.assertIsNotNone(self.row("b")["removed_at"])
        self.assertEqual(summary["orphans"], 1)
        self.assertTrue(any("checkout" in n and "already registered" in n for n in summary["notes"]))

    def test_disabled_entry_duplicating_another_disabled_repo_is_not_registered(self):
        (self.state / "projects" / "c").mkdir()
        (self.state / "projects" / "d").mkdir()
        summary = self.run_import([self.active,
                                   {"name": "c", "repo": "example-owner/c", "directory": "/home/example/c", "enabled": False},
                                   {"name": "d", "repo": "example-owner/c", "directory": "/home/example/d", "enabled": False}])
        self.assertIsNone(self.row("c")["removed_at"])
        self.assertIsNotNone(self.row("d")["removed_at"])
        self.assertTrue(any("(d)" in n and "already registered" in n for n in summary["notes"]))

    def test_disabled_entry_with_a_registered_name_is_not_registered(self):
        summary = self.run_import([self.active, {"name": "a", "repo": "example-owner/other",
                                                 "directory": "/home/example/other", "enabled": False}])
        self.assertEqual(self.row("a")["repo"], REPO)
        self.assertTrue(any("name already registered" in n for n in summary["notes"]))

    def test_disabled_entries_with_invalid_name_or_repo_import_cleanly_for_dry_run_and_activate(self):
        """Reviewer re-review: a repo without a slash, a non-string repo and an over-long name are noted and skipped."""
        bad = [{"name": "noslash", "repo": "legacy", "directory": "/home/example/noslash", "enabled": False},
               {"name": "dictrepo", "repo": {"a": 1}, "directory": "/home/example/dictrepo", "enabled": False},
               {"name": "x" * 80, "repo": "example-owner/long", "directory": "/home/example/long", "enabled": False}]
        config = {"projects": [self.active, *bad]}
        dry = storage.dry_run_import(self.state, config)
        self.assertEqual(dry["projects"], 1)
        self.assertEqual(sum("not registered" in n for n in dry["notes"]), 3)
        root = self.state.parent / "activate"
        root.mkdir()
        (root / "state" / "projects" / "a").mkdir(parents=True)
        (root / "state" / "projects" / "noslash").mkdir(parents=True)
        result = storage.activate(root / "state", config, install_root=root)
        self.assertEqual(result["projects"], 1)
        self.assertEqual(sum("not registered" in n for n in result["notes"]), 3)
        store = storage.Store(root / "state" / storage.DB_NAME, readonly=True)
        self.addCleanup(store.close)
        self.assertEqual([p["name"] for p in store.load_projects() if p["removed_at"] is None], ["a"])

    def test_enabled_entry_without_directory_refuses_with_import_refused(self):
        with self.assertRaises(storage.ImportRefused) as ctx:
            self.run_import([{"name": "b", "repo": "example-owner/b", "enabled": True}])
        self.assertIn("config.json", str(ctx.exception))

    def test_two_enabled_entries_for_one_repo_refuse_with_import_refused(self):
        twin = {**self.active, "name": "twin", "directory": "/home/example/twin"}
        with self.assertRaises(storage.ImportRefused):
            self.run_import([self.active, twin])

    def test_two_enabled_entries_for_one_checkout_refuse_with_import_refused(self):
        twin = {"name": "b", "repo": "example-owner/b", "directory": CHECKOUT, "enabled": True}
        with self.assertRaises(storage.ImportRefused):
            self.run_import([self.active, twin])

    def test_disabled_project_with_checkpoint_resumes_the_same_row_on_reenable(self):
        """AC4: a disabled, well-formed project keeps its checkpoint; re-enabling syncs the same row, no loss."""
        disabled = {"name": "b", "repo": "example-owner/b", "directory": "/home/example/b", "enabled": False}
        pdir = self.state / "projects" / "b"
        pdir.mkdir()
        _write(pdir / "cycle.json", {"kind": "issue", "number": 7,
                                     "url": "https://github.com/example-owner/b/issues/7", "phase": "code",
                                     "started": 1.0, "legacy_restored": False})
        self.run_import([self.active, disabled])
        before = self.row("b")
        self.assertIsNone(before["removed_at"])
        checkpoint_before = self.store.load_checkpoint("b")
        self.assertEqual(checkpoint_before["number"], 7)

        reenabled = {**disabled, "enabled": True}
        with self.store.write() as tx:
            storage.sync_projects(tx, {"projects": [self.active, reenabled]})

        after = self.row("b")
        self.assertEqual(after["removed_at"], None)
        self.assertEqual(self.store.load_checkpoint("b")["number"], 7, "the imported checkpoint still resumes")
        ids = self.store.read().execute("SELECT COUNT(*) FROM projects WHERE name = 'b'").fetchone()[0]
        self.assertEqual(ids, 1, "re-enabling must not insert a duplicate row")


class GlobalsAndActivationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"
        self.state.mkdir()
        self.config = {"projects": []}

    def test_legacy_quota_reason_is_dropped_with_a_note(self):
        _write(self.state / "ai-cooldown.json", {"until": 5.0, "failures": 1, "recorded_at": 1.0,
                                                 "reason": "OpenCode/API quota error"})
        summary = storage.dry_run_import(self.state, self.config)
        self.assertEqual(summary["quota"], "legacy")
        self.assertTrue(any("reason" in note for note in summary["notes"]))

    def test_quota_built_by_quota_coordinator_round_trips(self):
        import threading
        from ai_quota import QuotaCoordinator

        db = Path(tempfile.mkdtemp()) / storage.DB_NAME
        self.addCleanup(lambda: [p.unlink(missing_ok=True) for p in db.parent.iterdir()])
        storage.create_database(db, origin="fresh", now=1.0)
        coordinator = QuotaCoordinator(db, threading.Lock())
        coordinator.report_project_observation(
            "project:alpha", "att-1",
            [{"model": ["example-provider", "example-model", "default"], "terminal_id": "id-1"}],
            ["id-3"], malformed=["id-2"])
        store = storage.Store(db, readonly=True)
        self.addCleanup(store.close)
        raw = store.load_quota()
        self.assertEqual(raw["sources"]["project:alpha"]["malformed"], ["id-2"])
        self.assertNotIn("id-2", raw["sources"]["project:alpha"]["identities"])  # malformed-only identity
        # The coordinator's relational state is the state the importer would have written: a save/load is a no-op.
        writer = storage.Store(db)
        self.addCleanup(writer.close)
        with writer.write() as tx:
            tx.save_quota(raw)
        loaded = store.load_quota()
        self.assertEqual(loaded["sources"], raw["sources"])
        self.assertEqual(loaded["unresolved"], raw["unresolved"])
        self.assertEqual(loaded["models"], raw["models"])

    def test_pre_feature_pending_record_imports_as_unknown_scope(self):
        # A pending v1 model record without pending_sources has no trustworthy scope: the gate must keep it as
        # the unknown scope (fail closed), not as an empty scope that a later source bump could drop.
        model = {"generation": 2, "cleared": 1}
        _write(self.state / "ai-cooldown.json", {"schema": 1, "models": {
            '["acme","model-x","default"]': model}, "sources": {}, "unresolved": {}, "probe": None,
            "legacy_blocked": False})
        self.assertIsNotNone(storage.activate(self.state, {"projects": []}, install_root=self.state.parent))
        store = storage.Store(self.state / storage.DB_NAME, readonly=True)
        self.addCleanup(store.close)
        record = store.load_quota()["models"]['["acme","model-x","default"]']
        self.assertEqual(record["pending_sources"], ["__unknown_scope__"])

    def test_pending_record_with_scope_keeps_its_scope(self):
        _write(self.state / "ai-cooldown.json", {"schema": 1, "models": {
            '["acme","model-x","default"]': {"generation": 2, "cleared": 1, "pending_sources": ["project:app"]}},
            "sources": {}, "unresolved": {}, "probe": None, "legacy_blocked": False})
        self.assertIsNotNone(storage.activate(self.state, {"projects": []}, install_root=self.state.parent))
        store = storage.Store(self.state / storage.DB_NAME, readonly=True)
        self.addCleanup(store.close)
        record = store.load_quota()["models"]['["acme","model-x","default"]']
        self.assertEqual(record["pending_sources"], ["project:app"])

    def test_an_unsent_probe_imports_as_idle_and_a_sent_one_keeps_its_identity(self):
        for phase, intent, expected in (("observe", False, "idle"), ("pending-submit", True, "pending-submit")):
            with self.subTest(phase=phase):
                _write(self.state / "ai-cooldown.json", {"schema": 1, "models": {
                    '["acme","model-x","default"]': {"generation": 2, "cleared": 1, "pending_sources": ["project:app"]}},
                    "sources": {}, "unresolved": {}, "legacy_blocked": False,
                    "probe": {"model": ["acme", "model-x", "default"], "generation": 2, "session_id": "ses_old",
                              "turn_id": "msg_old", "due_at": 9.0, "phase": phase, "submit_intent": intent}})
                db = self.state / f"{phase}.db"
                storage.create_database(db, origin="v1-json", now=1.0)
                store = storage.Store(db)
                self.addCleanup(store.close)
                with store.write() as tx:
                    storage.import_globals(self.state, tx, {"notes": []})
                probe = store.load_quota()["probe"]
                self.assertEqual((probe["phase"], probe["session_id"], probe["turn_id"], probe["failures"]),
                                 (expected, "ses_old", "msg_old", 0))

    def test_legacy_quota_shape_imports(self):
        _write(self.state / "ai-cooldown.json", {"until": 5.0, "failures": 1, "recorded_at": 1.0})
        summary = storage.dry_run_import(self.state, self.config)
        self.assertEqual(summary["quota"], "legacy")

    def test_refused_quota_raises_import_refused(self):
        _write(self.state / "ai-cooldown.json", {"schema": 1, "models": "x", "sources": {}})
        with self.assertRaises(storage.ImportRefused) as ctx:
            storage.dry_run_import(self.state, self.config)
        self.assertIn("ai-cooldown.json", ctx.exception.path)

    def test_dry_run_creates_no_file(self):
        before = sorted(p.name for p in self.state.iterdir())
        storage.dry_run_import(self.state, self.config)
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), before)

    def test_activation_without_legacy_files_is_fresh(self):
        storage.activate(self.state, self.config, install_root=self.state.parent)
        store = storage.Store(self.state / storage.DB_NAME, readonly=True)
        self.addCleanup(store.close)
        origin = store.read().execute("SELECT origin FROM meta").fetchone()[0]
        self.assertEqual(origin, "fresh")

    def test_second_activate_after_json_change_reimports_nothing(self):
        self.assertIsNotNone(storage.activate(self.state, self.config, install_root=self.state.parent))
        _write(self.state / "ai-cooldown.json", {"until": 9.0, "failures": 2, "recorded_at": 2.0})
        self.assertIsNone(storage.activate(self.state, self.config, install_root=self.state.parent))

    def test_pending_transition_refuses_activation(self):
        root = self.state.parent
        (root / storage.TRANSITION_RECORD).parent.mkdir(parents=True, exist_ok=True)
        (root / storage.TRANSITION_RECORD).write_text("{}", encoding="utf-8")
        with self.assertRaises(storage.StorageError) as ctx:
            storage.activate(self.state, self.config, install_root=root)
        self.assertIn("transition.json", str(ctx.exception))
        self.assertFalse((self.state / storage.DB_NAME).exists())

    def test_stale_tmp_wal_and_shm_are_removed(self):
        for suffix in (".tmp-wal", ".tmp-shm"):
            (self.state / (storage.DB_NAME + suffix)).write_bytes(b"garbage")
        storage.activate(self.state, self.config, install_root=self.state.parent)
        for suffix in (".tmp-wal", ".tmp-shm"):
            self.assertFalse((self.state / (storage.DB_NAME + suffix)).exists())

    def test_overlong_orphan_name_is_skipped_with_a_note(self):
        bad = "x" * 65
        (self.state / "projects" / bad).mkdir(parents=True)
        _write(self.state / "projects" / bad / "cycle.json", {"kind": "issue", "number": 1, "url": "u",
                                                              "phase": "code"})
        summary = storage.dry_run_import(self.state, self.config)
        self.assertTrue(any(bad in note for note in summary["notes"]))
        self.assertEqual(summary["orphans"], 0)

    def test_newer_schema_is_refused_before_journal_mode_changes(self):
        import sqlite3
        db = self.state / "future.db"
        self.state.mkdir(exist_ok=True)
        conn = sqlite3.connect(db)
        conn.execute("PRAGMA user_version = 99")
        conn.close()
        probe = sqlite3.connect(db)
        before = probe.execute("PRAGMA journal_mode").fetchone()[0]
        probe.close()
        with self.assertRaises(storage.StorageError):
            storage.connect(db)
        after_conn = sqlite3.connect(db)
        self.addCleanup(after_conn.close)
        self.assertEqual(after_conn.execute("PRAGMA journal_mode").fetchone()[0], before)
        self.assertEqual(after_conn.execute("PRAGMA user_version").fetchone()[0], 99)

    def test_wal_without_database_is_refused(self):
        (self.state / (storage.DB_NAME + "-wal")).write_bytes(b"")
        with self.assertRaises(storage.StorageError):
            storage.activate(self.state, self.config, install_root=self.state.parent)
        self.assertFalse((self.state / storage.DB_NAME).exists())

    def test_malformed_authoritative_file_leaves_no_database_or_tmp(self):
        _write(self.state / "ai-cooldown.json", {"schema": 1, "models": "x", "sources": {}})
        with self.assertRaises(storage.ImportRefused):
            storage.activate(self.state, self.config, install_root=self.state.parent)
        self.assertFalse((self.state / storage.DB_NAME).exists())
        self.assertFalse((self.state / (storage.DB_NAME + ".tmp")).exists())

    def test_stale_tmp_and_journal_are_removed_and_retry_imports_current_json(self):
        (self.state / (storage.DB_NAME + ".tmp")).write_bytes(b"garbage")
        (self.state / (storage.DB_NAME + ".tmp-journal")).write_bytes(b"garbage")
        _write(self.state / "ai-cooldown.json", {"until": 7.0, "failures": 3, "recorded_at": 3.0})
        storage.activate(self.state, self.config, install_root=self.state.parent)
        store = storage.Store(self.state / storage.DB_NAME, readonly=True)
        self.addCleanup(store.close)
        self.assertEqual(store.load_quota()["legacy"]["failures"], 3)
        self.assertFalse((self.state / (storage.DB_NAME + ".tmp")).exists())

    def test_retire_deletes_only_known_legacy_files(self):
        pdir = self.state / "projects" / "demo"
        _write(pdir / "cycle.json", {"kind": "issue"})
        _write(pdir / "notes.txt", "keep me")
        _write(self.state / "ai-cooldown.json", {"until": 1.0, "failures": 1, "recorded_at": 1.0})
        _write(self.state / "unrelated.bin", "keep")
        deleted = storage.retire_legacy(self.state)
        self.assertEqual(len(deleted), 2)
        self.assertTrue((pdir / "notes.txt").exists())
        self.assertTrue((self.state / "unrelated.bin").exists())
        self.assertFalse((pdir / "cycle.json").exists())


class TransitionPendingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_incoming_record_and_clear(self):
        self.assertIsNone(storage.transition_pending(self.root))
        (self.root / storage.ROLLBACK_INCOMING).mkdir(parents=True)
        self.assertIn("rollback/incoming", storage.transition_pending(self.root))
        (self.root / storage.ROLLBACK_INCOMING).rmdir()
        (self.root / storage.ROLLBACK_INCOMING.parent).rmdir()
        (self.root / storage.TRANSITION_RECORD).parent.mkdir(parents=True)
        (self.root / storage.TRANSITION_RECORD).write_text("{}", encoding="utf-8")
        self.assertIn("transition.json", storage.transition_pending(self.root))
        (self.root / storage.TRANSITION_RECORD).unlink()
        self.assertIsNone(storage.transition_pending(self.root))

    def test_held_lifecycle_lock_is_reported(self):
        import fcntl
        lock = self.root / storage.LIFECYCLE_LOCK_NAME
        lock.write_text("", encoding="utf-8")
        fd = os.open(lock, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.assertIn("lifecycle.lock", storage.transition_pending(self.root))
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertIsNone(storage.transition_pending(self.root))


FIXTURES = ROOT / "tests" / "fixtures"


def _copy_tree(test: unittest.TestCase, name: str) -> Path:
    import shutil
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    target = Path(tmp.name) / "state"
    shutil.copytree(FIXTURES / name, target, ignore=shutil.ignore_patterns("config.json"))
    return target


def _v1_config() -> dict:
    return json.loads((FIXTURES / "state_v1_0_0" / "config.json").read_text(encoding="utf-8"))


class V1FixtureTests(unittest.TestCase):
    def setUp(self):
        self.state = _copy_tree(self, "state_v1_0_0")
        self.assertIsNotNone(storage.activate(self.state, _v1_config(), install_root=self.state.parent))
        self.store = storage.Store(self.state / storage.DB_NAME, readonly=True)
        self.addCleanup(self.store.close)

    def test_mapped_items(self):
        s = self.store
        # alpha: the matching parked copy is dropped; the non-matching one is restored unowned, not owning the slot.
        self.assertEqual(s.load_checkpoint("alpha")["number"], 42)
        self.assertEqual(s.load_checkpoint("alpha")["phase"], "ci")
        self.assertEqual(s.load_execution("alpha")["purpose"], "task")
        self.assertEqual(s.load_retries("alpha")["issue:17"]["until"], 0.0)
        self.assertEqual(s.load_retries("alpha")["renovate:9"]["until"], 0.0)
        self.assertEqual(s.load_retries("alpha")["issue:42"]["until"], 0.0)
        unowned = s.read().execute("SELECT t.number FROM tasks t JOIN projects p ON p.id = t.project_id "
                                   "WHERE p.name = 'alpha' AND t.owned = 0 ORDER BY t.number").fetchall()
        self.assertEqual(unowned, [(17,)])  # matching parked 42 dropped; non-matching 17 restored, unowned
        # beta is a well-formed disabled entry: registered active so its state resumes when re-enabled.
        self.assertIsNone(next(p for p in s.load_projects() if p["name"] == "beta")["removed_at"])
        self.assertEqual(s.load_checkpoint("beta")["phase"], "code")
        self.assertTrue(s.load_checkpoint("beta")["retry_same_task"])
        self.assertIn("Migrated from the former standalone review stage", s.load_checkpoint("beta")["review_feedback"])
        self.assertNotIn("reviewed_sha", s.load_checkpoint("beta"))
        # gamma: retired with the release-verify hold intact.
        self.assertIsNotNone(next(p for p in s.load_projects() if p["name"] == "gamma")["removed_at"])
        self.assertEqual(s.load_checkpoint("gamma"), {})  # orphan: not loadable by name (B5)
        hold_rows = s.read().execute("SELECT t.legacy_hold_reason FROM tasks t JOIN projects p ON p.id = t.project_id "
                                     "WHERE p.name = 'gamma' AND t.legacy_hold_reason IS NOT NULL").fetchall()
        self.assertEqual(hold_rows, [("release-verify",)])  # the row and its hold still exist
        self.assertEqual(s.read().execute("SELECT legacy_hold_reason FROM tasks t JOIN projects p ON "
                                          "p.id = t.project_id WHERE p.name = 'gamma'").fetchone()[0],
                         "release-verify")
        # release: request round-trips with the exact candidate, tag and ISO created_at text.
        release = s.load_release("alpha")
        self.assertEqual(release["request"]["created_at"], "2026-12-08T09:30:00Z")
        self.assertEqual(release["request"]["tag"], "v1.4.0")
        self.assertEqual(release["request"]["sha"], release["candidate"])
        # quota: legacy block carried over.
        self.assertTrue(s.load_quota()["legacy_blocked"])
        # budget flag and memory counters.
        self.assertEqual(s.load_memory_counters()["searches"], 14)

    def test_retire_removes_known_files_and_keeps_unknown(self):
        planted = self.state / "projects" / "alpha" / "operator-note.txt"
        planted.write_text("keep", encoding="utf-8")
        cache = self.state / "projects" / "alpha" / "github-cache.json"
        _write(cache, {"issues": {}})
        deleted = storage.retire_legacy(self.state)
        self.assertIn(str(cache), deleted)
        self.assertFalse(cache.exists())
        self.assertFalse((self.state / "projects" / "alpha" / "cycle.json").exists())
        self.assertFalse((self.state / "ai-cooldown.json").exists())
        self.assertTrue(planted.exists())

    def test_second_activate_returns_none(self):
        self.assertIsNone(storage.activate(self.state, _v1_config(), install_root=self.state.parent))


class MainFixtureTests(unittest.TestCase):
    def setUp(self):
        self.state = _copy_tree(self, "state_main")
        self.config = {"projects": [{"name": "alpha", "repo": "example-owner/alpha", "directory": "/home/example/alpha",
                                     "project_owner": "example-owner", "project_number": 1, "enabled": True}]}
        self.assertIsNotNone(storage.activate(self.state, self.config, install_root=self.state.parent))
        self.store = storage.Store(self.state / storage.DB_NAME, readonly=True)
        self.addCleanup(self.store.close)

    def test_main_items_are_mapped(self):
        s = self.store
        self.assertEqual(s.load_recovery("alpha")["count"], 2)
        self.assertEqual(s.load_recovery("alpha")["fresh_root_due"], "budget")
        self.assertIsNone(s.load_quota()["probe"])  # regenerated from a real QuotaCoordinator run
        self.assertEqual(s.load_quota()["unresolved"], {"project:alpha": ["id-3"]})
        self.assertEqual(s.load_budget()["resources"]["core"]["remaining"], 4321)
        self.assertEqual(s.load_runtime("alpha")["legacy_workflow_reconciled"], 1)
        self.assertEqual(s.load_runtime("alpha")["bootstrap_issue"], 1)
        self.assertEqual(s.load_runtime("alpha")["selector_review_after"], 1798086400.0)

    def test_retire_removes_github_cache_and_keeps_unknown(self):
        planted = self.state / "projects" / "alpha" / "operator-note.txt"
        planted.write_text("keep", encoding="utf-8")
        deleted = storage.retire_legacy(self.state)
        self.assertIn(str(self.state / "projects" / "alpha" / "github-cache.json"), deleted)
        self.assertFalse((self.state / "projects" / "alpha" / "github-cache.json").exists())
        self.assertTrue(planted.exists())

    def test_second_activate_returns_none(self):
        self.assertIsNone(storage.activate(self.state, self.config, install_root=self.state.parent))


class AuthCorruptionTests(unittest.TestCase):
    AUTH_FILES = ("cycle.json", "cycle.pending", "retries.json", "recovery.json", "release.json",
                  "bootstrap-complete.json", "unsafe-group.json", "memory-grant.json")

    def test_each_auth_file_refusal_names_its_path(self):
        for name in self.AUTH_FILES:
            with self.subTest(file=name):
                state = _copy_tree(self, "state_v1_0_0")
                pdir = state / "projects" / "alpha"
                _write(pdir / name, "{broken")
                with self.assertRaises(storage.ImportRefused) as ctx:
                    storage.activate(state, _v1_config(), install_root=state.parent)
                self.assertIn(name, ctx.exception.path)
                self.assertFalse((state / storage.DB_NAME).exists())
                self.assertFalse((state / (storage.DB_NAME + ".tmp")).exists())


if __name__ == "__main__":
    unittest.main()


if __name__ == "__main__":
    unittest.main()
