"""Pinned published baseline (v1.1.1): the archive the upgrade scenario installs first.

Loaded and validated like vmtest/manifest.py: exact schema, exact release URL, SHA-256 checked before use.
The network is used only by ensure_baseline() on a cache miss, and only for the pinned https URL.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import fetch, manifest

PIN = Path(__file__).resolve().parent / 'baseline.json'
REPO = 'bigtcze/autocontroller'
MAX_BYTES = 64 * 1024 ** 2
PIN_KEYS = frozenset({'schema', 'tag', 'commit', 'asset', 'url', 'algorithm', 'digest'})


class BaselineError(ValueError):
    pass


# Pre-seeded Engram generation for the upgrade scenario (listed as a stand-in in docs/VM_TESTING.md).
# These are LITERALS copied from runtime.lock.json at Engram v3.7.2. They are deliberately NOT read from
# runtime.lock.json: when V2 bumps its Engram pin, this scenario must keep seeding v3.7.2 and so exercise a real
# Engram data upgrade. Reading the lock here would silently make the seed follow the pin.
BASELINE_ENGRAM = {
    'tag': 'v3.7.2',
    'url': 'https://github.com/Gentleman-Programming/engram/releases/download/v3.7.2/engram_3.7.2_linux_amd64.tar.gz',
    'archive_sha256': '8db9d5db1c1574b8b830aac4ffbe86c024014aed6b9a3f0406ac3361a152cdf0',
    'archive_size': 8365851,
    'member': 'engram',
    'binary_sha256': '6b0142921ff3496e32561835c7645acbf61e8e49467976469f0b5b1153935a0c',
    'binary_size': 22569122,
}


def validate(data: dict) -> dict:
    """Fail closed: exact keys, exact release URL for the tag, SHA-256 only, full commit."""
    # `type(...) is int` keeps JSON `true` from passing as schema 1.
    if not isinstance(data, dict) or type(data.get('schema')) is not int or data.get('schema') != 1:
        raise BaselineError('baseline must declare schema 1')
    if set(data) != PIN_KEYS:
        raise BaselineError(f'baseline keys must be exactly {", ".join(sorted(PIN_KEYS))}')
    tag = data['tag']
    if not isinstance(tag, str) or not re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+', tag):
        raise BaselineError('baseline tag must be a stable vX.Y.Z')
    commit = data['commit']
    if not isinstance(commit, str) or not re.fullmatch(r'[0-9a-f]{40}', commit):
        raise BaselineError('baseline commit must be a full 40-character lowercase hex SHA')
    asset = f'autocontroller-{tag}.tar.gz'
    if data['asset'] != asset:
        raise BaselineError(f'baseline asset must be {asset}')
    url = f'https://github.com/{REPO}/releases/download/{tag}/{asset}'
    if data['url'] != url:
        raise BaselineError(f'baseline url must be exactly {url}')
    if data['algorithm'] != 'sha256':
        raise BaselineError('baseline digest algorithm must be sha256')
    digest = data['digest']
    if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise BaselineError('baseline digest must be 64 lowercase hex characters')
    return data


def load(path: Path = PIN) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise BaselineError(f'cannot read baseline pin {path}: {exc}') from exc
    return validate(data)


def cache_path(cache: Path, pin: dict) -> Path:
    # Keyed by digest: a changed pin can never reuse an old file.
    return Path(cache) / f"baseline-{pin['algorithm']}-{pin['digest']}.tar.gz"


def ensure_baseline(cache: Path, pin: dict | None = None) -> Path:
    """Return a verified cached baseline archive, downloading it on a miss. Never returns an unverified file."""
    pin = validate(pin) if pin is not None else load()
    target = cache_path(cache, pin)
    if target.exists():
        try:
            manifest.verify_digest(target, pin['algorithm'], pin['digest'])
            return target
        except manifest.ManifestError:
            target.unlink()  # corrupt cache entry: fetch again, never reuse it
    fetch.download(pin['url'], target, max_bytes=MAX_BYTES)
    try:
        manifest.verify_digest(target, pin['algorithm'], pin['digest'])
    except manifest.ManifestError as exc:
        target.unlink(missing_ok=True)
        raise BaselineError(f'downloaded baseline fails its pinned digest: {exc}') from exc
    return target
