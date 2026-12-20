"""#127 V2 sub-slice 2c: update-safety state copy, restore on failed qualification, rollback --restore-state, recover rules.

Built on tests/test_lifecycle_update.Base (real release archives, FakeService, virtual clock). Nothing touches systemctl,
the network, the real HOME or the real user unit dir.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
import lifecycle as lc  # noqa: E402
from test_lifecycle_update import Base  # noqa: E402


class TransientUnitAndLockRefusalTest(Base):
    """Decision 1: a loaded apply/onboarding unit and a held lifecycle.lock refuse before anything is stopped."""

    def assert_nothing_stopped(self):
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_loaded_apply_unit_refuses_update_before_any_stop(self):
        self.world.transient_states[f'{lc.APPLY_UNIT}.service'] = 'active'
        with self.assertRaisesRegex(lc.LifecycleError, 'autocontroller-apply.service is active'):
            self.update()
        self.assert_nothing_stopped()

    def test_loaded_onboarding_unit_refuses_rollback_before_any_stop(self):
        self.update()  # a previous release now exists for rollback
        self.service.verbs.clear()
        self.world.transient_states[f'{lc.ONBOARDING_UNIT}.service'] = 'activating'
        with self.assertRaisesRegex(lc.LifecycleError, 'autocontroller-onboarding.service is activating'):
            self.rollback()
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.tag(), 'v1.1.0')

    def test_unreadable_transient_unit_state_refuses_fail_closed(self):
        def unreadable(unit=lc.UNIT, timeout=120):
            if unit != lc.UNIT:
                raise lc.LifecycleError('systemctl show exited 1; the unit state is unknown')
            return self.service.unit_state()
        lc.unit_state = unreadable
        with self.assertRaisesRegex(lc.LifecycleError, 'unit state is unknown'):
            self.update()
        self.assert_nothing_stopped()

    def test_inactive_transient_units_do_not_block_update(self):
        self.update()
        self.assertEqual(self.world.tag(), 'v1.1.0')

    def test_open_current_store_refuses_while_lifecycle_lock_is_held(self):
        with lc.locked(self.world.install / lc.LIFECYCLE_LOCK, blocking=True):
            with self.assertRaisesRegex(lc.LifecycleError, 'lifecycle.lock is held'):
                lc.open_current_store(self.world.install, what='roles')

    def test_open_current_store_is_not_refused_when_no_lock_is_held(self):
        # Without a database the call takes the create path; the refusal must not be the lock message.
        try:
            lc.open_current_store(self.world.install, what='roles')
        except lc.LifecycleError as exc:
            self.assertNotIn('lifecycle.lock is held', str(exc))


if __name__ == '__main__':
    unittest.main()
