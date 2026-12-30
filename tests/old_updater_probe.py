"""Subprocess helper for tests/test_lifecycle_v1_1_1_compat.py. Not a test module.

  python3 old_updater_probe.py <fixture_dir> verify <dist> <tag> <commit>
      v1.0.0-shaped check: the fixture's release_artifacts.verify on the archive in <dist>.
  python3 old_updater_probe.py <fixture_dir> stage <dist> <tag> <commit>
      v1.1.1-shaped pre-stop steps: release_artifacts.verify, safe_extract into a temp dir, lifecycle.verify_extracted
      and lifecycle.program_set on the extracted tree. Nothing is installed, stopped or downloaded.

Prints one JSON line. A refusal is reported as {"refused": "<message>"} with exit 0, so the caller records the
observed behaviour; an import or interpreter failure exits nonzero.
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path


def _report(doc: dict) -> None:
    print(json.dumps(doc, sort_keys=True))


def main(argv: list[str]) -> int:
    fixture, op, dist, tag, commit = Path(argv[0]), argv[1], Path(argv[2]), argv[3], argv[4]
    sys.path.insert(0, str(fixture))  # the OLD modules first: every import below resolves inside the fixture
    import release_artifacts as ra
    if op == 'verify':
        try:
            files = ra.verify(dist, tag, commit)
        except ra.ArtifactError as exc:
            _report({'refused': str(exc)})
            return 0
        _report({'verified': True, 'files': sorted(files)})
        return 0
    if op == 'stage':
        # v1.x: verify_extracted and program_set live in lifecycle. v2.0.1 moved verify_extracted to lifecycle_release
        # and program_set to lifecycle_program; the stage op follows whichever layout the fixture carries.
        if (fixture / 'lifecycle_release.py').is_file():
            # v2.0.1 layout: import only the modules these functions live in (not the lifecycle package root).
            import lifecycle_base
            import lifecycle_program
            import lifecycle_release
            verify_extracted, program_set = lifecycle_release.verify_extracted, lifecycle_program.program_set
            refusal = lifecycle_base.LifecycleError
        else:
            import lifecycle as lc
            verify_extracted, program_set = lc.verify_extracted, lc.program_set
            refusal = lc.LifecycleError
        try:
            files = ra.verify(dist, tag, commit)
            with tempfile.TemporaryDirectory(prefix='old-stage-') as tmp:
                src = Path(tmp) / 'src'
                archive = dist / ra.ARCHIVE_NAME.format(tag=tag)
                ra.safe_extract(archive, src)
                verify_extracted(src, tag, commit)
                program = program_set(src)
            known = set(ra.GENERATED_FILES) | set(ra.EXECUTABLE_PROGRAM_FILES) | set(ra.DATA_PROGRAM_FILES)
            _report({'verified': True, 'program_set_ok': True, 'program_dirs': list(program['dirs']),
                     'archive_members': sorted(files),
                     'unknown_to_old_code': sorted(n for n in files if n not in known)})
        except (ra.ArtifactError, refusal) as exc:
            _report({'refused': str(exc)})
        return 0
    if op == 'runtime-install':
        # v2.0.1 install_runtime_packages: the staged release's pins are read, each archive is fetched as a release
        # asset (the release's own files in <dist>, with the GitHub digest the v2.0.1 fetch checks), and the staged
        # managed_runtime.py installs them under <target>/runtime. Any download outside the release is a test failure.
        import hashlib
        import lifecycle_release as lr
        target = Path(argv[5])
        src = dist / 'src'
        lock = json.loads((src / 'runtime.lock.json').read_text(encoding='utf-8'))
        assets = [{'name': c['asset'], 'digest': 'sha256:' + hashlib.sha256((dist / c['asset']).read_bytes()).hexdigest()}
                  for c in lock['components'].values()]

        class ReleaseGitHub:
            def download(self, repo, tag, name, into):
                (Path(into) / name).write_bytes((dist / name).read_bytes())

        def no_network(url, size):
            raise AssertionError(f'unexpected network access: {url}')

        stage = {'src': src, 'dist': dist, 'tag': tag, 'release': {'assets': assets}}
        try:
            lr.install_runtime_packages(target, stage, 'example-owner/autocontroller', gh=ReleaseGitHub(),
                                        download=no_network)
            _report({'installed': True})
        except lr.lifecycle_base.LifecycleError as exc:
            _report({'refused': str(exc)})
        return 0
    if op == 'prune':
        # v2.0.1 prune_runtime_packages after a committed transition: <dist> is the install root, holding the active
        # runtime.lock.json and, for a rollback, rollback/previous/runtime.lock.json.
        import lifecycle_release as lr
        lr.prune_runtime_packages(dist)
        runtime = dist / 'runtime'
        _report({'remaining': sorted(p.name for p in runtime.iterdir()) if runtime.is_dir() else []})
        return 0
    raise SystemExit(f'unknown op {op!r}')


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
