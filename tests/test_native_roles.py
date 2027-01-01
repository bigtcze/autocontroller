"""Native roles own model routing and independent review (#118); the controller owns GitHub gates."""
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import isolation  # noqa: E402, F401  (test isolation, issue #303; must precede the controller load below)
spec=importlib.util.spec_from_file_location('native_controller',str(Path(__file__).resolve().parents[1]/'autonomy-controller.py'))
mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
import agent_roles  # noqa: E402
import controller_parts  # noqa: E402
import controller_config  # noqa: E402
import controller_protocol  # noqa: E402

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
                p = controller_protocol.work_prompt(*args, **kwargs, **PROJECT)
                self.assertIn('owner `org`, number 7', p)
                self.assertIn('item-add 7 --owner org', p)

    def test_project_identity_is_per_repository_not_shared(self):
        mine = controller_protocol.work_prompt('org/project', 'issue', 42, ISSUE_URL, **PROJECT)
        other = controller_protocol.work_prompt('example-owner/beta', 'issue', 42, ISSUE_URL, **OTHER_PROJECT)
        self.assertIn(ISSUE_URL, mine)
        self.assertIn('owner `org`, number 7', mine)
        self.assertIn('owner `example-owner`, number 2', other)
        self.assertNotIn('owner `example-owner`, number 2', mine)
        self.assertNotIn('owner `org`, number 7', other)
        self.assertNotIn('item-add 7 --owner org', other)

    def test_membership_check_uses_project_id_and_native_issue_url(self):
        p = controller_protocol.work_prompt('org/project', 'issue', 42, ISSUE_URL, **PROJECT)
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
        p = controller_protocol.work_prompt('org/project', 'issue', 42, ISSUE_URL, blocker_label='ship-blocker', **PROJECT)
        self.assertIn('ship-blocker', p)
        self.assertNotIn('`release-blocker`', p)
        default = controller_protocol.work_prompt('org/project', 'issue', 42, ISSUE_URL, **PROJECT)
        self.assertIn('release-blocker', default)

    def test_missing_project_identity_fails_closed(self):
        with self.assertRaises(TypeError):
            controller_protocol.work_prompt('org/project', 'issue', 42, ISSUE_URL)
        with self.assertRaises(TypeError):
            controller_protocol.work_prompt('org/project', 'issue', 42, ISSUE_URL, project_owner='org')
        with self.assertRaises(TypeError):
            controller_protocol.work_prompt('org/project', 'issue', 42, ISSUE_URL, project_number=7)


class ReviewWorkflowContract(unittest.TestCase):
    """Prompt-contract boundary tests: they prove the instruction text the controller sends, not that a model follows it.

    Code-enforced guarantees (exact-tree outcome, freshness, CI and merge gates) are covered in test_review_evidence_gate.
    """

    def prompt(self, kind='issue', **kwargs):
        return ' '.join(controller_protocol.work_prompt('org/project', kind, 42, 'url', **PROJECT, **kwargs).split())

    def test_deferral_contract_is_code_phase_only_and_absent_from_repair_prompts(self):
        # N1: the repair phase has no deferral handling, so its prompt must not advertise the contract line.
        code = self.prompt()
        self.assertIn('AUTOCONTROLLER_TASK_DEFERRED: until=', code)
        repair = ' '.join(controller_protocol.work_prompt('org/project', 'issue', 42, 'url', repair_for=21, **PROJECT).split())
        self.assertNotIn('AUTOCONTROLLER_TASK_DEFERRED', repair)
        self.assertIn('never request human action', repair)

    def test_final_review_precedes_push_and_full_local_verification(self):
        # #313: the final review judges the committed, unpushed candidate. Complete local verification and the push come
        # after the approve, on initial work, on corrections and after a code change that failed verification.
        p = self.prompt()
        initial, handoff, correction, approve = (p.index(s) for s in (
            'BEFORE the first final oracle review', 'Oracle handoff:', 'Correction loop:', 'After approve:'))
        self.assertLess(initial, handoff)
        self.assertLess(handoff, correction)
        self.assertLess(correction, approve)
        self.assertIn('committed on a clean checkout, NOT pushed', p[initial:handoff])
        self.assertIn('runs after approval by design', agent_roles.APPEND_PROMPTS['oracle'])
        self.assertIn('Commit (do not push), then run a new `oracle` review turn of the new tree', p[correction:approve])
        after = p[approve:]
        self.assertLess(after.index('complete required local verification'), after.index('open or update the draft PR'))
        self.assertLess(after.index('If it fails'), after.index('new oracle review turn of the new tree'))
        self.assertLess(after.index('new oracle review turn of the new tree'), after.index('before verification runs again'))
        ci_failed = controller_protocol.CI_FAILED_FEEDBACK
        self.assertLess(ci_failed.index('a new `oracle` review turn of the new tree'), ci_failed.index('complete local verification'))
        self.assertLess(ci_failed.index('complete local verification'), ci_failed.index('it passes, push'))

    def test_oracle_append_carries_the_review_principles_and_the_work_prompt_does_not(self):
        append = agent_roles.APPEND_PROMPTS['oracle'].lower()
        for phrase in ('review by actual impact', 'reuse valid evidence', 'group related reads',
                       'finish with the outcome', 'never approve with material uncertainty'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, append)
                self.assertNotIn(phrase, self.prompt().lower())

    def test_correction_loop_hands_over_the_prior_review_and_the_correction_diff(self):
        # Issue #367 continuity (resume by sessionID, NEW only if the resume fails) lives only in the orchestrator append.
        p = self.prompt()
        self.assertIn('new `oracle` review turn of the new tree', p)
        self.assertNotIn('resumed by its sessionID', p)
        self.assertIn(agent_roles.ORACLE_CONTINUITY_RULE, agent_roles.APPEND_PROMPTS['orchestrator'])
        self.assertIn('previous oracle session reference', p)
        self.assertIn('git diff <reviewed head>..HEAD', p)
        self.assertLess(p.index('fixer'), p.index('new `oracle` review turn of the new tree'))

    def test_work_prompt_and_ci_feedback_never_repeat_a_canonical_rule_and_the_orchestrator_decides_before_fixer(self):
        # Issue #371: the work prompt and CI_FAILED_FEEDBACK carry turn facts and workflow only. Every standing rule (an
        # agent_roles constant) lives once in an append, so neither text repeats one verbatim. Gate feedback
        # (controller_gates) is not covered by this test.
        rules = {k: v for k, v in vars(agent_roles).items() if k.isupper() and isinstance(v, str)}
        self.assertGreater(len(rules), 10)  # guards the derivation: a refactor must not silently empty it
        texts = {'work prompt': ' '.join(self.prompt().split()),
                 'CI_FAILED_FEEDBACK': ' '.join(controller_protocol.CI_FAILED_FEEDBACK.split())}
        for where, text in texts.items():
            for name, rule in rules.items():
                with self.subTest(text=where, rule=name):
                    self.assertNotIn(' '.join(rule.split()), text)
        ci = texts['CI_FAILED_FEEDBACK']
        self.assertLess(ci.index('you decide the fix'), ci.index('assign it to fixer'))

    def test_transient_ci_rerun_keeps_the_approve_of_the_unchanged_tree(self):
        p = self.prompt()
        self.assertIn('transient external failure', p)
        self.assertIn('re-run failed jobs', p)
        self.assertIn('existing approve of that exact tree stays valid', p)

    def test_final_review_contract_lives_only_in_the_oracle_append_and_the_work_prompt_names_the_turn(self):
        # One source (agent_roles.ORACLE_OUTCOME_CONTRACT): only the oracle's append carries it (issue #371). The work
        # prompt names the turn as the FINAL review and writes no verdict format.
        na = agent_roles
        contract = na.ORACLE_OUTCOME_CONTRACT
        self.assertIn(contract, na.APPEND_PROMPTS['oracle'])
        self.assertNotIn(contract, na.APPEND_PROMPTS['orchestrator'])
        self.assertNotIn(contract, self.prompt())
        self.assertIn('FINAL review', self.prompt())
        self.assertIn('the brief adds no verdict format and never writes the outcome line itself', ' '.join(self.prompt().split()))
        self.assertIn('ORACLE_REVIEW_OUTCOME: approve tree=<T>', contract)
        self.assertIn('ORACLE_REVIEW_OUTCOME: changes tree=<T>', contract)
        self.assertIn('HEAD^{tree}', contract)
        self.assertIn('never a commit SHA', contract)
        self.assertIn('overrides any other verdict format', contract)
        for text in (na.APPEND_PROMPTS['oracle'], na.APPEND_PROMPTS['orchestrator'], self.prompt()):
            with self.subTest(text=text[:40]):
                self.assertNotRegex(text, r'VERDICT\s*[:=]|APPROVE\b')

    def test_renovate_block_is_only_in_renovate_prompts(self):
        renovate = self.prompt(kind='renovate')
        self.assertIn('focused review of the delta', renovate)
        self.assertIn('no automatic approval', renovate)
        self.assertIn('its brief names that turn the FINAL review', renovate)
        self.assertNotIn('ORACLE_REVIEW_OUTCOME', renovate)
        self.assertNotIn('focused review of the delta', self.prompt(kind='issue'))


class VerifierAssignmentBoundary(unittest.TestCase):
    """Issue #370 prompt-contract coverage: the verifier boundary reaches the fixer's system prompt (fresh and resumed
    sessions alike) and the orchestrator's slice workflow. It proves the instruction text, not that a model obeys it."""

    def prompt(self):
        return ' '.join(controller_protocol.work_prompt('org/project', 'issue', 42, 'url', **PROJECT).split())

    def test_the_verifier_boundary_lives_in_the_fixer_append_and_the_work_prompt_only_points_to_it(self):
        rule = agent_roles.VERIFIER_RULE
        self.assertIn(rule, agent_roles.APPEND_PROMPTS['fixer'])
        self.assertNotIn(rule, self.prompt())
        self.assertIn('applies only to a verifier assignment', agent_roles.APPEND_PROMPTS['fixer'])
        self.assertIn('An implementing fixer keeps those rules, including its targeted checks, unchanged',
                      agent_roles.APPEND_PROMPTS['fixer'])
        self.assertIn('Its brief opens by naming it a verifier assignment', self.prompt())

    def test_the_boundary_forbids_the_358_scratch_copy_workflow(self):
        for phrase in ('No test or build execution', 'scratch copies', 'mutation testing', 'a temporary copy is no exception',
                       'no brief can widen it', 'initial verification, correction checks, re-verification and resumed tasks'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, agent_roles.VERIFIER_RULE)

    def test_each_slice_goes_to_the_verifier_with_its_own_diff_before_acceptance_and_no_combined_pass_exists(self):
        p = self.prompt()
        handoff = p.index('send the completed slice to a separate fresh fixer verifier')
        self.assertLess(handoff, p.index('4. Accepted'))
        self.assertIn("an explicit reference to that slice's diff only", p)
        self.assertIn('never reopen unrelated accepted slices', p)
        self.assertIn('No verifier pass covers the combined diff or the whole ticket; oracle reviews the complete candidate', p)


class NativeRolePrompts(unittest.TestCase):
    """Prompts describe the native roles and the subagent protocol, with no OMO or 'Mr. Orchestrator' wording (#118)."""

    def test_work_prompt_names_native_roles_and_the_subagent_protocol(self):
        p=controller_protocol.work_prompt('org/project','issue',42,ISSUE_URL,**PROJECT)
        self.assertNotRegex(p,r'OMO|Mr\. Orchestrator|Oh My')
        # The subagent protocol and the role names are OMO's live `subagent` tool description (live dump: c-live-7zQP);
        # the prompt keeps only the controller-specific delegation rules, not a second roster or protocol.
        for needle in ('`subagent`', 'sessionID', '`fixer`', '`oracle`'):
            self.assertIn(needle,p)
        self.assertNotIn('designer`', p)
        self.assertNotIn('explorer`', p)

    def test_the_work_prompt_does_not_repeat_the_shared_host_rule(self):
        # Correction C: the orchestrator append carries the shared-host rule once (agent_roles.SHARED_HOST_RULE).
        p = controller_protocol.work_prompt('org/project', 'issue', 42, ISSUE_URL, **PROJECT)
        self.assertNotIn('saturate', p)
        self.assertNotIn('mktemp', p)

    def test_the_selection_prompt_does_not_repeat_the_shared_host_rule(self):
        # Issue #346: the shared-host rule reaches the orchestrator once, in its append (SHARED_HOST_RULE).
        p = controller_protocol.selection_prompt('org/project', [])
        self.assertNotIn('saturate', p)
        self.assertNotIn('mktemp', p)

    def test_the_checkout_rule_lives_in_the_orchestrator_append_and_omo_session_mechanics_are_not_restated(self):
        # Issue #346 items 4 and 5, #371: the checkout rule reaches the orchestrator from its append, not the work prompt.
        # The fresh-vs-resume mechanics are OMO's `subagent` description, so the work prompt does not restate them.
        p = controller_protocol.work_prompt('org/project', 'issue', 42, ISSUE_URL, **PROJECT)
        self.assertNotIn('Work only in this existing checkout', p)
        self.assertIn(agent_roles.CHECKOUT_RULE, agent_roles.APPEND_PROMPTS['orchestrator'])
        self.assertNotIn('Fresh session = new subagent call', p)
        self.assertNotIn('resume = pass that child', p)
        self.assertEqual(p.count('Fresh session per new slice/role'), 1, 'the controller policy line stays once')

    def test_selection_prompt_keeps_the_output_contract_and_drops_omo_wording(self):
        p=controller_protocol.selection_prompt('org/project',[{'number':7,'url':'https://github.com/org/project/issues/7'}])
        self.assertNotRegex(p,r'OMO|Mr\. Orchestrator|Oh My')
        self.assertIn('AUTOCONTROLLER_SELECT_ISSUE #123',p)
        self.assertIn('AUTOCONTROLLER_NO_ACTION',p)

    def test_admitted_issue_needing_migration_and_contract_update_is_selectable(self):
        """Prompt-contract only: proves the triage text sent to the orchestrator, not how a model actually selects work."""
        p=controller_protocol.selection_prompt('org/project',[{'number':7,'url':'https://github.com/org/project/issues/7'}])
        self.assertIn('Board membership admits every listed Issue',p)
        self.assertIn('meant to be processed',p)
        self.assertIn('necessary migrations or contract changes',p)
        self.assertIn('never reasons to reject',p)
        self.assertIn('Skip only genuine blockers',p)
        self.assertIn('unresolved prerequisites',p)
        self.assertIn('Human input is an exceptional last resort, never an approval step',p)
        self.assertIn('AUTOCONTROLLER_NO_ACTION',p)

    def test_admission_authorizes_contract_migrations_but_not_protection_bypass(self):
        """Prompt-contract only: proves the authorization text sent to the orchestrator, not how a model actually behaves."""
        p=controller_protocol.work_prompt('org/project','issue',42,ISSUE_URL,**PROJECT)
        self.assertIn('Project admission authorizes the Issue and the necessary in-scope changes to project contracts',p)
        self.assertIn('lock manifests, without a separate owner authorization',p)
        self.assertIn('supersedes repository rules requiring redundant authorization',p)
        self.assertIn('never authorizes unrelated work or bypass of protections (branch protection, required checks, release approval)',p)
        self.assertIn('independent `oracle` review',p)
        self.assertIn('Carry this scope into every fixer, verifier and oracle brief',p)

    def test_orchestrator_delegates_implementation_to_fixer(self):
        p=controller_protocol.work_prompt('org/project','issue',42,ISSUE_URL,**PROJECT)
        self.assertIn('`fixer`',p)
        self.assertIn('Closes #42',p)

    def test_oracle_review_is_inside_orchestrator_workflow(self):
        p=controller_protocol.work_prompt('org/project','issue',42,'url',**PROJECT)
        self.assertIn('`oracle`',p)
        self.assertIn('`fixer`',p)
        self.assertNotIn('opus-latest',p)
        self.assertNotIn('haiku-latest',p)
        self.assertFalse(controller_parts.defines(mod,'review_prompt'))

    def test_ci_or_prior_review_findings_return_to_fixer_and_oracle(self):
        p=controller_protocol.work_prompt('org/project','issue',42,'url',
                          'Docker claim false',repair_for=77,**PROJECT)
        self.assertIn('`fixer`',p)
        self.assertIn('`oracle`',p)
        self.assertIn('Docker claim false',p)
        self.assertIn('PR #77',p)

class OpencodeExecutableRule(unittest.TestCase):
    """Production runs the managed launcher. The legacy personal default is ignored with a log line (#118)."""

    LAUNCHER = str(Path(mod.__file__).resolve().parent / 'managed_runtime.py')

    def test_missing_key_resolves_to_the_managed_launcher(self):
        self.assertEqual(controller_config.resolve_opencode({}), self.LAUNCHER)

    def test_legacy_personal_default_is_ignored_and_logged(self):
        legacy = str(controller_config.LEGACY_OPENCODE)
        with self.assertLogs('autonomous-dev', level='WARNING') as logs:
            self.assertEqual(controller_config.resolve_opencode({'opencode': legacy}), self.LAUNCHER)
        self.assertIn('ignoring legacy opencode', logs.output[0])

    def test_legacy_default_spelled_with_tilde_is_also_ignored(self):
        with self.assertLogs('autonomous-dev', level='WARNING'):
            self.assertEqual(controller_config.resolve_opencode({'opencode': '~/.opencode/bin/opencode'}), self.LAUNCHER)

    def test_explicit_test_override_is_honored(self):
        self.assertEqual(controller_config.resolve_opencode({'opencode': '/tmp/fake-opencode'}), '/tmp/fake-opencode')

    def test_a_checkout_has_no_version_file_so_the_override_is_honored(self):
        self.assertFalse(controller_config.is_installed_release())  # this test tree is a source checkout
        self.assertEqual(controller_config.resolve_opencode({'opencode': '/tmp/fake-opencode'}), '/tmp/fake-opencode')

    def test_an_installed_release_runs_the_launcher_for_a_non_legacy_absolute_path(self):
        # An install (VERSION beside the code) ignores a personal binary elsewhere on PATH, with a warning.
        with mock.patch.object(controller_config, 'is_installed_release', return_value=True), \
             self.assertLogs('autonomous-dev', level='WARNING') as logs:
            self.assertEqual(controller_config.resolve_opencode({'opencode': '/usr/local/bin/opencode'}), self.LAUNCHER)
        self.assertIn('ignoring opencode=/usr/local/bin/opencode in an installed release', logs.output[0])

    def test_an_install_resolves_quietly_when_main_stores_the_launcher_back(self):
        # main() stores resolve_opencode's result in config and every worker and the probe resolve it again. In an
        # install that second value is the launcher itself: no warning, and no warning for a config that never set it.
        with mock.patch.object(controller_config, 'is_installed_release', return_value=True):
            with self.assertNoLogs('autonomous-dev', level='WARNING'):
                config = {}
                config['opencode'] = controller_config.resolve_opencode(config)  # as main() does
                self.assertEqual(controller_config.resolve_opencode(config), self.LAUNCHER)  # as a worker or the probe does
                self.assertEqual(controller_config.resolve_opencode({'opencode': self.LAUNCHER}), self.LAUNCHER)
        with mock.patch.object(controller_config, 'is_installed_release', return_value=True), \
             self.assertLogs('autonomous-dev', level='WARNING') as logs:
            config = {'opencode': '/usr/local/bin/opencode'}
            config['opencode'] = controller_config.resolve_opencode(config)  # a foreign path: one warning, then the launcher
            self.assertEqual(controller_config.resolve_opencode(config), self.LAUNCHER)  # the launcher is now quiet
        self.assertEqual(len(logs.output), 1, logs.output)

    def test_an_installed_release_still_fails_closed_on_an_invalid_value(self):
        with mock.patch.object(controller_config, 'is_installed_release', return_value=True):
            for bad in ('', '   ', 7):
                with self.subTest(value=bad), self.assertRaises(mod.ControllerError):
                    controller_config.resolve_opencode({'opencode': bad})

    def test_version_beside_the_code_marks_an_install(self):
        # The real check: a VERSION file in the controller's own directory is an install, its absence a checkout.
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(controller_config, '__file__', str(Path(tmp) / 'controller_config.py')):
                self.assertFalse(controller_config.is_installed_release())
                (Path(tmp) / 'VERSION').write_text('{}', encoding='utf-8')
                self.assertTrue(controller_config.is_installed_release())

    def test_empty_or_non_string_value_fails_closed(self):
        for bad in ('', '   ', 7):
            with self.subTest(value=bad), self.assertRaises(mod.ControllerError):
                controller_config.resolve_opencode({'opencode': bad})


class UnassignedRolesRule(unittest.TestCase):
    """#127 slice 2 step 3: the one rule the onboarding gate and `status` share (agent_roles.unassigned_roles)."""

    ROWS_ALL = {role: {'model': 'example-provider/m', 'variant': None} for role in ('orchestrator', 'fixer', 'oracle', 'designer', 'explorer')}

    def setUp(self):
        import agent_roles
        self.na = agent_roles

    def test_a_non_empty_default_model_covers_every_role(self):
        self.assertEqual(self.na.unassigned_roles({}, {'model': 'example-provider/default'}), [])

    def test_a_blank_default_model_does_not_cover_any_role(self):
        self.assertEqual(self.na.unassigned_roles({}, {'model': '  '}), list(self.na.ROLES))

    def test_no_rows_and_no_default_leaves_every_role_unassigned(self):
        self.assertEqual(self.na.unassigned_roles({}, {}), list(self.na.ROLES))

    def test_only_the_roles_without_a_model_are_listed_in_role_order(self):
        rows = {'oracle': {'model': 'example-provider/o', 'variant': None}, 'fixer': {'model': None, 'variant': None}}
        expected = [r for r in self.na.ROLES if r not in ('oracle',)]
        self.assertEqual(self.na.unassigned_roles(rows, {}), expected)

    def test_every_assigned_role_leaves_nothing_unassigned(self):
        self.assertEqual(self.na.unassigned_roles(self.ROWS_ALL, {}), [])

    def test_a_non_string_default_model_does_not_cover_the_roles(self):
        self.assertEqual(self.na.unassigned_roles({}, {'model': 3}), list(self.na.ROLES))


class V201StorageRowsReachTheConfigAndVerifier(unittest.TestCase):
    """Issue #346: role rows written by the v2.0.1 storage code (tests/fixtures/release_v2_0_1) reach the generated
    OMO config and the verifier expectation unchanged. The fixture's writer and the current reader share the row shape;
    this pins that the current reader and the generated config read those rows as the v2.0.1 writer stored them."""

    def test_v201_written_rows_give_the_same_generated_model_and_the_verifier_expectation(self):
        import importlib.util
        import omo_config
        import storage
        fixture = Path(__file__).resolve().parent / 'fixtures' / 'release_v2_0_1' / 'storage_models.py'
        spec = importlib.util.spec_from_file_location('v201_storage_models', fixture)
        v201 = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(v201)
        tmp = tempfile.TemporaryDirectory(prefix='ac-v201-rows-')
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / 'controller.db'
        storage.create_database(db, origin='fresh', now=1.0)
        store = storage.Store(db)
        self.addCleanup(store.close)
        with store.write() as tx:  # the rows are written by the v2.0.1 storage code (its ModelWrites on this connection)
            v201.ModelWrites(tx.conn).set_role_model('oracle', 'openai/gpt-5', 'high')
            v201.ModelWrites(tx.conn).set_role_model('explorer', 'openai/gpt-5-mini', None)
        # The v2.0.1 writer and the current reader agree on the rows it stores.
        self.assertEqual(v201.read_role_models(db), storage.read_role_models(db))
        rows = storage.read_role_models(db)
        self.assertEqual(rows['oracle'], {'model': 'openai/gpt-5', 'variant': 'high'})
        agents = omo_config.generated_doc(rows, {}, 'example-provider/default')['agents']
        self.assertEqual((agents['oracle']['model'], agents['oracle']['variant']), ('openai/gpt-5', 'high'))
        self.assertEqual((agents['explorer']['model'], 'variant' in agents['explorer']), ('openai/gpt-5-mini', False))
        self.assertEqual(agents['fixer']['model'], 'example-provider/default', 'an unset role gets the managed default')
        expected = agent_roles.expected_roles(rows, 'example-provider/default')
        self.assertEqual((expected['oracle']['model'], expected['oracle']['variant']), ('openai/gpt-5', 'high'))
        self.assertEqual(expected['fixer']['model'], 'example-provider/default')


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
        import lifecycle_base
        import onboarding
        import storage
        from controller_db import schema_one_database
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
                 mock.patch.object(lifecycle_base, 'agent_markers', return_value=[]):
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


class FreshInstallCreatesControllerDb(unittest.TestCase):
    """#126 B1: a fresh install has no controller.db until the controller starts, so the wizard's first catalog and role
    writes create it through storage.activate (origin fresh). Legacy JSON, a pending transition, a WAL/SHM leftover or a
    held lifecycle.lock refuse the create and leave the state directory unchanged."""

    def setUp(self):
        import tempfile
        import storage
        tmp = tempfile.TemporaryDirectory(prefix='ac-fresh-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'state').mkdir(mode=0o700)
        self.db = self.root / 'state' / storage.DB_NAME
        self.storage = storage
        import lifecycle
        self.lifecycle = lifecycle

    def _catalog_then_role(self, role='oracle', model='example-provider/big', variant=None):
        """What the wizard's Models step then Agents step do: refresh the catalog (creates the DB), then set the role."""
        import lifecycle
        store = lifecycle.open_current_store(self.root, what='the model catalog')
        try:
            with store.write() as tx:
                tx.replace_model_catalog({('example-provider', 'big'): {'id': 'big', 'variants': ['high']}})
        finally:
            store.close()
        lifecycle.write_role(self.root, role, model, variant)

    def test_the_first_catalog_write_creates_a_fresh_database_then_roles_are_set(self):
        import sqlite3
        self.assertFalse(self.db.exists())
        self._catalog_then_role('oracle', 'example-provider/big', 'high')
        self.assertTrue(self.db.exists(), 'the wizard writes create controller.db')
        conn = sqlite3.connect(f'file:{self.db}?mode=ro', uri=True)
        try:
            origin = conn.execute('SELECT origin FROM meta').fetchone()[0]
            version = conn.execute('PRAGMA user_version').fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(origin, 'fresh')
        self.assertEqual(version, self.storage.SCHEMA_VERSION)
        rows = self.storage.read_role_models(self.db)
        self.assertEqual(rows['oracle'], {'model': 'example-provider/big', 'variant': 'high'})

    def test_a_role_write_creates_the_database_when_it_is_the_first_write(self):
        self.lifecycle.write_role(self.root, 'fixer', None)  # clearing a role is still a write: it creates the DB
        self.assertTrue(self.db.exists())

    def test_legacy_v1_json_state_is_refused_and_no_database_is_created(self):
        (self.root / 'state' / 'ai-cooldown.json').write_text('{}', encoding='utf-8')
        with self.assertRaises(self.lifecycle.LifecycleError) as caught:
            self.lifecycle.write_role(self.root, 'oracle', None)
        self.assertIn('run autocontroller once to activate it', str(caught.exception))
        self.assertFalse(self.db.exists(), 'the controller must import legacy JSON, not the wizard')

    def test_a_pending_transition_is_refused_and_no_database_is_created(self):
        (self.root / 'updates').mkdir()
        (self.root / 'updates' / 'transition.json').write_text('{}', encoding='utf-8')
        with self.assertRaises(self.lifecycle.LifecycleError) as caught:
            self.lifecycle.write_role(self.root, 'oracle', None)
        self.assertIn('transition', str(caught.exception))
        self.assertFalse(self.db.exists())

    def test_a_held_lifecycle_lock_is_refused_without_waiting_and_no_database_is_created(self):
        import fcntl
        lock = self.root / self.storage.LIFECYCLE_LOCK_NAME
        lock.write_text('')
        fd = os.open(lock, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with self.assertRaisesRegex(self.lifecycle.LifecycleError, 'lifecycle.lock is held'):
            self.lifecycle.write_role(self.root, 'oracle', None)
        self.assertFalse(self.db.exists())

    def test_a_wal_leftover_without_a_database_is_refused(self):
        (self.root / 'state' / (self.storage.DB_NAME + '-wal')).write_bytes(b'')
        with self.assertRaisesRegex(self.lifecycle.LifecycleError, 'wal/-shm'):
            self.lifecycle.write_role(self.root, 'oracle', None)
        self.assertFalse(self.db.exists())

    def test_an_existing_database_at_another_schema_is_still_refused_not_recreated(self):
        import sqlite3
        self.storage.create_database(self.db, origin='fresh', now=1.0)
        conn = sqlite3.connect(self.db)
        conn.execute('PRAGMA user_version = 1')
        conn.commit()
        conn.close()
        before = self.db.read_bytes()
        with self.assertRaisesRegex(self.lifecycle.LifecycleError, 'schema 1'):
            self.lifecycle.write_role(self.root, 'oracle', None)
        self.assertEqual(self.db.read_bytes(), before)


if __name__=='__main__':unittest.main()
