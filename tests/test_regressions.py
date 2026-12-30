"""Tests for production hazards missed by the initial 26 happy-path tests."""
import importlib.util
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import dco  # noqa: E402
import controller_parts  # noqa: E402
import controller_db as cdb
import json
import subprocess
import sys
import time

spec=importlib.util.spec_from_file_location('reviewed_controller',str(Path(__file__).resolve().parents[1]/'autonomy-controller.py'))
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
import controller_base  # noqa: E402
import controller_github  # noqa: E402
import controller_protocol  # noqa: E402
import controller_execution  # noqa: E402
import controller_worker  # noqa: E402


def issue(n,status='Backlog'):
    return {'number':n,'status':status,'item_id':f'pvti-{n}','title':'test','url':f'https://github.com/own/repo/issues/{n}'}

# Realistic live REST shape of a genuine same-repository Renovate PR.
RENOVATE_BOT={'login':'renovate[bot]','type':'Bot','id':29139614}
def renovate_pr(number,**kw):
    pr={'number':number,'state':'open','merged_at':None,'draft':False,'user':RENOVATE_BOT,
        'head':{'ref':f'renovate/pkg-{number}','repo':{'full_name':'own/repo'}},
        'base':{'ref':'main','repo':{'full_name':'own/repo'}}}
    pr.update(kw);return pr


def set_fresh_root(worker, reason):
    """Request a fresh root on the owned task, as the timeout or budget path writes it (keeps any count)."""
    record = worker.budget.recovery_record() or {'task': 'issue:1', 'phase': 'code', 'evidence': worker.budget.recovery_evidence(), 'count': 0}
    cdb.seed_recovery(worker, {**record, 'fresh_root_due': reason})


class Regressions(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.repo=Path(self.tmp.name)/'repo'
        self.repo.mkdir()
        subprocess.run(['git','init','-q','-b','main',str(self.repo)],check=True)
        cfg={'name':'example','repo':'own/repo','directory':str(self.repo),'project_owner':'own','project_number':1}
        global_cfg={'state_dir':str(Path(self.tmp.name)/'state'),'wrapper':str(Path(self.tmp.name)/'wrapper.py'),'opencode':str(Path(self.tmp.name)/'opencode')}
        self.w=controller_worker.ProjectWorker(cfg,global_cfg,threading.Event(),threading.Lock())
        cdb.assign_roles(cdb.register_project(Path(self.tmp.name)/'state','example','own/repo',self.repo))
        self.addCleanup(lambda: self.w.state._db and self.w.state._db.close())
        self.w.state.pdir.mkdir(parents=True)
        # The one-time legacy reconciliation has its own offline tests (test_release_coordinator.py).
        self.w.workflow.reconcile_legacy_workflow_issues=lambda: None

    def test_unset_project_status_is_automatic_backlog(self):
        item=controller_github.normalize_project_item({'type':'ISSUE','content':{'type':'Issue','url':'https://github.com/own/repo/issues/1'}},'own/repo')
        self.assertEqual(item['status'],'Backlog')

    def test_pagination_fail_closed(self):
        node={'id':'1','type':'ISSUE','status':{'name':'Backlog'},'content':{'__typename':'Issue','title':'ticket','url':'https://github.com/own/repo/issues/1'}}
        conn={'totalCount':2,'pageInfo':{'hasNextPage':False,'endCursor':None},'nodes':[node]}
        page={'data':{'repositoryOwner':{'projectV2':{'items':conn}}}}
        with patch.object(controller_github,'gh_call',return_value=(0,json.dumps(page),'')):
            with self.assertRaises(m.ControllerError):self.w.state.project.active_items()

    def test_retry_item_omitted_from_agent_candidates(self):
        cdb.seed_retry(self.w,'issue:1',{'until':time.time()+500})
        with patch.object(self.w.state,'quota_blocked',return_value=False), \
             patch.object(controller_github,'renovate_prs',return_value=[]), \
             patch.object(self.w.state.project,'active_items',return_value=[issue(1)]), \
             patch.object(self.w.selection,'select_next_issue') as select:
            self.w.one_iteration()
            select.assert_not_called()

    def test_pending_error_backoff_is_obeyed(self):
        cdb.seed_checkpoint(self.w,{'kind':'issue','number':1,'url':issue(1)['url']})
        cdb.seed_retry(self.w,'issue:1',{'until':time.time()+500})
        cdb.seed_marker(self.w.state.state_home,self.w.state.name,{'status':'resuming','session_id':'ses-test'})
        with patch.object(self.w.state,'quota_blocked',return_value=False),patch.object(self.w.execution,'observe_pending',return_value={'state':'stopped','evidence':[],'text':''}),patch.object(self.w,'_cycle') as cycle, \
             patch.object(self.w.state.project,'active_items',return_value=[]):
            value=self.w.one_iteration()
            self.assertGreater(value,100)
            cycle.assert_not_called()

    def test_pending_recovers_when_retry_due(self):
        cdb.seed_checkpoint(self.w,{'kind':'issue','number':1,'url':issue(1)['url']})
        cdb.seed_marker(self.w.state.state_home,self.w.state.name,{'status':'resuming','session_id':'ses-test'})
        with patch.object(self.w.state,'quota_blocked',return_value=False),patch.object(self.w.execution,'observe_pending',return_value={'state':'settled','evidence':[],'text':''}),patch.object(self.w,'_cycle') as cycle, \
             patch.object(self.w.state.project,'active_items',return_value=[]):
            self.w.one_iteration();cycle.assert_called_once()

    def test_dirty_checkout_requires_checkpoint(self):
        (self.repo/'unfinished.txt').write_text('work')
        with patch.object(self.w.state,'quota_blocked',return_value=False),patch.object(controller_github,'renovate_prs') as prs:
            with self.assertRaises(m.ControllerError):self.w.one_iteration()
            prs.assert_not_called()

    def test_dirty_checkout_resumes_same_target_only(self):
        (self.repo/'unfinished.txt').write_text('work')
        cdb.seed_checkpoint(self.w,{'kind':'issue','number':17,'url':issue(17)['url']})
        with patch.object(self.w.state,'quota_blocked',return_value=False),patch.object(self.w,'_cycle') as cycle,patch.object(controller_github,'renovate_prs') as prs, \
             patch.object(self.w.state.project,'active_items',return_value=[]):
            self.w.one_iteration();cycle.assert_called_once_with('issue',17,issue(17)['url'],None)
            prs.assert_not_called()

    def test_nondefault_branch_requires_same_checkpoint(self):
        subprocess.run(['git','-C',str(self.repo),'checkout','-q','-b','feature'],check=True)
        cdb.seed_checkpoint(self.w,{'kind':'renovate','number':2,'url':'https://github.com/own/repo/pull/2'})
        with patch.object(self.w.state,'quota_blocked',return_value=False),patch.object(self.w,'_cycle') as cycle, \
             patch.object(self.w.state.project,'active_items',return_value=[]):
            self.w.one_iteration();cycle.assert_called_once_with('renovate',2,'https://github.com/own/repo/pull/2',None)

    def test_pre_session_quota_retry_keeps_exact_target(self):
        cdb.seed_checkpoint(self.w,{'kind':'issue','number':9,'url':issue(9)['url'],'retry_same_task':True})
        with patch.object(self.w.state,'quota_blocked',return_value=False),patch.object(self.w,'_cycle') as cycle,patch.object(controller_github,'renovate_prs') as prs, \
             patch.object(self.w.state.project,'active_items',return_value=[]):
            self.w.one_iteration();cycle.assert_called_once_with('issue',9,issue(9)['url'],None);prs.assert_not_called()

    def test_closed_unmerged_pr_is_dismissed_not_successfully_merged(self):
        pr=renovate_pr(8,state='closed')
        with patch.object(self.w.gates,'related_pr',return_value=pr),patch.object(self.w.execution,'run_wrapper') as run, \
             self.assertLogs('autonomous-dev',level='INFO') as logs:
            self.w._cycle('renovate',8,'https://github.com/own/repo/pull/8',None)
        self.assertIn('WITHOUT merge',' '.join(logs.output))
        self.assertFalse(bool(cdb.read_checkpoint(self.w)))
        run.assert_not_called()

    def test_open_pr_proceeds_to_review_but_not_done(self):
        pr=renovate_pr(8)
        with patch.object(self.w.gates,'related_pr',return_value=pr),patch.object(self.w.execution,'run_wrapper',return_value=(0,'')), \
             patch.object(self.w.state,'quota_blocked',return_value=False):
            self.w._cycle('renovate',8,'https://github.com/own/repo/pull/8',None)
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'ci')

    def test_dirty_checkout_after_verified_merge_prevents_done(self):
        pr=renovate_pr(8,state='closed',merged_at='2026-11-24T10:00:00Z',merge_commit_sha='b'*40)
        cdb.seed_checkpoint(self.w,{'kind':'renovate','number':8,'url':'https://github.com/own/repo/pull/8',
                                          'phase':'postmerge','pr_number':8,'merge_commit':'b'*40})
        (self.repo/'temp.txt').write_text('uncommitted')
        with patch.object(self.w.gates,'related_pr',return_value=pr),patch.object(controller_github,'main_ci_state',return_value='passed'), \
             patch.object(self.w.state.project,'set_status') as status:
            with self.assertRaises(m.ControllerError):
                self.w._cycle('renovate',8,'https://github.com/own/repo/pull/8',None)
        status.assert_not_called()
        self.assertTrue(bool(cdb.read_checkpoint(self.w)))

    def test_nonquota_error_preserves_pending_and_defers_retry(self):
        cdb.seed_checkpoint(self.w,{'kind':'renovate','number':5,'url':'https://github.com/own/repo/pull/5','phase':'code'})
        cdb.seed_marker(self.w.state.state_home,self.w.state.name,{'status':'resuming','session_id':'ses-test'})
        with patch.object(self.w.gates,'related_pr',return_value=renovate_pr(5)), \
             patch.object(self.w.execution,'observe_pending',return_value={'state':'stopped','evidence':[],'text':''}), \
             patch.object(self.w.execution,'run_wrapper',return_value=(78,'Agent not found: orchestrator')):
            self.w._cycle('renovate',5,'https://github.com/own/repo/pull/5',None)
            self.assertTrue(self.w.state.has_marker())
            self.assertGreater(self.w.state.retry_map()['renovate:5']['until'],time.time()+500)
            self.assertFalse(self.w.state.quota_blocked())

    def test_quota_text_without_native_observation_does_not_block(self):
        with patch.object(self.w.gates,'related_pr',return_value=None),patch.object(controller_github,'issue_state',return_value='open'),patch.object(self.w.execution,'run_wrapper',return_value=(78,'HTTP 429 rate limit exceeded')),patch.object(controller_github,'command',return_value=''),patch.object(self.w.checkout,'checkout_neutral',return_value=True):
            self.w._cycle('issue',9,issue(9)['url'],None)
            self.assertFalse(self.w.state.quota_blocked())

    def test_process_group_liveness_ignores_ended_process(self):
        child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(0.2)'],start_new_session=True)
        self.addCleanup(lambda: child.poll() is None and child.kill())
        self.assertTrue(self.w.execution.group_alive(child.pid))
        child.wait(timeout=4)
        self.assertFalse(self.w.execution.group_alive(child.pid))

    def test_postmerge_gate_uses_the_configured_workflow_and_names_it(self):
        self.w.state.cfg['required_workflow']='ci.yml'
        pr=renovate_pr(8,state='closed',merged_at='2026-11-24T10:00:00Z',merge_commit_sha='b'*40)
        cdb.seed_checkpoint(self.w,{'kind':'renovate','number':8,'url':'https://github.com/own/repo/pull/8',
                                          'phase':'postmerge','pr_number':8,'merge_commit':'b'*40,'ready_sha':'a'*40})
        with patch.object(self.w.gates,'related_pr',return_value=pr),patch.object(controller_github,'main_ci_state',return_value='pending') as ci, \
             patch.object(self.w.state.project,'set_status') as status:
            self.w._cycle('renovate',8,'https://github.com/own/repo/pull/8',None)
        ci.assert_called_with('own/repo','b'*40,'ci.yml')
        status.assert_not_called()
        self.assertIn('ci.yml on merged main commit',self.w.state.db.load_notices(self.w.state.name)['main-ci:renovate:8']['message'])

    def test_main_ci_state_error_names_the_workflow_it_could_not_read(self):
        with patch.object(controller_github,'gh_json',return_value={'total_count':0}):
            with self.assertRaisesRegex(m.ControllerError,'Cannot verify ci.yml on main'):
                controller_github.main_ci_state('own/repo','a'*40,'ci.yml')

    def test_controller_state_is_outside_checkout(self):
        self.assertNotIn(self.repo,self.w.state.pdir.parents)


if __name__=='__main__':unittest.main()

class AgentSelectionTests(unittest.TestCase):
    def test_python_priority_is_not_an_issue_selector(self):
        self.assertFalse(controller_parts.defines(m,'pick_issue'))
        selection=controller_protocol.selection_prompt('own/repo',[issue(1,'In Progress'),
                             {**issue(9),'priority':'P0'}])
        self.assertIn('Choose based on engineering judgment',selection)
        self.assertIn('not issue numbers',selection)


class FreshRootFlagTests(unittest.TestCase):
    """Issue #85: only a real recovery-run execution timeout requests a fresh root (rc 124, stop unset)."""

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.repo=Path(self.tmp.name)/'repo'
        self.repo.mkdir()
        subprocess.run(['git','init','-q','-b','main',str(self.repo)],check=True)
        # run_wrapper checks the operator's identity and installs the commit hook before any agent starts. These tests
        # patch subprocess.run wholesale, which the real git calls would share, so both dco entry points are stubbed and
        # their order is recorded in self.events. The real hook and identity are covered in test_dco.py.
        self.events=[]
        def identity(checkout):
            self.events.append('identity')
            return 'Example Operator <operator@example.invalid>'
        def install(checkout):
            self.events.append('hook')
            return 'current'
        for name,stub in (('operator_identity',identity),('install_commit_hook',install)):
            patcher=patch.object(dco,name,side_effect=stub);patcher.start();self.addCleanup(patcher.stop)
        cfg={'name':'example','repo':'own/repo','directory':str(self.repo),'project_owner':'own','project_number':1}
        global_cfg={'state_dir':str(Path(self.tmp.name)/'state'),'wrapper':str(Path(self.tmp.name)/'wrapper.py'),
                    'opencode':str(Path(self.tmp.name)/'opencode'),'cycle_timeout_seconds':1}
        self.stop=threading.Event()
        self.w=controller_worker.ProjectWorker(cfg,global_cfg,self.stop,threading.Lock())
        cdb.assign_roles(cdb.register_project(Path(self.tmp.name)/'state','example','own/repo',self.repo))
        self.addCleanup(lambda: self.w.state._db and self.w.state._db.close())
        cdb.seed_checkpoint(self.w,{'kind':'issue','number':1,'url':'https://github.com/own/repo/issues/1'})
        self.w.state.pdir.mkdir(parents=True)
        # No model-stall probe (no OpenCode event stream) in these fake-process runs.
        self.w.stall.stall_next=float('inf')
        # The fake process pid must never reach a real os.killpg on this host.
        killpg=patch.object(m.os,'killpg');killpg.start();self.addCleanup(killpg.stop)

    class _Proc:
        """A fake wrapper process that never exits on its own, so the timeout or stop path runs."""
        pid=4242
        def poll(self): return None
        def wait(self,timeout=None): return -15

    def run_once(self,*,marker,stop_during=False,timeout=1):
        if marker: cdb.seed_marker(self.w.state.state_home,self.w.state.name,{'status':'running','title':'t'})
        def launch(*args, **kwargs):
            if stop_during: self.stop.set()
            return self._Proc()
        with patch.object(m.subprocess,'Popen',side_effect=launch), \
             patch.object(m.subprocess,'run') as run, \
             patch.object(self.w.execution,'drain_group'), patch.object(self.w.execution,'prune_logs'), \
             patch.object(self.w.execution,'memory_gate'), patch.object(self.w.state,'env',return_value={}):
            run.return_value=subprocess.CompletedProcess([],0,'','')
            rc,_=self.w.execution.run_wrapper('PROMPT','issue',1,timeout_seconds=timeout)
        return rc

    def test_timeout_of_a_recovery_run_sets_the_flag(self):
        self.assertEqual(self.run_once(marker=True),124)
        self.assertTrue((self.w.budget.fresh_root_due() is not None))

    def test_timeout_of_the_initial_run_does_not_set_the_flag(self):
        self.assertEqual(self.run_once(marker=False),124)
        self.assertFalse((self.w.budget.fresh_root_due() is not None), 'no recovery marker means a plain retry, not a fresh root')

    def test_stop_during_a_recovery_run_does_not_set_the_flag(self):
        self.assertEqual(self.run_once(marker=True,stop_during=True),124)
        self.assertFalse((self.w.budget.fresh_root_due() is not None), 'controller shutdown is not a recovery timeout')

    def test_wrapper_killed_by_sigterm_while_stopping_is_an_operator_stop_not_a_failure(self):
        """#338: `systemctl stop` (KillMode=control-group) SIGTERMs the wrapper too, and the wrapper has no handler,
        so it can be dead, exit -15, before the controller's loop sees the stop. The stop must return 124 (the rc of
        the stopped path), and the post-run memory_gate must not run, since it would raise and record a backoff."""
        class SignalKilled:
            pid=4244
            def poll(self): return -15
            def wait(self,timeout=None): return -15
        def popen(*args,**kwargs):
            # The wrapper is started, then the same SIGTERM sets the controller stop and kills the wrapper. The stop
            # is set after the start (run_wrapper returns early if stop is already set), and the loop sees the dead
            # process first, so it never enters the stop branch.
            self.stop.set()
            return SignalKilled()
        self.w.state.global_cfg['_memory_runtime']=object()  # memory configured: the owned session must be interrupted
        with patch.object(m.subprocess,'Popen',side_effect=popen), \
             patch.object(m.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'','')), \
             patch.object(self.w.execution,'drain_group'), patch.object(self.w.execution,'prune_logs'), \
             patch.object(self.w.execution,'memory_gate') as gate, \
             patch.object(self.w.execution,'interrupt_memory_session') as interrupt, \
             patch.object(self.w.state,'env',return_value={}):
            rc,_=self.w.execution.run_wrapper('PROMPT','issue',1,timeout_seconds=60)
        self.assertEqual(rc,124, 'an operator stop returns the stopped rc, not a failure')
        # memory_gate runs once before the spawn and again after the run. The post-run call is the one that raises
        # "Controller stopping" and so records a backoff; a stop must return before it.
        self.assertEqual(gate.call_count,1, 'only the pre-spawn gate runs; the post-run gate would record a backoff')
        self.assertTrue(interrupt.called, 'the owned session is interrupted when the memory runtime is configured')
        self.assertFalse((self.w.budget.fresh_root_due() is not None))

    def test_sigterm_exit_just_before_the_controller_stop_is_still_an_operator_stop(self):
        """#338 signal ordering: the wrapper exits -15 first; the controller's own SIGTERM handler sets stop a moment
        later, during the bounded wait. The fake sets stop from inside that wait, so the ordering is deterministic."""
        class SignalKilled:
            pid=4247
            def poll(self): return -15
            def wait(self,timeout=None): return -15
        # The controller's SIGTERM handler sets stop while the bounded wait (state.stop.wait) is running. Setting it
        # from the wait itself makes the ordering deterministic: the wait returns True and the stop path is taken.
        class StopDuringWait(threading.Event):
            def wait(self_, timeout=None):
                self_.set()  # the controller's handler sets this event during the bounded wait
                return True
        self.w.state.stop=StopDuringWait()
        self.w.state.global_cfg['_memory_runtime']=object()
        with patch.object(m.subprocess,'Popen',return_value=SignalKilled()), \
             patch.object(m.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'','')), \
             patch.object(self.w.execution,'drain_group'), patch.object(self.w.execution,'prune_logs'), \
             patch.object(self.w.execution,'memory_gate') as gate, \
             patch.object(self.w.execution,'interrupt_memory_session') as interrupt, \
             patch.object(self.w.state,'env',return_value={}):
            rc,_=self.w.execution.run_wrapper('PROMPT','issue',1,timeout_seconds=60)
        self.assertEqual(rc,124, 'a SIGTERM exit followed by the controller stop is an operator stop')
        self.assertEqual(gate.call_count,1, 'the post-run gate must not refuse and record a backoff')
        self.assertTrue(interrupt.called)

    def test_sigterm_exit_without_a_controller_stop_keeps_the_failure_path(self):
        """A SIGTERM exit the controller did not cause (no stop set) is still an ordinary failure, not a stop."""
        class SignalKilled:
            pid=4245
            def poll(self): return -15
            def wait(self,timeout=None): return -15
        with patch.object(m.subprocess,'Popen',return_value=SignalKilled()), \
             patch.object(m.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'','')), \
             patch.object(self.w.execution,'drain_group'), patch.object(self.w.execution,'prune_logs'), \
             patch.object(self.w.execution,'memory_gate') as gate, \
             patch.object(self.w.execution,'interrupt_memory_session') as interrupt, \
             patch.object(self.w.state,'env',return_value={}):
            rc,_=self.w.execution.run_wrapper('PROMPT','issue',1,timeout_seconds=60)
        self.assertEqual(rc,-15)
        self.assertTrue(gate.called, 'a non-stop exit keeps the normal post-run path')
        self.assertFalse(interrupt.called)

    def test_failed_retire_defers_the_fresh_root_and_keeps_the_flag(self):
        set_fresh_root(self.w,'timeout')
        with patch.object(m.subprocess,'run',return_value=subprocess.CompletedProcess([],2,'','not verified')) as run, \
             patch.object(m.subprocess,'Popen') as popen, patch.object(self.w.execution,'memory_gate'), \
             patch.object(self.w.state,'env',return_value={}):
            rc,tail=self.w.execution.run_wrapper('PROMPT','issue',1)
        self.assertEqual(rc,75)
        self.assertIn('fresh root deferred',tail)
        self.assertFalse(popen.called, 'no fresh root may start while the old root is unverified')
        self.assertTrue((self.w.budget.fresh_root_due() is not None))
        self.assertIn('--retire-timed-out-root',run.call_args.args[0])

    def test_checkout_refused_retire_in_selection_keeps_the_timeout_request(self):
        """#260: exit 3 (stopped root, unsafe checkout) only drops the request in a recovery phase; selection keeps it."""
        set_fresh_root(self.w,'timeout')
        refused=subprocess.CompletedProcess([],controller_execution.RETIRE_CHECKOUT_REFUSED,'','checkout needs repair first')
        with patch.object(m.subprocess,'run',return_value=refused), patch.object(m.subprocess,'Popen') as popen, \
             patch.object(self.w.execution,'memory_gate'), patch.object(self.w.state,'env',return_value={}):
            rc,tail=self.w.execution.run_wrapper('PROMPT','issue',1,phase='selection')
        self.assertEqual(rc,75)
        self.assertIn('previous root not verified inactive',tail)
        self.assertFalse(popen.called, 'no run may start while the timed-out root is kept')
        self.assertEqual(self.w.budget.fresh_root_due(),'timeout','the selection phase keeps the timeout request')

    def test_quota_or_other_exit_during_a_recovery_run_returns_its_rc_and_sets_no_flag(self):
        """A recovery run that exits on its own (quota text in the log) keeps its rc, never the timeout path."""
        class Exited:
            pid=4243
            def __init__(self,rc,output): self.rc=rc; self.output=output
            def poll(self): return self.rc
            def wait(self,timeout=None): return self.rc
        for rc in (1,78):
            with self.subTest(rc=rc):
                self.w.budget.set_recovery_record(None)
                cdb.seed_marker(self.w.state.state_home,self.w.state.name,{'status':'running','title':'t'})
                def fake_popen(argv,cwd=None,env=None,stdout=None,stderr=None,start_new_session=None,*,rc=rc,**kw):
                    stdout.write('HTTP 429 Too Many Requests: quota reached\n')
                    return Exited(rc,stdout)
                with patch.object(m.subprocess,'Popen',side_effect=fake_popen), \
                     patch.object(m.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'','')), \
                     patch.object(self.w.execution,'drain_group'), patch.object(self.w.execution,'prune_logs'), \
                     patch.object(self.w.execution,'memory_gate'), patch.object(self.w.state,'env',return_value={}):
                    got,tail=self.w.execution.run_wrapper('PROMPT','issue',1,timeout_seconds=60)
                self.assertEqual(got,rc)
                self.assertIn('429',tail)
                self.assertFalse((self.w.budget.fresh_root_due() is not None), 'a non-timeout exit never requests a fresh root')

    def _run_recording_agent(self):
        """Run run_wrapper once; the fake agent process records 'agent' in self.events when it would start."""
        def popen(*args, **kwargs):
            self.events.append('agent')
            self.stop.set()  # the fake agent never exits; the stop path ends the run (stop must be set after the start)
            return self._Proc()
        with patch.object(m.subprocess,'Popen',side_effect=popen), \
             patch.object(m.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'','')), \
             patch.object(self.w.execution,'drain_group'), patch.object(self.w.execution,'prune_logs'), \
             patch.object(self.w.execution,'memory_gate'), patch.object(self.w.state,'env',return_value={}):
            return self.w.execution.run_wrapper('PROMPT','issue',1,timeout_seconds=1)

    def test_commit_hook_is_installed_before_the_agent_starts(self):
        self._run_recording_agent()
        self.assertEqual(self.events[:3], ['identity', 'hook', 'agent'], self.events)

    def test_missing_identity_stops_the_run_before_any_agent_starts(self):
        with patch.object(dco,'operator_identity',side_effect=dco.DcoError('no identity')):
            with self.assertRaises(m.ControllerError):
                self._run_recording_agent()
        self.assertNotIn('agent', self.events, 'no agent process may start without the operator identity')
        self.assertNotIn('hook', self.events, 'no hook is installed when the identity is missing')

    def test_successful_retire_clears_the_flag_before_the_fresh_root(self):
        set_fresh_root(self.w,'timeout')
        with patch.object(m.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'','')), \
             patch.object(m.subprocess,'Popen',return_value=self._Proc()) as popen, \
             patch.object(self.w.execution,'drain_group'), patch.object(self.w.execution,'prune_logs'), \
             patch.object(self.w.execution,'memory_gate'), patch.object(self.w.state,'env',return_value={}):
            self.w.execution.run_wrapper('PROMPT','issue',1,timeout_seconds=1)
        self.assertFalse((self.w.budget.fresh_root_due() is not None))
        self.assertTrue(popen.called)


class SameRootRecoveryBudgetTests(unittest.TestCase):
    """Issue #92: two ineffective same-root recovery attempts over unchanged evidence force a fresh root.

    The count lives in recovery.json, is keyed by task, phase and an authoritative evidence signature
    (HEAD and the porcelain status digest), and survives restarts. The retire step is the existing wrapper path.
    """
    GIT=['git','-c','user.name=t','-c','user.email=t@example.invalid']

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.repo=Path(self.tmp.name)/'repo'
        self.repo.mkdir()
        subprocess.run(['git','init','-q','-b','main',str(self.repo)],check=True)
        subprocess.run(self.GIT+['-C',str(self.repo),'commit','-q','--allow-empty','-m','init'],check=True)
        self.cfg={'name':'example','repo':'own/repo','directory':str(self.repo),'project_owner':'own','project_number':1}
        self.global_cfg={'state_dir':str(Path(self.tmp.name)/'state'),'wrapper':str(Path(self.tmp.name)/'wrapper.py'),
                         'opencode':str(Path(self.tmp.name)/'opencode')}
        self.real_run=subprocess.run
        self.real_popen=subprocess.Popen
        self.retires=[]
        cdb.assign_roles(cdb.register_project(Path(self.tmp.name)/'state','example','own/repo',self.repo))
        self.addCleanup(lambda: self.w.state._db and self.w.state._db.close())
        self.w=self.worker()
        self.w.state.pdir.mkdir(parents=True)
        self.url='https://github.com/own/repo/issues/1'
        cdb.seed_marker(self.w.state.state_home,self.w.state.name,{'status':'running','title':'t'})
        cdb.seed_checkpoint(self.w,{'kind':'issue','number':1,'url':self.url,'phase':'code'})
        cdb.seed_retry(self.w,'issue:1',{'failures':1,'until':0,'reason':'OpenCode exit 1'})

    def worker(self):
        """A new ProjectWorker over the same state directory (a process restart); its database handle is closed on cleanup."""
        worker=controller_worker.ProjectWorker(self.cfg,self.global_cfg,threading.Event(),threading.Lock())
        self.addCleanup(lambda: worker.state._db and worker.state._db.close())
        return worker

    class _Exited:
        pid=4300
        def __init__(self,rc): self.rc=rc
        def poll(self): return self.rc
        def wait(self,timeout=None): return self.rc

    def run_recovery(self,worker):
        """One admitted run while the marker exists. The fake OpenCode exits on its own (rc 1, no stop)."""
        prompts=[]
        real_run=self.real_run
        real_popen=self.real_popen
        def fake_popen(argv,*args,**kw):
            # Only the OpenCode wrapper launch is faked; git inside the controller runs for real.
            if argv[1:2]!=[str(self.w.state.wrapper)]:
                return real_popen(argv,*args,**kw)
            prompts.append(argv[-1])
            # The wrapper records an admitted recovery turn on the marker (resume_turn increments resume_attempts).
            # A fresh root (after a retirement) starts with no marker yet, so there is nothing to increment.
            if worker.state.has_marker():
                marker=cdb.read_marker(worker.state.state_home,worker.state.name)
                marker['resume_attempts']=int(marker.get('resume_attempts',0))+1
                cdb.seed_marker(worker.state.state_home,worker.state.name,marker)
            return self._Exited(1)
        def fake_run(argv,**kw):
            if '--observe-pending' in argv:
                return subprocess.CompletedProcess(argv,0,self.STOPPED,'')
            if '--retire-timed-out-root' in argv:
                self.retires.append(argv)
                cdb.release_marker(worker.state.state_home,worker.state.name)  # the wrapper removes the marker only after a verified retire
                return subprocess.CompletedProcess(argv,0,'','')
            return real_run(argv,**kw)
        with patch.object(m.subprocess,'Popen',side_effect=fake_popen), patch.object(m.subprocess,'run',side_effect=fake_run), \
             patch.object(worker.state,'quota_blocked',return_value=False), patch.object(worker.execution,'drain_group'), \
             patch.object(worker.execution,'prune_logs'), patch.object(worker.execution,'memory_gate'), patch.object(worker.state,'env',return_value={}):
            rc,_=worker.execution.run_wrapper('PROMPT','issue',1,timeout_seconds=60)
        self.assertEqual(rc,1)
        return prompts[-1]

    retire_refused=False
    # After a failed run the controller asks the wrapper for the root's state: stopped, without any AI failure evidence.
    STOPPED=json.dumps({'state':'stopped','evidence':[],'text':''})

    def _identity(self):
        """The owned checkpoint without its revision: what the task identity assertions compare."""
        cp=cdb.read_checkpoint(self.w);cp.pop('revision',None);return cp

    def fake_wrapper_run(self,worker,*,admit):
        """One run through run_wrapper. admit=True: the wrapper spawns a recovery turn (resume_attempts increments).

        admit=False: a refusal before any turn; the marker keeps resume_attempts unchanged. The OpenCode launch
        is faked in both cases; retirement honours self.retire_refused.
        """
        real_run=self.real_run
        real_popen=self.real_popen
        def fake_popen(argv,*args,**kw):
            if argv[1:2]!=[str(self.w.state.wrapper)]:
                return real_popen(argv,*args,**kw)
            if admit:
                marker=cdb.read_marker(worker.state.state_home,worker.state.name)
                marker['resume_attempts']=int(marker.get('resume_attempts',0))+1
                cdb.seed_marker(worker.state.state_home,worker.state.name,marker)
            return self._Exited(1)
        def fake_run(argv,**kw):
            if '--observe-pending' in argv:
                return subprocess.CompletedProcess(argv,0,self.STOPPED,'')
            if '--retire-timed-out-root' in argv:
                self.retires.append(argv)
                if self.retire_refused:
                    return subprocess.CompletedProcess(argv,2,'','refused')
                cdb.release_marker(worker.state.state_home,worker.state.name)
                return subprocess.CompletedProcess(argv,0,'','')
            return real_run(argv,**kw)
        with patch.object(m.subprocess,'Popen',side_effect=fake_popen), patch.object(m.subprocess,'run',side_effect=fake_run), \
             patch.object(worker.state,'quota_blocked',return_value=False), patch.object(worker.execution,'drain_group'), \
             patch.object(worker.execution,'prune_logs'), patch.object(worker.execution,'memory_gate'), patch.object(worker.state,'env',return_value={}):
            return worker.execution.run_wrapper('PROMPT','issue',1,timeout_seconds=60)

    def run_admitted(self,worker):
        rc,_=self.fake_wrapper_run(worker,admit=True)
        self.assertEqual(rc,1)
        return 1

    def run_admitted_expect_rc(self,worker):
        rc,_=self.fake_wrapper_run(worker,admit=True)
        return rc

    def run_refused(self,worker):
        rc,_=self.fake_wrapper_run(worker,admit=False)
        return rc

    def budget_counts_to_threshold(self):
        """Two admitted, ineffective attempts over unchanged evidence: the record reaches the threshold."""
        self.run_admitted(self.w)
        self.run_admitted(self.w)

    def test_two_ineffective_recovery_attempts_force_a_fresh_root_after_a_restart(self):
        (self.repo/'notes.txt').write_text('uncommitted\n')
        checkpoint_before=self._identity()
        self.assertEqual(self.run_recovery(self.w),'PROMPT')           # attempt 1 (count 1 after it returns)
        self.assertEqual(self.run_recovery(self.w),'PROMPT')           # attempt 2 (count 2 after it returns)
        self.assertEqual(self.retires,[],'two ineffective attempts alone do not retire the root')
        restarted=self.worker()                                         # the count survives the restart
        prompt=self.run_recovery(restarted)
        self.assertEqual(len(self.retires),1,'the third admission retires the ineffective root first')
        self.assertIn('Recovery context',prompt)
        self.assertIn('2 recovery attempts',prompt)
        self.assertIn('OpenCode exit 1',prompt,'the last retry reason is carried into the fresh prompt')
        self.assertTrue(prompt.endswith('PROMPT'),'the original work prompt is kept after the context')
        self.assertEqual((self.repo/'notes.txt').read_text(),'uncommitted\n','dirty changes survive the replacement')
        self.assertEqual(self._identity(),checkpoint_before,'task identity and checkpoint are unchanged')
        self.assertFalse((self.w.budget.recovery_record() is not None),'the count is reset once the fresh root is admitted')
        self.assertFalse((self.w.budget.fresh_root_due() is not None))

    def test_material_evidence_change_resets_the_count_and_forces_no_fresh_root(self):
        self.run_recovery(self.w)
        self.run_recovery(self.w)
        subprocess.run(self.GIT+['-C',str(self.repo),'commit','-q','--allow-empty','-m','progress'],check=True)
        prompt=self.run_recovery(self.w)
        self.assertEqual(self.retires,[],'a new commit is material progress: the root is not replaced')
        self.assertNotIn('Recovery context',prompt)
        self.assertEqual(self.w.budget.recovery_record()['count'],1,'the new signature restarts the count at 1')

    def test_active_root_is_never_counted_or_retired(self):
        """An active owned root is waited on: no reconciliation, no recovery count, no retirement.

        Seeds a real count first, so an implementation that counted or retired an active root would change it.
        """
        cdb.seed_recovery(self.w,{'task':'issue:1','phase':'code','evidence':{'head':'x','status':'y'},'count':1})
        before=self.w.budget.recovery_record()
        with patch.object(self.w.state,'quota_blocked',return_value=False),patch.object(self.w,'_cycle') as cycle, \
             patch.object(self.w.execution,'run_wrapper') as run, \
             patch.object(self.w.execution,'observe_pending',return_value={'state':'active','evidence':[],'text':''}), \
             patch.object(self.w.state.project,'active_items',return_value=[]), \
             patch.object(self.w.execution,'memory_gate'), patch.object(self.w.execution,'ensure_unsafe_group_gone'):
            self.assertEqual(self.w.one_iteration(),controller_base.QUOTA_POLL_SECONDS)
        cycle.assert_not_called()
        run.assert_not_called()
        self.assertEqual(self.w.budget.recovery_record(),before,'an active root leaves the recovery count untouched')
        self.assertFalse((self.w.budget.fresh_root_due() is not None))
        self.assertEqual(self.retires,[],'an active root is never retired')

    def test_refused_wrapper_admission_does_not_count_as_an_attempt(self):
        """Finding 3: a run the wrapper refuses (no resume_attempts increment) is not a recovery attempt."""
        self.w.budget.set_recovery_record(None)
        self.run_refused(self.w)
        self.run_refused(self.w)
        self.run_refused(self.w)
        record=(self.w.budget.recovery_record() or {})
        self.assertEqual(record.get('count',0),0,'refused admissions never count, however many run')
        self.assertEqual(self.retires,[],'refusals alone never force a fresh root')
        self.assertFalse((self.w.budget.fresh_root_due() is not None))

    def test_admitted_turn_counts_even_when_the_run_returns_nonzero(self):
        """Finding 3 counterpart: the wrapper's own resume_attempts increment is what counts."""
        self.run_admitted(self.w)
        self.assertEqual(self.w.budget.recovery_record()['count'],1)

    def test_retire_refused_budget_flag_is_dropped_and_the_next_run_is_a_same_root_recovery(self):
        """Finding 2: when the budget-created fresh-root flag cannot be retired, it is dropped with the budget reset.

        The next admission is then a same-root recovery run again (not a permanent exit-75 loop).
        """
        self.budget_counts_to_threshold()
        self.retire_refused=True
        rc=self.run_admitted_expect_rc(self.w)
        self.assertEqual(rc,75,'the refused retirement defers this admission only')
        self.assertFalse((self.w.budget.fresh_root_due() is not None),'the budget-created flag is dropped')
        self.assertFalse((self.w.budget.recovery_record() is not None) and (self.w.budget.recovery_record() or {}).get('count',0)>0,
                         'the budget is reset')
        self.retire_refused=False
        self.assertEqual(self.run_admitted(self.w),1,'the same root gets another recovery continuation')
        self.assertEqual(self.w.budget.recovery_record()['count'],1)

    def test_retire_refused_timeout_flag_from_issue_85_is_kept_unchanged(self):
        """The #85 timeout flag keeps its behaviour: a refused retirement keeps it."""
        self.w.budget.set_recovery_record(None)
        set_fresh_root(self.w,'timeout')
        self.retire_refused=True
        self.assertEqual(self.run_admitted_expect_rc(self.w),75)
        self.assertTrue((self.w.budget.fresh_root_due() is not None),'a timeout flag is never dropped by the budget path')

    def test_timeout_request_survives_changed_evidence_and_admit_recovery(self):
        """A timeout fresh-root request is an independent obligation: a changed-evidence reset must not drop it.

        Before the fix admit_recovery rewrote the row without fresh_root_due, so the retire path never ran (the old
        fresh-root-due file survived these resets). Mutation check: dropping carry_timeout_request from admit_recovery
        makes fresh_root_due() None below and this test fails.
        """
        ev = self.w.budget.recovery_evidence()
        cdb.seed_recovery(self.w, {'task': 'issue:1', 'phase': 'code', 'evidence': ev, 'count': 1})
        set_fresh_root(self.w, 'timeout')
        (self.repo / 'agent-work.txt').write_text('agent wrote this during the timed-out run')
        self.w.budget.admit_recovery('issue', 1, 'code')
        self.assertEqual(self.w.budget.fresh_root_due(), 'timeout', 'the changed-evidence reset keeps the timeout request')
        self.assertEqual(self.w.budget.recovery_record()['count'], 0, 'the count still restarts for the new evidence')
        self.retire_refused = False
        self.run_refused(self.w)  # run_wrapper reads fresh_root_due(): the retire path must run for the timeout request
        self.assertEqual(len(self.retires), 1, 'the existing retire path runs before the fresh root')

    def test_clear_recovery_budget_keeps_a_timeout_request(self):
        """The budget clear drops a budget request and its count, but never a timeout request."""
        cdb.seed_recovery(self.w, {'task': 'issue:1', 'phase': 'code', 'evidence': {'head': 'x', 'status': 'y'},
                                   'count': 2, 'fresh_root_due': 'timeout'})
        self.w.budget.clear_recovery_budget()
        self.assertEqual(self.w.budget.fresh_root_due(), 'timeout')
        self.assertEqual(self.w.budget.recovery_record()['count'], 0)

    def test_completing_the_code_phase_clears_a_stale_fresh_root_flag_and_budget(self):
        """Finding 8: code→ci clears both the flag and the budget record."""
        cdb.seed_recovery(self.w,{'task':'issue:1','phase':'code','evidence':{'head':'x','status':'y'},'count':2,'fresh_root_due':'budget'})
        self.w.budget.clear_recovery_budget()
        self.assertFalse((self.w.budget.fresh_root_due() is not None))
        self.assertFalse((self.w.budget.recovery_record() is not None))

    def test_stopped_root_with_complete_evidence_advances_without_a_paid_turn(self):
        pr={'number':7,'state':'open','draft':False,'merged_at':None,'base':{'ref':'main'},'head':{'sha':'a'*40}}
        real_run=self.real_run
        def fake_run(argv,**kw):
            if '--retire-timed-out-root' in argv:
                self.retires.append(argv)
                cdb.release_marker(self.w.state.state_home,self.w.state.name)
                return subprocess.CompletedProcess(argv,0,'','')
            return real_run(argv,**kw)
        with patch.object(m.subprocess,'run',side_effect=fake_run),patch.object(self.w.gates,'related_pr',return_value=pr), \
             patch.object(self.w.gates,'code_evidence_complete',return_value=True),patch.object(self.w.execution,'run_wrapper') as run, \
             patch.object(self.w.state,'quota_blocked',return_value=False):
            self.w._cycle('issue',1,self.url,None,observed={'state':'stopped','evidence':[],'text':''})
        run.assert_not_called()
        self.assertEqual(len(self.retires),1,'the stopped root is retired through the existing path')
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'ci')
