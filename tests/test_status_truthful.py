"""Issue #322: truthful status. Activity probe, controller and runtime health, restart notice, and project states.

Every test runs against local fakes: a loopback HTTP server stands in for the managed runtime (never a real OpenCode),
systemctl and the clock are patched, and nothing signals a process.
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import isolation  # noqa: F401  (test isolation, issue #303)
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


class IncidentSequenceEndToEndTest(unittest.TestCase):
    """The incident (#322) through the entry point every view uses: the marker survives a runtime OOM restart.

    A loopback fake runtime answers /api/session/active. Before the restart the marker's session is listed (RUNNING);
    after the restart the runtime lists nothing, so the same marker must not read RUNNING.
    """

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.marker = {"session_id": "ses_root", "title": "demo issue 7"}
        self.views = {
            "checkpoint": {"phase": "code", "kind": "issue", "number": 7},
            "marker": self.marker,
            "retries": {},
            "recovery": None,
            "backoff": {"failures": 0, "until": 0.0, "reason": ""},
        }
        self.active = {}

        active = self.active

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                body = active.get(self.path)
                payload = json.dumps({"data": body}).encode("utf-8")
                self.send_response(200 if body is not None else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}"
        patch = mock.patch("managed_runtime.live_endpoint", return_value=(url, "pw"))
        patch.start()
        self.addCleanup(patch.stop)

    def test_before_restart_the_confirmed_marker_is_running(self):
        self.active["/api/session/active"] = {"ses_root": {"status": "busy"}}
        self.assertEqual(lc.status_state(self.views, self.root, now=NOW), "RUNNING")

    def test_after_restart_the_same_marker_is_not_running(self):
        # The runtime came back with no session: the marker is left behind and nothing confirms it.
        self.active["/api/session/active"] = {}
        state = lc.status_state(self.views, self.root, now=NOW)
        self.assertNotEqual(state, "RUNNING", state)
        self.assertTrue(state.startswith("UNVERIFIED"), state)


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

    def test_running_with_fresh_heartbeat_is_healthy(self):
        ready = self.root / "state" / "ready.json"
        ready.write_text("{}")
        with mock.patch("lifecycle.controller_running", return_value=True):
            self.assertEqual(mgmt._controller_health(self.root, time.time()), "healthy")

    def test_running_with_stale_heartbeat_is_unhealthy(self):
        ready = self.root / "state" / "ready.json"
        ready.write_text("{}")
        # The heartbeat was last refreshed well over the threshold ago: the loop is not making progress.
        then = time.time()
        os.utime(ready, (then - mgmt.CONTROLLER_HEARTBEAT_STALE_SECONDS - 60,) * 2)
        with mock.patch("lifecycle.controller_running", return_value=True):
            self.assertEqual(mgmt._controller_health(self.root, then), "unhealthy")

    def test_not_running_is_unknown_never_healthy(self):
        with mock.patch("lifecycle.controller_running", return_value=False):
            self.assertEqual(mgmt._controller_health(self.root, time.time()), "unknown")

    def test_missing_heartbeat_is_unknown_never_healthy(self):
        with mock.patch("lifecycle.controller_running", return_value=True):
            self.assertEqual(mgmt._controller_health(self.root, time.time()), "unknown")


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
            {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 60)), "age_seconds": 60, "restarts": 2},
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
        self.assertEqual(notice["age_seconds"], 120)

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
