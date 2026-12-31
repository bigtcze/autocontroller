# Installation

This page covers installing AutoController on a dedicated Linux host and completing onboarding. Daily commands are in [USAGE.md](USAGE.md). Config keys are in [CONFIGURATION.md](CONFIGURATION.md).

## Platform support

- **Supported and tested:** amd64 only, on Debian 12 or 13, or Ubuntu 24.04 LTS or 26.04 LTS, with systemd.
- **Unsupported:** arm64 and other CPU architectures, other distributions, and desktop operating systems.
- The installer checks the operating system and systemd. It does **not** check the CPU architecture, so it will not refuse an unsupported architecture by itself.

## Prerequisites

- **A dedicated account or VM.** Use a normal, non-root, sudo-capable user. The installer refuses to run as root. `install.sh` uses temporary sudo for package installation and user lingering. Onboarding does not. The controller itself does not need passwordless sudo. See [SECURITY.md](SECURITY.md).
- **No OpenCode installation of your own is needed.** AutoController installs its pinned OpenCode, Engram and ast-grep runtime under its install directory and runs them isolated from any personal OpenCode, so `install.sh` does not look for `opencode` on `PATH`.
- **Provider configuration for the managed runtime.** Providers and the default model go in `~/scripts/autocontroller/state/runtime/config/opencode.json`. The controller does not configure providers. Set each agent role's model with `autocontroller roles set`, then restart `autocontroller-runtime.service`. The role prompts and permissions come from the pinned Oh My OpenCode Slim plugin, not from your own installation. See [RUNTIME.md](RUNTIME.md).
- **A GitHub account** that can authorize GitHub CLI, create a GitHub Project, and push to and merge in the target repository. Onboarding assumes repository-owner Project creation rights.
- **A repository you control** whose default branch can enforce the `required` status check. Repositories that cannot use branch protection or rulesets cannot be onboarded until their plan allows requiring the check. Some private repositories on plans without these features are in this position.
- **Network access** to GitHub.

The controller does not modify or upgrade any OpenCode installation of your own. It installs its own pinned OpenCode package for the managed runtime, isolated from yours, and all agent sessions use it (see [RUNTIME.md](RUNTIME.md)).

## Install from a published release (recommended)

Stable releases are published on the [Releases page](https://github.com/bigtcze/autocontroller/releases/latest). Each one has `autocontroller-<tag>.tar.gz`, `SHA256SUMS`, and the pinned OpenCode, Engram and ast-grep runtime archives named in `runtime.lock.json`. The archive is the complete native bundle: the program files, the compiled web GUI (`web/dist/`), `BUNDLE.json` (the bundled runtime versions, the web requirement pins and a digest of `web/dist`) and `THIRD_PARTY_LICENSES.md` inside `web/dist/`. `SHA256SUMS` lists only the source archive. Releases built since Golden Standard v2 also carry a build-provenance attestation for it; see [Verifying a release](DEVELOPMENT.md#verifying-a-release). These commands always fetch the latest stable release and need `curl` beforehand:

```sh
base=https://github.com/bigtcze/autocontroller/releases/latest/download
curl -fsSLO "$base/SHA256SUMS" &&
archive=$(awk '{print $2}' SHA256SUMS) &&
curl -fsSLO "$base/$archive" &&
sha256sum -c SHA256SUMS &&
tar -xzf "$archive" &&
cd "${archive%.tar.gz}" &&
bash install.sh
```

The chain stops if any step, including the checksum, fails. GitHub also reports a digest for each uploaded asset. Later releases are installed with `autocontroller update` (see [OPERATIONS.md](OPERATIONS.md)), not by repeating these steps. To move an installed v1.x to V2, follow [MIGRATION.md](MIGRATION.md) instead. Release publication rules are in [USAGE.md](USAGE.md#releases).

## Install from source (alternative)

Use a source checkout to run unreleased code:

```sh
git clone https://github.com/bigtcze/autocontroller
cd autocontroller
bash install.sh
```

The same `bash install.sh` applies to an extracted source package.

What `install.sh` does:

- refuses to run as root;
- refuses to run while `autocontroller.service` is active, and tells you to stop it first;
- checks the OS and systemd;
- installs missing system packages (`ca-certificates curl git python3 tar gzip extrepo`), GitHub CLI from its official repository, and mise through `extrepo`;
- runs `loginctl enable-linger` for your user;
- installs the program files to `~/scripts/autocontroller`, links the user unit into `~/.config/systemd/user`, and links the CLI at `~/.local/bin/autocontroller`;
- on a fresh install (no repository configured), starts only `autocontroller-runtime.service` and prints the setup steps. Onboarding is not started by the installer.

The installer also installs the pinned OpenCode, Engram and ast-grep runtime packages under `~/scripts/autocontroller/runtime/`, checksum-verified against `runtime.lock.json`. It enables and starts `autocontroller-runtime.service`. When a repository is already configured, it also enables and starts `autocontroller.service`, which requires the runtime unit. Engram is staged from that package on the first service start. See [RUNTIME.md](RUNTIME.md).

A fresh install finishes in the browser. Open the web GUI on port 8790 (`http://<this host>:8790/`, or through your reverse proxy) and complete the setup wizard. The one-time setup token is in `~/scripts/autocontroller/state/web/setup-token`; it is removed once the admin account exists. The controller does not start until onboarding completes. The wizard needs the built GUI (`web/dist`), which release archives include. A source checkout without a built `web/dist` shows a "GUI not installed" page, so use `autocontroller add` from a normal terminal instead.

## Onboarding

Onboarding is interactive. It proceeds in these steps:

0. **Managed runtime check.** Before the project is enabled, it reads the managed runtime through the launcher: the pinned OpenCode version must be running, and the five agent roles must match the controller's role settings at the new repository's checkout. It makes no model request. If no runtime answers, onboarding starts `autocontroller-runtime.service` and waits up to 30 s; if it still does not answer, it stops and names that unit, so check it and rerun onboarding. If a runtime is already running but serves older roles than the ones set since it started (for example, roles set in the wizard before the first onboarding), onboarding restarts it once while no controller runs, so the new roles take effect before the check. A running controller is not restarted by onboarding. If the version or a role does not match, it stops with the mismatch. Fix the cause (see [TROUBLESHOOTING.md](TROUBLESHOOTING.md)), then rerun onboarding.
1. **GitHub authorization.** It uses the official GitHub CLI device flow. Follow the browser instruction it prints. It requests the `project` and `workflow` scopes at login, and adds `repo` if the account lacks it. A temporary `GH_TOKEN` or `GITHUB_TOKEN` is refused, because the background service needs the persistent `gh` login.
2. **Repository URL.** Enter the URL of a repository you control. An existing checkout must have the same `origin`, and must have no local changes.
3. **Confirmation.** Confirm that autonomous changes are allowed. You authorize the controller to create and merge reviewed pull requests under your account's permissions, including for existing open Issues. It cannot bypass required checks or rules using administrative merge flags. Existing branch protection is not removed. An empty repository gets a minimal initial commit to establish a base branch.
4. **Required-check verification.** Before the config is written or the service restarted, onboarding confirms that the default branch requires the `required` status check for this account. It reads classic branch protection and the repository's active rulesets, read-only.
5. **Consent path, if needed.** If neither enforces the check, onboarding stops unless a repository admin is at the terminal. The admin can then consent, separately from the first confirmation, to adding one new repository ruleset named `AutoController required check`. The ruleset requires the `required` check from GitHub Actions on the default branch and has no bypass actors. Existing protection and rulesets are never edited or removed. After the add, onboarding re-reads GitHub and proceeds only if the branch now enforces the check.
6. **Project and bootstrap.** Onboarding provisions a dedicated GitHub Project and imports existing open Issues authored by the repository owner, members or collaborators. It excludes pull requests and Renovate issues. It then creates the mandatory repository bootstrap Issue.
7. **Release blocker label.** Onboarding creates the `release-blocker` label if it is absent. An existing label is never changed. A differently cased label stops onboarding until it is renamed.
8. **Config and service.** Onboarding writes the local config, enables and starts the managed runtime unit, then enables the controller service. The bootstrap agent adapts the versioned [Golden Standard](../standards/GOLDEN_STANDARD.md) to the repository's actual requirements.

The installer does not run a paid smoke prompt. Model, provider and real delegation are verified by the first actual work.

After onboarding, open the displayed GitHub Project and add **real repository Issues**, not draft Project cards. No manual Ready transition is required. Do not enable the Project's built-in Auto-add workflow: it would admit outsider Issues and bypass the membership gate. See [SECURITY.md](SECURITY.md#github-and-project-authorization). Routine work is blocked until the bootstrap task's exact PR passes the required CI and the exact merged commit passes push CI.

### Authorize Renovate

After the bootstrap PR has added the Renovate configuration, the owner installs the [Renovate GitHub App](https://github.com/apps/renovate) for the repository. Onboarding prints this URL at the end. Only same-repository PRs from the verified `renovate[bot]` identity get priority. The selection order is in [ARCHITECTURE.md](ARCHITECTURE.md#operating-model). The bootstrap applies the default proposal limits and minimum release age from the [Dependencies section of the Golden Standard](../standards/GOLDEN_STANDARD.md#dependencies), and keeps stronger or authorized project settings.

### Rerunning onboarding

- Rerunning onboarding is safe. An enforced branch is only read, and a ruleset from an earlier run is recognised rather than duplicated.
- For an already enrolled repository, onboarding performs a read-only check. If the required check is no longer enforced, it prints a warning to stderr. It never prompts or adds protection there, and the resume itself is unchanged.
- A non-admin, a declined prompt, or an ambiguous or truncated GitHub response fails closed with an owner action and no further mutation.

### Repositories enrolled before these checks

- Repositories enrolled before the required-check verification existed are **not** re-verified retroactively. The controller does not re-check branch protection continuously.
- Repositories enrolled before onboarding created the `release-blocker` label need no manual step: when the controller opens a repair Issue, it creates the configured `release.blocker_label` when it is absent. An existing label is never changed. A differently cased look-alike label is not created; rename it to `release-blocker`.

## Install updates from a source checkout

`--install-only` applies to source installs only. It copies the program files from a source checkout or extracted source package without changing configuration or starting work:

```sh
autocontroller stop
bash install.sh --install-only
autocontroller start
```

Release archives are updated with `autocontroller update`, not with `--install-only`. Existing projects are not re-bootstrapped; a newer Golden Standard reaches them only through [authorized upgrades](USAGE.md#golden-standard-upgrades). See [OPERATIONS.md](OPERATIONS.md).

`update`, `rollback`, `recover` and `uninstall` refuse a target that is a git checkout (its root holds `.git`), because they replace or remove the program dirs, including `web/`. Keep the install root separate from any checkout: run `install.sh` from the checkout, which copies into `~/scripts/autocontroller`, and manage that install root with those commands.

## Adding repositories later

Run `autocontroller add`, or `autocontroller add URL`, from a normal terminal. Each repository gets its own Project, checkout, checkpoint, retry state and local memory. Adding a repository restarts the service gracefully to load configuration. See [USAGE.md](USAGE.md).

## Where things live

- Program files: `~/scripts/autocontroller`.
- Runtime data (`config.json`, `state/`, logs): inside the installed directory. These are private and must never be committed to the source repository.
- Managed checkouts: `~/repositories`.
- Pinned runtime packages: `~/scripts/autocontroller/runtime/`; managed runtime state: `~/scripts/autocontroller/state/runtime/` (see [RUNTIME.md](RUNTIME.md)).
- Unit links: `~/.config/systemd/user/autocontroller.service`, `autocontroller-runtime.service` and `autocontroller-web.service`. The controller and runtime units are enabled by the installer; the controller unit requires the runtime unit. The web unit is enabled and started by the installer (outside `--install-only`); if that step fails the installer prints a warning and the controller is unaffected. See [WEB.md](WEB.md).
- Prerequisite: `python3-venv` (on Debian and Ubuntu, `apt-get install python3-venv`) is needed for the web service's venv, including for `--install-only`.
- CLI link: `~/.local/bin/autocontroller`. If `~/.local/bin` is not on your interactive `PATH`, use the full path.
