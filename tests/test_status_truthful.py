"""Issue #322: truthful status. Activity probe, controller and runtime health, restart notice, and project states.

Every test runs against local fakes: a loopback HTTP server stands in for the managed runtime (never a real OpenCode),
systemctl and the clock are patched, and nothing signals a process.
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import isolation  # noqa: F401  (test isolation, issue #303)
import controller_activation
import lifecycle as lc
import lifecycle_liveness
import management as mgmt

NOW = 5_000.0


def _fake_runtime(routes: dict, delay: float = 0.0):
    """A loopback server answering GET paths from `routes` (path -> dict body, or None for a 404). Returns its URL."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if delay:
                time.sleep(delay)
            body = routes.get(self.path)
            if body is None:
                self.send_response(404)
                self.end_headers()
                return
            payload = json.dumps({"data": body}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except OSError:  # a deadline test's client has already given up; the answer is not wanted any more
                pass

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def _raw_runtime(reply: bytes):
    """A loopback socket that answers its one request with `reply` bytes and closes: a runtime killed mid-answer."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def serve():
        conn, _ = listener.accept()
        with conn:
            conn.recv(65536)
            conn.sendall(reply)

    threading.Thread(target=serve, daemon=True).start()
    return listener, f"http://127.0.0.1:{listener.getsockname()[1]}"


# A chunk that promises 5 bytes and gets 2 (IncompleteRead), and a status line that is not HTTP (BadStatusLine).
# Both are http.client.HTTPException, not OSError, so the runtime's answer must still read as unknown or unhealthy.
TRUNCATED_ANSWERS = {
    "incomplete_chunk": b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nab",
    "bad_status_line": b"not http at all\r\n\r\n",
}


class RuntimeKilledMidAnswerTest(unittest.TestCase):
    """A runtime killed mid-answer must not fail the status read: the probe is None, the health is unhealthy (#330 review)."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def _serve(self, reply):
        listener, url = _raw_runtime(reply)
        self.addCleanup(listener.close)
        patch = mock.patch("managed_runtime.live_endpoint", return_value=(url, "pw"))
        patch.start()
        self.addCleanup(patch.stop)
        return url

    def test_truncated_answer_is_not_confirmed_by_the_activity_probe(self):
        for name, reply in TRUNCATED_ANSWERS.items():
            with self.subTest(answer=name):
                self._serve(reply)
                self.assertIsNone(lifecycle_liveness.session_active({"session_id": "ses_root"}, self.root))

    def test_too_deeply_nested_answer_is_not_confirmed_by_the_activity_probe(self):
        self._serve(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + b"[" * 100_000)
        self.assertIsNone(lifecycle_liveness.session_active({"session_id": "ses_root"}, self.root))

    def test_truncated_answer_makes_the_runtime_unhealthy(self):
        for name, reply in TRUNCATED_ANSWERS.items():
            with self.subTest(answer=name):
                url = self._serve(reply)
                self.assertEqual(mgmt._runtime_health(self.root, {"url": url}), "unhealthy")


class SessionActiveTest(unittest.TestCase):
    """lifecycle_liveness.session_active: True / False / None, read-only, bounded."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.marker = {"session_id": "ses_root"}

    def _check(self, routes, marker=None, delay=0.0, timeout=None):
        server, url = _fake_runtime(routes, delay=delay)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        patches = [mock.patch("managed_runtime.live_endpoint", return_value=(url, "pw"))]
        if timeout is not None:
            patches.append(mock.patch.object(lifecycle_liveness, "ACTIVITY_TIMEOUT", timeout))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return lifecycle_liveness.session_active(marker or self.marker, self.root)

    def test_active_root_is_true(self):
        self.assertIs(self._check({"/api/session/active": {"ses_root": {"status": "busy"}}}), True)

    def test_active_descendant_only_is_true(self):
        routes = {
            "/api/session/active": {"ses_child": {"status": "busy"}},
            "/api/session/ses_child": {"id": "ses_child", "parentID": "ses_root"},
        }
        self.assertIs(self._check(routes), True)

    def test_inactive_tree_is_false(self):
        routes = {
            "/api/session/active": {"ses_other": {"status": "busy"}},
            "/api/session/ses_other": {"id": "ses_other", "parentID": None},
        }
        self.assertIs(self._check(routes), False)

    def test_no_session_id_is_none_without_a_request(self):
        self.assertIsNone(lifecycle_liveness.session_active({"title": "no session yet"}, self.root))

    def test_no_live_server_is_none(self):
        import managed_runtime

        with mock.patch("managed_runtime.live_endpoint", side_effect=managed_runtime.ManagedRuntimeError("no server")):
            self.assertIsNone(lifecycle_liveness.session_active(self.marker, self.root))

    def test_unreachable_runtime_is_none(self):
        with mock.patch("managed_runtime.live_endpoint", return_value=("http://127.0.0.1:1", "pw")):
            self.assertIsNone(lifecycle_liveness.session_active(self.marker, self.root))

    def test_deadline_exceeded_is_none_never_a_guess(self):
        """A runtime that answers after the probe's timeout is not confirmed: None, not False."""
        routes = {"/api/session/active": {}}
        self.assertIsNone(self._check(routes, delay=1.0, timeout=0.2))

    def test_request_budget_exhausted_is_none(self):
        routes = {"/api/session/active": {f"ses_{i}": {} for i in range(3)}}
        for i in range(3):
            routes[f"/api/session/ses_{i}"] = {"id": f"ses_{i}", "parentID": None}
        with mock.patch.object(lifecycle_liveness, "ACTIVITY_REQUESTS", 2):
            self.assertIsNone(self._check(routes))

    def test_unexpected_answer_shape_is_none(self):
        server, url = _fake_runtime({"/api/session/active": None})
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with mock.patch("managed_runtime.live_endpoint", return_value=(url, "pw")):
            self.assertIsNone(lifecycle_liveness.session_active(self.marker, self.root))

    def test_foreign_children_of_one_root_share_one_walk(self):
        """Regression (#330 review): each listed session's chain used to re-fetch the shared parent. Three foreign children
        of one parent then spent more than the budget, and a readable tree became None. One visited set keeps the walk to
        five requests: the list, three children and their shared parent once."""
        routes = {"/api/session/active": {f"ses_child_{i}": {"status": "busy"} for i in range(3)}}
        for i in range(3):
            routes[f"/api/session/ses_child_{i}"] = {"id": f"ses_child_{i}", "parentID": "ses_shared"}
        routes["/api/session/ses_shared"] = {"id": "ses_shared", "parentID": None}
        with mock.patch.object(lifecycle_liveness, "ACTIVITY_REQUESTS", 5):
            self.assertIs(self._check(routes), False)

    def test_failed_unrelated_lookup_does_not_hide_the_projects_own_session(self):
        """Regression (#330 review): a lookup that fails on an unrelated session must not hide a confirmed match on another
        chain. ses_unrelated has no route here, so its lookup answers 404."""
        routes = {
            "/api/session/active": {"ses_unrelated": {}, "ses_child": {"status": "busy"}},
            "/api/session/ses_child": {"id": "ses_child", "parentID": "ses_root"},
        }
        self.assertIs(self._check(routes), True)

    def test_unresolved_lookup_with_no_match_stays_none_not_false(self):
        """A lookup that could not be resolved is never proof of absence: no match plus a failure is None."""
        routes = {
            "/api/session/active": {"ses_unrelated": {}, "ses_other": {}},
            "/api/session/ses_other": {"id": "ses_other", "parentID": None},
        }
        self.assertIsNone(self._check(routes))

    def test_passed_status_read_deadline_is_none_even_when_the_session_is_listed(self):
        """The status read's shared deadline, already passed: no probe runs, so the listed session is not confirmed."""
        server, url = _fake_runtime({"/api/session/active": {"ses_root": {"status": "busy"}}})
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with mock.patch("managed_runtime.live_endpoint", return_value=(url, "pw")):
            self.assertIsNone(lifecycle_liveness.session_active(self.marker, self.root, deadline=time.monotonic() - 1))


class ProjectStateIncidentTest(unittest.TestCase):
    """The incident sequence (#322): a runtime OOM restart leaves the marker behind and recovery keeps failing."""

    def view(self, **extra):
        base = {
            "checkpoint": {"phase": "code", "kind": "issue", "number": 7},
            "marker": None,
            "retries": {},
            "recovery": None,
            "backoff": {"failures": 0, "until": 0.0, "reason": ""},
        }
        base.update(extra)
        return base

    def test_marker_after_restart_without_confirmed_activity_is_never_running(self):
        """The bug: a marker alone was RUNNING. After a restart the runtime does not confirm it: UNVERIFIED."""
        marker = {"title": "demo issue 7", "status": "running"}
        state = lc.project_state(self.view(marker=marker), now=NOW, active=None)
        self.assertTrue(state.startswith("UNVERIFIED"), state)
        self.assertNotIn("RUNNING", state)

    def test_first_failure_is_recovering_with_its_reason(self):
        views = self.view(backoff={"failures": 1, "until": NOW + 300, "reason": "runtime restarted"})
        state = lc.project_state(views, now=NOW)
        self.assertTrue(state.startswith("RECOVERING until "), state)
        self.assertTrue(state.endswith("(runtime restarted)"), state)

    def test_repeated_failures_are_recovery_failed_with_next_retry(self):
        views = self.view(
            marker={"title": "t"}, backoff={"failures": 2, "until": NOW + 600, "reason": "OpenCode did not stop"}
        )
        state = lc.project_state(views, now=NOW, active=False)
        self.assertTrue(state.startswith("RECOVERY_FAILED until "), state)
        self.assertTrue(state.endswith("(OpenCode did not stop)"), state)

    def test_confirmed_activity_after_the_retry_passed_is_running(self):
        views = self.view(marker={"title": "t"}, backoff={"failures": 2, "until": NOW - 10, "reason": "old"})
        self.assertEqual(lc.project_state(views, now=NOW, active=True), "RUNNING")

    def test_confirmed_activity_with_retry_still_future_is_recovery_failed(self):
        views = self.view(marker={"title": "t"}, backoff={"failures": 2, "until": NOW + 60, "reason": "again"})
        self.assertTrue(lc.project_state(views, now=NOW, active=True).startswith("RECOVERY_FAILED until "))

    def test_failure_text_is_scrubbed_before_it_is_shown(self):
        views = self.view(backoff={"failures": 1, "until": NOW + 60, "reason": "token=SECRET-VALUE"})
        state = lc.project_state(views, now=NOW, scrub=lambda text: text.replace("SECRET-VALUE", "[redacted]"))
        self.assertNotIn("SECRET-VALUE", state)

    def test_phase_selection_with_no_marker_is_due_not_running(self):
        """The fallthrough no longer returns RUNNING: a checkpoint nothing is in flight for is DUE."""
        views = self.view(checkpoint={"phase": "selection", "kind": None, "number": None})
        self.assertNotEqual(lc.project_state(views, now=NOW), "RUNNING")


class RecoveryEvidenceTest(unittest.TestCase):
    """A deferred retry is an external dependency, not recovery evidence, and an expired retry never hides a live backoff
    (#330 review, findings 3-5)."""

    def view(self, **extra):
        base = {
            "checkpoint": {"phase": "code", "kind": "issue", "number": 7},
            "marker": None,
            "retries": {},
            "recovery": None,
            "backoff": {"failures": 0, "until": 0.0, "reason": ""},
        }
        base.update(extra)
        return base

    def test_expired_deferred_retry_without_marker_is_due_not_recovering(self):
        views = self.view(
            retries={"issue:7": {"deferred": True, "failures": 1, "until": NOW - 60, "reason": "dependency"}}
        )
        self.assertEqual(lc.project_state(views, now=NOW), "DUE")

    def test_deferred_retry_with_unconfirmed_marker_is_unverified_not_recovering(self):
        views = self.view(
            marker={"title": "t"},
            retries={"issue:7": {"deferred": True, "failures": 1, "until": NOW - 60, "reason": "dependency"}},
        )
        self.assertTrue(lc.project_state(views, now=NOW, active=None).startswith("UNVERIFIED"))

    def test_future_deferred_retry_does_not_supply_the_reason_over_a_live_backoff(self):
        """A deferred retry is not recovery evidence, so its future `until` and reason must not replace the live backoff's."""
        views = self.view(
            marker={"title": "t"},
            retries={"issue:7": {"deferred": True, "failures": 1, "until": NOW + 600, "reason": "dependency wait"}},
            backoff={"failures": 1, "until": NOW + 300, "reason": "live backoff"},
        )
        state = lc.project_state(views, now=NOW, active=None)
        self.assertTrue(state.startswith("RECOVERING until "), state)
        self.assertIn("(live backoff)", state)
        self.assertNotIn("dependency wait", state)

    def test_expired_retry_does_not_hide_a_live_backoff_reason(self):
        views = self.view(
            marker={"title": "t"},
            retries={"issue:7": {"failures": 1, "until": NOW - 60, "reason": "old retry"}},
            backoff={"failures": 1, "until": NOW + 300, "reason": "live backoff"},
        )
        state = lc.project_state(views, now=NOW, active=None)
        self.assertTrue(state.startswith("RECOVERING until "), state)
        self.assertTrue(state.endswith("(live backoff)"), state)

    def test_expired_backoff_without_confirmation_is_recovering_not_recovery_failed(self):
        views = self.view(marker={"title": "t"}, backoff={"failures": 2, "until": NOW - 10, "reason": "old"})
        state = lc.project_state(views, now=NOW, active=None)
        self.assertTrue(state.startswith("RECOVERING"), state)
        self.assertNotIn("RECOVERY_FAILED", state)
        self.assertNotIn("RUNNING", state)


class TouchReadyTest(unittest.TestCase):
    """The controller's heartbeat is ready.json's mtime; touching it is best effort. The loop's call site is not run here:
    it sits inside the controller's main loop, which has no cheap fake."""

    def test_touch_refreshes_the_heartbeat_mtime(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        ready = root / controller_activation.CONTROLLER_READY
        ready.write_text("{}")
        os.utime(ready, (1000, 1000))
        controller_activation.touch_ready(root)
        self.assertGreater(ready.stat().st_mtime, 1000)

    def test_missing_heartbeat_file_is_not_an_error(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        controller_activation.touch_ready(root)  # must not raise


class IncidentSequenceEndToEndTest(unittest.TestCase):
    """The incident (#322) through the entry point every view uses, against one loopback runtime whose answers change.

    The runtime OOM-restarts and the marker is left behind. Each step is what a view shows: RUNNING while the runtime
    confirms the session, UNVERIFIED once it does not, RECOVERING and RECOVERY_FAILED while recovery keeps failing, and
    RUNNING again once the retry passes and the session is confirmed.
    """

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.routes = {"/api/session/active": {"ses_root": {"status": "busy"}}}
        server, url = _fake_runtime(self.routes)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        patch = mock.patch("managed_runtime.live_endpoint", return_value=(url, "pw"))
        patch.start()
        self.addCleanup(patch.stop)
        self.views = {
            "checkpoint": {"phase": "code", "kind": "issue", "number": 7},
            "marker": {"session_id": "ses_root", "title": "demo issue 7"},
            "retries": {},
            "recovery": None,
            "backoff": {"failures": 0, "until": 0.0, "reason": ""},
        }

    def state(self, now):
        return lc.status_state(self.views, self.root, now=now)

    def test_incident_sequence_through_recovery_back_to_running(self):
        # Before the restart: the runtime confirms the marker's session.
        self.assertEqual(self.state(NOW), "RUNNING")
        # The restart: the session is no longer listed, and no failure is recorded yet. The marker alone is not running.
        self.routes["/api/session/active"] = {}
        state = self.state(NOW)
        self.assertNotEqual(state, "RUNNING", state)
        self.assertTrue(state.startswith("UNVERIFIED"), state)
        # First recovery failure: RECOVERING, with its reason and next retry.
        self.views["backoff"] = {"failures": 1, "until": NOW + 300, "reason": "runtime restarted"}
        state = self.state(NOW)
        self.assertTrue(state.startswith("RECOVERING until "), state)
        self.assertTrue(state.endswith("(runtime restarted)"), state)
        # Second failure: RECOVERY_FAILED while the next retry is still in the future.
        self.views["backoff"] = {"failures": 2, "until": NOW + 600, "reason": "OpenCode did not stop"}
        state = self.state(NOW + 60)
        self.assertTrue(state.startswith("RECOVERY_FAILED until "), state)
        self.assertTrue(state.endswith("(OpenCode did not stop)"), state)
        # The retry passes and the runtime confirms the session again: RUNNING, not RECOVERY_FAILED.
        self.routes["/api/session/active"] = {"ses_root": {"status": "busy"}}
        self.assertEqual(self.state(NOW + 700), "RUNNING")


class HealthyRunTest(unittest.TestCase):
    """A healthy run (#322 AC4): a confirmed marker with no failures reads RUNNING through the shared entry point."""

    def test_confirmed_marker_with_no_failures_is_running_through_every_view(self):
        views = {
            "checkpoint": {"phase": "code", "kind": "issue", "number": 3},
            "marker": {"session_id": "ses_ok"},
            "retries": {},
            "recovery": None,
            "backoff": {"failures": 0, "until": 0.0, "reason": ""},
        }
        with mock.patch.object(lifecycle_liveness, "session_active", return_value=True) as probe:
            self.assertEqual(lc.status_state(views, Path("/x"), now=NOW), "RUNNING")
        probe.assert_called_once()


class ControllerHealthTest(unittest.TestCase):
    """Controller health needs a live process and a fresh heartbeat; anything else is never healthy."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        (self.root / "state").mkdir()

    def _heartbeat(self, mtime: float):
        ready = self.root / "state" / "ready.json"
        ready.write_text("{}")
        os.utime(ready, (mtime, mtime))

    def test_running_with_fresh_heartbeat_is_healthy(self):
        now = 1_000_000.0
        self._heartbeat(now - 10)
        with (
            mock.patch("lifecycle.controller_running", return_value=True),
            mock.patch.object(mgmt.time, "time", return_value=now),
        ):
            self.assertEqual(mgmt._controller_health(self.root), "healthy")

    def test_running_with_stale_heartbeat_is_unhealthy(self):
        # Last refreshed well over the threshold ago: the loop is not making progress.
        now = 1_000_000.0
        self._heartbeat(now - mgmt.CONTROLLER_HEARTBEAT_STALE_SECONDS - 60)
        with (
            mock.patch("lifecycle.controller_running", return_value=True),
            mock.patch.object(mgmt.time, "time", return_value=now),
        ):
            self.assertEqual(mgmt._controller_health(self.root), "unhealthy")

    def test_clock_is_read_after_the_heartbeat_stat(self):
        """Regression (#330 review): a clock read before the stat would be older than a heartbeat the controller touches
        meanwhile, giving a negative age (unknown on a healthy system). The clock must be read after the stat."""
        now = 1_000_000.0
        self._heartbeat(now + 5)  # touched after an earlier clock reading `now`
        order = []
        real_stat = Path.stat

        def recording_stat(path, *a, **k):
            if path.name == "ready.json":
                order.append("stat")
            return real_stat(path, *a, **k)

        def clock():
            order.append("clock")
            return now + 5

        with (
            mock.patch("lifecycle.controller_running", return_value=True),
            mock.patch.object(mgmt.time, "time", side_effect=clock),
            mock.patch.object(Path, "stat", recording_stat),
        ):
            self.assertEqual(mgmt._controller_health(self.root), "healthy")
        self.assertEqual(order, ["stat", "clock"])

    def test_not_running_is_unknown_never_healthy(self):
        with mock.patch("lifecycle.controller_running", return_value=False):
            self.assertEqual(mgmt._controller_health(self.root), "unknown")

    def test_missing_heartbeat_is_unknown_never_healthy(self):
        with mock.patch("lifecycle.controller_running", return_value=True):
            self.assertEqual(mgmt._controller_health(self.root), "unknown")


class RuntimeHealthTest(unittest.TestCase):
    def test_no_live_record_is_unknown(self):
        self.assertEqual(mgmt._runtime_health(Path("/nonexistent-install"), None), "unknown")

    def test_unresponsive_runtime_is_unhealthy_even_when_the_unit_is_active(self):
        record = {"url": "http://127.0.0.1:9"}
        with mock.patch.object(mgmt, "runtime_probe", side_effect=mgmt.RuntimeUnavailable("no answer")):
            self.assertEqual(mgmt._runtime_health(Path("/x"), record), "unhealthy")

    def test_answering_runtime_is_healthy(self):
        with mock.patch.object(mgmt, "runtime_probe", return_value={"version": "2.5.1", "live": True}):
            self.assertEqual(mgmt._runtime_health(Path("/x"), {"url": "http://127.0.0.1:9"}), "healthy")


class ApplyWaitTest(unittest.TestCase):
    """apply.wait (#288): the server's bound on how long the web waits after an Apply, from the record's own `at`."""

    def record(self, status, age, at=NOW):
        return {"status": status, "message": "m", "at": at - age}

    def test_applying_waits_inside_its_bound_then_expires_then_has_no_wait(self):
        self.assertEqual(mgmt._apply_wait(self.record("applying", 1500), NOW), "pending")
        self.assertEqual(mgmt._apply_wait(self.record("applying", 1501), NOW), "expired")
        self.assertEqual(mgmt._apply_wait(self.record("applying", 3600), NOW), "expired")
        self.assertIsNone(mgmt._apply_wait(self.record("applying", 3601), NOW))
        # The worst valid Apply is about 1,321 s (see APPLY_WAIT_SECONDS): it must still be inside its wait.
        self.assertEqual(mgmt._apply_wait(self.record("applying", 1321), NOW), "pending")

    def test_applied_waits_for_its_services_for_a_shorter_bound(self):
        self.assertEqual(mgmt._apply_wait(self.record("applied", 300), NOW), "pending")
        self.assertEqual(mgmt._apply_wait(self.record("applied", 301), NOW), "expired")

    def test_failed_missing_malformed_or_future_records_have_no_wait(self):
        self.assertIsNone(mgmt._apply_wait(self.record("failed", 1), NOW))
        self.assertIsNone(mgmt._apply_wait(None, NOW))
        self.assertIsNone(mgmt._apply_wait({"status": "applying", "message": "m", "at": "t1"}, NOW))
        self.assertIsNone(mgmt._apply_wait({"status": "applying", "message": "m", "at": True}, NOW))
        self.assertIsNone(mgmt._apply_wait(self.record("applying", -5), NOW))


class StatusViewTest(unittest.TestCase):
    """management.status wiring: health and last_restart reach the response, and a failed query stays unknown."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        (self.root / "state").mkdir()

    def _status(self, *, controller_unit, runtime_unit, runtime, now=NOW):
        units = {
            "controller": controller_unit,
            "runtime": runtime_unit,
            "apply": {"ActiveState": "inactive", "SubState": "dead", "MainPID": 0, "NRestarts": 0},
        }
        web = {"ActiveState": "active", "SubState": "running", "MainPID": 1, "NRestarts": 0}
        with (
            mock.patch.object(
                mgmt,
                "unit_state",
                side_effect=lambda name, *a, **k: {
                    mgmt.UNIT_CONTROLLER: units["controller"],
                    mgmt.UNIT_RUNTIME: units["runtime"],
                    f"{mgmt.APPLY_UNIT}.service": units["apply"],
                    mgmt.UNIT_WEB: web,
                }[name],
            ),
            mock.patch.object(mgmt, "_runtime_record", return_value=runtime),
            mock.patch.object(mgmt, "projects", return_value=[]),
            mock.patch.object(mgmt, "pending_changes", return_value={}),
            mock.patch.object(mgmt, "_providers_now", return_value={}),
            mock.patch("lifecycle.controller_running", return_value=False),
            mock.patch("lifecycle.installed_version", return_value="2.0.0"),
            mock.patch.object(mgmt, "config_digest", return_value="x"),
            mock.patch.object(mgmt, "roles_digest", return_value="x"),
        ):
            return mgmt.status(self.root, now=now)

    def test_a_record_written_during_the_status_read_still_has_its_wait(self):
        # #288: the clock must be read after the record, or a record written during the unit reads has a negative age.
        ticks = [NOW]

        def clock():
            return ticks[0]

        def unit_read(*_args, **_kwargs):
            ticks[0] += 1
            (self.root / "state" / "apply.json").write_text(
                json.dumps({"schema": 1, "status": "applying", "message": "applying", "at": ticks[0]})
            )
            return {"ActiveState": "active", "SubState": "running", "MainPID": 1, "NRestarts": 0}

        with (
            mock.patch.object(mgmt.time, "time", side_effect=clock),
            mock.patch.object(mgmt, "unit_state", side_effect=unit_read),
            mock.patch.object(mgmt, "_runtime_record", return_value=None),
            mock.patch.object(mgmt, "projects", return_value=[]),
            mock.patch.object(mgmt, "pending_changes", return_value={}),
            mock.patch.object(mgmt, "_providers_now", return_value={}),
            mock.patch("lifecycle.controller_running", return_value=False),
            mock.patch("lifecycle.installed_version", return_value="2.0.0"),
            mock.patch.object(mgmt, "config_digest", return_value="x"),
            mock.patch.object(mgmt, "roles_digest", return_value="x"),
        ):
            doc = mgmt.status(self.root)
        self.assertEqual(doc["apply"]["wait"], "pending")

    def test_active_unit_with_unresponsive_runtime_reports_unhealthy(self):
        record = {"url": "http://127.0.0.1:9", "password": "pw"}
        active = {"ActiveState": "active", "SubState": "running", "MainPID": 9, "NRestarts": 0}
        with mock.patch.object(mgmt, "runtime_probe", side_effect=mgmt.RuntimeUnavailable("no answer")):
            doc = self._status(controller_unit=active, runtime_unit=active, runtime=record)
        self.assertEqual(doc["runtime"]["health"], "unhealthy")
        self.assertIsNone(doc["runtime"]["last_restart"])

    def test_missing_live_record_is_unknown_never_healthy(self):
        active = {"ActiveState": "active", "SubState": "running", "MainPID": 9, "NRestarts": 0}
        doc = self._status(controller_unit=active, runtime_unit=active, runtime=None)
        self.assertEqual(doc["runtime"]["health"], "unknown")
        self.assertEqual(doc["controller"]["health"], "unknown")

    def test_restart_within_a_day_appears_in_the_status_response(self):
        active = {"ActiveState": "active", "SubState": "running", "MainPID": 9, "NRestarts": 2}
        controller = {"ActiveState": "active", "SubState": "running", "MainPID": 8, "NRestarts": 0}
        with (
            mock.patch.object(mgmt, "runtime_probe", return_value={"version": "2.5.1", "live": True}),
            mock.patch("lifecycle.activation_time", return_value=NOW - 60),
        ):
            doc = self._status(
                controller_unit=controller, runtime_unit=active, runtime={"url": "http://x", "password": "p"}
            )
        self.assertEqual(
            doc["runtime"]["last_restart"],
            {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 60)), "restarts": 2},
        )
        self.assertEqual(doc["runtime"]["health"], "healthy")

    def test_failed_systemctl_read_fails_the_restart_notice_closed(self):
        active = {"ActiveState": "active", "SubState": "running", "MainPID": 9, "NRestarts": 2}
        controller = {"ActiveState": "active", "SubState": "running", "MainPID": 8, "NRestarts": 0}
        with (
            mock.patch.object(mgmt, "runtime_probe", return_value={"version": "2.5.1", "live": True}),
            mock.patch("lifecycle.activation_time", side_effect=lc.LifecycleError("systemctl show exited 1")),
        ):
            doc = self._status(
                controller_unit=controller, runtime_unit=active, runtime={"url": "http://x", "password": "p"}
            )
        self.assertIsNone(doc["runtime"]["last_restart"])


class RestartNoticeTest(unittest.TestCase):
    def test_restart_within_a_day_is_reported(self):
        with mock.patch("lifecycle.activation_time", return_value=NOW - 120):
            notice = mgmt._runtime_restart(Path("/x"), 2, NOW)
        self.assertEqual(notice["restarts"], 2)
        self.assertNotIn("age_seconds", notice)  # no age: it changes every poll and would differ on every snapshot

    def test_no_restart_is_no_notice(self):
        self.assertIsNone(mgmt._runtime_restart(Path("/x"), 0, NOW))

    def test_old_restart_is_not_reported(self):
        with mock.patch("lifecycle.activation_time", return_value=NOW - mgmt.RESTART_NOTICE_SECONDS - 1):
            self.assertIsNone(mgmt._runtime_restart(Path("/x"), 1, NOW))

    def test_unreadable_activation_time_fails_closed_to_null(self):
        with mock.patch("lifecycle.activation_time", side_effect=lc.LifecycleError("systemctl failed")):
            self.assertIsNone(mgmt._runtime_restart(Path("/x"), 1, NOW))


class ActivationTimeTest(unittest.TestCase):
    def test_active_unit_activation_time_is_derived_from_the_monotonic_stamp(self):
        fake = SimpleNamespace(returncode=0, stdout="ActiveState=active\nActiveEnterTimestampMonotonic=1000000000\n")
        with (
            mock.patch("subprocess.run", return_value=fake),
            mock.patch("time.clock_gettime", return_value=1_100.0),
            mock.patch("time.time", return_value=NOW),
        ):
            self.assertAlmostEqual(lc.activation_time("x.service"), NOW - 100.0, places=3)

    def test_inactive_unit_has_no_activation_time(self):
        fake = SimpleNamespace(returncode=0, stdout="ActiveState=inactive\nActiveEnterTimestampMonotonic=0\n")
        with mock.patch("subprocess.run", return_value=fake):
            self.assertIsNone(lc.activation_time("x.service"))


if __name__ == "__main__":
    unittest.main()
