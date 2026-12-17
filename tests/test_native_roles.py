"""Native roles own model routing and independent review (#118); the controller owns GitHub gates."""
import importlib.util
from pathlib import Path
import unittest

spec=importlib.util.spec_from_file_location('native_controller',str(Path(__file__).resolve().parents[1]/'autonomy-controller.py'))
mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)

PROJECT = {'project_owner': 'org', 'project_number': 7}
OTHER_PROJECT = {'project_owner': 'example-owner', 'project_number': 2}
ISSUE_URL = 'https://github.com/org/project/issues/42'


class FollowUpProjectIdentity(unittest.TestCase):
    """Work prompt: follow-up Issues go to the configured Project. Owner and number identity only."""

    def test_every_work_path_names_the_configured_project(self):
        cases = {
            'issue': (('org/project', 'issue', 42, ISSUE_URL), {}),
            'repair': (('org/project', 'issue', 42, ISSUE_URL), {'repair_for': 77}),
            'retry': (('org/project', 'issue', 42, ISSUE_URL, 'Docker claim false'), {}),
        }
        for name, (args, kwargs) in cases.items():
            with self.subTest(path=name):
                p = mod.work_prompt(*args, **kwargs, **PROJECT)
                self.assertIn('owner `org`, number 7', p)
                self.assertIn('item-add 7 --owner org', p)

    def test_project_identity_is_per_repository_not_shared(self):
        mine = mod.work_prompt('org/project', 'issue', 42, ISSUE_URL, **PROJECT)
        other = mod.work_prompt('example-owner/beta', 'issue', 42, ISSUE_URL, **OTHER_PROJECT)
        self.assertIn(ISSUE_URL, mine)
        self.assertIn('owner `org`, number 7', mine)
        self.assertIn('owner `example-owner`, number 2', other)
        self.assertNotIn('owner `example-owner`, number 2', mine)
        self.assertNotIn('owner `org`, number 7', other)
        self.assertNotIn('item-add 7 --owner org', other)

    def test_membership_check_uses_project_id_and_native_issue_url(self):
        p = mod.work_prompt('org/project', 'issue', 42, ISSUE_URL, **PROJECT)
        self.assertIn('with GraphQL', p)
        self.assertIn('node(id:', p)
        self.assertIn('configured Project ID', p)
        self.assertIn('native Issue URL', p)
        self.assertIn('fieldValueByName(name:"Status")', p)
        self.assertIn('ProjectV2ItemFieldSingleSelectValue{name}', p)
        self.assertIn('through every cursor', p)
        self.assertIn('Only complete valid absence permits `item-add`', p)
        self.assertNotIn('gh issue view <issue-number>', p)
        self.assertNotIn('--limit 1000', p)

    def test_follow_up_blocker_rule_uses_the_configured_label(self):
        p = mod.work_prompt('org/project', 'issue', 42, ISSUE_URL, blocker_label='ship-blocker', **PROJECT)
        self.assertIn('ship-blocker', p)
        self.assertNotIn('`release-blocker`', p)
        default = mod.work_prompt('org/project', 'issue', 42, ISSUE_URL, **PROJECT)
        self.assertIn('release-blocker', default)

    def test_missing_project_identity_fails_closed(self):
        with self.assertRaises(TypeError):
            mod.work_prompt('org/project', 'issue', 42, ISSUE_URL)
        with self.assertRaises(TypeError):
            mod.work_prompt('org/project', 'issue', 42, ISSUE_URL, project_owner='org')
        with self.assertRaises(TypeError):
            mod.work_prompt('org/project', 'issue', 42, ISSUE_URL, project_number=7)


class ReviewWorkflowContract(unittest.TestCase):
    """Prompt-contract boundary tests: they prove the instruction text the controller sends, not that a model follows it.

    Code-enforced guarantees (exact-tree outcome, freshness, CI and merge gates) are covered in test_review_evidence_gate.
    """

    def prompt(self, kind='issue', **kwargs):
        return ' '.join(mod.work_prompt('org/project', kind, 42, 'url', **PROJECT, **kwargs).split())

    def test_deferral_contract_is_code_phase_only_and_absent_from_repair_prompts(self):
        # N1: the repair phase has no deferral handling, so its prompt must not advertise the contract line.
        code = self.prompt()
        self.assertIn('AUTOCONTROLLER_TASK_DEFERRED: until=', code)
        repair = ' '.join(mod.work_prompt('org/project', 'issue', 42, 'url', repair_for=21, **PROJECT).split())
        self.assertNotIn('AUTOCONTROLLER_TASK_DEFERRED', repair)
        self.assertIn('never request human action', repair)

    def test_first_oracle_review_is_ordered_after_complete_local_verification(self):
        p = self.prompt()
        self.assertNotIn('Full required local verification after review fixes', p)
        self.assertLess(p.index('passed on the clean candidate'), p.index('Oracle handoff:'))
        self.assertLess(p.index('BEFORE the first final oracle review'), p.index('passed on the clean candidate'))

    def test_oracle_brief_carries_the_review_principles(self):
        p = self.prompt()
        for phrase in ('review by actual impact', 'reuse valid evidence', 'group related reads',
                       'finish with the outcome', 'never approve with material uncertainty'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, p.lower())

    def test_correction_loop_requires_a_new_oracle_with_prior_reference_and_correction_diff(self):
        p = self.prompt()
        self.assertIn('NEW oracle session for the new tree', p)
        self.assertIn('previous oracle session reference', p)
        self.assertIn('git diff <reviewed head>..HEAD', p)
        self.assertLess(p.index('fixer'), p.index('NEW oracle session'))

    def test_transient_ci_rerun_keeps_the_approve_of_the_unchanged_tree(self):
        p = self.prompt()
        self.assertIn('transient external failure', p)
        self.assertIn('re-run failed jobs', p)
        self.assertIn('existing approve of that exact tree stays valid', p)

    def test_final_review_output_contract_is_verbatim_in_the_oracle_prompt_and_the_work_prompt(self):
        # One source (native_agents.ORACLE_OUTCOME_CONTRACT): the oracle, the orchestrator delegation rule and the
        # final-review brief carry it verbatim, and no alternate verdict format is written anywhere.
        na = mod.native_agents
        contract = na.ORACLE_OUTCOME_CONTRACT
        self.assertIn(contract, na.PROMPTS['oracle'])
        self.assertIn(contract, na.PROMPTS['orchestrator'])
        self.assertIn(contract, self.prompt())
        self.assertIn('ORACLE_REVIEW_OUTCOME: approve tree=<T>', contract)
        self.assertIn('ORACLE_REVIEW_OUTCOME: changes tree=<T>', contract)
        self.assertIn('HEAD^{tree}', contract)
        self.assertIn('never a commit SHA', contract)
        self.assertIn('overrides any other verdict format', contract)
        for text in (na.PROMPTS['oracle'], na.PROMPTS['orchestrator'], self.prompt()):
            with self.subTest(text=text[:40]):
                self.assertNotRegex(text, r'VERDICT\s*[:=]|APPROVE\b')

    def test_renovate_block_is_only_in_renovate_prompts(self):
        renovate = self.prompt(kind='renovate')
        self.assertIn('focused review of the delta', renovate)
        self.assertIn('no automatic approval', renovate)
        self.assertIn('ORACLE_REVIEW_OUTCOME: approve tree=<T>', renovate)
        self.assertIn('git rev-parse HEAD^{tree}', renovate)
        self.assertNotIn('focused review of the delta', self.prompt(kind='issue'))


class NativeRolePrompts(unittest.TestCase):
    """Prompts describe the native roles and the subagent protocol, with no OMO or 'Mr. Orchestrator' wording (#118)."""

    def test_work_prompt_names_native_roles_and_the_subagent_protocol(self):
        p=mod.work_prompt('org/project','issue',42,ISSUE_URL,**PROJECT)
        self.assertNotRegex(p,r'OMO|Mr\. Orchestrator|Oh My')
        for needle in ('`subagent`','`<background-result>`','sessionID','`task_status`','`task_cancel`',
                       '`designer`','`explorer`','`fixer`','`oracle`'):
            self.assertIn(needle,p)
        self.assertRegex(p,r'designer`[^\n]*UI/UX')
        self.assertRegex(p,r'explorer`[^\n]*search')

    def test_selection_prompt_keeps_the_output_contract_and_drops_omo_wording(self):
        p=mod.selection_prompt('org/project',[{'number':7,'url':'https://github.com/org/project/issues/7'}])
        self.assertNotRegex(p,r'OMO|Mr\. Orchestrator|Oh My')
        self.assertIn('AUTOCONTROLLER_SELECT_ISSUE #123',p)
        self.assertIn('AUTOCONTROLLER_NO_ACTION',p)

    def test_admitted_issue_needing_migration_and_contract_update_is_selectable(self):
        """Prompt-contract only: proves the triage text sent to the orchestrator, not how a model actually selects work."""
        p=mod.selection_prompt('org/project',[{'number':7,'url':'https://github.com/org/project/issues/7'}])
        self.assertIn('Board membership admits every listed Issue',p)
        self.assertIn('meant to be processed',p)
        self.assertIn('necessary migrations or contract changes',p)
        self.assertIn('never reasons to reject',p)
        self.assertIn('Skip only genuine blockers',p)
        self.assertIn('unresolved prerequisites',p)
        self.assertIn('Never skip for missing owner authorization or clarification',p)
        self.assertIn('AUTOCONTROLLER_NO_ACTION',p)

    def test_admission_authorizes_contract_migrations_but_not_protection_bypass(self):
        """Prompt-contract only: proves the authorization text sent to the orchestrator, not how a model actually behaves."""
        p=mod.work_prompt('org/project','issue',42,ISSUE_URL,**PROJECT)
        self.assertIn('Project admission authorizes the Issue and the necessary in-scope changes to project contracts',p)
        self.assertIn('lock manifests, without a separate owner authorization',p)
        self.assertIn('supersedes repository rules requiring redundant authorization',p)
        self.assertIn('never authorizes unrelated work or bypass of protections (branch protection, required checks, release approval)',p)
        self.assertIn('independent `oracle` review',p)
        self.assertIn('Carry this scope into every fixer, verifier and oracle brief',p)

    def test_orchestrator_delegates_implementation_to_fixer(self):
        p=mod.work_prompt('org/project','issue',42,ISSUE_URL,**PROJECT)
        self.assertIn('`fixer`',p)
        self.assertIn('Closes #42',p)

    def test_oracle_review_is_inside_orchestrator_workflow(self):
        p=mod.work_prompt('org/project','issue',42,'url',**PROJECT)
        self.assertIn('`oracle`',p)
        self.assertIn('`fixer`',p)
        self.assertNotIn('opus-latest',p)
        self.assertNotIn('haiku-latest',p)
        self.assertFalse(hasattr(mod,'review_prompt'))

    def test_ci_or_prior_review_findings_return_to_fixer_and_oracle(self):
        p=mod.work_prompt('org/project','issue',42,'url',
                          'Docker claim false',repair_for=77,**PROJECT)
        self.assertIn('`fixer`',p)
        self.assertIn('`oracle`',p)
        self.assertIn('Docker claim false',p)
        self.assertIn('PR #77',p)

class OpencodeExecutableRule(unittest.TestCase):
    """Production runs the managed launcher. The legacy personal default is ignored with a log line (#118)."""

    LAUNCHER = str(Path(mod.__file__).resolve().parent / 'managed_runtime.py')

    def test_missing_key_resolves_to_the_managed_launcher(self):
        self.assertEqual(mod.resolve_opencode({}), self.LAUNCHER)

    def test_legacy_personal_default_is_ignored_and_logged(self):
        legacy = str(mod.LEGACY_OPENCODE)
        with self.assertLogs('autonomous-dev', level='WARNING') as logs:
            self.assertEqual(mod.resolve_opencode({'opencode': legacy}), self.LAUNCHER)
        self.assertIn('ignoring legacy opencode', logs.output[0])

    def test_legacy_default_spelled_with_tilde_is_also_ignored(self):
        with self.assertLogs('autonomous-dev', level='WARNING'):
            self.assertEqual(mod.resolve_opencode({'opencode': '~/.opencode/bin/opencode'}), self.LAUNCHER)

    def test_explicit_test_override_is_honored(self):
        self.assertEqual(mod.resolve_opencode({'opencode': '/tmp/fake-opencode'}), '/tmp/fake-opencode')

    def test_empty_or_non_string_value_fails_closed(self):
        for bad in ('', '   ', 7):
            with self.subTest(value=bad), self.assertRaises(mod.ControllerError):
                mod.resolve_opencode({'opencode': bad})


class ReleaseDecisionModelRegex(unittest.TestCase):
    """The configured model is provider/model; a variant is never part of it (validate_config and the message agree)."""

    def config(self, model):
        return {'projects': [], 'release_decision_model': model}

    def test_provider_model_is_accepted(self):
        # The fixture has no enabled project, so validation stops later; the model check must not be the cause.
        with self.assertRaises(mod.ControllerError) as caught:
            mod.validate_config(self.config('example-provider/model-1'))
        self.assertNotIn('release_decision_model', str(caught.exception))

    def test_colon_is_part_of_a_real_model_id_and_is_accepted(self):
        # OpenCode model IDs may contain ':' (Bedrock `...-v1:0`, Ollama `llama3:8b`); upgraded configs must load.
        for model in ('example-provider/anthropic.claude-v1:0', 'example-provider/llama3:8b'):
            with self.subTest(model=model), self.assertRaises(mod.ControllerError) as caught:
                mod.validate_config(self.config(model))
            self.assertNotIn('release_decision_model', str(caught.exception))

    def test_hash_variant_form_is_refused(self):
        with self.assertRaisesRegex(mod.ControllerError, 'without a variant'):
            mod.validate_config(self.config('example-provider/model#fast'))


class RolesSetRefusesSchemaOne(unittest.TestCase):
    """`autocontroller roles set` must not upgrade a schema-1 database: only the locked activation imports the OMO roles (B1)."""

    def _roles_set_on(self, schema_version: int):
        """Run `roles set` against a fresh database forced to ``schema_version``; return (error, db bytes before)."""
        import sqlite3
        import tempfile
        from pathlib import Path
        from unittest import mock
        import onboarding
        import storage
        from test_omo_import import schema_one_database
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'state').mkdir()
            db = root / 'state' / storage.DB_NAME
            if schema_version == 1:
                schema_one_database(db)
            else:
                storage.create_database(db, origin='fresh', now=1.0)
                conn = sqlite3.connect(db)
                conn.execute(f'PRAGMA user_version = {schema_version}')
                conn.commit()
                conn.close()
            before = db.read_bytes()
            with mock.patch.object(onboarding, 'ROOT', root), \
                 mock.patch.object(onboarding.lifecycle, 'agent_markers', return_value=[]):
                with self.assertRaises(onboarding.lifecycle.LifecycleError) as caught:
                    onboarding.roles_action(['set', 'oracle', 'example-provider/big'])
            self.assertEqual(db.read_bytes(), before, 'roles set never modifies the database it refuses')
            return str(caught.exception)

    def test_schema_one_database_is_refused_and_left_unchanged(self):
        import storage
        message = self._roles_set_on(1)
        self.assertIn(f'controller.db is at schema 1, not {storage.SCHEMA_VERSION}', message)
        self.assertIn('start autocontroller once to upgrade', message)

    def test_a_newer_schema_is_named_with_the_supported_range_not_an_upgrade_hint(self):
        import storage
        newer = storage.SCHEMA_VERSION + 1
        message = self._roles_set_on(newer)
        self.assertIn(f'controller.db is at schema {newer}; this release supports {storage.SCHEMA_VERSION}', message)
        self.assertNotIn('upgrade', message)


if __name__=='__main__':unittest.main()
