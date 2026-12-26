"""Fail the pull-request CodeQL gate on a serious finding in post-processed SARIF.

Usage: codeql_gate.py SARIF_DIR

Reads *.sarif in SARIF_DIR, which must be the analyze action's `post-processed-sarif-path` output. That
output is filtered to the pull request's changed lines (diff-informed analysis). Only the raw CLI output
is not filtered, so this script must not read it.

Edge case: when the diff ranges are empty, the action does not filter and the post-processed file keeps
every alert in the analysed code. Such a run fails on any serious alert, including pre-existing ones.

Serious means: a result at level `error`, or a result whose rule has a security-severity of 7.0 or more
(high and critical). Rule metadata is read from `tool.driver.rules` and from every `tool.extensions[].rules`,
because the CodeQL CLI groups rules by query pack (`--sarif-group-rules-by-pack`). A result whose rule
cannot be resolved fails closed.

Exit 0 only when SARIF_DIR holds at least one *.sarif file and every file is well formed and has no serious
result. Anything else exits 1.
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

SERIOUS_SECURITY_SEVERITY = 7.0
LEVELS = ("none", "note", "warning", "error")


class MalformedSarif(Exception):
    """The document cannot be evaluated; the gate fails closed."""


def _rule_tables(run: dict) -> list[dict]:
    """Every rule-carrying component of a run: the driver, then each extension, in order."""
    tool = run.get("tool")
    if not isinstance(tool, dict) or not isinstance(tool.get("driver"), dict):
        raise MalformedSarif("run has no tool.driver")
    components = [tool["driver"]]
    extensions = tool.get("extensions", [])
    if not isinstance(extensions, list):
        raise MalformedSarif("tool.extensions is not a list")
    if not all(isinstance(ext, dict) for ext in extensions):
        raise MalformedSarif("a tool extension is not an object")
    components.extend(extensions)
    tables = []
    for component in components:
        rules = component.get("rules", [])
        if not isinstance(rules, list):
            raise MalformedSarif("a rules value is not a list")
        tables.append({"rules": rules, "name": component.get("name", "?")})
    return tables


def _resolve(result: dict, run: dict) -> dict:
    """The rule object a result refers to, found by id within the component it names (or any component).

    Raises MalformedSarif when the result has no resolvable rule. A rule is found by ruleId, and when the
    result names a toolComponent index, only that component's rules are searched. Indexes into the
    component's rules array are honoured when the result carries rule.index.
    """
    tables = _rule_tables(run)
    rule_ref = result.get("rule") if isinstance(result.get("rule"), dict) else {}
    rule_id = result.get("ruleId") or rule_ref.get("id")
    if rule_id is not None and not isinstance(rule_id, str):
        raise MalformedSarif(f"ruleId {rule_id!r} is not a string")
    component = rule_ref.get("toolComponent")
    component_index = component.get("index") if isinstance(component, dict) else None
    if component_index == -1:  # the SARIF default: not given
        component_index = None

    if component_index is not None:
        if (
            not isinstance(component_index, int)
            or isinstance(component_index, bool)
            or not 0 <= component_index < len(tables) - 1
        ):
            raise MalformedSarif(f"result {rule_id} names an unknown toolComponent index {component_index!r}")
        candidates = [tables[component_index + 1]]  # SARIF indexes tool.extensions; tables[0] is the driver
    else:
        candidates = tables

    rule_index = rule_ref.get("index")
    if rule_index is not None:
        # A positional reference resolves to exactly one rule in the named component (or in any component
        # when no toolComponent index is given). The rule id, when present, must agree with it.
        if not isinstance(rule_index, int) or isinstance(rule_index, bool):
            raise MalformedSarif(f"result {rule_id} has a non-integer rule index {rule_index!r}")
        hits = [
            table["rules"][rule_index]
            for table in candidates
            if 0 <= rule_index < len(table["rules"]) and isinstance(table["rules"][rule_index], dict)
        ]
        if len(hits) != 1:
            raise MalformedSarif(f"result {rule_id} rule index {rule_index} resolves to {len(hits)} rules")
        if rule_id is not None and hits[0].get("id") != rule_id:
            raise MalformedSarif(f"rule index {rule_index} is {hits[0].get('id')!r}, result names {rule_id!r}")
        return hits[0]

    if not rule_id:
        raise MalformedSarif("result has neither a ruleId nor a rule reference")
    matches = [
        rule for table in candidates for rule in table["rules"] if isinstance(rule, dict) and rule.get("id") == rule_id
    ]
    if len(matches) != 1:
        raise MalformedSarif(f"rule {rule_id} resolves to {len(matches)} definitions (need exactly one)")
    return matches[0]


def _security_severity(rule: dict) -> float | None:
    properties = rule.get("properties")
    raw = properties.get("security-severity") if isinstance(properties, dict) else None
    if raw is None:
        return None
    try:
        severity = float(raw)
    except (TypeError, ValueError) as exc:
        raise MalformedSarif(f"unreadable security-severity {raw!r}") from exc
    if not math.isfinite(severity):  # NaN compares false with every threshold
        raise MalformedSarif(f"unreadable security-severity {raw!r}")
    return severity


def _level(result: dict, rule: dict) -> str:
    """Result level: the result's own, else the rule's defaultConfiguration.level, else `warning` (SARIF default)."""
    level = result.get("level")
    if level is None:
        default = rule.get("defaultConfiguration")
        level = default.get("level") if isinstance(default, dict) else None
    if level is None:
        level = "warning"
    if level not in LEVELS:
        raise MalformedSarif(f"unknown level {level!r}")
    return level


def serious_findings(document: object) -> list[str]:
    """Descriptions of each serious result in one parsed SARIF document; raises MalformedSarif when unreadable."""
    if not isinstance(document, dict) or not isinstance(document.get("runs"), list):
        raise MalformedSarif("SARIF has no runs list")
    found = []
    for run in document["runs"]:
        if not isinstance(run, dict):
            raise MalformedSarif("a run is not an object")
        results = run.get("results")
        if not isinstance(results, list):
            raise MalformedSarif("a run has no results list")
        # Validate the tool structure even when the run has no results, so a malformed run cannot pass by emptiness.
        _rule_tables(run)
        for result in results:
            if not isinstance(result, dict):
                raise MalformedSarif("a result is not an object")
            rule = _resolve(result, run)
            severity = _security_severity(rule)
            level = _level(result, rule)
            if level == "error" or (severity is not None and severity >= SERIOUS_SECURITY_SEVERITY):
                found.append(f"{rule.get('id')} level={level} security-severity={severity}")
    return found


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: codeql_gate.py SARIF_DIR", file=sys.stderr)
        return 1
    files = sorted(Path(argv[0]).glob("*.sarif"))
    if not files:
        print(f"no SARIF files in {argv[0]}: refusing to pass", file=sys.stderr)
        return 1
    failures = []
    for path in files:
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
            findings = serious_findings(document)
        except (OSError, ValueError, MalformedSarif) as exc:
            print(f"{path.name}: cannot evaluate: {exc}", file=sys.stderr)
            return 1
        failures.extend(f"{path.name}: {finding}" for finding in findings)
    for line in failures:
        print(f"serious CodeQL finding: {line}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
