"""Offline tests for the Golden Standard v2 security gates: the CodeQL SARIF gate and the OSV comparison.

The gates decide whether a pull request is blocked, so each one is tested against fixtures that match the
shapes the tools really emit: CodeQL SARIF with rules grouped under tool.extensions (codeql-action v4.39.7
runs `interpret-results --sarif-group-rules-by-pack`), and `osv-scanner scan --format json` output.
Nothing here calls the network or a scanner binary.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import codeql_gate as gate  # noqa: E402
import osv_new_findings as osv  # noqa: E402


def sarif(rules_in_driver=(), rules_in_extension=(), result=None, results=None):
    """A one-run SARIF document. Rules are grouped by component, as the CodeQL CLI writes them."""
    run = {
        "tool": {
            "driver": {"name": "CodeQL", "rules": list(rules_in_driver)},
            "extensions": [{"name": "codeql/python-queries", "rules": list(rules_in_extension)}],
        },
        "results": list(results) if results is not None else ([result] if result is not None else []),
    }
    return {"version": "2.1.0", "runs": [run]}


SQL_RULE = {
    "id": "py/sql-injection",
    "properties": {"security-severity": "8.8"},
    "defaultConfiguration": {"level": "error"},
}
MEDIUM_RULE = {
    "id": "py/weak-hash",
    "properties": {"security-severity": "5.3"},
    "defaultConfiguration": {"level": "warning"},
}
NOTE_RULE = {"id": "py/unused", "properties": {"security-severity": "1.0"}, "defaultConfiguration": {"level": "note"}}


def through_extension(rule_index=0, component=0):
    """A result whose rule is defined only in the first extension (SARIF indexes tool.extensions)."""
    return {
        "ruleId": "py/sql-injection",
        "level": "warning",
        "rule": {"id": "py/sql-injection", "index": rule_index, "toolComponent": {"index": component}},
    }


class CodeQLGateTests(unittest.TestCase):
    def serious(self, document):
        return gate.serious_findings(document)

    def test_high_severity_rule_defined_in_an_extension_fails(self):
        # Regression: the first gate read only tool.driver.rules and so passed this finding (fail open).
        doc = sarif(rules_in_extension=[SQL_RULE], result=through_extension())
        found = self.serious(doc)
        self.assertEqual(len(found), 1)
        self.assertIn("py/sql-injection", found[0])
        self.assertIn("8.8", found[0])

    def test_component_index_counts_extensions_not_the_driver(self):
        doc = sarif(
            rules_in_driver=[MEDIUM_RULE], rules_in_extension=[NOTE_RULE], result=through_extension(component=1)
        )
        doc["runs"][0]["tool"]["extensions"].append({"name": "second", "rules": [SQL_RULE]})
        self.assertEqual(len(self.serious(doc)), 1)

    def test_medium_severity_rule_in_an_extension_passes(self):
        doc = sarif(
            rules_in_extension=[MEDIUM_RULE],
            result={
                "ruleId": "py/weak-hash",
                "level": "warning",
                "rule": {"id": "py/weak-hash", "index": 0, "toolComponent": {"index": 0}},
            },
        )
        self.assertEqual(self.serious(doc), [])

    def test_error_level_fails_without_a_security_severity(self):
        doc = sarif(result={"ruleId": "x/style", "level": "error"}, rules_in_driver=[{"id": "x/style"}])
        self.assertEqual(len(self.serious(doc)), 1)

    def test_absent_level_uses_the_rule_default_configuration(self):
        # A result with no level takes the rule's defaultConfiguration.level ("error" here), so it fails.
        doc = sarif(rules_in_driver=[SQL_RULE], result={"ruleId": "py/sql-injection"})
        self.assertEqual(len(self.serious(doc)), 1)

    def test_absent_level_and_default_is_warning_and_passes(self):
        doc = sarif(
            rules_in_driver=[{"id": "py/minor", "properties": {"security-severity": "2.0"}}],
            result={"ruleId": "py/minor"},
        )
        self.assertEqual(self.serious(doc), [])

    def test_unresolved_rule_fails_closed(self):
        doc = sarif(rules_in_extension=[SQL_RULE], result={"ruleId": "py/not-defined", "level": "warning"})
        with self.assertRaises(gate.MalformedSarif):
            self.serious(doc)

    def test_ambiguous_rule_fails_closed(self):
        # The same id in two components cannot be resolved without a toolComponent index: fail closed.
        doc = sarif(
            rules_in_driver=[SQL_RULE],
            rules_in_extension=[SQL_RULE],
            result={"ruleId": "py/sql-injection", "level": "warning"},
        )
        with self.assertRaises(gate.MalformedSarif):
            self.serious(doc)

    def test_unreadable_security_severity_fails_closed(self):
        for severity in ("high", "nan"):
            doc = sarif(
                rules_in_driver=[{"id": "py/x", "properties": {"security-severity": severity}}],
                result={"ruleId": "py/x", "level": "warning"},
            )
            with self.subTest(severity=severity), self.assertRaises(gate.MalformedSarif):
                self.serious(doc)

    def test_unknown_level_fails_closed(self):
        doc = sarif(rules_in_driver=[SQL_RULE], result={"ruleId": "py/sql-injection", "level": "fatal"})
        with self.assertRaises(gate.MalformedSarif):
            self.serious(doc)

    def test_missing_results_list_in_a_run_fails_closed(self):
        doc = sarif(rules_in_driver=[SQL_RULE])
        del doc["runs"][0]["results"]
        with self.assertRaises(gate.MalformedSarif):
            self.serious(doc)

    def test_run_without_tool_driver_fails_closed(self):
        doc = {"version": "2.1.0", "runs": [{"results": []}]}
        with self.assertRaises(gate.MalformedSarif):
            self.serious(doc)

    def test_index_out_of_range_fails_closed(self):
        doc = sarif(rules_in_extension=[SQL_RULE], result=through_extension(rule_index=5))
        with self.assertRaises(gate.MalformedSarif):
            self.serious(doc)

    def test_toolcomponent_index_out_of_range_fails_closed(self):
        doc = sarif(rules_in_extension=[SQL_RULE], result=through_extension(component=9))
        with self.assertRaises(gate.MalformedSarif):
            self.serious(doc)

    def test_rule_index_that_names_another_rule_fails_closed(self):
        doc = sarif(
            rules_in_extension=[MEDIUM_RULE, SQL_RULE],
            result={
                "ruleId": "py/sql-injection",
                "level": "warning",
                "rule": {"id": "py/sql-injection", "index": 0, "toolComponent": {"index": 0}},
            },
        )
        with self.assertRaises(gate.MalformedSarif):
            self.serious(doc)

    def test_note_level_low_severity_passes(self):
        doc = sarif(
            rules_in_extension=[NOTE_RULE],
            result={
                "ruleId": "py/unused",
                "level": "note",
                "rule": {"id": "py/unused", "index": 0, "toolComponent": {"index": 0}},
            },
        )
        self.assertEqual(self.serious(doc), [])

    def _run_main(self, documents):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as tmp:
            for name, document in documents.items():
                Path(tmp, name).write_text(
                    json.dumps(document) if not isinstance(document, str) else document, encoding="utf-8"
                )
            return gate.main([tmp])

    def test_main_passes_clean_directory(self):
        self.assertEqual(
            self._run_main(
                {
                    "upload.sarif": sarif(
                        rules_in_extension=[MEDIUM_RULE],
                        result={
                            "ruleId": "py/weak-hash",
                            "level": "warning",
                            "rule": {"id": "py/weak-hash", "index": 0, "toolComponent": {"index": 0}},
                        },
                    )
                }
            ),
            0,
        )

    def test_main_fails_on_high_severity_through_extension(self):
        self.assertEqual(
            self._run_main({"upload.sarif": sarif(rules_in_extension=[SQL_RULE], result=through_extension())}), 1
        )

    def test_main_fails_on_malformed_json(self):
        self.assertEqual(self._run_main({"upload.sarif": "{not json"}), 1)

    def test_main_fails_on_empty_directory(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as tmp:
            self.assertEqual(gate.main([tmp]), 1)

    def test_main_fails_on_missing_directory(self):
        self.assertEqual(gate.main(["/nonexistent-codeql-dir-for-test"]), 1)

    def test_main_fails_on_wrong_argument_count(self):
        self.assertEqual(gate.main([]), 1)


def osv_document(*findings):
    """An osv-scanner JSON document: findings are (ecosystem, name, version, group id, max_severity) tuples."""
    packages = {}
    for ecosystem, name, version, group_id, severity in findings:
        entry = packages.setdefault(
            (ecosystem, name, version),
            {
                "package": {"name": name, "version": version, "ecosystem": ecosystem},
                "vulnerabilities": [],
                "groups": [],
            },
        )
        entry["vulnerabilities"].append({"id": group_id})
        group = {"ids": [group_id], "aliases": [group_id]}
        if severity is not None:
            group["max_severity"] = severity
        entry["groups"].append(group)
    return {
        "results": [{"source": {"path": "x", "type": "lockfile"}, "packages": list(packages.values())}]
        if packages
        else []
    }


LODASH_HIGH = ("npm", "lodash", "4.17.15", "GHSA-p6mc-m468-83gw", "7.4")
LODASH_HIGH_2 = ("npm", "lodash", "4.17.15", "GHSA-r5fr-rjxr-66jc", "8.1")
LODASH_MED = ("npm", "left-pad", "1.0.0", "GHSA-low-0000", "5.0")


class OsvNewFindingsTests(unittest.TestCase):
    def new(self, base, head):
        return osv.serious_new(base, head)

    def test_new_high_finding_fails(self):
        self.assertEqual(len(self.new(osv_document(), osv_document(LODASH_HIGH))), 1)

    def test_pre_existing_high_finding_does_not_fail_an_unrelated_change(self):
        # An advisory already present in base never fails the pull request, even when it is still unfixed.
        self.assertEqual(self.new(osv_document(LODASH_HIGH), osv_document(LODASH_HIGH)), [])

    def test_removing_a_vulnerable_package_passes(self):
        self.assertEqual(self.new(osv_document(LODASH_HIGH), osv_document()), [])

    def test_new_medium_finding_passes(self):
        self.assertEqual(self.new(osv_document(), osv_document(LODASH_MED)), [])

    def test_new_finding_without_readable_severity_fails_closed(self):
        for severity in (None, "nan"):
            with self.subTest(severity=severity):
                finding = ("npm", "x", "1.0.0", "GHSA-no-score", severity)
                self.assertEqual(len(self.new(osv_document(), osv_document(finding))), 1)

    def test_newly_added_second_finding_fails_even_when_first_pre_exists(self):
        self.assertEqual(len(self.new(osv_document(LODASH_HIGH), osv_document(LODASH_HIGH, LODASH_HIGH_2))), 1)

    def test_version_bump_that_keeps_an_old_advisory_is_not_new(self):
        bumped = ("npm", "lodash", "4.17.16", "GHSA-p6mc-m468-83gw", "7.4")
        self.assertEqual(self.new(osv_document(LODASH_HIGH), osv_document(bumped)), [])

    def test_malformed_output_raises(self):
        with self.assertRaises(osv.InputError):
            osv.serious_new({"results": "nope"}, osv_document())

    def test_package_without_fields_raises(self):
        bad = {"results": [{"packages": [{"package": {"name": "x"}, "groups": []}]}]}
        with self.assertRaises(osv.InputError):
            osv.serious_new(bad, osv_document())

    def test_group_without_ids_raises(self):
        bad = {
            "results": [
                {"packages": [{"package": {"name": "x", "version": "1", "ecosystem": "npm"}, "groups": [{"ids": []}]}]}
            ]
        }
        with self.assertRaises(osv.InputError):
            osv.serious_new(bad, osv_document())


class OsvPrCheckScriptTests(unittest.TestCase):
    """scripts/osv-pr-check.sh with a fake osv-scanner that writes canned JSON and exits as configured."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.root = Path(self._tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.head = self.root / "head"
        self.base = self.root / "base"
        for side in (self.head, self.base):
            (side / "web").mkdir(parents=True)
            (side / "web" / "package-lock.json").write_text("{}", encoding="utf-8")
            (side / "web-requirements.txt").write_text("x==1\n", encoding="utf-8")
            (side / "scripts").mkdir()
            (side / "scripts" / "osv_new_findings.py").write_text(
                (ROOT / "scripts" / "osv_new_findings.py").read_text(encoding="utf-8"), encoding="utf-8"
            )

    def tearDown(self):
        self._tmp.cleanup()

    def fake_scanner(self, behaviour):
        """behaviour: a mapping from lockfile name and side to (exit code, JSON document)."""
        table = self.root / "table.json"
        table.write_text(json.dumps(behaviour), encoding="utf-8")
        script = self.bin / "osv-scanner"
        script.write_text(textwrap_script(table), encoding="utf-8")
        script.chmod(0o755)

    def run_check(self):
        env = {"PATH": f"{self.bin}:{os.environ['PATH']}", "LANG": "C.UTF-8", "HOME": str(self.root)}
        out = self.root / "out"
        result = subprocess.run(
            ["bash", str(ROOT / "scripts" / "osv-pr-check.sh"), str(self.head), str(self.base), str(out)],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        return result

    def scanner_table(self, head_json, base_json, head_status=0, base_status=0):
        clean = {"results": []}
        table = {}
        for lock in ("web/package-lock.json", "web-requirements.txt"):
            table[f"head:{lock}"] = [head_status, head_json.get(lock, clean)]
            table[f"base:{lock}"] = [base_status, base_json.get(lock, clean)]
        return table

    def test_new_high_finding_in_the_lockfile_fails_the_check(self):
        self.fake_scanner(self.scanner_table({"web/package-lock.json": osv_document(LODASH_HIGH)}, {}, head_status=1))
        self.assertNotEqual(self.run_check().returncode, 0)

    def test_pre_existing_finding_passes_the_check(self):
        base_and_head = osv_document(LODASH_HIGH)
        self.fake_scanner(
            self.scanner_table(
                {"web/package-lock.json": base_and_head},
                {"web/package-lock.json": base_and_head},
                head_status=1,
                base_status=1,
            )
        )
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_scanner_error_fails_closed(self):
        self.fake_scanner(self.scanner_table({}, {}, head_status=127))
        self.assertNotEqual(self.run_check().returncode, 0)

    def test_api_failure_status_fails_closed(self):
        self.fake_scanner(self.scanner_table({}, {}, base_status=129))
        self.assertNotEqual(self.run_check().returncode, 0)

    def test_missing_lockfile_on_head_fails_closed(self):
        (self.head / "web-requirements.txt").unlink()
        self.fake_scanner(self.scanner_table({}, {}))
        self.assertNotEqual(self.run_check().returncode, 0)

    def test_wrong_argument_count_is_a_usage_error(self):
        result = subprocess.run(
            ["bash", str(ROOT / "scripts" / "osv-pr-check.sh"), "only-one"], capture_output=True, text=True, timeout=30
        )
        self.assertEqual(result.returncode, 2)


def textwrap_script(table_path):
    """A bash fake of osv-scanner: it reads the lockfile path and the checkout side from the table."""
    return f"""#!/usr/bin/env bash
set -euo pipefail
lock=""
out=""
while [ $# -gt 0 ]; do
  case "$1" in
    -L) lock="$2"; shift 2 ;;
    --output-file) out="$2"; shift 2 ;;
    *) shift ;;
  esac
done
case "$lock" in
  */web/package-lock.json) rel=web/package-lock.json ;;
  *) rel=web-requirements.txt ;;
esac
# The side is the checkout directory name (head or base) that contains the lockfile.
if [[ "$lock" == */head/* ]]; then side=head; else side=base; fi
python3 - "{table_path}" "$side:$rel" "$out" <<'PY'
import json, sys
table, key, out = sys.argv[1], sys.argv[2], sys.argv[3]
status, doc = json.load(open(table))[key]
open(out, 'w').write(json.dumps(doc))
sys.exit(status)
PY
"""


if __name__ == "__main__":
    unittest.main()
