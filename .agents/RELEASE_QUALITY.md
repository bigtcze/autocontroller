# Release quality

This file is the release contract. The implemented flow is described in
[docs/USAGE.md](../docs/USAGE.md#releases) and
[docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md#release-automation).

## Contract

- Versions are stable SemVer tags `vMAJOR.MINOR.PATCH`, chosen by the
  controller. No pre-release tags or releases are published, and no pre-release
  tag triggers publication.
- Release notes must have meaningful content (`release_policy.notes_content`): a
  heading, a bare version title or a compare link alone is a placeholder. The
  coordinator waits in prepare when no merged PR gives factual notes. Verify
  completes only when the published body references every PR of the notes
  (`#N` or `/pull/N`). An empty or placeholder body is replaced once with the
  notes; a meaningful body missing PR references gets the missing note lines
  appended once. A meaningful body is never overwritten, and a persistent
  mismatch after that one repair waits with a warning.
- Release notes come from the annotated tag message that the controller writes
  from the merged scope. No per-version file is kept in the repository, and no
  release file is read from the repository.
- Tags are created only by the controller or the owner, at a commit on `main`
  whose `required` push CI is green. The controller never moves an existing tag.
  Agents never run `gh release create` or push tags.
- The controller never creates a GitHub Release itself. The tag starts
  `.github/workflows/release.yml`, which publishes it.
- Feature releases need the owner's explicit approval of the exact tag and SHA
  (see [SECURITY.md](../docs/SECURITY.md#release-approval)). Technical releases
  (`HOTFIX` and `MAINTENANCE`) need no approval but meet every per-release
  requirement below.
- Every public stable release is published only for one exact candidate commit
  on `main`, and must have:
  - a green `required` push run on that commit;
  - reproducible release artifacts with a verified `SHA256SUMS` manifest;
  - no open `release-blocker` Issues, with a missing label treated as a blocker;
  - no partial release, such as source code without verified artifacts.
- A feature release additionally needs a successful product-qualification run on
  the exact candidate. By default, in AutoController's own repository, that is
  `vm-lifecycle.yml` with its four VM jobs. Other repositories set
  `release.qualification_workflow` and `release.qualification_jobs`, or get none.
- Deterministic fixtures and simulations never substitute for real product
  qualification. Real GitHub and AI live behaviour is not a release gate.
- Release-specific scope, checklists and readiness status are tracked in GitHub
  Issues, not in this file. Evidence for published releases is in
  [docs/VALIDATION.md](../docs/VALIDATION.md).
- An ordinary engineering Issue authorizes engineering work only. It does not
  authorize a release, release scheduling or version selection. Release
  coordination and approval are controller-generated (a coordinator Issue, and
  exact tag and SHA feature approval from the controller's account), and are
  separate from engineering Issues. Coding agents never create tags or releases.

## Implementation

- `.github/workflows/release.yml`, on a SemVer tag push:
  - `qualify` re-runs the regression matrix (`regression.yml`, `full: true`).
  - `candidate` checks the tag is on `main`, then `release_artifacts.py qualify`
    requires a completed, successful `required.yml` push run on the exact tag
    commit, no open `release-blocker` Issues and, for feature releases, a
    successful `vm-lifecycle.yml` run on that commit with all four `vm (<distro>)`
    jobs.
  - `artifacts` builds `autocontroller-<tag>.tar.gz` and `SHA256SUMS` in
    `debian:12`, `debian:13`, `ubuntu:24.04` and `ubuntu:26.04` containers, all
    digest-pinned. The four builds must be byte-identical.
  - `publish` rebuilds on the runner, must match the artifact digest, creates a
    draft with the annotated-tag notes and both assets, checks each asset's
    GitHub digest against the local SHA256 values, re-checks blockers and only
    then publishes by release ID. It refuses to replace an existing published
    release. A blocker opened after qualification keeps the draft unpublished and
    deletes it.
  - The publish logic lives in `release_artifacts.py publish`. The workflow calls
    it with `--notes-file` (from the tag message). A lightweight tag, or a message
    with no meaningful content, fails the publish job before any GitHub call:
    there is no GitHub-generated or placeholder fallback.
- Controller: blocks tag creation while `release-blocker` Issues are open (label
  from `release.blocker_label`). AutoController's own release must use the
  canonical `release-blocker` label.
- Controller coordination: while engineering work is open, the coordinator holds
  every phase except verify. Once the tag is pushed, verify runs without waiting
  for that work and makes no AI call.
- Label existence, for all three gates (controller pre-tag,
  `release_artifacts.py qualify`, and the `publish` recheck): GitHub lists no
  Issues for a missing label, so a missing blocker label or an unreadable label
  listing blocks the release. The controller creates the configured
  `release.blocker_label`, when absent, before the controller pre-tag check;
  onboarding creates it through the same shared provisioning. An existing label
  is never changed, and a differently cased look-alike is never created.
- Installed-controller lifecycle (`onboarding.py update|rollback|remove|uninstall`):
  - Run lifecycle commands from a normal terminal. They are refused when
    `OPENCODE_SESSION_ID` or any `AUTONOMY_*` marker is set. This is a logical
    guard against an agent running them, not a sandbox.
  - `rollback --recover` resolves an interrupted rollback. A leftover
    `rollback/swap` blocks `update` and `rollback`, and `doctor` reports it as a
    failure. Recovery restores the release the rollback replaced and verifies it
    against `MANIFEST.sha256` before the marker is removed. When the rollback had
    already replaced the old store, recovery finishes the commit. A leftover
    `rollback/previous.old` with no swap is deleted by the same command; `doctor`
    warns about it until then.
  - A drain request counts only while an operation holds `lifecycle.lock`. A
    `state/drain.request` without that lock is stale: workers ignore it and
    `doctor` fails with the `rm` command to remove it. Remove it by hand only
    after confirming no update is running.
  - Restart risk (not tested live): onboarding enables `autocontroller.service`.
    A swap stops the unit first, but if the machine reboots while a swap is in
    progress, the enabled unit can start on a partly replaced tree. `doctor`
    reports a leftover `rollback/swap` or `rollback/incoming`, and
    `rollback --recover` restores the pre-rollback tree from `swap`. A leftover
    `incoming` (an interrupted update) is not restored by any command yet; it
    blocks further updates until a human inspects it. Nothing here prevents a
    boot-time start.
- `required_assets` entries may use the `{tag}` placeholder.

Requirements that every release must still meet:

- Owner approval of the exact tag and SHA for feature releases. The controller
  enforces this.
- The product-qualification run for the exact candidate (feature releases).
  The controller validates the workflow run through the API before tagging.

Known limitation: `update` and `rollback` have not yet been exercised between two
published GitHub releases. See [docs/VALIDATION.md](../docs/VALIDATION.md).
