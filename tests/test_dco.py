"""DCO sign-off helpers (dco.py) against real temporary Git repositories.

Each test runs with its own HOME and no global or system Git config, and without the GIT_* identity variables the
offline runner exports, so the results do not depend on the developer's or the runner's identity.
"""
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import dco

RENOVATE_BLOCK = 'Co-authored-by: renovate[bot] <29139614+renovate[bot]@users.noreply.github.com>\n'
OPERATOR = 'Example Operator <operator@example.invalid>'
IDENTITY_VARS = ('GIT_AUTHOR_NAME', 'GIT_AUTHOR_EMAIL', 'GIT_COMMITTER_NAME', 'GIT_COMMITTER_EMAIL',
                 'EMAIL', 'GIT_COMMITTER_DATE', 'GIT_AUTHOR_DATE')


def git(repo, *args, input=None):
    return subprocess.run(['git', '-C', str(repo), *args], input=input, text=True, capture_output=True,
                          check=True).stdout


class RepoCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name) / 'home'
        home.mkdir()
        self.env_patch = unittest.mock.patch.dict(os.environ, {'HOME': str(home), 'GIT_CONFIG_GLOBAL': os.devnull,
                                                               'GIT_CONFIG_NOSYSTEM': '1'})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        for name in IDENTITY_VARS:
            os.environ.pop(name, None)
        self.repo = Path(tmp.name) / 'checkout'
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
        git(self.repo, 'config', 'user.name', 'Example Operator')
        git(self.repo, 'config', 'user.email', 'operator@example.invalid')


class OperatorIdentity(RepoCase):
    def test_configured_identity_is_name_and_email_without_timestamp(self):
        self.assertEqual(dco.operator_identity(self.repo), OPERATOR)

    def test_missing_or_empty_email_fails_closed_and_names_the_checkout(self):
        # Git itself accepts an explicitly empty email and would sign as `Example Operator <>`.
        for change in (('--unset', 'user.email'), ('user.email', '')):
            with self.subTest(change=change):
                git(self.repo, 'config', *change)
                with self.assertRaises(dco.DcoError) as ctx:
                    dco.operator_identity(self.repo)
                self.assertIn(str(self.repo), str(ctx.exception))
                self.assertIn('user.name and user.email', str(ctx.exception))

    def test_environment_identity_is_used_when_configured_by_git(self):
        git(self.repo, 'config', '--unset', 'user.email')
        git(self.repo, 'config', '--unset', 'user.name')
        os.environ['GIT_COMMITTER_NAME'] = 'Env Operator'
        os.environ['GIT_COMMITTER_EMAIL'] = 'env@example.invalid'
        self.assertEqual(dco.operator_identity(self.repo), 'Env Operator <env@example.invalid>')


class SignoffExtraction(RepoCase):
    def test_keeps_only_signed_off_by_in_order_case_insensitively(self):
        message = 'feat: x\n\nbody\n\nSigned-off-by: A <a@x>\n' + RENOVATE_BLOCK + 'signed-off-by: B <b@x>\n'
        self.assertEqual(dco.signoffs(message), ['A <a@x>', 'B <b@x>'])

    def test_signoff_followed_by_prose_is_still_a_signoff(self):
        self.assertEqual(dco.signoffs('one\n\nSigned-off-by: Mid <mid@x>\n\nprose after it\n'), ['Mid <mid@x>'])

    def test_spacing_variants_do_not_lose_a_contributor(self):
        self.assertEqual(dco.signoffs('x\n\nSigned-off-by: A <a@x> \nSigned-off-by:B <b@x>\r\n'), ['A <a@x>', 'B <b@x>'])

    def test_long_whitespace_run_is_scanned_without_backtracking(self):
        # In a child process with a timeout: a backtracking pattern would hold the GIL here for hours.
        code = "import dco; print(dco.signoffs('Signed-off-by:' + ' ' * 50000 + 'x'))"
        proc = subprocess.run([sys.executable, '-c', code], cwd=Path(dco.__file__).parent, text=True,
                              capture_output=True, timeout=20, check=True)
        self.assertEqual(proc.stdout, '[]\n')

    def test_message_without_trailers_has_none(self):
        self.assertEqual(dco.signoffs('just a title\n'), [])

    def test_prose_indented_and_quoted_lines_are_not_signoffs(self):
        for text in ('Signed-off-by: trailers are now added by a hook\n',
                     '    Signed-off-by: Quoted <q@x>\n',
                     '> Signed-off-by: Quoted <q@x>\n',
                     'Signed-off-by: <nobody@x>\n',
                     'Signed-off-by: A <a@x> trailing words\n',
                     'Signed-off-by: No Address\n'):
            with self.subTest(text=text):
                self.assertEqual(dco.signoffs(text), [])

    def test_prose_line_is_not_copied_into_a_squash_body(self):
        message = 'feat: x\n\nSigned-off-by: trailers are now added by a hook\nSigned-off-by: Real <r@x>\n'
        body = dco.merge_body(self.repo, default_body='', commit_messages=[message], operator=OPERATOR)
        self.assertEqual(body, f'Signed-off-by: Real <r@x>\nSigned-off-by: {OPERATOR}\n')


class InstallFailure(RepoCase):
    def test_unwritable_hooks_directory_is_a_dco_error_not_an_oserror(self):
        # Deterministic fault, independent of the user's privileges: the tempfile step fails with PermissionError.
        with unittest.mock.patch.object(dco.tempfile, 'mkstemp', side_effect=PermissionError(13, 'denied')):
            with self.assertRaises(dco.DcoError) as ctx:
                dco.install_commit_hook(self.repo)
        self.assertIn('cannot write the commit hook', str(ctx.exception))
        self.assertIn('denied', str(ctx.exception))
        self.assertFalse((self.repo / '.git' / 'hooks' / 'prepare-commit-msg').exists())


class MergeBody(RepoCase):
    def test_renovate_co_authored_block_stays_in_one_trailer_block_with_the_operator(self):
        body = dco.merge_body(self.repo, default_body=RENOVATE_BLOCK, commit_messages=['chore: deps\n'],
                              operator=OPERATOR)
        self.assertEqual(body, RENOVATE_BLOCK + f'Signed-off-by: {OPERATOR}\n')

    def test_contributors_are_kept_in_commit_order_with_the_operator_last(self):
        messages = ['feat: a\n\nSigned-off-by: First <first@x>\n',
                    'fix: b\n\nbody\n\nSigned-off-by: Second <second@x>\nSigned-off-by: First <first@x>\n']
        body = dco.merge_body(self.repo, default_body='', commit_messages=messages, operator=OPERATOR)
        self.assertEqual(body, 'Signed-off-by: First <first@x>\nSigned-off-by: Second <second@x>\n'
                               f'Signed-off-by: {OPERATOR}\n')

    def test_an_existing_operator_signoff_is_not_duplicated_and_stays_last(self):
        messages = [f'feat: a\n\nSigned-off-by: {OPERATOR}\n', 'fix: b\n\nSigned-off-by: Other <o@x>\n']
        body = dco.merge_body(self.repo, default_body='', commit_messages=messages, operator=OPERATOR)
        self.assertEqual(body, f'Signed-off-by: Other <o@x>\nSigned-off-by: {OPERATOR}\n')

    def test_signoffs_in_the_middle_of_a_multi_commit_squash_body_are_kept(self):
        default = 'Squash body first paragraph.\n\nSecond paragraph.\n'
        messages = ['one\n\nSigned-off-by: Mid <mid@x>\n\nTrailing prose after the sign-off\n']
        body = dco.merge_body(self.repo, default_body=default, commit_messages=messages, operator=OPERATOR)
        self.assertIn('Signed-off-by: Mid <mid@x>', body)
        self.assertTrue(body.startswith('Squash body first paragraph.'))
        self.assertTrue(body.endswith(f'Signed-off-by: {OPERATOR}\n'))

    def test_empty_default_body_gives_only_trailers(self):
        body = dco.merge_body(self.repo, default_body='', commit_messages=['x\n'], operator=OPERATOR)
        self.assertEqual(body, f'Signed-off-by: {OPERATOR}\n')

    def test_idempotent_when_its_own_output_is_fed_back(self):
        messages = ['feat: a\n\nSigned-off-by: First <first@x>\n']
        once = dco.merge_body(self.repo, default_body=RENOVATE_BLOCK, commit_messages=messages, operator=OPERATOR)
        twice = dco.merge_body(self.repo, default_body=once, commit_messages=messages, operator=OPERATOR)
        self.assertEqual(twice, once)

    def test_operator_body_adds_only_the_operator(self):
        body = dco.operator_body(self.repo, default_body=RENOVATE_BLOCK, operator=OPERATOR)
        self.assertEqual(body, RENOVATE_BLOCK + f'Signed-off-by: {OPERATOR}\n')
        self.assertEqual(dco.operator_body(self.repo, default_body=body, operator=OPERATOR), body)


class CommitHook(RepoCase):
    def hook(self):
        return self.repo / '.git' / 'hooks' / 'prepare-commit-msg'

    def commit(self, *args, message='feat: change'):
        (self.repo / 'f.txt').write_text(message, encoding='utf-8')
        git(self.repo, 'add', 'f.txt')
        git(self.repo, 'commit', '-q', *args, '-m', message)
        return git(self.repo, 'log', '-1', '--format=%B')

    def test_install_writes_an_executable_managed_hook_and_is_idempotent(self):
        self.assertEqual(dco.install_commit_hook(self.repo), 'installed')
        self.assertEqual(stat.S_IMODE(self.hook().stat().st_mode), 0o755)
        self.assertEqual(dco.install_commit_hook(self.repo), 'current')

    def test_refresh_replaces_only_our_own_outdated_hook(self):
        dco.install_commit_hook(self.repo)
        self.hook().write_text('#!/bin/sh\n' + dco.HOOK_MARKER + '\necho old\n', encoding='utf-8')
        self.assertEqual(dco.install_commit_hook(self.repo), 'refreshed')
        self.assertEqual(self.hook().read_text(encoding='utf-8'), dco.hook_text())

    def test_hook_adds_one_signoff_with_and_without_s(self):
        dco.install_commit_hook(self.repo)
        self.assertEqual(self.commit().count(f'Signed-off-by: {OPERATOR}'), 1)
        self.assertEqual(self.commit('-s', message='fix: again').count(f'Signed-off-by: {OPERATOR}'), 1)

    def test_hook_runs_on_no_verify_and_on_amend_without_duplicates(self):
        dco.install_commit_hook(self.repo)
        self.assertEqual(self.commit('--no-verify', message='chore: skip').count('Signed-off-by:'), 1)
        git(self.repo, 'commit', '-q', '--amend', '--no-edit')
        self.assertEqual(git(self.repo, 'log', '-1', '--format=%B').count('Signed-off-by:'), 1)

    def test_hook_refuses_to_sign_without_identity_and_leaves_the_message_alone(self):
        dco.install_commit_hook(self.repo)
        message = self.repo / 'MSG'
        message.write_text('subject\n', encoding='utf-8')
        for change in (('user.email', ''), ('--unset', 'user.email')):
            with self.subTest(change=change):
                git(self.repo, 'config', *change)
                proc = subprocess.run(['sh', str(self.hook()), str(message)], cwd=self.repo, text=True,
                                      capture_output=True, env=dict(os.environ))
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn('set user.name and user.email', proc.stderr)
                self.assertEqual(message.read_text(encoding='utf-8'), 'subject\n')

    def test_foreign_hook_is_left_untouched(self):
        self.hook().parent.mkdir(parents=True, exist_ok=True)
        self.hook().write_text('#!/bin/sh\necho foreign\n', encoding='utf-8')
        self.hook().chmod(0o700)
        self.assertTrue(dco.install_commit_hook(self.repo).startswith('skipped:'))
        self.assertEqual(self.hook().read_text(encoding='utf-8'), '#!/bin/sh\necho foreign\n')

    def test_core_hookspath_is_left_untouched(self):
        git(self.repo, 'config', 'core.hooksPath', str(self.repo / 'custom-hooks'))
        self.assertTrue(dco.install_commit_hook(self.repo).startswith('skipped:'))
        self.assertFalse(self.hook().exists())
        self.assertFalse((self.repo / 'custom-hooks').exists())


if __name__ == '__main__':
    unittest.main()
