"""Offline tests for ast_grep_tools: the `ast_grep_search` tool's protocol, project boundary, argv, bounds and
the result format. The managed session API is the task_tools fake; the ast-grep binary is a deterministic fake
script, so no real ast-grep, OpenCode, network or personal state is used. The real pinned binary is exercised by
tests/test_real_runtime_e2e.py.
"""
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
import ast_grep_tools as agt  # noqa: E402
import managed_runtime as mr  # noqa: E402
import task_tools as tt  # noqa: E402
from test_task_tools import CALLER, FakeApi, session  # noqa: E402

OTHER_PROJECT_CALLER = 'ses_strangerFFFF'
FAKE_AST_GREP = '''#!/usr/bin/env python3
"""Deterministic stand-in for ast-grep: prints the JSON stream named by FAKE_AST_GREP_MODE, records its argv."""
import json, os, sys
with open(os.environ['FAKE_AST_GREP_ARGV'], 'w') as handle:
    handle.write(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd(), 'stdin': sys.stdin.read() if not sys.stdin.isatty() else None}))
mode = os.environ.get('FAKE_AST_GREP_MODE', 'match')
if mode == 'match':
    for line in (1, 2):
        print(json.dumps({'file': 'src/a.py', 'lines': f'    return bar({line})\\n', 'range': {'start': {'line': line, 'column': 4}}}))
elif mode == 'many':
    for index in range(1000):
        print(json.dumps({'file': f'src/m{index}.py', 'lines': 'bar(x)\\n', 'range': {'start': {'line': 0}}}))
elif mode == 'hang':
    import time
    time.sleep(120)
elif mode == 'no-match':
    sys.exit(1)
elif mode == 'match-warn-exit-1':
    print(json.dumps({'file': 'src/a.py', 'lines': 'bar(1)\\n', 'range': {'start': {'line': 0}}}))
    print('Warning: Pattern contains an ERROR node', file=sys.stderr)
    sys.exit(1)
elif mode == 'invalid-pattern':
    # The ERROR-node warning on stderr with no matches. Real 0.51.4 exits 0 for `def (`; exit 1 must be the same.
    print('Warning: Pattern contains an ERROR node and may cause unexpected results.', file=sys.stderr)
    sys.exit(int(os.environ.get('FAKE_AST_GREP_EXIT', '0')))
elif mode == 'custom-language-warning':
    # A project sgconfig.yml warning appears on every run and must not turn a search into a failure.
    print('Warning: custom language libraries ignored', file=sys.stderr)
    print(json.dumps({'file': 'src/a.py', 'lines': 'bar(1)\\n', 'range': {'start': {'line': 0}}}))
    sys.exit(0)
elif mode == 'eof-then-slow-exit':
    # Valid match, stdout closed (EOF), then a normal exit 0 a little later: the matches must be kept.
    print(json.dumps({'file': 'src/a.py', 'lines': 'bar(1)\\n', 'range': {'start': {'line': 0}}}), flush=True)
    os.close(1)  # EOF for the reader while the process is still running
    import time
    time.sleep(0.3)
    sys.exit(0)
elif mode == 'hang-after-junk':
    print('not json at all')
    sys.stdout.flush()
    import time
    time.sleep(120)
elif mode == 'error':
    print('ERROR: src/missing.py: No such file or directory', file=sys.stderr)
    sys.exit(1)
elif mode == 'bad-lang':
    print("error: invalid value 'klingon' for '--lang <LANG>'", file=sys.stderr)
    sys.exit(2)
elif mode == 'bad-json':
    print('not json at all')
'''


class AstGrepToolsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='ast-grep-tools-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = self.tmp / 'state'
        self.state.mkdir(mode=0o700)
        self.project = self.tmp / 'project'
        (self.project / 'src').mkdir(parents=True)
        (self.project / 'src' / 'a.py').write_text('print(bar(1))\n', encoding='utf-8')
        self.argv_file = self.tmp / 'argv.json'
        self.binary = self.tmp / 'ast-grep'
        self.binary.write_text(FAKE_AST_GREP, encoding='utf-8')
        self.binary.chmod(0o700)
        env = {mr.ENV_STATE: str(self.state), 'FAKE_AST_GREP_ARGV': str(self.argv_file), 'FAKE_AST_GREP_MODE': 'match'}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.api = FakeApi()
        self.api.start()
        self.addCleanup(self.api.stop)
        self.api.sessions = {CALLER: session(CALLER, directory=str(self.project))}
        (self.state / 'secret').write_text('fake-secret-for-tests\n', encoding='utf-8')
        (self.state / 'server.json').write_text(json.dumps({
            'url': self.api.url, 'pid': os.getpid(), 'started': mr._start_ticks(os.getpid()), 'version': '2.5.1',
        }), encoding='utf-8')
        # The verified binary is the fake script; _binary is the one seam that resolves the pinned package.
        patch = mock.patch.object(agt, '_binary', return_value=self.binary)
        patch.start()
        self.addCleanup(patch.stop)

    def call(self, arguments, caller=CALLER):
        meta = {} if caller is None else {tt.CALLER_META: caller}
        response = agt.respond({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
                                'params': {'name': 'search', 'arguments': arguments, '_meta': meta}})
        result = response['result']
        return result['isError'], result['content'][0]['text']

    def recorded_argv(self):
        return json.loads(self.argv_file.read_text(encoding='utf-8'))

    def test_handshake_lists_only_ast_grep_search_and_names_its_server(self):
        lines = [
            json.dumps({'jsonrpc': '2.0', 'id': 0, 'method': 'initialize', 'params': {'protocolVersion': '2025-11-25'}}),
            json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}),
            json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}),
        ]
        out = io.StringIO()
        tt.serve(io.StringIO('\n'.join(lines) + '\n'), out, respond=agt.respond)
        replies = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(replies[0]['result']['serverInfo']['name'], agt.SERVER_NAME)
        self.assertEqual([t['name'] for t in replies[1]['result']['tools']], ['search'])

    def test_match_lines_are_file_line_text_and_summarised(self):
        is_error, text = self.call({'pattern': 'bar($A)', 'lang': 'python'})
        self.assertFalse(is_error, text)
        self.assertEqual(text.splitlines(), ['src/a.py:2: return bar(1)', 'src/a.py:3: return bar(2)',
                                             '2 matches in 1 file'])

    def test_argv_is_the_read_only_fixed_form_and_runs_in_the_project(self):
        self.call({'pattern': 'bar($A)', 'lang': 'python', 'paths': ['src']})
        recorded = self.recorded_argv()
        argv = recorded['argv']
        self.assertEqual(argv[:1], ['run'])
        self.assertIn('--pattern=bar($A)', argv)
        self.assertIn('--lang=python', argv)
        self.assertIn('--json=stream', argv)
        self.assertIn('--color=never', argv)
        self.assertIn('--custom-languages=ignore', argv)
        self.assertEqual(argv[-2:], ['--', 'src'])
        for forbidden in ('--rewrite', '--update-all', '--interactive', '--follow', '--inspect'):
            self.assertFalse(any(a.startswith(forbidden) for a in argv), forbidden)
        self.assertEqual(os.path.realpath(recorded['cwd']), os.path.realpath(self.project))
        self.assertEqual(recorded['stdin'], '')

    def test_no_matches_is_a_clean_result_not_an_error(self):
        os.environ['FAKE_AST_GREP_MODE'] = 'no-match'
        is_error, text = self.call({'pattern': 'nothing($A)', 'lang': 'python'})
        self.assertFalse(is_error)
        self.assertEqual(text, 'no matches')

    def test_invalid_pattern_with_no_matches_is_a_tool_error_quoting_the_warning(self):
        os.environ['FAKE_AST_GREP_MODE'] = 'invalid-pattern'
        for exit_code in ('0', '1'):
            with self.subTest(exit_code=exit_code):
                os.environ['FAKE_AST_GREP_EXIT'] = exit_code
                is_error, text = self.call({'pattern': 'def (', 'lang': 'python'})
                self.assertTrue(is_error)
                self.assertIn('invalid pattern: Warning: Pattern contains an ERROR node', text)

    def test_matches_printed_before_an_exit_1_warning_are_kept(self):
        os.environ['FAKE_AST_GREP_MODE'] = 'match-warn-exit-1'
        is_error, text = self.call({'pattern': 'bar($A)', 'lang': 'python'})
        self.assertFalse(is_error, text)
        self.assertEqual(text.splitlines()[:2], ['src/a.py:1: bar(1)', '1 match in 1 file'])
        self.assertIn('Pattern contains an ERROR node', text.splitlines()[-1])

    def test_unrelated_warning_is_ignored_and_the_search_succeeds(self):
        os.environ['FAKE_AST_GREP_MODE'] = 'custom-language-warning'
        is_error, text = self.call({'pattern': 'bar($A)', 'lang': 'python'})
        self.assertFalse(is_error, text)
        self.assertEqual(text.splitlines(), ['src/a.py:1: bar(1)', '1 match in 1 file'])

    def test_no_match_with_a_clean_exit_is_no_matches(self):
        os.environ['FAKE_AST_GREP_MODE'] = 'no-match'
        is_error, text = self.call({'pattern': 'nothing($A)', 'lang': 'python'})
        self.assertFalse(is_error)
        self.assertEqual(text, 'no matches')

    def test_real_pinned_binary_reports_an_invalid_pattern_as_a_tool_error(self):
        # Uses the installed pinned ast-grep (not the fake): `def (` is an ERROR-node pattern in 0.51.4.
        real = mr.binary('ast-grep', mr.ROOT, verify=True)
        (self.project / 'src' / 'code.py').write_text('def f(a):\n    return a\n', encoding='utf-8')
        with mock.patch.object(agt, '_binary', return_value=real):
            is_error, text = self.call({'pattern': 'def (', 'lang': 'python'})
        self.assertTrue(is_error, text)
        self.assertIn('invalid pattern', text)
        self.assertIn('Pattern contains an ERROR node', text)

    def test_unknown_language_and_missing_file_are_tool_errors_with_stderr(self):
        os.environ['FAKE_AST_GREP_MODE'] = 'bad-lang'
        is_error, text = self.call({'pattern': 'x', 'lang': 'klingon'})
        self.assertTrue(is_error)
        self.assertIn("invalid value 'klingon'", text)
        os.environ['FAKE_AST_GREP_MODE'] = 'error'
        is_error, text = self.call({'pattern': 'x', 'lang': 'python'})
        self.assertTrue(is_error)
        self.assertIn('No such file', text)

    def test_non_json_output_is_a_tool_error(self):
        os.environ['FAKE_AST_GREP_MODE'] = 'bad-json'
        is_error, text = self.call({'pattern': 'x', 'lang': 'python'})
        self.assertTrue(is_error)
        self.assertIn('not JSON', text)

    def test_paths_outside_the_project_are_refused_before_any_process_runs(self):
        bad_paths = ['/etc/passwd', '../escape.py', 'src/../../escape.py', '..', 'src\\..\\..\\x']
        outside = self.tmp / 'outside.py'
        outside.write_text('bar(9)\n', encoding='utf-8')
        (self.project / 'link').symlink_to(outside)
        bad_paths.append('link')
        for path in bad_paths:
            with self.subTest(path=path):
                self.argv_file.unlink(missing_ok=True)
                is_error, text = self.call({'pattern': 'bar($A)', 'lang': 'python', 'paths': [path]})
                self.assertTrue(is_error)
                self.assertTrue(text.startswith('refused: '), text)
                self.assertFalse(self.argv_file.exists(), 'no ast-grep process for a refused path')

    def test_missing_paths_and_bad_argument_shapes_are_refused(self):
        self.assertTrue(self.call({'pattern': 'x', 'lang': 'python', 'paths': ['nope']})[0])
        for arguments in ({'lang': 'python'}, {'pattern': 'x'}, {'pattern': '', 'lang': 'python'},
                          {'pattern': 'x', 'lang': 'python', 'paths': 'src'},
                          {'pattern': 'x', 'lang': 'python', 'rewrite': 'y'}):
            with self.subTest(arguments=arguments):
                is_error, text = self.call(arguments)
                self.assertTrue(is_error)
                self.assertTrue(text.startswith('refused: '), text)

    def test_missing_caller_identity_is_refused_before_any_request(self):
        is_error, text = self.call({'pattern': 'x', 'lang': 'python'}, caller=None)
        self.assertTrue(is_error)
        self.assertIn('no calling session identity', text)

    def test_search_runs_in_the_callers_own_project_only(self):
        # The tool has no project argument: a caller in another project searches that project, never this one.
        other = self.tmp / 'elsewhere'
        other.mkdir()
        self.api.sessions[OTHER_PROJECT_CALLER] = session(OTHER_PROJECT_CALLER, directory=str(other))
        is_error, text = self.call({'pattern': 'bar($A)', 'lang': 'python'}, caller=OTHER_PROJECT_CALLER)
        self.assertFalse(is_error, text)
        self.assertEqual(os.path.realpath(self.recorded_argv()['cwd']), os.path.realpath(other))

    def test_timeout_kills_the_search_and_reports_a_tool_error(self):
        os.environ['FAKE_AST_GREP_MODE'] = 'hang'
        with mock.patch.object(agt, 'TIMEOUT_SECONDS', 0.5):
            is_error, text = self.call({'pattern': 'bar($A)', 'lang': 'python'})
        self.assertTrue(is_error)
        self.assertIn('timed out', text)

    def test_matches_survive_eof_followed_by_a_slow_normal_exit(self):
        os.environ['FAKE_AST_GREP_MODE'] = 'eof-then-slow-exit'
        is_error, text = self.call({'pattern': 'bar($A)', 'lang': 'python'})
        self.assertFalse(is_error, text)
        self.assertEqual(text.splitlines(), ['src/a.py:1: bar(1)', '1 match in 1 file'])

    def test_early_exit_after_bad_json_kills_the_child_and_returns_within_the_bound(self):
        # A non-JSON line stops the read loop while the child lingers; the run must still end within the bound.
        os.environ['FAKE_AST_GREP_MODE'] = 'hang-after-junk'
        with mock.patch.object(agt, 'TIMEOUT_SECONDS', 1):
            started = time.monotonic()
            is_error, text = self.call({'pattern': 'bar($A)', 'lang': 'python'})
            elapsed = time.monotonic() - started
        self.assertTrue(is_error)
        self.assertIn('not JSON', text)
        self.assertLess(elapsed, 15)

    def test_match_cap_truncates_and_says_so(self):
        os.environ['FAKE_AST_GREP_MODE'] = 'many'
        is_error, text = self.call({'pattern': 'bar($A)', 'lang': 'python'})
        self.assertFalse(is_error, text)
        lines = text.splitlines()
        self.assertEqual(len(lines) - 1, agt.MAX_MATCHES)
        self.assertIn('truncated', lines[-1])


class MissingBinaryTest(unittest.TestCase):
    def test_the_real_binary_lookup_names_the_install_command_when_the_package_is_absent(self):
        # A root with the real lock and its license files, but no installed package: the "not installed" branch.
        root = Path(tempfile.mkdtemp(prefix='ast-grep-root-'))
        self.addCleanup(shutil.rmtree, root, True)
        shutil.copy(mr.ROOT / mr.LOCK_NAME, root / mr.LOCK_NAME)
        (root / 'licenses').mkdir()
        for name in mr.COMPONENTS:
            shutil.copy(mr.ROOT / 'licenses' / f'{name}.txt', root / 'licenses' / f'{name}.txt')
        with mock.patch.object(mr, 'ROOT', root):
            with self.assertRaises(tt.RuntimeFault) as caught:
                agt._binary()
        self.assertIn('ast-grep is not installed', str(caught.exception))
        self.assertIn('python3 managed_runtime.py runtime install', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
