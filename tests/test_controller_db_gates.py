"""controller.db gates: fail-closed admission, cross-process quota writes, --check, budget flush, status freshness.

Offline. Nothing here starts OpenCode, calls GitHub or a provider, or touches the installed controller.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import managed_runtime  # noqa: E402
import native_agents  # noqa: E402
import controller_db as cdb
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
for entry in (str(ROOT), str(TESTS)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import ai_quota  # noqa: E402
import github_api as gapi  # noqa: E402
import lifecycle as lc  # noqa: E402
import lifecycle_legacy  # noqa: E402
import lifecycle_projects  # noqa: E402
import storage  # noqa: E402
from controller_db import ensure_db, read_quota, seed_budget  # noqa: E402
import controller_base  # noqa: E402
import controller_config  # noqa: E402
import controller_worker  # noqa: E402

MODEL = ("acme", "model-x", "default")


def _tmp_state(prefix: str) -> Path:
    """A private temporary directory, removed after the test."""
    return Path(tempfile.mkdtemp(prefix=prefix))


class MissingDatabaseFailsClosedTests(unittest.TestCase):
    """A missing or unreadable controller.db is never an open quota gate (paid admission fails closed)."""

    def setUp(self):
        self.base = _tmp_state("gate-missing-")
        self.addCleanup(shutil.rmtree, self.base, True)
        self.db = self.base / "state" / storage.DB_NAME
        self.db.parent.mkdir(parents=True)

    def test_missing_database_denies_paid_admission(self):
        self.assertFalse(self.db.exists())
        with ai_quota.paid_admission(self.db) as admitted:
            self.assertFalse(admitted)

    def test_present_database_with_empty_quota_is_open(self):
        # The valid open state: a real database whose quota tables are empty.
        ensure_db(self.db)
        with ai_quota.paid_admission(self.db) as admitted:
            self.assertTrue(admitted)

    def test_unreadable_database_denies_paid_admission(self):
        self.db.write_bytes(b"not a sqlite database at all")
        with ai_quota.paid_admission(self.db) as admitted:
            self.assertFalse(admitted)

    def test_missing_database_is_not_created_by_admission_checks(self):
        with ai_quota.paid_admission(self.db) as admitted:
            self.assertFalse(admitted)
        self.assertFalse(self.db.exists(), "a read-only admission check must never create controller.db")


class TwoProcessQuotaWriteTests(unittest.TestCase):
    """Two real processes merge into one controller.db through the admission flock: no lost update."""

    CHILD = (
        "import sys\n"
        "sys.path[:0] = [{root!r}, {tests!r}]\n"
        "import threading\n"
        "from pathlib import Path\n"
        "import ai_quota\n"
        "db = Path(sys.argv[1]); slot = sys.argv[2]; rounds = int(sys.argv[3])\n"
        "coord = ai_quota.QuotaCoordinator(db, threading.Lock())\n"
        "for i in range(rounds):\n"
        "    coord.report_failures(slot, [{{'model': ['acme', 'model-x', 'default'],\n"
        "                                 'terminal_id': slot + '-' + str(i)}}])\n"
    )

    def _run_children(self, db: Path, rounds: int):
        code = self.CHILD.format(root=str(ROOT), tests=str(TESTS))
        procs = [subprocess.Popen([sys.executable, "-c", code, str(db), slot, str(rounds)],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                 for slot in ("project:one", "project:two")]
        for proc in procs:
            _out, err = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, err)

    def test_concurrent_processes_lose_no_source_update(self):
        base = _tmp_state("gate-two-proc-")
        self.addCleanup(lambda: shutil.rmtree(base, True))
        db = base / "state" / storage.DB_NAME
        ensure_db(db)
        self._run_children(db, rounds=6)
        state = read_quota(db)
        for slot in ("project:one", "project:two"):
            self.assertIn(slot, state["sources"], f"{slot} update was lost")
            self.assertTrue(state["sources"][slot]["reports"], f"{slot} reports were lost")
        # Each slot keeps its own latest batch (one terminal id per slot, the last round).
        self.assertEqual(state["sources"]["project:one"]["reports"][0]["terminal_id"], "project:one-5")
        self.assertEqual(state["sources"]["project:two"]["reports"][0]["terminal_id"], "project:two-5")


class CheckCreatesNoDatabaseTests(unittest.TestCase):
    """`autonomy-controller.py --check` validates and writes nothing: it must not create controller.db."""

    def test_check_returns_before_any_database_write(self):
        spec = importlib.util.spec_from_file_location("ac_check", str(ROOT / "autonomy-controller.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        base = _tmp_state("gate-check-")
        self.addCleanup(lambda: shutil.rmtree(base, True))
        state_dir = base / "state"
        config = {"state_dir": str(state_dir), "projects": []}
        config_path = base / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        with mock.patch.object(mod, "DEFAULT_STATE", state_dir), \
             mock.patch.object(mod, "INSTALL_ROOT", base), \
             mock.patch.object(sys, "argv", ["autonomy-controller.py", "--config", str(config_path), "--check"]), \
             mock.patch.object(controller_config, "validate_config", lambda cfg: None), \
             mock.patch.object(mod, "activate_in_process", side_effect=AssertionError("--check must not activate")):
            rc = mod.main()
        self.assertEqual(rc, 0)
        self.assertFalse((state_dir / storage.DB_NAME).exists(), "--check must not create controller.db")


class BudgetFlushStorageErrorTests(unittest.TestCase):
    """A storage failure while persisting the GitHub budget is warned about and never raised."""

    def test_flush_storage_error_warns_and_does_not_raise(self):
        base = _tmp_state("gate-flush-")
        self.addCleanup(lambda: shutil.rmtree(base, True))
        db = base / storage.DB_NAME
        ensure_db(db)
        store = storage.Store(db)
        self.addCleanup(store.close)
        budget = gapi.Budget(clock=lambda: 1000.0, runner=lambda argv, **kw: (0, "{}", ""))
        budget.configure(store, stop=threading.Event())
        with budget._cv:
            budget._save(force=True)
        with mock.patch.object(storage.Store, "write", side_effect=storage.StorageError("disk full")), \
             self.assertLogs(gapi.LOG, level=logging.WARNING) as logs:
            budget._flush()  # must not raise
        self.assertTrue(any("Cannot persist GitHub API state" in line for line in logs.output), logs.output)


class LegacyHoldTests(unittest.TestCase):
    """#127 V2 2d item 2: a V1.1 marker named by the pending retirement request is never observed or interrupted.

    The hold matches the request entry by identity (row id, session id, start), never by project name, so a renamed
    project stays held. Nothing here reaches the managed runtime: observe_pending is mocked and must not be called.
    """

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("ac_hold", str(ROOT / "autonomy-controller.py"))
        cls.ctl = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.ctl)

    def setUp(self):
        self.base = _tmp_state("gate-hold-")
        self.addCleanup(shutil.rmtree, self.base, True)
        self.state = self.base / "state"
        self.state.mkdir(mode=0o700)
        cfg = {"name": "app", "repo": "example-owner/app", "directory": str(self.base / "checkout"),
               "project_owner": "example-owner", "project_number": 7}
        glob = {"state_dir": str(self.state), "wrapper": str(self.base / "wrapper"),
                "opencode": str(self.base / "oc"), "poll_seconds": 300}
        cdb.register_project(self.state, "app", "example-owner/app", self.base / "checkout")
        cdb.seed_marker(self.state, "app", {"title": "app cycle", "session_id": "ses_app", "status": "running",
                                            "started": 1000.0, "pid": 99999999})
        self.worker = controller_worker.ProjectWorker(cfg, glob, threading.Event(), threading.Lock())
        self.addCleanup(self.worker.close)
        self.worker.state.pdir.mkdir(parents=True, exist_ok=True)
        ensure_db(self.state / storage.DB_NAME)
        # #127 F/D1: the hold tests measure the held-marker path; all roles assigned, so the unassigned pause is not it.
        cdb.assign_roles(self.state / storage.DB_NAME)

    def identity(self, name="app"):
        store = storage.Store(self.state / storage.DB_NAME, readonly=True)
        try:
            row = store.load_execution(name)
        finally:
            store.close()
        return {"name": name, "execution_id": row["id"], "session_id": row["session_id"],
                "started_at": row["started_at"]}

    def request(self, entries):
        lifecycle_legacy.write_legacy_request(self.base, "a1b2c3d4e5f60718", entries)

    def test_a_named_marker_is_never_observed_interrupted_or_cleared(self):
        self.request([self.identity()])
        with mock.patch.object(self.worker.execution, "observe_pending") as observe, \
             mock.patch.object(self.worker.execution, "clear_verified_unstarted_marker") as clear, \
             mock.patch.object(self.worker.execution, "memory_gate") as gate, \
             mock.patch.object(self.worker.execution, "interrupt_memory_session") as interrupt, \
             mock.patch.object(self.worker.execution, "ensure_unsafe_group_gone"), \
             mock.patch.object(self.worker.workflow, "reconcile_legacy_workflow_issues"), \
             mock.patch.object(self.worker, "_cycle", side_effect=AssertionError("cycle ran for a held project")) as cycle:
            self.assertEqual(self.worker.one_iteration(), controller_base.QUOTA_POLL_SECONDS)
            self.assertTrue(self.worker.execution.wrapper_failed(), "a held project defers; it is not a clean failure")
        cycle.assert_not_called()
        observe.assert_not_called()
        clear.assert_not_called()
        gate.assert_not_called()
        interrupt.assert_not_called()

    def test_the_hold_follows_identity_so_a_renamed_project_stays_held(self):
        self.request([self.identity()])
        store = storage.Store(self.state / storage.DB_NAME)
        try:
            with store.write() as tx:
                tx.conn.execute("UPDATE projects SET name = 'app-renamed' WHERE name = 'app'")
        finally:
            store.close()
        # The renamed row is still the request's identity: the hold names it under its new name.
        self.assertIsNotNone(self._held_under('app-renamed'))
        # Under the old name no row remains, so the worker (which looks up its own name) has nothing to hold.
        self.assertIsNone(self._held_under('app'))

    def _held_under(self, name):
        store = storage.Store(self.state / storage.DB_NAME, readonly=True)
        try:
            return lc.legacy_hold(self.base, store, name)
        finally:
            store.close()

    def test_a_marker_the_request_does_not_name_is_not_held(self):
        self.request([{**self.identity(), "execution_id": 999999}])  # a different identity: the normal path runs
        self.assertIsNone(self.worker.state.legacy_hold_reason())
        with mock.patch.object(self.worker.execution, "observe_pending", return_value={"state": "settled"}) as observe:
            self.worker.execution.wrapper_failed()
        observe.assert_called()

    def test_without_a_request_nothing_is_held(self):
        self.assertIsNone(self.worker.state.legacy_hold_reason())

    def test_a_missing_database_holds_a_request_bearing_project_without_raising(self):
        # Fail closed, and without a crash: a request names this project, but its database is gone. The hold must not
        # reach notice(), which opens controller.db for writing and would raise the same error out of the gate.
        import lifecycle_legacy
        lifecycle_legacy.write_legacy_request(self.base, "a1b2c3d4e5f60718", [
            {"name": "app", "execution_id": 1, "session_id": "ses_a", "started_at": 1000.0}])
        self.worker.state.state_home.joinpath("controller.db").unlink()
        self.assertEqual(self.worker.state.legacy_hold_reason(), "store unreadable")

    def test_no_request_and_no_database_holds_nothing_and_opens_no_store(self):
        # A project with no request never needs the database for the hold, so a missing controller.db is not a hold.
        self.worker.state.state_home.joinpath("controller.db").unlink()
        self.assertIsNone(self.worker.state.legacy_hold_reason())

    def test_failed_boot_never_wraps_a_held_v1_1_marker_but_still_wraps_a_normal_v2_marker(self):
        # #127 V2 2d (G1): the failed-boot path reaches interrupt_memory_session without the hold check of one_iteration.
        # Here "app" holds a V1.1 marker the request names; "other" has an ordinary V2 marker and no request entry. The
        # wrapper (subprocess.run) must run for "other" only. Both workers go through _interrupt_owned_at_failed_boot.
        self.request([self.identity()])  # "app" is held
        other_base = _tmp_state("gate-hold-other-")
        self.addCleanup(shutil.rmtree, other_base, True)
        other_state = other_base / "state"
        other_state.mkdir(mode=0o700)
        other_cfg = {"name": "other", "repo": "example-owner/other", "directory": str(other_base / "checkout"),
                     "project_owner": "example-owner", "project_number": 8}
        other_glob = {"state_dir": str(other_state), "wrapper": str(other_base / "wrapper"),
                      "opencode": str(other_base / "oc"), "poll_seconds": 300}
        cdb.register_project(other_state, "other", "example-owner/other", other_base / "checkout")
        cdb.seed_marker(other_state, "other", {"title": "other cycle", "session_id": "ses_other", "status": "running",
                                               "started": 1000.0, "pid": 99999999})
        other = controller_worker.ProjectWorker(other_cfg, other_glob, threading.Event(), threading.Lock())
        self.addCleanup(other.close)
        other.state.pdir.mkdir(parents=True, exist_ok=True)
        ensure_db(other_state / storage.DB_NAME)
        built = {"app": self.worker, "other": other}
        wrapper_calls = []

        def fake_run(argv, *a, **kw):
            wrapper_calls.append((kw.get("cwd"), argv[-1]))
            return mock.Mock(returncode=0)

        with mock.patch.object(controller_worker, "ProjectWorker", side_effect=lambda p, *a: built[p]), \
             mock.patch.object(self.ctl.subprocess, "run", side_effect=fake_run):
            self.ctl._interrupt_owned_at_failed_boot(["app", "other"], {}, threading.Event(), threading.Lock())
        self.assertEqual(wrapper_calls, [(other.state.directory, "--interrupt-owned")],
                         "the wrapper runs for the V2 marker only, never for the held V1.1 marker")
        self.assertEqual(self.worker.state.db.load_runtime("app").get("memory_interrupt_pending"), None,
                         "a held project's interrupt flag is not written")


class BusyStoreDoesNotStopControllerTests(unittest.TestCase):
    """A busy or failing controller.db must not stop the controller: the checkpoint is retained and the loop continues.

    The main loop's quota tick and the wrapper_failed path both catch StorageError (StorageBusy included).
    """

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("ac_busy", str(ROOT / "autonomy-controller.py"))
        cls.ctl = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.ctl)

    def setUp(self):
        self.base = _tmp_state("gate-busy-")
        self.addCleanup(shutil.rmtree, self.base, True)
        self.state = self.base / "state"
        self.state.mkdir(mode=0o700)
        cfg = {"name": "app", "repo": "example-owner/app", "directory": str(self.base / "checkout"),
               "project_owner": "example-owner", "project_number": 7}
        glob = {"state_dir": str(self.state), "wrapper": str(self.base / "wrapper"),
                "opencode": str(self.base / "oc"), "poll_seconds": 300}
        cdb.register_project(self.state, "app", "example-owner/app", self.base / "checkout")
        self.worker = controller_worker.ProjectWorker(cfg, glob, threading.Event(), threading.Lock())
        self.addCleanup(self.worker.close)
        self.worker.state.pdir.mkdir(parents=True, exist_ok=True)
        ensure_db(self.state / storage.DB_NAME)
        # #127 F/D1: these tests measure the observation and busy-store paths, so every role is assigned (a configured
        # install). Without it the unassigned-roles pause decides first, which is correct but not what they test.
        cdb.assign_roles(self.state / storage.DB_NAME)

    def test_wrapper_failed_with_busy_store_retains_checkpoint_and_returns_true(self):
        cdb.seed_marker(self.worker.state.state_home, self.worker.state.name, {"started": 1.0, "status": "running"})
        busy = storage.StorageBusy("controller database busy: test")
        with mock.patch.object(self.worker.execution, "observe_pending", side_effect=busy), \
             mock.patch.object(self.worker.state, "notice") as notice:
            self.assertTrue(self.worker.execution.wrapper_failed(), "a busy store must defer, not report a clean failure")
        notice.assert_called_once()
        self.assertEqual(notice.call_args.args[0], "pending-observation")

    def test_wrapper_failed_with_busy_marker_read_defers_not_clean_failure(self):
        # The marker read itself (has_marker) is inside the same catch: a busy store there must also defer.
        busy = storage.StorageBusy("controller database busy: marker read")
        with mock.patch.object(self.worker.state, "has_marker", side_effect=busy), \
             mock.patch.object(self.worker.state, "notice") as notice:
            self.assertTrue(self.worker.execution.wrapper_failed(), "a busy marker read must defer, not report a clean failure")
        self.assertEqual(notice.call_args.args[0], "pending-observation")

    def test_failed_boot_cleanup_isolates_a_project_whose_marker_read_fails(self):
        # One project's failing marker read must not skip the other project's interruption or any close().
        bad, good = mock.MagicMock(name="bad"), mock.MagicMock(name="good")
        bad.state.name, good.state.name = "bad", "good"
        bad.state.has_marker.side_effect = storage.StorageBusy("busy: bad marker")
        good.state.has_marker.return_value = True
        built = {"bad": bad, "good": good}
        with mock.patch.object(controller_worker, "ProjectWorker", side_effect=lambda p, *a: built[p]):
            self.ctl._interrupt_owned_at_failed_boot(["bad", "good"], {}, threading.Event(), threading.Lock())
        good.execution.interrupt_memory_session.assert_called_once_with()
        bad.execution.interrupt_memory_session.assert_called_once_with()  # has=True on the failed read: --interrupt-owned decides
        bad.close.assert_called_once_with()
        good.close.assert_called_once_with()

    def test_failed_boot_cleanup_survives_a_worker_that_cannot_open(self):
        good = mock.MagicMock(name="good")
        good.state.name = "good"
        good.state.has_marker.return_value = True

        def build(project, *a):
            if project == "broken":
                raise RuntimeError("cannot open")
            return good
        with mock.patch.object(controller_worker, "ProjectWorker", side_effect=build):
            self.ctl._interrupt_owned_at_failed_boot(["broken", "good"], {}, threading.Event(), threading.Lock())
        good.execution.interrupt_memory_session.assert_called_once_with()
        good.close.assert_called_once_with()

    def test_quota_tick_busy_is_in_the_main_loop_catch_set(self):
        # The main loop catches quota.tick failures with this exact tuple (controller_quota.shared_quota_step).
        # StorageBusy must be a member, or a busy database would raise out of the controller loop.
        source = (ROOT / "controller_quota.py").read_text(encoding="utf-8")
        self.assertIn("except (OSError,ValueError,controller_base.ControllerError,storage.StorageError,sqlite3.Error):", source)
        self.assertTrue(issubclass(storage.StorageBusy, storage.StorageError))


class StatusSavedAtFreshnessTests(unittest.TestCase):
    """`saved_at` drives the status freshness word: fresh within the window, stale beyond it, unknown when absent."""

    def setUp(self):
        base = _tmp_state("gate-status-")
        self.addCleanup(lambda: shutil.rmtree(base, True))
        self.db = base / storage.DB_NAME
        ensure_db(self.db)
        self.now = 100_000.0

    def _text(self):
        return "\n".join(lifecycle_projects.github_api_lines(self.db, now=self.now))

    def test_fresh_stale_and_unknown_follow_saved_at(self):
        seed_budget(self.db, {"saved_at": self.now - 10, "resources": {}, "cooldowns": {}, "failures": {},
                              "counters": {}})
        self.assertIn("github api state: fresh", self._text())
        seed_budget(self.db, {"saved_at": self.now - lifecycle_projects.GITHUB_API_STALE_SECONDS - 60, "resources": {},
                              "cooldowns": {}, "failures": {}, "counters": {}})
        self.assertIn("github api state: stale", self._text())
        seed_budget(self.db, {"resources": {}, "cooldowns": {}, "failures": {}, "counters": {}})
        self.assertIn("github api state: unknown", self._text())

    def test_missing_database_reports_unknown_without_creating_it(self):
        missing = self.db.with_name("absent.db")
        text = "\n".join(lifecycle_projects.github_api_lines(missing, now=self.now))
        self.assertIn("unknown (no state recorded yet)", text)
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()


class NativeRoleDispatchTests(unittest.TestCase):
    """#127 slice 2 B1 (controller side): while a native role has no model, no paid run is dispatched, no retry failure
    is counted, and one notice names the roles. Deterministic work is not touched here. Offline: the wrapper is never
    started (subprocess is mocked and must not be called), and no GitHub or provider call is made.

    The managed config is read where the wrapper reads it: state_home.parent/state/runtime/config/opencode.json.
    """

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("ac_roles", str(ROOT / "autonomy-controller.py"))
        cls.ctl = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.ctl)

    def setUp(self):
        self.base = _tmp_state("gate-roles-")
        self.addCleanup(shutil.rmtree, self.base, True)
        self.state = self.base / "state"
        self.state.mkdir(mode=0o700)
        self.managed = self.state / "runtime" / "config" / "opencode.json"
        self.managed.parent.mkdir(parents=True)
        self.managed.write_text(json.dumps({"mcp": {"servers": {}}}), encoding="utf-8")
        cfg = {"name": "app", "repo": "example-owner/app", "directory": str(self.base / "checkout"),
               "project_owner": "example-owner", "project_number": 7}
        glob = {"state_dir": str(self.state), "wrapper": str(self.base / "wrapper"),
                "opencode": str(self.base / "oc"), "poll_seconds": 300}
        cdb.register_project(self.state, "app", "example-owner/app", self.base / "checkout")
        self.worker = controller_worker.ProjectWorker(cfg, glob, threading.Event(), threading.Lock())
        self.addCleanup(self.worker.close)
        self.worker.state.pdir.mkdir(parents=True, exist_ok=True)
        ensure_db(self.state / storage.DB_NAME)

    def assign(self, roles, default=None):
        store = storage.Store(self.state / storage.DB_NAME)
        try:
            with store.write() as tx:
                for role in roles:
                    tx.set_role_model(role, "fixture/fixture", None)
        finally:
            store.close()
        doc = {"mcp": {"servers": {}}}
        if default:
            doc["model"] = default
        self.managed.write_text(json.dumps(doc), encoding="utf-8")

    def notices(self):
        store = storage.Store(self.state / storage.DB_NAME, readonly=True)
        try:
            return store.load_notices("app")
        finally:
            store.close()

    def test_unassigned_roles_pause_paid_work_with_a_reason_and_one_notice(self):
        self.assign(native_agents.ROLES[:4])  # explorer has no model
        reason = self.worker.state.roles_unassigned_reason()
        self.assertEqual(reason, "native roles without a model: explorer")
        message = self.notices()["roles-unassigned"]["message"]
        self.assertIn("autocontroller roles set ROLE MODEL", message)
        self.assertIn("paid work paused", message)

    def test_a_run_is_refused_before_any_process_starts_and_counts_no_failure(self):
        self.assign([])
        with mock.patch.object(self.ctl.subprocess, "Popen", side_effect=AssertionError("a process started")) as popen, \
             mock.patch.object(self.worker.state, "retry", side_effect=AssertionError("a retry was counted")) as retry:
            rc, _tail = self.worker.execution.run_wrapper("prompt", "issue", 12)
            # #127 F3: the role pause uses the shared pause code (76), not the generic defer code (75).
            self.assertEqual(rc, managed_runtime.PAUSE_EXIT)
            self.assertTrue(self.worker.execution.wrapper_failed(), "the caller defers: nothing is counted as a failure")
        popen.assert_not_called()
        retry.assert_not_called()

    def test_d1_a_held_marker_with_unassigned_roles_counts_no_failure_whatever_it_observes(self):
        # #127 F/D1: a held marker does not change the refusal. run_wrapper returns 75 without starting anything, so
        # the caller must defer whatever the marker's observation says. A `stopped` observation (what the M1 run
        # measured) must not be read as a failure that retry() counts.
        self.assign([])
        cdb.seed_marker(self.state, "app", {"session_id": "ses_held", "agent": "orchestrator",
                                            "model": "fixture/fixture", "title": "held", "status": "running"})
        self.assertTrue(self.worker.state.has_marker())
        stopped = {"state": "stopped", "complete": True}
        with mock.patch.object(self.worker.execution, "observe_pending", return_value=stopped), \
             mock.patch.object(self.worker.state, "retry", side_effect=AssertionError("a retry was counted")):
            rc, _tail = self.worker.execution.run_wrapper("prompt", "issue", 12)
            self.assertEqual(rc, managed_runtime.PAUSE_EXIT)  # #127 F3: the pause code, not the generic 75
            self.assertTrue(self.worker.execution.wrapper_failed(), "a held marker with unassigned roles is deferred, not failed")

    def test_f3_the_pause_code_is_one_shared_constant(self):
        # The wrapper and the controller use the same number, defined once in managed_runtime.
        import managed_runtime
        self.assertEqual(managed_runtime.PAUSE_EXIT, 76)
        self.assertEqual(managed_runtime.PAUSE_EXIT, 76)

    def test_f3_a_pause_on_a_held_recovery_root_does_not_consume_the_recovery_budget(self):
        # #127 slice 2 F3: the recovery budget counts admitted same-root attempts only. A pause (76) starts nothing, so
        # the count, the evidence signature and any fresh-root request stay exactly as they were.
        self.assign([])
        cdb.seed_marker(self.state, "app", {"session_id": "ses_held", "agent": "orchestrator",
                                            "model": "fixture/fixture", "title": "held", "status": "running",
                                            "resume_attempts": 1})
        record = {"task": "issue:12", "phase": "code", "evidence": {"head": "a" * 40, "status": "sig-1"}, "count": 1}
        self.worker.budget.set_recovery_record(dict(record))
        before = self.worker.budget.recovery_record()
        with mock.patch.object(self.worker.budget, "count_recovery_attempt",
                               side_effect=AssertionError("a pause was counted as a recovery attempt")), \
             mock.patch.object(self.worker.budget, "admit_recovery",
                               side_effect=AssertionError("a pause was admitted to the recovery budget")), \
             mock.patch.object(self.worker.budget, "request_fresh_root",
                               side_effect=AssertionError("a pause requested a fresh root")):
            rc, _tail = self.worker.execution.run_wrapper("prompt", "issue", 12, phase="code")
        self.assertEqual(rc, managed_runtime.PAUSE_EXIT)
        self.assertEqual(self.worker.budget.recovery_record(), before, "the pause leaves the recovery budget untouched")

    def test_a_default_model_clears_the_pause(self):
        self.assign([], default="fixture/fixture")
        self.assertIsNone(self.worker.state.roles_unassigned_reason())

    def test_assignment_resumes_on_the_next_cycle_without_waiting_out_a_backoff(self):
        self.assign([])
        self.assertIsNotNone(self.worker.state.roles_unassigned_reason())
        # Paused: no retry is counted, so no backoff entry exists to wait out.
        self.assertEqual(self.worker.state.retry_map(), {}, "the pause counts no retry")
        self.assign(native_agents.ROLES)
        self.assertIsNone(self.worker.state.roles_unassigned_reason())
        self.assertFalse(self.worker.execution.wrapper_failed(), "a fully assigned project is not deferred by roles")
        self.assertTrue(self.worker.state.project_retry_due("issue:12"), "no backoff holds the run after assignment")

    def test_an_unreadable_managed_config_pauses_paid_work_and_names_the_cause(self):
        self.assign(native_agents.ROLES)
        self.managed.write_text("{not json", encoding="utf-8")
        reason = self.worker.state.roles_unassigned_reason()
        self.assertIsNotNone(reason)
        self.assertIn("native roles cannot be checked", reason)

    def test_a_schema_one_database_pauses_paid_work(self):
        self.assign(native_agents.ROLES)
        conn = sqlite3.connect(self.state / storage.DB_NAME)
        try:
            conn.execute("DROP TABLE role_models")
            conn.commit()
        finally:
            conn.close()
        self.assertIn("no role table", self.worker.state.roles_unassigned_reason())
