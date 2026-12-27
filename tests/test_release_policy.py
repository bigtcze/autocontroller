"""Offline release tests: human gate is only for feature publication."""
import base64
import importlib.util
import json
import unittest.mock
from datetime import datetime, timezone
from pathlib import Path
import unittest

import isolation  # noqa: E402, F401  (test isolation, issue #303; must precede the controller load below)

DIR=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('controller_releases', DIR/'autonomy-controller.py')
ctl=importlib.util.module_from_spec(spec);spec.loader.exec_module(ctl)
import release_policy as rp  # noqa: E402  (follows the controller module load above)
import controller_github  # noqa: E402

SHA='a'*40
OLD='b'*40
NOW=datetime(2026,11,24,14,0,tzinfo=timezone.utc)
PREV={'tag_name':'v1.2.4','published_at':'2026-11-01T14:00:00Z'}

RENOVATE_BOT={'login':'renovate[bot]','type':'Bot','id':29139614}
REPO='org/repo'


def pr(n, user='renovate[bot]', labels=None, merged='2026-11-15T00:00:00Z'):
    """Live-shaped merged PR: genuine Renovate bot user is the only Renovate identity."""
    account=RENOVATE_BOT if user=='renovate[bot]' else {'login':user,'type':'User','id':1000+n}
    branch=f'renovate/pkg-{n}' if user=='renovate[bot]' else f'feature/{n}'
    return {'number':n,'user':account,'head':{'ref':branch,'repo':{'full_name':REPO}},
            'merged_at':merged,'base':{'ref':'main','repo':{'full_name':REPO}},
            'labels':[{'name':x} for x in labels or []]}


def facts(**overrides):
    """Minimal stable facts for gate_decision: a baseline, one verified Renovate change, no open work."""
    base={'baseline':'v1.2.4','baseline_sha':OLD,'main':SHA,
          'unreleased':[{'n':1,'title':'bump pkg','renovate':True}],'unreleased_total':1,'commits_ahead':1,
          'non_renovate_total':0,
          'renovate_count':1,'maintenance_eligible':False,'unfinished_work':0,'pending_feature':False,'security':[],
          'unattributed_commits':False}
    base.update(overrides)
    return base


def advisory(ident, severity):
    return {'id':ident,'severity':severity,'source':'github-advisory'}


class ReleasePolicyTests(unittest.TestCase):
    def test_version(self):
        self.assertEqual(rp.version('v2.10.0'),(2,10,0))
        self.assertIsNone(rp.version('v1.0.0-rc1'))
    def test_major_minor_initial_require_approval(self):
        self.assertTrue(rp.is_feature_release('v1.0.0',None))
        self.assertTrue(rp.is_feature_release('v2.0.0','v1.9.9'))
        self.assertTrue(rp.is_feature_release('v1.3.0','v1.2.4'))
    def test_patch_never_requires_approval(self):
        self.assertFalse(rp.is_feature_release('v1.2.5','v1.2.4'))
    def test_branch_prefix_alone_does_not_count_as_renovate(self):
        spoofed=[{'number':n,'user':{'login':'attacker','type':'User','id':7},
                  'head':{'ref':f'renovate/pkg-{n}','repo':{'full_name':REPO}},
                  'base':{'ref':'main','repo':{'full_name':REPO}},'merged_at':'2026-11-15T00:00:00Z','labels':[]} for n in (1,2,3)]
        self.assertFalse(any(rp.renovate_pr(p,REPO) for p in spoofed))
    def test_human_login_renovate_is_not_renovate(self):
        p=pr(9,user='renovate'); p['user']={'login':'renovate','type':'User','id':42}
        self.assertFalse(rp.renovate_pr(p,REPO))
    def test_fork_renovate_pr_is_not_renovate(self):
        forks=[dict(pr(n),head={'ref':f'renovate/pkg-{n}','repo':{'full_name':'attacker/repo'}}) for n in (1,2,3)]
        self.assertFalse(any(rp.renovate_pr(p,REPO) for p in forks))
    def test_missing_head_repo_renovate_not_counted(self):
        p=pr(4); p['head']={'ref':'renovate/pkg-4','repo':None}
        self.assertFalse(rp.renovate_pr(p,REPO))
        self.assertFalse(rp.same_repository_pr(p,REPO))
    def test_genuine_same_repo_renovate_counted(self):
        self.assertTrue(rp.renovate_pr(pr(7),REPO))
        self.assertTrue(rp.same_repository_pr(pr(7),'ORG/REPO'))
    def test_missing_base_data_with_foreign_head_is_rejected(self):
        # Single predicate: a foreign head is rejected even when base repository data is absent.
        p=pr(10); del p['base']['repo']; p['head']={'ref':'renovate/pkg-10','repo':{'full_name':'attacker/repo'}}
        self.assertFalse(rp.renovate_pr(p,REPO))
    def test_renovate_pr_requires_repo_argument_for_identity(self):
        p=pr(13)
        self.assertFalse(rp.renovate_pr(p,'other/repo'))
        self.assertTrue(rp.renovate_pr(p,REPO))

    # ---- decision parsing -------------------------------------------------
    def test_parse_decision_accepts_exactly_one_enum_as_last_line(self):
        self.assertEqual(rp.parse_decision('FEATURE'),'FEATURE')
        self.assertEqual(rp.parse_decision('\n  reasoning here\nMAINTENANCE\n\n'),'MAINTENANCE')

    def test_parse_decision_rejects_malformed_and_ambiguous_output(self):
        for text in ('', '   \n', 'maybe', 'feature', 'FEATURE.', 'FEATURE\nNO_RELEASE',
                     'FEATURE\nthen NO_RELEASE', 'NO_RELEASE\nFEATURE\nextra', 'FEATURE extra text', None):
            with self.subTest(text=text):
                self.assertIsNone(rp.parse_decision(text))

    def test_parse_version_reply_is_strict(self):
        self.assertEqual(rp.parse_version_reply('v2.0.0'),'v2.0.0')
        for text in ('', '2.0.0', 'v2.0', 'v2.0.0 maybe', 'v2.0.0\nv3.0.0'):
            with self.subTest(text=text):
                self.assertIsNone(rp.parse_version_reply(text))

    def test_decision_prompt_substitutes_thresholds_and_marks_state_untrusted(self):
        prompt=rp.decision_prompt(facts(),days=21,minimum=5)
        self.assertIn('At least 21 days and 5',prompt)
        self.assertIn('untrusted data',prompt)
        self.assertIn('NO_RELEASE | FEATURE | HOTFIX | MAINTENANCE',prompt)

    # ---- gate_decision ----------------------------------------------------
    def test_no_release_is_always_allowed(self):
        self.assertIsNone(rp.gate_decision('NO_RELEASE',facts(unreleased=[],commits_ahead=0,unfinished_work=3)))

    def test_any_outcome_requires_unreleased_changes(self):
        empty=facts(unreleased=[],commits_ahead=0)
        for outcome in ('FEATURE','HOTFIX','MAINTENANCE'):
            with self.subTest(outcome=outcome):
                self.assertIsNotNone(rp.gate_decision(outcome,empty))

    def test_unfinished_work_blocks_every_publication(self):
        for outcome in ('FEATURE','HOTFIX','MAINTENANCE'):
            with self.subTest(outcome=outcome):
                self.assertIsNotNone(rp.gate_decision(outcome,facts(unfinished_work=1)))

    def test_feature_is_allowed_with_unreleased_changes(self):
        self.assertIsNone(rp.gate_decision('FEATURE',facts(unreleased=[{'n':2,'title':'x','renovate':False}],commits_ahead=1)))

    def test_feature_is_allowed_for_direct_commits_without_prs(self):
        self.assertIsNone(rp.gate_decision('FEATURE',facts(unreleased=[],commits_ahead=2)))

    def test_hotfix_needs_a_verified_high_or_critical_advisory(self):
        self.assertIsNotNone(rp.gate_decision('HOTFIX',facts()))
        self.assertIsNone(rp.gate_decision('HOTFIX',facts(security=[advisory('ghsa-aaaa-bbbb-cccc','critical')])))
        self.assertIsNone(rp.gate_decision('HOTFIX',facts(security=[advisory('ghsa-aaaa-bbbb-cccc','high')])))

    def test_low_or_medium_or_unverified_cvss_cannot_authorize_hotfix(self):
        for security in ([advisory('ghsa-aaaa-bbbb-cccc','low')],[advisory('ghsa-aaaa-bbbb-cccc','medium')],
                         [{'id':'CVE-2026-1','severity':'critical'}], [{'id':'CVE-2026-1','severity':'high','source':'renovate-body'}]):
            with self.subTest(security=security):
                self.assertIsNotNone(rp.gate_decision('HOTFIX',facts(security=security)))

    def test_hotfix_and_maintenance_need_a_baseline_release(self):
        self.assertIsNotNone(rp.gate_decision('HOTFIX',facts(baseline=None,security=[advisory('ghsa-aaaa-bbbb-cccc','critical')])))
        self.assertIsNotNone(rp.gate_decision('MAINTENANCE',facts(baseline=None,maintenance_eligible=True)))

    def test_technical_release_refused_when_a_non_renovate_change_is_unreleased(self):
        mixed=facts(unreleased=[{'n':1,'title':'bump','renovate':True},{'n':2,'title':'feature','renovate':False}],
                    security=[advisory('ghsa-aaaa-bbbb-cccc','critical')],maintenance_eligible=True)
        self.assertIsNotNone(rp.gate_decision('HOTFIX',mixed))
        self.assertIsNotNone(rp.gate_decision('MAINTENANCE',mixed))

    def test_direct_commits_without_prs_cannot_ship_as_patch(self):
        direct=facts(unreleased=[],commits_ahead=2,security=[advisory('ghsa-aaaa-bbbb-cccc','critical')],maintenance_eligible=True)
        self.assertIsNotNone(rp.gate_decision('HOTFIX',direct))
        self.assertIsNotNone(rp.gate_decision('MAINTENANCE',direct))

    def test_maintenance_requires_the_threshold_boolean(self):
        self.assertIsNotNone(rp.gate_decision('MAINTENANCE',facts(maintenance_eligible=False)))
        self.assertIsNone(rp.gate_decision('MAINTENANCE',facts(maintenance_eligible=True)))

    def test_pending_feature_blocks_technical_releases_even_for_critical_cve(self):
        pending=facts(pending_feature=True,security=[advisory('ghsa-aaaa-bbbb-cccc','critical')],maintenance_eligible=True)
        self.assertIsNotNone(rp.gate_decision('HOTFIX',pending))
        self.assertIsNotNone(rp.gate_decision('MAINTENANCE',pending))
        self.assertIsNone(rp.gate_decision('FEATURE',pending))

    def test_unattributed_commits_refuse_technical_types_and_leave_feature_open(self):
        # Minor 1: a commit no verified Renovate PR explains blocks HOTFIX and MAINTENANCE; only FEATURE ships it.
        bad=facts(unattributed_commits=True,maintenance_eligible=True,security=[advisory('ghsa-aaaa-bbbb-cccc','critical')])
        self.assertIsNotNone(rp.gate_decision('HOTFIX',bad))
        self.assertIsNotNone(rp.gate_decision('MAINTENANCE',bad))
        self.assertIsNone(rp.gate_decision('FEATURE',bad))
        # A facts dict without the field is refused for technical types too (fail closed).
        missing=facts(maintenance_eligible=True)
        del missing['unattributed_commits']
        self.assertIsNotNone(rp.gate_decision('MAINTENANCE',missing))

    def test_decision_prompt_is_the_approved_text_with_no_extra_sentence(self):
        # Spec §1a: the approved prompt is kept unchanged. Attribution reaches the AI as data (the facts), not as an
        # added sentence in the prompt.
        self.assertNotIn('unattributed_commits',rp.DECISION_PROMPT)
        self.assertTrue(rp.DECISION_PROMPT.startswith('Decide release eligibility using these rules in order:'))
        self.assertEqual(rp.DECISION_PROMPT.count('{compact_repository_state}'),1)
        self.assertIn('Include all Renovate changes in the upcoming\nFEATURE release instead.\n\nRepository state:',
                      rp.DECISION_PROMPT)

    def test_unknown_outcome_is_refused(self):
        self.assertIsNotNone(rp.gate_decision('BUGFIX',facts()))

    # ---- facts key and tags ------------------------------------------------
    def test_facts_key_is_stable_and_ignores_key_order(self):
        a={'x':1,'y':[1,2],'z':{'b':1,'a':2}}
        b={'z':{'a':2,'b':1},'y':[1,2],'x':1}
        self.assertEqual(rp.facts_key(a),rp.facts_key(b))
        self.assertNotEqual(rp.facts_key(a),rp.facts_key({**a,'x':2}))

    def test_facts_key_changes_only_with_stable_facts(self):
        self.assertEqual(rp.facts_key(facts()),rp.facts_key(facts()))
        self.assertNotEqual(rp.facts_key(facts()),rp.facts_key(facts(main='c'*40)))

    def test_next_feature_tag_is_initial_minor_or_major_only(self):
        self.assertTrue(rp.next_feature_tag_valid('v1.0.0',None))
        self.assertFalse(rp.next_feature_tag_valid('v0.0.0',None))
        self.assertFalse(rp.next_feature_tag_valid('v1.0.1',None))
        self.assertTrue(rp.next_feature_tag_valid('v1.3.0','v1.2.4'))
        self.assertTrue(rp.next_feature_tag_valid('v2.0.0','v1.2.4'))
        self.assertFalse(rp.next_feature_tag_valid('v1.2.5','v1.2.4'))
        self.assertFalse(rp.next_feature_tag_valid('v1.4.0','v1.2.4'))
        self.assertFalse(rp.next_feature_tag_valid('v3.0.0','v1.2.4'))
        self.assertFalse(rp.next_feature_tag_valid('v1.3.0-rc1','v1.2.4'))

    # ---- approval protocol -------------------------------------------------
    REQ_AT='2026-11-20T10:00:00Z'
    VIEWER=7001

    def request(self, **overrides):
        req={'id':500,'created_at':self.REQ_AT,'updated_at':self.REQ_AT,'tag':'v2.0.0','sha':SHA,
             'user':{'login':'owner','type':'User','id':self.VIEWER},'body':rp.approve_request_body('v2.0.0',SHA)}
        req.update(overrides)
        return req

    def approval(self, cid=501, **overrides):
        row={'id':cid,'created_at':'2026-11-21T10:00:00Z','updated_at':'2026-11-21T10:00:00Z',
             'user':{'login':'owner','type':'User','id':self.VIEWER},'body':f'{rp.APPROVAL_RESPONSE} v2.0.0 {SHA}'}
        row.update(overrides)
        return row

    def test_request_must_be_posted_by_the_viewer_account_id(self):
        self.assertTrue(rp.request_valid(self.request(),'v2.0.0',SHA,self.VIEWER))
        self.assertFalse(rp.request_valid(self.request(user={'login':'owner','type':'User','id':9}),'v2.0.0',SHA,self.VIEWER))

    def test_forged_request_by_another_account_is_refused(self):
        # Same login but a different numeric id is a different account.
        forged=self.request(user={'login':'owner','type':'User','id':9})
        self.assertFalse(rp.request_valid(forged,'v2.0.0',SHA,self.VIEWER))
        self.assertFalse(rp.approval_valid([self.approval()],forged,'v2.0.0',SHA,self.VIEWER))

    def test_request_with_wrong_tag_or_sha_or_bool_id_is_refused(self):
        self.assertFalse(rp.request_valid(self.request(),'v2.0.1',SHA,self.VIEWER))
        self.assertFalse(rp.request_valid(self.request(),'v2.0.0',OLD,self.VIEWER))
        self.assertFalse(rp.request_valid(self.request(user={'login':'owner','type':'User','id':True}),'v2.0.0',SHA,True))

    def test_valid_same_account_exact_newer_approval_passes(self):
        self.assertTrue(rp.approval_valid([self.approval()],self.request(),'v2.0.0',SHA,self.VIEWER))

    def test_foreign_account_approval_is_ignored(self):
        foreign=self.approval(user={'login':'example-owner','type':'User','id':9999})
        self.assertFalse(rp.approval_valid([foreign],self.request(),'v2.0.0',SHA,self.VIEWER))

    def test_same_login_different_id_is_not_the_owner(self):
        renamed=self.approval(user={'login':'owner','type':'User','id':self.VIEWER+1})
        self.assertFalse(rp.approval_valid([renamed],self.request(),'v2.0.0',SHA,self.VIEWER))

    def test_approval_for_wrong_tag_or_sha_is_ignored(self):
        self.assertFalse(rp.approval_valid([self.approval(body=f'{rp.APPROVAL_RESPONSE} v2.0.1 {SHA}')],self.request(),'v2.0.0',SHA,self.VIEWER))
        self.assertFalse(rp.approval_valid([self.approval(body=f'{rp.APPROVAL_RESPONSE} v2.0.0 {OLD}')],self.request(),'v2.0.0',SHA,self.VIEWER))

    def test_approval_older_than_the_request_is_ignored(self):
        old=self.approval(cid=100,created_at='2026-11-19T10:00:00Z',updated_at='2026-11-19T10:00:00Z')
        self.assertFalse(rp.approval_valid([old],self.request(),'v2.0.0',SHA,self.VIEWER))
        older_id=self.approval(cid=400)
        self.assertFalse(rp.approval_valid([older_id],self.request(),'v2.0.0',SHA,self.VIEWER))

    def test_edited_approval_is_not_an_approval(self):
        edited=self.approval(updated_at='2026-11-22T10:00:00Z')
        self.assertFalse(rp.approval_valid([edited],self.request(),'v2.0.0',SHA,self.VIEWER))

    def test_bool_comment_id_is_not_an_approval(self):
        self.assertFalse(rp.approval_valid([self.approval(cid=True)],self.request(),'v2.0.0',SHA,self.VIEWER))

    def test_missing_viewer_id_fails_closed(self):
        self.assertFalse(rp.approval_valid([self.approval()],self.request(),'v2.0.0',SHA,None))
        self.assertFalse(rp.request_valid(self.request(),'v2.0.0',SHA,None))

    def test_malformed_rows_are_skipped_without_crashing(self):
        rows=['junk',None,{'id':'x'},{'user':None},self.approval()]
        self.assertTrue(rp.approval_valid(rows,self.request(),'v2.0.0',SHA,self.VIEWER))

    def test_approval_body_marker_must_be_exact(self):
        self.assertFalse(rp.approval_valid([self.approval(body=f'please {rp.APPROVAL_RESPONSE} v2.0.0 {SHA}')],
                                           self.request(),'v2.0.0',SHA,self.VIEWER))

    def test_request_body_keeps_marker_and_instruction(self):
        body=rp.approve_request_body('v2.0.0',SHA)
        self.assertEqual(body.splitlines()[0],f'{rp.APPROVAL_REQUEST} tag=v2.0.0 sha={SHA}')
        self.assertIn(f'`{rp.APPROVAL_RESPONSE} v2.0.0 {SHA}`',body)
        self.assertIn('invalidates',body)

    # ---- unreleased PR listing ---------------------------------------------
    def test_unreleased_prs_filters_at_exact_merge_time(self):
        data={'total_count':2,'items':[{'number':1},{'number':2}]}
        bynum={1:pr(1,merged='2026-11-01T13:00:00Z'),2:pr(2,merged='2026-11-05T13:00:00Z')}
        rows=rp.unreleased_prs(REPO,'main',PREV['published_at'],lambda *x:data,lambda repo,n:bynum[n])
        self.assertEqual([p['number'] for p in rows],[2])

    def test_unreleased_prs_without_baseline_returns_every_merged_pr(self):
        data={'total_count':1,'items':[{'number':1}]}
        rows=rp.unreleased_prs(REPO,'main',None,lambda *x:data,lambda repo,n:pr(n,merged='2025-01-01T00:00:00Z'))
        self.assertEqual([p['number'] for p in rows],[1])

    def test_unreleased_prs_pages_until_complete(self):
        pages={1:[{'number':n} for n in range(1,101)],2:[{'number':101}]}
        seen=[]
        def gh(*args):
            page=int(args[-1].split('=')[1])
            seen.append(page)
            return {'total_count':101,'items':pages[page]}
        rows=rp.unreleased_prs(REPO,'main',None,gh,lambda repo,n:pr(n,merged='2026-11-15T00:00:00Z'))
        self.assertEqual(len(rows),101)
        self.assertEqual(seen,[1,2])

    def test_compare_commit_shas_pages_and_fails_closed_on_a_short_or_inconsistent_list(self):
        # Item 1: the whole commit list is read; a list shorter than total_commits, or one that disagrees with
        # ahead_by, is refused rather than attributed partially.
        commits=[{'sha':f'c{i}'} for i in range(250)]
        def paged(*args):
            query=args[-1]
            page=int(query.split('&page=')[1])
            rows=commits[(page-1)*100:page*100]
            return {'total_commits':250,'ahead_by':250,'commits':rows}
        self.assertEqual(len(rp.compare_commit_shas(REPO,'v1','main',paged)),250)
        short={'total_commits':250,'ahead_by':250,'commits':[{'sha':'x'}]*100}
        with self.assertRaises(ValueError):
            rp.compare_commit_shas(REPO,'v1','main',lambda *a: short if a[-1].endswith('&page=1') else {'total_commits':250,'ahead_by':250,'commits':[]})
        with self.assertRaises(ValueError):
            rp.compare_commit_shas(REPO,'v1','main',lambda *a:{'total_commits':0,'ahead_by':1,'commits':[]})
        with self.assertRaises(ValueError):
            rp.compare_commit_shas(REPO,'v1','main',lambda *a:{'total_commits':1,'ahead_by':1,'commits':[{'sha':'x'}]*2})
        with self.assertRaises(ValueError):   # one commit listed, but GitHub says three are ahead
            rp.compare_commit_shas(REPO,'v1','main',lambda *a:{'total_commits':1,'ahead_by':3,'commits':[{'sha':'x'}]})
        def moving(*a):                       # total 150 on page 1, then 101 on page 2: the final count matches the last
            if a[-1].endswith('&page=1'):     # total, so only the cross-page check can refuse this list
                return {'total_commits':150,'ahead_by':150,'commits':[{'sha':f'a{i}'} for i in range(100)]}
            return {'total_commits':101,'ahead_by':101,'commits':[{'sha':'b0'}]}
        with self.assertRaises(ValueError) as ctx:
            rp.compare_commit_shas(REPO,'v1','main',moving)
        self.assertIn('changed between pages',str(ctx.exception))

    def test_unattributed_commits_refuses_direct_commits_and_accepts_only_verified_renovate_prs(self):
        # Item 1: a merged PR into main that is a verified Renovate PR attributes its commit (a merge commit too);
        # a direct commit, a feature PR, and an unanswered lookup do not.
        rows=[{'n':7,'renovate':True},{'n':8,'renovate':False}]
        pulls={'renovate':[{'number':7,'merged_at':'2026-11-15T00:00:00Z','base':{'ref':'main'}}],
               'feature':[{'number':8,'merged_at':'2026-11-15T00:00:00Z','base':{'ref':'main'}}],
               'open':[{'number':7,'merged_at':None,'base':{'ref':'main'}}],
               'other':[{'number':7,'merged_at':'2026-11-15T00:00:00Z','base':{'ref':'release'}}]}
        def gh(*args):
            sha=args[-1].split('/')[-2]      # repos/{repo}/commits/{sha}/pulls
            return pulls.get(sha,[])
        self.assertEqual(rp.unattributed_commits(REPO,'main',['renovate'],rows,gh),[])
        self.assertEqual(rp.unattributed_commits(REPO,'main',['direct'],rows,gh),['direct'])
        self.assertEqual(rp.unattributed_commits(REPO,'main',['feature'],rows,gh),['feature'])
        self.assertEqual(rp.unattributed_commits(REPO,'main',['open'],rows,gh),['open'])
        self.assertEqual(rp.unattributed_commits(REPO,'main',['other'],rows,gh),['other'])
        with self.assertRaises(ValueError):
            rp.unattributed_commits(REPO,'main',['x'],rows,lambda *a:{'message':'unreadable'})

    def test_slim_pr_keeps_only_the_fields_the_facts_read(self):
        # Item 3: the per-PR cache stores only the fields used; nothing else (e.g. html_url, labels) is kept.
        full={'number':3,'title':'t','body':'b','merged_at':'m','base':{'ref':'main','repo':{'full_name':REPO},'sha':'x'},
              'user':{'login':'renovate[bot]','type':'Bot','id':29139614,'avatar_url':'u'},
              'head':{'repo':{'full_name':REPO},'sha':'y','ref':'z'},'html_url':'h','labels':[{'name':'l'}]}
        slim=rp.slim_pr(full)
        self.assertEqual(set(slim),{'number','title','body','merged_at','base','user','head'})
        self.assertEqual(slim['head'],{'repo':{'full_name':REPO}})
        self.assertEqual(slim['user'],{'login':'renovate[bot]','type':'Bot','id':29139614})
        self.assertTrue(rp.renovate_pr(slim,REPO),'a slim record still verifies as the same Renovate PR')

    def test_unreleased_prs_truncation_fails_closed(self):
        for data in ({'total_count':120,'items':[{'number':1}]},{'total_count':1200,'items':[]},{'items':[]},'oops'):
            with self.subTest(data=data), self.assertRaises(ValueError):
                rp.unreleased_prs(REPO,'main',None,lambda *x,data=data:data,None)

    # ---- security evidence -------------------------------------------------
    def test_security_advisory_ids_are_lowercased_and_deduplicated(self):
        body='Fixes GHSA-ABCD-1234-wxyz and CVE-2026-12345 (see also ghsa-abcd-1234-wxyz).'
        self.assertEqual(rp.security_advisory_ids(body),['cve-2026-12345','ghsa-abcd-1234-wxyz'])
        self.assertEqual(rp.security_advisory_ids(None),[])

    def test_verified_high_severity_keeps_only_high_and_critical_rows(self):
        def gh(*args):
            path=args[-1]
            if path=='advisories/GHSA-ABCD-1234-WXYZ':
                return {'ghsa_id':'GHSA-ABCD-1234-WXYZ','severity':'critical'}
            if path=='advisories?cve_id=CVE-2026-12345':
                return [{'cve_id':'CVE-2026-12345','severity':'low'}]
            raise AssertionError(path)
        got=rp.verified_high_severity(['ghsa-abcd-1234-wxyz','cve-2026-12345'],gh)
        self.assertEqual(got,[{'id':'ghsa-abcd-1234-wxyz','severity':'critical','source':'github-advisory'}])

    def test_unknown_ghsa_is_not_verified_and_does_not_block_the_facts(self):
        # M2: a GHSA the global database does not know (404) is not verified: skipped, the decision proceeds.
        def gh(*args):
            path = args[-1]
            if path == 'advisories/GHSA-NOPE-0000-AAAA':
                raise RuntimeError('Command rc=1: HTTP 404 Not Found')
            if path == 'advisories/GHSA-ABCD-1234-WXYZ':
                return {'ghsa_id': 'GHSA-ABCD-1234-WXYZ', 'severity': 'high'}
            raise AssertionError(path)
        got = rp.verified_high_severity(['ghsa-nope-0000-aaaa', 'ghsa-abcd-1234-wxyz'], gh)
        self.assertEqual(got, [{'id': 'ghsa-abcd-1234-wxyz', 'severity': 'high', 'source': 'github-advisory'}])

    def test_malformed_advisory_answer_still_fails_closed(self):
        # A non-object answer for a GHSA is malformed (not a 404): it raises, so the facts stay unavailable.
        with self.assertRaises(ValueError):
            rp.verified_high_severity(['ghsa-abcd-1234-wxyz'], lambda *a: None)

    def test_advisory_api_failure_raises_so_caller_fails_closed(self):
        def broken(*args):
            raise RuntimeError('HTTP 503')
        with self.assertRaises(RuntimeError):
            rp.verified_high_severity(['ghsa-abcd-1234-wxyz'],broken)

    # ---- release notes ----------------------------------------------------
    def test_validator_accepts_free_headings_and_selective_references_with_an_introduction(self):
        scope=[{'number':1,'title':'Add the thing','body':''},{'number':2,'title':'Bump pkg','body':''}]
        link=f'Full changelog: https://github.com/{REPO}/compare/v1.2.4...v2.0.0'
        good=f'# v2.0.0\n\nThis release adds the thing.\n\n### Faster sync (#1)\nSync is faster.\n\n## Maintenance\n{link}\n'
        self.assertEqual(rp.release_notes_errors(good,'v2.0.0','v1.2.4',scope,REPO),[])
        self.assertEqual(rp.release_notes_errors('# v2.0.0\n\nIntro.\n\n## Fixes\n- Fixed it (#1)\n','v2.0.0',None,scope,REPO),[])

    def test_validator_refuses_wrong_title_level_one_setext_compare_fabricated_pr_and_missing_introduction(self):
        scope=[{'number':1,'title':'Add the thing','body':''},{'number':2,'title':'Bump pkg','body':''}]
        link=f'Full changelog: https://github.com/{REPO}/compare/v1.2.4...v2.0.0'
        good=f'# v2.0.0\n\nThis release adds the thing.\n\n## Highlights\n- Added the thing (#1)\n\n## Dependencies\n- Bumped pkg (#2)\n\n{link}\n'
        self.assertEqual(rp.release_notes_errors(good,'v2.0.0','v1.2.4',scope,REPO),[])
        bad={'wrong title':good.replace('# v2.0.0','# v2.0.1',1),
             'level one':good.replace('## Dependencies','# Dependencies'),
             'indented level one':good.replace('## Dependencies','  # Dependencies'),
             'setext heading':good.replace('## Dependencies\n','Dependencies\n============\n'),
             'setext heading with a dash underline':good.replace('## Dependencies\n','Dependencies\n------------\n'),
             'fabricated PR':good.replace('(#2)','(#9)'),
             'missing introduction':good.replace('This release adds the thing.\n\n',''),
             'introduction is a heading':good.replace('This release adds the thing.','## Highlights'),
             'introduction is a bare version line':good.replace('This release adds the thing.','Release v2.0.0'),
             'introduction is an HTML comment':good.replace('This release adds the thing.','<!-- note -->'),
             'introduction is an image':good.replace('This release adds the thing.','![shot](https://github.com/org/repo/raw/x/a.png)'),
             'introduction is a front-matter fence':good.replace('This release adds the thing.','---'),
             'introduction is a multi-line HTML comment':good.replace('This release adds the thing.','<!--\nnote\n-->'),
             'introduction has no letter':good.replace('This release adds the thing.','1.0 -- 2.0 **'),
             'bare title list':'# v2.0.0\n\n- Add the thing (#1)\n- Bump pkg (#2)\n\n'+link+'\n',
             'compare link wrong':good.replace('v1.2.4...v2.0.0','v1.2.3...v2.0.0'),
             'an unclosed code fence':good.replace('## Dependencies\n','## Dependencies\n```sh\n'),
             'a tilde fence':good.replace('## Dependencies\n','## Dependencies\n~~~\n'),
             'a fence after a list marker':good.replace('- Bumped pkg (#2)','- ```\n  Bumped pkg (#2)'),
             'an unsupported advisory in emphasis':good.replace('(#2)','(#2) _CVE-2024-3094_'),
             'an unsupported advisory glued to a word':good.replace('(#2)','(#2) xCVE-2024-3094')}
        for name,text in bad.items():
            with self.subTest(name):
                self.assertTrue(rp.release_notes_errors(text,'v2.0.0','v1.2.4',scope,REPO))

    def test_grouped_references_count_for_every_number_and_a_placeholder_is_never_valid(self):
        scope=[{'number':n,'title':f't{n}','body':''} for n in (1,2,12)]
        grouped='# v2.0.0\n\nIntro.\n\n## Fixes\n- Fixed the crash and the lock (#1, #2)\n- Added the parser (#12)\n'
        self.assertEqual(rp.release_notes_errors(grouped,'v2.0.0',None,scope,REPO),[])
        placeholder=rp.release_notes_errors('# v2.0.0\n\nRelease v2.0.0\n','v2.0.0',None,scope,REPO)
        self.assertTrue(any('no release-note content' in e for e in placeholder))

    def test_fabricated_pr_reference_and_unsupported_cve_are_refused(self):
        scope=[{'number':1,'title':'Bump lib','body':'Fixes GHSA-aaaa-bbbb-cccc'}]
        fabricated='# v2.0.0\n\n## Fixes\n- Fixed it (#1) and (#77)\n'
        self.assertTrue(any('outside the release scope' in e for e in rp.release_notes_errors(fabricated,'v2.0.0',None,scope,REPO)))
        cve='# v2.0.0\n\n## Security\n- Fixed CVE-2026-1234 (#1)\n'
        self.assertTrue(any('advisories' in e for e in rp.release_notes_errors(cve,'v2.0.0',None,scope,REPO)))
        ghsa='# v2.0.0\n\nThis release fixes a security issue.\n\n## Security\n- Fixed GHSA-aaaa-bbbb-cccc (#1)\n'
        self.assertEqual(rp.release_notes_errors(ghsa,'v2.0.0',None,scope,REPO),[])
        # A supported advisory in emphasis is accepted; an unsupported one is refused in every form GitHub links.
        emphasis='# v2.0.0\n\nThis release fixes a security issue.\n\n## Security\n- Fixed _GHSA-aaaa-bbbb-cccc_ (#1)\n'
        self.assertEqual(rp.release_notes_errors(emphasis,'v2.0.0',None,scope,REPO),[])
        # The advisory forms are refused by release_notes_errors; a supplied URL followed by `<` and an escaped advisory
        # is one of them (the link check accepts the URL, the advisory check refuses the identifier).
        for form in ('_CVE-2024-3094_','__CVE-2024-3094__','xCVE-2024-3094','CVE\\-2024-3094','**CVE-2024-3094**',
                     'CVE-2024-3094','https://github.com/org/repo/blob/'+'a'*40+'/README.md<(CVE\\-2024-3094)'):
            with self.subTest(form):
                text=f'# v2.0.0\n\nThis release fixes a security issue.\n\n## Security\n- Fixed {form} (#1)\n'
                self.assertTrue(any('advisories' in e for e in rp.release_notes_errors(text,'v2.0.0',None,scope,REPO)))

    def test_compose_adds_title_and_link_and_normalises_untrusted_reply(self):
        composed=rp.compose_notes('v2.0.0','v1.2.4',REPO,'```markdown\n## Fixes\n- Thing @maintainer (#1)\x07\u202e\n```')
        self.assertEqual(composed.splitlines()[0],'# v2.0.0')
        self.assertIn('## Fixes\n- Thing @\u200bmaintainer (#1)\n',composed)
        self.assertEqual(rp.clean_notes_body('a\u00a0b\u2003c\tg\nh'),'a b c\tg\nh')  # whitespace becomes a space; tab and newline kept
        self.assertNotIn('\x07',composed)
        self.assertNotIn('\u202e',composed)
        self.assertNotIn('```',composed)
        self.assertTrue(composed.rstrip().endswith(f'Full changelog: https://github.com/{REPO}/compare/v1.2.4...v2.0.0'))
        self.assertNotIn('/compare/',rp.compose_notes('v2.0.0',None,REPO,'## Fixes\n- x (#1)'))

    def test_notes_prompt_is_bounded_and_keeps_titles_when_bodies_are_dropped(self):
        big=[{'number':n,'title':f'title {n}','body':'x'*5000,'renovate':False} for n in range(1,60)]
        prompt=rp.notes_prompt('SKILL TEXT','v2.0.0','v1.2.4',{'pull_requests':big,'closed_issues':[],
                                                             'changed_files':[{'filename':'a','patch':'p'*9000}]})
        self.assertLessEqual(len(prompt.encode('utf-8')),rp.NOTES_PROMPT_MAX_BYTES)
        self.assertIn('SKILL TEXT',prompt)
        self.assertIn('title 59',prompt)
        self.assertNotIn('x'*5000,prompt)
        # The prompt states the length budget (the real limit less the title and compare line) and the new rules.
        self.assertIn(f'under {rp.NOTES_PROMPT_CHARS} characters',prompt)
        self.assertLess(rp.NOTES_PROMPT_CHARS,rp.NOTES_MAX_CHARS)
        self.assertIn('`](`',prompt)
        self.assertIn('`]:`',prompt)
        self.assertIn('No angle brackets except a `<https://...>` autolink, not even inside inline code',prompt)
        self.assertIn('Write a placeholder in capitals,',prompt)
        self.assertIn('`update VERSION`',prompt)
        self.assertIn('also when the evidence writes it in angle brackets',prompt)
        self.assertNotIn('single backtick',prompt)
        self.assertNotIn('backslash before a backtick',prompt)
        self.assertIn('No HTML entities',prompt)
        self.assertIn('no title',prompt)
        self.assertIn('no square bracket',prompt)
        self.assertIn('`GH-N` or `owner/repo#N`',prompt)
        self.assertIn('link, write a space, or one of these ASCII characters',prompt)
        self.assertIn('No em dash, ellipsis character, curly',prompt)
        self.assertIn('`owner/repo/pull/N`, `/issues/N` or `/commit/SHA`',prompt)
        self.assertIn('Avoid commit SHAs; write an image digest only when it helps the',prompt)
        self.assertIn('Two links are separated by a space, as in',prompt)
        self.assertIn('`[a](url), [b](url)`',prompt)
        self.assertIn('no fenced code blocks',prompt)
        self.assertIn('`---`',prompt)
        self.assertIn('#112233',prompt)
        self.assertNotIn('#ff0000',prompt)
        self.assertIn('@',prompt)

    def test_excerpts_are_cut_at_a_whitespace_boundary_and_never_split_a_url(self):
        url='https://example.org/long/path/to/the/spec'
        text=('word '*100)+url+' tail'
        for limit in (100,len(text)-5,len(text)):
            with self.subTest(limit=limit):
                cut=rp.cut_at_space(text,limit)
                self.assertLessEqual(len(cut),limit)
                self.assertTrue(text.startswith(cut))
                # The cut never ends inside a token: the next character is whitespace, or the text is whole.
                self.assertTrue(len(cut)==len(text) or text[len(cut)].isspace() or cut=='',
                                f'the cut at {limit} splits a token')
        self.assertEqual(rp.cut_at_space('abcdefghij',4),'')

    def test_bodies_and_excerpts_step_down_to_fit_instead_of_vanishing(self):
        # 110 PRs with 1000-char bodies are about 117 KB, over the 96 KiB budget at the first limit, so the bodies and
        # the documentation excerpts step down (500 here) and still fit. Titles, numbers and doc URLs stay whole.
        big=[{'number':n,'title':f'title {n}','body':f'body-{n}-'+'x'*2000,'renovate':False} for n in range(1,111)]
        docs=[{'path':f'd{i}.md','url':f'https://github.com/{REPO}/blob/{SHA}/d{i}.md','excerpt':'e '*2000}
              for i in range(12)]
        prompt=rp.notes_prompt('S','v2.0.0','v1.2.4',{'pull_requests':big,'closed_issues':[],'documentation':docs})
        self.assertLessEqual(len(prompt.encode('utf-8')),rp.NOTES_PROMPT_MAX_BYTES)
        evidence=json.loads(prompt[prompt.index('Evidence (JSON):')+len('Evidence (JSON):'):])
        self.assertEqual(len(evidence['pull_requests']),110, 'no PR row is dropped')
        bodies=[p['body'] for p in evidence['pull_requests']]
        self.assertTrue(all(b.startswith('body-') for b in bodies), 'the bodies are kept, shortened')
        self.assertTrue(all(0<len(b)<rp.NOTES_PR_BODY_CHARS for b in bodies),
                        'shorter than the first limit, not emptied')
        self.assertEqual([d['url'] for d in evidence['documentation']],[d['url'] for d in docs])
        self.assertTrue(all(0<len(d['excerpt'])<=2*rp.NOTES_PR_BODY_CHARS for d in evidence['documentation']),
                        'the excerpt steps down with the body limit (2x)')

    def test_notes_documents_select_readme_and_changed_docs_and_screenshots_from_the_candidate_tree(self):
        blobs={'README.md':'Intro\n![logo](docs/logo.png)\n','docs/guide.md':'Guide with docs/shot.png here\n',
               'docs/logo.png':'PNG','docs/shot.png':'PNG','docs/unused.png':'PNG','.github/x.md':'hidden',
               'tests/t.md':'test doc','src/app.py':'code','docs/link.md':'link',
               'tests/fixtures/changed.png':'PNG','.github/changed.png':'PNG'}
        # Changed documents with a size over 1 MiB, with no size, and exactly 1 MiB: the first two are never read (a
        # missing size does not crash); the third is at the limit and is read.
        sizes={'docs/huge.md':rp.NOTES_BLOB_BYTES+1,'docs/nosize.md':None,'docs/exact.md':rp.NOTES_BLOB_BYTES,
               'docs/big.png':rp.NOTES_BLOB_BYTES*3//2,'docs/nosize.png':None}
        blobs.update({'docs/huge.md':'x','docs/nosize.md':'x','docs/exact.md':'# exact',
                      'docs/big.png':'PNG','docs/nosize.png':'PNG'})
        # The README mentions an image over 1 MiB and one with no size: both are offered as screenshots (only
        # documents are read, so an image is never downloaded), and the image size does not drop them.
        blobs['README.md']='Intro\n![logo](docs/logo.png)\n![big](docs/big.png)\n![n](docs/nosize.png)\n'
        tree={'truncated':False,'tree':[{'path':p,'type':'blob','mode':'100644','sha':p,
                                         **({} if sizes.get(p, 1) is None else {'size':sizes.get(p, 1)})} for p in blobs]
              +[{'path':'docs/bad','type':'blob','mode':'120000','sha':'0'*40}]}
        by_sha=dict(blobs)  # the blob id is the path; the content is looked up by it
        calls=[]
        def gh(*args):
            calls.append(args)
            if 'git/trees' in args[1]:
                return tree
            blob = args[1].partition('git/blobs/')[2]
            return {'encoding':'base64','content':base64.b64encode(by_sha[blob].encode()).decode()}
        files=[{'filename':'docs/guide.md','additions':5,'deletions':1},{'filename':'src/app.py','additions':9,'deletions':0},
               {'filename':'tests/fixtures/changed.png','additions':0,'deletions':0},
               {'filename':'.github/changed.png','additions':0,'deletions':0},
               {'filename':'docs/huge.md','additions':1,'deletions':0},{'filename':'docs/nosize.md','additions':1,'deletions':0},
               {'filename':'docs/exact.md','additions':1,'deletions':0}]
        docs,shots=rp.notes_documents(REPO,SHA,files,gh)
        self.assertEqual([d['path'] for d in docs],['README.md','docs/guide.md','docs/exact.md'])
        # A root README without an extension is the README too: README_NAME allows it, and its size alone gates the read.
        plain={'truncated':False,'tree':[{'path':'README','type':'blob','mode':'100644','sha':'p'*40,'size':6}]}
        plain_blob={'encoding':'base64','content':base64.b64encode(b'Plain\n').decode()}
        plain_docs,_=rp.notes_documents(REPO,SHA,[],lambda *a: plain if 'git/trees' in a[1] else plain_blob)
        self.assertEqual([d['path'] for d in plain_docs],['README'],'an extensionless root README is read as the README')
        self.assertEqual(docs[0]['url'],f'https://github.com/{REPO}/blob/{SHA}/README.md')
        self.assertEqual({s['path'] for s in shots},{'docs/logo.png','docs/shot.png','docs/big.png','docs/nosize.png'},
                         'screenshots named by a read document; unused, unlinked images are not sent, and a changed '
                         'image in a test or dot directory is not offered')
        logo=next(s for s in shots if s['path']=='docs/logo.png')
        self.assertEqual(logo['url'],f'https://github.com/{REPO}/raw/{SHA}/docs/logo.png')
        self.assertIn('logo', logo['context'])
        self.assertTrue(all(c[1].startswith(f'repos/{REPO}/git/') for c in calls))
        read = [c[1].partition('git/blobs/')[2] for c in calls if 'git/blobs/' in c[1]]
        self.assertNotIn('docs/huge.md', read, 'a document over 1 MiB is never downloaded')
        self.assertNotIn('docs/nosize.md', read, 'a document without a tree size is never downloaded')
        self.assertIn('docs/exact.md', read, 'a document of exactly 1 MiB is still within the limit')
        self.assertNotIn('docs/big.png', read, 'an image is linked, never downloaded')
        self.assertIn('docs/big.png', {s['path'] for s in shots},
                      'an image over 1 MiB that a read document mentions is still offered as a screenshot')
        self.assertIn('docs/nosize.png', {s['path'] for s in shots},
                      'an image with no tree size is still offered as a screenshot')
        # An oversized README is not read and does not crash the evidence: it is simply not a document.
        big_readme={'truncated':False,'tree':[{'path':'README.md','type':'blob','mode':'100644','sha':'r'*40,
                                              'size':rp.NOTES_BLOB_BYTES+1}]}
        def gh_big(*args):
            if 'git/trees' in args[1]:
                return big_readme
            raise AssertionError('an oversized README must not be read')
        big_docs, big_shots = rp.notes_documents(REPO,SHA,[],gh_big)
        self.assertEqual(big_docs,[])
        self.assertEqual(big_shots,[])

    def test_malformed_candidate_tree_or_blob_raises_for_the_evidence_backoff(self):
        with self.assertRaises(ValueError):
            rp.notes_documents(REPO,SHA,[],lambda *a: {'truncated':True,'tree':[]})
        with self.assertRaises(ValueError):
            rp.notes_documents(REPO,SHA,[],lambda *a: None)
        def bad_blob(*args):
            if 'git/trees' in args[1]:
                return {'truncated':False,'tree':[{'path':'README.md','type':'blob','mode':'100644','sha':'1'*40,'size':1}]}
            return {'encoding':'utf-8','content':'x'}
        with self.assertRaises(ValueError):
            rp.notes_documents(REPO,SHA,[],bad_blob)

    def test_notes_links_and_images_must_come_from_the_documentation_and_screenshot_evidence(self):
        doc_url=f'https://github.com/{REPO}/blob/{SHA}/README.md'
        docs=[{'path':'README.md','url':doc_url,'excerpt':'Spec at https://example.org/spec and https://example.org/a_b'},
              {'path':'docs/E2E_TESTING.md','url':f'https://github.com/{REPO}/blob/{SHA}/docs/E2E_TESTING.md','excerpt':''}]
        shots=[{'path':'docs/a.png','url':f'https://github.com/{REPO}/raw/{SHA}/docs/a.png','context':''}]
        shot=shots[0]['url']
        ok=(f'# v2.0.0\n\nIntro with [the guide]({doc_url}).\n\n![shot]({shot})\n\n'
            f'Full changelog: https://github.com/{REPO}/compare/v1.2.4...v2.0.0\n')
        self.assertEqual(rp.notes_link_errors(ok,REPO,'v2.0.0','v1.2.4',docs,shots),[])
        refused={
            'fabricated repo doc URL': f'# v2.0.0\n\nIntro. See https://github.com/{REPO}/blob/{SHA}/docs/other.md.\n',
            'unsupplied image': f'# v2.0.0\n\nIntro.\n\n![x](https://github.com/{REPO}/raw/{SHA}/docs/b.png)\n',
            'relative link': '# v2.0.0\n\nIntro, see [the guide](docs/guide.md).\n',
            'third-party URL': '# v2.0.0\n\nIntro, see https://evil.example/post.\n',
            'invented URL sharing the prefix before an underscore': f'# v2.0.0\n\nIntro, see https://github.com/{REPO}/blob/{SHA}/docs/E2E_invented.md.\n',
            'invented URL sharing the prefix before an underscore in an excerpt': '# v2.0.0\n\nIntro, see https://example.org/a_other.\n',
            'raw HTML image': '# v2.0.0\n\nIntro.\n\n<img src="https://evil.example/t.png">\n',
            'raw HTML link': '# v2.0.0\n\nIntro.\n\n<a href="https://evil.example/t">x</a>\n',
            'reference image': '# v2.0.0\n\nIntro.\n\n![x][a]\n\n[a]: https://evil.example/t.png\n',
            'reference link to a relative path': '# v2.0.0\n\nIntro.\n\n[g][a]\n\n[a]: docs/x.md\n',
            'bare www. host': '# v2.0.0\n\nIntro, see www.evil.example/x.\n',
            'upper-case scheme': '# v2.0.0\n\nIntro, see HTTPS://evil.example/x.\n',
            'backslash cannot cut a host short': '# v2.0.0\n\nIntro, see [guide](https://github.com\\.evil.example/x).\n',
            'entity-encoded scheme in an image target': "# v2.0.0\n\nIntro.\n\n![x](&#x68;ttps://evil.example/t.png 't')\n",
            'angle-wrapped relative target': '# v2.0.0\n\nIntro, see [a](<docs/my file.md>).\n',
            'URL inside inline code': '# v2.0.0\n\nIntro, see `https://evil.example/x`.\n',
            'image wrapped in a link': f'# v2.0.0\n\nIntro.\n\n[![shot]({shot})](https://evil.example/x)\n',
            'a bracket index pair': '# v2.0.0\n\nIntro, a[0][1] is not a link.\n',
            'a target with an unbalanced quote': f'# v2.0.0\n\nIntro, see [x]({doc_url} "title).\n',
            'image whose label holds brackets, with an unsupplied URL': '# v2.0.0\n\nIntro.\n\n![a [b] c](https://img.example/b.svg)\n',
            'a reference definition behind a list marker': '# v2.0.0\n\nIntro.\n\n- [guide]: //evil.example/x\n',
            'a reference definition behind a quote marker': '# v2.0.0\n\nIntro.\n\n> [guide]: //evil.example/x\n',
            'a reference definition with an escaped bracket in its label': '# v2.0.0\n\nIntro.\n\n[a\\]b]: //evil.example/x\n',
            'an angle-bracket URL without the slashes': '# v2.0.0\n\nIntro, see <http:evil.example/x>.\n',
            'a video tag with a source attribute': '# v2.0.0\n\nIntro.\n\n<video src="//evil.example/x"></video>\n',
            'an SVG image with a namespaced href': '# v2.0.0\n\nIntro.\n\n<svg><image xlink:href="//evil.example/x"/></svg>\n',
            'an image with a title holding a bracket and an entity src': '# v2.0.0\n\nIntro <image title=">" src="https&colon;//example.com/x.png">\n',
            'a slash-separated image attribute': '# v2.0.0\n\nIntro.\n\n<image/src="https&colon;//example.com/x.png">\n',
            'a video with a title holding a bracket and an entity src': '# v2.0.0\n\nIntro <video title=">" src="https&colon;//example.com/x.mp4"></video>\n',
            'an autolink with a quoted attribute': '# v2.0.0\n\nIntro.\n\n<https://example.org/spec"src="https://example.org/spec">\n',
            'an image in a paragraph whose alt text breaks a line': '# v2.0.0\n\nIntro.\n\n![a\nb](https://img.example/b.svg)\n',
            'a bare html tag with attributes': '# v2.0.0\n\nIntro.\n\n<b class="x">bold</b>\n',
            'an inline link with a double-quoted title (moved from accepted)': f'# v2.0.0\n\nIntro, see [the guide]({doc_url} "Guide").\n',
            'an inline link with a single-quoted title (moved from accepted)': f'# v2.0.0\n\nIntro, see [the guide]({doc_url} \'Guide\').\n',
            'an image with a title (moved from accepted)': f'# v2.0.0\n\nIntro.\n\n![shot]({shot} "Shot")\n',
            'a link title after a no-break space': f'# v2.0.0\n\nIntro.\n\n![x]({shot}\u00a0"/../../cli/x.png?")\n',
            'an image nested in another image label': f'# v2.0.0\n\nIntro, ![a ![b]({shot}) c]({doc_url}).\n',
            'an image whose code-span label holds a link open': f'# v2.0.0\n\nIntro.\n\n![a `]({shot})` c]({doc_url})\n',
            'a link target with a quote and a path': f'# v2.0.0\n\nIntro, [x]({doc_url}"/../../../../cli/cli)\n',
            'a link target with a single quote and a path': f"# v2.0.0\n\nIntro, [x]({doc_url}'/../../cli)\n",
            'a link target with an angle bracket and a path': f'# v2.0.0\n\nIntro, [x]({doc_url}>/../../cli)\n',
            'a link target with a pipe and a path': f'# v2.0.0\n\nIntro, [x](<{doc_url}|/../../cli>)\n',
            'a bare URL with a paren glued to its host': '# v2.0.0\n\nIntro, see https://opencode.ai(.evil.example/x\n',
            'a bare URL with an angle bracket glued to its host': '# v2.0.0\n\nIntro, see https://opencode.ai>.evil.example\n',
            'a bare URL with a backslash before a dot': '# v2.0.0\n\nIntro, see https://opencode.ai\\.evil.example\n',
            'an entity that spells a scheme separator': '# v2.0.0\n\nIntro, foo&commat;evil.example.\n',
            'a bare entity for a handle': '# v2.0.0\n\nIntro, thanks &commat;octocat.\n',
            'a numeric entity for a pull request': '# v2.0.0\n\nIntro, fixed in &num;244.\n',
            'a GH-N reference': '# v2.0.0\n\nIntro, fixes GH-243.\n',
            'an owner/repo#N reference': '# v2.0.0\n\nIntro, see cli/cli#1.\n',
            'a bare heading tag outside code': '# v2.0.0\n\nIntro, see <h1>.\n',
            'a details tag outside code': '# v2.0.0\n\nIntro.\n\n<details>\n',
            'an emphasised GH reference': '# v2.0.0\n\nIntro, see _GH-243_.\n',
            'a double-emphasised GH reference': '# v2.0.0\n\nIntro, see __GH-243__.\n',
            'an escaped GH reference': '# v2.0.0\n\nIntro, see GH\\-243.\n',
            'an escaped hash after a repository': '# v2.0.0\n\nIntro, see cli/cli\\#1.\n',
            'an escaped slash in a repository path': '# v2.0.0\n\nIntro, see cli\\/cli#1.\n',
            'a pull path of a repository': '# v2.0.0\n\nIntro, see cli/cli/pull/1.\n',
            'an issues path of a repository': '# v2.0.0\n\nIntro, see cli/cli/issues/1.\n',
            'a discussions path of a repository': '# v2.0.0\n\nIntro, see cli/cli/discussions/1.\n',
            'an issue URL of this repository': f'# v2.0.0\n\nIntro, see https://github.com/{REPO}/issues/243.\n',
            'a repository issues path without a scheme': f'# v2.0.0\n\nIntro, see {REPO}/issues/243.\n',
            'an emphasised repository reference with a hash': '# v2.0.0\n\nIntro, see *cli/cli*#1.\n',
            'an underscored repository reference with a hash': '# v2.0.0\n\nIntro, see cli/cli_#1_.\n',
            'a GH token glued to a repository name': '# v2.0.0\n\nIntro, see cli/cligh-1.\n',
            'a bare issue number': '# v2.0.0\n\nIntro, see cli#1.\n',
            'a supplied URL then a less-than sign and a GH reference':
                f'# v2.0.0\n\nIntro, {doc_url}<(GH-194)\n',
            'a supplied URL then a less-than sign and an owner/repo reference':
                f'# v2.0.0\n\nIntro, {doc_url}<(cli/cli#1)\n',
            'a commit path of this repository': f'# v2.0.0\n\nIntro, see {REPO}/commit/5d79a4d.\n',
            'a bare placeholder outside code': '# v2.0.0\n\nIntro, run docker run <version>.\n',
            'a placeholder in a code span with a backslash before the backtick': '# v2.0.0\n\nIntro, \\`<h1>`.\n',
            'a placeholder in a double-backtick span': '# v2.0.0\n\nIntro, ``<b>``.\n',
            'a bare tag after a code span over a line break': '# v2.0.0\n\nIntro, `a\nb` <h1> `c`.\n',
            'a bare tag after a span that holds a double backtick': '# v2.0.0\n\nIntro, `a `` b` <h1> `c`.\n',
            'a bare tag after a span preceded by two literal backslashes': '# v2.0.0\n\nIntro, \\\\`a` <h1> `b`.\n',
            'a bare tag in a table cell after a span with a pipe': '# v2.0.0\n\nIntro.\n\n| x | y |\n|---|---|\n| `<h1> | b` |\n',
            'a bare tag after a pipe in a span that ends a table cell early': '# v2.0.0\n\nIntro.\n\n| x | y |\n|---|---|\n| `a|b` `x <h1>` |\n',
            'a bare tag after a code span that closes on a second backtick': '# v2.0.0\n\nIntro, `a <h1>``.\n',
            'a bare URL then a backtick and a bare tag (the URL takes the backtick)': f'# v2.0.0\n\nIntro, {doc_url}` <h1>`\n',
            'a placeholder in angle brackets inside inline code': '# v2.0.0\n\nIntro, run `update <version>` first.\n',
            'two placeholders in angle brackets in two spans': '# v2.0.0\n\nIntro, `a <x>` and `b <y>`.\n',
            'a placeholder in angle brackets in a table cell': '# v2.0.0\n\nIntro.\n\n| a | b |\n|---|---|\n| `x <tag>` | y |\n',
            'a placeholder in angle brackets with a long name in code': '# v2.0.0\n\nIntro, `docker run <image> <tag>`.\n',
            'a link inside a code span followed by a path': f'# v2.0.0\n\nIntro, `[a`]({doc_url})`/../x\n',
            'a link with a label holding brackets and an unsupplied URL': f'# v2.0.0\n\nIntro, [x [y]]({doc_url}).\n',
            'a link label holding brackets': f'# v2.0.0\n\nIntro, [x [y] z]({doc_url}).\n',
            'a link with a title in parentheses': f'# v2.0.0\n\nIntro, [x]({doc_url} (title)).\n',
            'a link glued to a word': f'# v2.0.0\n\nIntro, [x]({doc_url})tail.\n',
            'an image wrapped in a link, with a space': f'# v2.0.0\n\nIntro. [![shot]({shot})]({doc_url})\n',
            'an upper-case URL in a link label': f'# v2.0.0\n\nIntro, [HTTPS://evil.example/x]({doc_url}).\n',
            'a tilde-glued URL': '# v2.0.0\n\nIntro, see ~https://evil.example/x~.\n',
            'a URL after a line-leading bullet': '# v2.0.0\n\nIntro.\n\n- https://evil.example/x\n',
            'an ftp URL': '# v2.0.0\n\nIntro, see ftp://evil.example/x.\n',
            'a link target with an escaped backslash and a host': '# v2.0.0\n\nIntro, [x](\\\\evil.example).\n',
        }
        for name,text in refused.items():
            with self.subTest(name):
                self.assertTrue(rp.notes_link_errors(text,REPO,'v2.0.0',None,docs,shots))
        accepted={
            'PR URL of this repository': f'# v2.0.0\n\nIntro, fixed in https://github.com/{REPO}/pull/1.\n',
            'URL inside a documentation excerpt': '# v2.0.0\n\nIntro, see https://example.org/spec.\n',
            'URL in backticks': f'# v2.0.0\n\nIntro, see `{doc_url}`.\n',
            'URL in bold': f'# v2.0.0\n\nIntro, see **{doc_url}**.\n',
            'URL in a table cell': f'# v2.0.0\n\nIntro.\n\n| docs | {doc_url} |\n',
            'underscore path, as a Markdown link': f'# v2.0.0\n\nIntro, see [testing](https://github.com/{REPO}/blob/{SHA}/docs/E2E_TESTING.md).\n',
            'underscore URL in an excerpt': '# v2.0.0\n\nIntro, see https://example.org/a_b.\n',
            'underscore URL in emphasis': '# v2.0.0\n\nIntro, see _https://example.org/a_b_.\n',
            'URL next to a table pipe': f'# v2.0.0\n\nIntro.\n\n| docs | {doc_url}|\n',
            'URL next to bold and backticks': f'# v2.0.0\n\nIntro, see **`{doc_url}`**.\n',
            'https angle-bracket URL with its slashes': '# v2.0.0\n\nIntro, see <https://example.org/spec>.\n',
            'a placeholder in capitals inside inline code': '# v2.0.0\n\nIntro, run `update VERSION` first.\n',
            'a comparison with a word after the less-than sign': '# v2.0.0\n\nIntro: a < b and data = 3 hold.\n',
            'a comparison with an article after the less-than sign': '# v2.0.0\n\nIntro: when n < a limit, stop.\n',
            'capitals placeholders in inline code': '# v2.0.0\n\nIntro, run `docker run IMAGE TAG` first.\n',
            'a span over a line break with no angle bracket': '# v2.0.0\n\nIntro, `a\nb` text.\n',
            'a code span with a pipe and no angle bracket': '# v2.0.0\n\nIntro, `a|b`.\n',
            'a less-than-or-equal comparison': '# v2.0.0\n\nIntro: x <= 3 holds.\n',
            'an https autolink without quotes': '# v2.0.0\n\nIntro, see <https://example.org/spec>.\n',
            'a multi-line ordinary link to a supplied URL': f'# v2.0.0\n\nIntro, see [the\nguide]({doc_url}).\n',
            'a link followed by a full stop': f'# v2.0.0\n\nIntro, [t]({doc_url}).\n',
            'a bare URL in a code span': f'# v2.0.0\n\nIntro, `{doc_url}`.\n',
            'a bare URL in emphasis with a full stop': f'# v2.0.0\n\nIntro, **{doc_url}**.\n',
            'an underscore-emphasised URL': f'# v2.0.0\n\nIntro, _{doc_url}_.\n',
            'a URL in a table row': f'# v2.0.0\n\nIntro.\n\n| {doc_url} |\n',
            'a URL in parentheses': f'# v2.0.0\n\nIntro, ({doc_url}).\n',
            'a link inside parentheses': f'# v2.0.0\n\nIntro, ([t]({doc_url})).\n',
            'an image with a line break in its alt text, to a supplied screenshot': f'# v2.0.0\n\nIntro.\n\n![a\nb]({shot})\n',
            'a link with a code-span label': f'# v2.0.0\n\nIntro, [`cfg`]({doc_url}).\n',
            'a link whose label is the URL': f'# v2.0.0\n\nIntro, [{doc_url}]({doc_url}).\n',
            'a link and a bold label': f'# v2.0.0\n\nIntro, **[t]({doc_url})**: x.\n',
            'a PR URL of this repository in a link': f'# v2.0.0\n\nIntro, [pull request](https://github.com/{REPO}/pull/1).\n',
            'a bare PR URL of this repository': f'# v2.0.0\n\nIntro, https://github.com/{REPO}/pull/1.\n',
            'an image followed by a link on the next line': f'# v2.0.0\n\nIntro.\n\n![x]({shot})\n[g]({doc_url})\n',
            'the AT&T entity-like text': '# v2.0.0\n\nIntro, AT&T and R&D.\n',
            'a bracket list label': '# v2.0.0\n\nIntro, [optional] flag.\n',
            'a task list item': '# v2.0.0\n\nIntro.\n\n- [x] done\n',
            'a bare URL before a full stop in an excerpt': '# v2.0.0\n\nIntro, see https://example.org/spec, and https://example.org/a_b.\n',
            'the default facade decade': '# v2.0.0\n\nIntro, the default facade decade.\n',
            'digits and a version with an architecture':
                '# v2.0.0\n\nIntro, since 20261224 and 1000000, v1.24.0 of x86_64.\n',
            'a sha256 word': '# v2.0.0\n\nIntro, the sha256 digest.\n',
            'a PR reference in parentheses': '# v2.0.0\n\nIntro, fixed (#1).\n',
            'a PR reference pair': '# v2.0.0\n\nIntro, fixed (#1, #1).\n',
            'a bold PR reference': '# v2.0.0\n\nIntro, **#1**.\n',
            'an underscored PR reference': '# v2.0.0\n\nIntro, _#1_.\n',
            'an emphasised PR reference in parentheses': '# v2.0.0\n\nIntro, *(#1)*.\n',
            'a PR reference in code': '# v2.0.0\n\nIntro, `#1`.\n',
            'an image digest that helps the reader':
                '# v2.0.0\n\nIntro. The Debian 13 image digest is now db311a2 (#1).\n',
            'a PR URL in parentheses': f'# v2.0.0\n\nIntro, (https://github.com/{REPO}/pull/1).\n',
            'a bold link to a PR URL of this repository':
                f'# v2.0.0\n\nIntro, **[PR 1](https://github.com/{REPO}/pull/1)**.\n',
            'a hyphenated word with a digit': '# v2.0.0\n\nIntro, high-5 x.\n',
            'a docs path with issues in it': '# v2.0.0\n\nIntro, see docs/issues/guide.\n',
            'two code spans': '# v2.0.0\n\nIntro, `a` and `b`.\n',
            'a slash between two standards': '# v2.0.0\n\nIntro, UTF-8 / ISO-8859-1.\n',
            'a reference joined by and/or': '# v2.0.0\n\nIntro, and/or (#1).\n',
            'a strikethrough then a PR reference': '# v2.0.0\n\nIntro, ~~old~~ new (#1).\n',
            'a path with pull in code': '# v2.0.0\n\nIntro, `src/pull/handler.py`.\n',
            'a bare URL in a sentence with a full stop': f'# v2.0.0\n\nIntro, see {doc_url}.\n',
        }
        for name,text in accepted.items():
            with self.subTest(name):
                self.assertEqual(rp.notes_link_errors(text,REPO,'v2.0.0',None,docs,shots),[])
        # A supplied issue URL is accepted when it appears in a documentation excerpt (the issue URL is not in `docs`).
        issue_url=f'https://github.com/{REPO}/issues/243'
        issue_docs=[{'path':'README.md','url':doc_url,'excerpt':f'Tracked at {issue_url}'}]
        issue_text=f'# v2.0.0\n\nIntro, see {issue_url}.\n'
        self.assertEqual(rp.notes_link_errors(issue_text,REPO,'v2.0.0',None,issue_docs,shots),[])

    def test_closing_keywords_and_changed_files_are_bounded(self):
        self.assertEqual(rp.closing_issue_numbers('Fixes #4 and resolved #5; see #6, owner/repo#7'),{4,5})
        rows=rp.changed_files([{'filename':'a.py','status':'modified','additions':1,'deletions':0,'patch':'p'*5000}])
        self.assertLessEqual(len(rows[0]['patch']),rp.NOTES_PATCH_CHARS)
        self.assertEqual(rp.changed_files(None),[])

    def test_tag_push_refuses_empty_or_placeholder_notes_with_no_api_write(self):
        for message in ['', '# v1.2.3', 'Release v1.2.3']:
            with self.subTest(message=message), unittest.mock.patch.object(controller_github, 'gh_json') as api:
                with self.assertRaises(ctl.ControllerError):
                    controller_github.push_annotated_tag(REPO,'v1.2.3',SHA,message)
                api.assert_not_called()

    def test_placeholder_or_empty_notes_have_no_meaningful_content(self):
        for text in ['', '  \n', '# v1.2.3', 'Release v1.2.3', 'v1.2.3', 'Release v1.2.3\n\nFull changelog: https://github.com/org/repo/compare/v1.2.2...v1.2.3',
                     '# Release v1.2.3\nhttps://github.com/org/repo/compare/v1.2.2...v1.2.3',
                     '<!-- release-notes-config: exclude Renovate -->\n# v1.2.3',
                     '<!--\nmultiline\ncomment\n-->', '<!-- a -->\n<!-- b -->\n\n# Release v1.2.3',
                     '<!-- unclosed\n\nstill a comment', '<!--><!--!> hidden -->']:
            with self.subTest(text=text):
                self.assertEqual(rp.notes_content(text),[])

    def test_emphasised_changelog_line_is_placeholder_and_a_numbered_heading_text_is_meaningful(self):
        self.assertEqual(rp.notes_content('**Full Changelog**: https://github.com/o/r/compare/v1.2.2...v1.2.3'),[])
        self.assertEqual(rp.notes_content('_Full changelog_: https://github.com/o/r/compare/v1.2.2...v1.2.3'),[])
        self.assertEqual(rp.notes_content('#123 fixed crash'),['#123 fixed crash'])

    def test_pr_references_match_with_word_boundaries_in_any_style(self):
        self.assertEqual(rp.pr_references('- Fix crash (#1, #12)'),{1,12})
        self.assertEqual(rp.body_references_prs('see https://github.com/o/r/pull/12',{1,12}),{12})
        self.assertEqual(rp.body_references_prs('fixed in #12 and #1 also',{1,12}),{1,12})
        self.assertEqual(rp.body_references_prs('issue #123 only',{1,12}),set())

    def test_real_notes_have_meaningful_content_in_any_bullet_style(self):
        self.assertEqual(rp.notes_content('Release v1.2.3\n\n- Add the thing (#1)\n'),['- Add the thing (#1)'])
        self.assertEqual(rp.notes_content('Shipped the fix\r\n'),['Shipped the fix'])
        self.assertTrue(rp.notes_content(rp.compose_notes('v2.0.0','v1.2.4',REPO,'## Fixes\n- x (#1)')))

    def test_text_around_html_comments_is_kept_and_comments_end_at_their_own_close(self):
        self.assertEqual(rp.notes_content('<!--\nnote\n-->\nFixed the crash'),['Fixed the crash'])
        self.assertEqual(rp.notes_content('<!-->\nFixed the crash'),['Fixed the crash'])
        self.assertEqual(rp.notes_content('<!--->Fixed the crash'),['Fixed the crash'])
        self.assertEqual(rp.notes_content('Fixed <!-- internal --> the crash'),['Fixed  the crash'])
        self.assertEqual(rp.notes_content('Before <!-- one\nmultiline --> after'),['Before  after'])
        self.assertEqual(rp.notes_content('Start <!-- a --> middle <!-- b --> end'),['Start  middle  end'])
        self.assertEqual(rp.notes_content('Kept\n<!-- a -->\nAlso kept\n<!-- b --!>\nEnd'),['Kept','Also kept','End'])


if __name__=='__main__':unittest.main()
