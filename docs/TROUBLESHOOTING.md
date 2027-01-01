# Troubleshooting

Find the symptom below, then follow the fix. For the commands mentioned, see [USAGE.md](USAGE.md). For managed update and recovery steps, see [OPERATIONS.md](OPERATIONS.md).

## First checks

```sh
autocontroller status
autocontroller doctor
autocontroller logs
```

`doctor` reports problems and exits nonzero. It does not repair anything.

## `autocontroller` is not found

The CLI link is `~/.local/bin/autocontroller`. If `~/.local/bin` is not on your interactive `PATH`, run `~/.local/bin/autocontroller` with the full path, or add the directory to `PATH`.

## Installer refuses to run

- **`Run as your normal OpenCode user, not root.`**: run `install.sh` as your normal, sudo-capable user.
- **`Stop the existing AutoController before upgrading`**: the service is active. Stop it with `autocontroller stop`, then run `bash install.sh --install-only` (source installs) or the installer again.
- **`Managed OpenCode launcher is missing or not executable`**: the install is incomplete. Rerun `bash install.sh` from the release or source package. See [INSTALLATION.md](INSTALLATION.md).

## Onboarding stops

These messages come from onboarding. Each one fails closed, so fix the cause and rerun onboarding. A rerun is safe.

| Message (abridged) | Cause and fix |
| --- | --- |
| `The managed OpenCode runtime is not running or not reachable.` | The `autocontroller-runtime.service` unit is not running. Start it with `systemctl --user start autocontroller-runtime.service`, then rerun onboarding. The message names the same unit and the runtime config path, `state/runtime/config/opencode.json`. |
| `Agent roles plugin (oh-my-opencode-slim) is missing, inactive or not the exact install tree` | The Oh My OpenCode Slim tree under `runtime/` is missing, altered or not the one `runtime.lock.json` pins, or the server did not load it. Nothing is run, so no paid model request is made. Reinstall the pinned runtime: `python3 managed_runtime.py runtime fetch --out DIR` then `runtime install --archives DIR`, then restart `autocontroller-runtime.service`. |
| `operator settings refused: …` | `state/runtime/omo-settings.json` has a key or value outside the allow-list, or is unreadable (see [RUNTIME.md](RUNTIME.md), "Agent roles"). The runtime does not start. In the AI Agents page the section shows the reason; **Reset settings file** removes the file, then save the settings again and apply. Or fix the named key by hand, then restart the runtime. |
| `managed runtime directory refused: …` or `managed OMO config directory refused: …` | A directory the controller writes or cleans under `state/runtime` is a symbolic link or not a directory: `config`, `home`, `home/.config/opencode` or an `oh-my-opencode-slim` folder in either config directory. The runtime does not start and nothing is removed. v2.0.1 accepted a linked `config` or `home`, so this can appear after an upgrade. Replace the path the message names with a real directory holding the same files, then restart `autocontroller-runtime.service`. `data`, `state`, `cache` and the runtime state directory itself may still be links. |
| `The managed OpenCode runtime must report the pinned version …` | The running server is not the pinned OpenCode from `runtime.lock.json`. Restart the runtime unit; if it persists, rerun `install.sh`. |
| `OpenCode agent roles do not match the controller roles: …` | The live agent roles differ from the controller's role settings. Check `autocontroller roles list`, then restart `autocontroller-runtime.service`. Onboarding makes no model request, so a passing check does not prove the provider works. |
| `Unset temporary GH_TOKEN/GITHUB_TOKEN` | Unset `GH_TOKEN` and `GITHUB_TOKEN`. The background service needs the persistent `gh` login. |
| `Checkout origin does not match repository` | The existing checkout's `origin` is a different repository. Use the right URL or fix the checkout. |
| `Existing checkout has local work; refusing to overwrite it` | Commit, stash or clean up local changes in the checkout. Onboarding does not discard work. |
| `Project list truncated; refusing possible duplicate` | GitHub returned a partial list. Rerun onboarding. |
| `Ambiguous or closed onboarding Project; resolve in GitHub` | More than one matching Project exists, or the matching one is closed. Resolve it in GitHub. |
| `Project is already assigned to another repository` | The Project belongs to a different repository. Use another Project. |
| `Existing Project contains issues from another repository` | The Project is contaminated. Use a dedicated Project. |
| `Multiple or closed bootstrap issues found` | More than one bootstrap Issue, or a closed one for the current standard. Resolve them in GitHub before rerunning. |
| `… is not a Golden Standard version` | `.agents/STANDARD_VERSION` on the default branch is not a whole number. Correct it, then rerun. |
| `The repository follows Golden Standard v…, newer than the installed …` | Update AutoController first, so the bootstrap does not lower the repository's standard. |
| `Repository already configured but disabled` | Onboarding will not change a disabled repository's state. Enable it or remove it deliberately. |
| `Default branch '…' does not enforce status check …` | The default branch does not require the `required` check. A repository admin must add the protection, or consent to the ruleset path. See [INSTALLATION.md](INSTALLATION.md). |
| `Ruleset 'AutoController required check' exists but does not enforce …` | Onboarding will not modify an existing ruleset. Re-enable it with the required check and no bypass for this account. |
| `Adding ruleset … did not complete` | The response was lost or ambiguous. If the ruleset now exists in GitHub, rerun onboarding. Otherwise check GitHub. |
| `GitHub refused to add ruleset …` | GitHub rejected the request. The message names the detail. Resolve it in GitHub, then rerun. |
| `Label 'release-blocker' is needed but a differently cased label exists` | Rename the existing label to `release-blocker`, then rerun. |

The controller creates the configured `release.blocker_label` when it is missing, before it opens a repair Issue, so an enrolled repository needs no manual step. If the label cannot be listed or created, that repair waits and is retried on a later cycle. Release holds do not depend on this label.

Repositories that cannot use branch protection or rulesets cannot be onboarded until their plan allows requiring the check.

## Lifecycle command refused

`update`, `rollback`, `remove`, `uninstall` and the ruleset consent step refuse to run inside an agent session. The variables that trigger the refusal are listed in [SECURITY.md](SECURITY.md#what-the-controller-guards-logical-guards). Run the command from a normal terminal. The refusal is a logical guard, not a sandbox. See [SECURITY.md](SECURITY.md).

## Service does not start or stops after a change

- After a config change, restart the service ([USAGE.md](USAGE.md#configuration-changes)).
- A config that has no enabled project is refused by validation for a running controller.
- Check `autocontroller logs` for the validation message.

## Update or rollback fails

- **Failed health check.** The command names the failed check and restores the previous release. Read the reason in its output and in `updates/history.json`.
- **Readiness timeout.** The controller did not publish `state/ready.json` in time. A rollback to a pre-readiness release always times out; reinstall that release instead. See [OPERATIONS.md](OPERATIONS.md#health-checks).
- **Drain timeout.** Workers did not park in time, so nothing was replaced. This applies to `rollback`, `remove` and `uninstall` (and `update --recover`). Wait for the cycle to finish, or retry with a longer `--drain-timeout`. Plain `update` and `apply` do not drain and cannot hit this.
- **`--check failed`.** The new program's `--check` (config, paths and GitHub Project permissions) refused. The restore runs automatically; read the output for the reason.
- **`PROGRAM.json is not schema 1 ...`**, or `--install-root` or `--retire-legacy-sessions` is not accepted. The installed v1.x command cannot install V2. Start the update from the extracted V2 release ([MIGRATION.md](MIGRATION.md#the-update-command)).
- **`Engram vX is active but vY pins Engram vZ`.** The active Engram is newer than the one that release pins. Nothing was stopped. Update to a release that pins at least the active version.
- **`web venv build failed`.** Nothing was changed. On Debian and Ubuntu, install `python3-venv` and run the update again.
- **Digest or downgrade refusal.** The archive or checksum did not match, or the requested tag is older than the installed one. Check the release and do not force it.

## `doctor` reports a leftover operation

- Leftover v1.0.0 `rollback/swap`: run the installed release's `autocontroller rollback --recover` ([details](OPERATIONS.md#interrupted-operations-and---recover)).
- Leftover `rollback/previous.old`: run `autocontroller rollback --recover` to delete it ([details](OPERATIONS.md#interrupted-operations-and---recover)).
- `transition: awaiting commit/recovery (...)` in `status`, or a leftover `rollback/incoming` or `updates/transition.json`: recover from the extracted release of the newer version, not the installed command ([details](OPERATIONS.md#recovering-an-interrupted-update)).
- Stale `state/drain.request` with no update running: remove the file with the `rm` command `doctor` prints ([details](OPERATIONS.md#interrupted-operations-and---recover)).

## State database and migration

State is in `state/controller.db`. The controller never rebuilds it from JSON once it exists, and it never falls back to JSON.

- **`project state: controller.db not activated yet`** (`status`) or **`controller.db not activated yet`** (`doctor` warning): the first upgrade from v1.0.0 has not finished activation. This is expected while a transition is pending or the new release has just started. See [OPERATIONS.md](OPERATIONS.md#cutover-from-v100-json-state).
- **`transition: awaiting commit/recovery (<reason>)`**: a version transition did not finish. The reason names the cause: `rollback/incoming exists`, `updates/transition.json exists (transition not committed)`, or `lifecycle.lock is held` (an update, rollback or remove is running; wait for it to finish). Run the extracted-release recovery (see [OPERATIONS.md](OPERATIONS.md#recovering-an-interrupted-update)) only when no lifecycle command is running. Until the transition clears, the controller stays in candidate mode: it starts no workers and creates no database.
- **`controller.db pending migration` (`status`, `doctor` warning)**: an upgraded install whose database is still at an older schema. It is not corrupt and not unreadable. Run `autocontroller start` to migrate it; a schema 1 upgrade also imports the roles, once. The web console shows the same state with a pending notice. See [MIGRATION.md](MIGRATION.md#what-is-converted).
- **`controller.db unreadable` or `controller.db cannot be opened read-only`**: `status` and `doctor` show this when the file exists but cannot be read. Read-only checks fail closed: paid AI admission is denied, `remove` refuses, and `update` and `rollback` refuse before anything is stopped (`controller.db unreadable ...; refusing before any stop`).
- **`controller.db quick_check failed`** or **`controller.db schema N is not in this release's readable set`** (`doctor` failure): the file is corrupt, or it was written by a newer release. Do not delete it, and do not copy an older database or JSON over it. Stop the service, keep a copy of `state/` for inspection, and contact the owner. Rollback to a JSON-only release is refused once the database exists.
- **Activation failure while running** (the controller exits 70 and publishes no readiness): read `autocontroller logs` for the `StorageError` or `ImportRefused` message, which names the legacy file that was malformed. Fix or remove that file only after confirming its contents with the owner, then restart.
- **Candidate `--check` or startup failure** (exit 2, `candidate storage check failed; no readiness published`): the dry-run import of the legacy state failed, so the v1.0.0 updater restores the previous release on its own health check. Read the logged reason; no state was written.
- **Backups:** stop the service before copying `state/`. No `.backup` command or backup job is installed.

## Memory during migration

- **`memory operational counters not recorded: state migration in progress`** (log line): memory is running before activation. Counters are skipped until the controller activates. This is not a failure.
- **`state migration in progress`** (refusal of `memory` learning commands): the grant is refused until `controller.db` exists and no transition is pending. Wait for `autocontroller status` to show the project state, then retry from a task. Memory does not create the failure marker for this refusal.

## Engram diagnostics

`autocontroller status`, `autocontroller doctor` and `autocontroller memory` print an `engram:` section. All three are read-only. They never run the functional probe and never start, repair or write to Engram; they make only a bounded socket connect and `GET /health`.

| `engram:` state | Meaning | Next step |
| --- | --- | --- |
| `healthy` | The controller runs Engram; its process, socket and HTTP health answer and the last functional probe passed. | None. |
| `starting`, `retrying` | Startup, or a bounded transient recovery, is in progress. | None. If `retrying` does not clear, run `autocontroller logs`. |
| `stopped` | The controller stopped cleanly. This counts only while the controller unit is `inactive` (or the recording controller is still shutting down). Engram is controller-managed and is not expected to run on its own. `doctor` does not fail for this. | `autocontroller start` when you want memory back. |
| `failed` | Startup or recovery failed, and the controller is not running. `doctor` fails. The `last failure` line shows when and why. | Read `autocontroller logs`, fix the named cause, then `autocontroller start`. Do not delete `state/memory`. |
| `unhealthy` | The controller runs, but the Engram process, socket, HTTP health or functional probe is bad, or the probe is stale. `doctor` fails. | Read `autocontroller logs`. If it stays unhealthy, `autocontroller stop` then `autocontroller start`. A foreign process that owns the socket must be stopped by its owner. Do not delete the store. |
| `unknown` | No readable health record, or the unit state could not be read. A clean-stop record from an earlier run while the unit is not `inactive` also reads as `unknown` (or as `failed` when the unit is `failed`). `doctor` fails closed when the controller is expected to run. | Run `autocontroller doctor` and `autocontroller logs`. |

- `evidence: historical` means the controller is not running, so the probe and failure lines describe an earlier run.
- `last failure` shows the current failure while the controller is `failed` or `retrying`. Otherwise it is shown as `historical`, and it does not make the current state a failure.
- `doctor` expects Engram to run unless the controller unit is cleanly `inactive`. An unknown unit state counts as expected.

## Memory is blocked

- The controller stops memory-dependent work when Engram is unhealthy. `autocontroller memory` prints the Engram section and then runs the functional check.
- A communication failure (no answer, a reset or timeout, or a 5xx HTTP status) gets a bounded verification before the controller gives up: three availability checks in total, 5 s apart, with a 10 s request timeout. Each check can itself take up to that timeout per Engram request, so total recovery can exceed 3 × 5 s. Stop is honoured between attempts. New work is paused while it runs and running tasks continue. When a check succeeds, the failure marker is cleared and no restart is needed.
- An ownership or integrity failure (an observation outside the project scope, a session identity mismatch, an unacknowledged write, an invalid response, or a 4xx refusal from Engram) fails closed at once with no retry, and the marker stays untagged. Check the logs for the named cause. Do not delete the store.
- If all three checks fail, the controller stops and exits as `MEMORY/CONTROLLER BLOCKED`, with checkpoints preserved. The log names the exception type and a sanitized cause (for example `TimeoutError: timed out`). Fix the Engram cause, then restart the controller (the unit's `Restart=on-failure` also applies). Do not delete the store.
- `autocontroller status` shows a memory-failure marker when one is set.
- If Engram reports that an existing process still owns the store, stop that process before a restart. Do not delete the store to get past the error.
- The updater's staged copy is not a backup. See [MEMORY.md](MEMORY.md).

## A commit or merge is refused for sign-off

- **`DCO sign-off:` with `Git committer identity is not configured`.** The checkout has no usable `user.name` and `user.email`, so the controller stops the run before the agent commits, or stops a squash or merge before merging. Onboarding sets both when it creates the checkout; if they were removed, set them again in that checkout (`git -C <checkout> config user.name ...` and `user.email ...`). The running controller does not change them. See [DCO sign-off](ARCHITECTURE.md#dco-sign-off).
- **`DCO sign-off: cannot write the commit hook`.** The checkout's hooks directory is not writable, so the run stops before the agent starts. Fix the permissions on that directory. See [DCO sign-off](ARCHITECTURE.md#dco-sign-off).
- **`dco-hook-skipped` notice.** The checkout has a `prepare-commit-msg` hook that is not AutoController's, or `core.hooksPath` is set. The controller leaves it alone. The agent still commits with `git commit -s`, and a `squash` or `merge` still adds the operator's sign-off (`rebase` adds none). To use the managed hook, remove the foreign hook or unset `core.hooksPath` yourself; the next run installs the managed hook.
- **Squash merge refused: `commit list may be truncated` or `commit list does not contain its head`.** A PR with 250 or more commits is refused because the commit listing may be incomplete, and a listing without the head is refused because it cannot be trusted. Nothing is merged. Reduce the PR's commit count, or merge it by hand after checking its sign-offs.

## A task waits or is recovering

- **Status says UNVERIFIED, RECOVERING or RECOVERY_FAILED.** Status shows `RUNNING` only when the runtime confirms the project's session is active. `UNVERIFIED` means a marker exists but the runtime does not confirm it (no live server, no answer, or the session is not listed): it is never shown as running. `RECOVERING` means recovery is under way; `RECOVERY_FAILED` means it has failed at least twice and shows the reason and the next retry. Read the reason. The controller and runtime `health` is shown on the web Overview (`unknown` or `unhealthy` is not healthy); the CLI `autocontroller status` does not print it.
- **Runtime restarted automatically.** The web Overview warns when the runtime restarted in the last 24 hours, with the time and restart count. This is separate from current health: the runtime may be healthy now. Its cause is not stated; check `autocontroller logs runtime`.
- **A project is stuck in one execution.** Run `autocontroller status <project>`. A `pending wrapper marker` with a `guard process: live` line means the wrapper guard process for that project is alive; The `state:` line is checked against the runtime's active sessions (see "Status says UNVERIFIED" above); the `guard process:` line is checked through `/proc` only. To stop it and resume the same task, run `autocontroller recover <project>`. The controller checks that the stop is verified before it resumes the task. If the outcome is `failed`, the checkpoint and marker are kept; read the message, fix the cause (for example, the `unsafe process group` or the stop is not verified), and submit again. Recovery never bypasses the shared AI availability check, a drain, CI, review or release gates; the outcome message says when one of them still blocks development. See [OPERATIONS.md](OPERATIONS.md#recovering-a-project-with-recover).
- **Agent reported an obstacle.** The task is not suspended. It keeps its checkpoint and retries automatically with backoff, continuing the same task. No manual unblocking is needed. See [ARCHITECTURE.md](ARCHITECTURE.md#agent-obstacles).
- **Task is deferred for an external dependency.** The agent reported a legitimate external dependency with the deferral line. The controller posts a system comment on the Issue or PR with the reason and resume time, and logs a `task-deferred:` notice. The deferred retry keeps blocking release until it is due; a deadline the agent could not give uses the periodic backoff time instead. What `autocontroller status <project>` shows depends on who owns the task:
  - After a clean hand-off (the normal case), the checkout is released and there is no checkpoint, so the deferral is not shown there: status shows the next selection or `IDLE`. Find the deferral in the system comment on the Issue or PR and in the controller log.
  - When the controller keeps ownership (a repair obligation, a live marker, or dirty or unpushed work), the settled run usually stays unreleased. Status shows `UNVERIFIED` (or `RUNNING` only when the runtime confirms the session is active) with `phase code (wrapper execution pending)`. A deferred retry is not recovery evidence, so the state is not `RECOVERING` because of it. The deferred retry still holds the task until it is due; `recover` is not needed. Only once no marker remains does status show `WAITING until <UTC time> (deferred: <reason>)`.

  The Issue or PR comment and the `task-deferred:` log notice are the reliable record in every case. No manual step is needed: when the wait passes, the controller resumes the standard `code` workflow on the same PR and branch. Do not finish or close the task by hand; if the dependency is still unresolved, the agent defers again. See [ARCHITECTURE.md](ARCHITECTURE.md#agent-obstacles).
- **Waiting on review evidence.** The controller needs a completed oracle review turn of the exact head tree with an `ORACLE_REVIEW_OUTCOME` line. A correction review resumes the task's oracle session by its sessionID as a new turn; a superseded turn's approval does not count (issue #367). Repeated missing evidence gets an hourly retry. See [ARCHITECTURE.md](ARCHITECTURE.md#review-protocol).
- **Merge blocked by repository protection.** When GitHub rejects the merge of an open PR on the unchanged ready head and reports it `blocked` (required review or rules), the controller logs one info notice and keeps the checkpoint. It does not back off or run an AI call. It polls at the CI cadence (`ci_poll_seconds`) and merges the same head once GitHub permits it. A new head sends the task back to `code` for a fresh review and CI. The controller does not evaluate the rules itself.
- **Renovate PR waits.** An untouched Renovate PR with pending or missing checks, or blocked by repository protection, waits without AI and without a checkpoint; the log shows `Renovate PR #N waits without AI`. Check the PR's checks and required reviews on GitHub. While the PR's CI is still running (the required check not yet passed, or another check still pending), backlog selection is held for at most 30 minutes (log: `Renovate PR CI pending; holding backlog selection briefly`), then backlog work proceeds (issue #340). Each successful Renovate delivery (the merged commit verified green) restarts that 30-minute window for the PRs still pending (issue #358). Only a delivery restarts that window; backlog selection ends it, and an expired window is also dropped on an empty-backlog or idle poll with no Renovate PR pending.
- **Waiting on CI.** CI waits consume no AI tokens. The required check must pass on the exact head SHA, and push CI must pass on the merged commit. If the required check stays pending for an hour (for example a stuck workflow), the controller runs one assessment: it logs `CI wait assessment` notices and records findings in the task checkpoint. A healthy wait is left alone and reassessed hourly. A stuck wait is remediated through the normal fixer/oracle flow. A `blocked` verdict logs `CI wait blocked` and retries in an hour; a neutral checkout is handed off so other work continues. A missing verdict is treated as no approval and reassessed in an hour, including one lost to a crash before the verdict was saved. While a blocked task waits for its retry, the CI poll waits too. This is a diagnostic interval, not a timeout: the PR is never failed for a slow check.
- **Empty backlog.** An empty or unchanged backlog produces no AI calls. Add real repository Issues to the dedicated Project. Draft Project cards are not work.
- **GitHub rate-limit cooldown.** The controller logs when a cooldown starts and ends, and resumes automatically. A `core`, `graphql` or `search` cooldown applies only to that resource; `secondary` applies to all controller-owned calls. `autocontroller status` shows the freshness of each resource observation, active cooldowns, and call counters for the current and previous UTC hour. CLI invocations are counted separately from observed HTTP responses and reported GraphQL costs. When a successful API operation has no usable response diagnostics, the controller reconciles quota through a separate `gh api rate_limit` probe at most once per minute; probe traffic is counted separately and is not included in per-fixture request-cost expectations. If interactive onboarding stops on a throttle, rerun it after the cooldown. If the release workflow stops on a throttle during publication, inspect the release before retrying: GitHub may have applied the write.

## AI work is paused by the availability check

Any finally failed AI execution (quota, authentication or another provider or model error) pauses new AI work in all projects until a neutral availability probe succeeds. Running sessions continue. Check `autocontroller logs` for the pause warning, which names the error type, and for `shared AI availability:` lines. The first probe is sent as soon as possible. Unsuccessful probes are retried after 1, 2, 4, 8 and then every 10 minutes, each in a new session, and a restart keeps the schedule. For an authentication error, fix the provider's credentials; the next probe then opens the gate.

The controller reconciles the probe's saved session, inbox and execution log before retrying. It clears only the matching failure reports after a verified success. Elapsed time, an ambiguous outcome, or a successful probe for a different route does not clear a report. A legacy or project report without a model can use the paid agent's model only when OpenCode resolves it unambiguously across enabled projects. An unresolved release-decision report instead clears through the effective release model: `release_decision_model` when set, otherwise the orchestrator role's model, otherwise the managed default model (a `provider/model#variant` default names that variant, as the release call runs it). If none is readable it stays blocked; release evidence that already names its model does not need this. A non-default variant (for example `high`) is probed under its own identity and clears only through a probe on that exact variant. A malformed variant value (non-string, empty or blank) is never probed or attributed. It fails closed: no probe, resolver or new paid attempt can clear it, because paid work stays blocked while it is recorded, so it does not age out. On the release-decision fallback path (no assistant row), a valid non-default session variant is attributed only when it equals the pinned variant of the managed default `#variant`; a differing or unpinned one is treated the same way (malformed, fail closed). Clearing a malformed marker needs operator action. No documented command clears it. Quota state now lives in `state/controller.db`; `ai-cooldown.json` is read only by the one-time import into a new `controller.db`.

A block for a model that the applied configuration and the outstanding work no longer need is retired automatically, so after a configuration change the pause lifts once the remaining model passes its probe. Retirement waits while the controller is draining or stopping, and waits until the change is applied (the live runtime serves the current roles and providers). A block stays while any of these is true: a role or the managed config still names the model; the paid agent, the release decision or an unreleased execution uses it; a session still in flight in that execution's tree uses it. A child that has finished, whether or not it recorded an outcome, does not hold the block, and neither does its failure. A child that is still running, has never run, has a pending message, or was `interrupted` (it can still be continued on its model) keeps it. An interrupted execution's block therefore stays until that execution is released. A retired block is not restored when the model becomes required again later: only a new failure of that model blocks it again, and replaying an old failure report does not. If the controller cannot read the configuration, OpenCode, or a session in that tree, it keeps every block and retries on a later pass. A `config.json` edited after the controller started keeps every block until a restart loads it. Do not edit `controller.db` to clear one.

A persistent isolation or route-check failure is logged as `shared AI availability: uncertain (<reason>)`. Common reasons:

- `Provider route differs from a project location`: Compare the project's provider or model-level endpoint, deployment ID and selected connection with the probe's. A matching catalog ID alone is not sufficient.
- `Model route identity cannot be verified` or `Integration connection identity cannot be verified`: OpenCode did not provide an unambiguous deployment or connection identity.
- `Provider route scope is unavailable`: A project still has pending evidence but is no longer enabled or configured. Re-enable it until its evidence clears. Cleared reports from disabled projects do not block later probes.
- `Selected probe model is unavailable`: OpenCode no longer lists the model whose failure was reported. A successful probe of another model does not clear that report, so new AI work stays paused in all projects. Keep the failed model configured until its report clears, or make it available again.
- `Probe plugin inventory does not match the allowlist` or `Cannot verify probe configuration source`: Check ambient OpenCode configuration for a plugin, MCP server or agent the probe cannot isolate.
- `Controller background-shell plugin is missing or not the exact install plugin`: The managed runtime did not load `opencode-plugin/background-shell` from the install root. Check that the directory is installed, then restart the runtime.
- `managed runtime refuses mcp entries ast_grep` (or `task`): a hand-edited managed config has an MCP server under a reserved name. Rename it in `mcp.servers` (for example to `ast-grep-local`) or remove it, then restart the runtime. See the "Upgrading from a hand-edited mcp.ast_grep entry" note in [RUNTIME.md](RUNTIME.md).

Do not edit private controller state or submit a manual paid probe. The one exception is the malformed-marker repair described above, which the owner performs while the controller is stopped. No live paid quota validation was performed.

Accepted limitation: when the OpenCode Console integration is connected, its workspace instructions can reach the probe through the allowlisted `opencode.provider.opencode` plugin. The probe still has no tools, denies all permissions and sends one model request (its step limit is 2, so OpenCode adds no prefill to that request), so those instructions cannot act, but they are not removed. The probe also reads the session's whole event log on every poll. OpenCode's log endpoint accepts an `after` sequence bound, but the probe persists no safe lower bound and narrowing the read is not a small, safe change, so it is not narrowed. If reading the whole log exceeds the 10-second per-poll budget, the poll raises, the controller records the probe as uncertain, and the gate stays blocked: this fails closed and does not clear the block. No documented command clears that block. When it persists, the owner checks `autocontroller logs` and `autocontroller status`. The block clears only after a later poll completes within budget and verifies the probe.

## Release is blocked

- An admitted, non-terminal Project item blocks a release before its tag is pushed. An open Issue with the `release-blocker` label that is not on the Project does not.
- A feature release waits for an approval on the coordinator Issue. The controller's own account must post a new comment with the exact text the request asks for, for the exact commit. Any change to `main` makes the request stale, and a new one is posted. The exact rules are in [USAGE.md](USAGE.md#releases) and [SECURITY.md](SECURITY.md#release-approval).
- An approval from any other account, or one that was edited, does not count.
- Main CI must be green on the candidate commit before publication.
- A missing `release-blocker` label is created by the controller when it opens a repair Issue. If the label cannot be listed or created, that repair waits and is retried. A differently cased look-alike label is never created or edited; rename it to `release-blocker`.
- A failed product-qualification run for a candidate is not re-dispatched. The controller opens one `release-blocker` repair Issue and waits for a new commit on `main`.
- **A pushed release tag's native release run failed.** The controller opens one `release-blocker` repair Issue titled "Release workflow failed for <tag>" that links the failed run. The failed tag stays where it is. Recover in this order:
  1. Merge the repair pull request, so `main` moves.
  2. Close the repair Issue and set its Project item to Done.
  3. The release then resumes at the next free patch tag (for example, v1.3.0 failed, so v1.3.1 is used), with a fresh approval for a feature release.

  If the owner re-runs the failed workflow instead and it succeeds, verification simply completes on the original tag, and no patch is needed. The coordinator stays in verify until the repair is settled, so unrelated `main` movement does not restart the release. If the failed tag's runs are unreadable, for example because their logs expired, the existing tag-collision refusal applies, and the owner must resolve the tag by hand.
- When a release is due, a release workflow that is missing, deleted, disabled or has no `push` trigger holds the release before any coordinator, approval request or tag. The controller opens one `release-blocker` repair Issue (titled "Release workflow needs repair"). A missing, `deleted` or incompatible workflow is fixed by a pull request that restores `.github/workflows/<release.workflow>`. A `disabled_*` workflow must be re-enabled by the owner in the repository's Actions settings, because a pull request cannot fix it. Then the owner closes the repair Issue and sets its Project item to Done; until both are done, the Issue keeps holding release. An existing coordinator resumes after the repair merges and main moves; otherwise the next due release starts normally. A notice that readiness is `unknown` is transient and never opens an Issue.
- **Prepare waits for release notes** (`release-notes:<n>` notice: "no merged PR is attributed"). The release notes come from merged PRs since the baseline. If `main` only has direct commits, or no PR has merged yet, there is nothing factual to publish, so the coordinator waits. Merge a PR (or land the change through one); the next pass continues.
- **Prepare waits after a release-notes call** (`release:0` backoff, "release notes call failed" or "release notes invalid"). The AI notes were refused: the call failed, or the reply had no introduction, a level-1 heading, a PR outside the release, an advisory no release PR mentions, or a link or image that was not among the supplied evidence (any other URL, including `www.` addresses, upper-case schemes, a URL in inline code, an image wrapped in a link, or a `][` sequence, is refused; so is a link with a title, a square bracket in its link text, or no punctuation or space after it; an HTML entity; a reference in any form GitHub links (`GH-N`, `owner/repo#N`, `owner/repo/pull/N`, `/issues/N`, including escaped or emphasised forms); a code fence; raw HTML or an angle bracket, even in inline code, except an `<https://...>` autolink (a placeholder is written in capitals, such as `VERSION`); and a `===` or `---` underline below a text line). A candidate tree that GitHub returns malformed or truncated also waits here. Nothing is tagged. Notes stored by an earlier version that no longer validate (for example, without the new introduction) are regenerated in prepare before the tag is pushed, and the existing approval is kept. The backoff expires and the next pass asks again; the retry reason is kept in the controller's retry state, and a persistent cause shows in the controller log.
- **Verify repairs the published body once.** An empty or placeholder release body is replaced with the notes. A meaningful body that does not reference every PR that the notes reference gets only the missing note lines appended, after its existing text. A meaningful body is never overwritten, and no release is created or deleted, and no tag is moved. Verify does not check PRs the notes do not mention.
- **Verify waits after a persistent mismatch** (`release-notes-mismatch:<tag>` notice, warning, daily): the body is still incomplete after the one repair. Edit the release on GitHub so it references the listed PRs (`#N` or `/pull/N`); the next pass then completes.
- **Verify waits to finish the coordinator** (`release-finalize:<n>` notice, daily): the tag is published, but the coordinator Issue is not closed as completed, or its Project item is not in a Done-like status (`done`, `completed` or `closed`). A Project without such a Status option keeps the coordinator in verify, and later releases wait, until one exists. Verify does not reopen the coordinator; it only closes it as completed and sets the Done status, then retries.
- **Legacy placeholder notes** (`release-notes-legacy:<tag>` notice): the coordinator state was written by an earlier version and has no meaningful notes. If the published body is meaningful, verify completes with an informational notice. If both are placeholders, verify makes no write and waits (warning). Inspect the release body on GitHub and the coordinator Issue. Clearing the coordinator state is an owner decision.

## Installed on an unsupported system

The installer checks the OS and systemd, but not the CPU architecture. AutoController is supported only on amd64 with Debian 12 or 13, or Ubuntu 24.04 or 26.04, and systemd. Other systems, including arm64, are unsupported and may not work.

## Run refused: project OpenCode plugins

The managed launcher refuses `run` when a directory from the working directory up to the outermost repository root has an OpenCode plugin: a `.opencode/plugin` or `plugins` entry, or a `plugin`/`plugins` key in `opencode.json(c)` or `.opencode/opencode.json(c)`. The message names each file. Remove those plugin files from the project; the managed config does not load plugins. See [RUNTIME.md](RUNTIME.md).

## Controller, runtime or Engram looks wrong in the web GUI

The web GUI's **Troubleshooting** page (`/troubleshooting`) shows the controller unit, the runtime, the web service, Engram, the pinned component versions, pending changes, per-project recovery state and the latest error-level logs. It reads `GET /api/v1/troubleshooting` and takes no action. Each section is independent: a stopped or failed service shows as unknown or unavailable, not as a server error. See [WEB.md](WEB.md#troubleshooting).

## Where to get more detail

- Full command reference: [USAGE.md](USAGE.md).
- Configuration keys: [CONFIGURATION.md](CONFIGURATION.md).
- Recovery and rollback mechanics: [OPERATIONS.md](OPERATIONS.md).
- Known limitations and what is not verified: [VALIDATION.md](VALIDATION.md).
