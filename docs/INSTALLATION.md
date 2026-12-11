# Installation

This page covers installing AutoController on a dedicated Linux host and completing onboarding. Daily commands are in [USAGE.md](USAGE.md). Config keys are in [CONFIGURATION.md](CONFIGURATION.md).

## Platform support

- **Supported and tested:** amd64 only, on Debian 12 or 13, or Ubuntu 24.04 LTS or 26.04 LTS, with systemd.
- **Unsupported:** arm64 and other CPU architectures, other distributions, and desktop operating systems.
- The installer checks the operating system and systemd. It does **not** check the CPU architecture, so it will not refuse an unsupported architecture by itself.

## Prerequisites

- **A dedicated account or VM.** Use a normal, non-root, sudo-capable user. The installer refuses to run as root. `install.sh` uses temporary sudo for package installation and user lingering. Onboarding does not. The controller itself does not need passwordless sudo. See [SECURITY.md](SECURITY.md).
- **A running OpenCode V2 service, with OpenCode on `PATH`.** The installer requires an `opencode` binary. Onboarding calls `opencode api GET /api/info` and needs a 2.x version, then `/api/agent/{orchestrator,fixer,oracle}`. It makes no model request. Oh My OpenCode Slim must provide those three agents. The binary location recorded in config defaults to `~/.opencode/bin/opencode`. The systemd unit starts after `opencode-v2.service`, which only orders startup and does not make the controller start or require it.
- **A persistent provider configuration** for OpenCode. The controller does not configure providers.
- **A GitHub account** that can authorize GitHub CLI, create a GitHub Project, and push to and merge in the target repository. Onboarding assumes repository-owner Project creation rights.
- **A repository you control** whose default branch can enforce the `required` status check. Repositories that cannot use branch protection or rulesets cannot be onboarded until their plan allows requiring the check. Some private repositories on plans without these features are in this position.
- **Network access** to GitHub.

The controller does not modify or upgrade your OpenCode or Oh My OpenCode Slim installation. It installs its own pinned OpenCode package for the managed runtime, isolated from yours; agent sessions do not use it yet (see [RUNTIME.md](RUNTIME.md)).

## Install from a published release (recommended)

Stable releases are published on the [Releases page](https://github.com/bigtcze/autocontroller/releases/latest). Each one has `autocontroller-<tag>.tar.gz`, `SHA256SUMS`, and the pinned OpenCode and Engram runtime archives named in `runtime.lock.json`. `SHA256SUMS` lists only the source archive. These commands always fetch the latest stable release and need `curl` beforehand:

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

The chain stops if any step, including the checksum, fails. GitHub also reports a digest for each uploaded asset. Later releases are installed with `autocontroller update` (see [OPERATIONS.md](OPERATIONS.md)), not by repeating these steps. Release publication rules are in [USAGE.md](USAGE.md#releases).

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
- requires `opencode` on `PATH`;
- runs `loginctl enable-linger` for your user;
- installs the program files to `~/scripts/autocontroller`, links the user unit into `~/.config/systemd/user`, and links the CLI at `~/.local/bin/autocontroller`;
- starts guided onboarding.

The installer also installs the pinned OpenCode and Engram runtime packages under `~/scripts/autocontroller/runtime/`, checksum-verified against `runtime.lock.json`. It links `autocontroller-runtime.service` but does not enable or start it. Engram is staged from that package on the first service start. See [RUNTIME.md](RUNTIME.md).

## Onboarding

Onboarding is interactive. It proceeds in these steps:

0. **OpenCode runtime check.** Before anything else, it confirms the OpenCode V2 service and the three OMO Slim roles (see Prerequisites). If `opencode api GET /api/info` answers with a version that does not start with `2.`, onboarding stops with `A running OpenCode V2 service is required by the current safe wrapper.` If that command itself fails, onboarding stops with the command's error (`Command rc=…`). If a role's `/api/agent/<role>` lookup fails, it stops with `OMO Slim role <role> is unavailable in the OpenCode V2 service.` Fix the OpenCode V2 service or the OMO Slim role, then rerun onboarding.
1. **GitHub authorization.** It uses the official GitHub CLI device flow. Follow the browser instruction it prints. It requests the `project` and `workflow` scopes at login, and adds `repo` if the account lacks it. A temporary `GH_TOKEN` or `GITHUB_TOKEN` is refused, because the background service needs the persistent `gh` login.
2. **Repository URL.** Enter the URL of a repository you control. An existing checkout must have the same `origin`, and must have no local changes.
3. **Confirmation.** Confirm that autonomous changes are allowed. You authorize the controller to create and merge reviewed pull requests under your account's permissions, including for existing open Issues. It cannot bypass required checks or rules using administrative merge flags. Existing branch protection is not removed. An empty repository gets a minimal initial commit to establish a base branch.
4. **Required-check verification.** Before the config is written or the service restarted, onboarding confirms that the default branch requires the `required` status check for this account. It reads classic branch protection and the repository's active rulesets, read-only.
5. **Consent path, if needed.** If neither enforces the check, onboarding stops unless a repository admin is at the terminal. The admin can then consent, separately from the first confirmation, to adding one new repository ruleset named `AutoController required check`. The ruleset requires the `required` check from GitHub Actions on the default branch and has no bypass actors. Existing protection and rulesets are never edited or removed. After the add, onboarding re-reads GitHub and proceeds only if the branch now enforces the check.
6. **Project and bootstrap.** Onboarding provisions a dedicated GitHub Project and imports existing open Issues authored by the repository owner, members or collaborators. It excludes pull requests and Renovate issues. It then creates the mandatory repository bootstrap Issue.
7. **Release blocker label.** Onboarding creates the `release-blocker` label if it is absent. An existing label is never changed. A differently cased label stops onboarding until it is renamed.
8. **Config and service.** Onboarding writes the local config and enables the background service. The bootstrap agent adapts the versioned [Golden Standard](../standards/GOLDEN_STANDARD.md) to the repository's actual requirements.

The installer does not run a paid smoke prompt. Model, provider and real delegation are verified by the first actual work.

After onboarding, open the displayed GitHub Project and add **real repository Issues**, not draft Project cards. No manual Ready transition is required. Do not enable the Project's built-in Auto-add workflow: it would admit outsider Issues and bypass the membership gate. See [SECURITY.md](SECURITY.md#github-and-project-authorization). Routine work is blocked until the bootstrap task's exact PR passes the required CI and the exact merged commit passes push CI.

### Authorize Renovate

After the bootstrap PR has added the Renovate configuration, the owner installs the [Renovate GitHub App](https://github.com/apps/renovate) for the repository. Onboarding prints this URL at the end. Only same-repository PRs from the verified `renovate[bot]` identity get priority. The selection order is in [ARCHITECTURE.md](ARCHITECTURE.md#operating-model).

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

Release archives are updated with `autocontroller update`, not with `--install-only`. Existing in-flight projects are not automatically re-bootstrapped. See [OPERATIONS.md](OPERATIONS.md).

## Adding repositories later

Run `autocontroller add`, or `autocontroller add URL`, from a normal terminal. Each repository gets its own Project, checkout, checkpoint, retry state and local memory. Adding a repository restarts the service gracefully to load configuration. See [USAGE.md](USAGE.md).

## Where things live

- Program files: `~/scripts/autocontroller`.
- Runtime data (`config.json`, `state/`, logs): inside the installed directory. These are private and must never be committed to the source repository.
- Managed checkouts: `~/repositories`.
- Pinned runtime packages: `~/scripts/autocontroller/runtime/`; managed runtime state: `~/scripts/autocontroller/state/runtime/` (see [RUNTIME.md](RUNTIME.md)).
- Unit links: `~/.config/systemd/user/autocontroller.service` and `autocontroller-runtime.service` (linked, not enabled).
- CLI link: `~/.local/bin/autocontroller`. If `~/.local/bin` is not on your interactive `PATH`, use the full path.
