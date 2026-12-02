---
name: github-release
description: Reference for how AutoController prepares GitHub release notes and what it never does during a release. Never publish without the external controller gate.
compatibility: Requires git and GitHub CLI (gh)
---

# GitHub release preparation

Adapted for autonomous OpenCode operation from GitHub's `github/awesome-copilot` `github-release` skill (MIT), plus GitHub's documented release-notes conventions.
Source: https://github.com/github/awesome-copilot/tree/main/skills/github-release

## Scope and authority

This skill prepares a release candidate **in the existing checkout**. It does NOT own scheduling, approval, merging, tags or publishing. AutoController owns those operations outside all repositories. Never ask for human input during preparation, and never impersonate approval. A feature release requires only the controller's explicit owner acceptance gate before publication. Maintenance patches do not require human acceptance.

Follow the project's AGENTS.md and release/engineering contracts first. Do not modify, weaken, or replace them with this generic skill. Use existing native versioning and release automation; do not introduce a new release pipeline or controller files into the repository.

## Release preparation

1. Verify authenticated `gh`, clean checkout, stable SemVer release tag and the most recent published release. Compare the **actual changes** since the previous release, including merged PR titles, bodies and the source diff; never infer behavior from commit titles alone.
2. Use the version the release coordinator assigns: a feature release uses its authorized major or minor version, and a technical release is a PATCH increment. Never silently promote a technical release to a feature release.
3. Do not write a per-version release file. The controller builds the release notes deterministically from the merged PR titles (Changes and Dependencies sections, plus a compare link) and stores them in the annotated tag message. Do not replace them with generated or hand-written notes unless the controller asks for it.
4. For a dependency-only technical patch, describe meaningful dependency/security fixes and update impact; never claim product features, vulnerability remediation, platform tests, or image artifacts without evidence. Where upgrade impacts are unknown, say so rather than inventing them.
5. Release preparation does not open a release PR. The controller qualifies the candidate commit, obtains the owner's approval for a feature release, and pushes the tag. If a requirement cannot be verified, report the blocker rather than declare success.

## Prohibited actions

- Do not push a release tag, run `gh release create`, publish artifacts, or mark a release issue Done.
- Do not modify controller configuration or add repo-local autonomy policies.
- Do not ask for arbitrary approvals of routine technical releases.
- Do not use GitHub auto-generated release notes as sole evidence of acceptance, testing or changes.
