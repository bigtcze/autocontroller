"""Issue #162: model-stall detection from OpenCode's native event stream (offline, fake clock, no OpenCode).

The monitor keeps timestamps and IDs only. These tests feed SSE lines directly through feed() with an injected clock,
plus one real subprocess that prints frames and exits, to prove the disconnect and reconnect rules.
"""
import importlib.util
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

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


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def http_provider(**settings):
    return {'id': 'openai', 'settings': settings}


class ThresholdTests(unittest.TestCase):
    def test_native_defaults_and_explicit_longer_timeouts(self):
        self.assertEqual(m.stall_threshold(http_provider()), ('http', 900))
        self.assertEqual(m.stall_threshold(http_provider(transport='websocket')), ('websocket', 1800))
        self.assertEqual(m.stall_threshold(http_provider(chunkTimeout=1_200_000)), ('http', 1200))
        self.assertEqual(m.stall_threshold(http_provider(transport='websocket', chunkTimeout=2_400_000)),
                         ('websocket', 2400))
        # A shorter explicit value never shortens the native default.
        self.assertEqual(m.stall_threshold(http_provider(headerTimeout=60_000)), ('http', 900))

    def test_tls_forces_http_only_when_truthy(self):
        self.assertEqual(m.stall_threshold(http_provider(transport='websocket', tls=True)), ('http', 900))
        self.assertEqual(m.stall_threshold(http_provider(transport='websocket', tls=False)), ('websocket', 1800))

    def test_disabled_or_unknown_settings_are_unclassifiable(self):
        for settings in ({'chunkTimeout': False}, {'headerTimeout': False}, {'transport': 'carrier-pigeon'},
                         {'tls': 'yes'}, {'chunkTimeout': 'soon'}, {'chunkTimeout': True}):
            with self.subTest(settings=settings):
                self.assertIsNone(m.stall_threshold(http_provider(**settings)))
        self.assertIsNone(m.stall_threshold({'id': 'openai', 'settings': 'bad'}))
        self.assertIsNone(m.stall_threshold(None))

    def test_disabled_whole_request_timeout_keeps_the_native_default(self):
        self.assertEqual(m.stall_threshold(http_provider(timeout=False)), ('http', 900))


class MonitorTests(unittest.TestCase):
    def monitor(self, clock=None):
        clock = clock or Clock()
        monitor = m.ModelStallMonitor(['unused'], cwd=Path('.'), env={}, clock=clock)
        self.addCleanup(monitor.close)
        monitor.feed(CONNECTED)
        return monitor, clock

    @staticmethod
    def threshold(provider_id):
        """Stands in for the worker's provider lookup: every test provider is a plain HTTP stream."""
        return m.stall_threshold(http_provider())

    def start_request(self, monitor, sid=SID, req=REQ, provider='openai'):
        monitor.feed(frame('session.step.started', sessionID=sid, assistantMessageID=req,
                           model={'providerID': provider, 'id': 'gpt'}))

    def test_http_request_is_not_stalled_before_15_minutes_and_is_after(self):
        monitor, clock = self.monitor()
        self.start_request(monitor)
        clock.now += 899
        self.assertIsNone(monitor.candidate({SID}, self.threshold))
        clock.now += 1
        found = monitor.candidate({SID}, self.threshold)
        self.assertEqual(found[:2], (SID, REQ))
        self.assertEqual(found[3], 'http')

    def test_websocket_request_uses_the_30_minute_threshold(self):
        monitor, clock = self.monitor()
        monitor.feed(CONNECTED)
        monitor.feed(frame('session.step.started', sessionID=SID, assistantMessageID=REQ,
                           model={'providerID': 'socket', 'id': 'gpt'}))
        ws = lambda p: m.stall_threshold(http_provider(transport='websocket'))
        clock.now += 1000
        self.assertIsNone(monitor.candidate({SID}, ws))
        clock.now += 800
        self.assertEqual(monitor.candidate({SID}, ws)[3], 'websocket')

    def test_progress_resets_the_inactivity_timer(self):
        monitor, clock = self.monitor()
        self.start_request(monitor)
        clock.now += 800
        monitor.feed(frame('session.text.delta', sessionID=SID, assistantMessageID=REQ))
        clock.now += 800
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
                clock.now += 3600
                self.assertIsNone(monitor.candidate({SID}, self.threshold))
        monitor, clock = self.monitor()
        self.start_request(monitor)
        monitor.feed(frame('session.retry.scheduled', sessionID=SID, attempt=1,
                           at=int((clock.now + 3000) * 1000)))
        clock.now += 2000
        self.assertIsNone(monitor.candidate({SID}, self.threshold), 'a scheduled retry is respected until its time')

    def test_a_finished_tool_no_longer_blocks(self):
        monitor, clock = self.monitor()
        self.start_request(monitor)
        monitor.feed(frame('session.tool.called', sessionID=SID, id='t1'))
        monitor.feed(frame('session.tool.success', sessionID=SID, id='t1'))
        clock.now += 1000
        self.assertIsNotNone(monitor.candidate({SID}, self.threshold))

    def test_child_progress_keeps_the_parent_silence_from_counting(self):
        monitor, clock = self.monitor()
        self.start_request(monitor)
        clock.now += 1000
        self.start_request(monitor, sid=CHILD, req='msg-child')
        monitor.feed(frame('session.step.ended', sessionID=CHILD, assistantMessageID='msg-child'))
        # The parent is silent for 1000 s but its descendant made progress just now: the parent's request is not stalled.
        self.assertIsNone(monitor.candidate({SID, CHILD}, self.threshold))
        clock.now += 900
        self.assertIsNotNone(monitor.candidate({SID, CHILD}, self.threshold))

    def test_disconnect_clears_state_and_reconnect_never_counts_old_silence(self):
        monitor, clock = self.monitor()
        self.start_request(monitor)
        clock.now += 5000
        monitor.feed('data: {not json\n')
        self.assertFalse(monitor.connected)
        self.assertIsNone(monitor.candidate({SID}, self.threshold))
        monitor.feed(CONNECTED)
        self.assertIsNone(monitor.candidate({SID}, self.threshold), 'the old request is never counted after reconnect')

    def test_a_foreign_session_is_ignored(self):
        monitor, clock = self.monitor()
        self.start_request(monitor, sid='ses-other')
        clock.now += 5000
        self.assertIsNone(monitor.candidate({SID}, self.threshold))

    def test_unclassifiable_owned_request_blocks_any_candidate(self):
        monitor, clock = self.monitor()
        self.start_request(monitor, provider='mystery')
        self.start_request(monitor, sid=CHILD, req='msg-2')
        clock.now += 5000
        self.assertIsNone(monitor.candidate({SID, CHILD},
                                            lambda p: None if p == 'mystery' else self.threshold(None)))


class ReaderTests(unittest.TestCase):
    def test_real_process_connects_then_disconnects_at_eof(self):
        with tempfile.NamedTemporaryFile('w', suffix='.py', delete=False) as script:
            script.write('import sys\n'
                         'sys.stdout.write(%r)\n' % (CONNECTED + ': heartbeat\n'))
            script.write('sys.stdout.flush()\n')
            path = script.name
        self.addCleanup(Path(path).unlink, missing_ok=True)
        monitor = m.ModelStallMonitor([sys.executable, path], cwd=Path('.'), env={}, clock=Clock())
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
