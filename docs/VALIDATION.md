# Release readiness and validation

Target: Debian 12, Debian 13, Ubuntu 24.04 LTS and Ubuntu 26.04 LTS, amd64 only, with systemd. Other architectures (including arm64), distributions and desktop operating systems are unsupported. A fresh VM has only a working OpenCode V2 + OMO Slim runtime, provider authorization, a sudo-capable ordinary user and network access. The installer must take care of all other controller prerequisites. The installer does not check the CPU architecture; see [INSTALLATION.md](INSTALLATION.md).

## Release evidence policy

- **Required evidence:** the deterministic regression suite (`required` check) and the four-distro amd64 disposable-VM lifecycle tests on the exact candidate commit.
- **Optional live smoke:** a live GitHub or OpenCode smoke test may be run, but it never blocks a release.
- **Owner approval:** feature releases still need the owner's explicit approval of the exact tag and commit, given from the controller's account (see [SECURITY.md](SECURITY.md#release-approval)).

## Automated coverage (every PR and `main` push)

The `required` check (`.github/workflows/required.yml` → `regression.yml`) runs:

- Syntax: byte-compilation of all Python files, `bash -n` of shell scripts, JSON validation; Ruff lint (version pinned in `mise.toml`, config in `ruff.toml`) in the `mise ci` job.
- One full hermetic run per PR and `main` push: `mise run ci` on the GitHub runner (syntax, lint and `scripts/offline-tests.sh`, the full offline regression suite with an isolated HOME and blocking shims).
- A lightweight compatibility smoke (`scripts/compat-smoke.sh`) as an unprivileged user in clean `debian:12`, `debian:13`, `ubuntu:24.04` and `ubuntu:26.04` containers with the distribution `python3` (the containers are pinned to image digests, maintained by Renovate). It checks the Python version, imports the runtime modules, runs `--help` on the controller and onboarding entry points, and validates `config.example.json` as a template. It does not repeat the full suite.
- Before a release, `release.yml` qualification runs the full offline suite in all four containers (`regression.yml` with `full: true`).
- Repository contract checks: bootstrap contract files, workflow safety (no `pull_request_target`, no secrets, pinned actions, aggregate gate), `config.example.json` globals matching the controller's defaults, CI/release images digest-pinned with a Renovate docker manager, mise pinning ruff with `ci` running lint, no personal paths or tokens.
- Offline E2E acceptance: the release gates run through the real `one_iteration` with GitHub and OMO agent doubles in `tests/test_e2e_controller.py` (`ReleaseWhileBugWorkTests`, the release claim with a work session in flight). `tests/test_release_coordinator.py` covers the coordinator scenarios through its own harness, which drives the coordinator directly rather than the full scheduler uses a scripted wrapper double; `tests/test_e2e_real_wrapper.py` (3 tests) and `tests/test_e2e_active_sessions.py` (18 tests) run the real `opencode-project-safe.py` against a fake OpenCode V2 CLI, the latter with simulated active, descendant, foreign and API-fault sessions (simulated only; see E2E_TESTING.md); `tests/test_e2e_review_evidence.py` (4 tests) covers the independent oracle review evidence gate (issue #48) through the real wrapper: a head-tree `approve` descendant allows the exact-SHA merge; a `changes` outcome never merges; an interrupted oracle or a different-tree snapshot never does. The unit-level no-review and old-head scenarios are in `tests/test_review_evidence_gate.py`, not in this module; `tests/test_e2e_settled_completion.py` (26 tests) covers the settled-completion fast path (issue #49): a verified clean run skips the reconciliation turn; an unverified case reconciles the same root once, except a selection that leaves the checkout dirty or detached, which keeps the settled marker and is refused by the pre-selection `checkout_neutral()` guard until an operator cleans the checkout; fast path verified only against the fake OpenCode store and not verified live; `tests/test_e2e_memory_cli.py` (15 tests) runs the real `memory.cli()`, and checks the Engram backend identity. Engram is the stand-in by default, or upstream binary when `E2E_ENGRAM_BINARY` is set. The scenario→test mapping and every stand-in limit are in [E2E_TESTING.md](E2E_TESTING.md). Nothing in this suite is verified against a live service.
- Release notes and published-body verification, offline: `tests/test_release_policy.py` (meaningful-content and PR-reference rules), `tests/test_release_coordinator.py` (`ReleaseNotesContentScenario`, `PublishedBodyVerification`: placeholder replacement, missing-PR append, one repair, legacy notes), and `tests/test_release_publish.py` (native publish refuses placeholder notes before any GitHub call).
- Release artifacts and qualification, offline: `tests/test_release_artifacts.py` (archive build, validated extraction, `SHA256SUMS` and `MANIFEST.sha256` checks), `tests/test_release_qualification.py` (tag-commit qualification: green push CI, open `release-blocker` Issues, evidence validation and ancestry), and `tests/test_release_workflow.py` (`release.yml` structure and safety). `tests/test_release_policy.py` also covers the blocker and evidence rules.
- Lifecycle commands, offline: `tests/test_lifecycle_core.py` (locks, program-file swap, snapshots, `history.json`), `tests/test_lifecycle_update.py` (`update` and `rollback` with a simulated GitHub and a fake `systemctl`: digest checks, downgrade refusal, health failure and automatic rollback), `tests/test_drain.py` and `tests/test_lifecycle_drain.py` (drain handshake with the workers and the timeout), `tests/test_lifecycle_status.py` (`status` and `doctor` helpers), `tests/test_lifecycle_cli.py` (CLI wiring, agent refusal, confirmation), `tests/test_lifecycle_uninstall.py`, `tests/test_lifecycle_remove.py` (safe removal and `--delete-local-data` refusals), and `tests/test_memory_inspect.py` (read-only inspection against a fake backend).
- Agent obstacles and legacy hold migration (issue #92, S1), offline: `tests/test_unified_recovery.py` covers migration of parked and blocked records, idempotency and crash safety; obstacles never park or complete a task (`AgentObstacleRetryE2ETests`, `RepairFastPathTests` in `tests/test_e2e_settled_completion.py`).
- GitHub API call counts per pass, offline: `tests/test_e2e_controller.py` (`IdleReadCostTests`) pins the `gh` CLI invocations of an idle released project (first and later pass), an active CI-verification pass and a release decision pass. Live GitHub secondary rate limits (abuse detection) have not been observed or verified; the offline fake returns no such responses.
- Simulated only: none of these modules contacts GitHub, `systemctl`, `gh` or Engram. The release and update paths use local archives, a fake GitHub API and fake `systemctl`.

The suite simulates GitHub, OpenCode and Engram: scheduling, checkpoints and recovery, CI/merge gates, Renovate identity and fork rejection, onboarding import authorization, release policy, safe-wrapper recovery against a fake OpenCode API, and Engram runtime staging with fake binaries.

Simulated onboarding (`tests/test_onboarding_integration.py`) runs the real `onboarding.py` in a disposable install root, temporary HOME and bare remotes, against fake `gh`, `opencode` and `systemctl` stand-ins. It covers the happy paths, merge-mode and permission refusals, the OAuth handoff, a fault-injected interruption at each of 16 phases with exact-state resume, duplicate prevention, the lock, preserved config and admission isolation. The simulated GitHub contract, its fault model and its unverified assumptions are listed in [ONBOARDING_TESTING.md](ONBOARDING_TESTING.md). Simulated only: the required-check gate (classic protection and rulesets, the admin-consent ruleset add, fail-closed and ambiguity cases, and lost-response resume) is covered by `tests/test_onboarding.py` and `tests/test_onboarding_integration.py` against the fake `gh`; no live GitHub response was observed.

The selector is covered for comment-only changes: an outsider comment or `updated_at` bump after a no-action decision does not start a new OMO session, while body, label and status changes do (`tests/test_agent_backlog_selection.py`, `tests/test_admission_and_authority.py`). Known limits: only the 100 most recently updated issues are read, so an Issue outside that window changes its label, state, milestone or dependencies without waking triage until the daily recheck; and the first iteration after the signature upgrade causes one deliberate re-selection per project.

Reproducible release archives were first checked locally. A local check built one commit with its own `release_artifacts.py` in the `debian:12`, `debian:13`, `ubuntu:24.04` and `ubuntu:26.04` containers and on the host. The archives verified and had identical SHA256 digests. The digest depends on the tag, so no digest is recorded here. The `release.yml` artifacts job has since built the archives in those containers on GitHub (see "Release and lifecycle paths" below).

These are simulated results. They do not show that real GitHub, `gh` or OpenCode behave as the stand-ins do. Live onboarding and live selector behaviour are not performed by any automated check. Containers prove OS/Python compatibility only. They do **not** prove systemd, lingering, APT installation, reboot survival, live GitHub/OpenCode behaviour or release publication. systemd, lingering and reboot are covered by the VM suite ([VM_TESTING.md](VM_TESTING.md)). Live GitHub/OpenCode behaviour is not verified by any automated check and is not a release gate (see the section below).

## VM lifecycle suite: main push, scheduled and manual

`.github/workflows/vm-lifecycle.yml` runs `vmtest/` on every push to `main`, weekly (cron) and on manual dispatch (optional single-distro input). It has one matrix job per distribution (debian-12, debian-13, ubuntu-24.04, ubuntu-26.04), using pinned official cloud images in QEMU. It covers a clean install, Engram failure and recovery, logout and reboot persistence, an Engram rollback, a crash and a repeated install. See [VM_TESTING.md](VM_TESTING.md) for the scenario, the real/stand-in split and the limits.

- **Status:** the workflow runs on GitHub on every push to `main`, on its weekly schedule and by manual dispatch. In scheduled run 46429751685, `vm (ubuntu-26.04)` failed because the guest's unauthenticated Engram release lookup hit a GitHub API rate limit (HTTP 403). The controller failed closed, as designed. A targeted rerun (46725659388) passed. A feature release needs one successful four-distro run on its exact candidate; for the v1.0.0 commit, `vm-lifecycle.yml` run 47017859391 succeeded. Local runs are recorded under "Local VM evidence" below. The workflow is not a required check, and `required.yml` and `regression.yml` do not reference it.
- **Local VM evidence:** on the final tree (`-final3`), all four distros passed 16/16 steps (KVM). Each result is recorded exactly as the harness reported it.
- **Still not covered by this suite:** arm64 (unsupported), live GitHub authentication and onboarding, real GitHub Project/PR/CI behaviour, live OpenCode/OMO sessions and provider behaviour, release publication. The OpenCode and GitHub CLI used by the controller are stand-ins.
- **TCG:** timings without `/dev/kvm` are unmeasured; see VM_TESTING.md.

### Local VM evidence

Local runs on a KVM host (QEMU 10.0.13, docker recipe in VM_TESTING.md). Each row is the harness `report.json` overall result on the tree at that time.

| Distro | Run | Overall | Notes |
| --- | --- | --- | --- |
| debian-12 | final3 | passed (16/16 steps) | KVM, QEMU 10.0.13; POSIX dpkg-lock and apt-unit idle wait; artifacts `art-debian-12-final3`. |
| debian-13 | final3 | passed (16/16 steps) | KVM, QEMU 10.0.13; POSIX dpkg-lock and apt-unit idle wait; artifacts `art-debian-13-final3`. The wrapper log lacks the trailing rc lines (wrapper interrupted after teardown); the result is taken from `report.json` (step j collected, teardown reached). |
| ubuntu-24.04 | final3 | passed (16/16 steps) | KVM, QEMU 10.0.13; POSIX dpkg-lock and apt-unit idle wait; artifacts `art-ubuntu-24.04-final3`. |
| ubuntu-26.04 | final3 | passed (16/16 steps) | KVM, QEMU 10.0.13; POSIX dpkg-lock and apt-unit idle wait; artifacts `art-ubuntu-26.04-final3`. |

Earlier `final2` runs (before the dpkg-lock probe fix) also passed 16/16 on all four distros.
Earlier `final` runs (before the seed string change): debian-13, ubuntu-24.04 and ubuntu-26.04 passed 16/16; debian-12 failed at boot because cloud-init 22.4.2 ignored the `ds=nocloud` seed and fell back to `DataSourceNone`. The `nocloud-net` name fixed it. Earlier history: ubuntu-24.04 run 2 and debian-13 run 9 passed on an earlier tree; ubuntu-24.04 run 1 failed at step h on a readiness race, since fixed in the harness.

These are local runs. The scheduled workflow has run on GitHub (see Status above), but a feature release needs its own successful run on the exact candidate.

## Release and lifecycle paths

Stable release v1.0.0 is evidence that the release path has run on GitHub. It was published on 2026-12-03 at https://github.com/bigtcze/autocontroller/releases/tag/v1.0.0 by `release.yml` run 47047017628 (qualify, candidate, artifacts and publish all succeeded) for commit a4a44aa. The `required` push run (47017859531) and `vm-lifecycle.yml` run (47017859391) succeeded on that commit. GitHub reports a sha256 digest for each uploaded asset (`autocontroller-v1.0.0.tar.gz` and `SHA256SUMS`). This reflects the release workflow at that commit; later changes to the publish path, such as the notes-content rules from #81, are verified offline until a release runs them on GitHub. Renovate digest updates have landed through this repository (for example #68, #69, #78 and #79).

Remaining gaps on these paths:

- Managed `update` and `rollback` between two real published releases have not been run. They have run only against the simulated GitHub API and fake `systemctl`.

Release-specific qualification status is tracked in the GitHub release Issues; the requirements are in `.agents/RELEASE_QUALITY.md`. No per-version evidence file is kept in the repository.

### gh CLI invocations per pass

Measured gh CLI invocations of one `one_iteration` pass. These are CLI invocations, not HTTP requests or quota points. `IdleReadCostTests` pins the branch numbers at 2,500 Done items for the released cases and at both board sizes for active CI. The remaining cells come from a one-off run of the same scenarios against base 627af4d and this branch, using the same fake world, with the Done count varied. The base fake returns the whole board in one `item-list`, so the one-off run caps it at 1000 items with `totalCount` unchanged, as live GitHub does. Base then refuses with `item-list truncated` on every idle pass at 2,500 Done.

| Case | Base 627af4d, 0 Done | Base, 2,500 Done | This branch, 0 Done | This branch, 2,500 Done |
|---|---|---|---|---|
| Idle released, first pass | 8 | stalls: refuses with "item-list truncated" every pass | 8 | 8 |
| Idle released, later pass | 7 | stalls | 4 | 4 |
| Release-decision preflight refused (blocked `opencode` executable, rc=97) | 9 | stalls | 9 | 9 |
| Active CI verification | 3 | 3 | 3 | 3 |

The nine-call row measures the release-decision preparation/preflight path only: hermetic execution blocks the `opencode` executable with rc=97 before a `NO_RELEASE` decision runs. It is not a measurement of an actual `NO_RELEASE` decision. `autocontroller status` also reports HTTP responses the CLI exposed and GraphQL costs GitHub reported for instrumented queries. These are partial observations, not estimates of total account usage; measured CLI invocations exclude optional quota probes and do not measure HTTP quota.

## Not verified against live services (not a release gate)

Live GitHub and AI behaviour is not verified by automated checks, and no live run is required for a release. The release gate is the regression suite, the disposable VM suite (see [VM_TESTING.md](VM_TESTING.md)) and the rules in `.agents/RELEASE_QUALITY.md`. The items below stay honest limitations:

- Onboarding against live GitHub: device authorization, Project creation, branch protection and rulesets, merge methods, and the plan limits assumed in [ONBOARDING_TESTING.md](ONBOARDING_TESTING.md) section 6.
- Live OpenCode/OMO sessions, the real Renovate App, provider quotas and model behaviour. Issue #91's native quota-evidence collection, shared persistent state and serialized neutral-probe recovery are covered only by offline doubles; no live paid quota probe or provider recovery has been performed or is required for release validation.
- Real Engram releases beyond the VM suite's checksum-verified download.
- Fresh-VM installation with the real onboarding flow (the VM suite covers systemd, lingering and reboot, but not GitHub authentication).

Operational guidance for the items above, such as the `PATH` location of the CLI and restarting after a config change, is in [TROUBLESHOOTING.md](TROUBLESHOOTING.md) and [USAGE.md](USAGE.md).

## Current known limitations

- **Settled completion fallback (issue #49).** When the settled-completion evidence check raises (a GitHub or OpenCode outage) or the controller crashes between the wrapper's settle and the marker release, the settled marker gets one conservative same-root paid reconciliation turn on the next pass, never a new session. A branch without an upstream, or one tracking a ref other than its pushed branch (e.g. created from `origin/main` and pushed without `-u`), fails closed into that same one-turn reconciliation: cost only, no release. A selection that leaves the checkout dirty or detached is not reconciled automatically: the settled marker is kept and the pre-selection `checkout_neutral()` guard refuses further selection with a `worker-error` notice and backoff until an operator cleans the checkout. The fast path is verified only against the fake OpenCode store; live OpenCode completion semantics are not verified.

- **Review-outcome contract (Issue #53, resolved inside #48 / PR #52).** The review gate and its outcome line are specified in [ARCHITECTURE.md](ARCHITECTURE.md#review-protocol), including its cost bounds and trust limits. Here it stays a limitation: the oracle's outcome line is read from OpenCode, so a same-user shell could forge it; prompt injection in PR content could steer the oracle; and the controller does not verify review depth or content. The offline suite checks the contract against the fake OpenCode store only. No live OpenCode session has been checked by these tests.

- Snapshot-tree equivalence (issue #80) relies on OpenCode's internal snapshot store layout (`$XDG_DATA_HOME/opencode/snapshot/<projectID>/<dir>` with `core.worktree` set to the checkout). That layout was observed on OpenCode 2.4.2 and is tested only with a simulated store. If the store is not found, the review is `unverifiable` and fails closed.

- Startup readiness (issue #20), offline: `tests/test_controller_readiness.py` covers current vs stale `state/ready.json` markers, failed Engram or worker initialization, idle workers, readiness timeout, rollback without readiness, and the zero-enabled-projects update (validate_config refuses zero enabled projects for a running controller, so that case is an inactive service: the update succeeds, the service is never started, and no readiness is consulted). Live systemd verification of readiness on a real VM remains a gap. Readiness proves startup only, not continuous task progress.
- Readiness compatibility: a rollback to a release that predates `state/ready.json` cannot pass the readiness check and is restored; reinstall that release instead. Mechanics in [OPERATIONS.md](OPERATIONS.md#rollback-with-rollback).
- Health window: process liveness plus startup readiness only, not a heartbeat. A stuck controller that is running after startup still passes. Mechanics in [OPERATIONS.md](OPERATIONS.md#health-checks).
- Role endpoint and GitHub APIs are documented but this onboarding implementation has not been exercised against live services. Agent quality and permissions are not sandboxed. A working API and role existence do not prove the provider can complete a task.
- Existing issues are imported once; future issues must be real Issues that a maintainer adds to the Project. Issues are never enrolled automatically (by design). The controller never updates itself by design; `update` and `rollback` are user-invoked. `remove`, `uninstall` and `memory inspect` exist as offline-tested commands, but none has run against a live installation. OS certification is not done.
- Installed git/gh/mise binaries are reused; Engram updates automatically per boot. OS package updates follow APT. `--install-only` preserves runtime configuration.
- Onboarding currently assumes repository-owner Project creation rights. It refuses closed/ambiguous bootstrap or Project records. If interrupted with an unexpected dirty checkout, it stops for inspection rather than resetting or discarding user work.
- New releases use the standard default cadence and empty asset allowlist; exact required artifact names must be established for products that publish assets before public release qualification.
- The installer does not check the CPU architecture. amd64 support is documented and tested, but not enforced by install code.
