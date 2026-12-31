"""Release acquisition and checks: GitHub release download, archive verification and extraction
check, staging of a release, runtime package install and prune, and the web venv. Stages under the install's own
directories; it does not switch the live program files (that is lifecycle_program and lifecycle_transition)."""
from __future__ import annotations

import hashlib
import importlib.util
import re
import shutil
import subprocess
import sys
from pathlib import Path

import release_artifacts as ra
import release_policy as releases

import lifecycle_base


ROOT = Path(__file__).resolve().parent


# ---- release download, verification and staging ----------------------------------
# Trust chain: each asset's GitHub API digest -> SHA256SUMS -> archive -> MANIFEST.
# The tag commit resolved from GitHub must equal the archive's VERSION commit.
GH_TIMEOUT = 240


_CONTROLLER = None


def controller():
    """The installed controller module, loaded once: tag_target and gh_json live there."""
    global _CONTROLLER
    if _CONTROLLER is None:
        spec = importlib.util.spec_from_file_location('controller', ROOT / 'autonomy-controller.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _CONTROLLER = module
    return _CONTROLLER


def _artifact(call, *args):
    try:
        return call(*args)
    except ra.ArtifactError as exc:
        raise lifecycle_base.LifecycleError(str(exc)) from exc


class LiveGitHub:
    """Real gh calls. Tests pass a stand-in with the same three methods, so no network is used."""

    def release(self, repo: str, tag: str | None = None) -> dict:
        """Published stable release: latest unless a tag is named. Drafts and prereleases refuse."""
        path = f'repos/{repo}/releases/tags/{tag}' if tag else f'repos/{repo}/releases/latest'
        data = controller().gh_json('api', '--method', 'GET', path)
        if not isinstance(data, dict) or data.get('draft') or data.get('prerelease') or not data.get('published_at'):
            raise lifecycle_base.LifecycleError('update source is not a published stable release')
        if not isinstance(data.get('tag_name'), str) or not releases.version(data['tag_name']):
            raise lifecycle_base.LifecycleError('update source has no stable vX.Y.Z tag')
        return data

    def download(self, repo: str, tag: str, name: str, dest: Path):
        controller().command(['gh', 'release', 'download', tag, '--repo', repo, '--dir', str(dest),
                              '--pattern', name], timeout=GH_TIMEOUT)

    def tag_target(self, repo: str, tag: str) -> str | None:
        return controller().tag_target(repo, tag)


def _asset_sha256(asset: dict) -> str:
    digest = str(asset.get('digest') or '')
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
        raise lifecycle_base.LifecycleError(f'release asset {asset.get("name")!r} has no sha256 digest')
    return digest[len('sha256:'):]


def download_release(gh, repo: str, release: dict, staging: Path) -> Path:
    """Fetch the archive and SHA256SUMS into staging/dist; each must match its API digest."""
    tag = release['tag_name']
    archive = ra.ARCHIVE_NAME.format(tag=tag)
    assets = {a.get('name'): a for a in release.get('assets') or [] if isinstance(a, dict)}
    dist = staging / 'dist'
    dist.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in (archive, 'SHA256SUMS'):
        if name not in assets:
            raise lifecycle_base.LifecycleError(f'release {tag} has no {name} asset')
        expected = _asset_sha256(assets[name])
        gh.download(repo, tag, name, dist)
        path = dist / name
        if path.is_symlink() or not path.is_file():
            raise lifecycle_base.LifecycleError(f'{name} was not downloaded as a regular file')
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise lifecycle_base.LifecycleError(f'{name} does not match its release digest')
    return dist


def verify_extracted(src: Path, tag: str, commit: str):
    """Re-verify the extracted tree on disk: no links, manifest over every file, VERSION, required files."""
    files: dict[str, bytes] = {}
    for path in sorted(src.rglob('*')):
        if path.is_symlink():
            raise lifecycle_base.LifecycleError(f'extracted tree contains a link: {path.name}')
        if path.is_file():
            files[path.relative_to(src).as_posix()] = path.read_bytes()
    # N3: presence of the program files is checked by program_set against the release's OWN list
    # (update reads it after this). This code's list is not the release's list, so no check here.
    _artifact(ra.verify_manifest, files)
    if lifecycle_base._read_json(src / 'VERSION') != {'commit': commit, 'tag': tag}:
        raise lifecycle_base.LifecycleError('extracted VERSION does not match the tag commit')


def stage_release(gh, repo: str, staging: Path, tag: str | None = None) -> dict:
    """Download, verify and extract the update source into staging/src. Returns tag, commit, src."""
    release = gh.release(repo, tag)
    name = release['tag_name']
    dist = download_release(gh, repo, release, staging)
    commit = gh.tag_target(repo, name)
    if not commit:
        raise lifecycle_base.LifecycleError(f'tag {name} does not exist in {repo}')
    _artifact(ra.verify, dist, name, commit)
    src = staging / 'src'
    _artifact(ra.safe_extract, dist / ra.ARCHIVE_NAME.format(tag=name), src)
    verify_extracted(src, name, commit)
    return {'tag': name, 'commit': commit, 'src': src, 'dist': dist, 'release': release}


# ---- managed runtime packages and the web venv (issue #117) -----------------------------
# A release that carries runtime.lock.json pins OpenCode, Engram and ast-grep archives as release assets. Each is
# fetched and checked here, then installed by the staged tree's own managed_runtime.py under the install root, before
# any stop.
RUNTIME_LOCK = 'runtime.lock.json'
# runtime/ directory prefixes of the pinned components (managed_runtime.package_dir names them <component>-<version>).
PRUNE_PREFIXES = ('opencode-', 'engram-', 'ast-grep-', 'jsonc-parser-', 'oh-my-opencode-slim-')


RUNTIME_INSTALL_TIMEOUT = 900


SHA256_HEX = re.compile(r'[0-9a-f]{64}')


def _runtime_pins(doc) -> list[dict]:
    """The pinned archives of a release's lock: asset name, lock SHA256, size and pinned URL. Refuses anything else."""
    components = doc.get('components') if isinstance(doc, dict) else None
    if not isinstance(components, dict) or not components:
        raise lifecycle_base.LifecycleError(f'release {RUNTIME_LOCK} has no components')
    pins = []
    for name in sorted(components):
        comp = components[name]
        if not isinstance(comp, dict):
            raise lifecycle_base.LifecycleError(f'release {RUNTIME_LOCK} has an invalid {name} entry')
        pin = {'name': name, 'asset': comp.get('asset'), 'sha256': comp.get('archive_sha256'),
               'size': comp.get('archive_size'), 'url': comp.get('url')}
        asset = pin['asset']
        if not (isinstance(asset, str) and asset and '/' not in asset and asset not in ('.', '..')
                and isinstance(pin['sha256'], str) and SHA256_HEX.fullmatch(pin['sha256'])
                and type(pin['size']) is int and pin['size'] > 0 and isinstance(pin['url'], str)):
            raise lifecycle_base.LifecycleError(f'release {RUNTIME_LOCK} has an invalid {name} entry')
        pins.append(pin)
    return pins


def _fetch_runtime_archive(gh, repo: str, tag: str, pin: dict, assets: dict, dist: Path, download):
    """One pinned archive into dist: the release asset when the release has it, else its pinned URL.

    A release asset must also match its GitHub digest. Either way the bytes must match the lock's SHA256 and size.
    """
    asset = pin['asset']
    if asset in assets:
        expected = _asset_sha256(assets[asset])
        gh.download(repo, tag, asset, dist)
        path = dist / asset
        if path.is_symlink() or not path.is_file():
            raise lifecycle_base.LifecycleError(f'{asset} was not downloaded as a regular file')
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise lifecycle_base.LifecycleError(f'{asset} does not match its release digest')
    else:
        import managed_runtime  # the bounded HTTPS reader that `runtime install` itself uses
        if download is None:
            download = managed_runtime._default_download
        try:
            data = download(pin['url'], pin['size'])
        except managed_runtime.ManagedRuntimeError as exc:  # a failed fetch: refuse before any change
            raise lifecycle_base.LifecycleError(f'{asset} is not in release {tag} and its pinned download failed: {exc}') from exc
    if len(data) != pin['size'] or hashlib.sha256(data).hexdigest() != pin['sha256']:
        raise lifecycle_base.LifecycleError(f'{asset} does not match {RUNTIME_LOCK}')
    path = dist / asset
    if path.is_symlink():
        path.unlink()
    path.write_bytes(data)


def install_runtime_packages(target: Path, stage: dict, repo: str, gh, download=None):
    """Install the staged release's pinned runtime packages under target/runtime. No lock means nothing to install.

    The staged tree's managed_runtime.py does the installing: its lock and licenses come from the staged tree and its
    packages go under target. Every archive is fetched and checked first. Any failure raises here, before any stop or
    program swap. Older package directories stay until prune_runtime_packages runs after a committed transition.
    """
    src, dist = stage['src'], stage['dist']
    if not lifecycle_base._present(src / RUNTIME_LOCK):
        return
    pins = _runtime_pins(lifecycle_base._read_json(src / RUNTIME_LOCK))
    assets = {a.get('name'): a for a in (stage['release'].get('assets') or []) if isinstance(a, dict)}
    for pin in pins:
        _fetch_runtime_archive(gh, repo, stage['tag'], pin, assets, dist, download)
    command = [sys.executable, str(src / 'managed_runtime.py'), 'runtime', 'install',
               '--archives', str(dist), '--target', str(target)]
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=RUNTIME_INSTALL_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise lifecycle_base.LifecycleError(f'runtime install did not finish: {exc}; nothing changed') from exc
    if proc.returncode != 0:
        lines = (proc.stderr or proc.stdout).strip().splitlines()
        reason = lines[-1] if lines else f'exit {proc.returncode}'
        raise lifecycle_base.LifecycleError(f'runtime install failed: {reason}; nothing changed')


WEB_VENV_TIMEOUT = 900


def provision_web_venv(target: Path, stage: dict):
    """Build the web venv of the STAGED release under target/runtime, before any stop or swap (NB2).

    The staged tree's management.py owns the venv build (hash-pinned pip, verification, atomic rename), so it runs
    from the staged tree in a subprocess; the running code is not involved. Any failure raises here, with nothing
    changed, the same as install_runtime_packages. An absent staged web requirement (older release) builds nothing.
    """
    src = stage['src']
    if not lifecycle_base._present(src / 'management.py') or not lifecycle_base._present(src / 'web-requirements.txt'):
        return
    command = [sys.executable, str(src / 'management.py'), 'web-env', 'install', '--target', str(target)]
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=WEB_VENV_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise lifecycle_base.LifecycleError(f'web venv build did not finish: {exc}; nothing changed') from exc
    if proc.returncode != 0:
        lines = (proc.stderr or proc.stdout).strip().splitlines()
        reason = lines[-1] if lines else f'exit {proc.returncode}'
        raise lifecycle_base.LifecycleError(f'web venv build failed: {reason}; nothing changed')


def _package_names(lock) -> set[str]:
    """The runtime/ directory names a lock's components resolve to (managed_runtime.package_dir's naming)."""
    components = lock.get('components') if isinstance(lock, dict) else None
    if not isinstance(components, dict) or not components:
        raise ValueError(f'{RUNTIME_LOCK} has no components')
    names = set()
    for name, comp in components.items():
        version, digest = (comp.get('version'), comp.get('binary_sha256')) if isinstance(comp, dict) else (None, None)
        if not (isinstance(version, str) and version and isinstance(digest, str) and SHA256_HEX.fullmatch(digest)):
            raise ValueError(f'{RUNTIME_LOCK} has an invalid {name} entry')
        names.add(f'{name}-{version}-{digest[:12]}')
    return names


def prune_runtime_packages(target: Path):
    """Remove runtime/ package directories that neither the active nor the rollback snapshot still uses.

    Keeps what the install's runtime.lock.json names and, when the rollback snapshot carries a lock, what that names
    (a snapshot without one needs no packages). Fails closed: a missing, unreadable or invalid lock where one is
    required removes nothing. Only real directories named after a pinned component (PRUNE_PREFIXES) are candidates;
    anything else under runtime/ is left alone. Called after a committed transition, so any failure here is skipped,
    never raised.
    """
    try:
        keep = _package_names(lifecycle_base._read_json(target / RUNTIME_LOCK))
        previous = target / 'rollback' / 'previous' / RUNTIME_LOCK
        if lifecycle_base._present(previous):
            keep |= _package_names(lifecycle_base._read_json(previous))
        runtime = target / 'runtime'
        if not runtime.is_dir() or runtime.is_symlink():
            return
        for entry in runtime.iterdir():
            if entry.name.startswith(PRUNE_PREFIXES) and entry.name not in keep \
                    and entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
    except (OSError, ValueError):
        return


def fresh_staging(target: Path) -> Path:
    """A new 0700 staging directory under the install's updates/ area, emptied first."""
    staging = target / 'updates' / 'staging'
    lifecycle_base._remove(staging)
    staging.mkdir(mode=0o700, parents=True)
    return staging
