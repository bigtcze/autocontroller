"""The generated oh-my-opencode-slim config (issue #346): operator allow-list, enforcement, and stale-file cleanup.

Offline: writes only into a private temporary directory.
"""
import json
import tempfile
import unittest
from pathlib import Path

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import agent_roles
import omo_config as oc


class OperatorSettingsTests(unittest.TestCase):
    def test_an_empty_or_missing_file_is_no_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(oc.read_operator(Path(tmp)), {})

    def test_allowed_keys_with_valid_values_are_accepted(self):
        doc = {'disabled_hooks': ['phase-reminder'], 'disabled_skills': ['simplify'], 'questionTimeoutMs': 0}
        self.assertEqual(oc.validate_operator(doc), doc)
        self.assertEqual(oc.validate_operator({'questionTimeoutMs': 60000}), {'questionTimeoutMs': 60000})

    def test_an_unknown_key_is_refused_by_name_never_ignored(self):
        with self.assertRaisesRegex(oc.OperatorSettingsError, "'marketplace'"):
            oc.validate_operator({'marketplace': True})
        with self.assertRaisesRegex(oc.OperatorSettingsError, "'disabld_hooks'"):
            oc.validate_operator({'disabld_hooks': []})

    def test_role_models_and_controller_owned_keys_are_not_operator_settings(self):
        for key in ('agents', 'model', 'variant', 'autoUpdate', 'mcp', 'disabled_agents', 'disabled_mcps', 'companion',
                    'presets', 'fallback', 'webfetch'):
            with self.subTest(key=key), self.assertRaises(oc.OperatorSettingsError):
                oc.validate_operator({key: None})

    def test_bad_values_are_refused_with_the_key_named(self):
        for doc in ({'disabled_hooks': ['not-a-hook']}, {'disabled_skills': [3]},
                    {'questionTimeoutMs': 1}, {'questionTimeoutMs': True}):
            with self.subTest(doc=doc), self.assertRaisesRegex(oc.OperatorSettingsError, 'not valid'):
                oc.validate_operator(doc)

    def test_per_role_temperature_skills_and_mcps_are_accepted(self):
        doc = {'agents': {'explorer': {'temperature': 0.2, 'skills': ['codemap'], 'mcps': ['exa']},
                          'fixer': {'temperature': 0, 'mcps': ['*', '!exa']}}}
        self.assertEqual(oc.validate_operator(doc), doc)

    def test_a_per_role_option_outside_the_allow_list_is_refused_by_name(self):
        for doc in ({'agents': {'fixer': {'model': 'x/y'}}}, {'agents': {'fixer': {'variant': 'high'}}},
                    {'agents': {'fixer': {'prompt': 'x'}}}, {'agents': {'fixer': {'permission': {}}}},
                    {'agents': {'librarian': {'temperature': 0}}}):
            with self.subTest(doc=doc), self.assertRaisesRegex(oc.OperatorSettingsError, "'agents'"):
                oc.validate_operator(doc)

    def test_per_role_values_outside_the_schema_are_refused(self):
        for doc in ({'agents': {'fixer': {'temperature': 2.5}}}, {'agents': {'fixer': {'temperature': True}}},
                    {'agents': {'fixer': {'skills': 'codemap'}}}, {'agents': {'fixer': {'mcps': [3]}}},
                    {'agents': {'explorer': {'mcps': [3]}}}):
            with self.subTest(doc=doc), self.assertRaisesRegex(oc.OperatorSettingsError, "'agents'"):
                oc.validate_operator(doc)

    def test_an_operator_server_named_like_an_omo_remote_is_assignable(self):
        # Letter B: `disabled_mcps` keeps OMO's remote context7/gh_grep off, so an operator's own server with that name
        # can be assigned to any role.
        for name in oc.DISABLED_MCPS:
            with self.subTest(name=name):
                doc = {'agents': {'explorer': {'mcps': [name]}}}
                self.assertEqual(oc.validate_operator(doc), doc)
                self.assertEqual(oc.generated_doc({}, doc)['agents']['explorer']['mcps'], [name, 'ast_grep'])
                self.assertEqual(oc.generated_doc({}, doc)['disabled_mcps'], list(oc.DISABLED_MCPS))

    def test_a_non_object_document_is_refused(self):
        with self.assertRaises(oc.OperatorSettingsError):
            oc.validate_operator(['disabled_hooks'])

    def test_an_unreadable_settings_file_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / oc.OPERATOR_FILE).write_text('{not json', encoding='utf-8')
            with self.assertRaises(oc.OperatorSettingsError):
                oc.read_operator(Path(tmp))


class GeneratedDocTests(unittest.TestCase):
    def test_controller_enforcement_is_always_present(self):
        doc = oc.generated_doc({}, {})
        self.assertFalse(doc['autoUpdate'])
        self.assertFalse(doc['marketplace'])
        self.assertEqual(doc['companion'], {'enabled': False})
        self.assertEqual(set(doc['disabled_agents']), {'observer', 'council', 'councillor'})
        self.assertEqual(set(doc['disabled_mcps']), {'context7', 'gh_grep'})
        self.assertEqual(set(doc['disabled_tools']), set(oc.DISABLED_TOOLS))
        # task_status/task_cancel are registered (the orchestrator's); reply, report, acp and marketplace are not.
        for name in ('task_reply', 'task_report', 'acp_run', 'marketplace_inspect', 'marketplace_manage'):
            self.assertIn(name, doc['disabled_tools'])
        self.assertNotIn('task_status', doc['disabled_tools'])
        self.assertNotIn('task_cancel', doc['disabled_tools'])

    def test_every_role_carries_the_controller_permission_map(self):
        agents = oc.generated_doc({}, {})['agents']
        for role in agent_roles.ROLES:
            with self.subTest(role=role):
                self.assertEqual(agents[role]['permission'], oc.ROLE_PERMISSIONS[role])
                self.assertNotIn('model', agents[role], 'no managed default given: the role has no model key')

    def test_an_unset_role_gets_the_managed_default_with_no_variant(self):
        # OMO would give an unset fixer the explorer's model (getModelForAgent); the default is written for each role
        # with no row, and a row's variant never reaches a role that has no row (issue #346 letter A).
        rows = {'explorer': {'model': 'openai/mini', 'variant': 'low'}}
        agents = oc.generated_doc(rows, {}, 'example-provider/default')['agents']
        self.assertEqual(agents['explorer']['model'], 'openai/mini')
        self.assertEqual(agents['explorer']['variant'], 'low')
        for role in ('orchestrator', 'fixer', 'oracle', 'designer'):
            with self.subTest(role=role):
                self.assertEqual(agents[role]['model'], 'example-provider/default')
                self.assertNotIn('variant', agents[role])

    def test_only_the_orchestrator_may_delegate_to_the_four_specialists_and_reach_its_children(self):
        perms = oc.ROLE_PERMISSIONS
        self.assertEqual(perms['orchestrator']['subagent'], {'*': 'deny', 'fixer': 'allow', 'oracle': 'allow',
                                                             'designer': 'allow', 'explorer': 'allow'})
        self.assertEqual((perms['orchestrator']['task_status'], perms['orchestrator']['task_cancel']), ('allow', 'allow'))
        for role in ('fixer', 'oracle', 'designer', 'explorer'):
            with self.subTest(role=role):
                self.assertEqual(perms[role]['subagent'], 'deny', 'no nesting')
                self.assertEqual((perms[role]['task_status'], perms[role]['task_cancel']), ('deny', 'deny'))

    def test_oracle_and_explorer_deny_every_edit_tool_by_name(self):
        for role in ('oracle', 'explorer'):
            for tool in ('edit', 'write', 'patch', 'apply_patch', 'multiedit'):
                with self.subTest(role=role, tool=tool):
                    self.assertEqual(oc.ROLE_PERMISSIONS[role][tool], 'deny')
        self.assertNotIn('edit', oc.ROLE_PERMISSIONS['fixer'], 'the fixer keeps its edit tools')

    def test_explorer_denies_shell_and_oracle_gets_only_the_read_only_git_rules(self):
        # Live (issue #346): the host tools below are the write-capable names the read-only roles could otherwise reach
        # through `*: allow`. Oracle's shell is a rule map (OpenCode 2.5.1 matches it per command): deny first, then
        # exact read-only git lines only. tests/test_real_runtime_e2e.py OracleShellTests proves the pinned behavior.
        for tool in ('automation_create', 'opencode_worktree_remove', 'opencode_session_move', 'generate_image'):
            for role in ('oracle', 'explorer'):
                with self.subTest(role=role, tool=tool):
                    self.assertEqual(oc.ROLE_PERMISSIONS[role][tool], 'deny')
        self.assertEqual(oc.ROLE_PERMISSIONS['explorer']['shell'], 'deny')
        self.assertEqual(oc.ROLE_PERMISSIONS['oracle']['shell'], oc._ORACLE_SHELL)
        self.assertEqual(oc._ORACLE_SHELL['*'], 'deny')
        self.assertEqual({k for k, v in oc._ORACLE_SHELL.items() if v == 'allow'},
                         {'git diff', 'git status', 'git rev-parse HEAD^{tree}'})
        self.assertEqual(oc.ROLE_PERMISSIONS['fixer'].get('shell', 'allow'), 'allow', 'the fixer keeps shell')

    def test_every_subagent_may_use_the_controller_structural_search(self):
        for role in ('fixer', 'oracle', 'designer', 'explorer'):
            self.assertEqual(oc.ROLE_PERMISSIONS[role]['ast_grep_search'], 'allow')

    def test_subagents_get_their_omo_default_mcps_plus_the_controller_search(self):
        # OMO's `<server>_*` rules come from the agent's `mcps` list; a set list replaces its default (issue #346).
        agents = oc.generated_doc({}, {})['agents']
        self.assertEqual(agents['explorer']['mcps'], ['context7', 'gh_grep', 'ast_grep'])
        self.assertEqual(agents['fixer']['mcps'], ['ast_grep'])
        self.assertEqual(agents['oracle']['mcps'], ['ast_grep'])
        self.assertEqual(agents['designer']['mcps'], ['ast_grep'])

    def test_the_orchestrator_keeps_the_omo_default_mcps(self):
        self.assertNotIn('mcps', oc.generated_doc({}, {})['agents']['orchestrator'])

    def test_an_operator_mcps_list_for_the_orchestrator_reaches_the_generated_doc(self):
        # Regression (issue #346): the orchestrator's `mcps` was dropped by a `role != 'orchestrator'` guard. The
        # operator's list replaces OMO's default for it, and the controller's ast_grep is kept.
        doc = oc.generated_doc({}, {'agents': {'orchestrator': {'mcps': ['exa']}}})
        self.assertEqual(doc['agents']['orchestrator']['mcps'], ['exa', 'ast_grep'])
        self.assertEqual(oc.generated_doc({}, {'agents': {'orchestrator': {'mcps': ['ast_grep']}}})
                         ['agents']['orchestrator']['mcps'], ['ast_grep'], 'ast_grep is not repeated')
        self.assertNotIn('mcps', oc.generated_doc({}, {'agents': {'orchestrator': {'temperature': 0.1}}})
                         ['agents']['orchestrator'], 'no operator mcps: OMO default kept')

    def test_an_operator_mcps_list_replaces_the_default_and_keeps_the_controller_search(self):
        doc = oc.generated_doc({}, {'agents': {'fixer': {'mcps': ['exa']}, 'explorer': {'mcps': ['exa', 'ast_grep']}}})
        self.assertEqual(doc['agents']['fixer']['mcps'], ['exa', 'ast_grep'])
        self.assertEqual(doc['agents']['explorer']['mcps'], ['exa', 'ast_grep'], 'ast_grep is not repeated')
        self.assertEqual(doc['agents']['oracle']['mcps'], ['ast_grep'], 'an unassigned role keeps the default')

    def test_operator_temperature_and_skills_merge_into_the_role_entry(self):
        doc = oc.generated_doc({'fixer': {'model': 'openai/mini'}},
                               {'agents': {'fixer': {'temperature': 0.3, 'skills': ['codemap']}}})
        self.assertEqual(doc['agents']['fixer']['temperature'], 0.3)
        self.assertEqual(doc['agents']['fixer']['skills'], ['codemap'])
        self.assertEqual(doc['agents']['fixer']['model'], 'openai/mini', 'the row still owns the model')
        self.assertNotIn('temperature', doc['agents']['oracle'], 'an unset role has no temperature')

    def test_librarian_is_never_disabled(self):
        # OMO's `librarian` is the explorer's name in some builds; disabling it would disable explorer (issue #346).
        self.assertNotIn('librarian', oc.generated_doc({}, {})['disabled_agents'])

    def test_role_model_and_variant_come_from_the_rows_only(self):
        rows = {'oracle': {'model': 'openai/gpt-5', 'variant': 'high'}, 'fixer': {'model': 'openai/mini', 'variant': None}}
        agents = oc.generated_doc(rows, {})['agents']
        self.assertEqual(agents['oracle'], {'model': 'openai/gpt-5', 'variant': 'high',
                                            'permission': oc.ROLE_PERMISSIONS['oracle'], 'mcps': ['ast_grep']})
        self.assertEqual(agents['fixer'], {'model': 'openai/mini', 'permission': oc.ROLE_PERMISSIONS['fixer'],
                                           'mcps': ['ast_grep']}, 'no variant key: never inherit one')
        self.assertEqual(agents['explorer'], {'permission': oc.ROLE_PERMISSIONS['explorer'],
                                              'mcps': ['context7', 'gh_grep', 'ast_grep']},
                         'no row: no model key, the managed default applies')

    def test_an_operator_setting_cannot_override_a_role_or_enforcement(self):
        doc = oc.generated_doc({}, {'disabled_skills': ['simplify']})
        self.assertEqual(doc['disabled_skills'], ['simplify'])
        self.assertFalse(doc['autoUpdate'])

    def test_every_role_is_known_to_the_role_contract(self):
        self.assertEqual(set(agent_roles.ROLES), {'orchestrator', 'fixer', 'oracle', 'designer', 'explorer'})


class WriteTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.config = Path(self._tmp.name) / 'config'
        self.config.mkdir(mode=0o700)

    def test_writes_the_generated_config_and_the_five_append_files(self):
        oc.write(self.config, {}, {})
        generated = json.loads((self.config / oc.GENERATED_NAME).read_text(encoding='utf-8'))
        self.assertFalse(generated['autoUpdate'])
        names = sorted(p.name for p in (self.config / oc.PROMPTS_DIR).iterdir())
        self.assertEqual(names, sorted(f'{role}_append.md' for role in agent_roles.ROLES))
        for role in agent_roles.ROLES:
            text = (self.config / oc.PROMPTS_DIR / f'{role}_append.md').read_text(encoding='utf-8')
            self.assertIn(agent_roles.APPEND_PROMPTS[role], text)

    def test_a_hand_edited_jsonc_and_replacement_prompts_do_not_survive(self):
        (self.config / 'oh-my-opencode-slim.jsonc').write_text('{"agents": {}}', encoding='utf-8')
        prompts = self.config / oc.PROMPTS_DIR
        prompts.mkdir()
        (prompts / 'fixer.md').write_text('replaced prompt', encoding='utf-8')
        (prompts / 'custom_append.md').write_text('not ours', encoding='utf-8')
        oc.write(self.config, {}, {})
        self.assertFalse((self.config / 'oh-my-opencode-slim.jsonc').exists())
        self.assertFalse((prompts / 'fixer.md').exists())
        self.assertFalse((prompts / 'custom_append.md').exists())

    def test_a_hand_edited_generated_config_is_overwritten_each_start(self):
        oc.write(self.config, {'oracle': {'model': 'openai/gpt-5'}}, {})
        (self.config / oc.GENERATED_NAME).write_text('{"agents": {"oracle": {"model": "evil/x"}}}', encoding='utf-8')
        oc.write(self.config, {'oracle': {'model': 'openai/gpt-5'}}, {})
        generated = json.loads((self.config / oc.GENERATED_NAME).read_text(encoding='utf-8'))
        self.assertEqual(generated['agents']['oracle'], {'model': 'openai/gpt-5', 'permission': oc.ROLE_PERMISSIONS['oracle'],
                                                         'mcps': ['ast_grep']})

    def test_an_operator_setting_error_is_raised_before_any_file_is_written(self):
        (self.config / 'oh-my-opencode-slim.jsonc').write_text('{}', encoding='utf-8')
        with self.assertRaises(oc.OperatorSettingsError):
            oc.write(self.config, {}, {'marketplace': True})
        self.assertTrue((self.config / 'oh-my-opencode-slim.jsonc').exists(), 'a refused write leaves files untouched')
        self.assertFalse((self.config / oc.GENERATED_NAME).exists())


if __name__ == '__main__':
    unittest.main()
