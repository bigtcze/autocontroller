"""Shared GitHub CLI budget: concurrency, throttling, persistence, worker and status behaviour.

Offline: a fake clock and a fake runner replace time and `gh`. No real sleeps (only a zero-length yield).
"""
from __future__ import annotations

import collections
import importlib.util
import json
import logging
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import github_api as gapi  # noqa: E402
import lifecycle  # noqa: E402

_spec = importlib.util.spec_from_file_location("autonomy_controller_gh", ROOT / "autonomy-controller.py")
ctl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ctl)

OK = "* Request to https://api.github.com/x\n< HTTP/2.0 200 OK\n< X-Ratelimit-Remaining: 4000\n< X-Ratelimit-Resource: core\n* Request took 3ms\n"


def http(status, *, remaining=4000, resource="core", reset=None, retry_after=None, error=""):
    lines = ["* Request to https://api.github.com/x", f"< HTTP/2.0 {status} X"]
    if remaining is not None:
        lines += [f"< X-Ratelimit-Remaining: {remaining}", f"< X-Ratelimit-Resource: {resource}"]
    if reset is not None:
        lines.append(f"< X-Ratelimit-Reset: {reset}")
    if retry_after is not None:
        lines.append(f"< Retry-After: {retry_after}")
    lines += ["body line", "* Request took 3ms"]
    if error:
        lines.append(error)
    return "\n".join(lines) + "\n"


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class Runner:
    """Fake `subprocess.run`. `reply(argv)` -> (rc, stderr, stdout). Records calls and peak concurrency."""

    def __init__(self, reply):
        self.reply, self.calls, self.active, self.peak = reply, [], 0, 0
        self._lock = threading.Lock()

    def __call__(self, argv, **kwargs):
        with self._lock:
            self.calls.append(list(argv))
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            time.sleep(0)  # yield so other workers contend for the slots
            rc, stderr, stdout = self.reply(argv)
        finally:
            with self._lock:
                self.active -= 1
        return subprocess.CompletedProcess(argv, rc, stdout, stderr)


def fixed(rc, stderr, stdout=""):
    return lambda argv: (rc, stderr, stdout)


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _read(path, default=None):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gh-api-"))
        self.clock = Clock()

    def budget(self, reply, clock=None):
        runner = Runner(reply)
        return gapi.Budget(clock=clock or self.clock, runner=runner), runner

    def test_many_workers_share_a_bounded_budget_and_all_progress(self):
        for workers in (10, 20, 50):
            with self.subTest(workers=workers):
                budget, runner = self.budget(fixed(0, OK))
                done = []

                def worker(budget=budget, done=done):
                    for _ in range(2):
                        rc, _out, _err = budget.run(["gh", "api", "repos/x"])
                        self.assertEqual(rc, 0)
                    done.append(True)

                threads = [threading.Thread(target=worker) for _ in range(workers)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(10)
                self.assertFalse(any(t.is_alive() for t in threads))
                self.assertEqual(len(done), workers)
                self.assertEqual(len(runner.calls), 2 * workers)
                self.assertLessEqual(runner.peak, gapi.MAX_IN_FLIGHT)

    def test_slots_are_granted_in_fifo_order(self):
        # Holders fill every slot. Waiters then join the queue one at a time; each waiter is confirmed queued
        # before the next starts. Ticket joins and slot grants are recorded under the budget lock.
        gate = threading.Event()
        events, lock = [], threading.Lock()

        def blocking(argv):
            gate.wait(10)
            return 0, OK, ""

        budget, _ = self.budget(blocking)
        names = [f"wait/{i}" for i in range(6)]

        class RecordingQueue(collections.deque):
            def append(self, ticket):
                with lock:
                    events.append(("join", threading.current_thread().name))
                super().append(ticket)

            def popleft(self):
                ticket = super().popleft()
                with lock:
                    events.append(("grant", threading.current_thread().name))
                return ticket

        budget._queue = RecordingQueue()
        holders = [threading.Thread(target=budget.run, args=(["gh", "api", f"holder/{i}"],),
                                    name=f"holder/{i}") for i in range(gapi.MAX_IN_FLIGHT)]
        for t in holders:
            t.start()
        deadline = time.monotonic() + 5
        while sum(1 for kind, _ in events if kind == "grant") < gapi.MAX_IN_FLIGHT and time.monotonic() < deadline:
            time.sleep(0.001)
        waiters = []
        for i, name in enumerate(names):
            t = threading.Thread(target=budget.run, args=(["gh", "api", name],), name=name)
            t.start()
            waiters.append(t)
            while sum(1 for kind, _ in events if kind == "join") < gapi.MAX_IN_FLIGHT + i + 1 and \
                    time.monotonic() < deadline:
                time.sleep(0.001)
        gate.set()
        for t in holders + waiters:
            t.join(10)
        joined = [who for kind, who in events if kind == "join" and who.startswith("wait/")]
        granted = [who for kind, who in events if kind == "grant" and who.startswith("wait/")]
        self.assertEqual(joined, names, "tickets joined the queue in arrival order")
        self.assertEqual(granted, joined, "slots were granted in the order tickets joined")

    def test_concurrent_throttling_sets_one_shared_cooldown(self):
        budget, _runner = self.budget(fixed(1, http(403, remaining=0, reset=1060, error="API rate limit exceeded")))
        errors = []

        def worker():
            try:
                budget.run(["gh", "api", "repos/x"])
            except gapi.RateLimited as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(len(errors), 20)
        self.assertEqual(budget.cooldowns["core"]["until"], 1061)

    def test_primary_limits_throttle_only_their_scope(self):
        cases = {
            "core": (["gh", "api", "repos/x"], "core"),
            "graphql": (["gh", "api", "graphql", "-f", "query=x"], "graphql"),
            "search": (["gh", "api", "search/issues?q=x"], "search"),
        }
        for scope, (argv, resource) in cases.items():
            with self.subTest(scope=scope):
                reply = fixed(1, http(403, remaining=0, resource=resource, reset=1100, error="rate limit exceeded"))
                budget, runner = self.budget(reply)
                with self.assertRaises(gapi.RateLimited) as caught:
                    budget.run(argv)
                self.assertEqual((caught.exception.scope, caught.exception.until), (scope, 1101))
                calls = len(runner.calls)
                with self.assertRaises(gapi.RateLimited):
                    budget.run(argv)
                self.assertEqual(len(runner.calls), calls, "the gate refuses before any gh call")

    def test_secondary_limit_uses_retry_after_or_bounded_backoff(self):
        budget, _ = self.budget(fixed(1, http(403, retry_after=120, error="secondary rate limit")))
        with self.assertRaises(gapi.RateLimited) as caught:
            budget.run(["gh", "api", "repos/x"])
        self.assertEqual((caught.exception.scope, caught.exception.until), ("secondary", 1120))

        budget, _ = self.budget(fixed(1, http(403, error="You have exceeded a secondary rate limit")))
        with self.assertRaises(gapi.RateLimited) as caught:
            budget.run(["gh", "api", "repos/x"])
        self.assertEqual(caught.exception.scope, "secondary")
        self.assertTrue(60 <= caught.exception.until - 1000 <= gapi.SECONDARY_MIN * 1.25)

    def test_ordinary_403_and_404_are_not_rate_limits(self):
        cases = [(403, "gh: Must have admin rights to Repository (HTTP 403)"),
                 (404, "gh: Not Found (HTTP 404)"),
                 (422, "gh: Validation Failed (HTTP 422)")]
        for status, text in cases:
            with self.subTest(status=status):
                budget, _ = self.budget(fixed(1, http(status, error=text)))
                rc, _out, error = budget.run(["gh", "api", "repos/x"])
                self.assertEqual(rc, 1)
                self.assertIn(text, error)
                self.assertEqual(budget.cooldowns, {})

    def test_throttled_write_raises_once_and_is_never_replayed(self):
        # A write with unknown outcome must not be re-sent by the layer: one runner call, then only the error.
        throttled = http(429, remaining=0, reset=1060, error="API rate limit exceeded")
        budget, runner = self.budget(lambda argv: (1, throttled, "") if "POST" in argv else (0, OK, ""))
        argv = ["gh", "api", "--method", "POST", "repos/x/issues/1/comments", "-f", "body=hi"]
        with self.assertRaises(gapi.RateLimited):
            budget.run(argv)
        self.assertEqual(runner.calls, [argv])
        # Later calls are refused by the gate without any gh call; nothing replays the write on its own.
        with self.assertRaises(gapi.RateLimited):
            budget.run(["gh", "api", "repos/x"])
        self.clock.t = 2000.0
        budget.run(["gh", "api", "repos/x"])
        self.assertEqual(runner.calls.count(argv), 1)

    def test_restart_during_cooldown_keeps_waiting_then_resumes(self):
        path = self.tmp / gapi.STATE_FILE
        first, _ = self.budget(fixed(1, http(403, retry_after=120, error="secondary rate limit")))
        first.configure(path, stop=threading.Event(), write=_write, read=_read)
        with self.assertRaises(gapi.RateLimited):
            first.run(["gh", "api", "repos/x"])

        clock = Clock(1010.0)
        restarted, runner = self.budget(fixed(0, OK), clock=clock)
        restarted.configure(path, stop=threading.Event(), write=_write, read=_read)
        with self.assertRaises(gapi.RateLimited):
            restarted.run(["gh", "api", "repos/x"])
        self.assertEqual(runner.calls, [])

        clock.t = 1121.0
        rc, _out, _err = restarted.run(["gh", "api", "repos/x"])
        self.assertEqual((rc, len(runner.calls), restarted.cooldowns), (0, 1, {}))

    def test_stop_while_waiting_for_a_slot_returns_promptly(self):
        hold, stop, entered = threading.Event(), threading.Event(), []
        lock, all_in = threading.Lock(), threading.Event()

        def blocking(argv):
            with lock:
                entered.append(argv)
                if len(entered) == gapi.MAX_IN_FLIGHT:
                    all_in.set()
            hold.wait(10)
            return 0, OK, ""

        budget, _ = self.budget(blocking)
        budget.configure(self.tmp / gapi.STATE_FILE, stop=stop, write=_write, read=_read)
        holders = [threading.Thread(target=budget.run, args=(["gh", "api", "repos/x"],))
                   for _ in range(gapi.MAX_IN_FLIGHT)]
        for t in holders:
            t.start()
        self.assertTrue(all_in.wait(5))
        errors = []

        def waiter():
            try:
                budget.run(["gh", "api", "repos/x"])
            except gapi.Stopped as exc:
                errors.append(exc)

        waiting = threading.Thread(target=waiter)
        waiting.start()
        # Prove the waiter is queued before stop is set: no race between "queued" and "stopped".
        deadline = time.monotonic() + 5
        while len(budget._queue) < 1 and time.monotonic() < deadline:
            time.sleep(0.001)
        self.assertEqual(len(budget._queue), 1, "the waiter must be queued before stop is set")
        stop.set()
        waiting.join(3)
        try:
            self.assertFalse(waiting.is_alive(), "a waiting worker must give up on stop")
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], gapi.Stopped)
            self.assertEqual(len(entered), gapi.MAX_IN_FLIGHT, "the stopped call was never started")
        finally:
            hold.set()
            for t in holders:
                t.join(5)

    def test_multi_page_call_counts_every_http_request(self):
        budget, _ = self.budget(fixed(0, OK * 3))
        budget.bind_project("app")
        budget.run(["gh", "api", "--paginate", "repos/x/issues"])
        bucket = budget.counters["app"][str(int(self.clock.t // 3600))]
        self.assertEqual((bucket["cli"], bucket["http"]), (1, 3))

    def test_probe_runs_at_most_once_per_interval(self):
        probe = json.dumps({"resources": {"core": {"limit": 5000, "remaining": 10, "reset": 2000}}})
        budget, runner = self.budget(fixed(0, "", probe))
        for _ in range(3):
            budget._probe()
        self.assertEqual(len(runner.calls), 1)
        self.clock.t += gapi.PROBE_INTERVAL
        budget._probe()
        self.assertEqual(len(runner.calls), 2)
        self.assertEqual(budget.obs["core"]["remaining"], 10)

    def test_headerless_throttle_is_decided_by_the_probe(self):
        # No X-RateLimit headers on the throttled response: the single central probe reports the real quota.
        probe = json.dumps({"resources": {"core": {"limit": 5000, "remaining": 0, "reset": 2000}}})

        def reply(argv):  # (rc, stderr, stdout)
            if argv[1:3] == ["api", "rate_limit"]:
                return 0, "", probe
            return 1, "gh: API rate limit exceeded (HTTP 403)\n", ""

        budget, runner = self.budget(reply)
        with self.assertRaises(gapi.RateLimited) as caught:
            budget.run(["gh", "api", "repos/x"])
        self.assertEqual((caught.exception.scope, caught.exception.until), ("core", 2001))
        self.assertEqual(caught.exception.reason, "primary (probe)")
        self.assertEqual(sum(1 for c in runner.calls if c[1:3] == ["api", "rate_limit"]), 1)

    def test_gh_debug_is_set_for_api_calls_but_not_release_download(self):
        seen = {}

        def capture(argv, **kwargs):
            seen[tuple(argv[1:2])] = (kwargs.get("env") or {}).get("GH_DEBUG")
            return subprocess.CompletedProcess(argv, 0, "", OK)

        budget = gapi.Budget(clock=self.clock, runner=capture)
        for argv in (["gh", "api", "repos/x"], ["gh", "project", "item-edit", "1"], ["gh", "pr", "checks", "5"]):
            budget.run(argv)
        budget.run(["gh", "release", "download", "v1", "--pattern", "x.tgz"])
        self.assertEqual(seen[("api",)], "api")
        self.assertEqual(seen[("project",)], "api")
        self.assertEqual(seen[("release",)], None)

    def test_raw_debug_and_response_text_never_reach_logs_or_state(self):
        secret = "SECRET-BODY-TOKEN-7731"
        debug = ("* Request to https://api.github.com/x\n> Authorization: token ghp_SECRET\n"
                 f"< HTTP/2.0 403 X\n< X-Ratelimit-Remaining: 0\n< X-Ratelimit-Resource: core\n"
                 f"< X-Ratelimit-Reset: 1100\nbody {secret}\n* Request took 3ms\nAPI rate limit exceeded\n")
        path = self.tmp / gapi.STATE_FILE
        budget, _ = self.budget(fixed(1, debug, stdout=secret))
        budget.configure(path, stop=threading.Event(), write=_write, read=_read)
        logs = []

        class Collect(logging.Handler):
            def emit(self, record):
                logs.append(record.getMessage())

        handler = Collect(level=logging.DEBUG)
        gapi.LOG.addHandler(handler)
        try:
            with self.assertRaises(gapi.RateLimited):
                budget.run(["gh", "api", "repos/x"])
        finally:
            gapi.LOG.removeHandler(handler)
        text = " ".join(logs) + "\n" + path.read_text(encoding="utf-8")
        self.assertNotIn(secret, text)
        self.assertNotIn("ghp_SECRET", text)
        self.assertNotIn("Authorization", text)

    def test_stdin_input_is_forwarded_to_gh(self):
        seen = {}

        def capture(argv, **kwargs):
            seen["input"] = kwargs.get("input")
            return subprocess.CompletedProcess(argv, 0, "{}", "")

        budget = gapi.Budget(clock=self.clock, runner=capture)
        budget.run(["gh", "api", "--method", "POST", "repos/x/rulesets", "--input", "-"], input='{"name":"r"}')
        self.assertEqual(seen["input"], '{"name":"r"}')


class StatusTests(unittest.TestCase):
    def test_status_shows_fresh_stale_and_missing_state(self):
        tmp = Path(tempfile.mkdtemp(prefix="gh-status-"))
        path = tmp / gapi.STATE_FILE
        now = 4000.0
        _write(path, {"saved_at": 3900,
                      "resources": {"core": {"limit": 5000, "remaining": 4200, "reset": 1900, "observed_at": 3900}},
                      "cooldowns": {"secondary": {"until": 4500, "reason": "x"}},
                      "counters": {"app": {"1": {"cli": 3, "http": 7, "no_headers": 1}}}})
        fresh = "\n".join(lifecycle.github_api_lines(path, now=now))
        self.assertIn("github api state: fresh", fresh)
        self.assertIn("gh CLI invocations 3", fresh)
        self.assertIn("HTTP requests (measured) 7", fresh)
        self.assertIn("GraphQL points (reported by GitHub for controller queries) not measured", fresh)
        self.assertIn("github cooldown secondary", fresh)
        self.assertIn("github core: remaining 4200/5000, reset 1900, observed 1970-01-01T01:05:00Z", fresh)
        self.assertNotIn("(stale)", fresh.split("github cooldown")[0])

        stale = "\n".join(lifecycle.github_api_lines(path, now=now + 1000))
        self.assertIn("github api state: stale", stale)
        self.assertIn("github core (stale): remaining 4200/5000", stale)
        self.assertIn("(stale)", stale)

        recorded = tmp / "recorded.json"
        _write(recorded, {"saved_at": 3900, "counters": {"app": {"1": {"cli": 1, "http": 1, "points": 12}}}})
        self.assertIn("GraphQL points (reported by GitHub for controller queries) 12",
                      "\n".join(lifecycle.github_api_lines(recorded, now=now)))

        missing = "\n".join(lifecycle.github_api_lines(tmp / "absent.json", now=now))
        self.assertIn("github api: unknown", missing)


class ReleaseReadThrottleTests(unittest.TestCase):
    """A throttled release read must propagate; swallowing it made the release phase move backwards."""

    def test_throttled_qualification_read_propagates_and_is_not_unreadable(self):
        import release_policy as releases

        def throttled(*_args, **_kwargs):
            raise gapi.RateLimited("core", 2000.0, "primary")

        with self.assertRaises(gapi.RateLimited):
            releases.qualification_run("example-owner/app", "required.yml", "a" * 40, ("check",), throttled)
        with self.assertRaises(gapi.RateLimited):
            releases.failed_qualification_run("example-owner/app", "required.yml", "a" * 40, throttled)

    def test_throttled_read_keeps_release_phase_unchanged(self):
        # Real controller path: publish_rechecks_pass moves the phase to "qualify" only when the qualification
        # read returns errors. A throttle must raise instead, leaving the phase and the saved state untouched.
        import tempfile
        tmp = Path(tempfile.mkdtemp(prefix="gh-release-"))
        cfg = {"name": "app", "repo": "example-owner/app", "directory": str(tmp / "checkout"),
               "project_owner": "example-owner", "project_number": 7, "release": {"workflow": "required.yml"}}
        glob = {"state_dir": str(tmp / "state"), "wrapper": str(tmp / "wrapper"),
                "opencode": str(tmp / "oc"), "poll_seconds": 300}
        worker = ctl.ProjectWorker(cfg, glob, threading.Event(), threading.Lock())
        worker.pdir.mkdir(parents=True, exist_ok=True)
        state = {"coordinator": {"tag": "v1.0.0", "type": "FEATURE", "phase": "publish", "number": 3}}
        saved = []
        throttle = ctl.GitHubRateLimited("graphql", time.time() + 600, "primary")
        with mock.patch.object(worker, "base_head", return_value="a" * 40), \
             mock.patch.object(worker, "main_ci_state_or_wait", return_value="passed"), \
             mock.patch.object(worker, "open_blockers", return_value=[]), \
             mock.patch.object(worker, "qualification_config", return_value=("required.yml", ("check",))), \
             mock.patch.object(worker, "save_release_state", side_effect=lambda s: saved.append(dict(s))), \
             mock.patch.object(ctl.releases, "qualification_run", side_effect=throttle):
            with self.assertRaises(ctl.GitHubRateLimited):
                worker.publish_rechecks_pass(state, {}, None, "a" * 40)
        self.assertEqual(state["coordinator"]["phase"], "publish")
        self.assertEqual(saved, [])


class WorkerRateLimitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gh-worker-"))
        cfg = {"name": "app", "repo": "example-owner/app", "directory": str(self.tmp / "checkout"),
               "project_owner": "example-owner", "project_number": 7}
        glob = {"state_dir": str(self.tmp / "state"), "wrapper": str(self.tmp / "wrapper"),
                "opencode": str(self.tmp / "oc"), "poll_seconds": 300}
        self.worker = ctl.ProjectWorker(cfg, glob, threading.Event(), threading.Lock())
        self.worker.pdir.mkdir(parents=True, exist_ok=True)

    def test_rate_limit_during_ci_keeps_checkpoint_and_starts_no_work(self):
        checkpoint = {"kind": "issue", "number": 7, "url": "https://github.com/example-owner/app/issues/7",
                      "phase": "ci", "pr_number": 5, "started": 1.0}
        self.worker.save_checkpoint(checkpoint)
        before = self.worker.cycle_state.read_text(encoding="utf-8")
        pr = {"number": 5, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": "a" * 40}}
        # `gh pr checks` is classified as GraphQL (see github_api.scope_for), so that scope is cooling down.
        cooldown = {"graphql": {"until": time.time() + 600, "reason": "test"}}

        def no_real_gh(*args, **kwargs):
            raise AssertionError("a real gh call was attempted")

        with mock.patch.object(self.worker, "related_pr", return_value=pr), \
             mock.patch.object(self.worker, "checkout_state", return_value=("main", False)), \
             mock.patch.object(self.worker, "is_bootstrap", return_value=False), \
             mock.patch.object(self.worker, "route_divergence", return_value=False), \
             mock.patch.object(self.worker, "review_gate", return_value=False), \
             mock.patch.object(self.worker, "run_wrapper") as wrapper, \
             mock.patch.object(gapi.API, "_runner", no_real_gh), \
             mock.patch.dict(gapi.API.cooldowns, cooldown):
            with self.assertRaises(ctl.GitHubRateLimited):
                self.worker._cycle("issue", 7, checkpoint["url"], None)
        self.assertEqual(self.worker.cycle_state.read_text(encoding="utf-8"), before)
        self.assertFalse(self.worker.retries_file.exists())
        self.assertFalse(self.worker.worker_backoff.exists())
        self.assertFalse((self.worker.state_home / ctl.SHARED_QUOTA_FILE).exists())
        wrapper.assert_not_called()

    def test_stop_while_queued_writes_no_backoff_or_failure_state(self):
        # A stop raised from inside an iteration (a call queued for a slot when shutdown began) must end the
        # worker without the generic failure path: no worker backoff, no retry entry, no notice of an error.
        stop = self.worker.stop

        def stopping_iteration():
            stop.set()
            raise gapi.Stopped("controller stopping; GitHub call not started")

        with mock.patch.object(self.worker, "validate"), \
             mock.patch.object(self.worker, "worker_ready", return_value=0), \
             mock.patch.object(self.worker, "one_iteration", side_effect=stopping_iteration), \
             mock.patch.object(self.worker, "worker_pause") as pause:
            self.worker.run()
        pause.assert_not_called()
        self.assertFalse(self.worker.worker_backoff.exists())
        self.assertFalse(self.worker.retries_file.exists())

    def test_run_loop_waits_for_the_cooldown_without_backoff_state(self):
        stop = self.worker.stop
        waits = []

        def record_wait(seconds):
            waits.append(seconds)
            stop.set()

        with mock.patch.object(self.worker, "validate"), \
             mock.patch.object(self.worker, "worker_ready", return_value=0), \
             mock.patch.object(self.worker, "one_iteration",
                               side_effect=ctl.GitHubRateLimited("core", time.time() + 30, "test")), \
             mock.patch.object(self.worker, "_idle_wait", side_effect=record_wait):
            self.worker.run()
        self.assertEqual(len(waits), 1)
        self.assertTrue(0 < waits[0] <= 300)
        self.assertFalse(self.worker.worker_backoff.exists())
        self.assertFalse(self.worker.retries_file.exists())


if __name__ == "__main__":
    unittest.main()
