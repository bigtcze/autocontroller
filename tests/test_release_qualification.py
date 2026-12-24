"""Offline release qualification tests: pure release_policy logic with injected fakes only."""
import unittest

import github_api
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

    def qualify(self, tag='v1.1.0', sha=SHA, previous='v1.0.0', qualification=QUAL, **overrides):
        kwargs = dict(previous_tag=previous, on_main=True, gh_json=self.gh_json,
                      qualification=qualification)
        kwargs.update(overrides)
        return rp.qualify_release(REPO, tag, sha, **kwargs)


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


class MissingQualificationJobsTests(unittest.TestCase):
    """Issue #248: definitive evidence that the newest successful run lacks a configured job name."""
    CONFIGURED = VM_JOBS + ('upgrade sources', 'a-job')

    def find(self, runs, jobs=None, runs_total=None, sha=SHA, configured=CONFIGURED):
        """`jobs` maps a run id to its job listing, or to an exception the stand-in raises."""
        listing = {'workflow_runs': runs, 'total_count': len(runs) if runs_total is None else runs_total}
        jobs = {4242: jobs_of()} if jobs is None else jobs

        def gh(*args):
            path = args[-1]
            if '/runs?' in path:
                return listing
            if path.endswith('/jobs?per_page=100'):
                found = jobs.get(int(path.split('/actions/runs/')[1].split('/')[0]), {'total_count': 0, 'jobs': []})
                if isinstance(found, BaseException):
                    raise found
                return found
            raise AssertionError(path)
        return rp.missing_qualification_jobs(REPO, 'vm-lifecycle.yml', sha, configured, gh)

    def test_definitively_missing_configured_jobs_are_reported_in_configured_order(self):
        # 'a-job' sorts before 'upgrade sources' but follows it in the configuration: missing keeps that order.
        self.assertEqual(self.find([run(4242)]), (4242, ['upgrade sources', 'a-job'], sorted(VM_JOBS)))

    def test_present_but_failed_skipped_or_duplicated_job_is_not_missing(self):
        # Every configured name is observed (each run fails, skips or repeats one), so nothing is reported.
        cases = {
            'failed': [dict(j, conclusion='failure') if j['name'] == VM_JOBS[1] else j for j in jobs_of()['jobs']],
            'skipped': [dict(j, conclusion='skipped') if j['name'] == VM_JOBS[1] else j for j in jobs_of()['jobs']],
            'duplicated': jobs_of()['jobs'] + [{'name': VM_JOBS[1], 'conclusion': 'success'}],
        }
        for case, rows in cases.items():
            with self.subTest(case=case):
                listing = {'total_count': len(rows), 'jobs': rows}
                self.assertIsNone(self.find([run(4242)], {4242: listing}, configured=VM_JOBS))

    def test_only_the_newest_successful_run_decides(self):
        complete = jobs_of(self.CONFIGURED)
        # Newest (9) lacks the configured jobs, an older run (4) has them all: the newest decides.
        self.assertEqual(self.find([run(4), run(9)], {4: complete, 9: jobs_of()})[:2], (9, ['upgrade sources', 'a-job']))
        # Newest (9) is complete, an older run (4) lacks them: nothing is reported.
        self.assertIsNone(self.find([run(4), run(9)], {4: jobs_of(), 9: complete}))

    def test_definitive_evidence_is_refused_whenever_anything_is_pending_or_unverifiable(self):
        complete = jobs_of(self.CONFIGURED)
        rows = jobs_of()['jobs']
        cases = {
            'pending run beside the successful one': ([run(4242), run(9, status='in_progress', conclusion=None)], None, None),
            'queued run beside the successful one': ([run(4242), run(9, status='queued', conclusion=None)], None, None),
            'truncated run listing': ([run(4242)], None, 150),
            'truncated job listing': ([run(4242)], {4242: {'total_count': 40, 'jobs': rows}}, None),
            'job listing without total_count': ([run(4242)], {4242: {'jobs': jobs_of()['jobs']}}, None),
            'boolean total_count': ([run(4242)], {4242: {'total_count': True, 'jobs': jobs_of()['jobs']}}, None),
            'total_count differing from the rows': ([run(4242)], {4242: {'total_count': 3, 'jobs': jobs_of()['jobs']}}, None),
            'empty job list': ([run(4242)], {4242: {'total_count': 0, 'jobs': []}}, None),
            'non-dict job row': ([run(4242)], {4242: {'total_count': 5, 'jobs': jobs_of()['jobs'] + ['oops']}}, None),
            'job row without a name': ([run(4242)], {4242: {'total_count': 5, 'jobs': jobs_of()['jobs'] + [{'conclusion': 'success'}]}}, None),
            'job row with an empty name': ([run(4242)], {4242: {'total_count': 5, 'jobs': jobs_of()['jobs'] + [{'name': ''}]}}, None),
            'job row with a non-string name': ([run(4242)], {4242: {'total_count': 5, 'jobs': jobs_of()['jobs'] + [{'name': 5}]}}, None),
            'no successful run at all': ([run(9, conclusion='failure')], None, None),
            'no run at all': ([], None, None),
            'unreadable job listing': ([run(4242)], {4242: RuntimeError('HTTP 500')}, None),
            'complete listing (control)': ([run(4242)], {4242: complete}, None),
        }
        for case, (runs, jobs, runs_total) in cases.items():
            with self.subTest(case=case):
                self.assertIsNone(self.find(runs, jobs, runs_total))

    def test_unreadable_run_listing_and_bad_sha_are_refused(self):
        def broken(*args):
            raise RuntimeError('HTTP 500')
        self.assertIsNone(rp.missing_qualification_jobs(REPO, 'vm-lifecycle.yml', SHA, self.CONFIGURED, broken))
        self.assertIsNone(self.find([run(4242)], sha='abc'))

    def test_controller_stop_or_throttle_propagates(self):
        def stopped(*args):
            raise github_api.CommandError('spawn failed')
        with self.assertRaises(github_api.CommandError):
            rp.missing_qualification_jobs(REPO, 'vm-lifecycle.yml', SHA, self.CONFIGURED, stopped)


class ReleaseWorkflowFailureTests(unittest.TestCase):
    """Issue #193: a confirmed failure of the native release workflow for exactly (tag, sha)."""
    TAG = 'v1.3.0'

    def failure(self, rows, total=None):
        listing = {'workflow_runs': rows, 'total_count': len(rows) if total is None else total}

        def gh(*args):
            path = args[-1]
            if '/actions/workflows/release.yml/runs?' in path:
                return listing
            raise AssertionError(path)
        return rp.release_workflow_failure(REPO, 'release.yml', self.TAG, SHA, gh)

    def release_run(self, run_id, **kw):
        row = {'id': run_id, 'head_sha': SHA, 'head_branch': self.TAG, 'event': 'push', 'status': 'completed',
               'conclusion': 'failure', 'path': '.github/workflows/release.yml'}
        row.update(kw)
        return row

    def test_confirmed_failure_for_the_tag_and_sha_returns_the_run(self):
        self.assertEqual(self.failure([self.release_run(7001)]), (7001, []))

    def test_run_for_another_tag_or_sha_is_not_this_release(self):
        self.assertEqual(self.failure([self.release_run(7001, head_branch='v1.2.9')]), (None, []))
        self.assertEqual(self.failure([self.release_run(7001, head_sha=OTHER)]), (None, []))

    def test_pending_or_successful_newest_attempt_is_not_a_failure(self):
        self.assertEqual(self.failure([self.release_run(7001),
                                       self.release_run(7002, status='in_progress', conclusion=None)]), (None, []))
        self.assertEqual(self.failure([self.release_run(7001), self.release_run(7002, conclusion='success')]),
                         (None, []))

    def test_truncated_or_malformed_listing_fails_closed(self):
        self.assertEqual(self.failure([self.release_run(7001)], total=150)[1],
                         ['release.yml run listing unavailable or truncated'])
        self.assertEqual(rp.release_workflow_failure(REPO, 'release.yml', self.TAG, SHA,
                                                     lambda *a: ['not', 'a', 'dict'])[1][0],
                         'release.yml run listing unavailable or truncated')

    def test_unreadable_listing_fails_closed_but_control_errors_propagate(self):
        def broken(*args):
            raise ValueError('garbled')
        self.assertIn('cannot read release.yml runs', rp.release_workflow_failure(
            REPO, 'release.yml', self.TAG, SHA, broken)[1][0])

        def stopped(*args):
            raise github_api.CommandError('spawn failed')
        with self.assertRaises(github_api.CommandError):
            rp.release_workflow_failure(REPO, 'release.yml', self.TAG, SHA, stopped)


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

    def test_qualification_never_reads_issues_or_labels(self):
        # Issue labels do not gate release: the Kanban check holds admitted work before the tag, so qualify reads
        # only the required and VM runs and the git ancestry it is given.
        fakes = Fakes()
        self.assertEqual(fakes.qualify(), [])
        self.assertFalse(any('/issues' in c or '/labels' in c for c in fakes.calls), fakes.calls)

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
