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
        self.assertEqual(set(doc['disabled_tools']), {'ast_grep_search', 'ast_grep_replace', 'task_status', 'task_cancel'})

    def test_librarian_is_never_disabled(self):
        # OMO's `librarian` is the explorer's name in some builds; disabling it would disable explorer (issue #346).
        self.assertNotIn('librarian', oc.generated_doc({}, {})['disabled_agents'])

    def test_role_model_and_variant_come_from_the_rows_only(self):
        rows = {'oracle': {'model': 'openai/gpt-5', 'variant': 'high'}, 'fixer': {'model': 'openai/mini', 'variant': None}}
        agents = oc.generated_doc(rows, {})['agents']
        self.assertEqual(agents['oracle'], {'model': 'openai/gpt-5', 'variant': 'high'})
        self.assertEqual(agents['fixer'], {'model': 'openai/mini'}, 'no variant key: never inherit one')
        self.assertNotIn('explorer', agents)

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
        self.assertEqual(generated['agents']['oracle'], {'model': 'openai/gpt-5'})

    def test_an_operator_setting_error_is_raised_before_any_file_is_written(self):
        (self.config / 'oh-my-opencode-slim.jsonc').write_text('{}', encoding='utf-8')
        with self.assertRaises(oc.OperatorSettingsError):
            oc.write(self.config, {}, {'marketplace': True})
        self.assertTrue((self.config / 'oh-my-opencode-slim.jsonc').exists(), 'a refused write leaves files untouched')
        self.assertFalse((self.config / oc.GENERATED_NAME).exists())


if __name__ == '__main__':
    unittest.main()
