import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import release_policy  # noqa: E402
import controller_parts  # noqa: E402
import controller_db as cdb

SPEC=importlib.util.spec_from_file_location("autonomy_controller",str(Path(__file__).resolve().parents[1]/"autonomy-controller.py"))
m=importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)
import controller_github  # noqa: E402
import controller_protocol  # noqa: E402
import controller_worker  # noqa: E402


def issue(n,status="Backlog",repo="example-owner/example-project"):
    return {"number":n,"status":status,"item_id":f"PVTI_{n}","title":f"Work {n}","url":f"https://github.com/{repo}/issues/{n}"}


class SelectionTests(unittest.TestCase):
    def test_filters_foreign_project_item(self):
        self.assertIsNone(controller_github.normalize_project_item({"content":{"type":"Issue","url":"https://github.com/other/repo/issues/5"}},"example-owner/example-project"))
    def test_filters_pr_project_item(self):
        self.assertIsNone(controller_github.normalize_project_item({"content":{"type":"PullRequest","url":"https://github.com/example-owner/example-project/pull/5"}},"example-owner/example-project"))
    def test_keeps_only_own_issue(self):
        o=controller_github.normalize_project_item({"id":"a","status":"Backlog","content":{"type":"Issue","url":"https://github.com/example-owner/example-project/issues/7"}},"example-owner/example-project")
        self.assertEqual(o["number"],7)
    def test_selection_is_an_agent_decision_not_status_or_priority_rank(self):
        prompt=controller_protocol.selection_prompt('example-owner/example-project', [issue(7,'Review'),issue(3,'Backlog')])
        self.assertIn('AUTOCONTROLLER_SELECT_ISSUE', prompt)
        self.assertIn('GitHub Project Issues', prompt)
        self.assertIn('only Issues you may select', prompt)
        self.assertNotIn('p0:0',prompt)

    def test_selection_verdict_one_number_or_no_action(self):
        self.assertEqual(controller_protocol.selection_verdict('Done\nAUTOCONTROLLER_SELECT_ISSUE #37'),37)
        self.assertIsNone(controller_protocol.selection_verdict('Reason: all blocked\nAUTOCONTROLLER_NO_ACTION'))
        for raw in ('no marker', 'AUTOCONTROLLER_SELECT_ISSUE #1\nAUTOCONTROLLER_SELECT_ISSUE #2',
                    'AUTOCONTROLLER_NO_ACTION\nAUTOCONTROLLER_SELECT_ISSUE #1'):
            with self.subTest(raw=raw), self.assertRaises(m.ControllerError):
                controller_protocol.selection_verdict(raw)

    def test_custom_project_status_is_not_silently_dropped(self):
        item=controller_github.normalize_project_item({'status':'Development Queue',
            'content':{'type':'Issue','url':'https://github.com/example-owner/example-project/issues/7'}},'example-owner/example-project')
        self.assertEqual(item['status'],'Development Queue')

    def test_renovate_login(self):
        repo="example-owner/example-project"
        same_repo={"head":{"ref":"renovate/go-something","repo":{"full_name":repo}},
                   "base":{"ref":"main","repo":{"full_name":repo}}}
        bot={"login":"renovate[bot]","type":"Bot","id":29139614}
        self.assertTrue(controller_github.is_renovate({"user":bot,**same_repo},repo))
        self.assertFalse(controller_github.is_renovate({"user":{"login":"dependabot[bot]","type":"Bot","id":1},**same_repo},repo))
        # Branch prefix alone is never identity.
        self.assertFalse(controller_github.is_renovate({"head":{"ref":"renovate/go-something"}},repo))

    def test_renovate_identity_rejects_impersonation(self):
        repo="example-owner/example-project"
        same_repo={"head":{"ref":"renovate/pkg","repo":{"full_name":repo}},
                   "base":{"ref":"main","repo":{"full_name":repo}}}
        for user in ({"login":"renovate","type":"User","id":5},             # human account named renovate
                     {"login":"renovate[bot]","type":"User","id":29139614}, # bot login, wrong type
                     {"login":"renovate[bot]","type":"Bot","id":1234},      # bot login, wrong id
                     {"login":"app/renovate","type":"Bot","id":29139614},   # no GraphQL author path
                     {"login":"renovate[bot]"}):                            # missing type/id
            with self.subTest(user=user):
                self.assertFalse(controller_github.is_renovate({"user":user,**same_repo},repo))
                self.assertFalse(release_policy.renovate_pr({"user":user,**same_repo},repo))
        self.assertTrue(controller_github.is_renovate({"user":{"login":"Renovate[bot]","type":"Bot","id":29139614},**same_repo},repo))

    def test_fork_renovate_pr_from_genuine_bot_rejected(self):
        repo="example-owner/example-project"
        fork={"user":{"login":"renovate[bot]","type":"Bot","id":29139614},
              "head":{"ref":"renovate/pkg","repo":{"full_name":"attacker/example-project"}},
              "base":{"ref":"main","repo":{"full_name":repo}}}
        self.assertFalse(controller_github.is_renovate(fork,repo))
        self.assertFalse(release_policy.renovate_pr(fork,repo))

    def test_missing_head_repository_rejected(self):
        repo="example-owner/example-project"
        bot={"login":"renovate[bot]","type":"Bot","id":29139614}
        no_head={"user":bot,"head":{"ref":"renovate/pkg","repo":None},"base":{"ref":"main","repo":{"full_name":repo}}}
        self.assertFalse(controller_github.is_renovate(no_head,repo))
        self.assertFalse(controller_github.is_renovate({"user":bot,"head":{"ref":"renovate/pkg"}},repo))

    def test_renovate_issue_filter_uses_identity_not_login_text(self):
        self.assertTrue(release_policy.is_renovate_identity({"login":"renovate[bot]","type":"Bot","id":29139614}))
        self.assertFalse(release_policy.is_renovate_identity({"login":"renovate","type":"User","id":29139614}))
    def test_ordinary_failure_text_is_not_quota_evidence(self):
        # Quota classification comes from owned native-turn observations, not prose.
        self.assertFalse(controller_parts.defines(m, 'QUOTA_ERROR'))
    def test_project_metadata_supports_default_todo_status(self):
        gp=m.GitHubProject("example-owner/example-project","example-owner",1)
        def fake(*args,**kwargs):
            return {"id":"PVT1"} if "view" in args else {"fields":[{"name":"Status","id":"FIELD","options":[{"name":"Todo","id":"a"},{"name":"In Progress","id":"b"},{"name":"Done","id":"c"}]}]}
        with patch.object(controller_github,"gh_json",side_effect=fake):
            gp.ensure_metadata()
        self.assertEqual(gp.project_id,"PVT1")
        self.assertEqual(gp.options["todo"],"a")
    def test_distinct_github_projects_enforced(self):
        cfg={"projects":[
            {"name":"example-project","repo":"example-owner/example-project","directory":"/home/example/repositories/example-project","project_owner":"example-owner","project_number":1},
            {"name":"pve","repo":"example-owner/example-exporter","directory":"/home/example/repositories/example-exporter","project_owner":"example-owner","project_number":1},
        ]}
        with self.assertRaises(m.ControllerError):m.validate_config(cfg)
    def test_autocontroller_release_must_use_canonical_blocker_label(self):
        def cfg(repo,label=None,**top):
            rc={"enabled":True}
            if label is not None: rc["blocker_label"]=label
            return {"projects":[{"name":"demo","repo":repo,"directory":"/home/example/repositories/demo",
                                 "project_owner":"example-owner","project_number":1,"release":rc}],**top}
        canonical=release_policy.RELEASE_BLOCKER_LABEL
        with self.assertRaises(m.ControllerError):m.validate_config(cfg("bigtcze/autocontroller","ship-blocker"))
        with self.assertRaises(m.ControllerError):m.validate_config(cfg("BigTCZE/AutoController","ship-blocker"))
        m.validate_config(cfg("bigtcze/autocontroller",canonical))
        m.validate_config(cfg("bigtcze/autocontroller"))
        # Other repositories keep their configurable label.
        m.validate_config(cfg("example-owner/demo","ship-blocker"))
        # The conflict follows update_repository, the repository that really publishes the controller.
        with self.assertRaises(m.ControllerError):m.validate_config(cfg("example-owner/demo","ship-blocker",update_repository="example-owner/demo"))
        m.validate_config(cfg("example-owner/demo",canonical,update_repository="example-owner/demo"))
        m.validate_config(cfg("example-owner/demo","ship-blocker",update_repository="bigtcze/autocontroller"))
    def test_numeric_globals_the_controller_reads_are_refused_with_controller_error_when_unusable(self):
        # B1: a bad int()-read value is a ControllerError, never a bare ValueError/TypeError.
        base={"projects":[{"name":"demo","repo":"example-owner/demo","directory":"/home/example/repositories/demo",
                           "project_owner":"example-owner","project_number":1}]}
        for key,value in (("poll_seconds","soon"),("poll_seconds",0),("poll_seconds",True),("retry_max_seconds",None),
                          ("cycle_timeout_seconds",-1),("release_decision_timeout_seconds",10),
                          ("poll_seconds",float("inf")),("release_decision_timeout_seconds",float("-inf"))):
            with self.subTest(key=key,value=value), self.assertRaises(m.ControllerError):
                m.validate_config({**base,key:value})
        m.validate_config({**base,"poll_seconds":300,"post_cycle_seconds":0,"log_max_bytes":2*1024**3})
    def test_standard_upgrades_is_authorized_only_by_a_real_boolean(self):
        base={"projects":[{"name":"demo","repo":"example-owner/demo","directory":"/home/example/repositories/demo",
                           "project_owner":"example-owner","project_number":1,"bootstrap_issue":5,"standard_version":"1"}]}
        m.validate_config(base)  # a project bootstrapped on an earlier standard keeps loading
        for value in (True,False): m.validate_config({**base,"standard_upgrades":value})
        for value in ("true",1,None):
            with self.subTest(value=value), self.assertRaises(m.ControllerError):
                m.validate_config({**base,"standard_upgrades":value})
        for version in ("v1","0","",None):
            with self.subTest(version=version), self.assertRaises(m.ControllerError):
                m.validate_config({"projects":[{**base["projects"][0],"standard_version":version}]})
    def test_legacy_release_decision_agent_key_is_ignored_and_the_config_still_loads(self):
        # A config from before the controller-owned decision agent still names release_decision_agent.
        # The key has no effect, so the config must load, and a bad value must not fail either.
        base={"projects":[{"name":"demo","repo":"example-owner/demo","directory":"/home/example/repositories/demo",
                           "project_owner":"example-owner","project_number":1}]}
        for legacy in ("explorer","build","not a valid agent name!"):
            with self.subTest(agent=legacy):
                m.validate_config({**base,"release_decision_agent":legacy,"release_decision_timeout_seconds":300})
        example=json.loads((Path(__file__).resolve().parents[1]/"config.example.json").read_text(encoding="utf-8"))
        self.assertNotIn("release_decision_agent",example,"the example config no longer ships the dead key")
        self.assertEqual(list(release_policy.DECISION_AGENT_CONFIG["agents"]),[release_policy.DECISION_AGENT])

    def test_project_list_fails_closed_on_truncation(self):
        gp=m.GitHubProject("example-owner/example-project","example-owner",1)
        page={"data":{"repositoryOwner":{"projectV2":{"items":{"totalCount":100,"pageInfo":{"hasNextPage":False,"endCursor":None},"nodes":[]}}}}}
        with patch.object(controller_github,"gh_call",return_value=(0,json.dumps(page),"")):
            with self.assertRaises(m.ControllerError):gp.active_items()
    def test_pr_completion_url_validation(self):
        self.assertTrue(controller_github.PR_URL.match("https://github.com/example-owner/example-project/pull/14"))
    def test_state_write_is_atomic_and_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"a.json"
            m.json_atomic(p,{"a":1})
            self.assertEqual(m.json_read(p),{"a":1})
            self.assertEqual(p.stat().st_mode&0o777,0o600)


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg={"name":"example-project","repo":"example-owner/example-project","directory":"/home/example/repositories/example-project","project_owner":"example-owner","project_number":1,"release":{"enabled":False}}
        global_cfg={"state_dir":self.tmp.name,"wrapper":"/tmp/wrapper","opencode":"/tmp/opencode"}
        import threading
        self.w=controller_worker.ProjectWorker(cfg,global_cfg,threading.Event(),threading.Lock())
        cdb.assign_roles(cdb.register_project(Path(self.tmp.name),"example-project","example-owner/example-project",cfg["directory"]))
        self.addCleanup(self.w.close)
        self.checkout=patch.object(self.w.checkout,"checkout_neutral",return_value=True)
        self.checkout.start();self.addCleanup(self.checkout.stop)
        # The one-time legacy reconciliation has its own offline tests (test_release_coordinator.py).
        self.w.workflow.reconcile_legacy_workflow_issues=lambda: None
    def test_retry_persists_between_instances(self):
        with patch.object(m.time,"time",return_value=100):self.w.state.retry("issue:3","temporary",600)
        self.assertGreater(self.w.state.retry_map()["issue:3"]["until"],600)
        self.assertEqual(self.w.state.retry_map()["issue:3"]["failures"],1)
    def test_idle_does_not_spawn_opencode(self):
        with patch.object(self.w.state,"quota_blocked",return_value=False),patch.object(self.w.state.project,"active_items",return_value=[]),patch.object(controller_github,"renovate_prs",return_value=[]),patch.object(self.w.execution,"run_wrapper") as wrapper:
            self.assertEqual(self.w.one_iteration(),self.w.idle_poll_seconds())
            wrapper.assert_not_called()

    def test_idle_polls_are_spread_by_a_stable_per_project_offset(self):
        offset=controller_worker.idle_poll_offset("example-project",300)
        self.assertTrue(0<=offset<30)
        self.assertEqual(self.w.idle_poll_seconds(),300+offset)
        # Stable across restarts, and different projects get different offsets (no lockstep polling).
        self.assertEqual(controller_worker.idle_poll_offset("example-project",300),offset)
        self.assertEqual({controller_worker.idle_poll_offset(n,300) for n in ("alpha","beta","gamma","delta","epsilon")}!={offset},True)
        self.assertEqual(controller_worker.idle_poll_offset("example-project",9),0)     # small intervals get no offset

    def test_only_idle_polls_get_the_offset_not_ci_or_post_cycle(self):
        # Post-cycle, CI and release delays keep their configured values: the offset is idle-only.
        self.w.state.global_cfg={"state_dir":self.tmp.name,"ci_poll_seconds":90,"post_cycle_seconds":15}
        self.assertEqual(self.w.next_cycle_delay(),15)
        cdb.seed_checkpoint(self.w,{"kind":"issue","number":1,"phase":"ci",
                                    "url":"https://github.com/example-owner/example-project/issues/1"})
        self.assertEqual(self.w.next_cycle_delay(),90)
        self.assertNotEqual(self.w.idle_poll_seconds(),self.w.interval)
    def test_renovate_has_priority_over_backlog(self):
        pr={"number":42,"html_url":"https://github.com/example-owner/example-project/pull/42"}
        with patch.object(self.w.state,"quota_blocked",return_value=False),patch.object(self.w.state.project,"active_items",return_value=[]) as items,patch.object(controller_github,"renovate_prs",return_value=[pr]),patch.object(controller_github,"pr_data",return_value={**pr,"state":"open"}),patch.object(self.w,"_cycle") as cycle:
            self.w.one_iteration()
            cycle.assert_called_once_with("renovate",42,pr["html_url"],None)
            items.assert_not_called()  # an existing Renovate PR does not depend on the board
    def test_pending_cycle_recovery_first(self):
        cdb.seed_checkpoint(self.w,{"kind":"issue","number":3,"url":"https://github.com/example-owner/example-project/issues/3"})
        cdb.seed_marker(self.w.state.state_home,self.w.state.name,{'status':'resuming','session_id':'ses-test'})
        with patch.object(self.w.state,"quota_blocked",return_value=False),patch.object(self.w.execution,'observe_pending',return_value={'state':'settled','evidence':[],'text':''}),patch.object(self.w,"_cycle") as cycle,patch.object(self.w.state.project,"active_items") as items:
            self.w.one_iteration()
            cycle.assert_called_once()
            items.assert_not_called()  # a verified checkpoint does not depend on the board
    def test_quota_observation_state_survives_restart(self):
        self.w.state.quota.report_failures('project:example-project', [
            {'model': ('provider-x', 'model-y', 'default'), 'terminal_id': 'ses-test/msg-test'}])
        restarted=controller_worker.ProjectWorker(self.w.state.cfg, {'state_dir': self.tmp.name, 'wrapper':'/tmp/wrapper',
                                              'opencode':'/tmp/opencode'}, self.w.state.stop, self.w.state.quota.lock)
        self.addCleanup(restarted.close)
        self.assertTrue(restarted.state.quota_blocked())
    def test_run_cycle_no_auto_done_if_issue_remains_open(self):
        with patch.object(self.w.gates,"related_pr",return_value=None),patch.object(self.w.execution,"run_wrapper",return_value=(0,"")),patch.object(controller_github,"issue_state",return_value="open"),patch.object(self.w.state,"retry") as retry:
            self.w._cycle("issue",7,"https://github.com/example-owner/example-project/issues/7",None)
            retry.assert_called_once()
    def test_closed_issue_without_verified_pr_never_sets_done(self):
        item=issue(7,"In Progress")
        with patch.object(self.w.gates,"related_pr",return_value=None),patch.object(self.w.execution,"run_wrapper") as run,patch.object(controller_github,"issue_state",return_value="closed"),patch.object(self.w.state.project,"set_status") as setter,patch.object(self.w.checkout,"checkout_neutral",return_value=True):
            self.w._cycle("issue",7,item["url"],item)
            run.assert_not_called()
            setter.assert_not_called()
    def test_ordinary_failure_text_does_not_create_quota_block(self):
        with patch.object(self.w.gates,"related_pr",return_value=None),patch.object(self.w.execution,"run_wrapper",return_value=(78,"429 rate limit in source fixture")),patch.object(controller_github,"issue_state",return_value="open"):
            self.w._cycle("issue",7,"url",None)
        self.assertFalse(self.w.state.quota_blocked())

if __name__=="__main__":unittest.main()
