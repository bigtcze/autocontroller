# Security

## Threat model

AutoController runs on a dedicated VM account with persistent GitHub CLI OAuth
credentials and executes AI agents that run arbitrary code from managed
repositories. Relevant threats:

1. **Public-repository impersonation**: outsiders open Issues, fork PRs or
   branches named like bots (`renovate/...`), or link fork PRs with
   `Closes #n`, to get agent work, merges or blocking state.
2. **Prompt injection** via Issue/PR/comment/repository content.
3. **Malicious dependencies/actions** (supply chain) in this repo and in CI.
4. **Credential exposure**: GitHub token, provider credentials, memory grants.
5. **Cross-project leakage** through checkouts, state or memory.
6. **Production interference** by development work on this repository.

## Required controls

- Work authorization: an Issue is schedulable only as a native Issue of the
  configured repository and a member of its configured GitHub Project with a
  nonterminal status. Onboarding imports only open Issues authored by
  `OWNER`/`MEMBER`/`COLLABORATOR`. The controller itself never adds Issues to the
  Project after onboarding. The orchestrator, per the work prompt, adds the
  necessary follow-up Issues it creates for an already-authorized task to the same
  repository's configured Project and verifies them; it never admits unrelated or
  external Issues.
- Renovate identity: login `renovate[bot]`, type `Bot` and the GitHub.com
  Renovate App user id, **and** head repository equal to the configured
  repository. Branch prefix or login text alone is never sufficient; the live
  PR is re-verified before any agent invocation.
- Review exception (issue #230): only an original Renovate update may merge
  without native `oracle` evidence. It needs the identity above, exactly one
  commit that is the head and that GitHub signed for the Renovate App, no
  recorded agent task or retry, green checks and a merge state in which GitHub
  permits the merge, all re-read right before the exact-SHA merge. Pending or
  unknown state waits; any other candidate keeps the review gate.
- Linked and repair PRs are considered only when their
  head is in the same repository; fork PRs are ignored.
- Merges require the exact reviewed head SHA (for the review exception above, the exact verified head SHA), green `required` and no admin
  bypass. Feature releases require a new, unedited approval comment bound to tag and SHA, posted by the controller's authenticated account (numeric id). GitHub cannot distinguish a human from an agent with the same credentials, so this is a same-account model (see [docs/SECURITY.md](../docs/SECURITY.md#release-approval)).
- A human-input blocker is freed by an admin or write collaborator's comment (verified by numeric id) or by a relevant change to that Issue; controller comments are identified by persisted IDs, never by account or content, and replies never grant authority (issue #150). Blocker lines are read only from the agent's final message, and awaiting Issues are not offered to the selector.
- Prompts label GitHub content as untrusted data. A follow-up Issue may carry the release-blocker label only when it is a genuine blocker found during authorized work; the label never authorizes work.
- Least privilege: workflows default to `contents: read`; only the release
  `publish` job has `contents: write`. No `pull_request_target`, no secrets in
  PR workflows, `persist-credentials: false`, third-party actions pinned to
  full commit SHAs (Renovate maintains digests). CI and release container
  images are pinned to image digests, which Renovate also maintains.
- Runtime files 0600/0700, `UMask=0077`, `NoNewPrivileges=true`; the memory
  socket directory must be private; the pinned OpenCode, Engram and ast-grep packages
  (`runtime.lock.json`) are checksum-verified and size-bounded, and there is no
  floating version lookup or independent upgrade.
- The regression suite (locally and in PR/push CI) runs offline: no tokens, no
  network, no `gh`/`opencode` on `PATH`, no `systemctl`, isolated `HOME`. The
  real-runtime E2E suite calls only the verified pinned OpenCode by explicit
  path, against a local fixture. Other test paths:
  see the scope rule in `.agents/TEST_STRATEGY.md`.

- Web service (#119, [docs/WEB.md](../docs/WEB.md)): sessions are server-side and in memory; login is throttled
  per client and globally; mutations require JSON, a matching Origin and CSRF; forwarded headers are trusted only
  from `web.trusted_proxies`; settings never return secrets and refuse identity changes. The default bind is
  `0.0.0.0`. The web service's venv is hash-pinned and private to `runtime/web-<sha12>/`. Web admin access equals
  arbitrary command execution as the controller user (the full statement is in `docs/SECURITY.md`); the admin password
  and the bind address are the controls (loopback or a firewall, see `docs/WEB.md`).
  GitHub connect (#124) runs `gh auth login|refresh --web` and returns only the one-time code and the
  `https://github.com/login/device` URL; tokens are never read or returned, and `GH_TOKEN`/`GITHUB_TOKEN` is refused.
  Onboarding from the GUI passes one validated repository URL as an argv element, requires explicit consent flags and
  `onboarding.py add` keeps the agent refusal (B1); the GUI path is an authenticated administrator action. The GUI
  renders GitHub links from controller or GitHub data only after an `https://github.com/` check, and never posts
  release approvals.

## Supply chain and CI controls

- Every third-party action is pinned to a full commit SHA with a version comment, mise itself is pinned by `version` on every `jdx/mise-action` step, and the tools it installs are pinned exactly in `mise.toml`. Renovate maintains the pins (`helpers:pinGitHubActionDigests`, the github-actions and mise managers, the npm and pip lockfile managers).
- No workflow uses `pull_request_target`, `secrets.` or `continue-on-error`. Workflows have read-only top-level permissions. Two jobs hold write scopes: `publish` in `release.yml` (contents, id-token, attestations) and `codeql` in `required.yml` (security-events, to upload results).
- CodeQL (`python`, `javascript-typescript`, `actions`) gates pull requests on new serious findings only. See `docs/DEVELOPMENT.md` ("Security gates").
- OSV-Scanner gates pull requests on new high or critical known vulnerabilities in `web/package-lock.json` (which also locks the `web/tools/openapi` workspace) and `web-requirements.txt`, and a weekly scan reports existing ones (not gating).
- Release provenance: `publish` creates a keyless build-provenance attestation for the release archive before the release is public. Verification is in `docs/DEVELOPMENT.md` ("Verifying a release").

Known gaps and their reasons:

- `runtime.lock.json` is not scanned. OSV-Scanner has no extractor for it (exit 127); it names three components by version and source URL, with no package-ecosystem metadata. Scanning it needs a generated SBOM or a mapping, which this change does not build.
- Dependency review is not used. The repository's dependency-graph API is disabled (403 on compare, 404 on SBOM), so a dependency-review job would fail every pull request. Enabling the dependency graph is an owner decision.
- Immutable releases are an owner setting. The draft-then-publish flow in `release_artifacts.py publish` is compatible in principle, but it is not verified against the live API.
- CodeQL on fork pull requests: the token is read-only, so the upload is skipped and the gate runs on the local output only.

## Known limitations

Agents are not sandboxed and run with the controller user's privileges; the
memory scope is logical only. The web service is single-administrator, and its
proxy path and systemd launch are not verified against a live remote proxy or
systemd. Use a dedicated account, trusted repositories and
no passwordless sudo.

## Vulnerability reporting

Report suspected vulnerabilities privately via GitHub Security Advisories
("Report a vulnerability") on `bigtcze/autocontroller`; do not open a public
Issue with exploit details. Do not change remote security settings or grant
permissions without owner authorization.
