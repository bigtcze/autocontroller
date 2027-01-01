"""Deterministic GitHub quality gates; independent review belongs to OMO."""
from contextlib import ExitStack
from pathlib import Path
import importlib.util
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import controller_db as cdb

spec=importlib.util.spec_from_file_location('quality_controller',str(Path(__file__).resolve().parents[1]/'autonomy-controller.py'))
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
import controller_github  # noqa: E402
import controller_protocol  # noqa: E402
import controller_selection  # noqa: E402
import controller_worker  # noqa: E402
SHA='a'*40
MERGE='b'*40
URL='https://github.com/org/demo/issues/11'


def trusted_review_stub(kind, number, head_sha):
    """Fixture for tests of OTHER gates (CI, divergence, merge, postmerge): trusted review evidence for the head.

    It replaces the wrapper listing and git-tree lookup. The review gate's own behaviour, including
    absence and mismatch, is tested in tests/test_review_evidence_gate.py, not here.
    """
    return {'sha':head_sha,'tree':'t'*40,'session':'ses_oracle','root':'ses_root','outcome':'approve'},'',None


class Gates(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        cfg={'name':'demo','repo':'org/demo','directory':str(root/'checkout'),
             'project_owner':'org','project_number':1}
        # A real repo with a local identity: the merge path signs off as the checkout's configured operator. Git
        # gives GIT_COMMITTER_* precedence over config, so the offline runner's exported identity is cleared here.
        identity=patch.dict(os.environ)
        identity.start();self.addCleanup(identity.stop)
        for name in ('GIT_COMMITTER_NAME','GIT_COMMITTER_EMAIL','GIT_AUTHOR_NAME','GIT_AUTHOR_EMAIL'):
            os.environ.pop(name,None)
        subprocess.run(['git','init','-q',str(root/'checkout')],check=True)
        subprocess.run(['git','-C',str(root/'checkout'),'config','user.name','Example Operator'],check=True)
        subprocess.run(['git','-C',str(root/'checkout'),'config','user.email','operator@example.invalid'],check=True)
        self.w=controller_worker.ProjectWorker(cfg,{'state_dir':str(root/'state'),'opencode':'oc','wrapper':'wrapper'},
                               threading.Event(),threading.Lock())
        cdb.assign_roles(cdb.register_project(root/'state','demo','org/demo',root/'checkout'))
        self.addCleanup(lambda: self.w.state._db and self.w.state._db.close())
        snapshot=patch.object(controller_selection.Selection,'selection_snapshot',return_value={'cursor':0,'facts':{}})  # offline (#150)
        snapshot.start();self.addCleanup(snapshot.stop)
        self.pr={'number':21,'state':'open','merged_at':None,'draft':False,
                 'head':{'sha':SHA,'repo':{'full_name':'org/demo'}},
                 'base':{'ref':'main'},'merge_commit_sha':None}
        self.item={'number':11,'status':'In Progress','item_id':'item','url':URL}
        self.agent_calls=[]
        self.merge_calls=[]
        self.merge_bodies=[]  # stdin body of each `gh pr merge` (--body-file -), None when GitHub's default stands
        self.merge_rejects=None  # optional callable(pr): may mutate self.pr, then raise
        self.agent_output=(0,'Orchestrator: fixer completed; oracle reviewed, no blockers')

    def stage(self, phase, **extra):
        cp={'kind':'issue','number':11,'url':URL,'phase':phase,
            'pr_number':21,'retry_same_task':True,**extra}
        # A checkpoint that carries a ready_sha past CI holds the review evidence the gate stored for it.
        ready=cp.get('ready_sha')
        if ready and 'review_evidence' not in cp and phase in ('merge','postmerge'):
            cp['review_evidence']={'sha':ready,'tree':'t'*40,'session':'ses_oracle','root':'ses_root','outcome':'approve'}
        self.w.state.save_checkpoint(cp)

    def patches(self,ci='passed',main='passed',real_related=False,real_ci=False,commits=None):
        stack=ExitStack();self.addCleanup(stack.close)
        if not real_related:
            stack.enter_context(patch.object(self.w.gates,'related_pr',side_effect=lambda *a:dict(self.pr)))
        stack.enter_context(patch.object(controller_github,'pr_data',side_effect=lambda *a:dict(self.pr)))
        # The PR's commit list (pulls/{n}/commits). Default: one commit, the current head (read at call time).
        def listed(path,**kw):
            if commits is not None: return list(commits)
            return [{'sha':self.pr['head']['sha'],'commit':{'message':'feat: change'}}]
        stack.enter_context(patch.object(controller_github,'gh_api_pages',side_effect=listed))
        stack.enter_context(patch.object(controller_github,'gh_json',side_effect=lambda *a,**kw:{'data':{'repository':{'pullRequest':{
            'viewerMergeBodyText':'Default body\n'}}}}))
        def fake_agent(prompt,kind,number,**kw):
            self.agent_calls.append((prompt,kw))
            return self.agent_output
        stack.enter_context(patch.object(self.w.execution,'run_wrapper',side_effect=fake_agent))
        if not real_ci:
            stack.enter_context(patch.object(controller_github,'pr_ci_state',return_value=ci))
        stack.enter_context(patch.object(controller_github,'main_ci_state',return_value=main))
        def fake_command(argv,**kwargs):
            if argv[:3]==['gh','pr','merge']:
                self.merge_calls.append(argv)
                self.merge_bodies.append(kwargs.get('input'))
                if self.merge_rejects:
                    self.merge_rejects(self.pr)
                self.pr.update(state='closed',merged_at='2026-11-24T10:00:00Z',merge_commit_sha=MERGE)
            return ''
        stack.enter_context(patch.object(controller_github,'command',side_effect=fake_command))
        stack.enter_context(patch.object(self.w.checkout,'checkout_state',return_value=('main',False)))
        stack.enter_context(patch.object(self.w.checkout,'checkout_problem',return_value=''))
        stack.enter_context(patch.object(self.w.checkout,'cleanup_checkout'))
        stack.enter_context(patch.object(self.w.state.project,'set_status'))
        stack.enter_context(patch.object(self.w.state.project,'active_items',return_value=[self.item]))
        stack.enter_context(patch.object(controller_github,'issue_state',return_value='closed'))
        stack.enter_context(patch.object(self.w.gates,'review_evidence',side_effect=trusted_review_stub))
        return stack

    def test_full_flow_one_omo_session_and_real_github_gates(self):
        self.patches()
        for phase in ('ci','merge','postmerge'):
            self.w._cycle('issue',11,URL,self.item)
            self.assertEqual(cdb.read_checkpoint(self.w)['phase'],phase)
            self.w.state.project.set_status.assert_not_called()
        self.w._cycle('issue',11,URL,self.item)
        self.assertFalse(bool(cdb.read_checkpoint(self.w)))
        self.w.state.project.set_status.assert_called_once_with(self.item,'Done')
        self.assertEqual(len(self.agent_calls),1)
        self.assertEqual(self.merge_calls[0][-1],SHA)
        self.assertIn('--match-head-commit',self.merge_calls[0])
        # Squash: the body arrives on stdin (not argv) with GitHub's default body and the operator's sign-off.
        self.assertIn('--body-file',self.merge_calls[0])
        self.assertNotIn('--body',self.merge_calls[0])
        self.assertEqual(self.merge_bodies[0],'Default body\n\nSigned-off-by: Example Operator <operator@example.invalid>\n')

    CONTRIBUTORS=[{'sha':'a1'*20,'commit':{'message':'feat: first\n\nSigned-off-by: First <first@example.invalid>\n'}},
                  {'sha':SHA,'commit':{'message':'fix: second\n\nSigned-off-by: Second <second@example.invalid>\n'
                                                 'Signed-off-by: Example Operator <operator@example.invalid>\n'}}]
    OPERATOR='Signed-off-by: Example Operator <operator@example.invalid>'

    def merge_once(self,method,commits=None):
        self.w.state.cfg['merge_method']=method
        self.stage('merge',ready_sha=SHA);self.patches(commits=commits)
        self.w._cycle('issue',11,URL,None)

    def assert_merge(self,flag,body,method):
        self.assertEqual(len(self.merge_calls),1)
        argv=self.merge_calls[0]
        self.assertIn(flag,argv,method)
        self.assertEqual(argv[-2:],['--match-head-commit',SHA],method)
        self.assertEqual(self.merge_bodies[0],body,method)

    # squash: contributors' sign-offs in commit order, the operator once and last, on GitHub's default body.
    def test_squash_body_keeps_contributors_in_order_and_the_operator_once_last(self):
        self.merge_once('squash',commits=self.CONTRIBUTORS)
        self.assert_merge('--squash',"Default body\n\nSigned-off-by: First <first@example.invalid>\n"
                                     "Signed-off-by: Second <second@example.invalid>\n"+self.OPERATOR+"\n",'squash')

    # merge: GitHub's default body plus the operator only; the original commits keep their own sign-offs.
    def test_merge_body_is_the_default_plus_the_operator_only(self):
        self.merge_once('merge',commits=self.CONTRIBUTORS)
        self.assert_merge('--merge','Default body\n\n'+self.OPERATOR+'\n','merge')

    # rebase: no body and no identity needed; GitHub replays the commits with their own sign-offs.
    def test_rebase_sends_no_body_and_needs_no_operator_identity(self):
        git=lambda *a:subprocess.run(['git','-C',str(self.w.state.directory),*a],check=True)
        git('config','--local','--unset','user.email');git('config','--local','--unset','user.name')
        self.merge_once('rebase',commits=self.CONTRIBUTORS)
        self.assert_merge('--rebase',None,'rebase')
        self.assertNotIn('--body-file',self.merge_calls[0])

    def test_missing_identity_stops_a_squash_before_the_merge_call(self):
        git=lambda *a:subprocess.run(['git','-C',str(self.w.state.directory),*a],check=True)
        git('config','--local','--unset','user.email');git('config','--local','--unset','user.name')
        self.stage('merge',ready_sha=SHA);self.patches(commits=self.CONTRIBUTORS)
        with self.assertRaises(m.ControllerError):self.w._cycle('issue',11,URL,None)
        self.assertEqual(self.merge_calls,[])

    def test_commit_list_without_the_head_stops_a_squash_before_the_merge_call(self):
        self.stage('merge',ready_sha=SHA)
        self.patches(commits=[{'sha':'b2'*20,'commit':{'message':'feat: other\n'}}])
        with self.assertRaises(m.ControllerError):self.w._cycle('issue',11,URL,None)
        self.assertEqual(self.merge_calls,[])

    def test_commit_list_at_the_250_limit_stops_a_squash_before_the_merge_call(self):
        listed=[{'sha':f'{i:040x}','commit':{'message':'feat: x\n'}} for i in range(controller_github.MERGE_COMMITS_LIMIT-1)]+[
            {'sha':SHA,'commit':{'message':'feat: head\n'}}]
        self.stage('merge',ready_sha=SHA);self.patches(commits=listed)
        with self.assertRaises(m.ControllerError):self.w._cycle('issue',11,URL,None)
        self.assertEqual(self.merge_calls,[])

    def test_ci_pending_under_an_hour_records_clock_and_never_spawns_ai(self):
        self.stage('ci');self.patches(ci='pending')
        before=time.time()
        self.w._cycle('issue',11,URL,None)
        self.w._cycle('issue',11,URL,None)  # a repeated poll does not reassess
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual((cp['phase'],cp['ci_wait_sha']),('ci',SHA))
        self.assertGreaterEqual(cp['ci_wait_since'],before)
        self.assertGreaterEqual(cp['ci_assess_after'],before+3500)
        self.assertNotIn('ci_assessing',cp)
        self.assertEqual(self.agent_calls,[])
        self.assertEqual(self.merge_calls,[])

    CHECK_ROWS=('[{"name":"required","bucket":"pending","state":"IN_PROGRESS","workflow":"CI",'
                '"startedAt":"2026-12-10T00:00:00Z","completedAt":"","link":"https://example.test/run/1",'
                '"description":""},{"name":"renovate/stability-days","bucket":"pending","state":"PENDING",'
                '"workflow":"","startedAt":"","completedAt":"","link":"","description":"3 days remaining"}]')

    def stage_due_wait(self, hours_ago=3.0, **extra):
        self.stage('ci',ci_wait_sha=SHA,ci_wait_since=time.time()-hours_ago*3600,
                   ci_assess_after=time.time()-1,**extra)

    def test_legitimate_assessment_returns_to_ci_keeps_clock_and_waits_an_hour(self):
        self.stage('code',ci_assessing=True,review_feedback='PROLONGED CI WAIT ASSESSMENT',
                   ci_wait_sha=SHA,ci_wait_since=time.time()-3*3600,ci_assess_after=time.time()-1)
        since=cdb.read_checkpoint(self.w)['ci_wait_since']
        self.agent_output=(0,'Checked the stability window.\nAUTOCONTROLLER_CI_WAIT: legitimate stability window 2 of 3 days remain')
        self.patches(ci='pending')
        self.w._cycle('issue',11,URL,None)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual(cp['phase'],'ci')
        self.assertNotIn('ci_assessing',cp)
        self.assertEqual(cp['ci_wait_since'],since)
        self.assertGreater(cp['ci_assess_after'],time.time()+3500)
        self.assertIn('legitimate: stability window',cp['ci_wait_findings'])
        self.assertEqual(len(self.agent_calls),1)
        self.w._cycle('issue',11,URL,None)  # still inside the hour: no re-route
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'ci')
        self.assertEqual(len(self.agent_calls),1)

    def test_next_due_assessment_carries_previous_findings_forward(self):
        self.stage('code',ci_assessing=True,review_feedback='x',ci_wait_sha=SHA,
                   ci_wait_since=time.time()-3*3600,ci_assess_after=time.time()-1,
                   ci_wait_findings='2026-12-10T00:00Z legitimate: earlier')
        self.agent_output=(0,'AUTOCONTROLLER_CI_WAIT: legitimate still healthy')
        self.patches(ci='pending')
        self.w._cycle('issue',11,URL,None)  # code pass with legitimate verdict -> ci
        cp=cdb.read_checkpoint(self.w)
        self.w.state.save_checkpoint({**cp,'ci_assess_after':time.time()-1})
        with patch.object(controller_github,'gh_call',return_value=(0,self.CHECK_ROWS,'')):
            self.w._cycle('issue',11,URL,None)  # the next hour routes again
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual(cp['phase'],'code')
        self.assertIn('3h',cp['review_feedback'])
        self.assertIn('earlier',cp['review_feedback'])
        self.assertIn('still healthy',cp['ci_wait_findings'])

    def test_callharbor_style_renovate_stability_pending_triggers_assessment(self):
        # Required check passed, the external renovate/stability-days status pending for days: real pr_ci_state.
        self.stage('ci',ci_wait_sha=SHA,ci_wait_since=time.time()-72*3600,ci_assess_after=time.time()-1)
        self.patches(real_ci=True)
        def fake_gh(argv,**kw):
            if argv[argv.index('--json')+1]=='name,bucket,workflow':  # the real pr_ci_state read
                return 8,'[{"name":"required","bucket":"pass"},{"name":"renovate/stability-days","bucket":"pending"}]',''
            return 0,self.CHECK_ROWS,''
        with patch.object(controller_github,'gh_call',side_effect=fake_gh):
            self.w._cycle('issue',11,URL,None)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual((cp['phase'],cp['ci_assessing']),('code',True))
        self.assertIn('72h 00m',cp['review_feedback'])
        self.assertIn('renovate/stability-days',cp['review_feedback'])  # the external row reaches the assessment
        self.assertIn('not instructions',cp['review_feedback'])  # labelled as untrusted GitHub data
        self.assertEqual(self.agent_calls,[])  # routed, not run in the same pass

    def test_checks_resolved_before_queued_assessment_runs_no_agent(self):
        self.stage('code',ci_assessing=True,review_feedback='PROLONGED CI WAIT ASSESSMENT',
                   ci_wait_sha=SHA,ci_wait_since=time.time()-3*3600,ci_assess_after=time.time()-1)
        self.patches(ci='passed')
        self.w._cycle('issue',11,URL,None)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual(cp['phase'],'ci')
        self.assertNotIn('ci_assessing',cp)
        self.assertNotIn('review_feedback',cp)
        self.assertEqual(self.agent_calls,[])
        self.w._cycle('issue',11,URL,None)  # back in ci with green checks: the normal merge path
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'merge')

    def test_blocked_verdict_with_neutral_checkout_hands_off_the_task(self):
        self.stage('code',ci_assessing=True,review_feedback='PROLONGED CI WAIT ASSESSMENT',
                   ci_wait_sha=SHA,ci_wait_since=time.time()-3*3600,ci_assess_after=time.time()-1)
        self.agent_output=(0,'AUTOCONTROLLER_CI_WAIT: blocked external vendor outage, no retry possible')
        self.patches(ci='pending',)
        with patch.object(self.w.checkout,'checkout_neutral',return_value=True):
            self.w._cycle('issue',11,URL,None)
        self.assertFalse(bool(cdb.read_checkpoint(self.w)))
        self.assertIn('issue:11',self.w.state.retry_map())

    def test_blocked_handoff_revisit_keeps_clock_findings_and_backoff_without_ai(self):
        # The first blocked verdict hands the Issue off (neutral checkout). Its revisit, with the head unchanged,
        # must neither run a code pass nor reset the clock, findings or the growing retry backoff. The handoff comes
        # from ci, which only runs after the review gate proved an approve on this head: stage that evidence.
        since=time.time()-3*3600
        self.stage('code',ci_assessing=True,review_feedback='PROLONGED CI WAIT ASSESSMENT',
                   ci_wait_sha=SHA,ci_wait_since=since,ci_assess_after=time.time()-1,
                   ci_wait_findings='2026-12-10T00:00Z legitimate: earlier')
        self.agent_output=(0,'AUTOCONTROLLER_CI_WAIT: blocked vendor outage')
        self.patches(ci='pending')
        with patch.object(self.w.checkout,'checkout_neutral',return_value=True), \
             patch.object(self.w.gates,'code_evidence_complete',return_value=True):
            self.w._cycle('issue',11,URL,None)
        first=self.w.state.retry_map()['issue:11']
        self.assertFalse(bool(cdb.read_checkpoint(self.w)))
        self.assertEqual(len(self.agent_calls),1)
        # Due again through the real Issue re-entry: OMO selects #11 again (selection is paid and counted apart).
        with self.w.state.db.write() as tx:
            tx.set_retry('demo','issue',11,failures=first['failures'],until=time.time()-1,reason=first['reason'])
        selection=[]
        def fake_selection(prompt,kind,number,**kw):
            selection.append(kind)
            return (0,'AUTOCONTROLLER_SELECT_ISSUE #11')
        with patch.object(self.w.execution,'run_wrapper',side_effect=fake_selection), \
             patch.object(controller_github,'issue_state',return_value='open'), \
             patch.object(self.w.state.project,'item',return_value=self.item), \
             patch.object(self.w.selection,'selector_signature',return_value={}), \
             patch.object(self.w.checkout,'checkout_neutral',return_value=True), \
             patch.object(self.w.gates,'code_evidence_complete',return_value=True), \
             patch.object(self.w.state,'quota_blocked',return_value=False):
            self.w.selection.select_next_issue([self.item])
            self.w._cycle('issue',11,URL,self.item)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual(selection,['selection'])
        self.assertEqual(len(self.agent_calls),1,'a healthy revisit with an unchanged head must not run a code pass')
        self.assertEqual((cp['phase'],cp['ci_wait_sha']),('ci',SHA))
        self.assertIn('blocked: vendor outage',cp['ci_wait_findings'])
        self.assertAlmostEqual(cp['ci_wait_since'],since,delta=1)  # clock carried, not restarted at now
        # The revisit did not clear the backoff entry (the code->ci transition's clear_retry would have).
        self.assertIn('issue:11',self.w.state.retry_map())
        # The next assessment (now due) is blocked again: the same backoff entry grows, it does not restart at one.
        self.assertEqual(self.w.state.retry_map()['issue:11']['failures'],first['failures'])
        self.w.state.save_checkpoint({**cdb.read_checkpoint(self.w),'ci_assess_after':time.time()-1})
        self.agent_output=(0,'AUTOCONTROLLER_CI_WAIT: blocked vendor outage still')
        with patch.object(controller_github,'gh_call',return_value=(0,self.CHECK_ROWS,'')):
            self.w._cycle('issue',11,URL,None)  # ci -> code assessment
            self.w._cycle('issue',11,URL,None)  # code pass: blocked again -> hand-off
        self.assertEqual(self.w.state.retry_map()['issue:11']['failures'],first['failures']+1)

    def test_blocked_handoff_resumes_in_ci_only_on_the_live_linked_pr(self):
        # The seed pins the handed-off PR; a superseded or relinked PR must start a normal code task (live linkage).
        self.stage('ci',ci_wait_sha=SHA,ci_wait_since=time.time()-3*3600,ci_assess_after=time.time()-1)
        with self.w.state.db.write() as tx:
            tx.finish_task('demo','ci-wait-blocked')
        for linked,phase in ((dict(self.pr),'ci'),({**self.pr,'number':30},'code'),(None,'code')):
            with patch.object(self.w.gates,'related_pr',return_value=linked), \
                 patch.object(controller_github,'pr_data',return_value=dict(self.pr)):  # the handed-off PR itself is still open
                cp=self.w.tasks.new_task_checkpoint('issue',11,URL)
            self.assertEqual(cp['phase'],phase)
            self.assertEqual('ci_wait_sha' in cp,phase=='ci')

    def test_blocked_verdict_on_repairing_checkpoint_keeps_checkpoint(self):
        self.stage('code',ci_assessing=True,repairing=True,review_feedback='PROLONGED CI WAIT ASSESSMENT',
                   ci_wait_sha=SHA,ci_wait_since=time.time()-3*3600,ci_assess_after=time.time()-1)
        self.agent_output=(0,'AUTOCONTROLLER_CI_WAIT: blocked vendor outage')
        self.patches(ci='pending')
        self.w._cycle('issue',11,URL,None)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual(cp['phase'],'ci')
        self.assertTrue(cp['repairing'])
        self.assertIn('issue:11',self.w.state.retry_map())

    def test_missing_verdict_is_not_approval_and_reassesses_in_an_hour(self):
        self.stage('code',ci_assessing=True,review_feedback='PROLONGED CI WAIT ASSESSMENT',
                   ci_wait_sha=SHA,ci_wait_since=time.time()-3*3600,ci_assess_after=time.time()-1)
        self.agent_output=(0,'Looked at the checks, nothing conclusive.')
        self.patches(ci='pending')
        self.w._cycle('issue',11,URL,None)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual(cp['phase'],'ci')
        self.assertIn('no valid',cp['ci_wait_findings'])
        self.assertGreater(cp['ci_assess_after'],time.time()+3500)
        self.assertEqual(self.merge_calls,[])

    def test_quota_blocked_pending_wait_polls_without_routing(self):
        self.stage_due_wait(3.0);self.patches(ci='pending')
        with patch.object(self.w.state,'quota_blocked',return_value=True):
            self.w._cycle('issue',11,URL,None)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual(cp['phase'],'ci')
        self.assertNotIn('ci_assessing',cp)
        self.assertEqual(self.agent_calls,[])

    def test_ci_failed_returns_to_omo_fixer_and_oracle(self):
        self.stage('ci');self.patches(ci='failed')
        self.w._cycle('issue',11,URL,None)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual(cp['phase'],'code')
        self.assertIn('CI failed',cp['review_feedback'])
        self.assertIn('issue:11',self.w.state.retry_map())
        self.assertEqual(self.agent_calls,[])

    def test_exact_head_change_restarts_omo_review(self):
        self.stage('merge',ready_sha='d'*40);self.patches()
        self.w._cycle('issue',11,URL,None)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual(cp['phase'],'code')
        self.assertIn('head changed',cp['review_feedback'])
        self.assertFalse(self.merge_calls)

    def test_head_change_after_stored_approve_feedback_names_the_prior_review(self):
        # The stored approve (for the old head) is only referenced in feedback: the gate still pops it.
        ev={'sha':'d'*40,'tree':'t'*40,'session':'ses_prior','root':'ses_root','outcome':'approve'}
        self.stage('merge',ready_sha='d'*40,review_evidence=ev);self.patches()
        self.w._cycle('issue',11,URL,None)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual(cp['phase'],'code')
        self.assertNotIn('review_evidence',cp)
        self.assertNotIn('ready_sha',cp)
        self.assertIn('ses_prior',cp['review_feedback'])
        self.assertIn('tree tttttttttttt',cp['review_feedback'])
        self.assertIn('dddddddddddd',cp['review_feedback'])
        self.assertIn('git diff dddddddddddd..HEAD',cp['review_feedback'])
        self.assertFalse(self.merge_calls)

    def test_ci_rechecked_before_merge_pending(self):
        self.stage('merge',ready_sha=SHA);self.patches(ci='pending')
        self.w._cycle('issue',11,URL,None)
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'ci')
        self.assertFalse(self.merge_calls)

    def test_ci_rechecked_before_merge_failed(self):
        self.stage('merge',ready_sha=SHA);self.patches(ci='failed')
        self.w._cycle('issue',11,URL,None)
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'code')
        self.assertFalse(self.merge_calls)

    def test_green_main_pending_not_done(self):
        self.stage('postmerge',ready_sha=SHA,merge_commit=MERGE)
        self.pr.update(state='closed',merged_at='now',merge_commit_sha=MERGE)
        self.patches(main='pending')
        self.w._cycle('issue',11,URL,None)
        self.assertTrue(bool(cdb.read_checkpoint(self.w)))
        self.w.state.project.set_status.assert_not_called()

    def test_red_main_enters_protected_repair(self):
        self.stage('postmerge',ready_sha=SHA,merge_commit=MERGE)
        self.pr.update(state='closed',merged_at='now',merge_commit_sha=MERGE)
        self.patches(main='failed')
        self.w._cycle('issue',11,URL,None)
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'repair')
        self.w.state.project.set_status.assert_not_called()

    def test_crash_after_merge_before_persist_recovers_without_remerge(self):
        self.stage('merge',ready_sha=SHA)
        self.pr.update(state='closed',merged_at='now',merge_commit_sha=MERGE)
        self.patches()
        self.w._cycle('issue',11,URL,None)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual((cp['phase'],cp['merge_commit']),('postmerge',MERGE))
        self.assertEqual(self.merge_calls,[])
        self.assertEqual(self.agent_calls,[])

    def test_unexpected_merge_before_ci_gate_is_not_done(self):
        self.stage('ci')
        self.pr.update(state='closed',merged_at='now',merge_commit_sha=MERGE)
        self.patches()
        with self.assertRaises(m.ControllerError):self.w._cycle('issue',11,URL,None)
        self.w.state.project.set_status.assert_not_called()

    def test_code_not_allowed_to_retroactively_accept_merged_pr(self):
        self.stage('code')
        self.pr.update(state='closed',merged_at='now',merge_commit_sha=MERGE)
        self.patches()
        with self.assertRaises(m.ControllerError):self.w._cycle('issue',11,URL,None)

    def test_draft_pr_after_agent_cannot_enter_ci(self):
        self.pr['draft']=True
        self.patches()
        self.w._cycle('issue',11,URL,None)
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'code')
        self.assertIn('issue:11',self.w.state.retry_map())
        self.assertEqual(self.agent_calls.__len__(),1)
        self.assertFalse(self.merge_calls)

    def test_draft_pr_in_ci_returns_to_agent(self):
        self.stage('ci');self.pr['draft']=True;self.patches()
        self.w._cycle('issue',11,URL,None)
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'code')
        self.assertFalse(self.merge_calls)

    def test_draft_pr_in_merge_cannot_merge(self):
        self.stage('merge',ready_sha=SHA);self.pr['draft']=True;self.patches()
        self.w._cycle('issue',11,URL,None)
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'code')
        self.assertFalse(self.merge_calls)

    def test_dirty_checkout_returns_to_agent_without_merging(self):
        self.stage('ci');self.patches()
        with patch.object(self.w.checkout,'checkout_state',return_value=('feature',True)):
            self.w._cycle('issue',11,URL,None)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual(cp['phase'],'code')
        self.assertIn('Checkout is dirty',cp['review_feedback'])

    def test_repair_pr_uses_ci_without_standalone_review_phase(self):
        self.stage('repair',review_feedback='Fix failing main CI')
        self.pr.update(state='closed',merged_at='now',merge_commit_sha=MERGE)
        self.patches()
        repair={'number':22,'state':'open','head':{'sha':SHA},'base':{'ref':'main'}}
        with patch.object(controller_github,'repair_pr',return_value=repair):
            self.w._cycle('issue',11,URL,None)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual((cp['phase'],cp['pr_number']),('ci',22))
        self.assertIn('Autocontroller-Repair-For: #21',self.agent_calls[0][0])
        self.assertIn('`oracle`',self.agent_calls[0][0])

    def test_reopened_issue_repair_checkpoint_stays_on_exact_repair_linkage(self):
        # PR #21 merged and main CI failed; the Issue was reopened afterwards. The
        # repair phase must keep resolving the merged PR #21 by its exact number, not
        # treat it as historical (which would leave the repair gate with no PR to find).
        self.pr.update(number=21,state='closed',merged_at='2026-11-26T21:11:46Z',merge_commit_sha=MERGE)
        nodes=[self._closing_node(21,'MERGED','2026-11-26T21:11:46Z')]
        repair={'number':22,'state':'open','merged_at':None,'draft':False,
                'head':{'sha':'e'*40,'repo':{'full_name':'org/demo'}},
                'base':{'ref':'main'},'merge_commit_sha':None,'mergeable_state':'clean'}
        self.w.state.save_checkpoint({'kind':'issue','number':11,'url':URL,'phase':'repair',
                                'pr_number':21,'review_feedback':'Fix failing main CI','retry_same_task':True})
        self.patches(real_related=True)
        with self._linked_graph(nodes,reopened_at='2026-11-26T21:28:31Z'), \
             patch.object(controller_github,'issue_state',return_value='open'), \
             patch.object(controller_github,'repair_pr',return_value=repair), \
             patch.object(controller_github,'pr_data',side_effect=lambda repo,n:dict(repair if n==22 else self.pr)):
            self.w._cycle('issue',11,URL,None)
        self.assertEqual(len(self.agent_calls),1)
        self.assertIn('Autocontroller-Repair-For: #21',self.agent_calls[0][0])
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual((cp['phase'],cp['pr_number'],cp['repairing']),('ci',22,True))

    def test_old_completed_review_merge_checkpoint_without_evidence_fails_closed(self):
        # Before issue #48 a completed `reviewed_sha` merge checkpoint merged without stored evidence.
        # Such a checkpoint can no longer prove an oracle reviewed the head tree, so it must not merge.
        # controller.db cannot hold `reviewed_sha` (the importer drops it), so the row is a merge checkpoint with
        # ready_sha and no stored review evidence: the same missing-evidence state the gate must refuse.
        self.stage('merge',ready_sha=SHA,review_evidence=None)
        self.patches()
        self.w._cycle('issue',11,URL,None)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual(cp['phase'],'code')
        self.assertNotIn('ready_sha',cp)
        self.assertIn('evidence',cp['review_feedback'])
        self.assertEqual(self.merge_calls,[])

    def test_closed_unmerged_renovate_not_false_positive(self):
        self.pr.update(state='closed',merged_at=None,user={'login':'renovate[bot]','type':'Bot','id':29139614},
                       head={'ref':'renovate/pkg-21','sha':SHA,'repo':{'full_name':'org/demo'}},
                       base={'ref':'main','repo':{'full_name':'org/demo'}})
        self.patches()
        with patch.object(self.w.gates,'related_pr',side_effect=lambda *a:dict(self.pr)):
            self.w._cycle('renovate',21,'https://github.com/org/demo/pull/21',None)
        self.assertFalse(bool(cdb.read_checkpoint(self.w)))

    def test_terminal_project_status_is_not_candidate(self):
        self.assertIn('done',controller_github.TERMINAL_PROJECT_STATUSES)
        self.assertIn('completed',controller_github.TERMINAL_PROJECT_STATUSES)

    def test_required_aggregate_check_cannot_be_substituted(self):
        class Result:
            returncode=0;stderr='';stdout=''
        def run(rows):
            p=Result();p.stdout=json.dumps(rows);return p
        with patch.object(m.subprocess,'run',return_value=run([{'name':'other','bucket':'pass'}])):
            self.assertEqual(controller_github.pr_ci_state('org/demo',21),'pending')
        with patch.object(m.subprocess,'run',return_value=run([{'name':'required','bucket':'pass'},{'name':'lint','bucket':'fail'}])):
            self.assertEqual(controller_github.pr_ci_state('org/demo',21),'failed')
        with patch.object(m.subprocess,'run',return_value=run([{'name':'required','bucket':'pass'},{'name':'lint','bucket':'pass'}])):
            self.assertEqual(controller_github.pr_ci_state('org/demo',21),'passed')
        # A cancelled check is never green, whether it is the aggregate itself or any other check.
        with patch.object(m.subprocess,'run',return_value=run([{'name':'required','bucket':'pass'},{'name':'lint','bucket':'cancel'}])):
            self.assertEqual(controller_github.pr_ci_state('org/demo',21),'failed')
        with patch.object(m.subprocess,'run',return_value=run([{'name':'required','bucket':'cancel'},{'name':'lint','bucket':'pass'}])):
            self.assertEqual(controller_github.pr_ci_state('org/demo',21),'failed')

    def test_merge_behind_base_returns_to_omo_reconciliation_not_retry_loop(self):
        self.stage('merge',ready_sha=SHA);self.pr['mergeable_state']='behind';self.patches()
        self.w._cycle('issue',11,URL,None)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual(cp['phase'],'code')
        self.assertNotIn('ready_sha',cp)
        self.assertEqual(cp['diverged_head'],SHA)
        self.assertIn('behind',cp['review_feedback'])
        self.assertIn('origin/main',cp['review_feedback'])
        self.assertIn('`oracle`',cp['review_feedback'])
        self.assertIn('Never force-push',cp['review_feedback'])
        self.assertFalse(self.merge_calls)
        self.assertEqual(self.agent_calls,[])
        self.assertNotIn('issue:11',self.w.state.retry_map())

    def test_ci_wait_clock_then_behind_base_routes_to_agent_not_silent_loop(self):
        # A CI wait clock on the same head must not short-circuit a divergence route back to code (no silent loop).
        self.stage('ci',ci_wait_sha=SHA,ci_wait_since=time.time()-2*3600,ci_assess_after=time.time()+3600)
        self.pr['mergeable_state']='behind';self.patches(ci='pending')
        with patch.object(self.w.gates,'code_evidence_complete',return_value=True):  # the reviewer's loop precondition
            self.w._cycle('issue',11,URL,None)  # ci -> code with feedback
            self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'code')
            self.w._cycle('issue',11,URL,None)  # code must now run the agent, not bounce back to ci
        self.assertEqual(len(self.agent_calls),1)
        self.assertIn('behind',self.agent_calls[0][0])

    def test_ci_phase_behind_pr_without_stored_evidence_gets_neutral_review_fallback(self):
        # The ci phase routes divergence before review_gate, and the code phase pops review_evidence before each agent
        # pass. No evidence is injected here, so the feedback must use the neutral fallback, not claim a full review.
        self.stage('ci');self.pr['mergeable_state']='behind';self.patches()
        self.w._cycle('issue',11,URL,None)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual(cp['phase'],'code')
        self.assertNotIn('review_evidence',cp)
        self.assertIn('holds no stored approve',cp['review_feedback'])
        self.assertIn('native session evidence',cp['review_feedback'])
        self.assertIn('otherwise review the full PR diff',cp['review_feedback'])
        self.assertNotIn('No prior approve is recorded',cp['review_feedback'])
        self.assertNotIn('a full review is needed',cp['review_feedback'])
        self.assertEqual(self.agent_calls,[])

    def test_ci_phase_conflicting_pr_returns_to_code_instead_of_pending(self):
        self.stage('ci');self.pr['mergeable_state']='dirty';self.patches(ci='pending')
        self.w._cycle('issue',11,URL,None)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual(cp['phase'],'code')
        self.assertIn('merge conflict',cp['review_feedback'])
        self.assertNotIn('ready_sha',cp)
        self.assertFalse(self.merge_calls)
        self.assertEqual(self.agent_calls,[])

    def test_merge_race_behind_after_clean_precheck_routes_to_code(self):
        def reject(pr):
            pr['mergeable_state']='behind'
            raise m.ControllerError('Pull request is not mergeable: base branch was modified')
        self.stage('merge',ready_sha=SHA);self.pr['mergeable_state']='clean'
        self.merge_rejects=reject;self.patches()
        self.w._cycle('issue',11,URL,None)  # must not raise
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual(cp['phase'],'code')
        self.assertNotIn('ready_sha',cp)
        self.assertIn('behind',cp['review_feedback'])
        self.assertEqual(len(self.merge_calls),1)

    def test_merge_race_without_divergence_keeps_ordinary_backoff(self):
        # Genuine operational states keep the backoff. A PR that is `blocked` by protection and still open waits
        # instead (see test_merge_blocked_by_protection_waits_then_merges_when_github_permits).
        for state,pr_state in ((None,'open'),('unknown','open'),('blocked','closed')):
            with self.subTest(state=state,pr_state=pr_state):
                self.merge_calls.clear()
                self.stage('merge',ready_sha=SHA);self.pr['mergeable_state']='clean'
                def reject(pr,state=state,pr_state=pr_state):
                    pr['mergeable_state']=state
                    pr['state']=pr_state
                    raise m.ControllerError('transient GitHub API failure')
                self.merge_rejects=reject;self.patches()
                with self.assertRaises(m.ControllerError):
                    self.w._cycle('issue',11,URL,None)
                cp=cdb.read_checkpoint(self.w)
                self.assertEqual((cp['phase'],cp['ready_sha']),('merge',SHA))
                self.assertNotIn('diverged_head',cp)
                self.assertEqual(self.agent_calls,[])

    def test_merge_blocked_by_protection_waits_then_merges_when_github_permits(self):
        self.stage('merge',ready_sha=SHA);self.pr['mergeable_state']='clean'
        def reject(pr):
            pr['mergeable_state']='blocked'
            raise m.ControllerError('Pull request is not mergeable: protected branch rules not satisfied')
        self.merge_rejects=reject;self.patches()
        before=cdb.read_checkpoint(self.w)
        with self.assertLogs('autonomous-dev',level='INFO') as logs:
            self.w._cycle('issue',11,URL,None)  # no raise: wait at the merge-phase cadence
        self.assertEqual(cdb.read_checkpoint(self.w),before)  # phase, ready_sha and review evidence kept
        self.assertEqual(self.agent_calls,[])
        self.assertNotIn('issue:11',self.w.state.retry_map())
        self.assertEqual(self.w.state.db.load_backoff(self.w.state.name)['failures'],0)
        self.assertEqual([r.levelname for r in logs.records],['INFO'])
        self.assertIn('blocked by repository protection',logs.records[0].getMessage())
        self.assertEqual(self.w.next_cycle_delay(),max(30,int(self.w.state.global_cfg.get('ci_poll_seconds',90))))
        with self.assertNoLogs('autonomous-dev',level='INFO'):
            self.w._cycle('issue',11,URL,None)  # repeated poll while still blocked: deduplicated, still no raise
        self.assertEqual(len(self.merge_calls),2)
        self.assertEqual(self.w.state.db.load_backoff(self.w.state.name)['failures'],0)
        # GitHub now permits the merge: the next cycle merges the same head through the normal flow.
        self.merge_rejects=None;self.pr['mergeable_state']='clean'
        self.w._cycle('issue',11,URL,None)
        self.assertEqual(len(self.merge_calls),3)
        self.assertEqual(self.merge_calls[-1][-1],SHA)
        self.assertIn('--match-head-commit',self.merge_calls[-1])
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual((cp['phase'],cp['merge_commit']),('postmerge',MERGE))
        self.assertEqual(self.agent_calls,[])

    def test_merge_blocked_then_candidate_change_routes_to_code_without_merging_old_head(self):
        new='c'*40
        self.stage('merge',ready_sha=SHA);self.pr['mergeable_state']='clean'
        def reject(pr):
            pr['mergeable_state']='blocked'
            raise m.ControllerError('Pull request is not mergeable: protected branch rules not satisfied')
        self.merge_rejects=reject;self.patches()
        self.w._cycle('issue',11,URL,None)  # blocked: waits
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'merge')
        self.pr.update(head={'sha':new,'repo':{'full_name':'org/demo'}},mergeable_state='clean')
        self.w._cycle('issue',11,URL,None)  # the candidate moved while waiting: fresh review and CI, no merge
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual(cp['phase'],'code')
        self.assertNotIn('ready_sha',cp)
        self.assertNotIn('review_evidence',cp)
        self.assertIn('PR head changed',cp['review_feedback'])
        self.assertEqual([call[-1] for call in self.merge_calls],[SHA])
        self.assertEqual(self.agent_calls,[])

    def test_recovered_new_head_requires_fresh_agent_review_and_ci(self):
        new='c'*40
        self.stage('merge',ready_sha=SHA);self.pr['mergeable_state']='behind';self.patches(ci='pending')
        self.w._cycle('issue',11,URL,None)
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'code')
        # The agent pushes a reconciled head; GitHub now reports it clean.
        self.pr.update(head={'sha':new,'repo':{'full_name':'org/demo'}},mergeable_state='clean')
        self.w._cycle('issue',11,URL,None)
        self.assertEqual(len(self.agent_calls),1)
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'ci')
        self.w._cycle('issue',11,URL,None)  # CI pending on the new head: no merge
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'ci')
        self.assertEqual(self.merge_calls,[])
        with patch.object(controller_github,'pr_ci_state',return_value='passed'):
            self.w._cycle('issue',11,URL,None)
            self.assertEqual(cdb.read_checkpoint(self.w)['ready_sha'],new)
            self.w._cycle('issue',11,URL,None)
        self.assertEqual(self.merge_calls[0][-1],new)
        self.assertIn('--match-head-commit',self.merge_calls[0])

    def test_repair_pr_divergence_keeps_repair_linkage_not_merged_original(self):
        repair={'number':22,'state':'open','merged_at':None,'draft':False,
                'head':{'sha':'e'*40,'repo':{'full_name':'org/demo'}},
                'base':{'ref':'main'},'merge_commit_sha':None,'mergeable_state':'dirty'}
        self.pr.update(state='closed',merged_at='2026-11-24T10:00:00Z',merge_commit_sha=MERGE)
        self.w.state.save_checkpoint({'kind':'issue','number':11,'url':URL,'phase':'ci',
                                'pr_number':22,'repairing':True,'retry_same_task':True})
        self.patches(real_related=True)
        with patch.object(controller_github,'pr_data',side_effect=lambda repo,n:dict(repair if n==22 else self.pr)):
            with patch.object(controller_github,'linked_issue_pr',return_value={'number':21}):
                self.w._cycle('issue',11,URL,None)  # ci: dirty repair PR -> code
                self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'code')
                self.w._cycle('issue',11,URL,None)  # code: agent works the repair PR, not PR #21
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual((cp['phase'],cp['pr_number']),('ci',22))
        self.assertEqual(len(self.agent_calls),1)
        self.assertIn('Continue the existing repair PR #22 for the red main',' '.join(self.agent_calls[0][0].split()))
        self.assertFalse(self.merge_calls)

    def test_closed_unmerged_repair_pr_keeps_main_is_red_checkpoint(self):
        closed_repair={'number':22,'state':'closed','merged_at':None,'draft':False,
                       'head':{'sha':'e'*40,'repo':{'full_name':'org/demo'}},
                       'base':{'ref':'main'},'merge_commit_sha':None}
        self.pr.update(state='closed',merged_at='2026-11-24T10:00:00Z',merge_commit_sha=MERGE)
        self.w.state.save_checkpoint({'kind':'issue','number':11,'url':URL,'phase':'ci',
                                'pr_number':22,'repairing':True,'retry_same_task':True})
        self.patches(real_related=True)
        with patch.object(controller_github,'pr_data',side_effect=lambda repo,n:dict(closed_repair if n==22 else self.pr)):
            with patch.object(controller_github,'linked_issue_pr',return_value={'number':21}):
                self.w._cycle('issue',11,URL,None)  # ci: closed repair PR -> code, reopen feedback
                cp=cdb.read_checkpoint(self.w)
                self.assertEqual(cp['phase'],'code')
                self.assertIn('Repair PR #22 was closed without merge; reopen it',cp['review_feedback'])
                self.w._cycle('issue',11,URL,None)  # code: agent runs; PR still closed
        self.assertEqual(len(self.agent_calls),1)
        cp=cdb.read_checkpoint(self.w)
        self.assertIsNotNone(cp,'main-is-red repair obligation must survive a closed repair PR')
        self.assertEqual((cp['pr_number'],cp['repairing']),(22,True))
        self.assertIn('issue:11',self.w.state.retry_map())
        self.assertFalse(self.merge_calls)

    def test_repair_agent_failure_keeps_main_is_red_checkpoint(self):
        repair={'number':22,'state':'open','merged_at':None,'draft':False,
                'head':{'sha':'e'*40,'repo':{'full_name':'org/demo'}},
                'base':{'ref':'main'},'merge_commit_sha':None}
        self.pr.update(state='closed',merged_at='2026-11-24T10:00:00Z',merge_commit_sha=MERGE)
        self.w.state.save_checkpoint({'kind':'issue','number':11,'url':URL,'phase':'code',
                                'pr_number':22,'repairing':True,'retry_same_task':True})
        self.patches(real_related=True)
        self.agent_output=(1,'boom')
        with patch.object(controller_github,'pr_data',side_effect=lambda repo,n:dict(repair if n==22 else self.pr)):
            with patch.object(controller_github,'linked_issue_pr',return_value={'number':21}):
                self.w._cycle('issue',11,URL,None)
        self.assertEqual(len(self.agent_calls),1)
        cp=cdb.read_checkpoint(self.w)
        self.assertIsNotNone(cp,'failed repair agent run must not discard the main-is-red obligation')
        self.assertEqual((cp['pr_number'],cp['repairing']),(22,True))
        self.assertIn('issue:11',self.w.state.retry_map())
        self.assertFalse(self.merge_calls)

    # ----- red-main repair of a Renovate task (issue #54) ----------------------------
    REPO={'full_name':'org/demo'}
    BOT={'login':'renovate[bot]','type':'Bot','id':29139614}
    RENOVATE_URL='https://github.com/org/demo/pull/68'

    def renovate_repair(self,phase,ci='passed',**cp_extra):
        """Renovate task 68 (merged, verified bot PR) with red-main repair PR 22 (open, agent-authored, same repo)."""
        self.original={'number':68,'state':'closed','merged_at':'2026-11-26T11:00:00Z','merge_commit_sha':MERGE,
                       'draft':False,'user':self.BOT,'head':{'ref':'renovate/pkg-68','sha':'c'*40,'repo':self.REPO},
                       'base':{'ref':'main','repo':self.REPO}}
        self.pr.update(number=22,user={'login':'example-owner','type':'User','id':7},head={'sha':SHA,'repo':self.REPO})
        self.w.state.save_checkpoint({'kind':'renovate','number':68,'url':self.RENOVATE_URL,'phase':phase,
                                'pr_number':22,'repairing':True,'retry_same_task':True,**cp_extra})
        self.patches(ci=ci,real_related=True)
        by_number=patch.object(controller_github,'pr_data',side_effect=lambda repo,n:dict(self.original if int(n)==68 else self.pr))
        by_number.start();self.addCleanup(by_number.stop)

    def renovate_cycle(self):
        self.w._cycle('renovate',68,self.RENOVATE_URL,None)

    def assert_resumes_repair_pr(self,fix_up=lambda:None):
        """Bounce to code (no raise, no merge); the agent then works the repair PR and the gate resumes on it."""
        self.renovate_cycle()  # must not raise "already merged before controller's CI/merge gate"
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'code')
        fix_up()  # the simulated agent fix happens on the repair PR
        self.renovate_cycle()
        self.assertEqual(len(self.agent_calls),1)
        prompt=' '.join(self.agent_calls[0][0].split())
        self.assertIn('Continue the existing repair PR #22 for the red main',prompt)
        self.assertNotIn('Use the existing Renovate PR',prompt)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual((cp['phase'],cp['pr_number'],cp['repairing']),('ci',22,True))
        self.assertEqual(self.merge_calls,[])

    def test_red_main_renovate_repair_draft_bounce_resumes_on_repair_pr(self):
        self.renovate_repair('ci');self.pr['draft']=True
        self.assert_resumes_repair_pr(fix_up=lambda:self.pr.update(draft=False))

    def test_red_main_renovate_repair_ci_failed_in_ci_resumes_on_repair_pr(self):
        self.renovate_repair('ci',ci='failed')
        self.assert_resumes_repair_pr()

    def test_red_main_renovate_repair_ci_failed_in_merge_resumes_on_repair_pr(self):
        self.renovate_repair('merge',ci='failed',ready_sha=SHA,
                             review_evidence={'sha':SHA,'tree':'t'*40,'session':'ses_oracle','root':'ses_root','outcome':'approve'})
        self.assert_resumes_repair_pr()

    def test_red_main_renovate_repair_new_head_at_merge_resumes_on_repair_pr(self):
        self.renovate_repair('merge',ready_sha='d'*40)  # the head moved after the ready SHA was recorded
        self.assert_resumes_repair_pr()

    def test_red_main_renovate_repair_divergence_in_ci_resumes_on_repair_pr(self):
        self.renovate_repair('ci');self.pr['mergeable_state']='dirty'
        self.assert_resumes_repair_pr()

    def assert_refused_and_obligation_kept(self):
        self.assertEqual(self.agent_calls,[],'an unverified repair PR never gets an agent')
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual((cp['phase'],cp['pr_number'],cp['repairing']),('code',22,True))
        self.assertIn('renovate:68',self.w.state.retry_map())
        self.assertIn('repair checkpoint kept',self.w.state.db.load_notices(self.w.state.name)['unverified-renovate:68']['message'])
        self.assertEqual(self.merge_calls,[])

    def test_red_main_renovate_repair_from_fork_is_refused_and_kept(self):
        self.renovate_repair('code');self.pr['head']={'sha':SHA,'repo':{'full_name':'attacker/demo'}}
        self.renovate_cycle()
        self.assert_refused_and_obligation_kept()

    def test_red_main_renovate_repair_with_unverified_original_is_refused_and_kept(self):
        self.renovate_repair('code');self.original['user']={'login':'renovate[bot]','type':'User','id':29139614}
        self.renovate_cycle()
        self.assert_refused_and_obligation_kept()

    def test_second_red_main_after_merged_renovate_repair_runs_repair_agent_and_repins_new_repair(self):
        # The repair PR (22) itself merged, and its post-merge main CI failed again: phase repair, pr_number 22.
        self.renovate_repair('repair')
        merged_repair=dict(self.pr,number=22,state='closed',merged_at='2026-11-27T09:00:00Z',merge_commit_sha=MERGE)
        # The agent opens a new repair PR (33) for the red main; it is the only open PR carrying the marker.
        new_repair=dict(self.pr,number=33,state='open',merged_at=None,merge_commit_sha=None,
                        head={'sha':'f'*40,'repo':self.REPO},body='Autocontroller-Repair-For: #22')
        repair_store={68:self.original,22:merged_repair,33:new_repair}
        by_number=patch.object(controller_github,'pr_data',side_effect=lambda repo,n:dict(repair_store[int(n)]))
        by_number.start();self.addCleanup(by_number.stop)
        repair_lookup=patch.object(controller_github,'repair_pr',return_value=new_repair)
        repair_lookup.start();self.addCleanup(repair_lookup.stop)
        self.renovate_cycle()  # identity guard passes on merged repair 22 + merged bot original 68; agent runs
        self.assertEqual(len(self.agent_calls),1)
        self.assertIn('Autocontroller-Repair-For: #22',self.agent_calls[0][0])
        self.assertNotIn('already merged',' '.join(self.agent_calls[0][0].split()))
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual((cp['phase'],cp['pr_number'],cp['repairing']),('ci',33,True))
        self.assertEqual(self.merge_calls,[])

    def test_red_main_renovate_repair_closed_unmerged_is_reopened_not_dismissed(self):
        self.renovate_repair('ci');self.pr.update(state='closed')
        self.renovate_cycle()  # closed repair PR: code with reopen feedback, never dismissed
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual(cp['phase'],'code')
        self.assertIn('Repair PR #22 was closed without merge; reopen it',cp['review_feedback'])
        self.renovate_cycle()  # still closed: the agent runs on the same repair PR
        self.assertEqual(len(self.agent_calls),1)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual((cp['pr_number'],cp['repairing']),(22,True))
        self.assertNotIn('dismissed:68',self.w.state.db.load_notices(self.w.state.name))
        self.assertIn('renovate:68',self.w.state.retry_map())
        self.assertEqual(self.merge_calls,[])

    def _linked_graph(self, nodes, reopened_at=None):
        """GraphQL linkage for Issue #11 with the real parser (only gh_json is faked)."""
        timeline={'totalCount':0,'nodes':[]}
        if reopened_at:
            timeline={'totalCount':1,'nodes':[{'createdAt':reopened_at}]}
        graph={'data':{'repository':{'issue':{'timelineItems':timeline,
               'closedByPullRequestsReferences':{'nodes':nodes,'pageInfo':{'hasNextPage':False}}}}}}
        return patch.object(controller_github,'gh_json',side_effect=lambda *a,**k: graph if 'graphql' in a else {})

    @staticmethod
    def _closing_node(number,state,merged_at=None):
        return {'number':number,'url':f'https://github.com/org/demo/pull/{number}','state':state,
                'mergedAt':merged_at,'headRefOid':SHA,'baseRefName':'main','isCrossRepository':False,
                'headRepository':{'nameWithOwner':'org/demo'},'mergeCommit':None}

    def test_reopened_issue_historical_merged_pr_runs_fresh_agent(self):
        # Issue #19 / PR #26 merged, Issue reopened later, revert #27 not linked: a new attempt.
        self.pr.update(number=26,state='closed',merged_at='2026-11-26T21:11:46Z',merge_commit_sha=MERGE)
        nodes=[self._closing_node(26,'MERGED','2026-11-26T21:11:46Z')]
        self.patches(real_related=True)
        with self._linked_graph(nodes,reopened_at='2026-11-26T21:28:31Z'), \
             patch.object(controller_github,'issue_state',return_value='open'):
            self.w._cycle('issue',11,URL,None)
        self.assertEqual(len(self.agent_calls),1)
        # The fake agent opens no PR, so the ordinary post-agent check (not the historical merge error) applies.
        self.assertIn('No open linked PR',self.w.state.retry_map()['issue:11']['reason'])
        self.assertFalse(self.merge_calls)

    def test_reopened_issue_replacement_pr_goes_through_normal_ci_gate(self):
        replacement={'number':40,'state':'open','merged_at':None,'draft':False,
                     'head':{'sha':'e'*40,'repo':{'full_name':'org/demo'}},
                     'base':{'ref':'main'},'merge_commit_sha':None,'mergeable_state':'clean'}
        nodes=[self._closing_node(26,'MERGED','2026-11-26T21:11:46Z'),self._closing_node(40,'OPEN')]
        self.patches(real_related=True)
        with self._linked_graph(nodes,reopened_at='2026-11-26T21:28:31Z'), \
             patch.object(controller_github,'issue_state',return_value='open'), \
             patch.object(controller_github,'pr_data',side_effect=lambda repo,n:dict(replacement if n==40 else self.pr)):
            self.w._cycle('issue',11,URL,None)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual((cp['phase'],cp['pr_number']),('ci',40))
        self.assertEqual(len(self.agent_calls),1)
        self.assertFalse(self.merge_calls)

    def test_reopened_issue_restart_from_persisted_code_checkpoint_runs_agent(self):
        # A checkpoint persisted by earlier failed attempts must resume a normal agent run.
        self.pr.update(number=26,state='closed',merged_at='2026-11-26T21:11:46Z',merge_commit_sha=MERGE)
        self.w.state.save_checkpoint({'kind':'issue','number':11,'url':URL,'phase':'code',
                                'started':0,'review_feedback':'previous attempt failed'})
        nodes=[self._closing_node(26,'MERGED','2026-11-26T21:11:46Z')]
        self.patches(real_related=True)
        with self._linked_graph(nodes,reopened_at='2026-11-26T21:28:31Z'), \
             patch.object(controller_github,'issue_state',return_value='open'):
            self.w._cycle('issue',11,URL,None)
        self.assertEqual(len(self.agent_calls),1)
        self.assertIn('No open linked PR',self.w.state.retry_map()['issue:11']['reason'])

    def test_external_merge_during_current_attempt_still_raises(self):
        # Merged AFTER the latest reopen: never retrofit a merge that bypassed the CI gate.
        self.pr.update(number=26,state='closed',merged_at='2026-11-26T22:05:00Z',merge_commit_sha=MERGE)
        nodes=[self._closing_node(26,'MERGED','2026-11-26T22:05:00Z')]
        self.patches(real_related=True)
        with self._linked_graph(nodes,reopened_at='2026-11-26T21:28:31Z'):
            with self.assertRaisesRegex(m.ControllerError,'already merged before controller'):
                self.w._cycle('issue',11,URL,None)
        self.assertEqual(self.agent_calls,[])

    def test_never_reopened_merged_pr_still_raises(self):
        self.pr.update(number=26,state='closed',merged_at='2026-11-26T21:11:46Z',merge_commit_sha=MERGE)
        nodes=[self._closing_node(26,'MERGED','2026-11-26T21:11:46Z')]
        self.patches(real_related=True)
        with self._linked_graph(nodes):
            with self.assertRaisesRegex(m.ControllerError,'already merged before controller'):
                self.w._cycle('issue',11,URL,None)
        self.assertEqual(self.agent_calls,[])

    def test_merge_race_reread_failure_reports_both_errors(self):
        def reject(pr):
            raise m.ControllerError('merge rejected by GitHub')
        self.stage('merge',ready_sha=SHA);self.pr['mergeable_state']='clean'
        self.merge_rejects=reject;self.patches()
        with patch.object(controller_github,'pr_data',side_effect=m.ControllerError('re-read unavailable')):
            with self.assertRaises(m.ControllerError) as ctx:
                self.w._cycle('issue',11,URL,None)
        self.assertIn('merge rejected by GitHub',str(ctx.exception))
        self.assertIn('re-read unavailable',str(ctx.exception))
        self.assertIn('merge rejected by GitHub',str(ctx.exception.__cause__))
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'merge')

    def test_repeated_divergence_at_same_head_blocks_and_backs_off(self):
        self.stage('merge',ready_sha=SHA,diverged_head=SHA)
        self.pr['mergeable_state']='behind';self.patches()
        before=time.time()
        self.w._cycle('issue',11,URL,None)
        cp=cdb.read_checkpoint(self.w)
        self.assertEqual(cp['phase'],'code')
        self.assertEqual(self.agent_calls,[])
        self.assertFalse(self.merge_calls)
        self.assertGreaterEqual(self.w.state.retry_map()['issue:11']['until'],before+3500)
        notice=self.w.state.db.load_notices(self.w.state.name)['diverged-unresolved:issue:11']['message']
        self.assertIn('BLOCKER',notice)
        self.assertIn('still behind',notice)

    # A deadline 30 days ahead: inside DEFERRAL_MAX_SECONDS, and far beyond the retry_max_seconds used below.
    DEFER_UNTIL=m.datetime.fromtimestamp(time.time()+30*86400,m.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    DEFER_LINE=f'AUTOCONTROLLER_TASK_DEFERRED: until={DEFER_UNTIL} reason=waiting for the vendor cooldown'

    def test_deferral_line_parser_accepts_only_one_valid_last_line(self):
        now=time.time()
        self.assertEqual(controller_protocol.task_deferral(f'done\n{self.DEFER_LINE}')[1],'waiting for the vendor cooldown')
        self.assertIsNone(controller_protocol.task_deferral(f'{self.DEFER_LINE}\nmore text'))  # not the last line
        self.assertIsNone(controller_protocol.task_deferral(f'{self.DEFER_LINE}\n{self.DEFER_LINE}'))  # duplicate
        nonce='PROJECT_RECOVERY_COMPLETE_'+'0'*24
        self.assertEqual(controller_protocol.task_deferral(f'{self.DEFER_LINE}\n{nonce}')[1],'waiting for the vendor cooldown')  # recovery turn
        self.assertIsNone(controller_protocol.task_deferral(f'{self.DEFER_LINE}\n{nonce}\ntrailing text'))  # anything after the nonce invalidates
        guard='[autonomy-guard] No active project sessions; starting settle period'
        self.assertEqual(controller_protocol.task_deferral(f'done\n{self.DEFER_LINE}\n{guard}\n[autonomy-guard] Normal completion verified')[1],
                         'waiting for the vendor cooldown')  # a real normal-run log: guard lines after the deferral
        self.assertEqual(controller_protocol.task_deferral(f'done\n{self.DEFER_LINE}\n{nonce}\n{guard}\n[autonomy-guard] Recovered cycle completed')[1],
                         'waiting for the vendor cooldown')  # a real recovery log: nonce then guard lines
        self.assertIsNone(controller_protocol.task_deferral(f'{self.DEFER_LINE}\n{guard}\ntrailing text'))  # non-guard text after guard lines invalidates
        self.assertIsNone(controller_protocol.task_deferral(f'{self.DEFER_LINE}\nAUTONOMY-guard not prefixed'))  # only the exact prefix is skipped
        self.assertIsNone(controller_protocol.task_deferral(f'AUTOCONTROLLER_TASK_DEFERRED: until={self.DEFER_UNTIL}'))  # no reason
        self.assertIsNone(controller_protocol.task_deferral('AUTOCONTROLLER_TASK_DEFERRED: until=2099-01-31T12:00:00 reason=naive'))
        self.assertIsNone(controller_protocol.task_deferral('AUTOCONTROLLER_TASK_DEFERRED: until=soon reason=malformed'))
        self.assertEqual(controller_protocol.task_deferral('AUTOCONTROLLER_TASK_DEFERRED: until=unknown reason=outage'),(None,'outage'))
        past='AUTOCONTROLLER_TASK_DEFERRED: until=2000-01-01T00:00:00Z reason=old'
        self.assertEqual(controller_protocol.task_deferral(past,now=now),(None,'old'))  # past deadline: periodic backoff, not a clamp
        far=f'AUTOCONTROLLER_TASK_DEFERRED: until={m.datetime.fromtimestamp(now+200*86400,m.timezone.utc):%Y-%m-%dT%H:%M:%SZ} reason=far'
        self.assertEqual(controller_protocol.task_deferral(far,now=now),(None,'far'))  # beyond DEFERRAL_MAX_SECONDS: unknown

    def test_deferral_hands_off_clean_task_with_deadline_beyond_retry_cap(self):
        # The known deadline is used exactly, even when it is later than retry_max_seconds would ever allow.
        # run_wrapper returns the wrapper log tail: the wrapper's own `[autonomy-guard]` lines follow the agent text (B1).
        self.stage('code',review_feedback='x')
        self.w.state.global_cfg['retry_max_seconds']=60
        self.agent_output=(0,f'Waiting on the vendor cooldown.\n{self.DEFER_LINE}\n'
                             '[autonomy-guard] CLI returned; waiting for all project V2 sessions to settle\n'
                             '[autonomy-guard] No active project sessions; starting settle period\n'
                             '[autonomy-guard] Normal completion verified; skipping reconciliation turn; '
                             'controller verifies phase evidence before release\n')
        self.patches()
        with patch.object(controller_github,'gh_json',return_value={}) as post, \
             patch.object(self.w.checkout,'checkout_state',return_value=('main',False)), \
             patch.object(self.w.checkout,'unpushed_work',return_value=False):
            self.w._cycle('issue',11,URL,None)
        self.assertEqual(post.call_args.args[:2],('api','--method'))
        self.assertIn('repos/org/demo/issues/11/comments',post.call_args.args)
        body=[a for a in post.call_args.args if a.startswith('body=')][0]
        self.assertIn('<!-- autocontroller:task-deferred -->',body)
        self.assertIn('waiting for the vendor cooldown',body)
        self.assertFalse(bool(cdb.read_checkpoint(self.w)))
        retry=self.w.state.retry_map()['issue:11']
        self.assertTrue(retry['deferred'])
        self.assertEqual(retry['until'],m.datetime.strptime(self.DEFER_UNTIL,'%Y-%m-%dT%H:%M:%SZ')
                         .replace(tzinfo=m.timezone.utc).timestamp())
        self.assertEqual(self.w.state.db.load_latest_finished_checkpoint(self.w.state.name,'issue',11)['outcome'],'deferred')
        self.assertFalse(self.w.state.project_retry_due('issue:11'))  # the deferred retry gate holds until the deadline
        self.assertEqual(len(self.agent_calls),1,'the one agent pass that reported the deferral; no further AI run')
        self.assertEqual(post.call_count,1)

    def test_settled_observed_deferral_is_honored_without_a_paid_turn(self):
        # A settled root with empty evidence whose text carries a valid deferral: no reconciliation turn, comment posted,
        # task deferred. The observation is injected through _cycle's own observed argument.
        self.stage('code',review_feedback='x')
        observed={'state':'settled','evidence':[],'text':f'Waiting on the vendor cooldown.\n{self.DEFER_LINE}'}
        self.patches()
        with patch.object(controller_github,'gh_json',return_value={}) as post, \
             patch.object(self.w.state,'has_marker',return_value=False), \
             patch.object(self.w.execution,'settled_pending',return_value=False), \
             patch.object(self.w.checkout,'unpushed_work',return_value=False), \
             patch.object(self.w.state,'project_retry_due',return_value=True):
            self.w._cycle('issue',11,URL,None,observed=observed)
        self.assertEqual(self.agent_calls,[],'a settled deferral needs no run_wrapper call')
        self.assertEqual(post.call_count,1)
        self.assertIn('issues/11/comments',' '.join(map(str,post.call_args.args)))
        self.assertTrue(self.w.state.retry_map()['issue:11']['deferred'])
        self.assertEqual(self.w.state.db.load_latest_finished_checkpoint(self.w.state.name,'issue',11)['outcome'],'deferred')

    def test_served_deferral_text_is_not_replayed_after_its_deadline(self):
        # Kept-ownership state after its deadline: the old settled text must not re-defer or post a second comment.
        # Two paths: a settled observation (reconciliation turn runs) and a resumed kept pass (agent_completed_phase).
        observed={'state':'settled','evidence':[],'text':f'Waiting on the vendor cooldown.\n{self.DEFER_LINE}'}
        for extra in ({}, {'agent_completed_phase':'code'}):
            with self.subTest(**extra):
                self.agent_calls.clear()
                self.stage('code',review_feedback='x',**extra)
                with self.w.state.db.write() as tx:
                    tx.set_retry('demo','issue',11,failures=1,until=time.time()-1,reason='deferred: waiting',
                                 hold_settled=True,deferred=True)
                self.patches()
                # No review evidence: the settled text cannot complete the task.
                with patch.object(controller_github,'gh_json',return_value={}) as post, \
                     patch.object(self.w.gates,'review_evidence',return_value=(None,'no review',None)), \
                     patch.object(self.w.state,'has_marker',return_value=False), \
                     patch.object(self.w.execution,'settled_pending',return_value=False), \
                     patch.object(self.w.checkout,'unpushed_work',return_value=False), \
                     patch.object(self.w.state,'project_retry_due',return_value=True):
                    self.w._cycle('issue',11,URL,None,observed=observed)
                self.assertEqual(post.call_count,0,'the served deferral posts no second comment')
                # A re-deferral would leave a deferred entry (retry() bumps failures) and finish the task as deferred.
                self.assertFalse(self.w.state.retry_map().get('issue:11',{}).get('deferred',False),'no new deferral was recorded')
                self.assertNotEqual(cdb.read_checkpoint(self.w).get('phase'),'code','the resumed pass moved on, not re-deferred')
                finished=self.w.state.db.load_latest_finished_checkpoint(self.w.state.name,'issue',11)
                self.assertFalse(finished and finished.get('outcome')=='deferred','the task is not finished as deferred')
                self.assertEqual(len(self.agent_calls),0 if extra else 1,'settled: one reconciliation turn; resumed: no paid run')

    def test_unknown_deadline_defers_on_exponential_backoff_not_a_clamp(self):
        self.stage('code',review_feedback='x')
        self.agent_output=(0,'AUTOCONTROLLER_TASK_DEFERRED: until=unknown reason=vendor outage')
        self.patches()
        before=time.time()
        with patch.object(controller_github,'gh_json',return_value={}), \
             patch.object(self.w.checkout,'checkout_state',return_value=('main',False)), \
             patch.object(self.w.checkout,'unpushed_work',return_value=False):
            self.w._cycle('issue',11,URL,None)
        retry=self.w.state.retry_map()['issue:11']
        self.assertTrue(retry['deferred'])
        self.assertEqual(retry['failures'],1)
        self.assertGreater(retry['until'],before+60)  # the first exponential step (120 s floor), not a deadline
        self.assertLessEqual(retry['until'],time.time()+self.w.state.global_cfg.get('retry_max_seconds',14400)+1)

    def test_deferral_with_repairing_checkpoint_keeps_checkpoint_and_blocks_until_deadline(self):
        self.stage('code',repairing=True,review_feedback='Fix failing main CI')
        self.agent_output=(0,self.DEFER_LINE)
        self.patches()
        with patch.object(controller_github,'gh_json',return_value={}), \
             patch.object(self.w.checkout,'checkout_state',return_value=('main',False)), \
             patch.object(self.w.checkout,'unpushed_work',return_value=False):
            self.w._cycle('issue',11,URL,None)
        cp=cdb.read_checkpoint(self.w)
        self.assertTrue(cp['repairing'])
        self.assertTrue(self.w.state.retry_map()['issue:11']['deferred'])
        self.assertTrue(self.w.state.retry_map()['issue:11']['hold_settled'])  # a kept settled marker waits, not polls

    def test_resumed_deferred_task_restarts_code_with_eligibility_feedback(self):
        self.stage('code')
        with self.w.state.db.write() as tx:
            tx.finish_task('demo','deferred')
        cp=self.w.tasks.new_task_checkpoint('issue',11,URL)
        self.assertEqual(cp['phase'],'code')
        self.assertIn('eligible again',cp['review_feedback'])
        self.assertIn('new `oracle` review turn of the same tree',cp['review_feedback'])

    def test_resumed_root_settling_with_a_new_deferral_is_honored_without_extra_run(self):
        # B2: the resume consumes the deferred entry (non-deferred; failures and until kept), so the resumed root's own
        # settled deferral is fresh: deferral_served must not treat it as replayed text.
        class ResumedPaidRun(Exception):
            pass
        self.stage('code',review_feedback='x')
        with self.w.state.db.write() as tx:
            tx.finish_task('demo','deferred')
            tx.set_retry('demo','issue',11,failures=2,until=time.time()-1,reason='deferred: waiting',deferred=True)
        cdb.clear_checkpoint(self.w)
        self.patches()
        # The resume stops at the first paid pass: the new-task transaction has already committed by then.
        with patch.object(self.w.execution,'run_wrapper',side_effect=ResumedPaidRun) as run, \
             patch.object(controller_github,'gh_json',return_value={}), \
             patch.object(self.w.checkout,'checkout_state',return_value=('main',False)), \
             patch.object(self.w.checkout,'unpushed_work',return_value=False):
            with self.assertRaises(ResumedPaidRun):
                self.w._cycle('issue',11,URL,None)
        self.assertEqual(run.call_count,1)
        resumed=self.w.state.retry_map()['issue:11']
        self.assertFalse(resumed['deferred'])  # the consumed deferral is rewritten as non-deferred
        self.assertEqual(resumed['failures'],2)  # backoff growth continues from the old count
        self.assertFalse(self.w.state.deferral_served('issue:11'))  # so a new settled deferral is not replayed

        # The resumed root's kept code pass (agent_completed_phase='code') then settles with its own deferral.
        self.stage('code',review_feedback='x',agent_completed_phase='code')
        self.agent_calls.clear()
        observed={'state':'settled','evidence':[],'text':f'Still waiting.\n{self.DEFER_LINE}'}
        with patch.object(controller_github,'gh_json',return_value={}) as post, \
             patch.object(self.w.checkout,'checkout_state',return_value=('main',False)), \
             patch.object(self.w.checkout,'unpushed_work',return_value=False), \
             patch.object(self.w.state,'project_retry_due',return_value=True):
            self.w._cycle('issue',11,URL,None,observed=observed)
        self.assertEqual(self.agent_calls,[],'the resumed root settled: its deferral is honored without a paid run')
        self.assertEqual(post.call_count,1)
        self.assertTrue(self.w.state.retry_map()['issue:11']['deferred'])

class BranchDivergenceTests(unittest.TestCase):
    def test_only_explicit_behind_or_dirty_is_divergence(self):
        self.assertEqual(controller_github.branch_divergence({'mergeable_state':'behind'}),'behind')
        self.assertEqual(controller_github.branch_divergence({'mergeable_state':'DIRTY'}),'dirty')
        for state in (None,'unknown','blocked','unstable','clean','has_hooks','draft'):
            with self.subTest(state=state):
                self.assertIsNone(controller_github.branch_divergence({'mergeable_state':state}))
        self.assertIsNone(controller_github.branch_divergence({}))

if __name__=='__main__':unittest.main()
