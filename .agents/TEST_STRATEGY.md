# Test strategy

## Commands

```sh
mise run ci                       # = syntax + lint (Ruff, pinned) + test
mise run lint                     # ruff check (config: ruff.toml)
bash scripts/check-syntax.sh      # py_compile all Python, bash -n, JSON validation
bash scripts/offline-tests.sh     # full unittest suite, hermetic
```

`scripts/offline-tests.sh` requires Python ≥ 3.11, uses a temporary `HOME` and
Git config, removes GitHub/provider tokens, and puts failing shims for `gh`,
`opencode`, `systemctl`, `loginctl`, `sudo`, `curl` and `engram` first on
`PATH`, so an accidental real call fails loudly instead of touching services.

## Layers

- **Unit / policy**: pure functions (`release_policy`, `bootstrap_policy`,
  selection verdicts, Renovate identity, config validation).
- **Simulated integration**: `ProjectWorker` cycles with patched GitHub
  responses; real temporary Git repositories; the real safe wrapper against a
  fake OpenCode API process, including simulated active, descendant, foreign and
  API-fault sessions (`tests/test_e2e_active_sessions.py`; live OpenCode timing
  remains a gap); Engram runtime with fake binaries and temporary
  SQLite stores and a private temporary socket.
- **Repository contracts**: `tests/test_repository_contracts.py` checks this
  repository's own bootstrap contract files, workflow safety properties
  (no `pull_request_target`, no secrets, pinned actions, aggregate `required`),
  `config.example.json` globals matching the controller's defaults, CI/release
  images digest-pinned with a Renovate docker manager, and `mise.toml` pinning
  ruff with `ci` running lint, and absence of personal paths/tokens.
- **CI matrix**: `.github/workflows/regression.yml` runs syntax checks and
  `mise run ci` (the one full hermetic suite on every PR and `main` push). Each
  of `debian:12`, `debian:13`, `ubuntu:24.04`, `ubuntu:26.04` containers
  (digest-pinned; Renovate maintains the digests) runs the lightweight
  compatibility smoke `scripts/compat-smoke.sh` as an unprivileged user. Release
  qualification sets `full: true` and runs the full suite in all four containers.
  Containers prove OS/Python compatibility only; they are **not** a
  systemd/VM installation test.

## Rules

- Test product behavior and meaningful correctness/security invariants, not
  incidental implementation details, documentation wording, test-double
  internals or test scaffolding. Test infrastructure itself only where a
  concrete failure could invalidate important evidence or isolation. Prefer
  existing fixtures and standard tools over bespoke testing frameworks.
- Preserve meaningful unit, regression, negative, integration and
  end-to-end coverage. Consolidate redundant or brittle tests only under
  the authorization described in GUARDRAILS.md; explain retained coverage
  and run the existing required checks. Do not optimize for test count.
- Deterministic, isolated fixtures; no network, paid services, real GitHub,
  OpenCode, providers, production credentials or the installed controller.
- Bug fixes and security fixes include a regression test that fails before
  the fix; include negative cases (impersonation, forks, truncation, closed
  without merge, missing evidence).
- No silent skipping: tests must not `skipTest` based on environment to hide
  failures. Full suite green is required for acceptance.
- Scope: the rules above govern the regression suite wherever it runs. The
  scheduled VM suite (`vm-lifecycle.yml`) uses real packages and network but no
  secrets (see `docs/VM_TESTING.md`). Release qualification (see
  `.agents/RELEASE_QUALITY.md`) uses the regression and VM suites only. No live
  GitHub or AI run is required, and none runs in PR jobs or with privileged secrets.

## Inherited gaps (not covered by automation)

- Installer and systemd lifecycle on fresh VMs, reboot survival, lingering.
- Live GitHub: device authorization, Project provisioning, branch protection,
  merge methods, real CI interaction, Renovate App behaviour.
- Live OpenCode/OMO sessions, provider quotas and real Engram releases. This includes the real server's active-session semantics, real subagent timing, real interrupt delivery and the real `/proc` cmdline of a launched guard: only the fake's poll-driven model is tested.
- Live agent follow-up admission (orchestrator `item-add` / `item-edit` / verification of Issues it creates): only the work-prompt contract and a simulated admission in the E2E double are tested.
- Release workflow publication: exercised on GitHub by v1.0.0 (see `docs/VALIDATION.md`); the workflow's publish step is otherwise simulated offline.
- Managed `update` and `rollback` between two real published releases: not yet exercised (only one release exists); otherwise simulated (fake GitHub API and `gh`, local archives).
- Startup readiness (`state/ready.json`): live systemd verification is not automated. Offline tests use a fake service and simulated `/proc` start ticks; they prove the health rule, not that a real controller publishes the marker under systemd.

These are tracked in `docs/VALIDATION.md` and dedicated Issues.
