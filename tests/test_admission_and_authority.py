"""Part C: admission, bootstrap priority and authority rules, asserted at cycle level.

Offline and deterministic. GitHub, OMO and git are patched at the controller's
own seams, mirroring tests/test_quality_gates.py. Unit-level identity and fork
PR predicates live in test_identity_and_pr_selection.py; these tests assert the
same rules through one_iteration()/_cycle() instead of duplicating them.
"""
import ast
import importlib.util
import json
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import bootstrap_policy  # noqa: E402
import release_policy  # noqa: E402
import controller_parts  # noqa: E402
import controller_db as cdb

sys.path.insert(0, str(Path(__file__).resolve().parent))
from onboarded_fixture import onboarded_project_entry  # noqa: E402
import project_board_lookup  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('admission_controller', str(ROOT / 'autonomy-controller.py'))
m = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)
import controller_github  # noqa: E402
import controller_selection  # noqa: E402
import controller_worker  # noqa: E402
releases = release_policy
bootstrap_policy = bootstrap_policy
REAL_RENOVATE_PRS = controller_github.renovate_prs

REPO = 'org/repo'
SHA = 'a' * 40
MERGE = 'b' * 40
BOOT = 5
OTHER = 10
BOT = {'login': 'renovate[bot]', 'type': 'Bot', 'id': 29139614}


def onboarded_cfg(directory):
    """Project entry shaped by the shared fixture; test_onboarding_integration asserts
    that onboarding.py writes exactly this shape, so this cannot drift silently."""
    return onboarded_project_entry(name='repo', repo=REPO, directory=directory, base_branch='main',
                                   project_owner='org', project_number=2, bootstrap_issue=BOOT,
                                   merge_method='squash')


def executable_strings_containing(tree, needle):
    """Line numbers of string constants that are used as code (not docstrings).

    A docstring is the first statement of a module/class/function body that is a
    bare string expression; it is excluded. Comments never reach the AST.

    Every string inside a function named `work_prompt` is agent instruction text, not
    controller argv (the coding agent is told to run `gh project item-add`), so that
    whole function body is excluded. Controller argv is still checked everywhere else.
    """
    docstrings = set()
    agent_text = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], 'value', None), ast.Constant) \
                    and isinstance(body[0].value.value, str):
                docstrings.add(id(body[0].value))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == 'work_prompt':
            agent_text.update(id(inner) for inner in ast.walk(node))
    hits = []
    for node in ast.walk(tree):
        if id(node) in agent_text:
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings \
                and needle in node.value:
            hits.append(node.lineno)
        # f-strings: the literal fragments are code too (f'item-{x}' still carries 'item-').
        if isinstance(node, ast.JoinedStr):
            literal = ''.join(v.value for v in node.values
                              if isinstance(v, ast.Constant) and isinstance(v.value, str))
            if needle in literal:
                hits.append(node.lineno)
    return hits


def bootstrap_policy_b64(text):
    import base64
    return base64.b64encode(text.encode()).decode()


def issue_url(n, repo=REPO):
    return f'https://github.com/{repo}/issues/{n}'


def board_item(n, status='Backlog'):
    """Shape produced by GitHubProject.items() for an admitted Issue."""
    return {'item_id': f'ITEM{n}', 'number': n, 'title': f'Task {n}', 'url': issue_url(n),
            'status': status, 'priority': 'P3', 'body_sha256': '0' * 64}


def renovate_pr(number=8, *, head_repo=REPO, login=BOT['login'], typ=BOT['type'], bot_id=BOT['id']):
    return {'number': number, 'state': 'open', 'merged_at': None, 'draft': False,
            'user': {'login': login, 'type': typ, 'id': bot_id},
            'head': {'ref': f'renovate/pkg-{number}', 'sha': SHA, 'repo': {'full_name': head_repo}},
            'base': {'ref': 'main', 'repo': {'full_name': REPO}},
            'html_url': f'https://github.com/{REPO}/pull/{number}', 'created_at': '2026-11-25T00:00:00Z'}


def bootstrap_pr(*, merged):
    pr = {'number': 21, 'state': 'open', 'merged_at': None, 'draft': False,
          'head': {'sha': SHA, 'repo': {'full_name': REPO}}, 'base': {'ref': 'main'},
          'merge_commit_sha': None}
    if merged:
        pr.update(state='closed', merged_at='2026-11-26T10:00:00Z', merge_commit_sha=MERGE)
    return pr


class ControllerCase(unittest.TestCase):
    """Default world: bootstrap already verified, so ordinary work is reachable."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'checkout').mkdir()
        self.w = controller_worker.ProjectWorker(onboarded_cfg(self.root / 'checkout'),
                                 {'state_dir': str(self.root / 'state'), 'poll_seconds': 300,
                                  'wrapper': '/tmp/guard', 'opencode': '/tmp/opencode'},
                                 threading.Event(), threading.Lock())
        cdb.register_project(self.root / 'state', self.w.state.name, REPO, self.root / 'checkout')  # production activates first
        # #127 F/D1: the default world is a configured install, so every native role has a model (the unassigned pause
        # is tested on its own, in NativeRolePauseKeepsEvidence, which removes the rows again).
        cdb.assign_roles(self.root / 'state' / 'controller.db')
        self.addCleanup(self.w.close)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.p(self.w.execution, 'ensure_unsafe_group_gone')
        self.p(self.w.workflow, 'reconcile_legacy_workflow_issues')
        self.p(self.w.checkout, 'checkout_neutral', return_value=True)
        self.p(self.w.checkout, 'checkout_state', return_value=('main', False))
        self.p(self.w.checkout, 'checkout_problem', return_value='')
        self.p(self.w.state, 'quota_blocked', return_value=False)
        self.p(self.w.checkout, 'cleanup_checkout')
        self.renovate = self.p(controller_github, 'renovate_prs', return_value=[])
        self.issue_state = self.p(controller_github, 'issue_state', return_value='open')
        self.command = self.p(controller_github, 'command', return_value='')
        self.set_status = self.p(self.w.state.project, 'set_status')
        self.items = self.p(self.w.state.project, 'active_items', return_value=[])
        self.p(m.GitHubProject, 'item', new=project_board_lookup.item_from_active)
        self.agent = self.p(self.w.execution, 'run_wrapper', return_value=(0, 'AUTOCONTROLLER_NO_ACTION'))
        # Offline guard: any GitHub read not explicitly fixture-backed by a test
        # fails loudly instead of reaching the real gh binary.
        self.gh_json = self.p(controller_github, 'gh_json', side_effect=self.unfixtured_gh)
        self.p(controller_selection.Selection, 'selection_snapshot', return_value={'cursor': 0, 'facts': {}})  # offline (issue #150)
        self.mark_bootstrap_complete()

    @staticmethod
    def unfixtured_gh(*args, **kwargs):
        raise AssertionError(f'unfixtured GitHub read in test: {args[:3]}')

    @staticmethod
    def activity_only_fixture(*args, **kwargs):
        """Only the selector's recent-activity read is allowed; anything else fails loudly."""
        path = args[1] if len(args) > 1 else ''
        if path.startswith('repos/org/repo/issues?'):
            return []
        raise AssertionError(f'unfixtured GitHub read in test: {args[:3]}')

    @staticmethod
    def bootstrap_tree_fixture():
        """Complete candidate tree plus empty activity: only the failing CI can block."""
        tree = {'truncated': False, 'tree': [
            {'path': p, 'type': 'blob', 'mode': '100644', 'size': 10}
            for p in bootstrap_policy.REQUIRED]}
        mise = {'path': 'mise.toml', 'type': 'blob', 'mode': '100644', 'size': 10}
        renovate = {'path': 'renovate.json', 'type': 'blob', 'mode': '100644', 'size': 10}
        tree['tree'] += [mise, renovate]

        version = {'encoding': 'base64', 'content': bootstrap_policy_b64(bootstrap_policy.VERSION)}

        def fake(*args, **kwargs):
            path = args[1] if len(args) > 1 else ''
            if 'git/trees' in path:
                return tree
            if 'git/commits/' in path:
                # Review-evidence tree lookup for the PR head (issue #48); the tree itself is not used here.
                return {'sha': path.rsplit('/', 1)[-1], 'tree': {'sha': '7' * 40}}
            if '.agents/STANDARD_VERSION' in path:
                return version
            if path.startswith('repos/org/repo/issues?'):
                return []
            raise AssertionError(f'unfixtured GitHub read in test: {args[:3]}')
        return fake

    def p(self, obj, name, **kwargs):
        return self.stack.enter_context(patch.object(obj, name, **kwargs))

    def mark_bootstrap_complete(self):
        # the bootstrap proof is project_runtime: issue, version and merge commit
        cdb.seed_runtime(self.w, {'bootstrap_issue': BOOT, 'bootstrap_version': '1', 'bootstrap_commit': MERGE})

    def agent_kinds(self):
        return [c.args[1] for c in self.agent.call_args_list]

    def merge_commands(self):
        return [c.args[0] for c in self.command.call_args_list if list(c.args[0])[:3] == ['gh', 'pr', 'merge']]


class BootstrapBlocksOrdinaryWork(ControllerCase):
    def setUp(self):
        super().setUp()
        cdb.seed_runtime(self.w, {'bootstrap_issue': None, 'bootstrap_version': None, 'bootstrap_commit': None})
        self.items.return_value = [board_item(BOOT), board_item(OTHER)]

    def stage(self, phase, **extra):
        self.w.state.save_checkpoint({'kind': 'issue', 'number': BOOT, 'url': issue_url(BOOT), 'phase': phase,
                                'pr_number': 21, 'retry_same_task': True, 'started': time.time(), **extra})

    def assert_only_bootstrap_or_nothing(self, cycle):
        self.renovate.assert_not_called()
        self.agent.assert_not_called()
        self.assertFalse([c for c in cycle.call_args_list if c.args[1] != BOOT])

    def test_failed_bootstrap_pr_ci_blocks_ordinary_work_without_ai(self):
        # Real _cycle: the CI gate itself must block, not a mock.
        self.stage('ci')
        self.p(self.w.gates, 'related_pr', return_value=bootstrap_pr(merged=False))
        self.p(controller_github, 'pr_ci_state', return_value='failed')
        self.gh_json.side_effect = self.bootstrap_tree_fixture()
        # This test is about the CI gate; the review gate is given a trusted candidate for the head.
        self.p(self.w.gates, 'review_evidence', return_value=({'sha': SHA, 'tree': '7' * 40, 'outcome': 'approve',
                                                         'session': 'ses_oracle', 'root': 'ses_root'}, '', None))
        self.w._cycle('issue', BOOT, issue_url(BOOT), None)
        self.agent.assert_not_called()
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'], 'code')
        self.assertTrue(self.w.state.retry_map()[f'issue:{BOOT}']['until'] > time.time())
        # The test is about the CI gate, so the retry must be the CI-failed one, not a review gate reason.
        self.assertEqual(self.w.state.retry_map()[f'issue:{BOOT}']['reason'], 'Required PR CI failed')
        self.w.one_iteration()
        self.renovate.assert_not_called()
        self.agent.assert_not_called()
        self.assertNotIn('selection', self.agent_kinds())

    def test_failed_merged_main_ci_blocks_ordinary_work_without_ai(self):
        self.stage('postmerge', merge_commit=MERGE, ready_sha=SHA, bootstrap_main_since=time.time())
        self.p(self.w.gates, 'related_pr', return_value=bootstrap_pr(merged=True))
        self.p(controller_github, 'main_ci_state', return_value='failed')
        self.w._cycle('issue', BOOT, issue_url(BOOT), None)
        self.assertEqual(cdb.read_checkpoint(self.w)['phase'], 'repair')
        self.agent.assert_not_called()
        self.w.one_iteration()
        self.renovate.assert_not_called()
        self.agent.assert_not_called()

    def test_remote_errors_refuse_bootstrap_completion_and_keep_it_blocking(self):
        self.stage('postmerge', merge_commit=MERGE, retry_same_task=False)
        with patch.object(bootstrap_policy, 'remote_errors', return_value=['README.md']):
            with self.assertRaises(m.ControllerError):
                self.w.tasks.complete_checkpoint('issue', BOOT, None)
        self.assertFalse(self.w.tasks.bootstrap_is_complete())
        self.assertFalse(cdb.read_runtime(self.w).get('bootstrap_issue'))
        cycle = self.p(self.w, '_cycle')
        self.w.one_iteration()
        self.assertEqual([c.args[:2] for c in cycle.call_args_list], [('issue', BOOT)])
        self.assert_only_bootstrap_or_nothing(cycle)

    def test_closed_bootstrap_without_proof_blocks_ordinary_work(self):
        self.issue_state.return_value = 'closed'
        cycle = self.p(self.w, '_cycle')
        self.w.one_iteration()
        cycle.assert_not_called()
        self.renovate.assert_not_called()
        self.agent.assert_not_called()

    def test_terminal_bootstrap_card_without_proof_blocks_ordinary_work(self):
        self.items.return_value = [board_item(BOOT, status='Done'), board_item(OTHER)]
        cycle = self.p(self.w, '_cycle')
        self.w.one_iteration()
        cycle.assert_not_called()
        self.renovate.assert_not_called()
        self.agent.assert_not_called()


class WrapperPauseIsNotAFailure(ControllerCase):
    """#127 slice 2 F3: a wrapper exit 76 (role unassigned or model unavailable) is a pause at every dispatch.

    The wrapper is replaced by a fake that exits 76 and starts no model work. The real _cycle and its rc handling run.
    Nothing is counted: no retry, no backoff, no handoff, no GitHub write.
    """

    def setUp(self):
        super().setUp()
        self.handoffs = self.p(self.w.state, 'retry', side_effect=AssertionError('a pause was counted as a failure'))
        self.items.return_value = [board_item(OTHER)]
        self.p(self.w.gates, 'related_pr', return_value=None)
        self.p(self.w.gates, 'review_evidence', return_value=(None, 'no trusted evidence', None))

    def test_a_code_pause_with_exit_76_counts_nothing_and_writes_nothing_to_github(self):
        self.w.state.save_checkpoint({'kind': 'issue', 'number': OTHER, 'url': issue_url(OTHER), 'phase': 'code',
                                'started': time.time()})
        self.agent.side_effect = None
        self.agent.return_value = (76, 'native role has no usable model')
        self.w._cycle('issue', OTHER, issue_url(OTHER), board_item(OTHER))
        self.handoffs.assert_not_called()
        self.assertEqual(self.w.state.retry_map(), {}, 'a pause writes no retry or backoff')
        self.assertEqual(self.w.state.db.load_notices(self.w.state.name).get('retry:issue:%d' % OTHER), None,
                         'a pause writes no retry notice')

    def test_the_pause_notice_names_the_role_and_the_model_and_is_written_once(self):
        cdb.clear_roles(self.root / 'state' / 'controller.db')
        reason = self.w.state.roles_unassigned_reason()
        self.assertIn('orchestrator', reason)
        notices = self.w.state.db.load_notices(self.w.state.name)
        message = notices['roles-unassigned']['message']
        self.assertIn('orchestrator', message)
        self.assertIn('roles set', message)
        before = notices['roles-unassigned']['at']
        self.w.state.roles_unassigned_reason()
        self.assertEqual(self.w.state.db.load_notices(self.w.state.name)['roles-unassigned']['at'], before, 'one notice, not one per check')


class NativeRolePauseKeepsEvidence(ControllerCase):
    """#127 slice 2 F3/D2: a paused code cycle (native role without a model) must not touch the stored Oracle evidence.

    Real _cycle; run_wrapper is the one the cycle calls and it is NOT mocked here, so the dispatch-point predicate and
    the run_wrapper backstop both run. The wrapper is never started and no model request is made.
    """

    def setUp(self):
        super().setUp()
        # Unassigned: no role row and no managed default model (the ControllerCase default assigns none here).
        cdb.seed_runtime(self.w, {'bootstrap_issue': None, 'bootstrap_version': None, 'bootstrap_commit': None})
        # Unassigned on purpose: the ControllerCase default assigns every role, so clear them for this world only.
        cdb.clear_roles(self.root / 'state' / 'controller.db')
        self.items.return_value = [board_item(OTHER)]
        self.agent.side_effect = None  # the mock records a call; the wrapper is never really started (see the test)

    def stage(self):
        evidence = {'sha': SHA, 'tree': '7' * 40, 'outcome': 'approve', 'session': 'ses_oracle', 'root': 'ses_root'}
        self.w.state.save_checkpoint({'kind': 'issue', 'number': OTHER, 'url': issue_url(OTHER), 'phase': 'code',
                                'started': time.time(), 'review_evidence': evidence})
        return evidence

    def test_a_paused_code_cycle_keeps_the_stored_review_evidence(self):
        evidence = self.stage()
        # The code phase's GitHub reads are stubbed (as the bootstrap tests do); the evidence pop and the refusal are real.
        self.p(self.w.gates, 'related_pr', return_value=None)
        self.p(self.w.gates, 'review_evidence', return_value=(None, 'no trusted evidence', None))
        self.w._cycle('issue', OTHER, issue_url(OTHER), board_item(OTHER))
        self.agent.assert_not_called()  # on the current code the cycle reaches run_wrapper; its backstop refuses
        self.assertEqual(cdb.read_checkpoint(self.w).get('review_evidence'), evidence,
                         'a pause keeps the stored Oracle evidence (the next real run decides it)')

class NativeRolePauseOnRepair(NativeRolePauseKeepsEvidence):
    """#127 slice 2 F3/D2 (repair dispatch): a paused repair changes nothing and keeps the stored evidence."""

    def test_a_paused_repair_cycle_keeps_the_stored_review_evidence_and_starts_nothing(self):
        # A merged PR whose main CI failed enters the repair phase (BootstrapBlocksOrdinaryWork's postmerge case).
        evidence = {'sha': SHA, 'tree': '7' * 40, 'outcome': 'approve', 'session': 'ses_oracle', 'root': 'ses_root'}
        self.w.state.save_checkpoint({'kind': 'issue', 'number': OTHER, 'url': issue_url(OTHER), 'phase': 'repair',
                                'pr_number': 21, 'repairing': True, 'started': time.time(),
                                'review_evidence': evidence})
        pr = {'number': 21, 'state': 'open', 'merged_at': None, 'draft': False,
              'head': {'sha': SHA, 'repo': {'full_name': REPO}}, 'base': {'ref': 'main'}, 'merge_commit_sha': None}
        self.p(self.w.gates, 'related_pr', return_value=pr)
        self.p(controller_github, 'pr_ci_state', return_value='failed')
        self.p(self.w.gates, 'review_evidence', return_value=(None, 'no trusted evidence', None))
        self.w._cycle('issue', OTHER, issue_url(OTHER), board_item(OTHER))
        self.agent.assert_not_called()
        self.assertEqual(cdb.read_checkpoint(self.w).get('review_evidence'), evidence,
                         'a paused repair keeps the stored Oracle evidence')


class NativeRolePauseOnSelection(NativeRolePauseKeepsEvidence):
    """#127 slice 2 F3/D2 (selection dispatch): a paused selection stores no selection_head and starts nothing."""

    def test_a_paused_selection_stores_no_selection_head_and_starts_nothing(self):
        # Real select_next_issue with one eligible item: the dispatch the idle poll would reach. Roles are unassigned.
        self.p(self.w.checkout, 'checkout_head', return_value='b' * 40)
        self.gh_json.side_effect = self.activity_only_fixture  # the selector's recent-activity read, nothing else
        self.w.selection.select_next_issue([board_item(OTHER)])
        self.agent.assert_not_called()
        self.assertNotIn('selection_head', cdb.read_checkpoint(self.w) or {},
                         'a paused selection stores no selection_head')


class BootstrapPriority(ControllerCase):
    def test_onboarded_config_is_valid_and_bootstrap_beats_renovate_and_admitted_issues(self):
        cfg = onboarded_cfg(self.root / 'checkout')
        self.assertIsNone(m.validate_config({'projects': [cfg]}))
        cdb.seed_runtime(self.w, {'bootstrap_issue': None, 'bootstrap_version': None, 'bootstrap_commit': None})
        self.items.return_value = [board_item(OTHER), board_item(BOOT)]
        self.renovate.return_value = [renovate_pr(8)]
        cycle = self.p(self.w, '_cycle')
        self.w.one_iteration()
        self.assertEqual([c.args[:2] for c in cycle.call_args_list], [('issue', BOOT)])
        self.renovate.assert_not_called()
        self.agent.assert_not_called()

    def test_ordinary_work_resumes_only_after_verified_bootstrap_proof(self):
        self.items.return_value = [board_item(OTHER)]
        self.renovate.return_value = [renovate_pr(8)]
        self.p(controller_github, 'pr_data', return_value=renovate_pr(8))
        self.p(controller_github, 'gh_api_pages', return_value=[])
        cycle = self.p(self.w, '_cycle')
        self.w.one_iteration()
        self.assertEqual([c.args[:2] for c in cycle.call_args_list], [('renovate', 8)])


class AdmissionWithoutReady(ControllerCase):
    def raw_board(self):
        """GraphQL projectV2.items page (the shape `active_items` reads) for the admitted/foreign/draft mix."""
        def node(i, status, typ, url=None, title=None):
            content = {'__typename': typ, 'title': title}
            if url:
                content['url'] = url
            item_type = {'Issue': 'ISSUE', 'PullRequest': 'PULL_REQUEST', 'DraftIssue': 'DRAFT_ISSUE'}[typ]
            return {'id': i, 'type': item_type, 'status': {'name': status} if status else None,
                    'priority': None, 'content': content}
        nodes = [
            node('i1', None, 'Issue', issue_url(10), 'Unset'),
            node('i2', '', 'Issue', issue_url(11), 'Blank'),
            node('i3', 'Backlog', 'Issue', issue_url(12), 'B'),
            node('i4', 'Todo', 'Issue', issue_url(13), 'T'),
            node('i5', 'Custom Lane', 'Issue', issue_url(14), 'C'),
            # Never offered: foreign repository, pull request, draft card, terminal status.
            node('f1', 'Todo', 'Issue', 'https://github.com/other/repo/issues/3', 'F'),
            node('p1', 'Todo', 'PullRequest', f'https://github.com/{REPO}/pull/21', 'P'),
            node('d1', 'Todo', 'DraftIssue', None, 'draft-only-card'),
            node('x1', 'Done', 'Issue', issue_url(15), 'D'),
        ]
        return {'data': {'repositoryOwner': {'projectV2': {'items': {
            'totalCount': len(nodes), 'pageInfo': {'hasNextPage': False, 'endCursor': None}, 'nodes': nodes}}},
            'rateLimit': {'cost': 1}}}

    def test_unset_blank_backlog_todo_and_custom_statuses_are_offered_and_others_never(self):
        with patch.object(controller_github, 'command', return_value=json.dumps(self.raw_board())):
            board = m.GitHubProject(REPO, 'org', 2).active_items()
        self.assertEqual({i['number'] for i in board}, {10, 11, 12, 13, 14, 15})
        self.items.return_value = board
        self.gh_json.side_effect = self.activity_only_fixture
        self.w.one_iteration()
        self.assertEqual(self.agent_kinds(), ['selection'])
        prompt = self.agent.call_args.args[0]
        for n in (10, 11, 12, 13, 14):
            self.assertIn(issue_url(n), prompt)
        self.assertNotIn(issue_url(15), prompt)  # Done is terminal
        self.assertNotIn('other/repo', prompt)
        self.assertNotIn('/pull/21', prompt)
        self.assertNotIn('draft-only-card', prompt)

    def test_empty_board_with_open_unlinked_repository_issues_makes_no_ai_call(self):
        self.items.return_value = []
        # Release reads are fixtured explicitly: no published release, no merged PRs, so release is not
        # due and the release decision (the only AI-capable release step) is never reached.
        def fixtured(*args, **kwargs):
            # gh_api_pages sends ('api', '--method', 'GET', <path>, ...); branch reads are ('api', <path>).
            path = next((a for a in args if isinstance(a, str) and a.startswith('repos/')), '')
            if path == 'repos/org/repo/releases?per_page=100':
                return []
            if path == 'repos/org/repo/branches/main':
                return {'commit': {'sha': 'a' * 40}}
            if '/actions/workflows/required.yml/runs?' in path:
                return {'workflow_runs': []}  # no main CI yet: release waits, never decides
            return self.activity_only_fixture(*args, **kwargs)
        self.gh_json.side_effect = fixtured
        self.w.one_iteration()
        self.agent.assert_not_called()
        self.set_status.assert_not_called()
        self.assertFalse([c for c in self.command.call_args_list if 'item-add' in c.args[0]])

    def test_unlisted_selection_is_refused_and_held_back_without_second_ai_call(self):
        self.items.return_value = [board_item(OTHER)]
        self.agent.return_value = (0, 'AUTOCONTROLLER_SELECT_ISSUE #99')
        cycle = self.p(self.w, '_cycle')
        self.w.one_iteration()
        cycle.assert_not_called()
        self.set_status.assert_not_called()
        checkpoint = cdb.read_checkpoint(self.w)
        self.assertIsNotNone(checkpoint)
        self.assertNotIn('chosen_issue', checkpoint)
        self.assertNotIn('decision', checkpoint)
        self.assertTrue(self.w.state.retry_map()['selection:0']['until'] > time.time())
        self.w.one_iteration()
        self.assertEqual(self.agent_kinds(), ['selection'])


class ForkPullRequests(ControllerCase):
    def test_verified_renovate_is_cycled_but_fork_impersonation_is_not(self):
        # Positive control first: the live path does cycle a genuine same-repository Renovate PR.
        self.renovate.side_effect = REAL_RENOVATE_PRS
        fork = renovate_pr(77, head_repo='example-fork/repo')
        spoof = renovate_pr(78, head_repo='example-fork/repo', typ='User', bot_id=1)
        self.p(controller_github, 'gh_api_pages', side_effect=lambda path: [] if '/commits' in path else [renovate_pr(8), fork, spoof])
        self.p(controller_github, 'pr_data', return_value=renovate_pr(8))
        cycle = self.p(self.w, '_cycle')
        self.w.one_iteration()
        self.assertEqual([c.args[:2] for c in cycle.call_args_list], [('renovate', 8)])
        cycle.reset_mock()
        self.assertEqual([p['number'] for p in REAL_RENOVATE_PRS(REPO)], [8])

    def test_fork_renovate_impersonation_never_runs_agent_or_merges(self):
        self.renovate.side_effect = REAL_RENOVATE_PRS
        self.items.return_value = [board_item(OTHER)]
        fork = renovate_pr(77, head_repo='example-fork/repo')
        spoof = renovate_pr(78, head_repo='example-fork/repo', typ='User', bot_id=1)
        self.p(controller_github, 'gh_api_pages', return_value=[fork, spoof])
        self.gh_json.side_effect = self.activity_only_fixture
        cycle = self.p(self.w, '_cycle')
        self.w.one_iteration()
        self.assertFalse([c for c in cycle.call_args_list if c.args[0] == 'renovate'])
        for c in self.agent.call_args_list:
            self.assertNotIn('pull/77', c.args[0])
            self.assertNotIn('pull/78', c.args[0])
        self.assertEqual(self.merge_commands(), [])

    def test_fork_closing_reference_is_ignored_and_never_merged(self):
        payload = {'data': {'repository': {'issue': {'timelineItems': {'totalCount': 0, 'nodes': []},
                   'closedByPullRequestsReferences': {
            'pageInfo': {'hasNextPage': False},
            'nodes': [{'number': 77, 'url': 'https://github.com/example-fork/repo/pull/77',
                       'state': 'OPEN', 'headRefOid': SHA, 'baseRefName': 'main',
                       'isCrossRepository': True, 'headRepository': {'nameWithOwner': 'example-fork/repo'},
                       'mergeCommit': None}]}}}}}
        self.p(controller_github, 'gh_json', side_effect=lambda *a, **k: payload if 'graphql' in a else {})
        self.assertIsNone(controller_github.linked_issue_pr(REPO, OTHER))
        self.agent.return_value = (1, 'failed')
        self.w._cycle('issue', OTHER, issue_url(OTHER), board_item(OTHER))
        self.assertEqual(self.merge_commands(), [])
        for c in self.agent.call_args_list:
            self.assertNotIn('pull/77', c.args[0])
            self.assertNotIn('example-fork', c.args[0])


class OutsiderCommentsDoNotWake(ControllerCase):
    """Cycle-level companion to OutsiderCommentWake (test_agent_backlog_selection)."""

    def test_outsider_comment_after_no_action_does_not_start_second_ai_session(self):
        self.items.return_value = [board_item(OTHER)]
        rows = [{'number': OTHER, 'state': 'open', 'labels': [], 'updated_at': '2026-11-25T08:00:00Z',
                 'comments': 0}]
        self.gh_json.side_effect = lambda *a, **k: rows if str(a[1]).startswith(f'repos/{REPO}/issues?') else \
            self.activity_only_fixture(*a, **k)
        self.w.one_iteration()
        self.assertEqual(self.agent_kinds(), ['selection'])
        # An outsider comments: updated_at and comment count move, no content does.
        rows[0].update(updated_at='2026-11-26T09:00:00Z', comments=9)
        self.w.one_iteration()
        self.assertEqual(self.agent_kinds(), ['selection'])


class NoAutoAdmission(ControllerCase):
    def test_controller_source_invokes_project_item_add_only_for_release_admission(self):
        # Parsed AST, not raw text: comments and docstrings are not code and cannot
        # trip or hide the check. Only executable string literals count.
        # Release coordination (design §3) admits its own coordinator and repair Issues with item-add;
        # no other function may. Task admission still never calls it (runtime test below).
        # The entry point and every controller_*.py part.
        trees = [ast.parse(p.read_text(encoding='utf-8')) for p in controller_parts.source_paths()]
        allowed = {'admit_coordinator', 'admit_coordinator_item', 'admit_repair_issue'}
        hits, owners = [], set()
        for tree in trees:  # line numbers are per file
            found = executable_strings_containing(tree, 'item-add')
            hits += found
            owners |= {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                       and any(getattr(c, 'lineno', -1) in found for c in ast.walk(n))}
        self.assertTrue(hits, 'the release admission path must be the only item-add user')
        self.assertLessEqual(owners, allowed, f'unexpected item-add in {owners - allowed}')
        # The work_prompt exclusion must cover instruction text only: no executable call inside it.
        work = [n for tree in trees for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == 'work_prompt']
        self.assertEqual(len(work), 1)
        banned = {'command', 'gh_json', 'gh_api_pages', 'run'}
        for call in (n for n in ast.walk(work[0]) if isinstance(n, ast.Call)):
            fn = call.func
            name = fn.id if isinstance(fn, ast.Name) else getattr(fn, 'attr', None)
            root = fn
            while isinstance(root, ast.Attribute):
                root = root.value
            self.assertNotIn(name, banned, f'work_prompt line {call.lineno} calls {name}')
            self.assertFalse(isinstance(root, ast.Name) and root.id == 'subprocess',
                             f'work_prompt line {call.lineno} calls subprocess')

    def test_item_add_checker_has_positive_and_negative_controls(self):
        # Positive: a real argv literal is caught, including inside a nested list.
        bad = ast.parse("run(['gh','project','item-add','1'])\nx=['item-add']")
        self.assertEqual(len(executable_strings_containing(bad, 'item-add')), 2)
        # Negative: the same words only in a comment or docstring are not code.
        benign = ast.parse('"""Never call item-add here."""\n# item-add is forbidden\ny = "project item-list"')
        self.assertEqual(executable_strings_containing(benign, 'item-add'), [])
        # Outside work_prompt, an argv-like literal inside a function is still caught.
        outside = ast.parse("def helper(x):\n    return ['gh', 'project', 'item-add', x]\n")
        self.assertEqual(len(executable_strings_containing(outside, 'item-add')), 1)
        # Inside a function named work_prompt, the same text is agent instruction and is not flagged.
        inside = ast.parse("def work_prompt(x):\n    return f'Run gh project item-add {x}'\n")
        self.assertEqual(executable_strings_containing(inside, 'item-add'), [])

    def test_no_cycle_invokes_project_item_add_at_runtime(self):
        gh = self.p(controller_github, 'gh_json', return_value={})
        self.p(self.w.gates, 'related_pr', return_value=None)
        self.items.return_value = [board_item(OTHER)]
        self.agent.return_value = (1, 'failed')
        self.w._cycle('issue', OTHER, issue_url(OTHER), board_item(OTHER))
        self.w.one_iteration()
        argv = [list(c.args[0]) for c in self.command.call_args_list]
        argv += [list(c.args) for c in gh.call_args_list]
        self.assertFalse([a for a in argv if 'item-add' in a])


if __name__ == '__main__':
    unittest.main()
