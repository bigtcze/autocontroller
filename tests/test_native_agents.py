"""The controller's agent-role contract (issue #346): role names, the expected live resolution, and the verifier.

The five roles are defined by oh-my-opencode-slim (OMO), not by the controller. These tests prove the controller
checks what OMO resolves (mode, the stored model and variant, the controller's append text) and never defines a role.
Offline: no server.
"""
import copy
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import agent_roles as ar
import controller_protocol
import wrapper_loader

LOCATION = '?location[directory]=%2Fexample%2Frepo'


def expected_for(role_models=None):
    return ar.expected_roles(role_models or {})


def payload_of(expected, role):
    """What the server reports for a role that matches its expected resolution."""
    want = expected[role]
    provider, _, model_id = (want.get('model') or 'fixture/fixture').partition('/')
    return {'id': role, 'mode': want['mode'], 'system': 'OMO default prompt\n' + want['append'],
            'model': {'providerID': provider, 'id': model_id, 'variant': want.get('variant')}}


class ExpectedRolesTests(unittest.TestCase):
    def test_unset_roles_expect_no_model_without_a_managed_default(self):
        expected = expected_for()
        for role in ar.ROLES:
            self.assertNotIn('model', expected[role])
            self.assertNotIn('variant', expected[role])

    def test_unset_roles_expect_the_managed_default_model_and_no_variant(self):
        # Letter A: the managed default is what an unset role must resolve to, never another role's model or variant.
        expected = ar.expected_roles({'explorer': {'model': 'openai/mini', 'variant': 'low'}}, 'example-provider/default')
        self.assertEqual(expected['explorer'], {'mode': 'subagent', 'append': ar.APPEND_PROMPTS['explorer'],
                                                'model': 'openai/mini', 'variant': 'low'})
        self.assertEqual(expected['fixer']['model'], 'example-provider/default')
        self.assertIsNone(expected['fixer']['variant'])
        with self.assertRaises(ValueError):
            ar.expected_roles({}, 'no-slash-default')

    def test_a_hash_variant_managed_default_splits_into_model_and_variant(self):
        # Issue #346: the managed config accepts `provider/model#variant` (docs/RUNTIME.md). OpenCode splits it,
        # so the verifier expects the model and the default's own variant, and a bad variant is refused, not crashed.
        expected = ar.expected_roles({'explorer': {'model': 'openai/mini', 'variant': 'low'}}, 'example-provider/default#high')
        self.assertEqual((expected['fixer']['model'], expected['fixer']['variant']), ('example-provider/default', 'high'))
        self.assertEqual(expected['explorer']['variant'], 'low')
        self.assertEqual(ar.split_default_model('example-provider/default'), ('example-provider/default', None))
        for bad in ('example-provider/default#', 'example-provider/default#a b', 'no-slash#high', '#high'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ar.expected_roles({}, bad)

    def test_database_rows_set_model_and_variant_only_for_their_role(self):
        expected = expected_for({'oracle': {'model': 'openai/gpt-5', 'variant': 'high'},
                                 'fixer': {'model': 'openai/gpt-5-mini', 'variant': None}})
        self.assertEqual({k: expected['oracle'][k] for k in ('model', 'variant')},
                         {'model': 'openai/gpt-5', 'variant': 'high'})
        # A model with no variant expects no variant, so an inherited variant is a mismatch, not silently accepted.
        self.assertEqual(expected['fixer']['model'], 'openai/gpt-5-mini')
        self.assertIsNone(expected['fixer']['variant'])
        self.assertNotIn('model', expected['explorer'])

    def test_each_role_has_its_oms_mode(self):
        expected = expected_for()
        self.assertEqual(expected['orchestrator']['mode'], 'primary')
        for role in ('fixer', 'oracle', 'designer', 'explorer'):
            self.assertEqual(expected[role]['mode'], 'subagent', role)

    def test_the_controller_has_no_role_prompt_or_permission_definitions(self):
        # Issue #346: OMO owns the prompts and permissions. The module keeps only the append texts, never a prompt table.
        self.assertFalse(hasattr(ar, 'PROMPTS'))
        self.assertFalse(hasattr(ar, 'PERMISSIONS'))
        self.assertFalse(hasattr(ar, 'derived_agents'))

    def test_every_append_text_points_at_the_repository_agents_file(self):
        for role in ar.ROLES:
            self.assertIn('AGENTS.md', ar.APPEND_PROMPTS[role], role)

    def test_the_shared_host_rule_is_stated_once_in_the_orchestrator_append_and_passed_on(self):
        # Correction C: the orchestrator appends it once and tells it to pass it on; the work prompt does not repeat it.
        self.assertIn(ar.SHARED_HOST_RULE, ar.APPEND_PROMPTS['orchestrator'])
        self.assertNotIn('include the shared-host rule explicitly', ar.APPEND_PROMPTS['orchestrator'].lower())
        # Shell-capable roles carry the shared-host rule in their own append (oracle keeps shell, issue #346 item 2).
        for role in ('fixer', 'designer', 'oracle'):
            self.assertIn(ar.SHARED_HOST_RULE, ar.APPEND_PROMPTS[role], role)
        self.assertNotIn('mktemp', ar.APPEND_PROMPTS['explorer'])

    def test_the_checkout_restriction_reaches_every_writing_role_and_the_work_prompt(self):
        # Issue #346: fixer and designer write files, so they carry the checkout rule in their own append.
        for role in ('fixer', 'designer'):
            self.assertIn(ar.CHECKOUT_RULE, ar.APPEND_PROMPTS[role], role)
        self.assertNotIn('worktree', ar.APPEND_PROMPTS['explorer'].lower())

    def test_test_diagnostics_reach_every_role_that_runs_checks_and_only_adds_what_omo_does_not_state(self):
        # Issue #346: the roles that run checks (fixer, designer, and the orchestrator that delegates them) carry
        # the controller's diagnostics; the wording is the gap OMO's prompts do not state.
        for role in ('orchestrator', 'fixer', 'designer', 'oracle'):
            self.assertIn(ar.TEST_DIAGNOSTICS, ar.APPEND_PROMPTS[role], role)
        for phrase in ('real exit status', 'sensitive output local', 'partial output', 'minor and pre-existing',
                       'proportional'):
            self.assertIn(phrase, ar.TEST_DIAGNOSTICS, phrase)
        # Only the orchestrator delegates, so only its append states the delegated validation scope and results.
        self.assertIn('When you delegate validation, state its scope and the results already available',
                      ar.APPEND_PROMPTS['orchestrator'])
        self.assertNotIn('delegate validation', ar.TEST_DIAGNOSTICS)
        self.assertNotIn('delegate validation', ar.APPEND_PROMPTS['fixer'])
        # Oracle keeps shell (issue #346 item 2), so it carries the diagnostics; explorer has no shell and no checks.
        self.assertIn(ar.TEST_DIAGNOSTICS, ar.APPEND_PROMPTS['oracle'])
        self.assertNotIn(ar.TEST_DIAGNOSTICS, ar.APPEND_PROMPTS['explorer'])

    def test_only_roles_with_a_shell_tool_are_told_about_the_background_timeout(self):
        # Issue #314: the controller plugin drops a background `timeout`. Shell-capable roles (oracle keeps shell as
        # v2.0.1 had it, issue #346) are told the rule; explorer has no shell.
        for role in ('orchestrator', 'fixer', 'designer', 'oracle'):
            self.assertIn(ar.SHELL_RULE, ar.APPEND_PROMPTS[role], role)
        self.assertNotIn(ar.SHELL_RULE, ar.APPEND_PROMPTS['explorer'])
        self.assertNotIn('shell', ar.APPEND_PROMPTS['explorer'].lower().replace('shell tool', ''))

    def test_the_oracle_append_carries_the_outcome_contract_verbatim_and_the_orchestrator_does_not_repeat_it(self):
        # Issue #344/#346, #371: the contract lives only in the oracle append; the orchestrator's brief names its turn.
        self.assertIn(ar.ORACLE_OUTCOME_CONTRACT, ar.APPEND_PROMPTS['oracle'])
        self.assertNotIn(ar.ORACLE_OUTCOME_CONTRACT, ar.APPEND_PROMPTS['orchestrator'])

    def test_decision_authority_is_stated_once_and_specialists_send_findings_to_the_orchestrator(self):
        # Issue #371: specialists send questions, findings and designs to the orchestrator, which evaluates them. The
        # orchestrator append is the one place that states it; the specialist appends state only their side.
        for role in ('fixer', 'designer', 'oracle', 'explorer'):
            with self.subTest(role=role):
                self.assertIn(ar.SPECIALIST_RULE, ar.APPEND_PROMPTS[role])
        self.assertIn(ar.ORCHESTRATOR_DECISION_RULE, ar.APPEND_PROMPTS['orchestrator'])
        self.assertIn('you pick the fix, which need not be the proposed one', ar.ORCHESTRATOR_DECISION_RULE)
        self.assertIn('Never ask a human', ar.ORCHESTRATOR_DECISION_RULE)
        self.assertNotIn(ar.ORCHESTRATOR_DECISION_RULE, ar.APPEND_PROMPTS['oracle'])
        self.assertIn('you alone approve or request changes', ar.ORACLE_REVIEW_RULE)

    def test_work_prompt_and_resumed_recovery_never_restate_or_contradict_the_canonical_rules(self):
        # Issue #371: the work prompt, the resumed recovery prompt and gate feedback carry turn facts only. Each canonical
        # rule lives in one append; a later text must not contradict it (no routing to fixer as the orchestrator's decision,
        # no human asks) and must not repeat the append's text.
        texts = {
            'work': ' '.join(controller_protocol.work_prompt('org/project', 'issue', 42, 'url', project_owner='org',
                                                             project_number=7).split()),
            'ci_failed': ' '.join(controller_protocol.CI_FAILED_FEEDBACK.split()),
        }
        self.assertNotIn('Route', texts['work'])
        self.assertNotIn('Route the findings', texts['ci_failed'])
        for name, text in texts.items():
            with self.subTest(text=name):
                self.assertNotIn('Never ask a human for clarification', text)
                self.assertNotIn(ar.ORACLE_OUTCOME_CONTRACT, text)
                self.assertNotIn(ar.ORACLE_CONTINUITY_RULE, text)
                self.assertNotIn(ar.TESTING_RULE, text)
                self.assertNotIn(ar.ORACLE_REVIEW_RULE, text)
                self.assertNotIn(ar.SHARED_HOST_RULE, text)
        self.assertNotIn('fixer fixes', texts['ci_failed'])
        self.assertIn('fixer', texts['ci_failed'])
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'AUTONOMY_PHASE': 'code'}):
            mod = wrapper_loader.load_wrapper('recovery_consistency_wrapper', AUTONOMY_PROJECT_ROOT=tmp,
                                              AUTONOMY_PROJECT_NAME='repo', AUTONOMY_CONTROLLER_DB=tmp + '/controller.db',
                                              AUTONOMY_OPENCODE='/bin/true')
            recovery = ' '.join(mod.guards['guard_recovery'].recovery_prompt('NONCE').split())
        self.assertIn('Ignore legacy autonomous orchestration policies', recovery)
        self.assertNotIn('Read AGENTS.md', recovery, 'the append carries the AGENTS.md reading rule once')
        self.assertNotIn('Never ask a human for clarification', recovery)
        self.assertNotIn(ar.ORACLE_OUTCOME_CONTRACT, recovery)

    def test_invalid_stored_values_are_refused(self):
        with self.assertRaises(ValueError):
            expected_for({'fixer': {'model': 'no-slash', 'variant': None}})
        with self.assertRaises(ValueError):
            expected_for({'fixer': {'model': 'a/b', 'variant': 'bad variant'}})


class NormalisedDefaultTests(unittest.TestCase):
    """One normaliser for every consumer, so a padded or blank default means what the runtime means."""

    def test_padded_and_blank_defaults_normalise_as_the_runtime_reads_them(self):
        self.assertEqual(ar.normalise_default_model(' example-provider/default '), 'example-provider/default')
        self.assertIsNone(ar.normalise_default_model('  '))
        self.assertIsNone(ar.normalise_default_model(''))
        self.assertIsNone(ar.normalise_default_model(None))
        self.assertIsNone(ar.normalise_default_model(3))

    def test_a_padded_default_is_the_split_default_for_every_unset_role(self):
        want = ar.expected_roles({}, ar.normalise_default_model(' example-provider/default#high '))['fixer']
        self.assertEqual((want['model'], want['variant']), ('example-provider/default', 'high'))

    def test_a_blank_default_leaves_every_role_unassigned(self):
        self.assertEqual(ar.unassigned_roles({}, {'model': '   '}), list(ar.ROLES))

    def test_a_split_refusal_never_echoes_the_operator_value(self):
        secret = 'no-slash-SECRET-VALUE'
        with self.assertRaises(ValueError) as ctx:
            ar.split_default_model(secret)
        self.assertNotIn('SECRET', str(ctx.exception))
        self.assertIn('not provider/model[#variant]', str(ctx.exception))


class GuardDefaultTests(unittest.TestCase):
    """The guard's verifier reads the same normalised default as the runtime, so a padded or blank
    managed default does not refuse a guarded run that the runtime would start."""

    def setUp(self):
        # guard_api binds the temporary AUTONOMY_PROJECT_ROOT when it is imported. Drop the guard modules before and
        # after each test (as wrapper_loader does) so none stays in sys.modules bound to a deleted directory.
        wrapper_loader._drop_guard_modules()
        self.addCleanup(wrapper_loader._drop_guard_modules)

    def _run_guard(self, managed_model):
        import os
        from unittest import mock
        import managed_runtime
        # guard_api reads AUTONOMY_PROJECT_ROOT when it is first imported. A temporary root stands in for it.
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'AUTONOMY_PROJECT_ROOT': tmp, 'AUTONOMY_PROJECT_NAME': 'guard-test'}):
            import guard_admission
            return self._guard_with(guard_admission, managed_runtime, managed_model)

    def _guard_with(self, guard_admission, managed_runtime, managed_model):
        from unittest import mock
        rows = {}
        seen = {}
        real_expected = ar.expected_roles

        def capture(role_models, default_model=None):
            seen['default'] = default_model
            return real_expected(role_models, default_model)

        def fake_verify(read, query, expected):
            seen['expected'] = expected
            return []

        with mock.patch.object(guard_admission.guard_api, 'DB_PATH', '/nonexistent/controller.db'), \
                mock.patch.object(guard_admission.guard_api, 'ROOT', Path('/nonexistent')), \
                mock.patch.object(guard_admission.storage, 'read_role_models_checked', return_value=rows), \
                mock.patch.object(managed_runtime, 'read_managed_config',
                                  return_value=(None, {'model': managed_model})), \
                mock.patch.object(ar, 'expected_roles', side_effect=capture), \
                mock.patch.object(ar, 'verify_agents', side_effect=fake_verify):
            guard_admission.verify_native_agents()
        return seen

    def test_a_padded_managed_default_passes_the_guard_with_the_split_default(self):
        seen = self._run_guard(' example-provider/default#high ')
        self.assertEqual(seen['default'], 'example-provider/default#high')
        self.assertEqual((seen['expected']['fixer']['model'], seen['expected']['fixer']['variant']),
                         ('example-provider/default', 'high'))

    def test_a_blank_managed_default_is_no_default_and_refuses_as_unassigned_like_the_runtime(self):
        import os
        from unittest import mock
        import managed_runtime
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'AUTONOMY_PROJECT_ROOT': tmp, 'AUTONOMY_PROJECT_NAME': 'guard-test'}):
            import guard_admission
            with self.assertRaises(guard_admission.RoleUnassigned):
                self._guard_with(guard_admission, managed_runtime, '   ')


class UnassignedRolesTests(unittest.TestCase):
    def test_a_managed_default_model_leaves_no_role_unassigned(self):
        self.assertEqual(ar.unassigned_roles({}, {'model': 'example-provider/default'}), [])

    def test_no_default_and_no_rows_leaves_every_role_unassigned(self):
        self.assertEqual(ar.unassigned_roles({}, {}), list(ar.ROLES))
        self.assertEqual(ar.unassigned_roles({}, {'model': '  '}), list(ar.ROLES))
        self.assertEqual(ar.unassigned_roles({}, {'model': 3}), list(ar.ROLES))

    def test_only_roles_with_a_model_row_are_assigned(self):
        rows = {'orchestrator': {'model': 'a/b'}, 'fixer': {'model': None}}
        self.assertEqual(ar.unassigned_roles(rows, {}), [r for r in ar.ROLES if r != 'orchestrator'])


class VerifierTests(unittest.TestCase):
    def setUp(self):
        self.expected = expected_for({'oracle': {'model': 'fixture/fixture-alt', 'variant': 'high'}})
        self.live = {role: payload_of(self.expected, role) for role in ar.ROLES}
        self.sleeps = []

    def verify(self, read):
        """Injected clock: each sleep advances it, so the deadline is exact and no test waits for real time."""
        now = [0.0]

        def sleep(seconds):
            self.sleeps.append(seconds)
            now[0] += seconds

        return ar.verify_agents(read, LOCATION, self.expected, sleep=sleep, clock=lambda: now[0])

    def reader(self, live, calls=None):
        def read(path):
            if calls is not None:
                calls.append(path)
            role = path.split('/')[3].split('?')[0]
            return live.get(role)
        return read

    def test_matching_server_is_read_once_per_role_with_no_polling(self):
        calls = []
        self.assertEqual(self.verify(self.reader(self.live, calls)), [])
        self.assertEqual(self.sleeps, [], 'a matching server is never polled')
        self.assertEqual(len(calls), len(ar.ROLES))
        self.assertTrue(all(LOCATION in c for c in calls), 'every read targets the explicit location')

    def test_a_cold_404_is_polled_every_half_second_until_it_matches(self):
        calls = []
        cold = {'fixer': 3}

        def read(path):
            calls.append(path)
            role = path.split('/')[3].split('?')[0]
            if role == 'fixer' and cold['fixer'] > 0:
                cold['fixer'] -= 1
                return None
            return self.live.get(role)

        self.assertEqual(self.verify(read), [])
        self.assertEqual(self.sleeps, [ar.READY_POLL_SECONDS] * 3)
        self.assertEqual(sum(1 for c in calls if c.startswith('/api/agent/fixer')), 4)

    def test_a_cold_404_that_never_loads_fails_closed_at_the_ten_second_deadline(self):
        live = dict(self.live)
        del live['explorer']
        calls = []
        problems = self.verify(self.reader(live, calls))
        self.assertEqual(problems, ['explorer: not resolved on the server'])
        self.assertEqual(ar.READY_DEADLINE_SECONDS, 10.0)
        self.assertLessEqual(sum(self.sleeps), ar.READY_DEADLINE_SECONDS, 'never sleeps past the shared deadline')
        self.assertGreater(sum(1 for c in calls if c.startswith('/api/agent/explorer')), 2, 'polled, not single-read')

    def test_a_present_wrong_value_is_reported_at_once_and_never_polled(self):
        live = copy.deepcopy(self.live)
        live['oracle']['model']['variant'] = 'low'
        calls = []
        problems = self.verify(self.reader(live, calls))
        self.assertEqual(problems, ["oracle: variant 'low' != 'high'"])
        self.assertEqual(sum(1 for c in calls if c.startswith('/api/agent/oracle')), 1, 'a wrong value is not retried')

    def test_a_wrong_model_is_reported(self):
        live = copy.deepcopy(self.live)
        live['oracle']['model']['id'] = 'other'
        self.assertIn('oracle: model fixture/other != fixture/fixture-alt', self.verify(self.reader(live)))

    def test_a_role_resolved_from_another_plugin_without_the_append_is_reported(self):
        # The controller's append text is the proof that OMO loaded this role with the controller's rules.
        live = copy.deepcopy(self.live)
        live['designer']['system'] = 'something else'
        self.assertEqual(self.verify(self.reader(live)),
                         ['designer: the controller append text is not in the effective system prompt'])

    def test_a_wrong_mode_is_reported(self):
        live = copy.deepcopy(self.live)
        live['orchestrator']['mode'] = 'subagent'
        problems = self.verify(self.reader(live))
        self.assertTrue(any(p.startswith('orchestrator: mode') for p in problems), problems)

    def test_role_mismatches_are_empty_for_a_matching_payload(self):
        self.assertEqual(ar.role_mismatches('oracle', self.live['oracle'], self.expected['oracle']), [])


if __name__ == '__main__':
    unittest.main()
