"""Real-worker activity regression tests.

Each test drives the real ``ProjectWorker.one_iteration()`` (which publishes the record once per pass) over the admission
harness (tests/test_admission_and_authority.ControllerCase). GitHub, the agent and git are the harness's existing offline
seams; nothing calls the network or a real runtime. The assertions read the published activity.json the way the status
reader does, so they cover the worker write side end to end."""

from __future__ import annotations

import fcntl
import json
import threading
import time
import unittest

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import controller_activity  # noqa: E402
import controller_activation  # noqa: E402
import controller_base  # noqa: E402
import controller_db as cdb  # noqa: E402
import controller_github  # noqa: E402
import project_activity  # noqa: E402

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


class CiAssessmentCodeForCodeRun(ControllerCase):
    """a code-phase agent run that assesses a CI wait is the CI assessment, not implementation."""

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
    """an item of a step that has returned is dropped. Without this, the record published at pass end keeps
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
    """with no backlog to hold, a Renovate PR still waiting for CI is named, never reported as idle."""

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


class AwaitingInputShowsOnceWithItsIssue(ControllerCase):
    """An Issue that awaits human input is one `awaiting_input` wait with its Issue number. The worker does not note
    it in the record: the reader builds it from the real blocker row, once."""

    def test_an_awaiting_issue_is_one_wait_with_its_number_from_the_real_blocker_row(self):
        import project_activity

        with self.w.state.db.write() as tx:
            tx.save_blocker(self.w.state.name, OTHER, {"awaiting": 1, "blocker": "needs a schema decision"})
        # The Issue stays on the board: a pass prunes blocker rows of Issues that left it. The per-blocker Issue
        # re-read is a GitHub call this test does not cover, so it is stubbed; the awaiting row is left as seeded.
        self.items.return_value = [board_item(OTHER)]
        self.gh_json.side_effect = self.activity_only_fixture
        self.p(self.w.selection, "check_blocker", return_value=None)
        self.p(self.w.release, "release_step", return_value=None)
        self.w.one_iteration()
        # The worker does not note awaiting_input itself; the reader builds it from the blocker row the DB holds.
        self.assertNotIn("awaiting_input", published_codes(self))
        blockers = self.w.state.db.load_blockers(self.w.state.name)
        view = project_activity.project_activity({"blockers": blockers, "record": None}, now=time.time())
        awaiting = [b for b in view["blockers"] if b["code"] == "awaiting_input"]
        self.assertEqual(len(awaiting), 1, "one awaiting_input wait per pass")
        self.assertEqual((awaiting[0]["kind"], awaiting[0]["number"]), ("issue", OTHER))


class HeldUpgradeIssueIsNamedOnlyWhileOnTheBoard(ControllerCase):
    """A held upgrade is a wait while its Issue is open on the board; a delivered upgrade keeps its standard_issue
    record, and must read as idle, not as a held upgrade forever."""

    UPGRADE = 77

    def setUp(self):
        super().setUp()
        # The recorded upgrade Issue with a target newer than the packaged standard: held_keys() holds it.
        cdb.seed_runtime(self.w, {"standard_issue": self.UPGRADE, "standard_target": "99999"})
        self.gh_json.side_effect = self.activity_only_fixture

    def test_an_open_upgrade_issue_on_the_board_is_standard_held(self):
        self.items.return_value = [board_item(self.UPGRADE)]
        self.w.one_iteration()
        held = [item for item in published_items(self) if item["code"] == "standard_held"]
        self.assertEqual([(item["kind"], item["number"]) for item in held], [("issue", self.UPGRADE)])
        # The reader's primary view names the held upgrade, not idle: a background wait holds the project.
        record = project_activity.live_record(self.w.state.state_home, self.w.state.name)
        view = project_activity.project_activity({"record": record, "blockers": {}}, now=time.time())
        self.assertEqual(view["code"], "standard_held")

    def test_a_delivered_upgrade_whose_card_is_done_is_idle_not_held(self):
        self.items.return_value = []  # the terminal card is not in the active board read
        self.p(self.w.release, "release_step", return_value=None)
        self.w.one_iteration()
        self.assertNotIn("standard_held", published_codes(self))
        self.assertIn("idle", published_codes(self))


class DrainAfterBackoffClearsTheRecord(ControllerCase):
    """A drain requested while the worker waits out a backoff replaces the backoff item: the project shows no
    `worker_backoff` and no `draining` item from the worker, since drain comes only from the drain request."""

    def test_a_drain_cancelled_during_backoff_does_not_keep_showing_draining(self):
        lock = self.w.state.state_home / "lifecycle.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        handle = lock.open("a")
        self.addCleanup(handle.close)
        fcntl.flock(handle, fcntl.LOCK_EX)  # the updater holds lifecycle.lock: a drain request is live
        self.w.state.lock_path = lock
        self.w.park_poll = 0.01
        self.w._validated = True
        self.p(self.w.state, "worker_pause", return_value=60.0)
        request = self.w.state.state_home / controller_activation.DRAIN_REQUEST
        waits = []

        def backoff_wait(seconds):
            # The first wait is the backoff: worker_backoff is published and a drain request arrives during it. Later
            # waits (after the drain is cancelled) return at once.
            waits.append(list(published_codes_safe(self)))
            if len(waits) == 1:
                request.write_text(json.dumps({"nonce": "n-drain", "requested_at": time.time()}), encoding="utf-8")

        def resumed_pass():
            # After the cancelled drain the worker runs a pass again, which succeeds and ends the loop.
            self.w.state.stop.set()
            return 0

        self.w.one_iteration = lambda: (_ for _ in ()).throw(controller_base.FatalWorkerError("unsafe leftover"))
        self.p(self.w, "_idle_wait", side_effect=backoff_wait)
        thread = threading.Thread(target=self.w.run, daemon=True)
        self.addCleanup(lambda: (self.w.state.stop.set(), thread.join(10)))
        thread.start()
        # The drain branch clears the record (no items): wait for that publish, then cancel the drain request.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (self.w.parked.is_set() and published_codes_safe(self) == []):
            time.sleep(0.01)
        self.assertTrue(self.w.parked.is_set(), "the drain branch parked the worker")
        request.unlink()
        self.w.one_iteration = resumed_pass
        thread.join(10)
        self.assertFalse(thread.is_alive(), "the worker resumed and its run loop ended")
        self.assertEqual(waits[:1], [["worker_backoff"]], "the backoff item was published before the wait")
        self.assertNotIn("draining", published_codes_safe(self))
        self.assertNotIn("worker_backoff", published_codes_safe(self))


def published_codes_safe(case) -> list[str]:
    """The published codes, or none while no record exists yet (the worker publishes on its first pass)."""
    try:
        return published_codes(case)
    except FileNotFoundError:
        return []


class ActivePendingRunNamesItsAgent(ControllerCase):
    """An active pending run is the owned agent item while it runs, and only then."""

    def test_an_active_pending_code_run_is_recorded_as_its_implementation_item(self):
        self.w.state.save_checkpoint(
            {"kind": "issue", "number": OTHER, "url": issue_url(OTHER), "phase": "code", "started": time.time()}
        )
        self.p(self.w.state, "has_marker", return_value=True)
        self.p(self.w.execution, "observe_pending", return_value={"state": "active", "evidence": []})
        self.p(self.w.execution, "enforce_pending_deadline", return_value=60)
        self.items.return_value = [board_item(OTHER)]
        self.gh_json.side_effect = self.activity_only_fixture
        self.w.one_iteration()
        items = published_items(self)
        self.assertIn("task_implementation", [item["code"] for item in items])

    def test_an_unresolved_observation_notes_no_agent_item(self):
        self.w.state.save_checkpoint(
            {"kind": "issue", "number": OTHER, "url": issue_url(OTHER), "phase": "code", "started": time.time()}
        )
        self.p(self.w.state, "has_marker", return_value=True)
        self.p(self.w.execution, "observe_pending", return_value={"state": "unresolved", "evidence": []})
        self.p(self.w.execution, "enforce_pending_deadline", return_value=60)
        self.items.return_value = [board_item(OTHER)]
        self.gh_json.side_effect = self.activity_only_fixture
        self.w.one_iteration()
        self.assertNotIn("task_implementation", published_codes(self))


class UnassignedRolesAreNamedForTaskAndSelection(ControllerCase):
    """A paid dispatch refused for unassigned native roles is `ai_unavailable` with its reason, never an agent item."""

    def setUp(self):
        super().setUp()
        self.p(self.w.state, "roles_unassigned_reason", return_value="native roles have no model: code")
        self.items.return_value = [board_item(OTHER)]
        self.gh_json.side_effect = self.activity_only_fixture

    def test_a_task_refused_for_unassigned_roles_is_ai_unavailable_with_the_reason(self):
        self.p(controller_github, "linked_issue_pr", return_value=None)
        self.w.state.save_checkpoint(
            {"kind": "issue", "number": OTHER, "url": issue_url(OTHER), "phase": "code", "started": time.time()}
        )
        self.w.one_iteration()
        self.agent.assert_not_called()
        items = published_items(self)
        ai = next(item for item in items if item["code"] == "ai_unavailable")
        self.assertEqual(ai["detail"], "native roles have no model: code")
        self.assertNotIn("task_implementation", [item["code"] for item in items])

    def test_a_selection_refused_for_unassigned_roles_is_ai_unavailable_not_selecting(self):
        self.w.state.save_checkpoint(
            {
                "kind": "selection",
                "number": 0,
                "url": "https://github.com/org/repo",
                "phase": "selection",
                "started": time.time(),
            }
        )
        self.w.one_iteration()
        codes = published_codes(self)
        self.assertIn("ai_unavailable", codes)
        self.assertNotIn("selecting", codes)
        # The reader's headline for this pass: the selection is held by the AI block, not reported as selecting.
        view = project_activity.project_activity(
            {
                "record": project_activity.live_record(self.w.state.state_home, self.w.state.name),
                "checkpoint": self.w.state.load_checkpoint()
                or {"kind": "selection", "number": 0, "phase": "selection"},
                "blockers": {},
            },
            now=time.time(),
        )
        self.assertEqual(view["code"], "ai_unavailable")
        self.assertEqual(view["reason"], "native roles have no model: code")
        # The next pass only waits for the Renovate scan: it must still name the pause, not fall back to "selecting".
        self.assertGreater(self.w._renovate_scan_after, time.monotonic())
        self.w.one_iteration()
        self.assertEqual(published_codes(self), ["ai_unavailable"])


class ReleaseHoldCausesAreNamed(ControllerCase):
    """A release that cannot proceed names its cause; the generic release wait never hides a scheduled retry."""

    def codes_of_pass(self, work) -> list[dict]:
        self.w.activity.begin()
        work()
        self.w.activity.publish()
        return published_items(self)

    def coordinator(self):
        self.p(self.w.ticket, "load_release_state", return_value={"coordinator": {"phase": "prepare"}})

    def test_a_scheduled_release_retry_gets_no_generic_wait(self):
        self.coordinator()
        self.p(self.w.state, "retry_map", return_value={"release:0": {"until": time.time() + 600}})
        self.assertEqual(self.codes_of_pass(self.w.note_unnoted_release_wait), [])

    def test_a_release_with_no_other_reason_is_a_generic_wait(self):
        self.coordinator()
        items = self.codes_of_pass(self.w.note_unnoted_release_wait)
        self.assertEqual([item["code"] for item in items], ["release_waiting"])

    def test_unassigned_roles_pause_release_ai_as_ai_unavailable(self):
        self.p(self.w.state, "roles_unassigned_reason", return_value="native roles have no model: code")
        items = self.codes_of_pass(lambda: self.assertTrue(self.w.release.decision.release_ai_pause()))
        self.assertEqual([item["code"] for item in items], ["ai_unavailable"])

    def test_no_usable_release_model_is_a_release_wait_not_a_task_block(self):
        self.p(self.w.state, "roles_unassigned_reason", return_value=None)
        self.p(self.w.release.decision, "decision_model_ref", return_value=None)
        items = self.codes_of_pass(lambda: self.assertTrue(self.w.release.decision.release_ai_pause()))
        self.assertEqual([item["code"] for item in items], ["release_waiting"])

    def test_a_release_workflow_that_is_not_ready_names_its_reason(self):
        self.p(self.w.release.workflow, "ensure_workflow_repair_issue")
        for state, reason, named in (
            ("broken", "workflow release.yml is missing", "broken"),
            ("disabled", "disabled", "disabled"),
            ("unknown", "workflow release.yml unreadable", "unreadable"),
        ):
            with self.subTest(state=state):
                self.p(self.w.release.workflow, "release_workflow_state", return_value=(state, reason))
                gate = self.w.release.workflow.release_workflow_gate
                items = self.codes_of_pass(lambda gate=gate: self.assertFalse(gate({}, "a" * 40)))
                self.assertEqual([item["code"] for item in items], ["release_waiting"])
                self.assertIn(named, items[0]["detail"])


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
