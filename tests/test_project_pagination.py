"""Project item reads without a total ceiling: filtered scheduler listing, exact lookup, fail-closed paging.

The GraphQL answers come from a small in-file fake installed at `gh_call`, so no real GitHub or gh runs.
"""
import copy
import importlib.util
import json
import re
import threading
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('pagination_controller', str(ROOT / 'autonomy-controller.py'))
m = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)

OWNER, NUMBER, REPO = 'org', 2, 'org/repo'
PAGE = 100
# Live GitHub: `projectV2` exists only under `... on ProjectV2Owner`, never directly on RepositoryOwner.
OWNER_PROJECT_FIELD = re.compile(r'\.\.\.\s*on\s+ProjectV2Owner\s*\{\s*projectV2\(')


def issue_url(n):
    return f'https://github.com/{REPO}/issues/{n}'


def node(n, status, *, typename='Issue', repo=REPO):
    url = f'https://github.com/{repo}/issues/{n}' if typename == 'Issue' else None
    return {'id': f'PVTI_{n}', 'status': {'name': status} if status else None, 'priority': None,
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

    def __init__(self, nodes, *, reject_filter=False, mutate=None, fail_on=None):
        self.nodes, self.reject_filter, self.mutate, self.fail_on = nodes, reject_filter, mutate, fail_on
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
            # Live GitHub: an unknown Issue is NOT_FOUND on repository.issue; gh exits 1 and prints that JSON.
            return 1, json.dumps(unknown_issue_payload()), 'gh: Could not resolve to an Issue with the number of 1.\n'
        raise AssertionError('unexpected gh call: ' + ' '.join(argv[:4]))

    def project_page(self, argv):
        if not OWNER_PROJECT_FIELD.search(self.arg(argv, 'query')):
            return 0, json.dumps({'data': None, 'errors': [{'type': 'undefinedField', 'message':
                                  "Field 'projectV2' doesn't exist on type 'RepositoryOwner'"}]}), ''
        q = self.arg(argv, 'q')
        if q and self.reject_filter:
            return 1, '', json.dumps({'errors': [{'type': 'argumentNotAccepted',
                                                  'message': "Field 'items' doesn't accept argument 'query'"}]}) + '\n'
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
        with patch.object(m, 'gh_call', side_effect=fake):
            return self.project

    def test_active_listing_is_one_filtered_call_on_a_2500_done_board(self):
        fake = FakeGraphQL(board())
        with patch.object(m, 'gh_call', side_effect=fake):
            active = self.project.active_items()
        # Only blank, custom and Todo items come back; the server filter kept 2,500 Done items out of the pages.
        self.assertEqual({i['number'] for i in active}, {9001, 9002, 9003})
        self.assertEqual({i['status'] for i in active}, {'Backlog', 'Custom Lane', 'Todo'})
        self.assertEqual(len(fake.calls), 1, 'idle board read must be one filtered GraphQL call')
        self.assertIn('-status:', ' '.join(fake.calls[0]))

    def test_all_items_pages_through_every_item_without_a_ceiling(self):
        fake = FakeGraphQL(board())
        with patch.object(m, 'gh_call', side_effect=fake):
            raw = self.project.all_items()
        self.assertEqual(len(raw), 2504)
        self.assertEqual(fake.pages, 26)  # 2,504 items, first:100 per request

    def test_exact_lookup_finds_a_done_item_and_reports_absence(self):
        with patch.object(m, 'gh_call', return_value=(0, json.dumps({'data': {'repository': {'issue': {'projectItems': {
                'totalCount': 1, 'pageInfo': {'hasNextPage': False, 'endCursor': None},
                'nodes': [dict(node(7, 'Done'), project={'number': NUMBER, 'owner': {'login': 'ORG'}})]}}}}}), '')):
            item = self.project.item(7)
        self.assertEqual(item['status'], 'Done')
        self.assertEqual(item['number'], 7)

    def test_rejected_filter_falls_back_once_then_reads_all_items_locally(self):
        fake = FakeGraphQL(board(done=250), reject_filter=True)
        with patch.object(m, 'gh_call', side_effect=fake):
            first = self.project.active_items()
            second = self.project.active_items()
        self.assertEqual({i['number'] for i in first}, {9001, 9002, 9003})
        self.assertEqual(first, second)
        self.assertIs(m.GitHubProject.filter_supported, False)
        filtered = [c for c in fake.calls if '-status:' in ' '.join(c)]
        self.assertEqual(len(filtered), 1, 'the filter is tried once per process, not on every pass')

    def test_error_that_only_mentions_filter_or_argument_fails_closed(self):
        for text in ('GraphQL: Something about the filter failed', 'GraphQL: invalid argument to the resolver'):
            with self.subTest(text=text):
                with patch.object(m, 'gh_call', side_effect=_failing_call(text)):
                    with self.assertRaises(m.ControllerError) as caught:
                        self.project.active_items()
                self.assertNotIsInstance(caught.exception, m._FilterRejected)
                self.assertIsNot(m.GitHubProject.filter_supported, False)

    def test_throttle_inside_a_successful_response_uses_the_shared_budget(self):
        body = json.dumps({'errors': [{'type': 'RATE_LIMITED', 'message': 'API rate limit exceeded'}], 'data': None})
        budget = m.github_api.API
        with patch.object(budget, 'throttled', wraps=budget.throttled) as throttled, \
             patch.object(m, 'command', return_value=body):
            with self.assertRaises(m.GitHubRateLimited) as caught:
                self.project.item(3)
        throttled.assert_called_once()
        self.assertEqual(throttled.call_args[0][0], 'graphql')
        self.assertIsInstance(caught.exception, m.ControllerError)

    def test_typed_throttle_on_a_failed_call_is_a_rate_limit_and_sets_a_cooldown(self):
        # gh exits 1 on a GraphQL error and prints GitHub's JSON on stdout; stderr carries no throttle text.
        body = json.dumps({'errors': [{'type': 'RATE_LIMITED', 'message': 'API rate limit exceeded'}], 'data': None})
        budget = m.github_api.API
        with patch.object(m.github_api.API, '_exec', return_value=(1, body, '')), \
             patch.object(budget, 'throttled', wraps=budget.throttled) as throttled:
            with self.assertRaises(m.GitHubRateLimited) as caught:
                self.project.item(3)
        throttled.assert_called_once()
        self.assertIsInstance(caught.exception, m.GitHubRateLimited)
        # No rate-limit headers here, so the shared budget applies its bounded secondary backoff.
        self.assertIn('secondary', budget.cooldowns)
        self.assertGreater(budget.cooldowns['secondary']['until'], time.time())

    def test_rate_limit_during_pagination_raises_the_rate_limit_type(self):
        def second_page_throttled(argv, **kwargs):
            if FakeGraphQL.arg(argv, 'after'):
                return 0, json.dumps({'errors': [{'type': 'RATE_LIMITED', 'message': 'API rate limit exceeded'}],
                                      'data': None}), ''
            return FakeGraphQL(busy_board())(argv)
        with patch.object(m, 'gh_call', side_effect=second_page_throttled):
            with self.assertRaises(m.GitHubRateLimited):
                self.project.active_items()

    def test_throttle_worded_in_a_200_response_without_a_type_uses_the_shared_budget(self):
        body = json.dumps({'errors': [{'message': 'You have exceeded a secondary rate limit'}], 'data': None})
        budget = m.github_api.API
        with patch.object(budget, 'throttled', wraps=budget.throttled) as throttled, \
             patch.object(m, 'command', return_value=body):
            with self.assertRaises(m.GitHubRateLimited):
                self.project.item(3)
        throttled.assert_called_once()
        self.assertEqual(throttled.call_args[0][0], 'graphql')

    def test_graphql_argv_uses_typed_flag_only_for_integers(self):
        with patch.object(m, 'command', return_value=json.dumps({'data': {'repositoryOwner': {'projectV2': {'items': {
                'totalCount': 0, 'pageInfo': {'hasNextPage': False, 'endCursor': None}, 'nodes': []}}}}})) as command:
            self.project._graphql(m.PROJECT_ITEMS_QUERY,
                                  {'owner': '2024', 'number': 2, 'after': None, 'q': 'true'})
        argv = command.call_args[0][0]
        # Strings always use -f (a numeric-looking owner or a `true` filter must stay strings); only ints use -F.
        self.assertEqual(argv[argv.index('owner=2024') - 1], '-f')
        self.assertEqual(argv[argv.index('q=true') - 1], '-f')
        self.assertEqual(argv[argv.index('number=2') - 1], '-F')
        self.assertNotIn('after=None', argv)

    def test_budget_rate_limit_from_gh_call_stays_a_rate_limit(self):
        with patch.object(m, 'gh_call', side_effect=m.GitHubRateLimited('graphql', 1_900_000_000.0, 'primary')):
            with self.assertRaises(m.GitHubRateLimited):
                self.project.item(3)


def truncated_last_page(page, payload):
    conn = payload['data']['repositoryOwner']['projectV2']['items']
    if not conn['pageInfo']['hasNextPage']:
        conn['totalCount'] = len(conn['nodes']) + 1  # GitHub says one more item than we received
    return payload


DEFECTS = {
    'missing pageInfo': lambda p, pl: pl['data']['repositoryOwner']['projectV2']['items'].pop('pageInfo') and pl,
    'hasNextPage without endCursor': lambda p, pl: _set(pl, 'endCursor', None) if p == 1 else pl,
    'repeated cursor': lambda p, pl: _set(pl, 'endCursor', 'SAME') if p <= 2 else pl,
    'malformed node': lambda p, pl: _node_set(pl, 0, 'not-an-object'),
    'node without id': lambda p, pl: _node_del(pl, 0, 'id'),
    'more nodes than totalCount': lambda p, pl: _put(pl, 'totalCount', 1) if p == 1 else pl,
    'count mismatch at the end': truncated_last_page,
    'missing project': lambda p, pl: {'data': {'repositoryOwner': {'projectV2': None}}, 'rateLimit': {'cost': 1}},
    'partial data with errors': lambda p, pl: dict(pl, errors=[{'message': 'Something failed on one field'}]),
}


def _conn(pl):
    return pl['data']['repositoryOwner']['projectV2']['items']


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
                    with patch.object(m, 'gh_call', side_effect=fake):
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

        with patch.object(m, 'gh_call', side_effect=empty_then_more):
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
        with patch.object(m, 'gh_call', return_value=(0, json.dumps(payload), '')):
            return self.project.item(number)

    def test_done_item_is_returned_with_its_status(self):
        item = self.read(self.connection([self.on_project(7, 'Done')]))
        self.assertEqual((item['number'], item['status']), (7, 'Done'))

    def test_several_items_for_this_project_raise(self):
        with self.assertRaises(m.ControllerError):
            self.read(self.connection([self.on_project(7, 'Done'), self.on_project(7, 'Todo')]))

    def test_items_of_another_owner_or_project_number_are_ignored(self):
        other_project = self.on_project(7, 'Todo', number=NUMBER + 1)
        other_owner = self.on_project(7, 'Todo', owner='someone-else')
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
        with patch.object(m, 'gh_call', return_value=(1, json.dumps(payload), 'gh: Could not resolve\n')):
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
                with patch.object(m, 'gh_call', return_value=(1, json.dumps(payload), 'gh: failed\n')):
                    with self.assertRaises(m.ControllerError) as caught:
                        self.project.item(7)
                self.assertNotIsInstance(caught.exception, m.GitHubRateLimited)

    def test_missing_repository_fails_closed(self):
        payload = {'data': None, 'errors': [{'type': 'NOT_FOUND', 'path': ['repository', 'issue'], 'message': 'x'}]}
        with patch.object(m, 'gh_call', return_value=(1, json.dumps(payload), 'gh: failed\n')):
            with self.assertRaises(m.ControllerError):
                self.project.item(7)

    def test_missing_issue_key_is_malformed_not_absent(self):
        with self.assertRaises(m.ControllerError):
            self.read({'data': {'repository': {}}})

    def test_has_next_page_raises_because_an_exact_lookup_is_never_partial(self):
        # One matching node, a counted total of 1, but GitHub still says a page follows: the guard must fire.
        with patch.object(m, 'gh_call', return_value=(0, json.dumps(self.connection(
                [self.on_project(7, 'Done')], has_next=True, total=1)), '')) as call:
            with self.assertRaises(m.ControllerError):
                self.project.item(7)
        self.assertEqual(call.call_count, 1, 'no second page is requested for an exact lookup')


class WorkerNeitherStartsNorReleases(unittest.TestCase):
    """A broken board read stops the pass before any work starts or any release step runs."""

    def setUp(self):
        self.saved = m.GitHubProject.filter_supported
        m.GitHubProject.filter_supported = None
        self.addCleanup(setattr, m.GitHubProject, 'filter_supported', self.saved)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.worker = m.ProjectWorker({'name': 'demo', 'repo': REPO, 'directory': '/home/example/repositories/repo',
                                       'project_owner': OWNER, 'project_number': NUMBER, 'release': {'enabled': True}},
                                      {'state_dir': temp.name, 'poll_seconds': 300,
                                       'wrapper': '/tmp/guard', 'opencode': '/tmp/opencode'},
                                      threading.Event(), threading.Lock())
        for name in ('ensure_unsafe_group_gone', 'checkout_neutral', 'bootstrap_gate'):
            p = patch.object(self.worker, name, return_value=(True if name == 'checkout_neutral' else False))
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(self.worker, 'quota_until', return_value=0)
        p.start()
        self.addCleanup(p.stop)

    def test_defective_board_starts_no_work_and_releases_nothing(self):
        for name, mutate in DEFECTS.items():
            with self.subTest(defect=name):
                fake = FakeGraphQL(busy_board(done=250), mutate=mutate)
                with patch.object(m, 'gh_call', side_effect=fake), \
                     patch.object(m, 'renovate_prs', return_value=[]), \
                     patch.object(self.worker, '_cycle') as cycle, \
                     patch.object(self.worker, 'release_step') as release, \
                     patch.object(self.worker, 'select_next_issue') as select:
                    with self.assertRaises(m.ControllerError):
                        self.worker.one_iteration()
                cycle.assert_not_called()
                release.assert_not_called()
                select.assert_not_called()

    def test_failed_board_read_stops_an_open_renovate_pr_before_it_starts(self):
        pr = {'number': 77, 'html_url': 'https://github.com/org/repo/pull/77'}
        fake = FakeGraphQL(busy_board(done=250), mutate=DEFECTS['missing project'])
        with patch.object(m, 'gh_call', side_effect=fake), \
             patch.object(m, 'renovate_prs', return_value=[pr]), \
             patch.object(self.worker, '_cycle') as cycle:
            with self.assertRaises(m.ControllerError):
                self.worker.one_iteration()
        cycle.assert_not_called()

    def test_idle_board_read_happens_before_any_renovate_or_release_decision(self):
        order = []
        real_active = m.GitHubProject.active_items

        def active(project):
            order.append('board')
            return real_active(project)

        with patch.object(m, 'gh_call', side_effect=FakeGraphQL(board())), \
             patch.object(m.GitHubProject, 'active_items', autospec=True, side_effect=active), \
             patch.object(m, 'renovate_prs', side_effect=lambda repo: order.append('renovate') or []), \
             patch.object(self.worker, 'release_step', side_effect=lambda *a, **k: order.append('release')), \
             patch.object(self.worker, 'select_next_issue', side_effect=lambda *a, **k: order.append('select')):
            self.worker.one_iteration()
        self.assertEqual(order[0], 'board')


class OldQueryIsRejected(unittest.TestCase):
    def test_the_owner_wrapper_is_required_by_every_fake(self):
        broken = ("query($owner:String!){repositoryOwner(login:$owner){projectV2(number:1){items{totalCount}}}}")
        self.assertIsNone(OWNER_PROJECT_FIELD.search(broken))
        self.assertIsNotNone(OWNER_PROJECT_FIELD.search(m.PROJECT_ITEMS_QUERY))


if __name__ == '__main__':
    unittest.main()
