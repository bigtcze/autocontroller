import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import onboarding as o
import lifecycle_base
import bootstrap_policy as b
import project_board_lookup
import controller_db as cdb
import controller_github
import controller_worker  # noqa: E402
import management

# The authenticated account onboarding runs as (the shape authorize() returns).
VIEWER={'login':'example-owner','type':'User','id':1001}

class _Stop(Exception):
    """Ends an onboard() run early in a test, at the first repository-facing step."""


class OnboardingTests(unittest.TestCase):
    def test_preflight_verifies_the_pinned_runtime_and_five_native_roles_without_model_request(self):
        import json
        import agent_roles
        expected = agent_roles.expected_roles({})
        def payload(role):
            want = expected[role]
            return {'mode': want['mode'], 'model': {}, 'system': 'OMO default prompt\n' + want['append']}
        def fake_command(argv, **_):
            path = argv[-1]
            if path == '/api/info':
                return json.dumps({'data': {'version': o.PINNED_OPENCODE_VERSION}})
            if path.startswith('/api/agent?'):
                return json.dumps({'data': []})  # the verifier's warm-up list read
            role = path.split('/api/agent/')[1].split('?')[0]
            return json.dumps({'data': payload(role)})
        with patch.object(o.c,'command',side_effect=fake_command) as cmd, patch.object(o.agent_roles.time,'sleep'):
            o.runtime_preflight(o.ROOT/'managed_runtime.py', Path('/tmp/project'))
        paths = [x.args[0][-1] for x in cmd.call_args_list]
        self.assertEqual(paths[0], '/api/info')
        self.assertTrue(all(str(argv.args[0][1]).endswith('managed_runtime.py') for argv in cmd.call_args_list))
        self.assertEqual({p.split('/api/agent/')[1].split('?')[0] for p in paths if '/api/agent/' in p},
                         {'orchestrator','fixer','oracle','designer','explorer'})
        agent_paths = [p for p in paths if p.startswith('/api/agent')]
        self.assertTrue(agent_paths and all('location[directory]=%2Ftmp%2Fproject' in p for p in agent_paths))

    def test_wait_for_runtime_retries_only_the_no_server_exit_within_the_bound(self):
        import json
        answers=[o.c.ControllerError('Command rc=69: x: managed runtime: no managed server is running'),
                 o.c.ControllerError('Command rc=69: x: managed runtime: no managed server is running'),
                 json.dumps({'data':{'version':o.PINNED_OPENCODE_VERSION}})]
        calls=[]; sleeps=[]; now=[0.0]
        def fake(argv,**_):
            calls.append(argv[-1]); a=answers.pop(0)
            if isinstance(a,Exception): raise a
            return a
        def sleep(s): sleeps.append(s); now[0]+=s
        with patch.object(o.c,'command',side_effect=fake):
            info=o.wait_for_runtime(o.ROOT/'managed_runtime.py',seconds=30,interval=1.0,sleep=sleep,clock=lambda: now[0])
        self.assertEqual(info,{'version':o.PINNED_OPENCODE_VERSION})
        self.assertEqual(calls,['/api/info']*3)
        self.assertEqual(sleeps,[1.0,1.0])

    def test_wait_for_runtime_gives_up_at_the_bound_and_names_the_unit(self):
        now=[0.0]
        def sleep(s): now[0]+=s
        with patch.object(o.c,'command',side_effect=o.c.ControllerError('Command rc=69: x: no managed server')):
            with self.assertRaisesRegex(ValueError,'did not answer within 30s.*autocontroller-runtime.service'):
                o.wait_for_runtime(o.ROOT/'managed_runtime.py',seconds=30,interval=1.0,sleep=sleep,clock=lambda: now[0])
        self.assertLessEqual(now[0],31.0)

    def test_wait_for_runtime_fails_at_once_on_any_other_error(self):
        sleeps=[]
        with patch.object(o.c,'command',side_effect=o.c.ControllerError('Command rc=1: x: boom')):
            with self.assertRaisesRegex(ValueError,'not running or not reachable'):
                o.wait_for_runtime(o.ROOT/'managed_runtime.py',sleep=sleeps.append,clock=lambda: 0.0)
        self.assertEqual(sleeps,[])

    def test_version_only_preflight_needs_no_directory(self):
        import json
        with patch.object(o.c,'command',return_value=json.dumps({'data':{'version':o.PINNED_OPENCODE_VERSION}})) as cmd:
            o.runtime_preflight(o.ROOT/'managed_runtime.py')
        self.assertEqual([x.args[0][-1] for x in cmd.call_args_list],['/api/info'])

    def test_ensure_runtime_starts_the_unit_only_when_the_first_probe_finds_no_server(self):
        import contextlib
        import io
        binary=o.ROOT/'managed_runtime.py'
        live=json.dumps({'data':{'version':o.PINNED_OPENCODE_VERSION}})
        no_server=o.c.ControllerError('Command rc=69: x: managed runtime: no managed server is running')
        with patch.object(o.c,'command',return_value=live) as cmd, patch.object(o,'run') as run, \
                contextlib.redirect_stdout(io.StringIO()):
            o.runtime_preflight(binary,info=o.ensure_runtime(binary))
        run.assert_not_called()
        self.assertEqual([x.args[0][-1] for x in cmd.call_args_list],['/api/info'])
        with patch.object(o.c,'command',side_effect=[no_server,live]) as cmd, patch.object(o,'run') as run, \
                contextlib.redirect_stdout(io.StringIO()):
            o.runtime_preflight(binary,info=o.ensure_runtime(binary))
        run.assert_called_once_with('systemctl','--user','enable','--now','autocontroller-runtime.service')
        self.assertEqual([x.args[0][-1] for x in cmd.call_args_list],['/api/info','/api/info'])

    def test_a_padded_managed_default_passes_the_preflight_as_the_runtime_reads_it(self):
        # Item 2 (review): the preflight verifies with the stripped default, as the runtime starts with it. A padded
        # default (' a/b ') must pass; the raw value would have expected a model no role resolves to.
        import json
        import agent_roles
        import managed_runtime
        padded = ' example-provider/default#high '
        expected = agent_roles.expected_roles({}, 'example-provider/default#high')
        def payload(role):
            want = expected[role]
            model = {'providerID': 'example-provider', 'id': 'default'} if want.get('model') else {}
            if want.get('model') and want.get('variant'):
                model['variant'] = want['variant']
            return {'mode': want['mode'], 'model': model, 'system': 'OMO default prompt\n' + want['append']}
        def fake_command(argv, **_):
            path = argv[-1]
            if path == '/api/info':
                return json.dumps({'data': {'version': o.PINNED_OPENCODE_VERSION}})
            if path.startswith('/api/agent?'):
                return json.dumps({'data': []})
            role = path.split('/api/agent/')[1].split('?')[0]
            return json.dumps({'data': payload(role)})
        with patch.object(o.c, 'command', side_effect=fake_command), patch.object(o.agent_roles.time, 'sleep'), \
                patch.object(managed_runtime, 'read_managed_config', return_value=(None, {'model': padded})), \
                patch.object(o.storage, 'read_role_models', return_value={}):
            o.runtime_preflight(o.ROOT/'managed_runtime.py', Path('/tmp/project'))

    def test_a_blank_managed_default_passes_the_preflight_as_no_default(self):
        # Item 2 (review): a blank default is no default. The preflight must not treat '   ' as a model to verify.
        import managed_runtime
        with patch.object(o.c, 'command', return_value='{"data": {"version": "%s"}}' % o.PINNED_OPENCODE_VERSION), \
                patch.object(managed_runtime, 'read_managed_config', return_value=(None, {'model': '   '})), \
                patch.object(o.storage, 'read_role_models', return_value={}), \
                patch.object(o.agent_roles, 'verify_agents', return_value=['x']) as verify:
            with self.assertRaisesRegex(ValueError, 'do not match'):
                o.runtime_preflight(o.ROOT/'managed_runtime.py', Path('/tmp/project'))
        expected = verify.call_args.args[2]
        self.assertIsNone(expected['fixer'].get('model'), 'a blank default expects no model, not the blank string')

    def test_an_unreadable_managed_config_is_one_refusal_not_a_traceback(self):
        # Item 5: read_managed_config raises ManagedRuntimeError, an Exception that the __main__ handler does not catch.
        # The preflight maps it to a ValueError, which the handler prints as one line.
        import json
        import managed_runtime
        live = json.dumps({'data': {'version': o.PINNED_OPENCODE_VERSION}})
        with patch.object(o.c, 'command', return_value=live), \
                patch.object(managed_runtime, 'read_managed_config',
                             side_effect=managed_runtime.ManagedRuntimeError('managed config cannot be read: x')):
            with self.assertRaisesRegex(ValueError, 'managed OpenCode config cannot be read') as ctx:
                o.runtime_preflight(o.ROOT/'managed_runtime.py', Path('/tmp/project'))
        self.assertIsInstance(ctx.exception.__cause__, managed_runtime.ManagedRuntimeError)

    def test_preflight_refuses_a_different_runtime_version(self):
        import json
        with patch.object(o.c,'command',return_value=json.dumps({'data':{'version':'2.0.0'}})):
            with self.assertRaisesRegex(ValueError,'pinned version'):
                o.runtime_preflight(o.ROOT/'managed_runtime.py', Path('/tmp/project'))

    # #126 N1: a runtime started before the wizard wrote its roles serves stale agents. Onboarding restarts an idle
    # runtime once, before any preflight or repository mutation; a live controller is never restarted by onboarding.
    def _stale_runtime(self, served='old-digest'):
        return patch.object(management, '_runtime_record', return_value={'roles_sha256': served}), \
            patch.object(management, 'roles_digest', return_value='current-digest')

    def test_idle_runtime_with_stale_roles_is_restarted_once_then_waits_for_it(self):
        binary = o.ROOT/'managed_runtime.py'
        record, digest = self._stale_runtime()
        with patch.object(o.lifecycle, 'controller_running', return_value=False), \
                patch.object(o.lifecycle, 'controller_lock_held', return_value=False), \
                record, digest, \
                patch.object(o.lifecycle, 'systemctl', return_value=0) as systemctl, \
                patch.object(o, 'wait_for_runtime') as wait, \
                patch('builtins.print'):
            self.assertTrue(o.reload_stale_roles(binary))
        systemctl.assert_called_once_with('restart', unit=o.lifecycle.RUNTIME_UNIT)
        wait.assert_called_once_with(binary)

    def test_failed_restart_refuses_with_a_clear_message_and_does_not_wait(self):
        record, digest = self._stale_runtime()
        with patch.object(o.lifecycle, 'controller_running', return_value=False), \
                patch.object(o.lifecycle, 'controller_lock_held', return_value=False), \
                record, digest, \
                patch.object(o.lifecycle, 'systemctl', return_value=1), \
                patch.object(o, 'wait_for_runtime') as wait:
            with self.assertRaisesRegex(ValueError, 'no repository was changed'):
                o.reload_stale_roles(o.ROOT/'managed_runtime.py')
        wait.assert_not_called()

    def test_controller_running_with_stale_roles_is_never_restarted_by_onboarding(self):
        record, digest = self._stale_runtime()
        with patch.object(o.lifecycle, 'controller_running', return_value=True), \
                patch.object(o.lifecycle, 'controller_lock_held', return_value=False), \
                record, digest, \
                patch.object(o.lifecycle, 'systemctl') as systemctl:
            self.assertFalse(o.reload_stale_roles(o.ROOT/'managed_runtime.py'))
        systemctl.assert_not_called()

    def test_controller_lock_held_with_stale_roles_is_never_restarted_by_onboarding(self):
        record, digest = self._stale_runtime()
        with patch.object(o.lifecycle, 'controller_running', return_value=False), \
                patch.object(o.lifecycle, 'controller_lock_held', return_value=True), \
                record, digest, \
                patch.object(o.lifecycle, 'systemctl') as systemctl:
            self.assertFalse(o.reload_stale_roles(o.ROOT/'managed_runtime.py'))
        systemctl.assert_not_called()

    def test_current_roles_are_never_restarted(self):
        record, digest = self._stale_runtime(served='current-digest')
        with patch.object(o.lifecycle, 'controller_running', return_value=False), \
                patch.object(o.lifecycle, 'controller_lock_held', return_value=False), \
                record, digest, \
                patch.object(o.lifecycle, 'systemctl') as systemctl:
            self.assertFalse(o.reload_stale_roles(o.ROOT/'managed_runtime.py'))
        systemctl.assert_not_called()

    def test_no_live_server_is_left_to_ensure_runtime(self):
        with patch.object(o.lifecycle, 'controller_running', return_value=False), \
                patch.object(o.lifecycle, 'controller_lock_held', return_value=False), \
                patch.object(management, '_runtime_record', return_value=None), \
                patch.object(o.lifecycle, 'systemctl') as systemctl:
            self.assertFalse(o.reload_stale_roles(o.ROOT/'managed_runtime.py'))
        systemctl.assert_not_called()

    def test_onboard_restarts_stale_runtime_before_the_first_preflight_and_any_repo_mutation(self):
        # Ordering, not just the helper: the reload and its preflight run before repo_details, the clone and any
        # GitHub mutation. The first call that changes repository state is the one this test guards.
        events = []
        info = {'version': o.PINNED_OPENCODE_VERSION}

        def stop_at_repo_details(repo):
            events.append('repo_details')
            raise _Stop()  # the first repository-facing step ends the run here

        with patch.object(o, 'opencode_binary', return_value=o.ROOT/'managed_runtime.py'), \
                patch.object(o, 'authorize', return_value={'login': 'example-owner', 'id': 1}), \
                patch.object(o.c, 'json_read', return_value={'projects': []}), \
                patch.object(o, 'ensure_runtime', side_effect=lambda b: events.append('ensure') or info), \
                patch.object(o, 'reload_stale_roles', side_effect=lambda b: events.append('reload') or True), \
                patch.object(o, '_api_get', side_effect=lambda b, p: events.append('reprobe') or info), \
                patch.object(o, 'runtime_preflight', side_effect=lambda b, *a, info=None: events.append('preflight')), \
                patch.object(o, 'repo_details', side_effect=stop_at_repo_details), \
                patch.object(o, 'create_checkout', side_effect=lambda *a: events.append('clone')), \
                patch.object(o, 'run', side_effect=lambda *a, **k: events.append('run')), \
                patch('builtins.print'):
            with self.assertRaises(_Stop):  # the first repository-facing call ends the run here
                o.onboard('https://github.com/example-owner/demo', yes=True)
        self.assertEqual(events[:4], ['ensure', 'reload', 'reprobe', 'preflight'])
        self.assertLess(events.index('preflight'), events.index('repo_details'))
        self.assertNotIn('clone', events[:events.index('repo_details')])
    def test_missing_bootstrap_checks_do_not_stall_forever(self):
        from subprocess import CompletedProcess
        p=CompletedProcess([],0,stdout='[]',stderr='')
        with patch.object(o.c.subprocess,'run',return_value=p):
            self.assertEqual(controller_github.pr_ci_state('org/demo',1),'pending')
            self.assertEqual(controller_github.pr_ci_state('org/demo',1,missing_is_failed=True),'failed')
        with patch.object(controller_github,'gh_json',return_value={'workflow_runs':[]}):
            self.assertEqual(controller_github.main_ci_state('org/demo','a'*40),'pending')
            self.assertEqual(controller_github.main_ci_state('org/demo','a'*40,missing_is_failed=True),'failed')
    def test_url_rejects_non_github_and_paths(self):
        self.assertEqual(o.repo_url('https://github.com/Owner/project.git'),'Owner/project')
        self.assertEqual(o.repo_url('https://github.com/Owner/project/'),'Owner/project')
        for url in ('http://github.com/a/b','https://github.com.evil.test/a/b','https://github.com/a/b/issues','https://github.com/a/..','https://github.com/a/b?x=1','https://user@github.com/a/b'):
            with self.subTest(url=url), self.assertRaises(ValueError):o.repo_url(url)
    def test_name_unique_and_stable(self):
        self.assertEqual(o.repo_key('Owner/project'),o.repo_key('owner/PROJECT'))
        self.assertNotEqual(o.repo_key('owner/project'),o.repo_key('other/project'))
        self.assertRegex(o.repo_key('owner/_.project'),'^[a-z0-9][a-z0-9_-]{0,63}$')
    def test_merge_method(self):
        info={'full_name':'org/demo','default_branch':'trunk','has_issues':True,'permissions':{'push':True},'allow_merge_commit':True}
        with patch.object(o,'gh',return_value=info):
            self.assertEqual(o.repo_details('org/demo')[1:],('org/demo','trunk','merge'))
    def test_read_only_repo_rejected(self):
        with patch.object(o,'gh',return_value={'permissions':{'push':False}}), self.assertRaises(ValueError):o.repo_details('org/demo')
    def test_bootstrap_issue_reuse(self):
        issue={'number':7,'body':'<!-- autocontroller-bootstrap:v1 -->','state':'open','author_association':'OWNER'}
        with patch.object(o.c,'gh_api_pages',return_value=[issue]),patch.object(o,'gh') as gh:
            self.assertEqual(o.find_or_create_bootstrap('org/demo',1,VIEWER),7);gh.assert_not_called()
    def test_closed_bootstrap_refuses(self):
        issue={'number':7,'body':f'<!-- autocontroller-bootstrap:v{b.VERSION} -->','state':'closed','author_association':'MEMBER'}
        with patch.object(o.c,'gh_api_pages',return_value=[issue]),self.assertRaises(ValueError):o.find_or_create_bootstrap('org/demo',1,VIEWER)
    def test_closed_bootstrap_of_an_earlier_standard_is_history(self):
        issue={'number':7,'body':'<!-- autocontroller-bootstrap:v1 -->','state':'closed','author_association':'OWNER'}
        with patch.object(o.c,'gh_api_pages',return_value=[issue]),patch.object(o,'gh',return_value={'number':8}):
            self.assertEqual(o.find_or_create_bootstrap('org/demo',1,VIEWER),8)
    def test_outsider_marker_issue_is_not_adopted_as_bootstrap(self):
        # B1 regression: an outsider's copy of the marker must not be adopted (it
        # would then never be imported and onboarding would fail forever).
        outsider={'number':7,'body':'<!-- autocontroller-bootstrap:v1 -->','state':'open','author_association':'NONE'}
        created={'number':8}
        with patch.object(o.c,'gh_api_pages',return_value=[outsider]),patch.object(o,'gh',return_value=created) as gh:
            self.assertEqual(o.find_or_create_bootstrap('org/demo',1,VIEWER),8)
        gh.assert_called_once()
        self.assertEqual(gh.call_args.args[0:2],('api','--method'))
    def test_outsider_marker_does_not_cause_multiple_bootstrap_refusal(self):
        issues=[{'number':7,'body':'<!-- autocontroller-bootstrap:v1 -->','state':'open','author_association':'NONE'},
                {'number':9,'body':'<!-- autocontroller-bootstrap:v1 -->','state':'closed','author_association':'CONTRIBUTOR'},
                {'number':11,'body':'<!-- autocontroller-bootstrap:v1 -->','state':'open','author_association':'OWNER'}]
        with patch.object(o.c,'gh_api_pages',return_value=issues),patch.object(o,'gh') as gh:
            self.assertEqual(o.find_or_create_bootstrap('org/demo',1,VIEWER),11)
        gh.assert_not_called()
    def test_own_marker_issue_adopted_by_account_id_when_association_untrusted(self):
        # B-1 regression: a non-trusted authenticated account must re-find the bootstrap it created.
        own={'number':7,'body':'<!-- autocontroller-bootstrap:v1 -->','state':'open','author_association':'CONTRIBUTOR',
             'user':{'login':'example-owner','type':'User','id':1001}}
        with patch.object(o.c,'gh_api_pages',return_value=[own]),patch.object(o,'gh') as gh:
            self.assertEqual(o.find_or_create_bootstrap('org/demo',1,VIEWER),7)
        gh.assert_not_called()
    def test_untrusted_marker_by_other_account_not_adopted_by_id(self):
        outsider={'number':7,'body':'<!-- autocontroller-bootstrap:v1 -->','state':'open','author_association':'CONTRIBUTOR',
                  'user':{'login':'example-outsider','type':'User','id':2002}}
        with patch.object(o.c,'gh_api_pages',return_value=[outsider]),patch.object(o,'gh',return_value={'number':8}) as gh:
            self.assertEqual(o.find_or_create_bootstrap('org/demo',1,VIEWER),8)
        gh.assert_called_once()
    def test_import_skips_pr_and_existing_and_renovate(self):
        project=Mock(repo='org/demo',number=1,owner='org')
        project.all_items.return_value=[{'id':'i1','status':'Backlog','content':{'type':'Issue','url':'https://github.com/org/demo/issues/1'}}]
        bot={'login':'renovate[bot]','type':'Bot','id':29139614}
        issues=[{'number':1,'author_association':'OWNER'},
                {'number':2,'pull_request':{'url':'x'},'html_url':'https://github.com/org/demo/pull/2','author_association':'OWNER'},
                {'number':3,'user':bot,'author_association':'NONE'},
                {'number':4,'html_url':'https://github.com/org/demo/issues/4','author_association':'MEMBER'}]
        with patch.object(o.c,'gh_api_pages',return_value=issues),patch.object(o.c,'command') as run:
            o.import_issues(project);run.assert_called_once_with(['gh','project','item-add','1','--owner','org','--url','https://github.com/org/demo/issues/4'],timeout=120)
    def test_import_never_adds_outsider_or_unverified_issues(self):
        project=Mock(repo='org/demo',number=1,owner='org');project.all_items.return_value=[]
        fake_bot={'login':'renovate[bot]','type':'User','id':1}
        issues=[{'number':10,'html_url':'https://github.com/org/demo/issues/10','author_association':'NONE'},
                {'number':11,'html_url':'https://github.com/org/demo/issues/11','author_association':'CONTRIBUTOR'},
                {'number':12,'html_url':'https://github.com/org/demo/issues/12'},
                {'number':13,'html_url':'https://github.com/org/demo/issues/13','author_association':''},
                # Not a verified Renovate identity (type User), so it is judged by association only.
                {'number':14,'html_url':'https://github.com/org/demo/issues/14','user':fake_bot,'author_association':'NONE'},
                {'number':15,'html_url':'https://github.com/org/demo/issues/15','author_association':'COLLABORATOR'}]
        with patch.object(o.c,'gh_api_pages',return_value=issues),patch.object(o.c,'command') as run:
            o.import_issues(project)
        self.assertEqual([c.args[0][-1] for c in run.call_args_list],['https://github.com/org/demo/issues/15'])
    def test_project_refuses_shared_config(self):
        data={'projects':[{'title':'AutoController · org/demo','number':5}]}
        with patch.object(o,'gh',return_value=data),patch.object(o,'run') as run,self.assertRaises(ValueError):
            o.project_for('org/demo','org',{'projects':[{'project_owner':'ORG','project_number':5}]})
        run.assert_not_called()
    def test_project_by_number_refuses_closed_and_contaminated_and_links_only_when_clean(self):
        # S7: a closed Project is refused before any link.
        with patch.object(o,'gh',return_value={'number':5,'closed':True,'url':'u'}),patch.object(o.c,'command') as cmd,self.assertRaises(ValueError):
            o.project_for('org/demo','org',{'projects':[]},number=5)
        cmd.assert_not_called()
        # S7: contaminated items (another repository's Issue) are refused before the link.
        foreign={'content':{'type':'Issue','url':'https://github.com/org/other/issues/1'}}
        with patch.object(o,'gh',return_value={'number':5,'closed':False,'url':'u'}),patch.object(o.c.GitHubProject,'all_items',return_value=[foreign]),patch.object(o.c,'command') as cmd,self.assertRaises(ValueError):
            o.project_for('org/demo','org',{'projects':[]},number=5)
        cmd.assert_not_called()
        # S7: the happy path links once and then ensures metadata.
        with patch.object(o,'gh',return_value={'number':5,'closed':False,'url':'https://github.com/orgs/org/projects/5'}),patch.object(o.c.GitHubProject,'all_items',return_value=[]),patch.object(o.c,'command') as cmd,patch.object(o.c.GitHubProject,'ensure_metadata') as meta:
            project,url=o.project_for('org/demo','org',{'projects':[]},number=5)
        self.assertEqual(project.number,5)
        cmd.assert_called_once_with(['gh','project','link','5','--owner','org','--repo','org/demo'],timeout=120)
        meta.assert_called_once()
    def test_project_creation_resumes_by_exact_title(self):
        data={'projects':[{'title':'AutoController · org/demo','number':5,'url':'https://github.com/orgs/org/projects/5'}]}
        with patch.object(o,'gh',side_effect=[data]) as gh,patch.object(o.c.GitHubProject,'all_items',return_value=[]),patch.object(o.c,'command') as run,patch.object(o.c.GitHubProject,'ensure_metadata'):
            project,url=o.project_for('org/demo','org',{'projects':[]})
            self.assertEqual(project.number,5); self.assertEqual(gh.call_count,1)
            run.assert_called_once_with(['gh','project','link','5','--owner','org','--repo','org/demo'],timeout=120)
    def test_standard_requires_meaningful_files_and_marker(self):
        paths=set(b.REQUIRED)|{'mise.toml','renovate.json'}
        self.assertEqual(b.missing(paths),[])
        self.assertIn('AGENTS.md',b.missing(paths-{'AGENTS.md'}))
        tree={'tree':[{'path':p,'type':'blob','mode':'100644','size':1} for p in paths]}
        def errors(marker,target,packaged='3'):
            gh=Mock(side_effect=[tree,{'encoding':'base64','content':base64.b64encode(marker).decode()}])
            with patch.object(b,'VERSION',packaged): return b.remote_errors(gh,'org/demo','a'*40,target)
        # The task's own target and anything up to the packaged version pass (the package moved while work was open).
        for marker in (b'2\n',b'3'): self.assertEqual(errors(marker,'2'),[],marker)
        for marker in (b'1',b'4',b'v2',b'0',b''): self.assertTrue(errors(marker,'2'),marker)
    def test_remote_truncated_tree_never_passes(self):
        with self.assertRaises(ValueError):b.remote_errors(Mock(return_value={'truncated':True,'tree':[]}), 'org/demo','a'*40,'1')
    def test_bootstrap_gates_before_renovate_and_selector(self):
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            cfg={'name':'demo','repo':'org/demo','directory':'/tmp/demo','project_owner':'org','project_number':1,'bootstrap_issue':42,'standard_version':'1'}
            w=controller_worker.ProjectWorker(cfg,{'state_dir':tmp,'wrapper':'/tmp/wrapper','opencode':'/tmp/opencode'},threading.Event(),threading.Lock())
            self.addCleanup(w.close)
            cdb.register_project(Path(tmp),'demo','org/demo','/tmp/demo')  # production activates controller.db first
            w.workflow.reconcile_legacy_workflow_issues=lambda: None  # one-time legacy reconciliation: see test_release_coordinator.py
            item={'number':42,'status':'Todo','url':'https://github.com/org/demo/issues/42','item_id':'1'}
            with patch.object(w.checkout,'checkout_neutral',return_value=True),patch.object(w.execution,'ensure_unsafe_group_gone'),patch.object(w.state.project,'active_items',return_value=[item]),patch.object(o.c.GitHubProject,'item',new=project_board_lookup.item_from_active),patch.object(controller_github,'issue_state',return_value='open'),patch.object(w,'_cycle') as cycle,patch.object(controller_github,'renovate_prs') as renovate:
                w.one_iteration();cycle.assert_called_once_with('issue',42,item['url'],item);renovate.assert_not_called()
            with patch.object(w.state.project,'active_items',return_value=[]),patch.object(o.c.GitHubProject,'item',new=project_board_lookup.item_from_active),patch.object(w,'_cycle') as cycle:
                self.assertTrue(w.bootstrap_gate());cycle.assert_not_called()
            cdb.seed_runtime(w,{'bootstrap_issue':42,'bootstrap_version':'1','bootstrap_commit':'a'*40})
            self.assertFalse(w.bootstrap_gate())

CLASSIC_EVERYONE={'protected':True,'protection':{'enabled':True,'required_status_checks':{'enforcement_level':'everyone','contexts':['required'],'checks':[]}}}


def _rule(ruleset_id, context='required'):
    return {'type':'required_status_checks','ruleset_id':ruleset_id,'parameters':{'required_status_checks':[{'context':context}]}}


class ReleaseBlockerLabelTests(unittest.TestCase):
    def test_absent_label_is_created_with_the_fixed_definition(self):
        with patch.object(o.c,'gh_api_pages',return_value=[{'name':'bug'}]) as pages,patch.object(o.c,'command') as run:
            o.ensure_release_blocker_label('org/demo')
        pages.assert_called_once_with('repos/org/demo/labels?per_page=100')
        run.assert_called_once_with(['gh','label','create','release-blocker','--repo','org/demo',
                                     '--color','B60205','--description','AutoController release repair Issue'])

    def test_case_variant_label_is_refused_not_created_or_edited(self):
        with patch.object(o.c,'gh_api_pages',return_value=[{'name':'Release-Blocker'}]),patch.object(o.c,'command') as run:
            with self.assertRaisesRegex(ValueError,"rename it to 'release-blocker'"):o.ensure_release_blocker_label('org/demo')
        run.assert_not_called()

    def test_similar_label_name_does_not_count_as_existing(self):
        with patch.object(o.c,'gh_api_pages',return_value=[{'name':'release-blockers'}]),patch.object(o.c,'command') as run:
            o.ensure_release_blocker_label('org/demo')
        run.assert_called_once()

    def test_unreadable_listing_fails_closed_without_create(self):
        with patch.object(o.c,'gh_api_pages',side_effect=o.c.ControllerError('rc=1: API error')),patch.object(o.c,'command') as run:
            with self.assertRaises(o.c.ControllerError):o.ensure_release_blocker_label('org/demo')
        run.assert_not_called()


class OnboardingThrottleTests(unittest.TestCase):
    def test_auth_status_throttle_stays_typed_and_noninteractive_git_setup_is_budgeted(self):
        throttle = o.c.GitHubRateLimited('core', 2000000000, 'test')
        with patch.dict(o.os.environ, {'PATH': o.os.environ['PATH']}, clear=True), patch.object(o.c, 'gh_call', side_effect=throttle), \
             patch.object(o, 'run') as run, patch.object(o.c, 'command') as command:
            with self.assertRaises(o.c.GitHubRateLimited):
                o.authorize()
        run.assert_not_called()
        command.assert_not_called()

        # onboarding calls c.command itself, and controller_github.command through c.gh_json: one mock for both. PATH is
        # kept, so a call that escapes the mocks still meets the offline shims.
        command = Mock(side_effect=['X-OAuth-Scopes: repo, project, workflow', '', '{"login":"example-owner","id":1}'])
        with patch.dict(o.os.environ, {'PATH': o.os.environ['PATH']}, clear=True), \
             patch.object(o.c, 'gh_call', return_value=(0, '', '')) as status, \
             patch.object(o.c, 'command', command), patch.object(controller_github, 'command', command), \
             patch.object(o, 'run') as run:
            self.assertEqual(o.authorize()['id'], 1)
        status.assert_called_once_with(['gh', 'auth', 'status', '--hostname', 'github.com'], timeout=30)
        self.assertIn(['gh', 'auth', 'setup-git', '--hostname', 'github.com'],
                      [call.args[0] for call in command.call_args_list])
        run.assert_not_called()

    def test_protection_reads_preserve_throttle_without_prompt_or_write(self):
        throttle = o.c.GitHubRateLimited('core', 2000000000, 'test')
        rule = _rule(7)
        cases = ('branch', 'rules', 'ruleset', 'owned')
        for case in cases:
            with self.subTest(case=case):
                def gh(*args, scenario=case):
                    if '/branches/' in args[1]:
                        if scenario == 'branch': raise throttle
                        return {'protected': False}
                    if scenario == 'ruleset': raise throttle
                    raise AssertionError(args)
                def pages(path, *, scenario=case, **kwargs):
                    if scenario == 'rules' and '/rules/branches/' in path: raise throttle
                    if scenario == 'owned' and '/rulesets?' in path: raise throttle
                    return [rule] if scenario == 'ruleset' else []
                ask = Mock()
                with patch.object(o, 'gh', side_effect=gh), patch.object(o.c, 'gh_api_pages', side_effect=pages), \
                     patch.object(o.c, 'command') as command:
                    with self.assertRaises(o.c.GitHubRateLimited) as caught:
                        o.ensure_required_check('org/demo', 'main', 'required', {'admin': True}, ask=ask)
                self.assertIs(caught.exception, throttle)
                ask.assert_not_called()
                command.assert_not_called()

    def test_resume_throttle_is_not_a_protection_warning_or_service_restart(self):
        import io
        from contextlib import redirect_stderr
        err = io.StringIO()
        entry = {'repo': 'org/demo', 'base_branch': 'main'}
        throttle = o.c.GitHubRateLimited('core', 2000000000, 'test')
        with patch.object(o, 'gh', side_effect=throttle), redirect_stderr(err):
            with self.assertRaises(o.c.GitHubRateLimited):
                o.warn_if_not_enforced(entry)
        self.assertEqual(err.getvalue(), '')

    def test_label_creation_throttle_propagates_from_budgeted_command(self):
        throttle = o.c.GitHubRateLimited('core', 2000000000, 'test')
        with patch.object(o.c, 'gh_api_pages', return_value=[]), \
             patch.object(o.c, 'command', side_effect=throttle) as command:
            with self.assertRaises(o.c.GitHubRateLimited):
                o.ensure_release_blocker_label('org/demo')
        self.assertEqual(command.call_args.args[0][:3], ['gh', 'label', 'create'])


class ProtectionStateTests(unittest.TestCase):
    """Read-only classification of the default branch. Fake GitHub responses are deterministic dicts."""

    def state(self, summary, rules=(), docs=None, admin=False):
        docs = docs or {}
        def gh(*args):
            path = args[1]
            if path.startswith('repos/org/demo/branches/'):
                return summary
            if path.startswith('repos/org/demo/rulesets/'):
                return docs[int(path.rsplit('/', 1)[1])]
            raise AssertionError(f'unexpected gh call {args}')
        with patch.object(o,'gh',side_effect=gh) as g, patch.object(o.c,'gh_api_pages',return_value=list(rules)):
            return o.protection_state('org/demo','main','required',admin), g

    def test_classic_everyone_with_required_is_enforced(self):
        self.assertEqual(self.state(CLASSIC_EVERYONE)[0],'enforced')

    def test_classic_non_admins_enforces_only_for_non_admin(self):
        summary={'protected':True,'protection':{'required_status_checks':{'enforcement_level':'non_admins','contexts':['required'],'checks':[]}}}
        self.assertEqual(self.state(summary,admin=True)[0],'missing')
        self.assertEqual(self.state(summary,admin=False)[0],'enforced')

    def test_classic_checks_array_with_required_counts(self):
        summary={'protected':True,'protection':{'required_status_checks':{'enforcement_level':'everyone','contexts':[],'checks':[{'context':'required','app_id':15368}]}}}
        self.assertEqual(self.state(summary)[0],'enforced')

    def test_classic_without_required_context_is_missing(self):
        summary={'protected':True,'protection':{'required_status_checks':{'enforcement_level':'everyone','contexts':['lint'],'checks':[{'context':'build'}]}}}
        self.assertEqual(self.state(summary)[0],'missing')

    def test_unprotected_branch_is_missing(self):
        summary={'protected':False,'protection':{'enabled':False,'required_status_checks':{'enforcement_level':'off','contexts':[],'checks':[]}}}
        self.assertEqual(self.state(summary)[0],'missing')

    def test_protected_without_protection_object_is_ambiguous(self):
        for summary in ({'protected':True}, {'protected':True,'protection':{}}, {'protected':True,'protection':{'required_status_checks':None}}):
            with self.subTest(summary=summary), self.assertRaises(ValueError):
                self.state(summary)

    def test_malformed_classic_fields_are_ambiguous(self):
        bad = [
            {'enforcement_level':'everyone','contexts':'required','checks':[]},
            {'enforcement_level':'everyone','contexts':['required'],'checks':'x'},
            {'enforcement_level':None,'contexts':['required'],'checks':[]},
            {'enforcement_level':'everyone','contexts':['required'],'checks':[{'app_id':1}]},
        ]
        for rsc in bad:
            with self.subTest(rsc=rsc), self.assertRaises(ValueError):
                self.state({'protected':True,'protection':{'required_status_checks':rsc}})

    def test_non_bool_protected_is_ambiguous(self):
        with self.assertRaises(ValueError):
            self.state({'protected':'yes'})

    def test_active_ruleset_never_bypass_is_enforced(self):
        docs={7:{'enforcement':'active','current_user_can_bypass':'never'}}
        self.assertEqual(self.state({'protected':False},rules=[_rule(7)],docs=docs)[0],'enforced')

    def test_ruleset_with_bypass_does_not_enforce_for_this_account(self):
        for bypass in ('always','pull_requests_only','exempt'):
            with self.subTest(bypass=bypass):
                docs={7:{'enforcement':'active','current_user_can_bypass':bypass}}
                self.assertEqual(self.state({'protected':False},rules=[_rule(7)],docs=docs)[0],'missing')

    def test_non_returned_rulesets_do_not_enforce(self):
        # The rules endpoint lists only active rulesets; evaluate/disabled ones never appear there.
        self.assertEqual(self.state({'protected':False},rules=[])[0],'missing')

    def test_missing_bypass_field_is_ambiguous(self):
        docs={7:{'enforcement':'active'}}
        with self.assertRaises(ValueError):
            self.state({'protected':False},rules=[_rule(7)],docs=docs)

    def test_rule_without_type_is_ambiguous(self):
        with self.assertRaises(ValueError):
            self.state({'protected':False},rules=[{'parameters':{}}])

    def test_required_rule_without_ruleset_id_is_ambiguous(self):
        rule={'type':'required_status_checks','parameters':{'required_status_checks':[{'context':'required'}]}}
        with self.assertRaises(ValueError):
            self.state({'protected':False},rules=[rule])

    def test_over_limit_rules_collection_refuses_truncated_selection(self):
        pages=[[{'type':'other'}]*1001]
        with patch.object(o,'gh',return_value={'protected':False}), patch.object(controller_github,'gh_json',return_value=pages):
            with self.assertRaises(ValueError) as caught:
                o.protection_state('org/demo','main','required',False)
        self.assertIn('Owner action',str(caught.exception))
        self.assertIsInstance(caught.exception.__cause__,o.c.ControllerError)
        self.assertIn('exceeds safety limit',str(caught.exception.__cause__))

    def test_non_list_page_refuses(self):
        with patch.object(o,'gh',return_value={'protected':False}), patch.object(controller_github,'gh_json',return_value=[{'type':'x'}]):
            with self.assertRaises(ValueError) as caught:
                o.protection_state('org/demo','main','required',False)
        self.assertIn('Owner action',str(caught.exception))
        self.assertIn('non-array page',str(caught.exception.__cause__))

    def test_classic_enforced_is_not_blocked_by_broken_rules_response(self):
        # Item 5: classic enforcement is decided first, so an unrelated ambiguous rules response cannot block it.
        with patch.object(o,'gh',return_value=CLASSIC_EVERYONE), patch.object(o.c,'gh_api_pages',side_effect=AssertionError('rules must not be read')):
            self.assertEqual(o.protection_state('org/demo','main','required',False),'enforced')
        broken=[{'parameters':{}}]
        with patch.object(o,'gh',return_value=CLASSIC_EVERYONE), patch.object(o.c,'gh_api_pages',return_value=broken):
            self.assertEqual(o.protection_state('org/demo','main','required',False),'enforced')

    def test_ambiguous_rules_without_classic_still_refuse(self):
        with self.assertRaises(ValueError):
            self.state({'protected':False},rules=[{'parameters':{}}])

    def test_rules_controller_error_becomes_owner_action_value_error(self):
        with patch.object(o,'gh',return_value={'protected':False}), patch.object(o.c,'gh_api_pages',side_effect=o.c.ControllerError('rc=1: API error')):
            with self.assertRaises(ValueError) as caught:
                o.protection_state('org/demo','main','required',False)
        self.assertIn('Owner action',str(caught.exception))
        self.assertIn('not changed',str(caught.exception))
        self.assertIsInstance(caught.exception.__cause__,o.c.ControllerError)

    def test_ruleset_by_id_read_error_becomes_owner_action_value_error(self):
        # Item C: a failed repos/{repo}/rulesets/{id} read is wrapped like the other governance reads.
        rule=_rule(7)
        def gh(*args):
            if args[1].startswith('repos/org/demo/branches/'): return {'protected':False}
            if args[1]=='repos/org/demo/rulesets/7': raise o.c.ControllerError('rc=1: ruleset read failed')
            raise AssertionError(args)
        with patch.object(o,'gh',side_effect=gh), patch.object(o.c,'gh_api_pages',return_value=[rule]):
            with self.assertRaises(ValueError) as caught:
                o.protection_state('org/demo','main','required',False)
        self.assertIn('Owner action',str(caught.exception))
        self.assertIn('ruleset read failed',str(caught.exception))
        self.assertIsInstance(caught.exception.__cause__,o.c.ControllerError)

    def test_branch_summary_read_is_read_only(self):
        _, g = self.state(CLASSIC_EVERYONE)
        self.assertEqual([c.args[0] for c in g.call_args_list], ['api'])
        self.assertTrue(all('--method' not in c.args for c in g.call_args_list))


class ResumeWarningTests(unittest.TestCase):
    """Read-only warning for an enrolled repository on the resume path. Never prompts or writes."""

    ENTRY={'repo':'org/demo','base_branch':'trunk','required_check':'required'}

    def warn(self, gh_side_effect, pages=()):
        import io
        from contextlib import redirect_stderr
        err=io.StringIO()
        with patch.object(o,'gh',side_effect=gh_side_effect), patch.object(o.c,'gh_api_pages',return_value=list(pages)), \
             patch.object(o.subprocess,'run') as run, redirect_stderr(err):
            o.warn_if_not_enforced(self.ENTRY)
        run.assert_not_called()
        return err.getvalue()

    @staticmethod
    def responder(summary, admin=True):
        def gh(*args):
            if args[1]=='repos/org/demo': return {'permissions':{'admin':admin}}
            if args[1].startswith('repos/org/demo/branches/trunk'): return summary
            raise AssertionError(args)
        return gh

    def test_enforced_prints_no_warning(self):
        self.assertEqual(self.warn(self.responder(CLASSIC_EVERYONE)),'')

    def test_protection_removed_prints_warning(self):
        text=self.warn(self.responder({'protected':False}))
        self.assertIn('no longer requires status check',text)
        self.assertIn('will not add protection',text)

    def test_read_error_prints_warning_and_does_not_raise(self):
        def gh(*args):
            raise o.c.ControllerError('rc=1: boom')
        self.assertIn('could not verify',self.warn(gh))

    def test_non_dict_repo_response_warns_instead_of_raising(self):
        # Item A: a malformed repos/{repo} body must not escape as AttributeError.
        def gh(*args):
            if args[1]=='repos/org/demo': return [{'permissions':{'admin':True}}]
            raise AssertionError(args)
        text=self.warn(gh)
        self.assertIn('could not verify',text)
        self.assertIn('WARNING',text)


class NoProtectionMutationSourceTests(unittest.TestCase):
    def test_onboarding_source_never_writes_protection_or_rulesets_except_one_post(self):
        import re
        source=Path(o.__file__).read_text(encoding='utf-8')
        for line in source.splitlines():
            if re.search(r"(PUT|PATCH|DELETE)",line) and re.search(r"/protection|/rulesets",line):
                self.fail(f'onboarding must not write protection or rulesets: {line.strip()}')
        posts=[l for l in source.splitlines() if "'POST'" in l and "rulesets" in l]
        self.assertEqual(len(posts),1)


class EnsureRequiredCheckTests(unittest.TestCase):
    """Consent and mutation policy. The POST is observed at subprocess.run; nothing reaches GitHub."""

    UNPROTECTED={'protected':False}

    def run_ensure(self, *, admin, ask, summaries, owned=(), post_rc=0, rules=(), docs=None):
        """summaries: successive branch summaries returned by the read path (pre and post verification)."""
        summaries=list(summaries)
        def gh(*args):
            if args[1].startswith('repos/org/demo/branches/'):
                return summaries.pop(0) if len(summaries)>1 else summaries[0]
            if args[1].startswith('repos/org/demo/rulesets/'):
                return (docs or {})[int(args[1].rsplit('/',1)[1])]
            raise AssertionError(args)
        def pages(path,max_items=1000):
            if '/rulesets?' in path: return list(owned)
            return list(rules)
        proc=Mock(returncode=post_rc,stderr='plan does not support rulesets')
        # The consent path is an interactive terminal path; clear any agent markers the test host sets.
        clean={k:v for k,v in o.os.environ.items() if k not in lifecycle_base.agent_markers(o.os.environ)}
        with patch.object(o,'gh',side_effect=gh), patch.object(o.c,'gh_api_pages',side_effect=pages), \
             patch.object(o.subprocess,'run',return_value=proc) as run, patch.dict(o.os.environ,clean,clear=True):
            try:
                o.ensure_required_check('org/demo','main','required',{'admin':admin},ask=ask)
                error=None
            except (ValueError,o.lifecycle.LifecycleError) as exc:
                error=exc
        return error, run

    def test_admin_consent_yes_posts_exactly_one_additive_ruleset(self):
        ask=Mock(return_value='y')
        # Verification after the POST sees the enforced classic protection (simulated acceptance).
        error,run=self.run_ensure(admin=True,ask=ask,summaries=[self.UNPROTECTED,CLASSIC_EVERYONE])
        self.assertIsNone(error)
        ask.assert_called_once()
        self.assertIn('AutoController required check',ask.call_args.args[0])
        posts=[c for c in run.call_args_list if c.args[0][:4]==['gh','api','--method','POST']]
        self.assertEqual(len(posts),1)
        self.assertEqual(posts[0].args[0],['gh','api','--method','POST','repos/org/demo/rulesets','--input','-'])
        body=json.loads(posts[0].kwargs['input'])
        self.assertEqual(body['name'],'AutoController required check')
        self.assertEqual(body['target'],'branch')
        self.assertEqual(body['enforcement'],'active')
        self.assertEqual(body['bypass_actors'],[])
        self.assertEqual(body['conditions'],{'ref_name':{'include':['refs/heads/main'],'exclude':[]}})
        self.assertEqual(body['rules'][0]['type'],'required_status_checks')
        self.assertEqual(body['rules'][0]['parameters']['required_status_checks'],[{'context':'required','integration_id':15368}])
        self.assertEqual(body['rules'][0]['parameters']['strict_required_status_checks_policy'],False)
        self.assertEqual(body['rules'][0]['parameters']['do_not_enforce_on_create'],False)

    def test_decline_and_eof_refuse_without_post(self):
        for ask in (Mock(return_value='n'), Mock(side_effect=EOFError), Mock(return_value='')):
            with self.subTest(ask=ask):
                error,run=self.run_ensure(admin=True,ask=ask,summaries=[self.UNPROTECTED])
                self.assertIsNotNone(error)
                self.assertIn('owner declined',str(error))
                self.assertIn('Branch protection and rulesets were not changed',str(error))
                run.assert_not_called()

    def test_post_failure_surfaces_stderr_and_owner_action(self):
        error,run=self.run_ensure(admin=True,ask=Mock(return_value='y'),summaries=[self.UNPROTECTED],post_rc=1)
        self.assertIsNotNone(error)
        self.assertIn('plan does not support rulesets',str(error))
        self.assertIn('owner action',str(error))
        self.assertIn('lost response',str(error))

    def test_owned_same_named_ruleset_not_enforcing_refuses_without_post(self):
        owned=[{'id':9,'name':'AutoController required check','enforcement':'disabled'}]
        ask=Mock(return_value='y')
        error,run=self.run_ensure(admin=True,ask=ask,summaries=[self.UNPROTECTED],owned=owned)
        self.assertIsNotNone(error)
        self.assertIn('will not modify it',str(error))
        ask.assert_not_called()
        run.assert_not_called()

    def test_post_then_unverified_result_refuses(self):
        error,run=self.run_ensure(admin=True,ask=Mock(return_value='y'),summaries=[self.UNPROTECTED,self.UNPROTECTED])
        self.assertIsNotNone(error)
        self.assertIn('does not show',str(error))
        self.assertEqual(len([c for c in run.call_args_list if '--method' in c.args[0]]),1)

    def test_post_timeout_becomes_owner_action_with_lost_response_hint(self):
        ask=Mock(return_value='y')
        summaries=[self.UNPROTECTED]
        def gh(*args):
            return summaries[0]
        with patch.object(o,'gh',side_effect=gh), patch.object(o.c,'gh_api_pages',return_value=[]), \
             patch.dict(o.os.environ,{'PATH':o.os.environ['PATH']},clear=True), \
             patch.object(o.subprocess,'run',side_effect=o.subprocess.TimeoutExpired(['gh'],120)):
            with self.assertRaises(ValueError) as caught:
                o.ensure_required_check('org/demo','main','required',{'admin':True},ask=ask)
        self.assertIn('lost response',str(caught.exception))
        self.assertIn('owner action',str(caught.exception))

    def test_owned_ruleset_listing_error_becomes_owner_action_value_error(self):
        ask=Mock(return_value='y')
        def gh(*args):
            return self.UNPROTECTED
        def pages(path,max_items=1000):
            if '/rulesets?' in path: raise o.c.ControllerError('rc=1: listing failed')
            return []
        with patch.object(o,'gh',side_effect=gh), patch.object(o.c,'gh_api_pages',side_effect=pages), patch.object(o.subprocess,'run') as run, \
             patch.dict(o.os.environ,{'PATH':o.os.environ['PATH']},clear=True):
            with self.assertRaises(ValueError) as caught:
                o.ensure_required_check('org/demo','main','required',{'admin':True},ask=ask)
        self.assertIn('Owner action',str(caught.exception))
        self.assertIn('not changed',str(caught.exception))
        ask.assert_not_called()
        run.assert_not_called()

    def test_agent_session_refused_before_consent_prompt_and_post(self):
        # Item 1: an OpenCode session may read protection but must never reach the consent prompt or a POST.
        ask=Mock(return_value='y')
        def gh(*args):
            return self.UNPROTECTED
        with patch.object(o,'gh',side_effect=gh), patch.object(o.c,'gh_api_pages',return_value=[]), \
             patch.object(o.subprocess,'run') as run, \
             patch.dict(o.os.environ,{'OPENCODE_SESSION_ID':'ses_test'}):
            with self.assertRaises(o.lifecycle.LifecycleError) as caught:
                o.ensure_required_check('org/demo','main','required',{'admin':True},ask=ask)
        self.assertIn('adding a protection ruleset',str(caught.exception))
        ask.assert_not_called()
        run.assert_not_called()

    def test_a_second_add_with_onboarding_lock_held_leaves_the_running_record_and_exits_nonzero(self):
        # Item 3: the second `add` must not overwrite a live `running` record. It raises (non-zero exit) with the
        # message, never calls add_action, and leaves state/onboarding.json exactly as the first run wrote it.
        import fcntl
        root=Path(tempfile.mkdtemp())
        (root/'state').mkdir(); record=root/'state'/'onboarding.json'
        running='{"schema": 1, "status": "running", "url": "https://github.com/example-owner/one", "repo": null, "message": null, "at": 1.0}\n'
        record.write_text(running,encoding='utf-8')
        holder=root/'onboarding.lock'
        with holder.open('a') as held:
            fcntl.flock(held,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with patch.object(o,'ROOT',root), patch.object(o,'add_action') as add, \
                 patch.object(o.sys,'argv',['onboarding.py','add','https://github.com/example-owner/two','--yes']), \
                 patch.dict(o.os.environ,{},clear=False):
                o.os.environ.pop('OPENCODE_SESSION_ID',None)
                with self.assertRaises(o.lifecycle.LifecycleError) as caught:
                    o.main()
        self.assertIn('another onboarding is running',str(caught.exception))
        add.assert_not_called()
        self.assertEqual(record.read_text(encoding='utf-8'),running)

    def test_agent_session_refused_before_any_add_state_write(self):
        # B1: `add` is refused inside an agent session before the record, the lock file or any gh/systemctl call.
        root=Path(tempfile.mkdtemp())
        with patch.object(o,'ROOT',root), patch.object(o,'add_action') as add, patch.object(o,'gh') as gh, \
             patch.object(o.subprocess,'run') as run, patch.object(o.sys,'argv',['onboarding.py','add','https://github.com/example-owner/one','--yes']), \
             patch.dict(o.os.environ,{'OPENCODE_SESSION_ID':'ses_test'}):
            with self.assertRaises(o.lifecycle.LifecycleError) as caught:
                o.main()
        self.assertIn('onboarding add refused inside an agent session',str(caught.exception))
        add.assert_not_called(); gh.assert_not_called(); run.assert_not_called()
        self.assertFalse((root/'state').exists()); self.assertFalse((root/'onboarding.lock').exists())


class AddFlagsAndRecordTests(unittest.TestCase):
    """`add --yes` needs a URL; --add-ruleset and --project-number are add-only; the record runs -> completed|failed."""

    def run_main(self, argv):
        with patch('sys.argv',['onboarding.py']+argv), patch.object(o,'ROOT',Path(tempfile.mkdtemp())):
            o.main()

    def test_add_yes_without_a_url_is_refused_before_any_work(self):
        with patch.object(o,'onboard') as onboard, patch.object(o,'add_action') as add:
            with self.assertRaisesRegex(ValueError,'needs a repository URL'):
                self.run_main(['add','--yes'])
        onboard.assert_not_called(); add.assert_not_called()

    def test_add_ruleset_and_project_number_are_refused_for_other_actions(self):
        for argv in (['status','--add-ruleset'],['status','--project-number','3'],['update','--project-number','3']):
            with self.subTest(argv=argv), patch.object(o,'lifecycle') as lifecycle:
                with self.assertRaisesRegex(ValueError,'apply only to add'):
                    self.run_main(argv)
                lifecycle.update.assert_not_called()

    def test_record_is_running_then_completed_with_the_repo(self):
        root=Path(tempfile.mkdtemp())
        args=Mock(url='https://github.com/example-owner/one',yes=True,add_ruleset=False,project_number=None)
        with patch.object(o,'ROOT',root), patch.object(o,'onboard',return_value='example-owner/one'):
            o.add_action(args, clock=lambda: 5.0)
        record=json.loads((root/'state'/'onboarding.json').read_text())
        self.assertEqual(record['status'],'completed'); self.assertEqual(record['repo'],'example-owner/one')
        self.assertEqual(record['url'],'https://github.com/example-owner/one')

    def test_a_failed_add_is_recorded_and_reraised(self):
        root=Path(tempfile.mkdtemp())
        args=Mock(url='https://github.com/example-owner/one',yes=True,add_ruleset=False,project_number=None)
        with patch.object(o,'ROOT',root), patch.object(o,'onboard',side_effect=ValueError('owner declined')):
            with self.assertRaisesRegex(ValueError,'owner declined'):
                o.add_action(args, clock=lambda: 5.0)
        record=json.loads((root/'state'/'onboarding.json').read_text())
        self.assertEqual(record['status'],'failed'); self.assertIn('owner declined',record['message'])


if __name__=='__main__':unittest.main()
