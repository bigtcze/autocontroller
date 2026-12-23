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

1. The controller gathers the evidence: the merged pull requests since the previous release (titles, bodies, and whether each is a verified Renovate PR), the Issues those pull requests close, the source diff since the previous release, the project documentation and screenshots at the candidate commit, the required check state, the release assets, and any verified high or critical advisories. Compare the **actual changes**; never infer behavior from commit titles alone.
2. The version is assigned by the release coordinator: a feature release uses its authorized major or minor version, and a technical release is a PATCH increment. Never silently promote a technical release to a feature release.
3. Write natural, professional English for users and operators. Start with a brief introduction. Then organise the changes by meaningful product topics with their practical impact, using your own `##` or `###` headings. Scale the length to the release: a short note for a maintenance patch, a moderate one for a minor release, a fuller one for a major release. Do not repeat the user manual; link to the documentation instead.
4. Where the evidence supports it, add before and after behavior, important upgrade steps and compatibility notes, the actual impact of security fixes, concise testing results that were really verified, known limitations, and artifact information. Embed a screenshot only from the supplied screenshots, and link only to the supplied URLs.
5. Group routine dependency updates and mention only the meaningful ones. Omit internal CI, tooling and test changes that do not affect users or operators. Reference pull requests selectively as `(#N)`, never as an exhaustive list.
6. Never invent a feature, a fix, a CVE, a validation result, a compatibility guarantee or a link. Never claim a check passed unless the evidence says so, and never describe product qualification, artifacts or publication as done: they happen after the notes are written.
7. Release preparation does not open a release PR. The controller qualifies the candidate commit, obtains the owner's approval for a feature release, and pushes the tag. If a requirement cannot be verified, report the blocker rather than declare success.

## Prohibited actions

- Do not push a release tag, run `gh release create`, publish artifacts, or mark a release issue Done.
- Do not modify controller configuration or add repo-local autonomy policies.
- Do not ask for arbitrary approvals of routine technical releases.
- Do not use GitHub auto-generated release notes as sole evidence of acceptance, testing or changes.
