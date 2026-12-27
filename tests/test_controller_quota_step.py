"""Main-loop shared AI availability tick: the pure ``shared_quota_step`` helper (issue #152 slice B).

Offline: a fake coordinator records ticks and answers ``submission_due``; no OpenCode, no sleeps, no real state.
"""
import importlib.util
from pathlib import Path
import sqlite3
import unittest

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import controller_db  # noqa: F401  (puts the repository root on sys.path, as the other tests do)
import storage

SPEC = importlib.util.spec_from_file_location("quota_step_controller",
                                              str(Path(__file__).resolve().parents[1] / "autonomy-controller.py"))
m = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)
import controller_base  # noqa: E402
import controller_quota  # noqa: E402

POLL = controller_base.QUOTA_POLL_SECONDS
NOW = 1_000.0


class FakeQuota:
    def __init__(self, due=False, status="retry-ready", due_error=None):
        self.due = due
        self.status = status
        self.due_error = due_error
        self.ticks = 0

    def submission_due(self):
        if self.due_error is not None:
            raise self.due_error
        return self.due

    def tick(self, adapter, *, allow_mutation):
        self.ticks += 1
        return self.status


def step(quota, *, next_check=NOW + POLL, previous="clear", now=NOW):
    return controller_quota.shared_quota_step(quota, object(), next_check=next_check, now=now,
                               allow_mutation=lambda: True, previous_status=previous)


class SharedQuotaStepTests(unittest.TestCase):
    def test_due_submission_ticks_early_after_an_allowed_status(self):
        for previous in ("clear", "retry-ready", "recreated", "cleared", "blocked", "retry-wait",
                         "technical-wait", "quota-wait", "submitted", None):
            with self.subTest(previous=previous):
                quota = FakeQuota(due=True, status="submitted")
                next_check, status = step(quota, previous=previous)
                self.assertEqual(status, "submitted")
                self.assertEqual(quota.ticks, 1)
                self.assertEqual(next_check, NOW + POLL, "an early tick restarts the cadence")

    def test_not_due_and_before_cadence_does_not_tick(self):
        quota = FakeQuota(due=False)
        next_check, status = step(quota, previous="clear")
        self.assertIsNone(status)
        self.assertEqual(quota.ticks, 0)
        self.assertEqual(next_check, NOW + POLL)

    def test_due_submission_does_not_tick_early_after_uncertain_draining_or_unavailable(self):
        for previous in sorted(controller_quota.QUOTA_NO_EARLY_TICK):
            with self.subTest(previous=previous):
                quota = FakeQuota(due=True)
                next_check, status = step(quota, previous=previous)
                self.assertIsNone(status, "a due submission waits for the normal cadence after this status")
                self.assertEqual(quota.ticks, 0)
                self.assertEqual(next_check, NOW + POLL)

    def test_the_no_early_tick_set_is_exactly_the_specified_statuses(self):
        self.assertEqual(controller_quota.QUOTA_NO_EARLY_TICK,
                         frozenset({"active", "uncertain", "draining", "terminal-uncertain", "stale", "state unavailable"}))

    def test_cadence_always_ticks_even_after_an_uncertain_status_and_nothing_due(self):
        for previous in sorted(controller_quota.QUOTA_NO_EARLY_TICK) + ["clear"]:
            with self.subTest(previous=previous):
                quota = FakeQuota(due=False, status="uncertain")
                next_check, status = step(quota, next_check=NOW, previous=previous)
                self.assertEqual(status, "uncertain")
                self.assertEqual(quota.ticks, 1)
                self.assertEqual(next_check, NOW + POLL)

    def test_cadence_ticks_when_due_too_after_an_uncertain_status(self):
        quota = FakeQuota(due=True, status="uncertain")
        _, status = step(quota, next_check=NOW, previous="uncertain")
        self.assertEqual(status, "uncertain")
        self.assertEqual(quota.ticks, 1)

    def test_storage_error_from_submission_due_is_reported_not_raised(self):
        for error in (storage.StorageError("locked"), sqlite3.Error("busy"), OSError("gone")):
            with self.subTest(error=type(error).__name__):
                quota = FakeQuota(due_error=error)
                next_check, status = step(quota, next_check=NOW + POLL, previous="clear")
                self.assertEqual(status, "state unavailable")
                self.assertEqual(quota.ticks, 0)
                self.assertEqual(next_check, NOW + POLL)

    def test_storage_error_from_tick_is_reported_not_raised(self):
        class Failing(FakeQuota):
            def tick(self, adapter, *, allow_mutation):
                raise storage.StorageError("locked")

        next_check, status = step(Failing(due=True), next_check=NOW, previous="clear")
        self.assertEqual(status, "state unavailable")
        self.assertEqual(next_check, NOW + POLL)


if __name__ == "__main__":
    unittest.main()
