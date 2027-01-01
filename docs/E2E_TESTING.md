# End-to-end acceptance testing

Status:

- **The offline E2E suite is implemented and passes.** It is automated and runs
  in `scripts/offline-tests.sh`. It exercises the real `autonomy-controller.py`
  `ProjectWorker` against stand-ins for GitHub, the agent wrapper and the
  Engram service. Nothing in it touches a live service.

This document maps each Issue #4 acceptance area to what the offline suite runs,
what it simulates, and what has been verified against an actual service (nothing).

## What runs, and how

Run the whole offline suite (the required entry point; an OpenCode agent runs it only after oracle approval, see `docs/DEVELOPMENT.md`):

```sh
bash scripts/offline-tests.sh
```

With no argument it runs every group concurrently, each through this same runner (`TEST_JOBS`, see `docs/DEVELOPMENT.md`). Each group run, like a single-group run, uses an isolated temporary
`HOME`, no credentials and blocking shims for `gh`, `opencode`, `systemctl`,
`loginctl`, `sudo`, `curl` and `engram`.

Every test module removes the ambient `AUTOCONTROLLER_*`, `AUTONOMY_*`, `OPENCODE_*`, `OPENCODE` and
`ENGRAM_*` variables from the test process before any project import (`tests/isolation.py`, imported by
every `tests/test_*.py`; issue #303). This covers dotted runs (`python3 -m unittest tests.<module>[.Class.test]`,
which also loads `tests/__init__.py`), discover mode and script mode (`python3 tests/test_x.py`). Test
subprocesses therefore never inherit an installed runtime or controller database from the shell that started
them. Without the shims in `scripts/offline-tests.sh`, a bare run does not block `gh` or `opencode`, so use a
temporary `HOME` and `GIT_CONFIG_GLOBAL=/dev/null`:

```sh
H=$(mktemp -d /tmp/e2e-home-XXXX)
env HOME="$H" GIT_CONFIG_GLOBAL=/dev/null python3 -m unittest discover -s tests -p test_e2e_controller.py
rm -rf -- "$H"
```

| Module | Role |
| --- | --- |
| `tests/test_e2e_controller.py` | 46 scenario, guard and hardening tests driving the real `ProjectWorker`; the default World runs the scripted agent double as the wrapper |
| `tests/test_e2e_real_wrapper.py` | Tests driving the controller through the **real safe wrapper** `opencode-project-safe.py` (happy path with one resume and one exact-SHA merge, learning-instruction routing, native typed quota through the shared probe, pending-observation settling) |
| `tests/test_e2e_memory_cli.py` | 15 tests running the **real `memory.cli()`** in a subprocess (refusals, stdin caps, failure marker, memory_counters table, dead-backend marker) and the Engram backend identity probe |
| `tests/test_e2e_settled_completion.py` (38 tests) and `tests/test_e2e_settled_unsafe_and_rejection.py` (25 tests: `RejectionReasonTests`, `UnsafeCheckoutRecoveryTests`, #256, #258, #260) | (issue #49; issue #258 unsafe-checkout recovery in `UnsafeCheckoutRecoveryTests`) through the real wrapper and real controller: a clean code run or selection skips the reconciliation turn and is released only after the controller's own evidence check; every unverified case (pending or late descendant, failed or non-`stop` root, missing or draft PR, selection without a decision, API outage during the probe, crash-left settled marker) reconciles the same root once; a selection that leaves the checkout dirty keeps its settled marker and the next pass applies its decision in one recovery turn; a selection that leaves the checkout detached keeps the marker, and each recovery turn the wrapper refuses to release ("Repository is not ready after recovery") is spaced by the exponential retry backoff, but its number is not bounded: turns continue until an operator switches the checkout back to the base branch (a selection has no task branch); an evidence-check failure keeps the marker with no resume; a branch without an upstream fails closed into one same-root reconciliation; `--release-settled` refusals; memory-grant cleanup; a selection recovery turn keeps its settled marker, so its human-input blocker is posted once, and one without a decision is backed off (issue #150). Described in the "Settled completion fast path" row below |
| `tests/test_controller_candidate.py`, `tests/test_lifecycle_v1_updater.py` | Not E2E-harness modules. Candidate-mode activation and the real v1.0.0 updater (see [VALIDATION.md](VALIDATION.md)). The E2E suite runs against the activated `controller.db` in its private state directory. |
| `tests/e2e_world.py` | Disposable world: temp state, bare remotes, real git clones, transport patch, memory socket guard, external-access guard. `World(tmp, real_wrapper=True)` selects the real wrapper; `E2E_ENGRAM_BINARY` selects the Engram binary |
| `tests/e2e_github.py` | Stateful, multi-repo, thread-safe **GitHub service double** patched at the `gh` argv level (in `controller_github.py`) |
| `tests/e2e_agent.py` | **Scripted step engine** (`perform_step`), shared by the scripted wrapper double and the fake OpenCode. Learning operations go through the real `memory.cli()` launcher |
| `tests/e2e_real_wrapper.py` | Launcher that loads `opencode-project-safe.py` by path and runs its `main()`. Only timing is shortened: `QUIET_SECONDS=0` and `time.sleep` capped at 0.05 s. The `--interrupt-owned` drain deadline (`INTERRUPT_DRAIN_SECONDS`) stays the product's 30 s, so every test that expects a drain to succeed keeps it. Only a test that expects the drain to fail sets `AUTONOMY_E2E_SHORT_DRAIN`, which makes the deadline 2 s and keeps that failure fast |
| `tests/e2e_opencode.py` | **Fake OpenCode V2 CLI** used only by the real wrapper: `api` discovery, session list/get, interrupt, `run --title`, `run --session`, and a stateful active-session model (owned root, nested descendants, foreign roots, poll-driven lifetimes, interrupts, persisted API faults). Unmodelled forms exit 97 |
| `tests/test_e2e_active_sessions.py` | 45 tests on the real wrapper and real controller for owned-root adoption, pending-attempt deadlines (`PendingDeadlineTests`, issue #163), descendant settling, interruption and restart, foreign and ambiguous refusal, API outage and `--interrupt-owned` (including the forced-removal helper's call, #328). Described in the "Wrapper active-session paths" row below |
| `tests/e2e_memory_cli.py` | Launcher that imports `memory` from the repository root and calls the real `memory.cli()`. Only `memory.ROOT` and `memory.socket_path` are redirected; it refuses an unset socket or one under `/run/user/` |
| `tests/e2e_engram_standin.py` | **Engram stand-in** (not upstream Engram; the default backend): a SQLite-backed HTTP-over-Unix-socket server launched via the real `memory.Runtime.start_process` |

Every E2E test runs against a private temporary state directory. The memory
socket is replaced for the whole test by a path under a 0700 temp directory.
`E2EBase` also refuses, at the socket layer, any `connect` to a path under
`/run/user/`, and refuses any `urllib.request.urlopen` call (every network fetch
in the offline suite). `memory.py` has no download or latest-release path at all,
so there is nothing to refuse there. Both guards are asserted by
`MemorySocketGuardTests`, which also asserts that `Runtime.download` and
`Runtime.latest` no longer exist.

Incident during development of this PR: a test helper connected once (connect
only, no request) to the production socket path
`/run/user/<uid>/autocontroller-memory/engram.sock`. It was fixed by patching the
memory socket path to a private 0700 directory for every E2E test
(`guard_memory_socket`), and by refusing at the socket layer any `connect` to a
`/run/user/` AF_UNIX path (`guard_external_access`). Tripwires that keep this
from recurring: `MemorySocketGuardTests` asserts the resolved socket path is
private, that a `connect` to `/run/user/<current uid>/...` raises before any I/O,
that `urllib.request.urlopen` is refused and that `Runtime.download`/`Runtime.latest` are absent, and that the agent's memory double refuses a
missing or `/run/user/` socket. The probe paths are built from `os.getuid()`, so
the tripwire also fires under a UID other than the developer's.

## Scenario to test mapping

Each Issue #4 scenario, the tests that cover it, and what is simulated.

| Scenario | Tests (`tests/test_e2e_controller.py`) | Simulated (service double) |
| --- | --- | --- |
| 1. Scheduler happy path | `SchedulerHappyPathTests.test_renovate_first_then_backlog_issue_with_exact_sha_merge`; `SchedulerHappyPathTests.test_native_omo_contract_in_every_coding_prompt` | GitHub (PRs, Issues, Project, checks, merge), agent session |
| 2. Review and CI gate | `ReviewAndCiGateTests.test_draft_pending_and_failed_ci_block_merge_until_exact_green_head_then_main_red_repairs` | GitHub checks and main-branch runs |
| Issue #230. Untouched Renovate updates | `RenovateDeterministicMergeTests` (27 tests): zero-agent merge at the verified SHA, waits, provenance, head change, protection, quota block, lost response, red main, bounded CI hold before backlog selection (issue #340), a CI hold renewed by each successful delivery and expiring 30 minutes after the last one, a window restarted only by a delivery, a window with no completed scan not restarted at its end, an expired window dropped by an idle poll with nothing pending, and kept by an idle or empty-backlog poll with a PR pending (issue #358) | GitHub PR commits with signature data, checks, merge state and main-branch runs. The live commit data of the Renovate App is not verified by tests |
| 3. Recurring known failure, lessons, backoff | `KnownFailureRecurrenceTests.test_recurring_failure_reuses_lesson_and_shared_promotion_needs_independent_repo`; `KnownFailureRecurrenceTests.test_same_repo_task_cannot_reach_shared_copy_so_no_same_repo_shared_promotion`; `CiFailureBackoffTests.test_repeated_required_ci_failure_backs_off_across_restarts_then_retries_once` | Engram stand-in; required-CI failure; persisted `retries` rows in `state/controller.db` across restarts |
| 4. Concurrent projects and memory scope | `ConcurrentProjectsTests.test_two_projects_keep_separate_checkpoints_and_never_cross_merge`; `MemoryScopeTests.test_local_lesson_never_reaches_another_repo_and_budgets_hold`; `MemoryScopeTests.test_byte_budget_is_what_empties_the_search_once_the_grant_is_spent`; `MemoryScopeTests.test_each_repo_grant_only_sees_its_own_local_scope` | Two projects on threads; Engram stand-in; per-grant byte and query budgets |
| 5. Idle board and selection | `IdleAndSelectionTests.test_no_action_decision_stops_ai_until_the_board_changes`; `IdleBoardTests.test_empty_board_makes_no_session_and_no_mutation_over_several_iterations`; `IdleBoardTests.test_all_terminal_board_makes_no_session_and_no_mutation` | Board with no work; an all-Done board |
| 6. Engram death: before work, mid-flow, restart | `MemoryOutageTests.test_engram_process_death_blocks_new_work_before_any_ai_session`; `MemoryOutageTests.test_learning_survives_engram_restart_from_the_sqlite_store`; `MidFlowEngramTests.test_engram_death_at_ci_fails_closed_then_startup_restart_completes_without_repeating_ai` | Engram process killed; restart through real `Runtime.startup()` with the pinned bundle patched as unavailable (`pinned_binary`) |
| 6. GitHub outage | `OutageTests.test_outage_after_selection_keeps_decision_and_restart_does_not_reselect`; `OutageTests.test_outage_before_any_ai_session_fails_closed_with_no_mutations`; `WorkerRunLoopOutageTests.test_outage_backs_off_persistently_without_ai_and_stops_cleanly` | GitHub returns HTTP 503 for every call; the real `run()` loop on a thread with a stop event |
| 7. Quota and crash recovery | `CheckpointAndQuotaTests.test_prose_429_does_not_pause_other_projects`; `CheckpointAndQuotaTests.test_unstarted_coding_recovers_same_task_without_quota_gate`; `RealWrapperNativeQuotaTests.test_native_quota_retains_task_until_verified_probe_then_recovers_same_root`; `RealWrapperNativeQuotaTests.test_child_quota_blocks_other_workers_before_any_coding_recovery`; `CrashRecoveryTests.test_lost_merge_response_then_restart_completes_without_second_merge`; `CrashRecoveryTests.test_restart_at_ci_and_postmerge_never_duplicates_ai_or_merge` | Prose 429 is ordinary failure (no shared block). Typed native quota in the real wrapper (`tests/test_e2e_real_wrapper.py`) is verified by the shared probe, with the same root recovered only after the probe succeeds; a child quota blocks other workers. Unstarted dispatch is recovered with `--clear-unstarted`. Lost merge response |
| 1–3, 7 through the real wrapper | `RealWrapperHappyPathTests.test_backlog_issue_through_the_real_wrapper_resumes_once_and_merges_exact_sha`; `RealWrapperHappyPathTests.test_learning_instructions_reach_the_coding_env_and_recovery_prompt_but_never_selection` | The real `opencode-project-safe.py` (guard title, one recovery turn into the coding session, pending marker removed) against the fake OpenCode V2 CLI; GitHub is still the service double |
| Supporting: learning CLI through the real `memory.cli()` | `MemoryCliRefusalTests` (7 tests); `MemoryCliFailureTests.test_a_dead_backend_records_the_failure_marker`; `MemoryCliMetricsTests.test_scripted_learning_session_updates_every_operational_counter`; `EngramBackendIdentityTests` (3 tests) | Real `memory.cli()` in a subprocess; only `memory.ROOT` and `memory.socket_path` redirected; Engram backend per `E2E_ENGRAM_BINARY` |
| Issue #256. Rejection reason in recovery | `RejectionReasonTests` (12 tests) in `tests/test_e2e_settled_unsafe_and_rejection.py`, and `RepairFastPathTests.test_rejected_repair_names_the_reason_and_advances_without_it` in `tests/test_e2e_settled_completion.py` | The real wrapper and real Git checkout: the session detaches HEAD, leaves changes or an unfinished operation, and the scripted recovery turn repairs it. An unavailable review listing is injected at `review_evidence`, and Git read failures at `command` |
| Issues #258 and #260. Unsafe checkout | `UnsafeCheckoutRecoveryTests` (13 tests) in `tests/test_e2e_settled_unsafe_and_rejection.py` | The real wrapper, `--checkout-problem` and real Git state: a detached HEAD or unfinished cherry-pick in `ci` is named and repaired by one turn, then merged; an unrepaired checkout takes the retry backoff on each admitted turn and the budget's refused fresh root starts nothing; a task without a PR is refused; unreadable Git state raises with no agent and phase `ci`; an invalid `--checkout-problem` report raises with no agent; crash cases with a never-allocated and an allocated root. #260: a recovery timeout on an unsafe checkout keeps the stopped root and its marker, drops the request, and continues the same root with a named turn; an active root is refused (exit 2); a replaced root's recovery turn that leaves the checkout unsafe takes the backoff. The controller's branch, HEAD and `CHERRY_PICK_HEAD` are asserted unchanged |
| Issue #36. Follow-up admission | `FollowUpAdmissionTests.test_each_project_coding_prompt_names_only_its_own_project`; `FollowUpAdmissionTests.test_admitted_follow_up_is_offered_on_next_selection_and_unadmitted_issues_are_not`; prompt contract in `tests/test_native_roles.py` (`FollowUpProjectIdentity`) | Prompt contract plus simulated admission (the test seeds the Project membership; no agent runs `item-add`). Live agent behaviour unverified |
| 8. Release gate | `ReleaseWhileBugWorkTests.test_work_session_runs_while_request_is_pending_and_approval_for_b_publishes_once` (a bug work session runs while the approval waits; main moves; the A approval is rejected; B publishes once); `tests/test_release_coordinator.py` (209 tests: first release, approval edge cases, response loss, SHA change, Renovate and main before tagging, quota cooldown, decision fail-closed, admitted work holding the tag, tag collision, untrusted Issues, legacy migration, qualification and workflow repair, publish idempotency) | GitHub releases, tags, approval comments, the coordinator Issue |
| 2. Independent oracle review evidence (issue #48) | `tests/test_e2e_review_evidence.py` (5 tests, real wrapper only; the no-review and old-head scenarios are unit-level in `tests/test_review_evidence_gate.py` `ReviewGate`): `RealWrapperReviewEvidenceTests.test_real_wrapper_oracle_descendant_on_the_head_tree_allows_exact_sha_merge`; `RealWrapperReviewEvidenceTests.test_real_wrapper_changes_outcome_from_the_oracle_never_allows_merge`; `RealWrapperReviewEvidenceTests.test_real_wrapper_interrupted_oracle_descendant_never_allows_merge`; `RealWrapperReviewEvidenceTests.test_real_wrapper_oracle_snapshot_on_a_different_tree_never_allows_merge`; `RealWrapperReviewEvidenceTests.test_real_wrapper_wrong_format_oracle_verdict_never_merges_and_is_offered_one_clarification` | GitHub PR head and git trees; OpenCode session store (fake V2 CLI). Verifies identity, review-turn scope, independence and the oracle's own `ORACLE_REVIEW_OUTCOME` line (approve or changes, read from its final message); does not verify review depth or content. The PR description is bound by hash only after an observed negative review. |
| Supporting: exit-code mapping of `gh pr checks` | `FakeChecksExitCodeTests.test_controller_reads_pending_failed_and_passed_from_the_fake` | The fake's exit codes: 8 pending, 1 failed, 0 passed |
| Supporting: memory socket and network guards | `MemorySocketGuardTests` (6 tests) | None; asserts the guards themselves |

### Maintenance due rule, as tested

The controller starts a maintenance release only when all of these hold (from
`controller_release_facts.py` `release_facts` and `release_policy.gate_decision`):

- release is enabled and there is a baseline release;
- the baseline is at least `maintenance_days` old (default 14);
- there are at least `maintenance_min_renovate_prs` verified Renovate PRs unreleased (default 3);
- every unreleased change is such a PR, and there is no pending feature coordinator.

The due tests assert that the release decision (and the version proposal, for a feature) and, once a release is prepared, its one release-notes call are the only AI calls. The "not due" negatives assert no AI call at all.

## Simulated versus verified

Every item below is a stand-in unless marked otherwise. Nothing is verified
against a live service by the offline suite.

| Item | Status | What the offline suite does | Not verified live (not a release gate) |
| --- | --- | --- | --- |
| GitHub (`gh`, REST, search, Projects, checks, merge, releases) | Simulated; not verified live | `tests/e2e_github.py` at the `gh` argv seam | Not a release gate |
| Agent session | Simulated; not verified live | Scripted-wrapper mode (`tests/e2e_agent.py`) and real-wrapper mode (the real `opencode-project-safe.py` calling the fake OpenCode CLI, `tests/e2e_opencode.py`). Prompts are checked, the model is not | Not a release gate |
| Real safe wrapper `opencode-project-safe.py` | Real code, fake OpenCode | `RealWrapperBase` tests run the real wrapper unchanged (settle timing shortened only, see `tests/e2e_real_wrapper.py`) against the fake OpenCode V2 CLI | Real OpenCode server and model not verified; not a release gate |
| Learning CLI `memory.cli()` | Real code, two seams redirected | `tests/e2e_memory_cli.py` runs the real `memory.cli()` in a subprocess. Only `memory.ROOT` (the world temp dir) and `memory.socket_path()` (the private stand-in socket) are redirected. Grant shape, token check, selection refusal, `failure` marker, stdin caps, JSON-object check, `operation()` budgets and `memory_counters` (controller.db) counters run unchanged inside `memory.cli()`. The launcher reproduces memory.py's `__main__` exception-to-exit mapping (MemoryError, ValueError, KeyError, TypeError, OSError → message on stderr, exit 1); memory.py's own `__main__` block and its `--health` path are not exercised | Live Engram behaviour (see the next row) |
| Engram backend | Stand-in by default; upstream binary when opted in | Default: `tests/e2e_engram_standin.py`, a SQLite-backed stand-in, launched through the real `memory.Runtime.start_process`. With `E2E_ENGRAM_BINARY` set, a copy of that binary is launched through the same path instead. `EngramBackendIdentityTests` records which backend answered (`service`, `status`, `version`) and, with a binary, asserts the version is not the stand-in's and matches `E2E_ENGRAM_VERSION`, which is then required. `memory.py` has no download path; any `urllib.request.urlopen` call is refused in the suite | Real-binary run: on 2026-11-26 the full `scripts/offline-tests.sh` passed locally with `E2E_ENGRAM_BINARY` naming a copy of an upstream Engram `linux_amd64` release binary (checksum verified against upstream `checksums.txt`). This was a manual run, and CI uses the stand-in; the evidence is on PR #17. The VM suite is the other real-binary check: `vmtest/runner.py` lists the pinned Engram bundle from `runtime.lock.json` (installed by `install.sh` through `managed_runtime.py`, SHA256 verified), run by `.github/workflows/vm-lifecycle.yml`; see `docs/VM_TESTING.md` |
| Wrapper active-session paths | `tests/test_e2e_active_sessions.py` (45 tests; `PendingDeadlineTests` covers issue #163: an owned pending attempt past its wall-clock budget, with its guard gone, is interrupted, retired and retried for the same task with one fresh root; an ignored interrupt keeps the marker and starts no root; `ClearUnstartedTests` covers issue #99: `--clear-unstarted` on a session-bearing marker clears an owned, uniquely titled root with no execution, and preserves the marker when an execution started, the title is duplicated, or the owner metadata is missing; `FreshRootAfterRecoveryTimeoutTests` covers issue #85: a recovery-run timeout retires the old root with `--retire-timed-out-root` and starts one fresh root for the same task, keeping the old session; an undrained old root blocks the fresh root with exit 75 until it drains; the unified recovery budget (issue #92) is covered in `tests/test_regressions.py` `SameRootRecoveryBudgetTests`, with the real-wrapper retire path exercised here) through the real `opencode-project-safe.py` and the real controller: the settle loop waiting on nested descendants and then on a late one; exactly one recovery turn plus one more for a descendant spawned during it; no second root; checkpoint and marker kept across a cycle-timeout kill (rc 124); restart adopting the same root (`Adopted interrupted active cycle`); no new selection until verified merge; foreign root refused, never interrupted; a foreign root alongside the adopted root, refused by settle (seeded before the run, not appearing mid-settle); a marker whose root differs from the active root; duplicate-title and legacy-two-root ambiguity; an active session in another directory does not block a new run; `--checkpoint` rc 2 when ambiguous and checkpointing a single root; API down during settle (exit 78, marker kept) and after recovery; `--interrupt-owned` root-first, descendants included, foreign untouched, ignored interrupt and API outage both fail closed; background jobs of the owned tree (issue #133): each drain round cancels the owned jobs, deletes the owned pending inbox items (the cancellation notices a cancel queues, which would otherwise wake the root), then interrupts; an orphaned job on a stopped tree is cancelled, its notice deleted, the owner left inactive, and the tree is then observed as stopped; a job that survives cancel or a failed cancel fails closed; a foreign session's job and inbox item are never cancelled or deleted; a job whose owner is outside the tree fails closed; live previous guard refuses recovery | **Simulated.** The fake's active lifetimes are poll counts and interrupts take effect at once. The live OpenCode server, real subagent timing and real interrupt delivery are not verified. The fake models a job cancellation notice as an inbox item plus a wake that stays active until interrupted; it cannot model a woken turn that starts and finishes between two drain listings (the real-runtime `InterruptOwnedTests` checks the cancel, delete, interrupt order against the pinned OpenCode). `tests/test_wrapper_recovery.py` still hard-codes the empty list |
| Settled completion fast path (issue #49) | `tests/test_e2e_settled_completion.py` (38 tests) and `tests/test_e2e_settled_unsafe_and_rejection.py` (25 tests, including issues #256, #258 and #260) through the real `opencode-project-safe.py` and the real controller: a clean coding run and a clean selection skip the recovery turn, and the controller releases the marker only after its own evidence (approve oracle on the head, or valid selection); a pending or late descendant, a failed root, a non-`stop` finish, a missing or draft PR without approve, and a selection without a decision each reconcile the same root once; a message-API outage during the probe keeps the marker (exit 78) and the same root is reconciled once after recovery; a settled marker left by a crash is reconciled once; `--release-settled` refuses wrong status, a changed root and an active session (rc 2, marker kept); the memory grant is removed on release; the completion check requires no unpushed commit (`git rev-list --count @{upstream}..HEAD` must print `0`, so a local commit after the approved head is never released; a branch without an upstream, or tracking a ref other than its pushed branch (e.g. created from `origin/main` and pushed without `-u`), fails closed into one same-root reconciliation turn: cost only, no release); repair (approved PR) and selection that moves HEAD or dirties the checkout are covered. The fast path only decides whether a paid reconciliation turn is needed; the later `review_gate` lookup is deliberate, AI-free and remains authoritative. | **Simulated.** The fake's `root_final`, message and idle timestamps are scripted, not OpenCode's. Live OpenCode V2 completion semantics are not verified here |
| Oracle review evidence (issue #48) | Real controller gate and real safe wrapper; the oracle is a stand-in session in the fake OpenCode store | Identity, review-turn scope (issue #367: a correction resumes the same oracle session by sessionID as a new turn; a superseded turn's approval never covers the head), independence and the explicit `ORACLE_REVIEW_OUTCOME` line (approve merges, changes returns to the orchestrator, missing/duplicate/malformed/wrong-tree/non-stop is missing). Review depth and content are NOT verified; the PR description is bound by hash only after an observed negative review. The outcome line is read from the oracle's own message in OpenCode; a same-user shell could forge sessions or controller state (Issue #53 is resolved inside #48) |
| Memory `failure` marker | Real code | `memory.cli()` refuses with `Memory blocked` when `<state>/memory/failure` exists, and a dead backend's `MemoryError` creates it (`MemoryCliFailureTests`). The E2E controller also checks it through `memory_gate` → `runtime.verify()`; bounded recovery (3 checks, 5 s apart) is covered offline in `tests/test_memory.py` (`RuntimeTests`) with no real sleeps | None beyond the live Engram row |

### Real-Engram run (opt-in, owner or CI)

The offline default uses the stand-in. To run the Engram-backed tests against
upstream Engram, download the release binary, verify it against the upstream
checksum list, and point the suite at a copy:

```sh
# Download the release archive and checksums.txt from the upstream release page.
sha256sum -c --ignore-missing checksums.txt        # must print "OK" for the archive
tar -xzf engram_3.9.0_linux_amd64.tar.gz engram
install -d -m 700 /path/to/engram-copy
cp engram /path/to/engram-copy/engram && chmod 700 /path/to/engram-copy/engram
E2E_ENGRAM_BINARY=/path/to/engram-copy/engram E2E_ENGRAM_VERSION=3.9.0 bash scripts/offline-tests.sh
```

The supported entry point is `scripts/offline-tests.sh`, which runs the suite with a
temporary `HOME` and the shims. Running the modules by hand with discovery is for
debugging only.

`E2E_ENGRAM_BINARY` is checked before anything is copied. It is resolved, then refused
(the suite fails loudly, never silently falling back to the stand-in) when it points
inside `~/scripts/autocontroller`, under `/run/user/`, or at anything that is not a
regular executable file. A symlink into a refused location is refused too.

Each test's generation folder gets a copy of the binary (`engram-real`) and an `engram`
shell shim. The shim runs the copy with `HOME` set to a private temporary directory,
so the upstream binary does not read or write the real HOME. The real binary still does
all the serving.

`E2E_ENGRAM_VERSION` is required whenever `E2E_ENGRAM_BINARY` is set. Without it the
identity test fails with a message asking you to set it. The test then requires the
probed version to equal `E2E_ENGRAM_VERSION` exactly. Socket directories are `tempfile`
defaults under `/tmp`, not a fixed path.

Use a copy, never the production Engram binary or database, and never
`~/scripts/autocontroller`.

### `memory.cli()` checks no longer covered only by a double

The scripted agent double does not reimplement the CLI any more. Every learning
operation in E2E runs through `tests/e2e_memory_cli.py`, so the checks listed in
`tests/test_e2e_memory_cli.py` (grant path shape, `failure` marker, 4096-byte stdin
cap, JSON-object requirement, `memory_counters` counters in controller.db, socket refusal) are
exercised by the real code. The agent only parses the grant path and token out of
the instruction text it was given, substitutes `$first_returned`, and calls the
launcher. The token comparison itself happens inside `memory.cli()`.

## Limits

- No test in this suite contacts GitHub, OpenCode, a model provider, the network,
  systemd, or the production Engram socket or database.
- The default Engram backend is the stand-in, not upstream Engram. Its schema and HTTP
  surface follow `memory.py`, not the upstream project. The real binary runs only when
  `E2E_ENGRAM_BINARY` is set (see "Real-Engram run" above).
- `memory.cli()` runs for real, with two seams redirected: `memory.ROOT` and
  `memory.socket_path()`. Nothing else in `memory.py` is patched.
- The real safe wrapper runs for real in the `RealWrapper*` tests, but its OpenCode
  is the fake V2 CLI. Only its settle timing is shortened. The real OpenCode server and
  model are not used.
- The active-session model in the fake OpenCode is deterministic: a session is active for a
  fixed number of `GET /api/session/active` polls, or until interrupted. Real OpenCode timing,
  real subagent durations and real interrupt delivery are NOT simulated and are not verified
  live. `tests/test_e2e_active_sessions.py` proves the wrapper's and controller's decisions
  against that model only.
- The active-session tests shorten the settle quiet period in the launcher (`QUIET_SECONDS=0`). The
  `--interrupt-owned` drain deadline stays the product's 30 s, except in the three tests that expect a
  drain to fail (`AUTONOMY_E2E_SHORT_DRAIN`, 2 s). Those tests check that the drain fails, not how long
  it takes. A successful drain is never timed against 2 s: `test_interrupts_owned_root_then_descendants_never_the_foreign_root`
  delays the fake's interrupts so its first round takes about 2.1 s, and it must still drain under the product deadline.
- `previous_guard_alive` checks a live pid whose `/proc/<pid>/cmdline` contains
  `opencode-project-safe`. The E2E test uses a stand-in process with that text in its argv. It
  does not prove the real launcher's cmdline, which is only verified on a live host.
- `tests/test_wrapper_recovery.py` still hard-codes an empty active list and is not changed by
  this work.
- The worker `run()` outage test (`WorkerRunLoopOutageTests`) sets `worker._validated = True`.
  The E2E checkouts sit outside `DEFAULT_ROOT`, so `validate()` would reject them. That
  test therefore does NOT cover checkout validation. The outage alone drives the
  failures. Checkout validation is not covered by the E2E suite.
- Timing is deterministic: `published_at` is set relative to the test clock, and
  the 14-day maintenance check uses the same clock. Retry backoff is shortened only
  through the persisted `until` value, not by patching product code.
- Shared promotion is only partly covered. `memory.operation()` promotes a lesson to
  `shared` on a shared-scope confirmation only when some origin is in another
  repository. The same-repository test shows that a same-repo task cannot reach the
  shared copy at all (search skips it, so the feedback is refused and the row stays
  `candidate`). It does NOT exercise the origin-rule branch. The cross-repository
  promotion is covered by `KnownFailureRecurrenceTests.test_recurring_failure_reuses_lesson_and_shared_promotion_needs_independent_repo`.
- Inherited, not introduced by this PR: `memory.py`'s `Runtime.startup` opens a
  read-only sqlite connection for `PRAGMA quick_check` with `with sqlite3.connect(...)`.
  The `with` commits or rolls back but does not close the connection, so the handle
  stays open until garbage collection. `ResourceWarning: unclosed database` appears in
  normal `scripts/offline-tests.sh` runs, not only under `python3 -X dev`. It is
  reported by whichever test happens to trigger garbage collection (it has been seen in
  `MidFlowEngramTests`, and in the pre-existing `test_memory` `RuntimeTests`), so the
  test it appears in depends on GC timing. It does not fail the suite. It is not fixed
  here because product code is out of scope for this PR.
- Inherited and latent, not introduced by this PR (product code, out of scope here):
  - `WorkerState.env()` (`controller_state.py`) copies `os.environ`, then
    overwrites `AUTONOMY_PROJECT_ROOT`, `AUTONOMY_PROJECT_NAME`,
    `AUTONOMY_PENDING_MARKER` and `AUTONOMY_OPENCODE`. `run_wrapper` then overwrites
    `AUTONOMY_PHASE`. Other `AUTONOMY_*` names pass through unchanged.
  - An inherited `AUTOCONTROLLER_LEARNING_INSTRUCTIONS` passes through unchanged into the
    selection phase. It also passes into every phase when no memory runtime is
    configured. It carries another session's grant path and token.
  - The leak test (`test_leaked_learning_env_never_reaches_a_selection_session`) proves
    the harness scrub only. It is not a product guarantee, and the product code is
    unchanged.
  - The installed systemd unit does not set these variables, so the defect is latent.
    It is recommended as a separate Issue for the owner.
- Hermetic environment for the E2E tests: `scripts/offline-tests.sh` removes every
  `AUTOCONTROLLER_*`, `AUTONOMY_*`, `OPENCODE_*`, `OPENCODE` and `ENGRAM_*` variable
  before any test runs. `E2EBase.setUp` and the worker's iteration (`World.worker`) also
  remove them while a test runs, and restore them afterwards. The regression test
  `test_leaked_learning_env_never_reaches_a_selection_session` sets
  `AUTOCONTROLLER_LEARNING_INSTRUCTIONS` in its own body and checks that the selection
  session still gets no learning instructions. It fails if the per-iteration removal is
  removed.
