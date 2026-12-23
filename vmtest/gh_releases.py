"""Host-side builder for the read-only release fixture served by the guest `gh` stand-in.

The fixture is one deterministic gzip tar of the candidate archives and SHA256SUMS already verified by
packages.load_packages(). The guest extracts it under FIXTURE_DIR, and vmtest/guest/gh answers the release
API calls from it. Nothing here touches the network; the digests are real SHA-256 values of the files.

Layout inside the tar (paths are relative, no leading slash):
  repo                          OWNER/REPO and a newline
  latest                        TAG and a newline
  TAG/release.json             GitHub release object for TAG (assets carry API-style sha256 digests)
  TAG/ref.json                  git/ref/tags/TAG answer, pointing at the candidate commit
  TAG/assets/<archive name>     the candidate archive, byte for byte
  TAG/assets/SHA256SUMS         its checksum file, byte for byte
Runtime archives are not listed as assets, so the product keeps using its pinned URLs.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import tarfile
from pathlib import Path

from .scenario import GUEST_HOME

FIXTURE_DIR = f'{GUEST_HOME}/.local/share/vmtest-gh-releases'  # under the controller user's HOME in the guest
REPO = 'example-owner/autocontroller'
SUMS_NAME = 'SHA256SUMS'


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _member(tar: tarfile.TarFile, name: str, data: bytes, *, directory: bool = False) -> None:
    info = tarfile.TarInfo(name)
    info.uid = info.gid = 0
    info.uname = info.gname = ''
    info.mtime = 0
    if directory:
        info.type = tarfile.DIRTYPE
        info.mode = 0o700
        tar.addfile(info)
        return
    info.size = len(data)
    info.mode = 0o600
    tar.addfile(info, io.BytesIO(data))


def _directories(names: list[str]) -> list[str]:
    seen: list[str] = []
    for name in names:
        parts = name.split('/')[:-1]
        for depth in range(1, len(parts) + 1):
            directory = '/'.join(parts[:depth])
            if directory not in seen:
                seen.append(directory)
    return seen


def build_fixture(package_set: dict, latest: str, tags: tuple[str, ...], repo: str = REPO) -> bytes:
    """Return the deterministic gzip tar of the release fixture for `tags`, served as `latest`.

    `package_set` is packages.load_packages()'s result. Raises ValueError on any unknown or empty input,
    or when a file no longer matches the digest recorded in the package set.
    """
    if not tags:
        raise ValueError('the release fixture needs at least one tag')
    if latest not in tags:
        raise ValueError(f'latest {latest!r} is not one of the fixture tags')
    if not re.fullmatch(r'[A-Za-z0-9._-]+/[A-Za-z0-9._-]+', repo):
        raise ValueError(f'repository must be OWNER/REPO: {repo!r}')
    candidates = {c['tag']: c for c in package_set['candidates']}
    commit = package_set['commit']
    entries: dict[str, bytes] = {
        'repo': f'{repo}\n'.encode('ascii'),
        'latest': f'{latest}\n'.encode('ascii'),
    }
    for tag in tags:
        if tag not in candidates:
            raise ValueError(f'tag {tag!r} is not a candidate in the package set')
        candidate = candidates[tag]
        archive_path = Path(candidate['archive'])
        sums_path = Path(candidate['sums'])
        archive = archive_path.read_bytes()
        sums = sums_path.read_bytes()
        if _sha256(archive) != candidate['archive_sha256']:
            raise ValueError(f'{tag} archive does not match its recorded digest')
        if _sha256(sums) != candidate['sums_sha256']:
            raise ValueError(f'{tag} {SUMS_NAME} does not match its recorded digest')
        archive_name = archive_path.name
        assets = [{'name': archive_name, 'size': len(archive), 'digest': f'sha256:{_sha256(archive)}'},
                  {'name': SUMS_NAME, 'size': len(sums), 'digest': f'sha256:{_sha256(sums)}'}]
        release = {'tag_name': tag, 'name': tag, 'draft': False, 'prerelease': False,
                   'published_at': '2026-01-01T00:00:00Z',
                   'html_url': f'https://github.com/{repo}/releases/tag/{tag}',
                   'body': f'Release notes for {tag} (vmtest fixture).', 'assets': assets}
        ref = {'ref': f'refs/tags/{tag}', 'object': {'type': 'commit', 'sha': commit}}
        entries[f'{tag}/release.json'] = json.dumps(release, indent=2, sort_keys=True).encode('utf-8') + b'\n'
        entries[f'{tag}/ref.json'] = json.dumps(ref, indent=2, sort_keys=True).encode('utf-8') + b'\n'
        entries[f'{tag}/assets/{archive_name}'] = archive
        entries[f'{tag}/assets/{SUMS_NAME}'] = sums
    names = sorted(entries)
    raw = io.BytesIO()
    # gzip header mtime 0 and no stored filename: the same bytes on every call.
    with gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode='w', format=tarfile.PAX_FORMAT) as tar:
            for directory in _directories(names):
                _member(tar, directory, b'', directory=True)
            for name in names:
                _member(tar, name, entries[name])
    return raw.getvalue()
