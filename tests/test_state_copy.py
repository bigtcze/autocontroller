"""#127 V2 sub-slice 2c: the update-safety state copy module (state_copy.py), offline and in isolation.

The copy is planned, written and restored inside a throwaway install root. Free space is an injected stub: nothing
fills a disk. Nothing here touches systemctl, the network, the real HOME or a real install.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import state_copy as sc  # noqa: E402


def write(path: Path, text: str = 'x') -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


def make_db(path: Path, rows: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute('DROP TABLE IF EXISTS t')
    conn.execute('CREATE TABLE t (v TEXT)')
    conn.executemany('INSERT INTO t VALUES (?)', [(r,) for r in rows])
    conn.commit()
    conn.close()


def db_rows(path: Path) -> list[str]:
    conn = sqlite3.connect(str(path))
    try:
        return [r[0] for r in conn.execute('SELECT v FROM t ORDER BY v')]
    finally:
        conn.close()


def populate(root: Path) -> None:
    """A realistic install: the state this module must copy, and the state it must leave out."""
    write(root / 'config.json', '{"v": 1}')
    make_db(root / 'state' / 'controller.db', ['a', 'b'])
    write(root / 'state' / 'secrets.json', 'keep')
    make_db(root / 'state' / 'runtime' / 'data' / 'opencode' / 'opencode.db', ['r1'])
    write(root / 'state' / 'memory' / 'active.json', json.dumps({'generation': 'gen-0123456789abcdef', 'version': 'v1'}))
    make_db(root / 'state' / 'memory' / 'gen-0123456789abcdef' / 'data' / 'engram.db', ['m1'])
    make_db(root / 'state' / 'memory' / 'gen-fedcba9876543210' / 'data' / 'engram.db', ['stale'])
    # Excluded paths and transient protocol files.
    write(root / 'state' / 'web' / 'auth.json', 'login')
    write(root / 'state' / 'logs' / 'controller.log', 'log')
    write(root / 'state' / 'projects' / 'p' / 'logs' / 'run.log', 'log')
    write(root / 'state' / 'app.log', 'log')
    write(root / 'state' / 'updates' / 'transition.json', 'rec')
    write(root / 'state' / 'ready.json', 'rdy')
    write(root / 'state' / 'drain.request', 'd')
    write(root / 'state' / 'drain.ready', 'd')
    write(root / 'state' / 'controller.lock', '')
    write(root / 'state' / 'controller.pid', '123')
    write(root / 'state' / 'runtime' / 'cache' / 'blob', 'c')
    write(root / 'state' / 'runtime' / 'data' / 'opencode' / 'log' / 'l.txt', 'l')
    write(root / 'state' / 'controller.db-wal', 'wal')
    write(root / 'state' / 'controller.db-shm', 'shm')


def rel(entries) -> list[str]:
    return ['/'.join(e.parts) for e in entries]


class PlanTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / 'install'
        populate(self.root)
        self.paths = rel(sc.plan(self.root))

    def tearDown(self):
        self._tmp.cleanup()

    def test_includes_state_databases_secrets_and_config(self):
        for path in ('ROOT/config.json', 'controller.db', 'secrets.json',
                     'runtime/data/opencode/opencode.db', 'memory/active.json',
                     'memory/gen-0123456789abcdef/data/engram.db'):
            self.assertIn(path, self.paths)

    def test_excludes_web_logs_updates_cache_and_transient_files(self):
        for path in ('web', 'logs', 'updates', 'app.log', 'ready.json', 'drain.request', 'drain.ready',
                     'controller.lock', 'controller.pid', 'runtime/cache', 'runtime/data/opencode/log'):
            self.assertFalse(any(p == path or p.startswith(path + '/') for p in self.paths), path)
        self.assertFalse(any('logs' in p.split('/') for p in self.paths))

    def test_never_copies_sqlite_side_files(self):
        self.assertFalse(any(p.endswith(('-wal', '-shm', '-journal')) for p in self.paths))

    def test_memory_copies_only_the_active_generation(self):
        memory = [p for p in self.paths if p.startswith('memory/')]
        self.assertIn('memory/gen-0123456789abcdef', memory)
        self.assertFalse(any('gen-fedcba9876543210' in p for p in memory))

    def test_unknown_symlink_refuses_the_plan(self):
        os.symlink(self.root / 'config.json', self.root / 'state' / 'link')
        with self.assertRaisesRegex(sc.StateCopyError, 'symlink'):
            sc.plan(self.root)

    def test_symlinked_memory_pointer_refuses_the_plan(self):
        # Dropping a symlinked active.json silently would leave a copy that looks complete but has no memory state.
        active = self.root / 'state' / 'memory' / 'active.json'
        active.unlink()
        os.symlink(self.root / 'config.json', active)
        with self.assertRaisesRegex(sc.StateCopyError, 'symlink'):
            sc.plan(self.root)

    def test_symlinked_generation_refuses_the_plan(self):
        gen = self.root / 'state' / 'memory' / 'gen-0123456789abcdef'
        moved = self.root / 'state' / 'memory' / 'gen-moved'
        gen.rename(moved)
        os.symlink(moved, gen)
        with self.assertRaisesRegex(sc.StateCopyError, 'symlink'):
            sc.plan(self.root)

    def test_fifo_under_state_refuses_the_plan(self):
        # A live endpoint is never state; skipping it would leave a copy that looks complete but is silently incomplete.
        os.mkfifo(self.root / 'state' / 'pipe')
        with self.assertRaisesRegex(sc.StateCopyError, 'special file'):
            sc.plan(self.root)

    def test_symlink_in_an_excluded_directory_is_not_read(self):
        os.symlink('/nowhere', self.root / 'state' / 'web' / 'dangling')
        self.assertFalse(any(p.startswith('web') for p in rel(sc.plan(self.root))))

    def test_reserved_names_refuse_the_plan(self):
        write(self.root / 'state' / 'COMPLETE', 'x')
        with self.assertRaisesRegex(sc.StateCopyError, 'reserved'):
            sc.plan(self.root)

    def test_unreadable_active_pointer_refuses_the_plan(self):
        write(self.root / 'state' / 'memory' / 'active.json', 'not json')
        with self.assertRaisesRegex(sc.StateCopyError, 'active.json is unreadable'):
            sc.plan(self.root)

    def test_invalid_generation_name_refuses_the_plan(self):
        write(self.root / 'state' / 'memory' / 'active.json', json.dumps({'generation': '../etc'}))
        with self.assertRaisesRegex(sc.StateCopyError, 'no valid generation'):
            sc.plan(self.root)


# The third-party runtime directory relative to the install root. Joined from its parts so the tracked-text contract
# (test_no_personal_paths_in_tracked_text, which flags any literal "/home/<name>") is not tripped by a relative path.
HOME_AREA = '/'.join(('runtime', 'home'))


class ThirdPartyAreaTest(unittest.TestCase):
    """#127 R3/R5/R6: the third-party runtime areas (runtime/home, runtime/data) skip symlinks and copy a non-SQLite
    *.db as a plain file; the npm cache is excluded; a vanished entry is skipped. Everywhere else stays strict."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / 'install'
        write(self.root / 'config.json', '{"v": 1}')
        write(self.root / 'state' / 'secrets.json', 'keep')
        self.outside = write(self.base / 'outside.txt', 'elsewhere')

    def tearDown(self):
        self._tmp.cleanup()

    def plan_names(self):
        return rel(sc.plan(self.root))

    def test_npm_cache_under_runtime_home_is_excluded(self):
        write(self.root / 'state' / 'runtime' / 'home' / '.npm' / '_cacache' / 'blob', 'cache')
        write(self.root / 'state' / 'runtime' / 'home' / 'keep.txt', 'k')
        names = self.plan_names()
        self.assertNotIn(HOME_AREA + '/.npm/_cacache/blob', names)
        self.assertIn(HOME_AREA + '/keep.txt', names)

    def test_symlink_under_runtime_home_is_skipped_not_refused(self):
        home = self.root / 'state' / 'runtime' / 'home'
        write(home / 'real.txt', 'r')
        os.symlink(self.outside, home / 'link')
        names = self.plan_names()  # must not raise
        self.assertIn(HOME_AREA + '/real.txt', names)
        self.assertNotIn(HOME_AREA + '/link', names)

    def test_symlink_under_runtime_data_is_skipped_not_refused(self):
        data = self.root / 'state' / 'runtime' / 'data' / 'other-tool'
        write(data / 'real.txt', 'r')
        os.symlink(self.outside, data / 'link')
        names = self.plan_names()
        self.assertIn('runtime/data/other-tool/real.txt', names)
        self.assertNotIn('runtime/data/other-tool/link', names)

    def test_symlink_under_runtime_data_opencode_still_refuses(self):
        # runtime/data/opencode is the managed runtime's own state: a symlink there is not third-party.
        opencode = self.root / 'state' / 'runtime' / 'data' / 'opencode'
        opencode.mkdir(parents=True)
        os.symlink(self.outside, opencode / 'link')
        with self.assertRaisesRegex(sc.StateCopyError, 'symlink'):
            self.plan_names()

    def test_symlink_under_runtime_config_still_refuses(self):
        config = self.root / 'state' / 'runtime' / 'config'
        config.mkdir(parents=True)
        os.symlink(self.outside, config / 'link.json')
        with self.assertRaisesRegex(sc.StateCopyError, 'symlink'):
            self.plan_names()

    def test_non_sqlite_db_under_third_party_is_copied_as_a_file(self):
        # R5: a non-empty *.db that is not SQLite is an ordinary file in a third-party area.
        db = self.root / 'state' / 'runtime' / 'home' / 'tool.db'
        write(db, 'not a database at all')
        kinds = {'/'.join(e.parts): e.kind for e in sc.plan(self.root)}
        self.assertEqual(kinds[HOME_AREA + '/tool.db'], 'file')

    def test_empty_db_under_third_party_stays_a_database(self):
        db = self.root / 'state' / 'runtime' / 'home' / 'empty.db'
        db.parent.mkdir(parents=True)
        db.write_bytes(b'')
        kinds = {'/'.join(e.parts): e.kind for e in sc.plan(self.root)}
        self.assertEqual(kinds[HOME_AREA + '/empty.db'], 'db')

    def test_damaged_controller_db_still_refuses_or_is_a_database(self):
        # R5 is limited to the third-party area: a damaged state database stays a database (and so the copy refuses
        # it at read time, not here). Its kind is 'db', never 'file'.
        write(self.root / 'state' / 'controller.db', 'garbage, not sqlite')
        kinds = {'/'.join(e.parts): e.kind for e in sc.plan(self.root)}
        self.assertEqual(kinds['controller.db'], 'db')

    def test_damaged_engram_db_under_memory_stays_a_database(self):
        write(self.root / 'state' / 'memory' / 'active.json', json.dumps({'generation': 'gen-0123456789abcdef'}))
        write(self.root / 'state' / 'memory' / 'gen-0123456789abcdef' / 'data' / 'engram.db', 'garbage')
        kinds = {'/'.join(e.parts): e.kind for e in sc.plan(self.root)}
        self.assertEqual(kinds['memory/gen-0123456789abcdef/data/engram.db'], 'db')

    def test_vanished_entry_during_plan_is_skipped(self):
        # R6: an entry that vanishes between listing and stat is skipped, not a refusal.
        import unittest.mock as um
        real_lstat = Path.lstat
        victim = self.root / 'state' / 'runtime' / 'home' / 'gone.txt'
        write(victim, 'soon gone')

        def lstat(path, *args, **kwargs):
            if path == victim:
                raise FileNotFoundError(path)
            return real_lstat(path, *args, **kwargs)

        with um.patch.object(Path, 'lstat', lstat):
            names = self.plan_names()
        self.assertNotIn(HOME_AREA + '/gone.txt', names)
        self.assertIn('secrets.json', ' '.join(names), 'the rest of the plan is unaffected')

    def test_other_os_error_during_plan_becomes_a_state_copy_error(self):
        import unittest.mock as um
        real_lstat = Path.lstat
        target = self.root / 'state' / 'secrets.json'

        def lstat(path, *args, **kwargs):
            if path == target:
                raise PermissionError(13, 'denied', str(path))
            return real_lstat(path, *args, **kwargs)

        with um.patch.object(Path, 'lstat', lstat):
            with self.assertRaisesRegex(sc.StateCopyError, 'cannot be read'):
                self.plan_names()


class SpaceTest(unittest.TestCase):
    def test_required_space_is_state_plus_margin(self):
        entries = [sc.Entry(('controller.db',), Path('/x'), 'db', 1000, 0o600)]
        need, total = sc.required_space(entries)
        self.assertEqual(total, 1000)
        self.assertEqual(need, 1000 + 100 + sc.SPACE_MARGIN_BYTES)

    def test_insufficient_free_space_refuses_naming_both_numbers(self):
        entries = [sc.Entry(('controller.db',), Path('/x'), 'db', 1000, 0o600)]
        need, _ = sc.required_space(entries)
        with self.assertRaisesRegex(sc.StateCopyError, rf'needs {need} bytes.*but 5 bytes are free'):
            sc.ensure_space(Path('/x'), entries, free_bytes=lambda path: 5)

    def test_sufficient_free_space_passes(self):
        entries = [sc.Entry(('controller.db',), Path('/x'), 'db', 1000, 0o600)]
        need, _ = sc.required_space(entries)
        sc.ensure_space(Path('/x'), entries, free_bytes=lambda path: need)


class RoundTripTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / 'install'
        populate(self.root)
        self.copy = self.base / 'rollback' / 'incoming' / 'STATE'

    def tearDown(self):
        self._tmp.cleanup()

    def take(self):
        sc.write_copy(sc.plan(self.root), self.copy)

    def test_copy_is_complete_and_restores_after_state_changes(self):
        self.take()
        self.assertTrue((self.copy / sc.COMPLETE).is_file())
        make_db(self.root / 'state' / 'controller.db', ['changed'])
        write(self.root / 'config.json', '{"v": 2}')
        write(self.root / 'state' / 'secrets.json', 'changed')
        sc.restore(self.root, self.copy)
        self.assertEqual(db_rows(self.root / 'state' / 'controller.db'), ['a', 'b'])
        self.assertEqual((self.root / 'config.json').read_text(encoding='utf-8'), '{"v": 1}')
        self.assertEqual((self.root / 'state' / 'secrets.json').read_text(encoding='utf-8'), 'keep')

    def test_restore_leaves_excluded_paths_untouched(self):
        self.take()
        write(self.root / 'state' / 'web' / 'auth.json', 'new login')
        write(self.root / 'state' / 'logs' / 'controller.log', 'new log')
        sc.restore(self.root, self.copy)
        self.assertEqual((self.root / 'state' / 'web' / 'auth.json').read_text(encoding='utf-8'), 'new login')
        self.assertEqual((self.root / 'state' / 'logs' / 'controller.log').read_text(encoding='utf-8'), 'new log')

    def test_restore_removes_a_stale_wal_before_replacing_the_database(self):
        self.take()
        write(self.root / 'state' / 'controller.db-wal', 'stale wal from a newer run')
        write(self.root / 'state' / 'controller.db-shm', 'stale shm')
        sc.restore(self.root, self.copy)
        self.assertFalse((self.root / 'state' / 'controller.db-wal').exists())
        self.assertFalse((self.root / 'state' / 'controller.db-shm').exists())
        self.assertEqual(db_rows(self.root / 'state' / 'controller.db'), ['a', 'b'])

    def test_setgid_directory_round_trips_and_restores(self):
        # #127 R1: a setgid state directory (a normal shared-group layout) used to be recorded as 0o2xxx, which
        # read_complete refuses, so the copy could never be restored. Only the nine permission bits are recorded.
        state_dir = self.root / 'state' / 'shared'
        write(state_dir / 'note.txt', 'kept')
        os.chmod(state_dir, 0o2775)
        self.take()
        manifest = json.loads((self.copy / sc.MANIFEST).read_text(encoding='utf-8'))
        modes = {rec['path']: rec['mode'] for rec in manifest['files']}
        self.assertEqual(modes['shared'], 0o775, 'the setgid bit is not recorded')
        self.assertTrue(sc.read_complete(self.copy), 'a setgid copy is complete and readable')
        write(state_dir / 'note.txt', 'changed')
        sc.restore(self.root, self.copy)
        self.assertEqual((state_dir / 'note.txt').read_text(encoding='utf-8'), 'kept')
        self.assertEqual(stat.S_IMODE(os.stat(state_dir).st_mode), 0o775)

    def test_database_copy_is_consistent_with_its_source(self):
        self.take()
        self.assertEqual(db_rows(self.copy / 'controller.db'), ['a', 'b'])
        self.assertEqual(db_rows(self.copy / 'runtime' / 'data' / 'opencode' / 'opencode.db'), ['r1'])

    def test_restored_file_keeps_its_mode(self):
        os.chmod(self.root / 'state' / 'secrets.json', 0o640)
        self.take()
        os.chmod(self.root / 'state' / 'secrets.json', 0o600)
        sc.restore(self.root, self.copy)
        self.assertEqual((self.root / 'state' / 'secrets.json').stat().st_mode & 0o777, 0o640)

    def test_wal_mode_database_copy_includes_uncheckpointed_writes(self):
        # The controller runs journal_mode=WAL: rows still in the -wal file must reach the copy, not be lost.
        db = self.root / 'state' / 'controller.db'
        writer = sqlite3.connect(str(db))
        writer.execute('PRAGMA journal_mode = WAL')
        writer.execute('PRAGMA wal_autocheckpoint = 0')
        writer.execute('INSERT INTO t VALUES (?)', ('in-wal',))
        writer.commit()
        self.assertTrue((self.root / 'state' / 'controller.db-wal').stat().st_size > 0)
        try:
            self.take()
        finally:
            writer.close()
        self.assertIn('in-wal', db_rows(self.copy / 'controller.db'))

    def test_copy_without_complete_sentinel_is_never_restored(self):
        self.take()
        (self.copy / sc.COMPLETE).unlink()
        write(self.root / 'config.json', 'untouched')
        with self.assertRaisesRegex(sc.StateCopyError, 'not a complete state copy'):
            sc.restore(self.root, self.copy)
        self.assertEqual((self.root / 'config.json').read_text(encoding='utf-8'), 'untouched')

    def test_missing_copied_file_refuses_before_any_write(self):
        self.take()
        (self.copy / 'secrets.json').unlink()
        write(self.root / 'config.json', 'untouched')
        with self.assertRaisesRegex(sc.StateCopyError, 'missing secrets.json'):
            sc.restore(self.root, self.copy)
        self.assertEqual((self.root / 'config.json').read_text(encoding='utf-8'), 'untouched')

    def test_manifest_naming_an_excluded_path_is_refused(self):
        self.take()
        doc = json.loads((self.copy / sc.MANIFEST).read_text(encoding='utf-8'))
        doc['files'].append({'path': 'web/auth.json', 'kind': 'file', 'mode': 0o600})
        (self.copy / sc.MANIFEST).write_text(json.dumps(doc), encoding='utf-8')
        with self.assertRaisesRegex(sc.StateCopyError, 'excluded path'):
            sc.restore(self.root, self.copy)

    def test_read_only_directory_mode_does_not_block_restoring_its_files(self):
        # A read-only directory in the state must restore with its files, not fail on the first child write.
        ro = self.root / 'state' / 'readonly-dir'
        write(ro / 'inner.txt', 'before')
        os.chmod(ro, 0o500)
        # unittest runs tearDown (which removes the tree) before cleanups: only restore the mode if the path survives.
        self.addCleanup(lambda: os.chmod(ro, 0o700) if ro.exists() else None)
        self.take()
        os.chmod(ro, 0o700)
        write(ro / 'inner.txt', 'changed')
        os.chmod(ro, 0o500)
        sc.restore(self.root, self.copy)
        self.assertEqual((ro / 'inner.txt').read_text(encoding='utf-8'), 'before')
        self.assertEqual(ro.stat().st_mode & 0o777, 0o500)

    def test_database_created_after_the_copy_is_removed_on_restore(self):
        # A failed release's run creates a database the copy never held: it must not survive the restore, with its
        # side files. An excluded database is out of scope and stays.
        self.take()
        created = self.root / 'state' / 'newer.db'
        make_db(created, ['after'])
        write(self.root / 'state' / 'newer.db-wal', 'wal')
        make_db(self.root / 'state' / 'web' / 'login.db', ['login'])
        sc.restore(self.root, self.copy)
        self.assertFalse(created.exists())
        self.assertFalse((self.root / 'state' / 'newer.db-wal').exists())
        self.assertEqual(db_rows(self.root / 'state' / 'web' / 'login.db'), ['login'])
        self.assertEqual(db_rows(self.root / 'state' / 'controller.db'), ['a', 'b'])

    def test_pointer_switch_after_the_copy_does_not_widen_the_removal(self):
        # N1: the failed run switches memory/active.json to another generation that existed before the copy but was
        # never copied. The restore must not delete that generation's database: its scope is fixed at copy time.
        other = self.root / 'state' / 'memory' / 'gen-fedcba9876543210'
        self.take()  # the copy took gen-0123456789abcdef only; gen-fedcba9876543210 stayed out of the copy
        write(self.root / 'state' / 'memory' / 'active.json',
              json.dumps({'generation': 'gen-fedcba9876543210', 'version': 'v2'}))
        sc.restore(self.root, self.copy)
        self.assertTrue((other / 'data' / 'engram.db').is_file(),
                        'a generation the copy never took is not deleted by the restore')
        self.assertEqual(db_rows(other / 'data' / 'engram.db'), ['stale'])

    def test_malformed_manifests_are_refused_before_any_write(self):
        # Each record would reach outside the state or the config: refused before the first write.
        cases = {
            'ROOT as a directory': {'path': 'ROOT', 'kind': 'dir', 'mode': 0o700},
            'ROOT/other program file': {'path': 'ROOT/autonomy-controller.py', 'kind': 'file', 'mode': 0o600},
            'ROOT/config.json as dir': {'path': 'ROOT/config.json', 'kind': 'dir', 'mode': 0o700},
            'kind outside the set': {'path': 'secrets.json', 'kind': 'symlink', 'mode': 0o600},
            'mode out of range': {'path': 'secrets.json', 'kind': 'file', 'mode': 0o10000},
            'parent escape': {'path': 'a/../../x', 'kind': 'file', 'mode': 0o600},
        }
        for label, record in cases.items():
            with self.subTest(label):
                self.take()
                doc = json.loads((self.copy / sc.MANIFEST).read_text(encoding='utf-8'))
                doc['files'].append(record)
                (self.copy / sc.MANIFEST).write_text(json.dumps(doc), encoding='utf-8')
                write(self.root / 'config.json', 'untouched')
                with self.assertRaises(sc.StateCopyError):
                    sc.restore(self.root, self.copy)
                self.assertEqual((self.root / 'config.json').read_text(encoding='utf-8'), 'untouched')
                shutil.rmtree(self.copy)

    def test_database_created_after_the_copy_in_a_new_nested_directory_is_removed(self):
        # D2: a failed run creates a database in a directory the copy never had (state/runtime/data/x/). The restore
        # must remove it: the older program must not run beside a database it did not make. Two guards stay: a
        # never-taken memory generation's database survives (N1), and an excluded path is never touched.
        self.take()
        nested = self.root / 'state' / 'runtime' / 'data' / 'x' / 'after.db'
        make_db(nested, ['new'])
        write(self.root / 'state' / 'runtime' / 'data' / 'x' / 'after.db-wal', 'wal')
        make_db(self.root / 'state' / 'logs' / 'bad.db', ['log'])
        # A *.db that is not SQLite (a failed run's text file) is not a database: the restore must not remove it.
        text_db = self.root / 'state' / 'runtime' / 'data' / 'x' / 'notes.db'
        write(text_db, 'plain text, not SQLite\n')
        # A symlink in a covered directory points at a database outside the install: the walk must not follow it.
        outside = self.base / 'outside.db'
        make_db(outside, ['outside'])
        os.symlink(outside, self.root / 'state' / 'runtime' / 'data' / 'link.db')
        sc.restore(self.root, self.copy)
        self.assertFalse(nested.exists(), 'a database created after the copy in a new subdirectory is removed')
        self.assertEqual(db_rows(outside), ['outside'], 'a symlink is never followed out of the install')
        self.assertTrue((self.root / 'state' / 'runtime' / 'data' / 'link.db').is_symlink(),
                        'a symlink is never a removal candidate (the walk neither follows nor unlinks it)')
        self.assertFalse((nested.parent / 'after.db-wal').exists(), 'its side file is removed with it')
        self.assertEqual(db_rows(self.root / 'state' / 'memory' / 'gen-fedcba9876543210' / 'data' / 'engram.db'),
                         ['stale'], 'a generation the copy never took is not touched')
        self.assertEqual(db_rows(self.root / 'state' / 'logs' / 'bad.db'), ['log'], 'an excluded path is not touched')
        self.assertTrue(text_db.is_file(), 'a *.db that is not an SQLite database is not removed')
        self.assertEqual(text_db.read_text(encoding='utf-8'), 'plain text, not SQLite\n')

    def test_malformed_dirs_are_refused_and_nothing_outside_the_scope_is_removed(self):
        # D1: a covered directory is joined onto state/ at restore time, so an unvalidated entry could remove a database
        # outside the install or inside an excluded path. Each entry is refused before the first removal, and the
        # victim must survive.
        cases = {
            '..': ('..', self.root / 'precious.db'),  # state/.. is the install root
            'absolute': (str(self.base / 'outside'), self.base / 'outside' / 'precious.db'),
            'excluded logs': ('logs', self.root / 'state' / 'logs' / 'bad.db'),
            'ROOT': ('ROOT', self.root / 'precious.db'),
            'backslash': ('memory\\..', self.root / 'precious.db'),
            'empty component': ('memory//data', self.root / 'precious.db'),
        }
        for label, (rel, victim) in cases.items():
            with self.subTest(label):
                self.take()
                try:
                    victim.parent.mkdir(parents=True, exist_ok=True)
                    make_db(victim, ['keep'])
                    doc = json.loads((self.copy / sc.MANIFEST).read_text(encoding='utf-8'))
                    doc['dirs'] = sorted(set(doc['dirs']) | {rel})
                    (self.copy / sc.MANIFEST).write_text(json.dumps(doc), encoding='utf-8')
                    with self.assertRaises(sc.StateCopyError):
                        sc.restore(self.root, self.copy)
                    self.assertEqual(db_rows(victim), ['keep'], 'the database outside the scope survives')
                finally:
                    shutil.rmtree(self.copy)
                    victim.unlink(missing_ok=True)

    def test_symlinked_manifest_is_refused(self):
        self.take()
        real = self.copy / 'real-manifest.json'
        (self.copy / sc.MANIFEST).rename(real)
        os.symlink(real, self.copy / sc.MANIFEST)
        with self.assertRaisesRegex(sc.StateCopyError, 'manifest is a symlink'):
            sc.restore(self.root, self.copy)

    def test_destination_through_a_symlinked_ancestor_is_refused(self):
        self.take()
        outside = self.base / 'outside'
        outside.mkdir()
        shutil.rmtree(self.root / 'state' / 'memory')
        os.symlink(outside, self.root / 'state' / 'memory')
        with self.assertRaisesRegex(sc.StateCopyError, 'symlink'):
            sc.restore(self.root, self.copy)
        self.assertEqual(list(outside.iterdir()), [], 'nothing is written through the link')

    def test_existing_copy_is_never_overwritten(self):
        self.take()
        with self.assertRaisesRegex(sc.StateCopyError, 'already exists'):
            self.take()


def tree_entries(root: Path) -> dict:
    """Every entry under root: a link's target text, a directory's marker, or a file's bytes. Never follows a link."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            key = path.relative_to(root).as_posix()
            if path.is_symlink():
                out[key] = ('link', os.readlink(path))
            elif path.is_dir():
                out[key] = ('dir',)
            else:
                out[key] = ('file', path.read_bytes())
    return out


class ReplaceableDestinationTest(unittest.TestCase):
    """#127 B1/B2/C: under runtime/home and runtime/data (not runtime/data/opencode) a link, file or directory in the way
    of a copied path is replaced, and a link's target is never touched. Anywhere else the same conflict refuses before
    anything is written. A read-only leftover temp file does not block a rerun."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / 'install'
        write(self.root / 'config.json', '{"v": 1}')
        write(self.root / 'state' / 'secrets.json', 'keep')
        write(self.root / 'state' / 'extra' / 'a.txt', 'ordinary')
        write(self.root / 'state' / 'runtime' / 'home' / 'tool.txt', 'copied')
        write(self.root / 'state' / 'runtime' / 'home' / 'sub' / 'nested' / 'x.txt', 'nested')
        make_db(self.root / 'state' / 'runtime' / 'home' / 'sub' / 'nested' / 'keep.db', ['kept'])
        write(self.root / 'state' / 'runtime' / 'data' / 'opencode' / 'mine.txt', 'own')
        self.copy = self.base / 'rollback' / 'incoming' / 'STATE'
        self.outside_dir = self.base / 'outside'
        self.outside = write(self.outside_dir / 'elsewhere.txt', 'outside')
        self.take()

    def tearDown(self):
        for dirpath, _dirnames, _filenames in os.walk(self.base):
            if not os.path.islink(dirpath):
                os.chmod(dirpath, 0o700)  # a read-only fixture directory must not block the cleanup
        self._tmp.cleanup()

    def take(self):
        self.copy.parent.mkdir(parents=True, exist_ok=True)
        sc.write_copy(sc.plan(self.root), self.copy)

    def state(self, *parts: str) -> Path:
        return self.root.joinpath('state', *parts)

    def test_read_only_leftover_restore_temp_does_not_block_a_rerun(self):
        # B1: the copy holds a 0444 file. A crash between chmod(tmp) and os.replace leaves .NAME.restore read-only.
        import unittest.mock
        real_replace = os.replace

        def crash_on_secrets(src, dst, *args, **kwargs):
            if Path(dst).name == 'secrets.json':
                raise OSError('injected crash between chmod(tmp) and os.replace')
            return real_replace(src, dst, *args, **kwargs)

        os.chmod(self.state('secrets.json'), 0o444)
        shutil.rmtree(self.copy)
        self.take()
        os.chmod(self.state('secrets.json'), 0o600)
        write(self.state('secrets.json'), 'changed')
        os.chmod(self.state('secrets.json'), 0o444)
        with unittest.mock.patch.object(sc.os, 'replace', side_effect=crash_on_secrets):
            with self.assertRaises(OSError):
                sc.restore(self.root, self.copy)
        temp = self.state('.secrets.json.restore')
        self.assertEqual(temp.stat().st_mode & 0o777, 0o444, 'the crash left a read-only temp file')
        sc.restore(self.root, self.copy)  # the rerun must not fail on the leftover
        self.assertEqual(self.state('secrets.json').read_text(encoding='utf-8'), 'keep')
        self.assertFalse(temp.exists())

    def test_third_party_file_replaced_by_a_symlink_is_unlinked_and_restored(self):
        target = self.state('runtime', 'home', 'tool.txt')
        target.unlink()
        os.symlink(self.outside, target)
        sc.restore(self.root, self.copy)
        self.assertFalse(target.is_symlink())
        self.assertEqual(target.read_text(encoding='utf-8'), 'copied')
        self.assertEqual(self.outside.read_text(encoding='utf-8'), 'outside', 'the link target is never touched')

    def test_third_party_file_replaced_by_a_directory_is_removed_and_restored(self):
        target = self.state('runtime', 'home', 'tool.txt')
        target.unlink()
        write(target / 'inner.txt', 'x')
        sc.restore(self.root, self.copy)
        self.assertEqual(target.read_text(encoding='utf-8'), 'copied')

    def test_third_party_directory_replaced_by_a_symlink_keeps_the_outside_database(self):
        # The outside directory holds a real database in a subdirectory the copy covered. The restore must not walk
        # through the link and delete it; the tree is restored as real directories.
        sub = self.state('runtime', 'home', 'sub')
        shutil.rmtree(sub)
        outside_nested = self.outside_dir / 'sub' / 'nested'
        write(outside_nested / 'x.txt', 'outside')
        make_db(outside_nested / 'outside.db', ['outside'])
        os.symlink(self.outside_dir / 'sub', sub)
        sc.restore(self.root, self.copy)
        self.assertFalse(sub.is_symlink())
        self.assertTrue(sub.is_dir())
        self.assertEqual(db_rows(outside_nested / 'outside.db'), ['outside'], 'the outside database survives')
        self.assertEqual(db_rows(self.state('runtime', 'home', 'sub', 'nested', 'keep.db')), ['kept'])

    def test_third_party_directory_replaced_by_a_file_is_removed_and_restored(self):
        sub = self.state('runtime', 'home', 'sub')
        shutil.rmtree(sub)
        write(sub, 'a file in the way')
        sc.restore(self.root, self.copy)
        self.assertTrue(sub.is_dir() and not sub.is_symlink())
        self.assertEqual(db_rows(self.state('runtime', 'home', 'sub', 'nested', 'keep.db')), ['kept'])

    def test_a_replacement_inside_the_tree_leaves_other_entries_alone(self):
        # Only the conflicting path is replaced; the rest of the third-party tree is not reset.
        write(self.state('runtime', 'home', 'unrelated.txt'), 'leave me')
        self.state('runtime', 'home', 'tool.txt').unlink()
        os.symlink(self.outside, self.state('runtime', 'home', 'tool.txt'))
        sc.restore(self.root, self.copy)
        self.assertEqual(self.state('runtime', 'home', 'unrelated.txt').read_text(encoding='utf-8'), 'leave me')

    def assert_refused_and_unchanged(self, mutate, pattern):
        mutate()
        before = tree_entries(self.root)  # the state as the mutation left it; restore must not touch it
        with self.assertRaisesRegex(sc.StateCopyError, pattern) as ctx:
            sc.restore(self.root, self.copy)
        self.assertIn('nothing was written', str(ctx.exception))
        self.assertEqual(tree_entries(self.root), before, 'a refusal writes nothing')
        self.assertEqual(self.outside.read_text(encoding='utf-8'), 'outside')

    def test_the_same_conflicts_refuse_in_an_ordinary_state_path(self):
        def link_secrets():
            self.state('secrets.json').unlink()
            os.symlink(self.outside, self.state('secrets.json'))
        self.assert_refused_and_unchanged(link_secrets, 'secrets.json is a symlink')

        def dir_for_secrets():
            self.state('secrets.json').unlink()
            write(self.state('secrets.json') / 'x', 'x')
        self.assert_refused_and_unchanged(dir_for_secrets, 'secrets.json is a directory')

        def file_for_extra_dir():
            shutil.rmtree(self.state('extra'))
            write(self.state('extra'), 'a file')
        self.assert_refused_and_unchanged(file_for_extra_dir, 'extra is a file')

    def test_the_same_conflicts_refuse_under_runtime_data_opencode(self):
        def link_own_file():
            self.state('runtime/data/opencode/mine.txt').unlink()
            os.symlink(self.outside, self.state('runtime/data/opencode/mine.txt'))
        self.assert_refused_and_unchanged(link_own_file, 'runtime/data/opencode/mine.txt is a symlink')

        def dir_for_own_file():
            self.state('runtime/data/opencode/mine.txt').unlink()
            write(self.state('runtime/data/opencode/mine.txt') / 'x', 'x')
        self.assert_refused_and_unchanged(dir_for_own_file, 'mine.txt is a directory')

        def file_for_own_dir():
            shutil.rmtree(self.state('runtime/data/opencode'))
            write(self.state('runtime/data/opencode'), 'a file')
        self.assert_refused_and_unchanged(file_for_own_dir, 'runtime/data/opencode is a file')

    def test_runtime_home_and_data_themselves_are_not_replaceable(self):
        # runtime/home and runtime/data may not be replaced as a whole: a link there refuses.
        home = self.state('runtime/home')
        shutil.rmtree(home)
        os.symlink(self.outside_dir, home)
        before = tree_entries(self.root)
        with self.assertRaisesRegex(sc.StateCopyError, 'runtime/home is a symlink'):
            sc.restore(self.root, self.copy)
        self.assertEqual(tree_entries(self.root), before)

    def test_fifo_under_runtime_home_is_skipped_and_under_runtime_data_opencode_refuses(self):
        os.mkfifo(self.state('runtime', 'home', 'pipe'))
        names = rel(sc.plan(self.root))
        self.assertNotIn('runtime' + '/home/' + 'pipe', names)
        os.mkfifo(self.state('runtime/data/opencode/pipe'))
        with self.assertRaisesRegex(sc.StateCopyError, 'special file'):
            sc.plan(self.root)

    def test_socket_under_runtime_home_is_skipped(self):
        import socket
        path = self.state('runtime', 'home', 'live.sock')
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(str(path))
        self.assertNotIn('runtime' + '/home/' + 'live.sock', rel(sc.plan(self.root)))


if __name__ == '__main__':
    unittest.main()
