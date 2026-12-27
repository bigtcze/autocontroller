"""Legacy review/checkpoint upgrade without lost work or a new review loop."""
import importlib.util
from pathlib import Path
from contextlib import ExitStack
import tempfile
import threading
import unittest
from unittest.mock import patch
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import controller_parts  # noqa: E402
import controller_db as cdb
import json
import storage

spec=importlib.util.spec_from_file_location('legacy_review_controller',str(Path(__file__).resolve().parents[1]/'autonomy-controller.py'))
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
import controller_github  # noqa: E402
import controller_worker  # noqa: E402
SHA='a'*40
NEW='b'*40
URL='https://github.com/org/demo/issues/68'

class ReviewTransition(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        self.w=controller_worker.ProjectWorker({'name':'demo','repo':'org/demo','directory':str(root/'repo'),
                                'project_owner':'org','project_number':2},
                               {'state_dir':str(root/'state'),'opencode':'oc','wrapper':'wrapper'},
                               threading.Event(),threading.Lock())
        self.w.state.pdir.mkdir(parents=True)
        cdb.assign_roles(cdb.register_project(root/'state','demo','org/demo',root/'repo'))  # production activates controller.db first
        self.addCleanup(self.w.close)
        # The one-time legacy reconciliation has its own offline tests (test_release_coordinator.py).
        self.w.workflow.reconcile_legacy_workflow_issues=lambda: None
        self.pr={'number':94,'state':'open','base':{'ref':'main'},
                 'head':{'sha':SHA},'body':'CI runs production Docker','draft':False}
        self.prompts=[]

    def checkpoint(self,phase='review',feedback=None,retries=None,pending=None):
        # A legacy v1.0.0 cycle.json, imported as activation does. The importer converts a 'review' checkpoint to the
        # fresh OMO code phase (migrate_legacy_review); other phases keep their shape.
        cp={'kind':'issue','number':68,'url':URL,'phase':phase,
            'pr_number':94,'retry_same_task':True,'started':1.0}
        if feedback:cp['review_feedback']=feedback
        pdir=self.w.state.pdir
        pdir.mkdir(parents=True,exist_ok=True)
        (pdir/'cycle.json').write_text(json.dumps(cp),encoding='utf-8')
        if retries is not None:
            (pdir/'retries.json').write_text(json.dumps(retries),encoding='utf-8')
        if pending is not None:  # the pre-upgrade v1.0.0 cycle.pending file, read by the import (legacy_review_resume)
            (pdir/'cycle.pending').write_text(json.dumps(pending),encoding='utf-8')
        store=storage.Store(self.w.state.state_home/storage.DB_NAME)
        self.addCleanup(store.close)
        config={'projects':[{'name':'demo','repo':'org/demo','directory':str(self.w.state.cfg['directory'])}]}
        with store.write() as tx:
            storage.import_projects(self.w.state.state_home,config,tx)
        return cp

    def patches(self):
        stack=ExitStack();self.addCleanup(stack.close)
        stack.enter_context(patch.object(self.w.gates,'related_pr',side_effect=lambda *a:dict(self.pr)))
        stack.enter_context(patch.object(controller_github,'pr_data',side_effect=lambda *a:dict(self.pr)))
        stack.enter_context(patch.object(self.w.checkout,'checkout_state',return_value=('main',False)))
        stack.enter_context(patch.object(controller_github,'command',return_value=''))
        def agent(prompt,*args,**kwargs):
            self.prompts.append(prompt)
            return 0,'legacy or new OMO session completed'
        stack.enter_context(patch.object(self.w.execution,'run_wrapper',side_effect=agent))
        return stack

    def test_old_review_checkpoint_becomes_fresh_omo_workflow(self):
        self.checkpoint();self.patches()
        self.w._cycle('issue',68,URL,None)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual(cp['phase'],'ci')
        self.assertNotIn('reviewed_sha',cp)
        self.assertNotIn('legacy_review_resume',cp)
        self.assertEqual(len(self.prompts),1)

    def test_old_seven_failures_not_respected_after_review_migration(self):
        self.checkpoint(retries={
            'issue:68':{'failures':7,'until':9999999999,'reason':'Independent review incomplete or rejected'},
            'issue:99':{'failures':2,'until':10000,'reason':'Other error'}});self.patches()
        with patch.object(self.w,'_cycle') as cycle,patch.object(self.w.checkout,'checkout_neutral',return_value=True),patch.object(self.w.state,'quota_blocked',return_value=False), \
             patch.object(self.w.state.project,'active_items',return_value=[]):
            self.w.one_iteration()
        cycle.assert_called_once_with('issue',68,URL,None)
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'code')
        self.assertNotIn('issue:68',self.w.state.retry_map())
        self.assertIn('issue:99',self.w.state.retry_map())

    def test_migration_preserves_non_review_retries(self):
        self.checkpoint(retries={'issue:68':{'failures':2,'until':9999999999,'reason':'OpenCode exit 75'}})
        self.w.tasks.migrate_legacy_review(cdb.read_checkpoint(self.w))
        self.assertIn('issue:68',self.w.state.retry_map())

    def test_legacy_pending_review_is_drained_before_new_agent_work(self):
        self.checkpoint(pending={'status':'resuming','session_id':'ses-review'})
        self.patches()
        with patch.object(self.w.execution,'run_wrapper',side_effect=lambda prompt,*args,**kw:(self.prompts.append(prompt),cdb.release_marker(self.w.state.state_home,self.w.state.name),(0,'Old read-only reviewer output'))[-1]):
            self.w._cycle('issue',68,URL,None)
        saved=cdb.read_checkpoint(self.w)
        self.assertEqual(saved['phase'],'code')
        self.assertNotIn('legacy_review_resume',saved)
        self.assertNotIn('ready_sha',saved)
        self.w._cycle('issue',68,URL,None)
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'ci')
        self.assertEqual(len(self.prompts),2)

    def test_review_feedback_survives_migration_into_prompt(self):
        self.checkpoint(feedback='Missing real Docker image test')
        self.patches()
        self.w._cycle('issue',68,URL,None)
        self.assertIn('Missing real Docker image test',self.prompts[0])
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'ci')

    def test_description_only_update_is_allowed(self):
        self.checkpoint('code',feedback='False Docker claim')
        self.patches()
        def agent(prompt,*a,**k):
            self.pr['body']='Production Docker image not built by current CI'
            return 0,'oracle reviewed wording correction'
        with patch.object(self.w.execution,'run_wrapper',side_effect=agent):
            self.w._cycle('issue',68,URL,None)
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'ci')

    def test_new_code_commit_is_allowed(self):
        self.checkpoint('code',feedback='Fix Docker test')
        self.patches()
        with patch.object(self.w.execution,'run_wrapper',side_effect=lambda *a,**k:(self.pr['head'].__setitem__('sha',NEW),(0,'done'))[-1]):
            self.w._cycle('issue',68,URL,None)
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'ci')

    def test_migration_idempotent(self):
        self.checkpoint();first=self.w.tasks.migrate_legacy_review(cdb.read_checkpoint(self.w))
        second=self.w.tasks.migrate_legacy_review(cdb.read_checkpoint(self.w))
        self.assertEqual(first,second)

    def test_no_custom_verdict_token_survives(self):
        s=''.join(p.read_text() for p in controller_parts.source_paths())
        self.assertNotIn('AUTOCONTROLLER_REVIEW_PASS',s)
        self.assertNotIn('AUTOCONTROLLER_REVIEW_FAIL',s)

if __name__=='__main__':unittest.main()
