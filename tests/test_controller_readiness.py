"""Startup readiness (issue #20): state/ready.json binds readiness to the current controller process.

Readiness proves only that Engram and every enabled worker initialized in THIS process. It is not
proof of continuous task progress. Offline and deterministic: lifecycle cases reuse the release-archive
World from test_lifecycle_update (virtual clock, fake service); controller cases load
autonomy-controller.py with fake Engram/workers and never touch GitHub, OpenCode, systemctl or the real
state directory. Only the self-pid parse test reads the real /proc.
"""
from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import signal
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(TESTS))
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import lifecycle as lc  # noqa: E402
import controller_db as cdb  # noqa: E402
import dco  # noqa: E402
import storage  # noqa: E402
import lifecycle_service  # noqa: E402
from test_lifecycle_update import Base, FakeClock, fake_start_ticks, good_marker  # noqa: E402
from test_drain import DrainFixture, wait_until  # noqa: E402

spec = importlib.util.spec_from_file_location('readiness_controller', ROOT / 'autonomy-controller.py')
ctl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ctl)
import controller_activation  # noqa: E402
import controller_config  # noqa: E402
import controller_worker  # noqa: E402

HEALTHY_STATE = {'ActiveState': 'active', 'SubState': 'running', 'MainPID': 4242, 'NRestarts': 0}


def stat_line(pid: int, comm: str, starttime: int) -> str:
    """A /proc/<pid>/stat line: fields 3..22 follow the last ')'; starttime is field 22 (index 19)."""
    fields = ['S'] + ['0'] * 18 + [str(starttime)]
    return f'{pid} ({comm}) ' + ' '.join(fields) + '\n'


class LoadConfigDigestTest(unittest.TestCase):
    """NB8: main() parses config.json from the bytes it digests (one read), with json_read's error semantics."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='ac-cfg-'))
        self.addCleanup(lambda: __import__('shutil').rmtree(self.dir, ignore_errors=True))
        self.path = self.dir / 'config.json'

    def test_digest_and_parse_come_from_the_same_bytes(self):
        text = '{"projects": [{"name": "example-project"}]}\n'
        self.path.write_text(text, encoding='utf-8')
        config, digest = controller_config.load_config(self.path)
        self.assertEqual(config, {'projects': [{'name': 'example-project'}]})
        self.assertEqual(digest, __import__('hashlib').sha256(text.encode('utf-8')).hexdigest())

    def test_a_missing_file_gives_no_config_and_no_digest(self):
        self.assertEqual(controller_config.load_config(self.path), (None, None))

    def test_a_file_replaced_between_reads_cannot_split_digest_and_parse(self):
        # The old code read the bytes for the digest and then parsed the path again. Only one read happens now:
        # the parse result must be exactly what the digest covers, even if the file changes after the read.
        self.path.write_text('{"projects": []}', encoding='utf-8')
        real_read = Path.read_bytes
        calls = []

        def read_then_swap(path):
            data = real_read(path)
            calls.append(path)
            if len(calls) == 1:
                path.write_text('{"projects": [{"name": "other"}]}', encoding='utf-8')
            return data

        with mock.patch.object(Path, 'read_bytes', read_then_swap):
            config, digest = controller_config.load_config(self.path)
        self.assertEqual(len(calls), 1, 'config.json is read once')
        self.assertEqual(config, {'projects': []})
        self.assertEqual(digest, __import__('hashlib').sha256(b'{"projects": []}').hexdigest())

    def test_invalid_json_keeps_json_reads_message(self):
        self.path.write_text('{not json', encoding='utf-8')
        with self.assertRaises(ctl.ControllerError) as raised:
            controller_config.load_config(self.path)
        self.assertIn(f'Invalid persistent state {self.path}:', str(raised.exception))
        expected = None
        try:
            ctl.json_read(self.path)
        except ctl.ControllerError as exc:
            expected = str(exc)
        self.assertEqual(str(raised.exception), expected)


class ProcessStartTicksTest(unittest.TestCase):
    def test_parses_starttime_when_comm_has_spaces_and_parentheses(self):
        line = stat_line(77, 'odd (name) x', 424242)
        with mock.patch.object(lc.Path, 'read_text', return_value=line):
            self.assertEqual(lc.process_start_ticks(77), 424242)
        with mock.patch.object(ctl.Path, 'read_text', return_value=line):
            self.assertEqual(controller_activation.process_start_ticks(77), 424242)

    def test_real_self_pid_returns_a_positive_integer(self):
        self.assertIsInstance(lc.process_start_ticks(os.getpid()), int)
        self.assertGreater(controller_activation.process_start_ticks(os.getpid()), 0)

    def test_missing_pid_returns_none(self):
        self.assertIsNone(lc.process_start_ticks(999999999))
        self.assertIsNone(controller_activation.process_start_ticks(999999999))


class ControllerReadyTest(unittest.TestCase):
    """lifecycle_service.controller_ready: only the marker of THIS pid and its current start ticks is ready."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='ready-')
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / 'state'
        self.state.mkdir(mode=0o700)
        patcher = mock.patch.object(lifecycle_service, 'process_start_ticks', side_effect=fake_start_ticks)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, doc):
        (self.state / lifecycle_service.CONTROLLER_READY).write_text(doc if isinstance(doc, str) else json.dumps(doc))

    def test_current_marker_is_ready(self):
        self.write(good_marker(1234))
        self.assertTrue(lifecycle_service.controller_ready(self.state, 1234))

    def test_missing_marker_is_not_ready(self):
        self.assertFalse(lifecycle_service.controller_ready(self.state, 1234))

    def test_previous_pid_marker_is_stale(self):
        self.write(good_marker(1233))
        self.assertFalse(lifecycle_service.controller_ready(self.state, 1234))

    def test_same_pid_with_other_start_ticks_is_stale_pid_reuse(self):
        self.write({**good_marker(1234), 'started': 1})
        self.assertFalse(lifecycle_service.controller_ready(self.state, 1234))

    def test_unknown_schema_is_not_ready(self):
        self.write({**good_marker(1234), 'schema': 2})
        self.assertFalse(lifecycle_service.controller_ready(self.state, 1234))

    def test_garbage_and_non_integer_fields_are_not_ready(self):
        for doc in ('{not json', [], {'schema': 1, 'pid': '1234', 'started': fake_start_ticks(1234)},
                    {'schema': 1, 'pid': True, 'started': fake_start_ticks(1234)}, {**good_marker(1234), 'started': None}):
            with self.subTest(doc=doc):
                self.write(doc)
                self.assertFalse(lifecycle_service.controller_ready(self.state, 1234))

    def test_process_gone_is_not_ready(self):
        self.write(good_marker(1234))
        with mock.patch.object(lifecycle_service, 'process_start_ticks', return_value=None):
            self.assertFalse(lifecycle_service.controller_ready(self.state, 1234))

    def test_deeply_nested_marker_is_not_ready_without_raising(self):
        # json.loads raises RecursionError here; a probe must answer "not ready", never escape.
        self.write('[' * 100000)
        self.assertFalse(lifecycle_service.controller_ready(self.state, 1234))


class SyncControllerReadyTest(unittest.TestCase):
    """controller_activation.sync_controller_ready: publish only when every worker is initialized."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='sync-ready-')
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / 'state'
        self.state.mkdir(mode=0o700)
        self.marker = self.state / controller_activation.CONTROLLER_READY

    @staticmethod
    def worker(initialized: bool):
        w = SimpleNamespace(initialized=threading.Event())
        if initialized:
            w.initialized.set()
        return w

    def test_not_published_while_any_worker_is_uninitialized(self):
        self.assertFalse(controller_activation.sync_controller_ready(self.state, [self.worker(True), self.worker(False)]))
        self.assertFalse(self.marker.exists())

    def test_published_when_every_worker_is_initialized(self):
        self.assertTrue(controller_activation.sync_controller_ready(self.state, [self.worker(True), self.worker(True)]))
        self.assertTrue(self.marker.exists())

    def test_helper_edge_case_empty_list_publishes(self):
        # Helper edge case only: validate_config rejects zero enabled projects, so main() never passes [].
        self.assertTrue(controller_activation.sync_controller_ready(self.state, []))
        self.assertTrue(self.marker.exists())

    def test_marker_binds_this_process_and_its_real_start_ticks(self):
        controller_activation.sync_controller_ready(self.state, [self.worker(True)], 'a' * 64)
        doc = json.loads(self.marker.read_text(encoding='utf-8'))
        self.assertEqual(doc['schema'], 1)
        self.assertEqual(doc['pid'], os.getpid())
        self.assertEqual(doc['started'], controller_activation.process_start_ticks(os.getpid()))
        # config_sha256 is the digest of the config bytes this process loaded (web pending detection).
        self.assertEqual(doc['config_sha256'], 'a' * 64)
        self.assertEqual(self.marker.stat().st_mode & 0o777, 0o600)

    def test_lifecycle_accepts_the_marker_written_by_this_process(self):
        controller_activation.sync_controller_ready(self.state, [self.worker(True)])
        self.assertTrue(lifecycle_service.controller_ready(self.state, os.getpid()))


class WorkerStartupTest(DrainFixture):
    """ProjectWorker.run: initialization for readiness, including a backoff persisted by a previous process."""

    def start(self, worker):
        # Cleanups run last-in-first-out: register close first so it runs after the thread has joined.
        self.addCleanup(worker.close)
        return super().start(worker)

    def make(self, iteration):
        w = controller_worker.ProjectWorker(dict(self.cfg), self.global_cfg, self.stop, threading.Lock())
        w.state.lock_path = self.lock
        w.park_poll = 0.05
        w.validate = lambda ignore_conflicts=False: None
        w.one_iteration = iteration
        return w

    def test_persisted_backoff_from_a_previous_process_does_not_block_readiness(self):
        counts = {'validate': 0, 'iterations': 0}

        def iteration():
            counts['iterations'] += 1
            return 300
        w = self.make(iteration)

        def validate(ignore_conflicts=False):
            counts['validate'] += 1
        w.validate = validate
        w.state.pdir.mkdir(parents=True, exist_ok=True)
        with w.state.db.write() as tx:  # the persisted backoff of a previous process (project_runtime)
            tx.set_backoff('alpha', failures=3, until=time.time() + 3600, reason='old')
        self.start(w)
        self.assertTrue(wait_until(w.initialized.is_set), 'validation must run before the persisted backoff')
        self.assertEqual(counts['validate'], 1)
        self.assertEqual(counts['iterations'], 0, 'the persisted backoff still holds the task')

    def test_failed_initial_validation_pauses_and_is_not_retried_in_a_tight_loop(self):
        counts = {'validate': 0}
        w = self.make(lambda: 300)

        def validate(ignore_conflicts=False):
            counts['validate'] += 1
            raise ctl.ControllerError('github unreachable')
        w.validate = validate
        self.start(w)
        self.assertTrue(wait_until(lambda: w.state.db.load_backoff('alpha')['failures'] > 0),
                        'a failure must go through worker_pause')
        time.sleep(0.3)
        self.assertEqual(counts['validate'], 1)
        self.assertFalse(w.initialized.is_set())

    def test_operator_stop_killed_wrapper_records_no_backoff(self):
        """#338: `systemctl stop` SIGTERMs the wrapper too. A wrapper that exits -15 as the stop is set must end the
        iteration as an operator stop: no worker_pause (no failures+1, no backoff) and no restart delay."""
        import subprocess as sp
        from unittest import mock as mk

        class SignalKilled:
            pid = 4246
            def poll(self): return -15
            def wait(self, timeout=None): return -15

        ran = {'iterations': 0}

        def fake_popen(*args, **kwargs):
            self.stop.set()  # the same SIGTERM that killed the wrapper sets the controller stop (the worker's event)
            return SignalKilled()

        def one_iteration():
            # The real run_wrapper, the SIGTERM ordering and the real post-run path. Process-group signals and the
            # real gates are replaced; everything from the spawn to the return value is the production code.
            ran['iterations'] += 1
            rc, _ = w.execution.run_wrapper('PROMPT', 'issue', 1, timeout_seconds=60)
            ran['rc'] = rc
            return 300
        w = self.make(one_iteration)
        class _MemoryRuntime:
            """A memory runtime that verifies: the real memory_gate runs, so its stop check is exercised."""
            def verify(self, stop): return True
        w.state.global_cfg['_memory_runtime'] = _MemoryRuntime()
        w.state.pdir.mkdir(parents=True, exist_ok=True)
        # Native roles need a model before any paid run (the worker otherwise pauses before the wrapper is reached).
        cdb.assign_roles(w.state.state_home / storage.DB_NAME)
        # The commit-identity and hook steps (DCO) need a configured Git identity; this test is about the stop, so both
        # are stubbed, as test_regressions.py does. Their order is not under test here.
        with mk.patch.object(dco, 'operator_identity', return_value='Example Operator <operator@example.invalid>'), \
             mk.patch.object(dco, 'install_commit_hook', return_value='current'), \
             mk.patch.object(w.execution.__class__, 'drain_group'), \
             mk.patch.object(w.execution.__class__, 'prune_logs'), \
             mk.patch.object(w.execution.__class__, 'interrupt_memory_session'), \
             mk.patch.object(sp, 'Popen', side_effect=fake_popen), \
             mk.patch.object(sp, 'run', return_value=sp.CompletedProcess([], 0, '', '')), \
             mk.patch.object(w.state, 'env', return_value={}):
            self.start(w)
            self.assertTrue(wait_until(w.state.stop.is_set))
            self.assertTrue(wait_until(lambda: 'rc' in ran or w.state.db.load_backoff('alpha')['failures'] > 0),
                            'the iteration must finish or record a backoff')
        self.assertEqual(w.state.db.load_backoff('alpha')['failures'], 0,
                         'a stop-killed wrapper is an operator stop, not a failure: no backoff is persisted')
        self.assertEqual(ran.get('rc'), 124, 'the stop-killed wrapper returns the stopped rc')

    def test_idle_worker_is_initialized_without_completing_a_task(self):
        # An idle poll (nothing to do) and a CI-waiting poll both return a wait; neither completes a task.
        seen = []
        w = self.make(lambda: seen.append(1) or 90)
        self.start(w)
        self.assertTrue(wait_until(w.initialized.is_set))
        self.assertTrue(wait_until(lambda: seen))
        self.assertEqual(w.state.db.load_backoff('alpha')['failures'], 0)


REAL_EVENT = threading.Event


class NoWaitEvent(REAL_EVENT):
    """The main loop's 5 s poll (`stop.wait(5)`) returns at once; other waits keep their real semantics."""

    def wait(self, timeout=None):
        if timeout == 5:
            return self.is_set()
        return super().wait(timeout)


class MainReadinessTest(unittest.TestCase):
    """autonomy-controller.main: marker lifecycle around Engram startup and the worker loop.

    The loop is driven without real waits: the 5 s poll returns at once (NoWaitEvent) and the fake runtime
    check ends the run by setting the stop event it was given (no signals, no sleeps).
    """

    class Harness:
        startup_error = None
        worker_initialized = True
        observed: list = []
        recorded: list = []
        marker_at_startup = 'unset'
        checks_before_stop = 1
        stop_event = None

    class FakeRuntime:
        def __init__(self, state):
            self.failed = Path(state) / 'memory' / 'failure'
            self.failed.parent.mkdir(parents=True, exist_ok=True)

        phase = None

        def metric(self, healthy):
            pass

        def record(self, phase, *, failure=None, **_):
            self.phase = phase
            MainReadinessTest.Harness.recorded.append((phase, failure))

        def startup(self):
            # A marker from a previous process must already be gone before Engram startup begins.
            MainReadinessTest.Harness.marker_at_startup = (MainReadinessTest.state / controller_activation.CONTROLLER_READY).exists()
            if MainReadinessTest.Harness.startup_error:
                raise MainReadinessTest.Harness.startup_error

        def check(self, full=False):
            # Runs once per loop, after that loop's readiness publication: record what the loop wrote, then stop.
            path = MainReadinessTest.state / controller_activation.CONTROLLER_READY
            MainReadinessTest.Harness.observed.append(json.loads(path.read_text()) if path.exists() else None)
            if len(MainReadinessTest.Harness.observed) >= MainReadinessTest.Harness.checks_before_stop:
                MainReadinessTest.Harness.stop_event.set()

        def verify(self, stop, full=False):
            self.check(full=full)  # the main loop's availability gate; this fake Engram is always available
            return True

        def close(self):
            pass

    class FakeWorker:
        def __init__(self, cfg, global_cfg, stop, quota_lock):
            self.state = self  # main reads the name and the marker through worker.state
            self.name = str(cfg['name'])
            self.stop = stop
            MainReadinessTest.Harness.stop_event = stop
            self.initialized = threading.Event()
            if MainReadinessTest.Harness.worker_initialized:
                self.initialized.set()

        def has_marker(self):
            return False

        def run(self):
            self.stop.wait(60)

        def close(self):
            pass

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='main-ready-')
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        install = base / 'install'
        MainReadinessTest.state = install / 'state'
        MainReadinessTest.state.mkdir(mode=0o700, parents=True)
        config = base / 'config.json'
        config.write_text(json.dumps({'projects': [{
            'name': 'alpha', 'repo': 'example-owner/alpha', 'project_owner': 'example-owner',
            'project_number': 1, 'directory': str(base / 'repositories' / 'alpha')}]}))
        MainReadinessTest.Harness.startup_error = None
        MainReadinessTest.Harness.worker_initialized = True
        MainReadinessTest.Harness.observed = []
        MainReadinessTest.Harness.recorded = []
        MainReadinessTest.Harness.checks_before_stop = 1
        MainReadinessTest.Harness.stop_event = None
        self.marker = MainReadinessTest.state / controller_activation.CONTROLLER_READY
        # main() owns the budget for one process; this harness runs it inside the test process.
        patches = [mock.patch.object(ctl.github_api, 'API', ctl.github_api.Budget()),
                   mock.patch.object(ctl, 'DEFAULT_STATE', MainReadinessTest.state),
                   mock.patch.object(ctl, 'INSTALL_ROOT', install),
                   mock.patch.object(controller_activation, 'INSTALL_ROOT_LOCK', install / 'lifecycle.lock'),
                   mock.patch.object(ctl.learning, 'Runtime', MainReadinessTest.FakeRuntime),
                   mock.patch.object(controller_worker, 'ProjectWorker', MainReadinessTest.FakeWorker),
                   mock.patch.object(ctl.threading, 'Event', NoWaitEvent),
                   # A fresh controller.db here would import the developer's OMO roles and restart the runtime unit (B1).
                   mock.patch.object(controller_config, 'omo_config_path', lambda: base / 'no-omo' / 'oh-my-opencode-slim.json'),
                   mock.patch.object(ctl, 'restart_managed_runtime', lambda: None),
                   mock.patch.object(sys, 'argv', ['autonomy-controller.py', '--config', str(config)])]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        old_umask = os.umask(0o077)
        self.addCleanup(os.umask, old_umask)
        saved = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
        self.addCleanup(lambda: [signal.signal(s, h) for s, h in saved.items()])

    def test_marker_is_published_in_the_loop_and_removed_on_shutdown(self):
        self.assertEqual(ctl.main(), 0)
        observed = MainReadinessTest.Harness.observed
        self.assertTrue(observed and observed[0] is not None, 'marker must exist during the loop')
        self.assertEqual(observed[0]['pid'], os.getpid())
        self.assertEqual(observed[0]['started'], controller_activation.process_start_ticks(os.getpid()))
        self.assertFalse(self.marker.exists(), 'shutdown must invalidate readiness')
        self.assertTrue(MainReadinessTest.Harness.recorded, 'a clean stop must record the runtime phase')
        self.assertEqual(MainReadinessTest.Harness.recorded[-1], ('stopped', None), 'a clean stop is recorded as stopped')

    def test_marker_is_published_once_per_process_not_rewritten_each_loop(self):
        MainReadinessTest.Harness.checks_before_stop = 3
        real = controller_activation.sync_controller_ready
        calls = []

        def counting(state_home, workers, config_sha256=None):
            published = real(state_home, workers, config_sha256)
            calls.append(published)
            return published
        with mock.patch.object(controller_activation, 'sync_controller_ready', side_effect=counting):
            self.assertEqual(ctl.main(), 0)
        self.assertEqual(len(MainReadinessTest.Harness.observed), 3)
        self.assertEqual(calls, [True], 'after publishing, the loop must stop calling the publisher')

    def test_uninitialized_worker_publishes_nothing(self):
        MainReadinessTest.Harness.worker_initialized = False
        MainReadinessTest.Harness.checks_before_stop = 2
        self.assertEqual(ctl.main(), 0)
        self.assertEqual(MainReadinessTest.Harness.observed, [None, None])

    def test_failed_engram_startup_publishes_nothing_and_removes_a_stale_marker(self):
        self.marker.write_text(json.dumps({'schema': 1, 'pid': 1, 'started': 1, 'at': 1}))
        MainReadinessTest.Harness.startup_error = RuntimeError('Engram startup/functional probe failed')
        self.assertEqual(ctl.main(), 70)
        self.assertFalse(MainReadinessTest.Harness.marker_at_startup, 'stale marker removed before Engram startup')
        self.assertFalse(self.marker.exists())
        self.assertEqual(MainReadinessTest.Harness.observed, [], 'the worker loop must not start')
        # The controller's failure path records the failed phase with the startup cause, even before controller.db activation.
        self.assertEqual(MainReadinessTest.Harness.recorded[-1][0], 'failed')
        self.assertIsInstance(MainReadinessTest.Harness.recorded[-1][1], RuntimeError)


    def test_candidate_storage_failure_exit_is_recorded_failed_not_stopped(self):
        """The candidate gate's `return 2` is a failed exit: it records failed, never a clean stop (B1)."""
        storage_error = ctl.storage.StorageError('controller.db cannot be opened')
        with mock.patch.object(ctl.storage, 'transition_pending', return_value=object()), \
                mock.patch.object(ctl, 'check_storage_readiness', side_effect=storage_error):
            self.assertEqual(ctl.main(), 2)
        self.assertEqual(MainReadinessTest.Harness.recorded, [('failed', storage_error)],
                         'exit 2 leaves a failed record with the cause, and no clean stop')

    def hold_controller_lock(self, mode):
        """Another process's hold on state/controller.lock: a separate open file description, so flock conflicts."""
        holder = (MainReadinessTest.state / 'controller.lock').open('a+')
        self.addCleanup(holder.close)
        fcntl.flock(holder.fileno(), mode | fcntl.LOCK_NB)
        return holder

    def test_momentary_shared_probe_of_the_controller_lock_does_not_stop_startup(self):
        """Issue #202: a brief LOCK_SH (lifecycle.controller_lock_held) is released during the first retry; startup proceeds."""
        holder = self.hold_controller_lock(fcntl.LOCK_SH)
        sleeps = []

        def release_on_first_retry(seconds):
            sleeps.append(seconds)
            holder.close()
        with mock.patch.object(ctl.time, 'sleep', side_effect=release_on_first_retry):
            self.assertEqual(ctl.main(), 0)
        self.assertEqual(sleeps, [ctl.CONTROLLER_LOCK_RETRY_SECONDS], 'one retry, then the lock was free')

    def test_a_genuinely_held_controller_lock_still_refuses_startup_after_bounded_retries(self):
        self.hold_controller_lock(fcntl.LOCK_EX)
        sleeps = []
        with mock.patch.object(ctl.time, 'sleep', side_effect=sleeps.append):
            with self.assertRaisesRegex(ctl.ControllerError, 'already running'):
                ctl.main()
        self.assertEqual(len(sleeps), ctl.CONTROLLER_LOCK_ATTEMPTS, 'retries are bounded, then startup fails closed')


class ProbeRequirementTest(unittest.TestCase):
    """lifecycle_service.healthy readiness: observed AND window elapsed; bounded; reasons are reported."""

    def run_healthy(self, ready, *, state=HEALTHY_STATE, seconds=3, ready_timeout=10, check=lambda: True):
        clock = FakeClock()
        reasons: list[str] = []
        with mock.patch.object(lifecycle_service, 'unit_state', side_effect=lambda: dict(state)):
            ok = lifecycle_service.healthy(check=check, seconds=seconds, sleep=clock.sleep, clock=clock, ready=ready,
                            ready_timeout=ready_timeout, reasons=reasons)
        return ok, reasons, clock

    def test_never_ready_fails_at_the_bound_with_a_readiness_reason(self):
        ok, reasons, clock = self.run_healthy(lambda pid: False)
        self.assertFalse(ok)
        self.assertEqual(clock.now, 10, 'the bound is max(seconds, ready_timeout)')
        self.assertIn('did not publish startup readiness', reasons[0])
        self.assertIn('within 10s', reasons[0])

    def test_readiness_observed_late_but_inside_the_bound_passes_after_the_window(self):
        clock = FakeClock()
        reasons: list[str] = []
        with mock.patch.object(lifecycle_service, 'unit_state', side_effect=lambda: dict(HEALTHY_STATE)):
            ok = lifecycle_service.healthy(check=lambda: True, seconds=3, sleep=clock.sleep, clock=clock,
                            ready=lambda pid: clock.now >= 5, ready_timeout=10, reasons=reasons)
        self.assertTrue(ok)
        self.assertEqual(clock.now, 5, 'passes once readiness is seen and the window has elapsed')
        self.assertEqual(reasons, [])

    def test_check_failure_reports_check_and_never_asks_for_readiness(self):
        asked = []
        ok, reasons, _ = self.run_healthy(lambda pid: asked.append(pid) or True, check=lambda: False)
        self.assertFalse(ok)
        self.assertEqual(reasons, ['--check failed'])
        self.assertEqual(asked, [])

    def test_inactive_first_poll_reports_not_running(self):
        ok, reasons, _ = self.run_healthy(lambda pid: True, state={**HEALTHY_STATE, 'ActiveState': 'activating',
                                                                   'SubState': 'auto-restart', 'MainPID': 0})
        self.assertFalse(ok)
        self.assertEqual(reasons, ['service not running after start'])

    def test_pid_change_with_readiness_observed_still_fails_with_its_reason(self):
        clock = FakeClock()
        polls = {'n': 0}

        def changing(**_):
            polls['n'] += 1
            return dict(HEALTHY_STATE, MainPID=HEALTHY_STATE['MainPID'] if polls['n'] == 1 else 9999)
        reasons: list[str] = []
        with mock.patch.object(lifecycle_service, 'unit_state', side_effect=lambda: changing()):
            ok = lifecycle_service.healthy(check=lambda: True, seconds=3, sleep=clock.sleep, clock=clock,
                            ready=lambda pid: True, reasons=reasons)
        self.assertFalse(ok)
        self.assertTrue(any('changed during the health window (MainPID/NRestarts)' in r for r in reasons), reasons)

    def test_marker_withdrawn_at_the_final_poll_fails_the_window(self):
        # Readiness was seen early; the controller's finally then removed ready.json while the unit stayed
        # active with the same MainPID. The window ends on the poll where the marker is gone: it must fail.
        clock = FakeClock()
        reasons: list[str] = []
        with mock.patch.object(lifecycle_service, 'unit_state', side_effect=lambda: dict(HEALTHY_STATE)):
            ok = lifecycle_service.healthy(check=lambda: True, seconds=3, sleep=clock.sleep, clock=clock,
                            ready=lambda pid: clock.now < 3, ready_timeout=10, reasons=reasons)
        self.assertFalse(ok)
        self.assertEqual(clock.now, 3)
        self.assertEqual(reasons, ['controller pid 4242 withdrew startup readiness during the health window'])

    def test_marker_withdrawn_mid_window_fails_with_the_withdrawal_reason(self):
        clock = FakeClock()
        reasons: list[str] = []
        with mock.patch.object(lifecycle_service, 'unit_state', side_effect=lambda: dict(HEALTHY_STATE)):
            ok = lifecycle_service.healthy(check=lambda: True, seconds=5, sleep=clock.sleep, clock=clock,
                            ready=lambda pid: clock.now < 1, ready_timeout=10, reasons=reasons)
        self.assertFalse(ok)
        self.assertEqual(reasons, ['controller pid 4242 withdrew startup readiness during the health window'])

    def test_a_ready_probe_that_raises_counts_as_not_ready(self):
        def broken(pid):
            raise RuntimeError('probe broke')
        ok, reasons, clock = self.run_healthy(broken)
        self.assertFalse(ok)
        self.assertEqual(clock.now, 10, 'a raising probe is simply never ready, so the bound applies')
        self.assertIn('did not publish startup readiness', reasons[0])


class UpdateReadinessTest(Base):
    """update/rollback with the fake service: stale, missing and inactive readiness, plus reasons in history."""

    def update(self, **kw):
        kw.setdefault('ready_timeout', 5)
        return super().update(**kw)

    def expect_stale_rollback(self, make):
        self.service.marker_for['v1.1.0'] = make
        with self.assertRaisesRegex(lc.LifecycleError, 'did not publish startup readiness'):
            self.update()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertEqual(self.history()[-1]['result'], 'rolled_back')
        self.assertIn('did not publish startup readiness', self.history()[-1]['reason'])

    def test_current_marker_is_accepted_and_bound_to_the_running_pid(self):
        self.assertIn('v1.0.0 -> v1.1.0', self.update())
        self.assertTrue(lifecycle_service.controller_ready(self.world.state_dir, self.service.pid))
        self.assertEqual(self.history()[-1]['result'], 'ok')

    def test_marker_from_a_previous_pid_is_stale(self):
        self.expect_stale_rollback(lambda pid: good_marker(pid - 1))

    def test_same_pid_with_other_start_ticks_is_stale(self):
        self.expect_stale_rollback(lambda pid: {**good_marker(pid), 'started': 1})

    def test_unknown_schema_marker_is_stale(self):
        self.expect_stale_rollback(lambda pid: {**good_marker(pid), 'schema': 2})

    def test_garbage_marker_is_stale(self):
        self.expect_stale_rollback('{not json')

    def test_deeply_nested_marker_is_stale_and_rolls_back_without_escaping(self):
        # A RecursionError from the probe must not skip abort_swap: the update rolls back with a reason.
        self.expect_stale_rollback('[' * 100000)

    def test_missing_readiness_times_out_and_rolls_back_with_a_reason(self):
        self.service.silent_tags.add('v1.1.0')
        with self.assertRaisesRegex(lc.LifecycleError, 'did not publish startup readiness.*within 5s.*restored and running'):
            self.update()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertTrue(self.service.active)
        self.assertEqual(self.history()[-1]['result'], 'rolled_back')
        self.assertIn('within 5s', self.history()[-1]['reason'])

    def test_rollback_without_readiness_restores_the_current_release(self):
        self.update()
        self.service.silent_tags.add('v1.0.0')
        with self.assertRaisesRegex(lc.LifecycleError, 'did not publish startup readiness.*current release was restored'):
            self.rollback(ready_timeout=5)
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertEqual(self.history()[-1]['result'], 'failed_restored')
        self.assertIn('did not publish startup readiness', self.history()[-1]['reason'])

    def test_readiness_does_not_mask_a_main_pid_change(self):
        original_stop = lifecycle_service.stop_service

        def moved(seconds):
            if ('start' in self.service.verbs and self.service.show_override is None
                    and self.service.installed_tag() == 'v1.1.0'):
                self.service.show_override = lambda s: {'ActiveState': 'active', 'SubState': 'running',
                                                        'MainPID': 9999, 'NRestarts': 0}

        def stop_and_clear(units=None):
            original_stop(units)
            self.service.show_override = None
        lifecycle_service.stop_service = stop_and_clear
        self.addCleanup(setattr, lifecycle_service, 'stop_service', original_stop)
        self.world.on_sleep = moved
        with self.assertRaisesRegex(lc.LifecycleError, 'changed during the health window'):
            self.update()
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_inactive_service_needs_no_readiness(self):
        self.service.active = False
        self.service.silent_tags.add('v1.1.0')
        self.assertIn('v1.0.0 -> v1.1.0', self.update())
        self.assertEqual(self.service.verbs, ['stop'], 'an inactive service is never started for readiness')

    def test_zero_enabled_projects_with_inactive_service_updates_without_readiness(self):
        # validate_config refuses zero enabled projects for a running controller; the service is disabled
        # in that state, so an update sees it inactive. The fixture config is {"projects": []}.
        self.assertEqual(self.world.install.joinpath('config.json').read_text(), '{"projects": []}\n')
        self.service.active = False
        self.service.silent_tags.add('v1.1.0')  # no readiness is ever published
        consulted = []
        real_ready = lifecycle_service.controller_ready

        def spy(state_dir, pid):
            consulted.append(pid)
            return real_ready(state_dir, pid)
        with mock.patch.object(lifecycle_service, 'controller_ready', side_effect=spy):
            self.assertIn('v1.0.0 -> v1.1.0', self.update())
        self.assertEqual(consulted, [], 'an inactive service must not consult the readiness path')
        self.assertEqual(self.service.verbs, ['stop'], 'an inactive service is never started')
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertEqual(self.history()[-1]['result'], 'ok')

    def test_stop_after_drain_invalidates_the_marker_before_restart(self):
        self.world.state_dir.mkdir(parents=True, exist_ok=True)
        (self.world.state_dir / lifecycle_service.CONTROLLER_READY).write_text(json.dumps(good_marker(1000)))
        seen = {}
        original_start = lifecycle_service.start_service

        def spy(units=None):
            seen['marker'] = (self.world.state_dir / lifecycle_service.CONTROLLER_READY).exists()
            return original_start(units)
        lifecycle_service.start_service = spy
        self.addCleanup(setattr, lifecycle_service, 'start_service', original_start)
        self.update()
        self.assertFalse(seen['marker'], 'a stopped controller must not leave readiness behind')


if __name__ == '__main__':
    unittest.main()
