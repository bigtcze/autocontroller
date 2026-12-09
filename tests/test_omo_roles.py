"""OMO Slim owns model routing and independent review; controller owns GitHub gates."""
import importlib.util
from pathlib import Path
import unittest

spec=importlib.util.spec_from_file_location('omo_controller',str(Path(__file__).resolve().parents[1]/'autonomy-controller.py'))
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


class OmoRoleRouting(unittest.TestCase):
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

if __name__=='__main__':unittest.main()
