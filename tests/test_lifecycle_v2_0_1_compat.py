"""Old-updater compatibility with v2.0.1 (issue #346 correction E), for a release that pins the new runtime lock.

tests/fixtures/release_v2_0_1 holds the v2.0.1 modules that its ops import, byte for byte (see its README). Each test
runs that OLD code in a subprocess with the fixture first on sys.path, against a release built from this checkout. The
release carries this checkout's managed_runtime.py and licenses/, which is what a staged release installs with. No
service, GitHub or network is touched: the runtime archives are the release's own files, and any download is a failure.

Pinned facts: the v2.0.1 code verifies and stages a release that carries the new lock and the program files of this
checkout; its runtime install accepts the new lock and installs the managed npm trees; a rollback prune removes only
the opencode-*, engram-* and ast-grep-* prefixes, so the stale jsonc-parser-* and oh-my-opencode-slim-* trees remain.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import test_lifecycle_v1_1_1_compat as v1  # the shared fixture: a release built from this checkout

ROOT = v1.ROOT
PROBE = v1.PROBE
TAG = v1.TAG
FIXTURE = v1.FIXTURES / 'release_v2_0_1'


def run_v201(op: str, *args: str):
    """One operation of the v2.0.1 code in a subprocess; the fixture is first on sys.path."""
    return v1.subprocess.run([sys.executable, str(PROBE), str(FIXTURE), op, *args],
                             capture_output=True, text=True, timeout=600, env=v1.ENV)


def last_json(proc) -> dict:
    return json.loads(proc.stdout.strip().splitlines()[-1])


class V201ReleaseFixture(v1.WebArchiveFixture):
    """A release commit whose installer and licenses are this checkout's, built as a release archive.

    The base fixture ships placeholder bytes for programs; a staged release installs with its own managed_runtime.py,
    and that file must be the real one. The commit is amended with the checkout's files and the archive rebuilt, so the
    release's MANIFEST and SHA256SUMS cover the real bytes.
    """

    def setUp(self):
        super().setUp()
        shutil.copy2(ROOT / 'managed_runtime.py', self.repo / 'managed_runtime.py')
        shutil.rmtree(self.repo / 'licenses')
        shutil.copytree(ROOT / 'licenses', self.repo / 'licenses')
        v1.git(self.repo, 'add', '-A')
        v1.git(self.repo, 'commit', '-q', '-m', 'release with the checkout installer')
        self.commit = v1.git(self.repo, 'rev-parse', 'HEAD')
        shutil.rmtree(self.out)
        v1.ra.build(self.repo, TAG, self.commit, self.out, self.dist)
        archives, _ = v1.release_fixture.runtime_packages('compat')
        lock = json.loads((self.repo / 'runtime.lock.json').read_text(encoding='utf-8'))
        for name, comp in lock['components'].items():
            (self.out / comp['asset']).write_bytes(archives[name])
        v1.ra.safe_extract(self.out / v1.ra.ARCHIVE_NAME.format(tag=TAG), self.out / 'src')


class V201StageTests(V201ReleaseFixture):
    """The v2.0.1 updater verifies and stages the new release before any stop; it refuses a tampered one."""

    def test_v2_0_1_verifies_the_new_release_archive(self):
        proc = run_v201('verify', str(self.out), TAG, self.commit)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = last_json(proc)
        self.assertTrue(result.get('verified'), result)
        self.assertIn('runtime.lock.json', result['files'])

    def test_v2_0_1_stages_the_new_release_and_lists_its_program_files(self):
        proc = run_v201('stage', str(self.out), TAG, self.commit)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = last_json(proc)
        self.assertNotIn('refused', result, result)
        self.assertTrue(result['program_set_ok'], result)
        # Files this checkout ships that v2.0.1 does not know are reported, so the change is visible in the test.
        self.assertIn('agent_roles.py', result['unknown_to_old_code'])
        self.assertIn('omo_config.py', result['unknown_to_old_code'])
        self.assertIn('managed_mcp.py', result['unknown_to_old_code'])
        # Files v2.0.1 still lists but this checkout no longer ships are not in the archive.
        self.assertNotIn('native_agents.py', result['archive_members'])
        self.assertNotIn('task_tools.py', result['archive_members'])

    def test_v2_0_1_refuses_a_release_archive_that_was_altered(self):
        archive = self.out / v1.ra.ARCHIVE_NAME.format(tag=TAG)
        archive.write_bytes(archive.read_bytes() + b'x')
        proc = run_v201('verify', str(self.out), TAG, self.commit)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('refused', last_json(proc))


class V201RuntimeInstallTests(V201ReleaseFixture):
    """The v2.0.1 updater fetches the pinned archives as release assets and installs them with the release's installer."""

    def test_v2_0_1_installs_the_new_lock_with_the_managed_npm_trees(self):
        target = self.out / 'install'
        target.mkdir()
        proc = run_v201('runtime-install', str(self.out), TAG, self.commit, str(target))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = last_json(proc)
        self.assertNotIn('refused', result, result)
        self.assertTrue(result['installed'], result)
        names = sorted(p.name for p in (target / 'runtime').iterdir())
        for prefix in ('oh-my-opencode-slim-3.0.9-', 'jsonc-parser-3.3.1-', 'opencode-2.5.1-', 'engram-3.9.0-',
                       'ast-grep-0.51.4-'):
            self.assertTrue(any(n.startswith(prefix) for n in names), (prefix, names))

    def test_v2_0_1_refuses_a_tampered_npm_archive_before_any_install(self):
        (self.out / 'oh-my-opencode-slim-3.0.9.tgz').write_bytes(b'tampered')
        target = self.out / 'install'
        target.mkdir()
        proc = run_v201('runtime-install', str(self.out), TAG, self.commit, str(target))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = last_json(proc)
        self.assertIn('refused', result, result)
        self.assertFalse((target / 'runtime').exists() and any((target / 'runtime').iterdir()))


class V201RollbackTests(unittest.TestCase):
    """A rollback to v2.0.1 finds its own packages and prunes only the prefixes it knows."""

    def _install_root(self, base: Path, active_lock: dict, previous_lock: dict | None) -> Path:
        root = base / 'install'
        (root / 'runtime').mkdir(parents=True)
        (root / 'runtime.lock.json').write_text(json.dumps(active_lock), encoding='utf-8')
        if previous_lock is not None:
            (root / 'rollback' / 'previous').mkdir(parents=True)
            (root / 'rollback' / 'previous' / 'runtime.lock.json').write_text(json.dumps(previous_lock),
                                                                              encoding='utf-8')
        return root

    def _package(self, root: Path, name: str, version: str, digest: str) -> str:
        entry = f'{name}-{version}-{digest[:12]}'
        (root / 'runtime' / entry).mkdir()
        (root / 'runtime' / entry / 'marker').write_text('x', encoding='utf-8')
        return entry

    def _lock(self, comps: dict) -> dict:
        return {'schema': 1, 'platform': 'linux-amd64',
                'components': {n: {'version': v, 'binary_sha256': d, 'asset': 'a', 'archive_sha256': d,
                                   'archive_size': 1, 'url': 'https://x.invalid/a', 'tag': 'v', 'source': 's',
                                   'commit': 'a' * 40, 'member': 'm', 'binary_size': 1, 'license': 'MIT',
                                   'license_file': 'licenses/x.txt'} for n, (v, d) in comps.items()}}

    def test_v2_0_1_rollback_keeps_its_own_packages_and_prunes_only_its_prefixes(self):
        # v2.0.1 shipped opencode, engram and ast-grep only (no OMO component), so both locks are v2.0.1-shaped.
        with tempfile.TemporaryDirectory(prefix='v201-rollback-') as base:
            new = {'opencode': ('2.5.1', 'a' * 64), 'engram': ('3.9.0', 'f' * 64)}
            old = {'opencode': ('2.5.0', 'b' * 64), 'ast-grep': ('0.51.4', 'c' * 64)}
            root = self._install_root(Path(base), self._lock(new), self._lock(old))
            keep_new = self._package(root, 'opencode', '2.5.1', 'a' * 64)
            keep_old = self._package(root, 'opencode', '2.5.0', 'b' * 64)
            stale_omo = self._package(root, 'oh-my-opencode-slim', '3.0.7', 'e' * 64)
            proc = run_v201('prune', str(root), TAG, 'commit')
            self.assertEqual(proc.returncode, 0, proc.stderr)
            remaining = last_json(proc)['remaining']
            # The active and the rollback opencode packages are kept. v2.0.1 does not know the OMO prefix, so its stale
            # tree is left in place (see the fixture README).
            self.assertIn(keep_new, remaining)
            self.assertIn(keep_old, remaining)
            self.assertIn(stale_omo, remaining)

    def test_v2_0_1_prune_removes_an_unused_opencode_package(self):
        with tempfile.TemporaryDirectory(prefix='v201-prune-') as base:
            root = self._install_root(Path(base), self._lock({'opencode': ('2.5.1', 'a' * 64)}), None)
            keep = self._package(root, 'opencode', '2.5.1', 'a' * 64)
            gone = self._package(root, 'opencode', '2.5.0', 'b' * 64)
            proc = run_v201('prune', str(root), TAG, 'commit')
            self.assertEqual(proc.returncode, 0, proc.stderr)
            remaining = last_json(proc)['remaining']
            self.assertIn(keep, remaining)
            self.assertNotIn(gone, remaining)


if __name__ == '__main__':
    unittest.main()
