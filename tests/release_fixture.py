"""Tiny release fixtures: a runtime lock with fake OpenCode/Engram archives, and a valid release archive.

The runtime archives are small tar.gz files whose single member is the lock's member name; the lock pins their
real SHA256 and size, and each binary's real SHA256 and size, so `managed_runtime.install` can verify and install
them exactly as it would the pinned packages. Release archives are written in the layout read_archive/verify
expect. No network, no git, no real OpenCode or Engram bytes.
"""
import gzip
import hashlib
import io
import json
import stat
import tarfile
import zipfile
from pathlib import Path

import release_artifacts as ra

# component -> (asset name, member name in the archive, license file under licenses/)
LOCK_ASSETS = {
    'opencode': ('opencode-linux-x64.tar.gz', 'opencode', 'licenses/opencode.txt'),
    'engram': ('engram_3.9.0_linux_amd64.tar.gz', 'engram', 'licenses/engram.txt'),
    'ast-grep': ('app-x86_64-unknown-linux-gnu.zip', 'ast-grep', 'licenses/ast-grep.txt'),
}
VERSIONS = {'opencode': '2.5.1', 'engram': '3.9.0', 'ast-grep': '0.51.4'}
COMMIT = 'a' * 40


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def web_dist(dest: Path, marker: str = '') -> Path:
    """A minimal compiled GUI (index.html plus one asset) for a release build; returns dest.

    A release commit that declares the web program dir must be built with a dist (release_artifacts refuses
    otherwise). `marker` changes the asset bytes so two releases in one test have different web/dist trees.
    """
    (dest / 'assets').mkdir(parents=True, exist_ok=True)
    (dest / 'index.html').write_text('<!doctype html>\n<title>fixture</title>\n', encoding='utf-8')
    (dest / 'assets' / 'app.js').write_text(f'// fixture bundle {marker}\n', encoding='utf-8')
    return dest


def build_release(repo, tag: str, commit: str, out, scratch: Path, marker: str = ''):
    """ra.build for a fixture commit whose declaration may vary: a dist is supplied exactly when it declares web.

    Production refusals (declared without a dist, a dist for a commit that does not declare web) are tested in
    tests/test_release_artifacts.py; fixtures must not hide them, so this helper only chooses the right argument.
    """
    declares = 'web' in ra._committed_program_lists(Path(repo), commit)['DATA_PROGRAM_DIRS']
    return ra.build(repo, tag, commit, out, web_dist(scratch, marker) if declares else None)


def _tar_gz(member: str, body: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tar:
        info = tarfile.TarInfo(member)
        info.size = len(body)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(body))
    return buf.getvalue()


def _zip(member: str, body: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        info = zipfile.ZipInfo(member)
        info.external_attr = (stat.S_IFREG | 0o755) << 16
        zf.writestr(info, body)
    return buf.getvalue()


def runtime_packages(text: str = '') -> tuple[dict[str, bytes], dict]:
    """(component -> fake archive bytes, lock document pinning them). `text` changes every binary's bytes."""
    archives: dict[str, bytes] = {}
    components = {}
    for name, (asset, member, license_file) in LOCK_ASSETS.items():
        version = VERSIONS[name]
        body = f'{name} {version} fake binary {text}\n'.encode()
        data = _zip(member, body) if asset.endswith('.zip') else _tar_gz(member, body)
        archives[name] = data
        tag = version if name == 'ast-grep' else f'v{version}'
        components[name] = {
            'version': version, 'tag': tag, 'source': f'https://github.com/example-owner/{name}',
            'commit': 'b' * 40, 'asset': asset,
            'url': f'https://github.com/example-owner/{name}/releases/download/{tag}/{asset}',
            'archive_sha256': _sha(data), 'archive_size': len(data),
            'member': member, 'binary_sha256': _sha(body), 'binary_size': len(body),
            'license': 'MIT', 'license_file': license_file,
        }
    return archives, {'schema': 1, 'platform': 'linux-amd64', 'components': components}


def write_release(dist: Path, tag: str = 'v1.2.3') -> dict[str, bytes]:
    """Write a valid release archive, SHA256SUMS and the pinned runtime archives into dist; return the archives."""
    dist.mkdir(parents=True, exist_ok=True)
    archives, lock = runtime_packages()
    files = {
        'VERSION': json.dumps({'commit': COMMIT, 'tag': tag}, sort_keys=True).encode() + b'\n',
        'PROGRAM.json': json.dumps({'schema': 1, 'executable': [], 'data': [], 'dirs': []}).encode() + b'\n',
        'runtime.lock.json': (json.dumps(lock, sort_keys=True, indent=2) + '\n').encode(),
    }
    manifest = ''.join(f'{_sha(data)}  {name}\n' for name, data in sorted(files.items()))
    files['MANIFEST.sha256'] = manifest.encode()
    prefix = f'autocontroller-{tag}'
    raw = io.BytesIO()
    with gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode='w', format=tarfile.PAX_FORMAT) as tar:
            for name in sorted(files):
                info = tarfile.TarInfo(f'{prefix}/{name}')
                info.size = len(files[name])
                info.mode = 0o644
                tar.addfile(info, io.BytesIO(files[name]))
    archive = dist / ra.ARCHIVE_NAME.format(tag=tag)
    archive.write_bytes(raw.getvalue())
    (dist / 'SHA256SUMS').write_text(f'{_sha(archive.read_bytes())}  {archive.name}\n', encoding='utf-8')
    for name, data in archives.items():
        (dist / LOCK_ASSETS[name][0]).write_bytes(data)
    return archives
