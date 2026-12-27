"""Offline regressions: Renovate identity, outsider fork PRs and PR selection.

All GitHub responses are fixtures shaped like live REST/GraphQL data.
"""
import importlib.util
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import controller_parts  # noqa: E402
import controller_db as cdb

spec=importlib.util.spec_from_file_location('identity_controller',str(Path(__file__).resolve().parents[1]/'autonomy-controller.py'))
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
import controller_github  # noqa: E402
import controller_worker  # noqa: E402

REPO='own/repo'
SHA='a'*40
BOT={'login':'renovate[bot]','type':'Bot','id':29139614}
URL='https://github.com/own/repo/pull/8'


def renovate_pr(number=8,**kw):
    pr={'number':number,'state':'open','merged_at':None,'draft':False,'user':BOT,
        'head':{'ref':f'renovate/pkg-{number}','sha':SHA,'repo':{'full_name':REPO}},
        'base':{'ref':'main','repo':{'full_name':REPO}},'html_url':f'https://github.com/own/repo/pull/{number}'}
    pr.update(kw);return pr


class RenovateCycleRefusalTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        # A real clean checkout on main, so checkout_neutral() reflects reality.
        checkout=root/'checkout'
        subprocess.run(['git','init','-q','-b','main',str(checkout)],check=True)
        (checkout/'README').write_text('x')
        subprocess.run(['git','-C',str(checkout),'add','README'],check=True)
        subprocess.run(['git','-C',str(checkout),'-c','user.name=offline-test','-c','user.email=offline-test@example.invalid','-c','commit.gpgsign=false',
                        'commit','-q','-m','init'],check=True)
        cfg={'name':'demo','repo':REPO,'directory':str(checkout),'project_owner':'own','project_number':1,'release':{'enabled':False}}
        self.w=controller_worker.ProjectWorker(cfg,{'state_dir':str(root/'state'),'opencode':'oc','wrapper':'wrapper'},
                               threading.Event(),threading.Lock())
        # The one-time legacy reconciliation has its own offline tests (test_release_coordinator.py).
        self.w.workflow.reconcile_legacy_workflow_issues=lambda: None
        cdb.assign_roles(cdb.register_project(root/'state','demo',REPO,checkout))  # production activates controller.db first
        self.addCleanup(self.w.close)

    def test_unverified_renovate_pr_refused_without_agent_call(self):
        # The live PR is a fork PR authored by the genuine bot: identity holds, repository does not.
        fork=renovate_pr(8,head={'ref':'renovate/pkg-8','sha':SHA,'repo':{'full_name':'attacker/repo'}})
        cdb.seed_checkpoint(self.w,{'kind':'renovate','number':8,'url':URL,'phase':'code','started':0})
        with patch.object(self.w.gates,'related_pr',return_value=fork),patch.object(self.w.execution,'run_wrapper') as run, \
             patch.object(self.w.state,'quota_blocked',return_value=False):
            self.w._cycle('renovate',8,URL,None)
        run.assert_not_called()
        # Code phase, no pending marker, neutral checkout: the checkpoint is cleared.
        self.assertFalse(cdb.read_checkpoint(self.w))
        self.assertGreater(self.w.state.retry_map()['renovate:8']['until'],0)

    def test_repair_phase_refusal_keeps_checkpoint_and_never_runs_agent(self):
        # Main-is-red obligation: the repair checkpoint must survive an unverified PR.
        fork=renovate_pr(8,head={'ref':'renovate/pkg-8','sha':SHA,'repo':{'full_name':'attacker/repo'}})
        checkpoint={'kind':'renovate','number':8,'url':URL,'phase':'repair','pr_number':8,'started':0}
        cdb.seed_checkpoint(self.w,checkpoint)
        with patch.object(self.w.gates,'related_pr',return_value=fork),patch.object(self.w.execution,'run_wrapper') as run:
            self.w._cycle('renovate',8,URL,None)
        run.assert_not_called()
        self.assertEqual({k:v for k,v in cdb.read_checkpoint(self.w).items() if k!='revision'},checkpoint)  # revision is DB bookkeeping
        self.assertGreater(self.w.state.retry_map()['renovate:8']['until'],0)

    def test_code_phase_refusal_with_pending_marker_keeps_checkpoint(self):
        fork=renovate_pr(8,head={'ref':'renovate/pkg-8','sha':SHA,'repo':{'full_name':'attacker/repo'}})
        checkpoint={'kind':'renovate','number':8,'url':URL,'phase':'code','started':0}
        cdb.seed_checkpoint(self.w,checkpoint)
        cdb.seed_marker(self.w.state.state_home,self.w.state.name,{'status':'resuming','session_id':'ses-test'})
        with patch.object(self.w.gates,'related_pr',return_value=fork),patch.object(self.w.execution,'run_wrapper') as run:
            self.w._cycle('renovate',8,URL,None)
        run.assert_not_called()
        self.assertEqual({k:v for k,v in cdb.read_checkpoint(self.w).items() if k!='revision'},checkpoint)  # revision is DB bookkeeping
        self.assertGreater(self.w.state.retry_map()['renovate:8']['until'],0)

    def test_fork_open_pr_through_real_related_pr_fails_closed_without_agent(self):
        # Drives the real related_pr -> pr_data path (only gh_json is faked).
        # pr_data rejects an open PR whose head is another repository: a
        # ControllerError, which surfaces to the worker loop as a temporary
        # error. No agent is ever invoked. pr_data semantics are unchanged.
        fork_open={'number':8,'state':'open','merged_at':None,'draft':False,'user':BOT,
                   'head':{'ref':'renovate/pkg-8','sha':SHA,'repo':{'full_name':'attacker/repo'}},
                   'base':{'ref':'main','repo':{'full_name':REPO}}}
        with patch.object(controller_github,'gh_json',return_value=fork_open),patch.object(self.w.execution,'run_wrapper') as run:
            with self.assertRaisesRegex(m.ControllerError,'head must originate'):
                self.w._cycle('renovate',8,URL,None)
        run.assert_not_called()

    def test_branch_prefix_only_pr_refused_without_agent_call(self):
        spoofed=renovate_pr(9,user={'login':'attacker','type':'User','id':7})
        with patch.object(self.w.gates,'related_pr',return_value=spoofed),patch.object(self.w.execution,'run_wrapper') as run:
            self.w._cycle('renovate',9,URL,None)
        run.assert_not_called()
        self.assertFalse(cdb.read_checkpoint(self.w))

    def test_verified_renovate_pr_still_reaches_agent_phase(self):
        with patch.object(self.w.gates,'related_pr',return_value=renovate_pr(8)),patch.object(self.w.execution,'run_wrapper',return_value=(0,'')) as run, \
             patch.object(self.w.state,'quota_blocked',return_value=False):
            self.w._cycle('renovate',8,URL,None)
        run.assert_called_once()
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'],'ci')

    def test_renovate_refusal_respects_backoff_no_retry_storm(self):
        spoofed=renovate_pr(9,user={'login':'attacker','type':'User','id':7})
        with patch.object(self.w.gates,'related_pr',return_value=spoofed),patch.object(self.w.execution,'run_wrapper') as run:
            self.w._cycle('renovate',9,URL,None)
        run.assert_not_called()
        # Backoff is in force: the selector must not pick it again.
        with patch.object(self.w.execution,'ensure_unsafe_group_gone'),patch.object(self.w.state,'quota_blocked',return_value=False), \
             patch.object(self.w.checkout,'checkout_neutral',return_value=True),patch.object(self.w,'bootstrap_gate',return_value=False), \
             patch.object(controller_github,'renovate_prs',return_value=[spoofed]),patch.object(self.w.state.project,'active_items',return_value=[]), \
             patch.object(self.w,'_cycle') as cycle:
            self.w.one_iteration()
        cycle.assert_not_called()


# Issue #19 / PR #26 / revert #27: PR #26 merged, then the Issue was reopened.
MERGED_BEFORE_REOPEN='2026-11-26T21:11:46Z'
REOPENED='2026-11-26T21:28:31Z'
MERGED_AFTER_REOPEN='2026-11-26T22:05:00Z'


class LinkedIssuePrTests(unittest.TestCase):
    def _graph(self,nodes,timeline=None):
        issue={'closedByPullRequestsReferences':{'nodes':nodes,'pageInfo':{'hasNextPage':False}},
               'timelineItems':timeline if timeline is not None else {'totalCount':0,'nodes':[]}}
        return {'data':{'repository':{'issue':issue}}}

    def _reopened(self,*stamps):
        # Mirrors timelineItems(last:1): totalCount is the full count, one node is the newest reopen.
        return {'totalCount':len(stamps),'nodes':[{'createdAt':stamps[-1]}] if stamps else []}

    def _node(self,number,state='OPEN',cross=False,head=REPO,merged_at=None):
        return {'number':number,'url':f'https://github.com/own/repo/pull/{number}','state':state,
                'mergedAt':merged_at or ('2026-11-20T10:00:00Z' if state=='MERGED' else None),
                'headRefOid':SHA,'baseRefName':'main','isCrossRepository':cross,
                'headRepository':{'nameWithOwner':head} if head else None,
                'mergeCommit':None}

    def _merged(self,number,merged_at,cross=False,head=REPO):
        return self._node(number,'MERGED',cross,head,merged_at)

    def test_fork_closing_pr_ignored_and_same_repo_selected(self):
        nodes=[self._node(50,cross=True,head='attacker/repo'),self._node(51)]
        with patch.object(controller_github,'gh_json',return_value=self._graph(nodes)):
            self.assertEqual(controller_github.linked_issue_pr(REPO,7)['number'],51)

    def test_fork_closing_pr_alone_yields_no_link(self):
        with patch.object(controller_github,'gh_json',return_value=self._graph([self._node(50,cross=True,head='attacker/repo')])):
            self.assertIsNone(controller_github.linked_issue_pr(REPO,7))

    def test_fork_open_pr_does_not_block_same_repo_pr(self):
        # An outsider fork PR must not turn a single real PR into an ambiguity error.
        nodes=[self._node(50,cross=True,head='attacker/repo'),self._node(51,state='MERGED')]
        with patch.object(controller_github,'gh_json',return_value=self._graph(nodes)):
            self.assertEqual(controller_github.linked_issue_pr(REPO,7)['number'],51)

    def test_two_same_repo_open_prs_still_error(self):
        nodes=[self._node(51),self._node(52)]
        with patch.object(controller_github,'gh_json',return_value=self._graph(nodes)):
            with self.assertRaises(m.ControllerError):controller_github.linked_issue_pr(REPO,7)

    def test_missing_head_repository_ignored(self):
        nodes=[self._node(50,head=None),self._node(51)]
        with patch.object(controller_github,'gh_json',return_value=self._graph(nodes)):
            self.assertEqual(controller_github.linked_issue_pr(REPO,7)['number'],51)

    def test_never_reopened_merged_pr_still_returned(self):
        # Ordinary issue: the merged PR is the current attempt, so the code phase refuses it.
        with patch.object(controller_github,'gh_json',return_value=self._graph([self._merged(26,MERGED_BEFORE_REOPEN)])):
            self.assertEqual(controller_github.linked_issue_pr(REPO,7)['number'],26)

    def test_reopened_issue_historical_merged_pr_ignored(self):
        # Issue #19 / PR #26 / revert #27 sequence: #27 is not linked, so no current PR remains.
        nodes=[self._merged(26,MERGED_BEFORE_REOPEN)]
        with patch.object(controller_github,'gh_json',return_value=self._graph(nodes,self._reopened(REOPENED))):
            self.assertIsNone(controller_github.linked_issue_pr(REPO,7))

    def test_historical_merged_pr_replaced_by_new_open_pr(self):
        nodes=[self._merged(26,MERGED_BEFORE_REOPEN),self._node(40)]
        with patch.object(controller_github,'gh_json',return_value=self._graph(nodes,self._reopened(REOPENED))):
            self.assertEqual(controller_github.linked_issue_pr(REPO,7)['number'],40)

    def test_multiple_historical_merged_prs_across_reopen_cycles_ignored(self):
        nodes=[self._merged(26,MERGED_BEFORE_REOPEN),self._merged(30,'2026-11-26T21:20:00Z')]
        timeline=self._reopened('2026-11-26T21:19:00Z','2026-11-26T21:28:31Z')
        with patch.object(controller_github,'gh_json',return_value=self._graph(nodes,timeline)):
            self.assertIsNone(controller_github.linked_issue_pr(REPO,7))

    def test_external_merge_after_reopen_is_current_attempt(self):
        nodes=[self._merged(40,MERGED_AFTER_REOPEN)]
        with patch.object(controller_github,'gh_json',return_value=self._graph(nodes,self._reopened(REOPENED))):
            self.assertEqual(controller_github.linked_issue_pr(REPO,7)['number'],40)

    def test_fork_merged_pr_after_reopen_still_ignored(self):
        nodes=[self._merged(50,MERGED_AFTER_REOPEN,cross=True,head='attacker/repo'),self._node(51)]
        with patch.object(controller_github,'gh_json',return_value=self._graph(nodes,self._reopened(REOPENED))):
            self.assertEqual(controller_github.linked_issue_pr(REPO,7)['number'],51)

    def test_merged_pr_missing_merged_at_fails_closed(self):
        node=self._merged(26,None)
        node['mergedAt']=None
        with patch.object(controller_github,'gh_json',return_value=self._graph([node],self._reopened(REOPENED))):
            with self.assertRaisesRegex(m.ControllerError,'mergedAt'):controller_github.linked_issue_pr(REPO,7)

    def test_missing_timeline_fails_closed_when_merged_candidate_exists(self):
        graph=self._graph([self._merged(26,MERGED_BEFORE_REOPEN)])
        del graph['data']['repository']['issue']['timelineItems']
        with patch.object(controller_github,'gh_json',return_value=graph):
            with self.assertRaisesRegex(m.ControllerError,'reopen history'):controller_github.linked_issue_pr(REPO,7)

    def test_malformed_timeline_count_fails_closed(self):
        for bad in ({'totalCount':'1','nodes':[{'createdAt':REOPENED}]},{'totalCount':None,'nodes':[]}):
            with self.subTest(bad=bad),patch.object(controller_github,'gh_json',return_value=self._graph([self._merged(26,MERGED_BEFORE_REOPEN)],bad)):
                with self.assertRaises(m.ControllerError):controller_github.linked_issue_pr(REPO,7)

    def test_reopen_count_without_node_fails_closed(self):
        timeline={'totalCount':1,'nodes':[]}
        with patch.object(controller_github,'gh_json',return_value=self._graph([self._merged(26,MERGED_BEFORE_REOPEN)],timeline)):
            with self.assertRaises(m.ControllerError):controller_github.linked_issue_pr(REPO,7)

    def test_unparsable_reopen_timestamp_fails_closed(self):
        timeline={'totalCount':1,'nodes':[{'createdAt':'not-a-time'}]}
        with patch.object(controller_github,'gh_json',return_value=self._graph([self._merged(26,MERGED_BEFORE_REOPEN)],timeline)):
            with self.assertRaises(m.ControllerError):controller_github.linked_issue_pr(REPO,7)

    def test_merged_at_equal_to_reopen_fails_closed(self):
        nodes=[self._merged(26,REOPENED)]
        with patch.object(controller_github,'gh_json',return_value=self._graph(nodes,self._reopened(REOPENED))):
            with self.assertRaisesRegex(m.ControllerError,'ambiguous|share one timestamp'):controller_github.linked_issue_pr(REPO,7)

    def test_open_plus_current_merged_pr_fails_closed(self):
        nodes=[self._node(40),self._merged(41,MERGED_AFTER_REOPEN)]
        with patch.object(controller_github,'gh_json',return_value=self._graph(nodes,self._reopened(REOPENED))):
            with self.assertRaisesRegex(m.ControllerError,'multiple current'):controller_github.linked_issue_pr(REPO,7)

    def test_never_reopened_merged_plus_open_pr_fails_closed(self):
        # Intentional tightening: without a reopen, the merged PR is still current, so an
        # open sibling makes the linkage ambiguous (the old code silently returned the open PR).
        nodes=[self._merged(26,MERGED_BEFORE_REOPEN),self._node(40)]
        with patch.object(controller_github,'gh_json',return_value=self._graph(nodes)):
            with self.assertRaisesRegex(m.ControllerError,'multiple current closing PRs'):controller_github.linked_issue_pr(REPO,7)

    def test_two_current_merged_prs_fail_closed(self):
        nodes=[self._merged(40,MERGED_AFTER_REOPEN),self._merged(41,'2026-11-26T23:00:00Z')]
        with patch.object(controller_github,'gh_json',return_value=self._graph(nodes,self._reopened(REOPENED))):
            with self.assertRaisesRegex(m.ControllerError,'multiple current'):controller_github.linked_issue_pr(REPO,7)


class MarkerPrSelectionTests(unittest.TestCase):
    def test_repair_pr_fork_with_marker_ignored(self):
        fork={'number':60,'state':'open','body':'Autocontroller-Repair-For: #21',
              'head':{'ref':'x','repo':{'full_name':'attacker/repo'}},'base':{'ref':'main','repo':{'full_name':REPO}}}
        own={'number':61,'state':'open','body':'Autocontroller-Repair-For: #21',
             'head':{'ref':'fix','repo':{'full_name':REPO}},'base':{'ref':'main','repo':{'full_name':REPO}}}
        with patch.object(controller_github,'gh_api_pages',return_value=[fork,own]):
            self.assertEqual(controller_github.repair_pr(REPO,21)['number'],61)
        with patch.object(controller_github,'gh_api_pages',return_value=[fork]):
            self.assertIsNone(controller_github.repair_pr(REPO,21))

    def test_repair_pr_fork_does_not_block_same_repo_repair(self):
        fork={'number':60,'state':'open','body':'Autocontroller-Repair-For: #21',
              'head':{'ref':'x','repo':{'full_name':'attacker/repo'}}}
        own={'number':61,'state':'open','body':'Autocontroller-Repair-For: #21',
             'head':{'ref':'fix','repo':{'full_name':REPO}}}
        with patch.object(controller_github,'gh_api_pages',return_value=[fork,own]):
            self.assertEqual(controller_github.repair_pr(REPO,21)['number'],61)

    def test_repair_pr_missing_head_repo_ignored(self):
        headless={'number':62,'state':'open','body':'Autocontroller-Repair-For: #21','head':{'ref':'x','repo':None}}
        with patch.object(controller_github,'gh_api_pages',return_value=[headless]):
            self.assertIsNone(controller_github.repair_pr(REPO,21))

    def test_release_preparation_marker_is_no_longer_a_pr_selector(self):
        # Releases are coordinated by a GitHub Issue; the release PR trailer is no longer a selector.
        self.assertFalse(controller_parts.defines(m,'release_preparation_pr'))


if __name__=='__main__':unittest.main()
