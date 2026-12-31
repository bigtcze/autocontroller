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
    'jsonc-parser': ('jsonc-parser-3.3.1.tgz', 'package', 'licenses/jsonc-parser.txt'),
    'oh-my-opencode-slim': ('oh-my-opencode-slim-3.0.9.tgz', 'package', 'licenses/oh-my-opencode-slim.txt'),
}
VERSIONS = {'opencode': '2.5.1', 'engram': '3.9.0', 'ast-grep': '0.51.4', 'jsonc-parser': '3.3.1',
            'oh-my-opencode-slim': '3.0.9'}
# npm package trees: their archives hold files under package/, and the lock pins the installed tree (see tree_pin).
TREE_COMPONENTS = ('jsonc-parser', 'oh-my-opencode-slim')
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
    # Byte-stable: a fixed mtime on the member and the gzip header, so the lock's digest does not depend on the clock.
    raw = io.BytesIO()
    with gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode='w') as tar:
            info = tarfile.TarInfo(member)
            info.size = len(body)
            info.mode = 0o755
            info.mtime = 0
            tar.addfile(info, io.BytesIO(body))
    return raw.getvalue()


def _zip(member: str, body: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        info = zipfile.ZipInfo(member)
        info.external_attr = (stat.S_IFREG | 0o755) << 16
        zf.writestr(info, body)
    return buf.getvalue()


def license_bytes(name: str) -> bytes:
    """The bytes a tree's installed LICENSE holds: the checkout's own licenses/<name>.txt, copied byte for byte.

    The lifecycle worlds copy the real licenses/ directory into each release, and managed_runtime installs whatever
    licenses/<name>.txt the tree carries. So a tree pin must use the checkout's exact bytes (some are CRLF).
    """
    return (Path(__file__).resolve().parents[1] / 'licenses' / f'{name}.txt').read_bytes()


def _tgz_files(files: dict[str, bytes]) -> bytes:
    """A tar.gz of regular files under the npm `package/` prefix (the layout of an npm tarball). Byte-stable."""
    raw = io.BytesIO()
    with gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode='w') as tar:
            for rel, body in sorted(files.items()):
                info = tarfile.TarInfo(f'package/{rel}')
                info.size = len(body)
                info.mode = 0o644
                info.mtime = 0
                tar.addfile(info, io.BytesIO(body))
    return raw.getvalue()


def tree_parts(name: str, text: str = '') -> tuple[dict[str, bytes], dict[str, bytes]]:
    """(archive files, installed files) of an npm tree component, as managed_runtime installs it.

    The archive carries a README that install must skip. The installed tree is what install keeps plus LICENSE;
    oh-my-opencode-slim also carries its jsonc-parser dependency under node_modules/jsonc-parser.
    """
    if name == 'jsonc-parser':
        kept = {'package.json': b'{"name": "jsonc-parser"}\n', 'lib/umd/main.js': f'// jsonc {text}\n'.encode()}
        installed = {**kept, 'LICENSE': license_bytes(name)}
    elif name == 'oh-my-opencode-slim':
        kept = {'package.json': b'{"name": "oh-my-opencode-slim"}\n', 'dist/index.js': f'// omo {text}\n'.encode(),
                'src/skills/demo/SKILL.md': b'# demo\n'}
        _, dependency = tree_parts('jsonc-parser', text)
        installed = {**kept, 'LICENSE': license_bytes(name),
                     **{f'node_modules/jsonc-parser/{rel}': body for rel, body in dependency.items()}}
    else:
        raise ValueError(f'not an npm tree component: {name}')
    return {**kept, 'README.md': b'not part of the run-time tree\n'}, installed


def tree_pin(installed: dict[str, bytes]) -> tuple[str, int]:
    """(binary_sha256, binary_size) of an installed npm tree, as the lock pins it.

    The digest is the SHA256 of one sorted line per entry under the tree root: `dir <rel>` for each directory and
    `file <sha256> <size> <rel>` for each file. The size is the total bytes of the files. An independent restatement
    of managed_runtime's manifest, so a change to that format fails the fixture tests.
    """
    lines = [f'file {_sha(body)} {len(body)} {rel}\n' for rel, body in installed.items()]
    dirs = {'/'.join(rel.split('/')[:i]) for rel in installed for i in range(1, len(rel.split('/')))}
    lines += [f'dir {d}\n' for d in sorted(dirs)]
    return _sha(''.join(sorted(lines)).encode()), sum(len(body) for body in installed.values())


def runtime_packages(text: str = '') -> tuple[dict[str, bytes], dict]:
    """(component -> fake archive bytes, lock document pinning them). `text` changes every component's bytes.

    A binary component is one executable under its member name. An npm tree component is a package tarball whose
    lock pins the installed tree (tree_pin), not one file.
    """
    archives: dict[str, bytes] = {}
    components = {}
    for name, (asset, member, license_file) in LOCK_ASSETS.items():
        version = VERSIONS[name]
        if name in TREE_COMPONENTS:
            archive_files, installed = tree_parts(name, text)
            data = _tgz_files(archive_files)
            binary_sha, binary_size = tree_pin(installed)
            url = f'https://registry.npmjs.org/{name}/-/{asset}'
            tag = f'v{version}'
        else:
            body = f'{name} {version} fake binary {text}\n'.encode()
            data = _zip(member, body) if asset.endswith('.zip') else _tar_gz(member, body)
            binary_sha, binary_size = _sha(body), len(body)
            tag = version if name == 'ast-grep' else f'v{version}'
            url = f'https://github.com/example-owner/{name}/releases/download/{tag}/{asset}'
        archives[name] = data
        components[name] = {
            'version': version, 'tag': tag, 'source': f'https://github.com/example-owner/{name}',
            'commit': 'b' * 40, 'asset': asset, 'url': url,
            'archive_sha256': _sha(data), 'archive_size': len(data),
            'member': member, 'binary_sha256': binary_sha, 'binary_size': binary_size,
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
