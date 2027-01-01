"""Offline tests for managed_runtime: lock validation, install from archives, verification, isolation,
client injection, the managed shell wrapper and the user unit.

Temporary roots and tiny fake tar.gz archives only: no network, no real OpenCode or Engram binaries.
"""
import contextlib
import hashlib
import io
import json
import os
import pty
import re
import select
import shutil
import signal
import stat
import subprocess
import tarfile
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import agent_roles
import managed_runtime as mr
import omo_config as oc
import release_fixture as rf
import storage

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / 'managed-runtime-shell'
OC_ASSET = 'opencode-linux-x64.tar.gz'
EG_ASSET = 'engram_3.9.0_linux_amd64.tar.gz'
AG_ASSET = 'app-x86_64-unknown-linux-gnu.zip'
OC_BIN = b'#!/bin/sh\necho fake-opencode\n' + b'x' * 64
EG_BIN = b'#!/bin/sh\necho fake-engram\n' + b'y' * 64
AG_BIN = b'#!/bin/sh\necho fake-ast-grep\n' + b'z' * 64


def _tgz(files=(), links=()):
    """A tar.gz with regular files (name, bytes) and symlinks (name, target)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tar:
        for name, data in files:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(data))
        for name, target in links:
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tar.addfile(info)
    return buf.getvalue()


def _zip(files=(), symlinks=()):
    """A zip with regular files (name, bytes) and symlinks (name, target), as a release zip archive carries them."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for name, data in files:
            info = zipfile.ZipInfo(name)
            info.external_attr = (stat.S_IFREG | 0o755) << 16
            zf.writestr(info, data)
        for name, target in symlinks:
            info = zipfile.ZipInfo(name)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, target)
    return buf.getvalue()


def _entry(name, version, asset, member, archive, binary, license_file):
    return {
        'version': version, 'tag': f'v{version}', 'source': f'https://github.com/example-owner/{name}',
        'commit': 'a' * 40, 'asset': asset,
        'url': f'https://github.com/example-owner/{name}/releases/download/v{version}/{asset}',
        'archive_sha256': hashlib.sha256(archive).hexdigest(), 'archive_size': len(archive),
        'member': member, 'binary_sha256': hashlib.sha256(binary).hexdigest(), 'binary_size': len(binary),
        'license': 'MIT', 'license_file': license_file,
    }


def _tree_entry(name, version, archive, installed):
    """A lock entry for an npm tree: its tarball from the registry, pinned to the installed tree (release_fixture)."""
    digest, size = rf.tree_pin(installed)
    asset = f'{name}-{version}.tgz'
    return {
        'version': version, 'tag': f'v{version}', 'source': f'https://github.com/example-owner/{name}',
        'commit': 'a' * 40, 'asset': asset, 'url': f'https://registry.npmjs.org/{name}/-/{asset}',
        'archive_sha256': hashlib.sha256(archive).hexdigest(), 'archive_size': len(archive),
        'member': 'package', 'binary_sha256': digest, 'binary_size': size,
        'license': 'MIT', 'license_file': f'licenses/{name}.txt',
    }


def generated_omo(state):
    """The OMO config managed_env generated for this state dir (issue #346): the file OMO itself reads."""
    return json.loads((state / 'config' / 'oh-my-opencode-slim.json').read_text(encoding='utf-8'))


def make_root(base, *, oc_archive=None, eg_archive=None, ag_archive=None, written=None, lock_edit=None):
    """A checkout-like root with a test lock whose digests match the fake archives.

    Returns (root, archives). `written` overrides the bytes stored under archives/<asset>. The two npm trees are
    built from release_fixture, so their pins are the installed-tree digest the real install computes.
    """
    base = Path(base)
    root = base / 'checkout'
    archives = base / 'archives'
    (root / 'licenses').mkdir(parents=True)
    (root / 'licenses' / 'opencode.txt').write_text('MIT opencode\n', encoding='utf-8')
    (root / 'licenses' / 'engram.txt').write_text('MIT engram\n', encoding='utf-8')
    (root / 'licenses' / 'ast-grep.txt').write_text('MIT ast-grep\n', encoding='utf-8')
    for name in rf.TREE_COMPONENTS:
        (root / 'licenses' / f'{name}.txt').write_bytes(rf.license_bytes(name))
    oc = oc_archive if oc_archive is not None else _tgz([('tools/extra', b'x'), ('opencode', OC_BIN)])
    eg = eg_archive if eg_archive is not None else _tgz([('tools/extra', b'z'), ('engram', EG_BIN)])
    ag = ag_archive if ag_archive is not None else _zip([('LICENSE', b'x'), ('ast-grep', AG_BIN)])
    jp_files, jp_installed = rf.tree_parts('jsonc-parser')
    omo_files, omo_installed = rf.tree_parts('oh-my-opencode-slim')
    jp = rf._tgz_files(jp_files)
    omo = rf._tgz_files(omo_files)
    lock = {'schema': 1, 'platform': 'linux-amd64', 'components': {
        'opencode': _entry('opencode', '2.5.1', OC_ASSET, 'opencode', oc, OC_BIN, 'licenses/opencode.txt'),
        'engram': _entry('engram', '3.9.0', EG_ASSET, 'engram', eg, EG_BIN, 'licenses/engram.txt'),
        'ast-grep': _entry('ast-grep', '0.51.4', AG_ASSET, 'ast-grep', ag, AG_BIN, 'licenses/ast-grep.txt'),
        'jsonc-parser': _tree_entry('jsonc-parser', '3.3.1', jp, jp_installed),
        'oh-my-opencode-slim': _tree_entry('oh-my-opencode-slim', '3.0.9', omo, omo_installed),
    }}
    if lock_edit is not None:
        lock_edit(lock)
    (root / 'runtime.lock.json').write_text(json.dumps(lock), encoding='utf-8')
    archives.mkdir()
    files = {OC_ASSET: oc, EG_ASSET: eg, AG_ASSET: ag, 'jsonc-parser-3.3.1.tgz': jp,
             'oh-my-opencode-slim-3.0.9.tgz': omo}
    files.update(written or {})
    for asset, data in files.items():
        (archives / asset).write_bytes(data)
    return root, archives


def _lock(root):
    return json.loads((root / 'runtime.lock.json').read_text(encoding='utf-8'))


class LockValidationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def _refused(self, edit, pattern=None):
        root, _ = make_root(tempfile.mkdtemp(dir=self.base), lock_edit=edit)
        if pattern is None:
            with self.assertRaises(mr.ManagedRuntimeError):
                mr.load_lock(root)
        else:
            with self.assertRaisesRegex(mr.ManagedRuntimeError, pattern):
                mr.load_lock(root)

    def test_valid_lock_loads(self):
        root, _ = make_root(self.base)
        self.assertEqual(set(mr.load_lock(root)['components']), set(mr.COMPONENTS))

    def test_real_repository_lock_is_valid(self):
        self.assertEqual(mr.load_lock(ROOT)['components']['opencode']['version'], '2.5.1')

    def test_refuses_wrong_schema_platform_and_component_set(self):
        self._refused(lambda lock: lock.update(schema=2), 'schema')
        self._refused(lambda lock: lock.update(platform='darwin-arm64'), 'schema')
        self._refused(lambda lock: lock['components'].pop('engram'), 'exactly')
        self._refused(lambda lock: lock['components'].update(extra={}), 'exactly')

    def test_refuses_unexpected_or_missing_component_keys(self):
        self._refused(lambda lock: lock['components']['engram'].update(extra='1'), 'exactly')
        self._refused(lambda lock: lock['components']['engram'].pop('commit'), 'exactly')

    def test_refuses_version_and_tag_mismatch(self):
        self._refused(lambda lock: lock['components']['opencode'].update(tag='v2.5.2'), 'tag')
        self._refused(lambda lock: lock['components']['opencode'].update(tag='2.5.2'), 'tag')
        self._refused(lambda lock: lock['components']['opencode'].update(version='2.5'), 'X.Y.Z')

    def test_tag_may_be_the_bare_version_or_its_v_prefix(self):
        # ast-grep is tagged without the v prefix (0.51.4); the lock may carry either form, never another.
        def bare(lock):
            ag = lock['components']['ast-grep']
            ag.update(tag='0.51.4', url=ag['url'].replace('/releases/download/v0.51.4/', '/releases/download/0.51.4/'))
        root, _ = make_root(self.base, lock_edit=bare)
        self.assertEqual(mr.load_lock(root)['components']['ast-grep']['tag'], '0.51.4')
        # A bare tag is refused for a component whose url does not name that tag.
        self._refused(lambda lock: lock['components']['opencode'].update(tag='2.5.1'), 'tag')

    def test_refuses_malformed_digests_and_sizes(self):
        self._refused(lambda lock: lock['components']['opencode'].update(archive_sha256='A' * 64), 'sha256')
        self._refused(lambda lock: lock['components']['opencode'].update(binary_sha256='ab' * 31), 'sha256')
        self._refused(lambda lock: lock['components']['opencode'].update(archive_size=0), 'positive')
        self._refused(lambda lock: lock['components']['engram'].update(binary_size=True), 'positive')

    def test_an_npm_tree_must_come_from_the_official_registry_tarball(self):
        # Correction E: an npm tree is refused from any URL but the official npm tarball for its own name and version.
        omo = 'oh-my-opencode-slim'
        self._refused(lambda lock: lock['components'][omo].update(
            url=f'https://github.com/{omo}/{omo}/releases/download/v3.0.9/{omo}-3.0.9.tgz'), 'url')
        self._refused(lambda lock: lock['components'][omo].update(
            url=f'https://registry.npmjs.org.example.invalid/{omo}/-/{omo}-3.0.9.tgz'), 'url')
        self._refused(lambda lock: lock['components'][omo].update(
            url=f'https://registry.npmjs.org/{omo}/-/other-3.0.9.tgz'), 'url')
        # An asset name that is not the pinned version's tarball fails the same official-tarball check.
        self._refused(lambda lock: lock['components'][omo].update(asset=f'{omo}-3.0.8.tgz'), 'official npm tarball')

    def test_refuses_non_github_or_mismatched_urls(self):
        self._refused(lambda lock: lock['components']['opencode'].update(
            url='http://github.com/example-owner/opencode/releases/download/v2.5.1/' + OC_ASSET), 'url')
        self._refused(lambda lock: lock['components']['opencode'].update(
            url='https://example.invalid/releases/download/v2.5.1/' + OC_ASSET), 'url')
        self._refused(lambda lock: lock['components']['opencode'].update(
            url='https://github.com/example-owner/opencode/releases/download/v2.5.1/other.tar.gz'), 'url')

    def test_refuses_unsafe_member_and_missing_license(self):
        self._refused(lambda lock: lock['components']['opencode'].update(member='../opencode'), 'member')
        self._refused(lambda lock: lock['components']['opencode'].update(member='bin/opencode'), 'member')
        self._refused(lambda lock: lock['components']['opencode'].update(license_file='licenses/missing.txt'),
                      'license_file')
        self._refused(lambda lock: lock['components']['opencode'].update(license_file='../secret'), 'license_file')

    def test_refuses_unreadable_lock(self):
        root, _ = make_root(self.base)
        (root / 'runtime.lock.json').write_text('{not json', encoding='utf-8')
        with self.assertRaises(mr.ManagedRuntimeError):
            mr.load_lock(root)


class _Exec(Exception):
    """Raised by the mocked os.execve so a successful exec ends main() instead of replacing the test process."""


def _no_download(url, limit):
    raise AssertionError(f'unexpected network access: {url}')


class InstallTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def test_installs_only_the_pinned_member_from_archives_dir(self):
        root, archives = make_root(self.base)
        self.assertEqual(mr.install(root, archives, download=_no_download), list(mr.COMPONENTS))
        for name, data in (('opencode', OC_BIN), ('engram', EG_BIN), ('ast-grep', AG_BIN)):
            path = mr.binary(name, root, verify=True)
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
            self.assertEqual((path.parent / 'LICENSE').read_text(encoding='utf-8'),
                             (root / 'licenses' / f'{name}.txt').read_text(encoding='utf-8'))
        for name in ('opencode', 'engram', 'ast-grep'):
            package = mr.package_dir(name, root)
            self.assertEqual(sorted(p.name for p in package.iterdir()), ['LICENSE', name])

    def test_installs_npm_trees_with_only_the_run_time_files_and_offline_jsonc_parser(self):
        root, archives = make_root(self.base)
        # OMO's jsonc-parser dependency is installed first (COMPONENTS order) and copied into its node_modules.
        mr.install(root, archives, components=('jsonc-parser', 'oh-my-opencode-slim'), download=_no_download)
        omo = mr.package_dir('oh-my-opencode-slim', root)
        jsonc = mr.package_dir('jsonc-parser', root)
        # jsonc-parser was installed as a dependency; the OMO tree carries a verified copy of it.
        self.assertTrue(jsonc.is_dir())
        self.assertEqual(mr.installed('jsonc-parser', root, verify=True), jsonc)
        self.assertEqual(sorted(p.name for p in omo.iterdir()), ['LICENSE', 'dist', 'node_modules', 'package.json', 'src'])
        self.assertTrue((omo / 'node_modules' / 'jsonc-parser' / 'lib' / 'umd' / 'main.js').is_file())
        self.assertFalse((omo / 'README.md').exists(), 'files outside the run-time set are not installed')
        self.assertEqual(mr.installed('oh-my-opencode-slim', root, verify=True), omo)
        with self.assertRaisesRegex(mr.ManagedRuntimeError, 'not a binary'):
            mr.binary('oh-my-opencode-slim', root)

    def test_second_install_skips_verified_packages(self):
        root, archives = make_root(self.base)
        mr.install(root, archives, download=_no_download)
        self.assertEqual(mr.install(root, archives, download=_no_download), [])

    def test_components_subset_installs_only_requested(self):
        root, archives = make_root(self.base)
        self.assertEqual(mr.install(root, archives, components=('engram',), download=_no_download), ['engram'])
        with self.assertRaises(mr.ManagedRuntimeError):
            mr.binary('opencode', root)

    def test_rejects_unknown_component_names(self):
        root, archives = make_root(self.base)
        with self.assertRaises(mr.ManagedRuntimeError):
            mr.install(root, archives, components=('opencode', 'nope'), download=_no_download)
        with self.assertRaises(mr.ManagedRuntimeError):
            mr.install(root, archives, components='engram', download=_no_download)

    def test_refuses_archive_with_wrong_sha256(self):
        same_length_other = bytes(len(_tgz([('opencode', OC_BIN)])))
        root, archives = make_root(self.base, written={OC_ASSET: same_length_other})
        with self.assertRaisesRegex(mr.ManagedRuntimeError, 'SHA256'):
            mr.install(root, archives, components=('opencode',), download=_no_download)
        self.assertFalse((root / 'runtime').exists() and any((root / 'runtime').iterdir()))

    def test_refuses_symlink_member(self):
        bad = _tgz(links=[('opencode', '/etc/passwd')])
        root, archives = make_root(self.base, oc_archive=bad)
        with self.assertRaisesRegex(mr.ManagedRuntimeError, 'regular file'):
            mr.install(root, archives, components=('opencode',), download=_no_download)

    def test_refuses_duplicate_member(self):
        dup = _tgz([('opencode', OC_BIN), ('opencode', OC_BIN)])
        root, archives = make_root(self.base, oc_archive=dup)
        with self.assertRaisesRegex(mr.ManagedRuntimeError, 'duplicate'):
            mr.install(root, archives, components=('opencode',), download=_no_download)

    def test_refuses_missing_member(self):
        root, archives = make_root(self.base, oc_archive=_tgz([('other', OC_BIN)]))
        with self.assertRaisesRegex(mr.ManagedRuntimeError, 'no member'):
            mr.install(root, archives, components=('opencode',), download=_no_download)

    def test_refuses_member_with_wrong_binary_digest(self):
        root, archives = make_root(self.base, oc_archive=_tgz([('opencode', b'z' * len(OC_BIN))]))
        # Archive digests are rebuilt by make_root from the archive bytes, so only the binary check can fail.
        with self.assertRaisesRegex(mr.ManagedRuntimeError, 'SHA256'):
            mr.install(root, archives, components=('opencode',), download=_no_download)

    def test_zip_member_is_installed_and_bad_zip_members_are_refused(self):
        root, archives = make_root(self.base)
        self.assertEqual(mr.install(root, archives, components=('ast-grep',), download=_no_download), ['ast-grep'])
        self.assertEqual(mr.binary('ast-grep', root, verify=True).read_bytes(), AG_BIN)
        cases = {
            'symlink': (_zip(symlinks=[('ast-grep', '/etc/passwd')]), 'regular file'),
            'duplicate': (_zip([('ast-grep', AG_BIN), ('ast-grep', AG_BIN)]), 'duplicate'),
            'missing': (_zip([('other', AG_BIN)]), 'no member'),
            'wrong size': (_zip([('ast-grep', AG_BIN + b'!')]), 'size'),
        }
        for label, (archive, message) in cases.items():
            with self.subTest(label):
                bad_root, bad_archives = make_root(tempfile.mkdtemp(dir=self.base), ag_archive=archive)
                with self.assertRaisesRegex(mr.ManagedRuntimeError, message):
                    mr.install(bad_root, bad_archives, components=('ast-grep',), download=_no_download)

    def test_without_archives_dir_downloads_the_pinned_url(self):
        root, archives = make_root(self.base)
        calls = []

        def fake_download(url, limit):
            calls.append((url, limit))
            return (archives / OC_ASSET).read_bytes()

        self.assertEqual(mr.install(root, None, components=('opencode',), download=fake_download), ['opencode'])
        self.assertEqual(calls, [(_lock(root)['components']['opencode']['url'],
                                  _lock(root)['components']['opencode']['archive_size'])])


class TreeVerificationTests(unittest.TestCase):
    """The installed npm tree is pinned as a whole: a missing, altered or extra file fails `verify`."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root, self.archives = make_root(self.base)
        mr.install(self.root, self.archives, components=('jsonc-parser', 'oh-my-opencode-slim'),
                   download=_no_download)
        self.tree = mr.package_dir('oh-my-opencode-slim', self.root)

    def test_intact_tree_verifies(self):
        self.assertEqual(mr.installed('oh-my-opencode-slim', self.root, verify=True), self.tree)

    def test_altered_file_of_the_same_size_fails_only_verify(self):
        target = self.tree / 'dist' / 'index.js'
        target.write_bytes(b'Q' * target.stat().st_size)
        self.assertEqual(mr.installed('oh-my-opencode-slim', self.root), self.tree)
        with self.assertRaisesRegex(mr.ManagedRuntimeError, 'tree digest'):
            mr.installed('oh-my-opencode-slim', self.root, verify=True)

    def test_missing_file_is_refused(self):
        (self.tree / 'package.json').unlink()
        with self.assertRaisesRegex(mr.ManagedRuntimeError, 'wrong size|tree digest'):
            mr.installed('oh-my-opencode-slim', self.root, verify=True)

    def test_extra_file_is_refused(self):
        (self.tree / 'dist' / 'extra.js').write_bytes(b'injected\n')
        with self.assertRaisesRegex(mr.ManagedRuntimeError, 'wrong size|tree digest'):
            mr.installed('oh-my-opencode-slim', self.root, verify=True)

    def test_extra_file_in_the_copied_dependency_is_refused(self):
        (self.tree / 'node_modules' / 'jsonc-parser' / 'lib' / 'umd' / 'evil.js').write_bytes(b'injected\n')
        with self.assertRaisesRegex(mr.ManagedRuntimeError, 'wrong size|tree digest'):
            mr.installed('oh-my-opencode-slim', self.root, verify=True)

    def test_symlink_inside_the_tree_is_refused(self):
        (self.tree / 'dist' / 'link.js').symlink_to(self.tree / 'package.json')
        with self.assertRaisesRegex(mr.ManagedRuntimeError, 'link or a non-regular'):
            mr.installed('oh-my-opencode-slim', self.root, verify=True)

    def test_the_run_gate_passes_the_intact_omo_tree_and_refuses_a_same_size_edit(self):
        # Issue #346: `run` (including --standalone) verifies the OMO tree before any client passthrough.
        mr._verify_omo_tree(self.root)
        target = self.tree / 'dist' / 'index.js'
        target.write_bytes(b'Q' * target.stat().st_size)
        with self.assertRaisesRegex(mr.ManagedRuntimeError, 'tree digest.*Reinstall the pinned runtime'):
            mr._verify_omo_tree(self.root)

    def test_a_tampered_jsonc_parser_package_fails_its_own_pin(self):
        # Same length, different bytes: only the tree digest can catch it.
        target = mr.package_dir('jsonc-parser', self.root) / 'package.json'
        target.write_bytes(b'Q' * target.stat().st_size)
        with self.assertRaisesRegex(mr.ManagedRuntimeError, 'tree digest'):
            mr.installed('jsonc-parser', self.root, verify=True)

    def _tree_archive_case(self, data, message):
        """Repin the OMO archive to `data` (so only the member check can refuse it), then install it."""
        def repin(lock):
            comp = lock['components']['oh-my-opencode-slim']
            comp.update(archive_sha256=hashlib.sha256(data).hexdigest(), archive_size=len(data))
        root, archives = make_root(tempfile.mkdtemp(dir=self.base), lock_edit=repin,
                                   written={'oh-my-opencode-slim-3.0.9.tgz': data})
        with self.assertRaisesRegex(mr.ManagedRuntimeError, message):
            mr.install(root, archives, components=('oh-my-opencode-slim',), download=_no_download)
        self.assertFalse((root / 'runtime').exists() and any((root / 'runtime').iterdir()))

    def test_unsafe_tree_members_refuse_the_whole_archive(self):
        cases = {
            'traversal': ([('package/../escape.js', b'x')], 'unsafe path'),
            'absolute': ([('/package/package.json', b'x')], 'outside the package prefix'),
            'outside prefix': ([('other/package.json', b'x')], 'outside the package prefix'),
            'duplicate': ([('package/package.json', b'x'), ('package/package.json', b'y')], 'duplicate'),
            'file then nested path': ([('package/dist/a', b'x'), ('package/dist/a/b', b'y')], 'cannot read package archive'),
        }
        for label, (members, message) in cases.items():
            with self.subTest(label):
                self._tree_archive_case(_tgz(members), message)

    def test_a_symlink_member_in_a_tree_archive_is_refused(self):
        self._tree_archive_case(_tgz(links=[('package/dist/index.js', '/etc/passwd')]), 'not a regular file')

    def test_an_installed_member_over_the_member_limit_refuses_the_archive(self):
        # Correction E: MAX_MEMBER_BYTES is enforced on every installed npm member, before its bytes are written.
        with mock.patch.object(mr, 'MAX_MEMBER_BYTES', 8):
            self._tree_archive_case(_tgz([('package/dist/index.js', b'0123456789')]), 'too large')

    def test_a_tree_over_the_tree_limit_refuses_the_archive(self):
        # Correction E: MAX_TREE_BYTES caps the sum of the installed files, so many small members can still be refused.
        members = [(f'package/dist/f{i}.js', b'x' * 10) for i in range(4)]
        with mock.patch.object(mr, 'MAX_TREE_BYTES', 25):
            self._tree_archive_case(_tgz(members), 'size limit')

    def test_a_member_outside_the_run_time_files_is_not_counted_against_the_tree_limit(self):
        # Only the files _tree_wanted keeps are written, so only they count; a large file the tree does not install is skipped.
        members = [('package/README.md', b'x' * 1000), ('package/package.json', b'{}')]
        with mock.patch.object(mr, 'MAX_TREE_BYTES', 25):
            dest = Path(tempfile.mkdtemp(dir=self.base))
            mr._extract_tree('oh-my-opencode-slim', _tgz(members), dest)
        self.assertEqual(sorted(p.name for p in dest.iterdir()), ['package.json'])


class BinaryVerificationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root, self.archives = make_root(self.base)
        mr.install(self.root, self.archives, download=_no_download)
        self.path = mr.binary('opencode', self.root)

    def test_missing_package_is_refused(self):
        self.path.unlink()
        with self.assertRaisesRegex(mr.ManagedRuntimeError, 'not installed'):
            mr.binary('opencode', self.root)

    def test_symlinked_binary_is_refused(self):
        real = self.path.with_name('real')
        self.path.rename(real)
        self.path.symlink_to(real)
        with self.assertRaisesRegex(mr.ManagedRuntimeError, 'regular non-symlink'):
            mr.binary('opencode', self.root)

    def test_wrong_size_is_refused(self):
        self.path.write_bytes(OC_BIN + b'!')
        with self.assertRaisesRegex(mr.ManagedRuntimeError, 'size'):
            mr.binary('opencode', self.root)

    def test_not_executable_is_refused(self):
        self.path.chmod(0o600)
        with self.assertRaisesRegex(mr.ManagedRuntimeError, 'executable'):
            mr.binary('opencode', self.root)

    def test_same_size_different_content_fails_only_verify(self):
        self.path.write_bytes(b'Q' * len(OC_BIN))
        self.path.chmod(0o700)
        self.assertEqual(mr.binary('opencode', self.root), self.path)
        with self.assertRaisesRegex(mr.ManagedRuntimeError, 'SHA256'):
            mr.binary('opencode', self.root, verify=True)


class ManagedEnvTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root, archives = make_root(self.base)
        # managed_env loads the installed oh-my-opencode-slim tree (issue #346), so the pinned trees are installed first.
        mr.install(self.root, archives, components=('jsonc-parser', 'oh-my-opencode-slim'), download=_no_download)
        self.state = self.base / 'state'
        patcher = mock.patch.dict(os.environ, {mr.ENV_STATE: str(self.state)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_command_owner_reaches_the_server_env_so_the_unit_can_scope_commands(self):
        # Issue #362: the unit's AUTOCONTROLLER_COMMAND_OWNER is on the server allow-list. Without it the shell would
        # not see the owner and tool commands would run unscoped.
        base = {'PATH': '/usr/bin', 'AUTOCONTROLLER_COMMAND_OWNER': 'autocontroller-runtime.service'}
        env = mr.managed_env(base, self.root)
        self.assertEqual(env['AUTOCONTROLLER_COMMAND_OWNER'], 'autocontroller-runtime.service')

    def test_isolates_home_xdg_and_opencode_config_and_records_originals(self):
        base = {'PATH': '/usr/bin', 'HOME': '/home/example', 'XDG_DATA_HOME': '/home/example/.local/share',
                'OPENCODE_CONFIG_DIR': '/home/example/.config/opencode', 'OPENCODE': '1',
                'OPENCODE_SERVER_PASSWORD': 'stale', 'OPENCODE_PASSWORD': 'stale'}
        env = mr.managed_env(base, self.root, write_tool_env=True)
        self.assertEqual(env['HOME'], str(self.state / 'home'))
        self.assertEqual(env['XDG_CONFIG_HOME'], str(self.state / 'home' / '.config'))
        self.assertEqual(env['XDG_DATA_HOME'], str(self.state / 'data'))
        self.assertEqual(env['XDG_STATE_HOME'], str(self.state / 'state'))
        self.assertEqual(env['XDG_CACHE_HOME'], str(self.state / 'cache'))
        self.assertEqual(env['OPENCODE_CONFIG_DIR'], str(self.state / 'config'))
        tool_env = (self.state / 'tool-env').read_text(encoding='utf-8')
        self.assertIn("AUTOCONTROLLER_TOOL_ORIG_HOME='/home/example'", tool_env)
        self.assertIn("AUTOCONTROLLER_TOOL_ORIG_XDG_DATA_HOME='/home/example/.local/share'", tool_env)
        self.assertIn('AUTOCONTROLLER_TOOL_UNSET_XDG_CONFIG_HOME=1', tool_env)
        # The two controller names the server gets: the state path, and the startup operator-server list (issue #359).
        self.assertEqual(sorted(k for k in env if k.startswith('AUTOCONTROLLER_')),
                         ['AUTOCONTROLLER_RUNTIME_STATE', 'AUTOCONTROLLER_STARTUP_MCP'])
        self.assertNotIn('OPENCODE', env)
        self.assertNotIn('OPENCODE_SERVER_PASSWORD', env)
        self.assertNotIn('OPENCODE_PASSWORD', env)
        self.assertEqual(env['PATH'], '/usr/bin')

    def test_the_startup_mcp_list_names_every_configured_operator_server_and_fails_closed(self):
        # Issue #359: the background-shell plugin refuses a tool of a server configured after start. The list is every
        # operator server present at start (disabled ones too; legacy flat entries too; the controller's own are not).
        config = self.state / 'config'
        config.mkdir(mode=0o700, parents=True, exist_ok=True)
        doc = {'$schema': 'https://opencode.ai/config.json',
               'mcp': {'servers': {'exa': {'type': 'local', 'command': ['x']},
                                   'off': {'type': 'local', 'command': ['x'], 'disabled': True}},
                       'legacy_one': {'type': 'local', 'command': ['x']}}}
        (config / 'opencode.json').write_text(json.dumps(doc), encoding='utf-8')
        env = mr.managed_env({'PATH': '/usr/bin'}, self.root)
        self.assertEqual(json.loads(env['AUTOCONTROLLER_STARTUP_MCP']), ['exa', 'legacy_one', 'off'])
        # The server loads opencode.jsonc too, so its servers are startup servers, not later additions.
        (config / 'opencode.jsonc').write_text('// more\n{"mcp": {"servers": {"corp": {"type": "local", "command": ["x"]}}}}',
                                               encoding='utf-8')
        env = mr.managed_env({'PATH': '/usr/bin'}, self.root)
        self.assertEqual(json.loads(env['AUTOCONTROLLER_STARTUP_MCP']), ['corp', 'exa', 'legacy_one', 'off'])
        (config / 'opencode.jsonc').unlink()
        # The plugin keeps its own copy of the controller's server names.
        plugin = (ROOT / 'opencode-plugin' / 'background-shell' / 'index.js').read_text(encoding='utf-8')
        copy = re.search(r'const MANAGED = new Set\((\[[^\]]*\])\)', plugin).group(1)
        self.assertEqual(set(json.loads(copy)), set(mr.MANAGED_MCP_NAMES))
        # An unreadable managed config is refused before the list is read: managed_env raises, so no env is written.
        (config / 'opencode.json').write_text('{not json', encoding='utf-8')
        with self.assertRaises(mr.ManagedRuntimeError):
            mr.managed_env({'PATH': '/usr/bin'}, self.root)

    def test_server_env_is_an_allow_list_without_provider_or_cloud_credentials(self):
        base = {'PATH': '/usr/bin', 'HOME': '/home/example', 'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8',
                'TZ': 'UTC', 'TERM': 'xterm', 'SSL_CERT_FILE': '/etc/ssl/cert.pem',
                'HTTPS_PROXY': 'http://127.0.0.1:9',
                'OPENAI_API_KEY': 'sk-poison-openai', 'ANTHROPIC_API_KEY': 'ant-poison',
                'OPENROUTER_API_KEY': 'or-poison', 'GITHUB_TOKEN': 'gh-poison', 'GH_TOKEN': 'gh-poison2',
                'AWS_SECRET_ACCESS_KEY': 'aws-poison', 'AZURE_CLIENT_SECRET': 'az-poison',
                'GOOGLE_APPLICATION_CREDENTIALS': '/home/example/gcp.json', 'VERTEX_PROJECT': 'vx',
                'SOME_SERVICE_TOKEN': 'tok-poison', 'MY_PASSWORD': 'pw-poison'}
        env = mr.managed_env(base, self.root)
        values = set(env.values())
        for secret in ('sk-poison-openai', 'ant-poison', 'or-poison', 'gh-poison', 'gh-poison2', 'aws-poison',
                       'az-poison', '/home/example/gcp.json', 'vx', 'tok-poison', 'pw-poison'):
            self.assertNotIn(secret, values, f'{secret} must not reach the server environment')
        for name in ('OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'GITHUB_TOKEN', 'GH_TOKEN', 'AWS_SECRET_ACCESS_KEY'):
            self.assertNotIn(name, env)
        self.assertEqual(env['PATH'], '/usr/bin')
        self.assertEqual(env['LC_ALL'], 'C.UTF-8')
        self.assertEqual(env['TZ'], 'UTC')
        self.assertEqual(env['SSL_CERT_FILE'], '/etc/ssl/cert.pem')
        self.assertEqual(env['HTTPS_PROXY'], 'http://127.0.0.1:9')

    def test_credential_names_are_absent_from_server_env_and_tool_env(self):
        base = {'PATH': '/usr/bin', 'HOME': '/home/example', 'SSH_AUTH_SOCK': '/run/ssh.sock',
                'OPENAI_API_KEY': 'sk-cred-openai', 'ANTHROPIC_API_KEY': 'sk-cred-anthropic',
                'GH_TOKEN': 'gh-cred', 'GITHUB_TOKEN': 'gh-cred2', 'GH_ENTERPRISE_TOKEN': 'gh-cred3',
                'AWS_SECRET_ACCESS_KEY': 'aws-cred', 'MY_SERVICE_PASSWORD': 'pw-cred',
                'VERTEX_PROJECT': 'vx-cred', 'GOOGLE_APPLICATION_CREDENTIALS': '/home/example/gcp.json'}
        env = mr.managed_env(base, self.root, write_tool_env=True)
        text = (self.state / 'tool-env').read_text(encoding='utf-8')
        for name, value in base.items():
            if not mr.is_credential_env(name):
                continue
            self.assertNotIn(name, env)
            self.assertNotIn(value, env.values())
            self.assertNotIn(name, text)
            self.assertNotIn(value, text)

    def test_non_credential_dropped_variables_are_restored_from_tool_env(self):
        base = {'PATH': '/usr/bin', 'HOME': '/home/example', 'SSH_AUTH_SOCK': '/run/ssh.sock',
                'GIT_SSH_COMMAND': 'ssh -v', 'MISE_DATA_DIR': '/home/example/.local/mise', 'EDITOR': "vi 'x'",
                'XDG_RUNTIME_DIR': '/run/user/1000', 'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/run/bus'}
        env = mr.managed_env(base, self.root, write_tool_env=True)
        for name in ('SSH_AUTH_SOCK', 'GIT_SSH_COMMAND', 'MISE_DATA_DIR', 'EDITOR', 'XDG_RUNTIME_DIR',
                     'DBUS_SESSION_BUS_ADDRESS'):
            self.assertNotIn(name, env)
        text = (self.state / 'tool-env').read_text(encoding='utf-8')
        self.assertIn("AUTOCONTROLLER_TOOL_ORIG_SSH_AUTH_SOCK='/run/ssh.sock'", text)
        self.assertIn("AUTOCONTROLLER_TOOL_ORIG_GIT_SSH_COMMAND='ssh -v'", text)
        self.assertIn("AUTOCONTROLLER_TOOL_ORIG_EDITOR='vi '\\''x'\\'''", text)
        tool_env = self.state / 'tool-env'
        self.assertEqual(tool_env.stat().st_mode & 0o777, 0o600)

    def test_only_runtime_serve_writes_tool_env(self):
        mr.managed_env({'PATH': '/usr/bin', 'SSH_AUTH_SOCK': '/run/ssh.sock'}, self.root)
        self.assertFalse((self.state / 'tool-env').exists(), 'default managed_env must not write tool-env')

    def test_skips_a_caller_value_with_a_newline_or_nul_and_still_starts(self):
        env = mr.managed_env({'PATH': '/usr/bin', 'SSH_AUTH_SOCK': 'line1\nline2', 'EDITOR': 'vi\0x',
                              'GIT_SSH_COMMAND': 'ssh -v'}, self.root, write_tool_env=True)
        self.assertEqual(env['PATH'], '/usr/bin')
        text = (self.state / 'tool-env').read_text(encoding='utf-8')
        self.assertNotIn('SSH_AUTH_SOCK', text)
        self.assertNotIn('EDITOR', text)
        self.assertIn("AUTOCONTROLLER_TOOL_ORIG_GIT_SSH_COMMAND='ssh -v'", text)

    def test_managed_env_always_sets_the_state_var_to_the_resolved_base(self):
        env = mr.managed_env({'PATH': '/usr/bin'}, self.root)
        self.assertEqual(env['AUTOCONTROLLER_RUNTIME_STATE'], str(self.state))
        self.assertEqual(env['AUTOCONTROLLER_RUNTIME_STATE'], str(mr.state_dir(self.root)))

    def test_bad_names_and_bash_functions_are_never_written_to_tool_env(self):
        base = {'PATH': '/usr/bin', 'my-var': 'dash', 'x$(touch /tmp/pwned)': 'inject',
                'BASH_FUNC_foo%%': '() { echo pwned; }', 'GOOD_NAME': 'kept', '1LEADING': 'digit'}
        mr.managed_env(base, self.root, write_tool_env=True)
        text = (self.state / 'tool-env').read_text(encoding='utf-8')
        self.assertIn("AUTOCONTROLLER_TOOL_ORIG_GOOD_NAME='kept'", text)
        for bad in ('my-var', 'x$(touch', 'BASH_FUNC_', '1LEADING'):
            self.assertNotIn(bad, text)
        for line in text.splitlines():
            if line.startswith('AUTOCONTROLLER_TOOL_'):
                self.assertRegex(line, r"^AUTOCONTROLLER_TOOL_(ORIG|UNSET)_[A-Za-z_][A-Za-z0-9_]*=")

    def test_bash_readonly_caller_names_do_not_break_tool_commands(self):
        # bash refuses to export these (`export SHELLOPTS=x` is "readonly variable"), so replaying them
        # from tool-env under `set -e` would exit 1 for every tool command.
        base = {'PATH': '/usr/bin', 'SSH_AUTH_SOCK': '/run/ssh.sock', 'SHELLOPTS': 'braceexpand:hashall',
                'BASHOPTS': 'cmdhist', 'BASH_VERSINFO': 'x', 'EUID': '1000', 'PPID': '1', 'UID': '1000'}
        env = mr.managed_env(base, self.root, write_tool_env=True)
        result = subprocess.run([str(SHELL), '-c', 'env'], env=env, capture_output=True, text=True,
                                timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
        self.assertEqual(seen['SSH_AUTH_SOCK'], '/run/ssh.sock')
        text = (self.state / 'tool-env').read_text(encoding='utf-8')
        for name in ('SHELLOPTS', 'BASHOPTS', 'BASH_VERSINFO', 'EUID', 'PPID', 'UID'):
            self.assertNotIn(f'AUTOCONTROLLER_TOOL_ORIG_{name}=', text)

    def test_a_bash_function_export_does_not_stop_runtime_serve_from_starting(self):
        env = mr.managed_env({'PATH': '/usr/bin', 'BASH_FUNC_ls%%': '() { echo x; }'}, self.root,
                             write_tool_env=True)
        self.assertEqual(env['PATH'], '/usr/bin')

    def test_names_for_bash_sourcing_must_be_plain_identifiers(self):
        self.assertIsNotNone(mr.TOOL_ENV_NAME_RE.fullmatch('SSH_AUTH_SOCK'))
        for bad in ('my-var', 'x$(touch', 'a b', ''):
            self.assertIsNone(mr.TOOL_ENV_NAME_RE.fullmatch(bad), bad)

    def test_sets_the_fixed_isolation_flags_and_inline_config(self):
        env = mr.managed_env({}, self.root)
        self.assertEqual(env['OPENCODE_DISABLE_AUTOUPDATE'], '1')
        self.assertEqual(env['OPENCODE_DISABLE_CLAUDE_CODE'], '1')
        self.assertEqual(env['OPENCODE_DISABLE_MODELS_FETCH'], '1')
        self.assertEqual(env['OPENCODE_DISABLE_PROJECT_CONFIG'], '1')
        config = json.loads(env['OPENCODE_CONFIG_CONTENT'])
        self.assertEqual({k: v for k, v in config.items() if k not in ('agent', 'agents', 'mcp')},
                         {'update': 'disable', 'share': 'disabled', 'shell': str(self.root / 'managed-runtime-shell'),
                          # Exactly two plugins: the controller's background shell and the installed OMO tree (issue #346).
                          'plugins': [str(self.root / 'opencode-plugin' / 'background-shell'),
                                      str(mr.installed('oh-my-opencode-slim', self.root))]})
        # The decision and probe agents are both in the one merged `agents` block, each from its single source.
        import opencode_probe
        import release_policy
        self.assertEqual(config['agents'], {**release_policy.DECISION_AGENT_CONFIG['agents'],
                                            **opencode_probe.PROBE_AGENT_CONFIG})
        self.assertEqual(set(config['agents']), {release_policy.DECISION_AGENT, opencode_probe.PROBE_AGENT})
        # The only controller MCP server is the structural search (issue #346): child status and cancel are OMO's.
        self.assertEqual(config['mcp'], {'ast_grep': {'type': 'local', 'codemode': False,
                                                      'command': [mr.sys.executable, str(self.root / 'ast_grep_tools.py')]}})
        # The five roles come from oh-my-opencode-slim: the inline config names only the builtins it disables.
        self.assertEqual(set(config['agent']), {'build', 'general', 'explore', 'plan'})

    def test_derived_agents_use_the_database_rows_and_fall_back_to_the_default_model(self):
        db = self.base / 'controller.db'
        storage.create_database(db, origin='fresh')
        store = storage.Store(db)
        self.addCleanup(store.close)
        with store.write() as tx:
            tx.set_role_model('oracle', 'openai/gpt-5', 'high')
        env = mr.managed_env({'AUTOCONTROLLER_DB': str(db)}, self.root)
        agents = generated_omo(self.state)['agents']
        self.assertEqual(agents['oracle'], {'model': 'openai/gpt-5', 'variant': 'high',
                                            'permission': oc.ROLE_PERMISSIONS['oracle']})
        self.assertNotIn('model', agents['fixer'], 'no managed default in this config: the role has no model key')
        self.assertNotIn('agent', json.loads(env['OPENCODE_CONFIG_CONTENT']).get('agent', {}).get('fixer', {}))

    def test_an_unset_role_gets_the_managed_default_model_not_the_explorers(self):
        # Issue #346 letter A: OMO gives an unset fixer the explorer's model; the generated config names the managed
        # default for every role with no row, so an upgraded install's fixer keeps its default model.
        db = self.base / 'controller.db'
        storage.create_database(db, origin='fresh')
        store = storage.Store(db)
        self.addCleanup(store.close)
        with store.write() as tx:
            tx.set_role_model('explorer', 'openai/gpt-5-mini', 'low')
        mr.managed_env({'AUTOCONTROLLER_DB': str(db)}, self.root)  # creates config/opencode.json on a fresh state
        config = self.state / 'config' / 'opencode.json'
        doc = json.loads(config.read_text(encoding='utf-8'))
        doc['model'] = 'example-provider/default'
        config.write_text(json.dumps(doc), encoding='utf-8')
        mr.managed_env({'AUTOCONTROLLER_DB': str(db)}, self.root)
        agents = generated_omo(self.state)['agents']
        self.assertEqual(agents['explorer']['model'], 'openai/gpt-5-mini')
        self.assertEqual(agents['fixer']['model'], 'example-provider/default', 'the managed default, not the explorer')
        self.assertNotIn('variant', agents['fixer'], 'the default carries no variant')

    def test_roles_digest_describes_the_rows_the_server_is_configured_from(self):
        # NB7: the server's agents and the digest the web service compares both come from ONE set of rows. A row
        # changed in the database after the read must not appear in the digest of a server started before it.
        rows = {'oracle': {'model': 'openai/gpt-5', 'variant': 'high'}}
        mr.managed_env({}, self.root, role_rows=rows)
        self.assertEqual(generated_omo(self.state)['agents']['oracle']['model'], 'openai/gpt-5')
        digest = mr.roles_digest(rows)
        self.assertEqual(digest, mr.roles_digest(dict(rows)))
        changed = {'oracle': {'model': 'openai/gpt-6', 'variant': 'high'}}
        self.assertNotEqual(digest, mr.roles_digest(changed))
        self.assertIsNone(mr.roles_digest(None))

    def _write_operator(self, text: str):
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.state / oc.OPERATOR_FILE).write_text(text, encoding='utf-8')

    def test_no_operator_file_keeps_the_rows_only_digest_so_an_upgrade_shows_no_pending(self):
        # Issue #346 digest fold: with no operator settings, roles_sha256 is exactly the value it was before the fold.
        rows = {'oracle': {'model': 'openai/gpt-5', 'variant': 'high'}}
        self.assertFalse((self.state / oc.OPERATOR_FILE).exists())
        self.assertEqual(mr.served_roles_digest(self.root, rows), mr.roles_digest(rows))
        self.assertEqual(mr.roles_digest(rows, {}), mr.roles_digest(rows))
        self.assertEqual(mr.roles_digest(rows, None), mr.roles_digest(rows))

    def test_a_saved_operator_setting_changes_the_digest_and_is_pending_until_restart(self):
        rows = {'oracle': {'model': 'openai/gpt-5', 'variant': 'high'}}
        before = mr.roles_digest(rows)
        operator = {'agents': {'oracle': {'temperature': 0.2}}}
        self.assertNotEqual(mr.roles_digest(rows, operator), before)
        # The file on disk is what the web and quota compare with the digest serve wrote.
        self._write_operator(json.dumps(operator))
        self.assertEqual(mr.served_roles_digest(self.root, rows), mr.roles_digest(rows, operator))
        self.assertNotEqual(mr.served_roles_digest(self.root, rows), before)

    def test_an_unreadable_operator_file_is_unknown_never_a_clean_digest(self):
        rows = {'oracle': {'model': 'openai/gpt-5', 'variant': 'high'}}
        self._write_operator('{"not_allowed": true}')
        self.assertIsNone(mr.served_roles_digest(self.root, rows))
        self.assertIsNone(mr.operator_now(self.root))

    def test_serve_refuses_an_invalid_operator_file_before_it_starts_anything(self):
        self._write_operator('{"agents": {"orchestrator": {"model": "x/y"}}}')
        rows = {}
        with mock.patch.object(mr, 'load_lock', return_value={'components': {}}), \
                mock.patch.object(mr, '_verify_all', return_value=None), \
                mock.patch.object(mr, '_read_secret', return_value='pw'), \
                mock.patch.object(mr, '_role_models', return_value=rows), \
                mock.patch.object(mr.subprocess, 'Popen') as popen:
            with self.assertRaisesRegex(mr.ManagedRuntimeError, 'operator settings refused'):
                mr.serve(self.root)
        popen.assert_not_called()

    def test_serve_reads_the_role_rows_once_and_hands_those_rows_to_the_env(self):
        # NB7: serve reads the rows once and passes that same object to managed_env (the agents) and to the digest.
        # Everything before the read and everything after managed_env is stubbed; nothing starts a process.
        from unittest import mock
        rows = {'oracle': {'model': 'openai/gpt-5', 'variant': 'high'}}
        reads = []
        seen = {}

        def read_once(base_env, root):
            reads.append(1)
            return rows

        def stop_after_env(base_env, root=None, **kw):
            seen['role_rows'] = kw.get('role_rows')
            raise OSError('stop before any process starts')

        with mock.patch.object(mr, 'load_lock', return_value={'components': {}}), \
                mock.patch.object(mr, '_verify_all', return_value=None), \
                mock.patch.object(mr, 'binary', return_value=self.root / 'opencode'), \
                mock.patch.object(mr, '_read_secret', return_value='pw'), \
                mock.patch.object(mr, '_role_models', side_effect=read_once), \
                mock.patch.object(mr, 'managed_env', side_effect=stop_after_env):
            with self.assertRaises(OSError):
                mr.serve(self.root)
        self.assertEqual(len(reads), 1, 'the role rows are read exactly once')
        self.assertIs(seen.get('role_rows'), rows)
        self.assertEqual(mr.roles_digest(seen['role_rows']), mr.roles_digest(rows))

    def _stub_serve(self):
        """Stub everything serve touches except the launch. Returns the Popen mock; its fake raises OSError,
        so a launch that is reached stops there and nothing starts."""
        from unittest import mock

        def popen(argv, **kw):
            raise OSError('stop before any process starts')

        popen_stub = mock.Mock(side_effect=popen)
        patches = [mock.patch.object(mr, 'load_lock', return_value={'components': {}}),
                   mock.patch.object(mr, '_verify_all', return_value=None),
                   mock.patch.object(mr, 'binary', return_value=self.root / 'opencode'),
                   mock.patch.object(mr, '_read_secret', return_value='managed-secret-323'),
                   mock.patch.object(mr, '_role_models', return_value={}),
                   mock.patch.object(mr, 'managed_env', return_value={}),
                   mock.patch.object(mr.subprocess, 'Popen', popen_stub)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        return popen_stub

    def test_serve_starts_service_mode_with_the_managed_secret_as_its_password(self):
        # Issue #323: restart continuity exists only in service mode, and that mode reads its password from the service
        # config, not from the environment. The managed secret is pre-seeded there, private, so clients keep one value.
        popen = self._stub_serve()
        with self.assertRaises(OSError):  # the stub Popen stops the launch here, and only here
            mr.serve(self.root)
        argv = popen.call_args.args[0]
        self.assertEqual(argv[1:], ['serve', '--service', '--hostname', '127.0.0.1', '--port', '0'])
        config = self.state / 'config' / 'service.json'
        self.assertEqual(json.loads(config.read_text(encoding='utf-8')), {'password': 'managed-secret-323'})
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)

    def test_serve_refuses_to_start_beside_a_live_managed_server(self):
        # With --port 0, `serve --service` cannot see an incumbent and would run a second server on the same database.
        popen = self._stub_serve()
        mr.state_dir(self.root)
        (self.state / 'server.json').write_text(json.dumps({
            'url': 'http://127.0.0.1:41234', 'pid': os.getpid(), 'started': mr._start_ticks(os.getpid())}),
            encoding='utf-8')
        with self.assertRaisesRegex(mr.ManagedRuntimeError, 'a managed server from an earlier start is still running'):
            mr.serve(self.root)
        popen.assert_not_called()

    def test_database_path_must_be_absolute_and_is_never_created(self):
        with self.assertRaises(mr.ManagedRuntimeError):
            mr.managed_env({'AUTOCONTROLLER_DB': 'relative/controller.db'}, self.root)
        missing = self.base / 'missing' / 'controller.db'
        mr.managed_env({'AUTOCONTROLLER_DB': str(missing)}, self.root)
        self.assertFalse(missing.exists())
        # Every role carries the controller's permission map; a role without a row has no model key.
        self.assertNotIn('model', generated_omo(self.state).get('agents', {}).get('fixer', {}))

    def test_refuses_operator_agent_overrides_for_native_role_ids(self):
        config = self.state / 'config'
        config.mkdir(parents=True, mode=0o700)
        for body in ('{"agent": {"oracle": {"model": "x/y"}}}', '{"agents": {"fixer": {}}}',
                     '{"agent": {"custom": {}}, "agents": {"explorer": {}}}'):
            with self.subTest(body=body):
                (config / 'opencode.json').write_text(body, encoding='utf-8')
                with self.assertRaisesRegex(mr.ManagedRuntimeError, 'agent roles'):
                    mr.managed_env({}, self.root)
        (config / 'opencode.json').write_text('{"agent": {"custom": {}}}', encoding='utf-8')
        mr.managed_env({}, self.root)
        for name in ('task', 'ast_grep'):
            for body in (f'{{"mcp": {{"{name}": {{"type": "local", "command": ["x"]}}}}}}',
                         f'{{"mcp": {{"servers": {{"{name}": {{"type": "local", "command": ["x"]}}}}}}}}'):
                with self.subTest(body=body):
                    (config / 'opencode.json').write_text(body, encoding='utf-8')
                    with self.assertRaisesRegex(mr.ManagedRuntimeError, f'mcp entries {name} in'):
                        mr.managed_env({}, self.root)

    def test_creates_default_config_and_private_secret(self):
        mr.managed_env({}, self.root)
        config = self.state / 'config' / 'opencode.json'
        self.assertEqual(json.loads(config.read_text(encoding='utf-8')), {
            '$schema': 'https://opencode.ai/config.json',
            'mcp': {'servers': {'exa': {'type': 'remote', 'url': 'https://mcp.exa.ai/mcp'},
                                'context7': {'type': 'remote', 'url': 'https://mcp.context7.com/mcp'},
                                'gh_grep': {'type': 'remote', 'url': 'https://mcp.grep.app'}}}})

    def test_providers_digest_ignores_mcp_edits_but_not_provider_edits(self):
        mr.managed_env({}, self.root)
        config = self.state / 'config' / 'opencode.json'
        before = mr.providers_digest(self.root)
        self.assertIsNotNone(before)
        doc = json.loads(config.read_text(encoding='utf-8'))
        doc['mcp']['servers']['local-tool'] = {'type': 'local', 'command': ['echo', 'x']}
        del doc['mcp']['servers']['exa']
        config.write_text(json.dumps(doc), encoding='utf-8')
        self.assertEqual(mr.providers_digest(self.root), before, 'an MCP-only edit must not change the digest')
        doc['providers'] = {'groq': {'settings': {'baseURL': 'http://127.0.0.1:1/v1'}}}
        config.write_text(json.dumps(doc), encoding='utf-8')
        self.assertNotEqual(mr.providers_digest(self.root), before)
        config.write_text('{not json', encoding='utf-8')
        self.assertIsNone(mr.providers_digest(self.root))
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        secret = self.state / 'secret'
        self.assertEqual(secret.stat().st_mode & 0o777, 0o600)
        self.assertGreaterEqual(len(secret.read_text(encoding='utf-8').strip()), 32)

    def test_refuses_plugins_and_non_disabled_update_in_managed_config(self):
        config = self.state / 'config'
        config.mkdir(parents=True, mode=0o700)
        # Issue #346: a managed default that is not `provider/model[#variant]` is refused here, not at launch.
        for body in ('{"plugins": ["left-pad"]}', '{"plugin": ["x"]}', '{"update": "auto"}',
                     '// note\n{"plugin": ["x"]}', '{"update": "disable", "plugins": ["x"]}',
                     '{"model": "no-slash"}', '{"model": "example-provider/default#"}', '{"model": "a/b#high bad"}'):
            with self.subTest(body=body):
                (config / 'opencode.json').write_text(body, encoding='utf-8')
                with self.assertRaises(mr.ManagedRuntimeError):
                    mr.managed_env({}, self.root)

    def test_a_symlinked_home_config_is_refused_at_start_and_the_outside_override_survives(self):
        # The isolated HOME's .config dir is a symlink to a directory outside the runtime state. The start
        # must refuse with a mapped reason, and the OMO override outside must not be deleted.
        outside = self.base / 'outside-config' / 'opencode'
        outside.mkdir(parents=True)
        (outside / 'oh-my-opencode-slim.jsonc').write_text('{"keep": 1}', encoding='utf-8')
        home = mr.state_dir(self.root) / 'home'
        (home / '.config').symlink_to(self.base / 'outside-config')
        with self.assertRaisesRegex(mr.ManagedRuntimeError, 'managed OMO config directory refused'):
            mr.managed_env({}, self.root)
        self.assertEqual((outside / 'oh-my-opencode-slim.jsonc').read_text(encoding='utf-8'), '{"keep": 1}')

    def test_a_symlinked_config_dir_is_refused_before_any_chmod_or_write(self):
        # `state/.../config` is a symlink outside the runtime. Nothing under it may be chmodded or
        # written, so the outside directory keeps its mode and its files.
        outside = self.base / 'outside-config'
        outside.mkdir()
        os.chmod(outside, 0o755)
        (outside / 'opencode.json').write_text('{"keep": 1}', encoding='utf-8')
        (outside / 'oh-my-opencode-slim.jsonc').write_text('{"keep": 2}', encoding='utf-8')
        self.state.mkdir(parents=True, mode=0o700)
        (self.state / 'config').symlink_to(outside)
        with self.assertRaisesRegex(mr.ManagedRuntimeError, 'managed runtime directory refused'):
            mr.managed_env({}, self.root)
        self.assertEqual(outside.stat().st_mode & 0o777, 0o755)
        self.assertEqual(sorted(p.name for p in outside.iterdir()), ['oh-my-opencode-slim.jsonc', 'opencode.json'])
        self.assertEqual((outside / 'opencode.json').read_text(encoding='utf-8'), '{"keep": 1}')
        self.assertEqual((outside / 'oh-my-opencode-slim.jsonc').read_text(encoding='utf-8'), '{"keep": 2}')

    def test_a_symlinked_data_dir_is_still_accepted_because_the_controller_never_writes_config_there(self):
        # The operator may symlink data/cache to another disk. Only config and home are contained.
        other_disk = self.base / 'other-disk'
        other_disk.mkdir(mode=0o755)
        self.state.mkdir(parents=True, mode=0o700)
        (self.state / 'data').symlink_to(other_disk)
        mr.managed_env({}, self.root)
        self.assertTrue((self.state / 'config' / 'opencode.json').is_file())

    def test_a_blank_or_padded_managed_default_is_judged_as_the_runtime_reads_it(self):
        # Upgrade regression: v2.0.1 never checked the managed default, and its `_managed_default_model` reads it
        # stripped, with blank as no default. A blank or padded default that works must not stop the runtime.
        config = self.state / 'config'
        config.mkdir(parents=True, mode=0o700)
        for model in ('', '   ', ' example-provider/default ', 'example-provider/default#high '):
            with self.subTest(model=model):
                (config / 'opencode.json').write_text(json.dumps({'model': model}), encoding='utf-8')
                mr.managed_env({}, self.root)  # does not raise
                self.assertEqual(mr._managed_default_model(self.root), model.strip() or None)

    def test_a_present_non_string_managed_default_is_refused_with_the_invalid_default_reason(self):
        # A present, non-null `model` that is not a string stays refused.
        # A missing or null model, and a blank or padded string, stay accepted (covered by the tests around this one).
        for model in (3, [], {}, True):
            with self.subTest(model=model):
                with self.assertRaisesRegex(mr.ManagedRuntimeError,
                                            'refuses a default model that is not provider/model'):
                    mr.check_config_doc({'model': model}, 'opencode.json')
        mr.check_config_doc({}, 'opencode.json')
        mr.check_config_doc({'model': None}, 'opencode.json')

    def test_a_default_v2_0_1_passed_to_opencode_is_accepted_and_split_consistently(self):
        # Upgrade regression: v2.0.1 never checked the managed default, so every value below ran there. The
        # split, the verifier's expectation, the generated config and the view must all accept it, with no ValueError.
        config = self.state / 'config'
        config.mkdir(parents=True, mode=0o700)
        cases = {
            'provider/@cf/meta/llama': ('provider/@cf/meta/llama', None),
            'provider/@cf/meta/llama#high': ('provider/@cf/meta/llama', 'high'),
            'example-provider/default#high': ('example-provider/default', 'high'),
        }
        for model, (want_model, want_variant) in cases.items():
            with self.subTest(model=model):
                (config / 'opencode.json').write_text(json.dumps({'model': model}), encoding='utf-8')
                mr.managed_env({}, self.root)  # the runtime starts
                self.assertEqual(mr._managed_default_model(self.root), model)
                self.assertEqual(agent_roles.split_default_model(model), (want_model, want_variant))
                want = agent_roles.expected_roles({}, model)['fixer']
                self.assertEqual((want['model'], want['variant']), (want_model, want_variant))
                doc = oc.generated_doc({}, {}, model)
                self.assertEqual(doc['agents']['fixer'].get('model'), want_model)
                self.assertEqual(doc['agents']['fixer'].get('variant'), want_variant)

    def test_a_managed_default_the_controller_cannot_split_or_write_is_refused_with_a_mapped_reason(self):
        # Only a value that cannot be split or written is refused: no `/`, whitespace, an empty model or variant, or a
        # second `#`. The refusal is at startup with a fixed reason, so no traceback reaches an operator.
        config = self.state / 'config'
        config.mkdir(parents=True, mode=0o700)
        for model in ('no-slash', 'provider/model #high', 'provider/model#', 'provider/#high', 'provider/model#a#b'):
            with self.subTest(model=model):
                (config / 'opencode.json').write_text(json.dumps({'model': model}), encoding='utf-8')
                with self.assertRaisesRegex(mr.ManagedRuntimeError, 'not provider/model'):
                    mr.managed_env({}, self.root)

    def test_accepts_jsonc_comments_and_plugin_word_in_strings(self):
        config = self.state / 'config'
        config.mkdir(parents=True, mode=0o700)
        (config / 'opencode.json').write_text(
            '{\n  // operator note\n  "update": "disable", /* ok */\n  "instructions": ["plugin: not a key"]\n}\n',
            encoding='utf-8')
        mr.managed_env({}, self.root)

    def test_secret_survives_repeated_state_setup(self):
        first = mr.state_dir(self.root) / 'secret'
        value = first.read_text(encoding='utf-8')
        mr.state_dir(self.root)
        self.assertEqual(first.read_text(encoding='utf-8'), value)

    def test_state_dirs_are_private(self):
        base = mr.state_dir(self.root)
        for sub in ('home', 'config', 'data', 'state', 'cache'):
            self.assertEqual((base / sub).stat().st_mode & 0o777, 0o700)


class ClientInjectionTests(unittest.TestCase):
    URL = 'http://127.0.0.1:41234'

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root, self.archives = make_root(self.base)
        mr.install(self.root, self.archives, download=_no_download)
        self.state = self.base / 'state'
        patcher = mock.patch.dict(os.environ, {mr.ENV_STATE: str(self.state)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.opencode = str(mr.binary('opencode', self.root))
        mr.state_dir(self.root)

    def _server(self, pid=None, started=None, omit_started=False):
        pid = os.getpid() if pid is None else pid
        doc = {'url': self.URL, 'pid': pid, 'version': '2.5.1',
               'binary_sha256': _lock(self.root)['components']['opencode']['binary_sha256']}
        if not omit_started:
            doc['started'] = mr._start_ticks(pid) if started is None else started
        (self.state / 'server.json').write_text(json.dumps(doc), encoding='utf-8')

    def _run(self, argv):
        """Run main with execve mocked: (exit code, execve call) where a successful exec gives (None, call)."""
        with mock.patch.object(mr.os, 'execve', side_effect=_Exec) as execve:
            try:
                return mr.main(argv, root=self.root), None
            except _Exec:
                return None, execve.call_args

    def test_api_gets_explicit_server_url_and_password_never_spawns(self):
        self._server()
        code, call = self._run(['api', 'GET', '/api/info'])
        self.assertIsNone(code)
        argv, env = call.args[1], call.args[2]
        self.assertEqual(argv, [self.opencode, '--server', self.URL, 'api', 'GET', '/api/info'])
        self.assertEqual(env['OPENCODE_PASSWORD'], (self.state / 'secret').read_text(encoding='utf-8').strip())
        self.assertNotIn('OPENCODE_SERVER_PASSWORD', env)
        self.assertEqual(env['OPENCODE_CONFIG_DIR'], str(self.state / 'config'))

    def test_run_uses_the_run_subcommand_with_server_after_it(self):
        self._server()
        _, call = self._run(['run', '--format', 'json', '--title', 'T', 'prompt'])
        self.assertEqual(call.args[1], [self.opencode, 'run', '--server', self.URL,
                                        '--format', 'json', '--title', 'T', 'prompt'])

    def test_missing_server_record_exits_69_without_exec(self):
        code, call = self._run(['api', 'GET', '/api/info'])
        self.assertEqual(code, mr.EXIT_UNAVAILABLE)
        self.assertIsNone(call)

    def test_stale_server_record_exits_69_without_exec(self):
        self._server(pid=2 ** 22 + 12345, started=1)
        code, call = self._run(['run', 'prompt'])
        self.assertEqual(code, mr.EXIT_UNAVAILABLE)
        self.assertIsNone(call)

    def test_reused_pid_with_another_start_time_exits_69_without_exec(self):
        self._server(started=mr._start_ticks(os.getpid()) + 1)
        code, call = self._run(['run', 'prompt'])
        self.assertEqual(code, mr.EXIT_UNAVAILABLE)
        self.assertIsNone(call)

    def test_server_record_without_start_time_exits_69_without_exec(self):
        self._server(omit_started=True)
        code, call = self._run(['run', 'prompt'])
        self.assertEqual(code, mr.EXIT_UNAVAILABLE)
        self.assertIsNone(call)

    def test_refuses_operator_supplied_server_flag(self):
        self._server()
        with mock.patch.object(mr.os, 'execve') as execve:
            code = mr.main(['api', '--server', 'http://127.0.0.1:1', 'GET', '/x'], root=self.root)
        self.assertEqual(code, 1)
        execve.assert_not_called()

    def test_client_passthroughs_leave_tool_env_byte_identical(self):
        self._server()
        serve_env = mr.managed_env({'PATH': '/usr/bin', 'SSH_AUTH_SOCK': '/run/serve.sock'}, self.root,
                                   write_tool_env=True)
        before = (self.state / 'tool-env').read_bytes()
        with mock.patch.dict(os.environ, {'SSH_AUTH_SOCK': '/run/client.sock', 'EDITOR': 'nano'}):
            self._run(['api', 'GET', '/api/info'])
            self._run(['run', 'prompt'])
        self.assertEqual((self.state / 'tool-env').read_bytes(), before)
        self.assertIn("AUTOCONTROLLER_TOOL_ORIG_SSH_AUTH_SOCK='/run/serve.sock'", before.decode('utf-8'))
        self.assertIsNotNone(serve_env)

    def test_standalone_run_needs_no_server_and_gets_no_server_flag(self):
        code, call = self._run(['run', '--standalone', 'prompt'])
        argv, env = call.args[1], call.args[2]
        self.assertEqual(argv, [self.opencode, 'run', '--standalone', 'prompt'])
        self.assertNotIn('OPENCODE_PASSWORD', env)
        self.assertIsNone(code)

    def test_standalone_run_sets_an_empty_state_var_so_tool_env_is_not_sourced(self):
        _, call = self._run(['run', '--standalone', 'prompt'])
        self.assertEqual(call.args[2]['AUTOCONTROLLER_RUNTIME_STATE'], '')
        self.assertEqual(call.args[2]['HOME'], str(self.state / 'home'))

    def test_client_run_keeps_the_resolved_state_var(self):
        self._server()
        _, call = self._run(['run', 'prompt'])
        self.assertEqual(call.args[2]['AUTOCONTROLLER_RUNTIME_STATE'], str(self.state))

    def test_other_commands_exec_with_managed_env_only(self):
        _, call = self._run(['debug', 'paths'])
        self.assertEqual(call.args[1], [self.opencode, 'debug', 'paths'])
        self.assertEqual(call.args[2]['OPENCODE_DISABLE_AUTOUPDATE'], '1')

    def _project(self, files):
        """A git-like project in a temp dir with the given relative files; returns its path."""
        project = self.base / 'project'
        (project / '.git').mkdir(parents=True, exist_ok=True)
        for rel, text in files.items():
            path = project / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding='utf-8')
        return project

    def _run_in(self, cwd, argv):
        """Run main with the process cwd set to cwd; the caller's cwd is restored even if cwd is later removed."""
        previous = str(ROOT)
        os.chdir(cwd)
        try:
            return self._run(argv)
        finally:
            os.chdir(previous)

    def test_run_refuses_project_plugins_before_exec_for_each_shape(self):
        self._server()
        shapes = {
            'opencode.json plugin': {'opencode.json': '{"plugin": ["poison-npm@1.0.0"]}'},
            'opencode.jsonc plugins': {'opencode.jsonc': '// x\n{"plugins": ["p"]}'},
            '.opencode/opencode.json plugin': {'.opencode/opencode.json': '{"plugin": ["p"]}'},
            '.opencode/plugin file': {'.opencode/plugin/x.js': 'export default {}'},
            '.opencode/plugins file': {'.opencode/plugins/y.js': 'export default {}'},
        }
        for label, files in shapes.items():
            with self.subTest(shape=label):
                project = self._project(files)
                code, call = self._run_in(project, ['run', '--format', 'json', 'prompt'])
                self.assertEqual(code, 1)
                self.assertIsNone(call, 'no exec when project plugins would load')
                shutil.rmtree(project)

    def test_run_refuses_standalone_too(self):
        project = self._project({'.opencode/plugin/x.js': 'export default {}'})
        code, call = self._run_in(project, ['run', '--standalone', 'prompt'])
        self.assertEqual(code, 1)
        self.assertIsNone(call)

    def test_run_refusal_checks_the_git_root_when_started_from_a_subdirectory(self):
        self._server()
        project = self._project({'.opencode/plugin/x.js': 'export default {}'})
        sub = project / 'src'
        sub.mkdir()
        code, call = self._run_in(sub, ['run', 'prompt'])
        self.assertEqual(code, 1)
        self.assertIsNone(call)

    def test_run_refuses_a_plugin_in_an_intermediate_directory_above_cwd(self):
        self._server()
        project = self._project({})
        (project / '.opencode' / 'plugin').mkdir(parents=True)
        (project / '.opencode' / 'plugin' / 'x.js').write_text('export default {}', encoding='utf-8')
        sub = project / 'packages' / 'app'
        sub.mkdir(parents=True)
        code, call = self._run_in(sub, ['run', 'prompt'])
        self.assertEqual(code, 1)
        self.assertIsNone(call)

    def test_run_refuses_an_outer_root_plugin_when_cwd_is_in_a_nested_repository(self):
        self._server()
        outer = self._project({'.opencode/plugin/x.js': 'export default {}'})
        nested = outer / 'vendor' / 'inner'
        (nested / '.git').mkdir(parents=True)
        code, call = self._run_in(nested, ['run', 'prompt'])
        self.assertEqual(code, 1)
        self.assertIsNone(call)

    def test_run_refuses_a_plugin_at_an_hg_root(self):
        self._server()
        project = self.base / 'hg-project'
        (project / '.hg').mkdir(parents=True)
        (project / '.opencode' / 'plugin').mkdir(parents=True)
        (project / '.opencode' / 'plugin' / 'x.js').write_text('export default {}', encoding='utf-8')
        code, call = self._run_in(project, ['run', 'prompt'])
        self.assertEqual(code, 1)
        self.assertIsNone(call)

    def test_run_allows_projects_without_plugin_declarations(self):
        self._server()
        project = self._project({'AGENTS.md': 'rules\n', 'opencode.json': '{"instructions": ["AGENTS.md"]}'})
        code, call = self._run_in(project, ['run', 'prompt'])
        self.assertIsNone(code)
        self.assertIsNotNone(call)

    def test_refused_passthrough_commands_exit_2_without_exec(self):
        self._server()
        for head in ('serve', 'web', 'service', 'upgrade', 'uninstall'):
            with self.subTest(command=head):
                code, call = self._run([head])
                self.assertEqual(code, 2)
                self.assertIsNone(call)

    def _pending_transition(self):
        """A pending transition in this root, as an interrupted update leaves it: rollback/incoming exists."""
        (self.root / 'rollback' / 'incoming').mkdir(parents=True, exist_ok=True)

    def test_credential_and_config_writes_are_refused_while_a_transition_is_pending(self):
        # #127 R4 (G4): each write below changes the runtime's credential store or config (both in the state copy).
        # Refused before the exec, with the recover command in the message.
        self._server()
        self._pending_transition()
        writes = (['auth', 'login'], ['auth', 'logout', 'cred'], ['auth', 'import'], ['auth', 'switch'],
                  ['mcp', 'add', 'name', '--', 'cmd'], ['mcp', 'auth', 'name'], ['mcp', 'logout', 'name'],
                  ['plugin', 'add', 'pkg'], ['plugin', 'remove', 'pkg'], ['plugin', 'update'])
        for argv in writes:
            with self.subTest(argv=' '.join(argv)):
                stderr = io.StringIO()
                with mock.patch.object(mr.os, 'execve') as execve, contextlib.redirect_stderr(stderr):
                    code = mr.main(argv, root=self.root)  # main prints a ManagedRuntimeError and returns 1
                execve.assert_not_called()
                self.assertEqual(code, 1)
                self.assertIn('rollback/incoming exists', stderr.getvalue())
                self.assertIn('--recover', stderr.getvalue())

    def test_a_global_flag_before_a_gated_write_is_refused_while_a_transition_is_pending(self):
        # #127 H: a global flag in front of the head, or a flag between the head and its subcommand, does not hide the
        # write. The refusal names the matched head and subcommand.
        self._server()
        self._pending_transition()
        for argv, named in ((['--print-logs', 'auth', 'login'], 'auth login'),
                            (['--log-level', 'DEBUG', 'auth', 'login'], 'auth login'),
                            (['auth', '--print-logs', 'login'], 'auth login')):
            with self.subTest(argv=' '.join(argv)):
                stderr = io.StringIO()
                with mock.patch.object(mr.os, 'execve') as execve, contextlib.redirect_stderr(stderr):
                    code = mr.main(argv, root=self.root)
                execve.assert_not_called()
                self.assertEqual(code, 1)
                self.assertIn(named, stderr.getvalue())
                self.assertIn('rollback/incoming exists', stderr.getvalue())

    def test_reads_and_other_passthroughs_still_exec_while_a_transition_is_pending(self):
        # The gate is narrow: a read (auth list, auth export) and `run` are not credential or config writes.
        self._server()
        self._pending_transition()
        for argv in (['auth', 'list'], ['auth', 'export'], ['run', 'prompt'], ['session', 'list'],
                     ['run', 'auth', 'login'], ['--print-logs', 'auth', 'list'], ['--print-logs', 'session', 'list']):
            with self.subTest(argv=' '.join(argv)):
                code, call = self._run(argv)
                self.assertIsNone(code)
                self.assertIsNotNone(call, 'a read or another passthrough must still exec')

    def test_credential_writes_exec_when_no_transition_is_pending(self):
        # The refusal is the pending state only: with no transition, the same write execs as before.
        self._server()
        code, call = self._run(['auth', 'logout', 'cred'])
        self.assertIsNone(code)
        self.assertIsNotNone(call)


class ManagedShellTests(unittest.TestCase):
    def test_restores_user_home_and_xdg_and_drops_managed_markers_and_passwords(self):
        state = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, state, True)
        (state / 'tool-env').write_text(
            "AUTOCONTROLLER_TOOL_ORIG_HOME='/home/example'\n"
            "AUTOCONTROLLER_TOOL_ORIG_XDG_DATA_HOME='/home/example/.local/share'\n"
            "AUTOCONTROLLER_TOOL_UNSET_XDG_CONFIG_HOME=1\n", encoding='utf-8')
        env = {
            'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
            'AUTOCONTROLLER_RUNTIME_STATE': str(state),
            'HOME': '/tmp/state/rt-home',
            'XDG_CONFIG_HOME': '/tmp/state/rt-home/.config',
            'XDG_DATA_HOME': '/tmp/state/data',
            'OPENCODE_CONFIG_DIR': '/tmp/state/config',
            'OPENCODE_CONFIG_CONTENT': '{}',
            'OPENCODE_SERVER_PASSWORD': 'server-secret',
            'OPENCODE_PASSWORD': 'client-secret',
        }
        result = subprocess.run([str(SHELL), '-c', 'env'], env=env, capture_output=True, text=True,
                                timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
        self.assertEqual(seen['HOME'], '/home/example')
        self.assertEqual(seen['XDG_DATA_HOME'], '/home/example/.local/share')
        self.assertNotIn('XDG_CONFIG_HOME', seen)
        for name in ('OPENCODE_SERVER_PASSWORD', 'OPENCODE_PASSWORD', 'OPENCODE_CONFIG_DIR', 'OPENCODE_CONFIG_CONTENT'):
            self.assertNotIn(name, seen)
        self.assertFalse([k for k in seen if k.startswith('AUTOCONTROLLER_ORIG_') or
                          k.startswith('AUTOCONTROLLER_UNSET_')])
        self.assertNotIn('server-secret', result.stdout)
        self.assertNotIn('client-secret', result.stdout)


class ShellGuardTests(unittest.TestCase):
    """managed-runtime-shell: restore rules and fail-closed guards, run as `bash managed-runtime-shell -c env`."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.state = self.base / 'state'
        self.state.mkdir(mode=0o700)

    def _tool_env(self, text):
        path = self.state / 'tool-env'
        path.write_text(text, encoding='utf-8')
        path.chmod(0o600)
        return path

    def _shell(self, state=None, extra=None):
        env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': '/tmp/state/rt-home',
               'XDG_CONFIG_HOME': '/tmp/state/rt-home/.config', 'XDG_DATA_HOME': '/tmp/state/data',
               'OPENCODE_SERVER_PASSWORD': 'server-secret', 'OPENCODE_PASSWORD': 'client-secret'}
        if state is not None:
            env['AUTOCONTROLLER_RUNTIME_STATE'] = str(state)
        env.update(extra or {})
        return subprocess.run([str(SHELL), '-c', 'env'], env=env, capture_output=True, text=True,
                              timeout=30, check=False)

    @staticmethod
    def _seen(result):
        return dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)

    def test_restores_a_non_credential_variable_and_home_and_xdg_from_tool_env(self):
        self._tool_env("AUTOCONTROLLER_TOOL_ORIG_HOME='/home/example'\n"
                       "AUTOCONTROLLER_TOOL_ORIG_XDG_DATA_HOME='/home/example/.local/share'\n"
                       "AUTOCONTROLLER_TOOL_ORIG_SSH_AUTH_SOCK='/run/user/1000/ssh.sock'\n"
                       "AUTOCONTROLLER_TOOL_UNSET_XDG_CONFIG_HOME=1\n")
        result = self._shell(self.state)
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = self._seen(result)
        self.assertEqual(seen['HOME'], '/home/example')
        self.assertEqual(seen['XDG_DATA_HOME'], '/home/example/.local/share')
        self.assertEqual(seen['SSH_AUTH_SOCK'], '/run/user/1000/ssh.sock')
        self.assertNotIn('XDG_CONFIG_HOME', seen)

    def test_a_credential_name_in_tool_env_is_not_exported(self):
        self._tool_env("AUTOCONTROLLER_TOOL_ORIG_OPENAI_API_KEY='sk-must-not-restore'\n"
                       "AUTOCONTROLLER_TOOL_ORIG_GH_TOKEN='gh-must-not-restore'\n"
                       "AUTOCONTROLLER_TOOL_ORIG_SSH_AUTH_SOCK='/run/ssh.sock'\n")
        result = self._shell(self.state)
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = self._seen(result)
        self.assertNotIn('OPENAI_API_KEY', seen)
        self.assertNotIn('GH_TOKEN', seen)
        self.assertNotIn('sk-must-not-restore', result.stdout)
        self.assertNotIn('gh-must-not-restore', result.stdout)
        self.assertEqual(seen['SSH_AUTH_SOCK'], '/run/ssh.sock')

    def test_a_symlinked_tool_env_exits_70_and_runs_no_command(self):
        target = self.base / 'elsewhere'
        target.write_text("AUTOCONTROLLER_TOOL_ORIG_HOME='/home/example'\n", encoding='utf-8')
        os.symlink(target, self.state / 'tool-env')
        result = self._shell(self.state)
        self.assertEqual(result.returncode, 70, result.stdout)
        self.assertIn('not a regular file', result.stderr)
        self.assertNotIn('HOME=/home/example', result.stdout)

    def test_a_dangling_symlinked_tool_env_also_exits_70(self):
        os.symlink(self.base / 'missing', self.state / 'tool-env')
        result = self._shell(self.state)
        self.assertEqual(result.returncode, 70, result.stdout)

    def test_a_symlinked_state_dir_resolving_to_a_real_state_dir_is_accepted(self):
        real = self.base / 'real-state'
        real.mkdir(mode=0o700)
        (real / 'tool-env').write_text("AUTOCONTROLLER_TOOL_ORIG_HOME='/home/example'\n", encoding='utf-8')
        link = self.base / 'linked-state'
        os.symlink(real, link)
        result = self._shell(link)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._seen(result)['HOME'], '/home/example')

    def test_a_relative_state_path_exits_70(self):
        result = self._shell('relative/state')
        self.assertEqual(result.returncode, 70, result.stdout)
        self.assertIn('must be absolute', result.stderr)

    def test_xdg_runtime_dir_is_restored_while_only_the_five_managed_xdg_names_are_excluded(self):
        self._tool_env("AUTOCONTROLLER_TOOL_ORIG_XDG_RUNTIME_DIR='/run/user/1000'\n"
                       "AUTOCONTROLLER_TOOL_ORIG_XDG_DATA_HOME='/home/example/.local/share'\n")
        result = self._shell(self.state)
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = self._seen(result)
        self.assertEqual(seen['XDG_RUNTIME_DIR'], '/run/user/1000')
        self.assertEqual(seen['XDG_DATA_HOME'], '/home/example/.local/share')

    def test_an_empty_state_var_skips_tool_env_entirely(self):
        self._tool_env("AUTOCONTROLLER_TOOL_ORIG_SSH_AUTH_SOCK='/run/ssh.sock'\n")
        result = self._shell('')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('SSH_AUTH_SOCK', self._seen(result))
        self.assertEqual(self._seen(result)['HOME'], '/tmp/state/rt-home')

    def test_no_state_path_runs_without_tool_env_and_keeps_the_real_home(self):
        result = self._shell(None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._seen(result)['HOME'], '/tmp/state/rt-home')

    def test_the_runtime_state_override_is_not_passed_to_tool_commands(self):
        # The override selects the state dir for the shell's own tool-env load only; a tool command that inherits it
        # would resolve runtime_base() to the live installation (issue #303).
        self._tool_env("AUTOCONTROLLER_TOOL_ORIG_SSH_AUTH_SOCK='/run/ssh.sock'\n"
                       "AUTOCONTROLLER_TOOL_ORIG_AUTOCONTROLLER_RUNTIME_STATE='/live/state/runtime'\n")
        result = self._shell(self.state)
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = self._seen(result)
        self.assertNotIn('AUTOCONTROLLER_RUNTIME_STATE', seen)
        self.assertNotIn('AUTOCONTROLLER_TOOL_ORIG_AUTOCONTROLLER_RUNTIME_STATE', seen)
        self.assertEqual(seen['SSH_AUTH_SOCK'], '/run/ssh.sock')

    def test_operator_passwords_are_absent_from_the_tool_command(self):
        self._tool_env("AUTOCONTROLLER_TOOL_ORIG_SSH_AUTH_SOCK='/run/ssh.sock'\n")
        result = self._shell(self.state)
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = self._seen(result)
        self.assertNotIn('OPENCODE_SERVER_PASSWORD', seen)
        self.assertNotIn('OPENCODE_PASSWORD', seen)
        self.assertNotIn('server-secret', result.stdout)
        self.assertNotIn('client-secret', result.stdout)


class CommandScopeTests(unittest.TestCase):
    """Issue #362: with an owner, the command is handed to systemd-run as a scope bound to the owner. The fake systemd-run
    records its argv and the owner variable. Most tests stop there and do not run the command. The supervisor tests
    (`_supervised`) let the fake exec the supervisor, which reads memory accounting from a temp dir, so the exit status,
    OOM classification, group signal and INVOCATION_ID restore run offline. Cgroup membership and real kernel OOM are
    checked only in the VM step (docs/VM_TESTING.md)."""

    OWNER = 'autocontroller-runtime.service'

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.log = self.base / 'argv.log'
        self.cg = self.base / 'cg'
        self.cg.mkdir()
        shim = self.base / 'bin'
        shim.mkdir()
        fake = shim / 'systemd-run'
        fake.write_text(
            '#!/bin/bash\n'
            'if [[ "$1" == --version ]]; then echo "systemd ${FAKE_SYSTEMD_RUN_VERSION-257} (test)"; exit 0; fi\n'
            'if [[ -n "${FAKE_SYSTEMD_RUN_FAIL-}" ]]; then echo "Failed to connect to user bus" >&2; exit 1; fi\n'
            'printf "%s\\0" "$@" > "$FAKE_SYSTEMD_RUN_LOG"\n'
            'printf "owner=%s\\n" "${AUTOCONTROLLER_COMMAND_OWNER-unset}" >> "$FAKE_SYSTEMD_RUN_LOG.env"\n'
            '# Exec mode: run what follows the first `--` as systemd-run would, with INVOCATION_ID set for the scope.\n'
            'if [[ -n "${FAKE_SYSTEMD_RUN_EXEC-}" ]]; then\n'
            '  while [[ "$1" != -- ]]; do shift; done\n'
            '  shift\n'
            '  export INVOCATION_ID=scope-id\n'
            '  exec "$@"\n'
            'fi\n',
            encoding='utf-8')
        fake.chmod(0o755)
        # The supervisor reads its cgroup with `sed -n s/^0:://p /proc/self/cgroup`. This shim answers that one call with
        # a path that resolves to self.cg (`/sys/fs/cgroup/../../..` + the temp dir), and runs the real sed otherwise.
        sed = shim / 'sed'
        sed.write_text('#!/bin/bash\n'
                       'if [[ "$*" == "-n s/^0:://p /proc/self/cgroup" && -n "${FAKE_CGROUP_SUFFIX-}" ]]; then\n'
                       '  echo "$FAKE_CGROUP_SUFFIX"; exit 0\n'
                       'fi\n'
                       'exec /bin/sed "$@"\n', encoding='utf-8')
        sed.chmod(0o755)
        self.path = f'{shim}:{os.environ.get("PATH", "/usr/bin:/bin")}'

    def _env(self, owner=OWNER, extra=None):
        env = {'PATH': self.path, 'HOME': '/tmp/state/rt-home', 'FAKE_SYSTEMD_RUN_LOG': str(self.log)}
        if owner is not None:
            env['AUTOCONTROLLER_COMMAND_OWNER'] = owner
        env.update(extra or {})
        return env

    def _run(self, command, owner=OWNER, extra=None):
        return subprocess.run([str(SHELL), '-c', command], env=self._env(owner, extra), capture_output=True, text=True,
                              timeout=30, check=False)

    def _write_accounting(self, events, local):
        """The memory accounting the supervisor reads from its scope. None leaves a file absent."""
        for name, text in (('memory.events', events), ('memory.events.local', local)):
            if text is not None:
                (self.cg / name).write_text(text, encoding='utf-8')

    def _supervised_env(self, events='oom 0\noom_kill 0\n', local='oom 0\noom_kill 0\n', extra=None):
        """Environment for a run where the fake systemd-run execs the supervisor, which reads self.cg as its scope."""
        self._write_accounting(events, local)
        return self._env(extra={'FAKE_SYSTEMD_RUN_EXEC': '1', 'FAKE_CGROUP_SUFFIX': '/../../..' + str(self.cg),
                                **(extra or {})})

    def _supervised(self, command, events='oom 0\noom_kill 0\n', local='oom 0\noom_kill 0\n', extra=None):
        return subprocess.run([str(SHELL), '-c', command], env=self._supervised_env(events, local, extra),
                              capture_output=True, text=True, timeout=30, check=False)

    def _argv(self):
        return self.log.read_bytes().decode().split('\0')[:-1]

    def test_without_an_owner_systemd_run_is_not_called(self):
        result = self._run('echo plain', owner=None)
        self.assertEqual((result.returncode, result.stdout), (0, 'plain\n'), result.stderr)
        self.assertFalse(self.log.exists())

    def test_with_an_owner_the_command_is_a_scope_bound_to_the_owner_in_the_commands_slice(self):
        result = self._run('echo ran')
        self.assertEqual(result.returncode, 0, result.stderr)
        argv = self._argv()
        self.assertEqual(argv[:3], ['--user', '--scope', '--quiet'])
        self.assertIn('--collect', argv)
        self.assertIn('--slice=autocontroller-commands.slice', argv)
        self.assertIn('--description=AutoController managed command', argv)
        self.assertIn('BindsTo=' + self.OWNER, argv)
        self.assertIn('After=' + self.OWNER, argv)
        self.assertIn('TimeoutStopSec=10', argv)
        units = [a for a in argv if a.startswith('--unit=')]
        self.assertEqual(len(units), 1)
        self.assertRegex(units[0], r'^--unit=autocontroller-command-[0-9a-f-]+\.scope$')

    def test_systemd_255_gets_the_oom_policy_and_expansion_switch(self):
        self._run('echo ran', extra={'FAKE_SYSTEMD_RUN_VERSION': '255'})
        argv = self._argv()
        self.assertIn('OOMPolicy=continue', argv)
        self.assertIn('--expand-environment=no', argv)

    def test_systemd_253_gets_the_oom_policy_but_no_expansion_switch_it_does_not_know(self):
        self._run('echo ran', extra={'FAKE_SYSTEMD_RUN_VERSION': '253'})
        argv = self._argv()
        self.assertIn('OOMPolicy=continue', argv)
        self.assertNotIn('--expand-environment=no', argv)

    def test_systemd_252_runs_the_command_without_the_options_it_rejects_or_lacks(self):
        # Debian 12 ships 252: it rejects OOMPolicy= on scopes and has no --expand-environment. The command still runs,
        # in the same scope, with its argv unchanged (the systemd docs say scope argv is not expanded by default).
        marker = self.base / 'ran'
        result = self._run(f'touch {marker}', extra={'FAKE_SYSTEMD_RUN_VERSION': '252'})
        self.assertEqual(result.returncode, 0, result.stderr)
        argv = self._argv()
        self.assertNotIn('OOMPolicy=continue', argv)
        self.assertNotIn('--expand-environment=no', argv)
        self.assertIn('BindsTo=' + self.OWNER, argv)
        self.assertIn('--slice=autocontroller-commands.slice', argv)
        # 252 kills the whole scope on any cgroup OOM event when MemoryAccounting is on; the scope turns it off and
        # delegates the memory controller so memory.events stays readable.
        self.assertIn('MemoryAccounting=no', argv)
        self.assertIn('Delegate=memory', argv)

    def test_systemd_253_and_later_keep_memory_accounting_on_and_delegate_nothing_extra(self):
        for version in ('253', '257'):
            self._run('echo ran', extra={'FAKE_SYSTEMD_RUN_VERSION': version})
            argv = self._argv()
            self.assertNotIn('MemoryAccounting=no', argv, version)
            self.assertNotIn('Delegate=memory', argv, version)

    def test_the_command_sees_the_callers_invocation_id_exactly_or_none_not_the_scopes(self):
        # systemd-run sets INVOCATION_ID for the scope (the fake sets scope-id); the supervisor restores the caller's
        # value, including a value with spaces and a dollar sign, or removes it when the caller had none.
        probe = 'echo "[${INVOCATION_ID-absent}]"'
        kept = self._supervised(probe, extra={'INVOCATION_ID': 'a $HOME b'})
        self.assertEqual(kept.stdout, '[a $HOME b]\n', kept.stderr)
        absent = self._supervised(probe)
        self.assertEqual(absent.stdout, '[absent]\n', absent.stderr)

    def test_an_interactive_shell_in_the_scope_keeps_its_exit_status_and_invocation_id(self):
        # No -c: the PTY path. The missing supervisor is covered by the hangup test below.
        env = self._supervised_env()
        result = subprocess.run([str(SHELL)], input='echo "[${INVOCATION_ID-absent}]"\n', env=env,
                                capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('[absent]', result.stdout)

    def test_an_interactive_shell_without_memory_accounting_is_refused(self):
        marker = self.base / 'ran'
        result = subprocess.run([str(SHELL)], input=f'touch {marker}\n', capture_output=True, text=True,
                                env=self._env(extra={'FAKE_SYSTEMD_RUN_EXEC': '1',
                                                     'FAKE_CGROUP_SUFFIX': '/../../..' + str(self.cg)}),
                                timeout=30, check=False)
        self.assertEqual(result.returncode, 70, result.stderr)
        self.assertIn('no memory accounting', result.stderr)
        self.assertFalse(marker.exists())

    @staticmethod
    def _alive(pid):
        """A zombie is dead: an orphan stays one until an ancestor reaps it, which `tail` as PID 1 never does."""
        try:
            return Path(f'/proc/{pid}/stat').read_text(encoding='utf-8').rsplit(')', 1)[1].split()[0] != 'Z'
        except OSError:
            return False

    def _hangup_outcome(self, env, tag):
        """Start a login shell on a real pty, as the OpenCode PTY does (`-l`), with a foreground and a background job,
        close the terminal, and report what is left: the shell's status, whether the line after the foreground job ran,
        and which jobs are still alive."""
        bg_pid = self.base / f'{tag}-bg.pid'
        fg_pid = self.base / f'{tag}-fg.pid'
        after = self.base / f'{tag}-after'
        script = (f"sleep 300 & echo $! > {bg_pid}\n"
                  f"sh -c 'echo $$ > {fg_pid}; exec sleep 300'; echo ran > {after}\n")
        shell, master = pty.fork()
        if shell == 0:
            try:
                os.execve(str(SHELL), [str(SHELL), '-l'], env)
            finally:
                os._exit(127)
        status = None
        try:
            os.write(master, script.encode())
            deadline = time.monotonic() + 20
            while not all(p.exists() and p.read_text().strip() for p in (bg_pid, fg_pid)):
                self.assertLess(time.monotonic(), deadline, f'{tag}: the interactive shell did not start its jobs')
                if select.select([master], [], [], 0.05)[0]:
                    os.read(master, 4096)
            os.close(master)
            master = None
            while time.monotonic() < deadline:
                done, code = os.waitpid(shell, os.WNOHANG)
                if done:
                    status = os.waitstatus_to_exitcode(code)
                    break
                time.sleep(0.05)
            alive = []
            for name, path in (('background', bg_pid), ('foreground', fg_pid)):
                pid = int(path.read_text().strip())
                for _ in range(100):
                    if not self._alive(pid):
                        break
                    time.sleep(0.05)
                else:
                    alive.append(name)
            return status, after.exists(), alive
        finally:
            if master is not None:
                os.close(master)
            if status is None:
                os.kill(shell, signal.SIGKILL)
                os.waitpid(shell, 0)
            for path in (bg_pid, fg_pid):
                if path.exists():
                    try:
                        os.kill(int(path.read_text().strip()), signal.SIGKILL)
                    except (ProcessLookupError, ValueError):
                        pass

    def test_a_hangup_to_an_interactive_shell_ends_its_jobs_exactly_as_unscoped(self):
        # Closing the PTY must end the foreground and background jobs, with the same shell status and the same
        # survivors (none) as an unscoped shell. The scope has no supervisor in this path.
        scoped = self._hangup_outcome(self._supervised_env(), 'scoped')
        unscoped = self._hangup_outcome(self._env(owner=None), 'unscoped')
        self.assertEqual(scoped, unscoped)
        self.assertIsNotNone(scoped[0], 'the shell did not exit on hangup')
        self.assertEqual(scoped[1:], (False, []), 'the hangup left a job running or let the command line continue')

    def test_the_owner_variable_is_removed_before_systemd_run_so_the_command_cannot_inherit_it(self):
        self._run('echo ran')
        self.assertIn('owner=unset', Path(str(self.log) + '.env').read_text(encoding='utf-8'))

    def test_the_command_text_never_reaches_the_unit_name_or_description(self):
        self._run('echo SENTINEL-7f3a')
        self.assertFalse([a for a in self._argv() if a.startswith(('--unit=', '--description=')) and 'SENTINEL' in a])

    def test_an_owner_that_is_not_a_service_unit_name_fails_closed(self):
        marker = self.base / 'ran'
        result = self._run(f'touch {marker}', owner='evil; rm -rf x')
        self.assertEqual(result.returncode, 70, result.stderr)
        self.assertFalse(marker.exists())
        self.assertFalse(self.log.exists())

    def test_a_failing_user_manager_fails_closed_and_the_command_does_not_run(self):
        marker = self.base / 'ran'
        result = self._run(f'touch {marker}', extra={'FAKE_SYSTEMD_RUN_FAIL': '1'})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('user bus', result.stderr)
        self.assertFalse(marker.exists())

    def test_a_missing_systemd_run_fails_closed_and_the_command_does_not_run(self):
        marker = self.base / 'ran'
        env = {'PATH': str(self.base / 'empty'), 'HOME': '/tmp/state/rt-home',
               'AUTOCONTROLLER_COMMAND_OWNER': self.OWNER}
        result = subprocess.run(['/bin/bash', str(SHELL), '-c', f'touch {marker}'], env=env, capture_output=True,
                                text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 70, result.stderr)
        self.assertFalse(marker.exists())

    # Supervisor: runs inside the scope (fake systemd-run exec) and reads its memory accounting from self.cg.

    def test_exit_status_is_kept_and_a_kill_free_run_prints_nothing(self):
        result = self._supervised('exit 42')
        self.assertEqual((result.returncode, result.stderr), (42, ''))

    def test_a_plain_137_with_no_kill_evidence_keeps_its_status_and_prints_no_oom_line(self):
        # An unscoped command has no parent shell to report its death, so the supervisor adds no "Killed" line either.
        result = self._supervised('echo own >&2; kill -KILL $$')
        self.assertEqual((result.returncode, result.stderr), (137, 'own\n'))

    def test_an_own_limit_kill_forces_137_and_prints_the_own_limit_line_even_when_the_command_exits_0(self):
        result = self._supervised('true', local='oom 1\noom_kill 1\n', events='oom 1\noom_kill 1\n')
        self.assertEqual(result.returncode, 137, result.stderr)
        self.assertIn('at its own memory limit', result.stderr)
        self.assertNotIn('under memory pressure', result.stderr)

    def test_an_oom_event_with_no_kill_keeps_the_status_and_prints_no_line(self):
        # local `oom` 1 with local `oom_kill` 0: the limit was reached but no process was killed. Nothing is reported,
        # and the command's own status is kept (0 here, not forced to 137).
        result = self._supervised('true', local='oom 1\noom_kill 0\n', events='oom 1\noom_kill 0\n')
        self.assertEqual((result.returncode, result.stderr), (0, ''))

    def test_a_parent_or_host_kill_prints_the_non_blaming_line_and_is_not_reported_as_own_limit(self):
        # The scope's oom_kill rose without its own oom: a parent slice or the host killed a process in this scope.
        result = self._supervised('true', events='oom 0\noom_kill 1\n', local='oom 0\noom_kill 0\n')
        self.assertEqual(result.returncode, 137, result.stderr)
        self.assertIn('under memory pressure from a parent slice or the host', result.stderr)
        self.assertNotIn('at its own memory limit', result.stderr)

    def test_a_command_without_memory_accounting_is_refused_and_does_not_run(self):
        marker = self.base / 'ran'
        # no memory.events in self.cg: the supervisor refuses before the command runs
        result = self._run(f'touch {marker}', extra={'FAKE_SYSTEMD_RUN_EXEC': '1',
                                                     'FAKE_CGROUP_SUFFIX': '/../../..' + str(self.cg)})
        self.assertEqual(result.returncode, 70, result.stderr)
        self.assertIn('no memory accounting', result.stderr)
        self.assertFalse(marker.exists())

    def test_a_group_sigterm_reaches_a_term_trapping_command_which_cleans_up_and_keeps_its_status(self):
        # OpenCode signals the command's process group. The command runs in that group under the supervisor, so the
        # TERM reaches it and its trap runs; the supervisor waits for it and keeps its status. The process group is
        # started as its own session leader here, so the signal cannot reach this test process.
        mark = self.base / 'cleaned'
        ready = self.base / 'ready'
        command = f"trap 'echo cleaned > {mark}; exit 5' TERM; touch {ready}; sleep 30 & wait"
        env = self._supervised_env()
        proc = subprocess.Popen([str(SHELL), '-c', command], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, start_new_session=True)
        try:
            deadline = time.monotonic() + 20
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(ready.exists(), 'the command did not start')
            os.killpg(proc.pid, signal.SIGTERM)
            out, err = proc.communicate(timeout=30)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        self.assertEqual(proc.returncode, 5, err)
        self.assertEqual(mark.read_text().strip(), 'cleaned')


class UnitFileTests(unittest.TestCase):
    def setUp(self):
        self.text = (ROOT / 'autocontroller-runtime.service').read_text(encoding='utf-8')

    def test_exec_start_runs_the_launcher_serve_command(self):
        self.assertIn('ExecStart=%h/scripts/autocontroller/managed_runtime.py runtime serve\n', self.text)
        self.assertIn('WorkingDirectory=%h/scripts/autocontroller\n', self.text)

    def test_hardening_and_restart_policy(self):
        for line in ('Type=simple', 'Restart=on-failure', 'RestartSec=10', 'TimeoutStopSec=30', 'KillMode=mixed',
                     'UMask=0077', 'NoNewPrivileges=true', 'WantedBy=default.target'):
            with self.subTest(line=line):
                self.assertIn(f'\n{line}\n', self.text)

    def test_names_itself_as_the_command_scope_owner(self):
        self.assertIn('\nEnvironment=AUTOCONTROLLER_COMMAND_OWNER=%n\n', self.text)

    def test_stops_the_command_scopes_after_every_stop_restart_or_failure(self):
        self.assertIn('\nExecStopPost=-/usr/bin/env systemctl --user stop "autocontroller-command-*.scope"\n', self.text)

    def test_does_not_depend_on_the_v2_service(self):
        self.assertNotIn('opencode-v2', self.text)
        self.assertNotIn('After=', self.text)
        self.assertNotIn('Requires=', self.text)
        self.assertNotIn('Wants=', self.text)


if __name__ == '__main__':
    unittest.main()
