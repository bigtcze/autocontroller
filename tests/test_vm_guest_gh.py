"""Offline tests for the guest `gh` stand-in's release fixture and the host builder that produces it.

The stand-in runs by absolute path with a temporary HOME and a clean environment. Nothing here reaches
the network or GitHub. The contract test at the end drives the real lifecycle.LiveGitHub through a
copy of the stand-in on a private PATH; it never uses the host's gh.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
GUEST = ROOT / 'vmtest' / 'guest'
SAFE_PATH = '/usr/bin:/bin'
COMMIT = '3f9a1c2e4b5d6f70819a2b3c4d5e6f7081926374'  # 40 lowercase hex characters; a fixture value, not a real tag
sys.path.insert(0, str(ROOT))

import isolation  # noqa: E402, F401  (test isolation, issue #303)
from vmtest import gh_releases  # noqa: E402

import lifecycle  # noqa: E402
import lifecycle_release  # noqa: E402
import github_api  # noqa: E402

REPO = gh_releases.REPO
ARCHIVE = {'v2.0.0': b'archive-bytes-for-v2.0.0 \x00\x01', 'v2.0.1': b'archive-bytes-for-v2.0.1 \x02'}
SUMS = {'v2.0.0': b'sha256  autocontroller-v2.0.0.tar.gz\n', 'v2.0.1': b'sha256  autocontroller-v2.0.1.tar.gz\n'}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_package_set(root: Path) -> dict:
    """A package_set shaped like packages.load_packages()'s result, over small real files."""
    candidates = []
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    for tag in ('v2.0.0', 'v2.0.1'):
        directory = root / tag
        directory.mkdir(mode=0o700)
        archive = directory / f'autocontroller-{tag}.tar.gz'
        sums = directory / 'SHA256SUMS'
        archive.write_bytes(ARCHIVE[tag])
        sums.write_bytes(SUMS[tag])
        candidates.append({'tag': tag, 'archive': str(archive), 'sums': str(sums),
                           'archive_sha256': sha(ARCHIVE[tag]), 'sums_sha256': sha(SUMS[tag])})
    return {'commit': COMMIT, 'candidates': candidates, 'baseline': None}


def extract_fixture(data: bytes, dest: Path) -> None:
    """Write the fixture tar's members under dest. Debian 12's Python 3.11.2 may lack tarfile's `filter` argument."""
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as tar:
        for member in tar.getmembers():
            path = dest / member.name
            if dest.resolve() not in path.resolve().parents:
                raise AssertionError(f'fixture member escapes its directory: {member.name}')
            if member.isdir():
                path.mkdir(mode=0o700, parents=True, exist_ok=True)
            elif member.isreg():
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                path.write_bytes(tar.extractfile(member).read())
            else:
                raise AssertionError(f'fixture member is not a file or directory: {member.name}')


class TempTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='vmtest-gh-')
        self.dir = Path(self._tmp.name)
        os.chmod(self.dir, 0o700)

    def tearDown(self):
        self._tmp.cleanup()


class StandInTestBase(TempTest):
    """Run the stand-in by absolute path with a temporary HOME and a clean environment."""

    def setUp(self):
        super().setUp()
        self.home = self.dir / 'home'
        self.home.mkdir(mode=0o700)
        self.fixture = self.home / '.local' / 'share' / 'vmtest-gh-releases'
        self.log = self.home / '.local' / 'state' / 'vmtest' / 'gh-calls.log'

    def _env(self):
        return {'PATH': SAFE_PATH, 'HOME': str(self.home), 'LANG': 'C.UTF-8'}

    def _call(self, *args, stand_in=None):
        return subprocess.run(['bash', str(stand_in or GUEST / 'gh'), *args], env=self._env(),
                              capture_output=True, text=True, timeout=30, check=False)

    def install_fixture(self, tags=('v2.0.0', 'v2.0.1'), latest='v2.0.1', repo=REPO):
        package_set = make_package_set(self.dir / 'packages')
        data = gh_releases.build_fixture(package_set, latest, tags, repo=repo)
        # The tar's members are the fixture root's contents (repo, latest, TAG/...), so extract into it.
        self.fixture.mkdir(mode=0o700, parents=True, exist_ok=True)
        extract_fixture(data, self.fixture)
        self.package_set = package_set
        return package_set

    def refused_lines(self):
        return [line for line in self.log.read_text(encoding='utf-8').splitlines() if ' REFUSED ' in line]


class ReleaseFixtureReadTests(StandInTestBase):
    def setUp(self):
        super().setUp()
        self.install_fixture()

    def test_latest_release_answers_the_latest_tag_with_and_without_method(self):
        for args in (('api', 'repos/' + REPO + '/releases/latest'),
                     ('api', '--method', 'GET', 'repos/' + REPO + '/releases/latest')):
            with self.subTest(args=args):
                proc = self._call(*args)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(json.loads(proc.stdout)['tag_name'], 'v2.0.1')

    def test_tag_release_and_tag_ref_answer_for_each_tag(self):
        for tag in ('v2.0.0', 'v2.0.1'):
            for path, key in ((f'repos/{REPO}/releases/tags/{tag}', 'tag_name'),
                              (f'repos/{REPO}/git/ref/tags/{tag}', 'ref')):
                for args in (('api', path), ('api', '--method', 'GET', path)):
                    with self.subTest(args=args):
                        proc = self._call(*args)
                        self.assertEqual(proc.returncode, 0, proc.stderr)
                        data = json.loads(proc.stdout)
                        if key == 'tag_name':
                            self.assertEqual(data['tag_name'], tag)
                            self.assertFalse(data['draft'])
                            self.assertFalse(data['prerelease'])
                        else:
                            self.assertEqual(data['ref'], f'refs/tags/{tag}')
                            self.assertEqual(data['object'], {'type': 'commit', 'sha': COMMIT})

    def test_release_assets_carry_real_sha256_digests(self):
        release = json.loads(self._call('api', f'repos/{REPO}/releases/tags/v2.0.0').stdout)
        digests = {a['name']: a['digest'] for a in release['assets']}
        self.assertEqual(digests, {'autocontroller-v2.0.0.tar.gz': 'sha256:' + sha(ARCHIVE['v2.0.0']),
                                   'SHA256SUMS': 'sha256:' + sha(SUMS['v2.0.0'])})

    def test_latest_follows_the_fixture_choice_for_each_tag(self):
        shutil.rmtree(self.fixture)
        data = gh_releases.build_fixture(self.package_set, 'v2.0.0', ('v2.0.0', 'v2.0.1'))
        extract_fixture(data, self.fixture)
        proc = self._call('api', f'repos/{REPO}/releases/latest')
        self.assertEqual(json.loads(proc.stdout)['tag_name'], 'v2.0.0')

    def test_download_copies_exact_bytes_of_each_asset(self):
        for tag in ('v2.0.0', 'v2.0.1'):
            for name, data in ((f'autocontroller-{tag}.tar.gz', ARCHIVE[tag]), ('SHA256SUMS', SUMS[tag])):
                with self.subTest(tag=tag, name=name):
                    dest = self.dir / f'dest-{tag}-{name}'  # a fresh directory per case: the file must not exist
                    dest.mkdir(mode=0o700)
                    proc = self._call('release', 'download', tag, '--repo', REPO, '--dir', str(dest),
                                      '--pattern', name)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual((dest / name).read_bytes(), data)

    def test_download_over_an_existing_file_is_refused_with_exit_1(self):
        dest = self.dir / 'dest'
        dest.mkdir(mode=0o700)
        (dest / 'SHA256SUMS').write_bytes(b'stale')
        proc = self._call('release', 'download', 'v2.0.1', '--repo', REPO, '--dir', str(dest), '--pattern',
                          'SHA256SUMS')
        self.assertEqual(proc.returncode, 1)
        self.assertEqual((dest / 'SHA256SUMS').read_bytes(), b'stale')

    def test_download_into_a_missing_directory_exits_1(self):
        proc = self._call('release', 'download', 'v2.0.1', '--repo', REPO, '--dir', str(self.dir / 'nope'),
                          '--pattern', 'SHA256SUMS')
        self.assertEqual(proc.returncode, 1)

    def test_unknown_tag_is_404_on_both_api_paths_and_on_download(self):
        dest = self.dir / 'dest'
        dest.mkdir(mode=0o700)
        for args in (('api', f'repos/{REPO}/releases/tags/v9.9.9'),
                     ('api', f'repos/{REPO}/git/ref/tags/v9.9.9'),
                     ('release', 'download', 'v9.9.9', '--repo', REPO, '--dir', str(dest), '--pattern', 'SHA256SUMS')):
            with self.subTest(args=args):
                proc = self._call(*args)
                self.assertEqual(proc.returncode, 1)
                self.assertIn('gh: Not Found (HTTP 404)', proc.stderr)
                self.assertEqual(proc.stdout, '')

    def test_unknown_asset_exits_1_with_the_no_match_text(self):
        dest = self.dir / 'dest'
        dest.mkdir(mode=0o700)
        proc = self._call('release', 'download', 'v2.0.1', '--repo', REPO, '--dir', str(dest), '--pattern',
                          'runtime.lock.json')
        self.assertEqual(proc.returncode, 1)
        self.assertIn('no assets match the file pattern', proc.stderr)
        self.assertFalse((dest / 'runtime.lock.json').exists())

    def test_wrong_repository_is_refused_on_every_fixture_path(self):
        dest = self.dir / 'dest'
        dest.mkdir(mode=0o700)
        other = 'example-owner/other-repo'
        calls = (('api', f'repos/{other}/releases/latest'),
                 ('api', f'repos/{other}/releases/tags/v2.0.1'),
                 ('api', f'repos/{other}/git/ref/tags/v2.0.1'),
                 ('release', 'download', 'v2.0.1', '--repo', other, '--dir', str(dest), '--pattern', 'SHA256SUMS'))
        for args in calls:
            with self.subTest(args=args):
                proc = self._call(*args)
                self.assertEqual(proc.returncode, 4, proc.stderr)
                self.assertEqual(proc.stdout, '')

    def test_invalid_tag_and_asset_names_are_refused(self):
        dest = self.dir / 'dest'
        dest.mkdir(mode=0o700)
        bad_tags = ('../x', 'v2.0', 'v2.0.1/..', 'latest', 'v2.0.1 ', '2.0.1')
        for tag in bad_tags:
            for args in (('api', f'repos/{REPO}/releases/tags/{tag}'),
                         ('api', f'repos/{REPO}/git/ref/tags/{tag}')):
                with self.subTest(args=args):
                    self.assertEqual(self._call(*args).returncode, 4)
        for name in ('../x', '.', '..', 'a/b', 'a b', ''):
            with self.subTest(name=name):
                proc = self._call('release', 'download', 'v2.0.1', '--repo', REPO, '--dir', str(dest),
                                  '--pattern', name)
                self.assertEqual(proc.returncode, 4)
                self.assertFalse((self.dir / 'x').exists())

    def test_extra_download_flags_are_refused(self):
        dest = self.dir / 'dest'
        dest.mkdir(mode=0o700)
        base = ['release', 'download', 'v2.0.1', '--repo', REPO, '--dir', str(dest), '--pattern', 'SHA256SUMS']
        for extra in (['--clobber'], ['--skip-existing'], ['--archive', 'zip'], ['--output', 'x']):
            with self.subTest(extra=extra):
                proc = self._call(*(base + extra))
                self.assertEqual(proc.returncode, 4)
                self.assertFalse((dest / 'SHA256SUMS').exists())
        reordered = ['release', 'download', 'v2.0.1', '--dir', str(dest), '--repo', REPO, '--pattern', 'SHA256SUMS']
        self.assertEqual(self._call(*reordered).returncode, 4)

    def test_write_methods_and_field_flags_are_refused_on_the_new_endpoints(self):
        dest = self.dir / 'dest'
        dest.mkdir(mode=0o700)
        for path in (f'repos/{REPO}/releases/latest', f'repos/{REPO}/releases/tags/v2.0.1',
                     f'repos/{REPO}/git/ref/tags/v2.0.1'):
            for argv in (['--method', 'POST', path], ['-X', 'DELETE', path],
                         ['--method', 'GET', '-f', 'x=1', path], ['--method', 'GET', '--field', 'x=1', path],
                         ['--method', 'GET', '--input', '/dev/null', path]):
                with self.subTest(argv=argv):
                    proc = self._call('api', *argv)
                    self.assertEqual(proc.returncode, 4, proc.stderr)
                    self.assertEqual(proc.stdout, '')

    def test_every_refusal_and_read_is_logged(self):
        self._call('api', f'repos/{REPO}/releases/latest')
        self._call('api', 'repos/other/repo/releases/latest')
        self._call('release', 'download', 'v2.0.1', '--repo', REPO, '--dir', str(self.dir), '--pattern', '../x')
        lines = self.log.read_text(encoding='utf-8').splitlines()
        self.assertTrue(any(f'api repos/{REPO}/releases/latest' in line and ' REFUSED ' not in line for line in lines))
        refused = self.refused_lines()
        self.assertTrue(any('repos/other/repo/releases/latest' in line for line in refused), lines)
        self.assertTrue(any('../x' in line for line in refused), lines)


class NoFixtureTests(StandInTestBase):
    def test_missing_fixture_is_refused_with_exit_4(self):
        for args in (('api', f'repos/{REPO}/releases/latest'),
                     ('api', f'repos/{REPO}/releases/tags/v2.0.1'),
                     ('release', 'download', 'v2.0.1', '--repo', REPO, '--dir', str(self.dir), '--pattern', 'SHA256SUMS')):
            with self.subTest(args=args):
                self.assertEqual(self._call(*args).returncode, 4)

    def test_fixture_without_repo_file_is_refused(self):
        self.fixture.mkdir(parents=True, mode=0o700)
        self.assertEqual(self._call('api', f'repos/{REPO}/releases/latest').returncode, 4)

    def test_existing_example_repo_endpoints_are_unaffected(self):
        proc = self._call('api', '--method', 'GET', 'repos/example-owner/example-repo/releases?per_page=100')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), '[[]]')


class BuildFixtureTests(TempTest):
    def setUp(self):
        super().setUp()
        self.package_set = make_package_set(self.dir / 'packages')

    def test_same_input_gives_byte_identical_output(self):
        first = gh_releases.build_fixture(self.package_set, 'v2.0.1', ('v2.0.0', 'v2.0.1'))
        second = gh_releases.build_fixture(self.package_set, 'v2.0.1', ('v2.0.0', 'v2.0.1'))
        self.assertEqual(first, second)
        self.assertEqual(hashlib.sha256(first).hexdigest(), hashlib.sha256(second).hexdigest())

    def test_members_are_sorted_with_fixed_owner_mode_and_mtime(self):
        data = gh_releases.build_fixture(self.package_set, 'v2.0.1', ('v2.0.0', 'v2.0.1'))
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as tar:
            members = tar.getmembers()
            names = [m.name for m in members]
            dirs = [m.name for m in members if m.isdir()]
            files = [m.name for m in members if not m.isdir()]
            self.assertEqual(dirs, sorted(dirs))  # directories first, in sorted order
            self.assertEqual(files, sorted(files))  # then files, in sorted order
            self.assertEqual(names, dirs + files)
            self.assertIn('latest', files)
            for m in members:
                self.assertEqual((m.uid, m.gid, m.mtime), (0, 0, 0), m.name)
                self.assertEqual(m.mode, 0o700 if m.isdir() else 0o600, m.name)
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as gz:
            gz.read()
        self.assertEqual(data[4:8], b'\x00\x00\x00\x00')  # gzip header mtime is 0

    def test_layout_and_digests_match_the_spec(self):
        data = gh_releases.build_fixture(self.package_set, 'v2.0.1', ('v2.0.0', 'v2.0.1'))
        out = self.dir / 'extract'
        out.mkdir(mode=0o700)
        extract_fixture(data, out)
        self.assertEqual((out / 'repo').read_text(encoding='utf-8'), REPO + '\n')
        self.assertEqual((out / 'latest').read_text(encoding='utf-8'), 'v2.0.1\n')
        release = json.loads((out / 'v2.0.0' / 'release.json').read_text(encoding='utf-8'))
        self.assertEqual(release['assets'][0]['digest'], 'sha256:' + sha(ARCHIVE['v2.0.0']))
        self.assertEqual(release['assets'][1]['digest'], 'sha256:' + sha(SUMS['v2.0.0']))
        self.assertEqual(release['assets'][0]['size'], len(ARCHIVE['v2.0.0']))
        ref = json.loads((out / 'v2.0.1' / 'ref.json').read_text(encoding='utf-8'))
        self.assertEqual(ref['object']['sha'], COMMIT)
        self.assertEqual((out / 'v2.0.1' / 'assets' / 'autocontroller-v2.0.1.tar.gz').read_bytes(), ARCHIVE['v2.0.1'])

    def test_each_invalid_input_raises_value_error(self):
        cases = {
            'no tags': (self.package_set, 'v2.0.1', ()),
            'latest not in tags': (self.package_set, 'v2.0.1', ('v2.0.0',)),
            'tag not a candidate': (self.package_set, 'v2.0.1', ('v2.0.1', 'v9.9.9')),
            'bad repo': (self.package_set, 'v2.0.1', ('v2.0.1',), 'not a repo'),
        }
        for label, args in cases.items():
            with self.subTest(label), self.assertRaises(ValueError):
                gh_releases.build_fixture(*args)

    def test_altered_archive_is_refused(self):
        Path(self.package_set['candidates'][0]['archive']).write_bytes(b'altered')
        with self.assertRaises(ValueError):
            gh_releases.build_fixture(self.package_set, 'v2.0.1', ('v2.0.0', 'v2.0.1'))

    def test_altered_sums_is_refused(self):
        Path(self.package_set['candidates'][1]['sums']).write_bytes(b'altered')
        with self.assertRaises(ValueError):
            gh_releases.build_fixture(self.package_set, 'v2.0.1', ('v2.0.1',))


class ProductContractTests(StandInTestBase):
    """The real lifecycle.LiveGitHub, the real controller gh path and github_api budget, against the stand-in.

    An executable copy of the stand-in is first on a private PATH; the environment change is scoped by
    mock.patch.dict, and the budget's runner is left as the real subprocess.run.
    """

    def setUp(self):
        super().setUp()
        self.install_fixture()
        self.bin = self.dir / 'bin'
        self.bin.mkdir(mode=0o700)
        # An executable copy, checked by lookup: a stand-in that PATH skips would fall through to the host's real gh.
        shutil.copyfile(GUEST / 'gh', self.bin / 'gh')
        (self.bin / 'gh').chmod(0o755)
        self.assertEqual(shutil.which('gh', path=f'{self.bin}:{SAFE_PATH}'), str(self.bin / 'gh'))

    def test_release_tag_target_and_download_through_the_product_code(self):
        env = {'PATH': f'{self.bin}:{SAFE_PATH}', 'HOME': str(self.home), 'LANG': 'C.UTF-8'}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(github_api.API, 'cooldowns', {}), \
                mock.patch.object(github_api.API, 'obs', {}):
            gh = lifecycle.LiveGitHub()
            latest = gh.release(REPO)
            self.assertEqual(latest['tag_name'], 'v2.0.1')
            self.assertEqual(gh.release(REPO, 'v2.0.0')['tag_name'], 'v2.0.0')
            self.assertEqual(gh.tag_target(REPO, 'v2.0.1'), COMMIT)
            self.assertIsNone(gh.tag_target(REPO, 'v2.0.2'))
            staging = self.dir / 'staging'
            dist = lifecycle_release.download_release(gh, REPO, latest, staging)
            self.assertEqual((dist / 'SHA256SUMS').read_bytes(), SUMS['v2.0.1'])
            self.assertEqual((dist / 'autocontroller-v2.0.1.tar.gz').read_bytes(), ARCHIVE['v2.0.1'])

    def test_download_release_refuses_bytes_that_do_not_match_the_api_digest(self):
        env = {'PATH': f'{self.bin}:{SAFE_PATH}', 'HOME': str(self.home), 'LANG': 'C.UTF-8'}
        release = json.loads((self.fixture / 'v2.0.1' / 'release.json').read_text(encoding='utf-8'))
        release['assets'][1]['digest'] = 'sha256:' + '0' * 64  # the stand-in's bytes no longer match this digest
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(github_api.API, 'cooldowns', {}), \
                mock.patch.object(github_api.API, 'obs', {}):
            gh = lifecycle.LiveGitHub()
            with self.assertRaises(lifecycle.LifecycleError):
                lifecycle_release.download_release(gh, REPO, release, self.dir / 'staging2')


if __name__ == '__main__':
    unittest.main()
