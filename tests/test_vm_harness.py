"""Offline tests for the disposable-VM harness (vmtest/) and its guest stand-ins.

Nothing here starts qemu, opens SSH or touches the network. Guest stand-ins are run
by absolute path with a temporary HOME; the blocking shims on PATH are never used.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import isolation  # noqa: E402, F401  (test isolation, issue #303)
from vmtest import (baseline, cloudinit, fetch, harness, manifest, packages, qemu, runner, scenario_command_scope,
                    scenario_persist, scenario_upgrade)
from vmtest.runner import ScenarioAbort

ROOT = Path(__file__).resolve().parents[1]
GUEST = ROOT / 'vmtest' / 'guest'
IMAGES = ROOT / 'vmtest' / 'images.json'
SAFE_PATH = '/usr/bin:/bin'
PUB_CLIENT = 'ssh-ed25519 AAAAC3TESTCLIENT vmtest-client'
PUB_HOST = 'ssh-ed25519 AAAAC3TESTHOST vmtest-host'
PRIV_HOST = '-----BEGIN TEST PRIVATE KEY-----\nAAAATESTHOST\n-----END TEST PRIVATE KEY-----\n'


class TempDirTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='vmtest-unit-')
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)


BASELINE_PIN = json.loads((ROOT / 'vmtest' / 'baseline.json').read_text(encoding='utf-8'))
BASE_BYTES = b'published v1.1.1 archive bytes\n' * 64


class ManifestTests(TempDirTest):
    def setUp(self):
        super().setUp()
        self.data = json.loads(IMAGES.read_text(encoding='utf-8'))

    def _mutate(self, distro, key, value):
        data = copy.deepcopy(self.data)
        data['images'][distro][key] = value
        return data

    def test_shipped_manifest_is_valid(self):
        self.assertEqual(manifest.validate(copy.deepcopy(self.data)), self.data)
        self.assertEqual(set(manifest.load(IMAGES)['images']), set(manifest.SUPPORTED))

    def test_rejects_invalid_image_fields(self):
        cases = [
            ('http URL', 'debian-13', 'url', self.data['images']['debian-13']['url'].replace('https://', 'http://', 1)),
            ('foreign host', 'debian-13', 'url', 'https://downloads.example.invalid/debian-13.qcow2'),
            ('userinfo on allowed host', 'debian-13', 'url', 'https://user@cloud.debian.org/x.qcow2'),
            ('port on allowed host', 'debian-13', 'url', 'https://cloud.debian.org:8443/x.qcow2'),
            ('digest too short', 'ubuntu-24.04', 'digest', 'a' * 63),
            ('digest not hex', 'ubuntu-24.04', 'digest', 'g' * 64),
            ('uppercase digest', 'debian-13', 'digest', 'A' * 128),
            ('unknown algorithm', 'debian-12', 'algorithm', 'md5'),
            ('unknown format', 'debian-12', 'format', 'vmdk'),
        ]
        for label, distro, key, value in cases:
            with self.subTest(case=label), self.assertRaises(manifest.ManifestError):
                manifest.validate(self._mutate(distro, key, value))

    def test_rejects_missing_distro(self):
        data = copy.deepcopy(self.data)
        del data['images']['debian-12']
        with self.assertRaisesRegex(manifest.ManifestError, 'exactly'):
            manifest.validate(data)

    def test_rejects_extra_distro(self):
        data = copy.deepcopy(self.data)
        data['images']['debian-11'] = copy.deepcopy(data['images']['debian-12'])
        with self.assertRaisesRegex(manifest.ManifestError, 'exactly'):
            manifest.validate(data)

    def test_unknown_distro_and_unreadable_file_fail_closed(self):
        with self.assertRaises(manifest.ManifestError):
            manifest.image('debian-99', self.data)
        bad = self.dir / 'images.json'
        bad.write_text('{not json', encoding='utf-8')
        with self.assertRaises(manifest.ManifestError):
            manifest.load(bad)


class DigestAndFetchTests(TempDirTest):
    def setUp(self):
        super().setUp()
        self.payload = b'pinned image bytes\n' * 1000
        self.file = self.dir / 'image.img'
        self.file.write_bytes(self.payload)
        self.sha256 = hashlib.sha256(self.payload).hexdigest()

    def test_good_digest_passes_for_sha256_and_sha512(self):
        manifest.verify_digest(self.file, 'sha256', self.sha256)
        manifest.verify_digest(self.file, 'sha512', hashlib.sha512(self.payload).hexdigest())
        manifest.verify_digest(self.file, 'sha256', self.sha256.upper())

    def test_mismatched_or_unsupported_digest_fails_closed(self):
        tampered = self.dir / 'tampered.img'
        tampered.write_bytes(self.payload[:-1] + b'X')  # one flipped byte
        cases = [
            ('wrong digest', self.file, 'sha256', '0' * 64),
            ('one flipped byte', tampered, 'sha256', self.sha256),
            ('unsupported algorithm', self.file, 'md5', 'a' * 32),
        ]
        for label, path, algorithm, expected in cases:
            with self.subTest(case=label), self.assertRaises(manifest.ManifestError):
                manifest.verify_digest(path, algorithm, expected)

    def _entry(self, digest):
        return {'url': 'https://cloud.debian.org/images/test.qcow2', 'algorithm': 'sha256',
                'digest': digest, 'format': 'qcow2', 'os_release': {'ID': 'debian', 'VERSION_ID': '13'}}

    def _ensure(self, cache, entry):
        return fetch.ensure_base_image('debian-13', cache, {'images': {'debian-13': entry}})

    def test_cache_hit_with_good_digest_needs_no_download(self):
        cache = self.dir / 'cache'
        entry = self._entry(self.sha256)
        target = fetch.cache_path(cache, entry)
        target.parent.mkdir(parents=True)
        target.write_bytes(self.payload)
        with mock.patch.object(fetch, 'download', side_effect=AssertionError('network used')):
            self.assertEqual(self._ensure(cache, entry), target)

    def test_corrupt_cache_entry_is_replaced_by_verified_download(self):
        cache = self.dir / 'cache'
        entry = self._entry(self.sha256)
        target = fetch.cache_path(cache, entry)
        target.parent.mkdir(parents=True)
        target.write_bytes(b'corrupt')

        def good_download(url, destination, **_):
            Path(destination).write_bytes(self.payload)

        with mock.patch.object(fetch, 'download', side_effect=good_download) as download:
            got = self._ensure(cache, entry)
        download.assert_called_once()
        self.assertEqual(got.read_bytes(), self.payload)

    def test_download_that_fails_verification_leaves_no_file(self):
        cache = self.dir / 'cache'
        entry = self._entry(self.sha256)

        def tampered_download(url, destination, **_):
            Path(destination).parent.mkdir(parents=True, exist_ok=True)
            Path(destination).write_bytes(b'tampered')

        with mock.patch.object(fetch, 'download', side_effect=tampered_download):
            with self.assertRaises(manifest.ManifestError):
                self._ensure(cache, entry)
        self.assertFalse(fetch.cache_path(cache, entry).exists())

    def test_download_refuses_non_https_before_any_network(self):
        with self.assertRaises(manifest.ManifestError):
            fetch.download('http://cloud.debian.org/x.qcow2', self.dir / 'x.img')


def _keys(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield key
            yield from _keys(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _keys(value)


class CloudInitTests(unittest.TestCase):
    def setUp(self):
        self.raw = cloudinit.user_data(client_pubkey=PUB_CLIENT, host_private=PRIV_HOST, host_public=PUB_HOST)
        self.assertTrue(self.raw.startswith('#cloud-config\n'))
        self.doc = json.loads(self.raw.split('\n', 1)[1])

    def test_tester_and_vmadmin_with_public_keys_only(self):
        users = {u['name']: u for u in self.doc['users']}
        self.assertEqual(set(users), {'tester', 'vmadmin'})
        for name, user in users.items():
            with self.subTest(user=name):
                self.assertEqual(user['ssh_authorized_keys'], [PUB_CLIENT])
                self.assertTrue(all(k.startswith('ssh-') for k in user['ssh_authorized_keys']))
                self.assertTrue(user['lock_passwd'])
                self.assertEqual(user['sudo'], 'ALL=(ALL) NOPASSWD:ALL')

    def test_no_password_material_anywhere(self):
        forbidden = {'passwd', 'plain_text_passwd', 'password', 'chpasswd'}
        self.assertFalse(forbidden & set(_keys(self.doc)))
        self.assertIs(self.doc['ssh_pwauth'], False)
        self.assertNotIn('password', self.raw.lower())

    def test_host_key_injected_and_no_client_private_key(self):
        keys = self.doc['ssh_keys']
        self.assertEqual(keys['ed25519_private'], PRIV_HOST)
        self.assertEqual(keys['ed25519_public'], PUB_HOST)
        # The only private-key material in user-data is the injected host key; the client private
        # key never enters user-data, so no other PEM block may appear.
        self.assertEqual(self.raw.count('PRIVATE KEY'), PRIV_HOST.count('PRIVATE KEY'))

    def test_rejects_malformed_key_material(self):
        with self.assertRaises(ValueError):
            cloudinit.user_data(client_pubkey='not a key', host_private=PRIV_HOST, host_public=PUB_HOST)
        with self.assertRaises(ValueError):
            cloudinit.user_data(client_pubkey=PUB_CLIENT, host_private=PRIV_HOST, host_public='bogus')
        with self.assertRaises(ValueError):
            cloudinit.user_data(client_pubkey=PUB_CLIENT, host_private='just text', host_public=PUB_HOST)

    def test_meta_data_and_seed_location(self):
        self.assertEqual(json.loads(cloudinit.meta_data('vmtest-abc123'))['instance-id'], 'vmtest-abc123')
        with self.assertRaises(ValueError):
            cloudinit.meta_data('bad id;rm')
        # nocloud-net is required by cloud-init 22.4.x (debian-12); the bare `nocloud` name is not.
        self.assertEqual(cloudinit.smbios_argument(8080), 'type=1,serial=ds=nocloud-net;s=http://10.0.2.2:8080/')
        with self.assertRaises(ValueError):
            cloudinit.smbios_argument(80)


class QemuArgvTests(TempDirTest):
    def _argv(self, accel, **overrides):
        kwargs = dict(disk=self.dir / 'd.qcow2', seed_port=8080, ssh_port=2222, accel=accel,
                      pidfile=self.dir / 'qemu.pid', serial_log=self.dir / 'serial.log',
                      vars_file=self.dir / 'OVMF_VARS.fd', firmware=self.dir / 'OVMF_CODE.fd')
        kwargs.update(overrides)
        return qemu.build_argv(**kwargs)

    @staticmethod
    def _value(argv, flag):
        return argv[argv.index(flag) + 1]

    def test_tcg_argv_never_requests_kvm(self):
        argv = self._argv('tcg')
        self.assertEqual(self._value(argv, '-cpu'), 'max')
        self.assertFalse(any('accel=kvm' in part for part in argv))

    def test_ssh_forward_is_bound_to_loopback_only(self):
        for accel in ('kvm', 'tcg'):
            with self.subTest(accel=accel):
                netdev = self._value(self._argv(accel), '-netdev')
                self.assertIn('hostfwd=tcp:127.0.0.1:2222-:22', netdev)
                self.assertNotRegex(netdev, r'hostfwd=tcp:(?!127\.0\.0\.1:)')

    def test_no_display_or_remote_graphics(self):
        argv = self._argv('tcg')
        self.assertEqual(self._value(argv, '-display'), 'none')
        self.assertEqual(self._value(argv, '-monitor'), 'none')
        self.assertFalse({'-vnc', '-spice'} & set(argv))

    def test_invalid_accel_and_ssh_port_rejected(self):
        with self.assertRaises(ValueError):
            self._argv('xen')
        with self.assertRaises(ValueError):
            self._argv('kvm', ssh_port=80)

    def test_resolve_accel_table(self):
        device = self.dir / 'kvm'
        device.write_text('', encoding='utf-8')  # readable and writable by this user
        absent = self.dir / 'absent'
        # (requested, device path, expected accel, or the exception type expected)
        cases = [
            ('auto', device, 'kvm'),
            ('auto', absent, 'tcg'),
            ('kvm', device, 'kvm'),
            ('tcg', device, 'tcg'),
            ('kvm', absent, RuntimeError),
            ('xen', device, ValueError),
        ]
        for requested, path, expected in cases:
            with self.subTest(requested=requested, device=path.name):
                if isinstance(expected, type):
                    with self.assertRaises(expected):
                        qemu.resolve_accel(requested, path)
                else:
                    self.assertEqual(qemu.resolve_accel(requested, path), expected)


class RunnerSemanticsTests(TempDirTest):
    def _run(self, steps):
        art = self.dir / 'art'
        ctx = runner.Context(distro='debian-13', repo_root=ROOT, artifacts=art)
        report = runner.Report(distro='debian-13')
        path = art / 'report.json'
        ok = runner.execute(steps, ctx, report, path)
        return ok, json.loads(path.read_text(encoding='utf-8'))

    def test_failing_step_skips_later_steps_but_collect_still_runs(self):
        order = []

        def record(name):
            def step(ctx):
                order.append(name)
            return step

        def boom(ctx):
            order.append('b')
            raise ScenarioAbort('injected failure')

        steps = [runner.Step('a', record('a')), runner.Step('b', boom),
                 runner.Step('c', record('c')), runner.Step('j collect', record('j'), collect=True)]
        ok, data = self._run(steps)
        self.assertFalse(ok)
        self.assertEqual({s['name']: s['status'] for s in data['steps']},
                         {'a': 'passed', 'b': 'failed', 'c': 'skipped', 'j collect': 'passed'})
        self.assertEqual(order, ['a', 'b', 'j'])  # c never executed
        self.assertEqual(data['overall'], 'failed')

        # The real scenario list, with stub bodies: the first step fails, so every other step must
        # still be reported in order (skipped, or passed for the collect step).
        real = [runner.Step(s.name, boom if i == 0 else record(s.name), collect=s.collect)
                for i, s in enumerate(harness.steps())]
        ok, data = self._run(real)
        self.assertFalse(ok)
        self.assertEqual([s['name'] for s in data['steps']], [s.name for s in harness.steps()])
        self.assertEqual([s['status'] for s in data['steps']],
                         ['failed'] + ['skipped'] * (len(real) - 2) + ['passed'])

    def test_overall_passes_only_when_every_step_passes(self):
        ok, data = self._run([runner.Step('a', lambda ctx: 'fine'), runner.Step('j', lambda ctx: None, collect=True)])
        self.assertTrue(ok)
        self.assertEqual(data['overall'], 'passed')
        self.assertEqual(data['steps'][0]['detail'], 'fine')

    def test_collect_step_failure_is_recorded_and_fails_overall(self):
        def broken(ctx):
            raise ScenarioAbort('collection incomplete: x')
        ok, data = self._run([runner.Step('j', broken, collect=True)])
        self.assertFalse(ok)
        self.assertEqual(data['overall'], 'failed')

    def test_empty_report_is_failed(self):
        self.assertEqual(runner.Report(distro='debian-13').to_dict()['overall'], 'failed')

    def test_report_records_the_scenario_and_defaults_to_fresh(self):
        self.assertEqual(runner.Report(distro='debian-13').to_dict()['scenario'], 'fresh')
        self.assertEqual(runner.Report(distro='debian-13', scenario='upgrade').to_dict()['scenario'], 'upgrade')
        ok, data = self._run([runner.Step('a', lambda ctx: 'fine')])
        self.assertEqual(data['scenario'], 'fresh')
        self.assertEqual(data['distro'], 'debian-13')

    def test_integration_list_is_the_one_of_the_scenario_that_ran(self):
        fresh = runner.Report(distro='debian-13', scenario='fresh').to_dict()['integration']
        upgrade = runner.Report(distro='debian-13', scenario='upgrade').to_dict()['integration']
        self.assertEqual(fresh, runner.INTEGRATION)
        self.assertNotEqual(upgrade, runner.INTEGRATION)
        self.assertEqual(sorted(runner.INTEGRATION_BY_SCENARIO), sorted(harness.SCENARIOS))

    def test_upgrade_integration_names_the_opencode_stand_in_and_the_pre_seeded_engram_generation(self):
        stand_in = ' '.join(runner.INTEGRATION_BY_SCENARIO['upgrade']['stand_in'])
        real = ' '.join(runner.INTEGRATION_BY_SCENARIO['upgrade']['real'])
        self.assertIn('OpenCode stand-in at ~/.opencode/bin/opencode', stand_in)
        self.assertIn('byte-identical to the v1.1.1 stand-in', stand_in)
        self.assertIn('Engram v3.7.2 generation pre-seeded', stand_in)
        self.assertIn('not a live lookup', stand_in)
        self.assertIn('SHA256 verified', real)
        # No upgrade claim may say the pinned Engram is installed by the first v1.1.1 start (v1.1.1 would look it up).
        self.assertNotIn('installed by managed_runtime', real)


class HarnessWiringTests(unittest.TestCase):
    def test_steps_default_to_the_fresh_scenario(self):
        names = [s.name for s in harness.steps()]
        self.assertEqual(names, [s.name for s in harness.steps('fresh')])
        self.assertEqual(names, [s.name for s in harness.fresh_steps()])
        self.assertEqual(sorted(harness.SCENARIOS), ['fresh', 'upgrade'])

    def test_run_scenario_defaults_to_fresh_and_is_passed_through(self):
        with mock.patch.object(harness, 'run', return_value=0) as run:
            self.assertEqual(harness.main(['run', '--distro', 'debian-13', '--artifacts', 'a', '--packages', 'p']), 0)
            self.assertEqual(run.call_args.args[-1], 'fresh')
            harness.main(['run', '--distro', 'debian-13', '--artifacts', 'a', '--packages', 'p',
                          '--scenario', 'fresh'])
            self.assertEqual(run.call_args.args[-1], 'fresh')

    def test_unknown_scenario_is_refused_by_argparse(self):
        with mock.patch('sys.stderr', new_callable=io.StringIO), \
                mock.patch.object(harness, 'run', side_effect=AssertionError('must not run')), \
                self.assertRaises(SystemExit) as caught:
            harness.main(['run', '--distro', 'debian-13', '--artifacts', 'a', '--packages', 'p',
                          '--scenario', 'intruder'])
        self.assertEqual(caught.exception.code, 2)

    def test_only_the_final_collect_step_is_flagged_and_it_is_last(self):
        steps = harness.steps()
        self.assertEqual(sum(1 for s in steps if s.collect), 1)
        self.assertTrue(steps[-1].collect)

    def test_scaled_scenario_waits_fit_the_vm_job_limit(self):
        # The vm job runs fresh and then upgrade with the accelerator named by each harness call. CI requires KVM: the
        # budget uses that accelerator's boot timeout and wait factor. It is a sum of the bounded waits in the code
        # (each wait counted once, subprocess timeouts not counted), not a proof of worst-case runtime. Both scenarios
        # are counted here; a missing scenario fails the test.
        workflow = (ROOT / '.github' / 'workflows' / 'vm-lifecycle.yml').read_text(encoding='utf-8')
        vm_job = workflow.split('\n  vm:\n', 1)[1]
        body = re.split(r'(?m)^  [A-Za-z0-9_-]+:\n', vm_job, maxsplit=1)[0]  # stop at the next job
        match = re.search(r'(?m)^    timeout-minutes: (\d+)$', body)
        self.assertIsNotNone(match, 'vm job has no timeout-minutes')
        minutes = int(match.group(1))
        calls = re.findall(r'(?m)^\s+--accel\s+(\S+)\s*$', body)  # the harness call lines, not comments
        self.assertEqual(len(calls), 2, f'vm job must have one harness call per scenario, found {len(calls)}')
        for accel in calls:
            self.assertNotEqual(accel, 'auto', 'CI must not select the accelerator automatically')
            self.assertEqual(accel, 'kvm', 'CI requires KVM; TCG is local only')
        scenarios = re.findall(r'(?m)^\s+--scenario\s+(\S+?)\s*\\?\s*$', body)  # continuation lines end in a backslash
        self.assertEqual(sorted(scenarios), sorted(harness.SCENARIOS), 'each scenario must run exactly once in the vm job')
        accel = 'kvm'
        self.assertIn(accel, harness.BOOT_TIMEOUT)
        boot = harness.BOOT_TIMEOUT[accel]
        scale = harness.WAIT_FACTOR[accel]
        upgrade_waits = self._upgrade_waits(scale)
        # Pin the upgrade sum to the named terms, so dropping or changing one of them is an assertion failure, not a
        # quietly smaller total that still fits the limit.
        expected = (900 + scenario_upgrade.BASELINE_READY_SECONDS + scenario_upgrade.UPDATE_SETTLE_SECONDS
                    + scenario_upgrade.PID_STABLE_SECONDS + 600 + 300 + 600 + scenario_upgrade.REBOOT_WEB_SECONDS
                    + scenario_upgrade.REBOOT_READY_SECONDS + scenario_upgrade.ROLLBACK_SETTLE_SECONDS) * scale
        self.assertEqual(upgrade_waits, expected, 'upgrade wait sum does not match its named terms')
        worst_seconds = (boot + self._fresh_waits(scale)) + (boot + upgrade_waits)
        self.assertLessEqual(worst_seconds, minutes * 60,
                             f'vm job worst case {worst_seconds}s exceeds the {minutes} min job limit')

    @staticmethod
    def _fresh_waits(scale):
        """Bounded waits of the fresh scenario, each counted once (seconds at scale 1 times the wait factor). Sources:
        scenario.wait_cloud_init (900), scenario_persist first-install (120 start, 200 stop), recovery and marker
        (900 + 900), reboot helper (600 + 300 + 600), logout (60), scenario_engram rollback (300 + 200 + 300), crash
        recovery (600 + 300), repeated install (200 + 120 + 300), scenario_fresh independence (120 + 200 + 300 + 900),
        fixture restart (300 + 900), and two launches (update, rollback) each 120 + 900 + 120 + 60."""
        waits = (900                                  # a preconditions: cloud-init and dpkg/apt idle
                 + 120 + 200 + 900 + 900              # d first-install failure, recovery, marker cleared
                 + 600 + 300 + 600                    # f reboot persistence
                 + 60                                 # e logout session
                 + 300 + 200 + 300                    # g Engram upgrade rollback
                 + 600 + 300                          # h crash recovery
                 + 200 + 120 + 300                    # i repeated install
                 + 120 + 200 + 300 + 900              # k independence
                 + 300 + 900                          # k release fixture restart
                 + 2 * (120 + 900 + 120 + 60)         # k web update and rollback launches
                 + scenario_command_scope.WAIT_SECONDS)  # l command scopes (issue #362)
        return waits * scale

    @staticmethod
    def _upgrade_waits(scale):
        """Bounded waits of the upgrade scenario, referenced from its constants (no copied numbers)."""
        waits = (900                                              # a preconditions (shared with fresh)
                 + scenario_upgrade.BASELINE_READY_SECONDS        # b4 v1.1.1 controller ready
                 + scenario_upgrade.UPDATE_SETTLE_SECONDS         # d settled wait (roles, units, readiness, PIDs)
                 + scenario_upgrade.PID_STABLE_SECONDS            # d stability interval inside the settled wait
                 + 600 + 300 + 600                                # f reboot helper (shared with fresh)
                 + scenario_upgrade.REBOOT_WEB_SECONDS            # f web unit active
                 + scenario_upgrade.REBOOT_READY_SECONDS          # f controller ready
                 + scenario_upgrade.ROLLBACK_SETTLE_SECONDS)      # g v1.1.1 controller ready after rollback
        return waits * scale


class StandInTestBase(TempDirTest):
    """Run guest stand-ins by absolute path with a temporary HOME and a clean environment."""

    def setUp(self):
        super().setUp()
        self.home = self.dir / 'home'
        self.home.mkdir(mode=0o700)
        self.log_dir = self.home / '.local' / 'state' / 'vmtest'

    def _env(self, invocation=False):
        env = {'PATH': SAFE_PATH, 'HOME': str(self.home), 'LANG': 'C.UTF-8'}
        if invocation:
            env['INVOCATION_ID'] = 'a1b2c3d4e5f6'
        return env

    def _call(self, script, *args, invocation=False):
        return subprocess.run(['bash', str(GUEST / script), *args], env=self._env(invocation),
                              capture_output=True, text=True, timeout=30, check=False)


class FakeOpencodeTests(StandInTestBase):
    def test_unknown_agent_and_run_are_refused_nonzero(self):
        self.assertNotEqual(self._call('opencode', 'api', 'GET', '/api/agent/intruder').returncode, 0)
        self.assertEqual(self._call('opencode', 'run', 'do something').returncode, 3)

    def test_every_invocation_is_logged_including_refusals_and_no_stand_in_reaches_the_network(self):
        # The suite no longer installs this stand-in (the controller uses the managed runtime). The file is kept
        # as an offline fixture: a refused run must still be logged, and it must never reach the network.
        self.assertEqual(self._call('opencode', 'run', 'x').returncode, 3)
        calls = (self.log_dir / 'opencode-calls.log').read_text(encoding='utf-8')
        self.assertIn('run x', calls)
        for name in ('opencode', 'gh'):
            with self.subTest(stand_in=name):
                text = (GUEST / name).read_text(encoding='utf-8')
                for token in ('curl', 'wget', 'nc ', 'https://api.github.com'):
                    self.assertNotIn(token, text)


class FakeGhTests(StandInTestBase):
    def _log(self):
        return (self.log_dir / 'gh-calls.log').read_text(encoding='utf-8').splitlines()

    def test_origin_is_svc_only_when_invocation_id_is_set(self):
        self._call('gh', 'project', 'view', '7', invocation=True)
        self._call('gh', 'project', 'view', '7')
        fields = [line.split() for line in self._log()]
        self.assertEqual([f[2] for f in fields], ['svc', 'cli'])

    def test_unknown_call_is_refused_with_exit_4_and_logged(self):
        proc = self._call('gh', 'project', 'link', invocation=True)  # no --help: not an allowed call
        self.assertEqual(proc.returncode, 4)
        lines = self._log()
        self.assertTrue(any(' REFUSED ' in line for line in lines), lines)

    def test_write_api_methods_are_refused(self):
        allowed = 'repos/example-owner/example-repo/pulls?state=open&per_page=100'
        for argv in (['--method', 'POST', allowed], ['-X', 'DELETE', allowed],
                     ['--method', 'GET', '-f', 'state=closed', allowed],
                     ['--method', 'GET', '--field', 'title=x', allowed]):
            with self.subTest(argv=argv):
                proc = self._call('gh', 'api', *argv, invocation=True)
                self.assertEqual(proc.returncode, 4, proc.stdout)

    def test_unrecognised_top_level_command_is_refused(self):
        proc = self._call('gh', 'auth', 'token', invocation=True)
        self.assertEqual(proc.returncode, 4)
        self.assertTrue(any(' REFUSED ' in line for line in self._log()))


class SetActiveVersionTests(TempDirTest):
    def _run(self, path, version):
        return subprocess.run([sys.executable, str(GUEST / 'set_active_version.py'), str(path), version],
                              capture_output=True, text=True, timeout=30, check=False)

    def test_rewrites_only_version_and_keeps_generation(self):
        active = self.dir / 'active.json'
        active.write_text(json.dumps({'generation': 'gen-1', 'version': 'v3.7.2'}), encoding='utf-8')
        proc = self._run(active, 'v0.0.1')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(active.read_text(encoding='utf-8')),
                         {'generation': 'gen-1', 'version': 'v0.0.1'})
        self.assertFalse(active.with_suffix('.tmp').exists())  # atomic replace leaves no temp file

    def test_refuses_file_without_generation_and_leaves_it_untouched(self):
        active = self.dir / 'active.json'
        original = json.dumps({'version': 'v1'})
        active.write_text(original, encoding='utf-8')
        proc = self._run(active, 'v2')
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(active.read_text(encoding='utf-8'), original)


def _local_root_run(ctx, argv, timeout=120):
    """Stand-in for scenario.root_run: runs the same sh snippet locally, in the temp dir only."""
    return subprocess.run(argv, capture_output=True, timeout=timeout, check=False)


class PointerAsideTests(TempDirTest):
    """Step d moves active.json aside with mv and back, so the restored file keeps its inode, owner and mode."""

    def setUp(self):
        super().setUp()
        self.active = self.dir / 'active.json'
        self.aside = self.dir / 'runtime.vmtest-aside.active.json'
        for patch in (mock.patch.object(scenario_persist, 'root_run', side_effect=_local_root_run),
                      mock.patch.object(scenario_persist, 'POINTER_ASIDE', str(self.aside))):
            patch.start()
            self.addCleanup(patch.stop)

    def test_absent_pointer_is_a_no_op_both_ways(self):
        scenario_persist._pointer_aside(None, str(self.active))
        self.assertFalse(self.active.exists())
        self.assertFalse(self.aside.exists())
        scenario_persist._pointer_restore(None, str(self.active))
        self.assertFalse(self.active.exists())

    def test_present_pointer_round_trips_with_same_inode_and_mode(self):
        self.active.write_text(json.dumps({'generation': 'gen-1', 'version': 'v1'}), encoding='utf-8')
        self.active.chmod(0o640)
        before = self.active.stat()
        scenario_persist._pointer_aside(None, str(self.active))
        self.assertFalse(self.active.exists())
        self.assertTrue(self.aside.exists())
        scenario_persist._pointer_restore(None, str(self.active))
        self.assertFalse(self.aside.exists())
        after = self.active.stat()
        self.assertEqual(after.st_ino, before.st_ino)  # moved, not copied
        self.assertEqual(stat.S_IMODE(after.st_mode), 0o640)
        self.assertEqual(json.loads(self.active.read_text(encoding='utf-8'))['generation'], 'gen-1')

    def test_failed_move_is_reported_not_swallowed(self):
        failing = mock.Mock(returncode=1)
        with mock.patch.object(scenario_persist, 'root_run', return_value=failing):
            with self.assertRaises(ScenarioAbort):
                scenario_persist._pointer_aside(None, str(self.active))


if __name__ == '__main__':
    unittest.main()


# ---- Candidate packages and the pinned baseline (host side, no network) ----

class BaselinePinTests(TempDirTest):
    def test_shipped_pin_is_exact_and_valid(self):
        self.assertEqual(baseline.validate(copy.deepcopy(BASELINE_PIN)), BASELINE_PIN)
        self.assertEqual(BASELINE_PIN['tag'], 'v1.1.1')
        self.assertEqual(BASELINE_PIN['commit'], '772dce666ecf839002f86d4384387e71eeb4aae8')
        self.assertEqual(BASELINE_PIN['asset'], 'autocontroller-v1.1.1.tar.gz')
        self.assertEqual(BASELINE_PIN['url'], 'https://github.com/bigtcze/autocontroller/releases/download/v1.1.1/'
                                     'autocontroller-v1.1.1.tar.gz')
        self.assertEqual(BASELINE_PIN['digest'], '5c605b105ba1eac26f4b47a1ff3271b1331f08cccc2256fe47d3a044f2f9e06a')

    def test_refuses_each_invalid_field(self):
        cases = [
            ('schema 2', {'schema': 2}),
            ('schema true', {'schema': True}),
            ('extra key', {'note': 'x'}),
            ('tag not stable semver', {'tag': 'v1.1.1-rc1'}),
            ('commit short', {'commit': '772dce6'}),
            ('commit uppercase', {'commit': '772DCE666ECF839002F86D4384387E71EEB4AAE8'}),
            ('asset mismatch', {'asset': 'autocontroller-v1.1.0.tar.gz'}),
            ('url on a fork', {'url': BASELINE_PIN['url'].replace('bigtcze', 'example-owner')}),
            ('url http', {'url': BASELINE_PIN['url'].replace('https://', 'http://')}),
            ('url for another tag', {'url': BASELINE_PIN['url'].replace('v1.1.1', 'v1.1.0')}),
            ('md5 algorithm', {'algorithm': 'md5'}),
            ('digest short', {'digest': 'a' * 63}),
            ('digest uppercase', {'digest': BASELINE_PIN['digest'].upper()}),
        ]
        for label, change in cases:
            data = copy.deepcopy(BASELINE_PIN)
            data.update(change)
            with self.subTest(case=label), self.assertRaises(baseline.BaselineError):
                baseline.validate(data)

    def test_missing_key_is_refused(self):
        data = copy.deepcopy(BASELINE_PIN)
        del data['digest']
        with self.assertRaisesRegex(baseline.BaselineError, 'exactly'):
            baseline.validate(data)

    def test_unreadable_or_non_json_pin_fails_closed(self):
        bad = self.dir / 'baseline.json'
        bad.write_text('{not json', encoding='utf-8')
        with self.assertRaises(baseline.BaselineError):
            baseline.load(bad)
        with self.assertRaises(baseline.BaselineError):
            baseline.load(self.dir / 'missing.json')


class BaselineDownloadTests(TempDirTest):
    def _pin_for(self, payload: bytes) -> dict:
        pin = copy.deepcopy(BASELINE_PIN)
        pin['digest'] = hashlib.sha256(payload).hexdigest()
        return pin

    def _writes(self, payload: bytes):
        def download(url, destination, **_):
            Path(destination).parent.mkdir(parents=True, exist_ok=True)
            Path(destination).write_bytes(payload)
        return download

    def test_download_is_verified_and_cached_by_digest(self):
        pin = self._pin_for(BASE_BYTES)
        cache = self.dir / 'cache'
        with mock.patch.object(fetch, 'download', side_effect=self._writes(BASE_BYTES)) as download:
            got = baseline.ensure_baseline(cache, pin)
        download.assert_called_once()
        self.assertEqual(download.call_args.args[0], pin['url'])
        self.assertEqual(got, baseline.cache_path(cache, pin))
        self.assertEqual(got.read_bytes(), BASE_BYTES)

    def test_cached_file_is_reverified_and_reused_without_network(self):
        pin = self._pin_for(BASE_BYTES)
        cache = self.dir / 'cache'
        target = baseline.cache_path(cache, pin)
        target.parent.mkdir(parents=True)
        target.write_bytes(BASE_BYTES)
        with mock.patch.object(fetch, 'download', side_effect=AssertionError('network used')):
            self.assertEqual(baseline.ensure_baseline(cache, pin), target)

    def test_corrupt_cache_entry_is_deleted_and_fetched_again(self):
        pin = self._pin_for(BASE_BYTES)
        cache = self.dir / 'cache'
        target = baseline.cache_path(cache, pin)
        target.parent.mkdir(parents=True)
        target.write_bytes(b'corrupt')
        with mock.patch.object(fetch, 'download', side_effect=self._writes(BASE_BYTES)) as download:
            got = baseline.ensure_baseline(cache, pin)
        download.assert_called_once()
        self.assertEqual(got.read_bytes(), BASE_BYTES)

    def test_digest_mismatch_after_download_deletes_file_and_raises(self):
        pin = self._pin_for(BASE_BYTES)
        cache = self.dir / 'cache'
        with mock.patch.object(fetch, 'download', side_effect=self._writes(b'tampered bytes')):
            with self.assertRaisesRegex(baseline.BaselineError, 'pinned digest'):
                baseline.ensure_baseline(cache, pin)
        self.assertFalse(baseline.cache_path(cache, pin).exists())

    def test_invalid_pin_is_refused_before_any_download(self):
        bad = copy.deepcopy(BASELINE_PIN)
        bad['url'] = bad['url'].replace('bigtcze', 'example-owner')
        with mock.patch.object(fetch, 'download', side_effect=AssertionError('network used')):
            with self.assertRaises(baseline.BaselineError):
                baseline.ensure_baseline(self.dir / 'cache', bad)

    def test_download_uses_size_cap_from_the_baseline_module(self):
        pin = self._pin_for(BASE_BYTES)
        with mock.patch.object(fetch, 'download', side_effect=self._writes(BASE_BYTES)) as download:
            baseline.ensure_baseline(self.dir / 'cache', pin)
        self.assertEqual(download.call_args.kwargs['max_bytes'], baseline.MAX_BYTES)


def _git(repo: Path, *args: str) -> str:
    env = {'PATH': os.environ['PATH'], 'HOME': str(repo), 'GIT_CONFIG_GLOBAL': os.devnull,
           'GIT_CONFIG_NOSYSTEM': '1', 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.invalid',
           'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.invalid'}
    proc = subprocess.run(['git', '-C', str(repo), *args], capture_output=True, env=env, check=True, timeout=120)
    return proc.stdout.decode('utf-8').strip()


class CandidateFixtureTests(TempDirTest):
    """A temporary git checkout whose tree declares the web dir, so the real build needs --web-dist."""

    def setUp(self):
        super().setUp()
        self.repo = self.dir / 'checkout'
        self.repo.mkdir()
        _git(self.repo, 'init', '-q', '-b', 'main')
        # The real release_artifacts.py and its full import closure (github_api -> storage; release_policy);
        # the committed PROGRAM lists declare the web dir.
        for name in ('release_artifacts.py', 'release_policy.py', 'github_api.py',
                     *(p.name for p in ROOT.glob('storage*.py'))):
            (self.repo / name).write_text((ROOT / name).read_text(encoding='utf-8'), encoding='utf-8')
        (self.repo / 'web-requirements.txt').write_text('fastapi==0.168.3 \\\n    --hash=sha256:' + 'a' * 64 + '\n',
                                                        encoding='utf-8')
        (self.repo / 'runtime.lock.json').write_text('{"schema": 1, "components": []}\n', encoding='utf-8')
        (self.repo / 'tool.py').write_text('print(1)\n', encoding='utf-8')
        _git(self.repo, 'add', '-A')
        _git(self.repo, 'commit', '-q', '-m', 'fixture')
        self.commit = _git(self.repo, 'rev-parse', 'HEAD')
        self.web = self.dir / 'web-dist'
        self.web.mkdir()
        (self.web / 'index.html').write_text('<!doctype html>\n', encoding='utf-8')

    def _real_build(self, out: Path, *, commit=None, web=None):
        return packages.build_candidates(self.repo, commit or self.commit, web or self.web, out,
                                         tags=('v2.0.0',))

    def test_refuses_a_head_that_is_not_the_expected_commit(self):
        (self.repo / 'tool.py').write_text('print(2)\n', encoding='utf-8')
        _git(self.repo, 'commit', '-q', '-am', 'second')
        with self.assertRaisesRegex(packages.PackageError, 'is not the expected commit'):
            self._real_build(self.dir / 'out', commit=self.commit)

    def test_refuses_a_dirty_tracked_tree(self):
        (self.repo / 'tool.py').write_text('print(9)\n', encoding='utf-8')
        with self.assertRaisesRegex(packages.PackageError, 'modified or staged'):
            self._real_build(self.dir / 'out')

    def test_untracked_file_does_not_block_packaging(self):
        (self.repo / 'scratch.txt').write_text('not tracked\n', encoding='utf-8')
        out = self.dir / 'out'
        got = self._real_build(out)
        self.assertEqual(got[0].tag, 'v2.0.0')

    def test_refuses_a_non_hex_commit_before_any_git_call(self):
        with mock.patch.object(packages, '_run', side_effect=AssertionError('git must not run')):
            with self.assertRaisesRegex(packages.PackageError, '40-character'):
                packages.checkout_state(self.repo, 'main')

    def test_build_exit_failure_is_refused(self):
        real_run = packages._run

        def fail_build(argv, **kwargs):
            if 'build' in argv:
                raise packages.PackageError('release_artifacts build exited 1: simulated')
            return real_run(argv, **kwargs)

        with mock.patch.object(packages, '_run', side_effect=fail_build):
            with self.assertRaisesRegex(packages.PackageError, 'exited 1'):
                self._real_build(self.dir / 'out')

    def test_verify_exit_failure_is_refused(self):
        real_run = packages._run

        def fail_verify(argv, **kwargs):
            if 'verify' in argv:
                raise packages.PackageError('release_artifacts verify v2.0.0 exited 1: simulated')
            return real_run(argv, **kwargs)

        with mock.patch.object(packages, '_run', side_effect=fail_verify):
            with self.assertRaisesRegex(packages.PackageError, 'verify'):
                self._real_build(self.dir / 'out')

    def test_real_build_and_verify_produce_digests_of_the_files(self):
        got = self._real_build(self.dir / 'out')[0]
        self.assertEqual(got.archive_sha256, hashlib.sha256(got.archive.read_bytes()).hexdigest())
        self.assertEqual(got.sums_sha256, hashlib.sha256(got.sums.read_bytes()).hexdigest())
        self.assertEqual(got.sums.read_text(encoding='utf-8'), f'{got.archive_sha256}  {got.archive.name}\n')

    def test_missing_web_dist_index_is_refused(self):
        empty = self.dir / 'empty-dist'
        empty.mkdir()
        with self.assertRaisesRegex(packages.PackageError, 'index.html'):
            self._real_build(self.dir / 'out', web=empty)


class PrepareAndLoadTests(TempDirTest):
    """The --packages record: written last, re-verified on load.

    Candidate builds are stubbed (the real build is covered by CandidateFixtureTests). The baseline pin is replaced
    by a fixture pin whose digest matches fixture bytes, so the shipped digest is never needed here. Nothing reaches
    the network: ensure_baseline is stubbed and fetch.download is guarded.
    """

    def setUp(self):
        super().setUp()
        self.fixture_pin = copy.deepcopy(BASELINE_PIN)
        self.fixture_pin['digest'] = hashlib.sha256(BASE_BYTES).hexdigest()
        patches = [
            mock.patch.object(baseline, 'load', side_effect=lambda path=None: copy.deepcopy(self.fixture_pin)),
            mock.patch.object(packages, 'build_candidates', side_effect=self._fake_build),
            mock.patch.object(fetch, 'download', side_effect=AssertionError('network used')),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def _fake_build(self, repo, commit, web_dist, out, tags=packages.CANDIDATE_TAGS):
        """Writes the two candidate directories the real build writes, and returns the Package records."""
        result = []
        for tag in tags:
            directory = Path(out) / tag
            directory.mkdir(parents=True)
            archive = directory / f'autocontroller-{tag}.tar.gz'
            archive.write_bytes(f'archive {tag}\n'.encode())
            sums = directory / 'SHA256SUMS'
            sums.write_text(f'{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n', encoding='utf-8')
            result.append(packages.Package(
                tag=tag, directory=directory, archive=archive, sums=sums,
                archive_sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
                sums_sha256=hashlib.sha256(sums.read_bytes()).hexdigest()))
        return result

    def _prepare(self, out: Path, cache: Path):
        # The cached baseline is keyed by the fixture pin's digest and holds the fixture bytes.
        path = baseline.cache_path(cache, self.fixture_pin)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(BASE_BYTES)
        return packages.prepare_packages(self.dir / 'repo', 'a' * 40, self.dir / 'web', out, cache)

    def test_record_lists_candidates_and_baseline_and_loads_back(self):
        out = self.dir / 'packages'
        result = self._prepare(out, self.dir / 'cache')
        self.assertEqual([c['tag'] for c in result['candidates']], list(packages.CANDIDATE_TAGS))
        self.assertEqual(result['commit'], 'a' * 40)
        self.assertTrue((out / packages.RECORD).is_file())
        self.assertTrue((out / 'baseline' / BASELINE_PIN['asset']).is_file())

    def test_altered_candidate_archive_is_refused_on_load(self):
        out = self.dir / 'packages'
        self._prepare(out, self.dir / 'cache')
        (out / 'v2.0.1' / 'autocontroller-v2.0.1.tar.gz').write_bytes(b'changed after preparation')
        with self.assertRaisesRegex(packages.PackageError, 'recorded digest'):
            packages.load_packages(out)

    def test_altered_baseline_archive_is_refused_on_load(self):
        out = self.dir / 'packages'
        self._prepare(out, self.dir / 'cache')
        (out / 'baseline' / BASELINE_PIN['asset']).write_bytes(b'tampered baseline')
        with self.assertRaisesRegex(packages.PackageError, 'recorded digest'):
            packages.load_packages(out)

    def test_missing_record_is_refused(self):
        with self.assertRaisesRegex(packages.PackageError, 'cannot read'):
            packages.load_packages(self.dir / 'nothing-here')

    def test_record_path_outside_layout_is_refused(self):
        out = self.dir / 'packages'
        self._prepare(out, self.dir / 'cache')
        record = json.loads((out / packages.RECORD).read_text(encoding='utf-8'))
        record['candidates'][0]['archive'] = '../escape.tar.gz'
        (out / packages.RECORD).write_text(json.dumps(record), encoding='utf-8')
        with self.assertRaisesRegex(packages.PackageError, 'must be'):
            packages.load_packages(out)

    def test_record_with_symlinked_archive_is_refused(self):
        out = self.dir / 'packages'
        self._prepare(out, self.dir / 'cache')
        target = out / 'v2.0.0' / 'autocontroller-v2.0.0.tar.gz'
        real = out / 'elsewhere.bin'
        real.write_bytes(target.read_bytes())
        target.unlink()
        target.symlink_to(real)
        with self.assertRaisesRegex(packages.PackageError, 'not a regular file'):
            packages.load_packages(out)


class HarnessPackagesSetupTests(TempDirTest):
    """`run --packages` loads and verifies the package set before boot; a failure is recorded in report.json."""

    def test_missing_packages_are_recorded_in_report_and_no_guest_starts(self):
        artifacts = self.dir / 'artifacts'
        cache = self.dir / 'cache'
        base = self.dir / 'base.img'
        base.write_bytes(b'base image')
        entry = {'url': 'https://cloud.debian.org/x.qcow2', 'algorithm': 'sha256', 'digest': 'a' * 64,
                 'format': 'qcow2', 'os_release': {'ID': 'debian', 'VERSION_ID': '13'}}
        with mock.patch.object(harness.fetch, 'ensure_base_image', return_value=base), \
                mock.patch.object(harness.manifest, 'image', return_value=entry), \
                mock.patch.object(harness.qemu, 'resolve_accel', return_value='tcg'), \
                mock.patch.object(harness.vm, 'Guest', side_effect=AssertionError('guest must not start')), \
                mock.patch.object(harness.vm, 'create_overlay', side_effect=AssertionError('no overlay before packages')):
            code = harness.run('debian-13', str(artifacts), str(cache), 'tcg', str(self.dir / 'no-packages'))
        self.assertEqual(code, 1)
        report = json.loads((artifacts / 'report.json').read_text(encoding='utf-8'))
        self.assertEqual(report['overall'], 'failed')
        self.assertEqual([s['name'] for s in report['steps']], ['setup: candidate and baseline packages'])
        self.assertEqual(report['steps'][0]['status'], 'failed')
        self.assertIn('packages.json', report['steps'][0]['detail'])
        self.assertEqual(report['scenario'], 'fresh')

    def test_run_requires_the_packages_argument(self):
        with mock.patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit) as caught:
            harness.main(['run', '--distro', 'debian-13', '--artifacts', str(self.dir / 'a')])
        self.assertEqual(caught.exception.code, 2)


class FreshLifecycleStepOrderTests(unittest.TestCase):
    """The fresh scenario order: packaged install first, the web lifecycle after repeated install, logs last."""

    def test_packaged_release_is_staged_before_any_install_and_no_source_copy_remains(self):
        names = [s.name for s in harness.fresh_steps()]
        self.assertEqual(names[1], 'stage packaged v2.0.0 release archive for tester')
        self.assertLess(names.index('stage packaged v2.0.0 release archive for tester'),
                        names.index('c clean full install'))
        self.assertFalse(any('transfer' in name or 'source tree' in name for name in names))

    def test_web_lifecycle_runs_after_repeated_install_and_before_log_collection(self):
        names = [s.name for s in harness.fresh_steps()]
        i_index = names.index('i repeated install')
        j_index = names.index('j collect logs')
        web = [index for index, name in enumerate(names) if name.startswith('k ')]
        self.assertEqual(len(web), 6)
        self.assertTrue(all(i_index < index < j_index for index in web))
        self.assertEqual(names[web[0]], 'k independence of web, controller and runtime units')
        self.assertEqual(names[web[-1]], 'k web rollback to v2.0.0 through updates/rollback')
        self.assertTrue(harness.fresh_steps()[-1].collect)


class _FakeSsh:
    """Records every guest call. Returns scripted stdout for each call, by the first argv word."""

    def __init__(self, answers=None):
        self.calls = []
        self.answers = answers or {}

    def run(self, user, remote, *, timeout, check=True, stdin=None):
        argv = remote if isinstance(remote, list) else [remote]
        self.calls.append({'user': user, 'argv': list(argv), 'stdin': stdin})
        out = self.answers.get(argv[0], b'')
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr=b'')


class StagedArchiveTests(TempDirTest):
    """step_stage_candidate_release: the guest copy is checked against the load_packages digest before extraction."""

    def _ctx(self, archive_bytes: bytes, recorded_digest: str):
        from vmtest import scenario
        archive = self.dir / 'autocontroller-v2.0.0.tar.gz'
        archive.write_bytes(archive_bytes)
        record = {'tag': 'v2.0.0', 'archive': str(archive), 'sums': '', 'archive_sha256': recorded_digest,
                  'sums_sha256': ''}
        ctx = runner.Context(distro='debian-13', repo_root=ROOT, artifacts=self.dir)
        ctx.data['packages'] = {'commit': 'a' * 40, 'candidates': [record], 'baseline': None}
        return scenario, ctx

    def test_digest_mismatch_in_the_guest_is_refused_before_extraction(self):
        payload = b'release archive bytes\n'
        scenario, ctx = self._ctx(payload, hashlib.sha256(payload).hexdigest())
        ssh = _FakeSsh({'sha256sum': b'0' * 64 + b'  ' + scenario.CANDIDATE_ARCHIVE.encode() + b'\n'})
        ctx.ssh = ssh
        with self.assertRaisesRegex(ScenarioAbort, 'does not match the load_packages digest'):
            scenario.step_stage_candidate_release(ctx)
        self.assertFalse(any(call['argv'][:1] == ['sh'] and 'tar -xzf' in call['argv'][-1] for call in ssh.calls
                             if call['argv'][0] == 'sh'))

    def test_matching_digest_is_extracted_as_tester_into_the_release_dir(self):
        payload = b'release archive bytes\n'
        digest = hashlib.sha256(payload).hexdigest()
        scenario, ctx = self._ctx(payload, digest)
        ssh = _FakeSsh({'sha256sum': digest.encode() + b'  ' + scenario.CANDIDATE_ARCHIVE.encode() + b'\n'})
        ctx.ssh = ssh
        scenario.step_stage_candidate_release(ctx)
        extracts = [c for c in ssh.calls if c['argv'][0] == 'sh' and 'tar -xzf' in c['argv'][-1]]
        self.assertEqual(len(extracts), 1)
        self.assertEqual(extracts[0]['user'], 'tester')
        self.assertIn(scenario.CANDIDATE_RELEASE_DIR, extracts[0]['argv'][-1])
        self.assertEqual({c['user'] for c in ssh.calls}, {'tester'})


class GuestClientRequestShapeTests(unittest.TestCase):
    """vmtest/guest/web_client.py against a local in-process 127.0.0.1 server: request shape and the secret rules."""

    @classmethod
    def setUpClass(cls):
        import http.server
        import importlib.util
        import threading
        spec = importlib.util.spec_from_file_location('web_client', GUEST / 'web_client.py')
        cls.client = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.client)
        cls.seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, status, body, cookie=None):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                if cookie:
                    self.send_header('Set-Cookie', f'autocontroller_session={cookie}; Path=/; HttpOnly')
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                length = int(self.headers.get('Content-Length', 0))
                body = json.loads(self.rfile.read(length) or b'{}')
                cls.seen.append(('POST', self.path, dict(self.headers), body))
                if self.path.endswith('/login'):
                    return self._reply(200, {'csrf_token': 'csrf-value-from-server'}, cookie='cookie-value-from-server')
                if self.path.endswith('/updates/update'):
                    return self._reply(202, {'unit': 'autocontroller-update.service', 'started': True})
                self._reply(404, {'error': 'not_found'})

            def do_GET(self):
                cls.seen.append(('GET', self.path, dict(self.headers), None))
                self._reply(200, {'installed': {'tag': 'v2.0.0'}, 'available': {'tag': 'v2.0.1'}})

        cls.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        type(self).seen.clear()
        self.client.HOST = '127.0.0.1'
        self.client.PORT = self.port

    def test_update_posts_the_tag_with_csrf_cookie_and_json_type(self):
        session = self.client.Session()
        session.sign_in('correct-horse-battery')
        status, body = session.request('POST', '/api/v1/updates/update', {'tag': 'v2.0.1'})
        self.assertEqual((status, body['unit']), (202, 'autocontroller-update.service'))
        method, path, headers, sent = type(self).seen[-1]
        self.assertEqual((method, path, sent), ('POST', '/api/v1/updates/update', {'tag': 'v2.0.1'}))
        self.assertEqual(headers.get('Content-Type'), 'application/json')
        self.assertEqual(headers.get('X-CSRF-Token'), 'csrf-value-from-server')
        self.assertEqual(headers.get('Cookie'), 'autocontroller_session=cookie-value-from-server')

    def test_get_is_limited_to_the_allowlisted_read_paths(self):
        with self.assertRaisesRegex(self.client.ClientError, 'not allowed'):
            self.client.cmd_get('/api/v1/updates/update')

    def test_secrets_never_appear_in_argv_or_in_the_printed_result(self):
        argv = ['update', '--tag', 'v2.0.1']
        secret = 'correct-horse-battery'
        self.assertNotIn(secret, ' '.join(argv))
        with mock.patch.object(self.client, 'read_password', return_value=secret), \
                mock.patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(self.client.main(argv), 0)
        printed = out.getvalue()
        self.assertNotIn(secret, printed)
        self.assertNotIn('csrf-value-from-server', printed)
        self.assertNotIn('cookie-value-from-server', printed)

    def test_short_password_is_refused_before_any_request(self):
        with mock.patch('sys.stdin', io.StringIO('short\n')):
            with self.assertRaisesRegex(self.client.ClientError, 'shorter'):
                self.client.read_password()


class ScenarioSecretHandlingTests(TempDirTest):
    """The web steps pass the password on stdin only, and step details carry no secret."""

    def test_generated_password_goes_on_stdin_and_never_in_argv(self):
        from vmtest import scenario_fresh
        ctx = runner.Context(distro='debian-13', repo_root=ROOT, artifacts=self.dir)
        ssh = _FakeSsh({'python3': json.dumps({'authenticated': True}).encode()})
        # The token file exists before setup and is gone after it: answered by the command text.
        answers = iter([b'yes\n', b'no\n'])
        original_run = ssh.run

        def run(user, remote, **kwargs):
            if isinstance(remote, list) and remote[:1] == ['sh']:
                return subprocess.CompletedProcess(remote, 0, stdout=next(answers), stderr=b'')
            return original_run(user, remote, **kwargs)

        ssh.run = run
        ctx.ssh = ssh
        detail = scenario_fresh.step_web_sign_in(ctx)
        password = ctx.data['web_password']
        setup = [c for c in ssh.calls if c['argv'][:2] == ['python3', scenario_fresh.CLIENT]]
        self.assertEqual(len(setup), 1)
        self.assertEqual(setup[0]['stdin'], (password + '\n').encode())
        self.assertFalse(any(password in ' '.join(c['argv']) for c in ssh.calls))
        self.assertNotIn(password, detail)


def _status_doc(action, status, started, unit, *, lock=False, installed='v2.0.0'):
    """A GET updates/status body with the fields cmd_poll reads (the web view in management._redacted_record)."""
    return {'installed': {'tag': installed}, 'rollback': None, 'update_unit': {'state': unit},
            'lock_held': lock, 'transition_pending': False,
            'record': {'action': action, 'status': status, 'from': None, 'to': None, 'message': '',
                       'started': started, 'finished': started + 1}}


class _ScriptedShowSsh:
    """Answers `systemctl --user show <unit> -p ActiveState` from a per-call script of (returncode, stdout)."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    def run(self, user, remote, *, timeout, check=True, stdin=None):
        self.calls += 1
        rc, out = self.script.pop(0) if self.script else (255, b'')
        return subprocess.CompletedProcess(remote, rc, stdout=out, stderr=b'ssh: connect failed')


class TransientUnitReadTests(TempDirTest):
    """R2: a failed systemctl read is not 'not loaded'; the post-terminal check is a bounded wait."""

    def _ctx(self, ssh):
        from vmtest import scenario_fresh
        ctx = runner.Context(distro='debian-13', repo_root=ROOT, artifacts=self.dir)
        ctx.ssh = ssh
        ctx.data['wait_factor'] = 1
        return scenario_fresh, ctx

    def test_failed_read_is_an_error_not_a_quiet_unloaded_unit(self):
        scenario_fresh, ctx = self._ctx(_ScriptedShowSsh([(255, b'')]))
        with self.assertRaisesRegex(ScenarioAbort, 'state is unknown'):
            scenario_fresh._transient_loaded(ctx)

    def test_empty_successful_read_is_also_unknown(self):
        scenario_fresh, ctx = self._ctx(_ScriptedShowSsh([(0, b'\n')]))
        with self.assertRaisesRegex(ScenarioAbort, 'state is unknown'):
            scenario_fresh._transient_loaded(ctx)

    def test_loaded_and_unloaded_states_are_read_as_given(self):
        scenario_fresh, ctx = self._ctx(_ScriptedShowSsh([(0, b'active\n'), (0, b'inactive\n')]))
        self.assertTrue(scenario_fresh._transient_loaded(ctx))
        self.assertFalse(scenario_fresh._transient_loaded(ctx))

    def test_post_terminal_check_waits_for_unload_and_aborts_on_a_failed_read(self):
        # The unit is still loaded for two polls, then unloads: the bounded wait accepts it.
        scenario_fresh, ctx = self._ctx(_ScriptedShowSsh([(0, b'deactivating\n'), (0, b'active\n'), (0, b'inactive\n')]))
        with mock.patch.object(scenario_fresh.time, 'sleep'):
            scenario_fresh._wait(ctx, lambda: not scenario_fresh._transient_loaded(ctx), 60, 'unload')
        self.assertEqual(ctx.ssh.calls, 3)
        # A failed read during the wait aborts at once; it is not taken as unloaded.
        scenario_fresh, ctx = self._ctx(_ScriptedShowSsh([(0, b'active\n'), (255, b'')]))
        with mock.patch.object(scenario_fresh.time, 'sleep'), \
                self.assertRaisesRegex(ScenarioAbort, 'state is unknown'):
            scenario_fresh._wait(ctx, lambda: not scenario_fresh._transient_loaded(ctx), 60, 'unload')


class MainPidTests(TempDirTest):
    """R3: an expected-active unit must report a positive integer MainPID; '' and '0' are refused."""

    def _pid(self, rc, out):
        from vmtest import scenario_fresh
        ctx = runner.Context(distro='debian-13', repo_root=ROOT, artifacts=self.dir)
        ctx.ssh = _ScriptedShowSsh([(rc, out)])
        return scenario_fresh._main_pid(ctx, 'autocontroller.service')

    def test_positive_pid_is_returned_as_an_int(self):
        self.assertEqual(self._pid(0, b'4242\n'), 4242)

    def test_empty_value_is_refused(self):
        with self.assertRaisesRegex(ScenarioAbort, 'no positive MainPID'):
            self._pid(0, b'\n')

    def test_zero_pid_is_refused(self):
        with self.assertRaisesRegex(ScenarioAbort, 'no positive MainPID'):
            self._pid(0, b'0\n')

    def test_failed_read_is_refused_even_with_empty_output(self):
        with self.assertRaisesRegex(ScenarioAbort, 'no positive MainPID'):
            self._pid(255, b'')


class ControllerReadyTests(TempDirTest):
    """R4: readiness is active + no failure marker + ready.json for this PID + memory ok, not an absent marker alone."""

    def _ready(self, answers):
        from vmtest import scenario_fresh
        ctx = runner.Context(distro='debian-13', repo_root=ROOT, artifacts=self.dir)
        ctx.ssh = _ReadySsh(answers)
        return scenario_fresh._ready(ctx)

    def test_active_without_marker_and_memory_ok_is_ready(self):
        self.assertTrue(self._ready({'active': True, 'marker': False, 'memory': (0, b'{"status": "ok"}')}))

    def test_absent_marker_alone_is_not_readiness(self):
        self.assertFalse(self._ready({'active': False, 'marker': False, 'memory': (0, b'{"status": "ok"}')}))

    def test_missing_or_stale_ready_file_is_not_ready(self):
        for ready in (b'', b'{"schema": 1, "pid": 41}'):  # not published yet; published by an earlier process
            with self.subTest(ready=ready):
                self.assertFalse(self._ready({'active': True, 'marker': False, 'ready': ready,
                                              'memory': (0, b'{"status": "ok"}')}))

    def test_failure_marker_present_is_not_ready(self):
        self.assertFalse(self._ready({'active': True, 'marker': True, 'memory': (0, b'{"status": "ok"}')}))

    def test_memory_not_ok_or_failed_is_not_ready(self):
        self.assertFalse(self._ready({'active': True, 'marker': False, 'memory': (0, b'{"status": "degraded"}')}))
        self.assertFalse(self._ready({'active': True, 'marker': False, 'memory': (1, b'{"status": "ok"}')}))


class _ReadySsh:
    """Answers the three readiness reads: the unit state, the failure marker and the memory health."""

    def __init__(self, answers):
        self.answers = answers

    def run(self, user, remote, *, timeout, check=True, stdin=None):
        argv = list(remote)
        if 'MainPID' in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=b'42\n', stderr=b'')
        if 'ready.json' in ' '.join(argv):
            return subprocess.CompletedProcess(argv, 0, stdout=self.answers.get('ready', b'{"schema": 1, "pid": 42}'),
                                               stderr=b'')
        if argv[:3] == ['systemctl', '--user', 'show']:
            return subprocess.CompletedProcess(argv, 0, stdout=b'active\n' if self.answers['active'] else b'failed\n',
                                               stderr=b'')
        if 'failure' in ' '.join(argv):
            return subprocess.CompletedProcess(argv, 0, stdout=b'yes\n' if self.answers['marker'] else b'no\n',
                                               stderr=b'')
        rc, out = self.answers['memory']
        return subprocess.CompletedProcess(argv, rc, stdout=out, stderr=b'')


class _LaunchSsh:
    """A guest whose clock advances on every call and whose run starts at once on the POST, as a fast guest does.
    The transient unit stays loaded for one read after the terminal record."""

    def __init__(self):
        self.now = 1000
        self.started = None
        self.unit_reads = [b'deactivating\n', b'inactive\n']
        self.poll_argv = None

    def run(self, user, remote, *, timeout, check=True, stdin=None):
        argv, text = list(remote), ' '.join(remote)
        self.now += 1
        out = b''
        if argv[0] == 'date':
            out = b'%d\n' % self.now
        elif argv[0] == 'python3' and argv[2] == 'rollback':
            self.started = self.now + 0.5
            out = b'{"http": 202}'
        elif argv[0] == 'python3' and argv[2] == 'poll':
            self.poll_argv = argv
            out = b'{"terminal": true, "record": "completed", "installed": {"tag": "v2.0.0"}}'
        elif 'action.json' in text:
            out = json.dumps({'schema': 1, 'action': 'rollback', 'started': self.started}).encode()
        elif 'VERSION' in text:
            out = b'{"tag": "v2.0.0"}'
        elif 'autocontroller-update.service' in argv:
            out = self.unit_reads.pop(0)
        elif argv[:3] == ['systemctl', '--user', 'show']:
            out = b'active\n'
        elif 'test -e' in text:
            out = b'no\n'
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr=b'')


class LaunchAndWaitTests(TempDirTest):
    """The step itself: the guest clock is read before the POST, and the unload check waits (R1, R2)."""

    def test_run_that_starts_with_the_post_is_accepted_and_the_unload_is_awaited(self):
        from vmtest import scenario_fresh
        ctx = runner.Context(distro='debian-13', repo_root=ROOT, artifacts=self.dir)
        ctx.ssh = _LaunchSsh()
        ctx.data.update(wait_factor=1, web_password='x' * 16)
        clock = iter(range(0, 100000, 50))  # each host clock read is 50 s later: a missed start hits the bound at once
        with mock.patch.object(scenario_fresh.time, 'sleep'), \
                mock.patch.object(scenario_fresh.time, 'monotonic', lambda: next(clock)):
            scenario_fresh._launch_and_wait(ctx, ('rollback',), 'v2.0.0', action='rollback')
        since = float(ctx.ssh.poll_argv[ctx.ssh.poll_argv.index('--since') + 1])
        self.assertLess(since, ctx.ssh.started)
        self.assertEqual(ctx.ssh.unit_reads, [])


class PollLaunchTests(unittest.TestCase):
    """cmd_poll reads only this launch's terminal record: matching action, start at or after `since`, and a transient
    unit that is no longer loaded. A local 127.0.0.1 server replays a scripted status sequence; an exhausted script is
    a 500, so a poll that never finds the terminal record fails at once instead of waiting."""

    @classmethod
    def setUpClass(cls):
        import http.server
        import importlib.util
        import threading
        spec = importlib.util.spec_from_file_location('web_client_poll', GUEST / 'web_client.py')
        cls.client = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.client)
        cls.script = []
        cls.gets = 0

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, status, body, cookie=None):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                if cookie:
                    self.send_header('Set-Cookie', f'autocontroller_session={cookie}; Path=/; HttpOnly')
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                length = int(self.headers.get('Content-Length', 0))
                self.rfile.read(length)
                self._reply(200, {'csrf_token': 'csrf-poll'}, cookie='cookie-poll')

            def do_GET(self):
                cls.gets += 1
                if not cls.script:
                    return self._reply(500, {'error': 'script_exhausted'})
                self._reply(200, cls.script.pop(0))

        cls.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        type(self).script = []
        type(self).gets = 0
        self.client.HOST = '127.0.0.1'
        self.client.PORT = self.server.server_address[1]

    def _poll(self, action, since):
        with mock.patch.object(self.client, 'POLL_INTERVAL', 0), \
                mock.patch('sys.stdin', io.StringIO('correct-horse-battery\n')):
            return self.client.cmd_poll(900, action, since)

    def test_stale_completed_update_is_not_the_rollback_result(self):
        # The launch of the rollback is at `since` (guest clock, before the POST). The update record from an earlier
        # run is `completed` and already on disk when the poll starts; it must not end the poll.
        type(self).script = [
            _status_doc('update', 'completed', 900.0, 'inactive', installed='v2.0.1'),
            _status_doc('rollback', 'running', 1001.0, 'activating', lock=True, installed='v2.0.1'),
            _status_doc('rollback', 'running', 1001.0, 'active', lock=True, installed='v2.0.1'),
            _status_doc('rollback', 'completed', 1001.0, 'inactive', installed='v2.0.0'),
        ]
        result = self._poll('rollback', 1000.0)
        self.assertTrue(result['terminal'])
        self.assertEqual(result['record'], 'completed')
        self.assertEqual(result['installed'], {'tag': 'v2.0.0'})
        self.assertEqual(type(self).gets, 4, 'the poll returned before the rollback record was terminal')

    def test_completed_record_is_not_terminal_while_the_transient_unit_is_loaded(self):
        type(self).script = [
            _status_doc('rollback', 'completed', 1001.0, 'active'),
            _status_doc('rollback', 'completed', 1001.0, 'deactivating'),
            _status_doc('rollback', 'completed', 1001.0, 'inactive'),
        ]
        result = self._poll('rollback', 1000.0)
        self.assertTrue(result['terminal'])
        self.assertEqual(type(self).gets, 3, 'a loaded transient unit was reported as terminal')
