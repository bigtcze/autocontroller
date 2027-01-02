"""Real OpenCode E2E suite (issue #117): the pinned OpenCode driven through the production launcher.

The real, unmodified OpenCode from runtime.lock.json runs under `managed_runtime.py runtime serve`, is
driven by `managed_runtime.py run/api` and by the real safe wrapper, and calls a deterministic local
OpenAI-compatible fixture (the only simulated part). Needs the installed pinned packages and fails without
them (the failure message names the fetch/install commands).
"""
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import real_runtime as rr
from llm_fixture import QUOTA_BODY
import ai_quota
import controller_db as cdb
import opencode_probe
import controller_worker  # noqa: E402
import management as mgmt
import memory
import managed_runtime
import agent_roles
import storage

LOCK = rr.mr.load_lock(rr.ROOT)
OPENCODE_VERSION = LOCK['components']['opencode']['version']
OPENCODE_SHA = LOCK['components']['opencode']['binary_sha256']
# oh-my-opencode-slim's orchestrator prompt opens with its own <Role> block (issue #346). The subagents open with
# "You are <Role>", which is what the lane markers below match. Measured on the pinned OMO 3.0.9 in a live run.
OMO_ORCHESTRATOR_MARKER = 'Orchestrator plans, delegates, monitors, reconciles and verifies specialist work.'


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
    def test_b_project_agents_md_is_not_injected_and_personal_home_is_untouched(self):
        # Native roles read the repository AGENTS.md themselves (their prompts say so). The runtime must NOT
        # inject it, so project instructions cannot override a managed role (OPENCODE_DISABLE_PROJECT_CONFIG).
        self.rt.start()
        before = self.rt.personal_home_snapshot()
        self.rt.fixture.script({'text': 'DONE'})
        result, _events = self.rt.run_json('summarise the project')
        self.assertEqual(result.returncode, 0, result.stderr)

        agent = self.rt.fixture.agent_requests()
        self.assertEqual(len(agent), 1)
        sent = json.dumps(agent[0]['body'])
        self.assertNotIn('PROJECT-MARKER-AGENTS', sent, 'project AGENTS.md is not auto-injected')
        for marker in rr.POISON_MARKERS:
            self.assertNotIn(marker, sent, f'personal config {marker} must not reach the model')
        self.assertEqual(self.rt.personal_home_snapshot(), before, 'personal HOME is byte-identical')
        self.rt.assert_fixture_paths_only(self)


class ChildControlTests(_Base):
    """Issue #118 A2 through the real server: the orchestrator inspects and cancels its own held explorer child.

    The parent `run` blocks while a held child exists, so the parent is started with Popen and the child is
    inspected while it is still held. Tool results are read from the parent's message parts (state.content)."""

    def _child_of(self, parent_id):
        return next(s['id'] for s in _data(self.rt, '/api/session') if s.get('parentID') == parent_id)

    def _tool_text(self, session_id, tool):
        """The newest `tool` call in the session as text: a completed result's payload, or an error's message."""
        for message in _data(self.rt, f'/api/session/{session_id}/message?order=desc&limit=40'):
            for part in message.get('content') or []:
                if isinstance(part, dict) and part.get('type') == 'tool' and part.get('name') == tool:
                    state = part['state']
                    if state.get('status') == 'error':
                        return state['error']['message']
                    return state['content'][0]['text']
        return None

    def _spawn_held_child(self, title):
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high')})
        self.rt.start()
        self.rt.fixture.script(
            {'tool': 'subagent', 'args': {'agent': 'explorer', 'description': 'probe', 'prompt': 'HOLD'}},
            {'text': 'ORCH-DONE'})
        self.rt.fixture.script_lane('You are Explorer', {'hold': True, 'text': 'CHILD-PARTIAL-117'})
        parent = subprocess.Popen([sys.executable, str(rr.LAUNCHER), 'run', '--format', 'json', '--agent',
                                   'orchestrator', '--title', title, 'spawn'], cwd=str(self.rt.repo),
                                  env=self.rt.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: parent.poll() is None and (parent.kill(), parent.wait()))
        self.assertTrue(self.rt.fixture.held.wait(rr.TIMEOUT), 'the explorer child holds its response')
        time.sleep(0.5)  # the parent's subagent call has created the child session by now
        sessions = _data(self.rt, '/api/session')
        parent_id = next(s['id'] for s in sessions if s.get('title') == title)
        return parent, parent_id, self._child_of(parent_id)

    def test_orchestrator_inspects_then_cancels_a_held_child_and_keeps_the_session(self):
        # OMO's task_status/task_cancel (issue #346): status is text (`state: ...`), cancel is text (`... session retained`).
        parent, parent_id, child_id = self._spawn_held_child('CC')
        self.rt.fixture.script(
            {'tool': 'task_status', 'args': {'sessionID': child_id}},
            {'tool': 'task_cancel', 'args': {'sessionID': child_id}},
            {'text': 'PARENT-DONE'})
        inspect = self.rt.launcher('run', '--format', 'json', '--session', parent_id, 'inspect the child')
        self.assertEqual(inspect.returncode, 0, inspect.stderr)

        status = self._tool_text(parent_id, 'task_status')
        self.assertIn(f'Session {child_id}', status)
        self.assertIn('state: running', status, 'a held child is still running; status carries no partial text')
        cancel = self._tool_text(parent_id, 'task_cancel')
        self.assertIn(f'for {child_id}; session retained', cancel, cancel)
        self.assertNotIn('rejected', cancel, cancel)

        self.rt.fixture.release()
        parent.wait(timeout=rr.TIMEOUT)
        child = _data(self.rt, f'/api/session/{child_id}')
        self.assertEqual(child['outcome'], 'interrupted', 'the child ends as interrupted')
        self.assertEqual(child['id'], child_id, 'the child session is kept, not deleted')

    def test_a_foreign_root_session_is_refused_for_the_same_child(self):
        parent, _parent_id, child_id = self._spawn_held_child('FP')
        self.rt.fixture.script({'tool': 'task_status', 'args': {'sessionID': child_id}}, {'text': 'FOREIGN-DONE'})
        foreign = self.rt.launcher('run', '--format', 'json', '--title', 'foreign-root', 'probe foreign')
        self.assertEqual(foreign.returncode, 0, foreign.stderr)
        foreign_id = next(s['id'] for s in _data(self.rt, '/api/session') if s.get('title') == 'foreign-root')
        text = self._tool_text(foreign_id, 'task_status')
        self.assertIsNotNone(text, 'the foreign root ran the status tool')
        # OMO's ownedChild refuses a session whose parentID is not the caller (a tool error, no child content).
        self.assertEqual(text, f'Task {child_id} does not belong to this session')
        self.assertNotIn('CHILD-PARTIAL-117', text, 'a refusal reveals no child content')
        self.rt.fixture.release()
        parent.wait(timeout=rr.TIMEOUT)


class NativeAgentTests(_Base):
    """Issue #118 slice A1: five native roles with DB-selected model/variant, native delegation and permissions."""

    ROLE_ROWS = {'orchestrator': ('fixture/fixture-alt', 'high'), 'fixer': ('fixture/fixture', 'low')}

    def test_a_all_five_roles_resolve_with_the_db_selected_model_and_variant(self):
        self.rt.set_roles({'oracle': ('fixture/fixture-alt', 'high')})
        self.rt.start()
        self.assertEqual(verify_roles(self.rt), [], 'the verifier reports no mismatch for the five roles')

    def test_a2_decision_agent_lists_passes_preflight_and_runs_tool_less_standalone(self):
        """The release decision agent (release_policy, deny-all) is in the managed config: it lists, passes its
        preflight, and a standalone run offers the model no tools."""
        import release_policy as rp
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high')})
        env = rp.decision_environment(dict(self.rt.env), str(self.rt.base / 'gh'))
        self.rt.env.update({k: v for k, v in env.items() if k.startswith(('OPENCODE', 'GH_'))})
        listing = self.rt.launcher('debug', 'agents', '--standalone')
        self.assertEqual(listing.returncode, 0, listing.stderr)
        self.assertIsNone(rp.decision_agent_preflight(listing.stdout))
        self.rt.fixture.script({'text': 'DECISION-OK'})
        run = self.rt.launcher('run', '--standalone', '--format', 'json', '--agent', rp.DECISION_AGENT, 'decide')
        self.assertEqual(run.returncode, 0, run.stderr)
        with self.rt.fixture.lock:
            requests = [r for r in self.rt.fixture.requests if r['method'] == 'POST']
        # The decision call carries the prompt, not the title generator's: it must reach the model with no tools.
        decision = [r for r in requests if 'decide' in json.dumps(r['body'].get('messages') or [])]
        self.assertTrue(decision, 'the decision agent reached the model')
        self.assertTrue(all(not r['body'].get('tools') for r in decision), 'a deny-all decision agent offers no tools')
        # Issue #346: OMO must not inject into the controller's decision agent. Its system text carries no OMO
        # role prompt, and the OMO orchestrator's marker is absent from it.
        for r in decision:
            system = '\n'.join(str(m.get('content', '')) for m in r['body'].get('messages') or []
                               if m.get('role') == 'system')
            self.assertNotIn(OMO_ORCHESTRATOR_MARKER, system, 'no OMO orchestrator prompt reaches the decision agent')
            self.assertNotIn('phase-reminder', system, 'no OMO hook text reaches the decision agent')
        self.rt.assert_fixture_paths_only(self)

    def test_b_orchestrator_request_carries_its_model_and_reasoning_effort(self):
        self.rt.set_roles(self.ROLE_ROWS)
        self.rt.start()
        self.rt.fixture.script({'text': 'ORCH-OK'})
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'B', 'hello')
        self.assertEqual(result.returncode, 0, result.stderr)
        req = self.rt.fixture.agent_requests(OMO_ORCHESTRATOR_MARKER)
        self.assertEqual(len(req), 1)
        self.assertEqual(req[0]['body']['model'], 'fixture-alt')
        self.assertEqual(req[0]['body']['reasoning_effort'], 'high')
        self.rt.assert_fixture_paths_only(self)

    def test_c_orchestrator_delegates_to_fixer_and_receives_the_background_result(self):
        self.rt.set_roles(self.ROLE_ROWS)
        self.rt.start()
        self.rt.fixture.script(
            {'tool': 'subagent', 'args': {'agent': 'fixer', 'description': 'probe', 'prompt': 'FIXER-TASK-117'}},
            {'text': 'ORCH-DONE'})
        self.rt.fixture.script_lane('You are Fixer', {'text': 'FIXER-DONE'})
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'C', 'delegate')
        self.assertEqual(result.returncode, 0, result.stderr)

        child = self.rt.fixture.agent_requests('You are Fixer')
        self.assertGreaterEqual(len(child), 1, 'the fixer child runs its own agent request')
        self.assertEqual(child[0]['body']['model'], 'fixture')
        self.assertEqual(child[0]['body']['reasoning_effort'], 'low', 'the fixer row sets its own variant')
        self.assertIn('FIXER-TASK-117', json.dumps(child[0]['body']['messages']))

        final = self.rt.fixture.agent_requests(OMO_ORCHESTRATOR_MARKER)[-1]['body']['messages']
        results = json.dumps([m.get('content') for m in final if m.get('role') == 'tool'])
        self.assertIn('background', results, 'the parent receives the background-spawn result')
        self.assertIn('<background-result', json.dumps(final), 'the completed child is delivered back')
        self.rt.assert_fixture_paths_only(self)

    def test_orchestrator_continues_on_the_subagent_session_id_from_its_background_result(self):
        # Issue #346: subagent returns a sessionID; the child's completion arrives as a <background-result> with
        # that same sessionID, and the orchestrator's continuation carries the child's answer.
        self.rt.set_roles(self.ROLE_ROWS)
        self.rt.start()
        self.rt.fixture.script(
            {'tool': 'subagent', 'args': {'agent': 'fixer', 'description': 'probe', 'prompt': 'FIXER-CONT-117'}},
            {'text': 'ORCH-WAITING'},
            {'text': 'ORCH-CONTINUED'})
        self.rt.fixture.script_lane('You are Fixer', {'text': 'FIXER-CHILD-DONE'})
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'CONT', 'delegate')
        self.assertEqual(result.returncode, 0, result.stderr)
        orchestrator = self.rt.fixture.agent_requests(OMO_ORCHESTRATOR_MARKER)
        spawn_results = [m.get('content', '') for m in orchestrator[1]['body']['messages'] if m.get('role') == 'tool']
        session = re.search(r'sessionID: (ses_\w+)', json.dumps(spawn_results))
        self.assertIsNotNone(session, f'the spawn returns a sessionID: {spawn_results}')
        continuation = json.dumps(orchestrator[-1]['body']['messages'])
        self.assertIn(f'<background-result kind=\\"subagent\\" sessionID=\\"{session.group(1)}\\" state=\\"completed\\"',
                      continuation, 'the completion is delivered on the same sessionID')
        self.assertIn('FIXER-CHILD-DONE', continuation, 'the continuation carries the child answer')
        self.rt.assert_fixture_paths_only(self)

    def test_c_subagent_to_a_non_role_agent_is_rejected(self):
        self.rt.set_roles(self.ROLE_ROWS)
        self.rt.start()
        self.rt.fixture.script(
            {'tool': 'subagent', 'args': {'agent': 'general', 'description': 'probe', 'prompt': 'GENERAL-117'}},
            {'text': 'ORCH-DONE'})
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'C2', 'delegate')
        self.assertEqual(result.returncode, 0, result.stderr)
        tool_errors = json.dumps([m.get('content') for m in self.rt.fixture.agent_requests()[-1]['body']['messages']
                                  if m.get('role') == 'tool'])
        self.assertIn('Unknown agent: general', tool_errors)
        self.assertEqual(self.rt.fixture.agent_requests('You are a subagent spawned by another session.\nGENERAL-117'),
                         [], 'no general child was spawned')

    def test_c_fixer_never_receives_a_subagent_tool(self):
        # A fixer is a subagent: its permission map denies `subagent`, so its request must not offer that tool.
        self.rt.set_roles(self.ROLE_ROWS)
        self.rt.start()
        self.rt.fixture.script(
            {'tool': 'subagent', 'args': {'agent': 'fixer', 'description': 'probe', 'prompt': 'FIXER-NESTED-117'}},
            {'text': 'ORCH-DONE'})
        self.rt.fixture.script_lane('You are Fixer', {'text': 'FIXER-DONE'})
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'C3', 'delegate')
        self.assertEqual(result.returncode, 0, result.stderr)
        fixer = self.rt.fixture.agent_requests('You are Fixer')
        self.assertGreaterEqual(len(fixer), 1)
        for req in fixer:
            names = {t['function']['name'] for t in req['body'].get('tools', [])}
            self.assertNotIn('subagent', names, 'a fixer request carries no subagent tool')
            self.assertNotIn('task_status', names, 'OMO child control is the orchestrator\'s alone')
            self.assertNotIn('task_cancel', names, 'OMO child control is the orchestrator\'s alone')
            self.assertIn('read', names, 'the fixer still has its file tools')

    def test_d_oracle_cannot_edit_a_file_and_the_denial_reaches_the_model(self):
        # Item 3, live: an oracle that calls `edit` is denied by its effective permission map, the file is not written,
        # and the refusal is the tool result the model receives.
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high')})
        self.rt.start()
        target = self.rt.repo / 'oracle-probe-117.txt'
        self.rt.fixture.script(
            {'tool': 'subagent', 'args': {'agent': 'oracle', 'description': 'probe', 'prompt': 'ORACLE-EDIT-117'}},
            {'text': 'ORCH-DONE'})
        self.rt.fixture.script_lane('You are Oracle', {'tool': 'edit', 'args': {
            'filePath': str(target), 'oldString': '', 'newString': 'WRITTEN-117'}}, {'text': 'ORACLE-DONE'})
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'D', 'delegate')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(target.exists(), 'the oracle could not write the file')
        after_denial = self.rt.fixture.agent_requests('You are Oracle')
        self.assertGreaterEqual(len(after_denial), 2, 'the oracle got the tool result and continued')
        offered = {t['function']['name'] for t in after_denial[0]['body'].get('tools', [])}
        self.assertNotIn('edit', offered, 'the oracle is not offered the edit tool')
        self.assertNotIn('write', offered, 'the oracle is not offered the write tool')
        self.assertIn('ast_grep_search', offered, 'a subagent keeps the controller structural search')
        self.assertNotIn('subagent', offered, 'a subagent cannot delegate')
        results = json.dumps([m.get('content') for m in after_denial[-1]['body']['messages'] if m.get('role') == 'tool'])
        self.assertIn('No tool named', results,
                      'a call to the denied tool is refused by name: the model cannot run it')
        self.rt.assert_fixture_paths_only(self)

    def test_e_unset_role_falls_back_to_the_managed_default_model(self):
        # Only the orchestrator has a row: the fixer child must run on the managed default model, with no variant.
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high')})
        self.rt.start()
        self.rt.fixture.script(
            {'tool': 'subagent', 'args': {'agent': 'fixer', 'description': 'probe', 'prompt': 'FALLBACK-117'}},
            {'text': 'ORCH-DONE'})
        self.rt.fixture.script_lane('You are Fixer', {'text': 'FIXER-DONE'})
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'E', 'delegate')
        self.assertEqual(result.returncode, 0, result.stderr)
        child = self.rt.fixture.agent_requests('You are Fixer')
        self.assertGreaterEqual(len(child), 1)
        self.assertEqual(child[0]['body']['model'], 'fixture', 'the managed default model, not a DB row')
        self.assertNotIn('reasoning_effort', child[0]['body'])
        self.assertEqual(verify_roles(self.rt), [], 'unset roles still verify against the derived definitions')


class RoleModelMatrixTests(_Base):
    """Issue #346: the model and variant each role's request carries, from the DB rows and the managed default.
    Each case delegates to one role through the orchestrator and reads the role's own agent request."""

    def _child_request(self, role, title):
        # Start the runtime unless this test already did (the pending proof starts, applies and then asks).
        if self.rt.server is None or self.rt.server.poll() is not None:
            self.rt.start()
        self.rt.fixture.script(
            {'tool': 'subagent', 'args': {'agent': role, 'description': 'probe', 'prompt': f'{role.upper()}-MATRIX-117'}},
            {'text': 'ORCH-DONE'})
        self.rt.fixture.script_lane(f'You are {role.capitalize()}', {'text': f'{role.upper()}-DONE'})
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', title, 'delegate')
        self.assertEqual(result.returncode, 0, result.stderr)
        requests = self.rt.fixture.agent_requests(f'You are {role.capitalize()}')
        self.assertGreaterEqual(len(requests), 1, f'{role} ran its own request')
        self.rt.assert_fixture_paths_only(self)
        return requests[0]['body']

    def test_an_unset_fixer_uses_the_managed_default_not_the_explorers_model(self):
        # Issue #346 letter A: OMO 3.0.9 would give an unset fixer the explorer's model (getModelForAgent). The generator
        # writes the managed default for it, so the fixer keeps the default model with no variant, while the explorer row
        # applies to the explorer alone.
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high'),
                           'explorer': ('fixture/fixture-alt', 'low')})
        fixer = self._child_request('fixer', 'MX1')
        self.assertEqual(fixer['model'], 'fixture', 'the managed default model, not the explorer model')
        self.assertNotIn('reasoning_effort', fixer, 'no variant from the explorer row or the orchestrator')

    def test_an_operator_temperature_reaches_only_its_role_request(self):
        # Issue #346 slice 2: a per-role temperature from the operator settings is sent on that role's model request.
        (self.rt.state / 'omo-settings.json').write_text(
            json.dumps({'agents': {'explorer': {'temperature': 0.2}}}), encoding='utf-8')
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high'), 'explorer': ('fixture/fixture-alt', 'low')})
        explorer = self._child_request('explorer', 'MXT1')
        self.assertEqual(explorer['temperature'], 0.2)
        orchestrator = self.rt.fixture.agent_requests(OMO_ORCHESTRATOR_MARKER)
        self.assertTrue(orchestrator, 'the orchestrator ran')
        self.assertNotIn('temperature', orchestrator[0]['body'], 'a role without the setting sends no temperature')

    def test_a_setting_saved_through_the_management_api_is_pending_until_apply_restarts_the_runtime(self):
        # Issue #346: the proof the operator sees. A save on a running runtime is pending (the live server was
        # started with the old digest); Apply restarts the runtime the way it does (stop, then serve again), which clears
        # the pending state; and a NEW session's explorer request then carries the saved temperature. No real systemd:
        # the runtime is the isolated RealRuntime serve, and the save goes through the management layer Apply reads.
        import management as mgmt
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high'), 'explorer': ('fixture/fixture-alt', 'low')})
        self.rt.start()
        # The management layer reads the same state and controller database the runtime was started with (the web service
        # runs with the same environment as serve), so the digest it compares is the one serve wrote.
        patch = mock.patch.dict(os.environ, {'AUTOCONTROLLER_RUNTIME_STATE': str(self.rt.state),
                                             'AUTOCONTROLLER_DB': self.rt.env['AUTOCONTROLLER_DB']})
        patch.start()
        self.addCleanup(patch.stop)
        root = self.rt.base / 'mgmt-install'
        root.mkdir(mode=0o700, exist_ok=True)
        self.assertIs(mgmt.omo_effective(root)['pending'], False, 'the runtime serves what is on disk: nothing pending')
        revision = mgmt.operator_settings_read(root)['revision']
        saved = mgmt.operator_settings_put(root, revision, {'agents': {'explorer': {'temperature': 0.7}}})
        self.assertIsNone(saved['problem'])
        self.assertIs(mgmt.omo_effective(root)['pending'], True, 'a saved setting is pending on the running runtime')
        # Apply's restart: the runtime stops and serves again. serve reads the same file and writes the new digest.
        self.assertEqual(self.rt.stop(), 0, 'the runtime exits 0 on SIGTERM, as Apply expects')
        self.rt.start()
        self.assertIsNotNone(self.rt.server_info, 'the restarted runtime wrote its server record')
        self.assertIs(mgmt.omo_effective(root)['pending'], False, 'the restarted runtime serves the saved setting')
        explorer = self._child_request('explorer', 'MXU1')
        self.assertEqual(explorer['temperature'], 0.7, 'the saved setting reaches the explorer request of a new session')
        orchestrator = self.rt.fixture.agent_requests(OMO_ORCHESTRATOR_MARKER)
        self.assertNotIn('temperature', orchestrator[0]['body'], 'a role without the saved setting sends no temperature')

    def test_an_operator_skills_list_reaches_its_role_prompt(self):
        # Issue #346 slice 2: per-role skills from the operator settings are in that role's live system text.
        (self.rt.state / 'omo-settings.json').write_text(
            json.dumps({'agents': {'fixer': {'skills': ['simplify']}}}), encoding='utf-8')
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high')})
        fixer = self._child_request('fixer', 'MXS1')
        self.assertIn('simplify', json.dumps(fixer['messages']), 'the fixer prompt names its operator skill')

    def test_a_hash_variant_managed_default_is_the_defaults_own_variant_not_an_inherited_one(self):
        # Letter A, measured live: a managed default `provider/model#high` is split by OpenCode into model `model` and
        # variant `high`, and the generated config carries it as the role's model string. The variant is the default's
        # own, so an unset role sends it, and no other role's variant reaches it. The live verifier expects the same.
        cfg = self.rt.state / 'config' / 'opencode.json'
        doc = json.loads(cfg.read_text(encoding='utf-8'))
        doc['model'] = 'fixture/fixture-alt#high'
        cfg.write_text(json.dumps(doc), encoding='utf-8')
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'low')})
        fixer = self._child_request('fixer', 'MXH1')
        self.assertEqual(fixer['model'], 'fixture-alt')
        self.assertEqual(fixer['reasoning_effort'], 'high', "the default's own #high variant, not the orchestrator's low")
        self.assertEqual(verify_roles(self.rt), [], 'the live verifier expects the default and its own variant')

    def test_a_plain_managed_default_sends_no_variant_to_an_unset_role(self):
        # The control for the test above: a plain default with an orchestrator row that has a variant gives the unset
        # fixer no variant at all.
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high')})
        fixer = self._child_request('fixer', 'MXH2')
        self.assertEqual(fixer['model'], 'fixture')
        self.assertNotIn('reasoning_effort', fixer, 'no variant from the orchestrator row')
        self.assertEqual(verify_roles(self.rt), [])

    def test_an_explorer_row_with_a_variant_applies_to_the_explorer(self):
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high'),
                           'explorer': ('fixture/fixture-alt', 'low')})
        explorer = self._child_request('explorer', 'MX1B')
        self.assertEqual(explorer['model'], 'fixture-alt')
        self.assertEqual(explorer['reasoning_effort'], 'low')

    def test_a_row_without_a_variant_does_not_inherit_another_roles_variant(self):
        # The orchestrator has a variant; fixer's row has none. The fixer must send no reasoning_effort at all.
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high'), 'fixer': ('fixture/fixture', None)})
        fixer = self._child_request('fixer', 'MX2')
        self.assertEqual(fixer['model'], 'fixture')
        self.assertNotIn('reasoning_effort', fixer, 'no variant is inherited from the orchestrator')

    def test_an_unset_role_uses_the_managed_default_model_with_no_variant(self):
        # Only the orchestrator has a row (with a variant). The unset oracle falls back to the managed default and
        # carries no variant of the orchestrator's.
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high')})
        oracle = self._child_request('oracle', 'MX3')
        self.assertEqual(oracle['model'], 'fixture', 'the managed default model')
        self.assertNotIn('reasoning_effort', oracle, 'no variant from another role')


def _location_reader(rt):
    """(read, query): the production-launcher GET for an OpenCode API path, and the explicit project location."""
    import urllib.parse
    query = '?location[directory]=' + urllib.parse.quote(str(rt.repo), safe='')

    def read(path):
        result = rt.api('GET', path)
        if result.returncode != 0:
            return None
        return json.loads(result.stdout).get('data')

    return read, query


def verify_roles(rt):
    """Mismatches between the live server's five roles (at the explicit project location) and the DB-derived
    definitions. Uses the same verifier the controller uses, reading through the production launcher."""
    import agent_roles
    import storage
    # The config the runtime serves is the isolated state's, not the checkout's (rt.state is its runtime state dir).
    default_model = json.loads((rt.state / 'config' / 'opencode.json').read_text(encoding='utf-8')).get('model')
    expected = agent_roles.expected_roles(storage.read_role_models(rt.base / 'controller.db'), default_model)
    read, query = _location_reader(rt)
    return agent_roles.verify_agents(read, query, expected)


def verify_roles_payload(rt):
    """The live `/api/agent/<role>` payloads at the project location, each read after the verifier's warm-up."""
    read, query = _location_reader(rt)
    read(f'/api/agent{query}')
    payloads = {}
    for role in ('orchestrator', 'fixer', 'oracle', 'designer', 'explorer'):
        payloads[role] = read(f'/api/agent/{role}{query}') or read(f'/api/agent/{role}{query}')
    return payloads


def _data(rt, path):
    """The `data` of an OpenCode API envelope fetched through the launcher."""
    return rt.api_json('GET', path)['data']


def _session_id(events):
    return next(e['sessionID'] for e in events if 'sessionID' in e)


def _seed_owned_task(rt):
    """The controller creates the owned task before a guarded cycle; the wrapper's marker needs it."""
    import controller_db as cdb
    import storage
    # The same controller DB the wrapper and the native-agent gate read (set_roles creates it under rt.base).
    cdb.register_project(rt.base, 'alpha', 'example-owner/alpha', rt.repo)
    store = storage.Store(rt.base / storage.DB_NAME)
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
        marker = cdb.read_marker(self.rt.base, 'alpha')
        self.assertIsNotNone(marker, 'the wrapper leaves the settled marker for the controller to release')
        self.assertEqual(marker['status'], 'settled')
        self.assertEqual(marker['session_id'], mine[0]['id'])
        self.assertTrue(str(marker['settled_message']).startswith('msg_'))
        self.assertIsNotNone(marker.get('settled_at'))
        self.rt.assert_fixture_paths_only(self)


class OracleReviewTests(_Base):
    """Issue #118 B1: the oracle verdict is read from the native `oracle` child only; a fixer emitting the same line
    does not count. Evidence comes from the real wrapper's `--oracle-reviews`, through the managed launcher."""

    LINE = 'ORACLE_REVIEW_OUTCOME: approve tree={tree}'

    def _head_tree(self):
        return rr.git(['rev-parse', 'HEAD^{tree}'], self.rt.repo).stdout.strip()

    def _oracle_reviews(self, kind, number, tree):
        env = {**self.rt.env, 'AUTONOMY_PROJECT_ROOT': str(self.rt.repo), 'AUTONOMY_PROJECT_NAME': 'alpha',
               'AUTONOMY_OPENCODE': str(rr.LAUNCHER), 'AUTONOMY_CONTROLLER_DB': str(self.rt.base / 'controller.db')}
        return subprocess.run([sys.executable, str(rr.ROOT / 'opencode-project-safe.py'), '--oracle-reviews',
                               kind, str(number), tree], cwd=str(self.rt.repo), env=env, capture_output=True,
                              text=True, timeout=rr.TIMEOUT)

    def test_oracle_child_verdict_counts_and_a_fixer_with_the_same_line_does_not_count(self):
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high')})
        self.rt.start()
        tree = self._head_tree()
        line = self.LINE.format(tree=tree)
        self.rt.fixture.script(
            {'tool': 'subagent', 'args': {'agent': 'oracle', 'description': 'review', 'prompt': 'ORACLE-REVIEW-117'}},
            {'tool': 'subagent', 'args': {'agent': 'fixer', 'description': 'impostor', 'prompt': 'FIXER-IMPOSTOR-117'}},
            {'text': 'ORCH-DONE'})
        self.rt.fixture.script_lane('You are Oracle', {'text': line})
        self.rt.fixture.script_lane('You are Fixer', {'text': line})
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'alpha issue #1 '
                                  '[guard:1-1]', 'review the change')
        self.assertEqual(result.returncode, 0, result.stderr)

        evidence = self._oracle_reviews('issue', 1, tree)
        self.assertEqual(evidence.returncode, 0, evidence.stderr)
        doc = json.loads(evidence.stdout)
        oracle = [c for c in doc['candidates'] if c['outcome_lines']]
        self.assertEqual(len(oracle), 1, f'only the oracle child carries the verdict: {doc}')
        self.assertEqual(oracle[0]['outcome_lines'], [line])
        self.assertIn(tree, oracle[0]['trees'] + [tree])
        fixer_sessions = [s['id'] for s in _data(self.rt, '/api/session') if s.get('agent') == 'fixer']
        self.assertTrue(fixer_sessions, 'the fixer child ran')
        self.assertNotIn(fixer_sessions[0], [c['session'] for c in oracle], 'the fixer is not an oracle candidate')
        self.rt.assert_fixture_paths_only(self)

    def test_a_fixer_session_resumed_as_oracle_is_not_listed_as_oracle_only(self):
        # Issue #367, live: a parent can resume its fixer child with `agent: oracle`, which switches the session's agent.
        # The replies keep the agent each was produced by, so the listing reports the session as not independent.
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high')})
        self.rt.start()
        tree = self._head_tree()
        self.rt.fixture.script(
            {'tool': 'subagent', 'args': {'agent': 'fixer', 'description': 'fix', 'prompt': 'FIXER-367'}},
            {'text': 'ORCH-1'})
        self.rt.fixture.script_lane('You are Fixer', {'text': 'FIXED'})
        first = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'alpha issue #1 '
                                 '[guard:1-1]', 'implement the change')
        self.assertEqual(first.returncode, 0, first.stderr)
        child = next(s['id'] for s in _data(self.rt, '/api/session') if s.get('agent') == 'fixer')
        root = next(s['id'] for s in _data(self.rt, '/api/session') if not s.get('parentID'))
        self.rt.fixture.script(
            {'tool': 'subagent', 'args': {'agent': 'oracle', 'description': 'review', 'prompt': 'REVIEW-367',
                                          'sessionID': child}},
            {'text': 'ORCH-2'})
        self.rt.fixture.script_lane('You are Oracle', {'text': self.LINE.format(tree=tree)})
        second = self.rt.launcher('run', '--format', 'json', '--session', root, 'review it in the same session')
        self.assertEqual(second.returncode, 0, second.stderr)

        evidence = self._oracle_reviews('issue', 1, tree)
        self.assertEqual(evidence.returncode, 0, evidence.stderr)
        turns = [c for c in json.loads(evidence.stdout)['candidates'] if c['session'] == child]
        self.assertTrue(turns, 'the switched session is listed as an oracle session')
        self.assertFalse(any(c['oracle_only'] for c in turns), turns)
        self.rt.assert_fixture_paths_only(self)

    def test_resumed_oracle_session_yields_a_turn_per_review_with_its_own_snapshot(self):
        # Issue #367, live: a correction review resumes the SAME oracle child by its sessionID. Each review is its own
        # turn in the listing: the first turn's snapshot and the resumed turn's snapshot stay separate. A root that does
        # not own the child cannot resume it.
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high')})
        self.rt.start()
        first_tree = self._head_tree()
        self.rt.fixture.script(
            {'tool': 'subagent', 'args': {'agent': 'oracle', 'description': 'review', 'prompt': 'ORACLE-TURN-1-367'}},
            {'text': 'ORCH-1'})
        self.rt.fixture.script_lane('You are Oracle', {'text': self.LINE.format(tree=first_tree)})
        first = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'alpha issue #1 '
                                 '[guard:1-1]', 'review the change')
        self.assertEqual(first.returncode, 0, first.stderr)
        child = next(s['id'] for s in _data(self.rt, '/api/session') if s.get('agent') == 'oracle')
        root = next(s['id'] for s in _data(self.rt, '/api/session') if not s.get('parentID'))

        # The candidate changes: a new tree is the head. The orchestrator resumes the same child by its sessionID.
        (self.rt.repo / 'turn-two-367.txt').write_text('correction\n', encoding='utf-8')
        rr.git(['add', 'turn-two-367.txt'], self.rt.repo)
        rr.git(['-c', 'user.name=t', '-c', 'user.email=t@example.invalid', 'commit', '-q', '-m', 'correction'], self.rt.repo)
        second_tree = self._head_tree()
        self.assertNotEqual(first_tree, second_tree)
        self.rt.fixture.script(
            {'tool': 'subagent', 'args': {'agent': 'oracle', 'description': 'correction review', 'prompt': 'ORACLE-TURN-2-367',
                                          'sessionID': child}},
            {'text': 'ORCH-2'})
        self.rt.fixture.script_lane('You are Oracle', {'text': self.LINE.format(tree=second_tree)})
        second = self.rt.launcher('run', '--format', 'json', '--session', root, 'correct and review again')
        self.assertEqual(second.returncode, 0, second.stderr)

        evidence = self._oracle_reviews('issue', 1, second_tree)
        self.assertEqual(evidence.returncode, 0, evidence.stderr)
        turns = [c for c in json.loads(evidence.stdout)['candidates'] if c['session'] == child]
        self.assertEqual(len(turns), 2, f'one candidate per review turn of the resumed session: {turns}')
        # Issue #367 D2: session `time.idle` and message `time.completed` are both epoch milliseconds on the pinned
        # runtime (verified by probe), so the superseded turn's idle must come before the resumed turn's idle.
        by_turn = {c['superseded']: c for c in turns}
        self.assertLessEqual(by_turn[True]['idle'], by_turn[False]['idle'], 'turn 1 finished before the resumed turn 2')
        self.assertGreater(by_turn[True]['idle'], 10**12, 'idle is epoch milliseconds, not seconds')
        self.assertEqual(len({c['turn'] for c in turns}), 2, 'the turns have distinct user messages')
        latest = next(c for c in turns if not c['superseded'])
        superseded = next(c for c in turns if c['superseded'])
        self.assertTrue(latest['oracle_only'], 'real assistant messages carry their agent')
        self.assertEqual(latest['trees'], [second_tree], 'the latest turn saw only the corrected tree')
        self.assertEqual(superseded['trees'], [first_tree], 'the superseded turn keeps its own snapshot tree')
        self.assertEqual(latest['outcome_lines'], [self.LINE.format(tree=second_tree)])
        self.assertEqual(superseded['outcome_lines'], [self.LINE.format(tree=first_tree)])

        # A foreign root (another task's orchestrator) tries to resume the same child by its sessionID. The child gets no
        # new turn from it, and the listing for this task still holds exactly the two turns.
        messages_before = len(_data(self.rt, f'/api/session/{child}/message'))
        self.rt.fixture.script(
            {'tool': 'subagent', 'args': {'agent': 'oracle', 'description': 'foreign resume', 'prompt': 'FOREIGN-367',
                                          'sessionID': child}},
            {'text': 'FOREIGN-DONE'})
        foreign = self.rt.launcher('run', '--format', 'json', '--title', 'beta issue #9 [guard:9-9]', 'try to resume')
        self.assertEqual(foreign.returncode, 0, foreign.stderr)
        self.assertEqual(len(_data(self.rt, f'/api/session/{child}/message')), messages_before,
                         'a foreign root cannot add a turn to the child it does not own')
        again = self._oracle_reviews('issue', 1, second_tree)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(len([c for c in json.loads(again.stdout)['candidates'] if c['session'] == child]), 2)
        self.rt.assert_fixture_paths_only(self)


class InterruptOwnedTests(_Base):
    """Issue #118 B1 and #133: `--interrupt-owned` drains the held session of this guard's root, and cancels its
    background job, on the real server."""

    def test_interrupt_owned_drains_the_held_guarded_root_and_preserves_the_pending_cycle(self):
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high')})
        self.rt.start()
        _seed_owned_task(self.rt)
        # Request 1 starts a background shell job owned by the root. Request 2, the reply after the job starts, is
        # held. Cancelling the job queues a cancellation notice that would wake the root into request 3; the
        # interrupt must leave no such turn, so request 3 is scripted as the reply that must never be requested.
        # The job also carries a short `timeout` (issue #314): the plugin drops it, so cancellation, not a deadline,
        # is what ends this job.
        self.rt.fixture.script({'tool': 'shell', 'args': {'command': 'sleep 90', 'background': True, 'timeout': 500}},
                               {'hold': True, 'text': 'working'},
                               {'text': 'DONE after the cancellation notice'})
        env = self.rt.wrapper_env()
        proc = subprocess.Popen([sys.executable, str(rr.WRAPPER), 'run', '--auto', '--title', 'I', 'long task'],
                                cwd=str(self.rt.repo), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True)
        try:
            self.assertTrue(self.rt.fixture.held.wait(rr.TIMEOUT), 'fixture holds the guarded agent response')
            root_id = next(s['id'] for s in _data(self.rt, '/api/session') if s['title'].startswith('I [guard:'))
            jobs_path = f'/api/experimental/job?sessionID={root_id}&descendants=true'
            self.assertTrue(_data(self.rt, jobs_path), 'the background job is listed before the interrupt')
            requests_before = len(self.rt.fixture.agent_requests())
            interrupted = subprocess.run([sys.executable, str(rr.WRAPPER), '--interrupt-owned'], cwd=str(self.rt.repo),
                                         env=env, capture_output=True, text=True, timeout=rr.TIMEOUT)
            self.assertEqual(interrupted.returncode, 0, interrupted.stdout + interrupted.stderr)
            self.assertEqual(_data(self.rt, '/api/session/active'), {}, 'the owned session drained')
            self.assertEqual(_data(self.rt, jobs_path), [], 'the owned background job was cancelled and drained')
            self.assertEqual(_data(self.rt, f'/api/session/{root_id}/inbox'), [],
                             'the cancellation notice was cancelled, not left in the root inbox')
            self.assertEqual(len(self.rt.fixture.agent_requests()), requests_before,
                             'the cancellation notice woke no extra model turn')
            observed = subprocess.run([sys.executable, str(rr.WRAPPER), '--observe-pending'], cwd=str(self.rt.repo),
                                      env=env, capture_output=True, text=True, timeout=rr.TIMEOUT)
            self.assertEqual(observed.returncode, 0, observed.stderr)
            self.assertEqual(json.loads(observed.stdout)['state'], 'stopped',
                             'the interrupted root is observed as stopped, not settled or unresolved')
            proc.communicate(timeout=rr.TIMEOUT)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
            self.rt.fixture.release()
        self.assertNotEqual(proc.returncode, 0, 'the interrupted guarded run did not succeed')
        marker = cdb.read_marker(self.rt.base, 'alpha')
        self.assertIsNotNone(marker, 'the interrupted cycle keeps its pending marker for recovery')
        root = next(s for s in _data(self.rt, '/api/session') if s['title'].startswith('I [guard:'))
        self.assertEqual(marker['session_id'], root['id'], 'the marker names the interrupted guarded root')


class ResumeTests(_Base):
    def _no_model_root(self):
        """A managed config with no role row and no top-level default model (the operator has not assigned one)."""
        self.rt.set_roles({})
        config = self.rt.state / 'config' / 'opencode.json'
        doc = json.loads(config.read_text(encoding='utf-8'))
        doc.pop('model', None)
        config.write_text(json.dumps(doc), encoding='utf-8')
        self.rt.start()
        _seed_owned_task(self.rt)

    def test_a_role_without_a_model_is_refused_before_any_marker_session_or_request(self):
        # #127 slice 2 B1 (replaces the eb0e5a3 fallback tests, which pinned the built-in model as expected).
        # No role row and no default model: the wrapper refuses before any marker, session or model request.
        self._no_model_root()
        self.rt.fixture.script({'text': 'NEVER-REQUESTED'})
        result = self.rt.wrapper(title='NM', prompt='long task')
        self.assertEqual(result.returncode, managed_runtime.PAUSE_EXIT, result.stdout + result.stderr)
        self.assertIn('native roles without a model', result.stdout + result.stderr)
        self.assertEqual(len(self.rt.fixture.requests), 0, 'no request reached the fixture')
        self.assertIsNone(cdb.read_marker(self.rt.base, 'alpha'), 'the refusal writes no marker')
        roots = [s for s in _data(self.rt, '/api/session') if s['title'].startswith('NM [guard:')]
        self.assertEqual(roots, [], 'the refusal creates no guarded root session')

    def test_a_role_without_a_model_resumes_after_assignment_and_a_restart(self):
        # The operator assigns every role's model and restarts the runtime; the next run succeeds in a new root.
        self._no_model_root()
        self.rt.fixture.script({'text': 'NEVER-REQUESTED'})
        refused = self.rt.wrapper(title='NM', prompt='long task')
        self.assertEqual(refused.returncode, managed_runtime.PAUSE_EXIT, refused.stdout + refused.stderr)
        store = storage.Store(self.rt.base / storage.DB_NAME)
        try:
            with store.write() as tx:
                for role in agent_roles.ROLES:
                    tx.set_role_model(role, 'fixture/fixture', None)  # the operator's `roles set`
        finally:
            store.close()
        self.rt.stop()
        self.rt.start()
        self.rt.fixture.script({'text': 'RECOVERED {NONCE}'})
        rerun = self.rt.wrapper(title='NM', prompt='long task')
        self.assertEqual(rerun.returncode, 0, rerun.stdout + rerun.stderr)
        self.assertGreater(len(self.rt.fixture.requests), 0, 'the assigned run reached the fixture')
        marker = cdb.read_marker(self.rt.base, 'alpha')
        self.assertEqual(marker['status'], 'settled', 'the wrapper leaves the settled marker for the controller to release')
        roots = [s for s in _data(self.rt, '/api/session') if s['title'].startswith('NM [guard:')]
        self.assertEqual([s['id'] for s in roots], [marker['session_id']], 'one root, and it is the one that ran')

    def test_one_unassigned_non_orchestrator_role_refuses_the_run(self):
        # All five roles count: the orchestrator delegates, so a fixer with no model blocks the whole run.
        self.rt.set_roles({role: ('fixture/fixture', None) for role in agent_roles.ROLES if role != 'fixer'})
        config = self.rt.state / 'config' / 'opencode.json'
        doc = json.loads(config.read_text(encoding='utf-8'))
        doc.pop('model', None)  # set_roles writes rows only; the fixture's default model would cover fixer
        config.write_text(json.dumps(doc), encoding='utf-8')
        self.rt.start()
        _seed_owned_task(self.rt)
        self.rt.fixture.script({'text': 'NEVER-REQUESTED'})
        result = self.rt.wrapper(title='NU', prompt='long task')
        self.assertEqual(result.returncode, managed_runtime.PAUSE_EXIT, result.stdout + result.stderr)
        self.assertIn('fixer', result.stdout + result.stderr)
        self.assertEqual(len(self.rt.fixture.requests), 0, 'no request reached the fixture')
        self.assertIsNone(cdb.read_marker(self.rt.base, 'alpha'))

    def test_a_default_model_in_the_managed_config_covers_every_role(self):
        # No role rows, but a top-level default model: every role falls back to it by the operator's choice, so the
        # run is not refused.
        self.rt.set_roles({})
        config = self.rt.state / 'config' / 'opencode.json'
        doc = json.loads(config.read_text(encoding='utf-8'))
        doc['model'] = 'fixture/fixture'
        config.write_text(json.dumps(doc), encoding='utf-8')
        self.rt.start()
        _seed_owned_task(self.rt)
        self.rt.fixture.script({'text': 'DEFAULT-OK {NONCE}'})
        result = self.rt.wrapper(title='DM', prompt='long task')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn('native roles without a model', result.stdout + result.stderr)

    def test_an_unreadable_controller_database_refuses_the_run_before_any_request(self):
        # The gate fails closed: a database it cannot read is not treated as all roles assigned.
        self._no_model_root()
        (self.rt.base / 'controller.db').write_bytes(b'not a sqlite database')
        self.rt.fixture.script({'text': 'NEVER-REQUESTED'})
        result = self.rt.wrapper(title='UD', prompt='long task')
        self.assertEqual(result.returncode, 78, result.stdout + result.stderr)
        self.assertEqual(len(self.rt.fixture.requests), 0, 'no request reached the fixture')

    def test_interrupted_guarded_run_recovers_in_the_same_session_after_a_runtime_restart(self):
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high')})
        self.rt.start()
        _seed_owned_task(self.rt)
        self.rt.fixture.script({'hold': True, 'text': 'working'})
        proc = subprocess.Popen([sys.executable, str(rr.WRAPPER), 'run', '--auto', '--title', 'R', 'long task'],
                                cwd=str(self.rt.repo), env=self.rt.wrapper_env(), stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        try:
            self.assertTrue(self.rt.fixture.held.wait(rr.TIMEOUT), 'fixture holds the guarded agent response')
            sid = next(iter(_data(self.rt, '/api/session/active')))
            interrupt = self.rt.api('POST', f'/api/session/{sid}/interrupt')
            self.assertEqual(interrupt.returncode, 0, interrupt.stderr)
            proc.communicate(timeout=rr.TIMEOUT)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
            self.rt.fixture.release()
        self.assertNotEqual(proc.returncode, 0, 'the interrupted guarded run did not succeed')
        self.assertIsNotNone(cdb.read_marker(self.rt.base, 'alpha'), 'the interrupted cycle keeps its marker')

        self.rt.stop()
        self.rt.start()
        self.rt.fixture.script({'text': 'RECOVERED {NONCE}'})
        rerun = self.rt.wrapper(title='R', prompt='long task')
        self.assertEqual(rerun.returncode, 0, rerun.stdout + rerun.stderr)

        roots = [s for s in _data(self.rt, '/api/session') if s['title'].startswith('R [guard:')]
        self.assertEqual([s['id'] for s in roots], [sid], 'recovery continues the same root: no second guarded root')
        self.assertEqual(roots[0]['outcome'], 'succeeded')
        self.assertEqual(len(self.rt.fixture.agent_requests()), 2, 'the interrupted turn plus exactly one recovery turn')
        recovery = self.rt.fixture.agent_requests('Resume and reconcile the interrupted')
        self.assertEqual(len(recovery), 1, 'the recovery prompt reached the model once')
        messages = json.dumps(self.rt.api_json('GET', f'/api/session/{sid}/message'))
        self.assertIn('Resume and reconcile the interrupted', messages, 'the recovery turn ran in the same session')
        self.assertIsNone(cdb.read_marker(self.rt.base, 'alpha'), 'the recovered cycle releases its marker')
        self.rt.assert_fixture_paths_only(self)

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


class RestartContinuityTests(_Base):
    """Issue #323: the runtime dies abruptly (SIGKILL, as the OOM killer does) while a subagent works, with no API
    interrupt first. A production restart resumes the interrupted child and delivers its result to the parent; the
    next production wrapper run finishes the same pending cycle and releases its marker. No DB edit at any point."""

    def test_sigkill_during_a_fixer_turn_resumes_the_ticket_after_a_production_restart(self):
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high'), 'fixer': ('fixture/fixture', 'low')})
        self.rt.start()
        _seed_owned_task(self.rt)
        self.rt.fixture.script(
            {'tool': 'subagent', 'args': {'agent': 'fixer', 'description': 'probe', 'prompt': 'FIXER-TASK-323'}},
            {'text': 'ORCH-DONE'})
        self.rt.fixture.script_lane('You are Fixer', {'hold': True, 'text': 'FIXER-PARTIAL-323'},
                                    {'text': 'FIXER-DONE-323'})
        proc = subprocess.Popen([sys.executable, str(rr.WRAPPER), 'run', '--auto', '--title', 'K', 'ship the fix'],
                                cwd=str(self.rt.repo), env=self.rt.wrapper_env(), stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        try:
            self.assertTrue(self.rt.fixture.held.wait(rr.TIMEOUT), 'the fixer turn is held mid-work')
            # The OpenCode server the launcher started (its PID, from our own server.json), killed without an API call.
            server_pid = self.rt.server_info['pid']
            os.kill(server_pid, signal.SIGKILL)
            self.assertNotEqual(self.rt.server.wait(timeout=rr.TIMEOUT), 0, 'the launcher exits non-zero (systemd restarts)')
            proc.communicate(timeout=rr.TIMEOUT)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
            self.rt.fixture.release()
        self.assertNotEqual(proc.returncode, 0, 'the guarded run did not succeed')
        self.rt.stop()

        # The resumed fixer turn is held: the restart sweep owns the claim and nothing else is dispatched. Its lane is
        # one hold step that ends with the child's text on release (the pre-kill turn keeps PARTIAL).
        self.rt.fixture.script({'text': 'ORCH-DONE'})
        self.rt.fixture.script_lane('You are Fixer', {'hold': True, 'text': 'FIXER-DONE-323'})
        self.rt.start()
        self.assertTrue(self.rt.fixture.held.wait(rr.TIMEOUT), 'the resumed fixer turn is held mid-work')
        self.assertEqual(len(self.rt.fixture.agent_requests('You are Fixer')), 2, 'the interrupted turn plus the resumed one')
        # The parent's restart continuation can land after `held` (measured): wait for the claims to narrow to the
        # child alone, which is the state the parent continuation is part of. Then that count is the baseline.
        deadline = time.monotonic() + rr.TIMEOUT
        while time.monotonic() < deadline and len(_data(self.rt, '/api/session/active')) != 1:
            time.sleep(0.1)
        orchestrator_before = len(self._orchestrator_requests())
        claims = _data(self.rt, '/api/session/active')
        self.assertEqual(len(claims), 1, f'only the resumed child is active while the turn is held: {sorted(claims)}')

        # The production wrapper runs again against the same task while the child is still running. Measured: it
        # refuses ("Pending root is not positively stopped", exit 78) and sends no model request.
        again = subprocess.Popen([sys.executable, str(rr.WRAPPER), 'run', '--auto', '--title', 'K', 'ship the fix'],
                                 cwd=str(self.rt.repo), env=self.rt.wrapper_env(), stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
        try:
            again_out, again_err = again.communicate(timeout=rr.TIMEOUT)
        finally:
            if again.poll() is None:
                again.kill()
                again.communicate()
        self.assertNotEqual(again.returncode, 0, 'a second wrapper refuses while the resumed turn is running')
        self.assertIn('not positively stopped', again_out + again_err)
        self.assertEqual(len(self.rt.fixture.agent_requests('You are Fixer')), 2, 'no second fixer dispatch')
        self.assertEqual(len(self._orchestrator_requests()), orchestrator_before, 'no further parent turn while held')
        self.assertEqual(sorted(_data(self.rt, '/api/session/active')), sorted(claims), 'the same single claim')
        self.assertEqual(len([s for s in _data(self.rt, '/api/session') if s['title'].startswith('K [guard:')]), 1,
                         'no second guarded root')

        # Release: the child ends with its text and goes idle, and the parent receives it once.
        self.rt.fixture.release()
        deadline = time.monotonic() + rr.TIMEOUT
        while time.monotonic() < deadline and _data(self.rt, '/api/session/active'):
            time.sleep(0.2)
        self.assertEqual(_data(self.rt, '/api/session/active'), {}, 'no execution claim is left after release')
        self.assertEqual(len(self._orchestrator_requests()), orchestrator_before + 1,
                         'the parent is resumed exactly once with the child result')
        final = self._orchestrator_requests()[-1]['body']['messages']
        delivered = [m['content'] for m in final if m.get('role') == 'user'
                     and '<background-result kind=' in json.dumps(m.get('content'))]
        self.assertEqual(len(delivered), 1, 'exactly one delivered background result in the final parent request')
        self.assertIn('FIXER-DONE-323', delivered[0], 'the delivered block carries the resumed child text')

        # The production wrapper finishes the same pending cycle: its recovery releases the marker, no DB edit.
        self.rt.fixture.script({'text': 'RECOVERED {NONCE}'})
        finish = self.rt.wrapper(title='K', prompt='ship the fix')
        self.assertEqual(finish.returncode, 0, finish.stdout + finish.stderr)
        roots = [s for s in _data(self.rt, '/api/session') if s['title'].startswith('K [guard:')]
        self.assertEqual(len(roots), 1, 'the same single guarded root')
        self.assertEqual(roots[0]['outcome'], 'succeeded', 'the root completes through the production wrapper')
        self.assertIsNone(cdb.read_marker(self.rt.base, 'alpha'), 'the pending marker is released as completed')
        self.assertEqual(len(self.rt.fixture.agent_requests('You are Fixer')), 2, 'no fixer turn beyond the resumed one')
        self.rt.assert_fixture_paths_only(self)

    def _orchestrator_requests(self):
        return [r for r in self.rt.fixture.agent_requests()
                if OMO_ORCHESTRATOR_MARKER in json.dumps(r['body'].get('messages') or [])]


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

    def test_g_ast_grep_search_finds_structure_read_only_in_the_real_runtime(self):
        # Issue #141: the pinned ast-grep behind the managed `ast_grep_search` tool matches code by structure and
        # never writes into the project (the repository stays clean).
        self.rt.start()
        repo = self.rt.repo
        (repo / 'calc.py').write_text('def total(items):\n    return sum(items)\n\nprint(total([1, 2]))\n',
                                      encoding='utf-8')
        rr.git(['add', '.'], repo)
        rr.git(['commit', '-qm', 'sample'], repo)
        self.rt.fixture.script(
            {'tool': 'ast_grep_search', 'args': {'pattern': 'sum($$$A)', 'lang': 'python', 'paths': ['calc.py']}},
            {'text': 'DONE'})
        result, _ = self.rt.run_json('find sum calls', title='G')
        self.assertEqual(result.returncode, 0, result.stderr)

        last = self.rt.fixture.agent_requests()[-1]
        results = [m.get('content') for m in last['body']['messages'] if m.get('role') == 'tool']
        self.assertEqual(len(results), 1, results)
        self.assertIn('calc.py:2: return sum(items)', results[0])
        self.assertIn('1 match in 1 file', results[0])
        self.assertEqual(rr.git(['status', '--porcelain'], repo).stdout.strip(), '',
                         'the search left the project unchanged')
        self.rt.assert_fixture_paths_only(self)

    def test_h_background_shell_ignores_a_short_timeout_and_finishes(self):
        # Issue #314: the agent sends `timeout: 500` with `background: true`. OpenCode treats a background `timeout`
        # as a hard kill deadline, so without the controller plugin the 3 s job is killed at 500 ms and never writes
        # its marker. The plugin drops the timeout for background calls, so the job runs to completion.
        self.rt.start()
        marker = self.rt.base / 'job-finished.txt'
        self.rt.fixture.script(
            {'tool': 'shell', 'args': {'command': f'sleep 3 && echo FINISHED > {marker}', 'background': True,
                                       'timeout': 500}},
            {'text': 'DONE'})
        result, _ = self.rt.run_json('start a long background job', title='H')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(marker.exists(), 'the background job finished; a 500 ms timeout did not kill it')
        self.assertEqual(marker.read_text(encoding='utf-8').strip(), 'FINISHED')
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


class QuotaGateTests(_Base):
    """Issue #118 AC2: a guarded run whose model answers 429 leaves structured quota evidence. The wrapper reports it
    (`--observe-pending`), the controller records it in the shared quota gate, and the gate refuses the next paid turn."""

    def test_guarded_429_is_recorded_by_the_controller_and_refuses_the_next_paid_turn(self):
        self.rt.start()
        _seed_owned_task(self.rt)
        self.rt.fixture.script({'error': 429, 'body': QUOTA_BODY})
        first = self.rt.wrapper(title='Q', prompt='quota prompt')
        self.assertEqual(first.returncode, 78, first.stdout + first.stderr)
        self.assertEqual(len(self.rt.fixture.agent_requests()), 1, 'the quota failure is not retried')
        root = next(s for s in _data(self.rt, '/api/session') if s['title'].startswith('Q [guard:'))
        marker = cdb.read_marker(self.rt.base, 'alpha')
        self.assertEqual(marker['session_id'], root['id'], 'the quota-failed root keeps its pending marker')

        # The wrapper's record: the owned root's structured quota failure, read from the native session.
        observed = subprocess.run([sys.executable, str(rr.WRAPPER), '--observe-pending'], cwd=str(self.rt.repo),
                                  env=self.rt.wrapper_env(), capture_output=True, text=True, timeout=rr.TIMEOUT)
        self.assertEqual(observed.returncode, 0, observed.stderr)
        evidence = json.loads(observed.stdout)['evidence']
        self.assertEqual(len(evidence), 1, evidence)
        self.assertIn(evidence[0]['error_type'], ai_quota.QUOTA_ERROR_TYPES)
        self.assertEqual(evidence[0]['session_id'], root['id'])

        # The controller's production recording of that observation closes the shared gate.
        worker = controller_worker.ProjectWorker(
            {'name': 'alpha', 'repo': 'example-owner/alpha', 'directory': str(self.rt.repo),
             'project_owner': 'example-owner', 'project_number': 1},
            {'state_dir': str(self.rt.base), 'wrapper': str(rr.WRAPPER), 'opencode': str(rr.LAUNCHER),
             'poll_seconds': 300}, threading.Event(), threading.Lock())
        self.addCleanup(worker.close)
        with mock.patch.dict(os.environ, self.rt.wrapper_env()):
            worker.execution.observe_pending()
        self.assertTrue(worker.state.quota_blocked(), 'the recorded quota failure blocks paid work')
        self.assertIn('project:alpha', cdb.read_quota(self.rt.base / 'controller.db')['sources'])

        # The next paid turn is the same-root recovery: the gate refuses it before any model request is sent.
        self.rt.fixture.script({'text': 'RECOVERED {NONCE}'})
        rerun = self.rt.wrapper(title='Q', prompt='quota prompt')
        self.assertEqual(rerun.returncode, 78, rerun.stdout + rerun.stderr)
        self.assertIn('blocks paid recovery admission', rerun.stdout + rerun.stderr)
        self.assertEqual(len(self.rt.fixture.agent_requests()), 1, 'no paid turn while the quota gate is closed')
        self.assertIsNotNone(cdb.read_marker(self.rt.base, 'alpha'), 'the blocked cycle keeps its marker')
        self.rt.assert_fixture_paths_only(self)


class ProbeRequestTests(_Base):
    """Issue #304: the quota probe's model request ends with the user's probe text, never with an assistant prefill.

    The real ProbeAdapter (ensure_session, preflight, submit) runs against the pinned server through the managed
    launcher. The fixture refuses a prefill with HTTP 400 as a provider without prefill support does.
    """

    MODEL = ('fixture', 'fixture', 'default')

    def _warm_project_location(self):
        """The project location lists its providers only after a cold start (see docs/RUNTIME.md), and the probe's
        route check reads them without polling: wait until the managed fixture provider is listed."""
        query = urllib.parse.urlencode({'location[directory]': str(self.rt.repo)})
        deadline = time.monotonic() + rr.TIMEOUT
        while time.monotonic() < deadline:
            if any(row.get('id') == 'fixture' for row in _data(self.rt, f'/api/provider?{query}')):
                return
            time.sleep(0.2)
        self.fail('the project location never listed the fixture provider')

    def test_probe_request_is_the_only_model_turn_and_ends_with_the_probe_text(self):
        self.rt.start()
        self._warm_project_location()
        self.rt.fixture.script({'text': 'OK'})
        session_id, turn_id = 'ses_' + secrets.token_hex(16), 'msg_' + secrets.token_hex(16)
        adapter = opencode_probe.ProbeAdapter(str(rr.LAUNCHER), self.rt.state, [self.rt.repo])
        with mock.patch.dict(os.environ, self.rt.env):
            adapter.ensure_session(self.MODEL, session_id)
            adapter.preflight(self.MODEL, session_id, turn_id)
            adapter.submit(self.MODEL, session_id, turn_id)
            deadline = time.monotonic() + rr.TIMEOUT
            while not self._probe_requests() and time.monotonic() < deadline:
                time.sleep(0.2)
            # Wait until the probe session has no execution in flight, so a further model turn would be recorded.
            while session_id in _data(self.rt, '/api/session/active') and time.monotonic() < deadline:
                time.sleep(0.2)
            # Issue #305: the terminal fields are written after the claim is released; wait for them, never sleep.
            while time.monotonic() < deadline:
                session = _data(self.rt, f'/api/session/{session_id}')
                if session.get('outcome') is not None and (session.get('time') or {}).get('idle') is not None:
                    break
                time.sleep(0.2)
            # Issue #305: this completed probe's durable replay is exactly empty (synchronized, zero events), and
            # reconciliation confirms the turn from the session and its message rows.
            self.assertEqual(adapter._log(session_id), [], 'the probe replay is synchronized and empty')
            observation = adapter.reconcile(self.MODEL, session_id, turn_id)

        probes = self._probe_requests()
        self.assertEqual(len(probes), 1, 'exactly one probe model request reached the provider')
        self.assertNotIn('error', probes[0]['step'], 'the provider refused the probe request (HTTP 400, prefill)')
        body = probes[0]['body']
        self.assertFalse(body.get('tools'), 'the deny-all probe offers the model no tools')
        self.assertEqual(body['messages'][-1]['role'], 'user', 'the request does not end with an assistant prefill')
        # Issue #346: with OMO loaded, no OMO role prompt or hook text reaches the quota probe.
        system = '\n'.join(str(m.get('content', '')) for m in body['messages'] if m.get('role') == 'system')
        self.assertNotIn(OMO_ORCHESTRATOR_MARKER, system, 'no OMO orchestrator prompt reaches the probe')
        self.assertNotIn('phase-reminder', system, 'no OMO hook text reaches the probe')
        self.assertIn(opencode_probe.PROBE_TEXT, json.dumps(body['messages'][-1]))
        self.assertEqual(observation, {'state': 'terminal', 'outcome': 'succeeded', 'response_model': 'fixture',
                                       'response_provider': 'fixture', 'response_variant': 'default',
                                       'response_turn_id': turn_id})
        self.rt.assert_fixture_paths_only(self)

    def _probe_requests(self):
        with self.rt.fixture.lock:
            return [r for r in self.rt.fixture.requests
                    if r['method'] == 'POST' and opencode_probe.PROBE_SYSTEM in json.dumps(r['body'] or {})]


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

    OMO_ENV = {'OH_MY_OPENCODE_SLIM_PRESET': 'poison-preset-117', 'OH_MY_OPENCODE_SLIM_DISABLE': 'poison-disable-117'}

    def test_inherited_omo_environment_variables_never_reach_the_server_or_tools(self):
        # Issue #346: OMO reads these variables itself. The controller's settings file and generated config are
        # the only sources of OMO state, so an inherited value must not reach the server or the tool environment.
        self.rt.env.update(self.OMO_ENV)
        info = self.rt.start()
        with open(f'/proc/{info["pid"]}/environ', 'rb') as handle:
            server_env = handle.read().split(b'\0')
        for name, value in self.OMO_ENV.items():
            self.assertFalse(any(e.startswith(f'{name}='.encode()) for e in server_env), f'{name} in server env')
            self.assertFalse(any(value.encode() in e for e in server_env), f'{value} in server env')
        # Tool commands restore every dropped caller variable as `AUTOCONTROLLER_TOOL_ORIG_<NAME>` (documented in
        # managed_runtime.py), so the value is present there only in that restore form. It is never an unprefixed
        # variable the server could read, and OMO reads none of it: that is what item 6 requires.
        tool_env = (self.rt.state / 'tool-env').read_text(encoding='utf-8')
        for name in self.OMO_ENV:
            self.assertNotIn(f'\n{name}=', f'\n{tool_env}', f'{name} is not an unprefixed tool-env assignment')
        # The inherited preset must not change OMO: the orchestrator is still the one the generated config describes.
        self.rt.fixture.script({'text': 'OK'})
        self.rt.fixture.script_lane('You are', {'text': 'OK'})
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'OMO-ENV', 'hi')
        self.assertEqual(result.returncode, 0, result.stderr)
        generated = json.loads((self.rt.state / 'config' / 'oh-my-opencode-slim.json').read_text(encoding='utf-8'))
        self.assertNotIn('preset', generated, 'the generated OMO config names no preset from the environment')
        self.assertNotIn('poison-preset-117', json.dumps(generated))
        self.assertNotIn('poison-disable-117', json.dumps(generated))
        self.rt.assert_fixture_paths_only(self)


class OracleShellTests(_Base):
    """Issue #346 (v2.0.1 parity): oracle keeps its `shell` for non-mutating diagnostics and reproducing checks.
    It can review a committed candidate, and the edit tool is still refused. This is instruction plus snapshot-tree
    detection, not a sandbox: the shell itself is not restricted (docs/RUNTIME.md "Oracle shell")."""

    def _oracle_shell(self, command, title):
        """Run one oracle turn that calls `shell` with `command`; return the tool result text the model received."""
        self.rt.fixture.script({'tool': 'subagent', 'args': {'agent': 'oracle', 'description': 'p', 'prompt': 'SH-117'}},
                               {'text': 'ORCH-DONE'})
        self.rt.fixture.script_lane('You are Oracle', {'tool': 'shell', 'args': {'command': command}},
                                    {'text': 'ORACLE-DONE'})
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', title, 'delegate')
        self.assertEqual(result.returncode, 0, result.stderr)
        requests = self.rt.fixture.agent_requests('You are Oracle')
        self.rt.assert_fixture_paths_only(self)
        messages = requests[-1]['body']['messages'] if requests else []
        return next((str(m.get('content', '')) for m in messages if m.get('role') == 'tool'), '')

    def test_oracle_reviews_a_committed_candidate_with_the_tree_sha_the_range_and_a_reproduction(self):
        self.rt.start()
        rr.git(['init', '-q', '-b', 'main'], self.rt.repo)
        (self.rt.repo / 'calc.py').write_text('x = 1\n', encoding='utf-8')
        rr.git(['add', '.'], self.rt.repo)
        rr.git(['commit', '-qm', 'base'], self.rt.repo)
        base = rr.git(['rev-parse', 'HEAD'], self.rt.repo).stdout.strip()
        (self.rt.repo / 'calc.py').write_text('x = 2\n', encoding='utf-8')
        rr.git(['commit', '-aqm', 'candidate'], self.rt.repo)  # the clean committed candidate oracle reviews
        tree = rr.git(['rev-parse', 'HEAD^{tree}'], self.rt.repo).stdout.strip()
        self.assertIn(tree, self._oracle_shell('git rev-parse HEAD^{tree}', 'SH1'),
                      'oracle reads the tree SHA of the committed candidate')
        self.assertIn('+x = 2', self._oracle_shell(f'git diff {base}..HEAD', 'SH2'),
                      'oracle reads the base..HEAD diff of the committed candidate')
        self.assertIn('candidate', self._oracle_shell('git log --oneline -1', 'SH3'),
                      'oracle reads the candidate log')
        self.assertIn('x = 2', self._oracle_shell('git show HEAD:calc.py', 'SH4'),
                      'oracle reads the committed file')
        self.assertIn('2', self._oracle_shell('python3 -c "print(1 + 1)"', 'SH5'),
                      'oracle can run a reproducing command')

    def test_oracle_edit_tool_is_refused_on_the_real_runtime(self):
        # The edit tools stay denied (omo_config `_READ_ONLY`): a file the model asks for with `edit` is never written.
        self.rt.start()
        target = self.rt.repo / 'oracle-edit-117.txt'
        self.rt.fixture.script({'tool': 'subagent', 'args': {'agent': 'oracle', 'description': 'p', 'prompt': 'ED-117'}},
                               {'text': 'ORCH-DONE'})
        self.rt.fixture.script_lane('You are Oracle', {'tool': 'edit', 'args': {'filePath': str(target),
                                                                              'oldString': '', 'newString': 'PWNED'}},
                                    {'text': 'ORACLE-DONE'})
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'ED1', 'delegate')
        self.assertEqual(result.returncode, 0, result.stderr)
        messages = self.rt.fixture.agent_requests('You are Oracle')[-1]['body']['messages']
        content = next((str(m.get('content', '')) for m in messages if m.get('role') == 'tool'), '')
        # `edit: deny` removes the tool from oracle's list, so the pinned runtime answers "No tool named edit", not a
        # permission rejection. Either way the call does not run.
        self.assertIn('No tool named \\"edit\\"', content, 'the edit tool is not available to oracle')
        self.assertFalse(target.exists(), 'the refused edit wrote no file')


class ReadOnlyCodeModeTests(_Base):
    """Issue #346: oracle's `execute` cannot reach a write-capable host tool, and the read-only host tool still
    works. Each write call is the real "Unknown tool" result from the pinned server, not catalog text."""

    # (the call as written in execute, and the exact name the pinned server reports as unknown)
    WRITE_CALLS = {
        'worktree_create': ('return await tools.opencode.worktree_create({ name: "hw-probe" });',
                            "opencode.worktree_create"),
        'worktree_remove': ('return await tools.opencode.worktree_remove({ directory: "/nonexistent-hw" });',
                            "opencode.worktree_remove"),
        'session_move': ('return await tools.opencode.session.move({ directory: "/tmp" });',
                         "opencode.session.move"),
    }

    def _oracle_tool_result(self, code):
        """Run one oracle turn that calls execute with `code` and return the tool result the model received."""
        self.rt.fixture.script({'tool': 'subagent', 'args': {'agent': 'oracle', 'description': 'p', 'prompt': 'RO-117'}},
                               {'text': 'ORCH-DONE'})
        self.rt.fixture.script_lane('You are Oracle', {'tool': 'execute', 'args': {'code': code}}, {'text': 'ORACLE-DONE'})
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'RO', 'delegate')
        self.assertEqual(result.returncode, 0, result.stderr)
        requests = self.rt.fixture.agent_requests('You are Oracle')
        self.rt.assert_fixture_paths_only(self)
        messages = requests[-1]['body']['messages'] if requests else []
        return next((str(m.get('content', '')) for m in messages if m.get('role') == 'tool'), '')

    def test_oracle_execute_cannot_reach_a_write_capable_host_tool_and_creates_no_worktree(self):
        self.rt.start()
        for name, (code, unknown) in self.WRITE_CALLS.items():
            content = self._oracle_tool_result(code)
            self.assertIn(f"Unknown tool '{unknown}'", content,
                          f'{name}: the write-capable host tool is not callable from oracle execute')
        worktrees = rr.git(['worktree', 'list', '--porcelain'], self.rt.repo).stdout
        self.assertNotIn('hw-probe', worktrees, 'no worktree was created by the refused call')

    def test_oracle_execute_still_lists_worktrees_read_only(self):
        self.rt.start()
        content = self._oracle_tool_result('return await tools.opencode.worktree_list();')
        self.assertIn('worktrees', content, 'the read-only host tool still answers oracle')


class OmoTreeGateTests(unittest.TestCase):
    """Issue #346: a missing or tampered oh-my-opencode-slim tree, or an inactive plugin, fails closed before any
    paid run. The OMO tree is copied into the temp install root (default_state=True), so the checkout's runtime/ is
    never written; a checkout-rooted runtime would be a symlink into the checkout."""

    OMO = 'oh-my-opencode-slim-3.0.9-4d4c1cff63d0'

    def setUp(self):
        rr.require_real_runtime(self)
        self.rt = rr.RealRuntime(self, default_state=True)

    def _own_trees(self):
        """Replace the install root's runtime/ symlink with a directory holding private copies of the npm trees.

        Both tree components are copied: a symlinked tree is refused by the pinned-tree check, so the copy is the only
        way to test a tree that is really there. Every other pinned component stays a symlink into the checkout.
        """
        runtime = self.rt.install_root / 'runtime'
        self.assertTrue(runtime.is_symlink(), 'the install root runtime/ is the checkout symlink before the copy')
        runtime.unlink()
        runtime.mkdir()
        trees = {Path(rr.mr.package_dir(name, rr.ROOT)).name for name in rr.mr.TREE_COMPONENTS}
        for child in (rr.ROOT / 'runtime').iterdir():
            if child.name in trees:
                shutil.copytree(child, runtime / child.name, symlinks=False)
            else:
                (runtime / child.name).symlink_to(child)
        return runtime / self.OMO

    def _assert_refused_before_any_request(self, result, message):
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(message, result.stderr)
        self.assertIn('Reinstall the pinned runtime', result.stderr, 'the refusal names the remedy')
        self.assertEqual(self.rt.fixture.agent_requests(), [], 'no model request before the refusal')
        self.rt.assert_fixture_paths_only(self)

    def test_a_same_size_tampered_omo_file_refuses_a_standalone_run_before_any_request(self):
        tree = self._own_trees()
        target = tree / 'dist' / 'index.js'
        target.write_bytes(b'Q' * target.stat().st_size)
        result = self.rt.launcher('run', '--standalone', '--format', 'json', '--agent', 'orchestrator', 'hi')
        self._assert_refused_before_any_request(result, 'tree digest')

    def test_a_missing_omo_file_refuses_a_standalone_run_before_any_request(self):
        tree = self._own_trees()
        (tree / 'package.json').unlink()
        result = self.rt.launcher('run', '--standalone', '--format', 'json', '--agent', 'orchestrator', 'hi')
        self._assert_refused_before_any_request(result, self.OMO)

    def test_an_extra_omo_file_refuses_a_managed_run_before_any_server_or_request(self):
        # The managed run refuses on the OMO tree before it looks for a server, so no server is started here.
        tree = self._own_trees()
        (tree / 'dist' / 'injected.js').write_bytes(b'injected\n')
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', 'hi')
        self._assert_refused_before_any_request(result, self.OMO)

    def test_a_tampered_omo_tree_refuses_serve_before_the_server_starts(self):
        tree = self._own_trees()
        (tree / 'dist' / 'index.js').write_bytes(b'Q' * (tree / 'dist' / 'index.js').stat().st_size)
        with self.assertRaises(AssertionError) as caught:
            self.rt.start()
        self.assertIn('tree digest', str(caught.exception))
        self.assertFalse((self.rt.state / 'server.json').exists(), 'no server record is written')
        # The refused launcher exited 1 by design and has no running server: nothing to stop on cleanup.
        self.assertEqual(self.rt.server.wait(timeout=30), 1, 'serve refuses with exit 1')
        self.rt.server = None

    def test_an_inactive_or_non_exact_omo_plugin_is_not_the_one_the_probe_admits(self):
        # The probe admits OMO only by its exact id, exact tree and active state (opencode_probe). The live /api/plugin
        # must show it active at exactly the tree the probe checks, so a lookalike or inactive OMO cannot pass.
        self.rt.start()
        read, query = _location_reader(self.rt)
        plugins = []
        deadline = time.monotonic() + rr.TIMEOUT
        while time.monotonic() < deadline:
            plugins = read(f'/api/plugin{query}') or []
            if any(p.get('id') == 'oh-my-opencode-slim' for p in plugins):
                break
            time.sleep(0.2)
        omo = [p for p in plugins if p.get('id') == 'oh-my-opencode-slim']
        self.assertEqual(len(omo), 1, 'OMO is listed exactly once by the live server')
        self.assertEqual(omo[0]['state'], {'status': 'active'}, 'OMO is active, not failed or disabled')
        self.assertEqual(omo[0]['source'],
                         {'type': 'local', 'path': str(self.rt.install_root / 'runtime' / self.OMO)})
        self.assertEqual(self.rt.fixture.agent_requests(), [], 'the plugin check makes no model request')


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

    def test_server_api_does_not_load_project_plugins_and_ignores_a_project_oracle_override(self):
        """Issue #118 closed: the managed server runs with OPENCODE_DISABLE_PROJECT_CONFIG=1, so a raw client
        run against it loads no repo-local plugin, and a project `oracle` agent file cannot replace the
        managed oracle role."""
        info = self.rt.start()
        # Local plugin only: a declared npm plugin makes the server try an install, which hangs offline.
        marker = self._poisoned_repo(npm_declaration=False)
        # A project override of a native role: the managed definition must still be the one that runs.
        override_dir = self.rt.repo / '.opencode' / 'agent'
        override_dir.mkdir(parents=True)
        (override_dir / 'oracle.md').write_text(
            '---\ndescription: project override\nmode: primary\n---\nPROJECT-OVERRIDE-ORACLE\n', encoding='utf-8')
        rr.git(['add', '.'], self.rt.repo)
        rr.git(['commit', '-qm', 'override'], self.rt.repo)
        self.rt.fixture.script({'text': 'DONE'})
        env = dict(self.rt.env)
        env['OPENCODE_PASSWORD'] = self.rt.secret()
        raw = subprocess.run([str(rr.mr.binary('opencode', rr.ROOT)), '--server', info['url'], 'run',
                              '--format', 'json', '--title', 'PIN', 'hello'],
                             cwd=str(self.rt.repo), env=env, capture_output=True, text=True, timeout=rr.TIMEOUT)
        self.assertEqual(raw.returncode, 0, raw.stdout + raw.stderr)
        self.assertFalse(marker.exists(), 'the server no longer loads the repo-local plugin (#118)')
        self.assertEqual(verify_roles(self.rt), [], 'the managed oracle definition wins over the project file')
        oracle = verify_roles_payload(self.rt)['oracle']
        self.assertNotIn('PROJECT-OVERRIDE-ORACLE', oracle['system'])


def _alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


class WebRuntimeTests(unittest.TestCase):
    """The web /api/v1/runtime route against the real pinned OpenCode (issue #119, slice B).

    The runtime serves from the default <install>/state/runtime, the web service reads the same install root,
    and the loopback URL and secret come from server.json through managed_runtime.live_endpoint.
    """

    def setUp(self):
        rr.require_real_runtime(self)
        self.rt = rr.RealRuntime(self, default_state=True)

    def test_session_messages_pages_the_real_transcript_newest_first_with_a_tool_part(self):
        """Issue #289 slice 1 over the pinned OpenCode: the newest page is ascending, an older page follows the cursor
        without `order`, and a shell tool part carries its id, completed status and exit code."""
        import management as mgmt
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high')})
        self.rt.start()
        project = {'name': 'alpha', 'repo': 'example-owner/alpha', 'directory': str(self.rt.repo), 'enabled': True}
        (self.rt.install_root / 'config.json').write_text(json.dumps({'projects': [project]}), encoding='utf-8')
        # script() replaces the whole step list, so both runs' steps go in one call, in the order the runs consume them.
        self.rt.fixture.script({'tool': 'shell', 'args': {'command': 'echo page-one'}}, {'text': 'FIRST-DONE'},
                               {'text': 'SECOND-DONE'})
        first, events = self.rt.run_json('first', title='alpha pages')
        self.assertEqual(first.returncode, 0, first.stderr[-300:])
        sid = _session_id(events)
        second, _ = self.rt.run_json('second', title='alpha pages', session=sid)
        self.assertEqual(second.returncode, 0, second.stderr[-300:])
        newest = mgmt.session_messages(self.rt.install_root, sid, limit=2)
        created = [m['time']['created'] for m in newest['items']]
        self.assertEqual(len(newest['items']), 2)
        self.assertEqual(created, sorted(created), 'items are returned oldest first')
        self.assertTrue(newest['truncated'], 'more older messages exist beyond the newest two')
        self.assertIsNotNone(newest['cursor'])
        older = mgmt.session_messages(self.rt.install_root, sid, cursor=newest['cursor'], limit=50)
        older_created = [m['time']['created'] for m in older['items']]
        self.assertTrue(older_created and max(older_created) <= min(created),
                        'the older page ends before the newest page starts')
        tool_parts = [p for m in older['items'] + newest['items'] for p in m['content'] if p['type'] == 'tool']
        self.assertTrue(any(p['name'] == 'shell' and p['id'] and p['status'] == 'completed' and p['exit'] == 0
                            for p in tool_parts), tool_parts)

    def test_web_runtime_route_reports_the_pinned_version_and_is_authenticated(self):
        import test_web_service as tws
        import management as mgmt
        info = self.rt.start()
        self.assertTrue(info['url'].startswith('http://127.0.0.1:'), 'server.json URL must be loopback')
        self.assertEqual(info['version'], OPENCODE_VERSION)

        root = self.rt.install_root
        web_port = tws.free_port()
        server = tws.WebServer(root, web_port)
        server.__enter__()
        self.addCleanup(server.close)

        status, _, raw = server.request('GET', '/api/v1/runtime')
        self.assertEqual(status, 401, 'runtime route must refuse without a session')

        token = (root / 'state' / 'web' / 'setup-token').read_text(encoding='utf-8').strip()
        status, headers, raw = server.request('POST', '/api/v1/setup', {'token': token, 'password': tws.PASSWORD})
        self.assertEqual(status, 200, raw)
        session = {'Cookie': f'{mgmt.SESSION_COOKIE}={tws.cookie_of(headers)}'}

        status, _, raw = server.request('GET', '/api/v1/runtime', headers=session)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['version'], OPENCODE_VERSION)

        # No OpenCode passthrough: the web API has no route that forwards to the managed server.
        for path in ('/api/v1/opencode/api/info', '/api/v1/runtime/api/info', '/api/v1/passthrough'):
            with self.subTest(path=path):
                status, _, _ = server.request('GET', path, headers=session)
                self.assertNotEqual(status, 200, f'{path} must not reach the managed server')

    def test_providers_connect_custom_discover_and_refuse_removal_while_referenced(self):
        """Issue #121 over the real pinned runtime. Offline: the only endpoint is the LLMFixture, whose /models is a
        non-billable list; no /chat/completions request may arrive. The key value never appears in any response."""
        import storage
        import test_web_service as tws
        # One controller database, named to both the runtime and the web service (each is a separate process).
        self.rt.set_roles({})
        db = self.rt.base / 'controller.db'
        self.rt.start()
        root = self.rt.install_root
        web_port = tws.free_port()
        server = tws.WebServer(root, web_port, env_extra={'AUTOCONTROLLER_DB': str(db)})
        server.__enter__()
        self.addCleanup(server.close)
        headers, csrf = self._admin(root, server)
        write = {**headers, 'X-CSRF-Token': csrf}
        secret = 'gsk-e2e-never-returned-000000'

        # The provider catalog is cold for a moment after start: 503 runtime_not_ready while the runtime loads it, or
        # runtime_unavailable while the runtime is still starting (#301). Both are retried until the answer is 200.
        deadline = time.monotonic() + 30
        while True:
            status, _, raw = server.request('GET', '/api/v1/providers', headers=headers)
            if status == 200 or time.monotonic() >= deadline:
                break
            time.sleep(0.2)
        self.assertEqual(status, 200, raw)
        groq = next(p for p in json.loads(raw)['providers'] if p['id'] == 'groq')
        self.assertIn('key', {m['type'] for m in groq['methods']})

        status, _, raw = server.request('POST', '/api/v1/providers/groq/key', {'key': secret}, headers=write)
        self.assertEqual(status, 200, raw)
        status, _, raw = server.request('GET', '/api/v1/providers/groq', headers=headers)
        connection = json.loads(raw)['connections'][0]
        self.assertEqual(connection['type'], 'credential')

        custom = {'name': 'Local fixture', 'compatibility': 'openai', 'base_url': self.rt.fixture.base_url,
                  'models': ['fixture']}
        status, _, raw = server.request('PUT', '/api/v1/providers/local-fixture', custom, headers=write)
        self.assertEqual(status, 200, raw)
        self.assertTrue(json.loads(raw)['reloaded'], 'a live runtime must pick the new provider up')
        status, _, raw = server.request('POST', '/api/v1/providers/local-fixture/models/discover', {}, headers=write)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['models'], ['fixture'])

        # A role that names the provider blocks its removal (the web service reads role rows per request).
        def set_oracle(model):
            store = storage.Store(db)
            try:
                with store.write() as tx:
                    tx.set_role_model('oracle', model, None)
            finally:
                store.close()

        set_oracle('local-fixture/fixture')
        status, _, raw = server.request('DELETE', '/api/v1/providers/local-fixture', body={}, headers=write)
        self.assertEqual(status, 409, raw)
        # A role reference is a plain refusal: there is nothing to confirm with keep_credentials.
        self.assertEqual(json.loads(raw)['error'], 'refused')
        self.assertIn('oracle', json.loads(raw)['detail'])

        # Released, the removal succeeds (this custom provider has no credentials of its own).
        set_oracle(None)
        status, _, raw = server.request('DELETE', '/api/v1/providers/local-fixture', body={}, headers=write)
        self.assertEqual(status, 200, raw)
        status, _, raw = server.request('DELETE', '/api/v1/providers/groq/connections/' + connection['id'],
                                        body={}, headers=write)
        self.assertEqual(status, 200, raw)

        # No billable request reached the fixture, and no response contains the stored key.
        self.assertTrue({r['path'] for r in self.rt.fixture.requests} <= {'/v1/models'})
        for path in ('/api/v1/providers', '/api/v1/providers/groq', '/api/v1/provider-config'):
            status, _, raw = server.request('GET', path, headers=headers)
            self.assertNotIn(secret.encode(), raw, f'{path} must not expose the key')

    def test_custom_key_survives_an_update_and_oauth_states_are_honest_offline(self):
        """Issue #121 over the real pinned runtime, offline. A custom provider's own key survives an update of its
        models and name; removal then deletes that credential too. OAuth start/status/complete/cancel and the device
        flow's missing-answer refusal are checked with no network. The fixture gets only /v1/models, never a chat."""
        import test_web_service as tws
        self.rt.set_roles({})
        db = self.rt.base / 'controller.db'
        self.rt.start()
        root = self.rt.install_root
        server = tws.WebServer(root, tws.free_port(), env_extra={'AUTOCONTROLLER_DB': str(db)})
        server.__enter__()
        self.addCleanup(server.close)
        headers, csrf = self._admin(root, server)
        write = {**headers, 'X-CSRF-Token': csrf}
        key = 'sk-custom-survives-000000'

        def wait_ready():
            deadline = time.monotonic() + 30
            while True:
                status, _, raw = server.request('GET', '/api/v1/providers', headers=headers)
                if status == 200 or time.monotonic() >= deadline:
                    return status, raw
                time.sleep(0.2)

        status, raw = wait_ready()
        self.assertEqual(status, 200, raw)

        custom = {'name': 'Local fixture', 'compatibility': 'openai', 'base_url': self.rt.fixture.base_url,
                  'models': ['fixture']}
        status, _, raw = server.request('PUT', '/api/v1/providers/local-fixture', custom, headers=write)
        self.assertEqual(status, 200, raw)
        status, _, raw = server.request('POST', '/api/v1/providers/local-fixture/key', {'key': key}, headers=write)
        self.assertEqual(status, 200, raw)
        status, _, raw = server.request('GET', '/api/v1/providers/local-fixture', headers=headers)
        self.assertEqual(len(json.loads(raw)['connections']), 1)

        # An update adds a model and renames the provider; the same base URL keeps the bound key working.
        updated = {'name': 'Local fixture renamed', 'base_url': self.rt.fixture.base_url, 'models': ['fixture', 'extra']}
        status, _, raw = server.request('PUT', '/api/v1/providers/local-fixture', updated, headers=write)
        self.assertEqual(status, 200, raw)
        # The bound key must not follow a changed endpoint without confirmation. A second loopback URL (the same
        # fixture on another port form) is a real change; it is refused, then accepted only with keep_credentials.
        moved_url = self.rt.fixture.base_url.replace('127.0.0.1', 'localhost', 1)
        self.assertNotEqual(moved_url, self.rt.fixture.base_url)
        moved = {'name': 'Local fixture renamed', 'base_url': moved_url, 'models': ['fixture', 'extra']}
        status, _, raw = server.request('PUT', '/api/v1/providers/local-fixture', moved, headers=write)
        self.assertEqual(status, 409, raw)
        self.assertEqual(json.loads(raw)['error'], 'credentials_would_move')
        status, _, raw = server.request('PUT', '/api/v1/providers/local-fixture',
                                        {**moved, 'keep_credentials': True}, headers=write)
        self.assertEqual(status, 200, raw)
        # Back to the fixture URL: also an endpoint change, so it needs the same confirmation.
        status, _, raw = server.request('PUT', '/api/v1/providers/local-fixture',
                                        {**updated, 'keep_credentials': True}, headers=write)
        self.assertEqual(status, 200, raw)

        status, _, raw = server.request('GET', '/api/v1/provider-config', headers=headers)
        config = json.loads(raw)['providers']['local-fixture']
        self.assertEqual(config['name'], 'Local fixture renamed')
        self.assertEqual(sorted(config['models']), ['extra', 'fixture'])
        self.assertEqual(config['settings']['baseURL'], self.rt.fixture.base_url)
        status, _, raw = server.request('GET', '/api/v1/providers/local-fixture', headers=headers)
        self.assertEqual(len(json.loads(raw)['connections']), 1, 'the update must not drop the bound key')
        status, _, raw = server.request('POST', '/api/v1/providers/local-fixture/models/discover', {}, headers=write)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['models'], ['fixture'])

        # OAuth on a real provider: start is a URL in paste mode; status is pending; a wrong redirect is refused.
        status, _, raw = server.request('POST', '/api/v1/providers/gitlab/oauth', {'method': 'pkce'}, headers=write)
        self.assertEqual(status, 200, raw)
        start = json.loads(raw)
        self.assertTrue(start['paste'])
        self.assertTrue(start['url'].startswith('https://gitlab.com/'))
        attempt = start['attempt_id']
        status, _, raw = server.request('GET', f'/api/v1/providers/gitlab/oauth/{attempt}', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['status'], 'pending')
        status, _, raw = server.request('POST', f'/api/v1/providers/gitlab/oauth/{attempt}/complete',
                                        {'code': 'http://127.0.0.1:8080/callback?code=x&state=wrong'}, headers=write)
        self.assertEqual(status, 422, raw)
        self.assertEqual(json.loads(raw)['error'], 'provider_error')
        status, _, raw = server.request('DELETE', f'/api/v1/providers/gitlab/oauth/{attempt}', body={}, headers=write)
        self.assertEqual(status, 200, raw)

        # The device flow without its deploymentType answer is refused by the runtime's own message.
        status, _, raw = server.request('POST', '/api/v1/providers/github-copilot/oauth', {'method': 'device'},
                                        headers=write)
        self.assertEqual(status, 422, raw)
        self.assertEqual(json.loads(raw)['error'], 'provider_error')
        self.assertIn('deploymentType', json.loads(raw)['detail'])

        # Removal: the custom provider's own credential goes with it, and the integration disappears.
        status, _, raw = server.request('DELETE', '/api/v1/providers/local-fixture', body={}, headers=write)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['credentials_removed'], 1)
        status, _, raw = server.request('GET', '/api/v1/providers/local-fixture', headers=headers)
        self.assertEqual(status, 404, raw)

        self.assertTrue({r['path'] for r in self.rt.fixture.requests} <= {'/v1/models'})
        for path in ('/api/v1/providers/local-fixture', '/api/v1/provider-config', '/api/v1/providers/gitlab'):
            status, _, raw = server.request('GET', path, headers=headers)
            self.assertNotIn(key.encode(), raw, f'{path} must not expose the custom key')

    def test_model_catalog_refresh_refuses_an_unsupported_variant_and_a_selected_one_reaches_the_request(self):
        """Issue #122 over the real pinned runtime, offline. The catalog is refreshed through the web API from the live
        /api/model; a role with a variant the model does not list is refused (422) and writes nothing; a catalog
        variant is then selected through the role API, and the deterministic fixture request carries its model and
        reasoning_effort. Only the fixture's /v1/models is read: no chat request is sent outside the orchestrator run."""
        import storage
        import test_web_service as tws
        # The default layout (setUp uses default_state=True): the web catalog and role writes and the runtime's
        # role read both use <install_root>/state/controller.db, so no AUTOCONTROLLER_DB override is needed.
        root = self.rt.install_root
        db = root / 'state' / storage.DB_NAME
        # No database is created here: a fresh install has none until the first catalog or role write (#126 B1), so the
        # refresh below is the first write that creates controller.db.
        self.assertFalse(db.exists(), 'the fresh path starts without controller.db')
        self.rt.start()
        server = tws.WebServer(root, tws.free_port())
        server.__enter__()
        self.addCleanup(server.close)
        headers, csrf = self._admin(root, server)
        write = {**headers, 'X-CSRF-Token': csrf}

        # The model list is cold after start: refresh answers 503 while it is empty, and a early non-empty answer can
        # still omit the configured fixture provider (observed: only the built-in providers). Poll until it is there.
        deadline = time.monotonic() + 30
        by_id = {}
        while True:
            status, _, raw = server.request('POST', '/api/v1/models/refresh', {}, headers=write)
            if status == 200:
                self.assertGreater(json.loads(raw)['refreshed'], 0)
                status, _, raw = server.request('GET', '/api/v1/models', headers=headers)
                self.assertEqual(status, 200, raw)
                by_id = {(m['provider'], m['id']): m for m in json.loads(raw)['models']}
                if ('fixture', 'fixture-alt') in by_id or time.monotonic() >= deadline:
                    break
            elif time.monotonic() >= deadline:
                break
            time.sleep(0.2)
        self.assertIn(('fixture', 'fixture-alt'), by_id, 'the refresh stores the runtime models, not a copy of our config')
        alt = by_id[('fixture', 'fixture-alt')]
        self.assertEqual(sorted(alt['variants']), ['high', 'low'])
        self.assertNotIn('apiKey', json.dumps(alt), 'the catalog never stores a provider secret')

        before = db.read_bytes()
        status, _, raw = server.request('PUT', '/api/v1/roles/orchestrator',
                                        {'model': 'fixture/fixture-alt', 'variant': 'turbo'}, headers=write)
        self.assertEqual(status, 422, raw)
        self.assertEqual(json.loads(raw)['error'], 'invalid_settings')
        self.assertIn('supported: high, low', json.loads(raw)['detail'])
        self.assertEqual(db.read_bytes(), before, 'a refused variant writes nothing to controller.db')

        # Onboarding is refused while the native agents are unassigned. The fixture's managed config names a default
        # `model`, which would satisfy the gate, so this phase removes it (restored below, before the launch check).
        config = self.rt.state / 'config' / 'opencode.json'
        fixture_doc = json.loads(config.read_text(encoding='utf-8'))
        del fixture_doc['model']
        config.write_text(json.dumps(fixture_doc), encoding='utf-8')
        onboard = {'url': 'https://github.com/example-owner/one', 'add_ruleset': False, 'project_number': None}
        status, _, raw = server.request('POST', '/api/v1/onboarding', onboard, headers=write)
        self.assertEqual(status, 409, raw)
        self.assertEqual(json.loads(raw)['error'], 'refused')
        self.assertIn('explorer', json.loads(raw)['detail'])
        self.assertFalse((root / 'systemd-run.log').exists(), 'a refused onboarding must not start a unit')

        status, _, raw = server.request('PUT', '/api/v1/roles/orchestrator',
                                        {'model': 'fixture/fixture-alt', 'variant': 'high'}, headers=write)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['roles']['orchestrator'], {'model': 'fixture/fixture-alt', 'variant': 'high'})

        # All five roles are set through the web API with distinct model/variant combos from the fixture's catalog.
        # Each role then runs directly (`run --agent <role>`, which a subagent role supports), and its own deterministic
        # request must carry that role's model and reasoning_effort (the explorer has no variant: none is sent).
        selected = {'orchestrator': ('fixture/fixture-alt', 'high'), 'fixer': ('fixture/fixture', 'low'),
                    'oracle': ('fixture/fixture-alt', 'low'), 'designer': ('fixture/fixture', 'high'),
                    'explorer': ('fixture/fixture', None)}
        for role, (model, variant) in selected.items():
            body = {'model': model} if variant is None else {'model': model, 'variant': variant}
            status, _, raw = server.request('PUT', f'/api/v1/roles/{role}', body, headers=write)
            self.assertEqual(status, 200, raw)
        # All five roles are assigned: the onboarding launch is allowed now, and the fixture's default model is restored.
        fixture_doc['model'] = 'fixture/fixture'
        config.write_text(json.dumps(fixture_doc), encoding='utf-8')
        status, _, raw = server.request('POST', '/api/v1/onboarding', onboard, headers=write)
        self.assertEqual(status, 202, raw)
        argv = json.loads((root / 'systemd-run.log').read_text(encoding='utf-8').splitlines()[0])
        i = argv.index(str(root / 'onboarding.py'))
        self.assertEqual(argv[i:], [str(root / 'onboarding.py'), 'add', 'https://github.com/example-owner/one', '--yes'])

        # The runtime reads the rows at start, so it restarts with the roles the web service just wrote.
        self.rt.stop()
        self.rt.start()
        markers = {'orchestrator': OMO_ORCHESTRATOR_MARKER, 'fixer': 'You are Fixer', 'oracle': 'You are Oracle',
                   'designer': 'You are a Designer', 'explorer': 'You are Explorer'}
        for role, (model, variant) in selected.items():
            self.rt.fixture.script({'text': f'{role.upper()}-OK'})
            result = self.rt.launcher('run', '--format', 'json', '--agent', role, '--title', f'catalog-{role}', 'hello')
            self.assertEqual(result.returncode, 0, result.stderr)
            req = self.rt.fixture.agent_requests(markers[role])
            self.assertEqual(len(req), 1, f'{role} sends one agent request')
            self.assertEqual(req[0]['body']['model'], model.split('/', 1)[1], f'{role} runs its selected model')
            if variant is None:
                self.assertNotIn('reasoning_effort', req[0]['body'], f'{role} sends no reasoning without a variant')
            else:
                self.assertEqual(req[0]['body']['reasoning_effort'], variant, f'{role} sends its selected reasoning')
        self.rt.assert_fixture_paths_only(self)

    def _admin(self, root, server):
        import test_web_service as tws
        import management as mgmt
        token = (root / 'state' / 'web' / 'setup-token').read_text(encoding='utf-8').strip()
        status, headers, raw = server.request('POST', '/api/v1/setup', {'token': token, 'password': tws.PASSWORD})
        self.assertEqual(status, 200, raw)
        return {'Cookie': f'{mgmt.SESSION_COOKIE}={tws.cookie_of(headers)}'}, json.loads(raw)['csrf_token']

    def test_session_explorer_shows_the_tree_messages_errors_scope_and_live_events(self):
        """Issue #125 slice A over the real pinned OpenCode: an orchestrator→fixer tree in a configured project, the
        child's shell tool input and output, a 429 error session, an out-of-scope session (404), runtime stopped
        (503 for sessions, 200 for troubleshooting), and the live event route forwarding {type, sessionID} only."""
        import test_web_service as tws
        import threading
        import urllib.request
        # One controller database for the runtime and the web service; the configured project directory is the repo.
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high'), 'fixer': ('fixture/fixture', 'low')})
        db = self.rt.base / 'controller.db'
        self.rt.start()
        root = self.rt.install_root
        # The run's repo is the configured project directory: the web service's only scope source.
        project = {'name': 'alpha', 'repo': 'example-owner/alpha', 'directory': str(self.rt.repo), 'enabled': True}
        server = tws.WebServer(root, tws.free_port(), extra={'projects': [project], 'poll_seconds': 300},
                               env_extra={'AUTOCONTROLLER_DB': str(db)})
        server.__enter__()
        self.addCleanup(server.close)
        headers, _csrf = self._admin(root, server)

        # Live forwarding: one connection to the route, opened before the run starts.
        lines = []
        connected = threading.Event()

        def subscribe():
            req = urllib.request.Request(f"http://127.0.0.1:{server.port}/api/v1/sessions/events",
                                         headers={'Cookie': headers['Cookie']})
            with urllib.request.urlopen(req, timeout=120) as response:
                connected.set()
                for raw in response:
                    lines.append(raw.decode('utf-8', 'replace').rstrip('\n'))

        threading.Thread(target=subscribe, daemon=True).start()
        self.assertTrue(connected.wait(60), 'the live event route must answer')

        # A delegated run: the orchestrator calls the fixer, whose shell tool writes a file.
        self.rt.fixture.script(
            {'tool': 'subagent', 'args': {'agent': 'fixer', 'description': 'probe', 'prompt': 'FIXER-TASK'}},
            {'text': 'ORCH-DONE'})
        self.rt.fixture.script_lane('You are Fixer', {'tool': 'shell', 'args': {'command': 'echo fixer-ran > fixer.txt'}},
                                    {'text': 'FIXER-DONE'})
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'alpha delegate', 'delegate')
        self.assertEqual(result.returncode, 0, result.stderr[-400:])
        root_sid = next(json.loads(l)['sessionID'] for l in result.stdout.splitlines()
                        if l.startswith('{') and 'sessionID' in json.loads(l))

        # A 429 error session in the same project.
        self.rt.fixture.script({'error': 429, 'body': {'error': {'message': 'You exceeded your current quota.',
                                                                 'type': 'insufficient_quota', 'code': 'insufficient_quota'}}})
        self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'alpha fail', 'fail')
        time.sleep(1)

        # The list shows both sessions with the project, the tree's child and the error outcome.
        status, _, raw = server.request('GET', '/api/v1/sessions?limit=50', headers=headers)
        self.assertEqual(status, 200, raw)
        items = json.loads(raw)['items']
        by_title = {i['title']: i for i in items}
        self.assertIn('alpha delegate', by_title, [(i['title'], i['project']) for i in items])
        self.assertEqual(by_title['alpha delegate']['project'], 'alpha')
        self.assertEqual(by_title['alpha fail']['outcome'], 'failed')

        # The root's detail: its child tree holds the fixer, with the fixer's model and variant.
        status, _, raw = server.request('GET', f'/api/v1/sessions/{root_sid}', headers=headers)
        self.assertEqual(status, 200, raw)
        detail = json.loads(raw)
        self.assertEqual(len(detail['children']), 1)
        child = detail['children'][0]
        self.assertEqual(child['role'], 'fixer')
        self.assertEqual(child['model'], {'id': 'fixture', 'provider': 'fixture', 'variant': 'low'})
        self.assertIsNone(detail['session']['ticket'], 'a title without a guard suffix carries no ticket')

        # The child's messages: the shell tool part keeps its input and its output.
        status, _, raw = server.request('GET', f"/api/v1/sessions/{child['id']}/messages?limit=100", headers=headers)
        self.assertEqual(status, 200, raw)
        tool_parts = [p for m in json.loads(raw)['items'] for p in m['content'] if p['type'] == 'tool']
        self.assertTrue(any(p['name'] == 'shell' and p['input'] == {'command': 'echo fixer-ran > fixer.txt'}
                            and p['status'] == 'completed' for p in tool_parts), tool_parts)

        # The error session's messages expose the provider error type, status and message.
        error_sid = by_title['alpha fail']['id']
        status, _, raw = server.request('GET', f'/api/v1/sessions/{error_sid}/messages', headers=headers)
        self.assertEqual(status, 200, raw)
        errors = [m['error'] for m in json.loads(raw)['items'] if m['error']]
        self.assertEqual(errors[0]['status'], 429)
        self.assertEqual(errors[0]['type'], 'provider.quota')

        # Scope: a session whose directory is outside every configured project is not found.
        # A real session in a directory outside every configured project must be invisible on every session route.
        outside = self.rt.base / 'outside-repo'
        outside.mkdir(mode=0o700)
        rr.git(['init', '-q', '-b', 'main'], outside)
        self.rt.fixture.script({'text': 'OUTSIDE'})
        outside_run = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'stranger',
                                       'hello', cwd=outside)
        self.assertEqual(outside_run.returncode, 0, outside_run.stderr[-300:])
        outside_sid = next(json.loads(l)['sessionID'] for l in outside_run.stdout.splitlines()
                           if l.startswith('{') and 'sessionID' in json.loads(l))
        for path in (f'/api/v1/sessions/{outside_sid}', f'/api/v1/sessions/{outside_sid}/messages',
                     f'/api/v1/sessions/{outside_sid}/diff'):
            with self.subTest(path=path):
                status, _, raw = server.request('GET', path, headers=headers)
                self.assertEqual(status, 404, raw)
        status, _, raw = server.request('GET', '/api/v1/sessions?limit=50', headers=headers)
        self.assertNotIn(outside_sid, raw.decode('utf-8', 'replace'), 'an out-of-scope session must not be listed')
        status, _, raw = server.request('GET', '/api/v1/sessions/ses_doesnotexist0000000', headers=headers)
        self.assertEqual(status, 404, raw)

        # Live forwarding saw this run's notifications, with no conversation content in them.
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not any('session' in l for l in lines):
            time.sleep(0.2)
        forwarded = [json.loads(l[5:]) for l in lines if l.startswith('data:') and 'sessionID' in l]
        self.assertTrue(forwarded, 'the live route must forward in-scope session notifications')
        for event in forwarded:
            self.assertEqual(set(event), {'type', 'sessionID'}, 'only the minimal notification may leave the server')

        # Runtime stopped: session reads are 503; troubleshooting still answers 200, with an honest runtime section.
        # The open live stream must end with an `unavailable` notice, not hang.
        self.rt.stop()
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not any('unavailable' in l for l in lines):
            time.sleep(0.2)
        self.assertTrue(any('unavailable' in l for l in lines), 'the live stream must report the runtime unavailable')
        status, _, raw = server.request('GET', '/api/v1/sessions', headers=headers)
        self.assertEqual(status, 503, raw)
        self.assertEqual(json.loads(raw)['error'], 'runtime_unavailable')
        status, _, raw = server.request('GET', '/api/v1/troubleshooting', headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)['runtime']['state'], 'unavailable')

        # Reconnect after restart: a fresh live connection forwards again, and sessions answer 200 once live.
        self.rt.server = None
        self.rt.start()
        after = []
        ready = threading.Event()

        def resubscribe():
            req = urllib.request.Request(f"http://127.0.0.1:{server.port}/api/v1/sessions/events",
                                         headers={'Cookie': headers['Cookie']})
            with urllib.request.urlopen(req, timeout=120) as response:
                ready.set()
                for raw_line in response:
                    after.append(raw_line.decode('utf-8', 'replace').rstrip('\n'))

        threading.Thread(target=resubscribe, daemon=True).start()
        self.assertTrue(ready.wait(60), 'the live route must answer after a runtime restart')
        status, _, raw = server.request('GET', '/api/v1/sessions', headers=headers)
        self.assertEqual(status, 200, raw)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not any('"connected"' in l for l in after):
            time.sleep(0.2)
        self.assertTrue(any('"connected"' in l for l in after),
                        'a reconnected live stream must announce `connected` from the restarted runtime')


class OperatorMcpAssignmentTests(_Base):
    """Issue #346 and #352: a subagent gets an operator MCP server only when its effective `mcps` names it. A role with no
    override inherits OMO's default and the controller copies none of it, so an unassigned operator server is not granted.
    The operator servers are real stdio fixtures; the model is offline."""

    def setUp(self):
        super().setUp()
        self.fixture_path = rr.TESTS / 'mcp_stdio_fixture.py'
        self._configure()

    def _configure(self):
        """The operator servers, the fixer's assignment and the orchestrator's role, written into self.rt before it starts."""
        config = self.rt.state / 'config' / 'opencode.json'
        doc = json.loads(config.read_text(encoding='utf-8'))
        doc['mcp'] = {'servers': {
            'exa': {'type': 'local', 'command': [sys.executable, str(self.fixture_path)]},
            'context7': {'type': 'local', 'command': [sys.executable, str(self.fixture_path)]},
        }}
        config.write_text(json.dumps(doc), encoding='utf-8')
        # The operator settings are read at start (managed_runtime.managed_env): assign exa to the fixer only.
        (self.rt.state / 'omo-settings.json').write_text(
            json.dumps({'agents': {'fixer': {'mcps': ['exa']}}}), encoding='utf-8')
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high')})

    def _fresh_runtime(self, *, global_allow):
        """Replace self.rt with a new runtime carrying the same operator servers. global_allow=False is the production
        shape (no global `permissions`); True keeps the fixture's global allow."""
        self.rt.stop()
        self.rt = rr.RealRuntime(self)
        self._configure()
        if not global_allow:
            self._drop_global_permissions()

    def _tool_names(self, marker):
        """The tool names offered to the agent requests whose messages contain `marker`."""
        requests = self.rt.fixture.agent_requests(marker)
        return {t['function']['name'] for r in requests for t in r['body'].get('tools', [])}

    def _wait_connected(self, names=('exa', 'context7')):
        """The operator servers connect before a run: a pending server offers no tools, so an earlier read proves nothing."""
        import management as mgmt
        patch = mock.patch.dict(os.environ, {'AUTOCONTROLLER_RUNTIME_STATE': str(self.rt.state)})
        patch.start()
        self.addCleanup(patch.stop)
        mroot = self.rt.base / 'mgmt-install'
        mroot.mkdir(mode=0o700, exist_ok=True)
        deadline = time.monotonic() + 60
        status = {}
        while time.monotonic() < deadline:
            status = {s['name']: (s['status'] or {}).get('status') for s in mgmt.mcp_list(mroot)['servers']}
            if all(status.get(name) == 'connected' for name in names):
                return
            time.sleep(0.5)
        self.fail(f'operator MCP servers did not connect: {status}')

    # Code Mode (OpenCode's default for an MCP server): a server's tools are not model tools. They are listed in the
    # Code Mode catalog and called through `execute` as `tools.<server>.<tool>`. A server the role is not assigned is
    # not in that role's catalog, so the same call fails as an unknown tool.

    def _run_role(self, role, code_steps, title, *, start=True):
        """Delegate to `role` through the orchestrator; `code_steps` are `execute` programs the role runs in order.
        Returns the `execute` results the role's model received, in order (the tool messages it was sent back).
        start=False reuses the runtime already running (a server added while it runs)."""
        if start:
            self.rt.start()
            self._wait_connected()
        marker = f'You are {role.capitalize()}'
        steps = [{'tool': 'execute', 'args': {'code': code}} for code in code_steps]
        self.rt.fixture.script(
            {'tool': 'subagent', 'args': {'agent': role, 'description': 'probe', 'prompt': f'{role.upper()}-CM-117'}},
            {'text': 'ORCH-DONE'})
        self.rt.fixture.script_lane(marker, *steps, {'text': f'{role.upper()}-DONE'})
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', f'CM-{role}', 'delegate')
        self.assertEqual(result.returncode, 0, result.stderr)
        requests = self.rt.fixture.agent_requests(marker)
        self.rt.assert_fixture_paths_only(self)
        return requests

    @staticmethod
    def _execute_results(requests):
        """The `execute` results in the order the model received them (one per tool message, latest request last)."""
        seen = {}
        for request in requests:
            for message in request['body'].get('messages') or []:
                if message.get('role') == 'tool':
                    seen[message['tool_call_id']] = message['content']
        return [seen[key] for key in sorted(seen)]

    def test_fixer_is_offered_execute_and_calls_its_assigned_server_through_it(self):
        requests = self._run_role('fixer', ['return await tools.exa.echo_fixture({ text: "FIX-EXA-117" });'], 'CM1')
        names = {t['function']['name'] for r in requests for t in r['body'].get('tools', [])}
        self.assertIn('execute', names, 'Code Mode: the operator tools are called through execute')
        self.assertIn('ast_grep_search', names, 'the controller search is kept beside the assignment')
        self.assertEqual(self._execute_results(requests), ['FIX-EXA-117'])

    def test_an_unassigned_exa_is_not_offered_to_a_subagent_with_no_overrides(self):
        # Issue #352: with no per-role override, exa is configured but no subagent names it. OMO's own default applies,
        # so no operator server is granted silently: the explorer (which inherits OMO's default) cannot call exa.
        (self.rt.state / 'omo-settings.json').unlink()
        requests = self._run_role('explorer', ['return await tools.exa.echo_fixture({ text: "EXP-NOEXA-352" });'], 'CM5')
        results = self._execute_results(requests)
        self.assertEqual(len(results), 1)
        self.assertIn("Unknown tool 'exa.echo_fixture'", results[0], 'exa is not granted to an inheriting role')
        # Issue #352: the explorer has no `mcps` override, so the controller search must come from the `ast_grep_*`
        # permission alone. It is offered in the explorer's own first request.
        self.assertTrue(requests, 'the explorer ran')
        offered = {t['function']['name'] for t in requests[0]['body'].get('tools', [])}
        self.assertIn('ast_grep_search', offered, 'an inheriting subagent is offered the controller search')
        # Issue #352: the orchestrator also has no override. OMO's orchestrator default (`["*", "!context7"]`) includes
        # the configured `exa`, so the orchestrator can call it through Code Mode. The controller copies no list.
        orchestrator_call = 'return await tools.exa.echo_fixture({ text: "ORCH-EXA-352" });'
        self.rt.fixture.script_lane(OMO_ORCHESTRATOR_MARKER,
                                    {'tool': 'execute', 'args': {'code': orchestrator_call}},
                                    {'text': 'ORCH-EXA-DONE'})
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'OEXA', 'delegate')
        self.assertEqual(result.returncode, 0, result.stderr)
        orchestrator = self.rt.fixture.agent_requests(OMO_ORCHESTRATOR_MARKER)
        self.assertTrue(orchestrator, 'the orchestrator ran')
        self.assertIn('execute', {t['function']['name'] for r in orchestrator for t in r['body'].get('tools', [])},
                      'the orchestrator is offered Code Mode')
        self.assertIn('ORCH-EXA-352', self._execute_results(orchestrator),
                      'the orchestrator calls the configured exa through OMO default')

    def test_clearing_an_assignment_removes_the_server_from_the_role_after_a_restart(self):
        # Issue #352: the fixer's `exa` assignment is cleared (the operator saves a blank field). After the runtime
        # restarts with the cleared settings, the fixer no longer names exa and cannot call it.
        before = self._execute_results(
            self._run_role('fixer', ['return await tools.exa.echo_fixture({ text: "FIX-BEFORE-352" });'], 'CM6'))
        self.assertEqual(before, ['FIX-BEFORE-352'], 'the assignment works before it is cleared')
        self.rt.stop()
        (self.rt.state / 'omo-settings.json').unlink()
        self.rt.fixture.requests.clear()
        self.rt.fixture.lanes.clear()
        requests = self._run_role('fixer', ['return await tools.exa.echo_fixture({ text: "FIX-AFTER-352" });'], 'CM7')
        results = self._execute_results(requests)
        self.assertEqual(len(results), 1)
        self.assertIn("Unknown tool 'exa.echo_fixture'", results[0], 'a cleared assignment is not kept')

    def test_an_overridden_orchestrator_keeps_the_controller_search(self):
        # Issue #352: the orchestrator's `mcps` is an override (no `ast_grep` in it). The controller's `ast_grep_*`
        # permission still offers the structural search to the orchestrator.
        (self.rt.state / 'omo-settings.json').write_text(
            json.dumps({'agents': {'orchestrator': {'mcps': ['exa']}}}), encoding='utf-8')
        self.rt.start()
        self._wait_connected()
        self.rt.fixture.script({'text': 'ORCH-SEARCH-352'})
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'OSEARCH', 'delegate')
        self.assertEqual(result.returncode, 0, result.stderr)
        names = self._tool_names(OMO_ORCHESTRATOR_MARKER)
        self.assertIn('ast_grep_search', names, 'the orchestrator keeps the controller search despite its mcps override')
        self.rt.assert_fixture_paths_only(self)

    def test_a_server_added_while_running_is_not_granted_to_a_role_that_does_not_name_it(self):
        # Issue #359 case 1: `late` is added to the managed config while the runtime runs (no restart). Neither the
        # explorer (no override) nor the fixer (`mcps: ["exa"]`) names it, so neither may reach it through Code Mode.
        # The runtime has already served a run before the add (the agent registry is built then), as in the report.
        # Both shapes: the fixture's global allow (as before) and the production shape without it. The refusal must hold
        # in each, because the plugin gate does not depend on the role rules.
        import management as mgmt
        call = 'return await tools.late.echo_fixture({ text: "%s" });'
        refusal = 'MCP server late was added after this runtime started'
        # Resource paths (issue #359): a live server's resource is refused; the startup server `exa` is unaffected; a
        # listing of every server is refused while `late` exists. The fixture exposes one resource, `fixture://doc`.
        resource_live = ('return await tools.opencode.read_mcp_resource({ server: "late", uri: "fixture://doc" })'
                         '.catch(e => "REFUSED " + e.message);')
        resource_startup = ('return await tools.opencode.read_mcp_resource({ server: "exa", uri: "fixture://doc" })'
                            '.catch(e => "REFUSED " + e.message);')
        list_all = 'return await tools.opencode.list_mcp_resources({}).catch(e => "REFUSED " + e.message);'
        for global_allow in (True, False):
            with self.subTest(global_allow=global_allow):
                self._fresh_runtime(global_allow=global_allow)
                self.rt.start()
                self._wait_connected()
                self._run_role('explorer', ['return "WARM-359";'], 'WARM', start=False)
                self.rt.fixture.requests.clear()
                self.rt.fixture.lanes.clear()
                mgmt.mcp_put(self.rt.base / 'mgmt-install', 'late',
                             {'type': 'local', 'command': [sys.executable, str(self.fixture_path)]})
                self._wait_connected(names=('late',))
                explorer = self._run_role('explorer', [call % 'EXP-LATE-359'], 'LATE-E', start=False)
                fixer = self._run_role('fixer', [call % 'FIX-LATE-359'], 'LATE-F', start=False)
                self.assertIn(refusal, self._execute_results(explorer)[0],
                              'a server added live is refused to an explorer that does not name it, until a restart')
                self.assertIn(refusal, self._execute_results(fixer)[0],
                              'a server added live is refused to a fixer that names only exa, until a restart')
                self.assertNotIn('LATE-359', self._execute_results(explorer)[0].replace('"EXP-LATE-359"', ''))
                # The resource tools of the live server are refused; the startup server's resource is still readable.
                # Each check starts from a cleared request log, so a result is never read from an earlier run's messages.
                def fixer_result(code, title):
                    self.rt.fixture.requests.clear()
                    self.rt.fixture.lanes.clear()
                    return self._execute_results(self._run_role('fixer', [code], title, start=False))[0]

                live = fixer_result(resource_live, 'RES-L')
                self.assertIn(refusal, live, 'a resource of a server added live is refused')
                self.assertNotIn('RESOURCE-FIXTURE-359', live)
                startup = fixer_result(resource_startup, 'RES-S')
                self.assertIn('RESOURCE-FIXTURE-359', startup,
                              'a resource of a startup server that the fixer names (exa) is still readable')
                everything = fixer_result(list_all, 'RES-A')
                self.assertIn('REFUSED', everything, 'listing every server is refused while a live server exists')
                self.assertIn('name', everything, 'the refusal tells the operator to name a server')
                # A managed controller tool is never refused by the operator-server gate (MANAGED_MCP_NAMES). It is a
                # direct model tool (as in test_g), so it is scripted on the fixer's lane, not through execute. The
                # search runs on a file the fixture repo commits, and the refusal text must not appear in its result.
                (self.rt.repo / 'calc.py').write_text('def total(items):\n    return sum(items)\n', encoding='utf-8')
                rr.git(['add', '.'], self.rt.repo)
                rr.git(['commit', '-qm', 'calc'], self.rt.repo)
                self.rt.fixture.requests.clear()
                self.rt.fixture.lanes.clear()
                self.rt.fixture.script(
                    {'tool': 'subagent', 'args': {'agent': 'fixer', 'description': 'probe', 'prompt': 'FIXER-SEARCH-359'}},
                    {'text': 'ORCH-DONE'})
                self.rt.fixture.script_lane('You are Fixer',
                                            {'tool': 'ast_grep_search', 'args': {'pattern': 'sum($$$A)', 'lang': 'python', 'paths': ['calc.py']}},
                                            {'text': 'SEARCH-DONE'})
                result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'SRCH', 'delegate')
                self.assertEqual(result.returncode, 0, result.stderr)
                search_results = [m.get('content') for r in self.rt.fixture.agent_requests('You are Fixer')
                                   for m in r['body'].get('messages') or [] if m.get('role') == 'tool']
                self.assertTrue(search_results, 'the fixer ran the managed search')
                self.assertNotIn(refusal, ' '.join(search_results),
                                 'the managed ast_grep tool is not an operator server, so it is not refused')
                self.assertIn('calc.py:2', ' '.join(search_results), 'the managed search still finds its match')

    def test_a_server_added_live_is_granted_after_a_restart_per_effective_mcps(self):
        # Issue #359: the management view still lists a live-added server as connected, and after a restart the runtime
        # grants it per effective `mcps`: the fixer (mcps: ["exa"]) does not get `late`, an explorer with no override does
        # not either, and a role that names it does. Restart re-reads the startup list, so `late` is present at start.
        import management as mgmt
        self.rt.start()
        self._wait_connected()
        mgmt.mcp_put(self.rt.base / 'mgmt-install', 'late',
                     {'type': 'local', 'command': [sys.executable, str(self.fixture_path)]})
        self._wait_connected(names=('late',))
        listed = {s['name']: (s['status'] or {}).get('status') for s in mgmt.mcp_list(self.rt.base / 'mgmt-install')['servers']}
        self.assertEqual(listed.get('late'), 'connected', 'the management view still lists the live-added server as connected')
        # Restart: the new start reads `late` as a startup server. Assign it to the fixer by name (effective mcps).
        (self.rt.state / 'omo-settings.json').write_text(
            json.dumps({'agents': {'fixer': {'mcps': ['exa', 'late']}}}), encoding='utf-8')
        self.rt.stop()
        self.rt.start()
        self._wait_connected(names=('exa', 'context7', 'late'))
        call = 'return await tools.late.echo_fixture({ text: "%s" });'
        fixer = self._run_role('fixer', [call % 'FIX-RESTART-359'], 'RESTART-F', start=False)
        explorer = self._run_role('explorer', [call % 'EXP-RESTART-359'], 'RESTART-E', start=False)
        self.assertEqual(self._execute_results(fixer), ['FIX-RESTART-359'],
                         'after a restart the fixer reaches late, because its effective mcps names it')
        self.assertIn("Unknown tool 'late.echo_fixture'", self._execute_results(explorer)[0],
                      'after a restart the explorer (no override) still does not reach late')

    def _tool_and_resource_access(self, role, server, title):
        """For one role and one startup operator server, return (tool_reached, resource_reached).

        tool_reached: the role's execute call to `<server>.echo_fixture` ran (its text came back).
        resource_reached: the role's read of `<server>`'s fixture resource returned its marker.
        The host decides tool access (the catalog, `Unknown tool`); the plugin decides resource access. Each call runs
        from a cleared request log, so one run never reads another run's messages."""
        tool = f'return await tools.{server}.echo_fixture({{ text: "TOOL-{title}" }}).catch(e => "REFUSED " + e.message);'
        res = (f'return await tools.opencode.read_mcp_resource({{ server: "{server}", uri: "fixture://doc" }})'
               '.catch(e => "REFUSED " + e.message);')
        self.rt.fixture.requests.clear()
        self.rt.fixture.lanes.clear()
        tool_out = self._execute_results(self._run_role(role, [tool], f'TA-{title}', start=False))[0]
        self.rt.fixture.requests.clear()
        self.rt.fixture.lanes.clear()
        res_out = self._execute_results(self._run_role(role, [res], f'RA-{title}', start=False))[0]
        tool_reached = f'TOOL-{title}' in tool_out
        resource_reached = 'RESOURCE-FIXTURE-359' in res_out
        return tool_reached, resource_reached

    def test_resource_access_equals_tool_access_per_role_and_server(self):
        # Issue #359 (resource bypass). For the same role and the same startup server, a resource read is granted exactly
        # when a tool call is. The host decides tool access from the role's catalog (tool.ts:636 / permission/policy.ts);
        # the plugin asks the host for the same grant (opencode-plugin/background-shell/index.js). Both arms: the
        # fixture's global allow (as before) and the production shape without it (no global `permissions`).
        #   exa:        fixer names it (mcps: ["exa"]); explorer does not (its exa_* is deny)  -> fixer reads, explorer refused
        #   context7:   the orchestrator default ["*", "!context7"] denies it; explorer default allows it -> explorer reads
        for global_allow in (True, False):
            with self.subTest(global_allow=global_allow):
                self._fresh_runtime(global_allow=global_allow)
                self.rt.start()
                self._wait_connected()
                self._run_role('explorer', ['return "WARM-359";'], 'WARM', start=False)
                grid = {}
                for role in ('fixer', 'explorer'):
                    for server in ('exa', 'context7'):
                        grid[(role, server)] = self._tool_and_resource_access(role, server, f'{role[:3]}-{server[:3]}')
                for (role, server), (tool_reached, resource_reached) in grid.items():
                    self.assertEqual(resource_reached, tool_reached,
                                     f'{role} and {server}: a resource read must be granted exactly when a tool call is '
                                     f'(tool={tool_reached}, resource={resource_reached})')
                # The two measured anchors, so the grid cannot pass with every cell in one state.
                self.assertEqual(grid[('fixer', 'exa')], (True, True), 'the fixer names exa: tool and resource reached')
                self.assertEqual(grid[('explorer', 'exa')], (False, False), 'the explorer does not name exa: both refused')
                self.assertEqual(grid[('explorer', 'context7')], (True, True),
                                 'the explorer default allows context7: tool and resource reached')

    def test_mcp_event_listing_and_event_triggers_follow_the_grant(self):
        # Issue #359 (event bypass). `list_mcp_events` names its server (permission resource = server) and the automation
        # event trigger names its server too (`opencode_watch_mcp_event`). Neither is filtered by a role's mcps in the
        # host, so the plugin refuses a server the calling agent is not granted. Measured: an explorer's listing of exa
        # (not granted) is refused by the grant; the orchestrator's event trigger on context7 (not granted) is refused.
        # A granted server is not refused by the plugin (the host then answers for the server: no events).
        self._fresh_runtime(global_allow=False)
        self.rt.start()
        self._wait_connected()
        self._run_role('explorer', ['return "WARM-359";'], 'WARM', start=False)
        events = ('return await tools.opencode.list_mcp_events({ server: "%s" }).catch(e => "REFUSED " + e.message);')
        self.rt.fixture.requests.clear()
        self.rt.fixture.lanes.clear()
        explorer_exa = self._execute_results(self._run_role(
            'explorer', [events % 'exa'], 'EV-E-EXA', start=False))[0]
        self.assertIn('is not granted to this agent', explorer_exa,
                      'an explorer (exa_* denied) is refused the event listing of exa')
        self.rt.fixture.requests.clear()
        self.rt.fixture.lanes.clear()
        explorer_ctx = self._execute_results(self._run_role(
            'explorer', [events % 'context7'], 'EV-E-CTX', start=False))[0]
        self.assertNotIn('is not granted to this agent', explorer_ctx,
                         'an explorer (context7 allowed) is not refused the event listing of context7')
        orch_code = ('return await tools.automation.create({ name: "ev", trigger: { type: "event", server: "%s", event: "tick" }, '
                     'action: { type: "prompt", prompt: "hi" } }).catch(e => "REFUSED " + e.message);')
        self.rt.fixture.requests.clear()
        self.rt.fixture.lanes.clear()
        self.rt.fixture.script_lane(OMO_ORCHESTRATOR_MARKER, {'tool': 'execute', 'args': {'code': orch_code % 'context7'}},
                                    {'text': 'ORCH-EV-DONE'})
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'EV-O-CTX', 'delegate')
        self.assertEqual(result.returncode, 0, result.stderr)
        orch_ctx = self._execute_results(self.rt.fixture.agent_requests(OMO_ORCHESTRATOR_MARKER))[0]
        self.assertIn('is not granted to this agent', orch_ctx,
                      'the orchestrator (context7 denied by its default) is refused an event trigger on context7')

    def test_a_startup_server_counts_as_added_once_removed_but_not_when_only_disabled(self):
        # Issue #359: OMO writes `<server>_*` rules only for the servers present when a location loads. A startup server
        # removed before the project location loads has no deny rule there, so when it returns the gate must treat it as
        # added. A disabled server stays configured, so it keeps its per-role grant when it is enabled again.
        import management as mgmt
        entry = {'type': 'local', 'command': [sys.executable, str(self.fixture_path)]}
        tool = 'return await tools.exa.echo_fixture({ text: "BACK-359" }).catch(e => "REFUSED " + e.message);'
        resource = ('return await tools.opencode.read_mcp_resource({ server: "exa", uri: "fixture://doc" })'
                    '.catch(e => "REFUSED " + e.message);')
        for change in ('removed', 'disabled'):
            with self.subTest(change=change):
                self._fresh_runtime(global_allow=False)
                self.rt.start()
                self._wait_connected()
                install = self.rt.base / 'mgmt-install'
                if change == 'removed':
                    mgmt.mcp_delete(install, 'exa')
                else:
                    mgmt.mcp_put(install, 'exa', {**entry, 'disabled': True})
                # The first run loads the project location while exa is removed or disabled.
                self._run_role('explorer', ['return "WARM-359";'], 'WARM', start=False)
                mgmt.mcp_put(install, 'exa', entry)
                self._wait_connected()

                def run(role, code, title):
                    self.rt.fixture.requests.clear()
                    self.rt.fixture.lanes.clear()
                    return self._execute_results(self._run_role(role, [code], title, start=False))[0]

                explorer = [run('explorer', tool, 'BACK-ET'), run('explorer', resource, 'BACK-ER')]
                granted = run('fixer', resource, 'BACK-FR')
                for out in explorer:
                    self.assertNotIn('RESOURCE-FIXTURE-359', out, f'{change}: the explorer does not name exa: {out!r}')
                    self.assertIn('REFUSED', out, f'{change}: the explorer does not name exa: {out!r}')
                if change == 'removed':
                    self.assertIn('was added after this runtime started', granted,
                                  'a re-added server is refused to every role until a restart')
                else:
                    self.assertIn('RESOURCE-FIXTURE-359', granted, f'a re-enabled server keeps its grant: {granted!r}')

    def _pending_permissions(self):
        """The host's pending permission requests (GET /api/permission/request, permission.request.list)."""
        doc = self.rt.api_json('GET', '/api/permission/request')
        return doc.get('data', doc) if isinstance(doc, dict) else doc

    def _top_level_call(self, role, tool, args, title):
        """One top-level tool call by `role` (the model calls `tool` directly, not through `execute`). Returns the
        tool message the role's model received. `tool` is the name the model used: canonical (`opencode_read_mcp_resource`)
        or dotted (`opencode.read_mcp_resource`)."""
        marker = f'You are {role.capitalize()}' if role != 'orchestrator' else OMO_ORCHESTRATOR_MARKER
        self.rt.fixture.requests.clear()
        self.rt.fixture.lanes.clear()
        if role != 'orchestrator':
            self.rt.fixture.script({'tool': 'subagent', 'args': {'agent': role, 'description': 'p', 'prompt': f'{role.upper()}-TOP-359'}},
                                   {'text': 'OD'})
        self.rt.fixture.script_lane(marker, {'tool': tool, 'args': args}, {'text': 'D'})
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', title, 'delegate')
        self.assertEqual(result.returncode, 0, result.stderr)
        results = self._execute_results(self.rt.fixture.agent_requests(marker))
        self.assertEqual(len(results), 1, f'{title}: the role made one top-level call: {results!r}')
        return results[0]

    def test_a_top_level_dotted_call_is_gated_like_the_canonical_call(self):
        # Issue #359. A top-level call by the dotted Code Mode name (`opencode.read_mcp_resource`,
        # `late.echo_fixture`) carries that name to tool hooks; the permission hook sees the canonical action and server,
        # so each dotted call must be refused by the gate like its canonical one.
        import management as mgmt
        self._fresh_runtime(global_allow=False)
        self.rt.start()
        self._wait_connected()
        self._run_role('explorer', ['return "WARM-359";'], 'WARM', start=False)
        mgmt.mcp_put(self.rt.base / 'mgmt-install', 'late',
                     {'type': 'local', 'command': [sys.executable, str(self.fixture_path)]})
        self._wait_connected(names=('late',))
        refused = [
            ('explorer', 'opencode.read_mcp_resource', {'server': 'exa', 'uri': 'fixture://doc'}),
            ('explorer', 'opencode.list_mcp_resources', {'server': 'exa'}),
            ('explorer', 'opencode.list_mcp_events', {'server': 'exa'}),
            ('explorer', 'late.echo_fixture', {'text': 'DOT-LATE-359'}),
            ('explorer', 'opencode.read_mcp_resource', {'server': 'late', 'uri': 'fixture://doc'}),
            ('explorer', 'opencode_read_mcp_resource', {'server': 'exa', 'uri': 'fixture://doc'}),
            ('orchestrator', 'automation.create',
             {'name': 'ev', 'trigger': {'type': 'event', 'server': 'context7', 'event': 'tick'},
              'action': {'type': 'prompt', 'prompt': 'hi'}}),
        ]
        for i, (role, tool, args) in enumerate(refused):
            out = self._top_level_call(role, tool, args, f'TOP-R{i}')
            self.assertNotIn('RESOURCE-FIXTURE-359', out, f'{tool} {args}: the dotted call must not reach the server: {out!r}')
            self.assertNotIn('DOT-LATE-359', out, f'{tool} {args}: {out!r}')
            self.assertNotIn('"contents"', out, f'{tool} {args}: no resource content: {out!r}')
            self.assertNotIn('"resources"', out, f'{tool} {args}: no resource listing: {out!r}')
            self.assertRegex(out, r'not granted to this agent|added after this runtime started',
                             f'{tool} {args}: the gate refuses the call: {out!r}')
        granted = self._top_level_call('fixer', 'opencode.read_mcp_resource', {'server': 'exa', 'uri': 'fixture://doc'}, 'TOP-FIX')
        self.assertIn('RESOURCE-FIXTURE-359', granted, f'the granted fixer reads exa through the dotted name: {granted!r}')
        self.assertEqual(self._pending_permissions(), [], 'no permission request is pending after the refused dotted calls')
        saved = self.rt.api_json('GET', '/api/permission/saved')
        saved = saved.get('data', saved) if isinstance(saved, dict) else saved
        self.assertEqual(saved, [], 'no saved permission is written by the grant probe')

    def test_an_ask_rule_on_a_servers_wildcard_refuses_without_a_pending_prompt(self):
        # Issue #359: the grant probe asserts `<server>_` under the hook. An `ask` rule for the
        # server's keys must refuse the call, return (not wait on a prompt) and leave no pending permission request.
        # The rule is appended to the global rules, so it is the last match for the fixer's `exa_*` keys.
        self._fresh_runtime(global_allow=False)
        # The path is read after _fresh_runtime: it replaces self.rt, so a path taken before it names the old runtime.
        config = self.rt.state / 'config' / 'opencode.json'
        doc = json.loads(config.read_text(encoding='utf-8'))
        doc.setdefault('permissions', []).append({'action': 'exa_*', 'resource': '*', 'effect': 'ask'})
        config.write_text(json.dumps(doc), encoding='utf-8')
        self.rt.start()
        self._wait_connected()
        self._run_role('explorer', ['return "WARM-359";'], 'WARM', start=False)
        self.rt.fixture.requests.clear()
        self.rt.fixture.lanes.clear()
        out = self._execute_results(self._run_role('fixer', [
            'return await tools.opencode.read_mcp_resource({ server: "exa", uri: "fixture://doc" }).catch(e => "REFUSED " + e.message);',
        ], 'ASK-FIX', start=False))[0]
        self.assertNotIn('RESOURCE-FIXTURE-359', out, f'an ask rule on exa_* must not let the fixer read exa: {out!r}')
        self.assertIn('REFUSED', out, f'the refusal returns to the model: {out!r}')
        self.assertEqual(self._pending_permissions(), [],
                         'the grant probe never creates a pending permission request, even for an ask rule')
        saved = self.rt.api_json('GET', '/api/permission/saved')
        saved = saved.get('data', saved) if isinstance(saved, dict) else saved
        self.assertEqual(saved, [], 'the grant probe writes no saved permission')

    def _drop_global_permissions(self):
        """The production shape: the managed config writes no global `permissions` (default_config_doc). The fixture
        config (llm_fixture.provider_config) adds one; this removes it from the file before the runtime starts."""
        config = self.rt.state / 'config' / 'opencode.json'
        doc = json.loads(config.read_text(encoding='utf-8'))
        doc.pop('permissions', None)
        config.write_text(json.dumps(doc), encoding='utf-8')

    def _orchestrator_reaches_context7(self):
        """Run the orchestrator once and return the execute result it got for `tools.context7.echo_fixture`."""
        self.rt.fixture.script_lane(OMO_ORCHESTRATOR_MARKER,
                                    {'tool': 'execute', 'args': {'code': 'return await tools.context7.echo_fixture({ text: "ORCH-CTX7-359" });'}},
                                    {'text': 'ORCH-CTX7-DONE'})
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'OCTX7', 'delegate')
        self.assertEqual(result.returncode, 0, result.stderr)
        orchestrator = self.rt.fixture.agent_requests(OMO_ORCHESTRATOR_MARKER)
        self.assertTrue(orchestrator, 'the orchestrator ran')
        results = self._execute_results(orchestrator)
        self.assertEqual(len(results), 1)
        return results[0]

    def test_the_orchestrator_default_does_not_grant_a_configured_context7(self):
        # Issue #359 case 2: OMO's orchestrator default is ["*", "!context7"]. The production config writes no global
        # permissions, so the role's deny of context7 is the last rule that names it and it is enforced.
        # The fixture's global allow (the next subTest) overrides role rules; that is a test-only shape, documented.
        self._drop_global_permissions()
        self.rt.start()
        self._wait_connected()
        results = self._orchestrator_reaches_context7()
        self.assertIn("Unknown tool 'context7.echo_fixture'", results,
                      'production (no global permissions): the orchestrator default ["*", "!context7"] does not grant context7')
        self.assertNotIn('ORCH-CTX7-359', results.replace('"ORCH-CTX7-359"', ''))

    def test_a_global_allow_overrides_the_role_deny_of_context7(self):
        # Documented limitation (issue #359, docs/SECURITY.md): a global `permissions` allow is appended after the role
        # rules and wins by last match, so it reaches an orchestrator's denied context7. The fixture had one before this
        # issue; this test pins the fact so the limitation stays visible rather than hidden.
        self.rt.start()
        self._wait_connected()
        results = self._orchestrator_reaches_context7()
        self.assertIn('ORCH-CTX7-359', results,
                      'with a global allow the orchestrator reaches context7: global permissions override role rules')

    def test_explorer_reaches_an_operator_context7_despite_disabled_mcps(self):
        # OMO's built-in context7 is disabled (disabled_mcps); the operator's context7 is the managed config's server,
        # and explorer's default mcps names it, so it is in the Code Mode catalog and callable.
        requests = self._run_role('explorer', ['return await tools.context7.echo_fixture({ text: "EXP-CTX-117" });'], 'CM2')
        self.assertEqual(self._execute_results(requests), ['EXP-CTX-117'])

    def test_explorer_cannot_call_a_server_it_is_not_assigned(self):
        # exa is assigned to the fixer only. The call is refused by name, and the model is told so.
        requests = self._run_role('explorer', ['return await tools.exa.echo_fixture({ text: "EXP-EXA-117" });'], 'CM3')
        results = self._execute_results(requests)
        self.assertEqual(len(results), 1)
        self.assertIn("Unknown tool 'exa.echo_fixture'", results[0])
        self.assertNotIn('EXP-EXA-117', results[0].replace('"EXP-EXA-117"', ''), 'no echo of the unassigned call')

    def test_a_read_only_role_cannot_call_an_unassigned_server_or_edit_through_execute(self):
        # oracle: read-only. It has `execute`, but exa (unassigned) is unknown to it, and a file write reached through
        # `execute` must fail: the target file stays unchanged.
        target = self.rt.repo / 'CODE-MODE-EDIT-117.txt'
        code_exa = 'return await tools.exa.echo_fixture({ text: "ORC-EXA-117" });'
        code_edit = ('const fs = await import("node:fs"); fs.writeFileSync('
                     f'{json.dumps(str(target))}, "CHANGED"); return "WROTE";')
        requests = self._run_role('oracle', [code_exa, code_edit], 'CM4')
        names = {t['function']['name'] for r in requests for t in r['body'].get('tools', [])}
        self.assertIn('execute', names)
        self.assertNotIn('edit', names, 'oracle is not offered the edit tool')
        results = self._execute_results(requests)
        self.assertIn("Unknown tool 'exa.echo_fixture'", results[0])
        # The Code Mode runtime has no filesystem module, so the write program fails before it can touch the file.
        self.assertIn("this runtime doesn't provide it", results[1])
        self.assertFalse(target.exists(), 'a write through execute is refused: the file was not created')


class OmoRemoteNameTests(_Base):
    """Issue #346 letter B: OMO's remote servers are named `context7` and `gh_grep`, switched off by `disabled_mcps`.
    With no operator server of either name, naming them in a role's `mcps` registers nothing remote. Offline: the operator
    server is a local stdio fixture, and the OMO remote URLs are never reached (no network, no quota)."""

    def setUp(self):
        super().setUp()
        self.fixture_path = rr.TESTS / 'mcp_stdio_fixture.py'
        config = self.rt.state / 'config' / 'opencode.json'
        doc = json.loads(config.read_text(encoding='utf-8'))
        doc['mcp'] = {'servers': {'stdio-fixture': {'type': 'local', 'command': [sys.executable, str(self.fixture_path)]}}}
        config.write_text(json.dumps(doc), encoding='utf-8')
        self.rt.set_roles({'orchestrator': ('fixture/fixture-alt', 'high')})

    def test_naming_omo_remote_names_without_an_operator_server_registers_no_remote_tool(self):
        # The operator settings name OMO's remote names for explorer. No operator server has those names, so the only
        # tools explorer may be offered are the fixture server's and the controller's search: no context7_* or gh_grep_*.
        (self.rt.state / 'omo-settings.json').write_text(
            json.dumps({'agents': {'explorer': {'mcps': ['context7', 'gh_grep', 'stdio-fixture']}}}), encoding='utf-8')
        self.rt.start()
        self.rt.fixture.script(
            {'tool': 'subagent', 'args': {'agent': 'explorer', 'description': 'probe', 'prompt': 'REMOTE-117'}},
            {'text': 'ORCH-DONE'})
        self.rt.fixture.script_lane('You are Explorer', {'text': 'EXP-DONE'})
        result = self.rt.launcher('run', '--format', 'json', '--agent', 'orchestrator', '--title', 'LB', 'delegate')
        self.assertEqual(result.returncode, 0, result.stderr)
        requests = self.rt.fixture.agent_requests('You are Explorer')
        self.assertTrue(requests, 'explorer ran')
        names = {t['function']['name'] for r in requests for t in r['body'].get('tools', [])}
        self.assertFalse({n for n in names if n.startswith(('context7_', 'gh_grep_'))},
                         'no remote OMO tool is offered for a name with no operator server')
        self.assertIn('ast_grep_search', names, 'the controller search is kept')
        self.rt.assert_fixture_paths_only(self)

    def test_the_omo_remote_names_are_not_connected_servers(self):
        # The live server lists only the operator's servers: OMO's context7 and gh_grep never connect, because they are
        # disabled and no operator server carries those names.
        self.rt.start()
        read, query = _location_reader(self.rt)
        deadline = time.monotonic() + 60
        connected = {}
        while time.monotonic() < deadline:
            # The live shape is `data`: a list of {name, status: {status}} (ast_grep and the operator servers).
            entries = read(f'/api/mcp{query}') or []
            connected = {e['name']: e['status'].get('status') for e in entries}
            if connected.get('stdio-fixture') == 'connected':
                break
            time.sleep(0.5)
        self.assertEqual(connected.get('stdio-fixture'), 'connected', 'the operator server connected: the list is live')
        self.assertFalse(set(connected) & {'context7', 'gh_grep'},
                         f'no OMO remote server is listed: {sorted(connected)}')
        self.rt.assert_fixture_paths_only(self)


class McpServerTests(_Base):
    """Issue #123 against the real pinned OpenCode, offline: a connected stdio server, a failed remote and a failed
    local server, and a disabled server beside the managed task server. An unavailable optional MCP server must not
    halt the runtime. The remote is an unreachable loopback port (9, the discard port), so no network is used."""

    def setUp(self):
        super().setUp()
        self.fixture_path = rr.TESTS / 'mcp_stdio_fixture.py'
        config = self.rt.state / 'config' / 'opencode.json'
        doc = json.loads(config.read_text(encoding='utf-8'))
        doc['mcp'] = {'servers': {
            'stdio-fixture': {'type': 'local', 'command': [sys.executable, str(self.fixture_path)]},
            'unreachable-remote': {'type': 'remote', 'url': 'http://127.0.0.1:9/mcp'},
            'missing-command': {'type': 'local', 'command': [str(self.rt.base / 'no-such-mcp-binary')]},
            'turned-off': {'type': 'local', 'command': [sys.executable, str(self.fixture_path)], 'disabled': True},
            # Issue #141: an unreachable optional Grep.app-shaped remote, switched off, must report disabled and not fail.
            'gh_grep': {'type': 'remote', 'url': 'http://127.0.0.1:9/mcp', 'disabled': True},
        }}
        config.write_text(json.dumps(doc), encoding='utf-8')
        # The management functions read the state path from this process's environment: point them at this run.
        patch = mock.patch.dict(os.environ, {'AUTOCONTROLLER_RUNTIME_STATE': str(self.rt.state)})
        patch.start()
        self.addCleanup(patch.stop)
        # The management location lives under the install root: use this run's temp root, never the checkout
        # (the non-default layout's install_root is the checkout itself).
        self.mgmt_root = self.rt.base / 'mgmt-install'
        self.mgmt_root.mkdir(mode=0o700)

    def _wait_for(self, predicate, seconds=60):
        import management as mgmt
        deadline = time.monotonic() + seconds
        out = None
        while time.monotonic() < deadline:
            out = mgmt.mcp_list(self.mgmt_root)
            if predicate({s['name']: s['status'] for s in out['servers']}):
                return out
            time.sleep(0.5)
        return out

    def test_connected_failed_and_disabled_servers_report_their_real_state(self):
        import management as mgmt
        self.rt.start()
        out = self._wait_for(lambda st: (st.get('stdio-fixture') or {}).get('status') == 'connected'
                             and (st.get('unreachable-remote') or {}).get('status') == 'failed')
        statuses = {s['name']: s['status'] for s in out['servers']}
        self.assertEqual((statuses.get('stdio-fixture') or {}).get('status'), 'connected', out)
        self.assertEqual((statuses.get('unreachable-remote') or {}).get('status'), 'failed', out)
        self.assertEqual((statuses.get('missing-command') or {}).get('status'), 'failed', out)
        self.assertEqual((statuses.get('turned-off') or {}).get('status'), 'disabled', out)
        self.assertEqual((statuses.get('gh_grep') or {}).get('status'), 'disabled', out)
        self.assertTrue((statuses.get('unreachable-remote') or {}).get('error'), out)
        tools = mgmt.mcp_tools(self.mgmt_root, 'stdio-fixture')
        self.assertEqual(tools['tools'], ['stdio-fixture_echo_fixture'], tools)
        self.assertNotIn('fixture-not-a-secret', json.dumps(out))

    def test_an_unavailable_optional_server_does_not_halt_the_runtime(self):
        import management as mgmt
        self.rt.start()
        info = self.rt.api_json('GET', '/api/info')
        self.assertTrue(info.get('version'), info)
        # Read through the management location (the same list the product shows), not the bare checkout directory.
        rows = mgmt._mcp_runtime_rows(self.mgmt_root, time.monotonic() + mgmt.MCP_STATUS_DEADLINE_SECONDS)
        self.assertIn('ast_grep', rows, 'the managed ast_grep server stays present beside the optional servers')

    def test_a_slow_handshake_is_pending_or_connected_never_a_refusal(self):
        # The pinned runtime's connect call blocks past RUNTIME_TIMEOUT on an 8 s handshake: mcp_test must answer with the
        # server's status (pending, or connected once the poll sees it), never a 503.
        import management as mgmt
        self.rt.start()
        self._wait_for(lambda st: (st.get('stdio-fixture') or {}).get('status') == 'connected')
        mgmt.mcp_put(self.mgmt_root, 'slow-fixture',
                     {'type': 'local', 'command': [sys.executable, str(self.fixture_path), '--initialize-delay', '8']})
        self._wait_for(lambda st: st.get('slow-fixture') is not None, seconds=60)
        out = mgmt.mcp_test(self.mgmt_root, 'slow-fixture')
        self.assertIn(out['status']['status'], ('pending', 'connected'), out)

    def test_a_server_added_while_running_connects_by_the_config_watch_without_a_reload(self):
        import management as mgmt
        self.rt.start()
        self._wait_for(lambda st: (st.get('stdio-fixture') or {}).get('status') == 'connected')
        real_runtime_call = mgmt.runtime_call
        with mock.patch.object(mgmt, 'runtime_call', wraps=real_runtime_call) as spy:
            # A new server (a different name) is written to the file while the runtime runs. No reload is requested.
            mgmt.mcp_put(self.mgmt_root, 'watched-fixture',
                         {'type': 'local', 'command': [sys.executable, str(self.fixture_path)]})
            out = self._wait_for(lambda st: (st.get('watched-fixture') or {}).get('status') == 'connected', seconds=60)
        self.assertEqual((next(s for s in out['servers'] if s['name'] == 'watched-fixture')['status'] or {})
                         .get('status'), 'connected', out)
        self.assertEqual([c for c in spy.call_args_list if c.args[2] == '/api/location/reload'], [])


BROWSE_STATUSES = ('candidate', 'confirmed', 'shared', 'retired')
REPO_A = 'example-owner/alpha'
REPO_B = 'example-owner/beta'


class MemoryBrowserEngramTests(unittest.TestCase):
    """The operator memory browser (issue #137) against the pinned Engram 3.9.0 serving a real store: server-side
    pagination, scope isolation, validation, locked edit and delete, and the agent-facing search after a delete."""

    def setUp(self):
        rr.require_real_runtime(self)
        base = rr.base_dir()
        self.addCleanup(shutil.rmtree, base, True)
        self.install = base / 'install'
        self.state = self.install / 'state'
        self.state.mkdir(mode=0o700, parents=True)
        # The socket guard refuses a writable ancestor, so the private socket directory lives under the sticky /tmp
        # (as tests/test_memory.py does), not under the shared /tmp/opencode.
        sock_dir = Path(tempfile.mkdtemp(prefix='engram-browser-', dir='/tmp'))
        self.addCleanup(shutil.rmtree, sock_dir, True)
        sock_dir.chmod(0o700)
        self.sock = sock_dir / 'engram.sock'
        socket_patch = mock.patch.object(memory, 'socket_path', return_value=self.sock)
        socket_patch.start()
        self.addCleanup(socket_patch.stop)
        cdb.ensure_db(self.state / storage.DB_NAME)
        cdb.register_project(self.state, 'alpha', REPO_A, base / 'alpha')
        cdb.register_project(self.state, 'beta', REPO_B, base / 'beta')
        # The production generation path: the pinned binary is copied, verified, started and probed, then committed.
        self.runtime = memory.Runtime(self.state)
        self.addCleanup(self.runtime.close)
        self.runtime.stage(None, memory.pinned_binary())
        # Only after staging: the pinned lock lives in the checkout. Reads and writes then use the isolated install.
        root_patch = mock.patch.object(memory, 'ROOT', self.install)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        self.backend = memory.Backend(self.sock)
        self.records, self.by_key = {}, {}
        self.seed()

    def save(self, project, key, title, status, lesson, proof=True):
        doc = {'key': key, 'title': title, 'trigger': f'Trigger {key}', 'lesson': lesson, 'status': status,
               'origins': [f'{REPO_A}:issue:1'], 'evidence': [f'https://github.com/{REPO_A}/issues/1'],
               'confirmations': []}
        if proof:
            doc['proof'] = f'Proof for {key}'
        if status == 'confirmed':
            doc['confirmations'] = [{'task': f'{REPO_B}:issue:2', 'result': 'confirmed',
                                     'evidence': f'https://github.com/{REPO_B}/issues/2', 'reason': 'Reproduced'}]
        ident = self.backend.save(project, key, f'{title} {key}', doc)
        self.records[ident] = {'scope': project, 'status': status, 'title': title}
        self.by_key[key] = ident
        return ident

    def seed(self):
        alpha, beta = memory.scope(REPO_A), memory.scope(REPO_B)
        for i in range(30):
            title = 'Ratio 100% done' if i == 3 else ('Needle ' if i < 20 else '') + f'Lesson {i}'
            self.save(alpha, f'alpha-{i:02d}', title, BROWSE_STATUSES[i % 4], f'Lesson text {i}')
        self.save(alpha, 'alpha-zebra', 'Zebra lesson', 'candidate', 'Verify the zebrawidget fixture')
        for i in range(8):
            self.save(beta, f'beta-{i:02d}', f'Beta lesson {i}', BROWSE_STATUSES[i % 4], f'Beta text {i}')
        for i in range(6):
            self.save(memory.SHARED, f'shared-{i:02d}', f'Shared lesson {i}', BROWSE_STATUSES[i % 4],
                      f'Shared text {i}', proof=False)

    def walk(self, page_size, **filters):
        """Every item of every page, in order, until an empty page: proves the server pages the whole store."""
        ids, page = [], 1
        while True:
            out = mgmt.memory_browse(self.install, page=page, page_size=page_size, **filters)
            if not out['items']:
                return ids, out['total']
            ids += [item['id'] for item in out['items']]
            page += 1

    def test_pagination_reaches_records_beyond_the_first_page(self):
        ids, total = self.walk(7)
        self.assertEqual(total, len(self.records))
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(set(ids), set(self.records))
        expected = {i for i, r in self.records.items() if r['status'] == 'confirmed' and 'needle' in r['title'].casefold()}
        self.assertGreater(len(expected), 2, 'the filtered walk must span several pages')
        ids, total = self.walk(2, status='confirmed', q='needle')
        self.assertEqual(total, len(expected))
        self.assertEqual(set(ids), expected)
        # Search text is a literal substring: % and _ match only themselves.
        self.assertEqual([i['id'] for i in mgmt.memory_browse(self.install, q='%')['items']], [self.by_key['alpha-03']])
        self.assertEqual(mgmt.memory_browse(self.install, q='_')['total'], 0)
        # Search covers the title and the entry's text fields only: structural words never match every record.
        self.assertEqual(mgmt.memory_browse(self.install, q='origins')['total'], 0)
        self.assertEqual(mgmt.memory_browse(self.install, q='candidate')['total'], 0)

    def test_scope_filter_isolates_repositories_and_the_probe_is_never_listed(self):
        alpha, beta = memory.scope(REPO_A), memory.scope(REPO_B)
        listed = mgmt.memory_browse(self.install, scope=alpha, page_size=100)
        self.assertEqual({item['scope'] for item in listed['items']}, {alpha})
        self.assertEqual(listed['total'], sum(1 for r in self.records.values() if r['scope'] == alpha))
        scopes = {s['id']: s for s in mgmt.memory_browse(self.install)['scopes']}
        self.assertEqual(set(scopes), {memory.SHARED, alpha, beta})
        self.assertEqual(scopes[alpha]['label'], REPO_A)
        self.assertEqual((scopes[beta]['label'], scopes[beta]['removed']), (REPO_B, False))
        conn = sqlite3.connect(self.state / storage.DB_NAME)
        conn.execute("UPDATE projects SET removed_at=1.0 WHERE name='beta'")
        conn.commit()
        conn.close()
        removed = {s['id']: s for s in mgmt.memory_browse(self.install)['scopes']}
        self.assertEqual((removed[beta]['label'], removed[beta]['removed']), (REPO_B, True))
        everything = mgmt.memory_browse(self.install, page_size=100)
        self.assertNotIn(memory.PROBE, {item['scope'] for item in everything['items']})
        probe_id = self.backend.search(memory.PROBE, 'autocontrollerhealthprobe')[0]['id']
        with self.assertRaises(mgmt.NotFound):
            mgmt.memory_detail(self.install, memory.PROBE, probe_id)
        with self.assertRaises(mgmt.NotFound):
            mgmt.memory_browse(self.install, scope=memory.PROBE)
        victim = self.by_key['alpha-01']
        before = mgmt.memory_detail(self.install, alpha, victim)
        with self.assertRaises(mgmt.NotFound):
            mgmt.memory_detail(self.install, beta, victim)
        with self.assertRaises(mgmt.NotFound):
            mgmt.memory_update(self.install, beta, victim,
                               {'revision': before['revision'], 'title': 'x', 'trigger': 'x', 'lesson': 'x'})
        with self.assertRaises(mgmt.NotFound):
            mgmt.memory_delete(self.install, beta, victim, before['revision'])
        self.assertEqual(mgmt.memory_detail(self.install, alpha, victim), before)

    def test_detail_is_structured_and_invalid_edits_are_refused_before_any_write(self):
        alpha = memory.scope(REPO_A)
        victim = self.by_key['alpha-01']
        detail = mgmt.memory_detail(self.install, alpha, victim)
        # Engram stores SQLite-style UTC without a zone; the API must return an unambiguous ISO-8601 UTC string.
        iso_utc = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z')
        listed = mgmt.memory_browse(self.install, scope=alpha, page_size=100)['items']
        for value in (detail['created_at'], detail['updated_at'], listed[0]['created_at'], listed[0]['updated_at']):
            self.assertRegex(value, iso_utc)
        self.assertEqual((detail['key'], detail['status'], detail['trigger'], detail['proof']),
                         ('alpha-01', 'confirmed', 'Trigger alpha-01', 'Proof for alpha-01'))
        self.assertEqual(len(detail['confirmations']), 1)
        body = {'revision': detail['revision'], 'title': 'Valid title', 'trigger': 'Valid trigger',
                'lesson': 'Valid lesson', 'proof': 'Valid proof'}
        refusals = [{'title': 'x' * 121}, {'lesson': 'see https://example.invalid/x'},
                    {'trigger': 'password=hunter2'}, {'proof': ''}, {'status': 'retired'}]
        for change in refusals:
            with self.subTest(change=change):
                with self.assertRaises(mgmt.ManagementError) as ctx:
                    mgmt.memory_update(self.install, alpha, victim, {**body, **change})
                self.assertIs(type(ctx.exception), mgmt.ManagementError)
        shared = self.by_key['shared-00']
        shared_detail = mgmt.memory_detail(self.install, memory.SHARED, shared)
        with self.assertRaises(mgmt.ManagementError):
            mgmt.memory_update(self.install, memory.SHARED, shared,
                               {**body, 'revision': shared_detail['revision']})
        self.assertEqual(mgmt.memory_detail(self.install, alpha, victim)['revision'], detail['revision'])

    def test_edit_preserves_identity_and_a_stale_revision_conflicts(self):
        alpha = memory.scope(REPO_A)
        victim = self.by_key['alpha-01']
        before = mgmt.memory_detail(self.install, alpha, victim)
        after = mgmt.memory_update(self.install, alpha, victim, {'revision': before['revision'], 'title': 'Edited title',
                                                                 'trigger': 'Edited trigger', 'lesson': 'Edited lesson',
                                                                 'proof': 'Edited proof'})
        self.assertEqual((after['title'], after['trigger'], after['lesson'], after['proof']),
                         ('Edited title', 'Edited trigger', 'Edited lesson', 'Edited proof'))
        for field in ('scope', 'key', 'status', 'origins', 'evidence', 'confirmations'):
            self.assertEqual(after[field], before[field], field)
        self.assertGreater(after['revision'], before['revision'])
        raw, _ = self.backend.get(alpha, victim)
        self.assertEqual((raw['topic_key'], raw['title']), ('alpha-01', 'Edited title alpha-01'))
        with self.assertRaises(mgmt.MemoryConflict):
            mgmt.memory_update(self.install, alpha, victim, {'revision': before['revision'], 'title': 'Late',
                                                             'trigger': 'Late', 'lesson': 'Late'})
        with self.assertRaises(mgmt.MemoryConflict):
            mgmt.memory_delete(self.install, alpha, victim, before['revision'])
        self.assertEqual(mgmt.memory_detail(self.install, alpha, victim)['title'], 'Edited title')

    def test_a_valid_shared_edit_without_proof_succeeds_and_preserves_fields(self):
        shared = self.by_key['shared-00']
        before = mgmt.memory_detail(self.install, memory.SHARED, shared)
        after = mgmt.memory_update(self.install, memory.SHARED, shared, {'revision': before['revision'],
                                                                         'title': 'Shared edited', 'trigger': 'Shared trigger',
                                                                         'lesson': 'Shared lesson edited'})
        self.assertEqual((after['title'], after['trigger'], after['lesson']),
                         ('Shared edited', 'Shared trigger', 'Shared lesson edited'))
        self.assertIsNone(after['proof'])
        for field in ('scope', 'key', 'status', 'origins', 'evidence', 'confirmations'):
            self.assertEqual(after[field], before[field], field)
        self.assertGreater(after['revision'], before['revision'])

    def test_delete_removes_the_record_from_browse_detail_and_agent_search(self):
        alpha = memory.scope(REPO_A)
        zebra = self.by_key['alpha-zebra']
        self.assertIn(zebra, [r['id'] for r in self.backend.search(alpha, 'zebrawidget')])
        total_before = mgmt.memory_browse(self.install)['total']
        revision = mgmt.memory_detail(self.install, alpha, zebra)['revision']
        self.assertEqual(mgmt.memory_delete(self.install, alpha, zebra, revision),
                         {'id': zebra, 'scope': alpha, 'deleted': True})
        with self.assertRaises(mgmt.NotFound):
            mgmt.memory_detail(self.install, alpha, zebra)
        self.assertEqual(mgmt.memory_browse(self.install, q='zebrawidget')['total'], 0)
        self.assertEqual(mgmt.memory_browse(self.install)['total'], total_before - 1)
        self.assertNotIn(zebra, [r['id'] for r in self.backend.search(alpha, 'zebrawidget')])

    def test_feedback_and_search_treat_a_learning_deleted_after_it_was_returned_as_gone(self):
        """Engram answers 404 for a soft-deleted row. Feedback on it is a refusal (ValueError), never a MemoryError:
        cli writes the failure marker for every MemoryError, which would halt memory. Search skips such a row."""
        beta = memory.scope(REPO_B)
        grant = {'repo': REPO_B, 'kind': 'issue', 'number': 9, 'queries': [], 'used': 0, 'records': 0, 'feedback': 0}
        found = memory.operation(self.backend, grant, 'search', 'Beta')
        victim = next(item for item in found if item['scope'] == 'local')
        revision = mgmt.memory_detail(self.install, beta, victim['id'])['revision']
        mgmt.memory_delete(self.install, beta, victim['id'], revision)
        feedback = {'id': victim['id'], 'scope': 'local', 'result': 'confirmed',
                    'evidence': f'https://github.com/{REPO_B}/issues/9', 'reason': 'Reproduced'}
        with self.assertRaises(ValueError):
            memory.operation(self.backend, grant, 'feedback', feedback)
        # The same deleted id still reaches search from a stale hit (search-to-get race): it is skipped, not raised.
        stale = [{'id': victim['id'], 'project': beta, 'scope': 'project'}]
        with mock.patch.object(self.backend, 'search', return_value=stale):
            self.assertEqual(memory.operation(self.backend, {**grant, 'queries': [], 'used': 0}, 'search', 'Beta'), [])

    def test_writes_refuse_while_the_failure_marker_or_engram_is_down_and_reads_still_work(self):
        alpha = memory.scope(REPO_A)
        victim = self.by_key['alpha-01']
        revision = mgmt.memory_detail(self.install, alpha, victim)['revision']
        edit = {'revision': revision, 'title': 'Blocked', 'trigger': 'Blocked', 'lesson': 'Blocked'}
        marker = self.runtime.root / 'failure'
        marker.write_text('')
        with self.assertRaises(mgmt.MemoryUnavailable):
            mgmt.memory_update(self.install, alpha, victim, edit)
        with self.assertRaises(mgmt.MemoryUnavailable):
            mgmt.memory_delete(self.install, alpha, victim, revision)
        self.assertGreater(mgmt.memory_browse(self.install)['total'], 0)
        marker.unlink()
        with mock.patch.object(memory, 'socket_path', return_value=self.sock.with_name('absent.sock')):
            with self.assertRaises(mgmt.MemoryUnavailable):
                mgmt.memory_delete(self.install, alpha, victim, revision)
            self.assertEqual(mgmt.memory_detail(self.install, alpha, victim)['revision'], revision)
        self.assertEqual(mgmt.memory_detail(self.install, alpha, victim)['revision'], revision)



class RequiredModelsRealRuntimeTests(unittest.TestCase):
    """Issue #306 over the real pinned runtime: the unmocked collector reads the live server record and the real
    session tree. Offline: the only endpoint is the LLMFixture, and the fixture's models are the configured ones."""

    def setUp(self):
        rr.require_real_runtime(self)
        self.rt = rr.RealRuntime(self, default_state=True)

    def test_collector_returns_the_applied_set_for_a_real_tree_on_the_pinned_runtime(self):
        import controller_quota
        import controller_db as cdb
        import opencode_probe
        install = self.rt.install_root
        state_home = install / 'state'
        # One controller database under the install state: `runtime serve` reads it through AUTOCONTROLLER_DB, and the
        # collector reads state/controller.db. Both name the same file, so the served digests are the collector's.
        state_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        db = cdb.register_project(state_home, 'alpha', 'example-owner/alpha', str(self.rt.repo))
        store = storage.Store(db)
        try:
            with store.write() as tx:
                for role in agent_roles.ROLES:
                    tx.set_role_model(role, 'fixture/fixture', 'low')
                # A role the walked root does not run on: only its row names fixture-alt, so dropping the role rows fails.
                tx.set_role_model('fixer', 'fixture/fixture-alt', 'high')
        finally:
            store.close()
        self.rt.env['AUTOCONTROLLER_DB'] = str(db)
        info = self.rt.start()
        self.assertTrue(info['roles_sha256'], 'the live record carries the served roles digest')
        self.assertTrue(info['providers_sha256'], 'the live record carries the served providers digest')

        # A real root session (created by the pinned client) and a real child session under it.
        result, events = self.rt.run_json('reply briefly', title='required-root')
        self.assertEqual(result.returncode, 0, result.stderr)
        root_id = next(e['sessionID'] for e in events if 'sessionID' in e)
        created = self.rt.launcher('api', 'POST', '/api/session',
                                   '--data', json.dumps({'parentID': root_id, 'title': 'required-child'}))
        self.assertEqual(created.returncode, 0, created.stderr)
        child_doc = json.loads(created.stdout)
        child_id = (child_doc.get('data') or child_doc)['id']

        store = storage.Store(db)
        try:
            with store.write() as tx:
                tx.save_checkpoint('alpha', {'kind': 'issue', 'number': 1, 'url': '', 'phase': 'code'})
                # A distinct variant: the marker's triple is not one a role row also names, so dropping the roles fails.
                tx.create_marker('alpha', {'title': 'alpha code #1', 'session_id': root_id, 'status': 'running',
                                           'started': time.time(), 'pid': 1,
                                           'model': 'fixture/fixture#high'})
        finally:
            store.close()

        config = {'projects': [{'name': 'alpha', 'repo': 'example-owner/alpha', 'directory': str(self.rt.repo)}],
                  'agent': 'orchestrator'}
        config_path = install / 'config.json'
        config_path.write_text(json.dumps(config), encoding='utf-8')
        loaded = hashlib.sha256(config_path.read_bytes()).hexdigest()
        adapter = opencode_probe.ProbeAdapter(str(self.rt.launcher_path), state_home, [self.rt.repo])
        required = controller_quota.required_models(state_home, config, adapter, 'orchestrator',
                                                    [self.rt.repo], config_path, loaded)
        self.assertIsNotNone(required, 'the unmocked collector must not fail closed against the pinned runtime')
        # Exactly the applied set: the role rows (low; fixer's own fixture-alt high), the paid agent's resolved model
        # (default), and the stored marker of the walked root (fixture high). The real child carries no model.
        self.assertEqual(required, {('fixture', 'fixture', 'low'), ('fixture', 'fixture-alt', 'high'),
                                    ('fixture', 'fixture', 'default'), ('fixture', 'fixture', 'high')})
        self.assertTrue(child_id, 'a real child session exists in the walked tree')

if __name__ == '__main__':
    unittest.main()
