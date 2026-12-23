"""Exercise real guard subprocess with a fake OpenCode V2 API (no network)."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest
import controller_db as cdb
import storage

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
        import native_agents,storage,os
        want=native_agents.derived_agents(storage.read_role_models(os.environ['AUTONOMY_CONTROLLER_DB']))[role]
        m=want.get('model')
        model={} if m is None else {'providerID':m.partition('/')[0],'id':m.partition('/')[2],'variant':want.get('variant')}
        data={'mode':want['mode'],'system':want['prompt'],'model':model}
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
        import importlib.util
        from unittest.mock import patch
        spec=importlib.util.spec_from_file_location('quota_wrapper',str(WRAPPER))
        mod=importlib.util.module_from_spec(spec)
        with patch.dict(os.environ,{'AUTONOMY_PROJECT_ROOT':str(self.repo),'AUTONOMY_PROJECT_NAME':'test',
                                   'AUTONOMY_CONTROLLER_DB':str(self.state/storage.DB_NAME),'AUTONOMY_OPENCODE':str(self.fake)}):
            spec.loader.exec_module(mod)
        return mod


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
                  patch.object(mod, "_session_log", return_value=sync),
                  patch.object(mod, "opencode_api", return_value={"data": messages})):
                self.assertEqual(mod._native_execution_state("ses_root", session)[0], expected)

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
              patch.object(mod, "verify_v2_service"),
              patch.object(mod, "get_session", return_value=session),
              patch.object(mod, "active_sessions", return_value=[]),
              patch.object(mod, "_paged_sessions", return_value=[]),
              patch.object(mod, "_session_log", return_value=sync),
              patch.object(mod, "opencode_api", side_effect=lambda method, path, **kw:
                           {"data": []} if "job?" in path or path.endswith("/inbox") else page)):
            self.assertEqual(mod.observe_pending()["state"], "settled")
            self.assertEqual(mod.release_settled(), 0)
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
        with (patch.object(mod,'get_session',return_value=session),
              patch.object(mod,'active_sessions',return_value=set()),
              patch.object(mod,'_paged_sessions',return_value=[]),
              patch.object(mod,'opencode_api',return_value=page)):
            self.assertEqual(mod.quota_evidence('ses_root'),[{'session_id':'ses_root','provider_id':'acme',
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
        with (patch.object(mod,'get_session',return_value=session),
              patch.object(mod,'active_sessions',return_value=set()),
              patch.object(mod,'_paged_sessions',return_value=[]),
              patch.object(mod,'opencode_api',return_value=page)):
            rows=mod.quota_evidence('ses_root')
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
        with (patch.object(mod,'verify_v2_service'),
              patch.object(mod,'get_session',return_value=session),
              patch.object(mod,'active_sessions',return_value=set()),
              patch.object(mod,'_paged_sessions',return_value=[]),
              patch.object(mod,'_owned_tree',return_value=[('ses_root',session)]),
              patch.object(mod,'_native_execution_state',return_value=('settled',session)),
              patch.object(mod,'opencode_api',side_effect=lambda method,path,**kw:
                           {'data':[]} if 'job?' in path or path.endswith('/inbox') else page)):
            observation=mod.observe_pending()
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
        with (patch.object(mod,'get_session',side_effect=session),
              patch.object(mod,'active_sessions',return_value=set()),
              patch.object(mod,'_paged_sessions',side_effect=children),
              patch.object(mod,'opencode_api',return_value=page)):
            evidence=mod.quota_evidence('ses_root')
        self.assertEqual(len(evidence),1)
        self.assertEqual(evidence[0]['session_id'],'ses_child')
        self.assertEqual(evidence[0]['model_id'],'child-model')

    def test_stale_success_and_prose_or_transport_are_not_quota(self):
        from unittest.mock import patch
        mod=self.load_wrapper()
        cases=[({'outcome':'succeeded','time':{'busy':10,'idle':20}}, 'provider.rate-limit'),
               ({'outcome':'failed','time':{'busy':30,'idle':20}}, 'provider.rate-limit'),
               ({'outcome':'failed','time':{'busy':10,'idle':20}}, 'provider.transport')]
        for state,error_type in cases:
            session={'id':'ses_root','location':{'directory':str(self.repo)},'model':{'providerID':'acme','id':'model-x'},**state}
            page={'data':[{'id':'msg_idle','type':'idle','outcome':'failed','error':{'type':error_type,'message':'HTTP 429'}},
                          {'id':'msg_assistant','type':'assistant','model':session['model'],'content':[{'type':'text','text':'429 quota'}]},
                          {'id':'msg_user','type':'user'}]}
            with (patch.object(mod,'get_session',return_value=session),
                  patch.object(mod,'active_sessions',return_value=set()),
                  patch.object(mod,'_paged_sessions',return_value=[]),
                  patch.object(mod,'opencode_api',return_value=page)):
                self.assertEqual(mod.quota_evidence('ses_root'),[])


class SelectionPhaseRecoveryPromptTests(unittest.TestCase):
    def test_selection_recovery_is_readonly_triage_not_coding(self):
        import importlib.util
        from unittest.mock import patch
        spec=importlib.util.spec_from_file_location('selection_wrapper',str(WRAPPER))
        mod=importlib.util.module_from_spec(spec)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,{
             'AUTONOMY_PHASE':'selection',
             'AUTONOMY_PROJECT_ROOT':tmp,
             'AUTONOMY_PROJECT_NAME':'repo',
             'AUTONOMY_CONTROLLER_DB':tmp+'/controller.db',
             'AUTONOMY_OPENCODE':'/bin/true'}):
            spec.loader.exec_module(mod)
            text=mod.recovery_prompt('PROJECT_RECOVERY_COMPLETE_TEST')
        self.assertIn("For phase 'selection'",text)
        self.assertIn('READ-ONLY backlog triage',text)
        self.assertIn('Never start coding during selection',text)
        self.assertIn('PROJECT_RECOVERY_COMPLETE_TEST',text)
