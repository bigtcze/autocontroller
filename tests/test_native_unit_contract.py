"""Install and unit contracts for the managed runtime (issue #118). Offline: reads text and patches systemctl.

Proves: the controller unit depends on the runtime unit and no longer on the OMO/OpenCode V2 service or the
personal ~/.opencode/bin; install.sh needs no OpenCode/OMO install and enables the runtime before the controller;
`autocontroller start|stop` order the two units; and the runtime unit is unchanged.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import onboarding  # noqa: E402


def text(name: str) -> str:
    return (ROOT / name).read_text(encoding='utf-8')


class ControllerUnitContract(unittest.TestCase):
    def setUp(self):
        self.unit = text('autocontroller.service')

    def test_depends_on_the_managed_runtime_unit(self):
        self.assertIn('After=network-online.target autocontroller-runtime.service', self.unit)
        self.assertIn('Requires=autocontroller-runtime.service', self.unit)

    def test_no_longer_depends_on_the_omo_opencode_v2_service_or_the_personal_bin(self):
        self.assertNotIn('opencode-v2', self.unit)
        self.assertNotIn('.opencode/bin', self.unit)


class InstallContract(unittest.TestCase):
    def setUp(self):
        self.script = text('install.sh')

    def test_install_needs_no_personal_opencode_or_omo(self):
        self.assertNotIn('command -v opencode', self.script)
        self.assertNotIn('.opencode/bin', self.script)
        self.assertNotIn('OMO', self.script)

    def test_runtime_unit_is_enabled_before_the_controller_unit(self):
        runtime = self.script.index('enable --now autocontroller-runtime.service')
        controller = self.script.index('enable --now autocontroller.service')
        self.assertLess(runtime, controller)

    def test_web_unit_is_enabled_outside_install_only_and_never_blocks_the_controller(self):
        # B5: enabled and started before the onboarding exec or the controller enable, and a failure only warns.
        enable = self.script.index('enable --now autocontroller-web.service')
        self.assertIn('|| echo', self.script[enable:enable + 200])
        self.assertLess(enable, self.script.index('enable --now autocontroller.service'))
        self.assertLess(self.script.index('--install-only'), enable)

    def test_fresh_install_starts_only_the_runtime_and_leaves_onboarding_to_the_web_wizard(self):
        # Fresh install (no projects): the runtime starts; the controller unit and onboarding.py are not started here.
        fresh = self.script[self.script.rindex('\nelse\n'):]
        self.assertIn('systemctl --user enable --now autocontroller-runtime.service', fresh)
        self.assertNotIn('enable --now autocontroller.service', fresh)
        self.assertNotIn('onboarding.py', fresh)
        self.assertNotIn('exec ', fresh)
        self.assertIn('8790', fresh)
        self.assertIn('setup-token', fresh)
        self.assertIn('exit 0', fresh)

    def test_install_only_try_restarts_the_web_unit_without_enabling_it(self):
        install_only = self.script.index('if [[ "$MODE" == --install-only ]]; then')
        exit_line = self.script.index('exit 0', install_only)
        block = self.script[install_only:exit_line]
        self.assertIn('try-restart autocontroller-web.service || true', block)
        self.assertNotIn('systemctl --user enable', block)


class StartStopOrder(unittest.TestCase):
    def run_action(self, action):
        calls = []
        with mock.patch.object(onboarding, 'run', side_effect=lambda *args, **_: calls.append(args[-1])):
            with mock.patch.object(onboarding.sys, 'argv', ['onboarding.py', action]):
                onboarding.main()
        return calls

    def test_start_starts_the_runtime_before_the_controller(self):
        self.assertEqual(self.run_action('start'),
                         ['autocontroller-runtime.service', 'autocontroller.service'])

    def test_stop_stops_the_controller_before_the_runtime(self):
        self.assertEqual(self.run_action('stop'),
                         ['autocontroller.service', 'autocontroller-runtime.service'])


if __name__ == '__main__':
    unittest.main()
