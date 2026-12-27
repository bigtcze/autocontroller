"""Test runs never touch an inherited AutoController installation (issue #303).

A test process or a managed tool command may inherit AUTOCONTROLLER_RUNTIME_STATE and the controller database
paths. The sentinel installation below is built in a mktemp directory (runtime config, server record pointing at a
live listening socket, secret, tool-env, controller database) and the inherited variables are pointed at it. Two
invocation forms are run against it: a direct `python3 -m unittest` child, and the managed tool shell. Afterwards
every sentinel file must be byte-identical with no new files, the socket must have accepted no connection, and
the private TMPDIR must be empty.
"""
import hashlib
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

import tests  # noqa: E402, F401  (test isolation, issue #303)
import managed_runtime as mr

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / 'managed-runtime-shell'
SENTINEL_SECRET = 'sentinel-secret-303'
SENTINEL_CONFIG = '{"sentinel": "live-config-303"}\n'
PROBE_TEST = 'tests.test_runtime_isolation.ProbeTests.test_runtime_base_is_the_temporary_root_only'


def snapshot(root: Path) -> dict:
    """Every entry under root: relative path -> (content sha256 or 'dir', mode, mtime_ns)."""
    found = {}
    for path in sorted(root.rglob('*')):
        info = path.stat()
        digest = 'dir' if path.is_dir() else hashlib.sha256(path.read_bytes()).hexdigest()
        found[str(path.relative_to(root))] = (digest, info.st_mode, info.st_mtime_ns)
    return found


class ProbeTests(unittest.TestCase):
    """Run in a child process with the inherited variables. Only the child invocation of this test is meaningful."""

    def test_runtime_base_is_the_temporary_root_only(self):
        for name in ('AUTOCONTROLLER_RUNTIME_STATE', 'AUTOCONTROLLER_DB', 'AUTONOMY_CONTROLLER_DB'):
            self.assertNotIn(name, os.environ, f'{name} must be removed before any test runs (issue #303)')
        root = Path(tempfile.mkdtemp(prefix='ac-303-probe-'))
        self.addCleanup(shutil.rmtree, root, True)
        self.assertEqual(mr.runtime_base(root), root / 'state' / 'runtime')


class SentinelInstallation(unittest.TestCase):
    """A live sentinel runtime and controller database. Nothing here may change, and nothing may connect."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='ac-303-sentinel-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.private_tmp = Path(tempfile.mkdtemp(prefix='ac-303-tmpdir-'))
        self.addCleanup(shutil.rmtree, self.private_tmp, True)
        self.state = self.tmp / 'state' / 'runtime'
        (self.state / 'config').mkdir(parents=True, mode=0o700)
        (self.state / 'config' / 'opencode.json').write_text(SENTINEL_CONFIG, encoding='utf-8')
        (self.state / 'secret').write_text(SENTINEL_SECRET + '\n', encoding='utf-8')
        (self.state / 'secret').chmod(0o600)
        (self.state / 'tool-env').write_text(
            f"AUTOCONTROLLER_TOOL_ORIG_AUTOCONTROLLER_RUNTIME_STATE={str(self.state)!r}\n", encoding='utf-8')
        (self.state / 'tool-env').chmod(0o600)
        self.accepted = []
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen(4)
        self.listener.settimeout(0.2)
        self.addCleanup(self.listener.close)
        self._stop = threading.Event()
        self.addCleanup(self._stop.set)
        threading.Thread(target=self._accept_loop, daemon=True).start()
        pid = os.getpid()
        (self.state / 'server.json').write_text(json.dumps({
            'url': f'http://127.0.0.1:{self.listener.getsockname()[1]}', 'pid': pid,
            'started': mr._start_ticks(pid)}), encoding='utf-8')
        self.db = self.tmp / 'controller.db'
        with sqlite3.connect(self.db) as conn:
            conn.execute('CREATE TABLE sentinel (value TEXT)')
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
        env = {k: v for k, v in os.environ.items() if not k.startswith(('AUTOCONTROLLER', 'AUTONOMY', 'OPENCODE'))}
        env.update({'AUTOCONTROLLER_RUNTIME_STATE': str(self.state), 'AUTOCONTROLLER_DB': str(self.db),
                    'AUTONOMY_CONTROLLER_DB': str(self.db), 'TMPDIR': str(self.private_tmp)})
        return env

    def assert_untouched(self):
        self.assertEqual(snapshot(self.tmp), self.before, 'sentinel installation changed (no new files either)')
        self.assertEqual(self.accepted, [], 'a client connected to the sentinel endpoint')
        self.assertEqual(list(self.private_tmp.iterdir()), [], 'temporary state was not cleaned up')


class DirectRunIsolationTests(SentinelInstallation):
    def test_a_direct_unittest_child_does_not_use_the_inherited_runtime(self):
        result = subprocess.run([sys.executable, '-m', 'unittest', PROBE_TEST], cwd=ROOT, env=self.child_env(),
                                capture_output=True, text=True, timeout=120, check=False)
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        self.assertIn('OK', result.stderr)
        self.assert_untouched()


class ManagedShellIsolationTests(SentinelInstallation):
    def run_in_shell(self, command):
        return subprocess.run([str(SHELL), '-c', command], cwd=ROOT, env=self.child_env(), capture_output=True,
                              text=True, timeout=120, check=False)

    def test_the_managed_shell_does_not_export_the_runtime_state_override(self):
        result = self.run_in_shell('env')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('AUTOCONTROLLER_RUNTIME_STATE=', result.stdout)
        self.assertNotIn(str(self.state), result.stdout)
        self.assert_untouched()

    def test_a_tool_command_run_by_the_managed_shell_does_not_use_the_inherited_runtime(self):
        result = self.run_in_shell(f'{sys.executable} -m unittest {PROBE_TEST}')
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        self.assert_untouched()


if __name__ == '__main__':
    unittest.main()
