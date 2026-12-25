"""#127 V2 sub-slice 2c: the update-safety copy of controller state (decisions 2-4).

An update or rollback copies the controller's state before it installs a different program set, so a failed
qualification (or a rollback to an older release) can put the state back. This module only plans and performs
that copy and its restore. It never stops, starts or links a unit, and it never imports lifecycle: the caller
holds lifecycle.lock and sequences the stops.

Copy layout (the directory is rollback/incoming/STATE or rollback/previous/STATE):
  <path relative to state/>  each included file; every *.db is written by the SQLite backup API
  ROOT/config.json           the install root's config.json (the only file outside state/)
  MANIFEST.json              the copied files (path, kind file|db|dir, mode), the databases it holds (dbs) and the
                             directories it covers (dirs). A restore removes each SQLite database not in dbs found anywhere
                             beneath a covered directory, including a new subdirectory created since the copy; it skips
                             excluded paths and memory generations the copy did not take, follows no symlink, and
                             reads the scope from these lists, never from the live state
  COMPLETE                   written last and fsynced; a copy without it is never restored

Excluded from the copy, and why: web/ (the web login: never restored), updates/ (transition records and staging),
logs/ and *.log (logs are not state), runtime/cache/ and runtime/data/opencode/log/ (caches and logs),
transient protocol files (ready.json, drain.request, drain.ready, *.lock, *.pid, sockets, FIFOs), and SQLite
-wal/-shm/-journal side files (the backup API writes the whole database instead). memory/ copies only active.json
and the generation directory it names.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import stat
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

import storage

STATE_COPY = 'STATE'
MANIFEST = 'MANIFEST.json'
COMPLETE = 'COMPLETE'
ROOT_SLOT = 'ROOT'  # the copy's slot for <install root>/config.json
RESERVED_TOP = frozenset({ROOT_SLOT, MANIFEST, COMPLETE})
SPACE_MARGIN_PERCENT = 10
SPACE_MARGIN_BYTES = 64 * 1024 * 1024
GENERATION = re.compile(r'gen-[a-f0-9]{16}')
EXCLUDED_TOP = frozenset({'web', 'updates'})
EXCLUDED_NAMES = frozenset({'logs'})
EXCLUDED_RUNTIME = (('runtime', 'cache'), ('runtime', 'data', 'opencode', 'log'), ('runtime', 'home', '.npm'))
# #127 R3: third-party areas. A symlink under these is skipped, never followed and never copied (restore leaves anything
# outside the manifest alone). Everywhere else a symlink still refuses. runtime/data/opencode is not third-party.
THIRD_PARTY_PREFIXES = (('runtime', 'home'), ('runtime', 'data'))
OWN_RUNTIME_PREFIX = ('runtime', 'data', 'opencode')
TRANSIENT_NAMES = frozenset({'ready.json', 'drain.request', 'drain.ready'})
# #127 V2 2d: the request belongs to the pending markers in controller.db, so it is copied and restored with them. One
# that is not a regular file is unusable: it is skipped, because the remedy for it is a rollback, which takes a copy.
LEGACY_REQUEST = ('legacy-retire.request',)
TRANSIENT_SUFFIXES = ('.lock', '.pid', '.log', '-wal', '-shm', '-journal')
SIDE_FILES = ('-wal', '-shm', '-journal')
SQLITE_HEADER = b'SQLite format 3\x00'  # the first 16 bytes of every SQLite 3 database file
KINDS = ('file', 'db', 'dir')


class StateCopyError(Exception):
    """A copy cannot be planned, written, read or restored. The caller decides what was already stopped."""


class Entry(NamedTuple):
    parts: tuple[str, ...]  # path inside the copy (relative to STATE/)
    src: Path  # where it is in the install
    kind: str  # 'file' | 'db' | 'dir'
    size: int
    mode: int


def _third_party(parts: tuple[str, ...]) -> bool:
    """True inside runtime/home and runtime/data, except runtime/data/opencode (the managed runtime's own state)."""
    if parts[:len(OWN_RUNTIME_PREFIX)] == OWN_RUNTIME_PREFIX:
        return False
    return any(parts[:len(prefix)] == prefix for prefix in THIRD_PARTY_PREFIXES)


def _has_sqlite_header(path: Path, st: os.stat_result) -> bool:
    """A *.db is a database when it is empty or starts with the SQLite header. Only a non-empty file without the header
    is not one (R5, third-party areas only). Read without following a symlink; a symlink is never reached here."""
    if st.st_size == 0:
        return True
    return _is_sqlite_file(path)


def _permission_bits(st: os.stat_result) -> int:
    """The nine permission bits only. setuid, setgid and sticky are not copied: read_complete refuses a mode above
    0o777, so keeping them would make a copy of a setgid directory unrestorable (#127 R1)."""
    return stat.S_IMODE(st.st_mode) & 0o777


def _excluded(parts: tuple[str, ...]) -> bool:
    name = parts[-1]
    if parts[0] in EXCLUDED_TOP or name in EXCLUDED_NAMES or name in TRANSIENT_NAMES:
        return True
    if any(parts[:len(prefix)] == prefix for prefix in EXCLUDED_RUNTIME):
        return True
    return name.endswith(TRANSIENT_SUFFIXES)


def _collect(base: Path, rel: tuple[str, ...], out: list[Entry]) -> None:
    """Append the entries under base (a directory of the install), refusing what cannot be copied safely."""
    try:
        children = sorted(base.iterdir())
    except FileNotFoundError:
        return  # #127 R6: a directory that vanished before it was listed has nothing left to copy
    except OSError as exc:
        raise StateCopyError(f'state/{"/".join(rel) or "."} cannot be listed ({exc})') from exc
    for child in children:
        parts = (*rel, child.name)
        if _excluded(parts):
            continue
        try:
            st = child.lstat()
        except FileNotFoundError:
            continue  # #127 R6: vanished between listing and stat (a short-lived third-party file)
        except OSError as exc:
            raise StateCopyError(f'state/{"/".join(parts)} cannot be read ({exc})') from exc
        if parts == LEGACY_REQUEST and not stat.S_ISREG(st.st_mode):
            continue
        shown = '/'.join(parts)
        third_party = _third_party(parts)
        if stat.S_ISLNK(st.st_mode):
            if third_party:
                continue  # #127 R3: never followed, never copied; restore leaves it alone
            raise StateCopyError(f'state/{shown} is a symlink; the state copy refuses unknown links')
        if stat.S_ISDIR(st.st_mode):
            if parts == ('memory',):
                out.append(Entry(parts, child, 'dir', 0, _permission_bits(st)))
                out.extend(_memory_entries(child, parts))
                continue
            out.append(Entry(parts, child, 'dir', 0, _permission_bits(st)))
            _collect(child, parts, out)
        elif stat.S_ISREG(st.st_mode):
            kind = 'db' if child.name.endswith('.db') else 'file'
            if kind == 'db' and third_party and not _has_sqlite_header(child, st):
                kind = 'file'  # #127 R5: a third-party *.db that is not a SQLite database is copied as a plain file
            out.append(Entry(parts, child, kind, st.st_size, _permission_bits(st)))
        elif third_party:
            continue  # #127 C: a FIFO or socket in a third-party area is skipped, like a symlink there
        else:
            raise StateCopyError(f'state/{shown} is a special file; the state copy refuses it')


def _memory_entries(memory: Path, parts: tuple[str, ...]) -> list[Entry]:
    """memory/ holds the Engram pointer and generations. Only active.json and the generation it names are state."""
    active = memory / 'active.json'
    if active.is_symlink():
        raise StateCopyError('state/memory/active.json is a symlink; the state copy refuses unknown links')
    if not active.is_file():
        return []
    try:
        generation = json.loads(active.read_text(encoding='utf-8'))['generation']
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise StateCopyError(f'state/memory/active.json is unreadable ({exc})') from exc
    if not isinstance(generation, str) or not GENERATION.fullmatch(generation):
        raise StateCopyError('state/memory/active.json names no valid generation')
    st = active.lstat()
    out = [Entry((*parts, 'active.json'), active, 'file', st.st_size, _permission_bits(st))]
    folder = memory / generation
    if folder.is_symlink():
        raise StateCopyError(f'state/memory/{generation} is a symlink; the state copy refuses unknown links')
    if folder.is_dir():
        out.append(Entry((*parts, generation), folder, 'dir', 0, _permission_bits(folder.lstat())))
        _collect(folder, (*parts, generation), out)
    return out


def plan(root: Path) -> list[Entry]:
    """What a copy of root's state would hold. Reads only; raises StateCopyError before anything is stopped."""
    state = root / 'state'
    out: list[Entry] = []
    if state.exists() or state.is_symlink():
        if state.is_symlink() or not state.is_dir():
            raise StateCopyError('state/ is not a plain directory; the state copy refuses it')
        for name in RESERVED_TOP:
            if (state / name).exists() or (state / name).is_symlink():
                raise StateCopyError(f'state/{name} collides with a reserved name of the state copy')
        _collect(state, (), out)
    config = root / 'config.json'
    if config.is_symlink():
        raise StateCopyError('config.json is a symlink; the state copy refuses it')
    if config.is_file():
        st = config.stat()
        out.append(Entry((ROOT_SLOT, 'config.json'), config, 'file', st.st_size, _permission_bits(st)))
    return out


def required_space(entries: list[Entry]) -> tuple[int, int]:
    """(bytes the copy is expected to need, state bytes alone): the included sizes plus the margin."""
    total = sum(e.size for e in entries if e.kind != 'dir')
    return total + total * SPACE_MARGIN_PERCENT // 100 + SPACE_MARGIN_BYTES, total


def ensure_space(root: Path, entries: list[Entry], free_bytes: Callable[[Path], int] | None = None) -> None:
    """Refuse before any stop when the install-root filesystem cannot hold the copy (decision 3).

    free_bytes(path) -> int is injectable so tests never fill a disk.
    """
    if free_bytes is None:
        free_bytes = _disk_free
    need, total = required_space(entries)
    free = free_bytes(root)
    if free < need:
        raise StateCopyError(f'not enough free space for the state copy: it needs {need} bytes (state {total} plus a '
                             f'{SPACE_MARGIN_PERCENT}% and {SPACE_MARGIN_BYTES} byte margin) but {free} bytes are free '
                             'on the install-root filesystem; nothing was stopped')


def _disk_free(path: Path) -> int:
    return shutil.disk_usage(path).free


def _fsync_path(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _backup_db(src: Path, target: Path) -> None:
    """A consistent copy of a database through the backup API, from a read-only source (never its -wal/-shm)."""
    try:
        source = sqlite3.connect(f'{src.resolve().as_uri()}?mode=ro', uri=True, timeout=5)
    except sqlite3.Error as exc:
        raise StateCopyError(f'{src.name} cannot be opened read-only for the copy ({exc})') from exc
    try:
        dest = sqlite3.connect(str(target))
        try:
            source.backup(dest)
        finally:
            dest.close()
    except sqlite3.Error as exc:
        raise StateCopyError(f'{src.name} could not be copied ({exc})') from exc
    finally:
        source.close()


def write_copy(entries: list[Entry], dest: Path) -> None:
    """Write the copy into dest, which must not exist. MANIFEST.json, then COMPLETE, are the last two writes."""
    if dest.exists() or dest.is_symlink():
        raise StateCopyError(f'{dest.name} already exists; refusing to overwrite a copy')
    dest.mkdir(mode=0o700, parents=True)
    records = []
    dirs = []
    for e in entries:
        target = dest.joinpath(*e.parts)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        records.append({'path': '/'.join(e.parts), 'kind': e.kind, 'mode': e.mode})
        if e.kind == 'dir':
            target.mkdir(mode=0o700, exist_ok=True)
            dirs.append((target, e.mode))
            continue
        if e.kind == 'db':
            _backup_db(e.src, target)
        else:
            shutil.copyfile(e.src, target)
        os.chmod(target, e.mode)
        _fsync_path(target)
    for target, mode in reversed(dirs):  # after the children: a read-only source directory must not block them
        os.chmod(target, mode)
    # The databases that existed when the copy was taken: a restore removes any other database in scope (created by the
    # failed run after the copy), so the restored state never runs next to a database the old program never made.
    dbs = sorted('/'.join(e.parts) for e in entries if e.kind == 'db' and e.parts[0] != ROOT_SLOT)
    # The directories the copy covers, fixed now: a restore removes databases only beneath these (never beneath a
    # generation the copy did not take, even if memory/active.json points there by restore time). state/ is the root.
    covered = sorted({'/'.join(e.parts) for e in entries if e.kind == 'dir'} | {'.'})
    _write_fsynced(dest / MANIFEST,
                   json.dumps({'files': records, 'dbs': dbs, 'dirs': covered}, sort_keys=True) + '\n')
    _write_fsynced(dest / COMPLETE, 'complete\n')
    # Every directory this copy created (including nested ones) must reach the disk before COMPLETE is trusted.
    for directory in sorted({dest, *(p for e in entries for p in dest.joinpath(*e.parts).parents if p != dest.parent)},
                            key=lambda p: len(p.parts), reverse=True):
        if directory.is_dir() and not directory.is_symlink():
            _fsync_path(directory)


def _write_fsynced(path: Path, text: str) -> None:
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(path, 0o600)


def read_complete(copy_dir: Path) -> list[dict]:
    """The manifest of a complete copy. Anything missing, unreadable or malformed refuses (never restored)."""
    if copy_dir.is_symlink() or not (copy_dir / COMPLETE).is_file() or (copy_dir / COMPLETE).is_symlink():
        raise StateCopyError(f'{copy_dir.name} is not a complete state copy')
    if (copy_dir / MANIFEST).is_symlink():
        raise StateCopyError(f'{copy_dir.name} manifest is a symlink; refusing to read it')
    try:
        doc = json.loads((copy_dir / MANIFEST).read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise StateCopyError(f'{copy_dir.name} manifest is unreadable ({exc})') from exc
    files = doc.get('files') if isinstance(doc, dict) else None
    dbs = doc.get('dbs') if isinstance(doc, dict) else None
    dirs = doc.get('dirs') if isinstance(doc, dict) else None
    if (not isinstance(files, list) or not isinstance(dbs, list) or not all(isinstance(d, str) for d in dbs)
            or not isinstance(dirs, list) or not all(isinstance(d, str) for d in dirs)):
        raise StateCopyError(f'{copy_dir.name} manifest is malformed')
    records = []
    for rec in files:
        if not isinstance(rec, dict) or not isinstance(rec.get('path'), str) or rec.get('kind') not in KINDS:
            raise StateCopyError(f'{copy_dir.name} manifest has a malformed entry')
        mode = rec.get('mode')
        if type(mode) is not int or not 0 <= mode <= 0o777:
            raise StateCopyError(f'{copy_dir.name} manifest has a malformed mode')
        _check_manifest_path(copy_dir.name, rec['path'], rec['kind'])
        records.append(rec)
    # Every covered directory is joined onto state/ at restore time, so it takes the same path rules as a file (one
    # validator, below). The state root itself is the only entry that may be '.'.
    for rel in dirs:
        if rel == '.':
            continue
        _check_manifest_path(copy_dir.name, rel, 'dir')
    return records


def _check_manifest_path(copy_name: str, path: str, kind: str) -> None:
    """The one rule set for a manifest path (files and dirs alike). Refuses anything that could reach outside the
    state or the install's config, or into a path the copy never holds."""
    parts = tuple(path.split('/'))
    if any(part in ('', '.', '..') for part in parts) or '\\' in path or path.startswith('/'):
        raise StateCopyError(f'{copy_name} manifest names an unsafe path: {path}')
    if parts[0] == ROOT_SLOT:
        # The install root is reachable only as its config.json, a regular file. Nothing else may name ROOT.
        if parts != (ROOT_SLOT, 'config.json') or kind != 'file':
            raise StateCopyError(f'{copy_name} manifest names a root path other than ROOT/config.json: {path}')
    elif parts[0] in RESERVED_TOP:
        raise StateCopyError(f'{copy_name} manifest names a reserved path: {path}')
    if _excluded(parts):
        raise StateCopyError(f'{copy_name} manifest names an excluded path: {path}')


def read_scope(copy_dir: Path) -> tuple[set[str], set[str]]:
    """(databases the copy holds, directories the copy covers), both fixed at copy time. Read after read_complete."""
    doc = json.loads((copy_dir / MANIFEST).read_text(encoding='utf-8'))
    return set(doc['dbs']), set(doc['dirs'])


def _remove_databases_created_after_copy(root: Path, copy_dir: Path) -> None:
    """Remove each database the copy did not hold, with its -wal/-shm/-journal, anywhere in the copied scope: the
    directories the copy covered and any new subdirectory a failed run made inside them. Scope is the copy's own
    record, never the live state, so a pointer switch (memory/active.json) cannot widen it to a generation the copy
    never took, and a memory generation the copy did not take is skipped. Excluded paths are never walked. Symlinks are
    never followed. Only a regular file that starts with the SQLite header is removed: a *.db that is not SQLite (text
    a failed run wrote) is not a database and is left alone."""
    known, covered = read_scope(copy_dir)
    state = root / 'state'
    if not state.is_dir() or state.is_symlink():
        return
    # Walk each covered directory recursively, depth-first, without following symlinks.
    stack = [(state if rel == '.' else state / rel, rel) for rel in sorted(covered)]
    seen = set()
    while stack:
        directory, rel = stack.pop()
        if rel in seen or not directory.is_dir() or directory.is_symlink():
            continue
        if _has_symlink_component(state, directory):
            continue  # #127 B2 guard: a covered directory reached through a link is never walked, even one not yet cleared
        seen.add(rel)
        for child in directory.iterdir():
            key = child.name if rel == '.' else f'{rel}/{child.name}'
            if _excluded(tuple(key.split('/'))) or child.is_symlink():
                continue
            if child.is_dir():
                if _skip_untaken_generation(key, covered):
                    continue  # a memory generation the copy did not take: not in the copied scope
                stack.append((child, key))
                continue
            if child.is_file() and child.name.endswith('.db') and key not in known and _is_sqlite_file(child):
                child.unlink()
                for suffix in SIDE_FILES:
                    side = child.with_name(child.name + suffix)
                    if side.is_symlink() or side.exists():
                        side.unlink()


def _has_symlink_component(base: Path, path: Path) -> bool:
    """True when any component of path, below base (base itself included), is a symlink."""
    current = base
    if current.is_symlink():
        return True
    for part in path.relative_to(base).parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _is_sqlite_file(path: Path) -> bool:
    """True when path begins with the SQLite header. Read without following a symlink (O_NOFOLLOW), so a link that
    names a database elsewhere is never identified, and never removed, through its target."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        return os.read(fd, len(SQLITE_HEADER)) == SQLITE_HEADER
    finally:
        os.close(fd)


def _skip_untaken_generation(key: str, covered: set[str]) -> bool:
    """True for a memory/<generation> directory the copy did not take. A pointer may name it at restore time, but it is
    outside the copied scope, so nothing beneath it is removed. A generation the copy did take is in covered: kept."""
    parts = key.split('/')
    is_generation = len(parts) == 2 and parts[0] == 'memory' and GENERATION.fullmatch(parts[1]) is not None
    return is_generation and key not in covered


def _replaceable(parts: tuple[str, ...]) -> bool:
    """#127 B2: True only strictly below runtime/home or runtime/data, and not at or below runtime/data/opencode.
    runtime/home and runtime/data themselves are not replaceable. parts is relative to the install's state/."""
    if parts[:len(OWN_RUNTIME_PREFIX)] == OWN_RUNTIME_PREFIX:
        return False
    return any(len(parts) > len(prefix) and parts[:len(prefix)] == prefix for prefix in THIRD_PARTY_PREFIXES)


def _destination(root: Path, parts: tuple[str, ...]) -> Path:
    if parts[0] == ROOT_SLOT:
        return root / '/'.join(parts[1:])
    return root / 'state' / Path(*parts)


def _replaceable_root(rel: tuple[str, ...]) -> bool:
    """_replaceable for a path relative to the install root (state/ is its first part; anything else is not replaceable)."""
    return rel[:1] == ('state',) and _replaceable(rel[1:])


def _describe(path: Path) -> str:
    if path.is_symlink():
        return 'a symlink'
    return 'a directory' if path.is_dir() else 'a file'


def _check_destination(root: Path, dest: Path, kind: str) -> None:
    """Refuse before any write when a component of dest, below the install root, is in the way of the copy. A symlink
    refuses unless its component is replaceable (#127 B2): a write would go through it and land outside the install.
    A type conflict also refuses unless replaceable: an ancestor, or the destination of a 'dir' record, that exists and
    is not a real directory, or the destination of a 'file' or 'db' record that is a real directory. Missing components
    are fine: they are created as real directories. Writes nothing."""
    rel = dest.relative_to(root).parts
    current = root
    for index, part in enumerate(rel):
        current = current / part
        shown = current.relative_to(root)
        replaceable = _replaceable_root(rel[:index + 1])
        if current.is_symlink() and not replaceable:
            raise StateCopyError(f'restore refused: {shown} is a symlink in the install; nothing was written')
        last = index == len(rel) - 1
        exists = current.is_symlink() or current.exists()
        real_dir = current.is_dir() and not current.is_symlink()
        if last:
            conflict = (exists and not real_dir) if kind == 'dir' else real_dir
            needs = 'a directory' if kind == 'dir' else 'a file'
        else:
            conflict = exists and not real_dir
            needs = 'a directory'
        if conflict:
            if not replaceable:
                raise StateCopyError(f'restore refused: {shown} is {_describe(current)} in the install, where the copy '
                                     f'needs {needs}; nothing was written')
            return  # a replaceable conflict is cleared before any write; deeper components are not reached through it


def check_copy_files(copy_dir: Path, records: list[dict]) -> None:
    """Every file and directory the manifest lists must still be in the copy, as what it says (a real file or a real
    directory, not a link). Read-only; raises StateCopyError naming the first one that is not (#127 G1)."""
    for rec in records:
        src = copy_dir.joinpath(*rec['path'].split('/'))
        if rec['kind'] == 'dir':
            if src.is_symlink() or not src.is_dir():
                raise StateCopyError(f'{copy_dir.name} is missing {rec["path"]}; refusing a partial restore')
        elif src.is_symlink() or not src.is_file():
            raise StateCopyError(f'{copy_dir.name} is missing {rec["path"]}; refusing a partial restore')


def check_destinations(root: Path, records: list[dict]) -> None:
    """No destination of a manifest record, below the install root, may pass through a symlink. Read-only; raises
    StateCopyError naming the first one (#127 G1). Writes nothing."""
    for rec in records:
        _check_destination(root, _destination(root, tuple(rec['path'].split('/'))), rec['kind'])


def _clear_replaceable_conflicts(root: Path, records: list[dict]) -> None:
    """#127 B2: before any write, clear each conflict at a replaceable component of a record's destination: a symlink
    is unlinked itself (its target is never touched), a non-directory where a directory is needed is unlinked, and a
    real directory where a file is needed is removed with its contents (storage.remove_tree). Runs after the checks and
    before _remove_databases_created_after_copy, so a linked ancestor is gone before that function walks the install."""
    for rec in records:
        parts = tuple(rec['path'].split('/'))
        dest = _destination(root, parts)
        rel = dest.relative_to(root).parts
        current = root
        for index, part in enumerate(rel):
            current = current / part
            if not _replaceable_root(rel[:index + 1]):
                continue  # not replaceable: check_destinations already refused any conflict here
            last = index == len(rel) - 1
            if current.is_symlink():
                current.unlink()  # the link itself, never its target
                break
            if not current.exists():
                break
            if current.is_dir():
                if last and rec['kind'] != 'dir':
                    storage.remove_tree(current)  # a real directory where a file or database is needed
                    break
                continue  # a real directory where one is needed: keep walking
            # an existing non-directory: a wrong type wherever a directory is needed, or above the last component
            if not last or rec['kind'] == 'dir':
                current.unlink()
                break


def restore(root: Path, copy_dir: Path) -> list[str]:
    """Put back exactly the copied files: each destination is replaced, and a restored database's -wal, -shm and
    -journal are removed first (a stale journal would roll the restored database back). Anything not in the manifest,
    including every excluded path, is left alone. Raises StateCopyError before writing if the copy is not complete or
    cannot be restored (the same checks the lifecycle runs before it stops the service)."""
    records = read_complete(copy_dir)
    check_copy_files(copy_dir, records)
    check_destinations(root, records)
    restored = []
    dir_modes: list[tuple[Path, int]] = []
    _clear_replaceable_conflicts(root, records)  # #127 B2: before the database walk, which must never see a linked ancestor
    _remove_databases_created_after_copy(root, copy_dir)
    for rec in records:
        parts = tuple(rec['path'].split('/'))
        src = copy_dir.joinpath(*parts)
        dest = _destination(root, parts)
        if rec['kind'] == 'dir':
            dest.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(dest, 0o700)  # writable while its files are restored; the recorded mode is applied last
            dir_modes.append((dest, rec['mode']))
            continue
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if rec['kind'] == 'db':
            for suffix in SIDE_FILES:
                side = dest.with_name(dest.name + suffix)
                if side.is_symlink() or side.exists():
                    side.unlink()
        tmp = dest.with_name(f'.{dest.name}.restore')
        tmp.unlink(missing_ok=True)  # #127 B1: a read-only leftover from a crashed run must not block a rerun
        shutil.copyfile(src, tmp)
        os.chmod(tmp, rec['mode'])
        _fsync_path(tmp)
        os.replace(tmp, dest)
        restored.append(rec['path'])
    for dest, mode in reversed(dir_modes):  # last: a read-only directory must not block the files inside it
        os.chmod(dest, mode)
    return restored
