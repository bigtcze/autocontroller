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

import test_controller_readiness as readiness  # noqa: F401  (puts the repository on sys.path)
import storage

ctl = readiness.ctl


def schema_one_database(path: Path) -> None:
    """A real schema-1 database: create the current one, then drop the table the upgrade adds."""
    storage.create_database(path, origin="v1-json", now=1.0)
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE role_models")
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
        self.omo = self.home / ".config" / "opencode" / ctl.OMO_CONFIG_NAME
        self.omo.parent.mkdir(parents=True)
        env = {"HOME": str(self.home)}
        patches = [mock.patch.dict(os.environ, env), mock.patch.object(ctl, "DEFAULT_HOME", self.home),
                   mock.patch.object(ctl, "INSTALL_ROOT", self.root),
                   mock.patch.object(storage, "retire_legacy", return_value=[])]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop(ctl.OMO_PRESET_ENV, None)
        os.environ.pop("XDG_CONFIG_HOME", None)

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
        target = xdg / "opencode" / ctl.OMO_CONFIG_NAME
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps(preset_doc("main", {"explorer": {"model": "example-provider/xdg"}})))
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg)}):
            self.assertEqual(self.activate_upgrade()["explorer"]["model"], "example-provider/xdg")

    def test_missing_or_unreadable_omo_file_imports_nothing_and_does_not_fail_activation(self):
        self.assertEqual(self.activate_upgrade(), {})  # no file at all
        self.write_omo(b"{not json")
        self.assertEqual(self.activate_upgrade(), {})

    def test_a_database_built_from_legacy_state_imports_the_omo_roles(self):
        # No controller.db yet: activation builds it (schema 2 from the start), so the OMO roles must land too.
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

    def test_empty_config_imports_nothing_and_does_not_fail_activation(self):
        self.write_omo({})
        self.assertEqual(self.activate_upgrade(), {})

    def test_unexpected_import_failure_is_logged_and_does_not_fail_activation(self):
        self.write_omo(preset_doc("main", {"fixer": {"model": "example-provider/fix"}}))
        with mock.patch.object(ctl, "omo_role_models", side_effect=RuntimeError("boom")):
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

    def test_the_environment_preset_overrides_the_file_preset(self):
        doc = {"preset": "main", "presets": {"main": {"fixer": {"model": "example-provider/main"}},
                                             "alt": {"fixer": {"model": "example-provider/alt"}}}}
        self.write_omo(doc)
        with mock.patch.dict(os.environ, {ctl.OMO_PRESET_ENV: "alt"}):
            self.assertEqual(self.activate_upgrade()["fixer"]["model"], "example-provider/alt")


if __name__ == "__main__":
    unittest.main()
