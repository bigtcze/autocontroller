# Architecture

This page describes how AutoController is put together and which behaviours are **enforced by the controller** and which are **directed by prompts** to agents. The two are labelled separately throughout. Only enforced behaviour is a guarantee. Prompt-directed behaviour depends on the agent following instructions and is not checked by the controller.

## Components

- **Controller (`autonomy-controller.py`, `controller_*.py`).** A stdlib-only Python process, one worker per enabled project. It selects work, drives agent sessions, waits on GitHub state, enforces merge and release gates, and records checkpoints and retries. `autonomy-controller.py` is the entry point; the parts hold one concern each (see [Controller modules](#controller-modules)).
- **Safe wrapper (`opencode-project-safe.py`, `guard_*.py`).** Runs one OpenCode session for a project through the managed launcher, records its session and settles its result. The guard logic lives in the `guard_*.py` modules (see [Guard modules](#guard-modules)).
- **Onboarding (`onboarding.py`).** Interactive setup of GitHub authorization, the repository, the dedicated Project, the required-check gate, the bootstrap Issue and the config.
- **Web service (`management.py`, `web_app.py`, `autocontroller-web.service`).** An optional local HTTP API for status, diagnostics, recovery requests, logs, settings, native roles and `apply`. `management.py` is stdlib-only and holds the logic; `web_app.py` is a FastAPI adapter in a private hash-pinned venv. It reuses the lifecycle locks and helpers, and the controller does not depend on it. See [WEB.md](WEB.md).
- **Repository contract (`bootstrap_policy.py`).** Defines the versioned repository contract that the bootstrap task must satisfy. It requires the agent contract files under `.agents/` and `AGENTS.md`, the `required.yml` and `release.yml` workflows, a mise configuration, a Renovate configuration, and a `.agents/STANDARD_VERSION` marker with the version the task targets or the packaged version. The controller checks this only for the bootstrap task and Golden Standard upgrade Issues: on the PR's head SHA during the `ci` and `merge` phases, and on `merge_commit` when the task completes. Release qualification does not run this check. The contract follows the versioned [Golden Standard](../standards/GOLDEN_STANDARD.md).
- **Lifecycle (`lifecycle.py`, `lifecycle_*.py`).** Managed `update`, `rollback`, `remove`, `uninstall`, `status` and `doctor`. `lifecycle.py` is the only module callers import; the parts hold the concerns (see "Lifecycle modules").
- **Controller state copy (`state_copy.py`).** Plans, writes, reads and restores the copy of controller state that an update or rollback takes before it installs, so a failed qualification or a rollback can put the state back. Called only by `lifecycle_snapshot.py` (write, read, restore) and `lifecycle_transition.py` (plan and space check). The update and rollback entry points hold `lifecycle_base.operation` (lifecycle.lock and onboarding.lock) and `lifecycle_transition` sequences the stops and the copy. See [OPERATIONS.md](OPERATIONS.md).
- **DCO sign-off (`dco.py`).** Adds `Signed-off-by` trailers to AutoController-managed commits and merges, from the checkout's configured Git identity, and installs the commit hook that does the same for agent commits. See [DCO sign-off](#dco-sign-off).
- **GitHub API budget (`github_api.py`).** Every controller-owned `gh` call passes through one process-wide budget: at most four calls in flight, cooldowns from GitHub rate-limit headers, and per-project call counters persisted in `state/controller.db` (the `github_*` tables). During idle polling, release baseline metadata, the tag target, and merged-PR search results can be reused for up to 30 minutes. Before creating a release coordinator, the controller rechecks the baseline and decision inputs against fresh GitHub data. Coordinator, publish, verify and attribution paths also read fresh. Creating or finishing a coordinator, pushing a tag, or editing a release invalidates the idle cache.
- **Memory (`memory.py`).** Starts and talks to the Engram backend, using only the pinned Engram binary. See [MEMORY.md](MEMORY.md).
- **Managed runtime (`managed_runtime.py`, `managed-runtime-shell`, `autocontroller-runtime.service`).** Installs and verifies the pinned OpenCode, Engram and ast-grep packages from `runtime.lock.json`, and runs the pinned OpenCode server isolated from personal installs. The managed `ast_grep` MCP server (`ast_grep_tools.py`) runs the pinned ast-grep for the read-only `ast_grep_search` tool. It runs every agent session (issue #118). See [RUNTIME.md](RUNTIME.md).
- **Release tooling (`release_artifacts.py`, `release_policy.py`).** Builds and verifies release archives, and applies the release approval and qualification rules.
- **Installer (`install.sh`).** Checks the OS, installs prerequisites, links the units and CLI. A fresh install starts only the managed runtime and leaves onboarding to the web setup wizard (or `autocontroller add`); an install with a configured repository starts the controller too.
- **Managed OpenCode runtime.** The controller runs the pinned OpenCode through `managed_runtime.py` and `autocontroller-runtime.service`. It provides the five native agents (`orchestrator`, `fixer`, `oracle`, `designer`, `explorer`) from the controller's role settings. Providers are configured by the operator (see [RUNTIME.md](RUNTIME.md)).
- **GitHub (external).** Issues, one Project per repository, pull requests, checks, rulesets and releases.

Each repository has its own Project, checkout, checkpoint, retry state and local memory.

## Operating model

- **One active task per repository.** Unrelated repositories can work concurrently. *Enforced.*
- **Recovery first.** Existing checkpoints are reconciled before new work. *Enforced.*
- **Bootstrap first.** A new project finishes its mandatory bootstrap task before other work. *Enforced.*
- **Golden Standard upgrades (issue #129).** With `standard_upgrades` on, each worker compares `.agents/STANDARD_VERSION` at the base branch head with the packaged version once per process, after the bootstrap gate and only while no task is owned. For an older or absent version it reuses or creates one Issue, found by marker and the account's numeric id, records it in `project_runtime` and admits it as normal backlog work. The proof of a completed bootstrap does not depend on the standard version. A failed check never stops other work and is retried after 15 minutes. *Enforced.* See [USAGE.md](USAGE.md#golden-standard-upgrades).
- **Selection order.** Each pass checks, in order: (1) the bootstrap task, until it is complete; (2) Renovate pull requests, which must come from the verified `renovate[bot]` GitHub App identity with a head branch in the same repository (branch names and fork pull requests never qualify), where an untouched one merges or waits without an agent and a waiting one does not hold later work (see [Untouched Renovate updates](#untouched-renovate-updates)); (3) a due technical maintenance release, when the cadence and Renovate count are met and no feature release is active; (4) the native `orchestrator` agent's choice of the next actionable Issue from the dedicated Project. The selection is not a plain issue-number sort, and it does not require a human-managed Ready queue. *Renovate identity is enforced. The orchestrator's choice among Issues is prompt-directed.*
- **Human-input blockers (issue #150).** The selector may report a genuine, irreconcilable human-input blocker with `AUTOCONTROLLER_ISSUE_BLOCKED #<n> blocker=… needed=…` lines in its final message, beside its one decision line. Blocker lines are read only from that final message, never from the run log (a selection recovery turn that settles keeps its marker so the message can be read; without a settled marker the lines are ignored with a notice). The run log is never a source of blockers; it only decides whether a selection with no settled final message is retried. When the log has a blocker line and the decision is NO_ACTION, that retry uses the normal backoff and never the 24-hour idle state (issue #249). A settled final message that does not repeat a blocker line from the log raises a `selection-blocker-unconfirmed` notice, and the decision still applies. A malformed line or one for an Issue that is also selected is ignored with a notice. The controller, not the agent, posts one comment per blocker and marks the Issue awaiting in `issue_blockers`; other actionable Issues continue. Awaiting Issues are not offered to the selector, and naming one starts no work. Each comment carries a persisted nonce, and its IDs are stored, so a controller comment never counts as a reply. Before each selector run, the controller stores a snapshot in `tasks.selection_snapshot`: the newest repo comment ID and each actionable Issue's facts. A new blocker takes its reply cursor and Issue facts from that snapshot, so a reply or edit made while the selector runs differs from it and wakes the Issue. The AI-free poll frees an Issue when its board row or relevant Issue content changes, or when a comment from a user with `admin` or `write` permission (verified by numeric id) appears. A change elsewhere in the backlog does not free it by itself. An unavailable permission check fails closed and is rechecked later. *Enforced by the controller for posting, adoption, authorisation and the wake rules, tested offline with a GitHub fake; the orchestrator's choice to report a blocker is prompt-directed, and live GitHub is not tested.*
- **Quiet when idle.** An empty backlog produces no AI calls. An unchanged non-actionable backlog is polled with deterministic state and a low-frequency safety recheck. CI waits consume no AI tokens. *Enforced.*
- **Persistent retries.** Rate limits and task or infrastructure retries persist across restarts. *Enforced.*
- **Shared AI availability recovery.** Structured native evidence of a failed AI execution (quota, authentication or any other error type) is recorded in private shared state. While it is unresolved, one controller-owned, tool-denied neutral probe checks the explicitly identified provider/model; paid project dispatch is serialized against that shared gate. The first probe is sent as soon as possible. Unsuccessful probes are retried after 1, 2, 4, 8 and then every 10 minutes, each in a new session. A legacy cooldown record (imported once from `ai-cooldown.json` into `quota_legacy`, without a model) is never cleared by its elapsed deadline. It is attributed to an explicit model, and that model's normal probe must then succeed, through either owned structured quota evidence or the paid agent's model read from OpenCode. Missing or ambiguous model identity and unreadable OpenCode state keep the block. *Enforced by the quota coordinator and wrapper integration; live provider behavior is not verified.*

**Retiring a block for a model no longer needed (issue #306).** A pending model block is recorded as retired (reason `required-models-excluded`) only when neither the applied configuration nor the outstanding work still requires its exact (provider, model, variant). The required set is the union of:
- every role row in `controller.db` and every model in the managed config (the default `model` and each `agent`/`agents` entry). A `provider/model#variant` default names both that variant and the default variant;
- the paid agent's effective model, as OpenCode resolves it;
- the release decision model, from the configuration the controller loaded;
- the stored model of every unreleased execution of every project that is not removed (disabled projects included);
- the models of each such execution's session tree that is still in flight.

A tree's root always counts. A descendant is finished when it is not active, its inbox is empty and it has a positive idle time that is not older than its busy time (or a `succeeded` or `failed` outcome). A finished child often has no outcome, so idle time alone is enough, as in `task_tools` and `guard_settlement`. An `interrupted` child is never finished, whatever its idle time: its orchestrator can continue it by sessionID on its persisted model, so its model still counts. A child that never ran (no idle time), a running child, or a child with a pending inbox item still counts. A finished child's failure is history and never keeps its model. A continuation that is later started and fails blocks again. Retirement needs the live runtime to serve the current role rows (matching `roles_sha256`) with no pending provider change, and it never runs while `allow_mutation()` is false (drain or stop). Once a changed configuration is applied, work resumes when the remaining required model passes its probe, with no database edit.

Every collected input is read from the configuration the controller loaded. The collector retains every block unless `config.json` on disk is byte-identical (sha256) to that load, so an edited file is not applied until a restart loads it.

The session tree is walked with one `parentID` list call per expanded session, whose rows are full session records, so no child needs its own read. The walk is bounded by 20 list pages per session, 500 sessions per root's tree (the count restarts for each root) and a 15 s deadline for the whole walk, checked before each expansion. Each OpenCode API call spawns the managed launcher, about 0.12 s on the pinned runtime, so a 40-child tree with agent-bearing children walks in about 5.6 s (44 calls). A page shorter than 100 rows is the last page, because the pinned list always returns a `next` cursor.

Any unreadable, malformed or incomplete input, an unapplied configuration, a missing or failing session API, a session model that cannot be determined, or a walk that reaches its page, node or deadline cap is unknown and retains every block. The collector does not read the model catalog, so an empty catalog never retires anything; an OpenCode or provider outage makes the paid-agent or session read fail, which is also unknown. *Enforced by `controller_quota.required_models` and the quota coordinator; tested in `tests/test_required_models.py`. Live behavior against a provider is not verified.*

## Work cycle

```mermaid
stateDiagram-v2
    [*] --> selection
    [*] --> code: Bootstrap, Renovate PR or maintenance release
    [*] --> merge: Untouched, green Renovate PR
    selection --> code: Issue selected
    code --> ci: Draft PR, then ready
    ci --> merge: Approve evidence and required check on exact head
    ci --> code: Draft, divergence, missing or negative review, or check failed
    merge --> code: New head, draft, or CI failed
    merge --> [*]: Untouched Renovate PR changed, decided again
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
4. **Oracle review evidence.** Before a ready head can merge, a completed native `oracle` session must have reviewed that head. The review gate runs in the `ci` phase, after the draft check. Its review must cover the exact head tree, be fresh and be independent. See [Review protocol](#review-protocol). The only exception is an [untouched Renovate update](#untouched-renovate-updates). *Enforced, with the trust limits described there.*
5. **Agent obstacles are not terminal.** An obstacle an agent reports is diagnostic context for the next recovery run. The task keeps its checkpoint and retries automatically with backoff; no agent text parks, suspends or completes it. The one exception is a validated `AUTOCONTROLLER_TASK_DEFERRED` line in the code phase (see [Agent obstacles](#agent-obstacles)): it defers the task, but never completes or approves it. *Enforced by the controller; the agent's wording is prompt-directed.*
6. **Release approval.** A feature release needs an approval from the controller's own authenticated account for the exact tag and commit (see [SECURITY.md](SECURITY.md#release-approval)). See [Release automation](#release-automation). *Enforced.*
7. **Release hold.** Admitted, non-terminal Project work holds a release before its tag is pushed. An Issue that is not admitted to the Project has no effect on release, whatever its labels. *Enforced.*
8. **Branch protection.** The controller does not bypass branch protection, rulesets or required reviews, and does not use administrative merge flags. *Enforced in the merge path. GitHub enforces the rules themselves.*

## Prompt-directed behaviour

These are instructions to agents. The controller does not observe or enforce them.

- **Role split.** The orchestrator analyses the task, `fixer` implements, and `oracle` reviews independently.
- **Draft until ready.** The agent keeps unresolved work as a draft PR. The controller checks the resulting state, but the agent decides when work is complete.
- **Adaptive slicing.** The orchestrator maps acceptance criteria to bounded slices. Simple tasks stay a single `fixer` assignment. For complex tasks, each slice is implemented by a fresh `fixer` session and checked by a separate fresh read-only completeness verification against the actual diff. Gaps go back to the implementer. The controller does not observe or enforce slices or verifiers.
- **One initial flow.** Before the first final `oracle` review, the orchestrator checks whole-ticket coverage (including cross-slice integration) and the repository's complete required local verification passes on the clean candidate, which is committed and pushed to the draft PR. Test or completeness failures go through `fixer` and the verifier first, not `oracle`. Oracle then reviews the exact final tree. Consulting `oracle` on a hard decision is allowed but is not the qualifying final review.
- **Oracle handoff.** The orchestrator gives `oracle` concise references, not transcripts: original requirements, the PR, base and head SHA and tree, the diff reference, AC coverage, verifier findings and resolutions, actual test commands and outcomes for that candidate, and checks not run. Observed results are distinguished from claims. The handoff is a starting point and never restricts `oracle`'s independent judgment.
- **Review principles given to `oracle`.** (a) Review by actual impact: the whole change plus the code, callers, dependencies, shared state, tests and contracts it can affect; widen when there is a concrete relationship, material risk, missing evidence or uncertainty; do not re-audit unrelated subsystems; pre-existing defects block only when they affect this change's correctness, acceptance, safety or mandatory gates, and others go to the follow-up path. (b) Reuse valid evidence rather than repeating successful tests or searches without a concrete reason. (c) Group related reads and searches. (d) Finish with the outcome once acceptance, impact, criteria and material risks are assessed; never approve with material uncertainty.
- **Correction loop.** Legitimate blocking findings go to `fixer` together, with targeted tests. A fresh read-only verifier checks the correction. Then a NEW `oracle` session reviews the new tree, given the prior review reference, the reviewed head, the findings' resolution evidence and the correction diff. Re-review is incremental only where the prior review was complete and relevant; otherwise it is broadened. Description-only findings get a fresh review of the same tree with no artificial commit.
- **Evidence reuse on an unchanged tree.** A completed `approve` of the exact tree stays valid. Transient CI or API failures on an unchanged tree are retried by re-running the failed operation, with no new paid review. Changed content needs a new review. After an `approve`, full local verification is run only if the candidate changed or the earlier run is not valid for it.
- **Renovate.** Every Renovate PR that an agent works on needs the same fresh native `oracle` approval of its exact final tree. An [untouched Renovate update](#untouched-renovate-updates) never reaches an agent. The prompt gives `oracle` the dependency delta, release notes or advisories and exact-candidate evidence. Routine, well-understood bumps may get a focused review of the delta. Behaviour-changing, security-sensitive, build, workflow, transitive or otherwise uncertain updates get deeper review. Metadata, labels, SemVer or green CI never establish low risk.
- **Autonomous decisions.** The orchestrator makes reasonable technical and product decisions within the authorized requirements and existing contracts. It consults `oracle` when needed, and records material decisions in the PR or Issue. It does not wait for human clarification.
- **Failure classes.** Agents classify failures as actionable implementation, review or CI failures; transient service or quota failures; or objective external prerequisites. Only the last is reported as a blocker. AI availability recovery itself uses native session evidence rather than agent prose or an elapsed quota deadline; see [Shared AI availability recovery](#shared-ai-availability-recovery).
- **Commit and PR hygiene.** Agents write the PR description and the review summary. The controller reads the review outcome line (below) but not the review content.

## Review protocol

This is the detailed contract for the independent review gate. It applies to every PR that reaches a ready head for merge.

If a review cannot be read, for example during an OpenCode or GitHub outage, the task keeps waiting with backoff. It never merges on missing evidence.

**What the controller checks.** Before a ready head can merge, the controller verifies that:

- a completed native `oracle` session reviewed the head. Its OpenCode snapshot tree must equal the git tree of the exact PR head, or be verified equivalent: the snapshot differs only by files that the head tree's committed `.gitignore` files ignore (OpenCode's snapshot store can hold such files). The checkout's `info/exclude`, `core.excludesFile` and global or system Git config do not count. Read-only Git checks compare the two trees; any difference in tracked content, or any non-ignored extra file, is `different`; a snapshot that cannot be verified (missing or ambiguous snapshot store, unsupported entries, Git errors) is `unverifiable` and fails closed;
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
- The output contract is one text, `native_agents.ORACLE_OUTCOME_CONTRACT`: the oracle prompt, the orchestrator's `oracle` delegation rule and every final-review brief carry it verbatim. `<T>` is `git rev-parse HEAD^{tree}`, never a commit SHA. The contract overrides any other verdict format a delegator requests, and a consultation emits no outcome line.
- **Format-only clarification (issue #171).** When the newest covering oracle session completed (succeeded, idle, inactive, complete snapshot, finish `stop`), its snapshots all equal the head tree, and its only defect is the outcome line (missing, malformed, a commit SHA as tree, or not the last line), the first missing-evidence observation at that head asks the orchestrator to continue that same session by its ID. The restatement is requested only if that session was briefed as the final review of this exact tree and completed it; a session with no outcome line may also be a consultation or a partial review, which must emit none, so the feedback then requires a NEW `oracle` session. A restatement is only the existing verdict as the contract line on the unchanged tree, without a new review, tests, commits or CI. The controller never dictates or records the verdict, and a PR comment is never approval. The bound is the first missing-evidence observation at the head by any cause (`review_missing_head` is set by every missing-evidence route): a later format-only defect at that head, or a repeat, is the normal hourly blocker, with feedback that requires a NEW session and claims no offer. Duplicate lines, non-`stop` finishes, incomplete, failed or running sessions, and sessions continued across non-equivalent trees get no offer.
- The newest oracle session that covers the head tree decides, whatever its status. An older `approve` never outranks a newer failed, running or continued session.
- Missing or stale evidence returns the task to the agent. Repeated absence at the same head is reported as a blocker with an hourly retry.
- The final review must be a fresh oracle session on the final head tree. Continued sessions that saw other trees do not count.
- Only oracle sessions that are children of the guarded task root are detected. Maintenance tasks share task number `#0`, so an earlier review of an identical tree counts.

**Description binding.** The PR description is bound only after a negative review. An `approve` of the same tree is refused until the description (hashed) changes.

**What the controller does not check.** It verifies the outcome line, not the depth or content of the review. It also does not verify the review's scope, whether local verification ran before review, the review principles, or whether a correction was verified. Those are prompt-directed (see above). The offline tests check the prompt text, not model behaviour.

**Routing feedback.** When the head changes or a review is negative, the controller's feedback names the previous review: the approved or negative session, the reviewed head and the diff to use for an incremental re-review (`git diff <reviewed head>..HEAD`). It asks for a NEW `oracle` session for the new tree. Gate behaviour is unchanged. The feedback only tells the agent what to reference.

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

## Untouched Renovate updates

An original Renovate dependency PR merges without any agent call: no orchestrator, `fixer` or `oracle`, and no repeated local verification. The controller claims no review for it. This is the only exception to the review gate (issue #230). *Enforced.*

The PR qualifies only when all of these hold:

- its author is the verified `renovate[bot]` identity, its head is a branch of the same repository, it targets the base branch and it is not a draft;
- it holds exactly one commit, which is the current head, has one parent, is authored by the `renovate[bot]` account, and carries GitHub's own valid signature (committer `web-flow`). An author name or email is free text and proves nothing. A further commit from a person or agent, or an unsigned or unreadable commit, does not qualify;
- no agent task or retry for this PR is recorded in `state/controller.db`. A PR that entered repair or review stays in the normal workflow, even if it later turns green;
- it is not Renovate's own onboarding or configuration-migration PR (`configure` and `migrate-config` branches).

| State of a qualifying PR | Action |
| --- | --- |
| Every reported check passed, including the required check, and GitHub reports a merge state that permits the merge (`clean`, `unstable` or `has_hooks`) | Merge at the verified head SHA with the configured method. |
| A check is pending (for example `renovate/stability-days`) or the required check is missing | Wait. No agent, no hourly wait assessment, no checkpoint. |
| Repository protection blocks the merge, or GitHub has not computed the merge state (`unknown`, missing or unrecognised) | Wait until GitHub permits it. No bypass. |
| A check failed, or the PR conflicts or is behind after green CI | Normal agent workflow, with review. |

The `merge` phase reads the PR, its commits and its checks again right before the merge call, which is pinned to that head. If anything changed, the task ends without a merge and the next pass decides from the beginning. After the merge, `postmerge` applies as usual, and a red main goes to the normal reviewed repair.

While the shared AI availability gate is closed and no checkpoint is active, workers still look for such PRs once per `poll_seconds`. PRs that need an agent wait for the gate.

This path trusts Renovate, its configuration and the repository's checks. It does not assess the content of an update. An owner who wants a person to approve updates can require reviews in branch protection. If a stability period matters, make `renovate/stability-days` a required check: the controller cannot tell that a check Renovate has not posted yet is missing.

## Shared AI availability recovery

AI failures are derived from structured terminal evidence in the native OpenCode session tree owned by a project wrapper, not from text written by an agent. Every execution that native state records as finally failed counts, whatever its error type: rate limit, quota, authentication, transport, or an unknown or missing type. Interrupted, still active and ambiguous sessions do not count. A failed subagent with a non-quota error is ignored while its root session is still active, or when the root finished successfully afterwards, because the root handled it.

A closed gate only stops new controller-admitted AI work. Running sessions are not interrupted. The controller records provider/model identity and terminal session/turn identity in private state shared by all project workers and the release-decision path. Reports are deduplicated; evidence without an explicit model identity is retained as unresolved and keeps paid admission closed.

While any report remains unresolved, a single controller-owned probe session checks one explicitly identified provider/model at a time with the neutral request `Reply OK.`. It uses a private state location outside managed checkouts, a deny-all probe agent, and native session, durable inbox and execution-log evidence to reconcile its persisted session and queued turn before any retry. When that synchronized execution log is exactly empty, which OpenCode 2.5.1 can leave for a completed probe, the turn is reconciled from the session's terminal fields and its newest message rows with the same identity, answer and error checks, and partial or conflicting evidence stays ambiguous. The controller's shared dispatch lock serializes paid CLI admission with quota-state updates, so concurrent workers cannot pass the same stale gate. The controller submits a due probe within seconds and otherwise polls every 60 seconds. After each confirmed unsuccessful probe (quota, another error or an interruption) it waits 1, 2, 4, 8 and then 10 minutes, with 10 minutes as the cap. New failure reports neither reset nor shorten the wait. Every new attempt uses a new session and turn, while an uncertain or still running attempt keeps its identity and is reconciled first, so at most one probe is outstanding. The failure count, next attempt time and probe identity are stored in `quota_probe` and survive a restart. A verified success resets the count. Route preflight and submit intent cover one generation of pending evidence. If a new report changes that generation during preflight, the controller rechecks the route before sending the prompt. Success clears only the generation the probe covered; other or newer reports remain blocked. Cleared reports are retained for deduplication but do not determine the scope of later probes.

The first AI failure of a project's root session costs the project nothing: no retry entry, no recovery attempt and no new root, because the outage may be shared. After the gate opens, the same root continues from its checkpoint. If that root fails again in a newly admitted run, the failure is treated as the project's own. The gate closes again for a new check, and the normal retry backoff and [same-root recovery budget](#execution-state-and-recovery) also apply. This stops a project-local fault from looping between a healthy probe and the same failing run.

Ambiguous session, inbox, model, or response evidence fails closed. For pending project reports, the probe compares its route with each reporting project's current OpenCode location. It checks provider and model overlays, the provider-facing deployment ID, and the selected connection (credential ID or environment variable name, not secret values). If the source is unknown, it checks all enabled projects without dropping any known source. A mismatch or unavailable project keeps the gate closed. Quota identity is the exact `(provider, model, variant)` of OpenCode's model ref, where an absent variant means `default`. The probe submits that exact variant, and a report clears only when the probe's session, assistant message and response carry the same triple; another variant's success never clears it. A present but malformed variant (non-string, empty or blank) is never attributed or probed. It sets a sticky fail-closed marker that no resolver or probe clears. Paid work stays blocked while it is recorded, so no new attempt is admitted to replace it; clearing it is an operator repair (see [TROUBLESHOOTING.md](TROUBLESHOOTING.md)).

Legacy cooldown records are never cleared on an elapsed deadline. For legacy and project reports without a model, the controller uses owned model evidence or reads the paid agent's model without a paid request. The fallback requires all enabled projects to resolve to the same unambiguous `(provider, model, variant)` identity (an absent variant is `default`), and that exact identity's probe must still succeed. Release decisions never use this paid-agent fallback. Their model comes from native decision evidence, otherwise the effective release model that release calls pass: `release_decision_model`, else the orchestrator role's model, else the managed default model, read at resolution time. If none is readable, the block remains unresolved.

The probe does not verify route equivalence with a standalone release-decision run or detect credential rotation within the same connection. It compares current project routes, not historical credentials. One successful probe shows only that its small request succeeded. The behavior is verified offline, not against a live provider.

## Agent obstacles

An agent that reports an obstacle does not suspend its task. The controller keeps the checkpoint (a clean run with no open PR instead hands off with a normal retry entry, so the same Issue becomes eligible again once its retry is due) and retries the same task with the generic backoff. The next run is told to continue the same task and to investigate an alternative authorized approach. Legacy parked or blocked records from earlier versions are migrated into this same recovery path. *Enforced by the controller; the agent's wording is prompt-directed.*

**Bounded exception: external dependency deferral (issue #185).** In the code phase, a final message whose last non-empty line is exactly one `AUTOCONTROLLER_TASK_DEFERRED: until=<UTC ISO-8601 with timezone, or unknown> reason=<one line>` line defers the task. The controller validates the line: a naive, unparsable, past or now deadline, or one more than 90 days ahead, becomes `unknown`. A known deadline is used exactly, even beyond `retry_max_seconds`; an unknown one uses the exponential backoff. The controller posts a system comment on the Issue or PR with the reason and resume time, then releases the settled execution and checkout and finishes the task with outcome `deferred`. When that hand-off is not safe (a repair obligation, a live marker, or dirty or unpushed work), the controller keeps ownership and the deferred retry (with `hold_settled`) blocks until it is due; the settled marker usually stays unreleased, so `status` shows RUNNING, and WAITING only once no marker remains. After a clean hand-off there is no checkpoint, so `status` shows the next selection or IDLE. In every case the Issue or PR comment and the controller log record the deferral. Either way the task stays unfinished and keeps blocking release. A deferral is never completion or approval, and no other agent text has this effect. When the retry is due, the task resumes the standard `code` workflow on the same PR and branch. *Enforced by the controller for the line's validation and effects; the agent's choice to emit it is prompt-directed.*

## Execution state and recovery

The controller derives each project's execution state from rows it already keeps in `state/controller.db`: the `tasks` checkpoint, the `executions` marker (a wrapper execution not yet released), `retries` and `task_recovery`. It stores no separate state machine. `config.json` remains the only desired configuration. The `status` command (`onboarding.py status`, from `lifecycle.status_lines`) shows it as `project NAME: state X`, next to the existing phase line. DISABLED is shown for leftover state only: the controller creates no worker for a disabled project.

| State | Entry | Exit |
| --- | --- | --- |
| DISABLED | The project entry in `config.json` has `enabled: false`. | `enabled` is set back to true. |
| RUNNING | An unreleased `executions` row exists and the runtime confirms the marker's session (or one of its descendants) is active (`session_active`). The marker alone is never enough. | The wrapper settles and the checkpoint moves on. |
| UNVERIFIED | An unreleased `executions` row exists but the runtime does not confirm activity (no answer, no live server, an unexpected answer, or the session is not listed). Shown instead of RUNNING, never green. | The runtime confirms the session, the wrapper settles, or recovery runs. |
| RECOVERING | An unreleased marker whose activity is not confirmed and that has a recorded backoff failure, a `task_recovery` row, or a `code`/`repair` retry. Also a `code` or `repair` checkpoint with a retry, a recovery row or a backoff failure and no marker. | A new PR or commit is made, or the task is retired to a fresh root. |
| RECOVERY_FAILED | Two or more failures of the checkpoint's non-deferred retry, or two or more backoff failures, with a next retry still in the future. The reason and the next retry are shown. A marker with confirmed activity whose retry time has already passed is RUNNING instead. | The retry passes and the task is admitted again, or the owner repairs the cause. |
| WAITING | A retry for the current checkpoint (or the selection key) has an `until` in the future, showing the next eligible time and a bounded reason. Or, a `code` or `repair` checkpoint is held only by the shared AI availability check (the `quota_*` tables block paid work); the status shows a fixed reason. | `until` passes, or the shared gate opens. The task then reconciles through the same gate. |
| VERIFYING | Checkpoint phase `ci`, `merge` or `postmerge`. No agent session runs in these phases. | Green required check and merge, then green main CI, completes the task. A failure moves it to `code` or `repair`. |
| DUE | Checkpoint phase `code` or `repair` with no retry, no shared AI block and no unreleased execution. Nothing is in flight; the next controller pass reconciles it. | The next controller pass runs it. |

**Controller and runtime health (issue #322).** `status` reports `health` for each process as `healthy`, `unhealthy` or `unknown`; only `healthy` is green. The controller is healthy when its process is live and its heartbeat, the mtime of `state/ready.json`, was refreshed within 300 s. The main loop refreshes it after each pass; the longest legitimate blocking step is about 40 s, so a stale heartbeat means the loop is not making progress. The runtime is healthy when its live server record exists and `/api/info` answers within 2 s. A runtime that is active but does not answer is `unhealthy`. Missing or unreadable evidence is `unknown`, never healthy. A runtime that the service manager restarted automatically within the last 24 hours is reported separately as `last_restart` (the activation time, with the restart count); it is not a health state and does not claim a cause.
| IDLE | No checkpoint. | A new Issue or Renovate PR is selected. |

*Enforced.* Decision order in `one_iteration` and `_cycle`: disabled projects get no worker; then drain and ownership checks; observe any owned pending execution; phase completion (`ci`, `merge`, `postmerge`); corrective action (`code` or `repair` after a failure); prerequisites (clean checkout, bootstrap, memory); execute the due checkpoint; then admit new work only when no task is open.

**AI availability.** While the shared AI availability gate is closed, a checkpoint in `ci`, `merge` or `postmerge` still reconciles through the retry gate, because no agent session can start there. [Untouched Renovate updates](#untouched-renovate-updates) also go on. `code`, `repair` and `selection` never start a paid run while blocked. Release verification is AI-free, so it finishes during a block when development work is open. *Enforced; the behaviour against a live provider is not verified.*

**Development phases.** `selection` picks an Issue, `code` implements it, `ci` waits for the required check and the review evidence, `merge` merges the exact head, `postmerge` waits for main CI, and `repair` fixes a red main. Only `code` and `repair` use the same-root recovery budget. *Enforced.*

**Prolonged CI wait assessment.** This applies to tasks with a checkpoint in `ci`, so not to an untouched Renovate update. When the required check of an open PR stays pending for an hour on one head SHA, the controller routes the task once to `code` with a bounded wait-assessment prompt (the wait start, cumulative elapsed time, check rows and earlier findings). Enforced by the controller: the clock starts per head and resets only on a new head or a finished check, a resolved check is re-read before any AI call, a closed AI availability gate defers the assessment, and a missing or ambiguous verdict is never approval. Prompt-directed: the agent classifies the wait and may re-run a stuck workflow, or repair CI/config through the normal fixer and oracle flow. The verdict only schedules the next step (`legitimate`/`remediated` return to `ci`, `blocked` hands off a neutral task for an hour). The assessment never merges, completes or fails the PR, and never bypasses checks. While a blocked-but-owned task waits for its retry, CI polling is deferred until the retry is due, and a gate that closes after routing to `code` defers polling until it opens. A hand-off keeps the wait clock, findings and growing backoff: when the subject is re-admitted, the new task starts in `ci` with that state (only if the newest finished row of the subject is the blocked hand-off and its PR is still open), and the `ci` gates decide the rest, so no code pass runs for an unchanged head. An Issue revisit still costs one selection pass per retry window. A verdict lost to a crash between agent completion and the transition save is recorded as "no valid verdict" (fail closed, reassessed in one hour).

**Release phases.** `release_prepare`, `release_qualify`, `release_approval` and `release_publish` run only when no development work is open. `release_verify` runs whenever a tag is already pushed and no checkpoint is active, since it cannot start while a development checkpoint owns the checkout. A failed verification is noticed and retried, and it never stops development. *Enforced.*

**Same-root budget and fresh root.** Two same-root attempts over unchanged evidence make the third retire the root. A new commit, a changed working tree or a phase change resets the count. *Enforced.* See the budget paragraph below.

**Rejection reason in the recovery prompt.** When the controller rejects a settled or stopped `code` or `repair` result, it names each unsatisfied check: detached HEAD, unfinished Git operation, dirty checkout, missing upstream or unpushed commits, no open linked PR, a draft PR, or Oracle evidence that was not accepted. The reason is stored first in the checkpoint's `review_feedback`, where it replaces the previous rejection, and it is put in the same-root recovery prompt. If the wrapper needs another turn in the same run, it reports its own live checkout check instead. A fresh root gets the reason in its work prompt only. An infrastructure failure while the evidence is checked, such as an unavailable review listing or a failed Git read, is not a rejection: it raises, keeps the checkpoint and starts no agent turn. *Enforced.* The controller never repairs or switches the checkout itself; the repair is prompt-directed.

**Unsafe checkout found in `ci`.** A task that already reached `ci` is checked there by the wrapper's read-only `--checkout-problem`, so a detached HEAD or an unfinished Git operation sends it to `code` with that reason. The wrapper starts a run on such a checkout only when the controller's `AUTONOMY_REPAIR_CHECKOUT` flag is set, which happens only when the owned checkpoint is in `code` or `repair` and owns a PR (Renovate's merge checkpoint included, once its PR is in `repair`). Any other checkpoint is refused on an unsafe checkout, including a task without a PR. The prompt names the problem first. A settled recovery turn that leaves the checkout unsafe takes the same retry backoff as a failed run. After a recovery timeout, a root that is verifiably stopped but whose checkout is unsafe keeps its marker (`--retire-timed-out-root` exits 3), the timeout request is dropped, and the same root continues with a turn that names the problem. Unreadable Git state in `ci` raises, starts no agent and keeps the phase. *Enforced.* The repair itself is prompt-directed.

**Agent obstacles never suspend or complete work.** Agent output that reports an obstacle, a failure or a success never changes the controller's state on its own, except the validated deferral line described under [Agent obstacles](#agent-obstacles), which defers and never completes. Completion needs deterministic evidence (see the enforced gates). *Enforced by the controller; the agent's wording is prompt-directed.*

**Legacy migration.** Parked and blocked holds from earlier versions are moved into the unified recovery path once, idempotently, and without AI or network calls. A restored checkpoint is checked once against GitHub before any agent pass: a closed Issue or a merged or closed linked PR drops it with a notice, and an ambiguous read fails closed. A restore needs a neutral checkout. An unusable parked copy is dropped so the Issue is eligible again. Legacy "release workflow disabled" repair Issues from earlier builds are reconciled once by `one_iteration`, after the quota gate and before any paid run, checkpoint cycle or selection, whatever the workflow state or the release setting. A quota-blocked pass returns before this step (except the AI-free `ci`, `merge` and `postmerge` reconciliation) and makes no GitHub call for it. A restored checkpoint for a closed legacy Issue is then dropped by the liveness check in the same pass, with no agent run. Only an open, non-PR `release-blocker` Issue with the exact workflow marker, the controller's numeric author id and the legacy disabled line matches. Each match is set to Done, closed with reason completed, then given one fixed comment. Matching uses the configured `release.blocker_label` and `release.workflow` at the time of the pass, so a legacy Issue created under a different label or workflow name is not reconciled and stays open; this is an accepted limit. A failed comment, like a failed close, aborts the iteration after the Issue is already closed, and the next pass writes the flag. A read, close or comment failure aborts the iteration with no selection or agent run; a completion flag in the project state directory is written only after a complete pass, so later passes skip the step. A genuinely broken workflow still gets its own repair Issue from the gate. *Enforced; tested offline in `tests/test_release_coordinator.py` (`ReleaseWorkflowReadiness`).*

**Recovery ownership.**

| Actor | Owns |
| --- | --- |
| Controller | Checkpoints, retries, the recovery budget, the quota gate, merges and release decisions. |
| OpenCode | The agent sessions it runs. The controller observes them through native state and never reads their prose as evidence. |
| GitHub | The PR, check and workflow state that gates every merge and release. |
| Agents | The code, reviews and PR content inside a session. They report, and they never decide completion. |

**Same-root recovery budget.** A recovery run counts as an attempt only when the wrapper admits its turn, which the controller sees as an increase of `resume_attempts` on the pending marker. Refused admissions, controller stops, drains and a root's first AI failure do not count (a repeated AI failure of the same root does, see [Shared AI availability recovery](#shared-ai-availability-recovery)), and an active root is never counted. The count is keyed by task, phase and an evidence signature made of the checkout HEAD and a digest of `git status --porcelain`, and is stored in the `task_recovery` table. Two admitted attempts over unchanged evidence make the next admission request a fresh root. If that retirement is refused, the budget's own flag and count are dropped, and the next admission continues the same root. A recovery timeout's request is handled the same way only when the refusal is the unsafe checkout (exit 3 in a recovery phase); other refusals keep the marker and the request for the next pass. A new commit, a changed working tree, a phase change to `ci` or a completed checkpoint clears the budget and any stale flag. A stopped root whose deterministic phase evidence is already complete is retired without a paid turn. *Enforced; tested in `tests/test_regressions.py` `SameRootRecoveryBudgetTests`.*

**Model stall recovery (issue #162).** While an owned pending execution runs, the controller watches OpenCode's native event stream (`GET /api/event`) for the owned root and its descendants, keeping timestamps and IDs only. A model request with no progress for OpenCode 2.5.1's native inactivity threshold (900 s for HTTP, 1800 s for WebSocket, or a longer explicit numeric transport timeout, plus one controller poll of grace so OpenCode's own timeout lands first) is recovered through the same stop, interrupt, re-observe, retire and retry tail as the deadline, with a stall reason. Progress from any owned session (including a waiting parent's subagent) resets the silence. The stream is trusted only while a line arrived within the last 60 s (heartbeats come every 15 s).

Foreground work is not visible in the SSE state after a reconnect, a first connect or a controller restart, so the wrapper's `--stall-snapshot` reads each owned session's durable log (requiring its synced watermark) and reports `busy` for an unmatched tool call, an unended shell, or an unended compaction. Any busy session, a missing or malformed busy map, a running or unknown non-subagent job, or a changed request after the snapshot prevents recovery. A disconnected or freshly reconnected stream also prevents recovery; the absolute deadline is unchanged and progress never extends it. The cheap gate considers every session with a stale open request, so a stalled subagent is seen even after its parent's step has ended. A silent but live stream is restarted. *Enforced by the controller and `opencode-project-safe.py --stall-snapshot`; tested offline in `tests/test_model_stall.py`, `tests/test_project_recovery.py` (`ModelStallRecoveryTests`, and `WrapperInterruptionTests` for the stop/drain guard during the kill wait) and `tests/test_e2e_active_sessions.py` `ModelStallSnapshotTests`. Live OpenCode stall timing is not verified.*

**Pending attempt deadline.** While an owned pending execution is observed as active or unresolved, the controller enforces `cycle_timeout_seconds` (or `selection_timeout_seconds` for selection) against its wall-clock start: the marker's `last_resume` when a recovery turn was admitted, else its `started` (refreshed when an unstarted allocation admits its first turn). Polling, restarts and adoption do not extend it. On expiry the controller stops the guard group, interrupts the owned execution, re-observes it (a settled result is left to reconciliation), retires the root and retries the same task with backoff. A missing start, or any unverified step, fails closed: the checkpoint and marker are kept and no new work starts; a failed step uses the worker's existing exponential backoff, so the interrupt is not retried inside that window. A stopped (inactive, not settled) pending root is not deadline-checked here: it goes through recovery, and an admitted recovery turn is a new attempt with its own budget. A runtime crash during a subagent turn is covered for one fixer turn by service-mode restart continuity (issue #323), and the remaining limits are listed in [VALIDATION.md](VALIDATION.md#current-known-limitations). *Enforced by the controller; tested in `tests/test_e2e_active_sessions.py` `PendingDeadlineTests` and `tests/test_project_recovery.py` `PendingDeadlineUnitTests`. Not verified against a live OpenCode server.*

## State storage

All controller state lives in one SQLite database, `state/controller.db` (mode 0600; `state/` is 0700). `storage.py` is its public interface and callers import only that module (see [Storage modules](#storage-modules)). Callers use typed operations: reads go through `Store`, and writes go through `with store.write() as tx:`, which runs one `BEGIN IMMEDIATE` transaction per call. Connections are per thread and use `foreign_keys=ON`, `synchronous=FULL`, `busy_timeout=5000` and `journal_mode=WAL`. Read-only opens (`status`, `doctor`, `remove` checks) use a `mode=ro` URI and never migrate or write. *Enforced.*

### Controller modules

`autonomy-controller.py` is the entry point. It keeps the command line, the controller lock, startup, activation, the failed-boot interruption and shutdown, and it re-exports the few names that `onboarding.py`, `lifecycle_release.py` and `management.py` load from it by path. The `controller_*.py` parts beside it hold the rest, one concern each. The module-level imports between parts have no cycles, no part imports the entry point, and every part is loaded when the entry point loads, so a running controller never picks up a part from a newer release. Parts ship before the entry point, each after the parts it imports. Cross-module use is module-qualified (`controller_github.gh_json(...)`), so a patch targets the module that owns a name; patching a re-exported name on the entry point does not change the controller.

Each `ProjectWorker` builds one object per concern and passes it the objects it needs in its constructor. They share one `WorkerState`, which opens the project's `Store` on first use. No component holds a reference to `ProjectWorker`.

| Module | Responsibility |
| --- | --- |
| `controller_base.py` | The logger, common paths, the error types and private JSON files |
| `controller_github.py` | `gh` calls, the Project board, and issue, pull request, CI, tag and release reads |
| `controller_protocol.py` | The prompts the controller sends and the strict parsing of agent answers |
| `controller_config.py` | `config.json` validation, the OpenCode executable and the one-time OMO role import |
| `controller_quota.py` | Shared AI availability: the quota tick, the production gate and the release model identity |
| `controller_activation.py` | lifecycle.lock, the drain handshake and the readiness marker of the running controller |
| `controller_state.py` | `WorkerState`: identity, configuration, checkpoint, retries, notices and pauses of one project |
| `controller_checkout.py` | `Checkout`: neutrality, unpushed work, the commit hook and cleanup |
| `controller_stall.py` | `StallWatch`: detection of a stalled model request |
| `controller_recovery.py` | `RecoveryBudget`: progress evidence, attempt count and fresh-root requests of one owned task |
| `controller_recovery_request.py` | `RecoveryMailbox` and `RecoveryRequests`: the operator recovery request file and its processing |
| `controller_execution.py` | `Execution`: start, observation, interruption and retirement of the owned agent execution |
| `controller_gates.py` | `Gates`: code, review, clarification, Renovate and CI evidence for one owned pull request |
| `controller_standard.py` | `StandardUpgrades`: Golden Standard version comparison and the single upgrade Issue |
| `controller_tasks.py` | `Tasks`: start, defer, restore, migrate and complete an owned task |
| `controller_selection.py` | `Selection`: the Issue snapshot, the choice, blockers and authorized replies |
| `controller_release_decision.py` | `ReleaseDecision`: tool-free release model runs and the parsed answer |
| `controller_release_facts.py` | `ReleaseFacts`: the baseline release, unreleased pull requests and their attribution |
| `controller_release_workflow.py` | `ReleaseWorkflow`: the state of the release workflow and the repair Issues for a broken one |
| `controller_release_ticket.py` | `ReleaseTicket`: discovery, creation, admission, holds and stored state of the coordinator Issue |
| `controller_release_publication.py` | `ReleasePublication`: tag and notes, qualification, approval, publication and verification |
| `controller_release.py` | `ReleaseCoordinator`: when a release is due and which phase runs next |
| `controller_worker.py` | `ProjectWorker`: wires the components, one iteration of work and the pause between iterations |

### Guard modules

`opencode-project-safe.py` keeps the CLI and the guarded run. Its guard logic is split into `guard_*.py` modules beside it, in dependency order: a module imports only the modules above it, and no module imports the wrapper. Cross-module use is module-qualified (`guard_api.opencode_api(...)`), so a patch targets the module that owns a name. `guard_api` reads `AUTONOMY_*` once at import, so the modules are loaded only by the wrapper's own process, beside the wrapper file.

| Module | Responsibility |
| --- | --- |
| `guard_api.py` | Environment-bound paths, the managed launcher call, the V2 service check and the pinned version |
| `guard_sessions.py` | Active and root sessions, the owned tree of one root (children, jobs, inbox) |
| `guard_checkout.py` | Ready-checkout checks and the repair problem a controller-allowed run may fix first |
| `guard_marker.py` | The pending execution marker: boot id, previous-guard liveness, persistence |
| `guard_admission.py` | Native agent verification, paid-quota admission, the quota evidence check |
| `guard_settlement.py` | Waiting for quiet sessions, native execution state, quota evidence, and the pending root's active/unresolved/unstarted/settled/stopped state |
| `guard_recovery.py` | The same-root recovery turn, its nonce, and the cycle that may resume |
| `guard_pending.py` | Pending lifecycle: checkpoint, guard check, clearing, interrupting owned sessions, retiring, release |
| `guard_reviews.py` | Oracle review evidence for `--oracle-reviews`: every oracle child of the exact root, with a per-tree result; the controller decides |

### Lifecycle modules

`lifecycle.py` is the only module callers import. It keeps the managed `update` and `rollback` entry points and their locked bodies, and re-exports the names outside callers use. The `lifecycle_*.py` parts hold the rest, one concern each. Parts call each other module-qualified (`lifecycle_service.stop_service(...)`), never with `from lifecycle_x import`, and no part imports `lifecycle` at module level, so the module-level graph has no cycles. Three function-level imports reach back into the family: `lifecycle_diagnostics` imports `management` (which imports `lifecycle` at module level), `lifecycle_engram` imports `memory` (which imports `lifecycle` inside a function) and `lifecycle_release` imports `managed_runtime` (which imports `lifecycle` inside a function). Each part's own imports are shipped before it, and `lifecycle.py` and `onboarding.py` ship after every part. The parts import eagerly at module level, so an update that replaces the program files never leaves a half-loaded set. *Enforced* (`LifecycleModuleContractTests` in `tests/test_repository_contracts.py`).

| Module | Responsibility |
| --- | --- |
| `lifecycle_base.py` | Agent guard, confirmation, checkout refusal, the lock helpers (`locked`, `operation`: lifecycle.lock and onboarding.lock together), the pending-transition refusal and atomic, private file writes |
| `lifecycle_liveness.py` | Guard liveness and process ownership reads (read-only `/proc` scans) |
| `lifecycle_database.py` | Opening the controller store for read, the controller.db gate (schema check), the role write (`write_role`), the non-blocking lock check and the fresh database build |
| `lifecycle_program.py` | Program-file install and prune, limited to the names of a validated program set |
| `lifecycle_projects.py` | Read-only project and store views; canonical repository names |
| `lifecycle_release.py` | Release acquisition and checks: GitHub download, archive verification and extraction, staging, runtime package install and prune, the web venv; the install root (`ROOT`) and `controller()`. Stages only; it does not switch the live program files |
| `lifecycle_service.py` | The runtime and controller units: systemctl wrappers, the drain handshake, health checks and readiness |
| `lifecycle_snapshot.py` | The rollback snapshot: taking it, committing the swap, and aborting it |
| `lifecycle_legacy.py` | Legacy V1.1 session retirement requests and their marker |
| `lifecycle_project_recovery.py` | Project recovery submission and its request files |
| `lifecycle_engram.py` | Engram backend diagnostics |
| `lifecycle_units.py` | Unit links, the web unit, daemon reload and unit retirement |
| `lifecycle_diagnostics.py` | The `status` and `doctor` reports |
| `lifecycle_removal.py` | `remove` and `uninstall`; a forced `remove` interrupts the project's owned session through the wrapper before the runtime stops (#328) |
| `lifecycle_transition.py` | The transition record, the update and rollback sequences, and recovery |

Locks: `lifecycle_base.operation` takes lifecycle.lock (blocking) and onboarding.lock (non-blocking). Its callers are `lifecycle.update` and `rollback`, `lifecycle_transition.recover`, `lifecycle_removal.remove` and `uninstall`, and the onboarding apply. `lifecycle_database._create_fresh_database`, reached from `open_current_store` and so from `write_role` when controller.db is missing, takes lifecycle.lock without blocking. `_lifecycle_lock_held` is a momentary shared non-blocking probe that never creates the file; `lifecycle_database`, `lifecycle_diagnostics`, `lifecycle_service` and `management` use it to refuse or report while an operation holds the lock.

### Storage modules

| Module | Responsibility |
| --- | --- |
| `storage.py` | Public interface: `SCHEMA_READ_WRITE` and the version gate (`connect`), `Store` (per-thread connections and the one write transaction), create, migrate, activate and dry run, the transition gate. Re-exports the public names of the parts |
| `storage_connection.py` | Storage errors, database location, connection pragmas, and the `Reads` and `Writes` bases |
| `storage_schema.py` | Closed value sets, the DDL of every schema version, `SCHEMA_VERSION` and the migration runner |
| `storage_projects.py` | Projects, notices, worker backoff, runtime flags, memory grants and counters |
| `storage_tasks.py` | Checkpoints and review evidence, parked tasks, retries, Issue blockers, recovery |
| `storage_executions.py` | Executions and the wrapper's pending marker |
| `storage_releases.py` | Release coordinator, evidence and scope, decision, release caches |
| `storage_quota.py` | AI quota state and GitHub budget snapshots |
| `storage_models.py` | Role models and the model catalog |
| `storage_transaction.py` | `Tx`: the write operations of every domain on one connection, and pruning across domains |
| `storage_import.py` | Import of the v1.0.0 / main JSON files into an open `Tx`, and their retirement |

Imports go one way: `storage.py` imports the parts, and no part imports `storage.py`. The domain modules do not import each other. They hold operations, not transactions: `Store` inherits every domain's reads and `Tx` every domain's writes, so one `with store.write() as tx:` still covers changes to several domains atomically. *Enforced* (`tests/test_repository_contracts.py`). `SCHEMA_READ_WRITE` must stay a literal in `storage.py`, because `lifecycle_database` reads it from a target release's file with `ast` without importing it. In the program list the parts come before `storage.py`, so an interrupted copy never leaves a new `storage.py` without them.

The schema version (currently 8, which added the model quota retirement columns) is recorded in `PRAGMA user_version`. Migrations are an ordered list, each applied in its own transaction together with its `user_version` bump. A database whose version is not in `SCHEMA_READ_WRITE` is refused, never recreated or cleared.

Schema 3 adds `retries.deferred`: a structured flag, not text, that marks a retry entry as an external dependency reported by the agent (issue #185). A completed agent run ends with the one line `AUTOCONTROLLER_TASK_DEFERRED: until=<UTC ISO-8601 or unknown> reason=<one line>`, the last non-empty line of its final message. The controller then posts a system comment on the Issue (or the Renovate PR) and, when the hand-off is safe, releases the settled marker and checkout and finishes the task with outcome `deferred` (otherwise it keeps ownership; see [Agent obstacles](#agent-obstacles)). The retry blocks selection and release until `until` exactly; an unknown or out-of-range deadline uses the exponential backoff. When due, the task resumes the standard `code` workflow on the same PR and branch.

Schema 5 adds `quota_probe.failures`: the number of consecutive unsuccessful availability probes, which selects the next retry delay (issue #152).

Schema 7 adds the nullable `project_runtime.standard_issue` and `project_runtime.standard_target` columns (issue #129): the project's upgrade Issue and the version it targets. They are separate from the `bootstrap_*` proof.

Schema 8 adds `quota_models.retired_generation`, `retired_reason` and `retired_at` (issue #306). A model block whose model the effective configuration no longer requires is retired at the generation the coordinator snapshotted, with the fixed reason `required-models-excluded`. The retirement is kept apart from `cleared`, so it is never a probe success. Retirement only applies while no legacy or unresolved block exists.

Schema 6 adds the `issue_blockers` table and the nullable `tasks.selection_snapshot` column (issue #150). The snapshot holds the reply cursor and a digest of each actionable Issue's facts, taken before each selector run.

| Table | Contents | Written by |
| --- | --- | --- |
| `meta` | Singleton: schema version, origin (`fresh` or `v1-json`), activation time, import counts | activation (`storage.activate`) |
| `projects` | One row per configured project: name, repo, checkout, board; `removed_at` when retired | config sync at activation and startup; `remove` |
| `tasks` | The task checkpoint: kind, number, phase, PR, ready/merge SHAs, review, bootstrap and CI-wait fields (`ci_wait_sha`, `ci_wait_since`, `ci_assess_after`, `ci_assessing`, `ci_wait_findings`), and the selection snapshot (`selection_snapshot`, schema 6) | controller (`save_checkpoint`, `finish_task`) |
| `task_evidence` | Oracle review evidence per task (`review`, `review_negative`) | controller (review gate) |
| `retries` | Retry and backoff per subject (`selection`, `issue`, `renovate`, `maintenance`, `release`) | controller (`set_retry`, `clear_retry`) |
| `task_recovery` | Same-root recovery budget and fresh-root flag per task | controller (`set_recovery`, `clear_recovery`) |
| `executions` | Wrapper execution marker per project: title, session, status, resume attempts | wrapper and controller (`create_marker`, `replace_marker`, `release_marker`) |
| `memory_grants` | Per-project memory grant: token, budgets, returned identities | memory CLI and controller (`set_memory_grant`) |
| `project_runtime` | Project backoff, unsafe process group, bootstrap, standard upgrade and selector fields | controller (`set_runtime`, `set_backoff`) |
| `issue_blockers` | Human-input blocker per Issue (schema 6): awaiting flag, blocker and needed text, nonce, published nonce, Issue facts digest and reply cursor (both initially from the selection snapshot), controller comment IDs | controller (`save_blocker`, `clear_blocker`, `prune_blockers`) |
| `notices` | Last notice per project and key | controller (`set_notice`) |
| `releases` | Release coordinator: type, phase, candidate, tag, notes | controller (`save_release`, `finish_release`) |
| `release_scope`, `release_evidence` | Release PR scope; qualification, approval-request and attribution evidence | controller (`save_release`) |
| `release_decisions`, `release_cache` | Release decision and reconstructible facts/PR caches | controller (`set_decision`, `clear_decision`, `set_cache`) |
| `quota_*` | Shared AI availability gate: models, pending sources, identities, reports, seen fingerprints, the neutral probe with its consecutive failure count (`quota_probe`) and the imported legacy cooldown (`quota_legacy`) | `ai_quota.py` (`save_quota`) under the admission lock |
| `github_budget`, `github_resources`, `github_cooldowns`, `github_failures`, `github_usage` | GitHub API budget snapshot, rate-limit observations, cooldowns, failure counts and hourly call counters | `github_api.py` (`save_budget`) |
| `memory_counters` | Memory operational counters (the `.prom` text files stay files) | memory CLI (`add_memory_counters`) |

Some values stay outside the database by design: `config.json`, lock files, `state/drain.request`, `state/drain.ready`, `state/ready.json`, the Engram runtime files under `state/memory/` (`active.json`, `failure`, `health.json`), logs, `*.prom` files, and the install-level files under `rollback/` and `updates/`.

There are no JSON fallbacks and no dual writes. Retired per-file state is not read after activation. Before activation, the only pre-database reads of legacy files are the one-time import and the lifecycle's pre-activation removal guard (see [OPERATIONS.md](OPERATIONS.md#cutover-from-v100-json-state)).

## Release automation

Releases use native, tag-triggered workflows. The controller and the owner publish releases. Agents never create tags or releases. The controller never creates a GitHub Release itself: the tag starts `release.yml`, which publishes it.

- **Decision, without AI on idle polls.** When no engineering work is open, the controller collects GitHub facts for the release baseline: unreleased merged PRs, verified Renovate PRs, the comparison with the baseline tag and verified advisories. Python gates decide which types are allowed (`NO_RELEASE`, `FEATURE`, `HOTFIX`, `MAINTENANCE`). One AI call chooses among the allowed types only when a release is due, and the answer is cached per facts snapshot. A refused or malformed answer is never published.
- **One coordinator.** A due release is one GitHub Issue titled `Release coordination: <type> release`, carrying a hidden marker. Only the controller's own account adopts it. Only one coordinator exists at a time. A pending feature release absorbs new scope by requalifying on the new `main`, never by starting a second release. Engineering work continues while it waits. Its phases (prepare, qualify, approval, publish, verify) are persisted in the `releases` table of `state/controller.db`. Open engineering work holds every phase except verify: once the tag is pushed, verify finishes without waiting for that work and makes no AI call. Verify never reopens the coordinator; it persists completion only after the Issue is closed as completed and its Project item is Done.
- **Version.** `HOTFIX` and `MAINTENANCE` take the next patch of the baseline tag. `FEATURE` uses `release.target_version` when it is the next minor or major of the baseline. Otherwise one AI call proposes the version.
- **Workflow readiness.** When a release is due, before any coordinator, approval request or tag, the controller checks the native release workflow (`release.workflow`, default `release.yml`): it must be active, present at the candidate commit and have a `push` trigger. This is a conservative text heuristic; it does not parse YAML or verify the tag filter. A definitive failure opens one `release-blocker` repair Issue (deduplicated by marker and the viewer's numeric id) and holds the release. A `disabled_*` workflow state opens no Issue: release waits, a stable notice is shown, and the gate is re-evaluated on every pass, so release proceeds once the owner re-enables the workflow. A legacy disabled-workflow Issue from an earlier build is closed by the one-time reconciliation in `one_iteration` (see legacy migration). A missing file or a `deleted` state is fixed by a pull request that restores the file. A transient or unreadable answer only waits. An existing coordinator resumes after the repair merges and main moves; otherwise the next due release starts normally. Publish re-checks readiness only after its crash-recovery check, so a tag already pushed at the candidate still reaches verify.
- **Qualification (feature only).** The candidate needs a successful `required` push run on the exact commit and, where configured, a successful run of the qualification workflow with all of its jobs. The default is `vm-lifecycle.yml` with its four VM jobs, and only in AutoController's own repository. A failed qualification run is never re-dispatched for the same commit: the controller opens one `release-blocker` repair Issue and waits for `main` to change. When the newest successful run has a complete, verified job listing that lacks a configured job name, the controller posts one deduplicated comment on the release coordination Issue; qualification and approval gates are unchanged.
- **Approval (feature only).** The controller posts one request on the coordinator for the candidate commit. An approval counts only when it is a new, unedited comment from the controller's authenticated account, identified by numeric id, with the exact body. A change of `main` invalidates the request, and a fresh one is posted on the same coordinator. See [SECURITY.md](SECURITY.md#release-approval).
- **Publication.** Before tagging, the controller re-checks the candidate: `main` is unchanged, main CI is green, and no admitted Project work is open (the same open-work check as earlier phases, run immediately before these re-checks). Issue labels do not gate the tag. It then pushes one annotated tag on the candidate commit, whose message is the release notes: AI-authored from the bundled `skills/github-release/SKILL.md` and bounded evidence, then validated by the controller (title, compare link, no level-1 heading, an introduction, scope PR references, advisories, and links and images limited to the supplied evidence). Invalid or failed notes are never tagged: the coordinator waits under `release:0` backoff. An existing tag is never moved. A tag at another commit stops the coordinator.
- **Verification.** `release.yml` re-qualifies the tag, builds the reproducible archives, and publishes a draft that is checked before it becomes public. The controller waits for that GitHub Release and checks its `required_assets`. It never creates the release itself. If the native release run for the pushed tag and its commit is confirmed failed (completed with failure, timed out, startup failure or cancelled, as the newest attempt), verify admits one `release-blocker` repair Issue that links the run. Pending or unreadable runs are not failures and only wait. The coordinator resumes at the next free patch tag only after main has moved and that repair Issue's Project item is terminal. A successful re-run of the failed workflow completes verification on the original tag instead. The failed tag is never moved or deleted.
- **Pass cadence.** A release pass that advances the coordinator to its next phase is followed by a short `post_cycle_seconds` pause, and a wait on required or qualification CI, publish rechecks or the native release polls at `ci_poll_seconds`. Waiting for owner approval, any step back (for example a reset to prepare), and an idle or completed release use the normal idle interval.
- **Maintenance cadence.** - **Waiting coordinators.** While a technical coordinator waits, a `NO_RELEASE` answer keeps it open with no Issue writes, and a later answer that passes the gate may switch between `HOTFIX` and `MAINTENANCE`. Admitted work that does not change `main` does not invalidate an approval request. A permanently non-actionable Backlog item holds every release.
- **Maintenance cadence.** A `MAINTENANCE` release is due when a baseline release exists, at least `maintenance_days` have passed since it, and at least `maintenance_min_renovate_prs` verified Renovate PRs are unreleased. Any unreleased change that is not such a PR, including a direct commit, blocks it. At publish, a technical release is refused unless every commit from the baseline to the candidate is attributed to a verified unreleased Renovate PR.

The controller enforces the approval, open-work, main-CI and tag gates above. The tag workflow enforces only technical checks once the tag is pushed. Whether the published assets are correct depends on the release workflow and its checks.

Verification also reads the published release body. It completes when the body references every PR that the tagged notes reference (`#N` or `/pull/N`, so GitHub's generated style and the controller's style both count). The notes are not required to cover every release PR; verification checks only the PRs they name. An empty or placeholder body is replaced once with the notes. A meaningful body that lacks some PR references gets only the missing note lines appended once, after its existing text. A meaningful body is never overwritten. A body still incomplete after that one repair waits with a warning. Repairs never create or delete a release and never move a tag. The native publish job refuses a lightweight tag or an empty or placeholder message before creating a draft.

## DCO sign-off

AutoController-managed commits follow the [Developer Certificate of Origin 1.1](https://developercertificate.org/) with a `Signed-off-by` trailer. The trailer is a declaration by the configured Git identity, not a cryptographic signature. The controller never invents a sign-off for anyone else and never rewrites history. *Enforced in the controller for the cases below; the agent's own `git commit -s` is prompt-directed.*

- **Operator identity.** The controller reads the checkout's committer identity with `git -c user.useConfigOnly=true var GIT_COMMITTER_IDENT`, so Git never guesses an email from the host name. Environment variables override config, as they do for Git itself. A missing identity stops the run before an agent starts, and it stops a squash or merge before the merge call. Rebase merges need no identity. `onboarding.py` sets `user.name` and `user.email` locally in the managed checkout from the authenticated GitHub account; the running controller never changes them.
- **Commit hook.** Before each agent run, the controller installs or refreshes a managed `prepare-commit-msg` hook in the checkout. The hook adds the operator's `Signed-off-by` to the agent's commits, including `--no-verify`, amend, merge, cherry-pick and default local rebase commits, without duplicating an existing identical trailer. Git does not run it for `git am` or `git rebase --apply`; a squash or merge still adds the operator's sign-off for those. When the agent replays someone else's commit, the author's sign-offs stay and the operator's is added, because the operator passes that commit on. It fails the commit when no identity is configured. A foreign hook, or a `core.hooksPath` setting, is never overwritten or chained; the controller logs a `dco-hook-skipped` notice and the agent relies on `git commit -s`.
- **Squash merge.** The message is GitHub's default body, then every `Signed-off-by` from the PR's commits in their original order, then the operator's, which is added once. The body reaches `gh pr merge` on stdin (`--body-file -`), never on the command line. The PR's commit list must contain its exact head, and a PR with 250 or more commits is refused because the list may be truncated. Nothing is merged on either failure.
- **Merge commit.** GitHub's default body plus the operator's `Signed-off-by`. The PR's own commits keep their sign-offs.
- **Rebase merge.** No body is sent and no operator identity is needed. GitHub replays the commits with their messages unchanged, so each commit keeps its own sign-offs and no operator sign-off is added. Adding one would mean rewriting external commits, which the controller does not do. Use `squash` or `merge` where every merge must carry the operator's sign-off.
- **Unchanged.** Review evidence, required CI, exact-head merge protection and release authorization do not depend on sign-offs, and no history is rewritten.

## Where to go next

- Memory design: [MEMORY.md](MEMORY.md).
- Trust boundaries and threats: [SECURITY.md](SECURITY.md).
- Configuration keys: [CONFIGURATION.md](CONFIGURATION.md).
- Release-readiness evidence: [VALIDATION.md](VALIDATION.md).
