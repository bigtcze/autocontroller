"""Runtime session evidence of a pending marker (lifecycle_liveness) and its use in the activity view.

A fake loopback runtime answers the three GET routes the evidence reads, and records each request. Nothing here starts
OpenCode or calls the network: managed_runtime.live_endpoint and lifecycle_liveness._runtime_get are replaced."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import isolation  # noqa: E402, F401  (test isolation, issue #303)

import lifecycle_liveness as live  # noqa: E402
import project_activity  # noqa: E402
import lifecycle_liveness as session  # noqa: E402  (the session read lives here, with session_active)

ROOT = "ses_root00000000000000000001"
ORACLE = "ses_oracle000000000000000001"
FIXER = "ses_fixer0000000000000000001"
DONE = "ses_done00000000000000000001"
NOW = 1_700_000_000.0


class FakeRuntime:
    """Answers the GET routes from a dict. ``fail`` names a route prefix that raises; ``slow`` names one that raises
    a timeout as a deterministic stand-in for a slow runtime (no real sleep)."""

    def __init__(self, active, children, messages, fail=(), slow=()):
        self.active = active
        self.children = children
        self.messages = messages
        self.fail = set(fail)
        self.slow = set(slow)
        self.requests = []

    def __call__(self, url, password, path, budget, deadline=None):
        self.requests.append(path)
        if budget[0] <= 0:
            raise live._ActivityUnknown("request budget exhausted")
        budget[0] -= 1
        if path in self.fail:
            raise live._ActivityUnknown("fake failure")
        if path in self.slow:
            raise live._ActivityUnknown("TimeoutError")
        if path == "/api/session/active":
            return {sid: {"status": "busy"} for sid in self.active}
        if path.startswith("/api/session?parentID="):
            return self.children  # the list reads answer a bare list under `data`: _runtime_list returns it
        if "/message?" in path:
            return self.messages
        raise AssertionError(f"unexpected route {path}")


def shell_part(command, status="running", name="bash"):
    return {"type": "tool", "name": name, "state": {"status": status, "input": {"command": command}}}


class SessionEvidenceTests(unittest.TestCase):
    def evidence(self, runtime, marker=None):
        marker = {"session_id": ROOT} if marker is None else marker
        with (
            mock.patch("managed_runtime.live_endpoint", return_value=("http://127.0.0.1:1", "pw")),
            mock.patch.object(live, "_runtime_get", side_effect=runtime),
            mock.patch.object(live, "_runtime_list", side_effect=runtime),
        ):
            return session.task_session(marker, Path("/nonexistent-root"))

    def test_an_active_oracle_child_is_an_oracle_review(self):
        runtime = FakeRuntime(
            active=[ROOT, ORACLE], children=[{"id": ORACLE, "parentID": ROOT, "agent": "oracle"}], messages=[]
        )
        got = self.evidence(runtime)
        self.assertEqual(got.code, "task_oracle_review")
        self.assertEqual(got.session_id, ORACLE)

    def test_another_active_subagent_is_delegated_and_the_reason_names_it(self):
        runtime = FakeRuntime(
            active=[ROOT, FIXER], children=[{"id": FIXER, "parentID": ROOT, "agent": "fixer"}], messages=[]
        )
        got = self.evidence(runtime)
        self.assertEqual(got.code, "task_delegated")
        self.assertIn("fixer", got.reason)

    def test_a_finished_child_is_not_running_work(self):
        # The child is listed but not in the active set: it is not work in progress.
        runtime = FakeRuntime(active=[ROOT], children=[{"id": DONE, "parentID": ROOT, "agent": "oracle"}], messages=[])
        got = self.evidence(runtime)
        self.assertIsNone(got.code)
        self.assertEqual(got.session_id, ROOT)

    def test_a_running_test_command_is_local_tests(self):
        runtime = FakeRuntime(
            active=[ROOT],
            children=[],
            messages=[{"type": "assistant", "content": [shell_part("cd /work && python3 -m unittest tests.test_x")]}],
        )
        self.assertEqual(self.evidence(runtime).code, "task_local_tests")

    def test_a_test_word_inside_another_command_is_not_a_test_run(self):
        for command in ("echo pytest", "grep -r unittest src", "cat notes.txt # run npm test later"):
            runtime = FakeRuntime(
                active=[ROOT], children=[], messages=[{"type": "assistant", "content": [shell_part(command)]}]
            )
            self.assertIsNone(self.evidence(runtime).code, command)

    def test_a_finished_shell_part_is_not_running(self):
        runtime = FakeRuntime(
            active=[ROOT],
            children=[],
            messages=[{"type": "assistant", "content": [shell_part("pytest -q", status="completed")]}],
        )
        self.assertIsNone(self.evidence(runtime).code)

    def test_a_confirmed_root_with_no_finer_work_keeps_the_phase(self):
        runtime = FakeRuntime(active=[ROOT], children=[], messages=[])
        got = self.evidence(runtime)
        self.assertIsNone(got.code)
        self.assertEqual(got.session_id, ROOT)

    def test_a_root_that_is_not_active_is_never_a_guess(self):
        runtime = FakeRuntime(active=[], children=[], messages=[])
        self.assertIsNone(self.evidence(runtime))

    def test_a_failed_child_read_keeps_the_root_with_no_finer_work(self):
        runtime = FakeRuntime(
            active=[ROOT], children=[], messages=[], fail=[f"/api/session?parentID={ROOT}&limit={session.CHILD_PAGE}"]
        )
        got = self.evidence(runtime)
        self.assertEqual((got.code, got.session_id), (None, ROOT))

    def test_a_failed_or_slow_active_read_confirms_nothing(self):
        for failure in ({"fail": ["/api/session/active"]}, {"slow": ["/api/session/active"]}):
            with self.subTest(failure=failure):
                runtime = FakeRuntime(active=[ROOT], children=[], messages=[], **failure)
                self.assertIsNone(self.evidence(runtime))

    def test_a_slow_message_read_keeps_the_confirmed_session_with_no_finer_work(self):
        # The root is confirmed active; only its message read ran out of time, so no finer work is claimed.
        messages_path = f"/api/session/{ROOT}/message?order=desc&limit={session.MESSAGE_PAGE}"
        runtime = FakeRuntime(active=[ROOT], children=[], messages=[], slow=[messages_path])
        got = self.evidence(runtime)
        self.assertIsNone(got.code)
        self.assertEqual(got.session_id, ROOT)

    def test_the_whole_walk_stays_within_the_request_budget(self):
        runtime = FakeRuntime(active=[ROOT], children=[], messages=[])
        self.evidence(runtime)
        self.assertLessEqual(len(runtime.requests), live.ACTIVITY_REQUESTS)

    def test_a_marker_without_a_session_id_reads_nothing(self):
        runtime = FakeRuntime(active=[ROOT], children=[], messages=[])
        self.assertIsNone(self.evidence(runtime, marker={}))
        self.assertEqual(runtime.requests, [])

    def test_no_live_endpoint_reads_nothing(self):
        runtime = FakeRuntime(active=[ROOT], children=[], messages=[])
        with (
            mock.patch("managed_runtime.live_endpoint", side_effect=RuntimeError("no server")),
            mock.patch.object(live, "_runtime_get", side_effect=runtime),
        ):
            self.assertIsNone(session.task_session({"session_id": ROOT}, Path("/nonexistent-root")))
        self.assertEqual(runtime.requests, [])

    def test_a_child_row_that_does_not_name_the_root_is_refused(self):
        runtime = FakeRuntime(
            active=[ROOT], children=[{"id": ORACLE, "parentID": "ses_other", "agent": "oracle"}], messages=[]
        )
        got = self.evidence(runtime)
        self.assertEqual((got.code, got.session_id), (None, ROOT))  # the foreign child is never claimed


class SessionShowsInActivityTests(unittest.TestCase):
    """The reader names session evidence: a confirmed verdict replaces the phase code, and only for an owned task."""

    def checkpoint(self, phase="code", kind="issue", number=5, **extra):
        return {"kind": kind, "number": number, "phase": phase, **extra}

    def view(self, session, **views):
        views.setdefault("record", None)
        views.setdefault("checkpoint", self.checkpoint())
        views["marker"] = True
        views["session"] = session
        return project_activity.project_activity(views, now=NOW)

    def test_an_oracle_review_is_session_evidence_with_its_code(self):
        got = self.view(session.Evidence("task_oracle_review", "an oracle review session is running", ORACLE))
        self.assertEqual(got["code"], "task_oracle_review")
        self.assertEqual(got["evidence"], "session")
        self.assertEqual(got["session_id"], ORACLE)

    def test_a_confirmed_root_with_no_finer_work_keeps_the_phase_and_session_evidence(self):
        got = self.view(session.Evidence(None, None, ROOT), checkpoint=self.checkpoint(phase="repair"))
        self.assertEqual(got["code"], "task_repair")
        self.assertEqual(got["evidence"], "session")
        self.assertEqual(got["session_id"], ROOT)

    def test_a_missing_verdict_keeps_the_phase_with_state_evidence(self):
        got = self.view(None, checkpoint=self.checkpoint(phase="merge"))
        self.assertEqual(got["code"], "task_merge")
        self.assertEqual(got["evidence"], "state")
        self.assertIsNone(got["session_id"])

    def test_elapsed_time_is_kept_only_for_the_code_the_worker_noted(self):
        record = {
            "items": [
                {"code": "task_implementation", "background": False, "kind": "issue", "number": 5, "since": NOW - 60}
            ]
        }
        root = self.view(session.Evidence(None, None, ROOT), record=record)
        self.assertIsNotNone(root["since"])
        review = self.view(session.Evidence("task_oracle_review", "x", ORACLE), record=record)
        self.assertIsNone(review["since"])

    def test_a_renovate_task_never_takes_a_session_task_code(self):
        got = self.view(
            session.Evidence("task_oracle_review", "an oracle review session is running", ORACLE),
            checkpoint=self.checkpoint(kind="renovate", number=9, phase="code"),
        )
        self.assertEqual(got["code"], "renovate_agent")
        self.assertFalse(got["code"].startswith("task_"))

    def test_a_verdict_refines_the_worker_recorded_agent_code(self):
        # The worker records task_implementation for the whole agent run. A confirmed oracle run must refine it.
        record = {
            "items": [{"code": "task_implementation", "background": False, "kind": "issue", "number": 5, "since": NOW}]
        }
        got = self.view(
            session.Evidence("task_oracle_review", "an oracle review session is running", ORACLE),
            record=record,
            checkpoint=self.checkpoint(phase="code"),
        )
        self.assertEqual(got["code"], "task_oracle_review")
        self.assertEqual(got["evidence"], "session")
        self.assertEqual(got["session_id"], ORACLE)

    def test_a_confirmed_root_refines_the_worker_agent_item_with_session_evidence(self):
        record = {"items": [{"code": "task_repair", "background": False, "kind": "issue", "number": 5, "since": NOW}]}
        got = self.view(session.Evidence(None, None, ROOT), record=record, checkpoint=self.checkpoint(phase="repair"))
        self.assertEqual(got["code"], "task_repair")
        self.assertEqual(got["evidence"], "session")
        self.assertEqual(got["session_id"], ROOT)

    def test_a_renovate_checkpoint_keeps_its_code_but_takes_session_evidence(self):
        record = {
            "items": [{"code": "renovate_agent", "background": False, "kind": "renovate", "number": 9, "since": NOW}]
        }
        got = self.view(
            session.Evidence(None, None, ROOT),
            record=record,
            checkpoint=self.checkpoint(kind="renovate", number=9, phase="code"),
        )
        self.assertEqual(got["code"], "renovate_agent")
        self.assertEqual(got["evidence"], "session")
        self.assertEqual(got["session_id"], ROOT)

    def test_a_live_marker_with_a_verdict_shows_the_verdict_not_the_retry(self):
        # A confirmed session means the agent runs now: the verdict is the work, not a waiting retry.
        retries = {"issue:5": {"deferred": False, "until": NOW + 600, "reason": "agent failed"}}
        got = self.view(session.Evidence("task_oracle_review", "x", ORACLE), retries=retries)
        self.assertEqual(got["code"], "task_oracle_review")


class ReleasePublicationFixture(unittest.TestCase):
    """A ReleasePublication whose GitHub reads are replaced, with its activity record in a temporary project dir."""

    def setUp(self):
        import controller_activity
        import controller_release_publication as publication

        self._tmp = tempfile.TemporaryDirectory(prefix="qualify-read-")
        self.pdir = Path(self._tmp.name) / "state" / "projects" / "demo"
        self.pdir.mkdir(parents=True)
        self.state = SimpleNamespace(
            name="demo", pdir=self.pdir, repo="o/r", required_workflow="ci.yml", notice=lambda *a, **k: None
        )
        self.state.activity = controller_activity.Activity(self.state)
        self.pub = publication.ReleasePublication.__new__(publication.ReleasePublication)
        self.pub.state = self.state
        self.pub.ticket = SimpleNamespace(save_release_state=lambda state: None)
        self.pub.release_wait_on_ci = lambda: None
        self.state_doc = {
            "coordinator": {"candidate": "a" * 40, "type": "FEATURE", "phase": "qualify", "qualification": {}}
        }

    def tearDown(self):
        self._tmp.cleanup()


class QualifyReadWaitTests(ReleasePublicationFixture):
    """An unreadable qualification state is a named wait, with the errors scrubbed as detail. The real
    release_qualify branch runs; only the three external reads (CI state, qualification config, the run listing) are
    replaced, and they answer with a deterministic error (no GitHub call)."""

    def run_with(self, errors, failed_errors=None, pending=False):
        import controller_activity
        import controller_release_publication as publication

        self.pub.qualification_config = lambda: ("vm-lifecycle.yml", ["vm"])
        self.pub.report_missing_qualification_jobs = lambda *a, **k: None
        patches = [
            mock.patch.object(publication.controller_github, "main_ci_state", return_value="passed"),
            mock.patch.object(publication.releases, "qualification_run", return_value=(None, pending, errors)),
            mock.patch.object(
                publication.releases, "failed_qualification_run", return_value=(None, failed_errors or [])
            ),
        ]
        for patch in patches:
            patch.start()
        try:
            self.pub.release_qualify(self.state_doc, {}, None, "b" * 40, False)
        finally:
            for patch in patches:
                patch.stop()
        self.state.activity.publish()
        doc = json.loads((self.pdir / controller_activity.FILE).read_text(encoding="utf-8"))
        return doc["items"]

    def test_unreadable_qualification_state_notes_a_pending_wait_with_its_errors(self):
        items = self.run_with(["run list unavailable"])
        pending = [item for item in items if item["code"] == "release_qualify_pending"]
        self.assertEqual(len(pending), 1)
        self.assertIn("run list unavailable", pending[0]["detail"])

    def test_unreadable_failure_state_is_also_a_pending_wait(self):
        items = self.run_with([], failed_errors=["failure list unavailable"])
        pending = [item for item in items if item["code"] == "release_qualify_pending"]
        self.assertEqual(len(pending), 1)
        self.assertIn("failure list unavailable", pending[0]["detail"])

    def test_a_second_poll_of_a_queued_run_keeps_the_qualify_pending_wait(self):
        # The first poll sees a queued run; a later poll sees the same run still queued: the wait is still named.
        first = self.run_with([], pending=True)
        self.state.activity.begin()  # each poll is its own pass: its record holds only that pass's items
        second = self.run_with([], pending=True)
        for items in (first, second):
            pending = [item for item in items if item["code"] == "release_qualify_pending"]
            self.assertEqual(len(pending), 1)
            self.assertIn("queued or running", pending[0]["detail"])


class PublishAndVerifyWaitTests(ReleasePublicationFixture):
    """The publish CI wait and the verify waits (no published release, missing assets) are named, never idle. Reuses
    the QualifyReadWaitTests fixture: the publication object and its activity record, with GitHub reads replaced."""

    def items_of(self):
        import controller_activity

        self.state.activity.publish()
        return json.loads((self.pdir / controller_activity.FILE).read_text(encoding="utf-8"))["items"]

    def test_a_candidate_whose_main_ci_is_not_passed_names_the_publish_ci_wait(self):
        import controller_release_publication as publication

        with mock.patch.object(publication.controller_github, "main_ci_state", return_value="pending"):
            self.pub.main_ci_state_or_wait("c" * 40)
        items = self.items_of()
        self.assertEqual([i["code"] for i in items], ["release_main_ci"])
        self.assertIn("pending", items[0]["detail"])

    def test_a_pushed_tag_without_a_published_release_is_a_named_release_wait(self):
        import controller_release_publication as publication

        state = {"coordinator": {"tag": "v1.2.3", "candidate": "c" * 40, "type": "FEATURE", "phase": "verify"}}
        with (
            mock.patch.object(publication.controller_github, "tag_target", return_value="c" * 40),
            mock.patch.object(publication.controller_github, "published_release", return_value=None),
            mock.patch.object(self.pub, "release_workflow_failed_for_tag", return_value=False),
        ):
            self.pub.release_verify(state, {}, None, "m" * 40, False)
        items = self.items_of()
        self.assertEqual([i["code"] for i in items], ["release_waiting"])
        self.assertIn("waiting for the published release", items[0]["detail"])

    def test_a_published_release_missing_a_required_asset_names_the_asset_wait(self):
        import controller_release_publication as publication

        self.state.release_cfg = {"required_assets": ["app-{tag}.tar.gz"]}
        state = {"coordinator": {"tag": "v1.2.3", "candidate": "c" * 40, "type": "FEATURE", "phase": "verify"}}
        release = {"assets": [{"name": "SHA256SUMS"}]}
        with (
            mock.patch.object(publication.controller_github, "tag_target", return_value="c" * 40),
            mock.patch.object(publication.controller_github, "published_release", return_value=release),
            mock.patch.object(self.pub, "release_workflow_failed_for_tag", return_value=False),
        ):
            self.pub.release_verify(state, {}, None, "m" * 40, False)
        items = self.items_of()
        self.assertEqual([i["code"] for i in items], ["release_waiting"])
        self.assertIn("app-v1.2.3.tar.gz", items[0]["detail"])


class TestRunnerCommands(unittest.TestCase):
    """only a command that clearly runs tests counts as a test run; check and ci do not."""

    def test_commands_that_run_tests_are_test_runs(self):
        for command in (
            "pytest -q",
            "python3 -m unittest tests.test_x",
            "python -m pytest",
            "npm test",
            "npm run test",
            "vitest run",
            "npx vitest run",
            "go test ./...",
            "cargo test",
            "make test",
            "mise run test",
            "mise run ci",
            "bash scripts/offline-tests.sh",
            "timeout 600 .venv/bin/pytest -q",
            "cd repo && .venv/bin/pytest",
        ):
            with self.subTest(command=command):
                self.assertTrue(live.is_test_run(command))

    def test_check_lint_and_look_alike_commands_are_not_test_runs(self):
        for command in ("mise run check", "mise run lint", "echo pytest", "pytest-config --show"):
            with self.subTest(command=command):
                self.assertFalse(live.is_test_run(command))


if __name__ == "__main__":
    unittest.main()
