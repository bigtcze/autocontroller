"""Shared GitHub CLI budget: concurrency, throttling, persistence, worker and status behaviour.

Offline: a fake clock and a fake runner replace time and `gh`. No real sleeps (only a zero-length yield).
"""
from __future__ import annotations

import collections
import importlib.util
import json
import logging
import sqlite3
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

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import github_api as gapi  # noqa: E402
import lifecycle_projects  # noqa: E402
import release_policy  # noqa: E402
import controller_db as cdb  # noqa: E402
import controller_github  # noqa: E402
import controller_worker  # noqa: E402
import storage  # noqa: E402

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
    """Replace the GitHub budget snapshot in controller.db at ``path`` (created on first use)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        storage.create_database(path, origin="fresh")
    store = storage.Store(path)
    try:
        with store.write() as tx:
            tx.save_budget(value)
    finally:
        store.close()


def _read(path, default=None):
    """The GitHub budget snapshot read-only from controller.db, or ``default`` when the database is missing."""
    try:
        store = storage.Store(Path(path), readonly=True)
    except storage.StorageError:
        return default
    try:
        return store.load_budget()
    finally:
        store.close()


def _db_text(path):
    """Every row and schema statement of controller.db as SQL text, for "never persisted" assertions."""
    conn = sqlite3.connect(str(path))
    try:
        return "\n".join(conn.iterdump())
    finally:
        conn.close()


def _store(path):
    """A read-write Store over controller.db at ``path``, created on first use (what the controller passes)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        storage.create_database(path, origin="fresh")
    return storage.Store(path)


def _store_for(test, path):
    """``_store`` for a test: the Store is closed in cleanup, so no connection outlives the test."""
    store = _store(path)
    test.addCleanup(store.close)
    return store


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gh-api-"))
        self.clock = Clock()

    def budget(self, reply, clock=None):
        runner = Runner(reply)
        return gapi.Budget(clock=clock or self.clock, runner=runner), runner

    def test_drain_cancels_waiters_without_dispatch_or_failure_and_allows_in_flight_finish(self):
        hold, draining = threading.Event(), threading.Event()
        entered, failures = [], []

        def reply(argv):
            entered.append(argv)
            hold.wait(5)
            return 0, OK, "original output"

        budget, runner = self.budget(reply)
        budget.configure(_store_for(self, self.tmp / storage.DB_NAME), stop=threading.Event(),
                         admission=draining.is_set)
        active = [threading.Thread(target=budget.run, args=(["gh", "api", "repos/x"],))
                  for _ in range(gapi.MAX_IN_FLIGHT)]
        for thread in active:
            thread.start()
        deadline = time.monotonic() + 5
        while len(runner.calls) < gapi.MAX_IN_FLIGHT and time.monotonic() < deadline:
            time.sleep(.001)
        queued = threading.Thread(target=lambda: self._capture_stopped(budget, failures))
        queued.start()
        while not budget._queue and time.monotonic() < deadline:
            time.sleep(.001)
        draining.set()
        queued.join(2)
        self.assertEqual(len(failures), 1)
        self.assertEqual(len(runner.calls), gapi.MAX_IN_FLIGHT)
        hold.set()
        for thread in active:
            thread.join(5)
        self.assertEqual(len(runner.calls), gapi.MAX_IN_FLIGHT)
        self.assertEqual(budget.cooldowns, {})
        self.assertEqual(budget.failures, {})

    @staticmethod
    def _capture_stopped(budget, failures):
        try:
            budget.run(["gh", "api", "repos/x", "queued"])
        except gapi.Stopped as exc:
            failures.append(exc)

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

    def test_dispatched_marker_distinguishes_gate_refusal_from_observed_response(self):
        direct = gapi.RateLimited("core", 2000, "legacy")
        self.assertTrue(direct.dispatched, "existing call sites default conservatively")

        budget, runner = self.budget(fixed(0, OK))
        budget.obs["core"] = {"remaining": 0, "reset": 1100}
        with self.assertRaises(gapi.RateLimited) as caught:
            budget.run(["gh", "api", "repos/x"])
        self.assertFalse(caught.exception.dispatched)
        self.assertEqual(runner.calls, [], "gate refusal did not dispatch a command")

    def test_gate_refuses_a_free_slot_after_stop(self):
        stop = threading.Event()
        budget, runner = self.budget(fixed(0, OK))
        budget.configure(_store_for(self, self.tmp / storage.DB_NAME), stop=stop)
        stop.set()
        with self.assertRaises(gapi.Stopped):
            budget.run(["gh", "api", "repos/x"])
        self.assertEqual(runner.calls, [])

    def test_throttle_publishes_cooldown_before_releasing_slot_to_queued_calls(self):
        slots_full = threading.Barrier(gapi.MAX_IN_FLIGHT + 1, timeout=10)
        waiters_queued = threading.Event()
        permit_throttle = threading.Event()
        release_holders = threading.Event()

        def reply(argv):
            if argv[-1].startswith("waiter-"):
                raise AssertionError("queued call reached gh after the throttle")
            slots_full.wait()
            if argv[-1] == "throttle":
                self.assertTrue(permit_throttle.wait(10))
                return 1, http(429, remaining=0, reset=1100, error="rate limit exceeded"), ""
            self.assertTrue(release_holders.wait(10))
            return 0, OK, ""

        class SignallingQueue(collections.deque):
            def append(self, ticket):
                super().append(ticket)
                if len(self) == 3:
                    waiters_queued.set()

        budget, runner = self.budget(reply)
        budget._queue = SignallingQueue()
        publish = budget._cooldown_locked

        def check_publication(*args, **kwargs):
            # The other holders cannot finish yet, so all slots must still be occupied here.
            self.assertEqual(budget._in_flight, gapi.MAX_IN_FLIGHT)
            result = publish(*args, **kwargs)
            release_holders.set()
            return result

        errors = {}

        def invoke(name):
            try:
                budget.run(["gh", "api", "repos/x", name])
            except Exception as exc:
                errors[name] = exc

        def start(names, threads):
            for name in names:
                thread = threading.Thread(target=invoke, args=(name,))
                thread.start()
                threads.append(thread)

        threads = []
        waiters = [f"waiter-{n}" for n in range(3)]
        with mock.patch.object(budget, "_cooldown_locked", side_effect=check_publication):
            try:
                start(["throttle", *(f"holder-{n}" for n in range(gapi.MAX_IN_FLIGHT - 1))], threads)
                slots_full.wait()
                start(waiters, threads)
                self.assertTrue(waiters_queued.wait(10), "all waiters must queue before the throttle")
                permit_throttle.set()
                self.assertTrue(release_holders.wait(10), f"cooldown was not published: {errors}")
            finally:
                permit_throttle.set()
                release_holders.set()
                for thread in threads:
                    thread.join(10)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(len(runner.calls), gapi.MAX_IN_FLIGHT)
        self.assertEqual(set(errors), {"throttle", *waiters})
        for name, exc in errors.items():
            self.assertIsInstance(exc, gapi.RateLimited)
            self.assertEqual(exc.dispatched, name == "throttle")
        self.assertEqual(budget.cooldowns["core"]["until"], 1101)

    @staticmethod
    def _run_collect(budget, errors):
        try:
            budget.run(["gh", "api", "repos/x"])
        except gapi.RateLimited as exc:
            errors.append(exc)

    def test_release_cli_canonical_http_429_without_debug_is_throttled(self):
        budget, _runner = self.budget(fixed(1, "gh: Resource unavailable (HTTP 429)\n"))
        with self.assertRaises(gapi.RateLimited) as caught:
            budget.run(["gh", "release", "download", "v1", "--pattern", "release.tgz"])
        self.assertEqual(caught.exception.scope, "secondary")
        self.assertTrue(caught.exception.dispatched)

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

    def test_retry_after_on_403_with_generic_error_establishes_cooldown(self):
        budget, _ = self.budget(fixed(1, http(403, retry_after=120, error="Forbidden")))
        with self.assertRaises(gapi.RateLimited) as caught:
            budget.run(["gh", "api", "repos/x"])
        self.assertEqual((caught.exception.scope, caught.exception.until), ("secondary", 1120))

    def test_graphql_extensions_rate_limit_code_is_structured_throttle_evidence(self):
        body = json.dumps({"data": None, "errors": [{"message": "denied",
                                                           "extensions": {"code": "RATE_LIMITED"}}]})
        budget, _runner = self.budget(fixed(0, OK, stdout=body))
        with self.assertRaises(gapi.RateLimited):
            budget.run(["gh", "api", "graphql", "-f", "query=query { viewer { login } }"])

    def test_graphql_stdout_rate_limit_body_not_retained_in_debug_error(self):
        marker = "PRIVATE-ISSUE-AND-TOKEN-BODY"
        body = json.dumps({"errors": [{"type": "RATE_LIMITED", "message": marker}]})
        budget, _runner = self.budget(fixed(1, "gh: GraphQL query failed\n", stdout=body))
        with self.assertRaises(gapi.RateLimited) as caught:
            budget.run(["gh", "api", "graphql", "-f", "query=query { viewer { login } }"])
        self.assertNotIn(marker, str(caught.exception))
        self.assertNotIn(marker, caught.exception.reason)

    def test_graphql_structured_rate_limit_errors_classify_success_and_failure_responses(self):
        for rc in (0, 1):
            with self.subTest(rc=rc):
                debug = ("* Request to https://api.github.com/graphql\n< HTTP/2.0 200 OK\n"
                         "< X-Ratelimit-Remaining: 0\n< X-Ratelimit-Reset: 1100\n"
                         "< X-Ratelimit-Resource: graphql\n* Request took 3ms\n")
                body = json.dumps({"data": None, "errors": [{"type": "RATE_LIMITED", "message": "limit"}]})
                budget, runner = self.budget(fixed(rc, debug, stdout=body))
                with self.assertRaises(gapi.RateLimited) as caught:
                    budget.run(["gh", "api", "graphql", "-f", "query=query { viewer { login } }"])
                self.assertEqual(len(runner.calls), 1)
                self.assertTrue(caught.exception.dispatched)
                self.assertEqual((caught.exception.scope, caught.exception.until), ("graphql", 1101))

    def test_non_graphql_response_body_rate_limit_words_are_ignored(self):
        debug = ("* Request to https://api.github.com/repos/example-owner/app/releases/1\n"
                 "< HTTP/2.0 200 OK\n< X-Ratelimit-Remaining: 4000\n"
                 "< X-Ratelimit-Resource: core\n* Request took 3ms\n"
                 '{"body":"API rate limit already exceeded is an issue title"}\n')
        budget, _runner = self.budget(fixed(0, debug))
        rc, _out, _error = budget.run(["gh", "release", "view", "v1", "--repo", "example-owner/app"])
        self.assertEqual(rc, 0)
        self.assertEqual(budget.cooldowns, {})

    def test_debug_graphql_body_is_parsed_without_leaking_into_errors(self):
        marker = "PRIVATE-ISSUE-AND-TOKEN-BODY"
        debug = ("* Request to https://api.github.com/graphql\n< HTTP/2.0 200 OK\n"
                 "< X-Ratelimit-Remaining: 4000\n< X-Ratelimit-Resource: graphql\n"
                 f'{{"errors":[{{"message":"API rate limit exceeded {marker}"}}]}}\n'
                 "* Request took 3ms\n")
        blocks, error = gapi.parse_debug(debug)
        self.assertTrue(gapi._debug_graphql_throttle(debug))
        self.assertEqual(blocks[0]["status"], 200)
        self.assertNotIn(marker, error)

    def test_first_pr_checks_argv_throttles_from_primary_200_debug_error(self):
        debug = ("* Request to https://api.github.com/graphql\n< HTTP/2.0 200 OK\n"
                 "< X-Ratelimit-Remaining: 0\n< X-Ratelimit-Reset: 1100\n"
                 "< X-Ratelimit-Resource: graphql\n* Request took 3ms\n"
                 "gh: API rate limit already exceeded\n")
        budget, runner = self.budget(fixed(0, debug))
        argv = ["gh", "pr", "checks", "5", "--repo", "example-owner/app", "--json", "name,bucket,workflow"]
        with self.assertRaises(gapi.RateLimited) as caught:
            budget.run(argv, timeout=120)
        self.assertEqual(runner.calls, [argv])
        self.assertEqual((caught.exception.scope, caught.exception.until), ("graphql", 1101))
        self.assertTrue(caught.exception.dispatched)

    def test_headerless_429_status_with_generic_stderr_is_throttled(self):
        debug = ("* Request to https://api.github.com/repos/example-owner/app\n"
                 "< HTTP/2.0 429 Too Many Requests\n* Request took 3ms\n"
                 "gh: Request failed (HTTP 429)\n")
        budget, _runner = self.budget(fixed(1, debug))
        with self.assertRaises(gapi.RateLimited) as caught:
            budget.run(["gh", "api", "repos/x"])
        self.assertEqual(caught.exception.scope, "secondary")

    def test_write_trace_bodies_cannot_create_throttle_or_leak_data(self):
        marker = "PRIVATE-PATCH-MARKER"
        request = json.dumps({"body": f"secondary rate limit {marker}"}, indent=2)
        response = f"{{\"message\":\"gh: API rate limit exceeded {marker}\"}}\n"
        after_headers = "gh: API rate limit exceeded inside response\n"
        external_error = "gh: Resource not accessible by integration (HTTP 403)"
        trace = ("* Request to https://api.github.com/repos/example-owner/app/issues/1\n"
                 + request + "\n"
                 + "< HTTP/2.0 403 Forbidden\n< X-Ratelimit-Remaining: 4000\n"
                 + "< X-Ratelimit-Resource: core\n"
                 + response + after_headers + "* Request took 3ms\n")
        path = self.tmp / storage.DB_NAME
        for label, debug in (("request body only", trace.replace(response + after_headers, "")),
                             ("response mimic", trace)):
            with self.subTest(label=label):
                budget, _runner = self.budget(fixed(1, debug + external_error + "\n"))
                budget.configure(_store_for(self, path), stop=threading.Event())
                rc, _out, error = budget.run(
                    ["gh", "api", "--method", "PATCH", "repos/example-owner/app/issues/1"])
                self.assertEqual(rc, 1)
                self.assertEqual(error, external_error)
                self.assertEqual(budget.cooldowns, {})
                persisted = _db_text(path)
                self.assertNotIn(marker, persisted)
                self.assertNotIn("secondary rate limit", persisted)

    def test_headerless_429_metadata_survives_but_body_does_not(self):
        debug = ("* Request to https://api.github.com/repos/example-owner/app\n"
                 "< HTTP/2.0 429 Too Many Requests\n< Retry-After: 120\n"
                 "gh: API rate limit already exceeded\n")
        blocks, error = gapi.parse_debug(debug)
        self.assertEqual(blocks[0]["status"], 429)
        self.assertEqual(blocks[0]["retry_after"], 120)
        self.assertEqual(error, "")
        budget, _ = self.budget(fixed(1, debug))
        with self.assertRaises(gapi.RateLimited) as caught:
            budget.run(["gh", "api", "repos/x"])
        self.assertEqual(caught.exception.until, 1120)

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

    def test_primary_and_retry_after_both_pause_until_the_later_deadline(self):
        debug = http(429, remaining=0, resource="graphql", reset=1100, retry_after=120,
                     error="API rate limit exceeded")
        budget, _runner = self.budget(fixed(1, debug))
        with self.assertRaises(gapi.RateLimited) as caught:
            budget.run(["gh", "pr", "checks", "5"])
        self.assertEqual(budget.cooldowns["graphql"]["until"], 1101)
        self.assertEqual(budget.cooldowns["secondary"]["until"], 1120)
        self.assertEqual((caught.exception.scope, caught.exception.until), ("secondary", 1120))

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

    def test_permission_403_with_zero_quota_does_not_establish_a_cooldown(self):
        debug = http(403, remaining=0, resource="core", reset=1100,
                     error="Must have admin rights to Repository")
        budget, runner = self.budget(fixed(1, debug))
        rc, _out, error = budget.run(["gh", "api", "repos/x"])
        self.assertEqual(rc, 1)
        self.assertIn("Must have admin rights", error)
        self.assertEqual(budget.cooldowns, {}, "empty quota on ordinary permission failure is not throttle evidence")
        self.assertEqual(len(runner.calls), 1)
        # A later call can be refused by the independently authoritative zero-remaining observation.
        with self.assertRaises(gapi.RateLimited) as caught:
            budget.run(["gh", "api", "repos/x"])
        self.assertFalse(caught.exception.dispatched)
        self.assertEqual(len(runner.calls), 1)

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
        path = self.tmp / storage.DB_NAME
        first, _ = self.budget(fixed(1, http(403, retry_after=120, error="secondary rate limit")))
        first.configure(_store_for(self, path), stop=threading.Event())
        with self.assertRaises(gapi.RateLimited):
            first.run(["gh", "api", "repos/x"])

        clock = Clock(1010.0)
        restarted, runner = self.budget(fixed(0, OK), clock=clock)
        restarted.configure(_store_for(self, path), stop=threading.Event())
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
        budget.configure(_store_for(self, self.tmp / storage.DB_NAME), stop=stop)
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

    def test_late_call_response_cannot_replace_zero_or_newer_window(self):
        clock = Clock()
        first_started, release_first = threading.Event(), threading.Event()
        old = http(200, remaining=40, reset=1100)
        zero = http(200, remaining=0, reset=1100)
        older = http(200, remaining=500, reset=1090)

        def reply(argv):
            if argv[-1] == "late":
                first_started.set()
                release_first.wait(5)
                return 0, old, ""
            if argv[-1] == "zero":
                return 0, zero, ""
            return 0, older, ""

        budget, runner = self.budget(reply, clock=clock)
        late = threading.Thread(target=lambda: budget.run(["gh", "api", "repos/x", "late"]))
        late.start()
        self.assertTrue(first_started.wait(3))
        clock.t += 1
        budget.run(["gh", "api", "repos/x", "zero"])
        clock.t += 1
        release_first.set()
        late.join(5)
        self.assertFalse(late.is_alive())
        clock.t = 1102
        with budget._cv:
            budget.cooldowns.clear()  # allow the deliberately out-of-order probe call through the gate
        budget.run(["gh", "api", "repos/x", "older"])
        self.assertEqual((budget.obs["core"]["remaining"], budget.obs["core"]["reset"]), (0, 1100))
        self.assertEqual(len(runner.calls), 3)

    def test_successful_zero_quota_is_persisted_before_restart(self):
        path = self.tmp / storage.DB_NAME
        budget, _ = self.budget(lambda argv: (0, http(200, remaining=20 if argv[-1] == "positive" else 0,
                                                    reset=1200), ""))
        budget.configure(_store_for(self, path), stop=threading.Event())
        budget.run(["gh", "api", "repos/x", "positive"])
        self.clock.t += 10  # before telemetry persistence interval expires
        budget.run(["gh", "api", "repos/x", "zero"])
        restarted, runner = self.budget(fixed(0, OK), clock=self.clock)
        restarted.configure(_store_for(self, path), stop=threading.Event())
        with self.assertRaises(gapi.RateLimited) as caught:
            restarted.run(["gh", "api", "repos/x"])
        self.assertFalse(caught.exception.dispatched)
        self.assertEqual(runner.calls, [], "restart honors the persisted zero quota")
        self.clock.t = 1201
        restarted.run(["gh", "api", "repos/x"])
        self.assertEqual(len(runner.calls), 1, "dispatch resumes only after reset")

    def test_probe_cancelled_by_drain_preserves_original_success(self):
        draining = threading.Event()
        dispatched = []

        def reply(argv):
            dispatched.append(argv)
            if argv[1:3] == ["api", "repos/x"]:
                draining.set()
                return 0, "", ""
            return 0, "", '{"resources": {"core": {"remaining": 10, "reset": 2000}}}'

        budget, runner = self.budget(reply)
        budget.configure(_store_for(self, self.tmp / storage.DB_NAME), stop=threading.Event(),
                         admission=draining.is_set)
        result = budget.run(["gh", "api", "repos/x"])
        self.assertEqual(result, (0, "", ""))
        self.assertEqual(len(runner.calls), 1)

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

    def test_worded_404_and_retry_after_do_not_create_cooldown_without_throttle_evidence(self):
        debug = http(404, remaining=4000, retry_after=120, error="Resource not found")
        budget, _runner = self.budget(fixed(1, debug))
        rc, _out, error = budget.run(["gh", "api", "repos/x"])
        self.assertEqual(rc, 1)
        self.assertIn("Resource not found", error)
        self.assertEqual(budget.cooldowns, {})

    def test_success_without_debug_status_reconciles_at_bounded_cadence(self):
        probe = json.dumps({"resources": {"core": {"limit": 5000, "remaining": 20, "reset": 2000}}})

        def reply(argv):
            if argv[1:3] == ["api", "rate_limit"]:
                return 0, "", probe
            return 0, "", "{}"

        runner = Runner(reply)
        budget = gapi.Budget(clock=self.clock)
        budget.configure(_store_for(self, self.tmp / storage.DB_NAME), stop=threading.Event())
        with mock.patch.object(gapi.subprocess, "run", side_effect=runner):
            budget.run(["gh", "api", "repos/x"])
            budget.run(["gh", "api", "repos/x"])
            self.assertEqual(len(runner.calls), 3)  # two original calls and one probe
            self.assertEqual(budget.obs["core"]["remaining"], 20)
            self.clock.t += gapi.PROBE_INTERVAL
            budget.run(["gh", "api", "repos/x"])
        self.assertEqual(len(runner.calls), 5)

    def test_late_success_does_not_clear_secondary_failure_streak_during_cooldown(self):
        entered, release = threading.Event(), threading.Event()
        budget, _runner = self.budget(lambda argv: self._late_success_reply(argv, entered, release))
        late = threading.Thread(target=lambda: budget.run(["gh", "api", "repos/x", "late"]))
        late.start()
        self.assertTrue(entered.wait(3))
        with self.assertRaises(gapi.RateLimited):
            budget.run(["gh", "api", "repos/x", "throttle"])
        failures = budget.failures["secondary"]
        release.set()
        late.join(3)
        self.assertFalse(late.is_alive())
        self.assertEqual(budget.failures["secondary"], failures)
        self.assertGreater(budget.cooldowns["secondary"]["until"], self.clock())

    @staticmethod
    def _late_success_reply(argv, entered, release):
        if argv[-1] == "late":
            entered.set()
            release.wait(5)
            return 0, OK, "late success"
        return 1, http(429, remaining=None), ""

    def test_headerless_429_probe_preserves_secondary_backoff_streak(self):
        probe = json.dumps({"resources": {"core": {"remaining": 100, "reset": 2000}}})

        def reply(argv):
            if argv[1:3] == ["api", "rate_limit"]:
                return 0, http(200), probe
            return 1, http(429, remaining=None), ""

        budget, runner = self.budget(reply)
        budget.configure(_store_for(self, self.tmp / storage.DB_NAME), stop=threading.Event())
        delays = []
        with mock.patch.object(gapi.random, "random", return_value=0):
            for _ in range(3):
                with self.assertRaises(gapi.RateLimited) as caught:
                    budget.run(["gh", "api", "repos/x"])
                delays.append(caught.exception.until - self.clock())
                self.clock.t = caught.exception.until
        self.assertEqual(delays, [60, 120, 240])
        probes = [call for call in runner.calls if call[1:3] == ["api", "rate_limit"]]
        self.assertEqual(len(probes), 3)

    def test_concurrent_headerless_throttles_share_probe_interval(self):
        probe = json.dumps({"resources": {"core": {"remaining": 100, "reset": 2000}}})
        dispatched = threading.Barrier(2)

        def reply(argv):
            if argv[1:3] == ["api", "rate_limit"]:
                return 0, http(200), probe
            dispatched.wait(3)
            return 1, http(429, remaining=None), ""

        budget, runner = self.budget(reply)
        failures = []

        def invoke(path):
            try:
                budget.run(["gh", "api", path])
            except gapi.RateLimited as exc:
                failures.append(exc)

        threads = [threading.Thread(target=invoke, args=(f"repos/x/{n}",)) for n in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(len(failures), 2)
        probes = [call for call in runner.calls if call[1:3] == ["api", "rate_limit"]]
        self.assertEqual(len(probes), 1)

    def test_headerless_paginated_final_429_triggers_probe(self):
        probe = json.dumps({"resources": {"core": {"remaining": 100, "reset": 2000}}})
        first = http(200, remaining=4000)
        final = http(429, remaining=None)

        def reply(argv):
            if argv[1:3] == ["api", "rate_limit"]:
                return 0, http(200), probe
            return 1, first + final, ""

        budget, runner = self.budget(reply)
        with self.assertRaises(gapi.RateLimited):
            budget.run(["gh", "api", "--paginate", "repos/x"])
        self.assertEqual(len(runner.calls), 2)
        self.assertEqual(runner.calls[1][1:3], ["api", "rate_limit"])

    def test_probe_retry_after_strengthens_headerless_throttle_cooldown(self):
        probe_debug = http(429, remaining=None, retry_after=600, error="secondary rate limit")

        def reply(argv):
            if argv[1:3] == ["api", "rate_limit"]:
                return 1, probe_debug, ""
            return 1, http(429, remaining=None), ""

        budget, runner = self.budget(reply)
        with self.assertRaises(gapi.RateLimited) as caught:
            budget.run(["gh", "api", "repos/x"])
        self.assertGreaterEqual(caught.exception.until, self.clock.t + 600)
        self.assertEqual(len(runner.calls), 2)
        self.assertEqual(budget.counters["(unbound)"]["0"]["cli"], 2)

    def test_headerless_429_positive_probe_keeps_published_secondary_cooldown(self):
        probe = json.dumps({"resources": {"core": {"limit": 5000, "remaining": 100, "reset": 2000}}})

        def reply(argv):
            if argv[1:3] == ["api", "rate_limit"]:
                return 0, http(200, remaining=None), probe
            return 1, http(429, remaining=None, error=""), ""

        budget, runner = self.budget(reply)
        with self.assertRaises(gapi.RateLimited) as caught:
            budget.run(["gh", "api", "repos/x"])
        self.assertEqual(caught.exception.scope, "secondary")
        self.assertGreaterEqual(caught.exception.until, 1060)
        self.assertEqual(sum(call[1:3] == ["api", "rate_limit"] for call in runner.calls), 1)
        calls = len(runner.calls)
        with self.assertRaises(gapi.RateLimited):
            budget.run(["gh", "api", "repos/x"])
        self.assertEqual(len(runner.calls), calls, "positive probe cannot erase the observed 429 cooldown")

    def test_conservative_cooldown_is_saved_before_probe_dispatch(self):
        path = self.tmp / storage.DB_NAME

        def reply(argv):
            if argv[1:3] == ["api", "rate_limit"]:
                self.assertGreaterEqual(_read(path, {})["cooldowns"]["secondary"]["until"], 1060)
                return 0, http(200, remaining=None), '{"resources": {}}'
            return 1, http(429, remaining=None), ""

        budget, _ = self.budget(reply)
        budget.configure(_store_for(self, path), stop=threading.Event())
        with self.assertRaises(gapi.RateLimited):
            budget.run(["gh", "api", "repos/x"])
        counters = budget.counters["(unbound)"]["0"]
        self.assertEqual((counters["cli"], counters["http"], counters["no_headers"]), (2, 2, 1))

    def test_headerless_throttle_is_decided_by_the_probe(self):
        # No X-RateLimit headers on the throttled response: the single central probe reports the real quota.
        probe = json.dumps({"resources": {"core": {"limit": 5000, "remaining": 0, "reset": 2000}}})

        def reply(argv):  # (rc, stderr, stdout)
            if argv[1:3] == ["api", "rate_limit"]:
                return 0, http(200, remaining=None), probe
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
        path = self.tmp / storage.DB_NAME
        budget, _ = self.budget(fixed(1, debug, stdout=secret))
        budget.configure(_store_for(self, path), stop=threading.Event())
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
        text = " ".join(logs) + "\n" + _db_text(path)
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
        path = tmp / storage.DB_NAME
        now = 4000.0
        _write(path, {"saved_at": 3900,
                      "resources": {"core": {"limit": 5000, "remaining": 4200, "reset": 1900, "observed_at": 3900}},
                      "cooldowns": {"secondary": {"until": 4500, "reason": "x"}},
                      "counters": {"app": {"1": {"cli": 3, "http": 7, "no_headers": 1}}}})
        fresh = "\n".join(lifecycle_projects.github_api_lines(path, now=now))
        self.assertIn("github api state: fresh", fresh)
        self.assertIn("gh CLI invocations 3", fresh)
        self.assertIn("HTTP requests (measured) 7", fresh)
        self.assertIn("GraphQL points (reported by GitHub for controller queries) not measured", fresh)
        self.assertIn("github cooldown secondary", fresh)
        self.assertIn("github core: remaining 4200/5000, reset 1900, observed 1970-01-01T01:05:00Z", fresh)
        self.assertNotIn("(stale)", fresh.split("github cooldown")[0])

        stale = "\n".join(lifecycle_projects.github_api_lines(path, now=now + 1000))
        self.assertIn("github api state: stale", stale)
        self.assertIn("github core (stale): remaining 4200/5000", stale)
        self.assertIn("(stale)", stale)

        recorded = tmp / "recorded.json"
        _write(recorded, {"saved_at": 3900, "counters": {"app": {"1": {"cli": 1, "http": 1, "points": 12}}}})
        self.assertIn("GraphQL points (reported by GitHub for controller queries) 12",
                      "\n".join(lifecycle_projects.github_api_lines(recorded, now=now)))

        missing = "\n".join(lifecycle_projects.github_api_lines(tmp / "absent.json", now=now))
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
        worker = controller_worker.ProjectWorker(cfg, glob, threading.Event(), threading.Lock())
        worker.state.pdir.mkdir(parents=True, exist_ok=True)
        cdb.register_project(tmp / "state", "app", "example-owner/app", tmp / "checkout")
        self.addCleanup(worker.close)
        state = {"coordinator": {"tag": "v1.0.0", "type": "FEATURE", "phase": "publish", "number": 3}}
        saved = []
        throttle = ctl.GitHubRateLimited("graphql", time.time() + 600, "primary")
        with mock.patch.object(controller_github, "base_head", return_value="a" * 40), \
             mock.patch.object(worker.publication, "main_ci_state_or_wait", return_value="passed"), \
             mock.patch.object(worker.publication, "qualification_config", return_value=("required.yml", ("check",))), \
             mock.patch.object(worker.ticket, "save_release_state", side_effect=lambda s: saved.append(dict(s))), \
             mock.patch.object(release_policy, "qualification_run", side_effect=throttle):
            with self.assertRaises(ctl.GitHubRateLimited):
                worker.publication.publish_rechecks_pass(state, {}, None, "a" * 40)
        self.assertEqual(state["coordinator"]["phase"], "publish")
        self.assertEqual(saved, [])


class WorkerRateLimitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gh-worker-"))
        cfg = {"name": "app", "repo": "example-owner/app", "directory": str(self.tmp / "checkout"),
               "project_owner": "example-owner", "project_number": 7}
        glob = {"state_dir": str(self.tmp / "state"), "wrapper": str(self.tmp / "wrapper"),
                "opencode": str(self.tmp / "oc"), "poll_seconds": 300}
        self.worker = controller_worker.ProjectWorker(cfg, glob, threading.Event(), threading.Lock())
        self.worker.state.pdir.mkdir(parents=True, exist_ok=True)
        # Production activates controller.db before any worker runs; a worker never starts without it.
        cdb.register_project(self.tmp / "state", "app", "example-owner/app", self.tmp / "checkout")
        self.addCleanup(self.worker.close)

    def test_rate_limit_during_ci_keeps_checkpoint_and_starts_no_work(self):
        checkpoint = {"kind": "issue", "number": 7, "url": "https://github.com/example-owner/app/issues/7",
                      "phase": "ci", "pr_number": 5, "started": 1.0}
        self.worker.state.save_checkpoint(checkpoint)
        before = cdb.read_checkpoint(self.worker)
        pr = {"number": 5, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": "a" * 40}}
        # `gh pr checks` is classified as GraphQL (see github_api.scope_for), so that scope is cooling down.
        cooldown = {"graphql": {"until": time.time() + 600, "reason": "test"}}

        def no_real_gh(*args, **kwargs):
            raise AssertionError("a real gh call was attempted")

        with mock.patch.object(self.worker.gates, "related_pr", return_value=pr), \
             mock.patch.object(self.worker.checkout, "checkout_state", return_value=("main", False)), \
             mock.patch.object(self.worker.checkout, "checkout_problem", return_value=""), \
             mock.patch.object(self.worker.tasks, "is_bootstrap", return_value=False), \
             mock.patch.object(self.worker.gates, "route_divergence", return_value=False), \
             mock.patch.object(self.worker.gates, "review_gate", return_value=False), \
             mock.patch.object(self.worker.execution, "run_wrapper") as wrapper, \
             mock.patch.object(gapi.API, "_runner", no_real_gh), \
             mock.patch.dict(gapi.API.cooldowns, cooldown):
            with self.assertRaises(ctl.GitHubRateLimited):
                self.worker._cycle("issue", 7, checkpoint["url"], None)
        self.assertEqual(cdb.read_checkpoint(self.worker), before)
        self.assertEqual(cdb.read_retries(self.worker), {})
        self.assertEqual(self.worker.state.db.load_backoff("app")["failures"], 0)
        # A GitHub rate limit is not an AI quota event: it must not write a quota block into controller.db.
        quota_store = storage.Store(self.worker.state.state_home / storage.DB_NAME, readonly=True)
        try:
            self.assertFalse(quota_store.load_quota().get("legacy_blocked"))
        finally:
            quota_store.close()
        wrapper.assert_not_called()

    def test_stop_while_queued_writes_no_backoff_or_failure_state(self):
        # A stop raised from inside an iteration (a call queued for a slot when shutdown began) must end the
        # worker without the generic failure path: no worker backoff, no retry entry, no notice of an error.
        stop = self.worker.state.stop

        def stopping_iteration():
            stop.set()
            raise gapi.Stopped("controller stopping; GitHub call not started")

        with mock.patch.object(self.worker, "validate"), \
             mock.patch.object(self.worker.state, "worker_ready", return_value=0), \
             mock.patch.object(self.worker, "one_iteration", side_effect=stopping_iteration), \
             mock.patch.object(self.worker.state, "worker_pause") as pause:
            self.worker.run()
        pause.assert_not_called()
        self.assertEqual(self.worker.state.db.load_backoff("app")["failures"], 0)
        self.assertEqual(cdb.read_retries(self.worker), {})

    def test_run_loop_waits_for_the_cooldown_without_backoff_state(self):
        stop = self.worker.state.stop
        waits = []

        def record_wait(seconds):
            waits.append(seconds)
            stop.set()

        with mock.patch.object(self.worker, "validate"), \
             mock.patch.object(self.worker.state, "worker_ready", return_value=0), \
             mock.patch.object(self.worker, "one_iteration",
                               side_effect=ctl.GitHubRateLimited("core", time.time() + 30, "test")), \
             mock.patch.object(self.worker, "_idle_wait", side_effect=record_wait):
            self.worker.run()
        self.assertEqual(len(waits), 1)
        self.assertTrue(0 < waits[0] <= 300)
        self.assertEqual(self.worker.state.db.load_backoff("app")["failures"], 0)
        self.assertEqual(cdb.read_retries(self.worker), {})


if __name__ == "__main__":
    unittest.main()
