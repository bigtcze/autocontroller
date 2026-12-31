"""Offline tests for `lifecycle.update` installing the managed runtime packages (issue #117, slice 3).

A release that ships runtime.lock.json has its pinned OpenCode and Engram archives uploaded as release assets. The
update fetches each one (release asset checked against its GitHub digest, else the pinned URL through a stub), checks
it against the lock, installs it with the staged tree's managed_runtime.py under the install root, and only then stops
the service. Every refusal must leave the install exactly as it was. Fake archives only: no network, no real gh, no
real OpenCode or Engram bytes.
"""
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import lifecycle as lc  # noqa: E402
import lifecycle_release  # noqa: E402
import lifecycle_service  # noqa: E402
import managed_runtime  # noqa: E402
import release_fixture as rf  # noqa: E402
from test_lifecycle_update import Base, World, program_state  # noqa: E402

OC_ASSET = rf.LOCK_ASSETS['opencode'][0]
EG_ASSET = rf.LOCK_ASSETS['engram'][0]


class RuntimeWorld(World):
    """v1.0.0 is installed without runtime packages. v1.1.0 is published with runtime packages from lock v1.1.0."""

    def __init__(self):
        super().__init__()
        self.archives, self.lock = rf.runtime_packages('v1.1.0')
        self.assets = {rf.LOCK_ASSETS[n][0]: data for n, data in self.archives.items()}
        self.commits['v1.1.0'] = self._commit('two', runtime_lock=self.lock)
        self.gh.publish('v1.1.0', self.commits['v1.1.0'], runtime=self.assets)


class RuntimeBase(Base):
    # Base.setUp supplies every stub (service, web unit, daemon-reload, enable), so no fixture reaches systemctl.
    world_class = RuntimeWorld

    def update(self, **kw):
        kw.setdefault('runtime_download', self.no_download)
        return super().update(**kw)

    def no_download(self, url, limit):
        raise AssertionError(f'no pinned download expected: {url}')

    # Operation artefacts every update attempt leaves or creates: the lock sidecars and the staging area.
    OPERATION_ENTRIES = (lc.LIFECYCLE_LOCK, lc.ONBOARDING_LOCK, 'updates')

    def install_state(self):
        """Every entry under the install root except operation artefacts.

        A refusal must leave the program set, the config, state and runtime/ exactly as they were; runtime/ is
        compared explicitly by assert_no_runtime_packages.
        """
        root = self.world.install
        names = sorted(p.name for p in root.iterdir() if p.name not in self.OPERATION_ENTRIES)
        return program_state(root, names)

    def assert_no_runtime_packages(self):
        """A refused update leaves no runtime package and no half-built staging directory under runtime/."""
        runtime = self.world.install / 'runtime'
        if runtime.exists():
            self.assertEqual(sorted(p.name for p in runtime.iterdir()), [], 'refusal left runtime/ contents')

    def package_names(self):
        runtime = self.world.install / 'runtime'
        return sorted(p.name for p in runtime.iterdir()) if runtime.is_dir() else []


class InstallOnUpdateTest(RuntimeBase):
    def test_update_installs_the_release_runtime_packages_under_the_install_root(self):
        self.update()
        self.assertEqual(self.world.tag(), 'v1.1.0')
        names = self.package_names()
        self.assertTrue(any(n.startswith('opencode-2.5.1-') for n in names), names)
        self.assertTrue(any(n.startswith('engram-3.9.0-') for n in names), names)
        for prefix in ('opencode-', 'engram-', 'ast-grep-'):
            pkg = next(self.world.install / 'runtime' / n for n in names if n.startswith(prefix))
            self.assertTrue((pkg / prefix.rstrip('-')).is_file())
            self.assertTrue((pkg / 'LICENSE').is_file())
        for prefix in ('jsonc-parser-', 'oh-my-opencode-slim-'):
            pkg = next(self.world.install / 'runtime' / n for n in names if n.startswith(prefix))
            self.assertTrue((pkg / 'package.json').is_file())
            self.assertTrue((pkg / 'LICENSE').is_file())

    def test_release_assets_are_fetched_from_the_release_not_the_pinned_url(self):
        self.update()
        downloads = [c for c in self.world.gh.calls if c[0] == 'download' and c[1] == 'v1.1.0']
        self.assertIn(('download', 'v1.1.0', OC_ASSET), downloads)
        self.assertIn(('download', 'v1.1.0', EG_ASSET), downloads)

    def test_v1_style_release_without_a_runtime_lock_installs_no_packages(self):
        # The release's own PROGRAM.json does not declare runtime.lock.json, so the staged tree has no lock.
        self.world.gh.publish('v1.2.0', self.world._commit('three', v1_runtime=True))
        self.update()
        self.assertEqual(self.world.tag(), 'v1.2.0')
        self.assertFalse((self.world.install / 'runtime').exists())


class RefusalLeavesInstallUnchangedTest(RuntimeBase):
    def test_release_asset_digest_mismatch_aborts_before_any_change(self):
        before = self.install_state()
        self.world.gh.tamper = OC_ASSET
        with self.assertRaisesRegex(lc.LifecycleError, f'{OC_ASSET} does not match its release digest'):
            self.update()
        self.assertEqual(self.install_state(), before)
        self.assert_no_runtime_packages()
        self.assertEqual(self.service.verbs, [], 'the service must not be stopped')

    def test_asset_whose_bytes_disagree_with_the_lock_aborts_before_any_change(self):
        # The GitHub digest matches the uploaded bytes, but the lock pins different bytes.
        before = self.install_state()
        self.world.gh.releases['v1.1.0']['assets'] = [
            {'name': a['name'], 'digest': 'sha256:' + '0' * 64} if a['name'] == EG_ASSET else a
            for a in self.world.gh.releases['v1.1.0']['assets']]
        self.world.gh.tamper = None
        with self.assertRaisesRegex(lc.LifecycleError, f'{EG_ASSET} does not match'):
            self.update()
        self.assertEqual(self.install_state(), before)
        self.assert_no_runtime_packages()
        self.assertEqual(self.service.verbs, [])

    def test_installer_refusal_aborts_before_stop_and_swap(self):
        # The release publishes a lock whose pins match a wrong-member archive, so the lock checks pass and the
        # staged managed_runtime.py itself refuses (its archive has no member named `opencode`).
        before = self.install_state()
        broken, lock = rf.runtime_packages('v1.1.0')
        broken['opencode'] = rf._tar_gz('not-the-member', b'junk')
        lock['components']['opencode']['archive_size'] = len(broken['opencode'])
        lock['components']['opencode']['archive_sha256'] = rf._sha(broken['opencode'])
        assets = {rf.LOCK_ASSETS[n][0]: data for n, data in broken.items()}
        commit = self.world._commit('four', runtime_lock=lock)
        self.world.gh.publish('v1.2.0', commit, runtime=assets)
        with self.assertRaisesRegex(lc.LifecycleError, 'runtime install failed'):
            self.update()
        self.assertEqual(self.install_state(), before)
        self.assert_no_runtime_packages()
        self.assertEqual(self.service.verbs, [])


class MissingAssetFallbackTest(RuntimeBase):
    def test_missing_release_asset_falls_back_to_the_pinned_url(self):
        self.world.gh.drop_asset('v1.1.0', OC_ASSET)
        seen = []

        def pinned(url, limit):
            seen.append((url, limit))
            return self.world.archives['opencode']
        self.update(runtime_download=pinned)
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0][0].endswith('/' + OC_ASSET))
        self.assertEqual(seen[0][1], len(self.world.archives['opencode']))
        self.assertNotIn(('download', 'v1.1.0', OC_ASSET), self.world.gh.calls)

    def test_pinned_download_that_fails_the_lock_refuses_before_any_change(self):
        before = self.install_state()
        self.world.gh.drop_asset('v1.1.0', OC_ASSET)
        with self.assertRaisesRegex(lc.LifecycleError, f'{OC_ASSET} does not match'):
            self.update(runtime_download=lambda url, limit: b'not the pinned bytes')
        self.assertEqual(self.install_state(), before)
        self.assert_no_runtime_packages()
        self.assertEqual(self.service.verbs, [])

    def test_pinned_download_error_refuses_before_any_change(self):
        before = self.install_state()
        self.world.gh.drop_asset('v1.1.0', OC_ASSET)

        def offline(url, limit):
            # What managed_runtime._default_download raises for any network failure.
            raise managed_runtime.ManagedRuntimeError('download failed: no route to host')
        with self.assertRaisesRegex(lc.LifecycleError, 'pinned download failed'):
            self.update(runtime_download=offline)
        self.assertEqual(self.install_state(), before)
        self.assert_no_runtime_packages()


class RollbackKeepsPackagesTest(RuntimeBase):
    def test_rollback_leaves_the_previous_package_directory_intact(self):
        self.update()
        installed = self.package_names()
        self.assertTrue(installed)
        self.rollback()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        for name in installed:
            self.assertTrue((self.world.install / 'runtime' / name).is_dir(), name)

    def test_health_failure_after_runtime_install_restores_program_and_keeps_packages(self):
        self.service.fail_start_for = {'v1.1.0'}
        with self.assertRaisesRegex(lc.LifecycleError, 'restored and running'):
            self.update()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertTrue(any(n.startswith('opencode-2.5.1-') for n in self.package_names()))


class PackageGarbageCollectionTest(RuntimeBase):
    def test_successful_update_removes_stale_packages_and_keeps_active_and_rollback(self):
        self.update()  # v1.1.0 packages: they become the rollback packages once v1.2.0 commits
        kept = self.package_names()
        stale = self.world.install / 'runtime' / 'opencode-0.0.1-000000000000'
        stale.mkdir()
        (self.world.install / 'runtime' / '.stage-leftover').mkdir()
        archives, lock = rf.runtime_packages('three')
        assets = {rf.LOCK_ASSETS[n][0]: data for n, data in archives.items()}
        self.world.gh.publish('v1.2.0', self.world._commit('three', runtime_lock=lock), runtime=assets)
        self.update()
        names = self.package_names()
        self.assertFalse(stale.exists(), 'a stale opencode package directory is removed')
        self.assertIn('.stage-leftover', names, 'anything else under runtime/ is left alone')
        self.assertTrue(set(kept) <= set(names))
        self.assertTrue(lifecycle_release._package_names(lock) <= set(names))

    def test_stale_npm_tree_directories_are_pruned_like_binary_packages(self):
        self.update()
        runtime = self.world.install / 'runtime'
        stale = [runtime / 'jsonc-parser-0.0.1-000000000000', runtime / 'oh-my-opencode-slim-0.0.1-000000000000']
        for directory in stale:
            directory.mkdir()
            (directory / 'package.json').write_text('{}\n')
        other = runtime / 'unrelated-0.0.1-000000000000'
        other.mkdir()
        lifecycle_release.prune_runtime_packages(self.world.install)
        for directory in stale:
            self.assertFalse(directory.exists(), f'a stale npm tree is removed: {directory.name}')
        self.assertTrue(other.is_dir(), 'a directory with no pinned component prefix is left alone')
        active = [n for n in self.package_names() if n.startswith('jsonc-parser-3.3.1-')]
        self.assertEqual(len(active), 1, 'the active jsonc-parser tree is kept')

    def test_unreadable_rollback_lock_removes_nothing(self):
        self.update()
        stale = self.world.install / 'runtime' / 'opencode-0.0.1-000000000000'
        stale.mkdir()
        (self.world.install / 'rollback' / 'previous' / 'runtime.lock.json').write_text('{not json')
        lifecycle_release.prune_runtime_packages(self.world.install)
        self.assertTrue(stale.is_dir(), 'no package is removed while the rollback lock cannot be read')


SERVICE_CONTROL = ('systemctl', 'systemd-run', 'loginctl')


class ServiceControlTest(RuntimeBase):
    """#339: with the web unit installed, a successful update and a rollback send no service-control command.

    The web restart runs `systemctl --user try-restart` through subprocess.run. The test refuses every service-control
    command before it runs and records it. The record is checked at the end, so a refusal that the caller turns into a
    warning (the web restart does) cannot pass silently. No systemctl binary is needed.
    """

    def test_successful_update_then_rollback_with_the_web_unit_sends_no_service_command(self):
        self.assertTrue((self.world.install / lifecycle_service.WEB_UNIT).is_file(), 'the install has the web unit')
        sent = []
        real_run = subprocess.run

        def intercept(argv, *args, **kwargs):
            if Path(str(argv[0])).name in SERVICE_CONTROL:
                sent.append(list(argv))
                raise PermissionError(f'test refused a service-control command: {argv}')
            return real_run(argv, *args, **kwargs)
        subprocess.run = intercept
        self.addCleanup(setattr, subprocess, 'run', real_run)
        self.update()
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.rollback()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertEqual(sent, [], 'a service-control command reached subprocess')


class RuntimePinValidationTest(unittest.TestCase):
    def test_pins_refuse_a_lock_without_components(self):
        with self.assertRaisesRegex(lc.LifecycleError, 'has no components'):
            lifecycle_release._runtime_pins({'schema': 1})

    def test_pins_refuse_an_unsafe_asset_name(self):
        lock = rf.runtime_packages()[1]
        lock['components']['opencode']['asset'] = '../escape.tar.gz'
        with self.assertRaisesRegex(lc.LifecycleError, 'invalid opencode entry'):
            lifecycle_release._runtime_pins(lock)

    def test_pins_refuse_a_malformed_digest(self):
        lock = rf.runtime_packages()[1]
        lock['components']['engram']['archive_sha256'] = 'x' * 10
        with self.assertRaisesRegex(lc.LifecycleError, 'invalid engram entry'):
            lifecycle_release._runtime_pins(lock)


if __name__ == '__main__':
    unittest.main()
