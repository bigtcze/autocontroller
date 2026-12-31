"""#127: the extracted release's onboarding.py recovers an interrupted update, run as a fresh process.

The route is `python3 <extracted>/onboarding.py update --recover --yes --install-root <install>`.

- The extracted release is a temp tree built from this checkout's real program files.
- The install is a temp tree in release format holding a previous release. That stand-in is this checkout's files
  without the programs the previous release did not ship, and each .py executable carries a marker line.
  It has its state, the real transition record, and a real rollback/incoming snapshot that holds a state copy.
- The update is interrupted by lifecycle_program.install_program_files with its copy stopped at each point.
- Recovery runs as a subprocess with an isolated HOME and PATH. The only fake is a systemctl that reports an inactive
  unit, so nothing starts. The program dirs tests/ and web/ are stubs, because recovery does not read them.

The v1.1.1 tag, the network and the real systemctl are not used.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import lifecycle as lc  # noqa: E402
import lifecycle_base  # noqa: E402
import lifecycle_program  # noqa: E402
import lifecycle_snapshot  # noqa: E402
import release_artifacts as ra  # noqa: E402
import state_copy as sc  # noqa: E402
import storage  # noqa: E402

OLD_TAG, NEW_TAG = 'v1.1.0', 'v1.2.0'
# Programs the previous release did not ship. The new onboarding.py imports agent_roles at startup.
NEW_ONLY_FILES = ('agent_roles.py', 'omo_config.py', 'managed_mcp.py', 'ast_grep_tools.py')
# A directory the previous release did not ship: the new release's program dirs carry it, the old set does not.
NEW_ONLY_DIR = 'newdir'
NEW_ONLY = (*NEW_ONLY_FILES, NEW_ONLY_DIR)
OLD_MARK = b'\n# previous release (test stand-in)\n'
# (label, the last file the copy finishes before the process dies). dco.py is the program file copied just
# before onboarding.py. PROGRAM.json is the generated file copied before BUNDLE.json, and the link is created after
# the copy, so the point after PROGRAM.json has no runtime link yet.
POINTS = (
    ('before onboarding.py', 'dco.py'),
    ('just after onboarding.py', 'onboarding.py'),
    ('just after lifecycle.py', 'lifecycle.py'),
    ('after management.py, before runtime.lock.json', 'management.py'),
    ('just after VERSION', 'VERSION'),
    ('after PROGRAM.json, before the runtime link', 'PROGRAM.json'),
    # The directories are copied last, each staged and renamed into place, so the new-only directory is a leftover here.
    ('after the new-only directory is in place', NEW_ONLY_DIR),
)
# A user unit dir is $HOME/.config/systemd/user (unit_and_bin_dirs). Like systemd, `stop` on a unit that has no unit
# file fails with exit 5, and `show` on it reports inactive with exit 0. The runtime unit exists only once its link does.
FAKE_SYSTEMCTL = """#!/bin/sh
UNIT_DIR="$HOME/.config/systemd/user"
UNIT=""
for arg in "$@"; do UNIT="$arg"; done
case "$UNIT" in
  autocontroller-runtime.service)
    if [ ! -e "$UNIT_DIR/$UNIT" ]; then
      case "$*" in
        *" show "*) printf 'ActiveState=inactive\\nSubState=dead\\nMainPID=0\\nNRestarts=0\\n' ;;
        *" stop "*) echo "Failed to stop $UNIT: Unit $UNIT not loaded." >&2; exit 5 ;;
      esac
    fi
    ;;
esac
case "$*" in
  *" show "*) printf 'ActiveState=inactive\\nSubState=dead\\nMainPID=0\\nNRestarts=0\\n' ;;
esac
exit 0
"""


class Interrupted(BaseException):
    """A simulated process death: not an Exception, so no cleanup runs."""


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree_digest(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): _sha(p) for p in sorted(root.rglob('*')) if p.is_file()}


def _write_release(root: Path, tag: str, program: dict, body) -> None:
    """A release tree: program files from body(name), stub program dirs, and VERSION, PROGRAM.json and MANIFEST.sha256
    from release_artifacts' own helpers. The manifest covers every other file in the tree."""
    root.mkdir(parents=True)
    for name in (*program['executable'], *program['data']):
        dest = root / name
        dest.write_bytes(body(name))
        dest.chmod(0o700 if name in program['executable'] else 0o600)
    for name in program['dirs']:
        (root / name).mkdir()
        (root / name / 'marker.txt').write_text(f'{name} {tag}\n', encoding='utf-8')
    (root / 'VERSION').write_text(json.dumps({'commit': 'c' * 40, 'tag': tag}, sort_keys=True) + '\n', encoding='utf-8')
    (root / 'PROGRAM.json').write_bytes(ra.program_json({
        'EXECUTABLE_PROGRAM_FILES': program['executable'], 'DATA_PROGRAM_FILES': program['data'],
        'DATA_PROGRAM_DIRS': program['dirs']}))
    files = {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob('*')) if p.is_file()}
    (root / 'MANIFEST.sha256').write_bytes(ra._manifest_text(files))


def _new_bytes(name: str) -> bytes:
    return (ROOT / name).read_bytes()


def _old_bytes(name: str) -> bytes:
    return _new_bytes(name) + OLD_MARK if name.endswith('.py') else _new_bytes(name)


class RouteCase:
    """One temp install and one extracted release, built from real files, before an interrupted update."""

    def __init__(self, tmp: Path):
        # The new release is the checkout's real program set plus one directory the old release did not ship.
        real = lifecycle_program.current_program()
        self.new = {'executable': real['executable'], 'data': real['data'], 'dirs': (*real['dirs'], NEW_ONLY_DIR)}
        self.old = {'executable': tuple(n for n in self.new['executable'] if n not in NEW_ONLY),
                    'data': self.new['data'], 'dirs': tuple(d for d in self.new['dirs'] if d != NEW_ONLY_DIR)}
        self.extracted = tmp / 'extracted' / f'autocontroller-{NEW_TAG}'
        self.install = tmp / 'install'
        self.bin = tmp / 'bin'
        self.home = tmp / 'home'
        _write_release(self.extracted, NEW_TAG, self.new, _new_bytes)
        self.extracted_before = _tree_digest(self.extracted)
        _write_release(self.install, OLD_TAG, self.old, _old_bytes)
        names = (*self.old['executable'], *self.old['data'], *ra.GENERATED_FILES)
        self.old_sha = {n: _sha(self.install / n) for n in names if (self.install / n).is_file()}
        # An operator file in a directory neither program set names: recovery must not touch it.
        self.bystander_file = self.install / 'bystander' / 'operator-note.txt'
        self.bystander_file.parent.mkdir(mode=0o700)
        self.bystander_file.write_text('kept by the operator\n', encoding='utf-8')
        self._add_state_and_record()
        self.bin.mkdir(mode=0o700)
        self.home.mkdir(mode=0o700)
        (self.bin / 'systemctl').write_text(FAKE_SYSTEMCTL, encoding='utf-8')
        (self.bin / 'systemctl').chmod(0o700)

    def _add_state_and_record(self):
        state = self.install / 'state'
        state.mkdir(mode=0o700)
        storage.create_database(state / storage.DB_NAME, origin='fresh')
        # No enabled project: the health check then compiles the installed programs, as an install with no projects does.
        (self.install / 'config.json').write_text('{"projects": []}\n', encoding='utf-8')
        (state / 'marker.json').write_text('{"before": true}\n', encoding='utf-8')
        # The snapshot an update takes before it stops: program files, and a state copy holding the database.
        lifecycle_snapshot.snapshot(self.install, self.install / storage.ROLLBACK_INCOMING, lc.installed_program(self.install),
                    state_entries=sc.plan(self.install))
        (state / 'marker.json').write_text('{"half_written": true}\n', encoding='utf-8')  # state changed since
        record = self.install / storage.TRANSITION_RECORD
        record.parent.mkdir(mode=0o700, exist_ok=True)
        # The record as _transition writes it, including the incoming program set (#127).
        record.write_text(json.dumps({'id': 'route', 'action': 'update', 'from': OLD_TAG, 'to': NEW_TAG,
                                      'service_active': False, 'phase': 'staged', 'created_at': 1, 'links': [],
                                      'programs': {k: list(self.new[k]) for k in ('executable', 'data', 'dirs')}}),
                          encoding='utf-8')

    def interrupt(self, stop_after):
        """The real install_program_files, killed just after the named file or directory is installed.

        Files go through lifecycle's _copy; directories are staged and renamed into place with os.replace. The order
        comes from lifecycle itself.
        """
        real_copy = lifecycle_base._copy
        real_replace = os.replace

        def copy(source, dest, mode):
            real_copy(source, dest, mode)
            if Path(dest).name == stop_after:
                raise Interrupted(f'killed just after {stop_after}')

        def replace(src, dst, *a, **kw):
            real_replace(src, dst, *a, **kw)
            if Path(dst).name == stop_after:
                raise Interrupted(f'killed just after {stop_after}')

        with mock.patch.object(lifecycle_base, '_copy', side_effect=copy), mock.patch.object(os, 'replace', side_effect=replace):
            try:
                lifecycle_program.install_program_files(self.extracted, self.install, self.new)
            except Interrupted:
                return
        raise AssertionError('the simulated death did not interrupt the copy')

    def env(self):
        return {'PATH': f'{self.bin}{os.pathsep}/usr/bin{os.pathsep}/bin', 'HOME': str(self.home),
                'LANG': 'C.UTF-8', 'PYTHONDONTWRITEBYTECODE': '1'}

    def run_onboarding(self, script: Path, cwd: Path):
        return subprocess.run([sys.executable, '-B', str(script), 'update', '--recover', '--yes',
                               '--install-root', str(self.install)],
                              cwd=str(cwd), env=self.env(), capture_output=True, text=True, timeout=300, check=False)


class RealTreeRouteTest(unittest.TestCase):
    def assert_mixed(self, case: RouteCase, stop_after):
        """The interrupted install holds exactly the files copied before the stop, from both releases."""
        order = [*case.new['executable'], *case.new['data'], *ra.GENERATED_FILES, *case.new['dirs']]
        copied = set(order[:order.index(stop_after) + 1])
        for name in order:
            path = case.install / name
            if name in copied and name in case.new['dirs']:
                # A directory is staged and renamed in place: the copied one matches the new release's tree.
                self.assertEqual(_tree_digest(path), _tree_digest(case.extracted / name), f'{name} should be the new dir')
            elif name in copied and (case.extracted / name).is_file():
                self.assertEqual(_sha(path), _sha(case.extracted / name), f'{name} should be the new file')
            elif name in copied:
                # A generated file the new release does not ship (BUNDLE.json) is removed by install_program_files.
                self.assertFalse(path.exists(), f'{name} is not in the new release, so it should be removed')
            elif name in case.old_sha:
                self.assertEqual(_sha(path), case.old_sha[name], f'{name} should still be the previous file')
            elif name in case.new['dirs'] and name in case.old['dirs']:
                self.assertTrue(path.is_dir(), f'{name} should still be the previous dir')
            else:
                self.assertFalse(path.exists(), f'{name} should not exist yet')

    def assert_restored(self, case: RouteCase, proc: subprocess.CompletedProcess):
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for name, digest in case.old_sha.items():
            self.assertEqual(_sha(case.install / name), digest, f'{name} is not the previous release')
        # Every name the new release adds, and no other, is gone: the leftovers of either set are checked by name.
        new_only = set(lifecycle_program.program_names(case.new)) - set(lifecycle_program.program_names(case.old))
        self.assertEqual(new_only, set(NEW_ONLY), 'the fixture adds exactly the new-only names it is meant to')
        for name in sorted(new_only):
            self.assertFalse((case.install / name).exists(), f'{name} was copied by the update and not removed')
        self.assertEqual(_tree_digest(case.install / 'bystander'), {'operator-note.txt': _sha(case.bystander_file)},
                         'an operator file outside both program sets survived recovery')
        self.assertEqual(json.loads((case.install / 'VERSION').read_text(encoding='utf-8'))['tag'], OLD_TAG)
        self.assertEqual((case.install / 'state' / 'marker.json').read_text(encoding='utf-8'),
                         '{"before": true}\n', 'the state copy is put back')
        self.assertFalse((case.install / storage.TRANSITION_RECORD).exists())
        self.assertFalse((case.install / storage.ROLLBACK_INCOMING).exists())
        self.assertIsNone(storage.transition_pending(case.install))
        self.assertEqual(lifecycle_program.manifest_problems(case.install), [])
        self.assertEqual(_tree_digest(case.extracted), case.extracted_before, 'the extracted release changed')

    def test_the_extracted_release_recovers_each_interrupt_point_as_a_fresh_process(self):
        for label, stop_after in POINTS:
            with self.subTest(point=label), tempfile.TemporaryDirectory(prefix='route-real-') as tmp:
                case = RouteCase(Path(tmp))
                case.interrupt(stop_after)
                self.assert_mixed(case, stop_after)
                self.assertTrue((case.install / storage.TRANSITION_RECORD).exists())
                self.assertTrue((case.install / storage.ROLLBACK_INCOMING).exists())
                if label == 'just after onboarding.py':
                    # The reason the route exists: the new onboarding.py imports agent_roles at startup, and this
                    # install does not have it yet, so the installed command cannot start to recover.
                    proc = case.run_onboarding(case.install / 'onboarding.py', case.install)
                    self.assertNotEqual(proc.returncode, 0, 'the mixed install\'s onboarding.py started')
                    self.assertIn('agent_roles', proc.stderr)
                    self.assertTrue((case.install / storage.TRANSITION_RECORD).exists(), 'the failed start changed nothing')
                proc = case.run_onboarding(case.extracted / 'onboarding.py', case.extracted)
                self.assert_restored(case, proc)


if __name__ == '__main__':
    unittest.main()
