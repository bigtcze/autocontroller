"""A git checkout is never a release install target: update, rollback, uninstall and recover refuse it up front.

install.sh run in place (SOURCE == TARGET) leaves a checkout whose web/ holds sources and node_modules beside the
program files. update, rollback and uninstall replace or remove every declared program dir, so on a checkout they
would delete or overwrite that tree. The refusal happens before the confirmation, before any stop and before any
change. A separate install root (no .git) keeps working. Offline: the in-process World and fake service only.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import lifecycle as lc  # noqa: E402
import lifecycle_removal  # noqa: E402
from test_lifecycle_update import Base, REPO  # noqa: E402
from test_lifecycle_uninstall import UninstallBase  # noqa: E402


def _make_checkout(install: Path):
    """Turn an installed tree into a git working tree: a .git entry plus the checkout's own web/ sources."""
    (install / '.git').mkdir()
    (install / '.git' / 'HEAD').write_text('ref: refs/heads/main\n', encoding='utf-8')
    (install / 'web' / 'src').mkdir(parents=True)
    (install / 'web' / 'src' / 'main.tsx').write_text('// the checkout source\n', encoding='utf-8')
    (install / 'web' / 'node_modules' / 'pkg').mkdir(parents=True)
    (install / 'web' / 'node_modules' / 'pkg' / 'index.js').write_text('module.exports = 1\n', encoding='utf-8')


class CheckoutUpdateTest(Base):
    def setUp(self):
        super().setUp()
        _make_checkout(self.world.install)
        self.before = sorted(str(p.relative_to(self.world.install)) for p in self.world.install.rglob('*'))

    def test_update_refuses_a_checkout_before_any_stop_or_prompt(self):
        prompts = []
        with self.assertRaisesRegex(lc.LifecycleError, 'is a git checkout'):
            lc.update(self.world.install, REPO, **self.world.update_kw(ask=lambda p: prompts.append(p) or 'y'))
        self.assertEqual(prompts, [], 'the refusal must come before the confirmation')
        self.assertEqual(self.service.verbs, [], 'the service must not be stopped')

    def test_update_refusal_leaves_the_checkout_tree_unchanged(self):
        with self.assertRaises(lc.LifecycleError):
            self.update()
        after = sorted(str(p.relative_to(self.world.install)) for p in self.world.install.rglob('*'))
        self.assertEqual(after, self.before)
        self.assertEqual((self.world.install / 'web' / 'src' / 'main.tsx').read_text(), '// the checkout source\n')
        self.assertTrue((self.world.install / 'web' / 'node_modules' / 'pkg' / 'index.js').exists())


class CheckoutRollbackTest(Base):
    def test_rollback_refuses_a_checkout_before_any_stop_or_prompt(self):
        # A real previous release exists, so the only thing refusing is the checkout guard.
        self.update()
        _make_checkout(self.world.install)
        prompts = []
        self.service.verbs.clear()
        with self.assertRaisesRegex(lc.LifecycleError, 'is a git checkout'):
            lc.rollback(self.world.install, **self.world.rollback_kw(ask=lambda p: prompts.append(p) or 'y'))
        self.assertEqual(prompts, [])
        self.assertEqual(self.service.verbs, [])
        self.assertTrue((self.world.install / 'web' / 'src' / 'main.tsx').exists())


class CheckoutRecoverTest(Base):
    def test_recover_refuses_a_checkout_before_any_change(self):
        _make_checkout(self.world.install)
        with self.assertRaisesRegex(lc.LifecycleError, 'is a git checkout'):
            lc.recover(self.world.install, yes=True, environ={}, sleep=self.world.answering_sleep,
                       clock=self.world.clock)
        self.assertEqual(self.service.verbs, [])
        self.assertTrue((self.world.install / 'web' / 'src' / 'main.tsx').exists())


class CheckoutUninstallTest(UninstallBase):
    def test_uninstall_refuses_a_checkout_before_the_prompt_stop_or_any_removal(self):
        _make_checkout(self.world.install)
        prompts = []
        with self.assertRaisesRegex(lc.LifecycleError, 'is a git checkout'):
            self.uninstall(yes=True, ask=lambda p: prompts.append(p) or 'y')
        self.assertEqual(prompts, [], 'the refusal must come before the confirmation')
        self.assertEqual(self.service.verbs, [])
        self.assertFalse(any(call[0] == 'systemctl' for call in self.calls))
        self.assertTrue((self.world.install / 'web' / 'src' / 'main.tsx').exists())
        self.assertTrue((self.world.install / 'skills').exists())

    def test_purge_on_a_checkout_is_refused_before_the_typed_word(self):
        _make_checkout(self.world.install)
        prompts = []
        with self.assertRaisesRegex(lc.LifecycleError, 'is a git checkout'):
            self.uninstall(purge=True, ask=lambda p: prompts.append(p) or lifecycle_removal.PURGE_WORD)
        self.assertEqual(prompts, [], 'the checkout refusal must come before even the purge word prompt')


class SeparateInstallRootStillWorksTest(Base):
    def test_update_of_a_root_without_git_still_installs(self):
        # The guard is only for a working tree: a release install root (no .git) updates exactly as before.
        self.assertFalse((self.world.install / '.git').exists())
        self.assertIn('updated', self.update())
        self.assertEqual(self.world.tag(), 'v1.1.0')


class SeparateInstallRootUninstallTest(UninstallBase):
    def test_uninstall_of_a_root_without_git_still_removes_program_files(self):
        self.assertFalse((self.world.install / '.git').exists())
        result, _ = self.uninstall(yes=True)
        self.assertIn('uninstalled program files', result)
        self.assertFalse((self.world.install / 'skills').exists())


if __name__ == '__main__':
    unittest.main()
