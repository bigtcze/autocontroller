# AutoController Golden Standard v3

This document is cumulative: it states every current requirement, so a repository on any earlier version is reconciled against this text alone. Its version is independent of the AutoController release version and changes only when the requirements change.

This is a repository-independent engineering baseline. Derive project-specific content from actual code, existing documentation, GitHub issues, established public interfaces, and genuine verification. Existing owner-authorized requirements win over generic defaults. Never invent features, product requirements, toolchains, supported platforms, or results. Do not turn this document into a second backlog or a controller configuration.

## Governance and product contracts

Create or reconcile the following documents; preserve stronger existing requirements. All documents must describe the actual repository and actionable, enduring requirements (not ticket history or aspirational features represented as complete).

- `AGENTS.md`: concise entry point; reading map for the authoritative contracts; concrete commands for local verification and release; ordinary runtime-independent coding guidance. No agent assignments, scheduler instructions or release calendar.
- `.agents/CHARTER.md`: purpose, audience, fundamental invariants, boundaries and ownership of product decisions.
- `.agents/PRODUCT_SCOPE.md`: implemented and authorized scope, non-goals, explicit unknowns and compatibility obligations.
- `.agents/ARCHITECTURE.md`: real components, interfaces, data flows, storage, deployment, trust boundaries and architectural constraints.
- `.agents/GUARDRAILS.md`: reviewable PRs, no force push or bypass, preserve unrelated user work, no secrets or unauthorized product changes, no fabricated evidence, no weakening quality gates. Changes to product/security/engineering contracts require an explicit owner-authorized issue; preserve existing lock manifests and update them only within that authorization.
- `.agents/SECURITY.md`: threat model relevant to this application, least privilege, secrets, safe inputs, dependencies, sensitive data, supply-chain controls, vulnerability reporting; do not change remote settings or grant permissions without authorization.
- `.agents/CODE_QUALITY.md`: idiomatic language-specific implementation, reuse, clear boundaries, error handling, static analysis, compatibility, maintainability. Prefer the smallest maintainable solution that meets actual requirements; reuse established tools and interfaces before adding custom mechanisms. Avoid speculative abstractions, parallel implementations or new infrastructure without a demonstrated need.
- `.agents/TEST_STRATEGY.md`: reproducible commands; unit, integration and real E2E where applicable; deterministic isolated fixtures, behavioral regression coverage for bug fixes (judged against the acceptance criteria and expected behavior; a suitable existing test may serve; no delegator may ask for or require proof that a test fails on old or broken code, such as mutants or a mutation matrix, reverting working code, or runs against a deliberately broken implementation; its absence is not a finding, while a concrete behavioral coverage gap is; existing contract demands for such proof are removed on reconciliation, although other stronger existing requirements are preserved), negative/security cases, full-suite acceptance. No paid external services or production credentials in tests; no false success or silent skipping. Scale test depth to actual risk, complexity and impact; test meaningful behavior, public contracts, regression and security invariants at the smallest appropriate scope. Avoid incidental implementation details, documentation wording, test-double internals, test scaffolding, speculative low-value cases, duplicated coverage across layers, tests of tests/fixtures (unless a concrete failure would invalidate important evidence or isolation), unnecessary test abstractions, custom frameworks and complex fixtures; reuse standard tools and existing fixtures. Inspect existing coverage first and reuse or extend it where sufficient. No coverage quotas, test-count targets or layer ratios. Removing, replacing or consolidating redundant, obsolete, brittle or low-value tests within the authorized task scope is routine engineering that needs no owner approval, provided meaningful coverage and required gates are preserved; explain the reason and preserved coverage in the reviewed PR. Identify inherited gaps explicitly.
- `.agents/DOCUMENTATION.md`: maintain accurate README, user and developer instructions, examples, configuration and compatibility. Document actual functionality and known limitations.
- `.agents/DEFINITION_OF_DONE.md`: acceptance criteria, risk-proportionate test evidence, independent review, green PR and merged-base CI, documentation and relevant compatibility evidence. An issue is the unit of work, not a separate local task list.
- `.agents/RELEASE_QUALITY.md`: native tag-triggered release, SemVer, reproducible artifacts if applicable, verified install/upgrade behavior, changelog and release notes. Preserve existing release contract and artifact consumers.
- Additional contracts only when justified: API, UX, metrics, protocol feasibility, migrations, hardware, privacy, etc. Do not create irrelevant boilerplate. Roadmap is optional product direction, not a task backlog.
- `.agents/STANDARD_VERSION`: a text file containing only `3`. Never lower an existing higher version.

## Reproducible tooling and CI

Inspect the existing toolchain before making changes. Create or preserve a supported `mise.toml` (or existing `.mise.toml`/`.mise/config.toml`) that pins appropriate tool versions or derives them from authoritative manifests, and defines real local verification tasks. Keep package-manager lockfiles consistent. Use non-interactive commands. Never run unreviewed untrusted repository tasks with elevated privileges. Do not require Docker unless the product's existing verification or runtime requires it. Report missing host prerequisites honestly. Do not invent a passing check for an empty application: use meaningful repository validation (e.g. lint, contract consistency and build when applicable).

Preserve all existing workflows, checks, branch protection and release consumers. Create or reconcile `.github/workflows/required.yml`, triggered on `pull_request` targeting the actual default branch and on `push` to that branch (no path filters that suppress required runs). Provide a job whose visible check name is exactly `required`. Make it depend on and fail if required verification fails or is skipped unexpectedly; no continue-on-error masking. Use least privilege, trusted actions pinned appropriately, bounded timeouts and genuine tests. Verify PR and resulting default branch independently. The first bootstrap PR must introduce its own genuine gate; it may not merge before that gate passes. Preserve existing required workflow protections, and do not change branch protection settings merely to make a PR mergeable.

Create or reconcile `.github/workflows/release.yml` for native stable SemVer tag-triggered qualification and publication of product-appropriate artifacts and release notes. The workflow must be enabled and triggered by a push of stable `vX.Y.Z` tags, and it exposes the public GitHub Release only after all mandatory checks and artifacts succeed. Preserve a compatible existing release workflow. Do not publish or push tags during bootstrap. Ensure least privilege, actual validation and safe artifact behavior. Preserve existing publishing pipelines; avoid duplicate publication, and if adapting an existing pipeline requires a product decision, report the blocker instead of guessing. Controller-managed feature releases require the configured owner's explicit approval; routine technical patch releases follow existing controller policy.

## Development tooling

Apply each item only where it fits the repository, and keep an equivalent or stronger existing tool instead of adding a second one.

- **Formatting**: one idiomatic formatter per applicable language, with versioned configuration, a local command that formats and a non-mutating check in required CI. Adopt it incrementally when a repository-wide reformat would bury real changes; keep a deliberate existing style.
- **Editor settings**: an `.editorconfig` that matches the actual conventions, where it is useful.
- **Mise tasks**: documented tasks for formatting, linting, a fast deterministic local check and the full verification. Keep existing task names.
- **Static typing and contracts**: static type checking where the language supports it. Keep each machine-readable contract (API schema, generated types or clients) in one source and fail CI when generated files drift from it.
- **Templates**: a concise pull request template (scope, linked issue, verification actually run, risk, known limitations) and short issue templates. Do not auto-apply labels that automation interprets.
- Git hooks stay optional. Required CI is the authority.

## Supply chain and security automation

Reuse equivalent existing controls, never duplicate a gate, and require no paid service. Record a control that does not apply, or that the repository's plan or visibility does not support, with the reason in `.agents/SECURITY.md`.

- **Pinned inputs**: pin GitHub Actions to full commit SHAs with a readable version comment and Docker base images to digests. Pin every tool or script that CI, builds or installers download, and verify its checksum or signature before use. Commit package-manager lockfiles and install from them. Renovate maintains these pins.
- **Static security analysis**: security-focused static analysis of the languages actually used, on pull requests and on the default branch (CodeQL preferred where available). A newly introduced serious finding (error level, or high or critical severity) fails the required check. Findings that already exist on the default branch are tracked and do not block unrelated pull requests. Suppress a finding only with a recorded reason.
- **Vulnerability management**: automated checks for known vulnerabilities in dependencies and, where a tool supports it, in distributed artifacts such as images and bundles. Check newly introduced dependencies on pull requests and existing ones on a schedule; a newly published advisory must not break unrelated pull requests. Fix actionable findings through normal issues, pull requests and Renovate vulnerability updates.
- **Release integrity**: publish SHA256 checksums and signatures or attestations with build provenance for the release artifacts, created by the release workflow before the release is public, and document how a user verifies them. Use immutable releases where the platform supports them and the owner has authorized them.

Remote repository settings (code scanning, immutable releases, branch protection, app installation) belong to the owner. List the needed ones in the pull request; never change them without authorization.

## Dependencies

Create or reconcile existing Renovate configuration (one authoritative configuration), with `config:recommended` where compatible, `dependencyDashboard: true`, appropriate managers for actual dependencies including GitHub Actions, container images and toolchain where supported, and digest pinning for actions and images. For regular (non-security) update proposals, set these repository-level defaults in that configuration:

```json
{
  "prConcurrentLimit": 5,
  "branchConcurrentLimit": 5,
  "prHourlyLimit": 0,
  "minimumReleaseAge": "3 days"
}
```

Preserve project-specific settings and schedules, including grouping, managers, security and vulnerability rules, stronger or explicitly authorized values, and documented exceptions; the defaults do not override them. Do not enable blanket automerge that bypasses controller review. The GitHub App must be installed by the repository owner; do not pretend it has been authorized. Include its setup link in delivery notes.

## Delivery

Use the ordinary orchestrator → fixer → independent oracle review workflow. Before the independent review approves the exact committed tree, run only focused checks; the full local verification runs once on that approved tree, before push, and its passing result is reused while the tree is unchanged. Run meaningful actual verification; distinguish inherited issues and do not fake success. Create a single PR linked to the bootstrap or upgrade issue. Never close or merge it yourself, never change the controller, never create another backlog, and never start unrelated work. The controller verifies the exact PR commit, then checks the merged default branch. If anything cannot be made safe, leave the PR draft and explain the concrete blocker.

Commits follow the Developer Certificate of Origin 1.1: each carries a `Signed-off-by` trailer (`git commit -s`) naming the configured Git identity of the responsible operator. For agent commits that is the checkout's configured identity, not the agent's. Never add a sign-off for another person, change the configured identity to do so, or rewrite pushed history to add one. Squash and merge commits keep the existing sign-offs in order and add the operator's. Rebase merges keep the commits' own sign-offs unchanged and add none.
