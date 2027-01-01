#!/usr/bin/env python3
"""Deterministic release archives, SHA256 manifests and release qualification.

Archives are built only from git COMMIT objects (never the working tree), so the
same commit yields identical bytes on any distribution. Verification and
extraction share one validator that refuses links, devices, absolute or
traversing names, and unbounded archives. Stdlib only; every subprocess has a
timeout. Pure decision logic lives in release_policy.py.
"""
from __future__ import annotations

import argparse
import ast
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import time

import github_api
import release_policy as releases

# Source of truth for install.sh. tests/test_release_artifacts.py checks install.sh against these lists.
EXECUTABLE_PROGRAM_FILES = ('guard_api.py', 'guard_sessions.py', 'guard_checkout.py',
                            'guard_marker.py', 'guard_admission.py', 'guard_settlement.py', 'guard_recovery.py',
                            'guard_pending.py', 'guard_reviews.py', 'opencode-project-safe.py', 'opencode_probe.py',
                            'ai_quota.py',
                            'release_policy.py', 'release_artifacts.py', 'memory.py', 'bootstrap_policy.py',
                            'storage_connection.py', 'storage_schema.py', 'storage_projects.py', 'storage_tasks.py',
                            'storage_executions.py', 'storage_releases.py', 'storage_quota.py', 'storage_models.py',
                            'storage_transaction.py', 'storage_import.py',
                            'github_api.py', 'dco.py',
                            'lifecycle_base.py', 'lifecycle_liveness.py', 'lifecycle_database.py', 'lifecycle_program.py',
                            'lifecycle_projects.py', 'lifecycle_release.py', 'lifecycle_service.py', 'lifecycle_snapshot.py',
                            'lifecycle_legacy.py', 'lifecycle_project_recovery.py', 'lifecycle_engram.py', 'lifecycle_units.py',
                            'lifecycle_diagnostics.py', 'lifecycle_removal.py', 'lifecycle_transition.py',
                            'onboarding.py', 'lifecycle.py', 'storage.py', 'state_copy.py',
                            'install.sh', 'managed_runtime.py', 'managed-runtime-shell', 'agent_roles.py', 'omo_config.py', 'managed_mcp.py',
                            'ast_grep_tools.py', 'management.py', 'web_app.py', 'project_activity.py',
                            'controller_base.py', 'controller_github.py', 'controller_protocol.py',
                            'controller_config.py', 'controller_quota.py', 'controller_activation.py', 'controller_activity.py',
                            'controller_state.py', 'controller_checkout.py', 'controller_stall.py',
                            'controller_recovery.py', 'controller_recovery_request.py', 'controller_execution.py',
                            'controller_gates.py', 'controller_tasks.py', 'controller_progress.py', 'controller_standard.py', 'controller_selection.py',
                            'controller_release_decision.py', 'controller_release_facts.py', 'controller_release_workflow.py',
                            'controller_release_ticket.py', 'controller_release_publication.py', 'controller_release.py', 'controller_worker.py',
                            'autonomy-controller.py')
DATA_PROGRAM_FILES = ('README.md', 'config.example.json', 'autocontroller.service', 'autocontroller-runtime.service',
                      'autocontroller-web.service', 'web-requirements.txt', 'runtime.lock.json', 'LICENSE',
                      'THIRD_PARTY.md')
DATA_PROGRAM_DIRS = ('skills', 'standards', 'tests', 'licenses', 'web', 'opencode-plugin')
GENERATED_FILES = ('VERSION', 'MANIFEST.sha256', 'PROGRAM.json', 'BUNDLE.json')
# The web program dir is supplied by the build (--web-dist), never taken from the git tree: the commit's web/ holds
# sources, node_modules and package files. Only web/dist/** is archived, and only when this dir is declared.
WEB_PROGRAM_DIR = 'web'
WEB_DIST_PREFIX = 'web/dist/'
WEB_REQUIREMENTS = 'web-requirements.txt'
RUNTIME_LOCK = 'runtime.lock.json'
PROGRAM_LISTS = ('EXECUTABLE_PROGRAM_FILES', 'DATA_PROGRAM_FILES', 'DATA_PROGRAM_DIRS')
PROGRAM_KINDS = {'EXECUTABLE_PROGRAM_FILES': 'executable', 'DATA_PROGRAM_FILES': 'data',
                 'DATA_PROGRAM_DIRS': 'dirs'}
ARCHIVE_NAME = 'autocontroller-{tag}.tar.gz'
GIT_TIMEOUT = 120
GH_TIMEOUT = 240
# N5: the drafts listing can lag a successful `gh release create`; it is re-read this many times.
CREATE_LIST_ATTEMPTS = 3
CREATE_LIST_PAUSE_SECONDS = 2.0
MAX_MEMBERS = 5000
MAX_TOTAL_BYTES = 256 * 1024 * 1024
# The compiled GUI is bounded at build time: each file and the whole web/dist stay well below the archive bound, so a
# build can never produce an archive that read_archive refuses.
MAX_WEB_FILE_BYTES = 16 * 1024 * 1024
MAX_WEB_DIST_BYTES = 64 * 1024 * 1024
HEX40 = re.compile(r'[0-9a-f]{40}')
HEX64 = re.compile(r'[0-9a-f]{64}')
SAFE_COMPONENT = re.compile(r'[A-Za-z0-9._+@-][A-Za-z0-9._+@ -]*')


class ArtifactError(Exception):
    """Any refusal: one clear line, nonzero exit from the CLI."""


def _run(argv: list[str], *, cwd: Path | None = None, timeout: int = GIT_TIMEOUT) -> bytes:
    try:
        proc = subprocess.run(argv, cwd=cwd, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ArtifactError(f'command failed: {argv[0]}: {exc}') from exc
    if proc.returncode:
        raise ArtifactError(f'command rc={proc.returncode}: {argv[:3]}: {proc.stderr.decode("utf-8", "replace").strip()[:400]}')
    return proc.stdout


def _git(repo: Path, *args: str, timeout: int = GIT_TIMEOUT) -> bytes:
    # safe.directory: the output of a read-only mounted checkout may belong to another uid in a container.
    return _run(['git', '-c', 'safe.directory=*', '-C', str(repo), *args], timeout=timeout)


def _check_tag_commit(tag: str, commit: str):
    if not releases.version(tag):
        raise ArtifactError(f'tag must be stable SemVer vX.Y.Z: {tag!r}')
    if not HEX40.fullmatch(commit or ''):
        raise ArtifactError('commit must be a full 40-character lowercase hex SHA')


def _safe_name(name: str) -> bool:
    """Relative POSIX path: no absolute, no empty/dot/dotdot components, no backslash or control characters."""
    if not name or name.startswith('/') or '\\' in name or any(ord(c) < 32 for c in name):
        return False
    parts = name.split('/')
    return all(p not in ('', '.', '..') and SAFE_COMPONENT.fullmatch(p) for p in parts)


def tree_entries(repo: Path, commit: str) -> list[tuple[str, str, str]]:
    """(mode, object, path) for every entry of the COMMIT tree. Links and submodules are refused."""
    raw = _git(repo, 'ls-tree', '-r', '-z', '--full-tree', commit)
    entries = []
    for record in raw.split(b'\0'):
        if not record:
            continue
        meta, _, path = record.partition(b'\t')
        mode, kind, obj = meta.decode('ascii').split(' ')
        name = path.decode('utf-8')
        if kind != 'blob' or mode not in ('100644', '100755'):
            raise ArtifactError(f'unsupported tree entry {mode} {kind} {name!r}: links and submodules are refused')
        if not _safe_name(name):
            raise ArtifactError(f'unsafe path in commit: {name!r}')
        entries.append((mode, obj, name))
    return sorted(entries, key=lambda e: e[2])


def _manifest_text(files: dict[str, bytes]) -> bytes:
    lines = [f'{hashlib.sha256(files[name]).hexdigest()}  {name}\n' for name in sorted(files)]
    return ''.join(lines).encode('utf-8')


def _refuse_other_bindings(tree: ast.AST, origin: str):
    """Refuse any binding of a program-list name except its one top-level literal Assign.

    R2: a list name may be bound only by a plain `NAME = ...` statement at module top level. Any other
    site (augmented, annotated, walrus, for/with/import/def/class target, del, global) would let the
    source change the list after the literal was read, so the reader refuses it outright.
    """
    allowed = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            allowed.add(id(node.targets[0]))
    for node in ast.walk(tree):
        # Store/Del covers plain, augmented, annotated and walrus targets, for/with targets and `del`.
        if isinstance(node, ast.Name) and node.id in PROGRAM_LISTS:
            if isinstance(node.ctx, (ast.Store, ast.Del)) and id(node) not in allowed:
                raise ValueError(f'{origin} binds {node.id} other than as one top-level literal assignment')
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if (alias.asname or alias.name.split('.')[0]) in PROGRAM_LISTS:
                    raise ValueError(f'{origin} imports over a program list name')
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name in PROGRAM_LISTS:
                raise ValueError(f'{origin} defines a program list name')
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            if any(name in PROGRAM_LISTS for name in node.names):
                raise ValueError(f'{origin} declares a program list name global or nonlocal')


def program_lists_from_source(text: bytes | str, origin: str = 'release_artifacts.py') -> dict[str, tuple[str, ...]]:
    """The three program lists declared by a release_artifacts.py source, read WITHOUT executing it.

    Only top-level assignments whose value is a literal tuple or list of string literals count. Anything
    else (a call, a name, a concatenation, a missing list, a duplicate) raises ValueError. Used for the
    committed source at build time and for the installed file at install time, so one parser decides.
    """
    try:
        tree = ast.parse(text if isinstance(text, str) else text.decode('utf-8'), filename=origin)
    except (SyntaxError, UnicodeDecodeError) as exc:
        raise ValueError(f'{origin} does not parse: {type(exc).__name__}') from exc
    _refuse_other_bindings(tree, origin)
    found: dict[str, tuple[str, ...]] = {}
    for node in tree.body:
        # Every binding site of a list name was already checked: only plain top-level Assigns remain.
        if not (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id in PROGRAM_LISTS):
            continue
        name = node.targets[0].id
        if name in found:
            raise ValueError(f'{origin} assigns {name} more than once')
        if not isinstance(node.value, (ast.Tuple, ast.List)):
            raise ValueError(f'{origin} {name} is not a literal tuple or list')
        values = []
        for element in node.value.elts:
            if not (isinstance(element, ast.Constant) and isinstance(element.value, str)):
                raise ValueError(f'{origin} {name} contains a non-string literal')
            values.append(element.value)
        found[name] = tuple(values)
    missing = [name for name in PROGRAM_LISTS if name not in found]
    if missing:
        raise ValueError(f'{origin} does not declare {", ".join(missing)} as literals')
    return found


PROGRAM_JSON_SCHEMA = 2  # 2 (#127 V2): a v1.0.0/v1.1.1 updater refuses it before any stop; schema 1 is never written


def program_json(lists: dict[str, tuple[str, ...]]) -> bytes:
    """Canonical PROGRAM.json bytes: sorted keys, the schema number, and the three lists by kind."""
    doc = {
        'schema': PROGRAM_JSON_SCHEMA,
        'executable': list(lists['EXECUTABLE_PROGRAM_FILES']),
        'data': list(lists['DATA_PROGRAM_FILES']),
        'dirs': list(lists['DATA_PROGRAM_DIRS']),
    }
    return json.dumps(doc, sort_keys=True, separators=(',', ':')).encode('utf-8') + b'\n'


def _committed_program_lists(repo: Path, commit: str) -> dict[str, tuple[str, ...]]:
    """The lists the building commit's own release_artifacts.py declares.

    A commit without release_artifacts.py is refused. The running module's constants are never used
    as a fallback: they could differ from the commit being built.
    """
    names = {name for _, _, name in tree_entries(repo, commit)}
    if 'release_artifacts.py' not in names:
        raise ArtifactError(f'{commit} has no release_artifacts.py; cannot build PROGRAM.json')
    blob = [obj for mode, obj, name in tree_entries(repo, commit) if name == 'release_artifacts.py'][0]
    try:
        return program_lists_from_source(_git(repo, 'cat-file', 'blob', blob), f'{commit}:release_artifacts.py')
    except ValueError as exc:
        raise ArtifactError(str(exc)) from exc


def _json_bytes(doc) -> bytes:
    return (json.dumps(doc, sort_keys=True, indent=2) + '\n').encode('utf-8')


def web_dist_files(web_dist: str | Path) -> dict[str, tuple[int, bytes]]:
    """web/dist/** from a compiled frontend directory: regular files only, safe names, index.html required.

    Modes are fixed (0o644) and names are sorted by the caller, so the archive bytes do not depend on the
    build host. The directory is read, never written; links anywhere in it are refused.
    """
    root = Path(web_dist)
    if root.is_symlink() or not root.is_dir():
        raise ArtifactError(f'web dist must be a real directory: {web_dist}')
    found: dict[str, tuple[int, bytes]] = {}
    total = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames:
            if (Path(dirpath) / name).is_symlink():
                raise ArtifactError(f'web dist contains a link: {name!r}')
        for name in filenames:
            path = Path(dirpath) / name
            if path.is_symlink() or not path.is_file():
                raise ArtifactError(f'web dist entry is not a regular file: {name!r}')
            rel = f'{WEB_DIST_PREFIX}{path.relative_to(root).as_posix()}'
            if not _safe_name(rel):
                raise ArtifactError(f'unsafe web dist name: {rel!r}')
            # Hidden names (.env, .cache/...) never belong in a served bundle; refused here, not left to the archive.
            if any(part.startswith('.') for part in rel[len(WEB_DIST_PREFIX):].split('/')):
                raise ArtifactError(f'web dist has a hidden name: {rel!r}')
            size = path.stat().st_size
            if size > MAX_WEB_FILE_BYTES:
                raise ArtifactError(f'web dist file is larger than {MAX_WEB_FILE_BYTES} bytes: {rel!r}')
            total += size
            if total > MAX_WEB_DIST_BYTES:
                raise ArtifactError(f'web dist is larger than {MAX_WEB_DIST_BYTES} bytes in total')
            found[rel] = (0o644, path.read_bytes())
    if not found:
        raise ArtifactError(f'web dist is empty: {web_dist}')
    if f'{WEB_DIST_PREFIX}index.html' not in found:
        raise ArtifactError(f'web dist has no index.html: {web_dist}')
    return found


def _is_web_tree_entry(name: str) -> bool:
    return name == WEB_PROGRAM_DIR or name.startswith(WEB_PROGRAM_DIR + '/')


def _web_requirement_pins(text: bytes) -> list[dict[str, str]]:
    """name==version pins of web-requirements.txt (hash continuation lines are not pins)."""
    try:
        decoded = text.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise ArtifactError(f'{WEB_REQUIREMENTS} is not UTF-8; cannot describe its pins') from exc
    pins = re.findall(r'^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s\\]+)', decoded, re.MULTILINE)
    return [{'name': name, 'version': version} for name, version in sorted(pins)]


def bundle_doc(tag: str, commit: str, files: dict[str, bytes]) -> dict:
    """BUNDLE.json content: the bundled runtime components, the web requirements and the web/dist digest.

    Built from the archive's own runtime.lock.json, web-requirements.txt and web/dist/** bytes. Pure: the
    same inputs always give the same document, and verify recomputes it to compare.
    """
    runtime = []
    # A release from before the runtime lock has no lock file: it bundles no runtime components, and BUNDLE.json
    # says so. A declared lock that is missing is refused by release_files before this runs.
    if RUNTIME_LOCK in files:
        try:
            lock = json.loads(files[RUNTIME_LOCK].decode('utf-8'))
            components = lock['components']
            for name in sorted(components):
                comp = components[name]
                runtime.append({'name': name, 'version': comp['version'], 'asset': comp['asset'],
                                'archive_sha256': comp['archive_sha256']})
        except (KeyError, TypeError, ValueError, UnicodeDecodeError) as exc:
            raise ArtifactError(f'runtime.lock.json has no usable components for BUNDLE.json: '
                                f'{type(exc).__name__}') from exc
    if WEB_REQUIREMENTS not in files:
        raise ArtifactError(f'{WEB_REQUIREMENTS} is missing; cannot describe the web service dependencies')
    web = {name: data for name, data in files.items() if name.startswith(WEB_DIST_PREFIX)}
    return {
        'schema': 1,
        'tag': tag,
        'commit': commit,
        'runtime': runtime,
        'web_requirements': {'sha256': hashlib.sha256(files[WEB_REQUIREMENTS]).hexdigest(),
                             'pins': _web_requirement_pins(files[WEB_REQUIREMENTS])},
        'web_dist': {'files': len(web), 'sha256': _web_dist_digest(web)},
    }


def _web_dist_digest(web: dict[str, bytes]) -> str:
    """SHA256 of the sorted web/dist/** manifest: the one digest BUNDLE.json and `web-digest` both report."""
    return hashlib.sha256(_manifest_text(web)).hexdigest()


def web_dist_digest(web_dist: str | Path) -> str:
    """The digest BUNDLE.json records for this compiled GUI, computed from the directory without building an archive."""
    return _web_dist_digest({name: data for name, (_, data) in web_dist_files(web_dist).items()})


def release_files(repo: Path, tag: str, commit: str,
                  web_dist: str | Path | None = None) -> dict[str, tuple[int, bytes]]:
    """Every archive member (relative path -> (mode, bytes)) for one tag at one commit, including generated files.

    When the commit declares the web program dir, the compiled frontend must be supplied as web_dist and the
    archive's web/ holds ONLY web/dist/**: the commit's web/ sources, package files and tests are never archived.
    A commit without the declaration keeps its tree unchanged, and web_dist is refused for it.
    """
    _check_tag_commit(tag, commit)
    if _git(repo, 'cat-file', '-t', commit, timeout=30).strip() != b'commit':
        raise ArtifactError(f'{commit} is not a commit object in {repo}')
    # N6: the program set comes from the building commit's own committed lists, so a tree's PROGRAM.json
    # can never disagree with the release_artifacts.py it ships beside.
    lists = _committed_program_lists(repo, commit)
    declares_web = WEB_PROGRAM_DIR in lists['DATA_PROGRAM_DIRS']
    if declares_web and web_dist is None:
        raise ArtifactError(f'{commit} declares the {WEB_PROGRAM_DIR} program dir: supply --web-dist with the compiled frontend')
    if not declares_web and web_dist is not None:
        raise ArtifactError(f'--web-dist was given, but {commit} does not declare the {WEB_PROGRAM_DIR} program dir')
    files: dict[str, tuple[int, bytes]] = {}
    for mode, obj, name in tree_entries(repo, commit):
        if name in GENERATED_FILES:
            raise ArtifactError(f'commit must not contain generated file {name}')
        if _is_web_tree_entry(name):
            # The git tree's web/ (sources, package files, node_modules when present) is never archived. A commit that
            # declares web takes its web/dist from --web-dist. A commit that does not declare web is refused rather than
            # archived: no published tag carries a web/ tree (v1.0.0 to v1.1.1), so refusing changes no shipped bytes,
            # and archiving its sources into a release would be the leak this slice exists to prevent.
            if not declares_web:
                raise ArtifactError(f'{commit} has a {WEB_PROGRAM_DIR}/ tree but does not declare the '
                                    f'{WEB_PROGRAM_DIR} program dir: refusing to archive its sources')
            continue
        files[name] = (0o755 if mode == '100755' else 0o644, _git(repo, 'cat-file', 'blob', obj))
    if declares_web:
        files.update(web_dist_files(web_dist))
        data = {name: content for name, (_, content) in files.items()}
        if RUNTIME_LOCK in lists['DATA_PROGRAM_FILES'] and RUNTIME_LOCK not in data:
            raise ArtifactError(f'{commit} declares {RUNTIME_LOCK} but the commit does not contain it')
        files['BUNDLE.json'] = (0o644, _json_bytes(bundle_doc(tag, commit, data)))
    version = json.dumps({'commit': commit, 'tag': tag}, sort_keys=True).encode('utf-8') + b'\n'
    files['VERSION'] = (0o644, version)
    files['PROGRAM.json'] = (0o644, program_json(lists))
    manifest_source = {name: data for name, (_, data) in files.items()}
    files['MANIFEST.sha256'] = (0o644, _manifest_text(manifest_source))
    return files


def build(repo_dir: str | Path, tag: str, commit: str, out_dir: str | Path,
          web_dist: str | Path | None = None) -> dict[str, Path]:
    """Write autocontroller-<tag>.tar.gz and SHA256SUMS into out_dir. Returns the written paths."""
    repo = Path(repo_dir)
    _check_tag_commit(tag, commit)
    timestamp = int(_git(repo, 'show', '-s', '--format=%ct', commit, timeout=30).strip() or 0)
    files = release_files(repo, tag, commit, web_dist)
    prefix = f'autocontroller-{tag}'
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    archive = out / ARCHIVE_NAME.format(tag=tag)
    tmp = archive.with_name(f'.{archive.name}.tmp')
    dirs = sorted({d for name in files for d in _parents(name)})
    with tmp.open('wb') as raw:
        # mtime=0 and an empty filename keep the gzip header independent of the build host.
        with gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0, compresslevel=9) as gz:
            with tarfile.open(fileobj=gz, mode='w', format=tarfile.PAX_FORMAT) as tar:
                for d in dirs:
                    _add(tar, f'{prefix}/{d}', tarfile.DIRTYPE, b'', 0o755, timestamp)
                for name in sorted(files):
                    mode, data = files[name]
                    _add(tar, f'{prefix}/{name}', tarfile.REGTYPE, data, mode, timestamp)
        raw.flush()
        os.fsync(raw.fileno())
    os.chmod(tmp, 0o644)
    os.replace(tmp, archive)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    sums = out / 'SHA256SUMS'
    sums.write_text(f'{digest}  {archive.name}\n', encoding='utf-8')
    os.chmod(sums, 0o644)
    return {'archive': archive, 'sums': sums}


def _parents(name: str) -> list[str]:
    parts = name.split('/')[:-1]
    return ['/'.join(parts[:i]) for i in range(1, len(parts) + 1)]


def _add(tar: tarfile.TarFile, name: str, kind: bytes, data: bytes, mode: int, mtime: int):
    info = tarfile.TarInfo(name)
    info.type = kind
    info.mode = mode
    info.size = len(data) if kind == tarfile.REGTYPE else 0
    info.mtime = mtime
    info.uid = info.gid = 0
    info.uname = info.gname = ''
    tar.addfile(info, io.BytesIO(data) if kind == tarfile.REGTYPE else None)


# ---- verification -----------------------------------------------------------

def read_archive(path: str | Path, tag: str) -> dict[str, bytes]:
    """Return {relative path: bytes} for regular files under the tag prefix.

    Refuses links, devices, unsafe names, names outside the prefix, duplicates, and archives
    that exceed the member or byte bounds. Nothing is written to disk.
    """
    prefix = f'autocontroller-{tag}/'
    files: dict[str, bytes] = {}
    total = 0
    members = 0
    try:
        with tarfile.open(path, 'r:gz') as tar:
            for member in tar:
                members += 1
                if members > MAX_MEMBERS:
                    raise ArtifactError(f'archive has more than {MAX_MEMBERS} members')
                name = member.name
                if name.rstrip('/') == prefix.rstrip('/') and member.isdir():
                    continue  # the archive root directory itself carries no file
                if not name.startswith(prefix) or not _safe_name(name[len(prefix):]):
                    raise ArtifactError(f'archive member outside {prefix} or unsafe: {name!r}')
                rel = name[len(prefix):]
                if member.isdir():
                    continue
                if not member.isreg():
                    raise ArtifactError(f'archive member is not a regular file or directory: {name!r}')
                if member.size < 0 or total + member.size > MAX_TOTAL_BYTES:
                    raise ArtifactError('archive exceeds the byte bound')
                total += member.size
                if rel in files:
                    raise ArtifactError(f'duplicate archive member: {rel}')
                handle = tar.extractfile(member)
                if handle is None:
                    raise ArtifactError(f'unreadable archive member: {rel}')
                files[rel] = handle.read()
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise ArtifactError(f'cannot read archive {Path(path).name}: {exc}') from exc
    return files


def verify(dist_dir: str | Path, tag: str, commit: str | None = None) -> dict[str, bytes]:
    """Verify SHA256SUMS, the archive, VERSION and MANIFEST.sha256. Returns the archive's files."""
    if not releases.version(tag):
        raise ArtifactError(f'tag must be stable SemVer vX.Y.Z: {tag!r}')
    if commit is not None and not HEX40.fullmatch(commit):
        raise ArtifactError('commit must be a full 40-character lowercase hex SHA')
    dist = Path(dist_dir)
    name = ARCHIVE_NAME.format(tag=tag)
    try:
        lines = (dist / 'SHA256SUMS').read_text(encoding='utf-8').splitlines()
    except OSError as exc:
        raise ArtifactError(f'cannot read SHA256SUMS: {exc}') from exc
    if len(lines) != 1:
        raise ArtifactError('SHA256SUMS must list exactly one archive')
    match = re.fullmatch(r'([0-9a-f]{64})  (\S+)', lines[0])
    if not match or match.group(2) != name:
        raise ArtifactError(f'SHA256SUMS must list exactly {name}')
    archive = dist / name
    try:
        actual = hashlib.sha256(archive.read_bytes()).hexdigest()
    except OSError as exc:
        raise ArtifactError(f'cannot read {name}: {exc}') from exc
    if actual != match.group(1):
        raise ArtifactError(f'{name} does not match SHA256SUMS')
    files = read_archive(archive, tag)
    try:
        version = json.loads(files.get('VERSION', b'').decode('utf-8'))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ArtifactError(f'VERSION is not valid JSON: {exc}') from exc
    if not isinstance(version, dict) or set(version) != {'commit', 'tag'}:
        raise ArtifactError('VERSION must contain exactly tag and commit')
    if version['tag'] != tag:
        raise ArtifactError(f'VERSION tag {version["tag"]!r} does not match {tag}')
    if not HEX40.fullmatch(str(version['commit'])) or (commit is not None and version['commit'] != commit):
        raise ArtifactError('VERSION commit does not match the expected commit')
    verify_manifest(files)
    verify_bundle(files)
    return files


def _declared_dirs(files: dict[str, bytes]) -> tuple[str, ...]:
    """The archive's OWN PROGRAM.json dirs (never this running code's list)."""
    try:
        doc = json.loads(files.get('PROGRAM.json', b'').decode('utf-8'))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ArtifactError(f'PROGRAM.json is not valid JSON: {exc}') from exc
    dirs = doc.get('dirs') if isinstance(doc, dict) else None
    if not isinstance(dirs, list) or not all(isinstance(d, str) for d in dirs):
        raise ArtifactError('PROGRAM.json has no dirs list')
    return tuple(dirs)


def verify_bundle(files: dict[str, bytes]):
    """A declared web program dir must be complete (web/dist/index.html) and its BUNDLE.json must match the archive.

    Recomputes BUNDLE.json from the archive's own bytes and compares it exactly, so a stale or edited bundle
    description, a missing web dist, or a web/ tree that carries sources is refused. The generated files are
    not part of their own description: VERSION, MANIFEST.sha256, PROGRAM.json and BUNDLE.json are excluded.
    """
    if WEB_PROGRAM_DIR not in _declared_dirs(files):
        return
    if f'{WEB_DIST_PREFIX}index.html' not in files:
        raise ArtifactError('archive declares web but has no web/dist/index.html')
    stray = sorted(n for n in files if _is_web_tree_entry(n) and not n.startswith(WEB_DIST_PREFIX))
    if stray:
        raise ArtifactError(f'archive web/ holds files outside web/dist: {stray[0]}')
    if 'BUNDLE.json' not in files:
        raise ArtifactError('archive declares web but has no BUNDLE.json')
    version = json.loads(files['VERSION'].decode('utf-8'))
    covered = {n: d for n, d in files.items() if n not in GENERATED_FILES}
    expected = _json_bytes(bundle_doc(version['tag'], version['commit'], covered))
    if files['BUNDLE.json'] != expected:
        raise ArtifactError('BUNDLE.json does not describe the bundled runtime, web requirements and web/dist')


def verify_manifest(files: dict[str, bytes]):
    """Require MANIFEST.sha256 to cover exactly every other file, with matching SHA256 digests."""
    if 'MANIFEST.sha256' not in files:
        raise ArtifactError('archive has no MANIFEST.sha256')
    covered: dict[str, str] = {}
    for line in files['MANIFEST.sha256'].decode('utf-8').splitlines():
        match = re.fullmatch(r'([0-9a-f]{64})  (.+)', line)
        if not match:
            raise ArtifactError(f'malformed MANIFEST.sha256 line: {line[:80]!r}')
        if match.group(2) in covered:
            raise ArtifactError(f'duplicate MANIFEST entry: {match.group(2)}')
        covered[match.group(2)] = match.group(1)
    expected = {name for name in files if name != 'MANIFEST.sha256'}
    if set(covered) != expected:
        raise ArtifactError('MANIFEST.sha256 must cover exactly every other file in the archive')
    for name, digest in covered.items():
        if hashlib.sha256(files[name]).hexdigest() != digest:
            raise ArtifactError(f'MANIFEST.sha256 mismatch for {name}')


def _lock_from_archive(dist: Path, tag: str) -> dict:
    """runtime.lock.json as carried by the verified archive (never the running checkout's copy)."""
    files = verify(dist, tag)
    if 'runtime.lock.json' not in files:
        raise ArtifactError('archive has no runtime.lock.json')
    try:
        doc = json.loads(files['runtime.lock.json'].decode('utf-8'))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ArtifactError(f'runtime.lock.json is not valid JSON: {exc}') from exc
    if not isinstance(doc, dict) or not isinstance(doc.get('components'), dict):
        raise ArtifactError('runtime.lock.json has no components')
    return doc


def _runtime_entries(dist: Path, tag: str) -> list[dict]:
    """Lock-pinned runtime archives from the verified release archive, with whether each file in dist matches.

    `ok` is True only for a regular file whose size and SHA256 equal the lock pin. Lazy import: this module
    must keep working without managed_runtime (v1-style imports).
    """
    import managed_runtime as mr
    dist = Path(dist)
    try:
        components = mr.validate_lock_doc(_lock_from_archive(dist, tag))
    except mr.ManagedRuntimeError as exc:
        raise ArtifactError(str(exc)) from exc
    entries = []
    for name in mr.COMPONENTS:
        comp = components[name]
        path = dist / comp['asset']
        ok = False
        if path.is_file() and not path.is_symlink():
            data = path.read_bytes()
            ok = len(data) == comp['archive_size'] and hashlib.sha256(data).hexdigest() == comp['archive_sha256']
        entries.append({'asset': comp['asset'], 'url': comp['url'], 'archive_sha256': comp['archive_sha256'],
                        'archive_size': comp['archive_size'], 'ok': ok})
    return entries


def runtime_assets(dist: str | Path, tag: str) -> list[dict]:
    """The runtime archives publish uploads: each must already be in dist and match its lock pin, else refused."""
    entries = _runtime_entries(Path(dist), tag)
    for entry in entries:
        if not entry['ok']:
            raise ArtifactError(f'runtime archive {entry["asset"]} is missing or does not match runtime.lock.json')
    return entries


def fetch_runtime(dist: str | Path, tag: str, *, download=None) -> list[str]:
    """Download each missing or mismatched runtime archive the verified lock pins into dist; SHA256 checked.

    Matching files already in dist are kept. Returns the asset names written.
    """
    import managed_runtime as mr
    dist = Path(dist)
    fetched = []
    for entry in _runtime_entries(dist, tag):
        if entry['ok']:
            continue
        data = (download or mr._default_download)(entry['url'], entry['archive_size'])
        if len(data) != entry['archive_size'] or hashlib.sha256(data).hexdigest() != entry['archive_sha256']:
            raise ArtifactError(f'downloaded {entry["asset"]} does not match runtime.lock.json')
        target = dist / entry['asset']
        if target.is_symlink():
            target.unlink()
        target.write_bytes(data)
        os.chmod(target, 0o644)
        fetched.append(entry['asset'])
    return fetched


def safe_extract(archive: str | Path, dest: str | Path) -> list[str]:
    """Extract the validated members (prefix stripped) into a new or empty dest. Returns written paths."""
    match = re.fullmatch(r'autocontroller-(v\d+\.\d+\.\d+)\.tar\.gz', Path(archive).name)
    if not match or not releases.version(match.group(1)):
        raise ArtifactError(f'archive name must be autocontroller-vX.Y.Z.tar.gz: {Path(archive).name}')
    files = read_archive(archive, match.group(1))
    target = Path(dest)
    if target.exists() and any(target.iterdir()):
        raise ArtifactError(f'extraction destination is not empty: {target}')
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    root = target.resolve()
    written = []
    for name in sorted(files):
        out = (target / name).resolve()
        if root not in out.parents:
            raise ArtifactError(f'extraction escapes destination: {name!r}')
        out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        out.write_bytes(files[name])
        os.chmod(out, 0o600)
        written.append(name)
    return written


# ---- release qualification (network wrapper; tests inject fakes) -------------

def _gh(*args: str) -> str:
    try:
        rc, out, error = github_api.API.run(['gh', *args], timeout=GH_TIMEOUT)
    except github_api.RateLimited:
        raise
    except github_api.CommandError as exc:
        raise ArtifactError(f'gh failed: {exc}') from exc
    if rc:
        raise ArtifactError(f'gh rc={rc}: {error.strip()[:400]}')
    return out


def _gh_json(*args: str):
    try:
        return json.loads(_gh(*args))
    except json.JSONDecodeError as exc:
        raise ArtifactError('gh produced invalid JSON') from exc


def _gh_pages(path: str) -> list:
    data = _gh_json('api', '--method', 'GET', path, '--paginate', '--slurp')
    if not isinstance(data, list) or not all(isinstance(page, list) for page in data):
        raise ArtifactError('gh api pagination output is not an array of arrays')
    rows = [row for page in data for row in page]
    if len(rows) > 1000:
        raise ArtifactError('GitHub collection exceeds the safety limit; refusing truncated decision')
    return rows


def qualify(repo: str, tag: str, sha: str, repo_dir: Path = Path('.')) -> list[str]:
    if not HEX40.fullmatch(sha or ''):
        return ['candidate sha must be a full 40-character lowercase hex SHA']
    git = lambda *a: subprocess.run(['git', '-C', str(repo_dir), *a], capture_output=True, timeout=GIT_TIMEOUT, check=False)
    ancestry = git('merge-base', '--is-ancestor', sha, 'origin/main')
    if ancestry.returncode not in (0, 1):
        raise ArtifactError(f'merge-base failed for {sha}..origin/main')
    previous = releases.latest_release(repo, _gh_pages, exclude_tag=tag)
    previous_tag = previous['tag_name'] if previous else None
    # The product qualification for feature releases is AutoController's own VM suite. Managed
    # repositories keep their own gates; this CLI only enforces AutoController's workflow.
    return releases.qualify_release(
        repo, tag, sha, previous_tag=previous_tag, on_main=ancestry.returncode == 0,
        gh_json=lambda *a: _gh_json(*a),
        qualification=(releases.VM_LIFECYCLE_WORKFLOW, releases.VM_JOBS))


# ---- CLI -------------------------------------------------------------------------

# ---- publication (release job only) ------------------------------------------------
# Every gh call here is a plain argv with a timeout; nothing relies on gh --jq or --slurp
# combined. A draft that fails a check is deleted while it is still a draft. A release GitHub already made
# public is never deleted by this code; the failure is reported with its id.

def _release_id(row) -> int:
    rid = row.get('id') if isinstance(row, dict) else None
    if not isinstance(rid, int) or isinstance(rid, bool) or rid <= 0:
        raise ArtifactError('release listing has no valid id')
    return rid


def _tagged(rows: list, tag: str, *, draft: bool) -> list[dict]:
    return [r for r in rows if isinstance(r, dict) and r.get('tag_name') == tag and bool(r.get('draft')) is draft]


def _discard_draft(repo: str, release_id: int):
    _gh('api', '--method', 'DELETE', f'repos/{repo}/releases/{release_id}')


def _is_still_draft(repo: str, release_id: int) -> bool:
    """Re-read one release by ID. Raises if the state cannot be read: callers then do not delete."""
    detail = _gh_json('api', f'repos/{repo}/releases/{release_id}')
    if not isinstance(detail, dict) or not isinstance(detail.get('draft'), bool):
        raise ArtifactError(f'release {release_id} state is not readable')
    return detail['draft']


def _created_drafts(repo: str, tag: str) -> list[dict]:
    """Drafts for the tag after `gh release create`. The listing can lag the create, so it is retried
    a few times before the count is judged; a missing draft after the retries is reported, not guessed."""
    rows: list[dict] = []
    for attempt in range(CREATE_LIST_ATTEMPTS):
        rows = _tagged(_gh_pages(f'repos/{repo}/releases?per_page=100'), tag, draft=True)
        if rows:
            return rows
        if attempt + 1 < CREATE_LIST_ATTEMPTS:
            time.sleep(CREATE_LIST_PAUSE_SECONDS)
    return rows


def _verify_draft(repo: str, release_id: int, expected: dict[str, str]):
    """Exactly the expected assets, each with a GitHub digest equal to the local SHA256."""
    detail = _gh_json('api', f'repos/{repo}/releases/{release_id}')
    assets = detail.get('assets') if isinstance(detail, dict) else None
    if not isinstance(assets, list) or len(assets) != len(expected) or \
            sorted(str(a.get('name')) for a in assets if isinstance(a, dict)) != sorted(expected):
        raise ArtifactError(f'draft {release_id} must have exactly the release assets: {", ".join(sorted(expected))}')
    for asset in assets:
        name = asset.get('name')
        digest = asset.get('digest')
        if not isinstance(digest, str) or not digest:
            raise ArtifactError(f'asset {name} has no GitHub digest')
        if digest != f'sha256:{expected[name]}':
            raise ArtifactError(f'asset {name} digest does not match the local SHA256')


def publish(repo: str, tag: str, dist_dir: str | Path, *, notes_file: str) -> str:
    """Create a draft by release ID, verify it, then publish it by ID.

    Order: refuse an existing published release; delete stale drafts for the tag; create the
    draft with the source archive, SHA256SUMS and the lock-pinned runtime
    archives; verify exactly those assets and their digests; un-draft. Release
    eligibility is decided before the workflow runs (Project membership and open work in the
    controller, technical checks in `qualify`), so publish makes no Issues call. A failure after the
    draft exists deletes that draft only while it is still a draft; a release that is already public
    is reported and never deleted here.
    """
    if not releases.version(tag):
        raise ArtifactError(f'tag must be stable SemVer vX.Y.Z: {tag!r}')
    # Notes are validated before any GitHub call: an unreadable, empty or placeholder message never publishes.
    try:
        notes_text = Path(notes_file).read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        raise ArtifactError(f'cannot read release notes {notes_file}: {exc}') from exc
    if not releases.notes_content(notes_text):
        raise ArtifactError(f'release notes for {tag} have no meaningful content; refusing to publish a placeholder')
    dist = Path(dist_dir)
    archive = ARCHIVE_NAME.format(tag=tag)
    expected: dict[str, str] = {}
    for name in (archive, 'SHA256SUMS'):
        try:
            expected[name] = hashlib.sha256((dist / name).read_bytes()).hexdigest()
        except OSError as exc:
            raise ArtifactError(f'cannot read {name}: {exc}') from exc
    # The runtime archives the verified release archive's own lock names. Each must be present in dist and
    # match its lock digest before any GitHub call: a missing or wrong archive never reaches the draft.
    for asset in runtime_assets(dist, tag):
        expected[asset['asset']] = asset['archive_sha256']
    listing = _gh_pages(f'repos/{repo}/releases?per_page=100')
    if _tagged(listing, tag, draft=False):
        raise ArtifactError(f'a published release for {tag} already exists; refusing to replace it')
    for row in _tagged(listing, tag, draft=True):
        _discard_draft(repo, _release_id(row))
    upload = [str(dist / name) for name in sorted(expected)]
    _gh('release', 'create', tag, '--repo', repo, '--verify-tag', '--draft', '--notes-file', str(notes_file),
        *upload)
    drafts = _created_drafts(repo, tag)
    if len(drafts) != 1:
        for row in drafts:
            _discard_draft(repo, _release_id(row))
        raise ArtifactError(f'expected exactly one draft for {tag}, found {len(drafts)}')
    rid = _release_id(drafts[0])
    try:
        _verify_draft(repo, rid, expected)
        _gh('api', '-X', 'PATCH', f'repos/{repo}/releases/{rid}', '-F', 'draft=false')
    except ArtifactError as exc:
        # N5: delete only a release that is still a draft. If the undraft PATCH reached GitHub and then
        # failed locally, the release is already public and must not be deleted here; it is reported.
        try:
            still_draft = _is_still_draft(repo, rid)
        except ArtifactError as cleanup:
            # Unknown state: a release that may already be public is never deleted blind. It is reported.
            raise ArtifactError(f'{exc}; could not confirm the state of release {rid} ({cleanup}); '
                                'inspect it: delete it only if it is still a draft') from exc
        if not still_draft:
            raise ArtifactError(f'{exc}; release {rid} is ALREADY PUBLIC (undraft reached GitHub); '
                                'inspect it before doing anything else') from exc
        try:
            _discard_draft(repo, rid)
        except ArtifactError as cleanup:
            raise ArtifactError(f'{exc}; also could not delete draft {rid}: {cleanup}; '
                                f'delete it manually with `gh api -X DELETE repos/{repo}/releases/{rid}`') from exc
        raise
    return f'published {tag} as release {rid} after verifying {len(expected)} assets'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    b = sub.add_parser('build')
    b.add_argument('--repo', required=True)
    b.add_argument('--tag', required=True)
    b.add_argument('--commit', required=True)
    b.add_argument('--out', required=True)
    b.add_argument('--web-dist', help='compiled frontend (web/dist) required when the commit declares the web dir')
    w = sub.add_parser('web-digest')
    w.add_argument('--web-dist', required=True)
    v = sub.add_parser('verify')
    v.add_argument('--dist', required=True)
    v.add_argument('--tag', required=True)
    v.add_argument('--commit')
    q = sub.add_parser('qualify')
    q.add_argument('--repo', required=True)
    q.add_argument('--tag', required=True)
    q.add_argument('--sha', required=True)
    q.add_argument('--checkout', default='.')
    f = sub.add_parser('fetch-runtime')
    f.add_argument('--dist', required=True)
    f.add_argument('--tag', required=True)
    p = sub.add_parser('publish')
    p.add_argument('--repo', required=True)
    p.add_argument('--tag', required=True)
    p.add_argument('--dist', required=True)
    p.add_argument('--notes-file', required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == 'publish':
            print(publish(args.repo, args.tag, args.dist, notes_file=args.notes_file))
            return 0
        if args.command == 'build':
            paths = build(args.repo, args.tag, args.commit, args.out, args.web_dist)
            print(paths['sums'].read_text(encoding='utf-8'), end='')
            return 0
        if args.command == 'web-digest':
            print(web_dist_digest(args.web_dist))
            return 0
        if args.command == 'verify':
            verify(args.dist, args.tag, args.commit)
            print(f'verified {ARCHIVE_NAME.format(tag=args.tag)}')
            return 0
        if args.command == 'fetch-runtime':
            for name in fetch_runtime(args.dist, args.tag):
                print(f'fetched {name}')
            return 0
        errors = qualify(args.repo, args.tag, args.sha, Path(args.checkout))
        for error in errors:
            print(f'release blocked: {error}', file=sys.stderr)
        if errors:
            return 1
        print(f'release {args.tag} qualified at {args.sha}')
        return 0
    except github_api.RateLimited as exc:
        print(f'release_artifacts: temporary GitHub failure: {exc}. Wait until the cooldown ends; '
              'inspect the release before retrying.', file=sys.stderr)
        return 1
    except (ArtifactError, ValueError) as exc:
        print(f'release_artifacts: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
