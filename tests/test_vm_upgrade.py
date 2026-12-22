"""Offline tests for the upgrade scenario (vmtest/scenario_upgrade.py, #127).

Nothing here starts qemu, opens SSH or touches the network. The real step functions run against a scripted fake SSH
whose answers are keyed by the guest command. Waits are patched to return at once, so no real time passes.
"""
from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vmtest import baseline, harness, runner, scenario_upgrade as up
from vmtest.runner import ScenarioAbort

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_BASE = {
    '/home/tester/.opencode/bin/opencode': {'type': 'file', 'mode': '755', 'sha256': 'a' * 64},
    '/home/tester/.config/opencode/oh-my-opencode-slim.json': {'type': 'file', 'mode': '600', 'sha256': 'b' * 64},
    '/home/tester/.config/opencode': {'type': 'dir', 'mode': '755'},
    '/home/tester/.local/share/opencode': {'type': 'absent'},
}


class _Scripted:
    """A fake ssh: the first matching (substring, rc, stdout) rule answers a call; every call is recorded."""

    def __init__(self, rules=(), default=(0, b'')):
        self.rules = list(rules)
        self.default = default
        self.calls: list[dict] = []
        self.port = 2222

    def run(self, user, remote, *, timeout, check=True, stdin=None):
        text = remote if isinstance(remote, str) else ' '.join(remote)
        self.calls.append({'user': user, 'argv': list(remote) if isinstance(remote, list) else [remote],
                           'stdin': stdin, 'timeout': timeout})
        rc, out = self.default
        for needle, rule_rc, rule_out in self.rules:
            if needle in text:
                rc, out = rule_rc, rule_out
                break
        return subprocess.CompletedProcess(remote, rc, stdout=out, stderr=b'ssh: scripted')

    def wait(self, user, *, timeout, interval=5.0):
        return None


def _ctx(ssh, artifacts: Path) -> runner.Context:
    ctx = runner.Context(distro='debian-13', repo_root=ROOT, artifacts=artifacts, ssh=ssh)
    ctx.data.update({'tester_uid': 1000, 'wait_factor': 1, 'boot_timeout': 900})
    return ctx


class _Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='vmtest-upgrade-')
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        patcher = mock.patch.object(up.time, 'sleep', lambda _s: None)
        patcher.start()
        self.addCleanup(patcher.stop)


class RegistrationTests(_Base):
    def test_upgrade_is_registered_and_every_step_is_named_with_its_letter(self):
        self.assertIn('upgrade', harness.SCENARIOS)
        names = [s.name for s in harness.steps('upgrade')]
        self.assertEqual(names[0], 'boot: SSH as vmadmin with pinned host key')
        letters = [n.split()[0] for n in names[2:]]
        self.assertEqual(letters, ['a', 'b1', 'b2', 'b3', 'b4', 'c', 'd', 'e', 'f', 'g', 'j'])

    def test_order_is_boot_stage_preconditions_then_the_upgrade_path(self):
        names = [s.name for s in harness.steps('upgrade')]
        self.assertEqual(names[1], 'stage packaged v2.0.0 release archive for tester')
        self.assertLess(names.index('b1 stage and verify the v1.1.1 baseline archive'),
                        names.index('b3 pre-seed Engram v3.7.2 generation through v1.1.1 memory.py'))
        self.assertLess(names.index('b4 full v1.1.1 install.sh and controller ready'),
                        names.index('c seed memory record through the installed v1.1.1 grant and record'))
        self.assertLess(names.index('c seed memory record through the installed v1.1.1 grant and record'),
                        names.index('d update to v2.0.0 with onboarding.py update, settled wait'))
        self.assertLess(names.index('g rollback to v1.1.1 with --restore-state'),
                        names.index('j collect logs'))

    def test_only_the_final_step_is_a_collect_step(self):
        steps = harness.steps('upgrade')
        self.assertEqual(sum(1 for s in steps if s.collect), 1)
        self.assertTrue(steps[-1].collect)

    def test_the_fresh_scenario_still_has_its_own_steps_and_no_upgrade_steps(self):
        fresh = [s.name for s in harness.steps('fresh')]
        self.assertFalse(any(n.startswith('b1 stage') for n in fresh))
        self.assertNotIn(up.step_post_update_checks.__name__, fresh)

    def test_upgrade_does_not_reuse_the_fresh_only_personal_check(self):
        # Checks code, not prose: the module may explain the decision in its docstring.
        source = (ROOT / 'vmtest' / 'scenario_upgrade.py').read_text(encoding='utf-8')
        self.assertNotRegex(source, r'import[^\n]*_no_personal_setup')
        self.assertNotRegex(source, r'(?<![\w])_no_personal_setup\(')


class ManifestDiffTests(_Base):
    def test_identical_trees_have_no_difference(self):
        self.assertEqual(up.manifest_diff(MANIFEST_BASE, copy.deepcopy(MANIFEST_BASE)), [])

    def test_changed_mode_is_reported(self):
        after = copy.deepcopy(MANIFEST_BASE)
        after['/home/tester/.opencode/bin/opencode']['mode'] = '700'
        problems = up.manifest_diff(MANIFEST_BASE, after)
        self.assertEqual(len(problems), 1)
        self.assertIn('changed mode', problems[0])

    def test_changed_content_is_reported(self):
        after = copy.deepcopy(MANIFEST_BASE)
        after['/home/tester/.config/opencode/oh-my-opencode-slim.json']['sha256'] = 'c' * 64
        problems = up.manifest_diff(MANIFEST_BASE, after)
        self.assertEqual(len(problems), 1)
        self.assertIn('changed sha256', problems[0])

    def test_added_and_removed_files_are_reported(self):
        after = copy.deepcopy(MANIFEST_BASE)
        del after['/home/tester/.config/opencode']
        after['/home/tester/.config/opencode/extra.json'] = {'type': 'file', 'mode': '600', 'sha256': 'd' * 64}
        problems = up.manifest_diff(MANIFEST_BASE, after)
        self.assertTrue(any(p.startswith('removed: /home/tester/.config/opencode') for p in problems))
        self.assertTrue(any(p.startswith('added: /home/tester/.config/opencode/extra.json') for p in problems))

    def test_data_dir_appearing_is_a_difference(self):
        after = copy.deepcopy(MANIFEST_BASE)
        after['/home/tester/.local/share/opencode'] = {'type': 'dir', 'mode': '700'}
        self.assertTrue(up.manifest_diff(MANIFEST_BASE, after))

    def test_parse_refuses_a_malformed_line(self):
        with self.assertRaises(ScenarioAbort):
            up.parse_manifest('X\tpath\t600\tdigest\n')
        with self.assertRaises(ScenarioAbort):
            up.parse_manifest('F\tpath\t600\tnot-a-digest\n')

    def test_parse_reads_files_links_dirs_and_absence(self):
        text = '\n'.join([
            'F\t/x/a\t600\t' + 'a' * 64,
            'L\t/x/b\t777\t/x/a',
            'D\t/x\t700\t-',
            'A\t/x/missing\t-\t-',
        ])
        doc = up.parse_manifest(text)
        self.assertEqual(doc['/x/a'], {'type': 'file', 'mode': '600', 'sha256': 'a' * 64})
        self.assertEqual(doc['/x/b'], {'type': 'link', 'mode': '777', 'target': '/x/a'})
        self.assertEqual(doc['/x/missing'], {'type': 'absent'})


class PersonalCheckStepTests(_Base):
    def test_identical_manifest_passes_and_changed_one_is_refused(self):
        manifest_text = '\n'.join(
            f'{"A" if v["type"] == "absent" else ("D" if v["type"] == "dir" else "F")}\t{p}\t'
            f'{v.get("mode", "-")}\t{v.get("sha256", "-")}' for p, v in MANIFEST_BASE.items())
        # The fake answers on a needle that only the manifest script contains (its body, not its name, is sent).
        ssh = _Scripted([('import hashlib', 0, manifest_text.encode())])
        ctx = _ctx(ssh, self.dir)
        up.require_personal_identical(ctx, MANIFEST_BASE, 'by the test')  # no raise
        ssh2 = _Scripted([('import hashlib', 0, manifest_text.replace('600', '640', 1).encode())])
        with self.assertRaisesRegex(ScenarioAbort, 'personal OpenCode trees changed'):
            up.require_personal_identical(_ctx(ssh2, self.dir), MANIFEST_BASE, 'by the test')

    def test_manifest_is_read_as_tester_with_the_roots_as_argv(self):
        ssh = _Scripted([('import hashlib', 0, b'')])
        up.personal_manifest(_ctx(ssh, self.dir))
        call = ssh.calls[0]
        self.assertEqual(call['user'], 'tester')
        self.assertIn(up.PERSONAL_ABSENT, call['argv'])
        self.assertIsNone(call['stdin'])


class BaselineStageTests(_Base):
    def _ctx_with_archive(self, payload: bytes, digest: str, ssh):
        archive = self.dir / 'autocontroller-v1.1.1.tar.gz'
        archive.write_bytes(payload)
        ctx = _ctx(ssh, self.dir)
        ctx.repo_root = ROOT
        ctx.data['packages'] = {'baseline': {'tag': 'v1.1.1', 'commit': 'a' * 40, 'archive': str(archive),
                                             'digest': digest, 'algorithm': 'sha256'}}
        return ctx

    def test_digest_mismatch_in_the_guest_refuses_before_extraction(self):
        payload = b'published baseline bytes'
        digest = hashlib.sha256(payload).hexdigest()
        ssh = _Scripted([('sha256sum', 0, ('0' * 64 + '  file\n').encode())])
        ctx = self._ctx_with_archive(payload, digest, ssh)
        with self.assertRaisesRegex(ScenarioAbort, 'does not match the pinned digest'):
            up.step_stage_baseline(ctx)
        self.assertFalse(any(c['argv'][:2] == ['tar', '-xzf'] or 'tar -xzf' in ' '.join(c['argv'])
                             for c in ssh.calls), 'extraction ran after a digest mismatch')

    def test_host_copy_with_a_wrong_digest_is_refused_before_any_guest_call(self):
        payload = b'published baseline bytes'
        ssh = _Scripted()
        ctx = self._ctx_with_archive(payload, 'f' * 64, ssh)
        with self.assertRaisesRegex(ScenarioAbort, 'recorded digest'):
            up.step_stage_baseline(ctx)
        self.assertEqual(ssh.calls, [])

    def test_matching_digest_is_extracted_as_tester_from_the_baseline_archive(self):
        payload = b'published baseline bytes'
        digest = hashlib.sha256(payload).hexdigest()
        ssh = _Scripted([('sha256sum', 0, (digest + '  file\n').encode()),
                         ('test -f', 0, b'')])
        ctx = self._ctx_with_archive(payload, digest, ssh)
        up.step_stage_baseline(ctx)
        self.assertTrue(any('tar -xzf' in ' '.join(c['argv']) and c['user'] == 'tester' for c in ssh.calls))


class UpgradeCommandLineTests(_Base):
    def _run_update(self, rc=0):
        ssh = _Scripted([('onboarding.py update', rc, b'')])
        ctx = _ctx(ssh, self.dir)
        return ssh, ctx

    def test_update_command_is_the_exact_documented_argv_from_the_candidate_directory(self):
        ssh, ctx = self._run_update()
        # The settled wait is patched out: this test checks only the update command line.
        with mock.patch.object(up, '_wait', lambda *a, **k: None), \
                mock.patch.object(up, 'roles_settled', lambda c: True), \
                mock.patch.object(up, 'main_pids', lambda c: {'a': 1}), \
                mock.patch.object(up, '_ready', lambda c: True), \
                mock.patch.object(up, '_unit_state_strict', lambda c, u: 'active'):
            up.step_update_to_v2(ctx)
        update = [c for c in ssh.calls if 'onboarding.py update' in ' '.join(c['argv'])]
        self.assertEqual(len(update), 1)
        self.assertEqual(update[0]['argv'][-1],
                         f'cd {up.CANDIDATE_RELEASE_DIR} && python3 onboarding.py update --install-root {up.INSTALL} --yes')
        self.assertNotIn('--record', ' '.join(update[0]['argv']))

    def test_rollback_command_is_exactly_rollback_yes_restore_state(self):
        ssh = _Scripted([('rollback --yes', 0, b'')])
        ctx = _ctx(ssh, self.dir)
        ctx.data['config_digest_before'] = up._sha(b'')
        ctx.data['personal_before'] = {}
        ctx.data['memory_topic_key'] = 'k' * 64
        with mock.patch.object(up, '_wait', lambda *a, **k: None), \
                mock.patch.object(up, 'installed_version', lambda c: {'tag': 'v1.1.1', 'commit': 'a' * 40}), \
                mock.patch.object(up, 'sudo_out', lambda c, argv, timeout=120: ''), \
                mock.patch.object(up, 'memory_readable', lambda c, k: True), \
                mock.patch.object(up, '_assert_retired_units_gone', lambda c: None), \
                mock.patch.object(up, '_unit_state_strict', lambda c, u: 'active'), \
                mock.patch.object(up, 'require_personal_identical', lambda *a, **k: None):
            ctx.data['packages'] = {'baseline': {'commit': 'a' * 40}}
            with self.assertRaises(ScenarioAbort):
                up.step_rollback_v1_1_1(ctx)  # the empty config digest no longer matches: proves the check runs
        rb = [c for c in ssh.calls if 'rollback --yes' in ' '.join(c['argv'])]
        self.assertEqual(len(rb), 1)
        self.assertEqual(rb[0]['argv'][-1], f"{up.GUEST_HOME}/.local/bin/autocontroller rollback --yes --restore-state")


class RolesAndUnitsTests(_Base):
    ROLES_OK = (b'orchestrator: openai/gpt-example-1 variant=high\n'
                b'fixer: anthropic/claude-example-2\n'
                b'explorer: (runtime default)\n')

    def test_roles_settled_only_when_every_seeded_role_and_the_unseeded_default_match(self):
        ctx = _ctx(_Scripted([('roles list', 0, self.ROLES_OK)]), self.dir)
        self.assertTrue(up.roles_settled(ctx))

    def test_partial_import_is_not_settled(self):
        partial = (b'orchestrator: openai/gpt-example-1 variant=high\n'
                   b'fixer: (runtime default)\n'
                   b'explorer: (runtime default)\n')
        self.assertFalse(up.roles_settled(_ctx(_Scripted([('roles list', 0, partial)]), self.dir)))

    def test_missing_variant_is_not_settled(self):
        no_variant = self.ROLES_OK.replace(b' variant=high', b'')
        self.assertFalse(up.roles_settled(_ctx(_Scripted([('roles list', 0, no_variant)]), self.dir)))

    def test_empty_roles_output_is_not_settled(self):
        self.assertFalse(up.roles_settled(_ctx(_Scripted([('roles list', 0, b'')]), self.dir)))

    def test_settled_wait_is_one_bounded_predicate_over_roles_units_and_readiness(self):
        # The settled predicate must include roles, both units and _ready: a partial state never passes it.
        ssh = _Scripted([('update --install-root', 0, b'')])
        ctx = _ctx(ssh, self.dir)
        captured = {}

        def fake_wait(c, predicate, seconds, what):
            captured['what'] = what
            captured['predicate'] = predicate
            return None

        with mock.patch.object(up, '_wait', fake_wait), \
                mock.patch.object(up, 'roles_settled', lambda c: False), \
                mock.patch.object(up, '_unit_state_strict', lambda c, u: 'active'), \
                mock.patch.object(up, '_ready', lambda c: True), \
                mock.patch.object(up, 'main_pids', lambda c: {'a': 1}):
            up.step_update_to_v2(ctx)  # the fake wait does not evaluate the predicate; the step then samples PIDs
        self.assertIn('roles', captured.get('what', ''))
        self.assertFalse(captured['predicate']())  # roles not settled: the predicate is false

    def test_retired_units_refuse_a_failed_or_empty_read(self):
        cases = (
            ('failed read', [('LoadState', 255, b'')]),
            ('empty read', [('LoadState', 0, b'\n')]),
        )
        for label, rules in cases:
            with self.subTest(case=label), self.assertRaisesRegex(ScenarioAbort, 'could not read LoadState'):
                up._assert_retired_units_gone(_ctx(_Scripted(rules), self.dir))

    def test_loaded_unit_is_refused_as_not_not_found(self):
        ssh = _Scripted([('LoadState', 0, b'loaded\n')])
        with self.assertRaisesRegex(ScenarioAbort, 'expected not-found'):
            up._assert_retired_units_gone(_ctx(ssh, self.dir))

    def test_dangling_unit_link_is_refused_even_when_loadstate_is_not_found(self):
        ssh = _Scripted([('LoadState', 0, b'not-found\n'), ('ActiveState', 0, b'inactive\n'),
                         ('test -L', 0, b'yes\n')])
        with self.assertRaisesRegex(ScenarioAbort, 'still present after the rollback'):
            up._assert_retired_units_gone(_ctx(ssh, self.dir))

    def test_absent_links_and_not_found_pass(self):
        ssh = _Scripted([('LoadState', 0, b'not-found\n'), ('ActiveState', 0, b'inactive\n'),
                         ('test -L', 0, b'no\n')])
        up._assert_retired_units_gone(_ctx(ssh, self.dir))


class EngramVersionTests(_Base):
    def test_installed_lock_pin_is_read_not_a_literal(self):
        lock = {'components': {'engram': {'tag': 'v9.9.9'}}}
        ssh = _Scripted([('runtime.lock.json', 0, json.dumps(lock).encode())])
        self.assertEqual(up._installed_engram_tag(_ctx(ssh, self.dir)), 'v9.9.9')

    def test_no_engram_tag_in_the_lock_is_refused(self):
        ssh = _Scripted([('runtime.lock.json', 0, b'{}')])
        with self.assertRaisesRegex(ScenarioAbort, 'no Engram tag'):
            up._installed_engram_tag(_ctx(ssh, self.dir))

    def test_scenario_does_not_hard_code_the_v2_pin(self):
        source = (ROOT / 'vmtest' / 'scenario_upgrade.py').read_text(encoding='utf-8')
        self.assertNotIn('"v3.9.0"', source)
        self.assertNotIn("'v3.9.0'", source)


class SeedScriptTests(_Base):
    def test_seed_engram_receives_its_script_on_stdin_and_pins_in_argv_only_as_literals(self):
        ssh = _Scripted([('python3 -', 0, json.dumps({'generation': 'gen-0123456789abcdef',
                                                        'version': 'v3.7.2'}).encode())])
        ctx = _ctx(ssh, self.dir)
        ctx.data['packages'] = {}
        # The stub active.json read must match the seeded generation.
        with mock.patch.object(up, 'sudo_out', lambda c, argv, timeout=120: json.dumps(
                {'generation': 'gen-0123456789abcdef', 'version': 'v3.7.2'})):
            up.step_preseed_engram(ctx)
        call = [c for c in ssh.calls if 'python3 -' in ' '.join(c['argv'])][0]
        self.assertIsNotNone(call['stdin'])
        self.assertIn(b'def fail', call['stdin'])  # the real seed script, not an empty stream
        joined = ' '.join(call['argv'])
        self.assertNotIn('token', joined.lower())
        self.assertNotIn('password', joined.lower())

    def test_seed_memory_receives_its_script_on_stdin_and_no_token_in_argv(self):
        ssh = _Scripted([('import sqlite3', 0, b'0\n'),
                         ('python3 -', 0, json.dumps({'id': 7, 'status': 'candidate',
                                                       'topic_key': 'a' * 64}).encode())])
        ctx = _ctx(ssh, self.dir)
        with mock.patch.object(up, 'memory_readable', lambda c, k: True), \
                mock.patch.object(up, '_marker_exists_guest', lambda c: False), \
                mock.patch.object(up, '_config_digest', lambda c: 'd' * 64), \
                mock.patch.object(up, 'personal_manifest', lambda c: {up.PERSONAL_ABSENT: {'type': 'absent'}}):
            up.step_seed_memory(ctx)
        call = [c for c in ssh.calls if 'python3 -' in ' '.join(c['argv'])][0]
        self.assertIn(b'def main', call['stdin'])
        self.assertNotIn('token', ' '.join(call['argv']).lower())


class RetiredUnitLinkTests(_Base):
    def test_dangling_unit_link_is_refused_even_when_loadstate_is_not_found(self):
        # not-found, inactive, but a dangling unit link is still present: the link check must refuse it.
        ssh = _Scripted([('LoadState', 0, b'not-found\n'), ('ActiveState', 0, b'inactive\n'),
                         ('test -L', 0, b'yes\n')])
        with self.assertRaisesRegex(ScenarioAbort, 'still present after the rollback'):
            up._assert_retired_units_gone(_ctx(ssh, self.dir))

    def test_absent_links_and_not_found_pass(self):
        ssh = _Scripted([('LoadState', 0, b'not-found\n'), ('ActiveState', 0, b'inactive\n'),
                         ('test -L', 0, b'no\n')])
        up._assert_retired_units_gone(_ctx(ssh, self.dir))

class EngramPinComparisonTests(_Base):
    """The comparison is driven directly: the installed lock tag and the active version are the only inputs."""

    def _run(self, lock_tag, active_version):
        ctx = _ctx(_Scripted(), self.dir)
        active = json.dumps({'generation': 'gen-0123456789abcdef', 'version': active_version})
        with mock.patch.object(up, '_installed_engram_tag', lambda c: lock_tag), \
                mock.patch.object(up, 'sudo_out', lambda c, argv, timeout=120: active):
            return up._assert_engram_pin(ctx)

    def test_matching_active_version_and_installed_lock_pass(self):
        self.assertEqual(self._run('v9.9.9', 'v9.9.9')['version'], 'v9.9.9')

    def test_active_version_differing_from_the_installed_lock_is_refused(self):
        # The active version is the baseline literal (v3.7.2) and the installed lock says otherwise: only a comparison
        # with the installed lock refuses it. A comparison with the literal would pass.
        with self.assertRaisesRegex(ScenarioAbort, 'installed lock pin'):
            self._run('v3.9.0', baseline.BASELINE_ENGRAM['tag'])

    def test_lock_without_an_engram_tag_is_refused(self):
        ctx = _ctx(_Scripted([('runtime.lock.json', 0, b'{}')]), self.dir)
        with self.assertRaisesRegex(ScenarioAbort, 'no Engram tag'):
            up._installed_engram_tag(ctx)

if __name__ == '__main__':
    unittest.main()
