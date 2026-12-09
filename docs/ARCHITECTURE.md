# Architecture

This page describes how AutoController is put together and which behaviours are **enforced by the controller** and which are **directed by prompts** to agents. The two are labelled separately throughout. Only enforced behaviour is a guarantee. Prompt-directed behaviour depends on the agent following instructions and is not checked by the controller.

## Components

- **Controller (`autonomy-controller.py`).** A stdlib-only Python process, one worker per enabled project. It selects work, drives agent sessions, waits on GitHub state, enforces merge and release gates, and records checkpoints and retries.
- **Safe wrapper (`opencode-project-safe.py`).** Runs an OpenCode V2 session for a project, records its session and settles its result.
- **Onboarding (`onboarding.py`).** Interactive setup of GitHub authorization, the repository, the dedicated Project, the required-check gate, the bootstrap Issue and the config.
- **Repository contract (`bootstrap_policy.py`).** Defines the versioned repository contract that the bootstrap task must satisfy. It requires the agent contract files under `.agents/` and `AGENTS.md`, the `required.yml` and `release.yml` workflows, a mise configuration, a Renovate configuration, and a `.agents/STANDARD_VERSION` marker that matches the controller's version. The controller checks this only for the bootstrap task: on the bootstrap PR's head SHA during the `ci` and `merge` phases, and on `merge_commit` when the bootstrap task completes. Release qualification does not run this check. The contract follows the versioned [Golden Standard](../standards/GOLDEN_STANDARD.md).
- **Lifecycle (`lifecycle.py`).** Managed `update`, `rollback`, `remove`, `uninstall`, `status` and `doctor`.
- **GitHub API budget (`github_api.py`).** Every controller-owned `gh` call passes through one process-wide budget: at most four calls in flight, cooldowns from GitHub rate-limit headers, and per-project call counters persisted to `state/github-api.json`. During idle polling, release baseline metadata, the tag target, and merged-PR search results can be reused for up to 30 minutes. Before creating a release coordinator, the controller rechecks the baseline and decision inputs against fresh GitHub data. Coordinator, publish, verify and attribution paths also read fresh. Creating or finishing a coordinator, pushing a tag, or editing a release invalidates the idle cache.
- **Memory (`memory.py`).** Starts and talks to the Engram backend. See [MEMORY.md](MEMORY.md).
- **Release tooling (`release_artifacts.py`, `release_policy.py`).** Builds and verifies release archives, and applies the release approval and blocker rules.
- **Installer (`install.sh`).** Checks the OS, installs prerequisites, links the unit and CLI, and starts onboarding.
- **OpenCode V2 and Oh My OpenCode Slim (external).** Provide the `orchestrator`, `fixer` and `oracle` agents. AutoController does not install or change them.
- **GitHub (external).** Issues, one Project per repository, pull requests, checks, rulesets and releases.

Each repository has its own Project, checkout, checkpoint, retry state and local memory.

## Operating model

- **One active task per repository.** Unrelated repositories can work concurrently. *Enforced.*
- **Recovery first.** Existing checkpoints are reconciled before new work. *Enforced.*
- **Bootstrap first.** A new project finishes its mandatory bootstrap task before other work. *Enforced.*
- **Selection order.** Each pass checks, in order: (1) the bootstrap task, until it is complete; (2) Renovate pull requests, which must come from the verified `renovate[bot]` GitHub App identity with a head branch in the same repository (branch names and fork pull requests never qualify); (3) a due technical maintenance release, when the cadence and Renovate count are met and no feature release is active; (4) the native OMO orchestrator's choice of the next actionable Issue from the dedicated Project. The selection is not a plain issue-number sort, and it does not require a human-managed Ready queue. *Renovate identity is enforced. The orchestrator's choice among Issues is prompt-directed.*
- **Quiet when idle.** An empty backlog produces no AI calls. An unchanged non-actionable backlog is polled with deterministic state and a low-frequency safety recheck. CI waits consume no AI tokens. *Enforced.*
- **Persistent retries.** Rate limits and task or infrastructure retries persist across restarts. *Enforced.*
- **Shared quota recovery.** Structured native quota evidence is recorded in private shared state. While quota is unresolved, one controller-owned, tool-denied neutral probe checks the explicitly identified provider/model; paid project dispatch is serialized against that shared gate. Workers poll at a bounded 60-second interval, and repeated native quota failures retry the same probe session after 60 seconds. A legacy cooldown record (`ai-cooldown.json` without a model) is never cleared by its elapsed deadline. It is attributed to an explicit model, and that model's normal probe must then succeed, through either owned structured quota evidence or the paid agent's model read from OpenCode. Missing or ambiguous model identity and unreadable OpenCode state keep the block. *Enforced by the quota coordinator and wrapper integration; live provider behavior is not verified.*

## Work cycle

```mermaid
stateDiagram-v2
    [*] --> selection
    [*] --> code: Bootstrap, Renovate PR or maintenance release
    selection --> code: Issue selected
    code --> ci: Draft PR, then ready
    ci --> merge: Approve evidence and required check on exact head
    ci --> code: Draft, divergence, missing or negative review, or check failed
    merge --> code: New head, draft, or CI failed
    merge --> postmerge: Merged
    postmerge --> repair: Push CI on merged commit failed
    postmerge --> release_prepare: Release due, coordinator Issue
    release_prepare --> release_qualify
    release_qualify --> release_approval: Feature, CI and qualification green
    release_qualify --> release_publish: HOTFIX or MAINTENANCE
    postmerge --> Done: Non-release work
    release_approval --> release_publish: Owner approved exact SHA
    release_publish --> release_verify: Annotated tag pushed
    release_verify --> Done: Native release published
    repair --> ci: Repair PR found
```

The diagram shows the main enforced transitions. Its state ids use `_` where the controller's checkpoint phases use `-` (for example `release_approval` is the `release-approval` phase). Within the `code` phase, planning, slicing and fixer work are prompt-directed.

## Enforced gates

The controller enforces these. An agent cannot skip them by claiming success.

1. **Required check on the exact head.** A pull request merges only when the configured `required_check` (default `required`) has passed on the exact ready head SHA. *Enforced.*
2. **Ready head.** The agent marks the PR ready; the controller's work prompt tells it to do so only after a completed independent review. The controller enforces the consequences. It refuses a draft PR and returns the task to `code`. It records the exact ready head SHA (`ready_sha`) and merges only that SHA, and only with stored `approve` review evidence for it. A new head, or a return to draft, sends the task back to `code`. *Draft refusal, SHA recording and the merge check are enforced. Marking the PR ready is prompt-directed.*
3. **Push CI on the merged commit.** A task completes only when the configured `required_workflow` (default `required.yml`) passed on the exact merged commit. *Enforced.*
4. **Oracle review evidence.** Before a ready head can merge, a completed native OMO `oracle` session must have reviewed that head. The review gate runs in the `ci` phase, after the draft check. Its review must cover the exact head tree, be fresh and be independent. See [Review protocol](#review-protocol). *Enforced, with the trust limits described there.*
5. **Agent obstacles are not terminal.** An obstacle an agent reports is diagnostic context for the next recovery run. The task keeps its checkpoint and retries automatically with backoff; no agent text parks, suspends or completes it. *Enforced by the controller; the agent's wording is prompt-directed.*
6. **Release approval.** A feature release needs an approval from the controller's own authenticated account for the exact tag and commit (see [SECURITY.md](SECURITY.md#release-approval)). See [Release automation](#release-automation). *Enforced.*
7. **Release blocker.** Open Issues with the release blocker label block a release. *Enforced.*
8. **Branch protection.** The controller does not bypass branch protection, rulesets or required reviews, and does not use administrative merge flags. *Enforced in the merge path. GitHub enforces the rules themselves.*

## Prompt-directed behaviour

These are instructions to agents. The controller does not observe or enforce them.

- **Role split.** The orchestrator analyses the task, `fixer` implements, and `oracle` reviews independently.
- **Draft until ready.** The agent keeps unresolved work as a draft PR. The controller checks the resulting state, but the agent decides when work is complete.
- **Adaptive slicing.** The orchestrator maps acceptance criteria to bounded slices. Simple tasks stay a single `fixer` assignment. For complex tasks, each slice is implemented by a fresh `fixer` session and checked by a separate fresh read-only completeness verification against the actual diff. Gaps go back to the implementer. A final independent `oracle` review and full verification follow. The controller does not observe or enforce slices or verifiers.
- **Autonomous decisions.** The orchestrator makes reasonable technical and product decisions within the authorized requirements and existing contracts. It consults `oracle` when needed, and records material decisions in the PR or Issue. It does not wait for human clarification.
- **Failure classes.** Agents classify failures as actionable implementation, review or CI failures; transient service or quota failures; or objective external prerequisites. Only the last is reported as a blocker. Quota recovery itself uses native session evidence rather than agent prose or an elapsed quota deadline; see [Shared quota recovery](#shared-quota-recovery).
- **Commit and PR hygiene.** Agents write the PR description and the review summary. The controller reads the review outcome line (below) but not the review content.

## Review protocol

This is the detailed contract for the independent review gate. It applies to every PR that reaches a ready head for merge.

If a review cannot be read, for example during an OpenCode or GitHub outage, the task keeps waiting with backoff. It never merges on missing evidence.

**What the controller checks.** Before a ready head can merge, the controller verifies that:

- a completed native OMO `oracle` session reviewed the head. Its OpenCode snapshot tree must equal the git tree of the exact PR head, or be verified equivalent: the snapshot differs only by files that the head tree's committed `.gitignore` files ignore (OpenCode's snapshot store can hold such files). The checkout's `info/exclude`, `core.excludesFile` and global or system Git config do not count. Read-only Git checks compare the two trees; any difference in tracked content, or any non-ignored extra file, is `different`; a snapshot that cannot be verified (missing or ambiguous snapshot store, unsupported entries, Git errors) is `unverifiable` and fails closed;
- the session is **fresh**: it reviewed the current tree;
- the session is **independent**: it is a subagent session of the task;
- the oracle's final message ends with exactly one outcome line:
  - `ORACLE_REVIEW_OUTCOME: approve tree=<T>`, or
  - `ORACLE_REVIEW_OUTCOME: changes tree=<T>`,
  where `<T>` is the git tree of the reviewed checkout.

**Outcome handling.**

- The controller reads the outcome line only from the oracle's own final message in OpenCode. It never reads it from the orchestrator or the root session.
- `changes` sends the task back to `fixer`.
- A missing, duplicate, malformed, wrong-tree, non-`stop` or not-the-last-line result is treated as missing.
- The newest oracle session that covers the head tree decides, whatever its status. An older `approve` never outranks a newer failed, running or continued session.
- Missing or stale evidence returns the task to the agent. Repeated absence at the same head is reported as a blocker with an hourly retry.
- The final review must be a fresh oracle session on the final head tree. Continued sessions that saw other trees do not count.
- Only oracle sessions that are children of the guarded task root are detected. Maintenance tasks share task number `#0`, so an earlier review of an identical tree counts.

**Description binding.** The PR description is bound only after a negative review. An `approve` of the same tree is refused until the description (hashed) changes.

**What the controller does not check.** It verifies the outcome line, not the depth or content of the review.

**Retry and cost bounds.**

- Each negative or missing outcome that follows a real change (a new tree, or a changed description after a negative) gets a 10-minute retry per agent pass.
- A negative outcome is "unchanged" when the tree and description are unchanged since the previous negative review. For the same session, that means since its last sighting. This includes the same session again, or a fresh oracle re-reviewing unchanged evidence. Unchanged negatives get the one-hour blocker, so paid passes on unchanged evidence are bounded to one per hour.
- Repeated missing evidence at the same head also gets the one-hour blocker.

**Red-main repair.** When the merged `main` commit fails CI, the agent repairs main through a new repair PR. The repair PR follows the same review gate, including for a Renovate task. The original merged PR is never retried.

**Limits and trust boundary.**

- The outcome line is emitted by the oracle session and read from OpenCode. A same-user shell could forge sessions or controller state, so this is **not a security boundary** against the owner's account.
- The oracle reads untrusted PR content. Prompt injection in that content could steer its outcome line. The controller does not detect this.
- Only negatives the controller observed are bound. A negative superseded within a single agent pass before the controller sees it is not detectable.
- If the agent corrects the description in the same pass that produced the negative, the first observed hash already holds the corrected body. Another description edit or a code change is then needed before a re-approval can merge.
- An oracle session that is not active but has no idle time ranks as still running and blocks approval. This is fail-closed. Whether OpenCode can leave such sessions is unverified.
- The review gate does not bypass branch protection.
- The offline suite checks this contract against a fake OpenCode store only. No live OpenCode session has been checked by these tests.

## Shared quota recovery

Quota failures are derived from structured terminal evidence in the native OpenCode session tree owned by a project wrapper, not from text written by an agent. The controller records provider/model identity and terminal session/turn identity in private state shared by all project workers and the release-decision path. Reports are deduplicated; evidence without an explicit model identity is retained as unresolved and keeps paid admission closed.

While any report remains unresolved, a single controller-owned probe session checks one explicitly identified provider/model at a time with the neutral request `Reply OK.`. It uses a private state location outside managed checkouts, a deny-all probe agent, and native session, durable inbox and execution-log evidence to reconcile its persisted session and queued turn before any retry. The controller's shared dispatch lock serializes paid CLI admission with quota-state updates, so concurrent workers cannot pass the same stale gate. Workers recheck on a bounded 60-second polling interval; after another native quota result, the same probe session is retried after 60 seconds with a new turn identity. Route preflight and submit intent cover one generation of pending evidence. If a new report changes that generation during preflight, the controller rechecks the route before sending the prompt. Success clears only the generation the probe covered; other or newer reports remain blocked. Cleared reports are retained for deduplication but do not determine the scope of later probes.

Ambiguous session, inbox, model, or response evidence fails closed. For pending project reports, the probe compares its route with each reporting project's current OpenCode location. It checks provider and model overlays, the provider-facing deployment ID, and the selected connection (credential ID or environment variable name, not secret values). If the source is unknown, it checks all enabled projects without dropping any known source. A mismatch or unavailable project keeps the gate closed. Quota identity is the exact `(provider, model, variant)` of OpenCode's model ref, where an absent variant means `default`. The probe submits that exact variant, and a report clears only when the probe's session, assistant message and response carry the same triple; another variant's success never clears it. A present but malformed variant (non-string, empty or blank) is never attributed or probed. It sets a sticky fail-closed marker that no resolver or probe clears. Paid work stays blocked while it is recorded, so no new attempt is admitted to replace it; clearing it is an operator repair (see [TROUBLESHOOTING.md](TROUBLESHOOTING.md)).

Legacy cooldown records are never cleared on an elapsed deadline. For legacy and project reports without a model, the controller uses owned model evidence or reads the paid agent's model without a paid request. The fallback requires all enabled projects to resolve to the same unambiguous `(provider, model, variant)` identity (an absent variant is `default`), and that exact identity's probe must still succeed. Release decisions never use this fallback: their model comes from native decision evidence or the configured `release_decision_model`, otherwise the block remains unresolved.

The probe does not verify route equivalence with a standalone release-decision run or detect credential rotation within the same connection. It compares current project routes, not historical credentials. One successful probe shows only that its small request succeeded. The behavior is verified offline, not against a live provider.

## Agent obstacles

An agent that reports an obstacle does not suspend its task. The controller keeps the checkpoint (a clean run with no open PR instead hands off with a normal retry entry, so the same Issue becomes eligible again once its retry is due) and retries the same task with the generic backoff. The next run is told to continue the same task and to investigate an alternative authorized approach. Legacy parked or blocked records from earlier versions are migrated into this same recovery path. *Enforced by the controller; the agent's wording is prompt-directed.*

## Execution state and recovery

The controller derives each project's execution state from files it already keeps: `config.json`, `cycle.pending`, `cycle.json`, `retries.json` and `recovery.json`. It stores no separate state machine. The `status` command (`onboarding.py status`, from `lifecycle.status_lines`) shows it as `project NAME: state X`, next to the existing phase line. DISABLED is shown for leftover state only: the controller creates no worker for a disabled project.

| State | Entry | Exit |
| --- | --- | --- |
| DISABLED | The project entry in `config.json` has `enabled: false`. | `enabled` is set back to true. |
| RUNNING | `cycle.pending` exists: an admitted run whose settlement the controller has not yet reconciled. The marker is not proof that OpenCode is live. Otherwise, a checkpoint in an agent phase with no retry, block or marker is not shown as RUNNING; it is DUE. | The wrapper settles and the checkpoint moves on. |
| WAITING | A retry for the current checkpoint (or the selection key) has an `until` in the future, showing the next eligible time and a bounded reason. Or, a `code` or `repair` checkpoint is held only by the shared AI quota (`state/ai-cooldown.json` blocks paid work); the status shows a fixed quota reason. | `until` passes, or the shared quota releases. The task then reconciles through the same gate. |
| VERIFYING | Checkpoint phase `ci`, `merge` or `postmerge`. No agent session runs in these phases. | Green required check and merge, then green main CI, completes the task. A failure moves it to `code` or `repair`. |
| RECOVERING | Checkpoint phase `code` or `repair` with a retry or a `recovery.json` record. | A new PR or commit is made, or the task is retired to a fresh root. |
| DUE | Checkpoint phase `code` or `repair` with no retry, no quota block and no marker. Nothing is in flight; the next controller pass reconciles it. | The next controller pass runs it. |
| IDLE | No checkpoint. | A new Issue or Renovate PR is selected. |

*Enforced.* Decision order in `one_iteration` and `_cycle`: disabled projects get no worker; then drain and ownership checks; observe any owned pending execution; phase completion (`ci`, `merge`, `postmerge`); corrective action (`code` or `repair` after a failure); prerequisites (clean checkout, bootstrap, memory); execute the due checkpoint; then admit new work only when no task is open.

**Quota.** While the shared AI quota is blocked, a checkpoint in `ci`, `merge` or `postmerge` still reconciles through the retry gate, because no agent session can start there. `code`, `repair` and `selection` never start a paid run while blocked. Release verification is AI-free, so it finishes during a block when development work is open. *Enforced; the live quota behaviour is not verified.*

**Development phases.** `selection` picks an Issue, `code` implements it, `ci` waits for the required check and the review evidence, `merge` merges the exact head, `postmerge` waits for main CI, and `repair` fixes a red main. Only `code` and `repair` use the same-root recovery budget. *Enforced.*

**Release phases.** `release_prepare`, `release_qualify`, `release_approval` and `release_publish` run only when no development work is open. `release_verify` runs whenever a tag is already pushed and no checkpoint is active, since it cannot start while a development checkpoint owns the checkout. A failed verification is noticed and retried, and it never stops development. *Enforced.*

**Same-root budget and fresh root.** Two same-root attempts over unchanged evidence make the third retire the root. A new commit, a changed working tree or a phase change resets the count. *Enforced.* See the budget paragraph below.

**Agent obstacles never suspend or complete work.** Agent output that reports an obstacle, a failure or a success never changes the controller's state on its own. Completion needs deterministic evidence (see the enforced gates). *Enforced by the controller; the agent's wording is prompt-directed.*

**Legacy migration.** Parked and blocked holds from earlier versions are moved into the unified recovery path once, idempotently, and without AI or network calls. A restored checkpoint is checked once against GitHub before any agent pass: a closed Issue or a merged or closed linked PR drops it with a notice, and an ambiguous read fails closed. A restore needs a neutral checkout. An unusable parked copy is dropped so the Issue is eligible again. Legacy "release workflow disabled" repair Issues from earlier builds are reconciled once by `one_iteration`, after the quota gate and before any paid run, checkpoint cycle or selection, whatever the workflow state or the release setting. A quota-blocked pass returns before this step (except the AI-free `ci`, `merge` and `postmerge` reconciliation) and makes no GitHub call for it. A restored checkpoint for a closed legacy Issue is then dropped by the liveness check in the same pass, with no agent run. Only an open, non-PR `release-blocker` Issue with the exact workflow marker, the controller's numeric author id and the legacy disabled line matches. Each match is set to Done, closed with reason completed, then given one fixed comment. Matching uses the configured `release.blocker_label` and `release.workflow` at the time of the pass, so a legacy Issue created under a different label or workflow name is not reconciled and stays open; this is an accepted limit. A failed comment, like a failed close, aborts the iteration after the Issue is already closed, and the next pass writes the flag. A read, close or comment failure aborts the iteration with no selection or agent run; a completion flag in the project state directory is written only after a complete pass, so later passes skip the step. A genuinely broken workflow still gets its own repair Issue from the gate. *Enforced; tested offline in `tests/test_release_coordinator.py` (`ReleaseWorkflowReadiness`).*

**Recovery ownership.**

| Actor | Owns |
| --- | --- |
| Controller | Checkpoints, retries, the recovery budget, the quota gate, merges and release decisions. |
| OpenCode | The agent sessions it runs. The controller observes them through native state and never reads their prose as evidence. |
| GitHub | The PR, check and workflow state that gates every merge and release. |
| Agents | The code, reviews and PR content inside a session. They report, and they never decide completion. |

**Same-root recovery budget.** A recovery run counts as an attempt only when the wrapper admits its turn, which the controller sees as an increase of `resume_attempts` on the pending marker. Refused admissions, controller stops, drains and quota deferrals do not count, and an active root is never counted. The count is keyed by task, phase and an evidence signature made of the checkout HEAD and a digest of `git status --porcelain`, and is stored in `recovery.json`. Two admitted attempts over unchanged evidence make the next admission request a fresh root. If that retirement is refused, the budget's own flag and count are dropped, and the next admission continues the same root (the #85 timeout flag keeps its own behaviour). A new commit, a changed working tree, a phase change to `ci` or a completed checkpoint clears the budget and any stale flag. A stopped root whose deterministic phase evidence is already complete is retired without a paid turn. *Enforced; tested in `tests/test_regressions.py` `SameRootRecoveryBudgetTests`.*

## Release automation

Releases use native, tag-triggered workflows. The controller and the owner publish releases. Agents never create tags or releases. The controller never creates a GitHub Release itself: the tag starts `release.yml`, which publishes it.

- **Decision, without AI on idle polls.** When no engineering work is open, the controller collects GitHub facts for the release baseline: unreleased merged PRs, verified Renovate PRs, the comparison with the baseline tag and verified advisories. Python gates decide which types are allowed (`NO_RELEASE`, `FEATURE`, `HOTFIX`, `MAINTENANCE`). One AI call chooses among the allowed types only when a release is due, and the answer is cached per facts snapshot. A refused or malformed answer is never published.
- **One coordinator.** A due release is one GitHub Issue titled `Release coordination: <type> release`, carrying a hidden marker. Only the controller's own account adopts it. Only one coordinator exists at a time. A pending feature release absorbs new scope by requalifying on the new `main`, never by starting a second release. Engineering work continues while it waits. Its phases (prepare, qualify, approval, publish, verify) are persisted in the project's `release.json` state file. Open engineering work holds every phase except verify: once the tag is pushed, verify finishes without waiting for that work and makes no AI call. Verify never reopens the coordinator; it persists completion only after the Issue is closed as completed and its Project item is Done.
- **Version.** `HOTFIX` and `MAINTENANCE` take the next patch of the baseline tag. `FEATURE` uses `release.target_version` when it is the next minor or major of the baseline. Otherwise one AI call proposes the version.
- **Workflow readiness.** When a release is due, before any coordinator, approval request or tag, the controller checks the native release workflow (`release.workflow`, default `release.yml`): it must be active, present at the candidate commit and have a `push` trigger. This is a conservative text heuristic; it does not parse YAML or verify the tag filter. A definitive failure opens one `release-blocker` repair Issue (deduplicated by marker and the viewer's numeric id) and holds the release. A `disabled_*` workflow state opens no Issue: release waits, a stable notice is shown, and the gate is re-evaluated on every pass, so release proceeds once the owner re-enables the workflow. A legacy disabled-workflow Issue from an earlier build is closed by the one-time reconciliation in `one_iteration` (see legacy migration). A missing file or a `deleted` state is fixed by a pull request that restores the file. A transient or unreadable answer only waits. An existing coordinator resumes after the repair merges and main moves; otherwise the next due release starts normally. Publish re-checks readiness only after its crash-recovery check, so a tag already pushed at the candidate still reaches verify.
- **Qualification (feature only).** The candidate needs a successful `required` push run on the exact commit and, where configured, a successful run of the qualification workflow with all of its jobs. The default is `vm-lifecycle.yml` with its four VM jobs, and only in AutoController's own repository. A failed qualification run is never re-dispatched for the same commit: the controller opens one `release-blocker` repair Issue and waits for `main` to change.
- **Approval (feature only).** The controller posts one request on the coordinator for the candidate commit. An approval counts only when it is a new, unedited comment from the controller's authenticated account, identified by numeric id, with the exact body. A change of `main` invalidates the request, and a fresh one is posted on the same coordinator. See [SECURITY.md](SECURITY.md#release-approval).
- **Publication.** Before tagging, the controller re-checks the candidate: `main` is unchanged, main CI is green, and no open `release-blocker` Issue exists. The controller creates the configured label when it is absent; a label that cannot be listed or created blocks. It then pushes one annotated tag on the candidate commit, with the release notes generated from the merged scope as the tag message. Notes without meaningful content (only a heading, version title or compare link) are never tagged: the coordinator waits. An existing tag is never moved. A tag at another commit stops the coordinator.
- **Verification.** `release.yml` re-qualifies the tag, builds the reproducible archives, and publishes a draft that is checked before it becomes public. The controller waits for that GitHub Release and checks its `required_assets`. It never creates the release itself.
- **Maintenance cadence.** - **Waiting coordinators.** While a technical coordinator waits, a `NO_RELEASE` answer keeps it open with no Issue writes, and a later answer that passes the gate may switch between `HOTFIX` and `MAINTENANCE`. Admitted work that does not change `main` does not invalidate an approval request. A permanently non-actionable Backlog item holds every release.
- **Maintenance cadence.** A `MAINTENANCE` release is due when a baseline release exists, at least `maintenance_days` have passed since it, and at least `maintenance_min_renovate_prs` verified Renovate PRs are unreleased. Any unreleased change that is not such a PR, including a direct commit, blocks it. At publish, a technical release is refused unless every commit from the baseline to the candidate is attributed to a verified unreleased Renovate PR.

The controller enforces the approval, blocker, main-CI and tag gates above. Whether the published assets are correct depends on the release workflow and its checks.

Verification also reads the published release body. It completes when the body references every PR of the tagged notes (`#N` or `/pull/N`, so GitHub's generated style and the controller's style both count). An empty or placeholder body is replaced once with the notes. A meaningful body that lacks some PR references gets only the missing note lines appended once, after its existing text. A meaningful body is never overwritten. A body still incomplete after that one repair waits with a warning. Repairs never create or delete a release and never move a tag. The native publish job refuses a lightweight tag or an empty or placeholder message before creating a draft.

## Where to go next

- Memory design: [MEMORY.md](MEMORY.md).
- Trust boundaries and threats: [SECURITY.md](SECURITY.md).
- Configuration keys: [CONFIGURATION.md](CONFIGURATION.md).
- Release-readiness evidence: [VALIDATION.md](VALIDATION.md).
