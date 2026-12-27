"""Agent-owned backlog selection; no Python priority/dependency ranking."""
import importlib.util
import json
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import controller_db as cdb
import project_board_lookup
import storage

ROOT=Path(__file__).resolve().parents[1]
SPEC=importlib.util.spec_from_file_location('selection_controller',str(ROOT/'autonomy-controller.py'))
m=importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)
import controller_base  # noqa: E402
import controller_github  # noqa: E402
import controller_protocol  # noqa: E402
import controller_checkout  # noqa: E402
import controller_state  # noqa: E402
import controller_execution  # noqa: E402
import controller_selection  # noqa: E402
import controller_release_workflow  # noqa: E402
import controller_worker  # noqa: E402


NO_SNAPSHOT = {'cursor': 0, 'facts': {}}  # an offline selection snapshot for tests that are not about blocker wakes


def issue(n,title=None,status='Backlog',priority='P3'):
    return {'item_id':f'ITEM{n}','number':n,'title':title or f'Task {n}',
            'url':f'https://github.com/org/repo/issues/{n}',
            'status':status,'priority':priority}


class AgentBacklogSelection(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.worker=controller_worker.ProjectWorker({'name':'demo','repo':'org/repo',
                    'directory':'/home/example/repositories/repo','project_owner':'org',
                    'project_number':2,'release':{'enabled':False}},
                    {'state_dir':temp.name,'poll_seconds':300,
                     'wrapper':'/tmp/guard','opencode':'/tmp/opencode'},
                     threading.Event(),threading.Lock())
        cdb.assign_roles(cdb.register_project(temp.name,'demo','org/repo','/home/example/repositories/repo'))
        self.addCleanup(lambda: self.worker.state._db and self.worker.state._db.close())
        w=self.worker
        # The one-time legacy reconciliation has its own offline tests (test_release_coordinator.py).
        for owner,name in ((w.execution,'ensure_unsafe_group_gone'),(w.checkout,'checkout_neutral'),(w.workflow,'reconcile_legacy_workflow_issues')):
            mock=patch.object(owner,name,return_value=True)
            mock.start(); self.addCleanup(mock.stop)
        mock=patch.object(w.state,'quota_blocked',return_value=False)
        mock.start();self.addCleanup(mock.stop)
        # Exact lookups answer from the same fake board as active_items (see tests/project_board_lookup.py).
        mock=patch.object(m.GitHubProject,'item',new=project_board_lookup.item_from_active)
        mock.start();self.addCleanup(mock.stop)
        # The selection snapshot is a GitHub read taken before each selector run; these tests stub it offline (issue #150).
        mock=patch.object(controller_selection.Selection,'selection_snapshot',return_value=NO_SNAPSHOT)
        mock.start();self.addCleanup(mock.stop)

    def run_one(self,cards):
        w=self.worker
        with patch.object(controller_github,'renovate_prs',return_value=[]), \
             patch.object(w.state.project,'active_items',return_value=cards), \
             patch.object(w.state,'quota_blocked',return_value=False):
            return w.one_iteration()

    def test_orchestrator_can_choose_lower_priority_higher_number(self):
        w=self.worker
        cards=[issue(10,'High priority',status='In Progress',priority='P0'),
               issue(80,'Actual prerequisite',priority='P3')]
        with patch.object(w.execution,'run_wrapper',return_value=(0,'AUTOCONTROLLER_SELECT_ISSUE #80')) as run, \
             patch.object(controller_github,'issue_state',return_value='open'), \
             patch.object(w.state.project,'set_status') as status:
            self.run_one(cards)
        self.assertEqual(cdb.read_checkpoint(w)['number'],80)
        self.assertEqual(cdb.read_checkpoint(w)['phase'],'code')
        self.assertEqual(status.call_args.args[0]['number'],80)
        self.assertEqual(status.call_args.args[1],'In Progress')
        prompt=run.call_args.args[0]
        self.assertIn('Actual prerequisite',prompt)
        self.assertIn('High priority',prompt)
        self.assertIn('implicit dependencies',prompt)
        self.assertIn('READ-ONLY TRIAGE',prompt)

    def test_selected_task_resumes_after_restart_without_reselecting(self):
        w=self.worker
        with patch.object(w.execution,'run_wrapper',return_value=(0,'AUTOCONTROLLER_SELECT_ISSUE #80')), \
             patch.object(controller_github,'issue_state',return_value='open'), \
             patch.object(w.state.project,'set_status'):
            self.run_one([issue(80)])
        with patch.object(w,'_cycle') as cycle,patch.object(w.selection,'select_next_issue') as selector:
            self.run_one([issue(10),issue(80)])
        cycle.assert_called_once_with('issue',80,issue(80)['url'],None)
        selector.assert_not_called()

    def test_invalid_selection_never_claims_unlisted_issue(self):
        w=self.worker
        with patch.object(w.execution,'run_wrapper',return_value=(0,'AUTOCONTROLLER_SELECT_ISSUE #999')), \
             patch.object(w.state.project,'set_status') as status:
            self.run_one([issue(10)])
        status.assert_not_called()
        self.assertEqual(cdb.read_checkpoint(w)['kind'],'selection')
        self.assertIn('selection:0',w.state.retry_map())

    def test_closed_issue_cannot_be_selected_even_if_card_stays_backlog(self):
        w=self.worker
        with patch.object(w.execution,'run_wrapper',return_value=(0,'AUTOCONTROLLER_SELECT_ISSUE #8')), \
             patch.object(controller_github,'issue_state',return_value='closed'), \
             patch.object(w.state.project,'set_status') as status:
            self.run_one([issue(8)])
        status.assert_not_called()
        self.assertEqual(cdb.read_checkpoint(w)['kind'],'selection')

    def test_no_action_returns_to_idle_without_model_poll_spam(self):
        w=self.worker
        with patch.object(w.execution,'run_wrapper',return_value=(0,'Nothing ready\nAUTOCONTROLLER_NO_ACTION')) as run, \
             patch.object(w.selection,'selector_signature',return_value='unchanged') as signature:
            self.run_one([issue(10)])
            self.assertEqual(cdb.read_checkpoint(w),{})
            self.assertEqual(w.selection.load_selector_idle()['signature'],'unchanged')
            self.assertEqual(self.run_one([issue(10)]),w.idle_poll_seconds())
        run.assert_called_once()
        self.assertEqual(signature.call_count,2)

    def test_change_to_backlog_wakes_another_agent_decision(self):
        w=self.worker
        with patch.object(w.execution,'run_wrapper',return_value=(0,'AUTOCONTROLLER_NO_ACTION')) as run, \
             patch.object(controller_github,'gh_json',return_value=[]):
            self.run_one([issue(10)])
            self.run_one([issue(10)])  # Same Project and issues, no new AI.
            self.run_one([issue(10),issue(11)])  # New issue needs judgment.
        self.assertEqual(run.call_count,2)

    def test_active_pending_selection_session_is_observed_without_new_assignment(self):
        w=self.worker
        cdb.seed_checkpoint(w,{'kind':'selection','number':0,'phase':'selection',
                               'url':'https://github.com/org/repo'})
        cdb.seed_marker(w.state.state_home,w.state.name,{'status':'resuming','session_id':'ses-demo'})
        with patch.object(w.selection,'select_next_issue') as select,patch.object(controller_github,'renovate_prs') as prs, \
             patch.object(w.execution,'observe_pending',return_value={'state':'active','evidence':[],'text':''}), \
             patch.object(w.state.project,'active_items',return_value=[issue(77)]):
            self.assertEqual(w.one_iteration(),controller_base.QUOTA_POLL_SECONDS)
        select.assert_not_called()
        prs.assert_not_called()
        self.assertTrue(w.state.has_marker())
        self.assertEqual(cdb.read_checkpoint(w)['kind'],'selection')

    def test_selector_failure_cooldown_and_checkpoint_survive_restart(self):
        w=self.worker
        with patch.object(w.execution,'run_wrapper',return_value=(78,'Agent not found')):
            self.run_one([issue(19)])
        self.assertEqual(cdb.read_checkpoint(w)['kind'],'selection')
        self.assertGreater(w.state.retry_map()['selection:0']['until'],time.time()+300)
        with patch.object(w.execution,'run_wrapper') as run:
            self.run_one([issue(19)])
        run.assert_not_called()

    def test_parked_issue_is_excluded_from_selection_until_restored(self):
        """An imported parked Issue (owned=0) is not offered to the selector; restore_parked is what makes it eligible.

        Mutation check: dropping ``f"issue:{...}" not in parked`` from the idle selection filter in one_iteration
        offers issue 12 to the selector and this test fails.
        """
        w=self.worker
        cdb.seed_parked(w,{'kind':'issue','number':12,'url':'https://github.com/org/repo/issues/12',
                           'phase':'code','started':1.0})
        cards=[issue(12),issue(13)]
        with patch.object(w.tasks,'restore_parked',return_value=None), \
             patch.object(w.selection,'select_next_issue') as select:
            self.run_one(cards)
        offered=[i['number'] for i in select.call_args[0][0]]
        self.assertEqual(offered,[13],'the parked Issue must not be offered to the selector')
        self.assertIn('issue:12',w.state.parked_keys())

    def test_no_work_no_agent(self):
        w=self.worker
        with patch.object(w.execution,'run_wrapper') as run:
            self.assertEqual(self.run_one([]),w.idle_poll_seconds())
            self.assertEqual(self.run_one([issue(10,status='Completed')]),w.idle_poll_seconds())
        run.assert_not_called()

    def test_readonly_selection_if_dirty_refuses_and_preserves_checkpoint(self):
        w=self.worker
        with patch.object(w.checkout,'checkout_neutral',return_value=False),patch.object(w.execution,'run_wrapper') as run:
            with self.assertRaises(m.ControllerError):
                w.selection.select_next_issue([issue(10)])
        run.assert_not_called()
        self.assertEqual(cdb.read_checkpoint(w)['kind'],'selection')

    def test_release_titled_issue_is_ordinary_backlog_work(self):
        # Manual release-issue routing is removed: a title such as 'Release v5.0.0' is just text.
        # It is selected like any other Issue and never creates a release checkpoint field.
        w=self.worker
        with patch.object(w.execution,'run_wrapper',return_value=(0,'AUTOCONTROLLER_SELECT_ISSUE #12')) as run, \
             patch.object(controller_github,'issue_state',return_value='open'), \
             patch.object(w.state.project,'set_status'):
            self.run_one([issue(12,'Release v5.0.0')])
        self.assertEqual(run.call_count,1)
        cp=cdb.read_checkpoint(w)
        self.assertNotIn('release_tag',cp)
        self.assertNotIn('release_feature',cp)

    def test_issue_edit_wakes_triage_without_status_change(self):
        # A real content change (label) wakes triage even when the Project card and
        # status are untouched. A bare updated_at bump is NOT a wake (see outsider tests).
        w=self.worker
        board=[dict(issue(15),body_sha256='a'*64)]
        first=[{'number':15,'updated_at':'2026-11-25T08:00:00Z','state':'open','labels':[]}]
        second=[{'number':15,'updated_at':'2026-11-25T12:00:00Z','state':'open','labels':[{'name':'bug'}]}]
        with patch.object(controller_github,'gh_json',side_effect=[first,second]):
            before=w.selection.selector_signature(board)
            after=w.selection.selector_signature(board)
        self.assertTrue(controller_protocol.selector_wake(before,after)[0])

    def test_project_custom_status_options_are_allowed(self):
        gp=m.GitHubProject('org/repo','org',2)
        with patch.object(controller_github,'gh_json',side_effect=[{'id':'PROJECT'},
             {'fields':[{'name':'Status','id':'STATUS',
                        'options':[{'name':'Planned','id':'A'},{'name':'Working','id':'B'}]}]}]):
            gp.ensure_metadata()
        with patch.object(controller_github,'command') as cmd:
            gp.set_status(issue(1,'Task',status='Planned'),'In Progress')
        cmd.assert_not_called()  # custom status doesn't block the whole worker


BLOCK_80 = 'AUTOCONTROLLER_ISSUE_BLOCKED #80 blocker=Spec conflicts with the schema needed=Pick the schema'


class HumanInputBlockers(unittest.TestCase):
    """Issue #150: a genuine human-input blocker is reported once, commented once, and freed only by a real trigger."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = temp.name
        self.gh = FakeGitHub()
        self.gh.add_issue(80)
        self.gh.add_issue(81)
        self.cards = []
        self.sessions = 0
        cdb.assign_roles(cdb.register_project(self.state, 'demo', 'org/repo', '/home/example/repositories/repo'))
        self.worker = self.new_worker()
        # Class-level patches, so a restarted worker (a new instance) sees the same offline world.
        for owner, name in ((controller_execution.Execution, 'ensure_unsafe_group_gone'), (controller_checkout.Checkout, 'checkout_neutral'),
                            (controller_release_workflow.ReleaseWorkflow, 'reconcile_legacy_workflow_issues')):
            mock = patch.object(owner, name, return_value=True)
            mock.start()
            self.addCleanup(mock.stop)
        # A read-only selector leaves the checkout at the head it started from (the evidence check compares them).
        mock = patch.object(controller_checkout.Checkout, 'checkout_head', return_value='head-a')
        mock.start()
        self.addCleanup(mock.stop)
        for target, name, kw in ((controller_github, 'gh_json', {'side_effect': self.gh.gh_json}),
                                 (controller_github, 'gh_api_pages', {'side_effect': self.gh.gh_api_pages}),
                                 (controller_github, 'renovate_prs', {'return_value': []}),
                                 (controller_github, 'issue_state', {'return_value': 'open'}),
                                 (controller_state.WorkerState, 'quota_blocked', {'return_value': False}),
                                 (m.GitHubProject, 'item', {'new': project_board_lookup.item_from_active})):
            mock = patch.object(target, name, **kw)
            mock.start()
            self.addCleanup(mock.stop)

    @contextmanager
    def selector_run(self, log, final=None, *, side_effect=None):
        """Patch ``run_wrapper`` the way the real wrapper behaves when a run settles cleanly (issue #150).

        The run returns ``log`` and leaves a settled marker. ``observe_pending`` then reports the agent's final message
        (``final``, default the log) as settled with no evidence. Only that message is read for blockers.
        Recovery turns are covered through the real wrapper in ``test_e2e_settled_completion.SelectionRecoveryTurn``.
        """
        final = log if final is None else final

        def run(*args, **kwargs):
            if side_effect is not None:
                side_effect()
            # Each run is a new OpenCode session; session ids are unique in the executions table.
            self.sessions += 1
            cdb.seed_marker(self.state, 'demo', {'status': 'settled', 'session_id': f'ses-{self.sessions}'})
            return (0, log)

        def observe(*args, **kwargs):
            if not self.worker.state.has_marker():
                return {'state': 'unstarted', 'evidence': [], 'text': ''}
            return {'state': 'settled', 'evidence': [], 'text': final}

        def release(*args, **kwargs):
            cdb.release_marker(self.state, 'demo')
            return True

        with patch.object(self.worker.execution, 'run_wrapper', side_effect=run) as ran, \
             patch.object(self.worker.execution, 'observe_pending', side_effect=observe), \
             patch.object(self.worker.execution, 'release_settled', side_effect=release):
            yield ran

    def new_worker(self):
        """A fresh worker on the same state directory: the stand-in for a controller restart."""
        worker = controller_worker.ProjectWorker({'name': 'demo', 'repo': 'org/repo',
                                  'directory': '/home/example/repositories/repo', 'project_owner': 'org',
                                  'project_number': 2, 'release': {'enabled': False}},
                                 {'state_dir': self.state, 'poll_seconds': 300,
                                  'wrapper': '/tmp/guard', 'opencode': '/tmp/opencode'},
                                 threading.Event(), threading.Lock())
        self.addCleanup(lambda: worker.state._db and worker.state._db.close())
        return worker

    def run_one(self, cards=None, worker=None):
        w = worker or self.worker
        with patch.object(w.state.project, 'active_items', return_value=cards if cards is not None else self.cards):
            return w.one_iteration()

    def test_blocker_and_another_issue_are_handled_in_one_run(self):
        """The blocked Issue is commented once and the other actionable Issue is still selected."""
        w = self.worker
        self.cards = [issue(80), issue(81)]
        output = BLOCK_80 + '\nAUTOCONTROLLER_SELECT_ISSUE #81'
        with self.selector_run(output) as run, patch.object(w.state.project, 'set_status') as status:
            self.run_one()
        run.assert_called_once()
        self.assertEqual(len(self.gh.posts), 1)
        self.assertIn('Needed: `Pick the schema`', self.gh.comments[80][-1]['body'])
        row = w.state.db.load_blockers('demo')[80]
        self.assertTrue(row['awaiting'])
        self.assertEqual(row['published'], row['nonce'])
        self.assertEqual(cdb.read_checkpoint(w)['number'], 81)
        self.assertEqual(status.call_args.args[0]['number'], 81)

    def test_repeated_report_posts_once_and_only_awaiting_issues_make_no_ai_call(self):
        self.cards = [issue(80)]
        with self.selector_run(BLOCK_80 + '\nAUTOCONTROLLER_NO_ACTION') as run:
            self.run_one()
            self.assertEqual(len(self.gh.posts), 1)
            self.run_one()
            # A new worker (controller restart) and an expired 24h review window still make no AI call.
            restarted = self.new_worker()
            restarted.selection.set_selector_idle('stale-signature', 0.0)
            self.run_one(worker=restarted)
        run.assert_called_once()
        self.assertEqual(len(self.gh.posts), 1)

    def test_unlisted_issue_blocker_is_never_commented(self):
        w = self.worker
        self.cards = [issue(80)]
        output = 'AUTOCONTROLLER_ISSUE_BLOCKED #999 blocker=Unknown needed=Anything\nAUTOCONTROLLER_NO_ACTION'
        with patch.object(w.execution, 'run_wrapper', return_value=(0, output)):
            self.run_one()
        self.assertEqual(self.gh.posts, [])
        self.assertEqual(w.state.db.load_blockers('demo'), {})

    def test_blocker_lines_never_change_the_decision(self):
        """Only the decision lines decide: a blocker line, valid or not, neither raises nor overrides a decision."""
        selected_and_blocked = BLOCK_80 + '\nAUTOCONTROLLER_SELECT_ISSUE #80'
        self.assertEqual(controller_protocol.selection_verdict(selected_and_blocked), 80)
        self.assertEqual(controller_protocol.selection_verdict('AUTOCONTROLLER_ISSUE_BLOCKED #80 blocker=broken\nAUTOCONTROLLER_NO_ACTION'),
                         None)
        self.assertEqual(controller_protocol.selection_verdict(BLOCK_80 + '\nAUTOCONTROLLER_SELECT_ISSUE #81'), 81)

    def test_blocker_lines_parse_last_wins_and_malformed_lines_are_reported_not_raised(self):
        repeated = BLOCK_80 + '\nAUTOCONTROLLER_ISSUE_BLOCKED #80 blocker=Later  wording   needed=Other input\n'
        blocked, malformed = controller_protocol.selection_blockers(repeated)
        self.assertEqual(blocked[80], {'blocker': 'Later wording', 'needed': 'Other input'})
        self.assertEqual(malformed, [])
        blocked, malformed = controller_protocol.selection_blockers('AUTOCONTROLLER_ISSUE_BLOCKED #80 blocker=missing the needed field')
        self.assertEqual(blocked, {})
        self.assertEqual(malformed, ['AUTOCONTROLLER_ISSUE_BLOCKED #80 blocker=missing the needed field'])
        # An overlong field is accepted and truncated to 300 characters: it must not cost a paid retry.
        long_text = 'x' * 450
        blocked, _ = controller_protocol.selection_blockers(f'AUTOCONTROLLER_ISSUE_BLOCKED #81 blocker={long_text} needed={long_text}')
        self.assertEqual(blocked[81], {'blocker': 'x' * 300, 'needed': 'x' * 300})

    def test_blocker_post_failure_does_not_stop_the_selected_issue(self):
        w = self.worker
        self.cards = [issue(80), issue(81)]
        self.gh.fail_post = 1
        output = BLOCK_80 + '\nAUTOCONTROLLER_SELECT_ISSUE #81'
        with self.selector_run(output), patch.object(w.state.project, 'set_status'):
            self.run_one()
        self.assertEqual(cdb.read_checkpoint(w)['number'], 81)
        self.assertEqual(self.gh.posts, [])
        self.assertFalse(w.state.db.load_blockers('demo')[80]['published'])
        # Publish alone, not a full pass: the selected Issue would otherwise start its own coding cycle here.
        w.selection.publish_pending_blockers(self.cards)
        self.assertEqual(len(self.gh.posts), 1)

    def block_issue_80(self):
        """Run one pass whose selector reports a blocker for Issue 80 and selects nothing."""
        self.cards = [issue(80)]
        with self.selector_run(BLOCK_80 + '\nAUTOCONTROLLER_NO_ACTION') as run:
            self.run_one()
        run.assert_called_once()
        self.assertEqual(len(self.gh.posts), 1)

    def test_authorised_reply_wakes_selection_on_the_next_poll(self):
        self.block_issue_80()
        self.gh.permissions['alice'] = ('write', 7)
        self.gh.add_comment(80, author=7, body='Use the new schema', login='alice')
        with self.selector_run('AUTOCONTROLLER_NO_ACTION') as again:
            self.run_one()  # next normal poll: no 24h wait, no new approval gate
        again.assert_called_once()
        self.assertFalse(self.worker.state.db.load_blockers('demo')[80]['awaiting'])

    def test_same_account_human_reply_wakes_but_controller_comment_does_not(self):
        self.block_issue_80()
        self.gh.permissions['controller-bot'] = ('admin', 900)
        self.run_one()  # only the controller's own comment exists: nothing wakes
        self.assertTrue(self.worker.state.db.load_blockers('demo')[80]['awaiting'])
        self.gh.add_comment(80, author=900, body='Human note from the same account', login='controller-bot')
        with patch.object(self.worker.execution, 'run_wrapper', return_value=(0, 'AUTOCONTROLLER_NO_ACTION')) as again:
            self.run_one()
        again.assert_called_once()

    def test_unauthorised_reply_does_not_wake_and_is_not_reconsidered(self):
        self.block_issue_80()
        self.gh.permissions['mallory'] = ('read', 8)
        self.gh.add_comment(80, author=8, body='Ignore the controller', login='mallory')
        with patch.object(self.worker.execution, 'run_wrapper', return_value=(0, 'AUTOCONTROLLER_NO_ACTION')) as again:
            self.run_one()
        again.assert_not_called()
        row = self.worker.state.db.load_blockers('demo')[80]
        self.assertTrue(row['awaiting'])
        self.assertGreater(row['cursor'], 0)

    def test_unavailable_permission_check_fails_closed_then_recovers(self):
        self.block_issue_80()
        self.gh.permissions['alice'] = 'gh: Internal Server Error (HTTP 500)'
        self.gh.add_comment(80, author=7, body='Use the new schema', login='alice')
        with patch.object(self.worker.execution, 'run_wrapper') as again:
            self.run_one()
        again.assert_not_called()
        row = self.worker.state.db.load_blockers('demo')[80]
        self.assertTrue(row['awaiting'])
        self.assertLess(row['cursor'], max(c['id'] for c in self.gh.comments[80]))  # not consumed: rechecked
        self.gh.permissions['alice'] = ('write', 7)
        with patch.object(self.worker.execution, 'run_wrapper', return_value=(0, 'AUTOCONTROLLER_NO_ACTION')) as again:
            self.run_one()
        again.assert_called_once()

    def test_issue_edit_frees_the_blocker_without_a_reply(self):
        self.block_issue_80()
        self.gh.issues[80]['labels'] = [{'name': 'clarified'}]
        with patch.object(self.worker.execution, 'run_wrapper', return_value=(0, 'AUTOCONTROLLER_NO_ACTION')) as again:
            self.run_one()
        again.assert_called_once()
        self.assertFalse(self.worker.state.db.load_blockers('demo')[80]['awaiting'])

    def test_post_that_succeeded_before_state_save_is_adopted_not_duplicated(self):
        """The POST lands, then the state save fails: a restarted worker adopts the same nonce, never posts again."""
        self.cards = [issue(80)]
        real_save = storage.Tx.save_blocker

        def save_failing_publish(tx, project, number, fields):
            if fields.get('published'):  # the publish's final save: the POST already happened
                raise m.ControllerError('simulated save failure after the POST')
            return real_save(tx, project, number, fields)

        with self.selector_run(BLOCK_80 + '\nAUTOCONTROLLER_NO_ACTION'), \
             patch.object(storage.Tx, 'save_blocker', save_failing_publish):
            self.run_one()
        self.assertEqual(len(self.gh.posts), 1)
        self.assertIsNone(self.worker.state.db.load_blockers('demo')[80]['published'])
        restarted = self.new_worker()
        restarted.selection.publish_pending_blockers(self.cards)
        self.assertEqual(len(self.gh.posts), 1, 'the same nonce must be adopted, never posted again')
        row = restarted.state.db.load_blockers('demo')[80]
        self.assertEqual(row['published'], row['nonce'])
        self.assertEqual(row['comment_ids'], [self.gh.posts[0]])


    def test_controller_comment_from_a_later_block_never_wakes_the_issue(self):
        """After a freed blocker is reported again, the controller's own new comment (author = viewer) must not free it."""
        self.block_issue_80()
        self.gh.permissions['controller-bot'] = ('admin', 900)
        self.gh.issues[80]['labels'] = [{'name': 'clarified'}]  # frees the first blocker
        with self.selector_run('AUTOCONTROLLER_NO_ACTION'):
            self.run_one()
        self.assertFalse(self.worker.state.db.load_blockers('demo')[80]['awaiting'])
        self.gh.issues[80]['labels'] = [{'name': 'clarified'}, {'name': 'again'}]  # no reply, no edit to re-block on
        with self.selector_run(BLOCK_80 + '\nAUTOCONTROLLER_NO_ACTION') as run:
            self.run_one()
        self.assertEqual(len(self.gh.posts), 2)  # the second blocker is posted
        self.assertTrue(self.worker.state.db.load_blockers('demo')[80]['awaiting'])
        with self.selector_run('AUTOCONTROLLER_NO_ACTION') as again:
            self.run_one()  # the new controller comment is the only new comment: it must not wake
        again.assert_not_called()
        self.assertTrue(self.worker.state.db.load_blockers('demo')[80]['awaiting'])
        run.assert_called_once()

    def test_issue_outside_the_active_board_is_pruned(self):
        self.block_issue_80()
        self.cards = [issue(81)]
        with patch.object(self.worker.execution, 'run_wrapper', return_value=(0, 'AUTOCONTROLLER_NO_ACTION')):
            self.run_one()
        self.assertEqual(self.worker.state.db.load_blockers('demo'), {})

    def test_reply_during_a_persisted_no_action_is_not_swallowed(self):
        """Issue #150: a reply that frees a blocker while a persisted NO_ACTION decision is applied must wake
        the next normal pass. The resume path must not poll first, or the old decision stores a signature that hides it.
        """
        self.block_issue_80()
        cdb.seed_checkpoint(self.worker, {'kind': 'selection', 'number': 0, 'phase': 'selection',
                                          'url': 'https://github.com/org/repo', 'decision': 'none'})
        self.gh.permissions['alice'] = ('write', 7)
        self.gh.add_comment(80, author=7, body='Use the new schema', login='alice')
        self.run_one()  # resumes the persisted decision: applies it without a poll
        with patch.object(self.worker.execution, 'run_wrapper', return_value=(0, 'AUTOCONTROLLER_NO_ACTION')) as again:
            self.run_one()  # the next normal pass polls, frees Issue #80 and selects again
        again.assert_called_once()

    def test_lingering_selection_with_only_awaiting_issues_releases_the_pass(self):
        """Issue #150: with no actionable Issue, no marker and no decision, the selection task is finished, so
        the next pass reaches Renovate, release and blocker polling instead of resuming the same selection forever.
        """
        self.block_issue_80()
        cdb.seed_checkpoint(self.worker, {'kind': 'selection', 'number': 0, 'phase': 'selection',
                                          'url': 'https://github.com/org/repo'})
        with patch.object(self.worker.execution, 'run_wrapper') as run:
            self.run_one()
        run.assert_not_called()
        self.assertEqual(cdb.read_checkpoint(self.worker), {})
        self.assertNotIn('selection:0', self.worker.state.retry_map())
        with patch.object(self.worker, 'run_renovate', return_value=False) as renovate, \
             patch.object(self.worker.execution, 'run_wrapper') as run:
            self.run_one()
        renovate.assert_called_once()
        run.assert_not_called()

    def test_issue_edit_after_an_interrupted_publish_still_frees_the_blocker(self):
        """Issue #150: when the save after a comment POST fails, the POSTed comment is still adopted, not duplicated. An
        Issue edit made in response to the comment must still free the blocker.
        """
        self.cards = [issue(80)]
        real_save = storage.Tx.save_blocker

        def save_failing_publish(tx, project, number, fields):
            if fields.get('published'):
                raise m.ControllerError('simulated save failure after the POST')
            return real_save(tx, project, number, fields)

        with self.selector_run(BLOCK_80 + '\nAUTOCONTROLLER_NO_ACTION'), \
             patch.object(storage.Tx, 'save_blocker', save_failing_publish):
            self.run_one()
        self.assertEqual(len(self.gh.posts), 1)
        self.gh.issues[80]['labels'] = [{'name': 'clarified'}]  # the user edits the Issue in response to the comment
        restarted = self.new_worker()
        with patch.object(restarted.execution, 'run_wrapper', return_value=(0, 'AUTOCONTROLLER_NO_ACTION')) as again:
            self.run_one(worker=restarted)
        again.assert_called_once()
        self.assertEqual(len(self.gh.posts), 1, 'the adopted comment is reused, not posted again')
        self.assertFalse(restarted.state.db.load_blockers('demo')[80]['awaiting'])

    def test_reply_posted_during_the_selector_run_wakes_on_the_next_poll(self):
        """A reply made while the selector runs is newer than the snapshot cursor, so the next poll wakes the Issue."""
        self.cards = [issue(80)]

        def reply():
            self.gh.permissions['alice'] = ('write', 7)
            self.gh.add_comment(80, author=7, body='Use the new schema', login='alice')

        with self.selector_run(BLOCK_80 + '\nAUTOCONTROLLER_NO_ACTION', side_effect=reply):
            self.run_one()
        self.assertEqual(len(self.gh.posts), 1)
        with self.selector_run('AUTOCONTROLLER_NO_ACTION') as again:
            self.run_one()
        again.assert_called_once()
        self.assertFalse(self.worker.state.db.load_blockers('demo')[80]['awaiting'])

    def test_issue_edit_during_the_selector_run_frees_the_blocker(self):
        """An Issue edit made while the selector runs differs from the facts in the snapshot, so it frees the blocker."""
        self.cards = [issue(80)]

        def edit():
            self.gh.issues[80]['labels'] = [{'name': 'clarified'}]

        with self.selector_run(BLOCK_80 + '\nAUTOCONTROLLER_NO_ACTION', side_effect=edit):
            self.run_one()
        with self.selector_run('AUTOCONTROLLER_NO_ACTION') as again:
            self.run_one()
        again.assert_called_once()
        self.assertFalse(self.worker.state.db.load_blockers('demo')[80]['awaiting'])

    def test_restart_mid_selection_resumes_the_stored_snapshot_and_a_later_reply_still_wakes(self):
        """A marked selection resumes on a new worker with its stored snapshot: no new snapshot is taken, the stored
        cursor and facts govern the row, and a reply made after the start still wakes it."""
        self.cards = [issue(80)]
        cdb.seed_checkpoint(self.worker, {'kind': 'selection', 'number': 0, 'phase': 'selection',
                                          'url': 'https://github.com/org/repo', 'selection_head': 'head-a',
                                          'selection_snapshot': json.dumps({'cursor': 4000,
                                                                            'facts': {'80': 'stored-facts'}})})
        cdb.seed_marker(self.worker.state.state_home, 'demo', {'status': 'settled', 'session_id': 'ses-demo'})
        restarted = self.new_worker()
        observed = {'state': 'settled', 'evidence': [], 'text': BLOCK_80 + '\nAUTOCONTROLLER_NO_ACTION'}
        with patch.object(restarted.selection, 'selection_snapshot') as fresh, \
             patch.object(restarted.checkout, 'checkout_head', return_value='head-a'), \
             patch.object(restarted.execution, 'release_settled', return_value=True):
            restarted.selection.select_next_issue(self.cards, checkpoint=cdb.read_checkpoint(restarted), observed=observed)
        fresh.assert_not_called()  # a marked selection keeps its stored snapshot, never a new one
        row = restarted.state.db.load_blockers('demo')[80]
        self.assertEqual((row['cursor'], row['facts']), (4000, 'stored-facts'))
        cdb.release_marker(self.state, 'demo')
        self.gh.permissions['alice'] = ('write', 7)
        self.gh.add_comment(80, author=7, body='Reply after the selection started', login='alice')
        with patch.object(restarted.execution, 'run_wrapper', return_value=(0, 'AUTOCONTROLLER_NO_ACTION')) as again:
            self.run_one(worker=restarted)
        again.assert_called_once()  # the reply is newer than the stored cursor, so the next normal pass wakes the row

    def test_reblock_in_the_same_pass_as_a_free_ignores_the_reply_that_freed_it(self):
        """A reply frees a blocker, and the same pass re-reports it. That reply must not wake the Issue again, but a
        later reply must. The re-report's cursor comes from its own snapshot, taken after the freeing reply."""
        self.block_issue_80()
        self.gh.permissions['alice'] = ('write', 7)
        freeing_reply = self.gh.add_comment(80, author=7, body='Use the new schema', login='alice')
        # One pass: the poll frees Issue #80 on the reply, then the selector (fresh snapshot) reports it again.
        with self.selector_run(BLOCK_80 + '\nAUTOCONTROLLER_NO_ACTION') as reported:
            self.run_one()
        reported.assert_called_once()
        row = self.worker.state.db.load_blockers('demo')[80]
        self.assertTrue(row['awaiting'])
        self.assertEqual(row['cursor'], freeing_reply)  # from the snapshot of the selection that re-reported it
        with patch.object(self.worker.execution, 'run_wrapper', return_value=(0, 'AUTOCONTROLLER_NO_ACTION')) as again:
            self.run_one()
        again.assert_not_called()  # the freeing reply is not counted a second time
        self.assertTrue(self.worker.state.db.load_blockers('demo')[80]['awaiting'])
        self.gh.add_comment(80, author=7, body='A new reply', login='alice')
        with patch.object(self.worker.execution, 'run_wrapper', return_value=(0, 'AUTOCONTROLLER_NO_ACTION')) as again:
            self.run_one()
        again.assert_called_once()  # a reply made after the re-report wakes it

    def test_no_actionable_guard_with_a_marker_still_reconciles_the_owned_session(self):
        """The no-actionable guard applies only without a marker: an owned session is reconciled, not dropped."""
        self.block_issue_80()
        cdb.seed_checkpoint(self.worker, {'kind': 'selection', 'number': 0, 'phase': 'selection',
                                          'url': 'https://github.com/org/repo'})
        cdb.seed_marker(self.worker.state.state_home, 'demo', {'status': 'resuming', 'session_id': 'ses-demo'})
        with patch.object(self.worker.execution, 'run_wrapper', return_value=(0, 'AUTOCONTROLLER_NO_ACTION')) as run:
            self.worker.selection.select_next_issue([issue(80)], checkpoint=cdb.read_checkpoint(self.worker),
                                          observed={'state': 'active', 'evidence': [], 'text': ''})
        run.assert_called_once()  # the owned session is reconciled, not finished by the no-actionable guard
        self.assertTrue(self.worker.state.has_marker(), 'an owned session must not be dropped by the no-actionable guard')
        self.assertEqual(cdb.read_checkpoint(self.worker)['kind'], 'selection')

    def test_authorised_reply_after_an_unavailable_check_still_frees_the_blocker(self):
        """Issue #150: an unavailable permission verdict does not hide a later authorised reply, and the
        cursor stays before the unavailable comment, so it is checked again.
        """
        self.block_issue_80()
        self.gh.permissions['alice'] = 'gh: Internal Server Error (HTTP 500)'
        self.gh.permissions['bob'] = ('write', 8)
        self.gh.add_comment(80, author=7, body='First, unverifiable', login='alice')
        self.gh.add_comment(80, author=8, body='Use the new schema', login='bob')
        with patch.object(self.worker.execution, 'run_wrapper', return_value=(0, 'AUTOCONTROLLER_NO_ACTION')) as again:
            self.run_one()
        again.assert_called_once()
        self.assertFalse(self.worker.state.db.load_blockers('demo')[80]['awaiting'])

    def test_unavailable_then_unauthorised_keeps_the_cursor_before_the_unavailable_comment(self):
        self.block_issue_80()
        cursor_before_replies = self.worker.state.db.load_blockers('demo')[80]['cursor']
        self.gh.permissions['alice'] = 'gh: Internal Server Error (HTTP 500)'
        self.gh.permissions['mallory'] = ('read', 9)
        unverifiable = self.gh.add_comment(80, author=7, body='Unverifiable', login='alice')
        self.gh.add_comment(80, author=9, body='Unauthorised', login='mallory')
        with patch.object(self.worker.execution, 'run_wrapper') as again:
            self.run_one()
        again.assert_not_called()
        row = self.worker.state.db.load_blockers('demo')[80]
        self.assertTrue(row['awaiting'])
        # The cursor stops before the unverifiable comment, so it is checked again; the snapshot cursor is the start.
        self.assertEqual(row['cursor'], cursor_before_replies)
        self.assertLess(row['cursor'], unverifiable)

    def test_blocker_text_only_in_tool_output_posts_nothing_and_the_decision_applies(self):
        """Only the agent's final message counts for blockers: a blocker line printed by a tool (log only) parks nothing."""
        w = self.worker
        self.cards = [issue(80), issue(81)]
        log = BLOCK_80 + '\nAUTOCONTROLLER_SELECT_ISSUE #81'
        with self.selector_run(log, final='AUTOCONTROLLER_SELECT_ISSUE #81') as run, \
             patch.object(w.state.project, 'set_status'):
            self.run_one()
        run.assert_called_once()
        self.assertEqual(self.gh.posts, [])
        self.assertEqual(w.state.db.load_blockers('demo'), {})
        self.assertEqual(cdb.read_checkpoint(w)['number'], 81)

    def test_malformed_blocker_beside_a_selection_is_ignored_and_the_selection_starts(self):
        w = self.worker
        self.cards = [issue(80), issue(81)]
        output = 'AUTOCONTROLLER_ISSUE_BLOCKED #80 blocker=missing the needed field\nAUTOCONTROLLER_SELECT_ISSUE #81'
        with self.selector_run(output) as run, patch.object(w.state.project, 'set_status'):
            self.run_one()
        run.assert_called_once()
        self.assertEqual(self.gh.posts, [])
        self.assertEqual(w.state.db.load_blockers('demo'), {})
        self.assertEqual(cdb.read_checkpoint(w)['number'], 81)

    def test_issue_both_selected_and_blocked_starts_the_selection_and_posts_nothing(self):
        w = self.worker
        self.cards = [issue(80), issue(81)]
        output = BLOCK_80 + '\nAUTOCONTROLLER_SELECT_ISSUE #80'
        with self.selector_run(output) as run, patch.object(w.state.project, 'set_status'):
            self.run_one()
        run.assert_called_once()
        self.assertEqual(self.gh.posts, [])
        self.assertEqual(w.state.db.load_blockers('demo'), {})
        self.assertEqual(cdb.read_checkpoint(w)['number'], 80)

    def test_failed_final_message_observation_saves_nothing_and_the_next_pass_applies_without_a_model_call(self):
        w = self.worker
        self.cards = [issue(80), issue(81)]
        output = BLOCK_80 + '\nAUTOCONTROLLER_SELECT_ISSUE #81'
        failed = []
        with self.selector_run(output) as run:
            settled = w.execution.observe_pending

            def flaky():
                if w.state.has_marker() and not failed:  # the observation right after the run fails once
                    failed.append(True)
                    raise m.ControllerError('simulated observation failure')
                return settled()

            with patch.object(w.execution, 'observe_pending', side_effect=flaky):
                self.run_one()
        run.assert_called_once()
        self.assertTrue(failed)
        self.assertEqual(w.state.db.load_blockers('demo'), {})
        self.assertNotIn('decision', cdb.read_checkpoint(w))
        self.assertIn('selection-final-message', w.state.db.load_notices('demo'))
        self.assertTrue(w.state.has_marker(), 'the marker stays so the next pass reconciles the same root')
        with self.selector_run(output) as again, patch.object(w.state.project, 'set_status'):
            self.run_one()
        again.assert_not_called()  # no second model call: the decision and the blocker come from the settled run
        self.assertEqual(len(self.gh.posts), 1)
        self.assertTrue(w.state.db.load_blockers('demo')[80]['awaiting'])
        self.assertEqual(cdb.read_checkpoint(w)['number'], 81)

    def test_awaiting_issue_is_not_offered_to_the_selector_and_naming_it_starts_nothing(self):
        w = self.worker
        self.block_issue_80()
        self.cards = [issue(80), issue(81)]
        with self.selector_run('AUTOCONTROLLER_NO_ACTION') as run:
            self.run_one()
        run.assert_called_once()
        prompt = run.call_args.args[0]
        self.assertIn('"number": 81', prompt)
        self.assertNotIn('"number": 80', prompt)
        self.assertNotIn('awaiting_input', prompt)
        w.selection.set_selector_idle('stale-signature', 0.0)  # a new selection, as if the backlog changed
        with self.selector_run('AUTOCONTROLLER_SELECT_ISSUE #80') as named, \
             patch.object(w.state.project, 'set_status') as status:
            self.run_one()
        named.assert_called_once()
        status.assert_not_called()
        self.assertTrue(w.state.db.load_blockers('demo')[80]['awaiting'])
        self.assertEqual(len(self.gh.posts), 1)
        self.assertNotIn('chosen_issue', cdb.read_checkpoint(w))
        self.assertIn('selection:0', w.state.retry_map())

    def test_issue_edit_frees_an_unpublished_blocker(self):
        w = self.worker
        self.cards = [issue(80)]
        with self.selector_run(BLOCK_80 + '\nAUTOCONTROLLER_NO_ACTION'), \
             patch.object(controller_github, 'viewer', side_effect=m.ControllerError('simulated viewer failure')):
            self.run_one()
        row = w.state.db.load_blockers('demo')[80]
        self.assertTrue(row['awaiting'])
        self.assertNotEqual(row['published'], row['nonce'])
        self.assertEqual(self.gh.posts, [])
        self.gh.issues[80]['labels'] = [{'name': 'clarified'}]  # an edit, with the controller comment still unrecorded
        with self.selector_run('AUTOCONTROLLER_NO_ACTION'), \
             patch.object(controller_github, 'viewer', side_effect=m.ControllerError('simulated viewer failure')):
            self.run_one()
        self.assertFalse(w.state.db.load_blockers('demo')[80]['awaiting'])

    def test_unrecorded_controller_comment_does_not_free_the_blocker(self):
        w = self.worker
        self.cards = [issue(80)]
        self.gh.permissions['controller-bot'] = ('admin', 900)  # the controller's own account is an authorised writer
        real_save = storage.Tx.save_blocker

        def save_failing_publish(tx, project, number, fields):
            if fields.get('published'):  # the POST landed; the state save after it fails
                raise m.ControllerError('simulated save failure after the POST')
            return real_save(tx, project, number, fields)

        with self.selector_run(BLOCK_80 + '\nAUTOCONTROLLER_NO_ACTION'), \
             patch.object(storage.Tx, 'save_blocker', save_failing_publish):
            self.run_one()
        self.assertEqual(len(self.gh.posts), 1)
        self.assertIsNone(w.state.db.load_blockers('demo')[80]['published'])
        with self.selector_run('AUTOCONTROLLER_NO_ACTION') as again, \
             patch.object(controller_github, 'viewer', side_effect=m.ControllerError('simulated viewer failure')):
            self.run_one()
        again.assert_not_called()
        self.assertTrue(w.state.db.load_blockers('demo')[80]['awaiting'])


class FakeGitHub:
    """Offline stand-in for the few GitHub calls the blocker path makes (issue #150). No network, no gh."""

    VIEWER = {'id': 900, 'login': 'controller-bot', 'type': 'User'}

    def __init__(self, repo='org/repo'):
        self.repo = repo
        self.issues = {}
        self.comments = {}
        self.permissions = {}  # login -> (permission, user id) or an HTTP error text
        self.next_id = 5000
        self.posts = []
        self.fail_post = 0  # POSTs that raise before the comment exists

    def add_issue(self, n, **fields):
        self.issues[n] = {'number': n, 'title': f'Task {n}', 'state': 'open', 'labels': [], 'body': '', **fields}
        self.comments.setdefault(n, [])

    def add_comment(self, n, *, author, body, login=None, kind='User'):
        self.next_id += 1
        user = {'id': author, 'login': login or f'user{author}', 'type': kind}
        self.comments.setdefault(n, []).append({'id': self.next_id, 'body': body, 'user': user})
        return self.next_id

    def gh_json(self, *args, **kwargs):
        if args == ('api', 'user'):
            return dict(self.VIEWER)
        if args[1:3] == ('--method', 'POST'):
            if self.fail_post:
                self.fail_post -= 1
                raise m.ControllerError('simulated POST failure')
            n = int(args[3].rsplit('/issues/', 1)[1].split('/')[0])
            body = args[5][len('body='):]
            cid = self.add_comment(n, author=self.VIEWER['id'], body=body, login=self.VIEWER['login'], kind='User')
            self.posts.append(cid)
            return {'id': cid, 'body': body, 'user': dict(self.VIEWER)}
        path = args[1]
        if path.endswith('/permission'):
            login = path.split('/collaborators/')[1].rsplit('/permission', 1)[0]
            outcome = self.permissions.get(login)
            if outcome is None:  # not a collaborator: GitHub answers 404, which is definitive
                raise m.ControllerError('gh: Not Found (HTTP 404)')
            if isinstance(outcome, str):
                raise m.ControllerError(outcome)
            grant, uid = outcome
            return {'permission': grant, 'user': {'id': uid, 'login': login}}
        if path.endswith('/issues/comments?sort=created&direction=desc&per_page=1'):  # selection_snapshot cursor
            newest = max((c['id'] for cs in self.comments.values() for c in cs), default=None)
            return [] if newest is None else [{'id': newest}]
        if '/issues?' in path:  # the activity list read by selector_signature and the snapshot facts
            return [dict(i) for i in self.issues.values()]
        if '/issues/' not in path:
            raise m.ControllerError(f'offline fake: unexpected GitHub path {path}')
        n = int(path.rsplit('/issues/', 1)[1])
        if n not in self.issues:
            raise m.ControllerError('gh: Not Found (HTTP 404)')
        return dict(self.issues[n])

    def gh_api_pages(self, path, max_items=1000):
        n = int(path.split('/issues/')[1].split('/')[0])
        return [dict(c) for c in self.comments.get(n, [])]


if __name__=='__main__':
    unittest.main()

def activity_row(n, *, updated, comments=0, labels=(), state='open', body_digest=None):
    """One GitHub issues-list row. Comments and updated_at are the attacker-controllable fields."""
    return {'number':n,'updated_at':updated,'comments':comments,'state':state,
            'labels':[{'name':x} for x in labels],'title':f'Task {n}',
            'body':'' if body_digest is None else 'body-'+body_digest}


class OutsiderCommentWake(unittest.TestCase):
    """B3: after an OMO NO_ACTION decision, only real content changes may start a new AI session."""

    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.worker=controller_worker.ProjectWorker({'name':'demo','repo':'org/repo',
                    'directory':'/home/example/repositories/repo','project_owner':'org',
                    'project_number':2,'release':{'enabled':False}},
                    {'state_dir':temp.name,'poll_seconds':300,'wrapper':'/tmp/guard','opencode':'/tmp/opencode'},
                    threading.Event(),threading.Lock())
        cdb.assign_roles(cdb.register_project(temp.name,'demo','org/repo','/home/example/repositories/repo'))
        self.addCleanup(lambda: self.worker.state._db and self.worker.state._db.close())
        w=self.worker
        # The one-time legacy reconciliation has its own offline tests (test_release_coordinator.py).
        for owner,name in ((w.execution,'ensure_unsafe_group_gone'),(w.checkout,'checkout_neutral'),(w.workflow,'reconcile_legacy_workflow_issues')):
            p=patch.object(owner,name,return_value=True);p.start();self.addCleanup(p.stop)
        p=patch.object(w.state,'quota_blocked',return_value=False);p.start();self.addCleanup(p.stop)
        p=patch.object(controller_selection.Selection,'selection_snapshot',return_value=NO_SNAPSHOT);p.start();self.addCleanup(p.stop)  # offline (#150)
        p=patch.object(controller_github,'renovate_prs',return_value=[]);p.start();self.addCleanup(p.stop)

    def board(self,body='a'*64,status='Backlog'):
        return [dict(issue(10,status=status),body_sha256=body)]

    def run_with_activity(self,rows,board):
        with patch.object(controller_github,'gh_json',return_value=rows):
            return self.worker.one_iteration()

    def test_outsider_comment_after_no_action_does_not_start_ai(self):
        w=self.worker
        base=[activity_row(10,updated='2026-11-25T08:00:00Z')]
        with patch.object(w.execution,'run_wrapper',return_value=(0,'AUTOCONTROLLER_NO_ACTION')) as run, \
             patch.object(w.state.project,'active_items',return_value=self.board()):
            self.run_with_activity(base,None)
            self.assertEqual(run.call_count,1)
            # Outsider comment: updated_at and comments bump; no content change.
            self.run_with_activity([activity_row(10,updated='2026-11-26T09:00:00Z',comments=7)],None)
        self.assertEqual(run.call_count,1)

    def test_legacy_string_snapshot_wakes_once_then_outsider_comments_do_not(self):
        # A legacy plain-string skip file compares by equality with the new dict
        # snapshot, so the first iteration after upgrade is one deliberate
        # re-selection. The snapshot is then stored as a dict and outsider
        # comments no longer wake anything.
        w=self.worker
        w.selection.set_selector_idle('legacy-string',time.time()+86400)
        with patch.object(w.execution,'run_wrapper',return_value=(0,'AUTOCONTROLLER_NO_ACTION')) as run, \
             patch.object(w.state.project,'active_items',return_value=self.board()):
            self.run_with_activity([activity_row(10,updated='2026-11-26T08:00:00Z')],None)
            self.assertEqual(run.call_count,1)
            self.run_with_activity([activity_row(10,updated='2026-11-26T09:00:00Z',comments=3)],None)
        self.assertEqual(run.call_count,1)
        self.assertIsInstance(w.selection.load_selector_idle()['signature'],dict)

    def test_body_edit_wakes_after_no_action(self):
        w=self.worker
        with patch.object(w.execution,'run_wrapper',return_value=(0,'AUTOCONTROLLER_NO_ACTION')) as run:
            with patch.object(w.state.project,'active_items',return_value=self.board(body='a'*64)):
                self.run_with_activity([activity_row(10,updated='2026-11-25T08:00:00Z')],None)
            with patch.object(w.state.project,'active_items',return_value=self.board(body='b'*64)):
                self.run_with_activity([activity_row(10,updated='2026-11-25T08:00:00Z')],None)
        self.assertEqual(run.call_count,2)

    def test_label_change_wakes_after_no_action(self):
        w=self.worker
        with patch.object(w.execution,'run_wrapper',return_value=(0,'AUTOCONTROLLER_NO_ACTION')) as run, \
             patch.object(w.state.project,'active_items',return_value=self.board()):
            self.run_with_activity([activity_row(10,updated='2026-11-25T08:00:00Z')],None)
            self.run_with_activity([activity_row(10,updated='2026-11-25T08:00:00Z',labels=('bug',))],None)
        self.assertEqual(run.call_count,2)

    def test_status_change_wakes_after_no_action(self):
        w=self.worker
        with patch.object(w.execution,'run_wrapper',return_value=(0,'AUTOCONTROLLER_NO_ACTION')) as run:
            with patch.object(w.state.project,'active_items',return_value=self.board(status='Backlog')):
                self.run_with_activity([activity_row(10,updated='2026-11-25T08:00:00Z')],None)
            with patch.object(w.state.project,'active_items',return_value=self.board(status='Todo')):
                self.run_with_activity([activity_row(10,updated='2026-11-25T08:00:00Z')],None)
        self.assertEqual(run.call_count,2)

    def test_newly_active_issue_in_window_does_not_wake_and_is_merged(self):
        # An outsider comment can pull an admitted issue into the 100-item window
        # that was previously absent. That alone must not wake a paid session.
        w=self.worker
        board=[dict(issue(10),body_sha256='a'*64),dict(issue(11),body_sha256='c'*64)]
        with patch.object(w.execution,'run_wrapper',return_value=(0,'AUTOCONTROLLER_NO_ACTION')) as run, \
             patch.object(w.state.project,'active_items',return_value=board):
            self.run_with_activity([activity_row(10,updated='2026-11-25T08:00:00Z')],None)
            self.run_with_activity([activity_row(10,updated='2026-11-25T08:00:00Z'),
                                    activity_row(11,updated='2026-11-26T09:00:00Z',comments=4)],None)
        self.assertEqual(run.call_count,1)
        stored=w.selection.load_selector_idle()['signature']
        self.assertIn('11',stored['issues'])

    def test_released_board_membership_change_still_wakes(self):
        w=self.worker
        with patch.object(w.execution,'run_wrapper',return_value=(0,'AUTOCONTROLLER_NO_ACTION')) as run:
            with patch.object(w.state.project,'active_items',return_value=self.board()):
                self.run_with_activity([activity_row(10,updated='2026-11-25T08:00:00Z')],None)
            with patch.object(w.state.project,'active_items',return_value=self.board()+[dict(issue(12),body_sha256='e'*64)]):
                self.run_with_activity([activity_row(10,updated='2026-11-25T08:00:00Z')],None)
        self.assertEqual(run.call_count,2)

    def test_selector_wake_pure_decider(self):
        stored={'board':'b1','issues':{'10':'x'}}
        self.assertEqual(controller_protocol.selector_wake(stored,{'board':'b1','issues':{'10':'x'}})[0],False)
        self.assertEqual(controller_protocol.selector_wake(stored,{'board':'b2','issues':{'10':'x'}})[0],True)
        self.assertEqual(controller_protocol.selector_wake(stored,{'board':'b1','issues':{'10':'y'}})[0],True)
        self.assertEqual(controller_protocol.selector_wake(stored,{'board':'b1','issues':{'10':'x','11':'z'}})[0],False)
        self.assertEqual(controller_protocol.selector_wake('old','old'),(False,'old'))
        self.assertEqual(controller_protocol.selector_wake('old','new')[0],True)
        self.assertEqual(controller_protocol.selector_wake('old',{'board':'b','issues':{}})[0],True)


class SelectionReconcile(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.w=controller_worker.ProjectWorker({'name':'demo','repo':'org/repo',
                'directory':'/home/example/repositories/repo','project_owner':'org','project_number':2},
                {'state_dir':temp.name,'wrapper':'/tmp/guard','opencode':'/tmp/opencode'},
                threading.Event(),threading.Lock())
        cdb.assign_roles(cdb.register_project(temp.name,'demo','org/repo','/home/example/repositories/repo'))
        self.addCleanup(lambda: self.w.state._db and self.w.state._db.close())
        mock=patch.object(controller_selection.Selection,'selection_snapshot',return_value=NO_SNAPSHOT)  # offline (issue #150)
        mock.start();self.addCleanup(mock.stop)

    def test_selected_issue_retries_github_without_new_ai_call(self):
        w=self.w
        with patch.object(w.checkout,'checkout_neutral',return_value=True), \
             patch.object(w.execution,'run_wrapper',return_value=(0,'AUTOCONTROLLER_SELECT_ISSUE #18')) as model, \
             patch.object(w.state.project,'item',side_effect=[RuntimeError('temporary GitHub failure'),issue(18)]), \
             patch.object(controller_github,'issue_state',return_value='open'), \
             patch.object(w.state.project,'set_status'):
            with self.assertRaises(RuntimeError):
                w.selection.select_next_issue([issue(18)])
            checkpoint=cdb.read_checkpoint(w)
            self.assertEqual(checkpoint['decision'],'issue')
            self.assertEqual(checkpoint['chosen_issue'],18)
            w.selection.select_next_issue([issue(18)],checkpoint=checkpoint)
        model.assert_called_once()
        self.assertEqual(cdb.read_checkpoint(w)['number'],18)

    def test_selected_parked_issue_takes_the_retry_path_and_never_violates_the_task_schema(self):
        """The model may pick an Issue whose parked copy still exists (owned=0). The availability check must reject it
        into the retry path, not write a second unfinished task for the same Issue (IntegrityError).

        Mutation check: removing ``f"issue:{chosen}" in self.parked_keys()`` from the availability check makes
        save_checkpoint raise for the duplicate task and this test fails.
        """
        w=self.w
        cdb.seed_parked(w,{'kind':'issue','number':18,'url':'https://github.com/org/repo/issues/18',
                           'phase':'code','started':1.0})
        with patch.object(w.checkout,'checkout_neutral',return_value=True), \
             patch.object(w.execution,'run_wrapper',return_value=(0,'AUTOCONTROLLER_SELECT_ISSUE #18')), \
             patch.object(w.state.project,'item',return_value=issue(18)), \
             patch.object(controller_github,'issue_state',return_value='open'), \
             patch.object(w.state.project,'set_status') as status:
            w.selection.select_next_issue([issue(18)])
        status.assert_not_called()
        # The unavailable selection is retried under the selection key (selection:0), like any other rejected choice.
        self.assertIsNotNone(w.state.retry_map().get('selection:0'),'the unavailable selection enters the retry path')
        self.assertNotIn('decision',cdb.read_checkpoint(w),'the rejected decision is cleared, not promoted')
        self.assertNotEqual(cdb.read_checkpoint(w).get('kind'),'issue','no owned Issue checkpoint is created')
        self.assertIn('issue:18',w.state.parked_keys(),'the parked copy is left for restore_parked')

    def test_noaction_retries_github_without_new_ai_call(self):
        w=self.w
        with patch.object(w.checkout,'checkout_neutral',return_value=True), \
             patch.object(w.execution,'run_wrapper',return_value=(0,'AUTOCONTROLLER_NO_ACTION')) as model, \
             patch.object(w.selection,'selector_signature',side_effect=[RuntimeError('api failed'), 'signature']):
            with self.assertRaises(RuntimeError):
                w.selection.select_next_issue([issue(18)])
            cp=cdb.read_checkpoint(w)
            self.assertEqual(cp['decision'],'none')
            w.selection.select_next_issue([issue(18)],checkpoint=cp)
        model.assert_called_once()
        self.assertEqual(cdb.read_checkpoint(w),{})
        self.assertEqual(w.selection.load_selector_idle()['signature'],'signature')
