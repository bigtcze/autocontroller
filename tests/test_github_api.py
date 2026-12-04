"""Shared GitHub CLI budget: concurrency, throttling, persistence, worker and status behaviour.

Offline: a fake clock and a fake runner replace time and `gh`. No real sleeps (only a zero-length yield).
"""
from __future__ import annotations

import importlib.util
import json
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
            except gapi.CommandError as exc:
                errors.append(exc)

        waiting = threading.Thread(target=waiter)
        waiting.start()
        stop.set()
        waiting.join(3)
        try:
            self.assertFalse(waiting.is_alive(), "a waiting worker must give up on stop")
            self.assertEqual(len(errors), 1)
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


class StatusTests(unittest.TestCase):
    def test_status_shows_fresh_stale_and_missing_state(self):
        tmp = Path(tempfile.mkdtemp(prefix="gh-status-"))
        path = tmp / gapi.STATE_FILE
        now = 4000.0
        _write(path, {"saved_at": 3900, "resources": {"core": {"limit": 5000, "remaining": 4200, "reset": 1900}},
                      "cooldowns": {"secondary": {"until": 4500, "reason": "x"}},
                      "counters": {"app": {"1": {"cli": 3, "http": 7, "no_headers": 1, "points": 0}}}})
        fresh = "\n".join(lifecycle.github_api_lines(path, now=now))
        self.assertIn("github api state: fresh", fresh)
        self.assertIn("gh CLI invocations 3", fresh)
        self.assertIn("HTTP requests (measured) 7", fresh)
        self.assertIn("GraphQL points (reported by GitHub for controller queries) 0", fresh)
        self.assertIn("github cooldown secondary", fresh)

        stale = "\n".join(lifecycle.github_api_lines(path, now=now + 1000))
        self.assertIn("github api state: stale", stale)
        self.assertIn("(stale)", stale)

        missing = "\n".join(lifecycle.github_api_lines(tmp / "absent.json", now=now))
        self.assertIn("github api: unknown", missing)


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
