# Usage

Command reference for the `autocontroller` CLI. Run these from a normal terminal. Lifecycle commands refuse to run inside an agent session (see [SECURITY.md](SECURITY.md)). If `autocontroller` is not on your interactive `PATH`, use `~/.local/bin/autocontroller`.

## Commands

| Command | What it does |
| --- | --- |
| `autocontroller add [URL]` | Enrolls another repository (the URL is optional; without it you are prompted). Restarts the service gracefully to load configuration. |
| `autocontroller status` | Shows the installed version, service state, the kept previous release, each project's cycle phase, drain and memory-failure markers, and the last update result. Read-only. |
| `autocontroller doctor` | Verifies the installed program files against `MANIFEST.sha256` (release installs), the unit and CLI links, and leftover interrupted operations. It also runs the OpenCode runtime check and the controller's `--check`. It reports problems and exits nonzero. It does not repair anything. |
| `autocontroller logs` | Follows the service journal (`journalctl --user -u autocontroller.service -n 50 -f`). |
| `autocontroller memory` | Runs the Engram health check (`memory.py --health`). |
| `autocontroller memory inspect OWNER/REPO [--query TEXT] [--shared]` | Read-only inspection of one repository's memory, optionally filtered by query, or of the shared scope. |
| `autocontroller start` / `stop` | Starts or stops the service. |
| `autocontroller update [--tag vX.Y.Z] [--yes] [--health-seconds N] [--drain-timeout S]` | Updates to the latest stable release, or to `--tag`. See [OPERATIONS.md](OPERATIONS.md). |
| `autocontroller rollback [--yes] [--health-seconds N] [--drain-timeout S] [--recover]` | Restores the previous release kept by the last successful update. `--recover` resolves an interrupted rollback. |
| `autocontroller remove <repo> [--force] [--delete-local-data] [--drain-timeout S]` | Removes one repository from the configuration. |
| `autocontroller uninstall [--purge] [--drain-timeout S]` | Removes the installed program files and service links. |

## Options

| Option | Applies to | Meaning |
| --- | --- | --- |
| `--yes` | update, rollback, remove, uninstall | Skips the confirmation prompt. It does not bypass the purge confirmation. |
| `--tag vX.Y.Z` | update | Installs this release instead of the latest stable one. Downgrades are refused. |
| `--health-seconds N` | update, rollback | How long the service must stay active and ready after a change. Default 30. |
| `--drain-timeout S` | update, rollback, remove, uninstall | How long to wait for workers to park at a safe point. Default 3600 seconds. |
| `--force` | remove | Removes a repository even while it has an unfinished cycle. Its checkout, GitHub state and memory are kept. |
| `--delete-local-data` | remove | Also deletes the repository's checkout, under the safety rules in [OPERATIONS.md](OPERATIONS.md). |
| `--purge` | uninstall | Also deletes `config.json` and `state/`. You must type `purge` at the prompt. |
| `--recover` | rollback | Resolves an interrupted rollback. |

## Daily checks

```sh
autocontroller status
autocontroller doctor
autocontroller logs
```

`doctor` exits nonzero when it finds a problem, so it can be used in a script. A healthy install reports no failures.

## Work flow and the Project

- Work is selected from the repository's dedicated GitHub Project. Add real repository Issues to that Project. Draft Project cards are not work.
- The controller never adds Issues to the Project after onboarding. Membership in the Project, with a nonterminal status, is what authorizes an Issue.
- Each repository has its own Project, checkout, checkpoint, retry state and local memory.

## Releases

Release automation is designed in [ARCHITECTURE.md](ARCHITECTURE.md#release-automation). This section is the how-to. Release automation is enabled through `release.enabled` in the configuration.

To request a release:

1. Add a real Issue titled `Release vX.Y.Z` to the Project, or `Feature release vX.Y.Z` to force approval.
2. The agent opens one reviewed release-preparation PR for the Issue. Its body must close the Issue (`Closes #N`). For a maintenance release the controller instead looks for a PR whose body contains the line `Autocontroller-Release: vX.Y.Z`. Only same-repository PRs count.
3. After the PR merges and push CI passes on the merged commit, the controller decides whether approval is needed. An initial release, a major or minor bump, or a title containing "feature release" needs approval. A patch release goes straight to publication.
4. For a feature or initial release, the controller posts a comment starting `AUTOCONTROLLER_FEATURE_RELEASE_REQUEST tag=<tag> sha=<sha>` on the Issue. The configured approver (`release.approver`) must post a **newer** comment whose body is exactly `APPROVE FEATURE RELEASE <tag> <sha>`. Any change to the candidate SHA needs a new approval.
5. For AutoController's own releases, feature and initial releases also need the owner-committed `docs/releases/<tag>.evidence.json` at the tag commit. AutoController's `release.yml` `candidate` job enforces it with `release_artifacts.py qualify`; the controller does not read that file, and a managed repository's own release workflow decides its own checks. See [releases/README.md](releases/README.md).

Before tagging, the controller requires green main CI on the candidate and no open Issues with the configured blocker label (`release.blocker_label`, default `release-blocker`). It then pushes an annotated tag. The tag starts `release.yml`, and the controller verifies the published GitHub Release and its `required_assets`.

Maintenance (patch) releases are proposed automatically. They need an existing published release, at least `maintenance_days` since it, at least `maintenance_min_renovate_prs` merged Renovate PRs, and no other merged PR since then unless that PR is technical. A PR is technical if it is a verified Renovate PR or carries one of these labels: `dependencies`, `dependency`, `maintenance`, `chore`, `security`, `bugfix`, `bug` or `fix`. A feature release Issue that is already active suppresses them. They go straight to publication without an approval request.

## Configuration changes

The controller reads `config.json` once at startup. After you change it, restart the service:

```sh
autocontroller stop
autocontroller start
```

`add` and `remove` already restart the service. Keys are documented in [CONFIGURATION.md](CONFIGURATION.md). Onboarding writes `config.json`, so edit it only for the keys listed there.
