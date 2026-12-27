"""Golden Standard upgrades (issue #129): version comparison, one idempotent Issue, and exact-commit verification."""

import base64
import unittest
from unittest.mock import patch

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import bootstrap_policy
import controller_db as cdb
import controller_github
import controller_standard
import managed_runtime
from controller_base import ControllerError, GitHubRateLimited
from test_admission_and_authority import (
    BOOT,
    MERGE,
    OTHER,
    REPO,
    SHA,
    ControllerCase,
    board_item,
    bootstrap_pr,
    issue_url,
)

PACKAGED = int(bootstrap_policy.VERSION)
VIEWER = {"login": "example-controller", "id": 8008}
MARKER_PATH = f"repos/{REPO}/contents/{bootstrap_policy.MARKER}"


class UpgradeCase(ControllerCase):
    """One outdated project whose GitHub side is a marker text (None: absent), a list of Issues and a board."""

    def setUp(self):
        super().setUp()
        self.w.state.global_cfg["standard_upgrades"] = True
        self.marker: str | None = "1"
        self.issues: list[dict] = []
        self.board: set[int] = set()
        self.readable = True
        self.writes: list[str] = []
        self.gh_json.side_effect = self.github
        self.p(controller_github, "gh_api_pages", side_effect=lambda *a, **k: list(self.issues))
        self.p(self.w.state.project, "item", side_effect=lambda n: board_item(n) if n in self.board else None)

    def github(self, *args, **kwargs):
        path = next((a for a in args if a.startswith("repos/") or a == "user"), "")
        fields = dict(a.split("=", 1) for a in args if a.startswith(("title=", "body=")))
        if args[:2] == ("project", "item-add"):
            self.writes.append("item-add")
            self.board.add(int(args[args.index("--url") + 1].rsplit("/", 1)[1]))
            return {"id": "x"}
        if "POST" in args:
            self.writes.append("POST")
            self.issues.append(self.issue(100 + len(self.issues), **fields))
            return self.issues[-1]
        if "PATCH" in args:
            self.writes.append("PATCH")
            issue = next(i for i in self.issues if path.endswith(f"/{i['number']}"))
            issue.update(fields)
            return issue
        if path == "user":
            return VIEWER
        if path == f"repos/{REPO}":
            if not self.readable:
                raise ControllerError("gh: Not Found (HTTP 404)")
            return {"full_name": REPO}
        if path.startswith(f"repos/{REPO}/branches/"):
            return {"commit": {"sha": SHA}}
        if path.startswith(MARKER_PATH):
            if self.marker is None:
                raise ControllerError("gh: Not Found (HTTP 404)")
            return {"encoding": "base64", "content": base64.b64encode(self.marker.encode()).decode()}
        if "git/trees" in path:
            files = (*bootstrap_policy.REQUIRED, "mise.toml", "renovate.json")
            return {"tree": [{"path": p, "type": "blob", "mode": "100644", "size": 1} for p in files]}
        raise AssertionError(f"unfixtured GitHub call: {args[:4]}")

    @staticmethod
    def issue(number, *, version=PACKAGED, state="open", user=VIEWER, title="", body=None):
        text = controller_standard.issue_text(version)[1] if body is None else body
        return {"number": number, "state": state, "user": user, "title": title, "body": text}

    def reconcile(self):
        """One check by a new process."""
        upgrades = controller_standard.StandardUpgrades(self.w.state, self.w.workflow)
        upgrades.reconcile()
        self.w.standard = upgrades
        return upgrades

    def recorded(self):
        runtime = self.w.state.db.load_runtime(self.w.state.name)
        return runtime.get("standard_issue"), runtime.get("standard_target")


class SchedulingTests(UpgradeCase):
    def test_outdated_or_unmarked_project_gets_one_admitted_issue_across_restarts(self):
        for marker in ("1", None):
            with self.subTest(marker=marker):
                self.marker, self.issues, self.board, self.writes = marker, [], set(), []
                for _ in range(3):
                    self.reconcile()
                self.assertEqual(self.writes, ["POST", "item-add"])
                self.assertEqual(self.recorded(), (100, PACKAGED))

    def test_one_process_checks_once(self):
        upgrades = self.reconcile()
        calls = self.gh_json.call_count
        upgrades.reconcile()
        self.assertEqual(self.gh_json.call_count, calls)

    def test_current_newer_malformed_and_unauthorized_projects_are_untouched(self):
        for marker, enabled in ((str(PACKAGED), True), (str(PACKAGED + 1), True), ("latest", True), ("1", False)):
            with self.subTest(marker=marker, enabled=enabled):
                self.marker = marker
                self.w.state.global_cfg["standard_upgrades"] = enabled
                self.reconcile()
                self.assertEqual((self.writes, self.recorded()), ([], (None, None)))

    def test_unreadable_repository_is_not_an_absent_marker(self):
        self.marker, self.readable = None, False
        self.reconcile()
        self.assertEqual(self.writes, [])

    def test_lost_create_answer_and_failed_admission_are_resumed_without_a_duplicate(self):
        real = self.github

        def lost(*args, **kwargs):
            answer = real(*args, **kwargs)
            if "POST" in args:
                raise ControllerError("connection reset")
            return answer

        def refused(*args, **kwargs):
            if args[:2] == ("project", "item-add"):
                raise ControllerError("HTTP 502")
            return real(*args, **kwargs)

        clock = self.p(controller_standard.time, "monotonic", return_value=1e6)
        self.gh_json.side_effect = lost
        upgrades = self.reconcile()  # the failure is contained: other work goes on
        self.assertEqual(self.recorded(), (None, None))
        self.gh_json.side_effect = refused
        calls = self.gh_json.call_count
        upgrades.reconcile()
        self.assertEqual(self.gh_json.call_count, calls, "a failed check is not repeated on every pass")
        clock.return_value += controller_standard.RETRY_SECONDS
        upgrades.reconcile()
        self.assertEqual((self.recorded(), self.board), ((100, PACKAGED), set()))
        self.gh_json.side_effect = real
        clock.return_value += controller_standard.RETRY_SECONDS
        upgrades.reconcile()  # the same process retries until it succeeds
        self.assertEqual((self.writes, self.board), (["POST", "item-add"], {100}))

    def test_rate_limit_is_not_swallowed(self):
        self.gh_json.side_effect = GitHubRateLimited("core", 9e9)
        with self.assertRaises(GitHubRateLimited):
            self.reconcile()

    def test_open_issue_for_a_skipped_version_is_retargeted(self):
        self.issues = [self.issue(40, version=PACKAGED - 1, title="old")]
        self.reconcile()
        self.assertEqual(self.writes, ["PATCH", "item-add"])
        self.assertEqual(self.recorded(), (40, PACKAGED))
        self.assertEqual((self.issues[0]["title"], self.issues[0]["body"]), controller_standard.issue_text(PACKAGED))

    def test_closed_issue_declines_only_its_own_version(self):
        self.issues = [self.issue(40, version=PACKAGED - 1, state="closed"), self.issue(41, state="closed")]
        self.reconcile()
        self.assertEqual(self.writes, [])
        del self.issues[1]
        self.reconcile()
        self.assertEqual(self.writes, ["POST", "item-add"])

    def test_reopened_issue_with_a_done_card_returns_to_the_backlog(self):
        self.issues = [self.issue(40)]
        for status, moved in (("Done", True), ("Backlog", False), ("In Progress", False)):
            with (
                self.subTest(status=status),
                patch.object(self.w.state.project, "item", side_effect=lambda n, status=status: board_item(n, status)),
            ):
                self.set_status.reset_mock()
                self.reconcile()
                self.assertEqual([c.args[1] for c in self.set_status.call_args_list], ["Backlog"] if moved else [])

    def test_marker_text_of_another_account_or_inside_a_body_is_ignored(self):
        self.issues = [
            self.issue(40, user={"login": VIEWER["login"], "id": 666}),
            self.issue(41, body="quoted: " + controller_standard.issue_text(PACKAGED)[1]),
        ]
        self.reconcile()
        self.assertEqual(self.recorded(), (102, PACKAGED))

    def test_two_open_upgrade_issues_are_never_chosen_between(self):
        self.issues = [self.issue(40), self.issue(41)]
        self.reconcile()
        self.assertEqual((self.writes, self.recorded()), ([], (None, None)))


class WorkerTests(UpgradeCase):
    def offered(self):
        """The Issue numbers one worker pass offers to the selector."""
        with (
            patch.object(self.w.selection, "select_next_issue") as select,
            patch.object(self.w.selection, "actionable_issues", side_effect=lambda items: items),
            patch.object(self.w.selection, "poll_blockers"),
            patch.object(self.w.ticket, "open_work", return_value=True),
        ):
            self.w.one_iteration()
        return [i["number"] for call in select.call_args_list for i in call.args[0]]

    def test_startup_pass_schedules_the_upgrade_and_offers_it_as_normal_work(self):
        self.items.side_effect = lambda: [board_item(OTHER), *(board_item(n) for n in sorted(self.board))]
        self.assertEqual(self.offered(), [OTHER, 100])

    def test_a_failed_check_does_not_stop_other_work(self):
        self.items.return_value = [board_item(OTHER)]
        self.readable, self.marker = False, None
        self.assertEqual(self.offered(), [OTHER])

    def test_in_flight_work_is_finished_before_the_check(self):
        checkpoint = {"kind": "issue", "number": OTHER, "url": issue_url(OTHER), "phase": "code", "started": 1.0}
        self.w.state.save_checkpoint({**checkpoint, "retry_same_task": True})
        with patch.object(self.w, "_cycle") as cycle:
            self.w.one_iteration()
        self.assertEqual(cycle.call_args.args[:2], ("issue", OTHER))
        self.assertEqual(self.writes, [])

    def test_resumed_selection_does_not_offer_an_upgrade_newer_than_the_packaged_standard(self):
        self.items.return_value = [board_item(OTHER), board_item(40)]
        cdb.seed_runtime(self.w, {"standard_issue": 40, "standard_target": PACKAGED + 1})
        self.w.state.save_checkpoint(
            {"kind": "selection", "number": 0, "url": "", "phase": "selection", "started": 1.0}
        )
        self.assertEqual(self.offered(), [OTHER])

    def test_choice_saved_before_a_rollback_does_not_take_ownership(self):
        self.board = {40}
        choice = {
            "kind": "selection",
            "number": 0,
            "url": "",
            "phase": "selection",
            "started": 1.0,
            "decision": "issue",
        }
        for target, kind in ((PACKAGED + 1, "selection"), (PACKAGED, "issue")):
            with self.subTest(target=target):
                cdb.seed_runtime(self.w, {"standard_issue": 40, "standard_target": target})
                self.w.state.clear_retry("selection:0")
                self.w.state.save_checkpoint({**choice, "chosen_issue": 40})
                self.w.selection.select_next_issue([board_item(OTHER)], checkpoint=self.w.state.load_checkpoint())
                self.assertEqual(cdb.read_checkpoint(self.w)["kind"], kind)

    def test_upgrade_with_nothing_to_deliver_is_not_offered(self):
        self.items.return_value = [board_item(OTHER), board_item(40)]
        for marker, target in (("1", PACKAGED + 1), (str(PACKAGED), PACKAGED)):  # rollback; already applied
            with self.subTest(marker=marker, target=target):
                self.marker = marker
                self.issues = [self.issue(40, state="closed")]
                cdb.seed_runtime(self.w, {"standard_issue": 40, "standard_target": target})
                self.reconcile()
                self.assertEqual(self.offered(), [OTHER])


class VerificationTests(UpgradeCase):
    def setUp(self):
        super().setUp()
        cdb.seed_runtime(self.w, {"standard_issue": OTHER, "standard_target": PACKAGED})

    def test_completed_bootstrap_survives_a_new_standard_version(self):
        with patch.object(bootstrap_policy, "VERSION", str(PACKAGED + 1)):
            self.assertTrue(self.w.tasks.bootstrap_is_complete())
        cdb.seed_runtime(self.w, {"bootstrap_commit": None})
        self.assertFalse(self.w.tasks.bootstrap_is_complete())

    def test_only_the_recorded_issue_gets_the_packaged_standard_and_the_gate(self):
        prompt = self.w.tasks.standard_prompt("issue", OTHER)
        self.assertIn(bootstrap_policy.standard_text(), prompt)
        self.assertIn("UPGRADE", prompt)
        for kind, number in (("issue", BOOT), ("issue", OTHER + 1), ("renovate", OTHER)):  # BOOT is already complete
            self.assertEqual(self.w.tasks.standard_prompt(kind, number), "")
            self.assertEqual(self.w.tasks.standard_errors(kind, number, SHA), [])
        self.assertTrue(self.w.tasks.standard_errors("issue", OTHER, SHA), "the marker still names version 1")
        cdb.seed_runtime(self.w, {"bootstrap_commit": None})
        self.assertIn("BOOTSTRAP", self.w.tasks.standard_prompt("issue", BOOT))

    def dispatch(self, phase):
        """The prompts one cycle in this agent phase starts a paid run with."""
        checkpoint = {"kind": "issue", "number": OTHER, "url": issue_url(OTHER), "phase": phase, "started": 1.0}
        self.w.state.save_checkpoint({**checkpoint, **({"pr_number": 21} if phase == "repair" else {})})
        self.agent.reset_mock()
        self.agent.return_value = (managed_runtime.PAUSE_EXIT, "")  # ends the cycle right after the dispatch
        pr = bootstrap_pr(merged=True) if phase == "repair" else None
        with patch.object(self.w.gates, "related_pr", return_value=pr):
            self.w._cycle("issue", OTHER, issue_url(OTHER), None)
        return [call.args[0] for call in self.agent.call_args_list]

    def test_code_and_repair_agents_receive_the_packaged_standard(self):
        for phase in ("code", "repair"):
            with self.subTest(phase=phase):
                (prompt,) = self.dispatch(phase)
                self.assertIn(bootstrap_policy.standard_text(), prompt)

    def test_rollback_during_an_upgrade_waits_and_never_completes_below_the_target(self):
        cdb.seed_runtime(self.w, {"standard_target": PACKAGED + 1})
        for phase in ("code", "repair"):
            with self.subTest(phase=phase):
                self.assertEqual(self.dispatch(phase), [])
                self.assertEqual(cdb.read_checkpoint(self.w)["phase"], phase)
                self.assertEqual(self.w.next_cycle_delay(), self.w.interval)
        for marker, complete in ((PACKAGED, False), (PACKAGED + 1, True), (PACKAGED + 2, False)):
            with self.subTest(marker=marker):
                self.marker = str(marker)
                self.assertEqual(self.w.tasks.standard_errors("issue", OTHER, SHA) == [], complete)

    def test_merge_checks_the_marker_again(self):
        checkpoint = {"kind": "issue", "number": OTHER, "url": issue_url(OTHER), "phase": "merge", "started": 1.0}
        evidence = {"sha": SHA, "outcome": "approve"}
        self.w.state.save_checkpoint({**checkpoint, "pr_number": 21, "ready_sha": SHA, "review_evidence": evidence})
        self.p(self.w.gates, "related_pr", return_value=bootstrap_pr(merged=False))
        self.w._cycle("issue", OTHER, issue_url(OTHER), None)
        checkpoint = cdb.read_checkpoint(self.w)
        self.assertEqual(checkpoint["phase"], "code")
        self.assertIn(bootstrap_policy.MARKER, checkpoint["review_feedback"])
        self.assertEqual(self.merge_commands(), [])

    def test_candidate_without_the_target_marker_returns_to_code_before_ci(self):
        checkpoint = {"kind": "issue", "number": OTHER, "url": issue_url(OTHER), "phase": "ci", "started": 1.0}
        self.w.state.save_checkpoint({**checkpoint, "pr_number": 21})
        self.p(self.w.gates, "related_pr", return_value=bootstrap_pr(merged=False))
        self.p(self.w.gates, "review_gate", return_value=False)
        ci = self.p(controller_github, "pr_ci_state", return_value="passed")
        self.w._cycle("issue", OTHER, issue_url(OTHER), None)
        checkpoint = cdb.read_checkpoint(self.w)
        self.assertEqual(checkpoint["phase"], "code")
        self.assertIn(bootstrap_policy.MARKER, checkpoint["review_feedback"])
        ci.assert_not_called()
        self.assertEqual(self.merge_commands(), [])

    def test_completion_needs_the_marker_on_the_exact_merged_commit(self):
        checkpoint = {"kind": "issue", "number": OTHER, "url": issue_url(OTHER), "phase": "postmerge", "started": 1.0}
        self.w.state.save_checkpoint({**checkpoint, "pr_number": 21, "merge_commit": MERGE})
        with self.assertRaisesRegex(ControllerError, "Golden Standard"):
            self.w.tasks.complete_checkpoint("issue", OTHER, None)
        self.assertTrue(cdb.read_checkpoint(self.w))
        self.marker = str(PACKAGED)
        self.w.tasks.complete_checkpoint("issue", OTHER, None)
        self.assertFalse(cdb.read_checkpoint(self.w))
        self.assertIn(f"{MARKER_PATH}?ref={MERGE}", [a for c in self.gh_json.call_args_list for a in c.args])


if __name__ == "__main__":
    unittest.main()
