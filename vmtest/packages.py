"""Candidate release packages for the upgrade scenario, built from one checked-out commit on the host.

Runs release_artifacts.py `build` then `verify --commit` for each candidate tag, each in its own directory.
Local files only: no git tag is created or read, and nothing touches GitHub. Fail closed on any non-zero
exit, on a checkout whose HEAD is not the expected commit, and on a dirty tracked tree.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import baseline, manifest

CANDIDATE_TAGS = ('v2.0.0', 'v2.0.1')
GIT_TIMEOUT = 120
BUILD_TIMEOUT = 600
VERIFY_TIMEOUT = 300
HEX40 = re.compile(r'[0-9a-f]{40}')
# Directory layout written by prepare_packages(), relative to the --packages directory:
#   packages.json                      the record below (written last, atomically)
#   <tag>/autocontroller-<tag>.tar.gz  candidate archive (release_artifacts.py build)
#   <tag>/SHA256SUMS                   its checksum line (release_artifacts.py build)
#   baseline/autocontroller-v1.1.1.tar.gz  the pinned published baseline (vmtest/baseline.json)
RECORD = 'packages.json'
BASELINE_DIR = 'baseline'


class PackageError(RuntimeError):
    pass


@dataclass(frozen=True)
class Package:
    tag: str
    directory: Path      # <out>/<tag>/ holds the archive and SHA256SUMS
    archive: Path
    sums: Path
    archive_sha256: str  # real digest of the archive file
    sums_sha256: str     # real digest of SHA256SUMS


def _run(argv: list[str], *, cwd: Path, timeout: int, what: str) -> bytes:
    try:
        proc = subprocess.run(argv, cwd=cwd, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PackageError(f'{what} did not run: {exc}') from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode('utf-8', 'replace').strip()[-400:]
        raise PackageError(f'{what} exited {proc.returncode}: {detail}')
    return proc.stdout


def checkout_state(repo: Path, commit: str) -> None:
    """Refuse unless HEAD is exactly `commit` and no tracked file is modified or staged."""
    if not HEX40.fullmatch(commit or ''):
        raise PackageError('commit must be a full 40-character lowercase hex SHA')
    head = _run(['git', '-C', str(repo), 'rev-parse', 'HEAD'], cwd=repo, timeout=GIT_TIMEOUT,
                what='git rev-parse HEAD').decode('ascii').strip()
    if head != commit:
        raise PackageError(f'HEAD {head} is not the expected commit {commit}')
    dirty = _run(['git', '-C', str(repo), 'status', '--porcelain', '--untracked-files=no'], cwd=repo,
                 timeout=GIT_TIMEOUT, what='git status')
    if dirty.strip():
        raise PackageError('tracked files are modified or staged; commit or stash them before packaging')


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_candidates(repo: Path, commit: str, web_dist: Path, out: Path,
                     tags: tuple[str, ...] = CANDIDATE_TAGS) -> list[Package]:
    """Build and verify each tag from `commit` into out/<tag>/. Returns the packages in tag order."""
    repo = Path(repo).resolve()
    web_dist = Path(web_dist).resolve()
    if not (web_dist / 'index.html').is_file():
        raise PackageError(f'web dist has no index.html: {web_dist}')
    checkout_state(repo, commit)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    script = repo / 'release_artifacts.py'
    packages = []
    for tag in tags:
        directory = out / tag
        directory.mkdir(mode=0o700)
        _run([sys.executable, str(script), 'build', '--repo', str(repo), '--tag', tag, '--commit', commit,
              '--out', str(directory), '--web-dist', str(web_dist)],
             cwd=repo, timeout=BUILD_TIMEOUT, what=f'release_artifacts build {tag}')
        _run([sys.executable, str(script), 'verify', '--dist', str(directory), '--tag', tag, '--commit', commit],
             cwd=repo, timeout=VERIFY_TIMEOUT, what=f'release_artifacts verify {tag}')
        archive = directory / f'autocontroller-{tag}.tar.gz'
        sums = directory / 'SHA256SUMS'
        packages.append(Package(tag=tag, directory=directory, archive=archive, sums=sums,
                                archive_sha256=_sha256(archive), sums_sha256=_sha256(sums)))
    return packages


def prepare_packages(repo: Path, commit: str, web_dist: Path, out: Path, cache: Path) -> dict:
    """Write the --packages directory: the two candidates plus the pinned baseline, then packages.json.

    The record is written last and atomically, so a partly prepared directory never loads as complete.
    """
    out = Path(out)
    candidates = build_candidates(repo, commit, web_dist, out)
    pin = baseline.load()
    base_src = baseline.ensure_baseline(Path(cache), pin)
    base_dir = out / BASELINE_DIR
    base_dir.mkdir(mode=0o700, exist_ok=True)
    # The cache file is named by digest; the package directory uses the published asset name.
    (base_dir / pin['asset']).write_bytes(base_src.read_bytes())
    record = {
        'schema': 1,
        'commit': commit,
        'candidates': [
            {'tag': p.tag, 'archive': f'{p.tag}/{p.archive.name}', 'sums': f'{p.tag}/SHA256SUMS',
             'archive_sha256': p.archive_sha256, 'sums_sha256': p.sums_sha256}
            for p in candidates
        ],
        'baseline': {'tag': pin['tag'], 'commit': pin['commit'], 'archive': f'{BASELINE_DIR}/{pin["asset"]}',
                     'algorithm': pin['algorithm'], 'digest': pin['digest']},
    }
    tmp = out / f'.{RECORD}.tmp'
    tmp.write_text(json.dumps(record, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    os.replace(tmp, out / RECORD)
    return load_packages(out)


def load_packages(out: Path) -> dict:
    """Read and re-verify a --packages directory. Refuses anything not matching the record exactly.

    Every file is hashed again here, so a file changed after preparation is refused before any guest boots.
    """
    out = Path(out)
    try:
        record = json.loads((out / RECORD).read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise PackageError(f'cannot read {RECORD} in {out}: {exc}') from exc
    if not isinstance(record, dict) or record.get('schema') != 1 or set(record) != {'schema', 'commit', 'candidates',
                                                                                      'baseline'}:
        raise PackageError('packages.json must be schema 1 with commit, candidates and baseline only')
    if not HEX40.fullmatch(str(record['commit'])):
        raise PackageError('packages.json commit must be a full 40-character lowercase hex SHA')
    candidates = record['candidates']
    if not isinstance(candidates, list) or [c.get('tag') for c in candidates] != list(CANDIDATE_TAGS):
        raise PackageError(f'packages.json must list exactly {", ".join(CANDIDATE_TAGS)} in order')
    checked = {'commit': record['commit'], 'candidates': [], 'baseline': None}
    for entry in candidates:
        tag = entry['tag']
        archive = _member(out, entry['archive'], f'{tag}/autocontroller-{tag}.tar.gz')
        sums = _member(out, entry['sums'], f'{tag}/SHA256SUMS')
        _check_digest(archive, entry['archive_sha256'], 'candidate archive')
        _check_digest(sums, entry['sums_sha256'], 'SHA256SUMS')
        checked['candidates'].append({'tag': tag, 'archive': str(archive), 'sums': str(sums),
                                      'archive_sha256': entry['archive_sha256'],
                                      'sums_sha256': entry['sums_sha256']})
    pin = baseline.load()
    base = record['baseline']
    if base != {'tag': pin['tag'], 'commit': pin['commit'], 'archive': f'{BASELINE_DIR}/{pin["asset"]}',
                'algorithm': pin['algorithm'], 'digest': pin['digest']}:
        raise PackageError('packages.json baseline does not match vmtest/baseline.json')
    archive = _member(out, base['archive'], f'{BASELINE_DIR}/{pin["asset"]}')
    _check_digest(archive, pin['digest'], 'baseline archive', algorithm=pin['algorithm'])
    checked['baseline'] = {'tag': pin['tag'], 'commit': pin['commit'], 'archive': str(archive),
                           'digest': pin['digest'], 'algorithm': pin['algorithm']}
    return checked


def _member(out: Path, relative: str, expected: str) -> Path:
    """A record path must be exactly the expected layout path, a regular file (never a link) inside out."""
    if relative != expected:
        raise PackageError(f'packages.json path {relative!r} must be {expected!r}')
    path = out / relative
    if path.is_symlink() or not path.is_file():
        raise PackageError(f'{relative} is missing or not a regular file')
    return path


def _check_digest(path: Path, expected: str, what: str, algorithm: str = 'sha256') -> None:
    try:
        manifest.verify_digest(path, algorithm, expected)
    except manifest.ManifestError as exc:
        raise PackageError(f'{what} does not match its recorded digest: {exc}') from exc
