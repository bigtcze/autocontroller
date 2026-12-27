"""Offline contract tests for .github/workflows/release.yml.

Text-level checks, in the style of test_repository_contracts.py: they cover the publish
gates (`needs:`), least-privilege job scopes, job timeouts, checkout credential handling
and the four distribution images. Job keys are read from the workflow, so a new job is
covered by the timeout and permission checks without editing this file.
"""
import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import release_artifacts as ra
import release_fixture
from test_repository_contracts import job_block, needs_of, run_bodies, workflow_text

ROOT = Path(__file__).resolve().parents[1]
IMAGES = ('debian:12', 'debian:13', 'ubuntu:24.04', 'ubuntu:26.04')
NPM_TOOLING = re.compile(r'\b(npm|npx|node|mise)\b')


def job_keys(text):
    return re.findall(r'(?m)^  ([A-Za-z0-9_-]+):$', text.split('\njobs:\n', 1)[1])


def steps(block):
    """The step items of a job block (each without its leading `- `); the first element is the job's header."""
    return re.split(r'(?m)^      - ', block)


def code_lines(block):
    """A job's YAML minus full-line comments: a comment may name npm, but the job must not run it."""
    return '\n'.join(line for line in block.splitlines() if not line.strip().startswith('#'))


class ReleaseWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = workflow_text('release.yml')
        cls.jobs = job_keys(cls.text)

    def test_every_job_has_a_timeout(self):
        self.assertTrue(self.jobs, 'no jobs parsed from release.yml')
        self.assertIn('publish', self.jobs)
        for job in self.jobs:
            with self.subTest(job=job):
                if job == 'qualify':
                    # Reusable workflow call: timeouts live on the called regression.yml jobs.
                    self.assertIn('uses: ./.github/workflows/regression.yml', job_block(self.text, job))
                    continue
                self.assertRegex(job_block(self.text, job), r'timeout-minutes: \d+')

    def test_qualify_runs_the_full_regression_suite(self):
        # Release qualification must run the full offline suite in all four distro containers, not the smoke.
        block = job_block(self.text, 'qualify')
        self.assertIn('uses: ./.github/workflows/regression.yml', block)
        self.assertRegex(block, r'(?m)^    with:\n      full: true$')

    def test_only_publish_can_write_contents(self):
        self.assertIn('publish', self.jobs)
        for job in self.jobs:
            block = job_block(self.text, job)
            with self.subTest(job=job):
                if job == 'publish':
                    self.assertIn('contents: write', block)
                else:
                    self.assertNotIn('contents: write', block)

    def test_only_github_token_is_used_as_a_secret(self):
        self.assertEqual(set(re.findall(r'secrets\.([A-Za-z_]+)', self.text)), set())

    def test_candidate_runs_release_qualification_after_qualify(self):
        block = job_block(self.text, 'candidate')
        self.assertIn('qualify', needs_of(block))
        self.assertIn('release_artifacts.py qualify', '\n'.join(run_bodies(block)))

    def test_candidate_refuses_tags_that_are_not_on_main(self):
        block = job_block(self.text, 'candidate')
        self.assertIn('git merge-base --is-ancestor "$GITHUB_SHA" origin/main', block)

    def test_artifacts_build_in_all_four_distribution_images(self):
        block = job_block(self.text, 'artifacts')
        for image in IMAGES:
            with self.subTest(image=image):
                self.assertIn(image, block)
        scripts = '\n'.join(run_bodies(block))
        self.assertIn('release_artifacts.py build', scripts)
        self.assertIn('release_artifacts.py verify', scripts)
        self.assertIn('cmp "$first/SHA256SUMS" "$dir/SHA256SUMS"', scripts)  # reproducible rebuild

    def test_artifacts_job_has_no_write_scope_and_exports_only_digests(self):
        block = job_block(self.text, 'artifacts')
        self.assertIn('contents: read', block)
        outputs = re.search(r'(?m)^    outputs:\n((?:      \S.*\n?)+)', block)
        self.assertIsNotNone(outputs, 'artifacts job has no outputs block')
        self.assertEqual([line.split(':', 1)[0].strip() for line in outputs.group(1).splitlines() if line.strip()],
                         ['sha256', 'web_sha256'])
        self.assertIn('steps.digest.outputs.sha256', outputs.group(1))
        self.assertIn('steps.digest.outputs.web_sha256', outputs.group(1))

    def test_publish_waits_for_qualify_and_artifacts(self):
        self.assertEqual(needs_of(job_block(self.text, 'publish')), {'qualify', 'artifacts'})

    def test_publish_rebuilds_and_compares_with_the_artifacts_digest(self):
        block = job_block(self.text, 'publish')
        self.assertIn('needs.artifacts.outputs.sha256', block)
        scripts = '\n'.join(run_bodies(block))
        self.assertIn('release_artifacts.py build', scripts)
        self.assertIn('[[ "$actual" != "$EXPECTED_SHA256" ]]', scripts)

    def test_no_job_with_contents_write_runs_npm_node_or_mise(self):
        # Only publish holds contents: write, and it runs no package manager or Node tooling. Full-line comments may
        # name them; the job's code, including every `uses:`, may not.
        writers = [job for job in self.jobs if 'contents: write' in job_block(self.text, job)]
        self.assertEqual(writers, ['publish'])
        for job in writers:
            with self.subTest(job=job):
                self.assertIsNone(NPM_TOOLING.search(code_lines(job_block(self.text, job))))

    def test_artifacts_builds_and_uploads_the_gui_that_publish_downloads_and_verifies(self):
        artifacts = job_block(self.text, 'artifacts')
        scripts = '\n'.join(run_bodies(artifacts))
        self.assertIn('npm ci --no-audit --no-fund --ignore-scripts', scripts)
        self.assertIn('npm run build', scripts)
        self.assertIn('release_artifacts.py web-digest --web-dist web/dist', scripts)
        upload = steps(artifacts)[-1]
        self.assertEqual(sum('actions/upload-artifact@' in step for step in steps(artifacts)), 1)
        self.assertIn('actions/upload-artifact@', upload)
        self.assertIn('name: web-dist', upload)
        self.assertIn('path: web/dist', upload)
        self.assertIn('if-no-files-found: error', upload)
        self.assertIn('overwrite: true', upload)

        publish = job_block(self.text, 'publish')
        self.assertIn('actions/download-artifact@', publish)
        self.assertIn('name: web-dist', publish)
        self.assertIn('path: ${{ runner.temp }}/web-dist', publish)
        self.assertIn('EXPECTED_WEB_SHA256: ${{ needs.artifacts.outputs.web_sha256 }}', publish)
        verify = publish.index('name: Verify the compiled GUI against the artifacts job digest')
        self.assertLess(publish.index('actions/download-artifact@'), verify)
        self.assertLess(verify, publish.index('release_artifacts.py build'))
        self.assertIn('--web-dist "$RUNNER_TEMP/web-dist"', publish)

    def test_publish_gui_verification_refuses_missing_malformed_and_different_digests(self):
        # Runs the step's own run: body with bash against a real dist, so the digest check is exercised as written.
        step = next(s for s in steps(job_block(self.text, 'publish'))
                    if s.startswith('name: Verify the compiled GUI against the artifacts job digest\n'))
        body = textwrap.dedent(run_bodies(step)[0].split('\n', 1)[1])
        with tempfile.TemporaryDirectory() as runner_temp:
            good = ra.web_dist_digest(release_fixture.web_dist(Path(runner_temp) / 'web-dist'))
            cases = {'matching': (good, 0), 'empty': ('', 1), 'uppercase': (good.upper(), 1),
                     'short': (good[:-1], 1), 'different': ('0' * 64, 1)}
            for label, (expected, rc) in cases.items():
                with self.subTest(case=label):
                    env = {'PATH': os.environ['PATH'], 'RUNNER_TEMP': runner_temp, 'LC_ALL': 'C.UTF-8',
                           'PYTHONDONTWRITEBYTECODE': '1', 'EXPECTED_WEB_SHA256': expected}
                    proc = subprocess.run(['bash', '-c', body], cwd=ROOT, env=env, capture_output=True, text=True,
                                          timeout=120, check=False)
                    self.assertEqual(proc.returncode, rc, proc.stderr)
                    if rc:
                        self.assertIn('refusing publication', proc.stderr)

    def test_publish_fetches_the_pinned_runtime_archives_before_the_draft(self):
        scripts = '\n'.join(run_bodies(job_block(self.text, 'publish')))
        self.assertIn('release_artifacts.py fetch-runtime --dist "$RUNNER_TEMP/publish" --tag "$TAG"', scripts)
        self.assertLess(scripts.index('release_artifacts.py build'), scripts.index('fetch-runtime'))
        self.assertLess(scripts.index('fetch-runtime'), scripts.index('release_artifacts.py publish'))
        self.assertNotIn('continue-on-error', job_block(self.text, 'publish'))

    def test_publish_job_scopes_are_contents_write_plus_attestation_only(self):
        # Publish reads no Issues. Its three scopes are contents (create and publish the release) and the two that
        # keyless build provenance needs (id-token to sign, attestations to store). No other job holds either.
        block = job_block(self.text, 'publish')
        scopes = re.search(r'(?m)^    permissions:\n((?:      \S.*\n)+)', block)
        self.assertIsNotNone(scopes, 'publish job has no permissions block')
        self.assertEqual(sorted(l.strip() for l in scopes.group(1).splitlines()),
                         ['attestations: write', 'contents: write', 'id-token: write'])
        for job in self.jobs:
            if job == 'publish':
                continue
            with self.subTest(job=job):
                self.assertNotIn('id-token', job_block(self.text, job))
                self.assertNotIn('attestations:', job_block(self.text, job))

    def test_attestation_step_precedes_the_publish_step(self):
        # The attestation is created before the release becomes public, so a public release always has provenance.
        block = job_block(self.text, 'publish')
        attest = block.index('uses: actions/attest-build-provenance@')
        publish = block.index('release_artifacts.py publish')
        self.assertLess(attest, publish)
        self.assertIn('subject-path: ${{ runner.temp }}/publish/autocontroller-${{ github.ref_name }}.tar.gz', block)

    def test_no_job_requests_issues_scope_or_reads_issues(self):
        # The tag workflow never reads Issues: the blocker gate is gone and Project membership is enforced before the tag.
        self.assertNotIn('issues:', self.text)
        for job in self.jobs:
            with self.subTest(job=job):
                self.assertNotIn('issues/', ' '.join(run_bodies(job_block(self.text, job))))

    def test_publish_job_uses_the_python_publish_command_not_raw_api(self):
        scripts = '\n'.join(run_bodies(job_block(self.text, 'publish')))
        self.assertIn('release_artifacts.py publish', scripts)
        self.assertNotIn('gh api', scripts)
        self.assertNotIn('gh release create', self.text)

    def test_release_is_never_created_as_prerelease(self):
        self.assertNotIn('--prerelease', self.text)
        self.assertNotIn('--prerelease', (ROOT / 'release_artifacts.py').read_text(encoding='utf-8'))

    def test_publish_takes_notes_from_the_annotated_tag_message(self):
        scripts = '\n'.join(run_bodies(job_block(self.text, 'publish')))
        self.assertIn('git fetch --force --no-tags origin "refs/tags/$TAG:refs/tags/$TAG"', scripts)
        self.assertIn("git for-each-ref \"refs/tags/$TAG\" --format='%(contents)' > \"$RUNNER_TEMP/notes.md\"", scripts)
        self.assertIn('--notes-file "$RUNNER_TEMP/notes.md"', scripts)
        self.assertNotIn('--generate-notes', scripts)  # no GitHub-generated fallback: publish refuses empty notes
        self.assertEqual(scripts.count('python3 release_artifacts.py publish'), 1)

    def test_notes_are_read_from_the_tag_message_only_for_an_annotated_tag(self):
        # Lightweight tags have no message: %(contents) is read only when %(objecttype) is "tag".
        scripts = '\n'.join(run_bodies(job_block(self.text, 'publish')))
        self.assertIn("--format='%(objecttype)'", scripts)
        self.assertIn('if [[ "$object_type" == "tag" ]]; then', scripts)
        contents = scripts.index("--format='%(contents)'")
        self.assertGreater(contents, scripts.index('if [[ "$object_type" == "tag" ]]; then'),
                           '%(contents) is read only inside the annotated-tag branch')

    def test_no_per_version_repository_notes_or_evidence_are_read(self):
        self.assertNotIn('docs/releases', self.text)
        self.assertNotIn('evidence.json', self.text)

    def test_candidate_qualification_is_unchanged_by_notes_change(self):
        # The notes step runs only in publish; candidate still qualifies the exact tag commit with no repo file reads.
        block = job_block(self.text, 'candidate')
        self.assertIn('python3 release_artifacts.py qualify --repo "$GH_REPO" --tag "$TAG" --sha "$SHA"', block)


if __name__ == '__main__':
    unittest.main()
