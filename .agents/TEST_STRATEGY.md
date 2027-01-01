# Test strategy

## Commands

```sh
mise run check                    # fast offline: syntax + lint (pinned) + format-check; no full suite
mise run format-check             # non-mutating format check of the adopted files (Ruff, shfmt)
mise run ci                       # = syntax + lint (pinned) + format-check + typecheck + test + web + readme-images
mise run lint                     # ruff check, shellcheck (shell files), actionlint (workflows)
mise run typecheck                # incremental mypy: core typed modules (mypy.ini) and web_app.py (web venv); dev/CI only
bash scripts/check-syntax.sh      # py_compile all Python, bash -n, JSON validation
bash scripts/offline-tests.sh     # full hermetic suite: every group concurrently (TEST_JOBS, default nproc)
bash scripts/offline-tests.sh settled  # one static group (scripts/test-groups.txt), same environment
```

Order (issue #368). Before the independent `oracle` approves the exact committed tree, run only focused checks for the change, for example `python3 -m unittest tests.test_x.Class`; never the full suite, not in the background, not through an equivalent command and not split across agents. After approval, on a clean checkout, run the full suite once, before push, with the approved tree: `ORACLE_APPROVED_TREE=<tree from the approve line> bash scripts/offline-tests.sh` (`mise run ci` runs the same suite). In an OpenCode session (`OPENCODE_SESSION_ID` set) the runner refuses to start unless the checkout is clean and `ORACLE_APPROVED_TREE` equals `git rev-parse 'HEAD^{tree}'`; the check names the tree but does not verify the approve (see `docs/ARCHITECTURE.md`). Without `OPENCODE_SESSION_ID` (CI, terminals) there is no gate. A passing result is reused while the tree is unchanged.

Stall detection (issue #349) is tested in `tests/test_progress_stall.py` on a controlled clock (`controller_progress.time`), with real SQLite state and only GitHub and the wrapper faked. The #103 missing-run regression covers the controller behavior end to end. One case uses real git (a squash-merged, pruned task branch) to prove the post-merge checkout hands off.

Groups are whole modules, balanced from measured CI module times. Each CI `tests` job runs one group;
`rest` is every test module not named in a group.

`scripts/offline-tests.sh` requires Python ≥ 3.11, uses a temporary `HOME` and
Git config, removes GitHub/provider tokens, and puts failing shims for `gh`,
`opencode`, `systemctl`, `systemd-run`, `loginctl`, `sudo`, `curl` and `engram` first on
`PATH`, so an accidental real call fails loudly instead of touching services.

Direct runs (`python3 -m unittest`, no runner shims) are protected by `tests/isolation.py` (issue #339): it removes
`XDG_RUNTIME_DIR` and `DBUS_SESSION_BUS_ADDRESS` and refuses any `subprocess.Popen` of `systemctl`, `systemd-run` or
`loginctl` whose resolved program is outside the temporary directory, before it runs. Test doubles and shims live there
and still run. A fixture that mocks `subprocess.run` bypasses the audit hook, so each such fixture still stubs the
service call itself (`tests/test_lifecycle_update.Base` does for the controller, web and daemon-reload calls).

## Layers

- **Unit / policy**: pure functions (`release_policy`, `bootstrap_policy`,
  selection verdicts, Renovate identity, config validation).
- **Simulated integration**: `ProjectWorker` cycles with patched GitHub
  responses; real temporary Git repositories; the real safe wrapper against a
  fake OpenCode API process, including simulated active, descendant, foreign and
  API-fault sessions (`tests/test_e2e_active_sessions.py`; live OpenCode timing
  remains a gap); Engram runtime with fake binaries and temporary
  SQLite stores and a private temporary socket.
- **Web GUI** (#120): `web/` Vitest + Testing Library suites (`src/**/*.test.tsx`) with `fetch` mocked at the network
  boundary (auth, 401 redirect, overview errors, navigation, theme, JSON editor), run by `mise run web` and therefore
  `mise run ci`. The one browser check in CI is the README screenshot check (`web/e2e/readme-images.spec.ts`, `mise run readme-images`, part of `mise run ci` and the `checks` job): the built Overview compared pixel for pixel with `docs/images`, which CI never regenerates (see `docs/DEVELOPMENT.md`, "README screenshots"). Other browser checks against the built app stay manual. `mise run web` also fails when the installed tree does not satisfy the workspace manifests (`npm ls --all` after `npm ci`, Issue #190) or when the generated API types drift from the committed schema (`npm run api:check`). `tests/test_repository_contracts.py` checks that the `web` task keeps the `npm ls --all` step and that `ci` depends on `web`.
- **API contract** (#154): `tests/test_web_service.py` (`OpenApiContractTests`) runs the venv export twice and checks it
  is byte-identical, equals the committed `web/openapi.json` (drift), and contains no temporary path or secret. It fails,
  not skips, when the web venv is missing.
- **Web service** (#119): `tests/test_management.py` (pure services with fakes:
  auth, sessions, throttle, settings, roles, apply op with patched lifecycle,
  apply launch timeout) and `tests/test_web_service.py` (HTTP against the real
  `web_app.py` process, with fake `systemctl` and `systemd-run` shims first on
  PATH). `tests/test_real_runtime_e2e.py` (`WebRuntimeTests`) runs the API
  against the pinned OpenCode offline. The memory browser (#137) has two layers:
  `tests/test_web_service.py` (`MemoryRouteTests`: the HTTP contract, CSRF on mutations, bounds (422), and 503 without
  a store; 401 comes from the generic every-route session test) and `tests/test_real_runtime_e2e.py`
  (`MemoryBrowserEngramTests` against the pinned Engram: pagination, isolation, removed-project labels, validation,
  identity-preserving edits including shared, stale-revision conflict, delete excluded from agent search, feedback and
  search on a deleted learning, and failure-marker or outage refusal). The GUI page has a focused Vitest suite
  (`web/src/pages/MemoryPage.test.tsx`). The web tests need the private venv
  (`python3 management.py web-env install`) and fail with that command when it
  is missing.
- **Golden Standard**: `tests/test_standard_upgrades.py` (upgrade scheduling and exact-commit verification) and
  `tests/test_security_gates.py` (the CodeQL and OSV pass/fail decisions, with a fake scanner).
- **Repository contracts**: `tests/test_repository_contracts.py` checks this
  repository's own bootstrap contract files, workflow safety properties
  (no `pull_request_target`, no secrets, pinned actions, aggregate `required`),
  `config.example.json` globals matching the controller's defaults, CI/release
  images digest-pinned with a Renovate docker manager, and `mise.toml` pinning
  ruff, ShellCheck, actionlint, mypy and uv (uv installs mypy through the pipx backend), with `ci` running
  lint and typecheck, and `mypy.ini` compared exactly (its options; its checked-file list equals its single
  strict section), every tracked sh/bash entry point covered by ShellCheck, and absence of personal
  paths/tokens.
- **CI matrix**: `.github/workflows/regression.yml` runs syntax checks, one `tests` job per
  group in `scripts/test-groups.txt` (together the full hermetic suite on every PR and `main` push),
  and `mise run lint` (Ruff, ShellCheck, actionlint), `mise run typecheck` (mypy; its job first installs and verifies the web venv) plus `mise run web`. Each
  of `debian:12`, `debian:13`, `ubuntu:24.04`, `ubuntu:26.04` containers
  (digest-pinned; Renovate maintains the digests) runs the lightweight
  compatibility smoke `scripts/compat-smoke.sh` as an unprivileged user. Release
  qualification sets `full: true` and runs the full suite in all four containers.
  Containers prove OS/Python compatibility only; they are **not** a
  systemd/VM installation test.

## Rules

- Scale test depth to actual risk, complexity and impact. Test meaningful
  behavior, public contracts, regression and security invariants at the
  smallest appropriate scope. Avoid incidental implementation details,
  documentation wording, test-double internals, test scaffolding, speculative
  low-value cases, duplicated coverage across layers, tests of tests/fixtures
  (unless a concrete failure could invalidate important evidence or
  isolation), unnecessary test abstractions, custom frameworks and complex
  fixtures. Prefer existing fixtures and standard tools.
- Inspect existing coverage first; reuse or extend it where sufficient. Add
  tests only for a concrete material coverage gap or correctness risk; do not
  require new tests merely because code changed or an AC was implemented. No
  coverage quotas, test-count targets or layer ratios.
- Removing, replacing or consolidating redundant, obsolete, brittle or
  low-value tests within the authorized task scope is routine engineering and
  needs no owner approval. Preserve meaningful unit, regression, negative,
  integration, end-to-end and security coverage; never delete or weaken tests
  to get green CI; explain material coverage changes in the PR and run the
  existing required checks.
- Deterministic, isolated fixtures; no network, paid services, real GitHub,
  providers, production credentials or the installed controller. The one
  real-runtime exception (issue #117): `tests/test_real_runtime_e2e.py` runs
  the exact pinned, unmodified OpenCode from `runtime.lock.json` through
  `managed_runtime.py`, offline, against a local deterministic model fixture,
  in temporary repositories and HOME. It never uses a personal OpenCode
  install, external AI, API keys or quota. CI fetches and verifies the pinned
  packages before the suite, and the suite fails when they are missing.
- Behavior changes, bug fixes and security fixes need risk-proportionate
  offline behavioral regression coverage, judged against the acceptance criteria
  and expected behavior; reuse or extend existing tests where they suffice. Never
  ask for or require proof that a test fails on old or broken code (mutants or a
  mutation matrix, reverting working code, runs against a deliberately broken
  implementation); its absence is not a finding. Include negative
  cases where relevant (impersonation, forks, truncation, closed without merge,
  missing evidence).
- No silent skipping: tests must not `skipTest` based on environment to hide
  failures. Full suite green is required for acceptance.
- Scope: the rules above govern the regression suite wherever it runs. The
  scheduled VM suite (`vm-lifecycle.yml`) uses real packages and network but no
  secrets (see `docs/VM_TESTING.md`). Release qualification (see
  `.agents/RELEASE_QUALITY.md`) uses the regression and VM suites only. No live
  GitHub or AI run is required, and none runs in PR jobs or with privileged secrets.

## Inherited gaps (not covered by automation)

- Installer, systemd lifecycle, reboot survival and lingering are not covered by the offline suite or PR CI. `vm-lifecycle.yml` covers them, and the v1.1.1 to V2 upgrade and rollback (see `docs/VM_TESTING.md`).
- Live GitHub: device authorization, Project provisioning, branch protection,
  merge methods, real CI interaction, Renovate App behaviour.
- Live OpenCode sessions with real models and provider quotas. The pinned OpenCode server itself (sessions, tools, events, interrupts, typed provider errors) is covered offline by `tests/test_real_runtime_e2e.py` (see `docs/RUNTIME.md`); real provider behaviour, real subagent timing under load and the real `/proc` cmdline of a launched guard are not.
- Live agent follow-up admission (orchestrator `item-add` / `item-edit` / verification of Issues it creates): only the work-prompt contract and a simulated admission in the E2E double are tested.
- Release workflow publication: has run on GitHub (first with v1.0.0, see `docs/VALIDATION.md`); changes to the publish path are simulated offline until a release runs them.
- Managed `update` and `rollback` between two real published releases: not yet exercised. Offline tests simulate GitHub and `systemctl`; the VM suite uses real systemd and packaged archives with a stand-in `gh`.
- Web service (#119): the `systemd-run` launch of the apply unit and the apply restart path are not run against live systemd (fake `systemctl`/`systemd-run` only). The VM suite runs the web unit and the update unit. A remote reverse-proxy host is not live-tested; proxy headers are tested with a local stdlib proxy. The manual password-reset path (delete `auth.json`) is not tested.
- Runtime crash during a subagent turn (issue #323): covered for one held fixer turn only, by `RestartContinuityTests` in `tests/test_real_runtime_e2e.py` (SIGKILL, service-mode restart continuity, then the next wrapper run finishes the root). Not covered: multiple children, other interrupted turn types, real systemd, and live models. The pending-deadline tests (issue #163) cover a verified interrupt and an ignored interrupt that fails closed; the deadline runs the drain, which cancels owned background jobs and fails closed if they stay listed; the case where the listing never drains after a crash is not reproduced by any test. Model-stall recovery (issue #162) is verified only against fake SSE frames and fake OpenCode commands; the inactivity thresholds are OpenCode 2.5.1 native defaults read from source, and live provider stall timing is not verified.
- Command memory scopes (issue #362): the offline suite fakes `systemd-run` and checks the argv (including the systemd 252 options), the owner handoff, the fail-closed paths, and the supervisor offline (`CommandScopeTests`: exit status, the own-limit and shared-pressure lines, the local `oom` and `oom_kill` rule, the group TERM with cleanup, the INVOCATION_ID restore, and the interactive PTY hangup against unscoped bash). The VM suite step `command scopes` checks membership, the neutral Description, own-limit OOM reporting, the aggregate limit, group cancellation and stop, restart and failure cleanup on real systemd, through the session shell route. In VM run 53040623814 (head 68bcaf2), the guest serial logs record three memcg OOM kills on each of the four distributions: one of the 200 MiB own-limit command and two of the 30 MiB shared-pressure commands. On debian-12 and debian-13 the kernel names `autocontroller-commands.slice` as `oom_memcg` for the shared-pressure kills; on ubuntu-24.04 and ubuntu-26.04 the kernel lines carry no cgroup path. The step asserted that every 137 in the shared-pressure run printed the shared-pressure line and no own-limit line. Step `l` passed on debian-12, debian-13 and ubuntu-26.04, so those assertions passed there. On ubuntu-24.04 they run before the kill that failed the step, so they passed there too, but that run wrote no evidence file. The artifacts store only the exit codes (two 137s on the three recorded distros), not the line text. Not covered: the PTY daemon's environment. This paragraph records run 53040623814 only; later runs are recorded on their PR.
- Startup readiness (`state/ready.json`): the VM suite checks under live systemd that the marker names the current controller process. The failure and timeout cases are offline only, with a fake service and simulated `/proc` start ticks.

These are tracked in `docs/VALIDATION.md` and dedicated Issues.
