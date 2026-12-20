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
        self.legacy_bytes = state_bytes(self.install / 'state')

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

    def candidate_record(self) -> dict:
        return json.loads((self.probes / 'check.json').read_text())

    def assert_committed_candidate_view(self, out: dict):
        self.assertTrue(out['ok'], out)
        self.assertEqual(out['result'], f'updated v1.0.0 -> {RELEASE_TAG}')
        self.assertEqual(self.installed_tag(), RELEASE_TAG)
        self.assertTrue((self.install / 'rollback' / 'previous').is_dir())
        self.assertFalse((self.install / 'rollback' / 'incoming').exists())
        record = self.candidate_record()
        self.assertIsNotNone(record['pending'])  # transition pending during the health window
        self.assertFalse(record['db_exists'])    # no controller.db before commit
        self.assertIsNone(record['error'])       # this release's candidate gate passes
        self.assertFalse((self.install / 'state' / 'controller.db').exists())

    def assert_activates_after_commit(self, *, projects: list[str]):
        """After the v1.0.0 updater returned and its lock is released: this release activates from the legacy state."""
        import storage
        self.assertIsNone(storage.transition_pending(self.install))  # the lock is released, nothing is pending
        proc = driver('activate', str(self.release), str(self.install), home=self.home)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        view = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue((self.install / 'state' / storage.DB_NAME).exists())
        self.assertIn(view['user_version'], storage.SCHEMA_READ_WRITE)
        self.assertEqual(view['projects'], projects)
        if projects:
            self.assertIn(['alpha', 'issue', 42, 'ci', 'https://github.com/example-owner/alpha/issues/42'], view['tasks'])
        for name in ('ai-cooldown.json', 'projects/alpha/cycle.json', 'projects/alpha/retries.json'):
            self.assertFalse((self.install / 'state' / name).exists(), f'legacy {name} was not retired')

    def assert_restored_v1(self, out: dict, before: dict):
        self.assertFalse(out['ok'], out)
        self.assertIn('previous v1.0.0 restored', out['error'])
        self.assertEqual(self.installed_tag(), 'v1.0.0')
        self.assertFalse((self.install / 'rollback' / 'incoming').exists())
        self.assertFalse((self.install / 'state' / 'controller.db').exists())
        self.assertEqual(state_bytes(self.install / 'state'), before)

    def test_success_with_active_service_commits_and_candidate_sees_pending(self):
        out = self.run_v1_update(active=True)
        self.assert_committed_candidate_view(out)
        self.assertTrue(out['active'])  # the service the v1.0.0 updater restarted
        self.assertEqual(state_bytes(self.install / 'state'), self.legacy_bytes)  # legacy state untouched
        self.assert_activates_after_commit(projects=['alpha', 'beta', 'gamma'])

    def test_success_with_stopped_service_commits_and_never_starts_it(self):
        out = self.run_v1_update(active=False)
        self.assert_committed_candidate_view(out)
        self.assertFalse(out['active'])  # a stopped service is checked, never started
        self.assert_activates_after_commit(projects=['alpha', 'beta', 'gamma'])

    def test_no_work_install_with_empty_projects_commits_and_activates(self):
        # No configured or legacy project: activation must still build, import nothing and retire nothing.
        shutil.rmtree(self.install / 'state' / 'projects')
        (self.install / 'state' / 'projects').mkdir()
        config = json.loads((self.install / 'config.json').read_text())
        config['projects'] = []
        (self.install / 'config.json').write_text(json.dumps(config))
        out = self.run_v1_update(active=True)
        self.assert_committed_candidate_view(out)
        self.assert_activates_after_commit(projects=[])

    def test_failed_migration_restores_v1_and_leaves_legacy_bytes_alone(self):
        cycle = self.install / 'state' / 'projects' / 'alpha' / 'cycle.json'
        cycle.write_bytes(b'')  # truncated authoritative file: the candidate's dry run must refuse
        before = state_bytes(self.install / 'state')
        out = self.run_v1_update(active=True)
        self.assert_restored_v1(out, before)
        self.assertIsNotNone(self.candidate_record()['error'])  # this release's dry run refused the legacy state

    def run_v1_update_killed(self, kill: str) -> None:
        proc = driver('update', json.dumps({
            'fixture': str(FIXTURE), 'install': str(self.install), 'dist': str(self.dist),
            'release': str(self.release), 'probes': str(self.probes), 'tag': RELEASE_TAG,
            'commit': self.release_commit, 'archive': ra.ARCHIVE_NAME.format(tag=RELEASE_TAG),
            'active': True, 'health': 'pass', 'kill': kill}), home=self.home)
        self.assertEqual(proc.returncode, 7, proc.stderr)  # the hard exit the driver takes at the kill point

    def recover_through_cli(self, *, expect_error: str | None = None) -> dict:
        """`update --recover --install-root <install>` through onboarding.main, with the service and check stubbed."""
        proc = driver('recover', str(self.install), json.dumps({'expect_error': expect_error}), home=self.home)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def assert_interrupted(self):
        import storage
        self.assertIsNotNone(storage.transition_pending(self.install))  # the new controller stays a candidate
        self.assertFalse((self.install / 'state' / storage.DB_NAME).exists())

    def assert_recovered_to_v1(self):
        import storage
        self.assertEqual(self.installed_tag(), 'v1.0.0')
        self.assertFalse((self.install / 'rollback' / 'incoming').exists())
        self.assertIsNone(storage.transition_pending(self.install))
        self.assertFalse((self.install / 'state' / storage.DB_NAME).exists())
        self.assertEqual(state_bytes(self.install / 'state'), self.legacy_bytes)

    def test_staged_interruption_recovers_through_the_cli_and_a_second_run_has_nothing_to_do(self):
        self.run_v1_update_killed('staged')
        self.assert_interrupted()
        self.assertEqual(self.recover_through_cli(), {'ok': True})
        self.assert_recovered_to_v1()
        again = self.recover_through_cli(expect_error='nothing to recover')
        self.assertEqual((again['ok'], again['expected']), (False, True), again)

    def test_health_window_interruption_recovers_through_the_cli_and_a_second_run_has_nothing_to_do(self):
        self.run_v1_update_killed('health')
        self.assert_interrupted()
        self.assertEqual(self.recover_through_cli(), {'ok': True})
        self.assert_recovered_to_v1()
        again = self.recover_through_cli(expect_error='nothing to recover')
        self.assertEqual((again['ok'], again['expected']), (False, True), again)

    def test_commit_interruption_recovers_through_the_cli_and_a_second_run_has_nothing_to_do(self):
        self.run_v1_update_killed('commit')
        self.assert_interrupted()
        self.assertEqual(self.recover_through_cli(), {'ok': True})
        self.assert_recovered_to_v1()
        again = self.recover_through_cli(expect_error='nothing to recover')
        self.assertEqual((again['ok'], again['expected']), (False, True), again)

    def test_failed_health_restores_v1_and_leaves_legacy_bytes_alone(self):
        before = state_bytes(self.install / 'state')
        out = self.run_v1_update(active=True, health='fail')
        self.assert_restored_v1(out, before)
        self.assertTrue(out['active'])  # v1.0.0 restarted the restored release


if __name__ == '__main__':
    unittest.main()
