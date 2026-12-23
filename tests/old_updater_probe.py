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
        import lifecycle as lc
        try:
            files = ra.verify(dist, tag, commit)
            with tempfile.TemporaryDirectory(prefix='old-stage-') as tmp:
                src = Path(tmp) / 'src'
                archive = dist / ra.ARCHIVE_NAME.format(tag=tag)
                ra.safe_extract(archive, src)
                lc.verify_extracted(src, tag, commit)
                program = lc.program_set(src)
            known = set(ra.GENERATED_FILES) | set(ra.EXECUTABLE_PROGRAM_FILES) | set(ra.DATA_PROGRAM_FILES)
            _report({'verified': True, 'program_set_ok': True, 'program_dirs': list(program['dirs']),
                     'archive_members': sorted(files),
                     'unknown_to_old_code': sorted(n for n in files if n not in known)})
        except (ra.ArtifactError, lc.LifecycleError) as exc:
            _report({'refused': str(exc)})
        return 0
    raise SystemExit(f'unknown op {op!r}')


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
