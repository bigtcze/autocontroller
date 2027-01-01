"""Issue #357 step 4 and its review defects: real-worker activity regression tests.

Each test drives the real ``ProjectWorker.one_iteration()`` (which publishes the record once per pass) over the admission
harness (tests/test_admission_and_authority.ControllerCase). GitHub, the agent and git are the harness's existing offline
seams; nothing calls the network or a real runtime. The assertions read the published activity.json the way the status
reader does, so they cover the worker write side end to end."""

from __future__ import annotations

import json
import time
import unittest

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import controller_activity  # noqa: E402
import controller_github  # noqa: E402

from test_admission_and_authority import (  # noqa: E402
    OTHER,
    ControllerCase,
    board_item,
    issue_url,
    renovate_pr,
)


def published_items(case) -> list[dict]:
    """The items of the record the last pass published, as the status reader sees them."""
    path = case.w.state.state_home / "projects" / case.w.state.name / controller_activity.FILE
    return json.loads(path.read_text(encoding="utf-8"))["items"]


def published_codes(case) -> list[str]:
    return [item["code"] for item in published_items(case)]


class DefectThreeCiAssessmentCode(ControllerCase):
    """Defect 3: a code-phase agent run that assesses a CI wait is the CI assessment, not implementation."""

    def test_a_ci_assessment_run_is_recorded_as_task_ci_assessment(self):
        self.items.return_value = [board_item(OTHER)]
        self.gh_json.side_effect = self.activity_only_fixture
        self.p(controller_github, "linked_issue_pr", return_value=None)
        self.w.state.save_checkpoint(
            {
                "kind": "issue",
                "number": OTHER,
                "url": issue_url(OTHER),
                "phase": "code",
                "ci_assessing": True,
                "started": time.time(),
            }
        )
        during = {}

        def agent(*args, **kwargs):
            during["codes"] = published_codes(self)  # the record a reader sees while the run is in progress
            return (0, "AUTOCONTROLLER_NO_ACTION")

        self.agent.side_effect = agent
        self.w.one_iteration()
        self.assertIn("task_ci_assessment", during["codes"])
        self.assertNotIn("task_implementation", during["codes"])


class RenovateCiHoldWorker(ControllerCase):
    """A Renovate PR waiting for CI holds backlog selection, with no checkpoint. The hold is reached only with an
    actionable backlog Issue (the hold sits inside the backlog step), so one is given here."""

    def setUp(self):
        super().setUp()
        self.items.return_value = [board_item(OTHER)]
        self.w._renovate_wait_deadline = None
        self.w._renovate_pending = False
        self.p(self.w.state.project, "active_items", return_value=[board_item(OTHER)])
        self.gh_json.side_effect = self.activity_only_fixture

    def test_hold_is_named_then_clears_when_the_wait_expires(self):
        pending = renovate_pr(8)
        self.renovate.side_effect = lambda *a, **k: [pending]
        self.p(controller_github, "pr_data", return_value=pending)
        self.p(self.w.gates, "renovate_route", return_value="pending")
        self.w.one_iteration()
        self.assertIn("renovate_ci_hold", published_codes(self))
        # The window lapses deterministically (the monotonic deadline is moved into the past, no sleep). Past the
        # limit the worker proceeds to backlog selection, so no hold is named any more.
        self.w._renovate_wait_deadline = time.monotonic() - 1
        self.w.one_iteration()
        self.assertNotIn("renovate_ci_hold", published_codes(self))

    def test_hold_does_not_survive_a_completed_ci_run(self):
        pending = renovate_pr(8)
        self.renovate.side_effect = lambda *a, **k: [pending]
        self.p(controller_github, "pr_data", return_value=pending)
        self.p(self.w.gates, "renovate_route", return_value="pending")
        self.w.one_iteration()
        self.assertIn("renovate_ci_hold", published_codes(self))
        # CI completes: the PR is no longer pending, so the next pass records no hold.
        self.renovate.side_effect = lambda *a, **k: []
        self.w.one_iteration()
        self.assertNotIn("renovate_ci_hold", published_codes(self))


class FinishedStepLeavesNoItem(ControllerCase):
    """Defect 4: an item of a step that has returned is dropped. Without this, the record published at pass end keeps
    `selecting` after the selection returned, and `task_implementation` after a failed agent run (where it then reads
    as Implementing for a 900 s retry)."""

    def test_selecting_is_not_in_the_record_after_the_selection_returned(self):
        self.items.return_value = [board_item(OTHER)]
        self.gh_json.side_effect = self.activity_only_fixture
        self.p(self.w.selection, "select_next_issue", return_value=None)
        self.w.one_iteration()
        self.assertNotIn("selecting", published_codes(self))

    def test_a_failed_agent_run_does_not_keep_implementing_in_the_record(self):
        self.items.return_value = [board_item(OTHER)]
        self.gh_json.side_effect = self.activity_only_fixture
        self.p(controller_github, "linked_issue_pr", return_value=None)
        self.agent.return_value = (1, "")  # the run fails: the worker schedules a retry
        self.w._cycle("issue", OTHER, issue_url(OTHER), board_item(OTHER))
        self.assertNotIn("task_implementation", published_codes(self))


class PendingRenovatePrIsNotIdle(ControllerCase):
    """Defect 7: with no backlog to hold, a Renovate PR still waiting for CI is named, never reported as idle."""

    def test_idle_pass_with_a_pending_renovate_pr_names_the_pr(self):
        pending = renovate_pr(8)
        self.items.return_value = []
        self.renovate.side_effect = lambda *a, **k: [pending]
        self.p(controller_github, "pr_data", return_value=pending)
        self.p(self.w.gates, "renovate_route", return_value="pending")
        self.w.one_iteration()
        items = published_items(self)
        self.assertNotIn("idle", [item["code"] for item in items])
        pr = next(item for item in items if item["code"] == "renovate_pr_checks")
        self.assertEqual((pr["kind"], pr["number"]), ("renovate", 8))
        self.assertEqual(pr["url"], pending["html_url"])
        self.assertEqual(pr["title"], pending.get("title"))

    def test_idle_pass_without_a_pending_pr_is_still_idle(self):
        self.items.return_value = []
        self.p(self.w.release, "release_step", return_value=None)  # release reads GitHub releases: not under test here
        self.w.one_iteration()
        self.assertIn("idle", published_codes(self))


class RecordPublishedBeforeAgentRun(ControllerCase):
    """The record is published before a long agent run, so a reader never sees a stale pass during it."""

    def test_the_record_exists_when_the_agent_starts(self):
        seen = {}

        def agent(*args, **kwargs):
            path = self.w.state.state_home / "projects" / self.w.state.name / controller_activity.FILE
            seen["record"] = path.exists()
            return (0, "AUTOCONTROLLER_NO_ACTION")

        self.agent.side_effect = agent
        self.items.return_value = [board_item(OTHER)]
        # The Issue's own linked-PR read is not part of this claim: only the agent start is (same fixture as admission).
        self.gh_json.side_effect = self.activity_only_fixture
        self.p(controller_github, "linked_issue_pr", return_value=None)
        self.w._cycle("issue", OTHER, issue_url(OTHER), board_item(OTHER))
        self.assertTrue(seen.get("record"), "the record must be published before the agent runs")


if __name__ == "__main__":
    unittest.main()
