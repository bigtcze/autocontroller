"""Issue #357 defect 1: the session evidence read works over real loopback HTTP.

No getter is mocked. managed_api_fake.FakeApi serves the routes on 127.0.0.1, and managed_runtime.live_endpoint is the
only replaced seam (it would otherwise read a real server record). A list reply (the child rows and the message page)
must be accepted, so a verdict can be produced at all."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import isolation  # noqa: E402, F401  (test isolation, issue #303)

import lifecycle_liveness as live  # noqa: E402
from managed_api_fake import CALLER, FakeApi, session  # noqa: E402

ROOT = CALLER
ORACLE = "ses_oracleHTTP0001"
FIXER = "ses_fixerHTTP0001"


def shell_part(command, status="running"):
    return {"type": "tool", "name": "bash", "state": {"status": status, "input": {"command": command}}}


class SessionOverHttpTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeApi()
        self.api.start()
        self.addCleanup(self.api.stop)
        self.addCleanup(self.api.server.server_close)
        self.root = Path(tempfile.mkdtemp(prefix="session-http-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))
        self.patch = mock.patch("managed_runtime.live_endpoint", return_value=(self.api.url, "fake-secret-for-tests"))
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def evidence(self, marker=None, deadline=None):
        marker = {"session_id": ROOT} if marker is None else marker
        return live.task_session(marker, self.root, deadline=deadline)

    def test_an_active_oracle_child_over_http_is_an_oracle_review(self):
        self.api.active = {ROOT, ORACLE}
        self.api.sessions[ROOT] = session(ROOT)
        self.api.children[ROOT] = [session(ORACLE, parent=ROOT, agent="oracle")]
        got = self.evidence()
        self.assertIsNotNone(got, "a list reply over HTTP must yield a verdict, not None")
        self.assertEqual(got.code, "task_oracle_review")
        self.assertEqual(got.session_id, ORACLE)

    def test_a_running_test_command_over_http_is_local_tests(self):
        self.api.active = {ROOT}
        self.api.sessions[ROOT] = session(ROOT)
        self.api.children[ROOT] = []
        self.api.messages[ROOT] = [{"type": "assistant", "content": [shell_part("python3 -m unittest tests.test_x")]}]
        got = self.evidence()
        self.assertIsNotNone(got)
        self.assertEqual(got.code, "task_local_tests")

    def test_a_confirmed_root_with_no_finer_work_over_http_is_a_session_with_no_code(self):
        self.api.active = {ROOT}
        self.api.sessions[ROOT] = session(ROOT)
        got = self.evidence()
        self.assertIsNotNone(got)
        self.assertIsNone(got.code)
        self.assertEqual(got.session_id, ROOT)

    def test_a_full_message_page_with_large_tool_output_still_yields_a_verdict(self):
        # The reader asks for MESSAGE_PAGE messages. A page of that size with large tool output must stay under the
        # 1 MiB read cap, so the JSON parses and the running test command is still seen.
        self.api.active = {ROOT}
        self.api.sessions[ROOT] = session(ROOT)
        big = "x" * 100_000
        self.api.messages[ROOT] = [
            {"type": "assistant", "content": [shell_part(f"echo {big}", status="completed")]}
            for _ in range(live.MESSAGE_PAGE - 1)
        ] + [{"type": "assistant", "content": [shell_part("python3 -m unittest tests.test_x")]}]
        got = self.evidence()
        self.assertIsNotNone(got, "a page within the cap must not erase the verdict")
        self.assertEqual(got.code, "task_local_tests")

    def test_the_message_page_limit_is_small(self):
        self.assertLessEqual(live.MESSAGE_PAGE, 5)


if __name__ == "__main__":
    unittest.main()
