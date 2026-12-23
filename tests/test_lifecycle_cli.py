"""CLI-level tests for `onboarding.py update|rollback` against a disposable install.

Uses tests/onboarding_harness.World: a copied install root, fake gh, fake systemctl and
a scrubbed environment. Release archives come from release_artifacts.build over a
throwaway git repo, served by fake gh's release/tag/download endpoints. No network,
real systemctl, real gh, or real HOME is touched.
"""
from __future__ import annotations

import atexit
import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
sys.path.insert(0, str(TESTS))
sys.path.insert(0, str(ROOT))
import lifecycle as lc  # noqa: E402
import managed_runtime  # noqa: E402
import release_artifacts as ra  # noqa: E402
import release_fixture as rf  # noqa: E402
from onboarding_harness import World  # noqa: E402

GIT_ENV = {'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.invalid',
           'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.invalid',
           'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
           'PATH': os.environ.get('PATH', '/usr/bin:/bin')}
UPDATE_REPO = 'example-owner/autocontroller'


def _link_pinned_web_venv_into(install: Path):
    """Give an install root the checkout's pinned web venv, so the update verifies it and never builds one.

    `update` runs the staged management.py `install_web_venv`, which returns at verification when a venv is
    present. Building one would run pip, so a missing checkout venv is an error with the fix command, not a build.
    """
    digest = hashlib.sha256((ROOT / 'web-requirements.txt').read_bytes()).hexdigest()[:12]
    pinned = ROOT / 'runtime' / f'web-{digest}'
    if not (pinned / 'bin' / 'python').exists():
        raise RuntimeError(f'pinned web venv missing: {pinned}; run python3 management.py web-env install once')
    (install / 'runtime').mkdir(parents=True, exist_ok=True)
    os.symlink(pinned, install / 'runtime' / f'web-{digest}')


def assert_no_venv_build(install: Path):
    """The install root holds exactly the linked pinned venv: nothing was built, staged or left behind.

    A build would create a second runtime/web-<digest> directory or a .stage-web-* sibling, so this fails loudly
    whether or not the build succeeded.
    """
    runtime = install / 'runtime'
    entries = sorted(p.name for p in runtime.iterdir()) if runtime.is_dir() else []
    web = [name for name in entries if name.startswith(('web-', '.stage-web-'))]
    digest = hashlib.sha256((ROOT / 'web-requirements.txt').read_bytes()).hexdigest()[:12]
    if web != [f'web-{digest}'] or not (runtime / f'web-{digest}').is_symlink():
        raise AssertionError(f'a web venv was built or staged: {web}; expected only the linked web-{digest}')


def git(cwd, *args) -> str:
    return subprocess.run(['git', *args], cwd=str(cwd), env=GIT_ENV, capture_output=True, text=True,
                          check=True, timeout=120).stdout.strip()


_TEMPLATE: dict = {}  # process-wide published source and assets, built on first use (see CliWorld._template)


def _remove_template():
    if 'tmp' in _TEMPLATE:
        _TEMPLATE.pop('tmp').cleanup()


atexit.register(_remove_template)


class CliWorld(World):
    """World plus a published update source served through fake gh."""

    def __init__(self):
        super().__init__()
        template = self._template()
        self.src = self.root / 'source'
        self.asset_dir = self.root / 'assets'
        shutil.copytree(template['source'], self.src, symlinks=True)  # private copy: no shared git state
        shutil.copytree(template['assets'], self.asset_dir, symlinks=True)
        self.commits = dict(template['commits'])
        self.runtime_assets = copy.deepcopy(template['runtime_assets'])
        _link_pinned_web_venv_into(self.install)
        self.mutate_gh(self._publish_all)

    @staticmethod
    def _template() -> dict:
        """Build the two published releases once per process; every CliWorld copies the source repo and assets.

        The template lives in its own temporary directory, removed at exit. A finished build is marked by its
        'assets' key, so a failed build is never reused.
        """
        if 'assets' in _TEMPLATE:
            return _TEMPLATE
        if 'tmp' not in _TEMPLATE:  # registered before building, so the directory is removed at exit even on failure
            _TEMPLATE['tmp'] = tempfile.TemporaryDirectory(prefix='cli-template-')
        base = Path(_TEMPLATE['tmp'].name)
        src = base / 'source'
        asset_dir = base / 'assets'
        src.mkdir()
        git(src, 'init', '-q', '-b', 'main')
        commits = {}
        runtime_assets: dict[str, dict[str, bytes]] = {}  # tag -> fake runtime archives the release carries
        # Both releases are REAL copies of the checkout's program set, differing only by a
        # marker line. Stub files would leave the installed CLI unable to run its own commands.
        # JSON files get no marker: appending text makes config.example.json invalid JSON.
        for tag, text in (('v1.0.0', 'one'), ('v1.1.0', 'two')):
            for name in ra.EXECUTABLE_PROGRAM_FILES + ra.DATA_PROGRAM_FILES:
                body = (ROOT / name).read_bytes()
                # web-requirements.txt has no marker: its digest names the web venv, and the linked pinned venv
                # must stay the one the update verifies (a changed digest would make the update build a venv).
                if not name.endswith('.json') and name != 'web-requirements.txt':
                    body += f'\n# release marker {text}\n'.encode()
                (src / name).write_bytes(body)
            # The checkout's runtime.lock.json pins the REAL OpenCode and Engram packages, which an offline suite
            # must never download. Each release carries fake archives instead, and its lock pins those.
            archives, lock = rf.runtime_packages(text)
            (src / 'runtime.lock.json').write_text(json.dumps(lock, sort_keys=True, indent=2) + '\n')
            runtime_assets[tag] = {rf.LOCK_ASSETS[n][0]: data for n, data in archives.items()}
            for name in ra.DATA_PROGRAM_DIRS:
                if (src / name).exists():
                    shutil.rmtree(src / name)
                if name == ra.WEB_PROGRAM_DIR:
                    continue  # the compiled GUI is supplied to the build below, never copied from the checkout
                shutil.copytree(ROOT / name, src / name)
                (src / name / 'marker.txt').write_text(f'{name} {text}\n')
            git(src, 'add', '-A')
            git(src, 'commit', '-q', '-m', text)
            commit = git(src, 'rev-parse', 'HEAD')
            commits[tag] = commit
            out = asset_dir / tag
            out.mkdir(parents=True)
            for name, data in runtime_assets[tag].items():
                (out / name).write_bytes(data)
            rf.build_release(src, tag, commit, out, asset_dir / f'web-dist-{tag}', marker=text)
        _TEMPLATE.update(source=src, assets=asset_dir, commits=commits, runtime_assets=runtime_assets)
        return _TEMPLATE

    def _publish_all(self, state: dict):
        state['asset_dir'] = str(self.asset_dir)
        state['releases'] = {}
        state['tags'] = dict(self.commits)
        for tag in self.commits:
            assets = []
            names = [ra.ARCHIVE_NAME.format(tag=tag), 'SHA256SUMS', *self.runtime_assets[tag]]
            for name in names:
                digest = hashlib.sha256((self.asset_dir / tag / name).read_bytes()).hexdigest()
                assets.append({'name': name, 'digest': f'sha256:{digest}'})
            state['releases'][tag] = {'tag_name': tag, 'draft': False, 'prerelease': False,
                                      'published_at': f'2026-01-0{len(state["releases"]) + 1}T00:00:00Z',
                                      'assets': assets}

    def seed_install(self):
        """Keep the harness's REAL program files (never overwrite them with stubs); add VERSION and config.

        The installed copy must run the real onboarding.py/lifecycle.py, or the CLI would be
        exercising a stub. Only the generated VERSION marker is new.
        """
        # A real release install: the v1.0.0 archive is extracted and installed through install_program_files,
        # so VERSION, MANIFEST.sha256 and PROGRAM.json are the archive's own files and doctor checks all of them.
        extracted = self.root / 'seed-v1.0.0'
        shutil.rmtree(extracted, ignore_errors=True)
        ra.safe_extract(self.asset_dir / 'v1.0.0' / ra.ARCHIVE_NAME.format(tag='v1.0.0'), extracted)
        lc.install_program_files(extracted, self.install)
        self.write_config({'projects': []})


class LifecycleCliTest(unittest.TestCase):
    def setUp(self):
        self.world = CliWorld()
        self.addCleanup(self.world.cleanup)
        self.world.seed_install()
        self.world.set_systemctl_faults([])

    def run_cli(self, *args, env=None, stdin=''):
        extra = dict(env or {})
        proc = subprocess.run([sys.executable, str(self.world.install / 'onboarding.py'), *args],
                              input=stdin, capture_output=True, text=True, timeout=300,
                              cwd=str(self.world.install), env=self.world.env(**extra), check=False)
        if args and args[0] == 'update':
            assert_no_venv_build(self.world.install)  # X1: an update must reuse the linked venv, never build one
        return proc

    def installed_tag(self):
        return json.loads((self.world.install / 'VERSION').read_text())['tag']

    def test_update_skips_check_with_zero_enabled_projects_and_succeeds(self):
        # S7: the installed `--check` refuses with no enabled project (exit 2) by design, so the
        # update does not run it. The update succeeds; there is nothing for the check to validate.
        proc = self.run_cli('update', '--yes', '--health-seconds', '0.5')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.installed_tag(), 'v1.1.0')
        history = json.loads((self.world.install / 'updates' / 'history.json').read_text())
        self.assertEqual(history[-1]['result'], 'ok')

    def test_update_with_unreadable_config_is_not_zero_projects_and_changes_nothing(self):
        # An unreadable config is not "zero enabled projects": the skip must not apply. The update
        # refuses before any change (the controller config is read first), so the install stays v1.0.0.
        (self.world.install / 'config.json').write_text('{not json')
        proc = self.run_cli('update', '--yes', '--health-seconds', '0.5')
        self.assertEqual(proc.returncode, 1)
        self.assertIn('config.json', proc.stderr)
        self.assertEqual(self.installed_tag(), 'v1.0.0')

    def test_update_without_yes_declined_exits_nonzero_and_changes_nothing(self):
        proc = self.run_cli('update', '--health-seconds', '0.5', stdin='n\n')
        self.assertEqual(proc.returncode, 1)
        self.assertIn('cancelled', proc.stderr)
        self.assertEqual(self.installed_tag(), 'v1.0.0')

    def test_agent_session_refuses_update_with_exit_one(self):
        proc = self.run_cli('update', '--yes', env={'AUTONOMY_PROJECT_ROOT': '/x'})
        self.assertEqual(proc.returncode, 1)
        self.assertIn('agent session', proc.stderr)
        self.assertEqual(self.installed_tag(), 'v1.0.0')
        self.assertEqual(self.world.gh_calls(), [])

    def test_agent_session_refuses_rollback_with_exit_one(self):
        proc = self.run_cli('rollback', '--yes', env={'AUTOCONTROLLER_LEARNING_INSTRUCTIONS': 'x'})
        self.assertEqual(proc.returncode, 1)
        self.assertIn('agent session', proc.stderr)

    def test_rollback_health_failure_exits_nonzero_and_keeps_current(self):
        # A kept previous release whose installed --check fails with a real config (one enabled
        # project, so S7's zero-project skip does not apply): rollback must restore the current
        # release, report it, and exit nonzero.
        self.world.write_config({'projects': [{'name': 'demo', 'enabled': True, 'repo': 'example-owner/demo',
                                               'directory': str(self.world.install / 'demo')}]})
        (self.world.install / 'rollback').mkdir(mode=0o700)
        previous = self.world.install / 'rollback' / 'previous'
        previous.mkdir(mode=0o700)
        for name in ra.EXECUTABLE_PROGRAM_FILES + ra.DATA_PROGRAM_FILES:
            shutil.copy2(self.world.install / name, previous / name)
        for name in ra.DATA_PROGRAM_DIRS:
            shutil.copytree(self.world.install / name, previous / name)
        (previous / 'VERSION').write_text(json.dumps({'commit': self.world.commits['v1.0.0'], 'tag': 'v1.0.0'}) + '\n')
        # What a real snapshot holds: the release's own PROGRAM.json (copied unchanged) and the SNAPSHOT.json record.
        shutil.copy2(self.world.install / 'PROGRAM.json', previous / 'PROGRAM.json')
        lc.write_program_record(previous, lc.current_program(), [])
        before = self.installed_tag()
        proc = self.run_cli('rollback', '--yes', '--health-seconds', '0.5')
        self.assertEqual(proc.returncode, 1)
        self.assertIn('current release was restored', proc.stderr)
        self.assertEqual(self.installed_tag(), before)

    def test_rollback_without_previous_exits_nonzero(self):
        proc = self.run_cli('rollback', '--yes')
        self.assertEqual(proc.returncode, 1)
        self.assertIn('no previous release', proc.stderr)

    def test_tag_flag_must_be_stable_semver(self):
        proc = self.run_cli('update', '--yes', '--tag', 'v1.0.0-rc1')
        self.assertEqual(proc.returncode, 1)
        self.assertIn('stable vX.Y.Z', proc.stderr)

    def test_tag_on_rollback_refuses(self):
        proc = self.run_cli('rollback', '--yes', '--tag', 'v1.0.0')
        self.assertEqual(proc.returncode, 1)
        self.assertIn('applies to update only', proc.stderr)

    def test_restore_state_applies_to_rollback_only_and_not_to_recover(self):
        # #127 2c decision 6: --restore-state is a rollback choice; it is refused on update and never reaches --recover.
        proc = self.run_cli('update', '--yes', '--restore-state')
        self.assertEqual(proc.returncode, 1)
        self.assertIn('--restore-state applies to rollback only', proc.stderr)
        proc = self.run_cli('rollback', '--yes', '--recover', '--restore-state')
        self.assertEqual(proc.returncode, 1)
        self.assertIn('does not apply to --recover', proc.stderr)

    def test_update_uses_no_token_and_reaches_only_fake_gh(self):
        self.run_cli('update', '--yes', '--health-seconds', '0.5', env={'GH_TOKEN': 'secret'})
        self.assertEqual(self.world.refused_calls()[0]['env'], ['GH_TOKEN'])

    def test_uninstall_agent_session_refuses_before_any_prompt(self):
        # stdin is empty: if a prompt were reached it would fail as cancelled, not as agent refusal.
        proc = self.run_cli('uninstall', '--purge', env={'AUTONOMY_OPENCODE': '/x'}, stdin='purge\n')
        self.assertEqual(proc.returncode, 1)
        self.assertIn('agent session', proc.stderr)
        self.assertNotIn('Type purge', proc.stdout + proc.stderr)
        self.assertTrue((self.world.install / 'config.json').exists())
        self.assertTrue((self.world.install / 'onboarding.py').exists())

    def test_uninstall_declined_changes_nothing(self):
        proc = self.run_cli('uninstall', stdin='n\n')
        self.assertEqual(proc.returncode, 1)
        self.assertIn('cancelled', proc.stderr)
        self.assertTrue((self.world.install / 'onboarding.py').exists())

    def test_uninstall_purge_without_typed_word_changes_nothing(self):
        proc = self.run_cli('uninstall', '--purge', '--yes', stdin='\n')
        self.assertEqual(proc.returncode, 1)
        self.assertIn('purge not confirmed', proc.stderr)
        self.assertTrue((self.world.install / 'config.json').exists())
        self.assertTrue((self.world.install / 'onboarding.py').exists())

    def test_status_is_read_only_and_reports_version(self):
        before = sorted(str(p.relative_to(self.world.install)) for p in self.world.install.rglob('*'))
        proc = self.run_cli('status')
        after = sorted(str(p.relative_to(self.world.install)) for p in self.world.install.rglob('*'))
        self.assertEqual(before, after)
        self.assertIn('version: v1.0.0', proc.stdout)
        self.assertIn('drain files: none', proc.stdout)
        self.assertIn('engram: unknown', proc.stdout)  # no health record yet: unknown, never inferred as healthy
        self.assertEqual(self.world.gh_calls(), [])

    def test_status_with_unreadable_unit_state_prints_unknown_and_does_not_raise(self):
        # NIT: a `show` that cannot be parsed (non-numeric MainPID) must not crash status. The summary says
        # unknown; the command still exits 0 and prints the summary before the systemctl status output.
        state = json.loads(self.world.sys_state.read_text())
        state['unit'] = {'MainPID': 'not-a-pid'}
        self.world.sys_state.write_text(json.dumps(state))
        proc = self.run_cli('status')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn('Traceback', proc.stderr)
        self.assertIn('service: unknown', proc.stdout)
        self.assertNotIn('service: not active', proc.stdout)
        self.assertIn('version: v1.0.0', proc.stdout)

    def test_doctor_reports_modified_program_file_and_exits_nonzero(self):
        # README.md is a data file never imported at startup. Tampering an imported module (memory.py)
        # makes onboarding.py fail at import before doctor runs, so that case is not reported here.
        (self.world.install / 'README.md').write_text('tampered\n')
        proc = self.run_cli('doctor')
        self.assertEqual(proc.returncode, 1)
        self.assertIn('FAILED: modified or missing: README.md', proc.stdout)
        self.assertEqual(self.world.gh_calls(), [])

    def test_doctor_verifies_the_managed_runtime_packages(self):
        # Doctor's own checks fail in this world (no enabled project), so only the runtime verify evidence is asserted.
        proc = self.run_cli('doctor')
        self.assertEqual(proc.returncode, 1)
        self.assertIn('managed runtime:', proc.stderr)
        self.assertIn('is not installed', proc.stderr)
        managed_runtime.install(self.world.install, self.world.asset_dir / 'v1.0.0')
        proc = self.run_cli('doctor')
        self.assertIn('verified: opencode, engram', proc.stdout)


if __name__ == '__main__':
    unittest.main()
