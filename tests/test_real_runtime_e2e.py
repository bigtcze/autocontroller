"""Real OpenCode E2E suite (issue #117): the pinned OpenCode driven through the production launcher.

The real, unmodified OpenCode from runtime.lock.json runs under `managed_runtime.py runtime serve`, is
driven by `managed_runtime.py run/api` and by the real safe wrapper, and calls a deterministic local
OpenAI-compatible fixture (the only simulated part). Needs the installed pinned packages and fails without
them (the failure message names the fetch/install commands).
"""
import base64
import json
import os
import subprocess
import sys
import threading
import time
import unittest
import urllib.request

import real_runtime as rr
from llm_fixture import QUOTA_BODY
import ai_quota

LOCK = rr.mr.load_lock(rr.ROOT)
OPENCODE_VERSION = LOCK['components']['opencode']['version']
OPENCODE_SHA = LOCK['components']['opencode']['binary_sha256']


class _Base(unittest.TestCase):
    def setUp(self):
        rr.require_real_runtime(self)
        self.rt = rr.RealRuntime(self)


class StartupShutdownTests(_Base):
    def test_a_startup_shutdown_and_exact_artifact(self):
        verify = self.rt.launcher('runtime', 'verify')
        self.assertEqual(verify.returncode, 0, verify.stderr)
        self.assertIn('verified: opencode, engram', verify.stdout)

        info = self.rt.start()
        self.assertEqual(info['version'], OPENCODE_VERSION)
        self.assertEqual(info['binary_sha256'], OPENCODE_SHA)
        api_info = self.rt.api_json('GET', '/api/info')
        self.assertEqual(api_info['version'], OPENCODE_VERSION)

        installed = rr.mr.binary('opencode', rr.ROOT)
        self.assertEqual(rr.mr._sha256_file(installed), OPENCODE_SHA)

        pid = info['pid']
        code = self.rt.stop()
        self.assertEqual(code, 0, 'launcher exits 0 after SIGTERM')
        self.assertFalse((self.rt.state / 'server.json').exists(), 'server.json removed on shutdown')
        after = self.rt.launcher('api', 'GET', '/api/info')
        self.assertEqual(after.returncode, 69, after.stderr)
        self.assertFalse(_alive(pid), 'no OpenCode server process left')
        self.assertFalse((self.rt.state / 'service.json').exists())
        self.assertFalse(list(self.rt.home.rglob('service.json')), 'no auto-spawned service in personal HOME')


class IsolationTests(_Base):
    def test_b_instructions_reach_model_and_personal_home_is_untouched(self):
        self.rt.start()
        before = self.rt.personal_home_snapshot()
        self.rt.fixture.script({'text': 'DONE'})
        result, _events = self.rt.run_json('summarise the project')
        self.assertEqual(result.returncode, 0, result.stderr)

        agent = self.rt.fixture.agent_requests()
        self.assertEqual(len(agent), 1)
        sent = json.dumps(agent[0]['body'])
        self.assertIn('PROJECT-MARKER-AGENTS', sent, 'project AGENTS.md reaches the model')
        for marker in rr.POISON_MARKERS:
            self.assertNotIn(marker, sent, f'personal config {marker} must not reach the model')
        self.assertEqual(self.rt.personal_home_snapshot(), before, 'personal HOME is byte-identical')
        self.rt.assert_fixture_paths_only(self)


def _data(rt, path):
    """The `data` of an OpenCode API envelope fetched through the launcher."""
    return rt.api_json('GET', path)['data']


def _session_id(events):
    return next(e['sessionID'] for e in events if 'sessionID' in e)


def _seed_owned_task(rt):
    """The controller creates the owned task before a guarded cycle; the wrapper's marker needs it."""
    import controller_db as cdb
    import storage
    cdb.register_project(rt.state, 'alpha', 'example-owner/alpha', rt.repo)
    store = storage.Store(rt.state / storage.DB_NAME)
    try:
        with store.write() as tx:
            tx.save_checkpoint('alpha', {'kind': 'issue', 'number': 1, 'url': '', 'phase': 'code'})
    finally:
        store.close()


class GuardedCycleTests(_Base):
    def test_c_guarded_cycle_through_the_real_safe_wrapper(self):
        self.rt.start()
        _seed_owned_task(self.rt)
        self.rt.fixture.script(
            {'tool': 'shell', 'args': {'command': 'echo guarded > guarded.txt && git add guarded.txt '
                                                  '&& git commit -qm guarded-cycle && echo ok'}},
            {'text': 'DONE'})
        result = self.rt.wrapper(title='T', prompt='write and commit a file')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        repo = self.rt.repo
        self.assertEqual((repo / 'guarded.txt').read_text(encoding='utf-8'), 'guarded\n')
        self.assertEqual(rr.git(['log', '-1', '--format=%s'], repo).stdout.strip(), 'guarded-cycle')

        mine = [s for s in _data(self.rt, '/api/session') if s['title'].startswith('T [guard:')]
        self.assertEqual(len(mine), 1, 'exactly one guarded root session')
        self.assertRegex(mine[0]['title'], r'^T \[guard:\d+-\d+\]$')
        self.assertEqual(mine[0]['outcome'], 'succeeded')

        import controller_db as cdb
        marker = cdb.read_marker(self.rt.state, 'alpha')
        self.assertIsNotNone(marker, 'the wrapper leaves the settled marker for the controller to release')
        self.assertEqual(marker['status'], 'settled')
        self.assertEqual(marker['session_id'], mine[0]['id'])
        self.assertTrue(str(marker['settled_message']).startswith('msg_'))
        self.assertIsNotNone(marker.get('settled_at'))
        self.rt.assert_fixture_paths_only(self)


class ResumeTests(_Base):
    def test_d_second_run_resumes_the_same_session(self):
        self.rt.start()
        self.rt.fixture.script({'text': 'FIRST-REPLY'}, {'text': 'SECOND-REPLY'})
        first, events = self.rt.run_json('first turn prompt', title='D')
        self.assertEqual(first.returncode, 0, first.stderr)
        sid = _session_id(events)

        second, _ = self.rt.run_json('second turn prompt', title='D', session=sid)
        self.assertEqual(second.returncode, 0, second.stderr)

        messages = json.dumps(self.rt.api_json('GET', f'/api/session/{sid}/message'))
        self.assertIn('first turn prompt', messages)
        self.assertIn('second turn prompt', messages)
        self.assertEqual([s['id'] for s in _data(self.rt, '/api/session') if s['title'] == 'D'], [sid])

        agent = self.rt.fixture.agent_requests()
        self.assertEqual(len(agent), 2)
        self.assertIn('first turn prompt', json.dumps(agent[1]['body']['messages']),
                      'second agent request carries the first turn history')


class ToolTests(_Base):
    def test_e_grep_read_write_edit_on_disk_and_in_tool_results(self):
        self.rt.start()
        repo = self.rt.repo
        (repo / 'needle.txt').write_text('alpha\nNEEDLE-117 marker\nomega\n', encoding='utf-8')
        self.rt.fixture.script(
            {'tool': 'grep', 'args': {'pattern': 'NEEDLE-117', 'path': str(repo)}},
            {'tool': 'read', 'args': {'path': str(repo / 'needle.txt')}},
            # The real runtime's `write` schema requires `path` (+ `content`); `filePath` is rejected.
            {'tool': 'write', 'args': {'path': str(repo / 'made.txt'), 'content': 'written-117\n'}},
            {'tool': 'edit', 'args': {'path': str(repo / 'needle.txt'), 'oldString': 'NEEDLE-117 marker',
                                      'newString': 'EDITED-117 marker'}},
            {'text': 'DONE'})
        result, _ = self.rt.run_json('use the tools', title='E')
        self.assertEqual(result.returncode, 0, result.stderr)

        self.assertEqual((repo / 'made.txt').read_text(encoding='utf-8'), 'written-117\n')
        self.assertEqual((repo / 'needle.txt').read_text(encoding='utf-8'), 'alpha\nEDITED-117 marker\nomega\n')

        # Each agent request carries the whole history, so the last one holds every tool result exactly once.
        last = self.rt.fixture.agent_requests()[-1]
        results = [m.get('content') for m in last['body']['messages'] if m.get('role') == 'tool']
        self.assertEqual(len(results), 4, results)
        self.assertIn('needle.txt', results[0])
        self.assertIn('NEEDLE-117 marker', results[1])
        self.assertIn('Created file successfully', results[2])
        self.assertFalse(any('"error"' in str(r) for r in results), results)
        self.rt.assert_fixture_paths_only(self)


class EventTests(_Base):
    def test_f_sse_orders_the_session_lifecycle(self):
        info = self.rt.start()
        seen = []
        connected = threading.Event()
        password = self.rt.secret()

        def subscribe():
            token = base64.b64encode(f'opencode:{password}'.encode('utf-8')).decode('ascii')
            request = urllib.request.Request(info['url'] + '/api/event', headers={'Authorization': f'Basic {token}'})
            with urllib.request.urlopen(request, timeout=rr.TIMEOUT) as response:
                for raw in response:
                    line = raw.decode('utf-8', errors='replace').strip()
                    if line.startswith('data:'):
                        seen.append(line[5:].strip())
                        if '"server.connected"' in line:
                            connected.set()

        thread = threading.Thread(target=subscribe, daemon=True)
        thread.start()
        self.assertTrue(connected.wait(rr.TIMEOUT), 'SSE subscription is live before the run')
        self.rt.fixture.script({'tool': 'shell', 'args': {'command': 'echo sse'}}, {'text': 'DONE'})
        result, events = self.rt.run_json('events run', title='F')
        self.assertEqual(result.returncode, 0, result.stderr)
        sid = _session_id(events)

        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not any(
                'session.execution.succeeded' in s and sid in s for s in seen):
            time.sleep(0.2)
        ours = [s for s in seen if sid in s]
        types = [json.loads(s).get('type') for s in ours]
        for name in ('session.execution.started', 'session.tool.success', 'session.execution.succeeded'):
            self.assertIn(name, types, f'{name} observed for the session')
        order = [types.index(n) for n in ('session.execution.started', 'session.tool.success',
                                          'session.execution.succeeded')]
        self.assertEqual(order, sorted(order), f'lifecycle events out of order: {types}')


class InterruptTests(_Base):
    def test_g_interrupt_a_held_session_through_the_launcher(self):
        self.rt.start()
        self.rt.fixture.script({'hold': True, 'text': 'working'})
        proc = subprocess.Popen([sys.executable, str(rr.LAUNCHER), 'run', '--format', 'json', '--title', 'G',
                                 'long task'], cwd=str(self.rt.repo), env=self.rt.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertTrue(self.rt.fixture.held.wait(rr.TIMEOUT), 'fixture holds the first agent response')
            active = _data(self.rt, '/api/session/active')
            self.assertEqual(len(active), 1, f'exactly one session active while held: {active}')
            sid = next(iter(active))
            interrupt = self.rt.api('POST', f'/api/session/{sid}/interrupt')
            self.assertEqual(interrupt.returncode, 0, interrupt.stderr)
            self.assertEqual(json.loads(interrupt.stdout), {'interrupted': True})
            stdout, stderr = proc.communicate(timeout=rr.TIMEOUT)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
            self.rt.fixture.release()
        self.assertNotEqual(proc.returncode, 0, stdout + stderr)
        errors = [json.loads(line) for line in stdout.splitlines() if line.startswith('{') and '"error"' in line]
        self.assertEqual(errors[-1]['error']['type'], 'aborted', errors)
        self.assertEqual(_data(self.rt, f'/api/session/{sid}')['outcome'], 'interrupted')
        self.assertEqual(_data(self.rt, '/api/session/active'), {})


class ProviderErrorTests(_Base):
    def test_h_quota_error_is_typed_and_not_retried(self):
        self.rt.start()
        self.rt.fixture.script({'error': 429, 'body': QUOTA_BODY})
        result, events = self.rt.run_json('quota prompt', title='H')
        self.assertNotEqual(result.returncode, 0)
        errors = [e for e in events if e.get('type') == 'error']
        self.assertTrue(errors, result.stdout)
        self.assertIn(errors[-1]['error']['type'], ai_quota.QUOTA_ERROR_TYPES)

    def test_h_bad_request_fails_fast_with_one_agent_request(self):
        self.rt.start()
        self.rt.fixture.script({'error': 400, 'body': {'error': {'message': 'bad request'}}})
        result, events = self.rt.run_json('bad prompt', title='HB')
        self.assertNotEqual(result.returncode, 0)
        errors = [e for e in events if e.get('type') == 'error']
        self.assertEqual(errors[-1]['error']['type'], 'provider.invalid-request')
        self.assertEqual(len(self.rt.fixture.agent_requests()), 1, 'no retry storm for a 400')


class ServerEnvironmentTests(_Base):
    """Provider and cloud credentials reach neither the server process nor tool commands; other variables reach tools."""

    POISON = {'OPENAI_API_KEY': 'poison-openai-117', 'ANTHROPIC_API_KEY': 'poison-anthropic-117'}

    def test_credentials_reach_neither_server_nor_tools_and_other_variables_reach_tools(self):
        self.rt.env.update(self.POISON)
        self.rt.env['AUTOCONTROLLER_TEST_TOOL_MARKER'] = 'ok'
        info = self.rt.start()
        with open(f'/proc/{info["pid"]}/environ', 'rb') as handle:
            server_env = handle.read().split(b'\0')
        for name, value in self.POISON.items():
            self.assertFalse(any(e.startswith(f'{name}='.encode()) for e in server_env), f'{name} in server env')
            self.assertFalse(any(value.encode() in e for e in server_env), f'{value} in server env')

        tool_env = (self.rt.state / 'tool-env').read_text(encoding='utf-8')
        for name, value in self.POISON.items():
            self.assertNotIn(name, tool_env, f'{name} must not be written to tool-env')
            self.assertNotIn(value, tool_env, f'{value} must not be written to tool-env')

        self.rt.fixture.script(
            {'tool': 'shell', 'args': {'command': 'printf "%s|%s|%s\\n" "${OPENAI_API_KEY-unset}" '
                                                  '"${ANTHROPIC_API_KEY-unset}" "${AUTOCONTROLLER_TEST_TOOL_MARKER-unset}"'
                                                  ' > seen-env.txt'}},
            {'text': 'DONE'})
        result, _ = self.rt.run_json('check tool env', title='server-env')
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = (self.rt.repo / 'seen-env.txt').read_text(encoding='utf-8').strip()
        self.assertEqual(seen, 'unset|unset|ok', 'credentials are absent from tool commands; markers are not')


class DefaultStateTests(unittest.TestCase):
    """Serve WITHOUT AUTOCONTROLLER_RUNTIME_STATE in the caller env (default <root>/state/runtime) still
    gives tool commands the caller's HOME and non-credential variables."""

    def setUp(self):
        rr.require_real_runtime(self)
        self.rt = rr.RealRuntime(self, default_state=True)

    def test_tool_command_sees_caller_home_and_a_non_credential_marker_on_the_default_state_path(self):
        self.rt.env['SSH_AUTH_SOCK'] = '/run/k1/ssh-agent.sock'
        self.rt.env['AUTOCONTROLLER_TEST_TOOL_MARKER'] = 'ok'
        self.rt.env['OPENAI_API_KEY'] = 'poison-openai-k1'
        self.rt.start()
        self.assertNotIn('AUTOCONTROLLER_RUNTIME_STATE', self.rt.env)
        self.assertTrue((self.rt.state / 'tool-env').is_file())
        self.rt.fixture.script(
            {'tool': 'shell', 'args': {'command': 'printf "%s|%s|%s|%s\\n" "$HOME" "${SSH_AUTH_SOCK-unset}" '
                                                  '"${AUTOCONTROLLER_TEST_TOOL_MARKER-unset}" '
                                                  '"${OPENAI_API_KEY-unset}" > seen-k1.txt'}},
            {'text': 'DONE'})
        result, _ = self.rt.run_json('check default state tool env', title='default-state')
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = (self.rt.repo / 'seen-k1.txt').read_text(encoding='utf-8').strip()
        self.assertEqual(seen, f'{self.rt.home}|/run/k1/ssh-agent.sock|ok|unset')


class ProjectPluginTests(_Base):
    """Project plugins are refused by the launcher's run preflight; the server API still loads them (#118)."""

    def _poisoned_repo(self, npm_declaration=True):
        # The marker path is baked into the plugin source: the server env is an allow-list, so an env var
        # would not reach the plugin and a missing marker would pass for the wrong reason.
        marker = self.rt.base / 'plugin-marker.txt'
        plugin = f'import fs from "fs";\nfs.writeFileSync({json.dumps(str(marker))}, "loaded");\nexport default {{}};\n'
        if npm_declaration:
            (self.rt.repo / 'opencode.json').write_text(
                '{"plugin": ["poison-npm-plugin-xyz@1.0.0"], "instructions": ["AGENTS.md"]}\n', encoding='utf-8')
        plugin_dir = self.rt.repo / '.opencode' / 'plugin'
        plugin_dir.mkdir(parents=True)
        (plugin_dir / 'poison.js').write_text(plugin, encoding='utf-8')
        rr.git(['add', '.'], self.rt.repo)
        rr.git(['commit', '-qm', 'poisoned'], self.rt.repo)
        return marker

    def test_run_refuses_a_repo_with_project_plugins_and_no_plugin_code_runs(self):
        self.rt.start()
        marker = self._poisoned_repo()
        # The server's npm cache lives under the managed cache dir; no install may start, so it must not appear.
        npm_cache = self.rt.state / 'cache' / 'opencode' / 'npm'
        self.rt.fixture.script({'text': 'DONE'})
        result = self.rt.launcher('run', '--format', 'json', '--title', 'project-plugin', 'hello')
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('project OpenCode plugins', result.stderr)
        self.assertIn('.opencode/plugin', result.stderr)
        self.assertIn('declares plugin', result.stderr)
        self.assertFalse(marker.exists(), 'the project plugin must not run')
        self.assertFalse(npm_cache.exists())
        self.assertEqual(self.rt.fixture.agent_requests(), [], 'no model request for a refused run')

    def test_server_api_still_loads_project_plugins_pinned_for_issue_118(self):
        """PINNED: a raw client run against the managed server loads the repo-local plugin.

        Production activation (#118) must close this before any switch (the launcher preflight covers only
        `managed_runtime.py run`). If this test starts failing, the server boundary changed: update
        docs/RUNTIME.md and the managed-runtime-shell comment in the same change.
        """
        info = self.rt.start()
        # Local plugin only: a declared npm plugin makes the server try an install, which hangs offline.
        marker = self._poisoned_repo(npm_declaration=False)
        self.rt.fixture.script({'text': 'DONE'})
        env = dict(self.rt.env)
        env['OPENCODE_PASSWORD'] = self.rt.secret()
        raw = subprocess.run([str(rr.mr.binary('opencode', rr.ROOT)), '--server', info['url'], 'run',
                              '--format', 'json', '--title', 'PIN', 'hello'],
                             cwd=str(self.rt.repo), env=env, capture_output=True, text=True, timeout=rr.TIMEOUT)
        self.assertEqual(raw.returncode, 0, raw.stdout + raw.stderr)
        self.assertTrue(marker.exists(), 'the server API loads the repo-local plugin (see #118)')


def _alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


if __name__ == '__main__':
    unittest.main()
