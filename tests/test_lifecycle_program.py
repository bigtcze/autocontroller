"""Offline tests for the program set a release declares: update installs it, rollback restores it.

Built on tests/test_lifecycle_update.World (real release archives from release_artifacts.build,
fake service and virtual clock). Nothing touches systemctl, gh, the network or real HOME.
"""
from __future__ import annotations

import json
import shutil
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import lifecycle as lc  # noqa: E402
import lifecycle_program  # noqa: E402
import lifecycle_snapshot  # noqa: E402
import release_artifacts as ra  # noqa: E402
from test_lifecycle_update import Base, git, program_state  # noqa: E402

RELEASE_LISTS = Path(ROOT / 'release_artifacts.py').read_text(encoding='utf-8')


def declare(text: str, executable=None, data=None, dirs=None) -> str:
    """Return release_artifacts.py text with its program lists replaced (other lines untouched)."""
    import re
    out = text
    for key, value in (('EXECUTABLE_PROGRAM_FILES', executable), ('DATA_PROGRAM_FILES', data),
                       ('DATA_PROGRAM_DIRS', dirs)):
        if value is None:
            continue
        pattern = re.compile(rf'^{key} = \(.*?\)$', re.M | re.S)
        out, n = pattern.subn(f'{key} = {tuple(value)!r}', out, count=1)
        assert n == 1, key
    return out


class ProgramSetTest(Base):
    """A release's own declared set drives install and removal, not this code's set."""

    def publish_v110_with(self, *, executable=None, data=None, dirs=None, extra=None):
        """Replace the v1.1.0 source with a tree whose release_artifacts.py declares a different set."""
        src = self.world.src_repo
        (src / 'release_artifacts.py').write_text(declare(RELEASE_LISTS, executable, data, dirs))
        for name, text in (extra or {}).items():
            (src / name).parent.mkdir(parents=True, exist_ok=True)
            (src / name).write_text(text)
        git(src, 'add', '-A')
        git(src, 'commit', '-q', '-m', 'declares a new set')
        commit = git(src, 'rev-parse', 'HEAD')
        # Re-publish under a new tag so the update path sees only the new set.
        self.world.commits['v1.2.0'] = commit
        self.world.gh.publish('v1.2.0', commit)

    def update_to_latest(self):
        return lc.update(self.world.install, 'example-owner/autocontroller', **self.world.update_kw(tag='v1.2.0'))

    def test_new_module_is_installed_by_update_and_removed_by_rollback(self):
        self.publish_v110_with(executable=ra.EXECUTABLE_PROGRAM_FILES + ('newmod.py',),
                               extra={'newmod.py': '# newmod\n'})
        # The release's extra file must also be in the release's own archive: already built by publish.
        self.update_to_latest()
        self.assertTrue((self.world.install / 'newmod.py').is_file())
        self.assertEqual(self.world.tag(), 'v1.2.0')
        self.rollback()
        self.assertFalse((self.world.install / 'newmod.py').exists(),
                         'a file the newer release added must be removed on rollback')

    def test_dropped_file_is_removed_by_update_and_restored_by_rollback(self):
        dropped = 'opencode-project-safe.py'
        kept = tuple(n for n in ra.EXECUTABLE_PROGRAM_FILES if n != dropped)
        self.publish_v110_with(executable=kept)
        before = (self.world.install / dropped).read_text()
        self.update_to_latest()
        self.assertFalse((self.world.install / dropped).exists(),
                         'a file the new release no longer declares must be removed')
        self.rollback()
        self.assertEqual((self.world.install / dropped).read_text(), before,
                         'the dropped file must come back exactly on rollback')

    def test_failed_health_after_rollback_removes_a_name_only_the_previous_set_declared(self):
        # v1.0.0 (kept in rollback/previous) declares opencode-project-safe.py; the release installed over it
        # (v1.2.0) does not. The rolled-back tree (v1.0.0) fails its check, so the current release is restored.
        # Only abort_swap's prune of the failed attempt's set removes that file again.
        dropped = 'opencode-project-safe.py'
        kept = tuple(n for n in ra.EXECUTABLE_PROGRAM_FILES if n != dropped)
        self.publish_v110_with(executable=kept)
        self.update_to_latest()
        install = self.world.install
        self.assertEqual(self.world.tag(), 'v1.2.0')
        self.assertFalse((install / dropped).exists())
        self.assertTrue((install / 'rollback' / 'previous' / dropped).is_file(), 'precondition: previous declares it')
        names = [*ra.EXECUTABLE_PROGRAM_FILES, *ra.DATA_PROGRAM_FILES, *ra.DATA_PROGRAM_DIRS, *ra.GENERATED_FILES,
                 dropped]
        before = program_state(install, names)
        with self.assertRaisesRegex(lc.LifecycleError, 'current release was restored'):
            self.rollback(check=lambda: self.world.tag() != 'v1.0.0')
        self.assertEqual(self.world.tag(), 'v1.2.0')
        self.assertEqual(program_state(install, names), before,
                         'the restored tree must match the current release exactly, byte for byte')
        self.assertFalse((install / dropped).exists(), 'the name only the previous set declared must be removed')
        self.assertFalse((install / 'rollback' / 'swap').exists())
        self.assertEqual(self.history()[-1]['result'], 'failed_restored')

    def test_release_that_drops_readme_and_declares_so_installs(self):
        # N3: verify_extracted used to refuse any release missing a file in THIS code's list, even when
        # the release's own list no longer declares it. The release's list is the only authority now.
        src = self.world.src_repo
        (src / 'README.md').unlink()
        self.publish_v110_with(data=tuple(n for n in ra.DATA_PROGRAM_FILES if n != 'README.md'))
        self.update_to_latest()
        self.assertEqual(self.world.tag(), 'v1.2.0')
        self.assertFalse((self.world.install / 'README.md').exists(),
                         'a file the release no longer declares must be removed by the update')

    def test_release_that_declares_a_file_it_lacks_is_still_refused(self):
        # The present check moved to program_set, not removed: a declared file missing from the tree refuses.
        self.publish_v110_with(data=ra.DATA_PROGRAM_FILES + ('missing.txt',))
        with self.assertRaisesRegex(lc.LifecycleError, 'missing program file'):
            self.update_to_latest()
        self.assertEqual(self.service.verbs, [])

    def test_snapshot_records_a_missing_program_file_as_absent_and_rollback_restores_absence(self):
        dest = self.world.install / 'rollback' / 'probe'
        (self.world.install / 'standards' / 'marker.txt').unlink()
        (self.world.install / 'README.md').unlink()
        lifecycle_snapshot.snapshot(self.world.install, dest, lifecycle_program.current_program())
        program, absent = lifecycle_snapshot.snapshot_program(dest)
        self.assertIn('README.md', absent)
        self.assertIn('standards', program['dirs'])
        self.assertFalse((dest / 'README.md').exists())

    def test_rollback_when_a_current_program_file_is_missing_still_works(self):
        # S4: a file lost from the current install must not block rollback; the snapshot records it.
        self.update()
        (self.world.install / 'README.md').unlink()
        self.rollback()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertTrue((self.world.install / 'README.md').is_file())

    def test_unsafe_declared_name_refuses_before_the_service_is_stopped(self):
        self.publish_v110_with(executable=ra.EXECUTABLE_PROGRAM_FILES + ('../escape.py',))
        with self.assertRaisesRegex(lc.LifecycleError, 'unsafe program name'):
            self.update_to_latest()
        self.assertEqual(self.service.verbs, [], 'nothing may be stopped for a refused release')
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_protected_name_declared_by_a_release_is_refused(self):
        self.publish_v110_with(data=ra.DATA_PROGRAM_FILES + ('config.json',))
        with self.assertRaisesRegex(lc.LifecycleError, 'protected name'):
            self.update_to_latest()
        self.assertEqual(self.service.verbs, [])

    def test_update_then_rollback_restores_the_release_program_json_byte_identical(self):
        # The snapshot carries the release's own PROGRAM.json unchanged, so a rolled-back install keeps the
        # file its MANIFEST.sha256 lists. Before this fix the snapshot record overwrote it.
        # v1.2.0 declares a different set, so the installed PROGRAM.json really changes on update.
        original = (self.world.install / 'PROGRAM.json').read_bytes()
        self.publish_v110_with(data=('README.md', 'config.example.json'))
        self.update_to_latest()
        updated = (self.world.install / 'PROGRAM.json').read_bytes()
        self.assertNotEqual(updated, original, 'the update must install the new release PROGRAM.json')
        self.rollback()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertEqual((self.world.install / 'PROGRAM.json').read_bytes(), original)
        self.assertEqual(lifecycle_program.manifest_problems(self.world.install), [])

    def test_rolled_back_install_keeps_program_json_and_reads_the_same_set_from_it(self):
        # After rollback the restored PROGRAM.json is present and gives the installed set. (The ast fallback
        # would give the same lists here, so this checks presence and content, not which reader ran.)
        self.update()
        self.rollback()
        self.assertTrue((self.world.install / 'PROGRAM.json').is_file())
        self.assertEqual(lc.installed_program(self.world.install)['executable'], ra.EXECUTABLE_PROGRAM_FILES)

    def test_snapshot_store_holds_the_release_program_json_and_a_snapshot_record(self):
        original = (self.world.install / 'PROGRAM.json').read_bytes()
        self.update()
        previous = self.world.install / 'rollback' / 'previous'
        self.assertEqual((previous / 'PROGRAM.json').read_bytes(), original, 'the snapshot keeps the release file as-is')
        # #127 2c-5: an update snapshot holds a state copy, so the record carries the state fields (exact key set).
        self.assertEqual(set(json.loads((previous / 'SNAPSHOT.json').read_text())),
                         {'absent', 'program', 'state_copy', 'state_created_at', 'state_db_schema'})
        self.assertTrue(json.loads((previous / 'SNAPSHOT.json').read_text())['state_copy'])
        self.assertTrue((previous / 'STATE' / 'COMPLETE').is_file())

    def test_snapshot_record_without_state_fields_reads_as_no_state_copy(self):
        # The old {'absent', 'program'} form (a snapshot from before state copies) is accepted and means no state copy.
        previous = self.world.install / 'rollback' / 'previous'
        self.update()
        doc = json.loads((previous / 'SNAPSHOT.json').read_text())
        for key in ('state_copy', 'state_created_at', 'state_db_schema'):
            doc.pop(key, None)
        shutil.rmtree(previous / 'STATE')
        (previous / 'SNAPSHOT.json').write_text(json.dumps(doc))
        self.assertFalse((previous / 'STATE').exists())
        self.assertFalse(lifecycle_snapshot.snapshot_state(previous)['state_copy'])
        program, _absent = lifecycle_snapshot.snapshot_program(previous)  # the old form still reads as a program set
        self.assertEqual(set(program), {'executable', 'data', 'dirs'})
        self.assertIn('lifecycle.py', program['executable'])

    def test_release_without_literal_lists_is_refused_at_build_so_no_release_exists(self):
        # N6: PROGRAM.json is built from the committed lists, so a commit whose release_artifacts.py does
        # not declare them as literals cannot be packaged at all. Nothing reaches update.
        src = self.world.src_repo
        (src / 'release_artifacts.py').write_text('# no lists\n')
        git(src, 'add', '-A')
        git(src, 'commit', '-q', '-m', 'no lists')
        commit = git(src, 'rev-parse', 'HEAD')
        with self.assertRaisesRegex(ra.ArtifactError, 'does not declare'):
            ra.build(src, 'v1.2.0', commit, self.world.dist)
        self.assertEqual(self.service.verbs, [])


if __name__ == '__main__':
    unittest.main()
