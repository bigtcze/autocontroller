# Release quality

This file is the release contract. The implemented flow is described in
[docs/USAGE.md](../docs/USAGE.md#releases) and
[docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md#release-automation).

## Contract

- Versions are stable SemVer tags `vMAJOR.MINOR.PATCH`, chosen by the
  controller. No pre-release tags or releases are published, and no pre-release
  tag triggers publication.
- Release notes are AI-authored from the bundled `skills/github-release/SKILL.md`
  and bounded, untrusted evidence (merged PRs, closed Issues, source diff,
  project documentation and existing screenshots at the candidate commit,
  required check state, configured release assets, verified advisories). The
  controller validates them before any tag push
  (`release_policy.release_notes_errors`): the `# tag` title, the exact compare
  link, no level-1 heading, a brief introduction, meaningful content, PR
  references only within the release scope, and no advisory that no release PR
  mentions, and refuses code fences and setext headings (`===` or `---`
  underlines). Links and images are checked once at generation
  (`release_policy.notes_link_errors`): only supplied URLs, and images only from
  supplied screenshots; each link is `[text](url)` with no title and no square
  bracket in its text, followed by punctuation or a space; HTML entities,
  references in any form GitHub links (`GH-N`, `owner/repo#N`, `owner/repo/pull/N`,
  `/issues/N`), and raw HTML or angle brackets (even in inline code, except an
  `<https://...>` autolink) are refused. The link check runs only after the
  structural check passes.
  Invalid or failed output waits under `release:0` backoff. The coordinator
  waits in prepare when no merged PR gives factual notes. Verify
  completes only when the published body references every PR that the notes
  reference (not every PR of the release)
  (`#N` or `/pull/N`). An empty or placeholder body is replaced once with the
  notes; a meaningful body missing PR references gets the missing note lines
  appended once. A meaningful body is never overwritten, and a persistent
  mismatch after that one repair waits with a warning.
- Release notes come from the annotated tag message that the controller writes
  from the validated AI notes for the candidate. No per-version file is kept in the repository, and no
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
  - no admitted non-terminal Project work before the tag is pushed (the controller's
    existing open-work hold, which also covers open Renovate PRs and live retries;
    Issue labels do not gate release);
  - no partial release, such as source code without verified artifacts.
- A feature release additionally needs a successful product-qualification run on
  the exact candidate. By default, in AutoController's own repository, that is
  `vm-lifecycle.yml` with its four VM jobs. Each job runs the fresh-install scenario and the
  v1.1.1 upgrade and rollback scenario. Other repositories set
  `release.qualification_workflow` and `release.qualification_jobs`, or get none.
- Deterministic fixtures and simulations never substitute for real product
  qualification. Real GitHub and AI live behaviour is not a release gate.
- Release-specific scope, checklists and readiness status are tracked in GitHub
  Issues, not in this file. Historical release-path evidence and known limitations
  are in [docs/VALIDATION.md](../docs/VALIDATION.md).
- An ordinary engineering Issue authorizes engineering work only. It does not
  authorize a release, release scheduling or version selection. The controller
  generates the release coordinator Issue and the approval request; a feature
  release's approval is the owner's exact tag and SHA comment from the
  controller's account. Both are separate from engineering Issues.

## Implementation

- `.github/workflows/release.yml`, on a SemVer tag push:
  - `qualify` re-runs the regression matrix (`regression.yml`, `full: true`).
  - `candidate` checks the tag is on `main`, then `release_artifacts.py qualify`
    requires a completed, successful `required.yml` push run on the exact tag
    commit and, for feature releases, a successful `vm-lifecycle.yml` run on that
    commit with all four `vm (<distro>)` jobs. It reads no Issues.
  - `artifacts` (`contents: read`) first builds the compiled GUI once with the mise-pinned Node (`npm ci --ignore-scripts`,
    `npm run build`; the lockfile's only install script is the darwin-only `fsevents`, and the Linux build with
    `--ignore-scripts` gave a byte-identical `web/dist`), then passes it read-only into each container as `--web-dist`.
    The archive carries `web/dist/` and `BUNDLE.json`; a commit that declares the `web` program dir fails closed without
    the dist. `artifacts` builds `autocontroller-<tag>.tar.gz` and `SHA256SUMS` in `debian:12`, `debian:13`,
    `ubuntu:24.04` and `ubuntu:26.04` containers, all digest-pinned. The four builds must be byte-identical. It exports
    two digests: the archive `sha256` and `web_sha256`, the `web-digest` of `web/dist` (the value `BUNDLE.json` records).
    Its last step uploads `web/dist` as the `web-dist` artifact.
  - `publish` (the only `contents: write` job) runs no npm, npx, Node or mise code, because it is the job that can write
    releases. It downloads `web-dist` outside the checkout and refuses unless its `web-digest` equals
    `needs.artifacts.outputs.web_sha256`. The compiled GUI is data bound to that digest. It then rebuilds the archive
    from the verified `web-dist`, which must match the artifact digest, creates a
    draft with the annotated-tag notes and the source archive, `SHA256SUMS`
    and the lock-pinned runtime archives, checks each asset's GitHub digest
    against the local SHA256 values and only then publishes by release ID. It
    refuses to replace an existing published release. Once the tag is pushed the
    workflow enforces technical checks only: an Issue opened or admitted after
    the tag does not abort it.
    Before it creates the draft, the job attests the build provenance of the source archive
    (`actions/attest-build-provenance`; only this job has `id-token: write` and `attestations: write`). Users verify
    it as described in `docs/DEVELOPMENT.md` ("Verifying a release"). Immutable releases are an owner setting.
  - The publish logic lives in `release_artifacts.py publish`. The workflow calls
    it with `--notes-file` (from the tag message). A lightweight tag, or a message
    with no meaningful content, fails the publish job before any GitHub call:
    there is no GitHub-generated or placeholder fallback.
- Controller: membership in the configured GitHub Project is the release
  authorization boundary. Admitted non-terminal Project work holds the release
  before the tag is pushed, through the existing Kanban checks (`open_work`,
  checked again immediately before the tag). An Issue that is not admitted has no
  effect on release, whatever its labels.
- Controller coordination: while admitted engineering work is open, the
  coordinator holds every phase except verify. Once the tag is pushed, verify runs
  without waiting for that work and makes no AI call.
- Failed native release run: when the release workflow fails for the pushed tag at its
  commit, the controller opens one `release-blocker` repair Issue that links the run.
  Pending or unreadable runs are never treated as failures. The coordinator leaves
  verify only after main has moved and the repair Issue's Project item is terminal
  (settled). Until then it waits, so unrelated `main` movement cannot drop
  verification. A successful re-run of the failed tag's workflow completes verify on
  the original tag. Otherwise the release resumes at the next free patch tag with the
  same classification and gates, and a FEATURE takes that tag without a version call.
  The failed tag is never moved or deleted. If that tag's runs can no longer be read
  (for example, after log retention expires), the existing collision refusal applies.
- `release-blocker` label (`release.blocker_label`): informational. The controller
  uses it for the repair Issues it opens (qualification and native-workflow
  repairs). A repair path creates the configured label when it is absent, through
  the shared provisioning that onboarding also uses. An existing label is never
  changed, and a differently cased look-alike is never created; the repair then
  fails closed. The release gates never read it.
- Installed-controller lifecycle (`onboarding.py update|rollback|remove|uninstall`):
  - Run lifecycle commands from a normal terminal. They are refused when
    `OPENCODE_SESSION_ID` or any `AUTONOMY_*` marker is set. This is a logical
    guard against an agent running them, not a sandbox.
  - `update --recover` and `rollback --recover` run the same recovery of the
    unified transition record (`updates/transition.json`). A `staged` record
    restores `rollback/incoming`; a `committing` record finishes the rename. Each
    restored tree is verified against `MANIFEST.sha256` before the record is removed.
    Recovery is idempotent. A leftover v1.0.0 `rollback/swap` blocks `update` and
    `rollback`, and `doctor` reports it as a failure until the installed release's
    `rollback --recover` resolves it. A leftover v1.0.0 `rollback/previous.old` is
    deleted by `rollback --recover`; `doctor` warns about it until then.
  - A drain request counts only while an operation holds `lifecycle.lock`. A
    `state/drain.request` without that lock is stale: workers ignore it and
    `doctor` fails with the `rm` command to remove it. Remove it by hand only
    after confirming no update is running.
  - Restart risk (not tested live): onboarding enables `autocontroller.service`.
    A swap stops the unit first, but if the machine reboots while a swap is in
    progress, the enabled unit can start on a partly replaced tree. `doctor`
    reports a leftover transition record or `rollback/incoming`. Recover it with
    `onboarding.py update --recover --install-root <install>` run from the extracted,
    verified archive of the newer of the two releases named in the record, not with
    the installed command (see [docs/OPERATIONS.md](../docs/OPERATIONS.md#recovering-an-interrupted-update)).
    A leftover v1.0.0 `rollback/swap` is resolved by the installed release's
    `rollback --recover`. Nothing here prevents a boot-time start.
- `required_assets` entries may use the `{tag}` placeholder.

Known limitation: `update` and `rollback` have not yet been exercised between two
published GitHub releases. See [docs/VALIDATION.md](../docs/VALIDATION.md).
