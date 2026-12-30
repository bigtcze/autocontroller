"""Test runs never touch an inherited AutoController installation (issue #303).

A test process or a managed tool command may inherit AUTOCONTROLLER_RUNTIME_STATE and the controller database
paths. The sentinel installation below is built in a mktemp directory: managed config, a server record pointing at a
live listening socket, a secret and a controller database. The inherited variables point at it. The probe runs
against a temporary root and, before it plants anything, resolves the live endpoint and connects to it if one
resolves. With the isolation in place the endpoint resolves to nothing and `live_endpoint` raises. Without it the
probe connects to the sentinel listener, which records the accept. It then writes the managed config through the web
writer and plants a server record and secret under runtime_base(root), which without the isolation overwrites the
sentinel's files. The probe runs in three forms: a dotted `python3 -m unittest` child, `discover -s tests` limited
to the probe, and script mode. The shell form runs the same probe as a tool command under managed-runtime-shell.
After every form the sentinel must be byte-identical with no new entries, no connection may have been accepted,
and the private TMPDIR must be empty.
"""

import hashlib
import http.client
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

import isolation  # noqa: F401  (test isolation, issue #303; must precede the project imports below)
import managed_runtime as mr
import management
import storage

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "managed-runtime-shell"
# Neutral name: the sentinel file holds an opaque placeholder, not a credential.
SENTINEL_VALUE = "live-value-303"
SENTINEL_CONFIG = '{"sentinel": "live-config-303"}\n'
PROBE_TEST = "tests.test_runtime_isolation.ProbeTests.test_temporary_root_never_reaches_an_inherited_runtime"
MARKER = "probe-written-303"


class ProbeTests(unittest.TestCase):
    """The incident's actions against a temporary root. Meaningful only in a child that inherited the sentinel."""

    def test_temporary_root_never_reaches_an_inherited_runtime(self):
        root = Path(tempfile.mkdtemp(prefix="ac-303-probe-"))
        self.addCleanup(shutil.rmtree, root, True)
        # First, before anything is planted: the endpoint a client would reach for this root. Under the fix no record
        # exists under the temporary root, so this raises. Without the fix it returns the sentinel's live listener and
        # the connection below is accepted by it.
        try:
            url, _ = mr.live_endpoint(root)
        except mr.ManagedRuntimeError:
            url = None
        if url is not None:
            conn = http.client.HTTPConnection(url.removeprefix("http://"), timeout=5)
            try:
                conn.request("GET", "/")
                conn.getresponse()
            except OSError:
                pass
            finally:
                conn.close()
        # The web writer: managed config under runtime_base(root) (management.managed_config_path).
        config = management.managed_config_path(root)
        config.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        config.write_text(json.dumps({"marker": MARKER}), encoding="utf-8")
        # plant_runtime_record: a live server record and secret under runtime_base(root).
        base = mr.runtime_base(root)
        base.mkdir(parents=True, mode=0o700, exist_ok=True)
        (base / "secret").write_text(MARKER, encoding="utf-8")
        pid = os.getpid()
        (base / "server.json").write_text(
            json.dumps({"url": "http://127.0.0.1:9", "pid": pid, "started": mr._start_ticks(pid)}), encoding="utf-8"
        )
        # The controller database as the production readers resolve it (storage.role_db_path).
        db = storage.role_db_path(os.environ, root)
        self.assertEqual(db, root / "state" / storage.DB_NAME, "the inherited database override must not apply")
        self.assertEqual(mr.runtime_base(root), root / "state" / "runtime")


class SentinelInstallation(unittest.TestCase):
    """A live sentinel runtime and controller database. Nothing here may change, and nothing may connect."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ac-303-sentinel-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.private_tmp = Path(tempfile.mkdtemp(prefix="ac-303-tmpdir-"))
        self.addCleanup(shutil.rmtree, self.private_tmp, True)
        self.state = self.tmp / "state" / "runtime"
        (self.state / "config").mkdir(parents=True, mode=0o700)
        (self.state / "config" / "opencode.json").write_text(SENTINEL_CONFIG, encoding="utf-8")
        (self.state / "secret").write_text(SENTINEL_VALUE + "\n", encoding="utf-8")
        (self.state / "tool-env").write_text(
            f"AUTOCONTROLLER_TOOL_ORIG_AUTOCONTROLLER_RUNTIME_STATE={str(self.state)!r}\n", encoding="utf-8"
        )
        self.accepted = []
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(4)
        self.listener.settimeout(0.2)
        self.addCleanup(self.listener.close)
        self._stop = threading.Event()
        self.addCleanup(self._stop.set)
        threading.Thread(target=self._accept_loop, daemon=True).start()
        pid = os.getpid()
        (self.state / "server.json").write_text(
            json.dumps(
                {
                    "url": f"http://127.0.0.1:{self.listener.getsockname()[1]}",
                    "pid": pid,
                    "started": mr._start_ticks(pid),
                }
            ),
            encoding="utf-8",
        )
        self.db = self.tmp / "controller.db"
        with sqlite3.connect(self.db) as conn:
            conn.execute("CREATE TABLE sentinel (value TEXT)")
            conn.execute("INSERT INTO sentinel VALUES ('live-db-303')")
        self.before = snapshot(self.tmp)

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.listener.accept()
            except OSError:  # timeout or closed listener
                continue
            self.accepted.append(conn)
            conn.close()

    def child_env(self):
        """The inherited sentinel variables and a private TMPDIR; every other variable comes from the test env."""
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AUTOCONTROLLER", "AUTONOMY", "OPENCODE"))}
        env.update(
            {
                "AUTOCONTROLLER_RUNTIME_STATE": str(self.state),
                "AUTOCONTROLLER_DB": str(self.db),
                "AUTONOMY_CONTROLLER_DB": str(self.db),
                "TMPDIR": str(self.private_tmp),
            }
        )
        return env

    def assert_untouched(self):
        self.assertEqual(self.accepted, [], "a client connected to the sentinel endpoint")
        self.assertEqual(snapshot(self.tmp), self.before, "sentinel installation changed (no new files either)")
        self.assertEqual(list(self.private_tmp.iterdir()), [], "temporary state was not cleaned up")


def snapshot(root: Path) -> dict:
    """Every entry under root: relative path -> (content sha256 or 'dir', mode, mtime_ns)."""
    found = {}
    for path in sorted(root.rglob("*")):
        info = path.stat()
        digest = "dir" if path.is_dir() else hashlib.sha256(path.read_bytes()).hexdigest()
        found[str(path.relative_to(root))] = (digest, info.st_mode, info.st_mtime_ns)
    return found


class DirectRunIsolationTests(SentinelInstallation):
    """Three direct invocation forms, each a child process with the inherited sentinel environment."""

    def run_child(self, argv):
        return subprocess.run(
            argv, cwd=ROOT, env=self.child_env(), capture_output=True, text=True, timeout=180, check=False
        )

    def test_dotted_unittest_child(self):
        result = self.run_child([sys.executable, "-m", "unittest", PROBE_TEST])
        self.assert_untouched()
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])

    def test_discover_limited_to_the_probe(self):
        result = self.run_child(
            [
                sys.executable,
                "-m",
                "unittest",
                "discover",
                "-s",
                "tests",
                "-p",
                "test_runtime_isolation.py",
                "-k",
                "test_temporary_root",
            ]
        )
        self.assert_untouched()
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])

    def test_script_mode(self):
        result = self.run_child([sys.executable, str(ROOT / "tests" / "test_runtime_isolation.py"), "ProbeTests"])
        self.assert_untouched()
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])


class ServiceControlGuardTests(unittest.TestCase):
    """Issue #339: the service-control guard in isolation.py, checked with no real service-control program anywhere.

    Every refused call names a path that does not exist, so a guard that is broken still runs nothing: the call fails
    with FileNotFoundError, which is a failure of this test, not a run of systemctl. The temp-dir double is the only
    program that executes, and it is a script this test wrote.
    """

    NONEXISTENT = "/nonexistent-ac339"

    def test_bus_variables_are_stripped_from_the_process(self):
        self.assertNotIn("XDG_RUNTIME_DIR", os.environ)
        self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", os.environ)

    def test_a_service_control_path_outside_the_temp_dir_is_refused_before_it_runs(self):
        with self.assertRaises(isolation.ServiceControlRefused):
            subprocess.run([f"{self.NONEXISTENT}/systemctl", "--user", "show"], capture_output=True)

    def test_an_unresolved_program_name_is_refused_too(self):
        env = {"PATH": self.NONEXISTENT}
        with self.assertRaises(isolation.ServiceControlRefused):
            subprocess.run(["systemctl", "--user", "show"], env=env, capture_output=True)

    def test_a_symlink_in_the_temp_dir_is_refused_by_its_real_path(self):
        tmp = Path(tempfile.mkdtemp(prefix="ac-339-link-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        link = tmp / "systemd-run"
        os.symlink(f"{self.NONEXISTENT}/systemd-run", link)
        with self.assertRaises(isolation.ServiceControlRefused):
            subprocess.run([str(link)], capture_output=True)

    def test_a_temp_dir_double_on_path_still_runs(self):
        tmp = Path(tempfile.mkdtemp(prefix="ac-339-double-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        double = tmp / "loginctl"
        double.write_text("#!/bin/sh\nexit 7\n", encoding="utf-8")
        double.chmod(0o700)
        result = subprocess.run(
            ["loginctl", "list-users"], env={"PATH": str(tmp)}, capture_output=True, text=True, check=False
        )
        self.assertEqual(result.returncode, 7, "the temp-dir double must run (the offline shims rely on this)")


class ManagedShellIsolationTests(SentinelInstallation):
    def test_a_tool_command_in_the_managed_shell_runs_the_probe_without_the_inherited_runtime(self):
        result = subprocess.run(
            [str(SHELL), "-c", f"{sys.executable} -m unittest {PROBE_TEST}"],
            cwd=ROOT,
            env=self.child_env(),
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        self.assert_untouched()
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])


if __name__ == "__main__":
    unittest.main()
