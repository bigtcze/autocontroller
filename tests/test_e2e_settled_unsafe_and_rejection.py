"""Issue #312: the settled completion tests that were split out of test_e2e_settled_completion.py to shorten the
critical path of the parallel offline suite. Same fixtures, assertions and classes as before: moved whole, unchanged.

Simulated only, as in test_e2e_settled_completion.py (the fake OpenCode store, tests/e2e_opencode.py).
"""

import json
import os
import subprocess
import time

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import controller_db as cdb

import e2e_world as ew
from test_e2e_controller import R, SHA_ISSUE
from test_e2e_settled_completion import ORACLE_APPROVE, REJECTED_PREFIX, SettledBase
import controller_github  # noqa: E402
import controller_gates  # noqa: E402


class RejectionReasonTests(SettledBase):
    """Issue #256: the next recovery turn is told which check rejected the phase result."""

    REJECTED = REJECTED_PREFIX

    def rejected_once(self, git=(), *, repair=(), **pr_code) -> str:
        """Settle a coding pass the controller rejects, run one recovery turn, and return that turn's prompt."""
        issue = self.add_backlog("Feature rejected")
        step = self.finish_pr_code(issue, **pr_code)
        step["git"] = list(git)
        self.selection_then_code(issue, step, resume_plans=[{"git": list(repair)}])
        self.drive("alpha", 2)  # selection; coding (settled, but its evidence is rejected)
        self.assertEqual(self.checkpoint()["phase"], "code")
        root = self.sessions("code")[0]["session_id"]
        self.assertEqual(self.resumes_into(root), [])
        self.drive("alpha", 1)  # recovery in the same root
        resumes = self.resumes_into(root)
        self.assertEqual(len(resumes), 1)
        return resumes[0]["prompt"]

    def test_detached_head_is_named_repaired_and_the_phase_advances(self):
        # CallHarbor PR #254: PR ready and approved, checkout at the pushed head, but HEAD detached.
        prompt = self.rejected_once([["checkout", "-q", "--detach"]], repair=[["switch", "-q", "main"]])
        self.assertIn(self.REJECTED + "HEAD is detached", prompt)
        self.assertNotIn("dirty", prompt.split(self.REJECTED)[1].splitlines()[0], "only the unsatisfied check is named")
        self.assertFalse(self.pending_marker().exists())
        self.assertEqual(self.checkpoint()["phase"], "ci", "the repaired checkout lets verification advance")
        self.assertNotIn("review_feedback", self.checkpoint())
        pr = self.open_pr()
        self.gh.set_checks(R, pr["number"], SHA_ISSUE, [{"name": "required", "bucket": "pass"}])
        self.drive("alpha", 2)
        self.assertEqual(self.merges()[0][-1], SHA_ISSUE)

    def test_unrepaired_detached_head_is_reported_by_the_wrapper_and_named_again(self):
        self.rejected_once([["checkout", "-q", "--detach"]])
        self.assertIn("Repository is not ready after recovery: HEAD is detached", self.wrapper_log_text())
        self.assertTrue(self.pending_marker().exists())
        cp = self.checkpoint()
        self.assertEqual(cp["phase"], "code")
        self.assertIn("HEAD is detached", cp["review_feedback"], "a fresh root would get the same reason")
        for key, entry in cdb.read_retries(self.world.worker("alpha")).items():
            cdb.seed_retry(self.world.worker("alpha"), key, {**entry, "until": 0})
        self.drive("alpha", 1)
        prompts = [r["prompt"] for r in self.resumes_into(self.sessions("code")[0]["session_id"])]
        self.assertEqual(len(prompts), 2)
        self.assertIn(self.REJECTED + "HEAD is detached", prompts[1])

    def test_missing_upstream_is_named(self):
        prompt = self.rejected_once([["switch", "-q", "-c", "feature"]])
        self.assertIn(
            self.REJECTED + "branch feature has no usable upstream; push it with its upstream set only after "
            "the oracle approve and complete local verification of that exact tree",
            prompt,
        )

    def test_dirty_checkout_is_named(self):
        # Every tracked file leaves the index but stays on disk: uncommitted work on a pushed branch.
        prompt = self.rejected_once([["rm", "-r", "-q", "--cached", "."]], repair=[["reset", "-q"]])
        self.assertIn(self.REJECTED + "Checkout is dirty", prompt)
        self.assertEqual(self.checkpoint()["phase"], "ci")

    def test_unfinished_git_operation_is_named_instead_of_retrying_the_release_forever(self):
        # Clean tree, pushed branch and an approved PR: only the wrapper's release check refuses.
        prompt = self.rejected_once(
            [["update-ref", "CHERRY_PICK_HEAD", "HEAD"]], repair=[["update-ref", "-d", "CHERRY_PICK_HEAD"]]
        )
        self.assertIn(self.REJECTED + "an unfinished Git cherry-pick is in progress", prompt)
        self.assertEqual(self.checkpoint()["phase"], "ci")

    def test_rejected_oracle_evidence_is_named(self):
        interrupted = {"title": "review", "agent": "oracle", "outcome": "interrupted", "snapshot_tree": "head"}
        prompt = self.rejected_once(descendants=[interrupted])
        self.assertIn(self.REJECTED + "independent `oracle` review evidence was not accepted", prompt)
        self.assertIn("has outcome interrupted", prompt)

    def test_missing_verification_on_a_draft_pr_is_named(self):
        prompt = self.rejected_once(draft=True)
        self.assertIn(
            "is still a draft; complete the independent `oracle` review, then the required local verification", prompt
        )

    def named(self, prompt: str) -> str:
        return prompt.split(self.REJECTED)[1].splitlines()[0]

    def test_fresh_root_is_told_its_own_problem_not_the_retired_roots(self):
        issue = self.add_backlog("Feature fresh root")
        fresh = self.finish_pr_code(issue, descendants=[ORACLE_APPROVE, {"title": "late", "active_polls": 2}])
        fresh["git"] = [["checkout", "-q", "--detach"]]
        self.world.script(
            "alpha",
            [{"output": "AUTOCONTROLLER_SELECT_ISSUE #%d" % issue}, self.finish_pr_code(issue, pr=False), fresh],
        )
        self.world.script_resume("alpha", "code", [{"git": [["switch", "-q", "main"]]}])
        self.drive("alpha", 2)  # selection; coding, rejected because it has no PR
        self.world.worker("alpha").budget.request_fresh_root("timeout")
        self.drive("alpha", 1)  # fresh root: opens the PR, detaches HEAD, then needs a reconciliation turn
        old, new = [s["session_id"] for s in self.sessions("code")]
        self.assertEqual(self.resumes_into(old), [])
        self.assertEqual([self.named(r["prompt"])[:16] for r in self.resumes_into(new)], ["HEAD is detached"])

    def test_later_turn_in_one_run_reports_the_live_checkout(self):
        issue = self.add_backlog("Feature later turn")
        self.selection_then_code(
            issue,
            self.finish_pr_code(issue, pr=False),
            resume_plans=[
                {"git": [["checkout", "-q", "--detach"]], "descendants": [{"title": "late", "active_polls": 2}]},
                {"git": [["switch", "-q", "main"]]},
            ],
        )
        self.drive("alpha", 3)
        first, second = [r["prompt"] for r in self.resumes_into(self.sessions("code")[0]["session_id"])]
        self.assertIn("no open linked PR exists", self.named(first))
        self.assertTrue(self.named(second).startswith("HEAD is detached"), self.named(second))

    def test_push_problem_names_the_cause_and_a_git_failure_is_not_a_rejection(self):
        from unittest.mock import patch

        worker = self.world.worker("alpha")

        def git(*argv):
            controller_github.command(["git", "-C", str(worker.state.directory), *argv])

        real = controller_github.command
        pr = {"number": 1, "state": "open", "draft": False, "head": {"sha": SHA_ISSUE}}

        def failing(*names):
            def run(argv, *args, **kwargs):
                if any(name in argv for name in names):
                    raise ew.ctl.ControllerError("simulated Git failure")
                return real(argv, *args, **kwargs)

            return patch.object(controller_github, "command", run)

        for names in (("rev-list",), ("rev-list", "for-each-ref")):  # a synced branch whose check cannot be read
            with self.subTest(names=names), failing(*names), self.assertRaises(ew.ctl.ControllerError):
                worker.gates.code_evidence_complete("issue", 1, pr)
            self.assertEqual(worker.gates.phase_rejection, "")
        git("commit", "-q", "--allow-empty", "-m", "local only")
        self.assertFalse(worker.gates.code_evidence_complete("issue", 1, pr))
        self.assertIn("commits that are not pushed", worker.gates.phase_rejection)
        git("update-ref", "-d", "refs/remotes/origin/main")
        self.assertFalse(worker.gates.code_evidence_complete("issue", 1, pr))
        self.assertIn("branch main has no usable upstream", worker.gates.phase_rejection)

    def test_reason_quoting_an_undecodable_file_name_can_be_stored_and_sent(self):
        from unittest.mock import patch

        worker = self.world.worker("alpha")
        pr = {"number": 1, "state": "open", "draft": False, "head": {"sha": SHA_ISSUE}}
        with patch.object(worker.gates, "review_evidence", return_value=(None, "file x\udcff\ndiffers", None)):
            self.assertFalse(worker.gates.code_evidence_complete("issue", 1, pr))
        self.assertIn("file x? differs", worker.gates.phase_rejection)
        worker.gates.phase_rejection.encode("utf-8")

    def test_unavailable_review_listing_starts_no_recovery_turn(self):
        from unittest.mock import patch

        issue = self.add_backlog("Feature infrastructure")
        self.selection_then_code(issue, self.finish_pr_code(issue, descendants=[]), resume_plans=[{}])
        self.drive("alpha", 2)  # selection; coding (settled, no oracle review)
        with patch.object(
            controller_gates.Gates,
            "review_evidence",
            side_effect=ew.ctl.ControllerError("OpenCode review listing unavailable"),
        ):
            with self.assertRaises(ew.ctl.ControllerError):
                self.drive("alpha", 1)
        self.assertEqual(self.resumes_into(self.sessions("code")[0]["session_id"]), [], "no paid turn for an outage")
        self.assertNotIn("unavailable", self.checkpoint().get("review_feedback") or "")


class UnsafeCheckoutRecoveryTests(SettledBase):
    """Issue #258: a checkout the wrapper finds unsafe in phase ci is repaired by one agent turn, and recovery that
    leaves it unsafe takes the retry backoff. The controller never switches branches or aborts Git operations."""

    # case -> (argv that breaks the checkout, argv that repairs it, the problem the agent must be told)
    CASES = {
        "detached": ([["checkout", "-q", "--detach"]], [["switch", "-q", "main"]], "HEAD is detached"),
        "operation": (
            [["update-ref", "CHERRY_PICK_HEAD", "HEAD"]],
            [["update-ref", "-d", "CHERRY_PICK_HEAD"]],
            "an unfinished Git cherry-pick is in progress",
        ),
    }
    FINAL = {"outcome": "succeeded", "finish": "stop"}

    def git(self, *argv: str) -> str:
        return subprocess.run(
            ["git", "-C", self.checkout, *argv], capture_output=True, text=True, check=True, timeout=60
        ).stdout.strip()

    def controller_state(self) -> tuple[str, str, bool]:
        """HEAD, the checked-out branch and whether CHERRY_PICK_HEAD exists: what the controller must never change."""
        operation = self.git("rev-parse", "--git-path", "CHERRY_PICK_HEAD")
        path = operation if os.path.isabs(operation) else os.path.join(self.checkout, operation)
        return self.git("rev-parse", "HEAD"), self.git("rev-parse", "--abbrev-ref", "HEAD"), os.path.exists(path)

    def reach_ci_then_break(self, case: str) -> int:
        """A PR approved and its marker released, so the task is in ci; then the checkout is broken outside any agent."""
        issue = self.add_backlog("Feature unsafe " + case)
        self.selection_then_code(issue, self.finish_pr_code(issue))
        self.drive("alpha", 2)  # selection; coding settles and releases its marker; the task reaches ci
        self.assertEqual(self.checkpoint()["phase"], "ci")
        self.assertFalse(self.pending_marker().exists())
        for argv in self.CASES[case][0]:
            self.git(*argv)
        return issue

    def assert_named_and_repaired(self, case: str) -> None:
        _, repair, problem = self.CASES[case]
        issue = self.reach_ci_then_break(case)
        before = self.controller_state()
        self.drive("alpha", 1)  # ci: the wrapper's finding routes the task to code behind the retry backoff
        self.assertEqual(self.checkpoint()["phase"], "code")
        self.assertEqual(len(self.sessions("code")), 1, "the backoff holds the paid turn")
        self.assertEqual(
            self.controller_state(), before, "the controller never moved HEAD, the branch or the operation"
        )
        self.expire_retries("alpha")
        self.world.script("alpha", [{"git": repair, "root_final": self.FINAL, "output": "repaired the checkout"}])
        self.drive("alpha", 2)  # one new turn is named and repairs it; the task returns to ci
        turns = self.sessions("code")[1:]
        self.assertEqual(len(turns), 1, "exactly one new agent turn")
        self.assertIn("Before the task: the checkout has a problem: " + problem, turns[0]["prompt"])
        self.assertEqual(self.checkpoint()["phase"], "ci")
        pr = self.open_pr()
        self.gh.set_checks(R, pr["number"], SHA_ISSUE, [{"name": "required", "bucket": "pass"}])
        self.drive("alpha", 2)
        self.assertEqual(self.merges()[0][-1], SHA_ISSUE)
        self.assertEqual(self.gh.issue(R, issue)["state"], "closed")

    def test_detached_head_in_ci_is_named_repaired_and_merged(self):
        self.assert_named_and_repaired("detached")

    def test_unfinished_operation_in_ci_is_named_repaired_and_merged(self):
        self.assert_named_and_repaired("operation")

    def assert_unrepaired_backs_off(self, case: str) -> None:
        """Every due pass runs one same-root turn that settles with the checkout still broken, so each one records
        the retry backoff; passes before it is due start nothing. Pass 3 is the budget's refused fresh root."""
        issue = self.reach_ci_then_break(case)
        before = self.controller_state()
        self.drive("alpha", 1)  # ci: named, routed to code behind its backoff
        self.assertEqual(self.checkpoint()["phase"], "code")
        self.expire_retries("alpha")
        self.world.script("alpha", [{"root_final": self.FINAL, "output": "coding left the checkout as it was"}])
        self.world.script_resume("alpha", "code", [{}] * 4)  # each later turn settles and leaves the checkout unsafe
        self.drive(
            "alpha", 1
        )  # the new coding turn settles unsafe: the marker is kept; no backoff yet (recovery turns record it)
        self.assertTrue(self.pending_marker().exists(), "the unsafe root is kept, not released")
        root = self.marker_doc()["session_id"]
        self.assertEqual(root, self.sessions("code")[-1]["session_id"], "the kept marker owns the new coding root")
        failures, turns, refused = [], [], []
        for due in range(5):
            self.expire_retries("alpha")
            resumes_before = len(self.resumes_into_any())
            self.drive("alpha", 1)  # this pass is due
            added = len(self.resumes_into_any()) - resumes_before
            entry = cdb.read_retries(self.world.worker("alpha"))[f"issue:{issue}"]
            if added:
                self.assertEqual(added, 1, f"due pass {due}: one same-root recovery turn")
                self.assertEqual(self.resumes_into_any()[-1]["session_id"], root, f"due pass {due}: the same root")
                self.assertGreater(entry["until"], time.time(), f"due pass {due}: the backoff is recorded")
                turns.append(due)
                failures.append(entry["failures"])
                after = len(self.resumes_into_any())
                self.drive("alpha", 3)  # the backoff is in the future: passes before it is due start no turn
                self.assertEqual(len(self.resumes_into_any()), after, f"due pass {due}: no turn before it is due")
            else:
                # The budget's refused fresh-root request (exit 75): no turn and no backoff of its own; the same root is kept.
                refused.append(due)
                self.assertEqual(self.marker_doc()["session_id"], root, f"due pass {due}: no new root")
                self.assertEqual(self.sessions("code")[-1]["session_id"], root, f"due pass {due}: no new root")
                self.assertEqual(
                    entry["failures"], failures[-1], f"due pass {due}: the refused request adds no failure"
                )
            self.assertEqual(
                self.controller_state(), before, "the controller never moved HEAD, the branch or the operation"
            )
        self.assertEqual(len(refused), 1, "exactly one budget-refused pass in five due passes")
        self.assertEqual(len(turns), 4, "four admitted same-root turns around that refusal")
        self.assertEqual(failures, sorted(failures), "the failure count never falls")
        self.assertEqual(len(set(failures)), len(failures), "the failure count grows on every admitted turn")
        self.assertTrue(self.pending_marker().exists(), "the unsafe root is kept, not released")

    def test_unrepaired_detached_head_takes_the_backoff_on_every_due_turn(self):
        self.assert_unrepaired_backs_off("detached")

    def test_unrepaired_unfinished_operation_takes_the_backoff_on_every_due_turn(self):
        self.assert_unrepaired_backs_off("operation")

    def test_task_without_a_pr_is_refused_on_an_unsafe_checkout(self):
        # A coding task that never reached ci owns no PR: the controller must not admit a repair run on a detached HEAD.
        issue = self.add_backlog("Feature no PR unsafe")
        cdb.seed_checkpoint(
            self.world.worker("alpha"),
            {"kind": "issue", "number": issue, "url": f"https://github.com/{R}/issues/{issue}", "phase": "code"},
        )
        self.git("checkout", "-q", "--detach")
        self.drive("alpha", 1)
        self.assertEqual(self.sessions("code"), [], "no session is started for a task without a PR")
        self.assertIn("Repository is not ready", self.wrapper_log_text())
        self.assertEqual(self.checkpoint()["phase"], "code", "the checkpoint is kept, not finished")

    def assert_timeout_on_unsafe_checkout_continues_the_same_root(self, case: str, *, with_pr: bool) -> None:
        """Issue #260 gap 1: a recovery timeout that leaves the checkout unsafe keeps the same root and its agent turn.

        The real wrapper refuses to retire the stopped root (exit 3) and keeps the marker. The due pass drops the
        timeout request and starts nothing; passes before the backoff is due start nothing; the next due pass runs one
        turn in the same root, which names the problem, and repairing the checkout lets the task advance.
        """
        import e2e_opencode as op

        issue = self.add_backlog("Feature timeout unsafe " + case)
        worker = self.world.worker("alpha")
        if with_pr:
            self.selection_then_code(issue, self.finish_pr_code(issue))
            self.drive("alpha", 2)  # selection; coding settles and releases its marker; the task reaches ci
            self.assertEqual(self.checkpoint()["phase"], "ci")
            for argv in self.CASES[case][0]:
                self.git(*argv)
            checkpoint = {k: v for k, v in self.checkpoint().items() if k != "revision"}
            worker.state.save_checkpoint({**checkpoint, "phase": "code"})  # a recovery phase that still owns the PR
        else:
            cdb.seed_checkpoint(
                worker,
                {"kind": "issue", "number": issue, "url": f"https://github.com/{R}/issues/{issue}", "phase": "code"},
            )
            for argv in self.CASES[case][0]:
                self.git(*argv)
        title = f"alpha code #{issue} [guard:timeout-1]"
        self.seed_root("ses_timed_out_root", title=title)
        self.world.set_active_polls("ses_timed_out_root", 0)
        op._execution(self.world.e2e, "ses_timed_out_root", "interrupted", reason="user")  # stopped, not active
        self.seed_marker("ses_timed_out_root", title=title)
        worker.budget.request_fresh_root("timeout")
        before = self.controller_state()
        root = self.marker_doc()["session_id"]
        sessions_before = len(self.sessions("code"))
        resumes_before = len(self.resumes_into_any())
        self.expire_retries("alpha")
        self.drive("alpha", 1)  # due: the refused retire drops the timeout request and starts no turn
        self.assertFalse(worker.budget.fresh_root_due() is not None, "the refused timeout request is dropped")
        self.assertTrue(self.pending_marker().exists(), "the root is stopped but kept: marker preserved")
        self.assertEqual(self.marker_doc()["session_id"], root, "no fresh root replaces it")
        self.assertEqual(len(self.sessions("code")), sessions_before, "no new root session")
        self.assertEqual(
            self.controller_state(), before, "the controller never moved HEAD, the branch or the operation"
        )
        self.assertEqual(len(self.resumes_into_any()), resumes_before, "the refused pass starts no turn")
        self.drive("alpha", 3)  # passes before the backoff is due start nothing
        self.assertEqual(len(self.resumes_into_any()), resumes_before, "no turn before the backoff is due")
        self.expire_retries("alpha")
        self.world.script_resume(
            "alpha", "code", [{"git": self.CASES[case][1], "root_final": self.FINAL, "output": "repaired the checkout"}]
        )
        self.drive("alpha", 1)  # the next due pass: one turn in the same root, named and repairing
        turns = self.resumes_into_any()[resumes_before:]
        self.assertEqual(len(turns), 1, "exactly one same-root turn")
        self.assertEqual(turns[0]["session_id"], root, "the same root")
        self.assertIn("Unsatisfied at the last check: " + self.CASES[case][2], turns[0]["prompt"])
        self.assertEqual(self.controller_state()[0], before[0], "the repair keeps the same commit")
        if with_pr:
            self.drive("alpha", 1)  # the repaired checkout lets the PR-owning task return to ci
            self.assertEqual(self.checkpoint()["phase"], "ci", "the repaired task advances")

    def test_timeout_on_a_detached_head_without_a_pr_continues_the_same_root(self):
        self.assert_timeout_on_unsafe_checkout_continues_the_same_root("detached", with_pr=False)

    def test_timeout_on_an_unfinished_operation_with_a_pr_continues_the_same_root(self):
        self.assert_timeout_on_unsafe_checkout_continues_the_same_root("operation", with_pr=True)

    def test_timeout_on_an_unsafe_checkout_with_an_active_root_keeps_the_root_and_request(self):
        # Negative: the root is not verifiably stopped (its interrupt is ignored), so retirement is refused with exit 2.
        # The request and the marker stay, and nothing is resumed or replaced.
        issue = self.add_backlog("Feature timeout active unsafe")
        worker = self.world.worker("alpha")
        cdb.seed_checkpoint(
            worker, {"kind": "issue", "number": issue, "url": f"https://github.com/{R}/issues/{issue}", "phase": "code"}
        )
        self.git("checkout", "-q", "--detach")
        title = f"alpha code #{issue} [guard:timeout-2]"
        self.seed_root("ses_active_root", title=title, active_polls=-1, ignore_interrupts=True)
        self.seed_marker("ses_active_root", title=title)
        worker.budget.request_fresh_root("timeout")
        before = self.controller_state()
        sessions_before = len(self.sessions("code"))
        rc, out = self.direct(
            "--retire-timed-out-root", quota=True
        )  # the controller's mode: refuses from the observation
        self.assertEqual(rc, 2, out)
        self.assertIn("not positively stopped", out)
        self.assertTrue(self.pending_marker().exists(), "the marker is preserved")
        self.expire_retries("alpha")
        self.drive("alpha", 1)
        self.assertEqual(worker.budget.fresh_root_due(), "timeout", "the timeout request is kept")
        self.assertEqual(self.marker_doc()["session_id"], "ses_active_root", "the marker and root are kept")
        self.assertEqual(len(self.sessions("code")), sessions_before, "no fresh root is started")
        self.assertEqual(self.resumes_into_any(), [], "nothing is resumed")
        self.assertEqual(
            self.controller_state(), before, "the controller never moved HEAD, the branch or the operation"
        )

    def test_replaced_root_recovery_turn_that_leaves_the_checkout_unsafe_takes_the_backoff(self):
        # Issue #260 gap 2: the old root had 2 admitted turns. The fresh root's one recovery turn is compared with its own
        # count (0 at its start), so it is admitted and the unsafe checkout records the backoff.
        issue = self.add_backlog("Feature replaced root unsafe")
        worker = self.world.worker("alpha")
        # The late subagent forces one recovery turn and is idle after it, so the root then settles with HEAD detached.
        late = {"title": "late", "active_polls": 2, "outcome": "succeeded"}
        fresh = self.finish_pr_code(issue, descendants=[ORACLE_APPROVE, late])
        fresh["git"] = [["checkout", "-q", "--detach"]]  # the fresh root opens the PR, then leaves HEAD detached
        self.world.script(
            "alpha",
            [{"output": "AUTOCONTROLLER_SELECT_ISSUE #%d" % issue}, self.finish_pr_code(issue, pr=False), fresh],
        )
        self.drive("alpha", 2)  # selection; coding, rejected because it has no PR
        old = self.sessions("code")[0]["session_id"]
        self.assertEqual(self.marker_doc()["session_id"], old, "the rejected coding root keeps its marker")
        marker = self.marker_doc()
        marker["resume_attempts"] = 2  # the old root's two admitted turns, as the issue describes
        self.pending_marker().write_text(json.dumps(marker, sort_keys=True), encoding="utf-8")
        self.assertEqual(
            self.marker_doc()["resume_attempts"], 2, "the old root carries a nonzero count before replacement"
        )
        worker.budget.request_fresh_root("timeout")
        self.world.script_resume(
            "alpha", "code", [{"root_final": self.FINAL}]
        )  # the one recovery turn leaves HEAD detached
        self.assertEqual(cdb.read_retries(worker), {}, "no backoff before the replaced root runs")
        self.drive("alpha", 1)  # retire the old root; the fresh root opens the PR and needs one reconciliation turn
        new = self.sessions("code")[-1]["session_id"]
        self.assertNotEqual(new, old, "the fresh root replaces the old one")
        self.assertEqual(self.resumes_into(old), [])
        self.assertEqual(len(self.resumes_into(new)), 1, "the replaced root makes one recovery turn in the same run")
        entry = cdb.read_retries(worker).get(f"issue:{issue}", {})
        self.assertGreater(
            entry.get("until", 0), time.time(), "the recovery turn that left the checkout unsafe records the backoff"
        )
        resumes = len(self.resumes_into_any())
        self.drive("alpha", 3)  # passes before the backoff is due start no turn
        self.assertEqual(len(self.resumes_into_any()), resumes, "no turn before the backoff is due")

    def test_invalid_checkout_problem_report_in_ci_starts_no_agent_and_keeps_phase_ci(self):
        # #258/#260: the controller fails closed on any report it cannot trust. Only the wrapper's --checkout-problem
        # call is patched; the checkout and the marker stay real, so the cycle must raise before any agent starts.
        from unittest.mock import patch

        self.reach_ci_then_break("operation")
        real_command = controller_github.command
        bad_reports = {
            "nonzero exit": ew.ctl.ControllerError("Command rc=2: --checkout-problem: simulated"),
            "non-JSON": "{not json",
            "missing key": '{"other": null}',
            "wrong type": '{"problem": 7}',
        }
        for name, report in bad_reports.items():

            def fake(argv, *args, _report=report, **kwargs):
                if argv[-1:] == ["--checkout-problem"]:
                    if isinstance(_report, Exception):
                        raise _report
                    return _report
                return real_command(argv, *args, **kwargs)

            with self.subTest(report=name), patch.object(controller_github, "command", fake):
                with self.assertRaises(ew.ctl.ControllerError):
                    self.drive("alpha", 1)
                self.assertEqual(self.checkpoint()["phase"], "ci", "the phase is kept")
                self.assertEqual(len(self.sessions("code")), 1, "no new agent session started")

    def test_unreadable_git_state_in_ci_starts_no_agent_and_keeps_phase_ci(self):
        # Real Git state, not a patched checkout_problem: the checkout's HEAD file is unreadable, so the real wrapper
        # cannot verify the checkout and must exit 2. The task stays in ci; the controller changes nothing it can read.
        self.reach_ci_then_break("operation")
        before_branch = self.git("rev-parse", "--abbrev-ref", "HEAD")
        head_path = os.path.join(self.checkout, ".git", "HEAD")
        with open(head_path, "rb") as handle:
            head_bytes = handle.read()
        os.remove(head_path)
        try:
            rc, out = self.direct("--checkout-problem", quota=True)
            self.assertEqual(rc, 2, out)
            self.assertIn("CHECKOUT PROBLEM UNVERIFIED", out)
            with self.assertRaises(ew.ctl.ControllerError):
                self.drive("alpha", 1)
            self.assertEqual(self.checkpoint()["phase"], "ci")
            self.assertEqual(len(self.sessions("code")), 1, "no new agent session started")
            self.assertFalse(os.path.exists(head_path), "the controller never recreated the unreadable HEAD")
        finally:
            with open(head_path, "wb") as handle:
                handle.write(head_bytes)
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD"), before_branch, "the branch is unchanged")
        self.assertTrue(
            os.path.exists(os.path.join(self.checkout, ".git", "CHERRY_PICK_HEAD")),
            "CHERRY_PICK_HEAD still exists: the controller never aborted the operation",
        )

    def test_crash_before_the_first_turn_on_an_unsafe_checkout_recovers_the_same_task(self):
        # The guard saved its `starting` marker, then died before the root was allocated. The checkout is still unsafe:
        # the start rule must admit the next run, not wait forever on the checkout.
        issue = self.reach_ci_then_break("detached")
        self.drive("alpha", 1)  # ci names it and routes to code behind the backoff
        self.expire_retries("alpha")
        worker = self.world.worker("alpha")
        self.seed_marker("ses_crashed_start", title=f"alpha code #{issue} [guard:crash-1]", status="starting")
        marker = self.marker_doc()
        marker.update(session_allocated=False, requested_title=f"alpha code #{issue}")
        self.pending_marker().write_text(json.dumps(marker), encoding="utf-8")
        self.assertEqual(
            worker.execution.observe_pending()["state"], "unstarted", "a never-allocated root is reported unstarted"
        )
        self.world.script(
            "alpha", [{"git": self.CASES["detached"][1], "root_final": self.FINAL, "output": "repaired the checkout"}]
        )
        self.drive("alpha", 2)
        self.assertEqual(len(self.sessions("code")), 2, "the crashed start is retried once, with the repair turn")
        self.assertIn(
            "Before the task: the checkout has a problem: HEAD is detached", self.sessions("code")[-1]["prompt"]
        )
        self.assertEqual(self.checkpoint()["phase"], "ci")

    def test_crash_with_an_allocated_root_on_an_unsafe_checkout_recovers_the_same_root(self):
        # The root session was created but never executed. Its marker is allocated, so observe_pending must report it
        # unstarted, and the start rule admits the same root's first turn on the unsafe checkout.
        issue = self.reach_ci_then_break("detached")
        self.drive("alpha", 1)  # ci names it and routes to code behind the backoff
        self.expire_retries("alpha")
        sid = "ses_allocated_unstarted"
        title = f"alpha code #{issue} [guard:alloc-1]"
        self.seed_root(sid, title=title)  # the exact root exists: the guard created it, then died before any execution
        self.world.opencode_store(
            lambda doc: doc["sessions"][sid].update(metadata={"autocontroller": {"project": "alpha", "root": True}})
        )
        self.seed_marker(sid, title=title, status="starting")
        marker = self.marker_doc()
        marker.update(session_allocated=False, requested_title=f"alpha code #{issue}", started=time.time() - 20000)
        self.pending_marker().write_text(json.dumps(marker), encoding="utf-8")
        self.assertEqual(self.world.worker("alpha").execution.observe_pending()["state"], "unstarted")
        self.world.script(
            "alpha", [{"git": self.CASES["detached"][1], "root_final": self.FINAL, "output": "repaired the checkout"}]
        )
        self.drive("alpha", 2)
        admitted = [r for r in self.log_rows() if r.get("kind") == "session" and r.get("session_id") == sid]
        self.assertEqual(len(admitted), 1, "the allocated root runs once on its exact ID, not waited on")
        self.assertIn("Before the task: the checkout has a problem: HEAD is detached", admitted[0]["prompt"])
        self.assertEqual(self.checkpoint()["phase"], "ci")
