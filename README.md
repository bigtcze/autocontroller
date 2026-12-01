# AutoController

**One repository URL. An autonomous, evergreen development workflow.**

AutoController coordinates existing OpenCode V2 and Oh My OpenCode Slim agents against native GitHub Issues, Projects and pull requests. It is not an AI provider, a new agent framework, or a second issue tracker. No Docker, web UI, separate database service or additional model is required by the controller itself.

> **Unreleased development version — not a public release.** The controller core and simulated integrations are regression tested. Fresh-VM onboarding, live GitHub provisioning, and the first complete bootstrap PR have not yet passed live acceptance testing. Use a disposable trusted repository first. Licensed under the [MIT License](LICENSE).

## Quick start (development)

Target platforms: Debian 12/13 and Ubuntu 24.04/26.04 LTS on an amd64 or arm64 VM with systemd. These are the intended support matrix, not yet a certified clean-VM test matrix. Use a normal, sudo-capable account with OpenCode V2, OMO Slim (`orchestrator`, `fixer`, `oracle`) and a working, persistent provider configuration. The controller does not install, modify or upgrade OpenCode or OMO.

From a published release archive (`autocontroller-vX.Y.Z.tar.gz` and `SHA256SUMS`, built by `release.yml`; no public release has been published yet; the publish step is `release_artifacts.py publish`, which creates a draft, verifies it, and only then publishes, and re-checks open release blockers before publishing):

```sh
sha256sum -c SHA256SUMS
tar -xzf autocontroller-vX.Y.Z.tar.gz
cd autocontroller-vX.Y.Z
bash install.sh
```

From a source checkout or an extracted source package, the same `bash install.sh` applies.

The installer provisions missing system tools (Git, Python, GitHub CLI, mise), enables user lingering, installs the user service and starts guided onboarding. GitHub authorization uses the official CLI device flow; follow its on-screen browser instruction. Enter the URL of a repository you control and confirm autonomous changes. You authorize the controller to create and merge reviewed PRs under the account's permissions, including for existing open issues. It cannot bypass required GitHub checks or rules using administrative merge flags. Existing branch protection is not removed. An empty repository gets a minimal initial commit to establish a base branch.

Before the config is written or the service is restarted, onboarding verifies that the default branch requires the `required` status check, for this account. It reads classic branch protection and the repository's active rulesets (read-only). If neither enforces the check, onboarding stops unless a repository admin is at the terminal. An admin can then consent, separately from the first confirmation, to adding one new repository ruleset named `AutoController required check` on the default branch: it requires the `required` check from GitHub Actions and has no bypass actors. Existing protection and rulesets are never edited or removed. After the add, onboarding re-reads GitHub and proceeds only if the branch now enforces the check. A non-admin, a declined prompt, or an ambiguous or truncated response fails closed with an owner action and no further mutation. Rerunning onboarding is safe: an enforced branch is only read, and a ruleset from an earlier run is recognised rather than duplicated. After the Project and bootstrap Issue are in place, and before the config is written, onboarding creates the `release-blocker` label if absent; an existing label is never changed, and a differently cased label stops onboarding until it is renamed. Repositories enrolled before this check existed are **not** re-verified retroactively, and repositories enrolled before the `release-blocker` label was created by onboarding must have that label created manually (`gh label create release-blocker --repo OWNER/REPO`); a rerun does not create it. When onboarding is rerun for an already enrolled repository, it performs a read-only check and prints a warning to stderr if the required check is no longer enforced; it never prompts or adds protection there, and the resume itself is unchanged. The controller does not re-check branch protection continuously.

Repositories that cannot use branch protection or rulesets (for example private repositories on a GitHub plan that does not offer them) cannot be onboarded until the plan allows requiring the check.

AutoController clones the repository into its own managed checkout, provisions a dedicated GitHub Project, imports existing open Issues authored by the repository owner, members or collaborators (excluding pull requests and Renovate issues), creates a mandatory repository bootstrap issue, writes the local config and enables the background service. The bootstrap agent adapts the versioned [Golden Standard](standards/GOLDEN_STANDARD.md) to actual repository requirements. Routine work is blocked until its exact PR passes the required CI and the exact merged commit passes push CI. The installer does not run a paid smoke prompt; model/provider and real delegation are verified by the first actual work.

Engram installs on first service start; its stable release is checked at each VM boot. Memory is mandatory; if it becomes unusable, development stops and the recovery mechanism preserves checkpoints. No independent backup job is installed. The updater stages a transient generation of the database to test migrations before activating the new binary; it is not a retained backup.

After setup, open the displayed GitHub Project to create or add **real repository Issues**, not draft Project cards. No manual Ready transition is required. Install the [Renovate GitHub App](https://github.com/apps/renovate) for the repository after the bootstrap has prepared its configuration. App authorization must be done by the owner. The controller never adds Issues to the Project automatically after onboarding; a maintainer admits each Issue by adding it to the Project (by design, not a missing feature). The only exception is agent follow-ups for an authorized task, which the orchestrator adds and verifies in the same repository's Project; see [.agents/SECURITY.md](.agents/SECURITY.md).

## Daily use

```sh
autocontroller status
autocontroller logs
autocontroller doctor
autocontroller memory                     # Engram health check
autocontroller memory inspect OWNER/REPO [--query TEXT] [--shared]
autocontroller add                        # enroll another repository
autocontroller remove <repo> [--force] [--delete-local-data] [--drain-timeout S]
autocontroller update [--tag vX.Y.Z] [--yes] [--health-seconds N] [--drain-timeout S]
autocontroller rollback [--yes] [--health-seconds N] [--drain-timeout S] [--recover]
autocontroller uninstall [--purge] [--drain-timeout S]
autocontroller stop
autocontroller start
```

If `~/.local/bin` is not on your interactive PATH, use `~/.local/bin/autocontroller`. Each repository has a separate Project, checkout, checkpoint, retry state and local memory. Adding a repository restarts the service gracefully to load configuration. The software is installed under `~/scripts/autocontroller`; `config.json`, `state/` and logs are private runtime data and must never be committed to the source repository.

`status` shows the installed version, service state, the kept previous release, each project's cycle phase, drain and memory-failure markers, and the last update result. `doctor` verifies the installed program files against `MANIFEST.sha256` (release installs), the unit and CLI links, and leftover interrupted operations. It reports problems and exits nonzero; it does not repair anything.

### Managed update, rollback and removal

- `update` takes the latest stable release from `update_repository` (or `--tag vX.Y.Z`). It asks for confirmation unless `--yes` is given. It refuses downgrades. Before anything is stopped, it downloads the archive and `SHA256SUMS`, and checks each against the digest GitHub reports for the asset and against the archive's `MANIFEST.sha256`.
- Then it drains the workers (they park at a safe point; the drain timeout is 3600 seconds by default; if they do not park in time, the service is left running and nothing is replaced), stops the service, and swaps in the new program files. The config, `state/` and checkouts are not touched.
- The service must pass `--check`, stay active for `--health-seconds` (30 by default), and its own controller process must publish startup readiness (`state/ready.json`, written only after Engram and every enabled project's worker have initialized, bound to that process's PID and start time). Readiness must appear within `max(--health-seconds, 180s)`, measured from the first service-state read after `--check` (not from the service start), otherwise the update fails with a readiness reason. Idle and CI-waiting workers count as ready without completing a task. This is startup readiness, not proof of continuous task progress. If any check fails, the controller stops the new code, restores the previous release, and starts it again. The update exits with an error that names the failed check. Once readiness has been seen, `state/ready.json` must stay present for the rest of the health window: a withdrawn marker fails the check and triggers the automatic restore, and if the restore is unhealthy too, its reason is recorded as `restore_reason` in `updates/history.json`.
- Compatibility: a `rollback` or `rollback --recover` to a release that predates the readiness marker cannot pass the readiness check. It times out, the current release is restored, and the reason is named; reinstall that release instead. An update started from a pre-readiness install is verified by that install's older lifecycle, which does not require readiness.
- A successful update keeps exactly one previous release in `rollback/previous/`. `rollback` swaps back to it under the same drain and health checks, and that swap can itself be rolled back.
- `remove <repo>` deletes one project's entry from `config.json` and restarts the service (or disables it when no project remains). It refuses while that project has an unfinished cycle unless `--force` is given. The checkout, GitHub state and memory are kept. `--delete-local-data` also deletes the checkout, but only when it is a clean, fully pushed managed clone directly under `~/repositories`: every local branch must have an upstream, no local branch may hold commits that no remote has, and the checkout must have no linked worktrees. The same checks run again after the service drains, so a cycle or unpushed commit that appears during the drain refuses the removal and the service is restarted. Memory is never deleted by `remove`.
- `uninstall` stops the service, removes the unit and CLI links, and removes the program files. It keeps `config.json`, `state/` and the checkouts. `--purge` also deletes `config.json` and `state/`, and asks you to type `purge`. Checkouts under `~/repositories` are never deleted.

The controller never updates itself. Its own lifecycle commands refuse to run inside an agent session (any `AUTONOMY_*` variable, `AUTOCONTROLLER_LEARNING_INSTRUCTIONS`, or `OPENCODE_SESSION_ID` set). Run `update`, `rollback`, `remove` and `uninstall` from a normal terminal, not from inside an OpenCode session. This refusal is a logical guard for the controller's own sessions, not a sandbox: it does not stop an agent that can run arbitrary shell commands as your user.

- `--drain-timeout SECONDS` (update, rollback, remove, uninstall) sets how long to wait for workers to park before giving up. Default 3600.
- `rollback --recover` resolves an interrupted rollback. A leftover `rollback/swap` blocks `update` and `rollback`, and `doctor` fails until it is resolved. Recovery restores the release that the rollback replaced and checks it against `MANIFEST.sha256`; if that check fails, the service stays stopped and the swap is kept. If the rollback had already replaced the old store, recovery finishes the commit; a leftover `rollback/previous.old` with no swap is deleted by the same command, and `doctor` warns about it until then.
- A leftover `rollback/incoming` (an interrupted update) blocks further updates and is reported by `doctor`. It is not restored by any command yet; inspect it before retrying.
- A stale drain request (`state/drain.request` with no update holding `lifecycle.lock`) is ignored by the controller and reported by `doctor` as a failure. Confirm no update is running, then remove the file with the `rm` command `doctor` prints.

`--install-only` applies to source installs only: it copies the program files from a source checkout or extracted source package without changing configuration or starting work. Stop the controller, run `bash install.sh --install-only`, then start it again. Release archives are updated with `autocontroller update`, not with `--install-only`. Existing in-flight projects are not automatically re-bootstrapped.

## Operating model

- One active task per repository; unrelated repositories can work concurrently.
- Existing work/recovery checkpoints are reconciled before new work. New projects finish the mandatory bootstrap first. After that, Renovate PRs have priority (only PRs from the verified `renovate[bot]` GitHub App identity whose branch lives in the same repository; branch names or fork PRs never qualify), then the native OMO orchestrator chooses the next actionable Issue from the dedicated Project. It is not an issue-number sorter and does not require a human-managed Ready queue.
- Empty backlogs produce no AI calls. An unchanged non-actionable backlog is polled with deterministic state and a low-frequency safety recheck. CI waits consume no AI tokens. Rate limits and task/infrastructure retries persist across restarts.
- Native OMO roles handle analysis, fixer implementation, and independent oracle review. The agent must leave unresolved work as Draft. The controller verifies actual GitHub required checks, an exact ready head SHA, and successful push CI on the merged commit. Before the exact head SHA is marked ready, it also verifies that a completed native OMO `oracle` session reviewed that head: its OpenCode snapshot tree must equal the git tree of the exact PR head, and it must be fresh (the review is of the current tree) and independent (a subagent session of the task). Missing or stale evidence returns the task to the agent, and repeated absence is reported as a blocker with an hourly retry. The review outcome is an explicit contract: the independent oracle itself ends its final message with exactly one line, `ORACLE_REVIEW_OUTCOME: approve tree=<T>` or `ORACLE_REVIEW_OUTCOME: changes tree=<T>`, where `<T>` is the git tree of the reviewed checkout. The controller reads that line only from the oracle's own final message in OpenCode, never from the orchestrator or the root session. `changes` sends the task back to `fixer`; a missing, duplicate, malformed, wrong-tree, non-`stop` or not-the-last-line result is treated as missing. The newest oracle session covering the head tree decides, whatever its status, so an older approve never outranks a newer failed, running, or continued session. The controller verifies the outcome line, not the depth or content of the review. The PR description is bound only after a negative review: an approve of the same tree is refused until the description (hashed) changes. The final review must be a fresh oracle session on the final head tree; continued sessions that saw other trees do not count. A red-main repair, including one for a Renovate task, returns to the agent on its exact repair PR on draft, failed-CI, new-head, divergence, missing or negative review bounces; the original merged PR is never retried. Only oracle sessions that are children of the guarded task root are detected. Maintenance tasks share the task number `#0`, so an earlier review of an identical tree counts. A same-user shell can forge OpenCode sessions or controller state, so this is not a security boundary against the owner's account. Outages keep the task waiting with backoff, never merging on missing evidence. It does not bypass branch protection.
- Adaptive slicing (prompt-directed): the orchestrator maps acceptance criteria to bounded slices; simple tasks stay a single `fixer` assignment. For complex tasks, each slice is implemented by a fresh `fixer` session and checked by a separate fresh read-only `fixer` completeness verification against the actual diff, with gaps returned to the implementer; the final independent `oracle` review and full verification follow. The controller does not observe or enforce slices or verifiers; its enforced gates remain the oracle outcome evidence, draft state, exact-SHA required CI and merge/main verification.
- Autonomous decisions: the orchestrator owns reasonable technical and product decisions within the authorized requirements and existing contracts, consults `oracle` when needed, and records material decisions in the PR or Issue; it never waits for human clarification or owner comments. Failures fall into three classes: actionable implementation/review/CI failures (fixer/oracle, existing retry loop); transient service or quota failures (existing bounded backoff, unchanged); and objective external prerequisites, which the agent reports as a final `AUTOCONTROLLER_BLOCKED: <reason>` line. Such a task is parked only when the checkout is neutral on the base branch, no wrapper session is pending, and it is not an unresolved red-main repair or the bootstrap task; otherwise its checkpoint is kept and nothing runs. A parked task makes no AI calls while a GitHub-only snapshot (base head, related PR state, Issue content and blockers; comments excluded) is unchanged, and independent eligible work may run. A changed snapshot wakes the task: a woken Issue becomes eligible again for OMO selection and resumes its parked checkpoint (same PR) when selected, while Renovate and maintenance tasks resume directly (maintenance only when its release tag still matches). A daily safety recheck covers prerequisites GitHub cannot show. The marker only reduces paid retries and never advances CI, review or merge. The controller takes the LAST `AUTOCONTROLLER_BLOCKED:` line in the agent log tail (not only the final message, since the wrapper prints settlement lines after it), so echoed text containing that marker can also park a task; any base-branch merge wakes every blocked task for one re-evaluation. Feature-release approval is unchanged.
- Release automation uses native tag-triggered workflows. Feature releases require the configured GitHub account's explicit approval of the version and exact commit; technical maintenance follows the configured cadence. A missing blocker label (`release.blocker_label`, default `release-blocker`) blocks release; onboarding creates only the default label, so repositories enrolled before it did must create that label manually. New onboarding defaults to 14 days and at least three merged Renovate PRs, with no fixed product-specific required asset names until configured. Product-specific publication behavior must be reviewed during bootstrap.
- Engram memory is scoped by repo with filtered shared knowledge. Learning is opportunistic in existing sessions; no separate reflection/curator runs, embedding models or per-PR evaluation. Its evidence is agent-provided; deterministic policy checks structure, limits, identity and independent task reuse, not the causal correctness of evidence. The adapter uses logical scopes, not an OS security boundary.

## Security boundary

Use a dedicated VM/account and trusted repositories. Agents execute application code and shell commands under the controller user's privileges. A malicious issue, repo, dependency, prompt, agent or tool may attempt to access that user's files, GitHub credentials and other checkouts. Scope enforcement in the memory adapter is not a sandbox. Do not grant passwordless unrestricted sudo or expose production credentials to agents. Onboarding requires a normal user with temporary sudo for package installation and lingering. GitHub CLI's OAuth credentials are persistent; use an appropriately restricted account and review organization policies. External SSO, required reviews by other users, GitHub Actions policies and branch/ruleset restrictions may legitimately require an owner action. AutoController must stop or wait, never weaken protections to proceed. Onboarding verifies the default branch's required `required` check as described above; it adds a ruleset only with separate admin consent and never removes or weakens existing rules. The ruleset path has been exercised only against the offline fake GitHub. It has not been run against live GitHub, and that remains part of sandbox acceptance (see [docs/VALIDATION.md](docs/VALIDATION.md)).

Public repositories: membership in the configured GitHub Project (with a nonterminal status) is what authorizes an Issue; the controller never adds Issues to the Project by itself after onboarding. Agent follow-up Issues for an authorized task are added to that same Project by the orchestrator and verified (see [.agents/SECURITY.md](.agents/SECURITY.md)). Issue, PR and comment text is treated as untrusted data and cannot expand permissions or task scope. PRs from forks are never treated as Renovate, linked, repair or release PRs. A closing PR merged before its Issue's latest reopen is treated as historical, so a reopened Issue gets a fresh attempt; ambiguous chronology fails closed for manual reconciliation. Reopening is a lifecycle signal only; Project membership still authorizes work.

## Configuration reference

`config.json` lives in the installed controller directory and is written by onboarding; `config.example.json` in this repository is the template and lists every global key with its default. Edit the file only for the keys below. The controller validates the keys it checks at startup (for example `update_repository`, project identifiers, release settings) and refuses invalid values. Durations are seconds.

**Global keys** (`config.example.json`; the default is used when a key is absent):

| Key | Default | Meaning |
| --- | --- | --- |
| `agent` | `orchestrator` | OpenCode agent name used for work sessions. |
| `poll_seconds` | `300` | Idle interval between checks when there is nothing to do. |
| `post_cycle_seconds` | `15` | Delay before the next cycle after a normal cycle. |
| `ci_poll_seconds` | `90` | Delay between CI status checks while waiting on CI or a merge. Minimum 30 is enforced. |
| `log_keep_days` | `30` | Per-project cycle logs older than this are deleted. |
| `log_keep_count` | `200` | Maximum number of per-project cycle logs kept (the newest is always kept). |
| `log_max_bytes` | `2147483648` | Total size cap (2 GiB) for per-project cycle logs. |
| `cycle_timeout_seconds` | `14400` | Time limit for one agent session. On expiry the process group gets SIGTERM, then SIGKILL after 30 seconds. |
| `selection_timeout_seconds` | `900` | Time limit for the backlog selection session. |
| `drain_timeout_seconds` | `600` | After an agent session exits, how long the worker waits for remaining processes in its process group before sending SIGTERM, then SIGKILL. Unrelated to the `--drain-timeout` CLI option (default 3600) of `update`, `rollback`, `remove` and `uninstall`. |
| `retry_max_seconds` | `14400` | Upper bound on the backoff between retries after a failure. |
| `update_repository` | `bigtcze/autocontroller` | Release source for `autocontroller update` (`OWNER/REPOSITORY` only; never a URL). |
| `projects` | `[]` | List of per-repository objects (below). Must contain at least one enabled project to run. |

**Per-project keys** (`projects[]`). Onboarding writes every key except `conflicting_services`, `legacy_pending_markers` and `release.notes_path`; the default column shows what applies when a key is absent.

| Key | Default | Meaning |
| --- | --- | --- |
| `name` | required | Simple identifier (letters, digits, `_`, `-`); unique per configuration. |
| `enabled` | `true` | Disabled projects are ignored entirely. |
| `repo` | required | GitHub repository, `OWNER/REPOSITORY`. |
| `directory` | required | Local checkout path. |
| `base_branch` | `main` | Branch the controller merges into. |
| `project_owner` | required | Owner of the dedicated GitHub Project. |
| `project_number` | required | Number of the dedicated GitHub Project. |
| `required_check` | `required` | Status check that must pass before a PR merges. |
| `required_workflow` | `required.yml` | Workflow whose run on the merged `main` commit must pass before a task completes (and before a release). |
| `merge_method` | `squash` | `squash`, `merge` or `rebase`; any other value stops the merge. |
| `bootstrap_issue` | `0` (absent or `0` means no bootstrap gate); onboarding always writes it | Issue that establishes the repository contract; the controller runs it first until its completion is verified. |
| `standard_version` | written by onboarding | Golden Standard version the bootstrap targets. |
| `conflicting_services` | `[]` (optional) | systemd user units that must not be active while this project runs. |
| `legacy_pending_markers` | `[]` (optional) | Paths of legacy checkpoints; work is deferred while any exists. |
| `release` | disabled if absent | Release settings, below. Onboarding writes `enabled: true`. |

**Release keys** (`projects[].release`):

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `false` (if absent) | Enables the release workflow for this project. Onboarding writes `true`. |
| `approver` | required when enabled | GitHub login that must approve a feature release. |
| `workflow` | `release.yml` | Tag-triggered release workflow file. |
| `strategy` | `tag_workflow` | The only supported value. |
| `maintenance_days` | `14` | Days since the last release after which a technical release may be due (1–1000). |
| `maintenance_min_renovate_prs` | `3` | Merged Renovate PRs needed for a technical release (1–1000). |
| `required_assets` | `[]` | Asset names the published release must contain; `{tag}` is replaced by the tag. |
| `blocker_label` | `release-blocker` | Label whose open Issues block a release. Must be `release-blocker` for this repository's own release. |
| `notes_path` | unset | Repository-relative release notes file at the candidate commit; `{tag}` is replaced. No leading `/` or `..`. |

**Internal runtime fields** are written by the installer or the controller. Do not set them by hand:

- `state_dir` and `wrapper` are fixed to the install root. The controller refuses any other value.
- `opencode` is written by onboarding from the detected OpenCode binary. It defaults to `~/.opencode/bin/opencode`.
- `_memory_runtime` (keys starting with `_`) exists only in memory while the controller runs and is never stored.

## Development and acceptance

Contributor and agent rules live in [AGENTS.md](AGENTS.md) and `.agents/`. A source checkout is never the running controller: do not run the installer, onboarding or service commands from it on a host with a production installation.

```sh
mise run ci                   # syntax checks + Ruff lint + full offline regression suite
mise run lint                 # Ruff only (version pinned in mise.toml; config in ruff.toml)
bash scripts/check-syntax.sh  # syntax checks without mise (no Ruff lint: needs mise or a pinned ruff)
bash scripts/offline-tests.sh # offline test suite without mise (needs python3 >= 3.11, bash, git)
```

The tests use a simulated GitHub/OpenCode/Engram backend, an isolated temporary `HOME`, no tokens and blocking shims for `gh`, `opencode`, `systemctl`, `loginctl`, `sudo`, `curl` and `engram`; they spend no AI tokens and never write to GitHub. Onboarding is tested against simulated `gh`/OpenCode/systemctl stand-ins; see [docs/ONBOARDING_TESTING.md](docs/ONBOARDING_TESTING.md) for the simulation contract, the fault-injection matrix and the designed (unimplemented) sandbox live-test path. End-to-end acceptance tests (`tests/test_e2e_controller.py`, 46 tests, about a minute; plus `tests/test_e2e_real_wrapper.py` and `tests/test_e2e_memory_cli.py`) drive the real controller against stateful GitHub and OMO agent doubles, offline and hermetic, through the real safe wrapper and the real `memory.cli()`; Engram is a stand-in unless `E2E_ENGRAM_BINARY` names a verified upstream copy; see [docs/E2E_TESTING.md](docs/E2E_TESTING.md) for the scenario mapping, what is simulated and what is verified (nothing is verified against live services yet). `scripts/live-smoke.py` is an opt-in live smoke for one disposable sandbox repository: its body is implemented and exercised offline through fake `gh`/`git`/`opencode` shims, but it has never been executed against a real service, is never run by CI, and spends tokens only when run by the owner with explicit flags. The `required` GitHub check runs them on clean Debian 12/13 and Ubuntu 24.04/26.04 containers (OS/Python compatibility, not a systemd VM test). A separate scheduled/manual VM suite (`vmtest/`, see [docs/VM_TESTING.md](docs/VM_TESTING.md)) boots disposable pinned cloud images in QEMU to exercise real systemd, lingering and reboot; it runs on a disposable VM only, never on a production host. See [validation and limitations](docs/VALIDATION.md) for what still requires live VM/GitHub acceptance before a public release.

## License

MIT — see [LICENSE](LICENSE). Third-party material and notices: see [THIRD_PARTY.md](THIRD_PARTY.md).
