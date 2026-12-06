"""Tests for production hazards missed by the initial 26 happy-path tests."""
import importlib.util
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import json
import subprocess
import sys
import time

spec=importlib.util.spec_from_file_location('reviewed_controller',str(Path(__file__).resolve().parents[1]/'autonomy-controller.py'))
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)


def issue(n,status='Backlog'):
    return {'number':n,'status':status,'item_id':f'pvti-{n}','title':'test','url':f'https://github.com/own/repo/issues/{n}'}

# Realistic live REST shape of a genuine same-repository Renovate PR.
RENOVATE_BOT={'login':'renovate[bot]','type':'Bot','id':29139614}
def renovate_pr(number,**kw):
    pr={'number':number,'state':'open','merged_at':None,'draft':False,'user':RENOVATE_BOT,
        'head':{'ref':f'renovate/pkg-{number}','repo':{'full_name':'own/repo'}},
        'base':{'ref':'main','repo':{'full_name':'own/repo'}}}
    pr.update(kw);return pr


class Regressions(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.repo=Path(self.tmp.name)/'repo'
        self.repo.mkdir()
        subprocess.run(['git','init','-q','-b','main',str(self.repo)],check=True)
        cfg={'name':'example','repo':'own/repo','directory':str(self.repo),'project_owner':'own','project_number':1}
        global_cfg={'state_dir':str(Path(self.tmp.name)/'state'),'wrapper':str(Path(self.tmp.name)/'wrapper.py'),'opencode':str(Path(self.tmp.name)/'opencode')}
        self.w=m.ProjectWorker(cfg,global_cfg,threading.Event(),threading.Lock())
        self.w.pdir.mkdir(parents=True)

    def test_unset_project_status_is_automatic_backlog(self):
        item=m.normalize_project_item({'type':'ISSUE','content':{'type':'Issue','url':'https://github.com/own/repo/issues/1'}},'own/repo')
        self.assertEqual(item['status'],'Backlog')

    def test_pagination_fail_closed(self):
        node={'id':'1','type':'ISSUE','status':{'name':'Backlog'},'content':{'__typename':'Issue','title':'ticket','url':'https://github.com/own/repo/issues/1'}}
        conn={'totalCount':2,'pageInfo':{'hasNextPage':False,'endCursor':None},'nodes':[node]}
        page={'data':{'repositoryOwner':{'projectV2':{'items':conn}}}}
        with patch.object(m,'gh_call',return_value=(0,json.dumps(page),'')):
            with self.assertRaises(m.ControllerError):self.w.project.active_items()

    def test_retry_item_omitted_from_agent_candidates(self):
        m.json_atomic(self.w.retries_file,{'issue:1':{'until':time.time()+500}})
        with patch.object(self.w,'quota_until',return_value=0), \
             patch.object(m,'renovate_prs',return_value=[]), \
             patch.object(self.w.project,'active_items',return_value=[issue(1)]), \
             patch.object(self.w,'select_next_issue') as select:
            self.w.one_iteration()
            select.assert_not_called()

    def test_pending_error_backoff_is_obeyed(self):
        m.json_atomic(self.w.cycle_state,{'kind':'issue','number':1,'url':issue(1)['url']})
        m.json_atomic(self.w.retries_file,{'issue:1':{'until':time.time()+500}})
        m.json_atomic(self.w.pending,{'status':'resuming','session_id':'ses-test'})
        with patch.object(self.w,'quota_until',return_value=0),patch.object(self.w,'_cycle') as cycle, \
             patch.object(self.w.project,'active_items',return_value=[]):
            value=self.w.one_iteration()
            self.assertGreater(value,100)
            cycle.assert_not_called()

    def test_pending_recovers_when_retry_due(self):
        m.json_atomic(self.w.cycle_state,{'kind':'issue','number':1,'url':issue(1)['url']})
        m.json_atomic(self.w.pending,{'status':'resuming','session_id':'ses-test'})
        with patch.object(self.w,'quota_until',return_value=0),patch.object(self.w,'_cycle') as cycle, \
             patch.object(self.w.project,'active_items',return_value=[]):
            self.w.one_iteration();cycle.assert_called_once()

    def test_dirty_checkout_requires_checkpoint(self):
        (self.repo/'unfinished.txt').write_text('work')
        with patch.object(self.w,'quota_until',return_value=0),patch.object(m,'renovate_prs') as prs:
            with self.assertRaises(m.ControllerError):self.w.one_iteration()
            prs.assert_not_called()

    def test_dirty_checkout_resumes_same_target_only(self):
        (self.repo/'unfinished.txt').write_text('work')
        m.json_atomic(self.w.cycle_state,{'kind':'issue','number':17,'url':issue(17)['url']})
        with patch.object(self.w,'quota_until',return_value=0),patch.object(self.w,'_cycle') as cycle,patch.object(m,'renovate_prs') as prs, \
             patch.object(self.w.project,'active_items',return_value=[]):
            self.w.one_iteration();cycle.assert_called_once_with('issue',17,issue(17)['url'],None)
            prs.assert_not_called()

    def test_nondefault_branch_requires_same_checkpoint(self):
        subprocess.run(['git','-C',str(self.repo),'checkout','-q','-b','feature'],check=True)
        m.json_atomic(self.w.cycle_state,{'kind':'renovate','number':2,'url':'https://github.com/own/repo/pull/2'})
        with patch.object(self.w,'quota_until',return_value=0),patch.object(self.w,'_cycle') as cycle, \
             patch.object(self.w.project,'active_items',return_value=[]):
            self.w.one_iteration();cycle.assert_called_once_with('renovate',2,'https://github.com/own/repo/pull/2',None)

    def test_pre_session_quota_retry_keeps_exact_target(self):
        m.json_atomic(self.w.cycle_state,{'kind':'issue','number':9,'url':issue(9)['url'],'retry_same_task':True})
        with patch.object(self.w,'quota_until',return_value=0),patch.object(self.w,'_cycle') as cycle,patch.object(m,'renovate_prs') as prs, \
             patch.object(self.w.project,'active_items',return_value=[]):
            self.w.one_iteration();cycle.assert_called_once_with('issue',9,issue(9)['url'],None);prs.assert_not_called()

    def test_quota_clear_must_preserve_concurrent_newer_pause(self):
        p=self.w.state_home/m.SHARED_QUOTA_FILE
        m.json_atomic(p,{'recorded_at':400,'until':1000})
        self.w.quota_clear(started=300)
        self.assertTrue(p.exists())

    def test_quota_clear_can_clear_old_pause_on_success(self):
        p=self.w.state_home/m.SHARED_QUOTA_FILE
        m.json_atomic(p,{'recorded_at':100,'until':1000})
        self.w.quota_clear(started=300)
        self.assertFalse(p.exists())

    def test_pr_open_vs_closed_unmerged_vs_merged(self):
        for response,expected in [({'state':'open','merged_at':None},'open'),({'state':'closed','merged_at':None},'closed_unmerged'),({'state':'closed','merged_at':'2026-11-23T15:00:00Z'},'merged')]:
            with self.subTest(expected=expected),patch.object(m,'gh_json',return_value=response):
                self.assertEqual(m.pull_request_state('own/repo',8),expected)

    def test_unexpected_pr_state_fails_closed(self):
        with patch.object(m,'gh_json',return_value={'state':'maybe','merged_at':None}):
            with self.assertRaises(m.ControllerError):m.pull_request_state('own/repo',7)

    def test_closed_unmerged_pr_is_dismissed_not_successfully_merged(self):
        pr=renovate_pr(8,state='closed')
        with patch.object(self.w,'related_pr',return_value=pr),patch.object(self.w,'run_wrapper') as run, \
             patch.object(self.w,'quota_clear') as clear,self.assertLogs('autonomous-dev',level='INFO') as logs:
            self.w._cycle('renovate',8,'https://github.com/own/repo/pull/8',None)
        self.assertIn('WITHOUT merge',' '.join(logs.output))
        self.assertFalse(self.w.cycle_state.exists())
        run.assert_not_called();clear.assert_not_called()

    def test_open_pr_proceeds_to_review_but_not_done(self):
        pr=renovate_pr(8)
        with patch.object(self.w,'related_pr',return_value=pr),patch.object(self.w,'run_wrapper',return_value=(0,'')), \
             patch.object(self.w,'quota_clear') as clear:
            self.w._cycle('renovate',8,'https://github.com/own/repo/pull/8',None)
        self.assertEqual(m.json_read(self.w.cycle_state)['phase'],'ci')
        clear.assert_called_once()

    def test_dirty_checkout_after_verified_merge_prevents_done(self):
        pr=renovate_pr(8,state='closed',merged_at='2026-11-24T10:00:00Z',merge_commit_sha='b'*40)
        m.json_atomic(self.w.cycle_state,{'kind':'renovate','number':8,'url':'https://github.com/own/repo/pull/8',
                                          'phase':'postmerge','pr_number':8,'merge_commit':'b'*40,'reviewed_sha':'a'*40})
        (self.repo/'temp.txt').write_text('uncommitted')
        with patch.object(self.w,'related_pr',return_value=pr),patch.object(m,'main_ci_state',return_value='passed'), \
             patch.object(self.w.project,'set_status') as status:
            with self.assertRaises(m.ControllerError):
                self.w._cycle('renovate',8,'https://github.com/own/repo/pull/8',None)
        status.assert_not_called()
        self.assertTrue(self.w.cycle_state.exists())

    def test_nonquota_error_preserves_pending_and_defers_retry(self):
        m.json_atomic(self.w.pending,{'status':'resuming','session_id':'ses-test'})
        with patch.object(self.w,'related_pr',return_value=renovate_pr(5)),patch.object(self.w,'run_wrapper',return_value=(78,'Agent not found: orchestrator')),patch.object(self.w,'quota_pause') as quota:
            self.w._cycle('renovate',5,'https://github.com/own/repo/pull/5',None)
            self.assertTrue(self.w.pending.exists())
            self.assertGreater(self.w.retry_map()['renovate:5']['until'],time.time()+500)
            quota.assert_not_called()

    def test_failed_before_session_quota_marker_retry_same_task(self):
        m.json_atomic(self.w.pending,{'status':'resuming','session_id':'ses-test'})
        with patch.object(self.w,'related_pr',return_value=None),patch.object(m,'issue_state',return_value='open'),patch.object(self.w,'run_wrapper',return_value=(78,'HTTP 429 rate limit exceeded')),patch.object(m,'command',return_value=''),patch.object(self.w,'checkout_neutral',return_value=True),patch.object(self.w,'quota_pause') as quota:
            self.w._cycle('issue',9,issue(9)['url'],None)
            self.assertTrue(m.json_read(self.w.cycle_state)['retry_same_task'])
            quota.assert_called_once()

    def test_process_group_liveness_ignores_ended_process(self):
        child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(0.2)'],start_new_session=True)
        self.addCleanup(lambda: child.poll() is None and child.kill())
        self.assertTrue(self.w.group_alive(child.pid))
        child.wait(timeout=4)
        self.assertFalse(self.w.group_alive(child.pid))

    def test_postmerge_gate_uses_the_configured_workflow_and_names_it(self):
        self.w.cfg['required_workflow']='ci.yml'
        pr=renovate_pr(8,state='closed',merged_at='2026-11-24T10:00:00Z',merge_commit_sha='b'*40)
        m.json_atomic(self.w.cycle_state,{'kind':'renovate','number':8,'url':'https://github.com/own/repo/pull/8',
                                          'phase':'postmerge','pr_number':8,'merge_commit':'b'*40,'reviewed_sha':'a'*40})
        with patch.object(self.w,'related_pr',return_value=pr),patch.object(m,'main_ci_state',return_value='pending') as ci, \
             patch.object(self.w.project,'set_status') as status:
            self.w._cycle('renovate',8,'https://github.com/own/repo/pull/8',None)
        ci.assert_called_with('own/repo','b'*40,'ci.yml')
        status.assert_not_called()
        self.assertIn('ci.yml on merged main commit',m.json_read(self.w.notices_file)['main-ci:renovate:8']['message'])

    def test_main_ci_state_error_names_the_workflow_it_could_not_read(self):
        with patch.object(m,'gh_json',return_value={'total_count':0}):
            with self.assertRaisesRegex(m.ControllerError,'Cannot verify ci.yml on main'):
                m.main_ci_state('own/repo','a'*40,'ci.yml')

    def test_controller_state_is_outside_checkout(self):
        self.assertNotIn(self.repo,self.w.pdir.parents)


if __name__=='__main__':unittest.main()

class AgentSelectionTests(unittest.TestCase):
    def test_python_priority_is_not_an_issue_selector(self):
        self.assertFalse(hasattr(m,'pick_issue'))
        selection=m.selection_prompt('own/repo',[issue(1,'In Progress'),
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
        cfg={'name':'example','repo':'own/repo','directory':str(self.repo),'project_owner':'own','project_number':1}
        global_cfg={'state_dir':str(Path(self.tmp.name)/'state'),'wrapper':str(Path(self.tmp.name)/'wrapper.py'),
                    'opencode':str(Path(self.tmp.name)/'opencode'),'cycle_timeout_seconds':1}
        self.stop=threading.Event()
        self.w=m.ProjectWorker(cfg,global_cfg,self.stop,threading.Lock())
        self.w.pdir.mkdir(parents=True)
        self.flag=self.w.pdir/'fresh-root-due'
        # The fake process pid must never reach a real os.killpg on this host.
        killpg=patch.object(m.os,'killpg');killpg.start();self.addCleanup(killpg.stop)

    class _Proc:
        """A fake wrapper process that never exits on its own, so the timeout or stop path runs."""
        pid=4242
        def poll(self): return None
        def wait(self,timeout=None): return -15

    def run_once(self,*,marker,stop_during=False,timeout=1):
        if marker: self.w.pending.write_text(json.dumps({'status':'running','title':'t'}))
        if stop_during: self.stop.set()
        with patch.object(m.subprocess,'Popen',return_value=self._Proc()), \
             patch.object(m.subprocess,'run') as run, \
             patch.object(self.w,'drain_group'), patch.object(self.w,'prune_logs'), \
             patch.object(self.w,'memory_gate'), patch.object(self.w,'env',return_value={}):
            run.return_value=subprocess.CompletedProcess([],0)
            rc,_=self.w.run_wrapper('PROMPT','issue',1,timeout_seconds=timeout)
        return rc

    def test_timeout_of_a_recovery_run_sets_the_flag(self):
        self.assertEqual(self.run_once(marker=True),124)
        self.assertTrue(self.flag.exists())

    def test_timeout_of_the_initial_run_does_not_set_the_flag(self):
        self.assertEqual(self.run_once(marker=False),124)
        self.assertFalse(self.flag.exists(), 'no recovery marker means a plain retry, not a fresh root')

    def test_stop_during_a_recovery_run_does_not_set_the_flag(self):
        self.assertEqual(self.run_once(marker=True,stop_during=True),124)
        self.assertFalse(self.flag.exists(), 'controller shutdown is not a recovery timeout')

    def test_failed_retire_defers_the_fresh_root_and_keeps_the_flag(self):
        self.flag.write_text('recovery timeout\n')
        with patch.object(m.subprocess,'run',return_value=subprocess.CompletedProcess([],2,'','not verified')) as run, \
             patch.object(m.subprocess,'Popen') as popen, patch.object(self.w,'memory_gate'), \
             patch.object(self.w,'env',return_value={}):
            rc,tail=self.w.run_wrapper('PROMPT','issue',1)
        self.assertEqual(rc,75)
        self.assertIn('fresh root deferred',tail)
        self.assertFalse(popen.called, 'no fresh root may start while the old root is unverified')
        self.assertTrue(self.flag.exists())
        self.assertIn('--retire-timed-out-root',run.call_args.args[0])

    def test_quota_or_other_exit_during_a_recovery_run_returns_its_rc_and_sets_no_flag(self):
        """A recovery run that exits on its own (quota text in the log) keeps its rc, never the timeout path."""
        class Exited:
            pid=4243
            def __init__(self,rc,output): self.rc=rc; self.output=output
            def poll(self): return self.rc
            def wait(self,timeout=None): return self.rc
        for rc in (1,78):
            with self.subTest(rc=rc):
                self.flag.unlink(missing_ok=True)
                self.w.pending.write_text(json.dumps({'status':'running','title':'t'}))
                def fake_popen(argv,cwd=None,env=None,stdout=None,stderr=None,start_new_session=None,*,rc=rc,**kw):
                    stdout.write('HTTP 429 Too Many Requests: quota reached\n')
                    return Exited(rc,stdout)
                with patch.object(m.subprocess,'Popen',side_effect=fake_popen), \
                     patch.object(m.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'','')), \
                     patch.object(self.w,'drain_group'), patch.object(self.w,'prune_logs'), \
                     patch.object(self.w,'memory_gate'), patch.object(self.w,'env',return_value={}):
                    got,tail=self.w.run_wrapper('PROMPT','issue',1,timeout_seconds=60)
                self.assertEqual(got,rc)
                self.assertIn('429',tail)
                self.assertFalse(self.flag.exists(), 'a non-timeout exit never requests a fresh root')

    def test_successful_retire_clears_the_flag_before_the_fresh_root(self):
        self.flag.write_text('recovery timeout\n')
        with patch.object(m.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'','')), \
             patch.object(m.subprocess,'Popen',return_value=self._Proc()) as popen, \
             patch.object(self.w,'drain_group'), patch.object(self.w,'prune_logs'), \
             patch.object(self.w,'memory_gate'), patch.object(self.w,'env',return_value={}):
            self.w.run_wrapper('PROMPT','issue',1,timeout_seconds=1)
        self.assertFalse(self.flag.exists())
        self.assertTrue(popen.called)
