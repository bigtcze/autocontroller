"""Offline release qualification tests: pure release_policy logic with injected fakes only."""
import unittest

import release_policy as rp

REPO = 'example-owner/alpha'
SHA = 'a1' * 20
OTHER = 'd4' * 20
VM_JOBS = ('vm (debian-12)', 'vm (debian-13)', 'vm (ubuntu-24.04)', 'vm (ubuntu-26.04)')
QUAL = (rp.VM_LIFECYCLE_WORKFLOW, VM_JOBS)


def run(run_id, sha=SHA, status='completed', conclusion='success', event='push', workflow='vm-lifecycle.yml',
        path=None):
    return {'id': run_id, 'head_sha': sha, 'event': event, 'status': status, 'conclusion': conclusion,
            'path': path or f'.github/workflows/{workflow}'}


def jobs_of(names=VM_JOBS, conclusion='success'):
    return {'total_count': len(names), 'jobs': [{'name': n, 'conclusion': conclusion} for n in names]}


class Fakes:
    """A complete, green GitHub world; tests break exactly one thing at a time."""

    def __init__(self):
        self.required = {'workflow_runs': [{'head_sha': SHA, 'event': 'push', 'status': 'completed',
                                            'conclusion': 'success', 'run_number': 7, 'run_attempt': 1, 'id': 1}],
                         'total_count': 1}
        self.vm_runs = {'workflow_runs': [run(4242)], 'total_count': 1}
        self.jobs = {4242: jobs_of()}
        self.blockers = []
        self.labels = [{'name': 'release-blocker'}]
        self.calls = []

    def gh_json(self, *args):
        path = args[-1]
        self.calls.append(path)
        if '/actions/workflows/required.yml/runs' in path:
            return self.required
        if '/actions/workflows/vm-lifecycle.yml/runs' in path:
            return self.vm_runs
        if path.endswith('/jobs?per_page=100'):
            run_id = int(path.split('/actions/runs/')[1].split('/')[0])
            return self.jobs.get(run_id, {'total_count': 0, 'jobs': []})
        raise AssertionError(f'unexpected gh_json {path}')

    def pages(self, path):
        if path == f'repos/{REPO}/labels?per_page=100':
            return self.labels
        assert path.startswith(f'repos/{REPO}/issues?state=open&labels=release-blocker'), path
        return self.blockers

    def qualify(self, tag='v1.1.0', sha=SHA, previous='v1.0.0', qualification=QUAL, **overrides):
        kwargs = dict(previous_tag=previous, on_main=True, gh_json=self.gh_json, pages=self.pages,
                      qualification=qualification)
        kwargs.update(overrides)
        return rp.qualify_release(REPO, tag, sha, **kwargs)


def listing_pages(issues, labels=('release-blocker',), seen=None):
    """Fake `pages`: the labels listing and the issues listing, dispatched by path."""
    def pages(path):
        if seen is not None:
            seen.append(path)
        if path == f'repos/{REPO}/labels?per_page=100':
            return [{'name': x} for x in labels] if isinstance(labels, tuple) else labels
        return issues
    return pages


class BlockerListingTests(unittest.TestCase):
    def test_issues_are_listed_by_label_and_pull_requests_are_excluded(self):
        rows = [{'number': 1, 'state': 'open'}, {'number': 2, 'state': 'open', 'pull_request': {'url': 'x'}}]
        got = rp.open_release_blockers(REPO, listing_pages(rows), 'release-blocker')
        self.assertEqual([x['number'] for x in got], [1])

    def test_closed_blockers_are_ignored_and_only_open_issues_are_queried(self):
        seen = []
        rows = [{'number': 1, 'state': 'closed'}, {'number': 2, 'state': 'open'}]
        got = rp.open_release_blockers(REPO, listing_pages(rows, seen=seen), 'release-blocker')
        self.assertEqual([x['number'] for x in got], [2])
        self.assertIn('state=open&', seen[-1])

    def test_missing_label_is_refused_even_when_no_issue_carries_it(self):
        with self.assertRaisesRegex(ValueError, "label 'release-blocker' does not exist"):
            rp.open_release_blockers(REPO, listing_pages([], labels=()), 'release-blocker')

    def test_label_match_is_exact(self):
        for name in ('Release-Blocker', 'release-blocker ', 'release-blockers'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                rp.open_release_blockers(REPO, listing_pages([], labels=(name,)), 'release-blocker')

    def test_non_list_label_listing_fails_closed(self):
        with self.assertRaises(ValueError):
            rp.open_release_blockers(REPO, listing_pages([], labels={'message': 'Not Found'}))

    def test_non_list_issue_listing_fails_closed(self):
        with self.assertRaises(ValueError):
            rp.open_release_blockers(REPO, lambda path: {'message': 'Not Found'} if 'issues' in path else [{'name': 'release-blocker'}])

    def test_label_with_spaces_is_url_encoded_in_the_query(self):
        seen = []
        rp.open_release_blockers(REPO, listing_pages([], labels=('release blocker: critical',), seen=seen),
                                 'release blocker: critical')
        issue_queries = [p for p in seen if '/issues?' in p]
        self.assertEqual(len(issue_queries), 1)
        self.assertIn('labels=release%20blocker%3A%20critical&', issue_queries[0])
        self.assertNotIn(' ', issue_queries[0])


class QualificationRunTests(unittest.TestCase):
    def check(self, gh, sha=SHA, workflow='vm-lifecycle.yml', jobs=VM_JOBS):
        return rp.qualification_run(REPO, workflow, sha, jobs, gh)

    def runs_gh(self, runs, total=None, jobs=None, jobs_total=None):
        listing = {'workflow_runs': runs, 'total_count': len(runs) if total is None else total}
        job_listing = {'total_count': len(VM_JOBS) if jobs_total is None else jobs_total,
                       'jobs': jobs if jobs is not None else jobs_of()['jobs']}

        def gh(*args):
            path = args[-1]
            if '/actions/workflows/' in path and '/runs?' in path:
                return listing
            if path.endswith('/jobs?per_page=100'):
                return job_listing
            raise AssertionError(path)
        return gh

    def test_exact_sha_successful_run_with_all_jobs_is_found(self):
        self.assertEqual(self.check(self.runs_gh([run(4242)])), (4242, False, []))

    def test_run_on_another_sha_is_never_accepted(self):
        # A forged or stale run on another commit is ignored; the listing is queried by head_sha.
        self.assertEqual(self.check(self.runs_gh([run(9, sha=OTHER)])), (None, False, []))

    def test_wrong_workflow_path_is_not_a_qualification(self):
        forged = run(9, path='.github/workflows/regression.yml')
        self.assertEqual(self.check(self.runs_gh([forged])), (None, False, []))

    def test_run_from_unlisted_event_is_ignored(self):
        self.assertEqual(self.check(self.runs_gh([run(9, event='pull_request')])), (None, False, []))

    def test_pending_run_is_reported_as_pending_not_found(self):
        self.assertEqual(self.check(self.runs_gh([run(9, status='in_progress', conclusion=None)])), (None, True, []))

    def test_failed_run_is_not_found(self):
        self.assertEqual(self.check(self.runs_gh([run(9, conclusion='failure')])), (None, False, []))

    def test_newest_successful_run_wins_when_older_one_is_complete(self):
        got = self.check(self.runs_gh([run(4), run(9)]))
        self.assertEqual(got[0], 9)

    def test_run_missing_one_required_job_falls_through_to_next_run(self):
        partial = {9: jobs_of(VM_JOBS[:3])}
        gh = self.runs_gh([run(9), run(4)])
        def mixed(*args):
            path = args[-1]
            if path.startswith('repos/example-owner/alpha/actions/runs/9/'):
                return partial[9]
            return gh(*args)
        self.assertEqual(self.check(mixed)[0], 4)

    def test_failed_job_is_not_accepted(self):
        bad = [dict(j, conclusion='failure') if j['name'] == VM_JOBS[1] else j for j in jobs_of()['jobs']]
        self.assertEqual(self.check(self.runs_gh([run(9)], jobs=bad)), (None, False, []))

    def test_truncated_run_listing_fails_closed(self):
        self.assertEqual(self.check(self.runs_gh([run(9)], total=150))[2],
                         ['vm-lifecycle.yml run listing unavailable or truncated'])

    def test_truncated_job_listing_fails_closed(self):
        self.assertEqual(self.check(self.runs_gh([run(9)], jobs_total=40))[2],
                         ['vm-lifecycle.yml run 9 job listing unavailable or truncated'])

    def test_unreadable_run_listing_fails_closed(self):
        def broken(*args):
            raise RuntimeError('HTTP 500')
        self.assertTrue(self.check(broken)[2])

    def test_malformed_listing_fails_closed(self):
        self.assertTrue(self.check(lambda *a: ['not', 'a', 'dict'])[2])

    def test_bad_sha_is_refused(self):
        self.assertTrue(self.check(self.runs_gh([]), sha='abc')[2])


class QualifyReleaseTests(unittest.TestCase):
    def assertBlocked(self, fakes, fragment, **kwargs):
        errors = fakes.qualify(**kwargs)
        self.assertTrue(any(fragment in e for e in errors), errors)

    def test_complete_feature_release_qualifies(self):
        self.assertEqual(Fakes().qualify(), [])

    def test_patch_release_needs_no_vm_run_but_all_other_rules(self):
        fakes = Fakes()
        self.assertEqual(fakes.qualify(tag='v1.0.1', previous='v1.0.0', qualification=None), [])
        fakes.required['workflow_runs'][0]['conclusion'] = 'failure'
        self.assertBlocked(fakes, 'not a completed success', tag='v1.0.1', previous='v1.0.0', qualification=None)

    def test_patch_release_never_queries_the_vm_workflow(self):
        fakes = Fakes()
        fakes.qualify(tag='v1.0.1', previous='v1.0.0', qualification=QUAL)
        self.assertFalse(any('vm-lifecycle' in c for c in fakes.calls))

    def test_feature_release_without_qualification_tuple_is_not_vm_gated(self):
        # The caller decides which product qualification applies; None means none.
        self.assertEqual(Fakes().qualify(qualification=None), [])

    def test_non_semver_tag_and_bad_sha_are_refused(self):
        self.assertBlocked(Fakes(), 'not a stable SemVer', tag='v1.1.0-rc1')
        self.assertBlocked(Fakes(), '40 hex', sha='abc')

    def test_candidate_not_on_main_is_refused(self):
        self.assertBlocked(Fakes(), 'not on main', on_main=False)

    def test_missing_push_run_is_refused(self):
        fakes = Fakes()
        fakes.required = {'workflow_runs': [], 'total_count': 0}
        self.assertBlocked(fakes, 'no required.yml push run')

    def test_truncated_required_listing_fails_closed(self):
        fakes = Fakes()
        fakes.required['total_count'] = 150
        self.assertBlocked(fakes, 'unavailable or truncated')

    def test_newest_required_run_must_be_the_successful_one(self):
        fakes = Fakes()
        fakes.required['workflow_runs'].append({'head_sha': SHA, 'event': 'push', 'status': 'completed',
                                                'conclusion': 'failure', 'run_number': 8, 'run_attempt': 1, 'id': 2})
        self.assertBlocked(fakes, 'newest required.yml push run')

    def test_open_release_blocker_is_refused(self):
        fakes = Fakes()
        fakes.blockers = [{'number': 99, 'state': 'open'}]
        self.assertBlocked(fakes, 'open release blockers: #99')

    def test_blocker_listing_failure_is_refused(self):
        fakes = Fakes()

        def broken(path):
            raise ValueError('unavailable')
        self.assertBlocked(fakes, 'unavailable', pages=broken)

    def test_missing_blocker_label_is_refused_not_read_as_no_blockers(self):
        fakes = Fakes()
        fakes.labels = []
        self.assertBlocked(fakes, "label 'release-blocker' does not exist")

    def test_feature_release_without_a_successful_vm_run_is_refused(self):
        fakes = Fakes()
        fakes.vm_runs = {'workflow_runs': [], 'total_count': 0}
        self.assertBlocked(fakes, 'no successful vm-lifecycle.yml run on ' + SHA)

    def test_feature_release_with_pending_vm_run_reports_pending(self):
        fakes = Fakes()
        fakes.vm_runs = {'workflow_runs': [run(9, status='in_progress', conclusion=None)], 'total_count': 1}
        self.assertBlocked(fakes, 'qualification is pending')

    def test_feature_release_vm_run_on_another_sha_does_not_qualify(self):
        fakes = Fakes()
        fakes.vm_runs = {'workflow_runs': [run(4242, sha=OTHER)], 'total_count': 1}
        self.assertBlocked(fakes, 'qualification is missing')

    def test_feature_release_vm_job_failure_is_refused(self):
        fakes = Fakes()
        fakes.jobs = {4242: jobs_of(conclusion='failure')}
        self.assertBlocked(fakes, 'no successful vm-lifecycle.yml run on ' + SHA)

    def test_feature_release_vm_listing_failure_fails_closed(self):
        fakes = Fakes()
        fakes.vm_runs = {'workflow_runs': [run(4242)], 'total_count': 500}
        self.assertBlocked(fakes, 'vm-lifecycle.yml run listing unavailable or truncated')

    def test_previous_tag_is_excluded_from_latest_release_lookup(self):
        releases = [{'tag_name': 'v1.1.0', 'published_at': '2026-11-25T00:00:00Z'},
                    {'tag_name': 'v1.0.0', 'published_at': '2026-11-01T00:00:00Z'}]
        latest = rp.latest_release(REPO, lambda path: releases, exclude_tag='v1.1.0')
        self.assertEqual(latest['tag_name'], 'v1.0.0')


if __name__ == '__main__':
    unittest.main()
