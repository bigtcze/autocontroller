"""Program sets: the validated program list of a release (PROGRAM.json), of a staged tree or of
the installed tree, installing and pruning program files, the manifest check and `installed_version`. Only names in a
validated program set (the release's PROGRAM.json, a snapshot record or the installed tree's own lists) are ever written
or removed. Does not own the update order; lifecycle.py and lifecycle_transition sequence it under
lifecycle.lock."""
from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

import release_artifacts as ra

import lifecycle_base


# ---- program sets and program-file install and prune (under operation) ---------------
# A tree's program set comes from its OWN PROGRAM.json (or, for a source install without one, its own
# release_artifacts.py lists), and a snapshot's from its SNAPSHOT.json; never the running code's.
# An update installs exactly what the verified release declares; a rollback restores exactly
# the set its snapshot held (names a newer release added are removed, dropped ones restored).
# 'runtime' is the managed pinned-package directory (OpenCode, Engram, ast-grep) (installed by `managed_runtime.py runtime install`),
# not a program file: a release must never declare it.
PROTECTED_NAMES = frozenset({'config.json', 'state', 'updates', 'rollback', 'runtime', 'VERSION', 'MANIFEST.sha256',
                             'PROGRAM.json', 'SNAPSHOT.json', lifecycle_base.LIFECYCLE_LOCK, lifecycle_base.ONBOARDING_LOCK})


def current_program() -> dict:
    return {'executable': tuple(ra.EXECUTABLE_PROGRAM_FILES), 'data': tuple(ra.DATA_PROGRAM_FILES),
            'dirs': tuple(ra.DATA_PROGRAM_DIRS)}


def program_names(program: dict) -> list[str]:
    return [*program['executable'], *program['data'], *program['dirs']]


def _safe_program_name(value) -> str:
    """A plain single path component: no absolute, backslash, empty or traversal part, no '/', not a protected name.

    N6: a program name is one entry directly in the tree, never a nested path, so '/' is refused outright.
    """
    if not isinstance(value, str) or not value or '\\' in value or '/' in value or value.startswith('/'):
        raise lifecycle_base.LifecycleError(f'release declares an unsafe program name: {value!r}')
    if any(part in ('', '.', '..') for part in value.split('/')):
        raise lifecycle_base.LifecycleError(f'release declares an unsafe program name: {value!r}')
    if value.split('/')[0] in PROTECTED_NAMES:
        raise lifecycle_base.LifecycleError(f'release declares a protected name: {value}')
    return value


PROGRAM_JSON_SCHEMAS = (1, 2)  # 1: v1.0.0 to v1.1.1 releases; 2: V2 releases (same three lists)


def _program_from_release_json(doc, origin: str) -> dict:
    """Validate a release's PROGRAM.json document (schema 1 or 2, three lists) into a program set."""
    if (not isinstance(doc, dict) or doc.get('schema') not in PROGRAM_JSON_SCHEMAS
            or set(doc) != {'schema', 'executable', 'data', 'dirs'}):
        raise lifecycle_base.LifecycleError(f'{origin} PROGRAM.json is not schema 1 or 2 with exactly executable/data/dirs')
    for kind in ('executable', 'data', 'dirs'):
        if not isinstance(doc[kind], list):
            raise lifecycle_base.LifecycleError(f'{origin} PROGRAM.json {kind} is not a list')
    return {kind: tuple(_safe_program_name(n) for n in doc[kind]) for kind in ('executable', 'data', 'dirs')}


def _program_from_lists(lists: dict) -> dict:
    """Validate the three program lists parsed from a source file (never from an imported module)."""
    return {kind: tuple(_safe_program_name(n) for n in lists[key]) for key, kind in ra.PROGRAM_KINDS.items()}


def _check_program(program: dict, origin: str) -> dict:
    names = program_names(program)
    if len(set(names)) != len(names):
        raise lifecycle_base.LifecycleError(f'{origin} program lists repeat a name')
    if 'release_artifacts.py' not in program['executable']:
        raise lifecycle_base.LifecycleError(f'{origin} program lists must include release_artifacts.py')
    return program


def _read_program_json(path: Path, origin: str) -> dict:
    """Read and validate an existing regular PROGRAM.json (already checked by the caller) into a program set.

    Read with json; nothing is imported or executed. `origin` ('release' or 'installed') labels every refusal.
    """
    try:
        doc = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise lifecycle_base.LifecycleError(f'{origin} PROGRAM.json is unreadable: {type(exc).__name__}') from exc
    return _check_program(_program_from_release_json(doc, origin), origin)


def staged_program(tree: Path) -> dict:
    """N6: the program set of a STAGED (incoming) release: its PROGRAM.json is required and must be valid.

    Read with json from the verified tree. No code is imported or executed. Refuses if missing or invalid.
    """
    path = tree / 'PROGRAM.json'
    if path.is_symlink() or not path.is_file():
        raise lifecycle_base.LifecycleError('release has no PROGRAM.json; refusing it')
    return _read_program_json(path, 'release')


def installed_program(tree: Path) -> dict:
    """N6 hybrid rule for the INSTALLED tree (the code already running as this user).

    Use PROGRAM.json if present. Otherwise parse the installed release_artifacts.py with ast (literal lists
    only; nothing is imported or executed). If neither gives a valid set, refuse. Presence of the declared
    files is not checked here; program_set does that for an incoming release.
    """
    path = tree / 'PROGRAM.json'
    if path.exists() or path.is_symlink():
        if path.is_symlink() or not path.is_file():
            raise lifecycle_base.LifecycleError('installed PROGRAM.json is not a regular file; refusing')
        return _read_program_json(path, 'installed')
    source = tree / 'release_artifacts.py'
    if source.is_symlink() or not source.is_file():
        raise lifecycle_base.LifecycleError('installed tree has no PROGRAM.json and no release_artifacts.py; refusing')
    try:
        lists = ra.program_lists_from_source(source.read_bytes(), source.name)
    except (OSError, ValueError) as exc:
        raise lifecycle_base.LifecycleError(f'cannot read program lists from the installed {source.name}: {exc}') from exc
    return _check_program(_program_from_lists(lists), 'installed')


def program_set(tree: Path) -> dict:
    """The program set of an incoming (staged) release, plus its presence checks.

    The release must carry a valid PROGRAM.json (staged_program). Every declared name must be present in
    the tree (files as regular files, directories as real directories). Anything else refuses before any
    change is made. The installed tree uses installed_program directly and has no presence requirement.
    """
    program = staged_program(tree)
    for name in program['executable'] + program['data']:
        if (tree / name).is_symlink() or not (tree / name).is_file():
            raise lifecycle_base.LifecycleError(f'release is missing program file: {name}')
    for name in program['dirs']:
        if (tree / name).is_symlink() or not (tree / name).is_dir():
            raise lifecycle_base.LifecycleError(f'release is missing program directory: {name}')
    return program


def install_program_files(source: Path, target: Path, program: dict | None = None, absent=()):
    """Copy the program set (default: this code's own) from source into target with install.sh's modes.

    Names in `absent` (recorded as missing by a snapshot) are removed from target instead of copied.
    Generated VERSION/MANIFEST.sha256 follow the source: copied when present, removed when
    absent, so a source checkout never keeps a stale release version.
    """
    program = program or current_program()
    absent = set(absent)
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in program['executable']:
        if name in absent:
            lifecycle_base._remove(target / name)
        else:
            lifecycle_base._copy(source / name, target / name, 0o700)
    for name in program['data']:
        if name in absent:
            lifecycle_base._remove(target / name)
        else:
            lifecycle_base._copy(source / name, target / name, 0o600)
    # Generated files (VERSION, MANIFEST.sha256, PROGRAM.json) follow the source byte-for-byte.
    for name in ra.GENERATED_FILES:
        if (source / name).is_file():
            lifecycle_base._copy(source / name, target / name, 0o600)
        else:
            (target / name).unlink(missing_ok=True)
    for name in program['dirs']:
        if name in absent:
            lifecycle_base._remove(target / name)
            continue
        staged = target / f'.{name}.new'
        if staged.exists() or staged.is_symlink():
            lifecycle_base._remove(staged)
        shutil.copytree(source / name, staged, symlinks=False)
        if (target / name).exists() or (target / name).is_symlink():
            lifecycle_base._remove(target / name)
        os.replace(staged, target / name)


def _prune(target: Path, old: dict, keep: dict):
    """Remove names the old set installed but the kept set no longer declares (never a kept name)."""
    keep_names = set(program_names(keep))
    for name in program_names(old):
        if name not in keep_names:
            lifecycle_base._remove(target / name)


def _union_program(*programs: dict) -> dict:
    """The union of program sets, kind by kind, in first-seen order (names only feed deletion, so no duplicates)."""
    out = {}
    for kind in ('executable', 'data', 'dirs'):
        seen: dict[str, None] = {}
        for program in programs:
            for name in program[kind]:
                seen[name] = None
        out[kind] = tuple(seen)
    return out


def installed_version(tree: Path) -> str | None:
    """The tag recorded in a tree's VERSION file (installed, snapshot or previous store)."""
    doc = lifecycle_base._read_json(tree / 'VERSION')
    return doc.get('tag') if isinstance(doc, dict) else None


def _record_program(program: dict) -> dict:
    """The incoming program set as the transition record stores it: the PROGRAM.json lists, by kind."""
    return {kind: list(program[kind]) for kind in ('executable', 'data', 'dirs')}


def _program_from_record(doc: dict) -> dict | None:
    """The program set a transition record names, validated with the PROGRAM.json rules (#127).

    None for a record without the field (older records, and a bare v1.0.0 rollback/incoming has no record at all).
    A present field that is not a valid set refuses. Names drive deletion, so nothing is read past these checks.
    """
    if 'programs' not in doc:
        return None
    raw = doc['programs']
    if not isinstance(raw, dict):
        raise lifecycle_base.LifecycleError('updates/transition.json programs is not a program set; nothing was stopped')
    # The same validator as PROGRAM.json: schema, exact keys, list types, safe names, then the duplicate and
    # release_artifacts.py checks. The record's set is wrapped as a schema-2 document so no second validator exists.
    doc_like = {'schema': PROGRAM_JSON_SCHEMAS[-1], **raw}
    try:
        return _check_program(_program_from_release_json(doc_like, 'transition record'), 'transition record')
    except lifecycle_base.LifecycleError as exc:
        raise lifecycle_base.LifecycleError(f'updates/transition.json programs is invalid ({exc}); nothing was stopped') from exc


def manifest_problems(target: Path) -> list[str]:
    """Release installs: every file in MANIFEST.sha256 must still match. Extra files are ignored.

    A source checkout has no MANIFEST.sha256 and yields no problems here.
    """
    manifest = target / 'MANIFEST.sha256'
    if not manifest.exists() and not manifest.is_symlink():
        return []
    if manifest.is_symlink() or not manifest.is_file():
        return ['MANIFEST.sha256 is not a regular file']
    try:
        text = manifest.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        return ['MANIFEST.sha256 is unreadable']
    listed: dict[str, str] = {}
    for line in text.splitlines():
        match = re.fullmatch(r'([0-9a-f]{64})  (.+)', line)
        if not match:
            return ['MANIFEST.sha256 has a malformed line']
        listed[match.group(2)] = match.group(1)
    problems = []
    # The verified tree's OWN program set (N6): never this running release's lists. Unreadable is a problem and
    # fails closed for the coverage and directory checks, but the digest checks still run over the manifest.
    try:
        own_program = installed_program(target)
    except lifecycle_base.LifecycleError as exc:
        problems.append(str(exc))
        own_program = {'executable': (), 'data': (), 'dirs': ()}
    installed = _installed_names(target, listed, own_program)
    for name, digest in sorted(listed.items()):
        if Path(name).is_absolute() or '..' in Path(name).parts:
            problems.append(f'manifest names an unsafe path: {name}')
        elif name in installed and lifecycle_base._digest(target / name) != digest:
            problems.append(f'modified or missing: {name}')
    # Files only: program directories are covered by the manifest entries inside them (see _installed_names).
    for name in own_program['executable'] + own_program['data']:
        if name not in listed:
            problems.append(f'program file not covered by manifest: {name}')
    for name in sorted(_dir_files(target) - set(listed)):
        problems.append(f'unexpected file in installed program directory: {name}')
    return problems


def _dir_files(target: Path) -> set[str]:
    """Every file or link under the installed program directories (skills/, standards/, tests/)."""
    found: set[str] = set()
    for name in ra.DATA_PROGRAM_DIRS:
        base = target / name
        if base.is_symlink():
            found.add(name)  # a link where a program directory belongs is never expected
            continue
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            links = [d for d in dirnames if (Path(dirpath) / d).is_symlink()]
            for leaf in filenames + links:
                found.add((Path(dirpath) / leaf).relative_to(target).as_posix())
    return found


def _installed_names(target: Path, listed: dict[str, str], own: dict) -> set[str]:
    """The installed set: program files, manifest entries inside program directories, and files found there."""
    names = set(own['executable'] + own['data'])
    names |= {n for n in listed if n.split('/', 1)[0] in own['dirs']}
    names |= _dir_files(target)
    # Generated release files (VERSION, PROGRAM.json) are installed too: a listed one must still match.
    names |= {n for n in listed if n in ra.GENERATED_FILES}
    return names
