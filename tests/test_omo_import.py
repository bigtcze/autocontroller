"""One-time native role import from the operator's Oh My OpenCode Slim config at the schema 1 -> 2 upgrade (#118).

Offline. The controller runs in-process against a temporary HOME and install root. The personal OMO file is never
read: every test writes its own fixture under the temporary HOME, and the tests prove the fixture is unchanged.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import test_controller_readiness as readiness  # noqa: F401  (puts the repository on sys.path)
import storage
import controller_base  # noqa: E402
import controller_config  # noqa: E402

ctl = readiness.ctl


def schema_one_database(path: Path) -> None:
    """A real schema-1 database: create the current one, then drop the table the upgrade adds."""
    storage.create_database(path, origin="v1-json", now=1.0)
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE model_catalog")  # schema 4 tables: absent before schema 2
    conn.execute("DROP TABLE model_aliases")
    conn.execute("DROP TABLE role_models")
    conn.execute("ALTER TABLE retries DROP COLUMN deferred")  # a database created before schema 3
    conn.execute("ALTER TABLE quota_probe DROP COLUMN failures")  # a database created before schema 5
    conn.execute("ALTER TABLE tasks DROP COLUMN selection_snapshot")  # a database created before schema 6
    conn.execute("DROP TABLE issue_blockers")  # a database created before schema 6
    conn.execute("ALTER TABLE project_runtime DROP COLUMN standard_issue")  # a database created before schema 7
    conn.execute("ALTER TABLE project_runtime DROP COLUMN standard_target")
    for column in ("retired_generation", "retired_reason", "retired_at"):  # a database created before schema 8
        conn.execute(f"ALTER TABLE quota_models DROP COLUMN {column}")
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()


def preset_doc(preset: str, agents: dict, top: dict | None = None) -> dict:
    doc = {"preset": preset, "presets": {preset: agents}}
    if top is not None:
        doc["agents"] = top
    return doc


class OmoImportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.home.mkdir()
        self.root = Path(tmp.name) / "install"
        self.state = self.root / "state"
        self.state.mkdir(parents=True, mode=0o700)
        self.lock = self.root / storage.LIFECYCLE_LOCK_NAME
        self.lock.write_text("")
        self.omo = self.home / ".config" / "opencode" / controller_config.OMO_CONFIG_NAME
        self.omo.parent.mkdir(parents=True)
        env = {"HOME": str(self.home)}
        patches = [mock.patch.dict(os.environ, env), mock.patch.object(controller_base, "DEFAULT_HOME", self.home),
                   mock.patch.object(ctl, "INSTALL_ROOT", self.root),
                   mock.patch.object(storage, "retire_legacy", return_value=[])]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop(controller_config.OMO_PRESET_ENV, None)
        os.environ.pop("XDG_CONFIG_HOME", None)
        # Every activation here may queue a runtime restart (issue #118, B1). Never let it reach systemctl: the restart
        # is mocked class-wide, and the tests that assert the restart patch subprocess.run themselves.
        self.restart_mock = mock.patch.object(ctl, "restart_managed_runtime")
        self.restart_mock.start()
        self.addCleanup(self.restart_mock.stop)

    def real_restart(self):
        """Use the production restart (and its subprocess call) instead of the class-wide mock, for the restart tests."""
        self.restart_mock.stop()

    def write_omo(self, doc) -> bytes:
        text = json.dumps(doc) if not isinstance(doc, bytes) else doc
        raw = text.encode() if isinstance(text, str) else text
        self.omo.write_bytes(raw)
        return raw

    def activate_upgrade(self):
        """Run the real activation path over a schema-1 database and return the role rows it stored."""
        db = self.state / storage.DB_NAME
        for stale in (db, *(Path(f"{db}{suffix}") for suffix in ("-wal", "-shm"))):
            stale.unlink(missing_ok=True)
        schema_one_database(db)
        store = ctl.activate_in_process(self.state, {"projects": []}, self.lock)
        store.close()
        return storage.read_role_models(db)

    def test_upgrade_imports_the_active_preset_roles_and_ignores_other_roles(self):
        self.write_omo(preset_doc("main", {
            "orchestrator": {"model": "example-provider/big-model", "variant": "high"},
            "fixer": {"model": "example-provider/fix-model"},
            "reviewer": {"model": "example-provider/not-a-native-role"},
        }))
        rows = self.activate_upgrade()
        self.assertEqual(rows, {
            "orchestrator": {"model": "example-provider/big-model", "variant": "high"},
            "fixer": {"model": "example-provider/fix-model", "variant": None},
        })

    def test_schema_two_upgrade_keeps_operator_role_choices_and_queues_no_restart(self):
        # B3: only the schema 1 -> 2 upgrade imports OMO roles; a 2 -> 3 upgrade must not overwrite `roles set` choices.
        self.write_omo(preset_doc("main", {"fixer": {"model": "example-provider/omo-fixer"}}))
        db = self.state / storage.DB_NAME
        storage.create_database(db, origin="fresh", now=1.0)
        conn = sqlite3.connect(db)
        conn.execute("DROP TABLE model_catalog")  # a schema 2 database has neither the catalog nor its aliases
        conn.execute("DROP TABLE model_aliases")
        conn.execute("ALTER TABLE retries DROP COLUMN deferred")  # a schema 2 database has no deferred column
        conn.execute("ALTER TABLE quota_probe DROP COLUMN failures")  # a database created before schema 5
        conn.execute("ALTER TABLE tasks DROP COLUMN selection_snapshot")  # a database created before schema 6
        conn.execute("DROP TABLE issue_blockers")  # a database created before schema 6
        conn.execute("ALTER TABLE project_runtime DROP COLUMN standard_issue")  # a database created before schema 7
        conn.execute("ALTER TABLE project_runtime DROP COLUMN standard_target")
        for column in ("retired_generation", "retired_reason", "retired_at"):  # a database created before schema 8
            conn.execute(f"ALTER TABLE quota_models DROP COLUMN {column}")
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
        conn.close()
        store = storage.Store(db)
        with store.write() as tx:
            tx.set_role_model("fixer", "example-provider/operator-fixer", None)
        store.close()
        with mock.patch.object(ctl, "restart_managed_runtime") as restart:
            store = ctl.activate_in_process(self.state, {"projects": []}, self.lock)
        store.close()
        self.assertEqual(storage.read_role_models(db), {"fixer": {"model": "example-provider/operator-fixer", "variant": None}})
        restart.assert_not_called()

    def test_top_level_agent_override_wins_over_the_preset_per_field(self):
        self.write_omo(preset_doc("main", {"oracle": {"model": "example-provider/preset", "variant": "low"}},
                                  top={"oracle": {"model": "example-provider/override"}}))
        self.assertEqual(self.activate_upgrade(),
                         {"oracle": {"model": "example-provider/override", "variant": "low"}})

    def test_array_and_invalid_entries_are_skipped_and_the_rest_imported(self):
        self.write_omo(preset_doc("main", {
            "fixer": {"model": ["example-provider/a", "example-provider/b"]},
            "oracle": {"model": "no-slash-here"},
            "designer": {"model": "example-provider/ok", "variant": "bad variant!"},
            "explorer": {"model": "example-provider/cheap"},
        }))
        with self.assertLogs("autonomous-dev", level=logging.WARNING) as logs:
            rows = self.activate_upgrade()
        self.assertEqual(rows, {"explorer": {"model": "example-provider/cheap", "variant": None}})
        text = "\n".join(logs.output)
        for role in ("fixer", "oracle", "designer"):
            self.assertIn(f"OMO Slim role {role} not imported", text)

    def test_the_personal_file_is_never_modified(self):
        raw = self.write_omo(preset_doc("main", {"fixer": {"model": "example-provider/fix"}}))
        self.activate_upgrade()
        self.assertEqual(self.omo.read_bytes(), raw)

    def test_xdg_config_home_is_honored(self):
        xdg = self.home / "xdg"
        target = xdg / "opencode" / controller_config.OMO_CONFIG_NAME
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps(preset_doc("main", {"explorer": {"model": "example-provider/xdg"}})))
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg)}):
            self.assertEqual(self.activate_upgrade()["explorer"]["model"], "example-provider/xdg")

    def test_missing_or_unreadable_omo_file_imports_nothing_and_does_not_fail_activation(self):
        self.assertEqual(self.activate_upgrade(), {})  # no file at all
        self.write_omo(b"{not json")
        self.assertEqual(self.activate_upgrade(), {})

    def test_a_database_built_from_legacy_state_imports_the_omo_roles(self):
        # No controller.db yet: activation builds it (the current schema from the start), so the OMO roles must land too.
        self.write_omo(preset_doc("main", {"fixer": {"model": "example-provider/fix", "variant": "high"}}))
        db = self.state / storage.DB_NAME
        for stale in (db, *(Path(f"{db}{suffix}") for suffix in ("-wal", "-shm"))):
            stale.unlink(missing_ok=True)
        store = ctl.activate_in_process(self.state, {"projects": []}, self.lock)
        store.close()
        self.assertEqual(storage.read_role_models(db),
                         {"fixer": {"model": "example-provider/fix", "variant": "high"}})

    def test_a_fresh_or_already_current_database_is_not_imported_into(self):
        self.write_omo(preset_doc("main", {"fixer": {"model": "example-provider/fix"}}))
        db = self.state / storage.DB_NAME
        storage.create_database(db, origin="fresh", now=1.0)
        store = ctl.activate_in_process(self.state, {"projects": []}, self.lock)
        store.close()
        self.assertEqual(storage.read_role_models(db), {})

    def test_top_level_agents_import_when_no_preset_resolves(self):
        # A normal OMO setup with no `preset` key (and no env var): the crash path before #118's fix.
        self.write_omo({"agents": {"fixer": {"model": "example-provider/top", "variant": "low"}}})
        self.assertEqual(self.activate_upgrade(), {"fixer": {"model": "example-provider/top", "variant": "low"}})

    def test_config_without_presets_or_top_level_agents_imports_nothing(self):
        self.write_omo({"disabled_mcps": []})
        self.assertEqual(self.activate_upgrade(), {})

    def test_unexpected_import_failure_is_logged_and_does_not_fail_activation(self):
        self.write_omo(preset_doc("main", {"fixer": {"model": "example-provider/fix"}}))
        with mock.patch.object(controller_config, "omo_role_models", side_effect=RuntimeError("boom")):
            with self.assertLogs("autonomous-dev", level=logging.WARNING) as logs:
                self.assertEqual(self.activate_upgrade(), {})
        self.assertIn(str(self.omo), "\n".join(logs.output))
        self.assertIn("boom", "\n".join(logs.output))

    def test_a_storage_write_failure_is_fatal_and_keeps_no_partial_import(self):
        # A DB error while writing is not an OMO defect: it propagates and the whole import rolls back,
        # so the first role written before the failure is not kept.
        self.write_omo(preset_doc("main", {"fixer": {"model": "example-provider/fix"},
                                           "oracle": {"model": "example-provider/oracle"}}))
        real = storage.Tx.set_role_model
        calls = []

        def fail_second(tx, role, model, variant=None):
            calls.append(role)
            if len(calls) == 2:
                raise sqlite3.OperationalError("disk I/O error")
            return real(tx, role, model, variant)

        with mock.patch.object(storage.Tx, "set_role_model", fail_second):
            with self.assertRaises(sqlite3.OperationalError):
                self.activate_upgrade()
        self.assertEqual(len(calls), 2, "the second write was reached")
        self.assertEqual(storage.read_role_models(self.state / storage.DB_NAME), {},
                         "the first row written before the failure was rolled back")

    def test_an_import_queues_one_runtime_restart_and_the_db_then_derives_the_imported_agent(self):
        self.real_restart()
        # Issue #118, B1, offline: the restart request is made on the production path, and the managed runtime's
        # config derivation from the database matches the imported role afterwards. No live server is started.
        import managed_runtime as mr
        import native_agents
        self.write_omo(preset_doc("main", {"oracle": {"model": "example-provider/big", "variant": "high"}}))
        db = self.state / storage.DB_NAME
        schema_one_database(db)
        self.assertEqual(mr._role_models({"AUTOCONTROLLER_DB": str(db)}, self.root), {})
        calls = []

        def record(argv, **_kwargs):
            calls.append(list(argv))
            return mock.Mock(returncode=0)

        with mock.patch.object(ctl.subprocess, "run", side_effect=record):
            store = ctl.activate_in_process(self.state, {"projects": []}, self.lock)
        store.close()
        self.assertEqual(calls, [["systemctl", "--user", "restart", "--no-block", "autocontroller-runtime.service"]])
        served = mr._role_models({"AUTOCONTROLLER_DB": str(db)}, self.root)
        self.assertEqual(native_agents.derived_agents(served)["oracle"]["model"], "example-provider/big")
        self.assertEqual(native_agents.derived_agents(served)["oracle"]["variant"], "high")

    def test_a_retire_failure_after_the_committed_import_still_queues_the_restart(self):
        self.real_restart()
        # The import commits before retire_legacy; a later failure must not skip the restart (the next start skips the import).
        self.write_omo(preset_doc("main", {"oracle": {"model": "example-provider/big"}}))
        calls = []
        with mock.patch.object(ctl.subprocess, "run", side_effect=lambda argv, **_k: calls.append(list(argv))
                               or mock.Mock(returncode=0)):
            with mock.patch.object(storage, "retire_legacy", side_effect=OSError("disk gone")):
                with self.assertRaises(OSError):
                    self.activate_upgrade()
        self.assertEqual(storage.read_role_models(self.state / storage.DB_NAME)["oracle"]["model"], "example-provider/big")
        self.assertEqual(calls, [["systemctl", "--user", "restart", "--no-block", "autocontroller-runtime.service"]])

    def test_a_failed_restart_request_is_logged_and_does_not_fail_activation(self):
        self.real_restart()
        self.write_omo(preset_doc("main", {"oracle": {"model": "example-provider/big"}}))
        with mock.patch.object(ctl.subprocess, "run", return_value=mock.Mock(returncode=1)):
            with self.assertLogs("autonomous-dev", level=logging.ERROR) as logs:
                self.assertEqual(self.activate_upgrade()["oracle"]["model"], "example-provider/big")
        self.assertIn("restart it by hand", "\n".join(logs.output))

    def test_a_restart_request_ended_by_the_restart_itself_is_not_reported_as_a_failure(self):
        # Seen in the VM upgrade: the queued restart stops this controller too, and systemd's SIGTERM reaches the
        # `systemctl` child in the same cgroup before it exits.
        self.real_restart()
        self.write_omo(preset_doc("main", {"oracle": {"model": "example-provider/big"}}))
        with mock.patch.object(ctl.subprocess, "run", return_value=mock.Mock(returncode=-15)):
            with self.assertLogs("autonomous-dev", level=logging.INFO) as logs:
                self.assertEqual(self.activate_upgrade()["oracle"]["model"], "example-provider/big")
        self.assertFalse([r for r in logs.records if r.levelno >= logging.ERROR], logs.output)
        text = "\n".join(logs.output)
        self.assertIn("is being stopped while it restarts", text)
        self.assertNotIn("INFO:autonomous-dev:restarted", text)  # not claimed: the outcome is unconfirmed

    def test_no_import_means_no_runtime_restart(self):
        self.real_restart()
        self.write_omo(preset_doc("main", {}))
        with mock.patch.object(ctl.subprocess, "run", side_effect=AssertionError("no restart")):
            store = ctl.activate_in_process(self.state, {"projects": []}, self.lock)
        store.close()

    def test_the_environment_preset_overrides_the_file_preset(self):
        doc = {"preset": "main", "presets": {"main": {"fixer": {"model": "example-provider/main"}},
                                             "alt": {"fixer": {"model": "example-provider/alt"}}}}
        self.write_omo(doc)
        with mock.patch.dict(os.environ, {controller_config.OMO_PRESET_ENV: "alt"}):
            self.assertEqual(self.activate_upgrade()["fixer"]["model"], "example-provider/alt")


class StoppedUpgradeEndToEndTest(unittest.TestCase):
    """#301: a populated schema-1 install upgraded while stopped. Status and projects must read it without a 500,
    without claiming corruption, and after the controller's activation they must show normal state with the project
    and the imported roles intact. The running-upgrade path (the controller activating in place) runs the same code.

    The fixture is OmoImportTests' own (not a subclass, so its tests do not run twice).
    """

    setUp = OmoImportTests.setUp
    real_restart = OmoImportTests.real_restart
    write_omo = OmoImportTests.write_omo

    NAME = "demo-1234"

    def populate_schema_one(self):
        """A populated v1.1.x-shaped install: one configured project, one registered project row, one imported role."""
        import management
        (self.root / "config.json").write_text(json.dumps({"projects": [
            {"name": self.NAME, "repo": "example-owner/demo", "enabled": True}]}))
        self.write_omo(preset_doc("main", {"fixer": {"model": "example-provider/omo-fixer"}}))
        db = self.state / storage.DB_NAME
        for stale in (db, *(Path(f"{db}{suffix}") for suffix in ("-wal", "-shm"))):
            stale.unlink(missing_ok=True)
        schema_one_database(db)
        self.db = db
        self.management = management

    def test_stopped_upgrade_reads_as_pending_then_activates_with_project_and_roles_intact(self):
        self.populate_schema_one()
        import lifecycle_projects
        # Inactive, schema 1: the read views answer pending, with no 500 and no empty project list.
        self.assertEqual(lifecycle_projects.database_state(self.db), "pending_migration")
        rows = self.management.projects(self.root, now=1_000_000.0)
        self.assertEqual([(r["name"], r["state"]) for r in rows], [(self.NAME, "unknown")])
        self.assertEqual(self.management.status(self.root, now=1_000_000.0)["database"]["state"], "pending_migration")
        # The controller's locked activation migrates the schema and imports the preset role.
        self.real_restart()
        with mock.patch.object(ctl.subprocess, "run", return_value=mock.Mock(returncode=0)):
            store = ctl.activate_in_process(self.state, {"projects": []}, self.lock)
        store.close()
        # Active: the views are normal, the project still lists, and the imported role survived the upgrade.
        self.assertEqual(lifecycle_projects.database_state(self.db), "normal")
        self.assertEqual(storage.read_role_models(self.db)["fixer"]["model"], "example-provider/omo-fixer")
        self.assertEqual(self.management.status(self.root, now=1_000_000.0)["database"]["state"], "normal")
        self.assertEqual([r["name"] for r in self.management.projects(self.root, now=1_000_000.0)], [self.NAME])


if __name__ == "__main__":
    unittest.main()
