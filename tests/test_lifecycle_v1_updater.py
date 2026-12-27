"""AC5: the REAL v1.0.0 updater drives an update to this release (Issue #95, design D6 item 12).

tests/fixtures/release_v1_0_0 holds the tag's lifecycle.py, release_artifacts.py and release_policy.py,
byte-identical (checked by test_repository_contracts). Each test runs the v1.0.0 lifecycle.update() in a
SUBPROCESS with that directory first on sys.path, against a temp install built from the v1.0.0 archive.
The published release is this tree (HEAD), packaged with release_artifacts. Service control, drain and the
clock are stubbed; the health check runs this release's own candidate gate (transition_pending and
check_storage_readiness) in a further subprocess. Nothing reaches systemctl, GitHub or the network.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / 'tests'
sys.path.insert(0, str(ROOT))
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import release_artifacts as ra  # noqa: E402  (this release's packaging)
import release_fixture as rf  # noqa: E402

DRIVER = TESTS / 'v1_updater_driver.py'
FIXTURE = TESTS / 'fixtures' / 'release_v1_0_0'
LEGACY = TESTS / 'fixtures' / 'state_v1_0_0'
RELEASE_TAG = 'v9.9.9'
GIT_ENV = {'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.invalid',
           'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.invalid',
           'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
           'PATH': os.environ.get('PATH', '/usr/bin:/bin')}


def git(cwd, *args) -> str:
    return subprocess.run(['git', *args], cwd=str(cwd), env=GIT_ENV, capture_output=True, text=True,
                          check=True, timeout=120).stdout.strip()


def driver(*argv: str, home: Path | None = None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith(('AUTOCONTROLLER_', 'AUTONOMY_', 'OPENCODE'))}
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    if home is not None:
        # The activate step reads the OMO config under HOME (issue #118): never the developer's real file.
        env['HOME'] = str(home)
        env['XDG_CONFIG_HOME'] = str(home / '.config')
    return subprocess.run([sys.executable, str(DRIVER), *argv], capture_output=True, text=True,
                          timeout=600, env=env)


def state_bytes(state: Path) -> dict:
    """Every file under state/ with its bytes: the legacy state a transition must leave alone.

    ready.json is the controller's own startup marker (written by the service stub on each start), not legacy state.
    """
    return {str(p.relative_to(state)): p.read_bytes() for p in sorted(state.rglob('*'))
            if p.is_file() and p.name != 'ready.json'}


class V1UpdaterTest(unittest.TestCase):
    """One temp world per test: a v1.0.0 install (from the tag's archive) and this tree packaged as a release."""

    @classmethod
    def setUpClass(cls):
        probe = subprocess.run(['git', '-C', str(ROOT), 'rev-parse', '--verify', '-q', 'v1.0.0^{commit}'],
                               capture_output=True, text=True)
        if probe.returncode != 0:
            raise unittest.SkipTest('tag v1.0.0 is not available in this clone')
        cls.v1_commit = probe.stdout.strip()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='v1-updater-')
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.home = base / 'home'
        self.home.mkdir(mode=0o700)
        self.install = base / 'install'
        self.probes = base / 'probes'
        self.probes.mkdir(mode=0o700)
        self.dist = base / 'dist'
        self.release = self._release_tree(base / 'release')
        self.release_commit = git(self.release, 'rev-parse', 'HEAD')
        rf.build_release(self.release, RELEASE_TAG, self.release_commit, self.dist, base / 'web-dist')
        self._install_v1(base)

    def _release_tree(self, path: Path) -> Path:
        """This tree's committed content as a git commit: the release the v1.0.0 updater will fetch."""
        src = path / 'src'
        src.mkdir(parents=True)
        archive = subprocess.run(['git', '-C', str(ROOT), 'archive', '--format=tar', 'HEAD'],
                                 capture_output=True, check=True, env=GIT_ENV).stdout
        subprocess.run(['tar', '-x', '-C', str(src)], input=archive, check=True, env=GIT_ENV)
        git(src, 'init', '-q', '-b', 'main')
        git(src, 'add', '-A')
        git(src, 'commit', '-q', '-m', 'release')
        return src

    def _install_v1(self, base: Path):
        proc = driver('install', json.dumps({'fixture': str(FIXTURE), 'repo': str(ROOT), 'commit': self.v1_commit,
                                             'work': str(base / 'v1-work'), 'install': str(self.install)}),
                      home=self.home)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        shutil.copy2(LEGACY / 'config.json', self.install / 'config.json')
        shutil.copytree(LEGACY, self.install / 'state', dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns('config.json'))

    def run_v1_update(self, *, active: bool, health: str = 'pass') -> dict:
        proc = driver('update', json.dumps({
            'fixture': str(FIXTURE), 'install': str(self.install), 'dist': str(self.dist),
            'release': str(self.release), 'probes': str(self.probes), 'tag': RELEASE_TAG,
            'commit': self.release_commit, 'archive': ra.ARCHIVE_NAME.format(tag=RELEASE_TAG),
            'active': active, 'health': health}), home=self.home)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def installed_tag(self) -> str:
        return json.loads((self.install / 'VERSION').read_text())['tag']

    # The v1.0.0 updater takes its two operation locks (empty files) before it refuses. Those are the only
    # entries it creates; they are excluded by name so every other change still fails the comparison.
    LOCK_NAMES = ('lifecycle.lock', 'onboarding.lock')

    def install_snapshot(self) -> dict:
        """Everything a refused update must leave alone: program bytes, state bytes, history and the service."""
        programs = {p.name: p.read_bytes() for p in sorted(self.install.iterdir())
                     if p.is_file() and p.name not in self.LOCK_NAMES}
        history = self.install / 'updates' / 'history.json'
        tree = sorted(str(p.relative_to(self.install)) for p in self.install.rglob('*')
                      if p.name not in self.LOCK_NAMES and p.relative_to(self.install).parts[0] != 'updates')
        return {'programs': programs, 'state': state_bytes(self.install / 'state'),
                'history': history.read_bytes() if history.exists() else None, 'tree': tree}

    def assert_refused_before_any_stop(self, *, active: bool, before: dict):
        """The v1.0.0 updater refuses the schema-2 PROGRAM.json in program_set, before drain or stop.

        Replaces eight success/failure/interruption tests (#127 slice 2a): with schema 2 the v1.0.0 updater can
        no longer reach its install, so those scenarios are covered by the current updater's tests (see the
        scenario mapping is in the #127 slice 2a report; the covering tests are in tests/test_lifecycle_update.py,
        tests/test_lifecycle_recover.py, tests/test_lifecycle_rollback_crash.py and tests/test_controller_candidate.py).
        """
        out = self.run_v1_update(active=active)
        self.assertFalse(out['ok'], out)
        self.assertIn('PROGRAM.json is not schema 1 with exactly executable/data/dirs', out['error'])
        self.assertEqual(out['active'], active)  # the service is exactly as it was: never stopped, never started
        self.assertEqual(self.install_snapshot(), before)
        self.assertEqual(self.installed_tag(), 'v1.0.0')
        self.assertFalse((self.install / 'rollback' / 'incoming').exists())
        self.assertFalse((self.install / 'updates' / 'transition.json').exists())

    def test_v1_0_0_updater_refuses_a_schema_2_release_before_any_stop_with_active_service(self):
        before = self.install_snapshot()
        self.assert_refused_before_any_stop(active=True, before=before)

    def test_v1_0_0_updater_refuses_a_schema_2_release_before_any_stop_with_stopped_service(self):
        before = self.install_snapshot()
        self.assert_refused_before_any_stop(active=False, before=before)


if __name__ == '__main__':
    unittest.main()
