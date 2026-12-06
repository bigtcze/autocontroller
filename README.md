# AutoController

AutoController drives existing OpenCode V2 and Oh My OpenCode Slim agents through native GitHub Issues, Projects and pull requests, starting from one repository URL.

> **Stable releases are published** on the [Releases page](https://github.com/bigtcze/autocontroller/releases). The required evidence is the deterministic regression suite and the four-distro amd64 VM lifecycle tests. Live GitHub and AI-provider behaviour is not verified by automated checks. Try it first on a disposable, trusted repository.

## Overview

AutoController is a standalone, stdlib-only Python 3.11+ controller. It runs on a Linux host dedicated to it. It takes Issues that a maintainer has admitted to a GitHub Project, has agents implement them in pull requests, waits for required checks and an independent review, and merges into the protected default branch. It also handles Renovate dependency updates and releases under rules you configure.

It does **not**:

- act as an AI provider, agent framework or second issue tracker;
- install, configure or upgrade OpenCode or Oh My OpenCode Slim;
- require Docker, a web UI, a database service or an additional model;
- update itself, or add Issues to its Project after onboarding (agents may add follow-ups for an authorized task; see [SECURITY.md](docs/SECURITY.md));
- provide a sandbox. Agents run as your user. See [Security boundary](#security-boundary).

## Key capabilities

- **Native GitHub workflow:** Issues, one dedicated Project per repository, draft pull requests and merges. Project polling handles boards beyond 1,000 items and shares a [GitHub API budget](docs/ARCHITECTURE.md) across the controller’s workers.
- **Gated merges and completion:** the required check must pass on the exact head commit, the merged commit must pass push CI, and an independent oracle review must cover the exact head tree.
- **Resumable work:** checkpoints, retries and rate-limit backoff survive restarts. Waiting on CI uses no AI tokens.
- **Renovate first:** pull requests from the verified `renovate[bot]` identity in the same repository take priority.
- **Managed lifecycle:** `update`, `rollback` and `uninstall` for the installed controller, with checksum checks, health checks and automatic restore. `remove` takes one repository out of the configuration.
- **Repository-scoped memory:** a mandatory Engram backend keeps per-repository notes, with filtered shared knowledge.

## How it works

```mermaid
flowchart LR
    A["Maintainer adds Issue to Project"] --> B["Controller selects next task"]
    R["Renovate PR (verified identity, same repo)"] --> B
    B --> C["Orchestrator and fixer implement in Draft PR"]
    C --> D["Oracle reviews exact head tree"]
    D -->|"changes"| C
    D -->|"approve"| E["Required check passes on head SHA"]
    E --> F["Merge into default branch"]
    F --> G["Push CI on merged commit"]
    G -->|"failed: repair PR"| C
    G -->|"passed"| H["Task Done"]
```

Routine work is gated by the controller's own checks, not by the agent's claims. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for what is enforced and what is prompt-directed.

## Platforms and prerequisites

- **Supported:** amd64 only, on Debian 12 or 13, or Ubuntu 24.04 LTS or 26.04 LTS, with systemd. These are the supported and tested targets.
- **Unsupported:** arm64 and other CPU architectures, other distributions, and desktop operating systems. The installer checks the OS and systemd but not the CPU architecture.
- A normal, sudo-capable user account on a dedicated VM or host.
- A running OpenCode V2 service, with Oh My OpenCode Slim providing the agents `orchestrator`, `fixer` and `oracle`, and a working, persistent provider configuration. Onboarding checks the service without making a model request.
- A GitHub account that can authorize GitHub CLI, create a Project, and merge in the target repository.
- A repository you control whose default branch can require the `required` status check.

Full details: [docs/INSTALLATION.md](docs/INSTALLATION.md).

## Quick Start

### From a published release

Download the latest stable release from the [Releases page](https://github.com/bigtcze/autocontroller/releases/latest). Each release has `autocontroller-<tag>.tar.gz` and `SHA256SUMS`. The commands below need `curl` on the host beforehand, and always fetch the latest release:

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

Later releases are installed with `autocontroller update`, not by repeating these steps.

### From a source checkout

```sh
git clone https://github.com/bigtcze/autocontroller
cd autocontroller
bash install.sh
```

The installer provisions missing system tools, enables user lingering, installs the user service and starts guided onboarding. You then:

1. **Check the OpenCode V2 service.** Onboarding first confirms that the OpenCode V2 service answers and that the three agent roles exist. It makes no model request.
2. **Authorize GitHub** through the official CLI device flow. Follow the browser instruction it prints.
3. **Enter the URL** of a repository you control, and confirm that the controller may make autonomous changes. You authorize it to create and merge reviewed pull requests under your account's permissions. It cannot bypass required checks or rules.
4. **Satisfy the branch-protection prerequisite.** Onboarding checks that the default branch requires the `required` status check. If it does not, a repository admin must add that protection, or consent to one new ruleset. Existing protection is never removed or weakened.
5. **Admit Issues to the Project.** Onboarding creates a dedicated GitHub Project and shows its URL. Add real repository Issues to it. The controller never adds Issues itself after onboarding; agents may add follow-ups for an authorized task (see [SECURITY.md](docs/SECURITY.md#github-and-project-authorization)). Do not enable the Project's built-in Auto-add workflow. The bootstrap Issue runs first: your Issues start only after its PR merges and push CI passes.
6. **Authorize Renovate.** After the bootstrap PR has added the Renovate configuration, install the [Renovate GitHub App](https://github.com/apps/renovate) for the repository. Only same-repository PRs from the verified `renovate[bot]` identity get priority.

Onboarding details, the rerun behaviour and the plan limits are in [docs/INSTALLATION.md](docs/INSTALLATION.md).

## Daily use

```sh
autocontroller status
autocontroller logs
autocontroller doctor
autocontroller add                   # enroll another repository
autocontroller update --yes          # managed update to the latest stable release
```

The full command reference is in [docs/USAGE.md](docs/USAGE.md). Lifecycle commands (`update`, `rollback`, `remove`, `uninstall`) must run from a normal terminal, not from inside an OpenCode session.

## Documentation

| Page | Contents |
| --- | --- |
| [INSTALLATION.md](docs/INSTALLATION.md) | Platforms, prerequisites, onboarding steps, source install, `--install-only` |
| [USAGE.md](docs/USAGE.md) | Every CLI command and what it does |
| [CONFIGURATION.md](docs/CONFIGURATION.md) | Global, per-project and release configuration keys |
| [ARCHITECTURE.md](docs/ARCHITECTURE.md) | Components, operating model, enforced gates and the review protocol |
| [MEMORY.md](docs/MEMORY.md) | Engram backend, scopes and learning |
| [SECURITY.md](docs/SECURITY.md) | Threat model, trust boundaries and safe operation |
| [OPERATIONS.md](docs/OPERATIONS.md) | Update, rollback, removal, drain and recovery |
| [TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) | Common errors and how to resolve them |
| [VALIDATION.md](docs/VALIDATION.md) | Release-readiness evidence and known limitations |
| [DEVELOPMENT.md](docs/DEVELOPMENT.md) | Contributing, local checks and test suites |

## Security boundary

Use a dedicated VM or account and trusted repositories only. Agents execute application code and shell commands with your user's privileges, so a malicious Issue, repository, dependency, prompt or tool can reach that user's files, GitHub credentials and other checkouts. The controller's lifecycle guards and memory scope checks are logical guards, **not a sandbox**. Do not grant unrestricted passwordless sudo or expose production credentials to agents. Details: [docs/SECURITY.md](docs/SECURITY.md).

## Status and validation

Stable releases are published on the [Releases page](https://github.com/bigtcze/autocontroller/releases). Automated evidence is the offline regression suite on every PR, the compatibility smoke in Debian and Ubuntu containers, and a four-distro VM lifecycle suite that runs on every push to main, on a schedule and on manual dispatch. Release gates are in [docs/VALIDATION.md](docs/VALIDATION.md). Live GitHub, OpenCode, provider and Renovate App behaviour is not verified by automated checks, and live acceptance is not a release gate.

## License

MIT. See [LICENSE](LICENSE). Third-party provenance and notices: [THIRD_PARTY.md](THIRD_PARTY.md).
