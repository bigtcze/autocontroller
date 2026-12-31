"""Stall detection of the owned task (issue #349), on a controlled clock.

Each test drives the real ProjectWorker: the progress window, the mark and the hand-off run against the real SQLite
state. Only GitHub and the wrapper are faked; the clock is patched on controller_progress.time.
"""

from pathlib import Path
from unittest.mock import patch
import os
import subprocess
import tempfile
import threading
import time
import unittest
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import controller_base
import controller_checkout
import controller_db as cdb
import controller_gates
import controller_github
import controller_progress
import controller_selection
import controller_worker

SHA = "a" * 40
MERGE = "b" * 40
URL = "https://github.com/org/demo/issues/11"
WINDOW = controller_gates.CI_WAIT_ASSESS_SECONDS
REAL_COMMAND = controller_github.command  # captured before any stub: the real-git test runs real git through it
# Passes a loop may take before it gives up: a block needs about four passes at a quarter-window step, a finish a few more.
MAX_ALTERNATING_PASSES = 12


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class StallCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cfg = {
            "name": "demo",
            "repo": "org/demo",
            "directory": str(root / "checkout"),
            "project_owner": "org",
            "project_number": 1,
        }
        identity = patch.dict(os.environ)
        identity.start()
        self.addCleanup(identity.stop)
        for name in ("GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL"):
            os.environ.pop(name, None)
        subprocess.run(["git", "init", "-q", str(root / "checkout")], check=True)
        subprocess.run(["git", "-C", str(root / "checkout"), "config", "user.name", "Example Operator"], check=True)
        subprocess.run(
            ["git", "-C", str(root / "checkout"), "config", "user.email", "operator@example.invalid"], check=True
        )
        self.w = controller_worker.ProjectWorker(
            cfg,
            {"state_dir": str(root / "state"), "opencode": "oc", "wrapper": "wrapper"},
            threading.Event(),
            threading.Lock(),
        )
        cdb.assign_roles(cdb.register_project(root / "state", "demo", "org/demo", root / "checkout"))
        self.addCleanup(lambda: self.w.state._db and self.w.state._db.close())
        snapshot = patch.object(
            controller_selection.Selection, "selection_snapshot", return_value={"cursor": 0, "facts": {}}
        )
        snapshot.start()
        self.addCleanup(snapshot.stop)
        self.clock = Clock()
        clock = patch.object(controller_progress, "time")
        clock.start().time = self.clock
        self.addCleanup(clock.stop)
        self.pr = {
            "number": 21,
            "state": "open",
            "merged_at": None,
            "draft": False,
            "head": {"sha": SHA, "repo": {"full_name": "org/demo"}},
            "base": {"ref": "main"},
            "merge_commit_sha": None,
        }
        self.item = {"number": 11, "status": "In Progress", "item_id": "item", "url": URL}
        self.main_ci = "missing"
        self.agent_calls = 0
        self.wrapper_calls = []
        self._stub_worker()

    def _stub_worker(self):
        """Every stub of this worker. A restart builds a new worker, so restart() applies this again."""
        for target in (
            patch.object(self.w.gates, "related_pr", side_effect=lambda *a: dict(self.pr)),
            patch.object(controller_github, "pr_data", side_effect=lambda *a: dict(self.pr)),
            patch.object(controller_github, "pr_ci_state", return_value="passed"),
            # create=True: on the pre-change tree the function is absent, so the #103 test fails on its behavior, not here.
            patch.object(controller_github, "main_ci_verdict", side_effect=lambda *a: self.main_ci, create=True),
            # The real mapping: a missing run is pending (or failed for the bootstrap), as main_ci_state returns it.
            patch.object(
                controller_github,
                "main_ci_state",
                side_effect=lambda *a, **k: "pending" if self.main_ci == "missing" else self.main_ci,
            ),
            patch.object(controller_github, "command", side_effect=self._command),
            patch.object(controller_github, "issue_state", return_value="open"),
            # one_iteration reads the authenticated account; offline it is a fixed login, never a real GitHub call.
            patch.object(controller_github, "viewer", return_value={"login": "example-operator"}),
            patch.object(self.w.checkout, "checkout_state", return_value=("main", False)),
            patch.object(self.w.checkout, "checkout_problem", return_value=""),
            patch.object(self.w.checkout, "cleanup_checkout"),
            patch.object(self.w.checkout, "unpushed_work", return_value=False),
            patch.object(self.w.state.project, "set_status"),
            patch.object(self.w.state.project, "item", return_value=self.item),
            # The PR's commit list (pulls/{n}/commits): one commit, the current head, as test_quality_gates stubs it.
            patch.object(
                controller_github,
                "gh_api_pages",
                side_effect=lambda *a, **kw: [{"sha": self.pr["head"]["sha"], "commit": {"message": "feat: change"}}],
            ),
            # The merge phase reads the viewer's merge body (GraphQL); offline, it is the same stub test_quality_gates uses.
            patch.object(
                controller_github,
                "gh_json",
                side_effect=lambda *a, **kw: {
                    "data": {"repository": {"pullRequest": {"viewerMergeBodyText": "Default body\n"}}}
                },
            ),
            patch.object(self.w.state.project, "active_items", return_value=[self.item]),
            patch.object(
                self.w.gates,
                "review_evidence",
                side_effect=lambda *a: (
                    {"sha": SHA, "tree": "t" * 40, "session": "s", "root": "r", "outcome": "approve"},
                    "",
                    None,
                ),
            ),
            patch.object(self.w.execution, "run_wrapper", side_effect=self._agent),
        ):
            target.start()
            self.addCleanup(target.stop)
        self.w.gates.phase_rejection = ""

    def _command(self, argv, **kwargs):
        """A merge marks the PR merged, as GitHub does; any other command reads as empty output."""
        if argv[:3] == ["gh", "pr", "merge"]:
            self.pr.update(state="closed", merged_at="2026-12-29T22:19:00Z", merge_commit_sha=MERGE)
        return ""

    def _agent(self, prompt, kind, number, **kw):
        self.agent_calls += 1
        self.wrapper_calls.append(prompt)
        return 0, "Orchestrator: fixer completed; oracle reviewed, no blockers"

    def stage(self, phase, **extra):
        cp = {
            "kind": "issue",
            "number": 11,
            "url": URL,
            "phase": phase,
            "pr_number": 21,
            "retry_same_task": True,
            **extra,
        }
        if phase in ("merge", "postmerge") and cp.get("ready_sha") and "review_evidence" not in cp:
            cp["review_evidence"] = {
                "sha": cp["ready_sha"],
                "tree": "t" * 40,
                "session": "s",
                "root": "r",
                "outcome": "approve",
            }
        self.w.state.save_checkpoint(cp)

    def restart(self):
        """A new process: a new worker over the same state directory, with the controller database closed first."""
        self.w.state._db and self.w.state._db.close()
        state_dir = self.w.state.directory.parent / "state"
        worker = controller_worker.ProjectWorker(
            {
                "name": "demo",
                "repo": "org/demo",
                "directory": str(self.w.state.directory),
                "project_owner": "org",
                "project_number": 1,
            },
            {"state_dir": str(state_dir), "opencode": "oc", "wrapper": "wrapper"},
            threading.Event(),
            threading.Lock(),
        )
        self.w = worker
        self.addCleanup(lambda: self.w.state._db and self.w.state._db.close())
        self._stub_worker()  # the new worker gets the same offline stubs: a restart must not reach real git or GitHub
        self.w.gates.phase_rejection = ""
        return worker

    def stored(self):
        """The task's progress columns whether it is owned or parked (load_progress reads owned rows only)."""
        row = (
            self.w.state.db._conn()
            .execute(
                "SELECT t.progress_since, t.progress_history, t.progress_stalls FROM tasks t "
                "JOIN projects p ON p.id = t.project_id WHERE p.name = ? AND t.finished_at IS NULL ORDER BY t.id LIMIT 1",
                (self.w.state.name,),
            )
            .fetchone()
        )
        return tuple(row) if row else (None, None, None)

    def cycle(self, kind="issue", number=11):
        cp = self.w.state.load_checkpoint()
        self.w._cycle(kind, number, URL, None)
        return cp

    def wait_out(self, windows=1):
        self.clock.advance(WINDOW * windows + 1)


class MissingPostmergeRunTests(StallCase):
    """#103: the merged PR's required push run never appeared. The controller must not wait forever."""

    def test_missing_run_is_a_stall_and_the_task_is_blocked_after_three_windows(self):
        self.pr.update(state="closed", merged_at="2026-12-29T22:19:00Z", merge_commit_sha=MERGE)
        self.stage("postmerge", ready_sha=SHA, merge_commit=MERGE)
        self.cycle()  # the first observation of this mark: progress, no assessment yet
        for _ in range(controller_progress.MAX_STALLED_WINDOWS):
            self.wait_out()
            self.cycle()
        self.assertEqual(
            self.w.state.load_checkpoint(),
            {},
            "a clean post-merge checkout is handed off: the stalled task is parked, not kept",
        )
        self.assertEqual(self.stored()[0] is not None, True, "the parked row keeps its stall window")
        self.assertIsNotNone(self.w.state.db.parked_head(self.w.state.name)[2], "a stall hand-off, not a legacy one")
        notice = self.w.state.db.load_notices(self.w.state.name)
        blocked = [v["message"] for k, v in notice.items() if k.startswith("stall-parked:issue:11")]
        self.assertTrue(blocked, "the blocked state is reported as a stall park")
        self.assertIn(
            f"no push run for merged commit {MERGE[:12]}",
            blocked[0],
            "the precise blocker names the missing run for the exact merged commit",
        )

    def test_a_restart_while_waiting_keeps_the_window_and_still_blocks_the_task(self):
        self.pr.update(state="closed", merged_at="2026-12-29T22:19:00Z", merge_commit_sha=MERGE)
        self.stage("postmerge", ready_sha=SHA, merge_commit=MERGE)
        self.cycle()
        self.wait_out()
        self.cycle()  # one stalled window counted
        self.assertEqual(self.w.state.db.load_progress(self.w.state.name)[2], 1)
        self.restart()
        self.wait_out()
        self.cycle()  # the restarted process keeps counting: the window survived the restart
        self.assertEqual(self.w.state.db.load_progress(self.w.state.name)[2], 2)

    def test_missing_run_is_distinct_from_an_unfinished_run_in_main_ci_verdict(self):
        """Missing and unfinished are different verdicts: only an unfinished run is legitimate waiting."""
        self.main_ci = "pending"
        self.pr.update(state="closed", merged_at="2026-12-29T22:19:00Z", merge_commit_sha=MERGE)
        self.stage("postmerge", ready_sha=SHA, merge_commit=MERGE)
        self.cycle()
        self.wait_out(3)
        self.cycle()
        self.assertEqual(
            self.w.state.db.load_progress(self.w.state.name)[2],
            0,
            "an unfinished run for the exact SHA is legitimate: the count stays at zero",
        )

    def test_an_expired_missing_run_is_never_mistaken_for_a_finished_one(self):
        """The #103 regression: a missing run must not complete the task; only a passed run completes it."""
        self.pr.update(state="closed", merged_at="2026-12-29T22:19:00Z", merge_commit_sha=MERGE)
        self.stage("postmerge", ready_sha=SHA, merge_commit=MERGE)
        self.cycle()
        self.wait_out(controller_progress.MAX_STALLED_WINDOWS + 1)
        self.cycle()
        self.assertEqual(self.w.state.load_checkpoint().get("phase"), "postmerge")
        self.assertEqual(self.w.state.db.load_latest_finished_checkpoint(self.w.state.name, "issue", 11), {})


class UnchangedPollsInAnotherPhaseTests(StallCase):
    def test_unchanged_ci_polls_reach_assessment_after_one_window(self):
        """Successful but unchanged polls of a pending CI wait count one stalled window after one hour."""
        with patch.object(controller_github, "pr_ci_state", return_value="pending"):
            self.stage("ci")
            self.cycle()
            self.wait_out()
            self.cycle()
        self.assertEqual(
            self.w.state.db.load_progress(self.w.state.name)[2],
            1,
            "an unchanged successful poll in the ci phase counts a stalled window after one hour",
        )

    def test_repeated_observations_do_not_postpone_assessment(self):
        self.stage("merge", ready_sha=SHA, merge_commit=None)
        self.cycle()
        for _ in range(3):
            self.clock.advance(WINDOW // 4)
            self.cycle()
        self.assertEqual(
            self.w.state.db.load_progress(self.w.state.name)[2] or 0,
            0,
            "polls inside one window never reset or postpone the window",
        )
        self.clock.advance(WINDOW)
        self.cycle()
        self.assertEqual(
            self.w.state.db.load_progress(self.w.state.name)[2],
            1,
            "the window expires on schedule, however often the task is polled",
        )


class IneffectiveRecoveryTests(StallCase):
    def test_a_restored_ci_wait_still_gets_its_assessment(self):
        """The pass that routes the assessment is not assessed, so a parked wait can still be judged legitimate."""
        gates_clock = patch.object(controller_gates, "time")  # the assessment is stamped and judged on one clock
        gates_clock.start().time = self.clock
        self.addCleanup(gates_clock.stop)
        self.w.execution.run_wrapper.side_effect = lambda *a, **k: (
            0,
            "AUTOCONTROLLER_CI_WAIT: legitimate: stability window 2 of 3 days remain",
        )
        with (
            patch.object(controller_github, "pr_ci_state", return_value="pending"),
            patch.object(controller_github, "pr_check_summary", return_value="required: pending"),
        ):
            self.stage("ci", ci_wait_sha=SHA, ci_wait_since=0.0, ci_assess_after=self.clock.now * 2)
            for _ in range(controller_progress.MAX_STALLED_WINDOWS + 1):
                self.cycle()
                self.wait_out()
            self.assertEqual(self.w.state.load_checkpoint(), {}, "the wait is parked")
            self.assertIsNotNone(self.w.tasks.restore_parked())
            self.w.state.save_checkpoint({**self.w.state.load_checkpoint(), "ci_assess_after": 0.0})
            self.cycle()  # routes the assessment
            self.cycle()  # runs it
        restored = self.w.state.load_checkpoint()
        self.assertEqual(restored.get("phase"), "ci", "the assessed wait stays owned")
        self.assertIn("legitimate:", restored["ci_wait_findings"])
        self.assertEqual(self.stored()[2], 0, "a legitimate verdict clears the stalled count")

    def test_unchanged_recovery_cannot_loop_silently(self):
        """Repeated unchanged passes reach the blocked state; assessment is never postponed indefinitely."""
        with patch.object(controller_github, "pr_ci_state", return_value="pending"):
            self.stage("ci")
            self.cycle()
            for _ in range(controller_progress.MAX_STALLED_WINDOWS):
                self.wait_out()
                self.cycle()
        # The third stalled window hands the task off: it is parked with a retry, never left looping.
        self.assertEqual(self.stored()[2], controller_progress.MAX_STALLED_WINDOWS)
        self.assertEqual(self.w.state.load_checkpoint(), {}, "the owned slot is released to the parked task")
        self.assertIsNotNone(self.w.state.db.parked_head(self.w.state.name)[2], "a stall hand-off, not a legacy one")

    def test_a_restored_task_that_stays_blocked_parks_again_with_a_longer_retry(self):
        with (
            patch.object(controller_github, "pr_ci_state", return_value="pending"),
            patch.object(self.w.gates, "ci_wait_due", return_value=False),
        ):
            self.stage("ci")
            for _ in range(controller_progress.MAX_STALLED_WINDOWS + 1):
                self.cycle()
                self.wait_out()
            first = self.w.state.retry_map()["issue:11"]["failures"]
            self.assertIsNotNone(self.w.tasks.restore_parked(), "a due stall hand-off restores")
            self.cycle()
        self.assertEqual(self.w.state.load_checkpoint(), {}, "it parks again after one unchanged pass")
        self.assertGreater(self.w.state.retry_map()["issue:11"]["failures"], first)


class ProgressResetsAssessmentTests(StallCase):
    def test_a_new_mark_resets_the_window_and_the_count(self):
        with patch.object(controller_github, "pr_ci_state", return_value="pending"):
            self.stage("ci")
            self.cycle()
            self.wait_out()
            self.cycle()
            self.assertEqual(self.w.state.db.load_progress(self.w.state.name)[2], 1)
            self.pr["head"]["sha"] = "c" * 40  # a new head: a genuinely new mark
            self.cycle()
        self.assertEqual(
            self.w.state.db.load_progress(self.w.state.name)[2],
            0,
            "a mark not in history is progress: the stalled count resets",
        )

    def test_a_previously_seen_mark_is_not_progress(self):
        with patch.object(controller_github, "pr_ci_state", return_value="pending"):
            self.stage("ci")
            self.cycle()  # mark A
            self.pr["head"]["sha"] = "c" * 40
            self.cycle()  # mark B: progress
            self.pr["head"]["sha"] = SHA  # back to mark A, already in history
            self.cycle()  # seen before: not progress, its own window starts
            self.wait_out()
            self.cycle()
        self.assertEqual(
            self.w.state.db.load_progress(self.w.state.name)[2],
            1,
            "a mark seen before is not progress: it counts a stalled window once its window expires",
        )


class LegitimateWorkTests(StallCase):
    def test_a_legitimate_ci_wait_verdict_restarts_the_window_without_a_stall(self):
        self.stage(
            "ci",
            ci_wait_findings="2026-12-10T00:00Z legitimate: stability window 2 of 3 days remain",
            ci_wait_sha=SHA,
            ci_wait_since=self.clock.now,
            ci_assess_after=self.clock.now + WINDOW,
        )
        with (
            patch.object(controller_github, "pr_ci_state", return_value="pending"),
            patch.object(self.w.gates, "ci_wait_due", return_value=False),
        ):  # no newer assessment is recorded
            self.cycle()
            self.wait_out()
            self.cycle()
            self.assertEqual(self.stored()[2], 0, "a legitimate CI wait restarts the window and never counts a stall")
            self.wait_out(2)  # the old verdict no longer excuses the wait
            self.cycle()
        self.assertEqual(self.stored()[2], 1, "a stale verdict counts a stall")

    def test_a_protection_blocked_merge_is_named_and_retried_soon(self):
        self.pr["mergeable_state"] = "blocked"

        def refuse(argv, **kwargs):
            if argv[:3] == ["gh", "pr", "merge"]:
                raise controller_base.ControllerError("protected")
            return ""

        controller_github.command.side_effect = refuse
        self.stage("merge", ready_sha=SHA)
        for _ in range(controller_progress.MAX_STALLED_WINDOWS + 1):
            self.cycle()
            self.wait_out()
        entry = self.w.state.retry_map()["issue:11"]
        self.assertIn("branch protection blocks the merge", entry["reason"])
        self.assertLessEqual(entry["until"], self.clock.now + WINDOW)

    def test_a_running_active_agent_is_never_watched(self):
        """An active execution is routed by one_iteration to its deadline, never to the stall watch."""
        self.stage("code", ready_sha=None)
        self.w.state.save_checkpoint({"kind": "issue", "number": 11, "url": URL, "phase": "code", "pr_number": 21})
        observed = {"state": "active", "evidence": {}, "text": ""}
        with (
            patch.object(self.w.state, "has_marker", return_value=True),
            patch.object(self.w.execution, "observe_pending", return_value=observed),
            patch.object(self.w.execution, "enforce_pending_deadline", return_value=60) as deadline,
            patch.object(self.w, "_cycle") as cycle,
            patch.object(self.w.progress, "watch") as watch,
        ):
            self.w.one_iteration()
        deadline.assert_called_once()
        cycle.assert_not_called()
        watch.assert_not_called()

    def test_an_expired_deferral_is_not_watched_while_it_is_unexpired(self):
        self.stage("code", ready_sha=None)
        self.w.state.retry(
            "issue:11", "deferred: waiting", min_seconds=WINDOW, deferred=True, until=self.clock.now + WINDOW
        )
        with patch.object(self.w.progress, "observe") as observe:
            self.w.progress.watch("issue", 11, self.w.state.load_checkpoint(), self.pr)
        observe.assert_not_called()


class EndToEndIssue103Tests(StallCase):
    """#103 end to end, through one_iteration: missing run -> restart -> stalled windows -> parked -> other work -> Done."""

    def test_missing_run_parks_then_completes_once_the_exact_sha_passes(self):
        self.pr.update(state="closed", merged_at="2026-12-29T22:19:00Z", merge_commit_sha=MERGE)
        self.stage("postmerge", ready_sha=SHA, merge_commit=MERGE)
        self.w.one_iteration()  # first observation of the mark
        self.wait_out()
        self.restart()  # a restart while waiting keeps the window
        self.assertEqual(
            self.w.state.load_checkpoint().get("phase"), "postmerge", "still owned before the windows expire"
        )
        for _ in range(controller_progress.MAX_STALLED_WINDOWS):
            self.wait_out()
            self.w.one_iteration()
        self.assertEqual(self.w.state.load_checkpoint(), {}, "the stalled merged task is parked, not looping")
        self.assertIsNotNone(self.w.state.db.parked_head(self.w.state.name)[2], "parked by a stall")
        self.main_ci = "passed"  # the exact-SHA push run finally succeeds
        self.wait_out()  # the retry backoff is due
        self.w.one_iteration()  # restore, then the watch sees a passing run for the exact SHA
        self.assertEqual(self.w.state.load_checkpoint(), {}, "restored and completed: no checkpoint remains")
        self.assertEqual(
            self.w.state.db.load_latest_finished_checkpoint(self.w.state.name, "issue", 11)["outcome"], "completed"
        )


class ParkedTurnsTests(StallCase):
    def test_parked_ci_task_completes_once_unblocked(self):
        ci = patch.object(controller_github, "pr_ci_state", return_value="pending")
        ci.start()
        self.addCleanup(ci.stop)
        self.stage("ci")
        self.w.one_iteration()
        for _ in range(MAX_ALTERNATING_PASSES):
            if not self.w.state.load_checkpoint():
                break
            self.wait_out()
            self.w.one_iteration()
        self.assertEqual(self.w.state.load_checkpoint(), {}, "a stalled ci wait is parked")
        self.wait_out()
        ci.stop()
        ci = patch.object(controller_github, "pr_ci_state", return_value="passed")
        ci.start()
        self.addCleanup(ci.stop)
        # The CI check now passes, merge runs, and the required push run for the merge commit passes too.
        self.main_ci = "passed"
        for _ in range(MAX_ALTERNATING_PASSES):
            if self.w.state.db.load_latest_finished_checkpoint(self.w.state.name, "issue", 11):
                break
            self.w.one_iteration()
        self.assertEqual(self.agent_calls, 0, "a parked ci task completes with no agent run")
        self.assertEqual(
            self.w.state.db.load_latest_finished_checkpoint(self.w.state.name, "issue", 11)["outcome"],
            "completed",
            "the unblocked parked ci task completes",
        )

    def test_parked_ci_assessment_restores_as_ci_without_a_paid_call(self):
        """A parked CI-wait assessment restores as ci, without assessment feedback, and runs no paid pass."""
        with patch.object(controller_github, "pr_ci_state", return_value="pending"):
            self.stage(
                "code",
                ci_assessing=True,
                ci_wait_sha=SHA,
                ci_wait_since=0.0,
                ci_assess_after=0.0,
                review_feedback="assessment text",
            )
            self.cycle()
            for _ in range(controller_progress.MAX_STALLED_WINDOWS):
                self.wait_out()
                self.cycle()
            self.assertEqual(self.w.state.load_checkpoint(), {}, "the assessment is parked")
            self.wait_out()
            self.assertIsNotNone(self.w.tasks.restore_parked(), "the due parked assessment restores")
            restored = self.w.state.load_checkpoint()
            self.assertEqual(restored.get("phase"), "ci", "it restores as the ci phase")
            self.assertNotIn("review_feedback", restored, "no assessment feedback that would drive a paid code pass")
            calls = self.agent_calls
            self.cycle()
        self.assertEqual(self.agent_calls, calls, "the restoring pass itself makes no paid call")


class StallRestoreTests(StallCase):
    def test_alternating_marks_block(self):
        """A seen-but-different mark never restarts the window, so alternating marks cannot postpone assessment."""
        with patch.object(controller_github, "pr_ci_state", return_value="pending"):
            self.stage("ci")
            self.cycle()  # mark A: new
            self.pr["head"]["sha"] = "c" * 40
            self.cycle()  # mark B: new, the window starts here
            for _ in range(MAX_ALTERNATING_PASSES):
                if not self.w.state.load_checkpoint():
                    break  # parked by the stall path: the block is reached
                self.pr["head"]["sha"] = SHA  # A: seen before, not progress
                self.clock.advance(WINDOW // 4)
                self.cycle()
                self.pr["head"]["sha"] = "c" * 40  # B: seen before, not progress
                self.clock.advance(WINDOW // 4)
                self.cycle()
                self.clock.advance(WINDOW // 4)
                self.cycle()
        self.assertEqual(
            self.w.state.load_checkpoint(),
            {},
            "alternating already-seen marks never restart the window: the task blocks and is parked",
        )
        self.assertIsNotNone(self.w.state.db.parked_head(self.w.state.name), "it is parked by the stall path")

    def test_raising_passes_block(self):
        """A pass that raises ControllerError on every poll is assessed and eventually blocked, not left unwatched."""
        with (
            patch.object(controller_github, "pr_ci_state", return_value="pending"),
            patch.object(self.w, "_advance", side_effect=controller_base.ControllerError("boom")),
        ):
            self.stage("ci")
            for _ in range(controller_progress.MAX_STALLED_WINDOWS):
                self.wait_out()
                with self.assertRaises(controller_base.ControllerError):
                    self.w._cycle("issue", 11, URL, None)
            self.wait_out()
            self.w._cycle("issue", 11, URL, None)  # the parking pass ends normally: no worker backoff
        self.assertEqual(self.w.state.load_checkpoint(), {}, "the raising task is parked after its stalled windows")
        self.assertEqual(self.w.state.db.parked_head(self.w.state.name)[2] is not None, True)

    def test_other_work_is_selected_after_a_raising_task_is_parked(self):
        self.clock.now = time.time()  # parked_head reads the real clock: the park's retry must not be due yet
        other = {"number": 12, "status": "Todo", "item_id": "other", "url": URL.replace("11", "12")}
        self.w.state.project.active_items.return_value = [self.item, other]
        with (
            patch.object(self.w, "_advance", side_effect=controller_base.ControllerError("boom")),
            patch.object(controller_github, "renovate_prs", return_value=[]),
            patch.object(self.w, "bootstrap_gate", return_value=False),
            patch.object(self.w.standard, "reconcile"),
            patch.object(self.w.selection, "poll_blockers"),
            patch.object(self.w.selection, "actionable_issues", side_effect=lambda items: items),
            patch.object(self.w.selection, "select_next_issue") as select,
        ):
            self.stage("ci")
            for _ in range(MAX_ALTERNATING_PASSES):
                if not self.w.state.load_checkpoint():
                    break
                self.wait_out()
                try:
                    self.w.one_iteration()
                except controller_base.ControllerError:
                    pass
            self.w.one_iteration()
        self.assertEqual([i["number"] for i in select.call_args.args[0]], [12])

    def test_a_red_main_repair_without_a_pr_is_never_parked(self):
        with patch.object(controller_github, "repair_pr", return_value=None):
            self.stage("repair", ready_sha=SHA, merge_commit=MERGE)
            for _ in range(controller_progress.MAX_STALLED_WINDOWS + 2):
                self.cycle()
                self.wait_out()
        self.assertEqual(self.w.state.load_checkpoint().get("phase"), "repair", "ownership is kept")
        self.assertEqual(self.w.state.db.parked_subjects(self.w.state.name), set())
        self.assertIn("stall blocked", self.w.state.retry_map()["issue:11"]["reason"])

    def test_an_unreadable_required_workflow_blocks_and_names_the_error(self):
        self.pr.update(state="closed", merged_at="2026-12-29T22:19:00Z", merge_commit_sha=MERGE)
        self.stage("postmerge", ready_sha=SHA, merge_commit=MERGE)
        refusal = controller_base.ControllerError("workflow unreadable")
        controller_github.main_ci_state.side_effect = refusal
        controller_github.main_ci_verdict.side_effect = refusal
        for _ in range(MAX_ALTERNATING_PASSES):
            if not self.w.state.load_checkpoint():
                break
            try:
                self.cycle()
            except controller_base.ControllerError:
                pass
            self.wait_out()
        reason = self.w.state.retry_map()["issue:11"]["reason"]
        self.assertIn("workflow unreadable", reason)
        self.assertNotIn("no push run", reason)

    def test_a_watch_failure_never_masks_the_pass_error(self):
        with (
            patch.object(self.w, "_advance", side_effect=controller_base.ControllerError("pass error")),
            patch.object(self.w.progress, "watch", side_effect=RuntimeError("watch broke")),
        ):
            self.stage("ci")
            with self.assertRaisesRegex(controller_base.ControllerError, "pass error"):
                self.w._cycle("issue", 11, URL, None)

    def test_github_rate_limit_is_not_assessed(self):
        with (
            patch.object(self.w, "_advance", side_effect=controller_base.GitHubRateLimited("slow down", until=0)),
            patch.object(self.w.progress, "watch") as watch,
        ):
            self.stage("ci")
            with self.assertRaises(controller_base.GitHubRateLimited):
                self.w._cycle("issue", 11, URL, None)
        watch.assert_not_called()

    def _park_stall_row(self, number, until):
        """A stall-parked row: an unowned task row with a progress history and a due retry deadline."""
        cp = {"kind": "issue", "number": number, "url": URL, "phase": "ci", "pr_number": 21}
        with self.w.state.db.write() as tx:
            tx.save_checkpoint(self.w.state.name, cp, owned=False)
            tx.set_retry(self.w.state.name, "issue", number, failures=1, until=until)
        # A stall hand-off sets the history; an imported row never does. The test writes it as the hand-off would.
        conn = self.w.state.db._conn()
        conn.execute(
            "UPDATE tasks SET progress_history = '[\"m\"]' WHERE kind = 'issue' AND number = ? AND owned = 0", (number,)
        )
        conn.commit()

    def test_two_parked_tasks_both_get_turns(self):
        """Restore takes the due stall row with the earliest deadline; the other row gets its turn after it."""
        self.clock.now = 2_000_000.0
        self._park_stall_row(12, until=self.clock.now - 100)  # earlier deadline, due
        self._park_stall_row(13, until=self.clock.now - 50)  # later deadline, due
        self.assertEqual(
            self.w.state.db.parked_head(self.w.state.name)[:2],
            ("issue", 12),
            "the earliest due deadline is restored first",
        )
        self.assertIsNotNone(self.w.tasks.restore_parked(), "the first due task is restored")
        self.assertEqual(self.w.state.load_checkpoint().get("number"), 12)
        with self.w.state.db.write() as tx:
            tx.finish_task(self.w.state.name, "completed")
        self.assertEqual(
            self.w.state.db.parked_head(self.w.state.name)[:2],
            ("issue", 13),
            "the second parked task gets its turn once the first finishes",
        )

    def test_an_unchanged_restored_code_task_runs_one_pass_and_reparks(self):
        """A blocked code task restored unchanged runs one pass, then parks again."""
        # The agent left the checkout on its pushed task branch; the hand-off's cleanup returns it to the base branch.
        branch = ["feature"]
        self.w.checkout.checkout_state.side_effect = lambda: (branch[0], False)
        self.w.checkout.cleanup_checkout.side_effect = lambda: branch.__setitem__(0, "main")
        self.pr["draft"] = True  # a draft PR keeps the task in the paid code phase
        with patch.object(self.w.checkout, "checkout_head", return_value=SHA):
            self.stage("code")
            for _ in range(controller_progress.MAX_STALLED_WINDOWS + 1):
                self.cycle()
                self.wait_out()
            self.assertEqual(self.w.state.load_checkpoint(), {}, "the unchanged code task is parked")
            self.assertEqual(self.w.tasks.restore_parked().get("phase"), "code", "the due code hand-off restores")
            calls = self.agent_calls
            self.cycle()
            self.assertEqual(self.agent_calls, calls + 1, "a due retry runs one pass: a block is never terminal")
            self.assertEqual(self.w.state.load_checkpoint(), {}, "still unchanged: parked again")
            self.wait_out()
            self.w.tasks.restore_parked()
            self.pr["draft"] = False  # the obstacle clears
            self.cycle()
        self.assertEqual(self.w.state.load_checkpoint().get("phase"), "ci", "the recovered task proceeds")

    def test_a_parked_task_is_not_restored_before_its_retry_is_due(self):
        self._park_stall_row(12, until=time.time() + WINDOW)  # parked_head reads the real clock
        self.assertIsNone(self.w.state.db.parked_head(self.w.state.name))


class RealGitHandOffTests(StallCase):
    """Real git: a clean pushed task branch, squash merged, remote branch deleted and pruned."""

    def _git(self, *args, cwd):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def test_a_squash_merged_clean_checkout_is_handed_off(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        origin, work = root / "origin.git", root / "work"
        self._git("init", "-q", "--bare", str(origin), cwd=root)
        self._git("init", "-q", "-b", "main", str(work), cwd=root)
        for k, v in (("user.name", "Example Operator"), ("user.email", "operator@example.invalid")):
            self._git("config", k, v, cwd=work)
        (work / "f").write_text("a\n")
        self._git("add", "f", cwd=work)
        self._git("commit", "-qm", "base", cwd=work)
        self._git("remote", "add", "origin", str(origin), cwd=work)
        self._git("push", "-q", "origin", "main", cwd=work)
        self._git("switch", "-qc", "task", cwd=work)
        (work / "f").write_text("a\nb\n")
        self._git("commit", "-qam", "feat", cwd=work)
        self._git("push", "-q", "-u", "origin", "task", cwd=work)
        head = self._git("rev-parse", "HEAD", cwd=work)
        self._git("switch", "-q", "main", cwd=work)
        self._git("merge", "-q", "--squash", "task", cwd=work)
        self._git("commit", "-qm", "squashed", cwd=work)
        self._git("push", "-q", "origin", "main", cwd=work)
        self._git("push", "-q", "origin", "--delete", "task", cwd=work)
        self._git("switch", "-q", "task", cwd=work)
        self._git("fetch", "-q", "--prune", "origin", cwd=work)
        # The real checkout and the real git command: the setUp stubs (command, checkout_state, unpushed_work) are removed.
        self.w.checkout.state.directory = work
        real = controller_checkout.Checkout
        with (
            patch.object(controller_github, "command", new=REAL_COMMAND),
            patch.object(self.w.checkout, "checkout_state", new=real.checkout_state.__get__(self.w.checkout)),
            patch.object(self.w.checkout, "checkout_head", new=real.checkout_head.__get__(self.w.checkout)),
            patch.object(self.w.checkout, "unpushed_work", new=real.unpushed_work.__get__(self.w.checkout)),
            patch.object(self.w.checkout, "cleanup_checkout"),
        ):
            self.assertTrue(
                self.w.checkout.unpushed_work(), "the upstream is gone: unpushed_work fails closed, as before"
            )
            cp = {
                "kind": "issue",
                "number": 11,
                "url": URL,
                "phase": "postmerge",
                "pr_number": 21,
                "retry_same_task": True,
            }
            self.assertTrue(
                self.w.tasks.hand_off_checkout("issue:11", cp, label="probe", pr_head=head),
                "HEAD equal to the merged PR head is pushed: the clean checkout hands off",
            )
            self.assertFalse(
                self.w.tasks.hand_off_checkout("issue:11", cp, label="probe"),
                "without the PR head the same checkout keeps the fail-closed refusal",
            )


class PauseTests(StallCase):
    def test_pause_time_does_not_count_as_stall_time(self):
        """An intentional quota pause restarts the window on resume; the pause never counts a stall."""
        self.stage("ci")
        with patch.object(controller_github, "pr_ci_state", return_value="pending"):
            self.cycle()
            with patch.object(self.w.state, "quota_blocked", return_value=True):
                for _ in range(controller_progress.MAX_STALLED_WINDOWS + 1):
                    self.wait_out()
                    self.cycle()
            self.assertEqual(self.stored()[2] or 0, 0, "an intentional pause never counts a stalled window")
            self.assertTrue(self.w.state.load_checkpoint(), "the paused task keeps its ownership")


class QuotaTests(StallCase):
    def test_a_quota_block_does_not_postpone_an_ai_free_wait(self):
        self.pr.update(state="closed", merged_at="2026-12-29T22:19:00Z", merge_commit_sha=MERGE)
        self.stage("postmerge", ready_sha=SHA, merge_commit=MERGE)
        self.cycle()
        with patch.object(self.w.state, "quota_blocked", return_value=True):
            self.wait_out()
            self.cycle()
        self.assertEqual(self.stored()[2], 1, "postmerge needs no AI, so the missing run is still assessed")


class NormalCompletionTests(StallCase):
    def test_a_later_passing_run_for_the_exact_merge_sha_completes_the_task(self):
        self.main_ci = "missing"
        self.pr.update(state="closed", merged_at="2026-12-29T22:19:00Z", merge_commit_sha=MERGE)
        self.stage("postmerge", ready_sha=SHA, merge_commit=MERGE)
        self.cycle()
        self.wait_out()
        self.cycle()  # stalled: the run is still missing
        self.main_ci = "passed"  # the required push run later succeeds for the exact merge SHA
        self.cycle()
        self.assertEqual(
            self.w.state.load_checkpoint(), {}, "a passing exact-SHA run completes the task: no checkpoint remains"
        )
        self.assertEqual(
            self.w.state.db.load_latest_finished_checkpoint(self.w.state.name, "issue", 11)["outcome"], "completed"
        )


if __name__ == "__main__":
    unittest.main()
