"""Derived native-agent definitions and the effective-agent verifier (issue #118). Offline: no server."""
import copy
import unittest

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import native_agents as na

LOCATION = '?location[directory]=%2Fexample%2Frepo'


def expected_for(role_models=None):
    return na.derived_agents(role_models or {})


def payload_of(expected, role):
    """What the server reports for a role that matches its derived definition."""
    want = expected[role]
    provider, _, model_id = (want.get('model') or 'fixture/fixture').partition('/')
    return {'id': role, 'mode': want['mode'], 'system': want['prompt'],
            'model': {'providerID': provider, 'id': model_id, 'variant': want.get('variant')}}


class DerivedAgentsTests(unittest.TestCase):
    def test_unset_roles_have_no_model_or_variant_keys(self):
        agents = expected_for()
        for role in na.ROLES:
            self.assertNotIn('model', agents[role])
            self.assertNotIn('variant', agents[role])

    def test_database_rows_set_model_and_variant_only_for_their_role(self):
        agents = expected_for({'oracle': {'model': 'openai/gpt-5', 'variant': 'high'},
                               'fixer': {'model': 'openai/gpt-5-mini', 'variant': None}})
        self.assertEqual({k: agents['oracle'][k] for k in ('model', 'variant')},
                         {'model': 'openai/gpt-5', 'variant': 'high'})
        self.assertEqual(agents['fixer']['model'], 'openai/gpt-5-mini')
        self.assertNotIn('variant', agents['fixer'])
        self.assertNotIn('model', agents['explorer'])

    def test_builtins_that_compete_with_the_roles_are_disabled(self):
        agents = expected_for()
        for name in ('build', 'general', 'explore', 'plan'):
            self.assertEqual(agents[name], {'disable': True})

    def test_orchestrator_may_delegate_only_to_the_four_roles(self):
        perm = expected_for()['orchestrator']['permission']
        self.assertEqual(perm['subagent'], {'*': 'deny', 'fixer': 'allow', 'oracle': 'allow',
                                            'designer': 'allow', 'explorer': 'allow'})

    def test_subagents_cannot_spawn_subagents(self):
        agents = expected_for()
        for role in ('fixer', 'oracle', 'designer', 'explorer'):
            self.assertEqual(agents[role]['permission']['subagent'], 'deny', role)
            self.assertEqual(agents[role]['mode'], 'subagent', role)

    def test_oracle_and_explorer_are_read_only(self):
        agents = expected_for()
        for role in ('oracle', 'explorer'):
            for tool in ('edit', 'write', 'patch'):
                self.assertEqual(agents[role]['permission'][tool], 'deny', f'{role}.{tool}')

    def test_every_role_prompt_points_at_the_repository_agents_file(self):
        for role in na.ROLES:
            self.assertIn('AGENTS.md', na.PROMPTS[role], role)

    def test_every_role_prompt_states_that_a_background_shell_timeout_is_ignored(self):
        # Issue #314: the controller plugin drops a background `timeout`; every role's prompt says so (AGENTS_RULE).
        for role in na.ROLES:
            self.assertIn('`timeout` on a `background: true` shell command is ignored', na.PROMPTS[role], role)

    def test_invalid_stored_values_are_refused_when_derived(self):
        with self.assertRaises(ValueError):
            expected_for({'fixer': {'model': 'no-slash', 'variant': None}})
        with self.assertRaises(ValueError):
            expected_for({'fixer': {'model': 'a/b', 'variant': 'bad variant'}})


class VerifierTests(unittest.TestCase):
    def setUp(self):
        self.expected = expected_for({'oracle': {'model': 'fixture/fixture-alt', 'variant': 'high'}})
        self.live = {role: payload_of(self.expected, role) for role in na.ROLES}
        self.sleeps = []

    def verify(self, read):
        """Injected clock: each sleep advances it, so the deadline is exact and no test waits for real time."""
        now = [0.0]

        def sleep(seconds):
            self.sleeps.append(seconds)
            now[0] += seconds

        return na.verify_agents(read, LOCATION, self.expected, sleep=sleep, clock=lambda: now[0])

    def reader(self, live, calls=None):
        def read(path):
            if calls is not None:
                calls.append(path)
            if path == f'/api/agent{LOCATION}':
                return []
            role = path.split('/')[3].split('?')[0]
            return live.get(role)
        return read

    def test_matching_server_is_read_once_per_role_with_no_polling(self):
        calls = []
        self.assertEqual(self.verify(self.reader(self.live, calls)), [])
        self.assertEqual(self.sleeps, [], 'a matching server is never polled')
        self.assertEqual(len(calls), len(na.ROLES))
        self.assertTrue(all(LOCATION in c for c in calls), 'every read targets the explicit location')

    def test_a_cold_404_is_polled_every_half_second_until_it_matches(self):
        calls = []
        cold = {'fixer': 3}  # three cold answers, then the role loads

        def read(path):
            calls.append(path)
            role = path.split('/')[3].split('?')[0]
            if role == 'fixer' and cold['fixer'] > 0:
                cold['fixer'] -= 1
                return None
            return self.live.get(role)

        self.assertEqual(self.verify(read), [])
        self.assertEqual(self.sleeps, [na.READY_POLL_SECONDS] * 3)
        self.assertEqual(sum(1 for c in calls if c.startswith('/api/agent/fixer')), 4)

    def test_a_cold_404_that_never_loads_fails_closed_at_the_ten_second_deadline(self):
        live = dict(self.live)
        del live['explorer']
        calls = []
        problems = self.verify(self.reader(live, calls))
        self.assertEqual(problems, ['explorer: not resolved on the server'])
        self.assertEqual(na.READY_DEADLINE_SECONDS, 10.0)
        self.assertLessEqual(sum(self.sleeps), na.READY_DEADLINE_SECONDS, 'never sleeps past the shared deadline')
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
        problems = self.verify(self.reader(live))
        self.assertIn('oracle: model fixture/other != fixture/fixture-alt', problems)

    def test_a_wrong_mode_or_prompt_is_reported(self):
        live = copy.deepcopy(self.live)
        live['orchestrator']['mode'] = 'subagent'
        live['designer']['system'] = 'something else'
        problems = self.verify(self.reader(live))
        self.assertTrue(any(p.startswith('orchestrator: mode') for p in problems), problems)
        self.assertIn('designer: system prompt differs from the derived definition', problems)

    def test_role_mismatches_are_empty_for_a_matching_payload(self):
        self.assertEqual(na.role_mismatches('oracle', self.live['oracle'], self.expected['oracle']), [])


if __name__ == '__main__':
    unittest.main()
