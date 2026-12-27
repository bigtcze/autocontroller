"""Project item reads without a total ceiling: filtered scheduler listing, exact lookup, fail-closed paging.

The GraphQL answers come from a small in-file fake installed at `gh_call`, so no real GitHub or gh runs.
"""
import copy
import importlib.util
import json
import re
import threading
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import controller_db as cdb

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('pagination_controller', str(ROOT / 'autonomy-controller.py'))
m = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)
import controller_github  # noqa: E402
import controller_worker  # noqa: E402

OWNER, NUMBER, REPO = 'org', 2, 'org/repo'
PAGE = 100
# Live GitHub: `projectV2` exists only under `... on ProjectV2Owner`, never directly on RepositoryOwner.
OWNER_PROJECT_FIELD = re.compile(r'\.\.\.\s*on\s+ProjectV2Owner\s*\{\s*projectV2\(')


def issue_url(n):
    return f'https://github.com/{REPO}/issues/{n}'


def node(n, status, *, typename='Issue', repo=REPO):
    url = f'https://github.com/{repo}/issues/{n}' if typename == 'Issue' else None
    item_type = {'Issue': 'ISSUE', 'PullRequest': 'PULL_REQUEST', 'DraftIssue': 'DRAFT_ISSUE'}[typename]
    return {'id': f'PVTI_{n}', 'type': item_type, 'status': {'name': status} if status else None, 'priority': None,
            'content': {'__typename': typename, 'number': n, 'title': f'Task {n}', 'url': url, 'body': ''}}


def board(done=2500):
    """2,500 Done items plus active work: blank status, custom status, a reopened Issue still in Todo."""
    nodes = [node(i, 'Done') for i in range(1, done + 1)]
    nodes += [node(9001, ''), node(9002, 'Custom Lane'), node(9003, 'Todo'),
              node(9004, 'Done', typename='DraftIssue')]
    return nodes


def busy_board(done=2500):
    """Same Done history, but 250 active items so the filtered read itself spans three pages."""
    active = [node(10000 + i, ('', 'Custom Lane', 'Todo')[i % 3]) for i in range(250)]
    return [node(i, 'Done') for i in range(1, done + 1)] + active


class FakeGraphQL:
    """`gh_call` double for the two Project reads. Honours first:100, `after` offsets, the `-status:` filter."""

    def __init__(self, nodes, *, reject_filter=False, mutate=None, fail_on=None, issue_nodes=None):
        self.nodes, self.reject_filter, self.mutate, self.fail_on = nodes, reject_filter, mutate, fail_on
        self.issue_nodes = issue_nodes
        self.calls = []
        self.pages = 0

    @staticmethod
    def arg(argv, name):
        for i, token in enumerate(argv[:-1]):
            if token in ('-f', '-F') and argv[i + 1].startswith(name + '='):
                return argv[i + 1].split('=', 1)[1]
        return None

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        query = self.arg(argv, 'query') or ''
        if 'projectV2(' in query:
            return self.project_page(argv)
        if 'projectItems(' in query:
            if self.issue_nodes is None:
                # Live GitHub returns NOT_FOUND on repository.issue for an unknown Issue.
                return 1, json.dumps(unknown_issue_payload()), 'gh: Could not resolve to an Issue.\n'
            start = int(self.arg(argv, 'after') or 0)
            has_next = start + PAGE < len(self.issue_nodes)
            conn = {'totalCount': len(self.issue_nodes), 'pageInfo': {'hasNextPage': has_next,
                     'endCursor': str(start + PAGE) if has_next else None}, 'nodes': self.issue_nodes[start:start + PAGE]}
            return 0, json.dumps({'data': {'repository': {'issue': {'projectItems': conn}}}}), ''
        raise AssertionError('unexpected gh call: ' + ' '.join(argv[:4]))

    def project_page(self, argv):
        if not OWNER_PROJECT_FIELD.search(self.arg(argv, 'query')):
            return 0, json.dumps({'data': None, 'errors': [{'type': 'undefinedField', 'message':
                                  "Field 'projectV2' doesn't exist on type 'RepositoryOwner'"}]}), ''
        q = self.arg(argv, 'q')
        if self.reject_filter and re.search(r'\bitems\s*\([^)]*\bquery\s*:', self.arg(argv, 'query')):
            return 1, json.dumps({'data': None, 'errors': [{'type': 'argumentNotAccepted',
                                  'message': "Field 'items' doesn't accept argument 'query'"}]}), 'gh: GraphQL error'
        rows = self.nodes
        if q:
            if not q.startswith('-status:'):
                raise AssertionError('only the -status: form is modelled')
            excluded = {s.lower() for s in q[len('-status:'):].split(',')}
            rows = [r for r in rows if (r['status'] or {}).get('name', '').lower() not in excluded]
        after = self.arg(argv, 'after') or ''
        start = int(after) if after.isdigit() else 0  # an unknown cursor restarts the fake, like a repeated page
        has_next = start + PAGE < len(rows)
        conn = {'totalCount': len(rows), 'pageInfo': {'hasNextPage': has_next,
                                                       'endCursor': str(start + PAGE) if has_next else None},
                'nodes': rows[start:start + PAGE]}
        self.pages += 1
        payload = {'data': {'repositoryOwner': {'projectV2': {'items': conn}}}, 'rateLimit': {'cost': 1}}
        if self.mutate:
            payload = self.mutate(self.pages, payload)
        return 0, json.dumps(payload), ''


def unknown_issue_payload():
    return {'data': {'repository': {'issue': None}},
            'errors': [{'type': 'NOT_FOUND', 'path': ['repository', 'issue'],
                        'message': 'Could not resolve to an Issue with the number of 1.'}]}


def _failing_call(text: str):
    """A gh_call double that fails with `text` on stderr (the closure binds `text` at creation, not per loop)."""
    def call(argv, **kwargs):
        return 1, '', text + '\n'
    return call


def isolate_shared_budget(test):
    """Throttles set cooldowns on the process-wide budget; restore it so no other test sees them."""
    budget = m.github_api.API
    with budget._cv:
        saved = (copy.deepcopy(budget.obs), copy.deepcopy(budget.cooldowns),
                 copy.deepcopy(budget.failures), copy.deepcopy(budget.counters))

    def restore():
        with budget._cv:
            budget.obs, budget.cooldowns, budget.failures, budget.counters = saved
    test.addCleanup(restore)


class ProjectReads(unittest.TestCase):
    def setUp(self):
        self.saved = m.GitHubProject.filter_supported
        m.GitHubProject.filter_supported = None
        self.addCleanup(setattr, m.GitHubProject, 'filter_supported', self.saved)
        isolate_shared_budget(self)
        self.project = m.GitHubProject(REPO, OWNER, NUMBER)

    def run_with(self, fake):
        with patch.object(controller_github, 'gh_call', side_effect=fake):
            return self.project

    def test_active_listing_is_one_filtered_call_on_a_2500_done_board(self):
        fake = FakeGraphQL(board())
        with patch.object(controller_github, 'gh_call', side_effect=fake):
            active = self.project.active_items()
        # Only blank, custom and Todo items come back; the server filter kept 2,500 Done items out of the pages.
        self.assertEqual({i['number'] for i in active}, {9001, 9002, 9003})
        self.assertEqual({i['status'] for i in active}, {'Backlog', 'Custom Lane', 'Todo'})
        self.assertEqual(len(fake.calls), 1, 'idle board read must be one filtered GraphQL call')
        self.assertIn('-status:', ' '.join(fake.calls[0]))

    def test_all_items_pages_through_every_item_without_a_ceiling(self):
        fake = FakeGraphQL(board())
        with patch.object(controller_github, 'gh_call', side_effect=fake):
            raw = self.project.all_items()
        self.assertEqual(len(raw), 2504)
        self.assertEqual(fake.pages, 26)  # 2,504 items, first:100 per request

    def test_exact_lookup_finds_a_done_item_and_reports_absence(self):
        with patch.object(controller_github, 'gh_call', return_value=(0, json.dumps({'data': {'repository': {'issue': {'projectItems': {
                'totalCount': 1, 'pageInfo': {'hasNextPage': False, 'endCursor': None},
                'nodes': [dict(node(7, 'Done'), project={'number': NUMBER,
                          'owner': {'__typename': 'Organization', 'login': 'ORG'}})]}}}}}), '')):
            item = self.project.item(7)
        self.assertEqual(item['status'], 'Done')
        self.assertEqual(item['number'], 7)

    def test_rejected_filter_falls_back_once_then_reads_all_items_locally(self):
        fake = FakeGraphQL(board(done=250), reject_filter=True)
        with patch.object(controller_github, 'gh_call', side_effect=fake):
            first = self.project.active_items()
            second = self.project.active_items()
        self.assertEqual({i['number'] for i in first}, {9001, 9002, 9003})
        self.assertEqual(first, second)
        self.assertIs(m.GitHubProject.filter_supported, False)
        filtered = [c for c in fake.calls if '-status:' in ' '.join(c)]
        self.assertEqual(len(filtered), 1, 'the filter is tried once per process, not on every pass')

    def test_unfiltered_listing_and_fallback_omit_schema_argument_even_without_variable(self):
        fake = FakeGraphQL(board(done=1), reject_filter=True)
        with patch.object(controller_github, 'gh_call', side_effect=fake):
            self.project.all_items()  # onboarding uses this path
            self.project.active_items()  # rejected filtered query then complete unfiltered listing
        queries = [fake.arg(call, 'query') for call in fake.calls]
        self.assertNotRegex(queries[0], r'\bitems\s*\([^)]*\bquery\s*:')
        self.assertRegex(queries[1], r'\bitems\s*\([^)]*\bquery\s*:')
        self.assertNotRegex(queries[2], r'\bitems\s*\([^)]*\bquery\s*:')
        # The host rejects the argument's presence even when no q value is supplied.
        self.assertEqual(fake.project_page(['gh', 'api', 'graphql', '-f',
                         'query=' + controller_github.FILTERED_PROJECT_ITEMS_QUERY])[0], 1)

    def test_only_verified_schema_rejection_permits_fallback(self):
        cases = [
            {'type': 'FORBIDDEN', 'message': "Field 'items' doesn't accept argument 'query'"},
            {'type': 'argumentNotAccepted', 'message': "Field 'other' doesn't accept argument 'query'"},
            {'message': "Field 'items' failed to process argument 'query'"},
            {'message': "Field 'items' doesn't accept argument 'query' plus private details"},
        ]
        for error in cases:
            with self.subTest(error=error):
                m.GitHubProject.filter_supported = None
                body = json.dumps({'data': None, 'errors': [error]})
                with patch.object(controller_github, 'gh_call', return_value=(1, body, 'failure')) as call:
                    with self.assertRaises(m.ControllerError):
                        self.project.active_items()
                self.assertEqual(call.call_count, 1)
                self.assertIsNot(m.GitHubProject.filter_supported, False)
        m.GitHubProject.filter_supported = None
        mixed = {'data': None, 'errors': [
            {'type': 'argumentNotAccepted', 'message': "Field 'items' doesn't accept argument 'query'"},
            {'type': 'FORBIDDEN', 'message': 'denied'}]}
        with patch.object(controller_github, 'gh_call', return_value=(1, json.dumps(mixed), 'failure')) as call:
            with self.assertRaises(m.ControllerError):
                self.project.active_items()
        self.assertEqual(call.call_count, 1)
        self.assertIsNot(m.GitHubProject.filter_supported, False)

    def test_graphql_response_and_command_errors_are_not_in_diagnostics(self):
        secret = 'UNTRUSTED_SECRET_BODY'
        cases = [(0, json.dumps({'data': None, 'errors': [{'message': secret}]}), ''),
                 (1, json.dumps({'data': None, 'errors': [{'message': secret}]}), secret),
                 (1, secret, secret), (0, secret, '')]
        for rc, out, stderr in cases:
            with self.subTest(rc=rc, out=out), patch.object(controller_github, 'gh_call', return_value=(rc, out, stderr)):
                with self.assertRaises(m.ControllerError) as caught:
                    self.project.all_items()
                self.assertNotIn(secret, str(caught.exception))
                self.assertIsNone(caught.exception.__cause__)

    def test_error_that_only_mentions_filter_or_argument_fails_closed(self):
        for text in ('GraphQL: Something about the filter failed', 'GraphQL: invalid argument to the resolver'):
            with self.subTest(text=text):
                with patch.object(controller_github, 'gh_call', side_effect=_failing_call(text)):
                    with self.assertRaises(m.ControllerError) as caught:
                        self.project.active_items()
                self.assertNotIsInstance(caught.exception, controller_github._FilterRejected)
                self.assertIsNot(m.GitHubProject.filter_supported, False)

    def test_graphql_argv_uses_typed_flag_only_for_integers(self):
        with patch.object(controller_github, 'command', return_value=json.dumps({'data': {'repositoryOwner': {'projectV2': {'items': {
                'totalCount': 0, 'pageInfo': {'hasNextPage': False, 'endCursor': None}, 'nodes': []}}}}})) as command:
            self.project._graphql(controller_github.PROJECT_ITEMS_QUERY,
                                  {'owner': '2024', 'number': 2, 'after': None, 'q': 'true'})
        argv = command.call_args[0][0]
        # Strings always use -f (a numeric-looking owner or a `true` filter must stay strings); only ints use -F.
        self.assertEqual(argv[argv.index('owner=2024') - 1], '-f')
        self.assertEqual(argv[argv.index('q=true') - 1], '-f')
        self.assertEqual(argv[argv.index('number=2') - 1], '-F')
        self.assertNotIn('after=None', argv)

    def test_typed_graphql_throttle_uses_the_central_budget_path(self):
        # Budget probes once after an unheadered throttle; the first subprocess call is the GraphQL response.
        body = json.dumps({'errors': [{'type': 'RATE_LIMITED', 'message': 'API rate limit exceeded'}], 'data': None})
        budget = m.github_api.Budget()
        budget.configure(None, stop=threading.Event())  # memory-only: this test never persists the budget
        with patch.object(m.github_api, 'API', budget), \
             patch.object(budget, '_exec', side_effect=[(0, body, ''), (0, '{}', '')]) as execute:
            with self.assertRaises(m.GitHubRateLimited):
                self.project._graphql(controller_github.ISSUE_PROJECT_ITEMS_QUERY,
                                      {'owner': 'org', 'name': 'repo', 'number': 7})
        self.assertEqual(execute.call_count, 2)
        self.assertEqual(execute.call_args_list[0].args[0][2], 'graphql')
        self.assertIn('secondary', budget.cooldowns)

    def test_budget_rate_limit_from_gh_call_stays_a_rate_limit(self):
        with patch.object(controller_github, 'gh_call', side_effect=m.GitHubRateLimited('graphql', 1_900_000_000.0, 'primary')):
            with self.assertRaises(m.GitHubRateLimited):
                self.project.item(3)


def _conn(pl):
    return pl['data']['repositoryOwner']['projectV2']['items']


def truncated_last_page(page, payload):
    conn = payload['data']['repositoryOwner']['projectV2']['items']
    if not conn['pageInfo']['hasNextPage']:
        conn['totalCount'] = len(conn['nodes']) + 1  # GitHub says one more item than we received
    return payload


def changed_total_matching_cumulative(page, payload):
    conn = _conn(payload)
    if page == 2:
        conn['nodes'] = [node(i, 'Done') for i in range(101, 200)]
        conn['totalCount'] = 199  # changed total equals the cumulative node count
        conn['pageInfo']['hasNextPage'] = False
        conn['pageInfo']['endCursor'] = None
    return payload


DEFECTS = {
    'missing pageInfo': lambda p, pl: pl['data']['repositoryOwner']['projectV2']['items'].pop('pageInfo') and pl,
    'hasNextPage without endCursor': lambda p, pl: _set(pl, 'endCursor', None) if p == 1 else pl,
    'repeated cursor': lambda p, pl: _set(pl, 'endCursor', 'SAME') if p <= 2 else pl,
    'repeated node ID with distinct cursor': lambda p, pl: _duplicate_node_id(pl) if p in (1, 2) else pl,
    'malformed node': lambda p, pl: _node_set(pl, 0, 'not-an-object'),
    'content type mismatch': lambda p, pl: pl['data']['repositoryOwner']['projectV2']['items']['nodes'][0].update(type='PULL_REQUEST') or pl,
    'unreadable Issue content': lambda p, pl: pl['data']['repositoryOwner']['projectV2']['items']['nodes'][0].update(content=None) or pl,
    'node without id': lambda p, pl: _node_del(pl, 0, 'id'),
    'more nodes than totalCount': lambda p, pl: _put(pl, 'totalCount', 1) if p == 1 else pl,
    'count mismatch at the end': truncated_last_page,
    'totalCount drifts during pagination': changed_total_matching_cumulative,
    'missing project': lambda p, pl: {'data': {'repositoryOwner': {'projectV2': None}}, 'rateLimit': {'cost': 1}},
    'partial data with errors': lambda p, pl: dict(pl, errors=[{'message': 'Something failed on one field'}]),
    'Issue missing URL': lambda p, pl: _node_content_set(pl, 0, 'url', None),
    'malformed non-null content': lambda p, pl: _node_set(pl, 0, {'id': 'PVTI_bad', 'type': 'ISSUE', 'status': None,
        'priority': None, 'content': {'title': 'no typename', 'url': 'https://github.com/org/repo/issues/1'}}),
    'empty non-null content': lambda p, pl: _node_set(pl, 0, {'id': 'PVTI_bad', 'type': 'ISSUE', 'status': None,
        'priority': None, 'content': {}}),
}


def _set(pl, key, value):
    _conn(pl)['pageInfo'][key] = value
    return pl


def _put(pl, key, value):
    _conn(pl)[key] = value
    return pl


def _node_set(pl, index, value):
    _conn(pl)['nodes'][index] = value
    return pl


def _node_del(pl, index, key):
    del _conn(pl)['nodes'][index][key]
    return pl


def _node_content_set(pl, index, key, value):
    _conn(pl)['nodes'][index]['content'][key] = value
    return pl


def _duplicate_node_id(pl):
    _conn(pl)['nodes'][0]['id'] = 'PVTI_1'  # same ID as the first page, but a different next-page cursor
    return pl


class FailClosedPaging(unittest.TestCase):
    def setUp(self):
        self.saved = m.GitHubProject.filter_supported
        m.GitHubProject.filter_supported = None
        self.addCleanup(setattr, m.GitHubProject, 'filter_supported', self.saved)

    def test_each_defect_raises_controller_error_for_every_read(self):
        for name, mutate in DEFECTS.items():
            for reader in ('active_items', 'all_items'):
                with self.subTest(defect=name, read=reader):
                    fake = FakeGraphQL(busy_board(done=250), mutate=mutate)
                    with patch.object(controller_github, 'gh_call', side_effect=fake):
                        with self.assertRaises(m.ControllerError):
                            getattr(m.GitHubProject(REPO, OWNER, NUMBER), reader)()


class EmptyPageFailsClosed(unittest.TestCase):
    def setUp(self):
        self.saved = m.GitHubProject.filter_supported
        m.GitHubProject.filter_supported = None
        self.addCleanup(setattr, m.GitHubProject, 'filter_supported', self.saved)

    def test_empty_page_that_claims_more_items_raises_instead_of_looping(self):
        calls = []

        def empty_then_more(argv, **kwargs):
            calls.append(argv)
            if len(calls) > 3:
                raise AssertionError('pagination kept asking after an empty page')
            payload = {'data': {'repositoryOwner': {'projectV2': {'items': {
                'totalCount': 500, 'pageInfo': {'hasNextPage': True, 'endCursor': 'NEXT'}, 'nodes': []}}}}}
            return 0, json.dumps(payload), ''

        with patch.object(controller_github, 'gh_call', side_effect=empty_then_more):
            with self.assertRaises(m.ControllerError):
                m.GitHubProject(REPO, OWNER, NUMBER).all_items()
        self.assertEqual(len(calls), 1)


class ExactLookup(unittest.TestCase):
    """`item()` parses one Issue's `projectItems` directly (no test fixture stands in for it)."""

    def setUp(self):
        self.project = m.GitHubProject(REPO, OWNER, NUMBER)

    @staticmethod
    def connection(nodes, *, has_next=False, total=None):
        return {'data': {'repository': {'issue': {'projectItems': {
            'totalCount': len(nodes) if total is None else total,
            'pageInfo': {'hasNextPage': has_next, 'endCursor': 'C' if has_next else None}, 'nodes': nodes}}}}}

    @staticmethod
    def on_project(n, status, *, number=NUMBER, owner='ORG', owner_type='Organization'):
        return dict(node(n, status), project={'number': number, 'owner': {'__typename': owner_type, 'login': owner}})

    def read(self, payload, number=7):
        with patch.object(controller_github, 'gh_call', return_value=(0, json.dumps(payload), '')):
            return self.project.item(number)

    def test_done_item_is_returned_with_its_status(self):
        item = self.read(self.connection([self.on_project(7, 'Done')]))
        self.assertEqual((item['number'], item['status']), (7, 'Done'))

    def test_several_items_for_this_project_raise(self):
        with self.assertRaises(m.ControllerError):
            self.read(self.connection([self.on_project(7, 'Done'),
                                       dict(self.on_project(7, 'Todo'), id='PVTI_duplicate_membership')]))

    def test_items_of_another_owner_or_project_number_are_ignored(self):
        other_project = self.on_project(7, 'Todo', number=NUMBER + 1)
        other_owner = dict(self.on_project(7, 'Todo', owner='someone-else'), id='PVTI_other_owner')
        self.assertIsNone(self.read(self.connection([other_project, other_owner])))

    def test_owner_login_matches_case_insensitively(self):
        item = self.read(self.connection([self.on_project(7, 'Done', owner='ORG')]))
        self.assertEqual(item['status'], 'Done')
        item = self.read(self.connection([self.on_project(7, 'Done', owner='org')]))
        self.assertEqual(item['status'], 'Done')

    def test_unknown_issue_not_found_means_no_item(self):
        # GitHub answers a deleted or transferred Issue with NOT_FOUND on repository.issue; gh exits 1 with that JSON.
        payload = {'data': {'repository': {'issue': None}}, 'errors': [{
            'type': 'NOT_FOUND', 'path': ['repository', 'issue'], 'message': 'Could not resolve to an Issue'}]}
        with patch.object(controller_github, 'gh_call', return_value=(1, json.dumps(payload), 'gh: Could not resolve\n')):
            self.assertIsNone(self.project.item(7))

    def test_null_issue_without_not_found_error_fails_closed(self):
        # A bare null Issue is not GitHub's unknown-Issue answer: it is malformed and must not read as absent.
        with self.assertRaises(m.ControllerError):
            self.read({'data': {'repository': {'issue': None}}})

    def test_other_error_on_the_issue_fails_closed_even_with_a_null_issue(self):
        for errors in ([{'type': 'FORBIDDEN', 'path': ['repository', 'issue'], 'message': 'no access'}],
                       [{'type': 'NOT_FOUND', 'path': ['repository'], 'message': 'Could not resolve'}],
                       [{'type': 'NOT_FOUND', 'path': ['repository', 'issue'], 'message': 'x'},
                        {'type': 'FORBIDDEN', 'path': ['rateLimit'], 'message': 'y'}]):
            with self.subTest(errors=errors):
                payload = {'data': {'repository': {'issue': None}}, 'errors': errors}
                with patch.object(controller_github, 'gh_call', return_value=(1, json.dumps(payload), 'gh: failed\n')):
                    with self.assertRaises(m.ControllerError) as caught:
                        self.project.item(7)
                self.assertNotIsInstance(caught.exception, m.GitHubRateLimited)

    def test_missing_repository_fails_closed(self):
        payload = {'data': None, 'errors': [{'type': 'NOT_FOUND', 'path': ['repository', 'issue'], 'message': 'x'}]}
        with patch.object(controller_github, 'gh_call', return_value=(1, json.dumps(payload), 'gh: failed\n')):
            with self.assertRaises(m.ControllerError):
                self.project.item(7)

    def test_missing_issue_key_is_malformed_not_absent(self):
        with self.assertRaises(m.ControllerError):
            self.read({'data': {'repository': {}}})

    def test_exact_lookup_reads_all_pages_before_deciding(self):
        others = [dict(self.on_project(7, 'Done', number=i + 10), id=f'other_{i}') for i in range(100)]
        fake = FakeGraphQL([], issue_nodes=others + [self.on_project(7, 'Done')])
        with patch.object(controller_github, 'gh_call', side_effect=fake):
            self.assertEqual(self.project.item(7)['status'], 'Done')
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(fake.arg(fake.calls[1], 'after'), '100')

    def test_duplicate_matches_on_separate_pages_fail_closed(self):
        others = [dict(self.on_project(7, 'Done', number=i + 10), id=f'other_{i}') for i in range(99)]
        second = dict(self.on_project(7, 'Done'), id='second_match')
        fake = FakeGraphQL([], issue_nodes=[self.on_project(7, 'Done')] + others + [second])
        with patch.object(controller_github, 'gh_call', side_effect=fake), self.assertRaises(m.ControllerError):
            self.project.item(7)
        self.assertEqual(len(fake.calls), 2)

    def test_later_unknown_issue_page_does_not_erase_seen_membership(self):
        first = self.on_project(7, 'Done')
        calls = []

        def later_not_found(argv, **kwargs):
            calls.append(argv)
            if len(calls) == 1:
                connection = self.connection([first])['data']['repository']['issue']['projectItems']
                connection.update(totalCount=101, pageInfo={'hasNextPage': True, 'endCursor': 'next'})
                return 0, json.dumps({'data': {'repository': {'issue': {'projectItems': connection}}}}), ''
            payload = {'data': {'repository': {'issue': None}}, 'errors': [{'type': 'NOT_FOUND',
                       'path': ['repository', 'issue'], 'message': 'Could not resolve to an Issue'}]}
            return 1, json.dumps(payload), 'gh: Could not resolve to an Issue.\n'

        with patch.object(controller_github, 'gh_call', side_effect=later_not_found):
            with self.assertRaisesRegex(m.ControllerError, 'unavailable during Project item pagination'):
                self.project.item(7)
        self.assertEqual(len(calls), 2)

    def test_malformed_project_identity_is_not_absence(self):
        for project in ({}, {'number': NUMBER}, {'number': True, 'owner': {'login': OWNER}},
                        {'number': '2', 'owner': {'__typename': 'Organization', 'login': OWNER}},
                        {'number': NUMBER, 'owner': {'__typename': 'Organization', 'login': ''}},
                        {'number': NUMBER, 'owner': {'__typename': 'Other', 'login': OWNER}}):
            with self.subTest(project=project), self.assertRaises(m.ControllerError):
                self.read(self.connection([dict(node(7, 'Done'), project=project)]))

    def test_malformed_matching_issue_is_not_absence(self):
        base = self.on_project(7, 'Done')
        for content in (None, {}, {'__typename': 'DraftIssue'},
                        {'__typename': 'Issue', 'url': issue_url(8), 'title': 'x', 'body': ''},
                        {'__typename': 'Issue', 'url': 'invalid', 'title': 'x', 'body': ''},
                        {'__typename': 'Issue', 'url': issue_url(7), 'title': [], 'body': ''}):
            with self.subTest(content=content), self.assertRaises(m.ControllerError):
                self.read(self.connection([dict(base, content=content)]))


class WorkerNeitherStartsNorReleases(unittest.TestCase):
    """A broken board read stops the pass before any work starts or any release step runs."""

    def setUp(self):
        self.saved = m.GitHubProject.filter_supported
        m.GitHubProject.filter_supported = None
        self.addCleanup(setattr, m.GitHubProject, 'filter_supported', self.saved)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.worker = controller_worker.ProjectWorker({'name': 'demo', 'repo': REPO, 'directory': '/home/example/repositories/repo',
                                       'project_owner': OWNER, 'project_number': NUMBER, 'release': {'enabled': True}},
                                      {'state_dir': temp.name, 'poll_seconds': 300,
                                       'wrapper': '/tmp/guard', 'opencode': '/tmp/opencode'},
                                      threading.Event(), threading.Lock())
        cdb.register_project(temp.name, 'demo', REPO, '/home/example/repositories/repo')
        self.addCleanup(lambda: self.worker.state._db and self.worker.state._db.close())
        for owner, name in ((self.worker.execution, 'ensure_unsafe_group_gone'), (self.worker.checkout, 'checkout_neutral'),
                            (self.worker, 'bootstrap_gate'), (self.worker.workflow, 'reconcile_legacy_workflow_issues')):
            p = patch.object(owner, name, return_value=(True if name == 'checkout_neutral' else False))
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(self.worker.state, 'quota_blocked', return_value=False)
        p.start()
        self.addCleanup(p.stop)

    def test_defective_board_starts_no_work_and_releases_nothing(self):
        for name, mutate in DEFECTS.items():
            with self.subTest(defect=name):
                fake = FakeGraphQL(busy_board(done=250), mutate=mutate)
                with patch.object(controller_github, 'gh_call', side_effect=fake), \
                     patch.object(controller_github, 'renovate_prs', return_value=[]), \
                     patch.object(self.worker, '_cycle') as cycle, \
                     patch.object(self.worker.release, 'release_step') as release, \
                     patch.object(self.worker.selection, 'select_next_issue') as select:
                    with self.assertRaises(m.ControllerError):
                        self.worker.one_iteration()
                cycle.assert_not_called()
                release.assert_not_called()
                select.assert_not_called()

    def test_known_renovate_reconciles_without_listing_unreadable_board(self):
        pr = {'number': 77, 'html_url': 'https://github.com/org/repo/pull/77'}
        with patch.object(m.GitHubProject, 'active_items', side_effect=AssertionError('board read before known Renovate')), \
             patch.object(controller_github, 'renovate_prs', return_value=[pr]), \
             patch.object(controller_github, 'pr_data', return_value={**pr, 'state': 'open'}), \
             patch.object(self.worker, '_cycle') as cycle:
            self.worker.one_iteration()
        cycle.assert_called_once_with('renovate', 77, pr['html_url'], None)

    def test_idle_inventory_then_complete_board_precedes_release_and_selection(self):
        order = []
        real_active = m.GitHubProject.active_items

        def renovate(repo):
            order.append('renovate')
            return []

        def active(project):
            order.append('board')
            return real_active(project)

        with patch.object(controller_github, 'gh_call', side_effect=FakeGraphQL(board())), \
             patch.object(controller_github, 'renovate_prs', side_effect=renovate), \
             patch.object(m.GitHubProject, 'active_items', autospec=True, side_effect=active), \
             patch.object(self.worker.release, 'release_step', side_effect=lambda *a, **k: order.append('release')), \
             patch.object(self.worker.selection, 'select_next_issue', side_effect=lambda *a, **k: order.append('select')):
            self.worker.one_iteration()
        self.assertLess(order.index('renovate'), order.index('board'))
        self.assertLess(order.index('board'), min(order.index(x) for x in ('release', 'select') if x in order))


class OldQueryIsRejected(unittest.TestCase):
    def test_the_owner_wrapper_is_required_by_every_fake(self):
        broken = ("query($owner:String!){repositoryOwner(login:$owner){projectV2(number:1){items{totalCount}}}}")
        self.assertIsNone(OWNER_PROJECT_FIELD.search(broken))
        self.assertIsNotNone(OWNER_PROJECT_FIELD.search(controller_github.PROJECT_ITEMS_QUERY))


if __name__ == '__main__':
    unittest.main()
