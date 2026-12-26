"""Fail a pull request only on known vulnerabilities that the change introduces.

Usage: osv_new_findings.py BASE_JSON HEAD_JSON

Both arguments are `osv-scanner scan --format json` outputs of the same lockfile at the pull request
base and head. Exit codes: 0 when no serious new finding exists, 1 when one does, 2 on unusable input.
Scanner failure is decided by the caller from osv-scanner's own exit status (1 means findings, any
other non-zero status is an error); this script only reads the JSON it is given.

A finding is new when BASE has none of its vulnerability ids for the same package, at any version: a
version bump that does not yet fix an old advisory introduces nothing. It is serious when its
max_severity score is at least 7.0 (high or critical). A finding without a readable score fails closed.
A finding already in BASE never fails the pull request, so a newly published advisory for an unchanged
dependency cannot break an unrelated change.
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

SERIOUS = 7.0


class InputError(Exception):
    """Unreadable or malformed scanner output."""


def _findings(document: object) -> list[tuple[str, str, str, list[str], float | None]]:
    """Each (ecosystem, name, version, vulnerability ids, severity score or None when unreadable) in a scan."""
    if not isinstance(document, dict) or not isinstance(document.get("results", []), list):
        raise InputError("scanner output has no results list")
    found = []
    for result in document.get("results", []):
        if not isinstance(result, dict) or not isinstance(result.get("packages", []), list):
            raise InputError("a scan result has no packages list")
        for entry in result.get("packages", []):
            if not isinstance(entry, dict):
                raise InputError("a package entry is not an object")
            package = entry.get("package")
            if not isinstance(package, dict) or not all(
                isinstance(package.get(k), str) for k in ("ecosystem", "name", "version")
            ):
                raise InputError("a package entry has no ecosystem, name and version")
            groups = entry.get("groups", [])
            if not isinstance(groups, list):
                raise InputError("a package groups value is not a list")
            for group in groups:
                if not isinstance(group, dict) or not isinstance(group.get("ids"), list) or not group["ids"]:
                    raise InputError("a vulnerability group has no ids")
                ids = sorted(map(str, group["ids"]))
                found.append((package["ecosystem"], package["name"], package["version"], ids, _score(group)))
    return found


def _score(group: dict) -> float | None:
    raw = group.get("max_severity")
    if raw is None:
        return None
    try:
        score = float(raw)
    except (TypeError, ValueError):
        return None
    return score if math.isfinite(score) else None  # NaN compares false with every threshold


def serious_new(base: object, head: object) -> list[str]:
    """Descriptions of serious findings present in head and absent from base."""
    known = {(ecosystem, name, id_) for ecosystem, name, _, ids, _ in _findings(base) for id_ in ids}
    problems = []
    for ecosystem, name, version, ids, score in _findings(head):
        if any((ecosystem, name, id_) in known for id_ in ids):
            continue
        group = ids[0]
        if score is None:
            problems.append(f"{group} in {ecosystem} {name}@{version}: no readable severity (fails closed)")
        elif score >= SERIOUS:
            problems.append(f"{group} in {ecosystem} {name}@{version}: severity {score}")
    return problems


def _load(path: str) -> object:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InputError(f"{path}: {exc}") from exc


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: osv_new_findings.py BASE_JSON HEAD_JSON", file=sys.stderr)
        return 2
    try:
        problems = serious_new(_load(argv[0]), _load(argv[1]))
    except InputError as exc:
        print(f"cannot evaluate OSV output: {exc}", file=sys.stderr)
        return 2
    for line in problems:
        print(f"new serious known vulnerability: {line}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
