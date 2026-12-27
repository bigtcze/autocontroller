"""E2E acceptance for independent oracle review evidence (issue #48).

The REAL safe wrapper and the fake OpenCode V2 store run the coding session; the coding session's own
`oracle` descendant carries the snapshot that the controller reads. The gate's identity, freshness and
outcome-line rules are unit-tested in test_review_evidence_gate.py.

The controller reads only the session structure and the single final ORACLE_REVIEW_OUTCOME line; it
does not inspect review depth or content.
"""
import isolation  # noqa: E402, F401  (test isolation, issue #303)
from test_e2e_controller import R, SHA_ISSUE
from test_e2e_real_wrapper import RealWrapperBase


class RealWrapperReviewEvidenceTests(RealWrapperBase):
    """(iii) The real wrapper: the coding session's own oracle descendant decides whether merge may happen."""

    def setUp(self):
        super().setUp()
        self.world.add_project('alpha', R, 1)
        self.issue = self.gh.add_issue(R, title='Feature A', body='Implement A',
                                       project='example-owner/1', status='Backlog')

    def _script_with_oracle(self, descendant: dict):
        self.world.script('alpha', [
            {'output': 'AUTOCONTROLLER_SELECT_ISSUE #%d' % self.issue},
            {'actions': [{'gh': ['gh', 'pr', 'create', '--repo', R, '--title', 'Feature A',
                                 '--body', f'Closes #{self.issue}', '--head-sha', SHA_ISSUE]}],
             'descendants': [descendant],
             'output': 'fixer completed; oracle reviewed'},
        ])

    def _run_to_ci_then_green(self):
        self.drive('alpha', 1)  # selection
        self.drive('alpha', 1)  # coding through the real wrapper opens the PR
        pr = next(p for p in self.gh.read()['repos'][R]['prs'].values()
                  if p['state'] == 'open' and p['head']['sha'] == SHA_ISSUE)
        self.gh.set_checks(R, pr['number'], SHA_ISSUE, [{'name': 'required', 'bucket': 'pass'}])
        return pr['number']

    def test_real_wrapper_oracle_descendant_on_the_head_tree_allows_exact_sha_merge(self):
        self._script_with_oracle({'title': 'review', 'agent': 'oracle', 'outcome': 'succeeded',
                                  'snapshot_tree': 'head',
                                  'final_text': 'ORACLE_REVIEW_OUTCOME: approve tree={tree}'})
        number = self._run_to_ci_then_green()
        self.drive('alpha', 3)
        merges = self.merges()
        self.assertEqual(len(merges), 1)
        self.assertEqual(merges[0][-1], SHA_ISSUE)
        self.assertIn('--match-head-commit', merges[0])
        self.assertEqual(self.gh.pr(R, number)['state'], 'closed')

    def test_real_wrapper_changes_outcome_from_the_oracle_never_allows_merge(self):
        # The oracle's own final line says changes on the head tree: the real wrapper reads it, the gate routes
        # back to code with the negative feedback, and nothing merges.
        self._script_with_oracle({'title': 'review', 'agent': 'oracle', 'outcome': 'succeeded',
                                  'snapshot_tree': 'head',
                                  'final_text': 'Blocking issue found.\nORACLE_REVIEW_OUTCOME: changes tree={tree}'})
        number = self._run_to_ci_then_green()
        self.drive('alpha', 3)
        self.assertEqual(self.merges(), [], 'a completed negative oracle review never allows merge')
        self.assertEqual(self.gh.pr(R, number)['state'], 'open')
        cp = self.checkpoint()
        self.assertEqual(cp['phase'], 'code')
        self.assertIn('requested changes', cp['review_feedback'])

    def test_real_wrapper_interrupted_oracle_descendant_never_allows_merge(self):
        self._script_with_oracle({'title': 'review', 'agent': 'oracle', 'outcome': 'interrupted',
                                  'snapshot_tree': 'head'})
        number = self._run_to_ci_then_green()
        self.drive('alpha', 3)
        self.assertEqual(self.merges(), [], 'an interrupted oracle session is not review evidence')
        self.assertEqual(self.gh.pr(R, number)['state'], 'open')
        self.assertEqual(self.checkpoint()['phase'], 'code')

    def test_real_wrapper_wrong_format_oracle_verdict_never_merges_and_is_offered_one_clarification(self):
        # Observed live defect (PR #169): the oracle wrote `VERDICT: APPROVE` on the head tree, no outcome line.
        self._script_with_oracle({'title': 'review', 'agent': 'oracle', 'outcome': 'succeeded',
                                  'snapshot_tree': 'head', 'final_text': 'VERDICT: APPROVE'})
        number = self._run_to_ci_then_green()
        self.drive('alpha', 3)
        self.assertEqual(self.merges(), [], 'a verdict without the outcome line is not review evidence')
        self.assertEqual(self.gh.pr(R, number)['state'], 'open')
        cp = self.checkpoint()
        self.assertEqual(cp['phase'], 'code')
        self.assertIn('Continue oracle session', cp['review_feedback'])

    def test_real_wrapper_oracle_snapshot_on_a_different_tree_never_allows_merge(self):
        self._script_with_oracle({'title': 'review', 'agent': 'oracle', 'outcome': 'succeeded',
                                  'snapshot_tree': '5' * 40})
        number = self._run_to_ci_then_green()
        self.drive('alpha', 3)
        self.assertEqual(self.merges(), [], 'a snapshot of another tree is not review of this head')
        self.assertEqual(self.gh.pr(R, number)['state'], 'open')
        self.assertEqual(self.checkpoint()['phase'], 'code')


if __name__ == '__main__':
    import unittest
    unittest.main()
