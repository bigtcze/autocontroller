"""Read-only `--oracle-reviews` evidence listing in the safe wrapper (stubbed OpenCode API, no network)."""
import os
import shutil
import subprocess
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import wrapper_loader

WRAPPER = Path(__file__).resolve().parents[1] / 'opencode-project-safe.py'
PROJECT = 'demo'
ROOT_TITLE = 'demo kind #5 [guard:1-2]'
HEAD_TREE = 'a' * 40


def load_wrapper(tmp):
    return wrapper_loader.load_wrapper(
        'oracle_wrapper', AUTONOMY_PROJECT_ROOT=tmp, AUTONOMY_PROJECT_NAME=PROJECT,
        AUTONOMY_CONTROLLER_DB=tmp + '/controller.db', AUTONOMY_OPENCODE='/bin/true')


class FakeApi:
    """Routes the wrapper's OpenCode calls to in-memory pages; unknown paths fail like the real CLI."""

    def __init__(self, root, sessions, messages=None, pages=None, fail=None, active=()):
        self.root = root
        self.active = set(active)
        self.sessions = sessions      # id -> session dict
        self.messages = messages or {}  # session id -> list of message pages (list of lists)
        self.pages = pages or {}      # query fragment -> list of session pages
        self.fail = fail or set()
        self.calls = []

    @staticmethod
    def page_index(cursor):
        return 0 if cursor is None else int(cursor.lstrip('c'))

    def __call__(self, method, path, *, envelope=False):
        self.calls.append(path)
        if any(f in path for f in self.fail):
            raise RuntimeError(f'OpenCode API failed: {method} {path}: unavailable')
        if path == '/api/session/active':
            return {sid: {'status': 'busy'} for sid in self.active}
        if path.startswith('/api/session?'):
            for key, page_list in self.pages.items():
                if key in path:
                    # Pages are served in order; a page's `cursor.next` is the next request's cursor.
                    cursor = path.split('&cursor=')[1] if '&cursor=' in path else None
                    data = page_list[self.page_index(cursor)]
                    return data if envelope else data['data']
            return {'data': [], 'cursor': {'next': None}} if envelope else []
        if path.endswith('/message') or '/message?' in path:
            sid = path.split('/')[3]
            query = urllib.parse.parse_qs(path.split('?', 1)[1]) if '?' in path else {}
            cursor = query.get('cursor', [None])[0]
            page = self.messages[sid][self.page_index(cursor)]
            return page if envelope else page['data']
        sid = path.split('/')[3]
        return self.sessions[sid]


def root(sid, title=ROOT_TITLE, directory=None, parent=None):
    return {'id': sid, 'title': title, 'parentID': parent,
            'location': {'directory': directory or '/tmp/unused'}}


def child(sid, agent='oracle', outcome='succeeded', created=1, idle=2):
    return {'id': sid, 'parentID': 'ses_root', 'agent': agent, 'outcome': outcome,
            'time': {'created': created, 'idle': idle}}


def assistant(start, end):
    return {'type': 'assistant', 'agent': 'oracle', 'snapshot': {'start': start, 'end': end, 'files': []}}


class OracleReviewsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.mod = load_wrapper(self.tmp)
        self.guard_api = self.mod.guards['guard_api']
        self.guard_reviews = self.mod.guards['guard_reviews']

    def run_listing(self, api, head_tree=HEAD_TREE):
        with patch.object(self.guard_api, 'opencode_api', side_effect=api), \
                patch.object(self.guard_api, 'verify_v2_service', return_value=None):
            return self.guard_reviews.oracle_reviews('kind', 5, head_tree)

    def base_sessions(self, **extra):
        sessions = {'ses_root': root('ses_root', directory=self.tmp)}
        sessions.update(extra)
        return sessions

    def test_exact_oracle_child_reports_trees_and_outcome(self):
        sessions = self.base_sessions(ses_o=child('ses_o'))
        sessions['ses_o'] = dict(sessions['ses_o'], location={'directory': self.tmp})
        api = FakeApi(self.tmp, sessions,
                      messages={'ses_o': [{'data': [assistant('T1', 'T1')]}]},
                      pages={'parentID=null': [{'data': [root('ses_root', directory=self.tmp)], 'cursor': {'next': None}}],
                             'parentID=ses_root': [{'data': [child('ses_o')], 'cursor': {'next': None}}]})
        result = self.run_listing(api)
        self.assertEqual(len(result['candidates']), 1)
        candidate = result['candidates'][0]
        self.assertEqual(candidate['session'], 'ses_o')
        self.assertEqual(candidate['outcome'], 'succeeded')
        self.assertEqual(candidate['trees'], ['T1'])
        self.assertTrue(candidate['snapshot_complete'])

    def _oracle_api(self, msgs):
        sessions = self.base_sessions(ses_o=child('ses_o'))
        sessions['ses_o'] = dict(sessions['ses_o'], location={'directory': self.tmp})
        return FakeApi(self.tmp, sessions,
                       messages={'ses_o': [{'data': msgs}]},
                       pages={'parentID=null': [{'data': [root('ses_root', directory=self.tmp)], 'cursor': {'next': None}}],
                              'parentID=ses_root': [{'data': [child('ses_o')], 'cursor': {'next': None}}]})

    def test_outcome_lines_and_finish_are_read_from_the_newest_assistant_text_only(self):
        newest = dict(assistant('T1', 'T1'), finish='stop', content=[
            {'type': 'text', 'text': 'Reviewed.\n  ORACLE_REVIEW_OUTCOME: approve tree=' + 'a' * 40 + '  \nthanks'},
            {'type': 'tool', 'text': 'ORACLE_REVIEW_OUTCOME: changes tree=' + 'b' * 40},
        ])
        older = dict(assistant('T1', 'T1'), finish='stop', content=[
            {'type': 'text', 'text': 'ORACLE_REVIEW_OUTCOME: changes tree=' + 'a' * 40}])
        cand = self.run_listing(self._oracle_api([newest, older]))['candidates'][0]
        # Only the newest message counts; text is stripped and verbatim; non-text parts are ignored.
        self.assertEqual(cand['outcome_lines'], ['ORACLE_REVIEW_OUTCOME: approve tree=' + 'a' * 40])
        self.assertEqual(cand['final_finish'], 'stop')
        # The last non-empty text line of the newest message is reported verbatim (here the 'thanks' line).
        self.assertEqual(cand['last_line'], 'thanks')

    def test_last_line_is_the_outcome_line_when_it_ends_the_message(self):
        msg = dict(assistant('T1', 'T1'), finish='stop', content=[
            {'type': 'text', 'text': 'Reviewed.\n\nORACLE_REVIEW_OUTCOME: changes tree=' + 'a' * 40 + '\n\n'}])
        cand = self.run_listing(self._oracle_api([msg]))['candidates'][0]
        self.assertEqual(cand['last_line'], 'ORACLE_REVIEW_OUTCOME: changes tree=' + 'a' * 40)

    def test_no_outcome_line_and_non_stop_finish_are_reported_not_interpreted(self):
        msg = dict(assistant('T1', 'T1'), finish='length', content=[{'type': 'text', 'text': 'no line here'}])
        cand = self.run_listing(self._oracle_api([msg]))['candidates'][0]
        self.assertEqual(cand['outcome_lines'], [])
        self.assertEqual(cand['final_finish'], 'length')

    def test_orchestrator_written_outcome_line_in_a_non_oracle_child_is_not_listed(self):
        # Only oracle children are listed; a line the orchestrator wrote elsewhere never becomes evidence.
        sessions = self.base_sessions(ses_f=child('ses_f', agent='fixer'))
        sessions['ses_f'] = dict(sessions['ses_f'], location={'directory': self.tmp})
        msg = dict(assistant('T1', 'T1'), agent='fixer', finish='stop', content=[
            {'type': 'text', 'text': 'ORACLE_REVIEW_OUTCOME: approve tree=' + 'T1' * 20}])
        api = FakeApi(self.tmp, sessions, messages={'ses_f': [{'data': [msg]}]},
                      pages={'parentID=null': [{'data': [root('ses_root', directory=self.tmp)], 'cursor': {'next': None}}],
                             'parentID=ses_root': [{'data': [child('ses_f', agent='fixer')], 'cursor': {'next': None}}]})
        self.assertEqual(self.run_listing(api)['candidates'], [])

    def test_issued_api_paths_encode_search_directory_and_parent_and_request_assistant_messages(self):
        sessions = self.base_sessions(ses_o=child('ses_o'))
        api = FakeApi(self.tmp, sessions,
                      messages={'ses_o': [{'data': [assistant('T1', 'T1')]}]},
                      pages={'parentID=null': [{'data': [root('ses_root', directory=self.tmp)], 'cursor': {'next': None}}],
                             'parentID=ses_root': [{'data': [child('ses_o')], 'cursor': {'next': None}}]})
        self.run_listing(api)
        root_list = next(p for p in api.calls if p.startswith('/api/session?') and 'parentID=null' in p)
        self.assertIn('search=demo%20kind%20%235', root_list, 'the # in the title is percent-encoded as %23')
        self.assertIn(f'directory={urllib.parse.quote(self.tmp, safe="")}', root_list,
                      'the wrapper root is percent-encoded in full, with no unencoded slashes')
        self.assertNotIn(f'directory={self.tmp}', root_list)
        self.assertIn('parentID=ses_root', next(p for p in api.calls if p.startswith('/api/session?parentID=ses_root')))
        message_calls = [p for p in api.calls if p.endswith('/message') or '/message?' in p]
        self.assertTrue(message_calls)
        self.assertTrue(all('limit=200' in p and 'type=' not in p for p in message_calls),
                        'every message page is unfiltered (user messages split turns), with the same query on each cursor')

    def user(self, mid, created=1):
        return {'id': mid, 'type': 'user', 'time': {'created': created}}

    def test_user_messages_split_turns_one_candidate_each_newest_first(self):
        # Newest first, as the API lists them: turn 2 (u2) is the latest, turn 1 (u1) is superseded by u2.
        msgs = [dict(assistant('T2', 'T2'), finish='stop', id='a2', time={'completed': 30}),
                self.user('u2'),
                dict(assistant('T1', 'T1'), finish='stop', id='a1', time={'completed': 20}),
                self.user('u1')]
        cands = self.run_listing(self._oracle_api(msgs))['candidates']
        self.assertEqual([c['turn'] for c in cands], ['u2', 'u1'])
        self.assertEqual([c['superseded'] for c in cands], [False, True])
        self.assertEqual([c['trees'] for c in cands], [['T2'], ['T1']])

    def test_superseded_turn_uses_its_own_completion_time_and_is_never_active(self):
        msgs = [dict(assistant('T2', 'T2'), finish='stop', id='a2', time={'completed': 30}),
                self.user('u2', created=25),
                dict(assistant('T1', 'T1'), finish='stop', id='a1', time={'completed': 20}),
                self.user('u1', created=10)]
        api = self._oracle_api(msgs)
        api.active = {'ses_o'}
        latest, superseded = self.run_listing(api)['candidates']
        self.assertFalse(superseded['active'])
        self.assertEqual(superseded['idle'], 20)
        self.assertEqual(superseded['created'], 10)
        self.assertEqual(superseded['outcome'], 'succeeded')
        self.assertEqual(latest['created'], 25, 'the latest turn is also dated by its own user message')

    def test_an_interrupted_superseded_turn_without_completion_time_is_not_ranked_as_running(self):
        # Issue #367 item 2: turn 1 was interrupted (its last assistant message has no `completed`) and then resumed.
        # Its idle must fall back to that message's creation time, so the turn is not treated as still running.
        interrupted = dict(assistant('T1', 'T1'), id='a1', time={'created': 20})  # no `completed`
        interrupted['finish'] = 'tool-calls'
        msgs = [dict(assistant('T2', 'T2'), finish='stop', id='a2', time={'completed': 30}),
                self.user('u2', created=25),
                interrupted,
                self.user('u1', created=10)]
        latest, superseded = self.run_listing(self._oracle_api(msgs))['candidates']
        self.assertEqual(superseded['idle'], 20, 'falls back to the message creation time, not None')
        self.assertFalse(superseded['active'])
        self.assertEqual(superseded['outcome'], 'incomplete', 'an interrupted turn never reports succeeded')

    def test_a_later_user_message_without_a_reply_supersedes_the_earlier_turn(self):
        msgs = [self.user('u2'),
                dict(assistant('T1', 'T1'), finish='stop', id='a1', time={'completed': 20}),
                self.user('u1')]
        cands = self.run_listing(self._oracle_api(msgs))['candidates']
        self.assertEqual([c['turn'] for c in cands], ['u2', 'u1'], 'the unanswered latest turn is listed')
        self.assertEqual((cands[0]['trees'], cands[0]['snapshot_complete']), ([], False))
        self.assertTrue(cands[1]['superseded'])

    def test_a_session_that_ran_as_another_agent_is_not_oracle_only_on_any_turn(self):
        for other in ('fixer', None):
            msgs = [dict(assistant('T1', 'T1'), finish='stop', id='a2'), self.user('u2'),
                    dict(assistant('T2', 'T2'), agent=other, id='a1'), self.user('u1')]
            cands = self.run_listing(self._oracle_api(msgs))['candidates']
            self.assertEqual([c['oracle_only'] for c in cands], [False, False], other)

    def test_synthetic_and_idle_messages_do_not_split_a_turn(self):
        msgs = [{'id': 'i1', 'type': 'idle', 'time': {'created': 9}},
                {'id': 's1', 'type': 'synthetic', 'time': {'created': 8}},
                dict(assistant('T1', 'T1'), finish='stop', id='a1', time={'completed': 7}),
                self.user('u1')]
        cands = self.run_listing(self._oracle_api(msgs))['candidates']
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]['turn'], 'u1')
        self.assertFalse(cands[0]['superseded'])
        self.assertEqual(cands[0]['trees'], ['T1'])

    def test_session_without_any_user_message_is_one_turn_with_no_turn_id(self):
        msgs = [dict(assistant('T1', 'T1'), finish='stop', id='a1')]
        cands = self.run_listing(self._oracle_api(msgs))['candidates']
        self.assertEqual(len(cands), 1)
        self.assertIsNone(cands[0]['turn'])
        self.assertFalse(cands[0]['superseded'])

    def test_a_user_message_with_no_id_fails_closed(self):
        msgs = [dict(assistant('T1', 'T1'), finish='stop'), {'type': 'user', 'time': {'created': 1}}]
        with self.assertRaisesRegex(RuntimeError, 'Invalid user message id'):
            self.run_listing(self._oracle_api(msgs))

    def test_title_and_directory_mismatch_roots_are_excluded(self):
        other_dir = str(Path(self.tmp).parent / 'other')
        subdir = self.tmp + '/sub'
        sessions = {'ses_bad_title': root('ses_bad_title', title='demo kind #5 extra [guard:1-2]', directory=self.tmp),
                    'ses_bad_dir': root('ses_bad_dir', directory=other_dir),
                    'ses_subdir': root('ses_subdir', directory=subdir)}
        api = FakeApi(self.tmp, sessions,
                      pages={'parentID=null': [{'data': [root('ses_bad_title', title='demo kind #5 extra [guard:1-2]', directory=self.tmp),
                                                         root('ses_bad_dir', directory=other_dir),
                                                         root('ses_subdir', directory=subdir)],
                                                'cursor': {'next': None}}]})
        result = self.run_listing(api)
        self.assertEqual(result['candidates'], [])
        self.assertFalse(any('parentID=ses' in p for p in api.calls))

    def test_nested_and_non_oracle_children_are_excluded(self):
        sessions = self.base_sessions(ses_fixer=child('ses_fixer', agent='fixer'),
                                      ses_o=child('ses_o'))
        api = FakeApi(self.tmp, sessions,
                      messages={'ses_o': [{'data': [assistant('T1', 'T1')]}]},
                      pages={'parentID=null': [{'data': [root('ses_root', directory=self.tmp)], 'cursor': {'next': None}}],
                             'parentID=ses_root': [{'data': [child('ses_fixer', agent='fixer'), child('ses_o')],
                                                    'cursor': {'next': None}}]})
        result = self.run_listing(api)
        self.assertEqual([c['session'] for c in result['candidates']], ['ses_o'])

    def test_running_oracle_is_reported_active(self):
        sessions = self.base_sessions(ses_o=child('ses_o'))
        api = FakeApi(self.tmp, sessions, active={'ses_o'},
                      messages={'ses_o': [{'data': [assistant('T1', 'T1')]}]},
                      pages={'parentID=null': [{'data': [root('ses_root', directory=self.tmp)], 'cursor': {'next': None}}],
                             'parentID=ses_root': [{'data': [child('ses_o')], 'cursor': {'next': None}}]})
        self.assertTrue(self.run_listing(api)['candidates'][0]['active'])

    def test_missing_snapshot_marks_candidate_incomplete(self):
        sessions = self.base_sessions(ses_o=child('ses_o'))
        api = FakeApi(self.tmp, sessions,
                      messages={'ses_o': [{'data': [{'type': 'assistant', 'agent': 'oracle'}]}]},
                      pages={'parentID=null': [{'data': [root('ses_root', directory=self.tmp)], 'cursor': {'next': None}}],
                             'parentID=ses_root': [{'data': [child('ses_o')], 'cursor': {'next': None}}]})
        result = self.run_listing(api)
        self.assertFalse(result['candidates'][0]['snapshot_complete'])

    def test_mixed_snapshot_trees_are_all_reported(self):
        sessions = self.base_sessions(ses_o=child('ses_o'))
        api = FakeApi(self.tmp, sessions,
                      messages={'ses_o': [{'data': [assistant('T1', 'T1'), assistant('T2', 'T2')]}]},
                      pages={'parentID=null': [{'data': [root('ses_root', directory=self.tmp)], 'cursor': {'next': None}}],
                             'parentID=ses_root': [{'data': [child('ses_o')], 'cursor': {'next': None}}]})
        result = self.run_listing(api)
        self.assertEqual(result['candidates'][0]['trees'], ['T1', 'T2'])

    def test_root_pagination_follows_cursor(self):
        sessions = self.base_sessions(ses_o=child('ses_o'))
        api = FakeApi(self.tmp, sessions,
                      messages={'ses_o': [{'data': [assistant('T1', 'T1')]}]},
                      pages={'parentID=null': [
                                 {'data': [], 'cursor': {'next': 'c1'}},
                                 {'data': [root('ses_root', directory=self.tmp)], 'cursor': {'next': None}}],
                             'parentID=ses_root': [{'data': [child('ses_o')], 'cursor': {'next': None}}]})
        result = self.run_listing(api)
        self.assertEqual(len(result['candidates']), 1)
        self.assertTrue(any('&cursor=c1' in p for p in api.calls))

    def test_page_cap_fails_closed(self):
        pages = [{'data': [], 'cursor': {'next': f'c{i}'}} for i in range(1, 30)]
        api = FakeApi(self.tmp, self.base_sessions(), pages={'parentID=null': pages})
        with self.assertRaisesRegex(RuntimeError, 'page cap'):
            self.run_listing(api)

    def test_api_error_fails_closed(self):
        api = FakeApi(self.tmp, self.base_sessions(), fail={'parentID=null'})
        with self.assertRaises(RuntimeError):
            self.run_listing(api)

    def test_cli_api_error_exits_nonzero_with_message(self):
        import subprocess
        import sys
        env = {**os.environ, 'AUTONOMY_PROJECT_ROOT': self.tmp, 'AUTONOMY_PROJECT_NAME': PROJECT,
               'AUTONOMY_CONTROLLER_DB': self.tmp + '/controller.db', 'AUTONOMY_OPENCODE': '/bin/false'}
        proc = subprocess.run([sys.executable, str(WRAPPER), '--oracle-reviews', 'kind', '5', HEAD_TREE],
                              env=env, cwd=self.tmp, text=True, capture_output=True, timeout=30)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('ORACLE REVIEWS UNAVAILABLE', proc.stderr)
        self.assertEqual(proc.stdout, '')


def git(*args, cwd=None, env=None):
    return subprocess.run(['git', *args], cwd=cwd, env=env, check=True, capture_output=True, text=True,
                          timeout=60).stdout.strip()


class SnapshotTreeClassificationTests(unittest.TestCase):
    """Real temporary Git repos: a checkout (ROOT) and an OpenCode-style snapshot store whose core.worktree is ROOT."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / 'checkout'
        self.root.mkdir()
        self.data_home = base / 'xdg'
        self.store = self.data_home / 'opencode' / 'snapshot' / 'proj_1' / 'subdir'
        self.store.mkdir(parents=True)
        self.env = {**os.environ, 'GIT_CONFIG_NOSYSTEM': '1', 'HOME': str(base),
                    'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.invalid',
                    'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.invalid'}
        git('init', '-q', cwd=self.root, env=self.env)
        (self.root / '.gitignore').write_text('.agent/\n')
        (self.root / 'app.py').write_text('print(1)\n')
        git('add', '.gitignore', 'app.py', cwd=self.root, env=self.env)
        git('commit', '-q', '-m', 'base', cwd=self.root, env=self.env)
        self.head_tree = git('rev-parse', 'HEAD^{tree}', cwd=self.root, env=self.env)
        self.head_commit = git('rev-parse', 'HEAD', cwd=self.root, env=self.env)
        git('init', '-q', '--bare', str(self.store), env=self.env)
        git('--git-dir', str(self.store), 'config', 'core.worktree', str(self.root), env=self.env)
        self.patch = patch.dict(os.environ, {'XDG_DATA_HOME': str(self.data_home)})
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.mod = load_wrapper(str(self.root))
        self.guard_api = self.mod.guards['guard_api']
        self.guard_reviews = self.mod.guards['guard_reviews']
        self.guard_api.ROOT = self.root.resolve()

    def snapshot(self, extra=None, change=None, remove=(), gitlink=None, chmod=None):
        """Snapshot tree of the checkout's files (plus extras), built from the store only; ROOT is never written."""
        work = Path(tempfile.mkdtemp(dir=self.data_home))
        self.addCleanup(shutil.rmtree, work, True)
        shutil.copytree(self.root, work / 'tree', ignore=shutil.ignore_patterns('.git'))
        for name in remove:
            (work / 'tree' / name).unlink()
        for name, text in (extra or {}).items():
            (work / 'tree' / name).parent.mkdir(parents=True, exist_ok=True)
            (work / 'tree' / name).write_text(text)
        for name, text in (change or {}).items():
            (work / 'tree' / name).write_text(text)
        for name, mode in (chmod or {}).items():
            (work / 'tree' / name).chmod(mode)
        env = {**self.env, 'GIT_DIR': str(self.store), 'GIT_WORK_TREE': str(work / 'tree')}
        subprocess.run(['git', 'add', '-A', '-f'], env=env, check=True, capture_output=True, timeout=60)
        if gitlink:
            subprocess.run(['git', 'update-index', '--add', '--cacheinfo', f'160000,{gitlink},sub'],
                           env=env, check=True, capture_output=True, timeout=60)
        return subprocess.run(['git', 'write-tree'], env=env, check=True, capture_output=True,
                              text=True, timeout=60).stdout.strip()

    def classify(self, tree):
        return self.guard_reviews._compare_tree('proj_1', tree, self.head_tree)

    def test_extra_git_ignored_files_are_equivalent(self):
        # Reproduces the live case: OpenCode snapshot holds files under the ignored `.agent/`.
        tree = self.snapshot(extra={'.agent/notes.md': 'x', '.agent/sub/a.json': '{}'})
        self.assertNotEqual(tree, self.head_tree)
        self.assertEqual(self.classify(tree)[0], 'equivalent')

    def test_changed_tracked_blob_is_different(self):
        tree = self.snapshot(change={'app.py': 'print(2)\n'})
        result, reason = self.classify(tree)
        self.assertEqual(result, 'different')
        self.assertIn('app.py', reason)

    def test_mode_only_change_of_a_tracked_file_is_different(self):
        # Same content, different mode: only the mode comparison can catch this.
        tree = self.snapshot(chmod={'app.py': 0o755})
        result, reason = self.classify(tree)
        self.assertEqual(result, 'different')
        self.assertIn('app.py', reason)

    def test_non_ignored_addition_is_different(self):
        tree = self.snapshot(extra={'new.py': 'x'})
        result, reason = self.classify(tree)
        self.assertEqual(result, 'different')
        self.assertIn('new.py', reason)

    def test_missing_snapshot_store_is_unverifiable(self):
        tree = self.snapshot(extra={'.agent/n.md': 'x'})
        self.guard_api.ROOT = Path(self.data_home).resolve()  # no store has this worktree
        self.assertEqual(self.classify(tree)[0], 'unverifiable')

    def test_wrong_worktree_store_is_unverifiable(self):
        tree = self.snapshot(extra={'.agent/n.md': 'x'})
        git('--git-dir', str(self.store), 'config', 'core.worktree', str(self.data_home), env=self.env)
        self.assertEqual(self.classify(tree)[0], 'unverifiable')

    def test_pathspec_magic_names_are_literal_and_not_ignored(self):
        # As a pathspec, `:(top)` would match the `.agent/` rule; literally it is a directory named `:(top).agent`.
        tree = self.snapshot(extra={':(top).agent/x.py': 'x'})
        result, reason = self.classify(tree)
        self.assertEqual(result, 'different')
        self.assertIn(':(top).agent/x.py', reason)

    def test_path_excluded_only_by_checkout_info_exclude_is_different(self):
        (self.root / '.git' / 'info').mkdir(exist_ok=True)
        (self.root / '.git' / 'info' / 'exclude').write_text('local.txt\n')
        tree = self.snapshot(extra={'local.txt': 'x'})
        result, reason = self.classify(tree)
        self.assertEqual(result, 'different')
        self.assertIn('local.txt', reason)

    def test_git_timeout_is_infrastructure_failure_not_evidence(self):
        tree = self.snapshot(extra={'.agent/n.md': 'x'})
        with patch.object(self.guard_reviews.subprocess, 'run', side_effect=subprocess.TimeoutExpired('git', 60)):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.classify(tree)

    def test_missing_tracked_path_is_different_even_with_an_ignored_extra(self):
        tree = self.snapshot(extra={'.agent/n.md': 'x'}, remove=['app.py'])
        result, reason = self.classify(tree)
        self.assertEqual(result, 'different')
        self.assertIn('app.py', reason)

    def test_non_blob_entry_in_snapshot_is_unverifiable(self):
        tree = self.snapshot(gitlink=self.head_commit)
        self.assertEqual(self.classify(tree)[0], 'unverifiable')

    def test_oracle_listing_carries_tree_checks_with_child_project_id(self):
        tree = self.snapshot(extra={'.agent/n.md': 'x'})
        sessions = {'ses_root': root('ses_root', directory=str(self.root))}
        sessions['ses_o'] = dict(child('ses_o'), projectID='proj_1', location={'directory': str(self.root)})
        api = FakeApi(str(self.root), sessions,
                      messages={'ses_o': [{'data': [assistant(tree, tree)]}]},
                      pages={'parentID=null': [{'data': [root('ses_root', directory=str(self.root))],
                                                'cursor': {'next': None}}],
                             'parentID=ses_root': [{'data': [sessions['ses_o']], 'cursor': {'next': None}}]})
        with patch.object(self.guard_api, 'opencode_api', side_effect=api), \
                patch.object(self.guard_api, 'verify_v2_service', return_value=None):
            cand = self.guard_reviews.oracle_reviews('kind', 5, self.head_tree)['candidates'][0]
        self.assertEqual(cand['tree_checks'][tree]['result'], 'equivalent')
        self.assertNotIn(self.head_tree, cand['tree_checks'])


if __name__ == '__main__':
    unittest.main()
