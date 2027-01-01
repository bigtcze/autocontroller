"""Offline tests for read-only status/doctor helpers and managed install-root entries.

Uses the disposable install from test_lifecycle_update.World. Nothing is written except
the fixtures this file creates inside that temporary install.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import lifecycle as lc  # noqa: E402
import lifecycle_diagnostics  # noqa: E402
import lifecycle_engram  # noqa: E402
import lifecycle_liveness  # noqa: E402
import lifecycle_removal  # noqa: E402
import lifecycle_program  # noqa: E402
import lifecycle_projects  # noqa: E402
import lifecycle_service  # noqa: E402
import memory  # noqa: E402
import onboarding  # noqa: E402
import release_artifacts as ra  # noqa: E402
import release_fixture as rf  # noqa: E402
from test_lifecycle_update import World  # noqa: E402
import storage  # noqa: E402
import controller_db as cdb  # noqa: E402
from controller_db import seed_budget, seed_quota  # noqa: E402


def write_manifest(target: Path, skip=()):
    """Whole-tree manifest, as a release archive ships: every installed file, including program directories.

    Names in `skip` are left out (a test that removed a file from the tree and wants the manifest to match).
    """
    names = sorted(ra.EXECUTABLE_PROGRAM_FILES + ra.DATA_PROGRAM_FILES)
    for name in ra.DATA_PROGRAM_DIRS:
        names += sorted(p.relative_to(target).as_posix() for p in (target / name).rglob('*') if p.is_file())
    names = [n for n in names if n not in skip]
    lines = [f'{hashlib.sha256((target / name).read_bytes()).hexdigest()}  {name}' for name in sorted(set(names))]
    (target / 'MANIFEST.sha256').write_text('\n'.join(lines) + '\n')


class OwnProgramSetCoverageTest(unittest.TestCase):
    """manifest_problems judges a tree by ITS OWN program set (N6), not the running release's ra lists.

    A v1.0.0-shaped tree (PROGRAM.json lists fewer files than this release declares) is healthy; a tree missing a
    file that its own PROGRAM.json lists is not. Both trees are built directly, without the running ra lists.
    """
    V1_EXECUTABLE = ('autonomy-controller.py', 'opencode-project-safe.py', 'release_policy.py', 'release_artifacts.py',
                     'memory.py', 'bootstrap_policy.py', 'onboarding.py', 'lifecycle.py', 'install.sh')
    # A v1.0.0 tree has no state_copy.py: V1_EXECUTABLE is a historical shape and must not grow with the release list.

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='own-program-')
        self.addCleanup(self.tmp.cleanup)
        self.target = Path(self.tmp.name) / 'install'
        self.target.mkdir()
        for name in self.V1_EXECUTABLE:
            (self.target / name).write_text(f'# {name}\n')
        (self.target / 'README.md').write_text('readme\n')
        (self.target / 'config.example.json').write_text('{}\n')
        (self.target / 'autocontroller.service').write_text('[Unit]\n')
        (self.target / 'PROGRAM.json').write_text(json.dumps({
            'schema': 1, 'executable': list(self.V1_EXECUTABLE),
            'data': ['README.md', 'config.example.json', 'autocontroller.service'], 'dirs': []}) + '\n')
        self.write_manifest()

    def write_manifest(self):
        names = [p.name for p in self.target.iterdir() if p.is_file() and p.name != 'MANIFEST.sha256']
        lines = [f'{hashlib.sha256((self.target / n).read_bytes()).hexdigest()}  {n}' for n in sorted(names)]
        (self.target / 'MANIFEST.sha256').write_text('\n'.join(lines) + '\n')

    def test_v1_shaped_tree_with_a_smaller_own_set_reports_no_coverage_problem(self):
        # This release's ra declares ai_quota.py, github_api.py, opencode_probe.py; the v1.0.0 tree does not.
        self.assertTrue(set(ra.EXECUTABLE_PROGRAM_FILES) - set(self.V1_EXECUTABLE))
        self.assertEqual([p for p in lifecycle_program.manifest_problems(self.target) if 'not covered' in p], [])
        self.assertEqual(lifecycle_program.manifest_problems(self.target), [])

    def test_tree_missing_a_file_its_own_program_json_lists_still_fails(self):
        (self.target / 'lifecycle.py').unlink()
        self.write_manifest()  # the manifest now omits lifecycle.py, which the tree's own PROGRAM.json still lists
        self.assertIn('program file not covered by manifest: lifecycle.py', lifecycle_program.manifest_problems(self.target))

    def test_program_json_listing_a_file_absent_from_the_manifest_fails_coverage(self):
        lines = (self.target / 'MANIFEST.sha256').read_text().splitlines()
        (self.target / 'MANIFEST.sha256').write_text('\n'.join(l for l in lines if not l.endswith('  memory.py')) + '\n')
        self.assertIn('program file not covered by manifest: memory.py', lifecycle_program.manifest_problems(self.target))


class IntegrityTest(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.addCleanup(self.world.cleanup)
        self.target = self.world.install
        self.links = Path(tempfile.mkdtemp(prefix='doctor-links-'))
        self.addCleanup(shutil.rmtree, self.links, ignore_errors=True)
        self.unit_dir = self.links / 'units'
        self.bin_dir = self.links / 'bin'
        self.unit_dir.mkdir()
        self.bin_dir.mkdir()
        (self.unit_dir / lifecycle_service.UNIT).symlink_to(self.target / 'autocontroller.service')
        (self.bin_dir / 'autocontroller').symlink_to(self.target / 'onboarding.py')
        write_manifest(self.target)

    def diagnose(self):
        return lc.diagnose(self.target, unit_dir=self.unit_dir, bin_dir=self.bin_dir)

    def test_clean_release_install_has_no_failures(self):
        failures, _ = self.diagnose()
        self.assertEqual(failures, [])

    def test_modified_program_file_is_a_failure(self):
        (self.target / 'memory.py').write_text('tampered\n')
        failures, _ = self.diagnose()
        self.assertIn('modified or missing: memory.py', failures)

    def test_missing_program_file_is_a_failure(self):
        (self.target / 'memory.py').unlink()
        failures, _ = self.diagnose()
        self.assertIn('modified or missing: memory.py', failures)

    def test_source_checkout_without_manifest_is_not_flagged(self):
        (self.target / 'MANIFEST.sha256').unlink()
        self.assertEqual(lifecycle_program.manifest_problems(self.target), [])

    def test_manifest_that_omits_a_program_file_is_a_failure(self):
        lines = (self.target / 'MANIFEST.sha256').read_text().splitlines()
        (self.target / 'MANIFEST.sha256').write_text('\n'.join(l for l in lines if 'memory.py' not in l) + '\n')
        self.assertIn('program file not covered by manifest: memory.py', lifecycle_program.manifest_problems(self.target))

    def test_malformed_manifest_line_is_a_failure(self):
        (self.target / 'MANIFEST.sha256').write_text('not a digest line\n')
        self.assertEqual(lifecycle_program.manifest_problems(self.target), ['MANIFEST.sha256 has a malformed line'])

    def test_dangling_owned_unit_link_is_a_failure(self):
        (self.target / 'autocontroller.service').unlink()
        failures, _ = self.diagnose()
        self.assertTrue(any('unit link is dangling' in f for f in failures), failures)

    def test_dangling_owned_runtime_unit_link_is_a_failure(self):
        (self.target / lc.RUNTIME_UNIT).write_text('[Unit]\n')
        (self.unit_dir / lc.RUNTIME_UNIT).symlink_to(self.target / lc.RUNTIME_UNIT)
        (self.target / lc.RUNTIME_UNIT).unlink()
        failures, _ = self.diagnose()
        self.assertTrue(any('runtime unit link is dangling' in f for f in failures), failures)

    def test_runtime_unit_link_is_not_expected_when_the_release_has_no_runtime_unit(self):
        # An older tree ships no autocontroller-runtime.service: no runtime link is expected, so none is reported.
        (self.target / lc.RUNTIME_UNIT).unlink()
        write_manifest(self.target, skip={lc.RUNTIME_UNIT})
        _, warnings = self.diagnose()
        self.assertFalse(any('runtime unit link' in w for w in warnings), warnings)

    def test_missing_runtime_unit_link_is_a_warning_when_the_release_ships_it(self):
        (self.target / lc.RUNTIME_UNIT).write_text('[Unit]\n')
        _, warnings = self.diagnose()
        self.assertTrue(any('runtime unit link is missing' in w for w in warnings), warnings)

    def test_link_pointing_elsewhere_is_only_a_warning(self):
        other = self.links / 'elsewhere.py'
        other.write_text('x')
        (self.bin_dir / 'autocontroller').unlink()
        (self.bin_dir / 'autocontroller').symlink_to(other)
        failures, warnings = self.diagnose()
        self.assertFalse(any('CLI link' in f for f in failures))
        self.assertTrue(any('points outside this install' in w for w in warnings))

    def test_missing_cli_link_is_a_warning(self):
        (self.bin_dir / 'autocontroller').unlink()
        _, warnings = self.diagnose()
        self.assertTrue(any('CLI link is missing' in w for w in warnings))

    def test_leftover_drain_request_without_lock_is_a_stale_failure(self):
        # S2: no operation holds lifecycle.lock, so the request is stale (fully covered in test_drain_staleness).
        (self.target / 'state').mkdir(exist_ok=True)
        (self.target / 'state' / lifecycle_service.DRAIN_REQUEST).write_text('{}')
        failures, _ = self.diagnose()
        self.assertTrue(any('stale state/drain.request' in f for f in failures), failures)

    def test_memory_failure_marker_is_reported(self):
        (self.target / 'state' / 'memory').mkdir(parents=True)
        (self.target / 'state' / 'memory' / 'failure').touch()
        _, warnings = self.diagnose()
        self.assertTrue(any('memory failure marker' in w for w in warnings))

    def test_leftover_incoming_snapshot_is_a_failure(self):
        (self.target / 'rollback' / 'incoming').mkdir(parents=True)
        failures, _ = self.diagnose()
        self.assertTrue(any('rollback/incoming exists' in f for f in failures))

    def test_interrupted_staged_directory_is_warned(self):
        (self.target / '.skills.new').mkdir()
        _, warnings = self.diagnose()
        self.assertTrue(any('.skills.new' in w for w in warnings))

    def test_leftover_previous_old_is_a_warning_and_not_a_failure(self):
        # NIT: an aside copy left by an interrupted rollback is reported, but it changes no program file.
        (self.target / 'rollback' / 'previous.old').mkdir(parents=True)
        failures, warnings = self.diagnose()
        self.assertEqual(failures, [])
        self.assertTrue(any('rollback/previous.old is left over' in w for w in warnings), warnings)

    def test_doctor_warns_when_controller_db_is_not_activated(self):
        _, warnings = self.diagnose()
        self.assertIn('controller.db not activated yet', warnings)

    def test_doctor_warns_pending_for_a_readable_older_schema_not_a_failure(self):
        # #301 item 3: a stopped v2.0.0 (schema 7) is pending, a warning, and never a failure or corruption.
        (self.target / 'state').mkdir(exist_ok=True)
        cdb.schema_one_database(self.target / 'state' / storage.DB_NAME)
        conn = sqlite3.connect(self.target / 'state' / storage.DB_NAME)
        conn.execute('PRAGMA user_version = 7')
        conn.commit()
        conn.close()
        failures, warnings = self.diagnose()
        self.assertEqual([f for f in failures if 'controller.db' in f], [], failures)
        self.assertTrue(any('controller.db pending migration (schema 7' in w for w in warnings), warnings)

    def test_doctor_fails_on_a_corrupt_controller_db(self):
        (self.target / 'state').mkdir(exist_ok=True)
        (self.target / 'state' / storage.DB_NAME).write_bytes(b'this is not a sqlite database' * 200)
        failures, _ = self.diagnose()
        self.assertTrue(any('controller.db' in f for f in failures), failures)

    def test_doctor_warns_about_a_pending_transition(self):
        (self.target / 'updates').mkdir(exist_ok=True)
        (self.target / 'updates' / 'transition.json').write_text('{}')
        _, warnings = self.diagnose()
        self.assertTrue(any(w.startswith('transition: awaiting commit/recovery') for w in warnings), warnings)

    def test_diagnose_is_read_only(self):
        before = sorted(str(p.relative_to(self.target)) for p in self.target.rglob('*'))
        self.diagnose()
        lc.status_lines(self.target, active=True)
        after = sorted(str(p.relative_to(self.target)) for p in self.target.rglob('*'))
        self.assertEqual(before, after)


class RealArchiveInstallTest(unittest.TestCase):
    """B2: a real archive (whole-tree MANIFEST) installed through install_program_files must pass doctor."""

    GIT_ENV = {'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.invalid',
               'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.invalid',
               'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
               'PATH': os.environ.get('PATH', '/usr/bin:/bin')}

    def git(self, cwd, *args):
        import subprocess
        return subprocess.run(['git', *args], cwd=str(cwd), env=self.GIT_ENV, capture_output=True,
                              text=True, check=True, timeout=120).stdout.strip()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='doctor-real-')
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        src = base / 'src'
        src.mkdir()
        self.git(src, 'init', '-q', '-b', 'main')
        # Every file the repository ships, including ones the install never copies (docs, vmtest).
        repo_files = {'README.md': 'readme\n', 'config.example.json': '{"projects": []}\n',
                      'autocontroller.service': '[Unit]\n', 'install.sh': '#!/usr/bin/env bash\n'}
        for name in ra.EXECUTABLE_PROGRAM_FILES + ra.DATA_PROGRAM_FILES:
            repo_files.setdefault(name, f'# {name}\n')
        # BUNDLE.json describes the runtime lock, so the lock must be a real document (not the placeholder above).
        _, lock = rf.runtime_packages('status')
        repo_files['runtime.lock.json'] = json.dumps(lock, sort_keys=True, indent=2) + '\n'
        # N6: a release must declare its program lists as literals; build reads them from this file.
        repo_files['release_artifacts.py'] = (ROOT / 'release_artifacts.py').read_text(encoding='utf-8')
        for name in ra.DATA_PROGRAM_DIRS:
            if name != ra.WEB_PROGRAM_DIR:  # web/ is supplied to the build as a dist, never from the tree
                repo_files[f'{name}/marker.txt'] = f'{name}\n'
        repo_files['docs/VALIDATION.md'] = 'docs\n'
        repo_files['vmtest/harness.py'] = '# harness\n'
        for rel, text in repo_files.items():
            path = src / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git(src, 'add', '-A')
        self.git(src, 'commit', '-q', '-m', 'release')
        commit = self.git(src, 'rev-parse', 'HEAD')
        dist = base / 'dist'
        ra.build(src, 'v9.9.9', commit, dist, rf.web_dist(base / 'web-dist'))
        self.install = base / 'install'
        self.install.mkdir(mode=0o700)
        extracted = base / 'extracted'
        ra.safe_extract(dist / ra.ARCHIVE_NAME.format(tag='v9.9.9'), extracted)
        lifecycle_program.install_program_files(extracted, self.install)
        (self.install / 'config.json').write_text('{"projects": []}\n')
        self.links = base / 'links'
        (self.links / 'units').mkdir(parents=True)
        (self.links / 'bin').mkdir()
        (self.links / 'units' / lifecycle_service.UNIT).symlink_to(self.install / 'autocontroller.service')
        (self.links / 'bin' / 'autocontroller').symlink_to(self.install / 'onboarding.py')

    def test_archive_installed_through_install_program_files_has_zero_doctor_failures(self):
        failures, _ = lc.diagnose(self.install, unit_dir=self.links / 'units', bin_dir=self.links / 'bin')
        self.assertEqual(failures, [])

    def test_installed_program_json_is_part_of_the_real_install(self):
        # N6: the release's PROGRAM.json is installed and listed in MANIFEST.sha256, so doctor checks it.
        self.assertTrue((self.install / 'PROGRAM.json').is_file())
        self.assertIn('  PROGRAM.json\n', (self.install / 'MANIFEST.sha256').read_text())

    def test_tampered_installed_program_json_is_reported_by_doctor(self):
        (self.install / 'PROGRAM.json').write_text(
            '{"data":[],"dirs":[],"executable":[],"schema":1}\n', encoding='utf-8')
        failures, _ = lc.diagnose(self.install, unit_dir=self.links / 'units', bin_dir=self.links / 'bin')
        self.assertIn('modified or missing: PROGRAM.json', failures)

    def test_tampered_installed_version_is_reported_by_doctor(self):
        # The generated VERSION is manifest-covered like PROGRAM.json; before this fix only program files were checked.
        (self.install / 'VERSION').write_text('{"commit":"0","tag":"v9.9.9"}\n', encoding='utf-8')
        failures, _ = lc.diagnose(self.install, unit_dir=self.links / 'units', bin_dir=self.links / 'bin')
        self.assertIn('modified or missing: VERSION', failures)

    def test_deleted_installed_program_json_is_reported_by_doctor(self):
        (self.install / 'PROGRAM.json').unlink()
        failures, _ = lc.diagnose(self.install, unit_dir=self.links / 'units', bin_dir=self.links / 'bin')
        self.assertIn('modified or missing: PROGRAM.json', failures)

    def test_installed_tree_has_no_manifest_only_or_extra_program_entries(self):
        self.assertEqual(lifecycle_program.manifest_problems(self.install), [])
        self.assertFalse((self.install / 'docs').exists(), 'docs are not part of the installed set')

    def test_extra_file_inside_an_installed_program_directory_is_flagged(self):
        (self.install / 'skills' / 'stray.txt').write_text('unexpected\n')
        self.assertIn('unexpected file in installed program directory: skills/stray.txt',
                      lifecycle_program.manifest_problems(self.install))

    def test_modified_file_inside_an_installed_program_directory_is_a_failure(self):
        (self.install / 'standards' / 'marker.txt').write_text('tampered\n')
        self.assertIn('modified or missing: standards/marker.txt', lifecycle_program.manifest_problems(self.install))


class StatusTest(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.addCleanup(self.world.cleanup)
        self.target = self.world.install

    def lines(self, active=True):
        return lc.status_lines(self.target, active=active)

    def test_github_resources_use_observation_time_and_bucket_boundaries(self):
        path = self.target / 'state' / storage.DB_NAME
        now = 10830
        seed_budget(path, {
            'saved_at': now,
            # controller.db requires observed_at on every stored resource (github_api always records it), so the
            # old "remaining known, freshness unknown" state cannot be persisted. Narrowed on purpose; see report.
            'resources': {'core': {'remaining': 3, 'observed_at': now - 901},
                          'graphql': {'remaining': 4, 'observed_at': now - 20}},
            'counters': {'app': {'1': {'cli': 100, 'http': 100, 'points': 100},
                                 '2': {'cli': 2, 'http': 3, 'points': 4, 'no_headers': 1},
                                 '3': {'cli': 5, 'http': 6, 'points': 7}}}})
        text = '\n'.join(lifecycle_projects.github_api_lines(path, now=now))
        self.assertIn('github api state: fresh', text)
        self.assertIn('github core (stale): remaining 3', text)
        self.assertIn('github graphql: remaining 4', text)
        self.assertIn('github search (unknown freshness): remaining unknown/unknown', text)
        self.assertIn('current and previous UTC hour', text)
        self.assertIn('gh CLI invocations 7', text)
        self.assertIn('HTTP requests (measured) 9 (partial)', text)
        self.assertIn('controller queries) 11 (partial)', text)

    def test_unknown_service_state_is_reported_as_unknown_not_as_stopped(self):
        # NIT: an unreadable unit state (None) must say unknown, never active or not active.
        lines = self.lines(active=None)
        self.assertIn('service: unknown', lines)
        self.assertNotIn('service: not active', lines)

    def test_reports_version_service_and_no_history(self):
        lines = self.lines(active=False)
        self.assertIn('version: v1.0.0', lines)
        self.assertIn('service: not active', lines)
        self.assertIn('last update: none recorded', lines)
        self.assertIn('previous kept for rollback: none', lines)

    def seed_project(self, name, checkpoint=None, marker=None):
        """Register ``name`` in controller.db and seed its owned task and marker (the post-activation state)."""
        db = cdb.register_project(self.target / 'state', name, f'example-owner/{name}', self.target / name)
        if checkpoint is not None:
            worker = SimpleNamespace(name=name, db=storage.Store(db))
            self.addCleanup(worker.db.close)
            cdb.seed_checkpoint(worker, {'url': '', **checkpoint})
        if marker is not None:
            cdb.seed_marker(self.target / 'state', name, marker)
        return db

    def test_reports_project_phase_and_pending_marker(self):
        self.seed_project('demo-1234', {'kind': 'issue', 'number': 1, 'phase': 'ci'},
                          marker={'title': 'demo issue 1', 'status': 'running'})
        lines = self.lines()
        self.assertIn('project demo-1234: phase ci (wrapper execution pending)', lines)
        # No runtime answers in this test, so a marker alone is not proof of activity (issue #322).
        self.assertIn('project demo-1234: state UNVERIFIED (OpenCode activity not confirmed)', lines)

    def test_derived_execution_state_for_checkpoint_retry_and_disabled_projects(self):
        now = 5_000.0

        def view(phase, kind='issue', number=1, **extra):
            return {'checkpoint': {'phase': phase, 'kind': kind, 'number': number}, 'marker': None,
                    'retries': {}, 'recovery': None, **extra}
        self.assertEqual(lc.project_state(view('ci', number=7), now=now), 'VERIFYING')
        # A marker is RUNNING only with confirmed activity; without it the state is UNVERIFIED, never green.
        self.assertEqual(lc.project_state(view('ci', number=8, marker={'title': 't'}), now=now, active=True), 'RUNNING')
        self.assertEqual(lc.project_state(view('ci', number=8, marker={'title': 't'}), now=now),
                         'UNVERIFIED (OpenCode activity not confirmed)')

        # A future retry is WAITING with its bounded reason and next eligible time.
        long_reason = 'x' * 500
        retry = {'issue:9': {'failures': 1, 'until': now + 600, 'reason': long_reason, 'hold_settled': False}}
        state = lc.project_state(view('code', number=9, retries=retry), now=now)
        self.assertTrue(state.startswith('WAITING until 1970-01-01T01:33:20Z ('), state)
        self.assertLessEqual(len(state), len('WAITING until 1970-01-01T01:33:20Z (') + lifecycle_projects.STATUS_REASON_LIMIT + 1)

        # A repair checkpoint with recovery evidence after its retry expired is RECOVERING.
        rec = {'task': 'renovate:3', 'phase': 'repair', 'evidence': {'head': 'a', 'status': 'x'}, 'count': 1}
        self.assertEqual(lc.project_state(view('repair', 'renovate', 3, recovery=rec), now=now), 'RECOVERING')

        # Config `enabled: false` is DISABLED even when a checkpoint is left behind.
        (self.target / 'config.json').write_text(json.dumps({'projects': [
            {'name': 'off', 'enabled': False}, {'name': 'on'}]}))
        self.assertEqual(lifecycle_projects._disabled_projects(self.target), {'off'})
        self.assertEqual(lc.project_state(view('ci'), disabled=True, now=now), 'DISABLED')

    def test_falsy_enabled_values_are_disabled_like_the_controller_gate(self):
        """Finding 7: any falsy `enabled` disables a project, matching the controller's `if not p.get("enabled",True)`."""
        (self.target / 'config.json').write_text(json.dumps({'projects': [
            {'name': 'f', 'enabled': False}, {'name': 'z', 'enabled': 0}, {'name': 'n', 'enabled': None},
            {'name': 'e', 'enabled': ''}, {'name': 'on', 'enabled': True}, {'name': 'default'}]}))
        self.assertEqual(lifecycle_projects._disabled_projects(self.target), {'f', 'z', 'n', 'e'})

    def test_shared_quota_block_is_waiting_with_a_bounded_reason(self):
        """Finding 7: a checkpoint held only by the shared AI quota is WAITING, not RUNNING or IDLE."""
        self.seed_project('quota', {'kind': 'issue', 'number': 4, 'phase': 'code'})
        # A model with a pending generation is the shared quota block that ai_quota's gate reads.
        seed_quota(self.target / 'state' / storage.DB_NAME, {
            'schema': 1, 'models': {json.dumps(['p', 'x', 'default']): {'generation': 2, 'cleared': 1}},
            'sources': {}, 'unresolved': {}, 'probe': None, 'legacy_blocked': False})
        views = {'checkpoint': {'kind': 'issue', 'number': 4, 'phase': 'code'}, 'marker': None,
                 'retries': {}, 'recovery': None}
        store = storage.Store(self.target / 'state' / storage.DB_NAME, readonly=True)
        self.addCleanup(store.close)
        state = lc.project_state(views, now=5_000.0, quota_blocked=lifecycle_projects._quota_blocked(store))
        self.assertTrue(state.startswith('WAITING'), state)
        self.assertEqual(state, 'WAITING for the shared AI availability check (availability probe pending)')
        self.assertLessEqual(len(state), 200, 'the reason stays bounded')

    def test_status_reads_the_shared_block_from_a_schema_four_database_without_upgrading_it(self):
        """Issue #152: status of an installation whose database predates quota_probe.failures."""
        self.seed_project('quota', {'kind': 'issue', 'number': 4, 'phase': 'code'})
        db = self.target / 'state' / storage.DB_NAME
        seed_quota(db, {
            'schema': 1, 'models': {json.dumps(['p', 'x', 'default']): {'generation': 2, 'cleared': 1}},
            'sources': {}, 'unresolved': {}, 'legacy_blocked': False,
            'probe': {'model': ['p', 'x', 'default'], 'generation': 2, 'session_id': 's', 'turn_id': 't',
                      'due_at': 9.0, 'phase': 'retry-wait', 'submit_intent': True, 'failures': 0}})
        conn = sqlite3.connect(db)
        conn.execute('ALTER TABLE quota_probe DROP COLUMN failures')
        conn.execute('ALTER TABLE tasks DROP COLUMN selection_snapshot')  # a database created before schema 6
        conn.execute('DROP TABLE issue_blockers')
        conn.execute('ALTER TABLE project_runtime DROP COLUMN standard_issue')  # a database created before schema 7
        conn.execute('ALTER TABLE project_runtime DROP COLUMN standard_target')
        conn.execute('PRAGMA user_version = 4')
        conn.commit()
        conn.close()
        text = '\n'.join(lc.status_lines(self.target, active=False))
        self.assertIn('WAITING for the shared AI availability check', text)
        conn = sqlite3.connect(db)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 4, 'status never migrates')

    def test_pending_marker_is_running_only_with_confirmed_activity(self):
        """Issue #322: a present marker alone is UNVERIFIED. RUNNING needs the runtime to confirm the session."""
        views = {'checkpoint': {'phase': 'code', 'kind': 'issue', 'number': 5}, 'marker': {'title': 'm'},
                 'retries': {}, 'recovery': None}
        self.assertEqual(lc.project_state(views, now=5_000.0, active=True), 'RUNNING')
        self.assertEqual(lc.project_state(views, now=5_000.0), 'UNVERIFIED (OpenCode activity not confirmed)')
        self.assertEqual(lc.project_state(views, now=5_000.0, active=False), 'UNVERIFIED (no active OpenCode session)')

    def test_code_checkpoint_without_retry_quota_or_marker_is_a_due_action_not_recovering(self):
        """Finding 7: no retry, no block and no marker is a due action (no prior recovery evidence)."""
        views = {'checkpoint': {'phase': 'code', 'kind': 'issue', 'number': 6}, 'marker': None,
                 'retries': {}, 'recovery': None}
        self.assertEqual(lc.project_state(views, now=5_000.0), 'DUE')

    def test_without_controller_db_status_says_not_activated_and_ignores_legacy_json(self):
        pdir = self.target / 'state' / 'projects' / 'legacy-1'
        pdir.mkdir(parents=True)
        (pdir / 'cycle.json').write_text(json.dumps({'phase': 'ci'}))
        (pdir / 'cycle.pending').write_text('')
        lines = self.lines()
        self.assertIn('project state: controller.db not activated yet', lines)
        self.assertFalse(any(line.startswith('project legacy-1') for line in lines), lines)

    def _clear_roles(self):
        """A fresh controller.db (the disposable install has none) with the role table present and no rows."""
        path = cdb.ensure_db(self.target / 'state' / storage.DB_NAME)
        store = storage.Store(path)
        try:
            with store.write() as tx:
                for role in storage.ROLES:
                    tx.set_role_model(role, None)
        finally:
            store.close()

    def _managed(self, doc):
        path = self.target / 'state' / 'runtime' / 'config' / 'opencode.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc), encoding='utf-8')

    def _agents(self, lines):
        return [line for line in lines if line.startswith('native agents')]

    def test_status_names_every_unassigned_role_and_the_remedy(self):
        # #127 slice 2 step 3: no role rows and no managed default -> one line naming the roles and the fix.
        self._clear_roles()
        self._managed({})
        agents = self._agents(self.lines())
        self.assertEqual(len(agents), 1, agents)
        self.assertIn('native agents without a model: orchestrator, fixer, oracle, designer, explorer', agents[0])
        self.assertIn('autocontroller roles set ROLE MODEL', agents[0])

    def test_status_prints_nothing_for_agents_when_every_role_is_assigned(self):
        cdb.assign_roles(self.target / 'state' / storage.DB_NAME)
        self._managed({})
        self.assertEqual(self._agents(self.lines()), [])

    def test_a_default_model_in_the_managed_config_means_nothing_is_unassigned(self):
        self._clear_roles()
        self._managed({'model': 'example-provider/default'})
        self.assertEqual(self._agents(self.lines()), [])

    def test_status_says_unknown_when_controller_db_is_missing_not_all_roles(self):
        # A missing database is not "every role unassigned": the rows cannot be known.
        self._managed({})
        agents = self._agents(self.lines())
        self.assertEqual(len(agents), 1, agents)
        self.assertIn('native agents: unknown', agents[0])
        self.assertNotIn('without a model', agents[0])

    def test_status_says_unknown_for_a_schema_one_database_not_all_roles(self):
        # Before the import runs (schema 1), the table is absent: unknown, not "every role unassigned".
        path = self.target / 'state' / storage.DB_NAME
        import sqlite3 as _sqlite3
        conn = _sqlite3.connect(path)
        conn.execute('DROP TABLE IF EXISTS role_models')
        conn.commit()
        conn.close()
        self._managed({})
        agents = self._agents(self.lines())
        self.assertEqual(len(agents), 1, agents)
        self.assertIn('native agents: unknown', agents[0])

    def test_an_unreadable_managed_config_says_unknown_and_status_still_returns(self):
        self._clear_roles()
        path = self.target / 'state' / 'runtime' / 'config' / 'opencode.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{not json', encoding='utf-8')
        agents = self._agents(self.lines())
        self.assertEqual(len(agents), 1, agents)
        self.assertIn('native agents: unknown', agents[0])

    def test_status_read_of_controller_db_is_read_only_for_roles(self):
        path = self.target / 'state' / storage.DB_NAME
        cdb.assign_roles(path, roles=[])
        before = path.read_bytes()
        self._managed({})
        self.lines()
        self.assertEqual(path.read_bytes(), before, 'status never writes controller.db')

    def test_pending_transition_is_reported_in_status_and_doctor(self):
        (self.target / 'updates').mkdir(exist_ok=True)
        (self.target / 'updates' / 'transition.json').write_text('{}')
        self.assertIn('transition: awaiting commit/recovery (updates/transition.json exists '
                      '(transition not committed))', self.lines())

    def test_reports_drain_files_and_memory_marker(self):
        (self.target / 'state' / lifecycle_service.DRAIN_REQUEST).write_text('{}')
        (self.target / 'state' / 'memory').mkdir(parents=True)
        (self.target / 'state' / 'memory' / 'failure').touch()
        lines = self.lines()
        self.assertIn(f'drain files: {lifecycle_service.DRAIN_REQUEST}', lines)
        self.assertIn('memory failure marker: present', lines)

    def test_reports_last_history_entry(self):
        (self.target / 'updates').mkdir()
        (self.target / 'updates' / 'history.json').write_text(json.dumps(
            [{'action': 'update', 'from': 'v1.0.0', 'to': 'v1.1.0', 'result': 'ok', 'at': 1}]))
        self.assertIn('last update: update v1.0.0 -> v1.1.0 (ok)', self.lines())

    def test_reports_previous_release_and_interrupted_incoming(self):
        (self.target / 'rollback' / 'previous').mkdir(parents=True)
        (self.target / 'rollback' / 'previous' / 'VERSION').write_text(json.dumps({'tag': 'v0.9.0', 'commit': 'a' * 40}))
        (self.target / 'rollback' / 'incoming').mkdir()
        lines = self.lines()
        self.assertIn('previous kept for rollback: v0.9.0', lines)
        joined = ' '.join(lines)
        self.assertIn('rollback/incoming: present (an earlier transition did not finish; recover it with '
                      '`onboarding.py update --recover --install-root', joined)


class NextStepDuringHoldTest(unittest.TestCase):
    """Defect 9: the idle action line names what selects work, not a pass that will always select it."""

    def test_no_task_line_does_not_promise_selection_on_the_next_pass(self):
        line = lifecycle_diagnostics._next_step([], None, None, None, False, None)
        self.assertNotIn("on its next pass", line)
        self.assertIn("when nothing holds it", line)


class PendingMigrationStatusTest(unittest.TestCase):
    """#301: a schema-1 controller.db of a stopped upgraded install is a pending migration, not an unreadable one.

    The status readers open it read-only and never migrate it. Only the controller's locked activation migrates, so every
    view that needs a current schema reports pending and no reader runs a query the old schema lacks (`r.deferred`).
    """
    NAME = 'demo-1234'

    def setUp(self):
        self.world = World()
        self.addCleanup(self.world.cleanup)
        self.target = self.world.install
        self.state = self.target / 'state'
        self.db = self.state / storage.DB_NAME
        (self.target / 'config.json').write_text(json.dumps({'projects': [
            {'name': self.NAME, 'repo': 'example-owner/demo', 'enabled': True}]}))
        cdb.schema_one_database(self.db)  # the schema-1 shape of a stopped upgraded install (#301)
        self.assertEqual(storage.user_version(sqlite3.connect(self.db)), 1)

    def test_an_older_schema_still_readable_is_reported_as_pending_not_normal(self):
        # #301 item 3: schema 3..current-1 (for example a stopped v2.0.0, schema 7) is readable, but writes are refused until
        # the controller migrates it. Reporting it as normal would hide that, so every view says pending and reads the data.
        # A real schema-7 database: the current shape without the schema-8 retirement columns, at user_version 7.
        self.db.unlink()
        cdb.ensure_db(self.db)
        conn = sqlite3.connect(self.db)
        for column in ('retired_generation', 'retired_reason', 'retired_at'):
            conn.execute(f'ALTER TABLE quota_models DROP COLUMN {column}')
        conn.execute('PRAGMA user_version = 7')
        conn.commit()
        conn.close()
        self.assertEqual(storage.SCHEMA_VERSION, 9)
        self.assertEqual(lifecycle_projects.database_state(self.db), 'pending_migration')
        import management
        # The unit reads are stubbed as unreadable (None, what management.unit_state gives when systemctl cannot answer):
        # no fixture reaches the real `systemctl --user show` (#339).
        with unittest.mock.patch.object(management, 'unit_state', return_value=None):
            snapshot = management.status(self.target, now=1_000_000.0)
        self.assertEqual(snapshot['database']['state'], 'pending_migration')
        self.assertIn('controller.db pending migration', '\n'.join(lc.status_lines(self.target, active=False)))
        # The data is still read where the schema allows it: the project lists with its state, not unknown.
        self.assertEqual([(r['name'], r['state']) for r in management.projects(self.target, now=1_000_000.0)],
                         [(self.NAME, 'IDLE')])

    def test_the_shared_status_gate_reports_pending_migration_and_does_not_write(self):
        before = self.db.read_bytes()
        store, problem = lifecycle_projects._open_status_store(self.db)
        self.assertIsNone(store)
        self.assertEqual(problem, 'pending migration')
        self.assertEqual(self.db.read_bytes(), before)

    def test_the_legacy_marker_reader_still_reads_schema_one_during_an_update(self):
        # The v1.x update reads pending V1.1 markers from the old schema before anything is stopped (#127 V2 2d).
        import lifecycle_legacy
        self.assertEqual(lifecycle_legacy.legacy_marker_candidates(self.target), [])

    def test_status_lines_name_the_pending_migration_and_the_next_step(self):
        text = '\n'.join(lc.status_lines(self.target, active=False))
        self.assertIn('controller.db pending migration', text)
        self.assertIn('autocontroller start', text)
        self.assertNotIn('unreadable', text)


class ProjectDiagnosticsTest(unittest.TestCase):
    """project_diagnostics: known/unresolved/unknown guard evidence, unavailable state, waits, and read-only access."""
    NOW = 1_000_000.0
    NAME = 'demo-1234'

    def setUp(self):
        self.world = World()
        self.addCleanup(self.world.cleanup)
        self.target = self.world.install
        self.state = self.target / 'state'
        (self.target / 'config.json').write_text(json.dumps({'projects': [
            {'name': self.NAME, 'repo': 'example-owner/demo', 'enabled': True}]}))

    def register(self):
        db = cdb.register_project(self.state, self.NAME, 'example-owner/demo', self.target / self.NAME)
        return db

    def diagnostics(self):
        return lc.project_diagnostics(self.target, self.NAME, now=self.NOW)

    def boot_id(self):
        return Path(lifecycle_liveness.BOOT_ID_FILE).read_text(encoding='utf-8').strip()

    def dead_pid(self):
        child = subprocess.Popen([sys.executable, '-c', 'pass'])
        child.wait()
        return child.pid

    def test_live_guard_process_is_known_activity_and_the_runtime_read_is_named(self):
        self.register()
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)', 'opencode-project-safe'])
        self.addCleanup(lambda: (child.kill(), child.wait()))
        cdb.seed_marker(self.state, self.NAME, {'title': 'demo task', 'status': 'running', 'pid': child.pid,
                                                'boot_id': self.boot_id(), 'started': self.NOW - 100,
                                                'last_resume': self.NOW - 50, 'resume_attempts': 2})
        d = self.diagnostics()
        self.assertEqual(d['execution']['guard'], 'live')
        self.assertEqual(d['execution']['resume_attempts'], 2)
        self.assertEqual(d['execution']['last_resume']['age_seconds'], 50)
        self.assertNotIn('pending marker without a live guard process', d['problems'])
        self.assertEqual(d['opencode'], 'state read from the runtime active-session list (read-only)')

    def test_marker_whose_guard_is_not_running_is_an_unresolved_execution_problem(self):
        self.register()
        cdb.seed_marker(self.state, self.NAME, {'title': 'demo task', 'status': 'running', 'pid': self.dead_pid(),
                                                'boot_id': self.boot_id(), 'started': self.NOW - 100})
        d = self.diagnostics()
        self.assertEqual(d['execution']['guard'], 'not running')
        self.assertIn('not proof of live OpenCode execution', d['execution']['assessment'])
        self.assertIn('pending marker without a live guard process', d['problems'])

    def test_marker_without_a_pid_is_unknown_evidence_not_a_live_or_dead_guess(self):
        self.register()
        cdb.seed_marker(self.state, self.NAME, {'title': 'demo task', 'status': 'running', 'started': self.NOW - 100})
        d = self.diagnostics()
        self.assertEqual(d['execution']['guard'], 'unknown')
        self.assertIn('pending marker: guard liveness unknown', d['problems'])

    def test_missing_controller_db_is_unknown_and_is_not_created(self):
        d = self.diagnostics()
        self.assertEqual((d['state'], d['controller_db'], d['problems']), ('unknown', 'not activated yet', []))
        self.assertFalse((self.state / storage.DB_NAME).exists())
        # The stable shape keeps every evidence key, and the CLI renders them as unknown instead of raising KeyError.
        self.assertIsNone(d['task'])
        self.assertIsNone(d['recovery'])
        self.assertIsNone(d['unsafe_process_group'])
        self.assertIsNone(d['memory_interrupt_pending'])
        text = '\n'.join(onboarding.project_lines(d))
        self.assertIn('execution: unknown (controller.db not activated yet)', text)
        self.assertIn('waiting: unknown (controller.db not activated yet)', text)

    def test_unreadable_controller_db_is_reported_as_a_problem(self):
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / storage.DB_NAME).write_bytes(b'this is not a sqlite database' * 200)
        d = self.diagnostics()
        self.assertEqual(d['controller_db'], 'unreadable')
        self.assertEqual(d['problems'], ['controller.db unreadable'])
        self.assertIsNone(d['task'])
        self.assertIsNone(d['memory_interrupt_pending'])
        text = '\n'.join(onboarding.project_lines(d))
        self.assertIn('last progress: unknown (controller.db unreadable)', text)
        self.assertIn('recovery: unknown (controller.db unreadable)', text)

    def test_unknown_project_raises_lifecycle_error(self):
        with self.assertRaises(lc.LifecycleError):
            lc.project_diagnostics(self.target, 'no-such-project', now=self.NOW)

    def test_task_retry_and_worker_backoff_report_remaining_duration(self):
        db = self.register()
        worker = SimpleNamespace(name=self.NAME, db=storage.Store(db))
        self.addCleanup(worker.db.close)
        cdb.seed_checkpoint(worker, {'kind': 'issue', 'number': 9, 'url': '', 'phase': 'code'})
        cdb.seed_retry(worker, 'issue:9', {'failures': 1, 'until': self.NOW + 600, 'reason': 'rate limited'})
        with worker.db.write() as tx:
            tx.set_backoff(self.NAME, failures=2, until=self.NOW + 120, reason='infra down')
        d = self.diagnostics()
        self.assertEqual(d['waiting']['task_retry']['remaining_seconds'], 600)
        self.assertEqual(d['waiting']['worker_backoff']['remaining_seconds'], 120)
        self.assertEqual(d['waiting']['task_retry']['reason'], 'rate limited')
        # Two worker backoff failures on a code checkpoint are a failed recovery; the next retry time is shown.
        self.assertTrue(d['state'].startswith('RECOVERY_FAILED until '), d['state'])
        self.assertTrue(d['state'].endswith('(infra down)'), d['state'])
        self.assertTrue(d['next_step'].startswith('no action: task retry waits until'), d['next_step'])

    def test_a_parked_task_is_named_with_its_blocker_not_reported_as_no_work(self):
        db = self.register()
        worker = SimpleNamespace(name=self.NAME, db=storage.Store(db))
        self.addCleanup(worker.db.close)
        with worker.db.write() as tx:
            tx.save_checkpoint(self.NAME, {'kind': 'issue', 'number': 9, 'url': '', 'phase': 'postmerge'}, owned=False)
        cdb.seed_retry(worker, 'issue:9', {'failures': 1, 'until': self.NOW + 600, 'reason': 'no push run'})
        d = self.diagnostics()
        self.assertIsNone(d['task'])
        self.assertIn('parked issue:9 (no push run)', d['next_step'])
        self.assertEqual(lifecycle_removal.in_flight(self.state, self.NAME), ['parked task'])

    def test_diagnostics_never_modify_controller_db(self):
        self.register()
        cdb.seed_marker(self.state, self.NAME, {'title': 'demo task', 'status': 'running', 'pid': self.dead_pid(),
                                                'boot_id': self.boot_id(), 'started': self.NOW - 100})
        db = self.state / storage.DB_NAME
        before = hashlib.sha256(db.read_bytes()).hexdigest()
        self.diagnostics()
        self.assertEqual(hashlib.sha256(db.read_bytes()).hexdigest(), before)


class EngramDiagnosticsTest(unittest.TestCase):
    """engram_diagnostics: each operator state from evidence only; read-only; historical evidence after exit."""
    NOW = 1_000_000.0

    def setUp(self):
        self.world = World()
        self.addCleanup(self.world.cleanup)
        self.target = self.world.install
        self.root = self.target / 'state' / 'memory'
        self.root.mkdir(parents=True, exist_ok=True)
        self.sock_dir = Path(tempfile.mkdtemp(prefix='engram-diag-'))  # private, never /run/user
        self.addCleanup(shutil.rmtree, self.sock_dir, ignore_errors=True)
        self.sock_dir.chmod(0o700)
        self.sock = self.sock_dir / 'engram.sock'
        sock_patch = unittest.mock.patch.object(memory, 'socket_path', return_value=self.sock)
        sock_patch.start(); self.addCleanup(sock_patch.stop)
        self.pinned_tag = 'v3.9.0'

    def record(self, phase, *, controller_pid=None, probe='ok', last_failure=None, engram_pid=None):
        pid = controller_pid or os.getpid()
        doc = {'schema': 1, 'phase': phase,
               'controller': {'pid': pid, 'start_ticks': lc.process_start_ticks(pid)},
               'engram': None if engram_pid is None else {'pid': engram_pid, 'start_ticks': lc.process_start_ticks(engram_pid)},
               'active_version': 'v3.9.0', 'retry': None,
               'probe': {'result': probe, 'at': self.NOW - 5} if probe else None,
               'last_failure': last_failure}
        (self.root / 'health.json').write_text(json.dumps(doc))

    def diag(self, unit=None):
        return lc.engram_diagnostics(self.target, unit=unit, now=self.NOW)

    def snapshot(self):
        return sorted((str(p), p.stat().st_mtime_ns, p.stat().st_size) for p in (self.target / 'state').rglob('*'))

    def start_standin(self, generation='gen-0123456789abcdef'):
        """A real stand-in child launched as `<generation>/engram serve`, with a private socket and data dir.

        Its cmdline names the generation binary (a direct-shebang script), which is the ownership evidence the
        diagnostics read. Cleanup terminates it; the socket wait has a fixed deadline and no busy loop.
        """
        folder = self.root / generation
        (folder / 'data').mkdir(parents=True, exist_ok=True)
        binary = folder / 'engram'
        shutil.copyfile(Path(__file__).resolve().parent / 'e2e_engram_standin.py', binary)
        binary.chmod(0o700)
        env = {k: v for k, v in os.environ.items() if not k.startswith('ENGRAM_')}
        env.update(ENGRAM_DATA_DIR=str(folder / 'data'), ENGRAM_SOCKET=str(self.sock))
        child = subprocess.Popen([str(binary), 'serve'], env=env, cwd=self.root, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop_child, child)
        deadline = time.monotonic() + 10
        while not self.accepts(self.sock) and child.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(self.accepts(self.sock), 'the stand-in did not accept connections within the deadline')
        return child, folder

    @staticmethod
    def accepts(path):
        """True when a bounded connect succeeds: a socket file alone is not proof that something listens."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            try:
                s.connect(str(path))
            except OSError:
                return False
            return True

    @staticmethod
    def stop_child(child):
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill(); child.wait(timeout=10)

    def test_intentional_stop_is_not_a_failure_and_a_leftover_transient_marker_is_only_a_note(self):
        self.record('stopped', controller_pid=2_000_000_000)  # a pid that does not exist: the controller is gone
        (self.root / 'failure').write_text(memory.TRANSIENT)  # left by a stop during recovery
        d = self.diag(unit={'ActiveState': 'inactive'})
        self.assertEqual(d['state'], 'stopped')
        self.assertEqual(d['problems'], [])
        self.assertTrue(d['notes'])
        self.assertEqual(lc.engram_doctor_failures(d, expected=lc.engram_expected({'ActiveState': 'inactive'})), [])

    def test_live_standin_child_is_healthy_and_diagnostics_are_read_only(self):
        child, folder = self.start_standin()
        active = {'generation': folder.name, 'version': self.pinned_tag}
        (self.root / 'active.json').write_text(json.dumps(active))
        self.record('running', engram_pid=child.pid)
        before = self.snapshot()
        with unittest.mock.patch('subprocess.Popen') as popen, unittest.mock.patch('subprocess.run') as run:
            d = self.diag(unit={'ActiveState': 'active'})
        popen.assert_not_called()
        run.assert_not_called()
        self.assertEqual(self.snapshot(), before, 'diagnostics never write, create or unlink state, data dir included')
        self.assertEqual(d['state'], 'healthy', d['problems'])
        self.assertEqual(d['engram']['process'], 'running')
        self.assertEqual(d['engram']['socket'], 'listening')
        self.assertEqual(d['engram']['http'], 'ok')
        self.assertEqual(d['problems'], [])
        self.assertEqual(lc.engram_doctor_failures(d, expected=True), [])

    def test_bad_http_health_on_a_listening_socket_is_unhealthy(self):
        class UnixServer(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'{"status": "error"}'
                self.send_response(500)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        server = UnixServer(str(self.sock), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.record('running')
        d = self.diag(unit={'ActiveState': 'active'})
        self.assertEqual(d['engram']['socket'], 'listening')
        self.assertEqual(d['state'], 'unhealthy')
        self.assertTrue(any(p.startswith('Engram HTTP health:') for p in d['problems']), d['problems'])
        self.assertTrue(lc.engram_doctor_failures(d, expected=True))

    def test_clean_record_from_an_earlier_run_is_not_a_clean_stop_when_the_unit_is_not_inactive(self):
        """A new start that fails or restarts before recording leaves the previous run's `stopped` record behind."""
        self.record('stopped', controller_pid=2_000_000_000)  # the recording controller is gone
        for unit_state in ('failed', 'activating', 'active'):
            with self.subTest(unit=unit_state):
                d = self.diag(unit={'ActiveState': unit_state})
                self.assertNotEqual(d['state'], 'stopped')
                self.assertIn('clean stop from an earlier run', d['cause'])
                self.assertIn(unit_state, d['cause'] if unit_state == 'failed' else d['problems'][0])
                failures = lc.engram_doctor_failures(d, expected=lc.engram_expected({'ActiveState': unit_state}))
                self.assertTrue(failures)
                self.assertNotIn('cleanly', ' '.join(failures))
        d = self.diag(unit={'ActiveState': 'activating'})
        self.assertEqual(d['state'], 'unknown')
        self.assertEqual(d['next_step'], 'run autocontroller logs to see whether the controller is failing or starting')
        self.assertNotEqual(self.diag(unit=None)['state'], 'stopped', 'an unknown unit never reads as an intentional stop')

    def test_corrupt_health_record_reads_as_unknown_never_crashes(self):
        """Wrong field types and out-of-range stamps are treated as unknown evidence; lifecycle.engram_lines must render."""
        cases = {
            'retry not a dict': {'phase': 'retrying', 'retry': 'x'},
            'probe not a dict': {'phase': 'running', 'probe': ['ok']},
            'last_failure not a dict': {'phase': 'failed', 'last_failure': 7},
            'non-finite probe stamp': {'phase': 'running', 'probe': {'result': 'ok', 'at': float('inf')}},
            'NaN probe stamp': {'phase': 'running', 'probe': {'result': 'ok', 'at': float('nan')}},
            'huge failure stamp': {'phase': 'failed', 'last_failure': {'at': 1e300, 'kind': 'startup', 'message': 'x'}},
            'controller not a dict': {'phase': 'running', 'controller': 'pid 1'},
        }
        for name, fields in cases.items():
            with self.subTest(case=name):
                doc = {'schema': 1, 'controller': {'pid': 2_000_000_000, 'start_ticks': 1}, 'engram': None}
                doc.update(fields)
                (self.root / 'health.json').write_text(json.dumps(doc, allow_nan=True))
                d = self.diag(unit={'ActiveState': 'active'})  # must not raise
                lines = lc.engram_lines(d, detail=True)  # must render, never raise
                self.assertTrue(all(isinstance(line, str) for line in lines))
                # A damaged stamp or field is unknown evidence: no bogus date, no age, no failure shown for it.
                if name in ('non-finite probe stamp', 'NaN probe stamp'):
                    self.assertIsNone(d['probe']['at'])
                    self.assertIsNone(d['probe']['age_seconds'])
                if name == 'huge failure stamp':
                    self.assertIsNone(d['current_failure'])
                if name == 'last_failure not a dict':
                    self.assertIsNone(d['current_failure'])
                    self.assertIsNone(d['historical_failure'])
                if name == 'probe not a dict':
                    self.assertIsNone(d['probe']['at'])

    def test_untagged_marker_after_a_stop_stays_a_failure(self):
        self.record('stopped', controller_pid=2_000_000_000)
        (self.root / 'failure').write_text('')
        d = self.diag(unit={'ActiveState': 'inactive'})
        self.assertNotEqual(d['state'], 'stopped')
        self.assertTrue(lc.engram_doctor_failures(d, expected=False))

    def test_failed_startup_is_a_failure_and_historical_when_controller_gone(self):
        self.record('failed', controller_pid=2_000_000_000,
                    last_failure={'at': self.NOW - 60, 'kind': 'startup', 'message': 'MemoryError: Engram startup/functional probe failed'})
        d = self.diag(unit={'ActiveState': 'failed'})
        self.assertEqual(d['state'], 'failed')
        self.assertEqual(d['evidence'], 'historical')
        self.assertEqual(d['current_failure']['kind'], 'startup')
        self.assertTrue(lc.engram_doctor_failures(d, expected=True))
        self.assertTrue(lc.engram_doctor_failures(d, expected=False), 'a recorded failure is never an intentional stop')

    def test_healthy_controller_with_bad_socket_is_unhealthy_and_doctor_fails_when_expected(self):
        self.record('running')
        d = self.diag(unit={'ActiveState': 'active'})
        self.assertEqual(d['state'], 'unhealthy')
        self.assertTrue(any('socket' in p for p in d['problems']))
        self.assertTrue(lc.engram_doctor_failures(d, expected=True))

    def test_stale_probe_while_controller_runs_is_flagged(self):
        self.record('running', probe='ok')
        with unittest.mock.patch.object(lifecycle_service, 'process_start_ticks', return_value=lc.process_start_ticks(os.getpid())):
            d = lc.engram_diagnostics(self.target, unit={'ActiveState': 'active'}, now=self.NOW + 10 * lifecycle_engram.ENGRAM_PROBE_PERIOD_SECONDS)
        self.assertTrue(d['probe']['stale'])
        self.assertIn('functional probe is stale', d['problems'])

    def test_unknown_without_a_health_record_and_unknown_unit_fails_closed(self):
        d = self.diag(unit=None)
        self.assertEqual(d['state'], 'unknown')
        self.assertEqual(d['evidence'], 'unknown')
        self.assertTrue(lc.engram_expected(None))
        self.assertTrue(lc.engram_doctor_failures(d, expected=True))

    def test_failed_probe_while_running_is_reported_with_its_result(self):
        self.record('running', probe='failed')
        d = self.diag(unit={'ActiveState': 'active'})
        self.assertIn('last functional probe: failed', d['problems'])
        self.assertEqual(d['state'], 'unhealthy')


if __name__ == '__main__':
    unittest.main()
