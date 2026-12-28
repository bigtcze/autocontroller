"""Offline tests for release_artifacts: deterministic archives, verification, safe extraction, install list.

Temporary git repositories only; no network, no GitHub, no production paths.
"""
import gzip
import hashlib
import json
import io
import re
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import release_artifacts as ra
import release_fixture

ROOT = Path(__file__).resolve().parents[1]
TAG = 'v1.0.0'
ENV = {'PATH': '/usr/bin:/bin', 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1',
       'GIT_TERMINAL_PROMPT': '0', 'LC_ALL': 'C.UTF-8', 'HOME': '/nonexistent'}


def git(repo, *args):
    proc = subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                           '-c', 'commit.gpgsign=false', *args], cwd=repo, env=ENV,
                          capture_output=True, text=True, timeout=60, check=False)
    if proc.returncode:
        raise RuntimeError(f'git {args}: {proc.stderr}')
    return proc.stdout.strip()


def _member_data(members, suffix):
    return next(data for member, data in members if member.name.endswith('/' + suffix))


def _set_member_data(members, suffix, data):
    for index, (member, _) in enumerate(members):
        if member.name.endswith('/' + suffix):
            member.size = len(data)
            members[index] = (member, data)
            return
    raise AssertionError(f'no member {suffix}')


class ArchiveFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / 'src'
        self.repo.mkdir()
        git(self.repo, 'init', '-q', '-b', 'main')
        (self.repo / 'tool.py').write_text('print(1)\n', encoding='utf-8')
        (self.repo / 'bin').mkdir()
        (self.repo / 'bin' / 'run.sh').write_text('#!/bin/sh\n', encoding='utf-8')
        (self.repo / 'bin' / 'run.sh').chmod(0o755)
        # BUNDLE.json describes these two declared files, so a release commit must carry them. The lock is the
        # fixture lock (fake archives, real shape) so the bundle lists the three runtime components.
        _, lock = release_fixture.runtime_packages('archive')
        (self.repo / 'runtime.lock.json').write_text(json.dumps(lock, sort_keys=True, indent=2) + '\n',
                                                     encoding='utf-8')
        (self.repo / 'web-requirements.txt').write_text(
            'fastapi==0.168.3 \\\n    --hash=sha256:' + 'a' * 64 + '\n', encoding='utf-8')
        # N6: build derives PROGRAM.json from the committed release_artifacts.py, so the fixture commits the real one.
        (self.repo / 'release_artifacts.py').write_text((ROOT / 'release_artifacts.py').read_text(encoding='utf-8'),
                                                       encoding='utf-8')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'one')
        self.commit = git(self.repo, 'rev-parse', 'HEAD')

    def build(self, out_name='d1'):
        return release_fixture.build_release(self.repo, TAG, self.commit, self.root / out_name,
                                             self.root / 'web-dist')

    def rewrite_archive(self, out_name, mutate):
        """Rebuild the archive from a list of tar members after `mutate(members)`, with a matching SHA256SUMS."""
        out = self.root / out_name
        out.mkdir(parents=True)
        source = self.build('source')['archive']
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode='w') as tar:
            members = []
            with tarfile.open(source, 'r:gz') as src:
                for member in src.getmembers():
                    data = src.extractfile(member).read() if member.isreg() else None
                    members.append((member, data))
            mutate(members)
            for member, data in members:
                tar.addfile(member, io.BytesIO(data) if data is not None else None)
        archive = out / f'autocontroller-{TAG}.tar.gz'
        archive.write_bytes(gzip.compress(raw.getvalue(), mtime=0))
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        (out / 'SHA256SUMS').write_text(f'{digest}  {archive.name}\n', encoding='utf-8')
        return out


class BuildDeterminismTests(ArchiveFixture):
    def test_two_builds_of_the_same_commit_are_byte_identical(self):
        first = self.build('d1')['archive'].read_bytes()
        second = self.build('d2')['archive'].read_bytes()
        self.assertEqual(first, second)

    def test_archive_contains_commit_files_with_normalized_metadata(self):
        self.build()
        with tarfile.open(self.root / 'd1' / f'autocontroller-{TAG}.tar.gz', 'r:gz') as tar:
            members = {m.name: m for m in tar.getmembers()}
        self.assertIn(f'autocontroller-{TAG}/tool.py', members)
        self.assertEqual(members[f'autocontroller-{TAG}/tool.py'].mode, 0o644)
        self.assertEqual(members[f'autocontroller-{TAG}/bin/run.sh'].mode, 0o755)
        for member in members.values():
            self.assertEqual((member.uid, member.gid, member.uname, member.gname), (0, 0, '', ''))
            self.assertEqual(member.mtime, int(git(self.repo, 'show', '-s', '--format=%ct', self.commit)))

    def test_gzip_header_has_no_name_and_no_timestamp(self):
        self.build()
        raw = (self.root / 'd1' / f'autocontroller-{TAG}.tar.gz').read_bytes()
        self.assertEqual(raw[4:8], b'\0\0\0\0')  # mtime
        self.assertEqual(raw[3] & 0x08, 0)  # FNAME flag clear

    def test_sha256sums_lists_exactly_the_archive(self):
        paths = self.build()
        digest = hashlib.sha256(paths['archive'].read_bytes()).hexdigest()
        self.assertEqual(paths['sums'].read_text(encoding='utf-8'), f'{digest}  autocontroller-{TAG}.tar.gz\n')

    def test_working_tree_changes_are_ignored(self):
        before = self.build('d1')['archive'].read_bytes()
        (self.repo / 'tool.py').write_text('changed but uncommitted\n', encoding='utf-8')
        (self.repo / 'untracked.txt').write_text('junk\n', encoding='utf-8')
        after = self.build('d2')['archive'].read_bytes()
        self.assertEqual(before, after)
        with tarfile.open(self.root / 'd2' / f'autocontroller-{TAG}.tar.gz', 'r:gz') as tar:
            names = tar.getnames()
        self.assertFalse(any(n.endswith('untracked.txt') for n in names))

    def test_generated_files_describe_the_release(self):
        files = ra.verify(self.build()['archive'].parent, TAG, self.commit)
        self.assertEqual(files['VERSION'], f'{{"commit": "{self.commit}", "tag": "{TAG}"}}\n'.encode())
        self.assertIn('  tool.py\n'.encode(), files['MANIFEST.sha256'])
        self.assertNotIn(b'  MANIFEST.sha256', files['MANIFEST.sha256'])


class BuildRefusalTests(ArchiveFixture):
    def test_symlink_in_commit_is_refused(self):
        (self.repo / 'link').symlink_to('tool.py')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'link')
        commit = git(self.repo, 'rev-parse', 'HEAD')
        with self.assertRaises(ra.ArtifactError) as ctx:
            ra.build(self.repo, TAG, commit, self.root / 'x')
        self.assertIn('links and submodules', str(ctx.exception))

    def test_submodule_in_commit_is_refused(self):
        git(self.repo, 'update-index', '--add', '--cacheinfo', '160000,' + 'a' * 40 + ',vendor/sub')
        git(self.repo, 'commit', '-q', '-m', 'sub')
        commit = git(self.repo, 'rev-parse', 'HEAD')
        with self.assertRaises(ra.ArtifactError):
            ra.build(self.repo, TAG, commit, self.root / 'x')

    def test_unsafe_name_in_commit_is_refused(self):
        blob = git(self.repo, 'hash-object', '-w', '--stdin')  # placeholder object, content irrelevant
        git(self.repo, 'update-index', '--add', '--cacheinfo', f'100644,{blob},a b\\c')
        git(self.repo, 'commit', '-q', '-m', 'odd')
        commit = git(self.repo, 'rev-parse', 'HEAD')
        with self.assertRaises(ra.ArtifactError):
            ra.build(self.repo, TAG, commit, self.root / 'x')

    def test_bad_tag_and_commit_are_refused_before_any_git_call(self):
        for tag, commit in (('v1.0.0-rc1', self.commit), ('1.0.0', self.commit), (TAG, 'abc'), (TAG, 'A' * 40)):
            with self.subTest(tag=tag, commit=commit), self.assertRaises(ra.ArtifactError):
                ra.build(self.repo, tag, commit, self.root / 'x')

    def test_unresolvable_commit_fails_closed(self):
        with self.assertRaises(ra.ArtifactError):
            ra.build(self.repo, TAG, 'f' * 40, self.root / 'x')


class VerifyTests(ArchiveFixture):
    def test_verify_accepts_a_fresh_build(self):
        dist = self.build()['archive'].parent
        self.assertIn('tool.py', ra.verify(dist, TAG, self.commit))

    def test_tampered_archive_fails_against_sha256sums(self):
        dist = self.build()['archive'].parent
        archive = dist / f'autocontroller-{TAG}.tar.gz'
        data = bytearray(archive.read_bytes())
        data[-20] ^= 0x01
        archive.write_bytes(bytes(data))
        with self.assertRaisesRegex(ra.ArtifactError, 'does not match SHA256SUMS'):
            ra.verify(dist, TAG, self.commit)

    def test_wrong_commit_is_refused(self):
        dist = self.build()['archive'].parent
        with self.assertRaisesRegex(ra.ArtifactError, 'commit'):
            ra.verify(dist, TAG, 'e' * 40)

    def test_wrong_tag_is_refused(self):
        dist = self.build()['archive'].parent
        with self.assertRaises(ra.ArtifactError):
            ra.verify(dist, 'v2.0.0', self.commit)

    def test_sha256sums_listing_another_file_is_refused(self):
        dist = self.build()['archive'].parent
        (dist / 'SHA256SUMS').write_text(f'{"0" * 64}  other.tar.gz\n', encoding='utf-8')
        with self.assertRaisesRegex(ra.ArtifactError, 'exactly'):
            ra.verify(dist, TAG, self.commit)

    def test_manifest_mismatch_with_matching_sha256sums_is_refused(self):
        def tamper(members):
            _set_member_data(members, 'tool.py', b'evil\n')
        dist = self.rewrite_archive('tampered', tamper)
        with self.assertRaisesRegex(ra.ArtifactError, 'MANIFEST.sha256 mismatch for tool.py'):
            ra.verify(dist, TAG)

    def test_manifest_missing_a_file_is_refused(self):
        def drop_tool_entry(members):
            lines = _member_data(members, 'MANIFEST.sha256').decode().splitlines(keepends=True)
            _set_member_data(members, 'MANIFEST.sha256',
                             ''.join(x for x in lines if not x.endswith('  tool.py\n')).encode())
        dist = self.rewrite_archive('short', drop_tool_entry)
        with self.assertRaisesRegex(ra.ArtifactError, 'exactly every other file'):
            ra.verify(dist, TAG)

    def test_version_file_with_wrong_tag_is_refused(self):
        def wrong_version(members):
            _set_member_data(members, 'VERSION',
                             f'{{"commit": "{self.commit}", "tag": "v9.9.9"}}\n'.encode())
        dist = self.rewrite_archive('badversion', wrong_version)
        with self.assertRaisesRegex(ra.ArtifactError, 'VERSION tag'):
            ra.verify(dist, TAG)


class ArchiveSafetyTests(ArchiveFixture):
    def _hostile(self, member_name, *, kind=tarfile.REGTYPE, linkname=''):
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode='w:gz') as tar:
            info = tarfile.TarInfo(member_name)
            info.type = kind
            info.linkname = linkname
            payload = b'owned\n' if kind == tarfile.REGTYPE else b''
            info.size = len(payload) if kind == tarfile.REGTYPE else 0
            tar.addfile(info, io.BytesIO(payload) if kind == tarfile.REGTYPE else None)
        path = self.root / 'hostile.tar.gz'
        path.write_bytes(raw.getvalue())
        return path

    def test_traversal_member_is_refused_and_nothing_is_written(self):
        archive = self.root / f'autocontroller-{TAG}.tar.gz'
        archive.write_bytes(self._hostile(f'autocontroller-{TAG}/../escape.txt').read_bytes())
        dest = self.root / 'dest'
        with self.assertRaises(ra.ArtifactError):
            ra.safe_extract(archive, dest)
        self.assertFalse((self.root / 'escape.txt').exists())
        self.assertFalse(dest.exists() and any(dest.iterdir()))

    def test_absolute_member_is_refused(self):
        with self.assertRaises(ra.ArtifactError):
            ra.read_archive(self._hostile('/etc/owned'), TAG)

    def test_member_outside_prefix_is_refused(self):
        with self.assertRaises(ra.ArtifactError):
            ra.read_archive(self._hostile('other-root/file'), TAG)

    def test_symlink_member_is_refused(self):
        with self.assertRaises(ra.ArtifactError):
            ra.read_archive(self._hostile(f'autocontroller-{TAG}/link', kind=tarfile.SYMTYPE, linkname='/etc/passwd'), TAG)

    def test_device_member_is_refused(self):
        with self.assertRaises(ra.ArtifactError):
            ra.read_archive(self._hostile(f'autocontroller-{TAG}/dev', kind=tarfile.CHRTYPE), TAG)

    def test_member_count_is_bounded(self):
        original = ra.MAX_MEMBERS
        self.addCleanup(setattr, ra, 'MAX_MEMBERS', original)
        ra.MAX_MEMBERS = 2
        dist = self.build()['archive'].parent
        with self.assertRaisesRegex(ra.ArtifactError, 'more than'):
            ra.read_archive(dist / f'autocontroller-{TAG}.tar.gz', TAG)

    def test_safe_extract_writes_verified_files_under_destination(self):
        archive = self.build()['archive']
        dest = self.root / 'out'
        written = ra.safe_extract(archive, dest)
        self.assertIn('tool.py', written)
        self.assertEqual((dest / 'tool.py').read_text(encoding='utf-8'), 'print(1)\n')
        self.assertEqual((dest / 'tool.py').stat().st_mode & 0o777, 0o600)

    def test_safe_extract_refuses_a_non_empty_destination(self):
        archive = self.build()['archive']
        dest = self.root / 'busy'
        dest.mkdir()
        (dest / 'keep').write_text('x', encoding='utf-8')
        with self.assertRaises(ra.ArtifactError):
            ra.safe_extract(archive, dest)


class InstallListTests(unittest.TestCase):
    def test_install_sh_lists_equal_program_files(self):
        text = (ROOT / 'install.sh').read_text(encoding='utf-8')
        executable = re.search(r'for file in ([^;]+); do\n \[\[ "\$SOURCE/\$file" == "\$TARGET/\$file" \]\] \|\| install -m 700', text)
        data = re.search(r'for file in ([^;]+); do\n \[\[ "\$SOURCE/\$file" == "\$TARGET/\$file" \]\] \|\| install -m 600', text)
        dirs = re.search(r'for dir in ([^;]+); do', text)
        self.assertIsNotNone(executable)
        self.assertIsNotNone(data)
        self.assertIsNotNone(dirs)
        self.assertEqual(tuple(executable.group(1).split()), ra.EXECUTABLE_PROGRAM_FILES)
        self.assertEqual(tuple(data.group(1).split()), ra.DATA_PROGRAM_FILES)
        # `web` is declared but not copied by the generic loop: install.sh copies only web/dist (see the next test).
        self.assertEqual(tuple(dirs.group(1).split()), tuple(d for d in ra.DATA_PROGRAM_DIRS if d != ra.WEB_PROGRAM_DIR))
        self.assertIn(ra.WEB_PROGRAM_DIR, ra.DATA_PROGRAM_DIRS)

    def test_install_sh_installs_only_the_compiled_web_dist(self):
        text = (ROOT / 'install.sh').read_text(encoding='utf-8')
        # The source checkout's web/ (sources, node_modules, package files) is never copied: only web/dist/.
        self.assertIn('cp -R "$SOURCE/web/dist" "$TARGET/web/dist"', text)
        self.assertNotIn('"$SOURCE/web/."', text)
        self.assertNotIn('cp -R "$SOURCE/web/"', text)
        self.assertIn('if [[ -f "$SOURCE/web/dist/index.html" ]]; then', text)

    def test_install_sh_copies_release_metadata_and_removes_stale_copies(self):
        text = (ROOT / 'install.sh').read_text(encoding='utf-8')
        # N6: PROGRAM.json travels with VERSION and MANIFEST.sha256 (copied when present, removed when not).
        self.assertIn('for file in VERSION MANIFEST.sha256 PROGRAM.json BUNDLE.json; do', text)
        self.assertIn('rm -f "$TARGET/$file"', text)
        self.assertIn('release_artifacts.py', ra.EXECUTABLE_PROGRAM_FILES)


class ProgramJsonTests(ArchiveFixture):
    """N6: PROGRAM.json is built from the committed lists, is in MANIFEST, and is parsed without execution."""

    def test_build_writes_program_json_from_the_committed_lists(self):
        files = ra.verify(self.build()['archive'].parent, TAG, self.commit)
        doc = json.loads(files['PROGRAM.json'])
        self.assertEqual(doc, {
            'schema': 2,  # #127 V2: schema 2 is written; v1.0.0/v1.1.1 refuse it before any stop (test_lifecycle_v1_1_1_compat)
            'executable': list(ra.EXECUTABLE_PROGRAM_FILES),
            'data': list(ra.DATA_PROGRAM_FILES),
            'dirs': list(ra.DATA_PROGRAM_DIRS),
        })
        self.assertEqual(files['PROGRAM.json'], ra.program_json(ra.program_lists_from_source(
            (ROOT / 'release_artifacts.py').read_bytes())))

    def test_program_json_is_covered_by_manifest_and_tampering_fails_verify(self):
        dist = self.build()['archive']
        files = ra.verify(dist.parent, TAG, self.commit)
        self.assertIn(b'  PROGRAM.json\n', files['MANIFEST.sha256'])

        def tamper(members):
            _set_member_data(members, 'PROGRAM.json', b'{"schema":1,"executable":[],"data":[],"dirs":[]}\n')
        bad_dir = self.rewrite_archive('bad-program', tamper)
        with self.assertRaisesRegex(ra.ArtifactError, 'MANIFEST.sha256 mismatch for PROGRAM.json'):
            ra.verify(bad_dir, TAG, self.commit)

    def test_build_takes_lists_from_the_building_commit_not_from_the_running_code(self):
        # The commit declares a DIFFERENT set; PROGRAM.json must reflect the commit, not this checkout.
        text = (ROOT / 'release_artifacts.py').read_text(encoding='utf-8')
        text = text.replace("DATA_PROGRAM_FILES = ('README.md', ", "DATA_PROGRAM_FILES = (")
        self.assertNotEqual(text, (ROOT / 'release_artifacts.py').read_text(encoding='utf-8'))
        (self.repo / 'release_artifacts.py').write_text(text, encoding='utf-8')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'declare a different set')
        commit = git(self.repo, 'rev-parse', 'HEAD')
        dist = ra.build(self.repo, TAG, commit, self.root / 'd-other',
                        release_fixture.web_dist(self.root / 'wd-other'))['archive']
        files = ra.verify(dist.parent, TAG, commit)
        self.assertNotIn('README.md', json.loads(files['PROGRAM.json'])['data'])

    def test_commit_without_release_artifacts_is_refused_at_build_with_no_module_fallback(self):
        # NIT: a commit that lacks release_artifacts.py is refused. The running module's constants must never
        # stand in for it, even when the repo is this checkout.
        git(self.repo, 'rm', '-q', 'release_artifacts.py')
        git(self.repo, 'commit', '-q', '-m', 'drop the declaring module')
        commit = git(self.repo, 'rev-parse', 'HEAD')
        with self.assertRaisesRegex(ra.ArtifactError, 'has no release_artifacts.py'):
            ra.build(self.repo, TAG, commit, self.root / 'd-nofallback')

    def test_non_literal_list_is_refused_at_build(self):
        for body in ("EXECUTABLE_PROGRAM_FILES = tuple(['a.py'])\n",
                     "EXECUTABLE_PROGRAM_FILES = ('a.py', name)\n",
                     "EXECUTABLE_PROGRAM_FILES = ('a.py',) + ('b.py',)\n"):
            with self.subTest(body=body):
                with self.assertRaisesRegex(ValueError, 'literal|non-string'):
                    ra.program_lists_from_source(body + "DATA_PROGRAM_FILES = ()\nDATA_PROGRAM_DIRS = ()\n")

    LISTS = ("EXECUTABLE_PROGRAM_FILES = ('a.py',)\nDATA_PROGRAM_FILES = ()\nDATA_PROGRAM_DIRS = ()\n")

    def test_augmented_assignment_to_a_list_is_refused(self):
        # R2: `+=` rebinds the list after the literal was read; the parser must not accept it.
        with self.assertRaisesRegex(ValueError, 'other than as one top-level literal'):
            ra.program_lists_from_source(self.LISTS + "EXECUTABLE_PROGRAM_FILES += ('b.py',)\n")

    def test_reassignment_inside_if_is_refused(self):
        # R2: a conditional rebinding is not a top-level assignment and must be refused, not ignored.
        with self.assertRaisesRegex(ValueError, 'other than as one top-level literal'):
            ra.program_lists_from_source(self.LISTS + "if True:\n    EXECUTABLE_PROGRAM_FILES = ('x.py',)\n")

    def test_duplicate_top_level_assignment_is_refused(self):
        # R2: a second top-level assignment of a list name is refused as a duplicate.
        with self.assertRaisesRegex(ValueError, 'more than once'):
            ra.program_lists_from_source(self.LISTS + "EXECUTABLE_PROGRAM_FILES = ('b.py',)\n")

    def test_del_of_a_list_name_is_refused(self):
        # R2: `del` removes the binding the reader relies on; refuse it.
        with self.assertRaisesRegex(ValueError, 'other than as one top-level literal'):
            ra.program_lists_from_source(self.LISTS + "del DATA_PROGRAM_DIRS\n")

    def test_read_only_use_of_a_list_name_is_still_accepted(self):
        # R2 must not over-refuse: reading a list name without binding it is harmless.
        found = ra.program_lists_from_source(self.LISTS + "COPY = (DATA_PROGRAM_DIRS,)\n")
        self.assertEqual(found['DATA_PROGRAM_DIRS'], ())

    def test_duplicate_assignment_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'more than once'):
            ra.program_lists_from_source("DATA_PROGRAM_DIRS = ()\nDATA_PROGRAM_DIRS = ()\n"
                                         "EXECUTABLE_PROGRAM_FILES = ()\nDATA_PROGRAM_FILES = ()\n")

    def test_parser_never_executes_the_source(self):
        # A module-level side effect must not run: only the literal lists are read.
        marker = self.root / 'executed.txt'
        body = (f"open({str(marker)!r}, 'w').write('x')\n"
                "EXECUTABLE_PROGRAM_FILES = ('a.py',)\nDATA_PROGRAM_FILES = ()\nDATA_PROGRAM_DIRS = ()\n")
        ra.program_lists_from_source(body)
        self.assertFalse(marker.exists(), 'the installed source must be parsed, never executed')



class RuntimeAssetTests(unittest.TestCase):
    """The runtime archives a release publishes: named by the verified archive's lock, checked before GitHub."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dist = Path(tmp.name) / 'dist'
        self.archives = release_fixture.write_release(self.dist, TAG)
        self.assets = {release_fixture.LOCK_ASSETS[n][0]: d for n, d in self.archives.items()}

    def test_sha256sums_stays_exactly_one_line(self):
        # v1.0.0 and v1.1.x verify requires SHA256SUMS to list exactly one archive; runtime archives are not in it.
        lines = (self.dist / 'SHA256SUMS').read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].split('  ')[1], ra.ARCHIVE_NAME.format(tag=TAG))

    def test_runtime_assets_are_the_archive_lock_pins(self):
        entries = ra.runtime_assets(self.dist, TAG)
        self.assertEqual(sorted(e['asset'] for e in entries), sorted(self.assets))
        for entry in entries:
            self.assertEqual(entry['archive_sha256'], hashlib.sha256(self.assets[entry['asset']]).hexdigest())

    def test_missing_runtime_archive_is_refused_before_any_github_call(self):
        (self.dist / release_fixture.LOCK_ASSETS['engram'][0]).unlink()
        with self.assertRaisesRegex(ra.ArtifactError, 'is missing or does not match'):
            ra.runtime_assets(self.dist, TAG)

    def test_wrong_runtime_archive_is_refused(self):
        (self.dist / release_fixture.LOCK_ASSETS['opencode'][0]).write_bytes(b'x' * 10)
        with self.assertRaisesRegex(ra.ArtifactError, 'is missing or does not match'):
            ra.runtime_assets(self.dist, TAG)

    def test_fetch_downloads_only_missing_or_mismatched_archives(self):
        keep = release_fixture.LOCK_ASSETS['engram'][0]
        drop = release_fixture.LOCK_ASSETS['opencode'][0]
        (self.dist / drop).unlink()
        calls = []

        def download(url, limit):
            calls.append(url)
            return self.assets[drop]
        self.assertEqual(ra.fetch_runtime(self.dist, TAG, download=download), [drop])
        self.assertEqual(len(calls), 1)
        self.assertEqual((self.dist / keep).read_bytes(), self.assets[keep])

    def test_fetch_refuses_a_download_that_does_not_match_the_lock(self):
        drop = release_fixture.LOCK_ASSETS['opencode'][0]
        (self.dist / drop).unlink()
        with self.assertRaisesRegex(ra.ArtifactError, 'does not match runtime.lock.json'):
            ra.fetch_runtime(self.dist, TAG, download=lambda url, limit: b'not pinned')
        self.assertFalse((self.dist / drop).exists())

    def test_fetch_is_a_noop_when_every_archive_is_present(self):
        self.assertEqual(ra.fetch_runtime(self.dist, TAG, download=lambda url, limit: self.fail('no download')), [])

    def test_publish_refuses_a_release_archive_with_no_lock(self):
        # A verified release whose archive carries no runtime.lock.json: publish must refuse, not publish lock-free.
        lockless = Path(self.dist.parent) / 'lockless'
        files = {'VERSION': b'{}\n'}
        with mock.patch.object(ra, 'verify', return_value=files):
            with self.assertRaisesRegex(ra.ArtifactError, 'has no runtime.lock.json'):
                ra._lock_from_archive(lockless, TAG)

    def test_managed_runtime_is_imported_lazily(self):
        # v1-style use of release_artifacts (verify, extract, lists) never imports managed_runtime.
        source = (ROOT / 'release_artifacts.py').read_text(encoding='utf-8')
        top_level = [line for line in source.splitlines() if line.startswith(('import ', 'from '))]
        self.assertFalse(any('managed_runtime' in line for line in top_level), top_level)


class PublishThrottleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dist = Path(tmp.name)
        release_fixture.write_release(self.dist, TAG)
        self.notes = self.dist / 'notes'
        self.notes.write_text('Meaningful release notes', encoding='utf-8')
        self.throttle = ra.github_api.RateLimited('core', 2000000000, 'test')

    def publish(self):
        return ra.publish('example-owner/repo', TAG, self.dist, notes_file=str(self.notes))

    def test_verify_throttle_leaves_draft_untouched(self):
        with mock.patch.object(ra, '_gh_pages', return_value=[]), \
             mock.patch.object(ra, '_gh') as gh, \
             mock.patch.object(ra, '_created_drafts', return_value=[{'id': 42}]), \
             mock.patch.object(ra, '_verify_draft', side_effect=self.throttle), \
             mock.patch.object(ra, '_is_still_draft') as read, \
             mock.patch.object(ra, '_discard_draft') as delete:
            with self.assertRaises(ra.github_api.RateLimited) as caught:
                self.publish()
        self.assertIs(caught.exception, self.throttle)
        read.assert_not_called()
        delete.assert_not_called()
        self.assertEqual(gh.call_count, 1)  # create only, no undraft

    def test_throttle_during_cleanup_read_or_delete_escapes(self):
        for phase in ('read', 'delete'):
            with self.subTest(phase=phase), mock.patch.object(ra, '_gh_pages', return_value=[]), \
                 mock.patch.object(ra, '_gh'), \
                 mock.patch.object(ra, '_created_drafts', return_value=[{'id': 42}]), \
                 mock.patch.object(ra, '_verify_draft', side_effect=ra.ArtifactError('bad digest')), \
                 mock.patch.object(ra, '_is_still_draft', side_effect=self.throttle if phase == 'read' else None,
                                   return_value=True), \
                 mock.patch.object(ra, '_discard_draft', side_effect=self.throttle if phase == 'delete' else None) as delete:
                with self.assertRaises(ra.github_api.RateLimited) as caught:
                    self.publish()
                self.assertIs(caught.exception, self.throttle)
                if phase == 'read': delete.assert_not_called()

    def test_gh_wrapper_uses_budget_and_cli_handles_throttle(self):
        with mock.patch.object(ra.github_api.API, 'run', side_effect=self.throttle) as run:
            with self.assertRaises(ra.github_api.RateLimited):
                ra._gh_json('api', 'repos/example-owner/repo')
        run.assert_called_once_with(['gh', 'api', 'repos/example-owner/repo'], timeout=ra.GH_TIMEOUT)
        err = io.StringIO()
        with mock.patch.object(ra, 'publish', side_effect=self.throttle), mock.patch('sys.stderr', err):
            rc = ra.main(['publish', '--repo', 'example-owner/repo', '--tag', TAG,
                          '--dist', str(self.dist), '--notes-file', str(self.notes)])
        self.assertEqual(rc, 1)
        self.assertIn('temporary GitHub failure', err.getvalue())
        self.assertIn('inspect the release before retrying', err.getvalue())
        self.assertNotIn('Traceback', err.getvalue())


class WebDistTests(ArchiveFixture):
    """The compiled GUI is a declared program dir supplied by --web-dist: refused when wrong, never the git tree."""

    def dist(self, name='wd'):
        return release_fixture.web_dist(self.root / name)

    def test_commit_declaring_web_without_a_dist_is_refused(self):
        with self.assertRaisesRegex(ra.ArtifactError, 'supply --web-dist'):
            ra.build(self.repo, TAG, self.commit, self.root / 'x')

    def test_dist_for_a_commit_that_does_not_declare_web_is_refused(self):
        # The fixture commit declares web (the real lists); a commit that does not must refuse a dist.
        text = (ROOT / 'release_artifacts.py').read_text(encoding='utf-8')
        text = text.replace("DATA_PROGRAM_DIRS = ('skills', 'standards', 'tests', 'licenses', 'web', 'opencode-plugin')",
                            "DATA_PROGRAM_DIRS = ('skills', 'standards', 'tests', 'licenses', 'opencode-plugin')")
        (self.repo / 'release_artifacts.py').write_text(text, encoding='utf-8')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'no web')
        commit = git(self.repo, 'rev-parse', 'HEAD')
        with self.assertRaisesRegex(ra.ArtifactError, 'does not declare the web program dir'):
            ra.build(self.repo, TAG, commit, self.root / 'x', self.dist('wd-no-web'))

    def test_missing_empty_and_non_directory_dist_are_refused(self):
        for label, path in (('missing', self.root / 'nope'), ('file', self.root / 'a-file')):
            with self.subTest(label=label):
                if label == 'file':
                    path.write_text('x\n', encoding='utf-8')
                with self.assertRaisesRegex(ra.ArtifactError, 'real directory'):
                    ra.build(self.repo, TAG, self.commit, self.root / 'x', path)
        empty = self.root / 'empty'
        empty.mkdir()
        with self.assertRaisesRegex(ra.ArtifactError, 'empty'):
            ra.build(self.repo, TAG, self.commit, self.root / 'x', empty)

    def test_dist_without_index_html_is_refused(self):
        bad = self.root / 'no-index'
        (bad / 'assets').mkdir(parents=True)
        (bad / 'assets' / 'app.js').write_text('x\n', encoding='utf-8')
        with self.assertRaisesRegex(ra.ArtifactError, 'no index.html'):
            ra.build(self.repo, TAG, self.commit, self.root / 'x', bad)

    def test_symlink_inside_dist_is_refused(self):
        linked = self.dist('linked')
        (linked / 'secret').symlink_to(self.root / 'tool.py')
        with self.assertRaisesRegex(ra.ArtifactError, 'not a regular file|link'):
            ra.build(self.repo, TAG, self.commit, self.root / 'x', linked)

    def test_symlinked_dist_root_is_refused(self):
        target = self.dist('real')
        link = self.root / 'dist-link'
        link.symlink_to(target)
        with self.assertRaisesRegex(ra.ArtifactError, 'real directory'):
            ra.build(self.repo, TAG, self.commit, self.root / 'x', link)

    def test_unsafe_name_inside_dist_is_refused(self):
        bad = self.dist('unsafe')
        (bad / 'a b\\c.js').write_text('x\n', encoding='utf-8')
        with self.assertRaisesRegex(ra.ArtifactError, 'unsafe web dist name|link|regular'):
            ra.build(self.repo, TAG, self.commit, self.root / 'x', bad)

    def test_archive_carries_only_web_dist_and_never_the_git_web_tree(self):
        # The fixture commit has web/src and web/package.json in git; neither may appear in the archive.
        (self.repo / 'web' / 'src').mkdir(parents=True)
        (self.repo / 'web' / 'src' / 'main.tsx').write_text('// source\n', encoding='utf-8')
        (self.repo / 'web' / 'package.json').write_text('{}\n', encoding='utf-8')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'web sources')
        commit = git(self.repo, 'rev-parse', 'HEAD')
        files = ra.verify(ra.build(self.repo, TAG, commit, self.root / 'w', self.dist('wd-src'))['archive'].parent,
                          TAG, commit)
        web = sorted(n for n in files if n.startswith('web/'))
        self.assertEqual(web, ['web/dist/assets/app.js', 'web/dist/index.html'])

    def test_web_dist_build_is_byte_reproducible(self):
        first = ra.build(self.repo, TAG, self.commit, self.root / 'r1', self.dist('wd-r'))['archive'].read_bytes()
        second = ra.build(self.repo, TAG, self.commit, self.root / 'r2', self.dist('wd-r'))['archive'].read_bytes()
        self.assertEqual(first, second)


class UndeclaredWebTreeTests(ArchiveFixture):
    """A commit that does not declare web must never archive a git web/ tree (its sources would leak)."""

    def test_non_declaring_commit_with_a_web_tree_is_refused_not_archived(self):
        text = (ROOT / 'release_artifacts.py').read_text(encoding='utf-8')
        text = text.replace("DATA_PROGRAM_DIRS = ('skills', 'standards', 'tests', 'licenses', 'web', 'opencode-plugin')",
                            "DATA_PROGRAM_DIRS = ('skills', 'standards', 'tests', 'licenses', 'opencode-plugin')")
        (self.repo / 'release_artifacts.py').write_text(text, encoding='utf-8')
        (self.repo / 'web' / 'src').mkdir(parents=True)
        (self.repo / 'web' / 'src' / 'main.tsx').write_text('// source\n', encoding='utf-8')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'undeclared web tree')
        commit = git(self.repo, 'rev-parse', 'HEAD')
        with self.assertRaisesRegex(ra.ArtifactError, 'refusing to archive its sources'):
            ra.build(self.repo, TAG, commit, self.root / 'undeclared')

    def test_declaring_commit_never_archives_the_git_web_tree(self):
        # Control for the refusal above: with web declared and a dist supplied, the git web/ sources stay out.
        (self.repo / 'web' / 'src').mkdir(parents=True)
        (self.repo / 'web' / 'src' / 'main.tsx').write_text('// source\n', encoding='utf-8')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'declared web tree')
        commit = git(self.repo, 'rev-parse', 'HEAD')
        out = ra.build(self.repo, TAG, commit, self.root / 'declared', release_fixture.web_dist(self.root / 'dd'))
        files = ra.verify(out['archive'].parent, TAG, commit)
        self.assertFalse(any(n.startswith('web/src/') for n in files))


class BundleTests(ArchiveFixture):
    def built(self, name='b'):
        out = self.root / name
        ra.build(self.repo, TAG, self.commit, out, release_fixture.web_dist(self.root / f'{name}-dist'))
        return out

    def test_bundle_describes_runtime_requirements_and_web_dist(self):
        files = ra.verify(self.built(), TAG, self.commit)
        bundle = json.loads(files['BUNDLE.json'])
        self.assertEqual(bundle['schema'], 1)
        self.assertEqual((bundle['tag'], bundle['commit']), (TAG, self.commit))
        self.assertEqual({c['name'] for c in bundle['runtime']}, {'opencode', 'engram', 'ast-grep'})
        opencode = next(c for c in bundle['runtime'] if c['name'] == 'opencode')
        lock = json.loads(files['runtime.lock.json'])
        self.assertEqual(opencode['version'], lock['components']['opencode']['version'])
        self.assertEqual(opencode['archive_sha256'], lock['components']['opencode']['archive_sha256'])
        self.assertEqual(bundle['web_requirements']['sha256'], hashlib.sha256(files['web-requirements.txt']).hexdigest())
        self.assertEqual(bundle['web_requirements']['pins'], [{'name': 'fastapi', 'version': '0.168.3'}])
        self.assertEqual(bundle['web_dist']['files'], 2)
        # `web-digest` prints the digest the workflow pins: the same value BUNDLE.json records for this dist.
        out = io.StringIO()
        with mock.patch('sys.stdout', out):
            self.assertEqual(ra.main(['web-digest', '--web-dist', str(self.root / 'b-dist')]), 0)
        self.assertEqual(out.getvalue(), bundle['web_dist']['sha256'] + '\n')

    def test_bundle_is_covered_by_manifest_and_tampering_it_fails_verify(self):
        out = self.built('tamper')
        files = ra.verify(out, TAG, self.commit)
        self.assertIn(b'  BUNDLE.json\n', files['MANIFEST.sha256'])

        def tamper(members):
            _set_member_data(members, 'BUNDLE.json', b'{"schema": 1}\n')
        bad = self.rewrite_archive('tamper-bundle', tamper)
        with self.assertRaisesRegex(ra.ArtifactError, 'BUNDLE.json'):
            ra.verify(bad, TAG, self.commit)

    def test_bundle_is_refused_when_web_dist_is_edited_after_build(self):
        def tamper(members):
            _set_member_data(members, 'index.html', b'<!doctype html>\n<title>edited</title>\n')
        bad = self.rewrite_archive('tamper-index', tamper)
        with self.assertRaises(ra.ArtifactError):
            ra.verify(bad, TAG, self.commit)

    def test_archive_with_web_declared_but_no_index_html_is_refused_by_verify(self):
        def drop(members):
            members[:] = [(m, d) for m, d in members if not m.name.endswith('/web/dist/index.html')]
        bad = self.rewrite_archive('no-index-verify', drop)
        with self.assertRaises(ra.ArtifactError):
            ra.verify(bad, TAG, self.commit)


class BundleRefusalTests(ArchiveFixture):
    def test_commit_without_runtime_lock_cannot_describe_its_bundle(self):
        (self.repo / 'runtime.lock.json').unlink()
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'no lock')
        commit = git(self.repo, 'rev-parse', 'HEAD')
        with self.assertRaisesRegex(ra.ArtifactError, 'declares runtime.lock.json'):
            ra.build(self.repo, TAG, commit, self.root / 'x', release_fixture.web_dist(self.root / 'nl'))

    def test_pre_lock_commit_builds_a_bundle_with_no_runtime_components(self):
        # A commit whose program list does not declare the lock (a release from before it) is a valid release:
        # its BUNDLE.json lists zero runtime components, and verify recomputes exactly that.
        text = (ROOT / 'release_artifacts.py').read_text(encoding='utf-8')
        text = text.replace("'runtime.lock.json', 'LICENSE'", "'LICENSE'")
        self.assertNotEqual(text, (ROOT / 'release_artifacts.py').read_text(encoding='utf-8'))
        (self.repo / 'release_artifacts.py').write_text(text, encoding='utf-8')
        (self.repo / 'runtime.lock.json').unlink()
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'pre-lock')
        commit = git(self.repo, 'rev-parse', 'HEAD')
        out = ra.build(self.repo, TAG, commit, self.root / 'prelock', release_fixture.web_dist(self.root / 'pl'))['archive']
        files = ra.verify(out.parent, TAG, commit)
        self.assertEqual(json.loads(files['BUNDLE.json'])['runtime'], [])


def _forged_archive(fixture, out_name, mutate):
    """Rebuild the archive after `mutate(members)`, then regenerate MANIFEST.sha256 and SHA256SUMS to match.

    Every digest check passes, so only a content recompute (BUNDLE.json) can refuse the forged bytes.
    """
    out = fixture.root / out_name
    out.mkdir(parents=True)
    source = fixture.build('forge-source')['archive']
    members = []
    with tarfile.open(source, 'r:gz') as src:
        for member in src.getmembers():
            data = src.extractfile(member).read() if member.isreg() else None
            members.append((member, data))
    mutate(members)
    files = {}
    prefix = f'autocontroller-{TAG}/'
    for member, data in members:
        if member.isreg():
            files[member.name[len(prefix):]] = data
    files.pop('MANIFEST.sha256', None)
    manifest = ''.join(f'{hashlib.sha256(files[n]).hexdigest()}  {n}\n' for n in sorted(files)).encode()
    _set_member_data(members, 'MANIFEST.sha256', manifest)
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode='w') as tar:
        for member, data in members:
            tar.addfile(member, io.BytesIO(data) if data is not None else None)
    archive = out / f'autocontroller-{TAG}.tar.gz'
    archive.write_bytes(gzip.compress(raw.getvalue(), mtime=0))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    (out / 'SHA256SUMS').write_text(f'{digest}  {archive.name}\n', encoding='utf-8')
    return out


class BundleRecomputeTests(ArchiveFixture):
    """verify must recompute BUNDLE.json from the archive's bytes, not trust a manifest-consistent copy.

    Each forgery keeps MANIFEST.sha256 and SHA256SUMS correct, so only the recompute in verify_bundle can refuse.
    These tests fail on a verify that does not recompute BUNDLE.json.
    """

    def test_forged_bundle_with_a_regenerated_manifest_is_refused_by_the_recompute(self):
        def forge(members):
            bundle = json.loads(next(d for m, d in members if m.name.endswith('/BUNDLE.json')))
            bundle['web_dist']['files'] = 99
            _set_member_data(members, 'BUNDLE.json', (json.dumps(bundle, sort_keys=True, indent=2) + '\n').encode())
        out = _forged_archive(self, 'forge-bundle', forge)
        with self.assertRaisesRegex(ra.ArtifactError, 'BUNDLE.json does not describe'):
            ra.verify(out, TAG, self.commit)

    def test_forged_web_dist_with_a_regenerated_manifest_is_refused_by_the_recompute(self):
        # The web/dist bytes change, but BUNDLE.json still describes the original dist: the recompute refuses it.
        def forge(members):
            _set_member_data(members, 'index.html', b'<!doctype html>\n<title>forged</title>\n')
        out = _forged_archive(self, 'forge-dist', forge)
        with self.assertRaisesRegex(ra.ArtifactError, 'BUNDLE.json does not describe'):
            ra.verify(out, TAG, self.commit)

    def test_forged_runtime_lock_with_a_regenerated_manifest_is_refused_by_the_recompute(self):
        def forge(members):
            lock = json.loads(next(d for m, d in members if m.name.endswith('/runtime.lock.json')))
            lock['components']['opencode']['version'] = '9.9.9'
            _set_member_data(members, 'runtime.lock.json', (json.dumps(lock, sort_keys=True) + '\n').encode())
        out = _forged_archive(self, 'forge-lock', forge)
        with self.assertRaisesRegex(ra.ArtifactError, 'BUNDLE.json does not describe'):
            ra.verify(out, TAG, self.commit)

    def test_an_unforged_archive_passes_the_same_rebuild_path(self):
        # Control: the helper itself does not break a valid archive, so the refusals above come from the forgery.
        out = _forged_archive(self, 'forge-control', lambda members: None)
        files = ra.verify(out, TAG, self.commit)
        self.assertIn('BUNDLE.json', files)


class DistHygieneTests(ArchiveFixture):
    """Hidden names and byte bounds are refused at build time, before any archive is written."""

    def test_hidden_file_inside_dist_is_refused(self):
        bad = release_fixture.web_dist(self.root / 'hidden')
        (bad / '.env').write_text('SECRET=1\n', encoding='utf-8')
        with self.assertRaisesRegex(ra.ArtifactError, 'hidden name'):
            ra.build(self.repo, TAG, self.commit, self.root / 'x', bad)

    def test_hidden_directory_inside_dist_is_refused(self):
        bad = release_fixture.web_dist(self.root / 'hidden-dir')
        (bad / '.cache').mkdir()
        (bad / '.cache' / 'blob.js').write_text('x\n', encoding='utf-8')
        with self.assertRaisesRegex(ra.ArtifactError, 'hidden name'):
            ra.build(self.repo, TAG, self.commit, self.root / 'x', bad)

    def test_file_over_the_per_file_bound_is_refused(self):
        big = release_fixture.web_dist(self.root / 'big-file')
        with mock.patch.object(ra, 'MAX_WEB_FILE_BYTES', 8):
            with self.assertRaisesRegex(ra.ArtifactError, 'larger than 8 bytes'):
                ra.web_dist_files(big)

    def test_dist_over_the_total_bound_is_refused(self):
        big = release_fixture.web_dist(self.root / 'big-total')
        with mock.patch.object(ra, 'MAX_WEB_DIST_BYTES', 8):
            with self.assertRaisesRegex(ra.ArtifactError, 'in total'):
                ra.web_dist_files(big)


class WebRequirementsDecodeTests(ArchiveFixture):
    def test_non_utf8_web_requirements_raise_an_artifact_error(self):
        with self.assertRaisesRegex(ra.ArtifactError, 'not UTF-8'):
            ra._web_requirement_pins(b'fastapi==0.168.3\xff\n')

    def test_valid_web_requirements_are_still_parsed(self):
        pins = ra._web_requirement_pins(b'fastapi==0.168.3 \\\n    --hash=sha256:' + b'a' * 64 + b'\n')
        self.assertEqual(pins, [{'name': 'fastapi', 'version': '0.168.3'}])


if __name__ == '__main__':
    unittest.main()
