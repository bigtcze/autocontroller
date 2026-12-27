"""Issue #162: model-stall detection from OpenCode's native event stream (offline, fake clock, no OpenCode).

The monitor keeps timestamps and IDs only. These tests feed SSE lines directly through feed() with an injected clock,
plus one real subprocess that prints frames and exits, to prove the disconnect and reconnect rules.
"""
import importlib.util
import json
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import controller_stall  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('stall_controller', str(ROOT / 'autonomy-controller.py'))
m = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)

SID = 'ses-root'
CHILD = 'ses-child'
REQ = 'msg-1'


def frame(kind, **data):
    return 'data: ' + json.dumps({'id': 'evt', 'type': kind, 'data': data}) + '\n'


CONNECTED = 'data: ' + json.dumps({'type': 'server.connected', 'data': {}}) + '\n'
HEARTBEAT = ': heartbeat\n'


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def wait(monitor, clock, seconds):
    """Advance time the way a live stream does: a heartbeat every 15 s, so the stream is never silent for long."""
    while seconds > 0:
        step = min(15, seconds)
        clock.now += step
        seconds -= step
        monitor.feed(HEARTBEAT)


def http_provider(**settings):
    return {'id': 'openai', 'settings': settings}


class ThresholdTests(unittest.TestCase):
    def test_native_defaults_and_explicit_longer_timeouts(self):
        # Every threshold carries one controller poll of grace (60 s), so OpenCode's own timeout lands first.
        self.assertEqual(controller_stall.stall_threshold(http_provider()), ('http', 960))
        self.assertEqual(controller_stall.stall_threshold(http_provider(transport='websocket')), ('websocket', 1860))
        self.assertEqual(controller_stall.stall_threshold(http_provider(chunkTimeout=1_200_000)), ('http', 1260))
        self.assertEqual(controller_stall.stall_threshold(http_provider(transport='websocket', chunkTimeout=2_400_000)),
                         ('websocket', 2460))
        # A shorter explicit value never shortens the native default.
        self.assertEqual(controller_stall.stall_threshold(http_provider(headerTimeout=60_000)), ('http', 960))

    def test_absent_settings_is_the_http_default_and_a_non_dict_is_unclassifiable(self):
        self.assertEqual(controller_stall.stall_threshold({'id': 'x'}), ('http', 960))
        self.assertIsNone(controller_stall.stall_threshold({'id': 'x', 'settings': 'bad'}))
        self.assertIsNone(controller_stall.stall_threshold({'id': 'x', 'settings': None}))

    def test_tls_forces_http_only_when_truthy(self):
        self.assertEqual(controller_stall.stall_threshold(http_provider(transport='websocket', tls=True)), ('http', 960))
        self.assertEqual(controller_stall.stall_threshold(http_provider(transport='websocket', tls=False)), ('websocket', 1860))

    def test_tls_object_with_cert_and_key_is_http_and_anything_else_is_unclassifiable(self):
        tls = {'cert': 'c.pem', 'key': 'k.pem'}
        self.assertEqual(controller_stall.stall_threshold(http_provider(transport='websocket', tls=tls)), ('http', 960))
        for bad in ({'cert': 'c.pem'}, {'cert': '', 'key': 'k.pem'}, {'cert': 1, 'key': 'k'}, 'yes', 0):
            with self.subTest(tls=bad):
                self.assertIsNone(controller_stall.stall_threshold(http_provider(tls=bad)))

    def test_disabled_or_unknown_settings_are_unclassifiable(self):
        for settings in ({'chunkTimeout': False}, {'headerTimeout': False}, {'transport': 'carrier-pigeon'},
                         {'tls': 'yes'}, {'chunkTimeout': 'soon'}, {'chunkTimeout': True}):
            with self.subTest(settings=settings):
                self.assertIsNone(controller_stall.stall_threshold(http_provider(**settings)))
        self.assertIsNone(controller_stall.stall_threshold({'id': 'openai', 'settings': 'bad'}))
        self.assertIsNone(controller_stall.stall_threshold(None))

    def test_disabled_whole_request_timeout_keeps_the_native_default(self):
        self.assertEqual(controller_stall.stall_threshold(http_provider(timeout=False)), ('http', 960))


class MonitorTests(unittest.TestCase):
    def monitor(self, clock=None):
        clock = clock or Clock()
        monitor = controller_stall.ModelStallMonitor(['unused'], cwd=Path('.'), env={}, clock=clock)
        self.addCleanup(monitor.close)
        monitor.feed(CONNECTED)
        return monitor, clock

    @staticmethod
    def threshold(provider_id):
        """Stands in for the worker's provider lookup: every test provider is a plain HTTP stream."""
        return controller_stall.stall_threshold(http_provider())

    def start_request(self, monitor, sid=SID, req=REQ, provider='openai'):
        monitor.feed(frame('session.step.started', sessionID=sid, assistantMessageID=req,
                           model={'providerID': provider, 'id': 'gpt'}))

    def test_http_request_is_not_stalled_before_15_minutes_and_is_after(self):
        monitor, clock = self.monitor()
        self.start_request(monitor)
        wait(monitor, clock, 959)
        self.assertIsNone(monitor.candidate({SID}, self.threshold))
        wait(monitor, clock, 1)
        found = monitor.candidate({SID}, self.threshold)
        self.assertEqual(found[:2], (SID, REQ))
        self.assertEqual(found[3], 'http')

    def test_websocket_request_uses_the_30_minute_threshold(self):
        monitor, clock = self.monitor()
        monitor.feed(CONNECTED)
        monitor.feed(frame('session.step.started', sessionID=SID, assistantMessageID=REQ,
                           model={'providerID': 'socket', 'id': 'gpt'}))
        ws = lambda p: controller_stall.stall_threshold(http_provider(transport='websocket'))
        wait(monitor, clock, 1859)
        self.assertIsNone(monitor.candidate({SID}, ws))
        wait(monitor, clock, 1)
        self.assertEqual(monitor.candidate({SID}, ws)[3], 'websocket')

    def test_progress_resets_the_inactivity_timer(self):
        monitor, clock = self.monitor()
        self.start_request(monitor)
        wait(monitor, clock, 900)
        monitor.feed(frame('session.text.delta', sessionID=SID, assistantMessageID=REQ))
        wait(monitor, clock, 900)
        self.assertIsNone(monitor.candidate({SID}, self.threshold))

    def test_running_tool_shell_compaction_and_future_retry_never_stall(self):
        cases = {
            'tool': [frame('session.tool.called', sessionID=SID, id='t1')],
            'shell': [frame('session.shell.started', sessionID=SID)],
            'compaction': [frame('session.compaction.started', sessionID=SID)],
        }
        for name, extra in cases.items():
            with self.subTest(name=name):
                monitor, clock = self.monitor()
                self.start_request(monitor)
                for line in extra:
                    monitor.feed(line)
                wait(monitor, clock, 3600)
                self.assertIsNone(monitor.candidate({SID}, self.threshold))
        monitor, clock = self.monitor()
        self.start_request(monitor)
        # data.at is epoch milliseconds (wall clock), so the retry is 3000 s ahead of the real clock now.
        monitor.feed(frame('session.retry.scheduled', sessionID=SID, attempt=1,
                           at=int((time.time() + 3000) * 1000)))
        wait(monitor, clock, 2000)
        self.assertIsNone(monitor.candidate({SID}, self.threshold), 'a scheduled retry is respected until its time')

    def test_a_finished_tool_no_longer_blocks(self):
        monitor, clock = self.monitor()
        self.start_request(monitor)
        monitor.feed(frame('session.tool.called', sessionID=SID, id='t1'))
        monitor.feed(frame('session.tool.success', sessionID=SID, id='t1'))
        wait(monitor, clock, 1000)
        self.assertIsNotNone(monitor.candidate({SID}, self.threshold))

    def test_child_progress_keeps_the_parent_silence_from_counting(self):
        monitor, clock = self.monitor()
        self.start_request(monitor)
        wait(monitor, clock, 1000)
        self.start_request(monitor, sid=CHILD, req='msg-child')
        monitor.feed(frame('session.step.ended', sessionID=CHILD, assistantMessageID='msg-child'))
        # The parent is silent for 1000 s but its descendant made progress just now: the parent's request is not stalled.
        self.assertIsNone(monitor.candidate({SID, CHILD}, self.threshold))
        wait(monitor, clock, 960)
        self.assertIsNotNone(monitor.candidate({SID, CHILD}, self.threshold))

    def test_silent_stream_is_not_a_candidate_even_past_the_threshold(self):
        monitor, clock = self.monitor()
        self.start_request(monitor)
        clock.now += 5000  # no line at all for 5000 s: a wedged stream, not evidence of a stalled model
        self.assertIsNone(monitor.candidate({SID}, self.threshold))

    def test_disconnect_clears_state_and_reconnect_never_counts_old_silence(self):
        monitor, clock = self.monitor()
        self.start_request(monitor)
        wait(monitor, clock, 5000)
        monitor.feed('data: {not json\n')
        self.assertFalse(monitor.connected)
        self.assertIsNone(monitor.candidate({SID}, self.threshold))
        monitor.feed(CONNECTED)
        self.assertIsNone(monitor.candidate({SID}, self.threshold), 'the old request is never counted after reconnect')

    def test_reconnect_never_sees_pre_baseline_work_and_the_snapshot_is_the_guard(self):
        # After a reconnect the monitor has no record of a tool that started earlier. The monitor alone therefore
        # reports the request as stalled; the wrapper's busy flag (B1) is what must block recovery.
        monitor, clock = self.monitor()
        monitor.feed(frame('session.step.started', sessionID=SID, assistantMessageID=REQ,
                           model={'providerID': 'openai', 'id': 'gpt'}))
        wait(monitor, clock, 960)
        self.assertIsNotNone(monitor.candidate({SID}, self.threshold))
        monitor.feed('data: {not json\n')  # a disconnect: the old observation is dropped
        monitor.feed(CONNECTED)  # reconnect: no history, so nothing is stalled until fresh silence is observed
        self.assertIsNone(monitor.candidate({SID}, self.threshold))
        self.assertEqual(monitor.stale_sessions(), set(), 'no stale open request after reconnect')

    def test_a_foreign_session_is_ignored(self):
        monitor, clock = self.monitor()
        self.start_request(monitor, sid='ses-other')
        wait(monitor, clock, 5000)
        self.assertIsNone(monitor.candidate({SID}, self.threshold))

    def test_unclassifiable_owned_request_blocks_any_candidate(self):
        monitor, clock = self.monitor()
        self.start_request(monitor, provider='mystery')
        self.start_request(monitor, sid=CHILD, req='msg-2')
        clock.now += 5000
        self.assertIsNone(monitor.candidate({SID, CHILD},
                                            lambda p: None if p == 'mystery' else self.threshold(None)))


class ReaderTests(unittest.TestCase):
    def test_a_failed_restart_still_stops_the_silent_process_it_replaces(self):
        # Round-3 should-fix: the replaced process group must be stopped even when the replacement Popen raises. The
        # first process is real and running; the second ensure() after a silent interval fails to start.
        clock = Clock()
        monitor = controller_stall.ModelStallMonitor([sys.executable, '-c', 'import time; time.sleep(60)'],
                                      cwd=Path('.'), env={}, clock=clock)
        self.addCleanup(monitor.close)
        monitor.ensure()
        first = monitor.proc
        self.assertIsNone(first.poll(), 'the first stream is running')
        clock.now += controller_stall.STALL_SILENCE_SECONDS + 1

        def failing_popen(*args, **kwargs):
            raise OSError('simulated spawn failure')

        with unittest.mock.patch.object(m.subprocess, 'Popen', side_effect=failing_popen):
            with self.assertRaises(OSError):
                monitor.ensure()
        try:
            first.wait(timeout=2)
            stopped = True
        except subprocess.TimeoutExpired:
            stopped = False
        finally:
            if first.poll() is None:  # never leak the simulated orphan, whatever the outcome
                first.kill()
                first.wait()
        self.assertTrue(stopped, 'the replaced process was stopped despite the spawn failure (it was orphaned)')
        self.assertTrue(monitor.broken, 'the observation is broken until a new stream starts')
        self.assertFalse(monitor.connected)

    def test_a_live_but_silent_stream_is_restarted_with_a_new_baseline(self):
        # S-b: the process is alive but has sent nothing for longer than the silence limit, so it may be wedged. The
        # next ensure() replaces it (a new generation, a new baseline); a fresh, non-silent process is kept.
        clock = Clock()
        monitor = controller_stall.ModelStallMonitor([sys.executable, '-c', 'import time; time.sleep(60)'],
                                      cwd=Path('.'), env={}, clock=clock)
        self.addCleanup(monitor.close)
        monitor.ensure()
        first = monitor.proc
        self.assertEqual(monitor.generation, 1)
        monitor.ensure()  # not silent yet: kept
        self.assertIs(monitor.proc, first)
        self.assertEqual(monitor.generation, 1)
        clock.now += controller_stall.STALL_SILENCE_SECONDS + 1  # silent beyond the limit while the process still runs
        monitor.ensure()
        self.assertIsNot(monitor.proc, first, 'a silent live stream is replaced')
        self.assertEqual(monitor.generation, 2)
        self.assertIsNotNone(first.wait(timeout=10), 'the replaced process is gone')

    def test_unexpected_error_in_feed_breaks_a_live_stream_instead_of_freezing_it(self):
        # An unhashable tool id raises TypeError inside feed(). The process stays alive (no EOF), so only the reader's
        # own failure handling can clear the "connected" state. Before S1 it could not.
        bad = (CONNECTED + 'data: ' + json.dumps({'type': 'session.step.started', 'data': {
            'sessionID': 'ses-root', 'assistantMessageID': 'msg-1',
            'model': {'providerID': 'openai', 'id': 'gpt'}}}) + '\n'
            + 'data: ' + json.dumps({'type': 'session.tool.called', 'data': {'sessionID': 'ses-root', 'id': ['x']}})
            + '\n')
        with tempfile.NamedTemporaryFile('w', suffix='.py', delete=False) as script:
            script.write('import sys, time\n'
                         'sys.stdout.write(%r)\n' % bad)
            script.write('sys.stdout.flush()\n'
                         'time.sleep(60)\n')
            path = script.name
        self.addCleanup(Path(path).unlink, missing_ok=True)
        monitor = controller_stall.ModelStallMonitor([sys.executable, path], cwd=Path('.'), env={}, clock=Clock())
        self.addCleanup(monitor.close)
        monitor.ensure()
        for _ in range(200):
            if monitor.broken:
                break
            time.sleep(0.02)
        self.assertTrue(monitor.broken, 'an unexpected reader error ends the observation')
        self.assertFalse(monitor.connected)
        self.assertEqual(monitor.sessions, {})

    def test_real_process_connects_then_disconnects_at_eof(self):
        with tempfile.NamedTemporaryFile('w', suffix='.py', delete=False) as script:
            script.write('import sys\n'
                         'sys.stdout.write(%r)\n' % (CONNECTED + ': heartbeat\n'))
            script.write('sys.stdout.flush()\n')
            path = script.name
        self.addCleanup(Path(path).unlink, missing_ok=True)
        monitor = controller_stall.ModelStallMonitor([sys.executable, path], cwd=Path('.'), env={}, clock=Clock())
        self.addCleanup(monitor.close)
        monitor.ensure()
        for _ in range(200):
            if monitor.broken:
                break
            time.sleep(0.02)
        self.assertTrue(monitor.broken, 'EOF of the stream ends the observation')
        self.assertFalse(monitor.connected)
        self.assertEqual(monitor.sessions, {})


if __name__ == '__main__':
    unittest.main()
