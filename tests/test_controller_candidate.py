"""Candidate mode, in-process activation and legacy retirement (issue #95 slice 3d, design D6 items 1, 2, 5, 7).

Offline. autonomy-controller.py runs in-process with the MainReadinessTest patching (fake Engram runtime, fake
workers, no-wait poll). No GitHub, OpenCode, systemctl or the installed controller is touched. Each test owns a
temporary install root and a copy of the checked-in v1.0.0 state.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
for entry in (str(ROOT), str(TESTS)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import storage  # noqa: E402
import test_controller_readiness as readiness  # noqa: E402
import controller_activation  # noqa: E402
import controller_config  # noqa: E402
import controller_worker  # noqa: E402

ctl = readiness.ctl
FIXTURE = TESTS / "fixtures" / "state_v1_0_0"
LEGACY_FILES = ("ai-cooldown.json", "projects/alpha/cycle.json", "projects/alpha/cycle.pending",
                "projects/alpha/retries.json", "projects/alpha/release.json", "projects/alpha/notices.json",
                "projects/alpha/worker-backoff.json", "projects/alpha/memory-grant.json", "memory/metrics.json")


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class RecordingEvent(readiness.NoWaitEvent):
    """NoWaitEvent that remembers itself, so the harness can set the controller's own stop event."""
    created: list = []

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        RecordingEvent.created.append(self)


class ActivationLockTest(unittest.TestCase):
    """Fix 1: activation takes lifecycle.lock exclusively and non-blocking; a held lock is a busy candidate, not a race."""

    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("ac_lock", str(ROOT / "autonomy-controller.py"))
        self.ctl = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.ctl)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.lock = self.root / storage.LIFECYCLE_LOCK_NAME
        # Activation may import OMO roles and queue a runtime restart (issue #118, B1). Isolate both: never read the
        # developer's OMO config and never reach systemctl.
        for patch in (mock.patch.object(self.ctl, "restart_managed_runtime", lambda: None),
                      mock.patch.object(controller_config, "omo_config_path", lambda: self.root / "no-omo.json")):
            patch.start()
            self.addCleanup(patch.stop)

    def hold(self):
        import fcntl
        self.lock.write_text("")
        fd = os.open(self.lock, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd

    def test_held_lock_raises_busy_and_builds_no_database(self):
        import fcntl
        fd = self.hold()
        with mock.patch.object(storage, "activate", side_effect=AssertionError("must not activate")):
            with self.assertRaises(controller_activation.ActivationBusy):
                self.ctl.activate_in_process(self.state, {"projects": []}, self.lock)
        self.assertFalse((self.state / storage.DB_NAME).exists())
        fcntl.flock(fd, fcntl.LOCK_UN)

    def test_free_lock_is_taken_during_activation_and_released_after(self):
        import fcntl
        seen = {}

        def probe(state_dir, config, *, install_root, lock_held_by_caller=False, owe_role_import=False):
            # While activation runs, the lock is held by this process: a second non-blocking taker must fail.
            fd = os.open(self.lock, os.O_RDONLY)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    seen["held"] = False
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except BlockingIOError:
                    seen["held"] = True
            finally:
                os.close(fd)
            seen["caller"] = lock_held_by_caller
            storage.create_database(state_dir / storage.DB_NAME, origin="v1-json", now=1.0)
            return {"projects": 0}
        self.lock.write_text("")
        with mock.patch.object(storage, "activate", side_effect=probe), \
             mock.patch.object(storage, "retire_legacy", return_value=[]):
            store = self.ctl.activate_in_process(self.state, {"projects": []}, self.lock)
            store.close()
        self.assertTrue(seen["held"], "activation holds lifecycle.lock while it runs")
        self.assertTrue(seen["caller"], "activate() is told the caller holds the lock")
        fd = os.open(self.lock, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # released after activation: no BlockingIOError
        fcntl.flock(fd, fcntl.LOCK_UN)

    def test_activation_retires_the_marker_a_legacy_request_names_before_workers_start(self):
        # #127 V2 2d: the request is processed inside activation, under lifecycle.lock, so no worker can see the marker.
        import controller_db as cdb
        import lifecycle_legacy
        self.lock.write_text("")
        config = {"projects": [{"name": "alpha", "repo": "example-owner/alpha", "directory": str(self.root / "checkout"),
                                "enabled": False}]}
        cdb.register_project(self.state, "alpha", "example-owner/alpha", self.root / "checkout")
        cdb.seed_marker(self.state, "alpha", {"title": "alpha cycle", "session_id": "ses_alpha", "status": "running",
                                              "started": 1000.0, "pid": 99999999})
        store = storage.Store(self.state / storage.DB_NAME)
        try:
            row = store.load_execution("alpha")
        finally:
            store.close()
        lifecycle_legacy.write_legacy_request(self.root, "a1b2c3d4e5f60718", [{
            "name": "alpha", "execution_id": row["id"], "session_id": row["session_id"], "started_at": row["started_at"]}])
        store = self.ctl.activate_in_process(self.state, config, self.lock)
        try:
            self.assertIsNone(store.load_execution("alpha"))
        finally:
            store.close()
        self.assertFalse(lifecycle_legacy.legacy_request_path(self.root).exists())

    def test_a_database_the_wizard_created_before_the_first_start_activates_and_syncs_its_projects(self):
        # #126 B1: the web/CLI wizard creates controller.db on a fresh install (lifecycle_database._create_fresh_database). The
        # controller's first start then finds an existing current-schema database: no legacy import, no OMO role import,
        # no runtime restart, but its config projects are still registered.
        import lifecycle
        self.lock.write_text("")
        config = {"projects": [{"name": "example-project", "repo": "example-owner/example-project",
                                "directory": str(self.root / "checkout"), "enabled": True}]}
        (self.root / "checkout").mkdir()
        (self.root / "config.json").write_text(json.dumps(config), encoding="utf-8")
        lifecycle.write_role(self.root, "oracle", None)  # the first wizard write: creates the database
        self.assertTrue((self.state / storage.DB_NAME).exists())
        with mock.patch.object(self.ctl, "restart_managed_runtime", side_effect=AssertionError("no restart")) as restart:
            store = self.ctl.activate_in_process(self.state, config, self.lock)
        try:
            with store.read() as conn:
                names = [row[0] for row in conn.execute("SELECT name FROM projects WHERE removed_at IS NULL")]
        finally:
            store.close()
        restart.assert_not_called()
        self.assertEqual(names, ["example-project"])

    def test_storage_pending_check_still_sees_a_real_holder_without_the_caller_flag(self):
        self.hold()
        self.assertIn("lifecycle.lock", storage.transition_pending(self.root))
        self.assertIsNone(storage.transition_pending(self.root, lock_held_by_caller=True),
                          "the caller's own lock must not refuse its own activation")


class CandidateTest(unittest.TestCase):
    """One fixture: MainReadinessTest's patching over a copy of the checked-in v1.0.0 state (no inherited cases)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="candidate-")
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        install = base / "install"
        self.state = install / "state"
        shutil.copytree(FIXTURE, self.state)
        self.state.chmod(0o700)
        config = json.loads((self.state / "config.json").read_text())
        config.pop("state_dir", None)
        for p in config["projects"]:
            p["directory"] = str(base / "repositories" / p["name"])
        self.config_path = base / "config.json"
        self.config_path.write_text(json.dumps(config))
        (install / storage.ROLLBACK_INCOMING).mkdir(parents=True)
        self.incoming = install / storage.ROLLBACK_INCOMING
        self.legacy = {rel: digest(self.state / rel) for rel in LEGACY_FILES if (self.state / rel).exists()}
        self.workers_built = []
        H = readiness.MainReadinessTest
        H.state = self.state  # the fake Runtime and FakeWorker read the marker path from here
        H.Harness.observed = []
        H.Harness.checks_before_stop = 1
        H.Harness.startup_error = None
        H.Harness.worker_initialized = True
        H.Harness.stop_event = None
        H.Harness.recorded = []  # the runtime phase records of this test only; no leak between tests
        real_worker = H.FakeWorker

        def counting(cfg, global_cfg, stop, quota_lock):
            self.workers_built.append(cfg["name"])
            return real_worker(cfg, global_cfg, stop, quota_lock)
        self.real_runtime = ctl.learning.Runtime  # before the fake replaces it below
        patches = [mock.patch.object(ctl.github_api, "API", ctl.github_api.Budget()),
                   mock.patch.object(ctl, "DEFAULT_STATE", self.state),
                   mock.patch.object(ctl, "INSTALL_ROOT", install),
                   mock.patch.object(controller_activation, "INSTALL_ROOT_LOCK", install / "lifecycle.lock"),
                   mock.patch.object(ctl.learning, "Runtime", H.FakeRuntime),
                   mock.patch.object(controller_worker, "ProjectWorker", counting),
                   mock.patch.object(ctl.threading, "Event", readiness.NoWaitEvent),
                   # A fresh controller.db would import the developer's OMO roles and restart the runtime unit (B1).
                   mock.patch.object(controller_config, "omo_config_path", lambda: install / "no-omo" / "oh-my-opencode-slim.json"),
                   mock.patch.object(ctl, "restart_managed_runtime", lambda: None),
                   mock.patch.object(sys, "argv", ["autonomy-controller.py", "--config", str(self.config_path)])]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        old_umask = os.umask(0o077)
        self.addCleanup(os.umask, old_umask)
        saved = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
        self.addCleanup(lambda: [signal.signal(s, h) for s, h in saved.items()])
        self.marker = self.state / controller_activation.CONTROLLER_READY

    def db_artifacts(self):
        return sorted(p.name for p in self.state.iterdir() if p.name.startswith(storage.DB_NAME))

    def legacy_unchanged(self):
        return {rel: digest(self.state / rel) for rel in self.legacy if (self.state / rel).exists()} == self.legacy

    def run_main(self, on_check=None, max_checks=4):
        """Runs main(). Each loop's runtime check counts; on_check(n) may return True to stop. Stops at max_checks."""
        H = readiness.MainReadinessTest
        RecordingEvent.created = []
        calls = {"n": 0}

        def stopping_check(runtime, full=False):
            calls["n"] += 1
            n = calls["n"]
            path = self.state / controller_activation.CONTROLLER_READY
            H.Harness.observed.append(json.loads(path.read_text()) if path.exists() else None)
            done = bool(on_check(n)) if on_check else False
            if done or n >= max_checks:
                RecordingEvent.created[0].set()
        with mock.patch.object(ctl.threading, "Event", RecordingEvent), \
             mock.patch.object(ctl.learning.Runtime, "check", stopping_check):
            return ctl.main()

    def test_candidate_starts_no_workers_publishes_readiness_and_writes_nothing(self):
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.workers_built, [], "a candidate constructs no worker")
        observed = readiness.MainReadinessTest.Harness.observed
        self.assertTrue(observed and observed[0] is not None, "candidate publishes ready.json")
        self.assertEqual(self.db_artifacts(), [], "candidate never creates controller.db, tmp or sidecars")
        self.assertTrue(self.legacy_unchanged(), "legacy files are byte-identical")

    def test_candidate_never_processes_a_legacy_retire_request(self):
        # #127 V2 2d: processing is an active-activation step under lifecycle.lock. A candidate boot is read-only: it
        # must not call process_legacy_request, and it must leave the request file byte-identical.
        import lifecycle
        import lifecycle_legacy
        request = lifecycle_legacy.legacy_request_path(self.state.parent)
        request.write_text('{"schema": 1, "transition_id": "a1b2c3d4e5f60718", "projects": []}')
        before = request.read_bytes()
        with mock.patch.object(lifecycle, "process_legacy_request") as process:
            self.assertEqual(self.run_main(), 0)
        process.assert_not_called()
        self.assertEqual(request.read_bytes(), before, "a candidate boot never rewrites or removes the request")

    def test_candidate_engram_startup_writes_no_metrics_and_no_database(self):
        # The real Runtime.startup runs: an upgrade success calls count(), and update_metrics must refuse (slice 3c gate).
        real_runtime = self.real_runtime
        with mock.patch.object(ctl.learning, "Runtime", real_runtime), \
             mock.patch.object(real_runtime, "startup", lambda self: self.count({"upgrade_success_total": 1})), \
             mock.patch.object(real_runtime, "metric", lambda self, healthy: None), \
             mock.patch.object(real_runtime, "close", lambda self: None):
            self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.db_artifacts(), [], "Engram startup in a candidate never creates controller.db")
        self.assertTrue(self.legacy_unchanged(), "no counter write reaches metrics.json")
        self.assertFalse((self.state / "memory" / "memory-operations.prom").exists())

    def test_transition_clear_activates_in_loop_imports_all_config_projects_and_starts_only_enabled_workers(self):
        seen = {}

        def clear_then_inspect(n):
            if n == 1:
                self.incoming.rmdir()
            if n == 2:
                seen["db"] = (self.state / storage.DB_NAME).is_file()
                seen["legacy_gone"] = not any((self.state / rel).exists() for rel in self.legacy)
                seen["projects"] = self.db_projects()
                return True
        self.assertEqual(self.run_main(on_check=clear_then_inspect), 0)
        self.assertTrue(seen["db"], "activation published controller.db in-process")
        self.assertTrue(seen["legacy_gone"], "legacy files retired after activation")
        self.assertEqual(self.workers_built, ["alpha"], "only enabled projects start workers, after activation")
        self.assertEqual(seen["projects"], ["alpha", "beta", "gamma"],
                         "config projects (disabled too) and the orphan state directory are imported")

    def test_dry_run_failure_publishes_nothing_and_writes_nothing(self):
        (self.state / "projects/alpha/cycle.json").write_text("{not json")
        self.legacy["projects/alpha/cycle.json"] = digest(self.state / "projects/alpha/cycle.json")
        self.assertEqual(self.run_main(), 2)
        self.assertFalse(self.marker.exists(), "no readiness on a dry-run failure")
        self.assertEqual(self.db_artifacts(), [], "no controller.db, tmp or sidecars")
        self.assertTrue(self.legacy_unchanged(), "legacy files are unchanged")

    def build_db(self):
        """Activate the fixture in the test process (incoming removed first) and restore the pending transition."""
        self.incoming.rmdir()
        config = json.loads(self.config_path.read_text())
        storage.activate(self.state, config, install_root=self.state.parent)
        storage.Store(self.state / storage.DB_NAME).close()  # one writable open, as production does (WAL mode)
        self.incoming.mkdir()

    def test_crash_after_replace_retires_leftovers_and_never_reimports(self):
        self.build_db()
        self.incoming.rmdir()
        stale = {"kind": "issue", "number": 999, "url": "https://github.com/example-owner/alpha/issues/999",
                 "phase": "code", "started": 1.0}
        (self.state / "projects/alpha/cycle.json").write_text(json.dumps(stale))
        store = storage.Store(self.state / storage.DB_NAME, readonly=True)
        try:
            before = store.load_checkpoint("alpha")
        finally:
            store.close()
        self.assertEqual(before["number"], 42)
        self.assertEqual(self.run_main(), 0)
        self.assertFalse((self.state / "projects/alpha/cycle.json").exists(), "the stale leftover is retired")
        store = storage.Store(self.state / storage.DB_NAME, readonly=True)
        try:
            self.assertEqual(store.load_checkpoint("alpha")["number"], 42, "nothing was reimported from JSON")
        finally:
            store.close()

    def test_existing_database_with_pending_transition_is_untouched_and_starts_no_workers(self):
        self.build_db()
        db = self.state / storage.DB_NAME
        digest_before, mtime_before = digest(db), db.stat().st_mtime_ns
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(digest(db), digest_before, "controller.db bytes unchanged")
        self.assertEqual(db.stat().st_mtime_ns, mtime_before, "controller.db mtime unchanged")
        self.assertTrue(self.no_temp_files())
        self.assertEqual(self.workers_built, [], "no workers while the transition is pending")

    def hold_lifecycle_lock(self):
        """Hold install/lifecycle.lock exclusively (an updater) until cleanup; returns the lock path."""
        import fcntl
        lock = self.state.parent / storage.LIFECYCLE_LOCK_NAME
        lock.write_text("")
        fd = os.open(lock, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.addCleanup(fcntl.flock, fd, fcntl.LOCK_UN)
        return fd

    def test_v1_commit_window_waits_for_lock_release_then_activates(self):
        import fcntl
        self.incoming.rmdir()  # no rollback/incoming; only the lifecycle.lock holds the transition open
        fd = self.hold_lifecycle_lock()
        seen = {}

        def release_then_inspect(n):
            if n == 1:
                seen["db_at_1"] = (self.state / storage.DB_NAME).exists()
                seen["workers_at_1"] = list(self.workers_built)
                fcntl.flock(fd, fcntl.LOCK_UN)  # the updater finishes
            if n == 2:
                seen["db_at_2"] = (self.state / storage.DB_NAME).is_file()
                seen["workers_at_2"] = list(self.workers_built)
                return True
        self.assertEqual(self.run_main(on_check=release_then_inspect), 0)
        self.assertFalse(seen["db_at_1"], "no controller.db while the lock is held")
        self.assertEqual(seen["workers_at_1"], [], "no workers while the lock is held")
        self.assertTrue(seen["db_at_2"], "activation after the lock is released")
        self.assertEqual(seen["workers_at_2"], ["alpha"], "workers start once active")

    def test_failed_in_loop_activation_exits_70_without_readiness_or_workers(self):
        def clear_incoming(n):
            if n == 1:
                self.incoming.rmdir()
        with mock.patch.object(storage, "retire_legacy", side_effect=storage.StorageError("retire failed")):
            self.assertEqual(self.run_main(on_check=clear_incoming), 70)
        self.assertFalse(self.marker.exists(), "readiness withdrawn on the fatal path")
        self.assertEqual(self.workers_built, [], "no workers after a failed activation")
        self.assertFalse(any(p.name.endswith(".tmp") for p in self.state.rglob("*")), "no .tmp left behind")

    def test_failed_candidate_boot_with_existing_database_exits_70_and_spawns_nothing(self):
        self.build_db()
        db = self.state / storage.DB_NAME
        digest_before = digest(db)
        readiness.MainReadinessTest.Harness.startup_error = RuntimeError("Engram startup failed")
        spawn = AssertionError("wrapper must not spawn")
        with mock.patch.object(ctl.subprocess, "Popen", side_effect=spawn), \
             mock.patch.object(ctl.subprocess, "run", side_effect=spawn):
            self.assertEqual(self.run_main(), 70)
        self.assertEqual(self.workers_built, [], "no worker is built in candidate mode")
        self.assertEqual(digest(db), digest_before, "the existing controller.db is unchanged")

    def test_startup_lock_lost_after_the_decision_stays_a_candidate_like_the_normal_gate(self):
        """Reviewer note 2: startup decides active (lock free), then an operation takes lifecycle.lock before
        activation. ActivationBusy must give the normal candidate behaviour, not a crash or a half-active start."""
        import fcntl
        self.incoming.rmdir()  # startup decides active: no pending marker
        lock_fd = {}
        real_become = ctl.become_active

        def lose_the_race(*args, **kwargs):
            # The lock is taken after the startup probe and before activation, so activation sees it held.
            fd = os.open(self.state.parent / storage.LIFECYCLE_LOCK_NAME, os.O_RDONLY | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            lock_fd["fd"] = fd
            self.addCleanup(os.close, fd)
            return real_become(*args, **kwargs)
        with mock.patch.object(ctl, "become_active", side_effect=lose_the_race):
            self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.workers_built, [], "no workers when startup loses the lock race")
        observed = readiness.MainReadinessTest.Harness.observed
        self.assertTrue(observed and observed[0] is not None, "candidate publishes ready.json")
        self.assertEqual(self.db_artifacts(), [], "no controller.db, tmp or sidecars are written")
        self.assertTrue(self.legacy_unchanged(), "legacy files are byte-identical")
        fcntl.flock(lock_fd["fd"], fcntl.LOCK_UN)

    def test_startup_busy_lock_with_a_storage_failure_exits_2_like_the_candidate_gate(self):
        import fcntl
        self.incoming.rmdir()
        real_become = ctl.become_active

        def lose_the_race(*args, **kwargs):
            fd = os.open(self.state.parent / storage.LIFECYCLE_LOCK_NAME, os.O_RDONLY | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.addCleanup(os.close, fd)
            return real_become(*args, **kwargs)
        with mock.patch.object(ctl, "become_active", side_effect=lose_the_race), \
             mock.patch.object(ctl, "check_storage_readiness", side_effect=storage.StorageError("bad storage")):
            self.assertEqual(self.run_main(), 2)
        self.assertEqual(self.workers_built, [])
        self.assertFalse(self.marker.exists(), "no readiness published when the storage gate fails")
        # The in-try `return 2` (after ActivationBusy) is a failed exit: the last record is failed with the cause,
        # and a clean stop is never recorded for it.
        recorded = readiness.MainReadinessTest.Harness.recorded
        self.assertTrue(recorded, "the failed exit must record the runtime phase")
        self.assertEqual(recorded[-1][0], "failed")
        self.assertIsInstance(recorded[-1][1], storage.StorageError)
        self.assertNotIn("stopped", [phase for phase, _ in recorded], "no clean stop is recorded for a failed exit")

    def test_candidate_with_live_drain_request_publishes_drain_ready(self):
        self.hold_lifecycle_lock()
        with mock.patch.object(controller_activation, "INSTALL_ROOT_LOCK", self.state.parent / storage.LIFECYCLE_LOCK_NAME):
            ctl.json_atomic(self.state / controller_activation.DRAIN_REQUEST, {"nonce": "n-1", "requested_at": 1.0})
            seen = {}

            def inspect(n):
                seen["drain"] = (json.loads((self.state / controller_activation.DRAIN_READY).read_text())
                                 if (self.state / controller_activation.DRAIN_READY).exists() else None)
                return True
            self.assertEqual(self.run_main(on_check=inspect), 0)
        self.assertEqual(seen["drain"] and seen["drain"]["nonce"], "n-1", "a candidate acknowledges a live drain")
        self.assertEqual(self.workers_built, [])

    def run_check(self):
        # Project validation needs a real checkout and gh; it is stubbed here. The storage gate is what is tested.
        with mock.patch.object(sys, "argv", ["autonomy-controller.py", "--config", str(self.config_path), "--check"]), \
             mock.patch.object(readiness.MainReadinessTest.FakeWorker, "validate", lambda self, **kw: None, create=True):
            return ctl.main()

    def snapshot(self):
        db = self.state / storage.DB_NAME
        return ({"db": digest(db), "mtime": db.stat().st_mtime_ns} if db.exists() else None)

    def no_temp_files(self):
        return not any(p.name.endswith(".tmp") for p in self.state.rglob("*"))

    def test_check_writes_nothing_without_a_database(self):
        self.incoming.rmdir()  # no transition pending: --check must still write nothing
        self.assertEqual(self.run_check(), 0)
        self.assertEqual(self.db_artifacts(), [])
        self.assertTrue(self.legacy_unchanged())

    def test_check_writes_nothing_with_an_existing_database(self):
        self.build_db()
        before = self.snapshot()
        self.assertEqual(self.run_check(), 0)
        self.assertEqual(self.snapshot(), before, "main DB digest and mtime unchanged (WAL sidecars allowed)")
        self.assertTrue(self.no_temp_files())
        self.assertTrue(self.legacy_unchanged())

    def test_check_writes_nothing_with_a_transition_pending(self):
        self.assertTrue(self.incoming.exists())
        self.assertEqual(self.run_check(), 0)
        self.assertEqual(self.db_artifacts(), [])
        self.assertTrue(self.legacy_unchanged())

    def test_check_fails_on_corrupt_state_without_a_database(self):
        (self.state / "projects/alpha/cycle.json").write_text("{not json")
        self.assertEqual(self.run_check(), 2)
        self.assertEqual(self.db_artifacts(), [])

    def db_projects(self):
        store = storage.Store(self.state / storage.DB_NAME, readonly=True)
        try:
            return sorted(p["name"] for p in store.load_projects())
        finally:
            store.close()
