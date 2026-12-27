"""The wrapper's pending marker as one unreleased ``executions`` row in controller.db (issue #95 slice 3b).

Exclusivity is proven across real processes: two wrapper module instances race an O_EXCL-style create for one
project; exactly one wins and the loser gets the FileExistsError the old file create raised.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import controller_db as cdb  # noqa: E402
import storage  # noqa: E402

WRAPPER = ROOT / "opencode-project-safe.py"

# Every key the wrapper writes into the marker (opencode-project-safe.py save_marker call sites).
WRAPPER_KEYS = {
    "started": 1700000001.25, "pid": 4242, "boot_id": "boot-x", "opencode": "v2", "status": "starting",
    "title": "demo task [guard:1-2]", "requested_title": "demo task", "session_id": "ses_round",
    "session_allocated": True, "agent": "orchestrator", "model": "acme/model-x#fast",
    "resume_attempts": 2, "last_resume": 1700000100.5, "adopted_at": 1700000200.5,
    "checkpointed_at": 1700000300.5, "checkpointed_legacy": False, "session_checkpointed_at": 1700000400.5,
    "settled_message": "msg_settled", "settled_at": 1700000500.5, "head_before": "abc1234",
}

RACE_SCRIPT = r'''
import importlib.util, os, sys, time
sys.path.insert(0, os.path.dirname(sys.argv[1]))  # the wrapper imports its guard_*.py parts by name
spec = importlib.util.spec_from_file_location("wrapper_under_test", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
go = sys.argv[2]
while not os.path.exists(go):
    time.sleep(0.0005)
try:
    sys.modules["guard_marker"].save_marker({"started": time.time(), "status": "starting", "opencode": "v2",
                                            "title": "race " + str(os.getpid())}, exclusive=True)
    print("WON")
except Exception as exc:
    print("LOST:" + type(exc).__name__)
'''


class MarkerRaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.state = base / "state"
        self.state.mkdir()
        self.repo = base / "repo"
        self.repo.mkdir()
        cdb.register_project(self.state, "demo", "example-owner/demo", self.repo)
        cdb.ensure_owned_task(self.state, "demo")
        self.db = self.state / storage.DB_NAME

    def test_two_wrapper_processes_racing_to_create_a_marker_exactly_one_wins(self):
        go = Path(self.tmp.name) / "go"
        env = {**os.environ, "AUTONOMY_PROJECT_ROOT": str(self.repo), "AUTONOMY_PROJECT_NAME": "demo",
               "AUTONOMY_CONTROLLER_DB": str(self.db), "PYTHONPATH": str(ROOT)}
        racers = [subprocess.Popen([sys.executable, "-c", RACE_SCRIPT, str(WRAPPER), str(go)],
                                   env=env, cwd=str(ROOT), text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                  for _ in range(2)]
        time.sleep(0.5)  # both processes are up and polling for the go-file
        go.write_text("go")
        outputs = []
        for proc in racers:
            out, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, err)
            outputs.append(out.strip())
        self.assertEqual(sorted(outputs), ["LOST:FileExistsError", "WON"], outputs)
        store = storage.Store(self.db, readonly=True)
        try:
            self.assertEqual(store._conn().execute(
                "SELECT COUNT(*) FROM executions WHERE released_at IS NULL").fetchone()[0], 1)
        finally:
            store.close()


class MarkerRoundTripTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state"
        self.state.mkdir()
        cdb.register_project(self.state, "demo", "example-owner/demo", Path(self.tmp.name) / "repo")
        cdb.ensure_owned_task(self.state, "demo")
        self.store = storage.Store(self.state / storage.DB_NAME)
        self.addCleanup(self.store.close)

    def test_every_wrapper_key_round_trips(self):
        with self.store.write() as tx:
            tx.create_marker("demo", dict(WRAPPER_KEYS))
        self.assertEqual(self.store.load_marker("demo"), WRAPPER_KEYS)

    def test_absent_keys_stay_absent(self):
        minimal = {"started": 1700000001.25, "status": "starting", "title": "t [guard:1-1]"}
        with self.store.write() as tx:
            tx.create_marker("demo", dict(minimal))
        self.assertEqual(self.store.load_marker("demo"), minimal)

    def test_replace_writes_whole_marker_and_keeps_started_when_absent(self):
        with self.store.write() as tx:
            tx.create_marker("demo", dict(WRAPPER_KEYS))
        replaced = {"status": "settled", "title": WRAPPER_KEYS["title"], "settled_at": 1700000600.0}
        with self.store.write() as tx:
            tx.replace_marker("demo", dict(replaced), expected_title=WRAPPER_KEYS["title"])
        marker = self.store.load_marker("demo")
        self.assertEqual(marker["status"], "settled")
        self.assertEqual(marker["started"], WRAPPER_KEYS["started"])
        self.assertNotIn("session_id", marker)
        self.assertNotIn("pid", marker)

    def test_release_clears_the_marker_and_the_project_can_create_another(self):
        with self.store.write() as tx:
            tx.create_marker("demo", dict(WRAPPER_KEYS))
        with self.store.write() as tx:
            tx.release_marker("demo")
        self.assertIsNone(self.store.load_marker("demo"))
        with self.store.write() as tx:
            tx.create_marker("demo", {"started": 1.0, "status": "starting", "title": "again [guard:2-2]"})
        self.assertEqual(self.store.load_marker("demo")["title"], "again [guard:2-2]")

    def test_title_less_marker_round_trips_and_keeps_title_absent(self):
        legacy = {"started": 1700000001.25, "status": "running", "pid": 0, "opencode": "v2", "agent": "orchestrator"}
        with self.store.write() as tx:
            tx.create_marker("demo", dict(legacy))
        marker = self.store.load_marker("demo")
        self.assertEqual(marker, legacy)
        self.assertNotIn("title", marker)
        with self.assertRaises(storage.MarkerExists):
            with self.store.write() as tx:
                tx.create_marker("demo", {"started": 1.0, "status": "starting", "title": "second [guard:1-1]"})

    def test_create_without_an_owned_task_fails_closed(self):
        cdb.register_project(self.state, "bare", "example-owner/bare", Path(self.tmp.name) / "bare")
        store = storage.Store(self.state / storage.DB_NAME)
        self.addCleanup(store.close)
        with self.assertRaises(storage.StorageError):
            with store.write() as tx:
                tx.create_marker("bare", {"started": 1.0, "status": "starting", "title": "x [guard:1-1]"})
        self.assertIsNone(store.load_marker("bare"))

    def test_release_decision_row_never_matches_the_marker_ops(self):
        # A future release-decision row, unreleased, beside the task marker: every marker op must ignore it.
        with self.store.write() as tx:
            tx.create_marker("demo", dict(WRAPPER_KEYS))
        with self.store.write() as tx:
            tx.conn.execute("INSERT INTO executions (project_id, purpose, title, status, started_at) "
                            "SELECT id, 'release-decision', 'decision [guard:9-9]', 'starting', 1.0 FROM projects "
                            "WHERE name = 'demo'")
        self.assertEqual(self.store.load_marker("demo")["title"], WRAPPER_KEYS["title"])
        with self.store.write() as tx:
            tx.replace_marker("demo", {"status": "settled", "title": WRAPPER_KEYS["title"]},
                              expected_title=WRAPPER_KEYS["title"])
        self.assertEqual(self.store.load_marker("demo")["status"], "settled")
        with self.store.write() as tx:
            tx.release_marker("demo")
        self.assertIsNone(self.store.load_marker("demo"))
        decision = self.store.read().execute(
            "SELECT COUNT(*) FROM executions WHERE purpose = 'release-decision' AND released_at IS NULL").fetchone()[0]
        self.assertEqual(decision, 1, "the release-decision row was not touched by the marker release")

    def test_stale_writer_cannot_overwrite_a_replaced_marker(self):
        with self.store.write() as tx:
            tx.create_marker("demo", dict(WRAPPER_KEYS))
        stale_title = WRAPPER_KEYS["title"]
        with self.store.write() as tx:
            tx.release_marker("demo")
        with self.store.write() as tx:
            tx.create_marker("demo", {"started": 2.0, "status": "starting", "title": "newer [guard:2-2]"})
        with self.assertRaises(storage.StorageError):
            with self.store.write() as tx:
                tx.replace_marker("demo", {"status": "settled", "title": stale_title}, expected_title=stale_title)
        self.assertEqual(self.store.load_marker("demo")["title"], "newer [guard:2-2]")
        self.assertEqual(self.store.load_marker("demo")["status"], "starting")


if __name__ == "__main__":
    unittest.main()
