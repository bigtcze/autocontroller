#!/usr/bin/env python3
"""Guest-side seed of a pre-existing Engram generation for the upgrade scenario. Runs as tester, script on stdin.

It uses the EXTRACTED v1.1.1 release's own memory.py (passed by path in argv) so the on-disk layout is the one
v1.1.1 reads: state/memory/gen-<16 hex>/{engram,data/engram.db}, active.json and checked-boot.

Inputs (argv, all public): the v1.1.1 release directory, the Engram tag, its URL, and the literal archive digest,
binary digest and member name from vmtest/baseline.py. Nothing secret is passed or printed.

Steps, all fail-closed:
  1. download the archive from the pinned https URL, check its size and SHA-256 against the literals;
  2. extract the member named by the literal, check the binary's size and SHA-256;
  3. create state/memory/gen-<16 hex>/ with the binary (mode 0700) and start it through v1.1.1's Runtime.
     start_process(folder), which creates data/engram.db. Close it again;
  4. write active.json {generation, version} atomically, and checked-boot = current boot_id WITHOUT a newline,
     the exact form v1.1.1 Runtime.startup (memory.py l.232) compares after strip().

Runtime.start_process needs the socket directory /run/user/<uid>/autocontroller-memory with mode 0700 owned by
tester. The caller (the scenario) must create it before this script runs; this script refuses otherwise.
"""
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import stat
import sys
import tarfile
import urllib.request
from pathlib import Path

MAX_ARCHIVE = 64 * 1024 ** 2


def fail(message: str) -> None:
    print(f'seed_engram: {message}', file=sys.stderr)
    sys.exit(1)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def main() -> None:
    release, state, tag, url, archive_sha, archive_size, member, binary_sha, binary_size = sys.argv[1:10]
    release = Path(release)
    state = Path(state)
    if not re.fullmatch(r'v\d+\.\d+\.\d+', tag):
        fail('tag must be vX.Y.Z')
    if not re.fullmatch(r'[0-9a-f]{64}', archive_sha) or not re.fullmatch(r'[0-9a-f]{64}', binary_sha):
        fail('digests must be 64 lowercase hex characters')
    if url != f'https://github.com/Gentleman-Programming/engram/releases/download/{tag}/engram_{tag[1:]}_linux_amd64.tar.gz':
        fail('URL is not the pinned release asset')
    sys.path.insert(0, str(release))
    import memory  # the extracted v1.1.1 release's own module, not the checkout

    # 1. archive: pinned https URL only; size and digest checked before any extraction.
    req = urllib.request.Request(url, headers={'User-Agent': 'AutoController-vmtest-seed'})
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = resp.read(MAX_ARCHIVE + 1)
    if len(data) > MAX_ARCHIVE or len(data) != int(archive_size):
        fail('archive size does not match the pin')
    if sha256(data) != archive_sha:
        fail('archive SHA-256 does not match the pin')

    # 2. binary: the one member named by the literal.
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as tar:
        members = [m for m in tar.getmembers() if m.isfile() and Path(m.name).name == member]
        if len(members) != 1 or members[0].size > 150_000_000:
            fail('archive must hold exactly one engram member')
        binary = tar.extractfile(members[0]).read()
    if len(binary) != int(binary_size) or sha256(binary) != binary_sha:
        fail('binary SHA-256 does not match the pin')

    # 3. generation folder and start through v1.1.1's Runtime.
    socket_dir = memory.socket_path().parent
    if not socket_dir.is_dir() or stat.S_IMODE(socket_dir.stat().st_mode) != 0o700:
        fail('Engram socket directory must exist with mode 0700 (created by the scenario)')
    runtime = memory.Runtime(state)
    folder = runtime.root / ('gen-' + secrets.token_hex(8))
    folder.mkdir(mode=0o700)
    try:
        (folder / 'engram').write_bytes(binary)
        (folder / 'engram').chmod(0o700)
        (folder / 'data').mkdir(mode=0o700, exist_ok=True)
        runtime.start_process(folder)
        runtime.close()
        if not (folder / 'data' / 'engram.db').is_file() or (folder / 'data' / 'engram.db').stat().st_size == 0:
            fail('Engram did not create data/engram.db')
        memory.atomic(runtime.active, {'generation': folder.name, 'version': tag})
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        # No newline: v1.1.1 compares read_text() (no strip) with the stripped boot id.
        with open(runtime.boot, 'w', encoding='utf-8') as handle:
            handle.write(boot)
        os.chmod(runtime.boot, 0o600)
    except BaseException:
        runtime.close()
        shutil.rmtree(folder, ignore_errors=True)
        raise
    print(json.dumps({'generation': folder.name, 'version': tag}))


if __name__ == '__main__':
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:  # never print secrets; the type and message only
        fail(f'{type(exc).__name__}: {exc}')
