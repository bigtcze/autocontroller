#!/usr/bin/env python3
"""Managed OpenCode/Engram runtime launcher (issue #117).

Runs the pinned OpenCode, Engram and ast-grep packages from ``runtime/`` under the checkout or
install root, isolated from personal OpenCode installs: a dedicated HOME/XDG tree under
the runtime state directory, an inline config with no floating plugins and no auto-update,
and a per-runtime server password. Stdlib only.

Commands: ``runtime serve|install|fetch|verify|status`` (launcher-owned), ``api`` and
``run`` (client passthrough to the running server), anything else exec's the pinned
OpenCode binary with the managed environment.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOCK_NAME = 'runtime.lock.json'
COMPONENTS = ('opencode', 'engram', 'ast-grep', 'jsonc-parser', 'oh-my-opencode-slim')
# Tree components are npm package tarballs (member `package`), installed as a whole directory. Their pin is the
# installed tree, not one executable: binary_sha256 is _tree_digest() and binary_size the total bytes of its files.
TREE_COMPONENTS = frozenset({'jsonc-parser', 'oh-my-opencode-slim'})
# A tree's own packages, copied into its node_modules at install from the verified installed dependency. The OMO
# server imports jsonc-parser statically (it is the only non-builtin static import in dist/server); its other
# runtime dependencies are reached only through createRequire at run time and are not bundled.
TREE_DEPENDENCIES = {'oh-my-opencode-slim': ('jsonc-parser',)}
TREE_MEMBER = 'package'
TREE_MEMBER_PREFIX = TREE_MEMBER + '/'
NPM_URL_PREFIX = 'https://registry.npmjs.org/'
MAX_TREE_BYTES = 64 * 1024 * 1024
PLATFORM = 'linux-amd64'
SCHEMA = 1
HEX64 = re.compile(r'[0-9a-f]{64}')
LOCK_KEYS = frozenset({'version', 'tag', 'source', 'commit', 'asset', 'url', 'archive_sha256', 'archive_size',
                       'member', 'binary_sha256', 'binary_size', 'license', 'license_file'})
DOWNLOAD_TIMEOUT = 300
HTTP_TIMEOUT = 10
SERVE_START_TIMEOUT = 60
USER_AGENT = 'autocontroller-managed-runtime'
MAX_MEMBER_BYTES = 1024 * 1024 * 1024
ENV_STATE = 'AUTOCONTROLLER_RUNTIME_STATE'
ENV_PORT = 'AUTOCONTROLLER_RUNTIME_PORT'
ENV_DB = 'AUTOCONTROLLER_DB'
AST_GREP_TOOLS_NAME = 'ast_grep_tools.py'
# The pinned oh-my-opencode-slim tree: the plugin that defines the five agent roles (issue #346).
OMO_COMPONENT = 'oh-my-opencode-slim'
# MCP server names the managed config owns. An operator entry under any of them is refused (single source). `task` stays
# reserved though no managed server uses it: OMO's permission rules match `task_*`, and an MCP tool is named
# `<server>_<tool>`, so an operator server named `task` would fall under the orchestrator-only task_status/task_cancel rules.
MANAGED_MCP_NAMES = frozenset({'task', 'ast_grep'})
# Remote MCP servers written into a new managed config (issue #123; gh_grep is issue #141). Remote servers run no local
# process. Existing managed configs are never rewritten, so an administrator's edits and removals persist.
DEFAULT_MCP_SERVERS = {
    'exa': {'type': 'remote', 'url': 'https://mcp.exa.ai/mcp'},
    'context7': {'type': 'remote', 'url': 'https://mcp.context7.com/mcp'},
    'gh_grep': {'type': 'remote', 'url': 'https://mcp.grep.app'},
}
SHELL_NAME = 'managed-runtime-shell'
PASSTHROUGH_REFUSED = frozenset({'serve', 'web', 'service', 'upgrade', 'uninstall'})
EXIT_UNAVAILABLE = 69
# #127 slice 2 F3: the wrapper's pause exit. A native role has no usable model, so the run was refused before any
# marker, session or model request. The controller treats it as a pause (no failure, backoff, budget, handoff or
# GitHub write) and rechecks on its normal poll. Defined here, once, for both the wrapper and the controller.
PAUSE_EXIT = 76
# The first listening line printed by `opencode serve`; the URL is the loopback address it reports.
LISTEN_RE = re.compile(r'server listening on (http://127\.0\.0\.1:\d+)')
LOOPBACK_URL = re.compile(r'http://127\.0\.0\.1:\d+')
# Environment names whose original values are kept so managed-runtime-shell can restore them for tools.
RESTORED_ENV = ('HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_STATE_HOME', 'XDG_CACHE_HOME')
# The server environment is an allow-list: only these names reach the pinned OpenCode server.
# Everything else is dropped, including provider, cloud and forge credentials. The caller's value of
# every dropped name is written only to the private tool-env file (mode 0600, state dir), which
# managed-runtime-shell sources so tool commands (git, gh, mise) keep their credentials; the server
# process never receives those values.
SERVER_ENV_ALLOW = frozenset({
    # ENV_STATE (a path, not a credential) lets managed-runtime-shell find the private tool-env file.
    'AUTOCONTROLLER_RUNTIME_STATE',
    # The owning unit name (set by autocontroller-runtime.service). managed-runtime-shell puts each command in a scope
    # bound to it (issue #362) and unsets it, so no command inherits it.
    'AUTOCONTROLLER_COMMAND_OWNER',
    'PATH', 'LANG', 'TZ', 'TERM', 'USER', 'LOGNAME', 'SHELL', 'TMPDIR', 'TEMP', 'TMP',
    'LD_LIBRARY_PATH', 'SSL_CERT_FILE', 'SSL_CERT_DIR', 'REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE',
    'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY', 'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy',
})
SERVER_ENV_ALLOW_PREFIXES = ('LC_',)
# Credential rule (one definition in this module, used for both the server env and tool-env): such values
# are never written anywhere managed by this runtime. managed-runtime-shell repeats a defence-in-depth subset
# of it. Tools rely on HOME-based logins (onboarding refuses GH_TOKEN).
CREDENTIAL_ENV_RE = re.compile(r'(API_KEY|TOKEN|SECRET|PASSWORD|PASSWD|ACCESS_KEY|PRIVATE_KEY|CREDENTIAL)')
CREDENTIAL_ENV_PREFIXES = ('AWS_', 'AZURE_', 'GOOGLE_APPLICATION_CREDENTIALS', 'ANTHROPIC_', 'OPENAI_',
                           'OPENROUTER_', 'VERTEX')
CREDENTIAL_ENV_EXACT = frozenset({'GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN', 'GITHUB_ENTERPRISE_TOKEN'})


def is_credential_env(name: str) -> bool:
    return (name in CREDENTIAL_ENV_EXACT or name.startswith(CREDENTIAL_ENV_PREFIXES)
            or CREDENTIAL_ENV_RE.search(name) is not None)


class ManagedRuntimeError(Exception):
    """Any refusal of the managed runtime: one clear line, nonzero exit from the CLI."""


class _Unavailable(ManagedRuntimeError):
    """No live managed server for a client command: exit 69, and the client is never spawned."""


def _default_download(url: str, limit: int) -> bytes:
    """Bounded HTTPS read of one release asset (archive_size + 1 bytes at most)."""
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response:
            data = response.read(limit + 1)
    except OSError as exc:
        raise ManagedRuntimeError(f'download failed: {exc}') from exc
    return data


def _fail(message: str):
    raise ManagedRuntimeError(message)


def _safe_member(value, origin: str) -> str:
    if not isinstance(value, str) or not value or value in ('.', '..') or '/' in value or '\\' in value:
        _fail(f'{origin}: member must be one plain file name')
    return value


def _check_component(name: str, comp, root: Path | None) -> dict:
    if not isinstance(comp, dict) or set(comp) != LOCK_KEYS:
        _fail(f'{name}: lock entry must have exactly the documented keys')
    origin = f'{name} lock entry'
    version, tag = comp['version'], comp['tag']
    if not isinstance(version, str) or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version):
        _fail(f'{origin}: version must be X.Y.Z')
    # A bare version tag is allowed only where the url names it (ast-grep is tagged 0.51.4); every other component
    # uses v{version}.
    bare_ok = isinstance(comp.get('url'), str) and f'/releases/download/{version}/' in comp['url']
    if tag != f'v{version}' and not (bare_ok and tag == version):
        _fail(f'{origin}: tag must equal v{version}, or the bare {version} when its url names that tag')
    for key in ('archive_sha256', 'binary_sha256'):
        if not isinstance(comp[key], str) or not HEX64.fullmatch(comp[key]):
            _fail(f'{origin}: {key} must be 64 lowercase hex digits')
    for key in ('archive_size', 'binary_size'):
        size = comp[key]
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            _fail(f'{origin}: {key} must be a positive integer')
    asset = comp['asset']
    if not isinstance(asset, str) or not asset or '/' in asset or asset in ('.', '..'):
        _fail(f'{origin}: asset must be one plain file name')
    url = comp['url']
    if name in TREE_COMPONENTS:
        if asset != f'{name}-{version}.tgz' or url != f'{NPM_URL_PREFIX}{name}/-/{asset}':
            _fail(f'{origin}: url must be the official npm tarball {NPM_URL_PREFIX}{name}/-/{name}-{version}.tgz')
    elif not isinstance(url, str) or not url.startswith('https://github.com/') or '/releases/download/' not in url \
            or not url.endswith('/' + asset):
        _fail(f'{origin}: url must be a github.com release-download URL ending in the asset name')
    _safe_member(comp['member'], origin)
    if (name in TREE_COMPONENTS) != (comp['member'] == TREE_MEMBER):
        _fail(f'{origin}: member must be {TREE_MEMBER!r} for an npm package tree and the binary name otherwise')
    license_file = comp['license_file']
    if not isinstance(license_file, str) or not license_file.startswith('licenses/') \
            or '..' in license_file.split('/') or (root is not None and not (root / license_file).is_file()):
        _fail(f'{origin}: license_file must be an existing file under licenses/')
    return comp


def validate_lock_doc(doc, root: Path | None = None) -> dict:
    """Validate a parsed lock document; return its components. `root=None` skips the on-disk license check.

    Used for the checkout's own lock (root given) and for the lock a verified release archive carries
    (root None: the archive is the source, its licenses are not on disk).
    """
    if not isinstance(doc, dict) or set(doc) != {'schema', 'platform', 'components'}:
        _fail(f'{LOCK_NAME} must have exactly schema, platform and components')
    if doc['schema'] != SCHEMA or doc['platform'] != PLATFORM:
        _fail(f'{LOCK_NAME} must be schema {SCHEMA} for {PLATFORM}')
    components = doc['components']
    if not isinstance(components, dict) or set(components) != set(COMPONENTS):
        _fail(f'{LOCK_NAME} must list exactly {", ".join(COMPONENTS)}')
    for name in COMPONENTS:
        _check_component(name, components[name], root)
    return components


def load_lock(root: Path = ROOT) -> dict:
    """Strictly validate runtime.lock.json (schema 1, linux-amd64, exactly the pinned COMPONENTS)."""
    path = Path(root) / LOCK_NAME
    try:
        doc = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManagedRuntimeError(f'cannot read {LOCK_NAME}: {exc}') from exc
    validate_lock_doc(doc, Path(root))
    return doc


def _component_lock(lock: dict | None, component: str, root: Path) -> dict:
    if component not in COMPONENTS:
        _fail(f'unknown component: {component}')
    return (lock or load_lock(root))['components'][component]


def package_dir(component: str, root: Path = ROOT, lock: dict | None = None) -> Path:
    comp = _component_lock(lock, component, root)
    return Path(root) / 'runtime' / f'{component}-{comp["version"]}-{comp["binary_sha256"][:12]}'


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _check_binary(component: str, comp: dict, path: Path, verify: bool) -> Path:
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise ManagedRuntimeError(f'{component} is not installed: {path}') from exc
    if not stat.S_ISREG(info.st_mode):
        _fail(f'{component} binary is not a regular non-symlink file: {path}')
    if info.st_size != comp['binary_size']:
        _fail(f'{component} binary has the wrong size: {path}')
    if not os.access(path, os.X_OK):
        _fail(f'{component} binary is not executable: {path}')
    if verify and _sha256_file(path) != comp['binary_sha256']:
        _fail(f'{component} binary fails its pinned SHA256: {path}')
    return path


def _tree_manifest(root: Path, *, hashes: bool) -> tuple[list[str], int]:
    """(sorted manifest lines, total file bytes) of an installed npm tree.

    One line per entry under root: `dir <rel>` for a directory and `file <sha256> <size> <rel>` for a regular file
    (sha256 is `-` when hashes is False). A link, device or any other non-regular entry is refused, so the manifest
    lists every file and directory that is there, and a missing, altered or extra entry changes it.
    """
    lines, total = [], 0

    def unreadable(exc):
        raise ManagedRuntimeError(f'cannot read installed tree {root}: {exc}') from exc

    for current, dirs, files in os.walk(root, followlinks=False, onerror=unreadable):
        for name in dirs + files:
            path = Path(current, name)
            rel = path.relative_to(root).as_posix()
            info = os.lstat(path)
            if name in dirs and stat.S_ISDIR(info.st_mode):
                lines.append(f'dir {rel}\n')
            elif name in files and stat.S_ISREG(info.st_mode):
                # One manifest line per entry: a newline in a name would make two entries read as one.
                if '\n' in rel or '\r' in rel:
                    _fail(f'installed tree has a file name with a line break: {path!r}')
                total += info.st_size
                digest = _sha256_file(path) if hashes else '-'
                lines.append(f'file {digest} {info.st_size} {rel}\n')
            else:
                _fail(f'installed tree contains a link or a non-regular entry: {path}')
    return sorted(lines), total


def _tree_digest(lines: list[str]) -> str:
    return hashlib.sha256(''.join(lines).encode('utf-8')).hexdigest()


def _check_tree(component: str, comp: dict, path: Path, verify: bool) -> Path:
    """An installed npm tree is the directory whose manifest matches the pin (binary_size, and with verify the digest)."""
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise ManagedRuntimeError(f'{component} is not installed: {path}') from exc
    if not stat.S_ISDIR(info.st_mode):
        _fail(f'{component} package is not a regular directory: {path}')
    lines, total = _tree_manifest(path, hashes=verify)
    if total != comp['binary_size']:
        _fail(f'{component} package has the wrong size: {path}')
    if verify and _tree_digest(lines) != comp['binary_sha256']:
        _fail(f'{component} package fails its pinned tree digest (a file is missing, altered or extra): {path}')
    return path


def _check_package(component: str, comp: dict, package: Path, *, verify: bool) -> Path:
    """The installed form of one component: its executable, or the package directory of an npm tree."""
    if component in TREE_COMPONENTS:
        return _check_tree(component, comp, package, verify)
    return _check_binary(component, comp, package / component, verify)


def installed(component: str, root: Path = ROOT, *, verify: bool = False) -> Path:
    """The installed form of a component (binary, or npm tree directory); verify checks its pinned digest."""
    root = Path(root)
    lock = load_lock(root)
    return _check_package(component, _component_lock(lock, component, root), package_dir(component, root, lock),
                          verify=verify)


def _verify_all(root: Path) -> None:
    """Every pinned component, installed and matching its digest; the launcher's gate before any start."""
    for name in COMPONENTS:
        if name in TREE_COMPONENTS:
            installed(name, root, verify=True)
        else:
            binary(name, root, verify=True)


def binary(component: str, root: Path = ROOT, *, verify: bool = False) -> Path:
    """The installed binary of a component; refuses anything but the exact pinned regular executable."""
    if component in TREE_COMPONENTS:
        _fail(f'{component} is an npm package tree, not a binary')
    return installed(component, root, verify=verify)


def _archive_bytes(comp: dict, archives: Path | None, download) -> bytes:
    """The release archive bytes, checked against the pinned size and SHA256 before any parsing."""
    limit = comp['archive_size']
    if archives is not None:
        path = Path(archives) / comp['asset']
        try:
            if path.is_symlink() or not path.is_file():
                _fail(f'archive is not a regular file: {path}')
            with open(path, 'rb') as handle:
                data = handle.read(limit + 1)
        except OSError as exc:
            raise ManagedRuntimeError(f'cannot read archive {path}: {exc}') from exc
    else:
        data = download(comp['url'], limit)
    if len(data) != limit or hashlib.sha256(data).hexdigest() != comp['archive_sha256']:
        _fail(f'{comp["asset"]} does not match the pinned archive size and SHA256')
    return data


def _extract_member(data: bytes, comp: dict, dest: Path) -> None:
    """Write only the regular file named `member` from the release archive (tar.gz or zip)."""
    if comp['asset'].endswith('.zip'):
        _extract_zip_member(data, comp, dest)
        return
    import io
    found = None
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as tar:
            for member in tar:
                name = member.name[2:] if member.name.startswith('./') else member.name
                if name != comp['member']:
                    continue
                if found is not None:
                    _fail(f'duplicate archive member: {comp["member"]}')
                if not member.isreg():
                    _fail(f'archive member is not a regular file: {comp["member"]}')
                if member.size != comp['binary_size'] or member.size > MAX_MEMBER_BYTES:
                    _fail(f'archive member has the wrong size: {comp["member"]}')
                found = member
            if found is None:
                _fail(f'archive has no member {comp["member"]}')
            handle = tar.extractfile(found)
            if handle is None:
                _fail(f'unreadable archive member: {comp["member"]}')
            with open(dest, 'wb') as out:
                shutil.copyfileobj(handle, out, 1024 * 1024)
    except (tarfile.TarError, EOFError) as exc:
        raise ManagedRuntimeError(f'cannot read {comp["asset"]}: {exc}') from exc


def _tree_wanted(name: str, rel: str) -> bool:
    """The npm tarball files a tree installs, per package. Nothing else is written; the tree digest covers what is kept.

    oh-my-opencode-slim: package.json, dist/** and each bundled skill's SKILL.md, which the plugin reads at run time.
    jsonc-parser: package.json and lib/** (its `main` is lib/umd/main.js; lib/** is its complete build output).
    """
    if rel == 'package.json':
        return True
    if name == 'jsonc-parser':
        return rel.startswith('lib/')
    if rel.startswith('dist/'):
        return True
    parts = rel.split('/')
    return len(parts) == 4 and parts[:2] == ['src', 'skills'] and parts[3] == 'SKILL.md'


def _extract_tree(name: str, data: bytes, dest: Path) -> None:
    """Write the run-time files of an npm package tarball under dest (a new, empty directory).

    Every member must be a regular file or a directory under the single `package/` prefix; a link, device, traversal,
    absolute or backslash name, a duplicate, or an oversized member refuses the whole archive. Only the files
    _tree_wanted names are written.
    """
    import io
    seen: set[str] = set()
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as tar:
            for member in tar:
                path = member.name[2:] if member.name.startswith('./') else member.name
                if path == TREE_MEMBER and member.isdir():
                    continue
                if not path.startswith(TREE_MEMBER_PREFIX) or '\\' in path or path.startswith('/'):
                    _fail(f'archive member is outside the package prefix: {member.name!r}')
                rel = path[len(TREE_MEMBER_PREFIX):]
                if any(part in ('', '.', '..') for part in rel.split('/')):
                    _fail(f'archive member has an unsafe path: {member.name!r}')
                if member.isdir():
                    continue
                if not member.isreg():
                    _fail(f'archive member is not a regular file: {member.name!r}')
                if rel in seen:
                    _fail(f'duplicate archive member: {member.name!r}')
                seen.add(rel)
                if not _tree_wanted(name, rel):  # `name` is the component (the parameter), never the member
                    continue
                if member.size > MAX_MEMBER_BYTES:
                    _fail(f'archive member is too large: {member.name!r}')
                total += member.size
                if total > MAX_TREE_BYTES:
                    _fail('package tree exceeds its size limit')
                handle = tar.extractfile(member)
                if handle is None:
                    _fail(f'unreadable archive member: {member.name!r}')
                target = dest / rel
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with open(target, 'wb') as out:
                    shutil.copyfileobj(handle, out, 1024 * 1024)
                os.chmod(target, 0o600)
    except (tarfile.TarError, EOFError, OSError) as exc:  # OSError: a member path that clashes with an earlier file
        raise ManagedRuntimeError(f'cannot read package archive: {exc}') from exc


def _extract_zip_member(data: bytes, comp: dict, dest: Path) -> None:
    """Write only the regular file named `member` from the zip; other members are ignored (same rules as tar)."""
    import io
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            matches = [info for info in zf.infolist() if info.filename == comp['member']]
            if not matches:
                _fail(f'archive has no member {comp["member"]}')
            if len(matches) > 1:
                _fail(f'duplicate archive member: {comp["member"]}')
            info = matches[0]
            mode = info.external_attr >> 16
            if info.is_dir() or (mode and not stat.S_ISREG(mode)):
                _fail(f'archive member is not a regular file: {comp["member"]}')
            if info.file_size != comp['binary_size'] or info.file_size > MAX_MEMBER_BYTES:
                _fail(f'archive member has the wrong size: {comp["member"]}')
            with zf.open(info) as handle, open(dest, 'wb') as out:
                shutil.copyfileobj(handle, out, 1024 * 1024)
    except (zipfile.BadZipFile, EOFError, NotImplementedError) as exc:
        raise ManagedRuntimeError(f'cannot read {comp["asset"]}: {exc}') from exc


def _install_tree(name: str, root: Path, lock: dict, data: bytes, target: Path, staging: Path) -> None:
    """Build one npm tree in staging (the package directory, not yet final) and check it against its pin."""
    comp = lock['components'][name]
    _extract_tree(name, data, staging)
    for dep in TREE_DEPENDENCIES.get(name, ()):
        dep_dir = package_dir(dep, target, lock)
        # The dependency is installed (and verified) before this tree: its files go under node_modules/<dep>.
        _check_tree(dep, lock['components'][dep], dep_dir, verify=True)
        shutil.copytree(dep_dir, staging / 'node_modules' / dep, symlinks=False)
    if not (staging / 'package.json').is_file():
        _fail(f'{name} package has no package.json')
    shutil.copyfile(Path(root) / comp['license_file'], staging / 'LICENSE')
    lines, total = _tree_manifest(staging, hashes=True)
    if total != comp['binary_size'] or _tree_digest(lines) != comp['binary_sha256']:
        _fail(f'{name} package fails its pinned tree digest')


def _install_component(name: str, root: Path, lock: dict, archives, download, target: Path) -> bool:
    """Install one pinned component under target/runtime; return False when an already-verified package is kept.

    The lock and the license files come from root (the launcher's own tree); packages go under target. A tree's
    dependencies are installed first (listed earlier in COMPONENTS).
    """
    comp = lock['components'][name]
    try:
        _check_package(name, comp, package_dir(name, target, lock), verify=True)
        return False
    except ManagedRuntimeError:
        pass
    runtime_dir = Path(target) / 'runtime'
    # The archive is checked before anything is created under target.
    data = _archive_bytes(comp, archives, download)
    runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='.stage-', dir=runtime_dir))
    try:
        os.chmod(staging, 0o700)
        if name in TREE_COMPONENTS:
            build = staging / 'package'
            build.mkdir(mode=0o700)
            _install_tree(name, root, lock, data, target, build)
        else:
            _extract_member(data, comp, staging / name)
            os.chmod(staging / name, 0o700)
            if _sha256_file(staging / name) != comp['binary_sha256']:
                _fail(f'{name} binary fails its pinned SHA256')
            shutil.copyfile(Path(root) / comp['license_file'], staging / 'LICENSE')
            build = staging
        final = package_dir(name, target, lock)
        if final.is_dir() and not final.is_symlink():
            shutil.rmtree(final)
        elif final.is_symlink() or final.exists():
            final.unlink()
        os.rename(build, final)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return True


def install(root: Path = ROOT, archives=None, *, components=COMPONENTS, download=_default_download,
            target: Path | None = None) -> list[str]:
    """Install the pinned packages under target/runtime (target defaults to root); returns the names installed now.

    The lock and licenses are read from root, so a staged tree can install packages into the live install root
    before it is swapped in. `archives` is a directory holding each lock asset by its file name; without it the
    lock URLs are downloaded. Nothing outside target/runtime is written.
    """
    root = Path(root)
    target = root if target is None else Path(target)
    if isinstance(components, str) or not set(components) <= set(COMPONENTS):
        _fail(f'components must be a subset of {", ".join(COMPONENTS)}')
    lock = load_lock(root)
    installed = []
    runtime_dir = target / 'runtime'
    created = not runtime_dir.exists()
    try:
        for name in COMPONENTS:
            if name in components and _install_component(name, root, lock, archives, download, target):
                installed.append(name)
    except BaseException:
        # A refused install leaves no trace: runtime/ goes only when this call created it, so a half-installed
        # first component is removed with a refused second one.
        if created:
            shutil.rmtree(runtime_dir, ignore_errors=True)
        raise
    return installed


def fetch(out_dir: Path, *, download=_default_download) -> list[Path]:
    """Download each locked archive into out_dir under its asset name, verified before it is kept."""
    root = ROOT
    lock = load_lock(root)
    out = Path(out_dir)
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    written = []
    for name in COMPONENTS:
        comp = lock['components'][name]
        data = _archive_bytes(comp, None, download)
        dest = out / comp['asset']
        tmp = out / f'.{comp["asset"]}.tmp'
        tmp.write_bytes(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, dest)
        written.append(dest)
    return written


def runtime_base(root: Path = ROOT) -> Path:
    """The runtime state directory path, without creating anything: AUTOCONTROLLER_RUNTIME_STATE or root/state/runtime."""
    override = os.environ.get(ENV_STATE)
    if override is not None:
        if not os.path.isabs(override):
            _fail(f'{ENV_STATE} must be an absolute path')
        return Path(override)
    return Path(root) / 'state' / 'runtime'


def state_dir(root: Path = ROOT) -> Path:
    """Runtime state: AUTOCONTROLLER_RUNTIME_STATE (absolute) or root/state/runtime; 0700 dirs.

    The managed config dir and the isolated home are chmodded and written through, so each must be a real directory
    inside the base (omo_config's containment check). That is checked before anything is chmodded (issue #346 item 1).
    The data, state and cache dirs are not written to by the controller's config code, so they may be symlinks.
    """
    base = runtime_base(root)
    omo = _omo_config()
    try:
        for sub in (base / 'config', base / 'home'):
            omo.real_dir_under(base, sub)
    except omo.ConfigDirError as exc:
        _fail(f'managed runtime directory refused: {exc}')
    for sub in (base, base / 'home', base / 'config', base / 'data', base / 'state', base / 'cache'):
        sub.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(sub, 0o700)
    secret = base / 'secret'
    if not secret.exists():
        _write_private(secret, secrets.token_urlsafe(32) + '\n')
    return base


def _write_private(path: Path, text: str) -> None:
    """Atomic 0600 write of a small text file (replaces any previous content)."""
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        handle.write(text)
    os.replace(tmp, path)


def read_json_object(path: Path):
    """A parsed JSON object from a regular, non-symlink file; None for anything else (never raises)."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        doc = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    return doc if isinstance(doc, dict) else None


# The providers digest the runtime loaded, written by the web service after a successful hot reload (see management).
PROVIDERS_LOADED = 'providers-loaded.json'


def pending_providers(providers_now: str | None, runtime_record: dict | None, providers_loaded: dict | None):
    """pending.providers: whether the live runtime serves a different managed opencode.json than the file now.

    The server loaded the digest serve recorded in server.json when it started. A successful hot reload by the web
    service makes it load the file as it is then, so the web service records that digest in providers-loaded.json,
    bound to the server's pid and start ticks. While that marker names the live server it is the newer loaded digest;
    a marker for an earlier server is ignored, because that server's restart already loaded the file through serve.
    No live runtime means the file takes effect at its next start, so nothing is pending.
    """
    if runtime_record is None:
        return False
    if providers_now is None:
        return 'unknown'
    served = runtime_record.get('providers_sha256')
    if isinstance(providers_loaded, dict) and providers_loaded.get('pid') == runtime_record.get('pid') \
            and providers_loaded.get('started') == runtime_record.get('started'):
        served = providers_loaded.get('providers_sha256')
    if not isinstance(served, str):
        return 'unknown'
    return served != providers_now


TOOL_ENV_FILE = 'tool-env'
# The only names tool-env may carry: plain shell identifiers. Anything else is never sourced.
TOOL_ENV_NAME_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
# bash read-only variables: `export NAME=...` fails under `set -e` in managed-runtime-shell, so every tool command
# would exit 1. A caller with one of these in its environment must not break tools.
BASH_READONLY_NAMES = frozenset({'BASHOPTS', 'BASH_VERSINFO', 'EUID', 'PPID', 'SHELLOPTS', 'UID'})


def _shell_quote(value: str) -> str:
    """Single-quote a value for bash (no newline or NUL allowed: such values cannot be restored safely)."""
    if '\n' in value or '\0' in value:
        _fail('a caller environment value with a newline or NUL cannot be restored for tool commands')
    return "'" + value.replace("'", "'\\''") + "'"


def _write_tool_env(base: Path, originals: dict, unset_names: list) -> None:
    """Private restore data for tool commands, as bash assignments that managed-runtime-shell sources.

    `AUTOCONTROLLER_TOOL_ORIG_<NAME>` holds each dropped caller value and `AUTOCONTROLLER_TOOL_UNSET_<NAME>`
    marks names that were unset. The file is mode 0600 in the state dir and is read only by
    managed-runtime-shell, which exports the restored values for tool commands and removes its own markers.
    The server environment never carries these values.
    """
    lines = ['# written by managed_runtime.py; read by managed-runtime-shell only']
    for name in sorted(originals):
        value = originals[name]
        # bash sources this file, so only plain names are written. A name such as `my-var` or
        # `x$(cmd)` would break or execute code in every tool command. A bash function export
        # (BASH_FUNC_*) and bash read-only names (BASH_READONLY_NAMES) are skipped, and so is any value with
        # a newline or NUL: skipped, never fatal, so `runtime serve` does not refuse to start because of the
        # caller's environment.
        if not TOOL_ENV_NAME_RE.fullmatch(name) or name.startswith('BASH_FUNC_') or name in BASH_READONLY_NAMES:
            continue
        if '\n' in value or '\0' in value:
            continue
        lines.append(f'AUTOCONTROLLER_TOOL_ORIG_{name}={_shell_quote(value)}')
    for name in sorted(unset_names):
        if TOOL_ENV_NAME_RE.fullmatch(name):
            lines.append(f'AUTOCONTROLLER_TOOL_UNSET_{name}=1')
    _write_private(base / TOOL_ENV_FILE, '\n'.join(lines) + '\n')


def _read_secret(base: Path) -> str:
    path = base / 'secret'
    if path.is_symlink() or not path.is_file():
        _fail('runtime secret is missing or not a regular file (`secret` in the runtime state directory)')
    value = path.read_text(encoding='utf-8').strip()
    if not value:
        _fail('runtime secret is empty (`secret` in the runtime state directory)')
    return value


def _strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments outside JSON strings (JSONC), keeping string contents intact."""
    out = []
    i, n = 0, len(text)
    in_string = False
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == '\\' and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
        elif ch == '"':
            in_string = True
            out.append(ch)
            i += 1
        elif text.startswith('//', i):
            end = text.find('\n', i)
            i = n if end < 0 else end
        elif text.startswith('/*', i):
            end = text.find('*/', i + 2)
            if end < 0:
                _fail('unterminated comment in managed OpenCode config')
            i = end + 2
        else:
            out.append(ch)
            i += 1
    return ''.join(out)


def read_managed_config(root: Path = ROOT) -> tuple[bytes | None, dict]:
    """(raw bytes or None, document) of the managed opencode.json under `root`'s runtime state (#127 slice 2 B1).

    The one reader for the managed config: the wrapper's native-role gate and the controller's management API both
    use it. A missing file is the fresh-install default (None raw). A symlink, a non-file, an unreadable or invalid
    file, or a document that is not a JSON object raises ManagedRuntimeError.
    """
    path = runtime_base(root) / 'config' / 'opencode.json'
    if not path.exists() and not path.is_symlink():
        return None, default_config_doc()
    if path.is_symlink() or not path.is_file():
        raise ManagedRuntimeError('managed config is not a regular file')
    try:
        raw = path.read_bytes()
        doc = json.loads(_strip_jsonc(raw.decode('utf-8')))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ManagedRuntimeError(f'managed config cannot be read: {exc.__class__.__name__}') from exc
    if not isinstance(doc, dict):
        raise ManagedRuntimeError('managed config must be a JSON object')
    return raw, doc


def default_config_doc() -> dict:
    """The managed config a fresh install starts with (also what the management API reads when the file is absent)."""
    return {'$schema': 'https://opencode.ai/config.json', 'mcp': {'servers': json.loads(json.dumps(DEFAULT_MCP_SERVERS))}}


def _check_config(config_dir: Path) -> None:
    """Ensure config/opencode.json exists and refuse floating plugins or auto-update in the managed config."""
    path = config_dir / 'opencode.json'
    if not path.exists() and not path.is_symlink():
        _write_private(path, json.dumps(default_config_doc(), indent=2, sort_keys=True) + '\n')
    for name in ('opencode.json', 'opencode.jsonc'):
        candidate = config_dir / name
        if not candidate.exists():
            continue
        if candidate.is_symlink() or not candidate.is_file():
            _fail(f'managed config is not a regular file: {candidate}')
        try:
            text = candidate.read_text(encoding='utf-8')
            doc = json.loads(_strip_jsonc(text))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ManagedRuntimeError(f'managed config cannot be read: {candidate}: {exc}') from exc
        check_config_doc(doc, candidate.name)


def check_config_doc(doc, name: str) -> None:
    """The refusals for one managed config document (shared with the web service's provider writes)."""
    if not isinstance(doc, dict):
        _fail(f'managed config must be a JSON object: {name}')
    for key in ('plugins', 'plugin'):
        if doc.get(key):
            _fail(f'managed runtime refuses plugins ({key} in {name}): no floating npm plugins')
    for key in ('agent', 'agents'):
        table = doc.get(key)
        clash = sorted(set(table) & set(_agent_roles().ROLES)) if isinstance(table, dict) else []
        if clash:
            _fail(f'managed runtime refuses {key} entries for agent roles in {name}: '
                  f'{", ".join(clash)} (oh-my-opencode-slim defines them; set models in the roles page)')
    mcp = doc.get('mcp')
    if isinstance(mcp, dict):
        servers = mcp.get('servers') if isinstance(mcp.get('servers'), dict) else {}
        clash = sorted(MANAGED_MCP_NAMES & (set(mcp) | set(servers)))
        if clash:
            _fail(f'managed runtime refuses mcp entries {", ".join(clash)} in {name}: '
                  'the managed servers are authoritative; rename or remove the operator entry '
                  '(see docs/RUNTIME.md "Upgrading from a hand-edited mcp.ast_grep entry")')
    if 'update' in doc and doc['update'] != 'disable':
        _fail(f'managed runtime requires update "disable" in {name}')
    # The default is judged the way _managed_default_model reads it (normalise_default_model), so this check and the
    # generated config, the verifier and the view see the same value.
    # A present, non-null `model` that is not a string is refused with the same reason as an invalid one.
    invalid = f'managed runtime refuses a default model that is not provider/model[#variant] in {name}'
    if doc.get('model') is not None and not isinstance(doc.get('model'), str):
        _fail(invalid)
    default = _agent_roles().normalise_default_model(doc.get('model'))
    if default is not None:
        try:
            _agent_roles().split_default_model(default)
        except ValueError:
            _fail(invalid)


def managed_env(base_env, root: Path = ROOT, *, write_tool_env: bool = False, role_rows: dict | None = None,
                operator: dict | None = None) -> dict:
    """The environment for every managed OpenCode process: isolated HOME/XDG, inline pinned config.

    role_rows: the role rows the caller already read (serve passes the same rows it digests for roles_sha256).
    None reads them from the controller database. They are written into the generated OMO config (omo_config.py).

    The server environment is an allow-list (SERVER_ENV_ALLOW). Every other caller variable is dropped
    from the server. Credentials (is_credential_env) are dropped from tool commands too and are never
    written to disk. Other dropped variables (SSH_AUTH_SOCK, GIT_*, MISE_*, ...) are restored for tool
    commands from tool-env, which only `runtime serve` writes (write_tool_env=True): a client passthrough
    must not change the environment of tools the long-running server executes.
    OPENCODE_* variables are dropped from both.
    """
    kept = {}
    originals = {}
    for k, v in base_env.items():
        if k == 'OPENCODE' or k.startswith('OPENCODE_') or k.startswith(('AUTOCONTROLLER_ORIG_', 'AUTOCONTROLLER_UNSET_', 'AUTOCONTROLLER_TOOL_')):
            continue
        if k in SERVER_ENV_ALLOW or k.startswith(SERVER_ENV_ALLOW_PREFIXES):
            kept[k] = v
        elif not is_credential_env(k):
            originals[k] = v
    env = kept
    base = state_dir(root)
    if write_tool_env:
        _write_tool_env(base, originals, [name for name in RESTORED_ENV if name not in base_env])
    config_dir = base / 'config'
    _check_config(config_dir)
    rows = role_rows if role_rows is not None else _role_models(base_env, root)
    # OMO's generated config and append files (issue #346): the operator settings, the role rows and the controller's
    # enforcement. Written at every start, so a hand edit of the managed config dir cannot survive. serve passes the
    # operator settings it read once (the same object it digests); None reads the file here.
    omo = _omo_config()
    default_model = _managed_default_model(root)
    try:
        settings = operator if operator is not None else omo.read_operator(base)
        # OMO also searches $XDG_CONFIG_HOME/opencode (the isolated home's config dir): its overrides are cleaned too.
        # `base` is the runtime base: every directory write touches must be a real directory inside it.
        omo.write(config_dir, rows, settings, default_model, search_dirs=(base / 'home' / '.config' / 'opencode',),
                  base=base)
    except omo.ConfigDirError as exc:
        _fail(f'managed OMO config directory refused: {exc}')
    except omo.OperatorSettingsError as exc:
        _fail(f'operator settings refused: {exc}')
    inline = {
        'update': 'disable',
        'share': 'disabled',
        'shell': str(Path(root) / SHELL_NAME),
        # The five roles are defined by oh-my-opencode-slim, not here. Only OpenCode's own builtins that compete with
        # them are disabled (build/plan, general/explore), so `subagent` to them is rejected.
        'agent': {name: {'disable': True} for name in ('build', 'general', 'explore', 'plan')},
        # Controller-owned hidden agents (release decision, quota probe), each single-sourced in its module.
        'agents': _controller_agents(),
        # The controller-owned background-shell plugin (issue #314) and the exact installed OMO tree (issue #346): two
        # local directories under this install root, loaded by their exact absolute paths. Nothing else is loaded.
        'plugins': [_controller_plugin(root), str(installed(OMO_COMPONENT, root))],
        # Read-only structural search with the pinned ast-grep binary (ast_grep_tools.py, issue #141). Child-session
        # status and cancel are OMO's native task_status/task_cancel, enabled for the orchestrator only (issue #346).
        'mcp': {'ast_grep': {'type': 'local', 'command': [sys.executable, str(Path(root) / AST_GREP_TOOLS_NAME)],
                             'codemode': False}},
    }
    env.update({
        # Always set, so managed-runtime-shell finds tool-env on the default state path too.
        ENV_STATE: str(base),
        'HOME': str(base / 'home'),
        'XDG_CONFIG_HOME': str(base / 'home' / '.config'),
        'XDG_DATA_HOME': str(base / 'data'),
        'XDG_STATE_HOME': str(base / 'state'),
        'XDG_CACHE_HOME': str(base / 'cache'),
        'OPENCODE_CONFIG_DIR': str(config_dir),
        'OPENCODE_DISABLE_AUTOUPDATE': '1',
        'OPENCODE_DISABLE_CLAUDE_CODE': '1',
        # The pinned binary's embedded model catalog only: no floating models.dev metadata at runtime.
        'OPENCODE_DISABLE_MODELS_FETCH': '1',
        # Project config (opencode.json, .opencode/agent, project plugins) must not override the roles or load
        # repository code into the server. The role append texts tell agents to read AGENTS.md themselves.
        'OPENCODE_DISABLE_PROJECT_CONFIG': '1',
        'OPENCODE_CONFIG_CONTENT': json.dumps(inline, sort_keys=True),
        # (issue #359) The operator MCP servers configured when this process starts, disabled ones included. The
        # background-shell plugin refuses a tool of a server configured later, so a server added while running reaches
        # no agent until the next start.
        STARTUP_MCP_ENV: _startup_mcp_env(root),
    })
    return env


STARTUP_MCP_ENV = 'AUTOCONTROLLER_STARTUP_MCP'


def _startup_mcp_env(root: Path) -> str:
    """JSON list of the operator MCP server names at start, from both config files the server loads. managed_env ran
    _check_config first, so an unreadable managed config raised there and never reaches this read."""
    names = set()
    for name in ('opencode.json', 'opencode.jsonc'):
        path = runtime_base(Path(root)) / 'config' / name
        if not path.is_file():
            continue
        mcp = json.loads(_strip_jsonc(path.read_text(encoding='utf-8'))).get('mcp')
        if not isinstance(mcp, dict):
            continue
        if isinstance(mcp.get('servers'), dict):
            names.update(mcp['servers'])
        # Legacy flat `mcp.<name>` entries are operator servers too (management._mcp_legacy_names), so they count.
        names.update(k for k in mcp if k not in ('servers', 'timeout') and k not in MANAGED_MCP_NAMES)
    return json.dumps(sorted(names))


def _agent_roles():
    """agent_roles and omo_config are imported lazily: `runtime install` runs from older trees that lack them."""
    import agent_roles
    return agent_roles


def _managed_default_model(root: Path) -> str | None:
    """The managed config's top-level `model` (the default an unset role uses), or None. `_check_config` read and
    validated this file already, so an unreadable one never reaches here."""
    try:
        _raw, doc = read_managed_config(Path(root))
    except ManagedRuntimeError:
        return None
    return _agent_roles().normalise_default_model(doc.get('model'))


def _omo_config():
    import omo_config
    return omo_config


def _controller_plugin(root: Path) -> str:
    """The exact path of the controller background-shell plugin (single-sourced in opencode_probe)."""
    import opencode_probe
    return opencode_probe.controller_plugin_path(Path(root))


def _controller_agents() -> dict:
    """The decision agent and the quota-probe agent, merged under the one `agents` key the server reads.

    Both come from their modules' constants; the two blocks never overwrite each other (checked on the pinned binary).
    """
    import opencode_probe
    import release_policy
    return {**release_policy.DECISION_AGENT_CONFIG['agents'], **opencode_probe.PROBE_AGENT_CONFIG}


def _role_models(base_env, root: Path) -> dict:
    """Role rows from the controller database (read-only, never created). AUTOCONTROLLER_DB must be absolute."""
    import storage
    try:
        db = storage.role_db_path(base_env, root)
    except ValueError as exc:
        _fail(str(exc))
    return storage.read_role_models(db)


def operator_now(root: Path = ROOT) -> dict | None:
    """The operator settings on disk now ({} when there is no file), or None when the file is unreadable or invalid.

    The same reader serve uses (omo_config.read_operator), so the digest and the generated config agree. Never raises.
    """
    omo = _omo_config()
    try:
        return omo.read_operator(runtime_base(Path(root)))
    except (omo.OperatorSettingsError, ManagedRuntimeError):
        return None


def roles_digest(rows, operator: dict | None = None) -> str | None:
    """sha256 of what the server was started with: the role rows and, when there are operator settings, those too.

    None for no rows. With no operator settings the digest is the rows-only digest it always was, so an install with no
    operator file shows no false pending. `operator` is the settings serve read (an empty or absent dict adds nothing).
    Never raises.
    """
    if rows is None:
        return None
    document = {'operator': operator, 'rows': rows} if operator else rows
    return hashlib.sha256(json.dumps(document, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()


def served_roles_digest(root: Path, rows) -> str | None:
    """roles_digest over the rows and the operator file as they are on disk now (the web's and quota's comparison).

    None when there are no rows, or when the operator file is unreadable: a file that cannot be read cannot say what a
    server would be started with, so the caller reports unknown rather than guessing. Never raises.
    """
    if rows is None:
        return None
    operator = operator_now(root)
    if operator is None:
        return None
    return roles_digest(rows, operator)


def providers_digest(root: Path = ROOT) -> str | None:
    """sha256 of the canonical managed opencode.json without its `mcp` key (None when unreadable or invalid).

    `mcp` is excluded: the runtime watches MCP servers and reconnects them without a restart, so an MCP edit must not
    mark the providers as pending. Never raises.
    """
    try:
        text = (runtime_base(Path(root)) / 'config' / 'opencode.json').read_text(encoding='utf-8')
        doc = json.loads(_strip_jsonc(text))
    except (OSError, UnicodeDecodeError, ValueError, ManagedRuntimeError):
        return None
    if not isinstance(doc, dict):
        return None
    doc.pop('mcp', None)
    return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _probe_version(url: str, password: str) -> str:
    """GET /api/info with the managed basic-auth credentials; return the server's reported version."""
    token = base64.b64encode(f'opencode:{password}'.encode('utf-8')).decode('ascii')
    request = urllib.request.Request(url + '/api/info', headers={
        'Authorization': f'Basic {token}', 'User-Agent': USER_AGENT})
    with _OPENER.open(request, timeout=HTTP_TIMEOUT) as response:
        doc = json.loads(response.read(65536).decode('utf-8'))
    version = doc.get('version') if isinstance(doc, dict) else None
    if not isinstance(version, str):
        _fail('managed server /api/info reports no version')
    return version


def _port() -> str:
    value = os.environ.get(ENV_PORT, '0')
    if not value.isdigit() or int(value) > 65535:
        _fail(f'{ENV_PORT} must be a TCP port number')
    return value


def _pump(stream, ready: threading.Event, holder: dict) -> None:
    """Forward child output to our stdout and capture the listening URL once it is printed."""
    for raw in iter(stream.readline, b''):
        sys.stdout.buffer.write(raw)
        sys.stdout.buffer.flush()
        if 'url' not in holder:
            match = LISTEN_RE.search(raw.decode('utf-8', errors='replace'))
            if match:
                holder['url'] = match.group(1)
                ready.set()


def _await_listening(child, ready: threading.Event, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if ready.wait(0.2):
            return True
        if child.poll() is not None:
            return False
    return False


def _await_version(url: str, password: str, child, timeout: float) -> str:
    deadline = time.monotonic() + timeout
    last = 'no response'
    while time.monotonic() < deadline:
        try:
            return _probe_version(url, password)
        except (OSError, ValueError) as exc:
            last = str(exc)
        if child.poll() is not None:
            break
        time.sleep(0.2)
    _fail(f'managed server did not answer /api/info: {last}')


def _stop(child) -> None:
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=20)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def _start_ticks(pid: int) -> int | None:
    """Field 22 (starttime) of /proc/<pid>/stat: identifies one process incarnation, unlike a reusable PID.

    Fields are counted from after the LAST ')' because comm (field 2) may contain spaces or parentheses.
    """
    try:
        stat_text = Path(f'/proc/{pid}/stat').read_text(encoding='utf-8', errors='replace')
        return int(stat_text[stat_text.rindex(')') + 2:].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def serve(root: Path = ROOT) -> int:
    """Run the pinned OpenCode server on loopback with a per-runtime password until a signal stops it."""
    root = Path(root)
    lock = load_lock(root)
    _verify_all(root)
    base = state_dir(root)
    password = _read_secret(base)
    # NB7: one read of the role rows. The server is configured from these rows and roles_sha256 digests the same rows,
    # so the digest describes what this server was started with. An unreadable database fails here, as before.
    role_rows = _role_models(os.environ, root)
    # The operator settings are read once too (issue #346 digest): the same object configures the server and is folded
    # into roles_sha256, so a saved setting is pending until the runtime restarts (see roles_digest).
    omo = _omo_config()
    try:
        operator = omo.read_operator(base)
    except omo.OperatorSettingsError as exc:
        _fail(f'operator settings refused: {exc}')
    env = managed_env(os.environ, root, write_tool_env=True, role_rows=role_rows, operator=operator)
    # providers_sha256: the managed opencode.json as it is before the server starts. The server reads it at start and
    # on each reload, so the web service compares this digest with the file now to report pending provider changes.
    providers_sha256 = providers_digest(root)
    # A live server from an earlier start (its launcher died without stopping it) is a concurrent writer on the same
    # database. `serve --service` does not refuse it: with --port 0 its incumbent check never matches, so this start
    # refuses first. A stale record (dead PID or reused PID) is not live and does not block.
    try:
        _server_record(base)
    except _Unavailable:
        pass
    else:
        _fail('a managed server from an earlier start is still running; stop that process first (see server.json)')
    # Issue #323: OpenCode restarts a crashed turn's session only in service mode (`serve --service`), and that mode takes
    # its password from the service config, never from the environment. The managed secret is written there (private,
    # in the managed config dir), so the server and every client read one value.
    _write_private(base / 'config' / 'service.json', json.dumps({'password': password}) + '\n')
    server_file = base / 'server.json'
    if server_file.is_symlink() or server_file.exists():
        server_file.unlink()
    opencode = str(binary('opencode', root))
    state = {'requested': False, 'child': None, 'signum': signal.SIGTERM}

    def forward(signum, _frame):
        state['requested'] = True
        state['signum'] = signum
        child = state['child']
        if child is not None and child.poll() is None:
            child.send_signal(signum)

    previous = {sig: signal.signal(sig, forward) for sig in (signal.SIGTERM, signal.SIGINT)}
    child = None
    try:
        child = subprocess.Popen([opencode, 'serve', '--service', '--hostname', '127.0.0.1', '--port', _port()], env=env,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        state['child'] = child
        if state['requested']:
            child.send_signal(signal.SIGTERM)
        ready = threading.Event()
        holder: dict = {}
        reader = threading.Thread(target=_pump, args=(child.stdout, ready, holder), daemon=True)
        reader.start()
        if not _await_listening(child, ready, SERVE_START_TIMEOUT) and not state['requested']:
            _fail('managed server did not report a listening URL')
        if 'url' in holder and not state['requested']:
            version = _await_version(holder['url'], password, child, SERVE_START_TIMEOUT)
            if version != lock['components']['opencode']['version']:
                _fail(f'managed server reports version {version}, lock pins '
                      f'{lock["components"]["opencode"]["version"]}')
            started = _start_ticks(child.pid)
            if started is None:
                _fail(f'cannot read the start time of managed server pid {child.pid}')
            # roles_sha256: the role rows this server was started with (the same read as above); the web service
            # compares it with the current database to report pending role changes (issue #119).
            roles_sha256 = roles_digest(role_rows, operator)
            _write_private(server_file, json.dumps({
                'url': holder['url'],
                'pid': child.pid,
                'started': started,
                'version': version,
                'binary_sha256': lock['components']['opencode']['binary_sha256'],
                'roles_sha256': roles_sha256,
                'providers_sha256': providers_sha256,
            }, sort_keys=True) + '\n')
        returncode = child.wait()
        reader.join(timeout=5)
    finally:
        if child is not None:
            _stop(child)
        server_file.unlink(missing_ok=True)
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    # A requested shutdown ends with the child killed by the forwarded signal (143/-15 for SIGTERM) or 0.
    signum = state['signum']
    if state['requested'] and returncode in (0, 128 + signum, -signum):
        return 0
    return returncode if returncode > 0 else 1


def _server_record(base: Path) -> dict:
    """The live managed server from server.json; anything stale or malformed fails closed (never spawns)."""
    path = base / 'server.json'
    if path.is_symlink() or not path.is_file():
        raise _Unavailable('no managed server is running; start it with `managed_runtime.py runtime serve`')
    try:
        doc = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        # RecursionError: a deeply nested document is unreadable, never a crash of the status read.
        raise _Unavailable(f'managed server record is unreadable: {exc}') from exc
    if not isinstance(doc, dict) or not isinstance(doc.get('url'), str) or not LOOPBACK_URL.fullmatch(doc['url']) \
            or isinstance(doc.get('pid'), bool) or not isinstance(doc.get('pid'), int) \
            or isinstance(doc.get('started'), bool) or not isinstance(doc.get('started'), int):
        raise _Unavailable('managed server record is malformed')
    if _start_ticks(doc['pid']) != doc['started']:
        raise _Unavailable(f'managed server is not running (stale server.json, pid {doc["pid"]})')
    return doc


def live_server_record(root: Path = ROOT) -> dict:
    """The live managed server record (server.json) with its pid and start ticks checked. Raises ManagedRuntimeError."""
    return _server_record(runtime_base(Path(root)))


def live_endpoint(root: Path = ROOT) -> tuple[str, str]:
    """(loopback URL, password) of the live managed server, for the web service's read-only runtime probe.

    Reuses the client's own server.json and secret readers. Raises ManagedRuntimeError (including _Unavailable)
    when the server is not running or its record is stale or malformed. The password is never logged.
    """
    base = runtime_base(Path(root))
    return _server_record(base)['url'], _read_secret(base)


def _client_argv(opencode: str, argv: list[str], url: str) -> list[str]:
    """`api` and `run` are attached to the one managed server by an explicit --server URL (never auto-spawn)."""
    if argv[0] == 'api':
        return [opencode, '--server', url, *argv]
    return [opencode, 'run', '--server', url, *argv[1:]]


PROJECT_CONFIG_NAMES = ('opencode.json', 'opencode.jsonc', '.opencode/opencode.json', '.opencode/opencode.jsonc')
PROJECT_PLUGIN_DIRS = ('.opencode/plugin', '.opencode/plugins')


def _project_dirs(cwd: Path) -> list[Path]:
    """Every directory from cwd up to the OUTERMOST ancestor holding `.git` or `.hg`, or up to / without one.

    OpenCode picks the outermost repository root (findLast over the ancestors), so a nested repository
    does not hide a plugin at the outer root, and a directory between cwd and the root is checked too (K3).
    """
    ancestors = [cwd, *cwd.parents]
    markers = [i for i, d in enumerate(ancestors) if (d / '.git').exists() or (d / '.hg').exists()]
    end = markers[-1] + 1 if markers else len(ancestors)
    return ancestors[:end]


def _project_plugin_refusals(cwd: Path) -> list[str]:
    """Project-level OpenCode plugin sources on the path from cwd to the outermost repository root.

    The managed config refuses plugins, but OpenCode still loads a project's own plugins for a `run`:
    `opencode.json`/`.opencode/opencode.json(c)` with a `plugin`/`plugins` key, and any file under
    `.opencode/plugin(s)`. This lists each one found; an unreadable project config counts as a refusal.
    """
    found = []
    for base in _project_dirs(cwd):
        for rel in PROJECT_CONFIG_NAMES:
            path = base / rel
            if not path.is_file() or path.is_symlink():
                if path.is_symlink():
                    found.append(f'{path} is a symlink')
                continue
            try:
                doc = json.loads(_strip_jsonc(path.read_text(encoding='utf-8')))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                found.append(f'{path} cannot be read as project config')
                continue
            if not isinstance(doc, dict):
                found.append(f'{path} is not a JSON object')
                continue
            for key in ('plugin', 'plugins'):
                if doc.get(key):
                    found.append(f'{path} declares {key}')
        for rel in PROJECT_PLUGIN_DIRS:
            plugin_dir = base / rel
            if plugin_dir.is_dir() and not plugin_dir.is_symlink() and any(plugin_dir.rglob('*')):
                found.append(f'{plugin_dir} contains files')
            elif plugin_dir.is_symlink():
                found.append(f'{plugin_dir} is a symlink')
    return found


def _refuse_project_plugins(cwd: Path) -> None:
    refusals = _project_plugin_refusals(cwd)
    if refusals:
        raise ManagedRuntimeError(
            'refusing to run: project OpenCode plugins would load into the managed server '
            '(the managed config refuses plugins; the server honours project plugins, see docs/RUNTIME.md): '
            + '; '.join(refusals))


# #127 R4 (G4): the passthrough subcommands that write the runtime's credential store or its config, both inside the
# state copy (state/runtime/data/opencode and state/runtime/config). A write made while a version transition is pending
# would be reverted by recover, so these refuse before the exec. Reads (auth list, auth export) and every other head are
# not gated. `machine` is not listed: it is disabled on the pinned build unless its experimental flag is set, and its
# records were not located in the state copy (unverified beyond that; see the G4 report).
TRANSITION_GATED_SUBCOMMANDS = {
    'auth': frozenset({'login', 'logout', 'import', 'switch'}),
    'mcp': frozenset({'add', 'auth', 'logout'}),
    'plugin': frozenset({'add', 'remove', 'update'}),
}


def _gated_command(argv: list[str]) -> str | None:
    """The gated 'head subcommand' that argv names, or None. #127 H: when argv[0] is a global flag (starts with '-') or
    a gated head, a gated head found anywhere in argv with one of its gated subcommands after it is gated (so
    `--print-logs auth login` and `auth --print-logs login` refuse). Any other argv[0] (such as `run auth login`) is
    not examined. Accepted trade-off: a harmless read whose arguments contain such a word (for example
    `--print-logs auth login` used to read) is refused while a transition is pending."""
    if not argv:
        return None
    if not (argv[0].startswith('-') or argv[0] in TRANSITION_GATED_SUBCOMMANDS):
        head = argv[0]
        sub = argv[1] if len(argv) > 1 else ''
        return f'{head} {sub}' if sub in TRANSITION_GATED_SUBCOMMANDS.get(head, frozenset()) else None
    for index, arg in enumerate(argv):
        if arg not in TRANSITION_GATED_SUBCOMMANDS:
            continue
        for later in argv[index + 1:]:
            if later in TRANSITION_GATED_SUBCOMMANDS[arg]:
                return f'{arg} {later}'
    return None


def _refuse_while_transition_pending(argv: list[str], root: Path) -> None:
    """#127 R4 (G4): refuse a credential or config write through the passthrough while a version transition is pending.
    Imports the lifecycle lazily (lifecycle does not import this module at load, so there is no cycle)."""
    gated = _gated_command(argv)
    if gated is None:
        return
    import lifecycle  # lazy: lifecycle does not import managed_runtime at load
    try:
        lifecycle.refuse_while_transition_pending(root, gated)
    except lifecycle.LifecycleError as exc:
        raise ManagedRuntimeError(str(exc)) from exc


def _verify_omo_tree(root: Path) -> None:
    """The agent roles plugin (issue #346) must be the exact pinned tree before any client run or API call.

    `serve` verifies every pinned component, but a `run` (including --standalone, which has no server) loads the tree
    through managed_env without a digest check. A missing or altered tree refuses here, before any model request.
    """
    try:
        installed(OMO_COMPONENT, root, verify=True)
    except ManagedRuntimeError as exc:
        _fail(f'{exc}. Reinstall the pinned runtime: python3 managed_runtime.py runtime fetch --out DIR && '
              'python3 managed_runtime.py runtime install --archives DIR')


def _passthrough(argv: list[str], root: Path) -> int:
    """Exec the pinned OpenCode binary; this returns only for refusals (exec never returns on success)."""
    head = argv[0] if argv else ''
    if head in PASSTHROUGH_REFUSED:
        print(f'managed runtime: `{head}` is not available through the managed launcher', file=sys.stderr)
        return 2
    _refuse_while_transition_pending(argv, root)
    _verify_omo_tree(root)
    opencode = str(binary('opencode', root))
    if head == 'run':
        # Every `run` (managed server or --standalone) loads the project's own plugins: refuse before exec.
        _refuse_project_plugins(Path.cwd())
    # Client passthroughs never write tool-env (only `runtime serve` does). A --standalone run must not
    # source a tool-env left by `serve`, so its state var is emptied: its tool commands keep the managed
    # HOME/XDG and get no caller restore data at all (see docs/RUNTIME.md).
    env = managed_env(os.environ, root)
    if head == 'run' and '--standalone' in argv:
        env[ENV_STATE] = ''
    if head == 'api' or (head == 'run' and '--standalone' not in argv):
        if any(arg == '--server' or arg.startswith('--server=') for arg in argv):
            _fail('--server is set by the launcher for the managed server; do not pass it')
        base = state_dir(root)
        url = _server_record(base)['url']
        env['OPENCODE_PASSWORD'] = _read_secret(base)
        cmd = _client_argv(opencode, argv, url)
    else:
        # Everything else, including `run --standalone`, runs the pinned binary under the managed environment only.
        cmd = [opencode, *argv]
    os.execve(cmd[0], cmd, env)
    return 1  # unreachable: os.execve replaces the process or raises


def _runtime_cli(argv: list[str], root: Path) -> int:
    parser = argparse.ArgumentParser(prog='managed_runtime.py runtime')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('serve')
    sub.add_parser('verify')
    sub.add_parser('status')
    install_p = sub.add_parser('install')
    install_p.add_argument('--archives', type=Path, default=None)
    install_p.add_argument('--target', type=Path, default=None)
    fetch_p = sub.add_parser('fetch')
    fetch_p.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == 'serve':
        return serve(root)
    if args.command == 'install':
        names = install(root, args.archives, target=args.target)
        print('installed: ' + (', '.join(names) if names else 'nothing (already verified)'))
        return 0
    if args.command == 'fetch':
        for path in fetch(args.out):
            print(path)
        return 0
    if args.command == 'verify':
        load_lock(root)
        _verify_all(root)
        print('verified: ' + ', '.join(COMPONENTS))
        return 0
    doc = _server_record(state_dir(root))
    lock = load_lock(root)
    print(json.dumps({'server': doc, 'lock': {n: lock['components'][n]['version'] for n in COMPONENTS}},
                     sort_keys=True))
    return 0


def main(argv: list[str] | None = None, *, root: Path = ROOT) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        if argv[:1] == ['runtime']:
            return _runtime_cli(argv[1:], root)
        return _passthrough(argv, root)
    except _Unavailable as exc:
        print(f'managed runtime: {exc}', file=sys.stderr)
        return EXIT_UNAVAILABLE
    except ManagedRuntimeError as exc:
        print(f'managed runtime: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
