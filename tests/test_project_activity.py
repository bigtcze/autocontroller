"""Project activity: the worker's activity record and the read-side view.

Offline and deterministic: the record is written by the real controller_activity.Activity, read back by project_activity
and management.projects, and every clock value is passed in. Nothing here calls GitHub, the AI providers or the
installed controller.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import controller_db  # noqa: F401  (puts the repository root on sys.path)

import controller_activation  # noqa: E402
import controller_activity  # noqa: E402
import controller_release_ticket as release_ticket  # noqa: E402
import project_activity  # noqa: E402

NOW = 1_800_000_000.0


# Whether a wait is the headline for an owned checkpoint with no running work, by the issue's meaning: a hold that
# stops the owned task is the headline; a wait about another task, the release or the backlog holds nothing of this one.
# The identity is the checkpoint's: "owned" (Issue #5), "selection" (no Issue yet) or "renovate" (PR #9). ``matching``
# says the wait names that same Issue or PR.
def _every(identity, matching):
    return True


def _never(identity, matching):
    return False


def _own_task(identity, matching):
    return identity != "selection" and matching


EXPECTED_HOLDS = {
    "draining": _every,
    "competing_service": _every,
    "legacy_checkpoint": _every,
    "worker_backoff": _every,
    # Only a rate limit the worker itself recorded stops the task; a stored cooldown alone does not.
    "github_rate_limit": _never,
    # An AI block stops an agent phase: an Issue's code, the selection and a Renovate PR's agent work.
    "ai_unavailable": _every,
    "bootstrap_blocked": _own_task,
    "standard_held": _own_task,
    "deferred_external": _own_task,
    # A selection retry names no Issue and holds the selection.
    "task_retry": lambda identity, matching: identity == "selection" or matching,
    # A pre-selection CI hold, release waits and the backlog wait never hide an owned task. release_held means the
    # owned task holds the release, not the reverse.
    "renovate_ci_hold": _never,
    "release_qualify_failed": _never,
    "release_approval": _never,
    "release_tag_collision": _never,
    "release_policy_rejected": _never,
    "release_main_ci": _never,
    "release_qualify_pending": _never,
    "release_workflow_failed": _never,
    "release_waiting": _never,
    "release_retry": _never,
    "release_held": _never,
    "backlog_unchanged": _never,
    # A human-input wait releases ownership; for an owned checkpoint it is a background blocker.
    "awaiting_input": _never,
}


class RecordedPass(unittest.TestCase):
    """The write side: what a pass publishes, and what a reader accepts."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="project-activity-")
        self.state_home = Path(self._tmp.name) / "state"
        self.pdir = self.state_home / "projects" / "demo"
        self.state = SimpleNamespace(name="demo", pdir=self.pdir)
        self.activity = controller_activity.Activity(self.state)

    def tearDown(self):
        self._tmp.cleanup()

    def record(self) -> dict:
        return json.loads((self.pdir / controller_activity.FILE).read_text(encoding="utf-8"))

    def test_record_is_owner_only_and_names_this_process(self):
        self.activity.show("idle")
        path = self.pdir / controller_activity.FILE
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        doc = self.record()
        self.assertEqual(doc["pid"], os.getpid())
        self.assertEqual(doc["started"], controller_activation.process_start_ticks(os.getpid()))
        self.assertEqual([item["code"] for item in doc["items"]], ["idle"])

    def test_unknown_code_is_refused_and_background_flag_follows_the_code(self):
        with self.assertRaises(ValueError):
            self.activity.note("not-a-code")
        self.activity.note("renovate_ci_hold", kind="renovate", number=7, title="Bump x", url="https://x/7")
        item = self.activity.__dict__["_items"][0]
        self.assertTrue(item["background"])
        self.assertEqual(item["kind"], "renovate")

    def test_issue_zero_is_never_written(self):
        self.activity.note("selecting", kind="issue", number=0)
        self.activity.publish()
        self.assertIsNone(self.record()["items"][0]["number"])

    def test_since_is_kept_while_the_item_is_unchanged_and_reset_when_it_changes(self):
        self.activity.show("renovate_ci_hold", kind="renovate", number=7)
        first = self.record()["items"][0]["since"]
        self.activity.begin()
        self.activity.note("renovate_ci_hold", kind="renovate", number=7)
        self.activity.publish()
        self.assertEqual(self.record()["items"][0]["since"], first)
        self.activity.show("renovate_agent", kind="renovate", number=7)
        self.assertNotEqual(self.record()["items"][0]["code"], "renovate_ci_hold")

    def test_a_failed_write_only_logs(self):
        self.state.pdir = Path(self._tmp.name) / "blocker"
        self.state.pdir.write_text("not a directory", encoding="utf-8")  # the record path is unwritable
        self.activity = controller_activity.Activity(self.state)
        self.activity.show("idle")  # must not raise

    def test_a_delivered_task_drops_its_post_merge_item_from_the_pass(self):
        # The worker notes task_postmerge, then delivers the task: begin() forgets the item before the pass ends.
        self.activity.begin()
        self.activity.note("task_postmerge", kind="issue", number=5)
        self.activity.begin()  # what the worker does after complete_checkpoint
        self.activity.note("idle")
        self.activity.publish()
        self.assertEqual([item["code"] for item in self.record()["items"]], ["idle"])

    def test_a_published_record_before_a_long_step_survives_until_the_pass_replaces_it(self):
        self.activity.begin()
        self.activity.note("selecting")
        self.activity.publish()
        self.assertEqual([item["code"] for item in self.record()["items"]], ["selecting"])


class ReleaseHoldHook(unittest.TestCase):
    """The write-side release hold (controller_release_ticket.open_work) with the real ReleaseTicket: a hold is
    recorded only when a coordinator exists, so an idle project never shows a release wait."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="project-activity-")
        self.pdir = Path(self._tmp.name) / "state" / "projects" / "demo"
        self.pdir.mkdir(parents=True)
        self.coordinator = None
        db = SimpleNamespace(load_release=lambda name: self.coordinator, load_decision=lambda name: None)
        self.state = SimpleNamespace(name="demo", pdir=self.pdir, db=db, repo="o/r", notice=lambda *a, **k: None)
        self.state.activity = controller_activity.Activity(self.state)
        self.ticket = release_ticket.ReleaseTicket(self.state)
        self.open_item = [{"number": 7, "status": "In progress"}]

    def tearDown(self):
        self._tmp.cleanup()

    def published_codes(self) -> list[str]:
        self.state.activity.publish()
        doc = json.loads((self.pdir / controller_activity.FILE).read_text(encoding="utf-8"))
        return [item["code"] for item in doc["items"]]

    def test_no_coordinator_means_no_release_hold_is_recorded(self):
        self.state.activity.begin()
        self.assertTrue(self.ticket.open_work(self.open_item, [], {}))  # the hold still blocks release decisions
        self.assertNotIn("release_held", self.published_codes())

    def test_a_coordinator_records_the_hold_with_its_reasons(self):
        self.coordinator = {"number": 40, "phase": "qualify", "nonce": "n"}
        self.state.activity.begin()
        self.assertTrue(self.ticket.open_work(self.open_item, [], {}))
        self.state.activity.publish()
        doc = json.loads((self.pdir / controller_activity.FILE).read_text(encoding="utf-8"))
        held = next(item for item in doc["items"] if item["code"] == "release_held")
        self.assertIn("project item #7", held["detail"])


class ReadSide(unittest.TestCase):
    """The view: live record first, controller.db facts next, never a guessed work item."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="project-activity-")
        self.state_home = Path(self._tmp.name) / "state"
        self.pdir = self.state_home / "projects" / "demo"
        self.pdir.mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def write_record(self, items, *, pid=None, started=None, schema=controller_activity.SCHEMA):
        doc = {
            "schema": schema,
            "pid": os.getpid() if pid is None else pid,
            "started": controller_activation.process_start_ticks(os.getpid()) if started is None else started,
            "items": items,
        }
        (self.pdir / controller_activity.FILE).write_text(json.dumps(doc), encoding="utf-8")

    def view(self, **views):
        views.setdefault("record", project_activity.live_record(self.state_home, "demo"))
        return project_activity.project_activity(views, now=NOW)

    def test_no_trustworthy_source_is_unknown_not_idle(self):
        self.assertEqual(self.view()["code"], "unknown")

    def test_stale_record_after_restart_is_ignored(self):
        self.write_record(
            [{"code": "task_implementation", "background": False, "kind": "issue", "number": 3, "since": NOW}],
            started=1,
        )  # a different process start: a restarted or reused pid
        self.assertIsNone(project_activity.live_record(self.state_home, "demo"))
        self.assertEqual(self.view()["code"], "unknown")

    def test_dead_pid_record_is_ignored(self):
        self.write_record([{"code": "idle", "background": False}], pid=2_000_000_000, started=5)
        self.assertIsNone(project_activity.live_record(self.state_home, "demo"))

    def test_older_or_malformed_record_is_ignored_without_raising(self):
        self.write_record([{"code": "idle"}], schema=0)
        self.assertIsNone(project_activity.live_record(self.state_home, "demo"))
        (self.pdir / controller_activity.FILE).write_text("{not json", encoding="utf-8")
        self.assertIsNone(project_activity.live_record(self.state_home, "demo"))

    def test_renovate_ci_hold_without_a_checkpoint_names_the_pr_and_its_deadline(self):
        self.write_record(
            [
                {
                    "code": "renovate_ci_hold",
                    "background": True,
                    "kind": "renovate",
                    "number": 412,
                    "title": "Bump fastapi",
                    "url": "https://github.com/o/r/pull/412",
                    "since": NOW - 60,
                    "until": NOW + 600,
                }
            ]
        )
        view = self.view()
        self.assertEqual(view["code"], "renovate_ci_hold")
        self.assertEqual(view["evidence"], "worker")
        self.assertEqual(
            view["work"],
            {"kind": "renovate", "number": 412, "title": "Bump fastapi", "url": "https://github.com/o/r/pull/412"},
        )
        self.assertEqual(view["until"], project_activity._iso(NOW + 600))
        self.assertEqual(view["until"], "2027-01-15T08:10:00Z")

    def test_renovate_hold_expiry_and_completion_clear_the_item(self):
        # Expired by its own deadline: the hold is no longer a wait, so it is not shown even before the next pass.
        self.write_record(
            [
                {
                    "code": "renovate_ci_hold",
                    "background": True,
                    "kind": "renovate",
                    "number": 412,
                    "since": NOW - 3600,
                    "until": NOW - 1,
                }
            ]
        )
        expired = self.view()
        self.assertNotIn("renovate_ci_hold", [b["code"] for b in expired["blockers"]])
        self.assertNotEqual(expired["code"], "renovate_ci_hold")
        # Completion: the next pass publishes no item, and nothing else holds the project.
        self.write_record([])
        self.assertEqual(self.view()["code"], "unknown")

    def test_standalone_renovate_pr_through_merge_and_main_ci(self):
        for code in ("renovate_agent", "renovate_pr_checks", "renovate_merge_blocked", "renovate_main_ci"):
            self.write_record(
                [{"code": code, "background": False, "kind": "renovate", "number": 9, "title": "Bump x", "since": NOW}]
            )
            view = self.view()
            self.assertEqual(view["code"], code)
            self.assertEqual(view["work"]["kind"], "renovate")
            self.assertEqual(view["work"]["number"], 9)

    def test_selection_never_shows_issue_zero(self):
        view = self.view(checkpoint={"kind": "selection", "number": None, "phase": "selection"})
        self.assertEqual(view["code"], "selecting")
        self.assertIsNone(view["work"])
        view = self.view(record=None, checkpoint={"kind": "selection", "number": 0, "phase": "selection"})
        self.assertIsNone(view["work"])

    def test_checkpoint_phase_maps_to_its_task_code_when_no_record_names_the_work(self):
        view = self.view(checkpoint={"kind": "issue", "number": 5, "phase": "merge", "url": "https://x/5"})
        self.assertEqual(view["code"], "task_merge")
        self.assertEqual(view["evidence"], "state")
        self.assertEqual(view["work"], {"kind": "issue", "number": 5, "title": None, "url": "https://x/5"})

    def test_blocked_merge_is_an_owned_item(self):
        self.write_record(
            [{"code": "task_merge_blocked", "background": False, "kind": "issue", "number": 5, "since": NOW}]
        )
        view = self.view(checkpoint={"kind": "issue", "number": 5, "phase": "merge"})
        self.assertEqual(view["code"], "task_merge_blocked")
        self.assertEqual(view["work"]["number"], 5)

    def test_worker_wait_without_a_task_is_shown_with_its_reason(self):
        view = self.view(backoff={"failures": 2, "until": NOW + 240, "reason": "temporary"})
        self.assertEqual(view["code"], "worker_backoff")
        self.assertEqual(view["evidence"], "state")
        self.assertIsNone(view["work"])
        self.assertEqual(view["reason"], "temporary")

    def test_ai_block_without_a_task_is_a_blocker(self):
        view = self.view(quota_blocked=True)
        self.assertEqual(view["code"], "ai_unavailable")

    def test_unrelated_background_wait_does_not_hide_current_work(self):
        self.write_record(
            [
                {"code": "task_implementation", "background": False, "kind": "issue", "number": 5, "since": NOW},
                {"code": "github_rate_limit", "background": True, "until": NOW + 60},
            ]
        )
        view = self.view(record=project_activity.live_record(self.state_home, "demo"))
        self.assertEqual(view["code"], "task_implementation")
        self.assertEqual(view["work"]["number"], 5)
        self.assertEqual([b["code"] for b in view["blockers"]], ["github_rate_limit"])

    def test_deferred_retry_is_a_blocker_even_after_ownership_is_released(self):
        view = self.view(
            retries={"issue:12": {"deferred": True, "until": NOW + 900, "reason": "waiting on vendor"}}, checkpoint={}
        )
        self.assertIn("deferred_external", [b["code"] for b in view["blockers"]])
        deferred = next(b for b in view["blockers"] if b["code"] == "deferred_external")
        self.assertEqual(deferred["number"], 12)

    def test_awaiting_input_is_a_background_blocker(self):
        view = self.view(blockers={12: {"awaiting": True, "blocker": "needs a decision"}}, record=None)
        self.assertEqual(view["blockers"][0]["code"], "awaiting_input")
        self.assertEqual(view["blockers"][0]["number"], 12)

    def test_github_cooldown_is_a_blocker_with_its_end(self):
        view = self.view(cooldowns={"core": {"until": NOW + 120, "reason": "primary"}})
        self.assertEqual(view["code"], "github_rate_limit")
        self.assertIsNotNone(view["until"])

    def test_drain_is_a_blocker(self):
        view = self.view(drain=True)
        self.assertEqual(view["code"], "draining")

    def test_return_to_idle_from_a_live_idle_record(self):
        self.write_record([{"code": "idle", "background": False}])
        self.assertEqual(self.view()["code"], "idle")

    def test_backlog_unchanged_alone_is_the_primary_code_not_idle(self):
        # a monitored unchanged backlog is a distinct wait, never genuine idle.
        self.write_record([{"code": "backlog_unchanged", "background": True, "since": NOW}])
        view = self.view()
        self.assertEqual(view["code"], "backlog_unchanged")
        self.assertIn("backlog_unchanged", [b["code"] for b in view["blockers"]])

    # --- Reader invariants for the worker record ---

    def test_renovate_checkpoint_maps_to_renovate_codes_never_task_codes(self):
        # A Renovate PR checkpoint in the ci phase is PR checks pending, never the Issue task code.
        expected = {
            "ci": "renovate_pr_checks",
            "merge": "renovate_merge",
            "postmerge": "renovate_main_ci",
            "repair": "renovate_agent",
            "code": "renovate_agent",
        }
        for phase, code in expected.items():
            view = self.view(checkpoint={"kind": "renovate", "number": 9, "phase": phase, "url": "https://x/pull/9"})
            self.assertEqual(view["code"], code, phase)
            self.assertFalse(view["code"].startswith("task_"), phase)

    def test_issue_ci_phase_is_pr_checks_and_ci_assessment_needs_its_own_state(self):
        view = self.view(checkpoint={"kind": "issue", "number": 5, "phase": "ci"})
        self.assertEqual(view["code"], "task_pr_checks")
        # The code phase with ci_assessing is the CI assessment, never PR checks or implementation.
        view = self.view(checkpoint={"kind": "issue", "number": 5, "phase": "code", "ci_assessing": True})
        self.assertEqual(view["code"], "task_ci_assessment")

    def test_selection_retry_with_no_marker_is_a_selection_wait_not_selecting(self):
        view = self.view(
            checkpoint={"kind": "selection", "number": None, "phase": "selection"},
            retries={"selection:0": {"deferred": False, "until": NOW + 300, "reason": "triage failed"}},
        )
        self.assertEqual(view["code"], "task_retry")
        self.assertIsNone(view["work"])
        self.assertNotEqual(view["code"], "selecting")

    def test_a_live_record_item_keeps_the_task_code_over_a_quota_block(self):
        # The live agent item (noted while the run is active) describes the work: a quota block is not primary.
        record = [{"code": "task_implementation", "background": False, "kind": "issue", "number": 5, "since": NOW}]
        self.write_record(record)
        view = self.view(checkpoint={"kind": "issue", "number": 5, "phase": "code"}, marker=True, quota_blocked=True)
        self.assertEqual(view["code"], "task_implementation")
        # A marker alone does not hide the block: with no live item it is the primary code.
        self.write_record([])
        view = self.view(checkpoint={"kind": "issue", "number": 5, "phase": "code"}, marker=True, quota_blocked=True)
        self.assertEqual(view["code"], "ai_unavailable")

    def test_a_record_item_for_another_task_is_ignored(self):
        # The record names issue 3; the owned checkpoint is issue 5: the record does not describe this task.
        self.write_record(
            [{"code": "task_implementation", "background": False, "kind": "issue", "number": 3, "since": NOW}]
        )
        view = self.view(checkpoint={"kind": "issue", "number": 5, "phase": "code"})
        self.assertEqual(view["work"]["number"], 5)
        self.assertEqual(view["evidence"], "state")

    def test_record_idle_never_overrides_an_owned_checkpoint(self):
        self.write_record([{"code": "idle", "background": False}])
        view = self.view(checkpoint={"kind": "issue", "number": 5, "phase": "code"})
        self.assertNotEqual(view["code"], "idle")
        self.assertEqual(view["work"]["number"], 5)

    def test_every_wait_against_an_owned_checkpoint_names_the_expected_headline(self):
        """Table over every WAIT_ORDER code, for an owned Issue, a selection and a Renovate PR, with matching and
        non-matching identity, with and without a confirmed session. The expectation follows the meaning: background
        waits never hide running work (a confirmed session or an active item); a hold that stops the owned task is
        the headline; a wait about another task holds nothing here and stays in the list only."""
        from lifecycle_liveness import Evidence

        issue5 = {"kind": "issue", "number": 5, "phase": "code"}
        selection = {"kind": "selection", "number": None, "phase": "selection"}
        renovate9 = {"kind": "renovate", "number": 9, "phase": "code"}
        verdict = Evidence(None, None, "ses_1")
        # (code, source of the wait, identity it carries): how each WAIT_ORDER code is provided to the reader.
        waits = {
            "draining": ("drain", None, None),
            "bootstrap_blocked": ("record", "issue", 5),
            "competing_service": ("record", "issue", 5),
            "legacy_checkpoint": ("record", "issue", 5),
            "github_rate_limit": ("cooldown", None, None),
            "worker_backoff": ("backoff", None, None),
            "ai_unavailable": ("quota", None, None),
            "renovate_ci_hold": ("record", "renovate", 9),
            "release_qualify_failed": ("record", None, None),
            "release_approval": ("record", None, None),
            "release_tag_collision": ("record", None, None),
            "release_policy_rejected": ("record", None, None),
            "release_main_ci": ("record", None, None),
            "release_qualify_pending": ("record", None, None),
            "release_workflow_failed": ("record", None, None),
            "release_waiting": ("record", None, None),
            "release_retry": ("retry", None, None),
            "release_held": ("release", None, None),
            "standard_held": ("record", "issue", 5),
            "backlog_unchanged": ("record", None, None),
            "deferred_external": ("deferred", "issue", 5),
            "task_retry": ("retry", "issue", 5),
            "awaiting_input": ("blocker", "issue", 5),
        }
        self.assertEqual(sorted(waits), sorted(project_activity.WAIT_ORDER), "every code in WAIT_ORDER is covered")

        def wait_views(code, source, kind, number, checkpoint):
            """The views for one wait. ``number`` is the identity the wait carries; a non-matching identity is 6."""
            views = {"checkpoint": checkpoint}
            if source == "drain":
                views["drain"] = True
            elif source == "cooldown":
                views["cooldowns"] = {"core": {"until": NOW + 120, "reason": "primary"}}
            elif source == "backoff":
                views["backoff"] = {"failures": 1, "until": NOW + 240, "reason": "temporary"}
            elif source == "quota":
                views["quota_blocked"] = True
            elif source == "retry":
                if code == "release_retry":
                    key = "release:0"
                elif checkpoint["kind"] == "selection":
                    key = "selection:0"
                else:
                    # The retry names the checkpoint's own PR or Issue when it matches, and another number when not.
                    key = f"{checkpoint['kind']}:{number}"
                views["retries"] = {key: {"deferred": False, "until": NOW + 300, "reason": "retry reason"}}
            elif source == "deferred":
                views["retries"] = {f"{kind}:{number}": {"deferred": True, "until": NOW + 900, "reason": "external"}}
            elif source == "blocker":
                views["blockers"] = {number: {"awaiting": True, "blocker": "needs a decision"}}
            elif source == "release":
                views["release"] = {"phase": "approval", "type": "FEATURE"}
            elif source == "record":
                item = {"code": code, "background": True, "since": NOW, "until": NOW + 300, "detail": "reason"}
                if kind is not None:
                    item.update(kind=kind, number=number)
                views["record_items"] = [item]
            return views

        for code, (source, kind, number) in waits.items():
            for identity, checkpoint in (("owned", issue5), ("selection", selection), ("renovate", renovate9)):
                for matching in (True, False):
                    for confirmed in (False, True):
                        with self.subTest(code=code, checkpoint=identity, matching=matching, confirmed=confirmed):
                            # Each case is one project: clear the record so no earlier wait leaks into this headline.
                            (self.pdir / controller_activity.FILE).unlink(missing_ok=True)
                            # The wait's number is the checkpoint's own (matching) or another Issue or PR (number 6).
                            own = {"owned": 5, "selection": None, "renovate": 9}[identity]
                            n = (own if matching else 6) if number is not None else None
                            if identity == "selection" and number is not None:
                                n = None  # a selection has no Issue or PR number to match
                            # A wait about a PR is of the checkpoint's kind: renovate for a Renovate row.
                            wait_kind = "renovate" if identity == "renovate" and kind is not None else kind
                            views = wait_views(code, source, wait_kind, n, checkpoint)
                            items = views.pop("record_items", None)
                            if items is not None:
                                self.write_record(items)
                                views["record"] = project_activity.live_record(self.state_home, "demo")
                            if confirmed:
                                views["marker"] = True
                                views["session"] = verdict
                            view = self.view(**views)
                            self.check_expected(view, code, identity, kind, n, matching, confirmed)

    def check_expected(self, view, code, identity, kind, number, matching, confirmed):
        """The headline the issue's meaning requires. A confirmed session is running work and is never hidden: its
        phase code comes with session evidence. Without it, a wait that holds this owned checkpoint is the headline;
        a wait about another task holds nothing here. The expectation states the meaning, not the current output."""
        if confirmed:
            expected = {"owned": "task_implementation", "selection": "selecting", "renovate": "renovate_agent"}[
                identity
            ]
            self.assertEqual(view["code"], expected, "a confirmed session is the running work")
            self.assertEqual(view["evidence"], "session")
            return
        holds = EXPECTED_HOLDS[code](identity, matching)
        if holds:
            self.assertEqual(view["code"], code, f"{code} holds the {identity} checkpoint (matching={matching})")
        else:
            self.assertNotEqual(view["code"], code, f"{code} does not hold the {identity} checkpoint")
            self.assertIn(code, [b["code"] for b in view["blockers"]], "the wait is still listed")

    def test_future_task_retry_is_reported_with_the_owned_task(self):
        view = self.view(
            checkpoint={"kind": "issue", "number": 5, "phase": "code"},
            retries={"issue:5": {"deferred": False, "until": NOW + 900, "reason": "OpenCode exit 1 token=abc"}},
        )
        self.assertEqual(view["code"], "task_retry")
        self.assertEqual(view["work"]["number"], 5)
        self.assertNotIn("abc", json.dumps(view))  # scrubbed reason
        retry = next(b for b in view["blockers"] if b["code"] == "task_retry")
        self.assertEqual(retry["until"], project_activity._iso(NOW + 900))

    def test_quota_block_on_a_code_checkpoint_without_marker_is_ai_unavailable(self):
        view = self.view(checkpoint={"kind": "issue", "number": 5, "phase": "code"}, quota_blocked=True)
        self.assertEqual(view["code"], "ai_unavailable")
        self.assertEqual(view["work"]["number"], 5)

    # --- Only the waits that hold this task are primary, and only with nothing running. ---

    def test_a_retry_of_another_task_does_not_hold_the_owned_one(self):
        view = self.view(
            checkpoint={"kind": "issue", "number": 5, "phase": "code"},
            retries={"issue:7": {"deferred": False, "until": NOW + 900, "reason": "x"}},
        )
        self.assertEqual(view["code"], "task_implementation")
        self.assertEqual(view["work"]["number"], 5)
        self.assertIn("task_retry", [b["code"] for b in view["blockers"]])

    def test_a_selection_retry_does_not_hold_an_owned_issue(self):
        view = self.view(
            checkpoint={"kind": "issue", "number": 5, "phase": "code"},
            retries={"selection:0": {"deferred": False, "until": NOW + 300, "reason": "triage"}},
        )
        self.assertEqual(view["code"], "task_implementation")

    def test_an_owned_issue_retry_holds_its_own_task(self):
        view = self.view(
            checkpoint={"kind": "issue", "number": 5, "phase": "code"},
            retries={"issue:5": {"deferred": False, "until": NOW + 900, "reason": "x"}},
        )
        self.assertEqual(view["code"], "task_retry")
        self.assertEqual(view["evidence"], "state")

    def test_draining_is_primary_for_an_owned_task_with_no_marker(self):
        view = self.view(checkpoint={"kind": "issue", "number": 5, "phase": "code"}, drain=True)
        self.assertEqual(view["code"], "draining")
        self.assertEqual(view["work"]["number"], 5)

    def test_recorded_competing_service_and_legacy_checkpoint_hold_the_owned_task(self):
        for code in ("competing_service", "legacy_checkpoint"):
            with self.subTest(code=code):
                self.write_record([{"code": code, "background": True}])
                view = self.view(checkpoint={"kind": "issue", "number": 5, "phase": "code"})
                self.assertEqual(view["code"], code)
                self.assertEqual(view["evidence"], "worker")

    def test_backoff_is_primary_for_an_owned_task_with_no_marker(self):
        view = self.view(
            checkpoint={"kind": "issue", "number": 5, "phase": "code"},
            backoff={"failures": 1, "until": NOW + 240, "reason": "x"},
        )
        self.assertEqual(view["code"], "worker_backoff")

    def test_a_worker_recorded_rate_limit_is_primary_but_a_shared_cooldown_fact_is_not(self):
        checkpoint = {"kind": "issue", "number": 5, "phase": "code"}
        self.write_record([{"code": "github_rate_limit", "background": True, "until": NOW + 60}])
        view = self.view(checkpoint=checkpoint)
        self.assertEqual(view["code"], "github_rate_limit")
        self.assertEqual(view["evidence"], "worker")
        view = self.view(checkpoint=checkpoint, record=None, cooldowns={"core": {"until": NOW + 120, "reason": "p"}})
        self.assertEqual(view["code"], "task_implementation")
        self.assertIn("github_rate_limit", [b["code"] for b in view["blockers"]])

    def test_a_recorded_refusal_is_the_only_source_of_renovate_merge_blocked(self):
        checkpoint = {"kind": "renovate", "number": 9, "phase": "merge", "url": "https://x/pull/9"}
        self.assertEqual(self.view(checkpoint=checkpoint)["code"], "renovate_merge")
        self.write_record(
            [{"code": "renovate_merge_blocked", "background": False, "kind": "renovate", "number": 9, "since": NOW}]
        )
        self.assertEqual(self.view(checkpoint=checkpoint)["code"], "renovate_merge_blocked")

    def test_awaiting_input_is_primary_when_nothing_is_active(self):
        view = self.view(blockers={12: {"awaiting": True, "blocker": "needs a decision"}}, record=None)
        self.assertEqual(view["code"], "awaiting_input")

    def test_a_noted_idle_after_awaiting_input_does_not_mask_the_wait(self):
        self.write_record(
            [
                {"code": "idle", "background": False},
                {"code": "awaiting_input", "background": True, "kind": "issue", "number": 12},
            ]
        )
        view = self.view()
        self.assertEqual(view["code"], "awaiting_input")

    def test_deferred_external_is_primary_when_nothing_is_active(self):
        view = self.view(
            retries={"issue:12": {"deferred": True, "until": NOW + 900, "reason": "vendor"}}, checkpoint={}
        )
        self.assertEqual(view["code"], "deferred_external")

    def test_backoff_and_cooldown_without_a_known_start_have_no_since(self):
        view = self.view(backoff={"failures": 1, "until": NOW + 240, "reason": "x"})
        self.assertIsNone(view["blockers"][0]["since"])
        view = self.view(cooldowns={"core": {"until": NOW + 120, "reason": "primary"}})
        self.assertIsNone(view["blockers"][0]["since"])

    def test_a_record_item_keeps_the_fact_reason_and_until_it_lacks(self):
        # The record says awaiting_input with no reason; controller.db carries the reason.
        self.write_record([{"code": "awaiting_input", "background": True, "kind": "issue", "number": 12}])
        view = self.view(blockers={12: {"awaiting": True, "blocker": "needs a decision"}})
        blocker = next(b for b in view["blockers"] if b["code"] == "awaiting_input")
        self.assertEqual(blocker["reason"], "needs a decision")

    def test_titles_are_scrubbed(self):
        self.write_record(
            [
                {
                    "code": "renovate_agent",
                    "background": False,
                    "kind": "renovate",
                    "number": 9,
                    "title": "Bump https://user:sentinel-T1@example.invalid/x",
                    "since": NOW,
                }
            ]
        )
        view = self.view()
        self.assertNotIn("sentinel-T1", json.dumps(view))

    def test_a_live_record_with_nothing_to_show_is_not_unknown_when_idle_was_noted(self):
        # A pass that noted idle (the worker's own observation) reads as idle, not as an unknown source.
        self.write_record([{"code": "idle", "background": False}])
        self.assertEqual(self.view()["code"], "idle")

    def test_release_wait_is_shown_when_nothing_else_holds_the_project(self):
        self.write_record([{"code": "release_held", "background": True, "detail": "open Renovate PR #7"}])
        view = self.view()
        self.assertEqual(view["code"], "release_held")
        self.assertEqual(view["reason"], "open Renovate PR #7")

    # --- Release waits ---

    def test_an_owned_task_holds_an_open_release_as_a_background_wait(self):
        task = {"kind": "issue", "number": 5, "phase": "code"}
        got = self.view(checkpoint=task, release={"phase": "approval"})
        self.assertEqual(got["code"], "task_implementation")
        self.assertEqual([(b["code"], b["reason"]) for b in got["blockers"]], [("release_held", "unfinished issue #5")])
        self.assertEqual(self.view(checkpoint=task, release={"phase": "verify"})["blockers"], [])
        self.assertEqual(self.view(checkpoint=task)["blockers"], [])

    def test_release_codes_carry_their_link_and_reason_and_are_background(self):
        self.write_record(
            [
                {
                    "code": "release_qualify_failed",
                    "background": True,
                    "url": "https://github.com/o/r/actions/runs/77",
                    "detail": "qualification failed for abc123",
                }
            ]
        )
        view = self.view()
        self.assertEqual(view["code"], "release_qualify_failed")
        self.assertEqual(view["blockers"][0]["url"], "https://github.com/o/r/actions/runs/77")

    def test_release_approval_links_the_coordinator_issue(self):
        self.write_record(
            [
                {
                    "code": "release_approval",
                    "background": True,
                    "kind": "issue",
                    "number": 40,
                    "url": "https://github.com/o/r/issues/40",
                    "detail": "approval for v1 at abc",
                }
            ]
        )
        view = self.view()
        self.assertEqual(view["code"], "release_approval")
        self.assertEqual(view["work"]["number"], 40)

    def test_release_detail_is_scrubbed_on_read(self):
        self.write_record(
            [{"code": "release_held", "background": True, "detail": "renovate PR #7 is open, token=abc123"}]
        )
        view = self.view()
        self.assertNotIn("abc123", json.dumps(view))

    def test_a_silent_pass_with_no_note_stays_unknown_not_idle(self):
        # A live record with no item at all is not proof of idle: the worker did not observe an empty backlog.
        self.write_record([])
        self.assertEqual(self.view()["code"], "unknown")

    def test_release_retry_comes_from_controller_db_and_is_scrubbed(self):
        view = self.view(
            retries={"release:0": {"deferred": False, "until": NOW + 300, "reason": "notes call failed token=abc"}}
        )
        self.assertEqual(view["code"], "release_retry")
        self.assertNotIn("abc", json.dumps(view))

    def test_a_pending_marker_alone_does_not_hide_a_retry_of_a_stopped_session(self):
        # A stopped or unverifiable session leaves its marker: the owned task waits on its retry, not "Implementing".
        retries = {"issue:5": {"deferred": False, "until": NOW + 900, "reason": "stopped root retired"}}
        view = self.view(checkpoint={"kind": "issue", "number": 5, "phase": "code"}, marker=True, retries=retries)
        self.assertEqual(view["code"], "task_retry")
        self.assertEqual(view["evidence"], "state")

    def test_a_pending_marker_alone_does_not_hide_a_quota_block(self):
        view = self.view(checkpoint={"kind": "issue", "number": 5, "phase": "code"}, marker=True, quota_blocked=True)
        self.assertEqual(view["code"], "ai_unavailable")

    def test_a_renovate_hold_is_shown_with_an_open_release_and_with_an_unrelated_retry(self):
        record = [{"code": "renovate_ci_hold", "background": True, "kind": "renovate", "number": 9, "until": NOW + 600}]
        self.write_record(record)
        release = {"coordinator": {"number": 4, "phase": "publish"}}
        with_release = self.view(release=release)
        self.assertEqual(with_release["code"], "renovate_ci_hold")
        unrelated = self.view(retries={"issue:3": {"deferred": False, "until": NOW + 900, "reason": "x"}})
        self.assertEqual(unrelated["code"], "renovate_ci_hold")

    def test_release_waits_are_named_and_ordered_after_the_hold_waits(self):
        self.write_record(
            [
                {"code": "release_waiting", "background": True, "detail": "waiting for the published release"},
                {"code": "release_workflow_failed", "background": True, "url": "https://github.com/o/r/actions/runs/7"},
            ]
        )
        view = self.view()
        self.assertEqual(view["code"], "release_workflow_failed")
        self.assertEqual(view["work"], None)
        failed = next(b for b in view["blockers"] if b["code"] == "release_workflow_failed")
        self.assertEqual(failed["url"], "https://github.com/o/r/actions/runs/7")

    def test_a_held_standard_is_a_background_wait_that_is_never_idle(self):
        self.write_record([{"code": "standard_held", "background": True, "kind": "issue", "number": 5}])
        view = self.view(checkpoint={"kind": "issue", "number": 5, "phase": "code"})
        self.assertEqual(view["code"], "standard_held")
        self.assertNotEqual(view["code"], "task_implementation")

    def test_cooldowns_show_the_latest_end_and_every_reason(self):
        view = self.view(
            cooldowns={
                "core": {"until": NOW + 120, "reason": "primary"},
                "graphql": {"until": NOW + 900, "reason": "secondary"},
            }
        )
        self.assertEqual(view["until"], project_activity._iso(NOW + 900))
        github = [b for b in view["blockers"] if b["code"] == "github_rate_limit"]
        self.assertEqual(len(github), 1)
        self.assertIn("primary", github[0]["reason"])
        self.assertIn("secondary", github[0]["reason"])

    def test_a_malformed_record_entry_is_ignored_not_raised(self):
        self.write_record([{"code": ["task_implementation"]}, {"code": "idle", "until": 10**400}])
        record = project_activity.live_record(self.state_home, "demo")
        self.assertEqual([item["code"] for item in record["items"]], ["idle"])


if __name__ == "__main__":
    unittest.main()
