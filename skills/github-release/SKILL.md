---
name: github-release
description: Guidance for writing consistent AutoController GitHub release notes from merged changes, following SemVer and Keep a Changelog conventions, and for what a release never does. Never publish without the external controller gate.
compatibility: Tool-less; the controller supplies all evidence, so no git or gh is needed
---

# GitHub release preparation

Adapted for autonomous OpenCode operation from GitHub's `github/awesome-copilot` `github-release` skill (MIT), plus GitHub's documented release-notes conventions.
Source: https://github.com/github/awesome-copilot/tree/main/skills/github-release

## Scope and authority

This skill guides the release notes for one release candidate. It does NOT own scheduling, approval, merging, tags or publishing. AutoController owns those operations outside all repositories. Never ask for human input during preparation, and never impersonate approval. A feature release requires only the controller's explicit owner acceptance gate before publication. Maintenance patches do not require human acceptance.

Follow the project's AGENTS.md and release/engineering contracts first. Do not modify, weaken, or replace them with this generic skill. Do not introduce a new release pipeline or release files into the repository.

## Release preparation

1. The controller gathers the evidence: the merged pull requests since the previous release (titles, bodies, and whether each is a verified Renovate PR), the Issues those pull requests close, the source diff since the previous release, and any verified high or critical advisories. Compare the **actual changes**, including PR titles, bodies and the source diff; never infer behavior from commit titles alone.
2. The version is assigned by the release coordinator: a feature release uses its authorized major or minor version, and a technical release is a PATCH increment. Never silently promote a technical release to a feature release.
3. Write the notes as Markdown sections only. The controller adds the `# vX.Y.Z` title and the full compare link, stores the notes, shows them in the coordinator Issue, and uses them as the annotated tag message. Keep sections consistent: `## Highlights` when there are actual user-visible changes, `## Fixes`, `## Security`, `## Dependencies` and `## Upgrade notes` when applicable. Omit empty sections. Describe the actual changes in professional, concise English. Explain user-facing impacts, not internal commit-message jargon. Group related changes instead of copying PR titles mechanically, and avoid inflated marketing language. Give PR references as `(#N)`, note meaningful breaking changes or upgrade/migration impacts, and never invent them.
4. For a dependency-only technical patch, describe meaningful dependency/security fixes and update impact; never claim product features, vulnerability remediation, platform tests, or image artifacts without evidence. Where upgrade impacts are unknown, say so rather than inventing them.
5. Never claim a feature, a fix, a CVE, a validation result or a compatibility guarantee that the evidence does not support. Every pull request in the release scope must be referenced. Do not reference pull requests outside the scope.
6. Release preparation does not open a release PR. The controller qualifies the candidate commit, obtains the owner's approval for a feature release, and pushes the tag. If a requirement cannot be verified, report the blocker rather than declare success.

## Prohibited actions

- Do not push a release tag, run `gh release create`, publish artifacts, or mark a release issue Done.
- Do not modify controller configuration or add repo-local autonomy policies.
- Do not ask for arbitrary approvals of routine technical releases.
- Do not use GitHub auto-generated release notes as sole evidence of acceptance, testing or changes.
