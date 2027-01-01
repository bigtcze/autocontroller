# Usage

Command reference for the `autocontroller` CLI. Run these from a normal terminal. Lifecycle commands refuse to run inside an agent session (see [SECURITY.md](SECURITY.md)). If `autocontroller` is not on your interactive `PATH`, use `~/.local/bin/autocontroller`.

## Commands

| Command | What it does |
| --- | --- |
| `autocontroller add [URL]` | Enrolls another repository (the URL is optional; without it you are prompted). Restarts the service gracefully to load configuration. |
| `autocontroller status` | Shows the installed version, service state, the kept previous release, each project's cycle phase, drain and memory-failure markers, an `engram:` health summary (state, cause, last functional probe, last failure), and the last update result. Read-only. |
| `autocontroller status <project>` | Read-only diagnostics for one configured project (by name or `OWNER/REPO`): its state, owned task, pending execution marker and guard liveness, waits, and any recovery request and its latest outcome. The project's state is checked against the runtime's active sessions, read-only; the guard process is checked through `/proc`. |
| `autocontroller doctor <project>` | The same project report, listing each problem and exiting nonzero when there is any. |
| `autocontroller recover <project>` | Asks the running controller to stop the project's owned OpenCode execution and resume the same task with a fresh root. Asks for confirmation (`--yes` skips it). Refused for disabled projects and projects without unfinished work. See [OPERATIONS.md](OPERATIONS.md#recovering-a-project-with-recover). |
| `autocontroller doctor` | Verifies the installed program files against `MANIFEST.sha256` (release installs), the unit and CLI links, and leftover interrupted operations. It prints the `engram:` section and fails when Engram is not healthy while the controller is expected to run; an intentional, clean stop is not a failure. It also runs the OpenCode runtime check and the controller's `--check`. It reports problems and exits nonzero. It does not repair anything. |
| `autocontroller logs` | Follows the service journal (`journalctl --user -u autocontroller.service -n 50 -f`). |
| `autocontroller memory` | Prints the read-only `engram:` diagnostics, then runs the Engram functional check (`memory.py --health`) and keeps its exit status. See [TROUBLESHOOTING.md](TROUBLESHOOTING.md#engram-diagnostics). |
| `autocontroller memory inspect OWNER/REPO [--query TEXT] [--shared]` | Read-only inspection of one repository's memory, optionally filtered by query, or of the shared scope. |
| `autocontroller start` / `stop` | Starts the managed runtime, then the controller. `stop` stops the controller, then the runtime. |
| `autocontroller roles list`, `roles set ROLE MODEL [--variant V]`, `roles clear ROLE` | Shows or changes an agent role's model and variant (`orchestrator`, `fixer`, `oracle`, `designer`, `explorer`). Then restart `autocontroller-runtime.service`. |
| `autocontroller apply [--yes]` | Makes pending role and config changes take effect now. A running controller (a process holding `state/controller.lock`, including while it starts or stops; undecidable lock state counts as running) is stopped at once, with no drain (a running session is interrupted, and the restarted controller resumes the same root session from its checkpoint), then started and verified; a stopped controller only has an active runtime restarted (config then applies at its next start). A runtime that is not running is not started by apply: run `autocontroller start`. A newly added MCP server reaches agents only after this restart (issue #359; see [SECURITY.md](SECURITY.md)). Writes `state/apply.json`. Asks for confirmation (`--yes` skips it). See [WEB.md](WEB.md#apply). |
| `autocontroller update [--tag vX.Y.Z] [--yes] [--health-seconds N]` | Updates to the latest stable release, or to `--tag`. The controller is stopped at once, with no drain (a running session is interrupted, and the restarted controller resumes the same root session from its checkpoint). See [OPERATIONS.md](OPERATIONS.md). From v1.1.x to V2, start the update from the extracted V2 release instead ([MIGRATION.md](MIGRATION.md#the-update-command)). |
| `autocontroller rollback [--yes] [--health-seconds N] [--drain-timeout S] [--recover] [--restore-state]` | Restores the previous release kept by the last successful update. `--restore-state` also puts that release's controller state back from its copy; local work and data since the update are lost. `--recover` resolves an interrupted rollback. |
| `autocontroller remove <repo> [--force] [--delete-local-data] [--drain-timeout S]` | Removes one repository from the configuration. |
| `autocontroller uninstall [--purge] [--drain-timeout S]` | Removes the installed program files and service links. |

## Options

| Option | Applies to | Meaning |
| --- | --- | --- |
| `--yes` | update, rollback, remove, uninstall | Skips the confirmation prompt. It does not bypass the purge confirmation. |
| `--tag vX.Y.Z` | update | Installs this release instead of the latest stable one. Downgrades are refused. |
| `--health-seconds N` | update, rollback | How long the service must stay active and ready after a change. Default 30. |
| `--drain-timeout S` | rollback, remove, uninstall, update --recover | How long to wait for workers to park at a safe point. Default 3600 seconds. Accepted but ignored by `update` and `apply`, which do not drain (#338). |
| `--force` | remove | Removes a repository even while it has an unfinished cycle. Its checkout, GitHub state and memory are kept. A session the wrapper still owns is interrupted before the runtime stops (#328); if that cannot be confirmed, nothing changes. See [OPERATIONS.md](OPERATIONS.md#force-and-the-owned-session-328). |
| `--delete-local-data` | remove | Also deletes the repository's checkout, under the safety rules in [OPERATIONS.md](OPERATIONS.md). |
| `--purge` | uninstall | Also deletes `config.json` and `state/`. You must type `purge` at the prompt. |
| `--recover` | rollback | Resolves an interrupted rollback. |
| `--restore-state` | rollback | Also puts the previous release's controller state back from its copy. Confirmation names what is lost; refused when that release kept no complete copy. Not for `--recover`. |
| `--yes` | add | Skips the intro confirmation. It needs a repository URL argument (the URL prompt cannot be answered non-interactively). It does not grant the ruleset. |
| `--add-ruleset` | add | Consents to adding the required-check ruleset when the default branch does not enforce it. Refused for other actions. |
| `--project-number N` | add | Uses this existing Project owned by the repository's owner instead of creating one. A closed Project is refused. Refused for other actions. |

## Daily checks

```sh
autocontroller status
autocontroller doctor
autocontroller logs
```

`doctor` exits nonzero when it finds a problem, so it can be used in a script. A healthy install reports no failures.

## Work flow and the Project

- Work is selected from the repository's dedicated GitHub Project. Add real repository Issues to that Project. Draft Project cards are not work.
- After onboarding the controller adds only Issues it created itself: release repair Issues and, when authorized, [Golden Standard upgrades](#golden-standard-upgrades). Membership in the Project, with a nonterminal status, is what authorizes an Issue.
- Scheduling asks GitHub to exclude Done-like items with a server-side `-status:` filter. That filter was checked against github.com for Done exclusion. Its retention of items with no Status follows GitHub's filter documentation and the offline fake; it is not verified live. If the host rejects the `query` argument, the controller falls back to reading every item with complete pagination and filters locally.
- Each repository has its own Project, checkout, checkpoint, retry state and local memory.
- **Human-input blocker comments (issue #150).** When the orchestrator finds an Issue it cannot resolve autonomously, the controller posts one comment on it that names the blocker and the input needed, and the other backlog work continues. To continue, either reply with a new comment as a user with write access, or edit the Issue to resolve the blocker. A reply from a user with `admin` or `write` permission, or a relevant Issue change, makes the Issue eligible again on the next poll. Replies from anyone else, and the controller's own comments, do not. Editing an earlier comment is not a reply.

## Golden Standard upgrades

Each release ships one cumulative [Golden Standard](../standards/GOLDEN_STANDARD.md) with its own version number, independent of the AutoController version. A repository records the version it follows in `.agents/STANDARD_VERSION`.

Automatic upgrades are off by default. To authorize them for all enabled projects, set `standard_upgrades` to `true` in `config.json` or under **Settings** in the web GUI, then apply the change. Once per start, when a project owns no unfinished task, the controller compares the two versions. No AI is involved and nothing is audited periodically.

- **Older version, or no marker file:** the controller creates one Issue, `Upgrade to Golden Standard v<N>`, and admits it to the Project. It covers every skipped version and is worked on, reviewed, merged and verified like any other Issue. The controller also requires the version marker and the contract files on the exact PR head and on the merged commit.
- **Same or newer version:** nothing happens. A controller rollback never lowers a repository, and an upgrade Issue for a version newer than the installed standard is not worked on until the controller is updated again. While open it still holds releases like any other open item. If that upgrade was already in progress, the project waits on it: finished work is still checked and merged, but no agent runs until the controller is updated.
- **Marker that is not a version number:** no Issue is created. The log names the file; correct it.
- **Another upgrade Issue is still open:** it is retargeted to the installed version instead of adding a second one.

To decline a version, close its Issue as not planned. The controller does not create it again for that version; to upgrade after all, reopen it and restart the controller, because versions are compared once per start. Turning the setting off stops new Issues but does not withdraw an admitted one. If the repository reached the version some other way, close the leftover Issue yourself.

A completed bootstrap stays complete across standard versions. An upgrade never changes remote repository settings: the pull request lists what the owner has to enable.

## Releases

Release automation is designed in [ARCHITECTURE.md](ARCHITECTURE.md#release-automation). This section is the how-to. It is enabled by default for every enabled project; only `release.enabled: false` opts out (onboarding writes `true`). See [CONFIGURATION.md](CONFIGURATION.md#release-keys) for every key.

When a release is due, before any coordinator, approval request or tag, the controller checks the native release workflow (`release.workflow`, default `release.yml`). The workflow must be active, present at the candidate commit and have a `push` trigger. This is a conservative text heuristic: it does not parse YAML or verify the tag filter. If the check fails definitively, no coordinator, approval request or tag is created. The controller opens one `release-blocker` repair Issue, admits it to the Project as Backlog, and waits. A `disabled_*` workflow must be re-enabled by the owner in the repository's Actions settings; a pull request cannot fix it. After re-enabling it, the owner closes the repair Issue and sets its Project item to Done. Until then the Issue keeps holding release. A missing file, or a `deleted` workflow whose file was removed, is fixed by a pull request that restores it. An existing coordinator resumes after the repair merges and main moves; otherwise the next due release starts normally. A transient GitHub error only waits and never opens a repair Issue.

Nothing is requested by hand. The controller decides when a release is due from GitHub facts, and it does so without AI on idle polls:

1. **Decision.** When no engineering work is open, the controller collects facts from GitHub (merged PRs since the last release, Renovate PRs, the comparison with the baseline tag, verified advisories) and makes one decision: `NO_RELEASE`, `FEATURE`, `HOTFIX` or `MAINTENANCE`. Python gates the answer: for example, `HOTFIX` needs a verified high or critical advisory, and `MAINTENANCE` needs the cadence thresholds. A refused answer is not published. The decision is cached per facts snapshot, so polls and restarts do not ask again. The decision prompt carries at most 100 unreleased rows; the counts and the Python gate use every row. The merged-PR search is paginated, but GitHub's Search API returns at most 1000 results per query, so a search beyond 1000 merged PRs since the baseline refuses the release (never a partial answer). Limits are listed in [Fail-closed bounds](#fail-closed-bounds). An advisory that GitHub does not know (HTTP 404) is not verified: it neither qualifies a `HOTFIX` nor blocks the decision. A transport failure, a 5xx or a malformed answer still makes no decision until it can be read. The GitHub-derived facts are reused while the baseline tag, its commit, its publish time and `main` are unchanged; only the maintenance cadence is recomputed on each poll. A snapshot that names advisories is looked up again, because advisory severity changes without a commit. The decision call runs the controller-owned agent `autocontroller-decision`, which has every tool and permission denied, with no GitHub credentials. It runs as `opencode run --standalone`, so it starts a private server that is stopped with the call and reads only the controller's inline configuration. Project configuration, `OPENCODE_CONFIG`, `OPENCODE_CONFIG_DIR` and `OPENCODE_PERMISSION` are ignored, and the call runs in a private `0700` scratch directory under the project state that is removed afterwards. Before the first decision in each worker process, the controller runs `opencode debug agents --standalone` and refuses every decision (with a notice and back-off) unless `autocontroller-decision` is listed and its last rule for every permission is deny. It is configured with `release_decision_model` and `release_decision_timeout_seconds`.
2. **Coordinator.** A release that is due is opened as one GitHub Issue titled `Release coordination: <type> release`, carrying a hidden coordinator marker. Only the controller's own account adopts it. Engineering work continues while the coordinator waits. The release advances in phases: prepare, qualify, approval, publish, verify.
   While a technical (`HOTFIX` or `MAINTENANCE`) coordinator waits, each new facts snapshot gets one decision. `NO_RELEASE` keeps the Issue open and makes no Issue writes, and its wait notice is written once per distinct decision (not hourly); a later decision of `HOTFIX` or `MAINTENANCE` that passes the gate replaces the type, and `FEATURE` replaces it with a fresh version.
3. **Version.** A `HOTFIX` or `MAINTENANCE` release takes the next patch of the baseline tag and needs no approval. A `FEATURE` release uses `release.target_version` when set and valid for the baseline; otherwise one AI call proposes the version, which is reused while the set of unreleased PRs is unchanged.
4. **Qualification.** Feature releases must pass product qualification on the candidate commit. By default, in the controller's own repository, that is the `vm-lifecycle.yml` workflow with its four VM jobs. Other repositories set `release.qualification_workflow` and `release.qualification_jobs`, or get none. A failed run is never re-dispatched for the same commit: the controller opens one `release-blocker` repair Issue and waits for main to change. If a successful run lacks a configured job name, the controller comments once on the release coordination Issue, naming the missing and available jobs; to resume, correct `release.qualification_jobs` and run `autocontroller apply` (see [Configuration changes](#configuration-changes)), or correct the job name in the workflow; no reply is needed.
5. **Approval (FEATURE only).** The controller posts one request comment starting `AUTOCONTROLLER_FEATURE_RELEASE_REQUEST tag=<tag> sha=<sha>`. The approval is a **new** comment, from the same GitHub account the controller runs as, whose body is exactly `APPROVE FEATURE RELEASE <tag> <sha>`. Comments from other accounts, including accounts with the owner's login, never count. Edited comments never count. Any change of `main` invalidates the request, and a fresh one is posted on the same coordinator. Each request carries its own `request nonce=` line, persisted before the POST. Only the persisted nonce is adopted, so an approval given to an earlier request for the same SHA never counts after a reset. See [SECURITY.md](SECURITY.md#release-approval) for the identity model and its limit.

Admitted work that does not change `main` does not invalidate a request. A permanently non-actionable Backlog item (one that cannot start) holds every release until it is finished or moved out of Backlog, because open work waits for the release. The one exception is the verify phase after the tag is pushed: verification finishes without waiting for open work, and makes no AI call.
6. **Publication.** Before tagging, the controller re-checks the candidate: main is still the candidate, main CI passed, and no admitted Project work is open. Issue labels do not gate the tag. It then pushes one annotated tag whose message is the release notes. The notes are written by the AI from the bundled `skills/github-release/SKILL.md`, the merged PRs since the baseline and their closed Issues, the source diff, the project documentation and screenshots at the candidate commit, the required check state, the configured release assets and verified advisories, then checked by the controller: the title, the compare link, an introduction, PR references only within the release scope, and links and images limited to the exact URLs it was given (every link must be inline `[text](url)` with no title and no square bracket in its text; any other URL, even in code, is refused; a link must be followed by punctuation or a space; HTML entities, references in any form GitHub links (`GH-N`, `owner/repo#N`, `owner/repo/pull/N`, `/issues/N`, including escaped or emphasised forms), raw HTML and angle brackets are refused, even in inline code, except an `<https://...>` autolink (a placeholder is written in capitals, such as `VERSION`); a code fence is refused; advisory IDs are matched in the forms GitHub links; and setext headings (`===` or `---` underlines) and reference definitions are refused). The notes need not reference every PR of the release. Invalid or failed output waits with backoff and nothing is tagged. When no merged PR is attributed to the candidate, the coordinator waits in prepare and nothing is tagged. If the stored notes no longer validate at publish for an unchanged candidate, they are regenerated in prepare and the coordinator Issue preview is updated before the tag. For every release type, the set of release PRs also counts: when a PR joined or left the release scope since the notes were generated (for example, a feature or Renovate PR the search index had not shown yet), the notes are regenerated for the whole scope before the tag, and the tag is not pushed with the old notes. A FEATURE version is asked again only when the non-Renovate part of the scope changed and no `target_version` is configured; a late Renovate PR regenerates the notes but keeps the version. The approval stays bound to the tag and SHA. An existing tag is never moved; a tag at another commit stops the coordinator. After publication, the controller completes only when the published release body references every PR that the notes reference. An empty or placeholder body is replaced once with the notes; a meaningful body that lacks PR references gets the missing note lines appended once. A meaningful body is never overwritten, and a persistent mismatch waits with a warning.
7. **Verification.** The tag starts the native `release.yml` workflow, which qualifies the tag again, builds the archive and publishes the GitHub Release. The controller waits for that release and checks its `required_assets`. It never creates a release itself.

Maintenance releases are proposed automatically when all of these hold: a published baseline release exists, at least `maintenance_days` have passed since it, and at least `maintenance_min_renovate_prs` merged Renovate PRs are unreleased. They need no approval request. Any unreleased change that is not a verified Renovate PR, including a direct commit, blocks them. Only one release runs at a time: while a coordinator exists, no second release is started.

Failures fail closed. An unreadable GitHub state, a malformed decision, or a failed AI call waits with backoff and never posts a duplicate ticket or replays a paid call. Check the journal and [TROUBLESHOOTING.md](TROUBLESHOOTING.md#release-is-blocked) for the notice that names the wait.

## Fail-closed bounds

The Project has no total item ceiling: scheduling reads the non-terminal items with cursor pagination, and an exact lookup reads a known Issue's item directly. Done history does not stop new work. These bounds remain, and each one refuses the operation instead of acting on a partial answer:

- **Merged-PR search** (release facts): refuses more than 1000 results, because GitHub's Search API returns at most 1000 results per query.
- **REST collections** read through `gh_api_pages` (Renovate PRs and blocked-by dependencies): refuse more than 1000 entries.
- **Onboarding's Project list** per owner: reads at most 1000 Projects and refuses a truncated list, so it cannot pick a duplicate from a partial one.
- **Release-notes prompt**: at most 96 KiB. The changed files shrink first, then the PR and Issue bodies and the documentation excerpts step down (1000, 500, 250, then none). Titles, PR numbers, document paths and URLs are never dropped. If they alone do not fit, the notes call is not made and the coordinator waits under backoff.

## AI availability recovery

The controller recognizes failed AI executions (quota, authentication and any other error type) from structured native OpenCode session evidence, not from an agent's prose or a guessed cooldown deadline. It stores provider/model and terminal-turn evidence in private state shared across project workers. If the model identity is unavailable, or native session state is ambiguous, paid work remains blocked rather than selecting a model or replaying a possibly queued request.

When a model's failure is recorded, new AI work pauses in all projects; running sessions continue. The controller uses one serialized, tool-denied neutral availability probe for that exact provider/model/variant (an absent variant is `default`). The first probe is sent as soon as possible. After an unsuccessful probe the next one follows after 1, 2, 4, 8 and then every 10 minutes, each in a new session. When a probe succeeds, projects continue from their checkpoints. If the same project session then fails again, the normal project retry backoff applies too. The shared dispatch lock coordinates quota updates and paid CLI admission across workers. Restart recovery adopts the persisted probe session and turn, reconciling its durable inbox and native execution log before deciding whether a turn may be submitted again. A legacy quota record without a model is attributed to a model (owned quota evidence first, otherwise the paid agent's model read from OpenCode) and then needs that model's normal probe to succeed. If no unambiguous model can be read, it stays blocked. A release-decision block is attributed only to the decision's own model, never the paid agent's. An unresolved release report clears through the probe of the model that release calls actually pass: `release_decision_model` when set, otherwise the orchestrator role's model, otherwise the managed default model (a `#variant` default names that variant), read at resolution time. If none of these is readable, it stays blocked. Release evidence that names its model clears through the normal probe either way. Elapsed time alone never clears it.

Untouched, green Renovate PRs still merge during such a block, because they need no agent (see [ARCHITECTURE.md](ARCHITECTURE.md#untouched-renovate-updates)).

No live paid probe is part of validation. Do not trigger a real provider call to test recovery; rely on the offline regression coverage and consult [VALIDATION.md](VALIDATION.md) for the live-service boundary.

## Configuration changes

The controller reads `config.json` once at startup. After you change it, restart the service:

```sh
autocontroller stop
autocontroller start
```

`autocontroller apply` also makes the change take effect now, by stopping the controller without a drain (see the commands table above).

`add` and `remove` already restart the service. Keys are documented in [CONFIGURATION.md](CONFIGURATION.md). Onboarding writes `config.json`, so edit it only for the keys listed there.
