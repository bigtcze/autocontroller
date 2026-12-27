"""Old-updater compatibility (v1.0.0 and v1.1.1) with a release archive that carries web/dist.

The v1.0.0 and v1.1.1 modules are checked in under tests/fixtures (byte-identical to their tags, see each README).
Each test runs the OLD code in a subprocess with that fixture first on sys.path and records what it does with the
NEW archive before any service stop: stage and verify it, or refuse it. No service, GitHub or network is touched.

Slice 1 records the observed behaviour; it does not engineer a refusal. Whether an installed v1.1.1 may take
a web-bearing release is slice 2's (lifecycle/migration) decision, and these tests pin what happens today.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / 'tests'
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(TESTS))
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import release_artifacts as ra  # noqa: E402
import release_fixture  # noqa: E402

FIXTURES = TESTS / 'fixtures'
OLD_FIXTURES = {'v1.0.0': FIXTURES / 'release_v1_0_0', 'v1.1.1': FIXTURES / 'release_v1_1_1'}
PROBE = TESTS / 'old_updater_probe.py'
TAG = 'v9.9.9'
ENV = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'GIT_CONFIG_GLOBAL': os.devnull,
       'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0', 'LC_ALL': 'C.UTF-8', 'HOME': '/nonexistent',
       'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.invalid',
       'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.invalid', 'PYTHONDONTWRITEBYTECODE': '1'}


def git(cwd, *args) -> str:
    return subprocess.run(['git', *args], cwd=str(cwd), env=ENV, capture_output=True, text=True,
                          check=True, timeout=120).stdout.strip()


def run_old(version: str, op: str, *args: str) -> subprocess.CompletedProcess:
    """Run one operation of an OLD release's code in a subprocess; the fixture is first on sys.path."""
    return subprocess.run([sys.executable, str(PROBE), str(OLD_FIXTURES[version]), op, *args],
                          capture_output=True, text=True, timeout=300, env=ENV)


class WebArchiveFixture(unittest.TestCase):
    """A release commit that declares web and carries a real web/dist, built by the NEW release_artifacts."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='old-updater-')
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.repo = base / 'src'
        self.repo.mkdir()
        git(self.repo, 'init', '-q', '-b', 'main')
        # The commit is the NEW tree: its own release_artifacts.py declares web, and its web/ holds sources to exclude.
        # A release carries every declared program file (old program_set requires each to be present), so the
        # commit holds the real declared lists with placeholder bytes, plus the real lists' own modules.
        (self.repo / 'release_artifacts.py').write_text((ROOT / 'release_artifacts.py').read_text(encoding='utf-8'),
                                                        encoding='utf-8')
        lists = ra.program_lists_from_source((ROOT / 'release_artifacts.py').read_text(encoding='utf-8'))
        for name in lists['EXECUTABLE_PROGRAM_FILES'] + lists['DATA_PROGRAM_FILES']:
            if name != 'release_artifacts.py':
                (self.repo / name).write_text(f'# {name}\n', encoding='utf-8')
        for name in lists['DATA_PROGRAM_DIRS']:
            if name != ra.WEB_PROGRAM_DIR:
                (self.repo / name).mkdir()
                (self.repo / name / 'marker.txt').write_text(f'{name}\n', encoding='utf-8')
        (self.repo / 'web' / 'src').mkdir(parents=True)
        (self.repo / 'web' / 'src' / 'main.tsx').write_text('// source, never in the archive\n', encoding='utf-8')
        (self.repo / 'web' / 'package.json').write_text('{}\n', encoding='utf-8')
        (self.repo / 'web-requirements.txt').write_text(
            'fastapi==0.168.3 \\\n    --hash=sha256:' + 'a' * 64 + '\n', encoding='utf-8')
        _, lock = release_fixture.runtime_packages('compat')
        (self.repo / 'runtime.lock.json').write_text(json.dumps(lock, sort_keys=True) + '\n', encoding='utf-8')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'release')
        self.commit = git(self.repo, 'rev-parse', 'HEAD')
        self.dist = base / 'web-dist'
        (self.dist / 'assets').mkdir(parents=True)
        (self.dist / 'index.html').write_text('<!doctype html>\n', encoding='utf-8')
        (self.dist / 'assets' / 'app.js').write_text('console.log(1)\n', encoding='utf-8')
        self.out = base / 'release'
        self.archive = ra.build(self.repo, TAG, self.commit, self.out, self.dist)['archive']


class OldUpdaterCompatTests(WebArchiveFixture):
    """#127 V2 (slice 2a): the archive now carries PROGRAM.json schema 2. Both old updaters must refuse it pre-stop.

    The old code reads PROGRAM.json only through its own program_set/staged_program, which accept schema 1. Their
    refusal is observed in a subprocess, so no old state is touched. Their verify step still checks the archive.
    """

    def test_v1_1_1_refuses_the_schema_2_program_json_before_any_stop(self):
        # stage_release's own steps in v1.1.1: verify the archive, extract it, re-verify the extracted tree,
        # then read the release's OWN PROGRAM.json. The schema check refuses it. Nothing is stopped or installed here.
        # Finding 3 (record only): v1.1.1's install_program_files would not copy BUNDLE.json, and its GENERATED_FILES
        # lacks it. That never happens: its program_set refuses schema 2 above, before any stop or copy. The refusal
        # is the guarantee; the copy gap is documented here so a future schema-1 release carrying BUNDLE.json is
        # reviewed against it.
        proc = run_old('v1.1.1', 'stage', str(self.out), TAG, self.commit)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertIn('refused', result, result)
        self.assertIn('PROGRAM.json is not schema 1 with exactly executable/data/dirs', result['refused'])
        self.assertNotIn('program_set_ok', result)

    def test_v1_0_0_refuses_the_schema_2_program_json_before_any_stop(self):
        proc = run_old('v1.0.0', 'stage', str(self.out), TAG, self.commit)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertIn('refused', result, result)
        self.assertIn('PROGRAM.json is not schema 1 with exactly executable/data/dirs', result['refused'])
        self.assertNotIn('program_set_ok', result)

    def test_v1_0_0_verify_still_accepts_the_archive_bytes_before_any_stop(self):
        # The archive itself is intact for the old checker: only its PROGRAM.json reader refuses schema 2.
        proc = run_old('v1.0.0', 'verify', str(self.out), TAG, self.commit)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(result['verified'], result)
        self.assertIn('web/dist/index.html', result['files'])
        self.assertFalse(any(name.startswith('web/src') or name == 'web/package.json' for name in result['files']))


class ArchiveShapeForOldCodeTests(WebArchiveFixture):
    """What an old updater reads: the archive's own PROGRAM.json and MANIFEST, independent of the old code."""

    def test_archive_lists_web_dist_in_program_json_and_bundle_is_covered_by_manifest(self):
        files = ra.verify(self.out, TAG, self.commit)
        program = json.loads(files['PROGRAM.json'])
        self.assertIn('web', program['dirs'])
        self.assertIn(b'  BUNDLE.json\n', files['MANIFEST.sha256'])
        self.assertIn(b'  web/dist/index.html\n', files['MANIFEST.sha256'])
        self.assertFalse(any(name.startswith('web/src/') or name == 'web/package.json' for name in files))


if __name__ == '__main__':
    unittest.main()
