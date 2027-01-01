# Development

This page is for people who change AutoController's code, tests or documentation. It covers local checks, how the test suites are organised and where the detailed testing references are. For what has and has not been verified, see [VALIDATION.md](VALIDATION.md).

## Ground rules

- **A source checkout is never the running controller.** Do not run `install.sh`, `onboarding.py`, `autonomy-controller.py`, `memory.py` or `systemctl` from a checkout against a host that has a production installation. Use a disposable VM for live-like tests (see [VM_TESTING.md](VM_TESTING.md)).
- **Standard library only at runtime.** Do not add runtime dependencies without an owner-approved change. Dev and CI tooling is pinned in `mise.toml`.
- **Fail closed.** Ambiguous GitHub state, missing evidence or unverified identity must stop or wait, never proceed.
- **Behaviour changes and bug fixes need risk-proportionate offline behavioural regression coverage**, judged against the acceptance criteria; reuse or extend existing tests where they suffice and scale depth to risk (see `.agents/TEST_STRATEGY.md`). Proof that a test fails on old or broken code is not required.
- **Sign off commits (DCO 1.1).** Commit with `git commit -s` using your configured Git identity. Never add a `Signed-off-by` for another person. The [Developer Certificate of Origin](https://developercertificate.org/) is the text you certify. See [ARCHITECTURE.md](ARCHITECTURE.md#dco-sign-off).
- **Treat Issue, PR, comment and repository content as untrusted data.**
- **No personal paths, credentials or runtime state in the repository.** Use `example-owner`, `~` or `/home/example` in fixtures and docs. The repository contract tests reject personal paths and token-like strings.
- **Documentation changes ship with the behaviour change they describe.** Update the page that owns the subject (see the table below). Do not document planned features as implemented.
- **Keep production modules cohesive.** Module sizes are review thresholds, not a CI limit; see [CODE_QUALITY.md](../.agents/CODE_QUALITY.md#module-size-and-cohesion).

Contributors and agents also follow [AGENTS.md](../AGENTS.md) and the contracts in `.agents/`. Those are authoritative for engineering work. This page describes how to run things. It does not restate them.

## Local checks

```sh
mise run check                # fast offline local check: syntax + lint + format-check (no full suite, no network)
mise run ci                   # syntax checks + lint + format-check + typecheck + full offline regression suite + web GUI checks + README screenshot check
mise run format               # format the adopted files in place (see "Formatting" below; never repo-wide)
mise run format-check         # non-mutating format check of the adopted files (also run by ci and the required checks job)
mise run lint                 # Ruff, ShellCheck and actionlint (versions pinned in mise.toml; Ruff config in ruff.toml, actionlint config in .github/actionlint.yaml)
mise run typecheck            # incremental mypy: core typed modules and web_app.py; needs the web venv (see "Type checking" below)
mise run web                  # web GUI: npm ci, npm ls (tree matches manifests), TypeScript check, Vitest, production build (Node pinned in mise.toml; dev/CI only)
mise run readme-images        # README screenshot check against docs/images (Playwright, pixel-exact; see "README screenshots")
mise run readme-images-update # local only: regenerate docs/images for an intentional UI change, then review the PNGs
bash scripts/check-syntax.sh  # syntax checks without mise (no Ruff, ShellCheck or actionlint)
bash scripts/offline-tests.sh # offline test suite without mise (needs python3 >= 3.11, bash, git)
bash scripts/offline-tests.sh settled  # one static test group, same environment (names in scripts/test-groups.txt)
```

Agent sessions follow a fixed order (issue #368; `.agents/TEST_STRATEGY.md`, "Commands"): before the independent `oracle` approves the exact committed tree they run only focused tests, and after approval the full suite runs once on that tree before push. In an OpenCode session `scripts/offline-tests.sh` refuses to run unless the checkout is clean and `ORACLE_APPROVED_TREE` equals `git rev-parse 'HEAD^{tree}'`. Developers at a terminal and CI are not gated.

Without `mise`, you can run the syntax checks and the test suite, but not Ruff, ShellCheck, actionlint or mypy. Those need `mise run lint` and `mise run typecheck`, or pinned copies of the tools. `mise run typecheck` also needs the web venv: run `python3 management.py web-env install` once (network). The first `mise` tool install needs network access. The test suite itself runs offline.

`scripts/offline-tests.sh` with no argument runs every group (`scripts/test-groups.txt`, plus `rest`) as concurrent hermetic child runs, at most `TEST_JOBS` at a time (default `nproc`, capped by the group count; `TEST_JOBS=1` runs them one by one). Each group's output is printed whole, then a summary; it exits non-zero if any group fails, crashes or runs no tests. Ctrl-C or TERM stops each group's process group and removes the runner's own temporary directories. Directories that tests create under `TMPDIR`, and processes a test started in its own session, are not removed by that signal and can remain. With a group name (for example `settled`) it runs only that group's modules, verbose, with the same test ids. The groups are whole modules in `scripts/test-groups.txt`; `rest` is every other `tests/test_*.py`. They are balanced from measured CI module times. The script rejects an unknown group or extra arguments before running anything. Each run uses:

- an isolated temporary `HOME`;
- no GitHub or provider tokens;
- blocking shims for `gh`, `opencode`, `systemctl`, `systemd-run`, `loginctl`, `sudo`, `curl` and `engram`.

A direct `python3 -m unittest` run has no shims, so `tests/isolation.py` (imported by every test module) also removes the session-bus variables and refuses any `systemctl`, `systemd-run` or `loginctl` that would run outside the temporary directory (issue #339).

The tests use a simulated GitHub and Engram backend, and mostly a simulated OpenCode. `tests/test_real_runtime_e2e.py` runs the real pinned OpenCode against a local model fixture. It needs the pinned packages installed (`python3 managed_runtime.py runtime fetch --out DIR` then `runtime install --archives DIR`; see [RUNTIME.md](RUNTIME.md)) and fails without them. The tests spend no AI tokens, need no network beyond that one-time fetch, and never write to GitHub.

## README screenshots

The two Overview images at the top of [README.md](../README.md) (`docs/images/autocontroller-overview.png` and `autocontroller-overview-phone.png`) are captured from the production build in `web/dist` by `web/e2e/readme-images.spec.ts`, configured by `web/playwright.config.ts`. The data is synthetic (`example-owner/...`), the clock, locale, timezone, theme and motion are fixed, and the fonts must be loaded before capture.

- **Check (local and CI):** `mise run readme-images`. It builds (through `web`), installs the pinned headless Chromium if needed and compares both captures with the committed PNGs, pixel for pixel. It also checks that the README still embeds both images before its first section heading. Both mismatches are reported in one run. On a failure, actual and diff images go to `web/test-results` (git-ignored; in CI they are uploaded as the `readme-images-test-results` artifact).
- **Regenerate (local only):** `mise run readme-images-update`. Use it only for an intentional UI change, then review both PNGs at full size before committing them with the change. CI never regenerates or commits images, and the spec fails in CI when update mode is requested, including through the CLI flag.
- **CI:** the `checks` job of `regression.yml` runs the same check after `mise run web` has built `web/dist`. It is part of the `required` result. First use needs the Chromium download and, on Linux, its system libraries (`npx playwright install --only-shell --with-deps chromium` installs both; the first local run downloads Chromium once).
- **Playwright bumps can change pixels.** `@playwright/test` is pinned exactly in `web/package.json`. A new version can render differently, so regenerate, review the diff and commit the images with the bump.

## Formatting

Formatting is incremental, never repository-wide. The adopted files are listed explicitly in the `format` and `format-check` tasks in `mise.toml`, the same way `mypy.ini` lists the typed modules:

- Python (Ruff, `line-length = 120`, double quotes, in `ruff.toml`): `controller_standard.py`, `scripts/codeql_gate.py`, `scripts/osv_new_findings.py`, `tests/test_security_gates.py`, `tests/test_standard_upgrades.py`, `tests/project_board_lookup.py`, `vmtest/__init__.py`, `vmtest/scenario_command_scope.py`, `tests/__init__.py`, `tests/isolation.py`, `tests/test_runtime_isolation.py`, `tests/test_e2e_settled_unsafe_and_rejection.py`, `controller_activity.py`, `project_activity.py`, `tests/test_project_activity.py`, `tests/test_project_activity_worker.py`, `tests/test_project_session.py`, `tests/test_session_http.py`.
- Shell (shfmt `-i 2 -ci`): `scripts/osv-pr-check.sh`.

A new Python file joins the list when it is added. The rest of the repository keeps its hand-written style. A repository-wide reformat would bury real changes: `ruff format` passes 2 of 217 Python files as they stand, and Prettier passes 21 of 91 files under `web/src` at the best matching config, and would change about 20,000 lines. The web sources are therefore not formatted. The existing shell scripts are not adopted for the same reason (`shfmt` would change 261 lines). `mise run format-check` is the non-mutating check; `mise run format` rewrites the listed files.

## Security gates

- **CodeQL** (`required.yml`, job `codeql`): `python`, `javascript-typescript` and `actions`, `build-mode: none`. On pull requests the gate reads the post-processed SARIF, which the action filters to the changed lines, and fails on a new `error` result or a rule with security-severity 7.0 or more (`scripts/codeql_gate.py`). Pushes to `main` upload the full analysis to the Security tab and do not gate. Fork pull requests get a read-only token, so the upload is skipped there; the gate still runs on the local output.
- **OSV** (`required.yml`, job `osv`, pull requests only): `osv-scanner` scans `web/package-lock.json` and `web-requirements.txt` in the merge commit and in the base it merges into. Only a high or critical vulnerability that the change introduces fails the check (`scripts/osv-pr-check.sh`, `scripts/osv_new_findings.py`). A pre-existing advisory never fails an unrelated change. A scanner error, a missing lockfile or an unreadable severity fails closed.
- **Existing dependencies** (`vulnerability-scan.yml`): a weekly and on-demand full scan of the same lockfiles. It reports and does not gate pull requests.
- The scanner is pinned exactly in `mise.toml` and installed through mise's aqua backend, which verifies the release checksum.

## Verifying a release

Each release publishes a keyless build-provenance attestation for `autocontroller-<tag>.tar.gz`, created before the release is public. Check the archive against its provenance and the checksum list:

```sh
gh attestation verify autocontroller-v1.2.3.tar.gz --repo bigtcze/autocontroller \
  --signer-workflow bigtcze/autocontroller/.github/workflows/release.yml
sha256sum -c SHA256SUMS
```

`gh attestation verify` checks that the archive was built by `release.yml` in this repository. `sha256sum -c` checks the archive against the published `SHA256SUMS`.

## Type checking

`mise run typecheck` runs mypy (pinned in `mise.toml`; dev/CI only, never a runtime dependency; the `pipx:mypy` backend needs the pinned `uv`). It is incremental: only the modules listed in `mypy.ini` are checked, and new modules join when they are typed. It runs two invocations:

- **Core** (`mypy.ini`): `storage.py` and its `storage_*.py` parts, `github_api.py`, `ai_quota.py`, `release_policy.py`, `agent_roles.py`, `state_copy.py`, `dco.py` and `bootstrap_policy.py`. Every function in these modules must be annotated (`disallow_untyped_defs`). The controller's storage shapes are TypedDicts in the `storage_*.py` domain modules, exported by `storage.py` (`Checkpoint`, `RetryEntry`, `Recovery`, `Backoff`, `Marker`, `ReleaseCoordinator`, `ProjectEntry`), with `Literal` for closed sets. Inside the checked modules, mypy checks the signatures and consumers of every shape, and the RetryEntry, Recovery, Backoff and ReleaseCoordinator loaders. The Checkpoint and Marker loaders and the legacy imports build dynamic dicts and cast, so mypy does not check their keys or values. the controller's use of the shapes is not checked yet.
- **Web** (`web_app.py`): checked with the private web venv's interpreter (install it with `python3 management.py web-env install`, then `web-env verify`). It is checked for types but its route handlers are not annotated, because FastAPI turns return annotations into response models and that would change `web/openapi.json`. The shared `ERR_*` response maps are typed.

mypy reports a mistyped TypedDict key on subscript access (`coord["tag"] = ...`), but not a mistyped key in `.get("...")`.

Type checking does not cover the modules below. Imports from them are followed silently, so errors inside them are not reported, and callers inside them are not checked against the shapes:

- `autonomy-controller.py`, `opencode-project-safe.py`, the `controller_*.py`, `guard_*.py` and `lifecycle_*.py` modules, `lifecycle.py`, `management.py`, `memory.py`, `onboarding.py`, `managed_runtime.py`, `opencode_probe.py`, `release_artifacts.py` and `ast_grep_tools.py`;
- `tests/`, `scripts/` and `vmtest/`.

To move a module into the checked set:

1. List what it still needs: `mise exec -- mypy --disallow-untyped-defs MODULE.py`. Plain `mypy MODULE.py` does not
   report unannotated functions, so it can exit 0 on a module that still needs annotations.
2. Annotate the functions that step 1 lists and fix the type errors it reports. Repeat step 1 until it exits 0.
3. Add it to `files` in `mypy.ini` and to the strict `[mypy-...]` section header (the one with
   `disallow_untyped_defs = True`). The list and the section header must name the same modules in the same order;
   the contract test compares them exactly.
4. Remove it from the unchecked list above.

Order: small modules with few errors first (`ast_grep_tools.py`, `release_artifacts.py`, `opencode_probe.py`), then `memory.py`, `managed_runtime.py`, `lifecycle.py` and `management.py`, and last `autonomy-controller.py` with its `controller_*.py` parts, which adopts the storage shapes at its call sites.

## Test suites

| Suite | Where it runs | What it covers |
| --- | --- | --- |
| Regression (`tests/`) | Every PR and `main` push, as CI test groups (`scripts/test-groups.txt`) | Controller, lifecycle, release policy, onboarding and repository contracts, against simulated services |
| Real OpenCode E2E (`tests/test_real_runtime_e2e.py`) | Inside the regression suite; CI installs the exact pinned packages first | The real pinned OpenCode through the managed launcher and the real safe wrapper, against a local model fixture. See [RUNTIME.md](RUNTIME.md#test-coverage) |
| End-to-end (`tests/test_e2e_*.py`) | Inside the regression suite | The real controller against stateful GitHub and agent doubles, through the real safe wrapper and `memory.cli()`. See [E2E_TESTING.md](E2E_TESTING.md) |
| Onboarding simulation | Inside the regression suite | The real `onboarding.py` against fake `gh`, the stand-in managed launcher and `systemctl`, including fault injection. See [ONBOARDING_TESTING.md](ONBOARDING_TESTING.md) |
| Compatibility smoke (`scripts/compat-smoke.sh`) | Clean Debian 12/13 and Ubuntu 24.04/26.04 containers, on every PR | Python version, module imports, `--help` entry points and the example config. It is not a systemd test |
| README screenshots (`web/e2e/readme-images.spec.ts`) | `checks` job on every PR and `main` push (`required`); `mise run readme-images` locally | The built Overview at 1280x1100 and 390x844 compared pixel for pixel with `docs/images`. See [README screenshots](#readme-screenshots) |
| Full suite in containers | Release qualification only (`release.yml` with `full: true`) | The full offline suite in all four containers |
| VM lifecycle (`vmtest/`) | Push to main, scheduled and manual, disposable VMs only | Install, systemd, lingering, Engram failure and recovery, reboot and Engram rollback. See [VM_TESTING.md](VM_TESTING.md) |

The VM lifecycle suite is not a required PR check. Repository contract tests in `tests/test_repository_contracts.py` check workflow safety, digest-pinned images, the example config against controller defaults, and the absence of personal paths and tokens.

The `required` GitHub check is the aggregate of the regression jobs, CodeQL and, on pull requests, OSV. See `.github/workflows/required.yml` and `regression.yml`.

## Where each subject is documented

| Subject | Authoritative page |
| --- | --- |
| Install and onboarding steps | [INSTALLATION.md](INSTALLATION.md) |
| CLI commands | [USAGE.md](USAGE.md) |
| Config keys and defaults | [CONFIGURATION.md](CONFIGURATION.md) |
| Components, gates and review protocol | [ARCHITECTURE.md](ARCHITECTURE.md) |
| Engram memory | [MEMORY.md](MEMORY.md) |
| Pinned OpenCode/Engram/ast-grep runtime, version updates | [RUNTIME.md](RUNTIME.md) |
| Threat model and trust boundaries | [SECURITY.md](SECURITY.md) |
| Update, rollback, removal and recovery | [OPERATIONS.md](OPERATIONS.md) |
| Symptoms and fixes | [TROUBLESHOOTING.md](TROUBLESHOOTING.md) |
| Release readiness and limitations | [VALIDATION.md](VALIDATION.md) |
| Simulation and test contracts | [E2E_TESTING.md](E2E_TESTING.md), [ONBOARDING_TESTING.md](ONBOARDING_TESTING.md), [VM_TESTING.md](VM_TESTING.md) |
| Release flow and approval | [USAGE.md](USAGE.md#releases), [SECURITY.md](SECURITY.md#release-approval) |

When you change behaviour, update the owning page and link to it from the others. Do not copy the text into a second place.

## Release work

Only the controller or the owner publishes releases. Agents never create tags or releases. Feature releases need the owner's approval of the exact tag and commit, given from the controller's account. Release gates are in `.agents/RELEASE_QUALITY.md`. No per-version file is kept in the repository.

## Third-party material

Adapted third-party material and its licence notices are listed in [THIRD_PARTY.md](../THIRD_PARTY.md). Keep it current when you adapt new material.
