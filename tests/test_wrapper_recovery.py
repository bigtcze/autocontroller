"""Exercise real guard subprocess with a fake OpenCode V2 API (no network)."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import controller_db as cdb
import storage
import wrapper_loader

WRAPPER=Path(__file__).resolve().parents[1]/'opencode-project-safe.py'


class WrapperRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name)
        self.repo=root/'repo';self.repo.mkdir()
        subprocess.run(['git','init','-q','-b','main',str(self.repo)],check=True)
        self.state=root/'state'
        cdb.register_project(root/'state','test','own/repo',self.repo)
        cdb.assign_roles(root/'state'/storage.DB_NAME)
        cdb.ensure_owned_task(root/'state','test')
        self.fake=root/'fake-opencode'
        self.fake.write_text('''#!/usr/bin/env python3
import json,sys
args=sys.argv[1:]
if args[:1]==['api']:
    path=args[2]
    data={'/api/info':{'version':'2.5.1'},'/api/session/active':{},'/api/session':[]}.get(path)
    if path.startswith('/api/session?'):
        data=[]
    # The native-agent gate reads the five roles before any guarded run: answer the derived definitions.
    role=path.split('?')[0].rsplit('/',1)[-1]
    if path.startswith('/api/agent/') and role in ('orchestrator','fixer','oracle','designer','explorer'):
        import agent_roles,storage,os
        want=agent_roles.expected_roles(storage.read_role_models(os.environ['AUTONOMY_CONTROLLER_DB']))[role]
        m=want.get('model')
        model={} if m is None else {'providerID':m.partition('/')[0],'id':m.partition('/')[2],'variant':want.get('variant')}
        data={'mode':want['mode'],'system':'OMO default prompt\\n'+want['append'],'model':model}
    if data is None:
        print('not found',file=sys.stderr);sys.exit(1)
    print(json.dumps({'data':data}));sys.exit(0)
if args[:1]==['run']:
    print('HTTP 429: quota reached');sys.exit(1)
print('unknown',file=sys.stderr);sys.exit(1)
''')
        self.fake.chmod(0o700)
        self.env={**os.environ,'AUTONOMY_PROJECT_ROOT':str(self.repo),'AUTONOMY_PROJECT_NAME':'test','AUTONOMY_CONTROLLER_DB':str(self.state/storage.DB_NAME),'AUTONOMY_OPENCODE':str(self.fake),'PYTHONPATH':str(WRAPPER.parent)}

    def cli(self,*args):
        return subprocess.run([sys.executable,str(WRAPPER),*args],env=self.env,cwd=self.repo,text=True,capture_output=True,timeout=30)

    def test_unstarted_quota_creates_marker_and_can_recover_same_task(self):
        first=self.cli('run','--auto','--title','quota test','hello')
        self.assertEqual(first.returncode,78,(first.stdout,first.stderr))
        self.assertIn('429',first.stdout)
        self.assertIsNotNone(cdb.read_marker(self.state,'test'))
        self.assertEqual(cdb.read_marker(self.state,'test')['status'],'starting')
        clear=self.cli('--clear-unstarted')
        self.assertEqual(clear.returncode,0,(clear.stdout,clear.stderr))
        self.assertIsNone(cdb.read_marker(self.state,'test'))

    def test_real_wrapper_private_read_mode_returns_structured_quota_identity(self):
        self.fake.write_text('''#!/usr/bin/env python3
import json,sys
args=sys.argv[1:]
if args[:1]==['api']:
    path=args[2]
    if path=='/api/info': data={'version':'2.5.1'}
    elif path=='/api/session': data=[{'id':'ses_root','title':sys.argv[-1] if False else 'quota test [guard:1-1]'}]
    elif path=='/api/session/active': data={}
    elif path.startswith('/api/session/ses_root/message?'): data={'data':[{'id':'msg_idle','type':'idle','outcome':'failed','time':{'created':20000},'error':{'type':'provider.rate-limit','message':'limited'}},{'id':'msg_assistant','type':'assistant','model':{'providerID':'acme','id':'model-x'},'error':{'type':'provider.rate-limit','message':'limited'}},{'id':'msg_user','type':'user'}]}
    elif path.startswith('/api/session/ses_root'): data={'id':'ses_root','title':'quota test [guard:1-1]','location':{'directory':''' + repr(str(self.repo)) + '''},'outcome':'failed','time':{'busy':10,'idle':20},'model':{'providerID':'acme','id':'model-x'}}
    elif path.startswith('/api/session?parentID=ses_root'): data={'data':[]}
    else: print('not found',file=sys.stderr);sys.exit(1)
    print(json.dumps(data if path=='/api/session' or 'message?' in path or 'parentID=' in path else {'data':data}));sys.exit(0)
if args[:1]==['run']:
    sys.exit(1)
sys.exit(1)
''')
        self.fake.chmod(0o700)
        cdb.seed_marker(self.state,'test',{'status':'running','session_id':'ses_root'})
        forged=self.cli('run','--auto','--title','quota test','hello')
        self.assertNotIn('AUTOCONTROLLER_QUOTA_EVIDENCE=',forged.stdout)

    def test_session_id_marker_is_never_dropped(self):
        cdb.seed_marker(self.state,'test',{'status':'starting','title':'x','session_id':'ses_existing'})
        result=self.cli('--clear-unstarted')
        self.assertEqual(result.returncode,2)
        self.assertIsNotNone(cdb.read_marker(self.state,'test'))

    def test_resuming_marker_is_never_dropped(self):
        cdb.seed_marker(self.state,'test',{'status':'resuming','title':'x'})
        result=self.cli('--clear-unstarted')
        self.assertEqual(result.returncode,2)
        self.assertIsNotNone(cdb.read_marker(self.state,'test'))

    def test_neutral_guard_check_has_no_pending(self):
        result=self.cli('--check')
        self.assertEqual(result.returncode,0,(result.stdout,result.stderr))


class StructuredQuotaEvidenceTests(unittest.TestCase):
    setUp = WrapperRecoveryTests.setUp

    def load_wrapper(self):
        return wrapper_loader.load_wrapper('quota_wrapper', AUTONOMY_PROJECT_ROOT=str(self.repo),
                                           AUTONOMY_PROJECT_NAME='test',
                                           AUTONOMY_CONTROLLER_DB=str(self.state/storage.DB_NAME),
                                           AUTONOMY_OPENCODE=str(self.fake))


    def test_empty_durable_history_uses_session_evidence(self):
        from unittest.mock import patch
        mod = self.load_wrapper()
        sync = [{"type": "log.synced", "aggregateID": "ses_root", "seq": 0}]
        cases = [
            ({"outcome": "succeeded", "time": {"busy": 10, "idle": 20}}, [], "stopped"),
            ({"outcome": "failed", "time": {"busy": 10, "idle": 20}}, [], "stopped"),
            ({"outcome": "interrupted", "time": {"busy": 10, "idle": 20}}, [], "stopped"),
            ({"time": {"created": 10}}, [], "unstarted"),
            ({"time": {"created": 10}}, [{"type": "user"}], "unresolved"),
            ({"outcome": "succeeded", "time": {"busy": 30, "idle": 20}}, [], "unresolved"),
        ]
        for session, messages, expected in cases:
            with (self.subTest(session=session, messages=messages),
                  patch.object(mod.guards["guard_sessions"], "session_log", return_value=sync),
                  patch.object(mod.guards["guard_api"], "opencode_api", return_value={"data": messages})):
                self.assertEqual(mod.guards['guard_settlement']._native_execution_state("ses_root", session)[0], expected)

    def test_settled_root_without_durable_events_can_release(self):
        from unittest.mock import patch
        mod = self.load_wrapper()
        session = {"id": "ses_root", "title": "test root", "location": {"directory": str(self.repo)},
                   "outcome": "succeeded", "time": {"busy": 10, "idle": 20}}
        page = {"data": [{"id": "msg_final", "type": "assistant", "finish": "stop",
                          "time": {"completed": 19}, "content": [{"type": "text", "text": "done"}]}]}
        sync = [{"type": "log.synced", "aggregateID": "ses_root", "seq": 0}]
        cdb.seed_marker(self.state, "test", {"status": "settled", "title": session["title"],
                       "session_id": "ses_root", "settled_message": "msg_final"})
        with (patch.dict(os.environ, {"AUTONOMY_QUOTA_STATE": str(self.state / storage.DB_NAME)}),
              patch.object(mod.guards["guard_api"], "verify_v2_service"),
              patch.object(mod.guards["guard_sessions"], "get_session", return_value=session),
              patch.object(mod.guards["guard_sessions"], "active_sessions", return_value=[]),
              patch.object(mod.guards["guard_sessions"], "paged_sessions", return_value=[]),
              patch.object(mod.guards["guard_sessions"], "session_log", return_value=sync),
              patch.object(mod.guards["guard_api"], "opencode_api", side_effect=lambda method, path, **kw:
                           {"data": []} if "job?" in path or path.endswith("/inbox") else page)):
            self.assertEqual(mod.guards['guard_settlement'].observe_pending()["state"], "settled")
            self.assertEqual(mod.guards['guard_pending'].release_settled(), 0)
        self.assertIsNone(cdb.read_marker(self.state, "test"))

    def test_current_structured_quota_failure_returns_identity(self):
        from unittest.mock import patch
        mod=self.load_wrapper()
        session={'id':'ses_root','location':{'directory':str(self.repo)},'outcome':'failed',
                 'time':{'busy':20,'idle':30},'model':{'providerID':'acme','id':'model-x'}}
        page={'data':[{'id':'msg_idle','type':'idle','outcome':'failed','time':{'created':20000},
                       'error':{'type':'provider.rate-limit','message':'limited'}},
                      {'id':'msg_assistant','type':'assistant','model':session['model'],
                       'error':{'type':'provider.rate-limit','message':'limited'}},
                      {'id':'msg_user','type':'user'}]}
        with (patch.object(mod.guards['guard_sessions'],'get_session',return_value=session),
              patch.object(mod.guards['guard_sessions'],'active_sessions',return_value=set()),
              patch.object(mod.guards['guard_sessions'],'paged_sessions',return_value=[]),
              patch.object(mod.guards['guard_api'],'opencode_api',return_value=page)):
            self.assertEqual(mod.guards['guard_settlement'].quota_evidence('ses_root'),[{'session_id':'ses_root','provider_id':'acme',
                'model_id':'model-x','variant':'default','error_type':'provider.rate-limit','turn_id':'msg_idle','terminal_at':20000,'unresolved':False,
                'malformed_variant':False}])

    def test_blank_provider_or_model_id_is_unresolved_not_an_identity(self):
        from unittest.mock import patch
        mod=self.load_wrapper()
        session={'id':'ses_root','location':{'directory':str(self.repo)},'outcome':'failed',
                 'time':{'busy':20,'idle':30},'model':{'providerID':' ','id':'model-x'}}
        page={'data':[{'id':'msg_idle','type':'idle','outcome':'failed','time':{'created':20000},
                       'error':{'type':'provider.rate-limit','message':'limited'}},
                      {'id':'msg_assistant','type':'assistant','model':session['model']},
                      {'id':'msg_user','type':'user'}]}
        with (patch.object(mod.guards['guard_sessions'],'get_session',return_value=session),
              patch.object(mod.guards['guard_sessions'],'active_sessions',return_value=set()),
              patch.object(mod.guards['guard_sessions'],'paged_sessions',return_value=[]),
              patch.object(mod.guards['guard_api'],'opencode_api',return_value=page)):
            rows=mod.guards['guard_settlement'].quota_evidence('ses_root')
        self.assertEqual([(row['provider_id'],row['model_id'],row['unresolved'],row['malformed_variant'])
                          for row in rows],[(None,None,True,False)])

    def test_observe_pending_reports_structured_quota_identity_to_the_controller(self):
        from unittest.mock import patch
        mod=self.load_wrapper()
        session={'id':'ses_root','title':'quota test [guard:1-1]','location':{'directory':str(self.repo)},'outcome':'failed',
                 'time':{'busy':20,'idle':30},'model':{'providerID':'acme','id':'model-x'}}
        page={'data':[{'id':'msg_idle','type':'idle','outcome':'failed','time':{'created':20000},
                       'error':{'type':'provider.rate-limit','message':'limited'}},
                      {'id':'msg_assistant','type':'assistant','model':session['model']},
                      {'id':'msg_user','type':'user'}]}
        cdb.seed_marker(self.state,'test',{'status':'running','session_id':'ses_root','title':session['title']})
        with (patch.object(mod.guards['guard_api'],'verify_v2_service'),
              patch.object(mod.guards['guard_sessions'],'get_session',return_value=session),
              patch.object(mod.guards['guard_sessions'],'active_sessions',return_value=set()),
              patch.object(mod.guards['guard_sessions'],'paged_sessions',return_value=[]),
              patch.object(mod.guards['guard_sessions'],'owned_tree',return_value=[('ses_root',session)]),
              patch.object(mod.guards['guard_settlement'],'_native_execution_state',return_value=('settled',session)),
              patch.object(mod.guards['guard_api'],'opencode_api',side_effect=lambda method,path,**kw:
                           {'data':[]} if 'job?' in path or path.endswith('/inbox') else page)):
            observation=mod.guards['guard_settlement'].observe_pending()
        self.assertEqual([(row['provider_id'],row['model_id']) for row in observation['evidence']],[('acme','model-x')])

    def test_owned_descendant_quota_failure_is_included(self):
        from unittest.mock import patch
        mod=self.load_wrapper()
        root={'id':'ses_root','location':{'directory':str(self.repo)},'outcome':'succeeded','time':{'idle':40}}
        child={'id':'ses_child','parentID':'ses_root','location':{'directory':str(self.repo)},'outcome':'failed',
               'time':{'busy':10,'idle':30},'model':{'providerID':'acme','id':'child-model'}}
        page={'data':[{'id':'msg_idle_child','type':'idle','outcome':'failed','time':{'created':20000},
                       'error':{'type':'provider.quota','message':'limited'}},
                      {'id':'msg_assistant_child','type':'assistant','model':child['model']},
                      {'id':'msg_user_child','type':'user'}]}
        def session(session_id): return root if session_id=='ses_root' else child
        def children(query): return [{'id':'ses_child'}] if 'parentID=ses_root' in query else []
        with (patch.object(mod.guards['guard_sessions'],'get_session',side_effect=session),
              patch.object(mod.guards['guard_sessions'],'active_sessions',return_value=set()),
              patch.object(mod.guards['guard_sessions'],'paged_sessions',side_effect=children),
              patch.object(mod.guards['guard_api'],'opencode_api',return_value=page)):
            evidence=mod.guards['guard_settlement'].quota_evidence('ses_root')
        self.assertEqual(len(evidence),1)
        self.assertEqual(evidence[0]['session_id'],'ses_child')
        self.assertEqual(evidence[0]['model_id'],'child-model')

    def test_stale_success_and_prose_are_not_evidence(self):
        from unittest.mock import patch
        mod=self.load_wrapper()
        cases=[({'outcome':'succeeded','time':{'busy':10,'idle':20}}, 'provider.rate-limit'),
               ({'outcome':'failed','time':{'busy':30,'idle':20}}, 'provider.rate-limit'),
               ({'outcome':'failed','time':{'busy':30,'idle':20}}, 'provider.transport')]
        for state,error_type in cases:
            session={'id':'ses_root','location':{'directory':str(self.repo)},'model':{'providerID':'acme','id':'model-x'},**state}
            page={'data':[{'id':'msg_idle','type':'idle','outcome':'failed','error':{'type':error_type,'message':'HTTP 429'}},
                          {'id':'msg_assistant','type':'assistant','model':session['model'],'content':[{'type':'text','text':'429 quota'}]},
                          {'id':'msg_user','type':'user'}]}
            with (patch.object(mod.guards['guard_sessions'],'get_session',return_value=session),
                  patch.object(mod.guards['guard_sessions'],'active_sessions',return_value=set()),
                  patch.object(mod.guards['guard_sessions'],'paged_sessions',return_value=[]),
                  patch.object(mod.guards['guard_api'],'opencode_api',return_value=page)):
                self.assertEqual(mod.guards['guard_settlement'].quota_evidence('ses_root'),[])

    def root_terminal_page(self, error, model=None):
        """A settled failed session's bounded page: the terminal idle row (with ``error`` when given) and its assistant."""
        idle={'id':'msg_idle','type':'idle','outcome':'failed','time':{'created':20000}}
        if error is not None:
            idle['error']=error
        return {'data':[idle,{'id':'msg_assistant','type':'assistant','model':model or {'providerID':'acme','id':'model-x'}},
                        {'id':'msg_user','type':'user'}]}

    def evidence_for(self, mod, table, page, children=None, active=()):
        """quota_evidence over a fake tree: ``table`` maps session id to session, ``page`` id to its message page."""
        from unittest.mock import patch
        kids=children or {}
        def paged(query):
            parent=query.split('parentID=',1)[1].split('&',1)[0]
            return [{'id':child} for child in kids.get(parent,[])]
        def api(method,path,**kw):
            # Sessions without a terminal row of their own answer an empty page (the wrapper reads only failed turns).
            return page.get(path.split('/api/session/',1)[1].split('/',1)[0],{'data':[]})
        if not isinstance(table,dict) or 'id' in table:
            table={'ses_root':table}
        with (patch.object(mod.guards['guard_sessions'],'get_session',side_effect=lambda sid: table[sid]),
              patch.object(mod.guards['guard_sessions'],'active_sessions',return_value=set(active)),
              patch.object(mod.guards['guard_sessions'],'paged_sessions',side_effect=paged),
              patch.object(mod.guards['guard_api'],'opencode_api',side_effect=api)):
            return mod.guards['guard_settlement'].quota_evidence('ses_root')

    def test_generic_and_missing_types_on_the_root_give_evidence_with_their_type(self):
        mod=self.load_wrapper()
        root={'id':'ses_root','location':{'directory':str(self.repo)},'outcome':'failed',
              'time':{'busy':10,'idle':20},'model':{'providerID':'acme','id':'model-x'}}
        cases=[({'type':'provider.auth','message':'bad key'},'provider.auth'),
               ({'type':'provider.transport'},'provider.transport'),
               ({'type':'provider.rate-limit'},'provider.rate-limit'),
               ({'type':'vendor-x.Surprise_1'},'vendor-x.Surprise_1'),
               ({'message':'no type'},'unknown'),
               ({'type':''},'unknown'),
               ({'type':3},'unknown')]
        for error,expected in cases:
            with self.subTest(error=error):
                page={'ses_root':self.root_terminal_page(error)}
                rows=self.evidence_for(mod,root,page)
                self.assertEqual([(row['session_id'],row['error_type'],row['turn_id']) for row in rows],
                                 [('ses_root',expected,'msg_idle')])

    def test_interrupted_shutdown_active_and_ambiguous_sessions_give_no_evidence(self):
        mod=self.load_wrapper()
        base={'id':'ses_root','location':{'directory':str(self.repo)},'model':{'providerID':'acme','id':'model-x'}}
        page={'ses_root':self.root_terminal_page({'type':'provider.auth'})}
        cases=[{'outcome':'interrupted','time':{'busy':10,'idle':20}},
               {'outcome':'succeeded','time':{'busy':10,'idle':20}},
               {'outcome':'failed','time':{'busy':30,'idle':20}},
               {'outcome':'failed','time':{'busy':10}},
               {'outcome':'failed','time':{'busy':10,'idle':0}}]
        for state in cases:
            with self.subTest(state=state):
                self.assertEqual(self.evidence_for(mod,{**base,**state},page),[])
        # A session still running is never evidence, even when its terminal row would otherwise qualify.
        failed={**base,'outcome':'failed','time':{'busy':10,'idle':20}}
        self.assertEqual(self.evidence_for(mod,failed,page,active=('ses_root',)),[])
        self.assertEqual(len(self.evidence_for(mod,failed,page)),1)

    def test_descendant_non_quota_failure_follows_the_root_outcome(self):
        mod=self.load_wrapper()
        child={'id':'ses_child','parentID':'ses_root','location':{'directory':str(self.repo)},'outcome':'failed',
               'time':{'busy':10,'idle':30},'model':{'providerID':'acme','id':'child-model'}}
        page={'ses_child':self.root_terminal_page({'type':'provider.auth'},model={'providerID':'acme','id':'child-model'})}
        children={'ses_root':['ses_child']}
        def root(outcome,idle):
            return {'id':'ses_root','location':{'directory':str(self.repo)},'outcome':outcome,'time':{'busy':10,'idle':idle}}
        # A root still active (no recovery is due yet): no evidence from the child.
        self.assertEqual(self.evidence_for(mod,{'ses_root':root('failed',40),'ses_child':child},page,children,
                                           active=('ses_root',)),[])
        # The root succeeded at or after the child's terminal time: it handled the failed subagent itself.
        for idle in (30,40):
            with self.subTest(root='succeeded',root_idle=idle):
                table={'ses_root':root('succeeded',idle),'ses_child':child}
                self.assertEqual(self.evidence_for(mod,table,page,children),[])
        # The root succeeded before the child failed, or failed or was interrupted: recovery is due.
        for outcome,idle in (('succeeded',20),('failed',40),('interrupted',40)):
            with self.subTest(root=outcome,root_idle=idle):
                table={'ses_root':root(outcome,idle),'ses_child':child}
                rows=self.evidence_for(mod,table,page,children)
                self.assertEqual([(row['session_id'],row['error_type']) for row in rows],[('ses_child','provider.auth')])

    def test_descendant_quota_failure_keeps_today_behaviour_whatever_the_root_did(self):
        mod=self.load_wrapper()
        child={'id':'ses_child','parentID':'ses_root','location':{'directory':str(self.repo)},'outcome':'failed',
               'time':{'busy':10,'idle':30},'model':{'providerID':'acme','id':'child-model'}}
        page={'ses_child':self.root_terminal_page({'type':'provider.quota'},model={'providerID':'acme','id':'child-model'})}
        for outcome,idle in (('succeeded',40),('failed',40)):
            with self.subTest(root=outcome):
                root={'id':'ses_root','location':{'directory':str(self.repo)},'outcome':outcome,'time':{'busy':10,'idle':idle}}
                rows=self.evidence_for(mod,{'ses_root':root,'ses_child':child},page,{'ses_root':['ses_child']})
                self.assertEqual([(row['session_id'],row['error_type']) for row in rows],[('ses_child','provider.quota')])

    def test_mixed_types_across_a_tree_each_keep_their_own_type(self):
        mod=self.load_wrapper()
        root={'id':'ses_root','location':{'directory':str(self.repo)},'outcome':'failed','time':{'busy':10,'idle':50},
              'model':{'providerID':'acme','id':'model-x'}}
        child={'id':'ses_child','parentID':'ses_root','location':{'directory':str(self.repo)},'outcome':'failed',
               'time':{'busy':10,'idle':30},'model':{'providerID':'acme','id':'child-model'}}
        page={'ses_root':self.root_terminal_page({'type':'provider.rate-limit'}),
              'ses_child':self.root_terminal_page({'type':'provider.auth'},model={'providerID':'acme','id':'child-model'})}
        rows=self.evidence_for(mod,{'ses_root':root,'ses_child':child},page,{'ses_root':['ses_child']})
        self.assertEqual(sorted((row['session_id'],row['error_type']) for row in rows),
                         [('ses_child','provider.auth'),('ses_root','provider.rate-limit')])


class SelectionPhaseRecoveryPromptTests(unittest.TestCase):
    def test_selection_recovery_is_readonly_triage_not_coding(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            mod=wrapper_loader.load_wrapper('selection_wrapper', AUTONOMY_PROJECT_ROOT=tmp,
                                            AUTONOMY_PROJECT_NAME='repo',
                                            AUTONOMY_CONTROLLER_DB=tmp+'/controller.db',
                                            AUTONOMY_OPENCODE='/bin/true')
            with patch.dict(os.environ,{'AUTONOMY_PHASE':'selection'}):  # read when the prompt is built
                text=mod.guards['guard_recovery'].recovery_prompt('PROJECT_RECOVERY_COMPLETE_TEST')
        self.assertIn('Controller phase: selection.',text)
        self.assertIn("For phase 'selection'",text)
        self.assertIn('READ-ONLY backlog triage',text)
        self.assertIn('Never start coding during selection',text)
        self.assertIn('PROJECT_RECOVERY_COMPLETE_TEST',text)
