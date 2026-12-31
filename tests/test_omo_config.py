"""The generated oh-my-opencode-slim config (issue #346): operator allow-list, enforcement, and stale-file cleanup.

Offline: writes only into a private temporary directory.
"""
import json
import re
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
        doc = {'disabled_hooks': ['phase-reminder'], 'disabled_skills': ['simplify']}
        self.assertEqual(oc.validate_operator(doc), doc)
        self.assertEqual(oc.validate_operator({'disabled_hooks': []}), {'disabled_hooks': []})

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
        for doc in ({'disabled_hooks': ['not-a-hook']}, {'disabled_skills': [3]}, {'disabled_skills': 'simplify'}):
            with self.subTest(doc=doc), self.assertRaisesRegex(oc.OperatorSettingsError, 'not valid'):
                oc.validate_operator(doc)

    def test_the_question_timeout_is_not_an_operator_setting(self):
        # OMO 3.0.9 reads questionTimeoutMs only in its TUI plugin (tui-impl), which the headless controller never loads,
        # so the key would change nothing. It is refused by name like any other unknown key.
        with self.assertRaisesRegex(oc.OperatorSettingsError, "'questionTimeoutMs'"):
            oc.validate_operator({'questionTimeoutMs': 0})

    def test_per_role_temperature_skills_and_mcps_are_accepted(self):
        doc = {'agents': {'explorer': {'temperature': 0.2, 'skills': ['codemap'], 'mcps': ['exa']},
                          'fixer': {'temperature': 0, 'mcps': ['*', '!exa']}}}
        self.assertEqual(oc.validate_operator(doc), doc)

    def test_a_per_role_option_outside_the_allow_list_is_refused_by_name(self):
        # Item 8: the refusal names the field as agents.<role>.<key>, so the operator sees which value to fix.
        for doc, field in (({'agents': {'fixer': {'model': 'x/y'}}}, 'agents.fixer.model'),
                           ({'agents': {'fixer': {'variant': 'high'}}}, 'agents.fixer.variant'),
                           ({'agents': {'fixer': {'prompt': 'x'}}}, 'agents.fixer.prompt'),
                           ({'agents': {'fixer': {'permission': {}}}}, 'agents.fixer.permission'),
                           ({'agents': {'librarian': {'temperature': 0}}}, 'agents.librarian')):
            with self.subTest(doc=doc), self.assertRaisesRegex(oc.OperatorSettingsError, re.escape(field)):
                oc.validate_operator(doc)

    def test_per_role_values_outside_the_schema_are_refused_naming_the_field(self):
        for doc, field in (({'agents': {'fixer': {'temperature': 2.5}}}, 'agents.fixer.temperature'),
                           ({'agents': {'fixer': {'temperature': True}}}, 'agents.fixer.temperature'),
                           ({'agents': {'fixer': {'skills': 'codemap'}}}, 'agents.fixer.skills'),
                           ({'agents': {'fixer': {'mcps': [3]}}}, 'agents.fixer.mcps'),
                           ({'agents': {'explorer': {'mcps': [3]}}}, 'agents.explorer.mcps')):
            with self.subTest(doc=doc), self.assertRaisesRegex(oc.OperatorSettingsError, re.escape(field)):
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

    def test_a_deny_of_the_controller_search_is_refused_by_name(self):
        # Item 5: OMO's parseList drops a denied name even when it is also allowed, and `!*` denies every name.
        for mcps in (['!ast_grep'], ['*', '!ast_grep'], ['!*'], ['context7', '!ast_grep'], ['*', '!*']):
            with self.subTest(mcps=mcps), self.assertRaisesRegex(oc.OperatorSettingsError, 'agents.explorer.mcps'):
                oc.validate_operator({'agents': {'explorer': {'mcps': mcps}}})

    def test_an_empty_skills_list_is_refused_because_omo_would_deny_every_skill(self):
        # Item 6: OMO's getSkillPermissionsForAgent takes `[]` as "no skills" and denies all of them, which the view
        # (OMO default) would not show. The refusal says what to write instead.
        with self.assertRaisesRegex(oc.OperatorSettingsError, 'agents.fixer.skills.*omit skills'):
            oc.validate_operator({'agents': {'fixer': {'skills': []}}})

    def test_an_empty_mcps_list_is_refused_and_ast_grep_alone_is_the_way_to_say_no_server(self):
        # `[]` and `["ast_grep"]` give a role the same servers (generated_doc appends the search to either), so `[]` only
        # made an empty editor field mean "none" when it means OMO's default. The one way to say "no server" is ast_grep.
        with self.assertRaisesRegex(oc.OperatorSettingsError, r'agents\.fixer\.mcps.*ast_grep'):
            oc.validate_operator({'agents': {'fixer': {'mcps': []}}})
        for doc in ({'agents': {'fixer': {'mcps': ['ast_grep']}}}, {'agents': {'fixer': {'mcps': ['*', '!exa']}}}):
            with self.subTest(doc=doc):
                oc.validate_operator(doc)
        self.assertEqual(oc.generated_doc({}, oc.validate_operator({'agents': {'fixer': {'mcps': ['ast_grep']}}}))
                         ['agents']['fixer']['mcps'], ['ast_grep'])

    def test_a_refusal_never_carries_an_absolute_path_in_its_detail(self):
        # Item 4: the web layer shows `detail`, which must not name the state directory.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / oc.OPERATOR_FILE
            path.mkdir()
            with self.assertRaises(oc.OperatorSettingsError) as caught:
                oc.read_operator(Path(tmp))
            self.assertNotIn(tmp, caught.exception.detail)
            self.assertIn('reset', caught.exception.detail)
            self.assertIn(tmp, str(caught.exception))
            path.rmdir()
            path.write_text('{not json', encoding='utf-8')
            with self.assertRaises(oc.OperatorSettingsError) as caught:
                oc.read_operator(Path(tmp))
            self.assertNotIn(tmp, caught.exception.detail)

    def test_an_unknown_mcp_name_is_reported_against_the_configured_servers(self):
        # Item 6: OMO's parseList keeps only the servers it knows, so a name outside them is silently dropped.
        doc = oc.validate_operator({'agents': {'explorer': {'mcps': ['docs', 'typo']}}})
        agents = oc.generated_doc({}, doc)['agents']
        warnings = oc.mcp_warnings(doc, {'docs'}, agents)
        self.assertEqual(list(warnings), ['explorer'])
        self.assertIn('typo', warnings['explorer'][0])
        self.assertNotIn('docs', warnings['explorer'][0])

    def test_a_configured_server_or_the_controller_search_is_not_reported(self):
        doc = oc.validate_operator({'agents': {'explorer': {'mcps': ['docs', 'ast_grep']}}})
        self.assertEqual(oc.mcp_warnings(doc, {'docs'}, oc.generated_doc({}, doc)['agents']), {})

    def test_an_operator_server_no_subagent_names_is_reported_once_and_is_clear_once_a_role_names_it(self):
        # Item 6: a subagent gets an operator server only when its effective mcps names it, so an unnamed server is
        # unreachable. OMO's own default servers (context7, gh_grep) are not operator servers and are not reported.
        doc = oc.validate_operator({})
        warnings = oc.mcp_warnings(doc, {'docs', 'ast_grep', 'context7', 'gh_grep'}, oc.generated_doc({}, doc)['agents'])
        self.assertEqual(list(warnings), [None])
        self.assertIn('docs', warnings[None][0])
        self.assertNotIn('context7', warnings[None][0])
        assigned = oc.validate_operator({'agents': {'fixer': {'mcps': ['docs']}}})
        self.assertEqual(oc.mcp_warnings(assigned, {'docs'}, oc.generated_doc({}, assigned)['agents']), {})

    def test_a_star_or_a_name_on_the_orchestrator_counts_as_reaching_a_subagent(self):
        # The orchestrator's `mcps` does not reach a subagent, and `*` on a subagent reaches every configured server.
        only_orchestrator = oc.validate_operator({'agents': {'orchestrator': {'mcps': ['docs']}}})
        self.assertIn(None, oc.mcp_warnings(only_orchestrator, {'docs'}, oc.generated_doc({}, only_orchestrator)['agents']))
        star = oc.validate_operator({'agents': {'explorer': {'mcps': ['*']}}})
        self.assertEqual(oc.mcp_warnings(star, {'docs'}, oc.generated_doc({}, star)['agents']), {})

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

    def test_oracle_keeps_shell_as_v201_gave_it_and_explorer_has_none(self):
        # Issue #346 (v2.0.1 parity): v2.0.1 READ_ONLY allowed `*`, so oracle keeps `shell` (set explicitly). The prompt
        # and the snapshot-tree check are the controls, not a sandbox. Explorer has no shell. The host write tools are
        # denied for both roles.
        self.assertEqual(oc.ROLE_PERMISSIONS['oracle']['shell'], 'allow')
        self.assertEqual(oc.ROLE_PERMISSIONS['explorer']['shell'], 'deny')
        for tool in ('automation_create', 'opencode_worktree_remove', 'opencode_session_move', 'generate_image'):
            for role in ('oracle', 'explorer'):
                with self.subTest(role=role, tool=tool):
                    self.assertEqual(oc.ROLE_PERMISSIONS[role][tool], 'deny')
        self.assertEqual(oc.ROLE_PERMISSIONS['fixer'].get('shell', 'allow'), 'allow', 'the fixer keeps shell')
        self.assertFalse(hasattr(oc, '_ORACLE_SHELL'), 'the exact-line allow-list is removed')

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
        self.base = Path(self._tmp.name)
        self.config = self.base / 'config'
        self.config.mkdir(mode=0o700)

    def test_writes_the_generated_config_and_the_five_append_files(self):
        oc.write(self.config, {}, {}, base=self.base)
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
        oc.write(self.config, {}, {}, base=self.base)
        self.assertFalse((self.config / 'oh-my-opencode-slim.jsonc').exists())
        self.assertFalse((prompts / 'fixer.md').exists())
        self.assertFalse((prompts / 'custom_append.md').exists())

    def test_an_override_in_the_xdg_config_dir_OMO_also_searches_is_removed(self):
        # Item 4: OMO reads $XDG_CONFIG_HOME/opencode as well as $OPENCODE_CONFIG_DIR (getConfigSearchDirs). The isolated
        # XDG dir is cleaned of OMO's override names, the operator's own file there is kept, and nothing is written there.
        with tempfile.TemporaryDirectory() as tmp:
            # The runtime base is the same tree the XDG dir lives under, so the containment check sees a real layout.
            xdg = Path(tmp) / 'home' / '.config' / 'opencode'
            (xdg / oc.PROMPTS_DIR).mkdir(parents=True)
            (xdg / 'oh-my-opencode-slim.jsonc').write_text('{"agents": {}}', encoding='utf-8')
            (xdg / oc.PROMPTS_DIR / 'fixer.md').write_text('replaced prompt', encoding='utf-8')
            (xdg / oc.PROMPTS_DIR / 'explore.md').write_text('legacy alias prompt', encoding='utf-8')
            (xdg / 'opencode.json').write_text('{"keep": true}', encoding='utf-8')
            managed = Path(tmp) / 'config'
            managed.mkdir(mode=0o700)
            oc.write(managed, {}, {}, search_dirs=(xdg,), base=Path(tmp))
            self.assertFalse((xdg / 'oh-my-opencode-slim.jsonc').exists())
            self.assertFalse((xdg / oc.PROMPTS_DIR / 'fixer.md').exists())
            self.assertFalse((xdg / oc.PROMPTS_DIR / 'explore.md').exists())
            self.assertEqual((xdg / 'opencode.json').read_text(encoding='utf-8'), '{"keep": true}')
            self.assertFalse((xdg / oc.GENERATED_NAME).exists(), 'nothing is written into the XDG dir')
            self.assertFalse((xdg / oc.PROMPTS_DIR / 'fixer_append.md').exists())

    def test_a_hand_edited_generated_config_is_overwritten_each_start(self):
        oc.write(self.config, {'oracle': {'model': 'openai/gpt-5'}}, {}, base=self.base)
        (self.config / oc.GENERATED_NAME).write_text('{"agents": {"oracle": {"model": "evil/x"}}}', encoding='utf-8')
        oc.write(self.config, {'oracle': {'model': 'openai/gpt-5'}}, {}, base=self.base)
        generated = json.loads((self.config / oc.GENERATED_NAME).read_text(encoding='utf-8'))
        self.assertEqual(generated['agents']['oracle'], {'model': 'openai/gpt-5', 'permission': oc.ROLE_PERMISSIONS['oracle'],
                                                         'mcps': ['ast_grep']})

    def test_a_symlinked_xdg_config_dir_cannot_delete_a_file_outside_the_runtime_base(self):
        # Item 1 (review): `home/.config` is a symlink to a directory outside the runtime state. The OMO override names
        # there must not be deleted through it, and the managed config dir must be left untouched.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / 'runtime'
            (base / 'home').mkdir(parents=True)
            (base / 'config').mkdir()
            outside = Path(tmp) / 'outside' / 'config'
            (outside / oc.PROMPTS_DIR).mkdir(parents=True)
            (outside / 'oh-my-opencode-slim.jsonc').write_text('{"keep": 1}', encoding='utf-8')
            (outside / oc.PROMPTS_DIR / 'fixer.md').write_text('keep me', encoding='utf-8')
            (base / 'home' / '.config').symlink_to(outside.parent)
            search = base / 'home' / '.config' / 'opencode'
            with self.assertRaises(oc.ConfigDirError) as ctx:
                oc.write(base / 'config', {}, {}, search_dirs=(search,), base=base)
            self.assertIn('symbolic link', str(ctx.exception))
            self.assertNotIn(tmp, str(ctx.exception), 'the detail names the path relative to the runtime base')
            self.assertEqual((outside / 'oh-my-opencode-slim.jsonc').read_text(encoding='utf-8'), '{"keep": 1}')
            self.assertEqual((outside / oc.PROMPTS_DIR / 'fixer.md').read_text(encoding='utf-8'), 'keep me')
            self.assertFalse((base / 'config' / oc.GENERATED_NAME).exists(), 'a refused write writes nothing')

    def test_a_symlinked_prompt_subdir_cannot_redirect_the_cleanup_or_the_append_write(self):
        # Item 1 (review): `oh-my-opencode-slim` inside the managed config (and the XDG dir) is a symlink to an outside
        # directory. Neither the cleanup nor the append write may follow it.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / 'runtime'
            managed = base / 'config'
            managed.mkdir(parents=True)
            outside = Path(tmp) / 'outside-prompts'
            outside.mkdir()
            (outside / 'fixer.md').write_text('keep me', encoding='utf-8')
            (outside / 'stray_append.md').write_text('keep me too', encoding='utf-8')
            (managed / oc.PROMPTS_DIR).symlink_to(outside, target_is_directory=True)
            with self.assertRaises(oc.ConfigDirError):
                oc.write(managed, {}, {}, base=base)
            self.assertEqual((outside / 'fixer.md').read_text(encoding='utf-8'), 'keep me')
            self.assertEqual((outside / 'stray_append.md').read_text(encoding='utf-8'), 'keep me too')
            self.assertEqual(sorted(p.name for p in outside.iterdir()), ['fixer.md', 'stray_append.md'])
            self.assertFalse((managed / oc.GENERATED_NAME).exists())

    def test_a_symlinked_xdg_prompt_subdir_is_refused_and_its_target_survives(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / 'runtime'
            managed = base / 'config'
            managed.mkdir(parents=True)
            xdg = base / 'home' / '.config' / 'opencode'
            xdg.mkdir(parents=True)
            outside = Path(tmp) / 'outside-prompts'
            outside.mkdir()
            (outside / 'explore.md').write_text('keep me', encoding='utf-8')
            (xdg / oc.PROMPTS_DIR).symlink_to(outside, target_is_directory=True)
            with self.assertRaises(oc.ConfigDirError):
                oc.write(managed, {}, {}, search_dirs=(xdg,), base=base)
            self.assertEqual((outside / 'explore.md').read_text(encoding='utf-8'), 'keep me')
            self.assertFalse((managed / oc.GENERATED_NAME).exists())

    def test_a_directory_outside_the_runtime_base_is_refused_before_anything_is_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / 'runtime'
            base.mkdir()
            elsewhere = Path(tmp) / 'elsewhere'
            elsewhere.mkdir()
            (elsewhere / 'oh-my-opencode-slim.jsonc').write_text('{}', encoding='utf-8')
            with self.assertRaises(oc.ConfigDirError):
                oc.write(elsewhere, {}, {}, base=base)
            self.assertTrue((elsewhere / 'oh-my-opencode-slim.jsonc').exists())

    def test_an_operator_setting_error_is_raised_before_any_file_is_written(self):
        (self.config / 'oh-my-opencode-slim.jsonc').write_text('{}', encoding='utf-8')
        with self.assertRaises(oc.OperatorSettingsError):
            oc.write(self.config, {}, {'marketplace': True}, base=self.base)
        self.assertTrue((self.config / 'oh-my-opencode-slim.jsonc').exists(), 'a refused write leaves files untouched')
        self.assertFalse((self.config / oc.GENERATED_NAME).exists())


if __name__ == '__main__':
    unittest.main()
