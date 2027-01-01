"""Repository contract tests: text-level, stdlib only, no network, no git.

Deliberately simple: workflows are checked by text patterns rather than a YAML
parser so the suite stays dependency-free.
"""
import ast
import configparser
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tomllib
import unittest

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import bootstrap_policy
import release_artifacts
import release_policy
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import test_groups  # noqa: E402
import controller_parts  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {'.git', '__pycache__', '.pytest_cache'}
WORKFLOWS = ROOT / '.github' / 'workflows'
PERSONAL_PATH = re.compile(r'/home/(?!example(?![A-Za-z0-9._-]))[A-Za-z0-9._-]+')
TOKEN = re.compile(r'\b(?:gh[pousr]|github_pat)_[A-Za-z0-9_]{20,}')
USES = re.compile(r'^\s*(?:-\s*)?uses:\s*(\S+)', re.M)
SHA_PIN = re.compile(r'@[0-9a-f]{40}$')
IMAGES = ('debian:12', 'debian:13', 'ubuntu:24.04', 'ubuntu:26.04')
# An image reference without its digest. `distro:` labels in regression.yml name the distribution
# and are exempt; only image references must be digest-pinned.
UNPINNED_IMAGE = re.compile(r'(?<!distro: )\b(?:debian|ubuntu):[0-9.]+(?![0-9.])(?!@sha256:[a-f0-9]{64})')


def global_cfg_defaults():
    """Literal defaults of every `global_cfg.get("key", default)` in the controller sources (no import)."""
    def value(node):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
            return value(node.left) * value(node.right)  # e.g. 2*1024*1024*1024
        return ast.literal_eval(node)

    def is_global_cfg(node):
        return (isinstance(node, ast.Name) and node.id == 'global_cfg') or \
               (isinstance(node, ast.Attribute) and node.attr == 'global_cfg')

    defaults = {}
    for node in (n for p in controller_parts.source_paths() for n in ast.walk(ast.parse(p.read_text(encoding='utf-8')))):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'get'
                and is_global_cfg(node.func.value) and len(node.args) == 2
                and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)
                and not node.args[0].value.startswith('_')):
            defaults[node.args[0].value] = value(node.args[1])
    return defaults


def tracked_like_files():
    """Repository content: git-tracked paths when available, else a filesystem walk.

    git may be missing, the checkout may not be a repository, or it may refuse
    (e.g. ownership checks in a copied CI checkout). Any failure falls back.
    """
    try:
        proc = subprocess.run(['git', '-C', str(ROOT), 'ls-files', '-z', '--cached', '--others', '--exclude-standard'],
                              capture_output=True, timeout=60, check=False)
        if proc.returncode == 0:
            names = [n for n in proc.stdout.decode('utf-8', 'surrogateescape').split('\0') if n]
            paths = [ROOT / n for n in names if (ROOT / n).is_file()]
            if paths:
                yield from paths
                return
    except (OSError, subprocess.SubprocessError):
        pass
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            path = Path(dirpath) / name
            if path.suffix in ('.pyc',):
                continue
            yield path


def relative(path):
    return path.relative_to(ROOT).as_posix()


def read_text(path):
    try:
        return path.read_text(encoding='utf-8')
    except UnicodeDecodeError:
        return None


def workflow_text(name):
    return (WORKFLOWS / name).read_text(encoding='utf-8')


def job_block(text, job):
    """Return the lines of one job under `jobs:` (two-space indent), up to the next job."""
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line == f'  {job}:'), None)
    if start is None:
        return None
    block = []
    for line in lines[start + 1:]:
        if line.startswith('  ') and not line.startswith('   ') and line.strip():
            break  # next sibling job key
        if line and not line.startswith(' '):
            break  # next top-level key
        block.append(line)
    return '\n'.join(block)


CHECKOUT_USE = re.compile(r'^\s*(?:-\s+)?uses:\s*[\'"]?actions/checkout@')
STEP_ITEM = re.compile(r'^ *- ')
USES_KEY = re.compile(r'^( *(?:- +)?)uses:')


def _indent(line):
    return len(line) - len(line.lstrip(' '))


def checkout_steps(text):
    """(line number, block) for every workflow step whose `uses:` references actions/checkout@.

    A step block runs from its `- ` list item to the next non-blank line at the same or a
    smaller indent. Both `- uses:` and `- name:` ... `uses:` forms are handled.
    """
    lines = text.splitlines()
    steps = []
    for i, line in enumerate(lines):
        if not CHECKOUT_USE.match(line):
            continue
        start = i
        if not STEP_ITEM.match(line):
            # `- name:` form: the item dash is the nearest earlier list item with a smaller indent.
            start = next((j for j in range(i - 1, -1, -1)
                          if STEP_ITEM.match(lines[j]) and _indent(lines[j]) < _indent(line)), i)
        dash = _indent(lines[start])
        end = start + 1
        while end < len(lines) and (not lines[end].strip() or _indent(lines[end]) > dash):
            end += 1
        steps.append((i + 1, '\n'.join(lines[start:end])))
    return steps


def disables_persisted_credentials(block):
    """True only if the step's own `with:` mapping contains `persist-credentials: false`.

    A key at step level (outside `with:`) is ignored by actions/checkout, so it does not count.
    """
    lines = block.splitlines()
    match = next((USES_KEY.match(line) for line in lines if USES_KEY.match(line)), None)
    if match is None:
        return False
    key = len(match.group(1))  # column of the step's `uses:` key
    for i, line in enumerate(lines):
        if _indent(line) != key or line.strip() != 'with:':
            continue
        for sub in lines[i + 1:]:
            if sub.strip() and _indent(sub) <= key:
                break
            if re.fullmatch(r' +persist-credentials: +false\s*(#.*)?', sub):
                return True
    return False


def workflow_jobs(text):
    """Job keys under `jobs:` (two-space indent)."""
    return re.findall(r'(?m)^  ([A-Za-z0-9_-]+):\n(?=    )', text.split('\njobs:\n', 1)[1])


def is_reusable_call(block):
    """True for a job that calls a reusable workflow; its timeouts live on the called jobs."""
    return bool(re.search(r'(?m)^    uses: \./\.github/workflows/', block))


def needs_of(block):
    match = re.search(r'(?m)^    needs: \[([^\]]*)\]', block)
    return {name.strip() for name in match.group(1).split(',')} if match else set()


def top_level_permissions(text):
    """Scopes under the top-level `permissions:` key, stripped; None when absent."""
    match = re.search(r'(?m)^permissions:\n((?:  \S.*\n?)+)', text)
    return {line.strip() for line in match.group(1).splitlines()} if match else None


RUN_KEY = re.compile(r'^\s*(?:-\s+)?run:')


def run_bodies(text):
    """The value of every `run:` key: the inline value plus the block scalar that follows it."""
    lines = text.splitlines()
    bodies = []
    for i, line in enumerate(lines):
        if not RUN_KEY.match(line):
            continue
        key = line.index('run:')
        body = [line[key + len('run:'):]]
        for nxt in lines[i + 1:]:
            if nxt.strip() and _indent(nxt) <= key:
                break
            body.append(nxt)
        bodies.append('\n'.join(body))
    return bodies


class RepositoryContractTests(unittest.TestCase):
    def test_every_test_module_imports_the_isolation_module(self):
        # Script mode and `discover -s tests` do not import tests/__init__.py; without `import isolation` a module
        # run that way keeps the ambient runtime variables (issue #303). It must precede every import that is not the
        # standard library, so no project module reads the environment first.
        stdlib = set(sys.stdlib_module_names)
        missing = []
        for path in sorted((ROOT / 'tests').glob('test_*.py')):
            imports = [node for node in ast.parse(path.read_text(encoding='utf-8')).body
                       if isinstance(node, (ast.Import, ast.ImportFrom))]
            isolation_at = next((i for i, node in enumerate(imports)
                                 if isinstance(node, ast.Import) and any(a.name == 'isolation' for a in node.names)), None)
            first_other = next((i for i, node in enumerate(imports)
                                if (node.names[0].name if isinstance(node, ast.Import) else (node.module or ''))
                                .split('.')[0] not in stdlib and not (isinstance(node, ast.ImportFrom)
                                                                      and node.module == '__future__')), None)
            if isolation_at is None or (first_other is not None and first_other < isolation_at):
                missing.append(path.name)
        self.assertEqual(missing, [], 'test modules must `import isolation` before any non-stdlib import (issue #303)')

    def test_bootstrap_contract_is_satisfied_by_this_repository(self):
        paths = {relative(p) for p in tracked_like_files()}
        self.assertEqual(bootstrap_policy.missing(paths), [])

    def test_standard_version_marker_matches_policy(self):
        marker = ROOT / '.agents' / 'STANDARD_VERSION'
        self.assertTrue(marker.is_file(), 'missing .agents/STANDARD_VERSION')
        self.assertEqual(marker.read_text(encoding='utf-8').strip(), bootstrap_policy.VERSION)

    def test_no_pull_request_target_anywhere(self):
        for path in WORKFLOWS.glob('*.yml'):
            with self.subTest(workflow=path.name):
                self.assertNotIn('pull_request_target', path.read_text(encoding='utf-8'))

    def test_no_workflow_uses_secrets(self):
        for path in sorted(WORKFLOWS.glob('*.yml')):
            with self.subTest(workflow=path.name):
                self.assertNotIn('secrets.', path.read_text(encoding='utf-8'))

    def test_required_workflow_contract(self):
        text = workflow_text('required.yml')
        on_block = re.search(r'(?ms)^on:\n(.*?)(?=^\S)', text)
        self.assertIsNotNone(on_block, 'required.yml has no top-level on: block')
        self.assertRegex(on_block.group(1), r'(?m)^  pull_request:$')
        self.assertRegex(on_block.group(1), r'(?m)^  push:\n    branches: \[main\]$')
        block = job_block(text, 'required')
        self.assertIsNotNone(block, 'required job missing')
        self.assertIn('name: required', block)  # the status check name
        self.assertIn('if: always()', block)
        self.assertIn('regression', needs_of(block))
        self.assertIn('needs.regression.result', block)
        scripts = '\n'.join(run_bodies(block))
        self.assertRegex(scripts, r'= success', 'the aggregate must require success, not merely completion')

    def test_required_gates_codeql_and_osv_and_requires_success(self):
        text = workflow_text('required.yml')
        block = job_block(text, 'required')
        self.assertEqual(needs_of(block), {'regression', 'codeql', 'osv'})
        scripts = '\n'.join(run_bodies(block))
        self.assertRegex(scripts, r'test "\$REGRESSION" = success')
        self.assertRegex(scripts, r'test "\$CODEQL" = success')
        # osv runs on pull requests only: it must succeed there and be skipped only for pushes to main.
        self.assertRegex(scripts, r'test "\$OSV" = success')
        self.assertRegex(scripts, r'test "\$OSV" = skipped')

    def test_codeql_covers_the_three_languages_and_gates_only_pull_requests(self):
        text = workflow_text('required.yml')
        codeql = job_block(text, 'codeql')
        self.assertIsNotNone(codeql, 'codeql job missing')
        self.assertRegex(codeql, r'language: \[python, javascript-typescript, actions\]')
        self.assertIn('build-mode: none', codeql)
        self.assertIn('post-processed-sarif-path:', codeql)
        # Gate reads the post-processed output (diff-filtered), never the raw `output:` directory.
        gate = '\n'.join(run_bodies(codeql))
        self.assertIn('scripts/codeql_gate.py', gate)
        self.assertIn("if: github.event_name == 'pull_request'", codeql)
        self.assertIn("'never' || 'always'", codeql)

    def test_osv_job_is_pull_request_only_and_compares_the_merge_with_its_base(self):
        text = workflow_text('required.yml')
        osv = job_block(text, 'osv')
        self.assertIsNotNone(osv, 'osv job missing')
        self.assertIn("if: github.event_name == 'pull_request'", osv)
        self.assertIn('scripts/osv-pr-check.sh', '\n'.join(run_bodies(osv)))
        self.assertNotIn('ref:', osv)
        self.assertIn('fetch-depth: 2', osv)
        self.assertIn('HEAD^1', osv)

    def test_regression_full_input_defaults_false_and_gates_each_distro_step(self):
        text = workflow_text('regression.yml')
        full = re.search(r'(?m)^      full:\n(?:        .*\n)+', text)
        self.assertIsNotNone(full, 'regression.yml has no full input')
        self.assertIn('type: boolean', full.group(0))
        self.assertIn('default: false', full.group(0))
        # The full suite runs only when full is set; the smoke runs only when it is not.
        steps = {}
        for name in ('Full offline regression suite', 'Compatibility smoke'):
            match = re.search(r'(?ms)^      - name: ' + re.escape(name) + r'.*?(?=^      - name: |\Z)', text)
            self.assertIsNotNone(match, f'distro step missing: {name}')
            steps[name] = match.group(0)
        self.assertRegex(steps['Full offline regression suite'], r'(?m)^        if: inputs\.full$')
        self.assertRegex(steps['Compatibility smoke'], r'(?m)^        if: \$\{\{ !inputs\.full \}\}$')
        self.assertIn('scripts/offline-tests.sh', '\n'.join(run_bodies(steps['Full offline regression suite'])))
        self.assertIn('scripts/compat-smoke.sh', '\n'.join(run_bodies(steps['Compatibility smoke'])))
        # The syntax, lint/web and test-group jobs stay unconditional: the full hermetic suite runs on every PR and push.
        # Every `if:` in these jobs, as a plain key or after `- ` at any indent: a job-level one would skip the job.
        for job in ('syntax', 'tests', 'checks'):
            with self.subTest(job=job):
                conditions = re.findall(r'(?m)^\s*(?:-\s+)?if:\s*(.*)$', job_block(text, job))
                self.assertEqual(conditions, ['failure()'] if job == 'checks' else [])

    def test_pr_and_main_run_the_full_suite_once_and_release_is_the_only_full_caller(self):
        required = workflow_text('required.yml')
        self.assertIsNone(re.search(r'(?m)^    with:', job_block(required, 'regression')),
                          'required.yml must not pass inputs: PRs get the default (smoke) distro run')
        self.assertNotRegex(required, r'full:\s*true')
        release = workflow_text('release.yml')
        self.assertEqual(len(re.findall(r'(?m)^      full: true$', release)), 1)

    def test_gating_workflows_have_no_path_filters(self):
        # A path filter would skip the required check on some changes, leaving it unreported.
        for name in ('required.yml', 'regression.yml'):
            with self.subTest(workflow=name):
                self.assertNotRegex(workflow_text(name), r'(?m)^\s*paths(-ignore)?:')

    def test_required_concurrency_group_is_not_shared_for_push(self):
        text = workflow_text('required.yml')
        group = re.search(r'(?m)^  group: (.+)$', text)
        self.assertIsNotNone(group, 'concurrency group missing')
        # Push runs (including pushes to main) must each get a unique group.
        self.assertIn('github.run_id', group.group(1))
        self.assertIn("github.event_name == 'pull_request'", group.group(1))
        cancel = re.search(r'(?m)^  cancel-in-progress: (.+)$', text)
        self.assertIsNotNone(cancel, 'cancel-in-progress missing')
        self.assertIn("github.event_name == 'pull_request'", cancel.group(1))

    def test_no_continue_on_error(self):
        for path in WORKFLOWS.glob('*.yml'):
            with self.subTest(workflow=path.name):
                self.assertNotIn('continue-on-error', path.read_text(encoding='utf-8'))

    def test_third_party_actions_are_pinned_to_full_sha(self):
        for path in WORKFLOWS.glob('*.yml'):
            for ref in USES.findall(path.read_text(encoding='utf-8')):
                with self.subTest(workflow=path.name, uses=ref):
                    if ref.startswith('./'):
                        continue
                    self.assertRegex(ref, SHA_PIN)

    def test_mise_itself_is_pinned_to_one_exact_version(self):
        # Without `version`, the action installs the newest release. Renovate's github-actions manager moves this pin.
        versions = set()
        for path in WORKFLOWS.glob('*.yml'):
            text = path.read_text(encoding='utf-8')
            pins = re.findall(r'jdx/mise-action@[^\n]*\n\s+with:\n(?:(?!\s+- )[^\n]*\n)*?\s+version: (v\d+\.\d+\.\d+)\n', text)
            with self.subTest(workflow=path.name):
                self.assertEqual(len(pins), text.count('uses: jdx/mise-action@'))
            versions.update(pins)
        self.assertEqual(len(versions), 1)

    def test_regression_covers_all_support_images(self):
        # Every image is digest-pinned in both the CI matrix and the release artifacts loop.
        for name in ('regression.yml', 'release.yml'):
            text = workflow_text(name)
            with self.subTest(workflow=name):
                self.assertEqual(UNPINNED_IMAGE.findall(text), [])
            for image in IMAGES:
                with self.subTest(workflow=name, image=image):
                    self.assertIn(image, text)
                    self.assertRegex(text, re.escape(image) + r'@sha256:[a-f0-9]{64}(?![a-f0-9])')

    def test_example_config_matches_controller_global_defaults(self):
        # Every global key the controller reads with a literal default is in config.example.json with
        # that default, and the example holds nothing else (update_repository and projects are read
        # by validate_config, not by a global_cfg.get call).
        defaults = global_cfg_defaults()
        example = json.loads((ROOT / 'config.example.json').read_text(encoding='utf-8'))
        self.assertEqual(set(defaults) | {'update_repository', 'projects', 'web'}, set(example))
        # The optional web section is validated by management.validate_web_config (one rule, issue #119).
        self.assertEqual(example['web'], {'bind': '0.0.0.0', 'port': 8790, 'trusted_proxies': []})
        for key, default in defaults.items():
            with self.subTest(key=key):
                self.assertEqual(example[key], default)

    def test_top_level_permissions_are_read_only(self):
        for path in WORKFLOWS.glob('*.yml'):
            with self.subTest(workflow=path.name):
                self.assertEqual(top_level_permissions(path.read_text(encoding='utf-8')), {'contents: read'})

    def test_no_run_block_interpolates_an_expression(self):
        # Interpolating ${{ }} inside run: is a script-injection shape; values go through env:.
        for path in sorted(WORKFLOWS.glob('*.yml')):
            for body in run_bodies(path.read_text(encoding='utf-8')):
                with self.subTest(workflow=path.name, run=body.strip().splitlines()[0][:60]):
                    self.assertNotIn('${{', body)

    def test_run_bodies_parser_finds_inline_and_block_scripts(self):
        snippet = ('jobs:\n  a:\n    steps:\n'
                   '      - run: echo "${{ github.sha }}"\n'  # inline form, injected
                   '      - name: b\n'
                   '        run: |\n'
                   '          echo "$VALUE"\n'
                   '        env:\n'
                   '          VALUE: ${{ github.sha }}\n')   # expression in env, not in run
        bodies = run_bodies(snippet)
        self.assertEqual(len(bodies), 2)
        self.assertTrue(any('${{' in b for b in bodies))
        self.assertEqual(sum('${{' in b for b in bodies), 1)

    def test_vm_lifecycle_triggers_are_main_push_schedule_and_manual_only(self):
        text = workflow_text('vm-lifecycle.yml')
        triggers = text.split('permissions:', 1)[0].split('on:', 1)[1]
        self.assertIn('schedule:', triggers)
        self.assertIn('workflow_dispatch:', triggers)
        # push runs only on main: exactly one branch filter, no tags, paths or branches-ignore.
        push = re.search(r'(?m)^  push:\n((?:    .*\n|\n)*?)(?=^  \S|\Z)', triggers)
        self.assertIsNotNone(push, 'vm-lifecycle.yml has no push: trigger')
        self.assertRegex(push.group(1), r'(?m)^    branches: \[main\]$')
        for key in ('tags', 'paths', 'branches-ignore'):
            with self.subTest(key=key):
                self.assertNotRegex(push.group(1), rf'(?m)^\s*{key}:')
        for trigger in ('pull_request', 'pull_request_target', 'workflow_call', 'release'):
            with self.subTest(trigger=trigger):
                self.assertNotIn(trigger, triggers)

    def test_vm_lifecycle_concurrency_is_keyed_per_commit_and_never_cancels(self):
        # A newer main push must not drop the pending run of an older commit (each candidate needs its own run).
        text = workflow_text('vm-lifecycle.yml')
        group = re.search(r'(?m)^concurrency:\n  group: (.+)$', text)
        self.assertIsNotNone(group, 'vm-lifecycle.yml has no top-level concurrency group')
        self.assertIn('${{ github.sha }}', group.group(1))
        self.assertRegex(text, r'(?m)^  cancel-in-progress: false$')

    def test_every_job_has_a_timeout_within_the_vm_limit(self):
        # Reusable-workflow callers have no timeout of their own; their called jobs carry one.
        for path in sorted(WORKFLOWS.glob('*.yml')):
            text = path.read_text(encoding='utf-8')
            jobs = workflow_jobs(text)
            self.assertTrue(jobs, f'no jobs parsed from {path.name}')
            for job in jobs:
                block = job_block(text, job)
                if is_reusable_call(block):
                    continue
                with self.subTest(workflow=path.name, job=job):
                    match = re.search(r'(?m)^    timeout-minutes: (\d+)$', block)
                    self.assertIsNotNone(match, 'job has no timeout-minutes')
                    # The vm job runs two scenarios; its limit is the GitHub-hosted maximum (360). The budget test in
                    # tests/test_vm_harness.py checks the summed worst case against it. Every other job stays at 150.
                    limit = 360 if (path.name, job) == ('vm-lifecycle.yml', 'vm') else 150
                    self.assertLessEqual(int(match.group(1)), limit)

    def test_vm_lifecycle_matrix_covers_all_four_distros(self):
        text = workflow_text('vm-lifecycle.yml')
        block = job_block(text, 'vm')
        self.assertIn('fail-fast: false', block)
        self.assertIn('fromJSON(needs.plan.outputs.matrix)', block)
        # The plan job's shell script is the one place the distro list is written out.
        plan_scripts = [body for body in run_bodies(job_block(text, 'plan') or '')]
        listed = re.findall(r'"((?:debian|ubuntu)-[0-9.]+)"', '\n'.join(plan_scripts))
        self.assertEqual(sorted(set(listed)), ['debian-12', 'debian-13', 'ubuntu-24.04', 'ubuntu-26.04'])

    def test_vm_lifecycle_plan_defaults_absent_distro_input_to_all(self):
        # Push and schedule runs have no inputs.distro; the plan job must map that to the full matrix.
        block = job_block(workflow_text('vm-lifecycle.yml'), 'plan')
        self.assertIn("DISTRO: ${{ inputs.distro || 'all' }}", block)

    def test_vm_lifecycle_jobs_match_release_policy_contract(self):
        text = workflow_text('vm-lifecycle.yml')
        self.assertIn('    name: vm (${{ matrix.distro }})', job_block(text, 'vm'))
        listed = re.findall(r'"((?:debian|ubuntu)-[0-9.]+)"', '\n'.join(run_bodies(job_block(text, 'plan') or '')))
        self.assertEqual({f'vm ({d})' for d in set(listed)}, set(release_policy.VM_JOBS))
        self.assertEqual(len(release_policy.VM_JOBS), len(set(release_policy.VM_JOBS)))
        self.assertTrue((WORKFLOWS / release_policy.VM_LIFECYCLE_WORKFLOW).is_file())

    def test_vm_lifecycle_run_step_passes_matrix_and_paths_through_env(self):
        block = job_block(workflow_text('vm-lifecycle.yml'), 'vm')
        # `vmtest.harness run` is the lifecycle step; `prepare-packages` is a separate, earlier host step.
        bodies = [b for b in run_bodies(block) if 'vmtest.harness run' in b]
        # One harness run per scenario (fresh, then upgrade); the budget test checks each scenario is present once.
        self.assertEqual(len(bodies), 2, 'one lifecycle harness step per scenario (fresh and upgrade)')
        for body in bodies:
            self.assertNotIn('${{', body)
        self.assertIn('DISTRO: ${{ matrix.distro }}', block)  # the matrix value reaches the run step via env

    def _vm_job_steps(self):
        vm = workflow_text('vm-lifecycle.yml').split('\n  vm:\n', 1)[1]
        return re.split(r'(?m)^  [A-Za-z0-9_-]+:\n', vm, maxsplit=1)[0]

    def test_vm_job_builds_gui_then_packages_then_runs_lifecycle(self):
        # Candidate archives embed the compiled GUI, and the lifecycle run consumes the packages: build, prepare, run.
        block = self._vm_job_steps()
        gui = block.find('npm run build')
        prep = block.find('vmtest.harness prepare-packages')
        run = block.find('vmtest.harness run')
        for name, index in (('npm run build', gui), ('prepare-packages', prep), ('vmtest.harness run', run)):
            self.assertGreaterEqual(index, 0, f'{name} missing from the vm job')
        self.assertLess(gui, prep)
        self.assertLess(prep, run)

    def test_vm_job_gui_build_uses_the_release_workflow_pin_and_commands(self):
        # The pin is whatever release.yml uses (Renovate moves it); the vm job must use that same single ref.
        release_refs = {ref for ref in USES.findall(workflow_text('release.yml')) if ref.startswith('jdx/mise-action@')}
        self.assertEqual(len(release_refs), 1, 'release.yml must pin exactly one jdx/mise-action ref')
        (pin,) = release_refs
        self.assertRegex(pin, SHA_PIN)
        block = self._vm_job_steps()
        vm_refs = {ref for ref in USES.findall(block) if ref.startswith('jdx/mise-action@')}
        self.assertEqual(vm_refs, {pin})
        self.assertIn('npm ci --no-audit --no-fund --ignore-scripts', block)
        # Both jobs build the GUI and need only Node: a default mise-action install would also install uv and
        # mypy from mise.toml. Pin that scope in each workflow's mise-action step.
        for name, job_text in (('release.yml', workflow_text('release.yml')), ('vm-lifecycle.yml', block)):
            with self.subTest(workflow=name):
                self.assertRegex(job_text, r'jdx/mise-action@[^\n]*\n\s+with:\n\s+install: true\n(?:\s+#[^\n]*\n)*\s+install_args: node\n')

    def test_vm_job_passes_the_packages_directory_to_the_run_step(self):
        block = self._vm_job_steps()
        self.assertIn('--packages "$PACKAGES"', block)
        self.assertIn('PACKAGES: ${{ runner.temp }}/vmtest-packages', block)

    def test_every_checkout_step_disables_persisted_credentials(self):
        found = 0
        for path in sorted(WORKFLOWS.glob('*.yml')) + sorted(WORKFLOWS.glob('*.yaml')):
            text = path.read_text(encoding='utf-8')
            for line_no, block in checkout_steps(text):
                found += 1
                with self.subTest(workflow=path.name, line=line_no):
                    self.assertTrue(disables_persisted_credentials(block),
                                    'actions/checkout step must set `with: persist-credentials: false`')
        self.assertGreater(found, 0, 'no actions/checkout steps found under .github/workflows (vacuous pass)')

    def test_checkout_credential_parser_reports_a_step_missing_the_setting(self):
        snippet = (
            'jobs:\n'                                   # 1
            '  a:\n'                                    # 2
            '    steps:\n'                              # 3
            '      - uses: actions/checkout@v7\n'       # 4  dash form, no with:
            '      - name: b\n'                         # 5
            '        uses: actions/checkout@v7\n'       # 6  name form, with: lacks the setting
            '        with:\n'                           # 7
            '          fetch-depth: 0\n'                # 8
            '      - name: c\n'                         # 9
            '        uses: actions/checkout@v7\n'       # 10 compliant; must not mask step 4
            '        with:\n'                           # 11
            '          persist-credentials: false\n'    # 12
            '      - name: d\n'                         # 13
            '        uses: actions/checkout@v7\n'       # 14 key outside with: is ignored by actions
            '        persist-credentials: false\n'      # 15
        )
        steps = checkout_steps(snippet)
        self.assertEqual([n for n, _ in steps], [4, 6, 10, 14])
        self.assertEqual([n for n, block in steps if not disables_persisted_credentials(block)], [4, 6, 14])
        self.assertEqual(checkout_steps('jobs: {}\n'), [])

    def test_vm_lifecycle_is_not_a_required_gate(self):
        # The VM suite never gates PR CI, and no release job depends on it as a workflow step or job.
        for name in ('required.yml', 'regression.yml'):
            with self.subTest(workflow=name):
                self.assertNotIn('vm-lifecycle', workflow_text(name))
        release = workflow_text('release.yml')
        self.assertNotRegex(release, r'(?m)^\s*(uses|needs):.*vm-lifecycle')

    def test_no_personal_paths_in_tracked_text(self):
        for path in tracked_like_files():
            text = read_text(path)
            if text is None:
                continue
            for match in PERSONAL_PATH.finditer(text):
                with self.subTest(path=relative(path), match=match.group(0)):
                    self.fail('personal path in repository text')

    def test_no_token_patterns_in_tracked_text(self):
        for path in tracked_like_files():
            text = read_text(path)
            if text is None:
                continue
            with self.subTest(path=relative(path)):
                self.assertIsNone(TOKEN.search(text), 'token-like string in repository text')

    def test_renovate_config_honours_golden_standard(self):
        config = json.loads((ROOT / 'renovate.json').read_text(encoding='utf-8'))
        extends = config.get('extends', [])
        self.assertIn('config:recommended', extends)
        self.assertIn('helpers:pinGitHubActionDigests', extends)  # SECURITY.md: SHA-pinned actions
        dashboard = config.get('dependencyDashboard')
        if isinstance(dashboard, dict):  # migrated object form {"enabled": true}
            dashboard = dashboard.get('enabled')
        self.assertIs(dashboard, True, 'dependency dashboard must be enabled')
        self.assertIsNot(config.get('automerge'), True, 'blanket automerge bypasses controller review')
        # Digest-pinned workflow images are maintained by a regex manager (Renovate syntax: /re/ and (?<name>)).
        managers = [m for m in config.get('customManagers', []) if m.get('datasourceTemplate') == 'docker']
        self.assertTrue(managers, 'no docker regex custom manager for workflow image digests')
        for manager in managers:
            self.assertEqual(manager.get('customType'), 'regex')
            self.assertTrue(any(re.search(p.strip('/'), '.github/workflows/regression.yml')
                                for p in manager['managerFilePatterns']))
            pattern = re.sub(r'\(\?<(?![=!])', '(?P<', manager['matchStrings'][0])
            found = {f'{dep}:{tag}' for name in ('regression.yml', 'release.yml')
                     for dep, tag, _digest in re.findall(pattern, workflow_text(name))}
            self.assertEqual(found, set(IMAGES))

    def test_renovate_disables_distro_tag_bumps_but_keeps_digests(self):
        # Each pinned distro tag is an owner support-matrix decision; only digests may be maintained.
        config = json.loads((ROOT / 'renovate.json').read_text(encoding='utf-8'))
        rules = [r for r in config.get('packageRules', [])
                 if 'custom.regex' in r.get('matchManagers', [])
                 and {'debian', 'ubuntu'} <= set(r.get('matchDepNames', []))]
        disabled = set()
        for rule in rules:
            if rule.get('enabled') is False:
                disabled |= set(rule.get('matchUpdateTypes', ['*']))  # no matchUpdateTypes = every type
        self.assertTrue({'major', 'minor'} <= disabled, 'distro tag major/minor updates must be disabled')
        self.assertFalse({'digest', '*'} & disabled, 'distro digest updates must stay enabled')

    def test_test_group_matrix_matches_the_defined_groups(self):
        # The CI matrix runs exactly the groups scripts/offline-tests.sh accepts, and nothing else.
        text = workflow_text('regression.yml')
        tests_block = job_block(text, 'tests')
        self.assertIsNotNone(tests_block, 'regression.yml has no tests job')
        self.assertIn('fail-fast: false', tests_block)
        self.assertIn('bash scripts/offline-tests.sh "$GROUP"', tests_block)
        matrix = re.search(r'(?m)^        group: \[([^\]]*)\]$', tests_block)
        self.assertIsNotNone(matrix, 'tests job has no group matrix')
        listed = [g.strip() for g in matrix.group(1).split(',')]
        self.assertEqual(sorted(listed), sorted([*test_groups.parse(ROOT), 'rest']))

    def test_test_groups_cover_every_test_module_exactly_once(self):
        # Every tests/test_*.py is in one group, so none is omitted or run twice (`rest` covers the unlisted).
        ids = [m for g in ('rest', *test_groups.parse(ROOT)) for m in test_groups.resolve(ROOT, g)]
        every = sorted(p.stem for p in (ROOT / 'tests').glob('test_*.py'))
        self.assertEqual(sorted(ids), every)

    def test_mise_pins_lint_tools_exactly_and_ci_runs_lint_syntax_and_test(self):
        mise = tomllib.loads((ROOT / 'mise.toml').read_text(encoding='utf-8'))
        for tool in ('ruff', 'shellcheck', 'actionlint', 'uv', 'pipx:mypy'):
            with self.subTest(tool=tool):
                self.assertRegex(mise['tools'][tool], r'^\d+\.\d+\.\d+$')
        self.assertTrue({'lint', 'syntax', 'typecheck', 'test', 'web', 'readme-images'} <= set(mise['tasks']['ci']['depends']))
        # The README screenshot check runs in the required checks job too, reusing the dist that `web` built there.
        checks_job = workflow_text('regression.yml')
        checks_job = checks_job[checks_job.index('\n  checks:'):]
        self.assertIn('npx playwright test', checks_job)
        self.assertLess(checks_job.index('run: mise run web'), checks_job.index('npx playwright test'))
        # Type checking (issue #153) is dev/CI only: its tools are pinned here, and the core invocation is driven by
        # mypy.ini, whose checked-file list and strictness must not drift silently.
        typecheck = mise['tasks']['typecheck']['run']
        self.assertEqual(typecheck[0], 'mypy')
        self.assertIn('python3 management.py web-env verify', typecheck)
        self.assertTrue(any(command.startswith('mypy --python-executable') and command.endswith('web_app.py')
                            for command in typecheck))
        mypy_ini = configparser.ConfigParser()
        mypy_ini.read(ROOT / 'mypy.ini', encoding='utf-8')
        # Exact comparison: every option of [mypy] and every section is compared, so a relaxing option (ignore_errors,
        # exclude, disable_error_code) or an extra per-module section fails here. Dropping a module from both the
        # files list and the strict header is not detected.
        config = {name: dict(mypy_ini[name]) for name in mypy_ini.sections()}
        core = config.pop('mypy')
        files = [name.strip().removesuffix('.py') for name in core.pop('files').split(',')]
        self.assertIn('storage', files)
        self.assertEqual(core, {'python_version': '3.11', 'follow_imports': 'silent', 'check_untyped_defs': 'True',
                                'warn_unused_ignores': 'True', 'warn_redundant_casts': 'True'})
        self.assertEqual(config, {'mypy-' + ','.join(files): {'disallow_untyped_defs': 'True'}})
        # The workflow's checks job must verify the web venv before the typecheck step needs it.
        text = workflow_text('regression.yml')
        checks = text[text.index('\n  checks:'):]
        self.assertIn('run: mise run typecheck', checks)
        self.assertIn('web-env verify', checks)
        self.assertLess(checks.index('web-env verify'), checks.index('run: mise run typecheck'))
        # ShellCheck must run before actionlint: actionlint skips its ShellCheck integration when shellcheck is absent.
        self.assertEqual([command.split()[0] for command in mise['tasks']['lint']['run']],
                         ['ruff', 'shellcheck', 'actionlint'])
        # npm ci alone accepts a stale nested install (Issue #190); npm ls --all must follow it so the web check fails.
        run = mise['tasks']['web']['run']
        self.assertIn('npm ls --all', run)
        self.assertEqual(run.index('npm ls --all'), run.index('npm ci --no-audit --no-fund') + 1)

    def test_every_tracked_sh_or_bash_file_is_a_shellcheck_argument(self):
        # Extensionless launchers count: a tracked file whose first line is a sh/bash shebang must be covered by the
        # lint task's ShellCheck arguments (globs expanded against ROOT), so a new entry point cannot be skipped.
        mise = tomllib.loads((ROOT / 'mise.toml').read_text(encoding='utf-8'))
        checked = set()
        for command in mise['tasks']['lint']['run']:
            words = shlex.split(command)
            if words[0] == 'shellcheck':
                for argument in words[1:]:
                    checked.update(relative(p) for p in ROOT.glob(argument))
        shebang = re.compile(r'#!\s*(\S*/)?(env\s+)?(ba)?sh\b')
        shell_files = set()
        for path in tracked_like_files():
            text = read_text(path)
            if text is not None and shebang.match(text.split('\n', 1)[0]):
                shell_files.add(relative(path))
        # Guard against a vacuous pass: the known entry points must be found and must be checked.
        self.assertTrue({'install.sh', 'managed-runtime-shell', 'scripts/check-syntax.sh'} <= shell_files)
        self.assertTrue({'install.sh', 'managed-runtime-shell', 'vmtest/guest/gh'} <= checked)
        self.assertEqual(sorted(shell_files - checked), [])


class SyntaxScriptTests(unittest.TestCase):
    """scripts/check-syntax.sh must not fail on a tracked file that was deleted from the working tree."""

    def test_deleted_but_indexed_python_file_is_skipped_not_fatal(self):
        import shutil
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / 'scripts').mkdir()
            shutil.copy(ROOT / 'scripts' / 'check-syntax.sh', repo / 'scripts' / 'check-syntax.sh')
            (repo / 'keep.py').write_text('X = 1\n', encoding='utf-8')
            (repo / 'gone.py').write_text('Y = 2\n', encoding='utf-8')
            # The script also checks shell and JSON files; give it valid ones so only the Python path runs.
            (repo / 'install.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
            (repo / 'renovate.json').write_text('{}\n', encoding='utf-8')
            (repo / 'config.example.json').write_text('{}\n', encoding='utf-8')
            (repo / 'vmtest').mkdir()
            (repo / 'vmtest' / 'images.json').write_text('{}\n', encoding='utf-8')
            (repo / 'vmtest' / 'baseline.json').write_text('{}\n', encoding='utf-8')
            (repo / 'vmtest' / 'guest').mkdir()
            for name in ('gh', 'opencode'):
                (repo / 'vmtest' / 'guest' / name).write_text('#!/usr/bin/env bash\n', encoding='utf-8')
            git = ['git', '-C', str(repo)]
            env = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.invalid',
                   'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.invalid'}
            subprocess.run([*git, 'init', '-q'], check=True, env=env)
            subprocess.run([*git, 'add', '.'], check=True, env=env)
            subprocess.run([*git, 'commit', '-q', '-m', 'init'], check=True, env=env)
            (repo / 'gone.py').unlink()  # still in the index, gone from the working tree
            proc = subprocess.run(['bash', 'scripts/check-syntax.sh'], cwd=repo,
                                  capture_output=True, text=True, env=env)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn('py_compile ok: keep.py', proc.stdout)
            self.assertNotIn('gone.py', proc.stdout)


class OfflineRunnerTests(unittest.TestCase):
    """The no-argument scripts/offline-tests.sh runs every group as a child and must fail when any group fails,
    crashes or runs no tests. Runs the real runner and test_groups.py in a temporary tree with one tiny module per
    group (the whole run is a few seconds, inside the same hermetic environment)."""

    def _tree(self, tmp, bodies):
        import shutil
        repo = Path(tmp)
        (repo / 'scripts').mkdir()
        for name in ('offline-tests.sh', 'test_groups.py', 'test-groups.txt'):
            shutil.copy(ROOT / 'scripts' / name, repo / 'scripts' / name)
        (repo / 'tests').mkdir()
        for module in test_groups.resolve(ROOT, 'rest') + [m for g in test_groups.parse(ROOT).values() for m in g]:
            body = bodies.get(module, 'import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        pass\n')
            (repo / 'tests' / f'{module}.py').write_text(body, encoding='utf-8')
        return repo

    GIT_ENV = {'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_AUTHOR_NAME': 'offline-test',
               'GIT_AUTHOR_EMAIL': 'offline-test@example.invalid', 'GIT_COMMITTER_NAME': 'offline-test',
               'GIT_COMMITTER_EMAIL': 'offline-test@example.invalid'}

    def _git(self, repo, *args):
        return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True, text=True,
                              env={**os.environ, **self.GIT_ENV}).stdout.strip()

    def _repo(self, tmp, bodies):
        """The fixture tree as a git repository with one commit: the agent gate reads its HEAD tree and status."""
        import shutil
        repo = self._tree(tmp, bodies)
        shutil.copy(ROOT / '.gitignore', repo / '.gitignore')  # the runs write __pycache__ here, as in the checkout
        self._git(repo, 'init', '-q')
        self._git(repo, 'add', '-A')
        self._git(repo, 'commit', '-q', '-m', 'fixture')
        return repo

    def _candidate(self, repo, name):
        """A new candidate commit in the fixture repository; returns its tree SHA."""
        (repo / 'candidate.txt').write_text(name, encoding='utf-8')
        self._git(repo, 'add', '-A')
        self._git(repo, 'commit', '-q', '-m', name)
        return self._git(repo, 'rev-parse', 'HEAD^{tree}')

    def _run(self, repo, args=(), *, session=False, tree=None):
        # Hermetic: an ambient OPENCODE_SESSION_ID or ORACLE_APPROVED_TREE never reaches the runner unless asked for.
        env = {k: v for k, v in os.environ.items() if k not in ('OPENCODE_SESSION_ID', 'ORACLE_APPROVED_TREE')}
        env['TEST_JOBS'] = '3'
        if session:
            env['OPENCODE_SESSION_ID'] = 'ses_offline_test'
        if tree is not None:
            env['ORACLE_APPROVED_TREE'] = tree
        return subprocess.run(['bash', 'scripts/offline-tests.sh', *args], cwd=repo, capture_output=True, text=True,
                              env=env, timeout=300)

    @staticmethod
    def _counting_module(path):
        """A settled-group module whose one test appends a line to `path` (outside the checkout) per run."""
        return ('import unittest\n\nclass Count(unittest.TestCase):\n    def test_count(self):\n'
                f'        with open({str(path)!r}, "a", encoding="utf-8") as f:\n            f.write("run\\n")\n')

    @staticmethod
    def _runs(path):
        return len(path.read_text(encoding='utf-8').splitlines()) if path.exists() else 0

    def _gated_tree(self, tmp, counter):
        return self._repo(tmp, {'test_e2e_memory_cli': self._counting_module(counter)})

    def test_agent_session_full_run_needs_the_approved_tree_the_issue_359_sequence(self):
        import tempfile
        # Three candidates are rejected without approval: each refused attempt is zero runs. The fourth is approved
        # and runs the full suite once.
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            counter = Path(outside) / 'runs.txt'
            repo = self._gated_tree(tmp, counter)
            for n in range(3):
                self._candidate(repo, f'rejected {n}')
                proc = self._run(repo, session=True)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn('refused in an agent session', proc.stderr)
                self.assertEqual(self._runs(counter), 0)
            approved = self._candidate(repo, 'approved')
            proc = self._run(repo, session=True, tree=approved)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(self._runs(counter), 1)

    def test_a_stale_approved_tree_after_a_changed_candidate_is_refused(self):
        import tempfile
        # CI failure correction: the approve named the first candidate; the fix commits a new tree, so that approval is
        # stale and the runner refuses until the new tree is approved.
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            counter = Path(outside) / 'runs.txt'
            repo = self._gated_tree(tmp, counter)
            approved = self._candidate(repo, 'approved candidate')
            self._candidate(repo, 'correction after CI failure')
            proc = self._run(repo, session=True, tree=approved)
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertEqual(self._runs(counter), 0)
            proc = self._run(repo, session=True, tree=self._git(repo, 'rev-parse', 'HEAD^{tree}'))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(self._runs(counter), 1)

    def test_a_dirty_checkout_is_refused_even_with_the_right_tree(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            counter = Path(outside) / 'runs.txt'
            repo = self._gated_tree(tmp, counter)
            (repo / 'scratch.txt').write_text('uncommitted\n', encoding='utf-8')
            proc = self._run(repo, session=True, tree=self._git(repo, 'rev-parse', 'HEAD^{tree}'))
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn('not clean', proc.stderr)
            self.assertEqual(self._runs(counter), 0)

    def test_a_group_run_in_an_agent_session_is_gated_and_ungated_outside_one(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            counter = Path(outside) / 'runs.txt'
            repo = self._gated_tree(tmp, counter)
            proc = self._run(repo, ['settled'], session=True)
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertEqual(self._runs(counter), 0)
            # No OPENCODE_SESSION_ID: no gate, even on a dirty checkout with no approval (CI and terminals).
            (repo / 'scratch.txt').write_text('uncommitted\n', encoding='utf-8')
            proc = self._run(repo, ['settled'])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(self._runs(counter), 1)

    def test_all_groups_passing_exit_zero_with_a_summary_row_per_group(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            proc = self._run(self._tree(tmp, {}))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn('offline suite: all', proc.stdout)
            for name in test_groups.parse(ROOT):
                self.assertRegex(proc.stdout, rf'(?m)^  {re.escape(name)}\s+\d+ tests\s+ok$')

    def test_a_failing_group_exits_non_zero_and_is_named_in_the_summary(self):
        import tempfile
        failing = 'import unittest\n\nclass T(unittest.TestCase):\n    def test_bad(self):\n        self.fail("x")\n'
        with tempfile.TemporaryDirectory() as tmp:
            proc = self._run(self._tree(tmp, {'test_e2e_memory_cli': failing}))
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertRegex(proc.stdout, r'(?m)^  settled\s+\d+ tests\s+FAILED \(exit \d+\)$')
            self.assertIn('group(s) failed', proc.stderr)

    def test_a_group_that_runs_no_tests_is_a_failure_not_a_pass(self):
        import tempfile
        # A module with no tests makes unittest exit 5 ("NO TESTS RAN"): the group must be reported as failed, and
        # the whole run must exit non-zero.
        empty = 'import unittest\n\nclass Nothing(unittest.TestCase):\n    pass\n'
        with tempfile.TemporaryDirectory() as tmp:
            proc = self._run(self._tree(tmp, {'test_e2e_settled_completion': empty, 'test_e2e_memory_cli': empty}))
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertRegex(proc.stdout, r'(?m)^  settled\s+0 tests\s+FAILED \(')
            self.assertIn('group(s) failed', proc.stderr)


class ReleaseFixtureContractTests(unittest.TestCase):
    """tests/fixtures/release_v1_0_0 must be the v1.0.0 updater, byte for byte (Issue #95 AC5, D6 item 12)."""
    FILES = ('lifecycle.py', 'release_artifacts.py', 'release_policy.py')

    def test_v1_0_0_updater_fixture_matches_the_tag(self):
        probe = subprocess.run(['git', '-C', str(ROOT), 'rev-parse', '--verify', '-q', 'v1.0.0^{commit}'],
                               capture_output=True, text=True)
        if probe.returncode != 0:
            self.skipTest('tag v1.0.0 is not available in this clone; the fixture cannot be verified')
        fixture = ROOT / 'tests' / 'fixtures' / 'release_v1_0_0'
        for name in self.FILES:
            proc = subprocess.run(['git', '-C', str(ROOT), 'show', f'v1.0.0:{name}'],
                                  capture_output=True, check=True)
            self.assertEqual((fixture / name).read_bytes(), proc.stdout, f'{name} differs from v1.0.0')


class StorageModuleContractTests(unittest.TestCase):
    """storage.py is the interface; its parts depend one way and leave the write transaction to Store (issue #160)."""
    SHARED = {'storage', 'storage_connection', 'storage_schema', 'storage_transaction', 'storage_import'}

    def setUp(self):
        self.trees = {p.stem: ast.parse(p.read_text(encoding='utf-8')) for p in ROOT.glob('storage*.py')}
        self.assertLess(self.SHARED, set(self.trees))
        self.domains = set(self.trees) - self.SHARED  # every other part is a domain, so a new one is covered too

    def imports(self, name):
        found = set()
        for node in ast.walk(self.trees[name]):
            if isinstance(node, ast.ImportFrom):
                found.add(node.module)
            elif isinstance(node, ast.Import):
                found.update(alias.name for alias in node.names)
        return found & set(self.trees)

    def test_parts_never_import_storage_and_domains_never_import_each_other(self):
        for name in set(self.trees) - {'storage'}:
            self.assertNotIn('storage', self.imports(name), name)
        for name in self.domains:
            self.assertEqual(self.imports(name), {'storage_connection'}, name)

    def test_domain_modules_never_control_a_transaction(self):
        for name in self.domains | {'storage_transaction', 'storage_import'}:
            for node in ast.walk(self.trees[name]):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertNotRegex(node.value, r'^\s*(BEGIN|COMMIT|ROLLBACK|SAVEPOINT)\b', name)
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr.startswith('execute')):  # SQL keywords are case-insensitive
                    for part in (c for arg in node.args for c in ast.walk(arg) if isinstance(c, ast.Constant)):
                        self.assertNotRegex(str(part.value), r'(?i)^\s*(BEGIN|COMMIT|END|ROLLBACK|SAVEPOINT)\b', name)
                if isinstance(node, ast.Attribute):
                    self.assertNotIn(node.attr, ('commit', 'rollback', 'executescript'), name)

    def test_no_domain_operation_shadows_another(self):
        for suffix in ('Reads', 'Writes'):
            owner = {}
            for name in self.domains:
                for cls in self.trees[name].body:
                    if isinstance(cls, ast.ClassDef) and cls.name.endswith(suffix):
                        for method in cls.body:
                            if isinstance(method, ast.FunctionDef):
                                self.assertNotIn(method.name, owner, f'{name} and {owner.get(method.name)}')
                                owner[method.name] = name
            self.assertTrue(owner)

    def test_a_release_ships_every_part_before_storage_py(self):
        """An interrupted copy must not leave a new storage.py beside missing parts."""
        shipped = list(release_artifacts.EXECUTABLE_PROGRAM_FILES)
        for name in set(self.trees) - {'storage'}:
            self.assertIn(f'{name}.py', shipped)
            self.assertLess(shipped.index(f'{name}.py'), shipped.index('storage.py'))


class GuardModuleContractTests(unittest.TestCase):
    """The wrapper's guard_*.py parts ship before it, and each one's guard imports are shipped before it (#159)."""

    def test_guard_modules_ship_before_the_wrapper_and_their_imports_come_first(self):
        shipped = list(release_artifacts.EXECUTABLE_PROGRAM_FILES)
        guards = {p.stem: p for p in ROOT.glob('guard_*.py')}
        self.assertTrue(guards)
        for name, path in guards.items():
            self.assertIn(f'{name}.py', shipped)
            self.assertLess(shipped.index(f'{name}.py'), shipped.index('opencode-project-safe.py'))
            imported = set()
            for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
                if isinstance(node, ast.Import):
                    imported.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    imported.add(node.module)  # `from guard_x import y` is an import of guard_x too
            for other in imported & set(guards):
                self.assertLess(shipped.index(f'{other}.py'), shipped.index(f'{name}.py'), name)


class LifecycleModuleContractTests(unittest.TestCase):
    """lifecycle.py is a facade over the lifecycle_*.py parts (#158): the parts ship first, import in order, and never
    import the facade back. Only lifecycle.py imports a part; no other production module does."""

    def test_no_part_imports_the_facade_and_parts_are_imported_only_at_module_level(self):
        parts = {p.stem: p for p in ROOT.glob('lifecycle_*.py')}
        self.assertTrue(parts)
        for name, path in parts.items():
            tree = ast.parse(path.read_text(encoding='utf-8'))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = {alias.name for alias in node.names}
                elif isinstance(node, ast.ImportFrom):
                    names = {node.module or ''}
                else:
                    continue
                self.assertNotIn('lifecycle', names, f'{name} imports the facade')
            # The eager imports are at module level. The lazy ones (state_copy, agent_roles,
            # management, memory, managed_runtime: each loads a module that imports lifecycle or is costly) are the only
            # nested imports allowed, and only by their exact module name.
            lazy_allowed = {'state_copy', 'agent_roles', 'management', 'memory', 'managed_runtime'}
            nested = [node for node in ast.walk(tree)
                      if isinstance(node, (ast.Import, ast.ImportFrom)) and node not in tree.body]
            for node in nested:
                modules = {alias.name.split('.')[0] for alias in node.names} if isinstance(node, ast.Import) else {node.module or ''}
                self.assertTrue(modules <= lazy_allowed,
                                f'{name}:{node.lineno} imports {sorted(modules)} inside a block; only the lazy imports are allowed')

    def test_facade_imports_every_part_at_module_level_and_no_part_lazily(self):
        parts = {p.stem for p in ROOT.glob('lifecycle_*.py')}
        tree = ast.parse((ROOT / 'lifecycle.py').read_text(encoding='utf-8'))
        eager = {node.names[0].name for node in tree.body
                 if isinstance(node, ast.Import) and node.names[0].name.startswith('lifecycle_')}
        self.assertEqual(eager, parts, 'lifecycle.py must import every part at module level, and only the parts')
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)) and node not in tree.body:
                modules = {alias.name for alias in node.names} if isinstance(node, ast.Import) else {node.module or ''}
                self.assertFalse(any(m.startswith('lifecycle_') for m in modules),
                                 f'lifecycle.py:{node.lineno} imports a part inside a block')

    def test_parts_never_use_from_import_between_parts(self):
        for path in ROOT.glob('lifecycle_*.py'):
            for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
                if isinstance(node, ast.ImportFrom) and (node.module or '').startswith('lifecycle_'):
                    self.fail(f'{path.name}:{node.lineno} uses from {node.module} import ...; parts are module-qualified')

    def test_no_production_module_outside_the_family_imports_a_part(self):
        # Root *.py only (hyphenated files included). Tests live under tests/ and are exempt.
        for path in ROOT.glob('*.py'):
            if path.name == 'lifecycle.py' or path.name.startswith('lifecycle_'):
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
                if isinstance(node, ast.Import):
                    names = {alias.name for alias in node.names}
                elif isinstance(node, ast.ImportFrom):
                    names = {node.module or ''}
                else:
                    continue
                self.assertFalse(any(n.startswith('lifecycle_') for n in names),
                                 f'{path.name}:{node.lineno} imports a lifecycle part; only lifecycle.py may')

    def test_parts_ship_before_the_facade_and_onboarding_and_each_part_imports_ship_first(self):
        shipped = list(release_artifacts.EXECUTABLE_PROGRAM_FILES)
        parts = {p.stem: p for p in ROOT.glob('lifecycle_*.py')}
        self.assertTrue(parts)
        for name, path in parts.items():
            self.assertIn(f'{name}.py', shipped)
            self.assertLess(shipped.index(f'{name}.py'), shipped.index('lifecycle.py'))
            self.assertLess(shipped.index(f'{name}.py'), shipped.index('onboarding.py'))
            imported = set()
            for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
                if isinstance(node, ast.Import):
                    imported.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    imported.add(node.module)
            for other in imported & set(parts):
                self.assertLess(shipped.index(f'{other}.py'), shipped.index(f'{name}.py'), name)


class ControllerModuleContractTests(unittest.TestCase):
    """autonomy-controller.py is the entry point over the controller_*.py parts (#157): the parts ship first, in import
    order, and never import the entry point back. Names are always reached through the owning module."""
    ENTRY = 'autonomy-controller.py'

    def setUp(self):
        self.parts = {p.stem: ast.parse(p.read_text(encoding='utf-8')) for p in ROOT.glob('controller_*.py')}
        self.entry = ast.parse((ROOT / self.ENTRY).read_text(encoding='utf-8'))
        self.assertTrue(self.parts)

    @staticmethod
    def imported(node):
        if isinstance(node, ast.Import):
            return {alias.name for alias in node.names}
        return {node.module or ''} if isinstance(node, ast.ImportFrom) else set()

    def test_no_part_loads_the_entry_point(self):
        for name, tree in self.parts.items():
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute):
                    self.assertNotEqual(node.attr, 'spec_from_file_location', f'{name}:{node.lineno} loads a file by path')
                self.assertNotIn('importlib.util', self.imported(node), name)
                if isinstance(node, ast.Call):  # import_module('autonomy-controller'), runpy.run_path(ROOT / '...'), ...
                    loaded = {c.value for arg in (*node.args, *(k.value for k in node.keywords)) for c in ast.walk(arg)
                              if isinstance(c, ast.Constant)}
                    self.assertFalse(loaded & {self.ENTRY, 'autonomy-controller'},
                                     f'{name}:{node.lineno} names the entry point in a call')

    def test_parts_are_imported_whole_and_only_at_module_level(self):
        for name, tree in {**self.parts, 'entry point': self.entry}.items():
            for node in ast.walk(tree):
                if self.imported(node) & set(self.parts):
                    self.assertIsInstance(node, ast.Import, f'{name}:{node.lineno} uses from-import on a part')
                    self.assertIn(node, tree.body, f'{name}:{node.lineno} imports a part inside a block')

    def test_loading_the_entry_point_loads_every_part(self):
        # Eager: a part first imported after an update would come from the new release into the old process.
        # Only module-level imports count, followed from the entry point through the parts.
        eager, queue = set(), [self.entry]
        while queue:
            found = set().union(*(self.imported(node) for node in queue.pop().body)) & set(self.parts) - eager
            eager |= found
            queue += [self.parts[name] for name in found]
        self.assertEqual(set(self.parts) - eager, set())

    def test_parts_ship_in_import_order_and_before_the_entry_point(self):
        # Every import ships earlier than its importer, so the graph between the parts has no cycle.
        shipped = list(release_artifacts.EXECUTABLE_PROGRAM_FILES)
        for name, tree in self.parts.items():
            self.assertIn(f'{name}.py', shipped)
            self.assertLess(shipped.index(f'{name}.py'), shipped.index(self.ENTRY))
            for other in set().union(*(self.imported(node) for node in ast.walk(tree))):
                if f'{other}.py' in shipped:
                    self.assertLess(shipped.index(f'{other}.py'), shipped.index(f'{name}.py'), name)

    def test_no_test_patches_a_moved_name_on_the_entry_point(self):
        # The controller calls the owning module, so such a patch would change nothing. onboarding.py does call through
        # the entry point (`o.c`), and so does lifecycle_release.controller(); those handles are not listed here.
        # Handles are matched by name, so a test that loads the entry point must call it one of these.
        def names(tree, reexports):
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                    yield node.name
                elif isinstance(node, ast.Assign) and (reexports or not (
                        isinstance(node.value, ast.Attribute) and ast.unparse(node.value.value) in self.parts)):
                    yield from (t.id for t in node.targets if isinstance(t, ast.Name))
        moved = {name for tree in self.parts.values() for name in names(tree, True)} - set(names(self.entry, False))
        handles = {'m', 'mod', 'ctl', 'controller'}
        self.assertLessEqual({'gh_json', 'issue_state', 'ProjectWorker'}, moved)
        self.assertNotIn('INSTALL_ROOT', moved)
        for path in (ROOT / 'tests').glob('*.py'):
            for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
                # patch.object(m, 'x'), a helper such as self.p(m, 'x'), setattr, or a (m, 'x', ...) table row.
                items = node.args if isinstance(node, ast.Call) else node.elts if isinstance(node, ast.Tuple) else []
                if (len(items) > 1 and isinstance(items[1], ast.Constant) and items[1].value in moved
                        and ast.unparse(items[0]).split('.')[-1] in handles):
                    self.fail(f'{path.name}:{node.lineno} patches {items[1].value} on the entry point; patch its part')
                if (isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store) and node.attr in moved
                        and ast.unparse(node.value).split('.')[-1] in handles):
                    self.fail(f'{path.name}:{node.lineno} assigns {node.attr} on the entry point; assign it on its part')


class V1_1_1FixtureContractTests(unittest.TestCase):
    """tests/fixtures/release_v1_1_1 must be the v1.1.1 updater, byte for byte (#127 slice 1, old-updater evidence)."""
    FILES = ('lifecycle.py', 'release_artifacts.py', 'release_policy.py', 'storage.py', 'ai_quota.py', 'github_api.py')

    def test_v1_1_1_updater_fixture_matches_the_tag(self):
        probe = subprocess.run(['git', '-C', str(ROOT), 'rev-parse', '--verify', '-q', 'v1.1.1^{commit}'],
                               capture_output=True, text=True)
        if probe.returncode != 0:
            self.skipTest('tag v1.1.1 is not available in this clone; the fixture cannot be verified')
        fixture = ROOT / 'tests' / 'fixtures' / 'release_v1_1_1'
        for name in self.FILES:
            proc = subprocess.run(['git', '-C', str(ROOT), 'show', f'v1.1.1:{name}'],
                                  capture_output=True, check=True)
            self.assertEqual((fixture / name).read_bytes(), proc.stdout, f'{name} differs from v1.1.1')


class V2_0_1FixtureContractTests(unittest.TestCase):
    """tests/fixtures/release_v2_0_1 must be the v2.0.1 updater, byte for byte (#346 correction E).

    The fixture holds exactly the v2.0.1 modules the compat ops import (see its README). The list is explicit, so a
    module that an op starts to need fails here until it is added with its tag bytes.
    """
    FILES = ('github_api.py', 'lifecycle_base.py', 'lifecycle_program.py', 'lifecycle_release.py',
             'release_artifacts.py', 'release_policy.py', 'storage.py', 'storage_connection.py',
             'storage_executions.py', 'storage_import.py', 'storage_models.py', 'storage_projects.py',
             'storage_quota.py', 'storage_releases.py', 'storage_schema.py', 'storage_tasks.py',
             'storage_transaction.py')

    def test_v2_0_1_updater_fixture_matches_the_tag(self):
        probe = subprocess.run(['git', '-C', str(ROOT), 'rev-parse', '--verify', '-q', 'v2.0.1^{commit}'],
                               capture_output=True, text=True)
        if probe.returncode != 0:
            self.skipTest('tag v2.0.1 is not available in this clone; the fixture cannot be verified')
        fixture = ROOT / 'tests' / 'fixtures' / 'release_v2_0_1'
        self.assertEqual(sorted(p.name for p in fixture.glob('*.py')), sorted(self.FILES))
        for name in self.FILES:
            proc = subprocess.run(['git', '-C', str(ROOT), 'show', f'v2.0.1:{name}'], capture_output=True, check=True)
            self.assertEqual((fixture / name).read_bytes(), proc.stdout, f'{name} differs from v2.0.1')


if __name__ == '__main__':
    unittest.main()
