# AutoController

**Fully autonomous software development.**

AutoController is an open-source, self-hosted platform for autonomous software development. Give it a repository and a backlog of tasks, and it takes care of the entire development process — from planning and implementation to testing, code review, merging and release management.

The goal is simple: you decide what to build, AutoController takes care of building it.

Unlike coding assistants that require continuous interaction, AutoController runs as a background service, manages multiple projects independently and recovers from failures without routine human intervention.

[Latest release](https://github.com/bigtcze/autocontroller/releases/latest) · [Getting started](#getting-started) · [Documentation](#documentation)

![AutoController Overview on a 1280 by 1100 desktop browser: grouped sidebar navigation; a Needs attention section with a project waiting for input, a release waiting for approval with its review link and release tag, and a project recovering; Current work with an Issue being implemented and a Renovate PR waiting for checks; other projects idle and disabled; and a system summary with controller, runtime, web service and Engram memory health and the versions. All projects are synthetic examples.](docs/images/autocontroller-overview.png)

<img src="docs/images/autocontroller-overview-phone.png" alt="AutoController Overview on a 390 by 844 phone: the Needs attention section first, with the release waiting for approval, then current work, in a single column, navigation collapsed behind the menu button" width="260">

## Features

- Fully autonomous development from issue to merged pull request.
- Continuous development across multiple repositories on a single Linux host.
- Specialized AI agents for planning, implementation and independent code review.
- Autonomous troubleshooting, regression repair and recovery from stalled development.
- Automated dependency maintenance through Renovate.
- Automated release management, semantic versioning and AI-authored release notes.
- Persistent project memory and cross-project learning.
- Freedom to choose your AI providers and models through OpenCode.

## Engineering philosophy

AutoController is built on the belief that autonomous development should follow the same engineering principles as professional human-led software development.

### Autonomy by design

The system is responsible for completing its work, including recovering from failures and making routine engineering decisions. Human intervention should not be part of the normal development process.

The owner defines the product direction and requirements. Approval of feature releases remains a deliberate exception to full autonomy.

### Simplicity over complexity

Good software should be as simple as its requirements allow. Existing tools, established practices and proven solutions are preferred over custom implementations.

Unnecessary abstractions, speculative features and overengineering are considered engineering defects.

### Quality is non-negotiable

Working code alone is not enough. Changes must be maintainable, secure, independently reviewed and properly verified.

Failed tests and CI checks are problems to solve, not obstacles to bypass. A task is complete only when there is evidence that it meets its requirements.

### Pragmatic testing

Testing should be driven by risk and meaningful coverage, not by the number of tests.

Existing coverage should be reused where appropriate. Redundant or obsolete tests can be removed as part of normal engineering work, provided that meaningful coverage is preserved.

### Responsible use of AI

AI should be used for work that requires intelligence, not for operations that can be handled reliably by conventional software.

The controller handles deterministic decisions, verification and scheduling. Agents focus on engineering. Valid review and test evidence is reused instead of repeating work unnecessarily.

### Human ownership

Autonomous development does not mean uncontrolled development.

Product scope, security boundaries and release policies remain under the control of the repository owner.

## How it works

AutoController uses its managed OpenCode runtime, with the pinned Oh My OpenCode Slim plugin, to run its agent roles:

| Agent | Responsibility |
| --- | --- |
| Orchestrator | Planning, coordination and engineering decisions |
| Fixer | Implementation, testing and bug fixing |
| Oracle | Independent code review (read-only) |
| Designer | UI/UX work only, when assigned |
| Explorer | Read-only codebase and documentation search |

The controller manages the development lifecycle and enforces quality gates independently of the agents.

```mermaid
flowchart TD
    A[GitHub backlog] --> B[Planning and implementation]
    B --> C[Testing]
    C --> D[Independent code review]
    D -->|Changes required| B
    D -->|Approved| E[Required CI]
    E -->|Failed| B
    E -->|Passed| F[Merge]
    F --> G[Post-merge verification]
    G -->|Failed| H[Regression repair]
    H --> B
    G -->|Passed| I[Issue completed]
    I --> J[Next task or release]
```

Each repository has its own backlog, development workflow and project memory. Multiple repositories can be developed concurrently.

All changes are delivered through native GitHub pull requests. Required CI must pass on the exact candidate commit, independent review must cover the code being merged, and the resulting merge commit must pass post-merge verification.

## Continuous development

AutoController is designed to operate unattended for extended periods, rather than relying on a human to supervise individual agent sessions.

When development stalls, the controller attempts to recover automatically. Prolonged CI waits are assessed to determine whether waiting remains justified or corrective action is needed.

AI provider quotas and GitHub API rate limits are handled centrally. When there is no useful work, the controller remains idle without unnecessarily consuming AI tokens.

Through persistent memory, agents can retain useful engineering knowledge and apply relevant lessons to future tasks and other projects.

## Release management

AutoController supports three release types:

| Release | Purpose | Owner approval |
| --- | --- | --- |
| Feature | New functionality and product improvements | Required |
| Maintenance | Scheduled dependency updates | Not required |
| Hotfix | Qualifying urgent dependency or security fixes | Not required |

Release coordination includes version selection, candidate qualification, release notes, tagging and verification of published artifacts.

Releases are published through native GitHub Actions workflows. Feature release approval is tied to the exact candidate commit.

## Getting started

### Requirements

- Debian 12 or 13, or Ubuntu 24.04 or 26.04 LTS.
- amd64 Linux host with systemd.
- No separate OpenCode installation: the installer provides the pinned OpenCode, Engram and ast-grep runtime. Configure AI providers in the managed runtime (see `docs/RUNTIME.md`).
- A GitHub account and repository with support for required branch checks.

AutoController runs natively on Linux. No Docker or external database server is required.

### Installation

Install the latest stable release as a normal, non-root user:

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

On a fresh install the installer starts the managed runtime and points you to the web setup wizard (port 8790), where you connect GitHub and add the first repository. The CLI `autocontroller add` is the alternative. See [docs/INSTALLATION.md](docs/INSTALLATION.md).

During onboarding, AutoController establishes an engineering baseline adapted to the repository using its [Golden Standard](standards/GOLDEN_STANDARD.md). This covers code quality, testing, security, documentation and development practices.

Once onboarding and bootstrap are complete, add your issues to the dedicated GitHub Project and let autonomous development begin.

See the [installation guide](docs/INSTALLATION.md) for detailed prerequisites, branch protection and Renovate setup.

### Daily operations

```sh
autocontroller status
autocontroller logs
autocontroller doctor
autocontroller add
autocontroller update
```

## Security

AutoController runs agents with the permissions of its configured user. It does not currently provide execution sandboxing.

Use a dedicated Linux host or VM and trusted repositories. Agents should not have access to unnecessary production credentials or privileges.

See the [security documentation](docs/SECURITY.md) for details on authorization, trust boundaries and safe operation.

## Documentation

| Guide | Description |
| --- | --- |
| [Installation](docs/INSTALLATION.md) | Requirements, installation and onboarding |
| [Usage](docs/USAGE.md) | CLI commands and daily operations |
| [Configuration](docs/CONFIGURATION.md) | Project and release configuration |
| [Architecture](docs/ARCHITECTURE.md) | Internal design and development workflow |
| [Memory](docs/MEMORY.md) | Project memory and knowledge sharing |
| [Managed runtime](docs/RUNTIME.md) | Pinned OpenCode, Engram and ast-grep, isolation and version updates |
| [Operations](docs/OPERATIONS.md) | Updates, lifecycle and recovery |
| [Migrating to V2](docs/MIGRATION.md) | Upgrading from v1.x: what is kept, converted and not migrated |
| [Web service](docs/WEB.md) | Optional local web API: install, configuration, security model, apply |
| [Security](docs/SECURITY.md) | Security model and trust boundaries |
| [Troubleshooting](docs/TROUBLESHOOTING.md) | Diagnostics and problem resolution |
| [Validation](docs/VALIDATION.md) | Verification and known limitations |
| [Development](docs/DEVELOPMENT.md) | Contributing and local verification |

## License

AutoController is released under the [MIT License](LICENSE).

Third-party notices are available in [THIRD_PARTY.md](THIRD_PARTY.md).
